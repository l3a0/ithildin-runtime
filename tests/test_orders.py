"""The order manager by hand: `plan_orders` and the `[execution]` section, for #146 and #582.

Every figure is made up. Each case builds a book and targets and reads back the
plan, so a rule of the contract that moved shows here as a wrong order.
"""

from __future__ import annotations

import subprocess
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.core import (
    STRATEGIES,
    BeforeClose,
    Halt,
    OrderType,
    Remainder,
    TargetPortfolio,
    TimeInForce,
    load_sessions,
    load_strategies,
    order_id,
    parse_strategy,
    to_utc,
)
from ithildinruntime.execution.orders import MOST_ORDERS, order_type, plan_close, plan_orders
from tests.support import gates
from tests.support.gates import GLD, USO, d

ROOT = Path(__file__).parents[1]
AT = datetime(2026, 11, 3, 21, tzinfo=UTC)
MOC = (OrderType.MARKET_ON_CLOSE, TimeInForce.CLS)
MARKET = (OrderType.MARKET, TimeInForce.DAY)
TABLE = load_sessions()
# A full day, and a half day whose close is 18:00 UTC.
FULL, HALF = date(2026, 11, 3), date(2026, 12, 24)
MICRO = timedelta(microseconds=1)
# The drill's section: a market order, and the closing auction from close−20.
BY_TIME = 'order = "market"\nclose_order = "market_on_close"\nclose_minutes = 20'
CHAN, PAIR = gates.CHAN, "pair"
ONE, NINE = Decimal(1), Decimal("1E-9")


def target(shares: dict, strategy: str = CHAN, at: datetime = AT) -> TargetPortfolio:
    return TargetPortfolio(at, strategy, {i: d(q) for i, q in shares.items()})


def plan(targets, book=None, step=ONE, types=None, off=(), closes=()):
    return plan_orders(
        targets,
        book if book is not None else gates.book(),
        types=types or {CHAN: MOC},
        share_step=step,
        decision_at=AT,
        off=off,
        closes=closes,
    )


def legs(made) -> list[tuple[str, str, Decimal]]:
    return [(o.strategy, o.instrument, o.qty) for o in made.orders]


@pytest.mark.parametrize(
    ("held", "wanted", "order"),
    [
        (0, 10, 10),  # opening long
        (0, -10, -10),  # opening short
        (10, 0, -10),  # closing a long
        (-10, 0, 10),  # closing a short
        (10, 15, 5),  # adding to a long
        (-10, -4, 6),  # cutting a short
        (10, -5, -15),  # crossing zero from long to short
        (-5, 10, 15),  # crossing zero from short to long
    ],
    ids=[
        "open-long",
        "open-short",
        "close-long",
        "close-short",
        "add",
        "cut",
        "cross-down",
        "cross-up",
    ],
)
def test_one_order_closes_the_gap(held, wanted, order) -> None:
    book = gates.book({CHAN: {GLD: held, USO: 0}})
    made = plan([target({GLD: wanted, USO: 0})], book)
    assert legs(made) == [(CHAN, GLD, d(order))]
    assert made.remainders == ()


def test_a_flat_target_on_a_flat_book_plans_nothing() -> None:
    made = plan([target({GLD: 0, USO: 0})])
    assert made.orders == () and made.remainders == ()


@pytest.mark.parametrize(
    ("step", "held", "wanted", "order", "left"),
    [
        (ONE, "0", "10.7", "10", "0.7"),
        (ONE, "0", "-10.7", "-10", "-0.7"),
        (ONE, "2.5", "0", "-2", "-0.5"),  # a split's fraction: the whole part is sold
        (NINE, "0", "10.7", "10.7", None),
        (NINE, "0", "0.0000000014", "0.000000001", "0.0000000004"),
        (NINE, "0", "-0.0000000014", "-0.000000001", "-0.0000000004"),
    ],
)
def test_a_remainder_rounds_toward_zero_and_is_named(step, held, wanted, order, left) -> None:
    book = gates.book({CHAN: {GLD: d(held), USO: 0}})
    made = plan([target({GLD: wanted, USO: 0})], book, step=step)
    assert legs(made) == [(CHAN, GLD, d(order))]
    expected = () if left is None else (Remainder(CHAN, GLD, d(left)),)
    assert made.remainders == expected


@pytest.mark.parametrize(
    ("wanted", "orders"),
    [("4", ["4"]), ("4.000000001", ["4"]), ("3.999999999", ["3"])],
    ids=["on-a-step", "one-past", "one-inside"],
)
def test_a_target_on_a_step_and_one_step_either_side(wanted, orders) -> None:
    made = plan([target({GLD: wanted, USO: 0})], step=ONE)
    assert [o.qty for o in made.orders] == [d(q) for q in orders]


def test_a_gap_below_one_step_plans_no_order_and_names_its_remainder() -> None:
    made = plan([target({GLD: "0.4", USO: 0})], step=ONE)
    assert made.orders == () and made.remainders == (Remainder(CHAN, GLD, d("0.4")),)


@pytest.mark.parametrize(("held", "open_qty", "wanted"), [(4, 6, 10), (4, -6, -2)])
def test_the_open_remainder_counts_toward_the_gap(held, open_qty, wanted) -> None:
    opened = gates.order(open_qty, GLD)
    book = gates.book({CHAN: {GLD: held, USO: 0}}, opens=[opened])
    # What is held and what is open together come to the target, so nothing more is needed.
    assert plan([target({GLD: wanted, USO: 0})], book).orders == ()


@pytest.mark.parametrize("open_qty", [6, -6], ids=["buy-open", "sell-open"])
def test_an_open_order_under_a_gap_halts(open_qty) -> None:
    opened = gates.order(open_qty, GLD)
    book = gates.book({CHAN: {GLD: 0, USO: 0}}, opens=[opened])
    with pytest.raises(Halt, match="has an open order in GLD and needs .* #272's"):
        plan([target({GLD: 1, USO: 0})], book)


def test_two_strategies_sort_by_strategy_then_instrument_and_number_from_01() -> None:
    types = {CHAN: MOC, PAIR: MOC}
    made = plan(
        [target({USO: 3, GLD: -2}, PAIR), target({USO: 1, GLD: 2})],
        types=types,
    )
    assert legs(made) == [
        (CHAN, GLD, d(2)),
        (CHAN, USO, d(1)),
        (PAIR, GLD, d(-2)),
        (PAIR, USO, d(3)),
    ]
    assert [o.client_order_id for o in made.orders] == [
        order_id(s, AT, n) for n, (s, _, _) in enumerate(legs(made), start=1)
    ]
    assert {(o.type, o.time_in_force) for o in made.orders} == {MOC}


def test_a_strategy_that_is_off_plans_nothing_and_its_target_is_still_checked() -> None:
    types = {CHAN: MOC, PAIR: MOC}
    made = plan([target({GLD: 2, USO: 0}), target({GLD: 5}, PAIR)], types=types, off={PAIR})
    assert legs(made) == [(CHAN, GLD, d(2))]
    with pytest.raises(Halt, match="hold none of pair"):
        plan([target({GLD: 2, USO: 0})], types=types, off={PAIR})


@pytest.mark.parametrize(
    ("targets", "said"),
    [
        ([], "hold none of chan"),
        ([target({GLD: 1}), target({GLD: 2})], "hold two of chan"),
        ([target({GLD: 1}, at=datetime(2026, 11, 2, 21, tzinfo=UTC))], "is of the decision at"),
        ([target({GLD: 1}), target({GLD: 1}, PAIR)], "pair, a strategy of no deployment"),
    ],
    ids=["none", "two", "another-decision", "another-strategy"],
)
def test_a_target_file_that_is_not_one_target_per_strategy_halts(targets, said) -> None:
    with pytest.raises(Halt, match=said):
        plan(targets)


@pytest.mark.parametrize(
    ("held", "opens"),
    [({GLD: 0, USO: 4}, []), ({GLD: 0}, [gates.order(2, USO)])],
    ids=["held", "open-order"],
)
def test_a_target_that_leaves_out_a_held_or_ordered_leg_halts(held, opens) -> None:
    book = gates.book({CHAN: held}, opens=opens)
    with pytest.raises(Halt, match="leaves out USO, .* never reads as zero"):
        plan([target({GLD: 1})], book)


def test_an_open_order_of_a_close_halts_no_other_strategy() -> None:
    """Its close may still work while its target asks for more, and the other one still trades.

    A strategy that is off for any other reason halts the decision, as one a halt stopped does.
    """
    book = gates.book({CHAN: {GLD: 10}}, (gates.order(-4),))
    ours = gates.order(-4).client_order_id
    types = {CHAN: MOC, PAIR: MOC}
    targets = (target({GLD: 10}), target({GLD: 5}, PAIR))
    for off in ((), (CHAN,)):
        with pytest.raises(Halt, match=f"{CHAN} has an open order in GLD"):
            plan(targets, book, types=types, off=off)
    made = plan(targets, book, types=types, off=(CHAN,), closes=(ours,))
    assert legs(made) == [(PAIR, GLD, d(5))]
    # The order counts only while its strategy is off, and only the close's own is let past.
    for off, closes in (((), (ours,)), ((CHAN,), ("another",))):
        with pytest.raises(Halt, match=f"{CHAN} has an open order in GLD"):
            plan(targets, book, types=types, off=off, closes=closes)


# The close of what a strategy holds after a broker's own trade


def closing(book, step=ONE, prices=None, strategy: str = CHAN):
    made = plan_close(
        strategy,
        book,
        type=MOC[0],
        time_in_force=MOC[1],
        share_step=step,
        decision_at=AT,
        mark=lambda i: d((prices or {GLD: 100, USO: 20})[i]),
    )
    assert [o.client_order_id for o in made] == [
        order_id(strategy, AT, n) for n in range(1, len(made) + 1)
    ]
    assert all((o.strategy, o.type, o.time_in_force) == (strategy, *MOC) for o in made)
    return [(o.instrument, o.qty) for o in made]


@pytest.mark.parametrize(
    ("held", "prices", "wanted"),
    [
        ({GLD: 3, USO: -5}, None, [(GLD, -3), (USO, 5)]),
        ({GLD: 3, USO: -50}, None, [(USO, 50), (GLD, -3)]),
        # Equal in dollars, so the instrument's name orders them.
        ({GLD: 1, USO: -5}, None, [(GLD, -1), (USO, 5)]),
        ({GLD: 0, USO: -5}, None, [(USO, 5)]),
        ({}, None, []),
    ],
)
def test_a_close_plans_each_leg_held_with_the_larger_in_dollars_first(held, prices, wanted) -> None:
    assert closing(gates.book({CHAN: held}), prices=prices) == wanted


@pytest.mark.parametrize(
    ("held", "opens", "wanted"),
    [
        (10, (-4,), [(GLD, -6)]),  # a closing order works, so only the rest is planned
        (10, (-4, -6), []),  # every share has an order that closes it
        (10, (-12,), []),  # more works than is held, and a close never buys it back
        (10, (4,), [(GLD, -10)]),  # an order that opens more may never fill
        (-10, (4,), [(GLD, 6)]),
        (-10, (-4,), [(GLD, 10)]),
    ],
)
def test_a_close_never_passes_flat_however_many_orders_fill(held, opens, wanted) -> None:
    orders = tuple(gates.order(qty, name=f"c-{n}") for n, qty in enumerate(opens))
    assert closing(gates.book({CHAN: {GLD: held}}, orders)) == wanted


def test_an_order_that_closes_one_instrument_shortens_no_other_leg() -> None:
    book = gates.book({CHAN: {GLD: 3, USO: 5}}, (gates.order(-1),))
    assert closing(book) == [(GLD, -2), (USO, -5)]


@pytest.mark.parametrize(
    ("held", "step", "wanted"),
    [("2.5", ONE, -2), ("-2.5", ONE, 2), ("0.4", ONE, None), ("0.4", d("0.1"), "-0.4")],
)
def test_a_close_rounds_toward_zero_to_the_share_step(held, step, wanted) -> None:
    expected = [] if wanted is None else [(GLD, d(wanted))]
    assert closing(gates.book({CHAN: {GLD: held}}), step) == expected


def test_a_close_of_one_strategy_reads_no_position_of_another() -> None:
    assert closing(gates.book({CHAN: {GLD: 3}}), strategy=PAIR) == []


def test_a_close_with_a_share_step_at_zero_halts() -> None:
    with pytest.raises(Halt, match="share step is 0"):
        closing(gates.book({CHAN: {GLD: 3}}), d(0))


def test_a_leg_held_at_zero_may_be_left_out() -> None:
    book = gates.book({CHAN: {GLD: 0, USO: 0}})
    assert legs(plan([target({GLD: 1})], book)) == [(CHAN, GLD, d(1))]


@pytest.mark.parametrize("count", [MOST_ORDERS - 1, MOST_ORDERS, MOST_ORDERS + 1])
def test_a_plan_of_more_than_99_orders_halts(count) -> None:
    names = [f"s{n:03d}" for n in range(count)]
    types = dict.fromkeys(names, MOC)
    targets = [target({GLD: 1}, name) for name in names]
    if count > MOST_ORDERS:
        with pytest.raises(Halt, match=f"holds {count} orders, past the 99"):
            plan(targets, types=types)
    else:
        assert len(plan(targets, types=types).orders) == count


def test_a_share_step_at_or_below_zero_halts() -> None:
    with pytest.raises(Halt, match="share step is 0"):
        plan([target({GLD: 1})], step=Decimal(0))


# The `[execution]` section


def config(execution: str | None):
    text = 'instruments = ["GLD", "USO"]\n'
    if execution is not None:
        text += f"[execution]\n{execution}\n"
    return parse_strategy(CHAN, text.encode())


def test_a_strategy_names_market_on_close_or_the_days_market_order() -> None:
    assert order_type(config('order = "market_on_close"'), AT) == MOC
    assert order_type(config('order = "market"'), AT) == MARKET


def close_less(day: date, minutes: int) -> datetime:
    return to_utc(day, BeforeClose(minutes), TABLE)


@pytest.mark.parametrize("day", [FULL, HALF], ids=["full-day", "half-day"])
@pytest.mark.parametrize(
    ("at", "taken"),
    [
        (lambda day: close_less(day, 20) - MICRO, MARKET),
        (lambda day: close_less(day, 20), MOC),
        (lambda day: close_less(day, 5), MOC),
        (lambda day: close_less(day, 0), MOC),
    ],
    ids=["before-close-20", "at-close-20", "at-close-5", "at-the-close"],
)
def test_a_decision_from_close_less_close_minutes_on_takes_close_order(day, at, taken) -> None:
    assert order_type(config(BY_TIME), at(day), TABLE) == taken


def test_the_boundary_is_counted_back_from_each_sessions_own_close() -> None:
    """Worked by hand: 2026-11-03 closes at 21:00 UTC, and 2026-12-24 at 18:00 UTC."""
    assert close_less(FULL, 20) == datetime(2026, 11, 3, 20, 40, tzinfo=UTC)
    assert close_less(HALF, 20) == datetime(2026, 12, 24, 17, 40, tzinfo=UTC)


def test_the_session_table_it_is_given_sets_the_close() -> None:
    """A table whose 2026-11-03 closes at 18:00 UTC moves the boundary to 17:40."""
    early = replace(TABLE.session(FULL), close=datetime(2026, 11, 3, 18, tzinfo=UTC))
    table = replace(TABLE, sessions={**TABLE.sessions, FULL: early})
    at = datetime(2026, 11, 3, 17, 40, tzinfo=UTC)
    assert order_type(config(BY_TIME), at - MICRO, table) == MARKET
    assert order_type(config(BY_TIME), at, table) == MOC
    assert order_type(config(BY_TIME), at, TABLE) == MARKET


def test_a_time_the_table_cannot_place_halts_once_the_close_keys_are_read() -> None:
    outside = datetime(TABLE.last.year + 1, 1, 5, 15, tzinfo=UTC)
    with pytest.raises(Halt, match="outside the session table's range"):
        order_type(config(BY_TIME), outside, TABLE)
    assert order_type(config('order = "market"'), outside, TABLE) == MARKET


def test_the_session_is_the_one_the_decision_belongs_to_not_its_date() -> None:
    """00:30 UTC on 2026-11-04 is after 2026-11-03's close, and before 2026-11-04's open."""
    late = datetime(2026, 11, 4, 0, 30, tzinfo=UTC)
    assert TABLE.opened_by(late).day == FULL
    assert order_type(config(BY_TIME), late, TABLE) == MOC


def test_close_minutes_sets_the_boundary() -> None:
    five = 'order = "market"\nclose_order = "market_on_close"\nclose_minutes = 5'
    assert order_type(config(five), close_less(FULL, 5) - MICRO, TABLE) == MARKET
    assert order_type(config(five), close_less(FULL, 5), TABLE) == MOC
    zero = 'order = "market"\nclose_order = "market_on_close"\nclose_minutes = 0'
    assert order_type(config(zero), close_less(FULL, 0) - MICRO, TABLE) == MARKET
    assert order_type(config(zero), close_less(FULL, 0), TABLE) == MOC


def test_a_section_with_no_close_keys_takes_order_at_every_decision() -> None:
    for at in (close_less(FULL, 20), close_less(FULL, 0)):
        assert order_type(config('order = "market"'), at, TABLE) == MARKET


def test_the_default_session_table_is_the_committed_one() -> None:
    assert order_type(config(BY_TIME), close_less(HALF, 20)) == MOC
    assert order_type(config(BY_TIME), close_less(HALF, 20) - MICRO) == MARKET


@pytest.mark.parametrize(
    ("section", "said"),
    [
        (None, r"has no \[execution\] section"),
        ("", r"has no \[execution\] section"),
        ('order = "limit"', "only market_on_close and market are sent"),
        ('order = "Market"', "names the order 'Market'"),
        ("order = 1", "names the order 1"),
        (
            'order = "market_on_close"\nstyle = "x"',
            r"holds style in \[execution\], whose keys are order, close_order and close_minutes",
        ),
        ('kind = "market_on_close"', r"holds kind in \[execution\]"),
        ('close_order = "market_on_close"\nclose_minutes = 20', r"names no order in \[execution\]"),
        (
            'order = "market"\nclose_order = "market_on_close"',
            r"names close_order in \[execution\] without close_minutes",
        ),
        ('order = "market"\nclose_minutes = 20', r"names close_minutes in \[execution\] without"),
        (
            'order = "market"\nclose_order = "limit"\nclose_minutes = 20',
            "names the close_order 'limit' in \\[execution\\], and only market_on_close and market",
        ),
        (
            'order = "market"\nclose_order = "market_on_close"\nclose_minutes = -1',
            "names close_minutes -1 in \\[execution\\], and it is a whole number of 0 or more",
        ),
        (
            'order = "market"\nclose_order = "market_on_close"\nclose_minutes = 20.0',
            r"names close_minutes Decimal\('20.0'\) in",
        ),
        (
            'order = "market"\nclose_order = "market_on_close"\nclose_minutes = true',
            "names close_minutes True in",
        ),
        (
            'order = "market"\nclose_order = "market_on_close"\nclose_minutes = "20"',
            "names close_minutes '20' in",
        ),
        (
            'order = "market"\nclose_order = "market_on_close"\nclose_minutes = 1000000000000',
            r"names close_minutes 1000000000000 in \[execution\]: .* no time at all",
        ),
    ],
    ids=[
        "absent",
        "empty",
        "unknown",
        "not-the-name",
        "not-text",
        "another-key",
        "only-another-key",
        "close-keys-without-order",
        "close-order-alone",
        "close-minutes-alone",
        "close-order-unknown",
        "close-minutes-negative",
        "close-minutes-not-whole",
        "close-minutes-true",
        "close-minutes-text",
        "close-minutes-past-any-time",
    ],
)
@pytest.mark.parametrize("at", [TABLE.session(FULL).open, AT], ids=["at-the-open", "at-the-close"])
def test_an_execution_section_it_cannot_read_halts_naming_the_strategy(section, said, at) -> None:
    """Each halts at every decision, since the section is read whole before the time."""
    with pytest.raises(Halt, match=said) as raised:
        order_type(config(section), at, TABLE)
    assert "strategy chan" in raised.value.reason


def tracked() -> list[str]:
    folder = STRATEGIES.relative_to(ROOT).as_posix()
    listed = subprocess.run(
        ["git", "ls-files", "--", folder], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.split()
    return sorted(Path(path).stem for path in listed)


@pytest.mark.parametrize("name", tracked())
def test_every_tracked_strategys_execution_section_reads(name) -> None:
    """So a bad key fails here rather than at shadow's first decision."""
    (made,) = load_strategies(STRATEGIES, [name])
    for at in (close_less(FULL, 20) - MICRO, close_less(FULL, 20)):
        assert order_type(made, at, TABLE) in (MOC, MARKET)
