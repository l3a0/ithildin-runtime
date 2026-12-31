"""The alpha stage: read data's snapshot, then store the strategy's forecast and its signals.

Each strategy has an alpha stage of its own, named `alpha/<strategy>`, so one
strategy's settings and configuration hash are all its blobs' headers name.
The stage is deterministic: its bytes come from the files it reads, by key and
SHA-256, the release and the strategy's file. It reads no clock and no mode. The
only part of the account it reads is the strategy's own holdings, and only where
the strategy's file sets `reads_holdings`.

Its handler does three things, in order.

1. **It reads data's result and the snapshot it lists**, through
   `core.StageDecision`. A result that holds a halt is passed on, as
   docs/design.md's `### Rule 7: a halt is passed on` says, naming data's
   result as its cause, before the strategy's section is read. Where the file
   sets `reads_holdings`, it then reads the strategy's part of recover's
   `holdings.json`. A file that is missing, cannot be read or leaves the
   strategy out halts, because none of them says the strategy is flat.
2. **It builds the model and asks it for the forecasts.** A halt from either,
   a model whose `forecast` does not take what the stage hands it, or a
   forecast that names another strategy, becomes the stage's own halt,
   whose `cause` is empty because nothing upstream halted.
3. **It stores the forecasts and then the signals, then returns the result**,
   which lists both in that order and which the loop stores last. A crash
   between the two writes stores the same bytes again.

A halt at any of the three becomes the stage's result, whose header names
each blob read and accepted by then.

The entry point hands in the stage's name, its kind and the stages it reads, as
the stage table declares them.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from decimal import Context, localcontext
from typing import Protocol

from ithildinruntime.core import (
    FORECAST_OUTPUT,
    HOLDINGS_OUTPUT,
    SIGNALS_OUTPUT,
    DecisionResult,
    Forecast,
    ForecastSet,
    Halt,
    Holdings,
    HoldingsRead,
    Signal,
    Snapshot,
    StageDecision,
    StageKind,
    StageRun,
    Storage,
    StrategyConfig,
)

from .models import build_model

__all__ = ["AlphaStage"]

# The format of both files and of the stage's result header.
_FORMAT = 1


class _Item(Protocol):
    """The receive loop's item, of which alpha reads only the decision time."""

    decision_at: datetime


class AlphaStage:
    """The handler the receive loop calls for one strategy's alpha stage."""

    def __init__(
        self,
        strategy: StrategyConfig,
        storage: Storage,
        *,
        stage: str,
        kind: StageKind,
        data_stage: str,
        recover_stage: str | None,
        deployment: str,
        run: str,
        release: str,
        config_hashes: Mapping[str, str],
    ) -> None:
        if strategy.reads_holdings != (recover_stage is not None):
            raise ValueError(
                f"stage {stage} reads recover's result only where strategy {strategy.name}'s file "
                "sets reads_holdings"
            )
        self._strategy = strategy
        self._stage = stage
        self._data_stage = data_stage
        self._recover_stage = recover_stage
        self._run = StageRun(
            storage,
            format=_FORMAT,
            stage=stage,
            kind=kind,
            deployment=deployment,
            run=run,
            release=release,
            config_hashes=config_hashes,
        )

    def __call__(self, item: _Item, report: Callable[[], None]) -> DecisionResult:
        decision = self._run.decision(item.decision_at, report)
        try:
            snapshot = decision.snapshot(self._data_stage)
            holdings = self._holdings(decision)
            made = self._made(snapshot, holdings)
            forecast = decision.put(FORECAST_OUTPUT, Forecast, made.forecasts)
            signals = decision.put(SIGNALS_OUTPUT, Signal, made.signals)
        except Halt as halt:
            return decision.halted(halt)
        return decision.done(forecast, signals)

    def _holdings(self, decision: StageDecision) -> Holdings | None:
        """The strategy's own holdings as recover stored them, or `None` where it asks for none."""
        if self._recover_stage is None:
            return None
        name = self._strategy.name
        read = decision.entry(self._recover_stage, HOLDINGS_OUTPUT, HoldingsRead)
        found = read.by_strategy.get(name)
        if found is None or found.strategy != name:
            raise Halt(
                f"{self._recover_stage} stored a {HOLDINGS_OUTPUT} file with no holdings of "
                f"strategy {name}, which says nothing of what it holds"
            )
        return found

    def _made(self, snapshot: Snapshot, holdings: Holdings | None) -> ForecastSet:
        # The model is built at each decision, so it keeps nothing from the one
        # before, and a section it refuses halts this strategy's stage alone. It runs in a
        # new decimal context, so a precision or a flag it leaves changed reaches no later one.
        with localcontext(Context()):
            handed = (snapshot,) if holdings is None else (snapshot, holdings)
            made = build_model(self._strategy).forecast(*handed)
        for forecast in made.forecasts:
            if forecast.strategy != self._strategy.name:
                raise Halt(
                    f"stage {self._stage} made a forecast of strategy {forecast.strategy}, and "
                    f"forecasts strategy {self._strategy.name}"
                )
        return made
