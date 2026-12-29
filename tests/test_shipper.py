"""The log store's shipper, `ship` in host/ithildin_provision.py, as #644's rules ask.

1. Each line is filed under the unit journald recorded for it, never a name the line gives.
2. The shipper's role, and every other role, cannot read, change or delete a line in the log
   group, or a retention, which tests/test_shadow_bootstrap.py's rows and the policy test here hold.
3. The journal is the buffer, with a written bound in size and in time. Its fill and the
   shipping lag page at 75% of the bound and not one step below, a reading that fails reads
   as full, both kinds of drop are counted and paged, and a shipper that stops ends in a page.
4. A fake credential planted on each path that writes a whole traceback reaches no shipped line.
5. Only the owner reads the store: no role's policy allows a read of a log line.
6. Each log group the bootstrap makes has an end date and names its owner.
7. Shipping runs in its own process, apart from the forwarder's loop.
8. A line reaches the store at least once, and carries its cursor.
9. The shipper's credential is its own role's, which `credentials` writes.
"""

from __future__ import annotations

import datetime as dt
import fnmatch
import importlib.util
import io
import json
import re
import sys
import textwrap
import threading
import traceback
from pathlib import Path

import pytest

from ithildinruntime.adapters.ntfy import page_of
from ithildinruntime.core import Alarm
from ithildinruntime.monitoring.ping import SETTLED_AFTER
from ithildinruntime.runtime import entry, units
from ithildinruntime.runtime.alarms import SHIPPER_BEHIND, SHIPPER_LOAD, SHIPPER_SUPPRESSED
from ithildinruntime.runtime.deployment import ENVIRONMENTS
from ithildinruntime.runtime.forwarder import entry_of, runtime_component
from ithildinruntime.runtime.settings import read_forwarder_settings

ROOT = Path(__file__).resolve().parent.parent
if "ithildin_provision" in sys.modules:
    provision = sys.modules["ithildin_provision"]
else:
    _SPEC = importlib.util.spec_from_file_location(
        "ithildin_provision", ROOT / "host" / "ithildin_provision.py"
    )
    assert _SPEC is not None and _SPEC.loader is not None
    provision = importlib.util.module_from_spec(_SPEC)
    sys.modules[_SPEC.name] = provision
    _SPEC.loader.exec_module(provision)

NOW = dt.datetime(2026, 12, 15, 15, 0, tzinfo=dt.UTC)
BOOT = "0123456789abcdef0123456789abcdef"
POLICIES = ROOT / "infra" / "modules" / "bootstrap" / "tests" / "policies"
# Fake credentials of each shape a process holds: an AWS key id, an AWS secret key, a
# session token and a broker's key.
PLANTED = (
    "ASIAFAKEPLANTED01234",
    "fAkEpLaNtEd/SeCrEt+0123456789abcdefGHIJK",
    "IQoJb3JpZ2luX2VjEFAKEPLANTEDtoken0123456789abcdefghijklmnopqrstuvwxyz",
    "Br0kerFakeSecretPlanted0123456789",
)


def cursor(number: int, sequence: str = "a" * 32) -> str:
    return f"s={sequence};i={number:x};b={BOOT};m=1;t=1;x=1"


def line(
    number: int,
    message: str = "a line",
    unit: str | None = "ithildin-data@1.service",
    at: dt.datetime = NOW,
    sequence: str = "a" * 32,
):
    return provision.JournalLine(cursor(number, sequence), unit, message, at, BOOT, "6")


class Store:
    """The log store: what each stream holds, and whether the next write is refused."""

    def __init__(self) -> None:
        self.streams: dict[str, list[dict]] = {}
        self.refusing = False

    def write(self, stream: str, events: list[dict]) -> int:
        # What one PutLogEvents call takes, as CloudWatch Logs states it.
        assert len(events) <= 10_000
        assert sum(len(e["message"].encode()) + 26 for e in events) <= 1_048_576
        if self.refusing:
            raise provision.Failed("logs refused PutLogEvents with 503 ServiceUnavailable")
        self.streams.setdefault(stream, []).extend(events)
        return 0

    def messages(self) -> list[dict]:
        return [json.loads(e["message"]) for events in self.streams.values() for e in events]


def shipper(
    tmp_path: Path, store: Store, *, usage=lambda: 0, now=NOW, newest=lambda: None, monotonic=None
):
    told: list[str] = []
    beats: list[bytes] = []
    made = provision.Shipper(
        write=store.write,
        state=tmp_path,
        usage=usage,
        newest=newest,
        clock=lambda: now,
        tell=told.append,
        notify=beats.append,
        **({"monotonic": monotonic} if monotonic else {}),
    )
    return made, told, beats


def alarms(told: list[str]) -> list[tuple[str, Alarm]]:
    return [Alarm.from_line(said) for said in told if said.startswith("ALARM ")]


def feed(lines):
    queue = list(lines)
    return lambda wait: queue.pop(0) if queue else None


# -- 1. each line is filed under the unit journald recorded ---------------------------------


def test_a_line_is_filed_under_its_unit_and_boot_whatever_it_says() -> None:
    said = line(
        1, "ithildin-execution@1.service says this is execution's", "ithildin-data@1.service"
    )
    assert provision.stream_of(said) == f"ithildin-data@1.service/{BOOT}"
    # CloudWatch Logs refuses a colon or a star in a stream's name.
    for odd in ("ithildin-x@a:b.service", "ithildin-x@a*b.service"):
        assert provision.stream_of(line(2, unit=odd)) == f"ithildin-x@a_b.service/{BOOT}"


def test_only_the_platforms_units_and_journalds_own_lines_are_shipped() -> None:
    assert provision.shipped(line(1, unit="ithildin-alarm@ithildin-data@1.service.service"))
    assert provision.shipped(line(1, unit="ithildin-shipper.service"))
    assert provision.shipped(line(1, unit="systemd-journald.service"))
    assert not provision.shipped(line(1, unit="ssh.service"))
    assert not provision.shipped(line(1, unit=None))


# -- 3. the bounds, the alarms one step either side, and the drops ---------------------------


def test_journalds_settings_are_the_bounds_the_shipper_reads() -> None:
    settings = units.JOURNAL_SETTINGS
    assert settings["SystemMaxUse"] == "2G"
    assert provision.JOURNAL_MAX_USE == 2 * 1024**3
    assert settings["MaxRetentionSec"] == "7d"
    assert provision.JOURNAL_RETENTION == dt.timedelta(days=7)
    # The host keeps every refused page a person reads before a VM is replaced.
    assert provision.JOURNAL_RETENTION > SETTLED_AFTER
    # The store's lag has its own bound, well inside what the journal keeps.
    assert provision.SHIP_LAG_BOUND == dt.timedelta(days=1)
    # A journal file holds an hour, so a line leaves within an hour of passing the bound.
    assert settings["MaxFileSec"] == "1h"
    # One file for every user, because a reader that follows several can skip a line.
    assert settings["SplitMode"] == "none"
    for key in ("SystemKeepFree", "SystemMaxFileSize", "RateLimitIntervalSec", "RateLimitBurst"):
        assert settings[key], key
    for name in ("shadow", "paper"):
        written = units.host_files(ENVIRONMENTS[name])["journald.conf.d/ithildin.conf"]
        found = dict(
            row.split("=", 1) for row in written.splitlines() if "=" in row and row[0] != "#"
        )
        assert found == dict(settings)
    assert "journald.conf.d/ithildin.conf" not in units.host_files(ENVIRONMENTS["ci"])
    assert provision.SHIP_WARN == 0.75


def test_the_install_puts_journalds_bounds_in_place_and_restarts_it(tmp_path: Path) -> None:
    import subprocess

    ran: list[list[str]] = []

    def runner(argv, env, timeout):
        ran.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    root = tmp_path / "root"
    # An image that already has a persistent journal still restarts journald for its bounds.
    (root / "var/log/journal").mkdir(parents=True)
    provision.install(ROOT / "host", "shadow", root, runner)
    placed = root / "etc/systemd/journald.conf.d/ithildin.conf"
    assert (
        placed.read_text()
        == units.host_files(ENVIRONMENTS["shadow"])["journald.conf.d/ithildin.conf"]
    )
    restart = ["systemctl", "restart", "systemd-journald"]
    assert restart in ran and ran.index(restart) < ran.index(["journalctl", "--flush"])


GIB = 1024**3


@pytest.mark.parametrize(
    ("used", "pages"),
    [(int(0.75 * 2 * GIB) - 1, False), (int(0.75 * 2 * GIB), True)],
)
def test_the_fill_pages_at_75_percent_of_the_size_bound_and_not_a_byte_below(
    tmp_path: Path, used: int, pages: bool
) -> None:
    made, told, _ = shipper(tmp_path, Store(), usage=lambda: used)
    made.report()
    assert [alarm.cause for _, alarm in alarms(told)] == (["shipper.behind"] if pages else [])


@pytest.mark.parametrize(
    ("waited", "pages"),
    [(dt.timedelta(hours=18) - dt.timedelta(seconds=1), False), (dt.timedelta(hours=18), True)],
)
def test_the_lag_pages_at_75_percent_of_the_time_bound_and_not_a_second_below(
    tmp_path: Path, waited: dt.timedelta, pages: bool
) -> None:
    store = Store()
    store.refusing = True
    made, told, _ = shipper(tmp_path, store)
    made.take(line(1, at=NOW - waited))
    made.take(line(2, at=NOW))
    assert not made.flush()
    made.report()
    assert [alarm.cause for _, alarm in alarms(told)] == (["shipper.behind"] if pages else [])


@pytest.mark.parametrize("kind", ["missing", "empty", "unreadable", "partly unreadable"])
def test_a_fill_that_cannot_be_read_reads_as_full_and_pages(tmp_path: Path, kind: str) -> None:
    folder = tmp_path / "journal"
    if kind != "missing":
        (folder / "machine").mkdir(parents=True)
    if kind == "unreadable":
        (folder / "machine" / "system.journal").write_bytes(b"x" * 100)
        (folder / "machine").chmod(0)
    if kind == "partly unreadable":
        # A readable folder beside an unreadable one would count short, so it fails whole.
        (folder / "machine" / "system.journal").write_bytes(b"x" * 100)
        (folder / "other").mkdir()
        (folder / "other" / "system.journal").write_bytes(b"x" * 100)
        (folder / "other").chmod(0)
    try:
        with pytest.raises(OSError):
            provision.journal_usage(folder)
        made, told, _ = shipper(
            tmp_path / "state", Store(), usage=lambda: provision.journal_usage(folder)
        )
        made.report()
    finally:
        for name in ("machine", "other"):
            if (folder / name).exists():
                (folder / name).chmod(0o700)
    assert [alarm.cause for _, alarm in alarms(told)] == ["shipper.behind"]
    assert told[0].startswith("fill 100%")


def test_the_fill_counts_every_journal_file_and_nothing_else(tmp_path: Path) -> None:
    (tmp_path / "machine").mkdir()
    (tmp_path / "machine" / "system.journal").write_bytes(b"x" * 100)
    (tmp_path / "machine" / "user-1000@0001.journal~").write_bytes(b"x" * 10)
    (tmp_path / "machine" / "notes.txt").write_bytes(b"x" * 1000)
    assert provision.journal_usage(tmp_path) == 110


def test_lines_the_reader_passed_over_are_counted_and_paged_with_the_entries_around_them(
    tmp_path: Path,
) -> None:
    made, told, _ = shipper(tmp_path, Store())
    made.take(line(10))
    made.take(line(11))
    assert made.counts.passed_over == 0 and alarms(told) == []
    made.take(line(15))
    assert made.counts.passed_over == 3
    ((component, alarm),) = alarms(told)
    assert component == "shipper" and alarm.cause == "shipper.behind:passed-over"
    # The numbers cannot say whether rotation or the reader lost them, so the page says neither
    # alone, and names the entries on either side, in hex as a cursor writes them.
    assert "passed over 3 lines" in alarm.reason and "entries b and f," in alarm.reason
    assert "rotation removed them first, or the reader skipped them" in alarm.reason
    # A new sequence cannot be compared with the old, so it is counted apart, and pages.
    made.take(line(1, sequence="b" * 32))
    assert made.counts.unmeasured == 1 and made.counts.passed_over == 3
    assert alarms(told)[-1][1].cause == "shipper.behind:unmeasured"


def test_a_restarted_shipper_counts_what_it_passed_over_past_its_saved_cursor(
    tmp_path: Path,
) -> None:
    first, _, _ = shipper(tmp_path, Store())
    first.take(line(10))
    assert first.flush()
    again, told, _ = shipper(tmp_path, Store())
    again.take(line(20))
    assert again.counts.passed_over == 9 and alarms(told)


def test_journalds_suppressed_lines_of_a_runtime_unit_are_counted_and_paged(
    tmp_path: Path,
) -> None:
    store = Store()
    made, told, _ = shipper(tmp_path, store)
    made.take(
        line(
            1,
            "Suppressed 1234 messages from ithildin-execution@1.service",
            "systemd-journald.service",
        )
    )
    made.take(line(2, "Suppressed 7 messages from ssh.service", "systemd-journald.service"))
    assert made.counts.suppressed == 1234
    ((_, alarm),) = alarms(told)
    assert alarm.cause == "shipper.suppressed:ithildin-execution@1.service"
    assert "an alarm line among them never paged" in alarm.reason
    assert made.flush()
    # Journald's own lines are shipped, under journald's unit.
    assert set(store.streams) == {f"systemd-journald.service/{BOOT}"}


def test_each_alarm_line_is_the_kind_the_forwarder_pages_and_names_its_runbook_row() -> None:
    for kind, cause in (
        (SHIPPER_BEHIND, "shipper.behind"),
        (SHIPPER_SUPPRESSED, "shipper.suppressed"),
        (SHIPPER_LOAD, "shipper.load"),
    ):
        written = provision.alarm_line(f"{cause}:scope", "why")
        component, alarm = Alarm.from_line(written)
        assert written == kind("why", scope="scope").line("shipper")
        assert component == "shipper" and alarm.row == kind.row and alarm.section == kind.section
        # Each page names the shipper's own lines first, which say why it is behind.
        assert alarm.first == kind.first == provision.SHIP_FIRST
    # The forwarder pages a line of the shipper's unit, by the unit journald records.
    assert runtime_component("ithildin-shipper.service") == "shipper"


def test_the_shipper_that_ship_runs_prints_each_alarm_so_the_forwarder_pages_it(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    # `ship` builds its shipper with no `tell` of a test's, so this is the line the
    # shipper's unit writes to the journal on the host.
    stopping = threading.Event()
    stopping.set()
    held = [
        line(1, "Suppressed 12 messages from ithildin-risk.service", "systemd-journald.service")
    ]

    def reader(after):
        return lambda wait: held.pop(0) if held else None

    credential = tmp_path / "credentials"
    credential.write_text(provision.credential_file(provision.Credential("K", "s", "t", NOW)))
    monkeypatch.setattr(provision, "SHIP_CREDENTIAL", credential)
    monkeypatch.setattr(provision, "SHIP_STATE", tmp_path)
    provision.ship(
        "/ithildin/shadow/host",
        "us-east-1",
        lambda request, timeout: (200, b"{}"),
        reader=reader,
        stopping=stopping,
    )
    printed = capsys.readouterr().out.splitlines()
    # The forwarder the host runs, built as its unit builds it, pushes to a stand-in topic.
    address = "https://ntfy.example/drill-topic"
    (tmp_path / "topic").write_text(f"{address}\n")
    (tmp_path / "forwarder").mkdir()
    named = tmp_path / "forwarder.toml"
    named.write_text(
        f'environment = "shadow"\npush_topic = "{tmp_path / "topic"}"\n'
        f'state = "{tmp_path / "forwarder"}"\n'
    )
    pushed: list[tuple[str, dict]] = []

    def post(to, body, headers) -> int:
        assert to == address
        pushed.append((body.decode(), headers))
        return 200

    forwarder = entry.forwarder_for(
        read_forwarder_settings({"ITHILDIN_SETTINGS": str(named)}), post=post
    )
    for n, said in enumerate(printed):
        # Each line as `journalctl --output=json` gives it, filed under the shipper's unit.
        record = {
            "__CURSOR": f"c{n}",
            "_SYSTEMD_UNIT": "ithildin-shipper.service",
            "MESSAGE": said,
            "__REALTIME_TIMESTAMP": str(int(NOW.timestamp() * 1_000_000)),
        }
        forwarder.handle(entry_of(record))
    ((body, headers),) = pushed
    kind = SHIPPER_SUPPRESSED
    # The page names the runbook's row and step, and not the count the reason gives.
    said = f"{kind.row}. {kind.step}" if kind.step else kind.row
    assert body.split("\n")[0] == f"shadow shipper: {said}"
    assert headers["Title"] == f"ithildin shadow: {kind.cause}"
    assert "dropped 12 lines" not in body
    # Only a line that is not an alarm keeps the prefix the host's page of a failed
    # provisioning unit quotes, so that page never quotes an alarm as the unit's last line.
    provision.say("the run starts")
    (status,) = capsys.readouterr().out.splitlines()
    assert status == "ithildin-provision: the run starts"
    assert all(said.startswith("ALARM ") for said in printed)


def test_a_pass_tells_systemds_watchdog_only_once_it_has_written_and_reported(
    tmp_path: Path,
) -> None:
    order: list[str] = []
    store = Store()

    def write(stream, events):
        order.append("write")
        return store.write(stream, events)

    made = provision.Shipper(
        write=write,
        state=tmp_path,
        usage=lambda: 0,
        newest=lambda: None,
        clock=lambda: NOW,
        tell=lambda said: order.append("report") if said.startswith("fill") else None,
        notify=lambda state: order.append(state.decode()),
    )
    made.step(feed([line(1), line(2)]))
    assert order == ["write", "report", "WATCHDOG=1"]


def test_the_shippers_unit_is_killed_by_the_watchdog_when_a_pass_stops_and_pages() -> None:
    unit = units.host_files(ENVIRONMENTS["shadow"])["systemd/ithildin-shipper.service"]
    rows = unit.splitlines()
    assert "Type=notify" in rows and "NotifyAccess=main" in rows
    assert f"WatchdogSec={units.SHIPPER_WATCHDOG}s" in rows
    # Past one pass's longest: its reading, its writing, and the call under way then, which
    # for a stream made again is four calls, each tried three times with its pauses.
    # The report's read of the journal's newest line takes one more call's timeout.
    call = provision.TRIES * provision.TIMEOUT + (provision.TRIES - 1) * provision.PAUSE
    writing = provision.FLUSH_BUDGET + 4 * call
    longest = provision.SHIP_EVERY + writing + provision.TIMEOUT
    assert units.SHIPPER_WATCHDOG > longest
    # A stop finishes the pass under way, drains, then writes within the same bound, before
    # systemd kills it, and only the shipper is told to stop, so its reader runs on.
    assert units.SHIPPER_STOP > longest + provision.DRAIN_SECONDS + writing
    assert f"TimeoutStopSec={units.SHIPPER_STOP}s" in rows and "KillMode=mixed" in rows
    assert "OnFailure=ithildin-alarm@%n.service" in rows and "Restart=always" in rows
    # Each failure pages through `OnFailure`, a repeat held for an hour, the fourth in a day
    # leaves it down, and systemd's default of 5 starts in 10 seconds is never passed 30
    # seconds apart.
    assert "StartLimitIntervalSec=1d" in rows and "StartLimitBurst=4" in rows
    assert "User=ithildin-shipper" in rows and "Group=ithildin-shipper" in rows
    # The file a person writes to stop it at once, which the runbook names.
    assert units.SHIPPER_STOPPED == "/var/lib/ithildin/shipper.stop"
    # It survives a reboot, as the journal and the shipper's saved place do, and lies outside
    # the one folder the shipper may write.
    assert not units.SHIPPER_STOPPED.startswith(("/run/", "/tmp/"))
    assert not units.SHIPPER_STOPPED.startswith(str(provision.SHIP_STATE) + "/")
    # Its folder is root's alone, and no path the shipper may write covers it.
    folder = units.SHIPPER_STOPPED.rsplit("/", 1)[0]
    tmpfiles = (ROOT / "host" / "shadow" / "tmpfiles.d" / "ithildin.conf").read_text()
    (made,) = [row.split() for row in tmpfiles.splitlines() if row.split()[:2] == ["d", folder]]
    assert made[3:5] == ["root", "root"] and int(made[2], 8) & 0o022 == 0
    writable = [row.split("=", 1)[1] for row in rows if row.startswith("ReadWritePaths=")]
    assert writable and all(
        folder != path and not folder.startswith(path + "/") for path in writable
    )
    assert f"ConditionPathExists=!{units.SHIPPER_STOPPED}" in rows
    runbook = (ROOT / "docs" / "what-a-person-runs.md").read_text()
    assert f"sudo touch {units.SHIPPER_STOPPED}" in runbook
    # The kill and the stop run as one line, so systemd's own restart, which may skip the
    # condition, never comes between them, and the stop runs even when the kill finds nothing.
    touch = runbook.index(f"sudo touch {units.SHIPPER_STOPPED}")
    both = runbook.index(
        "sudo systemctl kill --signal=SIGKILL ithildin-shipper.service;"
        " sudo systemctl stop ithildin-shipper.service"
    )
    assert touch < both
    # The owner's search after the restart prints stream names only, never a line.
    assert "--query 'events[].logStreamName' --output text" in runbook
    assert "contains(message" not in runbook
    # It joins the journal's readers and no other group, such as docker's, which is root's.
    assert [row for row in rows if row.startswith("SupplementaryGroups=")] == [
        "SupplementaryGroups=systemd-journal"
    ]
    # What a shipper that holds a credential could do, were it taken over.
    for row in (
        "NoNewPrivileges=yes",
        "CapabilityBoundingSet=",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "PrivateTmp=yes",
        "ReadWritePaths=/var/lib/ithildin/shipper",
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
        "CPUWeight=20",
        "MemoryMax=1G",
    ):
        assert row in rows, row
    assert (
        "ExecStart=/usr/bin/python3 /usr/lib/ithildin/ithildin_provision.py ship "
        "--log-group /ithildin/shadow/host --region us-east-1"
    ) in rows
    # It runs outside the run's target, from boot, and the start-up data enables it.
    assert not any(row.startswith("PartOf=") for row in rows)
    start = (ROOT / "infra" / "modules" / "vm" / "vm_start.sh.tftpl").read_text()
    enable = start[start.index("systemctl enable") : start.index("systemctl restart docker")]
    assert "ithildin-shipper.service" in enable


def test_a_stopped_journal_reader_ends_the_shipper_with_1_so_its_unit_pages(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    def ended(after):
        def lines(wait):
            raise provision.ShipEnded("journalctl ended with exit code 1")

        return lines

    monkeypatch.setattr(provision, "journal_reader", ended)
    monkeypatch.setattr(provision, "SHIP_STATE", tmp_path)
    # `ship` sets its own SIGTERM handler, which this test's process must not keep.
    monkeypatch.setattr(provision.signal, "signal", lambda number, handler: None)
    argv = ["ship", "--log-group", "/ithildin/shadow/host", "--region", "us-east-1"]
    assert provision.main(argv) == 1
    assert "journalctl ended with exit code 1" in capsys.readouterr().out
    monkeypatch.undo()
    lines = provision.journal_reader(None, command=("false",))
    with pytest.raises(provision.ShipEnded):
        while True:
            lines(5.0)
    stopped = provision.journal_reader(None, command=(sys.executable, "-c", "print('not json')"))
    with pytest.raises(provision.ShipEnded, match="not JSON"):
        while True:
            stopped(5.0)


def test_a_shipper_told_to_stop_drains_what_the_journal_holds_and_returns(
    tmp_path: Path, monkeypatch
) -> None:
    import threading

    stopping = threading.Event()
    stopping.set()
    held = [line(1)]
    took: list = []

    def reader(after):
        def lines(wait):
            took.append(wait)
            return held.pop(0) if held else None

        return lines

    sent: list[str] = []

    def opener(request, timeout):
        sent.append(request.get_header("X-amz-target"))
        return 200, b"{}"

    credential = tmp_path / "credentials"
    credential.write_text(provision.credential_file(provision.Credential("K", "s", "t", NOW)))
    monkeypatch.setattr(provision, "SHIP_CREDENTIAL", credential)
    monkeypatch.setattr(provision, "SHIP_STATE", tmp_path)
    provision.ship("/ithildin/shadow/host", "us-east-1", opener, reader=reader, stopping=stopping)
    # It read until the journal held nothing more, in waits of at most a second, then wrote
    # the line it read and saved its place.
    assert len(took) == 2 and all(wait <= 1.0 for wait in took)
    assert sent[-1] == "Logs_20140328.PutLogEvents"
    assert (tmp_path / "cursor").read_text().strip() == cursor(1)
    store = Store()
    made, _, _ = shipper(tmp_path, store)
    made.drain(feed([line(1), line(2)]))
    assert len(store.messages()) == 2 and made.cursor() == cursor(2)


def test_a_restarted_reader_reads_after_the_saved_cursor(tmp_path: Path) -> None:
    script = (
        "import json, sys; print(json.dumps({'__CURSOR': 'c2', '__REALTIME_TIMESTAMP': "
        "'1000000', 'MESSAGE': json.dumps(sys.argv[1:])}))"
    )
    lines = provision.journal_reader("c1", command=(sys.executable, "-c", script))
    args = json.loads(lines(10.0).message)
    assert "--after-cursor=c1" in args and "--follow" in args


def test_the_command_refuses_a_group_or_region_of_another_form(capsys) -> None:
    assert provision.main(["ship", "--log-group", "/other", "--region", "us-east-1"]) == 1
    assert provision.main(["ship", "--log-group", "/ithildin/shadow/host", "--region", "x"]) == 1
    said = capsys.readouterr().out
    assert "ship takes --log-group" in said and "ship takes --region" in said


# -- 4. a credential planted on each path that writes a traceback ----------------------------


def shipped_text(written: str) -> str:
    """What the store would hold of `written`, the text a path wrote to the host's journal."""
    events = [provision.ship_event(line(n, text)) for n, text in enumerate(written.splitlines(), 1)]
    return "\n".join(json.loads(e["message"])["message"] for e in events)


def planted_error() -> RuntimeError:
    return RuntimeError(f"a call echoed {' '.join(PLANTED)}")


def test_each_shape_of_credential_is_withheld_and_ordinary_text_is_not() -> None:
    for secret in (
        *PLANTED,
        # The shortest run withheld: 16 characters with a capital and a digit.
        "Abcdefghijklmno1",
        # An AWS secret key with no digit, which one in about 780 is, and one around a time.
        "wJalrXUtnFEMIKqMDENGbPxRfiCYEXAMPLEKEYab",
        # The same with base64's padding, which is no store key's `name=value`.
        "wJalrXUtnFEMIKqMDENGbPxRfiCYEXAMPLEKEYab==",
        # The same written as a setting, which a store key's `name=value` must not excuse.
        "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMIKqMDENGbPxRfiCYEXAMPLEKEYab",
        "x=1&token=wJalrXUtnFEMIKqMDENGbPxRfiCYEXAMPLEKEYab",
        "wJalrXUtnFEMI20261215T12ZK7MDENGbPxRfiCY",
        # A key written in JSON, whose slashes are escaped.
        "wJalrXUtnFEMI\\/K7MDENG\\/bPxRfiCYEXAMPLEKEY",
        # A key written in groups, a token's three parts, and a percent-escaped secret.
        "FAKE-Qz7X-w2Fk-9mPa-L3kV-b8Rt",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.Fk3_a-Q9zX_w7-mN2pL_kVb-8Rt",
        "fAkE%2FpLaNtEd%2BSeCrEt0123",
    ):
        assert secret not in provision.withhold_secrets(f"before {secret} after"), secret
    ordinary = [
        # One character short, and no digit.
        "Abcdefghijklmn1",
        "AbcdefghijklmnoP",
        "ThisIsAPlainCamelCaseIdentifier",
        # A long name in capitals, and a store key whose part holds a capital and no digit
        # and is 39 characters, one under the length at which a part with both cases is withheld.
        "ITHILDIN_SHIPPER_CREDENTIAL_FILE_PATH_NAME",
        "forecasts/strategy=TrendFollowingAcrossFuturesMarkets/part.parquet",
        # Forty capitals with no digit, and one character short of a run withheld with none.
        "ABCDEFGHIJKLMNOPQRSTUVWXYZABCDEFGHIJKLMN",
        "wJalrXUtnFEMIKqMDENGbPxRfiCYEXAMPLEKEYa",
        "urllib3.exceptions.MaxRetryError: HTTPSConnectionPool(host='api.schwabapi.com')",
        "botocore.exceptions.EndpointConnectionError",
        # The platform's decision times, order ids, store keys and stop records.
        "decision 20261215T143000Z halted",
        "order ith-mom-20261215T143000Z-01 sent",
        "wrote runs/shadow-1/20261215/20261215T143000Z/risk/result",
        "stops/20261215T143000123456Z-abcd1234.json",
        "runs/shadow-1/20261215T14Z/plan",
        "sha256:" + "ab" * 32,
        BOOT,
        "ithildin-execution@1.service",
        "arn:aws:iam::000000000000:role/ithildin-shadow-execution",
        '  File "/usr/lib/python3/dist-packages/botocore/client.py", line 1021',
        "KeyError: 'decision'",
        "2026-12-15T15:00:00Z",
    ]
    for text in ordinary:
        assert provision.withhold_secrets(text) == text


def test_the_traceback_paths_of_the_sweep_are_the_ones_planted_here() -> None:
    """Re-sweep: a new path that writes a whole traceback joins this test or the next."""
    whole = re.compile(r"format_exception|print_exception|print_exc|format_exc|exc_info=")
    found = sorted(
        (str(path.relative_to(ROOT / "src")), "exc_info=" in text)
        for path in (ROOT / "src").rglob("*.py")
        for text in path.read_text().splitlines()
        if whole.search(text)
    )
    assert [place for place, logged in found if not logged] == [
        "ithildinruntime/execution/lone_leg.py",
        "ithildinruntime/execution/switch.py",
        "ithildinruntime/execution/sync_thread.py",
        "ithildinruntime/runtime/execution_worker.py",
        "ithildinruntime/runtime/execution_worker.py",
    ]
    # Each of these logs through `logging`, which the next test plants through.
    assert sorted({place for place, logged in found if logged}) == [
        "ithildinruntime/data/mirror.py",
        "ithildinruntime/data/sealed.py",
        "ithildinruntime/data/segments.py",
    ]


def test_a_credential_in_a_logged_traceback_reaches_no_shipped_line() -> None:
    import logging

    try:
        raise planted_error()
    except RuntimeError as error:
        record = logging.getLogger("ithildinruntime.data.mirror").makeRecord(
            "ithildinruntime.data.mirror",
            logging.ERROR,
            __file__,
            1,
            "the mirror's copy of %s failed",
            ("a key",),
            (type(error), error, error.__traceback__),
        )
    # The form Python's last resort writes to stderr, which the journal holds.
    written = logging.Formatter().format(record)
    assert PLANTED[0] in written and "Traceback" in written
    shipped = shipped_text(written)
    assert "RuntimeError" in shipped and not any(secret in shipped for secret in PLANTED)


def test_a_credential_in_the_pulls_traceback_reaches_no_shipped_line(capsys, monkeypatch) -> None:
    from ithildinruntime.runtime.execution_worker import _run_start
    from tests.test_account_check import owing

    made, _ = owing()

    def broken(view, report) -> str:
        raise planted_error()

    monkeypatch.setattr(made.account, "pull_owed", broken)

    class Loop:
        def wait_started(self, timeout=None) -> bool:
            return True

    _run_start(lambda ending, wait: (), made.account, "step", Loop(), threading.Event(), True)  # type: ignore[arg-type]
    written = capsys.readouterr().err
    assert PLANTED[0] in written and "RuntimeError" in written
    shipped = shipped_text(written)
    assert "RuntimeError" in shipped and not any(secret in shipped for secret in PLANTED)


def test_a_credential_in_the_starts_traceback_reaches_no_shipped_line(capsys) -> None:
    from ithildinruntime.runtime.execution_worker import _run_start
    from tests.test_account_check import owing

    made, _ = owing()

    class Loop:
        def wait_started(self, timeout=None) -> bool:
            return True

    def start(ending, wait):
        raise planted_error()

    _run_start(start, made.account, "step", Loop(), threading.Event(), False)  # type: ignore[arg-type]
    written = capsys.readouterr().err
    assert PLANTED[1] in written
    shipped = shipped_text(written)
    assert "RuntimeError" in shipped and not any(secret in shipped for secret in PLANTED)


def test_a_credential_in_the_kill_switchs_traceback_reaches_no_shipped_line(
    capsys, monkeypatch
) -> None:
    from ithildinruntime.core import Halt
    from ithildinruntime.execution.account import Account
    from tests.test_kill_switch import pull, resting, switch

    made = resting()
    pull(made)

    def broken(self, report):
        raise planted_error()

    monkeypatch.setattr(Account, "settle", broken)
    with pytest.raises(Halt):
        switch(made)(lambda: None)
    written = capsys.readouterr().err
    assert PLANTED[2] in written
    shipped = shipped_text(written)
    assert "RuntimeError" in shipped and not any(secret in shipped for secret in PLANTED)


def test_a_credential_in_the_sync_threads_traceback_reaches_no_shipped_line(monkeypatch) -> None:
    from ithildinruntime.execution.sync_thread import _write_traceback

    err = io.StringIO()
    monkeypatch.setattr("sys.stderr", err)
    try:
        raise planted_error()
    except RuntimeError as error:
        _write_traceback(error)
    written = err.getvalue()
    assert PLANTED[3] in written
    shipped = shipped_text(written)
    assert "RuntimeError" in shipped and not any(secret in shipped for secret in PLANTED)


def test_a_credential_in_the_lone_leg_checks_traceback_reaches_no_shipped_line(capsys) -> None:
    from ithildinruntime.execution.lone_leg import LoneLegCheck

    class Broken(LoneLegCheck):
        def __init__(self) -> None:
            pass

        def __call__(self) -> None:
            raise planted_error()

    Broken().run(lambda seconds: True)
    written = capsys.readouterr().err
    assert PLANTED[3] in written
    shipped = shipped_text(written)
    assert "RuntimeError" in shipped and not any(secret in shipped for secret in PLANTED)


def test_an_uncaught_traceback_and_a_logged_one_are_withheld_the_same_way() -> None:
    """Every traceback reaches the journal as text, whichever path wrote it."""
    try:
        raise planted_error()
    except RuntimeError as error:
        written = "".join(traceback.format_exception(error))
    shipped = shipped_text(textwrap.dedent(written))
    assert not any(secret in shipped for secret in PLANTED)


# -- 2 and 5. no role reads, changes or deletes a line, and only the shipper writes ----------

READS = ("logs:GetLogEvents", "logs:FilterLogEvents", "logs:StartQuery", "logs:StartLiveTail")
CHANGES = (
    "logs:DeleteLogGroup",
    "logs:DeleteLogStream",
    "logs:PutRetentionPolicy",
    "logs:DeleteRetentionPolicy",
    "logs:CreateLogGroup",
)


def _allows(statement: dict, action: str) -> bool:
    if statement["Effect"] != "Allow" or "Action" not in statement:
        return False
    listed = statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]]
    return any(
        re.fullmatch(re.escape(p).replace(r"\*", ".*"), action, re.IGNORECASE) for p in listed
    )


@pytest.mark.parametrize("path", sorted(ROOT.glob("infra/**/tests/policies/**/*.json")))
def test_no_role_reads_a_log_line_or_changes_a_group(path: Path) -> None:
    for statement in json.loads(path.read_text()).get("Statement", []):
        for action in (*READS, *CHANGES):
            assert not _allows(statement, action), (path.name, statement.get("Sid"), action)


@pytest.mark.parametrize("environment", ["shadow", "paper"])
def test_only_the_shipper_writes_the_host_group(environment: str) -> None:
    group = f"/ithildin/{environment}/host"
    writers = [
        path.stem
        for path in sorted((POLICIES / environment).glob("*.json"))
        for statement in json.loads(path.read_text())["Statement"]
        if _allows(statement, "logs:PutLogEvents")
        and any(group in r or r.endswith("log-group:*") for r in statement["Resource"])
    ]
    assert writers == ["shipper"]


# -- 6. each group has an end date and an owner ---------------------------------------------


def test_each_log_group_the_bootstrap_makes_has_an_end_date_and_names_its_owner() -> None:
    text = (ROOT / "infra" / "modules" / "bootstrap" / "logs.tf").read_text()
    groups = re.findall(r'resource "aws_cloudwatch_log_group" "(\w+)" \{(.*?)\n\}', text, re.S)
    assert [name for name, _ in groups] == ["host", "image"]
    for _, body in groups:
        assert "retention_in_days = var.log_retention_days" in body
        assert "tags              = local.log_tags" in body
    assert '"ithildin:owner" = "owner"' in text
    assert '"/aws/imagebuilder/ithildin-${local.environment}-vm"' in text
    image = (ROOT / "infra" / "modules" / "vm" / "vm_image.tf").read_text()
    assert 'log_group_name = "/aws/imagebuilder/${local.vm_name}"' in image


# -- 7 and 9. its own process, and its own role's credential --------------------------------


def test_the_shipper_runs_apart_from_the_forwarder_under_its_own_user() -> None:
    files = units.host_files(ENVIRONMENTS["shadow"])
    assert "ship" not in files["systemd/ithildin-forwarder.service"]
    assert units.HOST_USERS["shipper"] not in units.USERS.values()
    sysusers = files["sysusers.d/ithildin.conf"]
    assert f"u ithildin-shipper {units.HOST_USERS['shipper']}" in sysusers
    tmpfiles = files["tmpfiles.d/ithildin.conf"]
    assert "d /run/ithildin/own/shipper 0700 ithildin-shipper ithildin-shipper -" in tmpfiles
    assert "d /var/lib/ithildin/shipper 0700 ithildin-shipper ithildin-shipper -" in tmpfiles
    assert provision.SHIP_CREDENTIAL == provision.RUN / "own" / "shipper" / "credentials"
    assert "shipper" not in provision.NO_ROLE and "shipper" in provision.NO_SETTINGS


def test_the_shipper_reads_the_credential_file_credentials_writes(tmp_path: Path) -> None:
    held = provision.Credential("AKID", "secret", "token", NOW)
    path = tmp_path / "credentials"
    path.write_text(provision.credential_file(held))
    read = provision.read_credential(path, NOW)
    assert (read.access_key, read.secret_key, read.token) == ("AKID", "secret", "token")
    with pytest.raises(provision.Failed, match="cannot be read"):
        provision.read_credential(tmp_path / "absent", NOW)


# -- 8. at least once, with the cursor ------------------------------------------------------


def test_a_refused_write_keeps_the_lines_and_the_cursor_and_a_restart_sends_them_again(
    tmp_path: Path,
) -> None:
    store = Store()
    made, _, _ = shipper(tmp_path, store)
    made.take(line(1, "first"))
    assert made.flush() and made.cursor() == cursor(1)
    store.refusing = True
    made.take(line(2, "second"))
    assert not made.flush()
    assert made.cursor() == cursor(1) and [p.message for p in made.pending] == ["second"]
    # A shipper that dies here restarts from the saved cursor and sends the line again.
    store.refusing = False
    again, _, _ = shipper(tmp_path, store)
    assert again.cursor() == cursor(1)
    again.take(line(2, "second"))
    assert again.flush()
    assert [m["message"] for m in store.messages()] == ["first", "second"]
    assert [m["cursor"] for m in store.messages()] == [cursor(1), cursor(2)]


def test_a_line_written_twice_carries_one_cursor_and_two_lines_of_one_text_carry_two(
    tmp_path: Path,
) -> None:
    store = Store()
    made, _, _ = shipper(tmp_path, store)
    for n in (1, 2):
        made.take(line(n, "same text"))
    assert made.flush()
    cursors = [m["cursor"] for m in store.messages()]
    assert len(set(cursors)) == 2


def test_each_batch_keeps_inside_put_log_events_limits(tmp_path: Path) -> None:
    store = Store()
    made, _, _ = shipper(tmp_path, store)
    big = "x" * 300_000
    made.take(line(1, big))
    for n in range(2, 12):
        made.take(line(n, "y" * 150_000))
    assert made.flush()
    events = store.streams[f"ithildin-data@1.service/{BOOT}"]
    assert all(len(e["message"].encode()) + 26 <= 262_144 for e in events)
    assert "[cut short]" in json.loads(events[0]["message"])["message"]


def test_a_stream_is_written_in_the_order_of_its_times(tmp_path: Path) -> None:
    store = Store()
    made, _, _ = shipper(tmp_path, store)
    made.take(line(1, "later", at=NOW))
    made.take(line(2, "earlier", at=NOW - dt.timedelta(seconds=1)))
    assert made.flush()
    stamps = [e["timestamp"] for e in store.streams[f"ithildin-data@1.service/{BOOT}"]]
    assert stamps == sorted(stamps)


def test_the_store_makes_a_new_stream_once_and_reads_what_it_refused() -> None:
    calls: list[str] = []

    class Answers:
        def __init__(self) -> None:
            self.region = "us-east-1"

        def call(self, service, url, *, method="GET", body=b"", **headers):
            action = headers["X-Amz-Target"].split(".")[-1]
            calls.append(action)
            if action == "PutLogEvents" and calls.count("PutLogEvents") == 1:
                return 400, b'{"__type":"ResourceNotFoundException"}'
            if action == "CreateLogStream" and calls.count("CreateLogStream") == 2:
                return 400, b'{"__type":"ResourceAlreadyExistsException"}'
            if action == "PutLogEvents":
                return 200, b'{"rejectedLogEventsInfo":{"tooOldLogEventEndIndex":0}}'
            return 200, b"{}"

    logs = provision.Logs(Answers(), "/ithildin/shadow/host")  # type: ignore[arg-type]
    event = {"timestamp": 1, "message": "m"}
    assert logs.put("s", [event, event]) == 1
    assert calls == ["CreateLogStream", "PutLogEvents", "CreateLogStream", "PutLogEvents"]
    assert logs.put("s", [event]) == 1
    assert calls[-1] == "PutLogEvents" and calls.count("CreateLogStream") == 2
    assert (
        provision.refused_events(b'{"rejectedLogEventsInfo":{"tooNewLogEventStartIndex":1}}', 3)
        == 2
    )


# -- a reader that stalls, a store that answers slowly, and what a page says ----------------


def test_a_reader_that_stalls_behind_the_journal_reads_as_behind_and_pages(tmp_path: Path) -> None:
    made, told, _ = shipper(
        tmp_path, Store(), newest=lambda: line(9, at=NOW), now=NOW + dt.timedelta(seconds=1)
    )
    made.take(line(1, at=NOW - dt.timedelta(hours=18)))
    assert made.flush()
    # Nothing waits to be written, yet the journal holds a line 18 hours past the last read.
    made.report()
    assert [alarm.cause for _, alarm in alarms(told)] == ["shipper.behind"]
    # A reader at the journal's newest line is not behind, however old that line is.
    (tmp_path / "b").mkdir()
    made, told, _ = shipper(tmp_path / "b", Store(), newest=lambda: line(1, at=NOW))
    made.take(line(1, at=NOW - dt.timedelta(days=3)))
    assert made.flush()
    made.report()
    assert alarms(told) == []


def test_a_reader_that_has_read_nothing_counts_from_the_shippers_start(tmp_path: Path) -> None:
    times = iter([NOW, NOW + dt.timedelta(hours=18)])
    made = provision.Shipper(
        write=Store().write,
        state=tmp_path,
        usage=lambda: 0,
        newest=lambda: line(9, at=NOW + dt.timedelta(hours=18)),
        clock=lambda: next(times),
        tell=(told := []).append,
        notify=lambda state: None,
    )
    made.report()
    assert [alarm.cause for _, alarm in alarms(told)] == ["shipper.behind"]


def test_a_newest_line_already_passed_reads_as_not_behind(tmp_path: Path) -> None:
    # The journal's newest line sits behind the last line read, as after the reader passed it.
    made, told, _ = shipper(
        tmp_path, Store(), newest=lambda: line(3, at=NOW + dt.timedelta(days=2))
    )
    made.take(line(5, at=NOW - dt.timedelta(days=1)))
    assert made.flush()
    made.report()
    assert alarms(told) == []


def test_a_newest_line_that_cannot_be_read_reads_as_behind(tmp_path: Path) -> None:
    def broken():
        raise OSError("journalctl ended with exit code 1")

    made, told, _ = shipper(tmp_path, Store(), newest=broken)
    made.report()
    assert [alarm.cause for _, alarm in alarms(told)] == ["shipper.behind"]


def test_the_journals_newest_line_is_read_from_journalctl() -> None:
    script = (
        "import json; print(json.dumps({'__CURSOR': 's=a;i=9', '__REALTIME_TIMESTAMP': "
        "'1000000', 'MESSAGE': 'x'}))"
    )
    newest = provision.journal_newest((sys.executable, "-c", script))
    assert newest is not None and newest.cursor == "s=a;i=9"
    assert provision.journal_newest((sys.executable, "-c", "pass")) is None
    # An entry that is not the journal's JSON reads as a failure, which the report reads as behind.
    with pytest.raises(OSError):
        provision.journal_newest((sys.executable, "-c", "print('{')"))
    with pytest.raises(OSError):
        provision.journal_newest(("false",))


def test_a_slow_store_leaves_what_it_has_not_written_for_the_next_pass(tmp_path: Path) -> None:
    clock = iter([0.0, 0.0, 0.0, provision.FLUSH_BUDGET])
    store = Store()
    made, _, _ = shipper(tmp_path, store, monotonic=lambda: next(clock))
    made.take(line(1, unit="ithildin-data@1.service"))
    made.take(line(2, unit="ithildin-risk@1.service"))
    assert not made.flush()
    assert len(store.streams) == 1 and len(made.pending) == 1
    # Nothing read is unwritten only once the next pass writes it, so the cursor waits.
    assert made.cursor() is None


def test_a_page_of_a_store_that_refuses_names_its_refusal(tmp_path: Path) -> None:
    store = Store()
    store.refusing = True
    made, told, _ = shipper(tmp_path, store)
    made.take(line(1, at=NOW - dt.timedelta(hours=18)))
    assert not made.flush()
    made.report()
    ((_, alarm),) = alarms(told)
    assert "503 ServiceUnavailable" in alarm.reason


def test_the_report_says_how_fast_lines_are_shipped(tmp_path: Path) -> None:
    tick = [0.0]
    made, told, _ = shipper(tmp_path, Store(), monotonic=lambda: tick[0])
    for n in range(1, 21):
        made.take(line(n))
    assert made.flush()
    tick[0] = 10.0
    made.report()
    assert "2.0 lines a second shipped" in told[0]


def test_the_cursor_file_only_the_shipper_reads(tmp_path: Path) -> None:
    made, _, _ = shipper(tmp_path, Store())
    made.take(line(1))
    assert made.flush()
    assert (tmp_path / "cursor").stat().st_mode & 0o777 == 0o600


def test_each_write_reads_the_credential_file_again(tmp_path: Path) -> None:
    signed: list[str] = []

    class Answers:
        region = "us-east-1"
        credential = None

        def call(self, service, url, *, method="GET", body=b"", **headers):
            signed.append(self.credential.access_key)
            return 200, b"{}"

    logs = provision.Logs(Answers(), "/ithildin/shadow/host")  # type: ignore[arg-type]
    path = tmp_path / "credentials"
    write = provision.ship_writer(logs, path, clock=lambda: NOW)
    for key in ("FIRSTKEY", "SECONDKEY"):
        path.write_text(provision.credential_file(provision.Credential(key, "s", "t", NOW)))
        write("s", [{"timestamp": 1, "message": "m"}])
    assert signed[-1] == "SECONDKEY" and "FIRSTKEY" in signed


def test_the_write_budget_is_checked_before_each_call_within_one_stream(tmp_path: Path) -> None:
    clock = iter([0.0, 0.0, 0.0, provision.FLUSH_BUDGET])
    store = Store()
    made, _, _ = shipper(tmp_path, store, monotonic=lambda: next(clock))
    big = "x" * provision.EVENT_BYTES
    for n in range(1, 13):
        made.take(line(n, big))
    first, *rest = provision.parts(made.pending)
    assert rest
    assert not made.flush()
    # The first call wrote its lines, and the rest wait for the next pass.
    assert len(store.messages()) == len(first)
    assert [held.cursor for held in made.pending] == [held.cursor for part in rest for held in part]


def test_a_reader_that_ends_during_the_drain_still_has_its_lines_written(tmp_path: Path) -> None:
    store = Store()
    made, _, _ = shipper(tmp_path, store)
    queue = [line(1), line(2)]

    def lines(wait):
        if queue:
            return queue.pop(0)
        raise provision.ShipEnded("journalctl ended with exit code 0")

    made.drain(lines)
    assert len(store.messages()) == 2 and made.cursor() == cursor(2)


def test_a_call_holds_at_most_put_log_events_count_of_lines(monkeypatch) -> None:
    # Lines this short fill the call's byte limit first, so the count is tried alone.
    monkeypatch.setattr(provision, "BATCH_BYTES", 10**9)
    held = [line(n) for n in range(1, provision.BATCH_EVENTS + 2)]
    assert [len(part) for part in provision.parts(held)] == [provision.BATCH_EVENTS, 1]
    assert provision.parts([]) == []


@pytest.mark.parametrize(("lines", "pages"), [(59_999, False), (60_000, True)])
def test_a_rate_at_the_planning_level_pages(tmp_path: Path, lines: int, pages: bool) -> None:
    # The units' rate comes from the journal's sequence numbers a minute apart.
    tick = [0.0]
    places = iter([line(1, at=NOW), line(1 + lines, at=NOW)])
    made, told, _ = shipper(
        tmp_path, Store(), newest=lambda: next(places), monotonic=lambda: tick[0]
    )
    for _ in range(2):
        tick[0] += 60.0
        made.report()
    assert provision.SHIP_PLAN_RATE == 1_000
    assert [alarm.cause for _, alarm in alarms(told)] == (["shipper.load"] if pages else [])
    assert (
        f"{lines / 60:.1f} lines a second written to the journal" in told[-1 if not pages else -2]
    )
    # The first report has no minute before it to measure.
    assert "not measured lines a second written" in told[0]


def test_a_catch_up_after_an_outage_does_not_page_the_rate(tmp_path: Path) -> None:
    # The shipper writes a backlog fast while the units write little, which is no load.
    tick = [0.0]
    made, told, _ = shipper(
        tmp_path, Store(), newest=lambda: line(5, at=NOW), monotonic=lambda: tick[0]
    )
    made.report()
    made.counts.shipped = 600_000
    tick[0] = 60.0
    made.report()
    assert alarms(told) == []
    assert "10000.0 lines a second shipped" in told[-1]


def test_a_drain_that_finds_a_calls_worth_held_writes_once(tmp_path: Path, monkeypatch) -> None:
    # A store too slow to have written before the stop leaves a call's worth held, and the
    # drain then reads nothing more and writes once, so the stop keeps inside its bound.
    monkeypatch.setattr(provision, "BATCH_EVENTS", 2)
    calls: list[int] = []
    store = Store()

    def write(stream, events):
        calls.append(len(events))
        return store.write(stream, events)

    made = provision.Shipper(
        write=write,
        state=tmp_path,
        usage=lambda: 0,
        newest=lambda: None,
        clock=lambda: NOW,
        tell=lambda said: None,
        notify=lambda state: None,
    )
    made.take(line(1))
    took = feed([line(2), line(3), line(4)])
    made.drain(took)
    assert calls == [2] and took(0.0) == line(3)


def test_a_new_journal_sequence_gives_no_rate(tmp_path: Path) -> None:
    # Numbers from two sequences cannot be compared, so the minute reads no rate at all.
    tick = [0.0]
    places = iter([line(1, at=NOW), line(500_000, at=NOW, sequence="b" * 32)])
    made, told, _ = shipper(
        tmp_path, Store(), newest=lambda: next(places), monotonic=lambda: tick[0]
    )
    for _ in range(2):
        tick[0] += 60.0
        made.report()
    assert not any(cause == "shipper.load" for cause in (a.cause for _, a in alarms(told)))
    assert "not measured lines a second written" in told[-1]


def test_reports_keep_their_minute_when_the_wall_clock_steps_back(tmp_path: Path) -> None:
    # A clock set back an hour leaves the report's minute, timed on the monotonic clock, alone.
    wall = iter([NOW] + [NOW - dt.timedelta(hours=1)] * 10)
    tick = [0.0]
    told: list[str] = []
    made = provision.Shipper(
        write=Store().write,
        state=tmp_path,
        usage=lambda: 0,
        newest=lambda: None,
        clock=lambda: next(wall, NOW - dt.timedelta(hours=1)),
        tell=told.append,
        notify=lambda state: None,
        monotonic=lambda: tick[0],
    )
    for _ in range(3):
        made.step(feed([]))
        tick[0] += provision.REPORT_EVERY
    assert sum(said.startswith("fill ") for said in told) == 3
    # Half a minute later, no report is due.
    tick[0] -= provision.REPORT_EVERY / 2
    made.step(feed([]))
    assert sum(said.startswith("fill ") for said in told) == 3


# -- the runbook's drills of the three alarms on paper ----------------------------------------


def _paper_drill(name: str) -> str:
    """The runbook's steps for one of the shipper's drills, by its heading's words."""
    text = (ROOT / "docs" / "what-a-person-runs.md").read_text()
    section = text.split("### Drill the log shipper's alarms on paper\n", 1)[1]
    section = section.split("\n### ", 1)[0]
    return section.split(f"#### {name}\n", 1)[1].split("\n#### ", 1)[0]


def _greps(section: str, unit: str = "ithildin-shipper.service") -> list[re.Pattern[str]]:
    """Each filter the section's reads of a unit's own lines pass them through."""
    rows = [row for row in section.splitlines() if f"-u {unit}" in row]
    found = [re.search(r"\| grep (?:-E )?(?:'([^']+)'|(\w+))", row) for row in rows]
    assert rows and all(found), rows
    return [re.compile(match.group(1) or match.group(2)) for match in found if match]


def _printed(tmp_path: Path, **given) -> provision.Shipper:
    """A shipper that prints each line as it does on the host, for `capsys` to read."""
    given = {"write": Store().write, "newest": lambda: None, "clock": lambda: NOW} | given
    return provision.Shipper(state=tmp_path, usage=lambda: 0, notify=lambda _: None, **given)


def _names_its_page(drill: str, said: list[str]) -> None:
    """The drill names the title of the page its one alarm line sends, and so does the table."""
    (alarm,) = [row for row in said if row.startswith("ALARM ")]
    component, sent = Alarm.from_line(alarm)
    title = f"`{page_of('paper', component, sent).title}`"
    assert f"titled {title}" in drill
    text = (ROOT / "docs" / "what-a-person-runs.md").read_text()
    (row,) = [row for row in text.splitlines() if row.startswith("| `shipper-") and title in row]
    name = row.split("`")[1]
    assert name == sent.cause.partition(":")[0].replace(".", "-")
    record = f"drill record --account paper1 --drill {name} "
    assert record in _paper_drill("Record the shipper's drills")


def test_the_suppressed_drills_flood_passes_journalds_limit_and_the_shipper_pages_it(
    tmp_path: Path, capsys
) -> None:
    drill = _paper_drill("Drill the suppressed-lines alarm")
    flood = re.search(r"--unit=(\S+) bash -c 'seq (\d+); sleep (\d+); echo ", drill)
    assert flood is not None
    unit, count, wait = flood[1], int(flood[2]), int(flood[3])
    settings = units.JOURNAL_SETTINGS
    # journald multiplies its limit by (k - 16) / 4, where k is the whole base-2 log of the
    # journal's room in bytes, which never passes the journal's own bound.
    most, now = (
        int(settings["RateLimitBurst"]) * (room.bit_length() - 1 - 16) // 4
        for room in (provision.JOURNAL_MAX_USE, provision.JOURNAL_MAX_USE - 1)
    )
    assert f"It is {now:,} while 1 to 2 GiB is left" in drill and f"{most:,} at most" in drill
    assert count > most
    # journald says what it dropped only at the unit's next line after its window ends.
    assert wait > int(settings["RateLimitIntervalSec"].removesuffix("s"))
    # The shipper pages a unit it ships, and the forwarder pages none of the flood's own lines.
    for name in (unit, *re.findall(r"such as `(ithildin-[a-z0-9.-]+)`", drill)):
        assert provision.SHIPPED_UNIT.fullmatch(name) and runtime_component(name) is None, name
    # Each read of the journal finds the line it is there for.
    journald, dropped = provision.JOURNALD_UNIT, count - now
    assert f"{dropped:,}" in drill
    suppressed = f"Suppressed {dropped} messages from {unit}"
    assert all(found.search(suppressed) for found in _greps(drill, journald))
    _printed(tmp_path).take(line(1, suppressed, journald))
    said = capsys.readouterr().out.splitlines()
    assert all(any(found.search(row) for row in said) for found in _greps(drill))
    assert f"names the cause `shipper.suppressed:{unit}`" in drill
    assert Alarm.from_line(said[0])[1].cause == f"shipper.suppressed:{unit}"
    _names_its_page(drill, said)


def test_the_load_drills_units_pass_the_planning_rate_and_none_passes_journalds_limit(
    tmp_path: Path, capsys
) -> None:
    drill = _paper_drill("Drill the load alarm")
    made = re.search(
        r"for n in ([\d ]+); do sudo systemd-run --unit=(\S+) "
        r"bash -c 'for s in \{1\.\.(\d+)\}; do seq (\d+); sleep 1; done'; done",
        drill,
    )
    assert made is not None
    writers, seconds, rate = made[1].split(), int(made[3]), int(made[4])
    assert len(writers) >= 4 and rate <= 300
    # Each turn of a unit's loop takes a little over its second, so the rate leaves room.
    assert len(writers) * rate >= 1.2 * provision.SHIP_PLAN_RATE
    settings = units.JOURNAL_SETTINGS
    window = int(settings["RateLimitIntervalSec"].removesuffix("s"))
    assert rate * window < int(settings["RateLimitBurst"])
    # Three minutes hold a whole minute between two reports, whenever the reports fall.
    assert seconds >= 3 * provision.REPORT_EVERY
    unit = made[2].replace("$n", "1")
    assert not provision.SHIPPED_UNIT.fullmatch(unit)
    # The stop, the count of the units' own lines and the read for a suppressed line all name
    # the units the drill starts. That last read expects nothing, so a wrong name would pass it.
    named = re.findall(r"(?:systemctl stop|journalctl -u) '([^']+)'", drill)
    assert len(named) == 2 and all(fnmatch.fnmatchcase(unit, name) for name in named), named
    (found,) = _greps(drill, provision.JOURNALD_UNIT)
    assert found.search(f"Suppressed 1 messages from {unit}")
    # The count is by the minute, since a longer one passes the rate however slow the units are.
    assert "-o short-iso | cut -c1-16 | sort | uniq -c\n" in drill
    assert f"{provision.SHIP_PLAN_RATE * 60:,.0f} or more" in drill
    # The read of the shipper's lines finds the report past the rate and the alarm after it.
    tick = [0.0]
    places = iter([line(1), line(1 + 60 * len(writers) * rate)])
    host = _printed(tmp_path, newest=lambda: next(places), monotonic=lambda: tick[0])
    host.report()
    capsys.readouterr()
    tick[0] = 60.0
    host.report()
    said = capsys.readouterr().out.splitlines()
    (read,) = _greps(drill)
    assert len(said) == 2 and all(read.search(row) for row in said)
    assert "lines a second written to the journal" in said[0] and "ALARM shipper" in said[1]
    assert "names the cause `shipper.load`" in drill
    _names_its_page(drill, said)


def test_the_lag_drills_rule_refuses_the_shipper_alone_and_goes_before_a_day_passes() -> None:
    drill = _paper_drill("Drill the lag alarm")
    rule = "OUTPUT -m owner --uid-owner ithildin-shipper -j REJECT"
    where = rule.replace("OUTPUT ", "OUTPUT 1 ")
    # The timer holds a clock time. A count of hours starts again when the pin step reloads systemd.
    timer = re.search(
        r"""--on-calendar="\$\(date -u -d '\+(\d+) hours' '\+%F %T UTC'\)" """
        r"--unit (\S+) /usr/sbin/iptables -w 30 -D (.+?) &&",
        drill,
    )
    assert timer is not None and timer[3] == rule
    # The timer leaves the lag time to page, and ends the refusal before the store refuses a
    # batch whose lines span a day.
    pages = provision.SHIP_LAG_BOUND * provision.SHIP_WARN
    hours = dt.timedelta(hours=int(timer[1]))
    assert pages < hours < dt.timedelta(hours=23)
    # The table's times follow from the start its title gives, and the wait for the page ends
    # before the timer. The read for the alarm's first line reaches back past it from then.
    start = re.search(r"for a refusal started at (\d\d:\d\d)", drill)
    ends_at = re.search(r"by (\d\d:\d\d), delete it all the same", drill)
    back = re.search(r"--since -(\d+)h \| grep 'ALARM shipper' \| head -1", drill)
    assert start and ends_at and back
    began = dt.datetime.fromisoformat(f"2026-12-15T{start[1]}")
    waited = dt.datetime.fromisoformat(f"2026-12-16T{ends_at[1]}")
    alarm, ended = began + pages, began + hours
    assert waited - dt.timedelta(hours=int(back[1])) < alarm < waited < ended
    whens = re.findall(r"^\| (?:About )?(\d\d:\d\d)", drill, re.MULTILINE)
    assert [whens[0], whens[1], whens[-1]] == [f"{at:%H:%M}" for at in (began, alarm, ended)]
    assert f"after {timer[1]} hours" in drill
    # The rule goes in once the timer runs, and only where it does not stand already.
    assert (
        f"-D {rule} && {{ sudo iptables -w 30 -C {rule} 2>/dev/null "
        f"|| sudo iptables -w 30 -I {where}; }}\n"
    ) in drill
    ends = f"\n   sudo iptables -w 30 -D {rule}\n   sudo systemctl stop {timer[2]}.timer\n"
    assert drill.count(ends) == 2
    # The command that puts back the metadata service's rule is the firewall step's own.
    tool, (chain, *kept) = provision.firewall_rules()[0]
    assert f"\n   sudo {tool} -w 30 -I {chain} 1 {' '.join(kept)}\n" in drill
    assert f"systemctl reset-failed {timer[2]}.service {timer[2]}.timer\n" in drill
    assert f"--uid-owner {units.HOST_USERS['shipper']} -j REJECT" in drill


def test_the_lag_drill_reads_the_lines_a_refused_shipper_writes(tmp_path: Path, capsys) -> None:
    # The shipper refused by the drill's rule, driven here with a connection refused at once.
    def refused(request, timeout):
        raise ConnectionRefusedError

    aws = provision.Aws(
        "us-east-1", provision.Credential("K", "s", "t", NOW), opener=refused, pause=lambda _: None
    )
    now = NOW + provision.SHIP_LAG_BOUND * provision.SHIP_WARN
    write = provision.Logs(aws, "/ithildin/paper/host").put
    made = _printed(tmp_path, write=write, clock=lambda: now)
    made.step(feed([line(1)]))
    said = capsys.readouterr().out.splitlines()
    drill = _paper_drill("Drill the lag alarm")
    refusal = re.search(r"The shipper's lines read `([^`]+)`", drill)
    assert refusal is not None and f"ithildin-provision: {refusal[1]}" in said
    for found in _greps(drill):
        assert [row for row in said if found.search(row)], found.pattern
    (alarm,) = [row for row in said if row.startswith("ALARM ")]
    assert refusal[1].split(": ", 1)[1] in alarm
    _names_its_page(drill, said)
    report = _greps(_paper_drill("Before the shipper's drills"))
    assert [row for row in said if report[0].search(row)] == [
        row for row in said if "passed over unread" in row
    ]
