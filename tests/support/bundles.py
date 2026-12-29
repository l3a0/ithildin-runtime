"""Example strategy bundles, each one public strategy's settings and model under a listed id.

`folder_of` writes the folder a person would keep, and `made` the bundle `core.build_bundle`
gives of it. `changed` writes a document by hand, for a case no folder gives. Each example
carries the public file's own text, so its orders are the image's but for the strategy's name.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from pathlib import Path

import rfc8785

from ithildinruntime.core import (
    STRATEGIES,
    STRESS_MOVES,
    Bundle,
    build_bundle,
    read_bundle,
)
from ithildinruntime.runtime.deployment import FromBundle

ALPHA = STRATEGIES.parent / "alpha"
# Each public strategy, and the listed id, the model's name, its class and its times here.
EXAMPLES = {
    "chan_bollinger": ("s01", "two_bands", "BollingerSpread", ["close-20"]),
    "drill_rest": ("s00", "every_other", "Alternate", ["10:00", "10:20", "close-20"]),
}


def files_of(public: str) -> dict[str, str]:
    """The files of the example of `public`, by path, its table's file among them."""
    name, model, made_by, times = EXAMPLES[public]
    written = (STRATEGIES / f"{public}.toml").read_text(encoding="utf-8")
    settings, n = re.subn(r'(?m)^model = "\w+"$', f'model = "{model}"', written)
    assert n == 1
    files = {
        f"strategies/{name}.toml": settings,
        "models/bollinger.py": (ALPHA / "bollinger.py").read_text(encoding="utf-8"),
        "reference/stress_moves.toml": record_of(public, name),
    }
    where = "bollinger"
    if public == "drill_rest":
        where = "alternate"
        files["models/alternate.py"] = (ALPHA / "alternate.py").read_text(encoding="utf-8")
    accounts = "\n".join(
        f"[accounts.{account}]\n{name} = {times}" for account in ("shadow1", "paper1", "ci1")
    )
    files["table.toml"] = (
        f'{accounts}\n[models.{model}]\nfile = "models/{where}.py"\nclass = "{made_by}"\n'
    )
    return files


def record_of(public: str, name: str) -> str:
    """The image's stress record of `public`, under `name`."""
    text = STRESS_MOVES.read_text(encoding="utf-8")
    (record,) = (r for r in text.split("[[record]]")[1:] if f'strategy = "{public}"' in r)
    return "[[record]]" + record.replace(f'strategy = "{public}"', f'strategy = "{name}"')


def folder_of(root: Path, files: Mapping[str, str]) -> Path:
    for path, text in files.items():
        where = root / path
        where.parent.mkdir(parents=True, exist_ok=True)
        where.write_text(text, encoding="utf-8")
    return root


def read(data: bytes) -> Bundle:
    return read_bundle(data, hashlib.sha256(data).hexdigest())


def answer(data: bytes) -> FromBundle:
    """The answer that a deployment runs the bundle in `data`."""
    return FromBundle(hashlib.sha256(data).hexdigest(), data)


def made(root: Path, public: str = "drill_rest", **files: str) -> bytes:
    return build_bundle(folder_of(root, files_of(public) | files))


def document(root: Path, public: str = "drill_rest") -> dict:
    """The example as a document a test changes before `written` makes it bytes."""
    import json

    return json.loads(made(root, public))


def changed(root: Path, change: Callable[[dict], object]) -> bytes:
    """The bytes of the drill's example once `change` has altered its document."""
    held = document(root)
    change(held)
    return rfc8785.dumps(held)
