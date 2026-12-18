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
    assert found == "adds or widens a lifecycle rule that expires or moves data"


def test_a_widened_lifecycle_rule_is_named() -> None:
    wider = {**HEARTBEATS, "filter": [{"prefix": ""}]}
    found = check.narrowing(
        _change("aws_s3_bucket_lifecycle_configuration", _lifecycle(HEARTBEATS), _lifecycle(wider))
    )
    assert found is not None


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
    assert check.narrowing(_policy_change(after)) == "removes or narrows a Deny"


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
    assert found in {"removes or narrows a Deny", "adds or widens an Allow"}


def test_a_deny_that_selects_fewer_principals_is_named() -> None:
    # ArnLike selects whom the Deny refuses, so a shorter list refuses fewer.
    before = copy.deepcopy(_statements())
    before[1]["Condition"] = {"ArnLike": {"aws:PrincipalArn": [RUNTIME, DRIFT]}}
    after = copy.deepcopy(before)
    after[1]["Condition"] = {"ArnLike": {"aws:PrincipalArn": [RUNTIME]}}
    assert check.narrowing(_policy_change(after, before)) == "removes or narrows a Deny"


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
    assert found == "adds or widens a Deny that can refuse a kill switch's pull or clear"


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
    assert check.narrowing(_policy_change([*_statements(), deny])) is not None


# Row 7: an overwrite of a recorded object, or a replace of the bucket.


@pytest.mark.parametrize("actions", [["create"], ["update"], ["delete"], ["delete", "create"]])
def test_an_object_write_is_named(actions) -> None:
    before = None if actions == ["create"] else {"bucket": "b", "key": "journal/x"}
    after = None if actions == ["delete"] else {"bucket": "b", "key": "journal/x"}
    assert check.narrowing(_change("aws_s3_object", before, after, actions)) is not None


@pytest.mark.parametrize("actions", [["delete", "create"], ["create", "delete"], ["delete"]])
def test_a_replace_or_delete_of_the_bucket_is_named(actions) -> None:
    after = None if actions == ["delete"] else {"bucket": "b"}
    found = check.narrowing(_change("aws_s3_bucket", {"bucket": "b"}, after, actions))
    assert found in {"replaces it", "deletes the bucket"}


@pytest.mark.parametrize("kind", ["awscc_s3_bucket", "aws_s3_bucket_replication_configuration"])
def test_a_type_the_check_cannot_compare_is_named(kind) -> None:
    assert check.narrowing(_change(kind, {"a": 1}, {"a": 1})) is not None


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
    assert found == "adds or widens a Deny that can refuse a kill switch's pull or clear"


def test_a_deny_widened_away_from_accounts_is_not_named() -> None:
    # ArnLike selects whom the Deny refuses, so a longer list refuses more, and only on
    # the journal and runs.
    after = copy.deepcopy(_statements())
    after[1]["Condition"]["ArnLike"]["aws:PrincipalArn"].append(DRIFT)
    assert check.narrowing(_policy_change(after)) is None


def test_a_switch_deny_put_back_is_named() -> None:
    # The plan does not say who pulls or clears a kill switch, so the owner reads it.
    before = [s for s in _statements() if s["Sid"] != "RefuseSwitchDeletes"]
    assert check.narrowing(_policy_change(_statements(), before)) is not None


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
    assert check.narrowing(_policy_change(after)) is not None


def test_a_reader_let_out_of_a_deny_alone_is_named() -> None:
    after = copy.deepcopy(_statements())
    after[0]["Condition"]["StringNotLike"]["aws:PrincipalArn"].append(DRIFT)
    assert check.narrowing(_policy_change(after)) == "removes or narrows a Deny"


def test_an_added_allow_alone_is_named() -> None:
    allow = {
        "Sid": "PaperRead",
        "Effect": "Allow",
        "Principal": {"AWS": [PAPER]},
        "Action": "s3:GetObject",
        "Resource": [f"{BUCKET}/release/pin.json"],
    }
    assert check.narrowing(_policy_change([*_statements(), allow])) == "adds or widens an Allow"


# What the check cannot read.


@pytest.mark.parametrize("policy", [None, "not json", json.dumps({"Statement": "x"})])
def test_a_policy_the_check_cannot_read_is_named(policy) -> None:
    change = _change(
        "aws_s3_bucket_policy",
        _policy(_statements()),
        {"bucket": "ithildin-runtime-shadow", "policy": policy},
    )
    assert check.narrowing(change) is not None


def test_a_statement_with_no_sid_is_named() -> None:
    after = copy.deepcopy(_statements())
    del after[2]["Sid"]
    assert check.narrowing(_policy_change(after)) is not None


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
    "kind",
    [
        "aws_s3_bucket_server_side_encryption_configuration",
        "aws_s3_bucket_object_lock_configuration",
    ],
)
def test_any_change_of_encryption_or_object_lock_is_named(kind) -> None:
    assert check.narrowing(_change(kind, {"rule": [1]}, {"rule": [2]})) is not None
