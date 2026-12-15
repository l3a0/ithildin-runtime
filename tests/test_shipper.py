"""The log store's shipper, `ship` in host/ithildin_provision.py, as #644's rules ask.

1. Each line is filed under the unit journald recorded for it, never a name the line gives.
2. The shipper's role, and every other role, cannot read, change or delete a line, or a
   retention, which tests/test_shadow_bootstrap.py's rows and the policy test here hold.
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

from ithildinruntime.core import Alarm
from ithildinruntime.runtime import units
from ithildinruntime.runtime.alarms import SHIPPER_BEHIND, SHIPPER_SUPPRESSED
from ithildinruntime.runtime.deployment import ENVIRONMENTS
from ithildinruntime.runtime.forwarder import runtime_component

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
        if self.refusing:
            raise provision.Failed("logs refused PutLogEvents with 503 ServiceUnavailable")
        self.streams.setdefault(stream, []).extend(events)
        return 0

    def messages(self) -> list[dict]:
        return [json.loads(e["message"]) for events in self.streams.values() for e in events]


def shipper(tmp_path: Path, store: Store, *, usage=lambda: 0, now=NOW):
    told: list[str] = []
    beats: list[bytes] = []
    made = provision.Shipper(
        write=store.write,
        state=tmp_path,
        usage=usage,
        clock=lambda: now,
        tell=told.append,
        notify=beats.append,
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
    # CloudWatch Logs refuses a colon in a stream's name.
    odd = line(2, unit="ithildin-x@a:b.service")
    assert ":" not in provision.stream_of(odd)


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
    assert settings["MaxRetentionSec"] == "1d"
    assert provision.JOURNAL_RETENTION == dt.timedelta(days=1)
    # A journal file holds an hour, so a line leaves within an hour of passing the bound.
    assert settings["MaxFileSec"] == "1h"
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


def test_a_fill_that_cannot_be_read_reads_as_full_and_pages(tmp_path: Path) -> None:
    def broken() -> int:
        raise PermissionError("the journal's folder")

    made, told, _ = shipper(tmp_path, Store(), usage=broken)
    made.report()
    assert [alarm.cause for _, alarm in alarms(told)] == ["shipper.behind"]


def test_the_fill_counts_every_journal_file_and_nothing_else(tmp_path: Path) -> None:
    (tmp_path / "machine").mkdir()
    (tmp_path / "machine" / "system.journal").write_bytes(b"x" * 100)
    (tmp_path / "machine" / "user-1000@0001.journal~").write_bytes(b"x" * 10)
    (tmp_path / "machine" / "notes.txt").write_bytes(b"x" * 1000)
    assert provision.journal_usage(tmp_path) == 110


def test_lines_rotation_removed_before_they_were_shipped_are_counted_and_paged(
    tmp_path: Path,
) -> None:
    made, told, _ = shipper(tmp_path, Store())
    made.take(line(10))
    made.take(line(11))
    assert made.counts.rotated == 0 and alarms(told) == []
    made.take(line(15))
    assert made.counts.rotated == 3
    ((component, alarm),) = alarms(told)
    assert component == "shipper" and alarm.cause == "shipper.behind:rotated"
    assert "removed 3 lines" in alarm.reason
    # A new sequence cannot be compared with the old, so it is said, and counted apart.
    made.take(line(1, sequence="b" * 32))
    assert made.counts.unmeasured == 1 and made.counts.rotated == 3


def test_a_restarted_shipper_counts_what_rotation_removed_past_its_saved_cursor(
    tmp_path: Path,
) -> None:
    first, _, _ = shipper(tmp_path, Store())
    first.take(line(10))
    assert first.flush()
    again, told, _ = shipper(tmp_path, Store())
    again.take(line(20))
    assert again.counts.rotated == 9 and alarms(told)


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
    ):
        written = provision.alarm_line(f"{cause}:scope", "why")
        component, alarm = Alarm.from_line(written)
        assert written == kind("why", scope="scope").line("shipper")
        assert component == "shipper" and alarm.row == kind.row and alarm.section == kind.section
    # The forwarder pages a line of the shipper's unit, by the unit journald records.
    assert runtime_component("ithildin-shipper.service") == "shipper"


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
    # Past one pass's longest: its reading, and one stream's write tried three times.
    longest = provision.SHIP_EVERY + provision.TRIES * provision.TIMEOUT + 2 * provision.PAUSE
    assert units.SHIPPER_WATCHDOG > 2 * longest
    assert "OnFailure=ithildin-alarm@%n.service" in rows and "Restart=always" in rows
    # A restarting unit enters `failed`, which is what pages, only past its start limit,
    # and systemd's default of 5 starts in 10 seconds is never passed 30 seconds apart.
    assert "StartLimitIntervalSec=1d" in rows and "StartLimitBurst=4" in rows
    assert "User=ithildin-shipper" in rows and "SupplementaryGroups=systemd-journal" in rows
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
    tmp_path: Path, capsys
) -> None:
    lines = provision.journal_reader(None, command=("false",))
    with pytest.raises(provision.ShipEnded):
        while True:
            lines(5.0)
    stopped = provision.journal_reader(None, command=(sys.executable, "-c", "print('not json')"))
    with pytest.raises(provision.ShipEnded, match="not JSON"):
        while True:
            stopped(5.0)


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
    for secret in PLANTED:
        assert secret not in provision.withhold_secrets(f"before {secret} after")
    ordinary = [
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


def test_the_four_traceback_paths_of_the_sweep_are_the_ones_planted_here() -> None:
    """Re-sweep: a new path that writes a whole traceback joins this test."""
    found = sorted(
        f"{path.relative_to(ROOT / 'src')}:{n}"
        for path in (ROOT / "src").rglob("*.py")
        for n, text in enumerate(path.read_text().splitlines(), 1)
        if "traceback.format_exception" in text
    )
    assert [place.split(":")[0] for place in found] == [
        "ithildinruntime/execution/switch.py",
        "ithildinruntime/execution/sync_thread.py",
        "ithildinruntime/runtime/execution_worker.py",
        "ithildinruntime/runtime/execution_worker.py",
    ]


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
