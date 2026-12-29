"""What a model's code may import and name, judged from its syntax tree.

A model a strategy bundle carries runs beside the platform's own code, and its decision
path's version covers the files of the bundle it imports and nothing it reaches another way.
So a bundle's model imports three things and nothing else.

1. **`core`'s names**, as `from ithildinruntime.core import Snapshot`. A submodule of `core`
   is refused, because it holds every name that module imported, `Path` among them. So is a
   name in `_CORE_READS`, each of which reads a file or names a folder of them.
2. **Another file of the bundle's models**, as `from .bands import width`.
3. **A name of a standard module in `STANDARD`**, which starts with the modules the two
   public models use. A module the list lacks waits for a release that adds it.

It writes each of them as `from <module> import <names>`, so no module is ever bound to a
name whose attributes this file would have to follow.

A model reads no clock and draws nothing at random, because a replay of its decision would
then differ. `random` is in no list above, and `_CLOCKS` holds the methods of `datetime` that
read the machine's clock. It uses none of `WITHHELD_BUILTINS`, which open a file, build code, or
reach a value by a name worked out as the code runs. `id` and `hash` are there because each
gives another number in another process. It reads no name with two leading and trailing
underscores but `_DUNDERS`, because the others lead from any function to its globals, though a
class of its own may define one, such as `__len__`. It takes
`localcontext` from `decimal` and none of the names that read or set the context of the thread,
because a thread outlives a decision and the next one would then round another way.
`alpha/stage.py` runs each model in a new context for the same reason. Python can also run a
model's code after its decision has ended, as it frees a function that paused part way or
calls a `__del__`, and no context holds that. A paused function then runs the end of each
`with` and `try` around its `yield`, so a model has no `yield` in either, and it defines no
`__del__`.

These mistakes pass here, so whoever reviews a bundle looks for them.

1. The order of a set, such as one of strings or dates, can differ from one process to the
   next, so a model that loops over one, or makes a list of one, may decide otherwise in a
   replay. `sorted` gives one order.
2. A value set on something the model imported from outside the bundle, such as an attribute
   of a class, is still there at the next decision. A model keeps its own values on `self`,
   which is made again each time.
3. `astimezone` and `timestamp` read a time that carries no zone in the machine's, and so does
   `fromtimestamp` where it is given none, so a machine set to another zone gives another
   answer. A model gives every time its zone as it makes it, and uses no `date.fromtimestamp`,
   which takes none.

**This holds an honest mistake, not an attack.** Whoever writes a bundle's model can move the
account's orders with it, so the owner's approval of the bundle is what guards the code. A
refusal here keeps a model from reading what its version does not cover.

`run_time_import` is the package's own rule on imports a reader cannot follow.
`tests/support/import_rule.py` calls it for every file of the package, so the rule lives here
once.
"""

from __future__ import annotations
import __future__

import ast
import collections.abc
import datetime
import decimal
import typing
import warnings
from collections.abc import Collection, Iterator
from pathlib import Path

__all__ = ["STANDARD", "WITHHELD_BUILTINS", "run_time_import", "why_refused"]

_CORE = "ithildinruntime.core"
# Modules that import by a string, refused anywhere in the package.
_IMPORTERS = frozenset({"importlib", "pkgutil", "runpy", "builtins"})
# Names that import by a string. `exec` and `eval` count only as the bare
# builtins, so a model's own `.eval()` passes.
_DYNAMIC = frozenset({"import_module", "__import__", "__builtins__"})
_BY_TEXT = frozenset({"exec", "eval"})

# Each standard module a bundle's model may import, with the names it may take from it.
# `decimal` states no `__all__`, and its five left out read or change the thread's own context.
# `typing`'s two left out evaluate a string as code.
STANDARD: dict[str, frozenset[str]] = {
    "__future__": frozenset(__future__.all_feature_names),
    "collections.abc": frozenset(collections.abc.__all__),
    "datetime": frozenset(datetime.__all__),
    "decimal": frozenset(name for name in dir(decimal) if not name.startswith("_"))
    - {"BasicContext", "DefaultContext", "ExtendedContext", "getcontext", "setcontext"},
    "typing": frozenset(typing.__all__) - {"ForwardRef", "get_type_hints"},
}
# The names of `core` that read a file or name a folder, other than the exchange calendar's.
# `tests/test_model_code.py` holds the list to what `core` exports.
_CORE_READS = frozenset(
    {
        "REGISTRATIONS",
        "STRATEGIES",
        "STRESS_MOVES",
        "RegistrationFiles",
        "StrategySource",
        "build_bundle",
        "decision_path_files",
        "decision_path_version",
        "drifted",
        "file_hashes",
        "image_models",
        "load_end",
        "load_records",
        "load_registration",
        "load_registrations",
        "load_strategies",
        "page_route_changes",
        "read_bundle",
        "read_records",
        "registration_names",
    }
)
_CLOCKS = frozenset({"now", "utcnow", "today"})
WITHHELD_BUILTINS = _BY_TEXT | {
    "breakpoint",
    "compile",
    "delattr",
    "getattr",
    "globals",
    "hash",
    "id",
    "input",
    "locals",
    "open",
    "setattr",
    "vars",
}

_DUNDERS = frozenset({"__all__", "__init__", "__name__", "__slots__"})

# What leaves a function part way, and what still runs when Python frees one left so.
_PAUSES = (ast.Yield, ast.YieldFrom)
_CLOSERS = (ast.With, ast.Try, ast.TryStar)


def run_time_import(node: ast.AST) -> bool:
    """Whether one node of a syntax tree imports, or runs text as code, as the code runs."""
    if isinstance(node, ast.Name):
        return node.id in _DYNAMIC | _BY_TEXT
    if isinstance(node, ast.Attribute):
        if node.attr in _DYNAMIC:
            return True
        return (
            node.attr == "modules" and isinstance(node.value, ast.Name) and node.value.id == "sys"
        )
    if isinstance(node, ast.ImportFrom):
        module = [] if node.level else [node.module or ""]
        if any(alias.name in _DYNAMIC | _BY_TEXT for alias in node.names):
            return True
    elif isinstance(node, ast.Import):
        module = [alias.name for alias in node.names]
    else:
        return False
    return any(name.split(".")[0] in _IMPORTERS for name in module)


def why_refused(text: str, beside: Collection[str]) -> str | None:
    """Why a bundle may not hold a model whose code is `text`, by its line, or `None`.

    `beside` holds the name of each model file of the bundle, without its `.py`. The answer
    names the rule and the line, and quotes none of the text.
    """
    try:
        with warnings.catch_warnings():
            # Python prints a line of the code beside a warning, so a warning refuses it.
            warnings.simplefilter("error")
            tree = ast.parse(text)
    except SyntaxError as error:
        return f"is not Python this release parses, at line {error.lineno or 0}"
    except (ValueError, RecursionError, MemoryError) as error:
        return f"is not Python this release parses: {type(error).__name__}"
    try:
        for node in ast.walk(tree):
            why = _refused(node, beside)
            if why is not None:
                return f"{why}, at line {getattr(node, 'lineno', 0)}"
    except RecursionError:
        return "is nested too deep to judge"
    return None


def _refused(node: ast.AST, beside: Collection[str]) -> str | None:
    if run_time_import(node):
        return "imports, or runs text as code, by a name worked out as it runs"
    if isinstance(node, ast.Import):
        return "imports a whole module, where a model writes `from <module> import <names>`"
    if isinstance(node, ast.ImportFrom):
        return _import_refused(node, beside)
    for name in _names(node):
        if name.startswith("__") and name.endswith("__") and name not in _DUNDERS:
            return "names a double-underscore attribute no model may use"
    if isinstance(node, ast.Name) and node.id in WITHHELD_BUILTINS:
        return f"uses the builtin `{node.id}`, which no model may use"
    if any(name in _CLOCKS for name in _attributes(node)):
        return "reads a clock"
    if isinstance(node, _CLOSERS) and any(isinstance(one, _PAUSES) for one in ast.walk(node)):
        return "pauses inside a `with` or a `try`, whose end can run after the decision"
    if isinstance(node, ast.FunctionDef) and node.name == "__del__":
        return "defines `__del__`, which Python can run after the decision"
    if isinstance(node, ast.AsyncFunctionDef):
        return "defines a coroutine, which no model may use"
    return None


def _import_refused(node: ast.ImportFrom, beside: Collection[str]) -> str | None:
    names = {alias.name for alias in node.names}
    if "*" in names:
        return "imports every name of a module, where a model names each one"
    if node.level:
        if node.level > 1 or node.module not in beside:
            return "imports from no model file of its bundle"
        return None
    if node.module == _CORE:
        if names & _CORE_READS:
            return "imports a name of core that reads a file"
        if names & _submodules():
            return "imports a whole module of core, where a model takes its names"
        return None
    if node.module not in STANDARD:
        return "imports a module no list of a model's modules holds"
    if names - STANDARD[node.module]:
        return "imports a name of a standard module that no list of a model's names holds"
    return None


def _submodules() -> set[str]:
    return {path.stem for path in Path(__file__).parent.glob("*.py")}


def _attributes(node: ast.AST) -> Iterator[str]:
    if isinstance(node, ast.Attribute):
        yield node.attr
    elif isinstance(node, ast.MatchClass):
        yield from node.kwd_attrs


def _names(node: ast.AST) -> Iterator[str]:
    if isinstance(node, ast.Name):
        yield node.id
    yield from _attributes(node)
