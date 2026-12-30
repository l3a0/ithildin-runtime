"""Each model's name, as a strategy's `[alpha]` section writes it, and its class.

A new model adds a file and one line here, and changes no shared code. A strategy that came from
a strategy bundle carries its model's code, which `alpha/bundled.py` runs in place of this table.

A model's `forecast` takes the snapshot, and the strategy's own holdings after it where the
strategy's file sets `reads_holdings`. A model whose `forecast` declares anything else halts
as it is built, an optional argument included. So one that takes holdings halts where its file
does not ask for them, and never runs as if it held nothing.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping
from types import MappingProxyType

from ithildinruntime.core import AlphaModel, Halt, HoldingsModel, StrategyConfig

from .alternate import Alternate
from .bollinger import SECTION, BollingerSpread
from .bundled import load_bundled

__all__ = ["MODELS", "build_model"]

# The kinds of a parameter that takes one argument, and always the one at its place.
_PLAIN = frozenset((inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD))

MODELS: Mapping[str, Callable[[StrategyConfig], AlphaModel | HoldingsModel]] = MappingProxyType(
    {"alternate": Alternate, "bollinger_spread": BollingerSpread}
)


def build_model(strategy: StrategyConfig) -> AlphaModel | HoldingsModel:
    """The model a strategy's section names, halting on a section that names none.

    It halts too on a model whose `forecast` does not take exactly what the stage hands it.
    """
    model = _built(strategy)
    wanted = 2 if strategy.reads_holdings else 1
    try:
        # What the call itself takes, rather than what a function it wraps does.
        takes = list(inspect.signature(model.forecast, follow_wrapped=False).parameters.values())
    except (TypeError, ValueError):
        takes = []
    if len(takes) != wanted or any(one.kind not in _PLAIN or not _bare(one) for one in takes):
        handed = "the snapshot and its holdings" if strategy.reads_holdings else "the snapshot"
        raise Halt(
            f"strategy {strategy.name}'s model takes other arguments than {handed} in its "
            f"forecast, which is all its configuration {strategy.source} has it handed"
        )
    return model


def _bare(one: inspect.Parameter) -> bool:
    return one.default is inspect.Parameter.empty


def _built(strategy: StrategyConfig) -> AlphaModel | HoldingsModel:
    if strategy.code is not None:
        return load_bundled(strategy)
    name = strategy.section(SECTION).get("model")
    made = MODELS.get(name) if isinstance(name, str) else None
    if made is None:
        stated = "states no model" if name is None else f"names the model {name!r}"
        raise Halt(
            f"strategy {strategy.name}'s configuration {strategy.source} has an [{SECTION}] "
            f"section that {stated}, and the models are {', '.join(sorted(MODELS))}"
        )
    return made(strategy)
