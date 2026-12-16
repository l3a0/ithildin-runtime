"""Run again, in the window between sessions, every apply that waited for the window.

An apply job of `.github/workflows/infra.yml` that infra/ci/apply_window.py finds outside the
window, on what it read, changes nothing, runs its `Wait for the next window` step and
passes. `.github/workflows/apply-retry.yml` runs this when an `Infra` run on `main` finishes,
which the waiting run's own end does, as well as on a schedule and by hand. So the job runs
again from its first step in the next window, with no person starting it, as
docs/architecture/07-deployment.md's "What a refused apply does" says.

Every start runs the same loop. Each time round it reads everything again, the runs, the jobs
still waiting, `main`'s head and the host's timers, and acts on nothing it read before it last
waited. A completed run's jobs are the one exception, since they do not change until a re-run
makes a new attempt, so they are read once and kept under the run's attempt. It stops at
the first of these that leaves it nothing to do, and otherwise waits `CHECK_EVERY` seconds
and goes round again.

1. **No `Infra` run is unfinished.** It reads the newest `RUNS_READ` push and dispatch runs of
   infra.yml on `main`. While any has not finished, such as one still applying, it starts
   nothing and checks again, because the apply jobs take turns in their concurrency groups and
   that run may yet apply.
2. **A job waits for the window.** For each apply job that checks the window, it takes the
   newest of those runs where the job ran, a job skipped or cancelled before it began counting
   as not run, and the job waits where it ran its
   `Wait for the next window` step in that run's latest attempt. Where none waits, it re-runs
   shadow's deploy as the paragraph below says, and ends.
3. **No job is started again after a start that came to nothing.** It reads this from
   GitHub's records alone, so every run of this, and a run after a hand-over, reads the same.
   A wait that a re-run or a dispatch made, by this retry or by a person, whose deciding
   window check ran while the host's timers count the window open, is refused, because the
   session records and the timers disagree and a start would only wait again. A job counts as
   re-run where the time it began differs from its run's first attempt's, since a re-run of
   one job carries the others into every later attempt unrun, with the time each began. The
   deciding check is the last of the job's two window checks that ran. A refused job stops no
   re-run of another, and the run fails once only refused jobs are left. A dispatch runs
   shadow's and paper's applies whatever it is for, so a refused one of them stops every
   dispatch. A push's first wait is never refused as a second start. Where no job waits in
   `main`'s head's run, it also dispatches nothing where that head's newest run failed its
   `tofu fmt` or a `tofu validate` job, which every apply needs, because the dispatched run
   would skip every apply, and it fails and names that run. A check that was cancelled fails
   nothing in `main`, so a dispatch runs it again. Each of these reads GitHub alone, so where
   every other waiting job is refused too or needs a dispatch that a refusal or a failed check
   blocks, the run fails on it at once, whether the window is open or shut.
4. **The window is open by the host's timers.** It asks infra/ci/apply_window.py's own rule
   whether the window is shut now on each waiting job's environment, with no session record
   read, so a weekday counts as in session from the start timer's firing until half an hour
   past the stop timer's. Where it is shut, it prints why and checks again. This job holds no
   AWS credential, and the apply's own checks still read the session records before it
   changes anything.
5. **It starts one job, then goes round again.** Where a waiting job sits in the run whose
   commit is `main`'s head, it re-runs the first of them, alone, in that run, so the push's
   own run is the one that passes, which scripts/deploy_shadow.py and scripts/promote_paper.py
   read. Otherwise it dispatches a run of infra.yml from `main`, which applies `main`'s head
   and so carries every earlier change, with `paper_vm` set only where paper's VM job waits,
   so a run that only shadow's or paper's apply needs leaves paper's VM alone. Where any job
   waits in `main`'s head's run, that one goes first. The run it started is then unfinished,
   so the next time round waits for it, and the time after starts the next waiting job.

Where no job waits, it re-runs the shadow deploy of `main`'s head once, if publish.yml's
`deploy` job failed before the push's shadow apply last passed, because scripts/deploy_shadow.py
refuses while that apply waits and nothing else starts it again. After every start it waits up
to `SETTLE` seconds until GitHub shows the run it started, so the next time round finds it
busy rather than starting a second.

A hosted job runs at most six hours, and a weekday's window can be shut for 13. So once the
run has gone `HANDOVER` seconds, it dispatches `apply-retry.yml` from `main` at its next wait,
in place of waiting, and ends. The new run waits in the `apply-retry` concurrency group until
this one ends, then starts the loop afresh. Before every start and every hand-over it reads
whether `apply-retry.yml` is still turned on, and where it is not, it starts nothing, so
`gh workflow disable` stops a run that is already waiting. Such a run passes even where it
printed a refusal, unless every other waiting job is refused too or needs a dispatch that a
refusal or a failed check blocks, when it fails and its last error says why.

The loop reads its clocks and sleeps only through the functions it is given, a time of day and
an elapsed time, so tests drive the wait and the hand-over. It reads the host's timers and the
session table from the checkout its job started on, so a merge that changes them reaches the
loop at its next hand-over, while every apply it starts checks them on `main`'s head. A
call to GitHub that fails or takes longer than `READS` seconds, a timer it cannot read, or a
start GitHub refuses exits 1, so the job fails. A run of calls each just short of `READS` can
still outlast the job's `timeout-minutes`, and then GitHub ends the job and marks it failed.
Standard library only, so the workflow runs it with the runner's own `python3`.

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
# The workflow and job that deploy a push's image to shadow, once its shadow apply passed.
PUBLISH = "publish.yml"
DEPLOY_JOB = "deploy"
SHADOW = "tofu apply (shadow)"
# How long, in seconds, it waits after a start for GitHub to show the run unfinished, and how
# often it looks, so the next time round, which reads the runs first, finds it busy.
SETTLE = 120
SETTLE_EVERY = 10
# How long, in seconds, it waits between one time round and the next. A window that opens is
# found within this, well inside the hour a waiting apply has to start in.
CHECK_EVERY = 600
# How long, in seconds, the run goes before it hands over to a new run at its next wait, and
# how long one call to GitHub may take before the run fails. The hand-over, a check, a start
# and the hand-over's own settle fit inside the job's `timeout-minutes` in apply-retry.yml,
# with room for 25 more calls each just short of `READS`, and that fits inside GitHub's six
# hours. A test holds both.
HANDOVER = 4 * 3600 + 45 * 60
READS = 60
# This workflow, which the run reads to learn whether it is turned on, and dispatches to hand
# over, and the step of an apply job that runs the window check.
RETRY = "apply-retry.yml"
CHECK_STEPS = ("Check the window between sessions", "Check the window between sessions again")

Call = Callable[[list[str]], subprocess.CompletedProcess]


class Failed(Exception):
    """A read or a start that did not work, in words safe for the public log."""


def _call(command: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(command, capture_output=True, text=True, check=False, timeout=READS)


def _api(call: Call, *args: str) -> Any:
    try:
        done = call(["gh", "api", *args])
    except subprocess.TimeoutExpired as error:
        raise Failed(f"gh api {args[-1].split('?')[0]} took longer than {READS} seconds") from error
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


def _runs(
    call: Call, repo: str, workflow: str, events: Sequence[str], per_page: int
) -> list[Mapping]:
    """A workflow's newest runs on main from these events, newest first."""
    found = _api(
        call, f"repos/{repo}/actions/workflows/{workflow}/runs?branch=main&per_page={per_page}"
    )
    listed = found.get("workflow_runs") if isinstance(found, Mapping) else None
    if not isinstance(listed, list):
        raise Failed(f"GitHub's answer holds no list of {workflow}'s runs")
    # GitHub ignores a filter it does not know, so each run is checked itself. Its reference
    # promises no order for the list, so the runs are put newest first by when each was made.
    kept = [
        run
        for run in listed
        if isinstance(run, Mapping)
        and run.get("event") in events
        and run.get("head_branch") == "main"
        and run.get("path") == f".github/workflows/{workflow}"
    ]
    return sorted(kept, key=lambda run: (str(run.get("created_at") or ""), run["id"]), reverse=True)


def runs(call: Call, repo: str) -> list[Mapping]:
    """infra.yml's newest push and dispatch runs on main, newest first."""
    return _runs(call, repo, WORKFLOW, EVENTS, RUNS_READ)


def jobs(call: Call, repo: str, run: Mapping, first: bool = False) -> list[Mapping]:
    """The jobs of a run's latest attempt, or of its first where `first` is set."""
    attempt = "/attempts/1" if first else ""
    found = _api(call, f"repos/{repo}/actions/runs/{run['id']}{attempt}/jobs?per_page=100")
    listed = found.get("jobs") if isinstance(found, Mapping) else None
    if not isinstance(listed, list):
        raise Failed(f"GitHub's list of run {run['id']}'s jobs cannot be read")
    return [job for job in listed if isinstance(job, Mapping)]


def jobs_of(call: Call, repo: str, run: Mapping, kept: dict) -> list[Mapping]:
    """A run's jobs, kept under its id and attempt once it has completed.

    A completed attempt's jobs do not change, and a re-run makes a new attempt. A run that is
    not completed, or names no attempt, is read every time.
    """
    attempt = run.get("run_attempt")
    key = (run["id"], attempt)
    if key in kept:
        return kept[key]
    listed = jobs(call, repo, run)
    if run.get("status") == "completed" and isinstance(attempt, int):
        kept[key] = listed
    return listed


def first_jobs(call: Call, repo: str, run: Mapping, kept: dict) -> list[Mapping]:
    """The jobs of a run's first attempt, which never change once it has ended."""
    key = (run["id"], "first")
    if key not in kept:
        kept[key] = jobs(call, repo, run, first=True)
    return kept[key]


def waiting(
    call: Call, repo: str, newest: Sequence[Mapping], kept: dict | None = None
) -> dict[str, tuple[Mapping, Mapping]]:
    """Each apply job that waits for the window, with the run and the job that waited."""
    kept = {} if kept is None else kept
    found = {}
    for name in JOBS:
        for run in newest:
            job = next((j for j in jobs_of(call, repo, run, kept) if j.get("name") == name), None)
            # A job its run skipped, or cancelled before it began, never ran there, so an
            # older run's wait still stands.
            idle = job is not None and job.get("conclusion") == "cancelled" and not job.get("steps")
            if job is None or job.get("conclusion") == "skipped" or idle:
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


def _when(text: Any) -> datetime | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo is not None else None


def dispatched(call: Call, repo: str, asked: datetime, workflow: str = WORKFLOW) -> bool:
    """Whether GitHub lists a dispatch run of `workflow` on main created since `asked`."""
    since = asked.timestamp() - 5
    for run in _runs(call, repo, workflow, ("workflow_dispatch",), 20):
        made = _when(run.get("created_at"))
        if made is not None and made.timestamp() >= since:
            return True
    return False


def turned_on(call: Call, repo: str) -> bool:
    """Whether apply-retry.yml is still turned on, read again before every start."""
    found = _api(call, f"repos/{repo}/actions/workflows/{RETRY}")
    state = found.get("state") if isinstance(found, Mapping) else None
    if not isinstance(state, str) or not state:
        raise Failed(f"GitHub's answer does not say whether {RETRY} is turned on")
    return state == "active"


def checks_failed(
    call: Call, repo: str, newest: Sequence[Mapping], head: str, kept: dict
) -> Mapping | None:
    """main's head's newest run, where its `tofu fmt` or a `tofu validate` job failed.

    Every apply job needs those checks, so a dispatch from main would skip them all. A check
    that was cancelled fails nothing in main, and a dispatch runs it again.
    """
    run = next((r for r in newest if r.get("head_sha") == head), None)
    if run is None:
        return None
    for job in jobs_of(call, repo, run, kept):
        name = str(job.get("name") or "")
        checks = name == "tofu fmt" or name.startswith("tofu validate and test")
        if checks and job.get("conclusion") == "failure":
            return run
    return None


def off(out) -> int:
    print(f"{RETRY} is turned off, so nothing runs again", file=out)
    return 0


def started_again(
    call: Call, repo: str, run: Mapping, name: str, job: Mapping, root: Path, out, kept: dict
) -> tuple[bool, list[str]]:
    """Whether a wait in a re-run or a dispatch came while the timers had the window open.

    Such a job waited on the session records alone, so the records and the timers disagree,
    and a start would wait again. A push's first wait is never judged so, since nothing
    started it in the window. A re-run of one job makes a new attempt of the whole run and
    carries the others into it unrun, with the time each began in the first attempt. So a
    job counts as re-run where the time it began differs from its first attempt's, which
    holds however many attempts later. The deciding check is the last of the two window
    checks that ran, and both of its ends are asked, so a check that ran across the window's
    edge counts as a wait the timers called for.
    """
    attempt = run.get("run_attempt")
    if run.get("event") == "workflow_dispatch":
        pass
    elif not (isinstance(attempt, int) and attempt > 1):
        return False, []
    else:
        listed = first_jobs(call, repo, run, kept)
        first = next((j for j in listed if j.get("name") == name), None)
        began = job.get("started_at")
        if first is not None and began is not None and first.get("started_at") == began:
            return False, []
    checks = [
        step
        for step in job.get("steps") or []
        if isinstance(step, Mapping)
        and step.get("name") in CHECK_STEPS
        and step.get("conclusion") != "skipped"
    ]
    ends = [_when(checks[-1].get(key)) for key in ("started_at", "completed_at")] if checks else []
    if len(ends) != 2 or None in ends:
        raise Failed(f"run {run['id']}'s {name} job names no time its window check ran")
    for when in ends:
        reasons, faults = shut(JOBS[name], when, root)
        if faults:
            return False, faults
        if reasons:
            return False, []
    print(
        f"::error::run {run['id']}'s {name} job waited again at {ends[0].isoformat()}, when the "
        "host's timers count the window between sessions open, so the session records and the "
        f"timers disagree and it does not start again. Its own reasons are in its log: "
        f"{job.get('html_url', '')}",
        file=out,
    )
    return True, []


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
    published = next(
        (r for r in _runs(call, repo, PUBLISH, ("push",), 20) if r.get("head_sha") == head), None
    )
    if published is None or published.get("status") != "completed":
        return 0
    deploy = next((j for j in jobs(call, repo, published) if j.get("name") == DEPLOY_JOB), None)
    if deploy is None or deploy.get("conclusion") != "failure":
        return 0
    if str(deploy.get("completed_at") or "") >= str(shadow.get("completed_at") or ""):
        return 0
    if not turned_on(call, repo):
        return off(out)
    _api(call, "--method", "POST", f"repos/{repo}/actions/jobs/{deploy['id']}/rerun")
    print(
        f"re-ran run {published['id']}'s {DEPLOY_JOB} job, which failed before main's head's "
        "shadow apply passed",
        file=out,
    )
    settle(call, repo, lambda: unfinished(call, repo, published["id"]), sleep)
    return 0


def once(
    call: Call,
    repo: str,
    clock: Callable[[], datetime],
    root: Path,
    out,
    sleep: Callable[[float], None],
    kept: dict,
) -> int | None:
    """One time round: an exit code where the run ends, or None to wait and go round again.

    `kept` holds the jobs of completed runs already read.
    """
    now = clock()
    newest = runs(call, repo)
    busy = [run for run in newest if run.get("status") != "completed"]
    if busy:
        print(
            f"run {busy[0]['id']} of {WORKFLOW} on main has not finished, so nothing runs "
            "again now",
            file=out,
        )
        return None
    found = waiting(call, repo, newest, kept)
    if not found:
        print("no apply waits for the window between sessions", file=out)
        return follow_deploy(call, repo, newest, out, sleep)
    for name, (run, _) in found.items():
        print(f"run {run['id']}'s {name} job waits for the window between sessions", file=out)
    refused = set()
    for name, (run, job) in found.items():
        disagree, faults = started_again(call, repo, run, name, job, root, out, kept)
        if faults:
            for fault in faults:
                print(f"::error::{fault}", file=out)
            return 1
        if disagree:
            refused.add(name)
    # A refused job stops no re-run of another, and the run fails once none is left.
    found = {name: pair for name, pair in found.items() if name not in refused}
    if not found:
        return 1
    # A refused apply and a failed check on main's head read GitHub alone, so the run fails
    # on them at once rather than at the window's opening.
    head = main_head(call, repo)
    in_head = [(name, pair) for name, pair in found.items() if pair[0].get("head_sha") == head]
    # A dispatch runs shadow's and paper's applies whatever it is for, so a refused one of
    # them stops every dispatch, and the run fails once nothing else can start.
    carried = sorted(refused - {PAPER_VM})
    if not in_head and carried:
        print(
            f"::error::a dispatch of {WORKFLOW} would start {' and '.join(carried)} again, "
            "so nothing is dispatched",
            file=out,
        )
        return 1
    if not in_head:
        failed = checks_failed(call, repo, newest, head, kept)
        if failed is not None:
            print(
                f"::error::run {failed['id']}, main's head's newest {WORKFLOW} run, failed its "
                f"tofu fmt or a tofu validate job, so a dispatch from main would skip every "
                f"apply and nothing is dispatched. Read run {failed['id']}'s log for why",
                file=out,
            )
            return 1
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
            return None
    if not turned_on(call, repo):
        return off(out)
    if in_head:
        first, (run, job) = in_head[0]
        _api(call, "--method", "POST", f"repos/{repo}/actions/jobs/{job['id']}/rerun")
        print(f"re-ran run {run['id']}'s {first} job, whose commit is main's head", file=out)
        settle(call, repo, lambda: unfinished(call, repo, run["id"]), sleep)
        return None
    paper_vm = "true" if PAPER_VM in found else "false"
    asked = clock()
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
    settle(call, repo, lambda: dispatched(call, repo, asked), sleep)
    return None


def hand_over(
    call: Call, repo: str, clock: Callable[[], datetime], out, sleep: Callable[[float], None]
) -> int:
    """Dispatch apply-retry.yml from main, so a new run goes on where this one stops."""
    if not turned_on(call, repo):
        return off(out)
    asked = clock()
    _api(
        call,
        "--method",
        "POST",
        f"repos/{repo}/actions/workflows/{RETRY}/dispatches",
        "-f",
        "ref=main",
    )
    print(
        f"dispatched {RETRY} from main, which goes on once this run ends, since this run nears "
        "GitHub's limit of six hours a job",
        file=out,
    )
    settle(call, repo, lambda: dispatched(call, repo, asked, RETRY), sleep)
    return 0


def main(
    argv: Sequence[str],
    *,
    clock: Callable[[], datetime],
    elapsed: Callable[[], float],
    sleep: Callable[[float], None],
    call: Call = _call,
    root: Path = ROOT,
    out=sys.stdout,
) -> int:
    """The loop. `clock` gives the time of day and `elapsed` a count of seconds that only rises."""
    (repo,) = argv
    begun = elapsed()
    kept: dict = {}
    try:
        while True:
            ended = once(call, repo, clock, root, out, sleep, kept)
            if ended is not None:
                return ended
            if elapsed() - begun >= HANDOVER:
                return hand_over(call, repo, clock, out, sleep)
            print(f"checks again in {CHECK_EVERY // 60} minutes", file=out)
            sleep(CHECK_EVERY)
    except Failed as error:
        print(f"::error::{error}", file=out)
        return 1


if __name__ == "__main__":
    sys.exit(
        main(
            sys.argv[1:],
            clock=lambda: datetime.now(UTC),
            elapsed=time.monotonic,
            sleep=time.sleep,
        )
    )
