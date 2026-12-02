"""The shadow apply job's VM rollout, `infra/ci/vm_rollout.py`, against a stand-in AWS."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "vm_rollout", ROOT / "infra" / "ci" / "vm_rollout.py"
)
assert _SPEC is not None and _SPEC.loader is not None
rollout = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = rollout
_SPEC.loader.exec_module(rollout)

WORKFLOW = yaml.safe_load((ROOT / ".github" / "workflows" / "infra.yml").read_text())
JOB = WORKFLOW["jobs"]["apply-shadow"]


def plan(**changes: list[str]) -> dict:
    names = {"group": rollout.GROUP, "template": rollout.TEMPLATE, "queue": "module.routes.x"}
    return {
        "resource_changes": [
            {"address": names[k], "change": {"actions": v}} for k, v in changes.items()
        ]
    }


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"group": ["create"], "template": ["create"]}, "create"),
        ({"group": ["no-op"], "template": ["update"]}, "refresh"),
        ({"group": ["update"], "template": ["no-op"]}, "none"),
        ({"queue": ["create"]}, "none"),
        ({}, "none"),
    ],
)
def test_the_plan_alone_says_whether_a_refresh_starts(changes, expected) -> None:
    assert rollout.classify(plan(**changes)) == expected


@pytest.mark.parametrize("target", ["group", "template"])
@pytest.mark.parametrize("actions", [["delete"], ["delete", "create"], ["create", "delete"]])
def test_a_plan_that_deletes_or_replaces_the_vm_is_refused(target, actions) -> None:
    with pytest.raises(SystemExit, match="deletes or replaces"):
        rollout.classify(plan(**{target: actions}))


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class Aws:
    """Answers each call from a list of answers by its operation, and records the calls."""

    def __init__(self, answers: dict[str, list[dict]]) -> None:
        self.answers = answers
        self.calls: list[list[str]] = []

    def __call__(self, args) -> dict:
        self.calls.append(list(args))
        queue = self.answers[args[1]]
        return queue.pop(0) if len(queue) > 1 else queue[0]


def group_with(*states: tuple[str, str]) -> dict:
    instances = [{"LifecycleState": s, "HealthStatus": h} for s, h in states]
    return {"AutoScalingGroups": [{"Instances": instances}]}


def test_the_first_vm_counts_only_once_it_is_in_service() -> None:
    clock = Clock()
    aws = Aws(
        {
            "describe-auto-scaling-groups": [
                group_with(),
                group_with(("Pending:Wait", "Healthy")),
                group_with(("InService", "Healthy")),
            ]
        }
    )
    assert rollout.wait_create("g", 3900, aws, clock, clock.sleep) == 0
    assert clock.now == 2 * rollout.POLL


def test_a_first_vm_that_never_comes_up_fails_the_job_at_the_limit() -> None:
    clock = Clock()
    aws = Aws({"describe-auto-scaling-groups": [group_with(("Pending:Wait", "Healthy"))]})
    assert rollout.wait_create("g", 300, aws, clock, clock.sleep) == 1
    assert clock.now > 300


def refreshing(*statuses: str) -> Aws:
    return Aws(
        {
            "start-instance-refresh": [{"InstanceRefreshId": "r-1"}],
            "describe-instance-refreshes": [
                {"InstanceRefreshes": [{"Status": s}]} for s in statuses
            ],
        }
    )


def test_a_refresh_names_the_version_the_apply_made_and_rolls_back_on_its_own() -> None:
    clock = Clock()
    aws = refreshing("Pending", "InProgress", "Successful")
    assert rollout.refresh("g", "lt-1", "7", 3900, aws, clock, clock.sleep) == 0
    start = aws.calls[0]
    assert start[:2] == ["autoscaling", "start-instance-refresh"]
    desired = json.loads(start[start.index("--desired-configuration") + 1])
    assert desired == {"LaunchTemplate": {"LaunchTemplateId": "lt-1", "Version": "7"}}
    preferences = json.loads(start[start.index("--preferences") + 1])
    assert preferences == {
        "AutoRollback": True,
        "MinHealthyPercentage": 100,
        "MaxHealthyPercentage": 200,
    }


@pytest.mark.parametrize("status", ["RollbackSuccessful", "RollbackFailed", "Failed", "Cancelled"])
def test_a_refresh_that_does_not_succeed_fails_the_job(status) -> None:
    clock = Clock()
    assert (
        rollout.refresh(
            "g", "lt-1", "7", 3900, refreshing("InProgress", status), clock, clock.sleep
        )
        == 1
    )


def test_a_refresh_still_running_at_the_limit_fails_the_job() -> None:
    clock = Clock()
    assert rollout.refresh("g", "lt-1", "7", 300, refreshing("InProgress"), clock, clock.sleep) == 1


@pytest.mark.parametrize("version", ["$Latest", "$Default", ""])
def test_a_refresh_to_no_numbered_version_is_refused(version) -> None:
    with pytest.raises(SystemExit, match="no numbered template version"):
        rollout.refresh("g", "lt-1", version, 300, refreshing("Successful"))


# -- how the shadow apply job runs it ------------------------------------------------


def step(name: str) -> dict:
    found = [s for s in JOB["steps"] if s.get("name") == name]
    assert len(found) == 1, name
    return found[0]


def test_a_merge_that_changes_only_the_host_or_its_release_reaches_the_vm() -> None:
    # PyYAML reads the key `on` as true.
    paths = WORKFLOW[True]["push"]["paths"]
    assert "host/**" in paths
    assert ".ubuntu-version" in paths


def test_the_plan_is_read_before_the_apply_and_the_rollout_after() -> None:
    names = [s.get("name") for s in JOB["steps"]]
    read = names.index("Read what the plan does to the VM")
    assert names.index("Plan") < read < names.index("Apply") < names.index("Roll the VM out")
    assert "vm_rollout.py classify" in step("Read what the plan does to the VM")["run"]
    assert step("Roll the VM out")["if"] == "steps.vm.outputs.rollout != 'none'"


def test_the_job_outlasts_the_rollouts_wait() -> None:
    vm = (ROOT / "infra" / "shadow" / "vm.tf").read_text()
    hook = int(re.search(r"^\s*hook_timeout\s*=\s*(\d+)$", vm, re.MULTILINE).group(1))
    assert '"hook_timeout"] + 900' in step("Roll the VM out")["run"]
    assert JOB["timeout-minutes"] * 60 > hook + 900 + 30 * 60


def test_the_job_passes_the_host_commit_from_a_full_history() -> None:
    checkout = JOB["steps"][0]
    assert checkout["with"]["fetch-depth"] == 0
    assert (
        "git log -1 --format=%H -- host/" in step("Find the commit that last changed host/")["run"]
    )
    refuse = step("Refuse an empty secret")["run"]
    for name in ("SHADOW_PUSH_DESTINATION_ARN", "SHADOW_LAKE_BUCKET"):
        assert name in refuse
