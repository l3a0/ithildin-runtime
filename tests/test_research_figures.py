"""Every figure of `docs/research-log.md`'s entry 1, for #916.

`figures.json` holds the figures as they were computed. One test works them out again from the
closes, and the rest hold the log's tables and sentences to that file. Every figure is
exploratory.
"""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

import pytest
from research.chan_bollinger import discovery, report, runs, sample
from research.chan_bollinger.tables import load, pct, ratio, signed, tables

from ithildinruntime.core import load_sessions
from tests.support.lake import VINTAGES

LOG = Path(__file__).resolve().parents[1] / "docs" / "research-log.md"
G = float(runs.G)
# A rate counts whole runs out of 10,000, and another machine's last digit can move a few of
# them across a bar. A smallest edge can move by the one step it was searched to.
RATE, STEP = 0.002, 0.0101


def differences(made: object, kept: object, at: str = "") -> list[str]:
    if isinstance(kept, dict):
        assert isinstance(made, dict) and made.keys() == kept.keys(), at
        return [d for k in kept for d in differences(made[k], kept[k], f"{at}/{k}")]
    if isinstance(kept, list):
        assert isinstance(made, list) and len(made) == len(kept), at
        return [
            d
            for k, (a, b) in enumerate(zip(made, kept, strict=True))
            for d in differences(a, b, f"{at}/{k}")
        ]
    if not isinstance(kept, float) or not isinstance(made, float):
        return [] if made == kept else [f"{at}: {made} is not {kept}"]
    simulated = re.search(r"/(power|worse|no_edge|retiring|once)/", at)
    close = STEP if at.endswith("/smallest") else RATE if simulated else 1e-6
    return [] if made == pytest.approx(kept, abs=close) else [f"{at}: {made} is not {kept}"]


def test_the_closes_give_every_figure_again(vintages) -> None:
    made = json.loads(json.dumps(report.work_out(runs.read_closes(vintages))))
    assert differences(made, load()) == []


@pytest.mark.parametrize("name", list(tables(load())))
def test_the_log_holds_each_table_as_the_figures_print_it(name) -> None:
    assert tables(load())[name] in LOG.read_text(encoding="utf-8")


def sentences() -> list[str]:
    f = load()
    b, link, seen, gap = f["backtest"], f["link"], f["reading"], f["gaps"]["spread"]
    limits, untimed = f["retiring"], f["no_timing"]
    dear = f["worse"]["costs times five"]
    (at_limit,) = [r for r in limits["rates"] if r["limit"] == limits["limit"]]
    row = {(r["years"], r["level"]): r for r in f["power"]["sizes"]}
    wide = limits["limit"] + limits["widening"]
    bars = {(r["years"], r["level"]): r["passes"] for r in f["no_edge"]}
    once, lond = f["once"], f["discovery"]["LOND, published"]
    enough = [r["enough trades"] for r in (*f["power"]["sizes"], *f["power"]["choices"])]
    count = b["positions"] - 1
    per_session = f["power"]["positions_a_month"] / 21
    dear_two = {(r["years"], r["level"]): r["full"] for r in dear["rows"]}

    def said(share: float, places: int = 0) -> str:
        return pct(share, places).replace("%", " percent")

    return [
        f"Sharpe ratio is {ratio(b['edge'])} over {b['sessions']:,} sessions",
        f"a standard error of {ratio(b['standard_error'])}",
        f"runs from {ratio(b['interval'][0])} to {ratio(b['interval'][1])}",
        f"earned {said(b['a_year'], 1)} of G a year",
        f"a yearly spread of {said(b['spread_a_year'], 1)}",
        f"costs came to {said(b['cost_a_year'], 2)} of G a year",
        f"about {said(b['cost_a_position'], 3)} of G for each of the {b['positions']} positions",
        f"or {said(b['cost_a_position_turning'], 3)} counting only",
        f"on {b['same_side']} of the 1,146 decisions",
        f"accounts for about {b['cost_a_year'] / b['spread_a_year']:.2f} of the difference",
        f"deepest fall was {said(b['deepest_fall'])} of G",
        f"{b['won']} of {b['positions']} made money",
        f"average win was {said(b['average_win'], 1)} of G",
        f"average loss {said(-b['average_loss'], 1)}.",
        f"it once spent {b['longest_below_a_high']} sessions below an earlier high",
        f"five best positions made {said(b['best_five'])} of the whole result",
        f"At 15 sessions the Sharpe ratio is {ratio(f['neighbours']['windows of 15 sessions'])}",
        f"at 25 it is {ratio(f['neighbours']['windows of 25 sessions'])}.",
        f"{signed(untimed['exposure']['GLD'], 0)[:-1]} percent of G in GLD",
        f"{signed(untimed['exposure']['USO'], 0)[:-1]} percent in USO",
        f"GLD rose {said(b['drift_a_year']['GLD'])} a year",
        f"USO fell {said(-b['drift_a_year']['USO'])}.",
        f"loses {said(-untimed['a_year'], 1)} of G a year",
        f"take {said(dear['cost_a_year'], 2)} of G a year",
        f"leave a ratio of {ratio(dear['edge'])}.",
        f"passes {said(bars[2, 0.2]['drift kept'])} of the time if the drift",
        f"comes back, and {said(bars[2, 0.2]['drift reversed'])} if it reverses.",
        f"which is {count} whole positions over {count / per_session:,.0f} sessions",
        f"Only {100 * min(enough):.0f} to {said(max(enough))} of samples",
        f"passes with enough trades {said(row[2, 0.2]['full and enough trades'])} of the time, "
        f"against {said(row[2, 0.2]['full'])} if",
        f"bound of {row[2, 0.2]['trades']} positions takes {row[2, 0.2]['months'][0]:.0f} to "
        f"{row[2, 0.2]['months'][2]:.0f} months",
        f"finds the run's own edge {said(dear_two[2, 0.2])} of the time",
        f"about {once['sessions'] / 252:.1f} years, at a level of {said(once['level'])}. "
        f"Its bar is a Sharpe ratio of {ratio(once['bar'])}.",
        f"With the backtest's edge**, it passes {said(once['full'])} of the time",
        f"With half of it**, it passes {said(once['half'])} of the time",
        f"With no edge**, it passes {said(once['passes']['blocks of 15'])} of the time",
        f"comes back that is {said(once['passes']['drift kept'])}, and "
        f"{said(once['passes']['drift reversed'])} if it reverses",
        f"asks for a batch rate of {said(lond['needs']['0.2'])}, which",
        f"over the {once['sessions']:,} sessions from 2012-07-03 to 2026-09-03",
        f"{said(dear['cost_a_year'] - b['cost_a_year'], 2)} more than the tracked ones",
        f"Half is a Sharpe ratio of {ratio(b['edge'] / 2)}",
        f"finds that often is {ratio(row[5, 0.2]['smallest'])}, at a level of 20 percent",
        f"two years at 20 percent finds it {said(row[2, 0.2]['full'])} of the time",
        f"passes the same sample {said(row[2, 0.2]['half'])} of the time",
        f"opens {f['power']['positions_a_month']:.2f} positions a month",
        f"picks {said(limits['limit'])} of G, which is ${limits['limit'] * G:,.0f}",
        f"backtest's edge in {said(at_limit['full 5'], 1)} of runs",
        f"half the edge in {said(at_limit['half 5'], 1)}",
        f"no edge in {said(at_limit['none 5'], 1)}.",
        f"widens by {said(limits['widening'])} of G, to {said(wide)}, or ${wide * G:,.0f}",
        f"no edge in {said(at_limit['none 1'], 1)} of runs",
        f"statistic is {ratio(link['statistic'])} against a critical value of "
        f"{ratio(link['critical'])}",
        f"p-value of {ratio(link['p_value'])}",
        f"takes {link['half_life']:.0f} sessions",
        f"The range is 1 to {seen['high']} decisions",
        f"{seen['built_from']} sessions before 2008-07-14, whose largest count was "
        f"{seen['largest']}",
        f"None in the {seen['others']} sessions",
        f"largest count was {seen['in_breaks'][0]} in the first and {seen['in_breaks'][1]}",
        f"{said(gap['GLD'], 2)} for GLD and {said(gap['USO'], 2)} for USO",
    ]


@pytest.mark.parametrize("sentence", sentences())
def test_the_log_quotes_the_figure(sentence) -> None:
    assert sentence in LOG.read_text(encoding="utf-8")


def test_what_the_log_says_in_words_holds() -> None:
    """The claims that quote no figure of their own."""
    f = load()
    half = f["backtest"]["edge"] / 2
    assert all(r["smallest"] > half and r["half"] < 0.80 for r in f["power"]["sizes"])
    assert not f["link"]["shown"]
    assert f["reading"]["outside"] == f["reading"]["days_after_outside"] == 0
    assert f["reading"]["after_outside"] is None
    assert max(f["reading"]["in_breaks"]) <= f["reading"]["high"]
    assert f["worse"]["one session late"]["edge"] > f["backtest"]["edge"]
    for r in f["no_edge"]:
        assert r["bar"] < r["normal"]
        near = {k: v for k, v in r["passes"].items() if not k.startswith("drift")}
        assert max(abs(v - r["passes"]["blocks of 15"]) for v in near.values()) < 0.015
    near = {k: v for k, v in f["neighbours"].items() if not k.startswith("windows")}
    assert len(near) == 4
    assert all(abs(v - f["backtest"]["edge"]) < 0.2 for v in near.values())
    for r in (*f["power"]["sizes"], *f["power"]["choices"]):
        assert abs(r["full at the bound"] - r["full"]) < 0.02
        assert abs(r["half at the bound"] - r["half"]) < 0.02
    for r in f["power"]["choices"]:
        assert abs(r["full"] - r["wanted"]) < 0.03
    # Rule 5's own words: the smallest candidate at or under 5 percent over five years.
    kept = [r["limit"] for r in f["retiring"]["rates"] if r["full 5"] <= 0.05]
    assert f["retiring"]["limit"] == min(kept)
    gaps = f["gaps"]["sizes"][-1]
    assert gaps["GLD"] > 10 * 0.000026 and gaps["USO"] > 10 * 0.00014
    first = {k: v["first"]["0.3"] for k, v in f["discovery"].items()}
    assert max(first.values()) < 0.3
    assert f["discovery"]["LORD++, published"]["needs"]["0.05"] is None
    # From three years on, the high end of the fall is past the widened limit.
    wide = f["retiring"]["limit"] + f["retiring"]["widening"]
    assert all((r["fall"][1] > wide) == (r["years"] >= 3) for r in f["expected"])
    needs = {k: v["needs"]["0.2"] for k, v in f["discovery"].items()}
    assert needs == {
        "LOND, published": pytest.approx(0.403, abs=5e-4),
        "LOND, half first": pytest.approx(0.4),
        "LORD++, published": None,
        "LORD++, half first": pytest.approx(0.8),
        "SAFFRON, published": None,
        "SAFFRON, half first": None,
    }


def test_the_assumed_gaps_the_log_quotes_are_the_tracked_ones() -> None:
    terms = runs.LinearCostModel(runs.STRATEGY).stated().terms
    gap = {i: [t.per_dollar for t in terms[i] if t.kind == "gap"] for i in runs.LEGS}
    assert [str(v) for (v,) in gap.values()] == ["0.000026", "0.00014"]
    assert "0.0026 percent for GLD and 0.014 percent for USO" in LOG.read_text(encoding="utf-8")


def test_starting_with_all_the_wealth_halves_the_rate_a_first_level_needs() -> None:
    """The log's words for the three cells that read none. A first level rises with the wealth."""
    text = LOG.read_text(encoding="utf-8")

    def at_all(name, shares, level) -> str:
        control = discovery.CONTROLS[name][0]
        # A first level is the batch rate times a constant, which twice the wealth doubles.
        return f"{level / (2 * control(0.01, shares, ()) / 0.01):.0%}".replace("%", " percent")

    published = {name: shares for name, (_, shares) in discovery.CONTROLS.items()}
    saffron = at_all("SAFFRON", published["SAFFRON"], 0.2)
    first = at_all("SAFFRON", discovery.halves, 0.2)
    lord = at_all("LORD++", published["LORD++"], 0.05)
    assert f"a batch rate of {saffron} as published, or {first} with half" in text
    assert f"a first level of 5 percent at {lord}." in text


def test_the_gap_in_the_round_trip_is_the_tracked_terms() -> None:
    """Half of $9,936 in each leg, opened at the midpoint and closed at the same one."""
    text = LOG.read_text(encoding="utf-8")
    terms = runs.LinearCostModel(runs.STRATEGY).stated().terms
    # Each leg trades half of G twice.
    gap = sum(G * float(t.per_dollar) for i in runs.LEGS for t in terms[i] if t.kind == "gap")
    assert f"${gap:.2f} is that gap" in text


def test_the_one_tests_length_is_the_calendars() -> None:
    days = load_sessions().between(date(2012, 7, 3), date(2026, 9, 3))
    assert len(days) == sample.ONCE[0]


def test_the_figures_name_what_they_were_made_from() -> None:
    f = load()
    assert f["label"] == "exploratory"
    assert (f["inputs"]["first"], f["inputs"]["last"]) == ("2006-04-26", "2012-04-09")
    assert f["inputs"]["sha256"] == VINTAGES
    assert len(set(f["inputs"]["seeds"].values())) == len(f["inputs"]["seeds"])
