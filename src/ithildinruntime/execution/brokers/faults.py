"""How the simulated broker fails on purpose: a value its constructor is handed.

No fault holds randomness. `duplicate`, `bad_type` and `bad_qty` change what
enters, and the account's own checks answer. `reject` is the one answer a fault
gives by itself. A fault is read whenever the account handles what it names, so
one that has to hold across two processes is handed to both.

A count is of the calls made on one `SimulatedAccount` in one process, from 1.
A cancel fault with an end, `CancelUntil`, is judged by time instead, so it
holds across a restart and ends with no one deleting it. Shadow reads its
lost cancel confirmations from a run's drill blob, which `read_drill` reads.

`read_move_drill` reads shadow's other drill blob, which plants one move flag
in data's snapshot at one decision, so a drill's two blobs are read in one place.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType

from ithildinruntime.core import Halt, InstrumentId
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
    "MOVE_DRILL_FORMAT",
    "MoveDrill",
    "OrderFault",
    "ReadFault",
    "read_drill",
    "read_move_drill",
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
    """

    orders: Mapping[str, OrderFault | Late | FillPart] = field(default_factory=dict)
    reads: Mapping[tuple[str, int], ReadFault] = field(default_factory=dict)
    events: Mapping[int, AccountEvent] = field(default_factory=dict)
    # Last, so a caller that names the others by place is unchanged.
    cancels: Mapping[str, CancelFault | CancelUntil] = field(default_factory=dict)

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
        for (read, count), fault in self.reads.items():
            _count(count, f"a fault of {read} is at")
            if not isinstance(fault, ReadFault):
                raise ValueError(f"{fault!r} is nothing that happens to a read")
            if read not in READS and not (read in _FAILS_ONLY and fault is ReadFault.FAILS):
                raise ValueError(f"no read {read!r} of the simulated broker can {fault}")
        for count in self.events:
            _count(count, "an account event is at")


# The one format of a drill blob `read_drill` reads.
DRILL_FORMAT = 1
_UTC_SECOND = "%Y-%m-%dT%H:%M:%SZ"
_UTC_MICROSECOND = "%Y-%m-%dT%H:%M:%S.%fZ"


def read_drill(data: bytes) -> Faults:
    """The faults a run's drill blob names, or `ValueError` saying why it names none.

    The blob is a JSON object of two members, `format`, which is 1, and
    `cancels`, which maps one client order id or more, each one the platform
    writes, to an object of two members: `fault`, which is
    `lose_confirmation`, and `until`, a UTC time written with a `Z`, to the
    second, such as `2026-12-04T20:48:00Z`, or with up to six fractional digits
    as the codec writes one. A fault that ends later than the cancel cutoff of its
    order's own session is refused, so no fault outlives the session its order
    was sent in. Every other fault is refused, because the late-cancel drill
    needs no other. Under `lose_request` a lost cancel never lands and nothing
    sends it again, so the order's cancel would stay unsettled into later
    sessions, and under `refuse` the pull's cancels are spent and the order
    stays working under a pulled switch. Nothing else is read, and any other
    member is refused.
    """
    try:
        body = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"it is not JSON: {error}") from None
    except RecursionError:
        raise ValueError("it is not JSON this reader can take, since it nests too deeply") from None
    if not isinstance(body, dict) or set(body) != {"format", "cancels"}:
        raise ValueError('it is not an object of exactly "format" and "cancels"')
    if body["format"] != DRILL_FORMAT or type(body["format"]) is not int:
        raise ValueError(f"its format is {body['format']!r}, not {DRILL_FORMAT}")
    named = body["cancels"]
    if not isinstance(named, dict) or not named:
        raise ValueError('its "cancels" names no order')
    cancels: dict[str, CancelUntil] = {}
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
    return Faults(cancels=cancels)


def _utc_second(value: object, order: str) -> datetime:
    """`value` read as a UTC time written with a `Z`, with up to six fractional digits or none."""
    at = _utc(value)
    if at is None:
        raise ValueError(
            f"the fault of {order} ends at {value!r}, not a UTC time such as 2026-12-04T20:48:00Z"
        )
    return at


def _utc(value: object) -> datetime | None:
    """`value` read as a UTC time written with a `Z`, or `None` where it is not one."""
    if isinstance(value, str):
        for form in (_UTC_SECOND, _UTC_MICROSECOND):
            try:
                return datetime.strptime(value, form).replace(tzinfo=UTC)
            except ValueError:
                continue
    return None


@dataclass(frozen=True)
class MoveDrill:
    """The one move flag a drill plants in shadow's data: at which decision, on what, how far.

    `multiple` stands in for the written spike multiple when the midpoint of
    `instrument`'s quote at `decision_at` is judged, and for nothing else.
    """

    decision_at: datetime
    instrument: InstrumentId
    multiple: Decimal


# The one format of a move drill blob `read_move_drill` reads, which moves apart from the
# faults blob's, so a change to one blob never refuses the other.
MOVE_DRILL_FORMAT = 1
_MOVE_MEMBERS = {"format", "decision_at", "instrument", "multiple"}
# A multiple is digits, with a fraction or none, so a float's rounding never reaches the rule.
_MULTIPLE = re.compile(r"[0-9]+(\.[0-9]+)?")


def read_move_drill(data: bytes, instruments: Collection[str]) -> MoveDrill:
    """The move flag a run's drill blob plants, or `ValueError` saying why it plants none.

    The blob is a JSON object of four members: `format`, which is 1,
    `decision_at`, a UTC time written with a `Z` as `read_drill` takes one,
    `instrument`, one of `instruments`, which are those the run reads, and
    `multiple`, a decimal above 0 written as a string of digits, such as
    `"0.5"`. Nothing else is read, and any other member is refused.
    """
    try:
        body = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"it is not JSON: {error}") from None
    except RecursionError:
        raise ValueError("it is not JSON this reader can take, since it nests too deeply") from None
    if not isinstance(body, dict) or set(body) != _MOVE_MEMBERS:
        raise ValueError(
            'it is not an object of exactly "format", "decision_at", "instrument" and "multiple"'
        )
    if body["format"] != MOVE_DRILL_FORMAT or type(body["format"]) is not int:
        raise ValueError(f"its format is {body['format']!r}, not {MOVE_DRILL_FORMAT}")
    decision_at = _utc(body["decision_at"])
    if decision_at is None:
        raise ValueError(
            f"its decision_at is {body['decision_at']!r}, not a UTC time such as "
            "2026-12-04T20:40:00Z"
        )
    instrument = body["instrument"]
    if not isinstance(instrument, str) or instrument not in instruments:
        read = ", ".join(sorted(instruments))
        raise ValueError(f"its instrument is {instrument!r}, not one the run reads, {read}")
    multiple = body["multiple"]
    if not isinstance(multiple, str) or not _MULTIPLE.fullmatch(multiple):
        raise ValueError(f'its multiple is {multiple!r}, not a string of digits such as "0.5"')
    if Decimal(multiple) <= 0:
        raise ValueError(f"its multiple is {multiple}, not above 0")
    return MoveDrill(decision_at, InstrumentId(instrument), Decimal(multiple))


def _count(value: object, what: str) -> None:
    if type(value) is not int or value < 1:
        raise ValueError(f"{what} {value!r}, not a count from 1")


def _finite(value: object) -> None:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"{value!r} is not a finite decimal")
