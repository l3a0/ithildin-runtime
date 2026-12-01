"""Delete the rules on shadow's bus that match a key by wildcard, once each has a twin, for #362.

Shadow's bus held 30 rules that match a key by EventBridge's `wildcard` when routes moved
to matching the end of a key, as #357 measured. Each event one of them hears also reaches
the same queue through its twin: the enabled rule of shadow's prefix whose pattern is
the wildcard rule's, with its one key entry replaced by a `suffix` on the part after the
pattern's last `*`, and whose targets, ids aside, are the same. Every key a
`runs/shadow/*/<ending>` or `accounts/*/<ending>` pattern matches ends with that ending,
so the twin hears every event the wildcard rule hears and hands it to the same queue in
the same form. So deleting the wildcard rules leaves no reader without an event. The
apply role is refused `events:DeleteRule`, and `infra/ci/refuse_route_deletes.py` refuses
a plan that deletes a rule, so this is the owner's step, run as the shadow account's
admin role. docs/what-a-person-runs.md's `#### Delete shadow's wildcard rules` says when.

1. **It reads the bus.** Every rule whose name starts with `ithildin-shadow-`, its
   pattern, its state and its targets.
2. **It pairs each wildcard rule with its twin, or refuses.** It refuses, and deletes
   nothing, where a wildcard rule has no twin, where a rule of shadow's prefix matches
   another bucket or other than one key entry, or where the bus holds more than 30
   wildcard rules. A rule that matches no key, such as a session-ready alarm's, is left
   alone.
3. **Without `--delete` it stops there**, having printed each wildcard rule beside its twin.
4. **With `--delete` it deletes one rule at a time.** It removes the rule's targets, then
   deletes the rule, so no target is left on a missing rule.
5. **It reads the bus again** and fails unless no wildcard rule is left and every twin
   is still enabled with the same targets.

A run stopped partway is run again: it finds the wildcard rules left and deletes them. A
wildcard rule whose targets a stopped run already removed carries nothing, and pairs
with the suffix rule of the same reader, ending and pattern. A run that finds none prints
so and exits 0. It prints rule names and queue names, never an ARN, which names the
account, and of a call AWS refuses only the call and AWS's error code.

Usage: `uv run python scripts/delete_shadow_wildcard_rules.py [--delete]`, with the
shadow account's keys in the environment.
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TextIO

from botocore.exceptions import ClientError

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
    """One rule on the bus: its name, pattern, state and targets, each target without its id."""

    name: str
    pattern: Mapping[str, Any]
    enabled: bool
    targets: frozenset[str]

    @property
    def reader(self) -> str:
        """The reader the rule's name gives, such as `alpha` in `ithildin-shadow-alpha-<hash>`."""
        return self.name.removeprefix(PREFIX).rsplit("-", 1)[0]


@dataclass(frozen=True)
class Key:
    """A rule's one key entry, and every other part of its pattern, as text to compare."""

    form: str
    value: str
    rest: str


def key(rule: Rule) -> Key | None:
    """The rule's key, None for a rule that matches no key, or `Refused` naming why not."""
    detail = rule.pattern.get("detail")
    found = detail.get("object") if isinstance(detail, Mapping) else None
    entries = found.get("key") if isinstance(found, Mapping) else None
    if entries is None:
        return None
    if (
        not isinstance(entries, list)
        or len(entries) != 1
        or not isinstance(entries[0], Mapping)
        or len(entries[0]) != 1
    ):
        raise Refused(f"{rule.name} matches other than one key entry")
    ((form, value),) = entries[0].items()
    rest = copy.deepcopy(dict(rule.pattern))
    del rest["detail"]["object"]["key"]
    if rest["detail"].get("bucket") != {"name": [BUCKET]}:
        raise Refused(f"{rule.name} matches another bucket than shadow's")
    return Key(form, value, json.dumps(rest, sort_keys=True))


def read(client: Any) -> list[Rule]:
    """Every rule of shadow's prefix on the default bus, with its targets."""
    found = []
    for page in client.get_paginator("list_rules").paginate(NamePrefix=PREFIX):
        for rule in page["Rules"]:
            targets = frozenset(
                json.dumps({k: v for k, v in target.items() if k != "Id"}, sort_keys=True)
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
    """Each wildcard rule's name, mapped to its twin's, or `Refused` naming why not.

    A twin is an enabled suffix rule whose pattern is the wildcard rule's with the key
    replaced by the ending after its last `*`, and whose targets, ids aside, are the
    same. A wildcard rule with no target, which a run stopped partway leaves, carries
    nothing, and its twin is the rule of the same reader that a twin would be.
    """
    keys = {r.name: key(r) for r in rules}
    wildcard = [r for r in rules if (k := keys[r.name]) and k.form == "wildcard"]
    if len(wildcard) > MOST:
        raise Refused(f"the bus holds {len(wildcard)} wildcard rules, more than {MOST}")
    suffix = [r for r in rules if (k := keys[r.name]) and k.form == "suffix" and r.enabled]
    found = {}
    for rule in sorted(wildcard, key=lambda r: r.name):
        mine = keys[rule.name]
        assert mine is not None
        ending = mine.value[mine.value.rfind("*") + 1 :]
        if "*" not in mine.value or not ending.startswith("/") or len(ending) < 2:
            raise Refused(f"{rule.name} has no ending after its last *")
        match = [
            r
            for r in suffix
            if (theirs := keys[r.name])
            and theirs.value == ending
            and theirs.rest == mine.rest
            and r.targets
            and (r.targets == rule.targets or (not rule.targets and r.reader == rule.reader))
        ]
        if not match:
            raise Refused(f"{rule.name} has no enabled twin matching {ending}")
        found[rule.name] = match[0].name
    return found


def _queues(rule: Rule) -> str:
    arns = (json.loads(target).get("Arn", "") for target in rule.targets)
    return ", ".join(sorted(arn.rsplit(":", 1)[-1] for arn in arns)) or "no target"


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
        print(f"{name} -> {twin} (to {_queues(by_name[name])})", file=out)
    print(f"{len(pairs)} wildcard rules, each with a twin", file=out)
    if not deleting:
        print("nothing deleted, because --delete was not given", file=out)
        return 0
    print(f"deleted {delete(client, pairs)} rules", file=out)
    after = {r.name: r for r in read(client)}
    left = [r for r in after.values() if (k := key(r)) and k.form == "wildcard"]
    changed = sorted(
        twin
        for twin in set(pairs.values())
        if twin not in after
        or not after[twin].enabled
        or after[twin].targets != by_name[twin].targets
    )
    if left or changed:
        print(f"check failed: {len(left)} wildcard rules left, twins changed: {changed}", file=out)
        return 1
    print("check passed: no wildcard rule is left, and every twin is as it was", file=out)
    return 0


def main(argv: Sequence[str] | None = None, client: Any = None, out: TextIO = sys.stdout) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--delete", action="store_true", help="delete the wildcard rules")
    args = parser.parse_args(argv)
    if client is None:
        import boto3

        client = boto3.client("events", region_name=REGION)
    try:
        return run(client, args.delete, out)
    except ClientError as error:
        # AWS's message can name the account, so only its code is printed.
        code = error.response.get("Error", {}).get("Code", "an error")
        print(f"stopped: AWS answered {error.operation_name} with {code}; run again", file=out)
        return 1


if __name__ == "__main__":
    sys.exit(main())
