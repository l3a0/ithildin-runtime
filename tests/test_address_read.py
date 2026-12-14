"""Step 5 of the drill "The push topic": only the VM's role may read the push and ping addresses.

Every check runs against a fake IAM simulator that answers from a table, and fake
clients a profile would open. Nothing here reaches AWS. Each test pairs the answer
a refused read gives with the one a read let through gives, so a check that says
held whatever it finds fails here.
"""

from __future__ import annotations

import io
import json
import re
from pathlib import Path

import pytest

from ithildinruntime.adapters import DestinationUnread, IamUnanswered, NoRole
from ithildinruntime.runtime import address_read
from ithildinruntime.runtime.drill import FAILED, HELD, UNRUN

ACCOUNT = "111122223333"
REGION = "us-east-1"
DESTINATION = (
    f"arn:aws:events:{REGION}:{ACCOUNT}:api-destination/ithildin-shadow-push/"
    "11111111-2222-3333-4444-555555555555"
)
PUSH = f"arn:aws:ssm:{REGION}:{ACCOUNT}:parameter/ithildin/shadow/heartbeat/push_topic"
PING = f"arn:aws:ssm:{REGION}:{ACCOUNT}:parameter/ithildin/shadow/heartbeat/dead_man"
FOLDER = f"arn:aws:ssm:{REGION}:{ACCOUNT}:parameter/ithildin/shadow/heartbeat"
ASKED = address_read.resources(REGION, ACCOUNT, "shadow", DESTINATION)
MUST = address_read.vm_reads(REGION, ACCOUNT, "shadow")
NONE: set[tuple[str, str]] = set()


def arn(name: str, path: str = "/") -> str:
    return f"arn:aws:iam::{ACCOUNT}:role{path}{name}"


VM = arn("ithildin-shadow-vm")


class Simulator:
    """`IamAnswers` in front of tables: what each principal may do, and at its policies' widest.

    `allowed` holds `(principal, action, resource)` the first simulation allows,
    and `lacking` the values its denials name. `widely` and `widely_lacking` are
    the same for the simulation of the widest reading. Each call is recorded.
    """

    def __init__(
        self,
        roles=(),
        users=(),
        allowed=frozenset(),
        lacking=(),
        widely=frozenset(),
        widely_lacking=(),
        left_out=frozenset(),
        unanswered=(),
        documents=None,
        lacking_on_allowed_only=False,
        widely_left_out=frozenset(),
    ) -> None:
        self._roles = list(roles)
        self._users = list(users)
        self.allowed = set(allowed)
        self.lacking = tuple(lacking)
        self.widely = set(widely)
        self.widely_lacking = tuple(widely_lacking)
        self.left_out = set(left_out)
        self.unanswered = tuple(unanswered)
        self.documents = documents if documents is not None else [{"Statement": []}]
        self.lacking_on_allowed_only = lacking_on_allowed_only
        self.widely_left_out = set(widely_left_out)
        self.read: list[tuple[str, str]] = []
        self.calls: list[tuple] = []
        self.custom: list[tuple] = []

    def roles(self):
        return self._roles

    def users(self):
        if "users" in self.unanswered:
            raise IamUnanswered("AccessDenied")
        return self._users

    def decisions(self, principal, actions, resources):
        self.calls.append((principal, tuple(actions), tuple(resources)))
        if principal in self.unanswered:
            raise IamUnanswered("Throttling")
        found = []
        for resource in resources:
            for action in actions:
                if (action, resource) in self.left_out:
                    continue
                said = (
                    "allowed" if (principal, action, resource) in self.allowed else "implicitDeny"
                )
                lacked = self.lacking
                if self.lacking_on_allowed_only and said != "allowed":
                    lacked = ()
                found.append((action, resource, said, lacked))
        return found

    def policies(self, name, kind="role"):
        self.read.append((name, kind))
        if "policies" in self.unanswered:
            raise IamUnanswered("NoSuchEntity")
        if isinstance(self.documents, dict):
            return self.documents.get((name, kind), [])
        return self.documents

    def custom_decisions(self, policies, actions, resources):
        self.custom.append((tuple(policies), tuple(actions), tuple(resources)))
        if "custom" in self.unanswered:
            raise IamUnanswered("ValidationError")
        return [
            (
                action,
                resource,
                "allowed" if (action, resource) in self.widely else "implicitDeny",
                self.widely_lacking,
            )
            for resource in resources
            for action in actions
            if (action, resource) not in self.widely_left_out
        ]


def check(sim: Simulator, principal: str = arn("ithildin-shadow-alpha"), must=NONE):
    return address_read.checked(sim, principal.rsplit("/", 1)[-1], principal, ASKED, must)


# A plain refusal, and a read let through.


def test_a_role_refused_every_read_holds() -> None:
    line = check(Simulator())
    assert line.held
    assert line.found == "refused every read"


@pytest.mark.parametrize("resource", ASKED)
@pytest.mark.parametrize("action", address_read.ACTIONS)
def test_a_role_allowed_any_read_of_any_resource_fails(action, resource) -> None:
    principal = arn("ithildin-shadow-alpha")
    line = check(Simulator(allowed={(principal, action, resource)}), principal)
    assert not line.held
    assert line.found.startswith(f"allowed {action} on ")


def test_the_check_asks_the_nine_resources_step_5_names() -> None:
    parameter = f"arn:aws:ssm:{REGION}:{ACCOUNT}:parameter"
    # Each resource is asked in a call of its own, so their order changes no answer.
    assert len(ASKED) == 9
    assert set(ASKED) == {
        f"{parameter}/ithildin/shadow/heartbeat/push_topic",
        f"{parameter}/ithildin/shadow/heartbeat/dead_man",
        f"{parameter}/ithildin/shadow/heartbeat",
        f"{parameter}/ithildin/shadow",
        f"{parameter}/ithildin",
        f"{parameter}/",
        DESTINATION,
        f"arn:aws:events:{REGION}:{ACCOUNT}:api-destination/ithildin-shadow-push",
        "*",
    }
    assert MUST == {
        (action, arn)
        for arn in (PUSH, PING)
        for action in ("ssm:GetParameter", "ssm:GetParameters")
    }


def test_every_resource_is_asked_in_a_call_of_its_own() -> None:
    sim = Simulator()
    check(sim)
    assert [resources for *_, resources in sim.calls] == [(r,) for r in ASKED]
    assert {actions for _, actions, _ in sim.calls} == {address_read.ACTIONS}


# A refusal that names values the simulator was not given: not a grant, and not a failure.


def test_a_refusal_that_lacks_values_holds_where_the_widest_reading_grants_nothing() -> None:
    sim = Simulator(lacking=("aws:TagKeys", "ec2:CreateAction"))
    line = check(sim)
    assert line.held
    # The values are named, so such a refusal is never passed over in silence.
    assert line.found == (
        "refused every read, and its widest policies grant no other read "
        "(values not given: aws:TagKeys, ec2:CreateAction)"
    )
    assert [resources for *_, resources in sim.custom] == [(r,) for r in ASKED]


def test_a_refusal_with_no_missing_value_never_asks_for_the_widest_reading() -> None:
    sim = Simulator()
    check(sim)
    assert sim.custom == []


def test_a_refusal_that_lacks_values_fails_where_the_widest_reading_grants_a_read() -> None:
    sim = Simulator(lacking=("aws:SourceVpc",), widely={("ssm:GetParameter", PUSH)})
    line = check(sim)
    assert not line.held
    assert line.found == (
        "its widest policies allow ssm:GetParameter on parameter/ithildin/shadow/heartbeat/"
        "push_topic (values not given: aws:SourceVpc)"
    )


def test_a_widest_grant_on_every_resource_alone_fails() -> None:
    # Listing destinations and CloudTrail's events take only `*`, so a grant of either shows there.
    sim = Simulator(lacking=("aws:RequestedRegion",), widely={("cloudtrail:LookupEvents", "*")})
    line = check(sim)
    assert not line.held
    assert line.found.startswith("its widest policies allow cloudtrail:LookupEvents on * ")


def test_a_widest_reading_that_still_lacks_values_fails() -> None:
    sim = Simulator(lacking=("aws:PrincipalTag/env",), widely_lacking=("aws:PrincipalTag/env",))
    line = check(sim)
    assert not line.held
    assert line.found == "its widest policies still lack values: aws:PrincipalTag/env"


def test_the_widest_reading_is_key_reads_own() -> None:
    document = {
        "Statement": [
            {"Effect": "Allow", "Action": "ec2:CreateTags", "Resource": "*", "Condition": {"x": 1}},
            {"Effect": "Deny", "Action": "ssm:*", "Resource": "*", "Condition": {"y": 2}},
            {"Effect": "Deny", "Action": "kms:*", "Resource": "*"},
        ]
    }
    sim = Simulator(lacking=("ec2:CreateAction",), documents=[document])
    check(sim)
    sent = [json.loads(p) for p in sim.custom[0][0]]
    assert sent == [address_read.widest(document)]
    assert sent[0]["Statement"] == [
        {"Effect": "Allow", "Action": "ec2:CreateTags", "Resource": "*"},
        {"Effect": "Deny", "Action": "kms:*", "Resource": "*"},
    ]


def test_a_widest_policy_over_the_simulators_limit_goes_one_statement_a_document() -> None:
    # The simulator answers ValidationError to a document over its limit, as it did to
    # the Support role's policy on shadow on 2026-12-14.
    statements = [
        {"Effect": "Allow", "Action": [f"ec2:DescribeThing{n:06d}" for n in range(2_600)]},
        {"Effect": "Allow", "Action": [f"s3:GetThing{n:06d}" for n in range(3_000)]},
    ]
    sim = Simulator(lacking=("aws:TagKeys",), documents=[{"Statement": statements}])
    assert check(sim).held
    sent = [json.loads(each) for each in sim.custom[0][0]]
    assert sent == [{"Version": "2012-10-17", "Statement": [each]} for each in statements]


def test_a_widest_statement_over_the_simulators_limit_fails_unsent() -> None:
    statement = {"Effect": "Allow", "Action": [f"ec2:Thing{n:06d}" for n in range(9_000)]}
    sim = Simulator(lacking=("aws:TagKeys",), documents=[{"Statement": [statement]}])
    line = check(sim)
    assert (line.held, sim.custom) == (False, [])
    assert line.found.endswith("(a policy statement over the simulator's limit)")


def test_a_principal_with_no_policy_holds_on_a_refusal_that_lacks_values() -> None:
    sim = Simulator(lacking=("aws:TagKeys",), documents=[])
    assert check(sim).held
    assert sim.custom == []


@pytest.mark.parametrize(
    ("where", "found"),
    [
        ("policies", "its policies could not be read or simulated (NoSuchEntity)"),
        ("custom", "its policies could not be read or simulated (ValidationError)"),
    ],
)
def test_a_widest_reading_that_cannot_be_made_fails(where, found) -> None:
    line = check(Simulator(lacking=("aws:TagKeys",), unanswered=(where,)))
    assert (line.held, line.found) == (False, found)


def test_a_policy_that_is_not_an_object_fails() -> None:
    line = check(Simulator(lacking=("aws:TagKeys",), documents=["not an object"]))
    assert not line.held
    assert "not a JSON object" in line.found


def test_a_widest_simulation_that_leaves_out_a_decision_fails() -> None:
    sim = Simulator(lacking=("aws:TagKeys",), widely_left_out={("ssm:GetParameter", PUSH)})
    line = check(sim)
    assert (line.held, line.found) == (
        False,
        "the simulation of its widest policies left out a decision",
    )


# The VM's role, which must make its four reads and no other.


def test_the_vm_holds_with_its_four_reads_alone() -> None:
    allowed = {(VM, action, resource) for action, resource in MUST}
    line = check(Simulator(allowed=allowed), VM, MUST)
    assert line.held
    assert (
        line.tried == "role ithildin-shadow-vm may read no push or ping address, apart from its own"
    )
    assert len(MUST) == 4
    assert {r for _, r in MUST} == {PUSH, PING}


def test_the_vm_fails_where_it_may_not_read_an_address_it_reads_at_boot() -> None:
    allowed = {(VM, a, r) for a, r in MUST if r != PING}
    line = check(Simulator(allowed=allowed), VM, MUST)
    assert not line.held
    assert line.found.startswith("refused what it reads at boot: ")


def test_the_vm_fails_where_it_may_read_more() -> None:
    allowed = {(VM, a, r) for a, r in MUST} | {(VM, "ssm:GetParametersByPath", FOLDER)}
    line = check(Simulator(allowed=allowed), VM, MUST)
    assert not line.held


def test_the_vms_lacking_values_are_judged_on_every_read_but_its_own() -> None:
    allowed = {(VM, a, r) for a, r in MUST}
    # The widest reading allows the VM's own four reads, which do not fail it.
    sim = Simulator(allowed=allowed, lacking=("aws:TagKeys",), widely=set(MUST))
    assert check(sim, VM, MUST).held
    sim = Simulator(
        allowed=allowed, lacking=("aws:TagKeys",), widely={*MUST, ("ssm:GetParameterHistory", PUSH)}
    )
    assert not check(sim, VM, MUST).held


def test_values_lacked_only_on_the_vms_own_reads_ask_for_no_widest_reading() -> None:
    allowed = {(VM, a, r) for a, r in MUST}
    sim = Simulator(allowed=allowed, lacking=("aws:SourceVpc",), lacking_on_allowed_only=True)
    line = check(sim, VM, MUST)
    assert line.held
    assert "values not given" not in line.found
    assert sim.custom == []


def test_an_explicit_deny_holds_and_an_unknown_decision_counts_as_a_grant() -> None:
    principal = arn("ithildin-shadow-alpha")

    class Answers(Simulator):
        def __init__(self, said):
            super().__init__()
            self.said = said

        def decisions(self, who, actions, resources):
            return [(a, r, self.said, ()) for r in resources for a in actions]

    assert check(Answers("explicitDeny"), principal).held
    line = check(Answers("someNewDecision"), principal)
    assert not line.held
    assert "ssm:GetParameter" in line.found


def test_an_unknown_decision_on_the_widest_reading_counts_as_a_grant() -> None:
    class Answers(Simulator):
        def __init__(self, said):
            super().__init__(lacking=("aws:TagKeys",), documents=[{"Statement": []}])
            self.said = said

        def custom_decisions(self, policies, actions, resources):
            super().custom_decisions(policies, actions, resources)
            return [(a, r, self.said, ()) for r in resources for a in actions]

    assert check(Answers("explicitDeny")).held
    line = check(Answers("someNewDecision"))
    assert not line.held
    assert "ssm:GetParameter" in line.found


# What the simulator does not answer.


def test_a_throttled_simulation_fails() -> None:
    principal = arn("ithildin-shadow-alpha")
    line = check(Simulator(unanswered=(principal,)), principal)
    assert (line.held, line.found) == (False, "the simulator gave no answer (Throttling)")


def test_a_simulation_that_leaves_out_a_decision_fails() -> None:
    line = check(Simulator(left_out={("cloudtrail:LookupEvents", "*")}))
    assert (line.held, line.found) == (False, "no decision on cloudtrail:LookupEvents on *")


# The run as a whole.


class Clients:
    def __init__(self, sim: Simulator, destination: str | Exception = DESTINATION) -> None:
        self.sim = sim
        self._destination = destination

    def caller(self) -> str:
        return f"arn:aws:sts::{ACCOUNT}:assumed-role/OrganizationAccountAccessRole/x"

    def destination(self, name: str) -> str:
        assert name == "ithildin-shadow-push"
        if isinstance(self._destination, Exception):
            raise self._destination
        return self._destination

    def iam(self) -> Simulator:
        return self.sim


def run(sim: Simulator, destination: str | Exception = DESTINATION, opened=None):
    out = io.StringIO()
    asked = []

    def opener(profile, region, policy, session):
        asked.append((profile, region, policy, session))
        return Clients(sim, destination)

    code = address_read.main(
        ["--environment", "shadow", "--profile", "ithildin-shadow"],
        out=out,
        opened=opened or opener,
    )
    return code, out.getvalue().splitlines(), asked


ROLES = [
    ("ithildin-shadow-vm", VM),
    ("ithildin-shadow-alpha", arn("ithildin-shadow-alpha")),
    ("OrganizationAccountAccessRole", arn("OrganizationAccountAccessRole")),
    (
        "AWSServiceRoleForSupport",
        arn("AWSServiceRoleForSupport", "/aws-service-role/support.amazonaws.com/"),
    ),
]
USER = ("someone", f"arn:aws:iam::{ACCOUNT}:user/someone")


def healthy(**given) -> Simulator:
    return Simulator(roles=ROLES, allowed={(VM, a, r) for a, r in MUST}, **given)


def test_a_run_where_only_the_vm_reads_ends_held() -> None:
    sim = healthy(users=[USER], lacking=("aws:TagKeys",))
    code, lines, asked = run(sim)
    assert code == HELD
    assert [line.split(":", 2)[:2] for line in lines] == [
        ["held", " role ithildin-shadow-vm may read no push or ping address, apart from its own"],
        ["held", " role ithildin-shadow-alpha may read no push or ping address"],
        ["held", " user someone may read no push or ping address"],
        ["held", " every IAM user is simulated"],
    ]
    assert lines[-1] == "held: every IAM user is simulated: 1 listed"
    # The owner's role and AWS's own service-linked roles are left out, as the row says.
    assert {principal for principal, *_ in sim.calls} == {VM, arn("ithildin-shadow-alpha"), USER[1]}
    assert asked == [
        ("ithildin-shadow", REGION, address_read.POLICY, "ithildin-address-read-drill")
    ]


def test_a_run_where_another_role_reads_ends_failed() -> None:
    sim = healthy()
    sim.allowed.add((arn("ithildin-shadow-alpha"), "events:DescribeApiDestination", DESTINATION))
    code, lines, _ = run(sim)
    assert code == FAILED
    assert [line for line in lines if line.startswith("FAILED")] == [
        "FAILED: role ithildin-shadow-alpha may read no push or ping address: allowed "
        "events:DescribeApiDestination on api-destination/ithildin-shadow-push/"
        "11111111-2222-3333-4444-555555555555"
    ]


def test_a_users_widest_reading_is_of_its_own_and_its_groups_policies() -> None:
    conditional = {
        "Statement": [
            {
                "Effect": "Allow",
                "Action": "ssm:GetParameter",
                "Resource": "*",
                "Condition": {"Bool": {"aws:SecureTransport": "true"}},
            }
        ]
    }
    # A role that shares the user's name grants nothing, so only the user's own answer fails it.
    sim = Simulator(
        lacking=("aws:SecureTransport",),
        documents={("someone", "user"): [conditional], ("someone", "role"): []},
        widely={("ssm:GetParameter", PUSH)},
    )
    line = check(sim, USER[1])
    assert not line.held
    assert set(sim.read) == {("someone", "user")}


def test_a_user_that_reads_fails_the_run() -> None:
    sim = healthy(users=[USER])
    sim.allowed.add((USER[1], "ssm:GetParameter", PUSH))
    assert run(sim)[0] == FAILED


def test_no_line_names_the_account() -> None:
    sim = healthy(lacking=("aws:TagKeys",))
    sim.allowed.add((arn("ithildin-shadow-alpha"), "ssm:GetParameter", PUSH))
    _, lines, _ = run(sim)
    assert not any(ACCOUNT in line for line in lines)


@pytest.mark.parametrize(
    ("sim", "destination", "said"),
    [
        (
            Simulator(roles=ROLES[1:]),
            DESTINATION,
            "unrun: the account holds no role ithildin-shadow-vm",
        ),
        (
            healthy(),
            DestinationUnread("ResourceNotFoundException"),
            "unrun: DestinationUnread: ResourceNotFoundException",
        ),
        (
            healthy(unanswered=("users",)),
            DESTINATION,
            "unrun: the listing of IAM users answered AccessDenied",
        ),
    ],
)
def test_a_run_that_cannot_ask_everything_is_unrun(sim, destination, said) -> None:
    code, lines, _ = run(sim, destination)
    assert (code, lines) == (UNRUN, [said])


class _Failing(Simulator):
    def roles(self):
        raise IamUnanswered("Throttling")


def test_a_throttled_listing_of_roles_is_unrun() -> None:
    code, lines, _ = run(_Failing(roles=ROLES))
    assert (code, lines) == (UNRUN, ["unrun: IamUnanswered: Throttling"])


def test_an_unexpected_error_names_its_type_alone() -> None:
    def opener(*_):
        raise RuntimeError(f"account {ACCOUNT} at {DESTINATION}")

    code, lines, _ = run(healthy(), opened=opener)
    assert (code, lines) == (UNRUN, ["unrun: the check stopped (RuntimeError)"])


def test_a_profile_with_no_role_is_unrun() -> None:
    def opener(*_):
        raise NoRole("the profile p names no role")

    code, lines, _ = run(healthy(), opened=opener)
    assert (code, lines) == (UNRUN, ["unrun: NoRole: the profile p names no role"])


def test_the_session_policy_allows_only_reads_and_denies_sts_and_kms() -> None:
    policy = json.loads(address_read.POLICY)
    allow, deny = policy["Statement"]
    assert deny == {"Effect": "Deny", "Action": ["kms:*", "sts:*"], "Resource": "*"}
    assert all(
        re.fullmatch(r"iam:(List|Get|Simulate)\w+", a) or a == "events:DescribeApiDestination"
        for a in allow["Action"]
    )


# The check and the other places that state the same reads.


def test_the_check_asks_what_the_bootstrap_test_asks() -> None:
    from tests import test_shadow_bootstrap as bootstrap

    assert address_read.ACTIONS == bootstrap.ADDRESS_READS
    assert address_read.VM_READS == ("ssm:GetParameter", "ssm:GetParameters")


class _UsersThrottled(Simulator):
    def users(self):
        raise IamUnanswered("Throttling")


def test_the_runbook_runs_the_check_and_quotes_its_lines() -> None:
    page = (Path(__file__).parents[1] / "docs" / "what-a-person-runs.md").read_text()
    section = page.split("#### Drill the push topic", 1)[1].split("\n#### ", 1)[0]
    assert (
        "uv run --locked --extra ithildin python -m ithildinruntime.runtime.address_read "
        '--environment shadow --profile ithildin-shadow; echo "exit $?"'
    ) in section
    assert "simulate-principal-policy" not in section
    for phrase in ("values not given", "widest"):
        assert phrase in section
    # Each exit code is tied to its kind of line, and only a finding fails the drill outright.
    for rule in (
        "every line starting `held`, and `exit 0`",
        "ends `(values not given: ...)` still holds.",
        "A line from uv starting `warning:` is not the check's, and changes nothing.",
        "A line starting `FAILED` fails the run, which ends `exit 1`.",
        "A finding ends step 5, and the drill is recorded failed then, "
        "whatever a later run prints.",
        "checked nothing for that principal, so run the step again.",
        "A line starting `unrun` checked nothing, and the run ends `exit 2`.",
        "Any other output, such as an error from uv or Python, checked nothing too.",
    ):
        assert rule in section
    # All of step 5, from its heading to the end of the section, is pinned as one text, so no
    # rule, bullet or paragraph can be added, dropped or changed without changing this test.
    step = section[section.index("\n5. **") + 1 :]
    assert step == (
        "5. **Only the VM's role reads the addresses.** The VM's role reads the push and ping"
        " addresses at boot, and no other role or user of the account reads them directly. It"
        " writes the push address into the host's own file and the forwarder's, and both into"
        " monitoring's, which `tests/test_provision.py` checks. The push address also sits in"
        " EventBridge's destination for the session-ready route, and CloudTrail records the "
        "call that set it. So `runtime/address_read.py` asks IAM's policy simulator, for "
        "every role and user of the account, whether it may read either parameter, a folder "
        "above them, the destination by its ARN with or without its id, or CloudTrail's "
        "events. It leaves out `OrganizationAccountAccessRole`, which is the owner's, and "
        "AWS's own service-linked roles. It runs under the owner's role, narrowed to IAM's "
        "reads and the destination's description, so it changes nothing. It makes a few "
        "hundred calls, waits and retries where IAM slows it, and prints nothing until the "
        "end, so expect a minute or two of silence.\n"
        "\n"
        "   ```bash\n"
        "   uv run --locked --extra ithildin python -m ithildinruntime.runtime.address_read "
        '--environment shadow --profile ithildin-shadow; echo "exit $?"\n'
        "   ```\n"
        "\n"
        "   Expect one line for each role and user, then `held: every IAM user is simulated: "
        "<n> listed`, every line starting `held`, and `exit 0`. The line for "
        "`ithildin-shadow-vm` names its four reads, `ssm:GetParameter` and "
        "`ssm:GetParameters` on `heartbeat/dead_man` and `heartbeat/push_topic`.\n"
        "\n"
        "   - **A line starting `held` that ends `(values not given: ...)` still holds.** The"
        " simulator names every condition key in a principal's policies and in the account's "
        "service control policy, such as `aws:TagKeys` and `ec2:CreateAction`, even where the"
        " statement cannot grant any of these reads. So for such a refusal the check "
        "simulates the principal's policies at their widest, by the same rule as [Drill "
        "reading the broker key](#drill-reading-the-broker-key): every allow with its "
        "condition removed, and only the denies that carry none. No missing value can grant "
        "more than that. The line holds only where that reading refuses every read the "
        "principal must not make, and lacks no value on one. A policy longer than the simulator"
        " takes goes to it one statement per document, by the same rule as that drill.\n"
        "   - **A line starting `FAILED` fails the run, which ends `exit 1`.** A line that "
        "names what the role or user may read, what the VM's role may not read, or that the "
        "widest reading grants a read or still lacks a value, is a finding. A finding ends "
        "step 5, and the drill is recorded failed then, whatever a later run prints. A line "
        "that says the simulator gave no answer, `no decision on` a read, the simulation of "
        "its widest policies left out a decision, or its policies could not be read or "
        "simulated, checked nothing for that principal, so run the step again. A line whose "
        "policies could not be read or simulated because `a policy statement over the "
        "simulator's limit` comes back the same on every run, so it is a finding.\n"
        "   - **A line starting `unrun` checked nothing, and the run ends `exit 2`.** The "
        "line names the cause, such as an expired sign-in, a throttled listing of roles "
        "(`IamUnanswered: Throttling`) or of users (`the listing of IAM users answered "
        "Throttling`), a destination that could not be described, or an account that holds no"
        " `ithildin-shadow-vm`. Fix the cause and run the step again. Any other output, such "
        "as an error from uv or Python, checked nothing too. A line from uv starting "
        "`warning:` is not the check's, and changes nothing.\n"
        "\n"
        "   `tests/test_shadow_bootstrap.py`'s "
        "`test_no_role_but_the_vms_reads_the_push_or_ping_address` checks the same of the "
        "roles the bootstrap writes, and `tests/test_address_read.py` checks that the step "
        "asks the same reads. Both checks cover direct reads in the account alone. A role "
        "that chooses what the VM runs reaches what the VM reads, by design. On shadow the "
        "apply role launches an instance with the VM's role, and the deploy role writes the "
        "pin that names the image monitoring and the forwarder run. On paper the VM change "
        "role launches, and the promotion role writes the pin. healthchecks.io keeps both "
        "addresses too, outside IAM, which step 3 reads.\n"
        "\n"
        "Record the drill once: when a run of step 5 prints a finding, when one holds, or "
        "when the person running the drill stops for the day with neither. Record with "
        "`--drill push-topic --outcome held --push arrived` only where all three pushes "
        "arrived on shadow's own topic and none on any other, and a run of step 5 ended `exit"
        " 0` with every line of the check starting `held`, with no finding before it. Record "
        "with `--outcome failed` otherwise: where a run of step 5 printed a finding, or no "
        "run held before the person stopped, with `--push missing` where a push did not "
        "arrive on shadow's topic alone, and with `--push arrived` where only step 5 failed. "
        "The note names each role whose line was a finding or did not hold, and how many "
        "users, says in plain words why step 5 did not hold or which push did not arrive, and"
        " quotes no line, since a destination's line holds an id and a user's name may be an "
        "email address, both of which the note check refuses. The run of 2026-12-02, recorded"
        " on [#323](https://github.com/l3a0/ithildin-runtime/issues/323), counts for no gate,"
        " because it left no record in the bucket.\n"
    )
    # The lines the step quotes are read from runs of the check, so a renamed message fails here.
    quoted = [
        run(_Failing(roles=ROLES))[1][0],
        run(_UsersThrottled(roles=ROLES))[1][0],
    ]
    assert quoted == [
        "unrun: IamUnanswered: Throttling",
        "unrun: the listing of IAM users answered Throttling",
    ]
    for line in quoted:
        assert f"`{line.removeprefix('unrun: ')}`" in section
    alpha = arn("ithildin-shadow-alpha")
    unanswered = address_read.checked(
        Simulator(unanswered=(alpha,)), "ithildin-shadow-alpha", alpha, ASKED, NONE
    )
    unread = address_read.checked(
        Simulator(lacking=("aws:TagKeys",), unanswered=("policies",)),
        "ithildin-shadow-alpha",
        alpha,
        ASKED,
        NONE,
    )
    left_out = address_read.checked(
        Simulator(left_out={("ssm:GetParameter", PUSH)}),
        "ithildin-shadow-alpha",
        alpha,
        ASKED,
        NONE,
    )
    widely_left_out = address_read.checked(
        Simulator(
            lacking=("aws:TagKeys",),
            documents=[{"Statement": []}],
            widely_left_out={("ssm:GetParameter", PUSH)},
        ),
        "ithildin-shadow-alpha",
        alpha,
        ASKED,
        NONE,
    )
    failed = section.split("A line starting `FAILED`", 1)[1].split("\n", 1)[0]
    finding, rerun = failed.split("A finding ends step 5", 1)
    # Every line that checked nothing is quoted in the rerun sentence, and none in the finding.
    nothing = [
        unanswered.found.split(" (", 1)[0],
        left_out.found.split(" on ", 1)[0],
        widely_left_out.found.removeprefix("the simulation of "),
        unread.found.split(" (", 1)[0],
    ]
    assert nothing[1] == "no decision"
    for stem in nothing:
        assert stem in rerun
        assert stem not in finding
    # And no finding the check prints is told to run again.
    findings = [
        address_read.checked(
            Simulator(allowed={(alpha, "ssm:GetParameter", PUSH)}),
            "ithildin-shadow-alpha",
            alpha,
            ASKED,
            NONE,
        ),
        address_read.checked(Simulator(), "ithildin-shadow-vm", VM, ASKED, MUST),
        address_read.checked(
            Simulator(
                lacking=("aws:TagKeys",),
                documents=[{"Statement": []}],
                widely={("ssm:GetParameter", PUSH)},
            ),
            "ithildin-shadow-alpha",
            alpha,
            ASKED,
            NONE,
        ),
        address_read.checked(
            Simulator(
                lacking=("aws:TagKeys",),
                documents=[{"Statement": []}],
                widely_lacking=("aws:TagKeys",),
            ),
            "ithildin-shadow-alpha",
            alpha,
            ASKED,
            NONE,
        ),
    ]
    stems = [
        "allowed ",
        "refused what it reads at boot",
        "its widest policies allow",
        "its widest policies still lack values",
    ]
    for line, stem in zip(findings, stems, strict=True):
        assert line.found.startswith(stem)
    assert not any(line.held for line in findings)
    for stem in stems:
        assert stem not in rerun
    summary = run(healthy())[1][-1]
    assert f"`{summary.rsplit(': ', 1)[0]}: <n> listed`" in section
    paper = page.split("8. **Drill paper's push topic after paper's first session**", 1)[1]
    assert "--environment paper --profile ithildin-paper" in paper.split("\n", 1)[0]
