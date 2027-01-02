"""Roll an environment's VM out after an apply: wait for its first VM, or refresh and wait.

infra/modules/vm's group never writes its launch template, because hashicorp/aws 6.73.0
would change the group's template before it starts the refresh, and a refresh rolls back
only to the version the group named before it started. So the job that applies the VM,
shadow's apply job or paper's VM job, does four things, each under `--environment`, which
names the job and the runbook's steps in what it prints.

1. `classify` reads the job's saved plan, as `tofu show -json` prints it, and prints what
   the apply will do to the VM, `create`, `refresh` or `none`, and the template's newest
   version before the apply. It reads the group's bounds rather than its size, because the
   VM's hours move the size and the configuration does not state it. `create` is a plan that
   creates a group that may hold a VM, or raises a bound, as a capacity back from 0 and a
   return to all day and night do. A bound the plan does not know yet counts as raised.
   `refresh` is one that changes the launch template of a group that exists. A group the
   plan creates at a capacity of 0, which is a maximum of 0, reads as `none`, since no VM
   comes to wait for.
   It refuses a plan that deletes, replaces or forgets the group, the template or a
   resource of the VM's network. The VM change credential could not carry out a delete, and a forget
   leaves the old one running outside the state, beside a new one where the plan also
   creates it. Its error has one line for each address it refuses.
2. `wait-create` waits, after such an apply, until the group's VM is in service, which it
   is only once the VM completed its launch hook. Outside the VM's hours the group holds no
   VM, so it raises the group's size to 1 first. That VM runs until the group's next stop, or on
   paper until its night's work is done. On paper this takes `STARTING` seconds or more, as
   `evenly` says.
3. `refresh` starts an instance refresh when the apply made a newer template version than
   the plan saw, with that version as its desired configuration, automatic rollback and a
   maximum healthy percentage of 200, and waits for it to end. It fails unless AWS reports
   it `Successful`. Where no VM is in service, as outside the VM's hours, it first raises
   the group's size to 1 and gives that VM `STARTING` seconds. So a bad template or image
   fails and rolls back at the merge rather than at the next morning's start. It refreshes
   after that time whether or not the VM came up, because the version the group names may be
   the fault the apply mends. On paper it gives those seconds whether or not a VM is in
   service, as `evenly` says, so the job's public log is the same either way
   where the VM comes up in that time. A group at a
   capacity of 0 may hold no VM, so it is refreshed as it is. No run has yet measured that,
   and since `check` fails until the group names the newest version, a refresh that does not
   move such a group fails closed. A change to the template's tags alone makes no version,
   and then it only checks, as `check` does.
4. `check`, after every other apply, fails unless the group names the template's newest
   version and, where its size is above 0, holds a healthy VM in service. A VM the hours have
   just started is given `STARTING` seconds to get there. So a
   rollout that failed, rolled back, timed out or never started keeps failing every later
   apply of that environment's VM until a merge makes a newer version that rolls out. It
   never starts a refresh itself, because the newest version may be one a refresh already
   rolled back.
   After `wait-create`, `refresh` runs in its place. The first VM starts on the version the
   group names, so an apply that raises the capacity and changes the template in one plan
   refreshes that VM to the version the apply made. Where the apply made no new version,
   or the group already names it, as a group the plan created does, it only checks.

Each wait fails at its limit, past the launch hook's heartbeat, so a VM that never comes
up fails the job, which GitHub emails to the owner. That limit is longer than one session
of the apply role, which lasts an hour at most, so the job waits in two legs and renews its
credentials before each. A wait given `--leg` stops at the end of it while time is left,
writes `again`, how long it has waited and, for a refresh, the refresh's id as the step's
outputs, and exits with `STILL_WAITING`. The job's next step renews the credentials and
waits for the rest of the limit, `--waited` saying how much is gone, with `wait-create` or
`wait-refresh`. Until #11 routes Auto Scaling's events to the push topic, that failed job is
the only signal of a failed refresh.

The repository is public, so nothing printed names an account, an ARN or an instance.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from typing import NamedTuple

# The addresses infra/shadow's and infra/paper/vm's calls of infra/modules/vm give the group
# and the template. tests/test_vm_rollout.py holds them to both calls.
GROUP = "module.vm.aws_autoscaling_group.vm"
TEMPLATE = "module.vm.aws_launch_template.vm"
# Every kind infra/modules/vm declares that leaves the state only by a delete: the VM's
# network, its template, its group and the group's two timers. The VM change credential may
# delete none of them, so a plan that deletes, replaces or forgets one is refused at any
# address, before the apply creates anything. A later change that drops or mistypes a moved
# block then stops here rather than part way through the apply. A revert of the move into
# infra/modules/vm keeps this, as docs/what-a-person-runs.md's "Roll back a bad apply on
# shadow" says. tests/test_vm_rollout.py holds the list to the module. The image build's
# records are left out: they leave the state by a forget, as they are meant to.
KINDS = (
    "aws_vpc",
    "aws_internet_gateway",
    "aws_subnet",
    "aws_route_table",
    "aws_route_table_association",
    "aws_vpc_endpoint",
    "aws_security_group",
    "aws_launch_template",
    "aws_autoscaling_group",
    "aws_autoscaling_schedule",
)
# The actions a plan may take on a resource of those kinds. A delete, a replace and a
# forget are each refused.
ALLOWED = {"no-op", "read", "create", "update"}
POLL = 30.0
# How long `check` and `refresh` wait for a VM the group is starting, such as one the hours
# started as the apply ran. A VM's provisioning takes minutes.
STARTING = 900.0
# AWS's terminal states of an instance refresh.
ENDED = {"Successful", "Failed", "Cancelled", "RollbackSuccessful", "RollbackFailed"}
# The exit code of a wait whose leg ended while its limit had time left, EX_TEMPFAIL.
STILL_WAITING = 75
# An AWS CLI error names its code in parentheses, as in "An error occurred (ExpiredToken)
# when calling ...". The code names no account, while the rest of the message can.
# A code is a name, or an HTTP status of three digits, so no account id can match.
# The newer CLI puts "aws: [ERROR]: " before it, so the pattern holds to no line's start.
ERROR_CODE = re.compile(r"An error occurred \(([A-Za-z][A-Za-z0-9.]*|\d{3})\)")

Aws = Callable[[Sequence[str]], dict]


class Job(NamedTuple):
    """The job that applies an environment's VM, and the runbook's steps it points to."""

    name: str
    # docs/what-a-person-runs.md's heading for a plan the rollout refuses.
    rollback: str
    # Its heading for a rollout that failed.
    clear: str


# tests/test_vm_rollout.py holds each heading to the runbook.
JOBS = {
    "shadow": Job(
        "shadow's apply job", "Roll back a bad apply on shadow", "Clear a failed VM rollout"
    ),
    "paper": Job(
        "paper's VM job", "Roll back a bad apply on paper", "Clear a failed VM rollout on paper"
    ),
}


def aws(args: Sequence[str]) -> dict:
    done = subprocess.run(
        ["aws", *args, "--output", "json"], capture_output=True, text=True, check=False
    )
    if done.returncode != 0:
        # AWS's message can name the account, so only the call and AWS's error code are said.
        found = ERROR_CODE.search(done.stderr or "")
        code = f", {found.group(1)}" if found else ""
        raise SystemExit(f"aws {args[0]} {args[1]} failed with exit code {done.returncode}{code}")
    return json.loads(done.stdout or "{}")


def refusal(change: dict, environment: str = "shadow") -> str:
    """The error line for a change the environment's VM job may not make, as GitHub shows it."""
    actions = change["change"]["actions"]
    if "forget" in actions:
        done = "forgets"
    elif "delete" in actions and "create" in actions:
        done = "replaces"
    elif "delete" in actions:
        done = "deletes"
    else:
        done = "plans " + ", ".join(actions) + " on"
    what = change["address"]
    if change.get("deposed"):
        what = f"the old object an unfinished replacement left at {what}"
    job = JOBS[environment]
    return (
        f"::error::the plan {done} {what}, which {job.name} may not do."
        f' docs/what-a-person-runs.md\'s "{job.rollback}" says why, and what to do'
    )


def classify(plan: dict, environment: str = "shadow") -> tuple[str, int]:
    """What the plan does to the VM, and the template's newest version before it."""
    # Every refused address gets its own line, so one run names all the owner must clear.
    refused = [
        refusal(change, environment)
        for change in plan.get("resource_changes", [])
        if (change.get("type") in KINDS or change["address"] in (GROUP, TEMPLATE))
        and not set(change["change"]["actions"]) <= ALLOWED
    ]
    if refused:
        raise SystemExit("\n".join(refused))
    changes = {
        change["address"]: change["change"]
        for change in plan.get("resource_changes", [])
        if change["address"] in (GROUP, TEMPLATE)
    }
    before = (changes.get(TEMPLATE, {}).get("before") or {}).get("latest_version") or 0
    group = changes.get(GROUP, {})
    if "create" in group.get("actions", []):
        # A group the plan creates with a maximum it states as 0 has no VM to wait for, and
        # it names the template's newest version from the start, so check passes on it
        # whatever the template does. A maximum the plan does not know yet is absent from
        # after, and counts as a VM.
        stated = (group.get("after") or {}).get("max_size")
        return ("none" if stated == 0 else "create"), int(before)
    if group.get("actions") == ["update"]:
        for bound in ("min_size", "max_size"):
            was, now = ((group.get(k) or {}).get(bound) or 0 for k in ("before", "after"))
            unknown = (group.get("after_unknown") or {}).get(bound) is True
            # As for a create, a bound the plan does not know yet counts as raised from 0.
            if now > was or (unknown and was == 0):
                return "create", int(before)
    if changes.get(TEMPLATE, {}).get("actions") == ["update"]:
        return "refresh", int(before)
    return "none", int(before)


class Versions(NamedTuple):
    """The launch template versions AWS holds for one VM group, each "" where none is read."""

    # The version the group names.
    named: str
    # The template's newest version.
    newest: str
    # The version each of the group's VMs was launched from.
    running: tuple[str, ...]


def versions(group: str, template: str, call: Aws = aws) -> Versions:
    """Read the group's and the template's versions. check and infra/ci/drift.py both use it."""
    groups = call(
        ["autoscaling", "describe-auto-scaling-groups", "--auto-scaling-group-names", group]
    ).get("AutoScalingGroups", [])
    templates = call(["ec2", "describe-launch-templates", "--launch-template-ids", template]).get(
        "LaunchTemplates", []
    )
    first = groups[0] if groups else {}
    return Versions(
        named=str(first.get("LaunchTemplate", {}).get("Version", "")),
        newest=str(templates[0].get("LatestVersionNumber", "")) if templates else "",
        running=tuple(
            str(vm.get("LaunchTemplate", {}).get("Version", ""))
            for vm in first.get("Instances", [])
        ),
    )


def check(
    group: str,
    template: str,
    call: Aws = aws,
    environment: str = "shadow",
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Fail unless the group runs the template's newest version, with a VM in service.

    A group the hours have stopped has a size of 0, and passes with no VM. One whose VM is
    still starting is waited for, up to `STARTING` seconds.
    """
    read = versions(group, template, call)
    named, newest = read.named, read.newest
    if not named or not newest:
        print(f"{group}: the group's or the template's version could not be read", file=sys.stderr)
        return 1
    if named != newest:
        print(
            f"{group}: runs version {named}, not the template's newest, {newest}. A refresh "
            "to it failed, rolled back, is still running or never started. "
            f"docs/what-a-person-runs.md's '{JOBS[environment].clear}' says what to do",
            file=sys.stderr,
        )
        return 1
    start = clock()
    # The size is read again on each pass, because the hours can stop the group meanwhile.
    while (now := state(group, call)).size > 0 and not now.in_service:
        if clock() - start >= STARTING:
            print(f"{group}: runs version {newest}, and no VM is in service", file=sys.stderr)
            return 1
        sleep(POLL)
    print(f"{group}: runs the template's newest version, {newest}")
    return 0


class State(NamedTuple):
    """How many VMs the group is to hold now, the most it may hold, and whether one serves."""

    size: int
    most: int
    in_service: bool


def state(group: str, call: Aws) -> State:
    found = call(
        ["autoscaling", "describe-auto-scaling-groups", "--auto-scaling-group-names", group]
    )
    groups = found.get("AutoScalingGroups", [])
    first = groups[0] if groups else {}
    return State(
        size=int(first.get("DesiredCapacity", 0)),
        # A group that cannot be read counts as one that may hold a VM, so it is waited for.
        most=int(first.get("MaxSize", 1)),
        in_service=any(
            i.get("LifecycleState") == "InService" and i.get("HealthStatus") == "Healthy"
            for i in first.get("Instances", [])
        ),
    )


def started(group: str, call: Aws) -> State:
    """The group's state, raising its size to 1 first where the hours hold no VM.

    Each pass of a wait calls it, so a stop that falls inside the wait is raised again. A
    group whose maximum is 0 was taken down on purpose and is left alone. It prints nothing,
    because the job's log is public, and whether paper holds a VM at night can show that a
    registered sample is open.
    """
    now = state(group, call)
    if now.size == 0 and now.most > 0:
        call(
            [
                "autoscaling",
                "update-auto-scaling-group",
                "--auto-scaling-group-name",
                group,
                "--desired-capacity",
                "1",
            ]
        )
        # A VM still ending from the last stop can read as in service, and it serves nobody.
        return now._replace(size=1, in_service=False)
    return now


def evenly(environment: str) -> float:
    """How long a rollout gives the group's VM whether or not one is up already.

    GitHub stamps each line of the job's public log with its time. Paper's VM stays up at night
    only for a replay an open sample owes, so a rollout that went on at once where it found a VM
    would show one is open. On paper each rollout takes the same `STARTING` seconds. A rollout
    that fails, or whose VM takes longer to start, can still show that no VM was up before it.
    """
    return STARTING if environment == "paper" else 0.0


def carry_on(group: str, waited: float, **more: str) -> int:
    """Hand the wait on to the job's next step, which renews the credentials first."""
    outputs = {"again": "true", "waited": str(int(waited)), **more}
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        # The job reads 75 as handed on, so with nowhere to write the hand-off it fails.
        print(f"{group}: still waiting, with no GITHUB_OUTPUT to hand the wait on to")
        return 1
    with open(path, "a") as out:
        out.writelines(f"{k}={v}\n" for k, v in outputs.items())
    print(f"{group}: still waiting after {int(waited)} seconds, so the job renews its credentials")
    return STILL_WAITING


def wait_create(
    group: str,
    limit: float,
    call: Aws = aws,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    leg: float | None = None,
    waited: float = 0.0,
    environment: str = "shadow",
) -> int:
    """Wait for the group's VM, starting one where the hours hold none."""
    left = limit - waited
    span = left if leg is None else min(leg, left)
    start = clock()
    while clock() - start <= span:
        now = started(group, call)
        if now.in_service and waited + clock() - start >= evenly(environment):
            print(f"{group}: its first VM is in service")
            return 0
        sleep(POLL)
    if span < left:
        return carry_on(group, waited + clock() - start)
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
    leg: float | None = None,
    environment: str = "shadow",
    unless_named: bool = False,
    waited: float = 0.0,
) -> int:
    """Refresh the group to `version`, or only check where the apply made no new version.

    `unless_named`, which the job passes after `wait-create`, also only checks where the
    group already names `version`, as a group the plan created does. `waited` is the time
    the rollout already spent, such as on a first VM, which the limit and a handed wait count.
    """
    if not version.isdigit():
        raise SystemExit(f"the refresh names no numbered template version: {version!r}")
    if before is not None and int(version) <= before:
        print(f"{group}: the apply made no new template version, so no refresh starts")
        return check(group, template, call, environment, clock, sleep)
    if unless_named and versions(group, template, call).named == version:
        # A group the plan created names the newest version from the start.
        print(f"{group}: the group already names template version {version}, so no refresh starts")
        return check(group, template, call, environment, clock, sleep)
    began = clock()
    if evenly(environment):
        print(
            f"{group}: the refresh starts after {int(STARTING)} seconds, whatever the group holds"
        )
    # `waited` is what `wait-create` took, which it took evenly.
    even = began + evenly(environment) - waited
    while (now := started(group, call)).most > 0 and (not now.in_service or clock() < even):
        if clock() - began >= STARTING:
            if not evenly(environment):
                print(f"{group}: no VM came up on the version it names, so it is refreshed anyway")
            break
        sleep(POLL)
    spent = clock() - began
    waited, leg = waited + spent, None if leg is None else max(leg - spent, 0.0)
    desired = {"LaunchTemplate": {"LaunchTemplateId": template, "Version": version}}
    preferences = {"AutoRollback": True, "MinHealthyPercentage": 100, "MaxHealthyPercentage": 200}
    # A VM a person protected to keep it past a stop is replaced like any other, rather than
    # holding the release for an hour and failing it.
    preferences |= {"ScaleInProtectedInstances": "Refresh"}
    answer = call(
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
    refresh_id = answer["InstanceRefreshId"]
    print(f"{group}: started a refresh to template version {version}")
    return wait_refresh(
        group, refresh_id, version, limit, call, clock, sleep, leg=leg, waited=waited
    )


def wait_refresh(
    group: str,
    refresh_id: str,
    version: str,
    limit: float,
    call: Aws = aws,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    leg: float | None = None,
    waited: float = 0.0,
) -> int:
    left = limit - waited
    span = left if leg is None else min(leg, left)
    start = clock()
    status = "Pending"
    while clock() - start <= span:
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
        if span < left:
            return carry_on(group, waited + clock() - start, refresh=refresh_id)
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
    classifying = sub.add_parser("classify", help="read a plan's JSON on standard input")
    waiting = sub.add_parser("wait-create")
    waiting.add_argument("--group", required=True)
    waiting.add_argument("--limit", type=float, required=True)
    waiting.add_argument("--leg", type=float, default=None)
    waiting.add_argument("--waited", type=float, default=0.0)
    rolling = sub.add_parser("refresh")
    rolling.add_argument("--group", required=True)
    rolling.add_argument("--template", required=True)
    rolling.add_argument("--version", required=True)
    rolling.add_argument("--limit", type=float, required=True)
    rolling.add_argument("--before", type=int, default=None)
    rolling.add_argument("--leg", type=float, default=None)
    # After `wait-create`, a group that already names the version only checks.
    rolling.add_argument("--unless-named", action="store_true")
    rolling.add_argument("--waited", type=float, default=0.0)
    resuming = sub.add_parser("wait-refresh")
    resuming.add_argument("--group", required=True)
    resuming.add_argument("--refresh-id", required=True)
    resuming.add_argument("--version", required=True)
    resuming.add_argument("--limit", type=float, required=True)
    resuming.add_argument("--waited", type=float, default=0.0)
    checking = sub.add_parser("check")
    checking.add_argument("--group", required=True)
    checking.add_argument("--template", required=True)
    # Each command that prints the job's name or a runbook heading names its environment.
    for named in (classifying, waiting, rolling, checking):
        named.add_argument("--environment", required=True, choices=sorted(JOBS))
    args = parser.parse_args(argv)
    if args.command == "classify":
        print(*classify(json.load(sys.stdin), args.environment))
        return 0
    if args.command == "wait-create":
        return wait_create(
            args.group,
            args.limit,
            leg=args.leg,
            waited=args.waited,
            environment=args.environment,
        )
    if args.command == "check":
        return check(args.group, args.template, environment=args.environment)
    if args.command == "wait-refresh":
        return wait_refresh(
            args.group, args.refresh_id, args.version, args.limit, waited=args.waited
        )
    return refresh(
        args.group,
        args.template,
        args.version,
        args.limit,
        before=args.before,
        leg=args.leg,
        environment=args.environment,
        unless_named=args.unless_named,
        waited=args.waited,
    )


if __name__ == "__main__":
    sys.exit(main())
