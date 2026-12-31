"""The daily report: what the session left, read after the close, and written once a session.

docs/design.md's `### A result is measured against the risk it took, and size
answers to what the owner can bear` asks for a report every session, halted or
not, and monitoring's own alarm when one is missing, which `monitoring/jobs.py`
raises. Monitoring's stage runs before the read after the close, so the report
is a stage of its own, `monitoring/report`, in the row after the close's. Its
handler works in this order.

1. A decision that is not its session's last in the plan stores an empty
   result, as the close does, so the supervisor's stop waits for the report as
   it waits for the close.
2. At the session's last decision it reads the close's result, a halt
   included, and the `after_close.json` that result lists.
3. It reads the account's journal, with no writer, and the session's last
   decision's stored inputs, and works out the five figures below. The
   journal is read as far as the entry before the first one built at or after
   the first decision of a later session of the plan. A backtest's next session
   starts once the close has its result, so its entries may already be there
   when this report reads.
   Without that end, how fast each worker ran would decide the figures.
4. It writes the report, created once, so a redelivered event or a second
   attempt finds the first one's and writes nothing new.
5. It pages each figure the stored report shows as missing and paging, which is
   an earlier attempt's where one stood, and its own halt, since monitoring's
   stage never reads this row's result. Only a store that refuses the write
   leaves no report.
6. It reads on to the journal's newest entry where a figure stopped partway,
   and pages what `journal.Comparison` found of the checkpoints. That read is
   the only one that asks for every entry by its own key once a start folds
   from checkpoints, so it runs whatever the figures and the report do, and it
   costs neither anything. A wrong checkpoint, and an entry the journal lost or
   changed, each page under a claim that outlives every run, since nobody can
   delete the one or put the other back. More than `UNCOVERED_LIMIT`
   entries in no good checkpoint page each session but on a backtest, whose
   supervisor writes none.

The five figures each show on the report and page nothing of their own.

1. **Each lone leg** the session's decisions left, from `journal.lone_legs`,
   the function the close's alarm reads, and after them each closing strategy
   that still holds something, from `journal.open_closes`. Where the
   close's read halted, the journal may lack the closing auction's fills, and
   the report's `close_halt` says so beside it.
2. **Each open position's worst loss**, as `core.worst_loss` counts it, as a
   share of the account's value at the same marks. The marks are `core.mark`
   over data's snapshot at the session's last decision, with that decision's
   time as `now`. The stress move is recover's stored caps held to the tracked
   records, with the risk stage's stored constraints.
3. **The fall of the account's value from its peak**, over the valuation the
   gate checked each session against, which the session's earliest recover that
   stored one stored and every later one copied, and the report's own value at
   those marks.
   The report records the peak of the stored valuations, so the next one reads
   only those stored since. A report that cannot read the previous one rebuilds
   the peak from the session of the journal's `opening` entry, and says so.
4. **Each open position held past the stress move's window**, which is
   `core.STRESS_WINDOW` session closes after the session of its opening
   `sending`.
5. **Each closed result below -1R before cost** that closed after the journal
   entry the previous report read through, or every one where that report
   cannot be read, read another account's journal or shows its closed results
   missing, which may repeat one and never drops one. A result whose
   initial risk is missing shows with its R multiple missing.

A figure it cannot compute shows as missing, with why, on a report that still
completes. On a backtest or on shadow, a figure missing by construction pages
nobody: the journal holds no `opening` entry, or recover stored the halt that
shadow builds no broker, which only a release from before #207 or a shadow run
handed faults stores. Any other cause pages, and the halt behind each of the
two already pages through monitoring's halt route.

Reading the journal reads the release test's blobs where a `clear` names an
unmatched entry or a fill in dispute, and the owner's confirmation of each
`outside_fill`.
Monitoring's role reads them on shadow and on paper, for this report and for
the replay of each decision. Where a role reads none of them, such a journal
leaves each figure that needs the book missing, which pages.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Protocol

from ithildinruntime.core import (
    AFTER_CLOSE_OUTPUT,
    CAPS_OUTPUT,
    CLOSE_STAGE,
    CONSTRAINTS_OUTPUT,
    DATA_STAGE,
    RECOVER_STAGE,
    REPORT_OUTPUT,
    REPORT_STAGE,
    RISK_STAGE,
    SHADOW_NO_BROKER,
    STRESS_WINDOW,
    VALUATION_OUTPUT,
    AfterClose,
    Alarm,
    BlobRef,
    Book,
    CodecError,
    Constraints,
    DecisionResult,
    Halt,
    HardCaps,
    InstrumentId,
    JournalEntry,
    Mode,
    Money,
    Patient,
    Progress,
    Rate,
    SessionTable,
    StageDecision,
    StageKind,
    StageRun,
    Storage,
    StoreError,
    StressRecords,
    Valuation,
    code_of,
    encode,
    fall_from_peak,
    held,
    hold_to_record,
    journal_page_claim_key,
    load_sessions,
    mark,
    output_key,
    page_claim_key,
    places,
    plan_key,
    position,
    quotient,
    read_plan,
    result_key,
    rounded,
    run_part,
    sha256_of,
    worst_loss,
    worth,
)
from ithildinruntime.core.switch import pull_step
from ithildinruntime.journal import (
    Comparison,
    Journal,
    View,
    lone_legs,
    open_closes,
    planned_orders,
)
from ithildinruntime.journal.initial_risk import Position, positions, result_before_cost

from .alarms import (
    CHECKPOINT_WRONG,
    CHECKPOINTS_BEHIND,
    JOURNAL_MOVED,
    JOURNAL_MOVED_ENTRY,
    REPORT_FIGURE,
    REPORT_HALT,
)
from .pages import Pages
from .stage import halt_digest

__all__ = [
    "CLOSED",
    "FALL",
    "LONE_LEGS",
    "PAST_WINDOW",
    "RECONCILIATION",
    "UNCOVERED_LIMIT",
    "WORST_LOSS",
    "ClosedResult",
    "DailyReport",
    "FallFigure",
    "Gap",
    "LoneLeg",
    "Missing",
    "PastWindow",
    "Peak",
    "ReportStage",
    "WorstLoss",
]

# Format 2 adds the five figures read from the journal, and what the next report carries.
_FORMAT = 2
# The name the report gives each figure where it shows it missing, which a page's claim names.
RECONCILIATION = "reconciliation"
LONE_LEGS = "lone-legs"
WORST_LOSS = "worst-loss"
FALL = "fall"
PAST_WINDOW = "past-window"
CLOSED = "closed-results"
_JOURNAL_FIGURES = (LONE_LEGS, WORST_LOSS, FALL, PAST_WINDOW, CLOSED)
# How many entries may sit in no good checkpoint before the report pages. A start reads each from
# its own key, and by estimate reads 5,800 in the 30 seconds the host's watchdog allows, so past
# this about 20 trading days are left. An ordinary day at ten times the load reaches 2,050.
UNCOVERED_LIMIT = 2_500
# The modes where a figure missing by construction pages nobody.
_QUIET = frozenset({Mode.BACKTEST, Mode.SHADOW})


class _Item(Protocol):
    decision_at: datetime


@dataclass(frozen=True)
class Missing:
    """A figure the report could not compute, why, and whether that pages.

    `pages` is false only for a figure missing by construction on a backtest or
    on shadow.
    """

    figure: str
    why: str
    pages: bool


@dataclass(frozen=True)
class LoneLeg:
    """A pair left with one leg, or a closing strategy that still holds something.

    `scope` is the pair's first leg's client order id, or the strategy, and
    `reason` is the one the read after the close pages.
    """

    scope: str
    reason: str


@dataclass(frozen=True)
class WorstLoss:
    """One strategy's open position: its loss under the stress move, and that as a share of V."""

    strategy: str
    loss: Money
    share: Rate


@dataclass(frozen=True)
class Peak:
    """The highest value the stored valuations reached, and the earliest session it stood at."""

    session: date
    value: Money


@dataclass(frozen=True)
class Gap:
    """A session with no stored valuation, and why."""

    session: date
    why: str


@dataclass(frozen=True)
class FallFigure:
    """The fall of the account's value from its peak.

    - `peak` is the highest of the stored valuations and the report's own value.
    - `share` is the fall from it to the report's own value, over the peak.
    - `gaps` names each session read whose valuation is not stored, beside the
      fall, and pages nothing.
    - `rebuilt` says why the peak was read from the account's opening rather
      than carried from the previous report, or is `None` where it was carried.
    """

    peak: Peak
    share: Rate
    gaps: tuple[Gap, ...]
    rebuilt: str | None


@dataclass(frozen=True)
class PastWindow:
    """An open position held past the stress move's window.

    `opened` is the session of its opening `sending`, and `closes` the session
    closes since.
    """

    strategy: str
    opened: date
    closes: int


@dataclass(frozen=True)
class ClosedResult:
    """A closed position's result before cost, and its R multiple.

    `opened` and `closed` are the numbers of the entries that opened and closed
    it. `r` is the result over the position's initial risk, or `None` where the
    initial risk is missing.
    """

    strategy: str
    opened: int
    closed: int
    result: Money
    r: Rate | None


@dataclass(frozen=True)
class DailyReport:
    """One session's report.

    - `session` is the session it reports.
    - `account` is the account whose journal the figures read, or `None` where
      the worker named none. A next report reads this one's entry and peak only
      where it reads the same account.
    - `close_halt` is the reason the read after the close halted, or `None`
      where it did not. Where it halted, the journal the figures read may lack
      the closing auction's fills.
    - `after_close` is what that read found of the session's orders, or `None`
      where it halted or its file could not be read.
    - `missing` names each figure the report could not compute.
    - `read_through` is the number of the journal entry the figures read
      through, which the next report lists closed results after where this
      one's closed results are shown, or `None` where the journal could not be
      read.
    - `peak` is the highest stored valuation, which the next report carries, or
      `None` where it could not be read.
    - `value` is the account's value at the session's last decision's marks, as
      at that decision, which is shown and never carried.
    - `closed_after` is the entry the closed results are listed after, or
      `None` where the previous report could not be read, read another
      account's journal or shows its closed results missing, so every closed
      result the journal holds is listed.
    - Each figure is `None` where `missing` names it, except that
      `lone_legs` still lists the legs found where only the closes could not be
      read.
    """

    session: date
    account: str | None
    close_halt: str | None
    after_close: AfterClose | None
    missing: tuple[Missing, ...]
    read_through: int | None
    peak: Peak | None
    value: Money | None
    lone_legs: tuple[LoneLeg, ...] | None
    worst_losses: tuple[WorstLoss, ...] | None
    fall: FallFigure | None
    past_window: tuple[PastWindow, ...] | None
    closed_after: int | None
    closed_results: tuple[ClosedResult, ...] | None


_MONEY = places(WorstLoss, "loss")
_RATE = places(WorstLoss, "share")
_NO_FIGURES: dict[str, object] = {
    "read_through": None,
    "peak": None,
    "value": None,
    "lone_legs": None,
    "worst_losses": None,
    "fall": None,
    "past_window": None,
    "closed_after": None,
    "closed_results": None,
}


class _Previous:
    """What the report reads of the previous session's report, or why it cannot."""

    def __init__(self, report: DailyReport | None, why: str | None) -> None:
        self.report = report
        self.why = why


class ReportStage:
    """The handler the receive loop calls for the daily report.

    `decisions` is every decision time of the plan, which tells a session's last
    decision from the others. An empty one makes every decision its session's
    last. `storage` and `account` give the journal the figures read, and
    `records` the tracked stress records the worst loss holds the caps to.
    `tell` takes a line where a read of the journal is tried again.
    """

    def __init__(
        self,
        storage: Storage,
        *,
        pages: Pages,
        stage: str,
        kind: StageKind,
        decisions: Iterable[datetime],
        deployment: str,
        run: str,
        release: str,
        config_hashes: Mapping[str, str],
        account: str | None,
        mode: Mode,
        records: StressRecords,
        tell: Callable[[str], None] | None = None,
    ) -> None:
        self._storage = storage
        self._tell = tell
        self._pages = pages
        self._decisions = tuple(decisions)
        self._deployment = deployment
        self._plan_run = run
        self._account = account
        self._mode = Mode(mode)
        self._records = records
        self._run = StageRun(
            storage,
            format=_FORMAT,
            stage=stage,
            kind=kind,
            deployment=deployment,
            run=run,
            release=release,
            config_hashes=config_hashes,
        )

    def __call__(self, item: _Item, report: Progress) -> DecisionResult:
        at = item.decision_at
        decision = self._run.decision(at, report)
        account = self._account
        # One store for every read of the journal, whose deadline they share, since a report that
        # a dropped read left short is stored for good.
        reads = self._storage.patient(tell=self._tell)
        read = None if account is None else Comparison(Journal(reads, account))
        try:
            sessions = load_sessions()
            session = sessions.opened_by(at)
            if any(d > at and sessions.opened_by(d) == session for d in self._decisions):
                # The session's last decision writes the report, so this one writes nothing.
                return decision.done()
            try:
                # A report an earlier attempt stored stands, and its figures are the ones paged.
                kept = decision.keep(
                    REPORT_OUTPUT,
                    DailyReport,
                    self._report(decision, sessions, session.day, at, reads, read, report),
                )
            finally:
                # Whatever the report did, since no other check reads every entry.
                if read is not None:
                    report()
                    self._page_journal(read, session.day)
            written, ref = kept.entry, kept.ref
        except Halt as halt:
            # Monitoring's stage never reads this row's result, so its halt pages here.
            alarm = REPORT_HALT(
                f"the daily report stored a halt at the decision of {at:%Y-%m-%dT%H:%M}Z, so "
                f"no report of that session is written: {halt.reason}",
                scope=f"report:{halt_digest(halt.reason)}",
            )
            name = f"report-halt-{halt_digest(halt.reason)}"
            self._pages.page(alarm, page_claim_key(self._deployment, self._plan_run, name))
            return decision.halted(halt)
        for gap in written.missing:
            if not gap.pages:
                continue
            alarm = REPORT_FIGURE(
                f"the daily report of {written.session.isoformat()} shows its {gap.figure} "
                f"missing, and is written all the same: {gap.why}",
                scope=f"{gap.figure}:{written.session.isoformat()}",
            )
            name = f"report-figure-{gap.figure}-{written.session.isoformat()}"
            self._pages.page(alarm, page_claim_key(self._deployment, self._plan_run, name))
        return decision.done(ref)

    def _page_journal(self, read: Comparison, day: date) -> None:
        """Read the rest of the journal, and page what its checkpoints or its entries showed."""
        account = self._account
        assert account is not None
        read.finish()
        for moved in read.moved:
            alarm = JOURNAL_MOVED(
                f"journal {account} no longer reads as it was written, so the book may lack a "
                f"fill or an order: {moved.why}. Pull the account's kill switch now with "
                f"{pull_step(account, JOURNAL_MOVED_ENTRY)} from a checkout of current main, "
                "compare the account's positions and orders with the broker's, and tell the owner. "
                "A start that folds an older entry "
                "from its checkpoint does not halt on this",
                scope=f"{account}:{moved.seq}",
            )
            self._page_once(alarm, f"entry-{moved.seq}")
        for last in read.wrong:
            # A journal that ends before it may have lost its newest entries, and a page an earlier
            # day sent while it did not says nothing of that. So each has a claim of its own.
            past = last > read.through
            ends = (
                f". The journal ends at entry {read.through}, before it, so compare the account's "
                "positions and orders with the broker's"
                if past
                else ""
            )
            alarm = CHECKPOINT_WRONG(
                f"the checkpoint of journal {account} at entry {last} fails a reader's check. No "
                "start uses it, and each reads its entries from their own keys. Nobody can "
                "delete it. Find what wrote it, since the supervisor stores "
                f"none that fails a start's check{ends}",
                scope=f"{account}:{last}",
            )
            self._page_once(alarm, f"checkpoint-{last}{'-past-the-end' if past else ''}")
        behind = read.listed and read.uncovered > UNCOVERED_LIMIT
        if behind and self._mode is not Mode.BACKTEST:
            alarm = CHECKPOINTS_BEHIND(
                f"{read.uncovered} entries of journal {account} sit in no checkpoint the report "
                f"could read that holds exactly them, past the {UNCOVERED_LIMIT} allowed, so a "
                "start may read each from its own key. The supervisor stores each after it has "
                "stored a run's stop, so read what it wrote at the last stop, as this page's row "
                "says",
                scope=f"{account}:{day.isoformat()}",
            )
            name = f"checkpoints-behind-{day.isoformat()}"
            self._pages.page(alarm, page_claim_key(self._deployment, self._plan_run, name))

    def _page_once(self, alarm: Alarm, page: str) -> None:
        """Page `alarm` under a claim that outlives every run, so no later session repeats it."""
        assert self._account is not None
        self._pages.page(alarm, journal_page_claim_key(self._deployment, self._account, page))

    def _report(
        self,
        decision: StageDecision,
        sessions: SessionTable,
        day: date,
        at: datetime,
        reads: Patient,
        read: Comparison | None,
        report: Progress,
    ) -> DailyReport:
        """The report of the session of `day`: the reconciliation, then the journal's figures."""
        close_halt, after_close, missing = self._reconciliation(decision, day, at)
        figures = _Figures(self, decision, sessions, day, at, reads, read, report)
        return DailyReport(
            session=day,
            account=self._account,
            close_halt=close_halt,
            after_close=after_close,
            missing=(*missing, *figures.missing),
            **figures.fields,
        )

    def _reconciliation(
        self, decision: StageDecision, day: date, at: datetime
    ) -> tuple[str | None, AfterClose | None, tuple[Missing, ...]]:
        """The close's halt, or what its read found, or why the reconciliation is missing."""
        key = result_key(self._deployment, self._plan_run, at, CLOSE_STAGE)

        def missing(why: str) -> tuple[None, None, tuple[Missing, ...]]:
            return None, None, (Missing(RECONCILIATION, why, True),)

        try:
            found = self._storage.read_result(key, at)
        except Halt as halt:
            return missing(halt.reason)
        if found is None:
            return missing(f"{key} is not stored")
        decision.names(BlobRef(key, sha256_of(encode(found))))
        if found.halt is not None:
            return found.halt.reason, None, ()
        want = output_key(self._deployment, self._plan_run, at, CLOSE_STAGE, AFTER_CLOSE_OUTPUT)
        listed = [ref for ref in found.outputs if ref.key == want]
        if len(listed) != 1:
            return missing(f"{key} lists {want} {len(listed)} times, not once")
        try:
            file = self._storage.read_output(key, found, listed[0], at, AfterClose)
        except Halt as halt:
            return missing(halt.reason)
        decision.names(listed[0])
        if len(file.entries) != 1:
            return missing(f"{want} holds {len(file.entries)} entries, not one")
        return None, file.entries[0], ()

    # What the figures read of other runs and of this one.

    def _session_decisions(self, sessions: SessionTable, day: date) -> tuple[str, list[datetime]]:
        """The run that holds the session of `day`, and its decisions in that session.

        A backtest's run spans its sessions, so its own plan answers. Otherwise a
        run is one session, keyed by its date, and its stored plan answers, with
        no decision where it holds none. A plan the store refuses halts.
        """
        run = self._plan_run if self._mode is Mode.BACKTEST else run_part(self._mode, day, day)
        if run == self._plan_run:
            return run, [d for d in self._decisions if sessions.opened_by(d).day == day]
        key = plan_key(self._deployment, run)
        data = self._storage.find_blob(key)
        if data is None:
            return run, []
        try:
            plan = read_plan(data)
        except CodecError as error:
            raise Halt(f"{key} is no plan this release reads: {error}") from None
        return run, [d.at for d in plan.decisions if sessions.opened_by(d.at).day == day]

    def _previous(self, decision: StageDecision, sessions: SessionTable, day: date) -> _Previous:
        """The report of the session before `day`, or why it cannot be read."""
        try:
            before = sessions.before(day).day
            run, found = self._session_decisions(sessions, before)
            if not found:
                return _Previous(None, f"no run of {before.isoformat()} holds a decision")
            last = max(found)
            key = result_key(self._deployment, run, last, REPORT_STAGE)
            result = self._storage.read_result(key, last)
            if result is None:
                return _Previous(None, f"{key} is not stored")
            if result.halt is not None:
                return _Previous(None, f"{key} holds a halt: {result.halt.reason}")
            want = output_key(self._deployment, run, last, REPORT_STAGE, REPORT_OUTPUT)
            listed = [ref for ref in result.outputs if ref.key == want]
            if len(listed) != 1:
                return _Previous(None, f"{key} lists {want} {len(listed)} times, not once")
            file = self._storage.read_output(key, result, listed[0], last, DailyReport)
        except Halt as halt:
            return _Previous(None, halt.reason)
        if len(file.entries) != 1:
            return _Previous(None, f"{want} holds {len(file.entries)} entries, not one")
        decision.names(listed[0])
        found = file.entries[0]
        if found.account != self._account:
            # Another journal's entry numbers and peak say nothing of this one's.
            return _Previous(None, f"{want} read the journal of another account")
        return _Previous(found, None)

    def _valuation(
        self, decision: StageDecision, sessions: SessionTable, day: date
    ) -> Valuation | Gap:
        """The valuation the gate checked the session of `day` against, or the gap of none.

        It is the valuation of the session's earliest decision whose recover
        holds no halt, which every later recover of the session copies, and
        whose result must list it exactly once. Where the
        first recover stored no result or a halt, a later one built V, and this
        reads that one. A session whose run holds no decision, or none of whose
        recovers stored a valuation, is a gap, named by its first decision's
        result. It pages nothing, since that halt or the check on a session that
        never started paged on its own route. A store that refuses or does not
        answer a read halts.
        """
        run, found = self._session_decisions(sessions, day)
        if not found:
            return Gap(day, f"no run of {day.isoformat()} holds a decision")
        gap: str | None = None
        for at in sorted(found):
            key = result_key(self._deployment, run, at, RECOVER_STAGE)
            want = output_key(self._deployment, run, at, RECOVER_STAGE, VALUATION_OUTPUT)
            result = self._storage.read_result(key, at)
            if result is None:
                gap = gap or f"{key} is not stored"
                continue
            if result.halt is not None:
                gap = gap or f"{key} holds a halt: {result.halt.reason}"
                continue
            listed = [ref for ref in result.outputs if ref.key == want]
            if len(listed) != 1:
                raise Halt(f"{key} lists {want} {len(listed)} times, not once")
            file = self._storage.read_output(key, result, listed[0], at, Valuation)
            if len(file.entries) != 1:
                raise Halt(f"{want} holds {len(file.entries)} entries, not one")
            decision.names(listed[0])
            return file.entries[0]
        return Gap(day, gap or f"no recover of {day.isoformat()} stored a valuation")

    def _no_broker(self, at: datetime) -> bool:
        """Whether recover stored, at the decision `at`, the halt that shadow builds no broker."""
        if self._mode is not Mode.SHADOW:
            return False
        key = result_key(self._deployment, self._plan_run, at, RECOVER_STAGE)
        try:
            found = self._storage.read_result(key, at)
        except Halt:
            return False
        return (
            found is not None
            and found.halt is not None
            and found.halt.reason.startswith(SHADOW_NO_BROKER)
        )


def _unread(account: str, error: Halt | StoreError) -> str:
    """Why the journal could not be read: a halt's reason, or a store's error as a code names it."""
    if isinstance(error, Halt):
        return error.reason
    return f"journal {account} could not be read: {code_of(error)}"


def _up_to(
    through: int, entries: Iterable[tuple[JournalEntry, str]], report: Progress
) -> Iterator[tuple[JournalEntry, str]]:
    """`entries` through number `through`, asking for none after it, and reporting each."""
    for one in entries:
        report()
        yield one
        if one[0].seq >= through:
            return


class _Figures:
    """The five figures one report reads from the journal, and the ones it shows missing."""

    def __init__(
        self,
        stage: ReportStage,
        decision: StageDecision,
        sessions: SessionTable,
        day: date,
        at: datetime,
        reads: Patient,
        read: Comparison | None,
        report: Progress,
    ) -> None:
        self._stage = stage
        self._reads = reads
        self._report = report
        self._comparison = read
        self._decision = decision
        self._sessions = sessions
        self._day = day
        self._at = at
        self.missing: list[Missing] = []
        self.fields: dict[str, object] = dict(_NO_FIGURES)
        self._read()

    def _gap(self, figure: str, why: str, *, by_construction: bool) -> None:
        quiet = by_construction and self._stage._mode in _QUIET  # noqa: SLF001
        self.missing.append(Missing(figure, why, not quiet))

    def _read(self) -> None:
        stage, day = self._stage, self._day
        account = stage._account  # noqa: SLF001
        if account is None:
            for figure in _JOURNAL_FIGURES:
                why = "the monitoring worker names no account, so no journal is read"
                self._gap(figure, why, by_construction=False)
            return
        try:
            journal = Journal(self._reads, account)
            view = self._through_session(journal)
        except (Halt, StoreError) as error:
            for figure in _JOURNAL_FIGURES:
                self._gap(figure, _unread(account, error), by_construction=False)
            return
        if view.opened_at is None:
            why = (
                f"journal {account} holds no opening entry, since nothing has opened the "
                "account, so it has no book"
            )
            for figure in _JOURNAL_FIGURES:
                self._gap(figure, why, by_construction=True)
            return
        through = view.through.seq
        self.fields["read_through"] = through
        previous = stage._previous(self._decision, self._sessions, day)  # noqa: SLF001
        self._lone_legs(view)
        value, marks, book = self._marked(view)
        self._worst_losses(book, marks, value)
        self._fall(view, value, previous)
        self._positions(journal, view, through, previous)

    def _through_session(self, journal: Journal) -> View:
        """The journal through the session's last entry, none of a later session's counted.

        A later session of the plan begins at the first entry built at or after
        its first decision, whatever that entry is, since recover can journal a
        hold or an abandoned order before it reads the broker, or halt and never
        read it. The search starts after the last broker read of this session or
        an earlier one, so it is short. Where it finds a later session, the view
        up to there is folded again from the first entry.
        """
        view = journal.view()
        decisions = self._stage._decisions  # noqa: SLF001
        later = [d for d in decisions if self._sessions.opened_by(d).day > self._day]
        if not later:
            return view
        begins = min(later)
        own = [seq for seq, one in view.reads.items() if one.decision_at < begins]
        for entry in journal.read(after=max(own, default=0)):
            if entry.built_at >= begins:
                return journal.view(through=entry.seq - 1)
        return view

    def _lone_legs(self, view: View) -> None:
        try:
            found = lone_legs(view, planned_orders(view, self._day), self._day)
        except Halt as halt:
            self._gap(LONE_LEGS, halt.reason, by_construction=False)
            return
        try:
            found += open_closes(view, self._day)
        except Halt as halt:
            shown = "it lists the lone legs it found, but " if found else ""
            why = f"{shown}what a broker's own trade left to close could not be read"
            self._gap(LONE_LEGS, f"{why}: {halt.reason}", by_construction=False)
            if not found:
                return
        self.fields["lone_legs"] = tuple(LoneLeg(scope, reason) for scope, reason in found)

    def _marked(
        self, view: View
    ) -> tuple[Decimal | Halt, Mapping[InstrumentId, Decimal], Book | None]:
        """V at the session's last decision's marks, with the marks and the book, or the halt."""
        try:
            book = view.book
            snapshot = self._decision.snapshot(DATA_STAGE)
            prior = self._sessions.before(self._day).day
            marks = {i: mark(snapshot, i, prior, self._at) for i in held(book)}
            shares = {i: n for i in marks if (n := position(book, i)) != 0}
            value = worth("the account's marked value", book.cash, shares, marks)
        except Halt as halt:
            return halt, {}, None
        self.fields["value"] = rounded("the account's marked value", value, _MONEY)
        return value, marks, book

    def _worst_losses(
        self, book: Book | None, marks: Mapping[InstrumentId, Decimal], value: Decimal | Halt
    ) -> None:
        stage, decision = self._stage, self._decision
        if isinstance(value, Halt) or book is None:
            why = value.reason if isinstance(value, Halt) else "the book could not be read"
            self._gap(WORST_LOSS, why, by_construction=False)
            return
        strategies = sorted({*book.positions_by_strategy, *book.open_orders_by_strategy})
        open_ = [s for s in strategies if held(book, s)]
        if not open_:
            self.fields["worst_losses"] = ()
            return
        try:
            caps = decision.entry(RECOVER_STAGE, CAPS_OUTPUT, HardCaps)
        except Halt as halt:
            # Recover stores no caps at a decision it halted, as shadow's does with no broker.
            no_broker = stage._no_broker(self._at)  # noqa: SLF001
            self._gap(WORST_LOSS, halt.reason, by_construction=no_broker)
            return
        try:
            if value <= 0:
                raise Halt(
                    "the account's marked value is not above zero, so no loss is a share of it"
                )
            limits = decision.entries(RISK_STAGE, CONSTRAINTS_OUTPUT, Constraints)
            found: list[WorstLoss] = []
            for strategy in open_:
                own = [c for c in limits if c.strategy == strategy]
                if len(own) != 1:
                    raise Halt(
                        f"the risk stage stored {len(own)} constraints of {strategy}, not one"
                    )
                move = hold_to_record(own[0], caps, stage._records).stress_move  # noqa: SLF001
                loss = worst_loss(book, strategy, marks, move)
                found.append(
                    WorstLoss(
                        strategy,
                        rounded(f"{strategy}'s worst loss", loss, _MONEY, ROUND_CEILING),
                        quotient(f"{strategy}'s worst loss over V", loss, value, _RATE),
                    )
                )
        except Halt as halt:
            self._gap(WORST_LOSS, halt.reason, by_construction=False)
            return
        self.fields["worst_losses"] = tuple(found)

    def _fall(self, view: View, value: Decimal | Halt, previous: _Previous) -> None:
        stage, sessions, day = self._stage, self._sessions, self._day
        carried = previous.report.peak if previous.report is not None else None
        try:
            if previous.report is not None and carried is not None:
                rebuilt = None
                last = previous.report.session
                days = [s.day for s in sessions.between(last, day) if s.day > last]
            else:
                rebuilt = previous.why or "the previous report holds no peak"
                assert view.opened_at is not None
                opened = sessions.opened_by(view.opened_at).day
                days = [s.day for s in sessions.between(opened, day)]
            gaps: list[Gap] = []
            stored: list[tuple[date, Decimal]] = []
            if carried is not None:
                stored.append((carried.session, carried.value))
            for one in days:
                found = stage._valuation(self._decision, sessions, one)  # noqa: SLF001
                if isinstance(found, Gap):
                    gaps.append(found)
                else:
                    stored.append((found.session, found.value))
            if not stored:
                # On shadow every recover halts until it builds a broker, so none stores V.
                quiet = bool(gaps) and all(SHADOW_NO_BROKER in gap.why for gap in gaps)
                why = "no session stored a valuation, so there is no peak to fall from"
                self._gap(FALL, why, by_construction=quiet and stage._no_broker(self._at))  # noqa: SLF001
                return
            peak = fall_from_peak(stored)
            self.fields["peak"] = Peak(peak.peak_session, peak.peak)
            if isinstance(value, Halt):
                raise value
            fall = fall_from_peak([*stored, (day, value)])
        except Halt as halt:
            self._gap(FALL, halt.reason, by_construction=False)
            return
        self.fields["fall"] = FallFigure(
            peak=Peak(fall.peak_session, rounded("the peak", fall.peak, _MONEY)),
            share=fall.share(_RATE),
            gaps=tuple(gaps),
            rebuilt=rebuilt,
        )

    def _positions(self, journal: Journal, view: View, through: int, previous: _Previous) -> None:
        """The positions past the window and the closed results, from one read of the positions."""
        assert self._comparison is not None
        # A read the session's window met refused is answered by now, so this read starts its own
        # deadline, and one more dropped in it is tried again too.
        self._reads.renew()
        try:
            # The one full read a day, which the comparison of the checkpoints shares and finishes.
            entries = _up_to(through, self._comparison.entries, self._report)
            found = positions(journal, entries)
        except (Halt, StoreError) as error:
            why = _unread(view.account, error)
            self._gap(PAST_WINDOW, why, by_construction=False)
            self._gap(CLOSED, why, by_construction=False)
            return
        is_open = [p for p in found if p.closed is None]
        closed = [p for p in found if p.closed is not None]
        try:
            self.fields["past_window"] = tuple(
                one for p in is_open if (one := self._past(view, p)) is not None
            )
        except Halt as halt:
            self._gap(PAST_WINDOW, halt.reason, by_construction=False)
        # A previous report whose closed results are missing listed none, so its entry counts for
        # nothing here, and every closure is listed again rather than one dropped.
        listed_by = previous.report
        if listed_by is None or listed_by.closed_results is None:
            after = None
        else:
            after = listed_by.read_through
        try:
            listed = []
            for p in closed:
                if after is not None and p.closed is not None and p.closed <= after:
                    continue
                result = result_before_cost(view, p)
                risk = p.initial_risk
                # Rounded down, so a result listed below -1R never reads as -1R.
                r = (
                    None
                    if risk is None
                    else quotient("the R multiple", result, risk, _RATE, ROUND_FLOOR)
                )
                # Compared exactly, so a loss just past -1R never rounds back onto it.
                if risk is None or result < -risk:
                    assert p.closed is not None
                    money = rounded("the result before cost", result, _MONEY)
                    listed.append(ClosedResult(p.strategy, p.opened, p.closed, money, r))
        except Halt as halt:
            self._gap(CLOSED, halt.reason, by_construction=False)
            return
        self.fields["closed_after"] = after
        self.fields["closed_results"] = tuple(listed)

    def _past(self, view: View, held_open: Position) -> PastWindow | None:
        """The position where more session closes than the window have passed since it opened.

        One a person's `outside_fill` opened counts from its earliest fill's own time.
        """
        if held_open.opened_outside:
            began = min(fill.at for fill in view.outside_fills[held_open.opened].fills)
        else:
            name = held_open.counted[0].client_order_id
            order = view.orders.get(name)
            if order is None or order.sent_at is None:
                raise Halt(
                    f"the order {name} that opened a position of {held_open.strategy} has no "
                    "sending"
                )
            began = order.sent_at
        opened = self._sessions.opened_by(began).day
        closes = len(self._sessions.between(opened, self._day)) - 1
        if closes <= STRESS_WINDOW:
            return None
        return PastWindow(held_open.strategy, opened, closes)
