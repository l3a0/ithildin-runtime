"""Each command as #202's units start it: its settings, its exit codes and its end on SIGTERM.

The commands are the `[project.scripts]` entries, each a `main` in
runtime/entry.py. A setting that is missing or malformed ends a command with the
exit code 2 and one line naming it, before anything reaches AWS, so each is run
here as a subprocess. SIGTERM is sent to a worker's core waiting for its plan,
in a subprocess of its own, and the test waits on the process rather than on a
fixed sleep. Three smaller children check how SIGTERM sets the stop event: once
while the main thread holds the event's lock, once in a burst that fills the
handler's pipe, and once not at all, where the process must still exit.
"""

from __future__ import annotations

import dataclasses
import json
import os
import select
import signal
import subprocess
import sys
import textwrap
import time
import types
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path

import pytest

from ithildinruntime.core import Alarm, BeforeClose, Mode
from ithildinruntime.cost import LinearCostModel
from ithildinruntime.execution.runner import Runner
from ithildinruntime.runtime import entry
from ithildinruntime.runtime.alarms import SETTING
from ithildinruntime.runtime.deployment import ENVIRONMENTS, WORKERS
from ithildinruntime.runtime.settings import ENDED, STOPS, SettingError, read_settings
from ithildinruntime.runtime.units import MOST

COMMANDS = {f"ithildin-{w}": f"{w}_main" for w in (*WORKERS, "supervisor", "forwarder")}
BIN = Path(sys.executable).parent


def test_every_command_resolves_to_its_main() -> None:
    found = {e.name: e for e in entry_points(group="console_scripts") if e.name in COMMANDS}
    assert set(found) == set(COMMANDS)
    for name, made in found.items():
        assert made.value == f"ithildinruntime.runtime.entry:{COMMANDS[name]}"
        assert made.load() is getattr(entry, COMMANDS[name])


@pytest.mark.parametrize("command", sorted(COMMANDS))
def test_a_command_with_no_settings_exits_2_naming_them(command: str) -> None:
    env = {k: v for k, v in os.environ.items() if k != "ITHILDIN_SETTINGS"}
    done = subprocess.run(
        [BIN / command], env=env, capture_output=True, text=True, timeout=60, check=False
    )
    assert done.returncode == entry.EXIT_SETTING
    worker = command.removeprefix("ithildin-")
    said, line = done.stderr.splitlines()
    assert said == "ithildin: ITHILDIN_SETTINGS names no settings file"
    component, alarm = Alarm.from_line(line)
    assert component == worker
    assert alarm.reason == (
        "ITHILDIN_SETTINGS names no settings file. Fix it, then start the "
        f"unit again{entry._serves_no_cancel(worker)}"
    )
    assert (alarm.cause, alarm.row) == (f"command.setting:{worker}", SETTING.row)


GOOD = {
    "environment": "shadow",
    "mirror": "/tmp/mirror",
    "lake_bucket": "lake-bucket",
    "lake_prefix": "lake",
    "pin": "PIN",
    "release_file": "/tmp/release",
    "credentials": "/tmp/credentials",
}


def _write(tmp_path: Path, values: dict[str, object], raw: str | None = None) -> dict[str, str]:
    path = tmp_path / "settings.toml"
    if raw is None or raw == "WRONG_TYPE":
        lines = [f"{k} = {v!r}\n".replace("'", '"') for k, v in values.items()]
        if raw == "WRONG_TYPE":
            lines = [
                "environment = 7\n" if line.startswith("environment") else line for line in lines
            ]
        raw = "".join(lines)
    path.write_text(raw)
    return {"ITHILDIN_SETTINGS": str(path)}


@pytest.fixture
def boot(tmp_path: Path) -> Path:
    made = tmp_path / "boot_id"
    made.write_text("0f3c9b8e-1d2a-4c5b-9e6f-7a8b9c0d1e2f\n")
    return made


def test_good_settings_read_the_environment_from_the_release_table(
    tmp_path: Path, boot: Path
) -> None:
    pin = tmp_path / "pin"
    pin.write_text("sha256:abc\n")
    pin.with_name("strategies").write_text("image\n")
    settings = read_settings(_write(tmp_path, GOOD | {"pin": str(pin)}), boot)
    assert settings.environment == replace(ENVIRONMENTS["shadow"], strategies_from="image")
    assert settings.environment.mode is Mode.SHADOW
    assert settings.boot == "0f3c9b8e-1d2a-4c5b-9e6f-7a8b9c0d1e2f"
    assert settings.release() == "sha256:abc"
    assert (settings.credentials, settings.heartbeat) == (Path("/tmp/credentials"), None)
    assert settings.executions is None
    layered = read_settings(
        _write(tmp_path, GOOD | {"pin": str(pin), "layer": "release", "executions": "3"}), boot
    )
    assert layered.executions == 3


RUNNER_VM = "i-0123456789abcdef0"
RUNNER_FACTS = {
    "ITHILDIN_VM": RUNNER_VM,
    "ITHILDIN_CONTAINER": "ithildin-execution-1",
    "INVOCATION_ID": "a" * 32,
    "ITHILDIN_RESTARTS": "3",
}


def _environment(monkeypatch, handed: dict[str, str]) -> None:
    for name in RUNNER_FACTS:
        monkeypatch.delenv(name, raising=False)
    for name, value in handed.items():
        monkeypatch.setenv(name, value)


def test_settings_read_with_no_variables_take_the_runner_from_the_process_environment(
    tmp_path: Path, boot: Path, monkeypatch
) -> None:
    """As `entry.py` calls it, with no variables handed in."""
    _environment(monkeypatch, _write(tmp_path, GOOD) | RUNNER_FACTS)
    runner = read_settings(boot_id=boot).runner
    booted = boot.read_text().strip()
    assert runner == Runner(RUNNER_VM, booted, "ithildin-execution-1", "a" * 32, 3)
    assert runner.whole


@pytest.mark.parametrize(
    ("name", "value", "missing"),
    [
        ("ITHILDIN_RESTARTS", "3x", "restart_count"),
        ("ITHILDIN_RESTARTS", "\u0663", "restart_count"),
        ("ITHILDIN_RESTARTS", "-1", "restart_count"),
        ("ITHILDIN_RESTARTS", "", "restart_count"),
        ("ITHILDIN_VM", "i-xyz", "vm"),
        ("ITHILDIN_VM", "", "vm"),
        ("INVOCATION_ID", "", "invocation"),
    ],
)
def test_a_runner_fact_that_fails_its_pattern_reads_as_missing_and_raises_nothing(
    tmp_path: Path, boot: Path, monkeypatch, name: str, value: str, missing: str
) -> None:
    _environment(monkeypatch, _write(tmp_path, GOOD) | RUNNER_FACTS | {name: value})
    settings = read_settings(boot_id=boot)
    assert settings.runner.missing == (missing,)
    if value == "":
        # An empty value is no fact at all.
        field = {"ITHILDIN_VM": "vm", "INVOCATION_ID": "invocation"}.get(name, "restarts")
        assert getattr(settings, field) is None


@pytest.mark.parametrize(
    ("value", "read"),
    [
        ("1796049060.5", datetime(2026, 11, 30, 14, 31, 0, 500000, tzinfo=UTC)),
        ("1796049060", datetime(2026, 11, 30, 14, 31, tzinfo=UTC)),
        ("1796049060.x", None),
        ("-1796049060", None),
        ("1e9", None),
        ("999999999999", None),
        ("", None),
        (None, None),
    ],
    ids=["fraction", "whole", "not-digits", "negative", "exponent", "past-9999", "empty", "absent"],
)
def test_the_time_a_unit_started_is_read_or_reads_as_none(
    tmp_path: Path, boot: Path, monkeypatch, value: str | None, read: datetime | None
) -> None:
    monkeypatch.delenv("ITHILDIN_STARTED", raising=False)
    _environment(monkeypatch, _write(tmp_path, GOOD) | RUNNER_FACTS)
    if value is not None:
        monkeypatch.setenv("ITHILDIN_STARTED", value)
    assert read_settings(boot_id=boot).unit_started == read


@pytest.mark.parametrize(
    ("values", "raw", "said"),
    [
        ({k: v for k, v in GOOD.items() if k != "mirror"}, None, "has no mirror"),
        ({k: v for k, v in GOOD.items() if k != "credentials"}, None, "has no credentials"),
        (GOOD | {"mirror": ""}, None, "gives mirror no text"),
        (GOOD | {"mirror": "  "}, None, "gives mirror no text"),
        (GOOD, "WRONG_TYPE", "gives environment no text"),
        (GOOD | {"heartbeat": ""}, None, "gives heartbeat no text"),
        (GOOD | {"extra": "x"}, None, "holds keys no reader knows: ['extra']"),
        (
            GOOD | {"environment": "live"},
            None,
            "knows no environment 'live', only ci, paper, shadow",
        ),
        (GOOD, "environment = [", "is not TOML"),
    ],
    ids=[
        "missing",
        "no credentials",
        "empty",
        "blank",
        "wrong type",
        "empty optional",
        "extra",
        "unknown",
        "toml",
    ],
)
def test_a_setting_that_is_missing_or_malformed_is_named(
    tmp_path: Path, boot: Path, values, raw, said: str
) -> None:
    with pytest.raises(SettingError, match=None) as raised:
        read_settings(_write(tmp_path, values, raw), boot)
    assert said in str(raised.value)


def test_a_settings_file_that_cannot_be_read_is_named(tmp_path: Path, boot: Path) -> None:
    with pytest.raises(SettingError, match="cannot be read"):
        read_settings({"ITHILDIN_SETTINGS": str(tmp_path / "none.toml")}, boot)


@pytest.mark.parametrize("text", ["", "a/b\n", "..\n"])
def test_a_boot_id_that_cannot_name_a_key_is_refused(tmp_path: Path, text: str) -> None:
    made = tmp_path / "boot_id"
    made.write_text(text)
    with pytest.raises(SettingError, match="boot id"):
        read_settings(_write(tmp_path, GOOD), made)


def test_a_missing_boot_id_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SettingError, match="cannot be read"):
        read_settings(_write(tmp_path, GOOD), tmp_path / "no-boot")


@pytest.mark.parametrize("pin", [None, "", "two words\n"])
def test_a_release_pin_that_names_no_release_is_refused(
    tmp_path: Path, boot: Path, pin: str | None
) -> None:
    path = tmp_path / "pin"
    if pin is not None:
        path.write_text(pin)
    settings = read_settings(_write(tmp_path, GOOD | {"pin": str(path)}), boot)
    with pytest.raises(SettingError, match="release pin"):
        settings.release()


@pytest.mark.parametrize(
    ("mode", "measured"),
    [(Mode.BACKTEST, False), (Mode.SHADOW, True), (Mode.PAPER, True), (Mode.LIVE, True)],
)
def test_every_mode_but_a_backtest_measures_its_clock(mode: Mode, measured: bool) -> None:
    assert entry.measures(mode) is measured


class Servers:
    def __init__(self, calls: list[str]) -> None:
        self.calls = calls

    def start(self) -> None:
        self.calls.append("start")

    def stop(self) -> None:
        self.calls.append("stop")

    def wait(self, timeout: float) -> bool:
        self.calls.append(f"wait {timeout}")
        return False


@pytest.mark.parametrize("fails", [False, True])
def test_the_time_servers_start_before_the_loop_and_stop_after_it(fails: bool) -> None:
    calls: list[str] = []

    def serve() -> int:
        calls.append("loop")
        if fails:
            raise RuntimeError("the loop failed")
        return 0

    if fails:
        with pytest.raises(RuntimeError):
            entry._with_servers(Servers(calls), serve)  # type: ignore[arg-type]
    else:
        assert entry._with_servers(Servers(calls), serve) == 0  # type: ignore[arg-type]
    # The first decision waits a short while for both servers' first answers, and no longer.
    assert calls == ["start", f"wait {entry.SERVERS_WAIT}", "loop", "stop"]
    # Execution's start passes no wait, and then none happens.
    calls.clear()
    if fails:
        with pytest.raises(RuntimeError):
            entry._with_servers(Servers(calls), serve, wait=False)  # type: ignore[arg-type]
    else:
        assert entry._with_servers(Servers(calls), serve, wait=False) == 0  # type: ignore[arg-type]
    assert calls == ["start", "loop", "stop"]


CHILD = textwrap.dedent(
    """
    import sys, threading, time
    from pathlib import Path
    from ithildinruntime.adapters import FolderStore, PipeQueue, SystemTimer
    from ithildinruntime.core import STRATEGIES, Mode, Retry, Storage, load_strategies
    from ithildinruntime.runtime import entry
    from ithildinruntime.runtime.deployment import stage_table
    from datetime import timedelta

    root = Path(sys.argv[1])

    class Alarms:
        def alarm(self, alarm): print("ALARM", alarm.reason, flush=True)
        def heartbeat(self): pass

    store = FolderStore(root / "store")
    storage = Storage(store, timer=SystemTimer(), pause=time.sleep,
                      retry=Retry(timedelta(seconds=1), 0.05, 0.1), alerts=Alarms(), owner_step="x")
    stop = entry._stop_on_sigterm()
    beats = []

    def beat():
        beats.append(1)
        if len(beats) == 2:
            print("waiting", flush=True)

    worker = entry.Worker(
        mode=Mode.SHADOW, deployment="ci", account="acct1", run="2026-11-30", store=store,
        storage=storage, queue=PipeQueue(root / "pipes", "alpha", wait_seconds=0.2),
        bucket="folder",
        table=stage_table(load_strategies(STRATEGIES, ["chan_bollinger"])),
        timer=SystemTimer(), alerts=Alarms(), beat=beat, stop=stop, plan_every=0.05)
    code = entry.run_alpha(worker)
    print("ended", code, len(beats) > 1, flush=True)
    sys.exit(code)
    """
)


# How long a test waits for a child's first line, and then for it to end. A working
# child does each well within it. A child whose handler deadlocked, or whose thread
# kept it alive, never ends, so this only turns that hang into a failure.
HANG = 30


def _first_line(child: subprocess.Popen[str], hang: str) -> str:
    """The child's first line of stdout, or a failure that names `hang`.

    It reads the pipe a byte at a time, because a buffered `readline` could take
    the child's later lines too, and `communicate` would never see them. A child
    that ends first fails with its exit code and stderr, so a crash reads as a
    crash rather than as a hang.
    """
    assert child.stdout is not None
    fd = child.stdout.fileno()
    deadline = time.monotonic() + HANG
    line = b""
    while not line.endswith(b"\n"):
        left = deadline - time.monotonic()
        ready, _, _ = select.select([fd], [], [], max(0.0, left))
        if not ready or left <= 0:
            pytest.fail(f"the child printed no first line within {HANG} seconds: {hang}")
        byte = os.read(fd, 1)
        if not byte:
            try:
                _, err = child.communicate(timeout=HANG)
            except subprocess.TimeoutExpired:
                err = "it closed its stdout and went on running"
            pytest.fail(
                f"the child ended with code {child.returncode} before a first line: {hang}\n{err}"
            )
        line += byte
    return line.decode().strip()


def _ended(child: subprocess.Popen[str], hang: str) -> tuple[str, str]:
    """The child's stdout and stderr once it ends, or a failure that names `hang`."""
    try:
        return child.communicate(timeout=HANG)
    except subprocess.TimeoutExpired:
        pytest.fail(f"the child did not end within {HANG} seconds: {hang}")


@contextmanager
def _child(tmp_path: Path, source: str, *args: str) -> Iterator[subprocess.Popen[str]]:
    """A Python child running `source`, killed on the way out if it is still alive.

    The kill covers a check that fails before the test waits for the child to
    end, so a failed test never leaves a worker running.
    """
    script = tmp_path / "child.py"
    script.write_text(source)
    child = subprocess.Popen(
        [sys.executable, str(script), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        yield child
    finally:
        if child.poll() is None:
            child.kill()
        # Reaps a killed child and closes both pipes, whichever way it ended.
        child.communicate()


def test_sigterm_ends_a_worker_waiting_for_its_plan_with_code_0(tmp_path: Path) -> None:
    with _child(tmp_path, CHILD, str(tmp_path)) as child:
        assert _first_line(child, "the worker never reached its plan wait") == "waiting"
        child.send_signal(signal.SIGTERM)
        out, err = _ended(child, "the worker did not stop on SIGTERM")
    assert child.returncode == 0, err
    # It beat more than once while it waited, and ran no loop.
    assert out.strip() == "ended 0 True"


# SIGTERM's handler runs while the main thread holds the stop event's own lock, as
# it does for a few bytecodes inside every `stop.wait()`. On a loaded runner a
# signal lands in that window now and then. A worker whose handler set the event
# itself hung there, which is the likely cause of #280's failures.
HELD_LOCK_CHILD = textwrap.dedent(
    """
    import os, signal
    from ithildinruntime.runtime import entry

    stop = entry._stop_on_sigterm()
    # Nothing has signalled the process, so the stop is not set yet.
    assert not stop.is_set()
    print("armed", flush=True)
    with stop._cond:
        # os.kill runs the handler before it returns, inside this block.
        os.kill(os.getpid(), signal.SIGTERM)
    print("stopped", stop.wait(), flush=True)
    """
)


def test_sigterm_sets_the_stop_event_while_the_main_thread_holds_its_lock(
    tmp_path: Path,
) -> None:
    with _child(tmp_path, HELD_LOCK_CHILD) as child:
        assert _first_line(child, "the child never armed the stop") == "armed"
        out, err = _ended(child, "SIGTERM's handler deadlocked on the stop event's lock")
    assert child.returncode == 0, err
    assert out.strip() == "stopped True"


# A process that armed the stop and ends with no SIGTERM, as a worker that halts
# does, still exits with its own code. The thread that waits for SIGTERM must not
# keep it alive.
UNSIGNALLED_CHILD = textwrap.dedent(
    """
    import sys
    from ithildinruntime.runtime import entry

    entry._stop_on_sigterm()
    sys.exit(3)
    """
)


def test_a_process_that_armed_the_stop_exits_with_its_own_code_when_no_sigterm_comes(
    tmp_path: Path,
) -> None:
    with _child(tmp_path, UNSIGNALLED_CHILD) as child:
        _, err = _ended(child, "the thread waiting for SIGTERM kept the process alive")
    assert child.returncode == 3, err


# The handler writes one byte per signal, and the thread reads only the first. A
# burst of signals past what the pipe holds must neither block the handler nor
# raise from it. 200,000 calls overfill a 64 KiB pipe.
BURST_CHILD = textwrap.dedent(
    """
    import signal
    from ithildinruntime.runtime import entry

    stop = entry._stop_on_sigterm()
    handler = signal.getsignal(signal.SIGTERM)
    for _ in range(200_000):
        handler(signal.SIGTERM, None)
    print("stopped", stop.wait(), flush=True)
    """
)


def test_a_burst_of_sigterms_that_fills_the_pipe_neither_blocks_nor_raises(
    tmp_path: Path,
) -> None:
    with _child(tmp_path, BURST_CHILD) as child:
        out, err = _ended(child, "a burst of SIGTERMs blocked the handler")
    assert child.returncode == 0, err
    assert out.strip() == "stopped True"


def _idle_worker(root: Path, mode: Mode) -> entry.Worker:
    """An alpha worker over a folder, whose plan's decisions never get data's result."""
    import threading
    import time
    from datetime import timedelta

    from ithildinruntime.adapters import FolderStore, PipeQueue, SystemTimer
    from ithildinruntime.core import STRATEGIES, Retry, Storage, load_strategies
    from ithildinruntime.runtime.deployment import stage_table

    class Alarms:
        def __init__(self) -> None:
            self.reasons: list[str] = []

        def alarm(self, alarm: Alarm) -> None:
            reason = alarm.reason
            self.reasons.append(reason)

        def heartbeat(self) -> None:
            pass

    store = FolderStore(root / "store")
    alarms = Alarms()
    storage = Storage(
        store,
        timer=SystemTimer(),
        pause=time.sleep,
        retry=Retry(timedelta(seconds=1), 0.05, 0.1),
        alerts=alarms,
        owner_step="x",
    )
    return entry.Worker(
        mode=mode,
        deployment="ci",
        account="acct1",
        run="2026-11-30",
        store=store,
        storage=storage,
        queue=PipeQueue(root / "pipes", "alpha", wait_seconds=0.2),
        bucket="folder",
        table=stage_table(load_strategies(STRATEGIES, ["chan_bollinger"])),
        timer=SystemTimer(),
        alerts=alarms,
        beat=lambda: None,
        stop=threading.Event(),
        plan_every=0.05,
    )


def _store_plan(worker: entry.Worker, mode: Mode) -> None:
    from datetime import date

    from ithildinruntime.core import (
        Plan,
        PlanDecision,
        encode,
        load_sessions,
        plan_key,
        sha256_of,
        to_utc,
    )

    at = to_utc(date(2026, 11, 30), BeforeClose(20), load_sessions())
    plan = Plan(
        2, "ci", "2026-11-30", mode, "sha256:r", (PlanDecision(at, ("chan_bollinger",)),), ()
    )
    data = encode(plan)
    worker.store.create(plan_key("ci", "2026-11-30"), data, sha256_of(data))


def test_a_plan_of_another_mode_halts_the_worker(tmp_path: Path) -> None:
    from ithildinruntime.core import Halt

    worker = _idle_worker(tmp_path, Mode.SHADOW)
    _store_plan(worker, Mode.PAPER)
    with pytest.raises(Halt, match="a plan for paper, and this worker runs shadow"):
        entry.wait_for_plan(worker)
    # Its command alarms and ends with its own code rather than a traceback.
    assert entry.run_alpha(worker) == entry.EXIT_PLAN
    (alarm,) = worker.alerts.reasons  # type: ignore[attr-defined]
    assert "a plan for paper, and this worker runs shadow, so it runs nothing" in alarm
    assert f"Correct the plan or {entry._ITS_SETTINGS}, then start the unit again" in alarm
    # Shadow has no broker's site to look at first.
    assert (
        "than this machine holds, do this instead: run `sudo systemctl start ithildin-stop" in alarm
    )


def test_a_paper_worker_on_other_strategies_asks_for_the_cancels_at_the_broker(
    tmp_path: Path,
) -> None:
    worker = _idle_worker(tmp_path, Mode.PAPER)
    _store_plan(worker, Mode.PAPER)
    held = dataclasses.replace(worker, bundle="b" * 64)
    assert entry.run_alpha(held) == entry.EXIT_PLAN
    (alarm,) = held.alerts.reasons  # type: ignore[attr-defined]
    assert "ithildin-stop.service` on the VM. That ends execution too, so cancel each" in alarm


def test_a_worker_that_holds_other_strategies_than_its_plan_runs_nothing(tmp_path: Path) -> None:
    worker = _idle_worker(tmp_path, Mode.SHADOW)
    _store_plan(worker, Mode.SHADOW)
    held = dataclasses.replace(worker, bundle="b" * 64)
    assert entry.run_alpha(held) == entry.EXIT_PLAN
    (alarm,) = held.alerts.reasons  # type: ignore[attr-defined]
    assert (
        "the plan of 2026-11-30 names the image's strategies, and this process holds bundle "
        "bbbbbbbbbbbb, so it runs nothing"
    ) in alarm
    assert "the strategies the host's pin step gave it from the plan" in alarm
    assert entry.wait_for_plan(worker) is not None


def test_a_stop_asked_while_the_loop_runs_ends_it_with_code_0(tmp_path: Path) -> None:
    import threading

    worker = _idle_worker(tmp_path, Mode.SHADOW)
    _store_plan(worker, Mode.SHADOW)
    ended: list[int] = []
    loops: list[entry.ReceiveLoop] = []

    class Seen(entry.ReceiveLoop):
        def __init__(self, **made) -> None:
            super().__init__(**made)
            loops.append(self)

    entry_loop = entry.ReceiveLoop
    entry.ReceiveLoop = Seen  # type: ignore[misc]
    try:
        thread = threading.Thread(target=lambda: ended.append(entry.run_alpha(worker)), daemon=True)
        thread.start()
        # Wait on the loop's own signal that it has run its first check.
        end = time.monotonic() + 15
        while not loops and time.monotonic() < end:
            time.sleep(0.01)
        assert loops and loops[0].wait_started(15), "the loop never started"
    finally:
        entry.ReceiveLoop = entry_loop  # type: ignore[misc]
    assert thread.is_alive()
    worker.stop.set()
    thread.join(15)
    assert not thread.is_alive() and ended == [0]


def test_a_worker_waits_for_the_release_file_as_well_as_the_plan(tmp_path: Path) -> None:
    import dataclasses
    import threading

    release = tmp_path / "local" / "release"
    worker = dataclasses.replace(
        _idle_worker(tmp_path, Mode.SHADOW), release_file=release, boot="boot-a"
    )
    _store_plan(worker, Mode.SHADOW)
    found: list[object] = []
    thread = threading.Thread(target=lambda: found.append(entry.wait_for_plan(worker)), daemon=True)
    thread.start()
    thread.join(0.5)
    # The plan is stored and the supervisor has not yet finished its hold.
    assert thread.is_alive() and found == []
    release.parent.mkdir(parents=True)
    release.write_text("sha256:other\n2026-11-30\nboot-a\n")
    thread.join(0.5)
    assert thread.is_alive(), "a file naming another release is not this plan's"
    release.write_text("sha256:r\n2026-11-30\nboot-a\n")
    thread.join(5)
    assert not thread.is_alive() and found and found[0].release == "sha256:r"


class StandInClients:
    """`AwsClients` with no network: real botocore clients, and a queue URL by name."""

    def __init__(self) -> None:
        from ithildinruntime.adapters import AwsClients

        self._real = AwsClients("us-east-1")
        self.asked: list[str] = []

    def s3(self):
        return self._real.s3()

    def sqs(self):
        return self._real.sqs()

    def cloudwatch(self):
        return self._real.cloudwatch()

    def queue_url(self, sqs, name: str) -> str:
        self.asked.append(name)
        return f"https://sqs.example/{name}"

    def secret(self, name: str):
        return self._real.secret(name)

    def caller(self) -> str:
        # STS's answer, made up, because the stand-in sends nothing.
        return "arn:aws:sts::000000000000:assumed-role/stand-in/session"

    def parameters(self, tries: int = 1) -> StandInParameters:
        self.store = StandInParameters()
        return self.store


class StandInParameters:
    """Parameter Store with no network: every name it is asked for reads `off`."""

    def __init__(self) -> None:
        self.asked: list[list[str]] = []

    def get_parameters(self, Names: list[str]) -> dict:  # noqa: N803 - boto3's own keyword
        self.asked.append(list(Names))
        return {"Parameters": [{"Name": n, "Value": "off"} for n in Names]}


class FixedTimer:
    def __init__(self, at) -> None:
        self.at = at

    def now(self):
        return self.at

    def monotonic(self) -> float:
        return 0.0

    def after(self, seconds: float) -> object:
        raise NotImplementedError


def _settings_of(tmp_path: Path, boot: Path):
    # A folder of its own, because a test may hold a folder of strategy files named `strategies`.
    pin = tmp_path / "release" / "pin"
    pin.parent.mkdir(exist_ok=True)
    pin.write_text("sha256:pinned\n")
    pin.with_name("strategies").write_text("image\n")
    values = GOOD | {
        "pin": str(pin),
        "heartbeat": str(tmp_path / "beat"),
        "release_file": str(tmp_path / "local" / "release"),
        "mirror": str(tmp_path / "mirror"),
    }
    return read_settings(_write(tmp_path, values), boot)


@pytest.mark.parametrize("component", WORKERS)
def test_each_command_wires_its_environments_adapters(
    tmp_path: Path, boot: Path, component: str
) -> None:
    import threading
    from datetime import UTC, datetime

    from ithildinruntime.adapters import S3Bucket, WallClock

    settings = _settings_of(tmp_path, boot)
    clients = StandInClients()
    # 03:00 UTC on 2026-12-01 is still 2026-11-30 in New York.
    timer = FixedTimer(datetime(2026, 12, 1, 3, 0, tzinfo=UTC))
    stop = threading.Event()
    parts = entry.parts_for(settings, component, stop, clients=clients, timer=timer)
    worker = parts.worker
    assert clients.asked == [f"ithildin-shadow-{component}"]
    assert worker.queue._url == f"https://sqs.example/ithildin-shadow-{component}"
    assert (worker.mode, worker.deployment, worker.account) == (Mode.SHADOW, "shadow", "shadow1")
    assert worker.run == "2026-11-30" and worker.bucket == "ithildin-runtime-shadow"
    assert worker.store._bucket == "ithildin-runtime-shadow"
    assert worker.release_file == tmp_path / "local" / "release" and worker.stop is stop
    assert worker.boot == settings.boot
    assert [s.name for s in worker.table.strategies] == ["drill_rest"]
    worker.beat()
    assert (tmp_path / "beat").exists()
    assert parts.measured is True and parts.mirror == tmp_path / "mirror"
    # Execution alone reads the host's list of ended VMs, which its own folder holds.
    assert parts.ended == (ENDED if component == "execution" else None)
    if component in ("data", "execution", "monitoring"):
        assert isinstance(parts.clock, WallClock) and parts.clock._servers is parts.servers
        assert parts.servers is not None
        # The clock and its servers read one timer's wall time.
        assert parts.servers._now == timer.now and parts.clock._timer is timer
    else:
        assert (parts.clock, parts.servers) == (None, None)
    if component == "monitoring":
        # Monitoring alone reads the VM's own load and the load the release fixes.
        from ithildinruntime.adapters import ProcHost
        from ithildinruntime.runtime.deployment import release_load

        assert isinstance(parts.host, ProcHost)
        assert worker.load.func is release_load  # type: ignore[union-attr]
        assert worker.load.args == (settings.environment,)  # type: ignore[union-attr]
    else:
        assert (parts.host, worker.load) == (None, None)
    if component == "data":
        assert isinstance(parts.lake.lake, S3Bucket) and isinstance(parts.lake.live, S3Bucket)
        assert (parts.lake.lake._bucket, parts.lake.lake._root) == ("lake-bucket", "lake/")
        assert parts.lake.live._root == "lake-live/"
    else:
        assert parts.lake is None


def test_the_sealed_rows_command_wires_the_runtime_s_bucket_and_marketlake_s(
    tmp_path: Path, boot: Path
) -> None:
    """#173: the command stores in the environment's bucket and reads marketlake's."""
    from ithildinruntime.adapters import S3Bucket, S3Store
    from ithildinruntime.runtime import sealed_rows

    store, lake = sealed_rows.wire(_settings_of(tmp_path, boot), StandInClients())
    assert isinstance(store, S3Store) and store._bucket == "ithildin-runtime-shadow"
    assert isinstance(lake.lake, S3Bucket) and isinstance(lake.live, S3Bucket)
    assert (lake.lake._bucket, lake.lake._root) == ("lake-bucket", "lake/")
    assert lake.live._root == "lake-live/"


@pytest.mark.parametrize("component", WORKERS)
def test_paper_hands_execution_alone_a_reader_of_its_broker_key(
    tmp_path: Path, boot: Path, component: str
) -> None:
    """#153: paper's execution reads `/ithildin/paper/broker/key` at each build of its broker."""
    import dataclasses
    import threading
    from datetime import UTC, datetime

    from ithildinruntime.adapters import SecretParameter
    from ithildinruntime.runtime.deployment import ENVIRONMENTS

    settings = _settings_of(tmp_path, boot)
    place = dataclasses.replace(ENVIRONMENTS["paper"], strategies_from="image")
    settings = dataclasses.replace(settings, environment=place)
    timer = FixedTimer(datetime(2026, 12, 1, 15, 0, tzinfo=UTC))
    parts = entry.parts_for(
        settings, component, threading.Event(), clients=StandInClients(), timer=timer
    )
    if component != "execution":
        assert parts.key is None
        return
    reader = parts.key.__self__  # type: ignore[union-attr]
    assert isinstance(reader, SecretParameter) and parts.key.__name__ == "read"  # type: ignore[union-attr]
    assert reader._name == "/ithildin/paper/broker/key"
    assert reader._client.meta.service_model.service_name == "ssm"
    # At most two tries, each waiting `SECRET_TIMEOUT` to connect and as long for each next
    # part of the answer, so a key store that does not answer holds a build for seconds.
    from ithildinruntime.adapters.clients import SECRET_TIMEOUT

    config = reader._client.meta.config
    assert config.retries["total_max_attempts"] == 2
    assert config.connect_timeout == config.read_timeout == SECRET_TIMEOUT == 2


@pytest.mark.parametrize("component", WORKERS)
def test_execution_alone_is_handed_the_login_sts_names_for_its_kill_switch_pulls(
    tmp_path: Path, boot: Path, component: str
) -> None:
    """#659: execution journals each pull of the switch it makes by the ARN STS gives."""
    import threading
    from datetime import UTC, datetime

    clients = StandInClients()
    timer = FixedTimer(datetime(2026, 12, 1, 15, 0, tzinfo=UTC))
    settings = _settings_of(tmp_path, boot)
    parts = entry.parts_for(settings, component, threading.Event(), clients=clients, timer=timer)
    if component != "execution":
        assert parts.caller is None
        return
    assert parts.caller is not None and parts.caller() == clients.caller()


def test_shadow_hands_execution_no_reader_of_a_broker_key(tmp_path: Path, boot: Path) -> None:
    import threading
    from datetime import UTC, datetime

    settings = _settings_of(tmp_path, boot)
    timer = FixedTimer(datetime(2026, 12, 1, 15, 0, tzinfo=UTC))
    parts = entry.parts_for(
        settings, "execution", threading.Event(), clients=StandInClients(), timer=timer
    )
    assert parts.key is None


@pytest.mark.parametrize("mode", [Mode.PAPER, Mode.SHADOW])
def test_each_commands_storage_names_the_owners_step_its_environments_broker_has(
    tmp_path: Path, boot: Path, mode: Mode
) -> None:
    """Shadow's simulated broker has no site, so a storage page's owner's step is `NO_SITE`."""
    import dataclasses
    import threading
    from datetime import UTC, datetime

    from ithildinruntime.core.broker_step import NO_SITE

    settings = _settings_of(tmp_path, boot)
    place = dataclasses.replace(settings.environment, mode=mode)
    settings = dataclasses.replace(settings, environment=place)
    timer = FixedTimer(datetime(2026, 12, 1, 15, 0, tzinfo=UTC))
    parts = entry.parts_for(
        settings, "alpha", threading.Event(), clients=StandInClients(), timer=timer
    )
    said = parts.worker.storage.owner_step
    if mode is Mode.SHADOW:
        assert said == NO_SITE and entry.OWNER_STEP not in said
    else:
        assert said == entry.OWNER_STEP and NO_SITE[1:] not in said


def test_the_supervisors_command_wires_its_environment(tmp_path: Path, boot: Path) -> None:
    import threading
    from datetime import UTC, datetime

    settings = _settings_of(tmp_path, boot)
    timer = FixedTimer(datetime(2026, 11, 30, 14, 0, tzinfo=UTC))
    stop = threading.Event()
    clients = StandInClients()
    made = entry.supervisor_for(settings, stop, clients=clients, timer=timer)
    assert (made._mode, made._deployment, made._account) == (Mode.SHADOW, "shadow", "shadow1")
    assert made._release == "sha256:pinned" and made._boot == settings.boot
    assert made._release_file == tmp_path / "local" / "release"
    assert made._store._bucket == "ithildin-runtime-shadow" and made._timer is timer
    assert made._wait == stop.wait
    assert dict(made._schedules) == dict(ENVIRONMENTS["shadow"].deployment.schedules)
    # Every 20 minutes from 10:00 to 15:40 New York time on a full day.
    assert len(made._schedules["drill_rest"]) == 18
    # Its retiring check charges the same terms the cost stage charges a decision.
    (config,) = [s for s in made._table.strategies if s.name == "drill_rest"]
    assert made._costs("drill_rest") == LinearCostModel(config).stated()
    # It reports to its own deployment's session-ready check.
    assert made._ready._deployment == "shadow"
    # #651: it reads its own environment's restart switches from Parameter Store, in one call.
    read = made._switches()
    assert clients.store.asked == [[f"/ithildin/shadow/restart/{c}" for c in MOST]]
    assert read == dict.fromkeys(MOST, "off")


class _Wire:
    """botocore's HTTP session, answering each call with the next of `answers`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *answers: object) -> None:
        import botocore.httpsession

        self.calls: list[str] = []
        self._answers = list(answers)
        monkeypatch.setattr(botocore.httpsession.URLLib3Session, "send", self._send)

    def _send(self, request) -> object:
        from botocore.awsrequest import AWSResponse

        self.calls.append(request.headers["X-Amz-Target"].decode().split(".")[-1])
        answer = self._answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        status, body = answer  # type: ignore[misc]
        made = AWSResponse(request.url, status, {}, None)
        made._content = body
        return made


def _dropped(kind: str) -> Exception:
    """A connection AWS closed or that never opened, as on 2026-12-23, or that sent nothing."""
    import botocore.exceptions

    return getattr(botocore.exceptions, kind)(endpoint_url="https://ssm.example")


def _real_switches(tmp_path: Path, boot: Path, monkeypatch: pytest.MonkeyPatch):
    """A supervisor's read of the switches through boto3's own client, and the clients it took."""
    import threading
    from datetime import UTC, datetime

    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "stand-in")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "stand-in")

    class Real(StandInClients):
        def parameters(self, tries: int = 1):
            self.made = self._real.parameters(tries=tries)
            return self.made

    clients = Real()
    timer = FixedTimer(datetime(2026, 11, 30, 14, 0, tzinfo=UTC))
    settings = _settings_of(tmp_path, boot)
    made = entry.supervisor_for(settings, threading.Event(), clients=clients, timer=timer)
    return made._switches, clients


@pytest.mark.parametrize(
    "kind", ["ConnectionClosedError", "ConnectTimeoutError", "ReadTimeoutError"]
)
def test_the_supervisors_read_of_the_switches_outlives_one_dropped_connection(
    tmp_path: Path, boot: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """One drop is tried again and pages nobody, and a second in a row fails the read."""
    import json

    from ithildinruntime.adapters.clients import SECRET_TIMEOUT
    from ithildinruntime.runtime.restart_switches import SwitchReadError

    read, clients = _real_switches(tmp_path, boot, monkeypatch)
    # Its heartbeat waits on the read, so each part of a try waits two seconds at most.
    config = clients.made.meta.config
    assert config.connect_timeout == config.read_timeout == SECRET_TIMEOUT == 2
    names = [f"/ithildin/shadow/restart/{c}" for c in MOST]
    body = json.dumps({"Parameters": [{"Name": n, "Value": "on"} for n in names]}).encode()
    wire = _Wire(monkeypatch, _dropped(kind), (200, body))
    assert read() == dict.fromkeys(MOST, "on")
    assert wire.calls == ["GetParameters"] * 2

    wire = _Wire(monkeypatch, _dropped(kind), _dropped(kind))
    with pytest.raises(SwitchReadError, match=f"^{kind}$"):
        read()
    assert wire.calls == ["GetParameters"] * 2


def test_the_supervisors_denied_read_of_the_switches_is_not_tried_again(
    tmp_path: Path, boot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ithildinruntime.runtime.restart_switches import SwitchReadError

    read, _ = _real_switches(tmp_path, boot, monkeypatch)
    wire = _Wire(monkeypatch, (400, b'{"__type": "AccessDeniedException"}'))
    with pytest.raises(SwitchReadError, match="^AccessDeniedException$"):
        read()
    assert wire.calls == ["GetParameters"]


def test_the_restart_command_sends_its_write_of_a_switch_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Parameter Store keeps each write as a version, so a repeat would record one flip twice."""
    from ithildinruntime.adapters import AwsClients
    from ithildinruntime.core import ACCOUNTS
    from ithildinruntime.runtime import ithildin
    from ithildinruntime.runtime.ithildin import restarts
    from ithildinruntime.runtime.ithildin.release_check import Unreachable

    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "stand-in")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "stand-in")
    monkeypatch.setattr(ithildin, "_session", lambda place, policy: AwsClients("us-east-1"))
    ssm = ithildin._parameters(ACCOUNTS["paper1"])
    # The read of the switch answers, and the write's connection drops.
    wire = _Wire(monkeypatch, (200, b"{}"), _dropped("ConnectionClosedError"))
    with pytest.raises(Unreachable, match="ConnectionClosedError"):
        restarts.restart_off(ssm, ACCOUNTS["paper1"], "data", "why", lambda _: None)
    assert wire.calls == ["GetParameter", "PutParameter"]


def test_the_supervisor_on_a_vm_reads_its_launch_file(
    tmp_path: Path, boot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#744: the VM's supervisor reads why its VM was launched, and one machine reads none."""
    import threading
    from datetime import UTC, datetime

    from ithildinruntime.runtime.supervisor.hold import Launch

    launch = tmp_path / "launch"
    launch.write_text("i-0123456789abcdef0\nrefresh\n")
    monkeypatch.setattr(entry, "LAUNCH", launch)
    settings = _settings_of(tmp_path, boot)
    timer = FixedTimer(datetime(2026, 11, 30, 14, 0, tzinfo=UTC))
    made = entry.supervisor_for(settings, threading.Event(), clients=StandInClients(), timer=timer)
    assert made._launch == Launch("i-0123456789abcdef0", "refresh")
    launch.unlink()
    made = entry.supervisor_for(settings, threading.Event(), clients=StandInClients(), timer=timer)
    assert made._launch == Launch(None, "missing")


def _settings_in(tmp_path: Path, boot: Path, name: str):
    """Settings for the release table's environment `name`, on AWS or on one machine."""
    import dataclasses

    place = ENVIRONMENTS[name]
    if place.machine is None:
        place = dataclasses.replace(place, strategies_from="image")
        return dataclasses.replace(_settings_of(tmp_path, boot), environment=place)
    pin = tmp_path / "pin"
    pin.write_text("sha256:pinned\n")
    pin.with_name("strategies").write_text("image\n")
    values = ON_ONE_MACHINE | {
        "environment": name,
        "pin": str(pin),
        "store": str(tmp_path / "store"),
        "pipes": str(tmp_path / "pipes"),
        "lake": str(tmp_path / "lake"),
    }
    return read_settings(_write(tmp_path, values), boot)


@pytest.mark.parametrize("component", (*WORKERS, "supervisor"))
@pytest.mark.parametrize("name", sorted(ENVIRONMENTS))
def test_every_environments_real_table_builds_for_every_worker_and_the_supervisor(
    tmp_path: Path, boot: Path, name: str, component: str
) -> None:
    """#307 item 1: a deployment naming a strategy whose file does not load fails here, in CI.

    An image carries only the strategy files CI loads, so this is where a strategy with no
    file, or one that does not parse, is caught before any VM starts on it.
    """
    import threading
    from datetime import UTC, datetime

    place = ENVIRONMENTS[name]
    settings = _settings_in(tmp_path, boot, name)
    clients = StandInClients() if place.machine is None else None
    timer = FixedTimer(datetime(2026, 12, 9, 15, 0, tzinfo=UTC))
    if component == "supervisor":
        table = entry.supervisor_for(settings, threading.Event(), clients, timer)._table
    else:
        parts = entry.parts_for(settings, component, threading.Event(), clients, timer)
        assert parts.unloaded is None
        table = parts.worker.table
        if place.machine is not None:
            parts.worker.queue.close()
    assert [s.name for s in table.strategies] == list(place.deployment.strategies)
    assert table.stages_of("execution")


ON_ONE_MACHINE = {
    "environment": "ci",
    "mirror": "/m/mirror",
    "pin": "/m/pin",
    "release_file": "/m/release",
    "store": "/m/store",
    "pipes": "/m/pipes",
    "lake": "/m/lake",
}


def test_an_environment_on_one_machine_reads_folders_and_no_credential(
    tmp_path: Path, boot: Path
) -> None:
    settings = read_settings(_write(tmp_path, ON_ONE_MACHINE), boot)
    # No pin step ran, so nothing says what this machine runs and its row stands as it is.
    assert settings.environment == ENVIRONMENTS["ci"]
    assert (settings.store, settings.pipes, settings.lake) == (
        Path("/m/store"),
        Path("/m/pipes"),
        Path("/m/lake"),
    )
    assert (settings.credentials, settings.lake_bucket, settings.lake_prefix) == (None, None, None)


@pytest.mark.parametrize(
    ("values", "said"),
    [
        (ON_ONE_MACHINE | {"credentials": "/m/c"}, "holds keys no reader knows: ['credentials']"),
        ({k: v for k, v in ON_ONE_MACHINE.items() if k != "pipes"}, "has no pipes"),
        (GOOD | {"store": "/m/store"}, "holds keys no reader knows: ['store']"),
        (GOOD | {"environment": "ci"}, "holds keys no reader knows: ['credentials', 'lake_bu"),
    ],
    ids=["a credential", "no pipes", "a folder on AWS", "AWS keys on one machine"],
)
def test_each_environment_takes_its_own_rows_keys_alone(
    tmp_path: Path, boot: Path, values: dict[str, str], said: str
) -> None:
    with pytest.raises(SettingError) as raised:
        read_settings(_write(tmp_path, values), boot)
    assert said in str(raised.value)


@pytest.mark.parametrize("component", WORKERS)
def test_a_command_on_one_machine_builds_a_folder_pipes_and_its_rows_time_servers(
    tmp_path: Path, boot: Path, component: str
) -> None:
    import threading
    from datetime import UTC, datetime

    from ithildinruntime.adapters import FolderBucket, FolderStore, PipeQueue

    pin = tmp_path / "pin"
    pin.write_text("sha256:pinned\n")
    pin.with_name("strategies").write_text("image\n")
    values = ON_ONE_MACHINE | {
        "pin": str(pin),
        "store": str(tmp_path / "store"),
        "pipes": str(tmp_path / "pipes"),
        "lake": str(tmp_path / "lake"),
    }
    settings = read_settings(_write(tmp_path, values), boot)
    timer = FixedTimer(datetime(2026, 12, 1, 15, 0, tzinfo=UTC))
    # No clients are handed, and none are built, since the row has no AWS.
    parts = entry.parts_for(settings, component, threading.Event(), timer=timer)
    worker = parts.worker
    assert isinstance(worker.store, FolderStore) and isinstance(worker.queue, PipeQueue)
    assert worker.store._root == tmp_path / "store"
    assert worker.store._pipes == tmp_path / "pipes"
    assert worker.store._bucket == worker.bucket == "ithildin-runtime-ci"
    assert (tmp_path / "pipes" / f"{component}.pipe").is_fifo()
    assert (worker.mode, worker.deployment, worker.account) == (Mode.SHADOW, "ci", "ci1")
    assert parts.measured is True
    # Execution alone names its runner on its claim, and reads the host's stop records.
    if component == "execution":
        assert (parts.runner, parts.stops) == (settings.runner, STOPS)
        assert parts.runner is not None and parts.runner.boot == settings.boot
        # CI's one machine has no Auto Scaling group, so no list of ended VMs is written.
        assert parts.ended is None
    else:
        assert (parts.runner, parts.stops) == (None, None)
    if component in ("data", "execution", "monitoring"):
        names = [server.name for server in parts.servers._servers]  # type: ignore[union-attr]
        assert names == ["192.0.2.1", "192.0.2.2"]
    if component == "data":
        assert isinstance(parts.lake.lake, FolderBucket)  # type: ignore[union-attr]
        assert parts.lake.lake._root == tmp_path / "lake"  # type: ignore[union-attr]
        assert parts.lake.live._root == tmp_path / "lake-live"  # type: ignore[union-attr]
    worker.queue.close()


def test_a_write_on_one_machine_reaches_each_reader_its_routes_name(
    tmp_path: Path, boot: Path
) -> None:
    """The folder announces a write down the pipe of each reader the stage table names."""
    import hashlib
    import threading
    from datetime import UTC, datetime

    pin = tmp_path / "pin"
    pin.write_text("sha256:pinned\n")
    pin.with_name("strategies").write_text("image\n")
    values = ON_ONE_MACHINE | {
        "pin": str(pin),
        "store": str(tmp_path / "store"),
        "pipes": str(tmp_path / "pipes"),
        "lake": str(tmp_path / "lake"),
    }
    settings = read_settings(_write(tmp_path, values), boot)
    timer = FixedTimer(datetime(2026, 12, 1, 15, 0, tzinfo=UTC))
    data = entry.parts_for(settings, "data", threading.Event(), timer=timer).worker
    alpha = entry.parts_for(settings, "alpha", threading.Event(), timer=timer).worker
    try:
        # Every worker hears the run's stop, which the supervisor's write announces.
        key = "runs/ci/2026-12-01/stop.json"
        body = b"{}"
        alpha.store.create(key, body, hashlib.sha256(body).hexdigest())
        heard = data.queue.receive(1)
        assert [event.key for event in heard] == [key]
        assert [event.key for event in alpha.queue.receive(1)] == [key]
    finally:
        data.queue.close()
        alpha.queue.close()


def test_monitoring_on_one_machine_reads_its_folders_beside_its_own_keys(
    tmp_path: Path, boot: Path
) -> None:
    from ithildinruntime.runtime.settings import read_monitoring_settings

    topic = tmp_path / "push_topic"
    topic.write_text("https://ntfy.example/topic\n")
    state, forwarder = tmp_path / "state", tmp_path / "forwarder"
    state.mkdir()
    forwarder.mkdir()
    values = ON_ONE_MACHINE | {
        "push_topic": str(topic),
        "dead_man": str(topic),
        "state": str(state),
        "forwarder_state": str(forwarder),
    }
    read = read_monitoring_settings(_write(tmp_path, values), boot)
    assert read.worker.environment == ENVIRONMENTS["ci"]
    assert (read.worker.store, read.worker.pipes, read.worker.lake) == (
        Path("/m/store"),
        Path("/m/pipes"),
        Path("/m/lake"),
    )
    assert read.worker.credentials is None


def test_the_supervisor_on_one_machine_writes_to_the_folder_and_reports_no_ready(
    tmp_path: Path, boot: Path
) -> None:
    import threading
    from datetime import UTC, datetime

    from ithildinruntime.adapters import FolderStore

    pin = tmp_path / "pin"
    pin.write_text("sha256:pinned\n")
    pin.with_name("strategies").write_text("image\n")
    values = ON_ONE_MACHINE | {
        "pin": str(pin),
        "store": str(tmp_path / "store"),
        "pipes": str(tmp_path / "pipes"),
    }
    settings = read_settings(_write(tmp_path, values), boot)
    timer = FixedTimer(datetime(2026, 12, 1, 15, 0, tzinfo=UTC))
    made = entry.supervisor_for(settings, threading.Event(), timer=timer)
    assert isinstance(made._store, FolderStore) and made._store._root == tmp_path / "store"
    # One machine has no Auto Scaling group, so nothing hands its supervisor a launch.
    assert made._launch is None
    assert made._ready is entry._no_ready and made._ready() is None
    assert made._release == "sha256:pinned"
    # #651: one machine reads its restart switches from the store's own folder.
    (tmp_path / "store" / "restart").mkdir(parents=True)
    (tmp_path / "store" / "restart" / "execution").write_text("off\n")
    read = made._switches()
    assert read["execution"] == "off" and read["data"] == "absent"


def test_every_setting_reaches_its_field(tmp_path: Path, boot: Path) -> None:
    values = GOOD | {
        "mirror": "/m/mirror",
        "lake_bucket": "the-lake",
        "lake_prefix": "lake-prefix",
        "pin": "/m/pin",
        "release_file": "/m/release",
        "credentials": "/m/credentials",
        "heartbeat": "/m/beat",
    }
    settings = read_settings(_write(tmp_path, values), boot)
    assert (settings.mirror, settings.pin, settings.release_file) == (
        Path("/m/mirror"),
        Path("/m/pin"),
        Path("/m/release"),
    )
    assert (settings.lake_bucket, settings.lake_prefix) == ("the-lake", "lake-prefix")
    assert (settings.credentials, settings.heartbeat) == (Path("/m/credentials"), Path("/m/beat"))


@pytest.mark.parametrize(
    ("at", "day"),
    [
        ("2026-12-01T00:59:59+00:00", "2026-11-30"),
        ("2026-12-01T04:59:59+00:00", "2026-11-30"),
        ("2026-12-01T01:00:00+00:00", "2026-11-30"),
        ("2026-12-01T05:00:00+00:00", "2026-12-01"),
        ("2026-07-01T03:59:59+00:00", "2026-06-30"),
        ("2026-07-01T04:00:00+00:00", "2026-07-01"),
    ],
)
def test_the_runs_day_is_new_yorks_date(at: str, day: str) -> None:
    from datetime import date, datetime

    # 20:00 in New York is 01:00 UTC in winter and 00:00 UTC in summer, both still that day.
    assert entry.trading_day(datetime.fromisoformat(at)) == date.fromisoformat(day)


def test_a_plan_the_codec_cannot_read_halts_the_worker(tmp_path: Path) -> None:
    from ithildinruntime.core import Halt, plan_key, sha256_of

    worker = _idle_worker(tmp_path, Mode.SHADOW)
    worker.store.create(plan_key("ci", "2026-11-30"), b"{not a plan", sha256_of(b"{not a plan"))
    with pytest.raises(Halt, match="holds no plan the codec reads"):
        entry.wait_for_plan(worker)


def test_a_plan_read_the_store_does_not_answer_is_tried_again(tmp_path: Path) -> None:
    from ithildinruntime.core import StoreUnavailable, plan_key

    worker = _idle_worker(tmp_path, Mode.SHADOW)
    _store_plan(worker, Mode.SHADOW)
    key = plan_key("ci", "2026-11-30")
    store, end = worker.store, time.monotonic() + 1.5
    real = store.get

    def get(asked: str) -> bytes:
        # Refused past Storage's one-second retries, as S3 that stops answering for a while.
        if asked == key and time.monotonic() < end:
            raise StoreUnavailable(asked, "503: no answer")
        return real(asked)

    store.get = get  # type: ignore[method-assign]
    plan = entry.wait_for_plan(worker)
    assert plan is not None and plan.run == "2026-11-30"


def test_a_worker_started_after_its_runs_stop_ends_at_once(tmp_path: Path) -> None:
    import threading

    from ithildinruntime.core import run_stop_key, sha256_of

    worker = _idle_worker(tmp_path, Mode.SHADOW)
    _store_plan(worker, Mode.SHADOW)
    worker.store.create(run_stop_key("ci", "2026-11-30"), b"{}", sha256_of(b"{}"))
    ended: list[int] = []
    thread = threading.Thread(target=lambda: ended.append(entry.run_alpha(worker)), daemon=True)
    thread.start()
    thread.join(15)
    assert not thread.is_alive() and ended == [0]


@pytest.mark.parametrize("component", WORKERS)
def test_each_command_hands_its_core_the_parts_it_built(
    tmp_path: Path, boot: Path, component: str, monkeypatch
) -> None:
    import threading
    from datetime import UTC, datetime

    settings = _settings_of(tmp_path, boot)
    handed: dict[str, object] = {}

    def core(worker, **parts):
        handed.update(parts, worker=worker)
        return 17

    monkeypatch.setattr(entry, f"run_{component}", core)
    timer = FixedTimer(datetime(2026, 12, 1, 3, 0, tzinfo=UTC))
    code = entry.serve(settings, component, threading.Event(), StandInClients(), timer)
    assert code == 17 and handed["worker"].run == "2026-11-30"
    if component == "data":
        assert handed["measured"] is True and handed["mirror"] == tmp_path / "mirror"
        assert handed["servers"] is not None and handed["clock"]._servers is handed["servers"]
        assert handed["lake"].lake._root == "lake/"
        # A real run reads the tracked record of splits and quote-kind table, never a test's.
        assert "splits" not in handed and "quote_kinds" not in handed
    elif component == "execution":
        assert handed["measured"] is True
        assert handed["servers"] is not None and handed["clock"]._servers is handed["servers"]
    elif component == "monitoring":
        assert handed["servers"] is not None and handed["clock"]._servers is handed["servers"]
        assert handed["refused_at"]() is None
        assert handed["own"] is None
        assert handed["host"] is not None and handed["worker"].load is not None
        entry.serve(settings, component, threading.Event(), StandInClients(), timer, own=tmp_path)
        assert handed["own"] == tmp_path
    else:
        assert set(handed) == {"worker"}


def test_the_supervisors_command_runs_todays_run_and_ends_with_its_code(
    tmp_path: Path, boot: Path, monkeypatch
) -> None:
    import threading
    from datetime import UTC, date, datetime

    from ithildinruntime.runtime.supervisor import Outcome, Supervisor

    asked: list[date] = []
    timers: list[object] = []

    def run(self, today):
        asked.append(today)
        timers.append(self._timer)
        return Outcome(4, "x")

    monkeypatch.setattr(Supervisor, "run", run)
    settings = _settings_of(tmp_path, boot)
    # 01:30 UTC on 2026-12-01 is 20:30 on 2026-11-30 in New York.
    timer = FixedTimer(datetime(2026, 12, 1, 1, 30, tzinfo=UTC))
    outcome = entry.supervise(settings, threading.Event(), StandInClients(), timer)
    assert asked == [date(2026, 11, 30)] and outcome.code == 4
    # The supervisor runs on the timer that named its day.
    assert timers == [timer]


def test_a_release_file_that_is_not_utf_8_releases_nothing(tmp_path: Path) -> None:
    import dataclasses

    release = tmp_path / "local" / "release"
    release.parent.mkdir(parents=True)
    release.write_bytes(b"\xff\n")
    assert not entry._released(release, "sha256:r", "2026-11-30", None)
    worker = dataclasses.replace(_idle_worker(tmp_path, Mode.SHADOW), release_file=release)
    assert entry._released(worker.release_file, "sha256:r", "2026-11-30", None) is False


@pytest.mark.parametrize(
    ("lines", "released"),
    [
        ("sha256:r\n2026-11-30\nboot-a\n", True),
        ("sha256:r\n2026-11-30\nboot-b\n", False),
        ("sha256:r\n2026-11-29\nboot-a\n", False),
        ("sha256:other\n2026-11-30\nboot-a\n", False),
        ("sha256:r\n", False),
        ("sha256:r\n2026-11-30\nboot-a\nmore\n", False),
        ("sha256:r\n2026-11-30\nboot-a\nx", False),
        ("\n\nboot-a\n", False),
    ],
    ids=[
        "this run and boot",
        "another boot",
        "another run",
        "another release",
        "one line",
        "four",
        "no last newline",
        "empty lines",
    ],
)
def test_a_worker_with_a_boot_waits_for_its_run_and_boot(
    tmp_path: Path, lines: str, released: bool
) -> None:
    import dataclasses
    import threading

    release = tmp_path / "local" / "release"
    release.parent.mkdir(parents=True)
    release.write_text(lines)
    worker = dataclasses.replace(
        _idle_worker(tmp_path, Mode.SHADOW), release_file=release, boot="boot-a"
    )
    _store_plan(worker, Mode.SHADOW)
    found: list[object] = []
    thread = threading.Thread(target=lambda: found.append(entry.wait_for_plan(worker)), daemon=True)
    thread.start()
    thread.join(1.0)
    assert (not thread.is_alive()) is released
    worker.stop.set()
    thread.join(5)


def test_a_worker_handed_a_release_file_and_no_boot_is_released_by_nothing(tmp_path: Path) -> None:
    release = tmp_path / "release"
    release.write_text("sha256:r\n2026-11-30\nboot-a\n")
    assert entry._released(release, "sha256:r", "2026-11-30", None) is False
    assert entry._released(None, "sha256:r", "2026-11-30", None) is True


# The forwarder has no core that returns a code. It runs until its journal ends.
@pytest.mark.parametrize("command", sorted(set(COMMANDS) - {"ithildin-forwarder"}))
def test_each_command_ends_with_the_code_its_core_returns(command: str, monkeypatch) -> None:
    from ithildinruntime.runtime.supervisor import Outcome

    monkeypatch.setattr(entry, "_settings", lambda component="ithildin": "settings")
    monkeypatch.setattr(entry, "_stop_on_sigterm", lambda: "stop")
    monkeypatch.setattr(
        entry, "serve", lambda settings, component, stop, **more: 40 + len(component)
    )
    # Monitoring reads its own settings, which hold a worker's.
    monkeypatch.setattr(
        entry,
        "read_monitoring_settings",
        lambda: types.SimpleNamespace(
            worker="settings", forwarder_state=Path("forwarder"), state=Path("own")
        ),
    )
    monkeypatch.setattr(entry, "monitoring_alerts", lambda settings, timer: "alerts")
    monkeypatch.setattr(entry, "supervise", lambda settings, stop: Outcome(4, "stalled"))
    with pytest.raises(SystemExit) as ended:
        getattr(entry, COMMANDS[command])()
    worker = command.removeprefix("ithildin-")
    assert ended.value.code == (4 if worker == "supervisor" else 40 + len(worker))


@pytest.mark.parametrize("which", ["settings", "pin", "boot"])
def test_a_machine_file_that_is_not_utf_8_is_named(tmp_path: Path, boot: Path, which: str) -> None:
    pin = tmp_path / "pin"
    pin.write_text("sha256:r\n")
    pin.with_name("strategies").write_text("image\n")
    values = _write(tmp_path, GOOD | {"pin": str(pin)})
    if which == "settings":
        Path(values["ITHILDIN_SETTINGS"]).write_bytes(b"\xff\xfe")
    elif which == "boot":
        boot.write_bytes(b"\xff\xfe")
    else:
        pin.write_bytes(b"\xff\xfe")
    with pytest.raises(SettingError, match="cannot be read"):
        read_settings(values, boot).release()


def test_a_credential_file_that_cannot_be_read_exits_2_with_an_alarm(
    tmp_path: Path, boot: Path, capsys
) -> None:
    settings = read_settings(_write(tmp_path, GOOD | {"credentials": str(tmp_path / "none")}), boot)
    with pytest.raises(SystemExit) as ended:
        entry._clients(settings, "alpha")
    assert ended.value.code == entry.EXIT_SETTING
    err = capsys.readouterr().err.splitlines()
    assert err[0].startswith("ithildin: the credential file") and err[1].startswith("ALARM alpha {")


def test_a_pin_the_supervisor_cannot_use_exits_2_with_an_alarm(monkeypatch, capsys) -> None:
    def refused(settings, stop):
        raise SettingError("the release pin file /x cannot be read")

    monkeypatch.setattr(entry, "_settings", lambda component="ithildin": "settings")
    monkeypatch.setattr(entry, "_stop_on_sigterm", lambda: "stop")
    monkeypatch.setattr(entry, "supervise", refused)
    with pytest.raises(SystemExit) as ended:
        entry.supervisor_main()
    assert ended.value.code == entry.EXIT_SETTING
    line = capsys.readouterr().err.splitlines()[-1]
    assert Alarm.from_line(line)[1].reason.startswith("the release pin file /x cannot be read")


def test_execution_that_cannot_run_its_plan_says_no_cancel_is_served(tmp_path: Path) -> None:
    from ithildinruntime.core import Halt

    worker = _idle_worker(tmp_path, Mode.SHADOW)
    _store_plan(worker, Mode.PAPER)
    with pytest.raises(Halt):
        entry.wait_for_plan(worker)
    code = entry._serve(worker, "execution", lambda plan: {})
    assert code == entry.EXIT_PLAN
    (alarm,) = worker.alerts.reasons  # type: ignore[attr-defined]
    assert "Execution serves no cancel and no kill switch on this machine" in alarm
    assert "restarts on its own. Meanwhile, " in alarm
    # The worker runs shadow, whose simulated broker has no site, so the step says so.
    assert entry.OWNER_STEP not in alarm and entry.owner_step(Mode.SHADOW) in alarm


def test_execution_built_over_two_storages_is_refused_before_its_loop_runs(
    tmp_path: Path, monkeypatch
) -> None:
    from types import SimpleNamespace

    worker = _idle_worker(tmp_path, Mode.SHADOW)
    same = SimpleNamespace(storage=worker.storage)
    entry.one_storage(same, SimpleNamespace(storage=worker.storage))  # type: ignore[arg-type]
    other = SimpleNamespace(storage=object())
    with pytest.raises(RuntimeError, match="two Storages"):
        entry.one_storage(other, SimpleNamespace(storage=worker.storage))  # type: ignore[arg-type]
    # The entry point checks it before the loop runs.
    ran: list[str] = []
    monkeypatch.setattr(entry, "one_storage", lambda execution, loop: ran.append("checked"))
    monkeypatch.setattr(entry.ExecutionWorker, "run", lambda self, loop: ran.append("ran") or None)
    _store_plan(worker, Mode.SHADOW)
    entry.run_execution(worker, clock=object(), measured=True, servers=None)  # type: ignore[arg-type]
    assert ran == ["checked", "ran"]


@pytest.mark.parametrize("measured", [True, False])
def test_serve_hands_execution_whether_it_measures_its_clock(measured: bool, monkeypatch) -> None:
    """A backtest's parts say false, and every other mode's true, as `measures` decides.

    The parts' reader of the broker key reaches execution too (#153), since
    paper builds no broker without it.
    """
    import dataclasses
    import threading

    handed: dict[str, object] = {}
    parts = entry.Parts(types.SimpleNamespace(), object(), None, None, Path("m"), measured)  # type: ignore[arg-type]
    parts = dataclasses.replace(parts, key=lambda: "the key")
    monkeypatch.setattr(entry, "parts_for", lambda *a, **k: parts)
    monkeypatch.setattr(entry, "run_execution", lambda worker, **given: handed.update(given) or 0)
    place = dataclasses.replace(ENVIRONMENTS["shadow"], strategies_from="image")
    settings = types.SimpleNamespace(unit_started=None, environment=place)
    assert entry.serve(settings, "execution", threading.Event()) == 0  # type: ignore[arg-type]
    assert handed["measured"] is measured
    assert handed["key"] is parts.key


def test_serve_hands_execution_its_runner_and_the_stop_records(monkeypatch) -> None:
    import dataclasses
    import threading

    handed: dict[str, object] = {}
    runner = Runner(RUNNER_VM, "b" * 32, "ithildin-execution-1", "a" * 32, 0)
    parts = entry.Parts(types.SimpleNamespace(), object(), None, None, Path("m"), True)  # type: ignore[arg-type]
    parts = dataclasses.replace(parts, runner=runner, stops=STOPS, ended=ENDED)
    monkeypatch.setattr(entry, "parts_for", lambda *a, **k: parts)
    monkeypatch.setattr(entry, "run_execution", lambda worker, **given: handed.update(given) or 0)
    from datetime import UTC, datetime

    began = datetime(2026, 11, 30, 14, 31, tzinfo=UTC)
    place = dataclasses.replace(ENVIRONMENTS["shadow"], strategies_from="image")
    settings = types.SimpleNamespace(unit_started=began, environment=place)
    assert entry.serve(settings, "execution", threading.Event()) == 0  # type: ignore[arg-type]
    assert (handed["runner"], handed["stops"], handed["ended"]) == (runner, STOPS, ENDED)
    # The time the unit started this start, which the start's record is timed from.
    assert handed["started"] == began


def test_run_execution_hands_each_worker_its_runner_and_the_stop_records(monkeypatch) -> None:
    built: dict[str, object] = {}

    class Made:
        handlers: dict[str, object] = {}

        def __init__(self, **given: object) -> None:
            built.update(given)

    def serve(
        worker, component, handlers, run=None, kept=None, check=None, beside=None, divert=None
    ) -> int:
        plan = types.SimpleNamespace(run="2026-11-30", release="r", decisions=(), mode="backtest")
        check(plan)
        handlers(plan)
        return 0

    monkeypatch.setattr(entry, "ExecutionWorker", Made)
    monkeypatch.setattr(entry, "_serve", serve)
    monkeypatch.setattr(entry, "_with_servers", lambda servers, call, wait=True: call())
    worker = types.SimpleNamespace(
        mode="backtest",
        store=None,
        storage=None,
        account="a",
        alerts=None,
        pause=None,
        deployment="d",
        table=None,
        stress_moves=None,
        executions=3,
    )
    runner = Runner(RUNNER_VM, "b" * 32, "ithildin-execution-1", "a" * 32, 0)
    entry.run_execution(  # type: ignore[arg-type]
        worker,
        clock=object(),
        measured=False,
        servers=None,
        runner=runner,
        stops=STOPS,
        ended=ENDED,
    )
    assert (built["runner"], built["stops"], built["ended"]) == (runner, STOPS, ENDED)
    # The VM's execution count, from the settings, reaches the broker's share (#726).
    assert built["executions"] == 3


def test_every_execution_and_switch_worker_takes_the_vms_execution_count() -> None:
    import ast

    tree = ast.parse(Path(entry.__file__).read_text())
    made = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in ("ExecutionWorker", "SwitchWorker")
    ]
    assert len(made) >= 3
    for call in made:
        given = {k.arg: ast.unparse(k.value) for k in call.keywords}
        assert given.get("executions") == "worker.executions", ast.unparse(call)
    worker = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "Worker"
    ]
    assert worker
    for call in worker:
        given = {k.arg: ast.unparse(k.value) for k in call.keywords}
        assert given.get("executions") == "settings.executions", ast.unparse(call)


@pytest.mark.parametrize("measured", [True, False])
def test_the_send_stages_wait_asks_the_servers_only_where_the_clock_is_measured(
    measured: bool, monkeypatch
) -> None:
    built: dict[str, object] = {}
    asked: list[float] = []

    class Made:
        handlers: dict[str, object] = {}

        def __init__(self, **given: object) -> None:
            built.update(given)

    def serve(
        worker, component, handlers, run=None, kept=None, check=None, beside=None, divert=None
    ) -> int:
        plan = types.SimpleNamespace(run="2026-11-30", release="r", decisions=(), mode="backtest")
        check(plan)
        handlers(plan)
        return 0

    servers = types.SimpleNamespace(wait=asked.append)
    monkeypatch.setattr(entry, "ExecutionWorker", Made)
    monkeypatch.setattr(entry, "_serve", serve)
    monkeypatch.setattr(entry, "_with_servers", lambda servers, call, wait=True: call())
    worker = types.SimpleNamespace(
        mode="backtest",
        store=None,
        storage=None,
        account="a",
        alerts=None,
        pause=None,
        deployment="d",
        table=None,
        stress_moves=None,
        executions=None,
    )
    key = lambda: "the key"  # noqa: E731
    entry.run_execution(worker, clock=object(), measured=measured, servers=servers, key=key)  # type: ignore[arg-type]
    assert built["measured"] is measured
    # The reader of the broker key reaches the worker that builds paper's broker (#153).
    assert built["key"] is key
    built["wait"]()  # type: ignore[operator]
    assert asked == ([entry.SERVERS_WAIT] if measured else [])


def test_a_release_file_with_an_empty_line_reads_as_none(tmp_path: Path) -> None:
    from ithildinruntime.runtime.supervisor import read_release_file

    release = tmp_path / "release"
    release.write_text("sha256:r\n2026-11-30\nboot-a\n")
    assert read_release_file(release) is not None
    for lines in ("\n2026-11-30\nboot-a\n", "sha256:r\n\nboot-a\n", "sha256:r\n2026-11-30\n\n"):
        release.write_text(lines)
        assert read_release_file(release) is None, lines


@pytest.mark.parametrize("command", ["alpha", "supervisor"])
def test_a_command_whose_credential_file_cannot_be_read_names_itself(
    tmp_path: Path, boot: Path, capsys, command: str
) -> None:
    import threading

    pin = tmp_path / "pin"
    pin.write_text("sha256:r\n")
    pin.with_name("strategies").write_text("image\n")
    values = GOOD | {"credentials": str(tmp_path / "none"), "pin": str(pin)}
    settings = read_settings(_write(tmp_path, values), boot)
    with pytest.raises(SystemExit) as ended:
        if command == "supervisor":
            entry.supervisor_for(settings, threading.Event())
        else:
            entry.parts_for(settings, command, threading.Event())
    assert ended.value.code == entry.EXIT_SETTING
    assert f"ALARM {command} {{" in capsys.readouterr().err


def _monitoring_values(tmp_path: Path) -> dict[str, object]:
    (tmp_path / "topic").write_text("https://ntfy.example/secret-topic\n")
    (tmp_path / "dead-man").write_text("https://hc-ping.example/secret-uuid\n")
    (tmp_path / "state").mkdir()
    (tmp_path / "forwarder").mkdir()
    return GOOD | {
        "push_topic": str(tmp_path / "topic"),
        "dead_man": str(tmp_path / "dead-man"),
        "state": str(tmp_path / "state"),
        "forwarder_state": str(tmp_path / "forwarder"),
    }


def test_monitorings_settings_hold_a_workers_and_its_two_addresses(
    tmp_path: Path, boot: Path
) -> None:
    from ithildinruntime.runtime.settings import read_monitoring_settings

    values = _monitoring_values(tmp_path)
    read = read_monitoring_settings(_write(tmp_path, values), boot)
    assert read.worker.environment == ENVIRONMENTS["shadow"]
    assert read.push_address == "https://ntfy.example/secret-topic"
    assert read.dead_man_address == "https://hc-ping.example/secret-uuid"
    assert (read.state, read.forwarder_state) == (tmp_path / "state", tmp_path / "forwarder")
    assert "secret" not in repr(read)
    # A worker's own reader refuses monitoring's keys, so no other worker holds the addresses.
    with pytest.raises(SettingError, match="holds keys no reader knows"):
        read_settings(_write(tmp_path, values), boot)
    (tmp_path / "dead-man").write_text("hc-ping.example/secret-uuid\n")
    with pytest.raises(SettingError) as raised:
        read_monitoring_settings(_write(tmp_path, values), boot)
    assert str(raised.value) == "the file the key dead_man names holds no one https address"
    # Without the forwarder's state a push it refused would read as none, so it is required.
    (tmp_path / "dead-man").write_text("https://hc-ping.example/secret-uuid\n")
    del values["forwarder_state"]
    with pytest.raises(SettingError, match="has no forwarder_state"):
        read_monitoring_settings(_write(tmp_path, values), boot)
    values["forwarder_state"] = str(tmp_path / "nowhere")
    with pytest.raises(SettingError, match="forwarder_state names is not a directory"):
        read_monitoring_settings(_write(tmp_path, values), boot)


def test_monitorings_channel_counts_its_pages_beside_the_forwarders_and_pings(
    tmp_path: Path, boot: Path
) -> None:
    from datetime import UTC, datetime

    from ithildinruntime.adapters.ntfy import PingRefused, Refusal
    from ithildinruntime.core import Kind
    from ithildinruntime.runtime.forwarder import ForwarderState
    from ithildinruntime.runtime.settings import read_monitoring_settings

    at = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
    values = _monitoring_values(tmp_path)
    settings = read_monitoring_settings(_write(tmp_path, values), boot)
    forwarder = ForwarderState(settings.forwarder_state, now=lambda: at)
    assert entry.refused_since(settings.forwarder_state)() is None
    # The forwarder's own writers, so a change to either file's form fails here.
    count = forwarder.count()
    for _ in range(186):
        count.add(at.date())
    forwarder.mark_refused(Refusal("c", at, "HTTP 429"))
    posts: list[tuple[str, bytes]] = []

    def post(address: str, body: bytes, headers: object) -> int:
        posts.append((address, body))
        return 200

    pinged: list[str] = []
    answer = b"OK"

    def ping_post(address: str) -> tuple[int, bytes]:
        pinged.append(address)
        return 200, answer

    alerts = entry.monitoring_alerts(settings, FixedTimer(at), post, ping_post)
    assert "secret" not in repr(alerts)
    kind = Kind("test.kind", "Alarms on operations", "A worker restarted")
    alerts.alarm(kind("one", scope="1"))
    alerts.alarm(kind("two", scope="2"))
    assert [a for a, _ in posts] == ["https://ntfy.example/secret-topic"] * 3
    assert b"Pages a day reach 75% of the push server's daily limit" in posts[-1][1]
    alerts.heartbeat()
    # The ping goes through its own post, which reads the answer, and never the pager's.
    assert pinged == ["https://hc-ping.example/secret-uuid"] and len(posts) == 3
    answer = b"OK (not found)"
    with pytest.raises(PingRefused, match=r"OK \(not found\)"):
        alerts.heartbeat()
    assert entry.refused_since(settings.forwarder_state)() == at
    forwarder.refused_file.write_text("{not json")
    with pytest.raises(ValueError):
        entry.refused_since(settings.forwarder_state)()


def test_monitorings_ping_to_an_address_no_check_holds_raises_naming_the_answer(
    tmp_path: Path, boot: Path
) -> None:
    import dataclasses
    import http.server
    import threading
    from datetime import UTC, datetime

    from ithildinruntime.adapters.ntfy import PingRefused
    from ithildinruntime.runtime.settings import read_monitoring_settings

    paths: list[str] = []

    class NotFound(http.server.BaseHTTPRequestHandler):
        """healthchecks.io's answer to a ping whose address names no check."""

        def do_POST(self) -> None:
            paths.append(self.path)
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.send_response(200)
            self.send_header("Content-Length", "14")
            self.end_headers()
            self.wfile.write(b"OK (not found)")

        def log_message(self, *args: object) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), NotFound)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    settings = read_monitoring_settings(_write(tmp_path, _monitoring_values(tmp_path)), boot)
    address = f"http://127.0.0.1:{server.server_address[1]}/secret-uuid"
    settings = dataclasses.replace(settings, dead_man_address=address)
    # No post is passed, so the ping goes through the one monitoring's worker uses.
    alerts = entry.monitoring_alerts(settings, FixedTimer(datetime(2026, 12, 3, tzinfo=UTC)))
    try:
        with pytest.raises(PingRefused) as raised:
            alerts.heartbeat()
    finally:
        server.shutdown()
    assert str(raised.value) == "the heartbeat service answered HTTP 200 OK (not found)"
    # The ping went to the check's own address, and nowhere else.
    assert paths == ["/secret-uuid"]


def test_monitorings_refused_push_is_one_line_of_the_hosts_journal(
    tmp_path: Path, boot: Path, capsys
) -> None:
    from datetime import UTC, datetime

    from ithildinruntime.adapters.ntfy import PushRefused
    from ithildinruntime.core import Kind
    from ithildinruntime.runtime.settings import read_monitoring_settings

    settings = read_monitoring_settings(_write(tmp_path, _monitoring_values(tmp_path)), boot)
    at = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
    alerts = entry.monitoring_alerts(settings, FixedTimer(at), lambda a, b, h: 429)
    with pytest.raises(PushRefused):
        alerts.alarm(Kind("test.kind", "Alarms on operations", "A worker restarted")("one"))
    line = capsys.readouterr().err.strip()
    assert line.startswith("MONITORING ") and '"refused": "test.kind"' in line
    assert "secret" not in line


def test_monitorings_channel_writes_each_alarm_whole_to_the_hosts_journal(
    tmp_path: Path, boot: Path, capsys
) -> None:
    from datetime import UTC, datetime

    from ithildinruntime.core import Kind
    from ithildinruntime.runtime.settings import read_monitoring_settings

    settings = read_monitoring_settings(_write(tmp_path, _monitoring_values(tmp_path)), boot)
    at = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
    bodies: list[bytes] = []
    alerts = entry.monitoring_alerts(
        settings, FixedTimer(at), lambda a, body, h: bodies.append(body) or 200
    )
    alerts.alarm(Kind("test.kind", "Alarms on operations", "A worker restarted")("AAPL 1234"))
    line = capsys.readouterr().err.strip()
    assert line.startswith("MONITORING ") and '"reason": "AAPL 1234"' in line
    assert len(bodies) == 1 and b"AAPL" not in bodies[0]


def test_monitorings_warning_on_the_days_count_is_a_monitoring_line_of_the_journal(
    tmp_path: Path, boot: Path, capsys, monkeypatch
) -> None:
    from datetime import UTC, datetime

    from ithildinruntime.core import Kind
    from ithildinruntime.runtime.settings import read_monitoring_settings

    monkeypatch.setattr(entry, "PAGES_WARN_AT", 2)
    settings = read_monitoring_settings(_write(tmp_path, _monitoring_values(tmp_path)), boot)
    at = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
    bodies: list[bytes] = []
    alerts = entry.monitoring_alerts(
        settings, FixedTimer(at), lambda a, body, h: bodies.append(body) or 200
    )
    for n in range(2):
        # A cause of its own each, so neither is held as a repeat of the other.
        kind = Kind("test.kind", "Alarms on operations", "A worker restarted")
        alerts.alarm(kind(str(n), scope=str(n)))
    near = [
        json.loads(line.removeprefix("MONITORING "))
        for line in capsys.readouterr().err.splitlines()
        if '"alarm": "channel.pages-near-limit"' in line
    ]
    # A MONITORING line, never an ALARM line, which the forwarder would page a second time.
    assert len(near) == 1 and "2 pages went out today" in near[0]["reason"]
    assert b"2 pages went out today" not in bodies[-1]


def test_a_journal_that_cannot_take_a_refused_push_changes_no_outcome(
    tmp_path: Path, boot: Path, monkeypatch
) -> None:
    from datetime import UTC, datetime

    from ithildinruntime.adapters.ntfy import PushRefused
    from ithildinruntime.core import Kind
    from ithildinruntime.runtime.settings import read_monitoring_settings

    def broken(line: str) -> None:
        raise BrokenPipeError("stderr")

    monkeypatch.setattr(entry, "_record", broken)
    settings = read_monitoring_settings(_write(tmp_path, _monitoring_values(tmp_path)), boot)
    at = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
    alerts = entry.monitoring_alerts(settings, FixedTimer(at), lambda a, b, h: 429)
    # The push reads as refused, as it was, and not as the journal's fault.
    with pytest.raises(PushRefused):
        alerts.alarm(Kind("test.kind", "Alarms on operations", "A worker restarted")("one"))


def test_execution_starts_its_time_servers_and_waits_for_no_answer(monkeypatch) -> None:
    waits: list[bool] = []
    monkeypatch.setattr(
        entry, "_with_servers", lambda servers, serve, wait=True: waits.append(wait)
    )
    entry.run_execution(object(), clock=object(), measured=True, servers=object())  # type: ignore[arg-type]
    entry.run_data(  # type: ignore[arg-type]
        object(), clock=object(), measured=True, lake=object(), mirror=Path("m"), servers=object()
    )
    entry.run_monitoring(object(), clock=object(), servers=object())  # type: ignore[arg-type]
    assert waits == [False, True, True]


def test_a_forwarder_state_monitoring_cannot_read_is_refused(tmp_path: Path, boot: Path) -> None:
    from ithildinruntime.runtime.settings import read_monitoring_settings

    if os.geteuid() == 0:
        pytest.skip("root reads any directory")
    values = _monitoring_values(tmp_path)
    (tmp_path / "forwarder").chmod(0)
    try:
        with pytest.raises(SettingError, match="not a directory monitoring can read"):
            read_monitoring_settings(_write(tmp_path, values), boot)
    finally:
        (tmp_path / "forwarder").chmod(0o750)


def test_monitorings_command_hands_its_own_state_down_to_its_pages(
    tmp_path: Path, monkeypatch
) -> None:
    """`monitoring_main` -> `serve` -> `run_monitoring` -> `MonitoringWorker`, carrying `own`."""
    from datetime import UTC, datetime

    from ithildinruntime.adapters.ntfy import Refusal
    from ithildinruntime.runtime.forwarder import ForwarderState

    own = tmp_path / "own"
    own.mkdir()
    at = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
    ForwarderState(own, now=lambda: at).mark_refused(Refusal("c", at, "refused"))
    served: dict[str, object] = {}
    monkeypatch.setattr(
        entry,
        "read_monitoring_settings",
        lambda: types.SimpleNamespace(worker="settings", forwarder_state=tmp_path, state=own),
    )
    monkeypatch.setattr(entry, "monitoring_alerts", lambda settings, timer: "alerts")
    monkeypatch.setattr(entry, "_stop_on_sigterm", lambda: "stop")
    monkeypatch.setattr(entry, "serve", lambda *args, **more: served.update(more) or 0)
    with pytest.raises(SystemExit):
        entry.monitoring_main()
    assert served["own"] == own

    built: dict[str, object] = {}

    class Worker:
        def __init__(self, **given: object) -> None:
            built.update(given)
            self.handlers: dict = {}
            self.watch = None

    monkeypatch.setattr(entry, "MonitoringWorker", Worker)
    monkeypatch.setattr(
        entry,
        "_serve",
        lambda worker, component, handlers_for, run=None: handlers_for("plan") and 0,
    )
    entry.run_monitoring(
        types.SimpleNamespace(
            **dict.fromkeys(
                ("mode", "storage", "store", "alerts", "timer", "deployment", "table", "boot")
            ),
            load="load",
            account="shadow1",
            stress_moves="moves",
        ),
        clock=None,
        servers=None,
        own=own,
        host="host",  # type: ignore[arg-type]
    )  # type: ignore[arg-type]
    # The worker reads back the time kept in monitoring's own state directory.
    assert built["recall"]() == at  # type: ignore[operator]
    # It is handed the release's load, the host's reader and the VM's boot.
    assert (built["load"], built["host"], built["boot"]) == ("load", "host", None)
    # And the account whose journal the daily report reads, with the stress records.
    assert (built["account"], built["stress_moves"]) == ("shadow1", "moves")


@pytest.mark.parametrize(
    ("switch", "restarts", "halted"),
    [("off", "1", "restart switch is off"), ("on", "1", None), ("absent", "0", "absent")],
)
def test_the_units_switch_reaches_executions_start_through_its_settings(
    tmp_path: Path, boot: Path, switch: str, restarts: str, halted: str | None
) -> None:
    """#651: the position the unit hands in reaches `start_halt` through `Settings.runner`."""
    from ithildinruntime.runtime.restarts import start_halt

    variables = _write(tmp_path, GOOD) | {
        "ITHILDIN_VM": "i-0123456789abcdef0",
        "ITHILDIN_CONTAINER": "ithildin-execution-1",
        "INVOCATION_ID": "0123456789abcdef0123456789abcdef",
        "ITHILDIN_RESTARTS": restarts,
        "ITHILDIN_RESTART_SWITCH": switch,
    }
    said = start_halt(read_settings(variables, boot).runner)
    assert (said is None) if halted is None else (halted in (said or ""))
