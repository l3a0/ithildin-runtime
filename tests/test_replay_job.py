"""The alarm on a session with no result of its comparison with its replay (#908).

`monitoring/jobs.py`'s `ReplayJob` says which sessions it checks and what counts as a result.
Each test stores the plans, the comparisons and monitoring's own records of a few sessions, and
runs the check as a later session's monitoring does, through `JobAges`.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest

from ithildinruntime.core import (
    MONITORING_STAGE,
    REPLAY_OUTPUT,
    REPLAY_STAGE,
    BlobHeader,
    DecisionResult,
    HaltRecord,
    Mode,
    build_plan,
    encode,
    output_key,
    plan_key,
    result_key,
    sha256_of,
)
from ithildinruntime.core.keys import ping_entry_key
from ithildinruntime.monitoring import JOB_UNREAD, REPLAY_LATE, REPLAY_LOOK_BACK, JobAges, ReplayJob
from tests.test_daily_report import SCHEDULE, TABLE, plan_of
from tests.test_monitoring import DEPLOYMENT, RELEASE, World

# Thanksgiving week: a full Tuesday and Wednesday, the holiday, a half day, and the Monday after.
TUESDAY, WEDNESDAY, THURSDAY, FRIDAY, MONDAY = (date(2026, 11, d) for d in (24, 25, 26, 27, 30))
TUESDAY_AFTER = date(2026, 12, 1)


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def put(world: World, key: str, data: bytes) -> None:
    world.store.create(key, data, sha256_of(data))


class Session:
    """One day's run: its plan, and what its stages stored."""

    def __init__(self, world: World, day: date, *, plan: bool = True) -> None:
        self.world = world
        self.plan = plan_of(day)
        self.run = self.plan.run
        if plan:
            put(world, plan_key(DEPLOYMENT, self.run), encode(self.plan))

    @property
    def last(self):  # noqa: ANN201
        return self.plan.decisions[-1].at

    @property
    def key(self) -> str:
        return result_key(DEPLOYMENT, self.run, self.last, REPLAY_STAGE)

    @property
    def output(self) -> str:
        return output_key(DEPLOYMENT, self.run, self.last, REPLAY_STAGE, REPLAY_OUTPUT)

    def header(self, stage: str) -> BlobHeader:
        return BlobHeader(
            format=1,
            deployment=DEPLOYMENT,
            run=self.run,
            stage=stage,
            kind=str(TABLE.stage(stage).kind),
            decision_at=self.last,
            inputs={},
            release=RELEASE,
            config_hashes=TABLE.hashes_for(stage),
        )

    def monitored(self) -> Session:
        """Monitoring stored a result at the last decision, or a ping-only record on a holiday."""
        if self.plan.decisions:
            key = result_key(DEPLOYMENT, self.run, self.last, MONITORING_STAGE)
            put(self.world, key, encode(DecisionResult(self.header(MONITORING_STAGE), (), None)))
        else:
            put(self.world, ping_entry_key(DEPLOYMENT, self.run, self.plan.pings[0]), b"{}")
        return self

    def compared(self) -> Session:
        """The comparison stored its result, with its output listed once."""
        put(self.world, self.output, b"a comparison")
        ref = self.world.store.head(self.output).ref
        put(self.world, self.key, encode(DecisionResult(self.header(REPLAY_STAGE), (ref,), None)))
        return self

    def empty(self) -> Session:
        put(self.world, self.key, encode(DecisionResult(self.header(REPLAY_STAGE), (), None)))
        return self


def check(world: World, day: date, *, times: int = 1) -> JobAges:
    """The check as the run on `day` makes it, at that run's last entry, `times` over."""
    plan = plan_of(day)
    at = plan.decisions[-1].at if plan.decisions else plan.pings[-1]
    jobs = JobAges(
        [ReplayJob(world.store, deployment=DEPLOYMENT, run=plan.run)],
        pages=world.pages,
        deployment=DEPLOYMENT,
        run=plan.run,
    )
    for _ in range(times):
        jobs.check(at)
    return jobs


def late(world: World) -> list[str]:
    """The session each late page names, in the order the pages went out."""
    found = [a.reason for a in world.channel.alarms if a.row == REPLAY_LATE.row]
    return [reason.split(" has no result")[0].removeprefix("the session of ") for reason in found]


def unread(world: World) -> list[str]:
    return [a.reason for a in world.channel.alarms if a.row == JOB_UNREAD.row]


def test_8_a_compared_session_and_a_first_run_page_nothing(world: World) -> None:
    check(world, TUESDAY)
    Session(world, TUESDAY).monitored().compared()
    check(world, WEDNESDAY, times=3)
    assert world.channel.alarms == []


def test_8_an_absent_result_pages_once_in_a_run(world: World) -> None:
    missing = Session(world, TUESDAY).monitored()
    check(world, WEDNESDAY, times=3)
    assert late(world) == ["2026-11-24"]
    assert f"{missing.key} is not stored" in world.channel.alarms[0].reason
    # Another instance of the same run finds the claim.
    check(world, WEDNESDAY)
    assert len(world.channel.alarms) == 1


def test_8_a_runs_own_session_is_not_owed_yet(world: World) -> None:
    Session(world, TUESDAY).monitored().compared()
    Session(world, WEDNESDAY).monitored()
    check(world, WEDNESDAY)
    assert world.channel.alarms == []


@pytest.mark.parametrize(
    "fault", ["empty", "halted", "unread", "garbled", "output gone", "output rewritten", "twice"]
)
def test_8_each_result_that_is_none_pages(world: World, fault: str) -> None:
    one = Session(world, TUESDAY).monitored()
    said = {
        "empty": f"lists {one.output} 0 times, not once",
        "halted": f"{one.key} holds a halt",
        "unread": f"{one.key} could not be read: StoreUnavailable",
        "garbled": f"{one.key} is no decision result",
        "output gone": f"{one.output} is not stored",
        "output rewritten": f"{one.output} does not hold the bytes",
        "twice": f"lists {one.output} 2 times, not once",
    }[fault]
    if fault == "empty":
        one.empty()
    elif fault == "halted":
        halt = HaltRecord("order ith-a-20261124T204000Z-01 holds 10", None, (), (), ())
        put(world, one.key, encode(DecisionResult(one.header(REPLAY_STAGE), (), halt)))
    elif fault == "garbled":
        put(world, one.key, b"not a result")
    elif fault == "twice":
        put(world, one.output, b"a comparison")
        ref = world.store.head(one.output).ref
        put(world, one.key, encode(DecisionResult(one.header(REPLAY_STAGE), (ref, ref), None)))
    else:
        one.compared()
        if fault == "unread":
            world.store.unread = one.key
        elif fault == "output gone":
            (world.root / one.output).unlink()
        else:
            (world.root / one.output).write_bytes(b"another comparison")
    check(world, WEDNESDAY)
    (alarm,) = world.channel.alarms
    assert late(world) == ["2026-11-24"] and said in alarm.reason
    # The halt's own words can name an order, so the page leaves them in the result.
    assert "ith-a" not in alarm.reason


def test_8_a_session_skipped_between_two_compared_ones_pages(world: World) -> None:
    Session(world, TUESDAY).monitored().compared()
    # Wednesday's run stored a plan and then nothing, monitoring's own result included.
    Session(world, WEDNESDAY)
    # The holiday's run checks Wednesday, then no run before Friday stored anything.
    check(world, FRIDAY)
    assert late(world) == ["2026-11-25"]


def test_8_two_sessions_missing_at_once_each_page(world: World) -> None:
    Session(world, TUESDAY).monitored()
    Session(world, WEDNESDAY)
    check(world, FRIDAY, times=2)
    assert late(world) == ["2026-11-24", "2026-11-25"]


def test_8_the_check_stops_at_the_newest_run_monitoring_worked_in(world: World) -> None:
    """Tuesday's missing result was Wednesday's to page, so Friday's run does not page it again."""
    Session(world, TUESDAY).monitored()
    Session(world, WEDNESDAY).monitored().compared()
    check(world, FRIDAY)
    assert world.channel.alarms == []


def test_8_a_session_before_a_holiday_pages_once(world: World) -> None:
    Session(world, WEDNESDAY).monitored()
    Session(world, THURSDAY)
    check(world, THURSDAY)
    assert late(world) == ["2026-11-25"]
    # The holiday stored a ping-only record, so Friday's check ends there.
    put(world, ping_entry_key(DEPLOYMENT, "2026-11-26", plan_of(THURSDAY).pings[0]), b"{}")
    check(world, FRIDAY)
    assert late(world) == ["2026-11-25"]


def test_8_a_half_day_pages_once_over_the_weekend(world: World) -> None:
    Session(world, FRIDAY).monitored()
    check(world, MONDAY)
    Session(world, MONDAY).monitored().compared()
    check(world, TUESDAY_AFTER)
    assert late(world) == ["2026-11-27"]


@pytest.mark.parametrize("fault", ["unanswered", "garbled"])
def test_8_a_plan_that_cannot_be_read_pages_and_hides_no_other(world: World, fault: str) -> None:
    Session(world, TUESDAY).monitored()
    broken = plan_key(DEPLOYMENT, "2026-11-25")
    if fault == "unanswered":
        Session(world, WEDNESDAY)
        world.store.unread = broken
    else:
        put(world, broken, b"not a plan")
    check(world, FRIDAY, times=2)
    assert late(world) == ["2026-11-24"]
    (reason,) = unread(world)
    assert broken in reason


def test_8_a_store_that_answers_nothing_holds_the_entry_for_a_few_reads(world: World) -> None:
    asked = []

    def down(key: str) -> bytes:
        from ithildinruntime.core import StoreUnavailable

        asked.append(key)
        raise StoreUnavailable(key, "no answer")

    world.store.get = down  # type: ignore[method-assign]
    job = ReplayJob(world.store, deployment=DEPLOYMENT, run="2026-11-30")
    owed = job.late(plan_of(MONDAY).decisions[-1].at)
    assert owed.late == () and len(owed.unread) == len(asked) == 3


def test_8_the_walk_ends_at_its_look_back(world: World) -> None:
    first = FRIDAY - REPLAY_LOOK_BACK
    session = build_plan(
        deployment=DEPLOYMENT,
        mode=Mode.SHADOW,
        release=RELEASE,
        schedules=SCHEDULE,
        first=first,
        last=first,
    ).plan
    assert session.decisions, "the day the look-back reaches holds a session"
    Session(world, first)
    check(world, FRIDAY)
    assert late(world) == [first.isoformat()]
    world.channel.alarms.clear()
    check(world, FRIDAY + timedelta(days=3))
    assert world.channel.alarms == []


def test_8_a_run_the_supervisor_halted_does_not_count_as_monitoring_having_worked(
    world: World,
) -> None:
    """The supervisor writes its halt as the result of every stage that stored none."""
    Session(world, TUESDAY).monitored()
    halted = Session(world, WEDNESDAY)
    halt = HaltRecord("the run is halted", None, (), (), ())
    for stage in (MONITORING_STAGE, REPLAY_STAGE):
        key = result_key(DEPLOYMENT, halted.run, halted.last, stage)
        put(world, key, encode(DecisionResult(halted.header(stage), (), halt)))
    check(world, FRIDAY, times=2)
    assert late(world) == ["2026-11-24", "2026-11-25"]


def test_8_a_monitoring_result_that_is_no_result_does_not_count_as_having_worked(
    world: World,
) -> None:
    Session(world, TUESDAY).monitored()
    garbled = Session(world, WEDNESDAY)
    put(world, result_key(DEPLOYMENT, garbled.run, garbled.last, MONITORING_STAGE), b"no result")
    check(world, FRIDAY)
    assert late(world) == ["2026-11-24", "2026-11-25"]


def test_8_a_result_at_an_early_decision_counts_as_monitoring_having_worked(world: World) -> None:
    Session(world, TUESDAY).monitored()
    wednesday = Session(world, WEDNESDAY, plan=False)
    (only,) = wednesday.plan.decisions
    early = replace(only, at=only.at - timedelta(minutes=5))
    plan = replace(wednesday.plan, decisions=(early, only))
    put(world, plan_key(DEPLOYMENT, wednesday.run), encode(plan))
    key = result_key(DEPLOYMENT, wednesday.run, early.at, MONITORING_STAGE)
    put(world, key, encode(DecisionResult(wednesday.header(MONITORING_STAGE), (), None)))
    check(world, FRIDAY)
    # Tuesday was Wednesday's to page, and Wednesday's own result is missing.
    assert late(world) == ["2026-11-25"]


def test_8_plans_that_are_no_plan_hide_no_session_however_many(world: World) -> None:
    Session(world, WEDNESDAY).monitored()
    for day in (26, 27, 28, 29):
        put(world, plan_key(DEPLOYMENT, f"2026-11-{day}"), b"not a plan")
    check(world, MONDAY)
    assert late(world) == ["2026-11-25"] and len(unread(world)) == 4


def test_8_a_later_entry_reads_no_session_again(world: World) -> None:
    Session(world, TUESDAY).monitored().compared()
    asked: list[str] = []
    get = world.store.get
    world.store.get = lambda key: asked.append(key) or get(key)  # type: ignore[method-assign]
    job = ReplayJob(world.store, deployment=DEPLOYMENT, run="2026-11-25")
    at = plan_of(WEDNESDAY).decisions[-1].at
    assert job.late(at).late == ()
    first = len(asked)
    assert job.late(at).late == () and first > 0 and len(asked) == first


def test_8_monitorings_own_record_that_cannot_be_probed_leaves_more_to_check(world: World) -> None:
    Session(world, TUESDAY).monitored()
    wednesday = Session(world, WEDNESDAY).monitored().compared()

    world.store.unread = result_key(DEPLOYMENT, "2026-11-25", wednesday.last, MONITORING_STAGE)
    job = ReplayJob(world.store, deployment=DEPLOYMENT, run="2026-11-27")
    owed = job.late(plan_of(FRIDAY).decisions[-1].at)
    assert [one.name for one in owed.late] == ["2026-11-24"]
    world.store.unread = None
    # The fault is not kept, so the next entry ends its walk at Wednesday.
    assert job.late(plan_of(FRIDAY).decisions[-1].at).late == ()


@pytest.mark.parametrize(
    ("mode", "asks"),
    [(Mode.SHADOW, True), (Mode.PAPER, True), (Mode.LIVE, False), (Mode.BACKTEST, False)],
)
def test_8_the_worker_asks_on_shadow_and_paper_alone(world: World, mode: Mode, asks: bool) -> None:
    from ithildinruntime.runtime.monitoring_worker import MonitoringWorker

    Session(world, WEDNESDAY).monitored()
    plan = plan_of(THURSDAY)
    world.timer.at = plan.pings[0] + timedelta(seconds=1)
    made = MonitoringWorker(
        mode=mode,
        storage=world.storage,
        store=world.store,
        alerts=world.channel,
        timer=world.timer,
        clock=None,
        plan=plan,
        deployment=DEPLOYMENT,
        table=TABLE,
        record=world.lines.append,
        account="an-account",
    )
    if made.watch is not None:
        made.watch._ping_only.take(world.timer.now())  # noqa: SLF001
    assert late(world) == (["2026-11-25"] if asks else [])


def test_8_a_holidays_run_with_no_decision_owes_nothing(world: World) -> None:
    Session(world, WEDNESDAY).monitored().compared()
    holiday = Session(world, THURSDAY).monitored()
    assert not holiday.plan.decisions
    check(world, FRIDAY)
    assert world.channel.alarms == []


def test_8_the_result_is_read_at_the_sessions_last_decision(world: World) -> None:
    session = Session(world, TUESDAY, plan=False)
    (last,) = session.plan.decisions
    first = replace(last, at=last.at - timedelta(minutes=30))
    session.plan = replace(session.plan, decisions=(first, last))
    put(world, plan_key(DEPLOYMENT, session.run), encode(session.plan))
    session.monitored().compared()
    check(world, WEDNESDAY)
    assert world.channel.alarms == []
