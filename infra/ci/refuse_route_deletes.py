"""Refuse a plan that deletes, replaces or disables any queue, rule, target or queue policy.

On shadow, paper and live a rule is never removed, as design.md's "Rules only grow, and
a release checks them" says, so a rolled-back pin still finds every rule it needs. The
apply role is refused each delete too, but that refusal comes too late: OpenTofu deletes a
queue's policy before it removes the rule's target, so an apply refused at the target has
already left the rule with no queue that admits it. A rule disabled through `PutRule`
carries no condition IAM can refuse, so this step is the only check on that. The
session-ready check's own rules and dead-letter queue, under `module.session_ready`, are
no release's routes, so they are left out, and every other address is guarded, a resource
added outside the routes module included. So the shadow apply job pipes
``tofu show -json <plan>`` into this script between plan and apply, and the apply runs
only when it exits 0.

It prints each refused change's address, with any ``count`` or ``for_each`` key replaced
by ``[…]``, and its actions, never a value, because a public repository's logs are
readable by anyone. Standard library only, so the workflow runs it with the runner's own
``python3``.

Usage: ``tofu show -json plan.tfplan | python3 infra/ci/refuse_route_deletes.py``
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TextIO

sys.path.insert(0, str(Path(__file__).parent))

from plan_summary import address_without_keys  # noqa: E402

# Every resource the routes module makes. A delete of any of them silences a rule.
GUARDED = frozenset(
    {
        "aws_cloudwatch_event_rule",
        "aws_cloudwatch_event_target",
        "aws_sqs_queue",
        "aws_sqs_queue_policy",
        "aws_sqs_queue_redrive_allow_policy",
    }
)


# The session-ready check's instance, which #323 adds to infra/shadow.
EXEMPT = ("module.session_ready.", "module.session_ready[")


def _disabled(change: Mapping[str, Any]) -> bool:
    # A plan holds `state` as the rule's stored value on an update and null on a create, and
    # `is_enabled` null unless set, so only an explicit DISABLED or false disables it. A
    # value the plan does not know yet could be either, so it counts as a disable.
    if change.get("type") != "aws_cloudwatch_event_rule":
        return False
    after = change.get("change", {}).get("after") or {}
    unknown = change.get("change", {}).get("after_unknown") or {}
    return (
        after.get("state") == "DISABLED"
        or after.get("is_enabled") is False
        or unknown.get("state") is True
        or unknown.get("is_enabled") is True
    )


def _exempt(change: Mapping[str, Any]) -> bool:
    # A resource moved into the session-ready module from anywhere else is still guarded.
    addresses = [change.get("address", ""), change.get("previous_address") or ""]
    return all(a.startswith(EXEMPT) for a in addresses if a)


def refused(plan: Mapping[str, Any]) -> list[str]:
    """One line per guarded resource the plan deletes, replaces or disables, sorted."""
    found = []
    for change in plan.get("resource_changes") or []:
        address = change.get("address", "")
        if change.get("type") not in GUARDED or _exempt(change):
            continue
        actions = change.get("change", {}).get("actions") or []
        if "delete" in actions:
            found.append(f"{address_without_keys(address)}: {'/'.join(actions)}")
        elif _disabled(change):
            found.append(f"{address_without_keys(address)}: disable")
    return sorted(found)


def main(stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> int:
    lines = refused(json.load(stdin))
    if lines:
        print(
            "::error::the plan deletes, replaces or disables a queue, rule, target or queue "
            "policy, "
            "and rules only grow on shadow, as docs/what-a-person-runs.md's "
            '"Roll back a bad apply on shadow" says.',
            file=stdout,
        )
        for line in lines:
            print(line, file=stdout)
        return 1
    print(
        "the plan deletes, replaces and disables no queue, rule, target or queue policy",
        file=stdout,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
