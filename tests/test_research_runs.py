"""The runs `research/chan_bollinger` reads, held to the platform's own, for #916.

The research works its decisions out from the closes, without a store. So the tracked settings
have to give the forecasts the alpha stage stored and the targets portfolio construction sizes.
"""

from __future__ import annotations

import ast
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from statistics import median

import pytest
from research.chan_bollinger import runs
from research.chan_bollinger.runs import FIRST_DECISION, GLD, STEP, STORED, STRATEGY, USO, G

from ithildinruntime.alpha import BollingerSpread
from ithildinruntime.core import CostSchedule, sharpe_ratio
from ithildinruntime.cost import LinearCostModel
from tests.support.replication import REPLICATION, cut
from tests.test_replication import SHARPE

ZERO = Decimal(0)


@pytest.fixture(scope="module")
def closes(vintages) -> runs.Closes:
    return runs.read_closes(vintages)


@pytest.fixture(scope="module")
def decisions(closes) -> list[runs.Decision]:
    return runs.decide(closes)


@pytest.fixture(scope="module")
def schedule() -> CostSchedule:
    return LinearCostModel(STRATEGY).stated()


@REPLICATION
def test_the_decisions_are_the_ones_the_alpha_stage_stored(decisions, replicated) -> None:
    assert len(decisions) == len(replicated) == 1461
    for made, (day, forecast, signals) in zip(decisions, replicated, strict=True):
        stored = {s.name: s.value for s in signals}
        assert (made.session, made.unit) == (day, forecast.direction)
        assert made.hedge.quantize(STORED) == stored["hedge_ratio"], day
        assert made.z.quantize(STORED) == stored["z_score"], day
        assert forecast.basket.legs == {USO: 1, GLD: -made.hedge.quantize(STORED)}, day


@REPLICATION
@pytest.mark.parametrize("name", list(runs.NEIGHBOURS))
def test_each_neighbours_decisions_are_the_alpha_models(name, closes, every_session) -> None:
    """The platform's own model at the changed settings, on every tenth decision.

    It reads 250 bars rather than the tracked 60, so no window ends before it settles the unit.
    """
    settings = runs.NEIGHBOURS[name]
    changed = {
        "hedge_sessions": settings.hedge,
        "band_sessions": settings.band,
        "entry": settings.entry,
        "exit": settings.exit_at,
    }
    sections = {**STRATEGY.sections, "alpha": {**STRATEGY.sections["alpha"], **changed}}
    model = BollingerSpread(replace(STRATEGY, sections=sections))
    days = {day: n for n, day in enumerate(closes)}
    made = runs.decide(closes, settings)
    assert made
    for decision in made[::10]:
        found = model.forecast(cut(every_session, days[decision.session], 250))
        assert found.forecasts[0].direction == decision.unit, decision.session
        stored = {s.name: s.value for s in found.signals}
        assert decision.z.quantize(STORED) == stored["z_score"], decision.session


@REPLICATION
def test_the_closes_are_the_ones_data_reads(closes, every_session) -> None:
    for leg in (GLD, USO):
        assert [(b.session, b.close) for b in every_session.bars[leg]["1d"]] == [
            (day, prices[leg]) for day, prices in closes.items()
        ]


def test_each_target_is_one_basket_scaled_to_g(closes, decisions) -> None:
    asked = runs.targets(closes, decisions)
    for made in decisions:
        shares = asked[made.session]
        worth = sum(abs(q) * closes[made.session][i] for i, q in shares.items())
        if made.unit == 0:
            assert not any(shares.values())
            continue
        assert abs(worth - G) < STEP * sum(closes[made.session].values())
        assert shares[USO] * made.unit > 0
        assert abs(shares[GLD] / shares[USO] + made.hedge) < Decimal("1e-8")


def test_at_no_cost_the_run_is_the_replication(closes, decisions, schedule) -> None:
    free = runs.trade(closes, runs.targets(closes, decisions), runs.dearer(schedule, 0))
    assert len(free.result.positions) == 77
    before = [ZERO] * 19
    ratio = sharpe_ratio(before + [d.net for d in free.result.days], G).ratio
    assert ratio == pytest.approx(SHARPE, abs=5e-9)


def test_the_arrays_give_the_results_before_cost(closes, decisions, schedule) -> None:
    made = runs.trade(closes, runs.targets(closes, decisions), schedule)
    assert (made.dollars * made.changes).sum(axis=1) == pytest.approx(made.before, abs=1e-6)


def test_a_higher_cost_moves_each_days_cost_by_the_same_factor(closes, decisions, schedule) -> None:
    asked = runs.targets(closes, decisions)
    plain = runs.trade(closes, asked, schedule)
    dear = runs.trade(closes, asked, runs.dearer(schedule))
    assert dear.cost == pytest.approx(5 * plain.cost, abs=1e-6)
    assert dear.before == pytest.approx(plain.before)


def test_no_session_late_is_the_run_itself(closes, decisions) -> None:
    asked = runs.targets(closes, decisions)
    days = [day for day in closes if day >= FIRST_DECISION]
    assert runs.late(asked, days, 0) == asked


def test_one_session_late_by_hand(schedule) -> None:
    """Ten shares of GLD asked for on the first day, and none from the second."""
    days = [date(2012, 4, n) for n in (3, 4, 5, 9)]
    prices = [100, 110, 121, 100]
    asked = {day: {GLD: Decimal(q), USO: ZERO} for day, q in zip(days, (10, 0, 0, 0), strict=True)}
    late = runs.late(asked, days)
    assert late == {day: {GLD: Decimal(q), USO: ZERO} for day, q in zip(days[1:], (10, 0, 0))}  # noqa: B905
    earned = [
        sum(late.get(days[k - 1], {GLD: ZERO})[GLD] * (prices[k] - prices[k - 1]) for _ in (0,))
        for k in range(1, 4)
    ]
    # Bought at 110 and sold at 121, where the run on time buys at 100 and sells at 110.
    assert earned == [0, 110, 0]


def test_no_timing_holds_the_average_share_of_g(closes, decisions) -> None:
    asked = runs.targets(closes, decisions)
    shares, held = runs.untimed(closes, asked)
    days = list(held)
    assert len(days) == 1461
    for day in (days[0], days[700], days[-1]):
        for leg in (GLD, USO):
            assert float(held[day][leg] * closes[day][leg] / G) == pytest.approx(float(shares[leg]))


def test_a_close_past_the_window_is_refused(vintages, tmp_path) -> None:
    for name in ("gld.csv", "uso.csv"):
        text = (vintages / name).read_text(encoding="utf-8")
        (tmp_path / name).write_text(text + "2012-04-10,1,1,1,1,1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="2012-04-10, not the in-sample window"):
        runs.read_closes(tmp_path)


def test_how_long_the_positions_lasted(closes, decisions) -> None:
    """The log's words: 14 sessions at the median, 40 at most, held after 1,146 decisions.

    A position runs from flat to flat, so a reversal stays inside one.
    """
    lengths, unit = [], 0
    for decision in decisions:
        if decision.unit and not unit:
            lengths.append(0)
        if decision.unit:
            lengths[-1] += 1
        unit = decision.unit
    assert (len(lengths), median(lengths), max(lengths), sum(lengths)) == (77, 14, 40, 1146)


def test_nothing_the_platform_runs_imports_the_research() -> None:
    """The research reads the platform and never the other way, so no release needs it."""
    source = Path(__file__).resolve().parents[1] / "src"
    for path in source.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else []
            if isinstance(node, ast.ImportFrom) and not node.level:
                names = [node.module or ""]
            assert not [n for n in names if n.split(".")[0] == "research"], path
