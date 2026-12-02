"""Every test runs in some CI job, and every job a pull request runs is required, for #289.

The suite is split by marker across ci.yml's jobs and publish.yml's `aws` job, which
runs its suite inside the test image. The `-m` in `addopts` deselects the marked tests
from a plain run, which is what the `test` job does, and each other job selects its own
marker with `-m`. A test falls out of every job when no job's
expression selects its markers, and nothing fails when that happens, because a
deselected test is not a failure. So this evaluates each job's expression, with
pytest's own parser, against every combination of the markers `pyproject.toml`
registers. A marker no expression names cannot deselect anything, so those
combinations are every case.

The same holds only while the jobs select by marker alone. So no job's pytest step,
and nothing in `addopts`, the rest of pytest's settings or a `conftest.py`, may name
a path, a `-k` expression, a deselection or an ignore, and no job may be allowed to
fail.

The `aws` job runs pytest inside the test image with `docker run`, so its options before
the image are held to a short list, and none may set a `PYTEST` variable. ci.yml's `image`
job runs pytest only with `--collect-only`, which runs no test. It and the `units` job run on
a pull request alone, and the ruleset requires both, the image's two jobs by their own names.

These checks read text, so they see only the forms they name: pyproject.toml's
pytest section, a second settings file at the root, the words in `DROPPING` in a
`conftest.py`, and the environment variables in `ENVIRONMENT` in a workflow. pytest
has other ways to drop a test, such as another collection hook, a hook that sets the
`-m` expression, a plugin registered in code or by an installed package, and
`pytest_plugins` in a test module, and these checks see none of them. So a change
that adds a pytest hook or loads a plugin anywhere is reviewed for it by hand.
"""

from __future__ import annotations

import itertools
import json
import re
import shlex
import subprocess
import tomllib
from pathlib import Path

import yaml

# pytest's own `-m` parser, so the check reads an expression as pytest does. It is a
# private module, so an upgrade past the pytest uv.lock pins may move it, which fails
# this file's collection loudly.
from _pytest.mark.expression import Expression

ROOT = Path(__file__).resolve().parents[1]
REPLICATION_CACHE = ".pytest_cache/d/replication"
CI = ROOT / ".github" / "workflows" / "ci.yml"
PUBLISH = ROOT / ".github" / "workflows" / "publish.yml"
# The image publish.yml's `aws` job runs pytest in, which image.yml builds.
TEST_IMAGE = "ithildin-runtime:test"
# The options that `docker run` may pass before that image, each with its value but
# `--rm`. Any other, such as `--entrypoint`, could run something other than pytest.
DOCKER_FLAGS = {"--rm"}
DOCKER_OPTIONS = {"--user", "--volume", "--workdir", "--env"}
RULESET = ROOT / ".github" / "rulesets" / "default.json"
# The arguments a job's pytest step may pass, other than `-m` and its expression.
ALLOWED = {"-n", "auto", "--dist", "loadgroup", "-v"}
# The same for `addopts`, and the only settings pytest's section may hold. The lists
# are strict on purpose: a new setting is added here once it is shown to leave no
# test out of every job.
ALLOWED_ADDOPTS = {"-ra", "--strict-markers"}
SETTINGS = {"testpaths", "pythonpath", "addopts", "markers", "faulthandler_timeout"}
SETTINGS_FILES = (
    "pytest.toml",
    ".pytest.toml",
    "pytest.ini",
    ".pytest.ini",
    "tox.ini",
    "setup.cfg",
)
# What a `conftest.py` would use to leave a test out of every job.
DROPPING = (
    "collect_ignore",
    "pytest_ignore_collect",
    "deselect",
    "pytest_collection_modifyitems",
    "pytest_plugins",
)
# The environment variables that add to pytest's arguments or plugins on every run.
ENVIRONMENT = ("PYTEST_ADDOPTS", "PYTEST_PLUGINS")


def _pytest_settings() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["pytest"][
        "ini_options"
    ]


def registered() -> list[str]:
    """The marker names pyproject.toml registers."""
    return [line.split(":")[0].strip() for line in _pytest_settings()["markers"]]


def selection(arguments: list[str]) -> str:
    """The `-m` expression a run with these arguments selects by, the last one winning."""
    expression = ""
    for before, argument in itertools.pairwise(arguments):
        if before == "-m":
            expression = argument
    return expression


def default() -> str:
    return selection(shlex.split(_pytest_settings()["addopts"]))


def pytest_arguments(run: str) -> list[str] | None:
    """The arguments a step's command passes pytest, or None where it runs no pytest.

    Two forms run it: `uv run pytest` on the runner, and `docker run` of the test image
    with `pytest` as its command, which publish.yml's `aws` job uses.
    """
    words = shlex.split(run)
    if words[:3] == ["uv", "run", "pytest"]:
        return words[3:]
    if words[:2] == ["docker", "run"] and TEST_IMAGE in words:
        at = words.index(TEST_IMAGE)
        options = iter(words[2:at])
        for option in options:
            if option in DOCKER_OPTIONS:
                value = next(options, None)
                assert value is not None, f"{option} takes a value: {run!r}"
                if option == "--env":
                    assert "PYTEST" not in value, f"the container sets {value}: {run!r}"
            else:
                assert option in DOCKER_FLAGS, f"docker run passes {option}: {run!r}"
        assert words[at + 1 : at + 2] == ["pytest"], f"the test image runs no pytest: {run!r}"
        return words[at + 2 :]
    assert "pytest" not in words, f"a step runs pytest in a form this does not read: {run!r}"
    return None


def jobs() -> dict[str, tuple[dict, list[str], Path]]:
    """Each job that runs pytest, with its definition, its pytest arguments and its file."""
    found = {}
    for workflow in (CI, PUBLISH):
        for name, job in yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"].items():
            for step in job.get("steps", []):
                arguments = pytest_arguments(step.get("run", ""))
                if arguments is not None:
                    assert name not in found, f"{name} runs pytest twice"
                    found[name] = (job, arguments, workflow)
    return found


def expressions() -> dict[str, str]:
    """Each job's selection, which is `addopts`'s where the job passes no `-m`."""
    return {name: selection(args) or default() for name, (_, args, _) in jobs().items()}


def test_the_jobs_are_the_ones_this_reads() -> None:
    assert expressions() == {
        "test": "not aws and not replication and not slow_data",
        "replication": "replication",
        "slow-data": "slow_data",
        "aws": "aws",
    }


def test_every_expression_names_registered_markers_alone() -> None:
    """`--strict-markers` refuses a test marked with a name pyproject.toml leaves out.

    So the registered names, and pytest's own marks, are every mark a test can carry,
    and an expression naming any other selects by a mark no test holds.
    """
    assert "--strict-markers" in shlex.split(_pytest_settings()["addopts"])
    for name, e in expressions().items():
        named = set(re.findall(r"[A-Za-z_]\w*", e)) - {"and", "or", "not"}
        assert named <= set(registered()), f"{name} selects by {sorted(named)}"


def test_every_combination_of_markers_runs_in_some_job() -> None:
    markers = registered()
    compiled = {name: Expression.compile(e) for name, e in expressions().items()}
    for n in range(len(markers) + 1):
        for held in itertools.combinations(markers, n):

            def marked(marker: str, /, held: tuple[str, ...] = held, **_: object) -> bool:
                return marker in held

            running = [name for name, e in compiled.items() if e.evaluate(marked)]
            assert running, f"a test marked {held or 'with nothing'} runs in no job"


def test_no_job_selects_by_anything_but_a_marker() -> None:
    for name, (_, args, _) in jobs().items():
        rest = without_selection(args)
        assert set(rest) <= ALLOWED, f"{name} passes {sorted(set(rest) - ALLOWED)}"


def without_selection(arguments: list[str]) -> list[str]:
    return [
        a for before, a in zip(["", *arguments], arguments, strict=False) if "-m" not in (a, before)
    ]


def test_nothing_but_the_markers_leaves_a_test_out() -> None:
    settings = _pytest_settings()
    assert set(settings) <= SETTINGS, f"pytest's settings add {sorted(set(settings) - SETTINGS)}"
    rest = without_selection(shlex.split(settings["addopts"]))
    assert set(rest) <= ALLOWED_ADDOPTS, f"addopts passes {sorted(set(rest) - ALLOWED_ADDOPTS)}"
    assert settings["testpaths"] == ["tests"]
    # pytest 9 reads the first four ahead of pyproject.toml. It reads the last two only
    # where pyproject.toml holds no section of its own, and they are refused all the
    # same, so pytest's settings stay in one file.
    for other in SETTINGS_FILES:
        assert not (ROOT / other).exists(), f"{other} would hold pytest's settings"
    for conftest in conftests():
        text = conftest.read_text(encoding="utf-8")
        assert not [d for d in DROPPING if d in text], f"{conftest} can leave a test out"
    folder = ROOT / ".github" / "workflows"
    for workflow in sorted([*folder.glob("*.yml"), *folder.glob("*.yaml")]):
        text = workflow.read_text(encoding="utf-8")
        assert not [e for e in ENVIRONMENT if e in text], f"{workflow.name} sets pytest's variables"


def conftests() -> list[Path]:
    """Every conftest.py git tracks or would track, leaving out what .gitignore lists."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--"]
        + ["conftest.py", "**/conftest.py"],
        cwd=ROOT,
        capture_output=True,
        check=True,
    ).stdout
    return sorted(ROOT / name for name in listed.decode().split("\0") if name)


def test_no_job_that_runs_pytest_may_fail() -> None:
    for name, (job, _, _) in jobs().items():
        assert "continue-on-error" not in job, f"{name} may fail and still pass"
        for step in job["steps"]:
            if pytest_arguments(step.get("run", "")) is not None:
                assert "continue-on-error" not in step, f"{name}'s pytest step may fail"


def test_each_job_saves_the_replications_run_under_its_own_key() -> None:
    """Two jobs saving under one key race, and the one that loses logs a failed save."""
    saving = set()
    for name, job in yaml.safe_load(CI.read_text(encoding="utf-8"))["jobs"].items():
        for step in job.get("steps", []):
            uses, given = step.get("uses", ""), step.get("with", {})
            if uses.startswith("actions/cache") and given.get("path") == REPLICATION_CACHE:
                assert "${{ github.job }}" in given["key"], f"{name}'s cache key"
                saving.add(name)
    assert saving == {"test", "replication"}


def test_every_job_a_pull_request_runs_is_required() -> None:
    """The ruleset names each check it requires, so a job left out merges red."""
    (rule,) = [
        r
        for r in json.loads(RULESET.read_text(encoding="utf-8"))["rules"]
        if r["type"] == "required_status_checks"
    ]
    required = {c["context"] for c in rule["parameters"]["required_status_checks"]}
    # Only `aws` is limited to a push to main, which publish.yml's trigger says.
    assert yaml.safe_load(PUBLISH.read_text(encoding="utf-8"))[True] == {
        "push": {"branches": ["main"]}
    }
    on_pulls = {
        name for name, (job, _, workflow) in jobs().items() if workflow == CI and "if" not in job
    }
    assert on_pulls == {"test", "replication", "slow-data"}
    assert on_pulls <= required
    # The jobs a push to main skips, because publish.yml builds and checks that commit's image.
    ci = yaml.safe_load(CI.read_text(encoding="utf-8"))["jobs"]
    pull_only = {name for name, job in ci.items() if job.get("if") == "github.event_name != 'push'"}
    assert pull_only == {"image", "units"}
    # A reusable workflow's jobs report as `<caller> / <job>`, and a check that a failed `needs`
    # skips reports as skipped, which passes, so each job of the image's build is required too.
    image = yaml.safe_load((ROOT / ".github" / "workflows" / "image.yml").read_text("utf-8"))
    assert {f"image / {job}" for job in image["jobs"]} | {"units"} <= required
