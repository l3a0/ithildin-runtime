"""Every test runs in some CI job, and every job a pull request runs is required, for #289.

The suite is split across ci.yml's jobs by marker. The `-m` in `addopts` deselects
the marked tests from a plain run, which is what the `test` job does, and each other
job selects its own marker with `-m`. A test falls out of every job when no job's
expression selects its markers, and nothing fails when that happens, because a
deselected test is not a failure. So this evaluates each job's expression, with
pytest's own parser, against every combination of the markers `pyproject.toml`
registers. A marker no expression names cannot deselect anything, so those
combinations are every case.

The same holds only while the jobs select by marker alone. So no job's pytest step,
and nothing in `addopts`, the rest of pytest's settings or a `conftest.py`, may name
a path, a `-k` expression, a deselection or an ignore, and no job may be allowed to
fail.
"""

from __future__ import annotations

import itertools
import json
import re
import shlex
import tomllib
from pathlib import Path

import yaml

# pytest's own `-m` parser, so the check reads an expression as pytest does. It is a
# private module, so an upgrade past the pytest uv.lock pins may move it, which fails
# this file's collection loudly.
from _pytest.mark.expression import Expression

ROOT = Path(__file__).resolve().parents[1]
CI = ROOT / ".github" / "workflows" / "ci.yml"
RULESET = ROOT / ".github" / "rulesets" / "default.json"
# The arguments a job's pytest step may pass, other than `-m` and its expression.
ALLOWED = {"-n", "auto", "--dist", "loadgroup", "-v"}
# The same for `addopts`, and the only settings pytest's section may hold. The lists
# are strict on purpose: a new setting is added here once it is shown to leave no
# test out of every job.
ALLOWED_ADDOPTS = {"-ra", "--strict-markers"}
SETTINGS = {"testpaths", "pythonpath", "addopts", "markers", "faulthandler_timeout"}
# What a `conftest.py` would use to leave a test out of every job.
DROPPING = ("collect_ignore", "pytest_ignore_collect", "deselect", "pytest_collection_modifyitems")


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


def jobs() -> dict[str, tuple[dict, list[str]]]:
    """Each ci.yml job that runs pytest, with its definition and its pytest arguments."""
    found = {}
    for name, job in yaml.safe_load(CI.read_text(encoding="utf-8"))["jobs"].items():
        for step in job["steps"]:
            words = shlex.split(step.get("run", ""))
            if words[:3] == ["uv", "run", "pytest"]:
                assert name not in found, f"{name} runs pytest twice"
                found[name] = (job, words[3:])
    return found


def expressions() -> dict[str, str]:
    """Each job's selection, which is `addopts`'s where the job passes no `-m`."""
    return {name: selection(args) or default() for name, (_, args) in jobs().items()}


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
    for name, (_, args) in jobs().items():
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
    # pytest reads its settings from the first of these it finds, ahead of pyproject.toml.
    for other in ("pytest.ini", ".pytest.ini", "tox.ini", "setup.cfg"):
        assert not (ROOT / other).exists(), f"{other} would hold pytest's settings"
    for conftest in conftests():
        text = conftest.read_text(encoding="utf-8")
        assert not [d for d in DROPPING if d in text], f"{conftest} can leave a test out"
    # An environment variable adds to addopts on every run that sees it.
    for workflow in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        text = workflow.read_text(encoding="utf-8")
        assert "PYTEST_ADDOPTS" not in text, f"{workflow.name} sets PYTEST_ADDOPTS"


def conftests() -> list[Path]:
    """Every conftest.py in the checkout, leaving out hidden folders such as .venv."""
    return sorted(
        p
        for p in ROOT.rglob("conftest.py")
        if not any(part.startswith(".") for part in p.relative_to(ROOT).parts)
    )


def test_no_job_that_runs_pytest_may_fail() -> None:
    for name, (job, _) in jobs().items():
        assert "continue-on-error" not in job, f"{name} may fail and still pass"
        for step in job["steps"]:
            if step.get("run", "").startswith("uv run pytest"):
                assert "continue-on-error" not in step, f"{name}'s pytest step may fail"


def test_every_job_a_pull_request_runs_is_required() -> None:
    """The ruleset names each check it requires, so a job left out merges red."""
    (rule,) = [
        r
        for r in json.loads(RULESET.read_text(encoding="utf-8"))["rules"]
        if r["type"] == "required_status_checks"
    ]
    required = {c["context"] for c in rule["parameters"]["required_status_checks"]}
    # Only `aws` is limited to a push to main, which its condition says.
    on_pulls = {name for name, (job, _) in jobs().items() if "if" not in job}
    assert on_pulls == {"test", "replication", "slow-data"}
    assert on_pulls <= required
