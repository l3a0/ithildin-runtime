"""The drill "Writing the protected stores", `runtime/store_write.py`.

The IAM stand-in below answers the simulator's questions with the local evaluator
`tests/test_service_control_policies.py` built for #479, which imports nothing from the
drill though it follows the same matching rules, and hands out the role policies
`infra/modules/bootstrap` pins. So a case where
the drill and that evaluator disagree fails, and each wrong exemption the drill must
catch is planted in the policy the stand-in applies.
"""

from __future__ import annotations

import copy
import io
import json
import tempfile
from pathlib import Path
from typing import Any

import pytest

from ithildinruntime.adapters import IamAnswers, IamUnanswered
from ithildinruntime.runtime import store_write
from ithildinruntime.runtime.store_write import grants, sample
from tests.test_service_control_policies import ACCOUNT, OWNER, PINNED, ours, refusals, role

REPO_ROOT = Path(__file__).resolve().parents[1]
POLICIES = REPO_ROOT / "infra" / "organization" / "protected-stores"
ENVIRONMENTS = ("shadow", "paper")

STRANGER = role("someone-else")
USER = f"arn:aws:iam::{ACCOUNT}:user/someone"
LINKED = role("AWSServiceRoleForSupport", "/aws-service-role/support.amazonaws.com/")


def file_of(environment: str) -> dict[str, Any]:
    return json.loads((POLICIES / f"{environment}.json").read_text())


def pinned(environment: str) -> dict[str, list[Any]]:
    """Each pinned role's policies by its ARN. `apply-vm` is a policy the apply role holds."""
    held: dict[str, list[Any]] = {}
    for path in sorted((PINNED / environment).glob("*.json")):
        name = "apply" if path.stem == "apply-vm" else path.stem
        held.setdefault(ours(environment, name), []).append(json.loads(path.read_text()))
    return held


class Iam:
    """`IamAnswers` in front of the pinned roles, judged by #479's local evaluator.

    `attached` is the protected stores' policy the account holds, or `None` for none.
    `decided` replaces an answer, keyed by principal and action, to plant one the
    evaluator would not give.
    """

    def __init__(self, environment: str, attached: dict[str, Any] | None) -> None:
        self.attached = attached
        self.held = pinned(environment)
        self.held[OWNER] = [{"Statement": [{"Effect": "Allow", "Action": "*", "Resource": "*"}]}]
        self.held[STRANGER] = []
        self.held[USER] = []
        self.held[LINKED] = []
        self.decided: dict[tuple[str, str], Any] = {}
        self.unanswered: set[str] = set()
        self.asked: list[tuple[str, tuple[str, ...], str]] = []

    def roles(self) -> list[tuple[str, str]]:
        return [(arn.rsplit("/", 1)[-1], arn) for arn in self.held if ":role/" in arn]

    def users(self) -> list[tuple[str, str]]:
        return [(arn.rsplit("/", 1)[-1], arn) for arn in self.held if ":user/" in arn]

    def policies(self, name: str, kind: str = "role") -> list[Any]:
        for arn, documents in self.held.items():
            if arn.rsplit("/", 1)[-1] == name and f":{kind}/" in arn:
                return documents
        raise AssertionError(name)

    def _judge(self, policy: dict[str, Any] | None, principal: str, action: str, resource: str):
        if (principal, action) in self.decided:
            return self.decided[(principal, action)]
        if principal in self.unanswered:
            raise IamUnanswered("ThrottlingException")
        return policy is None or not refusals(policy, principal, action, resource)

    def organization_decisions(self, principal, actions, resource):
        self.asked.append((principal, tuple(actions), resource))
        return {a: self._judge(self.attached, principal, a, resource) for a in actions}

    def policy_decisions(self, policies, principal, actions, resource):
        (text,) = policies
        given = json.loads(text)
        # The drill adds an allow of everything, which #479's evaluator does not read.
        assert given["Statement"][-1] == {"Effect": "Allow", "Action": "*", "Resource": "*"}
        denies = {"Statement": given["Statement"][:-1]}
        said = {}
        for action in actions:
            judged = self._judge(denies, principal, action, resource)
            said[action] = (
                judged if isinstance(judged, str) else "allowed" if judged else "explicitDeny"
            )
        return said


class Clients:
    def __init__(self, iam: Iam) -> None:
        self._iam = iam

    def caller(self) -> str:
        return f"arn:aws:sts::{ACCOUNT}:assumed-role/OrganizationAccountAccessRole/drill"

    def iam(self) -> Iam:
        return self._iam


def run(
    iam: Iam, environment: str, *extra: str, policy: Path | None = None
) -> tuple[int, list[str]]:
    out = io.StringIO()
    opened = []

    def opener(profile, region, session_policy, name):
        opened.append((profile, session_policy, name))
        return Clients(iam)

    code = store_write.main(
        [
            "--environment",
            environment,
            "--profile",
            "p",
            "--policy",
            str(policy or POLICIES / f"{environment}.json"),
            *extra,
        ],
        out=out,
        opened=opener,
    )
    if opened:
        assert opened == [("p", store_write.POLICY, store_write.SESSION)]
    return code, out.getvalue().splitlines()


def failed(lines: list[str]) -> list[str]:
    return [line for line in lines if line.startswith("FAILED")]


@pytest.mark.parametrize("environment", ENVIRONMENTS)
@pytest.mark.parametrize("before", [True, False])
def test_the_files_hold_against_every_pinned_role(environment: str, before: bool) -> None:
    attached = None if before else file_of(environment)
    code, lines = run(Iam(environment, attached), environment, *(["--before-attach"] * before))
    assert failed(lines) == []
    assert code == 0
    how = "the file alone" if before else "the account's policies"
    execution = f"role ithildin-{environment}-execution is let through"
    assert any(line.startswith(f"held: {execution}") and how in line for line in lines)
    assert lines[-1].startswith("held: every role and IAM user is simulated: ")
    assert lines[-1].endswith("roles, 1 users listed")


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_each_journal_writer_is_asked_its_own_journal_write(environment: str) -> None:
    iam = Iam(environment, file_of(environment))
    run(iam, environment)
    account = {"shadow": "shadow1", "paper": "paper1"}[environment]
    journal = f"arn:aws:s3:::ithildin-runtime-{environment}/journal/{account}/000000000002.json"
    for writer in ("execution", "supervisor"):
        asked = [a for p, a, r in iam.asked if p == ours(environment, writer) and r == journal]
        assert asked and "s3:PutObject" in asked[0]


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_nothing_attached_fails_every_refusal(environment: str) -> None:
    code, lines = run(Iam(environment, None), environment)
    assert code == 1
    stranger = [line for line in lines if "someone-else" in line]
    assert stranger[0].startswith("FAILED")
    assert "let through s3:DeleteObject on drill" in stranger[0]
    owner = [line for line in lines if "OrganizationAccountAccessRole" in line]
    assert owner[0].startswith("held")


def _unspare(policy: dict[str, Any], sid: str, name: str) -> dict[str, Any]:
    changed = copy.deepcopy(policy)
    for statement in changed["Statement"]:
        if statement["Sid"] == sid:
            spared = statement["Condition"]["ArnNotLike"]["aws:PrincipalArn"]
            spared = [spared] if isinstance(spared, str) else spared
            statement["Condition"]["ArnNotLike"]["aws:PrincipalArn"] = [
                p for p in spared if not p.endswith(name)
            ]
    return changed


@pytest.mark.parametrize("environment", ENVIRONMENTS)
@pytest.mark.parametrize("writer", range(4))
@pytest.mark.parametrize("before", [True, False])
def test_a_journal_writer_left_out_fails(environment: str, writer: int, before: bool) -> None:
    # The writers come from the drill's own list, not the file, so monitoring and the
    # rollback credential, which hold no journal grant of their own, fail too.
    name = store_write.JOURNAL_WRITERS[environment][writer]
    planted = _unspare(file_of(environment), "RefuseJournalWrites", f"-{name}")
    code, lines = _run_with(planted, environment, *(["--before-attach"] * before))
    assert code == 1
    line = next(line for line in lines if f"ithildin-{environment}-{name} " in line)
    assert line.startswith("FAILED")
    assert "refused s3:PutObject on journal/drill/000000000002.json" in line


def test_the_journal_writers_are_the_ones_the_files_spare() -> None:
    for environment in ENVIRONMENTS:
        (statement,) = [
            s for s in file_of(environment)["Statement"] if s["Sid"] == "RefuseJournalWrites"
        ]
        spared = statement["Condition"]["ArnNotLike"]["aws:PrincipalArn"]
        assert sorted(spared) == sorted(
            [
                "arn:aws:iam::*:role/OrganizationAccountAccessRole",
                *(
                    f"arn:aws:iam::*:role/ithildin-{environment}-{name}"
                    for name in store_write.JOURNAL_WRITERS[environment]
                ),
            ]
        )


@pytest.mark.parametrize("environment", ENVIRONMENTS)
@pytest.mark.parametrize("before", [True, False])
def test_an_owner_refused_the_first_start_record_fails(environment: str, before: bool) -> None:
    planted = copy.deepcopy(file_of(environment))
    for statement in planted["Statement"]:
        if statement["Sid"] == "RefuseFirstStartRecordWrites":
            del statement["Condition"]
    code, lines = _run_with(planted, environment, *(["--before-attach"] * before))
    assert code == 1
    line = next(line for line in lines if "OrganizationAccountAccessRole" in line)
    assert line.startswith("FAILED")
    assert "refused s3:PutObject on journal/drill/000000000001.json" in line


@pytest.mark.parametrize("environment", ENVIRONMENTS)
@pytest.mark.parametrize("before", [True, False])
def test_a_refusal_narrower_than_a_grant_fails_its_writer(environment: str, before: bool) -> None:
    # A deny of every entry's key refuses execution's real writes and not the grant's
    # pattern as written, so the grant is asked at a key it names.
    planted = copy.deepcopy(file_of(environment))
    planted["Statement"].append(
        {
            "Sid": "Wrong",
            "Effect": "Deny",
            "Action": "s3:PutObject",
            "Resource": f"arn:aws:s3:::ithildin-runtime-{environment}/journal/*/*.json",
            "Condition": {
                "ArnNotLike": {
                    "aws:PrincipalArn": "arn:aws:iam::*:role/OrganizationAccountAccessRole"
                }
            },
        }
    )
    code, lines = _run_with(planted, environment, *(["--before-attach"] * before))
    assert code == 1
    line = next(line for line in lines if f"ithildin-{environment}-execution " in line)
    assert line.startswith("FAILED") and "refused s3:PutObject on journal/" in line


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_an_attached_policy_that_spares_too_little_fails_a_writer(environment: str) -> None:
    attached = _unspare(file_of(environment), "RefuseJournalWrites", "-execution")
    code, lines = run(Iam(environment, attached), environment)
    assert code == 1
    line = next(line for line in lines if f"ithildin-{environment}-execution " in line)
    assert line.startswith("FAILED") and "refused s3:PutObject on journal/" in line


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_an_attached_policy_that_refuses_too_little_fails(environment: str) -> None:
    attached = copy.deepcopy(file_of(environment))
    attached["Statement"] = [
        s for s in attached["Statement"] if s["Sid"] != "RefuseBucketSettingsChanges"
    ]
    code, lines = run(Iam(environment, attached), environment)
    assert code == 1
    line = next(line for line in lines if "someone-else" in line)
    assert "let through s3:PutLifecycleConfiguration on the bucket" in line


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_a_grant_the_policy_refuses_fails_its_role(environment: str) -> None:
    # A role whose own grant reaches a key the policy refuses it is a writer the policy
    # stops, whatever the file says.
    iam = Iam(environment, file_of(environment))
    bucket = f"arn:aws:s3:::ithildin-runtime-{environment}"
    iam.held[STRANGER] = [
        {
            "Statement": [
                {"Effect": "Allow", "Action": "s3:PutObject", "Resource": f"{bucket}/journal/x/*"}
            ]
        }
    ]
    code, lines = run(iam, environment)
    assert code == 1
    line = next(line for line in lines if "someone-else" in line)
    assert (
        line.startswith("FAILED") and "refused s3:PutObject on journal/x/000000000002.json" in line
    )
    # Spared by the attached policy, the same grant holds.
    spared = copy.deepcopy(file_of(environment))
    for statement in spared["Statement"]:
        if statement["Sid"] == "RefuseJournalWrites":
            statement["Condition"]["ArnNotLike"]["aws:PrincipalArn"].append(STRANGER)
    iam.attached = spared
    code, lines = _run_with(spared, environment, iam=iam)
    line = next(line for line in lines if "someone-else" in line)
    assert line.startswith("held"), line


def _run_with(
    policy: dict[str, Any], environment: str, *extra: str, iam: Iam | None = None
) -> tuple[int, list[str]]:
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / f"{environment}.json"
        path.write_text(json.dumps(policy))
        return run(iam or Iam(environment, policy), environment, *extra, policy=path)


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_an_implicit_deny_of_the_file_alone_holds_nothing(environment: str) -> None:
    # The simulator's implicitDeny says it judged the request some other way than by the
    # file's deny, so it holds neither a refusal nor a let-through.
    iam = Iam(environment, None)
    iam.decided[(STRANGER, "s3:DeleteObject")] = "implicitDeny"
    iam.decided[(OWNER, "s3:DeleteObject")] = "implicitDeny"
    code, lines = run(iam, environment, "--before-attach")
    assert code == 1
    assert "let through s3:DeleteObject" in next(line for line in lines if "someone-else" in line)
    assert "refused s3:DeleteObject" in next(
        line for line in lines if "OrganizationAccountAccessRole" in line
    )


def test_a_service_linked_role_prints_a_line_that_does_not_fail() -> None:
    code, lines = run(Iam("shadow", file_of("shadow")), "shadow")
    assert code == 0
    assert (
        "service-linked: role AWSServiceRoleForSupport: a service control policy binds no "
        "service-linked role in a real call"
    ) in lines


def test_a_simulation_with_no_answer_fails_its_line() -> None:
    iam = Iam("shadow", file_of("shadow"))
    iam.unanswered.add(STRANGER)
    code, lines = run(iam, "shadow")
    assert code == 1
    assert (
        "FAILED: role someone-else is let through its writes and refused the rest, by the "
        "account's policies: the simulator gave no answer (ThrottlingException)"
    ) in lines


def test_a_grant_the_drill_cannot_read_fails_its_line() -> None:
    iam = Iam("shadow", file_of("shadow"))
    iam.held[STRANGER] = [
        {"Statement": [{"Effect": "Allow", "NotAction": "s3:GetObject", "Resource": "*"}]}
    ]
    code, lines = run(iam, "shadow")
    assert code == 1
    assert (
        "FAILED: role someone-else's grants: its policies could not be read "
        "(a grant written with NotAction or NotResource)"
    ) in lines


def test_an_account_without_execution_is_not_run() -> None:
    iam = Iam("shadow", file_of("shadow"))
    del iam.held[ours("shadow", "execution")]
    assert run(iam, "shadow") == (2, ["unrun: the account holds no role ithildin-shadow-execution"])


def test_another_environments_file_is_not_run() -> None:
    code, lines = run(Iam("shadow", None), "shadow", policy=POLICIES / "paper.json")
    assert (code, lines) == (2, ["unrun: the file names no resource of ithildin-runtime-shadow"])


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (
            lambda s: s.update({"NotResource": s.pop("Resource")}),
            "the file holds a statement with an element the drill does not read",
        ),
        (lambda s: s.update({"Effect": "Allow"}), "the file holds a statement that is not a Deny"),
        (
            lambda s: s.update({"Condition": {"StringNotLike": {"aws:PrincipalArn": "x"}}}),
            "the file holds a condition the drill does not read",
        ),
        (
            lambda s: s.update(
                {"Condition": {"ArnNotLike": {"aws:PrincipalArn": "x", "aws:SourceIp": "y"}}}
            ),
            "the file holds a condition the drill does not read",
        ),
        (
            lambda s: s.update({"Action": "iam:Frobnicate*"}),
            "no action of the file's statement RefuseObjectDeletes is one the drill knows",
        ),
    ],
)
def test_a_file_the_drill_cannot_read_is_not_run(change, said) -> None:
    policy = copy.deepcopy(file_of("shadow"))
    change(policy["Statement"][0])
    assert _run_with(policy, "shadow")[1] == [f"unrun: {said}"]


def test_a_missing_file_is_not_run(tmp_path: Path) -> None:
    code, lines = run(Iam("shadow", None), "shadow", policy=tmp_path / "none.json")
    assert code == 2 and lines[0].startswith("unrun: the file ")


def test_test_takes_no_protected_stores_policy() -> None:
    with pytest.raises(SystemExit):
        store_write.main(["--environment", "test", "--profile", "p", "--policy", "x"])


def test_sample_fills_each_wildcard() -> None:
    bucket = "arn:aws:s3:::ithildin-runtime-shadow"
    assert sample(f"{bucket}/journal/*/000000000001.json", "1") == (
        f"{bucket}/journal/drill/000000000001.json"
    )
    assert sample("arn:aws:iam::*:role/ithildin-shadow-monitoring", "123") == (
        "arn:aws:iam::123:role/ithildin-shadow-monitoring"
    )
    assert sample(f"{bucket}/runs/????-??-??/halt.json", "1") == (
        f"{bucket}/runs/0000-00-00/halt.json"
    )
    assert sample("*", "1") == "*"


def test_arn_like_matches_each_part_alone() -> None:
    pattern = "arn:aws:iam::*:role/ithildin-shadow-execution"
    assert store_write.arn_like(pattern, ours("shadow", "execution"))
    assert not store_write.arn_like(pattern, role("ithildin-shadow-execution", "/x/"))
    assert not store_write.arn_like(pattern, ours("shadow", "execution-2"))
    assert not store_write.arn_like(pattern, "not-an-arn")
    # A `*` matches within one part of the ARN and never across a `:`.
    assert not store_write.arn_like("arn:aws:iam::*:role/x", "arn:aws:iam::1:2:role/x")


def test_grants_keep_writes_on_the_bucket_alone() -> None:
    bucket = "arn:aws:s3:::ithildin-runtime-shadow"
    documents = [
        {
            "Statement": [
                {"Effect": "Allow", "Action": "s3:*", "Resource": "*"},
                {"Effect": "Allow", "Action": "s3:Get*", "Resource": f"{bucket}/*"},
                {"Effect": "Allow", "Action": "s3:Put*", "Resource": f"{bucket}x/*"},
                {"Effect": "Deny", "Action": "s3:PutObject", "Resource": f"{bucket}/a"},
                {"Effect": "Allow", "Action": ["s3:PutObject"], "Resource": [f"{bucket}/a/*"]},
                {"Effect": "Allow", "Action": "s3:Delete*", "Resource": bucket},
            ]
        },
        {"Statement": {"Effect": "Allow", "Action": "s3:PutObject", "Resource": f"{bucket}/b"}},
    ]
    assert grants(documents, "shadow") == {
        ("s3:PutObject", f"{bucket}/a/*"),
        ("s3:DeleteObject", bucket),
        ("s3:DeleteObjectVersion", bucket),
        ("s3:DeleteBucketPolicy", bucket),
        ("s3:DeleteBucket", bucket),
        ("s3:PutObject", f"{bucket}/b"),
    }
    with pytest.raises(ValueError, match="NotAction or NotResource"):
        grants([{"Statement": [{"Effect": "Allow", "Action": "s3:*", "NotResource": "x"}]}], "s")


@pytest.mark.parametrize(
    ("environment", "missing"),
    [
        (environment, missing)
        for environment in ENVIRONMENTS
        for missing in (*store_write.JOURNAL_WRITERS[environment], "owner")
        # A missing execution role has a test of its own, since it names another account.
        if missing != "execution"
    ],
)
def test_an_account_missing_a_journal_writer_is_not_run(environment: str, missing: str) -> None:
    iam = Iam(environment, file_of(environment))
    arn = OWNER if missing == "owner" else ours(environment, missing)
    del iam.held[arn]
    name = arn.rsplit("/", 1)[-1]
    assert run(iam, environment) == (2, [f"unrun: the account holds no role {name} at its path"])


@pytest.mark.parametrize("environment", ENVIRONMENTS)
@pytest.mark.parametrize("before", [True, False])
def test_a_refusal_of_an_accounts_own_journal_fails_its_writers(
    environment: str, before: bool
) -> None:
    # Monitoring and the rollback credential hold no journal grant, so only the drill's own
    # list asks them, and it asks at each account's folder as well as at `drill`.
    account = {"shadow": "shadow1", "paper": "paper1"}[environment]
    planted = copy.deepcopy(file_of(environment))
    planted["Statement"].append(
        {
            "Sid": "Wrong",
            "Effect": "Deny",
            "Action": "s3:PutObject",
            "Resource": f"arn:aws:s3:::ithildin-runtime-{environment}/journal/{account}/*",
            "Condition": {
                "ArnNotLike": {
                    "aws:PrincipalArn": [
                        "arn:aws:iam::*:role/OrganizationAccountAccessRole",
                        f"arn:aws:iam::*:role/ithildin-{environment}-execution",
                    ]
                }
            },
        }
    )
    code, lines = _run_with(planted, environment, *(["--before-attach"] * before))
    assert code == 1
    line = next(line for line in lines if f"ithildin-{environment}-monitoring " in line)
    assert line.startswith("FAILED")
    assert f"refused s3:PutObject on journal/{account}/000000000002.json" in line


@pytest.mark.parametrize("environment", ENVIRONMENTS)
@pytest.mark.parametrize("before", [True, False])
def test_an_owner_refused_an_accounts_first_start_record_fails(
    environment: str, before: bool
) -> None:
    # The owner's administrator access names no key, so only the drill's own list asks it,
    # at each account's folder as well as at `drill`.
    account = {"shadow": "shadow1", "paper": "paper1"}[environment]
    key = f"journal/{account}/000000000001.json"
    planted = copy.deepcopy(file_of(environment))
    planted["Statement"].append(
        {
            "Sid": "Wrong",
            "Effect": "Deny",
            "Action": "s3:PutObject",
            "Resource": f"arn:aws:s3:::ithildin-runtime-{environment}/{key}",
        }
    )
    code, lines = _run_with(planted, environment, *(["--before-attach"] * before))
    assert code == 1
    line = next(line for line in lines if "OrganizationAccountAccessRole" in line)
    assert line.startswith("FAILED") and f"refused s3:PutObject on {key}" in line


def _without(policy: dict[str, Any], sid: str, element: str, value: str) -> dict[str, Any]:
    changed = copy.deepcopy(policy)
    for statement in list(changed["Statement"]):
        if statement["Sid"] == sid:
            kept = [
                v
                for v in (
                    [statement[element]]
                    if isinstance(statement[element], str)
                    else statement[element]
                )
                if v != value
            ]
            if kept:
                statement[element] = kept
            else:
                changed["Statement"].remove(statement)
    return changed


def _parts(element: str) -> list[tuple[str, str, str]]:
    found = []
    for environment in ENVIRONMENTS:
        for statement in file_of(environment)["Statement"]:
            values = statement[element]
            for value in [values] if isinstance(values, str) else values:
                found.append((environment, statement["Sid"], value))
    return found


@pytest.mark.parametrize(("environment", "sid", "resource"), _parts("Resource"))
def test_an_attached_policy_missing_any_resource_fails(environment, sid, resource) -> None:
    attached = _without(file_of(environment), sid, "Resource", resource)
    code, lines = run(Iam(environment, attached), environment)
    assert code == 1
    assert "let through" in next(line for line in lines if "someone-else" in line)


# `iam:Add*`, `iam:Remove*` and `iam:Set*` stand for no action whose resource is a role, so
# on a role they refuse nothing, and the drill does not ask them.
@pytest.mark.parametrize(
    ("environment", "sid", "pattern"),
    [part for part in _parts("Action") if store_write.concrete(part[2])],
)
def test_an_attached_policy_missing_any_action_fails(environment, sid, pattern) -> None:
    attached = _without(file_of(environment), sid, "Action", pattern)
    code, lines = run(Iam(environment, attached), environment)
    assert code == 1
    assert "let through" in next(line for line in lines if "someone-else" in line)


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_an_attached_policy_narrowing_a_wildcard_fails(environment: str) -> None:
    attached = copy.deepcopy(file_of(environment))
    for statement in attached["Statement"]:
        if statement["Sid"] == "RefuseChangingTheJournalsWriters":
            statement["Action"] = [
                "iam:UpdateRole" if a == "iam:Update*" else a for a in statement["Action"]
            ]
    code, lines = run(Iam(environment, attached), environment)
    assert code == 1
    line = next(line for line in lines if "someone-else" in line)
    assert "let through iam:UpdateAssumeRolePolicy on role/ithildin-" in line


def test_each_role_changing_wildcard_stands_for_the_role_actions() -> None:
    concrete = store_write.concrete
    assert concrete("iam:Add*") == concrete("iam:Remove*") == concrete("iam:Set*") == []
    assert {"iam:UpdateAssumeRolePolicy", "iam:UpdateRole", "iam:UpdateRoleDescription"} <= set(
        concrete("iam:Update*")
    )
    assert "iam:AttachRolePolicy" in concrete("iam:Attach*")
    assert {"iam:PutRolePolicy", "iam:PutRolePermissionsBoundary"} <= set(concrete("iam:Put*"))
    assert {"iam:DeleteRole", "iam:DeleteRolePolicy"} <= set(concrete("iam:Delete*"))


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_every_principal_is_asked_every_statement(environment: str) -> None:
    iam = Iam(environment, file_of(environment))
    run(iam, environment)
    for principal in (STRANGER, USER):
        asked = {(a, r) for p, actions, r in iam.asked if p == principal for a in actions}
        for statement in file_of(environment)["Statement"]:
            patterns = statement["Action"]
            resources = statement["Resource"]
            for pattern in [patterns] if isinstance(patterns, str) else patterns:
                if not store_write.concrete(pattern):
                    continue
                for resource in [resources] if isinstance(resources, str) else resources:
                    key = sample(resource, ACCOUNT)
                    assert any(
                        r == key and store_write._action_matches(pattern, a) for a, r in asked
                    ), (principal, pattern, resource)


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_an_iam_users_own_grant_the_policy_refuses_fails_its_line(environment: str) -> None:
    iam = Iam(environment, file_of(environment))
    bucket = f"arn:aws:s3:::ithildin-runtime-{environment}"
    iam.held[USER] = [
        {
            "Statement": [
                {"Effect": "Allow", "Action": "s3:PutObject", "Resource": f"{bucket}/journal/x/*"}
            ]
        }
    ]
    code, lines = run(iam, environment)
    assert code == 1
    line = next(line for line in lines if line.startswith("FAILED: user someone "))
    assert "refused s3:PutObject on journal/x/000000000002.json" in line


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_a_grant_on_the_bucket_itself_wins_over_the_file(environment: str) -> None:
    iam = Iam(environment, file_of(environment))
    bucket = f"arn:aws:s3:::ithildin-runtime-{environment}"
    iam.held[STRANGER] = [
        {"Statement": [{"Effect": "Allow", "Action": "s3:PutBucketPolicy", "Resource": bucket}]}
    ]
    code, lines = run(iam, environment)
    assert code == 1
    line = next(line for line in lines if "someone-else" in line)
    assert "refused s3:PutBucketPolicy on the bucket" in line


def test_a_failed_listing_of_users_is_not_run() -> None:
    iam = Iam("shadow", file_of("shadow"))

    def users():
        raise IamUnanswered("AccessDenied")

    iam.users = users  # type: ignore[method-assign]
    assert run(iam, "shadow") == (2, ["unrun: the listing of IAM users answered AccessDenied"])


def test_the_session_may_only_list_read_and_simulate() -> None:
    allow, deny = json.loads(store_write.POLICY)["Statement"]
    assert allow == {
        "Effect": "Allow",
        "Action": sorted(
            [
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
            ]
        ),
        "Resource": "*",
    }
    assert deny == {"Effect": "Deny", "Action": ["kms:*", "sts:*", "s3:*"], "Resource": "*"}


PLANTED_ACCOUNT = "918273645501"


def test_a_session_that_fails_names_no_account() -> None:
    def opener(*_):
        raise RuntimeError(f"arn:aws:sts::{PLANTED_ACCOUNT}:assumed-role/x is not authorized")

    out = io.StringIO()
    code = store_write.main(
        ["--environment", "shadow", "--profile", "p", "--policy", str(POLICIES / "shadow.json")],
        out=out,
        opened=opener,
    )
    assert code == 2 and PLANTED_ACCOUNT not in out.getvalue()


class Refusing:
    def get_paginator(self, name: str):
        from botocore.exceptions import ClientError

        raise ClientError(
            {"Error": {"Code": "AccessDenied", "Message": f"arn:aws:sts::{PLANTED_ACCOUNT}:x"}},
            name,
        )


def test_a_refused_simulation_names_no_account() -> None:
    for ask in (
        lambda answers: answers.organization_decisions("r", ["s3:PutObject"], "k"),
        lambda answers: answers.policy_decisions(["{}"], "r", ["s3:PutObject"], "k"),
    ):
        with pytest.raises(IamUnanswered) as raised:
            ask(IamAnswers(Refusing()))
        assert str(raised.value) == "AccessDenied"


class Paged:
    """A boto3 IAM client whose simulations return the given pages."""

    def __init__(self, pages: list[dict[str, Any]]) -> None:
        self.pages, self.given = pages, []

    def get_paginator(self, name: str):
        client = self

        class Paginator:
            def paginate(self, **given):
                client.given.append((name, given))
                return iter(client.pages)

        return Paginator()


CONTEXT = [
    {"ContextKeyName": "aws:PrincipalArn", "ContextKeyValues": ["r"], "ContextKeyType": "string"}
]


def test_the_organizations_decision_is_asked_of_one_resource_with_the_principal() -> None:
    results = [
        {
            "EvalActionName": "s3:PutObject",
            "EvalDecision": "implicitDeny",
            "OrganizationsDecisionDetail": {"AllowedByOrganizations": True},
        },
        {
            "EvalActionName": "s3:DeleteObject",
            "EvalDecision": "explicitDeny",
            "MissingContextValues": ["aws:TagKeys"],
            "OrganizationsDecisionDetail": {"AllowedByOrganizations": False},
        },
    ]
    paged = Paged([{"EvaluationResults": results}])
    found = IamAnswers(paged).organization_decisions("r", ["s3:PutObject", "s3:DeleteObject"], "k")
    assert found == {"s3:PutObject": True, "s3:DeleteObject": False}
    assert paged.given == [
        (
            "simulate_principal_policy",
            {
                "PolicySourceArn": "r",
                "ActionNames": ["s3:PutObject", "s3:DeleteObject"],
                "ResourceArns": ["k"],
                "ContextEntries": CONTEXT,
            },
        )
    ]


@pytest.mark.parametrize(
    ("result", "said"),
    [
        ({"EvalActionName": "s3:PutObject", "EvalDecision": "allowed"}, "no organizations"),
        (
            {
                "EvalActionName": "s3:PutObject",
                "EvalDecision": "allowed",
                "OrganizationsDecisionDetail": {},
            },
            "no organizations",
        ),
        (
            {
                "EvalActionName": "s3:PutObject",
                "EvalDecision": "allowed",
                "MissingContextValues": ["aws:PrincipalArn"],
                "OrganizationsDecisionDetail": {"AllowedByOrganizations": True},
            },
            "no value of aws:PrincipalArn",
        ),
        (
            {
                "EvalActionName": "s3:GetObject",
                "EvalDecision": "allowed",
                "OrganizationsDecisionDetail": {"AllowedByOrganizations": True},
            },
            "an action with no decision",
        ),
    ],
)
def test_an_organizations_answer_left_out_raises(result, said) -> None:
    with pytest.raises(IamUnanswered, match=said):
        IamAnswers(Paged([{"EvaluationResults": [result]}])).organization_decisions(
            "r", ["s3:PutObject"], "k"
        )


def test_a_files_decision_is_read_from_the_resources_own() -> None:
    results = [
        {
            "EvalActionName": "s3:PutObject",
            "EvalDecision": "allowed",
            "ResourceSpecificResults": [
                {"EvalResourceName": "k", "EvalResourceDecision": "explicitDeny"}
            ],
        },
        {"EvalActionName": "s3:DeleteObject", "EvalDecision": "implicitDeny"},
    ]
    paged = Paged([{"EvaluationResults": results}])
    found = IamAnswers(paged).policy_decisions(
        ["{}"], "r", ["s3:PutObject", "s3:DeleteObject"], "k"
    )
    assert found == {"s3:PutObject": "explicitDeny", "s3:DeleteObject": "implicitDeny"}
    assert paged.given == [
        (
            "simulate_custom_policy",
            {
                "PolicyInputList": ["{}"],
                "ActionNames": ["s3:PutObject", "s3:DeleteObject"],
                "ResourceArns": ["k"],
                "ContextEntries": CONTEXT,
            },
        )
    ]
    with pytest.raises(IamUnanswered, match="an action with no decision"):
        IamAnswers(paged).policy_decisions(["{}"], "r", ["s3:GetObject"], "k")
    missing = {**results[1], "MissingContextValues": ["aws:PrincipalArn"]}
    with pytest.raises(IamUnanswered, match="no value of aws:PrincipalArn"):
        IamAnswers(Paged([{"EvaluationResults": [missing]}])).policy_decisions(
            ["{}"], "r", ["s3:DeleteObject"], "k"
        )
