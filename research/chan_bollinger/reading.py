"""The reading that would show the strategy's idea has stopped working, and its range. Rule 8."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import numpy as np

from research.chan_bollinger.runs import Decision, Run

# Each named by dated market events: the day Chan dates oil's peak to, to the S&P 500's low
# close, and the cut of the United States' credit rating to that autumn's low close.
BREAKS = (
    (date(2008, 7, 14), date(2009, 3, 9)),
    (date(2011, 8, 5), date(2011, 10, 3)),
)
ROUND_TO = 5


def counts(scores: Sequence[Decimal]) -> list[int | None]:
    """How many z-scores in a row share the newest one's sign, `None` before the first change.

    A z-score of exactly zero has no sign, so the count starts again after it.
    """
    made: list[int | None] = []
    changed, running, last = False, 0, 0
    for n, score in enumerate(scores):
        sign = (score > 0) - (score < 0)
        if n and sign != last:
            changed, running = True, 0
        running += 1 if sign else 0
        last = sign
        made.append(running if changed else None)
    return made


@dataclass(frozen=True)
class Range:
    high: int
    built_from: int
    largest: int
    others: int
    outside: int
    episodes: int
    in_breaks: tuple[int, ...]
    after_outside: float | None
    after_inside: float
    days_after_outside: int


def _in(day: date, span: tuple[date, date]) -> bool:
    return span[0] <= day <= span[1]


def read(decisions: Sequence[Decision], run: Run) -> Range:
    """The range from the sessions before the first break, and how later ones sit against it."""
    values = counts([d.z for d in decisions])
    found = [(d.session, v) for d, v in zip(decisions, values, strict=True) if v is not None]
    before = [v for day, v in found if day < BREAKS[0][0]]
    high = -(-max(before) // ROUND_TO) * ROUND_TO
    others = [
        (day, v) for day, v in found if day > BREAKS[0][1] and not any(_in(day, b) for b in BREAKS)
    ]
    past = [v > high for _, v in others]
    net = dict(zip(run.sessions, run.net, strict=True))
    following = [
        (v > high, net[after]) for (_, v), (after, _) in zip(found, found[1:], strict=False)
    ]
    outside = [r for out, r in following if out]
    return Range(
        high=high,
        built_from=len(before),
        largest=max(before),
        others=len(others),
        outside=sum(past),
        episodes=sum(now and not was for was, now in zip([False, *past], past, strict=False)),
        in_breaks=tuple(max(v for day, v in found if _in(day, b)) for b in BREAKS),
        after_outside=float(np.mean(outside)) if outside else None,
        after_inside=float(np.mean([r for out, r in following if not out])),
        days_after_outside=len(outside),
    )
