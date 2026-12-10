"""Refuse a plan that changes a protected store or anything attached to one.

The journal, the halt state, the lease and the owner's records all live in an environment's
one runtime bucket, and design.md's "Infrastructure code: what no apply can change" says
no apply deletes, overwrites, expires or recreates them. A bucket's lifecycle rule, policy,
versioning or Object Lock setting is a resource of its own, and a lifecycle rule can expire
the journal whatever the bucket policy says. So this check refuses a plan that does any of
these to a protected bucket:

1. Deletes, replaces or creates the bucket itself. A create is the second create of a bucket
   whose block a change took out and put back, or the first of a new environment's, which
   the owner overrides.
2. Updates the bucket.
3. Creates, updates or deletes any other resource that names a protected bucket, such as its
   lifecycle rules, its policy, an object in it, or a replication, log or inventory that
   writes into it. Those are the types `KINDS` lists: the AWS provider's `aws_s3_*` and
   `aws_s3control_*`, the Cloud Control provider's `awscc_s3*`, and the generic
   `aws_cloudcontrolapi_resource`.

It finds a protected bucket by its name, its ARN or its domain name anywhere in what the
change holds, before or after, never by its address, so it refuses the change whether or not
the bucket's block is still in the code. A value the plan does not know yet counts as a
protected bucket below a key naming a bucket or a destination, at any depth, in a Cloud Control
resource's desired state, or where the plan knows nothing of the change, except a bucket's own
outputs, an object's `bucket_key_enabled`, and the account that owns a bucket. So a fresh
create of a bucket and its settings is refused until the owner overrides it. An access point's
ARN holds no bucket name, so an object written through one is found only by the access point's
own resource, which names the bucket. A plan cannot show two other writers, so the bucket's
policy and the organization's policy hold them: a schedule whose target calls S3's API, and a
provisioner's command.

Three kinds of change pass. A `no-op` and a `read` change nothing. A `forget`, which a
`removed` block with `destroy = false` plans, leaves the bucket and its data where they are
and takes it out of the state, which is how a rollback detaches a store, as #657 builds. An
import that changes nothing plans as `no-op`, so it passes too.

The owner may override a refusal, on the laptop only, with ``--override "<reason>"``, which
prints the refused changes and the reason and exits 0. The reason is one printable line
with no ``::`` or ``%``, so it can carry no workflow command of its own. No workflow passes
it, because no apply job's configuration holds a protected bucket and the apply roles cannot
change one. A plan it cannot read refuses.

It prints each refused change's address, with any ``count`` or ``for_each`` key replaced by
``[…]``, and its actions, never a value, because a public repository's logs are readable by
anyone. Standard library only, so the workflow runs it with the runner's own ``python3``, and
the laptop runs it with ``uv run --frozen python``.

Usage: ``tofu show -json plan.tfplan | uv run --frozen python infra/ci/refuse_store_changes.py
[--override <reason>]``
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, TextIO

sys.path.insert(0, str(Path(__file__).parent))

from plan_summary import address_without_keys  # noqa: E402

# Every environment's runtime bucket whose data cannot be recaptured: each bucket
# `core.ACCOUNTS` names, which tests/test_refuse_store_changes.py holds equal. Test's bucket
# expires every object within days, so it is not one.
PROTECTED = frozenset({"ithildin-runtime-shadow", "ithildin-runtime-paper"})

# What a create leaves unknown that names no other bucket: a bucket's own outputs, an
# object's use of a bucket key for encryption, and the account that owns a bucket.
COMPUTED = frozenset(
    {
        "bucket_account_id",
        "bucket_domain_name",
        "bucket_key_enabled",
        "bucket_namespace",
        "bucket_prefix",
        "bucket_region",
        "bucket_regional_domain_name",
        "expected_bucket_owner",
    }
)

# What a plan may do to a protected store or a resource attached to one.
PASSES = frozenset({"no-op", "read", "forget"})

# The resource types that can change a bucket or what it holds: the AWS provider's S3 and S3
# Control resources, the Cloud Control provider's S3 resources, and the AWS provider's
# generic Cloud Control resource, which can stand in for any of them.
KINDS = ("aws_s3_", "aws_s3control_", "awscc_s3", "aws_cloudcontrolapi_resource")

# A protected name as a whole token, so `arn:aws:s3:::ithildin-runtime-shadow/journal/x`, a
# JSON document's `"ithildin-runtime-shadow"` and the bucket's domain name
# `ithildin-runtime-shadow.s3.amazonaws.com` match, and `ithildin-runtime-shadow-logs` and
# `old-ithildin-runtime-shadow` do not.
_TOKEN = re.compile(
    r"(?<![A-Za-z0-9.-])("
    + "|".join(re.escape(n) for n in sorted(PROTECTED))
    + r")(?![A-Za-z0-9-])(?!\.(?!s3[.-]))"
)


def _strings(value: Any) -> Iterator[str]:
    """Every string a value holds, however deep."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _protected(change: Mapping[str, Any]) -> bool:
    """Whether a change names a protected bucket anywhere, before or after, or has a bucket
    the plan does not know yet."""
    detail = change.get("change") or {}
    for side in ("before", "after"):
        if any(_TOKEN.search(text) for text in _strings(detail.get(side))):
            return True
    unknown = detail.get("after_unknown")
    return unknown is True or _unknown_bucket(unknown)


def _unknown_bucket(unknown: Any, within: bool = False, key: str = "") -> bool:
    """Whether a value the plan does not know yet could name a bucket. A value the plan does not
    know yet counts below a key naming a bucket or a destination, at any depth, in a Cloud
    Control resource's desired state, or where the plan knows nothing of the change, except
    a bucket's own outputs, an object's `bucket_key_enabled`, and the account that owns a
    bucket."""
    if key in COMPUTED:
        return False
    within = (
        within or key == "desired_state" or any(word in key for word in ("bucket", "destination"))
    )
    if unknown is True:
        return within
    if isinstance(unknown, Mapping):
        return any(_unknown_bucket(value, within, str(name)) for name, value in unknown.items())
    if isinstance(unknown, list):
        return any(_unknown_bucket(value, within, key) for value in unknown)
    return False


def refused(plan: Mapping[str, Any]) -> list[str]:
    """One line per change to a protected bucket or a resource attached to one, sorted."""
    found = []
    for change in plan.get("resource_changes") or []:
        if not (change.get("type") or "").startswith(KINDS):
            continue
        actions = (change.get("change") or {}).get("actions") or []
        if set(actions) <= PASSES:
            continue
        if _protected(change):
            found.append(f"{address_without_keys(change.get('address', ''))}: {'/'.join(actions)}")
    return sorted(found)


def plain(reason: str) -> str | None:
    """The reason, stripped, where it is one printable line that can neither start a workflow
    command nor carry one the runner decodes, such as `%0A`."""
    reason = reason.strip()
    if not reason or not reason.isprintable() or "::" in reason or "%" in reason:
        return None
    return reason


def main(
    stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout, argv: Sequence[str] | None = None
) -> int:
    parser = argparse.ArgumentParser(prog="refuse_store_changes.py")
    parser.add_argument("--override", metavar="REASON")
    override = parser.parse_args(argv).override
    reason = None if override is None else plain(override)
    if override is not None and reason is None:
        print(
            "::error::an override names its reason, on one printable line with no :: or %",
            file=stdout,
        )
        return 1
    try:
        lines = refused(json.load(stdin))
    except Exception as error:  # noqa: BLE001 - any failure refuses, in words of its own
        print(f"::error::the plan could not be read: {type(error).__name__}", file=stdout)
        return 1
    if not lines:
        print("the plan changes no protected store and nothing attached to one", file=stdout)
        return 0
    if reason is not None:
        print(
            "::warning::the owner overrode the refusal of these changes to a protected store, "
            f"for this reason: {reason}",
            file=stdout,
        )
        for line in lines:
            print(line, file=stdout)
        return 0
    print(
        "::error::the plan changes a protected store or a resource attached to one, which no "
        'apply may do, as docs/design.md\'s "Infrastructure code: what no apply can change" '
        "says. Only the owner overrides it, as docs/what-a-person-runs.md's \"Check a plan "
        'before an apply" says.',
        file=stdout,
    )
    for line in lines:
        print(line, file=stdout)
    return 1


if __name__ == "__main__":
    sys.exit(main())
