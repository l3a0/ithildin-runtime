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
from fnmatch import fnmatchcase
from pathlib import Path

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, NoCredentialsError

from ithildinruntime.adapters import (
    CannotNarrow,
    IamAnswers,
    IamUnanswered,
    NoLogin,
    NoProfile,
    NoRole,
    RoleNotOpened,
    SsmAnswers,
    clients,
)
from ithildinruntime.core.drills import DRILLS
from ithildinruntime.core.keys import drill_faults_key
from ithildinruntime.runtime import drill, key_read
from ithildinruntime.runtime.drill import Line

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
        self,
        roles,
        allowed=frozenset(),
        left_out=frozenset(),
        unanswered=(),
        lacking=(),
        documents=None,
        widely=frozenset(),
        widely_lacking=(),
        no_execution=False,
        users=(),
    ) -> None:
        self._roles = roles
        self._users = list(users)
        self.no_execution = no_execution
        self.allowed = allowed
        self.left_out = left_out
        self.unanswered = unanswered
        self.lacking = tuple(lacking)
        # Each role's policy documents, and what the simulation of their widest reading allows.
        self.documents = documents if documents is not None else [{"Statement": []}]
        self.widely = widely
        # Values the widest simulation lacks: one tuple for every decision, or a tuple
        # for each (action, resource) it names.
        self.widely_lacking = widely_lacking
        self.asked: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = []
        self.widened: list[tuple[str, ...]] = []
        # Each name whose policies were read, with its kind, and each name whose own
        # policies were simulated alone, as a service-linked role's are.
        self.read: list[tuple[str, str]] = []
        self.own: list[str] = []

    def policies(self, role, kind="role"):
        self.read.append((role, kind))
        return list(self.documents)

    def users(self):
        return list(self._users)

    def custom_decisions(self, policies, actions, resources):
        # A test's documents must differ from their widest reading, which `widest` gives a
        # `Version` the defaults lack, or both simulations would answer from this table.
        if [json.loads(each) for each in policies] == list(self.documents):
            # The principal's own policies, as read, simulated alone: the simulation a
            # service-linked role gets first. It answers from the same table as the
            # principal's simulation, keyed by the name whose policies were read last.
            name = self.read[-1][0]
            self.own.append(name)
            return self._decide(name, actions, resources)
        self.widened.append(tuple(policies))
        return [
            (a, r, "allowed" if (a, r) in self.widely else "implicitDeny", self._lacks(a, r))
            for a in actions
            for r in resources
        ]

    def _lacks(self, action, resource):
        if isinstance(self.widely_lacking, dict):
            return tuple(self.widely_lacking.get((action, resource), ()))
        return tuple(self.widely_lacking)

    def roles(self):
        # Every shadow account holds execution's role, which its bootstrap makes.
        listed = list(self._roles)
        return (
            listed
            if self.no_execution or EXECUTION in dict(listed).values()
            else [
                *listed,
                ("ithildin-shadow-execution", EXECUTION),
            ]
        )

    def decisions(self, role, actions, resources):
        self.asked.append((role, tuple(actions), tuple(resources)))
        return self._decide(role, actions, resources)

    def _decide(self, role, actions, resources):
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
        if no_role:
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


def test_a_denial_that_lacked_a_value_its_widest_policies_need_to_grant_fails_naming_it() -> None:
    # A grant on a condition the simulator was not given, such as the VPC endpoint the
    # call comes through, reads as implicitDeny, though the real call would be allowed.
    iam = Simulator([], lacking=("aws:SourceVpce",), widely={("ssm:GetParameter", KEY_ARN)})
    line = key_read.simulated(iam, "ithildin-shadow-data", "r", ACCOUNT, "shadow")
    assert not line.held
    assert line.found == "its widest policies grant a read (values not given: aws:SourceVpce)"


def test_a_widest_reading_that_still_lacks_a_value_fails_naming_it() -> None:
    # A policy variable in a resource, such as ${aws:PrincipalTag/env}, survives the
    # widest reading. IAM's simulator then answers implicitDeny and names the key it
    # lacked, as a run on shadow on 2026-12-04 showed, though a real call fills it in.
    iam = Simulator([], lacking=("aws:PrincipalTag/env",), widely_lacking=("aws:PrincipalTag/env",))
    line = key_read.simulated(iam, "ithildin-shadow-tagged", "r", ACCOUNT, "shadow")
    assert type(line) is Line and not line.held
    assert line.found == "its widest policies still lack values: aws:PrincipalTag/env"


@pytest.mark.parametrize(
    "asked", [("ssm:GetParametersByPath", ROOT_ARN), ("ssm:GetParameter", KEY_ARN)]
)
def test_a_widest_reading_that_lacks_a_value_on_one_read_alone_fails(asked) -> None:
    # One read by path alone, or one of the key's own reads alone, lacks the value.
    lacks = {asked: ("aws:PrincipalTag/env",)}
    iam = Simulator([], lacking=("aws:PrincipalTag/env",), widely_lacking=lacks)
    line = key_read.simulated(iam, "ithildin-shadow-tagged", "r", ACCOUNT, "shadow")
    assert not line.held
    assert line.found == "its widest policies still lack values: aws:PrincipalTag/env"


def test_the_widest_readings_own_values_are_named_each_one() -> None:
    # The first simulation lacks one value and the widest reading two others, so a
    # message that named the first simulation's, or only one value, fails here.
    lacks = ("aws:PrincipalTag/team", "aws:username")
    iam = Simulator([], lacking=("aws:SourceVpce",), widely_lacking=lacks)
    line = key_read.simulated(iam, "ithildin-shadow-tagged", "r", ACCOUNT, "shadow")
    assert not line.held
    assert line.found == f"its widest policies still lack values: {', '.join(lacks)}"


def test_a_widest_reading_that_grants_and_lacks_a_value_says_it_grants() -> None:
    iam = Simulator(
        [],
        lacking=("aws:SourceVpce",),
        widely={("ssm:GetParameter", KEY_ARN)},
        widely_lacking=("aws:PrincipalTag/env",),
    )
    line = key_read.simulated(iam, "ithildin-shadow-data", "r", ACCOUNT, "shadow")
    assert not line.held
    assert line.found == "its widest policies grant a read (values not given: aws:SourceVpce)"


def test_a_denial_that_lacked_a_value_its_widest_policies_cannot_use_holds() -> None:
    # The simulator names every condition key in a role's policies, such as one on a
    # metric's namespace, though no statement of them can grant a read of the key.
    documents = [{"Statement": [{"Effect": "Allow", "Action": "cloudwatch:PutMetricData"}]}]
    iam = Simulator([], lacking=("cloudwatch:namespace",), documents=documents)
    line = key_read.simulated(iam, "ithildin-shadow-due", "r", ACCOUNT, "shadow")
    assert line.held and line.found == "explicitDeny, and its widest policies grant no read"
    written = {
        "Version": "2012-10-17",
        "Statement": [{"Effect": "Allow", "Action": "cloudwatch:PutMetricData"}],
    }
    assert [tuple(json.loads(each) for each in asked) for asked in iam.widened] == [(written,)] * 2


def test_a_role_whose_policies_cannot_be_read_fails() -> None:
    class Unreadable(Simulator):
        def policies(self, role, kind="role"):
            raise IamUnanswered("AccessDenied")

    line = key_read.simulated(
        Unreadable([], lacking=("aws:SourceVpce",)), "a", "r", ACCOUNT, "shadow"
    )
    assert not line.held and "could not be read or simulated (AccessDenied)" in line.found


def test_a_widest_simulation_that_gives_no_answer_fails_the_role() -> None:
    class Throttled(Simulator):
        def custom_decisions(self, policies, actions, resources):
            raise IamUnanswered("Throttling")

    line = key_read.simulated(Throttled([], lacking=("x:y",)), "a", "r", ACCOUNT, "shadow")
    assert type(line) is Line and not line.held
    assert line.found == "its policies could not be read or simulated (Throttling)"


def test_a_widest_simulation_that_leaves_out_a_decision_fails() -> None:
    class Short(Simulator):
        def custom_decisions(self, policies, actions, resources):
            return [(a, resources[0], "implicitDeny", ()) for a in actions]

    line = key_read.simulated(Short([], lacking=("x:y",)), "a", "r", ACCOUNT, "shadow")
    assert not line.held and "left out a decision" in line.found


def test_a_role_with_no_policies_holds_whatever_it_lacked() -> None:
    iam = Simulator([], lacking=("x:y",), documents=[])
    line = key_read.simulated(iam, "a", "r", ACCOUNT, "shadow")
    assert line.held and iam.widened == []


def test_the_widest_reading_drops_every_condition_and_only_conditioned_denies() -> None:
    allow = {"Effect": "Allow", "Action": "ssm:*", "Resource": "*", "Condition": {"a": {}}}
    denied = {"Effect": "Deny", "Action": "ssm:*", "Resource": "*"}
    maybe = {"Effect": "Deny", "Action": "ssm:*", "Resource": "*", "Condition": {"b": {}}}
    widest = key_read.widest({"Statement": [allow, denied, maybe]})
    assert widest["Statement"] == [
        {"Effect": "Allow", "Action": "ssm:*", "Resource": "*"},
        denied,
    ]
    assert key_read.widest({"Statement": denied})["Statement"] == [denied]


GRANT = {"Action": "ssm:*", "Resource": "*", "Condition": {"a": {}}}


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ([{"Effect": "Allow", "Action": "ssm:*", "Resource": "*"}], "is not a JSON object"),
        ("{}", "is not a JSON object"),
        (None, "is not a JSON object"),
        ({}, "with no Statement"),
        ({"statement": [{"Effect": "Allow", **GRANT}]}, "with no Statement"),
        ({"Statement": 7}, "statements that are not a JSON list"),
        ({"Statement": "Allow ssm:*"}, "statements that are not a JSON list"),
        ({"Statement": ["Allow ssm:*"]}, "statement that is not a JSON object"),
        ({"Statement": [{"Effect": "allow", **GRANT}]}, "Effect is not Allow or Deny"),
        ({"Statement": [GRANT]}, "Effect is not Allow or Deny"),
    ],
)
def test_a_malformed_document_raises_rather_than_granting_nothing(document, message) -> None:
    with pytest.raises(ValueError, match=message):
        key_read.widest(document)


def test_the_widest_reading_keeps_the_other_shapes_the_grammar_allows() -> None:
    allow = {"Effect": "Allow", "NotAction": "iam:*", "NotResource": "x", "Principal": "*"}
    deny = {"Effect": "Deny", "NotAction": "ssm:*", "Resource": "*"}
    assert key_read.widest({"Statement": [allow, deny]})["Statement"] == [allow, deny]


def test_a_role_whose_policy_is_malformed_prints_a_failed_line_and_exits_failed() -> None:
    iam = Simulator([role("ithildin-shadow-data")], lacking=("x:y",), documents=[{}])
    code, out = run(
        ["inside", "--environment", "shadow", "--profile", "p"],
        opener(Opened(ACCOUNT, iam, Ssm("AccessDeniedException")))[0],
    )
    assert code == key_read.FAILED
    assert out.splitlines()[0].startswith("FAILED: role ithildin-shadow-data ")
    assert out.splitlines()[0].endswith("(a policy document with no Statement)")


def test_a_role_whose_policy_is_not_an_object_fails() -> None:
    iam = Simulator([], lacking=("aws:SourceVpce",), documents=[["not", "an", "object"]])
    line = key_read.simulated(iam, "ithildin-shadow-data", "r", ACCOUNT, "shadow")
    assert not line.held
    assert line.found == (
        "its policies could not be read or simulated (a policy document that is not a JSON object)"
    )


# -- AWS's own service-linked roles -------------------------------------------------------


def test_a_service_linked_role_granted_a_read_shows_and_does_not_fail() -> None:
    granted = {("AWSServiceRoleForAutoScaling", "ssm:GetParameters", KEY_ARN)}
    iam = Simulator([], allowed=granted)
    line = key_read.simulated(iam, "AWSServiceRoleForAutoScaling", "r", ACCOUNT, "shadow", True)
    assert isinstance(line, key_read.ServiceLinked) and line.held
    assert str(line).startswith("service-linked: role AWSServiceRoleForAutoScaling ")
    assert str(line).endswith(f"allowed ssm:GetParameters on {KEY}")


def test_a_service_linked_role_is_judged_by_its_own_policies_not_the_accounts_policy() -> None:
    # Paper's run of 2026-12-05: once the account held its service control policy, the
    # principal's simulation refused Auto Scaling's role, though no such policy binds it
    # in a real call. Its own policy still grants the read, so its line must still say so.
    iam = Simulator([], allowed={("AWSServiceRoleForAutoScaling", "ssm:GetParameters", KEY_ARN)})
    line = key_read.simulated(iam, "AWSServiceRoleForAutoScaling", "r", ACCOUNT, "shadow", True)
    assert isinstance(line, key_read.ServiceLinked)
    assert iam.asked == [] and iam.own == ["AWSServiceRoleForAutoScaling"] * 2
    assert iam.read == [("AWSServiceRoleForAutoScaling", "role")]


def test_a_service_linked_role_with_no_policy_holds_and_simulates_nothing() -> None:
    iam = Simulator([], documents=[])
    line = key_read.simulated(iam, "AWSServiceRoleForSupport", "r", ACCOUNT, "shadow", True)
    assert type(line) is Line and line.held and line.found == "it holds no policy"
    assert iam.asked == [] and iam.own == [] and iam.widened == []


def test_a_service_linked_role_whose_policies_cannot_be_read_fails() -> None:
    class Unreadable(Simulator):
        def policies(self, role, kind="role"):
            raise IamUnanswered("AccessDenied")

    line = key_read.simulated(Unreadable([]), "AWSServiceRoleForX", "r", ACCOUNT, "shadow", True)
    assert type(line) is Line and not line.held
    assert line.found == "its policies could not be read or simulated (AccessDenied)"


def test_every_policy_of_a_service_linked_role_enters_its_own_simulation() -> None:
    # The grant sits in the second of two policies, so a simulation of the first alone
    # would print `held` where the role's line must start `service-linked`.
    class Two(Simulator):
        def custom_decisions(self, policies, actions, resources):
            granted = len(policies) == 2 and json.loads(policies[1]) == {"Statement": "second"}
            self.own.append(len(policies))
            return [
                (a, r, "allowed" if granted and r == KEY_ARN else "implicitDeny", ())
                for a in actions
                for r in resources
            ]

    iam = Two([], documents=[{"Statement": "first"}, {"Statement": "second"}])
    line = key_read.simulated(iam, "AWSServiceRoleForAutoScaling", "r", ACCOUNT, "shadow", True)
    assert isinstance(line, key_read.ServiceLinked) and iam.own == [2, 2]


def test_a_service_linked_role_whose_widest_policies_grant_shows_and_does_not_fail() -> None:
    iam = Simulator([], lacking=("aws:ResourceAccount",), widely={("ssm:GetParameter", KEY_ARN)})
    line = key_read.simulated(iam, "AWSServiceRoleForImageBuilder", "r", ACCOUNT, "shadow", True)
    assert isinstance(line, key_read.ServiceLinked) and line.held
    assert line.found.endswith("values not given: aws:ResourceAccount)")


def test_a_service_linked_role_whose_widest_policies_still_lack_a_value_shows_apart() -> None:
    iam = Simulator([], lacking=("aws:PrincipalTag/env",), widely_lacking=("aws:PrincipalTag/env",))
    line = key_read.simulated(iam, "AWSServiceRoleForImageBuilder", "r", ACCOUNT, "shadow", True)
    assert isinstance(line, key_read.ServiceLinked) and line.held
    assert line.found == "its widest policies still lack values: aws:PrincipalTag/env"


@pytest.mark.parametrize(
    "iam",
    [
        Simulator([], left_out={"ssm:GetParameterHistory"}),
        Simulator([], unanswered=("AWSServiceRoleForAutoScaling",)),
    ],
)
def test_a_service_linked_role_with_no_complete_answer_still_fails(iam) -> None:
    line = key_read.simulated(iam, "AWSServiceRoleForAutoScaling", "r", ACCOUNT, "shadow", True)
    assert type(line) is Line and not line.held


def test_a_service_linked_role_refused_every_read_holds_as_any_other() -> None:
    line = key_read.simulated(
        Simulator([]), "AWSServiceRoleForSupport", "r", ACCOUNT, "shadow", True
    )
    assert type(line) is Line and line.held


# -- A policy over the simulator's limit on one document ------------------------------------


def _statement(size: int, *actions: str, effect: str = "Allow") -> dict:
    """A statement about `size` characters long, made long by actions no read of the key is."""
    filler = [f"ec2:DescribeThing{n:06d}" for n in range(size // 27)]
    return {"Effect": effect, "Action": [*filler, *actions], "Resource": "*"}


def _support(*statements: dict) -> dict:
    """An AWS managed policy shaped like the Support role's: a `Version` and long statements."""
    return {"Version": "2012-10-17", "Statement": list(statements)}


class Evaluating:
    """`IamAnswers` whose `SimulateCustomPolicy` judges the policies it is sent, as IAM does.

    It answers `ValidationError` to any document over `POLICY_LIMIT`, as the simulator
    did to the Support role's on shadow on 2026-12-14. Otherwise an explicit deny in
    any statement of any document wins, then an allow in any, then an implicit deny.
    It reads only `Effect` and a list `Action`, which every test here keeps to, and
    ignores `Resource`, `NotAction` and `Condition`.
    """

    def __init__(self, documents) -> None:
        self.documents = documents
        self.sent: list[list[str]] = []

    def policies(self, role, kind="role"):
        return list(self.documents)

    def custom_decisions(self, policies, actions, resources):
        self.sent.append(list(policies))
        if any(len(each) > key_read.POLICY_LIMIT for each in policies):
            raise IamUnanswered("ValidationError")
        statements = [st for each in policies for st in json.loads(each)["Statement"]]

        def said(action):
            effects = {st["Effect"] for st in statements if action in st["Action"]}
            return "explicitDeny" if "Deny" in effects else "allowed" if effects else "implicitDeny"

        return [(a, r, said(a), ()) for a in actions for r in resources]


def _simulated(iam):
    return key_read.simulated(iam, "AWSServiceRoleForSupport", "r", ACCOUNT, "shadow", True)


def test_a_policy_within_the_limit_goes_to_the_simulator_whole() -> None:
    document = _support(_statement(50_000), _statement(50_000))
    assert key_read.inputs([document]) == [json.dumps(document)]


def test_the_limit_is_the_one_aws_publishes() -> None:
    # SimulateCustomPolicy's API reference: each PolicyInputList member is at most 131072 long.
    assert key_read.POLICY_LIMIT == 131_072


def test_a_statement_exactly_at_the_limit_is_sent_and_one_past_it_raises() -> None:
    padded = {**_statement(60_000), "Sid": ""}
    document = _support(_statement(60_000), padded)
    piece = {"Version": "2012-10-17", "Statement": [padded]}
    padded["Sid"] = "x" * (key_read.POLICY_LIMIT - len(json.dumps(piece)))
    assert len(json.dumps(piece)) == key_read.POLICY_LIMIT
    assert key_read.inputs([document])[1] == json.dumps(piece)
    padded["Sid"] += "x"
    with pytest.raises(ValueError, match="statement over"):
        key_read.inputs([document])


def test_a_policy_exactly_at_the_limit_goes_whole_and_one_past_it_splits() -> None:
    document = _support(_statement(60_000), {"Sid": ""})
    document["Statement"][1]["Sid"] = "x" * (key_read.POLICY_LIMIT - len(json.dumps(document)))
    assert len(json.dumps(document)) == key_read.POLICY_LIMIT
    assert key_read.inputs([document]) == [json.dumps(document)]
    document["Statement"][1]["Sid"] += "x"
    assert len(key_read.inputs([document])) == 2


def test_a_policy_over_the_limit_goes_one_statement_a_document_keeping_its_version() -> None:
    statements = [_statement(53_000), _statement(2_500), _statement(53_000), _statement(52_000)]
    document = {**_support(*statements), "Id": "support"}
    assert len(json.dumps(document)) > key_read.POLICY_LIMIT
    sent = key_read.inputs([{"Statement": []}, document])
    assert sent[0] == json.dumps({"Statement": []})
    assert [json.loads(each) for each in sent[1:]] == [
        {"Version": "2012-10-17", "Id": "support", "Statement": [each]} for each in statements
    ]
    assert all(len(each) <= key_read.POLICY_LIMIT for each in sent)


@pytest.mark.parametrize(
    ("document", "said"),
    [
        (_support(_statement(10_000), _statement(key_read.POLICY_LIMIT + 1)), "statement"),
        # One statement not in a list is a statement too, and IAM allows the form.
        ({"Statement": _statement(key_read.POLICY_LIMIT + 1)}, "statement"),
        ({"Version": "2012-10-17", "Statement": "x" * key_read.POLICY_LIMIT}, "no statements"),
        ({"Statements": [_statement(key_read.POLICY_LIMIT + 1)]}, "no statements"),
        (["x" * key_read.POLICY_LIMIT], "no statements"),
    ],
)
def test_a_policy_over_the_limit_that_cannot_be_split_below_it_raises(document, said) -> None:
    message = {
        "statement": "a policy statement over the simulator's limit",
        "no statements": "a policy document over the simulator's limit with no statements",
    }[said]
    with pytest.raises(ValueError) as raised:
        key_read.inputs([document])
    assert str(raised.value) == message


def test_the_support_roles_policy_over_the_limit_is_judged_and_holds() -> None:
    # Shadow on 2026-12-14: the whole policy answered ValidationError, so the row failed.
    iam = Evaluating([_support(*(_statement(53_000) for _ in range(3)), _statement(2_500))])
    line = _simulated(iam)
    assert type(line) is Line and line.held, line
    assert line.found == "implicitDeny"
    # One call for the key's reads and one for the reads by path, each with every piece.
    assert [len(each) for each in iam.sent] == [4, 4]


@pytest.mark.parametrize("where", range(4))
def test_a_grant_in_any_one_piece_of_a_split_policy_shows(where) -> None:
    # A piece left out of the simulation would read its grant as a refusal.
    statements = [_statement(53_000) for _ in range(4)]
    statements[where] = _statement(53_000, "ssm:GetParameter")
    line = _simulated(Evaluating([_support(*statements)]))
    assert isinstance(line, key_read.ServiceLinked)
    assert line.found == f"allowed ssm:GetParameter on {KEY}"


def test_a_deny_in_one_piece_still_wins_over_an_allow_in_another() -> None:
    # The pieces go in one call, so IAM combines them as it combines the statements of one.
    allow = _statement(60_000, "ssm:GetParameter")
    deny = _statement(60_000, "ssm:GetParameter", effect="Deny")
    line = _simulated(Evaluating([_support(allow, deny, _statement(20_000))]))
    assert type(line) is Line and line.held
    assert line.found == "explicitDeny, implicitDeny"


def test_a_statement_over_the_limit_fails_and_is_never_sent() -> None:
    iam = Evaluating([_support(_statement(10_000), _statement(key_read.POLICY_LIMIT + 1))])
    line = _simulated(iam)
    assert type(line) is Line and not line.held
    assert line.found == (
        "its policies could not be read or simulated (a policy statement over the simulator's "
        "limit)"
    )
    assert iam.sent == []


def test_a_split_policy_the_simulator_still_refuses_to_judge_fails() -> None:
    class Refusing(Evaluating):
        def custom_decisions(self, policies, actions, resources):
            raise IamUnanswered("ValidationError")

    line = _simulated(Refusing([_support(_statement(70_000), _statement(70_000))]))
    assert type(line) is Line and not line.held
    assert line.found == "the simulator gave no answer (ValidationError)"


def test_a_widest_policy_over_the_limit_goes_in_pieces_too() -> None:
    # A role whose denials lacked a value has its policies simulated at their widest,
    # through the same simulator and its limit.
    statements = [{**_statement(70_000), "Condition": {"x": 1}}, _statement(70_000)]

    class Lacking(Evaluating):
        def decisions(self, role, actions, resources):
            return [(a, r, "implicitDeny", ("aws:SourceVpc",)) for a in actions for r in resources]

    iam = Lacking([_support(*statements)])
    line = key_read.simulated(iam, "ci", "r", ACCOUNT, "shadow")
    assert line.held, line
    assert line.found == "implicitDeny, and its widest policies grant no read"
    assert [len(each) for each in iam.sent] == [2, 2]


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

    iam = Star([], widely={("ssm:GetParametersByPath", ROOT_ARN)})
    line = key_read.simulated(iam, "ithildin-shadow-data", "r", ACCOUNT, "shadow")
    assert not line.held and line.found.endswith("values not given: aws:SourceVpce)")


def test_the_exit_codes_are_the_ones_the_runbook_quotes() -> None:
    # docs/what-a-person-runs.md's `#### Drill reading the broker key` quotes exactly the
    # codes the check returns, gives each its own meaning in the key above the steps, and
    # each of its three steps expects the code of a run that held.
    page = (Path(__file__).parents[1] / "docs" / "what-a-person-runs.md").read_text()
    start = page.index("#### Drill reading the broker key")
    section = page[start : page.index("\n#### ", start + 1)]
    codes = {key_read.HELD, key_read.FAILED, key_read.UNRUN}
    assert {int(code) for code in re.findall(r"`exit (\d+)`", section)} == codes
    assert f"A step held where it ends `exit {key_read.HELD}`" in section
    assert f"a line starts `FAILED`, and it then ends `exit {key_read.FAILED}`" in section
    assert f"a line starting `unrun`, which ends `exit {key_read.UNRUN}`" in section
    assert "A line starting `service-linked`" in section
    assert "It does not fail the step" in section
    expected = re.findall(r"`(?:held|service-linked)`, and `exit (\d+)`", section)
    assert expected == [str(key_read.HELD)] * 3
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
    assert ran.stdout == "unrun: NoProfile: the AWS config holds no profile absent\n"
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


class Policies:
    """A boto3 IAM client holding one role's inline and attached policies, over pages."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.inline = [{"PolicyNames": ["first"]}, {"PolicyNames": ["second"]}]
        self.attached = [{"AttachedPolicies": [{"PolicyArn": "arn:aws:iam::aws:policy/X"}]}]

    def get_paginator(self, name: str):
        pages = {"list_role_policies": self.inline, "list_attached_role_policies": self.attached}

        class Paginator:
            def paginate(inner, **given):
                assert given == {"RoleName": "the-role"}
                return iter(pages[name])

        return Paginator()

    def get_role_policy(self, RoleName, PolicyName):
        if self.error is not None:
            raise self.error
        if PolicyName == "first":
            # IAM's API sends a document URL-encoded, which boto3 most often decodes itself.
            return {"PolicyDocument": "%7B%22Statement%22%3A%20%5B%5D%7D"}
        return {"PolicyDocument": {"Statement": [{"Effect": "Deny"}]}}

    def get_policy(self, PolicyArn):
        return {"Policy": {"DefaultVersionId": "v3"}}

    def get_policy_version(self, PolicyArn, VersionId):
        assert VersionId == "v3"
        return {"PolicyVersion": {"Document": {"Statement": [{"Effect": "Allow"}]}}}


def test_a_roles_policies_are_its_inline_ones_and_its_attached_ones_default_versions() -> None:
    assert IamAnswers(Policies()).policies("the-role") == [
        {"Statement": []},
        {"Statement": [{"Effect": "Deny"}]},
        {"Statement": [{"Effect": "Allow"}]},
    ]


class UserPolicies:
    """A boto3 IAM client holding one user's own policies and two groups' policies, over pages."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, dict]] = []

    def get_paginator(self, name: str):
        pages = {
            ("list_user_policies", "UserName", "the-user"): [{"PolicyNames": ["own"]}],
            ("list_attached_user_policies", "UserName", "the-user"): [{"AttachedPolicies": []}],
            ("list_groups_for_user", "UserName", "the-user"): [
                {"Groups": [{"GroupName": "first"}]},
                {"Groups": [{"GroupName": "second"}, {"GroupName": "third"}]},
            ],
            ("list_group_policies", "GroupName", "first"): [{"PolicyNames": ["inline"]}],
            ("list_attached_group_policies", "GroupName", "first"): [{"AttachedPolicies": []}],
            ("list_group_policies", "GroupName", "second"): [{"PolicyNames": []}],
            ("list_attached_group_policies", "GroupName", "second"): [
                {"AttachedPolicies": [{"PolicyArn": "arn:aws:iam::aws:policy/X"}]}
            ],
            ("list_group_policies", "GroupName", "third"): [{"PolicyNames": ["inline"]}],
            ("list_attached_group_policies", "GroupName", "third"): [{"AttachedPolicies": []}],
        }
        outer = self

        class Paginator:
            def paginate(inner, **given):
                outer.asked.append((name, given))
                ((field, value),) = given.items()
                return iter(pages[(name, field, value)])

        return Paginator()

    def get_user_policy(self, UserName, PolicyName):
        assert (UserName, PolicyName) == ("the-user", "own")
        return {"PolicyDocument": {"Statement": "user"}}

    def get_group_policy(self, GroupName, PolicyName):
        assert PolicyName == "inline"
        return {"PolicyDocument": {"Statement": f"{GroupName} group"}}

    def get_policy(self, PolicyArn):
        return {"Policy": {"DefaultVersionId": "v1"}}

    def get_policy_version(self, PolicyArn, VersionId):
        return {"PolicyVersion": {"Document": {"Statement": "second group"}}}


def test_a_users_policies_are_its_own_and_every_groups_it_is_in() -> None:
    answers = IamAnswers(UserPolicies())
    assert answers.policies("the-user", "user") == [
        {"Statement": "user"},
        {"Statement": "first group"},
        {"Statement": "second group"},
        {"Statement": "third group"},
    ]


def test_every_page_of_users_is_listed() -> None:
    pages = [
        {"Users": [{"UserName": "a", "Arn": "arn:a"}]},
        {"Users": [{"UserName": "b", "Arn": "arn:b"}]},
    ]
    assert IamAnswers(Paged(pages)).users() == [("a", "arn:a"), ("b", "arn:b")]


@pytest.mark.parametrize("pages", [[{"Users": None}], [{"Users": [{"UserName": "a"}]}], [{}]])
def test_a_user_listing_of_the_wrong_shape_raises(pages) -> None:
    with pytest.raises(IamUnanswered):
        IamAnswers(Paged(pages)).users()


def test_a_policy_that_cannot_be_read_raises_naming_no_account() -> None:
    error = ClientError({"Error": {"Code": "NoSuchEntity", "Message": ACCOUNT}}, "GetRolePolicy")
    with pytest.raises(IamUnanswered) as raised:
        IamAnswers(Policies(error)).policies("the-role")
    assert str(raised.value) == "NoSuchEntity"


class TwoPages(Policies):
    """A role whose attached policies come over two pages, the second sent URL-encoded."""

    def __init__(self, second: str = "%7B%22Statement%22%3A%20%22second%22%7D") -> None:
        super().__init__()
        self.second = second
        self.attached = [
            {"AttachedPolicies": [{"PolicyArn": "arn:aws:iam::aws:policy/X"}]},
            {"AttachedPolicies": [{"PolicyArn": "arn:aws:iam::aws:policy/Y"}]},
        ]

    def get_policy_version(self, PolicyArn, VersionId):
        if PolicyArn.endswith("/Y"):
            return {"PolicyVersion": {"Document": self.second}}
        return super().get_policy_version(PolicyArn, VersionId)


def test_every_page_of_attached_policies_is_read_and_each_document_decoded() -> None:
    assert IamAnswers(TwoPages()).policies("the-role")[2:] == [
        {"Statement": [{"Effect": "Allow"}]},
        {"Statement": "second"},
    ]


def test_a_policy_document_that_is_not_json_raises_naming_its_error() -> None:
    with pytest.raises(IamUnanswered) as raised:
        IamAnswers(TwoPages(second="%7Bnot%20json")).policies("the-role")
    assert str(raised.value) == "JSONDecodeError"


def test_a_policy_answer_with_a_field_left_out_raises() -> None:
    class NoVersion(Policies):
        def get_policy(self, PolicyArn):
            return {"Policy": {}}

    with pytest.raises(IamUnanswered) as raised:
        IamAnswers(NoVersion()).policies("the-role")
    assert str(raised.value) == "KeyError"


def test_every_page_of_a_custom_simulation_is_read() -> None:
    first = {"EvalActionName": "ssm:GetParameter", "EvalResourceName": KEY_ARN}
    second = {"EvalActionName": "ssm:GetParameterHistory", "EvalResourceName": KEY_ARN}
    pages = [
        {"EvaluationResults": [{**first, "EvalDecision": "implicitDeny"}]},
        {"EvaluationResults": [{**second, "EvalDecision": "allowed"}]},
    ]
    found = IamAnswers(Paged(pages)).custom_decisions(["{}"], ["x"], [KEY_ARN])
    assert found == [
        ("ssm:GetParameter", KEY_ARN, "implicitDeny", ()),
        ("ssm:GetParameterHistory", KEY_ARN, "allowed", ()),
    ]


@pytest.mark.parametrize("left_out", ["EvalResourceDecision", "EvalResourceName"])
@pytest.mark.parametrize("method", ["decisions", "custom_decisions"])
def test_a_resources_own_result_with_a_field_left_out_raises(method, left_out) -> None:
    each = {"EvalResourceName": KEY_ARN, "EvalResourceDecision": "implicitDeny"}
    del each[left_out]
    result = {
        "EvalActionName": "ssm:GetParameter",
        "EvalDecision": "implicitDeny",
        "ResourceSpecificResults": [each],
    }
    answers = IamAnswers(Paged([{"EvaluationResults": [result]}]))
    with pytest.raises(IamUnanswered) as raised:
        getattr(answers, method)("r", ["ssm:GetParameter"], [KEY_ARN])
    assert str(raised.value) == "KeyError"


class Unlisted(Policies):
    """A role whose listing of inline policies, or of every role, comes back as no list."""

    def __init__(self) -> None:
        super().__init__()
        self.inline = [{"PolicyNames": None}]

    def get_paginator(self, name: str):
        if name == "list_roles":
            return Paged([{"Roles": None}]).get_paginator(name)
        return super().get_paginator(name)


@pytest.mark.parametrize("call", [lambda a: a.roles(), lambda a: a.policies("the-role")])
def test_a_listing_of_the_wrong_shape_raises(call) -> None:
    with pytest.raises(IamUnanswered) as raised:
        call(IamAnswers(Unlisted()))
    assert str(raised.value) == "TypeError"


@pytest.mark.parametrize("results", [None, ["not a result"]])
@pytest.mark.parametrize("method", ["decisions", "custom_decisions"])
def test_a_simulation_page_of_the_wrong_shape_raises(method, results) -> None:
    answers = IamAnswers(Paged([{"EvaluationResults": results}]))
    with pytest.raises(IamUnanswered) as raised:
        getattr(answers, method)("r", ["ssm:GetParameter"], [KEY_ARN])
    assert str(raised.value) == "TypeError"


def test_a_custom_simulation_with_a_decision_left_out_raises() -> None:
    result = {"EvalActionName": "ssm:GetParameter", "EvalResourceName": KEY_ARN}
    with pytest.raises(IamUnanswered) as raised:
        IamAnswers(Paged([{"EvaluationResults": [result]}])).custom_decisions(
            ["{}"], ["x"], [KEY_ARN]
        )
    assert str(raised.value) == "KeyError"


def test_a_custom_simulation_returns_each_resources_own_decision_too() -> None:
    result = {
        "EvalActionName": "ssm:GetParametersByPath",
        "EvalDecision": "implicitDeny",
        "MissingContextValues": ["aws:PrincipalTag/env"],
        "ResourceSpecificResults": [
            {"EvalResourceName": ROOT_ARN, "EvalResourceDecision": "allowed"},
            {
                "EvalResourceName": PATH_ARN,
                "EvalResourceDecision": "implicitDeny",
                "MissingContextValues": ["aws:username"],
            },
        ],
    }
    paged = Paged([{"EvaluationResults": [result]}])
    found = IamAnswers(paged).custom_decisions(["{}"], ["ssm:GetParametersByPath"], [ROOT_ARN])
    assert found == [
        ("ssm:GetParametersByPath", "*", "implicitDeny", ("aws:PrincipalTag/env",)),
        ("ssm:GetParametersByPath", ROOT_ARN, "allowed", ()),
        ("ssm:GetParametersByPath", PATH_ARN, "implicitDeny", ("aws:username",)),
    ]
    assert paged.given == [
        (
            "simulate_custom_policy",
            {
                "PolicyInputList": ["{}"],
                "ActionNames": ["ssm:GetParametersByPath"],
                "ResourceArns": [ROOT_ARN],
            },
        )
    ]


@pytest.mark.parametrize(
    "error",
    [
        ClientError({"Error": {"Code": "AccessDenied", "Message": ACCOUNT}}, "ListRoles"),
        EndpointConnectionError(endpoint_url="https://iam"),
    ],
)
def test_a_listing_or_simulation_that_fails_raises_naming_no_account(error) -> None:
    calls = (
        lambda a: a.roles(),
        lambda a: a.users(),
        lambda a: a.policies("u", "user"),
        lambda a: a.decisions("r", ["x"], ["y"]),
        lambda a: a.custom_decisions(["{}"], ["x"], ["y"]),
    )
    for call in calls:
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
    iam_reads = [
        "iam:GetPolicy",
        "iam:GetPolicyVersion",
        "iam:GetRolePolicy",
        "iam:GetGroupPolicy",
        "iam:GetUserPolicy",
        "iam:ListAttachedGroupPolicies",
        "iam:ListAttachedRolePolicies",
        "iam:ListAttachedUserPolicies",
        "iam:ListGroupPolicies",
        "iam:ListGroupsForUser",
        "iam:ListRolePolicies",
        "iam:ListRoles",
        "iam:ListUserPolicies",
        "iam:ListUsers",
        "iam:SimulateCustomPolicy",
        "iam:SimulatePrincipalPolicy",
    ]
    assert inside == sorted([*iam_reads, *reads, "ssm:GetParametersByPath"])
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
    linked = roles[5]
    assert simulated == {arn for _, arn in roles} - {EXECUTION, linked[1]}
    assert set(iam.own) == {linked[0]}
    assert len(said.splitlines()) == 6 + 1 + 5 and ACCOUNT not in said
    assert said.splitlines()[6] == "held: every IAM user is simulated: 0 listed"


def user(name: str) -> tuple[str, str]:
    return name, f"arn:aws:iam::{ACCOUNT}:user/{name}"


def test_inside_simulates_every_iam_user_as_it_does_a_role() -> None:
    users = [user("ci"), user("someone")]
    iam = Simulator([role("ithildin-shadow-data")], users=users)
    opened, _ = opener(Opened(ACCOUNT, iam, Ssm("AccessDeniedException")))
    code, said = run(["inside", "--environment", "shadow", "--profile", "p"], opened)
    assert code == key_read.HELD
    assert {r for r, _, _ in iam.asked} >= {arn for _, arn in users}
    lines = said.splitlines()
    assert len(lines) == 1 + 2 + 1 + 5
    assert lines[1].startswith("held: user ci is refused the key and every read by path")
    assert lines[2].startswith("held: user someone is refused")
    # The count follows the users, so a run from a commit that lists none lacks it.
    assert lines[3] == "held: every IAM user is simulated: 2 listed"


def test_a_role_at_a_path_named_user_is_judged_as_a_role() -> None:
    odd = role("ithildin-shadow-data", "/user/")
    iam = Simulator([odd], lacking=("aws:SourceIp",))
    opened, _ = opener(Opened(ACCOUNT, iam, Ssm("AccessDeniedException")))
    code, said = run(["inside", "--environment", "shadow", "--profile", "p"], opened)
    assert code == key_read.HELD
    assert said.splitlines()[0].startswith("held: role ithildin-shadow-data is refused")
    assert iam.read == [("ithildin-shadow-data", "role")]


def test_inside_fails_where_one_user_is_allowed_a_read() -> None:
    someone = user("someone")
    iam = Simulator(
        [role("ithildin-shadow-data")],
        users=[someone],
        allowed={(someone[1], "ssm:GetParameterHistory", KEY_ARN)},
    )
    opened, _ = opener(Opened(ACCOUNT, iam, Ssm("AccessDeniedException")))
    code, said = run(["inside", "--environment", "shadow", "--profile", "p"], opened)
    assert code == key_read.FAILED
    failed = [line for line in said.splitlines() if line.startswith("FAILED")]
    assert failed == [
        "FAILED: user someone is refused the key and every read by path, by IAM's "
        f"simulator: allowed ssm:GetParameterHistory on {KEY}"
    ]


def test_a_users_widest_reading_reads_its_policies_as_a_users() -> None:
    iam = Simulator([], lacking=("aws:SourceIp",))
    line = key_read.simulated(iam, "someone", user("someone")[1], ACCOUNT, "shadow")
    assert line.held and iam.read == [("someone", "user")]


def test_a_user_listing_that_fails_is_unrun() -> None:
    class Unlisted(Simulator):
        def users(self):
            raise IamUnanswered("AccessDenied")

    opened, _ = opener(Opened(ACCOUNT, Unlisted([role("a")]), Ssm("AccessDeniedException")))
    code, said = run(["inside", "--environment", "shadow", "--profile", "p"], opened)
    assert code == key_read.UNRUN
    assert said == "unrun: the listing of IAM users answered AccessDenied\n"


@pytest.mark.parametrize(
    ("path", "shown"),
    [
        ("/aws-service-role/autoscaling.amazonaws.com/", "service-linked"),
        ("/service-role/", "FAILED"),
        ("/x:role/aws-service-role/", "FAILED"),
    ],
)
def test_inside_shows_a_granted_role_apart_only_at_the_service_linked_path(path, shown) -> None:
    # Only a role whose path starts with /aws-service-role/ prints a line of its own.
    # A path a person chose may hold `:role/aws-service-role/`, and IAM allows `:` in it.
    granted = role("AWSServiceRoleForAutoScaling", path)
    # A service-linked role is judged by its own policies, keyed here by its name, and
    # any other role by the principal's simulation, keyed by its ARN.
    iam = Simulator(
        [role("ithildin-shadow-data"), granted],
        allowed={(each, "ssm:GetParameters", KEY_ARN) for each in granted},
    )
    opened, _ = opener(Opened(ACCOUNT, iam, Ssm("AccessDeniedException")))
    code, said = run(["inside", "--environment", "shadow", "--profile", "p"], opened)
    starts = [line.split(":")[0] for line in said.splitlines()]
    assert starts.count(shown) == 1 and starts.count("held") == 1 + 1 + 5
    assert code == (key_read.HELD if shown == "service-linked" else key_read.FAILED)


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


def test_inside_in_an_account_with_no_execution_role_is_unrun_and_simulates_nothing() -> None:
    # A profile that reaches another environment's account would otherwise print `held`
    # for every role there, and the reads of this key's name, which it does not hold.
    iam = Simulator([role("a"), role("b")], no_execution=True)
    ssm = Ssm("AccessDeniedException")
    opened, _ = opener(Opened(ACCOUNT, iam, ssm))
    code, said = run(["inside", "--environment", "shadow", "--profile", "p"], opened)
    assert code == key_read.UNRUN
    assert said == "unrun: the account holds no role ithildin-shadow-execution\n"
    assert ssm.calls == [] and iam.asked == [] and iam.widened == []


def test_inside_whose_execution_role_sits_at_another_path_is_unrun() -> None:
    # Execution is matched by its full ARN at the root path, not by its name alone.
    iam = Simulator([role("a"), role("ithildin-shadow-execution", "/x/")], no_execution=True)
    ssm = Ssm("AccessDeniedException")
    opened, _ = opener(Opened(ACCOUNT, iam, ssm))
    code, said = run(["inside", "--environment", "shadow", "--profile", "p"], opened)
    assert code == key_read.UNRUN and iam.asked == [] and ssm.calls == []


def test_inside_for_paper_in_shadows_account_is_unrun_and_simulates_nothing() -> None:
    # Another environment's account holds its own execution role, so a role ending in
    # `-execution` is not enough: the name must be this environment's.
    iam = Simulator([role("a"), ("ithildin-shadow-execution", EXECUTION)], no_execution=True)
    ssm = Ssm("AccessDeniedException")
    opened, _ = opener(Opened(ACCOUNT, iam, ssm))
    code, said = run(["inside", "--environment", "paper", "--profile", "p"], opened)
    assert code == key_read.UNRUN
    assert said == "unrun: the account holds no role ithildin-paper-execution\n"
    assert ssm.calls == [] and iam.asked == [] and iam.widened == []


def test_inside_whose_listing_fails_is_unrun() -> None:
    class Unlisted(Simulator):
        def roles(self):
            raise IamUnanswered("AccessDenied")

    opened, _ = opener(Opened(ACCOUNT, Unlisted([]), Ssm("AccessDenied")))
    code, said = run(["inside", "--environment", "shadow", "--profile", "p"], opened)
    assert code == key_read.UNRUN and "IamUnanswered" in said


@pytest.mark.parametrize(
    ("error", "line"),
    [
        (RoleNotOpened("AccessDenied"), "RoleNotOpened: the role was not opened (AccessDenied)"),
        (NoLogin("owner"), "NoLogin: no AWS login was found for profile owner"),
        (NoProfile("owner"), "NoProfile: the AWS config holds no profile owner"),
        # Any other error loading the login is named by its type alone.
        (
            ClientError({"Error": {"Code": "AccessDenied", "Message": ACCOUNT}}, "AssumeRole"),
            "the session could not be opened (ClientError)",
        ),
    ],
)
def test_a_session_that_cannot_be_opened_is_unrun_naming_no_account(error, line: str) -> None:
    def opened(profile, region, policy, name):
        raise error

    code, said = run(["inside", "--environment", "shadow", "--profile", "p"], opened)
    assert code == key_read.UNRUN and ACCOUNT not in said
    assert said == f"unrun: {line}\n"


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


def test_outside_with_a_login_that_names_no_role_is_unrun_and_never_reads() -> None:
    # A sign-in that names no role, such as a root user's, is never read under.
    ssm = Ssm("AccessDeniedException")
    opened, asked = opener(Opened(OTHER, None, ssm), no_role=True)
    argv = ["outside", "--environment", "shadow", "--key-account", ACCOUNT, "--profile", "m"]
    code, said = run(argv, opened)
    assert code == key_read.UNRUN and said.startswith("unrun: NoRole")
    assert [policy for _, _, policy, _ in asked] == [key_read.OUTSIDE_POLICY]
    assert ssm.calls == []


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


class OwnAccount(Ssm):
    """SSM as marketlake's account answers it: its own reads of the probe by `probe`, by call,
    where `None` is no error, and every read of another account's key access denied."""

    def __init__(self, probe: dict[str, str | None]) -> None:
        super().__init__("AccessDeniedException")
        self.probe = probe

    def __getattr__(self, name: str):
        def call(**given):
            self.calls.append((name, given))
            names = [given.get("Name"), *given.get("Names", [])]
            code = self.probe[name] if key_read.PROBE in names else self.code
            if code is None:
                return {}
            raise ClientError({"Error": {"Code": code, "Message": ACCOUNT}}, name)

        return call


LET_THROUGH = {
    "get_parameter": "ParameterNotFound",
    "get_parameters": None,
    "get_parameter_history": "ParameterNotFound",
}
PROBED = ["outside", "--environment", "paper", "--key-account", ACCOUNT, "--profile", "m"]


def test_the_probe_of_the_callers_own_account_runs_first_then_the_reads() -> None:
    ssm = OwnAccount(LET_THROUGH)
    opened, asked = opener(Opened(OTHER, None, ssm))
    code, said = run([*PROBED, "--probe-own-account"], opened)
    assert code == key_read.HELD and said.splitlines() == [
        line for line in said.splitlines() if line.startswith("held")
    ]
    assert len(said.splitlines()) == 3
    probed = [(call, given) for call, given in ssm.calls[:3]]
    assert [call for call, _ in probed] == [call for call, *_ in key_read._LET_THROUGH]
    assert all(given["WithDecryption"] is False for _, given in ssm.calls)
    assert all(key_read.PROBE in [g.get("Name"), *g.get("Names", [])] for _, g in probed)
    assert [call for call, _ in ssm.calls[3:]] == [call for call, *_ in key_read._LET_THROUGH]
    # The probe reads in the region the reads use, which is the environment's.
    assert asked == [
        ("m", key_read.ENVIRONMENTS["paper"].region, key_read.OUTSIDE_POLICY, key_read.SESSION)
    ]


@pytest.mark.parametrize("call", sorted(LET_THROUGH))
@pytest.mark.parametrize(
    "answer", ["AccessDeniedException", "ExpiredTokenException", "ParameterNotFound", None]
)
def test_a_probe_read_the_callers_account_does_not_let_through_is_unrun_and_reads_nothing_more(
    call, answer
) -> None:
    # `None` is an answer with no error, which for GetParameter and its history means the
    # key exists. Each case leaves the other two calls let through.
    if LET_THROUGH[call] == answer:
        pytest.skip("that answer lets the call through")
    ssm = OwnAccount({**LET_THROUGH, call: answer})
    opened, _ = opener(Opened(OTHER, None, ssm))
    code, said = run([*PROBED, "--probe-own-account"], opened)
    assert code == key_read.UNRUN and said.count("\n") == 1 and ACCOUNT not in said
    if answer is None:
        # A key that exists is not a refusal, so the line says what was found.
        assert said == (
            f"unrun: {call} found {key_read.PROBE} in the caller's own account, so someone "
            "made a key under the probe's name there, and that goes on #324\n"
        )
    else:
        # The line names the answer's code, which decides where the person sends it.
        assert said.startswith(f"unrun: the caller's own account answered {answer} to {call} of ")
    assert all(key_read.PROBE in [g.get("Name"), *g.get("Names", [])] for _, g in ssm.calls)


def test_the_probe_is_a_key_marketlakes_role_may_read_and_no_environment_holds() -> None:
    # marketlake's drill role may read only `/ithildin/*/broker/key`, so a probe outside
    # that pattern would be refused by the role itself and read as the role having changed.
    assert fnmatchcase(key_read.PROBE, "/ithildin/*/broker/key")
    assert key_read.PROBE.split("/")[2] not in key_read.ENVIRONMENTS


def test_outside_without_the_probe_reads_only_the_key() -> None:
    ssm = OwnAccount(LET_THROUGH)
    opened, _ = opener(Opened(OTHER, None, ssm))
    assert run(PROBED, opened)[0] == key_read.HELD
    assert all(key_read.PROBE not in str(given) for _, given in ssm.calls)


# -- the profile a laptop opens --------------------------------------------------------


def test_narrowing_a_profile_with_no_role_raises(monkeypatch, tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.write_text("[profile owner]\nregion = us-east-1\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    with pytest.raises(NoRole):
        clients.of_profile("owner", "us-east-1", "{}", "s")


def test_narrowing_a_profile_the_config_does_not_hold_raises(monkeypatch, tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.write_text("[profile owner]\nregion = us-east-1\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    with pytest.raises(NoProfile) as raised:
        clients.of_profile("missing", "us-east-1", "{}", "s")
    assert raised.value.profile == "missing"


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


def test_the_change_drill_outcomes_quote_what_the_drill_prints() -> None:
    # docs/what-a-person-runs.md's `#### Change an account's service control policy` sorts
    # a drill run into four outcomes by the words its lines print, the first that fits
    # applying. So each phrase it matches on must be one the drill prints, and must sit in
    # its own outcome, in that order, or a read let through drops out of the outcome that
    # puts the earlier file back.
    page = (Path(__file__).parents[1] / "docs" / "what-a-person-runs.md").read_text()
    start = page.index("#### Change an account's service control policy")
    section = page[start : page.index("\n#### ", start + 1)]
    heads = [
        "**A read was let through.**",
        "**A line no run can settle.**",
        "**It checked nothing.**",
        "**It passes.**",
    ]
    places = [section.index(f"   - {head}") for head in heads]
    assert places == sorted(places)
    ends = [*places[1:], section.index("\n\n", places[-1])]
    outcome = {head: section[a:b] for head, a, b in zip(heads, places, ends, strict=True)}

    assert "the first that fits applies, in the order they are listed" in section
    # The pass counts from the same run the first outcome restarts the judging at.
    assert (
        "Judge together every run since step 3, or, where the first outcome below says to judge "
        "from a later run, every run since that one." in section
    )
    assert "and no run judged together printed a line of the first two outcomes." in section
    assert (
        "Where the run after a fix prints the same line again, or again prints neither, "
        "that counts as a line no run can settle." in outcome[heads[2]]
    )

    class Unreachable:
        def __getattr__(self, name: str):
            def call(**given):
                raise EndpointConnectionError(endpoint_url="https://ssm")

            return call

    def read(ssm) -> str:
        return str(drill.read(SsmAnswers(ssm), "read the key", "get_parameter", Name="k"))

    def simulated(iam) -> str:
        return str(key_read.simulated(iam, "ithildin-paper-data", "r", ACCOUNT, "paper"))

    class Star(Simulator):
        def decisions(self, role, actions, resources):
            found = [(a, r, "implicitDeny", ()) for a in actions for r in resources]
            return found + [(a, "*", "allowed", ()) for a in actions if a == "ssm:GetParameter"]

    class Silent(Simulator):
        def custom_decisions(self, policies, actions, resources):
            return []

    vpce = ("aws:SourceVpce",)
    granting = Simulator([], lacking=vpce, widely={("ssm:GetParameter", KEY_ARN)})
    grants = str(key_read.simulated(granting, "ithildin-shadow-data", "r", ACCOUNT, "shadow"))
    printed = [
        ("its widest policies", grants, heads[1]),
        ("it was allowed", read(Ssm(None)), heads[0]),
        ("answered ParameterNotFound", read(Ssm("ParameterNotFound")), heads[0]),
        ("by IAM's simulator: allowed ssm:GetParameter on", simulated(Star([])), heads[0]),
        (
            "its widest policies",
            simulated(Simulator([], lacking=vpce, widely_lacking=vpce)),
            heads[1],
        ),
        (
            "no decision on",
            simulated(Simulator([], left_out={"ssm:GetParameterHistory"})),
            heads[1],
        ),
        ("left out a decision", simulated(Silent([], lacking=vpce)), heads[1]),
        ("answered no answer", read(Unreachable()), heads[2]),
        ("answered ThrottlingException", read(Ssm("ThrottlingException")), heads[2]),
        ("the simulator gave no answer", simulated(Simulator([], unanswered={"r"})), heads[2]),
        (
            "could not be read or simulated",
            simulated(Simulator([], lacking=vpce, documents=[{}])),
            heads[2],
        ),
    ]
    # A line that answered another code goes to the owner, and only a throttle or no
    # answer at all is run again, so the owner's outcome names those two as exceptions.
    printed.append(("answered", read(Ssm("ExpiredTokenException")), heads[1]))
    exception = "reads `answered` with any code but `ThrottlingException` or `no answer`"
    assert exception in outcome[heads[1]]
    let_through = [phrase for phrase, _, head in printed if head == heads[0]]
    for phrase, line, head in printed:
        assert line.startswith("FAILED: ") and phrase in line, (phrase, line)
        assert f"`{phrase}`" in outcome[head], phrase
        if head != heads[0]:
            assert not any(each in line for each in let_through), line
        for earlier in heads[: heads.index(head)]:
            assert f"`{phrase}`" not in outcome[earlier], (phrase, earlier)
    # A run that could not start prints `unrun`, and only `exit 0` passes.
    assert (
        "starts `unrun`" in outcome[heads[2]]
        and 'print(f"unrun: ' in Path(key_read.__file__).read_text()
    )
    # A probe refusal that comes back after its fix reaches #324 from a change too.
    assert (
        "or a repeated `unrun` line that step 3 of [Drill reading the broker key]"
        "(#drill-reading-the-broker-key) sends there, on [#324]" in outcome[heads[1]]
    )
    held = f"`exit {key_read.HELD}`"
    assert held in outcome[heads[2]] and held in outcome[heads[3]]
    # The earlier file goes back at once only after an unbroken attachment that passed.
    assert (
        "Where the policy stayed attached since the last drill recorded there for this account "
        "before step 3, and that drill passed, the content replaced was content that passed, so "
        "the read comes from the new file, and step 1 below runs at once." in outcome[heads[0]]
    )
    # The `paper=` line prints no `exit` line by design, so the rule counts commands only.
    assert "one of the three commands printing no `exit` line" in outcome[heads[2]]


def test_the_drill_and_papers_attach_name_every_step_and_the_reads_that_check_nothing() -> None:
    # `#### Drill reading the broker key` counts a FAILED line that got no answer as a
    # step that checked nothing, and records the drill held only where every step held.
    # Paper's attach runs the read from marketlake's account, because once shadow's
    # policy is attached it is the one read that still shows paper's own refusal, and
    # it checks first that marketlake's account lets the read through.
    page = (Path(__file__).parents[1] / "docs" / "what-a-person-runs.md").read_text()

    def section(heading: str) -> str:
        start = page.index(heading)
        return page[start : page.index("\n#### ", start + 1)]

    drill_section = section("#### Drill reading the broker key")
    nothing = drill_section[drill_section.index("- Any other output checked nothing") :]
    nothing = nothing[: nothing.index("\n")]
    for phrase in (
        "answered no answer",
        "answered ThrottlingException",
        "the simulator gave no answer",
        "could not be read or simulated",
    ):
        assert f"`{phrase}`" in nothing, phrase
    assert "The drill is recorded as held only where every step held." in drill_section
    # A run from a checkout older than the user listing ends `exit 0` with every line
    # held, so each general rule and step 4 of a change count it as checking nothing.
    assert (
        "a step 1 that ends `exit 0` with no line starting "
        "`held: every IAM user is simulated` too" in nothing
    )
    assert "lists users gives, so pull `main` before the next run" in nothing
    assert "so a read let through from an old checkout still fails the step." in drill_section
    assert "- A step held where it ends `exit 0` and the last item below does not cover it." in (
        drill_section
    )
    change = section("#### Change an account's service")
    assert (
        "So does a latest run whose first command prints no `unrun` line and no line starting "
        "`held: every IAM user is simulated`" in change
    )
    assert (
        "where the first command printed no `unrun` line and no users line, pull `main`" in change
    )
    assert "or again prints neither, that counts as a line no run can settle" in change
    assert "leaving out an IAM user's name, as [Drill reading the broker key]" in change
    # A user's name never goes on a public issue, from any record of the drill.
    assert "with an IAM user's name left out" in drill_section
    assert (
        "A line or a note from this drill that goes on an issue leaves out an IAM user's name"
        in drill_section
    )
    assert (
        "its count goes on [#324](https://github.com/l3a0/ithildin-runtime/issues/324) too, "
        "naming no user, for the owner to remove each user" in drill_section
    )
    assert "then `held: every IAM user is simulated: <n> listed`, then five" in drill_section
    assert "such as the push topic's or an IAM user's, it cannot tell" in page
    assert "the push topic's name, an IAM user's name, the dead-man" in page
    assert "unless every such line got no answer" in drill_section
    attach = section("#### Attach each account's service control policy")
    four = attach[attach.index("4. **Wait the minutes") : attach.index("5. **Put shadow's file")]
    commands = [line for line in four.splitlines() if "key_read" in line]
    assert len(commands) == 3
    # Change step 4 judges paper by these same three commands, so each is pinned whole.
    run_ = "uv run --locked --extra ithildin python -m ithildinruntime.runtime.key_read"
    paper = '--environment paper --key-account "${paper:?}"'
    for command, expected in zip(
        commands,
        (
            f"{run_} inside --environment paper --profile ithildin-paper; ",
            f"{run_} outside {paper} --profile ithildin-shadow; ",
            f"{run_} outside {paper} --profile marketlake-key-read-drill --probe-own-account; ",
        ),
        strict=True,
    ):
        assert command.strip() == f'{expected}echo "exit $?"', command
    # Every read from marketlake's account, here and in the drill's step 3, probes first.
    from_marketlake = [
        line for line in page.splitlines() if "key_read outside" in line and "marketlake" in line
    ]
    assert len(from_marketlake) == 3
    assert all("--probe-own-account" in line for line in from_marketlake)
    assert "/ithildin/probe/broker/key --profile" not in page
    step3 = drill_section[drill_section.index("3. **marketlake's account.**") :]
    assert "Only `AccessDeniedException` there means the role changed" in step3
    assert "drill_role_is_exactly_the_reviewed_role" in step3
    five = attach[attach.index("5. **Put shadow's file") :]
    assert (
        "where the run after a fix prints the same line again, stop, and record it on "
        "[#479](https://github.com/l3a0/ithildin-runtime/issues/479) for the owner, and on "
        "[#324](https://github.com/l3a0/ithildin-runtime/issues/324) too where step 3 of" in five
    )
    # The key waits on a fresh passing run just before each write, and on no hold standing.
    gate = section("#### What the drill after an attach shows")
    assert (
        "writes paper's key, and every later write of it, a rotation included, only right "
        "after a run of paper's three drill commands that meets all three conditions below, "
        "and only while no hold from [Change" in gate
    )
    assert "or [Detach a policy that refuses too much](" in gate
    assert "says step 3 printed `same` and step 5 listed the expected names;" in gate
    assert "1. the latest line that the owner's login posted on [#479]" in gate
    assert "A line starting `unrun` that step 3 of [Drill reading the broker key]" in gate
    design = (Path(__file__).parents[1] / "docs" / "design.md").read_text()
    assert "| The management account's root user | Its password and an MFA device" in design
    assert "and by the service control policy it names as built" in design
    deployment = (
        Path(__file__).parents[1] / "docs" / "architecture" / "07-deployment.md"
    ).read_text()
    assert (
        "Every principal but the owner's role is refused sending a remote command or opening a "
        "remote session, in every account" in deployment
    )
    assert "the key still waits for a run that meets all three" in gate
    setup = section("#### Set paper up, before the merge that adds its apply job")
    assert "It waits for a run of paper's three drill commands, made just before the write" in setup
    assert "no key is written while a change's or a detach's hold stands" in setup
    put = section("#### Put an account's file in place")
    assert (
        "On paper, once step 5 names paper's account alone, or once step 3 or step 5 stops the "
        "steps, "
        "record on [#479](https://github.com/l3a0/ithildin-runtime/issues/479) a dated line" in put
    )
    assert "stop unless it prints `same`.** On paper, before stopping, record the line" in put
    assert "naming the policy and the environment of the account it reached" in put
    # Each listing's expected names, and no account id in anything recorded on the public issue.
    assert (
        "The first listing below should print one name, the `<e>` environment's account as step "
        "1's list names it, and the second should print `FullAWSAccess`, "
        "`ithildin-<e>-broker-key`, and on shadow and paper once it is attached, "
        "`ithildin-<e>-protected-stores`." in put
    )
    # Each policy is attached by its own steps with its own drill, so step 1 no longer stops
    # on the protected stores' policy, and a shell that never typed `p` finds the broker key's.
    assert "Stop where `p`" not in put
    assert (
        "[Attach the protected stores' policy](#attach-the-protected-stores-policy) attaches "
        "`protected-stores`, whose drill is [Drill writing the protected stores]"
        "(#drill-writing-the-protected-stores)." in put
    )
    block = put[put.index("2. **Create the policy") :]
    block = block[block.index("```bash\n") + 8 :]
    lines = block[: block.index("```")].strip().split("\n")
    assert lines[0].strip().startswith("policy=$(aws organizations list-policies")
    assert "'ithildin-$e-${p:-broker-key}'" in lines[0]
    assert lines[1].strip().startswith('file=; what=; case "${p:-broker-key}" in')
    assert lines[2].strip().startswith('if [ ! -s "$file" ]; then echo "no file to send: stop";')
    assert '--name "ithildin-$e-${p:-broker-key}"' in lines[2]
    # The protected stores' branch fetches and sends its own file, and a failed fetch leaves
    # no file behind for the send to read.
    assert 'protected-stores) file="protected-stores-$e.json";' in lines[1]
    # The policy binds only its own account's principals, so the page and the policy's
    # description say so.
    assert "to every principal of the account but the owner, and spares the journal's" in put
    assert "to all in the account but their writers" in lines[1]
    assert (
        'curl -fsSL "https://raw.githubusercontent.com/l3a0/ithildin-runtime/$(cat "$HOME/commit")'
        '/infra/organization/protected-stores/$e.json" -o "$file"' in lines[1]
    )
    assert '|| { rm -f "$file"; echo "no $file: stop"; }' in lines[1]
    # A reopened shell that never ran step 2's second line compares the broker key's file.
    assert '<(jq -cS . "${file:-$e.json}") && echo same' in put
    start = page.index("### Guard each runtime account from the management account")
    guard = page[start : page.index("\n### ", start + 4)]
    assert "No account's id enters a file or an issue." in guard
    assert "for the owner, naming the policy and no account id." in put
    for said in (
        "naming the policy and the environment of the account it reached, and no account id.",
        "listed the expected names, naming no account id.",
        "Record every run on [#479](https://github.com/l3a0/ithildin-runtime/issues/479), "
        "naming no account id and no IAM user's name.",
        "minutes each took on [#479](https://github.com/l3a0/ithildin-runtime/issues/479), "
        "naming no account id.",
    ):
        assert said in guard, said
    # Every case of step 5 that stops records paper's put-in-place line first.
    five_cases = put[put.index("   1. An account name in the first listing") :]
    five_cases = five_cases[: five_cases.index("\n   4. On paper, once step 5")]
    for case in five_cases.split("\n   "):
        if "Stop" in case or "stop" in case:
            assert (
                "On paper, before stopping, record the line this step's last case asks for." in case
            ), case[:80]
    assert "record the line that step 5's last case asks for." in put
    assert "check it as step 1 does, and run steps 4 and 5 again." in put
    assert "changes to another environment's bucket. For each such account:" in put
    assert (
        "      4. Where the first item pulled a switch, clear its `policy-wrong-account` entry "
        "once the measured minutes have passed and execution has journaled `switch_done` "
        "naming the pull, under the second rule of [Every kill switch pull in these steps]"
        "(#every-kill-switch-pull-in-these-steps)." in put
    )
    assert (
        "naming the environment and the policy, `ithildin-<e>-broker-key` or "
        "`ithildin-<e>-protected-stores`, and no account id"
    ) in (section("#### Detach a policy that refuses too much"))
    # The wrong-account detach checks the id it was given, as the detach section does.
    assert (
        'aws organizations describe-account --account-id "$wrong" --query Account.Name' in put
        and "Stop unless it prints the name the first listing showed" in put
        and "and stop if it names the `<e>` environment's account" in put
        and 'detach-policy --policy-id "$policy" --target-id "$wrong"' in put
    )
    # Only the first listing can show a wrong account. A third policy on the right account
    # stops the steps and detaches nothing.
    assert (
        "A policy name in the second listing other than those step 5 expects means another "
        "policy is "
        "attached to this account. Then stop, detach nothing, and record it on [#479]" in put
    )
    assert (
        "naming the policy and no account id. On paper, before stopping, record the line this "
        "step's last case asks for." in put
    )
    # The wrong account is handled before the extra policy stops the steps, the broker
    # clause covers the pull alone, and a stop on the id check is recorded.
    assert (
        "Go through the cases below in order, the first listing's before the second's, and act on "
        "the first that fits before going on." in put
    )
    # An attach that did not land stops the steps rather than passing unseen.
    assert (
        "   2. A first listing that does not name the `<e>` environment's account, or a second "
        "that lacks `ithildin-<e>-<p>`, means the attach did not land. Stop, and record it "
        "on [#479]" in put
    )
    assert (
        "Go on to step 5 after any answer, because its listings show whether the policy is "
        "attached." in put
    )
    # A pull says why, and a stop says the switch stays pulled.
    assert (
        "with `--name policy-wrong-account` and `--reason \"step 5.1 of Put an account's file in "
        "place: ithildin-<e>-<p> reached this account; ends once the policy is detached "
        "from it and execution's cancels are done\"`" in put
    )
    assert (
        "The account's `policy-wrong-account` entry, where the first item pulled one, stays until "
        "the policy is detached from that account and the fourth item clears it." in put
    )
    assert (
        "(#every-kill-switch-pull-in-these-steps).\n      2. Set `wrong=<that account's id>`" in put
    )
    assert (
        "Where it stops, leave any switch the step pulled as it is, and record on [#479]"
        "(https://github.com/l3a0/ithildin-runtime/issues/479) for the owner that the policy "
        "reached that environment's account and stays attached there" in put
    )
    assert put.index("   1. An account name in the first listing") < put.index(
        "   3. A policy name in the second listing"
    )
    assert (
        "An account name in the first listing other than the `<e>` environment's, alone or "
        "beside it, means the policy reached the wrong account" in put
    )
    detach = section("#### Detach a policy that refuses too much")
    assert "naming the environment and the policy, `ithildin-<e>-broker-key` or" in detach
    assert (
        "none starts `FAILED` or `unrun`, and the first command prints a line starting "
        "`held: every IAM user is simulated`" in gate
    )
    assert "no new key is written until then" in section("#### Change an account's service")
    # The gate counts only the three commands' lines, and step 1 quotes the stop's line.
    assert (
        "every line the drill's three commands print starts `held` or `service-linked`, "
        "which leaves out `exit` lines and anything uv prints" in gate
    )
    one = drill_section[drill_section.index("1. **Every role in shadow's account but") :]
    assert "`unrun: the account holds no role ithildin-<environment>-execution`" in one
    two = attach[attach.index("2. **On paper, run the drill's first step") :]
    assert "`unrun: the account holds no role ithildin-paper-execution` means" in two
    assert "fix the profile or apply the bootstrap, and run it again" in two
    two = two[: two.index("\n3. ")]
    assert "Where it prints anything else, do not attach, and go by the line." in two
    assert (
        "is recorded on [#479](https://github.com/l3a0/ithildin-runtime/issues/479) for the owner."
        in two
    )
    assert "2. Any other line starting `unrun`, or a `FAILED` line that got no answer" in two
    assert "Leave an IAM user's name out of it" in two
    assert (
        "So is a run with no `unrun` line and no line starting `held: every IAM user is simulated`"
        in two
    )
    assert "aws sts get-caller-identity --profile ithildin-paper --query Account" in two
    assert "leaves out only execution's, by its full ARN" in one
    assert (
        ", for the owner to have it removed in marketlake's account, and every run stops on the "
        "same line until then" in step3
    )
    assert "only after the latest paper run meets all three conditions" in five
    assert "and whether step 3 printed `same` and step 5 listed the expected names" in put
    charter = (Path(__file__).parents[1] / "docs" / "team-charter.md").read_text()
    assert (
        "No agent does any of this while agent sessions on the owner's login are stopped" in charter
    )
    # The charter and both of the runbook's hold statements hand the owner what an agent
    # holding the operator's role would do, and say what keeps running.
    running = (
        "The alarms, the dead-man check, the deploys a merge starts and the nightly promotion to "
        "paper keep running."
    )
    assert running in charter
    assert (
        "what an agent holding this role would do, pulling or clearing a kill switch and "
        "switching a strategy off among it, then falls to the owner by hand." in charter
    )
    held = (
        "anything an agent holding the operator's role would do, pulling or clearing any "
        "account's kill switch and switching a strategy off among it, falls to the owner by "
        "hand. " + running
    )
    assert page.count(held) == 2
    # The root sign-in stays out of every agent's reach: the browser, the screen and what the
    # browser keeps.
    where = section("#### Where these steps run")
    for said in (
        "Five things keep it there, for these steps and for every other sign-in to the "
        "management account as its root user, such as the one that creates an account in each "
        "environment's setup.",
        "such as a security key that needs a touch, or a phone that is not mirrored to or "
        "controlled from the laptop, and no password manager",
        "Let any `ithildin switch pull` or `ithildin strategy off` an agent started return first, "
        "and read its last line, because only that line says whether to cancel at the broker's "
        "own console.",
        "A first attach names no hold. Where such a hold outlasts the owner's time at the "
        "keyboard, step 3 of [Change an account's service control policy]",
        "1. The root user's MFA device is one no agent on the laptop can use",
        "and no password manager on the laptop fills the root password together with its code.",
        "2. Before signing in, stop every agent session on the laptop, whatever it is signed in "
        "as, and every process one started, and quit every app an agent runs in.",
        "3. Sign in in a private window of a browser that no agent's extension runs in.",
        "4. Before leaving the keyboard, and once the steps end, sign out of the console and "
        "quit that browser, because its private windows share one session until the last one "
        "closes. Start no agent session before then, and on paper not before the hold that a "
        "change or a detach names has ended either.",
        "While agents are stopped, anything an agent holding the operator's role would do falls "
        "to the owner by hand. " + running,
    ):
        assert said in where, said
    assert "who is at the keyboard" not in where
    # Every setup step that signs in to the management account points to the same rule.
    signs_in = "signed in as [Where these steps run](#where-these-steps-run) says"
    assert page.count(signs_in) == 2
    assert "signed in to the management account's console as [Where these steps run]" in page
    assert (
        "1. Signed in to the management account as its root user, as [Where these steps run]"
        "(#where-these-steps-run) says, create the AWS organization" in page
    )
    assert (
        "The owner sets its console password and MFA device in the IAM console, signed in as "
        "the management account's root user as [Where these steps run]" in page
    )
    for said in (
        "holds no agent session back once the owner has signed out and quit the browser",
        "a detach there holds no session back once the owner has signed out and quit the browser",
    ):
        assert said in guard, said
    rule = "under [the rule for every pull in these steps](#every-kill-switch-pull-in-these-steps)"
    pulling = [
        line
        for line in guard.splitlines()
        if "pull its kill switch" in line
        or "pulls paper's kill switch" in line
        or "paper's switch first" in line
    ]
    # A line that sends the reader to the section on a policy put in place during a session
    # leaves the rule to that section, whose own pull names it.
    inside = "(#a-policy-put-in-place-during-one-of-papers-sessions)"
    pulling = [line for line in pulling if rule in line or inside not in line]
    assert len(pulling) == 5, [line[:80] for line in pulling]
    for line in pulling:
        assert rule in line, line[:80]
    change = guard[guard.index("#### A policy put in place during one of paper's sessions") :]
    change = change[: change.index("\n#### ", 1)]
    assert f"`--name policy-change`, {rule}" in change
    assert guard.count(inside) == 5
    # A CLI login as the management account's root user is open only while no agent runs.
    assert (
        "is opened only while no agent session runs, and closed by `aws logout --profile <that "
        "profile>` before any agent session starts again" in where
    )
    assert "in an `aws login` session on the laptop only while no agent session runs" in design
    assert "can still reach the key by four routes" in deployment
    # The routes the list numbers match both sentences that count them.
    routes = deployment[deployment.index("can still reach the key by four routes") :]
    routes = routes[: routes.index("A third price")]
    assert len(re.findall(r"^   \d\. ", routes, re.M)) == 4
    assert "Closing all four needs" in deployment
    assert (
        "VM changes, the merge, admin over the `paper-vm` environment and over "
        "`main`'s ruleset, moved to an identity" in deployment
    )
    assert (
        "in a change that starts an instance holding the VM's role, such as one that raises "
        "paper's VM group above a capacity of 0, as [#487]" in deployment
    )
    assert "or launches an instance from its template, then do the same" in deployment
    for said in (
        "Only rules agents follow stand in the way, and nothing enforces them on that login "
        "until the move off it that [#32](https://github.com/l3a0/ithildin-runtime/issues/32) "
        "defers.",
        "      - The owner alone merges, as [CLAUDE.md](../../CLAUDE.md#hard-limits)'s hard limits",
        "      - No login an agent session holds changes the `paper-vm` environment, such as by "
        "letting another branch deploy from it, or bypasses or changes `main`'s ruleset, as "
        "[A release "
        "is checked where it runs](../design.md#a-release-is-checked-where-it-runs-and-nothing-"
        "heals-by-hiding-a-fault)",
    ):
        assert said in deployment, said
    assert "No written rule stops a session" not in deployment
    for said in (
        "On shadow, route 1 of [Roll shadow back](#roll-shadow-back) may merge a revert instead.",
        "Where the write fails, the `&&` skips the pull. The write is create-only, so "
        "`PreconditionFailed` means the run holds a blob already, and a write that got "
        "no answer may have landed. So, only then, read the key.",
        'cmp "$f" "$f.got" && echo "the blob step 2 checked"\n   ```\n\n   Where it prints',
        "During a session, take route 2, after [Roll a release back during a "
        "session](#roll-a-release-back-during-a-session)'s first step and its wait for "
        "the cancel cutoff, and take that page's third step after it. A switch kept set"
        " on paper holds back the promotion that route 1 relies on, so route 1 runs "
        "only outside a session, with no switch pulled for it.",
        "first step before either, with its wait for the cancel cutoff before route 2's"
        " pin write or route 1's merge, and its third step after, because",
    ):
        assert said in page, said
    bound = (
        "Where the pull's line did not say so, that rule says when to pull again. Where the "
        "second pull's line says neither, as past the cancel cutoff on shadow, leave the entry, "
        "and tell the owner what it says."
    )
    assert page.count(bound) == 2, page.count(bound)
    # Drill step 3 reads back the same key, by the same profile, region and bucket, that it wrote.
    drill3 = page[page.index("3. **Write the blob, then pull at once, by close−15.**") :]
    drill3 = drill3[: drill3.index("\n4. **Expect the pages in this order.**")]
    drill_put = [line for line in drill3.splitlines() if "aws s3api put-object" in line]
    drill_get = [line for line in drill3.splitlines() if "aws s3api get-object" in line]
    assert len(drill_put) == 1 and len(drill_get) == 1, (drill_put, drill_get)
    drill_where = (
        "--profile ithildin-shadow --region us-east-1 --bucket ithildin-runtime-shadow "
        "--key runs/shadow/<YYYY-MM-DD>/drills/faults.json"
    )
    assert f"aws s3api put-object {drill_where} " in drill_put[0], drill_put
    assert f"aws s3api get-object {drill_where} " in drill_get[0], drill_get
    drill_key = drill_faults_key("shadow", "2026-12-04").replace("2026-12-04", "<YYYY-MM-DD>")
    assert drill_key == "runs/shadow/<YYYY-MM-DD>/drills/faults.json", drill_key
    # The decision entries restate the body they govern.
    assert "entry 9, which puts every step that changes a service control policy" in design
    assert "stands with five conditions on every root sign-in" in design
    assert "and every setup step that signs in to the management account as its root user" in design
    assert (
        "`### Operator` in team-charter.md, and the management account's root user's row" in design
    )
    assert "gives the operator a credential that cannot read the key" in design
    assert "or as any principal there that may change a policy" in where
    assert "because its cache under `~/.aws/login/cache/` can mint fresh credentials" in where
    assert "signed in to its console in a private window while no agent session runs" in design
    assert (
        "Rewrite the trust policy of execution's role or of the VM's role, then assume "
        "execution's role, through the VM's role where needed." in deployment
    )
    assert (
        "Run code on the VM, by a session, a command, an association, a maintenance window task "
        "or an instance-connect key, where root reads" in deployment
    )
    assert (
        "Change what the VM boots, by its user data, its root volume, or a new launch template "
        "version and a refresh, or launch an instance under the VM's instance profile from an "
        "image of its choosing, or give a running instance that profile or the VM's role, then do "
        "the same from it." in deployment
    )
    assert "let `infra.yml`'s `tofu apply (paper VM)` job boot it" in deployment
    assert "with no approval, because the `paper-vm` GitHub environment names no reviewer" in (
        deployment
    )
    assert "the owner's merge is the only step between a change to paper's VM" in deployment
    assert (
        "or while every agent on the laptop is stopped for the owner's root sign-in to the "
        "management account" in charter
    )
    assert "[Where these steps run](what-a-person-runs.md#where-these-steps-run)" in charter
    assert "as long as the root user stays out of every agent's reach" in where
    assert (
        "No agent session reaches it, because none runs while the sign-in is open, and signing "
        "out and quitting the browser leave nothing of the session on the laptop" in design
    )
    assert (
        "and in its console for every setup step in the management account, such as creating "
        "each runtime account |" in design
    )
    assert (
        "Its password and an MFA device no agent on the laptop can use, which the owner holds."
        in design
    )
    assert (
        "and every other principal is refused remote sessions and remote commands, as [What "
        "guards the key inside each environment's account]" in page
    )
    assert (
        "Where the hold has not ended when the owner leaves the keyboard, and paper has a broker, "
        "the owner first pulls paper's kill switch" in section("#### Change an account's service")
    )
    assert (
        "so that no stop waits on an owner who is away, and clears that entry once the hold "
        "ends, as step 1 of [Detach a policy that refuses too much]"
        "(#detach-a-policy-that-refuses-too-much) says for clearing."
        in section("#### Change an account's service")
    )
    assert held in section("#### Change an account's service") and held in section("#### Detach a")
    # Step 3 says what the probe does, which the code above decides.
    probe = step3[: step3.index("\n\n")]
    for said in (
        f"`{key_read.PROBE}`",
        f"ends `exit {key_read.UNRUN}`",
        "reads nothing more",
        "in marketlake's own account and in the environment's region",
        "GetParameter and GetParameterHistory answer `ParameterNotFound`, "
        "and GetParameters answers with no error",
        "Only `AccessDeniedException` there means the role changed, and that goes on "
        "[#324](https://github.com/l3a0/ithildin-runtime/issues/324), as does a line starting "
        "`unrun: RoleNotOpened` that names `AccessDenied`",
        "A line that says a call found `/ithildin/probe/broker/key` means someone made that "
        "key in marketlake's account. The drill role cannot remove it, so it goes on "
        "[#324](https://github.com/l3a0/ithildin-runtime/issues/324) too",
        "An expired sign-in stops before the probe, on a line starting `unrun` that names "
        "`ExpiredToken`, `TokenRetrievalError` or `NoLogin`, and is fixed by "
        "`aws login --profile ithildin-owner` and run again",
    ):
        assert said in probe, said
    lets = {call: answer or "no error" for call, answer, _ in key_read._LET_THROUGH}
    assert lets == {
        "get_parameter": "ParameterNotFound",
        "get_parameters": "allowed",
        "get_parameter_history": "ParameterNotFound",
    }
    assert "run the three commands of step 4 of [Attach each account" in page


def test_every_kill_switch_pull_in_the_runbook_names_its_entry_and_clears_only_it() -> None:
    """#533: a pull stands under its own name, so the runbook's steps clear by name alone.

    Kills the mutant that puts back the stored-time comparisons and records on #479, the
    mutant that drops `--name` from any pull or clear a step runs, and the mutant that
    changes a whole command line of the late-cancel drill's step 3.
    """
    root = Path(__file__).parents[1] / "docs"
    page = (root / "what-a-person-runs.md").read_text()
    deployment = (root / "architecture" / "07-deployment.md").read_text()

    def section(heading: str, end: str = "\n####") -> str:
        start = page.index(heading)
        return page[start : page.index(end, start + 1)]

    rule = section("#### Every kill switch pull in these steps")
    assert rule == (
        "#### Every kill switch pull in these steps\n\n"
        "An account has one kill switch, and each pull stands in it as an entry under its own "
        "name. A clear by name ends only that entry, and deletes the switch only where no other "
        "entry stands, so a clear made for these steps never releases a stop someone pulled for "
        "another cause. An environment's kill switch means one pull for each account `ithildin "
        "status` lists for it, today `paper1` or `shadow1`. Every pull these steps call for, a "
        "pull again included, keeps three rules.\n\n"
        "1. Pull with [`ithildin switch pull`](#ithildin-switch-pull---account-a---name-n), with "
        "a `--name` that names the step and a `--reason` that says what ends the cause, since "
        "`ithildin status` shows that reason to whoever reads the switch next. A condition the "
        "clear waits on goes in that reason. Do at once what the output says to do meanwhile at "
        "the broker's own console or by writing the switch by hand.\n"
        "2. Clear that name once the step ends, with [`ithildin switch clear`]"
        "(#ithildin-switch-clear---account-a---name-n---reason-why), then read `ithildin status "
        "--account <a>` for what else stands. Clear it only where the pull's line says execution's "
        "cancels are done, or the journal holds `switch_done` naming the pull. Where the line "
        "names the broker's console instead, cancel there what still rests, leave the entry, and "
        "pull again under the same name in a session that is open and not yet at its [cancel "
        "cutoff](architecture/06-runtime.md#the-cancel-cutoff), this one where it still is. That "
        "pull's pass looks up each order cancelled at the console and settles it. Where the "
        "clear says the switch stays pulled, it stays pulled for the entries the line names, and "
        "those are not this step's to clear. "
        "Where the step put a `broker-key` file on paper's account, pull again under the name "
        "that stands, in an open session, once the drill passes, and clear it only on that "
        "pull's line. The drill reads the key as every role but execution's, and execution "
        "reads its key afresh for each pull and can cancel nothing without it. A pull made "
        "during a session, under whatever name, is cleared only once the send of each decision "
        "already due has ended, because a send still running goes on once the switch is clear "
        "and can leave its own leg alone. Each has ended once `ithildin status`'s `stage "
        "execution/send` line names the newest decision due, because a send starts once the one "
        "before it has a stored result, and a stored result stops any order its decision has "
        "left to send. The lines of the stages before the send do not show it, since those "
        "finish first. Where no line will come, each has ended once no running instance can "
        "still make a send, as where the old VM has ended and every instance on the new one "
        "came up halted.\n"
        "3. Where a session that made a pull has ended, the owner clears its entry, or on shadow "
        "and paper the operator does. Only the owner clears `unnamed`.\n"
    )
    # No kill switch passage waits on a record on the closed #479 or compares stored times.
    for heading in (
        "###### `ithildin switch pull --account <a> --name <n>`",
        "###### `ithildin switch clear --account <a> --name <n> --reason <why>`",
        "###### Roll a release back during a session",
        "#### Drill the late cancel under a pulled switch",
    ):
        text = section(heading)
        for gone in ("479", "beside a pull already set", "journals the clear of the pull stored"):
            assert gone not in text, (heading, gone)
    clear = section("###### `ithildin switch clear --account <a> --name <n> --reason <why>`")
    for said in (
        "This ends the pulls under one name, and no other cause's pull.",
        "1. Where other entries stand, the write is the switch without this entry, so the switch "
        "stays pulled, and the line says `rewrote the kill switch at` and names the entries that "
        "keep it pulled.\n"
        "2. Where this entry is the only one, the write deletes the switch, which is the one "
        "write that resumes trading, and the line says `deleted the kill switch at`.",
        "A clear of a name that does not stand changes nothing, names the entries that do, and "
        "exits with code 0.",
        "2. This entry is the last in the switch, but the journal names a pull standing under a "
        "name the switch lacks,",
        "Only the owner clears `unnamed`, the entry that a switch written by hand,",
        "The clear deletes nothing and exits with code 1 in two cases.",
        "A clear that an earlier pass of the same run journaled, or found an earlier run had "
        "journaled on the version that pass read, stays journaled, and the line names it.",
        "which the owner lists with `aws s3 ls --profile ithildin-shadow --region us-east-1 "
        "s3://ithildin-runtime-shadow/drills/named-pulls/` and prints the newest one the listing "
        "shows with `aws s3 cp --profile ithildin-shadow --region us-east-1 "
        "s3://ithildin-runtime-shadow/drills/named-pulls/<UTC time>.json - | jq -r '.session, "
        ".digest, .held, .push'`.",
        "A passing record prints `true` for `held`. Its `push` prints `null`, because the row's "
        "gate needs no push.",
        'that pass halts with "the run\'s plan holds no decision" and pages until the switch '
        "clears.",
    ):
        assert said in clear, said
    pull = section("###### `ithildin switch pull --account <a> --name <n>`")
    for said in (
        "A name outside that form, or no name, takes a name of the run's own, `pull-` and 12 hex "
        "digits,",
        "or a version stored after it, since another cause's pull or clear writes a later version",
        "1. Never overwrite a switch that already stands. A standing switch already stops "
        "trading, and a write over it replaces every entry it holds, so a later clear by name "
        "refuses to delete over the entries the journal still names. Where the switch stands, the "
        "person writes nothing. Where they cannot tell whether it stands, because a read was "
        "refused or got no answer, they write, since a switch never written stops nothing, while a "
        "write over one that stands still stops trading and drops only its entries, which the "
        "owner then clears.\n",
        "2. Cancel any order still open at the broker's own site, on paper and live. A write that "
        "failed stops nothing, and a write that landed raises no page that says whether it was "
        "served. On shadow, whose simulated broker has no site, tell the owner.\n",
        "The write journals no pull and raises no alarm, so the person tells the owner what they "
        "wrote and why, or that they wrote nothing because a switch stood. A pull that wrote "
        "nothing holds no entry in the switch, so a clear of the entries that stand ends its stop "
        "too, and the owner keeps the switch pulled until its cause ends. Such a body reads as "
        "one entry named `unnamed`, which only the owner clears.",
        "under the two rules below, and in every case to tell the owner. "
        "That write is owed only where no kill switch stands or whether one does cannot be told, "
        "and the line before it says what the run's own read of the kill switch showed.",
        "write the kill switch blob by hand first, where no kill switch stands or whether one does "
        "cannot be told, then in every case to cancel what rests at Alpaca's own console,",
        "[#555](https://github.com/l3a0/ithildin-runtime/issues/555)'s, which the Live step "
        "waits on.",
    ):
        assert said in pull, said
    for gone in ("uuidgen", "head-object", "list-object-versions", "steps below", "steps under"):
        assert gone not in pull, gone
    off = section("###### `ithildin strategy off --account <a> --strategy <s>`")
    assert (
        "the line names reading whether the kill switch stands with `ithildin status`, then "
        "writing the kill switch blob by hand under the owner's role, where none stands or whether "
        "one does cannot be told, and the broker's own console after it in every case, since this "
        "run reads no kill switch, and a pull under the same login meets the same refusal."
    ) in off
    # The rollback pulls and clears its own entry.
    rollback = section("###### Roll a release back during a session")
    assert "one `ithildin switch pull --account <a> --name rollback` per account" in rollback
    assert "`ithildin switch clear --account <a> --name rollback --reason <why>`" in rollback
    assert (
        "On shadow and paper, where it shows any other digest, as after a later merge deploys to "
        "shadow, leave the entry, and tell the owner which digest ran" in rollback
    )
    # Rule 6 says the same, and links the route on paper.
    assert (
        "Its entry, named `rollback`, stays until the next session runs the digest the rollback "
        "put in place, an earlier digest or, on shadow, a revert's, and the clear of that name "
        "ends that entry alone, so a pull another cause made stays pulled. On paper, a rollback "
        "during a session is always a pin and never a revert, as [Roll paper back]"
        "(../what-a-person-runs.md#roll-paper-back) says." in deployment
    )
    promotes = page[page.index("| paper is clear |") :]
    promotes = promotes[: promotes.index("\n")]
    assert "A set kill switch clears only once its last entry is cleared, each by its own" in (
        promotes
    )
    # Each guard step pulls under a name of its own.
    for name in (
        "policy-wrong-account",
        "policy-hold",
        "policy-put-back",
        "policy-detach",
        "policy-change",
    ):
        assert page.count(f"`--name {name}`") == 1, name
    # Detach step 1 clears only once execution's cancels for the pull that stands are done, and
    # the drill's step 5 waits a minute after a pull again before its second clear.
    assert (
        "Clear it then only once execution has journaled `switch_done` naming the pull that "
        "stands, under the second rule of [Every kill switch pull in these steps]"
        "(#every-kill-switch-pull-in-these-steps)." in page
    )
    assert (
        "Wait a minute after it returns, so the pass has looked the order up under the second "
        "pull, then clear again." in page
    )
    # The late-cancel drill: each whole command line of step 3, and its clear by name.
    drill3 = page[page.index("3. **Write the blob, then pull at once, by close−15.**") :]
    drill3 = drill3[: drill3.index("\n4. **Expect the pages in this order.**")]
    lines = [
        line.strip()
        for line in drill3.splitlines()
        if line.strip().startswith(("aws ", "&&", "uv "))
    ]
    assert lines == [
        "aws s3api put-object --profile ithildin-shadow --region us-east-1 --bucket "
        'ithildin-runtime-shadow --key runs/shadow/<YYYY-MM-DD>/drills/faults.json --body "$f" '
        "--if-none-match '*' \\",
        "&& uv run --locked --extra ithildin ithildin switch pull --account shadow1 --name "
        'late-cancel-drill --reason "late-cancel drill, step 3; ends at step 5\'s last clear"',
        "aws s3api get-object --profile ithildin-shadow --region us-east-1 --bucket "
        'ithildin-runtime-shadow --key runs/shadow/<YYYY-MM-DD>/drills/faults.json "$f.got" '
        '>/dev/null && cmp "$f" "$f.got" && echo "the blob step 2 checked"',
        "uv run --locked --extra ithildin ithildin switch pull --account shadow1 --name "
        'late-cancel-drill --reason "late-cancel drill, step 3; ends at step 5\'s last clear"',
    ], lines
    assert "pull with this command alone, since the first command's `put-object` refuses again" in (
        drill3
    )
    late = section("#### Drill the late cancel under a pulled switch")
    assert (
        "1. **Find the drill strategy's order.** Start no drill while "
        "`ithildin status --account shadow1` shows the kill switch pulled," in late
    )
    assert (
        "uv run --locked --extra ithildin ithildin switch clear --account shadow1 --name "
        'late-cancel-drill --reason "drill of the late cancel page, done"' in late
    )
    assert (
        'ithildin switch pull --account shadow1 --name late-cancel-drill --reason "late-cancel '
        "drill, step 5; ends at step 5's last clear\"" in late
    )


def test_no_page_runs_a_clear_of_every_entry_and_papers_gate_reads_the_drills_own_record() -> None:
    """#554 carries the clear of every entry, and the `named-pulls` drill's gate needs no push.

    Kills the mutant that puts a clear with `--all` back on any page outside the dated
    decisions, and the mutant that asks the drill's record for a push it never holds.
    """
    root = Path(__file__).parents[1]
    pages = [*sorted((root / "docs").rglob("*.md")), root / "README.md", root / "CLAUDE.md"]
    every = re.compile(r"`[^`]*switch clear[^`]*--all[^`]*`")
    for path in pages:
        text = path.read_text()
        if path.name == "design.md":
            start = text.index("\n## Decisions")
            text = text[:start] + text[text.index("\n## ", start + 1) :]
        assert not every.search(text), path
        assert "`--all`" not in text and "switch clear --all" not in text, path
    deployment = (root / "docs" / "architecture" / "07-deployment.md").read_text()
    assert (
        "so a later clear by name refuses to delete over a dropped entry. No command clears the "
        "switch out of that state yet, which [#554](https://github.com/l3a0/ithildin-runtime/issues"
        "/554) carries, so the clear's line says to tell the owner."
    ) in deployment
    page = (root / "docs" / "what-a-person-runs.md").read_text()
    assert DRILLS["named-pulls"].push is False
    for said in (
        "A passing record prints `true` for `held`. Its `push` prints `null`, because the row's "
        "gate needs no push.",
        "Its record passes on `held` alone, and its `push` prints `null`, because the row's gate "
        "needs no push.",
    ):
        assert said in page, said


def test_the_owner_writes_papers_key_only_after_a_drill_run_that_passes() -> None:
    # Step 5 of `#### Give paper its broker key and open its account` is the step the owner
    # follows to write the key, so it carries the same gate as the drill's own section.
    page = (Path(__file__).parents[1] / "docs" / "what-a-person-runs.md").read_text()
    start = page.index("#### Give paper its broker key and open its account")
    runbook = page[start : page.index("\n#### ", start + 1)]
    step = runbook[runbook.index("5. **Run paper's three drill commands right before") :]
    step = step[: step.index("\n6. ")]
    assert (
        "see the run meet all three conditions of "
        "[What the drill after an attach shows](#what-the-drill-after-an-attach-shows)" in step
    )
    assert "step 4 of [Attach each account's service control policy]" in step
    assert "with no hold standing" in step
    assert "This run comes right before every write of the key, a rotation included." in step
