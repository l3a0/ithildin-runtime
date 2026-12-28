"""The two simulations: a strategy with no edge, and the strategy with an edge supplied.

Rules 2 and 3 of the log's entry 1. Each function takes its seed, so a figure names its own.
A run is one row, and a session is one column.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from research.chan_bollinger.runs import Run

YEAR = 252
BLOCK = 15


def measure(results: np.ndarray) -> np.ndarray:
    """Each row's average over its standard deviation, a year: `sharpe_ratio`, on many rows."""
    return results.mean(axis=-1) / results.std(axis=-1, ddof=1) * np.sqrt(YEAR)


def detrended(changes: np.ndarray) -> np.ndarray:
    """Each leg's changes less their own average."""
    return changes - changes.mean(axis=0)


def blocks(rng: np.random.Generator, runs: int, sessions: int, pool: int, block: int) -> np.ndarray:
    """Which of `pool` sessions each session of each run draws, in blocks that wrap."""
    count = -(-sessions // block)
    starts = rng.integers(pool, size=(runs, count))
    drawn = (starts[:, :, None] + np.arange(block)) % pool
    return drawn.reshape(runs, count * block)[:, :sessions]


def openings(run: Run) -> np.ndarray:
    """The row on which each position opened."""
    row = {day: n for n, day in enumerate(run.sessions)}
    return np.array([row[p.opened] for p in run.result.positions])


def no_edge(
    run: Run, sessions: int, runs: int, seed: int, block: int = BLOCK, drift: float = 0
) -> np.ndarray:
    """Results of the strategy's own positions and costs under changes that owe them nothing.

    `drift` puts back so many times each leg's average change, and 0 leaves it out.
    """
    rng = np.random.default_rng(seed)
    pool = len(run.sessions)
    changes = detrended(run.changes) + drift * run.changes.mean(axis=0)
    first = rng.choice(openings(run), size=runs)
    held = (first[:, None] + np.arange(sessions)) % pool
    drawn = blocks(rng, runs, sessions, pool, block)
    made = -run.cost[held]
    for leg in range(changes.shape[1]):
        made += run.dollars[held, leg] * changes[drawn, leg]
    return made


def p_value(
    dollars: np.ndarray,
    changes: np.ndarray,
    cost: np.ndarray,
    *,
    block: int,
    draws: int,
    rng: np.random.Generator,
) -> float:
    """How often scrambled changes score at or above the drift-adjusted result, itself counted."""
    centred = detrended(changes)
    score = measure((dollars * centred).sum(axis=1) - cost)
    drawn = blocks(rng, draws, len(changes), len(changes), block)
    fake = -np.broadcast_to(cost, drawn.shape).copy()
    for leg in range(changes.shape[1]):
        fake += dollars[:, leg] * centred[drawn, leg]
    return (1 + np.count_nonzero(measure(fake) >= score)) / (1 + draws)


@dataclass(frozen=True)
class Pieces:
    """The run cut at each opening, with a position still open as the window ends left out.

    `starts` and `lengths` place each piece in `results`. `closes` counts the sessions from a
    piece's opening to its position's close, `held` marks each session a position was held
    into, and `won` is each position's own result with `held_in` its count of such sessions.
    """

    results: np.ndarray
    held: np.ndarray
    starts: np.ndarray
    lengths: np.ndarray
    closes: np.ndarray
    won: np.ndarray
    held_in: np.ndarray


def cut(run: Run) -> Pieces:
    row = {day: n for n, day in enumerate(run.sessions)}
    edges = openings(run)
    closed = [p for p in run.result.positions if p.closed is not None]
    if len(closed) == len(edges):
        # The last position closed, so its piece runs to the window's end, as each other one
        # runs to the next opening.
        edges = np.append(edges, len(run.sessions))
    starts, lengths = edges[:-1], np.diff(edges)
    held = (run.dollars != 0).any(axis=1)
    return Pieces(
        results=run.net[: edges[-1]],
        held=held[: edges[-1]].astype(float),
        starts=starts,
        lengths=lengths,
        closes=np.array([row[p.closed] for p in closed]) - starts,
        won=np.array([float(p.net) for p in closed]),
        held_in=np.array([held[s : s + n].sum() for s, n in zip(starts, lengths, strict=True)]),
    )


def added(pieces: Pieces, edge: float) -> float:
    """What each held session gains so that the pieces together have exactly this measure."""
    used = slice(pieces.starts[0], None)
    x, h = pieces.results[used], pieces.held[used]

    def at(gain: float) -> float:
        return float(measure(x + gain * h))

    low, high = -10 * x.std(), 10 * x.std()
    for _ in range(200):
        middle = (low + high) / 2
        low, high = (middle, high) if at(middle) < edge else (low, middle)
    return (low + high) / 2


@dataclass(frozen=True)
class Joined:
    """Runs of pieces joined end to end, before any edge is added.

    `closed` holds the session on which each run's k-th position closes. A run's results with
    an edge are `results + gain * held`, and its positions' `won + gain * held_in`.
    """

    results: np.ndarray
    held: np.ndarray
    closed: np.ndarray
    won: np.ndarray
    held_in: np.ndarray


def join(
    pieces: Pieces, runs: int, seed: int, *, sessions: int | None = None, trades: int | None = None
) -> Joined:
    """Draw pieces with replacement until each run has so many sessions, or so many positions.

    A run cut at a count of positions is padded with zeros past its last piece.
    """
    rng = np.random.default_rng(seed)
    if trades is None:
        assert sessions is not None
        # The fewest pieces that must reach the length, drawn with room to spare.
        count = int(np.ceil(1.6 * sessions / pieces.lengths.mean())) + 20
    else:
        count = trades
    drawn = rng.integers(len(pieces.starts), size=(runs, count))
    ends = pieces.lengths[drawn].cumsum(axis=1)
    if trades is not None:
        sessions = int(ends[:, -1].max())
    elif ends[:, -1].min() < sessions:
        raise ValueError("a run drew too few pieces to fill its sessions")
    begins = ends - pieces.lengths[drawn]
    # Each session's piece is the count of pieces that ended before it.
    wide = sessions + 1
    places = np.arange(runs)[:, None] * wide + np.minimum(ends, sessions)
    turns = np.bincount(places.ravel(), minlength=runs * wide).reshape(runs, wide)
    which = turns[:, :-1].cumsum(axis=1)
    past = which >= count
    which = np.minimum(which, count - 1)
    line = np.arange(runs)[:, None]
    source = pieces.starts[drawn[line, which]] + np.arange(sessions) - begins[line, which]
    source = np.where(past, pieces.starts[0], source)
    return Joined(
        results=np.where(past, 0.0, pieces.results[source]),
        held=np.where(past, 0.0, pieces.held[source]),
        closed=begins + pieces.closes[drawn],
        won=pieces.won[drawn],
        held_in=pieces.held_in[drawn],
    )
