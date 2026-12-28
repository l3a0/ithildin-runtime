"""Execution's send stage: where each strategy's target becomes orders, and the orders go out.

It runs after recover, risk and portfolio construction, and is the one caller of
`OrderPath.send`. Its handler waits for the decision's time, having written
nothing. It then waits for both time servers' first answers, for as long as the
wait it is handed allows, and judges one reading of the clock. A reading past
the clock's bound halts the decision as a run with no broker does: no claim, no
plan, and the day's loss still read at the decision's own time. Then it works in
this order. docs/architecture/06-runtime.md's
`### Phase 3: send` says why each step comes where it does.

1. **The claim**, at `core.claim_key`, an `execution.runner.Claim` naming this
   process's writer, a token of this call, and the runner the host handed in:
   its VM, boot, container, systemd invocation and restart count. A process
   that knows some of those facts and not all writes a claim with no runner
   fields, and alarms. A claim already there that this call did not write is
   another call's, and `execution.runner.gone` reads whether its runner is
   gone.
   1. **A live runner keeps its stage.** This call stores no result. It reads
      the day's loss once and fires the stop only on a reading past it, and
      where that read halts while the process holds a blob S3 has not stored,
      it stores the halt at `core.wait_halt_key`, as `SendStage._wait_halt`
      says. It then
      polls every `POLL` seconds for the decision's send result and for whether
      the runner is gone, alarming once its wait passes `WAITED_LONG` and again
      each hour. It holds that alarm while the journal shows an order of the
      decision in doubt, as `_held_until` says. A result stored is returned
      unchanged, so the loop keeps the result the runner stored.
   2. **A gone runner's stage is taken over**, sending no new order, by `take_over`.
      Under one hold of the account's lease, `OrderPath.take_over` abandons
      each planned order never sent, settles each order in doubt and each
      cancel left unanswered by lookup, and cancels each accepted leg whose
      partner was not accepted. Its halt names where each planned order now
      stands, what each step said and the day's loss, alarms on each order
      still in doubt and each pair left with a leg unhedged, and is stored as
      the decision's send result before the lease is let go. A lease another
      handler holds is waited on, as a live runner's claim is. A broker this
      decision cannot build, or a take of the lease that halts, halts as the
      next case does, naming why.
   3. **A process built with no runner**, a backtest, a replay or a test,
      halts on another call's claim, taking nothing over, since it cannot
      tell whether that call ended. It runs one instance, so it never waits.
      The halt comes after the answers this process owes the journal, a view
      of the journal, an alarm for each order in doubt, and the day's loss, so
      it names where each planned order stands and the loss. It cancels
      nothing. That view comes before any input is read, so an unreadable
      snapshot hides no order. Where the loss cannot be read and the journal
      holds no `decision` entry of it, the stop fires with no reading, since the
      call that claimed it may have read the loss past its stop and died
      before its firing was stored, and so does a store that does not answer
      that reading, since the latch holds a firing whose writes fail. Where an
      input kept the loss from being read, the account also holds under
      `loss_unread`. A journal that holds no `sending` entry fires nothing and
      holds nothing, since that account sent no order to lose on. The
      takeover reads the loss the same way. A journal that does not answer
      halts the claim as an outage, and a settle that halts fires nothing.

   A run that builds no broker for this stage writes no claim, since it sends
   nothing.
2. Each input's result in the row's order, each halt passed on, and then the
   snapshot, the constraints, the targets, and recover's book, valuation and
   caps, all read before any file of this stage's is stored.
3. **The sync**: first the answers this process still owes the journal, and
   the breakers' check, `Breakers.check`, where an open breaker refuses the
   decision and asks whether the account holds, or makes its one probe once
   the 60-second hold has passed. Then the five reads of the broker, stored afresh at
   `broker-read-<n>.json`, a `read` entry, an entry for each new record, fill
   and open order as `execution/outside.py` sorts them, a halt on anything kept
   as unmatched, and `core.reconcile`. An order in doubt, a difference, and an entry past
   recover's book that moved it and that this sync did not write each halt, and a
   difference also holds the account, as `execution/holds.py` says.
4. Each strategy's off switch and halts, and the age of the newest match record.
   A strategy that is off gets no order. One of the three that cannot be read
   halts.
5. `OrderPath.loss`, which fires the stop and halts past it with no order
   needed. A loss it cannot read halts, and holds the account under
   `loss_unread` unless the reading read a journal with no `sending` entry.
   Inside its stop it halts on caps an order could not use, the whole blob and
   its stress age, before the plan. A loss past its stop halts the decision only
   once the closes below have gone, and only where its firing is wholly stored.
   An order whose cancel the broker has not answered halts the stage here too.
   1. **The closes.** Each strategy a broker's own trade stopped, and that still
      holds something, gets one `close` entry and one order for each leg, as
      `SendStage._closes` says. Each leg goes through `OrderPath.send` alone,
      before the decision's own plan, and no end of it cancels another. A
      refused or held one pages, and `_leg` says which ends halt the stage.
6. `plan_orders`, and then the `decision` entry, which names every file the plan
   was made from, before anything is asked or sent. A plan of this decision the
   journal already holds that is not this one halts, with an alarm naming both.
7. Each quote the plan's gate checks will mark, judged by `core.require_quote`
   at `MARGIN` for each order of the plan past the clock's `now`. Those are the
   quotes the snapshot holds of each instrument the book holds or has a working
   order in, and of each the plan orders. One that would not last the plan's
   sends halts with nothing asked or sent, and holds the account where the caps
   hold the cause `quote_aged`, as live's do. Every order of the plan ends
   `Abandoned`, by this stage or, where a store stops answering or the journal
   cannot be read, by the next recover where any order of the plan has an entry. Where any of those
   quotes fails at `now` itself, the whole plan is left to the gate. Then
   `OrderPath.ask` about the whole plan. Where any order is refused or halts, nothing is
   sent, and every order of the plan ends `Refused` or `Abandoned`, by this
   stage or, where a store stops answering or the journal cannot be read, by
   the next recover. A store that stops answering at the ask pages once, and nothing more
   is asked or journaled. A plan none of whose orders has an entry stays so,
   with nothing sent.
8. `OrderPath.send` for each order in the plan's order, each reading the
   broker's clock just before its broker call, which `sync.clock_keeper`
   stores under the decision and lists in the result. An order the
   journal shows `Sending` or `InDoubt` after its send is looked up every
   `retrying.INTERVAL` for at most `retrying.WINDOW` from the first `sending`
   the stage looks up, and never sent again. One that settles `Acknowledged`
   lets the plan go on once the quotes of the orders still to go would last
   them, unless a stop was asked during the lookups, which ends the plan
   once they finish. Any other answer ends that
   strategy's plan. An off switch with no leg of that strategy at the broker
   ends it as partly sent, and every other answer halts the stage, with each
   order not yet sent, from the one that failed on, abandoned, the pair kept
   whole, and an alarm naming every leg, with the step at the broker first
   where one is owed.
9. `outcome.json`, naming each close's orders before the plan's, and then the
   result.

A halt of steps 2 to 4, and the halt of a run with no broker, reads the day's
loss before it ends the decision, through `Account.loss`, which touches no
broker, as the claim's halt does. A reading past its stop fires the stop, as
step 5 does, and its `stop_fired` entry names the halt. A reading inside its
stop leaves the halt as it was, and the halt keeps its cause, so monitoring does
not page on a halt passed on from upstream. One whose inputs halt says why, and
names a reason it shares with the halt only once, and holds the account under
`loss_unread` unless the reading read a journal with no `sending` entry, as
`_held` says. An `Outage` and a `LeaseHeld` pass through with no reading. An
outage during a reading fires nothing, except on the claim's halt of a decision
the journal holds no `decision` entry of, where it fires with no reading as any
input it cannot read does. The stop of each strategy is the smaller of its `[risk]`
section's `loss_stop` and the caps blob's, read alone, so a halted risk stage, a
stress field the caps hold wrongly, or a limit the loss never uses leaves the
loss readable. A reading after a halt of the sync can fire and never proves the
loss stayed inside its stop, because the journal's book is the one the sync
found may differ from the broker's. So after a difference, a moved entry or an
order in doubt, a reading inside its stop holds the account under `loss_unread`
as one it cannot read does.

A result holds a halt or an outcome, never both.
"""

from __future__ import annotations

import re
import secrets
import sys
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import NamedTuple, NoReturn, Protocol

from ithildinruntime.core import (
    ALPHA_COMPONENT,
    BOOK_DIFFERS,
    BOOK_OUTPUT,
    CANCEL_CUTOFF,
    CAPS_OUTPUT,
    CONSTRAINTS_OUTPUT,
    COST_COMPONENT,
    DATA_STAGE,
    FORECAST_OUTPUT,
    IN_DOUBT_LIMIT,
    LOSS_UNREAD,
    PORTFOLIO_STAGE,
    QUOTE_AGED,
    RECOVER_STAGE,
    RISK_STAGE,
    SCHEDULE_OUTPUT,
    START_STAGE,
    TARGET_OUTPUT,
    VALUATION_OUTPUT,
    AccountRead,
    BeforeClose,
    BlobRef,
    Book,
    Broker,
    BrokerState,
    Clock,
    Constraints,
    DecisionResult,
    Halt,
    HardCaps,
    InstrumentId,
    Limit,
    OrderIntent,
    OrderLookup,
    OrderState,
    OrderType,
    Progress,
    Remainder,
    SendOutcome,
    SentOrder,
    Snapshot,
    StageDecision,
    StageKind,
    StageRun,
    Stopped,
    Storage,
    StrategyConfig,
    StrategyEnd,
    StrategySent,
    TargetPortfolio,
    TimeInForce,
    Valuation,
    broker_read_key,
    cancel_cutoff,
    claim_key,
    clear_step,
    encode,
    error_name,
    held,
    load_sessions,
    mark,
    output_key,
    pull_step,
    reconcile,
    require_quote,
    result_key,
    sha256_of,
    to_utc,
    wait_halt_key,
)
from ithildinruntime.core.broker_step import (
    CLOSE_RULE,
    LEFT_ENTRY,
    RESTS_ALONE,
    SEND_ENDS,
    SENDS_ENDED,
    later_partner,
    left_clear,
    leg_name,
    pair_step,
    pulled_step,
)
from ithildinruntime.core.budget import reserving
from ithildinruntime.journal import DOUBTFUL, NOT_SENT, CloseEntry, DecisionEntry, View

from .account import Account, broker_at
from .alarms import (
    CLAIM_NO_RUNNER,
    CLAIM_TAKEN,
    CLAIM_WAIT_LONG,
    CLOSE_LEG_OPEN,
    CLOSE_PLANNED,
    IN_DOUBT,
    LEGS_STAND,
    NOTHING_SENT,
    OTHER_PLAN,
    TAKEN_OVER,
    TAKEOVER_WAIT_LONG,
)
from .inputs import read_inputs
from .lease import MARGIN as LEASE_MARGIN
from .lease import PERIOD, LeaseHeld
from .order_path import (
    ClockFault,
    LookupUnstored,
    OrderPath,
    Outage,
    PastStop,
    StillInDoubt,
    TakenOver,
    Unread,
    UnreadFired,
    unhedged_legs,
)
from .orders import order_type, plan_close, plan_orders
from .recover import fills_since
from .retrying import BOUND, INTERVAL, PAUSE, TRIES, window_end
from .retrying import MARGIN as RETRY_MARGIN
from .runner import Claim, Runner, claim_of, ended_vms, gone, read_claim
from .sync import Keep, clock_keeper, journal_read, keeper, read_broker, recorded

__all__ = ["MARGIN", "OUTCOME_OUTPUT", "POLL", "WAITED_LONG", "SendStage", "take_over"]

# The format of the stage's outcome file, its broker read and its result header. Format 2's
# broker read holds the records read, which format 1's does not. Format 3, `core.CLOCK_FORMAT`,
# stores a read of the broker's clock before each new order, which a replay judges as the run did.
_FORMAT = 3
OUTCOME_OUTPUT = "outcome"
# How long past `now` each quote the gate will mark must last, for each order of a plan. Each
# leg's gate check comes after every earlier leg's send, and this is the order path's own bound
# on one pass of a submit's checks. Nothing has measured a send yet, as #133's ruling says.
MARGIN = timedelta(seconds=5)
# The seconds between two polls of a call that waits on a live runner's claim, or of a takeover
# that waits on the account's lease.
POLL = 2.0
# How long a call waits on a live runner's claim, or a takeover on the account's lease, before it
# alarms: twice the lease's period
# and its margin, 70 seconds, as `runtime.execution_worker.HELD_AFTER` is. That is one broker
# call for a live send, and at most 35 seconds before a dead holder's lease can be taken
# over, twice over. It alarms again each `REPEAT` it goes on waiting. The wait on a claim holds
# that alarm while the journal shows an order of the decision in doubt, as `_held_until` says.
WAITED_LONG = 2 * (PERIOD + LEASE_MARGIN).total_seconds()
REPEAT = 3600.0
# The kill switch entry the long wait's page tells a person to pull, so its clear ends this
# cause alone.
CLAIM_ENTRY = "claim-wait"


class _Item(Protocol):
    decision_at: datetime


class _Ready(NamedTuple):
    """What steps 2 to 4 read, which the plan is made from."""

    path: OrderPath
    view: View
    seq: int
    off: dict[str, str]
    named: dict[str, BlobRef]
    types: dict[str, tuple[OrderType, TimeInForce]]
    targets: tuple[TargetPortfolio, ...]
    caps: HardCaps
    snapshot: Snapshot
    valuation: Valuation


class SendStage:
    """The handler the receive loop calls for the send stage.

    `writer` is this process's, the one its `Account` journals under, and each
    call draws a token of its own beside it, so a second call in one process
    never reads the first one's claim as its own. `inputs` maps each stage
    the row reads to the configuration hashes the stage table gives it.
    `wait` waits for both time servers' first answers, up to its own bound,
    and does nothing where the clock is not measured. It has no default.
    `runner` is the process's runner as the host handed it in, and `None` for
    a process built with no runner, such as a backtest, a replay or a test,
    which never waits on another call's claim and sends no alarm for a claim
    with no runner. `stops` is the folder of each execution instance's stop
    records, and `ended` the host's list of the VMs the group has ended.
    """

    def __init__(
        self,
        account: Account,
        brokers: Callable[[datetime], Broker] | Halt,
        storage: Storage,
        clock: Clock,
        *,
        strategies: tuple[StrategyConfig, ...],
        writer: str,
        stage: str,
        kind: StageKind,
        inputs: Mapping[str, Mapping[str, str]],
        deployment: str,
        run: str,
        release: str,
        config_hashes: Mapping[str, str],
        wait: Callable[[], object],
        runner: Runner | None = None,
        stops: Path | None = None,
        ended: Path | None = None,
    ) -> None:
        self._account = account
        self._runner = runner
        self._stops = stops
        self._ended_file = ended
        self._brokers = brokers
        self._wait = wait
        self._storage = storage
        self._clock = clock
        self._strategies = strategies
        # Each session, strategy and reason a page on an open leg of a close has gone for.
        self._open: set[tuple[date, str, str]] = set()
        self._writer = writer
        self._inputs = {name: dict(hashes) for name, hashes in inputs.items()}
        self._deployment = deployment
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
        # Nothing is written yet, so a stop may end this wait.
        self._clock.wait_until(item.decision_at, report)
        decision = self._run.decision(item.decision_at, report)
        try:
            outcome = self._sent(decision, item.decision_at, report)
            ref = decision.put(OUTCOME_OUTPUT, SendOutcome, (outcome,))
        except _Stored as stored:
            # A live runner's result, which the loop keeps as it is stored.
            return stored.result
        except Halt as halt:
            return decision.halted(halt)
        return decision.done(ref)

    def _sent(self, decision: StageDecision, at: datetime, report: Progress) -> SendOutcome:
        account, brokers = self._account, self._brokers
        fault = self._clock_fault(report)
        if not isinstance(brokers, Halt) and fault is None:
            self._claim(decision, at, report)
        try:
            if isinstance(brokers, Halt):
                # Nothing is sent, so no claim is written, and the loss is still read.
                raise Halt(brokers.reason)
            if fault is not None:
                # The same, on a clock past its bound, which writes no hold of its own.
                raise fault
            ready = self._before_loss(decision, at, brokers, report)
        except Halt as halt:
            raise self._read_after(decision, halt, at, report) from None

        path, view, off, targets = ready.path, ready.view, ready.off, ready.targets

        # Step 5
        past: PastStop | None = None
        try:
            path.loss(self._deployment, self._run.run, at, self._strategies)
        except Unread as unreadable:
            said = f"{unreadable.reason}. The day's loss could not be read"
            raise Halt(f"{said}{_held(account, at, unreadable.sent, said, report)}") from None
        except PastStop as fired:
            # The firing is stored, and it halts the decision once the close has gone.
            past = fired
        keep = keeper(decision, self._deployment, self._run.run, self._run.stage, at)
        pair, tries = _Pair(keep, self._run.stage, at), _Tries()
        try:
            # A cancel the broker has not answered may leave its order working or gone, so
            # neither a close nor a plan is sized beside one.
            _no_cancel_pending(view)
            view, closed = self._closes(ready, pair, tries, report)
        except Halt as halt:
            raise halt if past is None else Halt(f"{past.reason}. {halt.reason}") from None
        if past is not None:
            raise past

        # Step 6
        plan = plan_orders(
            targets,
            view.book,
            types=ready.types,
            share_step=ready.caps.share_step,
            decision_at=at,
            off=off,
            closes={name for name, order in view.live.items() if order.decision in view.closes},
        )
        entry = DecisionEntry(
            deployment=self._deployment,
            run=self._run.run,
            decision_at=at,
            targets=targets,
            orders=plan.orders,
            off=tuple(sorted(off)),
            inputs=ready.named,
            read=ready.seq,
            synced=view.through.seq,
        )
        try:
            view = recorded(account, view, lambda v: _planned(v, at, entry), report)
        except _OtherPlan as other:
            added = account.alarm(
                OTHER_PLAN(other.reason, scope=f"{self._run.run}:{at.isoformat()}"), report
            )
            raise Halt(f"{other.reason}{added}") from None
        names = [order.client_order_id for order in plan.orders]

        # Step 7
        if names:
            # A `decision` another writer's entry took the number of was recorded on a later view.
            view = account.booked(view, report)
            self._lasting(path, ready.snapshot, view, plan.orders, report)
            self._asked(path, names, report)

        # Step 8
        ended = self._sends(path, plan.orders, report, pair, ready.snapshot, tries)
        view = account.view(report)
        orders = (*closed, *plan.orders)
        return _outcome(view, at, orders, off, ended, plan.remainders, self._strategies)

    def _before_loss(
        self,
        decision: StageDecision,
        at: datetime,
        brokers: Callable[[datetime], Broker],
        report: Callable[[], None],
    ) -> _Ready:
        """Steps 2 to 4, any of whose halts `_read_after` reads the day's loss on."""
        account = self._account

        # Step 2
        for upstream in (DATA_STAGE, RECOVER_STAGE, RISK_STAGE, PORTFOLIO_STAGE):
            decision.result(upstream, self._inputs.get(upstream))
        snapshot = decision.snapshot(DATA_STAGE)
        decision.entries(RISK_STAGE, CONSTRAINTS_OUTPUT, Constraints)
        targets = decision.entries(PORTFOLIO_STAGE, TARGET_OUTPUT, TargetPortfolio)
        recovered = decision.entry(RECOVER_STAGE, BOOK_OUTPUT, Book).replayed_through
        valuation = decision.entry(RECOVER_STAGE, VALUATION_OUTPUT, Valuation)
        caps = decision.entry(RECOVER_STAGE, CAPS_OUTPUT, HardCaps)
        named = self._named(decision, at, report)
        types = {s.name: order_type(s, at) for s in self._strategies}

        # Step 3
        account.settle(report)
        # The claim is this call's own, so an open breaker refuses here, or probes once it is due.
        account.breakers(
            at, lambda: broker_at(brokers, at, decision.names).account(), report, hold=True
        )
        clocks = clock_keeper(decision, self._deployment, self._run.run, self._run.stage, at)
        path = account.path(broker_at(brokers, at, decision.names), report, clocks=clocks)
        view = account.view(report)
        made = read_broker(path, fills_since(view))
        capture = decision.fresh(
            lambda n: broker_read_key(self._deployment, self._run.run, at, n), AccountRead, made
        )
        view, seq = journal_read(
            account,
            path,
            view,
            capture.ref,
            made,
            stage=self._run.stage,
            at=at,
            clock=self._clock,
            keep=keeper(decision, self._deployment, self._run.run, self._run.stage, at),
            report=report,
        )
        view = account.view(report, book=True)
        try:
            _synced(view, recovered, seq, capture.ref, made)
        except _Differs as differs:
            held = account.hold(BOOK_DIFFERS, at, differs.reason, report)
            raise _Unproven(f"{differs.reason}{held}", sent=differs.sent) from None

        # Step 4
        off = {s.name: why for s in self._strategies if (why := path.off(s.name)) is not None}
        return _Ready(path, view, seq, off, named, types, targets, caps, snapshot, valuation)

    def _clock_fault(self, report: Callable[[], None]) -> ClockFault | None:
        """Wait for both time servers' first answers, then judge one reading of the clock.

        It runs on every decision, so a restarted worker's first decision is
        judged before it claims or plans. A cancel and the kill switch are
        served apart from it and never wait on it. It reports on each side of
        the wait, which reports nothing while it lasts.
        """
        report()
        self._wait()
        report()
        try:
            self._account.judged()
        except ClockFault as fault:
            return fault
        return None

    def _read_after(
        self, decision: StageDecision, halt: Halt, at: datetime, report: Callable[[], None]
    ) -> Halt:
        """`halt`, joined to the day's loss read after it where the reading fired or halted.

        An `Outage` and a `LeaseHeld` pass through with no reading. A loss read
        inside its stop leaves `halt` as it is, and a joined halt keeps its cause,
        except after a sync halt of `_Unproven`. There the journal's book the
        loss is measured on may not be the broker's, so a reading inside the
        stop proves nothing, and the account holds under `loss_unread` as on a
        loss that could not be read.
        """
        # No step before 5 takes the account's lease today. A `LeaseHeld` passes through, so a
        # step before the loss that takes the lease one day halts as a send's held lease does.
        if isinstance(halt, (Outage, LeaseHeld)):
            return halt
        said = self._loss_after(halt.reason, at, f"the decision halted: {halt.reason}", report)
        if not said and isinstance(halt, _Unproven):
            said = (
                ". The day's loss could not be read, since the book it is measured on may differ "
                "from the broker's"
            )
            said += _held(self._account, at, halt.sent, f"{halt.reason}{said}", report)
        return decision.joined(halt, f"{halt.reason}{said}") if said else halt

    # Step 1

    def _claim(self, decision: StageDecision, at: datetime, report: Progress) -> None:
        """Write this call's claim, or wait on a live runner's, or take a gone runner's stage over.

        A live runner's stored result ends the wait by `_Stored`, and so does the
        takeover's halt, which it stores itself. Only `__call__` catches it. A
        process built with no runner halts on another call's claim, taking
        nothing over, since it cannot tell whether that call ended.
        """
        key = claim_key(self._deployment, self._run.run, at)
        runner = self._runner
        claim = claim_of(secrets.token_hex(16), self._writer, runner)
        if runner is not None and not runner.whole:
            # Only the names of the facts, never their values.
            missing = ", ".join(runner.missing)
            self._account.alarm(
                CLAIM_NO_RUNNER(
                    f"{key} is claimed with no runner, since the host handed in no well formed "
                    f"{missing}. Another instance reads the claim's runner as alive and waits",
                    scope=key,
                ),
                report,
            )
        claimed = self._storage.claim(key, encode(claim))
        report()
        if claimed:
            return
        if runner is None:
            self._taken(key, at, report, ended=False)
        self._wait_on(decision, key, at, report)
        self._take_over(decision, key, at, report)

    def _found(self, key: str) -> tuple[bool, Claim | None]:
        """Whether the claim at `key` was read, and the claim it holds where it names a runner."""
        try:
            data = self._storage.find_blob(key)
        except Halt:
            return False, None
        return data is not None, None if data is None else read_claim(data)

    def _wait_on(self, decision: StageDecision, key: str, at: datetime, report: Progress) -> None:
        """Wait while the claim's runner is alive, and return once it is gone.

        A runner gone at once returns after one read of the stored result. Otherwise it
        reads the day's loss once, firing the stop only on a reading past it,
        since a live runner may be sending well. It stores nothing, unless that
        reading halted while the process holds a blob S3 has not stored, such as
        the firing's `stop.json`, as `_wait_halt` says. A result
        stored ends the wait with `_Stored`, whether or not the runner lives, as
        the loop keeps what is stored. A stop asked ends it with `Stopped`.

        Its page once the wait passes `WAITED_LONG` is held while the runner may
        be looking up an order it sent, as `_held_until` says, so a person is not
        told to pull the kill switch while the runner's lookups run.
        """
        result = result_key(self._deployment, self._run.run, at, self._run.stage)
        read, claim = self._found(key)
        if gone(claim, self._runner, self._stops, self._ended_file):
            # A runner that stored its result and then ended left the decision finished.
            self._if_stored(result, at)
            return
        where = (self._deployment, self._run.run, at)
        try:
            self._account.settle(report)
            self._account.loss(
                where, self._strategies, report, after=f"{key} holds a live call's claim"
            )
        except Halt as halt:
            # An unread loss, an outage and a firing each page or are journaled where they
            # need to, and the runner reads the fired stop before its next order. The latch's
            # create of `stop.json` waits out the store's deadline with no report, and so may
            # the record's, so a report on each side keeps the loop's heartbeat going.
            report()
            self._wait_halt(decision, halt, at)
            report()
        started = self._clock.monotonic()
        alarmed: float | None = None
        held: datetime | None = None
        while True:
            self._if_stored(result, at)
            if not read:
                read, claim = self._found(key)
            if gone(claim, self._runner, self._stops, self._ended_file):
                # The runner may have stored its result between the read above and this one.
                self._if_stored(result, at)
                return
            waited = self._clock.monotonic() - started
            if waited > WAITED_LONG and (alarmed is None or waited - alarmed >= REPEAT):
                now = self._clock.now()
                if held is None or now > held:
                    held = self._held_until(at, report)
                if held is not None and now <= held:
                    report()
                    if report.wait_for_stop(POLL):
                        raise Stopped(f"asked to stop while waiting on the claim at {key}")
                    continue
                alarmed = waited
                said = _waiting(
                    key,
                    at,
                    self._account.alias,
                    read,
                    claim,
                    self._runner,
                    waited,
                    listed=ended_vms(self._ended_file) is not None,
                )
                self._account.alarm(CLAIM_WAIT_LONG(said, scope=key), report)
            report()
            if report.wait_for_stop(POLL):
                raise Stopped(f"asked to stop while waiting on the claim at {key}")

    def _wait_halt(self, decision: StageDecision, halt: Halt, at: datetime) -> None:
        """Store `halt` at the decision's `wait_halt_key` where the process holds an unstored blob.

        The wait ends with the runner's result, so this instance's halt is never
        the decision's. Where the process holds a blob S3 has not stored, such
        as a firing whose journal entry and `stop.json` were both refused, the
        record names each, and the supervisor's stop waits until every one lands,
        as `runtime.supervisor.marks` says. Where it holds none, nothing is stored.

        It is written through `Storage.hold_create`, so a record S3 refuses is held
        too: every later halt names it, the receive loop retries it and keeps the
        process alive until it lands. Its error is swallowed, because one raised
        here would be stored as the decision's send result, in place of the
        runner's whenever it landed first. Of the cases design.md's `#### Who
        stores the stop, and when` names, two write a line to standard error: an
        error before the store held the record, and an earlier halt with other
        bytes already at the key, which stands for this one. A line pages nobody. The store's outage
        page and the stop timer's page for a worker that still holds a blob tell
        the owner, and the line says why the stop did not wait.
        """
        if not self._storage.unstored():
            return
        key = wait_halt_key(self._deployment, self._run.run, at)
        try:
            data = encode(decision.halted(halt))
            stands = self._storage.hold_create(key, data)
        except Exception as error:
            # One the store took is held and retried, and paged by the store once its deadline
            # passes. One that never reached it is held by nothing.
            if not any(ref.key == key for ref in self._storage.unstored()):
                _line(
                    f"{key} was neither stored nor held: {type(error).__name__}, so the run's "
                    "stop waits for no blob through this halt"
                )
            return
        if stands.sha256 != sha256_of(data):
            _line(
                f"{key} holds an earlier halt with other bytes, which stands for this one, so "
                "the run's stop waits for what that halt names, not this one"
            )

    def _held_until(self, at: datetime, report: Callable[[], None]) -> datetime | None:
        """Until when the wait holds its page, or `None` where it pages now.

        It holds only while the journal shows an order of the decision `Sending`
        or `InDoubt`, read when `WAITED_LONG` passes and again when each hold
        ends, since both instances start together before any `sending` exists
        and a later order can be sent after it. A hold runs until
        `retrying.BOUND` past the newest `sending` of the decision, and never
        past its cancel cutoff less `retrying.MARGIN`. A journal that cannot be
        read holds nothing, so the wait pages as it would with no order in
        doubt, and so does a runner that keeps reporting but has stalled.
        """
        try:
            view = self._account.view(report)
        except Halt:
            return None
        found = [view.orders.get(o.client_order_id) for o in view.orders_at(at)]
        if not any(o is not None and o.state in DOUBTFUL for o in found):
            return None
        sent = [o.sent_at for o in found if o is not None and o.sent_at is not None]
        if not sent:
            return None
        return min(max(sent) + BOUND, cancel_cutoff(at, load_sessions()) - RETRY_MARGIN)

    def _if_stored(self, key: str, at: datetime) -> None:
        """End the wait with `_Stored` where the send result at `key` is stored."""
        stored = self._stored(key, at)
        if stored is not None:
            raise _Stored(stored)

    def _stored(self, key: str, at: datetime) -> DecisionResult | None:
        """The send result stored at `key`, or `None` where none is, or it cannot be read yet."""
        try:
            return self._storage.read_result(key, at)
        except Halt:
            return None

    def _take_over(self, decision: StageDecision, key: str, at: datetime, report: Progress) -> None:
        """Take a gone runner's stage over, sending no new order, and end with its halt.

        `take_over` settles the plan under the account's lease and stores the
        halt as this decision's send result before it lets the lease go. The
        stored result ends the call by `_Stored`, whether this takeover's halt
        or another taker's result landed first. While another handler holds
        the lease it waits, and a result another taker stores ends the wait. A
        broker this decision cannot build, or a takeover that halts before its
        steps, halts as a claim with no takeover does, naming why.
        """
        brokers = self._brokers
        assert not isinstance(brokers, Halt)
        result = result_key(self._deployment, self._run.run, at, self._run.stage)
        try:
            path = self._account.path(broker_at(brokers, at, decision.names), report)
        except Halt as halt:
            self._taken(key, at, report, ended=True, failed=f"no broker was built: {halt.reason}")
        keep = keeper(decision, self._deployment, self._run.run, self._run.stage, at)
        ended: list[bool] = []

        def store(halt: Halt) -> DecisionResult:
            ended.append(True)
            return self._storage.put_result(result, decision.halted(halt))

        try:
            stored = take_over(
                self._account,
                path,
                at,
                key=key,
                keep=keep,
                stage=self._run.stage,
                strategies=self._strategies,
                where=(self._deployment, self._run.run, at),
                clock=self._clock,
                report=report,
                waited=lambda: self._if_stored(result, at),
                store=store,
            )
        except Outage:
            raise
        except Halt as halt:
            if ended:
                raise
            self._taken(key, at, report, ended=True, failed=halt.reason)
        raise _Stored(stored)

    def _taken(
        self, key: str, at: datetime, report: Progress, *, ended: bool, failed: str = ""
    ) -> None:
        """Halt on another call's claim, naming where each planned order stands and the loss.

        `failed` says why a gone runner's stage was not taken over.
        """
        account = self._account
        account.settle(report)
        view = account.view(report)
        said, doubts = _standing(view, at)
        added = ""
        for number, (doubt, rule) in enumerate(doubts):
            alarm = CLAIM_TAKEN(
                f"{doubt}, and {key} holds another call's claim{rule}", scope=f"{key}#{number}"
            )
            added = account.alarm(alarm, report) or added
        whose = ", whose runner is gone" if ended else ""
        reason = f"{key} holds another call's claim{whose}, so this one sends nothing: {said}"
        if failed:
            reason = f"{reason}. Its stage was not taken over, and nothing is cancelled: {failed}"
        loss = self._loss_after(
            reason,
            at,
            f"{key} held another call's claim",
            report,
            unread=at not in view.decided,
        )
        raise Halt(f"{reason}{loss}{added}")

    def _loss_after(
        self, halted: str, at: datetime, after: str, report: Callable[[], None], unread=False
    ) -> str:
        """What a halt says of the day's loss read after it, as words to join to `halted`.

        The reading touches no broker, so it runs whether or not one was built.
        A reading past its stop fires the stop, as step 5 does, and a reading
        inside it adds nothing. One whose inputs halt adds why, and names a reason
        it shares with `halted` only once. An `Outage` fires nothing, since the
        outage has already paged, except under `unread`. `after` names `halted`
        in a firing's entry, and `unread` fires the stop with no reading where an
        input halts or a store does not answer, for the claim's halt with no
        `decision` entry.
        A reading an input kept from the loss, and a firing with no reading on
        such an input, hold the account under `loss_unread` unless the reading read a
        journal with no `sending` entry. An outage holds nothing, since its store could not take
        the hold either.
        """
        where = (self._deployment, self._run.run, at)
        return _loss_words(self._account, where, self._strategies, halted, after, report, unread)

    # Step 6

    def _named(
        self, decision: StageDecision, at: datetime, report: Callable[[], None]
    ) -> dict[str, BlobRef]:
        """Every file the plan is made from, by the name a `decision` entry gives it."""
        run = self._run
        inputs = read_inputs(self._storage, self._deployment, run.run, at, report)
        named = dict(inputs.refs)
        portfolio = decision.result(PORTFOLIO_STAGE)
        target = output_key(self._deployment, run.run, at, PORTFOLIO_STAGE, TARGET_OUTPUT)
        listed = [ref for ref in portfolio.outputs if ref.key == target]
        named["targets"] = listed[0]
        read = portfolio.header.inputs
        portfolio_key = result_key(self._deployment, run.run, at, PORTFOLIO_STAGE)
        for strategy in sorted(s.name for s in self._strategies):
            for component, output, name in (
                (ALPHA_COMPONENT, FORECAST_OUTPUT, "forecast"),
                (COST_COMPONENT, SCHEDULE_OUTPUT, "schedule"),
            ):
                key = output_key(self._deployment, run.run, at, f"{component}/{strategy}", output)
                sha256 = read.get(key)
                if sha256 is None:
                    raise Halt(f"{portfolio_key} names no {key}, which the plan is made from")
                named[f"{name}/{strategy}"] = BlobRef(key, sha256)
        return named

    # Step 5's close

    def _closes(
        self, ready: _Ready, pair: _Pair, tries: _Tries, report: Progress
    ) -> tuple[View, tuple[OrderIntent, ...]]:
        """Close what each strategy a broker's own trade stopped still holds, and return its orders.

        A strategy is closing while its newest `outside_fill` is the broker's own
        trade, no switch-on follows it, and `off.json` is still the version that
        entry names. Each one that still holds something gets one `close` entry at
        this decision, stored before any order of it, and then each leg goes out
        and ends on its own, as `_leg` says. A decision that already holds the
        entry sends nothing new.

        The page that a close is first planned goes before the first `close` of
        its trade is recorded. So a process killed between the two leaves no
        `close` entry, and the next decision pages again, where the other order
        would leave a close nobody was told of.

        A leg refused on a cap, or held, stops no other strategy, unless its cause
        holds the account, as a quote too old can. An off switch or a strategy's
        halt nobody can read halts the stage before the plan of a close, and
        `_leg` says what halts it after.
        """
        account, path, at = self._account, ready.path, pair.at
        view = ready.view
        gone: list[OrderIntent] = []
        for strategy in sorted(ready.types):
            view = account.booked(view, report)
            fill = view.closing(strategy)
            # A strategy whose off switch was absent as the stage read it is not closing.
            if fill is None or strategy not in ready.off:
                continue
            if view.close_at(at, strategy) is not None:
                continue
            type_, time_in_force = ready.types[strategy]
            orders = plan_close(
                strategy,
                view.book,
                type=type_,
                time_in_force=time_in_force,
                share_step=ready.caps.share_step,
                decision_at=at,
                mark=lambda i: mark(ready.snapshot, i, ready.valuation.session, at),
            )
            if not orders:
                continue
            stopping = path.close_held(view, strategy, fill)
            if stopping is not None:
                if not stopping.declined:
                    self._leg_open(strategy, at, "strategy-halt", stopping.reason, report)
                continue
            if all(entry.fill != fill for entry in view.closes.values()):
                account.alarm(
                    CLOSE_PLANNED(
                        f"the close of what {strategy} still holds after the broker's own trade, "
                        f"which entry {fill} confirmed, is first planned at the decision of "
                        f"{at.isoformat()}. Each later decision plans again what is left. Leave "
                        f"{strategy} off until it holds nothing, since `ithildin strategy on` ends "
                        "the close",
                        scope=f"{strategy}:{fill}",
                    ),
                    report,
                )
            entry = CloseEntry(
                deployment=self._deployment,
                run=self._run.run,
                decision_at=at,
                strategy=strategy,
                fill=fill,
                orders=orders,
                inputs={name: ready.named[name] for name in _CLOSE_INPUTS},
                read=ready.seq,
                synced=view.through.seq,
            )
            view = recorded(account, view, lambda v, e=entry: _close_planned(v, e), report)
            planned = view.close_at(at, strategy)
            if planned is None or view.closes[planned] != entry:
                # A switch-on ended it first, or another writer planned it.
                continue
            gone.extend(orders)
            for place in range(len(orders)):
                self._leg(path, orders, place, pair._replace(close=True), tries, fill, report)
            view = account.view(report, book=True)
        return view, tuple(gone)

    def _leg(
        self,
        path: OrderPath,
        orders: tuple[OrderIntent, ...],
        place: int,
        pair: _Pair,
        tries: _Tries,
        fill: int,
        report: Progress,
    ) -> None:
        """Send one leg of a close, and page the cause where it stays open.

        No end of it cancels another leg. A refused, rejected or held leg returns,
        and the next decision plans it again. A leg in doubt is looked up as any
        order is. In three cases each later leg is journaled `abandoned` and the
        stage halts: the leg stays in doubt, a stop was asked during the lookups,
        or the gate refused the leg because the loss stop could not be read. An
        `Outage` of the path halts it too, and so does a journal that cannot be read
        after the send. The next recover then settles the rest.
        """
        order = orders[place]
        name = order.client_order_id
        failed: Halt | None = None
        state: OrderState | None = None
        try:
            state = path.send(name, paged=False)
        except Outage:
            # The path raises one only before the broker's call, and the next recover settles
            # each leg of the entry never sent.
            raise
        except Halt as halt:
            failed = halt
        except Exception as error:
            failed = Halt(f"the call for {name} raised {error_name(error)}")
        if state in _WHOLE:
            return
        halted = failed if failed is not None else Halt(f"the order {name} is {state}")
        said: list[str] = []
        view = self._read(said, report)
        if view is None:
            why = ". ".join(dict.fromkeys([halted.reason, *said]))
            if halted.after_call or state in DOUBTFUL:
                self._page_in_doubt((order,), 0, None, why, report, pair, tries, looked=False)
            raise Halt(why)
        found = view.orders.get(name)
        journaled = None if found is None else found.state
        if journaled in DOUBTFUL:
            try:
                self._retried(path, (order,), 0, [], halted, journaled, tries, report, pair)
            except Outage:
                raise
            except Halt as halt:
                halted = failed = halt
                view = self._read(said, report)
                found = None if view is None else view.orders.get(name)
                journaled = None if found is None else found.state
                if view is None or journaled in DOUBTFUL:
                    self._later_legs(path, orders[place + 1 :], halt.reason, [halt.reason, *said])
            else:
                # The lookup found it at the broker, so no fault leaves it open.
                journaled, failed = OrderState.ACKNOWLEDGED, None
            if report.stopping():
                why = f"the stage was asked to stop while it looked up {name}"
                self._later_legs(path, orders[place + 1 :], why, [why])
            if journaled in _WHOLE and failed is None:
                return
        if journaled is None or journaled in NOT_SENT:
            path.abandon(name, halted.reason)
        assert view is not None
        cause, words = self._why_open(path, view, order, fill, journaled, failed)
        if cause is not None:
            self._leg_open(order.strategy, pair.at, cause, words, report)
        if failed is not None and path.refused_on(name) is Limit.STOP:
            # The loss stop refuses a leg its close covers only where it cannot be read. That is
            # missing input, so no more goes.
            self._later_legs(path, orders[place + 1 :], failed.reason, [failed.reason])

    def _later_legs(
        self, path: OrderPath, orders: tuple[OrderIntent, ...], why: str, said: list[str]
    ) -> NoReturn:
        """Journal each leg of a close not yet sent `abandoned` for `why`, and halt with `said`."""
        for order in orders:
            try:
                path.abandon(order.client_order_id, f"an earlier leg of its close stopped: {why}")
            except Outage as outage:
                said.append(outage.reason)
                break
            except Halt as halt:
                said.append(halt.reason)
        raise Halt(". ".join(dict.fromkeys(said)))

    def _why_open(
        self,
        path: OrderPath,
        view: View,
        order: OrderIntent,
        fill: int,
        state: OrderState | None,
        failed: Halt | None,
    ) -> tuple[str | None, str]:
        """The cause a leg of a close stays open for, and its words, with no order or quantity.

        The cause is `None` where the close is over, since a person ended it.
        """
        name, instrument = order.client_order_id, order.instrument
        limit = path.refused_on(name) if state is OrderState.REFUSED else None
        if limit is not None and limit is not Limit.STOP:
            return f"refused-{limit}", f"the gate refuses its {instrument} leg on {limit}"
        if state is OrderState.REJECTED:
            return f"{state}", (
                f"the broker rejected its {instrument} leg, and journal entry "
                f"{view.orders[name].entries[-1].seq} holds the broker's answer"
            )
        if failed is not None:
            said = failed.reason.replace(f"the order {name}", "the leg").replace(name, "the leg")
            held_back = state is None or state in (*NOT_SENT, OrderState.ABANDONED)
            return "held" if held_back else f"{state}", f"its {instrument} leg stopped: {said}"
        if state is OrderState.ABANDONED:
            stopping = path.close_held(view, order.strategy, fill)
            if view.closing(order.strategy) != fill or (stopping and stopping.declined):
                return None, ""
            # What held it can end before this read, as an old match record does.
            seq = view.orders[name].entries[-1].seq
            why = f"nothing holds it now, and journal entry {seq} says why it ended"
            why = stopping.reason if stopping else why
            return "strategy-halt", f"its {instrument} leg is not sent: {why}"
        return f"{state}", f"its {instrument} leg is {state}"

    def _leg_open(
        self, strategy: str, at: datetime, cause: str, words: str, report: Callable[[], None]
    ) -> None:
        """Page once a session, in this process, for each cause that leaves a leg of a close open.

        Two reasons that differ only in their numbers, such as a time, are one cause.
        """
        key = (load_sessions().opened_by(at).day, strategy, re.sub(r"[0-9]+", "", words))
        if key in self._open:
            return
        self._open.add(key)
        reason = (
            f"the close of what {strategy} holds after the broker's own trade is not done: "
            f"{words}. The next decision plans again what is left"
        )
        self._account.alarm(CLOSE_LEG_OPEN(reason, scope=f"{strategy}:{cause}"), report)

    # Step 7

    def _lasting(
        self,
        path: OrderPath,
        snapshot: Snapshot,
        view: View,
        orders: tuple[OrderIntent, ...],
        report: Callable[[], None],
    ) -> None:
        """Halt, sending nothing, where a quote the plan's gate checks will mark would not last.

        The gate marks each instrument the book holds or has a working order
        in, and the order's own, and an order approved before counts as
        working. So a leg checked after its partner went reads every one of
        these, and each quote the snapshot holds of them is judged at the
        margin past `now`. An instrument with no quote is marked at its close,
        which does not age. Where any of these quotes fails at `now` itself,
        the whole plan is left to the gate, whose halt on it is the quote's own
        fault rather than the plan's time, so no fault at `now` is hidden
        behind another quote's margin. `now` comes from a judged reading, and a
        clock past its bound ends the plan with nothing sent and writes no
        `quote_aged` hold, since a fast clock would read every quote as aged.
        """
        names = [order.client_order_id for order in orders]
        aged = self._aged(snapshot, view, orders)
        if aged is None:
            return
        why, holds = aged
        if not holds:
            self._none_sent(path, names, why, [why], report)
        # The caps decide whether this holds the account: on live every cause holds, and the
        # drafts for shadow and paper leave quote_aged out, so the decision halts alone there.
        holding = self._account.hold(QUOTE_AGED, snapshot.decision_at, why, report)
        self._none_sent(path, names, why, [f"{why}{holding}"], report)

    def _aged(
        self, snapshot: Snapshot, view: View, orders: tuple[OrderIntent, ...]
    ) -> tuple[str, bool] | None:
        """Why a quote the gate checks for `orders` would not last them, and whether that holds.

        It gives `None` where every quote lasts, or where any fails at `now`
        itself and the gate is left to judge it. A clock past its bound gives
        its fault and no hold, as `_lasting` says.
        """
        try:
            now = self._account.judged()
        except ClockFault as fault:
            return fault.reason, False
        margin = MARGIN * len(orders)
        later = now + margin
        marked: set[InstrumentId] = {
            *held(view.account_book),
            *(order.instrument for order in orders),
        }
        faults = []
        for instrument in sorted(marked):
            if instrument not in snapshot.quotes:
                continue
            try:
                require_quote(snapshot, instrument, now)
            except Halt:
                return None
            try:
                require_quote(snapshot, instrument, later)
            except Halt as halt:
                faults.append(halt.reason)
        if not faults:
            return None
        seconds = margin // timedelta(seconds=1)
        count = f"{len(orders)} order{'' if len(orders) == 1 else 's'}"
        reason = (
            f"each quote passes now, at {now.isoformat()}, and these fail at {later.isoformat()}, "
            f"the margin of {seconds} seconds for the plan's {count}: {'; '.join(faults)}. So an "
            "order's gate check could meet a quote past its maximum"
        )
        return f"a quote would not last its plan: {reason}", True

    def _asked(self, path: OrderPath, names: list[str], report: Callable[[], None]) -> None:
        """Ask the gate about the whole plan, and end every order of it where any is refused.

        An order refused, or one whose check raised, sends nothing. The steps
        up to the `verdict` run again for each order up to it, which journals
        an `intent` and a `verdict` for each, or an `intent` and an `abandoned`
        for one that raised. Then each order still `Approved` and each with no
        entry is journaled `abandoned`. The caps can be rewritten between the
        two asks, so an order the second approves is abandoned too. A store
        that stops answering, or a journal that cannot be read, stops those
        abandons, and the next recover journals them instead, where any order
        of the plan has an entry. A plan none of whose orders has one stays so.
        """
        try:
            answers = path.ask(names)
        except Outage as outage:
            # It paged, and no order has an entry, so nothing is read or journaled.
            why = f"the gate could not be asked: {outage.reason}"
            self._none_sent(path, names, why, [outage.reason], report, down=True)
        refused = next((a for a in answers if not a.approved), None)
        if refused is None:
            return
        reason = refused.reason
        said = [reason]
        why = f"a partner in its plan was refused: {reason}"
        # A store that stopped answering alarmed once already, and each later read or abandon
        # would page the same outage, so none is tried once one is met.
        down = False
        try:
            path.hold(names)
        except Outage as outage:
            said.append(outage.reason)
            down = True
        except Halt as halt:
            said.append(halt.reason)
        self._none_sent(path, names, why, said, report, down=down)

    def _none_sent(
        self,
        path: OrderPath,
        names: list[str],
        why: str,
        said: list[str],
        report: Callable[[], None],
        down: bool = False,
    ) -> None:
        """Journal each order of the plan not yet ended `abandoned` for `why`, alarm and halt.

        Where the journal refused an `abandoned`, the halt names it.
        `down` says a store has stopped answering. Its alarm went, and each later
        read or abandon would page the same outage, so none is tried, and one
        that is met stops the rest. A journal that cannot be read takes no
        abandon either. The next recover journals each order left so, where any
        order of the plan has an entry.
        """
        view = None if down else self._read(said, report)
        for name in [] if view is None else names:
            order = view.orders.get(name)
            if order is None or order.state in NOT_SENT:
                try:
                    path.abandon(name, why)
                except Outage as outage:
                    said.append(outage.reason)
                    break
                except Halt as halt:
                    said.append(halt.reason)
        reason = ". ".join(said)
        scope = names[0] if names else self._run.run
        added = self._account.alarm(NOTHING_SENT(f"nothing is sent: {reason}", scope=scope), report)
        raise Halt(f"nothing is sent: {reason}{added}")

    # Step 8

    def _sends(
        self,
        path: OrderPath,
        orders: tuple[OrderIntent, ...],
        report: Progress,
        pair: _Pair,
        snapshot: Snapshot,
        tries: _Tries,
    ) -> dict[str, str]:
        """Send each order in the plan's order, and return each strategy whose plan ended short.

        Each is mapped to why. A strategy switched off with no leg at the
        broker ends there, and the other strategies' orders go on. An order
        whose send leaves the journal showing it `Sending` or `InDoubt` is
        looked up, and never sent again, as `_retried` says, and the plan goes
        on only where the order settles accepted and no stop was asked during
        the lookups. A stop ends the plan once they finish, so no later order
        goes out past the stop timeout. Anything else that stops an
        order halts the stage once each order not yet sent is journaled
        `abandoned`, with an alarm naming every leg's state. `tries` is the
        stage's one window of lookups, which a close's orders share.
        """
        ended: dict[str, str] = {}
        went: dict[str, list[str]] = {}
        for place, order in enumerate(orders):
            name, strategy = order.client_order_id, order.strategy
            sent = [n for names in went.values() for n in names]
            failed: Halt | None = None
            try:
                if strategy in ended:
                    path.abandon(name, f"{strategy}'s plan ended: {ended[strategy]}")
                    continue
                state = path.send(name, paged=False)
            except Outage as outage:
                # The path raises an `Outage` only before the broker's call.
                self._failed(path, orders, place, outage, sent, report, pair)
            except Halt as halt:
                failed, state = halt, None
            except Exception as error:
                why = Halt(f"the call for {name} raised {error_name(error)}")
                self._failed(path, orders, place, why, sent, report, pair)
            if state is OrderState.ACKNOWLEDGED:
                went.setdefault(strategy, []).append(name)
                continue
            if state is OrderState.ABANDONED and not went.get(strategy):
                ended[strategy] = f"{name} was not sent, since {strategy} is off"
                continue
            # The tries key on the journal, not on what the send returned, since a send can
            # leave an order in doubt by a return, by a halt, or by an answer it holds in memory.
            said = [] if failed is None else [failed.reason]
            view = self._read(said, report)
            found = None if view is None else view.orders.get(name)
            journaled = None if found is None else found.state
            if failed is None:
                failed = Halt(f"the order {name} is {state}")
            if journaled not in DOUBTFUL:
                if view is None and (failed.after_call or state in DOUBTFUL):
                    # The journal cannot say, and the send left the order where it may be at the
                    # broker, so it pages as unanswered, since its submit sent no page of its own.
                    why = ". ".join(dict.fromkeys([failed.reason, *said]))
                    self._page_in_doubt(orders, place, None, why, report, pair, tries, looked=False)
                self._failed(path, orders, place, failed, sent, report, pair, journaled or state)
            self._retried(path, orders, place, sent, failed, journaled, tries, report, pair)
            went.setdefault(strategy, []).append(name)
            if report.stopping() and orders[place + 1 :]:
                # The lookups finished under a stop, so the stage honours it now and sends no later
                # order, since a later leg's send and its cancel would run past the stop timeout.
                # `_failed` cancels the accepted leg whose partner did not go.
                why = Halt(
                    f"the stage was asked to stop while it looked up {name}, so it sends no later "
                    "order of its plan"
                )
                self._failed(path, orders, place + 1, why, [*sent, name], report, pair, unsent=True)
            self._still_lasting(path, snapshot, orders, place, [*sent, name], report, pair)
        return ended

    def _retried(
        self,
        path: OrderPath,
        orders: tuple[OrderIntent, ...],
        place: int,
        sent: list[str],
        failed: Halt,
        state: OrderState,
        tries: _Tries,
        report: Progress,
        pair: _Pair,
    ) -> None:
        """Look the order at `place` up until it settles, and return only where it settled accepted.

        It calls `OrderPath.settle` about every `retrying.INTERVAL` seconds, with
        the account's lease free between tries, and never sends the order again.
        The stage has one window, which the first order it tries opens, as
        `retrying.window_end` says, and its tries are capped at `retrying.TRIES`.
        The window reads the account's clock, which stamped `sent_at`, and the
        pause between tries is the account's, which no stop ends, in steps of
        `retrying.PAUSE` with a report between them.

        The plan goes on only where the order settles `Acknowledged`, from a copy
        that shows it working or filled or from an answer the journal had not
        taken. Every other end goes to `_failed`: a rejected order, one whose copy
        shows it cancelled, expired, pending a cancel or in a state the platform
        does not map, which `_failed` names as not accepted, a halt that is not
        `StillInDoubt`, an outage and the window's end. An order still `Sending`
        or `InDoubt` at the end pages once, before the legs' page.
        """
        name = orders[place].client_order_id
        clock = self._account.clock()
        reason = failed.reason
        # The last view read, so a page sent where a later read fails still names the `sending`.
        last: View | None = None
        while True:
            said = [reason]
            view = self._read(said, report)
            if view is None:
                halt = Halt(". ".join(said))
                self._page_in_doubt(orders, place, view, reason, report, pair, tries, last=last)
                # Where no further try could start, a leg its last try looked up is not settled
                # again, as `_ran_out` says. Where one could, it is, as on `main`, so a read that
                # fails once mid-window does not cancel a pair a settle would keep whole. A later
                # order's abandon can still carry that settle past the window's end, as #620 says.
                settled = frozenset()
                if name in tries.tried:
                    due = clock.now() + timedelta(seconds=INTERVAL)
                    # A leg is tried only once the window's end is set. Should it ever be
                    # unset, the cancel still runs, where an `assert` would raise before it,
                    # and a leg with tries left is settled again. #630 holds two more `assert`s
                    # in this stage.
                    if tries.made >= TRIES or (tries.end is not None and due > tries.end):
                        settled = frozenset({name})
                self._failed(path, orders, place, halt, sent, report, pair, state, settled=settled)
            last = view
            found = view.orders.get(name)
            if found is not None:
                state = found.state
                if tries.end is None:
                    sent_at = found.sent_at if found.sent_at is not None else pair.at
                    tries.end = window_end(sent_at, pair.at, load_sessions())
            if state not in DOUBTFUL:
                break
            self._paged_on_stop(orders, place, view, reason, report, pair, tries)
            end = tries.end
            assert end is not None
            # No try starts after the window's end, so a pause that would carry the next one past
            # it ends the tries now, and so does a pause that ran long.
            due = clock.now() + timedelta(seconds=INTERVAL if tries.made else 0.0)
            if tries.made >= TRIES or due > end:
                self._ran_out(path, orders, place, sent, reason, state, view, report, pair, tries)
            if tries.made:
                self._paused(report)
                if clock.now() > end:
                    self._ran_out(
                        path, orders, place, sent, reason, state, view, report, pair, tries
                    )
            tries.made += 1
            tries.tried.add(name)
            try:
                settled = path.settle(name, pair.keep, pair.stage, pair.at)
            except StillInDoubt as still:
                reason = still.reason
                continue
            except LookupUnstored as unstored:
                # Only the lookup's blob failed, so the journal is read again and the plan ends.
                halt = Halt(f"{reason}. {unstored.reason}")
                self._ended(path, orders, place, sent, halt, report, pair, tries, view)
            except Outage as outage:
                # A journal write failed, so no further write is tried, and the order is named
                # as the journal last showed it, which may be at the broker.
                halt = Outage(f"{reason}. {outage.reason}")
                self._page_in_doubt(orders, place, view, halt.reason, report, pair, tries)
                self._failed(path, orders, place, halt, sent, report, pair, state)
            except Halt as halt:
                halt = Halt(f"{reason}. {halt.reason}")
                self._ended(path, orders, place, sent, halt, report, pair, tries, view)
            except Exception as error:
                halt = Halt(f"{reason}. The settle of {name} raised {error_name(error)}")
                self._ended(path, orders, place, sent, halt, report, pair, tries, view)
            state = settled.state
            if state in DOUBTFUL:
                reason = settled.said or reason
                continue
            copy = settled.copy
            if state in _WHOLE and copy in _WORKING_COPY:
                return
            halt = Halt(f"the order {name} is {state}" + _copied(copy))
            self._failed(
                path, orders, place, halt, sent, report, pair, state, **_routed(name, copy)
            )
        # The journal shows the order settled by another writer, such as the kill switch's pass.
        if state in _WHOLE:
            return
        self._failed(
            path, orders, place, Halt(f"the order {name} is {state}"), sent, report, pair, state
        )

    def _paused(self, report: Callable[[], None]) -> None:
        """Wait one interval between two tries, with the pause no stop ends, reporting in steps."""
        left = INTERVAL
        while left > 0:
            step = min(PAUSE, left)
            self._account.pause(step)
            left -= step
            report()

    def _ended(
        self,
        path: OrderPath,
        orders: tuple[OrderIntent, ...],
        place: int,
        sent: list[str],
        halt: Halt,
        report: Progress,
        pair: _Pair,
        tries: _Tries,
        last: View | None = None,
    ) -> NoReturn:
        """End the tries on a halt that is not `StillInDoubt`, reading the journal again first.

        An order another writer settled reads as settled, so a leg the kill
        switch cancelled ends the plan by its state, and the switch check before
        each send stops any later leg. `_kept_whole` does not settle the order
        again, since its last try ended in this halt, so a lookup the store did
        not take leaves the cancel of an accepted leg to go ahead. A journal
        that cannot be read pages the order as still unanswered, since its last
        read, `last`, showed it so, and the page names its `sending` from that read.
        """
        name = orders[place].client_order_id
        said = [halt.reason]
        view = self._read(said, report)
        found = None if view is None else view.orders.get(name)
        state = None if found is None else found.state
        if view is None or state in DOUBTFUL:
            self._page_in_doubt(orders, place, view, halt.reason, report, pair, tries, last=last)
        settled = frozenset({name}) if name in tries.tried else frozenset()
        self._failed(
            path, orders, place, Halt(". ".join(said)), sent, report, pair, state, settled=settled
        )

    def _ran_out(
        self,
        path: OrderPath,
        orders: tuple[OrderIntent, ...],
        place: int,
        sent: list[str],
        reason: str,
        state: OrderState | None,
        view: View | None,
        report: Progress,
        pair: _Pair,
        tries: _Tries,
    ) -> NoReturn:
        """End the plan on an order still unanswered once the window has ended, and page it once.

        `_kept_whole` does not settle that leg again where its last try was a
        fresh lookup. One the window had closed on before any try of it gets
        `_kept_whole`'s one settle, as an order the stage does not look up does.
        """
        name = orders[place].client_order_id
        assert tries.end is not None
        reason = f"{reason}. No lookup settled it by {tries.end.isoformat()}"
        self._page_in_doubt(orders, place, view, reason, report, pair, tries)
        settled = frozenset({name}) if name in tries.tried else frozenset()
        self._failed(path, orders, place, Halt(reason), sent, report, pair, state, settled=settled)

    def _paged_on_stop(
        self,
        orders: tuple[OrderIntent, ...],
        place: int,
        view: View | None,
        reason: str,
        report: Progress,
        pair: _Pair,
        tries: _Tries,
    ) -> None:
        """Page the order in doubt before the next try where a stop was asked, as tries may be cut.

        The tries go on, since both instances and the supervisor stop together and
        the next start may come the next morning, and the order's exit sends no
        second page. Once they finish, `_sends` ends the plan, unless they settle the
        plan's last order accepted, which leaves the plan whole.
        """
        if tries.stopped or not report.stopping():
            return
        tries.stopped = True
        self._page_in_doubt(orders, place, view, reason, report, pair, tries, stopping=True)

    def _page_in_doubt(
        self,
        orders: tuple[OrderIntent, ...],
        place: int,
        view: View | None,
        reason: str,
        report: Callable[[], None],
        pair: _Pair,
        tries: _Tries,
        stopping: bool = False,
        *,
        looked: bool = True,
        last: View | None = None,
    ) -> None:
        """Send the order's one `in_doubt` page, opening with the step at the broker's site.

        It goes through the account's queue, so one that cannot be sent is tried
        at each later settle, and it goes once for each order. Where `view` is
        None, the journal could not be read, and the order's `sending` comes from
        `last`, an earlier read, where there is one.
        """
        order = orders[place]
        name = order.client_order_id
        if name in tries.paged:
            return
        tries.paged.add(name)
        seen = view if view is not None else last
        found = None if seen is None else seen.orders.get(name)
        sent_at = None if found is None else found.sent_at
        said = _in_doubt_words(
            order, orders, sent_at, pair.at, reason, stopping, looked, close=pair.close
        )
        step, rest = said
        self._account.alarm(IN_DOUBT(f"{self._account.site(step)}. {rest}", scope=name), report)

    def _still_lasting(
        self,
        path: OrderPath,
        snapshot: Snapshot,
        orders: tuple[OrderIntent, ...],
        place: int,
        sent: list[str],
        report: Callable[[], None],
        pair: _Pair,
    ) -> None:
        """Check the quotes of the orders still to go again, after an order that was looked up.

        The lookups can age a quote past its maximum, so a quote that would not
        last ends the plan through `_failed`, which keeps each pair whole, and
        holds the account where `_lasting`'s rule holds it. A book that
        cannot be read ends the plan the same way, and writes no hold.
        """
        rest = orders[place + 1 :]
        if not rest:
            return
        said: list[str] = []
        view = self._read(said, report, book=True)
        if view is None:
            why = Halt(". ".join(said))
            self._failed(path, orders, place + 1, why, sent, report, pair, unsent=True)
        try:
            aged = self._aged(snapshot, view, rest)
        except Halt as halt:
            # A book that cannot be read ends the plan as a quote does, since a leg is out.
            self._failed(path, orders, place + 1, halt, sent, report, pair, unsent=True)
        if aged is None:
            return
        why, holds = aged
        holding = self._account.hold(QUOTE_AGED, snapshot.decision_at, why, report) if holds else ""
        halt = Halt(f"{why}{holding}")
        self._failed(path, orders, place + 1, halt, sent, report, pair, unsent=True)

    def _failed(
        self,
        path: OrderPath,
        orders: tuple[OrderIntent, ...],
        place: int,
        halt: Halt,
        sent: list[str],
        report: Callable[[], None],
        pair: _Pair,
        answered: OrderState | None = None,
        *,
        settled: frozenset[str] = frozenset(),
        unaccepted: frozenset[str] = frozenset(),
        unmapped: str | None = None,
        unsent: bool = False,
    ) -> NoReturn:
        """Abandon every order not yet sent from `place` on, keep the pair whole, alarm, and halt.

        The order at `place` is abandoned only where it has no entry or was
        left before its `sending`, as an error the path did not expect can leave
        it. Each accepted leg of the failing strategy whose partner did not go is
        then cancelled, as `_kept_whole` says. The alarm opens with the step at
        the broker from `_step` or `_by_hand` where one is owed, then names each
        leg with its cancel's result. An order the broker may hold is otherwise left as it
        stands. `sent` names each
        order this call saw acknowledged. A store that did not answer has
        alarmed once already, so once one is met no other write or read is tried,
        and the legs this call cannot read back are named from `sent`. The order
        at `place` may be at the broker unless the path's halt is an `Outage` or
        the path returned its state as `answered`, so where the journal cannot
        be read it is named by that state, or else not known, never unsent.
        Where a later read or write fails after one read succeeded, the page names
        each leg as that read left it, and says so. Only where no read succeeded
        are the legs named from `sent`.

        The send stage's lookups hand it three more things. `settled` names a
        leg whose last lookup was fresh, which `_kept_whole` does not settle
        again. `unaccepted` names a leg the journal shows accepted whose
        broker's copy shows otherwise, which `_kept_whole` counts as not
        accepted. `unmapped` names a leg whose copy shows a state the platform does
        not map, which is cancelled by name once the pair is kept whole. An
        `Outage` with `answered` `Sending` or `InDoubt` came from a write after
        the broker's call, so the order may be at the broker. `unsent` says the
        order at `place` was never handed to the path, as where the stage ends
        its plan after a lookup, so it is named not sent.

        A leg of a close, which comes alone, only raises `halt`. It has no
        partner, so nothing is cancelled, and `_leg` says what its end means.
        """
        if pair.close:
            raise halt
        reason = halt.reason
        said = [reason]
        # The path raises an `Outage` only before the broker's call, so the order at `place`
        # was not sent where it is one, unless the stage's lookups met it with the order in doubt.
        doubted = answered in DOUBTFUL
        before = (isinstance(halt, Outage) and not doubted) or unsent
        down = isinstance(halt, Outage)
        view = None if down else self._read(said, report)
        # Where it was the path's outage, the store that failed may be another than the journal.
        why = "a store stopped answering" if down else "the journal could not be read"
        # A journal that cannot be read takes no abandon either, and each would say why again.
        down = down or view is None
        # The last view read, which the page falls back on where a later read or write fails, so
        # it still names each leg's broker id and the step at the broker.
        first = view
        left: list[str] = []
        # Whether an abandon was tried. Only then is the journal read again before the cancels,
        # so a route with nothing to abandon adds no step to `retrying.FAILED`'s count.
        wrote = False
        for at, order in enumerate(orders[place:], start=place):
            name = order.client_order_id
            found = None if view is None else view.orders.get(name)
            if found is not None and found.state not in NOT_SENT:
                continue
            if view is None and at == place and not before:
                # It may be at the broker, and only the journal could say.
                continue
            if down:
                left.append(name)
                continue
            wrote = True
            try:
                path.abandon(name, f"an earlier order of its plan stopped: {reason}")
            except Outage as outage:
                said.append(outage.reason)
                down = True
                why = "a store stopped answering"
                left.append(name)
            except Halt as failed:
                said.append(failed.reason)
        if down:
            view = None
        elif wrote:
            view = self._read(said, report)
        fresh = view is not None
        tried: list[str] = []
        if view is not None:
            view, fresh, tried = self._kept_whole(
                path, orders, place, view, said, report, pair, settled, unaccepted, unmapped
            )
        shown = view if view is not None else first
        if left:
            said.append(
                f"{', '.join(left)} {'was' if len(left) == 1 else 'were'} not journaled abandoned "
                f"by this stage, since {why}, and none of them was sent"
            )
        step = ""
        if shown is None:

            def stands(name: str) -> str:
                if name in sent:
                    return f"{name} acknowledged"
                if name == failing and answered is not None:
                    return f"{name} {answered}"
                return f"{name} not sent" if name in left else f"{name} not known"

            failing = orders[place].client_order_id
            named = ", ".join(stands(order.client_order_id) for order in orders)
            legs = f"{named}, since {why}"
            # No read gave a broker's id, so the failing strategy's legs are named by their
            # client order id. A step is owed where any of them may be at the broker: one this
            # call saw acknowledged, or the one whose call failed, unless the path's halt is an
            # `Outage` or the state it returned says the order is not working there.
            ours = [o for o in orders if o.strategy == orders[place].strategy]
            pair_legs = [o.client_order_id for o in ours]
            there = answered is None or answered not in _NOT_THERE
            maybe = any(name in sent for name in pair_legs) or (there and not before)
            if len(pair_legs) > 1 and maybe:
                step = _by_hand([_what(o, o.client_order_id) for o in ours], pair.at)
        else:
            legs = "; ".join(
                _paged(
                    order, shown.orders.get(order.client_order_id), order.client_order_id in left
                )
                for order in orders
            )
            if not fresh:
                # A cancel may have gone out after this read, so the page says the states are old.
                legs = f"{legs}, as the journal last read them, before a later read or write failed"
            step = _step(orders, shown, pair.at, orders[place].strategy, tried)
        # The step comes first and the legs next, since a page keeps the end of its reason only
        # as far as it fits, and a plan of many orders would push the step past the cut.
        what = f"The plan's orders stand so: {legs}. {'. '.join(said)}"
        if step:
            what = f"{self._account.site(step)}. {what}"
        # The one alarm that names every leg, beside the outage's own where there was one.
        scope = orders[0].client_order_id if orders else self._run.run
        added = self._account.alarm(LEGS_STAND(what, scope=scope), report)
        raise Halt(f"{what}{added}")

    @reserving
    def _settle_partner(self, path: OrderPath, name: str, pair: _Pair) -> None:
        """Settle a pair's leg in doubt before its partner's cancel, which draws on the reserve."""
        path.settle(name, pair.keep, pair.stage, pair.at)

    def _kept_whole(
        self,
        path: OrderPath,
        orders: tuple[OrderIntent, ...],
        place: int,
        view: View,
        said: list[str],
        report: Callable[[], None],
        pair: _Pair,
        settled: frozenset[str] = frozenset(),
        unaccepted: frozenset[str] = frozenset(),
        unmapped: str | None = None,
    ) -> tuple[View, bool, list[str]]:
        """Cancel each accepted leg of the failing strategy whose partner did not go.

        Orders are sorted by strategy, so only the failing strategy can hold a
        leg that went and one that did not. Nothing runs where it holds no leg
        `Acknowledged` or `PartlyFilled`. A partner in doubt is settled once
        first, unless it is in `settled` because the stage's own lookups just
        tried it, and one that settles as accepted leaves the pair whole. A
        partner still in doubt, rejected, lost, abandoned or unsent reads as not
        accepted, as `unhedged_legs` reads it, and the in-doubt one is left to
        its own deadline. A leg that filled has nothing to cancel. Each cancel is
        journaled first, its cause the failing leg's newest entry, and no clock
        or cutoff reading stops it.
        What each says joins `said`, and the view after them is returned, with
        whether it was read after them. A store that stops answering ends the
        cancels, and the view read before it is returned, so the page still names
        each leg's broker id and the step at the broker, since a leg whose cancel
        was never sent is the one nothing watches. Where the view returned was read
        before a cancel, the third value names each leg whose cancel may have reached
        the broker with no answer this call holds, as the loop's comment says.

        A leg in `settled` is not settled again. A leg in `unaccepted` counts as
        not accepted, whatever the journal shows, so each accepted partner is
        cancelled, and `unmapped` is cancelled itself after them.
        """
        strategy = orders[place].strategy
        legs = [order.client_order_id for order in orders if order.strategy == strategy]

        def state(name: str) -> OrderState | None:
            found = view.orders.get(name)
            return None if found is None else found.state

        def accepted(name: str) -> bool:
            return state(name) in _ACCEPTED and name not in unaccepted

        alone = unmapped is not None and state(unmapped) in _ACCEPTED
        if not any(accepted(name) for name in legs) and not alone:
            return view, True, []
        # The journal is read again only after a settle, the one write here before the cancels,
        # so a route that settles nothing adds no step to `retrying.FAILED`'s count.
        for name in legs:
            if state(name) is OrderState.IN_DOUBT and name not in settled:
                try:
                    self._settle_partner(path, name, pair)
                except Outage as outage:
                    said.append(outage.reason)
                    return view, False, []
                except Halt as halt:
                    said.append(halt.reason)
                except Exception as error:
                    said.append(f"the settle of {name} raised {error_name(error)}")
                read = self._read(said, report)
                if read is None:
                    return view, False, []
                view = read
        mine = [o for o in orders if o.strategy == strategy]
        lone = [name for name, _ in unhedged_legs(view, mine) if name not in unaccepted]
        if unaccepted:
            lone += [name for name in legs if accepted(name) and name not in lone]
        if unmapped is not None and state(unmapped) in _ACCEPTED and unmapped not in lone:
            lone.append(unmapped)
        if not lone:
            return view, True, []
        failing = view.orders.get(orders[place].client_order_id)
        cause = failing.entries[-1].seq if failing is not None else view.through.seq
        # Each leg whose cancel may have reached the broker with no answer this call holds, which
        # the page counts where the view it gives was read before the cancel. An `Outage` before
        # the broker's call and a settled answer do not count. Every `Halt` and error counts,
        # since some come after the call, so one raised before it is counted too. That errs
        # toward cancelling every open leg, which leaves none open alone.
        tried: list[str] = []
        for name in lone:
            try:
                outcome = path.cancel(name, cause, pair.keep, pair.stage, pair.at)
            except Outage as outage:
                said.append(outage.reason)
                if outage.after_call:
                    tried.append(name)
                return view, False, tried
            except Halt as halt:
                said.append(halt.reason)
                tried.append(name)
                continue
            except Exception as error:
                # It joins the stage's halt rather than replacing it, as a send's error does.
                said.append(f"the cancel of {name} raised {error_name(error)}")
                tried.append(name)
                continue
            said.append(outcome.said)
            if outcome.state is OrderState.CANCEL_SENT:
                tried.append(name)
        read = self._read(said, report)
        return (read, True, []) if read is not None else (view, False, tried)

    def _read(
        self, said: list[str], report: Callable[[], None], *, book: bool = False
    ) -> View | None:
        """A view of the journal, or `None` with the reason it could not be read added to `said`.

        `book` waits for an owner's blob too, as `Account.view` says.
        """
        try:
            return self._account.view(report, book=book)
        except Halt as halt:
            said.append(halt.reason)
            return None


class _Stored(Exception):  # noqa: N818 - not an error: a result to return
    """A live runner's send result, which ends a wait and is returned as it is stored."""

    def __init__(self, result: DecisionResult) -> None:
        super().__init__("a live runner stored the decision's send result")
        self.result = result


# A writer, as each process draws it with `secrets.token_hex(16)`.
_HANDLER = re.compile(r"[0-9a-f]{32}")


def _line(said: str) -> None:
    """Write one line to standard error, where a failure to write it is swallowed too.

    `SendStage._wait_halt` calls it inside a wait whose errors must not reach the
    decision's send result.
    """
    try:
        print(f"ithildin-execution: {said}", file=sys.stderr)
    except Exception:
        pass


def _waiting(
    key: str,
    at: datetime,
    account: str,
    read: bool,
    claim: Claim | None,
    here: Runner | None,
    waited: float,
    *,
    listed: bool,
) -> str:
    """What the alarm on a long wait says: whose claim, whether it can be judged, and the step.

    A claim is read from the store, so it names the claim's container, VM and
    invocation only where every runner field is well formed, and the handler
    only where it is a writer's 32 hex digits. `listed` says whether the host's
    list of ended VMs could be read whole.
    """
    if not read:
        whose = "a claim this call could not read, so it cannot tell whether its runner is gone"
    elif claim is None or not claim.runner.whole:
        whose = "a claim that names no runner, so no instance can tell whether its runner is gone"
    else:
        by = f" of handler {claim.handler}" if _HANDLER.fullmatch(claim.handler) else ""
        if here is None or not here.whole:
            whose = (
                f"the claim{by} in {claim.container} on {claim.vm}, "
                "and this process misses some of its own runner's facts, so it cannot tell "
                "whether that runner is gone"
            )
        elif claim.vm != here.vm:
            why = (
                "which the host's list of ended VMs does not name, so its runner reads as alive"
                if listed
                else "and the host's list of ended VMs is missing or cannot be read, so its "
                "runner reads as alive and no takeover comes until `ithildin-ended.service` "
                "writes that list"
            )
            whose = (
                f"the claim{by} in {claim.container} on another VM, "
                f"{claim.vm}, not this one, {here.vm}, {why}"
            )
        else:
            whose = (
                f"the claim{by} in {claim.container} on this VM, "
                f"invocation {claim.invocation}, whose runner reads as alive"
            )
    return (
        f"{key} holds {whose}. This call has waited {waited:.0f} seconds for its send result, "
        "storing no result. If a planned leg may rest unhedged, pull the account's kill switch at "
        f"once, whatever the time, with {pull_step(account, CLAIM_ENTRY)}. It cancels every "
        "order resting in the account, other strategies' included, and stops the runner before "
        f"its next order. {RESTS_ALONE}. Look each planned order up in the broker's console. Once "
        f"{SENDS_ENDED} and the console shows no leg resting unhedged, clear the entry with "
        f"{clear_step(account, CLAIM_ENTRY)}. {SEND_ENDS}"
        f"{_cutoff(at)}, after which a closing-auction order may still fill"
    )


def take_over[R](
    account: Account,
    path: OrderPath,
    at: datetime,
    *,
    key: str,
    keep: Callable[[OrderLookup], BlobRef],
    stage: str,
    strategies: tuple[StrategyConfig, ...],
    where: tuple[str, str, datetime],
    clock: Clock,
    report: Progress,
    waited: Callable[[], None],
    store: Callable[[Halt], R],
) -> R:
    """Take over the send stage of the decision `at`, whose claim at `key` names a gone runner.

    The send handler that finds the runner gone calls it, and so does each
    instance's start for a decision whose send result is already stored.
    `OrderPath.take_over` settles the plan under one hold of the account's
    lease and sends no order. It cancels no leg once a later decision's send
    has read the account, and sends one order no more than
    `KILL_SWITCH_CANCELS` cancels. While the lease is still held, the halt is
    built: where each planned order now stands, what each step said, an alarm
    for each order left in doubt and each pair left with a leg unhedged, and
    the day's loss, read as a claim's halt reads it. That halt goes to
    `store`, whose answer is returned. A taker that finds every order settled
    and no lone leg sends no alarm of its own, and the start's takeover pages
    each strategy whose leg it set out to cancel.

    A lease another handler holds is polled for every `POLL` seconds, which
    reports to `report` and ends on its stop with `Stopped`. Each poll first
    calls `waited`, which may end the wait by raising. The wait alarms once it
    passes `WAITED_LONG` and again each `REPEAT`.
    """
    started = clock.monotonic()
    alarmed: float | None = None

    def ended(took: TakenOver) -> R:
        return store(_took_over(account, took, at, key, strategies, where, report, stage))

    while True:
        try:
            return path.take_over(at, keep, stage, ended)
        except LeaseHeld as held:
            waited()
            seconds = clock.monotonic() - started
            if seconds > WAITED_LONG and (alarmed is None or seconds - alarmed >= REPEAT):
                alarmed = seconds
                said = (
                    f"the takeover of {key}, whose runner is gone, has waited {seconds:.0f} "
                    f"seconds on the account's lease, storing nothing: {held.reason}. Look the "
                    "holder up: a holder that keeps renewing, or a takeover of the lease that "
                    "keeps failing, holds the takeover back, and a leg its plan left unhedged "
                    "waits for it"
                )
                account.alarm(TAKEOVER_WAIT_LONG(said, scope=key), report)
            report()
            if report.wait_for_stop(POLL):
                stop = f"asked to stop while the takeover of {key} waits on the lease"
                raise Stopped(stop) from None


def _left_step(
    account: Account,
    plan: tuple[OrderIntent, ...],
    view: View | None,
    at: datetime,
    strategy: str,
    tried: tuple[str, ...],
    switch: Callable[[], str | None],
    close: bool = False,
) -> str:
    """A person's step for what a takeover left of `strategy`'s orders, or nothing.

    Under a pulled kill switch, or one that cannot be read, a leg whose cancel
    has no answer gets the switch's own step, whoever sent the cancel, as the
    supervisor's page for a late cancel gives it, since the switch cancels legs
    of a whole pair on purpose. That step cancels every order still open, and
    it needs no look for a later decision's order, because the pulled switch
    stops a later send before its next order. A switch that could not be read
    may not stand, so there the step has a person pull it first. The unread
    journal's page on a lone order asks for a lookup alone, and it has no
    partner. `close` says the order is one a `close` plans, so the page has a
    person leave it to fill.
    """
    if view is None:
        step = _unread_step(plan, at, strategy, tried)
    else:
        step = _step(plan, view, at, strategy, tried)
    if not step:
        return ""
    unanswered = _unanswered(plan, view, strategy, tried)
    state = switch() if unanswered else None
    if state is not None:
        return _pulled(unanswered, state, at, account)
    if close:
        return account.site(f"{step}. {CLOSE_RULE}")
    pair = sum(order.strategy == strategy for order in plan) > 1
    return account.site(f"{later_partner(account.name)}{step}" if pair else step)


def passed_step(account: Account, view: View, at: datetime, report: Callable[[], None]) -> str:
    """A person's step for each strategy a gone VM's stage at `at` left, once no look takes it over.

    It is the step the takeover's own page gives, from the journal as it now
    stands, so the two never tell a person two things about one pair. An order
    of a strategy with no partner gets a lookup where it is in doubt or its
    cancel has no answer, since the plan meant it to rest alone. So does each
    order of a close, with the rule that it is left to fill.
    """
    read: list[str | None] = []

    def switch() -> str | None:
        if not read:
            read.append(account.switched(report))
        return read[0]

    steps = []
    closing = view.close_orders(at)
    for strategy, legs in _together(view.orders_at(at), closing):
        if len(legs) > 1:
            steps.append(_left_step(account, legs, view, at, strategy, (), switch))
            continue
        (one,) = legs
        found = view.orders.get(one.client_order_id)
        if found is None or found.state not in (OrderState.CANCEL_SENT, *DOUBTFUL):
            continue
        unanswered = _unanswered(legs, view, strategy, ())
        state = switch() if unanswered else None
        if state is not None:
            steps.append(_pulled(unanswered, state, at, account))
        else:
            look = f"On the broker's site, look up {_what(one, _shown(view, one))}"
            rule = f". {CLOSE_RULE}" if one in closing else ""
            steps.append(account.site(f"{look}, since where it stands is not known{rule}"))
    return ". ".join(dict.fromkeys(step for step in steps if step))


def _together(
    plan: tuple[OrderIntent, ...], closing: tuple[OrderIntent, ...]
) -> list[tuple[str, tuple[OrderIntent, ...]]]:
    """The orders of `plan` that stand or fall together, each group under its strategy's name.

    A strategy's orders of a decision are one group, by the strategy's name.
    Each order of `closing`, which a `close` plans, is a group of its own after
    them, because no leg of a close is another's partner.
    """
    by: dict[str, tuple[OrderIntent, ...]] = {}
    for order in plan:
        if order not in closing:
            by[order.strategy] = (*by.get(order.strategy, ()), order)
    return [*sorted(by.items()), *((order.strategy, (order,)) for order in closing)]


def _took_over(
    account: Account,
    took: TakenOver,
    at: datetime,
    key: str,
    strategies: tuple[StrategyConfig, ...],
    where: tuple[str, str, datetime],
    report: Callable[[], None],
    stage: str,
) -> Halt:
    """The halt a takeover ends with, after its alarms and the day's loss.

    The start's takeover, under `START_STAGE`, follows a send result already
    stored, so no page of that result names what it did. It therefore pages
    each strategy whose leg it set out to cancel and that no step's alarm names,
    since a leg a person cancelled on purpose leaves its partner reading as lone.
    """
    view = took.view
    started = stage == START_STAGE
    if view is None:
        standing, doubts = "the journal could not be read after the takeover", []
        plan, closing = took.plan, took.closing
    else:
        standing, doubts = _standing(view, at)
        plan, closing = view.orders_at(at), view.close_orders(at)
    if started:
        reason = (
            f"{key} names a runner that is gone and the stage's result is stored, so the start "
            f"sends no new order, and its stage was taken over: {standing}"
        )
    else:
        reason = (
            f"{key} holds another call's claim, whose runner is gone, so this one sends no new "
            f"order, and its stage was taken over: {standing}"
        )
    if took.said:
        reason = f"{reason}. The takeover: {'. '.join(took.said)}"
    added = ""
    read: list[str | None] = []

    def switch() -> str | None:
        # Read once, and only where a page owes the switch's step.
        if not read:
            read.append(account.switched(report))
        return read[0]

    for number, (doubt, rule) in enumerate(doubts):
        alarm = TAKEN_OVER(
            f"{doubt}, after the takeover of {key}, whose runner is gone{rule}",
            scope=f"{key}#{number}",
        )
        added = account.alarm(alarm, report) or added
    for strategy, legs in _together(plan, closing):
        cancelled = [o for o in legs if o.client_order_id in took.cancelled]
        # Two orders of one close are two pages, so each has a scope of its own.
        close = legs[0] in closing
        scope = legs[0].client_order_id if close else strategy
        if said := _left_step(account, legs, view, at, strategy, took.tried, switch, close):
            alarm = TAKEN_OVER(
                f"{said}. After the takeover of {key}, whose runner is "
                f"gone, {strategy}'s legs stand so: {standing}",
                scope=f"{key}#{scope}",
            )
            added = account.alarm(alarm, report) or added
        elif started and cancelled:
            named = "; ".join(_what(order, _shown(view, order)) for order in cancelled)
            check = (
                "On the broker's site, check that the pair stands as meant, since a leg cancelled "
                "on purpose leaves its partner reading as lone"
            )
            alarm = TAKEN_OVER(
                f"The start took over {key}, whose runner is gone, and set out to cancel {named}, "
                f"each an accepted leg of {strategy} whose partner was not accepted. "
                f"{account.site(check)}. The legs stand so: {standing}",
                scope=f"{key}#{strategy}",
            )
            added = account.alarm(alarm, report) or added
    after = (
        f"{key} named a runner that is gone, after the stage's result was stored"
        if started
        else f"{key} held another call's claim, whose runner is gone"
    )
    # A `close` alone does not say the loss was read inside its stop, so it counts for nothing here.
    unread = view is not None and at not in view.decided
    loss = _loss_words(account, where, strategies, reason, after, report, unread)
    return Halt(f"{reason}{loss}{added}")


def _loss_words(
    account: Account,
    where: tuple[str, str, datetime],
    strategies: tuple[StrategyConfig, ...],
    halted: str,
    after: str,
    report: Callable[[], None],
    unread: bool,
) -> str:
    """What a halt says of the day's loss read after it, as `SendStage._loss_after` says.

    A loss that could not be read holds the account under `loss_unread`, as
    `_held` says, and so does a stop fired with no reading. An `Outage` holds
    nothing, since the store that did not answer could not take a hold either.
    """
    at = where[2]
    try:
        account.loss(where, strategies, report, after=after, unread=unread)
    except Unread as unreadable:
        said = _unread(unreadable.reason, halted)
        return f"{said}{_held(account, at, unreadable.sent, f'{halted}{said}', report)}"
    except Outage as outage:
        return _unread(outage.reason, halted)
    except UnreadFired as fired:
        said = f". {fired.reason}"
        held = "" if fired.outage else _held(account, at, None, f"{halted}{said}", report)
        return f"{said}{held}"
    except Halt as fired:
        return f". {fired.reason}"
    return ""


def _unread(why: str, halted: str) -> str:
    """What a halt adds on a day's loss that could not be read, naming `why` once."""
    if why == halted or why in halted:
        return ". The day's loss could not be read, for that same reason"
    return f". The day's loss could not be read: {why}"


def _held(
    account: Account, at: datetime, sent: bool | None, reason: str, report: Callable[[], None]
) -> str:
    """Hold the account under `loss_unread` at the decision `at`, and say what the halt adds.

    `reason` is the halt's, saying the day's loss could not be read, which the
    hold stores for the person who clears it. `sent` false, a journal read and
    holding no `sending` entry, holds nothing, since an account that never sent
    an order cannot have lost on one. `sent` is `None` where the reading never read
    the journal, as on a settle that halts, or where a stop fired with no reading,
    and both hold. An account that cannot
    be used holds nothing, since every call on it halts already. The caps decide
    the rest, as `core.holding` says, so no branch here reads the environment.
    """
    if sent is False:
        return ""
    return account.hold(LOSS_UNREAD, at, reason, report)


class _OtherPlan(Exception):
    """A plan of this decision in the journal that is not this stage's."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _planned(view: View, at: datetime, entry: DecisionEntry) -> DecisionEntry | None:
    """The plan to record at `at`, or `None` where the journal holds it already.

    A different plan journaled for this decision halts, naming both, since its
    orders share this plan's ids and would go out under them. An identical one is
    this stage's own: the claim keeps another call of the stage from planning this
    decision, and the account's lease keeps two handlers from sending at once,
    which does not stop a second plan.
    """
    seq = view.decided.get(at)
    if seq is None:
        return entry
    held = view.decisions[seq]
    if held != entry:
        planned = ", ".join(_said(o) for o in entry.orders) or "none"
        found = ", ".join(_said(o) for o in held.orders) or "none"
        raise _OtherPlan(
            f"entry {seq} holds another plan of the decision at {at.isoformat()}, so nothing is "
            f"sent: it plans {found}, and this stage planned {planned}"
        )
    return None


# The files a `close` entry names, which the gate reads for each of its orders.
_CLOSE_INPUTS = ("snapshot", "constraints", "valuation")


def _close_planned(view: View, entry: CloseEntry) -> CloseEntry | None:
    """The `close` to record, or `None` where the journal holds one, or the close is over."""
    if view.close_at(entry.decision_at, entry.strategy) is not None:
        return None
    return entry if view.closing(entry.strategy) == entry.fill else None


def _said(order: OrderIntent) -> str:
    """One order of a plan as a halt names it: its id, quantity and type."""
    return f"{order.client_order_id} for {order.qty} as {order.type}"


class _Pair(NamedTuple):
    """What a pair-keeping cancel needs: where its lookups are stored, and the decision.

    `close` says the order is a leg of a close, which has no partner and which
    no cancel of this stage may reach.
    """

    keep: Keep
    stage: str
    at: datetime
    close: bool = False


class _Tries:
    """The send stage's one window of lookups: when it ends, the tries made, and the pages sent.

    The first order the stage looks up opens it, so a later leg in doubt gets
    only what is left.
    """

    def __init__(self) -> None:
        self.end: datetime | None = None
        self.made = 0
        # Each order a try was made of.
        self.tried: set[str] = set()
        # Each order whose `in_doubt` page went, and whether a stop has been seen.
        self.paged: set[str] = set()
        self.stopped = False


# What a broker's copy shows of an order the plan goes on after: working, or filled. `None` is an
# answer the journal had not taken, stored before any lookup, or an order another writer settled.
_WORKING_COPY = frozenset({BrokerState.WORKING, BrokerState.FILLED, None})


def _copied(copy: object) -> str:
    """What a halt adds of the broker's copy, where a lookup read one."""
    if copy is None:
        return ""
    shown = copy.value if isinstance(copy, BrokerState) else "in no state the platform maps"
    return f", and the broker's copy shows it {shown}"


def _routed(name: str, copy: object) -> dict[str, object]:
    """What `_failed` is told of a leg whose copy the plan does not go on after.

    A copy that shows the order cancelled, expired or pending a cancel names
    the leg as not accepted, so `_kept_whole` cancels its accepted partner. Any
    other, `unknown` among them, also has the leg itself cancelled, since the
    platform sends no order that should reach such a state.
    """
    if copy in (BrokerState.CANCELLED, BrokerState.EXPIRED, BrokerState.PENDING_CANCEL):
        return {"unaccepted": frozenset({name})}
    if copy is None or copy is BrokerState.REJECTED:
        return {}
    return {"unaccepted": frozenset({name}), "unmapped": name}


def _in_doubt_words(
    order: OrderIntent,
    orders: tuple[OrderIntent, ...],
    sent_at: datetime | None,
    at: datetime,
    reason: str,
    stopping: bool,
    looked: bool = True,
    close: bool = False,
) -> tuple[str, str]:
    """The step and the rest of the reason on an order the send stage's lookups left in doubt.

    The step comes first: look the order up on the broker's site by its client
    order id, and before the cancel cutoff cancel it if it is open where the
    plan has one order, and where a later leg of the pair comes after it, since
    that leg goes only once this one settles accepted and so was never sent.
    The pair's last leg gets the rule that holds whatever cancel this page
    cannot see, since the alarm goes out before `_kept_whole` may cancel a leg
    and a stop may end the process before any later alarm. The alarm whose reason
    names the plan's orders, where one follows, replaces either step. The rest says when the
    run halts, why, and under a stop that the platform sends no later order of
    the plan and cancels the order where a lookup finds it working and its
    partner was not sent. Where no lookup was made, because the journal could not
    be read after the send, it says so. Where the order's `sending` was not read,
    the halt is counted from the send rather than named as a clock time. An order
    of a `close` is looked up and left to fill, since it closes what the broker's
    own trade left.
    """
    name = order.client_order_id
    sessions = load_sessions()
    cutoff = cancel_cutoff(at, sessions)
    limit = int(IN_DOUBT_LIMIT.total_seconds() // 60)
    if sent_at is None:
        halts = (
            f"at most {limit} minutes after the send, and by the cancel cutoff at "
            f"{cutoff:%Y-%m-%d %H:%M} UTC at the latest,"
        )
    else:
        halts = f"at {min(sent_at + IN_DOUBT_LIMIT, cutoff):%Y-%m-%d %H:%M:%S} UTC"
    legs = [o for o in orders if o.strategy == order.strategy]
    after = legs[legs.index(order) + 1 :] if order in legs else []
    by = f"before the platform's cancel cutoff at {cutoff:%Y-%m-%d %H:%M} UTC"
    if close:
        step = (
            f"On the broker's site, look up {leg_name(order, name)} by its client order id. "
            f"{CLOSE_RULE}"
        )
    elif len(legs) < 2:
        step = (
            f"On the broker's site, look up {leg_name(order, name)} by its client order id, and "
            f"cancel it if it is open, {by}"
        )
    elif after:
        # A later leg goes only once this one settles accepted, so none of them was sent.
        unsent = " and ".join(leg_name(o, o.client_order_id) for o in after)
        step = (
            f"On the broker's site, look up {leg_name(order, name)} by its client order id, and "
            f"cancel it at once if it is open, a leg partly filled included, {by}. Its partner "
            f"{unsent} is not sent. A later page that names the plan's orders replaces this step"
        )
    else:
        names = [leg_name(o, o.client_order_id) for o in legs]
        step = (
            f"On the broker's site, look up {leg_name(order, name)} by its client order id, and "
            f"follow this rule for its pair. {_by_hand(names, at, early=True)}. A later page "
            "that names the plan's orders replaces this step"
        )
    if not looked:
        rest = (
            f"The order {name} may be at the broker, and the send stage made no lookup of it, "
            f"since the journal could not be read after its send: {reason}. The run halts "
            f"{halts} unless a lookup settles it first"
        )
        return step, rest
    when = "" if sent_at is None else f", its sending stored at {sent_at.isoformat()}"
    rest = (
        f"The order {name} is in doubt{when}, and the send stage's lookups did not settle it: "
        f"{reason}. The run halts {halts} unless a lookup settles it first"
    )
    if stopping:
        later = [o.client_order_id for o in orders[orders.index(order) + 1 :] if o in legs]
        partner = (
            f"The platform sends no other order of the plan, and cancels {name} where a lookup "
            f"finds it working, since {', '.join(later)} is not sent"
            if later
            else "The platform sends no other order of the plan"
        )
        rest = (
            f"{rest}. The stage was asked to stop, so its lookups may be cut before they end, and "
            f"where the supervisor is stopping too the run halts at its next start instead. "
            f"{partner}"
        )
    return step, rest


# A leg the broker took and has not finished, which a cancel can reach.
_ACCEPTED = frozenset({OrderState.ACKNOWLEDGED, OrderState.PARTLY_FILLED})
# A state the path returns that says the order is not working at the broker. `Lost` is not
# one, since a lost order's sending is unproved and the broker may still hold it.
_NOT_THERE = frozenset(
    {
        OrderState.REFUSED,
        OrderState.ABANDONED,
        OrderState.REJECTED,
        OrderState.EXPIRED,
        OrderState.CANCELLED,
    }
)
# A leg that keeps the pair whole: taken or filled. A leg whose cancel has no answer does not, as
# the person's rule at the broker does not count it.
_WHOLE = frozenset({OrderState.ACKNOWLEDGED, OrderState.PARTLY_FILLED, OrderState.FILLED})


def _no_cancel_pending(view: View) -> None:
    """Halt before a plan where an order's cancel is not settled.

    The book counts such an order at its remainder, as one that will fill, so a
    plan made on it could leave the strategy flat or doubled once it settles.
    """
    pending = [o for o in view.live.values() if o.state is OrderState.CANCEL_SENT]
    if pending:
        named = "; ".join(
            f"the cancel of {o.intent.client_order_id}, the broker's {o.broker_order_id}, is not "
            "settled"
            for o in pending
        )
        raise Halt(f"{named}, so no plan is made until a lookup or a person settles it")


def _paged(order: OrderIntent, found: object, unsent: bool = False) -> str:
    """One leg as a page names it: what it is, where it stands, and the broker's id."""
    name = order.client_order_id
    side = "buy" if order.qty > 0 else "sell"
    what = f"{name} to {side} {abs(order.qty)} {order.instrument}"
    if unsent:
        return f"{what} was not sent"
    if found is None:
        return f"{what} has no entry"
    state = found.state  # type: ignore[attr-defined]
    broker = found.broker_order_id  # type: ignore[attr-defined]
    said = "in doubt" if state in DOUBTFUL else f"{state}"
    return f"{what} is {said}" + ("" if broker is None else f", the broker's {broker}")


def _step(
    orders: tuple[OrderIntent, ...],
    view: View,
    at: datetime,
    strategy: str,
    tried: list[str] | tuple[str, ...] = (),
) -> str:
    """The person's step at the broker for the failing strategy's pair, with the cancel cutoff.

    No step is given for a one-order plan, whose order in doubt is left to its
    own deadline, nor where the journal holds the pair whole, nor where no leg
    is working or in doubt. Otherwise each leg is named by its broker's id, or
    by its client order id where the journal holds none, and `_by_hand` says
    what to do. The journal's test, `_WHOLE`, counts a leg whose cancel has no
    answer as not whole, as the person's rule does.
    """
    legs = [order for order in orders if order.strategy == strategy]
    found = [view.orders.get(order.client_order_id) for order in legs]
    if len(legs) < 2 or all(one is not None and one.state in _WHOLE for one in found):
        return ""
    live = (*_ACCEPTED, OrderState.CANCEL_SENT, *DOUBTFUL)
    if not any(one is not None and one.state in live for one in found):
        return ""
    names = [
        _what(
            order,
            one.broker_order_id
            if one is not None and one.broker_order_id is not None
            else order.client_order_id,
        )
        for order, one in zip(legs, found, strict=True)
    ]
    # A leg whose cancel the platform sent and has no answer for, which the broker may still act on.
    # `tried` names each leg whose cancel may have reached the broker after `view` was read.
    unanswered = [
        str(one.broker_order_id)
        for one in found
        if one is not None
        and one.broker_order_id
        and (one.state is OrderState.CANCEL_SENT or one.intent.client_order_id in tried)
    ]
    return _by_hand(names, at, unanswered)


def _unanswered(
    orders: tuple[OrderIntent, ...], view: View | None, strategy: str, tried: tuple[str, ...]
) -> list[str]:
    """Each leg of `strategy` whose cancel has no answer, as a step names it.

    A leg counts where the journal holds it `CancelSent`, or where the takeover
    tried its cancel and holds no answer, as `_step` counts them. Where the
    journal could not be read, every order of the strategy counts, a lone order
    included, since a cancel the kill switch sent before the takeover may be
    among them unseen.
    """
    names = []
    for order in orders:
        if order.strategy != strategy:
            continue
        found = None if view is None else view.orders.get(order.client_order_id)
        pending = found is not None and found.state is OrderState.CANCEL_SENT
        if view is None or pending or order.client_order_id in tried:
            names.append(_what(order, _shown(view, order)))
    return names


def _pulled(names: list[str], state: str, at: datetime, account: Account) -> str:
    """The kill switch's step for the legs `names`, whose cancels have no answer.

    Only the step goes through `account.site`, as the supervisor's page has it,
    so a page on shadow still says what the switch reads.
    """
    every = pulled_step(" and ".join(names))
    if state == "pulled":
        said = f"The account's kill switch is pulled, so {account.site(every)}"
    else:
        # Any answer but no such blob reads as pulled, as `core.read_kill_switch` says. It may
        # not stand, and then a later decision's send could pair a leg the person cancels.
        first = (
            f"first pull it with {pull_step(account.name, LEFT_ENTRY)}, so no later send goes on, "
            f"and then, even where that pull fails, {every}. {left_clear(account.name)}"
        )
        said = (
            f"The account's kill switch could not be read ({state}), which reads as pulled, "
            f"so {account.site(first)}"
        )
    return f"{said}{_cutoff(at)}"


def _shown(view: View | None, order: OrderIntent) -> str:
    """The id a person finds a leg by at the broker's site: the broker's, else the platform's."""
    found = None if view is None else view.orders.get(order.client_order_id)
    broker = None if found is None else found.broker_order_id
    return order.client_order_id if broker is None else str(broker)


def _unread_step(
    orders: tuple[OrderIntent, ...], at: datetime, strategy: str, tried: tuple[str, ...]
) -> str:
    """The person's step for a strategy's orders where a takeover could not read its journal.

    Where each order stands is not known, so every one is named by its client
    order id for the person to find on the broker's site. A pair gets the pair's
    rule with no test for a whole pair, since a cancel the journal held unanswered,
    such as the kill switch's, is not seen. Each leg whose cancel the takeover
    tried is named as unanswered. A lone order gets a lookup.
    """
    legs = [order for order in orders if order.strategy == strategy]
    if len(legs) < 2:
        (one,) = legs
        return (
            f"On the broker's site, look up {_what(one, one.client_order_id)}, since the journal "
            "could not be read after the takeover and where it stands is not known"
        )
    names = [_what(order, order.client_order_id) for order in legs]
    unanswered = [order.client_order_id for order in legs if order.client_order_id in tried]
    return _by_hand(names, at, unanswered, unread=True)


def _by_hand(
    names: list[str],
    at: datetime,
    unanswered: list[str] | None = None,
    unread: bool = False,
    early: bool = False,
) -> str:
    """The step for the failing strategy's legs, named as `names`, with the cancel cutoff.

    `unanswered` names each whose cancel has no answer, and `unread` says the
    journal could not be read. `core.broker_step` holds the rule and says why it
    reads so.
    """
    return f"{pair_step(names, unanswered or [], unread, early)}{_cutoff(at)}"


def _what(order: OrderIntent, name: str) -> str:
    """A leg as a step names it, as `core.broker_step.leg_name` does."""
    return leg_name(order, name)


def _cutoff(at: datetime) -> str:
    """The platform's cancel cutoff for the session `at` falls in, as a step quotes it."""
    sessions = load_sessions()
    cutoff = to_utc(sessions.opened_by(at).day, BeforeClose(CANCEL_CUTOFF), sessions)
    return f". The platform's cancel cutoff is {cutoff:%Y-%m-%d %H:%M} UTC"


def _leg(name: str, order: object) -> str:
    if order is None:
        return f"{name} has no entry"
    state = order.state  # type: ignore[attr-defined]
    sent = order.sent_at  # type: ignore[attr-defined]
    said = "in doubt" if state in DOUBTFUL else f"{state}"
    if sent is None:
        return f"{name} is {said}"
    return f"{name} is {said}, its sending stored at {sent.isoformat()}"


def _standing(view: View, at: datetime) -> tuple[str, list[tuple[str, str]]]:
    """Where each order of the decision's plan stands, in words, and each in doubt.

    A leg whose partner did not go is named too. The takeover of a gone
    runner's stage cancels such a leg, and a process built with no runner,
    which halts on another call's claim, cancels nothing. A close's legs stand
    alone, so none of them is named as another's partner. An order in doubt
    comes with what its page ends on, the rule for an order of a close or
    nothing.
    """
    orders, closing = view.orders_at(at), view.close_orders(at)
    if not orders and at not in view.decided:
        return "the journal holds no plan of this decision", []
    said, doubts = [], []
    for order in orders:
        name = order.client_order_id
        found = view.orders.get(name)
        line = _leg(name, found)
        said.append(line)
        if found is not None and found.state in DOUBTFUL:
            closes = f". {CLOSE_RULE}" if order in closing else ""
            doubts.append((f"the order {line}", closes))
    by_strategy: dict[str, tuple[list[str], list[str]]] = {}
    for order in view.decision_orders(at):
        found = view.orders.get(order.client_order_id)
        sent, unsent = by_strategy.setdefault(order.strategy, ([], []))
        (sent if found is not None and found.sent_at is not None else unsent).append(
            order.client_order_id
        )
    for strategy, (sent, unsent) in sorted(by_strategy.items()):
        if sent and unsent:
            said.append(
                f"{', '.join(sent)} of {strategy} went and its partner {', '.join(unsent)} did not"
            )
    return "; ".join(said) or "the plan holds no order", doubts


def _synced(view: View, recovered: int, seq: int, ref: BlobRef, read: AccountRead) -> None:
    """Halt where the journal after the sync differs from the broker, or another writer moved it.

    Between recover's book and this sync's `read` entry the journal may hold
    reads, the loss stop's entries, a person's entries, a contract-suite run's
    `suite_end`, a breaker's releases and a registered sample's end alone, since
    anything else moved the book after recover stored it. Another thread's firing
    may land there, and so may a person's `clear`, switch or switch-off through the `ithildin`
    tool, a contract-suite run's `suite_end`, which a person's release may
    write and which moves no book, a `breaker_release`, which another
    instance's breaker may write and which moves no book either, and a
    `sample_ended`, which the supervisor writes and which moves none. A
    sample's opening, `sample_opened`, is a person's entry. None of a
    person's kinds moves a book recover stored: a `clear` releases only an
    unmatched entry or a dispute, and recover's book halts while either stands,
    and the send reads the kill switch and each strategy's off switch before
    each order. So a strategy switched off in this window leaves the other
    strategies sending. A person's `outside_fill` is none of those kinds, because
    it moves the book, so one that lands here halts, and the account holds.
    """
    latch, persons, ended = view.stop.entries, view.persons, set(view.suite_ends.values())
    released, samples = view.breaker_releases, view.sample_ends
    sent = view.sent_at is not None
    if moved := [
        n
        for n in range(recovered + 1, seq)
        if n not in view.reads
        and n not in latch
        and n not in persons
        and n not in ended
        and n not in released
        and n not in samples
    ]:
        raise _Unproven(
            f"entries {', '.join(map(str, moved))} came after the book recover stored, and before "
            "this stage's read, so another writer moved the book",
            sent=sent,
        )
    # The account's book, so an order in doubt halts and the broker reconciles whoever's it is,
    # a contract-suite run's included.
    book = view.account_book
    # Recover halts on any order in doubt, and the check above on any entry before this sync's
    # own that the docstring does not list. So only another writer's entries after it reach
    # this, such as a handler's whose lease was taken over before its answer was journaled.
    if book.in_doubt:
        raise _Unproven(f"an order is in doubt in {', '.join(book.in_doubt)}", sent=sent)
    if found := reconcile(book, view.live.values(), read, view.late):
        said = "; ".join(str(difference) for difference in found)
        raise _Differs(f"the book and the broker differ, as {ref.key} holds it: {said}", sent=sent)


class _Unproven(Halt):
    """A sync halt after which the journal's book may not be the broker's.

    A day's loss read inside its stop after one proves nothing, so the account
    holds under `loss_unread`, as `SendStage._read_after` says. `sent` says
    whether the journal holds a `sending` entry.
    """

    def __init__(self, reason: str, *, sent: bool) -> None:
        super().__init__(reason)
        self.sent = sent


class _Differs(_Unproven):
    """The halt on a book that differs from the broker, which holds the account where it holds."""


def _outcome(
    view: View,
    at: datetime,
    orders: tuple[OrderIntent, ...],
    off: Mapping[str, str],
    ended: Mapping[str, str],
    remainders: tuple[Remainder, ...],
    strategies: tuple[StrategyConfig, ...],
) -> SendOutcome:
    sent = tuple(
        SentOrder(order.client_order_id, view.orders[order.client_order_id].state)
        for order in orders
    )
    planned = {order.strategy for order in orders}
    lines = []
    for strategy in sorted(s.name for s in strategies):
        if strategy in off:
            lines.append(StrategySent(strategy, StrategyEnd.OFF, off[strategy]))
        elif strategy in ended:
            lines.append(StrategySent(strategy, StrategyEnd.PARTLY_SENT, ended[strategy]))
        elif strategy not in planned:
            lines.append(StrategySent(strategy, StrategyEnd.NO_ORDER_NEEDED, ""))
        else:
            lines.append(StrategySent(strategy, StrategyEnd.SENT, ""))
    return SendOutcome(at, sent, tuple(lines), remainders)
