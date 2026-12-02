"""Roll shadow's VM out after an apply: wait for the first VM, or start a refresh and wait.

infra/shadow's group never writes its launch template, because hashicorp/aws 6.73.0 would
change the group's template before it starts the refresh, and a refresh rolls back only to
the version the group named before it started. So the shadow apply job does three things.

1. `classify` reads the job's saved plan, as `tofu show -json` prints it, and says what
   the apply will do to the VM: `create` where it creates the group, `refresh` where it
   changes the launch template of a group that exists, which makes a new numbered
   version, and `none` otherwise. It refuses a plan that deletes or replaces the group or
   the template. It reads the plan, never the template's newest version against the
   group's, because after a refresh rolls back the newest version is the failed one, and
   comparing would start it again on the next apply.
2. `wait-create` waits, after the apply that created the group, until the group's VM is
   in service, which it is only once the VM completed its launch hook.
3. `refresh` starts an instance refresh with the version the apply made as its desired
   configuration, with automatic rollback and a maximum healthy percentage of 200, and
   waits for it to end. It fails unless AWS reports it `Successful`.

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


def classify(plan: dict) -> str:
    actions = {
        change["address"]: change["change"]["actions"]
        for change in plan.get("resource_changes", [])
        if change["address"] in (GROUP, TEMPLATE)
    }
    for address, did in actions.items():
        if "delete" in did:
            raise SystemExit(f"the plan deletes or replaces {address}, which no apply may do")
    if "create" in actions.get(GROUP, []):
        return "create"
    if actions.get(TEMPLATE) == ["update"]:
        return "refresh"
    return "none"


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
) -> int:
    if not version.isdigit():
        raise SystemExit(f"the refresh names no numbered template version: {version!r}")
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
    args = parser.parse_args(argv)
    if args.command == "classify":
        print(classify(json.load(sys.stdin)))
        return 0
    if args.command == "wait-create":
        return wait_create(args.group, args.limit)
    return refresh(args.group, args.template, args.version, args.limit)


if __name__ == "__main__":
    sys.exit(main())
