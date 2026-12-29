"""Where a release finds its strategies: the image's own files, or one bundle's.

A release reads five things of its strategies: their settings, the hash of each settings file,
their models' code, their registrations and their stress records. `StrategySource` gives all
five from one place, so a process never takes one from the image and another from a bundle.
`runtime.deployment.what_runs` builds it, once in each process, and `runtime.given_bundle`
builds one for a research command.

A bundle's registrations and stress records are read beside the image's rather than in their
place, because an account's journal can name a sample, and its book hold a position, of a
strategy the image held before the bundle.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from .bundle import Bundle, strategies_named
from .halt import Halt
from .registration import REGISTRATIONS, RegistrationFiles
from .strategy import STRATEGIES, StrategyConfig, file_hashes, load_strategies
from .stress import STRESS_MOVES, StressRecords, read_records

__all__ = ["StrategySource"]


@dataclass(frozen=True)
class StrategySource:
    """The image's strategy files, or `bundle` where the deployment runs one."""

    bundle: Bundle | None = None
    folder: Path = STRATEGIES

    def strategies(self, names: Iterable[str]) -> tuple[StrategyConfig, ...]:
        """The settings of each strategy named, sorted by name, or a halt naming the file."""
        if self.bundle is not None:
            return strategies_named(self.bundle, names)
        return load_strategies(self.folder, names)

    def hashes(self, names: Iterable[str]) -> dict[str, str]:
        """The SHA-256 of each named strategy's file, whether or not it loads."""
        if self.bundle is not None:
            return {one.name: one.config_hash for one in strategies_named(self.bundle, names)}
        return file_hashes(self.folder, names)

    @property
    def registrations(self) -> RegistrationFiles:
        added = self.bundle.registrations if self.bundle is not None else {}
        return RegistrationFiles(REGISTRATIONS, added)

    @property
    def stress_moves(self) -> Path | StressRecords:
        """The image's file of stress records, or its records and the bundle's together."""
        if self.bundle is None:
            return STRESS_MOVES
        ours = read_records(STRESS_MOVES)
        return ours if isinstance(ours, Halt) else (*ours, *self.bundle.records)

    @property
    def reference(self) -> Mapping[str, str]:
        """The text of each CSV file the bundle adds rows to, by its path in the bundle."""
        return self.bundle.reference if self.bundle is not None else MappingProxyType({})
