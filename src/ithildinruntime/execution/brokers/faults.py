"""How the simulated broker fails on purpose: a value its constructor is handed.

No fault holds randomness. `duplicate`, `bad_type` and `bad_qty` change what
enters, and the account's own checks answer. `reject` is the one answer a fault
gives by itself. A fault is read whenever the account handles what it names, so
one that has to hold across two processes is handed to both.

A count is of the calls made on one `SimulatedAccount` in one process, from 1.
A cancel fault with an end, `CancelUntil`, is judged by time instead, so it
holds across a restart and ends with no one deleting it. Shadow reads its
lost cancel confirmations, its orders that rest unfilled, a failure of its
fills read until a time, and one order whose request is lost, from a run's
faults blob, which `read_drill` reads.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType

from ithildinruntime.core import Halt, InstrumentId, utc_z_time
from ithildinruntime.core.keys import read_order_id
from ithildinruntime.core.runs import cancel_cutoff

__all__ = [
    "READS",
    "AccountEvent",
    "DRILL_FORMAT",
    "CancelFault",
    "CancelUntil",
    "EditCash",
    "EditOrder",
    "EditPosition",
    "Faults",
    "FillPart",
    "ForeignOrder",
    "Late",
    "OrderFault",
    "ReadFault",
    "read_drill",
]

# The reads a fault can name. A search for an order reads `orders`, so it counts as one.
READS = frozenset({"positions", "open_orders", "account", "fills", "orders", "activities"})
# A lookup answers one order and no list, so it can fail and cannot stop early.
_FAILS_ONLY = frozenset({"lookup"})


class OrderFault(StrEnum):
    """What happens to one order."""

    REJECT = "reject"
    LOSE_REQUEST = "lose_request"
    LOSE_ANSWER = "lose_answer"
    FILL_NONE = "fill_none"
    REJECT_LATER = "reject_later"
    DUPLICATE = "duplicate"
    BAD_TYPE = "bad_type"
    BAD_QTY = "bad_qty"


class CancelFault(StrEnum):
    """What happens to a cancel of one order, which a cancel's own answer meets.

    - `lose_answer`: the cancel lands, and its answer is lost.
    - `lose_request`: the cancel never lands, and its answer is lost.
    - `refuse`: the broker refuses the cancel and leaves the order working.
    - `lose_confirmation`: the cancel lands, and its answer and every lookup of
      the order are lost, so nothing confirms the cancel while the fault acts.
      A lookup made before any cancel is lost too, such as recover's or send's
      of a resting order, for as long as the fault acts.
    """

    LOSE_ANSWER = "lose_answer"
    LOSE_REQUEST = "lose_request"
    REFUSE = "refuse"
    LOSE_CONFIRMATION = "lose_confirmation"


@dataclass(frozen=True)
class CancelUntil:
    """A cancel fault that acts on every cancel of its order before `until`, a UTC time.

    From `until` on, a cancel takes the ordinary path. The simulated broker
    judges it by the time it stamps the cancel with, the later of its clock
    and its log's newest call.
    """

    fault: CancelFault
    until: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.fault, CancelFault):
            raise ValueError(f"{self.fault!r} is nothing that happens to a cancel")
        if not isinstance(self.until, datetime) or self.until.utcoffset() != timedelta(0):
            raise ValueError(f"a cancel fault ends at {self.until!r}, not a UTC time")

    def acting(self, at: datetime) -> CancelFault | None:
        """The fault while `at` is before its end, and `None` from then on."""
        return self.fault if at < self.until else None


@dataclass(frozen=True)
class Late:
    """The order has no answer and arrives at the `calls`th call after its own."""

    calls: int

    def __post_init__(self) -> None:
        _count(self.calls, "an order arrives late by")


@dataclass(frozen=True)
class FillPart:
    """The order fills `qty` shares, a size, and the rest expires.

    A market-on-close order fills them at its close, and a market order as it is taken.
    """

    qty: Decimal

    def __post_init__(self) -> None:
        if not self.qty.is_finite() or self.qty <= 0:
            raise ValueError(f"a part of {self.qty} shares is not above zero")


class ReadFault(StrEnum):
    """What happens to one read. A short one leaves out its last row and is not whole."""

    FAILS = "read_fails"
    SHORT = "read_short"


@dataclass(frozen=True)
class EditCash:
    """Someone moves the account's cash by hand."""

    by: Decimal

    def __post_init__(self) -> None:
        _finite(self.by)


@dataclass(frozen=True)
class EditPosition:
    """Someone moves a position by hand."""

    instrument: InstrumentId
    by: Decimal

    def __post_init__(self) -> None:
        _finite(self.by)


@dataclass(frozen=True)
class EditOrder:
    """Someone changes an open order's shares by hand, and never to none."""

    broker_order_id: str
    qty: Decimal

    def __post_init__(self) -> None:
        _finite(self.qty)
        if self.qty == 0:
            raise ValueError("an open order is for some shares")


@dataclass(frozen=True)
class ForeignOrder:
    """Someone places a market-on-close order the platform did not send.

    `client_order_id` is the client order id it carries, `None` for none, or a
    stamp of the platform's no decision of this account planned.
    """

    instrument: InstrumentId
    qty: Decimal
    client_order_id: str | None = None

    def __post_init__(self) -> None:
        _finite(self.qty)


AccountEvent = EditCash | EditPosition | EditOrder | ForeignOrder


@dataclass(frozen=True)
class Faults:
    """Every failure one simulated broker is to make, and none by default.

    - `orders` maps a client order id to what happens to that order.
    - `reads` maps a read's name and its count among that read's calls to its failure.
    - `events` maps a count of every call to what someone does to the account just before it.
    - `cancels` maps a client order id to what happens to a cancel of it, apart
      from `orders`, so an order can both strand and lose its cancel's answer.
      A `CancelUntil` ends the fault at a time.
    - `reads_until` maps a read's name to a UTC time before which every call
      of that read fails, judged by the broker's clock, so it holds across a
      restart and ends with no one deleting it, as a `CancelUntil` does.
    """

    orders: Mapping[str, OrderFault | Late | FillPart] = field(default_factory=dict)
    reads: Mapping[tuple[str, int], ReadFault] = field(default_factory=dict)
    events: Mapping[int, AccountEvent] = field(default_factory=dict)
    # Last, so a caller that names the others by place is unchanged.
    cancels: Mapping[str, CancelFault | CancelUntil] = field(default_factory=dict)
    reads_until: Mapping[str, datetime] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name, order in self.orders.items():
            if not isinstance(order, OrderFault | Late | FillPart):
                raise ValueError(f"{order!r} is nothing that happens to the order {name}")
        for what in self.events.values():
            if not isinstance(what, EditCash | EditPosition | EditOrder | ForeignOrder):
                raise ValueError(f"{what!r} is nothing anyone does to an account")
        for name, cancel in self.cancels.items():
            if not isinstance(cancel, CancelFault | CancelUntil):
                raise ValueError(f"{cancel!r} is nothing that happens to a cancel of {name}")
        object.__setattr__(self, "orders", MappingProxyType(dict(self.orders)))
        object.__setattr__(self, "cancels", MappingProxyType(dict(self.cancels)))
        object.__setattr__(self, "reads", MappingProxyType(dict(self.reads)))
        object.__setattr__(self, "events", MappingProxyType(dict(self.events)))
        object.__setattr__(self, "reads_until", MappingProxyType(dict(self.reads_until)))
        for read, until in self.reads_until.items():
            if read not in READS:
                raise ValueError(f"no read {read!r} of the simulated broker can fail until a time")
            if not isinstance(until, datetime) or until.utcoffset() != timedelta(0):
                raise ValueError(f"a fault of {read} ends at {until!r}, not a UTC time")
        for (read, count), fault in self.reads.items():
            _count(count, f"a fault of {read} is at")
            if not isinstance(fault, ReadFault):
                raise ValueError(f"{fault!r} is nothing that happens to a read")
            if read not in READS and not (read in _FAILS_ONLY and fault is ReadFault.FAILS):
                raise ValueError(f"no read {read!r} of the simulated broker can {fault}")
        for count in self.events:
            _count(count, "an account event is at")


# The newest format of a faults blob, which `read_drill` reads with every format before it.
DRILL_FORMAT = 4
# The one read a faults blob may fail, and the one way it fails.
_DRILLED_READ = "fills"
_READ_FAILS = "read_fails"
# The members a faults blob may hold beside its format, by format, in the order its refusal
# names them.
_DRILL_MEMBERS = {
    1: ("cancels",),
    2: ("cancels", "orders"),
    3: ("cancels", "orders", _DRILLED_READ),
    4: ("orders",),
}
_UTC_SECOND = "%Y-%m-%dT%H:%M:%SZ"


def read_drill(data: bytes) -> Faults:
    """The faults a run's faults blob names, or `ValueError` saying why it names none.

    The blob is a JSON object whose `format` is 1, 2, 3 or 4. A blob of format 1
    holds `cancels` alone, one of format 2 holds `cancels`, `orders` or both,
    one of format 3 holds one or more of `cancels`, `orders` and `fills`, and
    one of format 4 holds `orders` alone. Each of `cancels` and `orders` names
    at least one order, by a client order id the platform writes. Nothing else
    is read, and any other member is refused.

    - `cancels` maps each order to an object of two members: `fault`, which is
      `lose_confirmation`, and `until`, a UTC time written with a `Z`, to the
      second, such as `2026-12-04T20:48:00Z`, or with up to six fractional
      digits as the codec writes one. A fault that ends later than the cancel
      cutoff of its order's own session is refused, so no fault of a cancel
      outlives the session its order was sent in. Every other fault is refused,
      because the late-cancel drill needs no other. Under `lose_request` a lost
      cancel never lands and nothing sends it again, so the order's cancel would
      stay unsettled into later sessions, and under `refuse` the pull's cancels
      are spent and the order stays working under a pulled switch.
    - `orders`, in formats 2 and 3, maps each order to `fill_none`, so the
      simulated broker takes it and rests it unfilled, and a market order
      expires at its close. Every order it names is of one decision, because the
      window's drill holds one decision's request past its window and no more.
      Every other fault is refused, since that drill needs no other.
    - `orders`, in format 4, maps one order to `lose_request`, so its request
      never reaches the simulated broker and gets no answer, and the order
      stays in doubt past the session it was sent in. That is on purpose, since
      the drill is of what ends it: the next trading session's start gives the
      order up as `Lost`, as #211 built, on the broker's whole order list, which
      never shows it. The fault acts on the send alone, and the next run reads a
      blob of its own, so that start's lookup meets no fault. It names one order
      and stands with no other fault, so one lost request is all the run holds.
      The id names a decision and no order type, so this reader cannot tell a
      market order from any other. The drill's steps name a decision that sends
      a market order for the day, and a closing-auction order named instead is
      given up at the same start.
    - `fills` is an object of two members: `fault`, which is `read_fails`, and
      `until`, a UTC time written as `cancels` writes one. Every read of the
      broker's fills fails before it, whoever reads, so the sync thread's
      passes halt and its alarm pages. A fault on any other read is refused,
      because the kill switch's pass reads the open orders and looks orders up,
      and a drill never stops a cancel. The blob names no decision, so this
      reader cannot bound `until`. The sync drill's steps set it inside one gap
      between two decisions, because recover's and the send stage's reads of
      the fills fail too while it acts.
    """
    try:
        body = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"it is not JSON: {error}") from None
    except RecursionError:
        raise ValueError("it is not JSON this reader can take, since it nests too deeply") from None
    if not isinstance(body, dict) or "format" not in body:
        raise ValueError('it is not an object with a "format"')
    form = body["format"]
    formats = tuple(_DRILL_MEMBERS)
    if type(form) is not int or form not in _DRILL_MEMBERS:
        told = ", ".join(str(each) for each in formats[:-1])
        raise ValueError(f"its format is {form!r}, not {told} or {formats[-1]}")
    members = set(body) - {"format"}
    allowed = _DRILL_MEMBERS[form]
    if len(allowed) == 1 and members != set(allowed):
        raise ValueError(f'it is not an object of exactly "format" and "{allowed[0]}"')
    if not members or not members <= set(allowed):
        quoted = [f'"{name}"' for name in allowed]
        some = (
            f"one or both of {quoted[0]} and {quoted[1]}"
            if len(quoted) == 2
            else f"one or more of {', '.join(quoted[:-1])} and {quoted[-1]}"
        )
        raise ValueError(
            f'a blob of format {form} holds "format" and {some}, '
            f"not {', '.join(sorted(members)) or 'nothing else'}"
        )
    if form == 4:
        return Faults(orders=_lost_request(body["orders"]))
    cancels = _cancels(body["cancels"]) if "cancels" in body else {}
    orders = _orders(body["orders"]) if "orders" in body else {}
    reads = {_DRILLED_READ: _fills(body[_DRILLED_READ])} if _DRILLED_READ in body else {}
    return Faults(orders=orders, cancels=cancels, reads_until=reads)


def _cancels(named: object) -> dict[str, CancelFault | CancelUntil]:
    """The lost cancel confirmations a blob's `cancels` names, each with its end."""
    if not isinstance(named, dict) or not named:
        raise ValueError('its "cancels" names no order')
    cancels: dict[str, CancelFault | CancelUntil] = {}
    for order, what in named.items():
        try:
            _, decision_at, _ = read_order_id(order)
        except Halt as halt:
            raise ValueError(halt.reason) from None
        if not isinstance(what, dict) or set(what) != {"fault", "until"}:
            raise ValueError(
                f'the fault of {order} is not an object of exactly "fault" and "until"'
            )
        try:
            fault = CancelFault(what["fault"])
        except ValueError:
            raise ValueError(
                f"the fault of {order} is {what['fault']!r}, "
                "and a drill takes lose_confirmation alone"
            ) from None
        if fault is not CancelFault.LOSE_CONFIRMATION:
            raise ValueError(
                f"the fault of {order} is {fault.value}, and a drill takes lose_confirmation alone"
            )
        until = _utc_second(what["until"], order)
        try:
            cutoff = cancel_cutoff(decision_at)
        except Halt as halt:
            raise ValueError(
                f"the session of {order} has no cancel cutoff: {halt.reason}"
            ) from None
        if until > cutoff:
            raise ValueError(
                f"the fault of {order} ends at {what['until']}, after its session's cancel cutoff "
                f"at {cutoff.strftime(_UTC_SECOND)}"
            )
        cancels[order] = CancelUntil(fault, until)
    return cancels


def _fills(what: object) -> datetime:
    """The end of the failure a blob's `fills` names."""
    if not isinstance(what, dict) or set(what) != {"fault", "until"}:
        raise ValueError('its "fills" is not an object of exactly "fault" and "until"')
    if what["fault"] != _READ_FAILS:
        raise ValueError(
            f"the fault of the fills is {what['fault']!r}, and a drill takes read_fails alone"
        )
    return _utc_second(what["until"], "the fills")


def _orders(named: object) -> dict[str, OrderFault | Late | FillPart]:
    """The orders a blob's `orders` rests unfilled, every one of them of one decision."""
    if not isinstance(named, dict) or not named:
        raise ValueError('its "orders" names no order')
    orders: dict[str, OrderFault | Late | FillPart] = {}
    decisions: set[datetime] = set()
    for order, what in named.items():
        try:
            _, decision_at, _ = read_order_id(order)
        except Halt as halt:
            raise ValueError(halt.reason) from None
        if what != OrderFault.FILL_NONE.value:
            raise ValueError(
                f"the fault of {order} is {what!r}, and a drill of an order takes fill_none alone"
            )
        decisions.add(decision_at)
        orders[order] = OrderFault.FILL_NONE
    if len(decisions) > 1:
        raise ValueError(
            f'its "orders" names orders of {len(decisions)} decisions, and a drill rests one '
            "decision's orders"
        )
    return orders


def _lost_request(named: object) -> dict[str, OrderFault | Late | FillPart]:
    """The one order whose request a blob of format 4 loses."""
    if not isinstance(named, dict) or len(named) != 1:
        raise ValueError('its "orders" is not an object that names exactly one order')
    ((order, what),) = named.items()
    try:
        read_order_id(order)
    except Halt as halt:
        raise ValueError(halt.reason) from None
    if what != OrderFault.LOSE_REQUEST.value:
        raise ValueError(
            f"the fault of {order} is {what!r}, and a blob of format 4 takes lose_request alone"
        )
    return {order: OrderFault.LOSE_REQUEST}


def _utc_second(value: object, order: str) -> datetime:
    """`value` read as a UTC time written with a `Z`, with up to six fractional digits or none."""
    at = utc_z_time(value)
    if at is None:
        raise ValueError(
            f"the fault of {order} ends at {value!r}, not a UTC time such as 2026-12-04T20:48:00Z"
        )
    return at


def _count(value: object, what: str) -> None:
    if type(value) is not int or value < 1:
        raise ValueError(f"{what} {value!r}, not a count from 1")


def _finite(value: object) -> None:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"{value!r} is not a finite decimal")
