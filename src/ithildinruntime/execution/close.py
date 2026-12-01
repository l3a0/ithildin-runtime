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
   having written nothing, so a stop may end that wait.
3. The answers this process still owes the journal, and a view of it. An order
   whose send no answer settled halts, since this read settles nothing and the
   next recover settles it.
4. Five reads of the broker, from the time recover's next read asks from, as
   `recover.fills_since` gives it.
5. The capture, `account.json`, stored before anything in it is compared. A
   second attempt goes on from the first one's capture and halts where the
   account moved between the two, as recover's does.
6. `sync.journal_read`, as recover journals a read. An order or fill the
   platform did not send is kept as unmatched and holds the account, and a fill
   in dispute halts, so both halt here too.
7. `core.reconcile`, with each late order a takeover of the lease named. A
   difference halts and pages and holds nothing, as the owner ruled on
   2026-12-01, because the next recover reads the same fills before any order
   and holds the account where the difference still stands.
8. An alarm for each lone leg, which halts nothing.
9. `after_close.json`, naming each order of the session's decisions as settled
   or still open, and the result.

It does not sort what it finds, because the sort is deferred until the Live
step (#306). It does not alarm on an order open past its close, as recover does,
because on shadow every market-on-close order is open here: the simulator
fills one only once a decision's prices hold the close.

Every halt pages once in a process, through `execution.close-read`, since
monitoring reads no result of this stage. A run with no broker halts the read
with the reason and pages nothing, because recover's halt at every decision
already says so. The supervisor stores the stop after a halted read as after any
halted stage, and the next recover reads the same fills again before any order.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal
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
    OrderIntent,
    OrderRecord,
    Progress,
    StageDecision,
    StageKind,
    StageRun,
    Storage,
    exact_product,
    exact_total,
    load_sessions,
)
from ithildinruntime.core.broker_step import leg_name
from ithildinruntime.journal import ENDED, DecisionEntry, View

from .account import Account
from .alarms import CLOSE_READ, LONE_LEG
from .recover import fills_since
from .sync import UNSETTLED, checked_read, same_cause

__all__ = ["READ_AFTER", "CloseStage", "lone_legs"]

# The format of the stage's files and of its result header.
_FORMAT = 1
# How long after a session's close the read waits, so a closing auction's fills have posted.
READ_AFTER = timedelta(minutes=5)
_ZERO = Decimal(0)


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
    every decision its session's last.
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
        reported: Halt | None = None,
    ) -> None:
        if not release:
            raise ValueError("the read after the close names its release, which an attempt checks")
        self._account = account
        self._brokers = brokers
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
        self._clock.wait_until(session.close + READ_AFTER, report)
        decision = self._run.decision(at, report)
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
        if isinstance(brokers, Halt):
            raise Halt(brokers.reason)
        account.settle(report)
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
        path = account.path(brokers(at), report)
        _, _, view, seq = checked_read(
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
        )
        planned = _planned(view, day)
        for scope, reason in lone_legs(view, planned, day):
            self._alarm(LONE_LEG, reason, scope, report)
        names = [o.client_order_id for _, o in planned]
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


def _planned(view: View, day: date) -> list[tuple[DecisionEntry, OrderIntent]]:
    """Each order the decisions of the session of `day` planned, in the order they were planned."""
    sessions = load_sessions()
    return [
        (entry, intent)
        for _, entry in sorted(view.decisions.items())
        if sessions.opened_by(entry.decision_at).day == day
        for intent in entry.orders
    ]


def lone_legs(
    view: View, planned: Iterable[tuple[DecisionEntry, OrderIntent]], day: date
) -> list[tuple[str, str]]:
    """Each lone leg the session of `day` left, as the alarm's scope and its reason.

    A strategy's orders in one decision are its legs, and a pair is two or more.
    It is a lone leg where after the close the legs have not each filled the
    same share of what they asked, so the fills leave a net exposure the
    decision did not ask for. A pair filled at its own ratio, in part or whole,
    or not at all, is none. The reason names each leg, its filled and asked
    shares and its state, and the net exposure, the sum of its legs' fills at
    their prices, a buy above zero.

    It is one check, at the read after the close, which a read that halts never
    reaches. The check a written time after a first fill, which alerts whether
    or not a halt holds, is #11's, as #50 asks.
    """
    pairs: dict[tuple[datetime, str], list[OrderIntent]] = {}
    for entry, intent in planned:
        pairs.setdefault((entry.decision_at, intent.strategy), []).append(intent)
    found = []
    for (at, strategy), legs in pairs.items():
        if len(legs) < 2:
            continue
        held = [(leg, view.orders.get(leg.client_order_id)) for leg in legs]
        filled = [order.filled if order is not None else _ZERO for _, order in held]
        first, asked = filled[0], legs[0].qty
        # Each leg's share filled, compared across by cross products, so no division rounds.
        if all(
            exact_product("a leg's share", f, asked)
            == exact_product("a leg's share", first, leg.qty)
            for leg, f in zip(legs, filled, strict=True)
        ):
            continue
        said = [
            f"{leg_name(leg, _shown(leg, order))} filled {f} of {leg.qty}, "
            f"{order.state if order is not None else 'with no entry'}"
            for (leg, order), f in zip(held, filled, strict=True)
        ]
        net = _exposure(view, [order for _, order in held if order is not None])
        reason = (
            f"the pair of {strategy} decided at {at.isoformat()} has a lone leg after the close "
            f"of {day.isoformat()}: {'; '.join(said)}, a net exposure of {net} at its fill prices"
        )
        found.append((legs[0].client_order_id, reason))
    return found


def _shown(leg: OrderIntent, order: OrderRecord | None) -> str:
    """A leg's id as the broker's site shows it, or its client order id before an `ack`."""
    if order is not None and order.broker_order_id:
        return order.broker_order_id
    return leg.client_order_id


def _exposure(view: View, orders: list[OrderRecord]) -> Decimal:
    """The sum of each fill of `orders` at its price, a buy above zero."""
    brokers = {o.broker_order_id for o in orders if o.broker_order_id is not None}
    moves = [
        exact_product("a fill's worth", f.qty, f.price)
        for f in view.fills.values()
        if f.broker_order_id in brokers
    ]
    return exact_total("the net exposure", (_ZERO, *moves))
