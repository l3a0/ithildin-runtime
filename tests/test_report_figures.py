"""The daily report's five figures read from the journal (#374), over a folder store.

`monitoring/report.py` says what each figure reads and when one shows missing.
Each test writes an account's journal entry by entry through `Journal.record`,
stores what the session's stages would have stored at its last decision, runs
the report's stage and reads what it stored and paged. Every figure is made up,
and every expected number is worked out by hand in the test's own comment.

The worked examples of the calculations the report reads come first: the worst
loss the gate and the report share, the fall from the peak, the result in R and
the stress move's window.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.core import (
    CAPS_OUTPUT,
    CONSTRAINTS_OUTPUT,
    DATA_STAGE,
    RECOVER_STAGE,
    REPORT_OUTPUT,
    REPORT_STAGE,
    RISK_STAGE,
    SHADOW_NO_BROKER,
    SNAPSHOT_OUTPUT,
    STRESS_WINDOW,
    VALUATION_OUTPUT,
    BlobRef,
    Constraints,
    DecisionResult,
    Halt,
    HaltRecord,
    HardCaps,
    InstrumentId,
    Mode,
    OrderIntent,
    Snapshot,
    StoreUnavailable,
    Valuation,
    encode_output,
    fall_from_peak,
    output_key,
    result_key,
    worst_loss,
)
from ithildinruntime.core import OutputFile as File
from ithildinruntime.journal import (
    HoldEntry,
    IntentEntry,
    Journal,
    Record,
    SendingEntry,
    VerdictEntry,
)
from ithildinruntime.journal.initial_risk import Counted, Position, positions, result_before_cost
from ithildinruntime.monitoring import (
    CLOSED,
    FALL,
    LONE_LEGS,
    PAST_WINDOW,
    REPORT_FIGURE,
    WORST_LOSS,
    DailyReport,
)
from tests.support import gates
from tests.support.journals import (
    ACCOUNT,
    CHAN,
    GLD,
    USO,
    WRITER,
    abandoned,
    ack,
    bring_in,
    decision,
    fill,
    filled,
    opening,
    planned,
    read,
    unmatched_fill,
    verdict,
)
from tests.test_daily_report import TABLE, Day
from tests.test_monitoring import World, _Item

D = Decimal
MON, TUE, WED, THU, FRI = (date(2026, 11, 30), *(date(2026, 12, d) for d in (1, 2, 3, 4)))
# The worst loss of every order the tests send, which no figure here reads but initial risk.
RISK = "400"


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


# The calculations the report reads


def test_the_worst_loss_counts_each_leg_against_the_strategy_at_its_mark() -> None:
    held = gates.book({CHAN: {GLD: 10, USO: -30}})
    # 10 GLD at 210 and 30 USO at 68, each moving 0.2 against it: (2100 + 2040) * 0.2.
    assert worst_loss(held, CHAN, {GLD: D(210), USO: D(68)}, D("0.2")) == D("828.0")
    # An order counted widens the range it touches: GLD reaches 15, so 3150 + 2040 = 5190.
    more = gates.order(5, GLD, CHAN)
    assert worst_loss(held, CHAN, {GLD: D(210), USO: D(68)}, D("0.2"), more) == D("1038.0")
    # Another strategy's shares are not this one's.
    assert worst_loss(held, "other", {GLD: D(210), USO: D(68)}, D("0.2")) == D(0)


def test_the_fall_is_read_from_the_highest_value_to_the_last() -> None:
    series = [(MON, D(100_000)), (TUE, D(100_500)), (WED, D(100_160))]
    fall = fall_from_peak(series)
    assert (fall.peak, fall.peak_session, fall.value, fall.session) == (
        D(100_500),
        TUE,
        D(100_160),
        WED,
    )
    # 340 below a peak of 100,500 is 0.0033830845..., at eight places.
    assert fall.fall == D(340) and fall.share(8) == D("0.00338308")
    # A tie keeps the earliest session, and a value at the peak falls nothing.
    level = fall_from_peak([(MON, D(5)), (TUE, D(5))])
    assert level.peak_session == MON and level.fall == 0


@pytest.mark.parametrize(
    ("series", "said"),
    [
        ([], "there is no value"),
        ([(TUE, D(1)), (MON, D(2))], "a series runs one session after another"),
        ([(MON, D(1)), (MON, D(2))], "a series runs one session after another"),
        ([(MON, D(0))], "not above zero"),
        ([(MON, D("NaN"))], "not a finite decimal"),
    ],
)
def test_the_fall_halts_where_it_says_nothing(series: list, said: str) -> None:
    with pytest.raises(Halt, match=said):
        fall_from_peak(series)


def test_a_peak_not_above_zero_halts_without_its_value() -> None:
    # A reason can reach a page, so it names the session and never the value.
    with pytest.raises(Halt) as halted:
        fall_from_peak([(MON, D("-7123"))])
    assert "not above zero" in halted.value.reason and "7123" not in halted.value.reason


def test_the_window_is_the_two_sessions_the_stress_move_spans() -> None:
    assert STRESS_WINDOW == 2


def test_a_closed_result_sums_its_fills_with_a_sale_adding() -> None:
    account = Account.in_memory()
    (buy,) = account.decide(MON, (GLD, 10))
    account.send(MON, buy)
    account.fill(MON, buy, 10, "200")
    (sale,) = account.decide(TUE, (GLD, -10))
    account.send(TUE, sale)
    account.fill(TUE, sale, -10, "150")
    (closed,) = positions(account.journal)
    # Bought 10 at 200 and sold them at 150: -2000 + 1500.
    assert result_before_cost(account.journal.view(), closed) == D(-500)
    assert closed.initial_risk == D(RISK)


# A journal and a session's stored inputs


class Account:
    """An account's journal, written as execution writes it, each entry at its own time."""

    def __init__(self, journal: Journal, opened: datetime, name: str = ACCOUNT) -> None:
        self.journal = journal
        self.reading = 0
        self.put(opening(100_000, name), opened)

    @classmethod
    def in_memory(cls) -> Account:
        from tests.support.journals import Memory

        return cls(Journal(Memory(), ACCOUNT, WRITER), at_open(MON))

    @classmethod
    def in_world(cls, world: World, opened: date = MON) -> Account:
        return cls(Journal(world.store, ACCOUNT, WRITER), at_open(opened))

    def put(self, record: Record, at: datetime) -> int:
        view = self.journal.view()
        if isinstance(record, VerdictEntry):
            record = replace(record, book=view.through.seq)
        made, _ = self.journal.record(view, record, at)
        return made.seq

    def decide(
        self, day: date, *legs: tuple[InstrumentId, int], risk: str = RISK, adding: bool = True
    ) -> list[OrderIntent]:
        """A read, a decision at the day's close−20 planning `legs`, and each one's verdict."""
        at = decided(day)
        self.reading = self.put(read(at), at)
        orders = [planned(n, qty, leg, CHAN, at) for n, (leg, qty) in enumerate(legs, start=1)]
        made = self.put(decision(*orders, at=at, read=self.reading), at)
        for order in orders:
            self.put(IntentEntry(made, order), at)
            passed = verdict(order.client_order_id)
            gave = replace(passed.verdict, worst_loss=D(risk), adding=adding)
            self.put(replace(passed, verdict=gave), at)
        return orders

    def send(self, day: date, *orders: OrderIntent) -> None:
        at = decided(day) + timedelta(minutes=1)
        for order in orders:
            self.put(SendingEntry(order.client_order_id), at)
            self.put(ack(order.client_order_id, broker(order)), at)

    def fill(self, day: date, order: OrderIntent, qty: int, price: str) -> int:
        at = decided(day) + timedelta(minutes=2)
        made = fill(f"{broker(order)}-{qty}", broker(order), qty, price, order.instrument)
        return self.put(filled(made, self.reading), at)

    def traded(self, day: date, qty: int, price: str, risk: str = RISK) -> None:
        """One order of `qty` GLD decided, sent and filled whole at `price` on `day`.

        A sale is a close, whose verdict adds nothing.
        """
        (order,) = self.decide(day, (GLD, qty), risk=risk, adding=qty > 0)
        self.send(day, order)
        self.fill(day, order, qty, price)


def broker(order: OrderIntent) -> str:
    return f"b-{order.client_order_id[-12:]}"


def decided(day: date) -> datetime:
    return gates.TABLE.session(day).close - timedelta(minutes=20)


def at_open(day: date) -> datetime:
    return gates.TABLE.session(day).open + timedelta(minutes=30)


LIMITS = gates.constraints(strategy=CHAN)
CAPS = gates.caps()
RECORDS = gates.fitting(LIMITS, CAPS)


class Session:
    """One shadow session's run: the plan, and what each stage stored at its one decision."""

    def __init__(
        self, world: World, day: date, mode: Mode = Mode.SHADOW, records: tuple = RECORDS
    ) -> None:
        self.records = records
        self.world = world
        self.day = day
        self.runs = Day(world, day)
        self.mode = mode
        self.at = self.runs.decisions[-1]
        assert self.at == decided(day)

    def stage(self):  # noqa: ANN201
        made = self.runs.stage(mode=self.mode)
        made._records = self.records  # noqa: SLF001
        return made

    def output(self, stage: str, name: str, kind: type, *entries: object) -> BlobRef:
        key = output_key(self.runs.plan.deployment, self.runs.run, self.at, stage, name)
        data = encode_output(kind, File(self.runs.header(stage, self.at), entries, False))
        return self.world.storage.put(TABLE.stage(stage).kind, key, data).ref

    def result(self, stage: str, *refs: BlobRef, halt: str | None = None) -> None:
        record = None if halt is None else HaltRecord(halt, None, (), (), ())
        made = DecisionResult(self.runs.header(stage, self.at), refs, record)
        key = result_key(self.runs.plan.deployment, self.runs.run, self.at, stage)
        self.world.storage.put_result(key, made)

    def stored(
        self,
        value: object = 100_000,
        recover_halt: str | None = None,
        data_halt: str | None = None,
        limits: Constraints = LIMITS,
        close_halt: str | None = None,
    ) -> Session:
        """The plan, the close, data's snapshot, recover's caps and V, and risk's constraints."""
        self.runs.store_plan()
        self.runs.close(self.at, halt=close_halt)
        if data_halt is not None:
            self.result(DATA_STAGE, halt=data_halt)
        else:
            snap = gates.snapshot({GLD: 210, USO: 68}, at=self.at, day=self.day)
            self.result(DATA_STAGE, self.output(DATA_STAGE, SNAPSHOT_OUTPUT, Snapshot, snap))
        if recover_halt is not None:
            self.result(RECOVER_STAGE, halt=recover_halt)
        else:
            before = gates.TABLE.before(self.day).day
            v = gates.valuation(value, session=before)
            caps = self.output(RECOVER_STAGE, CAPS_OUTPUT, HardCaps, CAPS)
            worth = self.output(RECOVER_STAGE, VALUATION_OUTPUT, Valuation, v)
            self.result(RECOVER_STAGE, caps, worth)
        self.result(RISK_STAGE, self.output(RISK_STAGE, CONSTRAINTS_OUTPUT, Constraints, limits))
        return self

    def report(self) -> DailyReport:
        self.runs.report(self.at, self.stage())
        return self.runs.written(self.at)


def missing(report: DailyReport) -> dict[str, bool]:
    """Each figure shown missing, and whether it pages."""
    return {m.figure: m.pages for m in report.missing}


def figure_pages(world: World) -> list[str]:
    """Each figure paged, as its figure and its session."""
    said = f"{REPORT_FIGURE.cause}:"
    return [a.cause.removeprefix(said) for a in world.channel.alarms if a.row == REPORT_FIGURE.row]


# Each figure on a normal day


def test_each_figure_on_a_day_with_an_open_pair_and_a_lone_leg(world: World) -> None:
    account = Account.in_world(world)
    Session(world, MON).stored(value=100_000).report()
    buy, sell = account.decide(TUE, (GLD, 10), (USO, -30))
    account.send(TUE, buy, sell)
    account.fill(TUE, buy, 10, "200")
    account.fill(TUE, sell, -30, "70")
    # Wednesday's pair fills one leg of two, which leaves a lone leg.
    lone, other = account.decide(WED, (GLD, 2), (USO, -6))
    account.send(WED, lone, other)
    account.fill(WED, lone, 2, "205")
    Session(world, TUE).stored(value=100_500).report()
    report = Session(world, WED).stored(value=100_100).report()
    assert report.missing == () and world.channel.alarms == []
    (leg,) = report.lone_legs or ()
    assert leg.scope == lone.client_order_id
    # The net exposure is the one filled leg, 2 GLD at 205.
    assert "a net exposure of 410 at its fill prices" in leg.reason
    # Cash 100,000 - 2,000 + 2,100 - 410 = 99,690, and 12 GLD at 210 and 30 USO short at 68.
    assert report.value == D("100170.0000")
    # The worst loss counts USO's open order too: (12 * 210 + 36 * 68) * 0.2 = 993.6.
    (loss,) = report.worst_losses or ()
    assert (loss.strategy, loss.loss) == (CHAN, D("993.6000"))
    # 993.6 over 100,170 is 0.0099191...
    assert loss.share == D("0.00991914")
    # The stored Vs are 100,000 for Friday and 100,500 for Monday, so the peak is Monday's.
    fall = report.fall
    assert fall is not None and fall.peak.value == D("100500.0000")
    assert fall.peak.session == MON and fall.gaps == () and fall.rebuilt is None
    # 330 below 100,500.
    assert fall.share == D("0.00328358")
    assert report.peak is not None and report.peak.value == D(100_500)
    assert report.past_window == () and report.closed_results == ()


def test_a_strategy_that_still_holds_what_a_brokers_trade_left_is_named(world: World) -> None:
    from tests.support.journals import bring_in

    account = Account.in_world(world)
    account.traded(MON, 3, "200")
    Session(world, MON).stored().report()
    at = decided(TUE)
    legs = [fill(f"x::{n}", f"x-{n}", qty, "200") for n, qty in enumerate((1, -1))]
    bring_in(account.journal, *legs, at=at, read=account.put(read(at), at))
    report = Session(world, TUE).stored().report()
    (leg,) = report.lone_legs or ()
    assert leg.scope == CHAN
    assert f"{CHAN} still holds GLD after the close of {TUE.isoformat()}" in leg.reason
    # No quantity of the book is on the report's line.
    assert " 3" not in leg.reason and report.missing == ()


@pytest.mark.parametrize("close", ["open", "declined", "none"])
@pytest.mark.parametrize("paired", [True, False])
def test_a_lone_leg_shows_though_an_unmatched_fill_leaves_the_journal_no_book(
    world: World, paired: bool, close: str
) -> None:
    from ithildinruntime.journal import StrategyOffEntry
    from tests.support.journals import BY

    account, closing = Account.in_world(world), close == "open"
    account.traded(MON, 3, "200")
    Session(world, MON).stored().report()
    at = decided(TUE)
    if paired:
        lone, other = account.decide(TUE, (GLD, 2), (USO, -6))
        account.send(TUE, lone, other)
        account.fill(TUE, lone, 2, "205")
    seq = account.put(read(at), at)
    if close != "none":
        bring_in(account.journal, fill("x::0", "x-0", 1, "200"), at=at, read=seq)
    if close == "declined":
        later = at + timedelta(days=1)
        account.put(StrategyOffEntry(CHAN, '"later"', later, "leave it", BY), at)
    account.put(unmatched_fill(fill("z::1", "z-1", 1, "200", at=at), seq), at)
    report = Session(world, TUE).stored(close_halt="the book differs").report()
    # The read after the close halts before its page, so the report is what names the leg.
    if closing and not paired:
        assert report.lone_legs is None
    else:
        named = [lone.client_order_id] if paired else []
        assert [leg.scope for leg in report.lone_legs or ()] == named
        assert report.lone_legs is not None
    # With a strategy closing, what it still holds is unknown, and the figure's reason says so.
    said = [(one.why, one.pages) for one in report.missing if one.figure == LONE_LEGS]
    shown = "it lists the lone legs it found, but " if paired else ""
    why = f"{shown}what a broker's own trade left to close could not be read: "
    (cause,) = {one.why for one in report.missing if one.figure == FALL}
    assert said == [(why + cause, True)] * closing and "unmatched fill" in cause


def test_a_halted_close_still_shows_the_figures_beside_its_halt(world: World) -> None:
    Account.in_world(world)
    halt = "the broker did not answer the read after the close"
    report = Session(world, MON).stored(close_halt=halt).report()
    assert report.close_halt == "the broker did not answer the read after the close"
    assert report.missing == () and report.lone_legs == () and report.worst_losses == ()


def test_a_position_held_past_the_window_and_one_inside_it(world: World) -> None:
    account = Account.in_world(world)
    (old,) = account.decide(MON, (GLD, 1))
    account.send(MON, old)
    account.fill(MON, old, 1, "200")
    Session(world, MON).stored().report()
    Session(world, TUE).stored().report()
    # Wednesday is two closes after Monday's, inside the window.
    assert Session(world, WED).stored().report().past_window == ()
    # Thursday is three, past it.
    (past,) = Session(world, THU).stored().report().past_window or ()
    assert (past.strategy, past.opened, past.closes) == (CHAN, MON, 3)
    assert world.channel.alarms == []


def test_a_position_an_outside_fill_opened_counts_its_window_from_the_fill(world: World) -> None:
    """No order opened it, so the report reads the time the broker gave the fill."""
    account = Account.in_world(world)
    when = at_open(MON)
    account.put(read(when), when)
    # Two fills, the later one listed first, and both confirmed the day after the first.
    late, early = (
        fill(f"x::{n}", f"x-{n}", 1, "200", GLD, at=at, received_at=at_open(TUE))
        for n, at in enumerate((at_open(TUE), when), start=1)
    )
    bring_in(account.journal, late, early, at=at_open(TUE))
    assert Session(world, WED).stored().report().past_window == ()
    # An order that adds to it later moves neither when it opened nor its window.
    account.traded(THU, 1, "200")
    (past,) = Session(world, THU).stored().report().past_window or ()
    assert (past.strategy, past.opened, past.closes) == (CHAN, MON, 3)
    # A close of it has no risk to be measured against, so its R shows as missing.
    account.traded(FRI, -3, "150")
    report = Session(world, FRI).stored().report()
    (closed,) = report.closed_results or ()
    assert (closed.strategy, closed.result, closed.r) == (CHAN, D("-150.0000"), None)


def test_a_closed_result_below_minus_one_r_is_named_once(world: World) -> None:
    account = Account.in_world(world)
    # Bought at 200 and sold at 150: -500 on a risk of 400 is -1.25R.
    account.traded(MON, 10, "200")
    Session(world, MON).stored().report()
    account.traded(TUE, -10, "150")
    tuesday = Session(world, TUE).stored().report()
    (below,) = tuesday.closed_results or ()
    assert (below.strategy, below.result, below.r) == (CHAN, D("-500.0000"), D("-1.25000000"))
    assert tuesday.closed_after is not None
    # Bought at 200 and sold at 160: -400 on a risk of 400 is -1R exactly, which is not below it.
    account.traded(WED, 10, "200")
    assert Session(world, WED).stored().report().closed_results == ()
    account.traded(THU, -10, "160")
    # Thursday's report lists neither Tuesday's closure again nor one at -1R.
    thursday = Session(world, THU).stored().report()
    assert thursday.closed_results == ()
    # The strategy is flat, so it shows no worst loss.
    assert thursday.worst_losses == ()
    assert world.channel.alarms == []


def test_every_closure_is_listed_where_the_previous_report_is_missing(world: World) -> None:
    account = Account.in_world(world)
    account.traded(MON, 10, "200")
    Session(world, MON).stored().report()
    account.traded(TUE, -10, "150")
    tuesday = Session(world, TUE).stored()
    tuesday.report()
    report = output_key(
        tuesday.runs.plan.deployment, tuesday.runs.run, tuesday.at, REPORT_STAGE, REPORT_OUTPUT
    )
    (world.root / report).unlink()
    wednesday = Session(world, WED).stored().report()
    # The closure Tuesday listed is listed again, and the report says it lists every one.
    assert wednesday.closed_after is None and len(wednesday.closed_results or ()) == 1
    assert wednesday.fall is not None and wednesday.fall.rebuilt is not None


def test_a_closure_whose_risk_is_missing_shows_its_r_missing(world: World) -> None:
    account = Account.in_world(world)
    account.traded(MON, 10, "200")
    Session(world, MON).stored().report()
    # The close's verdict carries a worst loss of zero, so the position's initial risk is missing.
    account.traded(TUE, -10, "210", risk="0")
    (closed,) = Session(world, TUE).stored().report().closed_results or ()
    assert (closed.result, closed.r) == (D("100.0000"), None)


def test_the_peak_is_carried_and_rebuilt_to_the_same_figure(tmp_path: Path) -> None:
    def walk(root: Path, lose: bool) -> DailyReport:
        world = World(root)
        Account.in_world(world)
        for day, value in ((MON, 100_000), (TUE, 103_000), (WED, 101_000)):
            Session(world, day).stored(value=value).report()
        if lose:
            wednesday = Session(world, WED)
            key = output_key(
                wednesday.runs.plan.deployment,
                wednesday.runs.run,
                wednesday.at,
                REPORT_STAGE,
                REPORT_OUTPUT,
            )
            (world.root / key).unlink()
        return Session(world, THU).stored(value=102_000).report()

    carried, rebuilt = walk(tmp_path / "carried", False), walk(tmp_path / "rebuilt", True)
    assert carried.fall is not None and rebuilt.fall is not None
    assert carried.fall.rebuilt is None and rebuilt.fall.rebuilt is not None
    assert carried.fall.peak == rebuilt.fall.peak and carried.fall.share == rebuilt.fall.share
    # Monday's stored V of 103,000 is the peak, and the account's 100,000 cash falls 3,000.
    assert carried.fall.peak.value == D(103_000) and carried.fall.peak.session == MON
    assert carried.fall.share == D("0.02912621")


def test_a_session_with_no_valuation_is_a_gap_that_pages_nothing(world: World) -> None:
    Account.in_world(world)
    Session(world, MON).stored().report()
    # Tuesday ran no plan, so Wednesday's rebuild finds no V for it, and Tuesday's report is
    # missing, so Wednesday rebuilds.
    wednesday = Session(world, WED).stored().report()
    assert wednesday.fall is not None
    assert [g.session for g in wednesday.fall.gaps] == [TUE]
    assert figure_pages(world) == []


def test_a_first_recover_that_halted_is_a_gap(world: World) -> None:
    Account.in_world(world)
    # Monday's report has no V at all, so its fall is missing and pages.
    Session(world, MON).stored(recover_halt="data's snapshot is stale").report()
    assert figure_pages(world) == [f"{FALL}:{MON.isoformat()}"]
    tuesday = Session(world, TUE).stored().report()
    assert tuesday.fall is not None
    assert [(g.session, "stale" in g.why) for g in tuesday.fall.gaps] == [(MON, True)]
    assert len(figure_pages(world)) == 1


def test_a_first_recover_that_halted_leaves_the_v_a_later_decision_built(world: World) -> None:
    """#183: the report reads the V the session's later decision built, which the gate used."""
    Account.in_world(world)
    monday = Session(world, MON)
    early = monday.at - timedelta(minutes=20)
    runs = monday.runs
    (last,) = runs.plan.decisions
    runs.plan = replace(runs.plan, decisions=(replace(last, at=early), last))
    runs.decisions = (early, monday.at)
    monday.stored(value=101_000)
    halted = HaltRecord("data's snapshot is stale", None, (), (), ())
    made = DecisionResult(runs.header(RECOVER_STAGE, early), (), halted)
    key = result_key(runs.plan.deployment, runs.run, early, RECOVER_STAGE)
    world.storage.put_result(key, made)
    report = monday.report()
    assert report.fall is not None and report.fall.peak.value == D(101_000)
    assert figure_pages(world) == []


def two_decisions(world: World) -> tuple[Session, datetime]:
    """Monday's run with a decision twenty minutes before its own, whose files are not stored."""
    Account.in_world(world)
    monday = Session(world, MON)
    early = monday.at - timedelta(minutes=20)
    runs = monday.runs
    (last,) = runs.plan.decisions
    runs.plan = replace(runs.plan, decisions=(replace(last, at=early), last))
    runs.decisions = (early, monday.at)
    return monday, early


def stored_at(monday: Session, at: datetime, *refs: Callable[[], BlobRef]) -> None:
    """Recover's result at the decision `at`, listing what each of `refs` stores there."""
    late, monday.at = monday.at, at
    try:
        monday.result(RECOVER_STAGE, *(ref() for ref in refs))
    finally:
        monday.at = late


def test_the_report_reads_the_earliest_v_of_a_session(world: World) -> None:
    """#183: two recovers that each stored V, and the report reads the earlier one's."""
    monday, early = two_decisions(world)
    monday.stored(value=101_000)
    before = gates.TABLE.before(MON).day
    v = gates.valuation(102_000, session=before)
    stored_at(monday, early, lambda: monday.output(RECOVER_STAGE, VALUATION_OUTPUT, Valuation, v))
    report = monday.report()
    assert report.fall is not None and report.fall.peak.value == D(102_000)


@pytest.mark.parametrize("times", [0, 2])
def test_a_recover_result_with_no_halt_listing_v_other_than_once_leaves_the_fall_missing(
    world: World, times: int
) -> None:
    monday, early = two_decisions(world)
    monday.stored(value=101_000)
    v = gates.valuation(102_000, session=gates.TABLE.before(MON).day)
    stored: list[BlobRef] = []

    def once() -> BlobRef:
        # The same reference each time, so the result lists one stored valuation twice.
        if not stored:
            stored.append(monday.output(RECOVER_STAGE, VALUATION_OUTPUT, Valuation, v))
        return stored[0]

    stored_at(monday, early, *[once] * times)
    key = result_key(monday.runs.plan.deployment, monday.runs.run, early, RECOVER_STAGE)
    want = output_key(
        monday.runs.plan.deployment, monday.runs.run, early, RECOVER_STAGE, VALUATION_OUTPUT
    )
    report = monday.report()
    (fall,) = [m for m in report.missing if m.figure == FALL]
    assert fall.pages and fall.why == f"{key} lists {want} {times} times, not once"


def test_a_valuation_the_store_refuses_leaves_the_fall_missing_and_pages(world: World) -> None:
    Account.in_world(world)
    monday = Session(world, MON).stored()
    tuesday = Session(world, TUE).stored()
    world.store.unread = output_key(
        monday.runs.plan.deployment, monday.runs.run, monday.at, RECOVER_STAGE, VALUATION_OUTPUT
    )
    report = tuesday.report()
    assert missing(report) == {FALL: True}
    assert figure_pages(world) == [f"{FALL}:{TUE.isoformat()}"]


# A figure missing, in turn


def test_a_journal_that_halts_leaves_each_figure_missing_and_pages(world: World) -> None:
    Account.in_world(world)
    session = Session(world, MON).stored()
    # The opening entry's bytes are torn, so every read of the journal halts.
    (first,) = (world.root / "journal" / ACCOUNT).iterdir()
    first.write_bytes(b"torn")
    report = session.report()
    assert missing(report) == dict.fromkeys(
        (LONE_LEGS, WORST_LOSS, FALL, PAST_WINDOW, CLOSED), True
    )
    assert len(figure_pages(world)) == 5


def test_a_snapshot_it_cannot_read_leaves_the_worst_loss_and_fall_missing(world: World) -> None:
    account = Account.in_world(world)
    (buy,) = account.decide(MON, (GLD, 1))
    account.send(MON, buy)
    account.fill(MON, buy, 1, "200")
    report = Session(world, MON).stored(data_halt="the lake did not answer").report()
    assert missing(report) == {WORST_LOSS: True, FALL: True}
    assert report.lone_legs == () and report.past_window == ()


def test_constraints_of_another_strategy_leave_the_worst_loss_missing(world: World) -> None:
    account = Account.in_world(world)
    (buy,) = account.decide(MON, (GLD, 1))
    account.send(MON, buy)
    account.fill(MON, buy, 1, "200")
    report = Session(world, MON).stored(limits=replace(LIMITS, strategy="other")).report()
    assert missing(report) == {WORST_LOSS: True}
    assert "constraints of chan_bollinger, not one" in report.missing[0].why


# Shadow, where two causes are missing by construction


def test_on_shadow_an_empty_journal_shows_each_figure_missing_and_pages_nobody(
    world: World,
) -> None:
    report = Session(world, MON).stored().report()
    assert missing(report) == dict.fromkeys(
        (LONE_LEGS, WORST_LOSS, FALL, PAST_WINDOW, CLOSED), False
    )
    assert "holds no opening entry" in report.missing[0].why
    assert world.channel.alarms == []


@pytest.mark.parametrize("mode", [Mode.PAPER, Mode.LIVE])
def test_off_backtest_and_shadow_an_empty_journal_pages_each_figure(
    world: World, mode: Mode
) -> None:
    session = Session(world, MON, mode)
    session.runs.store_plan()
    session.runs.close(session.at)
    report = session.report()
    assert set(missing(report).values()) == {True}
    assert len(figure_pages(world)) == 5


def test_on_shadow_recovers_no_broker_halt_pages_nobody(world: World) -> None:
    account = Account.in_world(world)
    (buy,) = account.decide(MON, (GLD, 1))
    account.send(MON, buy)
    account.fill(MON, buy, 1, "200")
    # The halt the execution worker builds on shadow for a run handed faults, as recover stores
    # it. A rollback past #207 brings back the same halt for every shadow run.
    from ithildinruntime.execution.brokers.faults import EditCash, Faults
    from ithildinruntime.runtime.execution_worker import _brokers

    drilled = Faults(events={1: EditCash(Decimal(5))})
    built = _brokers(Mode.SHADOW, *[None] * 6, drilled)  # type: ignore[arg-type]
    assert isinstance(built, Halt) and built.reason.startswith(SHADOW_NO_BROKER)
    halt = built.reason
    Session(world, MON).stored(recover_halt=halt).report()
    report = Session(world, TUE).stored(recover_halt=halt).report()
    assert missing(report) == {WORST_LOSS: False, FALL: False}
    assert world.channel.alarms == []


def test_on_shadow_another_cause_still_pages(world: World) -> None:
    account = Account.in_world(world)
    (buy,) = account.decide(MON, (GLD, 1))
    account.send(MON, buy)
    account.fill(MON, buy, 1, "200")
    report = Session(world, MON).stored(recover_halt="data's snapshot is stale").report()
    assert missing(report) == {WORST_LOSS: True, FALL: True}
    assert sorted(figure_pages(world)) == [
        f"{FALL}:{MON.isoformat()}",
        f"{WORST_LOSS}:{MON.isoformat()}",
    ]


def test_a_worker_with_no_account_pages_each_journal_figure(world: World) -> None:
    session = Session(world, MON).stored()
    stage = session.stage()
    stage._account = None  # noqa: SLF001
    session.runs.report(session.at, stage)
    report = session.runs.written(session.at)
    assert set(missing(report).values()) == {True} and len(report.missing) == 5


def test_a_page_names_the_figure_and_the_session_and_no_value(world: World) -> None:
    Account.in_world(world)
    monday = Session(world, MON).stored()
    tuesday = Session(world, TUE).stored(value=987_654)
    world.store.unread = output_key(
        monday.runs.plan.deployment, monday.runs.run, monday.at, RECOVER_STAGE, VALUATION_OUTPUT
    )
    tuesday.report()
    (alarm,) = world.channel.alarms
    assert "987654" not in alarm.reason and "987,654" not in alarm.reason
    assert alarm.reason.startswith(f"the daily report of {TUE.isoformat()} shows its {FALL}")


def test_a_closure_is_listed_again_after_a_report_whose_closed_results_were_missing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ithildinruntime.monitoring import report as module

    account = Account.in_world(world)
    account.traded(MON, 10, "200")
    Session(world, MON).stored().report()
    account.traded(TUE, -10, "150")

    def broken(journal: Journal, entries: object) -> tuple:
        raise Halt("the positions could not be read")

    # Tuesday's report reads the journal through the closure, and its closed results go missing.
    with monkeypatch.context() as patched:
        patched.setattr(module, "positions", broken)
        tuesday = Session(world, TUE).stored().report()
    assert missing(tuesday) == {PAST_WINDOW: True, CLOSED: True}
    # So Wednesday lists the closure Tuesday could not.
    wednesday = Session(world, WED).stored().report()
    (closed,) = wednesday.closed_results or ()
    assert wednesday.closed_after is None and closed.r == D("-1.25000000")


def test_a_journal_the_store_does_not_answer_still_writes_the_report_and_pages(
    world: World,
) -> None:
    Account.in_world(world)
    session = Session(world, MON).stored()
    (first,) = (world.root / "journal" / ACCOUNT).iterdir()
    world.store.unread = f"journal/{ACCOUNT}/{first.name}"
    assert session.runs.report(session.at, session.stage()).halt is None
    report = session.runs.written(session.at)
    assert missing(report) == dict.fromkeys(
        (LONE_LEGS, WORST_LOSS, FALL, PAST_WINDOW, CLOSED), True
    )
    assert "could not be read: StoreUnavailable" in report.missing[0].why
    assert len(figure_pages(world)) == 5


def test_a_dropped_read_of_the_journal_leaves_the_report_as_it_is_with_none_dropped(
    tmp_path: Path,
) -> None:
    """#988: a report is stored for good, so one closed connection may not leave it short.

    Each read of the journal is dropped in turn, one a world, until a report
    makes fewer reads than that. A list and a read are dropped alike.
    """
    prefix = f"journal/{ACCOUNT}/"
    counting = threading.Lock()

    def reported(drop: int) -> tuple[DailyReport, int, list[str]]:
        world = World(tmp_path / str(drop))
        account = Account.in_world(world)
        account.traded(MON, 10, "200")
        session = Session(world, MON).stored()
        reads = 0

        def dropping(call: Callable) -> Callable:
            def made(key: str, *rest: object) -> object:
                nonlocal reads
                if key.startswith(prefix):
                    # A longer journal is read side by side, in threads.
                    with counting:
                        reads += 1
                        dropped = reads == drop
                    if dropped:
                        raise StoreUnavailable(key, "no answer: ConnectionClosedError")
                return call(key, *rest)

            return made

        world.store.get = dropping(world.store.get)  # type: ignore[method-assign]
        world.store.list = dropping(world.store.list)  # type: ignore[method-assign]
        return session.report(), reads, figure_pages(world)

    want, made, paged = reported(0)
    assert missing(want) == {} and made > 1
    drop = 0
    while True:
        drop += 1
        report, reads, pages = reported(drop)
        assert (report, pages) == (want, paged), drop
        if reads < drop:
            break
    assert drop > made


def test_a_read_dropped_long_after_another_leaves_no_figure_missing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read of every entry has a deadline of its own, whatever an earlier read used up."""
    from ithildinruntime.monitoring import report as module

    account = Account.in_world(world)
    account.traded(MON, 10, "200")
    session = Session(world, MON).stored()
    stage, said = session.stage(), []
    stage._tell = said.append  # noqa: SLF001
    real, full = world.store.list, []
    dropped: list[bool] = []

    def every(journal: Journal, entries: Iterable) -> object:
        full.append(True)
        world.timer.move(60)
        return positions(journal, entries)

    def dropping(prefix: str, after: str | None) -> object:
        # The first list of the session's window, and the first of the read of every entry.
        if prefix.startswith("journal/") and bool(full) not in dropped:
            dropped.append(bool(full))
            raise StoreUnavailable(prefix, "no answer: ConnectionClosedError")
        return real(prefix, after)

    monkeypatch.setattr(module, "positions", every)
    world.store.list = dropping  # type: ignore[method-assign]
    assert session.runs.report(session.at, stage).halt is None
    assert missing(session.runs.written(session.at)) == {}
    assert dropped == [False, True]
    # The fault under way was told once, and a read of the journal is what it names.
    assert said and said[0].startswith("S3 did not answer a read of journal/")


def test_a_report_that_halted_says_it_is_alive_before_it_reads_the_rest_of_the_journal(
    world: World,
) -> None:
    """A read that waited its whole deadline can be why it halted, and this one may wait too."""
    Account.in_world(world)
    session = Session(world, MON).stored()
    stage, done = session.stage(), []

    def halts(*given: object) -> DailyReport:
        done.append("halted")
        raise Halt("the report could not be made")

    stage._report = halts  # noqa: SLF001
    stage._page_journal = lambda read, day: done.append("journal")  # noqa: SLF001
    assert stage(_Item(session.at), lambda: done.append("alive")).halt is not None
    assert done[done.index("halted") :][:3] == ["halted", "alive", "journal"]


def test_the_report_says_it_is_alive_at_each_entry_it_reads(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The receive loop stops the heartbeat 30 seconds after a handler last reported."""
    from ithildinruntime.monitoring import report as module

    account = Account.in_world(world)
    account.traded(MON, 10, "200")
    session = Session(world, MON).stored()
    said: list[int] = []
    entries: list[int] = []

    def counted(journal: Journal, given: Iterable) -> object:
        before = len(said)
        read = []
        for one in given:
            read.append(one)
            entries.append(len(said) - before)
        return positions(journal, read)

    monkeypatch.setattr(module, "positions", counted)
    result = session.stage()(_Item(session.at), lambda: said.append(1))
    assert result.halt is None and len(entries) > 1
    assert entries == list(range(1, len(entries) + 1))


def test_the_worst_loss_reads_the_stress_move_held_to_the_records_and_rounds_up(
    world: World,
) -> None:
    # A second record of the strategy measured a larger move, 0.30000001, which the hold reads.
    larger = gates.stress_record(
        strategy=CHAN, vintage="c" * 64, stress_move=D("0.30000001"), leg=USO
    )
    account = Account.in_world(world)
    (buy,) = account.decide(MON, (GLD, 1))
    account.send(MON, buy)
    account.fill(MON, buy, 1, "200")
    report = Session(world, MON, records=(*RECORDS, larger)).stored().report()
    # 1 GLD at 210 moving 0.30000001 is 63.0000021, rounded up at four places as the gate does.
    (loss,) = report.worst_losses or ()
    assert loss.loss == D("63.0001")


def test_a_working_order_with_no_fill_shows_a_worst_loss(world: World) -> None:
    account = Account.in_world(world)
    (buy,) = account.decide(MON, (GLD, 5))
    account.send(MON, buy)
    (loss,) = Session(world, MON).stored().report().worst_losses or ()
    # 5 GLD the order could reach, at 210, moving 0.2.
    assert (loss.strategy, loss.loss) == (CHAN, D("210.0000"))


def test_on_a_backtest_an_empty_journal_pages_nobody(world: World) -> None:
    report = Session(world, MON, Mode.BACKTEST).stored().report()
    assert set(missing(report).values()) == {False} and len(report.missing) == 5
    assert world.channel.alarms == []


def test_on_shadow_a_recover_result_it_cannot_read_still_pages(world: World) -> None:
    account = Account.in_world(world)
    (buy,) = account.decide(MON, (GLD, 1))
    account.send(MON, buy)
    account.fill(MON, buy, 1, "200")
    session = Session(world, MON).stored()
    world.store.unread = result_key(
        session.runs.plan.deployment, session.runs.run, session.at, RECOVER_STAGE
    )
    report = session.report()
    assert missing(report) == {WORST_LOSS: True, FALL: True}


def test_on_shadow_a_gap_of_another_cause_beside_no_broker_still_pages_the_fall(
    world: World,
) -> None:
    account = Account.in_world(world)
    (buy,) = account.decide(MON, (GLD, 1))
    account.send(MON, buy)
    account.fill(MON, buy, 1, "200")
    Session(world, MON).stored(recover_halt="data's snapshot is stale").report()
    halt = f"{SHADOW_NO_BROKER} until #150 is closed"
    Session(world, TUE).stored(recover_halt=halt).report()
    # Monday's gap is no construction of shadow's, so Tuesday's missing fall pages.
    assert f"{FALL}:{TUE.isoformat()}" in figure_pages(world)


def test_each_figure_goes_missing_alone(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from ithildinruntime.monitoring import report as module

    Account.in_world(world)

    def broken(*args: object) -> list:
        raise Halt("the lone legs could not be read")

    with monkeypatch.context() as patched:
        patched.setattr(module, "lone_legs", broken)
        report = Session(world, MON).stored().report()
    assert missing(report) == {LONE_LEGS: True} and report.lone_legs is None
    # A position whose opening order the view does not hold leaves the window missing alone.
    stray = Position(ACCOUNT, CHAN, 1, None, (Counted("no-such-order", 1, D(RISK)),))
    with monkeypatch.context() as patched:
        patched.setattr(module, "positions", lambda journal, entries: (stray,))
        report = Session(world, TUE).stored().report()
    assert missing(report) == {PAST_WINDOW: True}
    assert "no-such-order" in report.missing[0].why
    assert figure_pages(world) == [
        f"{LONE_LEGS}:{MON.isoformat()}",
        f"{PAST_WINDOW}:{TUE.isoformat()}",
    ]


def test_v_is_read_at_a_sessions_first_decision_and_the_report_at_its_last(
    world: World,
) -> None:
    from ithildinruntime.core import PlanDecision

    Account.in_world(world)
    monday = Session(world, MON)
    last = monday.at
    early = last - timedelta(minutes=30)
    monday.runs.decisions = (early, last)
    monday.runs.plan = replace(
        monday.runs.plan,
        decisions=(PlanDecision(early, ("chan_bollinger",)), *monday.runs.plan.decisions),
    )
    monday.runs.store_plan()
    # Recover stored V at the first decision only, and halted at the last.
    monday.at = early
    v = gates.valuation(100_000, session=gates.TABLE.before(MON).day)
    monday.result(
        RECOVER_STAGE,
        monday.output(RECOVER_STAGE, CAPS_OUTPUT, HardCaps, CAPS),
        monday.output(RECOVER_STAGE, VALUATION_OUTPUT, Valuation, v),
    )
    monday.at = last
    monday.runs.close(last)
    snap = gates.snapshot({GLD: 210, USO: 68}, at=last, day=MON)
    monday.result(DATA_STAGE, monday.output(DATA_STAGE, SNAPSHOT_OUTPUT, Snapshot, snap))
    monday.result(RECOVER_STAGE, halt="a later decision's read")
    monday.result(RISK_STAGE, monday.output(RISK_STAGE, CONSTRAINTS_OUTPUT, Constraints, LIMITS))
    first = monday.report()
    assert first.fall is not None and first.fall.gaps == ()
    # Tuesday finds Monday's report at Monday's last decision, so it carries the peak.
    tuesday = Session(world, TUE).stored().report()
    assert tuesday.fall is not None and tuesday.fall.rebuilt is None


def test_the_window_counts_from_the_positions_opening_not_its_add(world: World) -> None:
    account = Account.in_world(world)
    (buy,) = account.decide(MON, (GLD, 1))
    account.send(MON, buy)
    account.fill(MON, buy, 1, "200")
    (add,) = account.decide(WED, (GLD, 1))
    account.send(WED, add)
    account.fill(WED, add, 1, "205")
    (past,) = Session(world, THU).stored().report().past_window or ()
    assert (past.opened, past.closes) == (MON, 3)


def test_a_run_whose_recover_stored_no_result_is_a_gap(world: World) -> None:
    Account.in_world(world)
    # Monday's run stored its plan and nothing else.
    Session(world, MON).runs.store_plan()
    tuesday = Session(world, TUE).stored().report()
    assert tuesday.fall is not None
    assert [(g.session, "is not stored" in g.why) for g in tuesday.fall.gaps] == [(MON, True)]
    assert figure_pages(world) == []


def test_a_loss_one_tick_past_minus_one_r_is_named_though_its_r_rounds_to_minus_one(
    world: World,
) -> None:
    account = Account.in_world(world)
    account.traded(MON, 10, "50000", risk="400000")
    Session(world, MON).stored().report()
    # Sold at 9999.9999: -500,000 + 99,999.999 is -400,000.001 on a risk of 400,000, which is
    # -1.0000000025R, which rounds to -1 at eight places, yet lies past -1R.
    account.traded(TUE, -10, "9999.9999")
    (closed,) = Session(world, TUE).stored().report().closed_results or ()
    # Its R is shown rounded down, so a listed result never reads as -1R.
    assert (closed.result, closed.r) == (D("-400000.0010"), D("-1.00000001"))


def test_a_read_of_the_positions_the_store_does_not_answer_still_writes_the_report(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ithildinruntime.core import StoreUnavailable
    from ithildinruntime.monitoring import report as module

    Account.in_world(world)

    def down(journal: Journal, entries: object) -> tuple:
        raise StoreUnavailable(f"journal/{ACCOUNT}/000000000001.json", "503 SlowDown: try later")

    monkeypatch.setattr(module, "positions", down)
    session = Session(world, MON).stored()
    assert session.runs.report(session.at, session.stage()).halt is None
    report = session.runs.written(session.at)
    assert missing(report) == {PAST_WINDOW: True, CLOSED: True}
    # The reason names the store's code and leaves out its own text.
    assert report.missing[0].why.endswith("could not be read: StoreUnavailable 503 SlowDown")


def test_a_previous_report_of_another_account_counts_for_nothing(world: World) -> None:
    account = Account.in_world(world)
    account.traded(MON, 10, "200")
    Session(world, MON).stored().report()
    account.traded(TUE, -10, "150")
    Session(world, TUE).stored().report()
    # Another account's journal, read from Wednesday, holds the same closure at its own numbers.
    other = Account(Journal(world.store, "other-1", WRITER), at_open(MON), "other-1")
    other.traded(MON, 10, "200")
    other.traded(TUE, -10, "150")
    wednesday = Session(world, WED).stored()
    stage = wednesday.stage()
    stage._account = "other-1"  # noqa: SLF001
    wednesday.runs.report(wednesday.at, stage)
    report = wednesday.runs.written(wednesday.at)
    assert report.account == "other-1" and report.closed_after is None
    assert len(report.closed_results or ()) == 1
    assert report.fall is not None and "another account" in (report.fall.rebuilt or "")


def test_a_closure_on_the_first_entry_after_the_previous_report_is_listed(world: World) -> None:
    account = Account.in_world(world)
    account.traded(MON, 10, "200")
    Session(world, MON).stored().report()
    # Tuesday's report reads through the sale's sending, and its fill is the next entry.
    (sale,) = account.decide(TUE, (GLD, -10), adding=False)
    account.send(TUE, sale)
    tuesday = Session(world, TUE).stored().report()
    assert tuesday.closed_results == ()
    closing = account.fill(WED, sale, -10, "150")
    assert closing == tuesday.read_through + 1  # type: ignore[operator]
    (closed,) = Session(world, WED).stored().report().closed_results or ()
    assert closed.closed == closing


# A later session's entries (#969)


@pytest.mark.parametrize("begins", ["read", "unmatched", "abandoned"])
def test_a_later_sessions_entries_move_nothing_in_the_report(tmp_path: Path, begins: str) -> None:
    """A backtest's next session can trade before this one's report reads the journal.

    Its first entry is a broker read, or one its recover journals before that read.
    """

    def monday(root: Path, traded: bool) -> DailyReport:
        world = World(root)
        account = Account.in_world(world)
        # Monday's send stage ended before the second leg went, so Tuesday's recover abandons it.
        legs = [(GLD, 10), (USO, -30)] if begins == "abandoned" else [(GLD, 10)]
        sent, *unsent = account.decide(MON, *legs)
        account.send(MON, sent)
        account.fill(MON, sent, 10, "200")
        session = Session(world, MON, Mode.BACKTEST).stored()
        if traded:
            for order in unsent:
                account.put(abandoned(order.client_order_id), decided(TUE))
            # Tuesday loses 500 on a risk of 400, and Wednesday opens a new position.
            account.traded(TUE, -10, "150")
            account.traded(WED, 5, "150")
            if begins == "unmatched":
                # A fill nobody sent, which leaves the newest view no book.
                account.put(unmatched_fill(fill("x::1", "x-1", 1, "200"), 2), decided(WED))
        stage = session.stage()
        stage._decisions = tuple(map(decided, (MON, TUE, WED)))  # noqa: SLF001
        session.runs.report(session.at, stage)
        assert world.channel.alarms == []
        return session.runs.written(session.at)

    alone = monday(tmp_path / "alone", False)
    assert alone.worst_losses and alone.closed_results == () and alone.missing == ()
    assert monday(tmp_path / "traded", True) == alone


def test_a_later_session_that_never_reads_the_broker_is_not_counted(world: World) -> None:
    """Recover halts before its read on a halt of data's, and journals the hold alone."""
    account = Account.in_world(world)
    account.traded(MON, 10, "200")
    # An entry built just before Tuesday's decision is still Monday's to count.
    held = [
        HoldEntry(f"execution-snapshot_unstored-20261201T{at}Z-1", "S3 failed")
        for at in ("203959", "204000")
    ]
    last = account.put(held[0], decided(TUE) - timedelta(microseconds=1))
    account.put(held[1], decided(TUE))
    session = Session(world, MON, Mode.BACKTEST).stored()
    stage = session.stage()
    stage._decisions = tuple(map(decided, (MON, TUE)))  # noqa: SLF001
    session.runs.report(session.at, stage)
    assert session.runs.written(session.at).read_through == last


def test_a_middle_sessions_report_counts_its_own_entries(world: World) -> None:
    """The report ends before a later session, and never before its own or an earlier one."""
    account = Account.in_world(world)
    account.traded(MON, 10, "200")
    account.traded(TUE, 5, "210")
    last = account.journal.view().through.seq
    account.traded(WED, -15, "150")
    session = Session(world, TUE, Mode.BACKTEST).stored()
    stage = session.stage()
    stage._decisions = tuple(map(decided, (MON, TUE, WED)))  # noqa: SLF001
    session.runs.report(session.at, stage)
    made = session.runs.written(session.at)
    assert made.read_through == last
    # 15 GLD at 210, moving 0.2 against them.
    assert made.worst_losses is not None
    assert [one.loss for one in made.worst_losses] == [D("630")]


def test_an_entry_no_later_session_of_the_plan_read_is_counted(world: World) -> None:
    """A run of one session, as on shadow and paper, reads its journal to the end."""
    account = Account.in_world(world)
    account.traded(MON, 10, "200")
    # Shadow's evening step reads at its own time, which no plan names.
    evening = gates.TABLE.session(MON).close + timedelta(hours=3)
    last = account.put(read(evening), evening)
    assert Session(world, MON).stored().report().read_through == last
