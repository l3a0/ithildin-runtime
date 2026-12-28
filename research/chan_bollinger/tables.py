"""The tables of the log's entry 1, printed from the figures `figures.json` holds.

`tests/test_research_figures.py` fails unless the log holds each one as printed here, so no
number in them is typed twice.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

FIGURES = Path(__file__).with_name("figures.json")

type Row = Iterable[object]


def load() -> dict[str, Any]:
    return json.loads(FIGURES.read_text(encoding="utf-8"))


def pct(share: float, places: int = 0) -> str:
    return f"{100 * share:.{places}f}%"


def signed(share: float, places: int = 1) -> str:
    """A share as a percentage whose minus sign is the one the prose uses."""
    return pct(share, places).replace("-", "−")


def ratio(value: float | None) -> str:
    return "none found" if value is None else f"{value:.2f}".replace("-", "−")


def years(value: float) -> str:
    return f"{value:g}"


def table(title: str, heads: Row, rows: Iterable[Row]) -> str:
    lines = [f"| {' | '.join(map(str, cells))} |" for cells in (heads, *rows)]
    rule = f"| {' | '.join('---' for _ in heads)} |"  # type: ignore[arg-type]
    return "\n".join([f"**Table:** {title}", "", lines[0], rule, *lines[1:]])


def tables(f: Mapping[str, Any]) -> dict[str, str]:
    sizes, choices = f["power"]["sizes"], f["power"]["choices"]
    late, dear = f["worse"]["one session late"], f["worse"]["costs times five"]
    # The fourth choice is also one of the plain sizes, so a table of both drops it.
    every = (*sizes, *choices[:3])
    once = f["once"]
    return {
        "settings": table(
            "The Sharpe ratio after cost of the strategy and of each run beside it",
            ("Run", "Sharpe ratio"),
            [
                ("As tracked", ratio(f["backtest"]["edge"])),
                ("Each decision one session late", ratio(late["edge"])),
                ("Every cost times five", ratio(dear["edge"])),
                ("The same average exposure, no timing", ratio(f["no_timing"]["edge"])),
                *(
                    (f"{name[0].upper()}{name[1:]}".replace("-", "−"), ratio(edge))
                    for name, edge in f["neighbours"].items()
                ),
            ],
        ),
        "no edge": table(
            "The bar, and how often a strategy with no edge passes it",
            (
                "Years",
                "Level",
                "Bar",
                "Normal bar",
                "Passes",
                "Blocks of 5",
                "Blocks of 40",
                "Pieces",
            ),
            [
                (
                    years(r["years"]),
                    pct(r["level"]),
                    ratio(r["bar"]),
                    ratio(r["normal"]),
                    *(
                        pct(r["passes"][k], 1)
                        for k in ("blocks of 15", "blocks of 5", "blocks of 40", "pieces")
                    ),
                )
                for r in f["no_edge"][:-1]
            ],
        ),
        "drift": table(
            "How often a strategy with no edge passes when its legs drift",
            ("Years", "Level", "No drift", "Drift of 2006 to 2012", "The same drift reversed"),
            [
                (
                    name,
                    pct(r["level"]),
                    *(
                        pct(r["passes"][k], 1)
                        for k in ("blocks of 15", "drift kept", "drift reversed")
                    ),
                )
                for name, r in (
                    *((years(r["years"]), r) for r in f["no_edge"][:-1]),
                    (f"{once['sessions'] / 252:.1f}, the one test", once),
                )
            ],
        ),
        "power": table(
            "How often a strategy with an edge passes, by the length of the sample",
            (
                "Years",
                "Level",
                "Bar",
                "Backtest's edge",
                "The same, no retiring limit",
                "Half the edge",
                "Smallest edge found 80% of the time",
            ),
            [
                (
                    years(r["years"]),
                    pct(r["level"]),
                    ratio(r["bar"]),
                    pct(r["full"]),
                    pct(r["full unretired"]),
                    pct(r["half"]),
                    ratio(r["smallest"]),
                )
                for r in sizes
            ],
        ),
        "choices": table(
            "The four pairs of level and power first given, from the simulation",
            (
                "Level",
                "Power wanted",
                "Years",
                "Bar",
                "Backtest's edge",
                "The same, no retiring limit",
                "Half the edge",
                "Smallest edge found at the power wanted",
            ),
            [
                (
                    pct(r["level"]),
                    pct(r["wanted"]),
                    years(r["years"]),
                    ratio(r["bar"]),
                    pct(r["full"]),
                    pct(r["full unretired"]),
                    pct(r["half"]),
                    ratio(r["smallest"]),
                )
                for r in choices
            ],
        ),
        "enough": table(
            "How many samples close enough positions, and how often those pass",
            (
                "Years",
                "Level",
                "Least trades",
                "Samples that close them in time",
                "Backtest's edge, passes with enough trades",
                "Half the edge, the same",
            ),
            [
                (
                    years(r["years"]),
                    pct(r["level"]),
                    r["trades"],
                    pct(r["enough trades"]),
                    pct(r["full and enough trades"]),
                    pct(r["half and enough trades"]),
                )
                for r in every
            ],
        ),
        "bound": table(
            "Samples that end at the lower bound on trades",
            (
                "Years",
                "Level",
                "Least trades",
                "Months to reach it, median",
                "Months, 5th to 95th percentile",
                "Backtest's edge",
                "Half the edge",
            ),
            [
                (
                    years(r["years"]),
                    pct(r["level"]),
                    r["trades"],
                    f"{r['months'][1]:.0f}",
                    f"{r['months'][0]:.0f} to {r['months'][2]:.0f}",
                    pct(r["full at the bound"]),
                    pct(r["half at the bound"]),
                )
                for r in every
            ],
        ),
        "worse": table(
            "How often each run passes the same bar under the two worse assumptions",
            (
                "Years",
                "Level",
                "Late: no edge",
                "Late: its own edge",
                "Late: half of it",
                "Cost: no edge",
                "Cost: its own edge",
                "Cost: half of it",
            ),
            [
                (
                    years(a["years"]),
                    pct(a["level"]),
                    *(pct(r[k]) for r in (a, b) for k in ("no edge", "full", "half")),
                )
                for a, b in zip(late["rows"][:-1], dear["rows"][:-1], strict=True)
            ],
        ),
        "retiring": table(
            "How often each limit retires a strategy, by its true edge",
            (
                "Limit, share of G",
                "Backtest's edge, 1 year",
                "5 years",
                "6.7 years",
                "Half the edge, 1 year",
                "5 years",
                "6.7 years",
                "No edge, 1 year",
                "5 years",
                "6.7 years",
            ),
            [
                (
                    pct(r["limit"]),
                    *(pct(r[f"{e} {y}"], 1) for e in ("full", "half", "none") for y in (1, 5, 6.7)),
                )
                for r in f["retiring"]["rates"]
            ],
        ),
        "expected": table(
            "The deepest fall and the longest losing streak to expect",
            ("Years", "Deepest fall, share of G", "Losing positions in a row"),
            [
                (
                    years(r["years"]),
                    f"{pct(r['fall'][0])} to {pct(r['fall'][1])}",
                    f"{r['streak'][0]} to {r['streak'][1]}",
                )
                for r in f["expected"]
            ],
        ),
        "gaps": table(
            "The smallest average gap to the close found 80% of the time, as a share of the price",
            ("Years", "Days counted", "GLD", "USO"),
            [
                (years(r["years"]), r["days"], pct(r["GLD"], 2), pct(r["USO"], 2))
                for r in f["gaps"]["sizes"]
            ],
        ),
        "discovery": table(
            "The level each control gives the first test, and the batch rate a first level needs",
            (
                "Control and sequence",
                *(f"Batch rate {n}%" for n in (10, 20, 30, 50)),
                *(f"Rate for a first level of {n}%" for n in (5, 10, 20)),
            ),
            [
                (
                    name,
                    *(pct(r["first"][k], 1) for k in ("0.1", "0.2", "0.3", "0.5")),
                    *(
                        "none below 100%" if v is None else pct(v)
                        for v in (r["needs"][k] for k in ("0.05", "0.1", "0.2"))
                    ),
                )
                for name, r in f["discovery"].items()
            ],
        ),
        "second": table(
            "The second test's level at a batch rate of 30%",
            ("Control and sequence", "First test", "After a pass", "After a failure"),
            [
                (
                    name,
                    pct(r["first"]["0.3"], 1),
                    pct(r["after a pass"], 1),
                    pct(r["after a failure"], 1),
                )
                for name, r in f["discovery"].items()
            ],
        ),
    }
