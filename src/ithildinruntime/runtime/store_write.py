"""The drill "Writing the protected stores", run from a laptop under the owner's own login.

docs/halts-and-drills.md's `## Drills with no alarm` gives the row, and
docs/what-a-person-runs.md's `#### Drill writing the protected stores` the steps.
It lists and simulates, and reads and writes no object.

    uv run --locked --extra ithildin python -m ithildinruntime.runtime.store_write \
        --environment <shadow or paper> --profile <the profile of the account's role> \
        --policy infra/organization/protected-stores/<environment>.json [--before-attach]

`infra/organization/protected-stores/<environment>.json` refuses changes to the
runtime bucket's journal, controls and settings to every principal of the account
but those it spares. A mistake in what it spares refuses a writer its journal
entry, and the account halts. So the drill asks IAM's policy simulator, for every
role and IAM user in the account, three things.

1. **The journal's writers are let through their journal entries.** The drill
   names them itself, from 07-deployment.md's table "What each role may do under
   each prefix of the runtime's bucket", rather than reading them from the file:
   execution, monitoring, the supervisor and the rollback credential, which is
   the apply role on shadow and the VM change role on paper, each at entry 2,
   `000000000002.json`, of `journal/drill/` and of each account the environment
   trades, such as `journal/shadow1/`. The owner's role is let through those keys
   and entry 1, `000000000001.json`, the first-start record. So a file that leaves
   one of them out fails, whatever grant the writer holds today. An account
   missing one of these roles at its root path is not run.
2. **Every write its own policies grant on the runtime bucket is let through**,
   whatever the file says. It reads the principal's policies and takes each
   `Allow` of a write, a delete or a settings change whose resource names the
   bucket, such as execution's `journal/shadow1/*`. It asks each at a key the grant
   names, with a trailing `*` read as `000000000002.json` and every other wildcard
   filled as `sample` fills it, so `journal/shadow1/*` asks about
   `journal/shadow1/000000000002.json`. A refusal of one is a writer the policy
   stops. It checks one key a grant, so a refusal of only some of a grant's keys
   can pass.
3. **What the file refuses it is refused, and what the file spares it is let
   through.** For each statement of the file, it asks every action the
   statement's patterns stand for on a key each of its resources names, such as
   `journal/drill` for `journal/*`. The answer must match what the file says for
   that principal, judged by the statement's `ArnNotLike` on `aws:PrincipalArn`.

Where the account's answer and the expectation disagree, the line fails. The
drill reads the file to know what to expect in the third check, and IAM to know
what happens. A mistake in how the drill reads the file therefore fails a line
whose answer differs from AWS's. It holds a wrong line only where the file and the
drill's reading are wrong the same way, which is why the first two checks take
their writers from the table and the grants rather than from the file.

It runs in one of two ways.

1. **With `--before-attach`**, it simulates the file alone, through
   `SimulateCustomPolicy`, with an `Allow` of every action added, as AWS's
   `FullAWSAccess` stands beside a service control policy. So it judges the file
   against the account's real roles and grants before the file reaches the
   account.
2. **Without it**, it reads the organization's decision from
   `SimulatePrincipalPolicy`, which applies every service control policy the
   account holds, the broker key's included. Before the attach, every refusal the
   file asks for is let through, and the run fails. After it, the run shows what
   the attached policy does.

The simulator gives the organization's decision once for each action over every
resource a call names, so each call names one resource. The file's only condition
key is `aws:PrincipalArn`, which each call gives as the principal's ARN.

A service-linked role is bound by no service control policy in a real call, so
it prints a line of its own, starting `service-linked`, that does not fail the
drill. A file holding an element, a condition or an action pattern the drill does
not read is not run, rather than read as refusing nothing.

It prints one line a principal, starting `held`, `FAILED` or `service-linked`, and
then `held: every role and IAM user is simulated: <r> roles, <u> users listed`. It
ends with 0 only where no check failed, 1 where one failed, and 2 where it could
not run, such as a profile with no role, a file it cannot read, or an account
holding no `ithildin-<environment>-execution` role.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from ithildinruntime.adapters import (
    CallerUnknown,
    CannotNarrow,
    IamUnanswered,
    NoLogin,
    NoProfile,
    NoRole,
    RoleNotOpened,
    of_profile,
)
from ithildinruntime.core import ACCOUNTS

from .deployment import ENVIRONMENTS
from .drill import FAILED, HELD, UNRUN, Line
from .key_read import ServiceLinked, kind, service_linked

__all__ = [
    "ACTIONS",
    "POLICY",
    "Statement",
    "arn_like",
    "checked",
    "grants",
    "main",
    "read_file",
    "sample",
]

SESSION = "ithildin-store-write-drill"
# Only the environments whose accounts take the protected stores' policy.
_TAKEN = ("shadow", "paper")

# What the session may do: list principals, read their policies, and simulate.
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
POLICY = json.dumps(
    {
        "Version": "2012-10-17",
        "Statement": [
            {"Effect": "Allow", "Action": sorted(_IAM_READS), "Resource": "*"},
            # A resource's policy that grants every principal can reach a session around
            # its session policy, so an explicit deny keeps it from every other role and key.
            {"Effect": "Deny", "Action": ["kms:*", "sts:*", "s3:*"], "Resource": "*"},
        ],
    }
)

# Every action a grant may hold that changes what the bucket stores or how it keeps it.
# A grant's action pattern is matched against these, and one that matches none of them
# grants nothing this drill asks about.
ACTIONS = (
    "s3:PutObject",
    "s3:DeleteObject",
    "s3:DeleteObjectVersion",
    "s3:ReplicateObject",
    "s3:ReplicateDelete",
    "s3:ReplicateTags",
    "s3:PutLifecycleConfiguration",
    "s3:PutBucketPolicy",
    "s3:DeleteBucketPolicy",
    "s3:PutBucketVersioning",
    "s3:PutReplicationConfiguration",
    "s3:PutBucketObjectLockConfiguration",
    "s3:PutBucketNotification",
    "s3:PutEncryptionConfiguration",
    "s3:PutBucketOwnershipControls",
    "s3:PutBucketPublicAccessBlock",
    "s3:DeleteBucket",
    "s3:CreateBucket",
)
# The concrete actions a wildcard in the file stands for, when the drill asks about it:
# the bucket's own, and every IAM action whose resource is a role. The simulator judges an
# action asked of a resource it does not act on, such as iam:AddRoleToInstanceProfile of a
# role, as refused whatever the policy says, so a wildcard asks only of actions that act on
# the resource it names. A pattern that matches none of them asks nothing, and a statement
# that asks nothing is not run.
_KNOWN = (
    *ACTIONS,
    "iam:AttachRolePolicy",
    "iam:CreateRole",
    "iam:DeleteRole",
    "iam:DeleteRolePermissionsBoundary",
    "iam:DeleteRolePolicy",
    "iam:DetachRolePolicy",
    "iam:PutRolePermissionsBoundary",
    "iam:PutRolePolicy",
    "iam:TagRole",
    "iam:UntagRole",
    "iam:UpdateAssumeRolePolicy",
    "iam:UpdateRole",
    "iam:UpdateRoleDescription",
)
_ALLOW_ALL = {"Effect": "Allow", "Action": "*", "Resource": "*"}
_FILLER = "drill"
# The roles that write an account's journal entries after the first, by the rows of
# 07-deployment.md's table "What each role may do under each prefix of the runtime's bucket"
# that grant a create under `journal/`: the runtime's credential, which is execution's,
# monitoring's and the supervisor's roles, and the rollback's credential, the last of each.
# A new row that writes the journal changes this list, the files' `RefuseJournalWrites` and
# `tests/test_store_write.py` together.
JOURNAL_WRITERS = {
    "shadow": ("execution", "monitoring", "supervisor", "apply"),
    "paper": ("execution", "monitoring", "supervisor", "vm-change"),
}
_OWNER = "OrganizationAccountAccessRole"
_NEXT_ENTRY = "000000000002.json"
_FIRST_ENTRY = "000000000001.json"


class _Unrun(Exception):
    """The drill cannot run as asked, with why in words that name no account."""


@dataclass(frozen=True)
class Statement:
    """One `Deny` of the file, as the drill reads it."""

    sid: str
    actions: tuple[str, ...]
    resources: tuple[str, ...]
    spared: tuple[str, ...]


def _strings(value: Any, what: str) -> tuple[str, ...]:
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, list) or not values or not all(isinstance(v, str) for v in values):
        raise _Unrun(f"the file's {what} is not a string or a list of strings")
    return tuple(values)


def read_file(document: Any) -> list[Statement]:
    """The file's statements, each a `Deny` of `Action` on `Resource` with an optional
    `ArnNotLike` on `aws:PrincipalArn` alone.

    Anything else raises `_Unrun`, because a statement the drill reads wrongly would
    set the wrong expectation, and the run would fail on AWS's answer or hold on it
    for the wrong reason.
    """
    if not isinstance(document, dict) or not isinstance(document.get("Statement"), list):
        raise _Unrun("the file holds no list of statements")
    read = []
    for each in document["Statement"]:
        if not isinstance(each, dict) or set(each) - {
            "Sid",
            "Effect",
            "Action",
            "Resource",
            "Condition",
        }:
            raise _Unrun("the file holds a statement with an element the drill does not read")
        if each.get("Effect") != "Deny":
            raise _Unrun("the file holds a statement that is not a Deny")
        condition = each.get("Condition")
        spared: tuple[str, ...] = ()
        if condition is not None:
            if (
                not isinstance(condition, dict)
                or set(condition) != {"ArnNotLike"}
                or not isinstance(condition["ArnNotLike"], dict)
                or set(condition["ArnNotLike"]) != {"aws:PrincipalArn"}
            ):
                raise _Unrun("the file holds a condition the drill does not read")
            spared = _strings(condition["ArnNotLike"]["aws:PrincipalArn"], "spared principals")
        read.append(
            Statement(
                sid=str(each.get("Sid", "")),
                actions=_strings(each.get("Action"), "Action"),
                resources=_strings(each.get("Resource"), "Resource"),
                spared=spared,
            )
        )
    if not read:
        raise _Unrun("the file holds no statement")
    return read


def arn_like(pattern: str, arn: str) -> bool:
    """IAM's `ArnLike`: each of an ARN's six parts matched on its own, `*` and `?` within it."""
    given, wanted = pattern.split(":", 5), arn.split(":", 5)
    if len(given) != 6 or len(wanted) != 6:
        return False
    return all(fnmatchcase(w, g) for g, w in zip(given, wanted, strict=True))


def _action_matches(pattern: str, action: str) -> bool:
    return fnmatchcase(action.lower(), pattern.lower())


def _resource_matches(pattern: str, resource: str) -> bool:
    return pattern == "*" or fnmatchcase(resource, pattern)


def refused(statements: Iterable[Statement], principal: str, action: str, resource: str) -> bool:
    """Whether the file refuses `principal` `action` on `resource`."""
    return any(
        any(_action_matches(a, action) for a in s.actions)
        and any(_resource_matches(r, resource) for r in s.resources)
        and not any(arn_like(p, principal) for p in s.spared)
        for s in statements
    )


def concrete(pattern: str) -> list[str]:
    """The actions the drill asks about for one of the file's action patterns."""
    if "*" not in pattern and "?" not in pattern:
        return [pattern]
    return [action for action in _KNOWN if _action_matches(pattern, action)]


def sample(resource: str, account: str) -> str:
    """A key the resource pattern names, with each wildcard filled.

    An IAM ARN's account part takes the account's id. Every other `*` becomes
    `drill` and every `?` becomes `0`, so `journal/*/000000000001.json` asks about
    `journal/drill/000000000001.json`. `*` alone stays, as every resource.
    """
    if resource == "*":
        return resource
    parts = resource.split(":", 5)
    if len(parts) == 6 and parts[4] == "*":
        parts[4] = account
    return ":".join(parts).replace("*", _FILLER).replace("?", "0")


def bucket_arn(environment: str) -> str:
    return f"arn:aws:s3:::ithildin-runtime-{environment}"


def written(resource: str, account: str) -> str:
    """A key a grant's resource names, for asking whether the grant is let through.

    A trailing `*` becomes the journal's next entry, `000000000002.json`, and every
    other wildcard is filled as `sample` fills it, so `journal/shadow1/*` asks about
    `journal/shadow1/000000000002.json` rather than a key named with a `*`.
    """
    if resource.endswith("*") and resource != "*":
        resource = resource[:-1] + _NEXT_ENTRY
    return sample(resource, account)


def required(environment: str, principal: str, account: str) -> set[tuple[str, str]]:
    """The journal writes `principal` must be let through, named by the table, not the file."""
    folders = [_FILLER, *sorted(a.name for a in ACCOUNTS.values() if a.environment == environment)]
    journals = [f"{bucket_arn(environment)}/journal/{folder}" for folder in folders]
    if principal == owner(account):
        return {
            ("s3:PutObject", f"{journal}/{entry}")
            for journal in journals
            for entry in (_FIRST_ENTRY, _NEXT_ENTRY)
        }
    if principal in writers(environment, account):
        return {("s3:PutObject", f"{journal}/{_NEXT_ENTRY}") for journal in journals}
    return set()


def owner(account: str) -> str:
    return f"arn:aws:iam::{account}:role/{_OWNER}"


def writers(environment: str, account: str) -> set[str]:
    """The journal's writers' ARNs in `account`, each at the root path the bootstrap gives."""
    return {
        f"arn:aws:iam::{account}:role/ithildin-{environment}-{name}"
        for name in JOURNAL_WRITERS[environment]
    }


def grants(documents: Sequence[Any], environment: str) -> set[tuple[str, str]]:
    """Each `(action, resource)` a principal's policies allow that writes to the bucket.

    It keeps only an `Allow` whose resource names the runtime bucket by name, its
    objects included, and whose action pattern matches one of `ACTIONS`. A grant on
    every resource, such as the owner's administrator access, names no key of the
    bucket, so it is not asked here. An `Allow` written with `NotAction` or
    `NotResource` raises `ValueError`, because the drill cannot say what it grants.
    """
    bucket = bucket_arn(environment)
    found = set()
    for document in documents:
        statements = document.get("Statement") if isinstance(document, dict) else None
        if isinstance(statements, dict):
            statements = [statements]
        if not isinstance(statements, list):
            raise ValueError("a policy document with no list of statements")
        for statement in statements:
            if not isinstance(statement, dict):
                raise ValueError("a policy statement that is not a JSON object")
            if statement.get("Effect") != "Allow":
                continue
            if "NotAction" in statement or "NotResource" in statement:
                raise ValueError("a grant written with NotAction or NotResource")
            patterns = statement.get("Action")
            resources = statement.get("Resource")
            patterns = [patterns] if isinstance(patterns, str) else patterns or []
            resources = [resources] if isinstance(resources, str) else resources or []
            for resource in resources:
                if not isinstance(resource, str):
                    raise ValueError("a grant's resource that is not a string")
                if resource != bucket and not resource.startswith(f"{bucket}/"):
                    continue
                for pattern in patterns:
                    if not isinstance(pattern, str):
                        raise ValueError("a grant's action that is not a string")
                    found |= {(a, resource) for a in ACTIONS if _action_matches(pattern, a)}
    return found


# Whether each action is let through: `True`, refused: `False`, or neither, `None`, as the
# simulator's `implicitDeny` of a file alone is, which matches no expectation.
Decide = Callable[[str, list[str], str], dict[str, bool | None]]


def _shown(resource: str, environment: str) -> str:
    bucket = bucket_arn(environment)
    if resource.startswith(f"{bucket}/"):
        return resource[len(bucket) + 1 :]
    if resource == bucket:
        return "the bucket"
    return resource.split(":", 5)[-1] if resource.count(":") >= 5 else resource


def checked(
    name: str,
    principal: str,
    asked: dict[tuple[str, str], bool],
    decide: Decide,
    environment: str,
    how: str,
) -> Line:
    """One principal's line: each asked `(action, resource)` let through where its value is
    `True` and refused where it is `False`.

    `decide` answers whether the account's policies, or the file, let the
    principal do each action on one resource. A simulation with no answer fails
    the line, because a missing answer read either way could hide what it would say.
    """
    tried = f"{kind(principal)} {name} is let through its writes and refused the rest, by {how}"
    by_resource: dict[str, list[str]] = {}
    for action, resource in asked:
        by_resource.setdefault(resource, []).append(action)
    wrong = []
    for resource, actions in sorted(by_resource.items()):
        try:
            said = decide(principal, sorted(set(actions)), resource)
        except IamUnanswered as error:
            return Line(tried, False, f"the simulator gave no answer ({error})")
        for action in sorted(set(actions)):
            expected = asked[(action, resource)]
            if said[action] != expected:
                outcome = "refused" if expected else "let through"
                wrong.append(f"{outcome} {action} on {_shown(resource, environment)}")
    if wrong:
        return Line(tried, False, ", ".join(wrong))
    through = sum(asked.values())
    return Line(tried, True, f"{through} let through and {len(asked) - through} refused")


def expectations(
    statements: Sequence[Statement],
    principal: str,
    own: set[tuple[str, str]],
    account: str,
    environment: str,
) -> dict[tuple[str, str], bool]:
    """What the drill asks about one principal, and whether each must be let through.

    Each statement's actions on a sample of its resources must be let through
    where the file spares the principal there, and refused where it does not.
    Each of the principal's own grants, asked at a key it names, and each journal
    write `required` names for it, must be let through whatever the file says.
    A file that refuses one of those stops a writer, which is the mistake that
    halts an account, and reading the expectation from the file would hide it.
    """
    asked: dict[tuple[str, str], bool] = {}
    for statement in statements:
        actions = [action for pattern in statement.actions for action in concrete(pattern)]
        if not actions:
            raise _Unrun(
                f"no action of the file's statement {statement.sid} is one the drill knows"
            )
        for action in actions:
            for resource in statement.resources:
                key = sample(resource, account)
                asked[(action, key)] = not refused(statements, principal, action, key)
    asked.update(dict.fromkeys(((a, written(r, account)) for a, r in own), True))
    asked.update(dict.fromkeys(required(environment, principal, account), True))
    return asked


def _decide_attached(iam: Any) -> Decide:
    return iam.organization_decisions


def _decide_file(iam: Any, document: Any) -> Decide:
    statements = [*document["Statement"], _ALLOW_ALL]
    policy = json.dumps({"Version": "2012-10-17", "Statement": statements})

    def decide(principal: str, actions: list[str], resource: str) -> dict[str, bool | None]:
        # The file with an allow of everything lets through or refuses by its own deny. An
        # implicitDeny says the simulator judged the request some other way, such as an
        # action that does not act on the resource, so it counts as neither.
        said = iam.policy_decisions([policy], principal, actions, resource)
        read = {"allowed": True, "explicitDeny": False}
        return {action: read.get(decision) for action, decision in said.items()}

    return decide


Open = Callable[[str, str, str, str], Any]


def main(argv: Sequence[str] | None = None, *, out: Any = None, opened: Open = of_profile) -> int:
    """Run the drill and return its exit code, having printed each line."""
    out = out or sys.stdout
    parser = argparse.ArgumentParser(prog="python -m ithildinruntime.runtime.store_write")
    parser.add_argument("--environment", required=True, choices=_TAKEN)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--policy", required=True, type=Path)
    parser.add_argument("--before-attach", action="store_true")
    given = parser.parse_args(argv)
    try:
        lines = _run(given, opened)
    except (
        NoRole,
        CannotNarrow,
        NoProfile,
        NoLogin,
        RoleNotOpened,
        CallerUnknown,
        IamUnanswered,
    ) as error:
        print(f"unrun: {type(error).__name__}: {error}", file=out)
        return UNRUN
    except _Unrun as error:
        print(f"unrun: {error}", file=out)
        return UNRUN
    except Exception as error:
        # botocore's message can name the account, so only the error's type is said.
        print(f"unrun: the session could not be opened ({type(error).__name__})", file=out)
        return UNRUN
    for line in lines:
        print(line, file=out)
    return HELD if lines and all(line.held for line in lines) else FAILED


def _run(given: argparse.Namespace, opened: Open) -> list[Line]:
    environment = given.environment
    try:
        document = json.loads(given.policy.read_text())
    except (OSError, ValueError):
        raise _Unrun(f"the file {given.policy} cannot be read as JSON") from None
    statements = read_file(document)
    if not any(bucket_arn(environment) in r for s in statements for r in s.resources):
        raise _Unrun(f"the file names no resource of ithildin-runtime-{environment}")
    clients = opened(given.profile, ENVIRONMENTS[environment].region, POLICY, SESSION)
    account = clients.caller().split(":")[4]
    iam = clients.iam()
    roles = iam.roles()
    if f"arn:aws:iam::{account}:role/ithildin-{environment}-execution" not in {
        arn for _, arn in roles
    }:
        # The environment's bootstrap makes execution's role, so an account without it is
        # another environment's, or one whose bootstrap has not been applied.
        raise _Unrun(f"the account holds no role ithildin-{environment}-execution")
    listed = {arn for _, arn in roles}
    # A writer the listing lacks would never be asked its journal write, so a file that leaves
    # it out would hold. The run stops instead, naming the role.
    for arn in sorted(writers(environment, account) | {owner(account)}):
        if arn not in listed:
            raise _Unrun(f"the account holds no role {arn.rsplit('/', 1)[-1]} at its path")
    try:
        users = iam.users()
    except IamUnanswered as error:
        raise _Unrun(f"the listing of IAM users answered {error}") from None
    if given.before_attach:
        decide, how = _decide_file(iam, document), "the file alone"
    else:
        decide, how = _decide_attached(iam), "the account's policies"
    lines: list[Line] = []
    for name, principal in [*roles, *users]:
        if service_linked(principal):
            lines.append(
                ServiceLinked(
                    f"role {name}",
                    True,
                    "a service control policy binds no service-linked role in a real call",
                )
            )
            continue
        tried = f"{kind(principal)} {name}'s grants"
        try:
            own = grants(iam.policies(name, kind(principal)), environment)
        except IamUnanswered as error:
            lines.append(Line(tried, False, f"its policies could not be read ({error})"))
            continue
        except ValueError as error:
            # Only grants' own messages, which hold nothing from a document, reach the line.
            lines.append(Line(tried, False, f"its policies could not be read ({error})"))
            continue
        asked = expectations(statements, principal, own, account, environment)
        lines.append(checked(name, principal, asked, decide, environment, how))
    lines.append(
        Line(
            "every role and IAM user is simulated",
            True,
            f"{len(roles)} roles, {len(users)} users listed",
        )
    )
    return lines


if __name__ == "__main__":
    sys.exit(main())
