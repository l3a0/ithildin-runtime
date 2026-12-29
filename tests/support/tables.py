"""The stage table of a deployment's own row, for tests that build a process by hand.

A process of an environment takes its table from `runtime.deployment.what_runs`, which reads a
strategy bundle where the environment has one. This reads the image's strategies alone.
"""

from __future__ import annotations

from pathlib import Path

from ithildinruntime import core
from ithildinruntime.runtime.deployment import Deployment, stage_table
from ithildinruntime.runtime.loop import Table

__all__ = ["deployment_table"]


def deployment_table(deployment: Deployment, folder: Path | None = None) -> Table:
    """The table of `deployment`'s schedules over `folder`'s files, the image's by default."""
    return stage_table(core.load_strategies(folder or core.STRATEGIES, list(deployment.strategies)))
