"""The fixtures that can pass 10 minutes move pytest's stack printout later, for #295.

pyproject.toml's `faulthandler_timeout` prints every thread's stack once a test
has run 10 minutes. On uv's CPython 3.12.13 for macOS arm64 that printout hung a
worker for good, so `printout_later` in `tests/support/printout.py` moves it to
21 minutes for the test that first asks for a run taking minutes, as that file
says.

1. The first two tests run pytest in a child process, with the printout at 1 to
   3 seconds and `LATER` at 2. The child's main thread only sleeps while a
   printout runs, and the child is killed after 60 seconds, so a printout that
   hangs fails this test rather than the run.
2. The third checks `LATER` against `SLOWEST`, `FIRST_ASKED`, pyproject.toml and
   ci.yml. It checks the arithmetic, and each figure names the run that measured
   it, so no test sees a run grow past its figure.
3. The fourth reads the two fixtures' source, so it sees only what is written in
   their own bodies and parameters, and a new fixture that takes minutes is
   added to `LONG` by hand.
4. The fifth reads every module under `tests/` for a test that asks for
   `replicated`, by a parameter, `getfixturevalue` or `usefixtures`, and the marks
   written on it, its class and its module. A mark that a hook or a plugin adds
   is not seen, and `tests/test_suite_split.py` refuses those hooks.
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
# Test 1's slowest measured setup, in seconds, on 2026-11-30 at #298's first head.
SLOWEST = 1_120.85
# The latest each CI job that builds a long fixture first asks for one, in seconds
# into the job's pytest step.
FIRST_ASKED = {
    # xdist's default `--loadscope-reorder` hands out the largest unit first, and the
    # replication group is the only unit with more than one test. So its first test
    # asks for `replicated` once the workers start, which took 16.5 seconds in run
    # 46400531834, and `every_session` is set up, which took 30 to 38 seconds in
    # #298's review.
    "test": 2 * 60,
    # The fourth test asks for `replicated`, after test 1's run and before the step
    # ends. The slowest step took about 660 seconds by GitHub's timestamps, with the
    # replication's run built, in run 46342192155, where pytest reported 654.70. The
    # job passes `-v`, so each run's log shows when each test ended. In run
    # 46408755603 the fourth test asked 287.6 seconds in, with the run restored.
    "replication": 12 * 60,
}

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
    assert printout.LATER > SLOWEST
    jobs = yaml.safe_load(CI.read_text(encoding="utf-8"))["jobs"]
    for name, asked in FIRST_ASKED.items():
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


def test_the_bounded_jobs_are_every_job_that_selects_a_test_asking_for_a_long_fixture() -> None:
    """A job that builds a long fixture with no bound would print its stack after its ceiling.

    `replicated` is a session fixture any test can ask for. `traded` is defined in,
    and asked for only by, `tests/test_replication.py`, whose tests each carry its
    module's marks. A fixture outside a test module that asks for `replicated`
    would reach tests this cannot see, so it fails here and is checked by hand.
    """
    selecting = set()
    for path in sorted((ROOT / "tests").rglob("*.py")):
        if path.name == "test_printout.py" or path == ROOT / "tests/support/replication.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        asking = [(node, held) for node, held in _functions(tree, _marks(tree.body)) if _asks(node)]
        if not path.name.startswith("test_"):
            assert not asking, f"{path.relative_to(ROOT)} asks for replicated outside a test"
            continue
        if path.name == "test_replication.py":
            asking.append((tree, _marks(tree.body)))
        for _, held in asking:
            for name, expression in split.expressions().items():
                if Expression.compile(expression).evaluate(lambda m, /, held=held, **_: m in held):
                    selecting.add(name)
    assert selecting == set(FIRST_ASKED), sorted(selecting)


def _functions(tree: ast.AST, held: set[str]) -> list[tuple[ast.FunctionDef, set[str]]]:
    """Each function under `tree`, with the marks on it, on its classes and on its module."""
    found = []
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.ClassDef):
            found += _functions(node, held | _decorated(node))
        elif isinstance(node, ast.FunctionDef):
            found.append((node, held | _decorated(node)))
    return found


def _asks(function: ast.FunctionDef) -> bool:
    """Whether a function takes `replicated`, or names it in a call, such as getfixturevalue."""
    if "replicated" in {a.arg for a in function.args.args}:
        return True
    return any(
        isinstance(n, ast.Call)
        and any(isinstance(a, ast.Constant) and a.value == "replicated" for a in n.args)
        for n in ast.walk(function)
    ) or any("replicated" in ast.unparse(d) for d in function.decorator_list)


def _decorated(node: ast.FunctionDef | ast.ClassDef) -> set[str]:
    """The registered markers a decorator names, a param's marks included."""
    text = " ".join(ast.unparse(d) for d in node.decorator_list)
    return {m for m in split.registered() if f"mark.{m}" in text}


def _marks(body: list[ast.stmt]) -> set[str]:
    """The registered markers a module's `pytestmark` names."""
    for node in body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets
        ):
            text = ast.unparse(node.value)
            return {m for m in split.registered() if f"mark.{m}" in text}
    return set()
