"""The host's own commands in host/ithildin_host.py, which the units run as root, for #320.

Each command takes its `systemctl`, `docker` and `journalctl` calls through a
runner, so these tests hand it one that records each call and answers as a
host would. CI's `units` job runs the same file under the runner's systemd.
The watchdog's kernel events are Linux's, so its test runs only there.
"""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from ithildinruntime.runtime.deployment import SESSION_STOP, SESSION_TIMER

ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("ithildin_host", ROOT / "host" / "ithildin_host.py")
assert _SPEC is not None and _SPEC.loader is not None
host = importlib.util.module_from_spec(_SPEC)
sys.modules["ithildin_host"] = host
_SPEC.loader.exec_module(host)

NEW_YORK = ZoneInfo("America/New_York")
START, STOP = SESSION_TIMER.local, SESSION_STOP.local


class Runner:
    """Records each command, and answers from `answers` by its first two words."""

    def __init__(self, answers: dict[tuple[str, ...], tuple[int, str]] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.answers = answers or {}

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        code, out = self.answers.get(tuple(argv[:2]), (0, ""))
        return subprocess.CompletedProcess(argv, code, out, "")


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
        # A Saturday inside the hours starts nothing.
        (new_york(2026, 12, 5, 13, 0), False),
    ],
    ids=["before", "at start", "inside", "last minute", "at stop", "after", "weekend"],
)
def test_a_boot_starts_the_run_only_inside_a_weekdays_window(at: datetime, inside: bool) -> None:
    runner = Runner()
    assert host.boot(START, STOP, NEW_YORK, runner=runner, now=lambda: at) is inside
    started = [["systemctl", "start", "--no-block", "ithildin-start.service"]]
    assert runner.calls == (started if inside else [])


# 5. The start timer's service


def test_the_morning_start_clears_failures_removes_the_last_release_file_and_starts(
    tmp_path: Path,
) -> None:
    release = tmp_path / "release"
    release.write_text("sha256:yesterday\nrun\nboot\n")
    runner = Runner({("systemctl", "is-active"): (3, "")})
    host.start(runner=runner, release_file=release)
    assert runner.calls == [
        ["systemctl", "reset-failed", "ithildin-*"],
        ["systemctl", "is-active", "--quiet", "ithildin.target"],
        ["systemctl", "start", "--no-block", "ithildin.target"],
    ]
    assert not release.exists()


def test_a_start_while_the_target_runs_keeps_its_release_file(tmp_path: Path) -> None:
    release = tmp_path / "release"
    release.write_text("sha256:today\nrun\nboot\n")
    runner = Runner({("systemctl", "is-active"): (0, "")})
    host.start(runner=runner, release_file=release)
    assert runner.calls[0] == ["systemctl", "reset-failed", "ithildin-*"]
    assert ["systemctl", "start", "--no-block", "ithildin.target"] not in runner.calls
    assert release.exists()


# 1. The stop handler


def test_a_stop_records_why_with_the_restarts_and_the_errors_end(tmp_path: Path) -> None:
    stops, beats = tmp_path / "stops", tmp_path / "beat"
    (stops / "ithildin-data@1").mkdir(parents=True)
    (beats / "ithildin-data@1").mkdir(parents=True)
    (beats / "ithildin-data@1" / "heartbeat").touch()
    tail = "\n".join(f"line {n}" for n in range(60)) + "\n"
    runner = Runner(
        {
            ("journalctl", "_SYSTEMD_INVOCATION_ID=abcdef0123"): (0, tail),
            ("systemctl", "show"): (0, "NRestarts=2\nActiveState=deactivating\n"),
        }
    )
    environ = {
        "INVOCATION_ID": "abcdef0123",
        "SERVICE_RESULT": "exit-code",
        "EXIT_CODE": "exited",
        "EXIT_STATUS": "137",
    }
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
        "error_tail": [f"line {n}" for n in range(20, 60)],
    }
    assert written.stat().st_mode & 0o777 == 0o600
    assert written.stat().st_uid == (stops / "ithildin-data@1").stat().st_uid
    # The watchdog stops watching, and the container a killed client left is removed.
    assert not (beats / "ithildin-data@1" / "heartbeat").exists()
    assert runner.calls[-1] == ["docker", "rm", "--force", "ithildin-data-1"]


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
    assert runner.calls[-1] == ["docker", "rm", "--force", "ithildin-supervisor"]


# 2. The OnFailure handler


@pytest.mark.parametrize(
    ("state", "said"),
    [
        (
            {"ActiveState": "failed", "Result": "start-limit-hit", "NRestarts": "3"},
            "reached its start limit",
        ),
        (
            {
                "ActiveState": "failed",
                "Result": "exit-code",
                "NRestarts": "4",
                "StartLimitBurst": "4",
            },
            "reached its start limit",
        ),
        (
            {
                "ActiveState": "failed",
                "Result": "exit-code",
                "NRestarts": "3",
                "StartLimitBurst": "4",
            },
            "failed",
        ),
        ({"ActiveState": "activating", "SubState": "auto-restart"}, "failed"),
    ],
    ids=["start limit by hand", "start limit on restart", "failed", "restarting"],
)
def test_the_page_says_whether_the_unit_restarts(state: dict[str, str], said: str) -> None:
    title, body = host.alarm_text("ithildin-alpha@1.service", "shadow", state)
    assert title == f"ithildin shadow: ithildin-alpha@1.service {said}"
    restarts = "restarts it no more" if "limit" in said else "does not restart it"
    if state["ActiveState"] != "failed":
        restarts = "and systemd restarts it"
    assert restarts in body
    assert "journalctl -u ithildin-alpha@1.service" in body
    assert "systemctl reset-failed ithildin-alpha@1.service" in body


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

    runner = Runner({("systemctl", "show"): (0, "ActiveState=failed\nResult=start-limit-hit\n")})
    paused: list[float] = []
    code = host.alarm(
        "ithildin-alpha@1.service",
        runner=runner,
        settings=_host_settings(tmp_path),
        send=send,
        pause=paused.append,
    )
    assert code == 0 and paused == [host.PAUSE]
    assert [address for address, _, _ in sent] == ["https://ntfy.example/topic"] * 2
    assert sent[0][1] == "ithildin shadow: ithildin-alpha@1.service reached its start limit"


def test_the_handler_fails_once_every_try_is_refused(tmp_path: Path) -> None:
    def send(address: str, title: str, body: str) -> int:
        raise OSError("refused")

    code = host.alarm(
        "ithildin-alpha@1.service",
        runner=Runner(),
        settings=_host_settings(tmp_path),
        send=send,
        pause=lambda seconds: None,
    )
    assert code == 1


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
