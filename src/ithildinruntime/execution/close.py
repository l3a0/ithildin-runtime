"""Execution's read after the close: the day checked against the broker before the run stops.

docs/architecture/06-runtime.md's `### After the close` gives the rules. The
supervisor stores the run's stop only once every stage of the table has a
result for every decision, so this stage's result for a session's last
decision is what makes the stop wait for the read. Recover's row follows this
stage within a plan, so in a backtest a later session's first read of the
broker comes after it. In shadow, paper and live a run is one session, and the
next one starts the next morning, after this run's stop or its stall an hour
after the close.

The stage runs at every decision of the plan, once the send stage has a result
for it, and keeps the plan's order. Its handler works in this order.

1. A decision that is not its session's last in the plan reads nothing, since
   that session's last decision reads after the close, and its result lists no
   file.
2. The session's last decision waits for the session's close and `READ_AFTER`,
   having written nothing, so a stop may end that wait. No event starts the
   wait, so every execution instance is in it when the close comes. So the
   call then claims the decision through `core.stand_by`, at
   `execution/close/claim.json`, and one call alone reads. A call that finds
   another's claim waits until `HANDOFF` past the close and `READ_AFTER`, and
   returns the stage's result where one is stored, a halt included, reading,
   journaling and paging nothing. Where none is stored by then, the claim's
   holder died or is slow, so the call claims again at `claim.attempt-2.json`
   and reads, as data's stage does. Where S3 does not answer the claim or the
   standby's read of the result, the call reads, as every instance did before
   the claim, because a halt would leave the day unchecked until the next
   recover. A later capture of `account.json` therefore means a crash, a
   holder slower than the handoff, or such an outage, and pages.
3. The answers this process still owes the journal, the kill switch pulls an
   earlier unmatched entry still owes, as `execution/outside_pull.py` says,
   and a view of the journal. An order
   whose send no answer settled halts, since this read settles nothing and the
   next recover settles it.
4. Five reads of the broker, from the time recover's next read asks from, as
   `recover.fills_since` gives it.
5. The capture, `account.json`, stored before anything in it is compared. A
   second attempt goes on from the first one's capture and halts where the
   account moved between the two, as recover's does.
6. `sync.journal_read`, as recover journals a read. An order or fill the
   platform did not send is kept as unmatched and holds the account, and
   owes a pull of the kill switch, which `execution/outside_pull.py` makes. A
   fill in dispute halts, so both halt here too.
7. `core.reconcile`, with each late order a takeover of the lease named. A
   difference halts and pages and holds nothing, as the owner ruled on
   2026-12-01, because the next recover reads the same fills before any order
   and holds the account where the difference still stands.
8. The account check of `execution/account_check.py`, its read stored as
   `settings.json` before it is judged. A difference halts and pages and holds
   nothing, as step 7's does, since the next recover runs the same check before
   any order.
9. An alarm for each lone leg, and for each strategy a broker's own trade
   stopped that still holds something, which halts nothing.
10. `after_close.json`, naming each order of the session's decisions as settled
   or still open, each order of a close among them, and the result.

It does not sort what it finds, because the sort is deferred until the Live
step (#306). It does not alarm on an order open past its close, as recover does,
because on shadow every market-on-close order is open here: the simulator
fills one only once a decision's prices hold the close.

Every halt pages once in a process, through `execution.close-read`, since
monitoring reads no result of this stage. A run with no broker halts the read
with the reason and pages nothing, because recover's halt at every decision
already says so. The supervisor stores the stop after a halted read as after any
halted stage, unless its halt names a blob storage does not hold, and the next
recover reads the same fills again before any order.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import date, datetime, timedelta
from typing import Protocol

from ithildinruntime.core import (
    AFTER_CLOSE_OUTPUT,
    AfterClose,
    BlobRef,
    Broker,
    Clock,
    DecisionResult,
    Halt,
    Kind,
    OrderRecord,
    OrderType,
    Progress,
    StageDecision,
    StageKind,
    StageRun,
    Storage,
    caps_key,
    load_sessions,
    stand_by,
)
from ithildinruntime.journal import (
    ENDED,
    View,
    lone_legs,
    open_closes,
    planned_orders,
    session_orders,
)

from .account import Account, broker_at
from .account_check import checked_settings
from .alarms import CLOSE_LEG_OPEN, CLOSE_READ, LONE_LEG
from .recover import fills_since
from .sync import UNSETTLED, checked_read, same_cause

__all__ = ["HANDOFF", "READ_AFTER", "CloseStage", "lone_legs", "on_the_close_working"]

# The format of the stage's files and of its result header. Format 2's read stores and judges
# the account's settings, which format 1's does not. #658 raises the send stage's number, never
# this one, so the two merge in either order.
_FORMAT = 2
# How long after a session's close the read waits, so a closing auction's fills have posted.
READ_AFTER = timedelta(minutes=5)
# How long past the close and `READ_AFTER` a call that finds another's claim stands by before it
# reads. Shadow's reads took about a second: on 2026-12-04, 12-07 and 12-08 both captures,
# `after_close.json` and the result carry S3's time 21:05:01 or 21:05:02 UTC. Paper's broker is
# Alpaca, whose calls each end within `CALL_DEADLINE`, 20 seconds, so the five reads alone may
# take 100 seconds, and this is three times that, which also covers a few lookups while S3
# answers. A holder that dies makes the close's result, and the daily report that reads it, this
# much later. Both still land before the run's stop, which waits for the outcome match 30 minutes
# after the close, and a test holds `READ_AFTER`, this and five reads at `CALL_DEADLINE` inside
# those 30 minutes.
HANDOFF = timedelta(minutes=5)


def on_the_close_working(view: View) -> bool:
    """Whether a journal view holds an order on the close that has not ended.

    Shadow's evening step reads this before its execution try, so a try with no
    such order reads nothing from the broker.
    """
    return any(
        o.intent.type is OrderType.MARKET_ON_CLOSE and o.state not in ENDED
        for o in view.live.values()
    )


class _Item(Protocol):
    """The receive loop's item, of which the stage reads only the decision time."""

    decision_at: datetime


class CloseStage:
    """The handler the receive loop calls for the read after the close.

    `brokers` gives one decision's broker, or is the `Halt` that says why this
    run has none. `reported` is that halt where recover's halt at every decision
    already pages it, as a run with no broker's does, so this stage pages it no
    more. Any other halt pages. `decisions` is every decision time of the plan,
    which tells a session's last decision from the others. An empty one makes
    every decision its session's last. `holds_settings` says whether the
    deployment's broker can hold a configuration, and `may_skip_whitelist`
    whether its caps may leave the whitelist unread, which the account check
    reads.
    """

    def __init__(
        self,
        account: Account,
        brokers: Callable[[datetime], Broker] | Halt,
        storage: Storage,
        clock: Clock,
        *,
        stage: str,
        kind: StageKind,
        decisions: Iterable[datetime],
        deployment: str,
        run: str,
        release: str,
        config_hashes: Mapping[str, str],
        holds_settings: bool,
        may_skip_whitelist: bool,
        reported: Halt | None = None,
    ) -> None:
        if not release:
            raise ValueError("the read after the close names its release, which an attempt checks")
        self._account = account
        self._brokers = brokers
        self._holds_settings = holds_settings
        self._may_skip_whitelist = may_skip_whitelist
        self._reported = reported
        self._clock = clock
        self._decisions = tuple(decisions)
        # Each alarm this process has sent, so a cause that stands pages once.
        self._said: set[str] = set()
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
        sessions = load_sessions()
        session = sessions.opened_by(at)
        later = [d for d in self._decisions if d > at and sessions.opened_by(d) == session]
        if later:
            # The session's last decision reads, so this one stores a result and nothing else.
            return self._run.decision(at, report).done()
        # Nothing is written yet, so a stop may end this wait.
        start = session.close + READ_AFTER
        self._clock.wait_until(start, report)
        run = self._run
        if (
            stored := stand_by(
                run.storage,
                self._clock,
                deployment=run.deployment,
                run=run.run,
                stage=run.stage,
                decision_at=at,
                start=start,
                handoff=HANDOFF,
                report=report,
            )
        ) is not None:
            # Another call read, and paged whatever it had to.
            return stored
        decision = run.decision(at, report)
        try:
            ref = self._read(decision, session.day, at, report)
        except Halt as halt:
            # Only the worker's own no-broker halt, which recover pages, goes unpaged here.
            if not (isinstance(self._brokers, Halt) and self._brokers is self._reported):
                # A halted read judges no lone leg, so its page says so rather than stay quiet.
                halt = Halt(f"{halt.reason}. No lone leg was judged, since the read halted")
                self._alarm(CLOSE_READ, halt.reason, at.isoformat(), report)
            return decision.halted(halt)
        return decision.done(ref)

    def _read(
        self, decision: StageDecision, day: date, at: datetime, report: Callable[[], None]
    ) -> BlobRef:
        account, brokers = self._account, self._brokers
        try:
            if isinstance(brokers, Halt):
                raise Halt(brokers.reason)
            account.settle(report)
        except Halt as halt:
            # A pull still owed is made before a halt here stops the read, and the words of one
            # that did not land join the halt, as `outside_pull` says.
            account.pull_first(halt, report)
            raise
        view = account.view(report)
        pulled = ""
        try:
            if view.unmatched:
                # A pull an unmatched entry still owes, such as one a crash left, is made
                # first, as `outside_pull` says. The read below makes it again where it did not
                # land. A halt before that read's own reads the journal again and gives a pull
                # still owed by hand, or this pull's words where the journal cannot be read.
                pulled = account.pull_owed(view, report)
                view = account.view(report)
            if view.opened_at is None:
                # A journal with no entry has no book, whose own halt says so.
                _ = view.book
            if unsettled := [o for o in view.live.values() if o.state in UNSETTLED]:
                said = "; ".join(_unsettled(o, view.late) for o in unsettled)
                raise Halt(
                    f"account {account.alias}: the read after the close of {day.isoformat()} "
                    f"settles nothing, and the next recover settles each order no answer settled: "
                    f"{said}"
                )
            path = account.path(broker_at(brokers, at, decision.names), report)
            read, _, view, seq = checked_read(
                account,
                path,
                view,
                decision,
                fills_since(view),
                deployment=self._run.deployment,
                run=self._run.run,
                stage=self._run.stage,
                at=at,
                clock=self._clock,
                report=report,
                attempts="the read after the close",
                when=f"after the close of {day.isoformat()}, ",
                # The owner's ruling of 2026-12-01: a difference here holds nothing, and the next
                # recover, which reads the same fills before any order, holds it where it stands.
                holds=False,
                standby=True,
            )
        except Halt as halt:
            # Only a pull that did not land is read for again, so a halt with none owed costs no
            # more calls.
            if pulled:
                account.pull_first(halt, report, pulled)
            raise
        if why := checked_settings(
            path,
            decision,
            read.cash,
            decision.unnamed(caps_key(account.alias)),
            account=account.alias,
            holds_settings=self._holds_settings,
            may_skip_whitelist=self._may_skip_whitelist,
        ):
            # Like a difference of step 7, it holds nothing, since the next recover checks again.
            raise Halt(f"after the close of {day.isoformat()}, {why}")
        for scope, reason in lone_legs(view, planned_orders(view, day), day):
            self._alarm(LONE_LEG, reason, scope, report)
        for strategy, reason in open_closes(view, day):
            self._alarm(CLOSE_LEG_OPEN, reason, f"{strategy}:after-close", report)
        names = [o.client_order_id for o in session_orders(view, day)]
        orders = [view.orders[name] for name in names if name in view.orders]
        closed = AfterClose(
            session=day,
            read=seq,
            settled=tuple(o.intent.client_order_id for o in orders if o.state in ENDED),
            open=tuple(o.intent.client_order_id for o in orders if o.state not in ENDED),
        )
        return decision.keep(AFTER_CLOSE_OUTPUT, AfterClose, closed).ref

    def _alarm(self, kind: Kind, reason: str, scope: str, report: Callable[[], None]) -> None:
        """Send an alarm once in this process for one cause, a stored lookup's key left out."""
        said = f"{kind.cause}:{same_cause(reason)}"
        if said in self._said:
            return
        self._said.add(said)
        self._account.alarm(kind(reason, scope=scope), report)


def _unsettled(order: OrderRecord, late: Mapping[str, int]) -> str:
    """An order no answer settled, named as late where a takeover named it so."""
    name = order.intent.client_order_id
    said = f"{name} is {order.state}"
    if (took := late.get(name)) is not None:
        said += f", a late order under an older lease, as entry {took} names it"
    return said
