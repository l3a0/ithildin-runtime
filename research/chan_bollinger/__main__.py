"""Work every figure out again, write `figures.json` and print the log's tables.

It takes under a minute, and fetches the two files of closes that the tests pin by digest.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from tests.support.lake import fetch_vintages

from research.chan_bollinger.report import work_out
from research.chan_bollinger.runs import read_closes
from research.chan_bollinger.tables import FIGURES, load, tables

if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        figures = work_out(read_closes(fetch_vintages(Path(folder))))
    FIGURES.write_text(json.dumps(figures, indent=1) + "\n", encoding="utf-8")
    print("\n\n".join(tables(load()).values()))
