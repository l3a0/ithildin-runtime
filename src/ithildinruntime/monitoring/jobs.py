"""Monitoring's alarm on a job that runs apart from a decision and has not run.

docs/design.md's `### Faults are expected, and the platform checks itself while
it runs` asks monitoring to read the age of each such job and page one past its
bound, because a ping says only that a decision finished. `JobAges` runs each
job's check at every decision and every ping-only entry, before the ping, and
pages what it finds. The daily report is the first job, the outcome match
with the retiring check the second, as `MatchJob` says, the timed lone-leg check
the third, as `LoneLegJob` says, and the comparison with a replay the fourth, as
`ReplayJob` says.

1. **A job says what it owes at an entry's time.** Its `late` gives `None`
   where nothing is owed or what is owed has run, a `Late` where it has not,
   and raises `Unread` where it cannot tell. A job that can owe several at once
   gives them all in an `Owed`, so one it cannot tell of hides no other.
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
position or what the retiring check found moves and at least every
`MATCH_EVERY`. A record older than `MATCH_BOUND` at the entry's time, none at
all, or one that is no record this release reads, is late. The retiring check
runs in the same pass and the same record, so the one job watches both.

The timed lone-leg check's works the same way, over the records execution stores
under the entry's own run at least every `LONE_LEG_EVERY`, held to
`LONE_LEG_BOUND`. The check stores no record of a run that could not read the
journal, so such a run counts as none. A record the store does not give, or a
folder it does not list, is late too, rather than one monitoring cannot tell of.

On a full day no entry comes after the close, when a leg filled at it comes due. So the
same job also judges the session closed before the entry's own, whose newest
record must be no older than `LONE_LEG_MOST` past its close, the latest a leg
filled there can come due. The run stops at least 10 minutes after that. A
session with no record at all is not judged, since its own entries paged that,
and neither is one whose plan held no decision. One instance's record answers
for both, as for the match.

The comparison's check runs on shadow and on paper, outside the comparison
itself, which pages nothing where it never ran. It takes four steps.

1. **Which sessions it checks.** It walks back day by day from the day before
   the entry's own run, which keys a run by its date, to the newest run in which
   monitoring stored a result with no halt or a ping-only record, that run
   included. So each session is checked by the next run in which monitoring
   works, and a session skipped between two compared ones still alerts. A halt
   there proves nothing, because the supervisor writes one for every stage of a
   run it halts. A session's own run never checks it, because the comparison
   runs after the last decision's entry.
2. **Where the walk stops.** It goes back `REPLAY_LOOK_BACK` at most, so a new
   deployment's first run ends its search. It also stops once the store has not
   answered for `_MOST_UNREAD` plans, each of which has alerted, and a later
   entry walks again. A plan that was read and holds no plan alerts and stops
   nothing, since no later entry would read it either.
3. **What owes a result.** A run whose `plan.json` holds a decision, one with
   every strategy off included. A day with no plan held no run, and a plan that
   cannot be read alerts rather than reading as no session.
4. **What counts as one.** A result at the plan's last decision, with no halt,
   that lists the comparison once, and a comparison whose bytes match. An
   absent, empty, halted or unreadable one is late. Its reason quotes no halt
   and no stored value, since paper's could name an order.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta
from typing import NamedTuple, Protocol

from ithildinruntime.core import (
    LONE_LEG_BOUND,
    LONE_LEG_MOST,
    MATCH_BOUND,
    MONITORING_STAGE,
    REPLAY_OUTPUT,
    REPLAY_STAGE,
    REPORT_OUTPUT,
    REPORT_STAGE,
    BlobMissing,
    BlobStore,
    CodecError,
    DecisionResult,
    Halt,
    Kind,
    LoneLegRun,
    MatchRecord,
    Mode,
    Plan,
    SessionTable,
    StoreError,
    code_of,
    decode,
    load_sessions,
    lone_leg_prefix,
    match_keys,
    match_prefix,
    output_key,
    page_claim_key,
    ping_entry_key,
    plan_key,
    result_key,
    run_part,
    sha256_of,
)

from .alarms import JOB_UNREAD, LONE_LEG_CHECK_LATE, MATCH_LATE, REPLAY_LATE, REPORT_LATE
from .pages import Pages

__all__ = [
    "REPLAY_LOOK_BACK",
    "Job",
    "JobAges",
    "Late",
    "LoneLegJob",
    "MatchJob",
    "Owed",
    "ReplayJob",
    "ReportJob",
    "Unread",
]

# How far back the comparison's check looks for a run in which monitoring worked. No session
# reaches it while monitoring works, and past it the dead-man check has paged each one.
REPLAY_LOOK_BACK = timedelta(days=31)
# The plans the store may leave unanswered at one entry before the walk stops, so a store that
# answers nothing holds the entry's ping for a few reads rather than for a month of them.
_MOST_UNREAD = 3


class Late(NamedTuple):
    """What a job owes and has not done: the part of its claim's key, and the page's reason."""

    name: str
    reason: str


class Unread(Exception):
    """A job that cannot tell whether it ran: the part of its claim's key, and why.

    `unanswered` says the store gave no answer, so a later read may.
    """

    def __init__(self, name: str, reason: str, *, unanswered: bool = False) -> None:
        super().__init__(reason)
        self.name = name
        self.reason = reason
        self.unanswered = unanswered


class Owed(NamedTuple):
    """Everything a job owes at once, and everything it cannot tell of."""

    late: tuple[Late, ...]
    unread: tuple[Unread, ...]


class Job(Protocol):
    """One job monitoring reads the age of: its alarm, and what it owes at a time."""

    name: str
    kind: Kind

    def late(self, at: datetime) -> Late | Owed | None: ...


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
                found = job.late(at)
            except Unread as unread:
                self._unread(job, unread.name, unread.reason, at)
                continue
            except Exception as error:
                self._unread(job, "error", f"{type(error).__name__}: {error}", at)
                continue
            if not isinstance(found, Owed):
                found = Owed(() if found is None else (found,), ())
            for late in found.late:
                claim = page_claim_key(self._deployment, self._run, f"{job.name}-late-{late.name}")
                self._pages.page(job.kind(late.reason, scope=f"{job.name}:{late.name}"), claim)
            for unread in found.unread:
                self._unread(job, unread.name, unread.reason, at)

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
        plan = _planned(self._store, self._deployment, run)
        # No plan is the deployment's first session, or one that never started, which other
        # checks page.
        if plan is None or not plan.decisions:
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
        why = _lacks(self._store, self._deployment, run, last, REPORT_STAGE, REPORT_OUTPUT)
        if why is None:
            return None
        return f"{why.said}: {why.quoted}" if why.quoted else why.said


def _planned(store: BlobStore, deployment: str, run: str) -> Plan | None:
    """The plan of `run`, or `None` where it holds none. One nobody can read is `Unread`."""
    key = plan_key(deployment, run)
    try:
        return decode(store.get(key), Plan)
    except BlobMissing:
        return None
    except StoreError as error:
        raise Unread(f"plan-{run}", f"{key} could not be read: {code_of(error)}") from None
    except CodecError as error:
        raise Unread(f"plan-{run}", f"{key} is no plan this release reads: {error}") from None


class MatchJob:
    """The outcome match and the retiring check, whose newest record of the run is owed."""

    name = "match"
    kind = MATCH_LATE

    def __init__(self, store: BlobStore, *, deployment: str, run: str) -> None:
        self._store = store
        self._deployment = deployment
        self._run = run

    def late(self, at: datetime) -> Late | None:
        record = _newest(self._store, match_prefix(self._deployment, self._run), MatchRecord)
        if record is None:
            return Late(
                "none",
                f"the outcome match has stored no record of {self._run} by the entry of "
                f"{at:%Y-%m-%dT%H:%M}Z, so nothing judges whether each request ended in an "
                "outcome, and the retiring check has not run",
            )
        if isinstance(record, Late):
            return record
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


class LoneLegJob:
    """Execution's timed lone-leg check, owed by the entry's own run and by the session before."""

    name = "lone-leg"
    kind = LONE_LEG_CHECK_LATE

    def __init__(
        self,
        store: BlobStore,
        *,
        deployment: str,
        run: str,
        sessions: Callable[[], SessionTable] = load_sessions,
    ) -> None:
        self._store = store
        self._deployment = deployment
        self._run = run
        self._sessions = sessions
        # Each session found to have outlasted its close, so it is read once.
        self._outlasted: set[date] = set()

    def late(self, at: datetime) -> Owed:
        late, unread = [self._own(at)], []
        try:
            late.append(self._before(at))
        except Unread as error:
            unread.append(error)
        return Owed(tuple(found for found in late if found is not None), tuple(unread))

    def _own(self, at: datetime) -> Late | None:
        """What the entry's own run owes, a record no older than `LONE_LEG_BOUND`."""
        found = self._last(self._run)
        if found is None:
            return Late(
                "none",
                f"execution's timed lone-leg check has stored no record of {self._run} by the "
                f"entry of {at:%Y-%m-%dT%H:%M}Z, so nothing pages a lone leg before the read "
                "after the close",
            )
        if isinstance(found, Late):
            return found
        if at - found.ran_at <= LONE_LEG_BOUND:
            return None
        minutes = int((at - found.ran_at).total_seconds() // 60)
        return Late(
            found.ran_at.strftime("%Y%m%dT%H%M%SZ"),
            f"execution's timed lone-leg check last ran at {found.ran_at:%Y-%m-%dT%H:%M}Z, "
            f"{minutes} minutes before the entry of {at:%Y-%m-%dT%H:%M}Z, past its bound of "
            f"{int(LONE_LEG_BOUND.total_seconds() // 60)} minutes, having judged through journal "
            f"entry {found.through}",
        )

    def _before(self, at: datetime) -> Late | None:
        """What the last session closed before the entry owes, a record past its close."""
        try:
            table = self._sessions()
            now = table.opened_by(at)
            # On a day with no session, the latest one opened is before the entry's own run.
            owed = table.before(now.day) if now.day.isoformat() == self._run else now
        except Halt as halt:
            raise Unread(
                "calendar", f"the session table cannot say which session closed: {halt.reason}"
            ) from None
        if owed.day in self._outlasted:
            return None
        run, due = owed.day.isoformat(), owed.close + LONE_LEG_MOST
        found = self._last(run)
        # A run with no record at all paged so at its own entries, or its release had no check.
        if found is None or (isinstance(found, LoneLegRun) and found.ran_at >= due):
            self._outlasted.add(owed.day)
            return None
        plan = _planned(self._store, self._deployment, run)
        if plan is None or not plan.decisions:
            return None
        if isinstance(found, Late):
            return Late(f"{run}-{found.name}", found.reason)
        return Late(
            f"{run}-close",
            f"execution's timed lone-leg check of {run} last ran at "
            f"{found.ran_at:%Y-%m-%dT%H:%M}Z, and a leg filled at that session's close could come "
            f"due as late as {due:%Y-%m-%dT%H:%M}Z, so the check judged no lone leg of it after "
            "its last run",
        )

    def _last(self, run: str) -> LoneLegRun | Late | None:
        """The newest record of `run`. One nobody can read is late, since design.md reads a last
        run nobody can read as past its bound."""
        try:
            return _newest(self._store, lone_leg_prefix(self._deployment, run), LoneLegRun)
        except Unread as unread:
            return Late(
                unread.name,
                "the last run of execution's timed lone-leg check cannot be read, so it reads as "
                f"past its bound: {unread.reason}",
            )


def _newest[T: (MatchRecord, LoneLegRun)](
    store: BlobStore, prefix: str, kind: type[T]
) -> T | Late | None:
    """The newest record of `kind` under `prefix`, `None` for none, or why it is no record.

    It raises `Unread` where the store does not say.
    """
    try:
        keys = match_keys(store.list(prefix, None), prefix)
    except StoreError as error:
        raise Unread("records", f"{prefix} could not be listed: {code_of(error)}") from None
    if not keys:
        return None
    key = keys[-1]
    try:
        return decode(store.get(key), kind)
    except BlobMissing:
        # A listed record no read finds is gone or not yet readable, which the next entry reads.
        raise Unread("record", f"{key} was listed and could not be read") from None
    except StoreError as error:
        raise Unread("record", f"{key} could not be read: {code_of(error)}") from None
    except CodecError as error:
        return Late("unreadable", f"{key} is no {kind.__name__} this release reads: {error}")


class ReplayJob:
    """The comparison with a replay, owed by each session since monitoring last worked."""

    name = "replay"
    kind = REPLAY_LATE

    def __init__(self, store: BlobStore, *, deployment: str, run: str) -> None:
        self._store = store
        self._deployment = deployment
        self._own = date.fromisoformat(run)
        # Each earlier day's plan once read, `None` where it holds no run, and what each settled.
        self._plans: dict[date, Plan | None] = {}
        self._monitored: dict[date, bool] = {}
        self._written: set[date] = set()

    def late(self, at: datetime) -> Owed:
        late: list[Late] = []
        unread: list[Unread] = []
        unanswered = 0
        for back in range(1, REPLAY_LOOK_BACK.days + 1):
            day = self._own - timedelta(days=back)
            try:
                plan = self._plan(day)
            except Unread as error:
                unread.append(error)
                unanswered += error.unanswered
                if unanswered == _MOST_UNREAD:
                    break
                continue
            if plan is None:
                continue
            if (why := self._missing(day, plan)) is not None:
                late.append(
                    Late(
                        day.isoformat(),
                        f"the session of {day.isoformat()} has no result of its comparison with "
                        f"its replay at the entry of {at:%Y-%m-%dT%H:%M}Z, in a later run, so "
                        f"nothing says its orders match: {why}",
                    )
                )
            if self._ran(day, plan):
                break
        return Owed(tuple(reversed(late)), tuple(reversed(unread)))

    def _plan(self, day: date) -> Plan | None:
        """The plan of the run on `day`, or `None` where no run started."""
        if day in self._plans:
            return self._plans[day]
        key = plan_key(self._deployment, day.isoformat())
        name = f"plan-{day.isoformat()}"
        try:
            plan = decode(self._store.get(key), Plan)
        except BlobMissing:
            plan = None
        except StoreError as error:
            why = f"{key} could not be read: {code_of(error)}"
            raise Unread(name, why, unanswered=True) from None
        except CodecError:
            raise Unread(name, f"{key} is no plan this release reads") from None
        self._plans[day] = plan
        return plan

    def _missing(self, day: date, plan: Plan) -> str | None:
        """Why the session of `day` reads as not compared, or `None` where it is or owes none."""
        if day in self._written or not plan.decisions:
            return None
        run, last = day.isoformat(), max(d.at for d in plan.decisions)
        why = _lacks(self._store, self._deployment, run, last, REPLAY_STAGE, REPLAY_OUTPUT)
        if why is None:
            self._written.add(day)
            return None
        return why.said

    def _ran(self, day: date, plan: Plan) -> bool:
        """Whether monitoring itself stored a result or a ping-only record in the run on `day`.

        A result that holds a halt may be the supervisor's, which writes one for
        each stage of a run it halts, so it reads as no. So does one that cannot
        be read. Each such no only makes the walk check more.
        """
        if day in self._monitored:
            return self._monitored[day]
        run = day.isoformat()
        try:
            ran = any(
                self._holds(result_key(self._deployment, run, d.at, MONITORING_STAGE), halted=False)
                for d in reversed(plan.decisions)
            ) or any(
                self._holds(ping_entry_key(self._deployment, run, ping)) for ping in plan.pings
            )
        except StoreError:
            return False
        self._monitored[day] = ran
        return ran

    def _holds(self, key: str, *, halted: bool = True) -> bool:
        """Whether the store holds a blob at `key`, which `halted` lets be a halt's result."""
        try:
            if halted:
                self._store.head(key)
                return True
            return decode(self._store.get(key), DecisionResult).halt is None
        except (BlobMissing, CodecError):
            return False


class _Lack(NamedTuple):
    """Why a stage's one output reads as missing, and what the stored value itself said."""

    said: str
    quoted: str = ""


def _lacks(
    store: BlobStore, deployment: str, run: str, last: datetime, stage: str, output: str
) -> _Lack | None:
    """Why `stage`'s `output` at the decision `last` of `run` reads as missing, or `None`."""
    key = result_key(deployment, run, last, stage)
    try:
        found = decode(store.get(key), DecisionResult)
    except BlobMissing:
        return _Lack(f"{key} is not stored")
    except StoreError as error:
        return _Lack(f"{key} could not be read: {code_of(error)}")
    except CodecError as error:
        return _Lack(f"{key} is no decision result", str(error))
    if found.header.decision_at != last:
        return _Lack(f"{key} names the decision at {found.header.decision_at.isoformat()}")
    if found.halt is not None:
        return _Lack(f"{key} holds a halt", found.halt.reason)
    want = output_key(deployment, run, last, stage, output)
    listed = [ref for ref in found.outputs if ref.key == want]
    if len(listed) != 1:
        return _Lack(f"{key} lists {want} {len(listed)} times, not once")
    try:
        data = store.get(want)
    except BlobMissing:
        return _Lack(f"{want} is not stored")
    except StoreError as error:
        return _Lack(f"{want} could not be read: {code_of(error)}")
    if sha256_of(data) != listed[0].sha256:
        return _Lack(f"{want} does not hold the bytes {key} lists")
    return None
