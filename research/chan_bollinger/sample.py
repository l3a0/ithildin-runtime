"""What a sample of a given length shows: its bar, its power, its falls and its streaks.

Rules 1, 3, 5 and 6 of the log's entry 1.
"""

from __future__ import annotations

import math

import numpy as np
from scipy.stats import norm

from research.chan_bollinger.luck import YEAR, Joined, Pieces, Run, added, measure, no_edge

RUNS = 10_000
LEVELS = (0.05, 0.10, 0.20)
YEARS = (1, 2, 3, 5)
# The four choices #41 lists: a level, a power and the years the normal approximation gives them.
CHOICES = ((0.05, 0.80, 6.7), (0.10, 0.80, 4.9), (0.10, 0.70, 3.5), (0.20, 0.70, 2.0))
CANDIDATES = tuple(n / 100 for n in range(10, 101, 5))
MOST_RETIRED = 0.05
# #922's one test: the calendar's sessions from 2012-07-03 to 2026-09-03, and its level.
ONCE = (3_563, 0.05)
# The share of a held day's variance the last 20 of 390 minutes are assumed to hold.
LAST_MINUTES = 40 / 390


def sessions_of(years: float) -> int:
    return round(years * YEAR)


def bar(run: Run, sessions: int, level: float, seed: int) -> float:
    """The measure no edge reaches in a share `level` of runs, rounded up to two decimals."""
    reached = measure(no_edge(run, sessions, RUNS, seed))
    return math.ceil(float(np.quantile(reached, 1 - level, method="higher")) * 100) / 100


def normal_bar(sessions: int, level: float) -> float:
    return float(norm.isf(level) * np.sqrt(YEAR / sessions))


def falls(results: np.ndarray, noise: np.ndarray | None = None) -> np.ndarray:
    """Each run's deepest fall from its peak so far, starting from zero, at every session."""
    total = results.cumsum(axis=1)
    if noise is not None:
        total = total - noise
    peak = np.maximum(np.maximum.accumulate(total, axis=1), 0)
    return np.maximum.accumulate(peak - total, axis=1)


def retired(results: np.ndarray, limit: float) -> np.ndarray:
    """Which runs reach the limit at some session."""
    return falls(results)[:, -1] >= limit


def passes(results: np.ndarray, at_least: float, limit: float | None) -> np.ndarray:
    """Which runs reach the bar, and were not retired on the way."""
    passed = measure(results) >= at_least
    if limit is not None:
        passed[passed] = ~retired(results[passed], limit)
    return passed


def power(results: np.ndarray, at_least: float, limit: float | None) -> float:
    return float(passes(results, at_least, limit).mean())


def with_edge(joined: Joined, gain: float) -> np.ndarray:
    return joined.results + gain * joined.held


def least_trades(pieces: Pieces, sessions: int) -> int:
    """The positions the backtest opened per session, times the sample's, rounded down."""
    return int(len(pieces.starts) / pieces.lengths.sum() * sessions)


def reaches(joined: Joined, sessions: int, trades: int) -> np.ndarray:
    """Which runs close at least so many positions inside the sample."""
    return (joined.closed < sessions).sum(axis=1) >= trades


def at_the_bound(joined: Joined, gain: float, at_least: float, limit: float) -> float:
    """Power for runs that each end as their last counted position closes."""
    lengths = joined.closed[:, -1] + 1
    within = np.arange(joined.results.shape[1]) < lengths[:, None]
    results = with_edge(joined, gain) * within
    mean = results.sum(axis=1) / lengths
    squares = ((results - mean[:, None]) ** 2 * within).sum(axis=1)
    reached = mean / np.sqrt(squares / (lengths - 1)) * np.sqrt(YEAR)
    passed = np.flatnonzero(reached >= at_least)
    # Past its end a run's total stands still, so its deepest fall does too.
    return float((~retired(results[passed], limit)).sum() / len(results))


def smallest_effect(
    pieces: Pieces, joined: Joined, at_least: float, limit: float, wanted: float
) -> float | None:
    """The smallest edge to two decimals whose power reaches `wanted`, or `None` past 3.

    The limit only takes passes away, so the search without it, which is quicker, ends at or
    below the answer. The rest is a walk up from there.
    """
    low, high = 0, 300
    while high - low > 1:
        middle = (low + high) // 2
        found = power(with_edge(joined, added(pieces, middle / 100)), at_least, None)
        low, high = (low, middle) if found >= wanted else (middle, high)
    for edge in range(high, 300):
        if power(with_edge(joined, added(pieces, edge / 100)), at_least, limit) >= wanted:
            return edge / 100
    return None


def streaks(joined: Joined, gain: float, sessions: int) -> np.ndarray:
    """Each run's longest run of losing positions among those that close inside it."""
    lost = joined.won + gain * joined.held_in < 0
    inside = joined.closed < sessions
    now = np.zeros(len(lost), dtype=int)
    longest = now.copy()
    for k in range(lost.shape[1]):
        now = np.where(lost[:, k] & inside[:, k], now + 1, 0)
        longest = np.maximum(longest, now)
    return longest


def widening(joined: Joined, gain: float, seed: int, gross: float) -> float:
    """How far a fall marked 20 minutes early can pass one marked at the close, a share of G."""
    results = with_edge(joined, gain)
    spread = results[joined.held > 0].std() * math.sqrt(LAST_MINUTES)
    noise = np.random.default_rng(seed).normal(0.0, spread, results.shape) * joined.held
    apart = falls(results, noise)[:, -1] - falls(results)[:, -1]
    return math.ceil(float(np.quantile(apart, 0.95)) / gross * 100) / 100
