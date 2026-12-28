"""Every figure of the log's entry 1, worked out from the closes.

`work_out` returns plain numbers, which `tests/test_research_figures.py` holds to the ones in
`figures.json`, and which `tables` in `tables.py` prints as the log's tables.
"""

from __future__ import annotations

from decimal import Decimal
from itertools import groupby
from math import prod
from typing import Any, NamedTuple

import numpy as np
from tests.support.lake import COMMIT, VINTAGES

from ithildinruntime.core import sharpe_ratio
from research.chan_bollinger import discovery, gaps, link, luck, reading, sample
from research.chan_bollinger.luck import Pieces, added, cut, join, measure, no_edge
from research.chan_bollinger.runs import (
    GLD,
    LEGS,
    LOOKBACKS,
    STRATEGY,
    USO,
    Closes,
    G,
    Run,
    Runs,
    trade_all,
)

# One seed for each simulation. A bar and the rate that passes it draw from different ones.
SEEDS = {
    "bar": 916_001,
    "rate": 916_002,
    "edge": 916_003,
    "bound": 916_004,
    "long": 916_005,
    "noise": 916_006,
    "interval": 916_008,
}
GROSS = float(G)
# The span rule 5 picks the limit on, in years, and the spans each limit's rates are shown for.
# The last is the longest of #41's choices.
LONGEST = 5
SPANS = (1, LONGEST, 6.7)
# Every length, each once. #41's fourth choice is also one of the four plain lengths.
LENGTHS = tuple(sorted({*sample.YEARS, *(years for *_, years in sample.CHOICES)}))


class Size(NamedTuple):
    """One length of sample at one level, with its bar and the power its smallest edge needs."""

    years: float
    level: float
    bar: float
    wanted: float

    @property
    def sessions(self) -> int:
        return sample.sessions_of(self.years)

    @property
    def named(self) -> dict[str, float]:
        return {"years": self.years, "level": self.level}


def _sizes(base: Run) -> list[Size]:
    """Rule 3's sizes: each length at each level, and then #41's four choices."""
    asked = [(y, level, 0.80) for y in sample.YEARS for level in sample.LEVELS]
    asked += [(years, level, wanted) for level, wanted, years in sample.CHOICES]
    return [
        Size(years, level, sample.bar(base, sample.sessions_of(years), level, SEEDS["bar"]), wanted)
        for years, level, wanted in asked
    ]


def work_out(closes: Closes) -> dict[str, Any]:
    runs = trade_all(closes)
    base, pieces = runs.base, cut(runs.base)
    backtest = _backtest(runs, pieces)
    full, half = backtest["edge"], backtest["edge"] / 2
    limits = _limits(base, pieces, full, half)
    limit = limits["limit"] * GROSS
    sizes = _sizes(base)
    return {
        "label": "exploratory",
        "inputs": {
            "commit": COMMIT,
            "sha256": VINTAGES,
            "first": min(closes).isoformat(),
            "last": max(closes).isoformat(),
            "seeds": SEEDS,
            "runs": sample.RUNS,
            "settings": _settings(),
        },
        "backtest": backtest,
        "no_edge": _no_edge(base, pieces, sizes),
        "retiring": limits,
        "power": _power(pieces, sizes, full, half, limit),
        "worse": _worse(runs, sizes, limit),
        "once": _once(base, pieces, full, half),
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


def _settings() -> dict[str, Any]:
    """The strategy's size, rule and costs, and the lookbacks a run may take."""
    sections = STRATEGY.sections
    return {
        "gross": str(G),
        "lookbacks": list(LOOKBACKS),
        "alpha": {k: str(v) for k, v in sections["alpha"].items()},
        "cost": {
            leg: [{k: str(v) for k, v in term.items() if k != "source"} for term in terms]
            for leg, terms in sections["cost"].items()
        },
    }


def _edge(run: Run) -> float:
    return sharpe_ratio([d.net for d in run.result.days], G).ratio


def _a_year(run: Run) -> float:
    """The average result a year, as a share of G."""
    return float(run.net.mean() * luck.YEAR / GROSS)


def turning_cost(runs: Runs) -> float:
    """What the orders cost on the sessions whose decision opened, reversed or closed a position."""
    total, unit, held = Decimal(0), 0, dict.fromkeys(LEGS, Decimal(0))
    for made in runs.decisions:
        shares = runs.asked[made.session]
        if made.unit != unit:
            total += sum(
                runs.schedule.estimate(i, shares[i] - held[i], runs.closes[made.session][i])
                for i in LEGS
            )
        unit, held = made.unit, shares
    return float(total)


def _backtest(runs: Runs, pieces: Pieces) -> dict[str, Any]:
    base = runs.base
    found = sharpe_ratio([d.net for d in base.result.days], G)
    joined = join(pieces, sample.RUNS, SEEDS["interval"], sessions=len(base.sessions))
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
        "cost_a_position": float(base.cost.sum() / len(won) / GROSS),
        "cost_a_position_turning": turning_cost(runs) / len(won) / GROSS,
        "same_side": sum(prod(runs.asked[d.session].values()) > 0 for d in runs.decisions),
        "spread_a_year": float(base.net.std(ddof=1) * np.sqrt(luck.YEAR) / GROSS),
        "deepest_fall": max(float(d.fall) for d in base.result.days) / GROSS,
        "positions": len(won),
        "won": int((won > 0).sum()),
        "average_win": float(won[won > 0].mean() / GROSS),
        "average_loss": float(won[won < 0].mean() / GROSS),
        "best_five": float(np.sort(won)[-5:].sum() / won.sum()),
        "longest_below_a_high": max(
            sum(1 for _ in days)
            for below, days in groupby(d.fall > 0 for d in base.result.days)
            if below
        ),
        "drift_a_year": {
            str(i): float(base.changes[:, k].mean() * luck.YEAR) for k, i in enumerate(LEGS)
        },
    }


def _reached(base: Run, sessions: int) -> dict[str, np.ndarray]:
    """The measures of a strategy with no edge: the null as written, and with its drift put back."""
    return {
        name: measure(no_edge(base, sessions, sample.RUNS, SEEDS["rate"], drift=drift))
        for name, drift in (("blocks of 15", 0), ("drift kept", 1), ("drift reversed", -1))
    }


def _no_edge(base: Run, pieces: Pieces, sizes: list[Size]) -> list[dict[str, Any]]:
    made = []
    for n, group in groupby(sizes, key=lambda size: size.sessions):
        reached = _reached(base, n)
        for block in (5, 40):
            reached[f"blocks of {block}"] = measure(
                no_edge(base, n, sample.RUNS, SEEDS["rate"], block)
            )
        joined = join(pieces, sample.RUNS, SEEDS["rate"], sessions=n)
        reached["pieces"] = measure(sample.with_edge(joined, added(pieces, 0.0)))
        made += [
            {
                **size.named,
                "bar": size.bar,
                "normal": sample.normal_bar(n, size.level),
                "passes": {k: float((v >= size.bar).mean()) for k, v in reached.items()},
            }
            for size in group
        ]
    return made


def _once(base: Run, pieces: Pieces, full: float, half: float) -> dict[str, Any]:
    """The one test on later years, which no retiring limit stops."""
    n, level = sample.ONCE
    at_least = sample.bar(base, n, level, SEEDS["bar"])
    joined = join(pieces, sample.RUNS, SEEDS["edge"], sessions=n)
    return {
        "sessions": n,
        "level": level,
        "bar": at_least,
        "passes": {k: float((v >= at_least).mean()) for k, v in _reached(base, n).items()},
        **{
            name: sample.power(sample.with_edge(joined, added(pieces, edge)), at_least, None)
            for name, edge in (("full", full), ("half", half))
        },
        "smallest": sample.smallest_effect(pieces, joined, at_least, None, 0.80),
    }


def _limits(base: Run, pieces: Pieces, full: float, half: float) -> dict[str, Any]:
    deepest: dict[str, dict[float, np.ndarray]] = {"full": {}, "half": {}, "none": {}}
    for years in SPANS:
        n = sample.sessions_of(years)
        joined = join(pieces, sample.RUNS, SEEDS["long"], sessions=n)
        for name, edge in (("full", full), ("half", half)):
            deepest[name][years] = sample.falls(sample.with_edge(joined, added(pieces, edge)))[
                :, -1
            ]
        deepest["none"][years] = sample.falls(no_edge(base, n, sample.RUNS, SEEDS["long"]))[:, -1]
    rates = [
        {
            "limit": share,
            **{
                f"{name} {years}": float((found[years] >= share * GROSS).mean())
                for name, found in deepest.items()
                for years in SPANS
            },
        }
        for share in sample.CANDIDATES
    ]
    kept = [r["limit"] for r in rates if r[f"full {LONGEST}"] <= sample.MOST_RETIRED]
    joined = join(pieces, sample.RUNS, SEEDS["long"], sessions=sample.sessions_of(LONGEST))
    return {
        "rates": rates,
        "limit": min(kept, default=max(sample.CANDIDATES)),
        "widening": sample.widening(joined, added(pieces, full), SEEDS["noise"], GROSS),
    }


def _power(
    pieces: Pieces, sizes: list[Size], full: float, half: float, limit: float
) -> dict[str, Any]:
    edges = {"full": added(pieces, full), "half": added(pieces, half)}

    def row(size: Size) -> dict[str, Any]:
        n = size.sessions
        joined = join(pieces, sample.RUNS, SEEDS["edge"], sessions=n)
        trades = sample.least_trades(pieces, n)
        reached = sample.reaches(joined, n, trades)
        bound = join(pieces, sample.RUNS, SEEDS["bound"], trades=trades)
        made: dict[str, Any] = {**size.named, "bar": size.bar, "trades": trades}
        for name, gain in edges.items():
            results = sample.with_edge(joined, gain)
            passed = sample.passes(results, size.bar, limit)
            made[name] = float(passed.mean())
            made[f"{name} unretired"] = sample.power(results, size.bar, None)
            made[f"{name} at the bound"] = sample.at_the_bound(bound, gain, size.bar, limit)
            made[f"{name} and enough trades"] = float((passed & reached).mean())
        made["enough trades"] = float(reached.mean())
        lengths = bound.closed[:, -1] + 1
        made["months"] = [float(m) for m in np.quantile(lengths, (0.05, 0.5, 0.95)) / 21]
        made["wanted"] = size.wanted
        made["smallest"] = sample.smallest_effect(pieces, joined, size.bar, limit, size.wanted)
        return made

    count = len(sizes) - len(sample.CHOICES)
    return {
        "positions_a_month": float(len(pieces.starts) / pieces.lengths.sum() * 21),
        "sizes": [row(size) for size in sizes[:count]],
        "choices": [row(size) for size in sizes[count:]],
    }


def _worse(runs: Runs, sizes: list[Size], limit: float) -> dict[str, Any]:
    made = {}
    for name, run in (("one session late", runs.late), ("costs times five", runs.dearer)):
        pieces, edge = cut(run), _edge(run)
        rows = []
        for n, group in groupby(sizes, key=lambda size: size.sessions):
            joined = join(pieces, sample.RUNS, SEEDS["edge"], sessions=n)
            fake = measure(no_edge(run, n, sample.RUNS, SEEDS["rate"]))
            results = {
                key: sample.with_edge(joined, added(pieces, share * edge))
                for key, share in (("full", 1.0), ("half", 0.5))
            }
            rows += [
                {
                    **size.named,
                    "no edge": float((fake >= size.bar).mean()),
                    **{k: sample.power(r, size.bar, limit) for k, r in results.items()},
                }
                for size in group
            ]
        made[name] = {
            "edge": edge,
            "a_year": _a_year(run),
            "cost_a_year": float(run.cost.sum() / len(run.net) * luck.YEAR / GROSS),
            "rows": rows,
        }
    return made


def _expected(pieces: Pieces, full: float, half: float, widening: float) -> list[dict[str, Any]]:
    made = []
    for years in LENGTHS:
        n = sample.sessions_of(years)
        joined = join(pieces, sample.RUNS, SEEDS["long"], sessions=n)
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
            for years in LENGTHS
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
