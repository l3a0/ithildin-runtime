"""Monitoring's stage, the last of each decision: page what the others stored, then ping.

Monitoring's row in the stage table reads every other stage's result for the
decision but execution's read after the close, the daily report and the
comparison with a replay of the same day, which page their own halts, so it
starts only once each is stored, a halt included, and it keeps the plan's
order, so it reads its own result for the decision before. Its handler takes
six steps, in order.

1. **Read every stage's result** for the decision, and its own last status.
2. **Page each stored halt that names no earlier one.** A result's `cause` is
   empty for a halt of the stage's own, and names the upstream result for a
   halt passed on. Data's stage names its stored snapshot there on a halt of its
   own, so a `cause` reads as passed on only when it names another stage's
   result key. Halts of one reason page once within a run, and again only after
   a decision succeeds: the claim's key names the run, the reason with its times
   and numbers taken out, and the last decision before this one whose every
   stage stored no halt.
3. **Page each move and below-the-low flag** on the snapshot, bar or quote,
   with the instrument, the session and both prices. A flag stays in the
   lookback for up to 40 sessions, longer than any run, so its claim is keyed
   by the deployment, the instrument, the flagged session, the field and the
   rule, under `flags/`, and it pages once. A flag whose instrument or field no
   key can name halts monitoring's decision once every other flag has paged, and
   that halt pages.
4. **Page each target a limit cut below what its strategy holds**, from
   portfolio's targets and sizings and recover's book and caps, as
   `monitoring/cut.py` says. A portfolio that halted sized nothing, and its
   halt pages. One that did not has stored both files and read the book and
   the caps, so a file it lists that monitoring cannot read halts monitoring,
   and that halt pages. A strategy's cut pages once in a run for each set of
   limits that cut it and each depth, light or deep, where deep leaves a leg
   under half of the smaller of what is held and what no limit gives. So a cap
   that holds all
   session pages once that session, and a deeper cut by the same limits pages
   again. It is an alert and no halt, and the gate decides each order.
5. **Store its status**: whether this decision succeeded, and the last one that did.
6. **Ping the dead-man check**, last, unless a page is owed, a refused push
   holds it back or monitoring's claims could not be listed as it started, as
   `monitoring/ping.py` says, and record a withheld or failed ping as one
   `MONITORING` line of the host's journal with its reason. A watch gone silent pages here
   first, once per silence, since the watch cannot page its own.

Before step 1 it reads the age of each job that runs apart from a decision,
such as the daily report, through `monitoring/jobs.py`, which pages a job past
its bound and never halts this stage. The daily report itself is its own stage,
`monitoring/report.py`, since it runs after the read after the close. The
comparison with a replay of the same day is one too, `monitoring/replay.py`, so
the replay never holds this stage's ping back. A report
of each decision is #11's, and deferred. A halt of
monitoring's own, such as a result it cannot read, pages with its reason, once
per reason in a run and again after a decision succeeds as step 2's halts do,
becomes its result and sends no ping, so the dead-man check pages too. A halt
whose last success cannot be read pages once in a run. A store outage pages
once in each `OUTAGE_PAGE_EVERY` window it halts a decision in, once for each
process where the store will not take the claim and again after a push the
server refused or did not answer, because the store's own outage alarm holds a
repeat and the dead-man check waits out its grace. The ping goes before the
loop stores the result.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Protocol

from ithildinruntime.core import (
    BOOK_OUTPUT,
    CAPS_OUTPUT,
    DATA_STAGE,
    PORTFOLIO_STAGE,
    RECOVER_STAGE,
    SIZING_OUTPUT,
    SNAPSHOT_OUTPUT,
    TARGET_OUTPUT,
    BlobRef,
    Book,
    Clears,
    DecisionResult,
    Halt,
    HardCaps,
    Outage,
    Sizing,
    Snapshot,
    SpikeFlag,
    StageKind,
    StageRun,
    Storage,
    TargetPortfolio,
    decision_part,
    encode,
    flag_claim_key,
    is_name,
    output_key,
    page_claim_key,
    read_result_key,
    result_key,
    sha256_of,
    utc_time_part,
)

from .alarms import BELOW_LOW_FLAG, CUT_TARGET, HALT_STORED, MOVE_FLAG, WATCH_SILENT
from .cut import CutTarget, cut_targets
from .entries import ping_last
from .jobs import JobAges
from .pages import NOT_KEPT, Paged, Pages
from .ping import DeadMan

__all__ = [
    "STATUS_OUTPUT",
    "OUTAGE_PAGE_EVERY",
    "WATCH_SILENT_AFTER",
    "MonitoringStage",
    "MonitoringStatus",
    "flag_name",
    "halt_digest",
    "outage_window",
    "passed_on",
]

STATUS_OUTPUT = "status"
# Seconds without a watch tick, or since its start where none has ended, after which a
# decision pages the watch as silent.
WATCH_SILENT_AFTER = 60.0
# The window an outage's own halt pages once in, the forwarder's first repeat interval,
# `PAGE_AGAIN_FIRST`, so a later outage waits no longer than the store's own repeat does.
OUTAGE_PAGE_EVERY = timedelta(minutes=15)
_FORMAT = 1
# The two rules a flag pages on, by the words data's spike rules record, and a word for each key.
_RULES = {
    "close-to-close move past the written multiple": ("move", MOVE_FLAG),
    "close below the bar's low": ("below-low", BELOW_LOW_FLAG),
}
# A decision part, an ISO time, a date, a time of day and any number, which differ from one
# decision's halt of one fault to the next, as a key's decision or a clock's offset does.
_VARIES = re.compile(
    r"[0-9]{8}T[0-9]{6}(?:\.[0-9]+)?Z|[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"(?:[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]+)?)?(?:Z|[+-][0-9]{2}:?[0-9]{2})?)?"
    r"|[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]+)?)?Z?|(?<![A-Za-z_])[0-9]+(?:\.[0-9]+)?"
)


class _Item(Protocol):
    decision_at: datetime


@dataclass(frozen=True)
class MonitoringStatus:
    """What monitoring found of one decision: whether it succeeded, and the last that did.

    `last_success` is the newest decision of the run, this one included, whose
    every stage stored no halt, or `None` where none has. `halted` names each
    stage whose result holds a halt.
    """

    decision_at: datetime
    succeeded: bool
    last_success: datetime | None
    halted: tuple[str, ...]


def halt_digest(reason: str) -> str:
    """What names a halt's reason across decisions: its SHA-256 with its times and numbers out.

    So a fault whose reason names the decision, a session or a measured figure,
    such as a clock's offset, keeps one name while it lasts. Two faults that
    differ only by a number share it, and page once.
    """
    return hashlib.sha256(_VARIES.sub("#", reason).encode()).hexdigest()[:16]


def passed_on(cause: BlobRef | None, own: str, stages: Sequence[str]) -> bool:
    """Whether a halt's `cause` names another stage's result, so it was passed on."""
    if cause is None:
        return False
    found = read_result_key(cause.key)
    return found is not None and found[1] != own and found[1] in stages


def outage_window(at: datetime) -> datetime:
    """The start of the `OUTAGE_PAGE_EVERY` window a decision falls in, in UTC."""
    every = int(OUTAGE_PAGE_EVERY.total_seconds())
    return at - timedelta(seconds=int(at.timestamp()) % every, microseconds=at.microsecond)


def flag_name(flag: SpikeFlag) -> str | None:
    """The part of a flag's claim key after its instrument.

    It is `None` for a rule that halts, and for a paged rule whose session and field
    cannot form a key.
    """
    rule = _RULES.get(flag.rule)
    if rule is None:
        return None
    name = f"{flag.session.isoformat()}-{flag.field}-{rule[0]}"
    return name if is_name(name) else None


class MonitoringStage:
    """The handler the receive loop calls for monitoring's stage."""

    def __init__(
        self,
        storage: Storage,
        *,
        pages: Pages,
        stage: str,
        kind: StageKind,
        reads: Sequence[str],
        decisions: Sequence[datetime],
        deployment: str,
        run: str,
        release: str,
        config_hashes: Mapping[str, str],
        live: bool,
        dead_man: DeadMan | None = None,
        watch_silence: Callable[[], tuple[float, datetime] | None] = lambda: None,
        record: Callable[[str], None] = lambda line: None,
        jobs: JobAges | None = None,
    ) -> None:
        self._storage = storage
        self._jobs = jobs
        self._pages = pages
        self._stage = stage
        self._reads = tuple(reads)
        self._decisions = tuple(decisions)
        self._deployment = deployment
        self._plan_run = run
        self._live = live
        self._dead_man = dead_man
        self._watch_silence = watch_silence
        self._record = record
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

    def __call__(self, item: _Item, report: Callable[[], None]) -> DecisionResult:
        at = item.decision_at
        if self._jobs is not None:
            # Its pages never halt this stage, and a late job withholds no ping.
            self._jobs.check(at)
        decision = self._run.decision(at, report)
        since: datetime | None = None
        known = False
        try:
            results = {stage: self._read(decision, stage, at) for stage in self._reads}
            since = self._last_success(decision, at)
            known = True
            halted = tuple(sorted(s for s, r in results.items() if r.halt is not None))
            snapshot = self._snapshot(decision, results.get(DATA_STAGE), at)
            status = MonitoringStatus(
                decision_at=at,
                succeeded=not halted,
                last_success=since if halted else at,
                halted=halted,
            )
            outcomes = self._page_halts(results, at, since)
            outcomes += self._page_flags(snapshot)
            outcomes += self._page_cuts(self._cut(decision, results, at), at)
            stored = decision.put(STATUS_OUTPUT, MonitoringStatus, (status,))
        except Halt as halt:
            # Its own halt pages, so the owner learns why no ping comes, and sends no ping.
            alarm = HALT_STORED(
                f"monitoring stored a halt at the decision of {at:%Y-%m-%dT%H:%M}Z, so what "
                "it had not paged of that decision before the halt is not paged and no ping "
                f"is sent: {halt.reason}",
                scope=f"monitoring:{halt_digest(halt.reason)}",
                clears=Clears.on(self._live),
            )
            # Keyed by the last success, so a reason pages once in a run and again after a
            # decision succeeds, as a stage's halts page. A last success that cannot be read
            # keys it as none. An outage keys it by the window its decision falls in, which
            # every instance computes alike without the store: the store's repeat alarm can
            # be held and the dead-man check waits out its grace, so a later outage waits at
            # most one window for this page, and a session pages about once a window: once
            # for each process where the store will not take the claim either, and again
            # after a push the server refused or did not answer there.
            if isinstance(halt, Outage):
                # One name for any outage, so two outage points in a window page once.
                name = f"monitoring-outage-{decision_part(outage_window(at))}"
            else:
                if not known:
                    try:
                        since = self._last_success(decision, at)
                    except Halt:
                        since = None
                after = decision_part(since) if since is not None else "none"
                name = f"monitoring-{halt_digest(halt.reason)}-{after}"
            self._pages.page(alarm, page_claim_key(self._deployment, self._plan_run, name))
            return decision.halted(halt)
        # The ping goes before the loop stores this result. A result that cannot be stored
        # then leaves the run with no stop, which the supervisor's stall alarm pages.
        self._finish(at, outcomes)
        return decision.done(stored)

    # Reading

    def _read(self, decision, stage: str, at: datetime) -> DecisionResult:  # noqa: ANN001
        key = result_key(self._deployment, self._plan_run, at, stage)
        found = self._storage.read_result(key, at)
        if found is None:
            raise Halt(f"{key} is not stored, and monitoring reads it")
        decision.names(BlobRef(key, sha256_of(encode(found))))
        return found

    def _last_success(self, decision, at: datetime) -> datetime | None:  # noqa: ANN001
        """The newest decision before `at` that succeeded, from monitoring's own last status.

        Its own result for the decision before is stored, since its row keeps the
        plan's order. One that holds a halt, or no status, sends the read a
        decision further back, and none at all reads as no success yet.
        """
        index = self._decisions.index(at)
        for earlier in reversed(self._decisions[:index]):
            key = result_key(self._deployment, self._plan_run, earlier, self._stage)
            found = self._storage.read_result(key, earlier)
            # A halted result lists no status, so the second check below would skip it too.
            # The first says why, rather than resting on what a halt lists.
            if found is None or found.halt is not None:
                continue
            want = output_key(self._deployment, self._plan_run, earlier, self._stage, STATUS_OUTPUT)
            listed = [ref for ref in found.outputs if ref.key == want]
            if len(listed) != 1:
                continue
            decision.names(BlobRef(key, sha256_of(encode(found))))
            file = self._storage.read_output(key, found, listed[0], earlier, MonitoringStatus)
            decision.names(listed[0])
            if len(file.entries) == 1:
                return file.entries[0].last_success
        return None

    def _snapshot(self, decision, data: DecisionResult | None, at: datetime) -> Snapshot | None:  # noqa: ANN001
        """The snapshot data's stage stored for the decision, a halted one's too, or `None`.

        It reads through `Storage.read_output`'s checks. A snapshot they refuse
        pages no flag here, and halts every stage that reads it, which pages.
        """
        if data is None:
            return None
        key = result_key(self._deployment, self._plan_run, at, DATA_STAGE)
        want = output_key(self._deployment, self._plan_run, at, DATA_STAGE, SNAPSHOT_OUTPUT)
        listed = [ref for ref in data.outputs if ref.key == want]
        if len(listed) != 1:
            return None
        try:
            file = self._storage.read_output(key, data, listed[0], at, Snapshot, of_a_halt=True)
        except Halt:
            return None
        decision.names(listed[0])
        return file.entries[0] if len(file.entries) == 1 else None

    def _cut(
        self,
        decision,  # noqa: ANN001
        results: Mapping[str, DecisionResult],
        at: datetime,
    ) -> list[CutTarget]:
        """Each strategy a limit cut below what it holds, or none where portfolio halted."""
        portfolio = results.get(PORTFOLIO_STAGE)
        recover = results.get(RECOVER_STAGE)
        if portfolio is None or recover is None:
            # A table whose monitoring row leaves either out could not tell a cut from none.
            raise Halt(
                f"monitoring does not read both {PORTFOLIO_STAGE}'s targets and "
                f"{RECOVER_STAGE}'s book, so it cannot tell whether a limit cut a target"
            )
        if portfolio.halt is not None:
            return []
        targets = self._entries(
            decision, portfolio, PORTFOLIO_STAGE, TARGET_OUTPUT, at, TargetPortfolio
        )
        sizings = self._entries(decision, portfolio, PORTFOLIO_STAGE, SIZING_OUTPUT, at, Sizing)
        books = self._entries(decision, recover, RECOVER_STAGE, BOOK_OUTPUT, at, Book)
        caps = self._entries(decision, recover, RECOVER_STAGE, CAPS_OUTPUT, at, HardCaps)
        if len(books) != 1 or len(caps) != 1:
            raise Halt(
                f"{RECOVER_STAGE}'s book and caps files hold {len(books)} and {len(caps)} "
                "entries, not one each"
            )
        return cut_targets(targets, sizings, books[0], caps[0].share_step)

    def _entries[T](  # noqa: ANN001
        self, decision, result: DecisionResult, stage: str, name: str, at: datetime, entry: type[T]
    ) -> tuple[T, ...]:
        """The entries of one output file a result lists, halting where it lists none or two."""
        key = result_key(self._deployment, self._plan_run, at, stage)
        want = output_key(self._deployment, self._plan_run, at, stage, name)
        listed = [ref for ref in result.outputs if ref.key == want]
        if len(listed) != 1:
            raise Halt(f"{key} lists {want} {len(listed)} times, not once, and monitoring reads it")
        file = self._storage.read_output(key, result, listed[0], at, entry)
        decision.names(listed[0])
        return tuple(file.entries)

    # Paging

    def _page_halts(
        self, results: Mapping[str, DecisionResult], at: datetime, since: datetime | None
    ) -> list[Paged]:
        stages = (*self._reads, self._stage)
        own: dict[str, tuple[str, list[str]]] = {}
        for stage, result in results.items():
            halt = result.halt
            if halt is None or passed_on(halt.cause, stage, stages):
                continue
            digest = halt_digest(halt.reason)
            own.setdefault(digest, (halt.reason, []))[1].append(stage)
        outcomes = []
        after = decision_part(since) if since is not None else "none"
        for digest, (reason, named) in sorted(own.items()):
            alarm = HALT_STORED(
                f"{', '.join(sorted(named))} stored a halt at the decision of "
                f"{at:%Y-%m-%dT%H:%M}Z: {reason}",
                scope=digest,
                clears=Clears.on(self._live),
            )
            claim = page_claim_key(self._deployment, self._plan_run, f"halt-{digest}-{after}")
            outcomes.append(self._pages.page(alarm, claim))
        return outcomes

    def _page_flags(self, snapshot: Snapshot | None) -> list[Paged]:
        if snapshot is None:
            return []
        outcomes = []
        unnamed = 0
        for instrument in sorted(snapshot.flags):
            for flag in snapshot.flags[instrument]:
                if flag.rule not in _RULES:
                    continue
                name = flag_name(flag)
                if name is None or not is_name(instrument):
                    unnamed += 1
                    continue
                kind = _RULES[flag.rule][1]
                alarm = kind(
                    f"{instrument}'s {flag.field} of {_day(flag.session)} is {flag.price} against "
                    f"{flag.against}: {flag.rule}. {flag.note}. Nothing halts on it, and the "
                    "decision trades on the price as it arrived",
                    scope=f"{instrument}:{name}",
                )
                claim = flag_claim_key(self._deployment, instrument, name)
                outcomes.append(self._pages.page(alarm, claim))
        if unnamed:
            # Every flag that has a key has paged. Its own halt pages, so no flag goes unseen.
            raise Halt(
                f"{unnamed} flag(s) name an instrument or a field that cannot form a storage "
                "key, so their pages cannot be claimed once"
            )
        return outcomes

    def _page_cuts(self, cuts: list[CutTarget], at: datetime) -> list[Paged]:
        outcomes = []
        for cut in cuts:
            # A cut that `cut` names no limit for came from the check after rounding.
            limits = "-".join(cut.limits) or "after-rounding"
            depth = _depth(cut)
            # A digest of a fixed length ends the name, so no two strategies' names meet.
            digest = hashlib.sha256(f"{limits}:{depth}".encode()).hexdigest()[:16]
            name = f"cut-{cut.strategy}-{digest}"
            if not is_name(name):
                raise Halt(
                    f"strategy {cut.strategy!r} cannot form a storage key, so its cut target's "
                    "page cannot be claimed once"
                )
            legs = "; ".join(
                f"{leg.instrument} held {_shares(leg.held)}, {_shares(leg.uncut)} with no limit "
                f"and targeted {_shares(leg.targeted)}"
                for leg in cut.legs
            )
            by = (
                ", ".join(cut.limits)
                if cut.limits
                else "a limit that refused the rounded target, which sent every leg toward zero,"
            )
            alarm = CUT_TARGET(
                f"{by} cut {cut.strategy}'s target at the decision of {at:%Y-%m-%dT%H:%M}Z to "
                "less than it holds, so the decision asks to trade away part of a position its "
                f"forecast holds: {legs}. It is an alert and no halt, and the gate decides each "
                "order",
                scope=f"{cut.strategy}:{limits}:{depth}",
            )
            claim = page_claim_key(self._deployment, self._plan_run, name)
            outcomes.append(self._pages.page(alarm, claim))
        return outcomes

    def _finish(self, at: datetime, outcomes: list[Paged]) -> None:
        silence = self._watch_silence()
        if silence is not None and silence[0] > WATCH_SILENT_AFTER:
            silent, since = silence
            alarm = WATCH_SILENT(
                f"monitoring's watch of the clock, the supervisor, the VM's load and the plan's "
                f"ping-only entries has not run for {silent:.0f} seconds at the decision of "
                f"{at:%Y-%m-%dT%H:%M}Z, so none is watched. Restart monitoring's unit, on shadow "
                "and paper by the owner or the operator and on live by the owner, unless a "
                "withheld ping's line says "
                f"{NOT_KEPT}, since a restart drops that withhold",
            )
            # One silence pages once, whichever decisions meet it.
            claim = page_claim_key(
                self._deployment, self._plan_run, f"watch-silent-{utc_time_part(since)}"
            )
            outcomes.append(self._pages.page(alarm, claim))
        if self._dead_man is not None:
            ping_last(self._dead_man, self._pages, self._record, at, "decision")


def _day(session: date) -> str:
    return session.isoformat()


def _depth(cut: CutTarget) -> str:
    """`deep` where a leg's target is under half of the smaller of held and no limit's count.

    A cut pages once a run for each set of limits and each depth, so a cap that
    trims a leg all day pages once, and a deeper cut by the same limits, such as
    a V read 100 times low later that session, pages again.
    """
    deep = any(2 * abs(leg.targeted) < min(abs(leg.held), abs(leg.uncut)) for leg in cut.legs)
    return "deep" if deep else "light"


def _shares(qty: Decimal) -> str:
    """A share count as written, with no trailing zeros, so 4.000000000 reads as 4."""
    text = format(qty.normalize(), "f")
    return "0" if text in ("-0", "0") else text
