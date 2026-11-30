"""The fixtures that can pass 10 minutes move pytest's stack printout later, for #295.

pyproject.toml's `faulthandler_timeout` prints every thread's stack once a test
has run 10 minutes. On uv's CPython 3.12.13 for macOS arm64 that printout hung a
worker for good, so `printout_later` in `tests/support/printout.py` moves it to
21 minutes for the test that first asks for a run taking minutes, as that file
says.

The first two tests run pytest in a child process, with the printout at 1 to 3
seconds and `LATER` at 2. The child's main thread only sleeps while a printout
runs, and the child is killed after 60 seconds, so a printout that hangs fails
this test rather than the run. The third checks `LATER` against what it rests
on. The fourth reads the two fixtures' source, so it sees only what is written
in their own bodies and parameters, and a new fixture that takes minutes is
added to `LONG` by hand.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from _pytest.mark.expression import Expression

from tests import test_suite_split as split
from tests.support import printout

ROOT = Path(__file__).resolve().parents[1]
CI = ROOT / ".github" / "workflows" / "ci.yml"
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
# A job's time before its pytest step starts, for checkout and install, in seconds.
# It took 8 and 11 seconds in the `replication` and `test` jobs of run 46397025010.
BEFORE_THE_STEP = 60

MOVED = """\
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

ONE = """\
import time

from tests.support import printout

printout.LATER = 2


def test_one(request):
    printout.printout_later(request.config)
    time.sleep({sleep})
"""


def child(folder: Path, settings: str, test: str, *options: str) -> subprocess.CompletedProcess:
    """pytest run on one test file in `folder`, with these settings, apart from this run."""
    (folder / "pytest.ini").write_text(f"[pytest]\n{settings}", encoding="utf-8")
    (folder / "test_child.py").write_text(test, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    env.pop("PYTEST_ADDOPTS", None)
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *options, "test_child.py"],
        cwd=folder,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_the_printout_fires_later_for_the_test_that_moved_it_and_on_time_for_the_next(
    tmp_path: Path,
) -> None:
    run = child(tmp_path, "faulthandler_timeout = 1\n", MOVED)
    assert run.returncode == 0, run.stdout + run.stderr
    printed = run.stderr
    assert "in test_slow_with_the_printout_later" not in printed, printed
    assert "in test_slow_with_the_printout_on_time" in printed, printed
    assert "in test_hung_past_the_later_printout" in printed, printed
    assert printed.count("Timeout (0:00:01)!") == 1, printed
    assert printed.count("Timeout (0:00:02)!") == 1, printed


@pytest.mark.parametrize(
    ("settings", "options", "sleep", "printed", "passes"),
    [
        pytest.param("faulthandler_timeout = 0\n", (), 2.5, None, True, id="printout off"),
        pytest.param(
            "faulthandler_timeout = 1\n",
            ("-p", "no:faulthandler"),
            2.5,
            None,
            True,
            id="plugin off",
        ),
        pytest.param(
            "faulthandler_timeout = 3\n", (), 3.5, "Timeout (0:00:03)!", True, id="pytest's later"
        ),
        pytest.param(
            "faulthandler_timeout = 1\nfaulthandler_exit_on_timeout = true\n",
            (),
            3.5,
            "Timeout (0:00:02)!",
            False,
            id="exit on timeout",
        ),
    ],
)
def test_the_moved_printout_keeps_pytests_settings(
    tmp_path: Path,
    settings: str,
    options: tuple[str, ...],
    sleep: float,
    printed: str | None,
    passes: bool,
) -> None:
    run = child(tmp_path, settings, ONE.format(sleep=sleep), *options)
    assert (run.returncode == 0) is passes, run.stdout + run.stderr
    found = [line for line in run.stderr.splitlines() if line.startswith("Timeout (")]
    assert found == ([printed] if printed else []), run.stderr


def test_the_later_printout_fits_between_test_1s_setup_and_each_jobs_ceiling() -> None:
    pytests = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["pytest"]
    assert printout.LATER > pytests["ini_options"]["faulthandler_timeout"]
    assert printout.LATER > printout.SLOWEST
    jobs = yaml.safe_load(CI.read_text(encoding="utf-8"))["jobs"]
    for name, asked in printout.FIRST_ASKED.items():
        ceiling = jobs[name]["timeout-minutes"] * 60
        fires = BEFORE_THE_STEP + asked + printout.LATER
        assert fires <= ceiling - 60, f"a hang in {name} prints {fires}s in, ceiling {ceiling}s"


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


def test_the_bounded_jobs_are_every_job_that_selects_a_module_reading_a_long_fixture() -> None:
    """A job that builds a long fixture with no bound would print its stack after its ceiling.

    Each module that reads `replicated` or `traded` is selected by its markers, which
    `tests/test_suite_split.py` maps to each job's `-m` expression. `replicated` is a
    session fixture any module can take, and `traded` is defined in, and read only by,
    `tests/test_replication.py`.
    """
    reading = {
        path
        for path in (ROOT / "tests").glob("test_*.py")
        if "replicated" in {a.arg for f in _functions(path) for a in f.args.args}
    } | {ROOT / "tests" / "test_replication.py"}
    assert reading, "no module reads a long fixture"
    selecting = set()
    for path in reading:
        held = _marks(path)
        for name, expression in split.expressions().items():
            if Expression.compile(expression).evaluate(lambda m, /, held=held, **_: m in held):
                selecting.add(name)
    assert selecting == set(printout.FIRST_ASKED), sorted(selecting)


def _functions(path: Path) -> list[ast.FunctionDef]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]


def _marks(path: Path) -> set[str]:
    """The registered markers a module's `pytestmark` names."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets
        ):
            text = ast.unparse(node.value)
            return {m for m in split.registered() if f"mark.{m}" in text}
    return set()
