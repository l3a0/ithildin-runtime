"""The simulations of `research/chan_bollinger`, checked where the answer is known, for #916.

Rule 2 of `docs/research-log.md`'s entry 1 wrote the runs, the draws and the band before any
figure of the strategy was computed. Every series here is made up, apart from the strategy's
own positions and changes in the first check.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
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


def test_opposite_dollars_in_twin_legs_earn_only_their_cost() -> None:
    """One draw serves both legs, so every scrambled day nets to zero and leaves the cost.

    The cost here is paid to the holder, so a day that did not net to zero would score lower.
    The real days net to the same, so every scrambled run ties with them and the p-value is 1.
    Eighths over 64 days keep every sum exact, so a tie is one.
    """
    rng = np.random.default_rng(12)
    each = rng.integers(-8, 9, size=64) / 8
    changes, dollars = np.stack([each, each], axis=1), np.tile([64.0, -64.0], (64, 1))
    cost = -np.arange(64.0) - 1
    assert luck.p_value(dollars, changes, cost, block=7, draws=50, rng=rng) == 1.0


@pytest.mark.parametrize("side", [100.0, -100.0])
def test_a_constant_holding_scores_zero_before_cost(side) -> None:
    changes = np.random.default_rng(13).normal(0.5, 1, size=(500, 1))
    held = np.full((500, 1), side)
    assert luck.measure((held * luck.detrended(changes)).sum(axis=1)) == pytest.approx(0, abs=1e-9)


def test_a_cost_counts_against_the_scrambled_runs_as_against_the_real_one() -> None:
    """With no change at all in the market, what is left is the cost, on both sides."""
    changes, held = np.zeros((40, 1)), np.ones((40, 1))
    cost = np.r_[np.zeros(39), 1.0]
    rng = np.random.default_rng(14)
    assert luck.p_value(held, changes, cost, block=5, draws=20, rng=rng) == 1.0


def test_the_bar_is_the_value_so_many_runs_reach_rounded_up(monkeypatch) -> None:
    """A hundred runs whose measures are 0.005, 0.015 and on to 0.995."""
    monkeypatch.setattr(sample, "no_edge", lambda *_: None)
    monkeypatch.setattr(sample, "measure", lambda _: (np.arange(100) + 0.5) / 100)
    # 20 of them are at or above 0.805, and 0.81 is the first two-decimal bar at most 20 reach.
    assert sample.bar(None, 504, 0.20, 1) == 0.81
    assert sample.bar(None, 504, 0.05, 1) == 0.96


def test_no_edge_by_hand() -> None:
    """Two positions of four sessions each, with each result traced back to the day it drew.

    The second leg moves twice as far as the first and the other way, on the same day. So a
    result matches a day only where one draw served both legs, in blocks, from an opening.
    """
    n = 8
    up = np.array([0.01, 0.03, 0.05, 0.07, 0.11, 0.13, 0.17, 0.19])
    changes = np.stack([up, -2 * up], axis=1)
    dollars = np.stack([np.arange(1.0, 9) * 100, np.arange(1.0, 9) * 10], axis=1)
    cost = np.arange(8.0) / 1000
    run = SimpleNamespace(
        sessions=DAYS,
        dollars=dollars,
        changes=changes,
        net=(dollars * changes).sum(axis=1) - cost,
        cost=cost,
        result=SimpleNamespace(
            positions=[SimpleNamespace(opened=DAYS[k], closed=None, net=0.0) for k in (0, 4)]
        ),
    )
    for drift in (0, 1, -1):
        level = up - up.mean() + drift * up.mean()
        # Each session of a run holds what the position held, against one drawn session's changes.
        possible = {
            first: np.array(
                [
                    (dollars[(first + t) % n, 0] - 2 * dollars[(first + t) % n, 1]) * level
                    - cost[(first + t) % n]
                    for t in range(12)
                ]
            )
            for first in (0, 4)
        }
        made = luck.no_edge(run, 12, 200, 11, block=3, drift=drift)
        starts = set()
        for row in made:
            found = [
                (first, [int(np.argmin(abs(possible[first][t] - row[t]))) for t in range(12)])
                for first in (0, 4)
                if (abs(possible[first] - row[:, None]).min(axis=1) < 1e-12).all()
            ]
            assert len(found) == 1
            first, drawn = found[0]
            starts.add(first)
            # Within a block each session follows the one before it, wrapping at the end.
            assert all((drawn[t] + 1) % n == drawn[t + 1] for t in range(11) if t % 3 != 2)
        assert starts == {0, 4}


def test_the_falls_are_the_platforms_own(base) -> None:
    assert sample.falls(base.net[None, :])[0] == pytest.approx(
        np.maximum.accumulate([float(d.fall) for d in base.result.days]), abs=1e-6
    )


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


def test_the_edge_counts_only_from_the_first_opening() -> None:
    pieces = luck.cut(made_up())
    later = replace(
        pieces,
        results=np.r_[0.0, pieces.results],
        held=np.r_[0.0, pieces.held],
        starts=pieces.starts + 1,
    )
    assert luck.added(later, 0.5) == pytest.approx(luck.added(pieces, 0.5))


def test_a_last_position_that_is_closed_is_a_piece_with_the_flat_sessions_after_it() -> None:
    run = made_up()
    run.result.positions[-1].closed = DAYS[6]
    pieces = luck.cut(run)
    assert (pieces.starts.tolist(), pieces.lengths.tolist()) == ([0, 4, 6], [4, 2, 2])
    assert (pieces.closes.tolist(), pieces.won.tolist()) == ([2, 1, 0], [3.0, -2.0, 4.0])
    assert pieces.results.tolist() == NET.tolist()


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


def test_the_least_trades_are_the_average_count_rounded_down() -> None:
    # Two pieces over 6 sessions, so 11 sessions hold 3.67 positions on average.
    assert sample.least_trades(luck.cut(made_up()), 11) == 3


def test_the_limit_widens_by_what_the_twenty_minutes_can_add() -> None:
    """Each run falls 150 once at a close, and what an earlier mark adds comes on top of that.

    One session in ten is held, and only those can be marked early. The same draws are made
    here without the code under test, from another seed.
    """
    runs_made, sessions = 4_000, 100
    held = np.tile(np.r_[1.0, np.zeros(9)], (runs_made, sessions // 10))
    results = np.tile(np.r_[200.0, np.zeros(19)], (runs_made, sessions // 20))
    results[:, 5] = -150.0
    # Half the held sessions gain 200 and half gain nothing, a spread of 100.
    sd = 100 * np.sqrt(40 / 390)
    rng = np.random.default_rng(15)
    totals = results.cumsum(axis=1) - rng.normal(0, sd, results.shape) * held
    peak = np.maximum(np.maximum.accumulate(totals, axis=1), 0)
    wanted = np.quantile((peak - totals).max(axis=1) - 150, 0.95)
    found = sample.widening(SimpleNamespace(results=results, held=held), 0.0, 16, 1_000.0)
    assert found == pytest.approx(wanted / 1_000, abs=0.012)
    assert found == round(found, 2)


def test_the_smallest_effect_counts_the_runs_the_limit_retires() -> None:
    pieces = luck.cut(made_up())
    joined = luck.join(pieces, 2_000, 9, sessions=60)
    free = sample.smallest_effect(pieces, joined, 0.5, 1e9, 0.5)
    limited = sample.smallest_effect(pieces, joined, 0.5, 10.0, 0.5)
    gain = luck.added(pieces, limited)
    assert limited > free
    assert sample.power(sample.with_edge(joined, gain), 0.5, 10.0) >= 0.5
    less = luck.added(pieces, limited - 0.01)
    assert sample.power(sample.with_edge(joined, less), 0.5, 10.0) < 0.5
    # At a limit of 4 nearly every run is retired, whatever the edge.
    assert sample.smallest_effect(pieces, joined, 0.5, 4.0, 0.5) is None


def test_a_run_counts_only_the_positions_closed_inside_it() -> None:
    joined = SimpleNamespace(closed=np.array([[1, 3, 5], [1, 2, 9]]))
    assert sample.reaches(joined, 6, 3).tolist() == [True, False]
    assert sample.reaches(joined, 5, 3).tolist() == [False, False]
    assert sample.reaches(joined, 5, 2).tolist() == [True, True]


def test_power_at_the_bound_measures_each_run_to_its_last_close() -> None:
    """Each run's measure is the one Sharpe function's over the sessions up to that close."""
    pieces = luck.cut(made_up())
    joined = luck.join(pieces, 50, 7, trades=3)
    gain, ratios, worst = 0.4, [], []
    for run in range(50):
        end = joined.closed[run, -1] + 1
        kept = joined.results[run, :end] + gain * joined.held[run, :end]
        ratios.append(sharpe_ratio([Decimal(str(v)) for v in kept], G).ratio)
        worst.append(sample.falls(kept[None, :])[0, -1])
    ratios, worst = np.array(ratios), np.array(worst)
    for at_least in (np.quantile(ratios, 0.3) - 1e-6, np.quantile(ratios, 0.7) + 1e-6):
        for limit in (2.0, 3.5, 1e9):
            wanted = ((ratios >= at_least) & (worst < limit)).mean()
            assert sample.at_the_bound(joined, gain, at_least, limit) == pytest.approx(wanted)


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
