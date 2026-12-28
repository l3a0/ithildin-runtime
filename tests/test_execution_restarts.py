"""An execution instance comes up halted past its own restart count, as `runtime/restarts.py` says.

1. `start_halt` halts a start past the written count, one with no count, no
   container's name or no boot. A start on a boot other than the session's
   first start of its instance trades, and counts from its own boot.
2. Only a host's unit counts its restarts, so a backtest never halts.
3. `run_execution` asks it once it has the plan, never after the run's stop,
   and a halted start runs the kill switch's pass and the start's takeover over
   a loop that reads no queue, and pages.
4. Every start it checks stores its record once its loop serves the kill switch.
5. `WatchQueue` hears a blob by its tag, and nothing else.
6. A start whose time to serve the kill switch, plus the longest restart delay,
   passes 75% of a pull's deadline pages, whether or not its record was stored.
"""

from __future__ import annotations

import dataclasses
import re
import shlex
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from ithildinruntime.adapters import FolderStore
from ithildinruntime.core import (
    CANCEL_LIMIT,
    ExecutionStart,
    Mode,
    Plan,
    PlanDecision,
    decode,
    encode,
    execution_start_key,
    is_switch_name,
    kill_switch_key,
    run_stop_key,
    sha256_of,
)
from ithildinruntime.execution.runner import Runner
from ithildinruntime.runtime import entry, ithildin, restarts
from ithildinruntime.runtime.alarms import EXECUTION_HALTED, EXECUTION_SLOW_START
from ithildinruntime.runtime.deployment import switch_table
from ithildinruntime.runtime.loop import Kept, ReceiveLoop
from ithildinruntime.runtime.restarts import WatchQueue, start_halt
from ithildinruntime.runtime.units import EXECUTION_HALTED_PAST, EXECUTION_MAX_DELAY
from tests.support.queues import Alarms, SystemTimer, storage
from tests.test_commands import RUNNER_VM, _idle_worker

RUN = "2026-11-30"
DEPLOYMENT = "ci"
BOOT = "b" * 32
OTHER_BOOT = "c" * 32
FIRST = "ithildin-execution-1"


def runner(count: int | None, boot: str | None = BOOT, container: str | None = FIRST) -> Runner:
    return Runner(RUNNER_VM, boot, container, "a" * 32, count)


@pytest.fixture
def kept(tmp_path: Path):
    """A `Storage` over a folder, and the folder's store."""
    store = FolderStore(tmp_path / "store")
    return storage(store, Alarms()), store


def halt(made: Runner) -> str | None:
    return start_halt(made)


# 1. Which starts come up halted


def test_the_written_count_is_three() -> None:
    assert EXECUTION_HALTED_PAST == 3


def test_a_start_at_its_limit_trades() -> None:
    for count in range(EXECUTION_HALTED_PAST + 1):
        assert halt(runner(count)) is None


def test_a_start_past_its_limit_comes_up_halted() -> None:
    reason = halt(runner(EXECUTION_HALTED_PAST + 1))
    assert reason == "it restarted 4 times on this boot in this session, past its limit of 3"


def test_a_start_on_another_boot_trades_and_counts_from_its_own_boot() -> None:
    """A replaced or rebooted VM trades, and systemd's count on its own boot sets the cap."""
    assert halt(runner(0)) is None
    # The next boot's first start trades, though the session's first ran on another.
    assert halt(runner(0, boot=OTHER_BOOT)) is None
    assert halt(runner(EXECUTION_HALTED_PAST, boot=OTHER_BOOT)) is None
    # A crash loop on that one boot still halts past the cap.
    reason = halt(runner(EXECUTION_HALTED_PAST + 1, boot=OTHER_BOOT))
    assert reason == "it restarted 4 times on this boot in this session, past its limit of 3"


def test_the_check_reads_and_writes_nothing_in_the_store(tmp_path, monkeypatch) -> None:
    """No record of the first start's boot is written, since nothing reads one."""
    worker, seen = _wired(tmp_path, monkeypatch)
    recorders: list[object] = []

    def recorder(*given: object) -> threading.Thread:
        recorders.append(given)
        return threading.Thread(target=lambda: None)

    monkeypatch.setattr(entry, "recorder", recorder)
    entry.run_execution(worker, clock=object(), measured=False, servers=None, runner=runner(0))  # type: ignore[arg-type]
    assert seen.ran == ["trading"]
    assert worker.store.list(f"runs/{DEPLOYMENT}/{RUN}/execution/", None) == []
    assert len(recorders) == 1


def test_a_start_with_no_count_comes_up_halted() -> None:
    assert halt(runner(None)) == "systemd handed it no count of its restarts"


def test_a_halted_page_with_no_count_says_its_takeover_reaches_nothing_and_names_the_pull() -> None:
    """A runner missing a fact reads every claim as alive, so its start takes nothing over."""
    made = runner(None)
    assert not made.whole
    words = restarts.halted_words("execution@ci/x", made, "no count", "acct1")
    assert "only where the stage's send result is already stored, its own runner's facts" in words
    assert "its takeover reaches no stage at all" in words
    # Round 1's sentence promised a takeover for every halted start.
    assert "Its start takes over a send stage" not in words
    assert "even while the other instance trades, first pull the kill switch" in words
    assert "`ithildin switch pull --account acct1 --name halted-start --reason " in words
    unnamed = restarts.halted_words("execution@ci", runner(4, container=None), "no name")
    assert "`ithildin switch pull --account <account> --name halted-start --reason " in unnamed
    assert (
        "`ithildin switch clear --account <account> --name halted-start --reason <why>`" in unnamed
    )
    # Every command the page gives parses as the tool reads it.
    for page, placeholder in ((words, False), (unnamed, True)):
        commands = re.findall(r"`(ithildin switch [^`]+)`", page)
        assert len(commands) == 2
        names = set()
        for command in commands:
            # Only a page that knows no account gives the placeholder.
            assert ("<account>" in command) is placeholder
            filled = command.replace("<account>", "acct1").replace("<why>", "done")
            args = ithildin._parser().parse_args(shlex.split(filled)[1:])
            assert args.account == "acct1" and is_switch_name(args.name)
            names.add(args.name)
        # The pull and the clear name one entry, so the clear ends this cause's pull.
        assert names == {restarts.HALTED_ENTRY}
        # The pull's reason, which `ithildin status` shows the next reader, names when to clear.
        (reason,) = re.findall(r"--reason '([^']+)'", page)
        assert "the send of each decision already due has ended" in reason
        assert "no leg resting unhedged" in reason
        assert "no other VM still runs the session" in reason
        assert "terminated" not in page
        # The page's own clear sentence names the same condition, ahead of the command.
        assert (
            "Once the send of each decision already due has ended, the broker shows no leg "
            "resting unhedged and no other VM still runs the session, clear" in page
        )
        assert "drill. Each has ended once `ithildin status`'s `stage execution/send` line" in page
    assert "clear the entry, for each account pulled, with `" in unnamed
    assert "for each account pulled" not in words


@pytest.mark.parametrize("container", [None, "ithildin-execution-0", "ithildin-risk-1", ""])
def test_a_start_with_no_container_name_comes_up_halted(container) -> None:
    reason = halt(runner(0, container=container))
    assert reason is not None and "no container's name" in reason


def test_a_start_with_no_boot_comes_up_halted() -> None:
    reason = halt(runner(0, boot=None))
    assert reason is not None and "no boot id" in reason


def test_each_instance_counts_on_its_own() -> None:
    assert halt(runner(9)) is not None
    assert halt(runner(0, container="ithildin-execution-2")) is None


# 2. Which starts count their restarts


@pytest.mark.parametrize("mode", list(Mode))
def test_only_a_hosts_unit_counts_its_restarts(mode: Mode) -> None:
    hosted = mode in (Mode.SHADOW, Mode.PAPER, Mode.LIVE)
    assert restarts.checks_restarts(mode, runner(9)) is hosted
    assert restarts.checks_restarts(mode, None) is False


# 3. What `run_execution` does with the answer


def _plan(mode: Mode = Mode.SHADOW) -> Plan:
    at = datetime(2026, 11, 30, 20, 40, tzinfo=UTC)
    return Plan(
        format=1,
        deployment=DEPLOYMENT,
        run=RUN,
        mode=mode,
        release="sha256:r",
        decisions=(PlanDecision(at, ("chan_bollinger",)),),
        pings=(),
    )


class Seen:
    """Stand-ins for the loop and both workers, which record what each was built with."""

    def __init__(self) -> None:
        self.loop: dict = {}
        self.execution: dict = {}
        self.switch: dict = {}
        self.ran: list[str] = []
        self.switch_worker: object = None


def _wired(tmp_path: Path, monkeypatch, mode: Mode = Mode.SHADOW):
    seen = Seen()
    worker = _idle_worker(tmp_path, mode)
    worker = dataclasses.replace(worker, alerts=Alarms())

    class Loop:
        def __init__(self, **given) -> None:
            seen.loop = given
            self.storage = given["storage"]

        def wait_started(self, timeout: float | None = None) -> bool:
            return True

    class Execution:
        def __init__(self, **given) -> None:
            seen.execution = given
            self.storage = given["storage"]
            self.handlers: dict = {}
            self.kept = None
            self.beside = None

        def run(self, loop) -> None:
            seen.ran.append("trading")

    class Switch:
        def __init__(self, **given) -> None:
            seen.switch = given
            self.storage = given["storage"]
            self.kept = Kept(
                key=kill_switch_key(given["account"]),
                handler=lambda report: True,
                failed=EXECUTION_HALTED,
                held=EXECUTION_HALTED,
            )

        def run(self, loop) -> None:
            seen.ran.append("halted")

    monkeypatch.setattr(entry, "ReceiveLoop", Loop)
    monkeypatch.setattr(entry, "ExecutionWorker", Execution)
    monkeypatch.setattr(entry, "SwitchWorker", Switch)
    monkeypatch.setattr(entry, "wait_for_plan", lambda made: _plan(mode))
    return worker, seen


def _start_record(worker, timeout: float = 5.0) -> ExecutionStart:
    prefix = f"runs/{DEPLOYMENT}/{RUN}/execution/instances/{FIRST}/starts/"
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        found = worker.store.list(prefix, None)
        if found:
            return decode(worker.store.get(found[0]), ExecutionStart)
        time.sleep(0.01)
    raise AssertionError("no start record was stored")


STARTED = datetime(2026, 11, 30, 15, 0, 1, tzinfo=UTC)


def test_a_start_past_its_limit_comes_up_halted_and_serves_the_kill_switch(
    tmp_path, monkeypatch
) -> None:
    worker, seen = _wired(tmp_path, monkeypatch)
    made = runner(EXECUTION_HALTED_PAST + 1)
    # Started just now, so the start serves the kill switch well inside the slow start's bound.
    started = datetime.now(UTC)
    code = entry.run_execution(
        worker, clock=object(), measured=False, servers=None, runner=made, started=started
    )  # type: ignore[arg-type]
    assert code == 0 and seen.ran == ["halted"]
    # No stage, so no new order and no plan's own cancel, and the switch's pass kept.
    assert seen.execution == {}
    assert seen.loop["table"] == switch_table() and seen.loop["handlers"] == {}
    assert seen.loop["kept"].key == kill_switch_key("acct1")
    assert seen.loop["stop_key"] == run_stop_key(DEPLOYMENT, RUN)
    # It reads no queue: it hears the switch and the run's stop by their blobs.
    queue = seen.loop["queue"]
    assert isinstance(queue, WatchQueue) and queue is not worker.queue
    assert queue._keys == (kill_switch_key("acct1"), run_stop_key(DEPLOYMENT, RUN))
    # The switch's pass is built for the plan's run and release, with the send stage's hashes.
    assert seen.switch["run"] == RUN and seen.switch["release"] == "sha256:r"
    assert seen.switch["runner"] is made and seen.switch["closed"] is False
    assert dict(seen.switch["hashes"]) == dict(worker.table.hashes_for("execution/send"))
    (alarm,) = worker.alerts.alarms
    assert alarm.row == EXECUTION_HALTED.row
    assert alarm.cause == f"{EXECUTION_HALTED.cause}:execution@ci/{FIRST}"
    assert f"{FIRST} came up halted, with 4 restarts on this boot" in alarm.reason
    assert "past its limit of 3" in alarm.reason
    assert "sends no new order and no plan's own cancel, serves the kill switch" in alarm.reason
    assert "systemctl reset-failed ithildin-execution@1" in alarm.reason
    assert "systemctl restart ithildin-execution@1" in alarm.reason
    assert "which clears its count, and it comes up trading" in alarm.reason
    # The takeover reaches only some stages, so the page names the account's pull.
    assert (
        "cancels an accepted leg whose partner was not accepted only where the stage's send "
        "result is already stored" in alarm.reason
    )
    assert "where no instance trades and a leg may rest unhedged" in alarm.reason
    assert "reaches no stage at all" not in alarm.reason
    assert "rests alone on purpose, so it is no reason to pull" in alarm.reason
    assert "`ithildin switch pull --account acct1 --name halted-start --reason " in alarm.reason
    assert "`ithildin switch clear --account acct1 --name halted-start --reason <why>`" in (
        alarm.reason
    )
    record = _start_record(worker)
    assert record.halted is not None and record.count == 4 and record.limit == 3
    assert record.started_at == started and record.unit_time is True
    assert record.serving_at >= started


def test_a_start_at_its_limit_comes_up_trading_and_records_its_start(tmp_path, monkeypatch) -> None:
    worker, seen = _wired(tmp_path, monkeypatch)
    code = entry.run_execution(
        worker,
        clock=object(),
        measured=False,
        servers=None,
        runner=runner(EXECUTION_HALTED_PAST),
    )  # type: ignore[arg-type]
    assert code == 0 and seen.ran == ["trading"] and seen.switch == {}
    assert seen.loop["queue"] is worker.queue and worker.alerts.alarms == []
    record = _start_record(worker)
    assert record.halted is None and record.count == 3 and record.unit_time is False
    key = execution_start_key(DEPLOYMENT, RUN, FIRST, record.started_at)
    assert worker.store.list(key, None) == [key]


def test_a_start_after_the_runs_stop_neither_halts_nor_pages(tmp_path, monkeypatch) -> None:
    worker, seen = _wired(tmp_path, monkeypatch)
    recorders: list[object] = []
    monkeypatch.setattr(entry, "recorder", lambda *given: recorders.append(given))
    stop = run_stop_key(DEPLOYMENT, RUN)
    worker.store.create(stop, b"{}", sha256_of(b"{}"))
    entry.run_execution(worker, clock=object(), measured=False, servers=None, runner=runner(40))  # type: ignore[arg-type]
    assert seen.ran == ["trading"] and worker.alerts.alarms == []
    # The check ran not at all, so it starts no recorder of a start.
    assert worker.store.list(f"runs/{DEPLOYMENT}/{RUN}/execution/", None) == []
    assert recorders == []


def test_a_backtest_never_counts_its_restarts(tmp_path, monkeypatch) -> None:
    worker, seen = _wired(tmp_path, monkeypatch, Mode.BACKTEST)
    entry.run_execution(worker, clock=object(), measured=False, servers=None, runner=runner(40))  # type: ignore[arg-type]
    assert seen.ran == ["trading"] and worker.alerts.alarms == []


def test_a_start_with_no_runner_never_counts_its_restarts(tmp_path, monkeypatch) -> None:
    worker, seen = _wired(tmp_path, monkeypatch)
    entry.run_execution(worker, clock=object(), measured=False, servers=None)  # type: ignore[arg-type]
    assert seen.ran == ["trading"] and worker.alerts.alarms == []


def _real_switch(monkeypatch, seen: Seen) -> None:
    """The real switch worker in place of the stand-in, its loop's run recorded."""
    from ithildinruntime.runtime import execution_worker

    class Switch(execution_worker.SwitchWorker):
        def __init__(self, **given) -> None:
            super().__init__(**given)
            seen.switch_worker = self

        def run(self, loop) -> None:
            seen.ran.append("halted")

    monkeypatch.setattr(entry, "SwitchWorker", Switch)


@pytest.mark.parametrize("caller", [None, lambda: "arn:aws:sts::000000000000:assumed-role/x/y"])
def test_a_halted_starts_account_pulls_only_where_it_was_given_a_caller(
    tmp_path, monkeypatch, caller
) -> None:
    """A halted start's lookups pull the kill switch for an order or fill it did not send."""
    worker, seen = _wired(tmp_path, monkeypatch)
    _real_switch(monkeypatch, seen)
    made = runner(EXECUTION_HALTED_PAST + 1)
    entry.run_execution(
        worker,
        clock=object(),  # type: ignore[arg-type]
        measured=False,
        servers=None,
        runner=made,
        stops=tmp_path / "stops",
        caller=caller,
    )
    switch = seen.switch_worker
    assert switch.start is not None and switch.start._account is switch.account
    assert (switch.account._held().pulls is None) == (caller is None)


def test_a_halted_starts_switch_is_built_for_the_plans_decisions(tmp_path, monkeypatch) -> None:
    """A switch built for no decision builds no broker, so a pull would cancel nothing."""
    worker, seen = _wired(tmp_path, monkeypatch)
    _real_switch(monkeypatch, seen)
    made = runner(EXECUTION_HALTED_PAST + 1)
    entry.run_execution(worker, clock=object(), measured=False, servers=None, runner=made)  # type: ignore[arg-type]
    assert seen.ran == ["halted"]
    switch = seen.loop["kept"].handler
    assert switch._decisions == tuple(d.at for d in _plan().decisions)
    assert switch._closed is False


def test_a_halted_starts_switch_builds_the_starts_takeover(tmp_path, monkeypatch) -> None:
    """A lone leg whose send result is stored, left by a gone runner, only a start reaches."""
    from ithildinruntime.execution.start import StartSettle

    worker, seen = _wired(tmp_path, monkeypatch)
    _real_switch(monkeypatch, seen)
    made = runner(EXECUTION_HALTED_PAST + 1)
    stops = tmp_path / "stops"
    entry.run_execution(
        worker,
        clock=object(),  # type: ignore[arg-type]
        measured=False,
        servers=None,
        runner=made,
        stops=stops,
        ended=tmp_path / "ended",
    )
    built = seen.switch_worker.start  # type: ignore[attr-defined]
    # It sends nothing, so it pages a stage only an instance that trades takes over.
    assert not built._trading
    assert isinstance(built, StartSettle)
    # Over the switch's own account, so the lease and the journal are the pass's.
    assert built._account is seen.loop["kept"].handler._account
    assert built._runner is made and built._stops == stops
    assert built._ended_file == tmp_path / "ended" and built.watches
    assert built._strategies == worker.table.strategies
    # Built for the plan's decisions and the run's day, as a trading start's is: with none, its
    # takeover loops over nothing and cancels no lone leg.
    assert built._decisions == tuple(d.at for d in _plan().decisions)
    assert built._day == datetime(2026, 11, 30).date()


class _Owed:
    """An account whose pulls still owed a halted start makes, which records that it pulled."""

    def __init__(self, made: list) -> None:
        self._made = made

    def view(self, report) -> object:
        return "view"

    def pull_owed(self, view, report) -> str:
        assert view == "view"
        self._made.append("pulled")
        return ""


def test_a_switch_worker_runs_its_start_beside_the_loop_and_ends_it_with_the_loop() -> None:
    from ithildinruntime.runtime import execution_worker

    called = threading.Event()
    ended: list[bool] = []

    class Start:
        watches = False

        def __call__(self, ending, pause) -> tuple[str, ...]:
            ended.append(ending())
            called.set()
            return ()

    class Loop:
        def wait_started(self, timeout: float | None = None) -> bool:
            return True

        def run(self) -> None:
            assert called.wait(5), "the start did not run while the loop served"

    made = object.__new__(execution_worker.SwitchWorker)
    made.start = Start()
    made.account, made._name, made._owner_step = _Owed(ended), "shadow1", "step"
    settled: list[str] = []
    original = execution_worker._settle
    execution_worker._settle = lambda account, name, step: settled.append(name)
    try:
        made.run(Loop())  # type: ignore[arg-type]
    finally:
        execution_worker._settle = original
    # Each pull still owed is made before the start's lookups.
    assert ended == ["pulled", False] and settled == ["shadow1"]


def test_a_switch_worker_with_no_start_still_makes_each_pull_still_owed() -> None:
    """Execution whose strategy files do not load runs no recover, sync pass or start."""
    from ithildinruntime.runtime import execution_worker

    made_pulls: list = []
    pulled = threading.Event()

    class Owed(_Owed):
        def pull_owed(self, view, report) -> str:
            words = super().pull_owed(view, report)
            pulled.set()
            return words

    class Loop:
        def wait_started(self, timeout: float | None = None) -> bool:
            return True

        def run(self) -> None:
            assert pulled.wait(5), "the worker made no pull still owed while the loop served"

    made = object.__new__(execution_worker.SwitchWorker)
    made.start = None
    made.account, made._name, made._owner_step = Owed(made_pulls), "shadow1", "step"
    original = execution_worker._settle
    execution_worker._settle = lambda account, name, step: None
    try:
        made.run(Loop())  # type: ignore[arg-type]
    finally:
        execution_worker._settle = original
    assert made_pulls == ["pulled"]


def test_a_trading_start_leaves_its_pulls_to_recover() -> None:
    """An `ExecutionWorker`'s recover and sync thread make its pulls, so its start does not."""
    from ithildinruntime.runtime import execution_worker

    looked: list = []

    class Start:
        watches = False

        def __call__(self, ending, pause) -> tuple[str, ...]:
            looked.append("looked")
            return ()

    class Loop:
        def wait_started(self, timeout: float | None = None) -> bool:
            return True

    made = object.__new__(execution_worker.ExecutionWorker)
    made.start = Start()
    made.account, made._owner_step = _Owed(looked), "step"
    made._start(Loop(), threading.Event())  # type: ignore[arg-type]
    assert looked == ["looked"]


@pytest.mark.parametrize("halted", [False, True])
def test_a_trading_and_a_halted_start_both_look_again_for_an_ended_vms_stage(
    monkeypatch, halted: bool
) -> None:
    from ithildinruntime.runtime import execution_worker

    monkeypatch.setattr(execution_worker, "ENDED_EVERY", 0.01)
    monkeypatch.setattr(execution_worker, "_settle", lambda account, name, step: None)
    looked, twice, ending = [], threading.Event(), threading.Event()

    class Start:
        watches = True

        def __call__(self, ended, pause) -> tuple[str, ...]:
            looked.append("start")
            return ()

        def ended(self, ended, pause, passed) -> tuple[str, ...]:
            looked.append("ended")
            if looked.count("ended") == 2:
                twice.set()
                ending.set()
                return ()
            return ("a takeover met a fault",)

    class Loop:
        def wait_started(self, timeout: float | None = None) -> bool:
            return True

        def run(self) -> None:
            assert twice.wait(5), "no later look ran while the loop served"

    kind = execution_worker.SwitchWorker if halted else execution_worker.ExecutionWorker
    made = object.__new__(kind)
    made.start = Start()
    account, paged = _Owed([]), []
    account.alarm = lambda alarm, report: paged.append(alarm)  # type: ignore[attr-defined]
    made.account, made._name, made._owner_step = account, "shadow1", "step"
    if halted:
        made.run(Loop())  # type: ignore[arg-type]
    else:
        made._start(Loop(), ending)  # type: ignore[arg-type]
    assert looked[:3] == ["start", "ended", "ended"]
    # A later look's fault pages, since nothing else says a leg may rest unhedged.
    assert paged[0].cause.startswith("execution.start-fault")
    assert "a takeover met a fault" in paged[0].reason


def test_a_switch_worker_tells_its_start_the_loop_ended_before_the_last_settle() -> None:
    """A takeover step that would start after the loop's end, beside the last settle, does not."""
    from ithildinruntime.runtime import execution_worker

    entered, settling, done = threading.Event(), threading.Event(), threading.Event()
    held: dict[str, object] = {}
    seen: dict[str, bool] = {}

    class Start:
        watches = False

        def __call__(self, ending, pause) -> tuple[str, ...]:
            held["ending"] = ending
            entered.set()
            settling.wait(5)
            seen["start"] = ending()
            done.set()
            return ()

    class Loop:
        def wait_started(self, timeout: float | None = None) -> bool:
            return True

        def run(self) -> None:
            # The loop ends only once the start is under way.
            assert entered.wait(5)

    def settle(account, name, step) -> None:
        seen["settle"] = held["ending"]()  # type: ignore[operator]
        settling.set()

    made = object.__new__(execution_worker.SwitchWorker)
    made.start = Start()
    made.account, made._name, made._owner_step = _Owed([]), "shadow1", "step"
    original = execution_worker._settle
    execution_worker._settle = settle
    try:
        made.run(Loop())  # type: ignore[arg-type]
    finally:
        execution_worker._settle = original
    assert done.wait(5)
    assert seen == {"settle": True, "start": True}


def test_a_start_whose_loop_ended_before_it_served_runs_nothing() -> None:
    from ithildinruntime.runtime import execution_worker

    called: list[str] = []
    ending = threading.Event()
    ending.set()

    class Loop:
        def wait_started(self, timeout: float | None = None) -> bool:
            return True

    execution_worker._run_start(
        lambda ended, pause: called.append("start") or (),  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        "step",
        Loop(),  # type: ignore[arg-type]
        ending,
    )
    assert called == []


def test_a_halted_start_refuses_a_loop_over_another_storage(tmp_path, monkeypatch) -> None:
    """Over two, a blob the switch's account holds unstored could be dropped at a clean end."""
    worker, seen = _wired(tmp_path, monkeypatch)
    _real_switch(monkeypatch, seen)
    loop = entry.ReceiveLoop

    class Other(loop):  # type: ignore[misc, valid-type]
        def __init__(self, **given) -> None:
            super().__init__(**given)
            self.storage = object()

    monkeypatch.setattr(entry, "ReceiveLoop", Other)
    made = runner(EXECUTION_HALTED_PAST + 1)
    with pytest.raises(RuntimeError, match="built over two Storages"):
        entry.run_execution(worker, clock=object(), measured=False, servers=None, runner=made)  # type: ignore[arg-type]
    assert seen.ran == []


def test_a_halted_start_on_a_closed_day_tells_its_switch_so(tmp_path, monkeypatch) -> None:
    worker, seen = _wired(tmp_path, monkeypatch)
    _real_switch(monkeypatch, seen)
    monkeypatch.setattr(entry, "closed_day", lambda plan: True)
    made = runner(EXECUTION_HALTED_PAST + 1)
    entry.run_execution(worker, clock=object(), measured=False, servers=None, runner=made)  # type: ignore[arg-type]
    assert seen.ran == ["halted"] and seen.loop["kept"].handler._closed is True


def test_a_start_whose_read_of_the_runs_stop_fails_still_runs_the_check(
    tmp_path, monkeypatch
) -> None:
    """A store that cannot say whether the run stopped reads as not stopped, so it halts."""
    worker, seen = _wired(tmp_path, monkeypatch)
    stop = run_stop_key(DEPLOYMENT, RUN)
    real = worker.storage.exists

    def exists(key: str) -> bool:
        if key == stop:
            raise OSError("the store does not answer")
        return real(key)

    monkeypatch.setattr(worker.storage, "exists", exists)
    made = runner(EXECUTION_HALTED_PAST + 1)
    entry.run_execution(worker, clock=object(), measured=False, servers=None, runner=made)  # type: ignore[arg-type]
    assert seen.ran == ["halted"] and seen.execution == {}


def test_a_stop_the_store_cannot_read_reads_as_not_stored() -> None:
    class Down:
        def exists(self, key: str) -> bool:
            raise OSError("the store does not answer")

    assert entry._run_stopped(Down(), DEPLOYMENT, RUN) is False  # type: ignore[arg-type]


def test_a_recorder_whose_process_ends_before_serving_stores_nothing() -> None:
    stored: list[datetime] = []
    made = restarts.recorder(lambda wait: False, lambda: True, stored.append, lambda: STARTED)
    made.start()
    made.join(5)
    assert not made.is_alive() and stored == []


# 4. The halted loop, run for real


def _put(store: FolderStore, key: str, data: bytes) -> None:
    store.create(key, data, sha256_of(data))


def test_the_halted_loop_reads_no_queue_and_runs_the_switchs_pass_on_each_change(tmp_path) -> None:
    from tests.test_kill_switch_drill import _kind

    store = FolderStore(tmp_path / "store")
    alarms = Alarms()
    calls: list[float] = []

    def handler(report) -> bool:
        calls.append(time.monotonic())
        return True

    key = kill_switch_key("acct1")
    stop = run_stop_key(DEPLOYMENT, RUN)
    watch = WatchQueue(store, "folder", (key, stop), every=0.02)
    made = ReceiveLoop(
        worker="execution@ci",
        component="execution",
        table=switch_table(),
        plan=_plan(),
        queue=watch,
        storage=storage(store, alarms),
        bucket="folder",
        handlers={},
        alerts=alarms,
        timer=SystemTimer(),
        beat=lambda: None,
        kept=Kept(key=key, handler=handler, failed=_kind("failed"), held=_kind("held")),
        stop_key=stop,
        tick=0.01,
        stop_timeout=2.0,
    )
    failures: list[BaseException] = []
    thread = threading.Thread(target=lambda: _run(made, failures), daemon=True)
    thread.start()
    # The kept pass runs at the start, and again once the switch's blob is stored.
    assert _until(lambda: len(calls) == 1)
    _put(store, key, b'{"pulled": "drill"}')
    assert _until(lambda: len(calls) == 2)
    # The run's stop ends it, heard by its blob too.
    _put(store, stop, b"{}")
    thread.join(10)
    assert not thread.is_alive() and failures == []


def _run(made: ReceiveLoop, failures: list[BaseException]) -> None:
    try:
        made.run()
    except BaseException as error:  # noqa: BLE001 - the case reads it
        failures.append(error)


def _until(check, timeout: float = 10.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.01)
    return False


# 5. The watch on a blob's tag


def test_a_watch_hears_each_change_of_a_blobs_tag_and_nothing_else(tmp_path) -> None:
    store = FolderStore(tmp_path / "store")
    waited: list[float] = []
    watch = WatchQueue(store, "folder", ("a", "b"), every=3.0, wait=waited.append)
    assert watch.receive(10) == [] and waited == [3.0]
    _put(store, "a", b"1")
    (heard,) = watch.receive(10)
    assert (heard.key, heard.bucket, heard.kind.name) == ("a", "folder", "CREATED")
    assert watch.receive(10) == []
    tag = store.head("a").etag
    store.delete_if_match("a", tag)
    assert watch.receive(10) == []
    _put(store, "a", b"2")
    assert [event.key for event in watch.receive(10)] == ["a"]
    # Nothing was taken from a queue, so answering an event does nothing.
    watch.done(heard)
    watch.release(heard)
    watch.extend(heard)


def test_a_watch_past_its_limit_hears_the_rest_on_its_next_receive(tmp_path) -> None:
    store = FolderStore(tmp_path / "store")
    watch = WatchQueue(store, "folder", ("a", "b"), every=0.0, wait=lambda s: None)
    _put(store, "a", b"1")
    _put(store, "b", b"1")
    assert [event.key for event in watch.receive(1)] == ["a"]
    assert [event.key for event in watch.receive(1)] == ["b"]


def test_a_watch_whose_store_does_not_answer_hears_the_change_after(tmp_path) -> None:
    store = FolderStore(tmp_path / "store")
    answers = {"down": False}

    class Flaky:
        def head(self, key: str):
            if answers["down"]:
                raise OSError("no answer")
            return store.head(key)

    watch = WatchQueue(Flaky(), "folder", ("a",), every=0.0, wait=lambda s: None)  # type: ignore[arg-type]
    answers["down"] = True
    _put(store, "a", b"1")
    assert watch.receive(10) == []
    answers["down"] = False
    assert [event.key for event in watch.receive(10)] == ["a"]


# 6. A start's record


def test_a_start_whose_record_the_store_refuses_stops_nothing(capsys) -> None:
    class Refuses:
        def keep(self, key: str, data: bytes):
            raise OSError("refused")

    key = restarts.record_start(
        Refuses(),  # type: ignore[arg-type]
        deployment=DEPLOYMENT,
        run=RUN,
        runner=runner(0),
        halted=None,
        started_at=STARTED,
        unit_time=True,
        serving_at=STARTED,
    )
    assert key is None
    assert "was not stored: OSError" in capsys.readouterr().err


def test_a_start_records_with_its_instance_named_unnamed_where_it_has_none(kept) -> None:
    held, store = kept
    key = restarts.record_start(
        held,
        deployment=DEPLOYMENT,
        run=RUN,
        runner=runner(None, container=None),
        halted="no name",
        started_at=STARTED,
        unit_time=False,
        serving_at=STARTED,
    )
    assert key == execution_start_key(DEPLOYMENT, RUN, restarts.UNNAMED, STARTED)
    record = decode(store.get(key), ExecutionStart)
    assert record.count is None and record.halted == "no name"
    assert encode(record) == store.get(key)


# 7. A slow start


def test_the_slow_starts_bound_is_three_quarters_of_a_pulls_deadline() -> None:
    assert CANCEL_LIMIT == timedelta(minutes=2) and EXECUTION_MAX_DELAY == 30
    assert restarts.SLOW_BOUND == timedelta(seconds=90)


def test_a_start_that_serves_within_the_bound_after_the_longest_delay_is_not_slow() -> None:
    # 60 seconds plus the 30 second delay is 90, at the bound and not past it.
    assert restarts.slow_start(STARTED, STARTED + timedelta(seconds=60)) is None
    assert restarts.slow_start(STARTED, STARTED) is None


def test_a_start_past_the_bound_after_the_longest_delay_is_slow() -> None:
    took = timedelta(seconds=60, microseconds=1)
    assert restarts.slow_start(STARTED, STARTED + took) == took
    # The delay counts: a start of 31 seconds is slow where the delay were 60.
    late = timedelta(seconds=31)
    assert restarts.slow_start(STARTED, STARTED + late) is None
    assert restarts.slow_start(STARTED, STARTED + late, max_delay=60) == late


def _store_of(tmp_path, monkeypatch, made: Runner, started: datetime | None = STARTED):
    """The function the start hands its recorder, called by the test rather than a thread."""
    worker, _seen = _wired(tmp_path, monkeypatch)
    handed: list = []

    def recorder(started_, ending, store, now, waiting=None):
        handed.append((store, waiting))
        return SimpleNamespace(start=lambda: None)

    monkeypatch.setattr(entry, "recorder", recorder)
    entry.run_execution(
        worker, clock=object(), measured=False, servers=None, runner=made, started=started
    )  # type: ignore[arg-type]
    ((store, waiting),) = handed
    return worker, store, waiting


def test_a_slow_start_pages_naming_the_instance_and_the_seconds(tmp_path, monkeypatch) -> None:
    worker, store, _waiting = _store_of(tmp_path, monkeypatch, runner(EXECUTION_HALTED_PAST))
    store(STARTED + timedelta(seconds=64))
    (alarm,) = worker.alerts.alarms
    assert alarm.row == EXECUTION_SLOW_START.row and alarm.step == ""
    assert alarm.cause == f"{EXECUTION_SLOW_START.cause}:execution@ci/{FIRST}"
    assert f"{FIRST} took 64 seconds from its unit's start to serving the kill switch" in (
        alarm.reason
    )
    assert "restart delay of 30 seconds that is 94 seconds, past 90, 75% of the 120" in (
        alarm.reason
    )
    assert "`journalctl -u ithildin-execution@1`" in alarm.reason
    # The record is stored too, timed the same.
    record = _start_record(worker)
    assert record.serving_at - record.started_at == timedelta(seconds=64)


def test_a_start_within_the_bound_pages_nothing(tmp_path, monkeypatch) -> None:
    worker, store, _waiting = _store_of(tmp_path, monkeypatch, runner(EXECUTION_HALTED_PAST))
    store(STARTED + timedelta(seconds=60))
    assert worker.alerts.alarms == []
    assert _start_record(worker).serving_at == STARTED + timedelta(seconds=60)


def test_a_halted_start_that_is_slow_pages_both(tmp_path, monkeypatch) -> None:
    worker, store, _waiting = _store_of(tmp_path, monkeypatch, runner(EXECUTION_HALTED_PAST + 1))
    store(STARTED + timedelta(seconds=61))
    assert [alarm.row for alarm in worker.alerts.alarms] == [
        EXECUTION_HALTED.row,
        EXECUTION_SLOW_START.row,
    ]


def test_a_slow_start_whose_record_the_store_refuses_still_pages(tmp_path, monkeypatch) -> None:
    worker, store, _waiting = _store_of(tmp_path, monkeypatch, runner(EXECUTION_HALTED_PAST))
    monkeypatch.setattr(entry, "record_start", lambda *given, **named: None)
    store(STARTED + timedelta(seconds=61))
    (alarm,) = worker.alerts.alarms
    assert alarm.row == EXECUTION_SLOW_START.row


def test_a_slow_start_timed_from_its_process_says_it_took_longer_still() -> None:
    words = restarts.slow_words(
        "execution@ci", runner(0, container=None), timedelta(seconds=61), unit_time=False
    )
    assert "an execution instance with no container's name took 61 seconds" in words
    assert "from its process's start, which leaves out the container's own start" in words
    assert "`journalctl -u 'ithildin-execution@*'`" in words


def test_a_start_that_hangs_pages_once_while_it_waits(tmp_path, monkeypatch) -> None:
    worker, store, waiting = _store_of(tmp_path, monkeypatch, runner(EXECUTION_HALTED_PAST))
    waiting(STARTED + timedelta(seconds=60))
    assert worker.alerts.alarms == []
    waiting(STARTED + timedelta(seconds=61))
    (alarm,) = worker.alerts.alarms
    assert alarm.row == EXECUTION_SLOW_START.row
    assert alarm.cause == f"{EXECUTION_SLOW_START.cause}:execution@ci/{FIRST}"
    assert f"{FIRST} has not served the kill switch 61 seconds after its unit's start" in (
        alarm.reason
    )
    # It pages once a start, while it waits on and once it serves.
    waiting(STARTED + timedelta(seconds=75))
    store(STARTED + timedelta(seconds=80))
    assert len(worker.alerts.alarms) == 1
    assert _start_record(worker).serving_at == STARTED + timedelta(seconds=80)


def test_a_start_handed_no_unit_time_pages_from_its_process_start(tmp_path, monkeypatch) -> None:
    worker, store, _waiting = _store_of(
        tmp_path, monkeypatch, runner(EXECUTION_HALTED_PAST), started=None
    )
    store(datetime.now(UTC) + timedelta(seconds=61))
    (alarm,) = worker.alerts.alarms
    assert "from its process's start, which leaves out the container's own start" in (alarm.reason)
    assert _start_record(worker).unit_time is False


def test_the_recorder_hands_each_second_it_waits_to_waiting_then_stores_once() -> None:
    asked = iter([False, False, True])
    times = iter(STARTED + timedelta(seconds=second) for second in (30, 61, 62))
    waited: list[datetime] = []
    stored: list[datetime] = []
    made = restarts.recorder(
        lambda wait: next(asked), lambda: False, stored.append, lambda: next(times), waited.append
    )
    made.start()
    made.join(5)
    assert not made.is_alive()
    assert waited == [STARTED + timedelta(seconds=30), STARTED + timedelta(seconds=61)]
    assert stored == [STARTED + timedelta(seconds=62)]


def test_a_recorder_whose_waiting_raises_still_stores_the_record(capsys) -> None:
    asked = iter([False, True])
    stored: list[datetime] = []

    def waiting(at: datetime) -> None:
        raise OSError("the channel is gone")

    made = restarts.recorder(
        lambda wait: next(asked), lambda: False, stored.append, lambda: STARTED, waiting
    )
    made.start()
    made.join(5)
    assert stored == [STARTED]
    assert "the wait's alarm on this start failed: OSError" in capsys.readouterr().err


def test_a_slow_start_stores_its_record_before_its_alarm(tmp_path, monkeypatch) -> None:
    worker, store, _waiting = _store_of(tmp_path, monkeypatch, runner(EXECUTION_HALTED_PAST))

    def refuses(alarm) -> None:
        raise OSError("standard error is closed")

    monkeypatch.setattr(worker.alerts, "alarm", refuses)
    with pytest.raises(OSError):
        store(STARTED + timedelta(seconds=61))
    # The alarm failed after the record was stored, so the measurement is kept.
    assert _start_record(worker).serving_at == STARTED + timedelta(seconds=61)


# The restart switch, #651


def switched(count: int | None, switch: str | None) -> Runner:
    return Runner(RUNNER_VM, BOOT, FIRST, "a" * 32, count, switch)


@pytest.mark.parametrize("count", [0, 1, EXECUTION_HALTED_PAST])
def test_a_start_with_its_switch_on_trades_up_to_its_limit(count: int) -> None:
    assert halt(switched(count, "on")) is None


def test_a_switch_on_still_halts_past_the_limit() -> None:
    reason = halt(switched(EXECUTION_HALTED_PAST + 1, "on"))
    assert reason == "it restarted 4 times on this boot in this session, past its limit of 3"


def test_a_restart_with_its_switch_off_comes_up_halted() -> None:
    """A restart is any start counting one restart or more on its boot."""
    for count in (1, 2, EXECUTION_HALTED_PAST + 1):
        reason = halt(switched(count, "off"))
        assert reason is not None and reason.startswith(
            f"its restart switch is off and it restarted {count} times on this boot"
        ), count
        assert "Turning the switch on restarts nothing" in reason
        assert "until the next session's start" in reason


def test_the_mornings_start_and_the_owners_by_hand_trade_with_the_switch_off() -> None:
    """A start counting no restart is a start, not a restart, whatever the switch."""
    assert halt(switched(0, "off")) is None


@pytest.mark.parametrize(
    ("switch", "said"),
    [
        ("absent", "its restart switch is absent from the store"),
        ("unread", "its restart switch could not be read"),
        ("", "its restart switch could not be read"),
        ("ON", "its restart switch could not be read"),
    ],
)
@pytest.mark.parametrize("count", [0, 1])
def test_a_switch_absent_or_unread_halts_any_start(switch: str, said: str, count: int) -> None:
    assert halt(switched(count, switch)) == said


def test_a_unit_that_hands_no_switch_in_reads_none() -> None:
    """A unit written before the switch, on a VM the owner has not applied, hands none in."""
    for count in range(EXECUTION_HALTED_PAST + 1):
        assert halt(switched(count, None)) is None


def test_the_settings_hand_the_units_position_to_the_runner() -> None:
    from ithildinruntime.runtime import settings

    assert settings.SWITCH_VARIABLE == "ITHILDIN_RESTART_SWITCH"
    facts = settings._runner_facts({"ITHILDIN_RESTART_SWITCH": "off", "ITHILDIN_RESTARTS": "2"})
    assert facts["switch"] == "off"
    # An empty position is one the unit handed in, so it reads as unread, never as none.
    assert settings._runner_facts({"ITHILDIN_RESTART_SWITCH": ""})["switch"] == ""
    assert settings._runner_facts({})["switch"] is None
