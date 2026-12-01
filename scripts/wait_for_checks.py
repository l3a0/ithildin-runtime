"""Wait until a commit's named checks all pass, and fail as soon as one does not.

publish.yml's `checks` job runs this before the image is pushed, because a workflow cannot
wait on another workflow's jobs, and ci.yml's suite runs beside publish.yml on the same
push. So the image of a commit whose `test`, `replication`, `slow-data` or `docs` check
failed is never pushed or attested. The ruleset does not require a pull request to be
current with `main` before it merges, so a commit on `main` can be one no check ran on
until this push.

It reads the commit's check runs through `gh api`, GitHub's latest run of each name, every
30 seconds. It exits 0 once every named check has completed with `success`, and 1 once any
has completed with anything else, naming it. The job's own time limit ends a wait for a
check that never starts.

Usage: `python3 scripts/wait_for_checks.py <owner/repo> <commit> <check name>...`
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Iterable, Mapping

POLL_SECONDS = 30


def verdict(runs: Iterable[Mapping], required: Iterable[str]) -> tuple[str, list[str]]:
    """`("pass", [])`, `("wait", names)` or `("fail", lines)` for these check runs.

    Where GitHub returns several runs of one name, as after a re-run, the one it started
    last counts.
    """
    latest: dict[str, Mapping] = {}
    for run in runs:
        name = run["name"]
        started = run.get("started_at") or ""
        if name not in latest or started > (latest[name].get("started_at") or ""):
            latest[name] = run
    failed, waiting = [], []
    for name in required:
        run = latest.get(name)
        if run is None or run["status"] != "completed":
            waiting.append(name)
        elif run["conclusion"] != "success":
            failed.append(f"{name} concluded {run['conclusion']}: {run.get('html_url', '')}")
    if failed:
        return "fail", failed
    if waiting:
        return "wait", waiting
    return "pass", []


def _runs(repo: str, commit: str) -> list[Mapping]:
    out = subprocess.run(
        ["gh", "api", "--paginate", f"repos/{repo}/commits/{commit}/check-runs?per_page=100"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    # --paginate prints one object per page, back to back.
    decoder, at, runs = json.JSONDecoder(), 0, []
    while at < len(out):
        page, at = decoder.raw_decode(out, at)
        runs.extend(page["check_runs"])
        while at < len(out) and out[at].isspace():
            at += 1
    return runs


def main(argv: list[str]) -> int:
    repo, commit, *required = argv
    if not required:
        print("::error::No check was named to wait for.")
        return 1
    while True:
        state, names = verdict(_runs(repo, commit), required)
        if state == "pass":
            print(f"Every check passed on {commit}: {', '.join(required)}")
            return 0
        if state == "fail":
            for line in names:
                print(f"::error::{line}. The image of this commit is not published.")
            return 1
        print(f"Waiting for {', '.join(names)}")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
