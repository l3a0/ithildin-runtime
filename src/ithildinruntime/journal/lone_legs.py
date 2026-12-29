"""Each lone leg one session's decisions left, and each close not done, from the journal alone.

docs/design.md's `### A fill is measured from the decision, and a position
depends on a market it does not control` asks for an alarm on a pair left with
one leg, and for the daily report to name it with its net exposure. Execution
raises two alarms, one at the read after the close and one a written time after
a pair's first fill, and monitoring's report shows what the first finds. So all
three read `lone_pairs` rather than copies of the rule.
It reads only a view of the journal, the session table and `core`.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime
from decimal import Decimal
from typing import NamedTuple

from ithildinruntime.core import (
    LONE_LEG_MOST,
    Fill,
    Halt,
    OrderIntent,
    OrderRecord,
    OrderState,
    Session,
    exact_product,
    exact_total,
    load_sessions,
)
from ithildinruntime.core.broker_step import leg_name

from .book import View
from .entries import DecisionEntry, StrategyOffEntry

__all__ = [
    "Closing",
    "LonePair",
    "closing_of",
    "lone_legs",
    "lone_pairs",
    "open_closes",
    "working_closes",
    "planned_orders",
    "session_orders",
    "timed_pairs",
]

_ZERO = Decimal(0)


def planned_orders(view: View, day: date) -> list[tuple[DecisionEntry, OrderIntent]]:
    """Each order the `decision` entries of the session of `day` planned, in the journal's order.

    An order of a `close` is not here, because its legs are no pair, so none is a lone leg.
    """
    sessions = load_sessions()
    return [
        (entry, intent)
        for _, entry in sorted(view.decisions.items())
        if sessions.opened_by(entry.decision_at).day == day
        for intent in entry.orders
    ]


def session_orders(view: View, day: date) -> list[OrderIntent]:
    """Each order planned at a decision of the session of `day`, a close's too, as journaled."""
    sessions = load_sessions()
    return [
        intent
        for _, entry in sorted([*view.decisions.items(), *view.closes.items()], key=lambda e: e[0])
        if sessions.opened_by(entry.decision_at).day == day
        for intent in entry.orders
    ]


class LonePair(NamedTuple):
    """One decision's legs of one strategy that have not each filled the same share.

    `first_order` is the client order id of its first leg. `first_fill` is the
    earliest time of any leg's fill, the broker's own or the platform's read of
    it where that is earlier, so a time stamped ahead of the clock holds back
    no alarm. `first_read` and `last_read` are when the platform first and last
    read one. All three are `None` where the journal holds no fill row of the
    pair. `said` names each leg, its filled and asked shares and its state, and
    the net exposure.
    """

    strategy: str
    decision_at: datetime
    first_order: str
    first_fill: datetime | None
    first_read: datetime | None
    last_read: datetime | None
    said: str


def lone_legs(
    view: View, planned: Iterable[tuple[DecisionEntry, OrderIntent]], day: date
) -> list[tuple[str, str]]:
    """Each lone leg the session of `day` left, as the alarm's scope and its reason.

    Its alarm is one check, at the read after the close, which a read that halts
    never reaches. The daily report reads it again over the journal through the
    session's entries, and shows what it finds without paging. The check a
    written time after a first fill, which pages whether or not a halt holds, is
    `execution.lone_leg`'s.
    """
    return [
        (
            pair.first_order,
            f"the pair of {pair.strategy} decided at {pair.decision_at.isoformat()} has a lone "
            f"leg after the close of {day.isoformat()}: {pair.said}",
        )
        for pair in lone_pairs(view, planned)
    ]


def lone_pairs(view: View, planned: Iterable[tuple[DecisionEntry, OrderIntent]]) -> list[LonePair]:
    """Each pair of `planned` whose legs have not each filled the same share of what they asked.

    A strategy's orders in one decision are its legs, and a pair is two or more.
    Different shares leave a net exposure the decision did not ask for. A pair
    filled at its own ratio, in part or whole, or not at all, is not here. The
    net exposure is the sum of its legs' fills at their prices, a buy above zero.
    """
    pairs: dict[tuple[datetime, str], list[OrderIntent]] = {}
    for entry, intent in planned:
        pairs.setdefault((entry.decision_at, intent.strategy), []).append(intent)
    found = []
    for (at, strategy), legs in pairs.items():
        if len(legs) < 2:
            continue
        held = [(leg, view.orders.get(leg.client_order_id)) for leg in legs]
        filled = [order.filled if order is not None else _ZERO for _, order in held]
        first, asked = filled[0], legs[0].qty
        # Each leg's share filled, compared across by cross products, so no division rounds.
        if all(
            exact_product("a leg's share", f, asked)
            == exact_product("a leg's share", first, leg.qty)
            for leg, f in zip(legs, filled, strict=True)
        ):
            continue
        said = [
            f"{leg_name(leg, _shown(leg, order))} filled {f} of {leg.qty}, "
            f"{order.state if order is not None else 'with no entry'}"
            for (leg, order), f in zip(held, filled, strict=True)
        ]
        fills = _leg_fills(view, [order for _, order in held if order is not None])
        found.append(
            LonePair(
                strategy=strategy,
                decision_at=at,
                first_order=legs[0].client_order_id,
                first_fill=min((min(f.at, f.received_at) for f in fills), default=None),
                first_read=min((f.received_at for f in fills), default=None),
                last_read=max((f.received_at for f in fills), default=None),
                said=f"{'; '.join(said)}, a net exposure of {_exposure(fills)} at its fill prices",
            )
        )
    return found


def timed_pairs(view: View, session: Session) -> list[LonePair]:
    """Each lone pair the timed check judges in `session`, in the journal's order.

    They are the session's own, and any of an earlier session with a fill the
    platform read `LONE_LEG_MOST` or more past the close before `session`. A
    read after the close that the broker did not answer leaves its fills to a
    later one, when the check of their own session may have ended. One such
    fill can also leave lone a pair whose legs had filled the same share.
    """
    sessions = load_sessions()
    since = sessions.before(session.day).close + LONE_LEG_MOST
    planned = [(entry, i) for _, entry in sorted(view.decisions.items()) for i in entry.orders]
    return [
        pair
        for pair in lone_pairs(view, planned)
        if sessions.opened_by(pair.decision_at).day == session.day
        or (pair.last_read is not None and pair.last_read >= since)
    ]


class Closing(NamedTuple):
    """What the journal says of one strategy's close after the broker's own trade.

    `fill` is the number of the `outside_fill` it closes. `left` names each
    instrument the strategy still holds, or is `None` where the journal gives no
    book, as while an unmatched fill holds the account. `working` is each order
    of a close the broker may still fill, and `declined` says a later switch-off
    ended the close, so no decision closes what is left. `off` is the tag and
    stored time of the switch-off the close goes out under, and no decision
    closes anything while another `off.json`, or none, stands.
    """

    fill: int
    left: tuple[str, ...] | None
    working: tuple[OrderRecord, ...]
    declined: bool
    off: tuple[str, datetime]


def closing_of(view: View, strategy: str) -> Closing | None:
    """The close of `strategy` that no switch-on has ended, or `None` where there is none.

    The journal shows no `off.json` written or deleted with no entry, so the
    order path reads that blob again before each order.
    """
    fill = view.closing(strategy)
    if fill is None:
        return None
    try:
        left = _left(view, strategy)
    except Halt:
        left = None
    working = working_closes(view, strategy)
    off = _version(view, fill)
    return Closing(fill, left, working, _declined(view, strategy, fill), (off.off, off.stored_at))


def _left(view: View, strategy: str) -> tuple[str, ...]:
    """Each instrument `strategy` still holds, or the `Halt` of a journal that gives no book."""
    held = view.book.positions_by_strategy.get(strategy, {})
    return tuple(sorted(name for name, qty in held.items() if qty != _ZERO))


def working_closes(view: View, strategy: str) -> tuple[OrderRecord, ...]:
    """Each order of a close of `strategy` at the broker or unanswered, by its id.

    A later trade that is not the broker's own ends the close, and an order it
    already sent can still fill, so this asks nothing of `View.closing`.
    """
    return tuple(
        order
        for _, order in sorted(view.live.items())
        if order.decision in view.closes and order.intent.strategy == strategy
    )


def open_closes(view: View, day: date) -> list[tuple[str, str]]:
    """Each strategy whose close is not done after the session of `day`, as a strategy and a reason.

    A strategy is closing from the broker's own trade until a person's switch-on
    or later switch-off, or a later trade that is not the broker's own, as
    `View.closing` and the journal's switch-offs say. It is named while it holds
    any position, a lone one included, with what became of each order its closes
    of the session planned. The reason names no quantity and no order id, as the
    page it goes on may not. The book is read only where a strategy is closing,
    so a journal that gives none halts this only then.
    """
    sessions = load_sessions()
    found = []
    for strategy in sorted({one.entry.strategy for one in view.outside_fills.values()}):
        closing = closing_of(view, strategy)
        if closing is None or closing.declined or not (left := _left(view, strategy)):
            continue
        ends = [
            f"{intent.instrument} {_ended(order)}"
            for _, entry in sorted(view.closes.items())
            if entry.strategy == strategy and sessions.opened_by(entry.decision_at).day == day
            for intent in entry.orders
            for order in (view.orders.get(intent.client_order_id),)
        ]
        said = (
            f"the legs its decisions planned ended {', '.join(ends)}"
            if ends
            else "no decision of the session planned one"
        )
        reason = (
            f"{strategy} still holds {', '.join(left)} after the close of "
            f"{day.isoformat()}, which the broker's own trade at entry {closing.fill} left it to "
            f"close: {said}"
        )
        found.append((strategy, reason))
    return found


def _ended(order: OrderRecord | None) -> str:
    """What became of a leg of a close, with the entry a person reads for a rejected one."""
    if order is None:
        return "with no entry"
    if order.state is not OrderState.REJECTED:
        return f"{order.state}"
    return f"{order.state} (journal entry {order.entries[-1].seq} holds the broker's answer)"


def _version(view: View, fill: int) -> StrategyOffEntry:
    """The switch-off the `outside_fill` at `fill` names, which its close goes out under."""
    version = view.persons[view.outside_fills[fill].entry.off]
    assert isinstance(version, StrategyOffEntry)
    return version


def _declined(view: View, strategy: str, fill: int) -> bool:
    """Whether a switch-off after the one the `outside_fill` at `fill` names ended its close.

    A switch-off is journaled after its write, so one stored first can be
    journaled last. It wrote no version over the one that stands, so it ends
    nothing. A store's times are whole seconds, so of two stored in one second the
    later entry reads as the one that stands.
    """
    named, version = view.outside_fills[fill].entry.off, _version(view, fill)
    return any(
        (entry.off, entry.stored_at) != (version.off, version.stored_at)
        and entry.stored_at >= version.stored_at
        for seq, entry in view.persons.items()
        if seq > named and isinstance(entry, StrategyOffEntry) and entry.strategy == strategy
    )


def _shown(leg: OrderIntent, order: OrderRecord | None) -> str:
    """A leg's id as the broker's site shows it, or its client order id before an `ack`."""
    if order is not None and order.broker_order_id:
        return order.broker_order_id
    return leg.client_order_id


def _leg_fills(view: View, orders: list[OrderRecord]) -> list[Fill]:
    """Each fill the journal gave `orders`.

    A fill an `outside_fill` brought in is left out, as each order's own count
    of its fills leaves it out.
    """
    brokers = {o.broker_order_id for o in orders if o.broker_order_id is not None}
    return [f for f in view.order_fills if f.broker_order_id in brokers]


def _exposure(fills: list[Fill]) -> Decimal:
    """The sum of `fills`, each at its price, a buy above zero."""
    moves = [exact_product("a fill's worth", f.qty, f.price) for f in fills]
    return exact_total("the net exposure", (_ZERO, *moves))
