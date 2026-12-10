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
3. Creates, updates or deletes any `aws_s3_*` resource whose bucket is a protected one, such
   as its lifecycle rules, its policy or an object in it.

It finds a protected bucket by the name the change holds, before or after, never by its
address, so it refuses the change whether or not the bucket's block is still in the code.
A change whose bucket the plan does not know yet counts as protected, so a plan that
creates a bucket and its settings together, as a first bootstrap does for its state bucket,
is refused until the owner overrides it.

Three kinds of change pass. A `no-op` and a `read` change nothing. A `forget`, which a
`removed` block with `destroy = false` plans, leaves the bucket and its data where they are
and takes it out of the state, which is how a rollback detaches a store, as #657 builds. An
import that changes nothing plans as `no-op`, so it passes too.

The owner may override a refusal, on the laptop only, with ``--override "<reason>"``, which
prints the refused changes and the reason and exits 0. No workflow passes it, because no
apply job's configuration holds a protected bucket and the apply roles cannot change one.

It prints each refused change's address, with any ``count`` or ``for_each`` key replaced by
``[…]``, and its actions, never a value, because a public repository's logs are readable by
anyone. Standard library only, so the workflow runs it with the runner's own ``python3``.

Usage: ``tofu show -json plan.tfplan | python3 infra/ci/refuse_store_changes.py
[--override <reason>]``
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, TextIO

sys.path.insert(0, str(Path(__file__).parent))

from plan_summary import address_without_keys  # noqa: E402

# Every environment's runtime bucket whose data cannot be recaptured: each bucket
# `core.ACCOUNTS` names, which tests/test_refuse_store_changes.py holds equal. Test's bucket
# expires every object within days, so it is not one.
PROTECTED = frozenset({"ithildin-runtime-shadow", "ithildin-runtime-paper"})

# What a plan may do to a protected store or a resource attached to one.
PASSES = frozenset({"no-op", "read", "forget"})


def _names(change: Mapping[str, Any]) -> tuple[set[str], bool]:
    """The bucket names a change holds, before and after, and whether one is not known yet."""
    detail = change.get("change") or {}
    names = set()
    unknown = False
    for side in ("before", "after"):
        value = (detail.get(side) or {}).get("bucket")
        if isinstance(value, str):
            names.add(value)
    if (detail.get("after_unknown") or {}).get("bucket") is True:
        unknown = True
    return names, unknown


def refused(plan: Mapping[str, Any]) -> list[str]:
    """One line per change to a protected bucket or a resource attached to one, sorted."""
    found = []
    for change in plan.get("resource_changes") or []:
        kind = change.get("type") or ""
        if not kind.startswith("aws_s3_"):
            continue
        actions = (change.get("change") or {}).get("actions") or []
        if set(actions) <= PASSES:
            continue
        names, unknown = _names(change)
        if unknown or names & PROTECTED:
            found.append(f"{address_without_keys(change.get('address', ''))}: {'/'.join(actions)}")
    return sorted(found)


def main(
    stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout, argv: Sequence[str] | None = None
) -> int:
    parser = argparse.ArgumentParser(prog="refuse_store_changes.py")
    parser.add_argument("--override", metavar="REASON")
    override = parser.parse_args(argv).override
    if override is not None and not override.strip():
        print("::error::an override names its reason", file=stdout)
        return 1
    lines = refused(json.load(stdin))
    if not lines:
        print("the plan changes no protected store and nothing attached to one", file=stdout)
        return 0
    if override is not None:
        print(
            "::warning::the owner overrode the refusal of these changes to a protected store, "
            f"for this reason: {override.strip()}",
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
