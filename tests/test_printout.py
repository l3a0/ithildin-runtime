"""The fixtures that can pass 10 minutes move pytest's stack printout later, for #295.

pyproject.toml's `faulthandler_timeout` prints every thread's stack once a test
has run 10 minutes. On uv's CPython 3.12.13 for macOS arm64 that printout hung a
worker for good, so `printout_later` in `tests/support/printout.py` moves it to
21 minutes for the test that builds a run taking minutes, as that file says.

The first test runs pytest on three tests in a child process, with the printout
at 1 second and `LATER` at 2. The child's main thread only sleeps while a
printout runs, and the child is killed after 60 seconds, so a printout that
hangs fails this test rather than the run. The second reads the two fixtures'
source, so it sees only what is written in their own bodies and parameters, and
a new fixture that takes minutes is added to `LONG` by hand.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Each fixture that can pass 10 minutes on a loaded machine, by the file that
# defines it, with the call in its body that takes the minutes.
LONG = {
    "tests/support/replication.py": ("replicated", "read_or_build"),
    "tests/test_replication.py": ("traded", "trade"),
}
# The fixtures a long fixture may take as parameters, which pytest sets up before
# the body's first statement. Each takes seconds. `vintages` downloads the two
# series with a timeout of 30 seconds.
QUICK = {"request", "tmp_path_factory", "vintages"}

CHILD = """\
import time

from tests.support import printout

printout.LATER = 2


def test_slow_with_the_printout_later(request):
    printout.printout_later(request.config)
    time.sleep(1.5)


def test_slow_with_the_printout_on_time():
    time.sleep(1.5)


def test_hung_past_the_later_printout(request):
    printout.printout_later(request.config)
    time.sleep(2.5)
"""


def test_the_printout_fires_later_for_the_test_that_moved_it_and_on_time_for_the_next(
    tmp_path: Path,
) -> None:
    (tmp_path / "pytest.ini").write_text("[pytest]\nfaulthandler_timeout = 1\n", encoding="utf-8")
    (tmp_path / "test_child.py").write_text(CHILD, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    env.pop("PYTEST_ADDOPTS", None)
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_child.py"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    printed = run.stderr
    assert "in test_slow_with_the_printout_later" not in printed, printed
    assert "in test_slow_with_the_printout_on_time" in printed, printed
    assert "in test_hung_past_the_later_printout" in printed, printed
    assert printed.count("Timeout (0:00:01)!") == 1, printed
    assert printed.count("Timeout (0:00:02)!") == 1, printed


def test_each_long_fixture_moves_the_printout_before_its_slow_work() -> None:
    for name, (fixture, slow) in LONG.items():
        tree = ast.parse((ROOT / name).read_text(encoding="utf-8"))
        (found,) = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == fixture]
        taken = {a.arg for a in found.args.args}
        assert taken <= QUICK, f"{name}'s {fixture} sets up {sorted(taken - QUICK)} first"
        body = found.body[1:] if ast.get_docstring(found) is not None else found.body
        first = body[0]
        assert (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Call)
            and isinstance(first.value.func, ast.Name)
            and first.value.func.id == "printout_later"
        ), f"{name}'s {fixture} does not move the printout first"
        called = {
            n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", None)
            for statement in body[1:]
            for n in ast.walk(statement)
            if isinstance(n, ast.Call)
        }
        assert slow in called, f"{name}'s {fixture} no longer calls {slow} itself"
