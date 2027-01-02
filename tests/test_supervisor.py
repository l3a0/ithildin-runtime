"""The supervisor: the run's stop, the order-in-doubt deadline, the plan and the hold.

#200's plan names these tests. Each runs `Supervisor.run` over a folder with a
timer that moves only when the supervisor waits, so a test reads the time each
write was made at. The workers are left out: a stage's result is any blob at
its key, which is all the supervisor reads of it. Every id, price and quantity
is made up.

The decision is at close−20 of 2026-10-01, the moment tests/support/journals.py
journals its entries at, and today is the session after it.
"""

from __future__ import annotations

import dataclasses
import io
import json
import os
import re
import shutil
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.adapters import FolderStore, LogAlerts, SystemTimer
from ithildinruntime.core import (
    HEARTBEAT_FORMAT,
    LAUNCH_REFRESH,
    LAUNCH_UNPLANNED,
    PLAN_FORMAT,
    RUN_RECORD_FORMAT,
    SUITE,
    SUPERVISOR_START_FORMAT,
    Alarm,
    BeforeClose,
    BlobHeader,
    BlobRef,
    BundlePlan,
    Clears,
    CodecError,
    CostSchedule,
    DecisionResult,
    Halt,
    HaltRecord,
    Heartbeat,
    MatchRecord,
    Mode,
    OrderIntent,
    OrderType,
    Plan,
    PlanDecision,
    Retry,
    RunHalt,
    RunStop,
    Storage,
    StoreUnavailable,
    StrategyHalt,
    SupervisorStart,
    SwitchPosition,
    TargetPortfolio,
    TimeInForce,
    caps_key,
    checkpoint_key,
    day_start,
    decode,
    encode,
    heartbeats_prefix,
    journal_entry_key,
    kill_switch_key,
    load_sessions,
    loss_stop_key,
    match_key,
    match_prefix,
    order_id,
    ping_entry_key,
    plan_key,
    read_heartbeat,
    read_plan,
    read_start,
    release_key,
    result_key,
    run_halt_key,
    run_stop_key,
    sha256_of,
    starts_prefix,
    strategy_halt_key,
    strategy_halts_prefix,
    supervisor_start_key,
    to_utc,
    utc_time_part,
    wait_halt_key,
)
from ithildinruntime.core.broker_step import CLOSE_RULE, NO_SITE, pair_step
from ithildinruntime.core.strategy import STRATEGIES
from ithildinruntime.execution.controls import Controls
from ithildinruntime.journal import (
    DecisionEntry,
    Journal,
    PauseEntry,
    RowCancelAnswerEntry,
    RowCancelEntry,
    SuiteEntry,
    record_of,
)
from ithildinruntime.runtime.deployment import Deployment
from ithildinruntime.runtime.supervisor import (
    EXIT_ASKED,
    EXIT_FAILED,
    EXIT_HALTED,
    EXIT_HELD,
    EXIT_PLAN,
    EXIT_STALLED,
    EXIT_STOPPED,
    SWITCHES_EVERY,
    Supervisor,
)
from ithildinruntime.runtime.supervisor.alarms import RESTART_SWITCH, run_again_for_the_plans
from ithildinruntime.runtime.supervisor.deadline import (
    CANCEL_LIMIT,
    DAY_ORDER_WINDOW,
    HEARTBEAT_GRACE,
    IN_DOUBT_LIMIT,
    IN_FLIGHT_AFTER_CLOSE,
    STALL_AFTER_CLOSE,
    START_SETTLE_LIMIT,
    STOP_AFTER_CLOSE,
    past_deadline,
)
from ithildinruntime.runtime.supervisor.hold import (
    CAUSE,
    COMPARE_STEP,
    COMPONENT,
    UNPLANNED_LIMIT,
    Launch,
    Starts,
    book_steps,
    read_launch,
    replaced,
)
from ithildinruntime.runtime.supervisor.marks import Marks
from tests.support.journals import (
    ACCOUNT,
    AT,
    BY,
    CHAN,
    GLD,
    OTHER,
    USO,
    WRITER,
    ack,
    add,
    bring_in,
    cancel,
    cancel_refused,
    close,
    decision,
    fill,
    opening,
    placed,
    planned,
    read,
    rejected,
    route,
)
from tests.support.starts import format_one
from tests.support.tables import deployment_table

SESSIONS = load_sessions()
DEPLOYMENT = "paper"
YESTERDAY = date(2026, 10, 1)
TODAY = date(2026, 10, 2)
RELEASE = "sha256:release"
# Each run's one decision, at close−20.
DECIDED = {d: to_utc(d, BeforeClose(20), SESSIONS) for d in (YESTERDAY, TODAY)}
CLOSE = SESSIONS.session(TODAY).close
OPEN = SESSIONS.session(TODAY).open
TICK = 10.0
TABLE = deployment_table(Deployment(DEPLOYMENT, ACCOUNT, {CHAN: (BeforeClose(20),)}))
STAGES = [stage.name for stage in TABLE.stages]
# Every stage but execution's send, which monitoring's row reads.
BUT_SEND = [stage for stage in STAGES if stage != "execution/send"]


class Timer:
    """A timer that moves only when the supervisor waits, or a read tried again pauses."""

    def __init__(self, at: datetime) -> None:
        self.at = at
        self.mono = 0.0

    def now(self) -> datetime:
        return self.at

    def monotonic(self) -> float:
        return self.mono

    def after(self, seconds: float) -> object:
        raise NotImplementedError

    def pause(self, seconds: float) -> None:
        """Move the monotonic clock alone, so a store that never answers reaches a deadline."""
        self.mono += seconds


class World:
    def __init__(self, root: Path, at: datetime = CLOSE + STOP_AFTER_CLOSE) -> None:
        self.root = root
        self.store = FolderStore(root)
        self.timer = Timer(at)
        self.lines = io.StringIO()
        self.alerts = LogAlerts("supervisor", self.lines)
        self.storage = Storage(
            self.store,
            timer=self.timer,
            pause=self.timer.pause,
            retry=Retry(timedelta(seconds=1), 0.01, 0.01),
            alerts=self.alerts,
            owner_step="nothing to do: a test",
        )
        self.journal = Journal(self.store, ACCOUNT, WRITER)
        self.ticks = 0
        self.most_ticks = 2000
        # Called at each wait, before the timer moves, so a test acts mid-run.
        self.on_tick: Callable[[World], None] = lambda world: None

    def wait(self, seconds: float) -> bool:
        self.on_tick(self)
        self.ticks += 1
        self.timer.at += timedelta(seconds=seconds)
        self.timer.mono += seconds
        return self.ticks >= self.most_ticks

    def supervisor(self, boot: str = "boot-a", mode: Mode = Mode.PAPER, **changes) -> Supervisor:
        made = {
            "mode": mode,
            "deployment": DEPLOYMENT,
            "account": ACCOUNT,
            "store": self.store,
            "storage": self.storage,
            "table": TABLE,
            "schedules": {CHAN: (BeforeClose(20),)},
            "release": RELEASE,
            "boot": boot,
            "timer": self.timer,
            "alerts": self.alerts,
            "release_file": self.root / "local" / "release",
            "wait": self.wait,
            "tick": TICK,
            "sessions": SESSIONS,
            # Each boot on a VM of its own, which an instance refresh launched, unless a test
            # says otherwise.
            "launch": Launch(_instance(boot), LAUNCH_REFRESH),
        }
        return Supervisor(**(made | changes))

    def raised(self) -> list[Alarm]:
        """Each alarm the supervisor wrote, read back from its journal lines."""
        lines = self.lines.getvalue().splitlines()
        return [Alarm.from_line(line)[1] for line in lines if line.startswith("ALARM")]

    def alarms(self) -> list[str]:
        return [alarm.reason for alarm in self.raised()]

    def results(self, day: date = TODAY, stages=STAGES, run: str | None = None) -> None:
        for stage in stages:
            self.result(run or day.isoformat(), DECIDED[day], stage)

    def result(self, run: str, at: datetime, stage: str, halt: HaltRecord | None = None) -> str:
        """Store a stage's result at a decision, as its worker writes one, and give its key."""
        key = result_key(DEPLOYMENT, run, at, stage)
        if not (self.root / key).exists():
            header = BlobHeader(
                format=1,
                deployment=DEPLOYMENT,
                run=run,
                stage=stage,
                kind="deterministic",
                decision_at=at,
                inputs={},
                release=RELEASE,
                config_hashes={CHAN: "0" * 64},
            )
            self.put(key, encode(DecisionResult(header, (), halt)))
        return key

    def put(self, key: str, data: bytes) -> None:
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def blob(self, key: str) -> bytes | None:
        path = self.root / key
        return path.read_bytes() if path.exists() else None

    def opened(self, *orders: OrderIntent, decided: bool = True) -> None:
        """An account opened at the decision before today's, with that decision journaled."""
        add(self.journal, opening())
        add(self.journal, read())
        if decided:
            add(self.journal, decision(*orders))

    def ran(self, day: date = YESTERDAY, stopped: bool = True) -> None:
        """A run's plan on `day`, as the supervisor stores one, and its stop if it stopped."""
        run = day.isoformat()
        self.put(plan_key(DEPLOYMENT, run), encode(_plan(day)))
        if stopped:
            stop = RunStop(RUN_RECORD_FORMAT, DEPLOYMENT, run, RELEASE, CLOSE)
            self.put(run_stop_key(DEPLOYMENT, run), encode(stop))

    def first_start(self, at: datetime, boot: str = "boot-a") -> None:
        """A start record of today's run on `boot`, at `at`, as an earlier start of it stores."""
        run = TODAY.isoformat()
        record = SupervisorStart(RUN_RECORD_FORMAT, DEPLOYMENT, run, boot, 1, RELEASE, at)
        self.put(supervisor_start_key(DEPLOYMENT, run, boot, 1), encode(record))

    def held(self, strategy: str = CHAN) -> list[str]:
        folder = self.root / strategy_halts_prefix(ACCOUNT, strategy)
        return sorted(p.name for p in folder.iterdir()) if folder.exists() else []

    def pauses(self) -> list[PauseEntry]:
        found = [record_of(entry) for entry in Journal(self.store, ACCOUNT).read()]
        return [entry for entry in found if isinstance(entry, PauseEntry)]


def _instance(boot: str) -> str:
    """A made-up instance id of EC2's form, one per boot name."""
    return "i-" + sha256_of(boot.encode())[:17]


def _plan(day: date) -> Plan:
    at = to_utc(day, BeforeClose(20), SESSIONS)
    return Plan(
        PLAN_FORMAT,
        DEPLOYMENT,
        day.isoformat(),
        Mode.PAPER,
        RELEASE,
        (PlanDecision(at, (CHAN,)),),
        (),
    )


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path / "store")


def _stop_of(world: World, day: date = TODAY) -> RunStop | None:
    data = world.blob(run_stop_key(DEPLOYMENT, day.isoformat()))
    return None if data is None else decode(data, RunStop)


# The run's stop


def test_the_stop_waits_for_every_result_and_a_match_thirty_minutes_past_the_close(
    world: World,
) -> None:
    world.opened()
    world.ran()
    world.timer.at = CLOSE - timedelta(minutes=27)
    added = []

    def tick(w: World) -> None:
        # Every result but execution's send is stored at once, and send's two minutes in.
        if w.ticks == 0:
            w.results(stages=BUT_SEND)
        if w.timer.at >= CLOSE - timedelta(minutes=28) and not added:
            w.results()
            added.append(w.timer.at)
        assert _stop_of(w) is None

    world.on_tick = tick
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    stop = _stop_of(world)
    assert stop is not None and stop.run == TODAY.isoformat() and stop.release == RELEASE
    # No earlier than the match's run thirty minutes past the close, and within one tick of it.
    last = CLOSE + IN_FLIGHT_AFTER_CLOSE
    assert last <= stop.stopped_at < last + timedelta(seconds=TICK)
    records = world.store.list(match_prefix(DEPLOYMENT, TODAY.isoformat()), None)
    newest = decode(world.store.get(records[-1]), MatchRecord)
    assert last <= newest.ran_at <= stop.stopped_at
    assert world.alarms() == []


def test_each_tick_stores_a_heartbeat_monitoring_reads_and_a_backtest_none(world: World) -> None:
    world.opened()
    world.ran()
    world.timer.at = CLOSE - timedelta(minutes=1)
    world.on_tick = lambda w: w.results() if w.ticks == 0 else None
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED
    keys = world.store.list(heartbeats_prefix(DEPLOYMENT, "supervisor"), None)
    assert len(keys) >= 2
    beat = decode(world.store.get(keys[-1]), Heartbeat)
    assert beat.writer == "supervisor@boot-a"
    assert keys[-1].endswith(f"{utc_time_part(beat.at)}.json")
    # A backtest's supervisor writes none, since no monitoring watches it.
    other = World(world.root / "again")
    other.timer.at = DECIDED[TODAY]
    other.results(run=f"{TODAY}_{TODAY}")
    other.supervisor(mode=Mode.BACKTEST, span=(TODAY, TODAY)).run(TODAY)
    assert other.store.list("heartbeats/", None) == []


def test_a_backtest_stores_its_stop_once_every_result_is_stored(world: World) -> None:
    world.timer.at = DECIDED[TODAY]
    world.results(run=f"{TODAY}_{TODAY}")
    outcome = world.supervisor(mode=Mode.BACKTEST, span=(TODAY, TODAY)).run(TODAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    stop = world.blob(run_stop_key(DEPLOYMENT, f"{TODAY}_{TODAY}"))
    assert stop is not None and decode(stop, RunStop).stopped_at == DECIDED[TODAY]
    # A backtest runs no hold, so no account was read and no start holds anything.
    assert world.held() == []


def test_a_result_missing_an_hour_after_the_close_ends_the_run_with_no_stop(
    world: World,
) -> None:
    world.opened()
    world.ran()
    world.results(stages=BUT_SEND)
    world.timer.at = CLOSE
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_STALLED, outcome.line
    assert _stop_of(world) is None
    # The alarm says an hour, so the stall comes at the close plus 60 minutes, within a tick.
    hour = timedelta(minutes=60)
    assert hour <= world.timer.at - CLOSE < hour + timedelta(seconds=TICK)
    (alarm,) = world.alarms()
    assert "execution/send at 2026-10-02T19:40Z" in alarm and "an hour after the close" in alarm
    assert "which stores the stop, or the run's halt where one is owed" in alarm


@pytest.mark.parametrize("judged", [True, False], ids=["judged late", "never judged"])
def test_the_stop_waits_for_the_retiring_check_and_the_stall_names_it(
    world: World, monkeypatch: pytest.MonkeyPatch, judged: bool
) -> None:
    """Every result is stored, so the check alone holds the stop back."""
    world.opened()
    world.ran()
    world.results()
    world.timer.at = CLOSE
    until = CLOSE + timedelta(minutes=20)
    owes = property(lambda self: not judged or world.timer.at < until)
    monkeypatch.setattr("ithildinruntime.runtime.supervisor.match.Match.owes", owes)
    outcome = world.supervisor().run(TODAY)
    if judged:
        assert outcome.code == EXIT_STOPPED and world.timer.at >= until
        return
    assert outcome.code == EXIT_STALLED and _stop_of(world) is None
    (alarm,) = world.alarms()
    assert "the retiring check has not judged 2026-10-02's session an hour after" in alarm


def test_the_check_charges_the_cost_terms_the_supervisor_was_given(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ithildinruntime.runtime import supervisor

    seen: list[object] = []

    class _Match(supervisor.Match):
        def __init__(self, **given: object) -> None:
            seen.append(given["costs"])
            super().__init__(**given)  # type: ignore[arg-type]

    def costs(strategy: str) -> CostSchedule:
        return CostSchedule({})

    monkeypatch.setattr(supervisor, "Match", _Match)
    world.opened()
    world.ran()
    world.results()
    world.supervisor(costs=costs).run(TODAY)
    assert seen == [costs]


def test_the_stop_waits_for_the_read_after_the_close(world: World) -> None:
    """Execution's read after the close is a stage of the table, so its result is waited for."""
    world.opened()
    world.ran()
    world.results(stages=[stage for stage in STAGES if stage != "execution/close"])
    world.timer.at = CLOSE
    added = []

    def tick(w: World) -> None:
        # The read lands ten minutes past the close, after the five the stop waits for anyway.
        if w.timer.at >= CLOSE + timedelta(minutes=10) and not added:
            assert _stop_of(w) is None
            w.results()
            added.append(w.timer.at)

    world.on_tick = tick
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    stop = _stop_of(world)
    assert stop is not None and stop.stopped_at >= added[0]


# The run's stop and the marks a process holds


class _RefusesTheStop(FolderStore):
    """A store that refuses every write of the account's loss stop, as S3 in an outage does."""

    def create(self, key: str, data: bytes, sha256: str) -> str:
        if key == loss_stop_key(ACCOUNT):
            raise StoreUnavailable(key, "503 SlowDown")
        return super().create(key, data, sha256)


def _fired_unstored(world: World) -> tuple[str, bytes]:
    """A loss stop whose firing S3 refuses, and the send stage's halt that names it."""
    key, firing, halt = _unstored_firing(world)
    world.results(stages=BUT_SEND)
    world.result(TODAY.isoformat(), DECIDED[TODAY], "execution/send", halt)
    return key, firing


def _waited(world: World, halt: HaltRecord, at: datetime = DECIDED[TODAY]) -> str:
    """Store the halt an instance waiting on today's send at `at` stored beside its result."""
    key = wait_halt_key(DEPLOYMENT, TODAY.isoformat(), at)
    header = BlobHeader(
        format=1,
        deployment=DEPLOYMENT,
        run=TODAY.isoformat(),
        stage="execution/send",
        kind="capturing",
        decision_at=at,
        inputs={},
        release=RELEASE,
        config_hashes={CHAN: "0" * 64},
    )
    world.put(key, encode(DecisionResult(header, (), halt)))
    return key


def _unstored_firing(world: World) -> tuple[str, bytes, HaltRecord]:
    """A loss stop whose firing S3 refuses, and a halt that names it.

    The firing is written as the latch writes it, through `hold_create`, so the
    halt names it as `Storage.halt_record` does for every halt after it.
    """
    timer = Timer(world.timer.at)
    storage = Storage(
        _RefusesTheStop(world.root),
        timer=timer,
        pause=timer.pause,
        retry=Retry(timedelta(seconds=1), 0.01, 0.01),
        alerts=world.alerts,
        owner_step="nothing to do: a test",
    )
    firing = b'{"firing": "a test"}'
    with pytest.raises(Halt):
        storage.hold_create(loss_stop_key(ACCOUNT), firing)
    halt = storage.halt_record(Halt("the loss stop fired, and S3 did not store its blob"))
    assert halt.unstored == (BlobRef(loss_stop_key(ACCOUNT), sha256_of(firing)),)
    world.lines.truncate(0)
    world.lines.seek(0)
    return loss_stop_key(ACCOUNT), firing, halt


def test_the_stop_waits_for_a_loss_stop_a_halt_names_until_storage_holds_it(world: World) -> None:
    world.opened()
    world.ran()
    key, firing = _fired_unstored(world)
    world.timer.at = CLOSE
    landed = []

    def tick(w: World) -> None:
        # The holding process stores the firing forty minutes past the close, after the thirty
        # the outcome match makes the stop wait anyway.
        if w.timer.at >= CLOSE + timedelta(minutes=40) and not landed:
            assert _stop_of(w) is None
            w.put(key, firing)
            landed.append(w.timer.at)

    world.on_tick = tick
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    assert landed, "the stop was stored before the firing landed"
    stop = _stop_of(world)
    assert stop is not None and stop.stopped_at >= landed[0]
    assert world.alarms() == []


def test_a_stall_gives_each_stages_own_command_for_the_halt_naming_a_blob(world: World) -> None:
    """#638: a stage other than the send names its own result in the command it prints."""
    world.opened()
    world.ran()
    key, firing, halt = _unstored_firing(world)
    stage = STAGES[0]
    assert stage != "execution/send"
    world.results(stages=[s for s in STAGES if s != stage])
    world.result(TODAY.isoformat(), DECIDED[TODAY], stage, halt)
    world.timer.at = CLOSE
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_STALLED, outcome.line
    (alarm,) = world.alarms()
    shows = (
        f"`ithildin halt explain --account {ACCOUNT} "
        f"{DEPLOYMENT}/{TODAY}/20261002T194000Z/{stage}` shows"
    )
    assert f"{key} with SHA-256 {sha256_of(firing)}" in alarm and shows in alarm


@pytest.mark.parametrize("stored", [None, b'{"firing": "another writer"}'], ids=["none", "other"])
def test_a_named_blob_still_not_held_an_hour_after_the_close_stalls_naming_it(
    world: World, stored: bytes | None
) -> None:
    world.opened()
    world.ran()
    key, firing = _fired_unstored(world)
    if stored is not None:
        world.put(key, stored)
    world.timer.at = CLOSE
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_STALLED, outcome.line
    assert _stop_of(world) is None
    hour = timedelta(minutes=60)
    assert hour <= world.timer.at - CLOSE < hour + timedelta(seconds=TICK)
    (alarm,) = world.alarms()
    assert f"{key} with SHA-256 {sha256_of(firing)}" in alarm
    assert "which the halt of execution/send at 2026-10-02T19:40Z names" in alarm
    # #638: the stall gives the command that shows the halt, by its account and its id.
    shows = (
        f"`ithildin halt explain --account {ACCOUNT} "
        f"{DEPLOYMENT}/{TODAY}/20261002T194000Z/execution/send` shows"
    )
    assert shows in alarm
    assert "every blob a stored halt names" in alarm
    assert "has no result for" not in alarm


def test_a_named_blob_a_clear_deletes_once_it_landed_still_lets_the_stop_be_stored(
    world: World,
) -> None:
    world.opened()
    world.ran()
    key, firing = _fired_unstored(world)
    world.timer.at = CLOSE - timedelta(minutes=30)
    seen = []

    def tick(w: World) -> None:
        # The firing lands, and a person's `ithildin stop clear` deletes it two ticks later.
        if w.ticks == 1:
            w.put(key, firing)
        if w.ticks == 3:
            (w.root / key).unlink()
            seen.append(w.timer.at)

    world.on_tick = tick
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    assert seen and world.blob(key) is None


def test_a_result_that_cannot_be_read_keeps_the_stop_out_and_its_stall_names_it(
    world: World,
) -> None:
    world.opened()
    world.ran()
    world.results(stages=BUT_SEND)
    world.put(result_key(DEPLOYMENT, TODAY.isoformat(), DECIDED[TODAY], "execution/send"), b"{}")
    world.timer.at = CLOSE
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_STALLED, outcome.line
    assert _stop_of(world) is None
    (alarm,) = world.alarms()
    assert "execution/send at 2026-10-02T19:40Z, whose result cannot be read" in alarm


def test_a_result_that_cannot_be_read_on_one_tick_and_reads_on_the_next_lets_the_stop_be_stored(
    world: World,
) -> None:
    """The check of missing results reads the result, and only the read for its halt fails."""
    world.opened()
    world.ran()
    world.results()
    world.timer.at = CLOSE + IN_FLIGHT_AFTER_CLOSE
    send = result_key(DEPLOYMENT, TODAY.isoformat(), DECIDED[TODAY], "execution/send")
    gets: list[int] = []

    def refused(call: str, key: str) -> bool:
        if call != "get" or key != send or world.ticks != 0:
            return False
        gets.append(world.ticks)
        # The first read is the check of missing results, and every later one on that tick
        # is the read for its halt, refused past Storage's own retries.
        return len(gets) > 1

    _refusing(world, refused)
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    assert len(gets) > 1 and world.ticks == 1 and _stop_of(world) is not None


def test_the_stop_waits_for_a_firing_a_waiting_instances_halt_names_until_storage_holds_it(
    world: World,
) -> None:
    """The runner's send result stands clean, and the instance that waited holds the firing."""
    world.opened()
    world.ran()
    key, firing, halt = _unstored_firing(world)
    world.results()
    _waited(world, halt)
    world.timer.at = CLOSE
    landed = []

    def tick(w: World) -> None:
        # The waiting process stores the firing forty minutes past the close, after the thirty
        # the outcome match makes the stop wait anyway.
        if w.timer.at >= CLOSE + timedelta(minutes=40) and not landed:
            assert _stop_of(w) is None
            w.put(key, firing)
            landed.append(w.timer.at)

    world.on_tick = tick
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    assert landed, "the stop was stored before the firing landed"
    stop = _stop_of(world)
    assert stop is not None and stop.stopped_at >= landed[0]
    assert world.alarms() == []


def test_a_waiting_instances_halt_that_lands_after_its_send_result_was_read_still_holds_the_stop(
    world: World,
) -> None:
    """It is written while the runner sends, so it can land after the runner's result."""
    world.opened()
    world.ran()
    key, firing, halt = _unstored_firing(world)
    world.results()
    world.timer.at = CLOSE - timedelta(minutes=30)
    waited = []

    def tick(w: World) -> None:
        # Every result was read on the first tick, and the halt lands at the close.
        if w.timer.at >= CLOSE and not waited:
            waited.append(_waited(w, halt))

    world.on_tick = tick
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_STALLED, outcome.line
    assert waited and _stop_of(world) is None
    (alarm,) = world.alarms()
    assert f"{key} with SHA-256 {sha256_of(firing)}" in alarm
    assert (
        "which the halt the instance waiting on execution/send at 2026-10-02T19:40Z stored" in alarm
    )
    shows = (
        f"`ithildin halt explain --account {ACCOUNT} "
        f"{DEPLOYMENT}/{TODAY}/20261002T194000Z/execution/send/wait-halt` shows"
    )
    assert shows in alarm
    assert "has no result for" not in alarm


def test_a_waiting_instances_halt_that_cannot_be_read_is_read_again_on_every_tick(
    world: World,
) -> None:
    """Its unread state keeps the stop out, so a read made only once nothing else does would
    never come again."""
    world.opened()
    world.ran()
    world.results()
    key = wait_halt_key(DEPLOYMENT, TODAY.isoformat(), DECIDED[TODAY])
    world.put(key, b"{}")
    world.timer.at = CLOSE
    fixed = []

    def tick(w: World) -> None:
        if w.timer.at >= CLOSE + timedelta(minutes=40) and not fixed:
            assert _stop_of(w) is None
            _waited(w, HaltRecord("a test", None, (), (), ()))
            fixed.append(w.timer.at)

    world.on_tick = tick
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    stop = _stop_of(world)
    assert fixed and stop is not None and stop.stopped_at >= fixed[0]


def test_a_waiting_instances_halt_that_never_reads_stalls_naming_it(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    world.put(wait_halt_key(DEPLOYMENT, TODAY.isoformat(), DECIDED[TODAY]), b"{}")
    world.timer.at = CLOSE
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_STALLED, outcome.line
    (alarm,) = world.alarms()
    key = wait_halt_key(DEPLOYMENT, TODAY.isoformat(), DECIDED[TODAY])
    assert (
        f"{key}, where the instance waiting on execution/send at 2026-10-02T19:40Z may have "
        f"stored a halt, which cannot be read: {key} holds no decision result the codec reads"
        in alarm
    ), alarm
    # #638: the page gives the command that reads it, by the id `halt explain` takes.
    shows = (
        f"`ithildin halt explain --account {ACCOUNT} "
        f"{DEPLOYMENT}/{TODAY}/20261002T194000Z/execution/send/wait-halt` reads it again, "
        "and fails the same way where its bytes are not a halt"
    )
    assert shows in alarm


def test_a_restart_stalls_on_an_unreadable_waiting_halt_and_stores_the_stop_once_it_is_gone(
    world: World,
) -> None:
    """A waiting halt the codec refuses stalls every restart, and once its key reads as missing a
    restart stores the stop, as the stall row in halts-and-drills.md tells a person."""
    from zoneinfo import ZoneInfo

    from ithildinruntime.runtime.entry import trading_day

    new_york = ZoneInfo("America/New_York")
    world.opened()
    world.ran()
    world.results()
    key = wait_halt_key(DEPLOYMENT, TODAY.isoformat(), DECIDED[TODAY])
    world.put(key, b"{}")
    world.timer.at = CLOSE
    assert world.supervisor().run(TODAY).code == EXIT_STALLED
    world.timer.at = datetime(2026, 10, 2, 22, 0, tzinfo=new_york).astimezone(UTC)
    world.ticks = 0
    outcome = world.supervisor().run(trading_day(world.timer.now()))
    assert outcome.code == EXIT_STALLED, outcome.line
    assert _stop_of(world) is None
    (world.root / key).unlink()
    world.timer.at = datetime(2026, 10, 2, 23, 0, tzinfo=new_york).astimezone(UTC)
    world.ticks = 0
    outcome = world.supervisor().run(trading_day(world.timer.now()))
    assert outcome.code == EXIT_STOPPED, outcome.line
    assert _stop_of(world) is not None


def test_a_waiting_instances_halt_not_found_is_read_again_while_another_ones_blob_holds_the_stop(
    world: World,
) -> None:
    """A day of two send decisions: close−40's waiting halt is found at the first tick the stop
    could be stored, and close−20's lands only after it, so only a read again finds it."""
    early = to_utc(TODAY, BeforeClose(40), SESSIONS)
    schedules = {CHAN: (BeforeClose(40), BeforeClose(20))}
    table = deployment_table(Deployment(DEPLOYMENT, ACCOUNT, schedules))
    world.opened()
    world.ran()
    key, firing, halt = _unstored_firing(world)
    for at in (early, DECIDED[TODAY]):
        for stage in STAGES:
            world.result(TODAY.isoformat(), at, stage)
    _waited(world, halt, early)
    other = BlobRef("accounts/paper-1/hold.json", sha256_of(b'{"hold": "a test"}'))
    world.timer.at = CLOSE
    late = []

    def tick(w: World) -> None:
        # Close−20's halt lands thirty-five minutes past the close, after the stop's first chance,
        # and close−40's firing lands five minutes later.
        if w.timer.at >= CLOSE + timedelta(minutes=35) and not late:
            assert _stop_of(w) is None
            late.append(_waited(w, HaltRecord("a test", None, (), (), (other,)), DECIDED[TODAY]))
        if w.timer.at >= CLOSE + timedelta(minutes=40) and w.blob(key) is None:
            w.put(key, firing)

    world.on_tick = tick
    outcome = world.supervisor(table=table, schedules=schedules).run(TODAY)
    assert outcome.code == EXIT_STALLED, outcome.line
    assert late and _stop_of(world) is None
    (alarm,) = world.alarms()
    assert f"{other.key} with SHA-256 {other.sha256}" in alarm
    assert key not in alarm


def test_a_stall_for_a_missing_result_names_a_blob_a_waiting_instances_halt_names(
    world: World,
) -> None:
    """The waiting instance's halt is read only once nothing else keeps the stop out, so the
    stall reads it, and a person learns of its blob before the first restart."""
    world.opened()
    world.ran()
    key, firing, halt = _unstored_firing(world)
    world.results(stages=[stage for stage in STAGES if stage != STAGES[0]])
    _waited(world, halt)
    world.timer.at = CLOSE
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_STALLED, outcome.line
    (alarm,) = world.alarms()
    assert f"has no result for {STAGES[0]}" in alarm
    assert f"{key} with SHA-256 {sha256_of(firing)}" in alarm
    assert "which the halt the instance waiting on execution/send" in alarm


def test_a_stall_names_the_blobs_of_a_stored_halt_and_a_waiting_instances_halt_together(
    world: World,
) -> None:
    """Where a stored halt keeps the stop out, the stall still reads the waiting instance's halt,
    so its alarm names each one's blob."""
    world.opened()
    world.ran()
    key, firing = _fired_unstored(world)
    other = BlobRef("accounts/paper-1/hold.json", sha256_of(b'{"hold": "a test"}'))
    _waited(world, HaltRecord("a test", None, (), (), (other,)))
    world.timer.at = CLOSE
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_STALLED, outcome.line
    (alarm,) = world.alarms()
    assert f"{key} with SHA-256 {sha256_of(firing)}" in alarm
    assert f"{other.key} with SHA-256 {other.sha256}" in alarm


def test_a_stall_whose_named_blobs_landed_since_its_first_read_still_names_them(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A blob can land between the read that stalls and the stall's read of the waiting halts.
    The alarm then names what the first read found, so its reason is never empty."""
    world.opened()
    world.ran()
    key, firing = _fired_unstored(world)
    world.timer.at = CLOSE
    monkeypatch.setattr(Marks, "waits", lambda self, stored: [])
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_STALLED, outcome.line
    (alarm,) = world.alarms()
    assert f"{key} with SHA-256 {sha256_of(firing)}" in alarm


def test_a_backtest_waits_for_no_blob_and_no_unreadable_result(world: World) -> None:
    """A backtest runs no hold after an unclean stop, so its stop waits for no mark."""
    run = f"{TODAY}_{TODAY}"
    world.timer.at = DECIDED[TODAY]
    world.results(run=run, stages=BUT_SEND)
    world.put(result_key(DEPLOYMENT, run, DECIDED[TODAY], "execution/send"), b"{}")
    outcome = world.supervisor(mode=Mode.BACKTEST, span=(TODAY, TODAY)).run(TODAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    assert world.blob(run_stop_key(DEPLOYMENT, run)) is not None


def test_a_halt_that_names_no_blob_lets_the_stop_be_stored(world: World) -> None:
    world.opened()
    world.ran()
    world.results(stages=BUT_SEND)
    halt = HaltRecord("a test", None, (), (), ())
    world.result(TODAY.isoformat(), DECIDED[TODAY], "execution/send", halt)
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED
    assert _stop_of(world) is not None


def test_a_halted_run_stores_no_stop_and_a_restart_after_its_halt_stores_none(
    world: World,
) -> None:
    world.opened()
    world.ran()
    world.results()
    halt = RunHalt(RUN_RECORD_FORMAT, DEPLOYMENT, TODAY.isoformat(), "a test", CLOSE)
    world.put(run_halt_key(DEPLOYMENT, TODAY.isoformat()), encode(halt))
    for _ in range(2):
        outcome = world.supervisor().run(TODAY)
        assert outcome.code == EXIT_HALTED, outcome.line
        assert _stop_of(world) is None


def test_a_second_start_after_the_stop_writes_nothing_new(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    first = world.supervisor().run(TODAY)
    stopped = world.blob(run_stop_key(DEPLOYMENT, TODAY.isoformat()))
    again = world.supervisor().run(TODAY)
    assert (first.code, again.code) == (EXIT_STOPPED, EXIT_STOPPED)
    assert world.blob(run_stop_key(DEPLOYMENT, TODAY.isoformat())) == stopped
    assert world.held() == []


@pytest.mark.parametrize("weekend", [date(2026, 10, 3), date(2026, 10, 4)], ids=["sat", "sun"])
def test_a_weekend_starts_no_run(world: World, weekend: date) -> None:
    outcome = world.supervisor().run(weekend)
    assert outcome.code == EXIT_STOPPED
    assert f"no session and no ping due on {weekend.isoformat()}" in outcome.line
    assert not (world.root / "runs").exists() and not (world.root / "local").exists()


# The plan and the release file


def test_the_plan_and_the_release_file_name_the_release(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    world.supervisor().run(TODAY)
    plan = decode(world.blob(plan_key(DEPLOYMENT, TODAY.isoformat())), Plan)
    assert (plan.mode, plan.release, [d.at for d in plan.decisions]) == (
        Mode.PAPER,
        RELEASE,
        [DECIDED[TODAY]],
    )
    assert (world.root / "local" / "release").read_text() == f"{RELEASE}\n{TODAY}\nboot-a\n"


def test_a_second_start_on_this_boot_writes_the_release_file_again(world: World) -> None:
    """A restart that finds its own plan stored still rewrites the file, so its time moves.

    The runbook's check that a start succeeded after a strategy file did not load reads
    the file's modification time, and a start that fails leaves the earlier file.
    """
    world.opened()
    world.ran()
    world.results()
    world.supervisor().run(TODAY)
    released = world.root / "local" / "release"
    os.utime(released, ns=(0, 0))
    real = Supervisor._watch
    times: list[int] = []

    def watched(self, plan: Plan, *, held: bool = False):  # noqa: ANN202
        # The file has its new time before the start watches the run.
        times.append(released.stat().st_mtime_ns)
        return real(self, plan, held=held)

    Supervisor._watch = watched
    try:
        outcome = world.supervisor().run(TODAY)
    finally:
        Supervisor._watch = real
    assert outcome.code == EXIT_STOPPED, outcome.line
    assert released.read_text() == f"{RELEASE}\n{TODAY}\nboot-a\n"
    assert times and times[0] > 0


def test_another_plan_already_stored_ends_the_start_and_starts_no_worker(world: World) -> None:
    world.opened()
    world.ran()
    other = Plan(2, DEPLOYMENT, TODAY.isoformat(), Mode.PAPER, "sha256:other", (), ())
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), encode(other))
    # The start that stored that plan, on this boot, recorded itself.
    _start_on(world, "boot-a")
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_PLAN and "sha256:other" in outcome.line
    assert not (world.root / "local" / "release").exists()


B, C = "b" * 64, "c" * 64


@pytest.mark.parametrize(("ran", "holds"), [(B, None), (None, B), (C, B)])
def test_a_run_on_other_strategies_ends_the_start_and_starts_no_worker(
    world: World, ran: str | None, holds: str | None
) -> None:
    """One release on two choices is two runs, and only the first one's plan stands."""
    world.opened()
    world.ran()
    world.results()
    world.supervisor(bundle=ran).run(TODAY)
    key = plan_key(DEPLOYMENT, TODAY.isoformat())
    first = world.blob(key)
    plan = read_plan(first)
    assert (plan.release, plan.bundle, plan.format) == (RELEASE, ran, 2 if ran is None else 3)
    released = world.root / "local" / "release"
    released.unlink()
    outcome = world.supervisor(bundle=holds).run(TODAY)
    assert outcome.code == EXIT_PLAN
    for name in (ran, holds):
        said = RELEASE if name is None else f"{RELEASE} with bundle {name[:12]}"
        assert f"on release {said}," in outcome.line or f"on {said}, writes none" in outcome.line
    (alarm,) = [a for a in world.alarms() if "could not store the plan" in a]
    assert "ithildin-stop.service` on the VM. That ends execution too, so cancel each" in alarm
    assert "each unit the plan's" in alarm
    assert world.blob(key) == first and not released.exists()


def test_a_stored_plan_of_another_mode_ends_the_start(world: World) -> None:
    world.opened()
    world.ran()
    other = Plan(2, DEPLOYMENT, TODAY.isoformat(), Mode.SHADOW, RELEASE, (), ())
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), encode(other))
    # The start that stored that plan, on this boot, recorded itself.
    _start_on(world, "boot-a")
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_PLAN and "is for shadow" in outcome.line


def test_each_start_writes_a_record_numbered_on_its_boot(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    for boot in ("boot-a", "boot-a", "boot-b"):
        world.supervisor(boot=boot).run(TODAY)
    run = TODAY.isoformat()
    for boot, count in (("boot-a", 1), ("boot-a", 2), ("boot-b", 1)):
        data = world.blob(supervisor_start_key(DEPLOYMENT, run, boot, count))
        record = decode(data, SupervisorStart)
        assert (record.boot, record.count, record.release) == (boot, count, RELEASE)


# The deadline of an order in doubt


def _doubtful(world: World, sent_at: datetime, state: str = "InDoubt") -> str:
    """An order of today's decision left in doubt, whose `sending` entry was built at `sent_at`."""
    order = planned(1, 5, at=DECIDED[TODAY])
    add(world.journal, decision(order, at=DECIDED[TODAY], read=2))
    for record in route(state, order, decided=world.journal.head().seq):
        world.journal.record(world.journal.view(), placed(world.journal, record), sent_at)
    return order.client_order_id


def _deadline(sent_at: datetime) -> datetime:
    # #147 item 6 and #580: the smaller of 5 minutes and the time left to the cancel cutoff,
    # close−10.
    return min(sent_at + timedelta(minutes=5), CLOSE - timedelta(minutes=10))


@pytest.mark.parametrize(
    ("sent_at", "name"),
    [
        (DECIDED[TODAY], "five minutes come first"),
        (CLOSE - timedelta(minutes=12), "the cancel cutoff comes first"),
    ],
)
@pytest.mark.parametrize("step", [-1, 0, 1])
def test_an_order_in_doubt_halts_the_run_only_past_its_deadline(
    world: World, sent_at: datetime, name: str, step: int
) -> None:
    world.opened()
    world.ran()
    held = _doubtful(world, sent_at)
    deadline = _deadline(sent_at)
    world.timer.at = deadline + timedelta(microseconds=step)
    world.most_ticks = 1
    outcome = world.supervisor().run(TODAY)
    halt = world.blob(run_halt_key(DEPLOYMENT, TODAY.isoformat()))
    if step <= 0:
        # At the deadline the order is not yet past it, and the test's one tick ends the start.
        assert halt is None and outcome.code == EXIT_ASKED, outcome.line
        return
    assert outcome.code == EXIT_HALTED, outcome.line
    record = decode(halt, RunHalt)
    assert held in record.reason and f"{deadline:%H:%M:%S}" in record.reason
    # A halt is every stage's result for the decision left, and execution's send is one.
    send = world.blob(result_key(DEPLOYMENT, TODAY.isoformat(), DECIDED[TODAY], "execution/send"))
    assert send is not None and b"the supervisor halted the run" in send
    (alarm,) = world.alarms()
    assert "halts 2026-10-02" in alarm and held in alarm


def test_a_deadline_that_lapses_while_the_supervisor_is_down_halts_the_run_once_it_is_back(
    world: World,
) -> None:
    # halts-and-drills.md's row "A supervisor restarted mid-run": with one supervisor, the run goes
    # unwatched while it restarts, so a deadline that lapses in the gap halts the run once it is
    # back, and the restart, on the same boot, holds nothing.
    world.opened()
    world.ran()
    held = _doubtful(world, DECIDED[TODAY])
    deadline = _deadline(DECIDED[TODAY])
    world.timer.at = deadline - timedelta(minutes=1)
    world.most_ticks = 1
    first = world.supervisor(boot="boot-a").run(TODAY)
    assert first.code == EXIT_ASKED, first.line
    assert world.blob(run_halt_key(DEPLOYMENT, TODAY.isoformat())) is None
    # The host restarts the killed supervisor on the same boot, after the deadline has passed.
    world.timer.at = deadline + timedelta(seconds=30)
    world.ticks = 0
    outcome = world.supervisor(boot="boot-a").run(TODAY)
    assert outcome.code == EXIT_HALTED, outcome.line
    halt = decode(world.blob(run_halt_key(DEPLOYMENT, TODAY.isoformat())), RunHalt)
    assert held in halt.reason and f"{deadline:%H:%M:%S}" in halt.reason
    assert world.held() == [] and world.pauses() == []
    run = TODAY.isoformat()
    assert world.blob(supervisor_start_key(DEPLOYMENT, run, "boot-a", 2)) is not None


def test_the_deadline_sits_inside_the_heartbeat_grace() -> None:
    # #200's comment on #149, item 2: the unsettled cancel's deadline joins the order in doubt's.
    assert max(IN_DOUBT_LIMIT, CANCEL_LIMIT, DAY_ORDER_WINDOW) < HEARTBEAT_GRACE
    # #470: the time an earlier session's order waits for execution's start sits inside it too.
    assert START_SETTLE_LIMIT < HEARTBEAT_GRACE
    # #578: the grace is the least whole number of minutes above that, and stays under the 20
    # minutes between two of the drill's decisions. The owner's step on healthchecks.io and the
    # prose quote it as 16 minutes.
    assert HEARTBEAT_GRACE == START_SETTLE_LIMIT + timedelta(minutes=1) == timedelta(minutes=16)
    # docs/architecture/06-runtime.md, design.md, halts-and-drills.md and what-a-person-runs.md
    # quote it as 15 minutes.
    assert timedelta(minutes=15) == START_SETTLE_LIMIT
    # Its reason beside it: five orders left `Sending`, each two broker calls and six stored writes
    # at their deadlines, fit inside it, and the 160 seconds the comment there counts are pinned.
    from ithildinruntime.execution.brokers.alpaca import CALL_DEADLINE
    from ithildinruntime.runtime.entry import RETRY

    call = timedelta(seconds=CALL_DEADLINE)
    assert 5 * (2 * call + 6 * RETRY.deadline) <= START_SETTLE_LIMIT
    assert 2 * call + 6 * RETRY.deadline == timedelta(seconds=160)


def _cancel_pending(
    world: World, sent_at: datetime, cancel_at: datetime, *partners: OrderIntent
) -> str:
    """An order of today's decision sent at `sent_at`, whose cancel at `cancel_at` is unsettled.

    `partners` join the decision as the order's other legs, with no entry of their own.
    """
    order = planned(1, 5, at=DECIDED[TODAY])
    add(world.journal, decision(order, *partners, at=DECIDED[TODAY], read=2))
    decided = world.journal.head().seq
    for record in route("Acknowledged", order, decided=decided):
        world.journal.record(world.journal.view(), placed(world.journal, record), sent_at)
    asked = cancel(order.client_order_id, "b1", 1, decided)
    world.journal.record(world.journal.view(), asked, cancel_at)
    return order.client_order_id


@pytest.mark.parametrize(
    ("sent_at", "cancel_at", "deadline"),
    [
        # Counted from the cancel, never from the sending 20 minutes before it.
        (
            CLOSE - timedelta(minutes=40),
            CLOSE - timedelta(minutes=20),
            CLOSE - timedelta(minutes=18),
        ),
        # The cancel cutoff, close−10, comes first.
        (
            CLOSE - timedelta(minutes=40),
            CLOSE - timedelta(minutes=11),
            CLOSE - timedelta(minutes=10),
        ),
    ],
    ids=["two minutes come first", "the cancel cutoff comes first"],
)
@pytest.mark.parametrize("step", [-1, 0, 1])
def test_an_unsettled_cancel_halts_the_run_only_past_its_deadline(
    world: World, sent_at: datetime, cancel_at: datetime, deadline: datetime, step: int
) -> None:
    world.opened()
    world.ran()
    held = _cancel_pending(world, sent_at, cancel_at)
    world.timer.at = deadline + timedelta(microseconds=step)
    world.most_ticks = 1
    outcome = world.supervisor().run(TODAY)
    halt = world.blob(run_halt_key(DEPLOYMENT, TODAY.isoformat()))
    if step <= 0:
        assert halt is None and outcome.code == EXIT_ASKED, outcome.line
        return
    assert outcome.code == EXIT_HALTED, outcome.line
    record = decode(halt, RunHalt)
    assert f"the cancel of {held}, the broker's b1" in record.reason
    assert f"{deadline:%Y-%m-%d %H:%M:%S}" in record.reason
    # Its own alarm, whose page leads with the person's step at the broker.
    (alarm,) = world.alarms()
    # The leg page's own rule, over this order, so the two pages never disagree on a pair.
    step = pair_step(["b1 to buy 5 GLD"], ["b1"])
    assert alarm.index(step) < alarm.index("the supervisor")
    assert "clearing the hold alone does not end this halt" in alarm
    # The orders of a pair share the start of their client order id, written out by hand.
    assert "client order id starting ith-chan_bollinger-" in alarm
    assert f"starting {held[: -len('-01')]}-." in alarm
    # Execution's start in the next trading session looks the cancel up, so the page says what a
    # clear then does.
    assert "Clearing this alarm settles nothing" in alarm
    assert "Execution's start in the next trading session looks each cancel up" in alarm
    assert alarm.endswith(
        "Where a later session halts on the cancel too, the owner rules on the account"
    )


def _suite_order(world: World, state: str, sent_at: datetime) -> str:
    """A contract-suite run's order after today's decision, brought to `state` at `sent_at`."""
    add(world.journal, decision(at=DECIDED[TODAY], read=2))
    started = DECIDED[TODAY] + timedelta(seconds=4)
    name = order_id(SUITE, started, 1)
    order = OrderIntent(name, SUITE, GLD, Decimal(1), OrderType.MARKET_ON_CLOSE, TimeInForce.CLS)
    planned_by = world.journal.head().seq
    run = SuiteEntry(DEPLOYMENT, TODAY.isoformat(), started, planned_by, (order,), CHAN)
    world.journal.record(world.journal.view(), run, started)
    for record in route(state, order, decided=world.journal.head().seq):
        world.journal.record(world.journal.view(), placed(world.journal, record), sent_at)
    return name


@pytest.mark.parametrize("step", [0, 1])
def test_a_suite_runs_order_in_doubt_halts_the_run_past_its_deadline(
    world: World, step: int
) -> None:
    # #542: an order whose decision is a contract-suite run's entry reaches the deadline too.
    world.opened()
    world.ran()
    sent = DECIDED[TODAY] + timedelta(seconds=5)
    held = _suite_order(world, "InDoubt", sent)
    deadline = _deadline(sent)
    world.timer.at = deadline + timedelta(microseconds=step)
    world.most_ticks = 1
    outcome = world.supervisor().run(TODAY)
    halt = world.blob(run_halt_key(DEPLOYMENT, TODAY.isoformat()))
    if not step:
        assert halt is None and outcome.code == EXIT_ASKED, outcome.line
        return
    assert outcome.code == EXIT_HALTED, outcome.line
    record = decode(halt, RunHalt)
    assert held in record.reason and f"{deadline:%H:%M:%S}" in record.reason


def test_a_suite_runs_cancel_left_pending_halts_the_run_and_names_no_pair(world: World) -> None:
    world.opened()
    world.ran()
    held = _suite_order(world, "Acknowledged", DECIDED[TODAY] + timedelta(seconds=5))
    asked = CLOSE - timedelta(minutes=13)
    run = max(world.journal.view().suites)
    world.journal.record(world.journal.view(), cancel(held, "b1", 1, run), asked)
    deadline = asked + CANCEL_LIMIT
    world.timer.at = deadline + timedelta(microseconds=1)
    world.most_ticks = 1
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_HALTED, outcome.line
    record = decode(world.blob(run_halt_key(DEPLOYMENT, TODAY.isoformat())), RunHalt)
    assert f"the cancel of {held}, the broker's b1" in record.reason
    assert f"{deadline:%Y-%m-%d %H:%M:%S}" in record.reason
    # The run's one order is no leg of a pair, so the page sends no one to a pair's other leg.
    (alarm,) = world.alarms()
    assert pair_step(["b1 to buy 1 GLD"], ["b1"]) in alarm


@pytest.mark.parametrize("step", [-1, 0, 1])
def test_a_cancel_after_a_refused_one_counts_its_deadline_from_its_own_entry(
    world: World, step: int
) -> None:
    """#304: a cancel the broker refused lends the next cancel of the order none of its age."""
    world.opened()
    world.ran()
    held = _cancel_pending(world, CLOSE - timedelta(minutes=40), CLOSE - timedelta(minutes=30))
    asked = world.journal.head().seq
    world.journal.record(
        world.journal.view(), cancel_refused(held, asked), CLOSE - timedelta(minutes=30)
    )
    # Sent a minute after the decision, so the page's time is the cancel's and not the decision's.
    again = cancel(held, "b1", 2, asked)
    world.journal.record(world.journal.view(), again, CLOSE - timedelta(minutes=19))
    deadline = CLOSE - timedelta(minutes=17)
    world.timer.at = deadline + timedelta(microseconds=step)
    world.most_ticks = 1
    outcome = world.supervisor().run(TODAY)
    halt = world.blob(run_halt_key(DEPLOYMENT, TODAY.isoformat()))
    if step <= 0:
        assert halt is None and outcome.code == EXIT_ASKED, outcome.line
        return
    assert outcome.code == EXIT_HALTED, outcome.line
    reason = decode(halt, RunHalt).reason
    assert f"unsettled since {CLOSE - timedelta(minutes=19):%Y-%m-%d %H:%M:%S} UTC" in reason
    assert f"{deadline:%Y-%m-%d %H:%M:%S}" in reason


def test_an_unsettled_cancel_with_no_cancel_time_dates_its_page_from_the_send(
    world: World,
) -> None:
    """A `CancelSent` record with no `cancel_at`, which no fold gives, dates from its sending.

    That is where its deadline counts from, the in-doubt limit's start. The send
    is early enough that 5 minutes from it comes before the cancel cutoff, so
    the deadline tells the send apart from the decision and from the 2-minute limit.
    """
    world.opened()
    sent = CLOSE - timedelta(minutes=60)
    held = _cancel_pending(world, sent, CLOSE - timedelta(minutes=20))
    view = world.journal.view()
    order = dataclasses.replace(view.orders[held], cancel_at=None)
    decision_at = view.decisions[order.decision].decision_at
    (late,) = past_deadline([(order, decision_at)], CLOSE, SESSIONS, {})
    assert f"unsettled since {sent:%Y-%m-%d %H:%M:%S} UTC" in late
    assert f"past its deadline of {sent + IN_DOUBT_LIMIT:%Y-%m-%d %H:%M:%S} UTC" in late


def _left(world: World, state: str = "Sending") -> str:
    """An order of yesterday's decision, which an earlier session left in `state`."""
    order = planned(1, 3)
    world.opened(order)
    world.ran()
    for record in route(state, order):
        add(world.journal, record)
    return order.client_order_id


def _bound_passed(world: World) -> None:
    """A start of today's run stored long enough ago that execution's start had its bound."""
    world.first_start(OPEN - START_SETTLE_LIMIT - timedelta(microseconds=1))


@pytest.mark.parametrize("state", ["Sending", "InDoubt", "CancelSent"])
@pytest.mark.parametrize("step", [0, 1])
def test_an_order_an_earlier_session_left_halts_only_once_the_starts_bound_passes(
    world: World, state: str, step: int
) -> None:
    # #470: the bound counts from the run's earliest start record, so execution's start has
    # START_SETTLE_LIMIT to look the order up before the supervisor halts on it.
    name = _left(world, state)
    world.first_start(OPEN - START_SETTLE_LIMIT)
    world.timer.at = OPEN + timedelta(microseconds=step)
    world.most_ticks = 1
    outcome = world.supervisor().run(TODAY)
    halt = world.blob(run_halt_key(DEPLOYMENT, TODAY.isoformat()))
    if not step:
        assert halt is None and outcome.code == EXIT_ASKED, outcome.line
        assert [a.cause for a in world.raised()] == ["supervisor.stop-asked:paper"]
        return
    assert outcome.code == EXIT_HALTED and name in outcome.line
    assert name in decode(halt, RunHalt).reason


def test_a_day_order_the_start_gave_up_halts_no_run_past_the_starts_bound(world: World) -> None:
    """#211: a request nobody answered costs the rest of its own session and no later one."""
    _left(world, "Lost")
    world.first_start(OPEN - START_SETTLE_LIMIT)
    world.timer.at = OPEN + timedelta(minutes=1)
    world.most_ticks = 1
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_ASKED, outcome.line
    assert world.blob(run_halt_key(DEPLOYMENT, TODAY.isoformat())) is None


@pytest.mark.parametrize("step", [0, 1])
def test_a_cancel_by_the_brokers_id_an_earlier_session_left_waits_for_the_bound(
    world: World, step: int
) -> None:
    world.opened()
    world.ran()
    broker = _row_pending(world, DECIDED[YESTERDAY] + timedelta(minutes=1), day=YESTERDAY)
    world.first_start(OPEN - START_SETTLE_LIMIT)
    world.timer.at = OPEN + timedelta(microseconds=step)
    world.most_ticks = 1
    outcome = world.supervisor().run(TODAY)
    if not step:
        assert outcome.code == EXIT_ASKED, outcome.line
        return
    assert outcome.code == EXIT_HALTED
    assert f"the cancel by its id of the broker's {broker}" in outcome.line


def test_a_supervisor_restarted_past_the_bound_halts_on_its_first_tick(world: World) -> None:
    # Its own start is recorded at OPEN, yet the earliest start of the run sets the bound, so a
    # restart cannot give the order a second bound.
    name = _left(world)
    _bound_passed(world)
    world.timer.at = OPEN
    world.most_ticks = 1
    outcome = world.supervisor(boot="boot-b").run(TODAY)
    assert outcome.code == EXIT_HALTED and name in outcome.line


def test_an_order_settled_inside_the_bound_halts_nothing_after_it(world: World) -> None:
    order = planned(1, 3)
    world.opened(order)
    world.ran()
    for record in route("Sending", order):
        add(world.journal, record)
    world.timer.at = OPEN

    def tick(w: World) -> None:
        # Execution's start settles the order on the first tick, as a lookup that finds the
        # broker refused it does, and the bound passes before the second.
        if w.ticks == 0:
            add(w.journal, rejected(order.client_order_id))
            w.timer.at = OPEN + START_SETTLE_LIMIT + timedelta(seconds=1)

    world.on_tick = tick
    world.most_ticks = 3
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_ASKED, outcome.line
    assert world.blob(run_halt_key(DEPLOYMENT, TODAY.isoformat())) is None


def test_an_order_of_the_runs_own_day_is_judged_by_its_deadline_inside_the_bound(
    world: World,
) -> None:
    # Only an order planned before the run's day waits for execution's start.
    world.opened()
    world.ran()
    sent = DECIDED[TODAY]
    name = _doubtful(world, sent)
    world.first_start(_deadline(sent))
    world.timer.at = _deadline(sent) + timedelta(microseconds=1)
    world.most_ticks = 1
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_HALTED and name in outcome.line


@pytest.mark.parametrize(
    ("before", "halts"),
    [(timedelta(0), True), (timedelta(seconds=1), False)],
    ids=["at the day's start", "a second before it"],
)
def test_an_order_planned_at_the_days_start_is_the_runs_own(
    world: World, before: timedelta, halts: bool
) -> None:
    # The run's day starts at midnight in New York, and only an order planned before it waits.
    at = day_start(TODAY, SESSIONS) - before
    order = planned(1, 5, at=at)
    world.opened()
    world.ran()
    add(world.journal, decision(order, at=at, read=2))
    for record in route("InDoubt", order, decided=world.journal.head().seq):
        world.journal.record(world.journal.view(), placed(world.journal, record), at)
    world.first_start(OPEN)
    world.timer.at = OPEN
    world.most_ticks = 1
    outcome = world.supervisor().run(TODAY)
    if halts:
        assert outcome.code == EXIT_HALTED and order.client_order_id in outcome.line
    else:
        assert outcome.code == EXIT_ASKED, outcome.line


def test_start_records_that_cannot_be_read_give_no_bound(
    world: World, capfd: pytest.CaptureFixture[str]
) -> None:
    # With no bound, an earlier session's order halts at once, as before the start settled it.
    name = _left(world)
    world.first_start(OPEN)
    prefix = starts_prefix(DEPLOYMENT, TODAY.isoformat())
    starts = world.root / prefix

    def refused(call: str, key: str) -> bool:
        # Once this start is recorded beside the first, the start records cannot be listed.
        armed = len(list(starts.rglob("*.json"))) > 1
        return call == "list" and key == prefix and armed

    _refusing(world, refused)
    world.timer.at = OPEN
    world.most_ticks = 1
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_HALTED and name in outcome.line
    # The host's journal says why the halt did not wait.
    assert (
        "ithildin-supervisor: the run's start records could not be read, so an earlier session's "
        "unsettled order, if any, halts at once"
    ) in capfd.readouterr().err


def test_a_journal_that_cannot_be_read_inside_the_bound_still_halts(world: World) -> None:
    _left(world)
    world.first_start(OPEN)
    release = world.root / "local" / "release"

    def refused(call: str, key: str) -> bool:
        # Once this start has released its workers, the journal cannot be read.
        return call == "list" and key.startswith("journal/") and release.exists()

    _refusing(world, refused)
    world.timer.at = OPEN
    world.most_ticks = 1
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_HALTED
    assert "no order in doubt can be ruled out" in outcome.line


class _BeatFails(FolderStore):
    """A store whose heartbeat writes raise an error that is no `StoreError`."""

    def create(self, key: str, data: bytes, sha256: str) -> str:
        if key.startswith("heartbeats/"):
            raise TypeError("botocore refused the call before sending it")
        return super().create(key, data, sha256)


def test_a_heartbeat_that_raises_stops_no_halt_on_an_order_in_doubt(world: World) -> None:
    order = planned(1, 3)
    _bound_passed(world)
    world.opened(order)
    world.ran()
    for record in route("Sending", order):
        add(world.journal, record)
    world.store = _BeatFails(world.root)
    world.timer.at = OPEN
    world.most_ticks = 2
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_HALTED and order.client_order_id in outcome.line
    assert world.blob(run_halt_key(DEPLOYMENT, TODAY.isoformat())) is not None


def test_a_beat_that_raises_ends_no_tick_and_a_later_order_in_doubt_still_halts(
    world: World, capsys
) -> None:
    order = planned(1, 3)
    _bound_passed(world)
    world.opened(order)
    world.ran()
    world.store = _BeatFails(world.root)
    world.timer.at = OPEN

    def tick(w: World) -> None:
        # The first tick finds no order in doubt and beats, which raises. The order goes in
        # doubt before the second tick, which must still run and halt.
        if w.ticks == 0:
            for record in route("Sending", order):
                add(w.journal, record)

    world.on_tick = tick
    world.most_ticks = 3
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_HALTED and order.client_order_id in outcome.line
    assert "the heartbeat was not written: TypeError" in capsys.readouterr().err


def test_a_tick_that_halts_on_an_order_in_doubt_writes_no_beat_before_it(world: World) -> None:
    order = planned(1, 3)
    _bound_passed(world)
    world.opened(order)
    world.ran()
    for record in route("Sending", order):
        add(world.journal, record)
    world.timer.at = OPEN
    world.most_ticks = 1
    assert world.supervisor().run(TODAY).code == EXIT_HALTED
    # The check of orders in doubt comes first on a tick, so a halting tick never beats.
    assert world.store.list(heartbeats_prefix(DEPLOYMENT, "supervisor"), None) == []


class _BeatRefused(FolderStore):
    """A store that refuses the first two heartbeat writes, takes one, then refuses another."""

    tries = 0

    def create(self, key: str, data: bytes, sha256: str) -> str:
        if key.startswith("heartbeats/"):
            self.tries += 1
            if self.tries in (1, 2, 4):
                raise StoreUnavailable(key, "no answer")
        return super().create(key, data, sha256)


def test_a_beat_the_store_refuses_is_named_once_as_its_fault_starts(world: World, capsys) -> None:
    world.opened()
    world.ran()
    world.store = _BeatRefused(world.root)
    world.timer.at = CLOSE - timedelta(minutes=1)
    world.on_tick = lambda w: w.results() if w.ticks == 0 else None
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED
    lines = [line for line in capsys.readouterr().err.splitlines() if "heartbeat" in line]
    # One line as each fault starts: the first two refusals are one fault, and the fourth,
    # after a beat that landed, is another.
    assert lines == ["ithildin-supervisor: the heartbeat was not written: StoreUnavailable"] * 2
    assert world.store.list(heartbeats_prefix(DEPLOYMENT, "supervisor"), None)


def test_a_journal_that_cannot_be_read_halts_the_run_on_the_first_tick(world: World) -> None:
    world.opened()
    world.ran()
    world.timer.at = OPEN

    def spoil(w: World) -> None:
        # The journal reads at the hold, and turns unreadable once the run starts.
        if w.ticks == 0:
            w.put(journal_entry_key(ACCOUNT, 4), b"not an entry")

    world.on_tick = spoil
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_HALTED and "cannot be read, so no order in doubt" in outcome.line
    assert world.ticks == 1


def _dropped(which: str) -> tuple[str, str]:
    """The call and the key of one read whose failure stops the session."""
    return {
        "an entry": ("get", journal_entry_key(ACCOUNT, 2)),
        "the journal's list": ("list", journal_entry_key(ACCOUNT, 1).rpartition("/")[0] + "/"),
        "the start records": ("list", starts_prefix(DEPLOYMENT, TODAY.isoformat())),
        "the halts that may stand in": ("list", strategy_halts_prefix(ACCOUNT, CHAN)),
    }[which]


@pytest.mark.parametrize(
    "which",
    ["an entry", "the journal's list", "the start records", "the halts that may stand in"],
)
def test_no_one_dropped_read_stops_the_session(world: World, which: str) -> None:
    """#984: on 2026-12-30 one closed connection to S3 halted shadow for the day.

    Each read of the key is dropped in turn, one a start, until a start makes
    fewer reads of it than that, so no place that reads it goes untried.
    """
    call, key = _dropped(which)
    world.opened()
    world.ran()
    world.first_start(OPEN, boot="boot-0")
    world.timer.at = OPEN
    reads, drop = 0, 0

    def refused(made: str, at: str) -> bool:
        nonlocal reads
        if (made, at) != (call, key):
            return False
        reads += 1
        return reads == drop

    _refusing(world, refused)
    while True:
        reads, drop = 0, drop + 1
        world.ticks, world.most_ticks = 0, 2
        outcome = world.supervisor().run(TODAY)
        assert outcome.code == EXIT_ASKED, (drop, outcome.line)
        assert world.held() == [] and world.blob(run_halt_key(DEPLOYMENT, "2026-10-02")) is None
        if reads < drop:
            break
    assert drop > 1


def test_a_dropped_list_of_the_start_records_keeps_an_earlier_orders_bound(world: World) -> None:
    """#984: the bound execution's start has to look an order up survives one closed connection."""
    _left(world)
    world.first_start(OPEN)
    prefix = starts_prefix(DEPLOYMENT, TODAY.isoformat())
    starts = world.root / prefix
    dropped: list[str] = []

    def refused(call: str, key: str) -> bool:
        # The first list once this start is recorded beside the other is the bound's.
        if call != "list" or key != prefix or len(list(starts.rglob("*.json"))) < 2 or dropped:
            return False
        dropped.append(key)
        return True

    _refusing(world, refused)
    world.timer.at = OPEN
    world.most_ticks = 1
    outcome = world.supervisor().run(TODAY)
    assert dropped and outcome.code == EXIT_ASKED, outcome.line


def test_a_deadline_that_passes_while_the_journal_is_read_halts_on_that_tick(
    world: World,
) -> None:
    """A read tried again takes up to the retries' deadline, so the clock is read after it."""
    world.opened()
    world.ran()
    held = _doubtful(world, DECIDED[TODAY])
    deadline = _deadline(DECIDED[TODAY])
    journal = journal_entry_key(ACCOUNT, 1).rpartition("/")[0] + "/"

    def refused(call: str, key: str) -> bool:
        # The release file is written just before the watch, whose first list this is.
        if (call, key) == ("list", journal) and (world.root / "local" / "release").exists():
            world.timer.at = deadline + timedelta(seconds=1)
        return False

    _refusing(world, refused)
    world.timer.at = deadline
    world.most_ticks = 1
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_HALTED and held in outcome.line, outcome.line


@pytest.mark.parametrize("dropped", [True, False])
def test_an_order_answered_while_the_journal_is_read_halts_nothing(
    world: World, dropped: bool
) -> None:
    """The answer lands after the view's list and before the deadline, and the view ends past it."""
    world.opened()
    world.ran()
    held = _doubtful(world, DECIDED[TODAY])
    deadline = _deadline(DECIDED[TODAY])
    first = journal_entry_key(ACCOUNT, 1)
    done: list[str] = []

    def refused(call: str, key: str) -> bool:
        watching = (world.root / "local" / "release").exists()
        if (call, key) != ("get", first) or not watching or done:
            return False
        done.append(key)
        answer = ack(held, "b1")
        world.journal.record(world.journal.view(), answer, deadline - timedelta(seconds=1))
        world.timer.at = deadline + timedelta(seconds=2)
        return dropped

    _refusing(world, refused)
    world.timer.at = deadline - timedelta(seconds=5)
    world.most_ticks = 3
    outcome = world.supervisor().run(TODAY)
    assert done and outcome.code == EXIT_ASKED, outcome.line


@pytest.mark.parametrize("state", ["InDoubt", "CancelSent"])
def test_a_second_look_that_cannot_read_leaves_the_order_the_first_one_found(
    world: World, state: str, monkeypatch
) -> None:
    """The halt and its page name the order, whatever the store does after it was found."""
    world.opened()
    world.ran()
    held = _doubtful(world, DECIDED[TODAY], state)
    looks: list[int] = []
    overdue = Supervisor._overdue

    def noted(self, journal, plan, settles_until):
        looks.append(1)
        return overdue(self, journal, plan, settles_until)

    monkeypatch.setattr(Supervisor, "_overdue", noted)
    folder = journal_entry_key(ACCOUNT, 1).rpartition("/")[0] + "/"
    _refusing(world, lambda call, key: len(looks) > 1 and call == "list" and key == folder)
    world.timer.at = _deadline(DECIDED[TODAY]) + timedelta(minutes=30)
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_HALTED and held in outcome.line and len(looks) == 2
    assert any(held in reason for reason in world.alarms())


def test_a_journal_that_cannot_be_read_is_not_looked_at_twice(world: World, monkeypatch) -> None:
    """A second look would double how long a dead store holds the halt back."""
    world.opened()
    world.ran()
    looks: list[int] = []

    def unread(self, journal, plan, settles_until):
        looks.append(1)
        raise StoreUnavailable("journal", "no answer")

    monkeypatch.setattr(Supervisor, "_overdue", unread)
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_HALTED and "cannot be read" in outcome.line
    assert len(looks) == 1


def test_a_dropped_confirmation_does_not_end_the_check_for_an_unclean_stop(world: World) -> None:
    """The hold reads the book, which halts on an `outside_fill` whose confirmation is unread."""
    world.opened()
    bring_in(world.journal, fill("x::1", "x-1", 1, "45"))
    world.ran(stopped=False)
    world.results()
    dropped: list[str] = []

    def refused(call: str, key: str) -> bool:
        if call != "get" or "/releases/" not in key or dropped:
            return False
        dropped.append(key)
        return True

    _refusing(world, refused)
    outcome = world.supervisor().run(TODAY)
    assert dropped and outcome.code == EXIT_STOPPED, outcome.line
    assert world.held() != []


def test_each_tick_tries_a_dropped_read_again_whatever_an_earlier_tick_met(world: World) -> None:
    """The deadline of one tick's reads does not run on into the next tick's."""
    world.opened()
    world.ran()
    journal = journal_entry_key(ACCOUNT, 1).rpartition("/")[0] + "/"
    dropped: set[int] = set()

    def refused(call: str, key: str) -> bool:
        watching = (world.root / "local" / "release").exists()
        if (call, key) != ("list", journal) or not watching or world.ticks in dropped:
            return False
        dropped.add(world.ticks)
        return True

    world.store = Refusing(world.root, refused)
    # The test's clock moves on a tick alone, so a tick outlasts the deadline and a try takes none.
    assert TICK > 1
    world.storage = Storage(
        world.store,
        timer=world.timer,
        pause=lambda seconds: None,
        retry=Retry(timedelta(seconds=1), 0.01, 0.01),
        alerts=world.alerts,
        owner_step="nothing to do: a test",
    )
    world.timer.at = OPEN
    world.most_ticks = 3
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_ASKED, outcome.line
    assert dropped == {0, 1, 2}


def test_a_dropped_read_pages_no_halt_as_unread(world: World) -> None:
    """#984: the page that names each standing halt reads the halts and the journal's clears."""
    world.opened()
    world.ran()
    world.results()
    world.put(strategy_halt_key(ACCOUNT, CHAN, "supervisor", "retired", DECIDED[TODAY], 1), b"{}")
    journal = journal_entry_key(ACCOUNT, 1).rpartition("/")[0] + "/"
    watched = {strategy_halts_prefix(ACCOUNT, CHAN), journal, journal_entry_key(ACCOUNT, 1)}
    reads, drop = 0, 0

    def refused(call: str, key: str) -> bool:
        nonlocal reads
        if key not in watched:
            return False
        reads += 1
        return reads == drop

    _refusing(world, refused)
    while True:
        reads, drop = 0, drop + 1
        world.lines.truncate(0)
        world.lines.seek(0)
        world.ticks, world.most_ticks = 0, 1
        world.supervisor().run(TODAY)
        (page,) = [one for one in world.alarms() if "is still held by a halt" in one]
        assert "could not be read" not in page, (drop, page)
        if reads < drop:
            break
    assert drop > 3


def test_the_watchs_journal_waits_on_its_entries_and_lists_alone(world: World, capsys) -> None:
    """A blob the journal is read without, such as an owner's release, delays no check."""
    calls: list[str] = []

    def refused(call: str, key: str) -> bool:
        calls.append(key)
        return True

    _refusing(world, refused)
    made = world.supervisor()
    entry = journal_entry_key(ACCOUNT, 1)
    for key, once in (
        (release_key(ACCOUNT, "0" * 64), True),
        (caps_key(ACCOUNT), True),
        (checkpoint_key(ACCOUNT, 1000), True),
        (entry, False),
    ):
        calls.clear()
        with pytest.raises(StoreUnavailable):
            made._journal_reads().get(key)
        assert (len(calls) == 1) is once, key
    # A slow look names its first refused read, so a stale heartbeat has its cause in the journal.
    (line,) = capsys.readouterr().err.splitlines()
    assert line.startswith("ithildin-supervisor: ") and entry in line


def test_the_watch_itself_waits_on_its_entries_alone(world: World, capsys, monkeypatch) -> None:
    """The journal `run` watches with, rather than one the test asks the supervisor for."""
    world.opened()
    world.ran()
    watching: list[object] = []
    calls: list[str] = []
    late = Supervisor._late

    def noted(self, journal, plan, until):
        watching.append(journal._store)
        return late(self, journal, plan, until)

    def refused(call: str, key: str) -> bool:
        calls.append(key)
        return bool(watching) and key in (caps_key(ACCOUNT), missing)

    missing = journal_entry_key(ACCOUNT, 10**6)
    _refusing(world, refused)
    monkeypatch.setattr(Supervisor, "_late", noted)
    world.timer.at, world.most_ticks = OPEN, 1
    world.supervisor().run(TODAY)
    capsys.readouterr()
    for key, once in ((caps_key(ACCOUNT), True), (missing, False)):
        calls.clear()
        with pytest.raises(StoreUnavailable):
            watching[0].get(key)
        assert (calls.count(key) == 1) is once, key
    (line,) = capsys.readouterr().err.splitlines()
    assert line.startswith("ithildin-supervisor: ") and missing in line


# The hold after an unclean stop


def test_a_clean_previous_run_holds_nothing(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED
    assert world.held() == [] and world.pauses() == [] and world.alarms() == []


def test_a_first_run_holds_nothing(world: World) -> None:
    world.results()
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED
    assert world.held() == [] and world.alarms() == []


def _hold_key(day: date = YESTERDAY, strategy: str = CHAN) -> str:
    return strategy_halt_key(ACCOUNT, strategy, COMPONENT, CAUSE, DECIDED[day], 1)


def test_a_previous_run_with_no_stop_holds_every_strategy_and_journals_one_pause(
    world: World,
) -> None:
    order = planned(1, 4, at=AT)
    world.opened(order)
    for record in route("Filled", order):
        add(world.journal, record)
    world.ran(stopped=False)
    world.results()
    outcome = world.supervisor().run(TODAY)
    # The run still goes on to its stop, and the strategy sends nothing.
    assert outcome.code == EXIT_STOPPED, outcome.line
    halt = decode(world.blob(_hold_key()), StrategyHalt)
    assert (halt.strategy, halt.cause, halt.run) == (CHAN, CAUSE, YESTERDAY.isoformat())
    # The restart cap's drill picks the holds to clear by these words of the stored reason.
    assert halt.reason.startswith("2026-10-01 ended uncleanly")
    stops = Controls(world.store, ACCOUNT).strategy(CHAN, lambda call: call(), dict)
    assert stops is not None and "strategy off: strategy halt stands" in stops.reason
    (pause,) = world.pauses()
    assert (pause.deployment, pause.run, pause.since, pause.strategies) == (
        DEPLOYMENT,
        YESTERDAY.isoformat(),
        AT,
        (CHAN,),
    )
    (alarm,) = world.alarms()
    assert "2026-10-01 ended uncleanly: it stored no stop" in alarm
    assert COMPARE_STEP in alarm and "GLD" not in alarm
    assert "The operator clears it" in alarm
    (raised,) = world.raised()
    assert (raised.cause, raised.clears) == (
        f"supervisor.unclean-hold:{DEPLOYMENT}",
        Clears.OPERATOR,
    )


class _DropsPauses(FolderStore):
    """A folder that drops the first `drops` creates of one key, before or after each lands."""

    def __init__(self, root: Path, key: str, drops: int, lands: bool) -> None:
        super().__init__(root)
        self.key, self.drops, self.lands = key, drops, lands
        self.sent: list[bytes] = []

    def create(self, key: str, data: bytes, sha256: str) -> str:
        if key != self.key:
            return super().create(key, data, sha256)
        self.sent.append(data)
        if len(self.sent) > self.drops:
            return super().create(key, data, sha256)
        if self.lands and len(self.sent) == 1:
            super().create(key, data, sha256)
        raise StoreUnavailable(key, "no answer: ConnectionClosedError")


def _dropping_the_pause(world: World, drops: int, lands: bool = False) -> _DropsPauses:
    """Give `world` a store that drops the pause's write, whose clock moves at each pause."""
    seq = max(entry.seq for entry in Journal(world.store, ACCOUNT).read())
    store = _DropsPauses(world.root, journal_entry_key(ACCOUNT, seq + 1), drops, lands)

    def pause(seconds: float) -> None:
        world.timer.mono += seconds
        world.timer.at += timedelta(seconds=seconds)

    world.store = store
    world.storage = Storage(
        store,
        timer=world.timer,
        pause=pause,
        retry=Retry(timedelta(seconds=20), 0.5, 4.0),
        alerts=world.alerts,
        owner_step="nothing to do: a test",
    )
    return store


@pytest.mark.parametrize("lands", [False, True], ids=["never landed", "landed, answer lost"])
def test_a_dropped_write_of_the_pause_ends_as_one_with_none_dropped(
    world: World, lands: bool
) -> None:
    """#988: one closed connection to S3 at the pause ended the supervisor held."""
    world.opened()
    world.ran(stopped=False)
    world.results()
    store = _dropping_the_pause(world, drops=2, lands=lands)
    said: list[str] = []
    outcome = world.supervisor(say=said.append).run(TODAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    (pause,) = world.pauses()
    assert (pause.run, pause.strategies) == (YESTERDAY.isoformat(), (CHAN,))
    assert len(world.held()) == 1 and len(world.alarms()) == 1
    # The clock moved between the tries, and each still sent the bytes of the first.
    assert len(store.sent) == 3 and len(set(store.sent)) == 1
    # The one line the runbook has a person wait 90 seconds after, before a kill.
    (line,) = [one for one in said if "a write" in one]
    seq = int(store.key.rpartition("/")[2].removesuffix(".json"))
    assert line.startswith(f"S3 did not answer a write of entry {seq} of")
    assert "so it is tried again" in line


def test_a_pause_the_store_never_takes_ends_the_start_held_at_the_deadline(world: World) -> None:
    world.opened()
    world.ran(stopped=False)
    world.results()
    store = _dropping_the_pause(world, drops=10**6)
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_HELD and "could not finish" in outcome.line, outcome.line
    # The halt stands, so nothing is sent while the pause is owed.
    assert world.pauses() == [] and _hold_key().rpartition("/")[2] in world.held()
    assert len(store.sent) > 2 and 20 <= world.timer.mono <= 24


def test_a_live_hold_names_the_owner(world: World) -> None:
    world.opened()
    world.ran(stopped=False)
    world.results()
    world.supervisor(mode=Mode.LIVE).run(TODAY)
    # A live plan is a different plan, so the start ends there, after the hold.
    (alarm, *_) = world.alarms()
    assert "The owner clears it" in alarm and "operator" not in alarm
    assert world.raised()[0].clears is Clears.OWNER


def test_every_strategy_the_book_holds_is_held_with_the_tables(world: World) -> None:
    order = planned(1, 2, GLD, OTHER, at=AT)
    world.opened(order)
    for record in route("Filled", order):
        add(world.journal, record)
    world.ran(stopped=False)
    world.results()
    world.supervisor().run(TODAY)
    assert world.held(CHAN) and world.held(OTHER)
    (pause,) = world.pauses()
    assert pause.strategies == tuple(sorted((CHAN, OTHER)))


def _a_whole_book(world: World) -> list[OrderIntent]:
    """Yesterday's run stored no stop, with a position, a working order, a cancel sent and not
    settled, and an order in doubt, each order with a broker id of its own."""
    held, working, cancelling, doubtful = (planned(n, n + 3, at=AT) for n in (1, 2, 3, 4))
    world.opened(held, working, cancelling, doubtful)
    for state, order, broker in (
        ("Filled", held, "bk-41"),
        ("Acknowledged", working, "bk-42"),
        ("CancelSent", cancelling, "bk-43"),
        ("InDoubt", doubtful, "bk-44"),
    ):
        for record in route(state, order, broker=broker):
            add(world.journal, record)
    world.ran(stopped=False)
    world.results()
    world.timer.at = OPEN
    world.most_ticks = 1
    return [held, working, cancelling, doubtful]


def _names_no_book(page: str, orders: list[OrderIntent]) -> None:
    """`page` names no instrument, quantity, client order id or broker order id."""
    assert "GLD" not in page and "bk-4" not in page, page
    for order in orders:
        assert order.client_order_id not in page, page
    # No signed quantity, as the old lists wrote one, and no unsigned one either.
    assert not re.search(r"(?<!\d)[+-]\d", page), page
    for qty in ("4", "5", "6", "7"):
        assert not re.search(rf"\b{qty}\b", page), (qty, page)
    for old in ("Open positions", "Working orders", "Orders in doubt", "cancel sent and not"):
        assert old not in page, (old, page)


def test_the_hold_page_names_no_position_quantity_or_order(world: World) -> None:
    """#745: a page leaves the platform, so the hold's page sends the reader to the broker."""
    orders = _a_whole_book(world)
    world.supervisor().run(TODAY)
    (hold,) = [a for a in world.alarms() if "ended uncleanly" in a]
    _names_no_book(hold, orders)
    assert f"so {CHAN} stays held and sends no new order" in hold
    for step in (
        "Compare each position and working order at the broker's site with what "
        "`ithildin halt explain` lists",
        "confirm there each order with a cancel sent and each order in doubt",
        f"Before 19:50 UTC today, the cancel cutoff, cancel at the broker's site each working "
        f"order of {CHAN} that adds to a position, since nothing on the platform cancels it",
        "`ithildin halt explain` lists them with their broker ids",
        "The operator clears it, after confirming each position at the broker",
    ):
        assert step in hold, step
    # The cutoff is when the closing auction stops taking cancels, and nothing sends one then.
    assert "An order to cancel goes out" not in hold


def test_the_hold_page_after_the_cutoff_says_it_passed(world: World) -> None:
    """A start after the cancel cutoff gives no time to cancel by, since it has passed."""
    orders = _a_whole_book(world)
    world.timer.at = CLOSE - timedelta(minutes=9)
    world.supervisor().run(TODAY)
    (hold,) = [a for a in world.alarms() if "ended uncleanly" in a]
    _names_no_book(hold, orders)
    assert (
        f"Today's cancel cutoff passed at 19:50 UTC. Confirm at the broker's site that no "
        f"working order of {CHAN} rests into the next session, and cancel any that does, "
        "other than an order of a close after a broker's own trade. "
        "`ithildin halt explain` lists them with their broker ids"
    ) in hold
    assert "Before 19:50" not in hold


def test_the_hold_page_on_shadow_says_its_broker_has_no_site(world: World) -> None:
    orders = _a_whole_book(world)
    world.supervisor(mode=Mode.SHADOW).run(TODAY)
    (hold, *_) = [a for a in world.alarms() if "stays held" in a]
    _names_no_book(hold, orders)
    assert NO_SITE[0].upper() + NO_SITE[1:] in hold and COMPARE_STEP not in hold
    # Shadow has no site to cancel at, so the page gives no time to cancel by.
    assert "19:50" not in hold and "cancel cutoff" not in hold


def test_the_hold_page_on_a_day_with_no_session_cancels_before_the_next_opens() -> None:
    steps = book_steps(Mode.PAPER, CHAN, HOLIDAY, SESSIONS, OPEN)
    assert steps.startswith(COMPARE_STEP)
    assert (
        f"2026-11-26 has no session, so nothing trades today. Before the next session opens, "
        f"cancel at the broker's site each working order of {CHAN} that adds to a position"
    ) in steps


def test_a_working_adding_order_is_not_named_and_nothing_new_is_sent(world: World) -> None:
    order = planned(1, 6, at=AT)
    world.opened(order)
    for record in route("Acknowledged", order, broker="bk-7"):
        add(world.journal, record)
    world.ran(stopped=False)
    world.results()
    world.supervisor().run(TODAY)
    (alarm,) = world.alarms()
    assert order.client_order_id not in alarm and "bk-7" not in alarm
    assert COMPARE_STEP in alarm
    # The world starts 5 minutes after the close, so the page says the cutoff passed.
    assert "Today's cancel cutoff passed at 19:50 UTC" in alarm
    assert Controls(world.store, ACCOUNT).strategy(CHAN, lambda call: call(), dict) is not None


def test_a_cancel_left_by_an_earlier_session_halts_past_the_bound_and_dates_its_cutoff(
    world: World,
) -> None:
    order = planned(1, 3)
    world.opened(order)
    world.ran()
    for record in route("CancelSent", order):
        add(world.journal, record)
    _bound_passed(world)
    world.timer.at = OPEN
    world.most_ticks = 1
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_HALTED and order.client_order_id in outcome.line
    cutoff = SESSIONS.session(YESTERDAY).close - timedelta(minutes=10)
    # Dated, so a cutoff already past reads as past.
    assert f"The platform's cancel cutoff is {cutoff:%Y-%m-%d %H:%M} UTC" in outcome.line
    assert "On the broker's site, b1 to buy" in outcome.line


def test_a_cancel_sent_and_not_settled_is_not_named_on_the_hold_page(
    world: World,
) -> None:
    order = planned(1, 6, at=AT)
    world.opened(order)
    for record in route("CancelSent", order, broker="bk-7"):
        add(world.journal, record)
    world.ran(stopped=False)
    world.results()
    world.supervisor().run(TODAY)
    (held,) = [alarm for alarm in world.alarms() if "stays held" in alarm]
    assert order.client_order_id not in held and "bk-7" not in held
    assert "each order with a cancel sent" in held


def test_an_order_in_doubt_at_the_stop_is_not_named_on_the_hold_page(world: World) -> None:
    order = planned(1, 1, at=AT)
    world.opened(order)
    for record in route("InDoubt", order):
        add(world.journal, record)
    world.ran(stopped=False)
    world.timer.at = OPEN
    world.most_ticks = 1
    world.supervisor().run(TODAY)
    hold = next(a for a in world.alarms() if "ended uncleanly" in a)
    assert order.client_order_id not in hold and "each order in doubt" in hold


@pytest.mark.parametrize(
    ("stop", "why"),
    [
        (b"", "its stop is not this run's stop record"),
        (b"{not json", "its stop is not this run's stop record"),
        (
            encode(RunStop(RUN_RECORD_FORMAT, DEPLOYMENT, "2026-09-30", RELEASE, CLOSE)),
            "its stop is not this run's stop record",
        ),
    ],
    ids=["empty", "malformed", "another run's"],
)
def test_a_stop_that_is_not_the_runs_own_holds(world: World, stop: bytes, why: str) -> None:
    world.opened()
    world.ran(stopped=False)
    world.put(run_stop_key(DEPLOYMENT, YESTERDAY.isoformat()), stop)
    world.results()
    world.supervisor().run(TODAY)
    assert world.held() and why in world.alarms()[0]


@pytest.mark.parametrize("bundle", [None, "b" * 64])
def test_a_previous_run_with_no_journaled_decision_holds_from_its_plans_first(
    world: World, bundle: str | None
) -> None:
    # On shadow the send stage halts before it journals a decision, so none names the run.
    world.opened(decided=False)
    world.ran(stopped=False)
    if bundle is not None:
        ran = BundlePlan(**vars(_plan(YESTERDAY)) | {"format": 3, "bundle": bundle})
        world.put(plan_key(DEPLOYMENT, YESTERDAY.isoformat()), encode(ran))
    world.results()
    world.supervisor().run(TODAY)
    (pause,) = world.pauses()
    assert pause.since is None
    first = _plan(YESTERDAY).decisions[0].at
    assert world.blob(strategy_halt_key(ACCOUNT, CHAN, COMPONENT, CAUSE, first, 1)) is not None


def test_a_restart_after_an_unclean_stop_leaves_each_strategy_off(world: World) -> None:
    world.opened()
    world.ran(stopped=False)
    world.results()
    for _ in range(3):
        # Each start is on one boot, so each is a restart the host supervised.
        world.supervisor(boot="boot-a").run(TODAY)
    assert world.held() == [_hold_key().rpartition("/")[2]]
    assert len(world.pauses()) == 1
    assert Controls(world.store, ACCOUNT).strategy(CHAN, lambda call: call(), dict) is not None


def test_a_held_session_that_stops_cleanly_stays_held_at_its_next_start(world: World) -> None:
    world.opened()
    world.ran(stopped=False)
    world.results()
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED
    assert _stop_of(world) is not None
    tomorrow = date(2026, 10, 5)
    world.timer.at = SESSIONS.session(tomorrow).close + STOP_AFTER_CLOSE
    DECIDED.setdefault(tomorrow, to_utc(tomorrow, BeforeClose(20), SESSIONS))
    world.results(day=tomorrow)
    world.supervisor().run(tomorrow)
    # Nothing clears a hold but a person, so the halt stands and no second pause is written.
    assert world.held() == [_hold_key().rpartition("/")[2]] and len(world.pauses()) == 1


def test_a_crash_between_the_halts_and_the_pause_journals_one_pause_on_the_rerun(
    world: World,
) -> None:
    world.opened()
    world.ran(stopped=False)
    world.results()
    halt = StrategyHalt(RUN_RECORD_FORMAT, ACCOUNT, CHAN, CAUSE, "a crash", "2026-10-01", CLOSE)
    world.put(_hold_key(), encode(halt))
    world.supervisor().run(TODAY)
    world.supervisor().run(TODAY)
    assert len(world.pauses()) == 1
    # The halt that stood was kept as it was.
    assert decode(world.blob(_hold_key()), StrategyHalt).reason == "a crash"


def test_a_hold_a_person_cleared_stays_cleared(world: World) -> None:
    world.opened()
    world.ran(stopped=False)
    world.results()
    world.supervisor().run(TODAY)
    (world.root / _hold_key()).unlink()
    world.supervisor(boot="boot-a").run(TODAY)
    assert world.held() == [] and len(world.pauses()) == 1


def test_the_walk_back_passes_a_session_with_no_plan(world: World) -> None:
    world.opened()
    # The account opened on 2026-10-01, and today is two sessions later.
    world.ran(stopped=False)
    later = date(2026, 10, 5)
    world.timer.at = SESSIONS.session(later).close + STOP_AFTER_CLOSE
    DECIDED.setdefault(later, to_utc(later, BeforeClose(20), SESSIONS))
    world.results(day=later)
    world.supervisor().run(later)
    (pause,) = world.pauses()
    assert pause.run == YESTERDAY.isoformat()


def _changed_pages(world: World) -> list[str]:
    """The reason of each alarm that the machine running the run changed mid-session."""
    return [a.reason for a in world.raised() if a.cause.startswith("supervisor.machine-changed")]


def test_a_machine_changed_mid_session_pages_and_holds_nothing(world: World) -> None:
    """#742: a start on another boot mid-session pages, and no strategy is held."""
    world.opened()
    world.ran()
    world.results()
    run = TODAY.isoformat()
    record = SupervisorStart(RUN_RECORD_FORMAT, DEPLOYMENT, run, "boot-old", 1, RELEASE, OPEN)
    world.put(supervisor_start_key(DEPLOYMENT, run, "boot-old", 1), encode(record))
    world.put(plan_key(DEPLOYMENT, run), encode(_plan(TODAY)))
    # The same boot again is a restart the host supervised, which pages nothing.
    restart = World(world.root.with_name("restart"))
    restart.opened()
    restart.ran()
    restart.results()
    restart.put(supervisor_start_key(DEPLOYMENT, run, "boot-a", 1), encode(record))
    restart.put(plan_key(DEPLOYMENT, run), encode(_plan(TODAY)))
    restart.supervisor(boot="boot-a").run(TODAY)
    assert restart.held() == [] and restart.pauses() == [] and _changed_pages(restart) == []
    # Another boot, with none of this one's, is a machine that changed. It holds nothing.
    outcome = world.supervisor(boot="boot-new").run(TODAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    assert world.held() == [] and world.held(OTHER) == [] and world.pauses() == []
    (page,) = _changed_pages(world)
    assert f"the machine running {run} changed mid-session: it started on boot boot-old" in page
    assert "No strategy is held." in page
    # The steps lead the page, because the pager cuts a long page from its end.
    steps = [
        "Replacing or rebooting the VM emptied monitoring's withheld-ping state. So take the "
        "four reads in docs/halts-and-drills.md under `What each reason of a withheld ping asks`",
        "On a replaced VM, execution takes over a send stage the old VM claimed and never "
        "finished, sending no new order, once the host's list of ended VMs names the old VM. "
        "Until then each later decision waits behind that stage, and a strategy that is held "
        "sends nothing until its hold is cleared. After a reboot of the same VM, this boot takes "
        "over a stage the old boot claimed. Where every instance on a replaced VM came up "
        "halted, a page gives the step for what the old VM's stage left",
        "The long-wait page, execution.claim-wait-long, gives the kill switch's pull for a leg "
        "that may rest unhedged",
        "Confirm each position and working order at the broker's site",
    ]
    for step in steps:
        assert step in page, step
    # No step of the page cancels, so it gives no time to cancel by, and it names no book.
    assert "19:50" not in page and "An order to cancel" not in page
    assert "Open positions" not in page and "Working orders" not in page
    (raised,) = [a for a in world.raised() if a.cause.startswith("supervisor.machine-changed")]
    assert raised.cause == f"supervisor.machine-changed:{DEPLOYMENT}"
    # Nothing is held, so nobody clears anything.
    assert raised.clears is Clears.NOBODY


def test_a_machine_changed_on_an_empty_journal_pages_once_and_holds_nothing(
    world: World,
) -> None:
    """An account that has never traded pages as any other, and holds nothing."""
    world.results()
    run = TODAY.isoformat()
    world.put(plan_key(DEPLOYMENT, run), encode(_plan(TODAY)))
    _start_on(world, "boot-old")
    outcome = world.supervisor(boot="boot-new").run(TODAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    assert world.held() == [] and world.held(OTHER) == [] and world.pauses() == []
    assert not [a for a in world.raised() if a.cause.startswith("supervisor.hold-unfinished")]
    (page,) = _changed_pages(world)
    assert f"the machine running {run} changed mid-session: it started on boot boot-old" in page
    assert "Confirm each position and working order at the broker's site" in page
    assert "never traded" not in page and "Open positions" not in page


def test_a_machine_changed_page_names_no_position_quantity_or_order(world: World) -> None:
    """#745: the changed machine's page reads no book, so it names none of it."""
    orders = _a_whole_book(world)
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), encode(_plan(TODAY)))
    _start_on(world, "boot-old")
    world.supervisor(boot="boot-new").run(TODAY)
    (page,) = _changed_pages(world)
    _names_no_book(page, orders)
    assert "Confirm each position and working order at the broker's site" in page
    assert "19:50" not in page


def test_a_machine_changed_on_shadow_gives_no_step_at_a_broker(world: World) -> None:
    """Shadow's simulated broker has no site, so the page's step there is `NO_SITE`."""
    world.opened()
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), encode(_plan(TODAY)))
    _start_on(world, "boot-old")
    world.supervisor(mode=Mode.SHADOW, boot="boot-new").run(TODAY)
    (page,) = _changed_pages(world)
    assert NO_SITE[0].upper() + NO_SITE[1:] in page
    assert "Confirm each position" not in page


# -- #744: a second unplanned replacement in one session holds every strategy ------------


def _replaced_on(world: World, boot: str, launch: str | None, instance: str | None = None) -> None:
    """A start record of today's run on `boot`, naming its VM and why the VM was launched."""
    run = TODAY.isoformat()
    record = SupervisorStart(
        SUPERVISOR_START_FORMAT,
        DEPLOYMENT,
        run,
        boot,
        1,
        RELEASE,
        OPEN,
        instance=instance or _instance(boot),
        launch=launch,
    )
    world.put(supervisor_start_key(DEPLOYMENT, run, boot, 1), encode(record))


def _a_session_on(world: World) -> None:
    """An account that traded yesterday and stopped cleanly, with today's plan stored."""
    world.opened()
    world.ran()
    world.results()
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), encode(_plan(TODAY)))


def _own_record(world: World, boot: str) -> SupervisorStart:
    data = world.blob(supervisor_start_key(DEPLOYMENT, TODAY.isoformat(), boot, 1))
    assert data is not None
    return read_start(data)


def _today_held(world: World) -> list[str]:
    """Every strategy a halt of today's run holds, across both strategies."""
    return [s for s in (CHAN, OTHER) for name in world.held(s)]


def test_the_limit_is_one_unplanned_replacement_a_session() -> None:
    assert UNPLANNED_LIMIT == 1


def test_a_refresh_launch_pages_holds_nothing_and_counts_toward_no_limit(world: World) -> None:
    _a_session_on(world)
    _replaced_on(world, "boot-old", None)
    # An earlier replacement in the session was unplanned, and this one is a deploy.
    _replaced_on(world, "boot-mid", LAUNCH_UNPLANNED)
    outcome = world.supervisor(boot="boot-new").run(TODAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    assert _today_held(world) == [] and world.pauses() == []
    (page,) = _changed_pages(world)
    assert "An instance refresh, a deploy, launched it, so it counts toward no limit" in page
    assert "No strategy is held." in page
    record = _own_record(world, "boot-new")
    assert (record.format, record.instance, record.launch) == (
        SUPERVISOR_START_FORMAT,
        _instance("boot-new"),
        LAUNCH_REFRESH,
    )


@pytest.mark.parametrize(
    ("launch", "why"),
    [
        (Launch("i-0aaaaaaaaaaaaaaaa", "other"), "for a cause other than an instance refresh"),
        (Launch("i-0aaaaaaaaaaaaaaaa", "unread"), "could not read the group's scaling activities"),
        (Launch("i-0aaaaaaaaaaaaaaaa", "unfound"), "name no launch of it"),
        (Launch(None, "missing"), "no launch file was handed to the supervisor"),
        (Launch(None, "unreadable"), "its launch file could not be read"),
        (Launch("i-0aaaaaaaaaaaaaaaa", "sideways"), "a cause this release does not know"),
        (None, "this machine names no launch of its own"),
        # A refresh with no instance to check against earlier records is no deploy.
        (Launch(None, LAUNCH_REFRESH), "a cause this release does not know"),
    ],
)
def test_one_unplanned_replacement_pages_and_holds_nothing(
    world: World, launch: Launch | None, why: str
) -> None:
    _a_session_on(world)
    _replaced_on(world, "boot-old", None)
    outcome = world.supervisor(boot="boot-new", launch=launch).run(TODAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    assert _today_held(world) == [] and world.pauses() == []
    (page,) = _changed_pages(world)
    assert "It is no deploy" in page and why in page
    assert f"unplanned replacement 1 of the {UNPLANNED_LIMIT} a session takes" in page
    assert _own_record(world, "boot-new").launch == LAUNCH_UNPLANNED


def test_a_second_unplanned_replacement_holds_every_strategy(world: World) -> None:
    _a_session_on(world)
    _replaced_on(world, "boot-old", None)
    _replaced_on(world, "boot-mid", LAUNCH_UNPLANNED)
    outcome = world.supervisor(boot="boot-new", launch=Launch(_instance("x"), "other")).run(TODAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    assert world.held()
    (pause,) = world.pauses()
    assert pause.run == TODAY.isoformat() and pause.boots == ("boot-new",)
    (page,) = _changed_pages(world)
    assert f"unplanned replacement 2 this session, past the limit of {UNPLANNED_LIMIT}" in page
    assert "every strategy is held" in page and "supervisor.unclean-hold" in page
    hold = [a for a in world.raised() if a.cause.startswith("supervisor.unclean-hold")]
    assert hold, world.alarms()
    # The phone gets no reason, so its page must not say the opposite of the hold.
    (phone,) = _phone_pages(world, "supervisor.machine-changed")
    assert "whether this change held the strategies" in phone
    assert "No strategy is held" not in phone
    assert _own_record(world, "boot-new").launch == LAUNCH_UNPLANNED
    # A restart on the same boot, before the run's stop, holds no second time and pages no more.
    (world.root / run_stop_key(DEPLOYMENT, TODAY.isoformat())).unlink()
    before = len(world.raised())
    world.supervisor(boot="boot-new", launch=Launch(_instance("x"), "other")).run(TODAY)
    assert len(world.pauses()) == 1 and len(_changed_pages(world)) == 1
    assert not [a for a in world.raised()[before:] if a.cause.startswith("supervisor.unclean-hold")]


def test_earlier_refreshes_count_nothing_toward_the_limit(world: World) -> None:
    _a_session_on(world)
    _replaced_on(world, "boot-old", None)
    _replaced_on(world, "boot-a", LAUNCH_REFRESH)
    _replaced_on(world, "boot-b", LAUNCH_REFRESH)
    world.supervisor(boot="boot-new", launch=Launch(_instance("x"), "other")).run(TODAY)
    assert _today_held(world) == []
    (page,) = _changed_pages(world)
    assert "unplanned replacement 1 of the" in page


def test_a_refresh_past_two_unplanned_replacements_holds_nothing_more(world: World) -> None:
    """The limit counts unplanned replacements, so a deploy after them is no reason to hold."""
    _a_session_on(world)
    _replaced_on(world, "boot-old", None)
    _replaced_on(world, "boot-a", LAUNCH_UNPLANNED)
    _replaced_on(world, "boot-b", LAUNCH_UNPLANNED)
    world.supervisor(boot="boot-new").run(TODAY)
    assert world.pauses() == []
    (page,) = _changed_pages(world)
    assert "counts toward no limit" in page


def test_a_hold_past_the_limit_is_journaled_once_for_its_boot(world: World) -> None:
    """A start past the limit whose record was lost runs the hold again, and its pause covers it."""
    _a_session_on(world)
    _replaced_on(world, "boot-old", None)
    _replaced_on(world, "boot-mid", LAUNCH_UNPLANNED)
    launch = Launch(_instance("x"), "other")
    world.supervisor(boot="boot-new", launch=launch).run(TODAY)
    (world.root / supervisor_start_key(DEPLOYMENT, TODAY.isoformat(), "boot-new", 1)).unlink()
    (world.root / run_stop_key(DEPLOYMENT, TODAY.isoformat())).unlink()
    world.supervisor(boot="boot-new", launch=launch).run(TODAY)
    # The second start judged the change again, and the pause already covered its boot, so it
    # wrote no second halt and raised no second hold.
    assert len(_changed_pages(world)) == 2
    assert len(world.pauses()) == 1 and len(world.held()) == 1
    holds = [a for a in world.raised() if a.cause.startswith("supervisor.unclean-hold")]
    assert len(holds) == 1


def test_a_second_unplanned_replacement_on_a_journal_never_traded_holds_nothing(
    world: World,
) -> None:
    world.results()
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), encode(_plan(TODAY)))
    _replaced_on(world, "boot-old", LAUNCH_UNPLANNED)
    world.supervisor(boot="boot-new", launch=Launch(_instance("x"), "other")).run(TODAY)
    assert _today_held(world) == [] and world.pauses() == []
    (page,) = _changed_pages(world)
    assert "past the limit" in page and "the account has no journal entry" in page


def test_a_failed_read_counts_as_unplanned_and_a_second_one_holds(world: World) -> None:
    _a_session_on(world)
    _replaced_on(world, "boot-old", None)
    world.supervisor(boot="boot-b", launch=Launch(_instance("b"), "unread")).run(TODAY)
    assert _today_held(world) == []
    world.supervisor(boot="boot-c", launch=Launch(_instance("c"), "unread")).run(TODAY)
    assert world.held()


def test_a_plan_with_no_start_record_counts_as_unplanned(world: World) -> None:
    """A stored plan with no start record means the store lost one, which no launch explains."""
    _a_session_on(world)
    world.supervisor(boot="boot-b").run(TODAY)
    assert _today_held(world) == []
    (page,) = _changed_pages(world)
    assert "no start record names any machine, so the store lost one" in page
    assert _own_record(world, "boot-b").launch == LAUNCH_UNPLANNED
    # A refresh after it counts nothing, and another unplanned launch is the second.
    world.supervisor(boot="boot-c").run(TODAY)
    assert _today_held(world) == []
    world.supervisor(boot="boot-d", launch=Launch(_instance("d"), "other")).run(TODAY)
    assert world.held()


def test_a_reboot_of_a_vm_that_ran_the_run_is_unplanned_whatever_its_launch(
    world: World,
) -> None:
    """A rebooted VM keeps the launch it booted from first, so its instance gives it away."""
    _a_session_on(world)
    _replaced_on(world, "boot-old", None, instance="i-0aaaaaaaaaaaaaaaa")
    world.supervisor(boot="boot-new", launch=Launch("i-0aaaaaaaaaaaaaaaa", LAUNCH_REFRESH)).run(
        TODAY
    )
    (page,) = _changed_pages(world)
    assert "VM i-0aaaaaaaaaaaaaaaa ran this run on an earlier boot, so it rebooted" in page
    assert _own_record(world, "boot-new").launch == LAUNCH_UNPLANNED


def test_a_start_record_written_before_744_reads_and_counts_nothing(world: World) -> None:
    """The bytes a release before #744 wrote, with no instance and no launch key at all."""
    _a_session_on(world)
    run = TODAY.isoformat()
    for boot in ("boot-old", "boot-mid"):
        record = SupervisorStart(RUN_RECORD_FORMAT, DEPLOYMENT, run, boot, 1, RELEASE, OPEN)
        data = format_one(record)
        assert b"instance" not in data and b"launch" not in data
        assert read_start(data) == record
        world.put(supervisor_start_key(DEPLOYMENT, run, boot, 1), data)
    world.supervisor(boot="boot-new", launch=Launch(_instance("x"), "other")).run(TODAY)
    assert _today_held(world) == []
    old = read_start(world.blob(supervisor_start_key(DEPLOYMENT, TODAY.isoformat(), "boot-old", 1)))
    assert (old.format, old.instance, old.launch) == (RUN_RECORD_FORMAT, None, None)


def test_another_boots_record_that_cannot_be_read_holds_every_strategy(world: World) -> None:
    _a_session_on(world)
    world.put(supervisor_start_key(DEPLOYMENT, TODAY.isoformat(), "boot-old", 1), b"not a record")
    world.supervisor(boot="boot-new").run(TODAY)
    assert world.held()
    assert any(a.cause.startswith("supervisor.starts-unread") for a in world.raised()), (
        world.alarms()
    )


@pytest.mark.parametrize(
    "record",
    [
        # Format 1 naming a launch, a format this release does not know, and a launch word it
        # does not know: each would otherwise read as a boot that counts nothing.
        b'{"boot":"boot-old","count":1,"deployment":"%s","format":1,"instance":"i-0aaaaaaaaaaaaaaaa",'
        b'"launch":"unplanned","release":"%s","run":"%s","started_at":"%s"}',
        b'{"boot":"boot-old","count":1,"deployment":"%s","format":7,"instance":null,'
        b'"launch":null,"release":"%s","run":"%s","started_at":"%s"}',
        b'{"boot":"boot-old","count":1,"deployment":"%s","format":2,"instance":null,'
        b'"launch":"refreshed","release":"%s","run":"%s","started_at":"%s"}',
        # Format 2 with no instance and no launch keys, which only damage writes.
        b'{"boot":"boot-old","count":1,"deployment":"%s","format":2,'
        b'"release":"%s","run":"%s","started_at":"%s"}',
    ],
)
def test_a_start_record_of_no_form_this_reads_holds_every_strategy(
    world: World, record: bytes
) -> None:
    good = encode(
        SupervisorStart(
            SUPERVISOR_START_FORMAT, DEPLOYMENT, TODAY.isoformat(), "boot-old", 1, RELEASE, OPEN
        )
    )
    started = json.loads(good)["started_at"]
    data = record % (
        DEPLOYMENT.encode(),
        RELEASE.encode(),
        TODAY.isoformat().encode(),
        started.encode(),
    )
    with pytest.raises(CodecError):
        read_start(data)
    _a_session_on(world)
    world.put(supervisor_start_key(DEPLOYMENT, TODAY.isoformat(), "boot-old", 1), data)
    world.supervisor(boot="boot-new").run(TODAY)
    assert world.held()
    assert any(a.cause.startswith("supervisor.starts-unread") for a in world.raised())


@pytest.mark.parametrize(
    ("deployment", "run", "boot"),
    [
        (DEPLOYMENT, TODAY.isoformat(), "boot-x"),
        (DEPLOYMENT, (TODAY - timedelta(days=1)).isoformat(), "boot-old"),
        ("shadow", TODAY.isoformat(), "boot-old"),
    ],
    ids=["boot", "run", "deployment"],
)
def test_a_start_record_at_another_boots_key_holds_every_strategy(
    world: World, deployment: str, run: str, boot: str
) -> None:
    _a_session_on(world)
    record = SupervisorStart(
        SUPERVISOR_START_FORMAT,
        deployment,
        run,
        boot,
        1,
        RELEASE,
        OPEN,
        instance=_instance(boot),
        launch=LAUNCH_UNPLANNED,
    )
    world.put(supervisor_start_key(DEPLOYMENT, TODAY.isoformat(), "boot-old", 1), encode(record))
    world.supervisor(boot="boot-new").run(TODAY)
    assert world.held()
    assert any(a.cause.startswith("supervisor.starts-unread") for a in world.raised())


def _launch_pages(world: World) -> list[str]:
    """The reason of each alarm that a VM's launch could not be read."""
    return [a.reason for a in world.raised() if a.cause.startswith("supervisor.launch-unread")]


def _phone_pages(world: World, cause: str) -> list[str]:
    """The body each alarm of `cause` sends to the phone, which carries no reason."""
    from ithildinruntime.adapters.ntfy import page_of

    return [
        page_of("paper", "supervisor", a).body for a in world.raised() if a.cause.startswith(cause)
    ]


_FILE = (
    "the last run of the step that writes the supervisor's launch file. Its line on that file "
    "names the instance and word it wrote, and no such line means the VM's host script is older "
    "than the release"
)


@pytest.mark.parametrize(
    ("cause", "why", "step"),
    [
        ("unread", "could not read the group's scaling activities", "ReadWhyItsGroupLaunchedIt"),
        ("unfound", "name no launch of it", f"look for the launch of {_instance('boot-a')}"),
        ("missing", "no launch file was handed to the supervisor", _FILE),
        ("unreadable", "its launch file could not be read", _FILE),
        ("sideways", "a cause this release does not know", _FILE),
    ],
)
def test_a_launch_that_could_not_be_read_pages_once_a_boot(
    world: World, cause: str, why: str, step: str
) -> None:
    world.opened()
    world.ran()
    launch = Launch(_instance("boot-a"), cause)
    world.supervisor(boot="boot-a", launch=launch).run(TODAY)
    (page,) = _launch_pages(world)
    assert why in page and step in page
    # Only a failed read leaves its code in the settings step's log, and only it names the grant.
    assert ("ReadWhyItsGroupLaunchedIt" in page) == (cause == "unread")
    # The phone gets no reason, so its page sends the person to the reason and the VM's log.
    (phone,) = _phone_pages(world, "supervisor.launch-unread")
    assert "the alarm's reason" in phone and "sudo journalctl -u ithildin-settings" in phone
    # A restart on the same boot pages no more.
    (world.root / run_stop_key(DEPLOYMENT, TODAY.isoformat())).unlink(missing_ok=True)
    world.supervisor(boot="boot-a", launch=launch).run(TODAY)
    assert len(_launch_pages(world)) == 1


@pytest.mark.parametrize("launch", [None, Launch("i-0aaaaaaaaaaaaaaaa", "other")])
def test_a_launch_read_or_handed_none_pages_nothing(world: World, launch: Launch | None) -> None:
    world.opened()
    world.ran()
    world.supervisor(boot="boot-a", launch=launch).run(TODAY)
    assert _launch_pages(world) == []


@pytest.mark.parametrize(
    ("text", "launch"),
    [
        ("i-0123456789abcdef0\nrefresh\n", Launch("i-0123456789abcdef0", LAUNCH_REFRESH)),
        ("i-0123456789abcdef0\nother\n", Launch("i-0123456789abcdef0", "other")),
        ("i-0123456789abcdef0\nrefresh", Launch(None, "unreadable")),
        ("i-0123456789abcdef0\nrefresh\nmore\n", Launch(None, "unreadable")),
        ("i-0123456789abcdef0\nrefresh\nmore", Launch(None, "unreadable")),
        # EC2's ids are 8 or 17 hex digits, so one shorter or longer is no id.
        ("i-0123456\nrefresh\n", Launch(None, "unreadable")),
        ("i-01234567\nrefresh\n", Launch("i-01234567", LAUNCH_REFRESH)),
        ("i-0123456789abcdef01\nrefresh\n", Launch(None, "unreadable")),
        ("i-0; touch x\nrefresh\n", Launch(None, "unreadable")),
        ("", Launch(None, "unreadable")),
    ],
)
def test_the_launch_file_reads_only_in_its_own_form(
    tmp_path: Path, text: str, launch: Launch
) -> None:
    path = tmp_path / "launch"
    path.write_text(text)
    assert read_launch(path) == launch


def test_a_missing_or_unreadable_launch_file_reads_as_unplanned(tmp_path: Path) -> None:
    assert read_launch(tmp_path / "none") == Launch(None, "missing")
    (tmp_path / "bytes").write_bytes(b"\xff\xfe")
    assert read_launch(tmp_path / "bytes") == Launch(None, "unreadable")


def test_a_journal_that_cannot_be_read_holds_every_strategy_and_starts_nothing(
    world: World,
) -> None:
    world.opened()
    world.ran()
    world.put(journal_entry_key(ACCOUNT, 4), b"not an entry")
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_HELD, outcome.line
    held = strategy_halt_key(ACCOUNT, CHAN, COMPONENT, CAUSE, OPEN, 1)
    assert world.blob(held) is not None
    assert world.blob(plan_key(DEPLOYMENT, TODAY.isoformat())) is None
    assert not (world.root / "local" / "release").exists()
    (alarm,) = world.alarms()
    assert "could not finish" in alarm and "no worker starts" in alarm


def test_the_pause_record_reads_back_and_moves_nothing_in_the_book(world: World) -> None:
    world.opened()
    before = world.journal.view().book
    pause = PauseEntry(DEPLOYMENT, "2026-10-01", AT, (CHAN,), "a test", (), True)
    _, view = world.journal.record(world.journal.view(), pause, AT)
    _, view = world.journal.record(view, pause, AT)
    after = Journal(world.store, ACCOUNT).view()
    assert after.book.positions_by_strategy == before.positions_by_strategy
    assert after.book.cash == before.cash
    # A second pause of one run is kept beside the first, and halts nothing.
    assert list(after.pauses) == [4, 5]


# What a person reads after each way a start ends


def test_a_plan_that_cannot_be_stored_alarms(world: World) -> None:
    world.opened()
    world.ran()
    other = Plan(2, DEPLOYMENT, TODAY.isoformat(), Mode.PAPER, "sha256:other", (), ())
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), encode(other))
    # The start that stored that plan, on this boot, recorded itself.
    _start_on(world, "boot-a")
    world.supervisor().run(TODAY)
    (alarm,) = world.alarms()
    assert "could not store the plan of 2026-10-02" in alarm and "sha256:other" in alarm
    assert "Otherwise start the supervisor's unit again once the store answers" in alarm


def test_a_hold_a_failed_check_left_is_named_at_a_later_clean_start(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    bad = journal_entry_key(ACCOUNT, 4)
    world.put(bad, b"not an entry")
    assert world.supervisor().run(TODAY).code == EXIT_HELD
    (world.root / bad).unlink()
    world.lines.truncate(0)
    world.lines.seek(0)
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED
    (alarm,) = world.alarms()
    assert f"{CHAN} is still held by a halt no clear has released" in alarm
    # The command names the account and each halt's id, so a person can run it as written.
    command = f"`ithildin halt clear --account {ACCOUNT} <id> --reason <why>` for each halt"
    assert re.search(
        rf"{re.escape(command)}, the first standing of each strategy being "
        rf"{CHAN}/supervisor-[a-z_]+-[0-9]{{8}}T[0-9]{{6}}Z-1(?![.\w])",
        alarm,
    ), alarm


def test_a_retired_halt_is_named_at_a_start_with_no_command_to_clear_it(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    key = strategy_halt_key(ACCOUNT, CHAN, "supervisor", "retired", DECIDED[TODAY], 1)
    world.put(key, b"{}")
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED
    (alarm,) = world.alarms()
    assert f"{CHAN} is still held by a halt no clear has released" in alarm
    assert f"{CHAN}/supervisor-retired-" in alarm and "newer registration" in alarm
    assert "is retired, which `ithildin halt clear` refuses" in alarm
    assert "for each halt" not in alarm


def test_a_retired_halt_beside_another_strategys_keeps_the_others_command(world: World) -> None:
    world.opened()
    world.ran()
    both = {CHAN: (BeforeClose(20),), OTHER: (BeforeClose(20),)}
    folder = world.root / "strategies"
    folder.mkdir()
    for strategy in both:
        shutil.copyfile(STRATEGIES / f"{CHAN}.toml", folder / f"{strategy}.toml")
    table = deployment_table(Deployment(DEPLOYMENT, ACCOUNT, both), folder)
    for strategy, cause in ((CHAN, "retired"), (OTHER, "unclean_shutdown")):
        key = strategy_halt_key(ACCOUNT, strategy, "supervisor", cause, DECIDED[TODAY], 1)
        world.put(key, b"{}")
    world.supervisor(table=table, schedules=both).run(TODAY)
    (alarm,) = [one for one in world.alarms() if "is still held by a halt" in one]
    command, _, refused = alarm.partition(" for each halt")
    assert f"--account {ACCOUNT} <id> --reason <why>`" in command
    assert f"{OTHER}/supervisor-unclean_shutdown-" in refused and "is retired" in refused


def test_a_retired_halt_the_supervisor_cleared_names_the_owners_command(world: World) -> None:
    """The caps ask for the owner's release, which that clear does not name."""
    from ithildinruntime.journal import ClearEntry

    world.opened()
    world.ran()
    world.results()
    key = strategy_halt_key(ACCOUNT, CHAN, "supervisor", "retired", DECIDED[TODAY], 1)
    world.put(key, b"{}")
    firing = f"{CHAN}/{key.rsplit('/', 1)[1].removesuffix('.json')}"
    add(world.journal, ClearEntry(firing, None, "a newer sample opened", BY))
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED
    (alarm,) = world.alarms()
    assert "ithildin halt clear" in alarm and firing in alarm and "is retired" not in alarm


def test_a_hold_check_that_fails_mid_session_says_the_workers_run_on(world: World) -> None:
    world.opened()
    world.ran()
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), encode(_plan(TODAY)))
    # This machine released its workers into today's run before.
    (world.root / "local").mkdir(parents=True)
    (world.root / "local" / "release").write_text(f"{RELEASE}\n{TODAY}\nboot-a\n")
    _start_on(world, "boot-a")
    world.put(journal_entry_key(ACCOUNT, 4), b"not an entry")
    assert world.supervisor().run(TODAY).code == EXIT_HELD
    (alarm,) = world.alarms()
    assert "the workers run today's plan and no supervisor watches it" in alarm
    assert "no worker starts" not in alarm and "stays held" in alarm
    assert "No halt of" not in alarm, "every strategy was held, so none is named as free"


def test_a_release_file_of_yesterdays_run_on_this_boot_released_nothing_today(
    world: World,
) -> None:
    world.opened()
    world.ran()
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), encode(_plan(TODAY)))
    (world.root / "local").mkdir(parents=True)
    (world.root / "local" / "release").write_text(f"{RELEASE}\n{YESTERDAY}\nboot-a\n")
    world.put(journal_entry_key(ACCOUNT, 4), b"not an entry")
    assert world.supervisor().run(TODAY).code == EXIT_HELD
    (alarm,) = world.alarms()
    assert "no worker starts" in alarm


def test_a_hold_check_that_fails_before_this_machine_released_says_none_starts(
    world: World,
) -> None:
    world.opened()
    world.ran()
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), encode(_plan(TODAY)))
    # A release file of another boot, such as one left from before a reboot, released none.
    (world.root / "local").mkdir(parents=True)
    (world.root / "local" / "release").write_text(f"{RELEASE}\n{TODAY}\nboot-old\n")
    world.put(journal_entry_key(ACCOUNT, 4), b"not an entry")
    assert world.supervisor().run(TODAY).code == EXIT_HELD
    (alarm,) = world.alarms()
    assert "no worker starts" in alarm


def test_a_hold_check_that_stores_no_halt_says_nothing_is_held(world: World) -> None:
    world.opened()
    world.ran()
    world.put(journal_entry_key(ACCOUNT, 4), b"not an entry")
    _refusing(world, lambda call, key: call == "create" and "/halts/" in key)
    assert world.supervisor().run(TODAY).code == EXIT_HELD
    (alarm,) = [a for a in world.alarms() if "unclean stop" in a]
    assert "stored no halt of its own, so it holds no strategy" in alarm
    assert "A halt written earlier may still stand" in alarm
    assert "Pull the kill switch" in alarm and "stays held" not in alarm
    # #533: the pull goes under its own entry, which the owner clears once a hold check finishes.
    assert f"`ithildin switch pull --account {ACCOUNT} --name hold-unfinished`" in alarm
    assert "clear that entry once a later start's hold check finishes" in alarm


def test_a_first_run_says_so_in_a_line(world: World) -> None:
    said: list[str] = []
    world.results()
    world.supervisor(say=said.append).run(TODAY)
    assert said == [
        f"{DEPLOYMENT}: account {ACCOUNT} has no journal entry, so this first run holds nothing"
    ]


def test_a_halted_runs_alarm_says_what_to_do_and_who_clears_it(world: World) -> None:
    world.opened()
    world.ran()
    _doubtful(world, DECIDED[TODAY])
    world.timer.at = _deadline(DECIDED[TODAY]) + timedelta(seconds=1)
    world.supervisor().run(TODAY)
    (alarm,) = world.alarms()
    assert "Settle at the broker each order this names that its site shows" in alarm
    assert "Where that settles it, `ithildin halt clear` resumes each strategy, for an" in alarm
    assert "order given up only after the step the page of an order given up as lost names" in alarm
    assert "no step at the broker" not in alarm
    assert "confirm the account's positions there" in alarm
    assert "Once the halt is stored, the next session's start holds every strategy" in alarm
    # Execution's start in a later session looks each order up, and may give it up.
    said = "Execution's start in the next trading session looks each order up, and gives up one"
    assert f"{said} the broker never showed." in alarm
    assert "The operator clears it" in alarm
    (raised,) = world.raised()
    assert (raised.cause, raised.clears) == (f"supervisor.run-halted:{DEPLOYMENT}", Clears.OPERATOR)


def test_a_stall_alarm_says_a_later_restart_can_still_store_the_stop(world: World) -> None:
    world.opened()
    world.ran()
    world.results(stages=BUT_SEND)
    world.timer.at = CLOSE
    world.supervisor().run(TODAY)
    (alarm,) = world.alarms()
    assert (
        "unless every missing result and record lands, every blob a stored halt names is "
        "stored, and a person starts the supervisor's unit again on this boot before midnight in "
        "New York on the run's day, which stores the stop" in alarm
    )
    assert world.raised()[0].clears is Clears.OPERATOR


def _stalled_then_landed(world: World) -> None:
    """Friday 2026-10-02's run stalls on a missing result, which then lands."""
    world.opened()
    world.ran()
    world.results(stages=BUT_SEND)
    world.timer.at = CLOSE
    assert world.supervisor().run(TODAY).code == EXIT_STALLED
    world.results()


def test_a_restart_on_the_runs_own_new_york_day_stores_its_stop(world: World) -> None:
    from zoneinfo import ZoneInfo

    from ithildinruntime.runtime.entry import trading_day

    _stalled_then_landed(world)
    world.timer.at = datetime(2026, 10, 2, 23, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(
        UTC
    )
    outcome = world.supervisor().run(trading_day(world.timer.now()))
    assert outcome.code == EXIT_STOPPED, outcome.line
    assert _stop_of(world) is not None
    assert world.held() == []


def test_a_restart_on_another_boot_stores_the_stop_and_pages_that_the_machine_changed(
    world: World,
) -> None:
    from zoneinfo import ZoneInfo

    from ithildinruntime.runtime.entry import trading_day

    _stalled_then_landed(world)
    world.timer.at = datetime(2026, 10, 2, 23, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(
        UTC
    )
    world.supervisor(boot="boot-b").run(trading_day(world.timer.now()))
    assert _stop_of(world) is not None
    assert world.held() == [] and world.pauses() == []
    (page,) = _changed_pages(world)
    assert "changed mid-session: it started on boot boot-a" in page


def test_another_boot_starts_the_supervisor_first_then_again_once_the_result_lands(
    world: World,
) -> None:
    """The order the runbook gives after a reboot: the supervisor's first start on the new
    boot pages that the machine changed, holds nothing, writes the release file that starts
    monitoring, and stalls at once. A second start on that boot, once the result lands,
    stores the stop and pages no more."""
    from zoneinfo import ZoneInfo

    from ithildinruntime.runtime.entry import trading_day

    world.opened()
    world.ran()
    world.results(stages=BUT_SEND)
    world.timer.at = CLOSE
    assert world.supervisor().run(TODAY).code == EXIT_STALLED
    world.timer.at = datetime(2026, 10, 2, 23, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(
        UTC
    )
    day = trading_day(world.timer.now())
    first = world.supervisor(boot="boot-b").run(day)
    assert first.code == EXIT_STALLED, first.line
    assert (world.root / "local" / "release").read_text() == f"{RELEASE}\n{TODAY}\nboot-b\n"
    assert world.held() == [] and world.pauses() == []
    assert len(_changed_pages(world)) == 1
    assert _stop_of(world) is None
    # The result lands, as monitoring's does once the path unit has started it.
    world.results()
    second = world.supervisor(boot="boot-b").run(day)
    assert second.code == EXIT_STOPPED, second.line
    assert _stop_of(world) is not None
    assert world.held() == [] and world.pauses() == []
    assert len(_changed_pages(world)) == 1, "a restart on the new boot pages no more"


def test_a_stall_alarm_after_a_hold_says_every_strategy_is_already_held(world: World) -> None:
    world.opened()
    world.ran(stopped=False)
    world.results(stages=BUT_SEND)
    world.timer.at = CLOSE
    world.supervisor().run(TODAY)
    assert world.held() != []
    (stall,) = [a for a in world.alarms() if "ends with no stop" in a]
    assert stall.endswith(
        "so the supervisor ends with no stop. Each strategy this start's alarms name as held "
        "stays held while a halt no clear has released is there. Once every missing result and "
        "record lands, and every blob a stored halt names is stored, a person who starts the "
        "supervisor's unit again on this boot before midnight in New York on the run's day "
        "still stores the stop, or the run's halt where "
        "one is owed, and "
        "otherwise the next session's start holds every strategy"
    )
    assert "unless" not in stall


def test_a_second_stall_on_the_new_boot_says_the_standing_halts_stay(world: World) -> None:
    """A later start finds no new unclean stop, yet the first start's halts still stand, so
    its stall alarm makes no promise either."""
    world.opened()
    world.ran(stopped=False)
    world.results(stages=BUT_SEND)
    world.timer.at = CLOSE
    world.supervisor().run(TODAY)
    held, pauses = world.held(), world.pauses()
    assert held != [] and len(pauses) == 1
    assert world.supervisor().run(TODAY).code == EXIT_STALLED
    alarms = world.alarms()
    assert "chan_bollinger is still held by a halt no clear has released" in alarms[-2]
    assert "Each strategy this start's alarms name as held stays held" in alarms[-1]
    assert "unless" not in alarms[-1]
    # The repeated start is safe: it adds no halt and no pause, and stores no stop.
    assert (world.held(), world.pauses(), _stop_of(world)) == (held, pauses, None)
    world.results()
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED
    assert _stop_of(world) is not None and world.held() == held


def test_a_restart_after_midnight_on_a_weekend_starts_no_run_and_stores_no_stop(
    world: World,
) -> None:
    from zoneinfo import ZoneInfo

    from ithildinruntime.runtime.entry import trading_day

    _stalled_then_landed(world)
    # 00:30 on Saturday in New York is before Monday's session, and the start names Saturday.
    world.timer.at = datetime(2026, 10, 3, 0, 30, tzinfo=ZoneInfo("America/New_York")).astimezone(
        UTC
    )
    outcome = world.supervisor().run(trading_day(world.timer.now()))
    assert outcome.code == EXIT_STOPPED and "no run starts" in outcome.line, outcome.line
    assert _stop_of(world) is None


def test_a_stop_asked_before_the_runs_stop_ends_with_its_own_code(world: World) -> None:
    world.opened()
    world.ran()
    world.timer.at = OPEN
    world.most_ticks = 1
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_ASKED and "asked to stop before" in outcome.line
    assert _stop_of(world) is None
    (alarm,) = world.alarms()
    assert "asked to stop before 2026-10-02's stop was stored" in alarm
    assert "If its unit shows stopped, start the supervisor's unit again" in alarm


# A pause covers only what it names


def _start_on(world: World, boot: str, count: int = 1, day: date = TODAY) -> None:
    run = day.isoformat()
    record = SupervisorStart(RUN_RECORD_FORMAT, DEPLOYMENT, run, boot, count, RELEASE, OPEN)
    world.put(supervisor_start_key(DEPLOYMENT, run, boot, count), encode(record))


def _clear(world: World) -> None:
    for strategy in (CHAN, OTHER):
        folder = world.root / strategy_halts_prefix(ACCOUNT, strategy)
        for path in folder.glob("*.json") if folder.exists() else ():
            path.unlink()


def test_a_second_machine_change_pages_again_and_holds_nothing(world: World) -> None:
    world.opened()
    world.ran()
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), encode(_plan(TODAY)))
    _start_on(world, "boot-a")
    world.timer.at = OPEN
    world.most_ticks = 1
    # B finds A's record and pages. Then B goes too, and C starts on a third boot.
    world.supervisor(boot="boot-b").run(TODAY)
    world.supervisor(boot="boot-c").run(TODAY)
    first, second = _changed_pages(world)
    assert "it started on boot boot-a, and this start is on another" in first
    assert "it started on boot boot-a, boot-b, and this start is on another" in second
    assert world.held() == [] and world.pauses() == []


def test_a_run_paused_in_its_session_that_then_ends_uncleanly_holds_at_the_next(
    world: World,
) -> None:
    world.opened()
    world.ran(stopped=False)
    _start_on(world, "boot-a", day=YESTERDAY)
    # Yesterday's run was paused mid-session, as a release before #742 paused a lost machine,
    # and the hold cleared. Such a pause still reads.
    from ithildinruntime.journal import PauseEntry as Pause

    mid = Pause(DEPLOYMENT, YESTERDAY.isoformat(), AT, (CHAN,), "lost", ("boot-a",), False)
    world.journal.record(world.journal.view(), mid, AT)
    world.results()
    world.supervisor().run(TODAY)
    pauses = world.pauses()
    assert [(p.run, p.ended) for p in pauses] == [
        (YESTERDAY.isoformat(), False),
        (YESTERDAY.isoformat(), True),
    ]
    assert world.held()
    # Each pause's halts sit at keys of their own, so a cleared first one is never reused.
    second = strategy_halt_key(ACCOUNT, CHAN, COMPONENT, CAUSE, AT, 2)
    assert world.blob(second) is not None


def test_an_error_nobody_foresaw_in_the_hold_check_holds(world: World, monkeypatch) -> None:
    world.opened()
    world.ran()

    def broken(self):
        raise RuntimeError("a bug")

    monkeypatch.setattr(Journal, "view", broken)
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_HELD and "RuntimeError: a bug" in outcome.line
    assert world.blob(strategy_halt_key(ACCOUNT, CHAN, COMPONENT, CAUSE, OPEN, 1)) is not None


def test_a_stray_start_record_key_reads_as_unreadable_records_and_holds(world: World) -> None:
    world.opened()
    world.ran()
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), encode(_plan(TODAY)))
    world.put(f"runs/{DEPLOYMENT}/{TODAY}/starts/boot-a/notes.json", b"{}")
    world.timer.at = OPEN
    world.most_ticks = 1
    world.supervisor().run(TODAY)
    assert world.held()
    assert any("start records of 2026-10-02 could not be read" in a for a in world.alarms())
    (unread,) = [a for a in world.raised() if a.cause.startswith("supervisor.starts-unread")]
    assert unread.clears is Clears.OPERATOR, "it holds, so on paper the operator clears it"
    # A failed read holds instead, so it pages no changed machine.
    assert _changed_pages(world) == []


def test_a_deadline_that_cannot_be_computed_halts_the_run(world: World, monkeypatch) -> None:
    from ithildinruntime.runtime import supervisor as module

    world.opened()
    world.ran()
    _doubtful(world, DECIDED[TODAY])
    world.timer.at = OPEN

    def broken(*args, **kwargs):
        raise module.Halt("the session table ends")

    monkeypatch.setattr(module, "past_deadline", broken)
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_HALTED and "the session table ends" in outcome.line
    assert world.blob(run_halt_key(DEPLOYMENT, TODAY.isoformat())) is not None


def test_the_release_file_is_never_written_through_a_planted_link(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    target = world.root.parent / "elsewhere"
    target.write_text("untouched\n")
    local = world.root / "local"
    local.mkdir(parents=True)
    (local / "release.partial").symlink_to(target)
    world.supervisor().run(TODAY)
    assert target.read_text() == "untouched\n"
    assert (local / "release").read_text() == f"{RELEASE}\n{TODAY}\nboot-a\n"
    assert not (local / "release").is_symlink()


def test_the_deadlines_are_the_values_the_issues_wrote() -> None:
    # #147 item 6 as #580 shortened it, and the two margins past the close #200's plan wrote.
    assert IN_DOUBT_LIMIT == timedelta(minutes=5)
    # #578's ruling of 2026-12-08: a day order's window is 5 minutes.
    assert DAY_ORDER_WINDOW == timedelta(minutes=5)
    # #149's ruling of 2026-11-29, which #513 measures against Alpaca.
    assert CANCEL_LIMIT == timedelta(minutes=2)
    assert STOP_AFTER_CLOSE == timedelta(minutes=5)
    assert STALL_AFTER_CLOSE == timedelta(minutes=60)


# The walk back and the machine that changed, each condition on its own


def _opened_on(world: World, at: datetime) -> None:
    """An account opened at `at`, with no decision journaled."""
    world.journal.record(world.journal.view(), opening(), at)


def test_an_unclean_run_behind_a_clean_one_is_not_reached(world: World) -> None:
    # Opened well before, so only the clean run, and not the opening, ends the walk.
    _opened_on(world, datetime(2026, 9, 25, 19, 40, tzinfo=UTC))
    world.ran(day=date(2026, 9, 29), stopped=False)
    world.ran(day=YESTERDAY)
    world.results()
    world.supervisor().run(TODAY)
    assert world.held() == [] and world.pauses() == []


def test_an_unclean_run_behind_one_whose_end_a_pause_covers_is_not_reached(world: World) -> None:
    _opened_on(world, datetime(2026, 9, 25, 19, 40, tzinfo=UTC))
    world.ran(day=date(2026, 9, 29), stopped=False)
    world.ran(stopped=False)
    end = PauseEntry(DEPLOYMENT, YESTERDAY.isoformat(), AT, (CHAN,), "ended", (), True)
    world.journal.record(world.journal.view(), end, AT)
    world.results()
    world.supervisor().run(TODAY)
    assert len(world.pauses()) == 1 and world.held() == []


def test_a_run_before_the_accounts_opening_is_not_reached(world: World) -> None:
    # The account opened at 2026-10-01's decision, which ran no plan, and a plan of the
    # session before it stored no stop.
    world.opened()
    world.put(plan_key(DEPLOYMENT, "2026-09-30"), encode(_plan(date(2026, 9, 30))))
    world.results()
    world.supervisor().run(TODAY)
    assert world.held() == []


def test_a_start_on_this_boot_beside_another_boots_is_a_supervised_restart(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), encode(_plan(TODAY)))
    _start_on(world, "boot-old")
    _start_on(world, "boot-a")
    world.supervisor(boot="boot-a").run(TODAY)
    assert world.held() == [] and world.pauses() == []


def test_another_boots_start_with_no_plan_stored_pages_nothing(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    _start_on(world, "boot-old")
    world.supervisor(boot="boot-new").run(TODAY)
    assert world.held() == [] and world.pauses() == [] and _changed_pages(world) == []


@pytest.mark.parametrize("other_boot", [False, True])
def test_a_vm_its_hours_started_before_the_run_counts_toward_nothing(
    world: World, other_boot: bool
) -> None:
    """A VM's hours start a new machine each morning, which no instance refresh launched.

    The day's plan is not stored yet, so no run changed machine. So it pages nothing, holds
    nothing and leaves the session's one unplanned replacement unspent, a second machine
    before the plan included, such as one that took over from a start that failed.
    """
    world.opened()
    world.ran()
    world.results()
    if other_boot:
        _start_on(world, "boot-old")
    launch = Launch(_instance("x"), "other")
    world.supervisor(boot="boot-new", launch=launch).run(TODAY)
    assert world.held() == [] and world.pauses() == [] and _changed_pages(world) == []
    assert replaced(Starts(False, ("boot-old",), False, launch=launch)) is None


def test_the_halt_names_the_runs_last_journaled_decision(world: World) -> None:
    world.opened()
    later = AT + timedelta(minutes=1)
    add(world.journal, read(later))
    add(world.journal, decision(at=later, read=4))
    other = decision(at=AT + timedelta(minutes=2), read=4)
    add(world.journal, dataclasses.replace(other, run="2026-09-29"))
    world.ran(stopped=False)
    world.results()
    world.supervisor().run(TODAY)
    (pause,) = world.pauses()
    assert pause.since == later
    assert world.blob(strategy_halt_key(ACCOUNT, CHAN, COMPONENT, CAUSE, later, 1)) is not None


def test_unreadable_start_records_with_no_journaled_decision_hold_from_the_plans_first(
    world: World,
) -> None:
    world.opened(decided=False)
    world.ran()
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), encode(_plan(TODAY)))
    _refusing(world, lambda call, key: call == "list" and "/starts/" in key)
    world.timer.at = OPEN
    world.most_ticks = 1
    world.supervisor().run(TODAY)
    (pause,) = world.pauses()
    assert pause.since is None and pause.boots[0].startswith("unknown-")
    assert "the start records of 2026-10-02 could not be read" in pause.reason


@pytest.mark.parametrize("state", ["Intended", "Acknowledged", "InDoubt"])
def test_a_working_or_doubtful_order_of_a_strategy_the_table_lacks_is_held(
    world: World, state: str
) -> None:
    order = planned(1, 2, GLD, OTHER, at=AT)
    world.opened(order)
    for record in route(state, order):
        add(world.journal, record)
    world.ran(stopped=False)
    world.timer.at = OPEN
    world.most_ticks = 1
    world.supervisor().run(TODAY)
    assert world.held(OTHER)
    (pause,) = world.pauses()
    assert OTHER in pause.strategies


# Store faults on the supervisor's path


class Refusing(FolderStore):
    """A folder that refuses each call on one key, as S3 not answering does."""

    def __init__(self, root: Path, refused: Callable[[str, str], bool]) -> None:
        super().__init__(root)
        self.refused = refused

    def get(self, key: str) -> bytes:
        if self.refused("get", key):
            raise StoreUnavailable(key, "503: no answer")
        return super().get(key)

    def create(self, key: str, data: bytes, sha256: str) -> str:
        if self.refused("create", key):
            raise StoreUnavailable(key, "503: no answer")
        return super().create(key, data, sha256)

    def list(self, prefix: str, after: str | None):
        if self.refused("list", prefix):
            raise StoreUnavailable(prefix, "503: no answer")
        return super().list(prefix, after)


def _refusing(world: World, refused: Callable[[str, str], bool]) -> None:
    world.store = Refusing(world.root, refused)
    # The retries' deadline runs on the machine's clock, since the test's moves only on a wait.
    world.storage = Storage(
        world.store,
        timer=SystemTimer(),
        pause=lambda seconds: None,
        retry=Retry(timedelta(seconds=1), 0.01, 0.01),
        alerts=world.alerts,
        owner_step="nothing to do: a test",
    )


def test_a_start_runs_the_outcome_match_before_it_releases_any_worker(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    seen: list[bool] = []
    world.on_tick = lambda w: seen.append(
        bool(w.store.list(match_prefix(DEPLOYMENT, "2026-10-02"), None))
    )
    release = world.root / "local" / "release"
    real = Supervisor._write_release_file

    def written(self, release_name: str, run: str) -> None:
        # The start's own record is stored before the release file names a worker's release.
        seen.append(bool(world.store.list(match_prefix(DEPLOYMENT, run), None)))
        real(self, release_name, run)

    Supervisor._write_release_file = written
    try:
        outcome = world.supervisor().run(TODAY)
    finally:
        Supervisor._write_release_file = real
    assert outcome.code == EXIT_STOPPED, outcome.line
    assert release.exists() and seen and all(seen)


def test_a_start_judges_an_entry_naming_no_file_against_every_strategy_of_the_table(
    world: World,
) -> None:
    # The entry copies only another strategy's target and names no file portfolio wrote, so
    # chan_bollinger, which the table runs and the entry leaves out, is unmatched too.
    add(world.journal, opening())
    add(world.journal, read())
    entry = DecisionEntry(
        "paper",
        YESTERDAY.isoformat(),
        AT,
        (TargetPortfolio(AT, OTHER, {GLD: Decimal(1)}),),
        (),
        (),
        {},
        2,
        2,
    )
    add(world.journal, entry)
    run = YESTERDAY.isoformat()
    made = MatchRecord(RUN_RECORD_FORMAT, DEPLOYMENT, run, 2, 0, 0, "nothing", AT)
    world.put(match_key(DEPLOYMENT, run, AT), encode(made))
    world.ran()
    world.results()
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED
    assert any("outcome_match" in name for name in world.held(CHAN))
    assert any("outcome_match" in name for name in world.held(OTHER))
    pages = [a for a in world.raised() if a.cause.startswith("supervisor.outcome-mismatch")]
    assert len(pages) == 2 and len({a.cause for a in pages}) == 2


def test_a_match_that_cannot_run_alarms_once_and_leaves_the_stop_to_the_stall(
    world: World,
) -> None:
    world.opened()
    world.ran()
    world.results()
    world.timer.at = CLOSE
    _refusing(world, lambda call, key: call == "list" and "/match/" in key)
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_STALLED, outcome.line
    assert _stop_of(world) is None
    stopped = [a for a in world.raised() if a.cause.startswith("supervisor.match-stopped")]
    assert len(stopped) == 1
    assert "the run's stop waits" in stopped[0].reason
    # The stall comes an hour after the close, and names the match.
    hour = timedelta(minutes=60)
    assert hour <= world.timer.at - CLOSE < hour + timedelta(seconds=TICK)
    stall = [a for a in world.raised() if a.cause.startswith("supervisor.stall")]
    assert len(stall) == 1 and "has not run since thirty minutes after the close" in stall[0].reason


def test_a_match_fault_that_ends_and_starts_again_alarms_again(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    world.timer.at = CLOSE

    # The store refuses the match's record on the first tick, takes it on the next, and refuses
    # it again five minutes later, when the next record is due.
    def refused(call: str, key: str) -> bool:
        return call == "create" and "/match/" in key and world.ticks in (0, 31)

    _refusing(world, refused)
    world.supervisor(boot="boot-b").run(TODAY)
    stopped = [a for a in world.raised() if a.cause.startswith("supervisor.match-stopped")]
    assert len(stopped) == 2


def test_a_result_read_that_does_not_answer_waits_for_the_next_tick(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    world.timer.at = CLOSE + IN_FLIGHT_AFTER_CLOSE
    send = result_key(DEPLOYMENT, TODAY.isoformat(), DECIDED[TODAY], "execution/send")
    # Refused past Storage's own retries until the supervisor's first tick.
    _refusing(world, lambda call, key: call == "get" and key == send and world.ticks == 0)
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    assert world.ticks == 1 and _stop_of(world) is not None


def test_a_start_record_that_cannot_be_written_releases_no_worker(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    _refusing(world, lambda call, key: call == "create" and "/starts/" in key)
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_HELD and "no start record" in outcome.line
    assert world.blob(plan_key(DEPLOYMENT, TODAY.isoformat())) is None
    assert not (world.root / "local" / "release").exists()
    assert any("no worker of it starts" in a for a in world.alarms())


def test_a_stored_plan_with_no_start_record_pages_and_holds_nothing(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    # A plan stands with no start recorded, as when the records were lost.
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), encode(_plan(TODAY)))
    world.supervisor().run(TODAY)
    assert world.held() == [] and world.pauses() == []
    (page,) = _changed_pages(world)
    assert "its plan is stored and no start record names any machine" in page


def test_a_runs_halt_that_cannot_be_read_stores_no_stop(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    halt = run_halt_key(DEPLOYMENT, TODAY.isoformat())
    _refusing(world, lambda call, key: call == "get" and key == halt)
    outcome = world.supervisor().run(TODAY)
    # No run was halted, so it ends with the code the host restarts, and alarms.
    assert outcome.code == EXIT_FAILED and "could not be read" in outcome.line
    assert _stop_of(world) is None
    assert any("The host restarts the supervisor" in a for a in world.alarms())


def test_an_unclean_run_whose_plan_holds_no_decision_holds_everything(world: World) -> None:
    world.opened(decided=False)
    empty = Plan(2, DEPLOYMENT, YESTERDAY.isoformat(), Mode.PAPER, RELEASE, (), ())
    world.put(plan_key(DEPLOYMENT, YESTERDAY.isoformat()), encode(empty))
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_HELD and "holds no entry" in outcome.line
    assert world.blob(strategy_halt_key(ACCOUNT, CHAN, COMPONENT, CAUSE, OPEN, 1)) is not None


def test_a_plan_with_no_decision_and_no_ping_is_not_stored(world: World) -> None:
    world.timer.at = OPEN
    outcome = world.supervisor(schedules={CHAN: ()}).run(TODAY)
    assert outcome.code == EXIT_PLAN
    assert "holds no decision and no ping-only entry" in outcome.line
    assert world.blob(plan_key(DEPLOYMENT, TODAY.isoformat())) is None


# Round 2: what a start that never finished its hold leaves


def test_a_start_whose_hold_failed_leaves_no_record_so_its_restart_pages_again(
    world: World,
) -> None:
    world.opened()
    world.ran()
    world.results()
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), encode(_plan(TODAY)))
    _start_on(world, "boot-a")
    bad = journal_entry_key(ACCOUNT, 4)
    world.put(bad, b"not an entry")
    # B's hold fails, holds every strategy, and writes no start record of B.
    assert world.supervisor(boot="boot-b").run(TODAY).code == EXIT_HELD
    assert not (world.root / f"runs/{DEPLOYMENT}/{TODAY}/starts/boot-b").exists()
    (world.root / bad).unlink()
    _clear(world)
    # B's restart on the same boot still finds A's record, pages, and holds nothing.
    world.supervisor(boot="boot-b").run(TODAY)
    assert len(_changed_pages(world)) == 1
    assert world.held() == [] and world.pauses() == []


def test_a_start_that_dies_mid_hold_leaves_its_restart_paging(world: World, monkeypatch) -> None:
    from ithildinruntime.runtime import supervisor as module

    world.opened()
    world.ran()
    world.results()
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), encode(_plan(TODAY)))
    _start_on(world, "boot-a")

    class Killed(BaseException):
        pass

    def killed(**kwargs):
        raise Killed

    real = module.hold_after_unclean_stops
    monkeypatch.setattr(module, "hold_after_unclean_stops", killed)
    with pytest.raises(Killed):
        world.supervisor(boot="boot-b").run(TODAY)
    monkeypatch.setattr(module, "hold_after_unclean_stops", real)
    world.supervisor(boot="boot-b").run(TODAY)
    assert len(_changed_pages(world)) == 1
    assert world.held() == [] and world.pauses() == []


def test_unreadable_start_records_each_hold_with_a_boot_of_their_own(
    world: World,
) -> None:
    world.opened()
    world.ran()
    world.results()
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), encode(_plan(TODAY)))
    _refusing(world, lambda call, key: call == "list" and "/starts/" in key)
    world.timer.at = OPEN
    world.most_ticks = 1
    world.supervisor().run(TODAY)
    _clear(world)
    world.supervisor().run(TODAY)
    pauses = world.pauses()
    assert len(pauses) == 2 and pauses[0].boots != pauses[1].boots
    assert all(p.boots[0].startswith("unknown-") for p in pauses)
    assert world.held(), "a second failure to read the starts holds again"


def test_two_unclean_runs_have_their_halts_stored_before_either_pause_oldest_first(
    world: World,
) -> None:
    world.journal.record(world.journal.view(), opening(), datetime(2026, 9, 25, 19, 40, tzinfo=UTC))
    world.ran(day=date(2026, 9, 30), stopped=False)
    world.ran(stopped=False)
    world.results()
    world.supervisor().run(TODAY)
    assert [p.run for p in world.pauses()] == ["2026-09-30", "2026-10-01"]


def test_a_standing_hold_on_live_names_the_owner(world: World) -> None:
    world.opened()
    world.put(_hold_key(), b"{}")
    world.supervisor(mode=Mode.LIVE).run(TODAY)
    standing = [a for a in world.raised() if "still held" in a.reason]
    assert standing and "The owner clears it" in standing[0].reason
    assert standing[0].clears is Clears.OWNER


# Round 2 of the review: what no test reached


def test_a_result_missing_at_the_second_decision_stores_no_stop(world: World) -> None:
    world.opened()
    world.ran()
    first, second = to_utc(TODAY, BeforeClose(60), SESSIONS), DECIDED[TODAY]
    twice = {CHAN: (BeforeClose(60), BeforeClose(20))}
    for stage in STAGES:
        world.result(TODAY.isoformat(), first, stage)
    world.timer.at = CLOSE
    outcome = world.supervisor(schedules=twice).run(TODAY)
    assert outcome.code == EXIT_STALLED and _stop_of(world) is None
    (alarm,) = world.alarms()
    assert f"at {second:%Y-%m-%dT%H:%M}Z" in alarm and f"{first:%H:%M}Z" not in alarm


def test_halts_that_cannot_be_listed_are_named_and_halt_the_run(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    folder = strategy_halts_prefix(ACCOUNT, CHAN)
    _refusing(world, lambda call, key: call == "list" and key == folder)
    # A halt there may stand in for the run's own, so the run halts, and stores no stop.
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_HALTED and _stop_of(world) is None
    (alarm,) = [a for a in world.alarms() if "still held" in a]
    assert f"{CHAN} (whose halts could not be read:" in alarm
    stored = decode(world.blob(run_halt_key(DEPLOYMENT, TODAY.isoformat())), RunHalt)
    assert "a halt still owed cannot be ruled out" in stored.reason


def test_a_stall_after_halts_that_could_not_be_read_says_they_stay_while_a_halt_is_there(
    world: World,
) -> None:
    """The start's read of a strategy's halts fails past its tries, and the watch's reads answer,
    so the run stalls rather than halts, and the stall alarm makes no promise for that strategy."""
    world.opened()
    world.ran()
    world.results(stages=BUT_SEND)
    world.timer.at = CLOSE
    folder = strategy_halts_prefix(ACCOUNT, CHAN)

    def refused(call: str, key: str) -> bool:
        # The release file is written once the start's reads are over, just before the watch.
        started = (world.root / "local" / "release").exists()
        return (call, key) == ("list", folder) and not started

    _refusing(world, refused)
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_STALLED, outcome.line
    assert world.held() == []
    stall = world.alarms()[-1]
    assert "stays held while a halt no clear has released is there" in stall
    assert "unless" not in stall


def test_halts_that_cannot_be_listed_at_the_stop_store_no_stop(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    folder = strategy_halts_prefix(ACCOUNT, CHAN)
    lists = 0

    def refused(call: str, key: str) -> bool:
        # The hold's read and the watch's read are answered, and the stop's read is refused.
        nonlocal lists
        if call == "list" and key == folder:
            lists += 1
            return lists > 2
        return False

    _refusing(world, refused)
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_FAILED and _stop_of(world) is None
    assert any("or a halt of a strategy standing in for it" in a for a in world.alarms())
    _refusing(world, lambda call, key: False)
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED


def test_a_second_unreadable_read_of_the_starts_takes_the_next_count(world: World) -> None:
    world.opened()
    world.ran()
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), encode(_plan(TODAY)))
    _refusing(world, lambda call, key: call == "list" and "/starts/" in key)
    world.timer.at = OPEN
    world.most_ticks = 1
    world.supervisor().run(TODAY)
    _clear(world)
    world.supervisor().run(TODAY)
    second = strategy_halt_key(ACCOUNT, CHAN, COMPONENT, CAUSE, DECIDED[TODAY], 2)
    assert world.held() == [second.rpartition("/")[2]]


def test_a_link_planted_after_the_unlink_is_never_written_through(
    world: World, monkeypatch
) -> None:
    world.opened()
    world.ran()
    world.results()
    target = world.root.parent / "elsewhere"
    target.write_text("untouched\n")
    partial = world.root / "local" / "release.partial"
    real = Path.unlink

    def unlink(self, missing_ok=False):
        real(self, missing_ok=missing_ok)
        if self == partial:
            # Someone plants a link between the unlink and the open.
            self.symlink_to(target)

    monkeypatch.setattr(Path, "unlink", unlink)
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_PLAN and target.read_text() == "untouched\n"
    (alarm,) = [a for a in world.alarms() if "release file could not be written" in a]
    assert "Start the supervisor's unit again once its directory is writable" in alarm
    assert "no worker on this machine starts" in alarm and "run on" not in alarm


def test_a_release_file_that_cannot_be_rewritten_says_the_workers_released_earlier_run_on(
    world: World, monkeypatch
) -> None:
    world.opened()
    world.ran()
    world.results()
    _start_on(world, "boot-a")
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), encode(_plan(TODAY)))
    (world.root / "local").mkdir(parents=True)
    (world.root / "local" / "release").write_text(f"{RELEASE}\n{TODAY}\nboot-a\n")

    def refused(*args, **kwargs):
        raise PermissionError("the directory is read-only")

    monkeypatch.setattr(Supervisor, "_write_release_file", refused)
    outcome = world.supervisor(boot="boot-a").run(TODAY)
    assert outcome.code == EXIT_PLAN
    (alarm,) = [a for a in world.alarms() if "release file could not be written" in a]
    assert "the workers it released earlier run on with no supervisor" in alarm
    assert "no worker on this machine starts" not in alarm


def test_a_release_file_that_is_not_utf_8_reads_as_not_released(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    (world.root / "local").mkdir(parents=True)
    (world.root / "local" / "release").write_bytes(b"\xff\n")
    assert world.supervisor()._released_here(TODAY.isoformat()) is False
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED


def test_a_second_start_with_no_start_record_pages_again(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), encode(_plan(TODAY)))
    # Y finds the plan with no start record and pages, and its own record cannot be written.
    _refusing(world, lambda call, key: call == "create" and "/starts/" in key)
    assert world.supervisor(boot="boot-y").run(TODAY).code == EXIT_HELD
    (failed,) = [a for a in world.alarms() if "the start record of" in a]
    # A first start has no earlier record of its boot to stand in, so it does not watch on.
    assert "could not be written" in failed and "watches on" not in failed
    # Z still finds no start record, and pages again.
    world.supervisor(boot="boot-z").run(TODAY)
    assert len(_changed_pages(world)) == 2
    assert world.held() == [] and world.pauses() == []


def test_a_runs_halt_that_cannot_be_stored_says_to_pull_the_kill_switch(world: World) -> None:
    world.opened()
    world.ran()
    held = _doubtful(world, DECIDED[TODAY])
    world.timer.at = _deadline(DECIDED[TODAY]) + timedelta(seconds=1)
    halt = run_halt_key(DEPLOYMENT, TODAY.isoformat())
    _refusing(world, lambda call, key: call == "create" and key == halt)
    outcome = world.supervisor().run(TODAY)
    # Ended with the code the host restarts, so the halt is tried again, unless that ends 5 or 6.
    assert outcome.code == EXIT_FAILED and "could not be stored" in outcome.line
    assert any(held in a for a in world.alarms())
    assert any(
        "Pull the account's kill switch now with "
        f"`ithildin switch pull --account {ACCOUNT} --name run-halt-unstored`" in a
        for a in world.alarms()
    )
    assert any(
        "The host restarts the supervisor after this exit" in a
        and "or a restart ended with 5 or 6" in a
        and "start it by hand in this session once the store answers" in a
        and "A start in a later session holds every strategy instead" in a
        for a in world.alarms()
    )
    assert _stop_of(world) is None
    # A halt of each strategy stands in its place, which execution's controls refuse orders on.
    assert world.held() and "supervisor-run_halt-" in world.held()[0]
    assert Controls(world.store, ACCOUNT).strategy(CHAN, lambda call: call(), dict) is not None
    _refusing(world, lambda call, key: False)
    assert world.supervisor().run(TODAY).code == EXIT_HALTED
    assert world.blob(halt) is not None


def test_a_runs_halt_in_place_passes_over_a_key_a_clear_already_releases(world: World) -> None:
    from ithildinruntime.journal import ClearEntry
    from ithildinruntime.runtime.supervisor import RUN_HALT_CAUSE

    world.opened()
    world.ran()
    _doubtful(world, DECIDED[TODAY])
    world.timer.at = at = _deadline(DECIDED[TODAY]) + timedelta(seconds=1)
    world.put(
        caps_key(ACCOUNT),
        json.dumps(
            {"format": 1, "account": ACCOUNT, "limits": {}, "release_needs_blob": False}
        ).encode(),
    )
    first = strategy_halt_key(ACCOUNT, CHAN, COMPONENT, RUN_HALT_CAUSE, at, 1)
    name = first.removeprefix(strategy_halts_prefix(ACCOUNT, CHAN)).removesuffix(".json")
    add(world.journal, ClearEntry(f"{CHAN}/{name}", None, "written in advance", BY))
    halt = run_halt_key(DEPLOYMENT, TODAY.isoformat())
    _refusing(world, lambda call, key: call == "create" and key == halt)
    world.supervisor().run(TODAY)
    # The key a clear already releases stands for nothing, so the next count holds.
    assert world.blob(first) is not None
    assert world.blob(strategy_halt_key(ACCOUNT, CHAN, COMPONENT, RUN_HALT_CAUSE, at, 2))


def test_a_runs_halt_in_place_reads_a_clear_journaled_between_two_tries(world: World) -> None:
    from ithildinruntime.journal import ClearEntry
    from ithildinruntime.runtime.supervisor import RUN_HALT_CAUSE

    world.opened()
    world.ran()
    _doubtful(world, DECIDED[TODAY])
    world.timer.at = at = _deadline(DECIDED[TODAY]) + timedelta(seconds=1)
    world.put(
        caps_key(ACCOUNT),
        json.dumps(
            {"format": 1, "account": ACCOUNT, "limits": {}, "release_needs_blob": False}
        ).encode(),
    )
    first = strategy_halt_key(ACCOUNT, CHAN, COMPONENT, RUN_HALT_CAUSE, at, 1)
    name = first.removeprefix(strategy_halts_prefix(ACCOUNT, CHAN)).removesuffix(".json")
    halt = run_halt_key(DEPLOYMENT, TODAY.isoformat())
    cleared: list[bool] = []
    # The first try stores no stand-in, and a person's clear of its key lands before the next.
    _refusing(
        world, lambda call, key: call == "create" and (key == halt or not cleared and key == first)
    )

    def clear(world: World) -> None:
        if not cleared:
            add(
                world.journal, ClearEntry(f"{CHAN}/{name}", None, "journaled between two tries", BY)
            )
            cleared.append(True)

    world.on_tick = clear
    world.supervisor().run(TODAY)
    assert cleared
    assert world.blob(strategy_halt_key(ACCOUNT, CHAN, COMPONENT, RUN_HALT_CAUSE, at, 2))


def test_a_runs_halt_in_place_keeps_its_last_read_of_the_clears_when_a_later_one_fails(
    world: World,
) -> None:
    from ithildinruntime.journal import ClearEntry
    from ithildinruntime.runtime.supervisor import RUN_HALT_CAUSE

    world.opened()
    world.ran()
    _doubtful(world, DECIDED[TODAY])
    world.timer.at = at = _deadline(DECIDED[TODAY]) + timedelta(seconds=1)
    world.put(
        caps_key(ACCOUNT),
        json.dumps(
            {"format": 1, "account": ACCOUNT, "limits": {}, "release_needs_blob": False}
        ).encode(),
    )
    first = strategy_halt_key(ACCOUNT, CHAN, COMPONENT, RUN_HALT_CAUSE, at, 1)
    second = strategy_halt_key(ACCOUNT, CHAN, COMPONENT, RUN_HALT_CAUSE, at, 2)
    name = first.removeprefix(strategy_halts_prefix(ACCOUNT, CHAN)).removesuffix(".json")
    add(world.journal, ClearEntry(f"{CHAN}/{name}", None, "written in advance", BY))
    halt = run_halt_key(DEPLOYMENT, TODAY.isoformat())
    # The first try finds count 1 released and cannot store count 2, and from the next try on
    # the journal cannot be read.
    _refusing(
        world,
        lambda call, key: (
            (call == "create" and key == halt)
            or (call == "create" and key == second and world.ticks == 0)
            or (call == "list" and key.startswith("journal/") and world.ticks >= 1)
        ),
    )
    world.supervisor().run(TODAY)
    assert world.blob(first) is not None and world.blob(second) is not None


def test_a_runs_halt_that_cannot_be_stored_halts_each_strategy_of_the_table(world: World) -> None:
    world.opened()
    world.ran()
    _doubtful(world, DECIDED[TODAY])
    world.timer.at = _deadline(DECIDED[TODAY]) + timedelta(seconds=1)
    halt = run_halt_key(DEPLOYMENT, TODAY.isoformat())
    _refusing(world, lambda call, key: call == "create" and key == halt)
    both = {CHAN: (BeforeClose(20),), OTHER: (BeforeClose(20),)}
    # The release tracks one strategy's file, so the second is a copy of it under another name.
    folder = world.root / "strategies"
    folder.mkdir()
    for strategy in (CHAN, OTHER):
        shutil.copyfile(STRATEGIES / f"{CHAN}.toml", folder / f"{strategy}.toml")
    table = deployment_table(Deployment(DEPLOYMENT, ACCOUNT, both), folder)
    assert world.supervisor(table=table, schedules=both).run(TODAY).code == EXIT_FAILED
    # Every strategy the table names is held, not only the first.
    for strategy in (CHAN, OTHER):
        assert [k for k in world.held(strategy) if k.startswith("supervisor-run_halt-")]
    assert any(f"a halt holds {CHAN}, {OTHER}" in a for a in world.alarms())


def test_two_decisions_whose_results_are_all_stored_stop_the_run(world: World) -> None:
    world.opened()
    world.ran()
    first = to_utc(TODAY, BeforeClose(60), SESSIONS)
    for at in (first, DECIDED[TODAY]):
        for stage in STAGES:
            world.result(TODAY.isoformat(), at, stage)
    twice = {CHAN: (BeforeClose(60), BeforeClose(20))}
    assert world.supervisor(schedules=twice).run(TODAY).code == EXIT_STOPPED
    assert _stop_of(world) is not None


def test_a_newer_runs_halt_that_cannot_be_stored_stores_no_pause_at_all(world: World) -> None:
    world.journal.record(world.journal.view(), opening(), datetime(2026, 9, 25, 19, 40, tzinfo=UTC))
    world.ran(day=date(2026, 9, 30), stopped=False)
    world.ran(stopped=False)
    newer = strategy_halt_key(ACCOUNT, CHAN, COMPONENT, CAUSE, DECIDED[YESTERDAY], 1)
    _refusing(world, lambda call, key: call == "create" and key == newer)
    assert world.supervisor().run(TODAY).code == EXIT_HELD
    # Every halt is stored before any pause, so the older run's pause never lands alone.
    assert world.pauses() == []


def test_unreadable_start_records_before_any_plan_hold_nothing_of_today(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    _refusing(world, lambda call, key: call == "list" and "/starts/" in key)
    outcome = world.supervisor().run(TODAY)
    # With no plan stored there is no run of today to hold, and the start releases no worker.
    assert outcome.code == EXIT_HELD, outcome.line
    assert world.held() == [] and world.pauses() == []
    assert not (world.root / "local" / "release").exists()


def test_the_exit_codes_are_the_numbers_the_hosts_units_read() -> None:
    from ithildinruntime.runtime import entry, supervisor

    # #202's units restart on 1 and 7 and never on 2 to 6, so these numbers are a contract.
    assert (supervisor.EXIT_STOPPED, supervisor.EXIT_FAILED) == (0, 1)
    assert (entry.EXIT_SETTING, supervisor.EXIT_HALTED, supervisor.EXIT_STALLED) == (2, 3, 4)
    assert (supervisor.EXIT_HELD, supervisor.EXIT_PLAN, entry.EXIT_PLAN) == (5, 6, 6)
    assert supervisor.EXIT_ASKED == 7


def test_a_hold_that_stores_some_halts_names_the_strategy_it_left_free(world: World) -> None:
    from ithildinruntime.runtime.supervisor.hold import HoldFailed, Starts, hold_after_unclean_stops

    world.opened()
    world.ran()
    world.put(journal_entry_key(ACCOUNT, 4), b"not an entry")
    _refusing(world, lambda call, key: call == "create" and f"/{CHAN}/halts/" in key)
    with pytest.raises(HoldFailed):
        hold_after_unclean_stops(
            storage=world.storage,
            journal=Journal(world.store, ACCOUNT, WRITER),
            mode=Mode.PAPER,
            deployment=DEPLOYMENT,
            account=ACCOUNT,
            strategies=[CHAN, OTHER],
            today=TODAY,
            starts=Starts(False, (), False),
            sessions=SESSIONS,
            now=world.timer.now,
            alarm=world.alerts.alarm,
        )
    (alarm,) = [a for a in world.alarms() if "unclean stop" in a]
    assert f"{OTHER} stays held" in alarm
    assert f"No halt of {CHAN} could be stored, so it is not held: pull the kill switch" in alarm
    assert f"`ithildin switch pull --account {ACCOUNT} --name hold-unfinished`" in alarm


def test_a_start_whose_records_cannot_be_read_releases_no_worker(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    _refusing(world, lambda call, key: call == "list" and "/starts/" in key)
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_HELD
    assert not (world.root / "local" / "release").exists()


def test_a_supervised_restart_whose_record_fails_watches_on(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    assert world.supervisor(boot="boot-b").run(TODAY).code == EXIT_STOPPED
    # The restart on the same boot cannot record itself, and its boot's first record stands.
    world.put(run_stop_key(DEPLOYMENT, TODAY.isoformat()) + ".gone", b"")
    (world.root / run_stop_key(DEPLOYMENT, TODAY.isoformat())).unlink()
    _refusing(world, lambda call, key: call == "create" and "/starts/" in key)
    outcome = world.supervisor(boot="boot-b").run(TODAY)
    assert outcome.code == EXIT_STOPPED and _stop_of(world) is not None
    assert not any("no worker of it starts" in a for a in world.alarms())
    (failed,) = [a for a in world.alarms() if "the start record of" in a]
    assert "could not be written" in failed
    assert "This boot's first record stands, so it watches on" in failed


def test_an_unrecorded_start_after_this_machine_released_says_its_workers_run_on(
    world: World,
) -> None:
    world.opened()
    world.ran()
    world.results()
    (world.root / "local").mkdir(parents=True)
    (world.root / "local" / "release").write_text(f"{RELEASE}\n{TODAY}\nboot-a\n")
    _refusing(world, lambda call, key: call == "list" and "/starts/" in key)
    world.timer.at = OPEN
    world.supervisor().run(TODAY)
    (alarm,) = [a for a in world.alarms() if "no start record" in a]
    assert "the workers it released earlier run on" in alarm and "no worker" not in alarm
    assert "Start the supervisor's unit again once the store answers" in alarm
    assert "that names this machine could be read or written" in alarm


def test_a_plan_that_cannot_be_read_with_unreadable_records_holds(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    plan = plan_key(DEPLOYMENT, TODAY.isoformat())
    _refusing(
        world,
        lambda call, key: (call == "list" and "/starts/" in key) or (call == "get" and key == plan),
    )
    outcome = world.supervisor().run(TODAY)
    # A plan that cannot be read may stand, so the hold tries today's run and holds.
    assert outcome.code == EXIT_HELD and world.held()


def test_a_restart_that_finds_a_plan_the_codec_cannot_read_ends_with_six(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), b"{not a plan")
    _start_on(world, "boot-a")
    outcome = world.supervisor(boot="boot-a").run(TODAY)
    assert outcome.code == EXIT_PLAN and "holds no plan the codec reads" in outcome.line
    assert not (world.root / "local" / "release").exists()


def test_a_first_start_that_finds_a_plan_the_codec_cannot_read_ends_with_six(
    world: World,
) -> None:
    world.opened()
    world.ran()
    world.results()
    world.put(plan_key(DEPLOYMENT, TODAY.isoformat()), b"{not a plan")
    outcome = world.supervisor().run(TODAY)
    # It pages that the machine changed, holds nothing, and releases no worker.
    assert outcome.code == EXIT_PLAN and world.held() == []
    assert len(_changed_pages(world)) == 1
    assert not (world.root / "local" / "release").exists()


def test_a_restart_after_the_runs_halt_could_not_be_stored_stores_the_halt_not_a_stop(
    world: World,
) -> None:
    world.opened()
    world.ran()
    world.results()
    halt = run_halt_key(DEPLOYMENT, TODAY.isoformat())
    starts = world.root / starts_prefix(DEPLOYMENT, TODAY.isoformat())

    def refused(call: str, key: str) -> bool:
        # Once its start is recorded, the journal cannot be read and the run's halt not stored.
        armed = starts.exists() and any(starts.rglob("*.json"))
        return (call == "list" and key.startswith("journal/") and armed) or (
            call == "create" and key == halt
        )

    _refusing(world, refused)
    world.timer.at = OPEN
    assert world.supervisor().run(TODAY).code == EXIT_FAILED
    (name,) = world.held()
    # The stand-in says it stands in for the run's halt, and carries that halt's reason.
    stand_in = decode(world.blob(strategy_halts_prefix(ACCOUNT, CHAN) + name), StrategyHalt)
    assert stand_in.reason.startswith("the run's halt could not be stored: ")
    assert "the journal or an order's deadline cannot be read" in stand_in.reason
    # The store answers again and the journal reads, so nothing is late on the restart.
    _refusing(world, lambda call, key: False)
    world.timer.at = CLOSE + timedelta(minutes=10)
    outcome = world.supervisor().run(TODAY)
    assert outcome.code == EXIT_HALTED and _stop_of(world) is None
    stored = decode(world.blob(halt), RunHalt)
    assert "the journal or an order's deadline cannot be read" in stored.reason
    assert not stored.reason.startswith("the run's halt could not be stored")


def test_a_run_with_no_halt_stored_at_all_stays_up_until_one_lands(world: World) -> None:
    world.opened()
    world.ran()
    _doubtful(world, DECIDED[TODAY])
    world.timer.at = _deadline(DECIDED[TODAY]) + timedelta(seconds=1)
    halt = run_halt_key(DEPLOYMENT, TODAY.isoformat())
    # The store refuses the run's halt and every strategy's until the third tick.
    _refusing(
        world,
        lambda call, key: (
            call == "create" and (key == halt or "/halts/" in key) and world.ticks < 3
        ),
    )
    # A wait that never ends fails here in seconds rather than after 2,000 ticks.
    world.most_ticks = 10
    assert world.supervisor().run(TODAY).code == EXIT_HALTED
    assert world.ticks == 3 and world.blob(halt) is not None
    (alarm,) = [a for a in world.alarms() if "no halt holds any strategy in its place" in a]
    assert (
        "Pull the account's kill switch" in alarm and "tries the halt again on each tick" in alarm
    )
    assert f"`ithildin switch pull --account {ACCOUNT} --name run-halt-unstored`" in alarm
    assert "the store alarms on each try it fails" in alarm
    assert not any("asked to stop" in a for a in world.alarms())
    (landed,) = [
        a for a in world.alarms() if f"the run's halt of {TODAY.isoformat()} is stored now" in a
    ]
    assert "until each position is confirmed at the broker" in landed
    # The clear names the same entry, so it ends this cause and no other.
    assert "Keep the kill switch's entry run-halt-unstored pulled" in landed
    clear = f"`ithildin switch clear --account {ACCOUNT} --name run-halt-unstored --reason <why>`"
    assert clear in landed
    # On paper the clear waits on the named-pulls drill, as the runbook's clear section says.
    gate = "which on paper waits until the owner has read a passing record of the `named-pulls`"
    assert gate in landed
    first = next(a for a in world.alarms() if "the supervisor halts" in a)
    assert "Once the halt is stored, the next session's start holds every strategy" in first


def test_halts_in_place_that_land_on_a_later_tick_end_the_wait(world: World) -> None:
    world.opened()
    world.ran()
    _doubtful(world, DECIDED[TODAY])
    world.timer.at = _deadline(DECIDED[TODAY]) + timedelta(seconds=1)
    halt = run_halt_key(DEPLOYMENT, TODAY.isoformat())
    # The run's halt is never stored, and the strategies' halts only from the second tick.
    _refusing(
        world,
        lambda call, key: (
            call == "create" and (key == halt or ("/halts/" in key and world.ticks < 2))
        ),
    )
    # A wait that never ends fails here in seconds rather than after 2,000 ticks.
    world.most_ticks = 10
    assert world.supervisor().run(TODAY).code == EXIT_FAILED
    assert world.ticks == 2 and world.held() and world.blob(halt) is None
    # The attempt and its outcome are two causes, so the pager never holds the outcome.
    causes = [a.cause for a in world.raised() if a.cause.startswith("supervisor.run-halt-")]
    assert causes == [
        f"supervisor.run-halt-unstored:{DEPLOYMENT}",
        f"supervisor.run-halt-in-place:{DEPLOYMENT}",
    ]


def test_a_stop_asked_before_any_halt_lands_says_nothing_records_it(world: World) -> None:
    world.opened()
    world.ran()
    _doubtful(world, DECIDED[TODAY])
    world.timer.at = _deadline(DECIDED[TODAY]) + timedelta(seconds=1)
    halt = run_halt_key(DEPLOYMENT, TODAY.isoformat())
    _refusing(world, lambda call, key: call == "create" and (key == halt or "/halts/" in key))
    world.most_ticks = 2
    # A code the host does not restart, since a restart in this session could store the stop.
    assert world.supervisor().run(TODAY).code == EXIT_HALTED
    (alarm,) = [a for a in world.alarms() if "asked to stop before the run's halt" in a]
    assert "It ends with a code the host does not restart" in alarm
    assert "nothing records the halt" in alarm and "kill switch" in alarm
    assert "Keep the kill switch's entry run-halt-unstored pulled" in alarm
    assert f"`ithildin switch clear --account {ACCOUNT} --name run-halt-unstored" in alarm
    assert "Leave the supervisor's unit stopped for the rest of the session" in alarm
    assert "until each position is confirmed at the broker" in alarm
    assert not world.held() and world.blob(halt) is None
    assert not any("is stored now" in a for a in world.alarms())


def test_a_stop_asked_once_the_store_answers_stores_the_halt_first(world: World) -> None:
    world.opened()
    world.ran()
    _doubtful(world, DECIDED[TODAY])
    world.timer.at = _deadline(DECIDED[TODAY]) + timedelta(seconds=1)
    halt = run_halt_key(DEPLOYMENT, TODAY.isoformat())
    # The store answers by the first tick, which is also when the stop is asked.
    _refusing(
        world,
        lambda call, key: (
            call == "create" and (key == halt or "/halts/" in key) and world.ticks < 1
        ),
    )
    world.most_ticks = 1
    assert world.supervisor().run(TODAY).code == EXIT_HALTED
    assert world.blob(halt) is not None


def test_a_stop_asked_once_the_store_takes_halts_in_place_stores_them(world: World) -> None:
    world.opened()
    world.ran()
    _doubtful(world, DECIDED[TODAY])
    world.timer.at = _deadline(DECIDED[TODAY]) + timedelta(seconds=1)
    halt = run_halt_key(DEPLOYMENT, TODAY.isoformat())
    # The run's halt is never stored, and the strategies' halts from the tick the stop is asked.
    _refusing(
        world,
        lambda call, key: (
            call == "create" and (key == halt or ("/halts/" in key and world.ticks < 1))
        ),
    )
    world.most_ticks = 1
    assert world.supervisor().run(TODAY).code == EXIT_FAILED
    assert world.held() and not any("nothing records the halt" in a for a in world.alarms())
    (alarm,) = [a for a in world.alarms() if "In its place a halt holds" in a]
    assert "unless a `systemctl stop` or a shutdown ended it" in alarm
    assert "start it by hand in this session once the store answers" in alarm
    # The start by hand the alarm asks for stores the run's halt and no stop.
    _refusing(world, lambda call, key: False)
    world.most_ticks = 2000
    assert world.supervisor().run(TODAY).code == EXIT_HALTED
    assert world.blob(halt) is not None and _stop_of(world) is None


def test_halts_in_place_are_tried_at_one_key_each(world: World) -> None:
    world.opened()
    world.ran()
    _doubtful(world, DECIDED[TODAY])
    world.timer.at = _deadline(DECIDED[TODAY]) + timedelta(seconds=1)
    halt = run_halt_key(DEPLOYMENT, TODAY.isoformat())
    tried: set[str] = set()

    def refused(call: str, key: str) -> bool:
        if call == "create" and "/halts/" in key:
            tried.add(key)
        return call == "create" and (key == halt or "/halts/" in key) and world.ticks < 3

    _refusing(world, refused)
    # A wait that never ends fails here in seconds rather than after 2,000 ticks.
    world.most_ticks = 10
    assert world.supervisor().run(TODAY).code == EXIT_HALTED
    # Three ticks of tries, and still one key for the strategy's halt.
    assert len(tried) == 1


def test_some_strategy_halts_stored_in_place_name_what_is_not_held(world: World) -> None:
    world.opened()
    world.ran()
    _doubtful(world, DECIDED[TODAY])
    world.timer.at = _deadline(DECIDED[TODAY]) + timedelta(seconds=1)
    halt = run_halt_key(DEPLOYMENT, TODAY.isoformat())
    both = {CHAN: (BeforeClose(20),), OTHER: (BeforeClose(20),)}
    folder = world.root / "strategies"
    folder.mkdir()
    for strategy in (CHAN, OTHER):
        shutil.copyfile(STRATEGIES / f"{CHAN}.toml", folder / f"{strategy}.toml")
    table = deployment_table(Deployment(DEPLOYMENT, ACCOUNT, both), folder)
    other = strategy_halts_prefix(ACCOUNT, OTHER)
    _refusing(world, lambda call, key: call == "create" and (key == halt or key.startswith(other)))
    # A wait that never ends fails here in seconds rather than after 2,000 ticks.
    world.most_ticks = 10
    assert world.supervisor(table=table, schedules=both).run(TODAY).code == EXIT_FAILED
    (alarm,) = [a for a in world.alarms() if "could not be stored" in a and "In its place" in a]
    assert f"a halt holds {CHAN}" in alarm and f"no halt of {OTHER} could be stored" in alarm
    assert "so it is not held" in alarm and "Pull the account's kill switch" in alarm
    assert f"--account {ACCOUNT} --name run-halt-unstored`" in alarm
    assert (
        "keep that entry pulled until each position is confirmed at the broker, then clear it "
        f"with `ithildin switch clear --account {ACCOUNT} --name run-halt-unstored --reason "
        "<why>`" in alarm
    )


def _stand_in_owed(world: World) -> str:
    """A first start whose run's halt is refused, so a halt of each strategy stands in for it."""
    world.opened()
    world.ran()
    world.results()
    halt = run_halt_key(DEPLOYMENT, TODAY.isoformat())
    starts = world.root / starts_prefix(DEPLOYMENT, TODAY.isoformat())

    def refused(call: str, key: str) -> bool:
        armed = starts.exists() and any(starts.rglob("*.json"))
        return (call == "list" and key.startswith("journal/") and armed) or (
            call == "create" and key == halt
        )

    _refusing(world, refused)
    world.timer.at = OPEN
    assert world.supervisor().run(TODAY).code == EXIT_FAILED
    assert world.held()
    return halt


def test_a_restart_in_the_session_stores_the_halt_owed_at_once(world: World) -> None:
    halt = _stand_in_owed(world)
    _refusing(world, lambda call, key: False)
    world.timer.at = OPEN + timedelta(minutes=30)
    ticks = world.ticks
    assert world.supervisor().run(TODAY).code == EXIT_HALTED and _stop_of(world) is None
    # Stored before the first tick, not at the stop after the close.
    assert world.ticks == ticks
    assert decode(world.blob(halt), RunHalt).halted_at == OPEN + timedelta(minutes=30)


def test_a_stand_in_written_while_the_run_is_watched_halts_it_at_the_stop(world: World) -> None:
    from ithildinruntime.runtime.supervisor import OWED, RUN_HALT_CAUSE

    world.opened()
    world.ran()
    world.results()
    world.timer.at = CLOSE
    stand_in = StrategyHalt(
        RUN_RECORD_FORMAT, ACCOUNT, CHAN, RUN_HALT_CAUSE, f"{OWED}late", TODAY.isoformat(), CLOSE
    )
    key = strategy_halt_key(ACCOUNT, CHAN, COMPONENT, RUN_HALT_CAUSE, CLOSE, 1)

    def write_once(world: World) -> None:
        if world.blob(key) is None:
            world.put(key, encode(stand_in))

    # It lands after the watch's first read, so only the stop's read finds it.
    world.on_tick = write_once
    assert world.supervisor().run(TODAY).code == EXIT_HALTED and _stop_of(world) is None
    stored = decode(world.blob(run_halt_key(DEPLOYMENT, TODAY.isoformat())), RunHalt)
    assert stored.reason == "late"


def test_a_stand_in_that_cannot_be_read_halts_the_run_naming_its_key(world: World) -> None:
    from ithildinruntime.runtime.supervisor import RUN_HALT_CAUSE

    world.opened()
    world.ran()
    world.results()
    key = strategy_halt_key(ACCOUNT, CHAN, COMPONENT, RUN_HALT_CAUSE, OPEN, 1)
    world.put(key, b"not json")
    assert world.supervisor().run(TODAY).code == EXIT_HALTED
    assert _stop_of(world) is None
    stored = decode(world.blob(run_halt_key(DEPLOYMENT, TODAY.isoformat())), RunHalt)
    assert f"the halt at {key} cannot be read" in stored.reason


def test_a_stand_in_for_an_earlier_runs_halt_leaves_todays_stop_alone(world: World) -> None:
    from ithildinruntime.runtime.supervisor import OWED, RUN_HALT_CAUSE

    world.opened()
    world.ran()
    world.results()
    earlier = StrategyHalt(
        RUN_RECORD_FORMAT, ACCOUNT, CHAN, RUN_HALT_CAUSE, f"{OWED}late", "2026-10-01", CLOSE
    )
    key = strategy_halt_key(ACCOUNT, CHAN, COMPONENT, RUN_HALT_CAUSE, OPEN, 1)
    world.put(key, encode(earlier))
    # Today's run owes no halt, so it stores its stop, and the earlier halt stays named.
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED and _stop_of(world) is not None
    assert world.blob(run_halt_key(DEPLOYMENT, TODAY.isoformat())) is None
    assert any("still held" in a for a in world.alarms())


@pytest.mark.parametrize("pulled", ["set", "unreadable"])
def test_an_unsettled_cancel_under_a_pulled_switch_says_to_cancel_every_open_order(
    world: World, monkeypatch, pulled: str
) -> None:
    """The switch cancels legs of a whole pair on purpose, so the pair's rule is not the step.

    A switch the supervisor cannot read reads as pulled, as rule 10 says.
    """
    at = DECIDED[TODAY]
    order, partner = planned(1, 5, at=at), planned(2, 3, at=at)
    world.opened()
    world.ran()
    add(world.journal, decision(order, partner, at=at, read=2))
    decided = world.journal.head().seq
    for one, broker in ((order, "b1"), (partner, "b2")):
        for record in route("Acknowledged", one, decided=decided, broker=broker):
            world.journal.record(world.journal.view(), placed(world.journal, record), at)
    asked = cancel(order.client_order_id, "b1", 1, decided)
    world.journal.record(world.journal.view(), asked, CLOSE - timedelta(minutes=20))
    if pulled == "set":
        data = b'{"pulled": "drill"}'
        world.store.create(kill_switch_key(ACCOUNT), data, sha256_of(data))
    else:
        real = world.store.head

        def head(key):
            if key == kill_switch_key(ACCOUNT):
                raise StoreUnavailable(key, "AccessDenied")
            return real(key)

        monkeypatch.setattr(world.store, "head", head)
    world.timer.at = CLOSE - timedelta(minutes=17)
    world.most_ticks = 1
    world.supervisor().run(TODAY)
    (alarm,) = [one for one in world.alarms() if "the cancel of" in one]
    if pulled == "set":
        pulled_step = (
            "The account's kill switch is pulled, so on the broker's site cancel b1 to buy 5"
        )
        assert pulled_step in alarm
        assert "every other order still open in the account at once" in alarm
        assert "leave the rest to fill" not in alarm
    else:
        # A switch it cannot read reads as pulled, and the page says it could not read it.
        unread = "The account's kill switch could not be read (kill switch unreadable: Store"
        assert unread in alarm
        assert "which reads as pulled, so on the broker's site cancel b1 to buy 5" in alarm
        assert "leave the rest to fill" not in alarm
        assert "AccessDenied" not in alarm


def test_an_unsettled_cancel_with_no_switch_keeps_the_pairs_rule(world: World) -> None:
    at = DECIDED[TODAY]
    order, partner = planned(1, 5, at=at), planned(2, 3, at=at)
    world.opened()
    world.ran()
    add(world.journal, decision(order, partner, at=at, read=2))
    decided = world.journal.head().seq
    for one, broker in ((order, "b1"), (partner, "b2")):
        for record in route("Acknowledged", one, decided=decided, broker=broker):
            world.journal.record(world.journal.view(), placed(world.journal, record), at)
    asked = cancel(order.client_order_id, "b1", 1, decided)
    world.journal.record(world.journal.view(), asked, CLOSE - timedelta(minutes=20))
    heads: list[str] = []
    real = world.store.head

    def counted(key):
        heads.append(key)
        return real(key)

    world.store.head = counted  # type: ignore[method-assign]
    # Before any cancel's deadline the supervisor reads no switch at all.
    world.timer.at = CLOSE - timedelta(minutes=19)
    world.most_ticks = 1
    world.supervisor().run(TODAY)
    assert kill_switch_key(ACCOUNT) not in heads
    world.timer.at = CLOSE - timedelta(minutes=17)
    world.supervisor().run(TODAY)
    (alarm,) = [one for one in world.alarms() if "the cancel of" in one]
    assert "kill switch" not in alarm
    assert "leave the rest to fill" in alarm
    assert kill_switch_key(ACCOUNT) in heads


@pytest.mark.parametrize("mode", [Mode.PAPER, Mode.SHADOW])
def test_an_unsettled_cancels_page_names_no_site_on_shadow_and_the_pairs_rule_elsewhere(
    world: World, mode: Mode
) -> None:
    """Shadow's simulated broker has no site, so the step at the broker is `NO_SITE` there."""
    at = DECIDED[TODAY]
    order, partner = planned(1, 5, at=at), planned(2, 3, at=at)
    world.opened()
    world.ran()
    add(world.journal, decision(order, partner, at=at, read=2))
    decided = world.journal.head().seq
    for one, broker in ((order, "b1"), (partner, "b2")):
        for record in route("Acknowledged", one, decided=decided, broker=broker):
            world.journal.record(world.journal.view(), placed(world.journal, record), at)
    asked = cancel(order.client_order_id, "b1", 1, decided)
    world.journal.record(world.journal.view(), asked, CLOSE - timedelta(minutes=20))
    world.timer.at = CLOSE - timedelta(minutes=17)
    world.most_ticks = 1
    world.supervisor(mode=mode).run(TODAY)
    (alarm,) = [one for one in world.alarms() if "the cancel of" in one]
    if mode is Mode.SHADOW:
        shown = NO_SITE[0].upper() + NO_SITE[1:]
        assert f"{shown}. Every order of the pair has a client order id" in alarm
        assert "On the broker's site" not in alarm
    else:
        assert pair_step(["b1 to buy 5 GLD", "b2 to buy 3 GLD"], ["b1"]) in alarm
        assert NO_SITE[1:] not in alarm


def test_an_unsettled_cancel_names_each_other_leg_of_its_pair(world: World) -> None:
    """Each partner by broker id where the journal holds one, and never another strategy's leg."""
    at = DECIDED[TODAY]
    order = planned(1, 5, at=at)
    placed_partner = planned(2, 3, at=at)
    unsent = planned(3, -4, at=at)
    other = planned(4, 2, strategy="other", at=at)
    world.opened()
    world.ran()
    add(world.journal, decision(order, placed_partner, unsent, other, at=at, read=2))
    decided = world.journal.head().seq
    sent_at = CLOSE - timedelta(minutes=40)
    for one, broker in ((order, "b1"), (placed_partner, "b2")):
        for record in route("Acknowledged", one, decided=decided, broker=broker):
            world.journal.record(world.journal.view(), placed(world.journal, record), sent_at)
    asked = cancel(order.client_order_id, "b1", 1, decided)
    world.journal.record(world.journal.view(), asked, CLOSE - timedelta(minutes=20))
    world.timer.at = CLOSE - timedelta(minutes=17)
    world.most_ticks = 1
    world.supervisor().run(TODAY)
    alarms = [one for one in world.alarms() if "the cancel of" in one]
    (alarm,) = alarms
    names = ["b1 to buy 5 GLD", "b2 to buy 3 GLD", f"{unsent.client_order_id} to sell 4 GLD"]
    assert pair_step(names, ["b1"]) in alarm
    # The cancel has no answer, so no pair reads as whole: a full fill leaves the rest to fill.
    assert "The platform sent or tried to send a cancel of b1, and this page holds no" in alarm
    assert "Where the site shows any leg of the pair fully filled, leave the rest" in alarm
    assert "the pair is whole" not in alarm
    assert other.client_order_id not in alarm.split("The platform's cancel cutoff")[0]


def test_an_unsettled_cancel_of_a_closes_order_asks_for_no_cancel_of_another(world: World) -> None:
    """Each leg of a close stands alone, so the page looks the one order up and names no pair."""
    at = DECIDED[TODAY]
    legs = planned(1, -5, at=at), planned(2, 3, USO, at=at)
    world.opened()
    world.ran()
    started_by = bring_in(world.journal, fill("x::1", "x-1", 5))
    add(world.journal, read(at))
    seq = add(world.journal, close(*legs, fill=started_by, at=at))
    sent_at = CLOSE - timedelta(minutes=40)
    for one, broker in zip(legs, ("b1", "b2"), strict=True):
        for record in route("Acknowledged", one, decided=seq, broker=broker, closing=True):
            world.journal.record(world.journal.view(), placed(world.journal, record), sent_at)
    asked = cancel(legs[0].client_order_id, "b1", 1, seq)
    world.journal.record(world.journal.view(), asked, CLOSE - timedelta(minutes=20))
    world.timer.at = CLOSE - timedelta(minutes=17)
    world.most_ticks = 1
    world.supervisor().run(TODAY)
    (alarm,) = [one for one in world.alarms() if "the cancel of" in one]
    assert "On the broker's site, look up b1 to sell 5 GLD. It closes what" in alarm
    assert "leave it to fill unless the account's kill switch is pulled, which alone" in alarm
    assert "b2" not in alarm and "of the pair" not in alarm and "cancel each one" not in alarm


def test_an_order_of_a_close_in_doubt_past_its_limit_is_left_to_fill(world: World) -> None:
    at = DECIDED[TODAY]
    legs = planned(1, -5, at=at), planned(2, 3, USO, at=at)
    world.opened()
    world.ran()
    started_by = bring_in(world.journal, fill("x::1", "x-1", 5))
    add(world.journal, read(at))
    seq = add(world.journal, close(*legs, fill=started_by, at=at))
    for record in route("InDoubt", legs[0], decided=seq, broker="b1", closing=True):
        world.journal.record(world.journal.view(), placed(world.journal, record), at)
    world.timer.at = CLOSE - timedelta(minutes=1)
    world.most_ticks = 1
    world.supervisor().run(TODAY)
    (alarm,) = [one for one in world.alarms() if "has been in doubt since" in one]
    assert CLOSE_RULE in alarm


# The ping-only plan, #259


HOLIDAY = date(2026, 11, 26)
HALF = date(2026, 11, 27)
# 15:40 in New York, the check's time on a full day, at November's offset.
HOLIDAY_PING = datetime(2026, 11, 26, 20, 40, tzinfo=UTC)
HALF_PING = datetime(2026, 11, 27, 20, 40, tzinfo=UTC)


def _records_pings(world: World, run: str) -> None:
    """Monitoring's record of each ping-only entry, written once the timer reaches it."""

    def tick(world: World) -> None:
        stored = world.blob(plan_key(DEPLOYMENT, run))
        if stored is None:
            return
        for at in decode(stored, Plan).pings:
            if world.timer.at >= at:
                world.put(ping_entry_key(DEPLOYMENT, run, at), b"{}")

    world.on_tick = tick
    # A holiday's run waits from the morning to the afternoon's ping, longer than most tests.
    world.most_ticks = 5000


def test_a_market_holiday_stores_a_plan_of_one_ping_only_entry(world: World) -> None:
    world.timer.at = datetime(2026, 11, 26, 14, 0, tzinfo=UTC)
    _records_pings(world, HOLIDAY.isoformat())
    outcome = world.supervisor().run(HOLIDAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    plan = decode(world.blob(plan_key(DEPLOYMENT, HOLIDAY.isoformat())), Plan)
    assert (plan.decisions, plan.pings) == ((), (HOLIDAY_PING,))
    # The stop waits for monitoring's record of the entry, and for the entry plus the margin.
    assert world.timer.at >= HOLIDAY_PING + STOP_AFTER_CLOSE
    assert world.blob(run_stop_key(DEPLOYMENT, HOLIDAY.isoformat())) is not None


def test_a_holiday_whose_ping_is_never_recorded_stalls_naming_the_entry(world: World) -> None:
    world.timer.at = datetime(2026, 11, 26, 14, 0, tzinfo=UTC)
    world.most_ticks = 5000
    outcome = world.supervisor().run(HOLIDAY)
    assert outcome.code == EXIT_STALLED, outcome.line
    hour = timedelta(minutes=60)
    assert hour <= world.timer.at - HOLIDAY_PING < hour + timedelta(seconds=TICK)
    (alarm,) = world.alarms()
    assert (
        "has not recorded 2026-11-26's ping-only entry at 2026-11-26T20:40Z an hour after it"
        in alarm
    )


def test_an_early_close_waits_for_the_full_days_ping_after_its_decision(world: World) -> None:
    world.timer.at = SESSIONS.session(HALF).open
    _records_pings(world, HALF.isoformat())
    decided = to_utc(HALF, BeforeClose(20), SESSIONS)

    def tick(world: World, records=world.on_tick) -> None:
        records(world)
        if world.timer.at >= decided:
            world.results(day=HALF)

    DECIDED[HALF] = decided
    try:
        world.on_tick = tick
        outcome = world.supervisor().run(HALF)
    finally:
        del DECIDED[HALF]
    assert outcome.code == EXIT_STOPPED, outcome.line
    plan = decode(world.blob(plan_key(DEPLOYMENT, HALF.isoformat())), Plan)
    assert [d.at for d in plan.decisions] == [decided] and plan.pings == (HALF_PING,)
    # The close is 18:00 UTC, and the stop waits past it for the 20:40 ping.
    assert world.timer.at >= HALF_PING + STOP_AFTER_CLOSE


def test_a_machine_changed_on_a_holiday_pages_and_gives_no_time_to_cancel(world: World) -> None:
    world.opened()
    run = HOLIDAY.isoformat()
    holiday = Plan(PLAN_FORMAT, DEPLOYMENT, run, Mode.PAPER, RELEASE, (), (HOLIDAY_PING,))
    world.put(plan_key(DEPLOYMENT, run), encode(holiday))
    _start_on(world, "boot-old", day=HOLIDAY)
    world.timer.at = datetime(2026, 11, 26, 15, 0, tzinfo=UTC)
    _records_pings(world, run)
    outcome = world.supervisor(boot="boot-new").run(HOLIDAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    assert world.pauses() == [] and world.held() == []
    (page,) = _changed_pages(world)
    assert "has no session" not in page and "next session opens" not in page


def test_a_hold_that_cannot_finish_on_a_holiday_holds_at_its_midnight(
    world: World, monkeypatch
) -> None:
    from ithildinruntime.runtime.supervisor import hold

    def broken(*args, **kwargs):
        raise Halt("the journal cannot be read")

    monkeypatch.setattr(hold, "_hold", broken)
    world.timer.at = datetime(2026, 11, 26, 14, 0, tzinfo=UTC)
    outcome = world.supervisor().run(HOLIDAY)
    assert outcome.code == EXIT_HELD, outcome.line
    midnight = datetime(2026, 11, 26, tzinfo=UTC)
    assert world.blob(strategy_halt_key(ACCOUNT, CHAN, COMPONENT, CAUSE, midnight, 1)) is not None


def test_a_date_past_the_session_table_writes_no_plan_and_alarms(world: World) -> None:
    outcome = world.supervisor().run(date(2028, 1, 4))
    assert outcome.code == EXIT_PLAN
    (alarm,) = world.alarms()
    assert "could not tell whether 2028-01-04 needs a run" in alarm
    assert "needs a release with a longer table" in alarm
    assert not (world.root / "runs").exists()


# The session-ready report


def test_the_supervisor_reports_ready_each_minute_once_its_plan_is_stored(world: World) -> None:
    world.opened()
    world.ran()
    world.timer.at = CLOSE - timedelta(minutes=30)
    world.results()
    reports: list[float] = []
    outcome = world.supervisor(ready=lambda: reports.append(world.timer.mono)).run(TODAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    # The first tick reports, and each later report comes a minute after the one before.
    assert reports[0] == 0.0
    assert all(b - a == 60.0 for a, b in zip(reports, reports[1:], strict=False))
    # The run ends at the close plus thirty minutes, once the outcome match has run past every
    # request of the session, an hour on, so 60 reports and the first.
    assert len(reports) == 61


def test_a_failing_report_is_dropped_and_named_once_per_fault(world: World, capsys) -> None:
    world.opened()
    world.ran()
    world.timer.at = CLOSE - timedelta(minutes=10)
    world.results()

    def refused() -> None:
        raise ConnectionError("CloudWatch did not answer")

    outcome = world.supervisor(ready=refused).run(TODAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    lines = [line for line in capsys.readouterr().err.splitlines() if "session-ready" in line]
    assert lines == ["ithildin-supervisor: the session-ready report was not sent: ConnectionError"]


def test_no_report_goes_before_the_plan_is_stored(world: World) -> None:
    world.timer.at = OPEN
    reports: list[int] = []
    outcome = world.supervisor(schedules={CHAN: ()}, ready=lambda: reports.append(1)).run(TODAY)
    assert outcome.code == EXIT_PLAN and reports == []


BEFORE_HOLIDAY = date(2026, 11, 25)


def _holiday_plan(world: World) -> None:
    run = HOLIDAY.isoformat()
    holiday = Plan(PLAN_FORMAT, DEPLOYMENT, run, Mode.PAPER, RELEASE, (), (HOLIDAY_PING,))
    world.put(plan_key(DEPLOYMENT, run), encode(holiday))


def test_an_unclean_holiday_run_is_held_by_the_next_sessions_start(world: World) -> None:
    world.opened()
    world.ran(day=BEFORE_HOLIDAY)
    _holiday_plan(world)
    world.timer.at = SESSIONS.session(HALF).open - timedelta(hours=1)
    world.most_ticks = 3
    world.supervisor().run(HALF)
    (pause,) = world.pauses()
    assert pause.run == HOLIDAY.isoformat() and "stored no stop" in pause.reason
    assert world.blob(strategy_halt_key(ACCOUNT, CHAN, COMPONENT, CAUSE, HOLIDAY_PING, 1))


def test_a_holiday_start_judges_the_session_before_it(world: World) -> None:
    world.opened()
    world.ran(day=BEFORE_HOLIDAY, stopped=False)
    world.timer.at = datetime(2026, 11, 26, 14, 0, tzinfo=UTC)
    world.most_ticks = 3
    world.supervisor().run(HOLIDAY)
    assert [p.run for p in world.pauses()] == [BEFORE_HOLIDAY.isoformat()]


def test_a_clean_holiday_run_ends_the_walk(world: World) -> None:
    world.opened()
    world.ran(day=BEFORE_HOLIDAY, stopped=False)
    _holiday_plan(world)
    stop = RunStop(RUN_RECORD_FORMAT, DEPLOYMENT, HOLIDAY.isoformat(), RELEASE, HOLIDAY_PING)
    world.put(run_stop_key(DEPLOYMENT, HOLIDAY.isoformat()), encode(stop))
    world.timer.at = SESSIONS.session(HALF).open - timedelta(hours=1)
    world.most_ticks = 3
    world.supervisor().run(HALF)
    assert world.pauses() == []


def test_a_fridays_unclean_run_is_held_on_monday_across_the_weekend(world: World) -> None:
    world.opened()
    friday, monday = date(2026, 11, 20), date(2026, 11, 23)
    world.ran(day=friday, stopped=False)
    world.timer.at = SESSIONS.session(monday).open - timedelta(hours=1)
    world.most_ticks = 3
    world.supervisor().run(monday)
    assert [p.run for p in world.pauses()] == [friday.isoformat()]


def test_an_account_opened_before_mondays_open_judges_fridays_run(world: World) -> None:
    # Opened at 13:00 UTC on Monday, before the open, the account's opening session is Friday's,
    # so the walk reaches Friday rather than stopping at Monday's calendar day.
    friday, monday = date(2026, 11, 20), date(2026, 11, 23)
    _opened_on(world, datetime(2026, 11, 23, 13, 0, tzinfo=UTC))
    world.ran(day=friday, stopped=False)
    world.timer.at = SESSIONS.session(monday).open - timedelta(hours=1)
    world.most_ticks = 3
    world.supervisor().run(monday)
    assert [p.run for p in world.pauses()] == [friday.isoformat()]


def test_an_early_closes_unclean_run_is_held_at_its_decision_not_its_ping(world: World) -> None:
    world.opened(decided=False)
    run = HALF.isoformat()
    decided = to_utc(HALF, BeforeClose(20), SESSIONS)
    plan = Plan(
        PLAN_FORMAT,
        DEPLOYMENT,
        run,
        Mode.PAPER,
        RELEASE,
        (PlanDecision(decided, (CHAN,)),),
        (HALF_PING,),
    )
    world.put(plan_key(DEPLOYMENT, run), encode(plan))
    monday = date(2026, 11, 30)
    world.timer.at = SESSIONS.session(monday).open - timedelta(hours=1)
    world.most_ticks = 3
    world.supervisor().run(monday)
    assert world.blob(strategy_halt_key(ACCOUNT, CHAN, COMPONENT, CAUSE, decided, 1))


def test_an_early_closes_missing_result_stalls_an_hour_after_the_close(world: World) -> None:
    world.timer.at = SESSIONS.session(HALF).open
    _records_pings(world, HALF.isoformat())
    decided = to_utc(HALF, BeforeClose(20), SESSIONS)
    DECIDED[HALF] = decided
    records = world.on_tick

    def tick(world: World) -> None:
        records(world)
        if world.timer.at >= decided:
            world.results(day=HALF, stages=BUT_SEND)

    try:
        world.on_tick = tick
        outcome = world.supervisor().run(HALF)
    finally:
        del DECIDED[HALF]
    assert outcome.code == EXIT_STALLED, outcome.line
    close = SESSIONS.session(HALF).close
    hour = timedelta(minutes=60)
    # 19:00 UTC, not an hour after the 20:40 ping-only entry, which is not even due yet.
    assert hour <= world.timer.at - close < hour + timedelta(seconds=TICK)
    (alarm,) = world.alarms()
    assert "execution/send at 2026-11-27T17:40Z an hour after the close" in alarm
    assert "ping-only" not in alarm


def test_a_store_that_does_not_answer_for_a_ping_only_record_stores_no_stop(
    world: World, monkeypatch
) -> None:
    world.timer.at = datetime(2026, 11, 26, 14, 0, tzinfo=UTC)
    _records_pings(world, HOLIDAY.isoformat())
    exists = world.storage.exists
    answered = {"after": HOLIDAY_PING + timedelta(minutes=30)}

    def flaky(key: str) -> bool:
        if "/monitoring/pings/" in key and world.timer.at < answered["after"]:
            raise Halt("the store did not answer")
        return exists(key)

    monkeypatch.setattr(world.storage, "exists", flaky)
    outcome = world.supervisor().run(HOLIDAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    # The record was written at 20:40, but no stop is stored until the store answers for it.
    assert world.timer.at >= answered["after"]


def test_a_market_holiday_reports_ready_on_its_first_tick(world: World) -> None:
    # A weekday holiday's plan holds a ping-only entry and no decision, and the session-ready
    # check still expects its report that morning.
    world.timer.at = datetime(2026, 11, 26, 14, 0, tzinfo=UTC)
    _records_pings(world, HOLIDAY.isoformat())
    reports: list[float] = []
    outcome = world.supervisor(ready=lambda: reports.append(world.timer.mono)).run(HOLIDAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    assert reports[:1] == [0.0]


def test_a_failing_report_names_each_fault_again_after_one_goes(world: World, capsys) -> None:
    world.opened()
    world.ran()
    world.timer.at = CLOSE - timedelta(minutes=10)
    world.results()
    calls = {"n": 0}

    def flaky() -> None:
        calls["n"] += 1
        if calls["n"] != 2:
            raise ConnectionError("CloudWatch did not answer")

    outcome = world.supervisor(ready=flaky).run(TODAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    lines = [line for line in capsys.readouterr().err.splitlines() if "session-ready" in line]
    # The first fault, then a report that went, then the fault again, named a second time.
    assert len(lines) == 2


def test_a_session_day_whose_every_decision_drops_runs_as_ping_only_entries(world: World) -> None:
    from datetime import time

    from ithildinruntime.core import ExchangeTime

    # 2026-11-27 closes at 13:00 New York time, so a decision at 15:40 there drops, and the
    # check still expects its 15:40 ping.
    world.timer.at = SESSIONS.session(HALF).open
    _records_pings(world, HALF.isoformat())
    late = {CHAN: (ExchangeTime(time(15, 40)),)}
    outcome = world.supervisor(schedules=late).run(HALF)
    assert outcome.code == EXIT_STOPPED, outcome.line
    plan = decode(world.blob(plan_key(DEPLOYMENT, HALF.isoformat())), Plan)
    assert (plan.decisions, plan.pings) == ((), (HALF_PING,))


def test_each_unrecorded_ping_only_entry_stalls_an_hour_after_its_own_time(world: World) -> None:
    run = HOLIDAY.isoformat()
    early = datetime(2026, 11, 26, 15, 0, tzinfo=UTC)
    later = HOLIDAY_PING
    from datetime import time

    from ithildinruntime.core import ExchangeTime

    # A schedule of 10:00 and close−20 gives the holiday two entries, 15:00 and 20:40 UTC, and
    # monitoring records only the later.
    two = {CHAN: (ExchangeTime(time(10, 0)), BeforeClose(20))}

    def tick(world: World) -> None:
        if world.timer.at >= later:
            world.put(ping_entry_key(DEPLOYMENT, run, later), b"{}")

    world.on_tick = tick
    world.most_ticks = 5000
    world.timer.at = datetime(2026, 11, 26, 14, 0, tzinfo=UTC)
    outcome = world.supervisor(schedules=two).run(HOLIDAY)
    assert outcome.code == EXIT_STALLED, outcome.line
    hour = timedelta(minutes=60)
    assert hour <= world.timer.at - early < hour + timedelta(seconds=TICK)
    (alarm,) = world.alarms()
    assert "ping-only entry at 2026-11-26T15:00Z an hour after it" in alarm
    # The later entry is not yet due an hour, so the alarm leaves it out.
    assert "2026-11-26T20:40Z" not in alarm


def test_a_start_after_two_overdue_entries_names_both(world: World) -> None:
    from datetime import time

    from ithildinruntime.core import ExchangeTime

    # The holiday's entries are 15:00 and 20:40 UTC, and the supervisor starts at 21:45 with
    # neither recorded, so both are past their hour on the first tick.
    two = {CHAN: (ExchangeTime(time(10, 0)), BeforeClose(20))}
    world.timer.at = datetime(2026, 11, 26, 21, 45, tzinfo=UTC)
    outcome = world.supervisor(schedules=two).run(HOLIDAY)
    assert outcome.code == EXIT_STALLED, outcome.line
    (alarm,) = world.alarms()
    assert "2026-11-26T15:00Z" in alarm and "2026-11-26T20:40Z" in alarm


# #305: a cancel by the broker's id the kill switch's pass left pending


def _row_pending(
    world: World, cancel_at: datetime, client_order_id: str | None = None, day: date = TODAY
) -> str:
    """A `row_cancel` of the broker's "x9", journaled at `cancel_at` on a read of `day`'s decision.

    Only the kill switch's pass sends one, so the switch is pulled.
    """
    add(world.journal, read(DECIDED[day]))
    listed = world.journal.head().seq
    entry = RowCancelEntry("x9", client_order_id, listed, 1, listed)
    world.journal.record(world.journal.view(), entry, cancel_at)
    world.store.create(kill_switch_key(ACCOUNT), b"{}", sha256_of(b"{}"))
    return "x9"


@pytest.mark.parametrize(
    ("cancel_at", "deadline"),
    [
        (CLOSE - timedelta(minutes=20), CLOSE - timedelta(minutes=18)),
        (CLOSE - timedelta(minutes=11), CLOSE - timedelta(minutes=10)),
    ],
    ids=["two minutes come first", "the cancel cutoff comes first"],
)
@pytest.mark.parametrize("step", [-1, 0, 1])
def test_a_pending_cancel_by_the_brokers_id_halts_the_run_only_past_its_deadline(
    world: World, cancel_at: datetime, deadline: datetime, step: int
) -> None:
    """Counted from its own `row_cancel` entry, a minute or more after today's decision."""
    world.opened()
    world.ran()
    broker = _row_pending(world, cancel_at)
    world.timer.at = deadline + timedelta(microseconds=step)
    world.most_ticks = 1
    outcome = world.supervisor().run(TODAY)
    halt = world.blob(run_halt_key(DEPLOYMENT, TODAY.isoformat()))
    if step <= 0:
        assert halt is None and outcome.code == EXIT_ASKED, outcome.line
        return
    assert outcome.code == EXIT_HALTED, outcome.line
    record = decode(halt, RunHalt)
    assert f"the cancel by its id of the broker's {broker}" in record.reason
    assert f"unsettled since {cancel_at:%Y-%m-%d %H:%M:%S} UTC" in record.reason
    assert f"deadline of {deadline:%Y-%m-%d %H:%M:%S} UTC" in record.reason
    # Alarmed as an unsettled cancel, whose page leads with the step at the broker.
    (alarm,) = world.raised()
    assert alarm.cause == "supervisor.cancel-unsettled:paper"
    assert "The account's kill switch is pulled, so on the broker's site cancel x9" in alarm.reason
    assert (
        "makes on its own while the switch is pulled, so where it was released, pulling it again "
        "looks it up" in alarm.reason
    )
    assert "While the switch cannot be read, no pass looks it up until it can" in alarm.reason
    assert alarm.reason.endswith(
        "Where a later session halts on the cancel too, the owner rules on the account"
    )


def test_a_pending_cancel_by_the_brokers_id_of_an_order_in_doubt_says_so(world: World) -> None:
    order = planned(1, 5, at=DECIDED[TODAY])
    world.opened()
    world.ran()
    add(world.journal, decision(order, at=DECIDED[TODAY], read=2))
    for record in route("InDoubt", order, decided=world.journal.head().seq):
        add(world.journal, record)
    _row_pending(world, CLOSE - timedelta(minutes=20), order.client_order_id)
    world.timer.at = CLOSE - timedelta(minutes=17)
    world.most_ticks = 1
    world.supervisor().run(TODAY)
    record = decode(world.blob(run_halt_key(DEPLOYMENT, TODAY.isoformat())), RunHalt)
    assert f"the order {order.client_order_id}, which the journal holds in doubt" in record.reason


def test_a_pending_cancel_by_the_brokers_id_is_not_named_on_the_hold_page(
    world: World,
) -> None:
    world.opened()
    world.ran(stopped=False)
    world.results()
    _row_pending(world, AT)
    world.supervisor().run(TODAY)
    (held,) = [alarm for alarm in world.alarms() if "stays held" in alarm]
    assert "x9" not in held and "each order with a cancel sent" in held


@pytest.mark.parametrize("outcome", ["settled", "refused"])
def test_an_answered_cancel_by_the_brokers_id_halts_nothing_past_its_deadline(
    world: World, outcome: str
) -> None:
    world.opened()
    world.ran()
    _row_pending(world, CLOSE - timedelta(minutes=20))
    asked = world.journal.head().seq
    answer = RowCancelAnswerEntry(asked, outcome, "answered", b"{}", False, CLOSE)
    world.journal.record(world.journal.view(), answer, CLOSE - timedelta(minutes=19))
    world.timer.at = CLOSE - timedelta(minutes=17)
    world.most_ticks = 1
    outcome_ = world.supervisor().run(TODAY)
    assert world.blob(run_halt_key(DEPLOYMENT, TODAY.isoformat())) is None, outcome_.line


def test_an_early_closes_waiting_halts_are_read_only_on_the_tick_that_stores_the_stop(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On an early close the run is past its stall time an hour before its stop is due. A
    waiting instance's halt is read only on a tick where nothing else keeps the stop out, or
    that stalls, so a run that ends clean reads it once, at the stop."""
    world.timer.at = SESSIONS.session(HALF).open
    _records_pings(world, HALF.isoformat())
    decided = to_utc(HALF, BeforeClose(20), SESSIONS)
    DECIDED[HALF] = decided
    records = world.on_tick
    reads: list[datetime] = []
    read_result = world.storage.read_result

    def counted(key: str, at: datetime) -> object:
        if key.endswith("/execution/send/wait-halt.json"):
            reads.append(world.timer.at)
        return read_result(key, at)

    monkeypatch.setattr(world.storage, "read_result", counted)

    def tick(world: World) -> None:
        records(world)
        if world.timer.at >= decided:
            world.results(day=HALF)

    try:
        world.on_tick = tick
        outcome = world.supervisor().run(HALF)
    finally:
        del DECIDED[HALF]
    assert outcome.code == 0, outcome.line
    assert len(reads) == 1, reads


# The restart switches, #651


class Switches:
    """Every restart switch's position, which a test flips, or an error each read raises."""

    def __init__(self, **positions: str) -> None:
        self.positions = {"supervisor": "on", "execution": "on", **positions}
        self.fails: Exception | None = None
        self.reads = 0

    def __call__(self) -> dict[str, str]:
        self.reads += 1
        if self.fails is not None:
            raise self.fails
        return dict(self.positions)


def _beats(world: World) -> list[Heartbeat]:
    keys = world.store.list(heartbeats_prefix(DEPLOYMENT, "supervisor"), None)
    return [read_heartbeat(world.store.get(key)) for key in keys]


def _switch_alarms(world: World) -> list[Alarm]:
    return [a for a in world.raised() if a.cause.startswith("supervisor.restart-switch")]


def _run_beats(world: World, switches: Switches, on_tick=None, ticks: int = 30) -> None:
    world.opened()
    world.ran()
    world.most_ticks = ticks
    world.on_tick = on_tick or (lambda w: None)
    world.supervisor(switches=switches).run(TODAY)


def test_each_beat_carries_every_switchs_position_read_at_most_each_minute(world: World) -> None:
    switches = Switches()
    _run_beats(world, switches)
    beats = _beats(world)
    assert len(beats) >= 2
    assert all(beat.format == HEARTBEAT_FORMAT == 2 for beat in beats)
    assert all(
        beat.restarts == (SwitchPosition("supervisor", "on"), SwitchPosition("execution", "on"))
        for beat in beats
    )
    # Thirty ticks of TICK seconds span this many minutes, and each read waits out a minute.
    assert switches.reads == 1 + int((world.ticks - 1) * TICK // SWITCHES_EVERY)
    assert _switch_alarms(world) == []


def test_a_switch_found_off_at_the_supervisors_start_alarms_naming_its_component(
    world: World,
) -> None:
    _run_beats(world, Switches(execution="off", data="absent", risk="unread"))
    alarms = _switch_alarms(world)
    # Each component's alarm is its own, so a pager holds none as another's repeat.
    assert {a.cause for a in alarms} == {
        f"supervisor.restart-switch:{DEPLOYMENT}:{c}" for c in ("execution", "data", "risk")
    }
    said = " ".join(a.reason for a in alarms)
    assert "the restart switch of execution is off at this supervisor's start" in said
    assert "the restart switch of data is absent from the store at this supervisor's start" in said
    assert "the restart switch of risk is neither on nor off at this supervisor's start" in said
    # A crash takes no restart, apart from execution's, and an absent switch needs the owner.
    by = {a.cause.rsplit(":", 1)[1]: a.reason for a in alarms}
    for component in ("data", "risk"):
        assert "takes no restart, apart from execution's, which comes up halted" in by[component]
    assert "`ithildin restart on` refuses a switch that is absent, so ask the owner" in by["data"]
    assert "apply the environment's bootstrap, which writes it on" in by["data"]
    assert "The next session's start still starts it" in by["execution"]
    assert "Write the switch back on or off" in by["risk"]
    assert all(a.row == RESTART_SWITCH.row for a in alarms)
    # The beat carries each as read.
    assert SwitchPosition("execution", "off") in (_beats(world)[-1].restarts or ())


def test_a_flip_between_reads_alarms_once_and_turning_one_on_says_it_restarts_nothing(
    world: World,
) -> None:
    switches = Switches()

    def flip(w: World) -> None:
        if w.ticks == 10:
            switches.positions["execution"] = "off"
        if w.ticks == 20:
            switches.positions["execution"] = "on"
        if w.ticks == 30:
            switches.positions["execution"] = "off"

    _run_beats(world, switches, flip, ticks=40)
    alarms = _switch_alarms(world)
    reasons = [a.reason for a in alarms]
    assert len(reasons) == 3
    # Each flip has a cause of its own, so a pager that holds a repeat of one cause for
    # fifteen minutes still pages a flip back and a flip off again within them.
    assert len({a.cause for a in alarms}) == 3
    assert all(
        a.cause.startswith(f"supervisor.restart-switch:{DEPLOYMENT}:execution:") for a in alarms
    )
    assert "the restart switch of execution was turned from on to off" in reasons[0]
    assert "apart from execution's, which restarts halted" in reasons[0]
    assert "the restart switch of execution was turned from off to on" in reasons[1]
    assert "Turning it on restarts nothing" in reasons[1]
    assert "the restart switch of execution was turned from on to off" in reasons[2]


def test_a_read_that_fails_again_after_one_succeeds_alarms_again_and_carries_no_positions(
    world: World,
) -> None:
    switches = Switches()

    def weather(w: World) -> None:
        if w.ticks == 10:
            switches.fails = RuntimeError("no answer")
        if w.ticks == 20:
            switches.fails = None
        if w.ticks == 30:
            switches.fails = RuntimeError("no answer")

    _run_beats(world, switches, weather, ticks=40)
    assert len(_switch_alarms(world)) == 2
    beats = _beats(world)
    # The beats after a read that failed carry no positions, never the last ones read.
    assert beats[0].restarts is not None and beats[-1].restarts is None


def test_a_read_that_fails_alarms_once_and_its_beats_carry_no_positions(world: World) -> None:
    switches = Switches()
    switches.fails = RuntimeError("no answer")

    def heal(w: World) -> None:
        if w.ticks == 20:
            switches.fails = None

    _run_beats(world, switches, heal, ticks=40)
    alarms = _switch_alarms(world)
    assert len(alarms) == 1
    assert "the restart switches could not be read: RuntimeError: no answer" in alarms[0].reason
    beats = _beats(world)
    assert beats[0].restarts is None
    # Once a read succeeds, every switch on, nothing more alarms: the first read that
    # succeeded found every switch on, which is no flip.
    assert beats[-1].restarts is not None


def test_a_read_fault_of_another_kind_alarms_again(world: World) -> None:
    """A refusal after a lost connection is a new fault, so it alarms though no read succeeded."""
    from ithildinruntime.runtime.restart_switches import SwitchReadError

    switches = Switches()
    switches.fails = SwitchReadError("EndpointConnectionError")

    def turn(w: World) -> None:
        if w.ticks == 15:
            switches.fails = SwitchReadError("AccessDeniedException")

    _run_beats(world, switches, turn, ticks=30)
    reasons = [a.reason for a in _switch_alarms(world)]
    assert len(reasons) == 2
    assert "EndpointConnectionError" in reasons[0] and "AccessDeniedException" in reasons[1]


def test_the_same_read_fault_after_a_good_read_alarms_again(world: World) -> None:
    switches = Switches()
    switches.fails = RuntimeError("no answer")

    def weather(w: World) -> None:
        if w.ticks == 10:
            switches.fails = None
        if w.ticks == 20:
            switches.fails = RuntimeError("no answer")

    _run_beats(world, switches, weather, ticks=30)
    assert len(_switch_alarms(world)) == 2


def test_a_supervisor_handed_no_read_carries_no_positions(world: World) -> None:
    world.opened()
    world.ran()
    world.most_ticks = 5
    world.supervisor().run(TODAY)
    assert {beat.restarts for beat in _beats(world)} == {None}


def test_a_format_one_beat_still_reads_with_no_positions() -> None:
    old = b'{"at":"2026-12-16T15:00:00.000000Z","format":1,"writer":"supervisor@boot-a"}'
    beat = read_heartbeat(old)
    assert (beat.format, beat.writer, beat.restarts) == (1, "supervisor@boot-a", None)


@pytest.mark.parametrize("mode", [Mode.SHADOW, Mode.PAPER])
def test_the_step_for_a_plan_of_other_strategies_cancels_between_stop_and_start(
    mode: Mode,
) -> None:
    """The stop ends execution, so no order is sent after it, and no cancel is served."""
    step = run_again_for_the_plans(mode)
    look, stop = step.find("cancel each order still open"), step.find("ithildin-stop.service")
    start = step.find("ithildin-start.service")
    assert 0 < stop < start and (look == -1 if mode is Mode.SHADOW else stop < look < start)
