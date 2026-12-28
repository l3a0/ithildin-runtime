"""Three online controls on false discoveries, and the level each gives the first tests. Rule 10.

Each takes the batch rate and what happened to the earlier tests, and returns the next level.
The published formulas are these.

- LOND, Javanmard and Montanari, "On Online Control of False Discovery Rate" (2015): the
  sequence's own share of the rate, times one more than the passes so far.
- LORD++, Ramdas, Yang, Wainwright and Jordan, "Online control of the false discovery rate
  with decaying memory" (2017): starting wealth W, spent by the sequence from the first test,
  and more wealth spent by the same sequence from each pass.
- SAFFRON, Ramdas, Zrnic, Wainwright and Jordan, "SAFFRON: an adaptive algorithm for online
  control of the false discovery rate" (2018): the same, where a test whose p-value is at or
  below a threshold λ costs the sequence no step.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from functools import cache

from scipy.integrate import quad
from scipy.special import zeta

THRESHOLD = 0.5

type Shares = Callable[[int], float]


def _slow(j: float) -> float:
    return math.log(max(j, 2)) / (j * math.exp(math.sqrt(math.log(j))))


@cache
def _slow_total(split: int = 100_000) -> float:
    """The sum of `_slow` over every count: the first terms added, the rest by Euler-Maclaurin."""
    # With u = ln j the tail's integral is of u·exp(−√u).
    tail, _ = quad(lambda u: u * math.exp(-math.sqrt(u)), math.log(split), math.inf)
    return math.fsum(_slow(j) for j in range(1, split)) + tail + _slow(split) / 2


def _lond_slow(j: float) -> float:
    return 1 / (j * math.log(max(j, 2)) ** 2)


@cache
def _lond_total(split: int = 100_000) -> float:
    """The sum of `_lond_slow` over every count, worked out as `_slow_total` is."""
    # The tail's integral is of 1/(x·ln²x), which is 1/ln(split).
    terms = math.fsum(_lond_slow(j) for j in range(1, split))
    return terms + 1 / math.log(split) + _lond_slow(split) / 2


def lond_shares(j: int) -> float:
    """The sequence Javanmard and Montanari chose for LOND in 2015, their equation 24.

    It adds up to one. Its first share is about 0.497.
    """
    return _lond_slow(j) / _lond_total()


def lord_shares(j: int) -> float:
    """The sequence Javanmard and Montanari published for LORD in 2018, which LORD++ uses.

    It adds up to one. Its first share is about 0.055.
    """
    return _slow(j) / _slow_total()


def saffron_shares(j: int) -> float:
    """SAFFRON's published sequence, j to the power −1.6, which adds up to one."""
    return j**-1.6 / float(zeta(1.6))


def halves(j: int) -> float:
    """Half the weight on the first test, and half of what is left on each after it."""
    return 0.5**j


def lond(rate: float, shares: Shares, earlier: Sequence[tuple[float, bool]]) -> float:
    return rate * shares(len(earlier) + 1) * (1 + sum(passed for _, passed in earlier))


def lord(rate: float, shares: Shares, earlier: Sequence[tuple[float, bool]]) -> float:
    now, start = len(earlier) + 1, rate / 2
    passes = [n for n, (_, passed) in enumerate(earlier, start=1) if passed]
    level = shares(now) * start
    for k, at in enumerate(passes):
        level += (rate - start if k == 0 else rate) * shares(now - at)
    return level


def saffron(rate: float, shares: Shares, earlier: Sequence[tuple[float, bool]]) -> float:
    now, allowed = len(earlier) + 1, (1 - THRESHOLD) * rate
    start = allowed / 2
    small = [p <= THRESHOLD for p, _ in earlier]
    passes = [n for n, (_, passed) in enumerate(earlier, start=1) if passed]
    level = shares(now - sum(small)) * start
    for k, at in enumerate(passes):
        level += (allowed - start if k == 0 else allowed) * shares(now - at - sum(small[at:]))
    return min(THRESHOLD, level)


CONTROLS = {
    "LOND": (lond, lond_shares),
    "LORD++": (lord, lord_shares),
    "SAFFRON": (saffron, saffron_shares),
}


def rate_for(control: Callable, shares: Shares, level: float) -> float | None:
    """The batch rate that gives the first test this level, or `None` where it is not below 1.

    Each first level is the batch rate times a constant until SAFFRON's threshold bounds it.
    """
    rate = level / control(0.01, shares, ()) * 0.01
    return rate if rate < 1 else None
