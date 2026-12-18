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
   provider's `aws_s3_bucket` still carries settings such as `versioning` and
   `lifecycle_rule` beside the resources that manage them. Tags are the one exception.
5. Any change to the bucket's policy document, through `aws_s3_bucket_policy` or the bucket's
   own `policy` attribute, decided on the policy's text exactly as the plan shows it, listing
   every statement that changed and any change outside them, such as its `Version`, because a
   policy's reach cannot be compared statement by statement without missing a way it narrows a
   protection.

Naming a safe change costs a question to the owner, while passing a harmful one can lose data
that cannot be recaptured, so it names whenever it is unsure.

Each finding is a few words saying what kind of protection the change removes or narrows, and
never a value, because a public repository's logs are readable by anyone. Standard library only.
"""

from __future__ import annotations

import json
import re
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
    # Every finding is named, so a change to the policy never sits behind another line.
    found = []
    if after.get("force_destroy") is True and before.get("force_destroy") is not True:
        found.append("lets a destroy delete every object")
    if _rest_differs(before, after, {"force_destroy", "policy"} | BUCKET_OUTPUTS):
        found.append(OTHER)
    # The bucket's own policy attribute, compared as the policy is, where an empty value holds
    # no policy.
    policy = _policy_document(before.get("policy"), after.get("policy"), empty="{}")
    if policy:
        found.append(policy)
    return "; ".join(found) or None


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
    """Every change to the policy document is named, because a policy's reach cannot be
    compared statement by statement without missing a way it narrows a protection, such as an
    Allow turned into a Deny under one Sid, a policy variable in a resource, or a `Version` that
    makes AWS read such a variable as plain text. The words list every statement that changed,
    so a reader judges the whole change rather than its first part."""
    found = [OTHER] if _rest_differs(before, after, {"policy"}) else []
    policy = _policy_document(before.get("policy"), after.get("policy"))
    if policy:
        found.append(policy)
    return "; ".join(found) or None


def _policy_document(before: Any, after: Any, empty: Any = None) -> str | None:
    """Whether the policy changed is decided on its text, exactly as the plan shows it, because
    reading the JSON into Python values counted `true` the same as `1` and two long numbers as
    one. A change of spacing or key order alone is named too, at the price of one question to
    the owner. The parsed document only says what changed, never whether it did."""
    if empty is not None:
        # On the bucket's own attribute an absent or empty value holds no policy.
        before = empty if before in (None, "") else before
        after = empty if after in (None, "") else after
    # Only text, or no policy on either side, is compared, since Python counts `false` the same
    # as `0` inside any other value.
    if (
        before == after
        and (before is None or isinstance(before, str))
        and type(before) is type(after)
    ):
        return None
    old, new = _document(before), _document(after)
    if old is None or new is None:
        return "holds a policy the check cannot read"
    old_statements, new_statements = _statements(old), _statements(new)
    if old_statements is None or new_statements is None:
        return "holds a policy the check cannot read"
    sids = [s.get("Sid") for s in [*old_statements, *new_statements]]
    if not all(isinstance(sid, str) for sid in sids):
        return "changes the policy, which holds a statement with no Sid"
    if not all(_PRINTABLE_SID.fullmatch(sid) for sid in sids):
        return "changes the policy, which holds a Sid the check cannot print"
    by_sid = {s["Sid"]: s for s in old_statements}
    now = {s["Sid"]: s for s in new_statements}
    if len(by_sid) != len(old_statements) or len(now) != len(new_statements):
        return "changes the policy, which holds two statements with one Sid"
    changed = sorted(
        sid for sid in by_sid.keys() | now.keys() if not _same(by_sid.get(sid), now.get(sid))
    )
    words = []
    if changed:
        words.append(f"changes the policy's statements {', '.join(changed)}")
    if not _same(
        {k: v for k, v in old.items() if k != "Statement"},
        {k: v for k, v in new.items() if k != "Statement"},
    ):
        words.append("changes the policy outside its statements, such as its Version")
    if words:
        return "; ".join(words)
    if [s["Sid"] for s in old_statements] != [s["Sid"] for s in new_statements]:
        return "changes the order of the policy's statements"
    return "changes the policy's text where the check cannot say which part"


def _same(old: Any, new: Any) -> bool:
    """Whether two parts of a policy hold the same JSON, used only to say which parts changed.
    Python's equality counts `true` the same as `1`, so each value is compared with its JSON
    kind beside it, and a number kept as written can match nothing the policy itself holds."""
    return _kinded(old) == _kinded(new)


def _kinded(value: Any) -> Any:
    if isinstance(value, _Number):
        return ("number as written", value.text)
    if isinstance(value, Mapping):
        return ("object", tuple(sorted((key, _kinded(item)) for key, item in value.items())))
    if isinstance(value, list):
        return ("array", tuple(_kinded(item) for item in value))
    return (type(value).__name__, value)


# The bucket module writes only letters and digits in a Sid, so anything else is printed by no
# line, since a line can carry a newline or a workflow command into a log.
_PRINTABLE_SID = re.compile(r"[A-Za-z0-9]+")


def _document(policy: Any) -> Mapping[str, Any] | None:
    """A policy document, or None where it cannot be read, including one that repeats a key,
    since which of the two AWS reads is not something the check can show."""
    if not isinstance(policy, str):
        return None
    try:
        document = json.loads(
            policy,
            object_pairs_hook=_no_repeated_keys,
            parse_float=_number_as_written,
            parse_constant=_no_constant,
        )
    except ValueError:
        return None
    return document if isinstance(document, Mapping) else None


class _Number:
    """A number with a fraction or an exponent, kept as written, so that the listing of what
    changed does not read two different numbers as one float."""

    def __init__(self, text: str) -> None:
        self.text = text


def _number_as_written(text: str) -> _Number:
    return _Number(text)


def _no_constant(text: str) -> Any:
    raise ValueError(f"{text} is not a JSON number")


def _no_repeated_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("a key repeats")
    return dict(pairs)


def _statements(document: Mapping[str, Any]) -> list[Mapping[str, Any]] | None:
    """A policy document's statements, or None where they cannot be read. A document with no
    statements, such as the bucket's own empty `policy` attribute or an `aws_s3_bucket_policy`
    with no `Statement`, holds none."""
    statements = document.get("Statement", [])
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
