"""The drill "Reading the broker key", run from a laptop under the owner's own login.

docs/halts-and-drills.md's `## Drills with no alarm` gives the row, and
docs/what-a-person-runs.md's `#### Drill reading the broker key` the steps. It
reads and simulates, and changes nothing.

    uv run --locked --extra ithildin python -m ithildinruntime.runtime.key_read \
        inside --environment <e> --profile <the profile of the account's role>
    uv run --locked --extra ithildin python -m ithildinruntime.runtime.key_read \
        outside --environment <e> --key-account <id> --profile <another account's profile>

1. **`inside`**, in the environment's own account. It assumes the role the
   profile names afresh, under a session policy that grants only listing roles,
   simulating a role's policies and the four reads, so the session can assume
   no other role and can decrypt nothing. It lists every role in the account,
   and for each but execution's asks IAM's policy simulator whether the role may
   read the key (`GetParameter`, `GetParameters` and `GetParameterHistory`), or
   read every parameter under `/` or under the broker path
   (`GetParametersByPath`). Every decision must be a denial. The simulator
   evaluates the role's own policies and any service control policy on the
   account, so no role is assumed to learn its answer. Then the session makes
   each of those reads itself, which tries by a real call the role the profile
   names, and each must answer access denied.
2. **`outside`**, from another account. Its session reads the key by its full
   ARN with the three reads that take one, and each must answer access denied.
   Where the profile names a role, the session is narrowed to those three
   reads. A profile that names none, such as marketlake's owner login, is used as
   it is, and the output says so first.

Each read sends `WithDecryption` false. AWS decides whether a request is
authorized before the service acts on it, so a session refused a read answers
access denied whether or not a key exists. A session allowed it reaches SSM,
which answers `ParameterNotFound` where no key exists, as on shadow. So only
access denied holds, and `ParameterNotFound` fails, as a read let through.

It prints one line a check, starting `held` or `FAILED`, and ends with 0 only
where every check held, 1 where one failed, and 2 where it could not run, such
as a profile with no role for `inside`, a listing of roles that failed, or an
`outside` run from the key's own account.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable, Sequence
from typing import Any

from ithildinruntime.adapters import CallerUnknown, IamUnanswered, NoRole, of_profile

from .deployment import ENVIRONMENTS
from .drill import FAILED, HELD, UNRUN, Line

__all__ = ["INSIDE_POLICY", "OUTSIDE_POLICY", "main", "read", "simulated"]

# The broker key's parameter lives in us-east-1, as 07-deployment.md's rule 3 says.
REGION = "us-east-1"
SESSION = "ithildin-key-read-drill"
KEY_READS = ("ssm:GetParameter", "ssm:GetParameters", "ssm:GetParameterHistory")
PATH_READ = "ssm:GetParametersByPath"
_DENIED = ("AccessDeniedException", "AccessDenied")
_ACCOUNT = re.compile(r"[0-9]{12}")


def _policy(actions: Sequence[str]) -> str:
    """A session policy that allows `actions` alone, so the session holds nothing else."""
    statement = {"Effect": "Allow", "Action": sorted(actions), "Resource": "*"}
    return json.dumps({"Version": "2012-10-17", "Statement": [statement]})


INSIDE_POLICY = _policy(("iam:ListRoles", "iam:SimulatePrincipalPolicy", *KEY_READS, PATH_READ))
OUTSIDE_POLICY = _policy(KEY_READS)


def broker_path(environment: str) -> str:
    return f"/ithildin/{environment}/broker"


def key_name(environment: str) -> str:
    return f"{broker_path(environment)}/key"


def parameter_arn(account: str, name: str) -> str:
    """A parameter's or a path's ARN, which drops the leading slash, so `/` is `parameter/`."""
    return f"arn:aws:ssm:{REGION}:{account}:parameter/{name.lstrip('/')}"


def execution_role(account: str, environment: str) -> str:
    """Execution's role, by its full ARN at the root path, as infra/modules/bootstrap names it."""
    return f"arn:aws:iam::{account}:role/ithildin-{environment}-execution"


def simulated(iam: Any, name: str, role: str, account: str, environment: str) -> Line:
    """Whether IAM's simulator refuses `role` every read of the key and every read by path.

    `iam` is `adapters.IamAnswers`. It holds only where each action asked has a
    decision and none is `allowed`, so a simulation that leaves an action out
    fails rather than reading as refused.
    """
    key = parameter_arn(account, key_name(environment))
    root, path = parameter_arn(account, "/"), parameter_arn(account, broker_path(environment))
    shown = {key: key_name(environment), root: "/", path: broker_path(environment)}
    tried = f"role {name} is refused the key and every read by path, by IAM's simulator"
    try:
        found = iam.decisions(role, list(KEY_READS), [key])
        found += iam.decisions(role, [PATH_READ], [root, path])
    except IamUnanswered as error:
        return Line(tried, False, f"the simulator gave no answer ({error})")
    missing = [a for a in (*KEY_READS, PATH_READ) if a not in {action for action, _, _ in found}]
    allowed = sorted(
        {f"{action} on {shown.get(arn, arn)}" for action, arn, said in found if said == "allowed"}
    )
    if missing:
        return Line(tried, False, f"no decision on {', '.join(missing)}")
    if allowed:
        return Line(tried, False, f"allowed {', '.join(allowed)}")
    return Line(tried, True, ", ".join(sorted({said for _, _, said in found})))


def read(ssm: Any, tried: str, call: str, **given: object) -> Line:
    """One real read, which holds only where SSM answers access denied.

    `ssm` is `adapters.SsmAnswers`. `ParameterNotFound` means the read was let
    through and found no key, so it fails like an answer that was allowed.
    """
    said = ssm.answer(call, **given)
    if said == "allowed":
        found = "it was allowed"
    elif said == "ParameterNotFound":
        found = "answered ParameterNotFound, so the read was let through and found no key"
    else:
        found = f"answered {said}"
    return Line(tried, said in _DENIED, found)


def inside_reads(ssm: Any, environment: str) -> list[Line]:
    """The session's own reads: the key, its history, its path, and recursively from `/`."""
    key, path = key_name(environment), broker_path(environment)
    return [
        read(ssm, f"read {key}", "get_parameter", Name=key, WithDecryption=False),
        read(
            ssm,
            f"read {key} with GetParameters",
            "get_parameters",
            Names=[key],
            WithDecryption=False,
        ),
        read(ssm, f"read {key}'s history", "get_parameter_history", Name=key, WithDecryption=False),
        read(
            ssm,
            f"read every parameter under {path}",
            "get_parameters_by_path",
            Path=path,
            WithDecryption=False,
        ),
        read(
            ssm,
            "read every parameter under /, recursively",
            "get_parameters_by_path",
            Path="/",
            Recursive=True,
            WithDecryption=False,
        ),
    ]


def outside_reads(ssm: Any, account: str, environment: str) -> list[Line]:
    """Another account's reads of the key, by its full ARN, as a read across accounts names it."""
    key, arn = key_name(environment), parameter_arn(account, key_name(environment))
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


Open = Callable[[str, str, "str | None", str], Any]


def main(argv: Sequence[str] | None = None, *, out: Any = None, opened: Open = of_profile) -> int:
    """Run one side of the drill and return its exit code, having printed each line."""
    out = out or sys.stdout
    parser = argparse.ArgumentParser(prog="python -m ithildinruntime.runtime.key_read")
    sides = parser.add_subparsers(dest="side", required=True)
    for side in ("inside", "outside"):
        given_side = sides.add_parser(side)
        given_side.add_argument("--environment", required=True, choices=sorted(ENVIRONMENTS))
        given_side.add_argument("--profile", required=True)
        if side == "outside":
            given_side.add_argument("--key-account", required=True)
    given = parser.parse_args(argv)
    if given.side == "outside" and _ACCOUNT.fullmatch(given.key_account) is None:
        print("unrun: --key-account is not a 12-digit account id", file=out)
        return UNRUN
    try:
        lines = _run(given, opened, out)
    except (NoRole, CallerUnknown, IamUnanswered) as error:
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


def _run(given: argparse.Namespace, opened: Open, out: Any) -> list[Line]:
    environment = given.environment
    if given.side == "inside":
        clients = opened(given.profile, REGION, INSIDE_POLICY, SESSION)
        account = clients.caller().split(":")[4]
        iam = clients.iam()
        roles = [r for r in iam.roles() if r[1] != execution_role(account, environment)]
        if not roles:
            raise _Unrun("the account listed no role but execution's")
        lines = [simulated(iam, name, role, account, environment) for name, role in roles]
        return [*lines, *inside_reads(clients.ssm(), environment)]
    try:
        clients = opened(given.profile, REGION, OUTSIDE_POLICY, SESSION)
    except NoRole:
        print(f"note: {given.profile} names no role, so its own login reads, unnarrowed", file=out)
        clients = opened(given.profile, REGION, None, SESSION)
    if clients.caller().split(":")[4] == given.key_account:
        raise _Unrun("outside runs from another account than the key's")
    return outside_reads(clients.ssm(), given.key_account, environment)


if __name__ == "__main__":
    sys.exit(main())
