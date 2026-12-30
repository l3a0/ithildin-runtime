"""Each AWS environment's routes file, `infra/<environment>/routes.json`, and the command that
writes them.

A file holds every route the environment's deployment's stage table needs, from
`what_runs` in `runtime/deployment.py`, so the queues and rules its apply makes
are the ones its workers read. It also holds the rules of every id a strategy bundle may name
a strategy by, from `listed_routes`, on every environment, so a bundle needs no apply before
it runs and the public file never says which environment runs one.

`ROUTED` names the environments that have a file: every row of `ENVIRONMENTS` that runs on
AWS, shadow and paper today. `tests/test_environment_routes.py`
fails when a committed file differs from what this module writes. Rewrite them all with

    uv run python -m tests.support.environment_routes_file

Each queue's visibility timeout is `Environment.visibility`, the value
`runtime/entry.py` hands the SQS adapter, so a queue never hands a message out
again while its worker still holds it.

Rules only grow on shadow, paper and live, as design.md's "Rules only grow, and a release
checks them" says, so a rolled-back pin still finds every rule it needs. So a file holds
the table's routes and every rule the committed file already holds, and a route the
table drops keeps its rule and its reader's queue. What holds a rule against a hand
edit or a revert that drops it from the file is each apply job's guard,
`infra/ci/refuse_route_deletes.py`, which refuses the plan before the apply, with the
apply role's refusal of each delete as a backstop.

Each queue moves a message to its dead-letter queue only after `MAX_RECEIVES`
receives, because the receive loop hands a message back on purpose and each hand
back counts as a receive: an event that arrives while every handler is busy, a kept
run that is owed again, and every message a stopping loop still holds. A count as
low as test's 3 would move a live hint to the dead-letter queue during a backlog. The
price is that a message nothing ever deletes reaches the dead-letter queue only after
1,000 receives.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from ithildinruntime.core import EventKind, Route
from ithildinruntime.runtime.deployment import ENVIRONMENTS, FROM_IMAGE, listed_routes, what_runs
from ithildinruntime.runtime.loop import QueueSettings, routes, routes_file

# Every environment on AWS, whose apply makes the queues and rules its routes file lists.
ROUTED = tuple(name for name, place in ENVIRONMENTS.items() if place.machine is None)

INFRA = Path(__file__).parents[2] / "infra"
COMMAND = "uv run python -m tests.support.environment_routes_file"

# SQS's largest receive count.
MAX_RECEIVES = 1000

# EventBridge's default quota of rules on a bus, which Service Quotas lists as "Number of
# rules". `tests/test_environment_routes.py` fails once a file passes three quarters of it,
# the warning that the quota is near, since rules only grow. A raised quota moves this.
RULE_LIMIT = 300


def path(environment: str) -> Path:
    """Where `environment`'s routes file is committed, beside the configuration that reads it."""
    return INFRA / environment / "routes.json"


def kept(committed: str) -> tuple[Route, ...]:
    """Every route whose rule a routes file holds, read back from its patterns.

    Every rule matches its key by `suffix`. The 30 rules that matched by wildcard
    were deleted by hand under #362, so a rule of any other form is refused.
    """
    found = []
    for rule in json.loads(committed)["rules"]:
        ((form, key),) = rule["pattern"]["detail"]["object"]["key"][0].items()
        if form != "suffix":
            raise ValueError(f"rule {rule['name']} matches its key by {form}")
        found.append(Route(rule["reader"], EventKind(rule["pattern"]["detail-type"][0]), key))
    return tuple(found)


def text(environment: str, committed: str | None = None) -> str:
    """The file's exact text: the table's routes and every rule `committed` holds.

    `committed` defaults to the environment's file as it stands, or none where it does
    not exist.
    """
    place = ENVIRONMENTS[environment]
    if place.machine is not None:
        raise ValueError(f"{environment} runs on one machine with no AWS, so it has no routes")
    if committed is None:
        written = path(environment)
        committed = written.read_text() if written.exists() else '{"rules": []}'
    # The table gives the image's strategies, and `listed_routes` every id a bundle may name one by.
    image = what_runs(replace(place, strategies_from=FROM_IMAGE))
    rules = (
        *routes(image.table(), place.deployment.name),
        *listed_routes(place.deployment.name),
        *kept(committed),
    )
    settings = QueueSettings(
        visibility_timeout_seconds=place.visibility, max_receive_count=MAX_RECEIVES
    )
    queues = {r.reader: settings for r in rules}
    return routes_file(rules, queues, place.bucket)


if __name__ == "__main__":
    for name in ROUTED:
        path(name).write_text(text(name))
        print(f"wrote {path(name)}")
