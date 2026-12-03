"""The alert on a cut target: a limit made a strategy's target smaller than what it holds.

Portfolio construction sizes each strategy's target as if the account held
nothing else. A cap, a V read low or a stress move can shrink that target below
the position the strategy holds, and the decision then asks to trade away part
of a position its forecast still holds. Nothing halts on that, because the gate
decides each order, and it can let one leg out and refuse the other. So
monitoring pages it, whether the gate lets the orders out or not.

What the target would be with no limit is `sizing.json`'s `wanted`, each leg
before any limit, rounded to the nearest step of the account's share step with
half a step going toward zero, as portfolio rounds a target no limit touched.
With no limit, portfolio's target is exactly that count. So a target smaller
than it was made smaller by a limit: one `cut` names, which bound before
rounding, or one that refused the rounded target and sent every leg toward zero,
which `cut` cannot name. A price, even one 100 times high, shrinks `wanted`
itself, so it moves both alike and pages nothing, and data's move flag reports
that price.

A leg pages when three things hold.

1. The strategy holds the leg on the side its forecast wants. A leg the
   forecast wants on the other side, or not at all, is sold by the forecast.
2. The target is smaller than what is held, so the decision trades part of it.
3. The target is smaller than the count with no limit, so a limit did the
   cutting. The shares between the smaller of these two and the target are the
   ones a limit made the decision trade.

`wanted` is itself rounded to nine places, so the count with no limit can come
out one step smaller than portfolio's own where the exact figure sits less than
a billionth of a share past half a step. Such a leg pages nothing.

What is held is the book's position, its open orders left out, because an open
order may yet not fill.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_DOWN, Decimal

from ithildinruntime.core import Book, Halt, InstrumentId, Limit, Sizing, TargetPortfolio

__all__ = ["CutLeg", "CutTarget", "cut_targets", "uncut"]


@dataclass(frozen=True)
class CutLeg:
    """One leg a limit cut below what is held, in shares, each signed as the book signs it.

    `uncut` is what the target would be with no limit.
    """

    instrument: InstrumentId
    held: Decimal
    uncut: Decimal
    targeted: Decimal


@dataclass(frozen=True)
class CutTarget:
    """One strategy a limit cut below what it holds, the limits `cut` names, and each leg.

    `limits` is empty where only a limit that refused the rounded target cut it.
    """

    strategy: str
    limits: tuple[Limit, ...]
    legs: tuple[CutLeg, ...]


def uncut(wanted: Decimal, share_step: Decimal) -> Decimal:
    """A leg's count with no limit: `wanted` to the nearest step, half a step toward zero."""
    return wanted.quantize(share_step, rounding=ROUND_HALF_DOWN)


def cut_targets(
    targets: Sequence[TargetPortfolio], sizings: Sequence[Sizing], book: Book, share_step: Decimal
) -> list[CutTarget]:
    """Each strategy a limit cut below what it holds, in the order of its name.

    Portfolio stores one target and one sizing for each strategy it sizes, with
    the same legs in each. A pair of files that disagree on either halts, so no
    strategy or leg goes unread.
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
        targeted = shares[sizing.strategy]
        if set(targeted) != set(sizing.wanted):
            raise Halt(
                f"portfolio's target and sizing of {sizing.strategy} name other legs, so "
                "monitoring cannot tell which leg a limit cut"
            )
        held = book.positions_by_strategy.get(sizing.strategy, {})
        legs = []
        for instrument in sorted(held):
            had = held[instrument]
            if not had:
                continue
            if instrument not in targeted:
                # Portfolio halts on a held leg its forecast does not name, so this is a bad file.
                raise Halt(
                    f"{sizing.strategy} holds {instrument}, and portfolio's target names no "
                    "such leg"
                )
            wanted, target = sizing.wanted[instrument], targeted[instrument]
            plain = uncut(wanted, share_step)
            if had * wanted > 0 and abs(target) < min(abs(had), abs(plain)):
                legs.append(CutLeg(instrument, had, plain, target))
        if legs:
            found.append(CutTarget(sizing.strategy, tuple(sizing.cut), tuple(legs)))
    return found


def _once(what: str, names: list[str]) -> list[str]:
    if len(set(names)) != len(names):
        raise Halt(f"portfolio's {what} file names a strategy more than once")
    return sorted(names)
