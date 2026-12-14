"""Wait until a commit's own ci.yml jobs pass, and fail as soon as one does not.

publish.yml's `checks` job runs this before the image is pushed, because a workflow cannot
wait on another workflow's jobs, and ci.yml's suite runs beside publish.yml on the same
push. So the image of a commit whose `test`, `replication`, `slow-data` or `docs` job
failed is never pushed or attested. A merge through the admin role's bypass skips the
ruleset's ask that a pull request be current with `main`, and a merge needs that bypass
while the review rule asks for an approval the one shared login cannot give, so a commit
on `main` can be one no check ran on until this push.

It reads ci.yml's own run for the commit's push, and that run's jobs, through `gh api`,
every 30 seconds. It reads no check run by name alone, because any workflow that runs on
the commit, board.yml among them, could name a job `test` or `docs`. GitHub lists the
latest attempt's jobs, so a re-run of a failed job replaces it.

1. With no ci.yml run for the push yet, or a named job not yet finished, it waits.
2. Once every named job has concluded `success`, it exits 0.
3. Once any named job has concluded anything else, it exits 1, naming it. So does a job that
   concluded `success` at its `Wait for the next window` step, which an apply refused outside
   the window between sessions runs in place of its apply, because it applied nothing.
4. With two ci.yml runs for one push, or a run GitHub returned for another commit, event
   or workflow file, it exits 1, since it cannot tell which counts. It checks the run
   itself rather than trusting the query's filters, because GitHub ignores a filter it
   does not know.
5. A read that fails is printed as a warning and tried again, and five in a row exit 1.

The job's own time limit ends a wait for a job that never finishes. Its last "Waiting for"
line names the jobs it was waiting for.

Usage: `python3 scripts/wait_for_checks.py <owner/repo> <commit> <job name>...`

publish.yml's `deploy` job calls `wait` from scripts/deploy_shadow.py too, to wait for
infra.yml's `tofu apply (shadow)` job of the same push, with the same rules.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping

POLL_SECONDS = 30
FAILED_READS = 5
WORKFLOW = "ci.yml"
# The step an infra.yml apply job runs in place of its apply when infra/ci/apply_window.py
# finds it outside the window between sessions. The job concludes `success` and changes
# nothing, and infra/ci/apply_retry.py runs it again in the next window.
DEFERRED_STEP = "Wait for the next window"


class Unreadable(Exception):
    """A read of GitHub that failed, with what gh printed."""


def deferred(job: Mapping) -> bool:
    """Whether a finished job ran its `Wait for the next window` step, and so applied nothing."""
    steps = job.get("steps")
    return isinstance(steps, list) and any(
        isinstance(step, Mapping)
        and step.get("name") == DEFERRED_STEP
        and step.get("conclusion") == "success"
        for step in steps
    )


def verdict(jobs: Iterable[Mapping], required: Iterable[str]) -> tuple[str, list[str]]:
    """`("pass", [])`, `("wait", names)` or `("fail", lines)` for one run's jobs."""
    required = list(required)
    named: dict[str, Mapping] = {}
    for job in jobs:
        if job["name"] in named and job["name"] in required:
            return "fail", [f"the run lists two jobs named {job['name']}"]
        named[job["name"]] = job
    failed, waiting = [], []
    for name in required:
        job = named.get(name)
        if job is None or job["status"] != "completed":
            waiting.append(name)
        elif job["conclusion"] != "success":
            failed.append(f"{name} concluded {job['conclusion']}: {job.get('html_url', '')}")
        elif deferred(job):
            failed.append(
                f"{name} waits for the next window between sessions and applied nothing: "
                f"{job.get('html_url', '')}"
            )
    if failed:
        return "fail", failed
    if waiting:
        return "wait", waiting
    return "pass", []


def pages(text: str) -> list[Mapping]:
    """Each page `gh api --paginate` printed, one JSON value after another."""
    decoder, at, found = json.JSONDecoder(), 0, []
    while at < len(text):
        try:
            page, at = decoder.raw_decode(text, at)
        except json.JSONDecodeError as error:
            raise Unreadable(f"gh printed what is not JSON: {error}") from error
        found.append(page)
        while at < len(text) and text[at].isspace():
            at += 1
    return found


def _api(path: str) -> list[Mapping]:
    """Every page of a GitHub list, each page as gh prints it."""
    done = subprocess.run(
        ["gh", "api", "--paginate", path], check=False, capture_output=True, text=True
    )
    if done.returncode != 0:
        raise Unreadable(done.stderr.strip() or f"gh api exited {done.returncode}")
    return pages(done.stdout)


def ci_jobs(repo: str, commit: str, workflow: str = WORKFLOW) -> list[Mapping] | None:
    """The jobs of a workflow's run for the commit's push, or None while it has no run."""
    path = f"repos/{repo}/actions/workflows/{workflow}/runs?head_sha={commit}&event=push"
    runs = [run for page in _api(path) for run in page["workflow_runs"]]
    if not runs:
        return None
    if len(runs) > 1:
        raise ValueError(f"{len(runs)} {workflow} runs for one push of {commit}")
    (run,) = runs
    found = (run["head_sha"], run["event"], run["path"])
    if found != (commit, "push", f".github/workflows/{workflow}"):
        raise ValueError(f"GitHub returned a run of {found} for {workflow}'s push of {commit}")
    path = f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100"
    return [job for page in _api(path) for job in page["jobs"]]


def wait(
    repo: str,
    commit: str,
    required: list[str],
    read: Callable[[str, str], list[Mapping] | None],
    sleep: Callable[[float], None],
    workflow: str = WORKFLOW,
    refused: str = "The image of this commit is not published.",
) -> int:
    """0 once every named job of the workflow's run passed, 1 once one did not.

    `refused` ends each error line, saying what the failure stops.
    """
    if not required:
        print("::error::No job was named to wait for.")
        return 1
    failed_reads = 0
    while True:
        try:
            jobs = read(repo, commit)
        except Unreadable as error:
            failed_reads += 1
            if failed_reads >= FAILED_READS:
                print(f"::error::{FAILED_READS} reads of GitHub failed in a row: {error}")
                return 1
            print(f"::warning::A read of GitHub failed, trying again: {error}")
            sleep(POLL_SECONDS)
            continue
        except ValueError as error:
            print(f"::error::{error}. {refused}")
            return 1
        failed_reads = 0
        state, names = ("wait", [f"{workflow}'s run"]) if jobs is None else verdict(jobs, required)
        if state == "pass":
            print(f"Every named {workflow} job passed on {commit}: {', '.join(required)}")
            return 0
        if state == "fail":
            for line in names:
                print(f"::error::{workflow}: {line}. {refused}")
            return 1
        print(f"Waiting for {', '.join(names)}")
        sleep(POLL_SECONDS)


def main(
    argv: list[str],
    read: Callable[[str, str], list[Mapping] | None] = ci_jobs,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    repo, commit, *required = argv
    return wait(repo, commit, required, read, sleep)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
