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


@pytest.mark.parametrize("before", [False, None])
def test_force_destroy_set_is_named(before) -> None:
    change = _change(
        "aws_s3_bucket",
        {"bucket": "b", "force_destroy": before, "object_lock_enabled": True},
        {"bucket": "b", "force_destroy": True, "object_lock_enabled": True},
    )
    assert check.narrowing(change) == "lets a destroy delete every object"


@pytest.mark.parametrize("field", ["versioning", "lifecycle_rule", "acl"])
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


# What the check cannot read.


def test_a_value_the_plan_does_not_know_yet_is_named() -> None:
    change = _change(
        "aws_s3_bucket_policy",
        _policy(_statements()),
        {"bucket": "b"},
        after_unknown={"policy": True},
    )
    assert check.narrowing(change) == check.UNKNOWN


@pytest.mark.parametrize(
    "kind, words",
    [
        ("aws_s3_bucket_server_side_encryption_configuration", "changes encryption"),
        ("aws_s3_bucket_object_lock_configuration", "changes Object Lock"),
    ],
)
def test_any_change_of_encryption_or_object_lock_is_named(kind, words) -> None:
    assert check.narrowing(_change(kind, {"rule": [1]}, {"rule": [2]})) == words


# What each comparison reads, one test for each way it can fail.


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


# Rows 2, 6, 10 and 12: every change to the policy is named, with every statement that changed
# and any change outside them,
# because a policy's reach cannot be compared statement by statement without missing a way it
# narrows a protection.


def _words(*sids: str) -> str:
    return f"changes the policy's statements {', '.join(sids)}"


def test_a_policy_that_drops_a_deny_is_named() -> None:
    after = [s for s in _statements() if s["Sid"] != "RefuseRuntimeDeletes"]
    assert check.narrowing(_policy_change(after)) == _words("RefuseRuntimeDeletes")


@pytest.mark.parametrize(
    "field, value",
    [
        ("Action", ["s3:DeleteObject"]),
        ("Resource", [f"{BUCKET}/Journal/*"]),
        ("Condition", {"ArnLike": {"aws:PrincipalArn": [RUNTIME]}, "Bool": {"aws:x": "true"}}),
        ("Effect", "Allow"),
        ("Principal", {"AWS": [RUNTIME]}),
    ],
)
def test_a_policy_that_narrows_a_deny_is_named(field, value) -> None:
    after = copy.deepcopy(_statements())
    after[1][field] = value
    assert check.narrowing(_policy_change(after)) == _words("RefuseRuntimeDeletes")


@pytest.mark.parametrize(
    "resource",
    [f"{BUCKET}/accounts/*/switch.json", f"{BUCKET}/accounts/schwab/switch.json", "*"],
)
def test_a_new_deny_that_can_refuse_the_kill_switch_is_named(resource) -> None:
    deny = {"Sid": "RefuseSwitchWrites", "Effect": "Deny", "Principal": "*"}
    deny |= {"Action": "s3:PutObject", "Resource": resource}
    found = check.narrowing(_policy_change([*_statements(), deny]))
    assert found == _words("RefuseSwitchWrites")


def test_an_allow_turned_into_a_deny_under_one_sid_is_named() -> None:
    allow = {"Sid": "X", "Effect": "Allow", "Principal": "*", "Action": "s3:PutObject"}
    allow |= {"Resource": f"{BUCKET}/accounts/*"}
    found = check.narrowing(
        _policy_change([*_statements(), {**allow, "Effect": "Deny"}], [*_statements(), allow])
    )
    assert found == _words("X")


def test_a_deny_whose_resource_holds_a_policy_variable_is_named() -> None:
    deny = {"Sid": "V", "Effect": "Deny", "Principal": "*", "Action": "s3:PutObject"}
    deny |= {"Resource": BUCKET + "/${aws:PrincipalTag/k}"}
    assert check.narrowing(_policy_change([*_statements(), deny])) == _words("V")


def test_a_deny_put_back_is_named() -> None:
    # A repair too, because the plan does not say whom the Deny now refuses.
    before = [s for s in _statements() if s["Sid"] != "RefuseSwitchDeletes"]
    assert check.narrowing(_policy_change(_statements(), before)) == _words("RefuseSwitchDeletes")


def test_a_read_grant_names_every_statement_it_changes() -> None:
    # As `cross_account_reads` writes one: the reader leaves the Deny and gains an Allow, and an
    # Allow to another account rides along. Each is named, so none passes unseen.
    after = copy.deepcopy(_statements())
    after[0]["Condition"]["StringNotLike"]["aws:PrincipalArn"].append(PAPER)
    read = {"Effect": "Allow", "Action": "s3:GetObject", "Resource": [f"{BUCKET}/release/*"]}
    after.append({"Sid": "PaperRead", "Principal": {"AWS": [PAPER]}, **read})
    after.append({"Sid": "Other", "Principal": {"AWS": "999999999999"}, **read})
    found = check.narrowing(_policy_change(after))
    assert found == _words("Other", "PaperRead", "RefuseUnlistedPrincipals")


def test_a_policy_whose_statements_only_moved_is_named() -> None:
    after = list(reversed(_statements()))
    found = check.narrowing(_policy_change(after))
    assert found == "changes the order of the policy's statements"


def test_an_unchanged_policy_is_not_named() -> None:
    assert check.narrowing(_policy_change(_statements())) is None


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
    found = check.narrowing(_policy_change(after))
    assert found == "changes the policy, which holds a statement with no Sid"


def test_two_statements_with_one_sid_are_named() -> None:
    after = [*_statements(), {**_statements()[2], "Action": "s3:PutObject"}]
    found = check.narrowing(_policy_change(after))
    assert found == "changes the policy, which holds two statements with one Sid"


def _document_change(before: dict, after: dict) -> dict:
    return _change(
        "aws_s3_bucket_policy",
        {"bucket": "b", "policy": json.dumps(before)},
        {"bucket": "b", "policy": json.dumps(after)},
    )


OUTSIDE = "changes the policy outside its statements, such as its Version"
DOCUMENT = {"Version": "2012-10-17", "Statement": _statements()}


@pytest.mark.parametrize(
    "after",
    [
        # AWS reads a policy variable as plain text under the older Version, or none.
        {**DOCUMENT, "Version": "2008-10-17"},
        {"Statement": _statements()},
        {**DOCUMENT, "Id": "x"},
    ],
)
def test_a_change_outside_the_policy_s_statements_is_named(after) -> None:
    assert check.narrowing(_document_change(DOCUMENT, after)) == OUTSIDE


def test_a_change_inside_and_outside_the_statements_names_both() -> None:
    after = {"Version": "2008-10-17", "Statement": _statements()[:2]}
    found = check.narrowing(_document_change(DOCUMENT, after))
    assert found == f"{_words('RefuseSwitchDeletes')}; {OUTSIDE}"


def test_a_policy_with_a_repeated_key_is_named_as_unreadable() -> None:
    change = _change(
        "aws_s3_bucket_policy",
        _policy(_statements()),
        {"bucket": "ithildin-runtime-shadow", "policy": '{"Statement": [], "Statement": []}'},
    )
    assert check.narrowing(change) == "holds a policy the check cannot read"


@pytest.mark.parametrize("sid", ["X\nRemoves or narrows no protection:", "::notice::x", "a b"])
def test_a_sid_the_check_cannot_print_is_not_printed(sid) -> None:
    after = [*_statements(), {**_statements()[2], "Sid": sid}]
    found = check.narrowing(_policy_change(after))
    assert found == "changes the policy, which holds a Sid the check cannot print"


def test_a_policy_whose_statement_is_one_block_names_its_sid() -> None:
    before = {"Statement": _statements()[2]}
    after = {"Statement": {**_statements()[2], "Action": "s3:*"}}
    assert check.narrowing(_document_change(before, after)) == _words("RefuseSwitchDeletes")


def test_two_statements_with_one_sid_before_are_named() -> None:
    before = [*_statements(), {**_statements()[2], "Action": "s3:PutObject"}]
    found = check.narrowing(_policy_change(_statements(), before))
    assert found == "changes the policy, which holds two statements with one Sid"


@pytest.mark.parametrize("before", [None, "", json.dumps({"Statement": _statements()})])
def test_a_change_to_the_bucket_s_own_policy_names_its_statements(before) -> None:
    allow = {"Sid": "Other", "Effect": "Allow", "Principal": "*", "Action": "s3:GetObject"}
    after = json.dumps({"Statement": [*_statements(), allow]})
    change = _change(
        "aws_s3_bucket", {"bucket": "b", "policy": before}, {"bucket": "b", "policy": after}
    )
    expected = ["Other"] if before else ["Other", *sorted(s["Sid"] for s in _statements())]
    assert check.narrowing(change) == _words(*expected)


@pytest.mark.parametrize(("old", "new"), [(False, 0), (True, 1), (True, 1.0)])
def test_a_value_python_counts_as_equal_is_named(old, new) -> None:
    def deny(value):
        return [{**_statements()[2], "Condition": {"Bool": {"aws:SecureTransport": value}}}]

    found = check.narrowing(_policy_change(deny(new), deny(old)))
    assert found == _words("RefuseSwitchDeletes")
    outside = _document_change({**DOCUMENT, "Id": old}, {**DOCUMENT, "Id": new})
    assert check.narrowing(outside) == OUTSIDE


@pytest.mark.parametrize("after", ["[]", '"policy"', "1"])
def test_a_policy_that_is_not_a_json_object_is_named_as_unreadable(after) -> None:
    change = _change(
        "aws_s3_bucket_policy",
        _policy(_statements()),
        {"bucket": "ithildin-runtime-shadow", "policy": after},
    )
    assert check.narrowing(change) == "holds a policy the check cannot read"


@pytest.mark.parametrize(
    ("old", "new"), [("1e400", "1e999"), ("0.30000000000000001", "0.3"), ("100.0", "1E2")]
)
def test_numbers_python_reads_as_one_are_listed(old, new) -> None:
    def text(number):
        return '{"Statement": [{"Sid": "A", "Condition": {"N": {"k": ' + number + "}}}]}"

    change = _change(
        "aws_s3_bucket_policy",
        {"bucket": "b", "policy": text(old)},
        {"bucket": "b", "policy": text(new)},
    )
    assert check.narrowing(change) == _words("A")


def test_a_number_beside_another_change_is_listed() -> None:
    def text(number, value):
        return json.dumps(
            {
                "Statement": [
                    {"Sid": "A", "Condition": {"N": {"k": "NUMBER"}}},
                    {"Sid": "B", "Condition": {"Bool": {"k": value}}},
                ]
            }
        ).replace('"NUMBER"', number)

    change = _change(
        "aws_s3_bucket_policy",
        {"bucket": "b", "policy": text("100.0", True)},
        {"bucket": "b", "policy": text("1E2", 1)},
    )
    assert check.narrowing(change) == _words("A", "B")


@pytest.mark.parametrize(("old", "new"), [(True, 1), (False, 0), ("1", 1)])
def test_a_raw_policy_python_counts_as_equal_is_named(old, new) -> None:
    change = _change(
        "aws_s3_bucket_policy", {"bucket": "b", "policy": old}, {"bucket": "b", "policy": new}
    )
    assert check.narrowing(change) == "holds a policy the check cannot read"


@pytest.mark.parametrize(("old", "new"), [(None, ""), ("", None), ("", "{}"), (None, "{}")])
def test_the_bucket_s_own_policy_moving_between_empty_values_is_not_named(old, new) -> None:
    change = _change(
        "aws_s3_bucket", {"bucket": "b", "policy": old}, {"bucket": "b", "policy": new}
    )
    assert check.narrowing(change) is None


def test_a_policy_holding_nan_is_named_as_unreadable() -> None:
    change = _change(
        "aws_s3_bucket_policy",
        {"bucket": "b", "policy": '{"Statement": [{"Sid": "A", "C": NaN}]}'},
        {"bucket": "b", "policy": '{"Statement": [{"Sid": "A", "C": Infinity}]}'},
    )
    assert check.narrowing(change) == "holds a policy the check cannot read"


def test_a_change_of_key_order_alone_is_named_without_listing_a_statement() -> None:
    statement = _statements()[2]
    reordered = dict(reversed(list(statement.items())))
    change = _document_change({"Statement": [statement]}, {"Statement": [reordered]})
    found = check.narrowing(change)
    assert found == "changes the policy's text where the check cannot say which part"


def test_a_change_of_spacing_alone_is_named() -> None:
    change = _change(
        "aws_s3_bucket_policy",
        {"bucket": "b", "policy": json.dumps(DOCUMENT)},
        {"bucket": "b", "policy": json.dumps(DOCUMENT, indent=2)},
    )
    found = check.narrowing(change)
    assert found == "changes the policy's text where the check cannot say which part"


def test_the_same_policy_text_is_not_named() -> None:
    change = _document_change(DOCUMENT, DOCUMENT)
    assert check.narrowing(change) is None


@pytest.mark.parametrize(
    ("old", "new"), [({"k": False}, {"k": 0}), ({"k": 1.0}, {"k": 1}), ([True], [1])]
)
def test_a_policy_given_as_json_values_is_named(old, new) -> None:
    change = _change(
        "aws_s3_bucket_policy", {"bucket": "b", "policy": old}, {"bucket": "b", "policy": new}
    )
    assert check.narrowing(change) == "holds a policy the check cannot read"


def test_a_bucket_change_names_its_policy_beside_its_other_findings() -> None:
    allow = {"Sid": "ReadAll", "Effect": "Allow", "Principal": "*", "Action": "s3:GetObject"}
    change = _change(
        "aws_s3_bucket",
        {"bucket": "b", "force_destroy": False, "acl": "x", "policy": None},
        {
            "bucket": "b",
            "force_destroy": True,
            "acl": "y",
            "policy": json.dumps({"Statement": [allow]}),
        },
    )
    assert check.narrowing(change) == (
        f"lets a destroy delete every object; {check.OTHER}; {_words('ReadAll')}"
    )


def test_a_policy_change_beside_an_attribute_the_check_does_not_read_lists_both() -> None:
    before = _policy(_statements())
    after = {
        **_policy([{**_statements()[2], "Effect": "Allow"}, *_statements()[:2]]),
        "region": "x",
    }
    found = check.narrowing(_change("aws_s3_bucket_policy", before, after))
    assert found == f"{check.OTHER}; {_words('RefuseSwitchDeletes')}"


@pytest.mark.parametrize(
    ("old", "new"), [(False, None), (0, ""), ([], "{}"), (None, False), ("", 0), ("{}", [])]
)
def test_a_bucket_policy_that_is_neither_text_nor_absent_is_named(old, new) -> None:
    change = _change(
        "aws_s3_bucket", {"bucket": "b", "policy": old}, {"bucket": "b", "policy": new}
    )
    assert check.narrowing(change) == "holds a policy the check cannot read"


@pytest.mark.parametrize(
    ("old", "new", "sids"),
    [
        ("1.5", '{"number as written": "1.5"}', ("A", "Z")),
        ("1.5", '"1.5"', ("A", "Z")),
        ("1.5", "1.5", ("A",)),
        ("{}", "[]", ("A", "Z")),
        ("[true]", "[1]", ("A", "Z")),
        ("[1.5]", "[1.5]", ("A",)),
    ],
)
def test_a_number_kept_as_written_matches_nothing_the_policy_holds(old, new, sids) -> None:
    def text(effect, value):
        return (
            '{"Statement": [{"Sid": "A", "Effect": "'
            + effect
            + '"}, {"Sid": "Z", "C": '
            + value
            + "}]}"
        )

    change = _change(
        "aws_s3_bucket_policy",
        {"bucket": "b", "policy": text("Deny", old)},
        {"bucket": "b", "policy": text("Allow", new)},
    )
    assert check.narrowing(change) == _words(*sids)
