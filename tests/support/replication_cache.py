"""The replication's decisions, kept on disk between test runs.

`replicated` in `tests/support/replication.py` runs the alpha stage at 1,461
decisions, which takes about two minutes on a laptop. Its result depends only on
the code that builds it and on the files that code reads, so a run whose code
and files are unchanged reads the result back instead.

The key is a SHA-256 over five things, so a change to any of them misses.

1. The bytes of every repository module the fixtures that build it import,
   following each import from `tests/conftest.py` and
   `tests/support/replication.py` through the package and the test helpers.
   An import inside a function counts, so does a package's `__init__.py`.
2. The bytes of every file in the package that is not Python, such as the
   sessions table and the strategy files, because the code reads them by path.
3. The bytes of `uv.lock`, which pins marketlake, pyarrow and every other
   library the run calls.
4. The bytes of each vintage the lake is built from.
5. Python's version, the operating system and the machine's architecture,
   and `FORMAT`, which moves when the file's layout does. Raising `FORMAT`
   makes every copy miss.

The walk finds every module the build reaches only because nothing it reaches
imports a module by a string. `tests/test_import_rule.py` refuses such an import
anywhere in the package. Nothing checks the test helpers the walk reaches, so
for them that rests on review.

The file sits under pytest's own cache folder, `.pytest_cache`, which
`.gitignore` lists, and `pytest --cache-clear` empties it. Its first line is the
SHA-256 of the rest, and the rest is the platform's canonical JSON. Any file
that is missing, cut short, altered or written for another key reads as no
file, and `cached` builds the result again. A write that fails leaves the
result unstored and warns. A cache never fails a test.
"""

from __future__ import annotations

import ast
import hashlib
import os
import platform
import sys
import warnings
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from ithildinruntime.core import Forecast, Signal
from ithildinruntime.core.codec import decode, encode

FORMAT = 1
CHECKOUT = Path(__file__).resolve().parents[2]
ROOTS = ("tests/conftest.py", "tests/support/replication.py")
PACKAGE = "src/ithildinruntime"
LOCK = "uv.lock"


@dataclass(frozen=True)
class Decision:
    """What the alpha stage stored at one decision."""

    day: date
    forecast: Forecast
    signals: tuple[Signal, ...]


@dataclass(frozen=True)
class Run:
    """Every decision of one run, under the key it was built for."""

    key: str
    decisions: tuple[Decision, ...]


def _module_file(checkout: Path, module: str) -> Path | None:
    """The file a repository module is read from, or None for one outside it."""
    parts = module.split(".")
    if parts[0] == "ithildinruntime":
        base = checkout / "src"
    elif parts[0] == "tests":
        base = checkout
    else:
        return None
    path = base.joinpath(*parts)
    if (path / "__init__.py").is_file():
        return path / "__init__.py"
    if path.with_suffix(".py").is_file():
        return path.with_suffix(".py")
    return None


def _module_name(checkout: Path, path: Path) -> str:
    src = checkout / "src"
    relative = path.relative_to(src if path.is_relative_to(src) else checkout)
    parts = list(relative.with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def imported(checkout: Path, roots: tuple[str, ...] = ROOTS) -> list[Path]:
    """Every repository module the roots import, at any depth, roots included, sorted."""
    found: dict[str, Path] = {}
    todo = [_module_name(checkout, checkout / root) for root in roots]
    while todo:
        module = todo.pop()
        if module in found or (path := _module_file(checkout, module)) is None:
            continue
        found[module] = path
        parts = module.split(".")
        # Importing a module runs each package above it first.
        todo.extend(".".join(parts[:n]) for n in range(1, len(parts)))
        package = module if path.name == "__init__.py" else module.rpartition(".")[0]
        for node in ast.walk(ast.parse(path.read_bytes(), str(path))):
            if isinstance(node, ast.Import):
                todo.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    above = package.split(".")[: len(package.split(".")) - node.level + 1]
                    base = ".".join([*above, *([node.module] if node.module else [])])
                else:
                    base = node.module or ""
                todo.append(base)
                # `from a import b` may name the module a.b rather than a name in a.
                todo.extend(f"{base}.{alias.name}" for alias in node.names)
    return sorted(found.values())


def inputs(checkout: Path, vintages: Path) -> list[Path]:
    """Every file the key reads, in the order it reads them."""
    package = checkout / PACKAGE
    data = sorted(
        p
        for p in package.rglob("*")
        if p.is_file() and p.suffix not in (".py", ".pyc") and "__pycache__" not in p.parts
    )
    return [*imported(checkout), *data, checkout / LOCK, *sorted(vintages.iterdir())]


def key(checkout: Path, vintages: Path) -> str:
    """The SHA-256 every input's name and bytes come to, with the format, Python and the machine."""
    machine = f"{sys.platform} {platform.machine()}"
    digest = hashlib.sha256(f"format {FORMAT}\npython {sys.version}\n{machine}\n".encode())
    for path in inputs(checkout, vintages):
        name = path.relative_to(vintages if path.is_relative_to(vintages) else checkout)
        each = hashlib.sha256(path.read_bytes()).hexdigest()
        digest.update(f"{name.as_posix()} {each}\n".encode())
    return digest.hexdigest()


def load(folder: Path, wanted: str) -> Run | None:
    """The run stored under `wanted`, or None where there is none it can trust."""
    try:
        head, _, body = (folder / f"{wanted}.json").read_bytes().partition(b"\n")
        if head.decode() != hashlib.sha256(body).hexdigest():
            return None
        run = decode(body, Run)
    except (OSError, ValueError):
        # A missing file, a cut, a flipped byte or bytes the codec refuses.
        return None
    return run if run.key == wanted else None


def store(folder: Path, run: Run) -> None:
    """Write the run under its key, replacing in one step, and remove every other key's file."""
    folder.mkdir(parents=True, exist_ok=True)
    body = encode(run)
    final = folder / f"{run.key}.json"
    partial = folder / f"{run.key}.{os.getpid()}.partial"
    partial.write_bytes(hashlib.sha256(body).hexdigest().encode() + b"\n" + body)
    os.replace(partial, final)
    for other in folder.iterdir():
        if other != final and other.suffix == ".json":
            other.unlink(missing_ok=True)


def cached(folder: Path | None, wanted: str, build: Callable[[], Run]) -> Run:
    """The run stored under `wanted`, or one `build` makes and this stores there.

    With no folder, as in a run without pytest's cache provider, it builds and
    stores nothing. A store that fails warns and still returns what was built.
    """
    if folder is not None and (run := load(folder, wanted)) is not None:
        return run
    run = build()
    if run.key != wanted:
        raise ValueError(f"built a run for key {run.key}, not {wanted}")
    if folder is not None:
        try:
            store(folder, run)
        except OSError as error:
            warnings.warn(
                f"the replication's run was not stored in {folder}: {error}",
                stacklevel=1,
            )
    return run


def read_or_build(provider: Any, vintages: Path, decide: Callable[[], Iterable[tuple]]) -> Run:
    """This checkout's run, under the key its inputs come to, from pytest's cache or `decide`.

    `provider` is pytest's `config.cache`, or None where the cache provider is not loaded.
    """
    wanted = key(CHECKOUT, vintages)
    folder = None
    if provider is not None:
        try:
            folder = provider.mkdir("replication")
        except OSError as error:
            warnings.warn(f"no folder for the replication's run: {error}", stacklevel=1)
    return cached(folder, wanted, lambda: Run(wanted, tuple(Decision(*d) for d in decide())))
