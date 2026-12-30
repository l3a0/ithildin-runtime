"""Write the folder of the strategy bundle that shadow's and paper's bundle drill runs on.

    uv run --locked python scripts/drill_bundle.py ~/ithildin-drill-bundle

The bundle is `drill_rest` under the drill's id, `s00`: the image's settings, model, stress
record and decision times, so its orders are `drill_rest`'s but for the strategy's name. It is
written from the image's own files rather than kept beside them, so it cannot fall behind them.
The model takes another name, because a bundle may not reuse one of the image's.

`ithildin bundle set --folder` builds the bundle from this folder, and refuses one inside a
checkout. docs/what-a-person-runs.md's `#### Drill a strategy bundle on shadow` holds the drill.
The run prints the bundle's SHA-256, which the strategies' pin then names. Run it from a checkout
of the release the environment runs, as `bundle set` asks.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from ithildinruntime.core import (
    IMAGE_SCHEDULES,
    STRATEGIES,
    STRESS_MOVES,
    Halt,
    build_bundle,
    read_bundle,
    sha256_of,
)

IMAGE, DRILL = "drill_rest", "s00"
IMAGE_MODEL, MODEL = "alternate", "every_other"
ACCOUNTS = ("shadow1", "paper1")
ALPHA = STRATEGIES.parent / "alpha"


def _renamed(text: str, key: str, old: str, new: str) -> str:
    """`text` with its one line `key = "old"` naming `new`."""
    changed, count = re.subn(rf'(?m)^{key} = "{old}"$', f'{key} = "{new}"', text)
    if count != 1:
        raise ValueError(f'{count} lines read {key} = "{old}", and the drill needs exactly one')
    return changed


def files() -> dict[str, str]:
    """Each file of the folder, by its path in it."""
    settings = (STRATEGIES / f"{IMAGE}.toml").read_text(encoding="utf-8")
    records = STRESS_MOVES.read_text(encoding="utf-8").split("[[record]]")[1:]
    (record,) = (one for one in records if f'\nstrategy = "{IMAGE}"\n' in one)
    times = [f"{one.local:%H:%M}" for one in IMAGE_SCHEDULES[IMAGE]]
    # A TOML list of plain strings is written as Python writes it, with the other quote.
    listed = str(times).replace("'", '"')
    table = [f"[accounts.{account}]\n{DRILL} = {listed}\n" for account in ACCOUNTS]
    table.append(f'[models.{MODEL}]\nfile = "models/alternate.py"\nclass = "Alternate"\n')
    return {
        "table.toml": "\n".join(table),
        f"strategies/{DRILL}.toml": _renamed(settings, "model", IMAGE_MODEL, MODEL),
        "models/alternate.py": (ALPHA / "alternate.py").read_text(encoding="utf-8"),
        # The model reads the name of its settings' section from this file.
        "models/bollinger.py": (ALPHA / "bollinger.py").read_text(encoding="utf-8"),
        "reference/stress_moves.toml": "[[record]]" + _renamed(record, "strategy", IMAGE, DRILL),
    }


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("give one folder, which this run makes", file=sys.stderr)
        return 2
    folder = Path(argv[0]).expanduser()
    if folder.exists():
        print("the folder exists already, so nothing was written. Give a new one", file=sys.stderr)
        return 1
    for name, text in files().items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    try:
        data = build_bundle(folder)
        sha256 = read_bundle(data, sha256_of(data)).sha256
    except Halt as halt:
        print(f"this checkout refuses the bundle: {halt.reason}", file=sys.stderr)
        return 1
    print(sha256)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
