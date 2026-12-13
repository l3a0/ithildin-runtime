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
    """gh api, answering from runs and their jobs, and recording each POST."""

    def __init__(self, runs: list[dict], jobs: dict[int, list[dict]], head: str = HEAD):
        self.runs, self.jobs, self.head = runs, jobs, head
        self.posts: list[list[str]] = []
        self.fail: str | None = None

    def __call__(self, command: list[str]) -> subprocess.CompletedProcess:
        assert command[:2] == ["gh", "api"]
        path = command[-1] if "--method" not in command else command[command.index("--method") + 2]
        if self.fail and self.fail in path:
            return subprocess.CompletedProcess(command, 1, "", "secret detail")
        if "--method" in command:
            self.posts.append(command[2:])
            return subprocess.CompletedProcess(command, 0, "", "")
        if path.endswith("/git/ref/heads/main"):
            out = {"object": {"sha": self.head}}
        elif "/jobs?" in path:
            out = {"jobs": self.jobs[int(path.split("/runs/")[1].split("/")[0])]}
        else:
            assert f"repos/{REPO}/actions/workflows/infra.yml/runs?branch=main" in path
            out = {"workflow_runs": self.runs}
        return subprocess.CompletedProcess(command, 0, json.dumps(out), "")


def _main(github: GitHub, now: datetime = OPEN) -> tuple[int, str]:
    out = io.StringIO()
    return retry.main([REPO], call=github, now=now, out=out), out.getvalue()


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
    github = GitHub(
        [_run(2), _run(1, OLDER)],
        {2: [_job(PAPER, 2, waited=True), _job(VM, 2)], 1: [_job(SHADOW, 1, waited=True)]},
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
    assert checking == dict(retry.JOBS)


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


def test_waits_in_two_runs_dispatch_once_even_where_the_newer_is_main_s_head() -> None:
    # Shadow's apply waited in main's head, and paper's VM job, which run 2 skipped, waited in
    # run 1. One dispatch carries both, where a re-run would leave run 1's wait for later.
    skipped = {"name": VM, "conclusion": "skipped", "steps": []}
    github = GitHub(
        [_run(2), _run(1, OLDER)],
        {2: [_job(SHADOW, 2, waited=True), _job(PAPER, 2), skipped], 1: [_job(VM, 1, waited=True)]},
    )
    assert _main(github)[0] == 0
    (post,) = github.posts
    assert post[2].endswith("/dispatches") and post[-1] == "inputs[paper_vm]=true"
