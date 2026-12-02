"""The daily report: what the read after the close found of the session, written once a session.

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
3. It writes the report, created once, so a redelivered event or a second
   attempt finds the first one's and writes nothing new.
4. It pages each figure the stored report shows as missing, which is an earlier
   attempt's where one stood, and its own halt, since monitoring's stage never
   reads this row's result. Only a store that refuses the write leaves no
   report.

The report shows the day's reconciliation. The lone leg and the four figures of
that rule read the journal, which #374 adds.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol

from ithildinruntime.core import (
    AFTER_CLOSE_OUTPUT,
    CLOSE_STAGE,
    REPORT_OUTPUT,
    AfterClose,
    BlobRef,
    Clears,
    DecisionResult,
    Halt,
    Progress,
    StageDecision,
    StageKind,
    StageRun,
    Storage,
    encode,
    load_sessions,
    output_key,
    page_claim_key,
    result_key,
    sha256_of,
)

from .alarms import REPORT_FIGURE, REPORT_HALT
from .pages import Pages
from .stage import halt_digest

__all__ = ["RECONCILIATION", "DailyReport", "Missing", "ReportStage"]

_FORMAT = 1
# The name the report gives the day's reconciliation where it shows it missing.
RECONCILIATION = "reconciliation"


class _Item(Protocol):
    decision_at: datetime


@dataclass(frozen=True)
class Missing:
    """A figure the report could not compute, and why."""

    figure: str
    why: str


@dataclass(frozen=True)
class DailyReport:
    """One session's report.

    - `session` is the session it reports.
    - `close_halt` is the reason the read after the close halted, or `None`
      where it did not.
    - `after_close` is what that read found of the session's orders, or `None`
      where it halted or its file could not be read.
    - `missing` names each figure the report could not compute.
    """

    session: date
    close_halt: str | None
    after_close: AfterClose | None
    missing: tuple[Missing, ...]


class ReportStage:
    """The handler the receive loop calls for the daily report.

    `decisions` is every decision time of the plan, which tells a session's last
    decision from the others. An empty one makes every decision its session's
    last.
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
        live: bool,
    ) -> None:
        self._storage = storage
        self._pages = pages
        self._decisions = tuple(decisions)
        self._deployment = deployment
        self._plan_run = run
        self._live = live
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
        try:
            sessions = load_sessions()
            session = sessions.opened_by(at)
            if any(d > at and sessions.opened_by(d) == session for d in self._decisions):
                # The session's last decision writes the report, so this one writes nothing.
                return decision.done()
            # A report an earlier attempt stored stands, and its figures are the ones paged.
            kept = decision.keep(
                REPORT_OUTPUT, DailyReport, self._report(decision, session.day, at)
            )
            written, ref = kept.entry, kept.ref
        except Halt as halt:
            # Monitoring's stage never reads this row's result, so its halt pages here.
            alarm = REPORT_HALT(
                f"the daily report stored a halt at the decision of {at:%Y-%m-%dT%H:%M}Z, so "
                f"no report of that session is written: {halt.reason}",
                scope=f"report:{halt_digest(halt.reason)}",
                clears=Clears.on(self._live),
            )
            name = f"report-halt-{halt_digest(halt.reason)}"
            self._pages.page(alarm, page_claim_key(self._deployment, self._plan_run, name))
            return decision.halted(halt)
        for gap in written.missing:
            alarm = REPORT_FIGURE(
                f"the daily report of {written.session.isoformat()} shows its {gap.figure} "
                f"missing, and is written all the same: {gap.why}",
                scope=f"{gap.figure}:{written.session.isoformat()}",
            )
            name = f"report-figure-{gap.figure}-{written.session.isoformat()}"
            self._pages.page(alarm, page_claim_key(self._deployment, self._plan_run, name))
        return decision.done(ref)

    def _report(self, decision: StageDecision, day: date, at: datetime) -> DailyReport:
        """The report of the session of `day`, from the close's result and its file."""
        key = result_key(self._deployment, self._plan_run, at, CLOSE_STAGE)
        try:
            found = self._storage.read_result(key, at)
        except Halt as halt:
            return DailyReport(day, None, None, (Missing(RECONCILIATION, halt.reason),))
        if found is None:
            why = f"{key} is not stored"
            return DailyReport(day, None, None, (Missing(RECONCILIATION, why),))
        decision.names(BlobRef(key, sha256_of(encode(found))))
        if found.halt is not None:
            return DailyReport(day, found.halt.reason, None, ())
        want = output_key(self._deployment, self._plan_run, at, CLOSE_STAGE, AFTER_CLOSE_OUTPUT)
        listed = [ref for ref in found.outputs if ref.key == want]
        if len(listed) != 1:
            why = f"{key} lists {want} {len(listed)} times, not once"
            return DailyReport(day, None, None, (Missing(RECONCILIATION, why),))
        try:
            file = self._storage.read_output(key, found, listed[0], at, AfterClose)
        except Halt as halt:
            return DailyReport(day, None, None, (Missing(RECONCILIATION, halt.reason),))
        decision.names(listed[0])
        if len(file.entries) != 1:
            why = f"{want} holds {len(file.entries)} entries, not one"
            return DailyReport(day, None, None, (Missing(RECONCILIATION, why),))
        return DailyReport(day, None, file.entries[0], ())
