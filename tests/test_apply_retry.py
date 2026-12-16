"""An apply that waited for the window runs again in the next one, with no person starting it."""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest
import yaml

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "infra" / "ci" / "apply_retry.py"
FLOW = ROOT / ".github" / "workflows" / "apply-retry.yml"
REPO = "l3a0/ithildin-runtime"
HEAD = "a" * 40
OLDER = "b" * 40


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("apply_retry", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


retry = _load()

# Tuesday 8 December 2026: shadow's and paper's start timers fire at 14:00 UTC and their stop
# timers at 22:30 UTC, so the timers alone count the session open until 23:00 UTC, and the
# window shuts again four hours before Wednesday's 14:00.
OPEN = datetime(2026, 12, 9, 2, 0, tzinfo=UTC)
IN_SESSION = datetime(2026, 12, 8, 16, 0, tzinfo=UTC)
NEAR_START = datetime(2026, 12, 9, 10, 30, tzinfo=UTC)


def _run(ran: int, commit: str = HEAD, status: str = "completed", event: str = "push") -> dict:
    return {
        "id": ran, "head_sha": commit, "event": event, "head_branch": "main",
        "path": ".github/workflows/infra.yml", "status": status,
    }  # fmt: skip


def _job(name: str, ran: int, waited: bool = False, conclusion: str = "success") -> dict:
    steps = [{"name": "Apply", "conclusion": "skipped" if waited else conclusion}]
    steps.append(
        {"name": "Wait for the next window", "conclusion": "success" if waited else "skipped"}
    )
    return {"id": ran * 10 + len(name), "name": name, "conclusion": conclusion, "steps": steps}


SHADOW, PAPER, VM = "tofu apply (shadow)", "tofu apply (paper)", "tofu apply (paper VM)"


class GitHub:
    """gh api, answering from runs and their jobs, and recording each POST.

    A re-run makes its run unfinished and a dispatch adds an unfinished dispatch run, as
    GitHub shows them a few seconds later, unless `stuck` says GitHub shows nothing.
    """

    def __init__(
        self,
        runs: list[dict],
        jobs: dict[int, list[dict]],
        head: str | None = HEAD,
        published: list[dict] | None = None,
    ):
        self.runs, self.jobs, self.head = runs, jobs, head
        self.published = published or []
        self.posts: list[list[str]] = []
        self.fail: str | None = None
        self.stuck = False
        self.answer: dict[str, object] = {}

    def __call__(self, command: list[str]) -> subprocess.CompletedProcess:
        assert command[:2] == ["gh", "api"]
        path = command[-1] if "--method" not in command else command[command.index("--method") + 2]
        if self.fail and self.fail in path:
            return subprocess.CompletedProcess(command, 1, "", "secret detail")
        if "--method" in command:
            self.posts.append(command[2:])
            if not self.stuck:
                self._start(path)
            return subprocess.CompletedProcess(command, 0, "", "")
        key = next((k for k in self.answer if k in path), None)
        if key is not None:
            out = self.answer[key]
        elif path.endswith("/git/ref/heads/main"):
            out = {"object": {"sha": self.head}}
        elif "/jobs?" in path:
            out = {"jobs": self.jobs[int(path.split("/runs/")[1].split("/")[0])]}
        elif "/workflows/publish.yml/runs?" in path:
            out = {"workflow_runs": self.published}
        elif "/actions/runs/" in path:
            ran = int(path.rsplit("/", 1)[1])
            out = next(r for r in [*self.runs, *self.published] if r["id"] == ran)
        else:
            assert f"repos/{REPO}/actions/workflows/infra.yml/runs?branch=main" in path
            out = {"workflow_runs": self.runs}
        return subprocess.CompletedProcess(command, 0, json.dumps(out), "")

    def _start(self, path: str) -> None:
        if path.endswith("/dispatches"):
            made = OPEN.isoformat().replace("+00:00", "Z")
            self.runs.insert(
                0, {**_run(99, event="workflow_dispatch", status="queued"), "created_at": made}
            )
            return
        job = int(path.split("/jobs/")[1].split("/")[0])
        ran = next(r for r, listed in self.jobs.items() if any(j.get("id") == job for j in listed))
        for run in [*self.runs, *self.published]:
            if run["id"] == ran:
                run["status"] = "queued"


def _main(github: GitHub, now: datetime = OPEN) -> tuple[int, str]:
    out = io.StringIO()
    code = retry.main([REPO], call=github, now=now, out=out, sleep=lambda seconds: None)
    return code, out.getvalue()


def test_nothing_waits_and_nothing_runs() -> None:
    github = GitHub([_run(1)], {1: [_job(SHADOW, 1), _job(PAPER, 1), _job(VM, 1)]})
    assert _main(github) == (0, "no apply waits for the window between sessions\n")
    assert github.posts == []


def test_a_job_that_waited_in_main_s_head_is_re_run_alone_in_its_own_run() -> None:
    waited = _job(PAPER, 1, waited=True)
    github = GitHub([_run(1)], {1: [_job(SHADOW, 1), waited, _job(VM, 1)]})
    code, said = _main(github)
    assert code == 0 and "re-ran run 1's tofu apply (paper) job" in said
    assert github.posts == [["--method", "POST", f"repos/{REPO}/actions/jobs/{waited['id']}/rerun"]]


def test_two_jobs_that_waited_in_one_run_are_re_run_one_an_hour() -> None:
    first = _job(SHADOW, 1, waited=True)
    github = GitHub([_run(1)], {1: [first, _job(PAPER, 1, waited=True), _job(VM, 1)]})
    assert _main(github)[0] == 0
    assert github.posts == [["--method", "POST", f"repos/{REPO}/actions/jobs/{first['id']}/rerun"]]


def test_a_job_that_waited_in_an_older_commit_dispatches_main() -> None:
    # Run 2 is main's head and ran no paper VM job, so run 1's wait is the newest for it, and
    # a re-run there would refuse as not main's head.
    skipped = {"name": VM, "conclusion": "skipped", "steps": []}
    github = GitHub(
        [_run(2), _run(1, OLDER)],
        {2: [_job(SHADOW, 2), _job(PAPER, 2), skipped], 1: [_job(VM, 1, waited=True)]},
    )
    code, said = _main(github)
    assert code == 0 and "dispatched infra.yml from main, with paper_vm=true" in said
    (post,) = github.posts
    assert post[:3] == ["--method", "POST", f"repos/{REPO}/actions/workflows/infra.yml/dispatches"]
    assert post[3:] == ["-f", "ref=main", "-f", "inputs[paper_vm]=true"]


def test_a_dispatch_runs_paper_s_vm_job_only_where_it_waited() -> None:
    # Main's head is a commit no run of infra.yml has run yet, so nothing can be re-run.
    github = GitHub(
        [_run(2), _run(1, OLDER)],
        {2: [_job(PAPER, 2, waited=True), _job(VM, 2)], 1: [_job(SHADOW, 1, waited=True)]},
        head="c" * 40,
    )
    assert _main(github)[0] == 0
    assert github.posts[0][-1] == "inputs[paper_vm]=false"


def test_a_newer_run_that_applied_settles_an_older_wait() -> None:
    github = GitHub(
        [_run(2), _run(1, OLDER)],
        {2: [_job(SHADOW, 2), _job(PAPER, 2), _job(VM, 2)], 1: [_job(PAPER, 1, waited=True)]},
    )
    assert _main(github)[0] == 0 and github.posts == []


def test_an_unfinished_run_starts_nothing() -> None:
    github = GitHub([_run(2, status="waiting"), _run(1)], {1: [_job(PAPER, 1, waited=True)]})
    code, said = _main(github)
    assert code == 0 and "run 2 of infra.yml on main has not finished" in said
    assert github.posts == []


@pytest.mark.parametrize("now", [IN_SESSION, NEAR_START], ids=["in-session", "near-start"])
def test_a_window_the_timers_shut_starts_nothing(now: datetime) -> None:
    github = GitHub([_run(1)], {1: [_job(VM, 1, waited=True)]})
    code, said = _main(github, now)
    assert code == 0 and "is shut by the host's timers, so nothing runs again now" in said
    assert github.posts == []


def test_a_job_that_waited_and_then_failed_on_its_re_run_waits_no_more() -> None:
    github = GitHub([_run(1)], {1: [_job(PAPER, 1, conclusion="failure")]})
    assert _main(github)[0] == 0 and github.posts == []


def test_runs_of_other_events_branches_or_files_are_not_read() -> None:
    stranger = {**_run(3), "path": ".github/workflows/other.yml", "status": "in_progress"}
    pull = {**_run(2, status="in_progress"), "event": "pull_request"}
    github = GitHub([stranger, pull, _run(1)], {1: [_job(PAPER, 1, waited=True)]})
    assert _main(github)[0] == 0 and len(github.posts) == 1


@pytest.mark.parametrize("where", ["/runs?", "/jobs?", "/git/ref/", "/rerun", "/dispatches"])
def test_a_read_or_a_start_that_fails_fails_the_job_and_prints_nothing_gh_said(where) -> None:
    # Run 2 is main's head, so a wait there is re-run, and a newer head makes it a dispatch.
    github = GitHub([_run(2)], {2: [_job(PAPER, 2, waited=True)]})
    if where == "/dispatches":
        github.head = OLDER
    github.fail = where
    code, said = _main(github)
    assert code == 1 and "::error::gh api" in said and "secret" not in said
    assert github.posts == []


def test_a_timer_it_cannot_read_fails_the_job(tmp_path: Path) -> None:
    github = GitHub([_run(1)], {1: [_job(VM, 1, waited=True)]})
    out = io.StringIO()
    assert retry.main([REPO], call=github, now=OPEN, root=tmp_path, out=out) == 1
    assert "::error::the session's times cannot be worked out" in out.getvalue()
    assert github.posts == []


def test_each_apply_job_that_checks_the_window_is_one_it_reads() -> None:
    flow = yaml.safe_load((ROOT / ".github" / "workflows" / "infra.yml").read_text())
    checking = {
        job["name"]: next(
            s["run"].split("--environment ")[1].split()[0]
            for s in job["steps"]
            if s.get("name") == "Check the window between sessions"
        )
        for job in flow["jobs"].values()
        if any(s.get("name") == "Check the window between sessions" for s in job.get("steps", []))
    }
    assert checking == {VM: "paper"}
    # It also reads the two jobs that checked the window before, for a wait they left.
    assert checking.items() <= dict(retry.JOBS).items()


def test_the_workflow_runs_it_every_hour_on_main_with_a_token_that_may_start_runs() -> None:
    flow = yaml.safe_load(FLOW.read_text())
    assert flow[True]["schedule"] == [{"cron": "23 * * * *"}]
    (job,) = flow["jobs"].values()
    assert job["permissions"] == {"contents": "read", "actions": "write"}
    assert "environment" not in job and "id-token" not in job["permissions"]
    assert job["concurrency"] == {"group": "apply-retry", "cancel-in-progress": False}
    (step,) = [s for s in job["steps"] if "run" in s]
    assert step["run"] == 'python3 infra/ci/apply_retry.py "$REPO"'
    assert step["env"] == {"GH_TOKEN": "${{ github.token }}", "REPO": "${{ github.repository }}"}


def test_a_wait_in_main_s_head_is_re_run_first_even_beside_an_older_wait() -> None:
    # Shadow's apply waited in main's head, and paper's VM job, which run 2 skipped, waited in
    # run 1. The head's own job runs again first, so the head's push run is the one that
    # passes, which shadow's deploy reads. The next hour dispatches for run 1's wait.
    skipped = {"name": VM, "conclusion": "skipped", "steps": []}
    shadow = _job(SHADOW, 2, waited=True)
    github = GitHub(
        [_run(2), _run(1, OLDER)],
        {2: [shadow, _job(PAPER, 2), skipped], 1: [_job(VM, 1, waited=True)]},
    )
    assert _main(github)[0] == 0
    assert github.posts == [["--method", "POST", f"repos/{REPO}/actions/jobs/{shadow['id']}/rerun"]]


def test_a_wait_in_main_s_head_is_picked_whatever_its_place_among_the_jobs() -> None:
    # Shadow waited in run 1 and paper in main's head, run 2, which skipped shadow. Shadow
    # comes first among the jobs, so a pick of the first waiting job would take run 1's.
    skipped = {"name": SHADOW, "conclusion": "skipped", "steps": []}
    paper = _job(PAPER, 2, waited=True)
    github = GitHub(
        [_run(2), _run(1, OLDER)],
        {2: [skipped, paper, _job(VM, 2)], 1: [_job(SHADOW, 1, waited=True)]},
    )
    assert _main(github)[0] == 0
    assert github.posts[0] == ["--method", "POST", f"repos/{REPO}/actions/jobs/{paper['id']}/rerun"]


def test_an_older_dispatch_does_not_pass_for_the_one_just_made() -> None:
    made = datetime(2026, 12, 9, 1, 0, tzinfo=UTC).isoformat().replace("+00:00", "Z")
    older = {**_run(3, event="workflow_dispatch"), "created_at": made}
    github = GitHub(
        [_run(2), older, _run(1, OLDER)],
        {2: [_job(SHADOW, 2)], 3: [_job(SHADOW, 3)], 1: [_job(VM, 1, waited=True)]},
    )
    github.stuck = True
    code, said = _main(github)
    assert code == 1 and "::error::GitHub showed no run of the start within 120 seconds" in said


def test_a_start_github_never_shows_fails_the_job() -> None:
    github = GitHub([_run(1)], {1: [_job(PAPER, 1, waited=True)]})
    github.stuck = True
    code, said = _main(github)
    assert code == 1 and "::error::GitHub showed no run of the start within 120 seconds" in said
    assert len(github.posts) == 1


def test_a_dispatch_waits_until_github_lists_its_run() -> None:
    github = GitHub(
        [_run(2), _run(1, OLDER)], {2: [_job(SHADOW, 2)], 1: [_job(VM, 1, waited=True)]}
    )
    code, said = _main(github)
    assert code == 0 and "dispatched" in said and github.runs[0]["event"] == "workflow_dispatch"


def _published(conclusion: str = "failure", ended: str = "2026-12-09T01:00:00Z") -> GitHub:
    shadow = {**_job(SHADOW, 1), "completed_at": "2026-12-09T01:30:00Z"}
    deploy = {"id": 77, "name": "deploy", "conclusion": conclusion, "completed_at": ended}
    publish = {**_run(5), "path": ".github/workflows/publish.yml"}
    return GitHub(
        [_run(1)], {1: [shadow, _job(PAPER, 1), _job(VM, 1)], 5: [deploy]}, published=[publish]
    )


def test_a_deploy_that_failed_before_the_shadow_apply_passed_runs_again_once() -> None:
    github = _published()
    code, said = _main(github)
    assert code == 0 and "re-ran run 5's deploy job" in said
    assert github.posts == [["--method", "POST", f"repos/{REPO}/actions/jobs/77/rerun"]]
    assert github.published[0]["status"] == "queued"


@pytest.mark.parametrize(
    ("conclusion", "ended"),
    [("failure", "2026-12-09T01:45:00Z"), ("success", "2026-12-09T01:00:00Z")],
    ids=["failed-after-the-apply", "passed"],
)
def test_a_deploy_that_failed_after_the_apply_or_passed_is_left_alone(conclusion, ended) -> None:
    github = _published(conclusion, ended)
    assert _main(github) == (0, "no apply waits for the window between sessions\n")
    assert github.posts == []


def test_a_deploy_of_an_older_commit_or_behind_a_shadow_apply_that_waited_is_left_alone() -> None:
    older = _published()
    older.published[0]["head_sha"] = OLDER
    assert _main(older)[0] == 0 and older.posts == []
    waited = _published()
    waited.jobs[1][0] = {**_job(SHADOW, 1, waited=True), "completed_at": "2026-12-09T01:30:00Z"}
    waited.runs[0]["status"] = "completed"
    # The shadow apply that waited is itself re-run, and the deploy waits for it to pass.
    assert _main(waited)[0] == 0
    assert waited.posts == [
        ["--method", "POST", f"repos/{REPO}/actions/jobs/{waited.jobs[1][0]['id']}/rerun"]
    ]


def test_a_run_of_another_branch_is_never_read_as_waiting() -> None:
    branch = {**_run(2), "head_branch": "claude/x"}
    github = GitHub([branch, _run(1)], {2: [_job(PAPER, 2, waited=True)], 1: [_job(PAPER, 1)]})
    assert _main(github)[0] == 0 and github.posts == []


@pytest.mark.parametrize(
    ("where", "answer", "said"),
    [
        ("/workflows/infra.yml/runs?", {}, "GitHub's answer holds no list of infra.yml's runs"),
        ("/jobs?", {"jobs": None}, "GitHub's list of run 1's jobs cannot be read"),
        ("/git/ref/heads/main", {"object": {}}, "GitHub named no head of main"),
        ("/workflows/publish.yml/runs?", {}, "GitHub's answer holds no list of publish.yml's runs"),
    ],
    ids=["runs", "jobs", "head", "published"],
)
def test_an_answer_it_cannot_read_fails_the_job_and_starts_nothing(where, answer, said) -> None:
    # With nothing waiting, the read of publish.yml's runs follows a shadow apply that passed.
    published = where == "/workflows/publish.yml/runs?"
    first = _job(SHADOW, 1) if published else _job(PAPER, 1, waited=True)
    github = GitHub([_run(1)], {1: [first]})
    github.answer[where] = answer
    code, out = _main(github)
    assert code == 1 and f"::error::{said}" in out
    assert github.posts == []
