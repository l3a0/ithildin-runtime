"""Run again, in the window between sessions, an apply that waited for the window.

An apply job of `.github/workflows/infra.yml` that infra/ci/apply_window.py finds outside the
window, on what it read, changes nothing, runs its `Wait for the next window` step and
passes. `.github/workflows/apply-retry.yml` runs this every hour, so the job runs again
from its first step in the next window, with no person starting it, as
docs/architecture/07-deployment.md's "What a refused apply does" says. Each run does four
things, and stops at the first that leaves nothing to do.

1. **No `Infra` run is unfinished.** It reads the newest `RUNS_READ` push and dispatch runs of
   infra.yml on `main`. While any has not finished, such as one whose paper VM job waits for
   the owner's approval, it starts nothing, because the apply jobs take turns in their
   concurrency groups and that run may yet apply.
2. **A job waits for the window.** For each apply job that checks the window, it takes the
   newest of those runs where the job ran, and the job waits where it ran its
   `Wait for the next window` step in that run's latest attempt.
3. **The window is open by the host's timers.** It asks infra/ci/apply_window.py's own rule
   whether the window is open now on each waiting job's environment, with no session record
   read, so a weekday counts as in session from the start timer's firing until half an hour
   past the stop timer's. This job holds no AWS credential, and the apply's own checks still
   read the session records before it changes anything.
4. **It starts one run.** Where every waiting job sits in one run whose commit is `main`'s
   head, it re-runs the first of them, alone, in that run, so the push's own run is the one
   that passes, which scripts/deploy_shadow.py and scripts/promote_paper.py read. The next
   hour re-runs the next. Otherwise it dispatches a run of infra.yml from `main`, which
   applies `main`'s head and so carries every earlier change, with `paper_vm` set only where
   paper's VM job waits, so a run that only shadow's or paper's apply needs asks the owner
   for no approval. Paper's VM job of either waits for the owner's approval in `paper-vm` as
   every run of it does.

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
# The apply jobs that check the window, in the order a run re-runs them, each with the
# environment whose window it checks.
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


def main(
    argv: Sequence[str],
    *,
    call: Call = _call,
    now: datetime | None = None,
    root: Path = ROOT,
    out=sys.stdout,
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
            return 0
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
        head = _api(call, f"repos/{repo}/git/ref/heads/main")
        head = head.get("object", {}).get("sha") if isinstance(head, Mapping) else None
        if not isinstance(head, str) or not head:
            raise Failed("GitHub named no head of main")
        held = {run["id"] for run, _ in found.values()}
        first, (run, job) = next(iter(found.items()))
        if len(held) == 1 and run.get("head_sha") == head:
            _api(call, "--method", "POST", f"repos/{repo}/actions/jobs/{job['id']}/rerun")
            print(f"re-ran run {run['id']}'s {first} job, whose commit is main's head", file=out)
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
        return 0
    except Failed as error:
        print(f"::error::{error}", file=out)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
