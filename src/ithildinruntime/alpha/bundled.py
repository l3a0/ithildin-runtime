"""The one place that runs the code of a model a strategy bundle carries.

`core.read_bundle` has read every model's syntax tree by the time a strategy reaches this
module, and `core/model_code.py` says what that refuses. This module compiles the text and
runs it, in the process that forecasts and in monitoring's replay of a forecast, and no other
module of the package may. `tests/support/import_rule.py` fails any that tries.

**It loads at each decision, and nothing at import.** Execution's process imports all of
`alpha` through `runtime/deployment.py`, so a load at import would run a bundle's code beside
the broker credential. `build_model` calls this module as it builds the model instead.

**A file's module is never in `sys.modules`**, so no other module can import it by name, and
two bundles in one process never share one. Its builtins leave out the ones `core` refuses,
and its imports reach only what `core` admits and the two modules `datetime` imports for itself,
so a name the syntax tree hid still fails here.

**Any error halts the strategy's stage**, naming the file and the error's type. Its message
stays out, because it can quote the code. A `Halt` the model raises as it is built, such as
one on its settings, keeps its own words, as one of the image's models does.
"""

from __future__ import annotations

import builtins
from collections.abc import Mapping, Sequence
from types import ModuleType
from typing import Any

from ithildinruntime.core import (
    STANDARD,
    WITHHELD_BUILTINS,
    AlphaModel,
    Halt,
    ModelCode,
    StrategyConfig,
)

__all__ = ["load_bundled"]

_CORE = "ithildinruntime.core"
# What `datetime` imports for itself as it writes or reads a date by a pattern. A model that
# writes either import is refused before it reaches this module.
_FOR_DATES = frozenset({"_strptime", "time"})


def load_bundled(strategy: StrategyConfig) -> AlphaModel:
    """The model `strategy`'s own bundle carries, compiled now and built from its settings."""
    code = strategy.code
    if code is None:
        raise ValueError(f"strategy {strategy.name} came from the image, which holds its model")
    try:
        made_by = _Loading(code).module(code.file).__dict__[code.name]
    except (Exception, SystemExit) as error:
        raise _failed(strategy, "load", error) from None
    try:
        model = made_by(strategy)
        if not callable(getattr(model, "forecast", None)):
            raise TypeError
    except Halt:
        raise
    except (Exception, SystemExit) as error:
        raise _failed(strategy, "build", error) from None
    return model


def _failed(strategy: StrategyConfig, step: str, error: BaseException) -> Halt:
    return Halt(
        f"strategy {strategy.name}'s model in the bundle's {strategy.code.file} "
        f"did not {step}: {type(error).__name__}"
    )


class _Loading:
    """One load of a bundle's model files, each run once and in the order they are imported."""

    def __init__(self, code: ModelCode) -> None:
        self._files = code.files
        self._made: dict[str, ModuleType] = {}
        held = {k: v for k, v in vars(builtins).items() if k not in WITHHELD_BUILTINS}
        self._builtins = held | {"__import__": self._import}

    def module(self, path: str) -> ModuleType:
        if path not in self._made:
            made = ModuleType(path.removesuffix(".py").replace("/", "."))
            made.__dict__["__builtins__"] = self._builtins
            # Held before it runs, so two files that import each other fail rather than recur.
            self._made[path] = made
            # The name is no path on this machine, so a traceback never reads a file for it.
            compiled = compile(self._files[path], f"<bundle {path}>", "exec", dont_inherit=True)
            exec(compiled, made.__dict__)
        return self._made[path]

    def _import(
        self,
        name: str,
        globals: Mapping[str, Any] | None = None,
        locals: Mapping[str, Any] | None = None,
        fromlist: Sequence[str] | None = (),
        level: int = 0,
    ) -> ModuleType:
        if level:
            return self.module(f"models/{name}.py")
        if name != _CORE and name not in STANDARD and name not in _FOR_DATES:
            raise ImportError
        return __import__(name, None, None, fromlist or ("",))
