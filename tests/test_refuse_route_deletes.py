"""The shadow apply job's guard refuses a plan that would remove a queue, rule, target or policy."""

from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
from types import ModuleType

import pytest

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


def test_an_empty_plan_passes() -> None:
    assert guard.main(io.StringIO(json.dumps({})), io.StringIO()) == 0


def test_the_shadow_apply_job_runs_the_guard_between_plan_and_apply() -> None:
    text = WORKFLOW.read_text()
    job = text[text.index("  apply-shadow:") :]
    plan, guarded, apply = (
        job.index("- name: Plan"),
        job.index("refuse_route_deletes.py"),
        job.index("- name: Apply"),
    )
    assert plan < guarded < apply
