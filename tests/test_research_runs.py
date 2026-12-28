"""The runs `research/chan_bollinger` reads, held to the platform's own, for #916.

The research asks the platform's alpha model for each decision and its sizing for each target,
over a snapshot of the closes and with no store. So the tracked settings have to give the
forecasts the alpha stage stored, and `tests/test_replication.py` holds the shares it asks for
to the ones portfolio construction stored.
"""

from __future__ import annotations

import ast
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from statistics import median
from types import SimpleNamespace

import numpy as np
import pytest
from research.chan_bollinger import report, runs
from research.chan_bollinger.runs import FIRST_DECISION, GLD, STEP, STRATEGY, USO, G

from ithildinruntime.core import CostKind, CostSchedule, CostSide, CostTerm, sharpe_ratio
from ithildinruntime.cost import LinearCostModel
from ithildinruntime.data.spikes import below_low, contradictions, largest_multiple
from tests.support.replication import REPLICATION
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
        assert made.z == stored["z_score"], day
        assert made.forecast.basket == forecast.basket, day


def test_each_neighbour_changes_the_settings_it_names() -> None:
    tracked = STRATEGY.sections["alpha"]
    names = ("hedge_sessions", "band_sessions", "entry", "exit")
    assert [tracked[n] for n in names] == [20, 20, 1, 0]
    plain = vars(runs.model(runs.Settings()))
    changed = {
        name: {k: v for k, v in vars(runs.model(settings)).items() if v != plain[k]}
        for name, settings in runs.NEIGHBOURS.items()
    }
    assert changed == {
        "windows of 15 sessions": {"_hedge_sessions": 15, "_band_sessions": 15},
        "windows of 25 sessions": {"_hedge_sessions": 25, "_band_sessions": 25},
        "entry at 0.75": {"_entry": Decimal("0.75")},
        "entry at 1.25": {"_entry": Decimal("1.25")},
        "exit at -0.25": {"_exit": Decimal("-0.25")},
        "exit at 0.25": {"_exit": Decimal("0.25")},
    }


def test_a_halt_after_the_first_decision_is_not_passed_over(closes, monkeypatch) -> None:
    """A session the model refuses is left out only before the settings can first decide."""
    days = list(closes)
    first = [d for d in days if d >= FIRST_DECISION][:3]
    few = {day: closes[day] for day in days if day <= first[-1]}
    whole = runs.model(runs.Settings())

    class Refuses:
        def forecast(self, snapshot):
            if snapshot.bars[GLD]["1d"][-1].session == first[1]:
                raise runs.Halt("a session with no forecast")
            return whole.forecast(snapshot)

    monkeypatch.setattr(runs, "model", lambda settings: Refuses())
    with pytest.raises(ValueError, match=f"halts on {first[1]}"):
        runs.decide(few)


@REPLICATION
def test_the_platforms_checks_flag_no_bar_of_the_window(every_session) -> None:
    """The log says no session was halted or flagged, at the tracked lookback and multiple."""
    data = STRATEGY.sections["data"]
    assert (data["lookback"], data["spike_multiple"]) == (60, 10)
    for leg in (GLD, USO):
        bars = every_session.bars[leg]["1d"]
        assert len(bars) == 1500
        assert largest_multiple(bars, data["lookback"]) < data["spike_multiple"]
        assert not [flag for b in bars for flag in (*contradictions(b), *below_low(b))]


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
        assert abs(shares[GLD] / shares[USO] - made.forecast.basket.legs[GLD]) < Decimal("1e-8")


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
    assert plain.cost.sum() > 0
    assert dear.cost == pytest.approx(5 * plain.cost, abs=1e-6)
    assert dear.before == pytest.approx(plain.before)


def test_the_turning_cost_counts_the_orders_of_three_sessions_by_hand(closes) -> None:
    """Open, resize while held, reverse and close. The resizing is left out."""
    days = [day for day in closes if day >= FIRST_DECISION][:4]
    shares = ((100, 0), (90, 0), (-50, 10), (0, 0))
    asked = {d: {GLD: Decimal(g), USO: Decimal(u)} for d, (g, u) in zip(days, shares, strict=True)}
    # A cent on each dollar traded, and one more on each dollar sold.
    gap = CostTerm(CostKind.GAP, CostSide.BOTH, ZERO, ZERO, Decimal("0.01"), "a test")
    terms = (gap, replace(gap, kind=CostKind.CHARGE, side=CostSide.SELL))
    made = SimpleNamespace(
        closes=closes,
        asked=asked,
        decisions=[
            SimpleNamespace(session=d, unit=u) for d, u in zip(days, (1, 1, -1, 0), strict=True)
        ],
        schedule=CostSchedule({GLD: terms, USO: terms}),
    )
    gold, oil = ([closes[day][leg] for day in days] for leg in (GLD, USO))
    cents = 100 * gold[0] + 2 * 140 * gold[2] + 10 * oil[2] + 50 * gold[3] + 2 * 10 * oil[3]
    assert report.turning_cost(made) == pytest.approx(float(cents / 100))


def test_no_session_late_is_the_run_itself(closes, decisions) -> None:
    asked = runs.targets(closes, decisions)
    days = [day for day in closes if day >= FIRST_DECISION]
    assert runs.late(asked, days, 0) == asked


def test_one_session_late_fills_at_the_next_close(closes, schedule) -> None:
    """Ten shares of GLD asked for on the first decision and none from the second."""
    days = [day for day in closes if day >= FIRST_DECISION]
    asked = {day: {GLD: Decimal(10 if n == 0 else 0), USO: ZERO} for n, day in enumerate(days)}
    late = runs.late(asked, days)
    assert list(late) == days[1:]
    free = runs.dearer(schedule, 0)
    price = [float(closes[day][GLD]) for day in days]
    on_time = runs.trade(closes, asked, free).before
    delayed = runs.trade(closes, late, free).before
    assert on_time[:4] == pytest.approx([0, 10 * (price[1] - price[0]), 0, 0], abs=1e-6)
    assert delayed[:4] == pytest.approx([0, 0, 10 * (price[2] - price[1]), 0], abs=1e-6)


def test_no_timing_holds_the_average_share_of_g(closes, decisions) -> None:
    asked = runs.targets(closes, decisions)
    shares, held = runs.untimed(closes, asked)
    days = list(held)
    assert len(days) == 1461
    for leg in (GLD, USO):
        signed = [asked[day][leg] * closes[day][leg] / G for day in days]
        assert min(signed) < 0 < max(signed)
        assert float(shares[leg]) == pytest.approx(float(sum(signed)) / len(signed))
    for day in (days[0], days[700], days[-1]):
        for leg in (GLD, USO):
            assert float(held[day][leg] * closes[day][leg] / G) == pytest.approx(float(shares[leg]))


def _drop(text: str, day: str) -> str:
    return "".join(line for line in text.splitlines(True) if not line.startswith(day))


@pytest.mark.parametrize(
    ("change", "says"),
    [
        (lambda t: t + "2012-04-10,1,1,1,1,1\n", "2012-04-10 is not in the in-sample window"),
        (lambda t: _drop(t, "2006-04-26"), "2006-04-26 has no close of both legs"),
        (lambda t: t + "2012-04-09,1,1,1,1,1\n", "GLD has two closes on 2012-04-09"),
        (lambda t: _drop(t, "2012-04-09") + "2012-04-09,0,1,1,1,1\n", "GLD closed at 0 on"),
        (lambda t: _drop(t, "2012-04-09") + "2012-04-09,NaN,1,1,1,1\n", "GLD closed at NaN on"),
        (lambda t: t.replace("GLD", "USO"), "of USO, not a date and GLD's close"),
        (lambda t: t.replace("Price,Close", "Price,Open", 1), "not a date and GLD's close"),
    ],
)
def test_a_file_that_is_not_the_windows_closes_is_refused(vintages, tmp_path, change, says) -> None:
    for name in ("gld.csv", "uso.csv"):
        text = (vintages / name).read_text(encoding="utf-8")
        made = change(text) if name == "gld.csv" else text
        (tmp_path / name).write_text(made, encoding="utf-8")
    with pytest.raises(ValueError, match=says):
        runs.read_closes(tmp_path)


def test_a_session_missing_from_both_files_is_refused(vintages, tmp_path) -> None:
    for name in ("gld.csv", "uso.csv"):
        text = (vintages / name).read_text(encoding="utf-8")
        (tmp_path / name).write_text(_drop(text, "2009-06-01"), encoding="utf-8")
    with pytest.raises(ValueError, match="2009-06-01 is a session with no close"):
        runs.read_closes(tmp_path)


def test_a_session_with_no_target_keeps_what_it_held(closes, schedule) -> None:
    days = [day for day in closes if day >= FIRST_DECISION]
    asked = {days[0]: {GLD: Decimal(10), USO: ZERO}}
    made = runs.trade(closes, asked, runs.dearer(schedule, 0))
    price = np.array([float(closes[day][GLD]) for day in days])
    assert made.before == pytest.approx(np.diff(price, prepend=price[0]) * 10, abs=1e-6)


def test_which_runs_read_more_sessions_than_the_platform(closes, decisions) -> None:
    """The log's words: the platform would have halted on 36 decisions of the 25-session run."""
    assert {d.lookback for d in decisions} == {STRATEGY.sections["data"]["lookback"]} == {60}
    longer = {}
    for name, settings in runs.NEIGHBOURS.items():
        longer[name] = sum(d.lookback > 60 for d in runs.decide(closes, settings))
    assert {k: v for k, v in longer.items() if v} == {"windows of 25 sessions": 36}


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
