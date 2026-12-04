"""Refuse a plan that deletes, replaces or disables any queue, rule, target or queue policy.

On shadow, paper and live no apply removes a rule, as design.md's "Rules only grow, and
a release checks them" says, so a rolled-back pin still finds every rule it needs. The
apply role is refused each delete too, but that refusal comes too late: OpenTofu deletes a
queue's policy before it removes the rule's target, so an apply refused at the target has
already left the rule with no queue that admits it. A rule disabled through `PutRule`
carries no condition IAM can refuse, so this step is the only check on that. It guards
every address, a resource outside the routes module included, because AWS acts on a
queue's or a rule's name and a plan's address says nothing of which name it reaches. So
each apply job of shadow and paper pipes ``tofu show -json <plan>`` into this script
between plan and apply, naming its environment, and the apply runs only when it exits 0.
The refusal names that environment and the runbook's section that rolls it back.

It prints each refused change's address, with any ``count`` or ``for_each`` key replaced
by ``[…]``, and its actions, never a value, because a public repository's logs are
readable by anyone. Standard library only, so the workflow runs it with the runner's own
``python3``.

Usage: ``tofu show -json plan.tfplan | python3 infra/ci/refuse_route_deletes.py --environment <e>``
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

# The environments whose apply job runs the guard, each with a runbook section that rolls
# a bad apply back. Test's apply removes rules freely, so it runs none.
ENVIRONMENTS = ("shadow", "paper")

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


def refused(plan: Mapping[str, Any]) -> list[str]:
    """One line per guarded resource the plan deletes, replaces or disables, sorted."""
    found = []
    for change in plan.get("resource_changes") or []:
        address = change.get("address", "")
        if change.get("type") not in GUARDED:
            continue
        actions = change.get("change", {}).get("actions") or []
        if "delete" in actions:
            found.append(f"{address_without_keys(address)}: {'/'.join(actions)}")
        elif _disabled(change):
            found.append(f"{address_without_keys(address)}: disable")
    return sorted(found)


def main(
    stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout, argv: Sequence[str] | None = None
) -> int:
    parser = argparse.ArgumentParser(prog="refuse_route_deletes.py")
    parser.add_argument("--environment", required=True, choices=ENVIRONMENTS)
    environment = parser.parse_args(argv).environment
    lines = refused(json.load(stdin))
    if lines:
        print(
            "::error::the plan deletes, replaces or disables a queue, rule, target or queue "
            f"policy, and rules only grow on {environment}, as docs/what-a-person-runs.md's "
            f'"Roll back a bad apply on {environment}" says.',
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
