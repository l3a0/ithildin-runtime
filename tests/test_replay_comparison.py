"""The comparison of each session's orders with a replay of the same day, over a folder store.

`monitoring/replay.py` says what the comparison holds and when it is written.
The tests store the results the send stage and its inputs would store, run the
comparison's stage on them, and read what it stored and paged. A decision whose
send stage read every input is not compared until #390's replay lands, so these
tests hold only the match from a halted input, and every way a decision reads
as not compared.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from ithildinruntime.core import (
    DATA_STAGE,
    MONITORING_STAGE,
    RECOVER_STAGE,
    REPLAY_OUTPUT,
    REPLAY_STAGE,
    SEND_STAGE,
    BeforeClose,
    BlobHeader,
    DecisionResult,
    HaltRecord,
    Mode,
    build_plan,
    decode_output,
    output_key,
    result_key,
)
from ithildinruntime.monitoring import (
    REPLAY_HALT,
    REPLAY_SLOW,
    REPLAY_UNCOMPARED,
    Compared,
    ReplayResult,
    ReplayStage,
)
from ithildinruntime.runtime.monitoring_worker import REPLAY_ROW, REPLAY_SLOW_AFTER
from tests.test_daily_report import TABLE
from tests.test_monitoring import DEPLOYMENT, RELEASE, World, _Item

# A full Monday, and the stages the send stage reads, in its row's order.
MONDAY = date(2026, 11, 30)
INPUTS = TABLE.stage(SEND_STAGE).inputs
RECOVER_HALT = "no broker is built on shadow until #150 is closed"


class Day:
    """One session's run: its plan, the results its stages stored, and the comparison's."""

    def __init__(self, world: World, day: date = MONDAY) -> None:
        self.world = world
        self.plan = build_plan(
            deployment=DEPLOYMENT,
            mode=Mode.SHADOW,
            release=RELEASE,
            schedules={"chan_bollinger": (BeforeClose(20),)},
            first=day,
            last=day,
        ).plan
        self.run = self.plan.run
        (self.last,) = (d.at for d in self.plan.decisions)
        # A second decision earlier in the same session, which a test adds where it needs two.
        self.early = self.last - timedelta(minutes=5)

    def header(self, stage: str, at: datetime) -> BlobHeader:
        return BlobHeader(
            format=1,
            deployment=DEPLOYMENT,
            run=self.run,
            stage=stage,
            kind=str(TABLE.stage(stage).kind),
            decision_at=at,
            inputs={},
            release=RELEASE,
            config_hashes=TABLE.hashes_for(stage),
        )

    def store(self, stage: str, at: datetime, halt: str | None = None) -> None:
        record = None if halt is None else HaltRecord(halt, None, (), (), ())
        result = DecisionResult(self.header(stage, at), (), record)
        self.world.storage.put_result(result_key(DEPLOYMENT, self.run, at, stage), result)

    def halted_at_recover(self, at: datetime) -> None:
        """What shadow stores today: recover halts with no broker, and send passes it on."""
        for stage in INPUTS:
            self.store(stage, at, RECOVER_HALT if stage == RECOVER_STAGE else None)
        self.store(SEND_STAGE, at, f"{RECOVER_STAGE} halted: {RECOVER_HALT}")

    def read_everything(self, at: datetime, send_halt: str | None = None) -> None:
        """Every input stored a result, so the send stage may have planned orders."""
        for stage in INPUTS:
            self.store(stage, at)
        self.store(SEND_STAGE, at, send_halt)

    def stage(
        self,
        decisions: tuple[datetime, ...] | None = None,
        *,
        took: timedelta = timedelta(seconds=3),
        compares: bool = True,
    ) -> ReplayStage:
        return ReplayStage(
            self.world.storage,
            pages=self.world.pages,
            stage=REPLAY_STAGE,
            kind=REPLAY_ROW.kind,
            decisions=(self.last,) if decisions is None else decisions,
            send=SEND_STAGE,
            send_inputs=INPUTS,
            deployment=DEPLOYMENT,
            run=self.run,
            release=RELEASE,
            config_hashes=TABLE.hashes_for(REPLAY_STAGE),
            now=_times(self.last, took),
            slow_after=REPLAY_SLOW_AFTER,
            compares=compares,
        )

    def compare(self, at: datetime, stage: ReplayStage | None = None) -> DecisionResult:
        return (stage or self.stage())(_Item(at), lambda: None)

    def written(self, at: datetime) -> ReplayResult:
        key = output_key(DEPLOYMENT, self.run, at, REPLAY_STAGE, REPLAY_OUTPUT)
        file = decode_output(self.world.store.get(key), ReplayResult)
        assert len(file.entries) == 1
        return file.entries[0]


def _times(at: datetime, took: timedelta) -> Callable[[], datetime]:
    """A clock that reads `at` and then `took` later, as one comparison's start and end."""
    readings = iter((at, at + took))
    return lambda: next(readings)


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def pages(world: World) -> list[str]:
    return [a.row for a in world.channel.alarms]


# The row


def test_the_row_reads_the_send_stage_and_runs_last_and_monitoring_reads_none_of_it() -> None:
    assert REPLAY_ROW.inputs == (SEND_STAGE,) and REPLAY_ROW.component == "monitoring"
    assert TABLE.stage(REPLAY_STAGE) == REPLAY_ROW
    assert TABLE.stages[-1] == REPLAY_ROW
    assert REPLAY_STAGE not in TABLE.stage(MONITORING_STAGE).inputs


def test_its_bound_is_half_the_time_from_the_close_to_the_stall() -> None:
    assert REPLAY_SLOW_AFTER == timedelta(minutes=30)


# The comparison


def test_a_session_shadow_halted_at_recover_matches_with_no_orders_on_either_side(
    world: World,
) -> None:
    day = Day(world)
    stage = day.stage((day.early, day.last))
    for at in (day.early, day.last):
        day.halted_at_recover(at)
    early = day.compare(day.early, stage)
    assert early.halt is None and early.outputs == ()
    assert not world.storage.exists(
        output_key(DEPLOYMENT, day.run, day.early, REPLAY_STAGE, REPLAY_OUTPUT)
    )
    result = day.compare(day.last, stage)
    assert result.halt is None and len(result.outputs) == 1
    written = day.written(day.last)
    assert written.session == MONDAY and written.release == RELEASE
    assert written.replayed == 0 and written.ended_at - written.started_at == timedelta(seconds=3)
    assert [d.decision_at for d in written.decisions] == [day.early, day.last]
    assert all(d.end is Compared.MATCHED for d in written.decisions) and written.matched
    assert f"{RECOVER_STAGE} stored a halt" in written.decisions[0].why
    assert RECOVER_HALT in written.decisions[0].why
    assert pages(world) == []


@pytest.mark.parametrize("stage", INPUTS)
def test_a_halt_of_any_input_of_the_send_stage_explains_the_decision(
    world: World, stage: str
) -> None:
    day = Day(world)
    for each in INPUTS:
        day.store(each, day.last, "it halted" if each == stage else None)
    day.store(SEND_STAGE, day.last, f"{stage} halted: it halted")
    day.compare(day.last)
    (only,) = day.written(day.last).decisions
    assert only.end is Compared.MATCHED and f"{stage} stored a halt" in only.why
    assert pages(world) == []


def test_a_send_stage_that_read_every_input_is_not_compared_and_pages_once(
    world: World,
) -> None:
    day = Day(world)
    day.read_everything(day.last)
    assert day.compare(day.last).halt is None
    written = day.written(day.last)
    (only,) = written.decisions
    assert only.end is Compared.UNCOMPARED and "#390" in only.why and not written.matched
    assert pages(world) == [REPLAY_UNCOMPARED.row]
    reason = world.channel.alarms[0].reason
    assert "did not compare 1 of 1 decisions" in reason and "promotion counts none" in reason
    # Another instance's run of the stage pages nothing more.
    day.compare(day.last)
    assert len(world.channel.alarms) == 1


def test_a_send_stage_that_halted_after_reading_every_input_is_not_compared(
    world: World,
) -> None:
    day = Day(world)
    day.read_everything(day.last, send_halt="the claim is another call's")
    day.compare(day.last)
    (only,) = day.written(day.last).decisions
    assert only.end is Compared.UNCOMPARED
    assert pages(world) == [REPLAY_UNCOMPARED.row]


def test_one_decision_not_compared_spoils_a_session_whose_others_match(world: World) -> None:
    day = Day(world)
    day.halted_at_recover(day.early)
    day.read_everything(day.last)
    day.compare(day.last, day.stage((day.early, day.last)))
    written = day.written(day.last)
    assert [d.end for d in written.decisions] == [Compared.MATCHED, Compared.UNCOMPARED]
    assert not written.matched
    assert "did not compare 1 of 2 decisions" in world.channel.alarms[0].reason


def test_a_send_result_that_is_not_stored_is_not_compared(world: World) -> None:
    day = Day(world)
    day.halted_at_recover(day.last)
    day.halted_at_recover(day.early)
    (world.root / result_key(DEPLOYMENT, day.run, day.early, SEND_STAGE)).unlink()
    day.compare(day.last, day.stage((day.early, day.last)))
    first, last = day.written(day.last).decisions
    assert first.end is Compared.UNCOMPARED and "is not stored" in first.why
    assert last.end is Compared.MATCHED
    assert pages(world) == [REPLAY_UNCOMPARED.row]


def test_an_input_it_cannot_read_is_not_compared(world: World) -> None:
    day = Day(world)
    day.halted_at_recover(day.last)
    key = result_key(DEPLOYMENT, day.run, day.last, DATA_STAGE)
    (world.root / key).write_bytes(b"not a decision result")
    day.compare(day.last)
    (only,) = day.written(day.last).decisions
    assert only.end is Compared.UNCOMPARED and key in only.why
    assert pages(world) == [REPLAY_UNCOMPARED.row]


def test_a_redelivered_event_writes_nothing_new(world: World) -> None:
    day = Day(world)
    day.halted_at_recover(day.last)
    first = day.compare(day.last)
    key = output_key(DEPLOYMENT, day.run, day.last, REPLAY_STAGE, REPLAY_OUTPUT)
    stored = world.store.get(key)
    again = day.compare(day.last, day.stage(took=timedelta(hours=2)))
    assert again == first and world.store.get(key) == stored
    # The stored result stands, so the second attempt's slower time pages nothing.
    assert pages(world) == []


def test_a_comparison_that_cannot_be_stored_halts_and_pages(world: World) -> None:
    day = Day(world)
    day.halted_at_recover(day.last)
    world.store.refused = output_key(DEPLOYMENT, day.run, day.last, REPLAY_STAGE, REPLAY_OUTPUT)
    result = day.compare(day.last)
    assert result.halt is not None
    assert pages(world) == [REPLAY_HALT.row]
    assert "no comparison of that session is written" in world.channel.alarms[0].reason


def test_a_comparison_past_its_bound_pages_once_and_one_at_it_does_not(world: World) -> None:
    day = Day(world)
    day.halted_at_recover(day.last)
    day.compare(day.last, day.stage(took=REPLAY_SLOW_AFTER))
    assert pages(world) == []
    later = Day(world, date(2026, 12, 1))
    later.halted_at_recover(later.last)
    later.compare(later.last, later.stage(took=REPLAY_SLOW_AFTER + timedelta(seconds=1)))
    assert pages(world) == [REPLAY_SLOW.row]
    assert "took 1801 seconds over 0 decisions replayed" in world.channel.alarms[0].reason


def test_a_backtest_compares_nothing(world: World) -> None:
    day = Day(world)
    result = day.compare(day.last, day.stage(compares=False))
    assert result.halt is None and result.outputs == ()
    assert pages(world) == []


def test_a_session_of_no_decisions_never_reads_as_matched() -> None:
    at = datetime(2026, 11, 30, 20, 40, tzinfo=UTC)
    empty = ReplayResult(MONDAY, RELEASE, at, at, 0, ())
    assert not empty.matched


# The worker's wiring


@pytest.mark.parametrize(("mode", "compares"), [(Mode.SHADOW, True), (Mode.BACKTEST, False)])
def test_the_worker_runs_the_comparison_and_compares_outside_a_backtest(
    world: World, mode: Mode, compares: bool
) -> None:
    from ithildinruntime.runtime.monitoring_worker import MonitoringWorker

    day = Day(world)
    made = MonitoringWorker(
        mode=mode,
        storage=world.storage,
        store=world.store,
        alerts=world.channel,
        timer=world.timer,
        clock=None,
        plan=day.plan,
        deployment=DEPLOYMENT,
        table=TABLE,
        record=world.lines.append,
    )
    handler = made.handlers[REPLAY_STAGE]
    assert isinstance(handler, ReplayStage)
    day.read_everything(day.last)
    result = handler(_Item(day.last), lambda: None)
    assert (len(result.outputs) == 1) is compares
    assert (pages(world) == [REPLAY_UNCOMPARED.row]) is compares
