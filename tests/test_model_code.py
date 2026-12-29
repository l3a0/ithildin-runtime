"""What a bundle's model may import and name, `core/model_code.py`, for #953."""

from __future__ import annotations

import ast
import inspect

import pytest

import ithildinruntime.core as core
from ithildinruntime.core import (
    STANDARD,
    WITHHELD_BUILTINS,
    model_code,
    run_time_import,
    why_refused,
)
from tests.support.bundles import ALPHA


@pytest.mark.parametrize("name", ["bollinger", "alternate"])
def test_each_public_model_passes(name: str) -> None:
    text = (ALPHA / f"{name}.py").read_text(encoding="utf-8")
    assert why_refused(text, {"bollinger", "alternate"}) is None


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("def", "is not Python this release parses, at line 1"),
        ("x = 1\0", "is not Python this release parses"),
        ("x = '\\d'", "is not Python this release parses"),
        ("(" * 5000, "is not Python this release parses"),
        ("import datetime", "imports a whole module"),
        ("import os.path as p", "imports a whole module"),
        ("from datetime import *", "imports every name"),
        ("from os import path", "imports a module no list"),
        ("from random import random", "imports a module no list"),
        ("from time import time", "imports a module no list"),
        ("from ithildinruntime.data import load_master", "imports a module no list"),
        ("from ithildinruntime.core.accounts import ACCOUNTS", "imports a module no list"),
        ("from ithildinruntime.core import strategy", "imports a whole module of core"),
        ("from ithildinruntime.core import load_strategies", "a name of core that reads a file"),
        ("from ithildinruntime.core import STRATEGIES", "a name of core that reads a file"),
        ("from typing import get_type_hints", "a name of a standard module that no list"),
        ("from decimal import getcontext", "a name of a standard module that no list"),
        ("from decimal import setcontext", "a name of a standard module that no list"),
        ("from decimal import DefaultContext", "a name of a standard module that no list"),
        ("from decimal import BasicContext", "a name of a standard module that no list"),
        ("from decimal import ExtendedContext", "a name of a standard module that no list"),
        (
            "def f(x):\n    with localcontext():\n        for i in x:\n            yield i",
            "pauses inside a `with` or a `try`",
        ),
        ("def f(x):\n    with localcontext():\n        yield from x", "pauses inside a `with`"),
        ("def f():\n    try:\n        yield 1\n    finally:\n        pass", "pauses inside"),
        ("def f():\n    try:\n        yield 1\n    except* A:\n        pass", "pauses inside"),
        ("async def f():\n    return 1", "defines a coroutine"),
        ("class A:\n    def __del__(self):\n        pass", "defines `__del__`"),
        # The parser gives up on these with an error of its own kind each.
        ("x = " + "-" * 100_000 + "1", "is not Python this release parses"),
        ("x" + ".a" * 50_000, "is not Python this release parses"),
        ("from datetime import sys", "a name of a standard module that no list"),
        ("from .other import x", "imports from no model file"),
        ("from . import beside", "imports from no model file"),
        ("from ..alpha import x", "imports from no model file"),
        ("from importlib import import_module", "by a name worked out as it runs"),
        ("import builtins", "by a name worked out as it runs"),
        ("exec('x')", "by a name worked out as it runs"),
        ("x = eval", "by a name worked out as it runs"),
        ("__import__('os')", "by a name worked out as it runs"),
        ("open('x')", "uses the builtin `open`"),
        ("getattr(x, 'y')", "uses the builtin `getattr`"),
        ("hash('x')", "uses the builtin `hash`"),
        ("x.__globals__", "names a double-underscore attribute"),
        ("x.__class__.__subclasses__()", "names a double-underscore attribute"),
        ("__file__", "names a double-underscore attribute"),
        ("from datetime import datetime\ndatetime.now()", "reads a clock, at line 2"),
        ("x.today()", "reads a clock"),
        ("f = x.utcnow", "reads a clock"),
        ("match x:\n    case C(now=y): pass", "reads a clock"),
        ("def f():\n    from os import path", "imports a module no list holds"),
    ],
)
def test_each_thing_a_model_may_not_do_is_refused(text: str, said: str) -> None:
    why = why_refused(text, {"beside"})
    assert why is not None and (said in why or said.replace(" holds", "") in why)


def test_a_model_may_import_core_another_file_of_its_bundle_and_the_listed_names() -> None:
    text = (
        "from __future__ import annotations\n"
        "from collections.abc import Mapping\n"
        "from decimal import Context, Decimal, localcontext\n"
        "from ithildinruntime.core import Snapshot, load_sessions\n"
        "from .beside import x\n"
        "class A:\n"
        "    def __init__(self) -> None:\n"
        "        self.at = max(1, 2)\n"
        "    def __len__(self) -> int:\n"
        "        return self.at\n"
        "    def each(self):\n"
        "        with localcontext():\n"
        "            at = self.at\n"
        "        yield at\n"
    )
    assert why_refused(text, {"beside"}) is None


def test_every_name_of_core_that_reads_a_file_is_refused() -> None:
    """A name whose function takes or gives a path, or opens one, is in the list, or reads the
    calendar, which a model may."""
    reads = set()
    for name in core.__all__:
        value = getattr(core, name)
        if type(value).__name__ in ("PosixPath", "WindowsPath"):
            reads.add(name)
        elif inspect.isfunction(value) or inspect.isclass(value):
            try:
                tree = ast.parse(inspect.getsource(value).lstrip())
            except (OSError, TypeError):
                continue
            named = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
            called = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
            if "Path" in named or called & {"read_bytes", "read_text", "glob", "iterdir"}:
                reads.add(name)
    assert reads, "the scan found core's readers"
    assert reads - model_code._CORE_READS <= {"load_sessions"}
    assert model_code._CORE_READS <= set(core.__all__)


def test_the_listed_modules_give_no_module_and_no_way_to_run_text() -> None:
    import importlib

    for module, names in STANDARD.items():
        held = importlib.import_module(module)
        for name in names:
            assert not inspect.ismodule(getattr(held, name)), (module, name)
        assert not names & WITHHELD_BUILTINS


def test_the_package_s_import_rule_is_this_one() -> None:
    """One rule, so the check of a bundle's model and of the package cannot part."""
    from tests.support import import_rule

    assert import_rule.run_time_import is run_time_import
    assert not {"IMPORTERS", "DYNAMIC", "BUILTINS"} & set(vars(import_rule))
