"""The store check names each refused change that removes or narrows a protection.

One test or more for each row of #816's table, comparing a change's `before`, which stands for
what AWS holds now, with its `after`.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).parents[1] / "infra" / "ci" / "store_protections.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("store_protections", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("store_protections", module)
    spec.loader.exec_module(module)
    return module


check = _load()
BUCKET = "arn:aws:s3:::ithildin-runtime-shadow"
OWNER = "arn:aws:iam::111111111111:role/owner"
RUNTIME = "arn:aws:iam::111111111111:role/runtime"
DRIFT = "arn:aws:iam::111111111111:role/drift"
PAPER = "arn:aws:iam::222222222222:role/paper"


def _change(kind: str, before, after, actions=("update",), **detail) -> dict:
    return {
        "address": f"module.bucket.{kind}.this",
        "type": kind,
        "change": {"actions": list(actions), "before": before, "after": after, **detail},
    }


def _statements() -> list[dict]:
    """A policy shaped like `infra/modules/bucket`'s."""
    return [
        {
            "Sid": "RefuseUnlistedPrincipals",
            "Effect": "Deny",
            "Principal": "*",
            "Action": "s3:*",
            "Resource": [BUCKET, f"{BUCKET}/*"],
            "Condition": {"StringNotLike": {"aws:PrincipalArn": [OWNER, RUNTIME]}},
        },
        {
            "Sid": "RefuseRuntimeDeletes",
            "Effect": "Deny",
            "Principal": "*",
            "Action": ["s3:DeleteObject", "s3:DeleteObjectVersion"],
            "Resource": [f"{BUCKET}/journal/*", f"{BUCKET}/runs/*"],
            "Condition": {"ArnLike": {"aws:PrincipalArn": [RUNTIME]}},
        },
        {
            "Sid": "RefuseSwitchDeletes",
            "Effect": "Deny",
            "Principal": "*",
            "Action": ["s3:DeleteObject", "s3:DeleteObjectVersion"],
            "Resource": [f"{BUCKET}/accounts/*/switch.json"],
            "Condition": {"StringNotLike": {"aws:PrincipalArn": [OWNER]}},
        },
    ]


def _policy(statements: list[dict]) -> dict:
    return {
        "bucket": "ithildin-runtime-shadow",
        "policy": json.dumps({"Version": "2012-10-17", "Statement": statements}),
    }


def _policy_change(after: list[dict], before: list[dict] | None = None) -> dict:
    return _change("aws_s3_bucket_policy", _policy(before or _statements()), _policy(after))


def _lifecycle(*rules: dict) -> dict:
    return {"bucket": "ithildin-runtime-shadow", "rule": list(rules)}


HEARTBEATS = {
    "id": "heartbeats",
    "status": "Enabled",
    "filter": [{"prefix": "heartbeats/"}],
    "expiration": [{"days": 7}],
    "noncurrent_version_expiration": [],
    "transition": [],
    "noncurrent_version_transition": [],
    "abort_incomplete_multipart_upload": [],
}
ABORT = {
    **HEARTBEATS,
    "id": "abort",
    "filter": [{"prefix": ""}],
    "expiration": [],
    "abort_incomplete_multipart_upload": [{"days_after_initiation": 1}],
}


# Row 1: a lifecycle rule that expires recorded data.


@pytest.mark.parametrize(
    "key, value",
    [
        ("expiration", [{"days": 30}]),
        ("noncurrent_version_expiration", [{"noncurrent_days": 30}]),
        ("transition", [{"days": 30, "storage_class": "GLACIER"}]),
        ("noncurrent_version_transition", [{"noncurrent_days": 1, "storage_class": "GLACIER"}]),
    ],
)
def test_a_lifecycle_rule_that_expires_or_moves_journal_versions_is_named(key, value) -> None:
    journal = {
        **ABORT,
        "id": "journal",
        "filter": [{"prefix": "journal/"}],
        "abort_incomplete_multipart_upload": [],
        key: value,
    }
    found = check.narrowing(
        _change(
            "aws_s3_bucket_lifecycle_configuration", _lifecycle(ABORT), _lifecycle(ABORT, journal)
        )
    )
    assert found == "adds or changes a lifecycle rule that expires or moves data"


def test_a_widened_lifecycle_rule_is_named() -> None:
    wider = {**HEARTBEATS, "filter": [{"prefix": ""}]}
    found = check.narrowing(
        _change("aws_s3_bucket_lifecycle_configuration", _lifecycle(HEARTBEATS), _lifecycle(wider))
    )
    assert found == "adds or changes a lifecycle rule that expires or moves data"


def test_an_added_rule_that_only_aborts_unfinished_uploads_is_not_named() -> None:
    change = _change("aws_s3_bucket_lifecycle_configuration", _lifecycle(), _lifecycle(ABORT))
    assert check.narrowing(change) is None


def test_a_disabled_expiring_rule_is_not_named() -> None:
    off = {**HEARTBEATS, "status": "Disabled", "filter": [{"prefix": "journal/"}]}
    change = _change("aws_s3_bucket_lifecycle_configuration", _lifecycle(), _lifecycle(off))
    assert check.narrowing(change) is None


# Row 2: a policy that drops or narrows a Deny.


def test_a_policy_that_drops_a_deny_is_named() -> None:
    after = [s for s in _statements() if s["Sid"] != "RefuseRuntimeDeletes"]
    assert check.narrowing(_policy_change(after)) == (
        "removes or narrows a Deny (RefuseRuntimeDeletes)"
    )


@pytest.mark.parametrize(
    "field, value",
    [
        ("Action", ["s3:DeleteObject"]),
        ("Resource", [f"{BUCKET}/journal/*"]),
        ("Condition", {"ArnLike": {"aws:PrincipalArn": [RUNTIME]}, "Bool": {"aws:x": "true"}}),
        ("Effect", "Allow"),
    ],
)
def test_a_policy_that_narrows_a_deny_is_named(field, value) -> None:
    after = copy.deepcopy(_statements())
    after[1][field] = value
    found = check.narrowing(_policy_change(after))
    assert found == ("removes or narrows a Deny (RefuseRuntimeDeletes)")


def test_a_deny_that_selects_fewer_principals_is_named() -> None:
    # ArnLike selects whom the Deny refuses, so a shorter list refuses fewer.
    before = copy.deepcopy(_statements())
    before[1]["Condition"] = {"ArnLike": {"aws:PrincipalArn": [RUNTIME, DRIFT]}}
    after = copy.deepcopy(before)
    after[1]["Condition"] = {"ArnLike": {"aws:PrincipalArn": [RUNTIME]}}
    assert check.narrowing(_policy_change(after, before)) == (
        "removes or narrows a Deny (RefuseRuntimeDeletes)"
    )


# Row 3: the notification's EventBridge turned off.


def test_eventbridge_turned_off_is_named() -> None:
    change = _change(
        "aws_s3_bucket_notification",
        {"bucket": "b", "eventbridge": True},
        {"bucket": "b", "eventbridge": False},
    )
    assert check.narrowing(change) == "stops S3's events reaching EventBridge"


# Row 4: the public access block and the ownership controls.


@pytest.mark.parametrize("field", check._BLOCKS)
def test_a_public_access_block_turned_off_is_named(field) -> None:
    on = {"bucket": "b", **{f: True for f in check._BLOCKS}}
    change = _change("aws_s3_bucket_public_access_block", on, {**on, field: False})
    assert check.narrowing(change) == "turns off a public access block"


def test_ownership_moved_from_bucket_owner_enforced_is_named() -> None:
    change = _change(
        "aws_s3_bucket_ownership_controls",
        {"bucket": "b", "rule": [{"object_ownership": "BucketOwnerEnforced"}]},
        {"bucket": "b", "rule": [{"object_ownership": "ObjectWriter"}]},
    )
    assert check.narrowing(change) == "lets others' grants read the store"


# Row 5: versioning suspended, or force_destroy set.


def test_versioning_suspended_is_named() -> None:
    change = _change(
        "aws_s3_bucket_versioning",
        {"bucket": "b", "versioning_configuration": [{"status": "Enabled", "mfa_delete": ""}]},
        {"bucket": "b", "versioning_configuration": [{"status": "Suspended", "mfa_delete": ""}]},
    )
    assert check.narrowing(change) == "suspends versioning"


def test_force_destroy_set_is_named() -> None:
    change = _change(
        "aws_s3_bucket",
        {"bucket": "b", "force_destroy": False, "object_lock_enabled": True},
        {"bucket": "b", "force_destroy": True, "object_lock_enabled": True},
    )
    assert check.narrowing(change) == "lets a destroy delete every object"


@pytest.mark.parametrize("field", ["policy", "versioning", "lifecycle_rule", "acl"])
def test_a_bucket_attribute_the_check_does_not_compare_is_named(field) -> None:
    # The provider's bucket still carries these beside the resources that manage them.
    change = _change("aws_s3_bucket", {"bucket": "b", field: "x"}, {"bucket": "b", field: "y"})
    assert check.narrowing(change) == check.OTHER


def test_a_change_of_the_bucket_s_tags_alone_is_not_named() -> None:
    change = _change(
        "aws_s3_bucket",
        {"bucket": "b", "force_destroy": False, "tags": {}, "tags_all": {}},
        {"bucket": "b", "force_destroy": False, "tags": {"a": "1"}, "tags_all": {"a": "1"}},
    )
    assert check.narrowing(change) is None


# Row 6: a new Deny on the kill switch.


@pytest.mark.parametrize(
    "action, resource",
    [
        ("s3:PutObject", f"{BUCKET}/accounts/*/switch.json"),
        ("s3:*", f"{BUCKET}/accounts/*"),
        ("s3:Put*", f"{BUCKET}/*"),
        ("s3:DeleteObject", "*"),
    ],
)
def test_a_new_deny_that_can_refuse_the_kill_switch_is_named(action, resource) -> None:
    deny = {
        "Sid": "RefuseSwitchWrites",
        "Effect": "Deny",
        "Principal": "*",
        "Action": action,
        "Resource": resource,
        "Condition": {"StringNotLike": {"aws:PrincipalArn": [OWNER]}},
    }
    found = check.narrowing(_policy_change([*_statements(), deny]))
    assert found == (
        "adds or widens a Deny that can refuse a kill switch's pull or clear (RefuseSwitchWrites)"
    )


def test_a_new_deny_elsewhere_than_accounts_is_not_named() -> None:
    deny = {
        "Sid": "RefuseRunsWrites",
        "Effect": "Deny",
        "Principal": "*",
        "Action": "s3:PutObject",
        "Resource": f"{BUCKET}/runs/*",
    }
    assert check.narrowing(_policy_change([*_statements(), deny])) is None


def test_a_new_deny_of_reads_under_accounts_is_not_named() -> None:
    deny = {
        "Sid": "RefuseSwitchReads",
        "Effect": "Deny",
        "Principal": "*",
        "Action": "s3:GetObject",
        "Resource": f"{BUCKET}/accounts/*",
    }
    assert check.narrowing(_policy_change([*_statements(), deny])) is None


def test_a_new_deny_by_not_action_that_leaves_writes_in_is_named() -> None:
    deny = {
        "Sid": "RefuseAllButReads",
        "Effect": "Deny",
        "Principal": "*",
        "NotAction": "s3:GetObject",
        "Resource": f"{BUCKET}/*",
    }
    assert check.narrowing(_policy_change([*_statements(), deny])) == (
        "adds or widens a Deny that can refuse a kill switch's pull or clear (RefuseAllButReads)"
    )


# Row 7: an overwrite of a recorded object, or a replace of the bucket.


@pytest.mark.parametrize("actions", [["create"], ["update"], ["delete"], ["delete", "create"]])
def test_an_object_write_is_named(actions) -> None:
    before = None if actions == ["create"] else {"bucket": "b", "key": "journal/x"}
    after = None if actions == ["delete"] else {"bucket": "b", "key": "journal/x"}
    found = check.narrowing(_change("aws_s3_object", before, after, actions))
    assert found == "is a kind of change the check cannot compare"


@pytest.mark.parametrize(
    "actions, words",
    [
        (["delete", "create"], "replaces it"),
        (["create", "delete"], "replaces it"),
        (["delete"], "deletes the bucket"),
    ],
)
def test_a_replace_or_delete_of_the_bucket_is_named(actions, words) -> None:
    after = None if actions == ["delete"] else {"bucket": "b"}
    assert check.narrowing(_change("aws_s3_bucket", {"bucket": "b"}, after, actions)) == words


@pytest.mark.parametrize("kind", ["awscc_s3_bucket", "aws_s3_bucket_replication_configuration"])
def test_a_type_the_check_cannot_compare_is_named(kind) -> None:
    found = check.narrowing(_change(kind, {"a": 1}, {"a": 1}))
    assert found == "is a kind of change the check cannot compare"


def test_a_create_of_a_setting_is_named() -> None:
    # AWS may already hold a setting the state does not, and the create replaces it.
    change = _change("aws_s3_bucket_policy", None, _policy(_statements()), ["create"])
    assert check.narrowing(change) == check.CREATED


# Row 9: a detached setting brought back whose code value weakens what AWS holds.


def test_an_import_that_weakens_what_aws_holds_is_named() -> None:
    change = _change(
        "aws_s3_bucket_versioning",
        {"bucket": "b", "versioning_configuration": [{"status": "Enabled"}]},
        {"bucket": "b", "versioning_configuration": [{"status": "Suspended"}]},
        importing={"id": "b"},
    )
    assert check.narrowing(change) == "suspends versioning"


# Row 10: a hand change put back.


@pytest.mark.parametrize(
    "kind, weak, strong",
    [
        (
            "aws_s3_bucket_versioning",
            {"bucket": "b", "versioning_configuration": [{"status": "Suspended"}]},
            {"bucket": "b", "versioning_configuration": [{"status": "Enabled"}]},
        ),
        (
            "aws_s3_bucket_public_access_block",
            {"bucket": "b", "block_public_acls": False},
            {"bucket": "b", "block_public_acls": True},
        ),
        (
            "aws_s3_bucket_notification",
            {"bucket": "b", "eventbridge": False},
            {"bucket": "b", "eventbridge": True},
        ),
        (
            "aws_s3_bucket_ownership_controls",
            {"bucket": "b", "rule": [{"object_ownership": "ObjectWriter"}]},
            {"bucket": "b", "rule": [{"object_ownership": "BucketOwnerEnforced"}]},
        ),
        (
            "aws_s3_bucket",
            {"bucket": "b", "force_destroy": True},
            {"bucket": "b", "force_destroy": False},
        ),
    ],
)
def test_a_hand_change_put_back_is_not_named(kind, weak, strong) -> None:
    assert check.narrowing(_change(kind, weak, strong)) is None


def test_a_deny_put_back_away_from_accounts_is_not_named() -> None:
    before = [s for s in _statements() if s["Sid"] != "RefuseRuntimeDeletes"]
    assert check.narrowing(_policy_change(_statements(), before)) is None


def test_a_reader_taken_back_out_of_a_deny_that_reaches_accounts_is_named() -> None:
    # The Deny refuses every call under accounts/ to whoever it does not exempt, and the plan
    # does not say whether the reader taken out pulls a kill switch, so the owner reads it.
    before = copy.deepcopy(_statements())
    before[0]["Condition"]["StringNotLike"]["aws:PrincipalArn"].append(DRIFT)
    found = check.narrowing(_policy_change(_statements(), before))
    assert found == (
        "adds or widens a Deny that can refuse a kill switch's pull or clear"
        " (RefuseUnlistedPrincipals)"
    )


def test_a_deny_widened_away_from_accounts_is_not_named() -> None:
    # ArnLike selects whom the Deny refuses, so a longer list refuses more, and only on
    # the journal and runs.
    after = copy.deepcopy(_statements())
    after[1]["Condition"]["ArnLike"]["aws:PrincipalArn"].append(DRIFT)
    assert check.narrowing(_policy_change(after)) is None


def test_a_switch_deny_put_back_is_named() -> None:
    # The plan does not say who pulls or clears a kill switch, so the owner reads it.
    before = [s for s in _statements() if s["Sid"] != "RefuseSwitchDeletes"]
    assert check.narrowing(_policy_change(_statements(), before)) == (
        "adds or widens a Deny that can refuse a kill switch's pull or clear (RefuseSwitchDeletes)"
    )


# Row 11: a faulty lifecycle rule removed.


def test_a_faulty_lifecycle_rule_removed_by_update_is_not_named() -> None:
    journal = {**HEARTBEATS, "id": "journal", "filter": [{"prefix": "journal/"}]}
    change = _change(
        "aws_s3_bucket_lifecycle_configuration",
        _lifecycle(HEARTBEATS, journal),
        _lifecycle(HEARTBEATS),
    )
    assert check.narrowing(change) is None


def test_a_faulty_lifecycle_configuration_deleted_is_not_named() -> None:
    change = _change(
        "aws_s3_bucket_lifecycle_configuration", _lifecycle(HEARTBEATS), None, ["delete"]
    )
    assert check.narrowing(change) is None


# Row 12: a read grant.


def test_a_read_grant_is_named() -> None:
    # As `cross_account_reads` writes one: the reader leaves the Deny and gains an Allow.
    after = copy.deepcopy(_statements())
    after[0]["Condition"]["StringNotLike"]["aws:PrincipalArn"].append(PAPER)
    after.append(
        {
            "Sid": "PaperRead",
            "Effect": "Allow",
            "Principal": {"AWS": [PAPER]},
            "Action": "s3:GetObject",
            "Resource": [f"{BUCKET}/release/pin.json"],
        }
    )
    assert check.narrowing(_policy_change(after)) == (
        "removes or narrows a Deny (RefuseUnlistedPrincipals)"
    )


def test_a_reader_let_out_of_a_deny_alone_is_named() -> None:
    after = copy.deepcopy(_statements())
    after[0]["Condition"]["StringNotLike"]["aws:PrincipalArn"].append(DRIFT)
    assert check.narrowing(_policy_change(after)) == (
        "removes or narrows a Deny (RefuseUnlistedPrincipals)"
    )


def test_an_added_allow_alone_is_named() -> None:
    allow = {
        "Sid": "PaperRead",
        "Effect": "Allow",
        "Principal": {"AWS": [PAPER]},
        "Action": "s3:GetObject",
        "Resource": [f"{BUCKET}/release/pin.json"],
    }
    assert check.narrowing(_policy_change([*_statements(), allow])) == (
        "adds or widens an Allow (PaperRead)"
    )


# What the check cannot read.


@pytest.mark.parametrize("policy", [None, "not json", json.dumps({"Statement": "x"})])
def test_a_policy_the_check_cannot_read_is_named(policy) -> None:
    change = _change(
        "aws_s3_bucket_policy",
        _policy(_statements()),
        {"bucket": "ithildin-runtime-shadow", "policy": policy},
    )
    assert check.narrowing(change) == "holds a policy the check cannot read"


def test_a_statement_with_no_sid_is_named() -> None:
    after = copy.deepcopy(_statements())
    del after[2]["Sid"]
    assert check.narrowing(_policy_change(after)) == "holds a policy statement with no Sid"


def test_a_value_the_plan_does_not_know_yet_is_named() -> None:
    change = _change(
        "aws_s3_bucket_policy",
        _policy(_statements()),
        {"bucket": "b"},
        after_unknown={"policy": True},
    )
    assert check.narrowing(change) == check.UNKNOWN


def test_an_unchanged_policy_is_not_named() -> None:
    assert check.narrowing(_policy_change(_statements())) is None


@pytest.mark.parametrize(
    "kind, words",
    [
        ("aws_s3_bucket_server_side_encryption_configuration", "changes encryption"),
        ("aws_s3_bucket_object_lock_configuration", "changes Object Lock"),
    ],
)
def test_any_change_of_encryption_or_object_lock_is_named(kind, words) -> None:
    assert check.narrowing(_change(kind, {"rule": [1]}, {"rule": [2]})) == words


# Round 1 of PR #818's review: what each comparison reads, one test for each way it can fail.

SWITCH_WORDS = "adds or widens a Deny that can refuse a kill switch's pull or clear"


@pytest.mark.parametrize(
    "action, resource",
    [
        ("s3:DeleteObject", f"{BUCKET}/accounts/schwab/switch.json"),
        ("s3:PutObject", f"{BUCKET}/accounts/schwab/*"),
        ("s3:PutObject", f"{BUCKET}/accounts"),
        ("s3:PutObject", f"{BUCKET}/acc*"),
        ("S3:PUTOBJECT", f"{BUCKET}/accounts/*"),
        ("s3:?utObject", f"{BUCKET}/accounts/*"),
    ],
)
def test_a_new_deny_on_one_account_s_switch_is_named(action, resource) -> None:
    deny = {"Sid": "RefuseOne", "Effect": "Deny", "Principal": "*"}
    deny |= {"Action": action, "Resource": resource}
    found = check.narrowing(_policy_change([*_statements(), deny]))
    assert found == f"{SWITCH_WORDS} (RefuseOne)"


def test_a_new_deny_on_a_key_that_only_looks_like_accounts_is_not_named() -> None:
    # S3 matches a key case by case, so `Accounts/` is not where a kill switch lives.
    deny = {"Sid": "RefuseOther", "Effect": "Deny", "Principal": "*"}
    deny |= {"Action": "s3:PutObject", "Resource": f"{BUCKET}/Accounts/*"}
    assert check.narrowing(_policy_change([*_statements(), deny])) is None


@pytest.mark.parametrize(
    "resource",
    [f"{BUCKET}/Journal/*", f"{BUCKET}/journa?/*", f"{BUCKET}/[j]ournal/*", f"{BUCKET}/jour*"],
)
def test_a_deny_whose_resource_the_check_cannot_show_covers_the_old_one_is_named(
    resource,
) -> None:
    # A pattern is never matched against a pattern, and an S3 key keeps its case.
    after = copy.deepcopy(_statements())
    after[1]["Resource"] = [resource, f"{BUCKET}/runs/*"]
    # `jour*` covers the old resource, and the check cannot show it misses `accounts/`.
    words = SWITCH_WORDS if resource.endswith("jour*") else "removes or narrows a Deny"
    assert check.narrowing(_policy_change(after)) == f"{words} (RefuseRuntimeDeletes)"


def test_a_deny_widened_to_the_whole_bucket_is_named_for_the_kill_switch() -> None:
    after = copy.deepcopy(_statements())
    after[1]["Resource"] = f"{BUCKET}/*"
    found = check.narrowing(_policy_change(after))
    assert found == f"{SWITCH_WORDS} (RefuseRuntimeDeletes)"


def test_a_deny_widened_to_more_calls_away_from_accounts_is_not_named() -> None:
    after = copy.deepcopy(_statements())
    after[1]["Action"] = "s3:Delete*"
    assert check.narrowing(_policy_change(after)) is None


def test_a_deny_s_call_names_in_another_case_are_not_named() -> None:
    # IAM matches a call name without regard to case.
    after = copy.deepcopy(_statements())
    after[1]["Action"] = ["S3:DELETEOBJECT", "s3:deleteobjectversion"]
    assert check.narrowing(_policy_change(after)) is None


def test_a_deny_reformatted_with_the_same_reach_is_not_named() -> None:
    after = copy.deepcopy(_statements())
    after[1]["Resource"] = list(reversed(after[1]["Resource"]))
    after[0]["Action"] = ["s3:*"]
    assert check.narrowing(_policy_change(after)) is None


@pytest.mark.parametrize(
    "principal", [{"AWS": [RUNTIME]}, {"AWS": "*"}, "arn:aws:iam::111111111111:root"]
)
def test_a_deny_whose_principal_changes_is_named(principal) -> None:
    after = copy.deepcopy(_statements())
    after[1]["Principal"] = principal
    found = check.narrowing(_policy_change(after))
    assert found == ("removes or narrows a Deny (RefuseRuntimeDeletes)")


def _not_action_deny(excluded: list[str]) -> dict:
    return {
        "Sid": "RefuseAllButReads",
        "Effect": "Deny",
        "Principal": "*",
        "NotAction": excluded,
        "Resource": f"{BUCKET}/journal/*",
    }


def test_a_not_action_deny_that_leaves_out_more_calls_is_named() -> None:
    before = [*_statements(), _not_action_deny(["s3:GetObject"])]
    after = [*_statements(), _not_action_deny(["s3:GetObject", "s3:DeleteObject"])]
    found = check.narrowing(_policy_change(after, before))
    assert found == "removes or narrows a Deny (RefuseAllButReads)"


def test_a_not_action_deny_that_leaves_out_fewer_calls_is_not_named() -> None:
    before = [*_statements(), _not_action_deny(["s3:GetObject", "s3:ListBucket"])]
    after = [*_statements(), _not_action_deny(["s3:GetObject"])]
    assert check.narrowing(_policy_change(after, before)) is None


def test_a_deny_moved_from_action_to_not_action_is_named() -> None:
    after = copy.deepcopy(_statements())
    del after[1]["Action"]
    after[1]["NotAction"] = "s3:GetObject"
    found = check.narrowing(_policy_change(after))
    assert found == ("removes or narrows a Deny (RefuseRuntimeDeletes)")


@pytest.mark.parametrize(
    "condition",
    [
        {"ArnLikeIfExists": {"aws:PrincipalArn": [RUNTIME]}},
        {"ArnLike": {"aws:SourceArn": [RUNTIME]}},
        {"ArnLike": {"aws:PrincipalArn": [RUNTIME], "aws:SourceArn": [RUNTIME]}},
        {"ArnLike": "x"},
    ],
)
def test_a_deny_whose_condition_the_check_cannot_compare_is_named(condition) -> None:
    after = copy.deepcopy(_statements())
    after[1]["Condition"] = condition
    found = check.narrowing(_policy_change(after))
    assert found == ("removes or narrows a Deny (RefuseRuntimeDeletes)")


@pytest.mark.parametrize("operator", ["ArnLikeIfExists", "ForAnyValue:ArnLike"])
def test_a_longer_list_under_an_operator_the_check_does_not_know_is_named(operator) -> None:
    before = copy.deepcopy(_statements())
    before[1]["Condition"] = {operator: {"aws:PrincipalArn": [RUNTIME]}}
    after = copy.deepcopy(before)
    after[1]["Condition"] = {operator: {"aws:PrincipalArn": [RUNTIME, DRIFT]}}
    found = check.narrowing(_policy_change(after, before))
    assert found == ("removes or narrows a Deny (RefuseRuntimeDeletes)")


def test_a_longer_list_under_another_condition_key_is_named() -> None:
    before = copy.deepcopy(_statements())
    before[1]["Condition"] = {"ArnLike": {"aws:SourceArn": [RUNTIME]}}
    after = copy.deepcopy(before)
    after[1]["Condition"] = {"ArnLike": {"aws:SourceArn": [RUNTIME, DRIFT]}}
    found = check.narrowing(_policy_change(after, before))
    assert found == ("removes or narrows a Deny (RefuseRuntimeDeletes)")


def test_a_deny_given_a_not_principal_is_named() -> None:
    after = copy.deepcopy(_statements())
    del after[1]["Principal"]
    after[1]["NotPrincipal"] = {"AWS": [OWNER]}
    found = check.narrowing(_policy_change(after))
    assert found == ("removes or narrows a Deny (RefuseRuntimeDeletes)")


@pytest.mark.parametrize(
    "field, value",
    [("Action", ["s3:GetObject", "s3:PutObject"]), ("Resource", f"{BUCKET}/*")],
)
def test_an_allow_widened_in_place_is_named(field, value) -> None:
    allow = {
        "Sid": "PaperRead",
        "Effect": "Allow",
        "Principal": {"AWS": [PAPER]},
        "Action": "s3:GetObject",
        "Resource": [f"{BUCKET}/release/pin.json"],
    }
    before = [*_statements(), allow]
    after = [*_statements(), {**allow, field: value}]
    found = check.narrowing(_policy_change(after, before))
    assert found == "adds or widens an Allow (PaperRead)"


def test_an_allow_narrowed_in_place_is_not_named() -> None:
    allow = {
        "Sid": "PaperRead",
        "Effect": "Allow",
        "Principal": {"AWS": [PAPER]},
        "Action": ["s3:GetObject", "s3:GetObjectVersion"],
        "Resource": [f"{BUCKET}/release/pin.json"],
    }
    before = [*_statements(), allow]
    after = [*_statements(), {**allow, "Action": "s3:GetObject"}]
    assert check.narrowing(_policy_change(after, before)) is None


def test_two_statements_with_one_sid_are_named() -> None:
    after = [*_statements(), {**_statements()[2], "Action": "s3:PutObject"}]
    found = check.narrowing(_policy_change(after))
    assert found == "holds two policy statements with one Sid"


def test_a_statement_with_an_effect_the_check_does_not_know_is_named() -> None:
    after = [*_statements(), {**_statements()[2], "Sid": "Odd", "Effect": "Audit"}]
    found = check.narrowing(_policy_change(after))
    assert found == "holds a policy statement the check cannot read"


@pytest.mark.parametrize("after", [False, None, "missing"])
def test_a_public_access_block_or_eventbridge_left_unset_is_named(after) -> None:
    on = {"bucket": "b", **{f: True for f in check._BLOCKS}}
    off = {k: v for k, v in on.items() if k != "block_public_policy"}
    if after != "missing":
        off["block_public_policy"] = after
    blocks = _change("aws_s3_bucket_public_access_block", on, off)
    assert check.narrowing(blocks) == "turns off a public access block"
    events = {"bucket": "b"} if after == "missing" else {"bucket": "b", "eventbridge": after}
    change = _change("aws_s3_bucket_notification", {"bucket": "b", "eventbridge": True}, events)
    assert check.narrowing(change) == "stops S3's events reaching EventBridge"


def test_ownership_moved_to_bucket_owner_preferred_is_named() -> None:
    change = _change(
        "aws_s3_bucket_ownership_controls",
        {"bucket": "b", "rule": [{"object_ownership": "BucketOwnerEnforced"}]},
        {"bucket": "b", "rule": [{"object_ownership": "BucketOwnerPreferred"}]},
    )
    assert check.narrowing(change) == "lets others' grants read the store"


def test_mfa_delete_turned_off_is_named() -> None:
    change = _change(
        "aws_s3_bucket_versioning",
        {
            "bucket": "b",
            "versioning_configuration": [{"status": "Enabled", "mfa_delete": "Enabled"}],
        },
        {
            "bucket": "b",
            "versioning_configuration": [{"status": "Enabled", "mfa_delete": "Disabled"}],
        },
    )
    assert check.narrowing(change) == "turns off MFA delete"


def test_another_key_in_the_versioning_block_is_named() -> None:
    change = _change(
        "aws_s3_bucket_versioning",
        {"bucket": "b", "versioning_configuration": [{"status": "Enabled", "x": 1}]},
        {"bucket": "b", "versioning_configuration": [{"status": "Enabled", "x": 2}]},
    )
    assert check.narrowing(change) == check.OTHER


@pytest.mark.parametrize(
    "kind, compared",
    [
        ("aws_s3_bucket_versioning", "versioning_configuration"),
        ("aws_s3_bucket_public_access_block", "block_public_acls"),
        ("aws_s3_bucket_ownership_controls", "rule"),
        ("aws_s3_bucket_notification", "eventbridge"),
        ("aws_s3_bucket_lifecycle_configuration", "rule"),
        ("aws_s3_bucket_policy", "policy"),
        ("aws_s3_bucket_server_side_encryption_configuration", "rule"),
        ("aws_s3_bucket_object_lock_configuration", "rule"),
    ],
)
def test_an_attribute_the_comparison_does_not_read_is_named(kind, compared) -> None:
    # Such as `expected_bucket_owner`, or a new attribute in a later provider.
    same = _policy(_statements())["policy"] if kind == "aws_s3_bucket_policy" else []
    before = {"bucket": "b", compared: same, "expected_bucket_owner": "1"}
    after = {"bucket": "b", compared: same, "expected_bucket_owner": "2"}
    found = check.narrowing(_change(kind, before, after))
    words = {
        "aws_s3_bucket_server_side_encryption_configuration": "changes encryption",
        "aws_s3_bucket_object_lock_configuration": "changes Object Lock",
    }
    assert found == words.get(kind, check.OTHER)


def test_a_bucket_output_aws_computes_is_not_named() -> None:
    before = {"bucket": "b", "force_destroy": False, "bucket_domain_name": "a", "region": "x"}
    after = {"bucket": "b", "force_destroy": False, "bucket_domain_name": "b", "region": "y"}
    assert check.narrowing(_change("aws_s3_bucket", before, after)) is None


def test_a_value_the_plan_does_not_know_yet_inside_a_list_is_named() -> None:
    change = _change(
        "aws_s3_bucket_versioning",
        {"bucket": "b", "versioning_configuration": [{"status": "Enabled"}]},
        {"bucket": "b", "versioning_configuration": [{}]},
        after_unknown={"versioning_configuration": [{"status": True}]},
    )
    assert check.narrowing(change) == check.UNKNOWN


def test_a_lifecycle_rule_that_is_not_a_block_is_named() -> None:
    change = _change(
        "aws_s3_bucket_lifecycle_configuration", _lifecycle(ABORT), _lifecycle(ABORT, "x")
    )
    assert check.narrowing(change) == "adds or changes a lifecycle rule that expires or moves data"


def test_lifecycle_rules_the_check_cannot_read_are_named() -> None:
    change = _change(
        "aws_s3_bucket_lifecycle_configuration",
        _lifecycle(ABORT),
        {"bucket": "ithildin-runtime-shadow", "rule": "x"},
    )
    assert check.narrowing(change) == check.OTHER


def test_a_lifecycle_rule_that_expires_sooner_is_named() -> None:
    sooner = {**HEARTBEATS, "expiration": [{"days": 1}]}
    change = _change(
        "aws_s3_bucket_lifecycle_configuration", _lifecycle(HEARTBEATS), _lifecycle(sooner)
    )
    assert check.narrowing(change) == "adds or changes a lifecycle rule that expires or moves data"


def test_a_deny_whose_new_resource_holds_a_wildcard_before_its_star_is_named() -> None:
    # `jo?*` may well cover `jo?rnal/*`, but the check compares a prefix only where it holds
    # no wildcard, so it cannot show it.
    before = copy.deepcopy(_statements())
    before[1]["Resource"] = f"{BUCKET}/jo?rnal/*"
    after = copy.deepcopy(before)
    after[1]["Resource"] = f"{BUCKET}/jo?*"
    found = check.narrowing(_policy_change(after, before))
    assert found == "removes or narrows a Deny (RefuseRuntimeDeletes)"
