"""The fixtures that can pass 10 minutes move pytest's stack printout later, for #295.

pyproject.toml's `faulthandler_timeout` prints every thread's stack once a test
has run 10 minutes. On uv's CPython 3.12.13 for macOS arm64 that printout hung a
worker for good, so `printout_later` in `tests/support/printout.py` moves it to
21 minutes for the test that first asks for a run taking minutes, as that file
says.

1. The first two tests run pytest on tests of their own in a child process, with
   the printout at 1 to 3 seconds and `LATER` at 2. The child's main thread only sleeps while a
   printout runs, and the child is killed after 60 seconds, so a printout that
   hangs fails this test rather than the run.
2. The third checks `LATER` against `SLOWEST`, `LATEST_SETUP`, pyproject.toml
   and ci.yml. It checks the arithmetic, and each figure names the run that
   measured it, so no test sees a run grow past its figure.
3. The fourth reads the long fixtures' source, so it sees only what is written in
   their own bodies and parameters, and a new fixture that takes minutes is
   added to `LONG` by hand.
4. The fifth and sixth ask pytest which tests use a long fixture, by collecting
   in a child process, and which jobs' markers select them. The fifth runs a
   planted folder that holds each way a test can use one, and the sixth runs the
   suite. Both also find each `test`-job user outside the replication group.
5. The seventh and eighth read the source for a `getfixturevalue` call, which is
   made as a test runs and so is not collected. Each call must name a fixture in
   `AT_RUN_TIME`, by a literal.
6. The ninth checks pytest's own printout, the one no test moved, against
   `SLOWEST_RUN` and ci.yml, by the same arithmetic as the third. So it catches a
   changed setting, and like the third it sees no run grow past its figure.
"""

from __future__ import annotations

import ast
import itertools
import json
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
    "tests/test_replication_costs.py": ("traded_at_cost", "trade"),
}
# The fixtures a test may ask for with `getfixturevalue`, which each take seconds.
AT_RUN_TIME = {"emulator", "every_session"}
# The fixtures a long fixture may take as parameters, which pytest sets up before
# the body's first statement. Each takes seconds, unless the server refuses one of the
# two files `vintages` downloads. The waits between the tries of a file add up to 30
# seconds, so refusals that pass add a minute at most, which `LATEST_SETUP` leaves room
# for. A try takes 40 seconds when none of the server's four addresses answers, so
# four such tries of each file before one that works add 6 minutes and 20 seconds. That
# is still under the 10, but a hang later in the same job could then print too late.
QUICK = {"request", "tmp_path_factory", "vintages"}
# A job's time before its pytest step starts, for checkout and install, in seconds.
# On arm64 it took 13 seconds at most in the `test` job's first three runs, and 29 at most
# in the `replication` job's first six.
BEFORE_THE_STEP = 60
# Test 1's slowest measured setup, in seconds, on 2026-11-30 at #298's first head.
SLOWEST = 1_120.85
# The latest moment a test in each CI job that builds a long fixture sets one up,
# in seconds into the job's pytest step.
LATEST_SETUP = {
    # xdist's default `--loadscope-reorder` hands out the largest units first, one to each
    # worker. The replication group is the second largest, after the `later` group of
    # `tests/test_research_later.py`, so with two workers or more its first test
    # asks for `replicated` once the workers start, which took 32 seconds in each of the
    # job's first three arm64 runs, such as run 52394534028, and `every_session` is set up,
    # which took 30 to 38 seconds in #298's review. That holds while each test in this job
    # that uses a long fixture is in the replication group alone under `--dist loadgroup`,
    # which the sixth test checks, and while that group's first test asks for `replicated`,
    # which `tests/test_alpha_replication.py`'s first test does.
    "test": 2 * 60,
    # `test_the_units_are_the_replications` asks for `replicated`, and the job's last test,
    # in `tests/test_replication_costs.py`, asks for `traded_at_cost`, so the last ask is the
    # one to bound. The job passes `-v`, so each run's log shows when each test ended, which
    # is when the next one asked. On arm64 the last asked 655 seconds into the step on run
    # 52378682554, the first there, and 526 on run 52383707299. On x64, over the 25
    # successful runs before those, it asked 820 seconds in at most, on run 52327937152.
    # Over the first six arm64 runs it asked 390 to 655 seconds in, so the bound sits above
    # the slowest run on either.
    "replication": 15 * 60,
}
# The slowest of the first four arm64 runs of each job here, in seconds from the job's
# start: run 52394534028 for `test` and run 52394538306 for `slow-data`. A test that uses no
# long fixture can start as late as the end of such a run.
SLOWEST_RUN = {"test": 13.0 * 60, "slow-data": 3.5 * 60}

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
    for name, asked in LATEST_SETUP.items():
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


PROBE = """\
import json
import os


def pytest_collection_finish(session):
    found = []
    for item in session.items:
        defs = getattr(item, "_fixtureinfo", None)
        defs = defs.name2fixturedefs if defs else {}
        names = ("replicated", "traded", "traded_at_cost")
        if [n for n in names if defs.get(n) and defs[n][-1].func.__name__ == n]:
            marks = sorted({m.name for m in item.iter_markers()})
            groups = sorted(
                {str(m.args[0] if m.args else m.kwargs.get("name", "default"))
                 for m in item.iter_markers("xdist_group")}
            )
            found.append({"id": item.nodeid, "marks": marks, "groups": groups})
    with open(os.environ["LONG_FIXTURE_USERS"], "w", encoding="utf-8") as out:
        json.dump(found, out)
"""


def users(folder: Path, scratch: Path) -> dict[str, tuple[set[str], set[str]]]:
    """Each test pytest collects under `folder` that uses a long fixture, with its jobs and groups.

    pytest collects with no `-m`, and the probe reports each test whose fixtures,
    followed through every fixture they take, include one that `LONG` names as
    the fixture of that name, with every mark the test carries. Each job's `-m`
    expression from `tests/test_suite_split.py` then says which jobs run it. A
    collection error anywhere under `folder` fails it.
    """
    (scratch / "long_fixture_probe.py").write_text(PROBE, encoding="utf-8")
    found = scratch / "found.json"
    path = [str(scratch), str(ROOT), os.environ.get("PYTHONPATH", "")]
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(p for p in path if p),
        "LONG_FIXTURE_USERS": str(found),
    }
    env.pop("PYTEST_ADDOPTS", None)
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"]
        + ["-m", "", "-p", "long_fixture_probe"],
        cwd=folder,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert run.returncode == 0, run.stdout[-2000:] + run.stderr[-2000:]
    each = {}
    for user in json.loads(found.read_text(encoding="utf-8")):
        held = set(user["marks"])
        jobs = {
            name
            for name, expression in split.expressions().items()
            if Expression.compile(expression).evaluate(lambda m, /, held=held, **_: m in held)
        }
        each[user["id"]] = (jobs, set(user["groups"]))
    return each


PLANTED = {
    "conftest.py": """\
import pytest


@pytest.fixture(scope="session")
def replicated():
    return 1


@pytest.fixture
def traded():
    return 1


def pytest_itemcollected(item):
    if "test_hooked" in item.nodeid:
        item.add_marker(pytest.mark.slow_data)
""",
    "test_parameter.py": """\
import pytest

pytestmark = pytest.mark.slow_data


def test_x(replicated):
    pass
""",
    "test_module_usefixtures.py": """\
import pytest

pytestmark = [pytest.mark.aws, pytest.mark.usefixtures("replicated")]


def test_x():
    pass
""",
    "test_class_usefixtures.py": """\
import pytest


@pytest.mark.slow_data
@pytest.mark.usefixtures("replicated")
class TestX:
    def test_x(self):
        pass
""",
    "test_chain.py": """\
import pytest


@pytest.fixture
def days(replicated):
    return replicated


@pytest.mark.slow_data
def test_x(days):
    pass
""",
    "test_hooked.py": """\
def test_x(replicated):
    pass
""",
    "test_parametrized_name.py": """\
import pytest


@pytest.mark.slow_data
@pytest.mark.parametrize("traded", [1])
def test_x(traded):
    pass
""",
    "test_plain.py": """\
def test_x(traded):
    pass
""",
    "test_marked_replication.py": """\
import pytest

pytestmark = pytest.mark.replication


def test_x(traded):
    pass
""",
    "test_grouped.py": """\
import pytest

pytestmark = pytest.mark.xdist_group("replication")


def test_x(replicated):
    pass
""",
    "test_grouped_by_name.py": """\
import pytest

pytestmark = pytest.mark.xdist_group(name="replication")


def test_x(replicated):
    pass
""",
    "test_other_group.py": """\
import pytest

pytestmark = pytest.mark.xdist_group("other")


def test_x(replicated):
    pass
""",
    "test_two_groups.py": """\
import pytest

pytestmark = pytest.mark.xdist_group("replication")


@pytest.mark.xdist_group("other")
def test_x(replicated):
    pass
""",
    "test_unnamed_group.py": """\
import pytest

pytestmark = pytest.mark.xdist_group()


def test_x(replicated):
    pass
""",
}
# The jobs each planted module's test runs in, by module.
PLANTED_JOBS = {
    "test_parameter.py": {"slow-data"},
    "test_module_usefixtures.py": {"aws"},
    "test_class_usefixtures.py": {"slow-data"},
    "test_chain.py": {"slow-data"},
    "test_hooked.py": {"slow-data"},
    "test_plain.py": {"test"},
    "test_marked_replication.py": {"replication"},
    "test_grouped.py": {"test"},
    "test_grouped_by_name.py": {"test"},
    "test_other_group.py": {"test"},
    "test_two_groups.py": {"test"},
    "test_unnamed_group.py": {"test"},
}
# The xdist groups each planted module's test is in, where it is in one.
PLANTED_GROUPS = {
    "test_grouped.py": {"replication"},
    "test_grouped_by_name.py": {"replication"},
    "test_other_group.py": {"other"},
    "test_two_groups.py": {"other", "replication"},
    "test_unnamed_group.py": {"default"},
}
# The planted `test`-job users outside the replication group. xdist joins a test's
# group names into one unit, so a test in two groups is a unit of its own.
PLANTED_OUTSIDE = {
    "test_plain.py",
    "test_other_group.py",
    "test_two_groups.py",
    "test_unnamed_group.py",
}


def outside_the_group(found: dict[str, tuple[set[str], set[str]]]) -> set[str]:
    """Each `test`-job user of a long fixture that is not in the replication group alone.

    The `test` bound in `LATEST_SETUP` rests on xdist handing that group to a worker at
    the start, and a test in any other group, or in none, is a unit of its own that can
    start at any time in the step.
    """
    return {
        i for i, (jobs, groups) in found.items() if "test" in jobs and groups != {"replication"}
    }


def test_the_probe_finds_each_way_a_test_uses_a_long_fixture(tmp_path: Path) -> None:
    """A parameter, `usefixtures` on a module or a class, a fixture chain and a hook's mark.

    A parametrize argument that only shares `traded`'s name is not a use.
    """
    folder = tmp_path / "planted"
    folder.mkdir()
    (folder / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    for name, text in PLANTED.items():
        (folder / name).write_text(text, encoding="utf-8")
    found = {i.split("::")[0]: each for i, each in users(folder, tmp_path).items()}
    assert {name: jobs for name, (jobs, _) in found.items()} == PLANTED_JOBS, found
    assert {name: groups for name, (_, groups) in found.items() if groups} == PLANTED_GROUPS
    assert outside_the_group(found) == PLANTED_OUTSIDE


def test_the_bounded_jobs_are_every_job_that_selects_a_test_using_a_long_fixture(
    tmp_path: Path,
) -> None:
    """A job that builds a long fixture with no bound would print its stack after its ceiling."""
    found = users(ROOT, tmp_path)
    assert {i.split("::")[0] for i in found} >= {
        "tests/test_alpha_replication.py",
        "tests/test_replication.py",
        "tests/test_replication_costs.py",
    }, found
    assert set().union(*(jobs for jobs, _ in found.values())) == set(LATEST_SETUP), found
    outside = outside_the_group(found)
    assert not outside, f"set up outside the replication group in the test job: {outside}"
    # xdist keeps a group on one worker, and hands the largest units out first, only
    # under a scope's distribution, which `--dist loadgroup` asks for.
    (_, arguments, _) = split.jobs()["test"]
    assert "-n" in arguments, arguments
    assert ("--dist", "loadgroup") in itertools.pairwise(arguments), arguments


def asked_at_run_time(folder: Path) -> list[str]:
    """Each `getfixturevalue` call under `folder` that names no fixture in `AT_RUN_TIME`.

    A call must pass one positional literal, so a keyword, a variable or a fixture
    that takes a long one is refused along with a long fixture's own name.
    """
    refused = []
    for path in sorted(folder.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "getfixturevalue"
            ):
                continue
            (named,) = node.args or [None]
            if not (isinstance(named, ast.Constant) and named.value in AT_RUN_TIME):
                refused.append(f"{path.relative_to(folder)}:{node.lineno}")
    return refused


def test_each_fixture_asked_for_at_run_time_takes_seconds() -> None:
    """A `getfixturevalue` call is made as a test runs, so collection cannot see what it sets up."""
    assert asked_at_run_time(ROOT / "tests") == []


def test_a_run_time_ask_outside_the_quick_fixtures_is_refused(tmp_path: Path) -> None:
    (tmp_path / "test_asks.py").write_text(
        "LONG = 'replicated'\n\n\n"
        "def test_x(request):\n"
        "    request.getfixturevalue('replicated')\n"
        "    request.getfixturevalue(argname='every_session')\n"
        "    request.getfixturevalue(LONG)\n"
        "    request.getfixturevalue('days')\n"
        "    request.getfixturevalue('emulator')\n",
        encoding="utf-8",
    )
    assert asked_at_run_time(tmp_path) == [f"test_asks.py:{n}" for n in (5, 6, 7, 8)]


def test_a_hang_at_the_end_of_a_run_prints_before_the_job_ends() -> None:
    pytests = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["pytest"]
    timeout = pytests["ini_options"]["faulthandler_timeout"]
    assert timeout > 0, "a hung test prints no stack at all"
    jobs = yaml.safe_load(CI.read_text(encoding="utf-8"))["jobs"]
    # `replication`'s bound is in `LATEST_SETUP`, and pyproject.toml says why `aws` has none.
    assert set(SLOWEST_RUN) == set(split.jobs()) - {"replication", "aws"}
    for name, ran in SLOWEST_RUN.items():
        ceiling = jobs[name]["timeout-minutes"] * 60
        assert ran + timeout <= ceiling - 60, f"a hang in {name} prints {ran + timeout}s in"
