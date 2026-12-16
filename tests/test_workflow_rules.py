"""The workflow lint: the rules every GitHub Actions workflow here keeps, for #322, #32 and #645.

A job holding `id-token: write` can mint a token that an AWS role trusts, and a job in a
GitHub environment reaches every role that trusts its workflow file there. So a workflow
added or widened later would pass every check its own pull request runs, while reaching a
role on its first run on `main`. These cases read every file under `.github/workflows/`
and fail one that breaks the rules of docs/architecture/07-deployment.md's environment
rule 6, "GitHub's tokens reach a role only from one workflow file on `main`", and of
"What else the build pins and keeps out".

1. A workflow sets `permissions` at its top, and grants no write there.
2. A job that holds a write or `id-token: write`, or runs in a GitHub environment, is one
   `WRITERS` names, with exactly those scopes and that environment. Adding one is a change
   to this file, which a review reads beside 07-deployment.md's table of who holds what.
3. Such a job runs only on a push or a manual dispatch on `main`: its workflow runs on a
   push to `main` alone, or the job's `if` is one of `MAIN_CONDITIONS`, word for word. A
   workflow `SCHEDULED` names, the promotion job's, the drift check's and the apply retry's,
   runs on its schedule or a dispatch instead, and its job's `if` is `SCHEDULE_CONDITION`,
   word for word. The apply retry also runs when an `Infra` run on `main` ends, so its job's
   `if` is `RETRY_CONDITION`, word for word, which admits that event only for a run of
   infra.yml in this repository, on `main`, started by a push or a dispatch.
4. A workflow with such a job runs on nothing but `WRITER_TRIGGERS`, and a push there is
   to `main` alone. A workflow `SCHEDULED` names runs on its schedule and a dispatch with no
   inputs, and nothing else, so a dispatch can name no digest. The promotion script, not
   the trigger, keeps a dispatch out of paper's session hours. Many events run
   `main`'s code on a stranger's act, `discussion`, `watch` and `fork` among them, so the
   lint lists what is allowed rather than what is not. No workflow at all runs on
   `pull_request_target`, `workflow_run`, `issues` or `issue_comment`, apart from the
   apply retry's `workflow_run`, which must be exactly `RETRY_TRIGGER`.
5. Every action is pinned to a full commit hash, and every job calls only a workflow in
   this repository.
6. Every checkout sets `persist-credentials: false`, so no later step finds the token in
   `.git/config`.
7. Every job that assumes a role that changes what an environment runs, an apply, a deploy,
   a VM change or the promotion, reads `main`'s head from GitHub before its first role and
   refuses a commit that differs, so a re-run of an older run applies no older code.
   `HEAD_CHECKED` names those jobs, and every other job holding `id-token: write` is one
   `NO_HEAD_CHECK` names with the reason it changes nothing an environment runs. A re-run
   of `main`'s head applies the same code again, which is why the rule reads the head
   rather than the run's attempt.

Two workflows predate the lint and break a rule it cannot fail today. `EXCEPTIONS` names
each with its reason, and a case holds each to the narrow shape that keeps the reason
true. Neither reaches an AWS role. The lint is a test in the required `test` check rather
than a general tool, because it states this repository's own list of the jobs that may
hold a token, which no general tool knows, and needs no new dependency. The price is that
it checks only these rules, and not, say, an event value written into a `run:` script.
"""

from __future__ import annotations

import copy
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
SHA_PIN = re.compile(r"[\w.-]+/[\w.-]+(/[\w./-]+)?@[0-9a-f]{40}")
UNSAFE_TRIGGERS = {"pull_request_target", "workflow_run", "issues", "issue_comment"}
# The only triggers a workflow holding a token may have. A pull request's run has a ref
# other than main, so each such job's condition skips it.
WRITER_TRIGGERS = {"push", "workflow_dispatch", "workflow_call", "pull_request"}
# The only conditions that keep a job holding a token to main, matched whole, since a
# substring match passes `a || b`. So a reworded or reformatted condition is a change to
# this list too, which a review reads.
MAIN_CONDITIONS = {
    "github.event_name == 'push' && github.ref == 'refs/heads/main'",
    "(github.event_name == 'push' || github.event_name == 'workflow_dispatch')"
    " && github.ref == 'refs/heads/main'",
    # Paper's VM job, which runs only where the unprivileged job before it says the push
    # changes a file paper's VM reads, so it runs only then.
    "(github.event_name == 'push' || github.event_name == 'workflow_dispatch')"
    " && github.ref == 'refs/heads/main'"
    " && needs.paper-vm-inputs.outputs.changed == 'true'",
}
# The workflows whose job holding a token runs on a schedule or a dispatch with no inputs, and
# the one condition that keeps it to main. GitHub runs a schedule on the default branch's head,
# and the condition says so for a reader. A branch's dispatch runs the branch's own copy of the
# file, which can drop the condition, so what keeps it out is the environment's rule that
# admits main alone and the role's trust, which names the file on main.
# 07-deployment.md's environment rule 6 adds the promotion job, the drift check's three
# jobs and the apply retry to these lists.
SCHEDULED = {"promote.yml", "drift.yml", "apply-retry.yml"}
SCHEDULE_CONDITION = (
    "(github.event_name == 'schedule' || github.event_name == 'workflow_dispatch')"
    " && github.ref == 'refs/heads/main'"
)
# The apply retry runs when an `Infra` run on main ends, and on its schedule and a dispatch.
# infra.yml also runs on every pull request, and the trigger's `branches` matches a branch's
# name, which a fork can also call main, so the condition admits only a run of infra.yml in this
# repository, on main, started by a push or a dispatch. No step reads the event, which
# tests/test_apply_retry.py holds.
RETRY = "apply-retry.yml"
RETRY_TRIGGER = {"workflows": ["Infra"], "types": ["completed"], "branches": ["main"]}
RETRY_CONDITION = (
    "github.ref == 'refs/heads/main' && (\n"
    "  github.event_name == 'schedule' || github.event_name == 'workflow_dispatch' || (\n"
    "    github.event_name == 'workflow_run' &&\n"
    "    github.event.workflow_run.path == '.github/workflows/infra.yml' &&\n"
    "    github.event.workflow_run.head_branch == 'main' &&\n"
    "    github.event.workflow_run.head_repository.full_name == github.repository &&\n"
    "    (github.event.workflow_run.event == 'push' ||\n"
    "      github.event.workflow_run.event == 'workflow_dispatch')\n"
    "  )\n"
    ")"
)

# Each job that holds a write or a token, or runs in a GitHub environment: its scopes
# and its environment. 07-deployment.md's "Which job holds which permission" says why.
WRITERS: dict[tuple[str, str], tuple[frozenset[str], str | None]] = {
    # The test role trusts publish.yml on main outside any environment.
    ("publish.yml", "aws"): (frozenset({"id-token"}), None),
    # The call of sign.yml, which narrows nothing it grants.
    ("publish.yml", "publish"): (frozenset({"packages", "attestations", "id-token"}), None),
    ("sign.yml", "publish"): (frozenset({"packages", "attestations", "id-token"}), None),
    # The deploy role trusts publish.yml on main in the shadow environment.
    ("publish.yml", "deploy"): (frozenset({"id-token"}), "shadow"),
    # Each apply role trusts infra.yml on main in its own environment.
    ("infra.yml", "apply"): (frozenset({"id-token"}), "test"),
    ("infra.yml", "apply-shadow"): (frozenset({"id-token"}), "shadow"),
    ("infra.yml", "apply-paper"): (frozenset({"id-token"}), "paper"),
    # Paper's VM change role trusts infra.yml on main in the paper-vm environment, whose one
    # required reviewer is the owner.
    ("infra.yml", "apply-paper-vm"): (frozenset({"id-token"}), "paper-vm"),
    # The promotion role trusts promote.yml on main in the paper-promotion environment.
    ("promote.yml", "promote"): (frozenset({"id-token"}), "paper-promotion"),
    # Each drift role trusts drift.yml on main in its own environment's drift environment,
    # which admits main alone and has no reviewer.
    ("drift.yml", "drift-test"): (frozenset({"id-token"}), "test-drift"),
    ("drift.yml", "drift-shadow"): (frozenset({"id-token"}), "shadow-drift"),
    ("drift.yml", "drift-paper"): (frozenset({"id-token"}), "paper-drift"),
    # The apply retry re-runs an infra.yml apply job that waited for the window, or dispatches
    # infra.yml from main, and holds no AWS credential.
    ("apply-retry.yml", "retry"): (frozenset({"actions"}), None),
    # Pages trusts the token, through the github-pages environment, which admits main
    # alone. EXCEPTIONS says why the board's triggers are allowed.
    ("board.yml", "board"): (frozenset({"pages", "id-token"}), None),
}

# The jobs that assume an apply, deploy, VM change or promotion role. Each runs a step before
# its first role that reads main's head and refuses a commit that is not it.
HEAD_CHECKED = {
    ("infra.yml", "apply"),
    ("infra.yml", "apply-shadow"),
    ("infra.yml", "apply-paper"),
    ("infra.yml", "apply-paper-vm"),
    ("publish.yml", "deploy"),
    ("promote.yml", "promote"),
}
# Every other job holding `id-token: write`, and why it changes nothing an environment runs.
NO_HEAD_CHECK = {
    ("publish.yml", "aws"): "runs the tests in the test account and applies nothing",
    ("publish.yml", "publish"): (
        "pushes and signs an image, which a deploy accepts only for main's head"
    ),
    ("sign.yml", "publish"): "signs an image, which a deploy accepts only for main's head",
    ("drift.yml", "drift-test"): "reads the account and writes only its own report",
    ("drift.yml", "drift-shadow"): "reads the account and writes only its own report",
    ("drift.yml", "drift-paper"): "reads the account and writes only its own report",
    ("board.yml", "board"): "deploys the build board to Pages and reaches no AWS role",
}
# The one place a job's role is assumed, which a head check comes before.
ROLE_ACTION = "aws-actions/configure-aws-credentials@"
HEAD_READ = "git ls-remote --exit-code origin refs/heads/main"
HEAD_COMPARE = '[ "$head" != "$COMMIT" ]'

EXCEPTIONS = {
    "ci.yml": (
        "Its actions are pinned by version, which Dependabot moves, and its checkouts keep "
        "the token. It holds no token, no write and no environment, so it reaches no role."
    ),
    "board.yml": (
        "The build board's caller, copied from l3a0/repo-template. It runs on issue and "
        "comment events, on CI completing, on a schedule and on a dispatch to rebuild the "
        "page, and its reusable workflow checks out no pull request's code and reads no "
        "event payload. Its token reaches Pages alone, through the github-pages "
        "environment, which admits main alone."
    ),
}


def _workflows() -> dict[str, dict]:
    files = sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])
    return {f.name: yaml.safe_load(f.read_text(encoding="utf-8")) for f in files}


def _triggers(loaded: dict) -> dict:
    # PyYAML reads the key `on` as True.
    on = loaded[True]
    if isinstance(on, str):
        return {on: None}
    if isinstance(on, list):
        return dict.fromkeys(on)
    return on


def _held(job: dict) -> frozenset[str]:
    granted = job.get("permissions") or {}
    if isinstance(granted, str):
        return frozenset({"*"}) if granted == "write-all" else frozenset()
    return frozenset(scope for scope, level in granted.items() if level == "write")


def _main_only(name: str, loaded: dict, job: dict) -> bool:
    if name == RETRY:
        return job.get("if") == RETRY_CONDITION
    if name in SCHEDULED:
        return job.get("if") == SCHEDULE_CONDITION
    if _triggers(loaded) == {"push": {"branches": ["main"]}}:
        return True
    return job.get("if") in MAIN_CONDITIONS


def _push_to_main_alone(loaded: dict) -> bool:
    push = _triggers(loaded).get("push", {"branches": ["main"]})
    return (
        isinstance(push, dict)
        and push.get("branches") == ["main"]
        and set(push) <= {"branches", "paths", "paths-ignore"}
    )


def _reads_head(step: dict) -> bool:
    """Whether a step refuses a commit that is not `main`'s head, on every run of its job."""
    run = step.get("run") or ""
    if HEAD_READ not in run or HEAD_COMPARE not in run:
        return False
    read, compare = run.index(HEAD_READ), run.index(HEAD_COMPARE)
    # One refusal where GitHub does not answer, between the read and the compare, and one
    # after the compare. A compare written before the read leaves the first slice empty.
    # What each refuses is held by tests/test_vm_rollout.py, which runs the steps.
    return (
        "if" not in step
        and not step.get("continue-on-error")
        and (step.get("env") or {}).get("COMMIT") == "${{ github.sha }}"
        and "exit 1" in run[read:compare]
        and "exit 1" in run[compare:]
    )


def _head_problems(where: str, job: dict) -> list[str]:
    steps = job.get("steps") or []
    roles = [i for i, s in enumerate(steps) if str(s.get("uses", "")).startswith(ROLE_ACTION)]
    if not roles:
        return [f"{where} assumes no role, so HEAD_CHECKED names it for nothing"]
    if not any(_reads_head(s) for s in steps[: roles[0]]):
        return [f"{where} assumes its role before it refuses a commit that is not main's head"]
    return []


def problems(name: str, loaded: dict) -> list[str]:
    """Every rule the workflow breaks, as one line each."""
    found = []
    top = loaded.get("permissions")
    if top is None:
        found.append(f"{name} sets no permissions at its top")
    elif top == "write-all" or (isinstance(top, dict) and "write" in top.values()):
        found.append(f"{name} grants a write at its top")
    unsafe = UNSAFE_TRIGGERS & set(_triggers(loaded))
    if name == RETRY and _triggers(loaded).get("workflow_run") == RETRY_TRIGGER:
        unsafe -= {"workflow_run"}
    if unsafe and name != "board.yml":
        found.append(f"{name} runs on {', '.join(sorted(unsafe))}")
    writes = False
    for job_name, job in loaded["jobs"].items():
        where = f"{name}:{job_name}"
        held, environment = _held(job), job.get("environment")
        if isinstance(environment, dict):
            environment = environment.get("name")
        if held or environment:
            writes = True
            if WRITERS.get((name, job_name)) != (held, environment):
                found.append(
                    f"{where} holds {sorted(held)} in environment {environment}, "
                    "which WRITERS does not name"
                )
            if name != "board.yml" and not _main_only(name, loaded, job):
                found.append(f"{where} holds a write or a token on more than a push to main")
            if (name, job_name) in HEAD_CHECKED:
                found.extend(_head_problems(where, job))
            elif "id-token" in held and (name, job_name) not in NO_HEAD_CHECK:
                found.append(
                    f"{where} holds id-token, and neither HEAD_CHECKED nor NO_HEAD_CHECK names it"
                )
            # Every step of a job in a container runs in that image, which its publisher
            # can change, so a job that can mint a token runs on the runner alone.
            for key in ("container", "services"):
                if key in job:
                    found.append(f"{where} holds a token and runs in a {key} image")
        uses = job.get("uses")
        if uses and not uses.startswith("./.github/workflows/"):
            if name != "board.yml":
                found.append(f"{where} calls {uses}, a workflow from another repository")
            elif not SHA_PIN.fullmatch(uses):
                found.append(f"{where} calls {uses}, which is not pinned to a commit")
        for step in job.get("steps", []):
            action = step.get("uses")
            if action is None or name == "ci.yml":
                continue
            if not SHA_PIN.fullmatch(action):
                found.append(f"{where} uses {action}, which is not pinned to a commit")
            if action.startswith("actions/checkout@"):
                if (step.get("with") or {}).get("persist-credentials") is not False:
                    found.append(f"{where} checks out without persist-credentials: false")
    if name in SCHEDULED:
        triggers = _triggers(loaded)
        allowed = {"schedule", "workflow_run"} if name == RETRY else {"schedule"}
        if set(triggers) - {"workflow_dispatch"} != allowed:
            found.append(f"{name} runs on more than its schedule and a dispatch")
        if (triggers.get("workflow_dispatch") or {}).get("inputs"):
            found.append(f"{name}'s dispatch takes an input")
    if writes and name != "board.yml" and name not in SCHEDULED:
        extra = set(_triggers(loaded)) - WRITER_TRIGGERS
        if extra:
            found.append(f"{name} holds a token and runs on {', '.join(sorted(extra))}")
        if not _push_to_main_alone(loaded):
            found.append(f"{name} holds a token and runs on a push beyond main")
    return found


@pytest.mark.parametrize("name", sorted(_workflows()))
def test_every_workflow_keeps_the_rules(name: str) -> None:
    assert problems(name, _workflows()[name]) == []


def test_every_writer_the_lint_names_exists() -> None:
    """A writer left in WRITERS after its job is gone would admit a new job of that name."""
    loaded = _workflows()
    for name, job in WRITERS:
        assert job in loaded[name]["jobs"], f"{name}:{job}"


def test_every_job_the_head_rule_names_exists_and_holds_a_token() -> None:
    """A name left after its job is gone would admit a new job of that name unchecked."""
    loaded = _workflows()
    assert not HEAD_CHECKED & set(NO_HEAD_CHECK)
    for name, job in [*HEAD_CHECKED, *NO_HEAD_CHECK]:
        assert "id-token" in _held(loaded[name]["jobs"][job]), f"{name}:{job}"


def _without_head_check(w: dict, job: str) -> None:
    steps = w["jobs"][job]["steps"]
    steps[:] = [s for s in steps if not _reads_head(s)]


def _head_check_after_role(w: dict, job: str) -> None:
    steps = w["jobs"][job]["steps"]
    (check,) = [s for s in steps if _reads_head(s)]
    steps.remove(check)
    role = next(i for i, s in enumerate(steps) if str(s.get("uses", "")).startswith(ROLE_ACTION))
    steps.insert(role + 1, check)


def _head_check_skippable(w: dict, job: str) -> None:
    next(s for s in w["jobs"][job]["steps"] if _reads_head(s))["if"] = "github.run_attempt == 1"


def _head_check_tolerated(w: dict, job: str) -> None:
    next(s for s in w["jobs"][job]["steps"] if _reads_head(s))["continue-on-error"] = True


def _head_check_on_another_commit(w: dict, job: str) -> None:
    step = next(s for s in w["jobs"][job]["steps"] if _reads_head(s))
    step["env"]["COMMIT"] = "${{ github.event.workflow_run.head_sha }}"


def _head_check_that_never_refuses(w: dict, job: str) -> None:
    step = next(s for s in w["jobs"][job]["steps"] if _reads_head(s))
    step["run"] = step["run"].replace("exit 1", "exit 0")


def _head_check_that_refuses_only_an_unread_head(w: dict, job: str) -> None:
    step = next(s for s in w["jobs"][job]["steps"] if _reads_head(s))
    compare = step["run"].index(HEAD_COMPARE)
    step["run"] = step["run"][:compare] + step["run"][compare:].replace("exit 1", "true")


def _head_check_that_goes_on_past_an_unread_head(w: dict, job: str) -> None:
    step = next(s for s in w["jobs"][job]["steps"] if _reads_head(s))
    run = step["run"]
    read, compare = run.index(HEAD_READ), run.index(HEAD_COMPARE)
    step["run"] = run[:read] + run[read:compare].replace("exit 1", "true") + run[compare:]


def _head_check_that_compares_before_it_reads(w: dict, job: str) -> None:
    step = next(s for s in w["jobs"][job]["steps"] if _reads_head(s))
    run = step["run"]
    # The whole `if ... fi` block moves, from the start of its line, so the result still parses.
    compare = run.rindex("\n", 0, run.index(HEAD_COMPARE)) + 1
    step["run"] = run[compare:] + "\n" + run[:compare]


def _head_check_that_reads_no_head(w: dict, job: str) -> None:
    step = next(s for s in w["jobs"][job]["steps"] if _reads_head(s))
    step["run"] = step["run"].replace(HEAD_READ, "echo")


def _head_check_that_compares_nothing(w: dict, job: str) -> None:
    step = next(s for s in w["jobs"][job]["steps"] if _reads_head(s))
    step["run"] = step["run"].replace(HEAD_COMPARE, '[ -z "$head" ]')


@pytest.mark.parametrize(("name", "job"), sorted(HEAD_CHECKED))
@pytest.mark.parametrize(
    "breaks",
    [
        _without_head_check,
        _head_check_after_role,
        _head_check_skippable,
        _head_check_tolerated,
        _head_check_on_another_commit,
        _head_check_that_never_refuses,
        _head_check_that_refuses_only_an_unread_head,
        _head_check_that_goes_on_past_an_unread_head,
        _head_check_that_compares_before_it_reads,
        _head_check_that_reads_no_head,
        _head_check_that_compares_nothing,
    ],
)
def test_a_job_that_changes_an_environment_reads_main_s_head_before_its_role(
    name: str, job: str, breaks
) -> None:
    loaded = copy.deepcopy(_workflows()[name])
    assert problems(name, loaded) == []
    breaks(loaded, job)
    assert problems(name, loaded) == [
        f"{name}:{job} assumes its role before it refuses a commit that is not main's head"
    ]


def test_a_new_job_holding_a_token_names_whether_it_reads_main_s_head() -> None:
    publish = _publish()
    publish["jobs"]["deploy-paper"] = copy.deepcopy(publish["jobs"]["deploy"])
    found = problems("publish.yml", publish)
    assert (
        "publish.yml:deploy-paper holds id-token, and neither HEAD_CHECKED nor NO_HEAD_CHECK "
        "names it"
    ) in found


def test_a_job_named_for_the_head_check_assumes_a_role() -> None:
    promote = copy.deepcopy(_workflows()["promote.yml"])
    steps = promote["jobs"]["promote"]["steps"]
    steps[:] = [s for s in steps if not str(s.get("uses", "")).startswith(ROLE_ACTION)]
    assert problems("promote.yml", promote) == [
        "promote.yml:promote assumes no role, so HEAD_CHECKED names it for nothing"
    ]


def test_each_exception_keeps_the_shape_its_reason_rests_on() -> None:
    loaded = _workflows()
    assert set(EXCEPTIONS) <= set(loaded)
    for job_name, job in loaded["ci.yml"]["jobs"].items():
        # No token, no write and no environment, so nothing an unpinned action does
        # reaches a role.
        assert not _held(job) and "environment" not in job, f"ci.yml:{job_name}"
    assert UNSAFE_TRIGGERS & set(_triggers(loaded["ci.yml"])) == set()
    (board,) = loaded["board.yml"]["jobs"].values()
    # One job, calling the template's reusable workflow by commit, with no steps here.
    assert "steps" not in board and SHA_PIN.fullmatch(board["uses"])
    assert board["uses"].startswith("l3a0/repo-template/.github/workflows/build-board.yml@")
    # The board's own triggers are exactly these, so adding one to board.yml is a change
    # to this lint, which a review reads. issues, issue_comment and workflow_run each run
    # main's code with main's token on a stranger's act, which is safe only because the
    # reusable workflow checks out no pull request's code and reads no event payload.
    # workflow_run matches CI by its name, so a trigger added to ci.yml other than the
    # four in UNSAFE_TRIGGERS, which the check on ci.yml above refuses, or another
    # workflow named CI, also starts the board, and this check does not see it.
    # pull_request_target is left out because GitHub blocks it on a public repository
    # by default, so a run it started would end in startup_failure.
    triggers = _triggers(loaded["board.yml"])
    assert set(triggers) == {
        "issues",
        "issue_comment",
        "workflow_run",
        "schedule",
        "workflow_dispatch",
    }
    assert triggers["workflow_run"] == {"workflows": ["CI"], "types": ["completed"]}


def _publish() -> dict:
    return copy.deepcopy(_workflows()["publish.yml"])


def _break_trigger(w: dict) -> None:
    w[True]["workflow_run"] = {"workflows": ["CI"]}


def _break_top(w: dict) -> None:
    w["permissions"] = {"contents": "write"}


def _drop_top(w: dict) -> None:
    del w["permissions"]


def _new_token_job(w: dict) -> None:
    w["jobs"]["extra"] = {"permissions": {"id-token": "write"}, "steps": []}


def _new_shadow_job(w: dict) -> None:
    w["jobs"]["extra"] = {"environment": "shadow", "steps": []}


def _widen_deploy(w: dict) -> None:
    w["jobs"]["deploy"]["permissions"]["contents"] = "write"


def _move_deploy(w: dict) -> None:
    w["jobs"]["deploy"]["environment"] = {"name": "test"}


def _unpin(w: dict) -> None:
    w["jobs"]["deploy"]["steps"][0]["uses"] = "actions/checkout@v7"


def _keep_token(w: dict) -> None:
    del w["jobs"]["deploy"]["steps"][0]["with"]["persist-credentials"]


def _widen_trigger(w: dict) -> None:
    w[True]["pull_request"] = None


def _call_remote(w: dict) -> None:
    w["jobs"]["image"]["uses"] = "someone/else/.github/workflows/image.yml@" + "a" * 40


def _job_write_all(w: dict) -> None:
    w["jobs"]["checks"]["permissions"] = "write-all"


def _top_write_all(w: dict) -> None:
    w["permissions"] = "write-all"


def _trigger_as_string(w: dict) -> None:
    w[True] = "workflow_run"


def _discussion(w: dict) -> None:
    w[True]["discussion"] = None


def _push_tags(w: dict) -> None:
    w[True]["push"]["tags"] = ["v*"]


def _container(w: dict) -> None:
    w["jobs"]["deploy"]["container"] = {"image": "someone/tool:latest"}


def _services(w: dict) -> None:
    w["jobs"]["deploy"]["services"] = {"x": {"image": "someone/tool:latest"}}


def _schedule(w: dict) -> None:
    w[True]["schedule"] = [{"cron": "0 6 * * *"}]


def _push_other_branch(w: dict) -> None:
    w[True]["push"]["branches"] = ["main", "dev"]


@pytest.mark.parametrize(
    ("breaks", "said"),
    [
        (_break_trigger, "runs on workflow_run"),
        (_break_top, "grants a write at its top"),
        (_drop_top, "sets no permissions at its top"),
        (_new_token_job, "publish.yml:extra holds ['id-token']"),
        (_new_shadow_job, "publish.yml:extra holds [] in environment shadow"),
        (_widen_deploy, "publish.yml:deploy holds ['contents', 'id-token']"),
        (_move_deploy, "publish.yml:deploy holds ['id-token'] in environment test"),
        (_unpin, "uses actions/checkout@v7, which is not pinned"),
        (_keep_token, "checks out without persist-credentials: false"),
        (_widen_trigger, "holds a write or a token on more than a push to main"),
        (_call_remote, "publish.yml:image calls someone/else/"),
        (_job_write_all, "publish.yml:checks holds ['*']"),
        (_top_write_all, "grants a write at its top"),
        (_trigger_as_string, "runs on workflow_run"),
        (_discussion, "publish.yml holds a token and runs on discussion"),
        (_push_tags, "publish.yml holds a token and runs on a push beyond main"),
        (_container, "publish.yml:deploy holds a token and runs in a container image"),
        (_services, "publish.yml:deploy holds a token and runs in a services image"),
        (_schedule, "publish.yml holds a token and runs on schedule"),
        (_push_other_branch, "publish.yml holds a token and runs on a push beyond main"),
    ],
)
def test_the_lint_fails_each_break(breaks, said: str) -> None:
    broken = _publish()
    breaks(broken)
    assert any(said in line for line in problems("publish.yml", broken)), problems(
        "publish.yml", broken
    )


def test_a_job_s_own_condition_keeps_a_token_to_main() -> None:
    infra = copy.deepcopy(_workflows()["infra.yml"])
    assert problems("infra.yml", infra) == []
    for condition in (
        "github.event_name == 'push'",
        # Holds both phrases, and runs on any push.
        "github.event_name == 'push' || github.ref == 'refs/heads/main'",
    ):
        infra["jobs"]["apply-shadow"]["if"] = condition
        assert problems("infra.yml", infra) == [
            "infra.yml:apply-shadow holds a write or a token on more than a push to main"
        ]


def test_a_workflow_holding_a_token_runs_on_its_listed_triggers_alone() -> None:
    infra = copy.deepcopy(_workflows()["infra.yml"])
    # Each job keeps its condition, so only the trigger rule can catch it.
    infra[True]["discussion"] = None
    assert problems("infra.yml", infra) == ["infra.yml holds a token and runs on discussion"]
    infra = copy.deepcopy(_workflows()["infra.yml"])
    # Each job's condition still names main, so only the push rule can catch it.
    infra[True]["push"]["branches"] = ["main", "dev"]
    assert problems("infra.yml", infra) == [
        "infra.yml holds a token and runs on a push beyond main"
    ]


def test_the_board_s_own_call_stays_pinned() -> None:
    board = copy.deepcopy(_workflows()["board.yml"])
    board["jobs"]["board"]["uses"] = "l3a0/repo-template/.github/workflows/build-board.yml@main"
    assert problems("board.yml", board) == [
        "board.yml:board calls l3a0/repo-template/.github/workflows/build-board.yml@main, "
        "which is not pinned to a commit"
    ]


def test_a_new_workflow_takes_no_exception() -> None:
    lint_pin = copy.deepcopy(_workflows()["ci.yml"])
    # ci.yml's own text, under any other name, fails for every unpinned action.
    assert any("not pinned" in line for line in problems("new.yml", lint_pin))
    assert any("persist-credentials" in line for line in problems("new.yml", lint_pin))
    board = copy.deepcopy(_workflows()["board.yml"])
    assert any("runs on" in line for line in problems("new.yml", board))


def test_every_opentofu_configuration_is_validated_and_tested() -> None:
    # A configuration the matrix leaves out is never formatted against a provider, validated
    # or tested, so a module or a root added under infra/ joins the matrix in the same change.
    infra = WORKFLOWS.parents[1] / "infra"
    configurations = {
        str(p.parent.relative_to(infra))
        for p in infra.rglob("*.tf")
        if ".terraform" not in p.parts and "tests" not in p.parts
    }
    matrix = _workflows()["infra.yml"]["jobs"]["validate"]["strategy"]["matrix"]["config"]
    assert sorted(matrix) == sorted(configurations)


def test_the_promotion_job_runs_on_its_schedule_and_a_dispatch_alone() -> None:
    promote = copy.deepcopy(_workflows()["promote.yml"])
    assert set(promote[True]) == {"schedule", "workflow_dispatch"}
    assert problems("promote.yml", promote) == []
    promote[True]["push"] = {"branches": ["main"]}
    assert problems("promote.yml", promote) == [
        "promote.yml runs on more than its schedule and a dispatch"
    ]
    promote = copy.deepcopy(_workflows()["promote.yml"])
    promote[True]["workflow_dispatch"] = {"inputs": {"digest": {"required": True}}}
    assert problems("promote.yml", promote) == ["promote.yml's dispatch takes an input"]
    promote = copy.deepcopy(_workflows()["promote.yml"])
    del promote[True]["schedule"]
    assert problems("promote.yml", promote) == [
        "promote.yml runs on more than its schedule and a dispatch"
    ]
    for condition in (
        "github.event_name == 'schedule'",
        "(github.event_name == 'schedule' || github.event_name == 'workflow_dispatch')",
        "github.event_name == 'workflow_dispatch' || github.ref == 'refs/heads/main'",
    ):
        promote = copy.deepcopy(_workflows()["promote.yml"])
        promote["jobs"]["promote"]["if"] = condition
        assert problems("promote.yml", promote) == [
            "promote.yml:promote holds a write or a token on more than a push to main"
        ]


def test_another_workflow_takes_no_schedule_with_a_token() -> None:
    publish = _publish()
    publish["jobs"]["deploy"]["if"] = SCHEDULE_CONDITION
    publish[True]["schedule"] = [{"cron": "0 6 * * *"}]
    found = problems("publish.yml", publish)
    assert "publish.yml holds a token and runs on schedule" in found
    assert "publish.yml:deploy holds a write or a token on more than a push to main" in found


def _retry() -> dict:
    return copy.deepcopy(_workflows()[RETRY])


@pytest.mark.parametrize(
    "trigger",
    [
        {**RETRY_TRIGGER, "workflows": ["Infra", "CI"]},
        {**RETRY_TRIGGER, "types": ["completed", "requested"]},
        {"workflows": ["Infra"], "types": ["completed"]},
        {**RETRY_TRIGGER, "branches": ["main", "claude/x"]},
    ],
    ids=["another-workflow", "requested", "any-branch", "another-branch"],
)
def test_the_apply_retry_runs_on_infra_s_end_on_main_alone(trigger) -> None:
    retry = _retry()
    assert retry[True]["workflow_run"] == RETRY_TRIGGER and problems(RETRY, retry) == []
    retry[True]["workflow_run"] = trigger
    assert problems(RETRY, retry) == [f"{RETRY} runs on workflow_run"]


@pytest.mark.parametrize(
    "condition",
    [
        SCHEDULE_CONDITION,
        RETRY_CONDITION.replace("    github.event.workflow_run.head_branch == 'main' &&\n", ""),
        RETRY_CONDITION.replace(
            "    github.event.workflow_run.head_repository.full_name == github.repository &&\n", ""
        ),
        RETRY_CONDITION.replace(
            "'push' ||", "'pull_request' || github.event.workflow_run.event == 'push' ||"
        ),
        RETRY_CONDITION.replace("github.ref == 'refs/heads/main' && ", ""),
    ],
    ids=["no-event", "any-branch", "a-fork", "a-pull-request", "any-ref"],
)
def test_the_apply_retry_s_condition_admits_only_main_s_own_runs(condition) -> None:
    retry = _retry()
    retry["jobs"]["retry"]["if"] = condition
    assert problems(RETRY, retry) == [
        f"{RETRY}:retry holds a write or a token on more than a push to main"
    ]


def test_no_other_workflow_takes_the_apply_retry_s_event() -> None:
    promote = copy.deepcopy(_workflows()["promote.yml"])
    promote[True]["workflow_run"] = RETRY_TRIGGER
    promote["jobs"]["promote"]["if"] = RETRY_CONDITION
    found = problems("promote.yml", promote)
    assert "promote.yml runs on workflow_run" in found
    assert "promote.yml runs on more than its schedule and a dispatch" in found
    assert "promote.yml:promote holds a write or a token on more than a push to main" in found
