"""The version of a strategy's decision path, which stays fixed through its sample.

A decision path is a strategy's own code, parameters and configuration, the cost model,
and the function that works out its daily result, as docs/design.md's vocabulary says. A
change to it closes the strategy's sample, so a registration names the path's version and
`drifted` finds a registration whose path moved with no end declared beside it.
`tests/test_registration.py` runs `drifted` over the tracked files, so the pull request
that changes the path fails until it declares the sample's end.

The version is one SHA-256 over five parts, and a sixth for a strategy that reads its own
holdings.

1. **The strategy's settings as read**: its instruments and every section of its file,
   with the type of each value. A comment, blank line or order of keys changes nothing,
   where `StrategyConfig.config_hash` covers the file's bytes and changes with each.
2. **The model's code**: the file under `alpha` that holds the class `alpha/models.py`
   gives the strategy's `[alpha] model`, that class's name, and every file of the package
   that file imports, outside `core`. A strategy that came from a bundle takes that file and
   each one it imports from the bundle, and every other part below from the package.
3. **The cost model's code**: `cost/model.py`, followed the same way.
4. **What a cost comes to**: what `_NAMED` lists in `core/records.py`, whose
   `CostSchedule.estimate` does the arithmetic. The list holds the base class and the
   function that build every record in that file, so an edit to either changes the version
   too. No order depends on a cost, so a replay of a sample's orders would never show a
   change, though the sample's measures rest on it.
5. **How a daily result is worked out**: `core/results.py`, and what `_NAMED` lists in
   `core/exact.py`, the arithmetic it uses, and in `core/sessions.py`, which reads the
   calendar and says which session a fill counts in. A replay compares orders alone, so it
   can miss a change to any of them.
6. **How its own holdings are worked out**, for a strategy whose file sets `reads_holdings`
   and no other: `core/own_holdings.py`, which adds the entry prices and the opening times,
   and what `_HOLDINGS_NAMED` lists of the arithmetic it calls and of what a price and a
   share count declare. Which fills are the strategy's, in which order, is the journal's to
   say, in `journal/book.py`, and recover's stage hands them on. Both are outside the path.

Code is compared as Python parses it, with comments, docstrings and layout left out, so
nobody closes a sample by editing a comment. The rest of the platform is outside the path:
the rest of `core`, the stage that runs the model, and the function in `alpha/models.py` that
builds it. design.md keeps a sample open through such a change once a replay of its sessions
shows the strategy's orders unchanged, which `monitoring/release_replay.py` runs. A data file
a model opens, a module it loads by a name worked out as it runs, and the versions of Python
and of each library are outside too, and no model opens or loads one today.

Four things a daily result reads are outside as well. The calendar's own file is extended
for each new year, which should close no sample, so a correction to a past session's row is
not seen either. The shapes of a fill, a broker's record and a session do no arithmetic, and
a renamed field or a new kind of fill needs an edit to the code that reads it.
`core/halt.py` holds only the error a missing input raises. The most digits `core/codec.py`
allows decides when a sum halts, and never rounds one.

Two things follow from reading every setting. A smaller size or limit written in the
strategy's own file closes the sample, where one written in the owner's caps does not, so
a cut during a sample goes in the caps. And a strategy's decision times are the
deployment's and in no strategy file, so the version does not cover them.

`core` may import no other part of the package, and the supervisor and the `ithildin`
tool, which both need the version, may import neither `alpha` nor `cost`. So the files
are read as data and nothing is imported. `tests/test_registration.py` holds what this
module reads out of `alpha/models.py` to what that module gives the worker.
"""

from __future__ import annotations

import ast
import hashlib
import json
from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from .halt import Halt
from .registration import REGISTRATIONS, load_end, load_registrations
from .strategy import STRATEGIES, ModelCode, StrategyConfig, load_strategies

__all__ = ["decision_path_files", "decision_path_version", "drifted", "image_models"]

_PACKAGE = Path(__file__).parents[1]
_ROOT = "ithildinruntime"
_SHARED = f"{_ROOT}.core"
_MODELS = "alpha/models.py"
_COST = "cost/model.py"
_RESULT = "core/results.py"
# What a cost and a daily result are worked out with, by name, in files that hold much else.
_NAMED = {
    "core/exact.py": (
        "_DIGITS",
        "_TRAPS",
        "_exact",
        "exact_product",
        "exact_total",
        "finite",
        "worth",
    ),
    "core/records.py": (
        "CostKind",
        "CostSchedule",
        "CostSide",
        "CostTerm",
        "_Record",
        "_freeze",
    ),
    "core/sessions.py": (
        "SessionTable.between",
        "SessionTable.opened_by",
        "SessionTable.session",
        "_HEADER",
        "_RANGE",
        "_ROW",
        "load_sessions",
        "parse_sessions",
    ),
}
# What a strategy that reads its own holdings is handed, and what works it out, by name.
_HOLDINGS = "core/own_holdings.py"
_HOLDINGS_NAMED = {
    "core/exact.py": ("_rounding", "nearest", "rounded"),
    "core/records.py": ("Price", "Quantity"),
}
# What this module writes before the parts, so a later form never gives an earlier version.
_FORM = "decision path 1"
# Fields of a syntax tree that say where or how a thing was written and not what it does.
_LEFT_OUT = frozenset({"ctx", "kind", "type_comment", "type_ignores"})


def decision_path_version(strategy: StrategyConfig, package: Path = _PACKAGE) -> str:
    """The SHA-256 that names `strategy`'s decision path in the release `package` holds."""
    model, files = decision_path_files(strategy, package)
    parts = {
        "form": _FORM,
        "instruments": list(strategy.instruments),
        "settings": _settled(strategy.sections),
        "model": model,
        "code": {name: _node(_read(package, name, strategy.code)) for name in files},
        "named": {name: _named(package, name, wanted) for name, wanted in _NAMED.items()},
    }
    if strategy.reads_holdings:
        # Its own key, so the version of a strategy that asks for none stays as it was.
        parts["holdings"] = {
            name: _named(package, name, wanted) for name, wanted in _HOLDINGS_NAMED.items()
        }
    text = json.dumps(parts, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def decision_path_files(strategy: StrategyConfig, package: Path = _PACKAGE) -> tuple[str, list]:
    """The model's class name, and each file the version reads, in order.

    Each is a file of the package, or a model file of the bundle the strategy came from.
    """
    own = {_HOLDINGS} if strategy.reads_holdings else set()
    if strategy.code is not None:
        code = strategy.code
        shared = _followed(package, [_COST])
        return code.name, sorted({*_beside(code), *shared, _RESULT, *own})
    named = strategy.section("alpha").get("model")
    classes, imported = _models(package)
    if not isinstance(named, str) or named not in classes:
        raise Halt(f"strategy {strategy.name} names no model that {_MODELS} holds")
    name = classes[named]
    if name not in imported:
        raise Halt(f"{_MODELS} imports no {name}, so its code cannot be found")
    return name, sorted({*_followed(package, [imported[name], _COST]), _RESULT, *own})


def image_models(package: Path = _PACKAGE) -> frozenset[str]:
    """The name of every model `alpha/models.py` holds, which no bundle's model may take."""
    return frozenset(_models(package)[0])


def drifted(
    registrations: Path = REGISTRATIONS, strategies: Path = STRATEGIES, package: Path = _PACKAGE
) -> list[str]:
    """Each registration with no end beside it whose decision path is no longer the one it names."""
    found = []
    for registration in load_registrations(registrations):
        name = registration.name
        if load_end(registrations, registration) is not None:
            continue
        (strategy,) = load_strategies(strategies, [registration.strategy])
        version = decision_path_version(strategy, package)
        if version != registration.decision_path:
            found.append(
                f"registration {name} names the decision path {registration.decision_path}, and "
                f"strategy {registration.strategy}'s is {version}. Undo the change, or declare "
                f"the sample's end in {registrations.name}/{name}.end.toml"
            )
    return found


def _settled(value: object) -> object:
    """A setting as JSON, tagged with its type where two types would write one text."""
    if isinstance(value, Mapping):
        return {str(k): _settled(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_settled(v) for v in value]
    if isinstance(value, bool | str):
        return value
    if isinstance(value, int | Decimal | date | datetime):
        written = value.isoformat() if isinstance(value, date) else str(value)
        return {f"<{type(value).__name__}>": written}
    raise Halt(f"a strategy's setting is a {type(value).__name__}, which no version covers")


def _parsed(package: Path, name: str) -> ast.Module:
    try:
        return ast.parse((package / name).read_bytes())
    except (OSError, SyntaxError, ValueError) as error:
        raise Halt(f"the decision path's {name} cannot be read: {type(error).__name__}") from None


def _read(package: Path, name: str, code: ModelCode | None) -> ast.Module:
    """One file's syntax tree, from the strategy's bundle where it holds the file."""
    if code is None or name not in code.files:
        return _parsed(package, name)
    try:
        return ast.parse(code.files[name])
    except (SyntaxError, ValueError) as error:
        raise Halt(f"the decision path's {name} cannot be read: {type(error).__name__}") from None


def _beside(code: ModelCode) -> set[str]:
    """The bundle's file that holds the model's class, and every model file that one imports.

    `core.read_bundle` admits one form of import between two of them, `from .name import`.
    """
    found: set[str] = set()
    left = [code.file]
    while left:
        name = left.pop()
        if name in found:
            continue
        found.add(name)
        for node in ast.walk(_read(_PACKAGE, name, code)):
            if isinstance(node, ast.ImportFrom) and node.level:
                left.append(f"{name.rpartition('/')[0]}/{node.module}.py")
    return found


def _named(package: Path, name: str, wanted: tuple[str, ...]) -> object:
    """The code of each class, function, method and constant `wanted` of the file `name`."""
    held: dict[str, object] = {}
    for node in _parsed(package, name).body:
        if isinstance(node, ast.ClassDef | ast.FunctionDef):
            held[node.name] = node
        if isinstance(node, ast.ClassDef):
            methods = (one for one in node.body if isinstance(one, ast.FunctionDef))
            held |= {f"{node.name}.{method.name}": method for method in methods}
        if isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            held |= {one.id: node for one in targets if isinstance(one, ast.Name)}
    if lost := sorted(set(wanted) - set(held)):
        raise Halt(f"the decision path's {name} holds no {lost[0]}")
    return {one: _node(held[one]) for one in wanted}


def _node(value: object) -> object:
    """A syntax tree as JSON: each node's kind and its fields that are given.

    A field that is None or empty is left out, so a Python that adds one gives the same
    text. A string alone on a line is a docstring or a comment, and is left out.
    """
    if isinstance(value, ast.AST):
        fields = {
            name: _node(held)
            for name, held in ast.iter_fields(value)
            if name not in _LEFT_OUT and held is not None and held != []
        }
        return [type(value).__name__, fields]
    if isinstance(value, list):
        return [_node(v) for v in value if not _comment(v)]
    if isinstance(value, str):
        return value
    return f"<{type(value).__name__}> {value!r}"


def _comment(value: object) -> bool:
    return (
        isinstance(value, ast.Expr)
        and isinstance(value.value, ast.Constant)
        and isinstance(value.value.value, str)
    )


def _models(package: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Each model's name with its class in `alpha/models.py`, and each class with its file."""
    tree = _parsed(package, _MODELS)
    imported = {
        alias.asname or alias.name: _file(package, _MODELS, node)
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module
        for alias in node.names
    }
    for node in tree.body:
        target = node.target if isinstance(node, ast.AnnAssign) else None
        if isinstance(target, ast.Name) and target.id == "MODELS" and node.value is not None:
            table = next((n for n in ast.walk(node.value) if isinstance(n, ast.Dict)), None)
            if table is None:
                break
            pairs = list(zip(table.keys, table.values, strict=True))
            if all(isinstance(k, ast.Constant) and isinstance(v, ast.Name) for k, v in pairs):
                return {k.value: v.id for k, v in pairs}, imported  # type: ignore[union-attr]
    raise Halt(f"{_MODELS} holds no table of models this module can read")


def _followed(package: Path, names: list[str]) -> set[str]:
    """`names` and every file of the package they import, outside `core`."""
    found: set[str] = set()
    left = list(names)
    while left:
        name = left.pop()
        if name in found:
            continue
        found.add(name)
        for node in ast.walk(_parsed(package, name)):
            if isinstance(node, ast.Import):
                if any(a.name.split(".")[0] == _ROOT for a in node.names):
                    raise Halt(f"{name} imports a part of {_ROOT} by its whole path")
            elif isinstance(node, ast.ImportFrom) and _inside(name, node):
                left.append(_file(package, name, node))
    return found


def _module(name: str, node: ast.ImportFrom) -> str:
    """The full module path a `from` import in the file `name` reads."""
    if not node.level:
        return node.module or ""
    folders = [_ROOT, *name.split("/")[:-1]]
    kept = folders[: len(folders) - node.level + 1]
    return ".".join([*kept, *([node.module] if node.module else [])])


def _inside(name: str, node: ast.ImportFrom) -> bool:
    module = _module(name, node)
    if module == _SHARED or module.startswith(f"{_SHARED}."):
        return False
    return module == _ROOT or module.startswith(f"{_ROOT}.")


def _file(package: Path, name: str, node: ast.ImportFrom) -> str:
    """The file a `from` import reads, which is a module and never a package's `__init__`."""
    module = _module(name, node)
    found = "/".join(module.split(".")[1:]) + ".py"
    if not (package / found).is_file():
        raise Halt(f"{name} imports from {module}, which is no one file whose code can be read")
    return found
