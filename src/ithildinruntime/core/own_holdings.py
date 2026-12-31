"""What one strategy holds, what it paid and what of its orders still works, for its own model.

docs/architecture/05-building-blocks.md's `#### A model may read its own strategy's holdings`
says who asks for these and why. `held_legs` is the one place an entry price is worked out from
fills. Execution's recover stage calls it on the journal's fills, a replay runs that stage again,
and a study of such a strategy hands it fills of its own, so all three read one number.

This module is a file of its own because `core/decision_path.py` reads the whole of it for a
strategy that reads its holdings, and none of it for any other.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from fractions import Fraction

from .codec import places
from .exact import exact_total, finite, nearest
from .halt import Halt
from .records import Fill, InstrumentId, Price, Quantity, _Record

__all__ = ["HeldLeg", "Holdings", "HoldingsRead", "WorkingOrder", "held_legs"]


@dataclass(frozen=True)
class HeldLeg(_Record):
    """One instrument a strategy holds.

    - `qty` is the shares held, negative for a short and never zero.
    - `entry_price` is the average price of the shares held, before fees and dividends.
    - `opened_at` is the broker's time of the fill that took the instrument from zero, or
      across it.
    """

    qty: Quantity
    entry_price: Price
    opened_at: datetime


@dataclass(frozen=True)
class WorkingOrder(_Record):
    """An order of the strategy that has not ended. `unfilled_qty` is negative for a sale."""

    instrument: InstrumentId
    unfilled_qty: Quantity


@dataclass(frozen=True)
class Holdings(_Record):
    """One strategy's legs and its working orders. A flat strategy has no leg."""

    strategy: str
    legs: Mapping[InstrumentId, HeldLeg]
    working: tuple[WorkingOrder, ...]


@dataclass(frozen=True)
class HoldingsRead(_Record):
    """What recover stores as `holdings.json`: the holdings of each strategy that reads them."""

    by_strategy: Mapping[str, Holdings]


_PRICE_PLACES = places(HeldLeg, "entry_price")


@dataclass(frozen=True)
class _Open:
    """A leg as its fills leave it, with its average price kept exact."""

    qty: Decimal
    average: Fraction
    opened_at: datetime


def held_legs(fills: Iterable[Fill]) -> dict[InstrumentId, HeldLeg]:
    """The legs `fills` leave, each with its average entry price and its opening time.

    `fills` are one strategy's, from flat, and count in the order given, whatever times they
    carry. A fill that adds moves the average, and one that reduces leaves it. One that
    crosses zero starts again at its own price and time. The average is an exact fraction
    until the end, and is rounded once, half to even, to the places a price declares.
    """
    held: dict[InstrumentId, _Open] = {}
    for fill in fills:
        what = f"the fill {fill.fill_id}"
        qty, price = finite(f"{what}'s shares", fill.qty), finite(f"{what}'s price", fill.price)
        if qty == 0:
            raise Halt(f"{what} is for zero shares, so it opens and closes nothing")
        was = held.pop(fill.instrument, None)
        if was is None:
            held[fill.instrument] = _Open(qty, Fraction(price), fill.at)
            continue
        left = exact_total(f"the position in {fill.instrument}", (was.qty, qty))
        if left == 0:
            continue
        if (left > 0) != (was.qty > 0):
            held[fill.instrument] = _Open(left, Fraction(price), fill.at)
        elif (qty > 0) != (was.qty > 0):
            held[fill.instrument] = _Open(left, was.average, was.opened_at)
        else:
            paid = was.average * Fraction(was.qty) + Fraction(price) * Fraction(qty)
            held[fill.instrument] = _Open(left, paid / Fraction(left), was.opened_at)
    return {
        name: HeldLeg(
            one.qty,
            nearest(f"the entry price of {name}", one.average, _PRICE_PLACES),
            one.opened_at,
        )
        for name, one in held.items()
    }
