"""The log store's shipper, `ship` in host/ithildin_provision.py, as #644's rules ask.

1. Each line is filed under the unit journald recorded for it, never a name the line gives.
2. The shipper's role, and every other role, cannot read, change or delete a line in the log
   group, or a retention, which tests/test_shadow_bootstrap.py's rows and the policy test here hold.
3. The journal is the buffer, with a written bound in size and in time. Its fill pages at 75%
   of the bound and a line's wait at an hour, and not one step below, a reading that fails
   reads as full, both kinds of drop are counted and paged, and a shipper that stops ends in a
   page.
4. A fake credential planted on each path that writes a whole traceback reaches no shipped line.
5. Only the owner reads the store: no role's policy allows a read of a log line.
6. Each log group the bootstrap makes has an end date and names its owner.
7. Shipping runs in its own process, apart from the forwarder's loop.
8. A line reaches the store at least once, and carries its cursor.
9. The shipper's credential is its own role's, which `credentials` writes.
10. Lines the store refuses are saved in the bucket, and the shipper on any VM sends them once
   the store takes lines again, as #972 asks. A line's wait pages wherever it waits.
"""

from __future__ import annotations

import datetime as dt
import fnmatch
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
import threading
import traceback
import urllib.parse
import uuid
from pathlib import Path
from xml.sax.saxutils import escape

import pytest

from ithildinruntime.adapters import alerts
from ithildinruntime.adapters.ntfy import page_of
from ithildinruntime.core import Alarm, keys
from ithildinruntime.monitoring.ping import SETTLED_AFTER
from ithildinruntime.runtime import entry, units
from ithildinruntime.runtime.alarms import SHIPPER_BEHIND, SHIPPER_LOAD, SHIPPER_SUPPRESSED
from ithildinruntime.runtime.deployment import ENVIRONMENTS
from ithildinruntime.runtime.forwarder import entry_of, runtime_component
from ithildinruntime.runtime.settings import read_forwarder_settings

ROOT = Path(__file__).resolve().parent.parent
# journald's default `LineMax`, which tests/test_forwarder.py holds the host's settings to.
LINE_MAX = 48 * 1024
JOURNAL = Path("/run/systemd/journal/stdout").exists() and shutil.which("systemd-cat") is not None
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
    """The log store: what each stream holds, and what its next write answers."""

    def __init__(self) -> None:
        self.streams: dict[str, list[dict]] = {}
        # Whether every write is refused, or gets no answer, and the streams it refuses.
        self.refusing = False
        self.silent = False
        self.refused: set[str] = set()

    def write(self, stream: str, events: list[dict]) -> int:
        # What one PutLogEvents call takes, as CloudWatch Logs states it.
        assert len(events) <= 10_000
        assert sum(len(e["message"].encode()) + 26 for e in events) <= 1_048_576
        times = [e["timestamp"] for e in events]
        assert times == sorted(times)
        assert times[-1] - times[0] <= 24 * 3600 * 1000
        if self.silent:
            raise provision.NoAnswer("logs did not answer after 3 tries, the last with 0")
        if self.refusing or stream in self.refused:
            raise provision.Failed("logs refused PutLogEvents with 400 ThrottlingException")
        self.streams.setdefault(stream, []).extend(events)
        return 0

    def messages(self) -> list[dict]:
        return [json.loads(e["message"]) for events in self.streams.values() for e in events]

    def texts(self) -> list[str]:
        return sorted(m["message"] for m in self.messages())


PREFIX = "heartbeats/paper/shipper/"


class Bucket:
    """The bucket as S3 answers the calls the shipper makes, at `open_url`'s place."""

    def __init__(self, *, page: int = 1000) -> None:
        self.objects: dict[str, bytes] = {}
        self.versions = 0
        self.tags: dict[str, str] = {}
        self.page = page
        self.calls: list[tuple[str, str]] = []
        # Each method that answers `answer` in place of its own, 0 for no answer.
        self.failing: dict[str, int] = {}

    def put(self, key: str, body: bytes) -> None:
        self.versions += 1
        self.objects[key] = body
        self.tags[key] = f'"{self.versions}"'

    def open(self, request, timeout: float) -> tuple[int, bytes]:
        url = urllib.parse.urlsplit(request.full_url)
        assert url.netloc == "ithildin-runtime-paper.s3.us-east-1.amazonaws.com"
        key = urllib.parse.unquote(url.path[1:])
        kind = request.get_method() if key else "LIST"
        self.calls.append((kind, key))
        if kind in self.failing:
            status = self.failing[kind]
            if not status:
                raise ConnectionRefusedError
            return status, b"<Error><Code>AccessDenied</Code></Error>"
        if kind == "LIST":
            return 200, self._list(dict(urllib.parse.parse_qsl(url.query)))
        if kind == "GET":
            # The role lists its own prefix alone, so a missing key answers 403.
            return (200, self.objects[key]) if key in self.objects else (403, b"")
        assert kind == "PUT" and key.startswith(PREFIX) and key.endswith(".jsonl")
        headers = {k.lower(): v for k, v in request.header_items()}
        assert headers["x-amz-checksum-sha256"]
        # The grant refuses a write that carries neither condition.
        assert ("if-none-match" in headers) != ("if-match" in headers)
        if "if-match" in headers and key not in self.objects:
            return 404, b"<Error><Code>NoSuchKey</Code></Error>"
        if "if-match" in headers and headers["if-match"] != self.tags[key]:
            return 412, b"<Error><Code>PreconditionFailed</Code></Error>"
        if headers.get("if-none-match") == "*" and key in self.objects:
            return 412, b"<Error><Code>PreconditionFailed</Code></Error>"
        self.put(key, request.data or b"")
        return 200, b""

    def _list(self, query: dict[str, str]) -> bytes:
        assert query["prefix"] == PREFIX and query["list-type"] == "2"
        assert query["encoding-type"] == "url"
        found = sorted(k for k in self.objects if k.startswith(PREFIX))
        start = int(query.get("continuation-token", "0"))
        part, more = found[start : start + self.page], start + self.page < len(found)
        rows = "".join(
            f"<Contents><Key>{urllib.parse.quote_plus(k, safe='')}</Key>"
            f"<Size>{len(self.objects[k])}</Size>"
            f"<ETag>{escape(self.tags[k])}</ETag></Contents>"
            for k in part
        )
        after = f"<NextContinuationToken>{start + self.page}</NextContinuationToken>"
        return (
            '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f"<IsTruncated>{str(more).lower()}</IsTruncated>{after if more else ''}{rows}"
            "</ListBucketResult>"
        ).encode()

    def saved(self) -> provision.Saved:
        credential = provision.Credential("K", "s", "t", NOW)
        patient, quick = (
            provision.Aws(
                "us-east-1",
                credential,
                opener=lambda *sent: self.open(*sent),
                pause=lambda _: None,
                tries=tries,
            )
            for tries in (provision.TRIES, 1)
        )
        return provision.Saved(patient, quick, "ithildin-runtime-paper", PREFIX, lambda: credential)

    def unsent(self) -> list[str]:
        return sorted(key for key, body in self.objects.items() if body)


def stores(store: Store, bucket: Bucket | None = None) -> dict:
    """The two stores a shipper takes beside its direct write."""
    return {"resend": store.write, "saved": (bucket or Bucket()).saved()}


def filed(lines) -> list:
    return [(provision.stream_of(held), provision.ship_event(held)) for held in lines]


def shipper(
    tmp_path: Path,
    store: Store,
    *,
    bucket: Bucket | None = None,
    usage=lambda: 0,
    now=NOW,
    newest=lambda: None,
    **given,
):
    told: list[str] = []
    beats: list[bytes] = []
    made = provision.Shipper(
        write=store.write,
        **stores(store, bucket),
        state=tmp_path,
        usage=usage,
        newest=newest,
        clock=now if callable(now) else lambda: now,
        tell=told.append,
        notify=beats.append,
        **given,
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
    # A line's wait has its own bound, well inside what the journal and the bucket keep.
    assert provision.SHIP_LAG_BOUND == dt.timedelta(hours=1)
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
    [(dt.timedelta(minutes=60) - dt.timedelta(seconds=1), False), (dt.timedelta(hours=1), True)],
)
def test_a_line_pages_once_it_has_waited_an_hour_and_not_a_second_below(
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
    assert (
        "rotation removed them first, or the reader skipped them and the journal still holds them."
        in alarm.reason
    )
    # A gap of one line pages too, and adds to the first, and the minute report gives the sum.
    made.take(line(17))
    assert made.counts.passed_over == 4 and len(alarms(told)) == 2
    made.report()
    assert " 4 passed over unread, 0 gaps not counted," in told[-1]
    # A new sequence cannot be compared with the old, so it is counted apart, and pages.
    made.take(line(1, sequence="b" * 32))
    assert made.counts.unmeasured == 1 and made.counts.passed_over == 4
    assert alarms(told)[-1][1].cause == "shipper.behind:unmeasured"


def test_an_entry_read_twice_or_out_of_order_counts_no_gap(tmp_path: Path) -> None:
    made, told, _ = shipper(tmp_path, Store())
    for number in (10, 10, 7):
        made.take(line(number))
    assert made.counts.passed_over == 0 and alarms(told) == []


def test_the_runbook_finds_the_passed_over_lines_by_the_entries_the_alarm_names(
    tmp_path: Path,
) -> None:
    text = (ROOT / "docs" / "what-a-person-runs.md").read_text()
    (command,) = re.findall(
        r"sudo journalctl --output=json --all --output-fields=_SYSTEMD_UNIT,MESSAGE \| (sed .*)",
        text,
    )
    made, told, _ = shipper(tmp_path, Store())
    made.take(line(10))
    made.take(line(15))
    ((_, alarm),) = alarms(told)
    named = re.search(r"entries (\w+) and (\w+),", alarm.reason)
    assert named is not None
    argv = shlex.split(command.replace("<first>", named[1]).replace("<last>", named[2]))
    journal = "".join(
        json.dumps({"__CURSOR": line(n).cursor, "MESSAGE": f"line {n}"}) + "\n"
        for n in (0xA0, *range(1, 30))
    )
    found = subprocess.run(argv, input=journal, capture_output=True, text=True, check=True)
    assert [json.loads(row)["MESSAGE"] for row in found.stdout.splitlines()] == [
        f"line {n}" for n in range(10, 16)
    ]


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
        "ithildin-runtime-shadow",
        "heartbeats/shadow/shipper/",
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
        **stores(store),
        state=tmp_path,
        usage=lambda: 0,
        newest=lambda: None,
        clock=lambda: NOW,
        tell=lambda said: order.append("report") if said.startswith("fill") else None,
        notify=lambda state: order.append(state.decode()),
    )
    made.step(feed([line(1), line(2)]))
    # Once after writing, once after listing what is saved, and once after the report.
    assert order == ["write", "WATCHDOG=1", "WATCHDOG=1", "report", "WATCHDOG=1"]
    # A pass the store refuses says so once more, after its save.
    store.refusing, made._list_tried, made._reported = True, None, None
    order.clear()
    made.step(feed([line(3)]))
    assert order == ["write", *["WATCHDOG=1"] * 3, "report", "WATCHDOG=1"]


def test_the_shippers_unit_is_killed_by_the_watchdog_when_a_pass_stops_and_pages() -> None:
    unit = units.host_files(ENVIRONMENTS["shadow"])["systemd/ithildin-shipper.service"]
    rows = unit.splitlines()
    assert "Type=notify" in rows and "NotifyAccess=main" in rows
    assert f"WatchdogSec={units.SHIPPER_WATCHDOG}s" in rows
    # Past the longest stretch between two words to systemd: a pass's reading, its writing, and
    # the call under way then, which for a stream made again is four calls, each tried three
    # times with its pauses. Each try is counted at one address, as the units' comment says.
    call = provision.TRIES * provision.TIMEOUT + (provision.TRIES - 1) * provision.PAUSE
    writing = provision.FLUSH_BUDGET + 4 * call
    saving = provision.SAVE_BUDGET + call
    # The last send starts within the budget: four calls for its stream, then the write back.
    sending = provision.RESEND_BUDGET + 5 * provision.TIMEOUT
    longest = provision.SHIP_EVERY + writing
    assert units.SHIPPER_WATCHDOG > max(longest, saving, sending, provision.TIMEOUT)
    # A stop finishes the pass under way, which starts no save and no send then, reports,
    # drains, writes, and saves, before systemd kills it. Only the shipper is told to stop, so
    # its reader runs on.
    stop = longest + provision.TIMEOUT + provision.DRAIN_SECONDS + writing + saving
    assert units.SHIPPER_STOP > stop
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
        "--log-group /ithildin/shadow/host --region us-east-1 "
        f"--bucket ithildin-runtime-shadow --saved {keys.heartbeats_prefix('shadow', 'shipper')}"
    ) in rows
    # It runs outside the run's target, from boot, and the start-up data enables it.
    assert not any(row.startswith("PartOf=") for row in rows)
    start = (ROOT / "infra" / "modules" / "vm" / "vm_start.sh.tftpl").read_text()
    enable = start[start.index("systemctl enable") : start.index("systemctl restart docker")]
    assert "ithildin-shipper.service" in enable


SHIP = [
    *("ship", "--log-group", "/ithildin/paper/host", "--region", "us-east-1"),
    *("--bucket", "ithildin-runtime-paper", "--saved", PREFIX),
]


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
    assert provision.main(SHIP) == 1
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
    provision.ship(
        "/ithildin/paper/host",
        "us-east-1",
        "ithildin-runtime-paper",
        PREFIX,
        opener,
        reader=reader,
        stopping=stopping,
    )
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
    assert args == [
        *("--output=json", "--all"),
        "--output-fields=MESSAGE,_SYSTEMD_UNIT,PRIORITY,_STREAM_ID,_LINE_BREAK",
        *("--follow", "--no-tail", "--no-pager", "--after-cursor=c1"),
    ]


def record(**fields: object) -> dict[str, object]:
    return {
        "__CURSOR": cursor(1),
        "__REALTIME_TIMESTAMP": "1000000",
        "_SYSTEMD_UNIT": "ithildin-data@1.service",
        **fields,
    }


def stored(entry: object) -> str:
    return json.loads(provision.ship_event(entry)["message"])["message"]


@pytest.mark.parametrize("fields", [{"MESSAGE": None}, {}, {"MESSAGE": ["a", "b"]}])
def test_an_entry_with_no_text_is_shipped_saying_so(fields) -> None:
    assert stored(provision.journal_line(record(**fields))) == provision.NO_TEXT


def test_a_line_of_journalds_split_length_is_shipped_whole() -> None:
    whole = ("a word " * 8_000)[:LINE_MAX]
    assert stored(provision.journal_line(record(MESSAGE=whole))) == whole


SPLIT_KEYS = (
    "Zq7Kx2Vb9Lm4Tn8R",
    *PLANTED[:2],
    "AbCdEfGhIjKlMnOpQrStUvWxYz" * 3,
    # A secret in hexadecimal is known by its name alone, which the split can cut off, and
    # nothing of a long one is known by its shape.
    f"TOKEN={'0a1b2c3d' * 8}",
    "0a1b2c3d" * 20,
)


@pytest.mark.parametrize("key", SPLIT_KEYS)
def test_no_part_of_a_credential_journald_split_reaches_the_store(tmp_path: Path, key: str) -> None:
    split = {"_STREAM_ID": "one", "_LINE_BREAK": "line-max"}
    for at in range(1, len(key)):
        store = Store()
        made, _, _ = shipper(tmp_path, store)
        for said in (
            record(MESSAGE=f"key: {key[:at]}", **split),
            # Another stream of the same unit may write between the two.
            record(MESSAGE="another", _STREAM_ID="two"),
            record(MESSAGE=f"{key[at:]} rest {key[:at]}", **split),
            record(MESSAGE=key[at:], _STREAM_ID="one"),
            record(MESSAGE="next", _STREAM_ID="one"),
        ):
            made.take(provision.journal_line(said))
        made.flush()
        gone = provision.WITHHELD
        assert [one["message"] for one in store.messages()] == [
            *(f"key: {gone}", "another", f"{gone} rest {gone}", gone, "next")
        ]


def test_a_split_withholds_the_run_beside_it_and_no_more() -> None:
    split = provision.journal_line(record(MESSAGE="one two.three", _LINE_BREAK="line-max"))
    assert stored(split) == f"one two.{provision.WITHHELD}"
    rest = provision.replace(split, split=False, rest=True)
    assert stored(rest) == f"{provision.WITHHELD} two.three"
    for text in ("", "a dot."):
        assert stored(provision.replace(split, message=text)) == text
    # The cut an alarm's own writer makes takes the same characters.
    assert provision.SPLIT_RUN == alerts._KEY
    for code in range(0x3000):
        shaped = provision.SECRET_SHAPED.fullmatch(chr(code) * 16)
        assert (chr(code) in provision.SPLIT_RUN) is bool(shaped)


def test_the_shippers_own_cut_leaves_no_part_of_a_key() -> None:
    half = "a word " * 18_000
    said = provision.journal_line(record(MESSAGE=f"{half}{PLANTED[0]}{half}"))
    text = stored(said)
    assert text.endswith(" [cut short]") and PLANTED[0][:4] not in text


@pytest.mark.parametrize("how", ["pid-change", "eof", "nul"])
def test_a_line_ended_early_with_nothing_to_follow_keeps_its_words(
    tmp_path: Path, how: str
) -> None:
    # A person reads the command a page names in such a line, and the next line whole.
    store = Store()
    made, _, _ = shipper(tmp_path, store)
    for said in (
        record(MESSAGE="run ithildin status", _STREAM_ID="one", _LINE_BREAK=how),
        record(MESSAGE="ALARM data {}", _STREAM_ID="one"),
    ):
        made.take(provision.journal_line(said))
    made.flush()
    assert store.texts() == ["ALARM data {}", "run ithildin status"]


@pytest.mark.parametrize("said", ["9" * 300_000, "66", "8", "x", None])
def test_a_priority_journald_does_not_use_is_left_out(said) -> None:
    assert provision.journal_line(record(MESSAGE="x", PRIORITY=said)).priority == ""
    assert provision.journal_line(record(MESSAGE="x", PRIORITY="7")).priority == "7"
    assert provision.journal_line(record(MESSAGE="x", PRIORITY="0")).priority == "0"


@pytest.mark.parametrize("text", ["\x01" * LINE_MAX, "é " * 200_000, "a \\" * 100_000])
def test_no_event_is_past_what_the_store_takes(text: str) -> None:
    event = provision.ship_event(provision.journal_line(record(MESSAGE=text)))
    # CloudWatch Logs takes an event of at most 262,144 bytes, and refuses the whole call past it.
    assert len(event["message"].encode()) + 26 <= 262_144
    assert json.loads(event["message"])["message"].endswith(" [cut short]")


def test_a_flood_of_long_lines_stops_a_pass_before_its_count_of_lines_would(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(provision, "SHIP_HELD", 1_000)
    store = Store()
    made, _, _ = shipper(tmp_path, store)
    lines = feed([line(n, "a word " * 50) for n in range(1, 8)])
    made.step(lines)
    # Three lines of 350 characters fill a pass, and the next holds as many once they are sent.
    assert len(store.messages()) == 3 and made.cursor() == cursor(3)
    made.step(lines)
    assert len(store.messages()) == 6
    # The most the reader and a pass hold, at four bytes a character, is inside the unit's bound.
    monkeypatch.undo()
    assert provision.SHIP_HELD == 20_000_000, "docs/design.md says 20 million characters"
    ahead = provision.SHIP_QUEUE * LINE_MAX
    assert 4 * (provision.SHIP_HELD + LINE_MAX + ahead) < 512 * 1024**2


@pytest.mark.skipif(
    not JOURNAL and "GITHUB_ACTIONS" not in os.environ, reason="this machine runs no journald"
)
def test_the_real_journal_hands_the_shipper_a_long_line_whole(tmp_path: Path) -> None:
    mark = f"ithildin-test-{uuid.uuid4().hex}"
    key = "AKIA" + "Q7" * 8
    sent = [
        f"{mark} {'a word ' * 5_000}end",
        f"{mark} {'a word ' * 8_000}"[: LINE_MAX - 10] + key + " the rest",
        f"{mark} the last line",
    ]
    assert sent[1][LINE_MAX - 10 : LINE_MAX] == key[:10], "journald's split falls in the key"
    subprocess.run(
        ["systemd-cat", f"--identifier={mark}"],
        input="".join(f"{one}\n" for one in sent).encode(),
        check=True,
        timeout=30,
    )
    # The shipper's own arguments, on this test's entries alone.
    lines = provision.journal_reader(
        None,
        command=("timeout", "60", "journalctl", "--boot", f"SYSLOG_IDENTIFIER={mark}"),
    )
    got = [lines(30.0) for _ in range(4)]
    assert got[0].message == sent[0] and not got[0].split
    assert got[1].message == sent[1][:LINE_MAX] and got[1].split
    assert got[2].message == sent[1][LINE_MAX:] and not got[2].split
    assert got[3].message == sent[2]
    # The key is whole in the journal, and no part of it reaches the store.
    assert got[1].message + got[2].message == sent[1]
    store = Store()
    made, _, _ = shipper(tmp_path, store)
    for one in got:
        made.take(provision.replace(one, unit="ithildin-data@1.service"))
    made.flush()
    held = [one["message"] for one in store.messages()]
    assert held[1].endswith(f" {provision.WITHHELD}")
    assert held[2] == f"{provision.WITHHELD} the rest"


@pytest.mark.parametrize(
    ("place", "given", "said"),
    [
        (2, "/other", "--log-group"),
        (4, "x", "--region"),
        (6, "Not_A_Bucket", "--bucket"),
        (8, "heartbeats/paper/", "--saved"),
        (8, "journal/paper1/", "--saved"),
        (8, "heartbeats/paper/shipper", "--saved"),
    ],
)
def test_the_command_refuses_a_value_of_another_form(capsys, place, given, said) -> None:
    argv = [*SHIP[:place], given, *SHIP[place + 1 :]]
    assert provision.main(argv) == 1
    assert f"ship takes {said}" in capsys.readouterr().out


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
        "ithildinruntime/data/source.py",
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
                return 200, b'{"rejectedLogEventsInfo":{"tooOldLogEventEndIndex":1}}'
            return 200, b"{}"

    logs = provision.Logs(Answers(), "/ithildin/shadow/host")  # type: ignore[arg-type]
    event = {"timestamp": 1, "message": "m"}
    assert logs.put("s", [event, event]) == 1
    assert calls == ["CreateLogStream", "PutLogEvents", "CreateLogStream", "PutLogEvents"]
    assert logs.put("s", [event]) == 1
    assert calls[-1] == "PutLogEvents" and calls.count("CreateLogStream") == 2
    for info, count in (
        ('{"tooNewLogEventStartIndex":1}', 2),
        ('{"tooOldLogEventEndIndex":2}', 2),
        ('{"expiredLogEventEndIndex":0}', 1),
        ("[1]", 0),
        ("null", 0),
    ):
        answer = f'{{"rejectedLogEventsInfo":{info}}}'.encode()
        assert provision.refused_events(answer, 3) == count, info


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
        **stores(Store()),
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
    assert made.flush()
    assert len(store.streams) == 1 and len(made.pending) == 1
    # Nothing read is unwritten only once the next pass writes it, so the cursor waits.
    assert made.cursor() is None


def test_a_slow_store_that_refused_nothing_has_nothing_saved(tmp_path: Path, monkeypatch) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)

    def slow(stream, events):
        clock.seconds += provision.FLUSH_BUDGET
        return store.write(stream, events)

    monkeypatch.setattr(made, "_write", slow)
    made.step(feed([line(n, unit=f"ithildin-u{n}.service") for n in (1, 2)]))
    assert len(made.pending) == 1 and bucket.objects == {}


def test_a_refusal_before_the_budget_runs_out_is_kept_so_its_lines_are_saved(
    tmp_path: Path, monkeypatch
) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    store.refused = {f"ithildin-u1.service/{BOOT}"}
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)

    def slow(stream, events):
        clock.seconds += provision.FLUSH_BUDGET / 2
        return store.write(stream, events)

    monkeypatch.setattr(made, "_write", slow)
    made.step(feed([line(n, unit=f"ithildin-u{n}.service") for n in (1, 2, 3)]))
    # The line the budget left was saved with the refused one, and sent from there.
    assert len(store.messages()) == 2 and len(rows(bucket)) == 1 and made.cursor() == cursor(3)


def test_a_page_of_a_store_that_refuses_names_its_refusal(tmp_path: Path) -> None:
    store = Store()
    store.refusing = True
    made, told, _ = shipper(tmp_path, store)
    made.take(line(1, at=NOW - dt.timedelta(hours=18)))
    assert not made.flush()
    made.report()
    ((_, alarm),) = alarms(told)
    assert "400 ThrottlingException" in alarm.reason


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
    first, *rest = provision.parts(filed(made.pending))
    assert rest
    assert made.flush()
    # The first call wrote its lines, and the rest wait for the next pass.
    assert len(store.messages()) == len(first)
    assert filed(made.pending) == [held for part in rest for held in part]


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
    held = filed(line(n) for n in range(1, provision.BATCH_EVENTS + 2))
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
        **stores(store),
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
        **stores(Store()),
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


# -- 10. refused lines are saved in the bucket and sent later --------------------------------


class Clock:
    """A wall clock and a monotonic one that move together, where a test moves them."""

    def __init__(self) -> None:
        self.seconds = 0.0

    def now(self) -> dt.datetime:
        return NOW + dt.timedelta(seconds=self.seconds)

    def tick(self) -> float:
        return self.seconds


def vm(folder: Path, store: Store, bucket: Bucket, clock: Clock, **given):
    """The shipper of one VM, whose disk is `folder`, on the stores every VM shares."""
    folder.mkdir(exist_ok=True)
    return shipper(folder, store, bucket=bucket, now=clock.now, monotonic=clock.tick, **given)


def rows(bucket: Bucket) -> list[dict]:
    """Each line the bucket holds unsent, as the journal gave it."""
    return [
        json.loads(event["message"])
        for key in bucket.unsent()
        for _, event in provision.saved_events(bucket.objects[key])
    ]


def test_a_refused_batch_is_saved_at_once_and_sent_once_the_store_takes_lines(
    tmp_path: Path,
) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    store.refusing = True
    made, told, _ = vm(tmp_path / "a", store, bucket, clock)
    held = [
        line(1, "first", at=NOW - dt.timedelta(seconds=9)),
        line(2, "second", unit="ithildin-risk@1.service"),
    ]
    made.step(feed(held))
    # One batch, named by its oldest line's time, and the cursor past both lines.
    (key,) = bucket.unsent()
    name = key.removeprefix(PREFIX)
    assert name.startswith("20261215T145951000000Z-")
    assert provision.saved_time(name) == held[0].at
    assert [row["message"] for row in rows(bucket)] == ["first", "second"]
    assert made.pending == [] and made.cursor() == cursor(2)
    assert store.streams == {}
    store.refusing = False
    clock.seconds = provision.RESEND_EVERY
    made.step(feed([]))
    # Each line is in its own stream with its own time, and the batch is an empty object.
    assert store.texts() == ["first", "second"]
    assert set(store.streams) == {provision.stream_of(each) for each in held}
    assert [e["timestamp"] for e in store.streams[provision.stream_of(held[0])]] == [
        int(held[0].at.timestamp() * 1000)
    ]
    assert bucket.objects == {key: b""} and made.unsent == {}
    # An empty object is never read or sent again.
    clock.seconds *= 2
    made.step(feed([]))
    assert store.texts() == ["first", "second"] and bucket.calls.count(("GET", key)) == 1
    made.report()
    assert "2 saved in the bucket, 2 sent from it, 0 batches there unsent" in told[-1]


def test_a_store_that_gives_no_answer_has_its_lines_saved_too(tmp_path: Path) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    store.silent = True
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)
    made.step(feed([line(1)]))
    assert len(rows(bucket)) == 1 and made.cursor() == cursor(1)


@pytest.mark.parametrize("answer", [403, 0])
def test_lines_both_stores_refuse_stay_in_the_journal_and_are_tried_each_minute(
    tmp_path: Path, answer: int
) -> None:
    # A release that arrives before the grant is applied gets the 403, and keeps every line.
    store, bucket, clock = Store(), Bucket(), Clock()
    store.refusing = True
    bucket.failing = {"PUT": answer}
    made, told, _ = vm(tmp_path / "a", store, bucket, clock)
    made.step(feed([line(1, "first")]))
    assert [held.message for held in made.pending] == ["first"] and made.cursor() is None
    tried = len(bucket.calls)
    clock.seconds = 59
    made.step(feed([line(2, "second")]))
    assert ("PUT" not in [kind for kind, _ in bucket.calls[tried:]]) and made.cursor() is None
    clock.seconds = 60
    made.step(feed([]))
    assert ("PUT" in [kind for kind, _ in bucket.calls[tried:]]) and made.cursor() is None
    # The wait pages after an hour, naming what each store said.
    clock.seconds = 3600
    made.report()
    ((_, alarm),) = alarms(told)
    assert alarm.cause == "shipper.behind"
    assert "400 ThrottlingException" in alarm.reason
    assert ("403 AccessDenied" if answer else "did not answer") in alarm.reason
    # A restart reads them again from the journal, and the bucket takes them once it can.
    bucket.failing = {}
    again, _, _ = vm(tmp_path / "a", store, bucket, clock)
    assert again.cursor() is None
    again.step(feed([line(1, "first"), line(2, "second")]))
    assert [row["message"] for row in rows(bucket)] == ["first", "second"]
    assert again.cursor() == cursor(2)


def test_a_save_that_lands_with_no_answer_is_one_batch(tmp_path: Path) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    store.refusing = True
    opened = bucket.open
    lost = [True]

    def lands_silently(request, timeout):
        answer = opened(request, timeout)
        if request.get_method() == "PUT" and lost:
            lost.clear()
            raise TimeoutError
        return answer

    bucket.open = lands_silently  # type: ignore[method-assign]
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)
    made.step(feed([line(1)]))
    # The second try finds the first one's object under the name, and counts it as saved.
    assert len(bucket.unsent()) == 1 and made.pending == [] and made.counts.saved == 1


def test_a_save_cuts_its_batches_and_stops_at_the_first_the_bucket_refuses(
    tmp_path: Path,
) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    store.refusing = True
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)
    for n in range(1, 13):
        made.take(line(n, "x" * provision.EVENT_BYTES, at=NOW + dt.timedelta(seconds=n)))
    assert not made.flush()
    first, *rest = provision.parts(filed(made.pending))
    opened = bucket.open

    def takes_one(request, timeout):
        if request.get_method() == "PUT" and bucket.objects:
            bucket.failing = {"PUT": 403}
        return opened(request, timeout)

    bucket.open = takes_one  # type: ignore[method-assign]
    made.save_held()
    # What was saved is held no longer, and the cursor waits for the rest.
    assert len(rows(bucket)) == len(first) and made.cursor() is None
    assert filed(made.pending) == [held for part in rest for held in part]
    bucket.failing = {}
    bucket.objects.clear()
    bucket.open = opened  # type: ignore[method-assign]
    made.save_held()
    assert made.pending == [] and made.cursor() == cursor(12)
    assert len(bucket.unsent()) == len(rest)
    # The bucket lists them oldest first, whatever the shipper took first.
    assert [row["cursor"] for row in rows(bucket)] == [
        json.loads(event["message"])["cursor"] for part in rest for _, event in part
    ]


def test_a_credential_in_a_refused_line_is_withheld_before_the_line_is_saved(
    tmp_path: Path,
) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    store.refusing = True
    made, told, _ = vm(tmp_path / "a", store, bucket, clock)
    made.step(feed([line(n, f"a call echoed {secret}") for n, secret in enumerate(PLANTED, 1)]))
    (body,) = bucket.objects.values()
    assert body.count(provision.WITHHELD.encode()) == len(PLANTED)
    assert not any(secret.encode() in body for secret in PLANTED)
    # The names the shipper says in its own lines pass the same check whole.
    (said,) = [row for row in told if row.startswith("saved ")]
    assert provision.withhold_secrets(said) == said


def test_a_new_vm_sends_what_a_replaced_one_saved_and_counts_its_wait(tmp_path: Path) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    store.refusing = True
    old, _, _ = vm(tmp_path / "old", store, bucket, clock)
    old.step(feed([line(1, "from the old VM")]))
    # The new VM has an empty disk and starts half an hour into the outage.
    clock.seconds = 1800
    new, told, _ = vm(tmp_path / "new", store, bucket, clock)
    new.step(feed([]))
    assert "lag 50% of its 1 hour" in told[-1] and alarms(told) == []
    clock.seconds = 3600
    new.step(feed([]))
    # It lists the old VM's batch, and pages an hour after that line rather than its own start.
    assert [alarm.cause for _, alarm in alarms(told)] == ["shipper.behind"]
    store.refusing = False
    clock.seconds += provision.RESEND_EVERY
    new.step(feed([line(1, "from the new VM", sequence="b" * 32)]))
    assert store.texts() == ["from the new VM", "from the old VM"] and bucket.unsent() == []
    assert "lag 0% of its 1 hour" in told[-1]


def test_two_vms_at_once_lose_no_line_and_blank_no_batch_the_other_changed(
    tmp_path: Path,
) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    store.refusing = True
    one, _, _ = vm(tmp_path / "one", store, bucket, clock)
    two, _, _ = vm(tmp_path / "two", store, bucket, clock)
    # Both save a batch of the same instant under names of their own.
    one.step(feed([line(1, "one's")]))
    two.step(feed([line(1, "two's", sequence="b" * 32)]))
    assert len(bucket.unsent()) == 2
    store.refusing = False
    clock.seconds = provision.RESEND_EVERY
    # Two reads the batch after one has read it and before one empties it.
    read = one._bucket.read

    def race(name):
        body = read(name)
        if two._list_tried != clock.tick():
            two.step(feed([]))
        return body

    one._bucket.read = race  # type: ignore[method-assign]
    one.step(feed([]))
    sent = [m["cursor"] for m in store.messages()]
    assert set(sent) == {cursor(1), cursor(1, "b" * 32)} and len(sent) == 3
    assert bucket.unsent() == [] and one._owed is None


def test_a_batch_another_vm_wrote_back_is_left_as_that_vm_left_it(tmp_path: Path) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)
    key = PREFIX + "20261215T145900000000Z-0a1b2c3d.jsonl"
    bucket.put(key, provision.saved_body(filed([line(1)])))
    kept = provision.saved_body(filed([line(2)]))
    write = store.write

    def changed(stream, events):
        bucket.put(key, kept)
        return write(stream, events)

    made._resend = changed
    made.step(feed([]))
    # The write back carries the tag it read, so it does not blank the other VM's lines.
    assert bucket.objects[key] == kept and made._owed is None


@pytest.mark.parametrize("cut", ["budget", "no answer", "stopped"])
def test_a_resend_cut_short_keeps_what_it_did_not_send(tmp_path: Path, cut: str) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    stopping = [False]
    made, _, _ = vm(tmp_path / "a", store, bucket, clock, stopping=lambda: stopping[0])
    held = [line(n, f"line {n}", unit=f"ithildin-u{n}.service") for n in range(1, 4)]
    names = [PREFIX + f"20261215T14590{n}000000Z-0a1b2c3d.jsonl" for n in (1, 2)]
    bucket.put(names[0], provision.saved_body(filed(held)))
    bucket.put(names[1], provision.saved_body(filed([line(4, "line 4")])))

    tried = []

    def one_then_cut(stream, events):
        tried.append(stream)
        if store.streams and cut == "no answer":
            raise provision.NoAnswer("logs did not answer after 1 try, the last with 0")
        if cut == "budget":
            clock.seconds += provision.RESEND_BUDGET
        stopping[0] = cut == "stopped"
        return store.write(stream, events)

    made._resend = one_then_cut
    made.step(feed([]))
    if cut == "stopped":
        # The batch under way is finished, and no other is started.
        assert store.texts() == ["line 1", "line 2", "line 3"]
    else:
        assert store.texts() == ["line 1"]
        assert [r["message"] for r in rows(bucket)] == ["line 2", "line 3", "line 4"]
        # One call with no answer is enough to leave the rest for the next minute.
        assert len(tried) == {"budget": 1, "no answer": 2}[cut]
    assert bucket.objects[names[1]]
    # The next minute sends the rest, and no line twice.
    made._resend, stopping[0] = store.write, False
    clock.seconds += provision.RESEND_EVERY
    made.step(feed([]))
    assert store.texts() == [f"line {n}" for n in range(1, 5)] and bucket.unsent() == []


def test_a_batch_that_was_sent_and_not_emptied_is_emptied_later_and_not_sent_again(
    tmp_path: Path,
) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    made, told, _ = vm(tmp_path / "a", store, bucket, clock)
    names = [PREFIX + f"20261215T14590{n}000000Z-0a1b2c3d.jsonl" for n in (1, 2)]
    for n, name in enumerate(names, 1):
        bucket.put(name, provision.saved_body(filed([line(n, f"line {n}")])))
    bucket.failing = {"PUT": 403}
    for _ in range(3):
        made.step(feed([]))
        clock.seconds += provision.RESEND_EVERY
    # One batch at most is sent and unmarked, so a bucket that refuses writes repeats no more.
    assert store.texts() == ["line 1"] and len(bucket.unsent()) == 2
    assert any("still reads as unsent" in said for said in told)
    bucket.failing = {}
    made.step(feed([]))
    assert store.texts() == ["line 1", "line 2"] and bucket.unsent() == []


def test_a_batch_deleted_before_it_could_be_emptied_holds_nothing_back(tmp_path: Path) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)
    names = [PREFIX + f"20261215T14590{n}000000Z-0a1b2c3d.jsonl" for n in (1, 2)]
    for n, name in enumerate(names, 1):
        bucket.put(name, provision.saved_body(filed([line(n, f"line {n}")])))
    bucket.failing = {"PUT": 403}
    made.step(feed([]))
    assert made._owed is not None
    # The owner deletes the batch, or it expires, and every try at its key is then refused.
    del bucket.objects[names[0]]
    bucket.failing = {}
    clock.seconds = provision.RESEND_EVERY
    made.step(feed([]))
    assert store.texts() == ["line 1", "line 2"] and made._owed is None
    assert bucket.unsent() == []


def test_a_stream_the_store_refuses_is_kept_and_the_rest_of_its_batch_is_sent(
    tmp_path: Path,
) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    store.refused = {f"ithildin-bad.service/{BOOT}"}
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)
    bad, good = (line(n, unit=f"ithildin-{u}.service") for n, u in ((1, "bad"), (2, "good")))
    names = [PREFIX + f"20261215T14590{n}000000Z-0a1b2c3d.jsonl" for n in (1, 2, 3)]
    bucket.put(names[0], provision.saved_body(filed([bad])))
    bucket.put(names[1], provision.saved_body(filed([bad, good])))
    bucket.put(names[2], provision.saved_body(filed([good])))
    made.step(feed([]))
    assert set(store.streams) == {provision.stream_of(good)} and len(store.messages()) == 2
    # The wholly refused batch is not rewritten, and the mixed one holds the refused line alone.
    assert [key for kind, key in bucket.calls if kind == "PUT"] == names[1:]
    assert [provision.saved_events(bucket.objects[n]) for n in names] == [
        filed([bad]),
        filed([bad]),
        [],
    ]


def test_an_object_the_shipper_did_not_write_is_said_and_never_sent(tmp_path: Path) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    made, told, _ = vm(tmp_path / "a", store, bucket, clock)
    bad = PREFIX + "20261215T145900000000Z-0a1b2c3d.jsonl"
    good = PREFIX + "20261215T145901000000Z-0a1b2c3d.jsonl"
    bodies = (
        b"not json\n",
        b'{"stream":"s"}\n',
        b'["x"]\n',
        b'{"message":"m","stream":7,"timestamp":1}\n',
        b"\xff\n",
        # JSON that Python reads and UTF-8 cannot hold, and JSON nested past what Python reads.
        b'{"message":"\\ud800","stream":"s","timestamp":1}\n',
        b"[" * 200_000 + b"\n",
    )
    for body in bodies:
        bucket.put(bad, body)
        bucket.put(good, provision.saved_body(filed([line(1)])))
        bucket.put(PREFIX + "notes.jsonl", b"x")
        bucket.put(PREFIX + "20261315T145900000000Z-0a1b2c3d.jsonl", b"x")
        # XML holds no such character, so a list that did not ask for it encoded reads as none.
        bucket.put(PREFIX + "\x01.jsonl", b"x")
        made.step(feed([]))
        clock.seconds += provision.RESEND_EVERY
        # The batch behind it is sent, and nothing writes over what could not be read.
        assert bucket.objects[bad] == body and bucket.objects[good] == b""
    assert len(store.messages()) == len(bodies)
    assert sum("is no batch the shipper wrote" in said for said in told) == len(bodies)
    assert "1 batches there unsent, 3 objects that are no batch" in told[-1]


def test_a_stream_refused_for_good_holds_back_no_other_line_and_no_batch(tmp_path: Path) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    bad, good = "ithildin-a-bad.service", "ithildin-good.service"
    store.refused = {f"{bad}/{BOOT}"}
    made, told, _ = vm(tmp_path / "a", store, bucket, clock)
    saved = PREFIX + "20261215T145900000000Z-0a1b2c3d.jsonl"
    bucket.put(saved, provision.saved_body(filed([line(1, "saved", good)])))
    # A refused line comes each minute, in the pass whose save and list are both due.
    for n in range(2, 8, 2):
        made.step(feed([line(n, "refused", bad), line(n + 1, f"taken {n}", good)]))
        clock.seconds += provision.RESEND_EVERY
    assert store.texts() == ["saved", "taken 2", "taken 4", "taken 6"]
    assert {row["message"] for row in rows(bucket)} == {"refused"} and len(rows(bucket)) == 3
    assert made.pending == [] and made.cursor() == cursor(7)
    said = "the log store refused the lines of 1 streams: logs refused PutLogEvents with 400"
    assert sum(row.startswith(said) for row in told) == 3


@pytest.mark.parametrize("silent", [False, True])
def test_batches_that_cannot_be_sent_do_not_hold_back_the_ones_after_them(
    tmp_path: Path, monkeypatch, silent: bool
) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    bad, good = line(1, "bad", "ithildin-bad.service"), line(2, "good", "ithildin-good.service")
    names = [PREFIX + f"20261215T1459{n:02}000000Z-0a1b2c3d.jsonl" for n in range(4)]
    for name in names:
        bucket.put(name, provision.saved_body(filed([good if name == names[-1] else bad])))
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)

    def slow(stream, events):
        clock.seconds += provision.RESEND_BUDGET / 2
        if stream == provision.stream_of(bad):
            raise (provision.NoAnswer if silent else provision.Failed)("not taken")
        return store.write(stream, events)

    monkeypatch.setattr(made, "_resend", slow)
    # A minute's sends reach a batch or two, and the next ones start past the last bad one.
    for _ in range(4 if silent else 2):
        made.step(feed([]))
        clock.seconds += provision.RESEND_EVERY
    assert store.texts() == ["good"] and bucket.objects[names[-1]] == b""


@pytest.mark.parametrize("answers", [False, True])
def test_a_batch_whose_read_takes_all_the_time_holds_back_no_other(
    tmp_path: Path, answers: bool
) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    names = [f"20261215T1459{n:02}000000Z-0a1b2c3d.jsonl" for n in range(2)]
    for n, name in enumerate(names):
        bucket.put(PREFIX + name, provision.saved_body(filed([line(n, f"{n}")])))
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)
    read = made._bucket.read

    def slow(name):
        if name == names[0]:
            clock.seconds += provision.RESEND_BUDGET + 1
            if not answers:
                raise provision.NoAnswer("s3 did not answer after 1 try, the last with 0")
        return read(name)

    made._bucket.read = slow
    for _ in range(2):
        made.step(feed([]))
        clock.seconds += provision.RESEND_EVERY
    assert store.texts() == ["1"]


def test_a_batch_the_budget_cut_short_is_the_next_one_sent(tmp_path: Path, monkeypatch) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    names = [PREFIX + f"20261215T1459{n:02}000000Z-0a1b2c3d.jsonl" for n in range(3)]
    for n, name in enumerate(names):
        lines = [line(n * 2 + k, f"{n}{k}", f"ithildin-{k}.service") for k in (0, 1)]
        bucket.put(name, provision.saved_body(filed(lines)))
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)

    sent: list[str] = []

    def slow(stream, events):
        clock.seconds += provision.RESEND_BUDGET / 3
        sent.extend(json.loads(event["message"])["message"] for event in events)
        return store.write(stream, events)

    monkeypatch.setattr(made, "_resend", slow)
    made.step(feed([]))
    # Three calls fill the time, so the second batch keeps a line, which nothing goes ahead of.
    assert sent == ["00", "01", "10"]
    clock.seconds = provision.RESEND_EVERY
    made.step(feed([]))
    assert sent == ["00", "01", "10", "11", "20", "21"] and bucket.unsent() == []


def test_a_full_hold_is_saved_though_the_store_takes_another_streams_lines(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(provision, "BATCH_EVENTS", 3)
    store, bucket, clock = Store(), Bucket(), Clock()
    bad = "ithildin-bad.service"
    store.refused = {f"{bad}/{BOOT}"}
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)
    made.step(feed([line(1, unit=bad)]))
    assert len(rows(bucket)) == 1
    made.step(feed([line(2, unit=bad), line(3, unit=bad), line(4)]))
    # The store took line 4, and the two refused ones no longer fill the next pass.
    assert len(rows(bucket)) == 3 and made.pending == [] and made.cursor() == cursor(4)


def test_a_refused_list_is_an_answer_the_silence_after_it_counts_from(tmp_path: Path) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    bucket.failing = {"LIST": 403}
    made, told, _ = vm(tmp_path / "a", store, bucket, clock)
    for _ in range(3):
        made.step(feed([]))
        clock.seconds += 3600
    bucket.failing, clock.seconds = {"LIST": 0}, 7260
    made.step(feed([]))
    assert alarms(told) == [] and "lag 2%" in told[-1]


def test_lines_past_what_a_pass_holds_are_saved_without_waiting_a_minute(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(provision, "BATCH_EVENTS", 2)
    store, bucket, clock = Store(), Bucket(), Clock()
    store.refusing = True
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)
    reader = feed([line(n) for n in range(1, 8)])
    for _ in range(4):
        made.step(reader)
    # Three full passes are saved, and the last line waits for the minute.
    assert len(rows(bucket)) == 6 and made.cursor() == cursor(6) and len(made.pending) == 1
    # A bucket that refuses is tried once a minute, however much is held.
    clock.seconds, bucket.failing, bucket.calls = provision.SAVE_EVERY, {"PUT": 403}, []
    for _ in range(3):
        made.step(feed([line(8)]) if made.room() else feed([]))
    assert [kind for kind, _ in bucket.calls].count("PUT") == 1


def test_a_line_the_store_drops_for_its_age_is_not_counted_as_shipped(tmp_path: Path) -> None:
    made, told, _ = shipper(tmp_path, Store())
    made._write = lambda stream, events: 1
    made.step(feed([line(1), line(2)]))
    assert "the log store dropped 1 lines as too old or too new" in told
    assert "1 lines shipped" in told[-1] and "1 refused by the store" in told[-1]


@pytest.mark.parametrize("dropped", [2, 3])
def test_a_saved_line_the_store_drops_for_its_age_is_said_and_not_counted_as_sent(
    tmp_path: Path, monkeypatch, dropped: int
) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    made, told, _ = vm(tmp_path / "a", store, bucket, clock)
    name = "20261215T145900000000Z-0a1b2c3d.jsonl"
    bucket.put(PREFIX + name, provision.saved_body(filed([line(1), line(2), line(3)])))
    monkeypatch.setattr(made, "_resend", lambda stream, events: dropped)
    made.step(feed([]))
    sent = 3 - dropped
    said = f"sent {sent} lines of {name}, and kept 0, and the log store dropped {dropped} as"
    assert any(row.startswith(said) for row in told) and bucket.objects[PREFIX + name] == b""
    counted = f"{dropped} refused by the store, 0 saved in the bucket, {sent} sent from it"
    assert counted in told[-1]


def test_a_drain_both_stores_refuse_leaves_the_cursor_for_the_next_start(tmp_path: Path) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    store.refusing, bucket.failing = True, {"PUT": 403}
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)
    made.drain(feed([line(1)]))
    assert made.cursor() is None and len(made.pending) == 1


def test_a_stop_saves_what_a_slow_store_left_unwritten(tmp_path: Path, monkeypatch) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    made, _, _ = vm(tmp_path / "a", store, bucket, clock, stopping=lambda: True)

    def slow(stream, events):
        clock.seconds += provision.FLUSH_BUDGET
        return store.write(stream, events)

    monkeypatch.setattr(made, "_write", slow)
    made.drain(feed([line(n, unit=f"ithildin-u{n}.service") for n in (1, 2)]))
    # The store refused neither line, and the VM may be about to go.
    assert len(store.messages()) == 1 and len(rows(bucket)) == 1 and made.cursor() == cursor(2)


def test_an_alarm_names_each_stores_refusal_only_while_it_lasts(tmp_path: Path) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    store.refusing, bucket.failing = True, {"PUT": 403, "LIST": 403}
    made, told, _ = vm(tmp_path / "a", store, bucket, clock)
    made._usage = lambda: provision.JOURNAL_MAX_USE
    made.step(feed([line(1)]))
    named = [
        "The log store's last refusal: logs refused",
        "The bucket's last refusal of a save: s3 refused a write",
        "The bucket's last refusal of a list: s3 refused a list",
    ]
    assert told[-1].startswith("ALARM ") and [said in told[-1] for said in named] == [True] * 3
    # The bucket takes the save and the list, then the log store takes the lines.
    bucket.failing, clock.seconds = {}, 3600
    made.step(feed([line(2)]))
    assert told[-1].startswith("ALARM ")
    assert [said in told[-1] for said in named] == [True, False, False]
    store.refusing, clock.seconds = False, 7200
    made.step(feed([line(3)]))
    assert told[-1].startswith("ALARM ") and "last refusal" not in told[-1]
    # Both refuse again and the log store recovers first, so no save says the bucket has.
    store.refusing, bucket.failing, clock.seconds = True, {"PUT": 403}, 10800
    made.step(feed([line(4)]))
    assert "The bucket's last refusal of a save" in told[-1]
    store.refusing, clock.seconds = False, 14400
    made.step(feed([]))
    assert told[-1].startswith("ALARM ") and "last refusal" not in told[-1]


@pytest.mark.parametrize(("length", "named"), [(254, True), (255, True), (256, False)])
def test_a_unit_longer_than_systemd_allows_is_not_named(length: int, named: bool) -> None:
    unit = "ithildin-" + "a" * (length - 17) + ".service"
    assert len(unit) == length
    assert (provision.unit_of(f"{unit}/{BOOT}") == unit) == named


def test_a_refusal_names_its_unit_and_no_other_text_a_batch_holds(tmp_path: Path) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    refused = line(1, unit="ithildin-risk@1.service")
    store.refused = {provision.stream_of(refused), "AKIAPLANTED\nALARM x"}
    made, told, _ = vm(tmp_path / "a", store, bucket, clock)
    made.step(feed([refused, line(2)]))
    said = "logs refused PutLogEvents with 400 ThrottlingException, for "
    assert any(row.endswith(f"streams: {said}ithildin-risk@1.service") for row in told)
    bucket.objects.clear()
    planted = [("AKIAPLANTED\nALARM x", provision.ship_event(refused))]
    bucket.put(PREFIX + provision.saved_name(NOW), provision.saved_body(planted))
    clock.seconds = provision.RESEND_EVERY
    made.step(feed([]))
    assert any(row.endswith(f"sent: {said}no unit of the platform") for row in told)
    assert not any("PLANTED" in row for row in told)


def test_a_save_ends_at_a_refused_batch_even_where_the_next_would_be_taken(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(provision, "BATCH_EVENTS", 1)
    store, bucket, clock = Store(), Bucket(), Clock()
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)
    for n in (1, 2, 3):
        made.take(line(n, at=NOW + dt.timedelta(seconds=n)))
    opened = bucket.open

    def refuses_one(request, timeout):
        bucket.failing = {} if bucket.calls else {"PUT": 403}
        return opened(request, timeout)

    bucket.open = refuses_one  # type: ignore[method-assign]
    made.save_held()
    assert [held.cursor for held in made.pending] == [cursor(n) for n in (1, 2, 3)]
    assert rows(bucket) == [] and made.cursor() is None


@pytest.mark.parametrize("resent", [False, True])
def test_a_refused_call_keeps_its_lines_when_its_stream_needs_two(
    tmp_path: Path, monkeypatch, resent: bool
) -> None:
    monkeypatch.setattr(provision, "BATCH_BYTES", 300)
    store, bucket, clock = Store(), Bucket(), Clock()
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)
    held = [line(1, "a" * 80), line(2, "b" * 80)]
    assert len(provision.parts(filed(held))) == 2
    calls: list[str] = []

    def once(stream, events):
        calls.append(stream)
        if len(calls) == 1:
            raise provision.Failed("logs refused PutLogEvents with 400 ThrottlingException")
        return store.write(stream, events)

    monkeypatch.setattr(made, "_resend" if resent else "_write", once)
    if resent:
        name = PREFIX + "20261215T145900000000Z-0a1b2c3d.jsonl"
        bucket.put(name, provision.saved_body(filed(held)))
        made.step(feed([]))
    else:
        for each in held:
            made.take(each)
        made.flush()
    # The stream's second call is not tried, and each line is still held or saved.
    assert len(calls) == 1 and store.texts() == []
    kept = [row["message"] for row in rows(bucket)] if resent else [x.message for x in made.pending]
    assert kept == ["a" * 80, "b" * 80]


def test_a_store_that_goes_silent_part_way_through_a_pass_takes_no_saved_batch(
    tmp_path: Path, monkeypatch
) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)

    def write(stream, events):
        store.silent = bool(store.streams)
        return store.write(stream, events)

    monkeypatch.setattr(made, "_write", write)
    made.take(line(1))
    made.take(line(2, unit="ithildin-risk@1.service"))
    assert made.flush() is False
    assert len(store.texts()) == 1 and len(made.pending) == 1


@pytest.mark.parametrize("past", [-1, 0, 1])
def test_an_object_larger_than_any_batch_is_counted_and_never_read(
    tmp_path: Path, past: int
) -> None:
    # The widest batch: a call's worth of lines whose every character is escaped twice, or
    # that are short and carry the longest stream name a unit gives.
    wide = [line(1, '"' * (provision.BATCH_BYTES // 2 - 200))]
    named = "ithildin-" + "x" * (255 - 17) + ".service"
    short = [line(n, "x", named) for n in range(1, provision.BATCH_EVENTS + 1)]
    for held in (wide, short):
        (first, *_) = provision.parts(filed(held))
        assert len(provision.saved_body(first)) <= provision.SAVED_BYTES
    store, bucket, clock = Store(), Bucket(), Clock()
    made, told, _ = vm(tmp_path / "a", store, bucket, clock)
    name = PREFIX + "20261215T145900000000Z-0a1b2c3d.jsonl"
    bucket.put(name, b"x" * (provision.SAVED_BYTES + past))
    made.step(feed([]))
    assert ("GET" in [kind for kind, _ in bucket.calls]) == (past < 1)
    counted = (
        "0 batches there unsent, 1 objects" if past == 1 else "1 batches there unsent, 0 objects"
    )
    assert f"{counted} that are no batch" in told[-1]


@pytest.mark.parametrize(
    ("kind", "said"),
    [
        ("GET", "was not read: s3 refused a read of {key} with 403 AccessDenied. "),
        ("PUT", "was sent and still reads as unsent: s3 refused a write"),
        ("", "is no batch the shipper wrote"),
        (
            "LIST",
            "The bucket has not answered a list of its saved batches since 2026-12-15T15:00:00Z",
        ),
    ],
)
def test_the_alarm_names_a_pass_first_batch_fault_until_a_pass_without_one(
    tmp_path: Path, kind: str, said: str
) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    made, told, _ = vm(tmp_path / "a", store, bucket, clock)
    names = [PREFIX + f"20261215T14{n}00000000Z-0a1b2c3d.jsonl" for n in (30, 31)]
    for name in names:
        bucket.put(name, provision.saved_body(filed([line(1)])) if kind else b"x\n")
    bucket.failing = {kind: 0 if kind == "LIST" else 403} if kind else {}
    if kind == "LIST":
        made.step(feed([]))
        clock.seconds = 3600
    else:
        clock.seconds = 1800
    made.step(feed([]))
    ((_, alarm),) = alarms(told)
    assert alarm.cause == "shipper.behind"
    assert kind != "LIST" or said in told[-1]
    if kind != "LIST":
        said = said.replace("{key}", names[0])
        fault = f"The last fault with a saved batch: {names[0].removeprefix(PREFIX)} "
        assert fault + said in told[-1]
    # Once nothing is wrong, a later alarm names no fault of an earlier pass.
    bucket.failing = {}
    for name in names:
        bucket.objects.pop(name)
    clock.seconds += provision.RESEND_EVERY
    made._usage = lambda: provision.JOURNAL_MAX_USE
    made.step(feed([]))
    assert told[-1].startswith("ALARM ") and "The last fault" not in told[-1]
    assert "has not answered a list" not in told[-1]


def test_a_batch_gone_between_the_list_and_the_read_holds_nothing_back(tmp_path: Path) -> None:
    # The bucket answers 403 for a missing key, since the role lists its own prefix alone.
    store, bucket, clock = Store(), Bucket(), Clock()
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)
    gone = PREFIX + "20261215T145900000000Z-0a1b2c3d.jsonl"
    bucket.put(gone, provision.saved_body(filed([line(1, "gone")])))
    bucket.put(
        PREFIX + "20261215T145901000000Z-0a1b2c3d.jsonl",
        provision.saved_body(filed([line(2, "there")])),
    )
    assert made.list_saved(0.0)
    del bucket.objects[gone]
    made.resend(0.0)
    assert store.texts() == ["there"]


def test_a_list_is_read_to_its_last_page(tmp_path: Path) -> None:
    store, bucket, clock = Store(), Bucket(page=2), Clock()
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)
    for n in range(5):
        bucket.put(
            PREFIX + f"20261215T14590{n}000000Z-0a1b2c3d.jsonl",
            provision.saved_body(filed([line(n + 1, f"line {n}")])),
        )
    made.step(feed([]))
    assert [kind for kind, _ in bucket.calls].count("LIST") == 3
    assert len(store.messages()) == 5 and bucket.unsent() == []


def test_nothing_saved_is_sent_while_the_store_refuses_the_passs_own_lines(
    tmp_path: Path,
) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    store.refusing = True
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)
    made.step(feed([line(1)]))
    clock.seconds = provision.RESEND_EVERY
    made.step(feed([line(2)]))
    kinds = [kind for kind, _ in bucket.calls]
    assert kinds.count("LIST") == 2 and "GET" not in kinds


def test_a_refused_list_is_said_and_pages_nothing(tmp_path: Path) -> None:
    # Before the grant is applied the list answers 403, and the drift check pages that.
    store, bucket, clock = Store(), Bucket(), Clock()
    bucket.failing = {"LIST": 403}
    made, told, _ = vm(tmp_path / "a", store, bucket, clock)
    for _ in range(3):
        made.step(feed([]))
        clock.seconds += 3600
    assert alarms(told) == []
    assert "s3 refused a list of heartbeats/paper/shipper/ with 403 AccessDenied" in told[-1]


@pytest.mark.parametrize(("seconds", "pages"), [(3599, False), (3600, True)])
def test_a_list_with_no_answer_counts_from_the_last_one_answered(
    tmp_path: Path, seconds: int, pages: bool
) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    made, told, _ = vm(tmp_path / "a", store, bucket, clock)
    clock.seconds = 60
    made.step(feed([]))
    bucket.failing = {"LIST": 0}
    clock.seconds = 60 + seconds
    made.step(feed([]))
    assert bool(alarms(told)) is pages
    bucket.failing = {}
    clock.seconds += provision.RESEND_EVERY
    made.step(feed([]))
    assert "lag 0%" in told[-1]


@pytest.mark.parametrize(("minutes", "pages"), [(59, False), (60, True)])
def test_a_saved_line_pages_an_hour_after_it_was_written(
    tmp_path: Path, minutes: int, pages: bool
) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    store.refused = {f"ithildin-data@1.service/{BOOT}"}
    made, told, _ = vm(tmp_path / "a", store, bucket, clock)
    oldest = provision.saved_name(NOW - dt.timedelta(minutes=minutes))
    bucket.put(PREFIX + oldest, provision.saved_body(filed([line(1)])))
    bucket.put(PREFIX + provision.saved_name(NOW), provision.saved_body(filed([line(2)])))
    made.step(feed([]))
    assert [a.cause for _, a in alarms(told)] == (["shipper.behind"] if pages else [])


def test_a_line_saved_since_the_last_list_counts_from_when_it_was_written(tmp_path: Path) -> None:
    # A refused list counts for nothing itself, so the page comes from the line just saved.
    store, bucket, clock = Store(), Bucket(), Clock()
    store.refusing, bucket.failing = True, {"LIST": 403}
    made, told, _ = vm(tmp_path / "a", store, bucket, clock)
    made.step(feed([line(1, at=NOW - dt.timedelta(hours=1))]))
    assert made.pending == [] and len(bucket.unsent()) == 1
    assert [a.cause for _, a in alarms(told)] == ["shipper.behind"]


def test_a_batch_is_named_by_its_oldest_line_whatever_order_the_journal_gave(
    tmp_path: Path,
) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    store.refusing = True
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)
    late, early = line(1, "late"), line(2, "early", at=NOW - dt.timedelta(minutes=5))
    made.step(feed([late, early]))
    (key,) = bucket.unsent()
    assert provision.saved_time(key.removeprefix(PREFIX)) == early.at
    store.refusing = False
    clock.seconds = provision.RESEND_EVERY
    made.step(feed([]))
    assert store.texts() == ["early", "late"]


def test_nothing_is_sent_from_a_list_the_bucket_did_not_finish(tmp_path: Path) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    store.refused = {provision.stream_of(line(1))}
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)
    bucket.put(
        PREFIX + "20261215T145900000000Z-0a1b2c3d.jsonl", provision.saved_body(filed([line(1)]))
    )
    made.step(feed([]))
    assert made.unsent
    # An older list may name a batch another VM has sent since.
    store.refused, bucket.failing, bucket.calls = set(), {"LIST": 403}, []
    clock.seconds = provision.RESEND_EVERY
    made.step(feed([]))
    assert bucket.calls == [("LIST", "")] and store.streams == {}


def test_a_slow_bucket_leaves_the_rest_for_the_next_minute(tmp_path: Path, monkeypatch) -> None:
    store, bucket, clock = Store(), Bucket(page=1), Clock()
    answer = bucket.open

    def slow(request, timeout):
        clock.seconds += provision.SAVE_BUDGET / 2
        return answer(request, timeout)

    monkeypatch.setattr(bucket, "open", slow)
    monkeypatch.setattr(provision, "BATCH_EVENTS", 1)
    store.refusing = True
    made, _, _ = vm(tmp_path / "a", store, bucket, clock)
    for n in range(1, 5):
        made.take(line(n, at=NOW + dt.timedelta(seconds=n)))
    assert not made.flush()
    made.save_held()
    # Two saves fill the budget, and the other two lines wait with the cursor where it was.
    assert len(bucket.unsent()) == 2 and len(made.pending) == 2 and made.cursor() is None
    made.save_held()
    assert len(bucket.unsent()) == 4 and made.pending == [] and made.cursor() == cursor(4)
    # A list of four pages does not finish in its budget, so it reads as no answer.
    bucket.calls = []
    assert not made.list_saved(clock.tick())
    assert len(bucket.calls) == 2 and made._unanswered


def test_a_shipper_told_to_stop_saves_only_in_its_drain(tmp_path: Path) -> None:
    store, bucket, clock = Store(), Bucket(), Clock()
    store.refusing = True
    made, _, _ = vm(tmp_path / "a", store, bucket, clock, stopping=lambda: True)
    made.step(feed([line(1)]))
    # The pass under way starts no call to the bucket, which its stop has no time for twice.
    assert bucket.calls == []
    made.drain(feed([line(2)]))
    assert len(rows(bucket)) == 2 and made.cursor() == cursor(2)
    assert [kind for kind, _ in bucket.calls] == ["PUT"]


def test_a_stream_whose_lines_span_a_day_is_written_in_two_calls(tmp_path: Path) -> None:
    # The store refuses a call that spans more than 24 hours whole, which held every line
    # behind it for good, as #824 found.
    store = Store()
    calls: list[int] = []
    write = store.write
    store.write = lambda s, e: calls.append(len(e)) or write(s, e)  # type: ignore[method-assign]
    made, _, _ = shipper(tmp_path, store)
    day = dt.timedelta(hours=24)
    second = dt.timedelta(seconds=1)
    for n, back in enumerate((day * 2, day + second, day, day * 0, day * 0), 1):
        made.take(line(n, at=NOW - back))
    assert made.flush()
    # A cut starts a new span, so the lines after it share a call again.
    assert calls == [2, 1, 2] and len(store.messages()) == 5


def test_a_saved_name_sorts_by_its_time_and_takes_no_other_form() -> None:
    earlier, later = (provision.saved_name(NOW + dt.timedelta(microseconds=n)) for n in (0, 1))
    assert earlier < later and provision.saved_time(earlier) == NOW
    assert provision.saved_name(NOW) != provision.saved_name(NOW)
    assert provision.withhold_secrets(PREFIX + earlier) == PREFIX + earlier
    for other in ("", "a.jsonl", earlier + "x", "x/" + earlier, earlier.replace("Z-", "-")):
        assert provision.saved_time(other) is None, other
    # No heartbeat's reader takes a batch for a heartbeat.
    assert keys.read_heartbeat_time(PREFIX + earlier) is None
    assert keys.heartbeats_prefix("paper", "shipper") == PREFIX


@pytest.mark.parametrize(
    ("status", "calls", "raised"),
    [(403, 1, provision.Failed), (503, 1, provision.NoAnswer), (0, 1, provision.NoAnswer)],
)
def test_a_call_that_comes_again_is_tried_once(status: int, calls: int, raised) -> None:
    bucket = Bucket()
    saved = bucket.saved()
    bucket.failing = {"LIST": status, "GET": status, "PUT": status}
    for call in (
        lambda: saved.page(None),
        lambda: saved.read("a.jsonl"),
        lambda: saved.rewrite("a.jsonl", b"", '"1"'),
    ):
        bucket.calls.clear()
        with pytest.raises(provision.Failed) as found:
            call()
        assert len(bucket.calls) == calls and type(found.value) is raised
    bucket.calls.clear()
    with pytest.raises(provision.Failed):
        saved.save("a.jsonl", b"x")
    assert len(bucket.calls) == (1 if status == 403 else provision.TRIES)


def test_a_list_that_is_not_one_reads_as_no_answer() -> None:
    aws = provision.Aws("us-east-1", provision.Credential("K", "s", "t", NOW), tries=1)
    odd = b'<?xml version="1.0" encoding="no-such"?><ListBucketResult/>'
    for body in (b"", b"<html>", b"<ListBucketResult/>", odd):
        aws.opener = lambda request, timeout, body=body: (200, body)
        with pytest.raises(provision.NoAnswer):
            aws.list_page("ithildin-runtime-paper", PREFIX)


def test_the_running_shipper_signs_each_call_with_the_credential_file(
    tmp_path: Path, monkeypatch
) -> None:
    # `ship` whole, against both services: the group refuses, the bucket takes the lines, and
    # both answer the next pass.
    bucket, stopping = Bucket(), threading.Event()
    sent: list[dict] = []

    def opener(request, timeout):
        assert "Credential=FILEKEY/" in request.get_header("Authorization")
        if ".s3." in request.full_url:
            return bucket.open(request, timeout)
        assert request.full_url == "https://logs.us-east-1.amazonaws.com/"
        if not bucket.objects:
            return 400, b'{"__type":"ThrottlingException"}'
        if request.get_header("X-amz-target").endswith(".PutLogEvents"):
            sent.extend(json.loads(request.data)["logEvents"])
        return 200, b"{}"

    held = [line(1, "refused at first")]

    def reader(after):
        def lines(wait):
            if sent:
                stopping.set()
            return held.pop(0) if held else None

        return lines

    credential = tmp_path / "credentials"
    credential.write_text(provision.credential_file(provision.Credential("FILEKEY", "s", "t", NOW)))
    monkeypatch.setattr(provision, "SHIP_CREDENTIAL", credential)
    monkeypatch.setattr(provision, "SHIP_STATE", tmp_path)
    monkeypatch.setattr(provision, "RESEND_EVERY", 0.0)
    provision.ship(
        "/ithildin/paper/host",
        "us-east-1",
        "ithildin-runtime-paper",
        PREFIX,
        opener,
        reader=reader,
        stopping=stopping,
    )
    assert [json.loads(event["message"])["message"] for event in sent] == ["refused at first"]
    assert (tmp_path / "cursor").read_text() == cursor(1)
    assert list(bucket.objects.values()) == [b""]


def test_the_running_shipper_tries_a_list_once_and_starts_none_in_a_stop(
    tmp_path: Path, monkeypatch
) -> None:
    # `ship` whole again: the bucket answers no list, and the stop comes in the third pass,
    # while the group is refusing.
    bucket, stopping = Bucket(), threading.Event()
    bucket.failing = {"LIST": 503}
    listed: list[int] = []

    def opener(request, timeout):
        if ".s3." in request.full_url:
            return bucket.open(request, timeout)
        if len(listed) == 3:
            stopping.set()
            return 400, b'{"__type":"ThrottlingException"}'
        return 200, b"{}"

    def reader(after):
        def lines(wait):
            if stopping.is_set():
                return None
            listed.append(len(bucket.calls))
            return line(len(listed)) if len(listed) in (1, 3) else None

        return lines

    credential = tmp_path / "credentials"
    credential.write_text(provision.credential_file(provision.Credential("FILEKEY", "s", "t", NOW)))
    monkeypatch.setattr(provision, "SHIP_CREDENTIAL", credential)
    monkeypatch.setattr(provision, "SHIP_STATE", tmp_path)
    monkeypatch.setattr(provision, "RESEND_EVERY", 0.0)
    monkeypatch.setattr(provision, "SAVE_EVERY", 0.0)
    monkeypatch.setattr(provision, "BATCH_EVENTS", 1)
    provision.ship(
        "/ithildin/paper/host",
        "us-east-1",
        "ithildin-runtime-paper",
        PREFIX,
        opener,
        reader=reader,
        stopping=stopping,
    )
    # One list in each of the two passes before the stop, none in the pass it came in, and
    # then the drain's own save.
    assert [kind for kind, _ in bucket.calls] == ["LIST", "LIST", "PUT"]


def test_the_running_shipper_waits_out_a_write_and_a_save_and_no_send(
    tmp_path: Path, monkeypatch
) -> None:
    # `ship` whole again: neither store answers a write, and one batch is saved already. The
    # units' time limits rest on how many times each call is tried.
    bucket, stopping = Bucket(), threading.Event()
    bucket.put(
        PREFIX + "20261215T145900000000Z-0a1b2c3d.jsonl",
        provision.saved_body(filed([line(9, "saved")])),
    )
    bucket.failing = {"PUT": 503}
    tried: list[str] = []
    held: list[provision.JournalLine | None] = [None, line(1, "held")]

    def opener(request, timeout):
        if ".s3." in request.full_url:
            # The stop comes with the save's last try.
            if [kind for kind, _ in bucket.calls].count("PUT") == provision.TRIES - 1:
                stopping.set()
            return bucket.open(request, timeout)
        if not request.get_header("X-amz-target").endswith(".PutLogEvents"):
            return 200, b"{}"
        (event,) = json.loads(request.data)["logEvents"]
        tried.append(json.loads(event["message"])["message"])
        return 503, b""

    def reader(after):
        return lambda wait: held.pop(0) if held else None

    credential = tmp_path / "credentials"
    credential.write_text(provision.credential_file(provision.Credential("FILEKEY", "s", "t", NOW)))
    monkeypatch.setattr(provision, "SHIP_CREDENTIAL", credential)
    monkeypatch.setattr(provision, "SHIP_STATE", tmp_path)
    monkeypatch.setattr(provision, "SAVE_EVERY", 0.0)
    monkeypatch.setattr(provision, "BATCH_EVENTS", 1)
    monkeypatch.setattr(provision, "PAUSE", 0.0)
    provision.ship(
        "/ithildin/paper/host",
        "us-east-1",
        "ithildin-runtime-paper",
        PREFIX,
        opener,
        reader=reader,
        stopping=stopping,
    )
    assert tried[:4] == ["saved", "held", "held", "held"]
    saves = [kind for kind, _ in bucket.calls].count("PUT")
    # The pass that held the line saves it, and so does the drain.
    assert saves == 2 * provision.TRIES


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
    given = stores(Store()) | given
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


def _shell_time(form: str, at: dt.datetime) -> str:
    """What `date -u` prints of `at` in this form, whose letters `strftime` shares."""
    return at.strftime(form.replace("%F", "%Y-%m-%d").replace("%T", "%H:%M:%S"))


def test_the_lag_drills_planted_batch_is_sent_by_no_shipper_and_pages_in_30_minutes(
    tmp_path: Path, capsys
) -> None:
    drill = _paper_drill("Drill the lag alarm")
    plant = re.search(
        r"""planted="\$\(date -u -v-(\d+)M \+(\S+)\)(\S+)"; echo "\$planted"\n"""
        r"""   echo '(.+)' \| aws s3 cp - "s3://ithildin-runtime-paper/(\S+)\$planted" """,
        drill,
    )
    assert plant is not None
    age = dt.timedelta(minutes=int(plant[1]))
    planted = _shell_time(plant[2], NOW - age) + plant[3]
    assert plant[5] == PREFIX and provision.saved_time(planted) == NOW - age
    ((stream, _),) = provision.saved_events(plant[4].encode())
    # CloudWatch Logs takes a stream's name of this form alone, so it refuses the planted one.
    assert not re.fullmatch(r"[^:*]{1,512}", stream)
    clock, bucket = Clock(), Bucket()
    bucket.put(PREFIX + planted, plant[4].encode() + b"\n")

    def answer(request, timeout):
        # CloudWatch Logs' answers to the shipper's two calls.
        named = json.loads(request.data)["logStreamName"]
        if ":" in named:
            return 400, b'{"__type":"InvalidParameterException"}'
        return 200, b"{}"

    aws = provision.Aws("us-east-1", provision.Credential("K", "s", "t", NOW), opener=answer)
    logs = provision.Logs(aws, "/ithildin/paper/host")
    given = {"write": logs.put, "resend": logs.put, "saved": bucket.saved()}
    host = _printed(tmp_path, **given, clock=clock.now, monotonic=clock.tick)
    host.step(feed([line(1)]))
    said = capsys.readouterr().out.splitlines()
    refusal = re.search(r"read `lines of <the planted name> (were not sent: [^`]+)`", drill)
    assert refusal is not None
    assert f"ithildin-provision: lines of {planted} {refusal[1]}" in said
    # The alarm comes when the planted line has waited an hour, and not a second before.
    wait = provision.SHIP_LAG_BOUND - age
    assert wait == dt.timedelta(minutes=30) and "| About 30 |" in drill
    clock.seconds = wait.total_seconds() - 1
    host.step(feed([]))
    assert not any(row.startswith("ALARM ") for row in capsys.readouterr().out.splitlines())
    clock.seconds += provision.REPORT_EVERY
    host.step(feed([]))
    said = capsys.readouterr().out.splitlines()
    (alarm,) = [row for row in said if row.startswith("ALARM ")]
    assert "InvalidParameterException" in alarm
    _names_its_page(drill, said)
    # The report the drill starts from and ends on names no batch, and the one between names it.
    assert any("1 batches there unsent" in row for row in said)
    delete = f'aws s3 rm "s3://ithildin-runtime-paper/{PREFIX}<the planted name>"'
    assert delete in drill
    del bucket.objects[PREFIX + planted]
    clock.seconds += provision.RESEND_EVERY
    host.step(feed([]))
    (report,) = capsys.readouterr().out.splitlines()
    assert "lag 0% of its" in report
    assert report.endswith("0 batches there unsent, 0 objects that are no batch")
    assert "`0 batches there unsent, 0 objects that are no batch` at its end" in drill


def test_the_lag_drill_cuts_the_log_store_off_and_a_timer_ends_it() -> None:
    drill = _paper_drill("Drill the lag alarm")
    # The timer holds a clock time. A count of minutes starts again when a reload of systemd
    # comes between. The address stops only where the timer runs.
    cut = re.search(
        r"""--on-calendar="\$\(date -u -d '\+(\d+) minutes' '\+%F %T UTC'\)" --unit (\S+) """
        r"""/usr/bin/sed -i /(\S+)/d /etc/hosts && echo '127\.0\.0\.1 (\S+) # (\S+)' """
        r"""\| sudo tee -a /etc/hosts""",
        drill,
    )
    assert cut is not None and cut[2] == cut[3] == cut[5]
    asked: list[str] = []

    def refuse(request, timeout):
        asked.append(urllib.parse.urlsplit(request.full_url).netloc)
        raise ConnectionRefusedError

    aws = provision.Aws(
        "us-east-1", provision.Credential("K", "s", "t", NOW), opener=refuse, pause=lambda _: None
    )
    with pytest.raises(provision.NoAnswer):
        provision.Logs(aws, "/ithildin/paper/host").put("s", [])
    assert set(asked) == {cut[4]}
    # The clearing commands and step 4's way back remove the same line.
    assert f"\n   sudo sed -i /{cut[3]}/d /etc/hosts\n" in drill
    # The saved lines are sent well before the planted one pages, so each reads as its own.
    minutes = dt.timedelta(minutes=int(cut[1]))
    assert minutes == dt.timedelta(minutes=10)
    assert minutes >= 5 * dt.timedelta(seconds=provision.SAVE_EVERY)
    # The one line the drill writes comes from a unit the shipper ships and nothing pages.
    unit = re.search(r"--unit=(\S+) echo ", drill)
    assert unit is not None and provision.SHIPPED_UNIT.fullmatch(unit[1])
    assert runtime_component(unit[1]) is None
    assert f"--log-stream-name-prefix {unit[1]}/ " in drill


def test_the_lag_drill_reads_the_lines_the_shipper_saves_and_sends(tmp_path: Path, capsys) -> None:
    drill = _paper_drill("Drill the lag alarm")
    store, bucket, clock = Store(), Bucket(), Clock()
    store.silent = True
    given = {"write": store.write, **stores(store, bucket)}
    host = _printed(tmp_path, **given, clock=clock.now, monotonic=clock.tick)
    host.step(feed([line(1), line(2)]))
    store.silent = False
    clock.seconds = provision.RESEND_EVERY
    host.step(feed([]))
    said = capsys.readouterr().out.splitlines()
    (key,) = bucket.objects
    name = key.removeprefix(PREFIX)
    refusal = re.search(r"The shipper's lines read `([^`]+)`, and then `([^`]+)`", drill)
    sent = re.search(r"a line `(sent [^`]+)`", drill)
    assert refusal is not None and sent is not None
    for wanted in (refusal[1], refusal[2], sent[1]):
        wanted = wanted.replace("<count>", "2").replace("<name>", name)
        assert f"ithildin-provision: {wanted}" in said, wanted
    # Each read of the shipper's lines but the planted batch's and the alarm's finds one here.
    for found in _greps(drill):
        if found.pattern != "were not sent" and "ALARM" not in found.pattern:
            assert all(
                any(re.search(part, row) for row in said) for part in found.pattern.split("|")
            )
    # Before the drills, the report shows the lag the first step asks for.
    (report,) = _greps(_paper_drill("Before the shipper's drills"))
    assert [row for row in said if report.search(row)] == [
        row for row in said if "passed over unread" in row
    ]


def test_the_leaked_lines_search_finds_a_saved_batch_by_its_unit() -> None:
    # The owner's search for saved copies of a unit's lines greps the batch for its stream.
    text = (ROOT / "docs" / "what-a-person-runs.md").read_text()
    (sought,) = re.findall(r"""grep -qF '("stream": "<unit>/)'""", text)
    # Where no version is there, a query on `Versions` alone prints `None`, which reads as a key.
    assert "'(Versions||`[]`)[?Size>`0`].[Key,VersionId]'" in text
    leaked, other = line(1, unit="ithildin-risk@1.service"), line(2)
    wanted = sought.replace("<unit>", "ithildin-risk@1.service").encode()
    assert wanted in provision.saved_body(filed([other, leaked]))
    assert wanted not in provision.saved_body(filed([other]))
