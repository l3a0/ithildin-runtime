"""Roll shadow's VM out after an apply: wait for the first VM, or start a refresh and wait.

infra/shadow's group never writes its launch template, because hashicorp/aws 6.73.0 would
change the group's template before it starts the refresh, and a refresh rolls back only to
the version the group named before it started. So the shadow apply job does four things.

1. `classify` reads the job's saved plan, as `tofu show -json` prints it, and prints what
   the apply will do to the VM, `create`, `refresh` or `none`, and the template's newest
   version before the apply. `create` is a plan that creates the group or raises its
   capacity, and `refresh` one that changes the launch template of a group that exists.
   It refuses a plan that deletes or replaces the group or the template, which the apply
   role could not carry out.
2. `wait-create` waits, after such an apply, until the group's VM is in service, which it
   is only once the VM completed its launch hook.
3. `refresh` starts an instance refresh when the apply made a newer template version than
   the plan saw, with that version as its desired configuration, automatic rollback and a
   maximum healthy percentage of 200, and waits for it to end. It fails unless AWS reports
   it `Successful`. A change to the template's tags alone makes no version, and then it
   only checks, as `check` does.
4. `check`, after every other apply, fails unless the group names the template's newest
   version and, where its capacity is above 0, holds a healthy VM in service. So a
   rollout that failed, rolled back, timed out or never started keeps failing every later
   shadow apply until a merge makes a newer version that rolls out. It never starts a
   refresh itself, because the newest version may be one a refresh already rolled back.
   It also runs after `wait-create`, so an apply that raises the capacity and changes the
   template in one plan fails rather than passing on the older version.

Each wait fails at its limit, past the launch hook's heartbeat, so a VM that never comes
up fails the job, which GitHub emails to the owner. Until #11 routes Auto Scaling's events
to the push topic, that failed job is the only signal of a failed refresh on shadow.

The repository is public, so nothing printed names an account, an ARN or an instance.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections.abc import Callable, Sequence

GROUP = "aws_autoscaling_group.vm"
TEMPLATE = "aws_launch_template.vm"
POLL = 30.0
# AWS's terminal states of an instance refresh.
ENDED = {"Successful", "Failed", "Cancelled", "RollbackSuccessful", "RollbackFailed"}

Aws = Callable[[Sequence[str]], dict]


def aws(args: Sequence[str]) -> dict:
    done = subprocess.run(
        ["aws", *args, "--output", "json"], capture_output=True, text=True, check=False
    )
    if done.returncode != 0:
        # AWS's message can name the account, so only the call is said.
        raise SystemExit(f"aws {args[0]} {args[1]} failed with exit code {done.returncode}")
    return json.loads(done.stdout or "{}")


def classify(plan: dict) -> tuple[str, int]:
    """What the plan does to the VM, and the template's newest version before it."""
    changes = {
        change["address"]: change["change"]
        for change in plan.get("resource_changes", [])
        if change["address"] in (GROUP, TEMPLATE)
    }
    for address, change in changes.items():
        if "delete" in change["actions"]:
            raise SystemExit(f"the plan deletes or replaces {address}, which no apply may do")
    before = (changes.get(TEMPLATE, {}).get("before") or {}).get("latest_version") or 0
    group = changes.get(GROUP, {})
    if "create" in group.get("actions", []):
        return "create", int(before)
    capacity = [(group.get(k) or {}).get("desired_capacity") or 0 for k in ("before", "after")]
    if group.get("actions") == ["update"] and capacity[1] > capacity[0]:
        return "create", int(before)
    if changes.get(TEMPLATE, {}).get("actions") == ["update"]:
        return "refresh", int(before)
    return "none", int(before)


def check(group: str, template: str, call: Aws = aws) -> int:
    """Fail unless the group runs the template's newest version, with a VM in service."""
    groups = call(
        ["autoscaling", "describe-auto-scaling-groups", "--auto-scaling-group-names", group]
    ).get("AutoScalingGroups", [])
    found = call(["ec2", "describe-launch-templates", "--launch-template-ids", template])
    templates = found.get("LaunchTemplates", [])
    named = str(groups[0].get("LaunchTemplate", {}).get("Version", "")) if groups else ""
    newest = str(templates[0].get("LatestVersionNumber", "")) if templates else ""
    if not named or not newest:
        print(f"{group}: the group's or the template's version could not be read", file=sys.stderr)
        return 1
    if named != newest:
        print(
            f"{group}: runs version {named}, not the template's newest, {newest}. A refresh "
            "to it failed, rolled back, is still running or never started. "
            "docs/what-a-person-runs.md's 'Clear a failed VM rollout' says what to do",
            file=sys.stderr,
        )
        return 1
    if groups[0].get("DesiredCapacity", 0) > 0 and not in_service(group, call):
        print(f"{group}: runs version {newest}, and no VM is in service", file=sys.stderr)
        return 1
    print(f"{group}: runs the template's newest version, {newest}")
    return 0


def in_service(group: str, call: Aws) -> bool:
    found = call(
        ["autoscaling", "describe-auto-scaling-groups", "--auto-scaling-group-names", group]
    )
    groups = found.get("AutoScalingGroups", [])
    return bool(groups) and any(
        i.get("LifecycleState") == "InService" and i.get("HealthStatus") == "Healthy"
        for i in groups[0].get("Instances", [])
    )


def wait_create(
    group: str,
    limit: float,
    call: Aws = aws,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    start = clock()
    while clock() - start <= limit:
        if in_service(group, call):
            print(f"{group}: its first VM is in service")
            return 0
        sleep(POLL)
    print(f"{group}: no VM came into service within {int(limit)} seconds", file=sys.stderr)
    return 1


def refresh(
    group: str,
    template: str,
    version: str,
    limit: float,
    call: Aws = aws,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    before: int | None = None,
) -> int:
    if not version.isdigit():
        raise SystemExit(f"the refresh names no numbered template version: {version!r}")
    if before is not None and int(version) <= before:
        print(f"{group}: the apply made no new template version, so no refresh starts")
        return check(group, template, call)
    desired = {"LaunchTemplate": {"LaunchTemplateId": template, "Version": version}}
    preferences = {"AutoRollback": True, "MinHealthyPercentage": 100, "MaxHealthyPercentage": 200}
    started = call(
        [
            "autoscaling",
            "start-instance-refresh",
            "--auto-scaling-group-name",
            group,
            "--desired-configuration",
            json.dumps(desired),
            "--preferences",
            json.dumps(preferences),
        ]
    )
    refresh_id = started["InstanceRefreshId"]
    print(f"{group}: started a refresh to template version {version}")
    start = clock()
    status = "Pending"
    while clock() - start <= limit:
        found = call(
            [
                "autoscaling",
                "describe-instance-refreshes",
                "--auto-scaling-group-name",
                group,
                "--instance-refresh-ids",
                refresh_id,
            ]
        )
        refreshes = found.get("InstanceRefreshes", [])
        status = refreshes[0].get("Status", "unknown") if refreshes else "unknown"
        if status in ENDED:
            break
        sleep(POLL)
    else:
        print(f"{group}: the refresh had not ended within {int(limit)} seconds", file=sys.stderr)
        return 1
    if status != "Successful":
        print(f"{group}: the refresh ended {status}", file=sys.stderr)
        return 1
    print(f"{group}: the refresh to template version {version} succeeded")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("classify", help="read a plan's JSON on standard input")
    waiting = sub.add_parser("wait-create")
    waiting.add_argument("--group", required=True)
    waiting.add_argument("--limit", type=float, required=True)
    rolling = sub.add_parser("refresh")
    rolling.add_argument("--group", required=True)
    rolling.add_argument("--template", required=True)
    rolling.add_argument("--version", required=True)
    rolling.add_argument("--limit", type=float, required=True)
    rolling.add_argument("--before", type=int, default=None)
    checking = sub.add_parser("check")
    checking.add_argument("--group", required=True)
    checking.add_argument("--template", required=True)
    args = parser.parse_args(argv)
    if args.command == "classify":
        print(*classify(json.load(sys.stdin)))
        return 0
    if args.command == "wait-create":
        return wait_create(args.group, args.limit)
    if args.command == "check":
        return check(args.group, args.template)
    return refresh(args.group, args.template, args.version, args.limit, before=args.before)


if __name__ == "__main__":
    sys.exit(main())
