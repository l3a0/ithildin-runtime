"""Shadow's routes file and the configuration that applies it agree with the release's table."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from ithildinruntime.core import EventKind, Route, kill_switch_key, run_stop_key
from ithildinruntime.runtime.deployment import ENVIRONMENTS, WORKERS, deployment_table
from ithildinruntime.runtime.loop import QueueSettings, routes, routes_file
from tests.support import shadow_routes_file

SHADOW = ENVIRONMENTS["shadow"]
MAIN = Path(__file__).parents[1] / "infra" / "shadow" / "main.tf"


def test_the_committed_routes_file_is_what_the_generator_writes() -> None:
    committed = shadow_routes_file.PATH.read_text()
    assert committed == shadow_routes_file.text(), (
        f"{shadow_routes_file.PATH} differs from what the generator writes. "
        f"Rewrite it with `{shadow_routes_file.COMMAND}`, and commit the result."
    )


def test_every_route_of_the_shadow_deployment_has_a_rule_on_shadows_bucket() -> None:
    document = json.loads(shadow_routes_file.text('{"rules": []}'))
    wanted = routes(deployment_table(SHADOW.deployment), SHADOW.deployment.name)
    assert [r["name"] for r in document["rules"]] == [r.name for r in wanted]
    assert {r["pattern"]["detail"]["bucket"]["name"][0] for r in document["rules"]} == {
        SHADOW.bucket
    }
    # Every worker hears at least the run's stop, so each has a queue.
    assert [q["reader"] for q in document["queues"]] == sorted(WORKERS)


def test_each_queue_hides_a_message_for_as_long_as_the_sqs_adapter_expects() -> None:
    document = json.loads(shadow_routes_file.text())
    # runtime/entry.py hands the SQS adapter `Environment.visibility`, so a queue set to
    # anything else hands a message out again while its worker still holds it, or holds it
    # longer than the worker expects.
    assert SHADOW.visibility == 60
    assert {q["visibility_timeout_seconds"] for q in document["queues"]} == {SHADOW.visibility}
    assert {q["max_receive_count"] for q in document["queues"]} == {1000}


def _module_setting(name: str) -> str:
    text = MAIN.read_text()
    found = re.findall(rf'^\s*{name}\s*=\s*"([^"]*)"\s*$', text, re.MULTILINE)
    assert len(found) == 1, f"{MAIN.name} sets {name} {len(found)} times, not once"
    return found[0]


def test_the_configuration_names_each_queue_as_the_release_does() -> None:
    prefix = _module_setting("name_prefix")
    assert prefix == SHADOW.queue_prefix
    # infra/modules/routes names each queue `<name_prefix>-<reader>`, and its tests pin that.
    for worker in WORKERS:
        assert f"{prefix}-{worker}" == SHADOW.queue_name(worker)
    assert _module_setting("bucket") == SHADOW.bucket


def test_a_rule_the_table_drops_stays_with_its_readers_queue() -> None:
    # An earlier file that also held a route no release names any more, for a reader no
    # stage reads for any more.
    gone = Route("retired", EventKind.CREATED, "/retired/result.json")
    table = shadow_routes_file.kept(shadow_routes_file.text('{"rules": []}'))
    settings = QueueSettings(SHADOW.visibility, shadow_routes_file.MAX_RECEIVES)
    earlier = routes_file(
        (*table, gone), {r.reader: settings for r in (*table, gone)}, SHADOW.bucket
    )
    document = json.loads(shadow_routes_file.text(earlier))
    assert gone.name in [r["name"] for r in document["rules"]]
    assert "retired" in [q["reader"] for q in document["queues"]]
    assert {r.name for r in table} <= {r["name"] for r in document["rules"]}


def test_the_wildcard_rules_shadows_bus_holds_stay_and_no_route_adds_one() -> None:
    """EventBridge refuses a bus a 31st rule that matches by wildcard, as #357 measured."""
    document = json.loads(shadow_routes_file.PATH.read_text())
    forms = [next(iter(r["pattern"]["detail"]["object"]["key"][0])) for r in document["rules"]]
    assert forms.count("wildcard") == 30
    assert set(forms) == {"wildcard", "suffix"}
    # Every route the table needs is a suffix rule, so none of them adds a wildcard.
    table = routes(deployment_table(SHADOW.deployment), SHADOW.deployment.name)
    assert not any(r.wildcard for r in table)
    names = {r["name"] for r in document["rules"]}
    assert {r.name for r in table} <= names
    # A wildcard rule read back keeps its form and so its name, and a file without it
    # keeps the suffix rules alone.
    kept = shadow_routes_file.kept(shadow_routes_file.PATH.read_text())
    assert sum(r.wildcard for r in kept) == 30
    assert {r.name for r in kept} == names


def test_a_rule_matching_its_key_another_way_is_refused() -> None:
    rule = {
        "name": "alpha-x",
        "reader": "alpha",
        "pattern": {
            "detail-type": ["Object Created"],
            "detail": {"object": {"key": [{"prefix": "runs/"}]}},
        },
    }
    with pytest.raises(ValueError, match="matches its key by prefix"):
        shadow_routes_file.kept(json.dumps({"rules": [rule]}))


def test_every_worker_hears_the_runs_stop_and_execution_every_switch() -> None:
    """Each route is checked against the key the key builder writes, not its own string."""
    table = routes(deployment_table(SHADOW.deployment), SHADOW.deployment.name)
    stop = run_stop_key(SHADOW.deployment.name, "2026-12-01")
    for worker in WORKERS:
        assert any(r.reader == worker and r.matches(EventKind.CREATED, stop) for r in table)
    for account in ("shadow1", "a-2"):
        switch = kill_switch_key(account)
        assert any(r.reader == "execution" and r.matches(EventKind.CREATED, switch) for r in table)


def test_shadows_bus_stays_well_under_its_rule_quota() -> None:
    """EventBridge holds 300 rules on a bus, and an apply past it would be refused."""
    rules = json.loads(shadow_routes_file.PATH.read_text())["rules"]
    assert len(rules) <= shadow_routes_file.RULE_LIMIT * 3 // 4
