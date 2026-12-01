"""The shadow apply job's guard refuses a plan that would remove or disable a route."""

from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
from types import ModuleType

import pytest
import yaml

SCRIPT = Path(__file__).parents[1] / "infra" / "ci" / "refuse_route_deletes.py"
WORKFLOW = Path(__file__).parents[1] / ".github" / "workflows" / "infra.yml"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("refuse_route_deletes", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _load()


def _plan(*changes: tuple[str, str, list[str]]) -> dict:
    return {
        "resource_changes": [
            {"address": address, "type": kind, "change": {"actions": actions}}
            for address, kind, actions in changes
        ]
    }


@pytest.mark.parametrize(
    "kind",
    [
        "aws_cloudwatch_event_rule",
        "aws_cloudwatch_event_target",
        "aws_sqs_queue",
        "aws_sqs_queue_policy",
        "aws_sqs_queue_redrive_allow_policy",
    ],
)
@pytest.mark.parametrize("actions", [["delete"], ["delete", "create"], ["create", "delete"]])
def test_a_delete_or_replace_of_a_routes_resource_is_refused(kind, actions) -> None:
    out = io.StringIO()
    plan = _plan((f'module.routes.{kind}.this["data-x"]', kind, actions))
    assert guard.main(io.StringIO(json.dumps(plan)), out) == 1
    assert f"module.routes.{kind}.this[…]: {'/'.join(actions)}" in out.getvalue()
    # The key, which can carry a value, is never printed.
    assert "data-x" not in out.getvalue()


def test_creates_updates_and_other_deletes_pass() -> None:
    plan = _plan(
        (
            'module.routes.aws_cloudwatch_event_rule.this["a"]',
            "aws_cloudwatch_event_rule",
            ["create"],
        ),
        ('module.routes.aws_sqs_queue.this["a"]', "aws_sqs_queue", ["update"]),
        ('module.routes.aws_sqs_queue_policy.this["a"]', "aws_sqs_queue_policy", ["no-op"]),
        ("aws_scheduler_schedule.due", "aws_scheduler_schedule", ["delete"]),
    )
    out = io.StringIO()
    assert guard.main(io.StringIO(json.dumps(plan)), out) == 0


def _change(address: str, kind: str, actions: list[str], after: dict | None) -> dict:
    return {"address": address, "type": kind, "change": {"actions": actions, "after": after}}


@pytest.mark.parametrize("after", [{"state": "DISABLED"}, {"is_enabled": False}])
def test_a_rule_left_disabled_is_refused(after) -> None:
    rule = 'module.routes.aws_cloudwatch_event_rule.this["data-x"]'
    plan = {"resource_changes": [_change(rule, "aws_cloudwatch_event_rule", ["update"], after)]}
    out = io.StringIO()
    assert guard.main(io.StringIO(json.dumps(plan)), out) == 1
    assert "module.routes.aws_cloudwatch_event_rule.this[…]: disable" in out.getvalue()


@pytest.mark.parametrize(
    "after", [{"state": "ENABLED"}, {"state": None, "is_enabled": None}, None, {}]
)
def test_a_rule_left_enabled_or_unset_passes(after) -> None:
    rule = 'module.routes.aws_cloudwatch_event_rule.this["data-x"]'
    plan = {"resource_changes": [_change(rule, "aws_cloudwatch_event_rule", ["update"], after)]}
    assert guard.main(io.StringIO(json.dumps(plan)), io.StringIO()) == 0


def test_the_session_ready_checks_own_route_may_go_and_every_other_address_is_guarded() -> None:
    gone = ["delete"]
    exempt = _plan(
        (
            "module.session_ready.aws_cloudwatch_event_rule.page[0]",
            "aws_cloudwatch_event_rule",
            gone,
        ),
        ("module.session_ready.aws_sqs_queue.dead_letter", "aws_sqs_queue", gone),
    )
    assert guard.main(io.StringIO(json.dumps(exempt)), io.StringIO()) == 0
    outside = _plan(("aws_cloudwatch_event_rule.x", "aws_cloudwatch_event_rule", gone))
    assert guard.main(io.StringIO(json.dumps(outside)), io.StringIO()) == 1


@pytest.mark.parametrize("unknown", [{"state": True}, {"is_enabled": True}])
def test_a_rule_whose_state_the_plan_does_not_know_yet_is_refused(unknown) -> None:
    change = _change(
        'module.routes.aws_cloudwatch_event_rule.this["data-x"]',
        "aws_cloudwatch_event_rule",
        ["update"],
        {"state": None},
    )
    change["change"]["after_unknown"] = unknown
    plan = {"resource_changes": [change]}
    assert guard.main(io.StringIO(json.dumps(plan)), io.StringIO()) == 1


def test_a_route_moved_into_the_session_ready_module_is_still_guarded() -> None:
    change = _change(
        'module.session_ready.aws_sqs_queue_policy.this["alpha"]',
        "aws_sqs_queue_policy",
        ["delete"],
        None,
    )
    change["previous_address"] = 'module.routes.aws_sqs_queue_policy.this["alpha"]'
    plan = {"resource_changes": [change]}
    assert guard.main(io.StringIO(json.dumps(plan)), io.StringIO()) == 1


def test_a_module_whose_name_only_starts_like_the_session_ready_check_is_guarded() -> None:
    plan = _plan(("module.session_ready_x.aws_sqs_queue.q", "aws_sqs_queue", ["delete"]))
    assert guard.main(io.StringIO(json.dumps(plan)), io.StringIO()) == 1


def test_an_empty_plan_passes() -> None:
    assert guard.main(io.StringIO(json.dumps({})), io.StringIO()) == 0


def _shadow_steps() -> list[dict]:
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    return jobs["apply-shadow"]["steps"]


def _run(steps: list[dict], name: str) -> dict:
    found = [s for s in steps if s.get("name") == name]
    assert len(found) == 1, f"the shadow apply job has {len(found)} steps named {name!r}"
    return found[0]


def test_the_shadow_apply_job_runs_the_guard_on_the_plan_it_then_applies() -> None:
    steps = _shadow_steps()
    names = [s.get("name") for s in steps]
    guard_name = "Refuse a plan that removes or disables a queue, rule, target or queue policy"
    assert names.index("Plan") < names.index(guard_name) < names.index("Apply")
    plan, guard_step, apply = _run(steps, "Plan"), _run(steps, guard_name), _run(steps, "Apply")
    # The guard reads the plan file the Apply step applies, and nothing lets a failure pass.
    assert " ".join(guard_step["run"].replace("\\\n", " ").split()) == (
        'tofu -chdir=infra/shadow show -json "$RUNNER_TEMP/shadow.tfplan" '
        "| python3 infra/ci/refuse_route_deletes.py"
    )
    assert '-out="$RUNNER_TEMP/shadow.tfplan"' in plan["run"]
    assert " ".join(apply["run"].replace("\\\n", " ").split()).endswith(
        '"$RUNNER_TEMP/shadow.tfplan" > /dev/null'
    )
    assert "auto-approve" not in apply["run"]
    for step in (plan, guard_step, apply):
        assert "continue-on-error" not in step and "if" not in step
    # bash adds pipefail, so a failed `tofu show` fails the guard too.
    assert yaml.safe_load(WORKFLOW.read_text())["defaults"]["run"]["shell"] == "bash"
