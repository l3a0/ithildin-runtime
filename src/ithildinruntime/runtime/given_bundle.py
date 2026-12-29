"""What a research command measures: a tracked strategy, or one a folder elsewhere holds.

`stress_move`, `quoted_spread` and `quote_refusals` each take `--bundle FOLDER`, the folder a
strategy bundle is built from, as docs/design.md's `#### Where a strategy comes from` says.

1. **The folder is read as a release reads its bundle**, through `core.build_bundle` and
   `core.read_bundle`, so there is one layout and a command measures only what a release would
   run. The price is that a folder no bundle can be made of is refused, so a strategy has its
   settings, its table and a file for its model before it is measured.
2. **Its reference rows add to the tracked files' and replace none**, as `data.added` holds.
3. **It sits outside this checkout**, because a file here is one commit away from public. This
   refuses a folder inside it.
4. **A command writes nothing but what it prints**, and `kept_with` says above it that a
   bundle's figures stay with the folder.

With no folder a command takes the tracked files alone.
"""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path

from ithildinruntime.core import (
    STRATEGIES,
    Halt,
    StrategySource,
    build_bundle,
    load_sessions,
    read_bundle,
)
from ithildinruntime.data import SecurityMaster, load_master
from ithildinruntime.data.added import Reference, load_reference

__all__ = ["CHECKOUT", "add_bundle", "kept_with", "master_of", "reference_of", "source_given"]

CHECKOUT = Path(__file__).parents[3]
_KEPT = (
    "This is of the folder --bundle names, so keep it with that folder, and out of this "
    "repository, its issues and its pull requests."
)


def add_bundle(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--bundle", type=Path)


def source_given(
    folder: Path | None, hidden: dict[Path, str], *, tracked: Path | None = None
) -> StrategySource:
    """The strategies in `folder`, or the tracked ones where it is `None`, or a `Halt`.

    `hidden` gains the folder first, so that no refusal prints where it is. `tracked` stands
    in for the folder of tracked files, in a test.
    """
    if folder is None:
        return StrategySource(folder=tracked or STRATEGIES)
    real = folder.resolve()
    hidden[folder.absolute()] = hidden[real] = "<bundle>"
    if real.is_relative_to(CHECKOUT.resolve()):
        raise Halt(
            "--bundle names a folder inside this checkout, whose files are one commit away from "
            "public, so move it out"
        )
    data = build_bundle(real)
    return StrategySource(read_bundle(data, hashlib.sha256(data).hexdigest()))


def reference_of(source: StrategySource) -> Reference:
    """The tracked reference files, with the rows a bundle adds."""
    return load_reference(source.reference, load_sessions())


def master_of(source: StrategySource) -> SecurityMaster:
    """The security master alone, so with no bundle no other file is read."""
    return load_master() if source.bundle is None else reference_of(source).master


def kept_with(source: StrategySource) -> str:
    """What stands above the figures of a bundle's strategy, or nothing."""
    return "" if source.bundle is None else _KEPT
