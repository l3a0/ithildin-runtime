"""The simulations of `research/chan_bollinger`, checked where the answer is known, for #916.

Rule 2 of `docs/research-log.md`'s entry 1 wrote the runs, the draws and the band before any
figure of the strategy was computed. Every series here is made up, apart from the strategy's
own positions and changes in the first check.
"""

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

import numpy as np
import pytest
from research.chan_bollinger import luck, sample
from research.chan_bollinger.runs import G, read_closes, trade_all
from scipy.stats import binom

from ithildinruntime.core import sharpe_ratio

TRIES, DRAWS, LEVEL = 1_155, 499, 0.05
BAND = tuple(binom.ppf((0.025, 0.975), TRIES, LEVEL) / TRIES)


@pytest.fixture(scope="module")
def base(vintages):
    return trade_all(read_closes(vintages)).base


def share_found(make, block: int, seed: int, tries: int = TRIES) -> float:
    """How often the test finds an edge at 5 percent over made-up histories."""
    rng = np.random.default_rng(seed)
    found = 0
    for _ in range(tries):
        dollars, changes, cost = make(rng)
        p = luck.p_value(dollars, changes, cost, block=block, draws=DRAWS, rng=rng)
        found += p <= LEVEL
    return found / tries


def test_the_band_is_the_two_sided_95_percent_one() -> None:
    low, high = BAND
    assert (round(low, 4), round(high, 4)) == (0.0381, 0.0632)


def test_the_strategys_own_positions_against_changes_with_no_edge(base) -> None:
    centred = luck.detrended(base.changes)
    n = len(centred)
    free = np.zeros(n)

    def make(rng):
        return base.dollars, centred[luck.blocks(rng, 1, n, n, luck.BLOCK)[0]], free

    assert BAND[0] <= share_found(make, luck.BLOCK, seed=1) <= BAND[1]


def dependent(rng, sessions: int = 750, held: int = 10, carried: float = 0.3):
    """Days correlated `carried` with the day before, under positions held `held` days."""
    fresh = rng.normal(size=sessions)
    changes = np.empty(sessions)
    changes[0] = fresh[0]
    for k in range(1, sessions):
        changes[k] = carried * changes[k - 1] + np.sqrt(1 - carried**2) * fresh[k]
    side = np.repeat(rng.choice((-1.0, 1.0), size=sessions // held), held)
    return side[:, None], changes[:, None], np.zeros(sessions)


def test_blocks_hold_the_level_on_days_that_depend_on_each_other() -> None:
    assert BAND[0] <= share_found(dependent, luck.BLOCK, seed=2) <= BAND[1]


def test_single_days_do_not() -> None:
    assert share_found(dependent, 1, seed=2) > BAND[1]


def test_a_planted_edge_is_found() -> None:
    def planted(rng):
        dollars, changes, cost = dependent(rng)
        return dollars, changes + 0.1 * dollars, cost

    assert share_found(planted, luck.BLOCK, seed=3, tries=200) > 0.5


def test_the_measure_is_the_one_sharpe_function(base) -> None:
    row = base.net
    assert luck.measure(row) == pytest.approx(sharpe_ratio(list(row), G).ratio, rel=1e-12)


# A made-up run of three positions, worked by hand. The first holds 2 sessions and wins 3, the
# second holds 1 and loses 2, and the third is still open. Each opening session costs 1.
DAYS = tuple(date(2020, 1, 1) + timedelta(days=k) for k in range(8))
NET = np.array([-1.0, 3.0, 1.0, 0.0, -1.0, -1.0, -1.0, 5.0])


def made_up():
    def position(opened, closed, net):
        return SimpleNamespace(
            opened=DAYS[opened], closed=None if closed is None else DAYS[closed], net=net
        )

    result = SimpleNamespace(
        positions=(position(0, 2, 3.0), position(4, 5, -2.0), position(6, None, 4.0))
    )
    held = np.array([0, 1, 1, 0, 0, 1, 0, 1.0])
    return SimpleNamespace(
        sessions=DAYS, net=NET, dollars=np.stack([held, -held], axis=1), result=result
    )


def test_the_pieces_are_cut_at_each_opening_and_leave_out_the_last() -> None:
    pieces = luck.cut(made_up())
    assert pieces.starts.tolist() == [0, 4]
    assert pieces.lengths.tolist() == [4, 2]
    assert pieces.closes.tolist() == [2, 1]
    assert pieces.won.tolist() == [3.0, -2.0]
    assert pieces.held_in.tolist() == [2, 1]
    assert pieces.results.tolist() == NET[:6].tolist()


def test_the_pieces_together_have_exactly_the_edge_asked_for() -> None:
    pieces = luck.cut(made_up())
    for edge in (0.0, 0.5, 2.0):
        gained = pieces.results + luck.added(pieces, edge) * pieces.held
        assert luck.measure(gained) == pytest.approx(edge, abs=1e-9)


def test_a_joined_run_is_whole_pieces_end_to_end() -> None:
    pieces = luck.cut(made_up())
    whole = {4: (NET[:4], 2), 2: (NET[4:6], 1)}
    joined = luck.join(pieces, 50, 7, sessions=11)
    for run in range(50):
        at, k = 0, 0
        while at < 11:
            length = 4 if joined.won[run, k] == 3.0 else 2
            results, close = whole[length]
            kept = min(length, 11 - at)
            assert joined.results[run, at : at + kept].tolist() == results[:kept].tolist()
            assert joined.closed[run, k] == at + close
            at, k = at + length, k + 1


def test_a_run_cut_at_a_count_of_positions_is_padded_past_its_last_piece() -> None:
    joined = luck.join(luck.cut(made_up()), 50, 7, trades=3)
    lengths = np.where(joined.won == 3.0, 4, 2).sum(axis=1)
    for run, length in enumerate(lengths):
        assert not joined.results[run, length:].any()
        assert joined.results[run].sum() == joined.won[run].sum()
    assert joined.won.shape == (50, 3)


def test_the_deepest_fall_counts_from_zero_and_from_a_peak() -> None:
    results = np.array([[-2.0, 5.0, -4.0, 1.0, -3.0], [-2.0, 1.0, 1.0, 1.0, 1.0]])
    assert sample.falls(results).tolist() == [[2, 2, 4, 4, 6], [2, 2, 2, 2, 2]]
    assert sample.retired(results, 6.0).tolist() == [True, False]
    assert sample.retired(results, 6.01).tolist() == [False, False]


def test_a_retired_run_never_passes() -> None:
    results = np.array([[-2.0, 9.0, 1.0, 3.0]])
    assert sample.power(results, 0.0, None) == 1.0
    assert sample.power(results, 0.0, 2.0) == 0.0
    assert sample.power(results, 0.0, 2.01) == 1.0


def test_a_streak_counts_losing_positions_that_closed_inside_the_run() -> None:
    joined = luck.Joined(
        results=np.zeros((1, 1)),
        held=np.zeros((1, 1)),
        closed=np.array([[1, 3, 5, 7, 9]]),
        won=np.array([[-1.0, -1.0, 2.0, -1.0, -1.0]]),
        held_in=np.array([[1, 1, 1, 1, 4]]),
    )
    assert sample.streaks(joined, 0.0, 10).tolist() == [2]
    assert sample.streaks(joined, 0.0, 9).tolist() == [2]
    assert sample.streaks(joined, 0.0, 3).tolist() == [1]
    # An edge of 0.3 a session turns the last position, held four, into a win.
    assert sample.streaks(joined, 0.3, 10).tolist() == [2]
    assert sample.streaks(joined, 1.0, 10).tolist() == [0]


def test_power_from_the_simulation_agrees_with_the_normal_formula() -> None:
    """Made-up pieces of independent normal days, where the formula is right."""
    rng = np.random.default_rng(5)
    count = 4_000
    days = rng.normal(size=count)
    ones = np.ones(count)
    each = np.arange(count)
    pieces = luck.Pieces(days, ones, each, ones.astype(int), 0 * each, days, ones)
    joined = luck.join(pieces, sample.RUNS, 6, sessions=504)
    at_least = sample.normal_bar(504, 0.20)
    results = sample.with_edge(joined, luck.added(pieces, 0.96))
    # 0.96 over two years is 1.358 standard errors, against a bar of 0.842.
    assert sample.power(results, at_least, None) == pytest.approx(0.697, abs=0.015)
    found = sample.smallest_effect(pieces, joined, at_least, 1e9, 0.70)
    assert found == pytest.approx(0.966, abs=0.03)
