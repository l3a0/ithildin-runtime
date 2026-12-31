"""The comparison of each session's orders with a replay of the same day, over a folder store.

`monitoring/replay.py` says what the comparison holds and when it is written.
The tests store the results the send stage and its inputs would store, run the
comparison's stage on them, and read what it stored and paged. These stages are
built with no replayer, so a decision whose send stage read every input is not
compared, and these tests hold the match from a halted input and every way a
decision reads as not compared. `tests/test_replay.py` holds the replay itself.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from ithildinruntime.core import (
    DATA_STAGE,
    MONITORING_STAGE,
    RECOVER_STAGE,
    REPLAY_OUTPUT,
    REPLAY_STAGE,
    REPORT_STAGE,
    SEND_STAGE,
    BeforeClose,
    BlobHeader,
    DecisionResult,
    HaltRecord,
    Mode,
    StoreUnavailable,
    build_plan,
    decode_output,
    output_key,
    result_key,
    sha256_of,
)
from ithildinruntime.monitoring import (
    PAPER_UNCOMPARED,
    REPLAY_HALT,
    REPLAY_SLOW,
    REPLAY_UNCOMPARED,
    Compared,
    PaperReplayStage,
    ReplayResult,
    ReplayStage,
)
from ithildinruntime.runtime.monitoring_worker import REPLAY_ROW, REPLAY_SLOW_AFTER
from tests.test_daily_report import TABLE
from tests.test_monitoring import DEPLOYMENT, RELEASE, Timer, World, _Item

# A full Monday, and the stages the send stage reads, in its row's order.
MONDAY = date(2026, 11, 30)
INPUTS = TABLE.stage(SEND_STAGE).inputs
RECOVER_HALT = "no broker is built on shadow until #150 is closed"
# What shadow's send stage stores: it halts on its own missing broker before it reads an input.
SEND_HALT = RECOVER_HALT


class Day:
    """One session's run: its plan, the results its stages stored, and the comparison's."""

    def __init__(
        self, world: World, day: date = MONDAY, times: tuple[BeforeClose, ...] = (BeforeClose(20),)
    ) -> None:
        self.world = world
        self.plan = build_plan(
            deployment=DEPLOYMENT,
            mode=Mode.SHADOW,
            release=RELEASE,
            schedules={"chan_bollinger": times},
            first=day,
            last=day,
        ).plan
        self.run = self.plan.run
        self.last = self.plan.decisions[-1].at
        # A decision earlier in the same session: the plan's, or one a test adds where it needs two.
        planned = [d.at for d in self.plan.decisions]
        self.early = planned[0] if len(planned) > 1 else self.last - timedelta(minutes=5)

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
        self.store(SEND_STAGE, at, SEND_HALT)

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
        clock = _Clock(self.last, took)
        return ReplayStage(
            self.world.storage,
            pages=self.world.pages,
            stage=REPLAY_STAGE,
            kind=REPLAY_ROW.kind,
            decisions=(self.last,) if decisions is None else decisions,
            ran={},
            send=SEND_STAGE,
            send_inputs=INPUTS,
            holders=(),
            deployment=DEPLOYMENT,
            run=self.run,
            release=RELEASE,
            config_hashes=TABLE.hashes_for(REPLAY_STAGE),
            now=clock.now,
            monotonic=clock.monotonic,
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


class _Clock:
    """Each clock reads its start and then `took` later, as one comparison's start and end.

    The wall clock steps back an hour in between, as a time service can step it, so only
    the monotonic clock says how long the comparison took.
    """

    def __init__(self, at: datetime, took: timedelta) -> None:
        self._walls = iter((at, at - timedelta(hours=1)))
        self._ticks = iter((100.0, 100.0 + took.total_seconds()))

    def now(self) -> datetime:
        return next(self._walls)

    def monotonic(self) -> float:
        return next(self._ticks)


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
    assert written.replayed == 0 and written.seconds == 3
    assert [d.decision_at for d in written.decisions] == [day.early, day.last]
    assert all(d.end is Compared.MATCHED for d in written.decisions)
    assert f"{RECOVER_STAGE} stored a halt" in written.decisions[0].why
    assert RECOVER_HALT in written.decisions[0].why
    assert pages(world) == []
    # The file names each result it was judged from, by its key and the SHA-256 of its bytes.
    key = output_key(DEPLOYMENT, day.run, day.last, REPLAY_STAGE, REPLAY_OUTPUT)
    named = decode_output(world.store.get(key), ReplayResult).header.inputs
    for at in (day.early, day.last):
        for stage in (SEND_STAGE, DATA_STAGE, RECOVER_STAGE):
            read = result_key(DEPLOYMENT, day.run, at, stage)
            assert named[read] == sha256_of(world.store.get(read))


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
    assert only.end is Compared.UNCOMPARED
    assert "names no account or no folder to replay the decision in" in only.why
    assert pages(world) == [REPLAY_UNCOMPARED.row]
    reason = world.channel.alarms[0].reason
    assert "did not compare 1 of 1 decisions" in reason
    assert "promotion holds that session's digest" in reason
    # Another instance's run of the stage pages nothing more.
    day.compare(day.last)
    assert len(world.channel.alarms) == 1


def test_a_send_stage_with_no_halt_beside_a_halted_input_is_not_compared(world: World) -> None:
    # The send stage passes each input's halt on, so this needs a store no run leaves, and a
    # send stage that may have sent orders must still never read as a match.
    day = Day(world)
    for stage in INPUTS:
        day.store(stage, day.last, RECOVER_HALT if stage == RECOVER_STAGE else None)
    day.store(SEND_STAGE, day.last)
    day.compare(day.last)
    (only,) = day.written(day.last).decisions
    assert only.end is Compared.UNCOMPARED
    assert pages(world) == [REPLAY_UNCOMPARED.row]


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
    reason = world.channel.alarms[0].reason
    assert "did not compare 1 of 2 decisions" in reason
    assert f"{day.last:%Y-%m-%dT%H:%M}Z: {written.decisions[1].why}" in reason


def test_the_page_names_the_first_decision_not_compared(world: World) -> None:
    day = Day(world)
    day.read_everything(day.early)
    day.read_everything(day.last, send_halt="the claim is another call's")
    (world.root / result_key(DEPLOYMENT, day.run, day.early, DATA_STAGE)).unlink()
    day.compare(day.last, day.stage((day.early, day.last)))
    first, _ = day.written(day.last).decisions
    reason = world.channel.alarms[0].reason
    assert "did not compare 2 of 2 decisions" in reason
    assert f"The first, at {day.early:%Y-%m-%dT%H:%M}Z: {first.why}" in reason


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
    reason = world.channel.alarms[0].reason
    assert "no comparison of that session is written" in reason
    assert reason.endswith(result.halt.reason)
    # A redelivered event halts the same way and pages nothing more.
    assert day.compare(day.last).halt is not None
    assert pages(world) == [REPLAY_HALT.row]


def test_a_comparison_past_its_bound_pages_once_and_one_at_it_does_not(world: World) -> None:
    day = Day(world)
    day.halted_at_recover(day.last)
    day.compare(day.last, day.stage(took=REPLAY_SLOW_AFTER))
    assert pages(world) == []
    later = Day(world, date(2026, 12, 1))
    later.halted_at_recover(later.last)
    later.compare(later.last, later.stage(took=REPLAY_SLOW_AFTER + timedelta(seconds=1)))
    assert pages(world) == [REPLAY_SLOW.row]
    reason = world.channel.alarms[0].reason
    assert "replay of 2026-12-01 took 1801 seconds over 0 decisions replayed" in reason
    # A part of a second past the bound rounds up past it, so it pages too.
    edge = Day(world, date(2026, 12, 2))
    edge.halted_at_recover(edge.last)
    edge.compare(edge.last, edge.stage(took=REPLAY_SLOW_AFTER + timedelta(milliseconds=500)))
    assert pages(world) == [REPLAY_SLOW.row] * 2
    # A redelivered event reads the stored result and pages nothing more.
    later.compare(later.last, later.stage(took=REPLAY_SLOW_AFTER + timedelta(seconds=1)))
    assert pages(world) == [REPLAY_SLOW.row] * 2


def test_a_stage_that_does_not_compare_stores_an_empty_result(world: World) -> None:
    day = Day(world)
    result = day.compare(day.last, day.stage(compares=False))
    assert result.halt is None and result.outputs == ()
    assert pages(world) == []


# The worker's wiring


class _SlowTimer(Timer):
    """The monitoring world's timer, whose monotonic clock moves 29 minutes at each reading."""

    def monotonic(self) -> float:
        self.elapsed += 29 * 60
        return self.elapsed


@pytest.mark.parametrize(
    ("mode", "compares"),
    [(Mode.SHADOW, True), (Mode.PAPER, True), (Mode.BACKTEST, False), (Mode.LIVE, False)],
)
def test_the_worker_runs_the_comparison_on_shadow_and_paper_alone(
    world: World, mode: Mode, compares: bool
) -> None:
    from ithildinruntime.runtime.monitoring_worker import MonitoringWorker

    day = Day(world, times=(BeforeClose(25), BeforeClose(20)))
    assert day.early < day.last
    made = MonitoringWorker(
        mode=mode,
        storage=world.storage,
        store=world.store,
        alerts=world.channel,
        timer=_SlowTimer(world.timer.at),
        clock=None,
        plan=day.plan,
        deployment=DEPLOYMENT,
        table=TABLE,
        record=world.lines.append,
        account="an-account",
    )
    handler = made.handlers[REPLAY_STAGE]
    assert isinstance(handler, ReplayStage)
    assert isinstance(handler, PaperReplayStage) is (mode is Mode.PAPER)
    day.halted_at_recover(day.early)
    day.read_everything(day.last)
    early = handler(_Item(day.early), lambda: None)
    assert early.outputs == ()
    result = handler(_Item(day.last), lambda: None)
    if not compares:
        assert result.halt is None and result.outputs == () and pages(world) == []
        return
    # The worker hands the stage the plan's decisions, the send stage's inputs, the plan's
    # release and the 30-minute bound, which 29 minutes does not pass.
    written = day.written(day.last)
    assert [d.decision_at for d in written.decisions] == [day.early, day.last]
    assert [d.end for d in written.decisions] == [Compared.MATCHED, Compared.UNCOMPARED]
    assert written.release == day.plan.release and written.seconds == 29 * 60
    row = PAPER_UNCOMPARED if mode is Mode.PAPER else REPLAY_UNCOMPARED
    assert pages(world) == [row.row]


@pytest.mark.parametrize(
    ("mode", "account", "root", "replays"),
    [
        (Mode.SHADOW, "shadow1", True, True),
        (Mode.SHADOW, None, True, False),
        (Mode.SHADOW, "shadow1", False, False),
        (Mode.PAPER, "paper1", True, True),
        (Mode.PAPER, None, True, False),
        (Mode.LIVE, "live1", True, False),
        (Mode.BACKTEST, "shadow1", True, False),
    ],
)
def test_the_worker_builds_a_replayer_on_shadow_and_paper_with_an_account_and_a_folder(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: Mode,
    account: str | None,
    root: bool,
    replays: bool,
) -> None:
    from ithildinruntime.runtime.monitoring_worker import MonitoringWorker

    day = Day(world, times=(BeforeClose(25), BeforeClose(20)))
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
        account=account,
        replay_root=tmp_path / "replay" if root else None,
    )
    handler = made.handlers[REPLAY_STAGE]
    assert isinstance(handler, ReplayStage) and handler.replays is replays
    # The replay reads settings and builds its broker by its mode, so another mode's would misread.
    if replays:
        assert handler._reads.replayer._mode is mode  # noqa: SLF001
        # The replayer's own reads are tried again too, so one S3 drops ends no comparison (#988).
        real, asked = world.store.get, []

        def dropping(key: str) -> bytes:
            asked.append(key)
            if len(asked) == 1:
                raise StoreUnavailable(key, "no answer: ConnectionClosedError")
            return real(key)

        world.store.create("runs/one.json", b"one", sha256_of(b"one"))
        with monkeypatch.context() as patched:
            patched.setattr(world.store, "get", dropping)
            assert handler._reads.replayer._source.get("runs/one.json") == b"one"  # noqa: SLF001
        assert len(asked) == 2
        # A wait nobody can see reads as a hang, so the host's journal has a line for it.
        (line,) = world.lines
        assert line.startswith("ithildin-monitoring: S3 did not answer a read of runs/one.json")
        for tell in (handler._reads.tell, made.handlers[REPORT_STAGE]._tell):  # noqa: SLF001
            tell("one line")
        assert world.lines[1:] == ["ithildin-monitoring: one line"] * 2
    assert isinstance(handler, PaperReplayStage) is (mode is Mode.PAPER)
    ran = {d.at: d.strategies for d in day.plan.decisions}
    assert handler._reads.ran == ran and all(ran.values())  # noqa: SLF001
