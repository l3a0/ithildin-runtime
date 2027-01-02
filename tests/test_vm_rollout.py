"""The shadow apply job's VM rollout, `infra/ci/vm_rollout.py`, against a stand-in AWS."""

from __future__ import annotations

import importlib.util
import io
import json
import re
import subprocess
import sys
import tomllib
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


def plan(before: int | None = None, **changes: list[str]) -> dict:
    names = {"group": rollout.GROUP, "template": rollout.TEMPLATE, "queue": "module.routes.x"}
    rows = []
    for k, v in changes.items():
        change: dict = {"actions": v}
        if k == "template" and before is not None:
            change["before"] = {"latest_version": before}
        if k == "group" and "create" in v:
            change["after"] = {"max_size": 2}
        rows.append({"address": names[k], "change": change})
    return {"resource_changes": rows}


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
def test_the_plan_says_what_the_apply_does_to_the_vm(changes, expected) -> None:
    assert rollout.classify(plan(**changes)) == (expected, 0)


def test_the_plan_gives_the_templates_newest_version_before_the_apply() -> None:
    assert rollout.classify(plan(before=4, group=["no-op"], template=["update"])) == ("refresh", 4)


@pytest.mark.parametrize("target", ["group", "template"])
@pytest.mark.parametrize("actions", [["delete"], ["delete", "create"], ["create", "delete"]])
def test_a_plan_that_deletes_or_replaces_the_vm_is_refused(target, actions) -> None:
    with pytest.raises(SystemExit, match="(deletes|replaces) module"):
        rollout.classify(plan(**{target: actions}))


@pytest.mark.parametrize("actions", [["forget"], ["forget", "create"], ["create", "forget"]])
@pytest.mark.parametrize("address", ["module.vm.aws_vpc.vm", "module.vm.aws_autoscaling_group.vm"])
def test_a_plan_that_forgets_a_resource_of_the_vm_is_refused(address, actions) -> None:
    """A removed block plans a forget, and so does destroy = false on a deleted or replaced one.

    A forget leaves the resource running outside the state, and where the plan also
    creates it, the apply builds a second network or group beside it. A forgotten group's
    VM would run out of reach of the capacity that takes the VM down.
    """
    kind = address.split(".")[-2]
    row = {"address": address, "type": kind, "change": {"actions": actions}}
    with pytest.raises(SystemExit, match=f"forgets {re.escape(address)},"):
        rollout.classify({"resource_changes": [row]})


@pytest.mark.parametrize(
    ("kind", "address"),
    [
        *[(kind, f"{kind}.vm") for kind in rollout.KINDS],
        ("aws_autoscaling_group", "module.other.aws_autoscaling_group.vm"),
    ],
)
def test_a_delete_of_any_resource_of_the_vm_is_refused_at_any_address(kind, address) -> None:
    """A move with no moved block, or a mistyped one, plans a delete at the old address.

    The apply role may delete none of them, so the apply would fail part way, after its
    creates, and would first build a second network beside the VM's. The refusal names the
    runbook's section on rolling the move back.
    """
    moved = {
        "address": rollout.GROUP,
        "type": "aws_autoscaling_group",
        "change": {"actions": ["create"]},
    }
    left = {"address": address, "type": kind, "change": {"actions": ["delete"]}}
    with pytest.raises(SystemExit, match=f"deletes {re.escape(address)},") as refused:
        rollout.classify({"resource_changes": [moved, left]})
    section = "Roll back a bad apply on shadow"
    assert f'"{section}"' in str(refused.value)
    assert f"\n#### {section}\n" in (ROOT / "docs" / "what-a-person-runs.md").read_text()


def test_the_plan_of_the_move_into_the_module_reads_as_no_change_to_the_vm() -> None:
    """The merge that moves the VM plans each resource as a no-op at its new address."""
    rows = [
        {
            "address": address,
            "type": kind,
            "previous_address": address.removeprefix("module.vm."),
            "change": {"actions": ["no-op"], "before": {"latest_version": 5}},
        }
        for address, kind in (
            (rollout.GROUP, "aws_autoscaling_group"),
            (rollout.TEMPLATE, "aws_launch_template"),
        )
    ]
    assert rollout.classify({"resource_changes": rows}) == ("none", 5)


def test_a_delete_of_another_kind_is_not_the_rollouts_to_refuse() -> None:
    """Other guards and the apply role's grants decide those, and the rollout reads on."""
    alarm = {
        "address": "module.ready.aws_cloudwatch_metric_alarm.schedule",
        "type": "aws_cloudwatch_metric_alarm",
        "change": {"actions": ["delete"]},
    }
    assert rollout.classify(
        {"resource_changes": [alarm, *plan(template=["update"])["resource_changes"]]}
    ) == ("refresh", 0)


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
    return {"AutoScalingGroups": [{"DesiredCapacity": 1, "MaxSize": 2, "Instances": instances}]}


def sized(size: int, most: int = 2, *states: str) -> dict:
    """A group of a stated size and maximum, each VM healthy in the state given."""
    instances = [{"LifecycleState": s, "HealthStatus": "Healthy"} for s in states]
    return {
        "AutoScalingGroups": [{"DesiredCapacity": size, "MaxSize": most, "Instances": instances}]
    }


SERVING = group_with(("InService", "Healthy"))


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
            "describe-auto-scaling-groups": [SERVING],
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
    # A VM already serves, so the refresh starts with no wait and no change of the size.
    read, start = aws.calls[:2]
    assert read[1] == "describe-auto-scaling-groups"
    assert start[:2] == ["autoscaling", "start-instance-refresh"]
    desired = json.loads(start[start.index("--desired-configuration") + 1])
    assert desired == {"LaunchTemplate": {"LaunchTemplateId": "lt-1", "Version": "7"}}
    preferences = json.loads(start[start.index("--preferences") + 1])
    assert preferences == {
        "AutoRollback": True,
        "MinHealthyPercentage": 100,
        "MaxHealthyPercentage": 200,
        # Without it a VM protected to outlast a stop would hold a refresh for an hour.
        "ScaleInProtectedInstances": "Refresh",
    }


def at_night(up: bool, boot: float = 240.0) -> Aws:
    """Paper's group, with a VM up, or with none until `boot` seconds after a start."""
    clock = Clock()
    began: list[float] = [] if not up else [-boot]

    def call(args):
        aws.calls.append(list(args))
        if args[1] == "update-auto-scaling-group":
            began.append(clock.now)
        elif args[1] == "start-instance-refresh":
            return {"InstanceRefreshId": "r-1"}
        elif args[1] == "describe-instance-refreshes":
            return {"InstanceRefreshes": [{"Status": "Successful"}]}
        elif args[1] == "describe-launch-templates":
            return {"LaunchTemplates": [{"LatestVersionNumber": 6}]}
        serves = bool(began) and clock.now - began[0] >= boot
        vm = {"LifecycleState": "InService", "HealthStatus": "Healthy"}
        group = {
            "LaunchTemplate": {"Version": "5"},
            "DesiredCapacity": int(bool(began)),
            "MaxSize": 2,
            "Instances": [vm] * serves,
        }
        return {"AutoScalingGroups": [group]}

    aws = Aws({})
    aws.__dict__["clock"], aws.__dict__["call"] = clock, call
    return aws


def test_papers_public_log_is_the_same_whether_or_not_a_vm_was_up(capsys) -> None:
    """A VM up at night shows that a replay is owed, so that a registered sample is open."""
    seen = []
    for up in (True, False):
        for wait in ("refresh", "create"):
            aws = at_night(up)
            if wait == "refresh":
                code = rollout.refresh(
                    *("g", "lt-1", "6", 4500, aws.call, aws.clock, aws.clock.sleep),
                    before=5,
                    environment="paper",
                )
            else:
                code = rollout.wait_create(
                    *("g", 4500, aws.call, aws.clock, aws.clock.sleep), environment="paper"
                )
            out, err = capsys.readouterr()
            assert code == 0 and aws.clock.now >= rollout.STARTING
            # GitHub stamps each line with its time, so the time a wait takes shows too.
            seen.append((wait, out, err, aws.clock.now))
    assert seen[:2] == seen[2:]
    # A VM that never comes up says nothing of itself before the refresh either.
    aws = at_night(up=False, boot=10_000)
    rollout.refresh(
        *("g", "lt-1", "6", 4500, aws.call, aws.clock, aws.clock.sleep),
        before=5,
        environment="paper",
    )
    assert ("refresh", *capsys.readouterr(), aws.clock.now) == seen[0]
    # The refresh counts the seconds `wait-create` took, and a second leg those of the first.
    aws = at_night(up=True)
    rollout.refresh(
        *("g", "lt-1", "6", 4500, aws.call, aws.clock, aws.clock.sleep),
        before=5,
        waited=rollout.STARTING,
        environment="paper",
    )
    assert aws.clock.now < rollout.STARTING
    aws = at_night(up=True)
    wait = ("g", 4500, aws.call, aws.clock, aws.clock.sleep)
    assert rollout.wait_create(*wait, waited=rollout.STARTING, environment="paper") == 0
    assert aws.clock.now == 0
    # On shadow nothing can be read from it, so a rollout goes on once a VM serves.
    aws = at_night(up=True)
    rollout.refresh("g", "lt-1", "6", 4500, aws.call, aws.clock, aws.clock.sleep, before=5)
    assert aws.clock.now < rollout.STARTING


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
    aws = refreshing("InProgress")
    assert rollout.refresh("g", "lt-1", "7", 300, aws, clock, clock.sleep) == 1
    assert clock.now > 300
    described = [c for c in aws.calls if c[1] == "describe-instance-refreshes"]
    assert all(c[c.index("--instance-refresh-ids") + 1] == "r-1" for c in described)


def described(named: str, newest: str, capacity: int = 1, healthy: int = 1) -> Aws:
    instances = [{"LifecycleState": "InService", "HealthStatus": "Healthy"}] * healthy
    return Aws(
        {
            "describe-auto-scaling-groups": [
                {
                    "AutoScalingGroups": [
                        {
                            "LaunchTemplate": {"Version": named},
                            "DesiredCapacity": capacity,
                            "MaxSize": 2,
                            "Instances": instances,
                        }
                    ]
                }
            ],
            "describe-launch-templates": [
                {"LaunchTemplates": [{"LatestVersionNumber": int(newest)}]}
            ],
        }
    )


def test_an_apply_passes_while_the_group_runs_the_newest_version_with_a_vm_in_service() -> None:
    assert rollout.check("g", "lt-1", described("5", "5")) == 0


def test_an_apply_fails_while_the_group_runs_an_older_version_whatever_refreshes_did() -> None:
    """A rollout that failed, rolled back, timed out or never started keeps the job red
    until a newer version rolls out, so a re-run never passes on a refresh's word."""
    aws = described("5", "6")
    assert rollout.check("g", "lt-1", aws) == 1
    assert not [c for c in aws.calls if c[1] == "start-instance-refresh"]


def test_an_apply_fails_while_no_vm_is_in_service() -> None:
    """A re-run after a first VM that never came up, or after the capacity went back up."""
    clock = Clock()
    aws = described("5", "5", capacity=1, healthy=0)
    assert rollout.check("g", "lt-1", aws, clock=clock, sleep=clock.sleep) == 1
    # It gives a VM the group is starting its time first, and no more.
    assert rollout.STARTING <= clock.now <= rollout.STARTING + rollout.POLL


def test_a_group_taken_down_on_purpose_passes() -> None:
    assert rollout.check("g", "lt-1", described("5", "5", capacity=0, healthy=0)) == 0


def test_raising_the_capacity_waits_for_the_vm_as_a_create_does() -> None:
    capacity = {
        "resource_changes": [
            {
                "address": rollout.GROUP,
                "change": {
                    "actions": ["update"],
                    "before": {"max_size": 0},
                    "after": {"max_size": 2},
                },
            }
        ]
    }
    assert rollout.classify(capacity) == ("create", 0)
    change = capacity["resource_changes"][0]["change"]
    change["before"], change["after"] = change["after"], change["before"]
    assert rollout.classify(capacity) == ("none", 0)
    # A capacity the plan does not know yet is absent from after, marked in after_unknown,
    # and may be 1, so a raise from 0 waits for the VM.
    change["before"], change["after"] = {"max_size": 0}, {}
    change["after_unknown"] = {"max_size": True}
    assert rollout.classify(capacity) == ("create", 0)
    # Only a capacity marked true is unknown. One marked false is known, and 0 stays 0.
    change["after"], change["after_unknown"] = {"max_size": 0}, {"max_size": False}
    assert rollout.classify(capacity) == ("none", 0)
    change["after"], change["after_unknown"] = {}, {"max_size": True}
    # Where a VM already runs, the template's change still decides.
    change["before"] = {"max_size": 2}
    template = {"address": rollout.TEMPLATE, "change": {"actions": ["update"]}}
    template["change"]["before"] = {"latest_version": 4}
    capacity["resource_changes"].append(template)
    assert rollout.classify(capacity) == ("refresh", 4)


def test_a_group_created_with_no_vm_waits_for_none() -> None:
    """A group created at capacity 0, such as after the owner deleted it while the capacity is
    0, has no VM to come into service, so the job checks it rather than waiting its limit."""
    created = {
        "resource_changes": [
            {
                "address": rollout.GROUP,
                "change": {"actions": ["create"], "before": None, "after": {"max_size": 0}},
            }
        ]
    }
    assert rollout.classify(created) == ("none", 0)
    # The group names the template's newest version from the start, so a template change in
    # the same plan needs no refresh either.
    template = {"address": rollout.TEMPLATE, "change": {"actions": ["update"]}}
    template["change"]["before"] = {"latest_version": 7}
    assert rollout.classify({"resource_changes": [*created["resource_changes"], template]}) == (
        "none",
        7,
    )
    created["resource_changes"][0]["change"]["after"]["max_size"] = 2
    assert rollout.classify(created) == ("create", 0)


def test_a_group_created_at_a_capacity_the_plan_does_not_know_waits_for_its_vm() -> None:
    """A capacity only the apply decides may be 1, and check would fail on a VM still starting."""
    change = {
        "actions": ["create"],
        "before": None,
        "after": {},
        "after_unknown": {"max_size": True},
    }
    plan_ = {"resource_changes": [{"address": rollout.GROUP, "change": change}]}
    assert rollout.classify(plan_) == ("create", 0)
    del change["after"]
    assert rollout.classify(plan_) == ("create", 0)


def test_a_template_change_that_makes_no_version_starts_no_refresh_and_checks() -> None:
    """A change to the template's tags alone updates it without a new version."""
    aws = described("6", "6")
    assert rollout.refresh("g", "lt-1", "6", 300, aws, before=6) == 0
    assert not [c for c in aws.calls if c[1] == "start-instance-refresh"]
    behind = described("5", "6")
    assert rollout.refresh("g", "lt-1", "6", 300, behind, before=6) == 1
    assert not [c for c in behind.calls if c[1] == "start-instance-refresh"]


@pytest.mark.parametrize("version", ["$Latest", "$Default", ""])
def test_a_refresh_to_no_numbered_version_is_refused(version) -> None:
    with pytest.raises(SystemExit, match="no numbered template version"):
        rollout.refresh("g", "lt-1", version, 300, refreshing("Successful"))


def test_the_plan_is_read_at_the_addresses_each_call_of_the_module_gives() -> None:
    """A plan names the group and the template by their address in shadow's configuration.

    An address the plan never holds reads as no change, so a template change would start
    no refresh, and the rollout would only check. The kinds whose delete, replacement or
    forget is refused are every kind the module declares in any of its files, apart from the image
    build's records, which the module forgets on purpose once an image of their inputs
    exists. No refused kind may carry destroy = false, because a delete or a replacement of
    it then plans a forget. A kind the apply role may delete would be left out of both on
    purpose.
    """
    shadow = (ROOT / "infra" / "shadow" / "vm.tf").read_text()
    paper = (ROOT / "infra" / "paper" / "vm" / "vm.tf").read_text()
    module_dir = ROOT / "infra" / "modules" / "vm"
    module = (module_dir / "vm.tf").read_text()
    calls = re.findall(r'^module "(\w+)" \{\n  source = "\.\./modules/vm"$', shadow, re.MULTILINE)
    assert calls == ["vm"]
    calls = re.findall(
        r'^module "(\w+)" \{\n  source = "\.\./\.\./modules/vm"$', paper, re.MULTILINE
    )
    assert calls == ["vm"]
    assert rollout.GROUP == "module.vm.aws_autoscaling_group.vm"
    assert rollout.TEMPLATE == "module.vm.aws_launch_template.vm"
    every = "\n".join(p.read_text() for p in sorted(module_dir.glob("*.tf")))
    blocks = re.findall(r'^resource "(\w+)" "\w+" \{\n(.*?)^\}', every, re.MULTILINE | re.DOTALL)
    forgotten = re.compile(r"^\s+destroy\s*=\s*false\s*$", re.MULTILINE)
    image = {kind for kind, _ in blocks if kind.startswith("aws_imagebuilder_")}
    assert image and all(forgotten.search(body) for kind, body in blocks if kind in image)
    assert set(rollout.KINDS) == {kind for kind, _ in blocks} - image
    assert len(set(rollout.KINDS)) == len(rollout.KINDS)
    assert not [kind for kind, body in blocks if kind in rollout.KINDS and forgotten.search(body)]
    for address in (rollout.GROUP, rollout.TEMPLATE):
        call, kind, name = address.removeprefix("module.").split(".")
        assert call == "vm"
        assert f'resource "{kind}" "{name}" {{' in module, address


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
    roll = step("Roll the VM out")
    # It runs after every apply, so a version left unrolled fails the next job too.
    assert "if" not in roll
    for command in ("wait-create", "refresh", "check"):
        assert f"vm_rollout.py {command}" in roll["run"]
    assert '--before "$BEFORE"' in roll["run"]


def test_the_job_outlasts_the_rollouts_wait() -> None:
    vm = (ROOT / "infra" / "modules" / "vm" / "vm.tf").read_text()
    hook = int(re.search(r"^\s*hook_timeout\s*=\s*(\d+)$", vm, re.MULTILINE).group(1))
    assert '"hook_timeout"] + 900' in step("Roll the VM out")["run"]
    assert JOB["timeout-minutes"] * 60 > hook + 900 + 30 * 60


HOST_STEP = "Find the commit that last changed shadow's host files"


def test_the_job_passes_the_host_commit_from_a_full_history() -> None:
    checkout = JOB["steps"][0]
    assert checkout["with"]["fetch-depth"] == 0
    assert (
        "git log -1 --format=%H -- host/ithildin_host.py host/ithildin_provision.py host/shadow/"
        in step(HOST_STEP)["run"]
    )
    refuse = step("Refuse an empty secret")["run"]
    for name in ("SHADOW_PUSH_DESTINATION_ARN", "SHADOW_LAKE_BUCKET"):
        assert name in refuse


def test_the_host_commit_names_exactly_the_files_shadows_vm_fetches() -> None:
    # vm.tf's host_files is what the VM fetches and checks by SHA-256. The workflow's
    # pathspec, and the laptop's copy in the runbook, must name the same files, or a file
    # the VM fetches can change without moving the commit it fetches from.
    vm = (ROOT / "infra" / "shadow" / "vm.tf").read_text()
    found = re.search(
        r"host_files\s*=\s*concat\(\[([^\]]*)\],\s*"
        r'\[for f in sort\(fileset\("\$\{local\.host_root\}/(\w+)"',
        vm,
    )
    assert found, "infra/shadow/vm.tf's host_files changed form, so this test must read it again"
    files = [f"host/{name}" for name in re.findall(r'"([^"]+)"', found[1])]
    fetched = " ".join([*files, f"host/{found[2]}/"])
    command = f"git log -1 --format=%H -- {fetched}"
    assert command in step(HOST_STEP)["run"]
    runbook = (ROOT / "docs" / "what-a-person-runs.md").read_text()
    copies = re.findall(r"git log -1 --format=%H -- [^)`]*host/shadow/[^)`]*", runbook)
    assert copies and all(copy == command for copy in copies)


def test_the_host_commit_names_exactly_the_files_papers_vm_fetches() -> None:
    """Paper's twin of shadow's: the pathspec and the runbook's copies follow paper's vm.tf."""
    vm = (ROOT / "infra" / "paper" / "vm" / "vm.tf").read_text()
    found = re.search(
        r"host_files\s*=\s*concat\(\[([^\]]*)\],\s*"
        r'\[for f in sort\(fileset\("\$\{local\.host_root\}/(\w+)"',
        vm,
    )
    assert found, "infra/paper/vm/vm.tf's host_files changed form, so this test must read it again"
    assert found[2] == "paper"
    files = [f"host/{name}" for name in re.findall(r'"([^"]+)"', found[1])]
    command = f"git log -1 --format=%H -- {' '.join([*files, 'host/paper/'])}"
    assert command in paper_step("Find the commit that last changed paper's host files")["run"]
    runbook = (ROOT / "docs" / "what-a-person-runs.md").read_text()
    copies = re.findall(r"git log -1 --format=%H -- [^)`]*host/paper/[^)`]*", runbook)
    assert copies and all(copy == command for copy in copies)
    # Every copy in the runbook names one environment's files or the other's.
    every = re.findall(r"git log -1 --format=%H -- [^)`]*", runbook)
    assert len(every) == len(copies) + len(
        re.findall(r"git log -1 --format=%H -- [^)`]*host/shadow/[^)`]*", runbook)
    )


def _git(folder: Path, *argv: str) -> str:
    ran = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *argv],
        cwd=folder,
        capture_output=True,
        text=True,
        check=True,
    )
    return ran.stdout.strip()


def _host_commit(folder: Path) -> str:
    out = folder / "github_env"
    out.write_text("")
    subprocess.run(
        ["bash", "-c", step(HOST_STEP)["run"]],
        cwd=folder,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "GITHUB_ENV": str(out)},
        check=True,
    )
    (line,) = out.read_text().splitlines()
    return line.removeprefix("TF_VAR_host_commit=")


@pytest.mark.parametrize("other", ["host/paper/machine.toml", "host/ci/tmpfiles.d/ithildin.conf"])
def test_another_environments_host_files_leave_shadows_commit_where_it_was(
    tmp_path: Path, other: str
) -> None:
    """The step's own command, on a history whose last change is to another's host files."""
    _git(tmp_path, "init", "-q")
    for path in ("host/ithildin_host.py", "host/ithildin_provision.py", "host/shadow/a.conf"):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("shadow's\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "shadow")
    shadows = _git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / other).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / other).write_text("another's\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "another")
    assert _host_commit(tmp_path) == shadows
    # A change to a file shadow's VM fetches does move it.
    for path in ("host/shadow/a.conf", "host/ithildin_host.py", "host/ithildin_provision.py"):
        (tmp_path / path).write_text(f"changed {path}\n")
        _git(tmp_path, "commit", "-qam", path)
        assert _host_commit(tmp_path) == _git(tmp_path, "rev-parse", "HEAD")


# -- the workflow's own step, run under bash against stand-ins for tofu and AWS ------------

AWS_STUB = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["CALLS"], "a") as log:
    log.write(json.dumps(args) + "\\n")
group = {
    "LaunchTemplate": {"Version": os.environ["NAMED"]},
    "DesiredCapacity": 1,
    "MaxSize": 2,
    "Instances": [{"LifecycleState": "InService", "HealthStatus": "Healthy"}],
}
newest = int(os.environ["NEWEST"])
refreshes = [{"Status": "Successful"}]
answers = {
    "describe-auto-scaling-groups": {"AutoScalingGroups": [group]},
    "describe-launch-templates": {"LaunchTemplates": [{"LatestVersionNumber": newest}]},
    "start-instance-refresh": {"InstanceRefreshId": "r-1"},
    "describe-instance-refreshes": {"InstanceRefreshes": refreshes},
}
print(json.dumps(answers[args[1]]))
"""


def vm_output() -> dict:
    """The keys the step reads from `tofu output -json vm`, which the module's output holds."""
    vm = (ROOT / "infra" / "modules" / "vm" / "vm.tf").read_text()
    output = vm[vm.index('output "vm" {') :]
    for key in ("group", "launch_template", "latest_version", "hook_timeout"):
        assert re.search(rf"^\s*{key}\s*=", output, re.MULTILINE), key
    return {
        "group": "ithildin-shadow-vm",
        "launch_template": "lt-1",
        "latest_version": 7,
        "hook_timeout": 3600,
    }


def run_step(
    tmp_path: Path,
    rollout_kind: str,
    before: str,
    named: str,
    newest: str,
    name: str = "Roll the VM out",
    extra: dict[str, str] | None = None,
    stub: str | None = None,
) -> tuple[int, list[list[str]]]:
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "tofu").write_text(f"#!/bin/bash\necho '{json.dumps(vm_output())}'\n")
    (bin_ / "aws").write_text(stub or AWS_STUB)
    for stub in bin_.iterdir():
        stub.chmod(0o755)
    calls = tmp_path / "calls"
    calls.touch()
    env = {
        "PATH": f"{bin_}:{Path(sys.executable).parent}:/usr/bin:/bin",
        "ROLLOUT": rollout_kind,
        "BEFORE": before,
        "RUNNER_TEMP": str(tmp_path),
        "CALLS": str(calls),
        "NAMED": named,
        "NEWEST": newest,
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        # The step's own settings that name no expression, such as LEG.
        **{k: str(v) for k, v in step(name).get("env", {}).items() if "${{" not in str(v)},
        **(extra or {}),
    }
    done = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", step(name)["run"]],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        # A leg the step drops would sleep for real, so a regression fails rather than hangs.
        timeout=60,
    )
    return done.returncode, [json.loads(line) for line in calls.read_text().splitlines()]


def test_the_step_refreshes_to_the_version_the_apply_made(tmp_path: Path) -> None:
    code, calls = run_step(tmp_path, "refresh", "6", "6", "7")
    assert code == 0
    started = [c for c in calls if c[1] == "start-instance-refresh"]
    assert len(started) == 1
    desired = json.loads(started[0][started[0].index("--desired-configuration") + 1])
    assert desired == {"LaunchTemplate": {"LaunchTemplateId": "lt-1", "Version": "7"}}


def test_the_step_waits_for_the_first_vm_after_a_create(tmp_path: Path) -> None:
    code, calls = run_step(tmp_path, "create", "0", "7", "7")
    assert code == 0
    # It waits for the VM, finds the group already names the newest version, and checks.
    assert [c[1] for c in calls] == [
        "describe-auto-scaling-groups",
        "describe-auto-scaling-groups",
        "describe-launch-templates",
        "describe-auto-scaling-groups",
        "describe-launch-templates",
        "describe-auto-scaling-groups",
    ]
    assert not [c for c in calls if c[1] == "start-instance-refresh"]


def test_the_step_fails_an_apply_that_left_a_version_unrolled(tmp_path: Path) -> None:
    code, calls = run_step(tmp_path, "none", "7", "6", "7")
    assert code != 0
    assert not [c for c in calls if c[1] == "start-instance-refresh"]


def test_the_plan_step_reads_the_saved_plan() -> None:
    assert (
        'tofu -chdir=infra/shadow show -json "$RUNNER_TEMP/shadow.tfplan"'
        in step("Read what the plan does to the VM")["run"]
    )


def test_the_cli_sends_each_command_to_its_own_function(monkeypatch) -> None:
    seen = []
    monkeypatch.setattr(rollout, "wait_create", lambda *a, **k: seen.append(("wait", a, k)) or 0)
    monkeypatch.setattr(rollout, "check", lambda *a, **k: seen.append(("check", a, k)) or 0)
    monkeypatch.setattr(rollout, "refresh", lambda *a, **k: seen.append(("refresh", a, k)) or 0)
    rollout.main(
        ["wait-create", "--group", "g", "--limit", "9", "--leg", "4", "--environment", "paper"]
    )
    rollout.main(["check", "--group", "g", "--template", "lt", "--environment", "paper"])
    rollout.main(
        [
            "refresh",
            "--group",
            "g",
            "--template",
            "lt",
            "--version",
            "7",
            "--limit",
            "9",
            "--before",
            "6",
            "--leg",
            "4",
            "--waited",
            "3",
            "--environment",
            "shadow",
        ]
    )
    monkeypatch.setattr(rollout, "wait_refresh", lambda *a, **k: seen.append(("resume", a, k)) or 0)
    rollout.main(
        [
            "wait-refresh",
            "--group",
            "g",
            "--refresh-id",
            "r-1",
            "--version",
            "7",
            "--limit",
            "9",
            "--waited",
            "5",
        ]
    )
    assert seen == [
        ("wait", ("g", 9.0), {"leg": 4.0, "waited": 0.0, "environment": "paper"}),
        ("check", ("g", "lt"), {"environment": "paper"}),
        (
            "refresh",
            ("g", "lt", "7", 9.0),
            {
                "before": 6,
                "leg": 4.0,
                "environment": "shadow",
                "unless_named": False,
                "waited": 3.0,
            },
        ),
        ("resume", ("g", "r-1", "7", 9.0), {"waited": 5.0}),
    ]


def test_an_unhealthy_vm_in_service_does_not_count() -> None:
    clock = Clock()
    aws = Aws(
        {
            "describe-auto-scaling-groups": [
                group_with(("InService", "Unhealthy")),
                group_with(("InService", "Healthy")),
            ]
        }
    )
    assert rollout.wait_create("g", 3900, aws, clock, clock.sleep) == 0
    assert clock.now == rollout.POLL


def test_a_refused_aws_call_names_the_call_and_never_the_account(monkeypatch) -> None:
    refused = subprocess.CompletedProcess(
        [], 255, "", "An error occurred: arn:aws:iam::123456789012:role/x is not authorized"
    )
    monkeypatch.setattr(rollout.subprocess, "run", lambda *a, **k: refused)
    with pytest.raises(SystemExit) as error:
        rollout.aws(["autoscaling", "describe-auto-scaling-groups"])
    assert (
        str(error.value) == "aws autoscaling describe-auto-scaling-groups failed with exit code 255"
    )


def run_read_step(tmp_path: Path, plan: dict, show_fails: bool = False) -> tuple[int, str, str]:
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    code = 1 if show_fails else 0
    (bin_ / "tofu").write_text(f"#!/bin/bash\necho '{json.dumps(plan)}'\nexit {code}\n")
    (bin_ / "tofu").chmod(0o755)
    output = tmp_path / "output"
    output.touch()
    env = {
        "PATH": f"{bin_}:{Path(sys.executable).parent}:/usr/bin:/bin",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
    }
    done = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", step("Read what the plan does to the VM")["run"]],
        cwd=ROOT,
        env=env,
        timeout=60,
        capture_output=True,
        text=True,
    )
    return done.returncode, output.read_text(), done.stderr


def test_the_read_step_hands_the_rollout_and_the_version_before_on(tmp_path: Path) -> None:
    code, output, _ = run_read_step(tmp_path, plan(before=3, group=["no-op"], template=["update"]))
    assert code == 0
    assert output.splitlines() == ["rollout=refresh", "before=3"]
    assert step("Roll the VM out")["env"]["BEFORE"] == "${{ steps.vm.outputs.before }}"


def test_the_read_step_stops_a_plan_that_deletes_the_vm(tmp_path: Path) -> None:
    code, output, errors = run_read_step(tmp_path, plan(group=["delete", "create"]))
    assert code != 0 and output == ""
    # The step's stdout goes into a variable, so the line that annotates the
    # run must reach stderr, which the runner reads for workflow commands too.
    line = "::error::the plan replaces module.vm.aws_autoscaling_group.vm,"
    assert errors.splitlines()[-1].startswith(line)
    # The deploy table sends an operator to the runbook's bullet rather than a re-run,
    # which the step would refuse again.
    runbook = (ROOT / "docs" / "what-a-person-runs.md").read_text()
    row = "\n| the merge's apply to shadow, where it has one, passed |"
    row = runbook.split(row, 1)[1].split("\n", 1)[0]
    assert (
        "Where it failed at `Read what the plan does to the VM` with an error that the plan"
        " deletes, replaces or forgets an address, re-run nothing until the bullet on shadow's"
        " VM in [Roll back a bad apply on shadow](#roll-back-a-bad-apply-on-shadow) says to." in row
    )


@pytest.mark.parametrize(
    ("actions", "deposed", "said"),
    [
        (["delete"], None, "deletes module.vm.aws_vpc.vm,"),
        (["delete", "create"], None, "replaces module.vm.aws_vpc.vm,"),
        (["create", "delete"], None, "replaces module.vm.aws_vpc.vm,"),
        (["forget"], None, "forgets module.vm.aws_vpc.vm,"),
        (["forget", "create"], None, "forgets module.vm.aws_vpc.vm,"),
        (["frobnicate", "create"], None, "plans frobnicate, create on module.vm.aws_vpc.vm,"),
        (
            ["delete"],
            "00000001",
            "deletes the old object an unfinished replacement left at module.vm.aws_vpc.vm,",
        ),
    ],
)
def test_a_refusal_says_what_the_plan_does_where_github_shows_it(actions, deposed, said) -> None:
    """The error line names the address and what the plan does to it, and the runbook's section.

    The runbook says what plans each, and what to do. A line that starts ::error:: is shown on
    the run's page and in GitHub's email for a failed run, as refuse_route_deletes.py's is.
    """
    row = {"address": "module.vm.aws_vpc.vm", "type": "aws_vpc", "change": {"actions": actions}}
    if deposed:
        row["deposed"] = deposed
    with pytest.raises(SystemExit) as refused:
        rollout.classify({"resource_changes": [row]})
    line = str(refused.value)
    assert line.startswith(f"::error::the plan {said} which shadow's apply job may not do.")
    assert line.endswith('"Roll back a bad apply on shadow" says why, and what to do')
    runbook = (ROOT / "docs" / "what-a-person-runs.md").read_text()
    section = runbook.split("\n#### Roll back a bad apply on shadow\n", 1)[1].split("\n#### ", 1)[0]
    bullet = section.split("\n- **Shadow's VM:**", 1)[1].split("\n", 1)[0]
    for said in (
        "`moved` block plans a delete",
        "`removed` block plans a forget",
        "`lifecycle { destroy = false }` on a resource the plan would delete or replace",
        "plans a replacement",
        "keeps running outside the state",
    ):
        assert said in bullet
    # What the step refuses, each cause, and the revert, run straight into the by-hand route,
    # so a cut sentence or a narrowed list fails here.
    for held in (
        "The job's step `Read what the plan does to the VM` refuses any plan that deletes,"
        " replaces or forgets the VM's network, template"
        " or group, and its error names each address it refuses, one to a line.",
        "A change to a setting AWS cannot change in place plans a replacement, as does a change"
        " on AWS's side, such as the zones that offer the VM's machine. Revert the change behind"
        " it. Where no change in the repository is behind it, or the owner means it,",
        "Until the change behind the refusal is reverted or the owner deletes what the error"
        " names, every shadow apply stops at `Read what the plan does to the VM`, a revert of"
        " another change included.",
        "Removing the group, its network, its launch template or the session-ready check, and"
        " deregistering an old image of the VM, is the owner's, from the owner's role, by hand,",
    ):
        assert held in bullet
    # The owner replaces nothing by hand, so the bullet never says so.
    assert "Removing or replacing" not in bullet
    # Each step the owner takes by hand, and the link to the re-run, so a cut or a moved
    # link fails here.
    for step in (
        "Where no change in the repository is behind it, or the owner means it, the owner"
        " deletes in AWS, between sessions, every address the error names",
        "never uses `tofu state rm`",
        "Where the error names the launch template, the subnet, the security group, the internet"
        " gateway or the VPC, the owner deletes the group first, with `aws autoscaling"
        " delete-auto-scaling-group --profile ithildin-shadow --region us-east-1"
        " --auto-scaling-group-name ithildin-shadow-vm --force-delete`",
        "`aws autoscaling describe-auto-scaling-groups --profile ithildin-shadow --region"
        " us-east-1 --auto-scaling-group-names ithildin-shadow-vm` lists no group",
        "The rest go in the order EC2 allows",
        "re-run the stopped job as [Re-run a failed apply on shadow]"
        "(#re-run-a-failed-apply-on-shadow) says",
        "where that includes the group, its rollout waits for the new VM",
        "Where `vm_capacity` is 0, the group comes back with no VM, and the rollout waits for"
        " none.",
        "makes nothing by hand, and never uses `tofu state rm`, which leaves the live resource"
        " running outside the state.",
        "An apply never changes the template a group that exists names, and EC2 refuses to delete"
        " the subnet, the security group or the internet gateway while a VM uses them.",
        "The rest go in the order EC2 allows: the route table association and the S3 endpoint,"
        " then the route table, the security group, the subnet, the internet gateway once"
        " detached, and the VPC.",
        "Its plan creates again each deleted resource the configuration still declares, and where"
        " that includes the group, its rollout waits for the new VM to come into service.",
        "A revert of the pull request that added the VM group is no rollback. It removes the"
        " session-ready check and the step that refuses the VM's deletes, and its job stops at"
        " `Refuse a plan that removes or disables a queue, rule, target or queue policy` before it"
        " applies anything."
        " Retiring the VM is a change made forward, which carries its own steps, as the bullet on"
        " `infra/shadow/bootstrap` and `infra/shadow/bucket` says.",
        "Each other address's AWS id comes from `tofu -chdir=infra/shadow state show"
        " '<address>'`, run from the laptop after the `init` that step 9 of shadow's [Set it up,"
        " before the merge that adds it](#set-it-up-before-the-merge-that-adds-it-1) runs.",
        "by hand, and removing one for good waits for the change that stops declaring it, as the"
        " bullet on"
        " `infra/shadow/bootstrap` and `infra/shadow/bucket` says.",
        "Until the new VM is in service, the session-ready check and the dead-man check page at"
        " their times, as they do while the capacity is 0, and both are expected.",
    ):
        assert step in bullet
    # Retiring the VM's grants: the change that retires the resources carries its own steps,
    # because the route guard refuses it before the VM's step, and the rollout reads an output
    # it removes. Deleting first lets the next apply create them again.
    retire = section.split("\n- **`infra/shadow/bootstrap` and `infra/shadow/bucket`:**", 1)[1]
    retire = retire.split("\n- **", 1)[0]
    for held in (
        "after a change that retires those resources has merged and its apply has passed. That"
        " change carries its own steps, written with it, because the bullet on shadow's VM covers"
        " only the VM's resources",
        "Shadow's apply job refuses it first at `Refuse a plan that removes or disables a queue,"
        " rule, target or queue policy`, which names the session-ready check's rule, target,"
        " queue and queue policy, and then at `Read what the plan does to the VM`.",
        "The owner deletes by hand every address both errors name, and the session-ready check's"
        " schedule, schedule group, alarms and roles, because the route guard refuses the plan"
        " and the apply role deletes none of the rest.",
        "The change keeps `Read what the plan does to the VM` and its refusal, and takes `Roll"
        " the VM out`, `Finish rolling the VM out` and the two steps that renew the credentials"
        " for them out of the job,"
        " because `Roll the VM out` reads the `vm` output it removes, and `Finish rolling the VM"
        " out` reads that step's outputs, and the two renewals serve only those steps.",
        "Deleting the resources before that change merges lets the next apply create them again.",
    ):
        assert held in retire
    deployment = (ROOT / "docs" / "architecture" / "07-deployment.md").read_text()
    assert (
        "such as a new subnet range, stops shadow's apply job after its merge, before the job"
        " applies anything, and the owner deletes by hand from the owner's role each resource the"
        " refusal names, and the group first where it names the template, the subnet, the"
        " security group, the internet gateway or the VPC, then"
        " re-runs the stopped job, as [Roll back a bad apply on shadow]"
        "(../what-a-person-runs.md#roll-back-a-bad-apply-on-shadow) says." in deployment
    )


def test_a_refusal_names_every_address_the_plan_refuses() -> None:
    """A subnet's replacement also replaces its route table association, which sorts first.

    So the error names both, and the owner clears them in one run rather than one per re-run.
    """
    rows = [
        {"address": address, "type": address.split(".")[-2], "change": {"actions": actions}}
        for address, actions in (
            ("module.vm.aws_route_table_association.vm", ["delete", "create"]),
            ("module.vm.aws_security_group.vm", ["update"]),
            ("module.vm.aws_subnet.vm", ["delete", "create"]),
        )
    ]
    with pytest.raises(SystemExit) as refused:
        rollout.classify({"resource_changes": rows})
    lines = str(refused.value).splitlines()
    assert [line.split(",")[0] for line in lines] == [
        "::error::the plan replaces module.vm.aws_route_table_association.vm",
        "::error::the plan replaces module.vm.aws_subnet.vm",
    ]


def test_the_read_step_stops_when_the_plan_cannot_be_shown(tmp_path: Path) -> None:
    code, output, _ = run_read_step(tmp_path, plan(template=["update"]), show_fails=True)
    assert code != 0 and output == ""


def test_the_step_passes_an_apply_that_leaves_the_vm_as_it_runs(tmp_path: Path) -> None:
    code, calls = run_step(tmp_path, "none", "7", "7", "7")
    assert code == 0
    assert not [c for c in calls if c[1] == "start-instance-refresh"]


@pytest.mark.parametrize(
    "answer",
    [
        {"AutoScalingGroups": []},
        {"AutoScalingGroups": [{"DesiredCapacity": 1, "Instances": []}]},
    ],
)
def test_a_group_that_cannot_be_read_fails_the_check(answer, capsys) -> None:
    aws = Aws(
        {
            "describe-auto-scaling-groups": [answer],
            "describe-launch-templates": [{"LaunchTemplates": [{"LatestVersionNumber": 5}]}],
        }
    )
    assert rollout.check("g", "lt-1", aws) == 1
    assert "could not be read" in capsys.readouterr().err


@pytest.mark.parametrize("named", ["$Latest", "$Default"])
def test_a_group_on_latest_or_default_fails_the_check(named, capsys) -> None:
    # The apply role refuses those two only at the group's create, so this check is what
    # stops a group that an update moved onto one of them.
    assert rollout.check("g", "lt-1", described(named, "5")) == 1
    assert "not the template's newest" in capsys.readouterr().err


def test_a_template_that_cannot_be_read_fails_the_check(capsys) -> None:
    aws = described("5", "5")
    aws.answers["describe-launch-templates"] = [{"LaunchTemplates": []}]
    assert rollout.check("g", "lt-1", aws) == 1
    assert "could not be read" in capsys.readouterr().err


def test_the_step_refreshes_a_raised_capacity_that_comes_up_on_an_older_version(
    tmp_path: Path,
) -> None:
    """A plan that raises the capacity and changes the template in one apply waits for
    the VM, which starts on the version the group names, then refreshes it to the version
    the apply made. Paper's VM job of 2026-12-15 started paper's first VM and made a new
    version in one apply, and failed its check on the older version."""
    code, calls = run_step(tmp_path, "create", "6", "6", "7")
    assert code == 0
    started = [c for c in calls if c[1] == "start-instance-refresh"]
    assert len(started) == 1
    desired = json.loads(started[0][started[0].index("--desired-configuration") + 1])
    assert desired == {"LaunchTemplate": {"LaunchTemplateId": "lt-1", "Version": "7"}}
    # It waits for the VM before it starts the refresh.
    assert [c[1] for c in calls].index("start-instance-refresh") > 0
    assert calls[0][1] == "describe-auto-scaling-groups"


def test_a_create_with_no_new_version_starts_no_refresh(tmp_path: Path) -> None:
    """A raise of the capacity alone only checks, as before, even on a group left behind
    the newest version by an earlier rollback, which the check then fails."""
    code, calls = run_step(tmp_path, "create", "7", "7", "7")
    assert code == 0
    assert not [c for c in calls if c[1] == "start-instance-refresh"]
    (tmp_path / "behind").mkdir()
    code, calls = run_step(tmp_path / "behind", "create", "7", "6", "7")
    assert code != 0
    assert not [c for c in calls if c[1] == "start-instance-refresh"]


def test_a_refresh_counts_the_time_the_rollout_already_spent() -> None:
    """A refresh after a first VM's wait ends at the rollout's limit, not a whole limit on."""
    clock = Clock()
    aws = refreshing("InProgress")
    code = rollout.refresh("g", "lt", "7", 4500, aws, clock, clock.sleep, waited=4000)
    assert code == 1
    assert clock.now <= 500 + rollout.POLL


# -- a wait that outlasts one session of the apply role --------------------------------------


def outputs(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines())


def test_a_first_vm_still_coming_up_at_the_legs_end_hands_the_wait_on(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    clock = Clock()
    aws = Aws({"describe-auto-scaling-groups": [group_with(("Pending:Wait", "Healthy"))]})
    assert (
        rollout.wait_create("g", 4500, aws, clock, clock.sleep, leg=2900) == rollout.STILL_WAITING
    )
    assert 2900 < clock.now <= 2900 + rollout.POLL
    assert outputs(tmp_path / "output") == {"again": "true", "waited": str(int(clock.now))}


def test_the_second_leg_waits_only_what_is_left_and_fails_at_the_whole_limit(capsys) -> None:
    clock = Clock()
    aws = Aws({"describe-auto-scaling-groups": [group_with(("Pending:Wait", "Healthy"))]})
    assert rollout.wait_create("g", 4500, aws, clock, clock.sleep, waited=2930) == 1
    assert 1570 < clock.now <= 1570 + rollout.POLL
    assert "within 4500 seconds" in capsys.readouterr().err


def test_a_leg_that_reaches_the_whole_limit_fails_rather_than_handing_on(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    clock = Clock()
    aws = refreshing("InProgress")
    assert rollout.refresh("g", "lt-1", "7", 2000, aws, clock, clock.sleep, leg=2900) == 1
    assert not (tmp_path / "output").exists()
    # The wait ends at the limit, not at the longer leg.
    assert 2000 < clock.now <= 2000 + rollout.POLL


def test_a_first_vm_leg_that_reaches_the_whole_limit_fails_at_the_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    clock = Clock()
    aws = Aws({"describe-auto-scaling-groups": [group_with(("Pending:Wait", "Healthy"))]})
    assert rollout.wait_create("g", 2000, aws, clock, clock.sleep, leg=2900) == 1
    assert not (tmp_path / "output").exists()
    assert 2000 < clock.now <= 2000 + rollout.POLL


def test_a_refresh_still_running_at_the_legs_end_hands_its_id_on(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    clock = Clock()
    aws = refreshing("InProgress")
    assert (
        rollout.refresh("g", "lt-1", "7", 4500, aws, clock, clock.sleep, leg=2900)
        == rollout.STILL_WAITING
    )
    handed = outputs(tmp_path / "output")
    assert handed["again"] == "true" and handed["refresh"] == "r-1"
    assert 2900 < int(handed["waited"]) <= 2900 + rollout.POLL


def test_the_second_leg_follows_the_same_refresh_to_its_end() -> None:
    clock = Clock()
    aws = refreshing("InProgress", "Successful")
    assert rollout.wait_refresh("g", "r-1", "7", 4500, aws, clock, clock.sleep, waited=2930) == 0
    assert not [c for c in aws.calls if c[1] == "start-instance-refresh"]
    assert all(c[c.index("--instance-refresh-ids") + 1] == "r-1" for c in aws.calls)


def test_the_second_leg_follows_a_refresh_only_for_what_is_left(capsys) -> None:
    clock = Clock()
    aws = refreshing("InProgress")
    assert rollout.wait_refresh("g", "r-1", "7", 4500, aws, clock, clock.sleep, waited=2930) == 1
    assert 1570 < clock.now <= 1570 + rollout.POLL
    assert "had not ended within 4500 seconds" in capsys.readouterr().err


def test_a_hand_off_counts_what_earlier_legs_waited(tmp_path: Path, monkeypatch) -> None:
    """Today's job hands on once, from 0, but a later leg must carry the whole count."""
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    clock = Clock()
    aws = refreshing("InProgress")
    code = rollout.wait_refresh(
        "g", "r-1", "7", 4500, aws, clock, clock.sleep, leg=100, waited=2930
    )
    assert code == rollout.STILL_WAITING
    assert int(outputs(tmp_path / "output")["waited"]) > 2930
    (tmp_path / "output").unlink()
    clock = Clock()
    aws = Aws({"describe-auto-scaling-groups": [group_with(("Pending:Wait", "Healthy"))]})
    code = rollout.wait_create("g", 4500, aws, clock, clock.sleep, leg=100, waited=2930)
    assert code == rollout.STILL_WAITING
    assert int(outputs(tmp_path / "output")["waited"]) > 2930


@pytest.mark.parametrize("status", ["RollbackSuccessful", "Failed"])
def test_a_refresh_that_fails_in_the_second_leg_fails_the_job(status) -> None:
    clock = Clock()
    aws = refreshing("InProgress", status)
    assert rollout.wait_refresh("g", "r-1", "7", 4500, aws, clock, clock.sleep, waited=2930) == 1


@pytest.mark.parametrize(
    ("stderr", "said"),
    [
        (
            "\nAn error occurred (ExpiredToken) when calling the DescribeInstanceRefreshes "
            "operation: The security token included in the request is expired for "
            "arn:aws:sts::123456789012:assumed-role/x\n",
            ", ExpiredToken",
        ),
        # The newer CLI's form, as a refused cancel printed it on 2026-12-03.
        (
            "aws: [ERROR]: An error occurred (ActiveInstanceRefreshNotFound) when calling the "
            "CancelInstanceRefresh operation: none for group x in 123456789012\n",
            ", ActiveInstanceRefreshNotFound",
        ),
        ("An error occurred (403) when calling the HeadObject operation: Forbidden\n", ", 403"),
        # A later parenthesis holding an ARN stays out of what is printed.
        (
            "An error occurred (AccessDenied) when calling the X operation: User "
            "(arn:aws:sts::123456789012:assumed-role/x) is not authorized\n",
            ", AccessDenied",
        ),
        # A number the length of an account id is no code, so nothing follows the exit code.
        ("An error occurred (123456789012) when calling X: y\n", ""),
    ],
)
def test_a_refused_aws_call_names_awss_error_code_and_never_the_account(
    monkeypatch, stderr: str, said: str
) -> None:
    refused = subprocess.CompletedProcess([], 254, "", stderr)
    monkeypatch.setattr(rollout.subprocess, "run", lambda *a, **k: refused)
    with pytest.raises(SystemExit) as error:
        rollout.aws(["autoscaling", "describe-instance-refreshes"])
    assert str(error.value) == (
        f"aws autoscaling describe-instance-refreshes failed with exit code 254{said}"
    )


def test_a_leg_with_nowhere_to_hand_on_fails(monkeypatch, capsys) -> None:
    """The job reads 75 as handed on, so a leg that cannot write the hand-off fails."""
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    clock = Clock()
    aws = refreshing("InProgress")
    assert rollout.refresh("g", "lt-1", "7", 4500, aws, clock, clock.sleep, leg=2900) == 1
    assert "no GITHUB_OUTPUT to hand the wait on to" in capsys.readouterr().out


def test_each_leg_fits_in_one_session_of_the_apply_role_and_together_they_cover_the_wait() -> None:
    vm = (ROOT / "infra" / "modules" / "vm" / "vm.tf").read_text()
    hook = int(re.search(r"^\s*hook_timeout\s*=\s*(\d+)$", vm, re.MULTILINE).group(1))
    limit = hook + 900
    roles = (ROOT / "infra" / "modules" / "bootstrap" / "roles.tf").read_text()
    apply = roles[roles.index('resource "aws_iam_role" "apply"') :]
    apply = apply[: apply.index("\nresource ")]
    # No limit of its own, so IAM's default of an hour holds.
    assert "max_session_duration" not in apply
    session = 3600
    # A step with no leg waits the whole limit in one session, which is the fault itself.
    leg = int(step("Roll the VM out").get("env", {}).get("LEG", limit))
    # Each leg leaves ten minutes of its session for the calls around the wait.
    assert leg + rollout.POLL + 600 <= session
    assert limit - leg + rollout.POLL + 600 <= session
    names = [s.get("name") for s in JOB["steps"]]
    renew = names.index("Renew the credentials for the rollout")
    assert names[renew + 1 : renew + 4] == [
        "Roll the VM out",
        "Renew the credentials for the rest of the rollout",
        "Finish rolling the VM out",
    ]
    first = next(s for s in JOB["steps"] if "configure-aws-credentials" in s.get("uses", ""))
    for name in (
        "Renew the credentials for the rollout",
        "Renew the credentials for the rest of the rollout",
    ):
        assert step(name)["uses"] == first["uses"]
        assert step(name)["with"] == first["with"]
    for name in ("Renew the credentials for the rest of the rollout", "Finish rolling the VM out"):
        assert step(name)["if"] == "steps.roll.outputs.again == 'true'"


AWS_SLOW_STUB = AWS_STUB.replace(
    'refreshes = [{"Status": "Successful"}]',
    'refreshes = [{"Status": os.environ.get("REFRESH_STATUS", "Successful")}]',
).replace(
    '"LifecycleState": "InService"', '"LifecycleState": os.environ.get("VM_STATE", "InService")'
)


def test_the_step_hands_a_refresh_still_running_to_the_finishing_step(tmp_path: Path) -> None:
    """Under bash, a leg that ends with time left passes the step and names the refresh.
    A leg of -1 ends before the first read, so the test waits for nothing."""
    code, _ = run_step(
        tmp_path,
        "refresh",
        "6",
        "6",
        "7",
        extra={"REFRESH_STATUS": "InProgress", "LEG": "-1"},
        stub=AWS_SLOW_STUB,
    )
    assert code == 0
    handed = outputs(tmp_path / "output")
    assert handed["again"] == "true" and handed["refresh"] == "r-1"
    assert handed["group"] == "ithildin-shadow-vm" and handed["limit"] == "4500"


def finish_after_a_handed_leg(
    tmp_path: Path,
    rollout_kind: str,
    then: dict[str, str] | None = None,
    named: str = "7",
) -> tuple[int, list[list[str]]]:
    """Run `Roll the VM out` with a leg that ends at once, then `Finish rolling the VM out`
    with its own `${{ }}` settings read from what the first step wrote, as GitHub reads them.
    So a renamed output fails here rather than reaching the job as an empty value."""
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    before = "0" if rollout_kind == "create" else "6"
    code, _ = run_step(first, rollout_kind, before, named, "7", extra={"LEG": "-1"})
    assert code == 0
    written = outputs(first / "output")
    resolved = {}
    for key, value in step("Finish rolling the VM out")["env"].items():
        found = re.fullmatch(r"\$\{\{ steps\.(\w+)\.outputs\.(\w+) \}\}", str(value))
        if not found:
            continue
        source, name = found.groups()
        if source == "vm":
            assert name in ("rollout", "before"), name
            resolved[key] = rollout_kind if name == "rollout" else before
        else:
            assert source == "roll", value
            # GitHub reads an output nobody wrote as empty, which a create's `refresh` is.
            assert name in written or (name == "refresh" and rollout_kind == "create"), name
            resolved[key] = written.get(name, "")
    condition = re.fullmatch(
        r"steps\.roll\.outputs\.(\w+) == '(\w+)'", step("Finish rolling the VM out")["if"]
    )
    assert written[condition.group(1)] == condition.group(2)
    return run_step(
        second,
        rollout_kind,
        before,
        named,
        "7",
        name="Finish rolling the VM out",
        extra={**resolved, **(then or {})},
        stub=AWS_SLOW_STUB,
    )


@pytest.mark.parametrize("status", ["RollbackSuccessful", "Failed"])
def test_a_refresh_that_fails_in_the_finishing_step_fails_it(tmp_path: Path, status) -> None:
    code, _ = finish_after_a_handed_leg(tmp_path, "refresh", then={"REFRESH_STATUS": status})
    assert code != 0


def test_a_finishing_step_past_the_limit_fails_without_checking(tmp_path: Path) -> None:
    # Waited past the limit, so the leg ends before any read. A VM still coming up with time
    # left is the fake-clock case of the second leg's own test.
    then = {"WAITED": "4600"}
    code, calls = finish_after_a_handed_leg(tmp_path, "create", then=then)
    assert code != 0
    assert "describe-launch-templates" not in [c[1] for c in calls]


def test_a_create_whose_refresh_outlasts_the_first_leg_is_followed_by_its_id(
    tmp_path: Path,
) -> None:
    """The first VM comes up, its refresh starts and is still running at the leg's end, so
    the finishing step waits on that refresh and starts no second one."""
    handed = {
        "GROUP": "ithildin-shadow-vm",
        "TEMPLATE": "lt-1",
        "VERSION": "7",
        "LIMIT": "4500",
        "WAITED": "2900",
        "REFRESH": "r-1",
    }
    # The group still names 6 while the refresh runs, so a check here would fail.
    code, calls = run_step(
        tmp_path, "create", "6", "6", "7", name="Finish rolling the VM out", extra=handed
    )
    assert code == 0
    assert [c[1] for c in calls] == ["describe-instance-refreshes"]
    assert calls[0][calls[0].index("--instance-refresh-ids") + 1] == "r-1"


def test_a_first_vm_that_comes_up_only_in_the_second_leg_is_checked_not_refreshed(
    tmp_path: Path,
) -> None:
    """No refresh starts after the first leg, so the window's bound holds. The check then
    fails on the older version, which the runbook's failed rollout clears."""
    code, calls = finish_after_a_handed_leg(tmp_path, "create", named="6")
    assert code != 0
    assert not [c for c in calls if c[1] == "start-instance-refresh"]


def test_the_finishing_step_follows_the_handed_refresh(tmp_path: Path) -> None:
    code, calls = finish_after_a_handed_leg(tmp_path, "refresh")
    assert code == 0
    assert [c[1] for c in calls] == ["describe-instance-refreshes"]
    assert calls[0][calls[0].index("--instance-refresh-ids") + 1] == "r-1"


@pytest.mark.parametrize("status", ["RollbackSuccessful", "Failed"])
def test_a_refresh_that_fails_within_the_first_leg_fails_the_step(tmp_path: Path, status) -> None:
    code, _ = run_step(
        tmp_path, "refresh", "6", "6", "7", extra={"REFRESH_STATUS": status}, stub=AWS_SLOW_STUB
    )
    assert code != 0
    assert "again" not in outputs(tmp_path / "output")


def test_the_step_hands_a_first_vm_still_coming_up_to_the_finishing_step(tmp_path: Path) -> None:
    code, calls = run_step(
        tmp_path,
        "create",
        "0",
        "7",
        "7",
        extra={"LEG": "-1", "VM_STATE": "Pending:Wait"},
        stub=AWS_SLOW_STUB,
    )
    assert code == 0
    handed = outputs(tmp_path / "output")
    assert handed["again"] == "true" and handed["template"] == "lt-1"
    # The check waits for the finishing step, once the VM is in service.
    assert "describe-launch-templates" not in [c[1] for c in calls]


def test_each_wait_in_the_job_names_its_leg_or_what_the_first_leg_waited() -> None:
    """A wait with no leg, or a second leg that does not count the first, would run past
    one session of the apply role. The step tests end a leg at once, so they cannot see it."""
    roll = step("Roll the VM out")["run"]
    finish = step("Finish rolling the VM out")["run"]

    # Each command runs from its name to the next python3 call.
    def calls(run: str, command: str) -> list[str]:
        return [part.split("python3")[0] for part in run.split(command)[1:]]

    # A refresh after a first VM's wait has only what is left of the leg, and counts the
    # wait as part of the rollout's limit, so a handed wait still fits in one session.
    after_create, own = calls(roll, "vm_rollout.py refresh")
    assert '--leg "$((LEG - SECONDS))"' in after_create and '--waited "$SECONDS"' in after_create
    assert "--unless-named" in after_create and "|| code=$?" in after_create
    assert '--leg "$LEG"' in own and "|| code=$?" in own
    for line in calls(roll, "vm_rollout.py wait-create"):
        assert '--leg "$LEG"' in line and "|| code=$?" in line
    for command in ("vm_rollout.py wait-create", "vm_rollout.py wait-refresh"):
        for line in calls(finish, command):
            assert '--waited "$WAITED"' in line, command
    # No refresh starts after the first leg, which the window's bound counts on.
    assert not calls(finish, "vm_rollout.py refresh")


def test_the_finishing_step_waits_for_a_first_vm_and_checks(tmp_path: Path) -> None:
    code, calls = finish_after_a_handed_leg(tmp_path, "create")
    assert code == 0
    assert [c[1] for c in calls][-2:] == [
        "describe-launch-templates",
        "describe-auto-scaling-groups",
    ]


# -- paper's VM job ------------------------------------------------------------------------

PAPER_JOB = WORKFLOW["jobs"]["apply-paper-vm"]
# What tells paper's VM job's steps from shadow's apply job's, from the initialise step on.
TWIN = (
    ("infra/shadow", "infra/paper/vm"),
    ("AWS_SHADOW_APPLY_ROLE_ARN", "AWS_PAPER_VM_CHANGE_ROLE_ARN"),
    ("--environment shadow", "--environment paper"),
    ("shadow.tf", "paper-vm.tf"),
    ("TF_STATE_BUCKET_SHADOW", "TF_STATE_BUCKET_PAPER"),
    ("SHADOW_LAKE_BUCKET", "PAPER_LAKE_BUCKET"),
    ("host/shadow/", "host/paper/"),
    ("shadow's host files", "paper's host files"),
)


def paper_step(name: str) -> dict:
    found = [s for s in PAPER_JOB["steps"] if s.get("name") == name]
    assert len(found) == 1, name
    return found[0]


def test_papers_vm_job_runs_shadows_rollout_steps_with_papers_names() -> None:
    """From the initialise step on, every step is shadow's with paper's role, folder and
    secrets, so each test above that runs a shadow step under bash holds paper's too.

    Shadow's route guard has no twin, since infra/paper/vm holds no route, and shadow's plan
    alone passes the push topic's destination.
    """
    names = [s.get("name") for s in JOB["steps"]]
    shadows = [
        s
        for s in JOB["steps"][names.index("Initialise") :]
        if s.get("name")
        not in (
            "Refuse a plan that removes or disables a queue, rule, target or queue policy",
            # Paper's VM job reads main's head on every run, earlier, as HEAD_STEP below.
            "Refuse a re-run that is not main's head",
        )
    ]

    def as_paper(value: object) -> object:
        text = json.dumps(value)
        for a, b in TWIN:
            text = text.replace(a, b)
        return json.loads(text)

    expected = [as_paper(s) for s in shadows]
    plan_step = next(s for s in expected if s.get("name") == "Plan")
    del plan_step["env"]["TF_VAR_push_destination_arn"]
    papers = [s.get("name") for s in PAPER_JOB["steps"]]
    held = PAPER_JOB["steps"][papers.index("Initialise") :]
    assert held == expected
    assert not any("shadow" in json.dumps(s).lower() for s in PAPER_JOB["steps"])


def test_papers_vm_job_runs_in_paper_vm_only_when_the_push_reaches_the_vm() -> None:
    assert PAPER_JOB["name"] == "tofu apply (paper VM)"
    assert PAPER_JOB["environment"] == "paper-vm"
    assert PAPER_JOB["concurrency"] == {"group": "infra-paper-vm", "cancel-in-progress": False}
    groups = {job.get("concurrency", {}).get("group") for job in WORKFLOW["jobs"].values()} - {None}
    assert len(groups) == len([j for j in WORKFLOW["jobs"].values() if "concurrency" in j])
    assert "paper-vm-inputs" in PAPER_JOB["needs"]
    assert PAPER_JOB["if"].endswith("&& needs.paper-vm-inputs.outputs.changed == 'true'")
    assert PAPER_JOB["timeout-minutes"] == JOB["timeout-minutes"]
    assert PAPER_JOB["steps"][0]["with"]["fetch-depth"] == 0
    refuse = paper_step("Refuse an empty secret")["run"]
    for name in ("AWS_PAPER_VM_CHANGE_ROLE_ARN", "TF_STATE_BUCKET_PAPER", "PAPER_LAKE_BUCKET"):
        assert name in refuse


HEAD_STEP = "Refuse a commit that is not main's head"


def test_the_head_of_main_is_read_before_the_job_assumes_the_role() -> None:
    names = [s.get("name") or s.get("uses", "") for s in PAPER_JOB["steps"]]
    head = names.index(HEAD_STEP)
    first_role = next(i for i, n in enumerate(names) if "configure-aws-credentials" in n)
    assert 0 < head < first_role
    assert "if" not in paper_step(HEAD_STEP)


def run_head_step(tmp_path: Path, answer: str, code: int = 0) -> subprocess.CompletedProcess:
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "git").write_text(f"#!/bin/bash\nprintf '{answer}'\nexit {code}\n")
    (bin_ / "git").chmod(0o755)
    return subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", paper_step(HEAD_STEP)["run"]],
        env={"PATH": f"{bin_}:/usr/bin:/bin", "COMMIT": "a" * 40},
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_a_run_of_mains_head_goes_on(tmp_path: Path) -> None:
    assert run_head_step(tmp_path, "a" * 40 + "\\trefs/heads/main\\n").returncode == 0


def test_an_older_run_applies_nothing(tmp_path: Path) -> None:
    done = run_head_step(tmp_path, "b" * 40 + "\\trefs/heads/main\\n")
    assert done.returncode == 1
    assert "not main's head, so it applies nothing" in done.stdout
    assert "Apply paper's VM from main's head" in done.stdout


@pytest.mark.parametrize("code", [2, 128])
def test_a_head_that_cannot_be_read_applies_nothing_and_says_why(tmp_path: Path, code) -> None:
    # 2 is what --exit-code returns where main matches no ref, and 128 a failed connection.
    done = run_head_step(tmp_path, "", code=code)
    assert done.returncode == 1
    assert "did not say which commit is main's head, so this run applies nothing" in done.stdout
    assert "not main's head" not in done.stdout
    assert "Apply paper's VM from main's head" in done.stdout


#: The deploy and the promotion jobs check `main`'s head in a step of their own before their
#: role, as paper's VM job does, so each runs here under the same stand-in `git`.
HEAD_CHECKED_ELSEWHERE = {
    ("publish.yml", "deploy"): "deploys nothing to shadow",
    ("promote.yml", "promote"): "promotes nothing",
}


def _head_step_of(workflow: str, job: str) -> str:
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / workflow).read_text())["jobs"]
    return next(s for s in jobs[job]["steps"] if s.get("name") == HEAD_STEP)["run"]


def _run(tmp_path: Path, script: str, answer: str, code: int = 0) -> subprocess.CompletedProcess:
    bin_ = tmp_path / "bin"
    bin_.mkdir(parents=True)
    (bin_ / "git").write_text(f"#!/bin/bash\nprintf '{answer}'\nexit {code}\n")
    (bin_ / "git").chmod(0o755)
    return subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        env={"PATH": f"{bin_}:/usr/bin:/bin", "COMMIT": "a" * 40},
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize("where", sorted(HEAD_CHECKED_ELSEWHERE))
def test_the_deploy_and_the_promotion_go_on_only_at_main_s_head(tmp_path: Path, where) -> None:
    script, what = _head_step_of(*where), HEAD_CHECKED_ELSEWHERE[where]
    assert _run(tmp_path / "head", script, "a" * 40 + "\\trefs/heads/main\\n").returncode == 0
    older = _run(tmp_path / "older", script, "b" * 40 + "\\trefs/heads/main\\n")
    assert older.returncode == 1
    assert f"the run's commit is not main's head, so it {what}" in older.stdout
    for code in (2, 128):
        unread = _run(tmp_path / f"unread-{code}", script, "", code=code)
        assert unread.returncode == 1
        assert f"did not say which commit is main's head, so this run {what}" in unread.stdout
        assert "not main's head" not in unread.stdout


def test_an_older_run_is_told_to_rerun_the_newest_or_dispatch(tmp_path: Path) -> None:
    said = run_head_step(tmp_path, "b" * 40 + "\\trefs/heads/main\\n").stdout
    assert "Re-run the newest run's paper VM job, or dispatch a run from main" in said


def test_the_cli_classifies_for_the_environment_it_is_given(monkeypatch, capsys) -> None:
    """The workflow pipes the plan into `classify --environment paper`, which must reach it."""
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(plan(group=["delete"]))))
    with pytest.raises(SystemExit) as error:
        rollout.main(["classify", "--environment", "paper"])
    assert '"Roll back a bad apply on paper"' in str(error.value)


def test_a_refresh_with_no_new_version_checks_for_the_environment(capsys) -> None:
    """With no new version the refresh only checks, and a failed check names paper's steps."""
    done = rollout.refresh(
        "g", "lt-1", "6", 60, described("5", "6", capacity=0), before=6, environment="paper"
    )
    assert done == 1
    assert "'Clear a failed VM rollout on paper'" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["classify", "refresh", "check"])
def test_each_command_that_prints_steps_requires_an_environment(command) -> None:
    argv = {
        "classify": ["classify"],
        "refresh": [
            "refresh",
            "--group",
            "g",
            "--template",
            "lt",
            "--version",
            "6",
            "--limit",
            "9",
        ],
        "check": ["check", "--group", "g", "--template", "lt"],
    }[command]
    with pytest.raises(SystemExit) as error:
        rollout.main(argv)
    assert error.value.code == 2


def test_papers_machine_names_the_group_and_hook_its_call_makes() -> None:
    """host/paper/machine.toml names what infra/paper/vm's prefix makes in infra/modules/vm."""
    machine = tomllib.loads((ROOT / "host" / "paper" / "machine.toml").read_text())
    call = (ROOT / "infra" / "paper" / "vm" / "vm.tf").read_text()
    module = (ROOT / "infra" / "modules" / "vm" / "vm.tf").read_text()
    (prefix,) = re.findall(r'name_prefix\s*=\s*"([^"]+)"', call)
    assert 'vm_name = "${var.name_prefix}-vm"' in module
    assert 'vm_hook = "${var.name_prefix}-launch"' in module
    assert (machine["group"], machine["hook"]) == (f"{prefix}-vm", f"{prefix}-launch")


def test_a_refusal_names_papers_job_and_papers_rollback() -> None:
    with pytest.raises(SystemExit) as error:
        rollout.classify(plan(group=["delete"]), "paper")
    said = str(error.value)
    assert "which paper's VM job may not do" in said
    assert '"Roll back a bad apply on paper"' in said and "shadow" not in said


def test_each_runbook_heading_the_rollout_names_exists() -> None:
    runbook = (ROOT / "docs" / "what-a-person-runs.md").read_text()
    headings = set(re.findall(r"^#{2,5} (.+)$", runbook, re.MULTILINE))
    for job in rollout.JOBS.values():
        assert job.rollback in headings and job.clear in headings, job


def test_a_failed_rollout_on_paper_names_papers_steps(capsys) -> None:
    assert rollout.check("g", "lt-1", described("5", "6", capacity=0), environment="paper") == 1
    assert "'Clear a failed VM rollout on paper'" in capsys.readouterr().err


def test_a_template_change_on_a_group_of_no_vm_refreshes_it() -> None:
    """Paper's group holds no VM until its start, while a change to host/paper/ makes a new
    template version. Its plan reads as a refresh, as on a group with a VM."""
    group = {
        "address": rollout.GROUP,
        "change": {
            "actions": ["no-op"],
            "before": {"max_size": 0},
            "after": {"max_size": 0},
        },
    }
    template = {
        "address": rollout.TEMPLATE,
        "change": {"actions": ["update"], "before": {"latest_version": 3}},
    }
    assert rollout.classify({"resource_changes": [group, template]}, "paper") == ("refresh", 3)


def test_a_refresh_of_a_group_of_no_vm_passes_only_once_the_group_names_the_new_version() -> None:
    """No run has measured a refresh of a group with no VM, so these are stand-in answers.

    Where AWS ends the refresh `Successful` and the group then names the new version, the
    next apply's check passes. Where the group still names the old one, every later apply
    fails until it does, so a refresh that does not move an empty group fails closed.
    """
    clock = Clock()
    aws = refreshing("Successful")
    # A capacity of 0 is a maximum of 0, which the rollout never raises.
    aws.answers["describe-auto-scaling-groups"] = [sized(0, 0)]
    assert rollout.refresh("g", "lt-1", "4", 4500, aws, clock, clock.sleep, before=3) == 0
    assert clock.now == 0
    assert [c[1] for c in aws.calls] == [
        "describe-auto-scaling-groups",
        "start-instance-refresh",
        "describe-instance-refreshes",
    ]
    moved = described("4", "4", capacity=0, healthy=0)
    assert rollout.check("g", "lt-1", moved, environment="paper") == 0
    left = described("3", "4", capacity=0, healthy=0)
    assert rollout.check("g", "lt-1", left, environment="paper") == 1


RERUN_STEP = "Refuse a re-run that is not main's head"


def _watched_pathspec() -> str:
    """on.push.paths as a git pathspec, `x/**` as `x` and `!x/**/*.md` as an exclude glob."""
    triggers = WORKFLOW.get("on", WORKFLOW.get(True))
    spec = []
    for path in triggers["push"]["paths"]:
        if path.startswith("!"):
            # Only `x/**/*.md` translates to a git exclude.
            assert re.fullmatch(r"![\w.-]+/\*\*/\*\.md", path), path
            spec.append(f":(exclude,glob){path[1:]}")
        else:
            # A positive pattern after a `!` one would undo it on GitHub for what both match.
            excluded = [
                p.removeprefix(":(exclude,glob)").split("/")[0] for p in spec if p[0] == ":"
            ]
            assert path.split("/")[0] not in excluded, path
            assert re.fullmatch(r"[\w./-]+?(/\*\*)?", path) and "*" not in path.removesuffix(
                "/**"
            ), path
            spec.append(path.removesuffix("/**"))
    plain = [p for p in spec if not p.startswith(":")]
    return " ".join([*plain, *(p for p in spec if p.startswith(":"))])


@pytest.mark.parametrize("job", ["apply", "apply-shadow", "apply-paper"])
def test_every_run_of_an_apply_reads_main_s_head_before_its_role(tmp_path: Path, job: str) -> None:
    # A push's first attempt included: an older merge's run can join the job's
    # concurrency group after a newer one applied, once its validate jobs finish.
    steps = WORKFLOW["jobs"][job]["steps"]
    names = [s.get("name") for s in steps]
    step = steps[names.index(RERUN_STEP)]
    first_role = next(
        i for i, s in enumerate(steps) if "configure-aws-credentials" in s.get("uses", "")
    )
    assert names.index(RERUN_STEP) < first_role
    assert "if" not in step
    environment = "test" if job == "apply" else job.removeprefix("apply-")
    same, other = "a" * 40, "b" * 40
    for head, fetched, differs, code, said in [
        (same, 0, 0, 0, ""),
        # An answer that exits 0 but names no commit refuses too.
        ("not-a-commit", 0, 0, 1, "did not say which commit is main's head"),
        # A later merge outside the watched paths starts no run, so this one applies.
        (other, 0, 0, 0, ""),
        (
            other,
            0,
            1,
            1,
            "since this run's commit, so it applies nothing to " + environment,
        ),
        (other, 1, 0, 1, f"could not be fetched, so this run applies nothing to {environment}"),
        # A diff that fails, such as on a commit git does not hold, refuses as a change does.
        (other, 0, 128, 1, f"since this run's commit, so it applies nothing to {environment}"),
        ("", 0, 0, 1, "did not say which commit is main's head"),
    ]:
        answer = head + "\\trefs/heads/main\\n" if head else ""
        bin_ = tmp_path / f"bin-{head[:1]}-{fetched}-{differs}"
        bin_.mkdir()
        log = bin_ / "calls"
        (bin_ / "git").write_text(
            "#!/bin/bash\n"
            f'echo "$*" >> {log}\n'
            'case "$1" in\n'
            f"  ls-remote) printf '{answer}'; exit {0 if head else 2} ;;\n"
            f"  fetch) exit {fetched} ;;\n"
            f"  diff) exit {differs} ;;\n"
            "esac\nexit 9\n"
        )
        (bin_ / "git").chmod(0o755)
        done = subprocess.run(
            ["bash", "-e", "-o", "pipefail", "-c", step["run"]],
            env={"PATH": f"{bin_}:/usr/bin:/bin", "COMMIT": same},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert done.returncode == code and said in done.stdout, (head, fetched, differs, done)
        calls = log.read_text() if log.exists() else ""
        if differs:
            # A bare dispatch would also start paper's VM job, which names no reviewer.
            assert (
                "gh workflow run infra.yml --ref main -f paper_vm=false, leaving out" in done.stdout
            )
            assert (
                "re-run it in the newest push's run that started an Infra run, and where no such"
                " run is newer than this one, or that re-run refuses too," in done.stdout
            )
        if head == other and fetched == 0:
            # The diff reads exactly the paths a push run watches, as on.push.paths names them.
            assert f"diff --quiet {same} {other} -- {_watched_pathspec()}" in calls


# -- a VM its hours have stopped -------------------------------------------------------------


def raised(aws: Aws) -> list[list[str]]:
    return [c for c in aws.calls if c[1] == "update-auto-scaling-group"]


def stopped(*later: dict, **more: list[dict]) -> Aws:
    """A group its hours have stopped, then as `later` says once the rollout raised it."""
    aws = refreshing("Successful")
    aws.answers["describe-auto-scaling-groups"] = [sized(0), *later]
    aws.answers["update-auto-scaling-group"] = [{}]
    return aws


def test_a_refresh_starts_a_vm_first_where_the_hours_hold_none() -> None:
    clock = Clock()
    aws = stopped(sized(1, 2, "Pending:Wait"), SERVING)
    assert rollout.refresh("g", "lt-1", "7", 4500, aws, clock, clock.sleep, before=6) == 0
    (call,) = raised(aws)
    assert call == [
        "autoscaling",
        "update-auto-scaling-group",
        "--auto-scaling-group-name",
        "g",
        "--desired-capacity",
        "1",
    ]
    names = [c[1] for c in aws.calls]
    # The refresh, which can roll back, starts only once that VM is in service.
    assert names.index("update-auto-scaling-group") < names.index("start-instance-refresh")
    assert clock.now == 2 * rollout.POLL


def test_a_refresh_goes_on_where_the_version_the_group_names_brings_no_vm_up() -> None:
    """That version may be the fault this apply mends, so waiting for it would end no outage."""
    clock = Clock()
    aws = stopped(sized(1, 2, "Pending:Wait"))
    assert rollout.refresh("g", "lt-1", "7", 4500, aws, clock, clock.sleep, before=6) == 0
    assert rollout.STARTING <= clock.now <= rollout.STARTING + rollout.POLL
    assert "start-instance-refresh" in [c[1] for c in aws.calls]


def test_the_time_a_refresh_waits_for_a_vm_counts_against_its_limit() -> None:
    clock = Clock()
    aws = stopped(sized(1, 2, "Pending:Wait"))
    aws.answers["describe-instance-refreshes"] = [{"InstanceRefreshes": [{"Status": "InProgress"}]}]
    assert rollout.refresh("g", "lt-1", "7", 2000, aws, clock, clock.sleep, before=6) == 1
    assert 2000 <= clock.now <= 2000 + 2 * rollout.POLL


def test_the_time_a_refresh_waits_for_a_vm_counts_against_its_leg(tmp_path, monkeypatch) -> None:
    """The leg ends before the apply role's hour does, whatever the wait for a VM took."""
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    clock = Clock()
    aws = stopped(sized(1, 2, "Pending:Wait"))
    aws.answers["describe-instance-refreshes"] = [{"InstanceRefreshes": [{"Status": "InProgress"}]}]
    found = rollout.refresh("g", "lt-1", "7", 4500, aws, clock, clock.sleep, before=6, leg=2900)
    assert found == rollout.STILL_WAITING
    assert 2900 <= clock.now <= 2900 + 2 * rollout.POLL


def test_a_create_raises_a_group_its_hours_hold_at_none() -> None:
    """A capacity back from 0 moves the group's maximum alone, so nothing else starts a VM."""
    clock = Clock()
    aws = stopped(SERVING)
    assert rollout.wait_create("g", 300, aws, clock, clock.sleep) == 0
    assert len(raised(aws)) == 1


def test_a_stop_that_falls_inside_the_wait_is_raised_again() -> None:
    clock = Clock()
    # The VM the stop is ending still reads as in service, and does not count.
    aws = stopped(sized(1, 2, "Pending:Wait"), sized(0, 2, "InService"), SERVING)
    assert rollout.wait_create("g", 300, aws, clock, clock.sleep) == 0
    assert len(raised(aws)) == 2 and clock.now == 3 * rollout.POLL


def test_a_check_passes_a_group_its_hours_stopped_and_starts_nothing() -> None:
    aws = described("5", "5", capacity=0, healthy=0)
    assert rollout.check("g", "lt-1", aws) == 0
    assert not raised(aws)


@pytest.mark.parametrize("later", [SERVING, sized(0)])
def test_a_check_waits_for_a_vm_the_hours_are_starting(later) -> None:
    """An apply can land as the start action runs, or as the stop does."""
    clock = Clock()
    aws = described("5", "5", healthy=0)
    aws.answers["describe-auto-scaling-groups"] += [sized(1, 2, "Pending:Wait"), later]
    assert rollout.check("g", "lt-1", aws, clock=clock, sleep=clock.sleep) == 0
    assert clock.now == rollout.POLL
    assert not raised(aws)


def bounds(before: tuple[int, int], after: tuple[int, int]) -> dict:
    names = ("min_size", "max_size")
    change = {
        "actions": ["update"],
        "before": {**dict(zip(names, before, strict=True)), "desired_capacity": 0},
        "after": {**dict(zip(names, after, strict=True)), "desired_capacity": 0},
    }
    return {"resource_changes": [{"address": rollout.GROUP, "change": change}]}


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        # The change that first sets the hours, which leaves a running VM as it is.
        ((1, 2), (0, 2), "none"),
        # Back to all day and night, which AWS answers by starting a VM.
        ((0, 2), (1, 2), "create"),
        # Taken down, and back.
        ((0, 2), (0, 0), "none"),
        ((0, 0), (0, 2), "create"),
    ],
)
def test_the_plan_reads_the_groups_bounds(before, after, expected) -> None:
    assert rollout.classify(bounds(before, after)) == (expected, 0)
