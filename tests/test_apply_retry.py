"""An apply that waited for the window runs again in the next one, with no person starting it."""

from __future__ import annotations

import ast
import importlib.util
import inspect
import io
import itertools
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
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


def _run(
    ran: int, commit: str = HEAD, status: str = "completed", event: str = "push", attempt: int = 1
) -> dict:
    return {
        "id": ran, "head_sha": commit, "event": event, "head_branch": "main",
        "path": ".github/workflows/infra.yml", "status": status, "run_attempt": attempt,
        "created_at": _stamp(MADE + timedelta(minutes=ran)),
    }  # fmt: skip


# Runs a test builds were made on 1 December, a minute apart in the order of their ids, so
# every run the fake makes later is newer.
MADE = datetime(2026, 12, 1, tzinfo=UTC)


def _stamp(when: datetime) -> str:
    return when.isoformat().replace("+00:00", "Z")


def _job(
    name: str,
    ran: int,
    waited: bool = False,
    conclusion: str = "success",
    checked: datetime = IN_SESSION,
    job_id: int | None = None,
    again: datetime | None = None,
) -> dict:
    """An apply job whose window check ran at `checked`, and that waited or applied.

    Where `again` is given, the second window check ran then, as the last before the apply.
    """
    second = {"name": "Check the window between sessions again", "conclusion": "skipped",
              "started_at": _stamp(checked), "completed_at": _stamp(checked)}  # fmt: skip
    if again is not None:
        second = {**second, "conclusion": "success", "started_at": _stamp(again),
                  "completed_at": _stamp(again + timedelta(seconds=30))}  # fmt: skip
    steps = [
        {
            "name": "Check the window between sessions", "conclusion": "success",
            "started_at": _stamp(checked), "completed_at": _stamp(checked + timedelta(seconds=30)),
        },
        second,
        {"name": "Apply", "conclusion": "skipped" if waited else conclusion},
        {"name": "Wait for the next window", "conclusion": "success" if waited else "skipped"},
    ]  # fmt: skip
    made = job_id if job_id is not None else ran * 10 + len(name)
    return {
        "id": made, "name": name, "conclusion": conclusion, "steps": steps,
        "started_at": _stamp(checked),
        "html_url": f"https://github.com/{REPO}/actions/runs/{ran}/job/{made}",
    }  # fmt: skip


SHADOW, PAPER, VM = "tofu apply (shadow)", "tofu apply (paper)", "tofu apply (paper VM)"


class GitHub:
    """gh api on a clock, answering from runs and their jobs, and recording each POST.

    Both clocks move only at `sleep`, which applies each event due by then. A start makes its
    run unfinished at once, as GitHub shows it a few seconds later, unless `stuck` says GitHub
    shows nothing, and ends it `took` seconds later. A started apply job then applies, or waits
    again where `outcome` names it "waits", with its window check run as it ends.
    """

    def __init__(
        self,
        runs: list[dict],
        jobs: dict[int, list[dict]],
        head: str | None = HEAD,
        published: list[dict] | None = None,
        now: datetime = OPEN,
    ):
        self.runs, self.jobs, self.head = runs, jobs, head
        self.published = published or []
        self.posts: list[list[str]] = []
        # Each start of an apply, as the time and the job's name, or "dispatch" for infra.yml.
        self.applied: list[tuple[datetime, str]] = []
        self.fail: str | None = None
        self.stuck = False
        self.answer: dict[str, object] = {}
        self.now, self.mono = now, 0.0
        self.state = "active"
        self.outcome: dict[str, str] = {}
        self.took = 1800
        # How many seconds of the time of day each call to GitHub takes.
        self.tick = 0
        # How many times each run's first attempt's jobs were read.
        self.first_reads: dict[int, int] = {}
        # The jobs of each re-run run's first attempt, as they were before its first re-run.
        # Every job of a run a test builds at a later attempt was re-run, so it began earlier
        # in the first attempt.
        self.first: dict[int, list[dict]] = {
            run["id"]: [{**job, "started_at": _stamp(MADE)} for job in jobs.get(run["id"], [])]
            for run in runs
            if run.get("run_attempt", 1) > 1
        }
        self.due: list[tuple[float, int, object]] = []
        self.retries: list[dict] = []
        self.made = itertools.count(1000)
        # How many times each run's jobs were read.
        self.reads: dict[int, int] = {}

    def clock(self) -> datetime:
        return self.now

    def elapsed(self) -> float:
        return self.mono

    def at(self, when: datetime, event) -> None:
        """Do `event` once the time of day reaches `when`."""
        self.due.append((self.mono + (when - self.now).total_seconds(), next(self.made), event))

    def sleep(self, seconds: float) -> None:
        self.mono += seconds
        self.now += timedelta(seconds=seconds)
        while True:
            ready = sorted(item for item in self.due if item[0] <= self.mono)
            if not ready:
                return
            self.due.remove(ready[0])
            ready[0][2]()

    def __call__(self, command: list[str]) -> subprocess.CompletedProcess:
        assert command[:2] == ["gh", "api"]
        self.now += timedelta(seconds=self.tick)
        path = command[-1] if "--method" not in command else command[command.index("--method") + 2]
        if self.fail and self.fail in path:
            return subprocess.CompletedProcess(command, 1, "", "secret detail")
        if "--method" in command:
            self.posts.append(command[2:])
            if not self.stuck:
                self._start(path, command)
            return subprocess.CompletedProcess(command, 0, "", "")
        key = next((k for k in self.answer if k in path), None)
        if key is not None:
            out = self.answer[key]
        elif path.endswith("/actions/workflows/apply-retry.yml"):
            out = {"state": self.state}
        elif "/workflows/apply-retry.yml/runs?" in path:
            out = {"workflow_runs": self.retries}
        elif path.endswith("/git/ref/heads/main"):
            out = {"object": {"sha": self.head}}
        elif "/attempts/1/jobs?" in path:
            ran = int(path.split("/runs/")[1].split("/")[0])
            self.first_reads[ran] = self.first_reads.get(ran, 0) + 1
            out = {"jobs": self.first.get(ran, self.jobs[ran])}
        elif "/jobs?" in path:
            ran = int(path.split("/runs/")[1].split("/")[0])
            self.reads[ran] = self.reads.get(ran, 0) + 1
            out = {"jobs": self.jobs[ran]}
        elif "/workflows/publish.yml/runs?" in path:
            out = {"workflow_runs": self.published}
        elif "/actions/runs/" in path:
            ran = int(path.rsplit("/", 1)[1])
            out = next(r for r in [*self.runs, *self.published] if r["id"] == ran)
        else:
            assert f"repos/{REPO}/actions/workflows/infra.yml/runs?branch=main" in path
            out = {"workflow_runs": self.runs}
        return subprocess.CompletedProcess(command, 0, json.dumps(out), "")

    def _ended(self, name: str, ran: int) -> dict:
        """A job that began `took` seconds ago, as GitHub records it, and ends now."""
        waits = self.outcome.get(name) == "waits"
        job = _job(name, ran, waited=waits, checked=self.now, job_id=next(self.made))
        began = self.now - timedelta(seconds=self.took)
        return {**job, "started_at": _stamp(began), "completed_at": _stamp(self.now)}

    def _start(self, path: str, command: list[str]) -> None:
        if path.endswith("/apply-retry.yml/dispatches"):
            made = {"id": next(self.made), "event": "workflow_dispatch", "status": "pending",
                    "head_branch": "main", "path": ".github/workflows/apply-retry.yml"}  # fmt: skip
            self.retries.insert(0, {**made, "created_at": _stamp(self.now)})
            return
        if path.endswith("/dispatches"):
            ran = next(self.made)
            run = {**_run(ran, self.head or HEAD, "queued", "workflow_dispatch")}
            run["created_at"] = _stamp(self.now)
            self.runs.insert(0, run)
            self.applied.append((self.now, "dispatch"))
            vm = "inputs[paper_vm]=true" in command

            def end() -> None:
                if self.outcome.get("dispatch") == "skipped":
                    self.jobs[ran] = [
                        {"id": next(self.made), "name": name, "conclusion": "skipped", "steps": []}
                        for name in (SHADOW, PAPER, VM)
                    ]
                    self.jobs[ran].append({"id": next(self.made), "name": "tofu fmt",
                                           "conclusion": "failure", "steps": []})  # fmt: skip
                    run["status"] = "completed"
                    return
                self.jobs[ran] = [self._ended(SHADOW, ran), self._ended(PAPER, ran)]
                skipped = {"id": next(self.made), "name": VM, "conclusion": "skipped", "steps": []}
                self.jobs[ran].append(self._ended(VM, ran) if vm else skipped)
                run["status"] = "completed"

            self.at(self.now + timedelta(seconds=self.took), end)
            return
        job = int(path.split("/jobs/")[1].split("/")[0])
        ran = next(r for r, listed in self.jobs.items() if any(j.get("id") == job for j in listed))
        run = next(r for r in [*self.runs, *self.published] if r["id"] == ran)
        if run not in self.published:
            self.first.setdefault(ran, [dict(listed) for listed in self.jobs[ran]])
        run["status"] = "queued"
        run["run_attempt"] = run.get("run_attempt", 1) + 1
        if run not in self.published:
            name = next(j["name"] for j in self.jobs[ran] if j.get("id") == job)
            self.applied.append((self.now, name))

        def finish() -> None:
            listed = self.jobs[ran]
            index = next(i for i, j in enumerate(listed) if j.get("id") == job)
            if run in self.published:
                listed[index] = {**listed[index], "conclusion": "success"}
            else:
                listed[index] = self._ended(listed[index]["name"], ran)
            run["status"] = "completed"

        self.at(self.now + timedelta(seconds=self.took), finish)


def _main(github: GitHub, root: Path = ROOT) -> tuple[int, str]:
    out = io.StringIO()
    code = retry.main(
        [REPO], call=github, clock=github.clock, elapsed=github.elapsed, sleep=github.sleep,
        root=root, out=out,
    )  # fmt: skip
    return code, out.getvalue()


def _chain(github: GitHub, links: int = 6) -> tuple[list[int], str]:
    """Run the retry, and again for each run it hands over to, as GitHub would."""
    codes, said = [], ""
    for _ in range(links):
        handed = len(github.retries)
        code, out = _main(github)
        codes.append(code)
        said += out
        if len(github.retries) == handed:
            return codes, said
    raise AssertionError(f"the retry handed over {links} times\n{said}")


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


def test_every_job_that_waited_runs_in_the_same_window_one_after_another_once_each() -> None:
    # Rule 2. All three waited in main's head's run during Tuesday's session. Each runs for
    # half an hour, and the next starts only once the one before has ended.
    github = GitHub(
        [_run(1)],
        {1: [_job(SHADOW, 1, waited=True), _job(PAPER, 1, waited=True), _job(VM, 1, waited=True)]},
        now=datetime(2026, 12, 8, 15, 40, tzinfo=UTC),
    )
    codes, said = _chain(github)
    assert codes[-1] == 0 and said.endswith("no apply waits for the window between sessions\n")
    assert [name for _, name in github.applied] == [SHADOW, PAPER, VM]
    times = [when for when, _ in github.applied]
    assert all(
        later - earlier >= timedelta(seconds=github.took)
        for earlier, later in zip(times, times[1:], strict=False)
    )
    assert times[-1] < datetime(2026, 12, 9, 10, 0, tzinfo=UTC)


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


def test_an_unfinished_run_starts_nothing_and_is_read_again_once_it_ends() -> None:
    # Run 2 applies paper at 02:30, which settles run 1's wait, so nothing starts.
    busy = _run(2, status="waiting")
    github = GitHub([busy, _run(1)], {1: [_job(PAPER, 1, waited=True)]})

    def end() -> None:
        github.jobs[2] = [_job(PAPER, 2, checked=OPEN)]
        busy["status"] = "completed"

    github.at(OPEN + timedelta(minutes=30), end)
    code, said = _main(github)
    assert code == 0 and said.startswith("run 2 of infra.yml on main has not finished")
    assert said.endswith("no apply waits for the window between sessions\n")
    assert github.posts == []


def test_a_run_that_never_ends_hands_over_and_starts_nothing() -> None:
    github = GitHub([_run(2, status="waiting"), _run(1)], {1: [_job(PAPER, 1, waited=True)]})
    code, said = _main(github)
    assert code == 0 and github.applied == []
    assert github.posts == [
        ["--method", "POST", f"repos/{REPO}/actions/workflows/apply-retry.yml/dispatches",
         "-f", "ref=main"]
    ]  # fmt: skip
    assert said.endswith(
        "dispatched apply-retry.yml from main, which goes on once this run ends, since this run "
        "nears GitHub's limit of six hours a job\n"
    )
    assert retry.HANDOVER <= github.mono <= retry.HANDOVER + retry.CHECK_EVERY + retry.SETTLE


@pytest.mark.parametrize(
    ("now", "opens"),
    [
        (datetime(2026, 12, 8, 15, 40, tzinfo=UTC), datetime(2026, 12, 8, 23, 0, tzinfo=UTC)),
        (IN_SESSION, datetime(2026, 12, 8, 23, 0, tzinfo=UTC)),
        (NEAR_START, datetime(2026, 12, 9, 23, 0, tzinfo=UTC)),
    ],
    ids=["waited-at-15-40", "in-session", "near-start"],
)
def test_a_waiting_apply_starts_within_an_hour_of_the_window_opening(now, opens) -> None:
    # Rule 1. The timers count Tuesday's and Wednesday's sessions open from 14:00 until 23:00
    # UTC, and the window shut from 10:00, four hours before the next start. A check before
    # the window opens starts nothing, and the first start comes within the hour after.
    github = GitHub([_run(1)], {1: [_job(VM, 1, waited=True, checked=now)]}, now=now)
    codes, said = _chain(github)
    assert codes[-1] == 0 and "is shut by the host's timers, so nothing runs again now" in said
    ((when, name),) = github.applied
    assert name == VM and opens <= when <= opens + timedelta(hours=1)


def test_a_job_that_waited_and_then_failed_on_its_re_run_waits_no_more() -> None:
    github = GitHub([_run(1)], {1: [_job(PAPER, 1, conclusion="failure")]})
    assert _main(github)[0] == 0 and github.posts == []


def test_runs_of_other_events_branches_or_files_are_not_read() -> None:
    stranger = {**_run(3), "path": ".github/workflows/other.yml", "status": "in_progress"}
    busy = {**_run(2, status="in_progress"), "event": "pull_request"}
    pull = {**_run(4), "event": "pull_request"}
    waited = _job(PAPER, 1, waited=True)
    github = GitHub(
        [stranger, pull, busy, _run(1)], {4: [_job(PAPER, 4, waited=True)], 1: [waited]}
    )
    assert _main(github)[0] == 0
    assert github.posts == [["--method", "POST", f"repos/{REPO}/actions/jobs/{waited['id']}/rerun"]]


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
    code, said = _main(github, tmp_path)
    assert code == 1 and "::error::the session's times cannot be worked out" in said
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


def test_a_wait_in_main_s_head_is_re_run_first_even_beside_an_older_wait() -> None:
    # Shadow's apply waited in main's head, and paper's VM job, which run 2 skipped, waited in
    # run 1. The head's own job runs again first, so the head's push run is the one that
    # passes, which shadow's deploy reads. Once it has ended, a dispatch covers run 1's wait.
    skipped = {"name": VM, "conclusion": "skipped", "steps": []}
    shadow = _job(SHADOW, 2, waited=True)
    github = GitHub(
        [_run(2), _run(1, OLDER)],
        {2: [shadow, _job(PAPER, 2), skipped], 1: [_job(VM, 1, waited=True)]},
    )
    assert _main(github)[0] == 0
    assert github.posts[0] == [
        "--method",
        "POST",
        f"repos/{REPO}/actions/jobs/{shadow['id']}/rerun",
    ]
    assert github.posts[1][-1] == "inputs[paper_vm]=true"
    assert [name for _, name in github.applied] == [SHADOW, "dispatch"]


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
    assert [post[2] for post in github.posts] == [
        f"repos/{REPO}/actions/workflows/infra.yml/dispatches"
    ]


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
    # The shadow apply that waited is itself re-run, and the deploy runs again once it passed.
    shadow = waited.jobs[1][0]["id"]
    assert _main(waited)[0] == 0
    assert waited.posts == [
        ["--method", "POST", f"repos/{REPO}/actions/jobs/{shadow}/rerun"],
        ["--method", "POST", f"repos/{REPO}/actions/jobs/77/rerun"],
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


WAITED_AT = datetime(2026, 12, 8, 15, 40, tzinfo=UTC)
NEWER = "c" * 40


def test_a_merge_during_the_wait_leads_it_to_the_newer_head_s_run() -> None:
    # Rule 3. Paper's VM job waited in run 1, then a merge at 20:00 made run 2 main's head,
    # where it waited again. The retry re-runs run 2's job, and never run 1's.
    github = GitHub([_run(1)], {1: [_job(VM, 1, waited=True, checked=WAITED_AT)]}, now=WAITED_AT)
    merge = datetime(2026, 12, 8, 20, 0, tzinfo=UTC)
    newer = _job(VM, 2, waited=True, checked=merge)

    def merged() -> None:
        github.head = NEWER
        github.runs.insert(0, _run(2, NEWER))
        github.jobs[2] = [_job(SHADOW, 2, checked=merge), _job(PAPER, 2, checked=merge), newer]

    github.at(merge, merged)
    codes, _ = _chain(github)
    assert codes[-1] == 0
    assert [post[-1] for post in github.posts if "/jobs/" in post[-1]] == [
        f"repos/{REPO}/actions/jobs/{newer['id']}/rerun"
    ]


def test_a_run_that_starts_during_the_wait_holds_the_start_until_it_has_ended() -> None:
    # Rule 3. A run of a merge starts at 22:50 and applies paper's VM job at 23:40, which
    # settles run 1's wait, so the window opening at 23:00 starts nothing.
    github = GitHub([_run(1)], {1: [_job(VM, 1, waited=True, checked=WAITED_AT)]}, now=WAITED_AT)
    busy = _run(2, NEWER, status="in_progress")

    def merged() -> None:
        github.head = NEWER
        github.runs.insert(0, busy)
        github.jobs[2] = []

    def ended() -> None:
        github.jobs[2] = [_job(VM, 2, checked=datetime(2026, 12, 8, 23, 40, tzinfo=UTC))]
        busy["status"] = "completed"

    github.at(datetime(2026, 12, 8, 22, 50, tzinfo=UTC), merged)
    github.at(datetime(2026, 12, 8, 23, 40, tzinfo=UTC), ended)
    codes, said = _chain(github)
    assert codes[-1] == 0 and github.applied == []
    assert "run 2 of infra.yml on main has not finished, so nothing runs again now" in said
    assert said.endswith("no apply waits for the window between sessions\n")


def test_a_job_that_waits_again_after_its_start_fails_the_run_and_starts_no_more() -> None:
    # Rule 7. Paper's apply waited in Tuesday's session. Its re-run at 02:00 waits again at
    # 02:30, while the timers count the window open, so the records and the timers disagree.
    github = GitHub([_run(1)], {1: [_job(PAPER, 1, waited=True)]})
    github.outcome[PAPER] = "waits"
    # This run and the next one, from the event or the schedule, read the same records: the
    # re-run's wait, judged at the time its check ran. Neither starts it again.
    for _ in range(2):
        code, said = _main(github)
        again = next(j for j in github.jobs[1] if j["name"] == PAPER)
        assert code == 1 and [name for _, name in github.applied] == [PAPER]
        assert said.splitlines()[-1] == (
            "::error::run 1's tofu apply (paper) job waited again at 2026-12-09T02:30:00+00:00, "
            "when the host's timers count the window between sessions open, so the session "
            "records and the timers disagree and it does not start again. Its own reasons are in "
            f"its log: {again['html_url']}"
        )


@pytest.mark.parametrize(
    ("edge", "now"),
    [
        # It began at 22:59:45, before the timers open the window at 23:00.
        (datetime(2026, 12, 8, 22, 59, 45, tzinfo=UTC), OPEN),
        # It began at 09:59:50 and ended at 10:20, after the window shut, four hours before
        # Wednesday's 14:00 start.
        (datetime(2026, 12, 9, 9, 59, 50, tzinfo=UTC), datetime(2026, 12, 9, 23, 30, tzinfo=UTC)),
    ],
)
def test_a_wait_whose_check_ran_across_the_window_s_edge_is_started(
    edge: datetime, now: datetime
) -> None:
    # One end of the check fell in a shut window, so it is a wait the timers called for, and
    # the retry starts it.
    github = GitHub([_run(1, attempt=2)], {1: [_job(PAPER, 1, waited=True, checked=edge)]}, now=now)
    assert _main(github)[0] == 0 and [name for _, name in github.applied] == [PAPER]


def test_a_wait_in_a_dispatch_run_whose_check_ran_in_an_open_window_is_not_started() -> None:
    # A dispatch's first attempt is judged as a re-run is, since a dispatch is a start.
    waited = _job(VM, 3, waited=True, checked=datetime(2026, 12, 9, 2, 30, tzinfo=UTC))
    github = GitHub(
        [_run(3, event="workflow_dispatch")], {3: [waited]}, now=OPEN + timedelta(hours=1)
    )
    code, said = _main(github)
    assert code == 1 and github.posts == []
    assert said.splitlines()[-1] == (
        "::error::run 3's tofu apply (paper VM) job waited again at 2026-12-09T02:30:00+00:00, "
        "when the host's timers count the window between sessions open, so the session records "
        "and the timers disagree and it does not start again. Its own reasons are in its log: "
        f"{waited['html_url']}"
    )


def test_a_wait_that_names_no_time_its_check_ran_fails_the_run() -> None:
    waited = _job(PAPER, 1, waited=True)
    del waited["steps"][0]["completed_at"]
    github = GitHub([_run(1, event="workflow_dispatch")], {1: [waited]})
    code, said = _main(github)
    assert code == 1 and github.posts == []
    assert said.splitlines()[-1] == (
        "::error::run 1's tofu apply (paper) job names no time its window check ran"
    )


OFF = "apply-retry.yml is turned off, so nothing runs again"


def test_turning_the_retry_off_stops_a_run_that_is_already_waiting() -> None:
    # Rule 8. A run that began at 21:00 waits for 23:00, and the owner turns the retry off at
    # 22:55. The window opens, and it starts nothing, says why and passes.
    start = datetime(2026, 12, 8, 21, 0, tzinfo=UTC)
    github = GitHub([_run(1)], {1: [_job(VM, 1, waited=True)]}, now=start)
    github.at(
        datetime(2026, 12, 8, 22, 55, tzinfo=UTC),
        lambda: setattr(github, "state", "disabled_manually"),
    )
    code, said = _main(github)
    assert code == 0 and github.posts == []
    assert said.splitlines()[-1] == OFF


def test_a_retry_turned_off_hands_over_to_nothing() -> None:
    # Rule 8. Turned off at 20:00, the run that began at 15:40 reaches its hand-over at 20:25
    # and dispatches no new run.
    github = GitHub([_run(1)], {1: [_job(VM, 1, waited=True)]}, now=WAITED_AT)
    github.at(
        datetime(2026, 12, 8, 20, 0, tzinfo=UTC),
        lambda: setattr(github, "state", "disabled_manually"),
    )
    code, said = _main(github)
    assert code == 0 and github.posts == [] and github.retries == []
    assert said.splitlines()[-1] == OFF


def test_a_retry_turned_off_re_runs_no_deploy() -> None:
    github = _published()
    github.state = "disabled_inactivity"
    assert _main(github) == (0, f"no apply waits for the window between sessions\n{OFF}\n")
    assert github.posts == []


@pytest.mark.parametrize("unreadable", ["answer", "fail"])
def test_a_retry_whose_state_cannot_be_read_fails_and_starts_nothing(unreadable) -> None:
    github = GitHub([_run(1)], {1: [_job(PAPER, 1, waited=True)]})
    if unreadable == "answer":
        github.answer["/actions/workflows/apply-retry.yml"] = {}
        said_line = "::error::GitHub's answer does not say whether apply-retry.yml is turned on"
    else:
        github.fail = "/actions/workflows/apply-retry.yml"
        said_line = f"::error::gh api repos/{REPO}/actions/workflows/apply-retry.yml failed"
        said_line += " with exit code 1"
    code, said = _main(github)
    assert code == 1 and github.posts == []
    assert said.splitlines()[-1] == said_line


def _flow() -> dict:
    return yaml.safe_load(FLOW.read_text())


def test_the_hand_over_and_the_job_s_limit_fit_inside_github_s_six_hours() -> None:
    # Rule 9. The worst run goes just short of the hand-over, waits one check, makes a start
    # that settles, then settles its hand-over, with two calls each just short of their limit.
    # Slower calls than that end in GitHub's timeout, which marks the job failed.
    (job,) = _flow()["jobs"].values()
    worst = retry.HANDOVER + retry.CHECK_EVERY + 2 * retry.READS + 2 * retry.SETTLE
    assert worst < job["timeout-minutes"] * 60 < 6 * 3600
    # The rest leaves room for 25 more calls each just short of their limit, more than a
    # round makes once the completed runs' jobs are kept.
    assert job["timeout-minutes"] * 60 - worst >= 25 * retry.READS


def test_the_loop_reads_no_clock_and_sleeps_only_through_what_it_is_given() -> None:
    # Rule 9. Only the entry point, under `if __name__ == "__main__"`, names the system's clocks.
    tree = ast.parse(SCRIPT.read_text())
    entry = next(
        node for node in tree.body
        if isinstance(node, ast.If) and "__main__" in ast.unparse(node.test)
    )  # fmt: skip
    inside = {id(node) for node in ast.walk(entry)}
    named = [
        ast.unparse(node)
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and id(node) not in inside
        and ast.unparse(node)
        in {"datetime.now", "datetime.utcnow", "time.time", "time.monotonic", "time.sleep"}
    ]
    assert named == []
    for name in ("clock", "elapsed", "sleep"):
        assert inspect.signature(retry.main).parameters[name].default is inspect.Parameter.empty


def test_the_window_is_judged_only_by_the_check_that_exists() -> None:
    # Rule 4. The module asks apply_window's own rule whether the window is shut, and works out
    # nothing of its own about when it opens.
    tree = ast.parse(SCRIPT.read_text())
    used = {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "apply_window"
    }
    assert used == {
        "ENVIRONMENTS",
        "outside",
        "Clock",
        "timer",
        "core_sessions",
        "BOUND",
        "Unreadable",
    }


IF = (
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


def test_only_main_s_own_infra_runs_start_it_and_no_step_reads_the_event() -> None:
    # Rule 6. infra.yml also runs on every pull request, which must start nothing here.
    flow = _flow()
    assert flow[True]["workflow_run"] == {
        "workflows": ["Infra"], "types": ["completed"], "branches": ["main"]
    }  # fmt: skip
    infra = yaml.safe_load((ROOT / ".github" / "workflows" / "infra.yml").read_text())
    assert infra["name"] == "Infra"
    assert flow[True]["schedule"] == [{"cron": "23 * * * *"}] and "workflow_dispatch" in flow[True]
    (job,) = flow["jobs"].values()
    assert job["if"] == IF
    for step in job["steps"]:
        read = json.dumps({key: step.get(key) for key in ("run", "env", "with", "if")})
        assert "github.event" not in read
    # The script it runs reads no environment, so it cannot read the event's payload either.
    script = ast.parse(SCRIPT.read_text())
    named = {ast.unparse(node) for node in ast.walk(script) if isinstance(node, ast.Attribute)}
    assert not {"os.environ", "os.getenv"} & named and "GITHUB_" not in SCRIPT.read_text()
    (step,) = [s for s in job["steps"] if "run" in s]
    assert step["run"] == 'python3 infra/ci/apply_retry.py "$REPO"'
    assert step["env"] == {"GH_TOKEN": "${{ github.token }}", "REPO": "${{ github.repository }}"}


def test_one_retry_acts_at_a_time_with_its_group_on_the_job() -> None:
    # Rule 5. On the job, a start the condition turns away never joins the group.
    flow = _flow()
    (job,) = flow["jobs"].values()
    assert "concurrency" not in flow
    assert job["concurrency"] == {"group": "apply-retry", "cancel-in-progress": False}


def test_the_retry_holds_no_credential_but_a_token_that_may_start_runs() -> None:
    # Rule 10.
    flow = _flow()
    (job,) = flow["jobs"].values()
    assert flow["permissions"] == {"contents": "read"}
    assert job["permissions"] == {"contents": "read", "actions": "write"}
    assert "environment" not in job and "secrets." not in FLOW.read_text()


def test_a_push_s_first_wait_is_started_even_where_its_check_ran_in_an_open_window() -> None:
    # Nothing started the push's run in the window, so its wait is not judged a second one.
    # The session records held the window shut at 01:00, and the retry starts it once.
    checked = datetime(2026, 12, 9, 1, 0, tzinfo=UTC)
    github = GitHub([_run(1)], {1: [_job(PAPER, 1, waited=True, checked=checked)]})
    assert _main(github)[0] == 0 and [name for _, name in github.applied] == [PAPER]


def test_a_wait_at_the_second_check_is_judged_by_that_check() -> None:
    # A re-run's first check ran at 09:55 UTC, inside the window, and its second at 10:01,
    # after the window shut four hours before Wednesday's 14:00 start. The second check made
    # it wait, as the timers say it should, so it is started again in the next window.
    first, second = (
        datetime(2026, 12, 9, 9, 55, tzinfo=UTC),
        datetime(2026, 12, 9, 10, 1, tzinfo=UTC),
    )
    waited = _job(PAPER, 1, waited=True, checked=first, again=second)
    github = GitHub(
        [_run(1, attempt=2)], {1: [waited]}, now=datetime(2026, 12, 9, 23, 30, tzinfo=UTC)
    )
    assert _main(github)[0] == 0 and [name for _, name in github.applied] == [PAPER]


def test_a_dispatch_whose_checks_failed_fails_every_later_run_after_one_start() -> None:
    # Main's head fails its checks only in the dispatched run, so that run skips every apply,
    # and run 1's wait is still the newest wait. This run and every later one, such as the one
    # the dispatched run's own end starts, read the failed checks and dispatch nothing more.
    skipped = {"name": VM, "conclusion": "skipped", "steps": []}
    github = GitHub(
        [_run(2), _run(1, OLDER)],
        {2: [_job(SHADOW, 2), _job(PAPER, 2), skipped], 1: [_job(VM, 1, waited=True)]},
    )
    github.outcome["dispatch"] = "skipped"
    for _ in range(3):
        code, said = _main(github)
        assert code == 1 and [name for _, name in github.applied] == ["dispatch"]
        assert said.splitlines()[-1] == (
            "::error::run 1000, main's head's newest infra.yml run, failed its tofu fmt or a tofu "
            "validate job, so a dispatch from main would skip every apply and nothing is "
            "dispatched. Read run 1000's log for why"
        )


def test_a_head_whose_checks_failed_is_never_dispatched() -> None:
    gate = {"name": "tofu validate and test (paper/vm)", "conclusion": "failure", "steps": []}
    skipped = [{"name": name, "conclusion": "skipped", "steps": []} for name in (SHADOW, PAPER, VM)]
    github = GitHub([_run(2), _run(1, OLDER)], {2: [*skipped, gate], 1: [_job(VM, 1, waited=True)]})
    code, said = _main(github)
    assert code == 1 and github.posts == []
    assert said.splitlines()[-1] == (
        "::error::run 2, main's head's newest infra.yml run, failed its tofu fmt or a tofu "
        "validate job, so a dispatch from main would skip every apply and nothing is "
        "dispatched. Read run 2's log for why"
    )


def test_a_dispatch_whose_checks_failed_is_seen_across_a_hand_over() -> None:
    # The window opens at 23:00 just as the run is due to hand over. The run it hands over to
    # reads the skipping dispatch from GitHub, so infra.yml is dispatched once in the window.
    edge = datetime(2026, 12, 8, 23, 0, tzinfo=UTC)
    github = GitHub(
        [_run(1, OLDER)], {1: [_job(SHADOW, 1, waited=True)]}, now=edge - timedelta(seconds=17200)
    )
    github.outcome["dispatch"] = "skipped"
    codes, said = _chain(github)
    assert codes == [0, 1] and [name for _, name in github.applied] == ["dispatch"]
    assert "so a dispatch from main would skip every apply" in said.splitlines()[-1]


def test_a_new_push_s_wait_after_a_start_is_waited_for_like_any_other() -> None:
    # Shadow's re-run applies at 09:45, and paper then waits, since the window shuts at 10:00.
    # A merge at 10:40 makes run 2, whose jobs wait on their first attempt. Nothing started
    # run 2, so the run fails nothing and waits for the next window.
    github = GitHub(
        [_run(1)], {1: [_job(SHADOW, 1, waited=True), _job(PAPER, 1, waited=True)]},
        now=datetime(2026, 12, 9, 9, 45, tzinfo=UTC),
    )  # fmt: skip
    newer = "c" * 40

    def merged() -> None:
        github.head = newer
        github.runs.insert(0, _run(2, newer))
        github.jobs[2] = [
            _job(SHADOW, 2, waited=True, checked=github.now),
            _job(PAPER, 2, waited=True, checked=github.now),
        ]

    github.at(datetime(2026, 12, 9, 10, 40, tzinfo=UTC), merged)
    code, said = _main(github)
    assert code == 0 and "::error::" not in said and [n for _, n in github.applied] == [SHADOW]
    assert "run 2's tofu apply (shadow) job waits for the window between sessions" in said


def test_a_merge_between_two_starts_leads_the_second_to_the_newer_head() -> None:
    # Shadow and paper's VM job waited in run 1. While shadow's re-run applies, a merge makes
    # run 2 main's head, which skipped paper's VM job. So run 1 is no longer main's head, and
    # the second start dispatches main rather than re-running run 1's job.
    github = GitHub(
        [_run(1)], {1: [_job(SHADOW, 1, waited=True), _job(PAPER, 1), _job(VM, 1, waited=True)]}
    )
    skipped = {"name": VM, "conclusion": "skipped", "steps": []}

    def merged() -> None:
        github.head = NEWER
        github.runs.insert(0, _run(2, NEWER))
        github.jobs[2] = [_job(SHADOW, 2, checked=OPEN), _job(PAPER, 2, checked=OPEN), skipped]

    github.at(OPEN + timedelta(minutes=10), merged)
    assert _main(github)[0] == 0
    assert [name for _, name in github.applied] == [SHADOW, "dispatch"]


def test_a_hand_over_github_never_shows_fails_the_run() -> None:
    github = GitHub([_run(2, status="waiting"), _run(1)], {1: [_job(PAPER, 1, waited=True)]})
    github.stuck = True
    code, said = _main(github)
    assert code == 1 and github.retries == []
    assert said.splitlines()[-1] == "::error::GitHub showed no run of the start within 120 seconds"


def test_a_hand_over_is_not_taken_for_the_dispatch_that_started_this_run() -> None:
    # This run may itself be a dispatch a hand-over made hours before, which GitHub lists.
    github = GitHub([_run(2, status="waiting"), _run(1)], {1: [_job(PAPER, 1, waited=True)]})
    earlier = {"id": 900, "event": "workflow_dispatch", "status": "in_progress",
               "head_branch": "main", "path": ".github/workflows/apply-retry.yml",
               "created_at": _stamp(OPEN - timedelta(hours=4))}  # fmt: skip
    github.retries.append(earlier)
    github.stuck = True
    code, said = _main(github)
    assert code == 1 and github.retries == [earlier]
    assert said.splitlines()[-1] == "::error::GitHub showed no run of the start within 120 seconds"


def test_a_dispatch_made_while_the_round_read_does_not_pass_for_the_new_one() -> None:
    # Each call to GitHub takes two seconds. A person's dispatch lands three seconds into the
    # round, before the retry's own, so the retry asks after it and does not count it.
    github = GitHub(
        [_run(3, event="workflow_dispatch"), _run(1, OLDER)],
        {3: [_job(SHADOW, 3)], 1: [_job(VM, 1, waited=True)]},
    )
    github.runs[0]["created_at"] = _stamp(OPEN + timedelta(seconds=3))
    github.tick = 2
    github.stuck = True
    code, said = _main(github)
    assert code == 1 and len(github.posts) == 1
    assert said.splitlines()[-1] == "::error::GitHub showed no run of the start within 120 seconds"


def test_a_dispatch_made_half_an_hour_earlier_does_not_pass_for_the_new_one() -> None:
    made = _stamp(OPEN - timedelta(minutes=30))
    older = {**_run(3, event="workflow_dispatch"), "created_at": made}
    github = GitHub(
        [_run(2), older, _run(1, OLDER)],
        {2: [_job(SHADOW, 2)], 3: [_job(SHADOW, 3)], 1: [_job(VM, 1, waited=True)]},
    )
    github.stuck = True
    code, said = _main(github)
    assert code == 1 and len(github.posts) == 1
    assert said.splitlines()[-1] == "::error::GitHub showed no run of the start within 120 seconds"


def test_a_deploy_behind_a_push_s_shadow_apply_that_waited_is_left_alone() -> None:
    # The push's shadow apply ended at its wait with success, and the timers shut the window,
    # so nothing re-runs the deploy while the apply waits.
    github = _published()
    github.jobs[1][0] = {**_job(SHADOW, 1, waited=True), "completed_at": "2026-12-09T01:30:00Z"}
    github.now = IN_SESSION
    assert retry.follow_deploy(github, REPO, github.runs, io.StringIO(), github.sleep) == 0
    assert github.posts == []


def test_a_deploy_that_failed_the_same_second_the_apply_passed_is_left_alone() -> None:
    github = _published(ended="2026-12-09T01:30:00Z")
    assert _main(github) == (0, "no apply waits for the window between sessions\n")
    assert github.posts == []


def test_a_read_of_github_that_hangs_fails_the_run() -> None:
    def hangs(command: list[str]) -> subprocess.CompletedProcess:
        raise subprocess.TimeoutExpired(command, retry.READS)

    out = io.StringIO()
    code = retry.main(
        [REPO], call=hangs, clock=lambda: OPEN, elapsed=lambda: 0.0, sleep=lambda s: None, out=out
    )
    assert code == 1
    assert out.getvalue().splitlines()[-1] == (
        f"::error::gh api repos/{REPO}/actions/workflows/infra.yml/runs took longer than "
        f"{retry.READS} seconds"
    )


def test_a_completed_run_s_jobs_are_read_at_most_once_a_run_while_the_window_is_shut() -> None:
    # Paper's VM job last ran in run 1, so each time round looks through every run to find it.
    # Over the 7 hours 20 minutes until the window opens, each run's jobs are read once.
    runs = [_run(ran, OLDER) for ran in range(20, 1, -1)] + [_run(1)]
    skipped = {"name": VM, "conclusion": "skipped", "steps": []}
    jobs = {ran: [_job(SHADOW, ran), _job(PAPER, ran), skipped] for ran in range(2, 21)}
    jobs[1] = [_job(VM, 1, waited=True)]
    github = GitHub(runs, jobs, head=OLDER, now=WAITED_AT)
    _chain(github)
    # Two runs of the retry cover the wait, since the first hands over. The newest push run is
    # read once more, when the shadow apply's deploy is followed after the start.
    read = {ran: count for ran, count in github.reads.items() if ran < 1000}
    assert len(read) == 20 and read.pop(20) <= 3 and max(read.values()) <= 2


def test_each_call_to_github_is_given_its_time_limit(monkeypatch) -> None:
    given = {}

    def run(command, **options):
        given.update(options)
        return subprocess.CompletedProcess(command, 0, "{}", "")

    monkeypatch.setattr(retry.subprocess, "run", run)
    retry._call(["gh", "api", "x"])
    assert given["timeout"] == retry.READS


def test_a_person_s_dispatch_without_paper_s_vm_leaves_its_wait_to_the_retry() -> None:
    # A person dispatched with paper_vm=false after paper's VM job waited, as infra.yml's
    # refusal tells them to, so that run skipped it. The retry dispatches with paper_vm=true.
    skipped = {"name": VM, "conclusion": "skipped", "steps": []}
    github = GitHub(
        [_run(2, event="workflow_dispatch"), _run(1, OLDER)],
        {2: [_job(SHADOW, 2), _job(PAPER, 2), skipped],
         1: [_job(VM, 1, waited=True)]},
    )  # fmt: skip
    code, said = _main(github)
    assert code == 0 and "::error::" not in said and len(github.posts) == 1
    assert github.posts[0][-1] == "inputs[paper_vm]=true"


def test_a_second_wait_in_a_push_s_run_is_started_after_the_first_is_re_run() -> None:
    # Shadow and paper waited in push run 1, on the session records, at 01:00, while the
    # timers count the window open. Re-running shadow makes a new attempt of the whole run,
    # but paper's job was carried into it unrun, so it is still a first wait.
    checked = datetime(2026, 12, 9, 1, 0, tzinfo=UTC)
    waits = [_job(name, 1, waited=True, checked=checked) for name in (SHADOW, PAPER)]
    github = GitHub([_run(1)], {1: waits})
    code, said = _main(github)
    assert code == 0 and "::error::" not in said
    assert [name for _, name in github.applied] == [SHADOW, PAPER]


def test_a_job_refused_stops_no_re_run_of_another() -> None:
    # Shadow's re-run waited again at 02:30 while the timers count the window open, so it is
    # refused. Paper's first wait sits in the same run, main's head, and is re-run alone. The
    # run then fails, since shadow's job is left waiting.
    checked = datetime(2026, 12, 9, 2, 30, tzinfo=UTC)
    shadow, paper = _job(SHADOW, 1, waited=True, checked=checked), _job(PAPER, 1, waited=True)
    github = GitHub([_run(1, attempt=2)], {1: [shadow, paper]}, now=OPEN + timedelta(hours=1))
    github.first[1] = [{**shadow, "started_at": _stamp(MADE)}, paper]
    code, said = _main(github)
    assert code == 1 and [name for _, name in github.applied] == [PAPER]
    assert said.splitlines()[-1].startswith("::error::run 1's tofu apply (shadow) job waited again")


def test_a_job_cancelled_after_it_began_ends_the_search_for_an_older_wait() -> None:
    # Shadow's apply began in the newer run and was cancelled, so it ran there, and the older
    # run's wait no longer stands.
    began = {**_job(SHADOW, 2), "conclusion": "cancelled"}
    github = GitHub([_run(2), _run(1, OLDER)], {2: [began], 1: [_job(SHADOW, 1, waited=True)]})
    code, said = _main(github)
    assert github.posts == [] and "no apply waits for the window between sessions" in said


def test_a_job_that_failed_before_any_step_ends_the_search_for_an_older_wait() -> None:
    failed = {"name": SHADOW, "conclusion": "failure", "steps": []}
    github = GitHub([_run(2), _run(1, OLDER)], {2: [failed], 1: [_job(SHADOW, 1, waited=True)]})
    code, said = _main(github)
    assert github.posts == [] and "no apply waits for the window between sessions" in said


def test_a_wait_in_main_s_head_s_run_is_re_run_whatever_a_newer_run_s_checks_say() -> None:
    # A dispatch on the same head failed its checks and skipped every apply. The push's own
    # run holds shadow's wait, which a re-run starts, so the gate is not asked.
    failed = {"name": "tofu validate and test (shadow)", "conclusion": "failure", "steps": []}
    skipped = [{"name": name, "conclusion": "skipped", "steps": []} for name in (SHADOW, PAPER, VM)]
    github = GitHub(
        [_run(2, event="workflow_dispatch"), _run(1)],
        {2: [*skipped, failed], 1: [_job(SHADOW, 1, waited=True), _job(PAPER, 1), _job(VM, 1)]},
    )
    code, said = _main(github)
    assert code == 0 and [name for _, name in github.applied] == [SHADOW]


def test_a_job_is_matched_by_its_own_name_in_the_first_attempt() -> None:
    # Shadow was re-run, so its time differs from the first attempt's. Paper was carried
    # unrun with its first time, so its wait is a push's first and is started, though its
    # check ran while the timers count the window open.
    paper = _job(PAPER, 1, waited=True, checked=datetime(2026, 12, 9, 2, 30, tzinfo=UTC))
    shadow = _job(SHADOW, 1, checked=datetime(2026, 12, 9, 2, 40, tzinfo=UTC))
    github = GitHub([_run(1, attempt=2)], {1: [shadow, paper]}, now=OPEN + timedelta(hours=1))
    github.first[1] = [{**shadow, "started_at": _stamp(MADE)}, dict(paper)]
    _main(github)
    assert [name for _, name in github.applied][:1] == [PAPER]


def test_a_run_s_first_attempt_is_read_once() -> None:
    checked = datetime(2026, 12, 9, 1, 0, tzinfo=UTC)
    waits = [_job(name, 1, waited=True, checked=checked) for name in (SHADOW, PAPER)]
    github = GitHub([_run(1)], {1: waits})
    github.outcome[SHADOW] = github.outcome[PAPER] = "waits"
    _chain(github)
    assert github.first_reads == {1: 1}


@pytest.mark.parametrize(
    ("job", "dispatched"),
    [
        ({"name": "tofu validate and test (shadow)", "conclusion": "failure"}, False),
        ({"name": "tofu apply (test)", "conclusion": "failure"}, True),
    ],
)
def test_the_gate_reads_every_check_and_only_the_checks(job, dispatched) -> None:
    # A failed check skips every apply. A failed apply ran beside shadow's and paper's.
    vm = {"name": VM, "conclusion": "skipped", "steps": []}
    applies = (
        [_job(SHADOW, 2), _job(PAPER, 2)]
        if dispatched
        else [{"name": name, "conclusion": "skipped", "steps": []} for name in (SHADOW, PAPER)]
    )
    github = GitHub(
        [_run(2), _run(1, OLDER)],
        {2: [*applies, vm, {**job, "steps": []}], 1: [_job(VM, 1, waited=True)]},
    )
    code, _ = _main(github)
    assert (code, bool(github.posts)) == ((0, True) if dispatched else (1, False))


def test_both_refused_applies_are_named() -> None:
    checked = datetime(2026, 12, 9, 2, 30, tzinfo=UTC)
    refused = [_job(name, 2, waited=True, checked=checked) for name in (SHADOW, PAPER)]
    skipped = {"name": VM, "conclusion": "skipped", "steps": []}
    github = GitHub(
        [_run(2, attempt=2), _run(1, OLDER)],
        {2: [*refused, skipped], 1: [_job(VM, 1, waited=True)]},
        now=OPEN + timedelta(hours=1),
    )
    code, said = _main(github)
    assert code == 1 and said.splitlines()[-1] == (
        "::error::a dispatch of infra.yml would start tofu apply (paper) and tofu apply "
        "(shadow) again, so nothing is dispatched"
    )


def test_a_turned_off_run_with_only_a_refused_job_left_fails() -> None:
    paper = _job(PAPER, 1, waited=True, checked=datetime(2026, 12, 9, 2, 30, tzinfo=UTC))
    github = GitHub([_run(1, attempt=2)], {1: [paper]}, now=OPEN + timedelta(hours=1))
    github.state = "disabled_manually"
    code, said = _main(github)
    assert code == 1 and github.applied == []
    assert said.splitlines()[-1].startswith("::error::run 1's tofu apply (paper) job waited again")


def test_a_turned_off_run_whose_dispatch_a_refusal_blocks_fails() -> None:
    # Shadow's re-run is refused, and paper's VM job waits in an older run, which only a
    # dispatch could start. The refusal blocks it, so the run fails though turned off.
    shadow = _job(SHADOW, 2, waited=True, checked=datetime(2026, 12, 9, 2, 30, tzinfo=UTC))
    skipped = {"name": VM, "conclusion": "skipped", "steps": []}
    github = GitHub(
        [_run(2, attempt=2), _run(1, OLDER)],
        {2: [shadow, _job(PAPER, 2), skipped], 1: [_job(VM, 1, waited=True)]},
        head=NEWER, now=OPEN + timedelta(hours=1),
    )  # fmt: skip
    github.state = "disabled_manually"
    code, said = _main(github)
    assert code == 1 and github.applied == []
    assert said.splitlines()[-1].startswith("::error::a dispatch of infra.yml would start")


def test_a_turned_off_run_whose_dispatch_a_failed_check_blocks_fails() -> None:
    failed = {"name": "tofu fmt", "conclusion": "failure", "steps": []}
    skipped = [{"name": name, "conclusion": "skipped", "steps": []} for name in (SHADOW, PAPER, VM)]
    github = GitHub(
        [_run(2), _run(1, OLDER)], {2: [*skipped, failed], 1: [_job(VM, 1, waited=True)]}
    )
    github.state = "disabled_manually"
    code, said = _main(github)
    assert code == 1 and github.applied == []
    assert "failed its tofu fmt or a tofu validate job" in said.splitlines()[-1]


def test_a_turned_off_run_with_another_job_to_start_passes_and_prints_the_refusal() -> None:
    checked = datetime(2026, 12, 9, 2, 30, tzinfo=UTC)
    shadow, paper = _job(SHADOW, 1, waited=True, checked=checked), _job(PAPER, 1, waited=True)
    github = GitHub([_run(1, attempt=2)], {1: [shadow, paper]}, now=OPEN + timedelta(hours=1))
    github.first[1] = [{**shadow, "started_at": _stamp(MADE)}, paper]
    github.state = "disabled_manually"
    code, said = _main(github)
    assert code == 0 and github.applied == []
    assert "::error::run 1's tofu apply (shadow) job waited again" in said


def test_a_failed_check_on_main_s_head_fails_the_run_while_the_window_is_shut() -> None:
    failed = {"name": "tofu fmt", "conclusion": "failure", "steps": []}
    skipped = [{"name": name, "conclusion": "skipped", "steps": []} for name in (SHADOW, PAPER, VM)]
    github = GitHub(
        [_run(2), _run(1, OLDER)],
        {2: [*skipped, failed], 1: [_job(VM, 1, waited=True)]},
        now=IN_SESSION,
    )
    code, said = _main(github)
    assert code == 1 and github.posts == []
    assert "failed its tofu fmt or a tofu validate job" in said.splitlines()[-1]


def test_a_refused_apply_fails_the_run_while_the_window_is_shut() -> None:
    # Shadow's dispatched wait came while the timers counted the window open, and paper's VM
    # job waits in an older run. Nothing can start, so the first run fails at once.
    shadow = _job(SHADOW, 2, waited=True, checked=datetime(2026, 12, 9, 1, 0, tzinfo=UTC))
    skipped = {"name": VM, "conclusion": "skipped", "steps": []}
    github = GitHub(
        [_run(2, event="workflow_dispatch"), _run(1, OLDER)],
        {2: [shadow, _job(PAPER, 2), skipped], 1: [_job(VM, 1, waited=True)]},
        now=IN_SESSION,
    )
    code, said = _main(github)
    assert code == 1 and github.applied == []
    assert said.splitlines()[-1].startswith("::error::a dispatch of infra.yml would start")


def test_a_refused_shadow_or_paper_apply_stops_every_dispatch() -> None:
    # Paper's re-run waited again at 02:30, so it is refused. Paper's VM job waited in an
    # older run, but a dispatch for it would start paper's apply too, so none is sent.
    paper = _job(PAPER, 2, waited=True, checked=datetime(2026, 12, 9, 2, 30, tzinfo=UTC))
    skipped = {"name": VM, "conclusion": "skipped", "steps": []}
    github = GitHub(
        [_run(2, attempt=2), _run(1, OLDER)],
        {2: [_job(SHADOW, 2), paper, skipped], 1: [_job(VM, 1, waited=True)]},
        now=OPEN + timedelta(hours=1),
    )
    code, said = _main(github)
    assert code == 1 and github.posts == []
    assert said.splitlines()[-1] == (
        "::error::a dispatch of infra.yml would start tofu apply (paper) again, so nothing is "
        "dispatched"
    )


def test_a_refused_vm_job_lets_a_dispatch_that_leaves_it_out_go_ahead() -> None:
    # Paper's VM re-run waited again, so it is refused, and shadow's wait in an older run is
    # dispatched without it. main's head has no infra.yml run.
    vm = _job(VM, 2, waited=True, checked=datetime(2026, 12, 9, 2, 30, tzinfo=UTC))
    skipped = {"name": SHADOW, "conclusion": "skipped", "steps": []}
    github = GitHub(
        [_run(2, attempt=2), _run(1, OLDER)],
        {2: [skipped, _job(PAPER, 2), vm], 1: [_job(SHADOW, 1, waited=True)]},
        head=NEWER, now=OPEN + timedelta(hours=1),
    )  # fmt: skip
    code, said = _main(github)
    assert code == 1 and [name for _, name in github.applied] == ["dispatch"]
    assert github.posts[0][-1] == "inputs[paper_vm]=false"


def test_two_waits_in_one_run_whose_records_disagree_each_start_once() -> None:
    # Shadow and paper waited in push run 1 on records that disagree with the timers, and
    # each start waits again. A re-run of one carries the other into the new attempt unrun,
    # so the retry reads each job's first attempt to know which it has started.
    checked = datetime(2026, 12, 9, 1, 0, tzinfo=UTC)
    waits = [_job(name, 1, waited=True, checked=checked) for name in (SHADOW, PAPER)]
    github = GitHub([_run(1)], {1: waits})
    github.outcome[SHADOW] = github.outcome[PAPER] = "waits"
    codes, said = _chain(github)
    assert codes[-1] == 1 and [name for _, name in github.applied] == [SHADOW, PAPER]


def test_a_cancelled_run_on_main_s_head_still_lets_the_dispatch_go() -> None:
    # GitHub records every job of a cancelled run as cancelled with no steps, as run
    # 49445900199 shows, so an older run's wait still stands.
    idle = [
        {"name": name, "conclusion": "cancelled", "steps": []}
        for name in (SHADOW, PAPER, VM, "tofu fmt")
    ]
    github = GitHub([_run(2), _run(1, OLDER)], {2: idle, 1: [_job(VM, 1, waited=True)]})
    assert _main(github)[0] == 0 and [name for _, name in github.applied] == ["dispatch"]


def test_the_runs_are_read_newest_first_whatever_order_github_lists_them_in() -> None:
    def verdict(order) -> tuple[int, list]:
        github = GitHub(
            order([_run(2), _run(1, OLDER)]),
            {2: [_job(SHADOW, 2, waited=True)], 1: [_job(SHADOW, 1)]},
        )
        return _main(github)[0], [name for _, name in github.applied]

    assert verdict(list) == verdict(lambda runs: runs[::-1]) == (0, [SHADOW])


def test_the_runs_are_ordered_by_when_github_made_them_then_by_id() -> None:
    # Run 1 was made after run 2, so its wait is shadow's newest, and is dispatched for. Two
    # runs made in the same second go by id, so run 2's apply is shadow's newest, though
    # GitHub lists run 1 first.
    def applied(made: dict) -> list:
        runs = [_run(1, OLDER), _run(2)]
        for run in runs:
            run["created_at"] = made[run["id"]]
        github = GitHub(runs, {2: [_job(SHADOW, 2)], 1: [_job(SHADOW, 1, waited=True)]})
        _main(github)
        return [name for _, name in github.applied]

    assert applied({1: _stamp(MADE + timedelta(hours=1)), 2: _stamp(MADE)}) == ["dispatch"]
    assert applied({1: _stamp(MADE), 2: _stamp(MADE)}) == []


def test_a_head_with_no_run_is_not_judged_by_an_older_run_s_checks() -> None:
    failed = {"name": "tofu fmt", "conclusion": "failure", "steps": []}
    skipped = [{"name": name, "conclusion": "skipped", "steps": []} for name in (SHADOW, PAPER, VM)]
    github = GitHub(
        [_run(2), _run(1, OLDER)],
        {2: [*skipped, failed], 1: [_job(VM, 1, waited=True)]},
        head=NEWER,
    )
    code, said = _main(github)
    assert code == 0 and [name for _, name in github.applied] == ["dispatch"]
    assert "::error::" not in said


@pytest.mark.parametrize("first", [None, "missing time"])
def test_a_re_run_job_that_cannot_be_matched_to_its_first_attempt_is_judged(first) -> None:
    # A job missing from the first attempt, or naming no time it began, counts as re-run.
    paper = _job(PAPER, 1, waited=True, checked=datetime(2026, 12, 9, 2, 30, tzinfo=UTC))
    github = GitHub([_run(1, attempt=2)], {1: [paper]}, now=OPEN + timedelta(hours=1))
    if first is None:
        github.first[1] = []
    else:
        del paper["started_at"]
        github.first[1] = [dict(paper)]
    code, said = _main(github)
    assert code == 1 and github.applied == []
    assert said.splitlines()[-1].startswith("::error::run 1's tofu apply (paper) job waited again")


def test_a_run_s_jobs_are_kept_only_once_it_has_completed_and_names_its_attempt() -> None:
    github = GitHub([], {1: [_job(SHADOW, 1)]})
    call = github
    for run in (_run(1, status="in_progress"), {**_run(1), "run_attempt": None}):
        kept: dict = {}
        retry.jobs_of(call, "l3a0/ithildin-runtime", run, kept)
        retry.jobs_of(call, "l3a0/ithildin-runtime", run, kept)
        assert kept == {}
    kept = {}
    retry.jobs_of(call, "l3a0/ithildin-runtime", _run(1), kept)
    assert kept == {(1, 1): github.jobs[1]}
