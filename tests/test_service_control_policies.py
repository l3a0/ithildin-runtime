"""The service control policies on each runtime account refuse the broker key to all but execution.

`infra/organization/<environment>.json` is the policy the owner attaches to that
environment's account from the organization's management account, as
docs/what-a-person-runs.md's `#### Attach each account's service control policy` says. A
service control policy binds every principal in the account, its root user and
`OrganizationAccountAccessRole` included, which no role's own policy can. These cases
evaluate each statement of #479 against every principal the account holds, and fail a file
that refuses one principal too few or too many.

No pull request job holds an AWS credential, so IAM's own simulator cannot run before a
merge. The evaluator here is this repository's own, as `tests/test_workflow_rules.py` is.
No maintained evaluator decides a service control policy offline: AWS's simulator and IAM
Access Analyzer both answer over the network. So the evaluator implements only what the
files use, and fails closed on anything else.

1. A statement holds `Sid`, `Effect`, `Action`, `Resource` and `Condition` alone, and its
   effect is `Deny`. An `Allow` in a service control policy grants nothing, and
   `NotAction` or `NotResource` would need matching this evaluator does not do.
2. A condition is `ArnLike` or `ArnNotLike` on `aws:PrincipalArn` alone. IAM's simulator
   reports no missing context value for a service control policy, so a condition on a key
   the key-read drill does not fill in would read as refused where a real call gets
   through. Any other operator or key fails the file.
3. An action matches with `*` and `?` and without regard to case, and a resource with `*`
   and `?` and with regard to case, as IAM matches them. `ArnLike` compares each of an
   ARN's six colon-separated parts on its own, so `arn:aws:iam::*:role/x` does not match a
   role named `x` at another path.

A service control policy's refusal depends only on the request, never on what the
principal's own policies grant. So a principal here is its ARN. The roles each
environment's bootstrap module makes are read from `infra/modules/bootstrap/tests/policies/`,
and every environment adds the owner's role, the root user, a stand-in role holding
`AdministratorAccess` that no module makes, the roles PR #492 built for #485, the roles #398
adds, and roles planted to look like execution: one of execution's name at another path,
and each other environment's execution role.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
POLICIES = REPO_ROOT / "infra" / "organization"
PINNED = REPO_ROOT / "infra" / "modules" / "bootstrap" / "tests" / "policies"

# The account in every ARN a case builds. No policy file names an account.
ACCOUNT = "000000000000"
# AWS caps a service control policy at 10,240 characters, and counts the spaces the CLI
# sends. The owner sends each file minified, and this keeps each under half the cap, with
# room for a renamed role.
MOST = 4600

ENVIRONMENTS = ("test", "shadow", "paper")
# The role that changes each environment's VM, beside the owner's. Shadow's apply role is
# its VM change credential, as infra/shadow/bootstrap/main.tf's apply_changes_vm says, and
# paper's is the VM change role PR #492 built for #485. Test has no VM.
VM_CHANGE = {"test": None, "shadow": "apply", "paper": "vm-change"}

OWNER = f"arn:aws:iam::{ACCOUNT}:role/OrganizationAccountAccessRole"


def role(name: str, path: str = "/") -> str:
    return f"arn:aws:iam::{ACCOUNT}:role{path}{name}"


def ours(environment: str, name: str) -> str:
    return role(f"ithildin-{environment}-{name}")


# -- the evaluator ----------------------------------------------------------------------


class Unsupported(Exception):
    """A statement uses something the evaluator does not implement, so it cannot be judged."""


_ELEMENTS = {"Sid", "Effect", "Action", "Resource", "Condition"}
_OPERATORS = {"arnlike": False, "arnnotlike": True}
_KEYS = {"aws:principalarn"}


def _listed(value: Any) -> list[str]:
    return [value] if isinstance(value, str) else list(value)


def _arn_like(value: str, pattern: str) -> bool:
    """IAM's ArnLike: each of the six colon-separated parts matched on its own."""
    have, want = value.split(":", 5), pattern.split(":", 5)
    return len(have) == len(want) == 6 and all(map(fnmatchcase, have, want))


def _condition_holds(condition: dict[str, Any], principal: str) -> bool:
    for operator, keys in condition.items():
        if operator.lower() not in _OPERATORS:
            raise Unsupported(f"condition operator {operator}")
        for key, patterns in keys.items():
            if key.lower() not in _KEYS:
                raise Unsupported(f"condition key {key}")
            matched = any(_arn_like(principal, each) for each in _listed(patterns))
            if matched == _OPERATORS[operator.lower()]:
                return False
    return True


def refusals(policy: dict[str, Any], principal: str, action: str, resource: str) -> list[str]:
    """The Sids of the statements in `policy` that refuse `principal` `action` on `resource`."""
    found = []
    for statement in _listed_statements(policy):
        unknown = set(statement) - _ELEMENTS
        if unknown or statement.get("Effect") != "Deny":
            raise Unsupported(
                f"statement {statement.get('Sid')}: {sorted(unknown) or 'not a Deny'}"
            )
        actions = _listed(statement["Action"])
        if not any(fnmatchcase(action.lower(), each.lower()) for each in actions):
            continue
        if not any(fnmatchcase(resource, each) for each in _listed(statement["Resource"])):
            continue
        if _condition_holds(statement.get("Condition", {}), principal):
            found.append(statement["Sid"])
    return found


def _listed_statements(policy: dict[str, Any]) -> list[dict[str, Any]]:
    statements = policy["Statement"]
    return [statements] if isinstance(statements, dict) else statements


# -- what each statement must refuse, and to whom -----------------------------------------


def _parameter(path: str, region: str = "us-east-1") -> str:
    return f"arn:aws:ssm:{region}:{ACCOUNT}:parameter/{path}"


def _module_list(sid: str) -> list[str]:
    """Every action a statement of the bootstrap module's pinned role policies lists.

    A wildcard stands for one action it covers, so an action the module adds to its own
    refusal is one this policy must refuse too.
    """
    found: set[str] = set()
    for pinned in PINNED.glob("*/*.json"):
        for statement in _listed_statements(json.loads(pinned.read_text())):
            if statement.get("Sid") == sid:
                found.update(each.replace("*", "Anything") for each in _listed(statement["Action"]))
    assert found, f"no pinned role policy holds {sid}"
    return sorted(found)


ROLE_WRITES = [
    "iam:CreateRole",
    "iam:DeleteRole",
    "iam:UpdateAssumeRolePolicy",
    "iam:PutRolePolicy",
    "iam:DeleteRolePolicy",
    "iam:AttachRolePolicy",
    "iam:DetachRolePolicy",
    "iam:PutRolePermissionsBoundary",
    "iam:DeleteRolePermissionsBoundary",
    "iam:TagRole",
    "iam:UntagRole",
    "iam:UpdateRole",
    "iam:UpdateRoleDescription",
]
PROFILE_WRITES = [
    "iam:CreateInstanceProfile",
    "iam:DeleteInstanceProfile",
    "iam:AddRoleToInstanceProfile",
    "iam:RemoveRoleFromInstanceProfile",
    "iam:TagInstanceProfile",
    "iam:UntagInstanceProfile",
]
PROVIDER_WRITES = [
    "iam:CreateOpenIDConnectProvider",
    "iam:DeleteOpenIDConnectProvider",
    "iam:UpdateOpenIDConnectProviderThumbprint",
    "iam:AddClientIDToOpenIDConnectProvider",
    "iam:RemoveClientIDFromOpenIDConnectProvider",
    "iam:TagOpenIDConnectProvider",
    "iam:UntagOpenIDConnectProvider",
]
# Each role whose trust or policy, rewritten, hands someone a way to act as execution:
# execution itself, the VM's role that assumes it, and every role that can change what
# the VM runs or which code it deploys. The drift role joins them because it reads every
# root's state, and a rewritten drift role could read what an apply writes there. The
# image build's role is left out, because the image the VM boots is chosen by tags the
# account's policy refuses to all but the VM change credential, not by that role.
ACTS_AS_EXECUTION = ["execution", "vm", "apply", "deploy", "vm-change", "promotion", "drift"]
# A managed policy of the environment's, such as shadow's apply role's VM grants, rewritten
# by a new default version.
POLICY_WRITES = ["iam:CreatePolicyVersion", "iam:SetDefaultPolicyVersion", "iam:DeletePolicy"]
# Each pinned file that is a managed policy rather than a role, and the role it is attached
# to: shadow's apply role's VM grants, and paper's VM change role's.
MANAGED_POLICY_ROLE = {"apply-vm": "apply", "vm-change-vm": "vm-change"}

# Routes to the VM, or to the key, that the bootstrap module's own refusals do not list,
# so the cases name them here rather than through _module_list.
# A parameter shared with another account, which no policy here binds.
SHARING = ["ssm:PutResourcePolicy", "ssm:DeleteResourcePolicy"]
# A command on the VM: a batch of associations; a maintenance window's task, which
# Systems Manager runs under its own service-linked role where the task names no role; a
# new or rewritten Systems Manager document, which a command or an association can name,
# such as Session Manager's preferences, whose shell profile runs at the start of the
# owner's next session; and a recovery or migration into the VM, which Elastic Disaster
# Recovery and Application Migration Service run under their own service-linked roles.
COMMANDS = [
    "ssm:CreateAssociationBatch",
    "ssm:CreateMaintenanceWindow",
    "ssm:UpdateMaintenanceWindow",
    "ssm:RegisterTargetWithMaintenanceWindow",
    "ssm:UpdateMaintenanceWindowTarget",
    "ssm:RegisterTaskWithMaintenanceWindow",
    "ssm:UpdateMaintenanceWindowTask",
    "ssm:CreateDocument",
    "ssm:UpdateDocument",
    "ssm:UpdateDocumentDefaultVersion",
    "drs:StartRecovery",
    "drs:UpdateLaunchConfiguration",
    "mgn:StartCutover",
    "mgn:UpdateLaunchConfiguration",
    # An action only the service's wildcard covers, so a file that names actions fails.
    "drs:AnyAction",
    "mgn:AnyAction",
]
# An instance launched outside RunInstances, a root volume swapped by hand, and a tag on
# any EC2 resource, at its creation too, since the recovery services and the VM's image
# lookup both read tags.
LAUNCHES = [
    "ec2:CreateFleet",
    "ec2:ModifyFleet",
    "ec2:RequestSpotFleet",
    "ec2:ModifySpotFleetRequest",
    "ec2:RequestSpotInstances",
    "ec2:AttachVolume",
    "ec2:DetachVolume",
    "ec2:CreateTags",
    "ec2:DeleteTags",
]


# The wildcards a file may name beyond the actions its cases and the module's lists hold.
# Every other action a file names must be one of those, exactly, so a wildcard that covers
# a case but reaches past it, such as ec2:* in the VM's statement, fails.
WILDCARDS = {
    "RefuseChangingWhoActsAsExecution": [
        f"iam:{verb}*"
        for verb in (
            "Add",
            "Attach",
            "Create",
            "Delete",
            "Detach",
            "Put",
            "Remove",
            "Set",
            "Tag",
            "Untag",
            "Update",
        )
    ],
    "RefuseRemoteSessionsAndCommands": ["drs:*", "mgn:*"],
}


def _module_patterns(sid: str) -> set[str]:
    """The actions a statement of the module's pinned role policies lists, as written."""
    found: set[str] = set()
    for pinned in PINNED.glob("*/*.json"):
        for statement in _listed_statements(json.loads(pinned.read_text())):
            if statement.get("Sid") == sid:
                found.update(_listed(statement["Action"]))
    return found


def cases(environment: str) -> dict[str, tuple[list[tuple[str, str]], set[str]]]:
    """Each statement's Sid, the requests it must refuse, and the principals it spares."""
    others = [e for e in ENVIRONMENTS if e != environment]
    owner = {OWNER}
    changers = owner | (
        {ours(environment, VM_CHANGE[environment])} if VM_CHANGE[environment] else set()
    )
    keys = [_parameter(f"ithildin/{e}/broker/key") for e in (environment, *others)]
    keys.append(_parameter(f"ithildin/{environment}/broker/key", "us-west-2"))
    # Any other name under the broker path, which the refusal covers as the key.
    keys.append(_parameter(f"ithildin/{environment}/broker/other"))
    reads = ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParameterHistory", "ssm:getparameter"]
    paths = ["", "ithildin", f"ithildin/{environment}", f"ithildin/{environment}/broker"]
    roles = [ours(environment, name) for name in ACTS_AS_EXECUTION] + [OWNER]
    managed = [
        f"arn:aws:iam::{ACCOUNT}:policy/ithildin-{environment}-{name}"
        for name in (*MANAGED_POLICY_ROLE, "session-ready-schedule-boundary")
    ]
    profile = f"arn:aws:iam::{ACCOUNT}:instance-profile/ithildin-{environment}-vm"
    provider = f"arn:aws:iam::{ACCOUNT}:oidc-provider/token.actions.githubusercontent.com"
    instance = f"arn:aws:ec2:us-east-1:{ACCOUNT}:instance/i-0123456789abcdef0"
    # A request names a resource's ARN, so the VM's statement is asked about real ones too.
    vm_parts = [
        "*",
        instance,
        f"arn:aws:ec2:us-east-1:{ACCOUNT}:launch-template/lt-0123456789abcdef0",
        "arn:aws:ec2:us-east-1::image/ami-0123456789abcdef0",
        f"arn:aws:autoscaling:us-east-1:{ACCOUNT}:autoScalingGroup:uuid:"
        f"autoScalingGroupName/ithildin-{environment}-vm",
    ]
    return {
        "RefuseTheBrokerKey": (
            [(a, k) for a in reads for k in keys],
            {ours(environment, "execution")},
        ),
        "RefuseRecursiveParameterReads": (
            [("ssm:GetParametersByPath", _parameter(p)) for p in paths]
            + [("ssm:GetParametersByPath", _parameter("", "us-west-2"))],
            set(),
        ),
        "RefuseParameterWrites": (
            [
                (a, p)
                for a in [*_module_list("RefuseParameterWrites"), *SHARING]
                for p in (
                    _parameter(f"ithildin/{environment}/broker/key"),
                    _parameter(f"ithildin/{environment}/deadman"),
                    _parameter(f"ithildin/{environment}/broker/key", "us-west-2"),
                    _parameter("ithildin/other/x"),
                )
            ],
            owner,
        ),
        "RefuseChangingWhoActsAsExecution": (
            [(a, r) for a in ROLE_WRITES for r in roles]
            + [(a, profile) for a in PROFILE_WRITES]
            + [(a, provider) for a in PROVIDER_WRITES]
            + [(a, p) for a in POLICY_WRITES for p in managed],
            owner,
        ),
        "RefusePassingTheVMsRole": ([("iam:PassRole", ours(environment, "vm"))], changers),
        "RefuseRemoteSessionsAndCommands": (
            [
                (a, r)
                for a in [*_module_list("RefuseRemoteSessionsAndCommands"), *COMMANDS]
                for r in ("*", instance)
            ],
            owner,
        ),
        "RefuseChangingTheVM": (
            [(a, r) for a in [*_module_list("RefuseChangingTheVM"), *LAUNCHES] for r in vm_parts],
            changers,
        ),
        "RefuseLeavingTheOrganization": ([("organizations:LeaveOrganization", "*")], set()),
    }


def principals(environment: str) -> set[str]:
    """Every principal the account holds, and the ones planted to look like an exempt one."""
    made = {
        ours(environment, pinned.stem)
        for pinned in (PINNED / environment).glob("*.json")
        if pinned.stem not in MANAGED_POLICY_ROLE
    }
    # Every role the policy names, whether or not this environment makes it yet.
    named = {ours(environment, name) for name in (*ACTS_AS_EXECUTION, "image")}
    # Roles made outside the bootstrap module: test's CI role, and the session-ready
    # check's two roles.
    if environment == "test":
        named.add(ours(environment, "ci"))
    else:
        named |= {
            ours(environment, f"session-ready-{environment}-{end}") for end in ("due", "route")
        }
    # Each exempt role's name at another path, and a name that only starts with it.
    exempt = [f"ithildin-{environment}-execution", "OrganizationAccountAccessRole"]
    if VM_CHANGE[environment]:
        exempt.append(f"ithildin-{environment}-{VM_CHANGE[environment]}")
    changer = VM_CHANGE[environment]
    planted = {
        *(role(name, "/planted/") for name in exempt),
        *(role(f"{name}-x") for name in exempt),
        # A name one letter off, and a user whose path ends in role/ and then the name.
        *(role(name[:-1] + "x") for name in exempt),
        *(f"arn:aws:iam::{ACCOUNT}:user/role/{name}" for name in exempt),
        *(ours(e, "execution") for e in ENVIRONMENTS if e != environment),
        *(ours(e, changer) for e in ENVIRONMENTS if e != environment and changer),
    }
    standing = {OWNER, f"arn:aws:iam::{ACCOUNT}:root", role("stand-in-administrator")}
    return made | named | planted | standing


# The bootstrap module's workers other than execution, as its roles file lists them.
WORKERS = ["supervisor", "data", "alpha", "cost", "risk", "portfolio", "monitoring"]


def needed(environment: str) -> list[tuple[str, str, str]]:
    """Requests outside every statement's class, as principal, action, resource.

    No statement may refuse one. They catch a refusal widened in place, such as the key's
    to every parameter, which the cases alone cannot see because each asks only whether a
    request is refused.
    """
    return [
        (OWNER, "ec2:TerminateInstances", "*"),
        (OWNER, "ssm:PutParameter", _parameter(f"ithildin/{environment}/broker/key")),
        (
            ours(environment, "vm"),
            "ssm:GetParameter",
            _parameter(f"ithildin/{environment}/heartbeat/x"),
        ),
        (role("stand-in-administrator"), "s3:PutObject", "arn:aws:s3:::ithildin-bucket/x"),
        (role("stand-in-administrator"), "ssm:PutParameter", _parameter("elsewhere/x")),
        # A read or write on each service a statement covers, so a wildcard over that
        # service, which reaches the statement's own cases too, fails. EC2 Instance
        # Connect has none, because the policy refuses its every action.
        (role("stand-in-administrator"), "ec2:DescribeInstances", "*"),
        (role("stand-in-administrator"), "autoscaling:DescribeAutoScalingGroups", "*"),
        (role("stand-in-administrator"), "imagebuilder:GetImage", "*"),
        (role("stand-in-administrator"), "iam:GetRole", ours(environment, "execution")),
        (role("stand-in-administrator"), "iam:CreateRole", ours(environment, "strategy")),
        (role("stand-in-administrator"), "iam:PassRole", ours(environment, "image")),
        (role("stand-in-administrator"), "organizations:DescribeOrganization", "*"),
        # A resource beside each one a statement names, so a resource widened past its
        # class, such as every instance profile, fails.
        (
            role("stand-in-administrator"),
            "iam:CreateInstanceProfile",
            f"arn:aws:iam::{ACCOUNT}:instance-profile/other",
        ),
        (
            role("stand-in-administrator"),
            "iam:AddRoleToInstanceProfile",
            f"arn:aws:iam::{ACCOUNT}:instance-profile/ithildin-{environment}-image",
        ),
        (role("stand-in-administrator"), "iam:PutRolePolicy", ours(environment, "image")),
        (
            role("stand-in-administrator"),
            "iam:CreatePolicy",
            f"arn:aws:iam::{ACCOUNT}:policy/other",
        ),
        (
            role("stand-in-administrator"),
            "iam:CreateOpenIDConnectProvider",
            f"arn:aws:iam::{ACCOUNT}:oidc-provider/other.example.com",
        ),
        (role("stand-in-administrator"), "iam:PassRole", ours(environment, "vm-change")),
        # A write on each of the module's other workers' roles, whose names sit beside the
        # roles the statement names, such as data beside deploy and portfolio beside
        # promotion, so a role pattern widened to a worker's role fails.
        *(
            (role("stand-in-administrator"), "iam:PutRolePolicy", ours(environment, worker))
            for worker in WORKERS
        ),
    ]


def problems(environment: str, text: str) -> list[str]:
    """Every way the policy file's `text` fails its environment's cases, or none."""
    found = []
    if re.search(r"(?<![0-9])[0-9]{12}(?![0-9])", text):
        found.append("the file holds a 12-digit number, which could be an account id")
    policy = json.loads(text)
    minified = json.dumps(policy, separators=(",", ":"))
    if len(minified) > MOST:
        found.append(f"minified, the policy is {len(minified)} characters, over {MOST}")
    expected = cases(environment)
    sids = [statement.get("Sid") for statement in _listed_statements(policy)]
    if sorted(sids) != sorted(expected):
        found.append(f"the statements are {sids}, not {sorted(expected)}")
    everyone = principals(environment)
    for sid, (requests, spared) in expected.items():
        for action, resource in requests:
            for principal in sorted(everyone | spared):
                try:
                    said = refusals(policy, principal, action, resource)
                except Unsupported as error:
                    return [*found, f"the evaluator cannot judge it: {error}"]
                if principal in spared and said:
                    found.append(f"{sid}: {principal} is refused {action} on {resource} by {said}")
                elif principal not in spared and sid not in said:
                    found.append(f"{sid}: {principal} is not refused {action} on {resource}")
    # Each action a statement names is one its cases or the module's lists name, or one of
    # its declared wildcards, and each declared wildcard is named, so a statement widened
    # by a new action, or narrowed from a wildcard to the actions its cases name, fails.
    # A case's stand-in for any action under a wildcard names no real action, so it is
    # left out. Each resource reaches one of its cases, and `needed()` asks about the
    # resources beside each, so a resource added or widened past its class fails.
    for statement in _listed_statements(policy):
        sid = statement.get("Sid")
        requests = expected.get(sid, ([], set()))[0]
        named = {a.lower() for a, _ in requests if not a.endswith(("Anything", "AnyAction"))}
        named |= {a.lower() for a in (*_module_patterns(sid), *WILDCARDS.get(sid, []))}
        actions = _listed(statement["Action"])
        for action in actions:
            if action.lower() not in named:
                found.append(f"{sid}: no case or list names {action}")
        for wildcard in WILDCARDS.get(sid, []):
            if wildcard.lower() not in {a.lower() for a in actions}:
                found.append(f"{sid}: does not name {wildcard}")
        for resource in _listed(statement["Resource"]):
            if not any(fnmatchcase(r, resource) for _, r in requests):
                found.append(f"{statement.get('Sid')}: no case asks about {resource}")
    for principal, action, resource in needed(environment):
        said = refusals(policy, principal, action, resource)
        if said:
            found.append(
                f"{principal} is refused {action} on {resource}, which it needs, by {said}"
            )
    return found


def _text(environment: str) -> str:
    return (POLICIES / f"{environment}.json").read_text()


# -- the files ----------------------------------------------------------------------------


def test_there_is_one_policy_for_each_runtime_account() -> None:
    assert sorted(p.stem for p in POLICIES.glob("*.json")) == sorted(ENVIRONMENTS)


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_each_policy_refuses_what_it_must_and_spares_whom_it_must(environment: str) -> None:
    assert problems(environment, _text(environment)) == []


def test_shadow_alone_changes_its_vm_with_its_apply_role() -> None:
    # VM_CHANGE says which role each environment's VM change credential is. The bootstrap's
    # apply_changes_vm is what makes the apply role that credential, so the two agree.
    for environment, changer in VM_CHANGE.items():
        main = REPO_ROOT / "infra" / environment / "bootstrap" / "main.tf"
        setting = re.search(r"apply_changes_vm\s*=\s*(true|false)", main.read_text())
        assert (setting is not None and setting[1] == "true") == (changer == "apply"), environment


# -- each mutant fails the cases ----------------------------------------------------------


def _drop(sid: str) -> Callable[[dict[str, Any], str], None]:
    def mutate(policy: dict[str, Any], environment: str) -> None:
        policy["Statement"] = [s for s in policy["Statement"] if s["Sid"] != sid]

    return mutate


def _statement(policy: dict[str, Any], sid: str) -> dict[str, Any]:
    return next(s for s in policy["Statement"] if s["Sid"] == sid)


def _spare(sid: str, arn: str) -> Callable[[dict[str, Any], str], None]:
    def mutate(policy: dict[str, Any], environment: str) -> None:
        statement = _statement(policy, sid)
        keys = statement.setdefault("Condition", {}).setdefault("ArnNotLike", {})
        spared = _listed(keys.get("aws:PrincipalArn", []))
        keys["aws:PrincipalArn"] = [*spared, arn.replace("ENV", environment)]

    return mutate


def _widen_execution(pattern: str) -> Callable[[dict[str, Any], str], None]:
    def mutate(policy: dict[str, Any], environment: str) -> None:
        condition = _statement(policy, "RefuseTheBrokerKey")["Condition"]["ArnNotLike"]
        condition["aws:PrincipalArn"] = pattern.replace("ENV", environment)

    return mutate


def _narrow_key(policy: dict[str, Any], environment: str) -> None:
    _statement(policy, "RefuseTheBrokerKey")["Resource"] = (
        f"arn:aws:ssm:*:*:parameter/ithildin/{environment}/broker/*"
    )


def _unfilled_key(policy: dict[str, Any], environment: str) -> None:
    condition = _statement(policy, "RefuseTheBrokerKey")["Condition"]
    condition["StringNotEquals"] = {"aws:SourceVpce": "vpce-0123456789abcdef0"}


def _drop_action(sid: str, action: str) -> Callable[[dict[str, Any], str], None]:
    def mutate(policy: dict[str, Any], environment: str) -> None:
        statement = _statement(policy, sid)
        statement["Action"] = [a for a in _listed(statement["Action"]) if a != action]

    return mutate


def _drop_resource(sid: str, suffix: str) -> Callable[[dict[str, Any], str], None]:
    def mutate(policy: dict[str, Any], environment: str) -> None:
        statement = _statement(policy, sid)
        statement["Resource"] = [
            r
            for r in _listed(statement["Resource"])
            if not r.endswith(suffix.replace("ENV", environment))
        ]

    return mutate


def _allow(policy: dict[str, Any], environment: str) -> None:
    _statement(policy, "RefuseLeavingTheOrganization")["Effect"] = "Allow"


def _not_resource(policy: dict[str, Any], environment: str) -> None:
    statement = _statement(policy, "RefuseRecursiveParameterReads")
    statement["NotResource"] = statement.pop("Resource")


def _only(sid: str, arn: str) -> Callable[[dict[str, Any], str], None]:
    """Spare `arn` alone, so a principal the statement must spare is refused."""

    def mutate(policy: dict[str, Any], environment: str) -> None:
        condition = {"ArnNotLike": {"aws:PrincipalArn": arn.replace("ENV", environment)}}
        _statement(policy, sid)["Condition"] = condition

    return mutate


def _refuse_execution(policy: dict[str, Any], environment: str) -> None:
    del _statement(policy, "RefuseTheBrokerKey")["Condition"]


def _extra_statement(policy: dict[str, Any], environment: str) -> None:
    extra = {"Sid": "RefuseSomethingElse", "Effect": "Deny", "Action": "s3:*", "Resource": "*"}
    policy["Statement"].append(extra)


def _principal_element(policy: dict[str, Any], environment: str) -> None:
    _statement(policy, "RefuseLeavingTheOrganization")["Principal"] = "*"


OWNER_PATTERN = "arn:aws:iam::*:role/OrganizationAccountAccessRole"
CHANGER_PATTERN = {e: f"arn:aws:iam::*:role/ithildin-{e}-{c}" for e, c in VM_CHANGE.items() if c}


def _widen_changer(widened: Callable[[str], str]) -> Callable[[dict[str, Any], str], None]:
    def mutate(policy: dict[str, Any], environment: str) -> None:
        patterns = [OWNER_PATTERN, widened(environment)]
        _statement(policy, "RefuseChangingTheVM")["Condition"] = {
            "ArnNotLike": {"aws:PrincipalArn": patterns}
        }

    return mutate


def _spare_each(sid: str, arns: list[str]) -> Callable[[dict[str, Any], str], None]:
    def mutate(policy: dict[str, Any], environment: str) -> None:
        for arn in arns:
            _spare(sid, arn)(policy, environment)

    return mutate


def _add_action(sid: str, action: str) -> Callable[[dict[str, Any], str], None]:
    def mutate(policy: dict[str, Any], environment: str) -> None:
        statement = _statement(policy, sid)
        statement["Action"] = [*_listed(statement["Action"]), action]

    return mutate


def _swap_action(
    sid: str, action: str, instead: list[str]
) -> Callable[[dict[str, Any], str], None]:
    def mutate(policy: dict[str, Any], environment: str) -> None:
        statement = _statement(policy, sid)
        kept = [a for a in _listed(statement["Action"]) if a != action]
        statement["Action"] = [*kept, *instead]

    return mutate


def _add_resource(sid: str, resource: str) -> Callable[[dict[str, Any], str], None]:
    def mutate(policy: dict[str, Any], environment: str) -> None:
        statement = _statement(policy, sid)
        added = resource.replace("ENV", environment)
        statement["Resource"] = [*_listed(statement["Resource"]), added]

    return mutate


def _set_resource_entry(sid: str, old: str, new: str) -> Callable[[dict[str, Any], str], None]:
    def mutate(policy: dict[str, Any], environment: str) -> None:
        statement = _statement(policy, sid)
        was, now = old.replace("ENV", environment), new.replace("ENV", environment)
        statement["Resource"] = [now if r == was else r for r in _listed(statement["Resource"])]

    return mutate


def _repeat(sid: str) -> Callable[[dict[str, Any], str], None]:
    def mutate(policy: dict[str, Any], environment: str) -> None:
        policy["Statement"].append(copy.deepcopy(_statement(policy, sid)))

    return mutate


def _set_resource(sid: str, resource: str) -> Callable[[dict[str, Any], str], None]:
    def mutate(policy: dict[str, Any], environment: str) -> None:
        _statement(policy, sid)["Resource"] = resource.replace("ENV", environment)

    return mutate


def _key_only(policy: dict[str, Any], environment: str) -> None:
    _statement(policy, "RefuseTheBrokerKey")["Resource"] = (
        "arn:aws:ssm:*:*:parameter/ithildin/*/broker/key"
    )


MUTANTS: dict[str, Callable[[dict[str, Any], str], None]] = {
    **{f"drop {sid}": _drop(sid) for sid in cases("paper")},
    "execution's exemption widened to every environment's": _widen_execution(
        "arn:aws:iam::*:role/ithildin-*-execution"
    ),
    "execution's exemption widened to any path": _widen_execution(
        "arn:aws:iam::*:role/*ithildin-ENV-execution"
    ),
    "the key's refusal narrowed to the environment's own path": _narrow_key,
    "the key's refusal narrowed to one name under the broker path": _key_only,
    "execution's exemption widened by one character": _widen_execution(
        "arn:aws:iam::*:role/ithildin-ENV-executio?"
    ),
    "execution's exemption widened to any resource type": _widen_execution(
        "arn:aws:iam::*:*role/ithildin-ENV-execution"
    ),
    "the recursive read narrowed to one region": _set_resource(
        "RefuseRecursiveParameterReads", "arn:aws:ssm:us-east-1:*:*"
    ),
    "a parameter write narrowed to the environment's own path": _set_resource(
        "RefuseParameterWrites", "arn:aws:ssm:*:*:parameter/ithildin/ENV/*"
    ),
    "the key's refusal widened to every parameter under /ithildin/": _set_resource(
        "RefuseTheBrokerKey", "arn:aws:ssm:*:*:parameter/ithildin/*"
    ),
    "the parameter writes widened to every resource": _set_resource("RefuseParameterWrites", "*"),
    "a statement given an action no case asks about": _add_action(
        "RefuseLeavingTheOrganization", "ec2:DescribeInstances"
    ),
    "the owner refused the termination a VM drill takes": _add_action(
        "RefuseLeavingTheOrganization", "ec2:TerminateInstances"
    ),
    "a parameter write refused to the owner by another statement": _add_action(
        "RefuseRecursiveParameterReads", "ssm:PutParameter"
    ),
    "the VM's statement widened to every EC2 action": _add_action("RefuseChangingTheVM", "ec2:*"),
    "the VM's statement widened to every EC2 creation": _add_action(
        "RefuseChangingTheVM", "ec2:Create*"
    ),
    "a wildcard swapped for its case's stand-in": _swap_action(
        "RefuseChangingTheVM", "imagebuilder:Create*", ["imagebuilder:CreateAnything"]
    ),
    "a recovery wildcard swapped for named actions": _swap_action(
        "RefuseRemoteSessionsAndCommands",
        "drs:*",
        ["drs:StartRecovery", "drs:UpdateLaunchConfiguration", "drs:AnyAction"],
    ),
    "the IAM tag wildcard swapped for the actions its cases name": _swap_action(
        "RefuseChangingWhoActsAsExecution",
        "iam:Tag*",
        ["iam:TagRole", "iam:TagInstanceProfile", "iam:TagOpenIDConnectProvider"],
    ),
    "the IAM writes widened to a role no case names": _add_resource(
        "RefuseChangingWhoActsAsExecution", "arn:aws:iam::*:role/ithildin-ENV-alpha"
    ),
    "the promotion role widened to every role it starts": _set_resource_entry(
        "RefuseChangingWhoActsAsExecution",
        "arn:aws:iam::*:role/ithildin-ENV-promotion",
        "arn:aws:iam::*:role/ithildin-ENV-p*",
    ),
    "the deploy role widened to the data worker's": _set_resource_entry(
        "RefuseChangingWhoActsAsExecution",
        "arn:aws:iam::*:role/ithildin-ENV-deploy",
        "arn:aws:iam::*:role/ithildin-ENV-d*",
    ),
    "the apply role widened to the alpha worker's": _set_resource_entry(
        "RefuseChangingWhoActsAsExecution",
        "arn:aws:iam::*:role/ithildin-ENV-apply",
        "arn:aws:iam::*:role/ithildin-ENV-a*",
    ),
    "the VM's role widened to the image build's": _set_resource_entry(
        "RefuseChangingWhoActsAsExecution",
        "arn:aws:iam::*:role/ithildin-ENV-vm",
        "arn:aws:iam::*:role/ithildin-ENV-?m*",
    ),
    "the VM's instance profile widened to the image's": _set_resource_entry(
        "RefuseChangingWhoActsAsExecution",
        "arn:aws:iam::*:instance-profile/ithildin-ENV-vm",
        "arn:aws:iam::*:instance-profile/ithildin-ENV-*",
    ),
    "a resource no case asks about": _add_resource(
        "RefuseChangingWhoActsAsExecution", "arn:aws:iam::*:role/ithildin-ENV-unasked"
    ),
    "the IAM writes widened to every instance profile": _add_resource(
        "RefuseChangingWhoActsAsExecution", "arn:aws:iam::*:instance-profile/*"
    ),
    "the pass refusal widened to the VM change role": _set_resource(
        "RefusePassingTheVMsRole", "arn:aws:iam::*:role/ithildin-*-vm*"
    ),
    "a statement repeated": _repeat("RefuseLeavingTheOrganization"),
    "the sessions' statement widened to every Systems Manager start": _add_action(
        "RefuseRemoteSessionsAndCommands", "ssm:Start*"
    ),
    "the VM's statement widened to every Image Builder action": _add_action(
        "RefuseChangingTheVM", "imagebuilder:*"
    ),
    "the VM's statement widened to every Auto Scaling action": _add_action(
        "RefuseChangingTheVM", "autoscaling:*"
    ),
    "the IAM writes widened to every resource": _set_resource(
        "RefuseChangingWhoActsAsExecution", "*"
    ),
    "the IAM writes widened to every IAM action": _add_action(
        "RefuseChangingWhoActsAsExecution", "iam:*"
    ),
    "the pass refusal widened to every role": _set_resource("RefusePassingTheVMsRole", "*"),
    "a session document's rewrite left out": _drop_action(
        "RefuseRemoteSessionsAndCommands", "ssm:UpdateDocument"
    ),
    "a recovery into the VM left out": _drop_action("RefuseRemoteSessionsAndCommands", "drs:*"),
    "a migration into the VM left out": _drop_action("RefuseRemoteSessionsAndCommands", "mgn:*"),
    "a tag on the VM left out": _drop_action("RefuseChangingTheVM", "ec2:CreateTags"),
    "the VM's statement matching no real resource": _set_resource("RefuseChangingTheVM", "?"),
    "the key's refusal narrowed to one region": _set_resource(
        "RefuseTheBrokerKey", "arn:aws:ssm:us-east-1:*:parameter/ithildin/*/broker/*"
    ),
    "a parameter write narrowed to one region": _set_resource(
        "RefuseParameterWrites", "arn:aws:ssm:us-east-1:*:parameter/ithildin/*"
    ),
    "the roles made outside the bootstrap spared the key": _spare_each(
        "RefuseTheBrokerKey",
        ["arn:aws:iam::*:role/ithildin-ENV-session-ready-*", "arn:aws:iam::*:role/ithildin-ENV-ci"],
    ),
    "the managed policies narrowed to the apply role's": _set_resource(
        "RefuseChangingWhoActsAsExecution", "arn:aws:iam::*:policy/ithildin-ENV-apply-vm"
    ),
    "a condition on a key the simulator does not fill in": _unfilled_key,
    "the owner spared the key": _spare("RefuseTheBrokerKey", OWNER.replace(ACCOUNT, "*")),
    "the stand-in spared a write": _spare(
        "RefuseParameterWrites", "arn:aws:iam::*:role/stand-in-*"
    ),
    "the deploy role spared the VM's role": _spare(
        "RefusePassingTheVMsRole", "arn:aws:iam::*:role/ithildin-ENV-deploy"
    ),
    "a planted role spared changing the VM": _spare(
        "RefuseChangingTheVM", "arn:aws:iam::*:role/planted/*"
    ),
    "every role spared a remote session": _spare(
        "RefuseRemoteSessionsAndCommands", "arn:aws:iam::*:role/*"
    ),
    "a trust rewrite left out": _drop_action("RefuseChangingWhoActsAsExecution", "iam:Update*"),
    "a role creation left out": _drop_action("RefuseChangingWhoActsAsExecution", "iam:Create*"),
    "an instance refresh left out": _drop_action(
        "RefuseChangingTheVM", "autoscaling:StartInstanceRefresh"
    ),
    "a remote command left out": _drop_action("RefuseRemoteSessionsAndCommands", "ssm:SendCommand"),
    "an alias rewrite left out": _drop_action("RefuseParameterWrites", "ssm:LabelParameterVersion"),
    "the VM's instance profile left out": _drop_resource(
        "RefuseChangingWhoActsAsExecution", "instance-profile/ithildin-ENV-vm"
    ),
    "the OIDC provider left out": _drop_resource(
        "RefuseChangingWhoActsAsExecution", "token.actions.githubusercontent.com"
    ),
    "the VM change role left out": _drop_resource(
        "RefuseChangingWhoActsAsExecution", "role/ithildin-ENV-vm-change"
    ),
    "an Allow statement": _allow,
    "a NotResource statement": _not_resource,
    "a Principal element": _principal_element,
    "a ninth statement": _extra_statement,
    "execution's exemption widened by a trailing wildcard": _widen_execution(
        "arn:aws:iam::*:role/ithildin-ENV-execution*"
    ),
    "the owner's exemption widened by a trailing wildcard": _only(
        "RefuseParameterWrites", "arn:aws:iam::*:role/OrganizationAccountAccess*"
    ),
    "the root user spared the key": _spare("RefuseTheBrokerKey", "arn:aws:iam::*:root"),
    "execution refused the key": _refuse_execution,
    "the owner refused a write": _only("RefuseParameterWrites", "arn:aws:iam::*:role/nobody"),
    "a parameter share left out": _drop_action("RefuseParameterWrites", "ssm:PutResourcePolicy"),
    "a batch of associations left out": _drop_action(
        "RefuseRemoteSessionsAndCommands", "ssm:CreateAssociationBatch"
    ),
    "a maintenance window's task left out": _drop_action(
        "RefuseRemoteSessionsAndCommands", "ssm:RegisterTaskWithMaintenanceWindow"
    ),
    "a root volume swap left out": _drop_action("RefuseChangingTheVM", "ec2:AttachVolume"),
    "a fleet launch left out": _drop_action("RefuseChangingTheVM", "ec2:CreateFleet"),
    "a policy's new default version left out": _drop_action(
        "RefuseChangingWhoActsAsExecution", "iam:Set*"
    ),
    "the owner's role left out": _drop_resource(
        "RefuseChangingWhoActsAsExecution", "role/OrganizationAccountAccessRole"
    ),
    "the environment's managed policies left out": _drop_resource(
        "RefuseChangingWhoActsAsExecution", "policy/ithildin-ENV-*"
    ),
}

# Mutants of the VM change credential, which test does not have.
CHANGER_MUTANTS: dict[str, Callable[[dict[str, Any], str], None]] = {
    "the VM change credential refused changing the VM": _only("RefuseChangingTheVM", OWNER_PATTERN),
    "the VM change credential refused passing the VM's role": _only(
        "RefusePassingTheVMsRole", OWNER_PATTERN
    ),
    "the VM change credential's exemption widened by a trailing wildcard": _widen_changer(
        lambda e: CHANGER_PATTERN[e] + "*"
    ),
    "the VM change credential's exemption widened to every environment's": _widen_changer(
        lambda e: f"arn:aws:iam::*:role/ithildin-*-{VM_CHANGE[e]}"
    ),
}


@pytest.mark.parametrize(
    ("mutant", "environment"),
    [(m, e) for m in sorted(MUTANTS) for e in ENVIRONMENTS]
    + [(m, e) for m in sorted(CHANGER_MUTANTS) for e in CHANGER_PATTERN],
)
def test_each_mutant_fails_the_cases(mutant: str, environment: str) -> None:
    policy = json.loads(_text(environment))
    before = copy.deepcopy(policy)
    {**MUTANTS, **CHANGER_MUTANTS}[mutant](policy, environment)
    assert policy != before, "the mutant changed nothing"
    assert problems(environment, json.dumps(policy, indent=2)) != []


@pytest.mark.parametrize("environment", ["shadow", "paper"])
def test_no_pinned_role_is_refused_what_its_own_policy_grants(environment: str) -> None:
    # A refusal widened past its class, such as the key's to every parameter, refuses a role
    # something it needs, like the VM's read of its heartbeat addresses. Each pinned role's
    # every allowed action and resource is asked of the policy, wildcards read as names.
    policy = json.loads(_text(environment))
    refused = []
    for pinned in sorted((PINNED / environment).glob("*.json")):
        who = ours(environment, MANAGED_POLICY_ROLE.get(pinned.stem, pinned.stem))
        for statement in _listed_statements(json.loads(pinned.read_text())):
            if statement.get("Effect") != "Allow" or "Action" not in statement:
                continue
            for action in _listed(statement["Action"]):
                for resource in _listed(statement.get("Resource", "*")):
                    said = refusals(policy, who, action.replace("*", "Anything"), resource)
                    if said:
                        refused.append((pinned.stem, action, resource, said))
    assert refused == []


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_an_account_id_in_a_file_fails_it(environment: str) -> None:
    text = _text(environment).replace(
        "arn:aws:iam::*:role/OrganizationAccountAccessRole",
        "arn:aws:iam::123456789012:role/OrganizationAccountAccessRole",
        1,
    )
    assert text != _text(environment)
    assert any("12-digit" in each for each in problems(environment, text))


def test_a_longer_run_of_digits_is_not_an_account_id() -> None:
    text = _text("paper").replace("ithildin/*/broker/*", "ithildin/*/broker/1234567890123", 1)
    assert text != _text("paper")
    assert not any("12-digit" in each for each in problems("paper", text))


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_a_policy_past_its_size_fails(environment: str) -> None:
    policy = json.loads(_text(environment))
    padding = [f"arn:aws:organizations::*:padding/{i:04d}" for i in range(80)]
    _statement(policy, "RefuseLeavingTheOrganization")["Resource"] = ["*", *padding]
    assert any("characters, over" in each for each in problems(environment, json.dumps(policy)))


@pytest.mark.parametrize(("extra", "fails"), [(0, False), (1, True)])
def test_the_size_limit_admits_exactly_its_count(extra: int, fails: bool) -> None:
    policy = json.loads(_text("paper"))
    resources = _statement(policy, "RefuseLeavingTheOrganization")
    resources["Resource"] = ["*", "pad"]
    short = len(json.dumps(policy, separators=(",", ":")))
    resources["Resource"][1] = "p" * (MOST - short + len("pad") + extra)
    assert len(json.dumps(policy, separators=(",", ":"))) == MOST + extra
    sized = [each for each in problems("paper", json.dumps(policy)) if "characters, over" in each]
    assert bool(sized) is fails


# -- the evaluator's own rules ------------------------------------------------------------


def test_arn_like_matches_each_part_on_its_own() -> None:
    assert _arn_like(role("x"), "arn:aws:iam::*:role/x")
    assert not _arn_like(role("x", "/p/"), "arn:aws:iam::*:role/x")
    assert not _arn_like(f"arn:aws:iam::{ACCOUNT}:root", "arn:aws:iam::*:role/*")
    # A wildcard in one part does not reach across a colon into the next.
    assert not _arn_like("arn:aws:iam::1:role/x", "arn:aws:*:role/x")
    # A pattern with fewer parts matches nothing, and a colon in the last part stays in it.
    assert not _arn_like(role("x"), "arn:aws:iam::*")
    assert _arn_like("arn:aws:ssm:r:1:parameter/a:b", "arn:aws:ssm:*:*:parameter/*")


def test_an_action_matches_without_regard_to_case_and_a_resource_with() -> None:
    policy = {
        "Statement": [{"Sid": "S", "Effect": "Deny", "Action": "SSM:Get*", "Resource": "arn:x:Key"}]
    }
    assert refusals(policy, OWNER, "ssm:getparameter", "arn:x:Key") == ["S"]
    assert refusals(policy, OWNER, "ssm:getparameter", "arn:x:key") == []


def test_a_negated_condition_spares_only_a_principal_it_names() -> None:
    statement = {
        "Sid": "S",
        "Effect": "Deny",
        "Action": "*",
        "Resource": "*",
        "Condition": {
            "ArnNotLike": {"aws:PrincipalArn": ["arn:aws:iam::*:role/a", "arn:aws:iam::*:role/b"]}
        },
    }
    policy = {"Statement": [statement]}
    assert refusals(policy, role("a"), "s:X", "r") == []
    assert refusals(policy, role("b"), "s:X", "r") == []
    assert refusals(policy, role("c"), "s:X", "r") == ["S"]
    statement["Condition"] = {"ArnLike": {"aws:PrincipalArn": "arn:aws:iam::*:role/a"}}
    assert refusals(policy, role("a"), "s:X", "r") == ["S"]
    assert refusals(policy, role("c"), "s:X", "r") == []


@pytest.mark.parametrize(
    "condition",
    [
        {"StringNotEquals": {"aws:PrincipalArn": "x"}},
        {"ArnNotLike": {"aws:SourceArn": "x"}},
        {"ArnNotLikeIfExists": {"aws:PrincipalArn": "x"}},
    ],
)
def test_a_condition_it_does_not_implement_cannot_be_judged(condition: dict[str, Any]) -> None:
    policy = {
        "Statement": [
            {"Sid": "S", "Effect": "Deny", "Action": "*", "Resource": "*", "Condition": condition}
        ]
    }
    with pytest.raises(Unsupported):
        refusals(policy, OWNER, "s:X", "r")


def test_the_workers_are_the_modules_own() -> None:
    roles = (REPO_ROOT / "infra" / "modules" / "bootstrap" / "roles.tf").read_text()
    listed = re.search(r"components\s*=\s*\[([^\]]*)\]", roles)
    assert listed is not None
    components = re.findall(r'"([^"]+)"', listed.group(1))
    # The log shipper's role writes log lines alone, so it gives no way to act as execution and
    # is not among the roles a refusal here names, as the image build's role is not.
    assert sorted(WORKERS) == sorted(c for c in components if c not in ("execution", "shipper"))


def test_the_pinned_roles_are_read() -> None:
    # A path or glob that matched nothing would leave only the roles named here.
    assert ours("shadow", "deploy") in principals("shadow")
    assert ours("paper", "supervisor") in principals("paper")
    assert principals("test") >= {OWNER, role("stand-in-administrator")}
    assert f"arn:aws:iam::{ACCOUNT}:root" in principals("paper")
