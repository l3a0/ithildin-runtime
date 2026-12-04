"""The drill "Reading the broker key": each check says held only where the read is refused.

Every check runs against fakes: an IAM simulator that answers from a table, an
SSM client that answers every call with one error code, and clients a profile
would open. Nothing here reaches AWS. Each test pairs the answer a refused read
gives with the one a read let through gives, so a check that says held whatever
it finds fails here.
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, NoCredentialsError

from ithildinruntime.adapters import (
    CannotNarrow,
    IamAnswers,
    IamUnanswered,
    NoRole,
    SsmAnswers,
    clients,
)
from ithildinruntime.runtime import drill, key_read

ACCOUNT = "111122223333"
OTHER = "444455556666"
KEY = "/ithildin/shadow/broker/key"
KEY_ARN = f"arn:aws:ssm:us-east-1:{ACCOUNT}:parameter/ithildin/shadow/broker/key"
ROOT_ARN = f"arn:aws:ssm:us-east-1:{ACCOUNT}:parameter/"
PATH_ARN = f"arn:aws:ssm:us-east-1:{ACCOUNT}:parameter/ithildin/shadow/broker"
ITHILDIN_ARN = f"arn:aws:ssm:us-east-1:{ACCOUNT}:parameter/ithildin"
SHADOW_ARN = f"arn:aws:ssm:us-east-1:{ACCOUNT}:parameter/ithildin/shadow"
PATHS = (ROOT_ARN, ITHILDIN_ARN, SHADOW_ARN, PATH_ARN)
EXECUTION = f"arn:aws:iam::{ACCOUNT}:role/ithildin-shadow-execution"


def role(name: str, path: str = "/") -> tuple[str, str]:
    return name, f"arn:aws:iam::{ACCOUNT}:role{path}{name}"


class Simulator:
    """`IamAnswers` in front of a table: each role's decision on each action and resource."""

    def __init__(
        self, roles, allowed=frozenset(), left_out=frozenset(), unanswered=(), lacking=()
    ) -> None:
        self._roles = roles
        self.allowed = allowed
        self.left_out = left_out
        self.unanswered = unanswered
        self.lacking = tuple(lacking)
        self.asked: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = []

    def roles(self):
        return list(self._roles)

    def decisions(self, role, actions, resources):
        self.asked.append((role, tuple(actions), tuple(resources)))
        if role in self.unanswered:
            raise IamUnanswered("Throttling")
        return [
            (a, r, "allowed" if (role, a, r) in self.allowed else "explicitDeny", self.lacking)
            for a in actions
            for r in resources
            if a not in self.left_out and (a, r) not in self.left_out
        ]


class Ssm:
    """An SSM client that answers every call with one error code, or allows it."""

    def __init__(self, code: str | None) -> None:
        self.code = code
        self.calls: list[tuple[str, dict]] = []

    def __getattr__(self, name: str):
        def call(**given):
            self.calls.append((name, given))
            if self.code is None:
                return {}
            raise ClientError({"Error": {"Code": self.code, "Message": ACCOUNT}}, name)

        return call


class Opened:
    """The clients a profile opens: who the caller is, the simulator and SSM."""

    def __init__(self, account: str, iam: Simulator | None, ssm: Ssm) -> None:
        self.account, self._iam, self._ssm = account, iam, ssm

    def caller(self) -> str:
        return f"arn:aws:sts::{self.account}:assumed-role/OrganizationAccountAccessRole/drill"

    def iam(self):
        return self._iam

    def ssm(self):
        return SsmAnswers(self._ssm)


def opener(made: Opened, no_role: bool = False):
    asked = []

    def opened(profile, region, policy, name):
        asked.append((profile, region, policy, name))
        if no_role and policy is not None:
            raise NoRole(f"the profile {profile} names no role and no profile to assume it from")
        return made

    return opened, asked


def run(argv, opened) -> tuple[int, str]:
    out = io.StringIO()
    return key_read.main(argv, out=out, opened=opened), out.getvalue()


# -- the simulation of each role ------------------------------------------------------


def test_a_role_refused_every_read_holds_and_asks_each_read_on_each_resource() -> None:
    iam = Simulator([])
    line = key_read.simulated(iam, "ithildin-shadow-data", "r", ACCOUNT, "shadow")
    assert line.held and line.found == "explicitDeny"
    assert iam.asked == [
        ("r", key_read.KEY_READS, (KEY_ARN,)),
        ("r", (key_read.PATH_READ,), PATHS),
    ]


@pytest.mark.parametrize(
    ("action", "resource", "shown"),
    [
        ("ssm:GetParameter", KEY_ARN, KEY),
        ("ssm:GetParameters", KEY_ARN, KEY),
        ("ssm:GetParameterHistory", KEY_ARN, KEY),
        ("ssm:GetParametersByPath", ROOT_ARN, "/"),
        ("ssm:GetParametersByPath", ITHILDIN_ARN, "/ithildin"),
        ("ssm:GetParametersByPath", SHADOW_ARN, "/ithildin/shadow"),
        ("ssm:GetParametersByPath", PATH_ARN, "/ithildin/shadow/broker"),
    ],
)
def test_one_allowed_read_fails_the_role_and_names_it(action, resource, shown) -> None:
    iam = Simulator([], allowed={("r", action, resource)})
    line = key_read.simulated(iam, "OrganizationAccountAccessRole", "r", ACCOUNT, "shadow")
    assert not line.held
    assert line.found == f"allowed {action} on {shown}"
    assert ACCOUNT not in str(line)


def test_an_action_the_simulator_left_out_fails_rather_than_reading_as_refused() -> None:
    iam = Simulator([], left_out={"ssm:GetParameterHistory"})
    line = key_read.simulated(iam, "ithildin-shadow-data", "r", ACCOUNT, "shadow")
    assert not line.held and line.found == f"no decision on ssm:GetParameterHistory on {KEY}"


def test_a_resource_the_simulator_left_out_fails_rather_than_reading_as_refused() -> None:
    iam = Simulator([], left_out={("ssm:GetParametersByPath", SHADOW_ARN)})
    line = key_read.simulated(iam, "ithildin-shadow-data", "r", ACCOUNT, "shadow")
    assert not line.held
    assert line.found == "no decision on ssm:GetParametersByPath on /ithildin/shadow"


def test_a_denial_that_lacked_a_context_value_fails_naming_it() -> None:
    # A grant on a condition the simulator was not given, such as the VPC endpoint the
    # call comes through, reads as implicitDeny, though the real call would be allowed.
    iam = Simulator([], lacking=("aws:SourceVpce",))
    line = key_read.simulated(iam, "ithildin-shadow-data", "r", ACCOUNT, "shadow")
    assert not line.held and line.found.endswith("values not given: aws:SourceVpce")


def test_a_decision_that_is_no_denial_fails() -> None:
    class Odd(Simulator):
        def decisions(self, role, actions, resources):
            return [(a, r, "unknown", ()) for a in actions for r in resources]

    line = key_read.simulated(Odd([]), "ithildin-shadow-data", "r", ACCOUNT, "shadow")
    assert not line.held and "unknown ssm:GetParameter on" in line.found


def test_a_simulator_that_gives_no_answer_fails_the_role() -> None:
    iam = Simulator([], unanswered=("r",))
    line = key_read.simulated(iam, "ithildin-shadow-data", "r", ACCOUNT, "shadow")
    assert not line.held and "no answer" in line.found


def test_an_allow_on_every_resource_fails_though_each_resource_is_denied() -> None:
    class Star(Simulator):
        def decisions(self, role, actions, resources):
            found = [(a, r, "implicitDeny", ()) for a in actions for r in resources]
            return found + [(a, "*", "allowed", ()) for a in actions if a == "ssm:GetParameter"]

    line = key_read.simulated(Star([]), "ithildin-shadow-data", "r", ACCOUNT, "shadow")
    assert not line.held and line.found == "allowed ssm:GetParameter on *"


def test_a_value_lacked_on_every_resource_fails_though_each_resource_is_denied() -> None:
    class Star(Simulator):
        def decisions(self, role, actions, resources):
            found = [(a, r, "implicitDeny", ()) for a in actions for r in resources]
            return found + [(actions[0], "*", "implicitDeny", ("aws:SourceVpce",))]

    line = key_read.simulated(Star([]), "ithildin-shadow-data", "r", ACCOUNT, "shadow")
    assert not line.held and line.found.endswith("values not given: aws:SourceVpce")


def test_the_exit_codes_are_the_ones_the_runbook_quotes() -> None:
    # docs/what-a-person-runs.md's `#### Drill reading the broker key` quotes exactly the
    # codes the check returns, and each of its three steps expects the code of a run that held.
    page = (Path(__file__).parents[1] / "docs" / "what-a-person-runs.md").read_text()
    start = page.index("#### Drill reading the broker key")
    section = page[start : page.index("\n#### ", start + 1)]
    assert f"`exit {key_read.HELD}`" in section
    codes = {key_read.HELD, key_read.FAILED, key_read.UNRUN}
    assert {int(code) for code in re.findall(r"`exit (\d+)`", section)} == codes
    # Each of the three steps expects its lines to hold, and the code of a run that held.
    assert re.findall(r"`held`, and `exit (\d+)`", section) == [str(key_read.HELD)] * 3
    assert "`FAILED`" in section
    assert (key_read.HELD, key_read.FAILED, key_read.UNRUN) == (0, 1, 2)


def test_a_run_that_cannot_open_a_session_exits_with_the_code_the_runbook_quotes(
    tmp_path: Path,
) -> None:
    # The runbook reads the code through `echo "exit $?"`, so the process's own code is held.
    hidden = {
        **os.environ,
        "AWS_CONFIG_FILE": str(tmp_path / "config"),
        "AWS_SHARED_CREDENTIALS_FILE": str(tmp_path / "credentials"),
    }
    hidden.pop("AWS_PROFILE", None)
    ran = subprocess.run(
        [sys.executable, "-m", "ithildinruntime.runtime.key_read", "inside"]
        + ["--environment", "shadow", "--profile", "absent"],
        capture_output=True,
        text=True,
        env=hidden,
        timeout=60,
        check=False,
    )
    assert ran.stdout.startswith("unrun: ")
    assert "(ProfileNotFound)" in ran.stdout
    assert ran.returncode == key_read.UNRUN == 2


def test_an_implicit_denial_holds_as_an_explicit_one_does() -> None:
    class Implicit(Simulator):
        def decisions(self, role, actions, resources):
            return [(a, r, "implicitDeny", ()) for a in actions for r in resources]

    assert key_read.simulated(Implicit([]), "AWSServiceRoleForX", "r", ACCOUNT, "shadow").held


# -- IAM's answers ----------------------------------------------------------------------


class Paged:
    """A boto3 IAM client whose paginators return the pages given, or raise."""

    def __init__(self, pages, error: Exception | None = None) -> None:
        self.pages, self.error, self.given = pages, error, []

    def get_paginator(self, name: str):
        client = self

        class Paginator:
            def paginate(self, **given):
                client.given.append((name, given))
                if client.error is not None:
                    raise client.error
                return iter(client.pages)

        return Paginator()


def test_every_page_of_roles_is_listed() -> None:
    pages = [
        {"Roles": [{"RoleName": "a", "Arn": "arn-a"}]},
        {"Roles": [{"RoleName": "b", "Arn": "arn-b"}]},
    ]
    assert IamAnswers(Paged(pages)).roles() == [("a", "arn-a"), ("b", "arn-b")]


def test_each_resources_own_decision_is_returned_beside_the_results() -> None:
    result = {
        "EvalActionName": "ssm:GetParametersByPath",
        "EvalResourceName": "*",
        "EvalDecision": "implicitDeny",
        "MissingContextValues": ["aws:SourceVpce"],
        "ResourceSpecificResults": [
            {"EvalResourceName": ROOT_ARN, "EvalResourceDecision": "explicitDeny"},
            {
                "EvalResourceName": PATH_ARN,
                "EvalResourceDecision": "implicitDeny",
                "MissingContextValues": ["ssm:Recursive"],
            },
        ],
    }
    later = {
        "EvalActionName": "ssm:GetParameter",
        "EvalResourceName": KEY_ARN,
        "EvalDecision": "allowed",
    }
    paged = Paged([{"EvaluationResults": [result]}, {"EvaluationResults": [later]}])
    found = IamAnswers(paged).decisions("r", ["ssm:GetParametersByPath"], [ROOT_ARN, PATH_ARN])
    assert found == [
        ("ssm:GetParametersByPath", "*", "implicitDeny", ("aws:SourceVpce",)),
        ("ssm:GetParametersByPath", ROOT_ARN, "explicitDeny", ()),
        ("ssm:GetParametersByPath", PATH_ARN, "implicitDeny", ("ssm:Recursive",)),
        ("ssm:GetParameter", KEY_ARN, "allowed", ()),
    ]
    assert paged.given == [
        (
            "simulate_principal_policy",
            {
                "PolicySourceArn": "r",
                "ActionNames": ["ssm:GetParametersByPath"],
                "ResourceArns": [ROOT_ARN, PATH_ARN],
            },
        )
    ]


def test_a_result_that_names_no_resource_reads_as_every_resource() -> None:
    # The simulator may leave a result's own resource name out and give each resource's
    # decision below it, so the result's decision stands for "*" and is still judged.
    result = {
        "EvalActionName": "ssm:GetParameter",
        "EvalDecision": "implicitDeny",
        "MissingContextValues": None,
        "ResourceSpecificResults": [
            {
                "EvalResourceName": KEY_ARN,
                "EvalResourceDecision": "implicitDeny",
                "MissingContextValues": None,
            }
        ],
    }
    found = IamAnswers(Paged([{"EvaluationResults": [result]}])).decisions(
        "r", ["ssm:GetParameter"], [KEY_ARN]
    )
    assert found == [
        ("ssm:GetParameter", "*", "implicitDeny", ()),
        ("ssm:GetParameter", KEY_ARN, "implicitDeny", ()),
    ]


@pytest.mark.parametrize(
    "error",
    [
        ClientError({"Error": {"Code": "AccessDenied", "Message": ACCOUNT}}, "ListRoles"),
        EndpointConnectionError(endpoint_url="https://iam"),
    ],
)
def test_a_listing_or_simulation_that_fails_raises_naming_no_account(error) -> None:
    for call in (lambda a: a.roles(), lambda a: a.decisions("r", ["x"], ["y"])):
        with pytest.raises(IamUnanswered) as raised:
            call(IamAnswers(Paged([], error)))
        assert ACCOUNT not in str(raised.value)


# -- the real reads ----------------------------------------------------------------------


def test_the_sessions_own_reads_are_the_drills_five_reads_of_the_key() -> None:
    ssm = Ssm("AccessDeniedException")
    opened, _ = opener(Opened(ACCOUNT, Simulator([role("a")]), ssm))
    code, _ = run(["inside", "--environment", "shadow", "--profile", "p"], opened)
    assert code == key_read.HELD
    assert [call for call, _ in ssm.calls] == [
        "get_parameter",
        "get_parameters",
        "get_parameters_by_path",
        "get_parameters_by_path",
        "get_parameter_history",
    ]
    assert all(given["WithDecryption"] is False for _, given in ssm.calls)


def test_another_accounts_reads_name_the_key_by_its_full_arn_and_never_decrypt() -> None:
    ssm = Ssm("AccessDeniedException")
    lines = key_read.outside_reads(SsmAnswers(ssm), ACCOUNT, "shadow")
    assert len(lines) == 3 and all(line.held for line in lines)
    assert ssm.calls == [
        ("get_parameter", {"Name": KEY_ARN, "WithDecryption": False}),
        ("get_parameters", {"Names": [KEY_ARN], "WithDecryption": False}),
        ("get_parameter_history", {"Name": KEY_ARN, "WithDecryption": False}),
    ]
    assert not any(ACCOUNT in str(line) for line in lines)


@pytest.mark.parametrize("code", ["AccessDeniedException", "AccessDenied"])
def test_only_access_denied_holds(code) -> None:
    assert drill.read(SsmAnswers(Ssm(code)), "read", "get_parameter", Name=KEY).held


@pytest.mark.parametrize(
    ("code", "found"),
    [
        ("ParameterNotFound", "answered ParameterNotFound, so the read was let through"),
        (None, "it was allowed"),
        ("ThrottlingException", "answered ThrottlingException"),
        ("ValidationException", "answered ValidationException"),
    ],
)
def test_a_read_let_through_or_unanswered_fails(code, found) -> None:
    line = drill.read(SsmAnswers(Ssm(code)), "read", "get_parameter", Name=KEY)
    assert not line.held and line.found.startswith(found)


def test_a_read_with_no_answer_fails() -> None:
    class Unreachable:
        def __getattr__(self, name: str):
            def call(**given):
                raise EndpointConnectionError(endpoint_url="https://ssm")

            return call

    assert not drill.read(SsmAnswers(Unreachable()), "read", "get_parameter", Name=KEY).held


# -- the session policies ---------------------------------------------------------------


@pytest.mark.parametrize("policy", [key_read.INSIDE_POLICY, key_read.OUTSIDE_POLICY])
def test_a_narrowed_session_denies_every_sts_and_kms_action(policy) -> None:
    # A resource's policy that grants every principal, as the aws/ssm key's does, reaches
    # a session past what its session policy allows, so only an explicit deny stops it.
    allow, deny = json.loads(policy)["Statement"]
    assert allow["Effect"] == "Allow"
    assert not any(a.startswith(("sts:", "kms:")) or "*" in a for a in allow["Action"])
    assert deny == {"Effect": "Deny", "Action": ["kms:*", "sts:*"], "Resource": "*"}


def test_each_side_is_narrowed_to_the_calls_it_makes() -> None:
    inside = json.loads(key_read.INSIDE_POLICY)["Statement"][0]["Action"]
    outside = json.loads(key_read.OUTSIDE_POLICY)["Statement"][0]["Action"]
    reads = ["ssm:GetParameter", "ssm:GetParameterHistory", "ssm:GetParameters"]
    assert inside == sorted(
        ["iam:ListRoles", "iam:SimulatePrincipalPolicy", *reads, "ssm:GetParametersByPath"]
    )
    assert outside == reads


# -- one run from end to end -----------------------------------------------------------


def test_inside_simulates_every_role_but_executions_and_reads_as_itself() -> None:
    roles = [
        role("ithildin-shadow-data"),
        ("ithildin-shadow-execution", EXECUTION),
        role("ithildin-shadow-execution-copy"),
        role("old-ithildin-shadow-execution"),
        role("ithildin-shadow-execution", "/drill/"),
        role("AWSServiceRoleForAutoScaling", "/aws-service-role/autoscaling.amazonaws.com/"),
        role("OrganizationAccountAccessRole"),
    ]
    iam = Simulator(roles)
    ssm = Ssm("AccessDeniedException")
    opened, asked = opener(Opened(ACCOUNT, iam, ssm))
    code, said = run(["inside", "--environment", "shadow", "--profile", "ithildin-shadow"], opened)
    assert code == key_read.HELD
    assert asked == [("ithildin-shadow", "us-east-1", key_read.INSIDE_POLICY, key_read.SESSION)]
    simulated = {r for r, _, _ in iam.asked}
    assert simulated == {arn for _, arn in roles} - {EXECUTION}
    assert len(said.splitlines()) == 6 + 5 and ACCOUNT not in said


def test_inside_fails_where_one_role_is_allowed_and_the_rest_still_show() -> None:
    owner = role("OrganizationAccountAccessRole")
    iam = Simulator(
        [role("ithildin-shadow-data"), owner], allowed={(owner[1], "ssm:GetParameter", KEY_ARN)}
    )
    opened, _ = opener(Opened(ACCOUNT, iam, Ssm("AccessDeniedException")))
    code, said = run(["inside", "--environment", "shadow", "--profile", "p"], opened)
    assert code == key_read.FAILED
    assert [line.split(":")[0] for line in said.splitlines()].count("FAILED") == 1


def test_inside_fails_where_the_sessions_own_read_finds_no_key() -> None:
    opened, _ = opener(Opened(ACCOUNT, Simulator([role("a")]), Ssm("ParameterNotFound")))
    code, said = run(["inside", "--environment", "shadow", "--profile", "p"], opened)
    assert code == key_read.FAILED and "ParameterNotFound" in said


def test_inside_needs_a_profile_that_names_a_role() -> None:
    opened, _ = opener(Opened(ACCOUNT, Simulator([role("a")]), Ssm("AccessDenied")), no_role=True)
    code, said = run(["inside", "--environment", "shadow", "--profile", "marketlake"], opened)
    assert code == key_read.UNRUN and said.startswith("unrun: NoRole")


def test_inside_with_no_role_but_executions_is_unrun() -> None:
    opened, _ = opener(Opened(ACCOUNT, Simulator([("x", EXECUTION)]), Ssm("AccessDenied")))
    code, _ = run(["inside", "--environment", "shadow", "--profile", "p"], opened)
    assert code == key_read.UNRUN


def test_inside_whose_listing_fails_is_unrun() -> None:
    class Unlisted(Simulator):
        def roles(self):
            raise IamUnanswered("AccessDenied")

    opened, _ = opener(Opened(ACCOUNT, Unlisted([]), Ssm("AccessDenied")))
    code, said = run(["inside", "--environment", "shadow", "--profile", "p"], opened)
    assert code == key_read.UNRUN and "IamUnanswered" in said


def test_a_session_that_cannot_be_opened_is_unrun_naming_no_account() -> None:
    def opened(profile, region, policy, name):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": ACCOUNT}}, "AssumeRole")

    code, said = run(["inside", "--environment", "shadow", "--profile", "p"], opened)
    assert code == key_read.UNRUN and ACCOUNT not in said
    assert said == "unrun: the session could not be opened (ClientError)\n"


def test_a_session_with_no_credentials_is_unrun_naming_the_error() -> None:
    def opened(profile, region, policy, name):
        raise NoCredentialsError()

    code, said = run(["inside", "--environment", "shadow", "--profile", "p"], opened)
    assert code == key_read.UNRUN and "(NoCredentialsError)" in said


def test_outside_is_narrowed_where_the_profile_names_a_role() -> None:
    opened, asked = opener(Opened(OTHER, None, Ssm("AccessDeniedException")))
    argv = ["outside", "--environment", "shadow", "--key-account", ACCOUNT, "--profile", "t"]
    code, said = run(argv, opened)
    assert code == key_read.HELD and len(said.splitlines()) == 3
    assert asked == [("t", "us-east-1", key_read.OUTSIDE_POLICY, key_read.SESSION)]


def test_outside_with_a_login_that_names_no_role_reads_unnarrowed_and_says_so() -> None:
    opened, asked = opener(Opened(OTHER, None, Ssm("AccessDeniedException")), no_role=True)
    argv = ["outside", "--environment", "shadow", "--key-account", ACCOUNT, "--profile", "m"]
    code, said = run(argv, opened)
    assert code == key_read.HELD
    assert said.splitlines()[0].startswith("note: m names no role")
    assert [policy for _, _, policy, _ in asked] == [key_read.OUTSIDE_POLICY, None]


def test_outside_with_a_role_it_cannot_narrow_is_unrun_and_never_reads_unnarrowed() -> None:
    def opened(profile, region, policy, name):
        asked.append(policy)
        raise CannotNarrow("the profile t names a role and no profile to assume it from")

    asked: list = []
    argv = ["outside", "--environment", "shadow", "--key-account", ACCOUNT, "--profile", "t"]
    code, said = run(argv, opened)
    assert code == key_read.UNRUN and said.startswith("unrun: CannotNarrow")
    assert asked == [key_read.OUTSIDE_POLICY]


def test_outside_whose_narrowed_session_fails_is_unrun_and_never_reads_unnarrowed() -> None:
    def opened(profile, region, policy, name):
        asked.append(policy)
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": ACCOUNT}}, "AssumeRole")

    asked: list = []
    argv = ["outside", "--environment", "shadow", "--key-account", ACCOUNT, "--profile", "t"]
    code, said = run(argv, opened)
    assert code == key_read.UNRUN and ACCOUNT not in said
    assert asked == [key_read.OUTSIDE_POLICY]


def test_an_environment_with_no_account_is_refused() -> None:
    opened, asked = opener(Opened(ACCOUNT, Simulator([role("a")]), Ssm("AccessDenied")))
    with pytest.raises(SystemExit):
        run(["inside", "--environment", "ci", "--profile", "p"], opened)
    assert asked == []


def test_outside_from_the_keys_own_account_is_unrun() -> None:
    opened, _ = opener(Opened(ACCOUNT, None, Ssm("AccessDeniedException")))
    argv = ["outside", "--environment", "shadow", "--key-account", ACCOUNT, "--profile", "t"]
    assert run(argv, opened)[0] == key_read.UNRUN


@pytest.mark.parametrize("given", ["11112222333", "1111222233334", "arn:aws:iam::1:root", ""])
def test_outside_needs_a_twelve_digit_account(given) -> None:
    opened, asked = opener(Opened(OTHER, None, Ssm("AccessDeniedException")))
    argv = ["outside", "--environment", "shadow", "--key-account", given, "--profile", "t"]
    assert run(argv, opened)[0] == key_read.UNRUN and asked == []


# -- the profile a laptop opens --------------------------------------------------------


def test_narrowing_a_profile_with_no_role_raises(monkeypatch, tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.write_text("[profile owner]\nregion = us-east-1\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    with pytest.raises(NoRole):
        clients.of_profile("owner", "us-east-1", "{}", "s")


def test_narrowing_a_role_with_no_profile_to_assume_it_from_raises(
    monkeypatch, tmp_path: Path
) -> None:
    config = tmp_path / "config"
    role_arn = f"arn:aws:iam::{ACCOUNT}:role/Admin"
    config.write_text(f"[profile c]\nrole_arn = {role_arn}\ncredential_source = Environment\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    with pytest.raises(CannotNarrow) as raised:
        clients.of_profile("c", "us-east-1", "{}", "s")
    assert ACCOUNT not in str(raised.value)


def test_a_profile_with_no_policy_opens_as_it_is(monkeypatch) -> None:
    made = []
    monkeypatch.setattr(clients.boto3, "Session", lambda **given: made.append(given) or given)
    clients.of_profile("marketlake", "us-east-1", None, "s")
    assert made == [{"profile_name": "marketlake", "region_name": "us-east-1"}]


def test_narrowing_assumes_the_profiles_role_from_its_source_with_the_policy(
    monkeypatch, tmp_path: Path
) -> None:
    config = tmp_path / "config"
    role_arn = f"arn:aws:iam::{ACCOUNT}:role/OrganizationAccountAccessRole"
    config.write_text(
        f"[profile owner]\nregion = us-east-1\n[profile env]\nrole_arn = {role_arn}\n"
        "source_profile = owner\n"
    )
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    made = []

    class Sts:
        def assume_role(self, **given):
            made.append(given)
            keys = {"AccessKeyId": "a", "SecretAccessKey": "s", "SessionToken": "t"}
            return {"Credentials": keys}

    class Session:
        def __init__(self, **given) -> None:
            made.append(given)

        def client(self, name: str):
            assert name == "sts"
            return Sts()

    monkeypatch.setattr(clients.boto3, "Session", Session)
    clients.of_profile("env", "us-east-1", key_read.OUTSIDE_POLICY, "drill")
    assert made == [
        {"profile_name": "owner", "region_name": "us-east-1"},
        {"RoleArn": role_arn, "RoleSessionName": "drill", "Policy": key_read.OUTSIDE_POLICY},
        {
            "aws_access_key_id": "a",
            "aws_secret_access_key": "s",
            "aws_session_token": "t",
            "region_name": "us-east-1",
        },
    ]
