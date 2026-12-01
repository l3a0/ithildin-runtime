"""Delete the rules on shadow's bus that match a key by wildcard, once each has a twin, for #362.

Shadow's bus held 30 rules that match a key by EventBridge's `wildcard` when routes moved
to matching the end of a key, as #357 measured. Each event one of them hears also reaches
the same queue through its twin: the rule of shadow's prefix that matches, by `suffix`,
the part of the wildcard pattern after its last `*`, with the same source, event type,
bucket and target. So deleting the wildcard rules leaves no reader without an event. The
apply role is refused `events:DeleteRule`, and `infra/ci/refuse_route_deletes.py` refuses
a plan that deletes a rule, so this is the owner's step, run as the shadow account's
admin role. docs/what-a-person-runs.md's `#### Delete shadow's wildcard rules` says when.

1. **It reads the bus.** Every rule whose name starts with `ithildin-shadow-`, its
   pattern, its state and its targets.
2. **It pairs each wildcard rule with its twin, or refuses.** It refuses, and deletes
   nothing, where a wildcard rule has no enabled twin, where a rule of shadow's prefix
   matches another bucket, or where the bus holds more than 30 wildcard rules.
3. **Without `--delete` it stops there**, having printed each wildcard rule beside its twin.
4. **With `--delete` it deletes one rule at a time.** It removes the rule's targets, then
   deletes the rule, so no target is left on a missing rule.
5. **It reads the bus again** and refuses unless no wildcard rule is left and every twin
   is still there.

A run stopped partway is run again: it finds the wildcard rules left and deletes them.
One that finds none prints so and exits 0. It prints rule names and queue names, never
an ARN, which names the account.

Usage: `uv run python scripts/delete_shadow_wildcard_rules.py [--delete]`, with the
shadow account's keys in the environment.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TextIO

# runtime/deployment.py's queue prefix, bucket and region for shadow, which
# tests/test_delete_shadow_wildcard_rules.py holds equal.
PREFIX = "ithildin-shadow-"
BUCKET = "ithildin-runtime-shadow"
REGION = "us-east-1"
# How many wildcard rules shadow's bus held, as #357 counted. EventBridge refuses a 31st.
MOST = 30


class Refused(Exception):
    """Why the script deletes nothing."""


@dataclass(frozen=True)
class Rule:
    """One rule on the bus: its name, pattern, state and target ARNs."""

    name: str
    pattern: Mapping[str, Any]
    enabled: bool
    targets: frozenset[str]

    @property
    def key(self) -> tuple[str, str]:
        """The key's match form and its value, such as ("suffix", "/stop.json")."""
        ((form, value),) = self.pattern["detail"]["object"]["key"][0].items()
        return form, value

    @property
    def rest(self) -> tuple[Any, ...]:
        """Every part of the pattern but the key: source, event type and bucket."""
        detail = self.pattern["detail"]
        return (
            tuple(self.pattern["source"]),
            tuple(self.pattern["detail-type"]),
            tuple(detail["bucket"]["name"]),
        )


def read(client: Any) -> list[Rule]:
    """Every rule of shadow's prefix on the default bus, with its targets."""
    found = []
    for page in client.get_paginator("list_rules").paginate(NamePrefix=PREFIX):
        for rule in page["Rules"]:
            targets = frozenset(
                target["Arn"]
                for targets_page in client.get_paginator("list_targets_by_rule").paginate(
                    Rule=rule["Name"]
                )
                for target in targets_page["Targets"]
            )
            found.append(
                Rule(
                    rule["Name"],
                    json.loads(rule["EventPattern"]),
                    rule.get("State") == "ENABLED",
                    targets,
                )
            )
    return found


def twins(rules: Sequence[Rule]) -> dict[str, str]:
    """Each wildcard rule's name, mapped to its twin's, or `Refused` naming why not."""
    for rule in rules:
        if rule.rest[2] != (BUCKET,):
            raise Refused(f"{rule.name} matches another bucket than shadow's")
    wildcard = [r for r in rules if r.key[0] == "wildcard"]
    if len(wildcard) > MOST:
        raise Refused(f"the bus holds {len(wildcard)} wildcard rules, more than {MOST}")
    suffix = [r for r in rules if r.key[0] == "suffix" and r.enabled]
    found = {}
    for rule in sorted(wildcard, key=lambda r: r.name):
        pattern = rule.key[1]
        ending = pattern[pattern.rfind("*") + 1 :]
        if "*" not in pattern or not ending.startswith("/") or len(ending) < 2:
            raise Refused(f"{rule.name} has no ending after its last *")
        match = [
            r
            for r in suffix
            if r.key[1] == ending and r.rest == rule.rest and r.targets == rule.targets
        ]
        if not match or not rule.targets:
            raise Refused(f"{rule.name} has no enabled twin matching {ending}")
        found[rule.name] = match[0].name
    return found


def _queue(arn: str) -> str:
    return arn.rsplit(":", 1)[-1]


def delete(client: Any, names: Iterable[str]) -> int:
    """Remove each named rule's targets, then delete the rule. Returns how many."""
    count = 0
    for name in names:
        ids = [
            target["Id"]
            for page in client.get_paginator("list_targets_by_rule").paginate(Rule=name)
            for target in page["Targets"]
        ]
        if ids:
            client.remove_targets(Rule=name, Ids=ids)
        client.delete_rule(Name=name)
        count += 1
    return count


def run(client: Any, deleting: bool, out: TextIO) -> int:
    """The steps in the docstring. Returns the exit code."""
    try:
        rules = read(client)
        pairs = twins(rules)
    except Refused as why:
        print(f"refused, nothing deleted: {why}", file=out)
        return 1
    if not pairs:
        print("no wildcard rule is left on shadow's bus", file=out)
        return 0
    by_name = {r.name: r for r in rules}
    for name, twin in pairs.items():
        queues = ", ".join(sorted(_queue(a) for a in by_name[name].targets))
        print(f"{name} -> {twin} ({by_name[name].key[1]}, to {queues})", file=out)
    print(f"{len(pairs)} wildcard rules, each with a twin", file=out)
    if not deleting:
        print("nothing deleted, because --delete was not given", file=out)
        return 0
    print(f"deleted {delete(client, pairs)} rules", file=out)
    after = read(client)
    left = [r.name for r in after if r.key[0] == "wildcard"]
    names = {r.name for r in after}
    missing = sorted(set(pairs.values()) - names)
    if left or missing:
        print(f"check failed: {len(left)} wildcard rules left, twins missing: {missing}", file=out)
        return 1
    print("check passed: no wildcard rule is left, and every twin is still there", file=out)
    return 0


def main(argv: Sequence[str] | None = None, client: Any = None, out: TextIO = sys.stdout) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--delete", action="store_true", help="delete the wildcard rules")
    args = parser.parse_args(argv)
    if client is None:
        import boto3

        client = boto3.client("events", region_name=REGION)
    return run(client, args.delete, out)


if __name__ == "__main__":
    sys.exit(main())
