"""Each AWS environment's routes file and the configuration that applies it agree with the
release's table."""

from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path

import pytest

from ithildinruntime.core import (
    BUNDLE_STRATEGIES,
    STRATEGIES,
    EventKind,
    Route,
    kill_switch_key,
    load_strategies,
    run_stop_key,
)
from ithildinruntime.runtime.deployment import (
    ENVIRONMENTS,
    WORKERS,
    listed_routes,
    stage_table,
)
from ithildinruntime.runtime.loop import QueueSettings, routes, routes_file
from tests.support import environment_routes_file as generator
from tests.support.tables import deployment_table

INFRA = Path(__file__).parents[1] / "infra"
EACH = pytest.mark.parametrize("name", generator.ROUTED)


def test_every_environment_on_aws_has_its_routes() -> None:
    assert generator.ROUTED == ("shadow", "paper")
    assert sorted(p.parent.name for p in INFRA.glob("*/routes.json")) == sorted(
        (*generator.ROUTED, "test")
    )


def test_an_environment_with_no_aws_has_no_routes() -> None:
    with pytest.raises(ValueError, match="ci runs on one machine with no AWS"):
        generator.text("ci")


@EACH
def test_the_committed_routes_file_is_what_the_generator_writes(name: str) -> None:
    committed = generator.path(name).read_text()
    assert committed == generator.text(name), (
        f"{generator.path(name)} differs from what the generator writes. "
        f"Rewrite it with `{generator.COMMAND}`, and commit the result."
    )


@EACH
def test_every_route_of_the_deployment_has_a_rule_on_its_own_bucket(name: str) -> None:
    place = ENVIRONMENTS[name]
    document = json.loads(generator.text(name, '{"rules": []}'))
    wanted = {
        *routes(deployment_table(place.deployment), place.deployment.name),
        *listed_routes(place.deployment.name),
    }
    assert sorted(r["name"] for r in document["rules"]) == sorted(r.name for r in wanted)
    assert {r["pattern"]["detail"]["bucket"]["name"][0] for r in document["rules"]} == {
        place.bucket
    }
    # Every worker hears at least the run's stop, so each has a queue.
    assert [q["reader"] for q in document["queues"]] == sorted(WORKERS)


@EACH
def test_each_listed_id_has_every_rule_its_stages_need(name: str) -> None:
    """A table over the listed ids, whatever their settings, routes nothing the file lacks."""
    (settings,) = load_strategies(STRATEGIES, ["drill_rest"])
    committed = {r["name"] for r in json.loads(generator.path(name).read_text())["rules"]}
    for one in BUNDLE_STRATEGIES:
        table = stage_table([dataclasses.replace(settings, name=one)])
        wanted = routes(table, ENVIRONMENTS[name].deployment.name)
        assert {r.name for r in wanted} <= committed
        own = [r for r in wanted if f"/{one}/" in r.key]
        assert len(own) == 4
        assert set(own) <= set(listed_routes(ENVIRONMENTS[name].deployment.name))


@EACH
def test_a_listed_id_that_reads_its_holdings_has_the_rule_for_recovers_result(name: str) -> None:
    """The generator lists it for a table where no strategy asks, as each table is today."""
    deployment = ENVIRONMENTS[name].deployment
    (settings,) = load_strategies(STRATEGIES, ["drill_rest"])
    asks = dataclasses.replace(settings, name=BUNDLE_STRATEGIES[0], reads_holdings=True)
    listed = {*routes(deployment_table(deployment), deployment.name)}
    more = {*routes(stage_table([asks]), deployment.name)} - listed
    assert "/execution/recover/result.json" in {r.key for r in more if r.reader == "alpha"}
    assert more <= set(listed_routes(deployment.name))


def test_the_listed_ids_only_grow() -> None:
    """An id names one strategy for good, so none is ever dropped or reused. Add to the end."""
    assert BUNDLE_STRATEGIES[:2] == ("s00", "s01")


@EACH
def test_each_queue_hides_a_message_for_as_long_as_the_sqs_adapter_expects(name: str) -> None:
    place = ENVIRONMENTS[name]
    document = json.loads(generator.text(name))
    # runtime/entry.py hands the SQS adapter `Environment.visibility`, so a queue set to
    # anything else hands a message out again while its worker still holds it, or holds it
    # longer than the worker expects.
    assert place.visibility == 60
    assert {q["visibility_timeout_seconds"] for q in document["queues"]} == {place.visibility}
    assert {q["max_receive_count"] for q in document["queues"]} == {1000}


def _module_setting(name: str, setting: str) -> str:
    main = INFRA / name / "main.tf"
    found = re.findall(rf'^\s*{setting}\s*=\s*"([^"]*)"\s*$', main.read_text(), re.MULTILINE)
    assert len(found) == 1, f"{main} sets {setting} {len(found)} times, not once"
    return found[0]


@EACH
def test_the_configuration_names_each_queue_as_the_release_does(name: str) -> None:
    place = ENVIRONMENTS[name]
    prefix = _module_setting(name, "name_prefix")
    assert prefix == place.queue_prefix
    # infra/modules/routes names each queue `<name_prefix>-<reader>`, and its tests pin that.
    for worker in WORKERS:
        assert f"{prefix}-{worker}" == place.queue_name(worker)
    assert _module_setting(name, "bucket") == place.bucket
    # The state key the apply role may write, from infra/modules/bootstrap/roles.tf.
    assert _module_setting(name, "key") == f"{name}/terraform.tfstate"


@EACH
def test_a_rule_the_table_drops_stays_with_its_readers_queue(name: str) -> None:
    place = ENVIRONMENTS[name]
    # An earlier file that also held a route no release names any more, for a reader no
    # stage reads for any more.
    gone = Route("retired", EventKind.CREATED, "/retired/result.json")
    table = generator.kept(generator.text(name, '{"rules": []}'))
    settings = QueueSettings(place.visibility, generator.MAX_RECEIVES)
    earlier = routes_file(
        (*table, gone), {r.reader: settings for r in (*table, gone)}, place.bucket
    )
    document = json.loads(generator.text(name, earlier))
    assert gone.name in [r["name"] for r in document["rules"]]
    assert "retired" in [q["reader"] for q in document["queues"]]
    assert {r.name for r in table} <= {r["name"] for r in document["rules"]}


@EACH
def test_every_rule_matches_by_suffix(name: str) -> None:
    """The 30 wildcard rules were deleted by hand under #362, so none is left or added."""
    place = ENVIRONMENTS[name]
    committed = generator.path(name).read_text()
    document = json.loads(committed)
    forms = [next(iter(r["pattern"]["detail"]["object"]["key"][0])) for r in document["rules"]]
    assert forms and set(forms) == {"suffix"}
    table = routes(deployment_table(place.deployment), place.deployment.name)
    names = {r["name"] for r in document["rules"]}
    assert {r.name for r in table} <= names
    # Every rule read back keeps its name.
    assert {r.name for r in generator.kept(committed)} == names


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
        generator.kept(json.dumps({"rules": [rule]}))


@EACH
def test_every_worker_hears_the_runs_stop_and_execution_every_switch(name: str) -> None:
    """Each route is checked against the key the key builder writes, not its own string."""
    place = ENVIRONMENTS[name]
    table = routes(deployment_table(place.deployment), place.deployment.name)
    stop = run_stop_key(place.deployment.name, "2026-12-01")
    for worker in WORKERS:
        assert any(r.reader == worker and r.matches(EventKind.CREATED, stop) for r in table)
    for account in (place.deployment.account, "a-2"):
        switch = kill_switch_key(account)
        assert any(r.reader == "execution" and r.matches(EventKind.CREATED, switch) for r in table)


@EACH
def test_each_bus_stays_well_under_its_rule_quota(name: str) -> None:
    """EventBridge holds 300 rules on a bus, and an apply past it would be refused."""
    rules = json.loads(generator.path(name).read_text())["rules"]
    assert len(rules) <= generator.RULE_LIMIT * 3 // 4
