"""The two long rehearsals of the one test on later years, run by hand before the load.

    python -m research.chan_bollinger.rehearse past
    python -m research.chan_bollinger.rehearse span

`past` runs the command over 2006-04-26 to 2012-04-09 and compares every session's shares and
the ratio with the ones Entry 1's own code gives from the same first decision. `span` runs it
over the window's own sessions on made-up prices, with the tracked record of splits, and prints
each event by its kind. Both take many minutes, and neither reads a price of the window.
"""

from __future__ import annotations

import sys
import tempfile
import time
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from tests.support import lake as lakes
from tests.support import later as rehearsing
from tests.support import made_lake as made

from ithildinruntime.core import load_sessions
from ithildinruntime.cost import LinearCostModel
from research.chan_bollinger import later, runs
from research.chan_bollinger.later_figures import split_record
from research.chan_bollinger.report import _edge

# The date of the window's own files, as src/ithildinruntime/data/held_out.toml names them.
AS_OF = date(2026, 11, 22)


def past(root: Path) -> None:
    files = lakes.fetch_vintages(root / "vintages")
    sha = {name.partition(".")[0].upper(): digest for name, digest in lakes.VINTAGES.items()}
    asked = rehearsing.Rehearsal(
        root / "past", lakes.build_lake(root / "lake", files), runs.FIRST, runs.LAST, sha
    )
    figures, saved = _command(asked)
    closes = runs.read_closes(files)
    with patch.object(runs, "FIRST_DECISION", saved.sessions[0]):
        wanted = runs.targets(closes, runs.decide(closes))
        quick = runs.trade(closes, wanted, LinearCostModel(runs.STRATEGY).stated())
    held, table = Counter[str](), load_sessions()
    fills = Counter[tuple[date, str]]()
    for fill in saved.fills:
        fills[table.opened_by(fill.at).day, fill.instrument] += fill.qty
    apart = Decimal(0)
    for day in saved.sessions:
        for leg in runs.LEGS:
            held[leg] += fills[day, leg]
            apart = max(apart, abs(held[leg] - wanted[day][leg]))
    print(f"first decision {saved.sessions[0]}, {len(saved.sessions)} sessions")
    print(f"ratio {figures['edge']:.6f} here and {_edge(quick):.6f} by Entry 1's code")
    print(f"the shares differ by at most {apart} on any session")
    if apart > runs.STEP or abs(figures["edge"] - _edge(quick)) > 1e-6:
        raise SystemExit("the two runs differ")


def span(root: Path) -> None:
    days = made.days(later.FIRST, later.LAST)
    walks = {"GLD": made.walk(days, 1, 160.0, 0.01), "USO": made.walk(days, 2, 290.0, 0.02)}
    lake, sha = rehearsing.lake_of(root / "lake", walks, AS_OF)
    asked = rehearsing.Rehearsal(
        root / "span", lake, later.FIRST, later.LAST, sha, kinds=made.KINDS, splits=split_record()
    )
    figures, saved = _command(asked)
    print(f"{figures['decisions']['made']:,} of {figures['sessions']:,} decisions made")
    print(Counter(event.kind for event in saved.events))


def _command(asked: rehearsing.Rehearsal) -> tuple[dict, later.Saved]:
    """Run the command, then its second form once the lake is gone, and require one report."""
    began = time.monotonic()
    code, out, err = asked.run()
    print(out + err, flush=True)
    print(f"the run took {(time.monotonic() - began) / 60:.1f} minutes", flush=True)
    if code:
        raise SystemExit(code)
    asked.lake.rename(asked.lake.with_name("gone"))
    code, second, err = asked.again(asked.saved())
    if code or rehearsing.figures_of(second) != rehearsing.figures_of(out):
        raise SystemExit(f"the saved file does not give the same figures: {err}")
    return rehearsing.figures_of(out), later.read(asked.saved().read_bytes())


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        {"past": past, "span": span}[sys.argv[1]](Path(folder))
