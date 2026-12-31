"""The alpha worker's rows in the stage table and its handlers, which `runtime.entry` starts.

Each strategy has an alpha stage of its own, which reads data's result, so the
one worker runs a stage per strategy the table declares. The stage of a strategy
whose file sets `reads_holdings` reads recover's result too, for its own
holdings. The worker builds no adapter of its own, because the alpha stage reads
nothing but stored blobs, so the same code runs in every mode. It imports no
`data`, whose reader would load marketlake and pandas into this process.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace

from ithildinruntime.alpha import AlphaStage
from ithildinruntime.core import ALPHA_COMPONENT, RECOVER_STAGE, Storage, StrategyConfig

from .loop import Stage, Table
from .rows import strategy_rows

__all__ = ["alpha_handlers", "alpha_rows"]


def alpha_rows(strategies: Iterable[StrategyConfig]) -> tuple[Stage, ...]:
    """One deterministic row per strategy, each reading data's stage.

    The row of a strategy that reads its own holdings reads recover's stage too, so a table
    lists recover's row before these.
    """
    strategies = tuple(strategies)
    return tuple(
        replace(row, inputs=(*row.inputs, RECOVER_STAGE)) if one.reads_holdings else row
        for one, row in zip(strategies, strategy_rows(ALPHA_COMPONENT, strategies), strict=True)
    )


def alpha_handlers(
    *, storage: Storage, deployment: str, run: str, release: str, table: Table
) -> dict[str, AlphaStage]:
    """The alpha worker's handlers for the receive loop, one per strategy's alpha stage.

    Each reads its strategy's settings and configuration hash, and its own kind
    and inputs, from `table`.
    """
    made = {}
    for stage in table.stages_of(ALPHA_COMPONENT):
        data_stage, *more = stage.inputs
        made[stage.name] = AlphaStage(
            table.strategy(stage.strategy),
            storage,
            stage=stage.name,
            kind=stage.kind,
            data_stage=data_stage,
            recover_stage=more[0] if more else None,
            deployment=deployment,
            run=run,
            release=release,
            config_hashes=table.hashes_for(stage.name),
        )
    return made
