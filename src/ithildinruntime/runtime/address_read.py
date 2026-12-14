"""Step 5 of the drill "The push topic": only the VM's role may read the push and ping addresses.

docs/halts-and-drills.md's `## Drills with no alarm` gives the row, and
docs/what-a-person-runs.md's `#### Drill the push topic` the steps. It reads and
simulates, and changes nothing.

    uv run --locked --extra ithildin python -m ithildinruntime.runtime.address_read \
        --environment <e> --profile <the profile of the account's role>

The VM's role reads the push and ping addresses at boot, from two parameters. The
push address also sits in EventBridge's destination for the session-ready route,
and CloudTrail records the call that set it. So the check asks IAM's policy
simulator, for every role and IAM user of the account, whether it may read either
parameter, a folder above them, the destination by its ARN with or without its
id, or CloudTrail's events. It leaves out `OrganizationAccountAccessRole`, which
is the owner's, and AWS's own service-linked roles, which only their AWS service
can assume. It asks about each resource in a call of its own, because IAM gives
one overall answer for each action over all the resources one call names.

1. **A role or user that may make one of these reads fails**, unless it is the
   VM's role making one of the four reads it needs: `ssm:GetParameter` and
   `ssm:GetParameters` on each of the two parameters.
2. **The VM's role fails where it may not make one of those four reads**, since
   it could then not boot.
3. **A refusal that names values the simulator was not given is read by
   `runtime.key_read`'s rule.** The simulator names every condition key in a
   principal's policies and in the account's service control policy, including
   keys of statements that cannot grant any of these reads, such as
   `ec2:CreateAction`. So such a refusal neither fails nor is passed over. The
   check reads the principal's own policies, a user's groups' included, and
   simulates their widest reading, `key_read.widest`: every allow with its
   condition removed, and only the denies that carry none. No missing value can
   grant more than that reading. Where it refuses every read the principal must
   not make and lacks no value on one, the principal holds, and its line names
   the values. Otherwise it fails. A widest document over `SimulateCustomPolicy`'s
   limit goes as one document per statement, by `key_read.inputs`, and one that
   cannot be split below it fails the principal.

It prints one line for each role and user, starting `held` or `FAILED`, then
`held: every IAM user is simulated: <n> listed`. It ends with 0 only where every
line held, 1 where one failed, and 2 where it could not run, such as a profile
with no role or a listing that failed. No line names an address or an account.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from typing import Any

from ithildinruntime.adapters import (
    CallerUnknown,
    CannotNarrow,
    DestinationUnread,
    IamUnanswered,
    NoLogin,
    NoProfile,
    NoRole,
    RoleNotOpened,
    of_profile,
)

from .deployment import ENVIRONMENTS
from .drill import FAILED, HELD, UNRUN, Line
from .key_read import inputs, kind, service_linked, widest

__all__ = ["ACTIONS", "POLICY", "VM_READS", "checked", "main", "resources"]

SESSION = "ithildin-address-read-drill"
# Every read that could reach an address: the parameters, a folder above them, the
# destination that holds the push address, and CloudTrail's record of the call that set it.
ACTIONS = (
    "ssm:GetParameter",
    "ssm:GetParameters",
    "ssm:GetParameterHistory",
    "ssm:GetParametersByPath",
    "events:DescribeApiDestination",
    "events:ListApiDestinations",
    "cloudtrail:LookupEvents",
)
# What the VM's role must read at boot, and all it may read.
VM_READS = ("ssm:GetParameter", "ssm:GetParameters")
ADDRESSES = ("push_topic", "dead_man")
OWNER_ROLE = "OrganizationAccountAccessRole"
_DENIALS = ("explicitDeny", "implicitDeny")
_IAM_READS = (
    "iam:ListRoles",
    "iam:ListRolePolicies",
    "iam:GetRolePolicy",
    "iam:ListAttachedRolePolicies",
    "iam:ListUsers",
    "iam:ListUserPolicies",
    "iam:GetUserPolicy",
    "iam:ListAttachedUserPolicies",
    "iam:ListGroupsForUser",
    "iam:ListGroupPolicies",
    "iam:GetGroupPolicy",
    "iam:ListAttachedGroupPolicies",
    "iam:GetPolicy",
    "iam:GetPolicyVersion",
    "iam:SimulatePrincipalPolicy",
    "iam:SimulateCustomPolicy",
)


def _policy() -> str:
    """The session's policy: the IAM reads, the destination's description, and no `sts:` or `kms:`.

    A session policy narrows what the role grants, and the explicit deny keeps the
    session from assuming another role or decrypting, as `runtime.key_read`'s does.
    """
    allow = {
        "Effect": "Allow",
        "Action": sorted((*_IAM_READS, "events:DescribeApiDestination")),
        "Resource": "*",
    }
    deny = {"Effect": "Deny", "Action": ["kms:*", "sts:*"], "Resource": "*"}
    return json.dumps({"Version": "2012-10-17", "Statement": [allow, deny]})


POLICY = _policy()


def parameters(environment: str) -> tuple[str, ...]:
    """The two addresses' parameters, then every folder above them, down from the deepest."""
    base = f"/ithildin/{environment}/heartbeat"
    return (
        *(f"{base}/{name}" for name in ADDRESSES),
        base,
        f"/ithildin/{environment}",
        "/ithildin",
        "/",
    )


def resources(region: str, account: str, environment: str, destination: str) -> list[str]:
    """Every resource the check asks about: the parameters and folders, the destination, and `*`.

    The destination's ARN is asked with its id and without, the form AWS's list of
    resource types gives the read.
    """
    found = [
        f"arn:aws:ssm:{region}:{account}:parameter/{name.lstrip('/')}"
        for name in parameters(environment)
    ]
    return [*found, destination, destination.rsplit("/", 1)[0], "*"]


def vm_reads(region: str, account: str, environment: str) -> set[tuple[str, str]]:
    """The VM role's four reads, each an action and a parameter's ARN."""
    names = parameters(environment)[: len(ADDRESSES)]
    return {
        (action, f"arn:aws:ssm:{region}:{account}:parameter/{name.lstrip('/')}")
        for name in names
        for action in VM_READS
    }


def _shown(pairs: Any) -> str:
    """Pairs as `<action> on <resource's last part>`, which names no account or address."""
    return ", ".join(sorted({f"{action} on {arn.split(':', 5)[-1]}" for action, arn in pairs}))


def checked(
    iam: Any, name: str, principal: str, asked: list[str], must: set[tuple[str, str]]
) -> Line:
    """Whether `principal` may make only the reads in `must`, among every read of `asked`.

    `iam` is `adapters.IamAnswers`, `principal` a role's or user's ARN, `asked`
    the resources, and `must` the reads it needs, empty for every principal but
    the VM's role. A denial that lacked values is read at the policies' widest,
    as the module's docstring says.
    """
    who = kind(principal)
    tried = f"{who} {name} may read no push or ping address" + (
        ", apart from its own" if must else ""
    )
    unread = "its policies could not be read or simulated ({})"
    wanted = {(action, resource) for resource in asked for action in ACTIONS}
    try:
        found = [
            d for resource in asked for d in iam.decisions(principal, list(ACTIONS), [resource])
        ]
    except IamUnanswered as error:
        return Line(tried, False, f"the simulator gave no answer ({error})")
    decided = {(action, resource) for action, resource, _, _ in found}
    if wanted - decided:
        return Line(tried, False, f"no decision on {_shown(wanted - decided)}")
    allowed = {(a, r) for a, r, said, _ in found if said not in _DENIALS}
    if allowed - must:
        return Line(tried, False, f"allowed {_shown(allowed - must)}")
    if must - allowed:
        return Line(tried, False, f"refused what it reads at boot: {_shown(must - allowed)}")
    lacked = sorted({v for a, r, said, values in found if (a, r) not in must for v in values})
    own = f"allowed {_shown(must)}, and refused every other read" if must else "refused every read"
    if not lacked:
        return Line(tried, True, own)
    try:
        documents = iam.policies(name, who)
    except IamUnanswered as error:
        return Line(tried, False, unread.format(error))
    try:
        policies = inputs([widest(each) for each in documents])
    except ValueError as error:
        # Only widest's and inputs' own messages, which hold nothing from a document, reach it.
        return Line(tried, False, unread.format(error))
    widened: list[tuple[str, str, str, tuple[str, ...]]] = []
    try:
        for resource in asked if policies else ():
            widened += iam.custom_decisions(policies, list(ACTIONS), [resource])
    except IamUnanswered as error:
        return Line(tried, False, unread.format(error))
    if policies and wanted - {(a, r) for a, r, *_ in widened}:
        return Line(tried, False, "the simulation of its widest policies left out a decision")
    other = [(a, r, said, values) for a, r, said, values in widened if (a, r) not in must]
    grants = {(a, r) for a, r, said, _ in other if said not in _DENIALS}
    given = f"values not given: {', '.join(lacked)}"
    if grants:
        return Line(tried, False, f"its widest policies allow {_shown(grants)} ({given})")
    still = sorted({v for *_, values in other for v in values})
    if still:
        return Line(tried, False, f"its widest policies still lack values: {', '.join(still)}")
    return Line(tried, True, f"{own}, and its widest policies grant no other read ({given})")


# Only an environment that runs in an AWS account holds a push topic's parameter.
_IN_AWS = sorted(name for name, each in ENVIRONMENTS.items() if each.machine is None)

Open = Callable[[str, str, str, str], Any]


class _Unrun(Exception):
    """The check cannot run as asked, with why in words that name no account."""


def main(argv: Sequence[str] | None = None, *, out: Any = None, opened: Open = of_profile) -> int:
    """Run the check and return its exit code, having printed each line."""
    out = out or sys.stdout
    parser = argparse.ArgumentParser(prog="python -m ithildinruntime.runtime.address_read")
    parser.add_argument("--environment", required=True, choices=_IN_AWS)
    parser.add_argument("--profile", required=True)
    given = parser.parse_args(argv)
    try:
        lines = _run(given.environment, given.profile, opened)
    except (
        NoRole,
        CannotNarrow,
        NoProfile,
        NoLogin,
        RoleNotOpened,
        CallerUnknown,
        DestinationUnread,
        IamUnanswered,
    ) as error:
        print(f"unrun: {type(error).__name__}: {error}", file=out)
        return UNRUN
    except _Unrun as error:
        print(f"unrun: {error}", file=out)
        return UNRUN
    except Exception as error:
        # botocore's message can name the account, so only the error's type is said.
        print(f"unrun: the check stopped ({type(error).__name__})", file=out)
        return UNRUN
    for line in lines:
        print(line, file=out)
    return HELD if lines and all(line.held for line in lines) else FAILED


def _run(environment: str, profile: str, opened: Open) -> list[Line]:
    region = ENVIRONMENTS[environment].region
    clients = opened(profile, region, POLICY, SESSION)
    account = clients.caller().split(":")[4]
    destination = clients.destination(f"ithildin-{environment}-push")
    iam = clients.iam()
    vm = f"arn:aws:iam::{account}:role/ithildin-{environment}-vm"
    listed = iam.roles()
    if vm not in {arn for _, arn in listed}:
        # The environment's bootstrap makes the VM's role, so an account without it is
        # another environment's, and its answers say nothing about this one's addresses.
        raise _Unrun(f"the account holds no role ithildin-{environment}-vm")
    asked = resources(region, account, environment, destination)
    must = vm_reads(region, account, environment)
    roles = [(name, arn) for name, arn in listed if not service_linked(arn) and name != OWNER_ROLE]
    lines = [checked(iam, name, arn, asked, must if arn == vm else set()) for name, arn in roles]
    try:
        users = iam.users()
    except IamUnanswered as error:
        raise _Unrun(f"the listing of IAM users answered {error}") from None
    lines += [checked(iam, name, arn, asked, set()) for name, arn in users]
    lines.append(Line("every IAM user is simulated", True, f"{len(users)} listed"))
    return lines


if __name__ == "__main__":
    sys.exit(main())
