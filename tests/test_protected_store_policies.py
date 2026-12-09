"""The service control policy on shadow's and paper's accounts refuses changes to the stores.

`infra/organization/protected-stores/<environment>.json` is a second service control policy
the owner attaches to that environment's account, beside the broker key's in
`infra/organization/<environment>.json`, as docs/what-a-person-runs.md's
`#### Put an account's file in place` says. The runtime bucket's own policy already refuses
most of what this one does. What it cannot do is hold once someone inside the account
rewrites that bucket policy, or bind a role a later change adds to the bucket's list. A
service control policy does both, because no principal inside the account can edit it.

Each statement refuses, to every principal 07-deployment.md's table "What each role may do
under each prefix of the runtime's bucket" does not name for it, one class of change.

1. `RefuseObjectDeletes`: deleting any object or any version in the bucket. The table gives
   no role on shadow or paper a delete, and the owner's role is the only principal spared.
2. `RefuseJournalWrites`: writing under `journal/`, except by the journal's writers the
   table names: execution's, monitoring's and the supervisor's roles, the rollback's
   credential, which is the apply role on shadow and the VM change role on paper, and the
   owner's role.
3. `RefuseFirstStartRecordWrites`: writing a journal's entry 1, its `opening`, which only
   `ithildin account open` on the owner's laptop writes.
4. `RefuseControlWrites`: writing the hard caps, a release blob or an override.
5. `RefuseBucketSettingsChanges`: changing the bucket's lifecycle, policy, versioning,
   replication, Object Lock or notifications, deleting it, or creating it again.

The operator's principal joins the spared list of the deletes of the switch, the loss stop
and an off switch, and of an override's write, once #647 builds it.

S3 cannot tell a create from an overwrite by its action alone, and the evaluator judges no
condition key but `aws:PrincipalArn`. So an overwrite by a principal this policy spares rests
on the bucket policy's statements that refuse a create-only write without `If-None-Match`.

The test account takes none of this, because its bucket holds only regenerable blobs and its
lifecycle empties it within days.

The cases run through the local evaluator `tests/test_service_control_policies.py` built for
#479, which fails closed on any element or condition it does not implement.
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

from tests.test_service_control_policies import (
    MANAGED_POLICY_ROLE,
    OWNER,
    PINNED,
    VM_CHANGE,
    Unsupported,
    _listed,
    _listed_statements,
    ours,
    principals,
    refusals,
    role,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
POLICIES = REPO_ROOT / "infra" / "organization" / "protected-stores"

ENVIRONMENTS = ("shadow", "paper")
# Half of AWS's cap of 10,240 characters, as the broker key's policy keeps to.
MOST = 4600

# The account each environment's bootstrap names, as the pinned role policies hold it.
ACCOUNTS = {"shadow": "shadow1", "paper": "paper1"}
# The rollback's credential, which 07-deployment.md's table lets journal the kill switch pull
# of a rollback the owner overrides for an emergency: the VM change credential.
ROLLBACK = VM_CHANGE

SHA = "0" * 64


def bucket(environment: str) -> str:
    return f"arn:aws:s3:::ithildin-runtime-{environment}"


def key(environment: str, path: str) -> str:
    return f"{bucket(environment)}/{path}"


def journal_writers(environment: str) -> set[str]:
    return {OWNER} | {
        ours(environment, name)
        for name in ("execution", "monitoring", "supervisor", ROLLBACK[environment])
    }


SETTINGS = [
    "s3:PutLifecycleConfiguration",
    "s3:PutBucketPolicy",
    "s3:DeleteBucketPolicy",
    "s3:PutBucketVersioning",
    "s3:PutReplicationConfiguration",
    "s3:PutBucketObjectLockConfiguration",
    "s3:PutBucketNotification",
    "s3:DeleteBucket",
    "s3:CreateBucket",
]
DELETES = ["s3:DeleteObject", "s3:DeleteObjectVersion"]


def every_key(environment: str) -> list[str]:
    """One key under each prefix the table names, protected or not."""
    account = ACCOUNTS[environment]
    run = f"runs/{environment}/2026-12-09"
    return [
        key(environment, path)
        for path in (
            f"journal/{account}/000000000005.json",
            f"journal/{account}/000000000001.json",
            f"journal/{account}/checkpoints/000000000005.json",
            f"{run}/plan.json",
            f"{run}/execution/send/order.json",
            f"sim/{account}/000000000001.json",
            f"accounts/{account}/halts/h.json",
            f"accounts/{account}/strategies/s/halts/h.json",
            f"accounts/{account}/strategies/s/off.json",
            f"accounts/{account}/switch.json",
            f"accounts/{account}/stop.json",
            f"accounts/{account}/caps.json",
            f"accounts/{account}/releases/{SHA}.json",
            f"accounts/{account}/overrides/{SHA}.json",
            f"leases/accounts/{account}.json",
            "release/pin.json",
            f"release/deploys/{SHA}.json",
            "drills/d.json",
            f"heartbeats/{environment}/supervisor/h.json",
        )
    ]


def cases(environment: str) -> dict[str, tuple[list[tuple[str, str]], set[str]]]:
    """Each statement's Sid, the requests it must refuse, and the principals it spares."""
    account = ACCOUNTS[environment]
    owner = {OWNER}
    journal = [
        key(environment, f"journal/{account}/000000000005.json"),
        key(environment, f"journal/{account}/checkpoints/000000000005.json"),
        # Another account's journal in the same bucket.
        key(environment, "journal/other/000000000007.json"),
    ]
    first = [
        key(environment, f"journal/{account}/000000000001.json"),
        key(environment, "journal/other/000000000001.json"),
    ]
    controls = [
        key(environment, f"accounts/{account}/caps.json"),
        key(environment, f"accounts/{account}/releases/{SHA}.json"),
        key(environment, f"accounts/{account}/overrides/{SHA}.json"),
        key(environment, "accounts/other/caps.json"),
    ]
    puts = ["s3:PutObject", "s3:putobject"]
    return {
        "RefuseObjectDeletes": (
            [(a, k) for a in [*DELETES, "s3:deleteobjectversion"] for k in every_key(environment)],
            owner,
        ),
        "RefuseJournalWrites": (
            [(a, k) for a in puts for k in journal],
            journal_writers(environment),
        ),
        "RefuseFirstStartRecordWrites": ([(a, k) for a in puts for k in first], owner),
        "RefuseControlWrites": ([(a, k) for a in puts for k in controls], owner),
        "RefuseBucketSettingsChanges": ([(a, bucket(environment)) for a in SETTINGS], owner),
    }


def needed(environment: str) -> list[tuple[str, str, str]]:
    """Requests outside every statement's class, as principal, action, resource.

    No statement may refuse one. They catch a refusal widened past its class, such as the
    journal's write to every key or the settings' to every `s3:Put*`, which the cases alone
    cannot see because each asks only whether a request is refused.
    """
    account = ACCOUNTS[environment]
    anyone = role("stand-in-administrator")
    run = f"runs/{environment}/2026-12-09"
    return [
        # Each writer of a key the policy leaves alone, as the pinned role policies grant.
        (ours(environment, "execution"), "s3:PutObject", key(environment, f"{run}/execution/x")),
        (ours(environment, "execution"), "s3:PutObject", key(environment, f"sim/{account}/x")),
        (
            ours(environment, "execution"),
            "s3:PutObject",
            key(environment, f"leases/accounts/{account}.json"),
        ),
        (
            ours(environment, "execution"),
            "s3:PutObject",
            key(environment, f"accounts/{account}/halts/h.json"),
        ),
        (
            ours(environment, "execution"),
            "s3:PutObject",
            key(environment, f"accounts/{account}/stop.json"),
        ),
        (
            ours(environment, "execution"),
            "s3:PutObject",
            key(environment, f"accounts/{account}/switch.json"),
        ),
        (ours(environment, "supervisor"), "s3:PutObject", key(environment, f"{run}/plan.json")),
        (
            ours(environment, "monitoring"),
            "s3:PutObject",
            key(environment, f"flags/{environment}/x"),
        ),
        (anyone, "s3:PutObject", key(environment, f"accounts/{account}/strategies/s/off.json")),
        # Reads and listings of every key, the journal's included.
        (anyone, "s3:GetObject", key(environment, f"journal/{account}/000000000001.json")),
        (anyone, "s3:GetObjectVersion", key(environment, f"accounts/{account}/caps.json")),
        (anyone, "s3:ListBucket", bucket(environment)),
        (anyone, "s3:ListBucketVersions", bucket(environment)),
        # An action beside each statement's, so a wildcard over the service fails.
        (anyone, "s3:PutBucketTagging", bucket(environment)),
        (anyone, "s3:PutObjectTagging", key(environment, f"journal/{account}/000000000005.json")),
        (
            anyone,
            "s3:DeleteObjectTagging",
            key(environment, f"journal/{account}/000000000005.json"),
        ),
        (anyone, "s3:AbortMultipartUpload", key(environment, f"{run}/x")),
        # A bucket whose name starts with the runtime bucket's, so a bucket widened by a
        # trailing wildcard fails, and the state bucket's lock, which the apply and VM change
        # roles delete after every apply.
        (anyone, "s3:DeleteObject", f"{bucket(environment)}-copy/journal/x"),
        (anyone, "s3:PutBucketPolicy", f"{bucket(environment)}-copy"),
        (
            ours(environment, ROLLBACK[environment]),
            "s3:DeleteObject",
            f"arn:aws:s3:::example-state/{environment}/terraform.tfstate.tflock",
        ),
        # The owner's own hand, which every statement spares.
        (OWNER, "s3:DeleteObjectVersion", key(environment, f"journal/{account}/000000000005.json")),
        (OWNER, "s3:PutObject", key(environment, f"journal/{account}/000000000001.json")),
        (OWNER, "s3:PutLifecycleConfiguration", bucket(environment)),
    ]


def everyone(environment: str) -> set[str]:
    """Every principal the broker key's cases ask about, and every journal writer."""
    return principals(environment) | journal_writers(environment)


def problems(environment: str, text: str) -> list[str]:
    """Every way the policy file's `text` fails its environment's cases, or none."""
    found = []
    if re.search(r"(?<![0-9])[0-9]{12}(?![0-9])", text.replace("000000000001", "")):
        found.append("the file holds a 12-digit number, which could be an account id")
    policy = json.loads(text)
    minified = json.dumps(policy, separators=(",", ":"))
    if len(minified) > MOST:
        found.append(f"minified, the policy is {len(minified)} characters, over {MOST}")
    expected = cases(environment)
    sids = [statement.get("Sid") for statement in _listed_statements(policy)]
    if sorted(sids) != sorted(expected):
        found.append(f"the statements are {sids}, not {sorted(expected)}")
    for sid, (requests, spared) in expected.items():
        for action, resource in requests:
            for principal in sorted(everyone(environment)):
                try:
                    said = refusals(policy, principal, action, resource)
                except Unsupported as error:
                    return [*found, f"the evaluator cannot judge it: {error}"]
                if principal in spared and said:
                    found.append(f"{sid}: {principal} is refused {action} on {resource} by {said}")
                elif principal not in spared and sid not in said:
                    found.append(f"{sid}: {principal} is not refused {action} on {resource}")
    # Each action a statement names is one its cases name, so a statement widened by a new
    # action or a wildcard fails, and each resource reaches one of its cases.
    for statement in _listed_statements(policy):
        sid = statement.get("Sid")
        requests = expected.get(sid, ([], set()))[0]
        named = {a.lower() for a, _ in requests}
        for action in _listed(statement["Action"]):
            if action.lower() not in named:
                found.append(f"{sid}: no case names {action}")
        for resource in _listed(statement["Resource"]):
            if not any(fnmatchcase(r, resource) for _, r in requests):
                found.append(f"{sid}: no case asks about {resource}")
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


def test_shadow_and_paper_alone_hold_one() -> None:
    assert sorted(p.stem for p in POLICIES.glob("*.json")) == sorted(ENVIRONMENTS)


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_each_policy_refuses_what_it_must_and_spares_whom_it_must(environment: str) -> None:
    assert problems(environment, _text(environment)) == []


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_a_lifecycle_rule_on_the_journals_prefix_is_refused_to_all_but_the_owner(
    environment: str,
) -> None:
    # A lifecycle rule that expires `journal/` loses it, and no bucket policy can stop the
    # rule's own deletions. The request that plants one names the bucket, never the prefix,
    # so the policy refuses the request whatever rule it carries.
    policy = json.loads(_text(environment))
    refused = {
        principal
        for principal in everyone(environment)
        if refusals(policy, principal, "s3:PutLifecycleConfiguration", bucket(environment))
    }
    assert refused == everyone(environment) - {OWNER}
    assert ours(environment, "execution") in refused
    assert ours(environment, ROLLBACK[environment]) in refused


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_no_pinned_role_is_refused_what_its_own_policy_grants(environment: str) -> None:
    # A refusal past the table's class refuses a role a write it needs, such as execution's
    # stage blobs under `runs/`. Each pinned role's every allowed action and resource is
    # asked of the policy, wildcards read as names. Entry 1 of a journal is the one write a
    # grant reaches that the policy refuses, and it is a key no grant names on its own.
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
def test_the_journals_writers_hold_a_grant_or_a_row_of_the_table(environment: str) -> None:
    # Execution and the supervisor create journal entries by their pinned grants today.
    # Monitoring's and the rollback's grants are #11's, which the table names ahead of them.
    granted = set()
    for pinned in sorted((PINNED / environment).glob("*.json")):
        for statement in _listed_statements(json.loads(pinned.read_text())):
            if statement.get("Effect") != "Allow" or "s3:PutObject" not in _listed(
                statement.get("Action", [])
            ):
                continue
            if any("/journal/" in r for r in _listed(statement.get("Resource", []))):
                granted.add(ours(environment, pinned.stem))
    assert granted == {ours(environment, "execution"), ours(environment, "supervisor")}
    assert granted < journal_writers(environment)


def test_every_runtime_bucket_a_policy_names_is_the_environments_own() -> None:
    for environment in ENVIRONMENTS:
        main = (REPO_ROOT / "infra" / environment / "main.tf").read_text()
        assert f'bucket      = "ithildin-runtime-{environment}"' in main
        assert bucket(environment) in _text(environment)
        for other in ENVIRONMENTS:
            if other != environment:
                assert bucket(other) not in _text(environment)


def test_the_first_start_record_is_entry_1_as_the_journal_names_it() -> None:
    from ithildinruntime.core.keys import journal_entry_key

    assert journal_entry_key("paper1", 1) == "journal/paper1/000000000001.json"


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_an_account_id_in_a_file_fails_it(environment: str) -> None:
    text = _text(environment).replace(
        "arn:aws:iam::*:role/OrganizationAccountAccessRole",
        "arn:aws:iam::123456789012:role/OrganizationAccountAccessRole",
        1,
    )
    assert text != _text(environment)
    assert any("12-digit" in each for each in problems(environment, text))


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_a_policy_past_its_size_fails(environment: str) -> None:
    policy = json.loads(_text(environment))
    statement = _statement(policy, "RefuseBucketSettingsChanges")
    statement["Resource"] = [
        statement["Resource"],
        *(f"{bucket(environment)}-{i:04d}" for i in range(140)),
    ]
    assert any("characters, over" in each for each in problems(environment, json.dumps(policy)))


# -- each mutant fails the cases ----------------------------------------------------------


def _statement(policy: dict[str, Any], sid: str) -> dict[str, Any]:
    return next(s for s in policy["Statement"] if s["Sid"] == sid)


Mutant = Callable[[dict[str, Any], str], None]


def _drop(sid: str) -> Mutant:
    def mutate(policy: dict[str, Any], environment: str) -> None:
        policy["Statement"] = [s for s in policy["Statement"] if s["Sid"] != sid]

    return mutate


def _spare(sid: str, arn: str) -> Mutant:
    def mutate(policy: dict[str, Any], environment: str) -> None:
        keys = _statement(policy, sid)["Condition"]["ArnNotLike"]
        keys["aws:PrincipalArn"] = [
            *_listed(keys["aws:PrincipalArn"]),
            arn.replace("ENV", environment),
        ]

    return mutate


def _unspare(sid: str, ending: str) -> Mutant:
    def mutate(policy: dict[str, Any], environment: str) -> None:
        keys = _statement(policy, sid)["Condition"]["ArnNotLike"]
        kept = [
            a
            for a in _listed(keys["aws:PrincipalArn"])
            if not a.endswith(ending.replace("ENV", environment))
        ]
        keys["aws:PrincipalArn"] = kept

    return mutate


def _drop_action(sid: str, action: str) -> Mutant:
    def mutate(policy: dict[str, Any], environment: str) -> None:
        statement = _statement(policy, sid)
        statement["Action"] = [a for a in _listed(statement["Action"]) if a != action]

    return mutate


def _add_action(sid: str, action: str) -> Mutant:
    def mutate(policy: dict[str, Any], environment: str) -> None:
        statement = _statement(policy, sid)
        statement["Action"] = [*_listed(statement["Action"]), action]

    return mutate


def _set_resource(sid: str, resource: str | list[str]) -> Mutant:
    def mutate(policy: dict[str, Any], environment: str) -> None:
        resources = [resource] if isinstance(resource, str) else resource
        _statement(policy, sid)["Resource"] = [r.replace("ENV", environment) for r in resources]

    return mutate


def _drop_resource(sid: str, suffix: str) -> Mutant:
    def mutate(policy: dict[str, Any], environment: str) -> None:
        statement = _statement(policy, sid)
        statement["Resource"] = [
            r for r in _listed(statement["Resource"]) if not r.endswith(suffix)
        ]

    return mutate


def _other_bucket(policy: dict[str, Any], environment: str) -> None:
    other = next(e for e in ENVIRONMENTS if e != environment)
    for statement in policy["Statement"]:
        statement["Resource"] = [
            r.replace(bucket(environment), bucket(other)) for r in _listed(statement["Resource"])
        ]


def _condition_on(policy: dict[str, Any], environment: str) -> None:
    _statement(policy, "RefuseJournalWrites")["Condition"]["Null"] = {"s3:if-none-match": "true"}


def _not_action(policy: dict[str, Any], environment: str) -> None:
    statement = _statement(policy, "RefuseObjectDeletes")
    statement["NotAction"] = statement.pop("Action")


MUTANTS: dict[str, Mutant] = {
    **{f"drop {sid}": _drop(sid) for sid in cases("paper")},
    "a version delete left out": _drop_action("RefuseObjectDeletes", "s3:DeleteObjectVersion"),
    "a plain delete left out": _drop_action("RefuseObjectDeletes", "s3:DeleteObject"),
    "the deletes narrowed to the journal": _set_resource(
        "RefuseObjectDeletes", "arn:aws:s3:::ithildin-runtime-ENV/journal/*"
    ),
    "the deletes spared the rollback's credential": _spare(
        "RefuseObjectDeletes", "arn:aws:iam::*:role/ithildin-ENV-vm-change"
    ),
    "the deletes spared the apply role": _spare(
        "RefuseObjectDeletes", "arn:aws:iam::*:role/ithildin-ENV-apply"
    ),
    "the deletes refused to the owner": _unspare(
        "RefuseObjectDeletes", "OrganizationAccountAccessRole"
    ),
    "the journal's write spared the data worker": _spare(
        "RefuseJournalWrites", "arn:aws:iam::*:role/ithildin-ENV-data"
    ),
    "the journal's write spared every role of the environment": _spare(
        "RefuseJournalWrites", "arn:aws:iam::*:role/ithildin-ENV-*"
    ),
    "the journal's write refused to execution": _unspare(
        "RefuseJournalWrites", "ithildin-ENV-execution"
    ),
    "the journal's write refused to monitoring": _unspare(
        "RefuseJournalWrites", "ithildin-ENV-monitoring"
    ),
    "the journal's write refused to the supervisor": _unspare(
        "RefuseJournalWrites", "ithildin-ENV-supervisor"
    ),
    "the journal's write refused to the rollback's credential": _unspare(
        "RefuseJournalWrites", "-apply"
    ),
    "the journal's write refused to the VM change role": _unspare(
        "RefuseJournalWrites", "-vm-change"
    ),
    "the journal's write widened to every key": _set_resource(
        "RefuseJournalWrites", "arn:aws:s3:::ithildin-runtime-ENV/*"
    ),
    "the first start's record spared execution": _spare(
        "RefuseFirstStartRecordWrites", "arn:aws:iam::*:role/ithildin-ENV-execution"
    ),
    "the first start's record widened to every entry": _set_resource(
        "RefuseFirstStartRecordWrites", "arn:aws:s3:::ithildin-runtime-ENV/journal/*"
    ),
    "the first start's record narrowed to one account": _set_resource(
        "RefuseFirstStartRecordWrites",
        "arn:aws:s3:::ithildin-runtime-ENV/journal/ENV1/000000000001.json",
    ),
    "an override's write left out": _drop_resource("RefuseControlWrites", "/overrides/*"),
    "a release blob's write left out": _drop_resource("RefuseControlWrites", "/releases/*"),
    "the caps' write left out": _drop_resource("RefuseControlWrites", "/caps.json"),
    "the controls' write spared execution": _spare(
        "RefuseControlWrites", "arn:aws:iam::*:role/ithildin-ENV-execution"
    ),
    "the planted lifecycle rule let through": _drop_action(
        "RefuseBucketSettingsChanges", "s3:PutLifecycleConfiguration"
    ),
    "the bucket's policy rewrite let through": _drop_action(
        "RefuseBucketSettingsChanges", "s3:PutBucketPolicy"
    ),
    "the bucket's deletion let through": _drop_action(
        "RefuseBucketSettingsChanges", "s3:DeleteBucket"
    ),
    "the bucket's creation again let through": _drop_action(
        "RefuseBucketSettingsChanges", "s3:CreateBucket"
    ),
    "the settings' refusal spared the apply role": _spare(
        "RefuseBucketSettingsChanges", "arn:aws:iam::*:role/ithildin-ENV-apply"
    ),
    "the settings widened to every bucket write": _add_action(
        "RefuseBucketSettingsChanges", "s3:PutBucket*"
    ),
    "the deletes widened to every S3 delete": _add_action("RefuseObjectDeletes", "s3:Delete*"),
    "the journal's write widened to every S3 write": _add_action("RefuseJournalWrites", "s3:Put*"),
    "a bucket widened by a trailing wildcard": _set_resource(
        "RefuseBucketSettingsChanges", "arn:aws:s3:::ithildin-runtime-ENV*"
    ),
    "the deletes' bucket widened by a trailing wildcard": _set_resource(
        "RefuseObjectDeletes", "arn:aws:s3:::ithildin-runtime-ENV*/*"
    ),
    "another environment's bucket named": _other_bucket,
    "a condition on a key the evaluator does not judge": _condition_on,
    "a NotAction statement": _not_action,
}


def _owner_widened(policy: dict[str, Any], environment: str) -> None:
    _statement(policy, "RefuseControlWrites")["Condition"]["ArnNotLike"]["aws:PrincipalArn"] = (
        "arn:aws:iam::*:role/Organization*"
    )


MUTANTS["the owner's exemption widened by a trailing wildcard"] = _owner_widened


@pytest.mark.parametrize(
    ("mutant", "environment"), [(m, e) for m in sorted(MUTANTS) for e in ENVIRONMENTS]
)
def test_each_mutant_fails_the_cases(mutant: str, environment: str) -> None:
    policy = json.loads(_text(environment))
    before = copy.deepcopy(policy)
    MUTANTS[mutant](policy, environment)
    if policy == before:
        # The rollback's credential is the apply role on shadow and the VM change role on
        # paper, so each of those two mutants changes one environment's file alone.
        assert mutant in {
            "the journal's write refused to the rollback's credential",
            "the journal's write refused to the VM change role",
        }, "the mutant changed nothing"
        return
    assert problems(environment, json.dumps(policy, indent=2)) != []
