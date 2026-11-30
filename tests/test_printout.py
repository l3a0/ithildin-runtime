"""The fixtures that can pass 10 minutes turn pytest's stack printout off, for #295.

pyproject.toml's `faulthandler_timeout` prints every thread's stack once a test
has run 10 minutes. On uv's CPython 3.12.13 for macOS arm64 that printout hung a
worker for good, so `without_the_printout` in `tests/support/replication.py`
turns it off for the test that builds a run taking minutes. The first test here
holds what the call does. The second reads the two fixtures' source, so it sees
only a call written as their first statement, and a new fixture that takes
minutes is added to `LONG` by hand.
"""

from __future__ import annotations

import ast
import faulthandler
import time
from pathlib import Path

from tests.support.replication import without_the_printout

ROOT = Path(__file__).resolve().parents[1]
# Each fixture that can pass 10 minutes on a loaded machine, by the file that defines it.
LONG = {
    "tests/support/replication.py": "replicated",
    "tests/test_replication.py": "traded",
}


def test_no_stack_prints_once_the_printout_is_off(tmp_path: Path) -> None:
    with (tmp_path / "printout").open("w+") as file:
        faulthandler.dump_traceback_later(0.1, file=file)
        without_the_printout()
        time.sleep(1)
        file.seek(0)
        assert file.read() == ""


def test_each_long_fixture_turns_the_printout_off_first() -> None:
    for name, fixture in LONG.items():
        tree = ast.parse((ROOT / name).read_text(encoding="utf-8"))
        (found,) = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == fixture]
        body = found.body
        if ast.get_docstring(found) is not None:
            body = body[1:]
        first = body[0]
        assert (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Call)
            and isinstance(first.value.func, ast.Name)
            and first.value.func.id == "without_the_printout"
        ), f"{name}'s {fixture} does not turn the printout off first"
