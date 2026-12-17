"""Run again, in the window between sessions, an apply that waited for the window.

An apply job of `.github/workflows/infra.yml` that infra/ci/apply_window.py finds outside the
window, on what it read, changes nothing, runs its `Wait for the next window` step and
passes. `.github/workflows/apply-retry.yml` runs this every hour, so the job runs again
from its first step in the next window, with no person starting it, as
docs/architecture/07-deployment.md's "What a refused apply does" says. Each run does four
things, and stops at the first that leaves nothing to do.

1. **No `Infra` run is unfinished.** It reads the newest `RUNS_READ` push and dispatch runs of
   infra.yml on `main`. While any has not finished, such as one still applying, it starts
   nothing, because the apply jobs take turns in their concurrency groups and that run may
   yet apply.
2. **A job waits for the window.** For each apply job that checks the window, it takes the
   newest of those runs where the job ran, and the job waits where it ran its
   `Wait for the next window` step in that run's latest attempt.
3. **The window is open by the host's timers.** It asks infra/ci/apply_window.py's own rule
   whether the window is open now on each waiting job's environment, with no session record
   read, so a weekday counts as in session from the start timer's firing until half an hour
   past the stop timer's. This job holds no AWS credential, and the apply's own checks still
   read the session records before it changes anything.
4. **It starts one run.** Where a waiting job sits in the run whose commit is `main`'s head,
   it re-runs the first of them, alone, in that run, so the push's own run is the one
   that passes, which scripts/deploy_shadow.py and scripts/promote_paper.py read. The next
   hour re-runs the next. Otherwise it dispatches a run of infra.yml from `main`, which
   applies `main`'s head and so carries every earlier change, with `paper_vm` set only where
   paper's VM job waits, so a run that only shadow's or paper's apply needs leaves paper's VM
   alone. Where any job waits in `main`'s head's run, that one goes first, and a wait in an
   older run is dispatched for in a later hour.

Where no job waits, it re-runs the shadow deploy of `main`'s head once, if publish.yml's
`deploy` job failed before the push's shadow apply last passed, because scripts/deploy_shadow.py
refuses while that apply waits and nothing else starts it again. After every start it waits up
to `SETTLE` seconds until GitHub shows the run it started, so the next hour's run finds it
busy rather than starting a second.

A read of GitHub that fails, a timer it cannot read, or a start GitHub refuses exits 1, so the
job fails and GitHub tells the owner. Standard library only, so the workflow runs it with the
runner's own `python3`.

Usage: `python3 infra/ci/apply_retry.py <owner/repo>`, from the repository's root, with a
token that may re-run and dispatch workflows in `GH_TOKEN`.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import apply_window  # noqa: E402
import wait_for_checks  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = "infra.yml"
# The apply jobs that can have waited for the window, in the order a run re-runs them, each
# with its environment. Only paper's VM job checks the window now. The other two stay so a
# wait from before their check was removed still runs again.
JOBS: Mapping[str, str] = {
    "tofu apply (shadow)": "shadow",
    "tofu apply (paper)": "paper",
    "tofu apply (paper VM)": "paper",
}
PAPER_VM = "tofu apply (paper VM)"
# How many of infra.yml's newest runs on main it reads. A job that last ran further back than
# this waits for nothing it can find.
RUNS_READ = 50
EVENTS = ("push", "workflow_dispatch")
# The workflow and job that deploy a push's image to shadow, once its shadow apply passed.
PUBLISH = "publish.yml"
DEPLOY_JOB = "deploy"
SHADOW = "tofu apply (shadow)"
# How long, in seconds, it waits after a start for GitHub to show the run unfinished, and how
# often it looks, so the next hour's run, which reads the runs first, finds it busy.
SETTLE = 120
SETTLE_EVERY = 10

Call = Callable[[list[str]], subprocess.CompletedProcess]


class Failed(Exception):
    """A read or a start that did not work, in words safe for the public log."""


def _call(command: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(command, capture_output=True, text=True, check=False)


def _api(call: Call, *args: str) -> Any:
    done = call(["gh", "api", *args])
    if done.returncode != 0:
        raise Failed(f"gh api {args[-1].split('?')[0]} failed with exit code {done.returncode}")
    try:
        return json.loads(done.stdout or "null")
    except json.JSONDecodeError as error:
        raise Failed(f"gh api {args[-1].split('?')[0]} answered with what is not JSON") from error


class Empty:
    """A store that holds no session record, so only the host's timers say what is open."""

    def exists(self, key: str) -> bool:
        return False

    def read(self, key: str) -> bytes:
        raise apply_window.Unreadable(f"no store is read here, so {key} is not")


def shut(environment: str, now: datetime, root: Path = ROOT) -> tuple[list[str], list[str]]:
    """Each reason the window is shut by the timers alone, and which of them are faults."""
    _, deployments = apply_window.ENVIRONMENTS[environment]
    faults: list[str] = []
    reasons = apply_window.outside(
        Empty(),
        lambda: apply_window.Clock(
            start=apply_window.timer(environment, "start", root),
            stop=apply_window.timer(environment, "stop", root),
            sessions=apply_window.core_sessions(root).load_sessions(),
        ),
        deployments,
        now,
        apply_window.BOUND,
        faults=faults,
    )
    return reasons, faults


def runs(call: Call, repo: str) -> list[Mapping]:
    """infra.yml's newest push and dispatch runs on main, newest first."""
    found = _api(
        call, f"repos/{repo}/actions/workflows/{WORKFLOW}/runs?branch=main&per_page={RUNS_READ}"
    )
    listed = found.get("workflow_runs") if isinstance(found, Mapping) else None
    if not isinstance(listed, list):
        raise Failed(f"GitHub's answer holds no list of {WORKFLOW}'s runs")
    # GitHub ignores a filter it does not know, so each run is checked itself.
    return [
        run
        for run in listed
        if isinstance(run, Mapping)
        and run.get("event") in EVENTS
        and run.get("head_branch") == "main"
        and run.get("path") == f".github/workflows/{WORKFLOW}"
    ]


def jobs(call: Call, repo: str, run: Mapping) -> list[Mapping]:
    """The jobs of a run's latest attempt."""
    found = _api(call, f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100")
    listed = found.get("jobs") if isinstance(found, Mapping) else None
    if not isinstance(listed, list):
        raise Failed(f"GitHub's list of run {run['id']}'s jobs cannot be read")
    return [job for job in listed if isinstance(job, Mapping)]


def waiting(call: Call, repo: str, newest: Sequence[Mapping]) -> dict[str, tuple[Mapping, Mapping]]:
    """Each apply job that waits for the window, with the run and the job that waited."""
    read: dict[Any, list[Mapping]] = {}
    found = {}
    for name in JOBS:
        for run in newest:
            if run["id"] not in read:
                read[run["id"]] = jobs(call, repo, run)
            job = next((j for j in read[run["id"]] if j.get("name") == name), None)
            if job is None or job.get("conclusion") == "skipped":
                continue
            if wait_for_checks.deferred(job):
                found[name] = (run, job)
            break
    return found


def main_head(call: Call, repo: str) -> str:
    head = _api(call, f"repos/{repo}/git/ref/heads/main")
    head = head.get("object", {}).get("sha") if isinstance(head, Mapping) else None
    if not isinstance(head, str) or not head:
        raise Failed("GitHub named no head of main")
    return head


def unfinished(call: Call, repo: str, run_id: Any) -> bool:
    found = _api(call, f"repos/{repo}/actions/runs/{run_id}")
    if not isinstance(found, Mapping):
        raise Failed(f"GitHub's answer on run {run_id} cannot be read")
    return found.get("status") != "completed"


def dispatched(call: Call, repo: str, asked: datetime) -> bool:
    """Whether GitHub lists a dispatch run of infra.yml on main created since `asked`."""
    since = asked.timestamp() - 5
    for run in runs(call, repo):
        made = run.get("created_at")
        if run.get("event") == "workflow_dispatch" and isinstance(made, str):
            if datetime.fromisoformat(made.replace("Z", "+00:00")).timestamp() >= since:
                return True
    return False


def settle(
    call: Call, repo: str, shown: Callable[[], bool], sleep: Callable[[float], None]
) -> None:
    """Wait until GitHub shows the run a start made, so the next run of this finds it busy."""
    for _ in range(SETTLE // SETTLE_EVERY):
        if shown():
            return
        sleep(SETTLE_EVERY)
    if not shown():
        raise Failed(f"GitHub showed no run of the start within {SETTLE} seconds")


def follow_deploy(
    call: Call, repo: str, newest: Sequence[Mapping], out, sleep: Callable[[float], None]
) -> int:
    """Re-run the shadow deploy of main's head that failed before its shadow apply passed.

    publish.yml's `deploy` job refuses where the push's shadow apply waited for the window, so
    once a re-run of that apply has passed, the deploy runs again once. Nothing checks that
    the apply waited: a deploy that failed for another reason before the apply passed also
    runs once more, and deploy_shadow.py makes every check again. A deploy that ended after
    the apply passed stays.
    """
    head = main_head(call, repo)
    infra_run = next(
        (r for r in newest if r.get("event") == "push" and r.get("head_sha") == head), None
    )
    if infra_run is None:
        return 0
    shadow = next((j for j in jobs(call, repo, infra_run) if j.get("name") == SHADOW), None)
    if shadow is None or shadow.get("conclusion") != "success" or wait_for_checks.deferred(shadow):
        return 0
    found = _api(call, f"repos/{repo}/actions/workflows/{PUBLISH}/runs?branch=main&per_page=20")
    listed = found.get("workflow_runs") if isinstance(found, Mapping) else None
    if not isinstance(listed, list):
        raise Failed(f"GitHub's answer holds no list of {PUBLISH}'s runs")
    published = next(
        (
            r
            for r in listed
            if isinstance(r, Mapping)
            and r.get("event") == "push"
            and r.get("head_branch") == "main"
            and r.get("head_sha") == head
            and r.get("path") == f".github/workflows/{PUBLISH}"
        ),
        None,
    )
    if published is None or published.get("status") != "completed":
        return 0
    deploy = next((j for j in jobs(call, repo, published) if j.get("name") == DEPLOY_JOB), None)
    if deploy is None or deploy.get("conclusion") != "failure":
        return 0
    if str(deploy.get("completed_at") or "") >= str(shadow.get("completed_at") or ""):
        return 0
    _api(call, "--method", "POST", f"repos/{repo}/actions/jobs/{deploy['id']}/rerun")
    print(
        f"re-ran run {published['id']}'s {DEPLOY_JOB} job, which failed before main's head's "
        "shadow apply passed",
        file=out,
    )
    settle(call, repo, lambda: unfinished(call, repo, published["id"]), sleep)
    return 0


def main(
    argv: Sequence[str],
    *,
    call: Call = _call,
    now: datetime | None = None,
    root: Path = ROOT,
    out=sys.stdout,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    (repo,) = argv
    now = now or datetime.now(UTC)
    try:
        newest = runs(call, repo)
        busy = [run for run in newest if run.get("status") != "completed"]
        if busy:
            print(
                f"run {busy[0]['id']} of {WORKFLOW} on main has not finished, so nothing runs "
                "again now",
                file=out,
            )
            return 0
        found = waiting(call, repo, newest)
        if not found:
            print("no apply waits for the window between sessions", file=out)
            return follow_deploy(call, repo, newest, out, sleep)
        for name, (run, _) in found.items():
            print(f"run {run['id']}'s {name} job waits for the window between sessions", file=out)
        for environment in sorted({JOBS[name] for name in found}):
            reasons, faults = shut(environment, now, root)
            if faults:
                for fault in faults:
                    print(f"::error::{fault}", file=out)
                return 1
            if reasons:
                print(
                    f"the window between sessions on {environment} is shut by the host's timers, "
                    "so nothing runs again now",
                    file=out,
                )
                for reason in reasons:
                    print(reason, file=out)
                return 0
        head = main_head(call, repo)
        in_head = [(name, pair) for name, pair in found.items() if pair[0].get("head_sha") == head]
        if in_head:
            first, (run, job) = in_head[0]
            _api(call, "--method", "POST", f"repos/{repo}/actions/jobs/{job['id']}/rerun")
            print(f"re-ran run {run['id']}'s {first} job, whose commit is main's head", file=out)
            settle(call, repo, lambda: unfinished(call, repo, run["id"]), sleep)
            return 0
        paper_vm = "true" if PAPER_VM in found else "false"
        _api(
            call,
            "--method",
            "POST",
            f"repos/{repo}/actions/workflows/{WORKFLOW}/dispatches",
            "-f",
            "ref=main",
            "-f",
            f"inputs[paper_vm]={paper_vm}",
        )
        print(f"dispatched {WORKFLOW} from main, with paper_vm={paper_vm}", file=out)
        settle(call, repo, lambda: dispatched(call, repo, now), sleep)
        return 0
    except Failed as error:
        print(f"::error::{error}", file=out)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
