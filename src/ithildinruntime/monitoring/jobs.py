"""Monitoring's alarm on a job that runs apart from a decision and has not run.

docs/design.md's `### Faults are expected, and the platform checks itself while
it runs` asks monitoring to read the age of each such job and page one past its
bound, because a ping says only that a decision finished. `JobAges` runs each
job's check at every decision and every ping-only entry, before the ping, and
pages what it finds. The daily report is the first job, and the outcome match
with the retiring check the second, as `MatchJob` says.

1. **A job says what it owes at an entry's time.** Its `late` gives `None`
   where nothing is owed or what is owed has run, a `Late` where it has not,
   and raises `Unread` where it cannot tell.
2. **Each cause pages once in a run.** The claim's key names the job and what
   it owes, so every later entry of the run that meets the same cause stays
   quiet.
3. **A check never halts monitoring's stage and never withholds a ping for
   lateness.** A job that cannot tell pages that as its own cause, and any
   other error in a check does too. A push the channel refused still withholds
   the ping, as `monitoring/ping.py` says of every page.

The daily report's check takes four steps.

1. **Which report is owed.** `SessionTable.opened_by` at the entry's time gives
   a session. Once its close has passed, as at an early close's ping-only entry
   or on a market holiday, that session owes its report. Otherwise the session
   before it does. So the bound is one session rather than a span of hours, and
   a weekend, a holiday or a half day pages nothing.
2. **Where it lives.** In shadow, paper and live a run is one session, keyed by
   its date, so the owed session's run holds a `plan.json`, and its last
   decision holds the report's result.
3. **The first session pages nothing.** A run with no stored `plan.json` owes no
   report, since the dead-man check and the session-ready check already page a
   session that never started.
4. **What counts as written.** A result with no halt that lists the report once,
   and a report whose bytes match what the result lists. A report that cannot be
   read, or whose read the store does not answer, reads as missing.

The outcome match's check reads the newest record the supervisor stored under
the entry's own run, which it writes at its start, each time the match's
position moves and at least every `MATCH_EVERY`. A record older than
`MATCH_BOUND` at the entry's time, none at all, or one that is no record this
release reads, is late. The retiring check runs in the same pass and the same
record, so the one job watches both.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import date, datetime
from typing import NamedTuple, Protocol

from ithildinruntime.core import (
    MATCH_BOUND,
    REPORT_OUTPUT,
    REPORT_STAGE,
    BlobMissing,
    BlobStore,
    CodecError,
    DecisionResult,
    Halt,
    Kind,
    MatchRecord,
    Mode,
    Plan,
    SessionTable,
    StoreError,
    code_of,
    decode,
    load_sessions,
    match_keys,
    match_prefix,
    output_key,
    page_claim_key,
    plan_key,
    result_key,
    run_part,
    sha256_of,
)

from .alarms import JOB_UNREAD, MATCH_LATE, REPORT_LATE
from .pages import Pages

__all__ = ["Job", "JobAges", "Late", "MatchJob", "ReportJob", "Unread"]


class Late(NamedTuple):
    """What a job owes and has not done: the part of its claim's key, and the page's reason."""

    name: str
    reason: str


class Unread(Exception):
    """A job that cannot tell whether it ran: the part of its claim's key, and why."""

    def __init__(self, name: str, reason: str) -> None:
        super().__init__(reason)
        self.name = name
        self.reason = reason


class Job(Protocol):
    """One job monitoring reads the age of: its alarm, and what it owes at a time."""

    name: str
    kind: Kind

    def late(self, at: datetime) -> Late | None: ...


class JobAges:
    """Each job's check at an entry, which pages each cause once in a run and never raises."""

    def __init__(self, jobs: Sequence[Job], *, pages: Pages, deployment: str, run: str) -> None:
        self._jobs = tuple(jobs)
        self._pages = pages
        self._deployment = deployment
        self._run = run

    def check(self, at: datetime) -> None:
        for job in self._jobs:
            try:
                late = job.late(at)
            except Unread as unread:
                self._unread(job, unread.name, unread.reason, at)
                continue
            except Exception as error:
                self._unread(job, "error", f"{type(error).__name__}: {error}", at)
                continue
            if late is not None:
                claim = page_claim_key(self._deployment, self._run, f"{job.name}-late-{late.name}")
                self._pages.page(job.kind(late.reason, scope=f"{job.name}:{late.name}"), claim)

    def _unread(self, job: Job, name: str, reason: str, at: datetime) -> None:
        alarm = JOB_UNREAD(
            f"monitoring cannot tell whether {job.name} ran, at the entry of "
            f"{at:%Y-%m-%dT%H:%M}Z, so it pages nothing of its age: {reason}",
            scope=f"{job.name}:{name}",
        )
        claim = page_claim_key(self._deployment, self._run, f"{job.name}-unread-{name}")
        self._pages.page(alarm, claim)


class ReportJob:
    """The daily report, owed by the session before an entry's, or by its own once closed."""

    name = "report"
    kind = REPORT_LATE

    def __init__(
        self,
        store: BlobStore,
        *,
        deployment: str,
        mode: Mode,
        sessions: Callable[[], SessionTable] = load_sessions,
    ) -> None:
        if Mode(mode) is Mode.BACKTEST:
            raise ValueError("a backtest's run spans its sessions, so no report is owed by date")
        self._store = store
        self._deployment = deployment
        self._mode = Mode(mode)
        self._sessions = sessions
        # Each session whose report was found written, so it is read once.
        self._written: set[date] = set()

    def late(self, at: datetime) -> Late | None:
        try:
            table = self._sessions()
            now = table.opened_by(at)
            owed = now if at > now.close else table.before(now.day)
        except Halt as halt:
            raise Unread(
                "calendar", f"the session table cannot say which report is owed: {halt.reason}"
            ) from None
        if owed.day in self._written:
            return None
        run = run_part(self._mode, owed.day, owed.day)
        key = plan_key(self._deployment, run)
        try:
            data = self._store.get(key)
        except BlobMissing:
            # The deployment's first session, or one that never started, which other checks page.
            return None
        except StoreError as error:
            raise Unread(f"plan-{run}", f"{key} could not be read: {code_of(error)}") from None
        try:
            plan = decode(data, Plan)
        except CodecError as error:
            raise Unread(f"plan-{run}", f"{key} is no plan this release reads: {error}") from None
        if not plan.decisions:
            return None
        last = max(d.at for d in plan.decisions)
        why = self._missing(run, last)
        if why is None:
            self._written.add(owed.day)
            return None
        return Late(
            owed.day.isoformat(),
            f"the daily report of the session of {owed.day.isoformat()} is missing at the "
            f"entry of {at:%Y-%m-%dT%H:%M}Z, one session past its bound: {why}",
        )

    def _missing(self, run: str, last: datetime) -> str | None:
        """Why the report at the decision `last` of `run` reads as missing, or `None`."""
        key = result_key(self._deployment, run, last, REPORT_STAGE)
        try:
            found = decode(self._store.get(key), DecisionResult)
        except BlobMissing:
            return f"{key} is not stored"
        except StoreError as error:
            return f"{key} could not be read: {code_of(error)}"
        except CodecError as error:
            return f"{key} is no decision result: {error}"
        if found.header.decision_at != last:
            return f"{key} names the decision at {found.header.decision_at.isoformat()}"
        if found.halt is not None:
            return f"{key} holds a halt: {found.halt.reason}"
        want = output_key(self._deployment, run, last, REPORT_STAGE, REPORT_OUTPUT)
        listed = [ref for ref in found.outputs if ref.key == want]
        if len(listed) != 1:
            return f"{key} lists {want} {len(listed)} times, not once"
        try:
            data = self._store.get(want)
        except BlobMissing:
            return f"{want} is not stored"
        except StoreError as error:
            return f"{want} could not be read: {code_of(error)}"
        if sha256_of(data) != listed[0].sha256:
            return f"{want} does not hold the bytes {key} lists"
        return None


class MatchJob:
    """The outcome match and the retiring check, whose newest record of the run is owed."""

    name = "match"
    kind = MATCH_LATE

    def __init__(self, store: BlobStore, *, deployment: str, run: str) -> None:
        self._store = store
        self._deployment = deployment
        self._run = run

    def late(self, at: datetime) -> Late | None:
        prefix = match_prefix(self._deployment, self._run)
        try:
            keys = match_keys(self._store.list(prefix, None), prefix)
        except StoreError as error:
            raise Unread("records", f"{prefix} could not be listed: {code_of(error)}") from None
        if not keys:
            return Late(
                "none",
                f"the outcome match has stored no record of {self._run} by the entry of "
                f"{at:%Y-%m-%dT%H:%M}Z, so nothing judges whether each request ended in an "
                "outcome, and the retiring check has not run",
            )
        key = keys[-1]
        try:
            record = decode(self._store.get(key), MatchRecord)
        except BlobMissing:
            # A listed record no read finds is gone or not yet readable, which the next entry reads.
            raise Unread("record", f"{key} was listed and could not be read") from None
        except StoreError as error:
            raise Unread("record", f"{key} could not be read: {code_of(error)}") from None
        except CodecError as error:
            return Late("unreadable", f"{key} is no match record this release reads: {error}")
        if at - record.ran_at <= MATCH_BOUND:
            return None
        minutes = int((at - record.ran_at).total_seconds() // 60)
        return Late(
            record.ran_at.strftime("%Y%m%dT%H%M%SZ"),
            f"the outcome match and the retiring check last ran at "
            f"{record.ran_at:%Y-%m-%dT%H:%M}Z, {minutes} minutes before the entry of "
            f"{at:%Y-%m-%dT%H:%M}Z, past their bound of {int(MATCH_BOUND.total_seconds() // 60)} "
            f"minutes, having judged through journal entry {record.through}",
        )
