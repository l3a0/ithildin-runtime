"""A strategy's daily net result, each figure held to one worked by hand.

`core/results.py` says how a trade is charged and what halts. The prices, shares
and terms here are made up and round, so every expected figure can be checked
on paper, and the comment beside it shows the sum. Test 1 of #4, in
tests/test_replication.py, holds the same function to the replication's pinned
Sharpe ratio.
"""

from __future__ import annotations

import math
import random
import statistics
from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest

from ithildinruntime.core import (
    INTEREST_RATE,
    SESSIONS_A_YEAR,
    BrokerRecord,
    CostKind,
    CostSchedule,
    CostSide,
    CostTerm,
    DayResult,
    Fill,
    FillBasis,
    Halt,
    InstrumentId,
    PositionResult,
    RecordKind,
    StrategyResult,
    WonOrLost,
    load_sessions,
    sharpe_ratio,
    strategy_result,
)
from ithildinruntime.core.results import _KINDS

GLD, USO = InstrumentId("GLD"), InstrumentId("USO")
MON, TUE, WED, THU, FRI = (date(2026, 11, d) for d in (2, 3, 4, 5, 6))
CLOSE = FillBasis.OFFICIAL_CLOSE
ZERO = D(0)


def term(kind: CostKind, fixed="0", per_share="0", per_dollar="0", side=CostSide.BOTH) -> CostTerm:
    return CostTerm(kind, side, D(fixed), D(per_share), D(per_dollar), "made up")


# A trade is charged $1, a sale a cent a share more, and the gap is 0.1% of its dollars.
TERMS = (
    term(CostKind.CHARGE, fixed="1"),
    term(CostKind.CHARGE, per_share="0.01", side=CostSide.SELL),
    term(CostKind.GAP, per_dollar="0.001"),
)
COSTS = CostSchedule({GLD: TERMS, USO: TERMS})
FREE = CostSchedule({i: (term(CostKind.CHARGE), term(CostKind.GAP)) for i in (GLD, USO)})


def fill(
    day: date,
    qty: int | str,
    price: int | str,
    leg: InstrumentId = GLD,
    basis: FillBasis | None = None,
    order: str | None = None,
    **changes: object,
) -> Fill:
    """A fill at the session's close, of an order of its own unless `order` names one."""
    at = load_sessions().session(day).close
    name = f"{day.isoformat()}/{leg}/{qty}@{price}"
    made = dict(
        fill_id=name,
        correction_id=None,
        broker_order_id=order or name,
        client_order_id=None,
        instrument=leg,
        qty=D(qty),
        price=D(price),
        at_text="",
        at=at,
        received_at=at,
        excess_places=(),
        basis=basis,
    )
    return Fill(**{**made, **changes})  # type: ignore[arg-type]


def result(
    fills: list[Fill],
    marks: dict[date, dict[InstrumentId, D]],
    schedule: CostSchedule = COSTS,
    first: date = MON,
    last: date = FRI,
    held: dict[InstrumentId, D] | None = None,
    records: tuple[BrokerRecord, ...] = (),
) -> StrategyResult:
    return strategy_result(fills, marks, schedule, first, last, held=held or {}, records=records)


def gld(**closes: int) -> dict[date, dict[InstrumentId, D]]:
    days = {"mon": MON, "tue": TUE, "wed": WED, "thu": THU, "fri": FRI}
    return {days[name]: {GLD: D(close)} for name, close in closes.items()}


def nets(found: StrategyResult) -> list[D]:
    return [day.net for day in found.days]


# A position and the sessions it is held


def test_a_closed_position_is_charged_its_fees_and_ends_at_its_cash() -> None:
    found = result([fill(TUE, 10, 100), fill(THU, -10, 120)], gld(tue=100, wed=110))
    # Tuesday buys 10 at 100 for $1. Closing them there would sell 10 at 100: $1, 10 cents and a
    # gap of $1, so 2.10. Wednesday gains 100, and closing at 110 costs a dime more. Thursday
    # gains 100 and pays the sale's real 1.10 in place of the 2.20.
    assert found.days == (
        DayResult(MON, ZERO, ZERO, ZERO, ZERO),
        DayResult(TUE, ZERO, D("-3.10"), D("-3.10"), D("3.10")),
        DayResult(WED, D(100), D("99.90"), D("96.80"), ZERO),
        DayResult(THU, D(100), D("101.10"), D("197.90"), ZERO),
        DayResult(FRI, ZERO, ZERO, D("197.90"), ZERO),
    )
    (position,) = found.positions
    assert position == PositionResult(TUE, THU, D(200), D("2.10"))
    assert position.net == D("197.90") and position.came_to is WonOrLost.WON


def test_an_open_position_is_charged_what_closing_it_would_cost() -> None:
    found = result([fill(TUE, 10, 100)], gld(tue=100, wed=110), last=WED, held={GLD: D(10)})
    # 10 at 110 less the 1000 paid, less the $1 paid and the 1 + 0.10 + 1.10 to sell them.
    assert found.positions == (PositionResult(TUE, None, D(100), D("3.20")),)
    assert found.positions[0].came_to is None
    assert found.days[-1].total == found.positions[0].net == D("96.80")


def test_a_position_held_through_a_session_with_no_decision_is_still_marked() -> None:
    # Nothing traded on Wednesday or Thursday, and each still has a result of its own.
    found = result(
        [fill(TUE, 10, 100), fill(FRI, -10, 90)], gld(tue=100, wed=95, thu=105), schedule=FREE
    )
    assert nets(found) == [ZERO, ZERO, D(-50), D(100), D(-150)]
    assert found.positions == (PositionResult(TUE, FRI, D(-100), ZERO),)
    assert found.positions[0].came_to is WonOrLost.LOST


def test_a_short_earns_as_its_price_falls_and_closing_it_is_a_buy() -> None:
    found = result([fill(MON, -10, 100)], gld(mon=100, tue=90), last=TUE, held={GLD: D(-10)})
    # The sale is charged 1.10. Buying back 10 at 90 would cost $1 and a gap of 0.90.
    assert found.positions == (PositionResult(MON, None, D(100), D("3.00")),)


def test_the_result_moves_with_the_mark_in_a_day_and_not_over_the_position() -> None:
    fills = [fill(TUE, 10, 100), fill(THU, -10, 120)]
    at_close = result(fills, gld(tue=100, wed=110))
    at_decision = result(fills, gld(tue=98, wed=113))
    assert nets(at_close) != nets(at_decision)
    assert at_close.positions == at_decision.positions
    assert at_close.days[-1].total == at_decision.days[-1].total


def test_a_spread_earns_only_from_the_shares_each_leg_held() -> None:
    # Rule 3 of design.md's `### A result counts its positions` asks for both cases. The hedge
    # goes from 4 GLD short to 6 on Tuesday.
    fills = [fill(MON, 10, 50, USO), fill(MON, -4, 100), fill(TUE, -2, 100)]
    legs = {USO: D(10), GLD: D(-6)}
    flat = {day: {USO: D(50), GLD: D(100)} for day in (MON, TUE, WED)}
    still = result(fills, flat, FREE, last=WED, held=legs)
    assert nets(still) == [ZERO, ZERO, ZERO]
    # The same change of hedge costs its own sale, $1, two cents and closing 2 more at a gap of
    # 0.1% of 200, and nothing else.
    assert nets(result(fills, flat, last=WED, held=legs))[1] == -D("1.02") - D("0.20")

    moving = {
        MON: {USO: D(50), GLD: D(100)},
        TUE: {USO: D(51), GLD: D(103)},
        WED: {USO: D(53), GLD: D(104)},
    }
    fills[2] = fill(TUE, -2, 103)
    # Tuesday: 10 × 1 − 4 × 3. Wednesday: 10 × 2 − 6 × 1. Six short throughout would read −8, 14,
    # and four short throughout −2, 16.
    assert nets(result(fills, moving, FREE, last=WED, held=legs)) == [ZERO, D(-2), D(14)]


# What each fill is charged


def test_a_paper_fill_and_a_replayed_one_differ_by_the_gap_alone() -> None:
    marks = gld(tue=100, wed=110)
    paper = result([fill(TUE, 10, 100), fill(THU, -10, 120)], marks)
    replayed = result([fill(TUE, 10, 100, basis=CLOSE), fill(THU, -10, 120, basis=CLOSE)], marks)
    # 0.1% of the 1000 bought and of the 1200 sold.
    assert paper.positions[0].net - replayed.positions[0].net == D("1.00") + D("1.20")
    assert paper.positions[0].before_cost == replayed.positions[0].before_cost


@pytest.mark.parametrize(
    ("basis", "charged"),
    [
        # The broker's own price, and the ask or the bid, hold the gap already.
        (None, "1"),
        (FillBasis.QUOTE, "1"),
        # A close holds none, so 0.1% of 1000 joins the $1.
        (FillBasis.SIGNAL_CLOSE, "2.000"),
        (FillBasis.OFFICIAL_CLOSE, "2.000"),
    ],
)
def test_each_kind_of_fill_is_charged_its_gap_once(basis: FillBasis | None, charged: str) -> None:
    found = result([fill(MON, 10, 100, basis=basis)], gld(mon=100), last=MON, held={GLD: D(10)})
    assert found.positions[0].cost == D(charged) + D("2.10")


def test_every_basis_a_fill_can_carry_says_what_it_is_charged() -> None:
    assert set(_KINDS) == {None, *FillBasis}


def test_an_order_filled_in_parts_pays_its_fixed_cost_once() -> None:
    whole = result([fill(MON, 10, 100), fill(TUE, -10, 100)], gld(mon=100), last=TUE)
    # The sale fills in two parts, one of them the next session.
    parts = result(
        [
            fill(MON, 10, 100),
            fill(TUE, -4, 100, order="sale"),
            fill(WED, -6, 100, order="sale"),
        ],
        gld(mon=100, tue=100),
        last=WED,
    )
    assert parts.positions[0].cost == whole.positions[0].cost == D("2.10")
    # Two orders are two trades.
    two = result(
        [fill(MON, 10, 100), fill(TUE, -4, 100), fill(TUE, -6, 100)], gld(mon=100), last=TUE
    )
    assert two.positions[0].cost == D("3.10")


def test_what_the_broker_booked_stands_beside_the_result_and_changes_none() -> None:
    def record(kind: RecordKind, amount: str) -> BrokerRecord:
        at = datetime(2026, 11, 3, tzinfo=UTC)
        return BrokerRecord(kind.value, kind, D(amount), None, at, at, ())

    marks = gld(tue=100, wed=110)
    fills = [fill(TUE, 10, 100), fill(THU, -10, 120)]
    alone = result(fills, marks)
    beside = result(
        fills,
        marks,
        records=(
            record(RecordKind.FEE, "-0.35"),
            record(RecordKind.INTEREST, "-0.10"),
            record(RecordKind.DIVIDEND, "2"),
            record(RecordKind.OTHER, "-1"),
            # The owner's own cash is neither a gain nor a loss.
            record(RecordKind.DEPOSIT, "5000"),
            record(RecordKind.WITHDRAWAL, "-300"),
        ),
    )
    assert beside.booked == D("0.55") and alone.booked == 0
    assert beside.days == alone.days and beside.positions == alone.positions


# Where a position starts and ends


def test_a_strategy_that_goes_flat_and_opens_again_holds_two_positions() -> None:
    found = result(
        [fill(MON, 10, 100), fill(TUE, -10, 101), fill(WED, 10, 102), fill(THU, -10, 102)],
        gld(mon=100, wed=102),
        FREE,
    )
    assert found.positions == (
        PositionResult(MON, TUE, D(10), ZERO),
        PositionResult(WED, THU, ZERO, ZERO),
    )
    # The second closed at exactly zero, so it is a position and neither a win nor a loss.
    assert [p.came_to for p in found.positions] == [WonOrLost.WON, WonOrLost.EVEN]


def test_a_flip_in_one_fill_is_one_position_and_one_leg_at_zero_is_not_flat() -> None:
    flip = result(
        [fill(MON, 10, 100), fill(TUE, -20, 101), fill(WED, 10, 100)],
        gld(mon=100, tue=101),
        FREE,
    )
    assert flip.positions == (PositionResult(MON, WED, D(20), ZERO),)
    marks = {MON: {GLD: D(100), USO: D(50)}, TUE: {USO: D(50)}}
    legs = result(
        [
            fill(MON, 10, 100),
            fill(MON, -5, 50, USO),
            fill(TUE, -10, 100),
            fill(WED, 5, 48, USO),
        ],
        marks,
        FREE,
    )
    assert legs.positions == (PositionResult(MON, WED, D(10), ZERO),)


def test_a_flip_filled_in_parts_that_stops_at_zero_is_still_one_position() -> None:
    # The journal counts an order with shares left to fill as working, and its strategy as not flat.
    found = result(
        [
            fill(MON, 10, 100),
            fill(TUE, -10, 101, order="flip"),
            fill(TUE, -5, 101, order="flip"),
            fill(WED, 5, 100),
        ],
        gld(mon=100, tue=101),
        FREE,
    )
    assert found.positions == (PositionResult(MON, WED, D(15), ZERO),)


def test_a_position_opened_and_closed_in_one_session_needs_no_mark() -> None:
    found = result([fill(MON, 10, 100), fill(MON, -10, 99)], {}, FREE, last=MON)
    assert nets(found) == [D(-10)]
    assert found.positions == (PositionResult(MON, MON, D(-10), ZERO),)


def test_the_days_and_the_positions_come_to_one_total() -> None:
    fills = [
        fill(MON, 7, 101, basis=CLOSE),
        fill(TUE, -7, 99, basis=CLOSE),
        fill(WED, -3, 98, basis=CLOSE),
        fill(WED, 11, "51.37", USO, basis=CLOSE),
    ]
    marks = {
        MON: {GLD: D(101)},
        WED: {GLD: D(98), USO: D("51.37")},
        THU: {GLD: D(97), USO: D("50.02")},
        FRI: {GLD: D(99), USO: D("52.5")},
    }
    found = result(fills, marks, held={GLD: D(-3), USO: D(11)})
    assert sum(nets(found)) == found.days[-1].total == sum(p.net for p in found.positions)
    assert [p.closed for p in found.positions] == [TUE, None]


def test_an_overnight_fill_counts_in_the_session_before_it() -> None:
    # 01:00 UTC on Wednesday is Tuesday evening in New York.
    late = fill(TUE, 10, 100, at=datetime(2026, 11, 4, 1, tzinfo=UTC))
    found = result([late], gld(tue=101, wed=101), FREE, last=WED, held={GLD: D(10)})
    assert nets(found) == [ZERO, D(10), ZERO]


# The fall from the peak


def test_the_fall_starts_from_zero_and_ends_at_a_new_peak() -> None:
    found = result(
        [fill(MON, 10, 100)],
        gld(mon=100, tue=97, wed=105, thu=101, fri=102),
        FREE,
        held={GLD: D(10)},
    )
    # Totals of 0, -30, 50, 10 and 20: 30 below the start, then a peak of 50 never seen again.
    assert [day.fall for day in found.days] == [ZERO, D(30), ZERO, D(40), D(30)]
    assert max(day.fall for day in found.days) == 40


# What halts


def test_a_missing_mark_halts_naming_the_instrument_and_the_session() -> None:
    fills = [fill(TUE, 10, 100), fill(THU, -10, 120)]
    with pytest.raises(Halt, match="GLD is held on 2026-11-04 and has no mark"):
        result(fills, gld(tue=100))
    with pytest.raises(Halt, match="GLD is held on 2026-11-04 and has no mark"):
        result(fills, {**gld(tue=100), WED: {USO: D(50)}})


@pytest.mark.parametrize("price", ["0", "-1", "NaN"])
def test_a_mark_that_is_no_price_halts(price: str) -> None:
    with pytest.raises(Halt, match="GLD's mark for 2026-11-03 is"):
        result([fill(TUE, 10, 100)], {TUE: {GLD: D(price)}}, last=TUE, held={GLD: D(10)})


def test_a_missing_fill_halts_naming_the_instrument() -> None:
    bought = fill(TUE, 10, 100)
    with pytest.raises(Halt, match="the fills of GLD come to 10 shares .* holds 0"):
        result([bought], gld(tue=100), last=TUE)
    with pytest.raises(Halt, match="the fills of USO come to 0 shares .* holds -5"):
        result([bought], gld(tue=100), last=TUE, held={GLD: D(10), USO: D(-5)})
    # It is named before the marks a phantom holding would ask for.
    with pytest.raises(Halt, match="a fill is missing"):
        result([bought], {}, last=TUE)


@pytest.mark.parametrize("kind", list(CostKind))
def test_a_missing_term_halts_naming_the_instrument_and_the_kind(kind: CostKind) -> None:
    left = CostSchedule({GLD: tuple(t for t in TERMS if t.kind is not kind)})
    with pytest.raises(Halt, match=f"GLD has no {kind} term"):
        result([fill(TUE, 10, 100, basis=CLOSE)], gld(tue=100), left, held={GLD: D(10)})
    # A paper fill is charged no gap, and closing what it holds is.
    with pytest.raises(Halt, match=f"GLD has no {kind} term"):
        result([fill(TUE, 10, 100)], gld(tue=100), left, held={GLD: D(10)})


@pytest.mark.parametrize(
    ("bad", "said"),
    [
        (fill(date(2026, 10, 30), 10, 100), "is of 2026-10-30, outside 2026-11-02 to 2026-11-06"),
        (fill(date(2026, 11, 9), 10, 100), "is of 2026-11-09, outside"),
        (fill(TUE, 0, 100), "is for zero shares"),
        (fill(TUE, 10, 0), "is priced at 0, not above zero"),
        (fill(TUE, 10, 100, correction_id="c-1"), "carries a correction's id"),
        (fill(TUE, "NaN", 100), "not a finite decimal"),
        (fill(TUE, 10, "Infinity"), "not a finite decimal"),
    ],
)
def test_a_fill_the_result_cannot_count_halts(bad: Fill, said: str) -> None:
    with pytest.raises(Halt, match=said):
        result([bad], gld(tue=100, wed=100, thu=100, fri=100), held={GLD: D(10)})


def test_a_fill_listed_twice_halts() -> None:
    bought = fill(TUE, 10, 100)
    with pytest.raises(Halt, match="is listed twice"):
        result([bought, bought], gld(tue=100), last=TUE, held={GLD: D(20)})


def test_a_span_with_no_session_halts() -> None:
    with pytest.raises(Halt, match="there is no session from 2026-11-03 to 2026-11-02"):
        result([], {}, first=TUE, last=MON)
    with pytest.raises(Halt, match="holds no session on 2026-11-07"):
        result([], {}, last=date(2026, 11, 7))


def test_a_strategy_that_never_traded_made_zero_each_session() -> None:
    found = result([], {})
    assert nets(found) == [ZERO] * 5 and found.positions == () and found.booked == 0


# The Sharpe ratio and its standard error


def test_the_sharpe_ratio_and_its_error_match_a_hand_calculation() -> None:
    found = sharpe_ratio([D(30), D(-10), D(10), D(10)], D(1000))
    # The results are 3%, -1%, 1% and 1% of the gross: a mean of 1%, squares of 4, 4, 0 and 0
    # summing to 8 in hundredths of a percent, so a variance of 8/3.
    assert found.ratio == pytest.approx(math.sqrt(252) * 1 / math.sqrt(8 / 3), rel=1e-12)
    # With the n divisor the variance is 2, so z is √2, -√2, 0, 0 and the daily ratio r is 1/√2.
    # Each day's pull is z - r(z² - 1)/2: √2 - q, -√2 - q, q, q, with q = 1/(2√2). Their squares
    # sum to 2(2 + q²) + 2q² = 4.5 and their products a day apart to -(2 - q²) - q(√2 + q) + q²,
    # which is -2 + 1/8 - 1/2 = -2.375 with q² = 1/8 and q√2 = 1/2.
    repeats = -2.375 / 4.5
    error = math.sqrt(4.5 / 4 * (1 + repeats) / (1 - repeats) / 4)
    assert found.standard_error == pytest.approx(math.sqrt(252) * error, rel=1e-12)
    assert found[2:] == (4, D(1000), SESSIONS_A_YEAR, INTEREST_RATE) == (4, D(1000), 252, 0)


def test_the_ratio_does_not_depend_on_the_gross_it_is_quoted_over() -> None:
    results = [D(30), D(-10), D(10), D(10)]
    assert sharpe_ratio(results, D(500)).ratio == pytest.approx(
        sharpe_ratio(results, D(1000)).ratio, rel=1e-12
    )


@pytest.mark.parametrize(
    ("results", "said"),
    [
        ([], "there are 0 daily results"),
        ([D(1)], "there are 1 daily results"),
        ([D("0.1")] * 3, "are all equal"),
        ([D(1), D("NaN")], "daily result 2 of 2 is not a finite number"),
        # A mean of 1.6 over a spread of 1.2, where every day pulls the ratio by nothing.
        ([D(4), D(1), D(1), D(1), D(1)], "no standard error"),
    ],
)
def test_a_ratio_that_says_nothing_halts(results: list[D], said: str) -> None:
    with pytest.raises(Halt, match=said):
        sharpe_ratio(results, D(1000))


@pytest.mark.parametrize("gross", ["0", "-1", "NaN"])
def test_a_gross_that_is_no_size_halts(gross: str) -> None:
    with pytest.raises(Halt, match="the stated gross"):
        sharpe_ratio([D(1), D(2)], D(gross))


@pytest.mark.parametrize(("carried", "inside"), [(0.0, True), (0.4, True), (0.4, False)])
def test_the_error_matches_the_spread_of_ratios_from_a_known_series(
    carried: float, inside: bool
) -> None:
    """600 made-up series whose answer is known, each day repeating `carried` of the one before.

    The mark was set before the first run: the median error is within 12% of
    the spread the 600 ratios really had. The last case shuffles each series, which
    hides the dependence from the error, and must fail the same mark.
    """
    draw = random.Random(911)
    ratios, errors = [], []
    for _ in range(600):
        day, series = draw.gauss(0, 1), []
        for _ in range(500):
            day = carried * day + math.sqrt(1 - carried**2) * draw.gauss(0, 1)
            series.append(day + 0.05)
        ratios.append(sharpe_ratio(series, D(1)).ratio)
        if not inside:
            draw.shuffle(series)
        errors.append(sharpe_ratio(series, D(1)).standard_error)
    off = statistics.median(errors) / statistics.stdev(ratios) - 1
    assert (abs(off) < 0.12) is inside, off
