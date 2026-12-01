"""Shadow's routes file, `infra/shadow/routes.json`, and the command that writes it.

The file holds every route the shadow deployment's stage table needs, from
`deployment_table` in `runtime/deployment.py`, so the queues and rules shadow's
apply makes are the ones its workers read. `tests/test_shadow_routes.py` fails
when the committed file differs from what this module writes. Rewrite it with

    uv run python -m tests.support.shadow_routes_file

Each queue's visibility timeout is `Environment.visibility`, the value
`runtime/entry.py` hands the SQS adapter, so a queue never hands a message out
again while its worker still holds it.

Rules only grow on shadow, as design.md's "Rules only grow, and a release checks
them" says, so a rolled-back pin still finds every rule it needs. The 30 rules that
match by wildcard, which shadow's bus held before routes matched by suffix, stay
beside the suffix rules that hear the same events, until the owner deletes them by
hand under #362, so each of those events reaches
its reader twice, which a reader already handles. So the file holds
the table's routes and every rule the committed file already holds, and a route the
table drops keeps its rule and its reader's queue. What holds a rule against a hand
edit or a revert that drops it from the file is the shadow apply job's guard,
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
from pathlib import Path

from ithildinruntime.core import EventKind, Route
from ithildinruntime.runtime.deployment import ENVIRONMENTS, deployment_table
from ithildinruntime.runtime.loop import QueueSettings, routes, routes_file

SHADOW = ENVIRONMENTS["shadow"]

PATH = Path(__file__).parents[2] / "infra" / "shadow" / "routes.json"
COMMAND = "uv run python -m tests.support.shadow_routes_file"

# SQS's largest receive count.
MAX_RECEIVES = 1000

# EventBridge's default quota of rules on a bus, which Service Quotas lists as "Number of
# rules". `tests/test_shadow_routes.py` fails once the file passes three quarters of it,
# the warning that the quota is near, since rules only grow. A raised quota moves this.
# EventBridge also refuses a bus more than 30 rules that match by wildcard, which
# Service Quotas does not list, as #357 measured.
RULE_LIMIT = 300


def kept(committed: str) -> tuple[Route, ...]:
    """Every route whose rule a routes file holds, read back from its patterns.

    A rule matches its key by `suffix`, or by `wildcard` where it is one of the 30
    rules shadow's bus held before routes matched by suffix. EventBridge refuses a
    bus a 31st rule that matches by wildcard, so those stay and no route adds one.
    """
    found = []
    for rule in json.loads(committed)["rules"]:
        ((form, key),) = rule["pattern"]["detail"]["object"]["key"][0].items()
        if form not in ("suffix", "wildcard"):
            raise ValueError(f"rule {rule['name']} matches its key by {form}")
        route = Route(
            rule["reader"],
            EventKind(rule["pattern"]["detail-type"][0]),
            key,
            wildcard=form == "wildcard",
        )
        found.append(route)
    return tuple(found)


def text(committed: str | None = None) -> str:
    """The file's exact text: the table's routes and every rule `committed` holds.

    `committed` defaults to the file as it stands, or none where it does not exist.
    """
    if committed is None:
        committed = PATH.read_text() if PATH.exists() else '{"rules": []}'
    rules = (
        *routes(deployment_table(SHADOW.deployment), SHADOW.deployment.name),
        *kept(committed),
    )
    settings = QueueSettings(
        visibility_timeout_seconds=SHADOW.visibility, max_receive_count=MAX_RECEIVES
    )
    queues = {r.reader: settings for r in rules}
    return routes_file(rules, queues, SHADOW.bucket)


if __name__ == "__main__":
    PATH.write_text(text())
    print(f"wrote {PATH}")
