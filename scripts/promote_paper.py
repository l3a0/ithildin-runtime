"""Promote shadow's release to paper, or refuse to, for #398 and #693.

promote.yml's `promote` job runs this on a schedule, or when the owner dispatches it, in the
`paper-promotion` GitHub environment, with the promotion role in paper's account, which reads
shadow's records across accounts. docs/architecture/07-deployment.md's environment rule 1 lists
the steps, and `ithildinruntime.runtime.promotion` holds each that reads or writes a bucket. It
takes these in this order.

1. **No registered sample on paper holds the release, and shadow names a digest.** While a
   sample is open, which `runtime.sample.open_samples` says, a run with no reason ends with
   nothing written and pages nothing, so the sample keeps the release it opened under. A
   dispatch by the owner with a reason, in `REASON`, goes on. That is how a fix to the gate or
   to a halt reaches paper during a sample, and the release that carries the sample's declared
   end. A sample's record that cannot be read refuses, for the reason `read-failed`, where no
   reason is given, since the hold may be for a sample that has ended. The digest is the one
   shadow's pin names, which is the newest one shadow deployed. While a sample is open it is
   the one shadow last finished a session on, since step 3 waits for a session and shadow's pin
   moves with every merge. A market holiday's run and a session a drill halted are passed over,
   and the job names each. One digest a run.
2. **Paper has not taken it yet.** The run ends with nothing written where paper's pin names
   it with its promotion record, or names a digest shadow deployed after it or at the same
   instant, so paper's pin never moves back. A pin naming it with no promotion record goes on
   and writes the record. `runtime.promotion.taken` says why.
3. **Every deployment shadow's table lists is healthy on it**, by environment rule 2, while a
   registered sample is open on paper. While none is open, the step waits for no session.
   Either way it holds the digest where a finished session on it since its deploy has a
   decision that no stored comparison matched, a comparison that halted or was never stored
   included, or a run with no stop stored a comparison that does not match. A session that a halting
   drill's record in shadow's bucket names is judged and then counts toward nothing, and a
   line of its own names it by that record's key. A digest not
   yet healthy, or held, ends the run with nothing written and pages nothing, since the
   comparison pages each difference, each decision it did not compare, and its own halt.
4. **Shadow holds a deploy record for it**, which names its commit. While a sample is open,
   the step also lists every commit the release carries since the one paper's pin names,
   because the replay the release owes covers them all.
5. **The attestation names `sign.yml` on `main`, built from that commit.**
6. **The commit's apply to paper passed**, where the commit changes a file that starts
   infra.yml's push run, read once with scripts/deploy_shadow.py's `starts_the_apply` and
   scripts/wait_for_checks.py's rules. An apply still running waits for a later slot. Paper's
   session-start check refuses a release whose routes need a rule paper lacks.
7. **Paper's VM runs the host files the digest's commit holds**, on every digest, whether or
   not its commit started an infra.yml run. It finds the commit V of the newest
   `tofu apply (paper VM)` attempt that passed, in infra.yml's push and dispatch runs on
   `main`, newest first, a page at a time, refuses a V that is not on `main`'s history, and
   compares `HOST_PATHS` at V with the digest's
   commit D through `git`, so the job checks out the whole history. A match passes. Where D
   is an ancestor of V, paper's VM is ahead and the run waits, since shadow's next digest
   promotes. Where it is behind, the run waits while a paper VM attempt newer than V is in
   flight, and otherwise refuses and pages, naming V and the newest attempt that waits on a
   protection rule of the `paper-vm` environment or failed before its `Apply` step.
   `paper-vm` names no reviewer and no wait timer, so such a wait means someone added one.
   A passed attempt whose `Apply` step was skipped changed nothing, so it is passed over and
   never names V. A run from when this apply waited for a window between
   sessions can hold such an attempt.
   An attempt newer than V that failed after its `Apply` step started refuses, since the
   host files are then unknown.
8. **Neither shadow's bucket nor paper's blocks the digest, and no pause on promotion stands
   in paper's**, and a block or pause read that fails refuses. A pause refuses every digest,
   for the reason `promotion-paused`, until a person resumes promotion.
   This is the last read before the writes, because a block or a pause can land while the run
   reads, and so can a sample's opening, which ends the run as step 1 does. One that lands
   after this step does not stop the run.
9. **The promotion record exists**, created only where none exists, holding the counts,
   whether step 3 waited for them, the drilled sessions they leave out, the owner's reason,
   each open sample the release owes a replay, and the commits it carries. A re-run finds
   its own and goes on where it names the same digest and, where the run owes a replay, the
   same replays, release replaced and commits. It keeps the first run's reason.
10. **Paper's pin names the digest.**

No step reads whether paper is stopped. A halt, a hold, a set kill switch, a fired loss stop
and a strategy's off switch each stand in the account's own records, which every release
reads, so a release that arrives while a stop stands sends none of the orders that stop holds
back, until a person clears it. tests/test_promote_while_stopped.py holds that. A strategy's
halt or off switch holds back that strategy alone, as tests/test_order_inputs.py holds.

Runs take turns in promote.yml's `promote-paper` concurrency group, which cancels none
halfway. Each run that reaches the steps reports to the promotion check: a 1 to `Ran`, and for
a refusal a 1 to `Refused` with the reason as its dimension, so the page's first line names it.

A public repository's logs are readable by anyone, so it prints only a pass for each step,
the commits a release taken during a sample carries, or one line naming the step that refused
and why in words of its own, and never what the AWS CLI, boto3, gh or healthchecks.io printed,
which can name an account.

Before the first step, two checks end a run that promotes nothing and reports nothing.

1. A run that starts inside paper's session hours, from the host's session timer to its stop
   timer on a weekday in New York, promotes nothing. A dispatch there fails, so the owner sees
   why. A scheduled run there, which GitHub delayed or a person re-ran, ends with a notice and
   passes, since the night's other slots run as usual.
2. A run whose own commit is not `main`'s head refuses, so a re-run of an older night's run
   never judges with older code.

Steps 9 and 10 read the clock again just before they write, and a run that reaches either
inside session hours waits, writes nothing more, and pages nothing. So no promotion starts a
write of paper's record or pin inside session hours, however long its reads took.

Usage: `uv run --locked python scripts/promote_paper.py <owner/repo>`, from a checkout of
`main` with its whole history, with the run's id and attempt in `RUN`, the run's commit in
`COMMIT`, healthchecks.io's read-only key in `HEALTHCHECKS_READ_KEY`, the event that started
the run, `schedule` or `workflow_dispatch`, in `EVENT`, and the owner's reason, or nothing, in
`REASON`.

`uv run --locked --extra ithildin python scripts/promote_paper.py --which` prints the release a
run by hand would take while a sample is open, its session and the commit it was built from. It
reads shadow's bucket alone, with the shell's own AWS login, and writes and reports nothing.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import NamedTuple, NoReturn
from zoneinfo import ZoneInfo

import wait_for_checks
from deploy_shadow import APPLY_WORKFLOW, SIGNER, starts_the_apply

from ithildinruntime.core import BlobStore, release_pin_key
from ithildinruntime.runtime import promotion, sample
from ithildinruntime.runtime.deployment import ENVIRONMENTS, SESSION_STOP, SESSION_TIMER
from ithildinruntime.runtime.promotion import Check, NotYet, Reason, Refused

# The jobs of the push's apply run that must pass before paper takes its digest, each by its name.
APPLY_JOBS = ("tofu apply (paper)",)
# Paper's VM job, whose newest passed attempt names the commit paper's VM was built from, and
# the unprivileged job that says whether it runs, which a run from before the job lacks too.
# infra.yml names both, and tests/test_promote_paper.py holds them equal.
VM_JOB = "tofu apply (paper VM)"
VM_INPUTS_JOB = "paper VM inputs"
# The paper VM job's step that changes paper's VM. An attempt that failed before it changed
# nothing, and one that failed after it started leaves the VM's host files unknown.
APPLY_STEP = "Apply"
# What a release meets on paper's VM: the host files the VM fetches at the commit its job
# finds, and the Ubuntu release the VM's image and every release's base image follow. The
# rest of what infra/ci/paper_vm_inputs.py reads changes how the VM is built, not what a
# release meets. tests/test_promote_paper.py holds the host files to the job's pathspec, and
# every path to one that sends a change to the job.
HOST_PATHS = (
    "host/ithildin_host.py",
    "host/ithildin_provision.py",
    "host/paper/",
    ".ubuntu-version",
)
# The events of the runs on main that can run the paper VM job.
VM_EVENTS = ("push", "workflow_dispatch")
# A job's statuses before it finishes, other than `waiting`, which is a protection rule of
# its environment, such as a reviewer or a wait timer, holding it.
IN_FLIGHT = ("queued", "in_progress", "pending", "requested")
# The runs read a page at a time, since the scan stops at the newest passed attempt.
RUNS_PER_PAGE = 20
COMMIT_ID = re.compile(r"[0-9a-f]{40}")
# The longest reason a dispatch may give, which the promotion record keeps whole.
REASON_LIMIT = 1000
# The promotion check's namespace, which infra/modules/bootstrap's alarms read and the
# promotion role alone may write.
NAMESPACE = "Ithildin/Promotion"
HEALTHCHECKS = "https://healthchecks.io/api/v3"

SHADOW = ENVIRONMENTS["shadow"]
PAPER = ENVIRONMENTS["paper"]
# The zone of the host's session timer and stop timer, which runtime.deployment's calendars name.
NEW_YORK = ZoneInfo("America/New_York")

Run = Callable[[list[str]], subprocess.CompletedProcess]


class Done(Exception):
    """Paper has taken the digest or keeps a later one, so the run writes nothing."""


def _run(command: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(command, check=False, capture_output=True, text=True)


def _time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        found = datetime.fromisoformat(value)
    except ValueError:
        return None
    return found.astimezone(UTC) if found.tzinfo else None


class Healthchecks:
    """healthchecks.io's read-only API, which reads a check and its status changes."""

    def __init__(self, key: str, fetch: Callable[[str, str], bytes] | None = None) -> None:
        self._key = key
        self._fetch = fetch or self._get

    def _get(self, url: str, key: str) -> bytes:
        request = urllib.request.Request(url, headers={"X-Api-Key": key})
        with urllib.request.urlopen(request, timeout=30) as answer:
            return answer.read()

    def _json(self, path: str, what: str) -> object:
        try:
            return json.loads(self._fetch(f"{HEALTHCHECKS}/{path}", self._key))
        except (OSError, ValueError, urllib.error.URLError):
            raise Refused(
                Reason.READ_FAILED, f"healthchecks.io did not answer a read of {what}"
            ) from None

    def find(self, name: str) -> Check:
        found = self._json("checks/", "the checks")
        checks = found.get("checks") if isinstance(found, dict) else None
        if not isinstance(checks, list):
            raise Refused(Reason.READ_FAILED, "healthchecks.io's list of checks holds no checks")
        named = [c for c in checks if isinstance(c, dict) and c.get("name") == name]
        if len(named) != 1:
            raise Refused(
                Reason.READ_FAILED,
                f"healthchecks.io holds {len(named)} checks named {name}, not one",
            )
        (check,) = named
        key = check.get("unique_key")
        if not isinstance(key, str) or not key.isalnum():
            raise Refused(Reason.READ_FAILED, f"healthchecks.io gave {name} no unique key")
        last = check.get("last_ping")
        if last is not None and _time(last) is None:
            raise Refused(
                Reason.READ_FAILED, f"healthchecks.io gave {name} a last ping it cannot read"
            )
        return Check(name, key, _time(last))

    def downs(self, check: Check, since: datetime) -> Sequence[datetime]:
        # healthchecks.io's docs say `start` returns the changes newer than it, and its code
        # keeps those at or after it, so one second before takes `since` in under either.
        start = int(since.timestamp()) - 1
        found = self._json(
            f"checks/{check.unique_key}/flips/?start={start}", f"{check.name}'s status changes"
        )
        # The answer is an object whose `flips` holds the list, as healthchecks.io's code and its
        # own tests return it. The docs' example shows a bare list, which the server never sends.
        flips = found.get("flips") if isinstance(found, dict) else None
        if not isinstance(flips, list):
            raise Refused(
                Reason.READ_FAILED,
                f"healthchecks.io's answer of {check.name}'s status changes holds no list",
            )
        downs = []
        for flip in flips:
            at = _time(flip.get("timestamp")) if isinstance(flip, dict) else None
            if at is None or flip.get("up") not in (0, 1):
                raise Refused(Reason.READ_FAILED, f"a status change of {check.name} cannot be read")
            if flip["up"] == 0 and at >= since:
                downs.append(at)
        return downs


class VmBuild(NamedTuple):
    """The newest paper VM attempt that passed, and what the scan met on its way to it.

    `in_flight`, `waiting` and `met` name an attempt newer than the one that passed: the
    newest still running, the newest that waits on a protection rule of `paper-vm`, and the
    newest that waits on one or failed before `Apply`.
    """

    commit: str
    run: int
    in_flight: str | None = None
    met: str | None = None
    waiting: str | None = None


def _apply_started(job: Mapping) -> bool:
    """Whether a finished attempt's `Apply` step started, and so may have changed the VM.

    GitHub lists no step for a job that never reached a runner, such as one the owner
    rejected, and lists a step it never reached as `skipped`. A list it cannot read, or one
    that holds no single `Apply` step, counts as started, so the step refuses rather than read
    the VM as unchanged.
    """
    steps = job.get("steps")
    if not isinstance(steps, list):
        return True
    if not steps:
        return False
    named = [s for s in steps if isinstance(s, Mapping) and s.get("name") == APPLY_STEP]
    if len(named) != 1:
        return True
    (step,) = named
    if step.get("status") in ("queued", "pending"):
        return False
    return not (step.get("status") == "completed" and step.get("conclusion") == "skipped")


def _passed_apply(job: Mapping) -> str | None:
    """What a passed attempt's one finished `Apply` step concluded, or `None` where none is listed.

    `success` changed the VM, and `skipped` applied nothing. GitHub gives an unfinished step no
    conclusion, so it reads as `None` too.
    """
    steps = job.get("steps")
    listed = steps if isinstance(steps, list) else []
    named = [s for s in listed if isinstance(s, Mapping) and s.get("name") == APPLY_STEP]
    if len(named) != 1:
        return None
    return named[0].get("conclusion")


def _jobs(read: Callable[[str], Mapping], repo: str, ran: object) -> list:
    """Every job of every attempt of one run, a page at a time until GitHub's count is reached.

    A re-run lists its jobs again under `filter=all`, so a run re-run often outgrows one page.
    """
    listed: list = []
    page = 1
    while True:
        found = read(f"repos/{repo}/actions/runs/{ran}/jobs?filter=all&per_page=100&page={page}")
        jobs = found.get("jobs") if isinstance(found, Mapping) else None
        total = found.get("total_count") if isinstance(found, Mapping) else None
        if not isinstance(jobs, list) or not isinstance(total, int) or isinstance(total, bool):
            raise Refused(Reason.READ_FAILED, f"GitHub's list of run {ran}'s jobs cannot be read")
        listed.extend(jobs)
        if len(listed) == total:
            return listed
        if not jobs or len(listed) > total:
            raise Refused(
                Reason.READ_FAILED,
                f"GitHub's list of run {ran}'s jobs holds {len(listed)}, not its count {total}",
            )
        page += 1


def vm_build(read: Callable[[str], Mapping], repo: str) -> VmBuild:
    """Find the commit paper's VM was built from, newest run first, one page at a time.

    A paper VM attempt passes only after its rollout finds the group on the template's
    newest version, and only on `main`'s head, so the newest that passed names the commit
    paper's VM was built from. Each run's jobs are read with `filter=all`, since GitHub
    otherwise lists only the latest attempt, and a re-run refused as not `main`'s head would
    hide an earlier attempt that failed during its rollout.
    """
    in_flight = met = waiting = None
    page = 1
    while True:
        found = read(
            f"repos/{repo}/actions/workflows/{APPLY_WORKFLOW}/runs"
            f"?branch=main&per_page={RUNS_PER_PAGE}&page={page}"
        )
        runs = found.get("workflow_runs") if isinstance(found, Mapping) else None
        if not isinstance(runs, list):
            raise Refused(
                Reason.READ_FAILED, f"GitHub's answer holds no list of {APPLY_WORKFLOW}'s runs"
            )
        if not runs:
            raise Refused(Reason.CHECK_FAILED, f"no {VM_JOB} job on main has passed")
        for run in runs:
            # GitHub ignores a filter it does not know, so the run itself is checked.
            if not isinstance(run, Mapping) or (
                run.get("event") not in VM_EVENTS
                or run.get("head_branch") != "main"
                or run.get("path") != f".github/workflows/{APPLY_WORKFLOW}"
            ):
                continue
            ran = run.get("id")
            listed = _jobs(read, repo, ran)
            names = {job.get("name") for job in listed if isinstance(job, Mapping)}
            attempts = [j for j in listed if isinstance(j, Mapping) and j.get("name") == VM_JOB]
            for job in attempts:
                count = job.get("run_attempt")
                if not isinstance(count, int) or isinstance(count, bool) or count < 1:
                    raise Refused(
                        Reason.READ_FAILED,
                        f"GitHub gave run {ran}'s {VM_JOB} job no attempt number",
                    )
            attempts.sort(key=lambda j: j["run_attempt"], reverse=True)
            if not attempts:
                # GitHub lists a job only once the jobs it needs have finished, so a run still
                # running may yet run the VM job. A finished run that started its jobs lists
                # each, a skipped one included, so one that lists the gate and no VM job is a
                # list the step cannot read. One cancelled before any job started lists none,
                # which an answer that lost its jobs would look like too, so it stops the step.
                if run.get("status") in (*IN_FLIGHT, "waiting"):
                    in_flight = (
                        in_flight or f"run {ran}'s {VM_JOB} job, which GitHub does not list yet,"
                    )
                    continue
                if run.get("status") != "completed":
                    raise Refused(
                        Reason.READ_FAILED, f"run {ran} has a status the step cannot read"
                    )
                if not listed:
                    ended = run.get("conclusion")
                    ended = f", concluded {ended}," if ended else " with no conclusion"
                    raise Refused(
                        Reason.READ_FAILED, f"run {ran} has finished{ended} and lists no jobs"
                    )
                if VM_INPUTS_JOB in names:
                    raise Refused(
                        Reason.READ_FAILED,
                        f"run {ran} has finished and lists {VM_INPUTS_JOB} with no {VM_JOB} job",
                    )
                raise Refused(
                    Reason.CHECK_FAILED,
                    f"no {VM_JOB} job on main has passed since run {ran}, which predates it",
                )
            for job in attempts:
                where = f"run {ran}'s {VM_JOB} job, attempt {job.get('run_attempt')}"
                status, conclusion = job.get("status"), job.get("conclusion")
                if status in IN_FLIGHT:
                    in_flight = in_flight or where
                elif status == "waiting":
                    waiting = waiting or (
                        f"{where}, which waits on a protection rule of the `paper-vm` environment"
                    )
                    met = met or waiting
                elif status != "completed":
                    raise Refused(Reason.READ_FAILED, f"{where} has a status the step cannot read")
                elif conclusion == "success" and _passed_apply(job) == "skipped":
                    # It passed and applied nothing, so it never says what the VM runs.
                    continue
                elif conclusion == "success":
                    if _passed_apply(job) != "success":
                        raise Refused(
                            Reason.READ_FAILED,
                            f"{where} passed and does not say whether its {APPLY_STEP} step ran",
                        )
                    commit = run.get("head_sha")
                    if not isinstance(commit, str) or not COMMIT_ID.fullmatch(commit):
                        raise Refused(Reason.READ_FAILED, f"GitHub gave run {ran} no commit")
                    return VmBuild(commit, ran, in_flight, met, waiting)
                elif conclusion == "skipped":
                    continue
                elif _apply_started(job):
                    raise Refused(
                        Reason.CHECK_FAILED,
                        f"{where} concluded {conclusion} after its {APPLY_STEP} step started, "
                        "so the host files paper's VM runs are unknown",
                    )
                else:
                    met = met or f"{where}, which concluded {conclusion} before {APPLY_STEP}"
        page += 1


class Promote:
    """The steps against shadow's newest release. Each seam is a function a test stands in."""

    def __init__(
        self,
        repo: str,
        run_id: str,
        shadow: BlobStore,
        paper: BlobStore,
        checks: promotion.Checks,
        put_pin: Callable[[bytes], None],
        report: Callable[[Reason | None], None],
        run: Run = _run,
        read_apply: Callable[[str, str], list[Mapping] | None] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        git: Run = lambda args: _run(["git", *args]),
        head: str = "HEAD",
        samples: Callable[[], Sequence[sample.OpenSample]] | None = None,
        reason: str = "",
    ) -> None:
        self.repo, self.run_id = repo, run_id
        self.shadow, self.paper, self.checks = shadow, paper, checks
        self.put_pin, self.report, self.run, self.now = put_pin, report, run, now
        # `main`'s head, which the run checked out and checked against GitHub before any step.
        self.git, self.head = git, head
        self.read_apply = read_apply or (
            lambda repo, commit: wait_for_checks.ci_jobs(repo, commit, APPLY_WORKFLOW)
        )
        # The registered samples open on paper, which hold a release the owner gives no reason
        # for, and keep step 3's wait for health on one the owner does.
        self.samples = samples or (lambda: sample.open_samples(paper, PAPER.deployment.account))
        self.reason = reason
        self.open: Sequence[sample.OpenSample] = ()
        self.by_hand: promotion.ByHand | None = promotion.ByHand(reason) if reason else None
        self.digest = ""
        self.commit = ""
        self.health: promotion.Health | None = None
        self.at = now()

    # -- the steps --------------------------------------------------------------------

    def newest(self) -> None:
        self.open = self.samples()
        if self.open and not self.reason:
            self._hold(
                self.open,
                "The release waits for the sample's end, or for the owner to dispatch this job "
                "with a reason",
            )
        pinned = promotion.shadow_digest(self.shadow)
        if not self.open:
            self.digest = pinned
            print("pass: no registered sample is open on paper, so the run takes shadow's pin")
            return
        names = [d.name for d in SHADOW.deployments]
        newest = promotion.newest_digest(self.shadow, names, self.at)
        self.digest = newest.digest
        print(
            "pass: a registered sample is open on paper, and the owner gave a reason, so the run "
            f"takes the release shadow last finished a session on, {self.digest}, and owes the "
            "sample a replay"
        )
        for one in newest.passed:
            print(f"pass: it passes over {one}")
        if pinned != self.digest:
            print(
                f"pass: shadow's pin names {pinned}, which this run does not take, so it leaves "
                "out whatever only that release holds"
            )

    @staticmethod
    def _hold(found: Sequence[sample.OpenSample], until: str) -> NoReturn:
        """End the run for these open samples, with a page where one's record is unread."""
        held = "; ".join(f"{one.registration or 'a sample'}: {one.why}" for one in found)
        if any(one.unread for one in found):
            raise Refused(
                Reason.READ_FAILED,
                f"a sample's record on paper could not be read, so it counts as open. {held}. "
                f"{until}",
            )
        raise NotYet(f"a registered sample is open on paper, {held}. {until}")

    def untaken(self) -> None:
        why = promotion.taken(self.paper, self.shadow, self.digest)
        if why is not None:
            raise Done(why)

    def healthy(self) -> None:
        names = [d.name for d in SHADOW.deployments]
        if not self.open:
            promotion.differences(self.shadow, names, self.digest)
            self.health = promotion.unwaited(self.digest)
            print(
                "pass: no registered sample is open on paper, so the run waits for no shadow "
                "session, and no comparison shadow stored on the digest differs"
            )
            return
        self.health = promotion.healthy(
            self.shadow, SHADOW.name, names, self.digest, self.checks, self.at
        )
        # A run that halted or was lost has no stop, so the counts leave it out. A difference it
        # stored holds the digest here as it does with no sample open.
        promotion.differences(self.shadow, names, self.digest)
        if self.health.drilled:
            left_out = promotion.left_out_words(self.health.drilled)
            print(f"pass: the counts leave out {left_out}")
        for line in promotion.halted_words(self.health.halted):
            print(f"pass: {line}")

    def deploy_record(self) -> None:
        self.commit = promotion.deploy_commit(self.shadow, self.digest)
        if self.open:
            self.by_hand = self._carried()

    def _carried(self) -> promotion.ByHand:
        """Every commit the release carries since paper's, which the replay it owes covers."""
        replaced = promotion.pinned(self.paper)
        owed = sample.replays_owed(self.open)
        if replaced is None:
            return promotion.ByHand(self.reason, owed)
        since = promotion.deploy_commit(self.shadow, replaced)
        if not COMMIT_ID.fullmatch(since) or not COMMIT_ID.fullmatch(self.commit):
            raise Refused(Reason.READ_FAILED, "a deploy record names no commit id git reads")
        log = self.git(["log", "--first-parent", "--format=%H %s", f"{since}..{self.commit}"])
        if log.returncode != 0:
            raise Refused(
                Reason.READ_FAILED, "git could not list the commits since paper's release"
            )
        lines = [line for line in log.stdout.split("\n") if line]
        commits = tuple(line.partition(" ")[0] for line in lines)
        if not all(COMMIT_ID.fullmatch(commit) for commit in commits):
            raise Refused(Reason.READ_FAILED, "git listed a commit since paper's release badly")
        print(f"pass: the release carries {len(commits)} commits since paper's, newest first")
        # GitHub's runner reads `::name::` as a command at the start of a line, and `##[name]`
        # anywhere in one. So each line starts with its commit, holds no character that could
        # end it, and has the second form broken.
        for line in lines:
            shown = "".join(c if c.isprintable() else "?" for c in line)
            print("  " + shown.replace("##[", "## ["))
        return promotion.ByHand(self.reason, owed, replaced, commits)

    def attested(self) -> None:
        done = self.run([
            "gh", "attestation", "verify", f"oci://ghcr.io/{self.repo}@{self.digest}",
            "--repo", self.repo,
            "--signer-workflow", f"{self.repo}/{SIGNER}",
            "--source-ref", "refs/heads/main",
            "--source-digest", self.commit,
        ])  # fmt: skip
        if done.returncode != 0:
            raise Refused(
                Reason.CHECK_FAILED,
                f"the digest has no attestation by {SIGNER} on main for its commit",
            )

    def apply(self) -> None:
        done = self.run(["gh", "api", "--paginate", f"repos/{self.repo}/commits/{self.commit}"])
        if done.returncode != 0:
            raise Refused(Reason.READ_FAILED, "GitHub's API did not answer a read of the commit")
        try:
            pages = wait_for_checks.pages(done.stdout)
        except wait_for_checks.Unreadable:
            raise Refused(
                Reason.READ_FAILED, "GitHub's API answered with what is not JSON"
            ) from None
        paths = []
        for page in pages:
            for changed in page.get("files", []):
                paths.append(changed["filename"])
                if changed.get("previous_filename"):
                    paths.append(changed["previous_filename"])
        if not starts_the_apply(paths):
            print(f"pass: the commit changes nothing {APPLY_WORKFLOW} applies")
            return
        try:
            jobs = self.read_apply(self.repo, self.commit)
        except wait_for_checks.Unreadable:
            raise Refused(
                Reason.READ_FAILED, f"gh could not read {APPLY_WORKFLOW}'s runs"
            ) from None
        except ValueError:
            raise Refused(
                Reason.CHECK_FAILED, f"GitHub named no single {APPLY_WORKFLOW} run for the push"
            ) from None
        named = " and ".join(APPLY_JOBS)
        state = "wait" if jobs is None else wait_for_checks.verdict(jobs, list(APPLY_JOBS))[0]
        if state == "wait":
            raise NotYet(f"{APPLY_WORKFLOW}'s {named} job for the push has not finished")
        if state == "fail":
            raise Refused(Reason.CHECK_FAILED, f"{APPLY_WORKFLOW}'s {named} job did not pass")

    def _api(self, path: str) -> Mapping:
        done = self.run(["gh", "api", path])
        if done.returncode != 0:
            what = "a run's jobs" if "/jobs?" in path else f"{APPLY_WORKFLOW}'s runs"
            raise Refused(Reason.READ_FAILED, f"GitHub's API did not answer a read of {what}")
        try:
            return json.loads(done.stdout)
        except ValueError:
            raise Refused(
                Reason.READ_FAILED, "GitHub's API answered with what is not JSON"
            ) from None

    def host_files(self) -> None:
        built = vm_build(self._api, self.repo)
        vm, digest = built.commit, self.commit
        if not COMMIT_ID.fullmatch(digest):
            raise Refused(Reason.READ_FAILED, "the digest's commit is not a commit id git reads")
        # A run on a tag named `main` names `main` as its branch. infra.yml runs the VM job only
        # on `refs/heads/main`, and `paper-vm` admits only `main`, but a tag can carry a
        # workflow edited to drop both. So V counts only where it is on `main`'s history,
        # which no one but the owner's merges writes.
        on_main = self.git(["merge-base", "--is-ancestor", vm, self.head])
        if on_main.returncode == 1:
            raise Refused(
                Reason.CHECK_FAILED,
                f"run {built.run}'s passed {VM_JOB} job ran on {vm}, not on main's history",
            )
        if on_main.returncode != 0:
            raise Refused(
                Reason.READ_FAILED, f"git could not say whether {vm} is on main's history"
            )
        # Only the step's own lines are printed, never git's, as the docstring says.
        diff = self.git(["diff", "--name-only", vm, digest, "--", *HOST_PATHS])
        if diff.returncode != 0:
            raise Refused(
                Reason.READ_FAILED, f"git could not compare {vm} with the digest's commit"
            )
        if not diff.stdout.strip():
            print(f"pass: paper's VM, built from {vm}, runs the digest's commit's host files")
            return
        ahead = self.git(["merge-base", "--is-ancestor", digest, vm])
        if ahead.returncode == 0:
            raise NotYet(
                f"paper's VM runs the host files of {vm}, a later commit than the digest's, "
                "so shadow's next digest promotes"
            )
        if ahead.returncode != 1:
            raise Refused(
                Reason.READ_FAILED, f"git could not say whether {vm} follows the digest's commit"
            )
        if built.in_flight is not None:
            # A job that waits on a protection rule holds the VM job's concurrency group, so a
            # newer one queued behind it waits on the same rule, and the line names both.
            raise NotYet(
                f"paper's VM runs the host files of {vm}, older than the digest's, "
                f"and {built.in_flight} has not finished"
                + (f", behind {built.waiting}" if built.waiting else "")
            )
        raise Refused(
            Reason.CHECK_FAILED,
            f"paper's VM runs the host files of {vm}, older than the digest's commit's"
            + (f", and the newest paper VM job since is {built.met}" if built.met else ""),
        )

    def not_blocked(self) -> None:
        promotion.not_blocked(self.shadow, self.digest, SHADOW.bucket)
        promotion.not_blocked(self.paper, self.digest, PAPER.bucket)
        promotion.not_paused(self.paper)
        # A sample can open while the run reads too, and the release would move under it.
        known = {one.registration for one in self.open}
        if opened := [one for one in self.samples() if one.registration not in known]:
            self._hold(opened, "It opened, or stopped reading, while the run read")

    def outside_session(self) -> None:
        """Wait, writing nothing, where paper's session hours began while the run read."""
        if in_session_hours(self.now()):
            raise NotYet(
                "paper's session hours began while the run read, so it writes nothing until "
                "they end"
            )

    def record(self) -> None:
        self.outside_session()
        assert self.health is not None
        if not promotion.promotion_record(
            self.paper, self.health, self.commit, self.run_id, self.now(), self.by_hand
        ):
            print(
                "pass: the promotion record a run before created names this digest, and keeps "
                "that run's reason"
            )

    def pin(self) -> None:
        self.outside_session()
        try:
            self.put_pin((json.dumps({"digest": self.digest}) + "\n").encode())
        except Exception:
            raise Refused(
                Reason.CHECK_FAILED,
                "the pin write did not succeed, so the pin may still name the earlier digest",
            ) from None

    def steps(self) -> list[tuple[str, Callable[[], None]]]:
        return [
            (
                "no registered sample on paper holds the release, and shadow names a digest",
                self.newest,
            ),
            ("paper has not taken the digest yet", self.untaken),
            (
                "shadow is healthy on the digest where a registered sample is open on paper, "
                "and shows no difference on it otherwise",
                self.healthy,
            ),
            ("shadow holds a deploy record for the digest", self.deploy_record),
            ("the digest is attested by sign.yml on main for its commit", self.attested),
            ("the commit's apply to paper, where it has one, passed", self.apply),
            ("paper's VM runs the host files the digest's commit holds", self.host_files),
            (
                "neither shadow's bucket nor paper's blocks the digest, and no pause on "
                "promotion stands",
                self.not_blocked,
            ),
            ("the promotion record exists", self.record),
            ("paper's pin names the digest", self.pin),
        ]

    def __call__(self) -> int:
        steps = self.steps()
        code, reason = 0, None
        for count, (name, step) in enumerate(steps, start=1):
            try:
                step()
            except Done as done:
                print(f"{done}, {self.digest}. Nothing is written.")
                break
            except NotYet as why:
                print(
                    f"step {count} of {len(steps)} waits. It requires that {name}, but {why.why}."
                )
                print("Paper keeps its pin, and nothing pages.")
                break
            except Refused as why:
                print(
                    f"::error::step {count} of {len(steps)} refused, for {why.reason}. "
                    f"It requires that {name}, but {why.why}."
                )
                left = (
                    "The pin may name either digest."
                    if step == self.pin
                    else "Paper keeps its pin."
                )
                print(f"{count - 1} of {len(steps)} steps passed. {left}")
                code, reason = 1, why.reason
                break
            except Exception as error:
                # A fault of the job's own pages as a check that failed, named by its type alone,
                # since its words can name an account.
                print(
                    f"::error::step {count} of {len(steps)} refused, for {Reason.CHECK_FAILED}. "
                    f"It requires that {name}, but the step raised {type(error).__name__}."
                )
                left = (
                    "The pin may name either digest."
                    if step == self.pin
                    else "Paper keeps its pin."
                )
                print(f"{count - 1} of {len(steps)} steps passed. {left}")
                code, reason = 1, Reason.CHECK_FAILED
                break
            print(f"pass: {name}")
        else:
            print(f"{len(steps)} of {len(steps)} steps passed. Paper's pin names {self.digest}.")
        try:
            self.report(reason)
        except Exception:
            print(
                "::error::the run could not report to the promotion check, "
                "which pages once no run reports for 38 hours"
            )
            return 1
        return code


def _client(service: str):
    import boto3
    from botocore.config import Config

    # The store sends each call once, as adapters/s3.py asks, and a later slot retries.
    config = Config(region_name=PAPER.region, retries={"total_max_attempts": 1, "mode": "standard"})
    return boto3.client(service, config=config)


def in_session_hours(now: datetime) -> bool:
    """Whether `now` falls inside paper's session hours, where no promotion runs.

    The host's session timer starts paper's run at `SESSION_TIMER` on every weekday, a market
    holiday included, and its stop timer stops it at `SESSION_STOP`, both in New York time, as
    runtime.deployment's `timer_calendar` and `stop_calendar` say. The schedule's slots all fall
    outside that span. A run that starts inside it promotes nothing, and steps 9 and 10 ask
    again before they write, so neither the owner's dispatch nor a slot GitHub delays writes
    paper's record or pin while a session runs.
    """
    if now.tzinfo is None:
        raise ValueError("the promotion's clock must carry a zone")
    local = now.astimezone(NEW_YORK)
    return local.weekday() < 5 and SESSION_TIMER.local <= local.time() < SESSION_STOP.local


def runs_main_head(repo: str, commit: str, run: Run = _run) -> bool:
    """Whether the run's own commit is `main`'s head, read from GitHub.

    A scheduled run starts from `main`'s head, and a re-run keeps its first run's commit. So a
    re-run of an older night's run would judge with that night's code under the promotion role,
    and the job refuses it before any step, rather than let a later tightening be skipped.
    """
    done = run(["gh", "api", f"repos/{repo}/git/ref/heads/main", "--jq", ".object.sha"])
    return done.returncode == 0 and done.stdout.strip() == commit


def metric_data(reason: Reason | None) -> list[dict]:
    """What one run reports to the promotion check: `Ran`, and `Refused` under its reason."""
    data: list[dict] = [{"MetricName": "Ran", "Value": 1, "Unit": "Count"}]
    if reason is not None:
        data.append({
            "MetricName": "Refused", "Value": 1, "Unit": "Count",
            "Dimensions": [{"Name": "Reason", "Value": reason.value}],
        })  # fmt: skip
    return data


def which(shadow: BlobStore, now: datetime) -> int:
    """Print the release a run by hand would take while a sample is open, and its commit."""
    try:
        newest = promotion.newest_digest(shadow, [d.name for d in SHADOW.deployments], now)
        commit = promotion.deploy_commit(shadow, newest.digest)
    except (NotYet, Refused) as error:
        print(f"no release: {error}")
        return 1
    for one in newest.passed:
        print(f"passed over {one}")
    print(f"from {newest.session or 'no session that counts, so a run would wait'}")
    print(f"release {newest.digest}\ncommit {commit}")
    return 0


def main(argv: list[str], now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:
    if argv == ["--which"]:
        from ithildinruntime.adapters.s3 import S3Store

        return which(S3Store(_client("s3"), SHADOW.bucket), now())
    if len(argv) != 1:
        print("::error::Usage: promote_paper.py <owner/repo>")
        return 1
    run_id = os.environ.get("RUN", "")
    key = os.environ.get("HEALTHCHECKS_READ_KEY", "")
    commit = os.environ.get("COMMIT", "")
    if not run_id or not key or not commit:
        print(
            "::error::RUN, the run's id and attempt, COMMIT, the run's commit, or "
            "HEALTHCHECKS_READ_KEY is empty."
        )
        return 1
    reason = os.environ.get("REASON", "").strip()
    if len(reason) > REASON_LIMIT or not reason.isprintable():
        print(
            f"::error::the reason is longer than {REASON_LIMIT} characters or holds one that does "
            "not print, so the run promotes nothing. Dispatch it again with a one-line reason."
        )
        return 1
    if in_session_hours(now()):
        # Nothing is reported, so neither ending pages, and the night's slots run as usual.
        hours = f"{SESSION_TIMER.local:%H:%M} to {SESSION_STOP.local:%H:%M} New York time"
        if os.environ.get("EVENT") == "schedule":
            print(
                f"::notice::this scheduled run started inside paper's session hours, {hours} on "
                "a weekday, because GitHub delayed its slot or a person re-ran it, so it "
                "promotes nothing. The next night's slots run as usual."
            )
            return 0
        print(
            f"::error::the run falls inside paper's session hours, {hours} on a weekday, so it "
            f"promotes nothing. Dispatch it again after {SESSION_STOP.local:%H:%M}."
        )
        return 1
    if not runs_main_head(argv[0], commit):
        # Nothing is reported, so a re-run pages nothing, and the next slot starts from the head.
        print(
            "::error::the run's commit is not main's head, or GitHub did not say, so it "
            "promotes nothing. The next scheduled run starts from main's head."
        )
        return 1
    from ithildinruntime.adapters.s3 import S3Store

    s3, cloudwatch = _client("s3"), _client("cloudwatch")

    def put_pin(body: bytes) -> None:
        s3.put_object(
            Bucket=PAPER.bucket, Key=release_pin_key(), Body=body, ContentType="application/json"
        )

    def report(reason: Reason | None) -> None:
        cloudwatch.put_metric_data(Namespace=NAMESPACE, MetricData=metric_data(reason))

    return Promote(
        argv[0], run_id, S3Store(s3, SHADOW.bucket), S3Store(s3, PAPER.bucket),
        Healthchecks(key), put_pin, report, now=now, head=commit, reason=reason,
    )()  # fmt: skip


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
