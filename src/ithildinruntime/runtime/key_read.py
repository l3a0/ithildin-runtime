"""The drill "Reading the broker key", run from a laptop under the owner's own login.

docs/halts-and-drills.md's `## Drills with no alarm` gives the row, and
docs/what-a-person-runs.md's `#### Drill reading the broker key` the steps. It
reads and simulates, and changes nothing.

    uv run --locked --extra ithildin python -m ithildinruntime.runtime.key_read \
        inside --environment <e> --profile <the profile of the account's role>
    uv run --locked --extra ithildin python -m ithildinruntime.runtime.key_read \
        outside --environment <e> --key-account <id> --profile <another account's profile> \
        [--probe-own-account]

1. **`inside`**, in the environment's own account. It assumes the role the
   profile names afresh, under a session policy that allows only listing roles
   and users, reading and simulating their policies and the four reads, and
   denies every `sts:` and `kms:` action, so the session can assume no other
   role and can decrypt nothing. It lists every role in the account, stops
   where none is the environment's execution role, and for each but
   execution's, and for every IAM user, asks IAM's policy simulator whether it
   may read the key (`GetParameter`, `GetParameters` and
   `GetParameterHistory`), or read every parameter under `/`, `/ithildin`, the
   environment's path or the broker path (`GetParametersByPath`). Every
   decision must be a denial. The simulator evaluates the principal's own
   policies, a user's groups' policies, and any service control policy on the
   account, so no role is assumed to learn its answer. After the users it
   prints one line, `held: every IAM user is simulated: <n> listed`, which a
   run from a commit that does not list users never prints. Then the session makes
   `runtime.drill`'s five reads of the key itself, which tries by a real call
   the role the profile names, and each must answer access denied.
2. **`outside`**, from another account. Its session reads the key by its full
   ARN with the three reads that take one, and each must answer access denied.
   The profile must name a role it assumes from another profile, and the
   session is narrowed to those three reads. A profile that names no role, such
   as a root user's sign-in, is not run. With `--probe-own-account`, it first
   makes the same three reads of a key that exists in no account, in the
   caller's own account, and each must be let through there. Otherwise it prints
   a line starting `unrun` and reads nothing more, because a refusal by the
   caller's own account would answer access denied too.

Two kinds of principal need more than the simulator's decision.

1. **A denial that names values the simulator was not given.** The simulator
   names every condition key in a principal's policies, including keys of
   statements that cannot apply to a read of the key. So the check reads the
   principal's policies, a user's groups' included, and simulates their
   widest reading: every allow with its condition removed, and only the
   denies that carry none. Where even that
   refuses every read and lacks no value, no missing condition value can grant
   one, and the role holds. Otherwise it fails. A value the widest reading still
   lacks, such as one a policy variable in a resource names, fails it too.
2. **AWS's own service-linked role.** Only its AWS service can assume it, and
   nobody can widen its policy. Where its policy grants a read, it prints a
   line of its own, starting `service-linked`, that does not fail the drill.
   A simulation that left out a decision, or gave no answer, still fails. A
   service control policy binds no service-linked role in a real call, while
   the principal's simulation applies the account's policy to one, as paper's
   run of 2026-12-05 showed. So such a role's own policies are simulated alone,
   through `SimulateCustomPolicy`, which no service control policy enters, and
   its line says what it may read in a real call whether or not the account
   holds a policy.

`SimulateCustomPolicy` takes no policy document longer than 131,072
characters, and answers `ValidationError` to one, as it did to the AWS managed
policy of shadow's `AWSServiceRoleForSupport` on 2026-12-14. So a document over
that limit goes to it as one document per statement, all in the same call, and
the simulator combines them as IAM combines a principal's policies, which is
how it combines the statements of one. A statement still over the limit, or a
document over it with no statements, is not sent, and the principal fails,
because leaving it out would read its grants as refusals.

Each read sends `WithDecryption` false. AWS decides whether a request is
authorized before the service acts on it, so a session refused a read answers
access denied whether or not a key exists. A session allowed it reaches SSM,
which answers `ParameterNotFound` where no key exists, as on shadow. So only
access denied holds, and `ParameterNotFound` fails, as a read let through.

It prints one line a check, starting `held`, `FAILED` or `service-linked`, and
ends with 0 only where no check failed, 1 where one failed, and 2 where it could not run, such
as a profile with no role, a listing of roles or of users that failed, or an
`outside` run from the key's own account. It reads the key as
`/ithildin/<environment>/broker/key`, the name `runtime.drill` reads, as
07-deployment.md's `#### What guards the key inside each environment's account`
says.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable, Sequence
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

from .deployment import ENVIRONMENTS, broker_path, key_name
from .drill import FAILED, HELD, UNRUN, Line, key_reads, read

__all__ = [
    "INSIDE_POLICY",
    "OUTSIDE_POLICY",
    "POLICY_LIMIT",
    "ServiceLinked",
    "inputs",
    "kind",
    "main",
    "service_linked",
    "simulated",
    "widest",
]

SESSION = "ithildin-key-read-drill"
KEY_READS = ("ssm:GetParameter", "ssm:GetParameters", "ssm:GetParameterHistory")
PATH_READ = "ssm:GetParametersByPath"
_DENIALS = ("explicitDeny", "implicitDeny")
# SimulateCustomPolicy's limit on one policy document it is given, in characters.
POLICY_LIMIT = 131_072
_ACCOUNT = re.compile(r"[0-9]{12}")
# IAM places every service-linked role under this path, and lets no one else create one there.
_SERVICE_LINKED = "role/aws-service-role/"
# What `inside` asks of IAM: the listings, each role's and user's policies, a user's
# groups' policies, and the two simulations.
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


def _policy(actions: Sequence[str]) -> str:
    """A session policy that allows `actions` alone and denies every `sts:` and `kms:` action.

    A session policy narrows what the role's own policies grant, but a resource's
    policy that grants every principal, as the AWS managed `aws/ssm` key's does, can
    reach a session around it. An explicit deny wins over any grant, so the deny
    is what keeps the session from decrypting or assuming another role.
    """
    allow = {"Effect": "Allow", "Action": sorted(actions), "Resource": "*"}
    deny = {"Effect": "Deny", "Action": ["kms:*", "sts:*"], "Resource": "*"}
    return json.dumps({"Version": "2012-10-17", "Statement": [allow, deny]})


INSIDE_POLICY = _policy((*_IAM_READS, *KEY_READS, PATH_READ))
OUTSIDE_POLICY = _policy(KEY_READS)


def parents(environment: str) -> tuple[str, ...]:
    """Every path a read by path could reach the key from: `/`, `/ithildin`, and on down."""
    return ("/", "/ithildin", f"/ithildin/{environment}", broker_path(environment))


def parameter_arn(region: str, account: str, name: str) -> str:
    """A parameter's or a path's ARN, which drops the leading slash, so `/` is `parameter/`."""
    return f"arn:aws:ssm:{region}:{account}:parameter/{name.lstrip('/')}"


def execution_role(account: str, environment: str) -> str:
    """Execution's role, by its full ARN at the root path, as infra/modules/bootstrap names it."""
    return f"arn:aws:iam::{account}:role/ithildin-{environment}-execution"


class ServiceLinked(Line):
    """A service-linked role's grant of a read, which shows and does not fail the drill."""

    def __str__(self) -> str:
        return f"service-linked: {self.tried}: {self.found}"


def service_linked(role: str) -> bool:
    """Whether `role`'s ARN puts it at IAM's path for service-linked roles.

    The path starts right after `role` in the ARN's last part. A match anywhere
    else, such as a path a person chose that holds `:role/aws-service-role/`,
    does not count.
    """
    return role.split(":", 5)[-1].startswith(_SERVICE_LINKED)


def widest(document: Any) -> dict[str, Any]:
    """A policy's widest reading: every allow with no condition, and only the unconditioned denies.

    A missing condition value can only make a condition match or not, so no such
    value can grant more than this reading does. A deny that carries a condition
    may not apply, so it is dropped, and one that carries none always applies, so
    it stays. A policy variable in a resource stays as written, so the simulation
    of this reading still names the value it lacks, and the caller fails on it.

    A document that is not a JSON object or holds no `Statement`, and a
    statement that is not a JSON object or whose `Effect` is not `Allow` or
    `Deny`, raise `ValueError`, because reading any of them as granting nothing
    would let the role hold.
    """
    if not isinstance(document, dict):
        raise ValueError("a policy document that is not a JSON object")
    if "Statement" not in document:
        raise ValueError("a policy document with no Statement")
    statements = document["Statement"]
    if isinstance(statements, dict):
        statements = [statements]
    if not isinstance(statements, list):
        raise ValueError("a policy's statements that are not a JSON list")
    kept = []
    for statement in statements:
        if not isinstance(statement, dict):
            raise ValueError("a policy statement that is not a JSON object")
        if statement.get("Effect") not in ("Allow", "Deny"):
            raise ValueError("a policy statement whose Effect is not Allow or Deny")
        if statement["Effect"] == "Allow":
            kept.append({k: v for k, v in statement.items() if k != "Condition"})
        elif "Condition" not in statement:
            kept.append(statement)
    return {"Version": "2012-10-17", "Statement": kept}


def inputs(documents: Sequence[Any]) -> list[str]:
    """`documents` as `SimulateCustomPolicy`'s policy inputs, none over its limit on one.

    A document within `POLICY_LIMIT` goes as it is, so a role whose policies all
    fit is simulated as before. One over it goes as one document per statement,
    each keeping the document's other keys, such as its `Version`. The caller
    sends them all in one call, and IAM combines the statements of a principal's
    several policies as it combines those of one. So the answer is the one the
    whole document would get: an explicit deny in one piece still wins over an
    allow in another, and a read is refused only where every piece refuses it.

    A statement still over the limit raises `ValueError`, and so does a document
    over it whose statements cannot be split, because a piece left out would
    read its grants as refusals. The messages hold nothing from the document.
    """
    given = []
    for document in documents:
        text = json.dumps(document)
        if len(text) <= POLICY_LIMIT:
            given.append(text)
            continue
        statements = document.get("Statement") if isinstance(document, dict) else None
        if isinstance(statements, dict):
            statements = [statements]
        if not isinstance(statements, list):
            raise ValueError("a policy document over the simulator's limit with no statements")
        rest = {k: v for k, v in document.items() if k != "Statement"}
        for statement in statements:
            piece = json.dumps({**rest, "Statement": [statement]})
            if len(piece) > POLICY_LIMIT:
                raise ValueError("a policy statement over the simulator's limit")
            given.append(piece)
    return given


def kind(principal: str) -> str:
    """`user` where `principal`'s ARN names an IAM user, and `role` otherwise.

    Only `ListRoles`' and `ListUsers`' ARNs reach it, so a user's is the one to tell apart.
    """
    return "user" if principal.split(":", 5)[-1].startswith("user/") else "role"


def simulated(
    iam: Any, name: str, role: str, account: str, environment: str, service_linked: bool = False
) -> Line:
    """Whether IAM's simulator refuses `role` every read of the key and every read by path.

    `iam` is `adapters.IamAnswers`, and `role` is the ARN of a role or of an IAM
    user. It holds only where each action asked has a decision on each resource
    asked, and every decision is `explicitDeny` or `implicitDeny`. A denial that
    lacked a context key could be an allow in a real call, such as a grant on a
    condition of the network the call comes from, so the principal's policies
    are simulated again at their widest, and it holds only where that reading
    refuses every read and lacks no value too. A service-linked role's first
    simulation is of its own policies alone, because no service control policy
    binds it in a real call. Where its policy grants a read, the line is a
    `ServiceLinked`.
    """
    region = ENVIRONMENTS[environment].region
    key = parameter_arn(region, account, key_name(environment))
    paths = {parameter_arn(region, account, path): path for path in parents(environment)}
    shown = {key: key_name(environment), **paths}
    asked = [(action, key) for action in KEY_READS] + [(PATH_READ, arn) for arn in paths]
    principal = kind(role)
    tried = f"{principal} {name} is refused the key and every read by path, by IAM's simulator"
    unread = "its policies could not be read or simulated ({})"
    try:
        if service_linked:
            try:
                held = iam.policies(name)
            except IamUnanswered as error:
                return Line(tried, False, unread.format(error))
            if not held:
                return Line(tried, True, "it holds no policy")
            try:
                own = inputs(held)
            except ValueError as error:
                # Only inputs' own messages, which hold nothing from the document, reach the line.
                return Line(tried, False, unread.format(error))
            found = iam.custom_decisions(own, list(KEY_READS), [key])
            found += iam.custom_decisions(own, [PATH_READ], list(paths))
        else:
            found = iam.decisions(role, list(KEY_READS), [key])
            found += iam.decisions(role, [PATH_READ], list(paths))
    except IamUnanswered as error:
        return Line(tried, False, f"the simulator gave no answer ({error})")
    decided = {(action, arn) for action, arn, _, _ in found}
    missing = [f"{a} on {shown[r]}" for a, r in asked if (a, r) not in decided]
    if missing:
        return Line(tried, False, f"no decision on {', '.join(missing)}")
    granted = Line if not service_linked else ServiceLinked
    wrong = sorted(
        {
            f"{said} {action} on {shown.get(arn, arn)}"
            for action, arn, said, _ in found
            if said not in _DENIALS
        }
    )
    if wrong:
        return granted(tried, service_linked, ", ".join(wrong))
    said = ", ".join(sorted({said for _, _, said, _ in found}))
    lacked = sorted({value for *_, values in found for value in values})
    if not lacked:
        return Line(tried, True, said)
    try:
        documents = iam.policies(name, principal)
    except IamUnanswered as error:
        return Line(tried, False, unread.format(error))
    try:
        policies = inputs([widest(each) for each in documents])
    except ValueError as error:
        # Only widest's and inputs' own messages, which hold nothing from a document, reach it.
        return Line(tried, False, unread.format(error))
    try:
        widened = iam.custom_decisions(policies, list(KEY_READS), [key]) if policies else []
        if policies:
            widened += iam.custom_decisions(policies, [PATH_READ], list(paths))
    except IamUnanswered as error:
        return Line(tried, False, unread.format(error))
    named = {(action, arn) for action, arn, *_ in widened}
    if policies and any(pair not in named for pair in asked):
        return Line(tried, False, "the simulation of its widest policies left out a decision")
    still = sorted({value for *_, values in widened for value in values})
    if any(decision not in _DENIALS for _, _, decision, _ in widened):
        grants = f"its widest policies grant a read (values not given: {', '.join(lacked)})"
        return granted(tried, service_linked, grants)
    if still:
        rests = f"its widest policies still lack values: {', '.join(still)}"
        return granted(tried, service_linked, rests)
    return Line(tried, True, f"{said}, and its widest policies grant no read")


def outside_reads(ssm: Any, account: str, environment: str) -> list[Line]:
    """Another account's reads of the key, by its full ARN, as a read across accounts names it."""
    region = ENVIRONMENTS[environment].region
    key, arn = key_name(environment), parameter_arn(region, account, key_name(environment))
    return [
        read(
            ssm, f"read {key} from another account", "get_parameter", Name=arn, WithDecryption=False
        ),
        read(
            ssm,
            f"read {key} with GetParameters from another account",
            "get_parameters",
            Names=[arn],
            WithDecryption=False,
        ),
        read(
            ssm,
            f"read {key}'s history from another account",
            "get_parameter_history",
            Name=arn,
            WithDecryption=False,
        ),
    ]


# A key under the broker paths' pattern that exists in no account.
PROBE = "/ithildin/probe/broker/key"
# What each of `outside_reads`' calls answers for `PROBE` in the caller's own account,
# where that account lets the call through: SSM finds no such key, and GetParameters
# lists a missing name instead of raising.
_LET_THROUGH = (
    ("get_parameter", "ParameterNotFound", {"Name": PROBE}),
    ("get_parameters", "allowed", {"Names": [PROBE]}),
    ("get_parameter_history", "ParameterNotFound", {"Name": PROBE}),
)


def own_account_refusal(ssm: Any) -> str | None:
    """Why the caller's own account may refuse `outside_reads` first, or `None` where it does not.

    AWS answers a refusal by the caller's account and one by the key's account with the
    same `AccessDeniedException`, so a read the caller's account refuses would hold
    while checking nothing. Each of the three calls reads `PROBE` in the caller's own
    account and must be let through there. Only the answer's code reaches the line,
    because an error's message can name an account. This shows the caller's account
    lets each call through in its own account, not that it lets it reach another.
    """
    for call, let_through, given in _LET_THROUGH:
        said = ssm.answer(call, WithDecryption=False, **given)
        if said == let_through:
            continue
        if said == "allowed":
            return (
                f"{call} found {PROBE} in the caller's own account, so someone made a key "
                "under the probe's name there, and that goes on #324"
            )
        return (
            f"the caller's own account answered {said} to {call} of {PROBE}, "
            "a key that exists nowhere, so a refusal of the reads could come from it"
        )
    return None


# Only an environment that runs in an AWS account has a broker path to read.
_IN_AWS = sorted(name for name, each in ENVIRONMENTS.items() if each.machine is None)

Open = Callable[[str, str, str, str], Any]


def main(argv: Sequence[str] | None = None, *, out: Any = None, opened: Open = of_profile) -> int:
    """Run one side of the drill and return its exit code, having printed each line."""
    out = out or sys.stdout
    parser = argparse.ArgumentParser(prog="python -m ithildinruntime.runtime.key_read")
    sides = parser.add_subparsers(dest="side", required=True)
    for side in ("inside", "outside"):
        given_side = sides.add_parser(side)
        given_side.add_argument("--environment", required=True, choices=_IN_AWS)
        given_side.add_argument("--profile", required=True)
        if side == "outside":
            given_side.add_argument("--key-account", required=True)
            given_side.add_argument("--probe-own-account", action="store_true")
    given = parser.parse_args(argv)
    if given.side == "outside" and _ACCOUNT.fullmatch(given.key_account) is None:
        print("unrun: --key-account is not a 12-digit account id", file=out)
        return UNRUN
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


class _Unrun(Exception):
    """The drill cannot run as asked, with why in words that name no account."""


def _run(given: argparse.Namespace, opened: Open) -> list[Line]:
    environment = given.environment
    region = ENVIRONMENTS[environment].region
    if given.side == "inside":
        clients = opened(given.profile, region, INSIDE_POLICY, SESSION)
        account = clients.caller().split(":")[4]
        iam = clients.iam()
        listed = iam.roles()
        execution = execution_role(account, environment)
        if execution not in {arn for _, arn in listed}:
            # The environment's bootstrap makes execution's role, so an account without it
            # is another environment's, or one whose bootstrap has not been applied, and its
            # refusals say nothing about this environment's key.
            raise _Unrun(f"the account holds no role ithildin-{environment}-execution")
        roles = [r for r in listed if r[1] != execution]
        if not roles:
            raise _Unrun("the account listed no role but execution's")
        lines = [
            simulated(iam, name, role, account, environment, service_linked(role))
            for name, role in roles
        ]
        try:
            users = iam.users()
        except IamUnanswered as error:
            raise _Unrun(f"the listing of IAM users answered {error}") from None
        lines += [simulated(iam, name, user, account, environment) for name, user in users]
        # A run from a commit that lists no users prints no such line, so the runbook's
        # gate can tell it from a run that found none.
        lines.append(Line("every IAM user is simulated", True, f"{len(users)} listed"))
        return [*lines, *key_reads(clients.ssm(), environment)]
    clients = opened(given.profile, region, OUTSIDE_POLICY, SESSION)
    if clients.caller().split(":")[4] == given.key_account:
        raise _Unrun("outside runs from another account than the key's")
    ssm = clients.ssm()
    if given.probe_own_account:
        refused = own_account_refusal(ssm)
        if refused is not None:
            raise _Unrun(refused)
    return outside_reads(ssm, given.key_account, environment)


if __name__ == "__main__":
    sys.exit(main())
