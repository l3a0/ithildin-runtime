"""The outcome match and the retiring check, which the supervisor runs at its start and each tick.

docs/design.md's `**What every order and cancel must trace to.**` asks that every
change a strategy asks of its target end in one recorded outcome, and `**How the
running platform checks the match.**` asks the running platform to check it.
A request lost without a record changes a sample with nobody deciding to, so a
mismatch halts its strategy.

**What it compares.** The left side is portfolio's `target` file of each
decision, which execution cannot write. Each strategy's target in it is judged
against what execution journaled for that decision.

1. **The `decision` entry names portfolio's file.** Its `inputs["targets"]`
   names the file at the key portfolio writes, the stored bytes hash to the
   SHA-256 it names, and its `targets` copy each strategy's target as the file
   holds it. Otherwise execution planned from a target portfolio did not write,
   and every strategy the deployment runs, and each the entry names, is
   unmatched, since the entry is execution's and cannot vouch for what it left
   out.
2. **Each order the entry planned ends.** Each has its intent journaled and has
   reached an ended state once its request leaves flight. An order in doubt, or
   with a cancel sent and not settled, stays pending under the supervisor's own
   deadline for it, as `deadline` says, and holds the request in flight. So does
   a market-on-close order the broker acknowledged and still holds working,
   until the time below.
3. **Each order traces to a target.** An order whose strategy portfolio's file
   does not name is unmatched. An order another entry plans, such as a close
   after a broker's trade, is the check of orders back to their causes', which
   stays with #33.

A strategy whose target the entry copies and that planned no order, such as a
change that rounds to zero shares, is matched by the entry itself. A second end
entry for one order never reaches the match, because the journal's fold refuses
it and every reader's view halts.

**When a request leaves flight.** A market-on-close order's request is in flight
until `IN_FLIGHT_AFTER_CLOSE` past its session's close. A day order's request is
in flight for `DAY_ORDER_WINDOW` from the later of its decision's last
acknowledgement, the newest `acked_at` of any order the decision planned, and
the time the store stored the decision's send result, which `head` gives. While
that result is not stored, the decision stays in flight. A takeover of the send
stage or the supervisor's halt of the run stores one, and the supervisor's stall
an hour past the close stores none. So from `STALL_AFTER_CLOSE` past the
decision's session's close, a result still not stored no longer holds the
decision, the window counts from its last acknowledgement alone, and each
unmatched request's reason names the result. The window counts from the
decision's last acknowledgement rather than each order's own, because the match
judges nothing while any order of the decision is pending, so an order
acknowledged at once would run out its window while a second order's lookup ran.
A day order of a decision that has no acknowledged order is in flight until its
decision plus `IN_DOUBT_LIMIT`. A market-on-close order the broker acknowledged
and has not ended, `Acknowledged` or `PartlyFilled`, stays in
flight until `IN_FLIGHT_AFTER_CLOSE` past the next session's close, in every
mode. The simulated broker fills one only at the first call after the close
that reads the close's price, which on shadow is the next decision's recover,
so on shadow the next decision ends it. A broker that fills at the close has
ended it by then. A request exactly at its time counts as unmatched. A decision
whose orders have all ended is judged at once. The walk below goes oldest first
and stops at a request in flight, so a working order on the close holds back
the judging of every later decision until it leaves flight.

**One run, in order.**

1. It reads the journal's view, and walks each `decision` entry numbered past
   the position it last recorded, oldest first. A request still in flight stops
   the walk, so the position stays below its entry.
2. For each strategy with no outcome, it writes the strategy's halt through
   `write_halts`, at the decision's time, so a run that crashes before its
   record reuses the unreleased key rather than raising a second firing. Then it
   pages each strategy under a cause of its own, naming it, the decision, why,
   its open positions and its working orders, each that adds to a position for
   a person to cancel at the broker until #306 cancels them.
3. It judges each request once. The position moves past every entry it judged,
   matched or not, so a halt a person cleared is never raised again for the
   same request.
4. It records the position, the count it judged and what the retiring check
   measured, in a `MatchRecord` at a key of its own under the run. It writes one
   each time the position moves and at least every `MATCH_EVERY`, so monitoring
   can read the newest one's age.

**Where a run starts.** The first run of a process reads the newest record of
its run, or of a run in the `MATCH_LOOK_BACK` before it, through `newest_match`.
Where none is found, as on the first start of the release that builds the
match, it starts at the journal's head and judges nothing before it, since a
request made before any check asked for its outcome is not one it can hold a
strategy on.

**The retiring check.** No registration exists yet, as #41 holds, so it records
that it measured nothing, and halts nothing.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from ithildinruntime.core import (
    MATCH_EVERY,
    PORTFOLIO_STAGE,
    RUN_RECORD_FORMAT,
    SEND_STAGE,
    TARGET_OUTPUT,
    BlobMissing,
    BlobStore,
    CodecError,
    Kind,
    MatchRecord,
    Mode,
    OrderState,
    SessionTable,
    Storage,
    StoredBlob,
    TargetPortfolio,
    TimeInForce,
    decode_output,
    encode,
    match_key,
    newest_match,
    output_key,
    result_key,
    sha256_of,
)
from ithildinruntime.core.broker_step import site_step
from ithildinruntime.journal import DOUBTFUL, ENDED, OPEN, DecisionEntry, Journal, View

from .alarms import OUTCOME_MISMATCH
from .deadline import (
    DAY_ORDER_WINDOW,
    IN_DOUBT_LIMIT,
    IN_FLIGHT_AFTER_CLOSE,
    STALL_AFTER_CLOSE,
)
from .hold import who, write_halts

__all__ = [
    "MATCH_CAUSE",
    "RETIRING",
    "Match",
    "Unmatched",
    "in_flight_until",
    "judge",
    "window_start",
]

# The cause a strategy's halt on a mismatch names, in its key and its blob.
MATCH_CAUSE = "outcome_match"
# What the retiring check records while no strategy has a registration.
RETIRING = "nothing: no strategy has a registration, which #41 builds, so it halts nothing"
# The states an order waits in under the supervisor's own deadline, so its request stays in flight.
_PENDING = DOUBTFUL | {OrderState.CANCEL_SENT}
# The states of an order the broker acknowledged and holds working, whose request on the close stays
# in flight to the next session's close.
_WORKING = frozenset({OrderState.ACKNOWLEDGED, OrderState.PARTLY_FILLED})


@dataclass(frozen=True)
class Unmatched:
    """One strategy's request at one decision that has no recorded outcome, and why."""

    seq: int
    run: str
    decision_at: datetime
    strategy: str
    why: str


def in_flight_until(
    tif: TimeInForce,
    decided: datetime,
    sessions: SessionTable,
    *,
    working: bool = False,
    started: datetime | None = None,
) -> datetime:
    """When a request whose order stands for `tif` leaves flight, for a decision at `decided`.

    `working` says the broker acknowledged the order and holds it working.
    `started` is when a day order's window starts, the later of the decision's
    last acknowledgement and the time its send result was stored, or `None`
    where no order of the decision was acknowledged.
    """
    if tif is TimeInForce.CLS:
        session = sessions.opened_by(decided)
        if working:
            session = sessions.after(session.day)
        return session.close + IN_FLIGHT_AFTER_CLOSE
    if started is not None:
        return started + DAY_ORDER_WINDOW
    return decided + IN_DOUBT_LIMIT


def window_start(
    entry: DecisionEntry, view: View, head: Callable[[str], StoredBlob]
) -> datetime | None:
    """When a day order's window starts for the `decision` entry, or `None` with no order acked.

    It is the later of the newest `acked_at` of the entry's orders and the time
    the store stored the decision's send result. `head`'s `BlobMissing`, a
    result not stored yet, is raised, and so is any other error.
    """
    acked = _acked(entry, view)
    if not acked:
        return None
    return max(*acked, head(_send_result(entry)).stored_at)


def _acked(entry: DecisionEntry, view: View) -> list[datetime]:
    """The `acked_at` of each of the entry's orders the broker acknowledged."""
    return [
        order.acked_at
        for intent in entry.orders
        if (order := view.orders.get(intent.client_order_id)) is not None
        and order.acked_at is not None
    ]


def _send_result(entry: DecisionEntry) -> str:
    """The key of the decision's send result."""
    return result_key(entry.deployment, entry.run, entry.decision_at, SEND_STAGE)


def judge(
    seq: int,
    entry: DecisionEntry,
    view: View,
    now: datetime,
    sessions: SessionTable,
    read: Callable[[str], bytes],
    table: Sequence[str],
    head: Callable[[str], StoredBlob],
) -> tuple[int, list[Unmatched]] | None:
    """How many strategy targets the `decision` entry `seq` holds, and each with no outcome.

    It gives `None` while a request of the entry is in flight. `table` names the
    deployment's strategies, each judged where the entry names no file portfolio
    wrote, since the entry is execution's and cannot vouch for what it left out.
    `read` gets a blob's bytes. Its `BlobMissing` reads as a file not stored, and any other
    error is raised, since the match cannot judge what it cannot read. `head` gives
    when a blob was stored, which a day order's window reads as `window_start` says,
    and its `BlobMissing` holds the decision in flight until `STALL_AFTER_CLOSE` past
    its session's close, when the window counts from the last acknowledgement alone.
    """
    started: datetime | None = None
    read_start = False
    unstored: str | None = None
    for intent in entry.orders:
        order = view.orders.get(intent.client_order_id)
        if order is not None and order.state in ENDED:
            continue
        if order is not None and order.state in _PENDING:
            return None
        working = order is not None and order.state in _WORKING
        if intent.time_in_force is not TimeInForce.CLS and not read_start:
            read_start = True
            try:
                started = window_start(entry, view, head)
            except BlobMissing:
                # The send result is not stored yet, so the window has not started. An hour
                # past the close the supervisor stalls, which stores no result, so nothing is
                # left to wait for and the window counts from the last acknowledgement.
                if now < sessions.opened_by(entry.decision_at).close + STALL_AFTER_CLOSE:
                    return None
                started = max(_acked(entry, view))
                unstored = _send_result(entry)
        if now < in_flight_until(
            intent.time_in_force, entry.decision_at, sessions, working=working, started=started
        ):
            return None
    published, everyone = _published(entry, read)
    copied = {target.strategy: target for target in entry.targets}
    planned: dict[str, list[str]] = defaultdict(list)
    for intent in entry.orders:
        planned[intent.strategy].append(intent.client_order_id)
    strategies = sorted(
        set(copied) | set(planned) | set(published or {}) | (set(table) if everyone else set())
    )
    found = []
    for strategy in strategies:
        why = everyone or _why(strategy, copied, planned[strategy], published or {}, view)
        if why is not None and started is not None and planned[strategy]:
            ended = started + DAY_ORDER_WINDOW
            why = f"{why}, past its window from {started:%H:%M:%S}Z to {ended:%H:%M:%S}Z"
        if why is not None and unstored is not None and planned[strategy]:
            why = f"{why}, and the decision's send result {unstored} was never stored"
        if why is not None:
            found.append(Unmatched(seq, entry.run, entry.decision_at, strategy, why))
    return len(strategies), found


def _published(
    entry: DecisionEntry, read: Callable[[str], bytes]
) -> tuple[Mapping[str, TargetPortfolio] | None, str | None]:
    """Portfolio's targets by strategy, or why none of the entry's requests can match them."""
    key = output_key(entry.deployment, entry.run, entry.decision_at, PORTFOLIO_STAGE, TARGET_OUTPUT)
    ref = entry.inputs.get("targets")
    if ref is None:
        return None, f"the decision entry names no targets file, where portfolio writes {key}"
    if ref.key != key:
        return None, f"the decision entry names {ref.key} as its targets, not portfolio's {key}"
    try:
        data = read(key)
    except BlobMissing:
        return None, f"portfolio's {key} is not stored"
    if sha256_of(data) != ref.sha256:
        return None, f"portfolio's {key} holds other bytes than the decision entry names"
    try:
        file = decode_output(data, TargetPortfolio)
    except CodecError as error:
        return None, f"portfolio's {key} is no target file: {error}"
    if file.header.decision_at != entry.decision_at:
        return (
            None,
            f"portfolio's {key} is of the decision at {file.header.decision_at.isoformat()}",
        )
    return {target.strategy: target for target in file.entries}, None


def _why(
    strategy: str,
    copied: Mapping[str, TargetPortfolio],
    orders: Sequence[str],
    published: Mapping[str, TargetPortfolio],
    view: View,
) -> str | None:
    """Why `strategy`'s request has no outcome, or `None` where it has one."""
    target = published.get(strategy)
    if target is None:
        if orders:
            return (
                f"the decision entry planned {', '.join(orders)}, and portfolio's target holds no "
                f"request of {strategy}"
            )
        return (
            f"the decision entry copies a target of {strategy} that portfolio's file does not hold"
        )
    if copied.get(strategy) != target:
        return f"the decision entry copies another target of {strategy} than portfolio's file holds"
    for name in orders:
        order = view.orders.get(name)
        if order is None:
            return f"the decision entry planned {name}, and no intent of it is journaled"
        if order.state not in ENDED:
            return (
                f"{name} has no entry that ends it past its time in flight, and is "
                f"{order.state.value}"
            )
    return None


class Match:
    """The outcome match and the retiring check of one deployment's account, for one run."""

    def __init__(
        self,
        *,
        store: BlobStore,
        storage: Storage,
        mode: Mode,
        deployment: str,
        account: str,
        run: str,
        today: date,
        sessions: SessionTable,
        now: Callable[[], datetime],
        alarm: Callable[[Kind, str, str], None],
        strategies: Sequence[str],
    ) -> None:
        self._store = store
        self._storage = storage
        self._mode = Mode(mode)
        self._deployment = deployment
        self._account = account
        self._run = run
        self._today = today
        self._sessions = sessions
        self._now = now
        self._alarm = alarm
        self._strategies = tuple(strategies)
        self._journal = Journal(store, account)
        # The journal position judged through, read once from the newest record.
        self._through: int | None = None
        self._recorded_at: datetime | None = None

    @property
    def through(self) -> int | None:
        return self._through

    def run(self, *, record: bool = False) -> datetime:
        """Judge every request past the position that has left flight, then record where due.

        It returns the time it finished, once its record is written or none is
        due, and raises whatever it could not read or write. `record` writes a
        record whether or not one is due, as the start and the run's last tick do.
        """
        view = self._journal.view()
        if self._through is None:
            self._through = self._started(view)
        now = self._now()
        through = view.through.seq
        checked = 0
        found: list[Unmatched] = []
        for seq in sorted(s for s in view.decisions if s > self._through):
            entry = view.decisions[seq]
            judged = judge(
                seq,
                entry,
                view,
                now,
                self._sessions,
                self._store.get,
                self._strategies,
                self._store.head,
            )
            if judged is None:
                through = seq - 1
                break
            count, unmatched = judged
            self._halt(view, unmatched, now)
            checked += count
            found += unmatched
        moved = through != self._through
        self._through = through
        due = record or moved or self._recorded_at is None or now - self._recorded_at >= MATCH_EVERY
        if due:
            done = MatchRecord(
                format=RUN_RECORD_FORMAT,
                deployment=self._deployment,
                run=self._run,
                through=through,
                checked=checked,
                unmatched=len(found),
                retiring=RETIRING,
                ran_at=now,
            )
            self._storage.keep(match_key(self._deployment, self._run, now), encode(done))
            self._recorded_at = now
        return now

    def _started(self, view: View) -> int:
        """The position the newest record names, of this run or one before it, or the head."""
        found = newest_match(self._store, self._deployment, self._mode, self._today)
        return view.through.seq if found is None else found.through

    def _halt(self, view: View, unmatched: Sequence[Unmatched], now: datetime) -> None:
        """Halt each strategy with no outcome at one decision, then page it."""
        if not unmatched:
            return
        by: dict[str, list[Unmatched]] = defaultdict(list)
        for one in unmatched:
            by[one.strategy].append(one)
        clears = view.clears
        for strategy, ones in sorted(by.items()):
            first = ones[0]
            why = "; ".join(one.why for one in ones)
            reason = (
                f"the outcome match found no recorded outcome for {strategy}'s request at the "
                f"decision of {first.decision_at.isoformat()} in run {first.run}, entry "
                f"{first.seq}: {why}"
            )
            write_halts(
                self._storage,
                self._account,
                [strategy],
                first.run,
                reason,
                first.decision_at,
                now,
                journal_clears=clears,
                cause=MATCH_CAUSE,
            )
            # Scoped by strategy, so a pager holds no strategy's page as a repeat of another's,
            # while a fault that repeats at every decision pages each strategy at the pager's
            # interval rather than once a decision. The first page's halt already holds it.
            held = _held(view, strategy, self._mode)
            self._alarm(
                OUTCOME_MISMATCH,
                f"{self._deployment}: {reason}. A halt holds {strategy}, so it sends no new "
                f"order, and each strategy no mismatch halts trades on. {held}. "
                f"{who(self._mode)}, with `ithildin halt clear` once the cause is found, and "
                "`ithildin halt explain` names the halt",
                strategy,
            )


def _held(view: View, strategy: str, mode: Mode) -> str:
    """`strategy`'s open positions, and its working orders that add to one, for the page.

    On shadow, whose simulated broker has no site, it names the orders and says so.
    """
    held = view.book.positions_by_strategy.get(strategy, {})
    positions = [f"{instrument} {qty:+f}" for instrument, qty in sorted(held.items()) if qty]
    adding = []
    for order in view.live.values():
        intent = order.intent
        if intent.strategy != strategy or order.state not in OPEN or order.state in _PENDING:
            continue
        left = intent.qty - order.filled
        position = held.get(intent.instrument, Decimal(0))
        if left and (not position or (left > 0) == (position > 0)):
            shown = f" (the broker's {order.broker_order_id})" if order.broker_order_id else ""
            adding.append(f"{intent.client_order_id}{shown}")
    orders = "; ".join(adding) or "none"
    if mode is Mode.SHADOW:
        return (
            f"Open positions of {strategy}: {'; '.join(positions) or 'none'}. Working orders that "
            f"add to a position: {orders}. {site_step(mode, 'For a person to cancel')}"
        )
    return (
        f"Open positions of {strategy}: {'; '.join(positions) or 'none'}. Working orders that add "
        f"to a position, for a person to cancel at the broker: {orders}"
    )
