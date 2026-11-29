"""The one comparison of the platform's book with a broker's account.

docs/architecture/05-building-blocks.md's `##### One function lists the
differences from the broker` names its four callers, and each decides only what
to do with what it lists. It computes nothing it was not handed and reads no
clock.

What it compares, exactly and with no tolerance:

1. **Positions**, by instrument: the sum of every strategy's against the
   broker's. One the book does not hold is zero there, and one the broker does
   not list is missing, which agrees with a sum of zero alone.
2. **Open orders**, by the broker's order id, each in its instrument, signed
   shares, filled total and client order id. One on either side alone is a
   difference, and so is one the broker lists twice, two records the caller hands
   that hold one broker's id, and one the broker lists in any state
   but working or of another type or time in force. An order the journal holds
   `CancelSent` may be listed working or pending a cancel, since the broker may
   not yet have taken the cancel, and any other state is a difference. A book's open orders carry no
   broker's id, so the caller hands the journal's records of them beside it, such
   as every order that has not ended, and a record of no order the book holds
   open is left out. An open order with no record, or whose record holds no
   broker's id, such as one that is `Approved`, is on the book's side alone.
3. **Cash**.

A difference reaches a person, so its words hold none of a broker's text. An
instrument is shown where it is a name, a broker's order id where it is one the
journal takes, and a client order id only where it is a stamp of the platform's.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from .halt import Halt
from .keys import read_order_id
from .names import is_broker_id, shows_instrument
from .records import AccountRead, Book, BrokerOrder, BrokerState, OrderRecord, OrderState
from .valuing import position

__all__ = ["Compared", "Difference", "broker_id_shown", "reconcile"]

_ZERO = Decimal(0)


class Compared(StrEnum):
    """What a difference is in."""

    POSITION = "position"
    OPEN_ORDER = "open order"
    CASH = "cash"


@dataclass(frozen=True)
class Difference:
    """One thing the book and the broker do not agree on, with each side's.

    - `name` is the instrument, the broker's order id, or the client order id
      of an order the book holds under no broker's id. It is empty for cash.
    - `book` and `broker` are the shares, the order or the cash of each side,
      and `None` where that side holds none.
    - `fields` names each field of an order both sides hold that differs, and
      is `("listed twice",)` for one the broker lists more than once, or for two
      records handed in that hold one broker's id. It is `("late",)` for an order
      the broker alone lists under the client order id of a late order, one a
      takeover of the account's lease found sent with no answer and absent from
      the broker's list it stored.
    """

    of: Compared
    name: str
    book: Decimal | OrderRecord | None
    broker: Decimal | BrokerOrder | None
    fields: tuple[str, ...] = ()

    def __str__(self) -> str:
        if self.of is Compared.CASH:
            return f"cash is {self.book} in the book and {self.broker} at the broker"
        if self.of is Compared.POSITION:
            held = "none" if self.broker is None else f"{self.broker}"
            return f"{_instrument(self.name)} is {self.book} in the book and {held} at the broker"
        ours = None if not isinstance(self.book, OrderRecord) else self.book
        theirs = None if not isinstance(self.broker, BrokerOrder) else self.broker
        if self.fields == (_TWICE,) and self.broker is None:
            name = broker_id_shown(self.name)
            return f"two records of the book's open orders hold the broker's id {name}"
        if self.fields == (_TWICE,):
            return f"the broker lists its order {broker_id_shown(self.name)} more than once"
        if self.fields == (_LATE,) and theirs is not None:
            return (
                f"the broker's order {broker_id_shown(self.name)} is open at the broker alone "
                f"under {_client(theirs.client_order_id)}, a late order under an older lease: a "
                "takeover found it sent with no answer, and the broker's list it stored omits it. "
                "It may be working at the broker, so a person looks it up there"
            )
        if ours is not None and theirs is not None:
            parts = [f"{f} {_field(f, ours, theirs)}" for f in self.fields]
            return f"the order {_order(self.name, ours)} differs in {', '.join(parts)}"
        if ours is not None:
            return f"the order {_order(self.name, ours)} is open in the book alone, {ours.state}"
        if theirs is None:
            return f"the order {self.name} is open in the book and no record of it was handed in"
        return (
            f"the broker's order {broker_id_shown(self.name)}, {theirs.qty} of "
            f"{_instrument(theirs.instrument)} under {_client(theirs.client_order_id)}, is open "
            "at the broker alone"
        )


def reconcile(
    book: Book,
    orders: Iterable[OrderRecord],
    account: AccountRead,
    late: Iterable[str] = (),
) -> tuple[Difference, ...]:
    """Every difference between a book, with the journal's records of its open orders, and a read.

    They come sorted: positions by instrument, open orders by name, then cash.
    The caller has checked that every part of the read is whole. `late` names
    each late order the journal's takeovers found, which only names a difference.
    """
    opens = _open_orders(book, orders, account, frozenset(late))
    return (*_positions(book, account), *opens, *_cash(book, account))


def _positions(book: Book, account: AccountRead) -> list[Difference]:
    theirs = account.positions.positions
    names = {i for held in book.positions_by_strategy.values() for i in held} | set(theirs)
    found = []
    for name in sorted(names):
        ours, listed = position(book, name), theirs.get(name)
        if ours != (_ZERO if listed is None else listed):
            found.append(Difference(Compared.POSITION, name, ours, listed))
    return found


def _open_orders(
    book: Book, orders: Iterable[OrderRecord], account: AccountRead, late: frozenset[str]
) -> list[Difference]:
    opens = {o.client_order_id for held in book.open_orders_by_strategy.values() for o in held}
    records = {o.intent.client_order_id: o for o in orders if o.intent.client_order_id in opens}
    found = [
        Difference(Compared.OPEN_ORDER, o.client_order_id, None, None)
        for held in book.open_orders_by_strategy.values()
        for o in held
        if o.client_order_id not in records
    ]
    ours: dict[str, OrderRecord] = {}
    for name, order in records.items():
        if order.broker_order_id is None:
            found.append(Difference(Compared.OPEN_ORDER, name, order, None))
        elif order.broker_order_id in ours:
            # The journal gives no two orders one id, so a caller handed two records of one.
            found.append(
                Difference(Compared.OPEN_ORDER, order.broker_order_id, order, None, (_TWICE,))
            )
        else:
            ours[order.broker_order_id] = order
    listed: dict[str, list[BrokerOrder]] = {}
    for theirs in account.open_orders.orders:
        listed.setdefault(theirs.broker_order_id, []).append(theirs)
    for name in {*ours, *listed}:
        order, copies = ours.get(name), listed.get(name, [])
        first = copies[0] if copies else None
        fields: tuple[str, ...] = ()
        if len(copies) > 1:
            fields = (_TWICE,)
        elif order is not None and first is not None:
            fields = _differing(order, first)
            if not fields:
                continue
        elif first is not None and first.client_order_id in late:
            fields = (_LATE,)
        found.append(Difference(Compared.OPEN_ORDER, name, order, first, fields))
    return sorted(found, key=lambda d: d.name)


def _cash(book: Book, account: AccountRead) -> list[Difference]:
    theirs = account.cash.cash
    return [] if book.cash == theirs else [Difference(Compared.CASH, "", book.cash, theirs)]


_TWICE = "listed twice"
_WORKING = frozenset({BrokerState.WORKING})
# The states the broker may list an order in, by the journal's state of it, where it is not
# working alone. A cancel the broker has not yet taken leaves the order listed working.
_LISTED = {OrderState.CANCEL_SENT: frozenset({BrokerState.WORKING, BrokerState.PENDING_CANCEL})}
_LATE = "late"


def _differing(order: OrderRecord, copy: BrokerOrder) -> tuple[str, ...]:
    intent = order.intent
    pairs = (
        ("instrument", intent.instrument, copy.instrument),
        ("shares", intent.qty, copy.qty),
        ("filled", order.filled, copy.filled),
        ("client order id", intent.client_order_id, copy.client_order_id),
        ("type", intent.type, copy.type),
        ("time in force", intent.time_in_force, copy.time_in_force),
    )
    found = [name for name, one, other in pairs if one != other]
    if copy.state not in _LISTED.get(order.state, _WORKING):
        found.append("state")
    return tuple(found)


def _field(name: str, order: OrderRecord, copy: BrokerOrder) -> str:
    said = {
        "instrument": (order.intent.instrument, _instrument(copy.instrument)),
        "shares": (order.intent.qty, copy.qty),
        "filled": (order.filled, copy.filled),
        "client order id": (order.intent.client_order_id, _client(copy.client_order_id)),
        "type": (order.intent.type, _word(copy.type)),
        "time in force": (order.intent.time_in_force, _word(copy.time_in_force)),
        "state": (order.state, _word(copy.state)),
    }.get(name)
    return "" if said is None else f"({said[0]} in the book and {said[1]} at the broker)"


def _order(name: str, order: OrderRecord) -> str:
    client = order.intent.client_order_id
    if order.broker_order_id is None:
        return client
    return f"{client}, the broker's {broker_id_shown(name)},"


def broker_id_shown(value: object) -> str:
    """A broker's order or fill id as a halt shows it, where it is one the journal takes."""
    if is_broker_id(value):
        return value
    return "whose id the journal refuses"


def _instrument(value: object) -> str:
    if shows_instrument(value):
        return str(value)
    return "an instrument whose name is none"


def _word(value: object) -> str:
    """A field of the broker's copy that is one of the platform's own words, or none."""
    return str(value) if isinstance(value, StrEnum) else "none the platform reads"


def _client(value: str | None) -> str:
    if value is None:
        return "no client order id"
    try:
        read_order_id(value)
    except (Halt, TypeError):
        return "a client order id that is no stamp of the platform's"
    return value
