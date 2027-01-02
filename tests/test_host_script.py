"""The host's own commands in host/ithildin_host.py, which the units run as root, for #320.

Each command takes its `systemctl`, `docker` and `journalctl` calls through a
runner, so these tests hand it one that records each call and answers as a
host would. CI's `units` job runs the same file under the runner's systemd.
The watchdog's kernel events are Linux's, so its test runs only there.
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from ithildinruntime.runtime import entry, units
from ithildinruntime.runtime.deployment import ENVIRONMENTS, SESSION_STOP, SESSION_TIMER

ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("ithildin_host", ROOT / "host" / "ithildin_host.py")
assert _SPEC is not None and _SPEC.loader is not None
host = importlib.util.module_from_spec(_SPEC)
sys.modules["ithildin_host"] = host
_SPEC.loader.exec_module(host)

NEW_YORK = ZoneInfo("America/New_York")
START, STOP = SESSION_TIMER.local, SESSION_STOP.local


class Runner:
    """Records each command, and answers from `answers` by its first words.

    A `systemctl show` answers by the unit it names, so a test can tell which unit a
    handler read. Every other command answers by its first two words.
    """

    def __init__(
        self, answers: dict[tuple[str, ...], tuple[int, str] | tuple[int, str, str]] | None = None
    ) -> None:
        self.calls: list[list[str]] = []
        # The target always names its services, none of them running unless a test says so.
        members = ("systemctl", "show", "--property=ConsistsOf")
        stopped = (0, "Id=ithildin-supervisor.service\nActiveState=inactive\n")
        self.answers = {
            members: (0, "ithildin-supervisor.service\n"),
            ("systemctl", "show", "--property=Id"): stopped,
            **(answers or {}),
        }

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        # A call the host bounds with `timeout` answers by the command it bounds.
        if argv[:1] == ["timeout"]:
            argv = argv[3:]
        key = tuple(argv[:3]) if argv[:2] == ["systemctl", "show"] else tuple(argv[:2])
        code, out, *err = self.answers.get(key, (0, ""))
        return subprocess.CompletedProcess(argv, code, out, err[0] if err else "")


def new_york(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=NEW_YORK).astimezone(UTC)


# 4. The boot window


@pytest.mark.parametrize(
    ("at", "inside"),
    [
        (new_york(2026, 12, 1, 8, 59), False),
        (new_york(2026, 12, 1, 9, 0), True),
        (new_york(2026, 12, 1, 13, 0), True),
        (new_york(2026, 12, 1, 17, 29), True),
        (new_york(2026, 12, 1, 17, 30), False),
        (new_york(2026, 12, 1, 23, 0), False),
        # A Saturday and a Sunday inside the hours start nothing.
        (new_york(2026, 12, 5, 13, 0), False),
        (new_york(2026, 12, 6, 13, 0), False),
        # The week's first and last minutes of the window.
        (new_york(2026, 11, 30, 8, 59), False),
        (new_york(2026, 12, 4, 17, 29), True),
    ],
    ids=[
        "before",
        "at start",
        "inside",
        "last minute",
        "at stop",
        "after",
        "saturday",
        "sunday",
        "monday before",
        "friday last minute",
    ],
)
def test_a_boot_starts_the_run_only_inside_a_weekdays_window(at: datetime, inside: bool) -> None:
    runner = Runner({("systemctl", "is-active"): (3, "")})
    assert host.boot(START, STOP, NEW_YORK, runner=runner, now=lambda: at) is inside
    started = [
        ["systemctl", "is-active", "--quiet", "ithildin.target"],
        ["systemctl", "start", "--no-block", "ithildin-start.service"],
    ]
    assert runner.calls == (started if inside else [])


def test_a_boot_inside_the_window_leaves_a_target_the_timer_already_started() -> None:
    """A second start would find the target running and fail, which pages."""
    runner = Runner({("systemctl", "is-active"): (0, "")})
    at = new_york(2026, 12, 1, 9, 1)
    assert host.boot(START, STOP, NEW_YORK, runner=runner, now=lambda: at) is False
    assert runner.calls == [["systemctl", "is-active", "--quiet", "ithildin.target"]]


# 5. The start timer's service, and 6. the stop timer's


def test_the_morning_start_clears_failures_removes_the_last_release_file_and_starts(
    tmp_path: Path,
) -> None:
    release = tmp_path / "release"
    release.write_text("sha256:yesterday\nrun\nboot\n")
    alarms = tmp_path / "alarms"
    alarms.mkdir()
    (alarms / "ithildin-alpha@1.service.json").write_text('{"outcome": "limit", "at": 1}')
    runner = Runner({("systemctl", "is-active"): (3, "")})
    assert host.start(runner=runner, release_file=release, alarms=alarms) == 0
    assert runner.calls[:2] == [
        ["systemctl", "reset-failed", "ithildin-*"],
        ["systemctl", "is-active", "--quiet", "ithildin.target"],
    ]
    assert runner.calls[-1] == ["systemctl", "start", "--no-block", "ithildin.target"]
    assert not release.exists()
    # A new run's first failure of each unit pages again.
    assert list(alarms.iterdir()) == []


def test_the_morning_start_starts_a_log_shipper_its_start_limit_left_down(tmp_path: Path) -> None:
    unit = tmp_path / "ithildin-shipper.service"
    runner = Runner({("systemctl", "is-active"): (3, "")})
    host.start(runner=runner, release_file=tmp_path / "r", alarms=tmp_path / "a", shipper=unit)
    start = ["systemctl", "start", "--no-block", "ithildin-shipper.service"]
    # A VM with no log shipper, CI's, starts none.
    assert start not in runner.calls
    unit.write_text("[Unit]\n")
    runner = Runner({("systemctl", "is-active"): (3, "")})
    host.start(runner=runner, release_file=tmp_path / "r", alarms=tmp_path / "a", shipper=unit)
    assert runner.calls[:2] == [["systemctl", "reset-failed", "ithildin-*"], start]
    assert host.SHIPPER_UNIT.name == "ithildin-shipper.service"
    assert "systemd/ithildin-shipper.service" in units.host_files(ENVIRONMENTS["shadow"])


def test_a_start_while_the_target_runs_keeps_its_release_file_and_fails(tmp_path: Path) -> None:
    release = tmp_path / "release"
    release.write_text("sha256:today\nrun\nboot\n")
    runner = Runner({("systemctl", "is-active"): (0, "")})
    # Failing pages, since workers started early may run on the last run's release.
    assert host.start(runner=runner, release_file=release, alarms=tmp_path / "none") == 1
    assert runner.calls[0] == ["systemctl", "reset-failed", "ithildin-*"]
    assert ["systemctl", "start", "--no-block", "ithildin.target"] not in runner.calls
    assert release.exists()


MEMBERS = "ithildin-supervisor.service ithildin-data@1.service ithildin-workers.target"


def _members(argv: list[str]) -> bool:
    """The read of the target's members."""
    return argv[1] == "show" and "--property=ConsistsOf" in argv


def _states(argv: list[str]) -> bool:
    """The read of the members' states."""
    return argv[1] == "show" and "--property=Id" in argv


class Stopping:
    """`systemctl` whose target's members, read from `ConsistsOf`, go on stopping a while."""

    def __init__(
        self,
        listings: list[str],
        code: int = 0,
        release: Path | None = None,
        members: str = MEMBERS,
    ) -> None:
        self.listings, self.code, self.release, self.members = listings, code, release, members
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        if _members(argv):
            return subprocess.CompletedProcess(argv, 0, self.members + "\n", "")
        if _states(argv):
            # Like systemd's `show`: a block for each unit asked, in the order asked. A row a
            # test gives, as `<unit> <load> <active> <sub>`, sets its unit's state, a row with
            # no third field gives an empty one, and every other unit asked is stopped.
            out = self.listings.pop(0) if self.listings else ""
            rows = {row.split()[0]: row.split() for row in out.splitlines() if row.strip()}
            asked = [a for a in argv[2:] if not a.startswith("--")]
            blocks = []
            for unit in asked:
                row = rows.get(unit, [unit, "loaded", "inactive"])
                blocks.append(f"Id={unit}\nActiveState={row[2] if len(row) > 2 else ''}\n")
            return subprocess.CompletedProcess(argv, 0, "\n".join(blocks), "")
        if self.release is not None and argv[1] == "stop":
            # The release file stays until the target has been asked to stop.
            assert self.release.exists()
        return subprocess.CompletedProcess(argv, self.code, "", "")


def test_the_stop_waits_for_each_unit_then_removes_the_runs_release_file(tmp_path: Path) -> None:
    """The target's stop returns at once, while each unit part of it goes on stopping."""
    release = tmp_path / "release"
    release.write_text("sha256:today\nrun\nboot\n")
    still = "ithildin-supervisor.service loaded deactivating stop-sigterm the supervisor\n"
    runner = Stopping([still, still, ""], release=release)
    pauses: list[float] = []

    def pause(seconds: float) -> None:
        # The release file stays while any unit still runs, since the supervisor writes it.
        assert release.exists()
        pauses.append(seconds)

    assert host.stop(runner=runner, release_file=release, pause=pause, within=60) == 0
    assert runner.calls[0] == ["systemctl", "stop", "ithildin.target"]
    # It asks systemd for the target's members, and lists those services alone by state.
    assert runner.calls[1] == [
        "systemctl",
        "show",
        "--property=ConsistsOf",
        "--value",
        "ithildin.target",
    ]
    assert runner.calls[2][:4] == ["systemctl", "show", "--property=Id", "--property=ActiveState"]
    assert runner.calls[2][-2:] == ["ithildin-data@1.service", "ithildin-supervisor.service"]
    assert pauses == [host.STOP_PAUSE] * 2 and not release.exists()


def test_a_unit_outside_the_target_is_never_waited_on(tmp_path: Path) -> None:
    """A host unit outside the run, such as the credential writer, runs all day and is no member."""
    runner = Stopping([""], members="ithildin-supervisor.service")
    # A member that has stopped is listed as inactive.
    assert host.running_units(runner) == []
    (listed,) = [call for call in runner.calls if _states(call)]
    assert not any("*" in word for word in listed)
    assert listed[-1] == "ithildin-supervisor.service"


@pytest.mark.parametrize(
    ("code", "listings"), [(1, []), (0, ["ithildin-data@1.service loaded active running x\n"] * 99)]
)
def test_a_stop_that_does_not_finish_fails_and_still_removes_the_release_file(
    tmp_path: Path, code: int, listings: list[str]
) -> None:
    release = tmp_path / "release"
    release.write_text("sha256:today\nrun\nboot\n")
    runner = Stopping(listings, code)
    now = [0.0]

    def pause(seconds: float) -> None:
        now[0] += seconds

    assert (
        host.stop(runner=runner, release_file=release, pause=pause, within=6, clock=lambda: now[0])
        == 1
    )
    # With a unit still running it waited its bound and no longer, three pauses of two
    # seconds, and with none it waited not at all.
    assert now[0] == (6 if listings else 0)
    # A worker started by hand before the next run finds no release to start on.
    assert not release.exists()


def test_a_page_record_that_cannot_be_cleared_never_stops_the_morning_start(
    tmp_path: Path,
) -> None:
    alarms = tmp_path / "alarms"
    alarms.mkdir()
    # A folder where a record would be cannot be unlinked as a file.
    (alarms / "ithildin-x.service.json").mkdir()
    runner = Runner({("systemctl", "is-active"): (3, "")})
    assert host.start(runner=runner, release_file=tmp_path / "release", alarms=alarms) == 0
    assert ["systemctl", "start", "--no-block", "ithildin.target"] in runner.calls


# 1. The stop handler


def _stop_folders(tmp_path: Path) -> tuple[Path, Path]:
    stops, beats = tmp_path / "stops", tmp_path / "beat"
    (stops / "ithildin-data@1").mkdir(parents=True)
    (beats / "ithildin-data@1").mkdir(parents=True)
    (beats / "ithildin-data@1" / "heartbeat").touch()
    return stops, beats


def test_a_stop_records_why_with_the_restarts_and_the_errors_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stops, beats = _stop_folders(tmp_path)
    tail = "\n".join(f"line {n}" for n in range(60)) + "\n"
    runner = Runner(
        {
            ("journalctl", "_SYSTEMD_INVOCATION_ID=abcdef0123"): (0, tail),
            ("systemctl", "show", "ithildin-data@1.service"): (
                0,
                "NRestarts=2\nActiveState=deactivating\n",
            ),
            ("docker", "inspect"): GONE,
        }
    )
    environ = {
        "INVOCATION_ID": "abcdef0123",
        "SERVICE_RESULT": "exit-code",
        "EXIT_CODE": "exited",
        "EXIT_STATUS": "137",
    }
    owners: list[tuple[int, int]] = []
    real = os.fchown
    monkeypatch.setattr(
        host.os, "fchown", lambda fd, uid, gid: (owners.append((uid, gid)), real(fd, uid, gid))
    )
    at = datetime(2026, 12, 1, 15, 0, 1, 2, tzinfo=UTC)
    written = host.stopped(
        "ithildin-data@1.service",
        environ=environ,
        runner=runner,
        stops=stops,
        beats=beats,
        now=lambda: at,
    )
    assert written == stops / "ithildin-data@1" / "20261201T150001000002Z-abcdef01.json"
    record = json.loads(written.read_text())
    assert record == {
        "unit": "ithildin-data@1.service",
        "container": "ithildin-data-1",
        "at": "2026-12-01T15:00:01.000002Z",
        "invocation": "abcdef0123",
        "result": "exit-code",
        "exit_code": "exited",
        "exit_status": "137",
        "restarts": 2,
        "removed": True,
        "error_tail": [f"line {n}" for n in range(20, 60)],
    }
    # Root owns it, and the group that owns the folder, the component's, reads it.
    assert written.stat().st_mode & 0o777 == 0o640
    gid = (stops / "ithildin-data@1").stat().st_gid
    assert owners == [(0 if os.geteuid() == 0 else -1, gid)]
    assert written.stat().st_gid == gid
    assert not list((stops / "ithildin-data@1").glob("*.part"))
    # The watchdog stops watching, and the container a killed client left is removed, and
    # checked gone, before anything is read for the record.
    assert not (beats / "ithildin-data@1" / "heartbeat").exists()
    # Each Docker call is bounded, so a hung Docker still leaves the record.
    bound = ["timeout", "--kill-after=5", "20"]
    assert runner.calls[:2] == [
        [*bound, "docker", "rm", "--force", "ithildin-data-1"],
        [*bound, "docker", "inspect", "--type", "container", "ithildin-data-1"],
    ]


def test_a_link_planted_where_the_record_is_written_is_refused_and_its_target_untouched(
    tmp_path: Path,
) -> None:
    """The handler runs as root, so a link would turn its write, owner and mode on another file."""
    stops, beats = _stop_folders(tmp_path)
    victim = tmp_path / "victim"
    victim.write_text("kept\n")
    victim.chmod(0o644)
    at = datetime(2026, 12, 1, 15, 0, 1, 2, tzinfo=UTC)
    folder = stops / "ithildin-data@1"
    (folder / "20261201T150001000002Z-abcdef01.part").symlink_to(victim)
    written = host.stopped(
        "ithildin-data@1.service",
        environ={"INVOCATION_ID": "abcdef0123"},
        runner=Runner(),
        stops=stops,
        beats=beats,
        now=lambda: at,
    )
    assert written is None
    assert victim.read_text() == "kept\n" and victim.stat().st_mode & 0o777 == 0o644


def test_a_stop_with_no_record_folder_still_forgets_the_beat_and_removes_the_container(
    tmp_path: Path,
) -> None:
    runner = Runner()
    written = host.stopped(
        "ithildin-supervisor.service",
        environ={},
        runner=runner,
        stops=tmp_path / "none",
        beats=tmp_path / "beat",
    )
    assert written is None
    assert runner.calls[0][3:] == ["docker", "rm", "--force", "ithildin-supervisor"]


# Docker's answer to an inspect of a container it does not hold.
GONE = (1, "", "Error: No such container: ithildin-data-1\n")


@pytest.mark.parametrize(
    ("removal", "inspected", "gone", "inspects"),
    [
        ((0, ""), GONE, True, True),
        # `docker run --rm` removed a container that ended, so the removal finds none.
        ((1, "", "Error response from daemon: No such container: x\n"), GONE, True, True),
        # A Docker that refuses the removal for another reason leaves the container.
        ((1, "", "Error response from daemon: cannot remove container\n"), GONE, False, False),
        # The inspect still finds it, as a removal that raced a start can leave.
        ((0, ""), (0, "[{}]"), False, True),
        # A Docker that does not answer the inspect proves nothing.
        ((0, ""), (1, "", "Cannot connect to the Docker daemon\n"), False, True),
        # A removal or an inspect that `timeout` ended proves nothing either.
        ((124, ""), GONE, False, False),
        ((0, ""), (124, ""), False, True),
    ],
    ids=[
        "removed",
        "already-gone",
        "refused",
        "still-there",
        "inspect-fails",
        "removal-timed-out",
        "inspect-timed-out",
    ],
)
def test_a_stop_record_says_removed_only_once_docker_holds_no_such_container(
    tmp_path: Path, removal, inspected, gone: bool, inspects: bool
) -> None:
    stops, beats = _stop_folders(tmp_path)
    runner = Runner({("docker", "rm"): removal, ("docker", "inspect"): inspected})
    written = host.stopped(
        "ithildin-data@1.service",
        environ={"INVOCATION_ID": "abcdef0123"},
        runner=runner,
        stops=stops,
        beats=beats,
    )
    assert written is not None
    assert json.loads(written.read_text())["removed"] is gone
    assert any(call[3:5] == ["docker", "inspect"] for call in runner.calls) is inspects


# 2. The OnFailure handler


@pytest.mark.parametrize(
    ("state", "title", "then", "restarts"),
    [
        (
            {"ActiveState": "failed", "Result": "start-limit-hit", "NRestarts": "3"},
            "reached its start limit",
            "restarts it no more today",
            "3",
        ),
        (
            # systemd 259 counts the restart the limit refused, so 4 is a cap of 3 used.
            {
                "ActiveState": "failed",
                "Result": "exit-code",
                "NRestarts": "4",
                "StartLimitBurst": "4",
            },
            "reached its start limit",
            "restarts it no more today",
            "3",
        ),
        (
            {
                "ActiveState": "failed",
                "Result": "exit-code",
                "NRestarts": "3",
                "StartLimitBurst": "4",
            },
            "failed and stays down",
            "does not restart it",
            "3",
        ),
        (
            {"ActiveState": "activating", "SubState": "auto-restart", "NRestarts": "1"},
            "failed and restarts",
            "and systemd restarts it",
            "1",
        ),
        (
            # A unit still restarting is never at its limit, whatever the count and burst read.
            {
                "ActiveState": "activating",
                "SubState": "auto-restart",
                "NRestarts": "6",
                "StartLimitBurst": "5",
            },
            "failed and restarts",
            "and systemd restarts it",
            "6",
        ),
        (
            # systemd gives a unit with no limit its default burst of 5 all the same.
            {
                "ActiveState": "failed",
                "Result": "exit-code",
                "NRestarts": "178",
                "StartLimitBurst": "5",
                "StartLimitIntervalUSec": "0",
            },
            "failed and stays down",
            "does not restart it",
            "178",
        ),
        (
            # A limit's own interval, as systemd prints a day.
            {
                "ActiveState": "failed",
                "Result": "exit-code",
                "NRestarts": "4",
                "StartLimitBurst": "4",
                "StartLimitIntervalUSec": "1d",
            },
            "reached its start limit",
            "restarts it no more today",
            "3",
        ),
        (
            # The credential writer's limit, whose interval is an hour.
            {
                "ActiveState": "failed",
                "Result": "exit-code",
                "NRestarts": "8",
                "StartLimitBurst": "8",
                "StartLimitIntervalUSec": "1h",
            },
            "reached its start limit",
            "restarts it no more today",
            "7",
        ),
        (
            # systemd reads a burst of 0 as no limit too.
            {
                "ActiveState": "failed",
                "Result": "exit-code",
                "NRestarts": "1",
                "StartLimitBurst": "0",
                "StartLimitIntervalUSec": "1d",
            },
            "failed and stays down",
            "does not restart it",
            "1",
        ),
    ],
    ids=[
        "start limit by hand",
        "start limit on restart",
        "stays down",
        "restarting",
        "restarting past a burst",
        "no start limit",
        "start limit with its interval",
        "start limit over an hour",
        "burst of none",
    ],
)
def test_the_page_says_whether_the_unit_restarts(
    state: dict[str, str], title: str, then: str, restarts: str
) -> None:
    got, body = host.alarm_text("ithildin-alpha@1.service", "shadow", state)
    assert got == f"ithildin shadow: ithildin-alpha@1.service {title}"
    assert then in body
    assert f"it has restarted {restarts} times" in body
    assert "journalctl -u ithildin-alpha@1.service" in body
    assert "systemctl reset-failed ithildin-alpha@1.service" in body


def test_a_kill_names_the_watchdog_as_one_cause() -> None:
    state = {"ActiveState": "activating", "ExecMainStatus": "137"}
    _, body = host.alarm_text("ithildin-risk@1.service", "shadow", state)
    assert "journalctl -u ithildin-watchdog" in body
    _, body = host.alarm_text("ithildin-risk@1.service", "shadow", {"ExecMainStatus": "1"})
    assert "watchdog" not in body


def _host_settings(tmp_path: Path, address: str = "https://ntfy.example/topic") -> Path:
    topic = tmp_path / "push_topic"
    topic.write_text(address + "\n")
    settings = tmp_path / "settings.toml"
    settings.write_text(f'environment = "shadow"\npush_topic = "{topic}"\n')
    return settings


def test_the_handler_pages_the_topic_and_tries_again_on_a_refusal(tmp_path: Path) -> None:
    sent: list[tuple[str, str, str]] = []
    answers = iter([502, 200])

    def send(address: str, title: str, body: str) -> int:
        sent.append((address, title, body))
        return next(answers)

    runner = Runner(
        {
            ("systemctl", "show", "ithildin-alpha@1.service"): (
                0,
                "ActiveState=failed\nResult=start-limit-hit\n",
            )
        }
    )
    paused: list[float] = []
    code = host.alarm(
        "ithildin-alpha@1.service",
        runner=runner,
        settings=_host_settings(tmp_path),
        send=send,
        pause=paused.append,
        alarms=tmp_path / "alarms",
    )
    assert code == 0 and paused == [host.PAUSE]
    assert [address for address, _, _ in sent] == ["https://ntfy.example/topic"] * 2
    assert sent[0][1] == "ithildin shadow: ithildin-alpha@1.service reached its start limit"
    # It read the unit it pages about, and no other.
    shows = [call for call in runner.calls if call[:2] == ["systemctl", "show"]]
    assert {call[2] for call in shows} == {"ithildin-alpha@1.service"}


def test_an_execution_unit_past_five_restarts_never_pages_a_start_limit(tmp_path: Path) -> None:
    """The handler asks systemd for the interval, which alone says the unit has no limit (#756).

    The stand-in answers only the properties it is asked for, as `systemctl show` does.
    """
    shown = {
        "ActiveState": "failed",
        "SubState": "failed",
        "Result": "exit-code",
        "NRestarts": "178",
        "ExecMainStatus": "1",
        "StartLimitBurst": "5",
        "StartLimitIntervalUSec": "0",
    }
    titles: list[str] = []

    def run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        asked = [word.removeprefix("--property=") for word in argv if "--property=" in word]
        out = "".join(f"{name}={shown[name]}\n" for name in asked if name in shown)
        return subprocess.CompletedProcess(argv, 0, out, "")

    code = host.alarm(
        "ithildin-execution@2.service",
        runner=run,
        settings=_host_settings(tmp_path),
        send=lambda address, title, body: titles.append(title) or 200,
        alarms=tmp_path / "alarms",
    )
    assert code == 0
    assert titles == ["ithildin shadow: ithildin-execution@2.service failed and stays down"]


class Unit:
    """A unit's state that a test moves, read through `systemctl show`."""

    def __init__(self, name: str, state: str) -> None:
        self.name, self.state = name, state
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        assert argv[:3] == ["systemctl", "show", self.name]
        return subprocess.CompletedProcess(argv, 0, self.state, "")


RESTARTING = "ActiveState=activating\nSubState=auto-restart\nNRestarts=1\nStartLimitBurst=4\n"
AT_LIMIT = "ActiveState=failed\nResult=exit-code\nNRestarts=4\nStartLimitBurst=4\n"


def test_one_cause_pages_once_again_when_its_outcome_changes_and_again_each_hour(
    tmp_path: Path,
) -> None:
    titles: list[str] = []
    now = [1000.0]
    unit = Unit("ithildin-execution@1.service", RESTARTING)

    def page() -> int:
        return host.alarm(
            unit.name,
            runner=unit,
            settings=_host_settings(tmp_path),
            send=lambda address, title, body: titles.append(title) or 200,
            alarms=tmp_path / "alarms",
            clock=lambda: now[0],
        )

    assert page() == 0 and len(titles) == 1
    # Restarts in the same hour are one cause, held.
    now[0] += host.REPEAT - 1
    assert page() == 0 and len(titles) == 1
    # An hour on, it pages again.
    now[0] += 1
    assert page() == 0 and len(titles) == 2
    # A new outcome pages at once.
    unit.state = AT_LIMIT
    now[0] += 1
    assert page() == 0
    assert titles[-1] == f"ithildin shadow: {unit.name} reached its start limit"
    assert len(titles) == 3


def test_an_outcome_that_changes_while_the_handler_pages_pages_too(tmp_path: Path) -> None:
    """systemd merges a failure that comes while the handler runs into the run already going."""
    titles: list[str] = []
    unit = Unit("ithildin-alpha@1.service", RESTARTING)

    def send(address: str, title: str, body: str) -> int:
        titles.append(title)
        unit.state = AT_LIMIT
        return 200

    code = host.alarm(
        unit.name,
        runner=unit,
        settings=_host_settings(tmp_path),
        send=send,
        alarms=tmp_path / "alarms",
    )
    assert code == 0
    assert titles == [
        f"ithildin shadow: {unit.name} failed and restarts",
        f"ithildin shadow: {unit.name} reached its start limit",
    ]


def test_only_a_held_outcome_is_held_and_only_within_the_hour() -> None:
    assert host.due(None, "restarts", 0)
    assert not host.due({"outcome": "restarts", "at": 0}, "restarts", host.REPEAT - 1)
    assert host.due({"outcome": "restarts", "at": 0}, "restarts", host.REPEAT)
    assert host.due({"outcome": "restarts", "at": 0}, "limit", 1)
    assert host.due({"outcome": "restarts", "at": "x"}, "restarts", 1)
    # A unit whose state could not be read may be restarting, so it is held the same way.
    assert not host.due({"outcome": "unread", "at": 0}, "unread", host.REPEAT - 1)
    assert host.due({"outcome": "unread", "at": 0}, "unread", host.REPEAT)
    # Any change of outcome pages, so a failure always reaches the owner.
    assert host.due({"outcome": "restarts", "at": 0}, "unread", 1)
    assert host.due({"outcome": "unread", "at": 0}, "restarts", 1)
    assert host.due({"outcome": "down", "at": 0}, "restarts", 1)
    assert host.due({"outcome": "limit", "at": 0}, "unread", 1)
    # The credential writer's timer runs it again, so its failure is held the same way.
    assert not host.due({"outcome": "timer", "at": 0}, "timer", host.REPEAT - 1)
    assert host.due({"outcome": "timer", "at": 0}, "timer", host.REPEAT)
    # A unit down or at its limit fails again only after a person or the timer starts it.
    assert host.due({"outcome": "down", "at": 0}, "down", 1)
    assert host.due({"outcome": "limit", "at": 0}, "limit", 1)


def test_a_unit_that_stays_down_again_after_a_persons_start_pages_again(tmp_path: Path) -> None:
    titles: list[str] = []
    unit = Unit("ithildin-cost@2.service", "ActiveState=failed\nResult=exit-code\nNRestarts=0\n")

    def page() -> int:
        return host.alarm(
            unit.name,
            runner=unit,
            settings=_host_settings(tmp_path),
            send=lambda address, title, body: titles.append(title) or 200,
            alarms=tmp_path / "alarms",
            clock=lambda: 100.0,
        )

    assert page() == 0 and page() == 0
    assert titles == [f"ithildin shadow: {unit.name} failed and stays down"] * 2


def test_a_page_record_that_cannot_be_written_still_pages_the_limit(tmp_path: Path) -> None:
    """The record only holds back a repeat, so its failure drops no page."""
    titles: list[str] = []
    unit = Unit("ithildin-alpha@1.service", RESTARTING)
    blocked = tmp_path / "alarms"
    blocked.write_text("a file where the folder would be")

    def send(address: str, title: str, body: str) -> int:
        titles.append(title)
        unit.state = AT_LIMIT
        return 200

    code = host.alarm(
        unit.name, runner=unit, settings=_host_settings(tmp_path), send=send, alarms=blocked
    )
    assert code == 0
    assert titles == [
        f"ithildin shadow: {unit.name} failed and restarts",
        f"ithildin shadow: {unit.name} reached its start limit",
    ]


def test_the_handler_fails_once_every_try_is_refused(tmp_path: Path) -> None:
    def send(address: str, title: str, body: str) -> int:
        raise OSError("refused")

    code = host.alarm(
        "ithildin-alpha@1.service",
        runner=Runner(),
        settings=_host_settings(tmp_path),
        send=send,
        pause=lambda seconds: None,
        alarms=tmp_path / "alarms",
    )
    assert code == 1
    # A refused page is not remembered, so the next failure pages again.
    assert not (tmp_path / "alarms").exists()


@pytest.mark.parametrize("address", ["http://ntfy.example/topic", "", "https://a b"])
def test_the_handler_sends_nothing_without_one_https_address(
    tmp_path: Path, address: str, capsys: pytest.CaptureFixture[str]
) -> None:
    def send(address: str, title: str, body: str) -> int:
        raise AssertionError("nothing is sent")

    settings = _host_settings(tmp_path, address)
    code = host.alarm("x.service", runner=Runner(), settings=settings, send=send)
    assert code == 1
    # The address is the topic's only password, so no line shows it.
    out = capsys.readouterr().out
    assert "ntfy.example" not in out and "no page for x.service" in out


# 3. The watchdog


def test_a_beat_counts_from_its_event_and_a_removed_heartbeat_is_watched_no_more() -> None:
    seen: dict[str, float] = {"ithildin-data@1": 0.0}
    write = host._IN_CLOSE_WRITE
    assert not host.note(seen, "beat", "ithildin-data@1", write, "heartbeat", 25.0)
    assert host.stale_units(seen, 50.0, 30) == []
    assert not host.note(seen, "beat", "ithildin-data@1", host._IN_ATTRIB, "heartbeat", 40.0)
    assert host.stale_units(seen, 69.0, 30) == []
    assert not host.note(seen, "beat", "ithildin-data@1", host._IN_DELETE, "heartbeat", 41.0)
    assert seen == {}
    # Another file in the folder is no beat.
    assert not host.note(seen, "beat", "ithildin-data@1", write, "other", 42.0)
    assert seen == {}
    # A new unit's folder under the watched one asks for a look.
    assert host.note(seen, "beat", "beat", host._IN_CREATE | host._IN_ISDIR, "ithildin-x@1", 43.0)


def test_a_beat_older_than_the_bound_is_stale_and_a_younger_one_is_not() -> None:
    seen = {"ithildin-data@1": 100.0, "ithildin-data@2": 75.0, "ithildin-forwarder": 69.0}
    assert host.stale_units(seen, 98.0, 30) == []
    assert host.stale_units(seen, 99.0, 30) == ["ithildin-forwarder"]
    assert host.stale_units(seen, 105.0, 30) == ["ithildin-data@2", "ithildin-forwarder"]
    assert host.stale_units(seen, 130.0, 30) == [
        "ithildin-data@1",
        "ithildin-data@2",
        "ithildin-forwarder",
    ]


def test_the_watchdog_tells_systemd_through_its_socket() -> None:
    # A socket's path has a short limit, which pytest's own folders pass on macOS.
    path = Path(tempfile.mkdtemp(dir="/tmp")) / "notify"
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
        server.bind(str(path))
        host.notify(b"WATCHDOG=1", {"NOTIFY_SOCKET": str(path)})
        assert server.recv(64) == b"WATCHDOG=1"
    host.notify(b"WATCHDOG=1", {})


@pytest.mark.skipif(sys.platform != "linux", reason="inotify is Linux's")
def test_the_watchdog_kills_an_active_units_stale_container_once(tmp_path: Path) -> None:
    beats = tmp_path / "beat"
    for name in ("ithildin-data@1", "ithildin-risk@2", "ithildin-cost@1"):
        (beats / name).mkdir(parents=True)
    (beats / "ithildin-data@1" / "heartbeat").touch()
    (beats / "ithildin-risk@2" / "heartbeat").touch()
    # Cost has no heartbeat file, as a stopped unit has none, so it is not watched.
    times = iter([0.0, 0.0, 31.0, 31.0, 31.0, 40.0, 40.0])
    runner = Runner({("systemctl", "is-active"): (0, "")})
    inactive = {"ithildin-risk@2.service"}

    def run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["systemctl", "is-active"] and argv[-1] in inactive:
            runner.calls.append(argv)
            return subprocess.CompletedProcess(argv, 3, "", "")
        return runner(argv)

    host.watchdog(beats, 30, runner=run, clock=lambda: next(times), ticks=2)
    kills = [call for call in runner.calls if call[0] == "docker"]
    assert kills == [["docker", "kill", "--signal", "KILL", "ithildin-data-1"]]
    assert ["systemctl", "is-active", "--quiet", "ithildin-risk@2.service"] in runner.calls


@pytest.mark.skipif(sys.platform != "linux", reason="inotify is Linux's")
def test_a_touch_of_the_heartbeat_file_is_an_event_the_watchdog_reads(tmp_path: Path) -> None:
    folder = tmp_path / "beat" / "ithildin-data@1"
    folder.mkdir(parents=True)
    beat = folder / "heartbeat"
    beat.touch()
    events = host.Inotify()
    events.watch(folder, host._BEAT_EVENTS)
    os.utime(beat)
    assert ("ithildin-data@1", "heartbeat") in [(f, name) for f, _, name in events.read()]
    beat.unlink()
    assert any(mask & host._IN_DELETE for _, mask, _ in events.read())


# 7. The digest a unit reads


def test_a_digest_is_read_once_from_a_regular_file(tmp_path: Path) -> None:
    path = tmp_path / "release"
    path.write_text(f"sha256:{'b' * 64}\nrun\nboot\n")
    assert host.digest(path) == f"sha256:{'b' * 64}"


@pytest.mark.parametrize(
    "kind", ["link", "pipe", "folder", "missing", "form", "no prefix", "bare digits"]
)
def test_a_digest_refuses_anything_but_one_digest_in_a_regular_file(
    tmp_path: Path, kind: str
) -> None:
    """The supervisor's container writes the file, and root reads it, so nothing else will do."""
    path = tmp_path / "release"
    if kind == "link":
        target = tmp_path / "target"
        target.write_text(f"sha256:{'b' * 64}\n")
        path.symlink_to(target)
    elif kind == "pipe":
        # With no writer, a read that waits would hang the unit's start for good.
        os.mkfifo(path)
    elif kind == "folder":
        path.mkdir()
    elif kind == "form":
        path.write_text(f"sha256:{'B' * 64}\n")
    elif kind == "no prefix":
        path.write_text("b" * 71 + "\n")
    elif kind == "bare digits":
        # The right length with no prefix, which only the prefix's own check refuses.
        path.write_text("b" * 64 + "\n")

    # A read that waited on the pipe would hang the test, so a bound fails it by name.
    def overdue(signum: int, frame: object) -> None:
        raise TimeoutError("the read waited on the pipe")

    signal.signal(signal.SIGALRM, overdue)
    signal.alarm(10)
    try:
        with pytest.raises(ValueError):
            host.digest(path)
    finally:
        signal.alarm(0)


@pytest.mark.parametrize("command", ["start", "stop"])
@pytest.mark.parametrize("code", [0, 1])
def test_the_command_ends_with_what_its_step_returns(
    monkeypatch: pytest.MonkeyPatch, command: str, code: int
) -> None:
    """systemd reads the exit status, so a 1 lost here would fail no service and page nobody."""
    given: list[dict[str, object]] = []
    monkeypatch.setattr(host, command, lambda **kwargs: given.append(kwargs) or code)
    argv = [command, "--within", "1"] if command == "stop" else [command]
    assert host.main(argv) == code
    # The unit's own bound reaches the stop.
    assert given == ([{"within": 1.0}] if command == "stop" else [{}])


def test_the_digest_command_prints_the_digest_or_ends_with_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "release"
    path.write_text(f"sha256:{'c' * 64}\n")
    assert host.main(["digest", str(path)]) == 0
    assert capsys.readouterr().out == f"sha256:{'c' * 64}\n"
    path.write_text("c" * 71 + "\n")
    assert host.main(["digest", str(path)]) == 2
    assert "holds no one sha256 digest" in capsys.readouterr().err


def test_a_regular_file_planted_where_the_record_is_written_is_left_alone(tmp_path: Path) -> None:
    stops, beats = _stop_folders(tmp_path)
    at = datetime(2026, 12, 1, 15, 0, 1, 2, tzinfo=UTC)
    planted = stops / "ithildin-data@1" / "20261201T150001000002Z-abcdef01.part"
    planted.write_text("kept\n")
    written = host.stopped(
        "ithildin-data@1.service",
        environ={"INVOCATION_ID": "abcdef0123"},
        runner=Runner(),
        stops=stops,
        beats=beats,
        now=lambda: at,
    )
    assert written is None and planted.read_text() == "kept\n"


@pytest.mark.parametrize(
    "running",
    [
        "ithildin-execution@1.service loaded active running execution\n",
        # Between two crashes it is starting again, which counts as running too.
        "ithildin-execution@1.service loaded activating auto-restart execution\n",
        "ithildin-execution@1.service loaded reloading reload execution\n",
        # A state the code does not know counts as running.
        "ithildin-execution@1.service loaded refreshing refresh execution\n",
    ],
    ids=["running", "restarting", "reloading", "unknown"],
)
def test_a_unit_started_by_hand_after_the_stop_fails_the_morning_start(
    tmp_path: Path, running: str
) -> None:
    """The target reads inactive, yet a worker of the last run still runs on its release."""
    release = tmp_path / "release"
    release.write_text("sha256:yesterday\nrun\nboot\n")

    class Hand(Stopping):
        def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
            if argv[1] == "is-active":
                self.calls.append(argv)
                return subprocess.CompletedProcess(argv, 3, "", "")
            return super().__call__(argv)

    runner = Hand([running], members="ithildin-execution@1.service")
    assert host.start(runner=runner, release_file=release, alarms=tmp_path / "none") == 1
    assert ["systemctl", "start", "--no-block", "ithildin.target"] not in runner.calls
    assert release.exists()


def test_the_handler_times_its_repeats_on_the_monotonic_clock() -> None:
    """A step of the wall clock, such as the units check's own, must hold back no page."""
    assert inspect.signature(host.alarm).parameters["clock"].default is time.monotonic


def test_a_digest_reads_at_most_100_bytes_of_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Root reads a file the supervisor's container writes, so it reads no more than a line."""
    path = tmp_path / "release"
    path.write_text(f"sha256:{'d' * 64}\n" + "x" * 10_000)
    asked: list[int] = []
    real = os.read
    monkeypatch.setattr(host.os, "read", lambda fd, n: (asked.append(n), real(fd, n))[1])
    assert host.digest(path) == f"sha256:{'d' * 64}"
    assert asked == [100]


class Unreadable(Stopping):
    """`systemctl` that cannot say which units of the run run: either read fails."""

    def __init__(self, failing: str) -> None:
        super().__init__(["ithildin-data@1.service loaded active running data\n"])
        self.failing = failing

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        if (_members if self.failing == "members" else _states)(argv):
            self.calls.append(argv)
            # A full answer on stdout, so only the return code can mark the read as failed.
            asked = [a for a in argv[2:] if not a.startswith("--")]
            blocks = "\n".join(f"Id={unit}\nActiveState=inactive\n" for unit in asked)
            out = self.members + "\n" if self.failing == "members" else blocks
            return subprocess.CompletedProcess(argv, 1, out, "Connection timed out")
        if argv[1] == "is-active":
            self.calls.append(argv)
            return subprocess.CompletedProcess(argv, 3, "", "")
        return super().__call__(argv)


@pytest.mark.parametrize("failing", ["members", "states"])
def test_a_stop_that_cannot_read_its_units_fails_and_keeps_the_release_file(
    tmp_path: Path, failing: str
) -> None:
    """A query that failed is no list of nothing running, so the stop pages rather than end."""
    release = tmp_path / "release"
    release.write_text("sha256:today\nrun\nboot\n")
    stop = host.stop(
        runner=Unreadable(failing), release_file=release, pause=lambda s: None, within=6
    )
    assert stop == 1 and release.exists()


@pytest.mark.parametrize("failing", ["members", "states"])
def test_a_morning_start_that_cannot_read_the_units_starts_nothing(
    tmp_path: Path, failing: str
) -> None:
    runner = Unreadable(failing)
    release = tmp_path / "release"
    release.write_text("sha256:yesterday\nrun\nboot\n")
    assert host.start(runner=runner, release_file=release, alarms=tmp_path / "x") == 1
    assert ["systemctl", "start", "--no-block", "ithildin.target"] not in runner.calls
    # What may still run on it keeps the last run's release file, as a running target does.
    assert release.exists()


def test_a_target_that_names_no_service_reads_as_unread() -> None:
    """The target always names the supervisor, so a list of none is a read that failed."""
    with pytest.raises(host.UnitsUnread):
        host.running_units(Stopping([""], members="ithildin-workers.target"))


def test_a_unit_stopped_or_failed_is_not_running() -> None:
    rows = (
        "ithildin-supervisor.service loaded inactive dead supervisor\n"
        "ithildin-data@1.service loaded failed failed data\n"
        "ithildin-data@2.service loaded deactivating stop-sigterm data\n"
    )
    members = "ithildin-supervisor.service ithildin-data@1.service ithildin-data@2.service"
    assert host.running_units(Stopping([rows], members=members)) == ["ithildin-data@2.service"]


def test_a_list_that_fails_while_the_stop_waits_fails_the_stop_and_keeps_the_file(
    tmp_path: Path,
) -> None:
    release = tmp_path / "release"
    release.write_text("sha256:today\nrun\nboot\n")
    still = "ithildin-supervisor.service loaded deactivating stop-sigterm the supervisor\n"

    class FailsLater(Stopping):
        def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
            if _states(argv) and not self.listings:
                self.calls.append(argv)
                return subprocess.CompletedProcess(argv, 1, "", "Connection timed out")
            return super().__call__(argv)

    stop = host.stop(
        runner=FailsLater([still]), release_file=release, pause=lambda s: None, within=60
    )
    assert stop == 1 and release.exists()


def test_a_page_whose_state_systemd_would_not_give_says_so_and_is_held_an_hour(
    tmp_path: Path,
) -> None:
    titles: list[str] = []

    def fails(argv: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, "", "Failed to connect to bus")

    # An unread unit may be restarting, so a repeat is held for an hour, as a restart's is.
    for now in (100.0, 100.0 + host.REPEAT - 1, 100.0 + host.REPEAT):
        code = host.alarm(
            "ithildin-stop.service",
            runner=fails,
            settings=_host_settings(tmp_path),
            send=lambda address, title, body: titles.append(title) or 200,
            alarms=tmp_path / "alarms",
            clock=lambda now=now: now,
        )
        assert code == 0
    unread = "ithildin shadow: ithildin-stop.service failed, and its state could not be read"
    assert titles == [unread, unread]
    _, body = host.alarm_text("ithildin-stop.service", "shadow", {})
    assert "restarted an unknown number of times" in body
    assert "whether it restarts is unknown" in body and "restarted 0 times" not in body
    assert "Read `systemctl status ithildin-stop.service` and `systemctl is-system-running`" in body


def test_a_read_that_leaves_out_a_member_reads_as_unread(tmp_path: Path) -> None:
    """`show` gives a block for every unit asked, so one missing is a read that failed."""

    def short(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if _members(argv):
            return subprocess.CompletedProcess(argv, 0, MEMBERS + "\n", "")
        if _states(argv):
            block = "Id=ithildin-supervisor.service\nActiveState=inactive\n"
            return subprocess.CompletedProcess(argv, 0, block, "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    with pytest.raises(host.UnitsUnread):
        host.running_units(short)
    release = tmp_path / "release"
    release.write_text("sha256:today\nrun\nboot\n")
    assert host.stop(runner=short, release_file=release, pause=lambda s: None, within=6) == 1
    assert release.exists()


def test_a_state_with_no_active_state_reads_as_unread() -> None:
    def partial(argv: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, "NRestarts=1\n", "")

    assert host.unit_state("ithildin-data@1.service", partial) == {}


@pytest.mark.parametrize(
    ("code", "out"),
    [
        (1, "ActiveState=failed\nNRestarts=3\n"),
        (0, ""),
        (0, "NRestarts=1\n"),
        (0, "ActiveState=\nNRestarts=1\n"),
    ],
    ids=["a failed exit with output", "no output", "no active state", "an empty active state"],
)
def test_each_read_systemd_did_not_answer_pages_as_unread(
    tmp_path: Path, code: int, out: str
) -> None:
    titles: list[str] = []

    def show(argv: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, code, out, "")

    assert host.unit_state("ithildin-data@1.service", show) == {}
    host.alarm(
        "ithildin-data@1.service",
        runner=show,
        settings=_host_settings(tmp_path),
        send=lambda address, title, body: titles.append(title) or 200,
        alarms=tmp_path / "alarms",
    )
    assert titles == [
        "ithildin shadow: ithildin-data@1.service failed, and its state could not be read"
    ]


def test_an_empty_active_state_counts_as_running(tmp_path: Path) -> None:
    """A state systemd left empty is no proof the unit stopped."""
    release = tmp_path / "release"
    release.write_text("sha256:today\nrun\nboot\n")
    short = "ithildin-data@1.service loaded\n"
    runner = Stopping([short] * 99, members="ithildin-data@1.service")
    assert host.running_units(Stopping([short], members="ithildin-data@1.service")) == [
        "ithildin-data@1.service"
    ]
    now = [0.0]

    def pause(seconds: float) -> None:
        now[0] += seconds

    stop = host.stop(
        runner=runner, release_file=release, pause=pause, within=6, clock=lambda: now[0]
    )
    assert stop == 1


def test_a_stop_record_whose_count_systemd_did_not_give_writes_none(tmp_path: Path) -> None:
    stops, beats = _stop_folders(tmp_path)
    written = host.stopped(
        "ithildin-data@1.service",
        environ={"INVOCATION_ID": "abcdef0123"},
        runner=Runner(),
        stops=stops,
        beats=beats,
    )
    assert written is not None
    assert json.loads(written.read_text())["restarts"] is None


@pytest.mark.parametrize(
    "block",
    ["Id=ithildin-data@1.service\n", "Id=ithildin-data@1.service\nActiveState=\n"],
    ids=["no active state line", "an empty active state"],
)
def test_a_block_with_no_active_state_counts_as_running(block: str) -> None:
    def show(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if _members(argv):
            return subprocess.CompletedProcess(argv, 0, "ithildin-data@1.service\n", "")
        return subprocess.CompletedProcess(argv, 0, block, "")

    assert host.running_units(show) == ["ithildin-data@1.service"]


def test_a_block_with_no_id_reads_as_unread() -> None:
    def show(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if _members(argv):
            return subprocess.CompletedProcess(argv, 0, "ithildin-data@1.service\n", "")
        return subprocess.CompletedProcess(argv, 0, "ActiveState=inactive\n", "")

    with pytest.raises(host.UnitsUnread):
        host.running_units(show)


def test_a_held_page_names_its_outcome_in_the_journal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def fails(argv: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, "", "Failed to connect to bus")

    for now in (100.0, 101.0):
        host.alarm(
            "ithildin-data@1.service",
            runner=fails,
            settings=_host_settings(tmp_path),
            send=lambda address, title, body: 200,
            alarms=tmp_path / "alarms",
            clock=lambda now=now: now,
        )
    captured = capsys.readouterr()
    assert "held the page for ithildin-data@1.service, whose outcome is unread" in (
        captured.out + captured.err
    )


def test_a_limit_whose_state_could_not_be_read_after_a_restart_page_still_pages(
    tmp_path: Path,
) -> None:
    """The last failure of a capped unit may come while systemd does not answer."""
    titles: list[str] = []
    answered = (0, "ActiveState=activating\nNRestarts=1\nStartLimitBurst=4\n")
    # The first run reads its state twice, and the next run reads none.
    answers = iter([answered, answered])

    def show(argv: list[str]) -> subprocess.CompletedProcess[str]:
        code, out = next(answers, (1, ""))
        return subprocess.CompletedProcess(argv, code, out, "")

    for now in (100.0, 700.0):
        host.alarm(
            "ithildin-data@1.service",
            runner=show,
            settings=_host_settings(tmp_path),
            send=lambda address, title, body: titles.append(title) or 200,
            alarms=tmp_path / "alarms",
            clock=lambda now=now: now,
        )
    assert titles == [
        "ithildin shadow: ithildin-data@1.service failed and restarts",
        "ithildin shadow: ithildin-data@1.service failed, and its state could not be read",
    ]


# The provisioning step's pages, from round 1 of PR #379's review.

DOWN = "ActiveState=failed\nResult=exit-code\nNRestarts=0\nExecMainStatus=1\n"


def provisioning_page(
    tmp_path: Path,
    unit: str,
    runs: dict[str, str],
    now: float = 1000.0,
    last: str = "run2",
    state: str = DOWN,
) -> list[str]:
    """Page `unit` failing on its run `last`, with each run's journal in `runs`."""
    bodies: list[str] = []

    def runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[:3] == ["systemctl", "show", unit] and "--property=InvocationID" in argv:
            return subprocess.CompletedProcess(argv, 0, last + "\n", "")
        if argv[:3] == ["systemctl", "show", unit]:
            return subprocess.CompletedProcess(argv, 0, state, "")
        if argv[0] == "journalctl":
            run_id = argv[1].removeprefix("_SYSTEMD_INVOCATION_ID=")
            return subprocess.CompletedProcess(argv, 0, runs.get(run_id, ""), "")
        raise AssertionError(argv)

    host.alarm(
        unit,
        runner=runner,
        settings=_host_settings(tmp_path),
        send=lambda address, title, body: bodies.append(body) or 200,
        alarms=tmp_path / "alarms",
        clock=lambda: now,
    )
    return bodies


def test_a_failed_pin_check_pages_its_own_reason_and_the_remedy_that_starts_the_run(
    tmp_path: Path,
) -> None:
    said = "release pin not trusted: sha256:aa: a rollback blocked it"
    runs = {
        "run1": "ithildin-provision: the run starts on sha256:old\n",
        "run2": f"ithildin-provision: an earlier line\nStarting\nithildin-provision: {said}\n",
    }
    (body,) = provisioning_page(tmp_path, "ithildin-pin.service", runs)
    assert f"It said: {said} " in body
    assert "`systemctl start ithildin-stop.service`, then `systemctl start ithildin-start" in body
    assert "reset-failed ithildin-pin.service" not in body


@pytest.mark.parametrize("unit", ["ithildin-supervisor.service", "ithildin-data@1.service"])
def test_a_unit_that_ended_with_6_sends_a_person_to_its_own_alarm(unit: str) -> None:
    """Its causes ask for different steps, and a stop of the run ends execution's cancels."""
    for status, sent in ((host.NO_PLAN, True), ("1", False)):
        state = {"ActiveState": "failed", "Result": "exit-code", "ExecMainStatus": status}
        _, body = host.alarm_text(unit, "shadow", state)
        assert ("take the step the unit's own `ALARM` or `MONITORING` line in" in body) == sent
        assert (f"reset-failed {unit}" in body) != sent
        assert "ithildin-stop.service" not in body


def test_execution_restarting_on_6_sends_a_person_to_its_alarm_and_the_timers_do_not() -> None:
    state = {"ActiveState": "activating", "SubState": "auto-restart", "ExecMainStatus": "6"}
    _, body = host.alarm_text("ithildin-execution@1.service", "paper", state)
    assert "take the step the unit's own `ALARM`" in body and "reset-failed" not in body
    # These two raise no alarm of their own, so nothing in their journal names a step.
    failed = {"ActiveState": "failed", "Result": "exit-code", "ExecMainStatus": "6"}
    for unit in ("ithildin-after-sweep.service", "ithildin-release-replay.service"):
        _, body = host.alarm_text(unit, "shadow", failed)
        assert "`ALARM`" not in body


def test_a_launch_given_up_pages_the_step_at_the_broker(tmp_path: Path) -> None:
    """The VM it was replacing may be gone, and then nothing serves a cancel."""
    said = "the bucket holds no pin, so the launch hook was abandoned"
    hook = "ithildin-hook.service"
    (body,) = provisioning_page(tmp_path, hook, {"run2": f"ithildin-provision: {said}\n"})
    assert "Where that VM is gone, nothing serves either until a new VM enters service. " in body
    assert "start nothing on this VM" in body and "reset-failed" not in body
    assert body.rstrip().endswith(f"{host.CONSOLE}.")
    (tmp_path / "w").mkdir()
    another = {"run2": "ithildin-provision: chrony is not synchronised\n"}
    (body,) = provisioning_page(tmp_path / "w", hook, another)
    assert "never enters service" not in body and host.CONSOLE not in body


def test_a_long_refusal_of_a_launch_keeps_the_step_at_the_broker(tmp_path: Path) -> None:
    said = f"{'the layer is refused ' * 30}so {host.LAUNCH_GIVEN_UP}"
    runs = {"run2": f"ithildin-provision: {said}\n"}
    (body,) = provisioning_page(tmp_path, "ithildin-hook.service", runs)
    assert said[:250] in body and said not in body
    assert body.rstrip().endswith(f"{host.CONSOLE}.")


def test_a_failed_clock_step_pages_the_remedy_that_runs_it_before_the_hook(
    tmp_path: Path,
) -> None:
    said = "chrony is not synchronised to 169.254.169.123 after 25 reads: its reference is none"
    runs = {"run2": f"ithildin-provision: {said}\n"}
    (body,) = provisioning_page(tmp_path, "ithildin-clock.service", runs)
    assert f"It said: {said}" in body
    # A step at its start limit runs again only once its failed state is cleared.
    assert "`systemctl reset-failed ithildin-clock.service`" in body
    # Starting the step alone would leave the launch hook that requires it unstarted.
    assert "`systemctl restart ithildin-hook.service`" in body
    assert "start it again" not in body


def test_a_run_killed_before_its_own_line_never_quotes_an_earlier_run(tmp_path: Path) -> None:
    runs = {"run1": "ithildin-provision: the run starts on sha256:old\n", "run2": "Killed\n"}
    (body,) = provisioning_page(tmp_path, "ithildin-pin.service", runs)
    assert "sha256:old" not in body
    assert "It said: no line of its own was found for its last run" in body


def test_a_start_the_limit_refused_quotes_no_earlier_run(tmp_path: Path) -> None:
    refused = "ActiveState=failed\nResult=start-limit-hit\nNRestarts=0\n"
    runs = {"run2": "ithildin-provision: the run starts on sha256:old\n"}
    (body,) = provisioning_page(tmp_path, "ithildin-pin.service", runs, state=refused)
    assert "sha256:old" not in body
    assert "It said: systemd refused the start at its limit, so no run wrote a line" in body


def test_only_the_provisioning_steps_own_lines_reach_a_page(tmp_path: Path) -> None:
    (body,) = provisioning_page(tmp_path, "ithildin-hook.service", {"run2": "from elsewhere\n"})
    assert "from elsewhere" not in body
    (tmp_path / "w").mkdir()
    (body,) = provisioning_page(
        tmp_path / "w", "ithildin-data@1.service", {"run2": "ithildin-provision: not its\n"}
    )
    assert "It said" not in body


def test_the_provisioning_units_the_handler_names_are_the_ones_the_table_writes() -> None:
    written = units.host_files(ENVIRONMENTS["shadow"])
    services = {
        name.removeprefix("systemd/")
        for name in written
        if name.startswith("systemd/ithildin-") and "provision" in written[name]
    }
    assert host.PROVISIONING == {s for s in services if s.endswith(".service")}
    paper = units.host_files(ENVIRONMENTS["paper"])
    alone = {
        name.removeprefix("systemd/")
        for name, text in paper.items()
        if name.startswith("systemd/ithildin-")
        and name.endswith(".service")
        and "provision" in text
    }
    assert host.PROVISIONING | host.NIGHT == alone
    timed = {
        line.removeprefix("Unit=")
        for name, text in written.items()
        if name.endswith(".timer") and "provision" not in name
        for line in text.splitlines()
        if line.startswith("Unit=") and line.removeprefix("Unit=") in host.PROVISIONING
    }
    assert host.TIMED == timed
    assert f"within {units.CREDENTIAL_INTERVAL} minutes" in host._OUTCOMES["timer"][1]


def test_the_credential_writer_pages_once_an_hour_while_its_timer_keeps_failing(
    tmp_path: Path,
) -> None:
    unit = "ithildin-credentials.service"
    runs = {"run2": "ithildin-provision: 1 processes have no fresh credential, the first x\n"}
    (first,) = provisioning_page(tmp_path, unit, runs)
    assert first.startswith(f"{unit} failed, and its timer runs it again within 15 minutes.")
    # The timer's next run, 15 minutes on, is the same cause, held.
    assert provisioning_page(tmp_path, unit, runs, now=1000.0 + 900) == []
    assert len(provisioning_page(tmp_path, unit, runs, now=1000.0 + host.REPEAT)) == 1
    # A run that writes every file clears the hold, so the next failure pages at once.
    service = (ROOT / "host" / "shadow" / "systemd" / unit).read_text().splitlines()
    (cleared,) = [line for line in service if line.startswith("ExecStartPost=")]
    assert cleared == f"ExecStartPost=/bin/rm -f {host.ALARMS}/{unit}.json"
    (tmp_path / "alarms" / f"{unit}.json").unlink()
    assert len(provisioning_page(tmp_path, unit, runs, now=1000.0 + host.REPEAT + 900)) == 1


def test_both_docker_calls_fit_inside_every_stop_timeout_that_runs_the_stop_handler() -> None:
    """A stop handler that systemd kills writes no record, so both calls end well before it does."""
    from ithildinruntime.runtime.units import release_files

    longest = 2 * (host.DOCKER_WAIT + host.DOCKER_KILL_AFTER)
    checked = 0
    texts = {str(unit): unit.read_text() for unit in (ROOT / "host").glob("*/systemd/*.service")}
    # The release's units run the release's copy of the handler, which ci and paper install.
    texts |= {name: text for name, text in release_files().items() if name.endswith(".service")}
    for unit, text in sorted(texts.items()):
        if not re.search(r"ithildin_(host|release)\.py stopped", text):
            continue
        (seconds,) = re.findall(r"^TimeoutStopSec=(\d+)s$", text, re.MULTILINE)
        # Ten seconds are left for `systemctl show` and `journalctl`, which the record reads too.
        assert longest + 10 <= int(seconds), unit
        checked += 1
    # Shadow and the release's layer each run it from nine units, so a unit that spells the
    # call another way drops out of the filter and fails here.
    assert checked == 18


# An execution unit's page names the step at the broker where its start served no cancel.

PAPER_CAPS = {"execution_halted_past": 3, "console": "Cancel at the broker's own site"}


def test_the_host_scripts_step_at_the_broker_is_cores() -> None:
    from ithildinruntime.core.broker_step import CONSOLE_STEP

    assert host.CONSOLE == CONSOLE_STEP


@pytest.mark.parametrize(
    ("state", "named"),
    [
        ({"ExecMainStatus": "2", "SubState": "auto-restart", "NRestarts": "0"}, "digest"),
        ({"ExecMainStatus": "6", "SubState": "auto-restart", "NRestarts": "5"}, "plan"),
        ({"ExecMainStatus": "1", "SubState": "auto-restart", "NRestarts": "4"}, "halted"),
        ({"ExecMainStatus": "1", "SubState": "auto-restart-queued", "NRestarts": "5"}, "halted"),
        ({"ExecMainStatus": "1", "SubState": "running", "NRestarts": "5"}, "halted"),
        ({"ExecMainStatus": "1", "SubState": "auto-restart", "NRestarts": "3"}, None),
        ({"ExecMainStatus": "1", "SubState": "running", "NRestarts": "4"}, None),
        ({"ExecMainStatus": "1", "SubState": "auto-restart", "NRestarts": ""}, None),
    ],
    ids=[
        "no-digest",
        "no-plan",
        "past-waiting",
        "past-queued",
        "past-running-again",
        "at-limit-waiting",
        "at-limit-running-again",
        "count-unread",
    ],
)
def test_an_execution_page_names_the_broker_where_its_start_served_no_cancel(
    state: dict[str, str], named: str | None
) -> None:
    step = host.execution_step("ithildin-execution@2.service", state, PAPER_CAPS)
    _, body = host.alarm_text("ithildin-execution@2.service", "paper", state, step=step)
    if named is None:
        assert step == "" and "broker" not in body
        return
    assert body.endswith(step) and step.endswith("Cancel at the broker's own site.")
    assert ("could not confirm its image's digest" in step) is (named == "digest")
    assert ("no plan or strategies it can run" in step) is (named == "plan")
    assert ("past its limit of 3 restarts" in step) is (named == "halted")
    assert host.NO_PLAN == str(entry.EXIT_PLAN)


def test_after_the_sessions_end_a_count_past_the_limit_names_no_broker() -> None:
    """Restarts after the run's stop neither count nor halt, so such a start had not halted."""
    past = {"ExecMainStatus": "1", "SubState": "auto-restart", "NRestarts": "40"}
    assert (
        host.execution_step("ithildin-execution@1.service", past, PAPER_CAPS, after_stop=True) == ""
    )
    no_digest = {"ExecMainStatus": "2", "SubState": "auto-restart", "NRestarts": "40"}
    step = host.execution_step(
        "ithildin-execution@1.service", no_digest, PAPER_CAPS, after_stop=True
    )
    assert "could not confirm its image's digest" in step


def test_the_alarm_handler_judges_no_count_once_the_supervisor_ended(tmp_path: Path) -> None:
    caps = tmp_path / "caps.toml"
    caps.write_text(
        'deployment = "ci"\nfolder = "/srv"\nexecution_halted_past = 3\n'
        '[supervisor]\ncap = 4\nclass = "order path"\norder_path = true\n'
        'units = ["ithildin-supervisor.service"]\n'
    )
    states = {
        "ithildin-execution@1.service": (
            "ActiveState=activating\nSubState=auto-restart\nNRestarts=40\nExecMainStatus=1\n"
        ),
        "ithildin-supervisor.service": "ActiveState=inactive\nExecMainCode=1\nExecMainStatus=0\n",
    }

    def runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, states[argv[2]], "")

    sent: list[str] = []
    host.alarm(
        "ithildin-execution@1.service",
        runner=runner,
        settings=_host_settings(tmp_path),
        send=lambda address, title, body: sent.append(body) or 200,
        alarms=tmp_path / "alarms",
        caps_path=caps,
    )
    assert len(sent) == 1 and "broker" not in sent[0] and "past its limit" not in sent[0]
    # While the session runs, the same count names the broker.
    states["ithildin-supervisor.service"] = "ActiveState=active\nExecMainCode=0\nExecMainStatus=0\n"
    host.alarm(
        "ithildin-execution@1.service",
        runner=runner,
        settings=_host_settings(tmp_path),
        send=lambda address, title, body: sent.append(body) or 200,
        alarms=tmp_path / "alarms2",
        caps_path=caps,
    )
    assert len(sent) == 2 and "past its limit of 3 restarts" in sent[1]


def test_only_an_execution_unit_names_the_broker() -> None:
    state = {"ExecMainStatus": "2", "SubState": "auto-restart", "NRestarts": "9"}
    for unit in ("ithildin-risk@1.service", "ithildin-supervisor.service"):
        assert host.execution_step(unit, state, PAPER_CAPS) == ""


def test_with_caps_unread_a_digest_failure_still_names_the_general_step() -> None:
    no_digest = {"ExecMainStatus": "2", "SubState": "auto-restart", "NRestarts": "0"}
    step = host.execution_step("ithildin-execution@1.service", no_digest, None)
    assert step.endswith(host.CONSOLE + ".")
    # With no written count, a count is not judged.
    past = {"ExecMainStatus": "1", "SubState": "auto-restart", "NRestarts": "9"}
    assert host.execution_step("ithildin-execution@1.service", past, None) == ""


def test_the_alarm_handler_pages_the_step_caps_toml_words(tmp_path: Path) -> None:
    caps = tmp_path / "caps.toml"
    caps.write_text(
        'deployment = "shadow"\nfolder = "/srv"\nexecution_halted_past = 3\n'
        'console = "No step waits at a broker on shadow"\n'
    )
    sent: list[tuple[str, str, str]] = []
    unit = Unit(
        "ithildin-execution@1.service",
        "ActiveState=activating\nSubState=auto-restart\nNRestarts=0\nExecMainStatus=2\n",
    )
    code = host.alarm(
        "ithildin-execution@1.service",
        runner=unit,
        settings=_host_settings(tmp_path),
        send=lambda address, title, body: sent.append((address, title, body)) or 200,
        alarms=tmp_path / "alarms",
        caps_path=caps,
    )
    assert code == 0
    assert sent[0][2].endswith("No step waits at a broker on shadow.")


def test_a_page_at_the_broker_goes_at_once_and_its_repeat_is_held(tmp_path: Path) -> None:
    caps = tmp_path / "caps.toml"
    caps.write_text('deployment = "ci"\nfolder = "/srv"\nexecution_halted_past = 3\n')
    sent: list[str] = []
    now = [0.0]

    def page(count: int) -> None:
        unit = Unit(
            "ithildin-execution@1.service",
            f"ActiveState=activating\nSubState=auto-restart\nNRestarts={count}\nExecMainStatus=1\n",
        )
        host.alarm(
            "ithildin-execution@1.service",
            runner=unit,
            settings=_host_settings(tmp_path),
            send=lambda address, title, body: sent.append(body) or 200,
            alarms=tmp_path / "alarms",
            clock=lambda: now[0],
            caps_path=caps,
        )

    page(1)
    page(2)
    assert len(sent) == 1 and "broker" not in sent[0]
    # The first start past the limit that fails pages at once, naming the broker.
    page(4)
    assert len(sent) == 2 and "past its limit of 3 restarts" in sent[1]
    # Its repeat within the hour is held, and one an hour on pages.
    page(5)
    assert len(sent) == 2
    now[0] = host.REPEAT
    page(6)
    assert len(sent) == 3


# The hook's state as systemd left it on shadow on 2026-12-14, when its start failed because
# the clock step it requires failed: inactive, with its run at boot's result and status.
UNSTARTED = (
    "ActiveState=inactive\nSubState=dead\nResult=success\nNRestarts=0\n"
    "ExecMainCode=1\nExecMainStatus=0\n"
)
HOOK_NEEDS = (
    "ithildin-settings.service ithildin-firewall.service ithildin-clock.service docker.service"
)


def dependency_pages(
    tmp_path: Path,
    unit: str,
    needs: str,
    states: dict[str, str],
    own: str = UNSTARTED,
    times: tuple[float, ...] = (1000.0,),
    fails: tuple[str, ...] = (),
    after_page: dict[str, str] | None = None,
) -> list[tuple[str, str]]:
    """Page `unit` at each of `times`, with the units it requires in `states`.

    A state is `ActiveState` or `ActiveState/SubState`. `fails` names the `systemctl show`
    reads that fail: `requires` or `states`. `after_page` updates `states` once a page went.
    """
    pages: list[tuple[str, str]] = []

    def runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[:3] == ["systemctl", "show", unit] and "--property=Requires" in argv:
            if "requires" in fails:
                # A failed read is never trusted, whatever it printed.
                return subprocess.CompletedProcess(argv, 1, needs + "\n", "no bus")
            # Without --value systemd prints the property's name too.
            text = needs if "--value" in argv else f"Requires={needs}"
            return subprocess.CompletedProcess(argv, 0, text + "\n", "")
        if argv[:3] == ["systemctl", "show", unit] and "--property=InvocationID" in argv:
            return subprocess.CompletedProcess(argv, 0, "boot\n", "")
        if argv[:3] == ["systemctl", "show", unit]:
            return subprocess.CompletedProcess(argv, 0, own, "")
        if argv[:2] == ["systemctl", "show"] and "--property=Id" in argv:
            blocks = []
            for name in argv[5:]:
                active, _, sub = states.get(name, "active").partition("/")
                blocks.append(f"Id={name}\nActiveState={active}\nSubState={sub or 'running'}\n")
            code = 1 if "states" in fails else 0
            return subprocess.CompletedProcess(argv, code, "\n".join(blocks), "")
        if argv[0] == "journalctl":
            line = "ithildin-provision: completed the launch hook on sha256:old, from the pin\n"
            return subprocess.CompletedProcess(argv, 0, line, "")
        raise AssertionError(argv)

    for now in times:
        host.alarm(
            unit,
            runner=runner,
            settings=_host_settings(tmp_path),
            send=lambda address, title, body: (
                pages.append((title, body)) or states.update(after_page or {}) or 200
            ),
            alarms=tmp_path / "alarms",
            clock=lambda now=now: now,
        )
    return pages


def test_a_start_whose_required_unit_failed_pages_that_it_did_not_start(tmp_path: Path) -> None:
    hook = "ithildin-hook.service"
    states = {"ithildin-clock.service": "failed"}
    ((title, body),) = dependency_pages(tmp_path, hook, HOOK_NEEDS, states)
    assert title == f"ithildin shadow: {hook} did not start and stays down"
    assert "systemd does not restart it" in body
    assert "No run of it started, because ithildin-clock.service, which it requires, failed." in (
        body
    )
    # The last run's line and result are from the run at boot, so the page quotes neither.
    assert "completed the launch hook" not in body and "sha256:old" not in body
    assert "Its result is" not in body and "status 0" not in body
    assert "left from its last run" in body
    assert f"`journalctl -u {hook}`" in body
    assert f"then run `systemctl start {hook}`." in body


def test_every_required_unit_not_running_is_named(tmp_path: Path) -> None:
    states = {
        "ithildin-settings.service": "failed",
        "ithildin-firewall.service": "inactive",
        "ithildin-clock.service": "failed",
    }
    ((_, body),) = dependency_pages(tmp_path, "ithildin-hook.service", HOOK_NEEDS, states)
    assert (
        "because ithildin-settings.service, which it requires, failed, "
        "ithildin-firewall.service, which it requires, did not start, "
        "ithildin-clock.service, which it requires, failed." in body
    )
    assert "docker.service" not in body
    assert "fix each unit named here as its own page says" in body


def test_a_required_unit_restarting_after_a_failure_holds_the_start_back(tmp_path: Path) -> None:
    """Docker's own unit restarts 2 seconds after a failed start, while the handler looks."""
    # The clock step in its first start reads activating too, and held nothing back.
    states = {
        "docker.service": "activating/auto-restart",
        "ithildin-clock.service": "activating/start",
    }
    ((title, body),) = dependency_pages(tmp_path, "ithildin-hook.service", HOOK_NEEDS, states)
    assert title == "ithildin shadow: ithildin-hook.service did not start and stays down"
    assert "because docker.service, which it requires, failed and is restarting." in body
    assert "ithildin-clock.service" not in body
    assert "completed the launch hook" not in body


def test_a_required_unit_that_recovers_before_the_second_look_brings_no_second_page(
    tmp_path: Path,
) -> None:
    """Docker can restart while the first page goes out, and starts no run of the unit."""
    pages = dependency_pages(
        tmp_path,
        "ithildin-hook.service",
        HOOK_NEEDS,
        {"docker.service": "activating/auto-restart"},
        after_page={"docker.service": "active"},
    )
    assert [title for title, _ in pages] == [
        "ithildin shadow: ithildin-hook.service did not start and stays down"
    ]


@pytest.mark.parametrize(
    "fails", [(), ("requires",), ("states",)], ids=["all running", "requires", "states"]
)
def test_an_inactive_unit_nothing_shows_was_held_back_keeps_its_own_page(
    tmp_path: Path, fails: tuple[str, ...]
) -> None:
    """A unit stopped after its own failure reads inactive too, with that failure's state."""
    own = "ActiveState=inactive\nSubState=dead\nResult=exit-code\nExecMainStatus=137\n"
    # Where a read fails, what it printed names a failed unit, which is never believed.
    states = {"ithildin-clock.service": "failed"} if fails else {}
    ((title, body),) = dependency_pages(
        tmp_path, "ithildin-hook.service", HOOK_NEEDS, states, own=own, fails=fails
    )
    assert "did not start" not in title
    assert "status 137" in body and "ithildin-watchdog" in body


def test_a_unit_that_runs_again_is_never_unstarted() -> None:
    blocked = ["ithildin-clock.service, which it requires, failed"]
    for active in ("active", "activating", "deactivating", "reloading"):
        state = {"ActiveState": active}
        assert host.outcome_of("ithildin-hook.service", state, blocked) == "restarts"
    assert host.outcome_of("ithildin-hook.service", {"ActiveState": "inactive"}, blocked) == (
        "unstarted"
    )


def test_the_credential_writer_held_back_pages_once_an_hour_and_says_its_timer_runs_it(
    tmp_path: Path,
) -> None:
    pages = dependency_pages(
        tmp_path,
        "ithildin-credentials.service",
        "ithildin-settings.service ithildin-firewall.service",
        {"ithildin-firewall.service": "failed"},
        times=(1000.0, 1900.0, 2800.0, 3700.0, 4600.0),
    )
    titles = [title for title, _ in pages]
    assert titles == ["ithildin shadow: ithildin-credentials.service did not start"] * 2
    assert "its timer runs it again within 15 minutes" in pages[0][1]
    assert "let its timer run it again." in pages[0][1]
    assert "systemd does not restart it" not in pages[0][1]


@pytest.mark.parametrize(
    ("unit", "needs", "states", "named"),
    [
        (
            "ithildin-pin.service",
            "ithildin-settings.service ithildin-firewall.service docker.service",
            {"ithildin-firewall.service": "failed"},
            "ithildin-firewall.service, which it requires, failed",
        ),
        (
            "ithildin-supervisor.service",
            "ithildin-pin.service",
            {"ithildin-pin.service": "inactive"},
            "ithildin-pin.service, which it requires, did not start",
        ),
        (
            "ithildin-forwarder.service",
            "ithildin-pin.service",
            {"ithildin-pin.service": "failed"},
            "ithildin-pin.service, which it requires, failed",
        ),
    ],
    ids=["pin check", "supervisor", "forwarder"],
)
def test_a_held_back_run_unit_pages_the_runs_stop_and_start(
    tmp_path: Path, unit: str, needs: str, states: dict[str, str], named: str
) -> None:
    ((title, body),) = dependency_pages(tmp_path, unit, needs, states)
    assert title == f"ithildin shadow: {unit} did not start and stays down"
    assert named in body
    # Starting one of these alone starts no run.
    assert "`systemctl start ithildin-stop.service`, then `systemctl start ithildin-start" in body
    assert f"systemctl start {unit}`" not in body


def test_each_repeat_of_a_unit_that_did_not_start_pages() -> None:
    # Nothing restarts it, so a repeat comes only after a person starts it.
    assert host.due({"outcome": "unstarted", "at": 1000.0}, "unstarted", 1001.0)
    assert not host.due({"outcome": "timer unstarted", "at": 1000.0}, "timer unstarted", 1001.0)


# -- The restart switch, #651


def test_the_refusal_the_host_reads_is_the_one_the_units_end_with() -> None:
    assert host.REFUSED == str(units.RESTART_REFUSED)
    assert units.SWITCH_POSITIONS == ("on", "off", "absent", "unread")


def _folder_caps(tmp_path: Path) -> Path:
    caps = tmp_path / "caps.toml"
    caps.write_text(f'deployment = "ci"\nfolder = "{tmp_path / "store"}"\n')
    return caps


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ("on\n", "on"),
        ("off", "off"),
        (" off \n", "off"),
        ("On", "unread"),
        ("", "unread"),
        (None, "absent"),
    ],
)
def test_one_machine_reads_the_switch_from_its_folder(tmp_path: Path, stored, expected) -> None:
    caps = _folder_caps(tmp_path)
    if stored is not None:
        (tmp_path / "store" / "restart").mkdir(parents=True)
        (tmp_path / "store" / "restart" / "alpha").write_text(stored)
    assert host.restart_switch("ithildin-alpha@2.service", caps) == expected
    # The switch is the component's, so every instance reads the same one.
    assert host.restart_switch("ithildin-alpha@1.service", caps) == expected


@pytest.mark.parametrize(
    "unit",
    ["ithildin-alpha", "ithildin-alpha@0.service", "ithildin-Alpha@1.service", "alpha@1.service"],
)
def test_a_unit_that_names_no_component_reads_as_unread(tmp_path: Path, unit: str) -> None:
    caps = _folder_caps(tmp_path)
    (tmp_path / "store" / "restart").mkdir(parents=True)
    (tmp_path / "store" / "restart" / "alpha").write_text("on")
    assert host.restart_switch(unit, caps) == "unread"


def test_a_caps_table_that_cannot_be_read_reads_as_unread(tmp_path: Path) -> None:
    assert host.restart_switch("ithildin-risk@1.service", tmp_path / "missing.toml") == "unread"
    (tmp_path / "bad.toml").write_text("folder = [")
    assert host.restart_switch("ithildin-risk@1.service", tmp_path / "bad.toml") == "unread"


_PROVISION = """
import json
from types import SimpleNamespace

ANSWER = {answer!r}
CALLS = []


def metadata():
    if ANSWER == "no credential":
        raise RuntimeError("no credential")
    return SimpleNamespace(region="us-east-1"), "credential"


class Aws:
    def __init__(self, region, credential):
        self.region = region

    def call(self, service, url, *, method="GET", body=b"", **headers):
        CALLS.append((service, url, method, json.loads(body), headers))
        if ANSWER == "raises":
            raise OSError("dropped")
        return ANSWER[0], json.dumps(ANSWER[1]).encode()
"""


def _aws_switch(tmp_path: Path, answer: object, unit: str = "ithildin-supervisor.service") -> str:
    caps = tmp_path / "caps.toml"
    caps.write_text('deployment = "paper"\nbucket = "b"\n')
    machine = tmp_path / "machine.toml"
    machine.write_text('environment = "paper"\n')
    provision = tmp_path / "provision.py"
    provision.write_text(_PROVISION.format(answer=answer))
    return host.restart_switch(unit, caps, machine, provision)


_NAME = "/ithildin/paper/restart/supervisor"


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ((200, {"Parameters": [{"Name": _NAME, "Value": "on"}], "InvalidParameters": []}), "on"),
        ((200, {"Parameters": [{"Name": _NAME, "Value": "off"}]}), "off"),
        ((200, {"Parameters": [{"Name": _NAME, "Value": "of"}]}), "unread"),
        ((200, {"Parameters": [], "InvalidParameters": [_NAME]}), "absent"),
        ((200, {"Parameters": []}), "unread"),
        (
            (200, {"Parameters": [{"Name": "/ithildin/paper/restart/risk", "Value": "on"}]}),
            "unread",
        ),
        ((400, {"__type": "AccessDeniedException"}), "unread"),
        ((500, {}), "unread"),
        ("raises", "unread"),
        ("no credential", "unread"),
    ],
)
def test_aws_reads_the_switch_from_its_parameter_under_the_vms_role(
    tmp_path: Path, answer, expected
) -> None:
    assert _aws_switch(tmp_path, answer) == expected
    if isinstance(answer, tuple):
        calls = sys.modules["ithildin_provision"].CALLS  # type: ignore[attr-defined]
        assert calls == [
            (
                "ssm",
                "https://ssm.us-east-1.amazonaws.com/",
                "POST",
                {"Names": [_NAME]},
                {
                    "Content-Type": "application/x-amz-json-1.1",
                    "X-Amz-Target": "AmazonSSM.GetParameters",
                },
            )
        ]


def test_the_switchs_name_is_the_one_the_bootstrap_declares() -> None:
    assert host.switch_name("shadow", "execution") == "/ithildin/shadow/restart/execution"
    text = (ROOT / "infra" / "modules" / "bootstrap" / "restart.tf").read_text()
    assert '"/ithildin/${local.environment}/restart/${each.key}"' in text


def test_the_command_prints_the_position(tmp_path: Path, monkeypatch, capsys) -> None:
    caps = _folder_caps(tmp_path)
    monkeypatch.setattr(host, "VM_CAPS", caps)
    monkeypatch.setattr(
        host.restart_switch, "__defaults__", (caps, host.MACHINE_VALUES, host.PROVISION)
    )
    assert host.main(["restart-switch", "ithildin-risk@1.service"]) == 0
    assert capsys.readouterr().out == "absent\n"


def test_a_refused_restart_pages_that_turning_the_switch_on_restarts_nothing() -> None:
    state = {
        "ActiveState": "failed",
        "SubState": "failed",
        "Result": "exit-code",
        "NRestarts": "1",
        "ExecMainCode": "1",
        "ExecMainStatus": "8",
        "StartLimitBurst": "4",
    }
    title, body = host.alarm_text("ithildin-risk@1.service", "paper", state)
    assert title == "ithildin paper: ithildin-risk@1.service failed and stays down"
    assert "A status of 8 is its restart switch refusing a restart" in body
    assert "Turning the switch on restarts nothing" in body
    assert "the next morning's start or the owner's restart by hand on the VM" in body
    assert "turn it back on once the evidence is read, as `Turn a container's restarts off`" in body
    # A refusal the unit came back from is no page about the switch.
    _, body = host.alarm_text(
        "ithildin-risk@1.service",
        "paper",
        {**state, "ActiveState": "active", "SubState": "running", "Result": "success"},
    )
    assert "restart switch refusing" not in body
    # Another status says nothing of the switch.
    title, body = host.alarm_text(
        "ithildin-risk@1.service", "paper", {**state, "ExecMainStatus": "6"}
    )
    assert "restart switch" not in body


def test_the_overnight_replay_pages_as_a_timer_run_unit_and_holds_its_repeats() -> None:
    unit = "ithildin-release-replay.service"
    down = {"ActiveState": "failed", "Result": "exit-code", "NRestarts": "0"}
    title, body = host.alarm_text(unit, "paper", down, "release pin not trusted: x")
    assert title == f"ithildin paper: {unit} failed"
    assert "tries again every 15 minutes from 18:00 until its last try at 07:00 New York" in body
    happened = host.outcome_of(unit, down)
    # A night whose every try fails pages about once an hour, not once a try.
    assert host.due(None, happened, 100.0)
    assert not host.due({"outcome": happened, "at": 100.0}, happened, 1000.0)
    assert host.due({"outcome": happened, "at": 100.0}, happened, 100.0 + host.REPEAT)


def test_the_overnight_replay_held_back_by_a_unit_it_requires_holds_its_repeats_too() -> None:
    unit = "ithildin-release-replay.service"
    blocked = ["ithildin-firewall.service, which it requires, failed"]
    state = {"ActiveState": "inactive", "Result": "success", "NRestarts": "0"}
    happened = host.outcome_of(unit, state, blocked)
    title, body = host.alarm_text(unit, "paper", state, blocked=blocked)
    assert title == f"ithildin paper: {unit} did not start"
    assert blocked[0] in body and "let its timer run it again" in body
    assert "until its last try at 07:00 New York" in body
    # Its timer tries every 15 minutes, so a night of one failed unit pages once an hour.
    assert not host.due({"outcome": happened, "at": 100.0}, happened, 1000.0)


def test_the_overnight_replays_page_quotes_its_provisioning_step_where_that_failed(
    tmp_path: Path,
) -> None:
    unit = "ithildin-release-replay.service"
    said = "release pin not trusted: sha256:aa: a rollback blocked it"
    (body,) = provisioning_page(tmp_path, unit, {"run2": f"ithildin-provision: {said}\n"})
    assert f"It said: {said}" in body
    # Where the step passed, the container failed, and the step's line would name no cause.
    (tmp_path / "w").mkdir()
    picked = f"ithildin-provision: {host.REPLAY_PICKED}sha256:aa, from the pin, with a test record"
    lines = f"{picked}\nithildin-release-replay: a page has no record that it went\n"
    (body,) = provisioning_page(tmp_path / "w", unit, {"run2": lines})
    assert "It said" not in body and host.REPLAY_PICKED not in body


def test_the_last_pages_failure_says_what_it_means_and_holds_its_repeats() -> None:
    unit = units.LAST_PAGES_UNIT
    assert host.LAST_PAGES == {unit}
    down = {"ActiveState": "failed", "Result": "exit-code", "NRestarts": "0"}
    happened = host.outcome_of(unit, down)
    title, body = host.alarm_text(unit, "shadow", down)
    assert title == f"ithildin shadow: {unit} failed"
    assert "an alarm line may have paged nobody. It tries again each minute" in body
    assert f"systemctl reset-failed {unit}" in body
    # systemd starts it again each minute, so a cause that lasts pages once an hour.
    waiting = {"ActiveState": "activating", "SubState": "auto-restart", "Result": "exit-code"}
    assert host.outcome_of(unit, waiting | {"NRestarts": "3"}) == happened == "last pages"
    assert host.due(None, happened, 100.0)
    assert not host.due({"outcome": happened, "at": 100.0}, happened, 700.0)
    assert host.due({"outcome": happened, "at": 100.0}, happened, 100.0 + host.REPEAT)


def test_the_evening_step_pages_as_a_timer_run_unit_and_holds_its_repeats() -> None:
    unit = "ithildin-after-sweep.service"
    down = {"ActiveState": "failed", "Result": "exit-code", "NRestarts": "0"}
    happened = host.outcome_of(unit, down)
    assert happened == "evening"
    words = "tries again every 10 minutes from 18:40 until its last try at 21:40 New York"
    assert words in host._OUTCOMES[happened][1]
    assert host.due(None, happened, 100.0)
    # The next try's failure, ten minutes on, is held, so a failing evening pages once an hour.
    assert not host.due({"outcome": happened, "at": 100.0}, happened, 700.0)
    assert host.due({"outcome": happened, "at": 100.0}, happened, 100.0 + host.REPEAT)
