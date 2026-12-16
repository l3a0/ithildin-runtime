"""An apply that can stop a cancel runs only between sessions, or by the owner's override."""

from __future__ import annotations

import importlib.util
import io
import json
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType

import pytest
import yaml

from ithildinruntime.core import ACCOUNTS
from ithildinruntime.runtime.deployment import SESSION_STOP, SESSION_TIMER
from ithildinruntime.runtime.supervisor.deadline import STALL_AFTER_CLOSE

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "infra" / "ci" / "apply_window.py"
WORKFLOW = ROOT / ".github" / "workflows" / "infra.yml"
RUNBOOK = ROOT / "docs" / "what-a-person-runs.md"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("apply_window", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # A dataclass looks its module up by name while it is built.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


window = _load()
sys.path.insert(0, str(ROOT / "scripts"))
import wait_for_checks  # noqa: E402

ON_SHADOW = ["--environment", "shadow"]
BOUND = timedelta(hours=3)
# Tuesday 8 December 2026, a full session: the timer fires at 14:00 UTC, the close is 21:00
# UTC and the stop timer fires at 22:30 UTC, so a run with no stop counts as open until 23:00.
DAY = "2026-12-08"
PLAN = f"runs/shadow/{DAY}/plan.json"
STOP = f"runs/shadow/{DAY}/stop.json"


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


class Store:
    """The bucket as a dict, which raises where told to, and counts what it was asked."""

    def __init__(self, blobs: dict[str, bytes] | None = None, broken: bool = False) -> None:
        self.blobs = dict(blobs or {})
        self.broken = broken
        self.asked: list[str] = []

    def exists(self, key: str) -> bool:
        self.asked.append(key)
        if self.broken:
            raise window.Unreadable("aws s3api list-objects-v2 failed with exit code 254")
        return key in self.blobs

    def read(self, key: str) -> bytes:
        self.asked.append(key)
        if self.broken or key not in self.blobs:
            raise window.Unreadable("aws s3api get-object failed with exit code 254")
        return self.blobs[key]


def _plan_blob(pings: list[str] = (), run: str = DAY) -> bytes:
    return json.dumps(
        {
            "decisions": [],
            "deployment": "shadow",
            "format": 2,
            "mode": "shadow",
            "pings": list(pings),
            "release": "sha256:" + "0" * 64,
            "run": run,
        }
    ).encode()


def _execution_change() -> dict:
    return {
        "resource_changes": [
            {
                "address": 'module.routes.aws_sqs_queue.this["execution"]',
                "type": "aws_sqs_queue",
                "change": {"actions": ["update"]},
            }
        ]
    }


def _main(store, now, argv=ON_SHADOW, bound=BOUND, plan=None) -> tuple[int, str]:
    out = io.StringIO()
    code = window.main(
        io.StringIO(json.dumps(plan or _execution_change())),
        out,
        argv,
        store=store,
        now=_at(now),
        bound=bound,
    )
    return code, out.getvalue()


# -- what the plan touches -----------------------------------------------------------


def _changes(*rows: tuple[str, str, list[str]]) -> dict:
    return {
        "resource_changes": [
            {"address": a, "type": t, "change": {"actions": x}} for a, t, x in rows
        ]
    }


@pytest.mark.parametrize(
    ("address", "kind"),
    [
        ("module.vm.aws_launch_template.this", "aws_launch_template"),
        ("module.vm.aws_autoscaling_group.this", "aws_autoscaling_group"),
        ('aws_iam_role.process["execution"]', "aws_iam_role"),
        ("aws_iam_role_policy.vm", "aws_iam_role_policy"),
        (
            "module.bucket.aws_s3_bucket_lifecycle_configuration.this",
            "aws_s3_bucket_lifecycle_configuration",
        ),
        ('module.routes.aws_sqs_queue.this["execution"]', "aws_sqs_queue"),
        ('module.routes.aws_sqs_queue_policy.this["execution"]', "aws_sqs_queue_policy"),
        (
            'module.routes.aws_cloudwatch_event_rule.this["execution-0a1b2c3d4e5f"]',
            "aws_cloudwatch_event_rule",
        ),
        ("aws_something_new.x", "aws_something_new"),
    ],
)
def test_a_change_to_execution_its_roles_its_queue_the_host_or_the_stores_waits(
    address, kind
) -> None:
    lines = window.touched(_changes((address, kind, ["update"])))
    assert len(lines) == 1 and lines[0].endswith(": update")
    assert "execution" not in lines[0]


@pytest.mark.parametrize(
    ("address", "kind", "actions"),
    [
        ("module.session_ready.aws_scheduler_schedule.due", "aws_scheduler_schedule", ["update"]),
        ('module.routes.aws_sqs_queue.this["data"]', "aws_sqs_queue", ["update"]),
        (
            'module.routes.aws_cloudwatch_event_rule.this["alpha-389c6ec35c55"]',
            "aws_cloudwatch_event_rule",
            ["create"],
        ),
        (
            'module.routes.aws_cloudwatch_event_target.this["executions-x"]',
            "aws_cloudwatch_event_target",
            ["create"],
        ),
        ("module.vm.aws_launch_template.this", "aws_launch_template", ["no-op"]),
        ("data.aws_caller_identity.current", "aws_caller_identity", ["read"]),
    ],
)
def test_the_session_ready_check_other_workers_routes_and_no_change_do_not_wait(
    address, kind, actions
) -> None:
    assert window.touched(_changes((address, kind, actions))) == []


@pytest.mark.parametrize(
    ("environment", "address", "kind", "waits"),
    [
        ("shadow", "module.vm.aws_launch_template.this", "aws_launch_template", False),
        ("shadow", "module.vm.aws_autoscaling_group.this", "aws_autoscaling_group", False),
        ("paper", "module.vm.aws_launch_template.this", "aws_launch_template", True),
        ("paper", "module.vm.aws_autoscaling_group.this", "aws_autoscaling_group", True),
        ("shadow", 'aws_iam_role.process["execution"]', "aws_iam_role", True),
        ("shadow", 'module.routes.aws_sqs_queue.this["execution"]', "aws_sqs_queue", True),
    ],
)
def test_shadows_vm_alone_may_change_during_a_session_until_11(
    environment, address, kind, waits
) -> None:
    assert bool(window.touched(_changes((address, kind, ["update"])), environment)) is waits


def test_a_plan_that_touches_nothing_that_waits_passes_without_reading_the_store() -> None:
    store = Store(broken=True)
    plan = _changes(('module.routes.aws_sqs_queue.this["data"]', "aws_sqs_queue", ["update"]))
    code, said = _main(store, "2026-12-08T16:00:00", plan=plan, bound=None)
    assert code == 0 and store.asked == []
    assert said == "the plan touches nothing that waits for the window between sessions\n"


# -- whether a session is open -------------------------------------------------------


def test_an_apply_during_an_open_session_waits_for_the_next_window() -> None:
    code, said = _main(Store({PLAN: _plan_blob()}), "2026-12-08T16:00:00")
    assert code == window.WAIT == 75
    assert "so it changes nothing now. A job of infra.yml runs again in the next window" in said
    assert "an apply run by hand is run again by hand then" in said
    assert (
        f"::warning::the session shadow {DAY} counts as open until 2026-12-08T23:00:00+00:00"
        in said
    )
    assert "::warning::the next start is 2026-12-09T14:00:00+00:00" in said
    assert "module.routes.aws_sqs_queue.this[…]: update" in said
    assert "::error::" not in said


def test_an_apply_when_session_state_cannot_be_read_is_refused() -> None:
    # Outside any session's hours, the next start far past the bound, so the read alone refuses.
    code, said = _main(Store(broken=True), "2026-12-09T02:00:00")
    assert code == 1
    assert "::error::whether a session is open cannot be read: aws s3api list-objects-v2" in said


def test_a_plan_that_cannot_be_parsed_counts_as_unreadable() -> None:
    code, said = _main(Store({PLAN: b"not json"}), "2026-12-08T16:00:00")
    assert code == 1
    assert f"the plan of shadow {DAY} cannot be parsed" in said


def test_a_plan_naming_another_run_counts_as_unreadable() -> None:
    code, said = _main(Store({PLAN: _plan_blob(run="2026-12-07")}), "2026-12-08T16:00:00")
    assert code == 1 and "cannot be parsed" in said


def test_the_window_holds_between_sessions_once_a_bound_is_written() -> None:
    store = Store({PLAN: _plan_blob(), STOP: b"{}"})
    code, said = _main(store, "2026-12-09T02:00:00")
    assert (code, said) == (0, "the apply runs inside the window between sessions on shadow\n")


def test_a_session_whose_timer_fired_counts_as_open_before_its_plan_is_written() -> None:
    code, said = _main(Store(), "2026-12-08T14:00:30")
    assert code == 75 and f"the session shadow {DAY} counts as open" in said


def test_a_stopped_session_is_closed() -> None:
    store = Store({PLAN: _plan_blob(), STOP: b"{}"})
    assert (
        window.open_until(store, _clock(), "shadow", _at(DAY).date(), _at("2026-12-08T16:00:00"))
        is None
    )


def test_a_run_with_no_stop_counts_as_open_until_past_its_stop_timer() -> None:
    store = Store({PLAN: _plan_blob()})
    until = window.open_until(
        store, _clock(), "shadow", _at(DAY).date(), _at("2026-12-08T16:00:00")
    )
    assert until == _at("2026-12-08T23:00:00")
    assert _main(store, "2026-12-08T22:59:59")[0] == 75
    assert _main(store, "2026-12-08T23:00:00")[0] == 0


def test_a_ping_after_the_close_moves_the_runs_end() -> None:
    store = Store({PLAN: _plan_blob(["2026-12-08T23:00:00.000000Z"])})
    until = window.open_until(
        store, _clock(), "shadow", _at(DAY).date(), _at("2026-12-08T16:00:00")
    )
    assert until == _at("2026-12-08T23:00:00") + STALL_AFTER_CLOSE + window.PAST_STOP


def test_a_market_holidays_run_ends_at_its_last_ping() -> None:
    # Christmas 2026 is a Friday with no session, whose plan holds only ping-only entries.
    holiday = "runs/shadow/2026-12-25/plan.json"
    store = Store({holiday: _plan_blob(["2026-12-25T23:10:00.000000Z"], run="2026-12-25")})
    until = window.open_until(
        store, _clock(), "shadow", _at("2026-12-25").date(), _at("2026-12-25T16:00:00")
    )
    assert until == _at("2026-12-25T23:10:00") + STALL_AFTER_CLOSE + window.PAST_STOP


def test_a_weekend_run_with_a_plan_counts_as_unreadable() -> None:
    weekend = "runs/shadow/2026-12-12/plan.json"
    code, said = _main(Store({weekend: _plan_blob(run="2026-12-12")}), "2026-12-12T16:00:00")
    assert code == 1 and "whether a session is open cannot be read" in said


def test_a_run_from_three_days_back_is_not_read() -> None:
    store = Store()
    _main(store, "2026-12-09T02:00:00")
    days = {key.split("/")[2] for key in store.asked}
    assert days == {"2026-12-07", "2026-12-08", "2026-12-09"}


# -- the next start and the bound ----------------------------------------------------


def _clock():
    return window.Clock(
        start=window.timer("shadow", "start"),
        stop=window.timer("shadow", "stop"),
        sessions=window.core_sessions().load_sessions(),
    )


def test_an_apply_within_the_bound_before_the_next_start_waits_for_the_next_window() -> None:
    code, said = _main(Store(), "2026-12-09T12:00:00")
    assert code == 75
    assert "::warning::the next start, 2026-12-09T14:00:00+00:00, is within 3:00:00" in said


def test_a_fault_beside_a_shut_window_fails_rather_than_waits() -> None:
    # The next start is near, and the session state cannot be read: the job fails, so the
    # owner hears of the read, rather than waiting quietly.
    code, said = _main(Store(broken=True), "2026-12-09T12:00:00")
    assert code == 1
    assert "::error::whether a session is open cannot be read" in said
    assert "::error::the next start, 2026-12-09T14:00:00+00:00, is within 3:00:00" in said


def _minutes(text: str, pattern: str) -> int:
    found = re.findall(pattern, text, re.MULTILINE)
    assert len(found) == 1, pattern
    return int(found[0])


def test_the_bound_covers_the_longest_apply_its_rollback_and_the_drift_checks_page() -> None:
    bound = window.BOUND.total_seconds() / 60
    image = _minutes(
        (ROOT / "infra" / "modules" / "vm" / "vm_image.tf").read_text(), r'^\s*create = "(\d+)m"$'
    )
    hook = (
        _minutes(
            (ROOT / "infra" / "modules" / "vm" / "vm.tf").read_text(),
            r"^\s*hook_timeout\s*=\s*(\d+)$",
        )
        / 60
    )
    flow = yaml.safe_load(WORKFLOW.read_text())
    lock_wait = 5
    assert all(
        "-lock-timeout=5m" in s["run"]
        for job in ("apply-shadow", "apply-paper", "apply-paper-vm")
        for s in flow["jobs"][job]["steps"]
        if s.get("name") == "Apply"
    )
    # A refresh that follows a first VM starts by the end of the rollout's first leg, since
    # the finishing step only checks. Both VM jobs give the leg alike.
    legs = {
        s["env"]["LEG"]
        for job in ("apply-shadow", "apply-paper-vm")
        for s in flow["jobs"][job]["steps"]
        if s.get("name") == "Roll the VM out"
    }
    assert len(legs) == 1
    first_vm = legs.pop() / 60
    # An apply, the wait for a first VM, AWS's hour of rollback attempts and the rollback's own
    # VM through its hook, each counted from the check just before `Apply`, with five minutes
    # for the resources beside the image.
    assert bound > lock_wait + image + 5 + first_vm + 60 + hook
    # An apply's job ends by its time limit, inside the bound, as 07-deployment.md asks.
    for job in ("apply-shadow", "apply-paper", "apply-paper-vm"):
        assert flow["jobs"][job]["timeout-minutes"] < bound
    # The drift check pages on a lock older than LOCK_AGE, once its next scheduled run, at
    # most 15 minutes on, has run to its own time limit.
    spec = importlib.util.spec_from_file_location("drift", ROOT / "infra" / "ci" / "drift.py")
    assert spec is not None and spec.loader is not None
    drift = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(drift)
    schedule = json.loads((ROOT / "infra" / "drift.json").read_text())["schedule"]
    assert schedule == "*/15 * * * *"
    drift_flow = yaml.safe_load((ROOT / ".github" / "workflows" / "drift.yml").read_text())
    longest_drift = max(job["timeout-minutes"] for job in drift_flow["jobs"].values())
    assert bound > drift.LOCK_AGE.total_seconds() / 60 + 15 + longest_drift
    # The longest apply that passed from 2026-12-01 to 2026-12-13 took 17.7 minutes from
    # `Apply` to its job's end, and the longest rollout that failed waited 75.
    assert bound > 75


def test_the_bound_is_four_hours() -> None:
    assert window.BOUND == timedelta(hours=4)
    assert _main(Store(), "2026-12-09T09:59:59", bound=window.BOUND)[0] == 0
    assert _main(Store(), "2026-12-09T10:00:00", bound=window.BOUND)[0] == 75


def test_with_no_bound_no_time_is_inside_the_window_and_the_job_fails() -> None:
    code, said = _main(Store(), "2026-12-09T02:00:00", bound=None)
    assert code == 1
    assert "no bound is written, so no time counts as inside the window until one is" in said


def test_the_next_start_follows_new_yorks_change_of_clocks() -> None:
    # New York leaves daylight saving time on Sunday 1 November 2026, so Monday's 09:00 is
    # 14:00 UTC, an hour later than Friday's.
    clock = _clock()
    assert window.next_start(clock, _at("2026-10-30T12:00:00")) == _at("2026-10-30T13:00:00")
    assert window.next_start(clock, _at("2026-10-31T12:00:00")) == _at("2026-11-02T14:00:00")


def test_a_next_start_past_the_session_table_cannot_be_worked_out() -> None:
    clock = _clock()
    past = clock.sessions.last + timedelta(days=30)
    with pytest.raises(window.Unreadable):
        window.next_start(clock, datetime(past.year, past.month, past.day, 12, tzinfo=UTC))


def test_an_apply_whose_next_start_cannot_be_worked_out_is_refused() -> None:
    clock = _clock()
    past = clock.sessions.last + timedelta(days=30)
    now = datetime(past.year, past.month, past.day, 12, tzinfo=UTC)
    reasons = window.outside(Store(), clock, ("shadow",), now, BOUND)
    assert any(r.startswith("the next start cannot be worked out") for r in reasons)


def test_a_next_start_past_the_session_table_is_a_fault_and_fails_the_job() -> None:
    # The evening of the table's last session: every session it holds has closed, and only
    # the next start cannot be worked out. That is a missing input, so the job fails with
    # exit 1 rather than waiting with 75, which would read as green and never page.
    clock = _clock()
    last = clock.sessions.last
    now = datetime(last.year, last.month, last.day, 23, 59, tzinfo=UTC)
    faults: list[str] = []
    reasons = window.outside(Store(), clock, ("shadow",), now, BOUND, faults=faults)
    assert reasons == faults
    assert len(faults) == 1 and faults[0].startswith("the next start cannot be worked out")
    code, said = _main(Store(), now.isoformat())
    assert code == 1
    assert "::error::" in said and "the next start cannot be worked out" in said
    assert "::warning::" not in said


@pytest.mark.parametrize("plan", ["", "not json", "[]"])
def test_a_plan_that_cannot_be_read_refuses(plan) -> None:
    out = io.StringIO()
    assert (
        window.main(io.StringIO(plan), out, ON_SHADOW, store=Store(), now=_at(f"{DAY}T02:00:00"))
        == 1
    )
    assert out.getvalue().startswith("::error::the plan could not be read")


def test_any_other_failure_while_working_out_the_window_refuses() -> None:
    class Failing(Store):
        def exists(self, key: str) -> bool:
            raise FileNotFoundError("aws")

    code, said = _main(Failing(), "2026-12-09T02:00:00")
    assert code == 1 and "::error::the window could not be worked out: FileNotFoundError" in said


def test_a_timer_that_cannot_be_read_refuses(tmp_path) -> None:
    code, said = _main_at(tmp_path, "2026-12-09T02:00:00")
    assert (
        code == 1
        and "the session's times cannot be worked out: the host's start timer cannot be read"
        in said
    )


def _main_at(root: Path, now: str) -> tuple[int, str]:
    out = io.StringIO()
    code = window.main(
        io.StringIO(json.dumps(_execution_change())),
        out,
        ON_SHADOW,
        store=Store(),
        now=_at(now),
        bound=BOUND,
        root=root,
    )
    return code, out.getvalue()


@pytest.mark.parametrize(
    "line",
    [
        "OnCalendar=*-*-* 09:00:00 America/New_York",
        "OnCalendar=Mon..Fri *-*-* 09:00:00 UTC",
        "OnCalendar=Mon..Fri *-*-* 09:00 America/New_York",
    ],
)
def test_a_timer_that_does_not_fire_each_weekday_in_new_york_refuses(tmp_path, line) -> None:
    folder = tmp_path / "host" / "shadow" / "systemd"
    folder.mkdir(parents=True)
    (folder / "ithildin-start.timer").write_text(f"[Timer]\n{line}\n")
    with pytest.raises(window.Unreadable):
        window.timer("shadow", "start", tmp_path)


# -- the owner's override ------------------------------------------------------------


def test_the_owners_override_is_accepted_and_records_its_reason() -> None:
    argv = [
        *ON_SHADOW,
        "--override",
        "a fix that must land before the close",
        "--actor",
        "l3a0",
        "--owner",
        "l3a0",
    ]
    store = Store({PLAN: _plan_blob()})
    code, said = _main(store, "2026-12-08T16:00:00", argv=[*argv, "--during-session"], bound=None)
    assert code == 0
    assert "::warning::the owner overrode the window between sessions on shadow" in said
    assert "for this apply, past what the window allows, for this reason" in said
    assert "a fix that must land before the close" in said
    assert "module.routes.aws_sqs_queue.this[…]: update" in said
    # The record says what the override overrode: the open session.
    assert f"::warning::the session shadow {DAY} counts as open until" in said
    assert "::error::" not in said


def test_the_override_with_no_actor_is_the_laptops_and_is_accepted() -> None:
    argv = [*ON_SHADOW, "--override", "incident"]
    store = Store({PLAN: _plan_blob(), STOP: b"{}"})
    assert _main(store, "2026-12-09T02:00:00", argv=argv, bound=None)[0] == 0


def test_an_override_lifts_only_the_unwritten_bound() -> None:
    argv = [*ON_SHADOW, "--override", "a grant the next session needs"]
    closed = Store({PLAN: _plan_blob(), STOP: b"{}"})
    # Between sessions, with no bound written and the next start more than four hours away:
    # passes, and the record names the lifted bound and the next start.
    code, said = _main(closed, "2026-12-09T09:59:00", argv=argv, bound=None)
    assert code == 0 and "past what the window allows" not in said
    assert "::warning::no bound is written, which the override lifts" in said
    assert "::warning::the next start is 2026-12-09T14:00:00+00:00" in said
    # Within four hours of the next start: refuses.
    code, said = _main(closed, "2026-12-09T10:01:00", argv=argv, bound=None)
    assert code == 1
    assert "::error::the next start, 2026-12-09T14:00:00+00:00, is within 4:00:00" in said
    # A written bound applies under the override as it does without one.
    for at, want in (("2026-12-09T10:01:00", 0), ("2026-12-09T13:58:00", 1)):
        code, said = _main(closed, at, argv=argv, bound=timedelta(minutes=5))
        alone = _main(closed, at, bound=timedelta(minutes=5))[0]
        assert code == want and alone == (0 if want == 0 else 75)
    assert "is within 0:05:00, a session is open" in said and "unwritten" not in said
    # An open session refuses.
    code, said = _main(Store({PLAN: _plan_blob()}), "2026-12-08T16:00:00", argv=argv, bound=None)
    assert code == 1 and f"::error::the session shadow {DAY} counts as open until" in said
    # So does a session state that cannot be read.
    code, said = _main(Store(broken=True), "2026-12-09T02:00:00", argv=argv, bound=None)
    assert code == 1 and "::error::whether a session is open cannot be read" in said


def test_an_override_during_a_session_lifts_the_margin_too() -> None:
    argv = [*ON_SHADOW, "--override", "incident", "--during-session"]
    closed = Store({PLAN: _plan_blob(), STOP: b"{}"})
    code, said = _main(closed, "2026-12-09T13:30:00", argv=argv, bound=None)
    assert code == 0 and "::warning::the next start, 2026-12-09T14:00:00+00:00, is within" in said


def test_an_override_during_a_session_lifts_an_unreadable_state_too() -> None:
    argv = [*ON_SHADOW, "--override", "incident", "--during-session"]
    code, said = _main(Store(broken=True), "2026-12-09T02:00:00", argv=argv, bound=None)
    assert code == 0 and "::warning::whether a session is open cannot be read" in said


def test_during_a_session_without_an_override_is_refused() -> None:
    argv = [*ON_SHADOW, "--during-session"]
    closed = Store({PLAN: _plan_blob(), STOP: b"{}"})
    assert _main(closed, "2026-12-09T02:00:00", argv=argv, bound=BOUND)[0] == 1


def test_an_override_from_anyone_but_the_owner_is_refused() -> None:
    argv = [*ON_SHADOW, "--override", "incident", "--actor", "someone", "--owner", "l3a0"]
    code, said = _main(Store(), "2026-12-08T16:00:00", argv=argv)
    assert code == 1 and "only the repository's owner overrides the window" in said


@pytest.mark.parametrize(
    "reason", ["", "  ", "two\nlines", "a\rb", "x ::error::forged", "x%0A##[error]forged", "a\x1bb"]
)
def test_an_override_with_no_reason_or_one_that_could_start_a_command_is_refused(reason) -> None:
    argv = [*ON_SHADOW, "--override", reason]
    assert _main(Store(), "2026-12-09T02:00:00", argv=argv)[0] == 1


def test_a_refusal_names_the_runbook_section_that_gives_the_override() -> None:
    said = _main(Store(broken=True), "2026-12-09T02:00:00")[1].splitlines()[0]
    section = "Override the window between sessions"
    assert f'"{section}" gives' in said
    assert f"#### {section}\n" in RUNBOOK.read_text()


# -- what the check holds equal to the platform ---------------------------------------


def test_each_environment_is_the_bucket_and_deployments_the_account_table_names() -> None:
    expected: dict[str, tuple[str, set[str]]] = {}
    for account in ACCOUNTS.values():
        bucket, names = expected.setdefault(account.environment, (account.bucket, set()))
        assert bucket == account.bucket
        names.add(account.deployment)
    assert {e: (b, set(d)) for e, (b, d) in window.ENVIRONMENTS.items()} == expected


@pytest.mark.parametrize("environment", ["shadow", "paper"])
def test_the_committed_timers_are_the_releases(environment) -> None:
    assert window.timer(environment, "start") == SESSION_TIMER.local
    assert window.timer(environment, "stop") == SESSION_STOP.local


def test_the_stall_is_the_supervisors() -> None:
    assert window.STALL_AFTER_CLOSE == STALL_AFTER_CLOSE


def test_the_session_table_is_the_one_core_reads() -> None:
    from ithildinruntime.core import load_sessions, sessions

    loaded = window.core_sessions()
    assert Path(loaded.__file__) == Path(sessions.__file__)

    def times(table):
        return {d: (s.open, s.close, s.utc_offset) for d, s in table.sessions.items()}

    assert times(loaded.load_sessions()) == times(load_sessions())


# -- the store through the aws command -----------------------------------------------


def _ran(stdout: str = "", code: int = 0):
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        if args[2] == "get-object":
            Path(args[-1]).write_bytes(b"blob")
        return subprocess.CompletedProcess(args, code, stdout=stdout, stderr="secret detail")

    return run, calls


def test_the_aws_store_lists_a_keys_own_name_to_learn_it_exists() -> None:
    run, calls = _ran(json.dumps([PLAN]))
    store = window.AwsStore("b", run)
    assert store.exists(PLAN) is True
    assert calls[0][:3] == ["aws", "s3api", "list-objects-v2"]
    assert calls[0][calls[0].index("--prefix") + 1] == PLAN
    assert window.AwsStore("b", _ran("null")[0]).exists(PLAN) is False
    assert window.AwsStore("b", _ran(json.dumps([PLAN + ".x"]))[0]).exists(PLAN) is False


def test_the_aws_store_reads_a_blob() -> None:
    assert window.AwsStore("b", _ran()[0]).read(PLAN) == b"blob"


def test_an_aws_failure_is_unreadable_and_prints_nothing_aws_said() -> None:
    with pytest.raises(window.Unreadable) as raised:
        window.AwsStore("b", _ran(code=254)[0]).exists(PLAN)
    assert "secret detail" not in str(raised.value)
    with pytest.raises(window.Unreadable):
        window.AwsStore("b", _ran("not json")[0]).exists(PLAN)


# -- where the jobs run it -----------------------------------------------------------

# Every apply job on shadow and paper checks the stores. Only paper's VM job also checks the
# window, until paper runs the takeover of a send stage an ended VM left unfinished (#788).
APPLIES = [
    ("apply-shadow", "infra/shadow", "shadow"),
    ("apply-paper", "infra/paper", "paper"),
    ("apply-paper-vm", "infra/paper/vm", "paper-vm"),
]
JOBS = [("apply-paper-vm", "infra/paper/vm", "paper-vm", "paper")]


def _steps(job: str) -> list[dict]:
    return yaml.safe_load(WORKFLOW.read_text())["jobs"][job]["steps"]


def _one(steps: list[dict], name: str) -> dict:
    found = [s for s in steps if s.get("name") == name]
    assert len(found) == 1, f"the job has {len(found)} steps named {name!r}"
    return found[0]


def _flat(text: str) -> str:
    return " ".join(text.replace("\\\n", " ").split())


@pytest.mark.parametrize(("job", "root", "plan"), APPLIES)
def test_each_apply_job_checks_the_store_after_the_plan_and_before_the_apply(
    job, root, plan
) -> None:
    steps = _steps(job)
    names = [s.get("name") for s in steps]
    stores = "Refuse a plan that changes a protected store"
    assert names.index("Plan") < names.index(stores) < names.index("Apply")
    show = f'tofu -chdir={root} show -json "$RUNNER_TEMP/{plan}.tfplan"'
    step = _one(steps, stores)
    assert _flat(step["run"]) == f"{show} | python3 infra/ci/refuse_store_changes.py"
    assert "continue-on-error" not in step and "if" not in step


_STORES = "Refuse a plan that changes a protected store"
_ROUTES = "Refuse a plan that removes or disables a queue, rule, target or queue policy"
_ROLLOUT = [
    "Renew the credentials for the rollout",
    "Roll the VM out",
    "Renew the credentials for the rest of the rollout",
    "Finish rolling the VM out",
]


@pytest.mark.parametrize(
    ("job", "expected"),
    [
        (
            "apply-shadow",
            [
                "Refuse an empty secret",
                "Refuse a re-run that is not main's head",
                "Initialise",
                "Find the commit that last changed shadow's host files",
                "Plan",
                "Summarise the plan",
                _ROUTES,
                _STORES,
                "Read what the plan does to the VM",
                "Apply",
                *_ROLLOUT,
            ],
        ),
        (
            "apply-paper",
            [
                "Refuse an empty secret",
                "Refuse a re-run that is not main's head",
                "Initialise",
                "Plan",
                "Summarise the plan",
                _ROUTES,
                _STORES,
                "Apply",
            ],
        ),
    ],
)
def test_an_apply_job_runs_these_steps_alone_and_a_refusal_ends_it(job, expected) -> None:
    """A step added between the plan's checks and its apply could plan again unchecked."""
    held = yaml.safe_load(WORKFLOW.read_text())["jobs"][job]
    assert "continue-on-error" not in held and "defaults" not in held
    steps = held["steps"]
    assert [s["name"] for s in steps if "name" in s] == expected
    assert all(set(s) == {"uses", "with"} for s in steps if "name" not in s)
    for name in (_ROUTES, _STORES, "Apply"):
        # No shell of its own, condition or `continue-on-error` can let a refused plan through.
        assert set(_one(steps, name)) == {"name", "run"}


def test_no_apply_but_papers_vm_waits_for_the_time_of_day() -> None:
    # Every job of every workflow, so a window check that came back on another apply fails.
    waiting = {
        (path.name, job)
        for path in WORKFLOW.parent.glob("*.yml")
        for job, held in yaml.safe_load(path.read_text())["jobs"].items()
        if any(
            mark in json.dumps(step)
            for step in held.get("steps", [])
            for mark in ("apply_window", "steps.window", "Wait for the next window")
        )
    }
    assert waiting == {("infra.yml", "apply-paper-vm")}


@pytest.mark.parametrize("job", ["apply-shadow", "apply-paper"])
def test_an_apply_that_checks_no_window_still_refuses_a_broken_route(job) -> None:
    steps = _steps(job)
    names = [s.get("name") for s in steps]
    routes = "Refuse a plan that removes or disables a queue, rule, target or queue policy"
    assert names.index("Plan") < names.index(routes) < names.index("Apply")
    assert "if" not in _one(steps, routes) and "if" not in _one(steps, "Apply")


@pytest.mark.parametrize(("job", "root", "plan", "environment"), JOBS)
def test_papers_vm_job_checks_the_store_and_the_window_after_the_plan_and_again_before_the_apply(
    job, root, plan, environment
) -> None:
    steps = _steps(job)
    names = [s.get("name") for s in steps]
    stores = "Refuse a plan that changes a protected store"
    first = "Check the window between sessions"
    second = "Check the window between sessions again"
    # The second check is the step right before the apply, so nothing runs between them.
    assert names.index("Plan") < names.index(stores) < names.index(first)
    assert names.index(second) == names.index("Apply") - 1
    show = f'tofu -chdir={root} show -json "$RUNNER_TEMP/{plan}.tfplan"'
    assert _flat(_one(steps, stores)["run"]) == f"{show} | python3 infra/ci/refuse_store_changes.py"
    for name in (first, second):
        step = _one(steps, name)
        assert step["env"] == {
            "OVERRIDE": "${{ inputs.window_override }}",
            "DURING": "${{ inputs.window_during_session }}",
            "ACTOR": "${{ github.triggering_actor }}",
            "OWNER": "${{ github.repository_owner }}",
        }
        run = _flat(step["run"])
        assert f"set -- --environment {environment}" in run
        assert 'set -- "$@" --override "$OVERRIDE" --actor "$ACTOR" --owner "$OWNER"' in run
        assert 'if [ "$DURING" = true ]; then set -- "$@" --during-session fi fi' in run
        # Exit 75 is a shut window on what the check read: the step records it and passes,
        # and every other exit is the step's own.
        assert f'{show} | python3 infra/ci/apply_window.py "$@"' in run
        assert "${{" not in step["run"]
    assert (_one(steps, first)["id"], _one(steps, second)["id"]) == ("window", "window_again")
    for name in (stores, first, second):
        assert "continue-on-error" not in _one(steps, name)
    assert "if" not in _one(steps, stores) and "if" not in _one(steps, first)
    assert _one(steps, second)["if"] == FIRST_WAITS


FIRST_WAITS = "steps.window.outputs.wait != 'true'"
NEITHER_WAITS = f"{FIRST_WAITS} && steps.window_again.outputs.wait != 'true'"


@pytest.mark.parametrize(("job", "root", "plan", "environment"), JOBS)
def test_a_job_that_waits_for_the_window_changes_nothing_and_says_so(
    job, root, plan, environment
) -> None:
    steps = _steps(job)
    names = [s.get("name") for s in steps]
    first = names.index("Check the window between sessions")
    # Every step after the first check that reads the plan, assumes a role or changes
    # anything runs only where neither check found the window shut.
    for step in steps[first + 1 :]:
        name = step["name"]
        if name == "Check the window between sessions again":
            continue
        if name == "Read what the plan does to the VM":
            assert step["if"] == FIRST_WAITS
        elif name in ("Apply", "Renew the credentials for the rollout", "Roll the VM out"):
            assert step["if"] == NEITHER_WAITS, name
        elif name in (
            "Renew the credentials for the rest of the rollout",
            "Finish rolling the VM out",
        ):
            # Each follows only a rollout leg that ran and left time.
            assert step["if"] == "steps.roll.outputs.again == 'true'", name
        elif name == "Wait for the next window":
            assert step["if"] == (
                "steps.window.outputs.wait == 'true' || steps.window_again.outputs.wait == 'true'"
            )
            assert "env" not in step and "uses" not in step
        else:
            raise AssertionError(f"{job} has a step after the window check this test omits: {name}")
    assert names[-1] == "Wait for the next window"
    # The readers of a job that waited match it by this name.
    assert wait_for_checks.DEFERRED_STEP == "Wait for the next window"


def test_a_manual_run_takes_the_owners_reason_for_an_override() -> None:
    inputs = yaml.safe_load(WORKFLOW.read_text())[True]["workflow_dispatch"]["inputs"]
    assert inputs["window_override"]["type"] == "string"
    assert inputs["window_override"]["required"] is False
    assert inputs["window_override"]["default"] == ""
    assert inputs["window_during_session"]["type"] == "boolean"
    assert inputs["window_during_session"]["default"] is False


# -- edges the mutation review found untested ---------------------------------------


def test_a_plan_naming_another_deployment_counts_as_unreadable() -> None:
    blob = json.loads(_plan_blob())
    blob["deployment"] = "paper"
    code, said = _main(Store({PLAN: json.dumps(blob).encode()}), "2026-12-08T16:00:00")
    assert code == 1 and "cannot be parsed" in said


def test_a_plan_whose_pings_are_not_times_counts_as_unreadable() -> None:
    blob = json.loads(_plan_blob())
    blob["pings"] = [1]
    code, said = _main(Store({PLAN: json.dumps(blob).encode()}), "2026-12-08T16:00:00")
    assert code == 1 and "cannot be parsed" in said


def test_a_timer_with_two_calendar_lines_refuses(tmp_path) -> None:
    folder = tmp_path / "host" / "shadow" / "systemd"
    folder.mkdir(parents=True)
    line = "OnCalendar=Mon..Fri *-*-* 09:00:00 America/New_York"
    (folder / "ithildin-start.timer").write_text(f"[Timer]\n{line}\n{line}\n")
    with pytest.raises(window.Unreadable):
        window.timer("shadow", "start", tmp_path)


def test_the_next_start_after_fridays_is_mondays() -> None:
    assert window.next_start(_clock(), _at("2026-12-11T15:00:00")) == _at("2026-12-14T14:00:00")


def test_a_routes_resource_with_no_key_waits() -> None:
    plan = _changes(("module.routes.aws_sqs_queue.dlq", "aws_sqs_queue", ["update"]))
    assert window.touched(plan)


def test_main_lets_shadows_vm_change_mid_session() -> None:
    plan = _changes(("module.vm.aws_launch_template.this", "aws_launch_template", ["update"]))
    code, _ = _main(Store({PLAN: _plan_blob()}), "2026-12-08T16:00:00", plan=plan)
    assert code == 0


def test_an_override_naming_an_actor_with_no_owner_is_refused() -> None:
    argv = [*ON_SHADOW, "--override", "incident", "--actor", "someone"]
    assert _main(Store(), "2026-12-08T16:00:00", argv=argv)[0] == 1


def test_the_session_opens_the_second_its_timer_fires() -> None:
    code, said = _main(Store(), "2026-12-08T14:00:00")
    assert code == 75 and "counts as open" in said


def test_what_the_plan_touches_is_listed_sorted() -> None:
    plan = _changes(
        ('module.routes.aws_sqs_queue.this["execution"]', "aws_sqs_queue", ["update"]),
        ("aws_iam_role_policy.apply", "aws_iam_role_policy", ["update"]),
    )
    lines = window.touched(plan)
    assert lines == sorted(lines) and len(lines) == 2


def test_with_no_bound_and_no_override_the_refusal_names_the_next_start() -> None:
    closed = Store({PLAN: _plan_blob(), STOP: b"{}"})
    code, said = _main(closed, "2026-12-09T02:00:00", argv=ON_SHADOW, bound=None)
    assert code == 1
    assert "the next start is 2026-12-09T14:00:00+00:00" in said


def _run_window_step(tmp_path: Path, shown: int, checked: int) -> tuple[int, str]:
    """Run the first window check of paper's VM job with tofu and the check stood in for."""
    step = _one(_steps("apply-paper-vm"), "Check the window between sessions")
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "tofu").write_text(f"#!/bin/bash\necho '{{}}'\nexit {shown}\n")
    (bin_ / "python3").write_text(f"#!/bin/bash\ncat > /dev/null\nexit {checked}\n")
    for tool in ("tofu", "python3"):
        (bin_ / tool).chmod(0o755)
    output = tmp_path / "output"
    output.write_text("")
    done = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", step["run"]],
        env={
            "PATH": f"{bin_}:/usr/bin:/bin",
            "GITHUB_OUTPUT": str(output),
            "RUNNER_TEMP": str(tmp_path),
            "OVERRIDE": "",
            "DURING": "false",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    return done.returncode, output.read_text()


@pytest.mark.parametrize(
    ("shown", "checked", "code", "output"),
    [
        (0, 0, 0, ""),
        (0, 75, 0, "wait=true\n"),
        (0, 1, 1, ""),
        (1, 75, 1, ""),
        (1, 0, 1, ""),
        (0, 2, 2, ""),
    ],
    ids=["inside", "waits", "refused", "failed-show-and-shut", "failed-show", "other-exit"],
)
def test_the_window_step_waits_only_on_75_after_a_plan_shown_in_full(
    tmp_path: Path, shown, checked, code, output
) -> None:
    assert _run_window_step(tmp_path, shown, checked) == (code, output)


def test_every_window_step_runs_the_same_shell() -> None:
    def shell(job: str, name: str) -> str:
        run = _one(_steps(job), name)["run"]
        for env, root in (("shadow", "shadow"), ("paper-vm", "paper/vm"), ("paper", "paper")):
            run = run.replace(f"infra/{root} ", "infra/X ").replace(f"{env}.tfplan", "X.tfplan")
            run = run.replace(f"--environment {env.split('-')[0]}", "--environment X")
        return run

    names = ("Check the window between sessions", "Check the window between sessions again")
    runs = {shell(job, name) for job, *_ in JOBS for name in names}
    assert len(runs) == 1
