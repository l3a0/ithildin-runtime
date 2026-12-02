"""The alert on a cut target: a limit made a strategy's target smaller than what it holds.

Portfolio construction sizes each strategy's target as if the account held
nothing else, and its `sizing.json` names each limit that alone made the target
smaller, in `cut`. A cap, a V read low or a stress move can so shrink a target
below the position the strategy holds, and the decision then asks to sell part
of a position its forecast still holds. Nothing halts on that, because the gate
decides each order, and it can let one leg out and refuse the other. So
monitoring pages it, whether the gate lets the orders out or not.

A leg is cut below what is held when three things hold.

1. The strategy's `cut` names a limit. A target shrunk by a price alone, such
   as one 100 times high, names none, and data's move flag reports that price.
2. The strategy holds the leg, and its forecast wants it held on the same side.
   A leg the forecast wants on the other side, or not at all, is sold by the
   forecast, and no limit made that sale.
3. The target is smaller than both what is held and what the forecast wanted.
   The shares between the two smaller ones and the target are the ones the
   limit alone sells. A target the limit cut to no less than what is held sells
   nothing, and a leg of zero with nothing held sells nothing either.

What is held is the book's position, its open orders left out, because an open
order may yet not fill.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from ithildinruntime.core import Book, Halt, InstrumentId, Limit, Sizing, TargetPortfolio

__all__ = ["CutLeg", "CutTarget", "cut_targets"]


@dataclass(frozen=True)
class CutLeg:
    """One leg a limit cut below what is held, in shares, each signed as the book signs it."""

    instrument: InstrumentId
    held: Decimal
    wanted: Decimal
    targeted: Decimal


@dataclass(frozen=True)
class CutTarget:
    """One strategy whose limits cut its target below what it holds, with each such leg."""

    strategy: str
    limits: tuple[Limit, ...]
    legs: tuple[CutLeg, ...]


def cut_targets(
    targets: Sequence[TargetPortfolio], sizings: Sequence[Sizing], book: Book
) -> list[CutTarget]:
    """Each strategy whose target a limit cut below what it holds, in the order of its name.

    Portfolio stores one target and one sizing for each strategy it sizes, and a
    pair of files that disagree on which halts, so no strategy goes unread.
    """
    by_target = _once("target", [t.strategy for t in targets])
    by_sizing = _once("sizing", [s.strategy for s in sizings])
    if by_target != by_sizing:
        raise Halt(
            f"portfolio's targets are of {', '.join(by_target)} and its sizings of "
            f"{', '.join(by_sizing)}, so monitoring cannot tell which target a limit cut"
        )
    shares = {t.strategy: t.shares for t in targets}
    found = []
    for sizing in sorted(sizings, key=lambda s: s.strategy):
        if not sizing.cut:
            continue
        held = book.positions_by_strategy.get(sizing.strategy, {})
        targeted = shares[sizing.strategy]
        legs = []
        for instrument in sorted(held):
            had = held[instrument]
            wanted = sizing.wanted.get(instrument, Decimal(0))
            target = targeted.get(instrument, Decimal(0))
            if had * wanted > 0 and abs(target) < min(abs(had), abs(wanted)):
                legs.append(CutLeg(instrument, had, wanted, target))
        if legs:
            found.append(CutTarget(sizing.strategy, tuple(sizing.cut), tuple(legs)))
    return found


def _once(what: str, names: list[str]) -> list[str]:
    if len(set(names)) != len(names):
        raise Halt(f"portfolio's {what} file names a strategy more than once")
    return sorted(names)
