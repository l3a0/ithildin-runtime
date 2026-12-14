"""Shadow's and paper's apply jobs' guard refuses a plan that would remove or disable a route."""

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
ON_SHADOW = ["--environment", "shadow"]
RUNBOOK = Path(__file__).parents[1] / "docs" / "what-a-person-runs.md"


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
    assert guard.main(io.StringIO(json.dumps(plan)), out, ON_SHADOW) == 1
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
    assert guard.main(io.StringIO(json.dumps(plan)), out, ON_SHADOW) == 0


def _change(address: str, kind: str, actions: list[str], after: dict | None) -> dict:
    return {"address": address, "type": kind, "change": {"actions": actions, "after": after}}


@pytest.mark.parametrize("after", [{"state": "DISABLED"}, {"is_enabled": False}])
def test_a_rule_left_disabled_is_refused(after) -> None:
    rule = 'module.routes.aws_cloudwatch_event_rule.this["data-x"]'
    plan = {"resource_changes": [_change(rule, "aws_cloudwatch_event_rule", ["update"], after)]}
    out = io.StringIO()
    assert guard.main(io.StringIO(json.dumps(plan)), out, ON_SHADOW) == 1
    assert "module.routes.aws_cloudwatch_event_rule.this[…]: disable" in out.getvalue()


@pytest.mark.parametrize(
    "after", [{"state": "ENABLED"}, {"state": None, "is_enabled": None}, None, {}]
)
def test_a_rule_left_enabled_or_unset_passes(after) -> None:
    rule = 'module.routes.aws_cloudwatch_event_rule.this["data-x"]'
    plan = {"resource_changes": [_change(rule, "aws_cloudwatch_event_rule", ["update"], after)]}
    assert guard.main(io.StringIO(json.dumps(plan)), io.StringIO(), ON_SHADOW) == 0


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
    out = io.StringIO()
    assert guard.main(io.StringIO(json.dumps(plan)), out, ON_SHADOW) == 1
    assert "module.routes.aws_cloudwatch_event_rule.this[…]: disable" in out.getvalue()
    assert "data-x" not in out.getvalue()


@pytest.mark.parametrize(
    "address",
    [
        "module.session_ready.aws_cloudwatch_event_rule.page[0]",
        "module.session_ready.aws_sqs_queue.dead_letter",
        "aws_cloudwatch_event_rule.x",
    ],
)
def test_every_address_is_guarded_whatever_module_holds_it(address) -> None:
    kind = address.split(".")[-2]
    plan = _plan((address, kind, ["delete"]))
    assert guard.main(io.StringIO(json.dumps(plan)), io.StringIO(), ON_SHADOW) == 1


def test_a_rule_created_disabled_is_refused_wherever_it_sits() -> None:
    # PutRule acts on the rule's name, so a new resource can disable a route's rule.
    rule = 'module.session_ready.aws_cloudwatch_event_rule.page["x"]'
    change = _change(rule, "aws_cloudwatch_event_rule", ["create"], {"state": "DISABLED"})
    plan = {"resource_changes": [change]}
    assert guard.main(io.StringIO(json.dumps(plan)), io.StringIO(), ON_SHADOW) == 1


def test_an_empty_plan_passes() -> None:
    assert guard.main(io.StringIO(json.dumps({})), io.StringIO(), ON_SHADOW) == 0


def _steps(environment: str) -> list[dict]:
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    return jobs[f"apply-{environment}"]["steps"]


def _run(steps: list[dict], name: str) -> dict:
    found = [s for s in steps if s.get("name") == name]
    assert len(found) == 1, f"the apply job has {len(found)} steps named {name!r}"
    return found[0]


@pytest.mark.parametrize("environment", guard.ENVIRONMENTS)
def test_each_apply_job_runs_the_guard_on_the_plan_it_then_applies(environment: str) -> None:
    steps = _steps(environment)
    names = [s.get("name") for s in steps]
    guard_name = "Refuse a plan that removes or disables a queue, rule, target or queue policy"
    assert names.index("Plan") < names.index(guard_name) < names.index("Apply")
    plan, guard_step, apply = _run(steps, "Plan"), _run(steps, guard_name), _run(steps, "Apply")
    # The guard reads the plan file the Apply step applies, names its own environment, and
    # nothing lets a failure pass.
    assert " ".join(guard_step["run"].replace("\\\n", " ").split()) == (
        f'tofu -chdir=infra/{environment} show -json "$RUNNER_TEMP/{environment}.tfplan" '
        f"| python3 infra/ci/refuse_route_deletes.py --environment {environment}"
    )
    assert f'-out="$RUNNER_TEMP/{environment}.tfplan"' in plan["run"]
    assert " ".join(apply["run"].replace("\\\n", " ").split()).endswith(
        f'"$RUNNER_TEMP/{environment}.tfplan" > /dev/null'
    )
    assert "auto-approve" not in apply["run"]
    for step in (plan, guard_step, apply):
        assert "continue-on-error" not in step
    assert "if" not in plan and "if" not in guard_step
    # The apply skips only where a window check left the job to change nothing.
    assert apply["if"] == (
        "steps.window.outputs.wait != 'true' && steps.window_again.outputs.wait != 'true'"
    )
    # bash adds pipefail, so a failed `tofu show` fails the guard too.
    assert yaml.safe_load(WORKFLOW.read_text())["defaults"]["run"]["shell"] == "bash"


def test_the_guard_covers_every_environment_whose_routes_the_release_writes() -> None:
    # The two tests above and below take their environments from the guard's own list, so
    # this holds that list to the environments on AWS, which tests/support writes routes for.
    from tests.support.environment_routes_file import ROUTED

    assert tuple(sorted(guard.ENVIRONMENTS)) == tuple(sorted(ROUTED))


@pytest.mark.parametrize("environment", guard.ENVIRONMENTS)
def test_each_apply_job_takes_turns_hides_its_account_and_refuses_an_empty_secret(
    environment: str,
) -> None:
    job = yaml.safe_load(WORKFLOW.read_text())["jobs"][f"apply-{environment}"]
    # A cancelled apply leaves its lock behind, so none is cancelled halfway.
    assert job["concurrency"] == {"group": f"infra-{environment}", "cancel-in-progress": False}
    steps = job["steps"]
    # The repository is public, so the account id stays masked and the plan stays out of the log.
    logins = [s for s in steps if "configure-aws-credentials" in s.get("uses", "")]
    assert logins and all(login["with"]["mask-aws-account-id"] is True for login in logins)
    assert " ".join(_run(steps, "Plan")["run"].replace("\\\n", " ").split()).endswith(
        f'-out="$RUNNER_TEMP/{environment}.tfplan" > /dev/null'
    )
    refuse = _run(steps, "Refuse an empty secret")["run"]
    loop = next(
        line.replace(";", " ").split()
        for line in refuse.splitlines()
        if line.strip().startswith("for name in")
    )
    up = environment.upper()
    assert {f"AWS_{up}_APPLY_ROLE_ARN", f"TF_STATE_BUCKET_{up}"} <= set(loop)
    assert refuse.strip().endswith('exit "$missing"')


@pytest.mark.parametrize("environment", guard.ENVIRONMENTS)
def test_a_refusal_names_its_environment_and_a_rollback_the_runbook_holds(environment) -> None:
    out = io.StringIO()
    plan = _plan(('module.routes.aws_sqs_queue.this["data"]', "aws_sqs_queue", ["delete"]))
    assert guard.main(io.StringIO(json.dumps(plan)), out, ["--environment", environment]) == 1
    said = out.getvalue().splitlines()[0]
    assert f"rules only grow on {environment}," in said
    section = f"Roll back a bad apply on {environment}"
    assert f'"{section}" says.' in said
    assert f"#### {section}\n" in RUNBOOK.read_text()


@pytest.mark.parametrize("argv", [[], ["--environment", "test"]])
def test_a_run_that_names_no_guarded_environment_is_refused(argv) -> None:
    with pytest.raises(SystemExit) as ended:
        guard.main(io.StringIO("{}"), io.StringIO(), argv)
    assert ended.value.code == 2
