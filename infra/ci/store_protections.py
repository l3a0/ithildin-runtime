"""Say whether a refused change to a protected store removes or narrows a protection.

The store check, `refuse_store_changes.py`, refuses every change to a protected store and lets
the owner override most refusals. An override passes a refused change only when, compared with
what AWS holds now, the change removes or narrows no protection of the store's data or its
events, as docs/what-a-person-runs.md's "Check a plan before an apply" says. This module makes
that comparison, one change at a time, so the check can name each change that fails it.

A plan made without `-refresh=false` holds in each change's `before` what AWS held when the plan
read it, an import's `before` included. So `before` stands in for what AWS holds now, and
`after` for what the apply leaves. What the code, a pull request or the override's reason says
changes nothing here.

A change the comparison cannot show harmless is named. That covers:

1. A type this module has no comparison for, such as an object, a replication or a Cloud
   Control resource.
2. A create, since the plan shows nothing of what AWS may already hold at that address, and a
   create of a setting replaces whatever the bucket holds.
3. A value the plan does not know yet.
4. Within a type it compares, a change to any attribute it does not read, because the AWS
   provider's `aws_s3_bucket` still carries settings such as `policy`, `versioning` and
   `lifecycle_rule` beside the resources that manage them. Tags are the one exception.
5. Any change to the bucket's policy, listing every statement that changed, because a
   policy's reach cannot be compared statement by statement without missing a way it narrows
   a protection.

Naming a safe change costs a question to the owner, while passing a harmful one can lose data
that cannot be recaptured, so it names whenever it is unsure.

Each finding is a few words saying what kind of protection the change removes or narrows, and
never a value, because a public repository's logs are readable by anyone. Standard library only.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

# What a change may differ in and still say nothing about the store's protection: the
# resource's own id and ARN, its tags, and what OpenTofu keeps for timeouts.
IGNORED = frozenset({"id", "arn", "tags", "tags_all", "timeouts"})

# A bucket's outputs, which AWS computes and no change sets.
BUCKET_OUTPUTS = frozenset(
    {
        "bucket_domain_name",
        "bucket_region",
        "bucket_regional_domain_name",
        "hosted_zone_id",
        "region",
        "website_domain",
        "website_endpoint",
    }
)

CREATED = "creates it where the plan cannot show what AWS already holds"
UNKNOWN = "holds a value the plan does not know yet"
OTHER = "changes what the check does not compare"


def narrowing(change: Mapping[str, Any]) -> str | None:
    """What protection a change removes or narrows, in words, or None where it removes or
    narrows none."""
    detail = change.get("change") or {}
    actions = detail.get("actions") or []
    kind = change.get("type") or ""
    before, after = detail.get("before"), detail.get("after")
    compare = _COMPARISONS.get(kind)
    if compare is None:
        return "is a kind of change the check cannot compare"
    if not set(actions) <= {"create", "update", "delete", "no-op"}:
        return "plans an action the check cannot compare"
    if "create" in actions and "delete" in actions:
        return "replaces it"
    if "create" in actions or not isinstance(before, Mapping):
        return CREATED
    if "delete" in actions or after is None:
        # A delete of the lifecycle rules removes no protection, since a rule only ever
        # expires or moves data.
        return _DELETED.get(kind)
    if not isinstance(after, Mapping):
        return OTHER
    if _unknown(detail.get("after_unknown")):
        return UNKNOWN
    return compare(before, after)


def _unknown(value: Any) -> bool:
    """Whether any value below this one is one the plan does not know yet."""
    if value is True:
        return True
    if isinstance(value, Mapping):
        return any(_unknown(v) for k, v in value.items() if k not in IGNORED)
    if isinstance(value, list):
        return any(_unknown(v) for v in value)
    return False


def _rest_differs(before: Mapping[str, Any], after: Mapping[str, Any], read: set[str]) -> bool:
    """Whether the two sides differ in an attribute the comparison does not read."""
    skip = IGNORED | read
    keys = (set(before) | set(after)) - skip
    return any(before.get(k) != after.get(k) for k in keys)


def _first(value: Any) -> Mapping[str, Any]:
    """The one block a list-shaped attribute holds, or an empty mapping."""
    if isinstance(value, list) and len(value) == 1 and isinstance(value[0], Mapping):
        return value[0]
    return {}


def _bucket(before: Mapping[str, Any], after: Mapping[str, Any]) -> str | None:
    if after.get("force_destroy") is True and before.get("force_destroy") is not True:
        return "lets a destroy delete every object"
    if _rest_differs(before, after, {"force_destroy"} | BUCKET_OUTPUTS):
        return OTHER
    return None


def _versioning(before: Mapping[str, Any], after: Mapping[str, Any]) -> str | None:
    old = _first(before.get("versioning_configuration"))
    new = _first(after.get("versioning_configuration"))
    if old.get("status") == "Enabled" and new.get("status") != "Enabled":
        return "suspends versioning"
    if old.get("mfa_delete") == "Enabled" and new.get("mfa_delete") != "Enabled":
        return "turns off MFA delete"
    if _rest_differs(before, after, {"versioning_configuration"}):
        return OTHER
    if {k: v for k, v in old.items() if k not in ("status", "mfa_delete")} != {
        k: v for k, v in new.items() if k not in ("status", "mfa_delete")
    }:
        return OTHER
    return None


def _any_change(words: str):
    def compare(before: Mapping[str, Any], after: Mapping[str, Any]) -> str | None:
        return words if _rest_differs(before, after, set()) else None

    return compare


_BLOCKS = (
    "block_public_acls",
    "block_public_policy",
    "ignore_public_acls",
    "restrict_public_buckets",
)


def _public_access_block(before: Mapping[str, Any], after: Mapping[str, Any]) -> str | None:
    for field in _BLOCKS:
        if before.get(field) is True and after.get(field) is not True:
            return "turns off a public access block"
    return OTHER if _rest_differs(before, after, set(_BLOCKS)) else None


def _ownership(before: Mapping[str, Any], after: Mapping[str, Any]) -> str | None:
    old = _first(before.get("rule")).get("object_ownership")
    new = _first(after.get("rule")).get("object_ownership")
    if old == "BucketOwnerEnforced" and new != "BucketOwnerEnforced":
        return "lets others' grants read the store"
    return OTHER if _rest_differs(before, after, {"rule"}) else None


def _notification(before: Mapping[str, Any], after: Mapping[str, Any]) -> str | None:
    if before.get("eventbridge") is True and after.get("eventbridge") is not True:
        return "stops S3's events reaching EventBridge"
    return OTHER if _rest_differs(before, after, {"eventbridge"}) else None


# What a lifecycle rule holds that expires, deletes or moves data.
_EXPIRING = (
    "expiration",
    "noncurrent_version_expiration",
    "transition",
    "noncurrent_version_transition",
)


def _expires(rule: Any) -> bool:
    """Whether an enabled rule expires, deletes or moves data. A rule only aborting unfinished
    uploads does not."""
    if not isinstance(rule, Mapping):
        return True
    if rule.get("status") != "Enabled":
        return False
    return any(rule.get(key) for key in _EXPIRING)


def _lifecycle(before: Mapping[str, Any], after: Mapping[str, Any]) -> str | None:
    old = before.get("rule") or []
    new = after.get("rule") or []
    if not isinstance(old, list) or not isinstance(new, list):
        return OTHER
    if any(_expires(rule) and rule not in old for rule in new):
        return "adds or changes a lifecycle rule that expires or moves data"
    return OTHER if _rest_differs(before, after, {"rule"}) else None


def _policy(before: Mapping[str, Any], after: Mapping[str, Any]) -> str | None:
    """Every change to the policy is named, because a policy's reach cannot be compared
    statement by statement without missing a way it narrows a protection, such as an Allow
    turned into a Deny under one Sid or a policy variable in a resource. The words list every
    statement that changed, so a reader judges the whole change rather than its first part."""
    if _rest_differs(before, after, {"policy"}):
        return OTHER
    old, new = _statements(before.get("policy")), _statements(after.get("policy"))
    if old is None or new is None:
        return "holds a policy the check cannot read"
    if old == new:
        return None
    sids = [s.get("Sid") for s in [*old, *new]]
    if not all(isinstance(sid, str) for sid in sids):
        return "changes the policy, which holds a statement with no Sid"
    by_sid, now = {s["Sid"]: s for s in old}, {s["Sid"]: s for s in new}
    if len(by_sid) != len(old) or len(now) != len(new):
        return "changes the policy, which holds two statements with one Sid"
    changed = sorted(sid for sid in by_sid.keys() | now.keys() if by_sid.get(sid) != now.get(sid))
    if not changed:
        return "changes the order of the policy's statements"
    return f"changes the policy's statements {', '.join(changed)}"


def _statements(policy: Any) -> list[Mapping[str, Any]] | None:
    """A policy document's statements, or None where it cannot be read."""
    if not isinstance(policy, str):
        return None
    try:
        document = json.loads(policy)
    except ValueError:
        return None
    statements = document.get("Statement") if isinstance(document, Mapping) else None
    if isinstance(statements, Mapping):
        statements = [statements]
    if not isinstance(statements, list) or not all(isinstance(s, Mapping) for s in statements):
        return None
    return statements


_COMPARISONS = {
    "aws_s3_bucket": _bucket,
    "aws_s3_bucket_versioning": _versioning,
    "aws_s3_bucket_object_lock_configuration": _any_change("changes Object Lock"),
    "aws_s3_bucket_server_side_encryption_configuration": _any_change("changes encryption"),
    "aws_s3_bucket_public_access_block": _public_access_block,
    "aws_s3_bucket_ownership_controls": _ownership,
    "aws_s3_bucket_notification": _notification,
    "aws_s3_bucket_lifecycle_configuration": _lifecycle,
    "aws_s3_bucket_policy": _policy,
}

# What a delete of each compared type removes. The lifecycle rules are not here.
_DELETED = {
    "aws_s3_bucket": "deletes the bucket",
    "aws_s3_bucket_versioning": "takes versioning out of the code's reach",
    "aws_s3_bucket_object_lock_configuration": "takes Object Lock out of the code's reach",
    "aws_s3_bucket_server_side_encryption_configuration": "deletes encryption",
    "aws_s3_bucket_public_access_block": "deletes the public access block",
    "aws_s3_bucket_ownership_controls": "deletes the ownership controls",
    "aws_s3_bucket_notification": "stops S3's events reaching EventBridge",
    "aws_s3_bucket_policy": "deletes the policy",
}
