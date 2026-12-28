"""The order manager: from each strategy's target and the book to the orders that close the gap.

`plan_orders` is a pure function, so the send stage, a test and a reader of the
journal's `decision` entry all get the same plan from the same inputs. It
refuses, by raising `Halt`, every input it cannot plan from rather than reading
it as a target of zero (hard limit 3).

1. Each strategy of the deployment has exactly one target, of this decision, and
   the target names every instrument its strategy's book holds or has an open
   order in.
2. One order per strategy and instrument is planned, for the target less the
   position less the strategy's own open orders there, at their unfilled
   remainder. It is rounded toward zero to the account's share step, and a
   quantity of zero plans no order. What the rounding leaves is a `Remainder`.
3. An open order in an instrument whose planned quantity is not zero halts,
   because cancelling and replacing an order is #272's. A market order for the
   day sent at one decision can still be working at a later decision of its
   session, and a broker may hold one that arrived after the close for the next
   session's open. This halt stops a later decision from trading more of it,
   and stands for a strategy a halt or a person switched off too. The one
   exception is an order of a close after a broker's own trade, which `closes`
   names. Its strategy is off and plans no order here, so a close still working
   halts no other strategy.
4. The orders are sorted by strategy and then instrument and numbered from 01.
   A plan of more than 99 orders halts, since an order id holds two digits.

`plan_close` plans the close of what one strategy still holds after a broker's
own trade, from the book alone, since that strategy's target is no longer read.

`order_type` reads the type a decision's orders take from its strategy's
`[execution]` section, which holds `order` and may hold `close_order` and
`close_minutes` together. Each type is `market_on_close` for the closing
auction or `market` for a market order for the day. A decision at or after
close−`close_minutes` of its own session takes `close_order`, and every other
decision takes `order`. With neither close key, every decision takes `order`.
A `market` order needs a decision before the close, because the risk gate halts
on a market order whose instrument the snapshot holds no quote of.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from fractions import Fraction
from typing import NamedTuple

from ithildinruntime.core import (
    BeforeClose,
    Book,
    Halt,
    InstrumentId,
    OrderIntent,
    OrderType,
    Remainder,
    SessionTable,
    StrategyConfig,
    TargetPortfolio,
    TimeInForce,
    load_sessions,
    order_id,
    to_utc,
)

__all__ = ["MOST_ORDERS", "Plan", "order_type", "plan_close", "plan_orders"]

# The most orders one decision may plan, since an order id numbers its place in two digits.
MOST_ORDERS = 99
# The order types a strategy's `[execution] order` and `close_order` may name, and what each sends.
_TYPES = {
    "market_on_close": (OrderType.MARKET_ON_CLOSE, TimeInForce.CLS),
    "market": (OrderType.MARKET, TimeInForce.DAY),
}
# The keys an `[execution]` section may hold, and the two that come together or not at all.
_KEYS = ("order", "close_order", "close_minutes")
_CLOSE_KEYS = ("close_order", "close_minutes")
_ZERO = Decimal(0)


class Plan(NamedTuple):
    """The orders one decision plans, in the plan's order, and what no order trades."""

    orders: tuple[OrderIntent, ...]
    remainders: tuple[Remainder, ...]


def order_type(
    strategy: StrategyConfig, decision_at: datetime, sessions: SessionTable | None = None
) -> tuple[OrderType, TimeInForce]:
    """The type and time in force of the orders `strategy` plans at `decision_at`.

    A decision at or after close−`close_minutes` of the session it belongs to
    takes `close_order`, and every other decision takes `order`. The section is
    read whole before the time, so a section it cannot read halts at every
    decision, naming the strategy: a missing or empty section, a key other than
    the three, one close key without the other, a type other than
    `market_on_close` and `market`, and a `close_minutes` that is not a whole
    number of 0 or more. With the close keys, a time the session table cannot
    place halts as `opened_by` does. Without them, the table is not read.
    """
    section = strategy.section("execution")
    where = f"strategy {strategy.name}'s configuration {strategy.source}"
    if odd := sorted(key for key in section if key not in _KEYS):
        raise Halt(
            f"{where} holds {', '.join(odd)} in [execution], whose keys are order, close_order "
            "and close_minutes"
        )
    found = _named(section, "order", where)
    held = [key for key in _CLOSE_KEYS if key in section]
    if not held:
        return found
    if len(held) == 1:
        (other,) = set(_CLOSE_KEYS) - set(held)
        raise Halt(
            f"{where} names {held[0]} in [execution] without {other}, and the two come together"
        )
    late = _named(section, "close_order", where)
    minutes = section["close_minutes"]
    if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes < 0:
        raise Halt(
            f"{where} names close_minutes {minutes!r} in [execution], and it is a whole number "
            "of 0 or more"
        )
    table = sessions if sessions is not None else load_sessions()
    day = table.opened_by(decision_at).day
    try:
        close_less = to_utc(day, BeforeClose(minutes), table)
    except Halt as halt:
        raise Halt(f"{where} names close_minutes {minutes} in [execution]: {halt.reason}") from halt
    return late if decision_at >= close_less else found


def _named(section: Mapping[str, object], key: str, where: str) -> tuple[OrderType, TimeInForce]:
    """The type `key` names in an `[execution]` section, which halts unless it is one sent."""
    named = section.get(key)
    if named is None:
        raise Halt(f"{where} names no {key} in [execution]")
    found = _TYPES.get(named) if isinstance(named, str) else None
    if found is None:
        raise Halt(
            f"{where} names the {key} {named!r} in [execution], and only market_on_close and "
            "market are sent"
        )
    return found


def plan_orders(
    targets: Sequence[TargetPortfolio],
    book: Book,
    *,
    types: Mapping[str, tuple[OrderType, TimeInForce]],
    share_step: Decimal,
    decision_at: datetime,
    off: Collection[str] = (),
    closes: Collection[str] = (),
) -> Plan:
    """The orders that move each strategy's book to its target, and what no order can move.

    `types` maps each strategy of the deployment to its order type, and is the
    list of strategies a target file must cover. A strategy in `off` plans no
    order, though its target is checked like every other. `closes` holds the id
    of each order of a close, and one still open halts nothing while its strategy
    is off.
    """
    if share_step <= _ZERO:
        raise Halt(f"the account's share step is {share_step}, and a step is above zero")
    by_strategy = _targets(targets, types, decision_at)
    planned: list[tuple[str, InstrumentId, Decimal]] = []
    remainders: list[Remainder] = []
    for strategy in sorted(by_strategy):
        target = by_strategy[strategy]
        held = book.positions_by_strategy.get(strategy, {})
        open_orders = book.open_orders_by_strategy.get(strategy, ())
        opened: dict[InstrumentId, Decimal] = {}
        for order in open_orders:
            opened[order.instrument] = opened.get(order.instrument, _ZERO) + order.qty
        halting = {
            order.instrument
            for order in open_orders
            if strategy not in off or order.client_order_id not in closes
        }
        if missing := sorted({*(i for i, q in held.items() if q != _ZERO), *opened} - {*target}):
            raise Halt(
                f"the target of {strategy} leaves out {', '.join(missing)}, which its book holds "
                "or has an open order in, and a leg left out never reads as zero"
            )
        for instrument in sorted(target):
            gap = target[instrument] - held.get(instrument, _ZERO) - opened.get(instrument, _ZERO)
            qty = _toward_zero(gap, share_step)
            if qty != gap:
                remainders.append(Remainder(strategy, instrument, gap - qty))
            if qty == _ZERO:
                continue
            if instrument in halting:
                raise Halt(
                    f"{strategy} has an open order in {instrument} and needs {qty} more, and "
                    "cancelling and replacing an order is #272's"
                )
            if strategy not in off:
                planned.append((strategy, instrument, qty))
    if len(planned) > MOST_ORDERS:
        raise Halt(f"the plan holds {len(planned)} orders, past the {MOST_ORDERS} one decision may")
    orders = tuple(
        OrderIntent(
            client_order_id=order_id(strategy, decision_at, place),
            strategy=strategy,
            instrument=instrument,
            qty=qty,
            type=types[strategy][0],
            time_in_force=types[strategy][1],
        )
        for place, (strategy, instrument, qty) in enumerate(planned, start=1)
    )
    return Plan(orders, tuple(remainders))


def plan_close(
    strategy: str,
    book: Book,
    *,
    type: OrderType,
    time_in_force: TimeInForce,
    share_step: Decimal,
    decision_at: datetime,
    mark: Callable[[InstrumentId], Decimal],
) -> tuple[OrderIntent, ...]:
    """One order for each leg `strategy` still holds, the larger in dollars first.

    Each order is on the closing side, for what the strategy holds less its open
    orders on that side, so the leg never passes flat however many of them fill.
    An open order on the other side is left out, since it may never fill, and
    the next decision closes what it adds. It is rounded toward zero to the
    account's share step, and a leg of zero plans no order.

    The larger leg goes first because the gate refuses a smaller one that would
    widen net past its cap. `mark` gives the price each is sized at.
    """
    if share_step <= _ZERO:
        raise Halt(f"the account's share step is {share_step}, and a step is above zero")
    legs: list[tuple[InstrumentId, Decimal]] = []
    for instrument, held in book.positions_by_strategy.get(strategy, {}).items():
        side = 1 if held > _ZERO else -1
        closing = sum(
            (
                order.qty
                for order in book.open_orders_by_strategy.get(strategy, ())
                if order.instrument == instrument and order.qty * side < _ZERO
            ),
            _ZERO,
        )
        left = _toward_zero(held + closing, share_step)
        if left * side > _ZERO:
            legs.append((instrument, -left))
    legs.sort(key=lambda leg: (-abs(leg[1] * mark(leg[0])), leg[0]))
    return tuple(
        OrderIntent(
            client_order_id=order_id(strategy, decision_at, place),
            strategy=strategy,
            instrument=instrument,
            qty=qty,
            type=type,
            time_in_force=time_in_force,
        )
        for place, (instrument, qty) in enumerate(legs, start=1)
    )


def _targets(
    targets: Sequence[TargetPortfolio],
    types: Mapping[str, tuple[OrderType, TimeInForce]],
    decision_at: datetime,
) -> dict[str, Mapping[InstrumentId, Decimal]]:
    """Each strategy's one target, which halts where the file is not one target per strategy."""
    found: dict[str, Mapping[InstrumentId, Decimal]] = {}
    for target in targets:
        if target.decision_at != decision_at:
            raise Halt(
                f"the target of {target.strategy} is of the decision at "
                f"{target.decision_at.isoformat()}, not of {decision_at.isoformat()}"
            )
        if target.strategy not in types:
            raise Halt(f"the targets hold one of {target.strategy}, a strategy of no deployment")
        if target.strategy in found:
            raise Halt(f"the targets hold two of {target.strategy}")
        found[target.strategy] = target.shares
    if missing := sorted(set(types) - set(found)):
        raise Halt(f"the targets hold none of {', '.join(missing)}")
    return found


def _toward_zero(qty: Decimal, step: Decimal) -> Decimal:
    """`qty` rounded toward zero to a whole number of `step`, worked out exactly."""
    steps = int(Fraction(qty) / Fraction(step))
    return step * steps if steps else _ZERO
