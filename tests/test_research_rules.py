"""The link test, the break reading, the gaps and the controls, each on a hand case, for #916."""

from __future__ import annotations

import math
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import numpy as np
import pytest
from research.chan_bollinger import discovery, gaps, link, reading
from research.chan_bollinger.runs import Decision


def test_the_half_life_by_hand() -> None:
    # Each day keeps half of the day before, so each change is −0.5 times the level.
    level = np.array([8.0, 4.0, 2.0, 1.0, 0.5])
    assert link.half_life(level) == pytest.approx(math.log(2) / 0.5)
    assert link.half_life(np.array([1.0, 2.0, 4.0, 8.0])) is None


def test_the_half_life_of_series_made_with_one() -> None:
    """The pass mark the log wrote first: within 10 percent of 6.93 sessions."""
    rng = np.random.default_rng(916)
    found = []
    for _ in range(200):
        fresh = rng.normal(size=1_500)
        level = np.zeros(1_500)
        for k in range(1, 1_500):
            level[k] = 0.9 * level[k - 1] + fresh[k]
        found.append(link.half_life(level))
    assert np.median(found) == pytest.approx(6.93, rel=0.10)


def test_the_gap_is_what_one_regression_leaves() -> None:
    x = np.array([1.0, 2.0, 3.0, 4.0])
    assert link.gap(3 * x + 1, x) == pytest.approx([0, 0, 0, 0], abs=1e-12)


def test_the_link_test_tells_a_link_from_none() -> None:
    rng = np.random.default_rng(3)
    walk = rng.normal(size=1_500).cumsum()
    assert link.engle_granger(2 * walk + rng.normal(size=1_500), walk).shown
    assert not link.engle_granger(rng.normal(size=1_500).cumsum(), walk).shown


def test_the_link_test_reads_the_five_percent_value() -> None:
    """MacKinnon's 2010 surface for two series and a constant, worked out at 1,500 days."""
    walk = np.random.default_rng(6).normal(size=(2, 1_500)).cumsum(axis=1)
    n = 1_499
    wanted = -3.33613 - 6.1101 / n - 6.823 / n**2
    assert link.engle_granger(*walk).critical == pytest.approx(wanted, abs=1e-3)


def test_the_twenty_minutes_spread_by_hand() -> None:
    changes = np.array([[0.01, 0.02], [-0.01, -0.02], [0.01, 0.02], [-0.01, -0.02]])
    # Four days one or two percent from zero, whose sample deviation is √(4/3) as much.
    day = math.sqrt(4 / 3) * math.sqrt(40 / 390)
    assert gaps.spread(changes) == pytest.approx([0.01 * day, 0.02 * day])


def test_the_count_starts_at_the_first_change_of_sign_and_again_at_each() -> None:
    scores = [Decimal(s) for s in ("1", "2", "-1", "-3", "0", "-1", "-1", "2")]
    assert reading.counts(scores) == [None, None, 1, 2, 0, 1, 2, 1]


def test_the_range_reads_only_sessions_before_the_first_break() -> None:
    """Runs of 3 and 4 before the break, 9 inside it, then 4, 7 and 2 after it."""
    first = reading.BREAKS[0][0]
    after = reading.BREAKS[0][1]
    days, scores = [], []

    def add(start: date, runs: list[int], sign: int) -> int:
        day = start
        for n in runs:
            sign = -sign
            for _ in range(n):
                days.append(day)
                scores.append(Decimal(sign))
                day += timedelta(days=1)
        return sign

    sign = add(first - timedelta(days=9), [2, 3, 4], 1)
    sign = add(first, [9], sign)
    add(after + timedelta(days=1), [4, 7, 2], sign)
    days += [reading.BREAKS[1][0]]
    scores += [scores[-1]]
    decisions = [Decision(d, None, z) for d, z in zip(days, scores, strict=True)]
    net = np.arange(len(days), dtype=float)
    found = reading.read(decisions, SimpleNamespace(sessions=tuple(days), net=net))
    assert (found.high, found.largest, found.built_from) == (5, 4, 7)
    assert (found.others, found.outside, found.episodes) == (13, 2, 1)
    assert found.in_breaks == (9, 3)
    # The counts past 5 are the last four of the nine and the last two of the seven.
    outside = [k + 1 for k in (14, 15, 16, 17, 27, 28)]
    assert found.days_after_outside == 6
    assert found.after_outside == pytest.approx(np.mean(outside))
    # The first two sessions carry no count, so the first result that follows one is on day 3.
    inside = [k for k in range(3, len(days)) if k not in outside]
    assert found.after_inside == pytest.approx(np.mean(inside))


def test_the_smallest_gap_is_found_as_often_as_wanted() -> None:
    rng = np.random.default_rng(4)
    count, shift = 26, gaps.smallest(26)
    made = rng.normal(shift, 1, size=(20_000, count))
    score = made.mean(axis=1) / made.std(axis=1, ddof=1) * np.sqrt(count)
    assert (np.abs(score) >= 2.0595).mean() == pytest.approx(0.80, abs=0.01)
    assert gaps.power(0.0, count) == pytest.approx(0.05)


def test_each_published_sequence_adds_up_to_one() -> None:
    # 0.07908197 and 0.43749017 are the constants the onlineFDR package ships.
    assert 0.1 * discovery.lond_shares(1) == pytest.approx(0.0496615, abs=5e-8)
    assert sum(discovery.lond_shares(j) for j in range(1, 200_000)) == pytest.approx(
        1 - 1 / (math.log(200_000) * discovery._lond_total()), abs=1e-6
    )
    assert 1 / discovery._slow_total() == pytest.approx(0.07908197, abs=5e-9)
    assert discovery.lord_shares(1) == pytest.approx(0.07908197 * math.log(2), abs=5e-9)
    assert discovery.saffron_shares(1) == pytest.approx(0.43749017, abs=5e-9)


def test_each_control_starts_from_its_own_published_sequence() -> None:
    first = {k: control(0.1, shares, ()) for k, (control, shares) in discovery.CONTROLS.items()}
    # A tenth of LOND's first share, half that of LORD's, and a quarter that of SAFFRON's.
    assert first == {
        "LOND": pytest.approx(0.0496615, abs=5e-7),
        "LORD++": pytest.approx(0.0027407, abs=5e-7),
        "SAFFRON": pytest.approx(0.0109373, abs=5e-7),
    }


PASS, FAIL = (0.0, True), (1.0, False)


def test_each_controls_levels_by_hand() -> None:
    """At a rate of 0.4 with shares of a half, a quarter and an eighth."""
    half = discovery.halves
    assert discovery.lond(0.4, half, ()) == pytest.approx(0.2)
    assert discovery.lond(0.4, half, [PASS]) == pytest.approx(0.1 * 2)
    assert discovery.lond(0.4, half, [FAIL, PASS]) == pytest.approx(0.05 * 2)
    # LORD++ starts with 0.2, and the first pass adds the 0.2 it held back.
    assert discovery.lord(0.4, half, ()) == pytest.approx(0.1)
    assert discovery.lord(0.4, half, [FAIL]) == pytest.approx(0.05)
    assert discovery.lord(0.4, half, [PASS]) == pytest.approx(0.05 + 0.1)
    assert discovery.lord(0.4, half, [PASS, PASS]) == pytest.approx(0.025 + 0.05 + 0.2)
    # SAFFRON is allowed 0.2, starts with 0.1, and a p-value under 0.5 costs no step.
    assert discovery.saffron(0.4, half, ()) == pytest.approx(0.05)
    assert discovery.saffron(0.4, half, [FAIL]) == pytest.approx(0.025)
    assert discovery.saffron(0.4, half, [(0.3, False)]) == pytest.approx(0.05)
    assert discovery.saffron(0.4, half, [PASS]) == pytest.approx(0.05 + 0.05)
    assert discovery.saffron(0.4, half, [PASS, PASS]) == pytest.approx(0.05 + 0.05 + 0.1)
    # A p-value of exactly 0.5 counts as small, and a failure after a pass costs that pass a step.
    assert discovery.saffron(0.4, half, [(0.5, False)]) == pytest.approx(0.05)
    assert discovery.saffron(0.4, half, [PASS, FAIL]) == pytest.approx(0.025 + 0.025)
    # Three passes at a rate of 1 would give 0.125 + 0.125 + 0.25 + 0.25, past the threshold.
    assert discovery.saffron(1.0, half, [PASS, PASS, PASS]) == 0.5


def test_the_rate_a_first_level_needs() -> None:
    assert discovery.rate_for(discovery.lond, discovery.halves, 0.2) == pytest.approx(0.4)
    assert discovery.rate_for(discovery.lord, discovery.halves, 0.2) == pytest.approx(0.8)
    assert discovery.rate_for(discovery.saffron, discovery.halves, 0.2) is None
