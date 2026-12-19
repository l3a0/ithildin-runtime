"""Refuse a plan that changes a protected store or anything attached to one.

The journal, the halt state, the lease and the owner's records all live in an environment's one
runtime bucket, and design.md's "Infrastructure code: what no apply can change" says no apply
deletes, overwrites, expires or recreates them. Each setting `infra/modules/bucket` attaches to
a bucket, such as its lifecycle rules, its policy or its versioning, is a resource of its own,
and a lifecycle rule can expire the journal whatever the bucket policy says. So this check
refuses a plan that does any of these to a protected bucket:

1. Deletes, replaces or creates the bucket itself. A create is the second create of a bucket
   whose block a change took out and put back, or the first of a new environment's, which
   the owner overrides.
2. Updates the bucket.
3. Creates, updates or deletes any other resource that names a protected bucket, such as its
   lifecycle rules, its policy, an object in it, or a replication, log or inventory that
   writes into it. Those are the types `KINDS` lists: the AWS provider's `aws_s3_*` and
   `aws_s3control_*`, the Cloud Control provider's `awscc_s3*`, and the generic
   `aws_cloudcontrolapi_resource`.
4. Forgets a resource attached to it, unless the same plan forgets the bucket too.

A bucket is protected where its name is in `PROTECTED`, or where the plan holds its
`aws_s3_bucket` with `object_lock_enabled` true, before or after. Every protected store has
Object Lock, and AWS never lets it be turned off, so a plan for a store's own configuration
finds the store by its Object Lock even where a revert has dropped its name from `PROTECTED`.
Only a known true counts, so a create that leaves the flag unknown adds no name. A plan that
holds no entry for the bucket, such as one for a configuration that does not hold it, has no
flag to read, and there `PROTECTED` alone finds it.

It finds a protected bucket by its name, its ARN or its domain name anywhere in what the change
holds, before, after or in an import's id, never by its address, so it refuses the change
whether or not the bucket's block is still in the code. A value the plan does not know yet
counts as a protected bucket below a key naming a bucket or a destination, at any depth, in a
Cloud Control resource's desired state, or where the plan knows nothing of the change, except a
bucket's own outputs, an object's `bucket_key_enabled`, and the account that owns a bucket. So
a fresh create of a bucket and its settings is refused until the owner overrides it. An access
point's ARN holds no bucket name, so an object written through one is found only by the access
point's own resource, which names the bucket. A plan cannot show two other writers, so the
bucket's policy and the organization's policy hold them: a schedule whose target calls S3's
API, and a provisioner's command.

Two kinds of change that import nothing pass. A `no-op` and a `read` change nothing. A
`forget`, which a `removed` block with `destroy = false` plans, takes a resource out of the
state and leaves it acting in AWS. A forget of a protected bucket leaves the bucket and its
data where they are, which is how a rollback detaches a whole store, so it passes. A forget of
a resource attached to a protected bucket, such as its lifecycle rules or its policy, passes
only where the same plan forgets that bucket too: for every protected name it names, an
`aws_s3_bucket` whose `before.bucket` is that name, and no other managed `aws_s3_bucket` named
for it. A forget of one setting on its own would leave it acting on a bucket that stays under
the code, with nothing in the state to change it and the drift check reading `pass:`. So it is
refused, and its line says `forget without its bucket`. A change that names a protected bucket
and lists no actions is a plan the check cannot read, so it is refused.

A roll forward brings a detached store back with an `import` block, which the plan shows as
`importing` beside the change's actions. The bucket and each other setting
`infra/modules/bucket` attaches import by the bucket's name. So an import that names a
protected bucket passes only where it changes nothing, its id is a protected bucket's name, and
that is the bucket the resource names, before and after. Any other import of one is refused,
such as an import by another id or one that also changes a lifecycle rule, which could expire
the journal. A resource that names its bucket under another key than `bucket`, such as a Cloud
Control resource, or that imports by more than the name, such as an object, is refused too, and
the owner overrides it.

The owner may override a refusal, on the laptop only, with ``--override "<reason>"``, which
prints the refused changes and the reason and exits 0. Two kinds of refused change are never
overridden, and the check still refuses them under ``--override``: a `delete` or a replace
of a setting whose loss weakens what keeps the data from being deleted or read by others, or
stops S3's events reaching EventBridge, the types `NEVER_DELETED` lists, and a forget without
its bucket.

An override passes any other refused change only where, compared with what AWS holds now, it
removes or narrows no protection of the store's data or its events. `store_protections` makes
that comparison, and the check prints each change that fails it under `NAMED`, with what it
removes or narrows, and the rest under `UNNAMED`. A named line does not change the exit code,
since a flag recording the owner's yes would add nothing a person could not type. The heading
is what a person reads. A named line passes only on the owner's yes in chat, where it removes
or narrows no protection, where it is a read grant to one of the platform's own roles, or where
an entry of docs/design.md's Decisions records the owner's own ruling of it with a link, names
every statement it lists, changed as it says, and it names no other change. Any other is fixed
in a pull request, as docs/what-a-person-runs.md's "Check a plan before an apply" says.
A retired store's bucket keeps its Object Lock, so leaving `PROTECTED` does not free it from
this check. Its bucket and every setting leave OpenTofu's state together instead, either by
`removed` blocks, which this check passes as a forget, or by `tofu state rm`, which makes no
plan, as docs/what-a-person-runs.md's "Retire the test environment" does for test. The empty
bucket is then deleted by hand. The reason is one
printable line with no ``::`` or ``%``, so it can carry no workflow command of its own. No
workflow passes it, because no apply job's configuration holds a protected bucket and the apply
roles cannot change one. A plan it cannot read refuses.

It prints each refused change's address, with any ``count`` or ``for_each`` key replaced by
``[…]``, and its actions, never a value, because a public repository's logs are readable by
anyone. Lines no override passes print first, under their own error, and the rest after them.
Standard library only, so the workflow runs it with the runner's own ``python3``, and the
laptop runs it with ``uv run --frozen python``.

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
from store_protections import narrowing  # noqa: E402

# Every environment's runtime bucket whose data cannot be recaptured. A test checks that every
# bucket `core.ACCOUNTS` names is here. A name stays here while a rollback holds its store
# detached, after its account has left the table. Another test pins today's names. A plan for
# a store's own configuration also finds the store by its Object Lock, as `protected_names`
# says, so a revert that drops a name here still leaves that store protected there.
# Test's bucket has Object Lock too, and no workflow or runbook step pipes test's plan here.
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

# What a plan may do to a protected store or a resource attached to one. A forget passes for a
# protected bucket, and for a resource attached to one only beside a forget of that bucket in the
# same plan, as `_forgotten_buckets` and `refused` say.
PASSES = frozenset({"no-op", "read", "forget"})

# The settings whose `delete` or replace no override passes: versioning, Object Lock, the
# public access block, ownership controls, the EventBridge notification, which carries S3's
# own events to every route, and the policy.
NEVER_DELETED = frozenset(
    {
        "aws_s3_bucket_versioning",
        "aws_s3_bucket_object_lock_configuration",
        "aws_s3_bucket_public_access_block",
        "aws_s3_bucket_ownership_controls",
        "aws_s3_bucket_notification",
        "aws_s3_bucket_policy",
    }
)

# What a refused forget of a setting reads in place of its actions.
LONE_FORGET = "forget without its bucket"

# The heading over each refused change that removes or narrows a protection, compared with what
# AWS holds now, and the heading over the rest, with the line printed under the first that
# says when it passes, as docs/what-a-person-runs.md's "Check a plan before an apply" says.
NAMED = "Removes or narrows a protection, or the check cannot show it does not:"
UNNAMED = "Removes or narrows no protection:"
ASK = (
    "Each line above passes only on the owner's yes in chat, and only where it removes or "
    "narrows no protection, where it is a read grant to one of the platform's own roles, or "
    "where an entry of docs/design.md's Decisions records the owner's own ruling of it with a "
    "link, names every statement it lists, changed as it says, and it names no other change, as "
    'docs/what-a-person-runs.md\'s "Check a plan before an apply" says.'
)

# The line over what else a plan holds beside a line no override passes. Those lines are read
# again once the others are fixed, under the two headings above.
ALSO = "Also refused, to read again once those are fixed:"

# The resource types that can change a bucket or what it holds: the AWS provider's S3 and S3
# Control resources, the Cloud Control provider's S3 resources, and the AWS provider's
# generic Cloud Control resource, which can stand in for any of them.
KINDS = ("aws_s3_", "aws_s3control_", "awscc_s3", "aws_cloudcontrolapi_resource")


def protected_names(plan: Mapping[str, Any]) -> frozenset[str]:
    """`PROTECTED`, and the name of every bucket whose `aws_s3_bucket` the plan holds with
    `object_lock_enabled` true, before or after. A flag the plan does not know yet adds no
    name."""
    names = set(PROTECTED)
    for change in plan.get("resource_changes") or []:
        if change.get("type") != "aws_s3_bucket":
            continue
        detail = change.get("change") or {}
        for key in ("before", "after"):
            side = detail.get(key)
            if not isinstance(side, Mapping) or side.get("object_lock_enabled") is not True:
                continue
            name = side.get("bucket")
            if isinstance(name, str) and name:
                names.add(name)
    return frozenset(names)


def _tokens(names: frozenset[str]) -> dict[str, re.Pattern[str]]:
    """Each protected name as a whole token of its own, so
    `arn:aws:s3:::ithildin-runtime-shadow/journal/x`, a JSON document's
    `"ithildin-runtime-shadow"` and the bucket's domain name
    `ithildin-runtime-shadow.s3.amazonaws.com` match, and `ithildin-runtime-shadow-logs` and
    `old-ithildin-runtime-shadow` do not. One pattern per name, so a longer name read from the
    plan that holds a protected one cannot hide it from the forget rule."""
    return {
        name: re.compile(
            r"(?<![A-Za-z0-9.-])" + re.escape(name) + r"(?![A-Za-z0-9-])(?!\.(?!s3[.-]))"
        )
        for name in names
    }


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


def _names(change: Mapping[str, Any], tokens: Mapping[str, re.Pattern[str]]) -> set[str]:
    """Every protected bucket a change names, before, after or in an import's id."""
    detail = change.get("change") or {}
    texts = [
        text for side in ("before", "after", "importing") for text in _strings(detail.get(side))
    ]
    return {name for name, token in tokens.items() if any(token.search(text) for text in texts)}


def _forgotten_buckets(changes: Sequence[Mapping[str, Any]]) -> set[Any]:
    """The buckets the plan forgets, each read from its `aws_s3_bucket`'s `before.bucket`, less
    any bucket another managed `aws_s3_bucket` entry is named for. An import that plans a
    forget is refused on its own line, so it counts for nothing here."""
    found, kept = set(), set()
    for change in changes:
        if change.get("type") != "aws_s3_bucket" or change.get("mode", "managed") != "managed":
            continue
        detail = change.get("change") or {}
        before = detail.get("before")
        if (
            detail.get("actions") == ["forget"]
            and detail.get("importing") is None
            and isinstance(before, Mapping)
        ):
            found.add(before.get("bucket"))
        else:
            # A bucket another entry keeps under the code is not detached, whatever a second
            # entry of the same name plans. Only the entry's own name counts, so another
            # bucket whose policy names this one keeps nothing.
            for side in (before, detail.get("after")):
                if isinstance(side, Mapping):
                    kept.add(side.get("bucket"))
    return found - kept


def _protected(change: Mapping[str, Any], tokens: Mapping[str, re.Pattern[str]]) -> bool:
    """Whether a change names a protected bucket anywhere, before, after or in an import's id,
    or has a bucket the plan does not know yet."""
    detail = change.get("change") or {}
    for side in ("before", "after", "importing"):
        texts = list(_strings(detail.get(side)))
        if any(token.search(text) for token in tokens.values() for text in texts):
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


def _imports_its_own_bucket(detail: Mapping[str, Any], names: frozenset[str]) -> bool:
    """Whether an import changes nothing and brings back by its own name the protected bucket
    the resource names, before and after."""
    name = (detail.get("importing") or {}).get("id")
    if detail.get("actions") != ["no-op"] or not isinstance(name, str) or name not in names:
        return False
    return all(
        isinstance(side := detail.get(key), Mapping) and side.get("bucket") == name
        for key in ("before", "after")
    )


def refused(plan: Mapping[str, Any]) -> list[str]:
    """One line per change to a protected bucket or a resource attached to one, sorted. An
    import's line starts its actions with `import`."""
    return sorted(line for line, _, _ in _refusals(plan))


def never_overridden(plan: Mapping[str, Any]) -> list[str]:
    """The refused lines no `--override` passes, sorted: a `delete` or a replace of a type
    `NEVER_DELETED` lists, and a forget of a setting without its bucket."""
    return sorted(line for line, final, _ in _refusals(plan) if final)


def overridable(plan: Mapping[str, Any]) -> list[tuple[str, str | None]]:
    """Each refused line no rule keeps from an override, sorted, with what protection it
    removes or narrows in words, compared with what AWS holds now, or None where it removes or
    narrows none, as `store_protections` says. Two changes whose addresses differ only in a key
    keep a line each."""
    return sorted(
        ((line, words) for line, final, words in _refusals(plan) if not final),
        key=lambda entry: (entry[0], entry[1] or ""),
    )


def _refusals(plan: Mapping[str, Any]) -> list[tuple[str, bool, str | None]]:
    """Each refused change's line, whether no override may pass it, and what protection it
    removes or narrows, if any."""
    found: list[tuple[str, bool, str | None]] = []
    changes = plan.get("resource_changes") or []
    forgotten = _forgotten_buckets(changes)
    names = protected_names(plan)
    tokens = _tokens(names)
    for change in changes:
        if not (change.get("type") or "").startswith(KINDS):
            continue
        detail = change.get("change") or {}
        actions = detail.get("actions") or []
        importing = detail.get("importing") is not None
        if not importing and actions == ["forget"] and change.get("type") != "aws_s3_bucket":
            # A setting forgotten without its bucket goes on acting with nothing reading it.
            # A forget that names no protected bucket, yet counts as one because the plan does
            # not know its bucket, has no bucket to be forgotten beside, so it is refused too.
            if _protected(change, tokens) and not (_names(change, tokens) or {""}) <= forgotten:
                address = address_without_keys(change.get("address", ""))
                found.append((f"{address}: {LONE_FORGET}", True, None))
                continue
        # A change with no actions is a plan that cannot be read, so it passes nothing.
        if actions and not importing and set(actions) <= PASSES:
            continue
        if not _protected(change, tokens) or (importing and _imports_its_own_bucket(detail, names)):
            continue
        done = ["import", *actions] if importing else actions or ["no actions"]
        # A replace deletes the setting too, for a moment or, where the create names another
        # bucket, for good.
        final = "delete" in actions and change.get("type") in NEVER_DELETED
        words = narrowing(change) if actions else "lists no actions the check can read"
        address = address_without_keys(change.get("address", ""))
        found.append((f"{address}: {'/'.join(done)}", final, words))
    return found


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
        plan = json.load(stdin)
        lines = refused(plan)
        final = never_overridden(plan)
        rest = overridable(plan)
    except Exception as error:  # noqa: BLE001 - any failure refuses, in words of its own
        print(f"::error::the plan could not be read: {type(error).__name__}", file=stdout)
        return 1
    if not lines:
        print("the plan changes no protected store and nothing attached to one", file=stdout)
        return 0
    if final:
        print(
            "::error::the plan deletes or replaces a setting that keeps a protected store's data "
            "from being deleted or read by others, or that carries its events, or forgets a "
            "setting without "
            "its bucket, which no override passes, as docs/what-a-person-runs.md's \"Check a "
            'plan before an apply" says.',
            file=stdout,
        )
        for line in final:
            print(line, file=stdout)
        if rest:
            print(ALSO, file=stdout)
            _print_named(rest, stdout)
        return 1
    if reason is not None:
        print(
            "::warning::the owner overrode the refusal of these changes to a protected store, "
            f"for this reason: {reason}",
            file=stdout,
        )
        _print_named(rest, stdout)
        return 0
    print(
        "::error::the plan changes a protected store or a resource attached to one, which no "
        'apply may do, as docs/design.md\'s "Infrastructure code: what no apply can change" '
        "says. Only the owner overrides it, as docs/what-a-person-runs.md's \"Check a plan "
        'before an apply" says.',
        file=stdout,
    )
    _print_named(rest, stdout)
    return 1


def _print_named(entries: Sequence[tuple[str, str | None]], stdout: TextIO) -> None:
    """Print each line that removes or narrows a protection under its own heading, with what
    it removes or narrows, and the rest under theirs."""
    named = [(line, words) for line, words in entries if words]
    if not named:
        for line, _ in entries:
            print(line, file=stdout)
        return
    print(NAMED, file=stdout)
    for line, words in named:
        print(f"{line}: {words}", file=stdout)
    print(ASK, file=stdout)
    rest = [line for line, words in entries if not words]
    if rest:
        print(UNNAMED, file=stdout)
        for line in rest:
            print(line, file=stdout)


if __name__ == "__main__":
    sys.exit(main())
