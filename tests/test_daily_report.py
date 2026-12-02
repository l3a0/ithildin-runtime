"""The daily report and monitoring's alarm on a missing one, over a folder store.

`monitoring/report.py` says what the report holds and when it is written, and
`monitoring/jobs.py` which report an entry owes and when a missing one pages.
The tests write the results the close would store, run the report's stage on
them, and read what it stored and paged. The alarm's tests store each run's plan
and report as a past session would have, then run monitoring's stage and a
ping-only entry and read what was pushed and pinged.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from ithildinruntime.core import (
    AFTER_CLOSE_OUTPUT,
    CLOSE_STAGE,
    MONITORING_STAGE,
    REPORT_OUTPUT,
    REPORT_STAGE,
    STRATEGIES,
    AfterClose,
    BeforeClose,
    BlobHeader,
    DecisionResult,
    Halt,
    HaltRecord,
    Mode,
    build_plan,
    decode_output,
    encode,
    encode_output,
    load_sessions,
    load_strategies,
    output_key,
    plan_key,
    result_key,
    sha256_of,
)
from ithildinruntime.core import OutputFile as File
from ithildinruntime.monitoring import (
    JOB_UNREAD,
    REPORT_FIGURE,
    REPORT_HALT,
    REPORT_LATE,
    DailyReport,
    JobAges,
    PingOnly,
    ReportJob,
    ReportStage,
)
from ithildinruntime.runtime.deployment import stage_table
from ithildinruntime.runtime.monitoring_worker import REPORT_ROW
from tests.test_monitoring import DEPLOYMENT, RELEASE, World, _Item

TABLE = stage_table(load_strategies(STRATEGIES, ["chan_bollinger"]))
SCHEDULE = {"chan_bollinger": (BeforeClose(20),)}
# Thanksgiving, a market holiday, then a half day closing at 18:00 UTC, then a full Monday.
WEDNESDAY, THURSDAY, FRIDAY, MONDAY = (date(2026, 11, d) for d in (25, 26, 27, 30))


def plan_of(day: date):  # noqa: ANN201
    return build_plan(
        deployment=DEPLOYMENT,
        mode=Mode.SHADOW,
        release=RELEASE,
        schedules=SCHEDULE,
        first=day,
        last=day,
    ).plan


class Day:
    """One session's run: its plan, and the report stage's result at each of its decisions."""

    def __init__(self, world: World, day: date) -> None:
        self.world = world
        self.plan = plan_of(day)
        self.run = self.plan.run
        self.decisions = tuple(d.at for d in self.plan.decisions)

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

    def stage(self, decisions: tuple[datetime, ...] | None = None) -> ReportStage:
        return ReportStage(
            self.world.storage,
            pages=self.world.pages,
            stage=REPORT_STAGE,
            kind=REPORT_ROW.kind,
            decisions=self.decisions if decisions is None else decisions,
            deployment=DEPLOYMENT,
            run=self.run,
            release=RELEASE,
            config_hashes=TABLE.hashes_for(REPORT_STAGE),
            live=False,
        )

    def close(self, at: datetime, halt: str | None = None, file: bool = True) -> None:
        """Store the close's result at `at`, with its file where it read, or its halt."""
        outputs = ()
        if halt is None and file:
            found = AfterClose(session=at.date(), read=7, settled=("a-1",), open=("a-2",))
            key = output_key(DEPLOYMENT, self.run, at, CLOSE_STAGE, AFTER_CLOSE_OUTPUT)
            data = encode_output(AfterClose, File(self.header(CLOSE_STAGE, at), (found,), False))
            outputs = (self.world.storage.put(TABLE.stage(CLOSE_STAGE).kind, key, data).ref,)
        record = None if halt is None else HaltRecord(halt, None, (), (), ())
        result = DecisionResult(self.header(CLOSE_STAGE, at), outputs, record)
        self.world.storage.put_result(result_key(DEPLOYMENT, self.run, at, CLOSE_STAGE), result)

    def report(self, at: datetime, stage: ReportStage | None = None) -> DecisionResult:
        result = (stage or self.stage())(_Item(at), lambda: None)
        self.world.storage.put_result(result_key(DEPLOYMENT, self.run, at, REPORT_STAGE), result)
        return result

    def written(self, at: datetime) -> DailyReport:
        key = output_key(DEPLOYMENT, self.run, at, REPORT_STAGE, REPORT_OUTPUT)
        file = decode_output(self.world.store.get(key), DailyReport)
        assert len(file.entries) == 1
        return file.entries[0]

    def store_plan(self) -> None:
        self.world.store.create(
            plan_key(DEPLOYMENT, self.run), encode(self.plan), sha256_of(encode(self.plan))
        )

    def finished(self) -> None:
        """The run as a whole session leaves it: its plan, and a report at its last decision."""
        self.store_plan()
        self.close(self.decisions[-1])
        self.report(self.decisions[-1])


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


# The report's row


def test_the_report_row_reads_the_close_after_it_and_monitoring_does_not() -> None:
    assert REPORT_ROW.inputs == (CLOSE_STAGE,) and REPORT_ROW.component == "monitoring"
    assert TABLE.stage(REPORT_STAGE) == REPORT_ROW
    names = [s.name for s in TABLE.stages]
    assert names.index(REPORT_STAGE) == names.index(CLOSE_STAGE) + 1
    assert REPORT_STAGE not in TABLE.stage(MONITORING_STAGE).inputs


# The report


def test_the_report_is_written_at_the_sessions_last_decision_only(world: World) -> None:
    day = Day(world, MONDAY)
    first, last = day.decisions[0] - timedelta(minutes=5), day.decisions[0]
    # Two decisions in one session: the earlier writes nothing, the last writes the report.
    stage = day.stage((first, last))
    day.close(first, file=False)
    early = day.report(first, stage)
    assert early.halt is None and early.outputs == ()
    assert not world.storage.exists(
        output_key(DEPLOYMENT, day.run, first, REPORT_STAGE, REPORT_OUTPUT)
    )
    day.close(last)
    late = day.report(last, stage)
    assert late.halt is None and len(late.outputs) == 1
    report = day.written(last)
    assert report.session == MONDAY and report.close_halt is None and report.missing == ()
    assert report.after_close is not None and report.after_close.open == ("a-2",)
    assert world.channel.alarms == []


def test_a_halted_close_still_writes_the_report(world: World) -> None:
    day = Day(world, MONDAY)
    at = day.decisions[-1]
    day.close(at, halt="the broker did not answer the read after the close")
    assert day.report(at).halt is None
    report = day.written(at)
    assert report.close_halt == "the broker did not answer the read after the close"
    assert report.after_close is None and report.missing == ()
    assert world.channel.alarms == []


def test_a_redelivered_event_writes_nothing_new(world: World) -> None:
    day = Day(world, MONDAY)
    at = day.decisions[-1]
    day.close(at)
    stage = day.stage()
    first = stage(_Item(at), lambda: None)
    key = output_key(DEPLOYMENT, day.run, at, REPORT_STAGE, REPORT_OUTPUT)
    stored = world.store.get(key)
    again = stage(_Item(at), lambda: None)
    assert again == first and world.store.get(key) == stored


def test_a_reconciliation_it_cannot_read_shows_missing_and_pages(world: World) -> None:
    day = Day(world, MONDAY)
    at = day.decisions[-1]
    day.close(at)
    file = output_key(DEPLOYMENT, day.run, at, CLOSE_STAGE, AFTER_CLOSE_OUTPUT)
    (world.root / file).write_bytes(b"not the file the result lists")
    result = day.report(at)
    assert result.halt is None
    report = day.written(at)
    assert report.after_close is None and report.close_halt is None
    assert [m.figure for m in report.missing] == ["reconciliation"]
    assert "SHA-256" in report.missing[0].why
    assert [a.row for a in world.channel.alarms] == [REPORT_FIGURE.row]
    assert "shows its reconciliation missing, and is written all the same" in (
        world.channel.alarms[0].reason
    )
    # A second run of the stage, such as another instance's, pages nothing more.
    day.stage()(_Item(at), lambda: None)
    assert len(world.channel.alarms) == 1


def test_a_report_that_cannot_be_stored_halts_and_pages(world: World) -> None:
    day = Day(world, MONDAY)
    at = day.decisions[-1]
    day.close(at)
    world.store.refused = output_key(DEPLOYMENT, day.run, at, REPORT_STAGE, REPORT_OUTPUT)
    result = day.stage()(_Item(at), lambda: None)
    assert result.halt is not None
    assert [a.row for a in world.channel.alarms] == [REPORT_HALT.row]
    assert "no report of that session is written" in world.channel.alarms[0].reason


# The alarm on a missing report


def jobs(world: World, run: str) -> JobAges:
    return JobAges(
        [ReportJob(world.store, deployment=DEPLOYMENT, mode=Mode.SHADOW)],
        pages=world.pages,
        deployment=DEPLOYMENT,
        run=run,
    )


def late_pages(world: World) -> list[str]:
    return [a.reason for a in world.channel.alarms if a.row == REPORT_LATE.row]


def test_the_report_owed_is_the_session_before_or_its_own_once_closed() -> None:
    table = load_sessions()
    owed: dict[datetime, date] = {}
    for at in (
        datetime(2026, 11, 30, 20, 40, tzinfo=UTC),  # Monday, owed by the half day before it
        datetime(2026, 11, 26, 20, 40, tzinfo=UTC),  # Thanksgiving's ping-only entry
        datetime(2026, 11, 27, 20, 40, tzinfo=UTC),  # the half day's entry after its close
        datetime(2026, 11, 27, 17, 40, tzinfo=UTC),  # the half day's own decision
    ):
        now = table.opened_by(at)
        owed[at] = (now if at > now.close else table.before(now.day)).day
    assert list(owed.values()) == [FRIDAY, WEDNESDAY, FRIDAY, WEDNESDAY]


def test_the_alarm_pages_only_after_a_missing_report_and_once(world: World) -> None:
    wednesday, friday, monday = Day(world, WEDNESDAY), Day(world, FRIDAY), Day(world, MONDAY)
    # Wednesday is the deployment's first session: Tuesday holds no plan, so nothing is owed.
    jobs(world, wednesday.run).check(wednesday.decisions[-1])
    wednesday.finished()
    # Thanksgiving's ping-only entry reads Wednesday's report, and Friday's decision too.
    thursday = plan_of(THURSDAY)
    assert thursday.decisions == () and thursday.pings
    jobs(world, thursday.run).check(thursday.pings[0])
    jobs(world, friday.run).check(friday.decisions[-1])
    assert late_pages(world) == []
    # Friday's plan is stored and its report is not, so Friday's own entry after its close,
    # and Monday's decisions, page once in each run.
    friday.store_plan()
    after_close = [p for p in friday.plan.pings if p > friday.decisions[-1]]
    assert after_close
    friday_jobs = jobs(world, friday.run)
    friday_jobs.check(after_close[0])
    friday_jobs.check(after_close[0])
    assert len(late_pages(world)) == 1
    monday_jobs = jobs(world, monday.run)
    monday_jobs.check(monday.decisions[0])
    monday_jobs.check(monday.decisions[-1])
    pages = late_pages(world)
    assert len(pages) == 2
    assert pages[1].startswith("the daily report of the session of 2026-11-27 is missing")
    assert (
        f"{result_key(DEPLOYMENT, friday.run, friday.decisions[-1], REPORT_STAGE)} is not "
        in (pages[1])
    )


def test_a_report_that_cannot_be_read_reads_as_missing(world: World) -> None:
    wednesday, friday = Day(world, WEDNESDAY), Day(world, FRIDAY)
    wednesday.finished()
    report = output_key(
        DEPLOYMENT, wednesday.run, wednesday.decisions[-1], REPORT_STAGE, REPORT_OUTPUT
    )
    (world.root / report).write_bytes(b"torn")
    jobs(world, friday.run).check(friday.decisions[-1])
    assert len(late_pages(world)) == 1 and "does not hold the bytes" in late_pages(world)[0]


def test_a_report_whose_read_the_store_does_not_answer_reads_as_missing(world: World) -> None:
    wednesday, friday = Day(world, WEDNESDAY), Day(world, FRIDAY)
    wednesday.finished()
    world.store.unread = result_key(
        DEPLOYMENT, wednesday.run, wednesday.decisions[-1], REPORT_STAGE
    )
    jobs(world, friday.run).check(friday.decisions[-1])
    assert len(late_pages(world)) == 1 and "StoreUnavailable" in late_pages(world)[0]


def test_a_halted_report_reads_as_missing(world: World) -> None:
    wednesday, friday = Day(world, WEDNESDAY), Day(world, FRIDAY)
    wednesday.store_plan()
    at = wednesday.decisions[-1]
    halted = DecisionResult(
        wednesday.header(REPORT_STAGE, at), (), HaltRecord("the store refused it", None, (), (), ())
    )
    world.storage.put_result(result_key(DEPLOYMENT, wednesday.run, at, REPORT_STAGE), halted)
    jobs(world, friday.run).check(friday.decisions[-1])
    assert len(late_pages(world)) == 1 and "holds a halt" in late_pages(world)[0]


def test_a_plan_or_calendar_that_cannot_be_read_pages_its_own_cause(world: World) -> None:
    wednesday, friday = Day(world, WEDNESDAY), Day(world, FRIDAY)
    wednesday.finished()
    world.store.unread = plan_key(DEPLOYMENT, wednesday.run)
    checks = jobs(world, friday.run)
    checks.check(friday.decisions[-1])
    checks.check(friday.decisions[-1])
    unread = [a for a in world.channel.alarms if a.row == JOB_UNREAD.row]
    assert len(unread) == 1 and late_pages(world) == []
    assert "plan.json could not be read: StoreUnavailable" in unread[0].reason

    def no_table():  # noqa: ANN202
        raise Halt("the session table's SHA-256 is wrong")

    broken = JobAges(
        [ReportJob(world.store, deployment=DEPLOYMENT, mode=Mode.SHADOW, sessions=no_table)],
        pages=world.pages,
        deployment=DEPLOYMENT,
        run=friday.run,
    )
    broken.check(friday.decisions[-1])
    unread = [a for a in world.channel.alarms if a.row == JOB_UNREAD.row]
    assert len(unread) == 2 and "session table cannot say" in unread[1].reason


def test_a_late_report_never_halts_the_stage_or_withholds_the_ping(world: World) -> None:
    friday = Day(world, FRIDAY)
    friday.store_plan()
    # Monday's monitoring stage owes Friday's report, which is missing.
    stage = world.stage()
    stage._jobs = jobs(world, "2026-11-30")  # noqa: SLF001
    world.stage = lambda *args, **kwargs: stage  # type: ignore[method-assign]
    result = world.decide(datetime(2026, 11, 30, 20, 40, tzinfo=UTC))
    assert result.halt is None and world.channel.pings == 1
    assert [a.row for a in world.channel.alarms] == [REPORT_LATE.row]


def test_a_ping_only_entry_pages_a_late_report_and_still_pings(world: World) -> None:
    wednesday = Day(world, WEDNESDAY)
    wednesday.store_plan()
    thursday = plan_of(THURSDAY)
    world.timer.at = thursday.pings[0] + timedelta(seconds=1)
    entry = PingOnly(
        store=world.store,
        storage=world.storage,
        pages=world.pages,
        dead_man=world.dead_man,
        deployment=DEPLOYMENT,
        run=thursday.run,
        pings=thursday.pings,
        decisions=(),
        instance="monitoring@a",
        now=world.timer.now,
        record=world.lines.append,
        jobs=jobs(world, thursday.run),
    )
    assert entry.take(world.timer.now()) == [thursday.pings[0]]
    assert len(late_pages(world)) == 1 and world.channel.pings == 1


def test_a_backtest_owes_no_report_by_date(world: World) -> None:
    with pytest.raises(ValueError, match="no report is owed by date"):
        ReportJob(world.store, deployment=DEPLOYMENT, mode=Mode.BACKTEST)
