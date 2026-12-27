"""Every figure of the log's entry 1, worked out from the closes.

`work_out` returns plain numbers, which `tests/test_research_figures.py` holds to the ones in
`figures.json`, and which `tables` in `tables.py` prints as the log's tables.
"""

from __future__ import annotations

from typing import Any

import numpy as np

from ithildinruntime.core import sharpe_ratio
from research.chan_bollinger import discovery, gaps, link, luck, reading, sample
from research.chan_bollinger.luck import Pieces, added, cut, join, measure, no_edge
from research.chan_bollinger.runs import GLD, LEGS, USO, Closes, G, Run, Runs, trade_all

# One seed for each simulation. A bar and the rate that passes it draw from different ones.
BAR, RATE, EDGE, BOUND, LONG, NOISE, P_VALUE, INTERVAL = range(916_001, 916_009)
GROSS = float(G)
# The longest span a sample is worked out for, in years, apart from #41's own rows.
LONGEST = 5


def work_out(closes: Closes) -> dict[str, Any]:
    runs = trade_all(closes)
    base, pieces = runs.base, cut(runs.base)
    backtest = _backtest(runs, pieces)
    full, half = backtest["edge"], backtest["edge"] / 2
    limits = _limits(base, pieces, full, half)
    limit = limits["limit"] * GROSS
    bars = {
        years: {
            level: sample.bar(base, sample.sessions_of(years), level, BAR)
            for level in sample.LEVELS
        }
        for years in sample.YEARS
    }
    choices = [
        (level, wanted, years, sample.bar(base, sample.sessions_of(years), level, BAR))
        for level, wanted, years in sample.CHOICES
    ]
    return {
        "backtest": backtest,
        "no_edge": _no_edge(base, pieces, bars),
        "retiring": limits,
        "power": _power(pieces, bars, choices, full, half, limit),
        "worse": _worse(runs, bars, limit),
        "no_timing": {
            "exposure": {str(i): float(runs.exposure[i]) for i in LEGS},
            "edge": _edge(runs.untimed),
            "a_year": _a_year(runs.untimed),
        },
        "neighbours": {name: _edge(run) for name, run in runs.neighbours.items()},
        "expected": _expected(pieces, full, half, limits["widening"]),
        "link": _link(closes),
        "reading": reading.read(runs.decisions, base).__dict__,
        "gaps": _gaps(base, pieces),
        "discovery": _discovery(),
    }


def _edge(run: Run) -> float:
    return sharpe_ratio([d.net for d in run.result.days], G).ratio


def _a_year(run: Run) -> float:
    """The average result a year, as a share of G."""
    return float(run.net.mean() * luck.YEAR / GROSS)


def _backtest(runs: Runs, pieces: Pieces) -> dict[str, Any]:
    base = runs.base
    found = sharpe_ratio([d.net for d in base.result.days], G)
    joined = join(pieces, sample.RUNS, INTERVAL, sessions=len(base.sessions))
    low, high = np.quantile(measure(joined.results), (0.05, 0.95))
    won = np.array([float(p.net) for p in base.result.positions])
    return {
        "edge": found.ratio,
        "standard_error": found.standard_error,
        "interval": [float(low), float(high)],
        "sessions": found.sessions,
        "before_cost": sharpe_ratio([d.before_cost for d in base.result.days], G).ratio,
        "a_year": _a_year(base),
        "cost_a_year": float(base.cost.sum() / len(base.net) * luck.YEAR / GROSS),
        "spread_a_year": float(base.net.std(ddof=1) * np.sqrt(luck.YEAR) / GROSS),
        "deepest_fall": max(float(d.fall) for d in base.result.days) / GROSS,
        "positions": len(won),
        "won": int((won > 0).sum()),
        "average_win": float(won[won > 0].mean() / GROSS),
        "average_loss": float(won[won < 0].mean() / GROSS),
        "drift_a_year": {
            str(i): float(base.changes[:, k].mean() * luck.YEAR) for k, i in enumerate(LEGS)
        },
        "p_value": luck.p_value(
            base.dollars,
            base.changes,
            base.cost,
            block=luck.BLOCK,
            draws=sample.RUNS,
            rng=np.random.default_rng(P_VALUE),
        ),
    }


def _no_edge(base: Run, pieces: Pieces, bars: dict) -> list[dict[str, Any]]:
    made = []
    for years, levels in bars.items():
        n = sample.sessions_of(years)
        reached = {
            f"blocks of {block}": measure(no_edge(base, n, sample.RUNS, RATE, block))
            for block in (luck.BLOCK, 5, 40)
        }
        joined = join(pieces, sample.RUNS, RATE, sessions=n)
        reached["pieces"] = measure(sample.with_edge(joined, added(pieces, 0.0)))
        for level, at_least in levels.items():
            made.append(
                {
                    "years": years,
                    "level": level,
                    "bar": at_least,
                    "normal": sample.normal_bar(n, level),
                    "passes": {k: float((v >= at_least).mean()) for k, v in reached.items()},
                }
            )
    return made


def _limits(base: Run, pieces: Pieces, full: float, half: float) -> dict[str, Any]:
    deepest: dict[str, dict[int, np.ndarray]] = {"full": {}, "half": {}, "none": {}}
    for years in (1, LONGEST):
        n = sample.sessions_of(years)
        joined = join(pieces, sample.RUNS, LONG, sessions=n)
        for name, edge in (("full", full), ("half", half)):
            deepest[name][years] = sample.falls(sample.with_edge(joined, added(pieces, edge)))[
                :, -1
            ]
        deepest["none"][years] = sample.falls(no_edge(base, n, sample.RUNS, LONG))[:, -1]
    rates = [
        {
            "limit": share,
            **{
                f"{name} {years}": float((found[years] >= share * GROSS).mean())
                for name, found in deepest.items()
                for years in (1, LONGEST)
            },
        }
        for share in sample.CANDIDATES
    ]
    kept = [r["limit"] for r in rates if r[f"full {LONGEST}"] <= sample.MOST_RETIRED]
    joined = join(pieces, sample.RUNS, LONG, sessions=sample.sessions_of(LONGEST))
    return {
        "rates": rates,
        "limit": min(kept, default=max(sample.CANDIDATES)),
        "widening": sample.widening(joined, added(pieces, full), NOISE, GROSS),
    }


def _power(
    pieces: Pieces, bars: dict, choices: list, full: float, half: float, limit: float
) -> dict[str, Any]:
    edges = {"full": added(pieces, full), "half": added(pieces, half)}

    def row(years: float, level: float, at_least: float, wanted: float) -> dict[str, Any]:
        n = sample.sessions_of(years)
        joined = join(pieces, sample.RUNS, EDGE, sessions=n)
        trades = sample.least_trades(pieces, n)
        bound = join(pieces, sample.RUNS, BOUND, trades=trades)
        made: dict[str, Any] = {"years": years, "level": level, "bar": at_least, "trades": trades}
        for name, gain in edges.items():
            results = sample.with_edge(joined, gain)
            made[name] = sample.power(results, at_least, limit)
            made[f"{name} unretired"] = sample.power(results, at_least, None)
            made[f"{name} at the bound"] = sample.at_the_bound(bound, gain, at_least, limit)
        lengths = bound.closed[:, -1] + 1
        made["months"] = [float(m) for m in np.quantile(lengths, (0.05, 0.5, 0.95)) / 21]
        made["wanted"] = wanted
        made["smallest"] = sample.smallest_effect(pieces, joined, at_least, limit, wanted)
        return made

    return {
        "positions_a_month": float(len(pieces.starts) / pieces.lengths.sum() * 21),
        "sizes": [
            row(years, level, at_least, 0.80)
            for years, levels in bars.items()
            for level, at_least in levels.items()
        ],
        "choices": [
            row(years, level, at_least, wanted) for level, wanted, years, at_least in choices
        ],
    }


def _worse(runs: Runs, bars: dict, limit: float) -> dict[str, Any]:
    made = {}
    for name, run in (("one session late", runs.late), ("costs times five", runs.dearer)):
        pieces, edge = cut(run), _edge(run)
        rows = []
        for years, levels in bars.items():
            n = sample.sessions_of(years)
            joined = join(pieces, sample.RUNS, EDGE, sessions=n)
            fake = measure(no_edge(run, n, sample.RUNS, RATE))
            for level, at_least in levels.items():
                rows.append(
                    {
                        "years": years,
                        "level": level,
                        "no edge": float((fake >= at_least).mean()),
                        **{
                            key: sample.power(
                                sample.with_edge(joined, added(pieces, share * edge)),
                                at_least,
                                limit,
                            )
                            for key, share in (("full", 1.0), ("half", 0.5))
                        },
                    }
                )
        made[name] = {
            "edge": edge,
            "a_year": _a_year(run),
            "cost_a_year": float(run.cost.sum() / len(run.net) * luck.YEAR / GROSS),
            "rows": rows,
        }
    return made


def _expected(pieces: Pieces, full: float, half: float, widening: float) -> list[dict[str, Any]]:
    made = []
    for years in sample.YEARS:
        n = sample.sessions_of(years)
        joined = join(pieces, sample.RUNS, LONG, sessions=n)
        best, worst = added(pieces, full), added(pieces, half)
        low = np.quantile(sample.falls(sample.with_edge(joined, best))[:, -1], 0.05)
        high = np.quantile(sample.falls(sample.with_edge(joined, worst))[:, -1], 0.95)
        made.append(
            {
                "years": years,
                "fall": [float(low / GROSS), float(high / GROSS) + widening],
                "streak": [
                    int(np.quantile(sample.streaks(joined, best, n), 0.05, method="higher")),
                    int(np.quantile(sample.streaks(joined, worst, n), 0.95, method="higher")) + 1,
                ],
            }
        )
    return made


def _link(closes: Closes) -> dict[str, Any]:
    oil = np.array([float(day[USO]) for day in closes.values()])
    gold = np.array([float(day[GLD]) for day in closes.values()])
    found = link.engle_granger(oil, gold)
    return {
        **found._asdict(),
        "shown": found.shown,
        "half_life": link.half_life(link.gap(oil, gold)),
    }


def _gaps(base: Run, pieces: Pieces) -> dict[str, Any]:
    spread = gaps.spread(base.changes)
    return {
        "spread": {str(i): float(s) for i, s in zip(LEGS, spread, strict=True)},
        "sizes": [
            {
                "years": years,
                "days": 2 * sample.least_trades(pieces, sample.sessions_of(years)),
                **{
                    str(i): float(
                        s
                        * gaps.smallest(2 * sample.least_trades(pieces, sample.sessions_of(years)))
                    )
                    for i, s in zip(LEGS, spread, strict=True)
                },
            }
            for years in sample.YEARS
        ],
    }


def _discovery() -> dict[str, Any]:
    made: dict[str, Any] = {}
    for name, (control, published) in discovery.CONTROLS.items():
        for sequence, shares in (("published", published), ("half first", discovery.halves)):
            made[f"{name}, {sequence}"] = {
                "first": {rate: control(rate, shares, ()) for rate in (0.1, 0.2, 0.3, 0.5)},
                "needs": {
                    level: discovery.rate_for(control, shares, level) for level in sample.LEVELS
                },
                # A p-value of 0 passes at any level, and one of 1 fails and crosses no threshold.
                "after a pass": control(0.3, shares, [(0.0, True)]),
                "after a failure": control(0.3, shares, [(1.0, False)]),
            }
    return made
