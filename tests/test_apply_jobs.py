"""Each apply of shadow and paper keeps its checks, and none waits for the time of day."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "infra.yml"

APPLIES = [
    ("apply-shadow", "infra/shadow", "shadow"),
    ("apply-paper", "infra/paper", "paper"),
    ("apply-paper-vm", "infra/paper/vm", "paper-vm"),
]


def _steps(job: str) -> list[dict]:
    return yaml.safe_load(WORKFLOW.read_text())["jobs"][job]["steps"]


def _one(steps: list[dict], name: str) -> dict:
    found = [s for s in steps if s.get("name") == name]
    assert len(found) == 1, f"the job has {len(found)} steps named {name!r}"
    return found[0]


def _flat(text: str) -> str:
    return " ".join(text.replace("\\\n", " ").split())


@pytest.mark.parametrize(("job", "root", "plan"), APPLIES)
def test_each_apply_job_checks_the_store_after_the_plan_and_before_the_apply(
    job, root, plan
) -> None:
    steps = _steps(job)
    names = [s.get("name") for s in steps]
    stores = "Refuse a plan that changes a protected store"
    assert names.index("Plan") < names.index(stores) < names.index("Apply")
    show = f'tofu -chdir={root} show -json "$RUNNER_TEMP/{plan}.tfplan"'
    step = _one(steps, stores)
    assert _flat(step["run"]) == f"{show} | python3 infra/ci/refuse_store_changes.py"
    assert "continue-on-error" not in step and "if" not in step
    assert "if" not in _one(steps, "Apply")
    # Another run can hold the state's lock, and an apply waits for it rather than failing.
    assert "-lock-timeout=5m" in _one(steps, "Apply")["run"].split()


def test_no_apply_waits_for_the_time_of_day() -> None:
    # Every job of every workflow, so a window check that came back on any apply fails.
    waiting = {
        (path.name, job)
        for path in WORKFLOW.parent.glob("*.yml")
        for job, held in yaml.safe_load(path.read_text())["jobs"].items()
        if any(
            mark in json.dumps(step)
            for step in held.get("steps", [])
            for mark in ("apply_window", "steps.window", "Wait for the next window")
        )
    }
    assert not waiting


@pytest.mark.parametrize("job", ["apply-shadow", "apply-paper"])
def test_shadows_and_papers_applies_refuse_a_broken_route(job) -> None:
    steps = _steps(job)
    names = [s.get("name") for s in steps]
    routes = "Refuse a plan that removes or disables a queue, rule, target or queue policy"
    assert names.index("Plan") < names.index(routes) < names.index("Apply")
    assert "if" not in _one(steps, routes) and "if" not in _one(steps, "Apply")


_STORES = "Refuse a plan that changes a protected store"
_ROUTES = "Refuse a plan that removes or disables a queue, rule, target or queue policy"
_ROLLOUT = [
    "Renew the credentials for the rollout",
    "Roll the VM out",
    "Renew the credentials for the rest of the rollout",
    "Finish rolling the VM out",
]


@pytest.mark.parametrize(
    ("job", "expected"),
    [
        (
            "apply-shadow",
            [
                "Refuse an empty secret",
                "Refuse a re-run that is not main's head",
                "Initialise",
                "Write the confinement floor",
                "Find the commit that last changed shadow's host files",
                "Plan",
                "Summarise the plan",
                _ROUTES,
                _STORES,
                "Read what the plan does to the VM",
                "Apply",
                *_ROLLOUT,
            ],
        ),
        (
            "apply-paper",
            [
                "Refuse an empty secret",
                "Refuse a re-run that is not main's head",
                "Initialise",
                "Write the confinement floor",
                "Plan",
                "Summarise the plan",
                _ROUTES,
                _STORES,
                "Apply",
            ],
        ),
        (
            "apply-paper-vm",
            [
                "Refuse a commit that is not main's head",
                "Refuse an empty secret",
                "Initialise",
                "Find the commit that last changed paper's host files",
                "Plan",
                "Summarise the plan",
                _STORES,
                "Read what the plan does to the VM",
                "Apply",
                *_ROLLOUT,
            ],
        ),
    ],
)
def test_an_apply_job_runs_these_steps_alone_and_a_refusal_ends_it(job, expected) -> None:
    """A step added between the plan's checks and its apply could plan again unchecked."""
    held = yaml.safe_load(WORKFLOW.read_text())["jobs"][job]
    assert "continue-on-error" not in held and "defaults" not in held
    steps = held["steps"]
    assert [s["name"] for s in steps if "name" in s] == expected
    assert all(set(s) == {"uses", "with"} for s in steps if "name" not in s)
    for name in {_ROUTES, _STORES, "Apply"} & set(expected):
        # No shell of its own, condition or `continue-on-error` can let a refused plan through.
        assert set(_one(steps, name)) == {"name", "run"}
