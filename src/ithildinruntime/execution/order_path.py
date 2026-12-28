"""The one path an order takes to a broker.

`OrderPath` is the only holder of a `Broker`. `send` takes a client order id
and nothing else, and everything about the order comes from the `decision`
entry the journal holds, so no caller can hand it an order that was not
planned, or a looser limit. docs/architecture/06-runtime.md's `#### Send, once
per order` gives the steps.

1. A view of the journal, the plan the order is in, and the hard caps.
2. The `intent` entry.
3. The controls, apart from the order's last moment and the loss stop.
4. The inputs the gate is handed, and the order's last moment.
5. A second view, the loss stop's state from `Latch`, one judged reading of the
   clock, which is both the time the order's last moment is checked at and the
   gate's `now`, and the gate, whose quotes can end the order's last moment
   sooner.
6. The `verdict` entry, and the loss stop's firing where it read the day's loss
   past its stop. For a leg of a close the firing comes first, as below.
7. The order's last moment again, on a judged reading, then `Breakers.refusing`,
   which makes no probe, and the `sending` entry.
8. The private submit, which takes that entry's acknowledgement and nothing
   else. It views the journal again, refuses an order the journal does not show
   as just approved and just sending, reads the hard caps, the loss stop and
   every control again, renews the lease, reads the broker's clock, stores the
   read through what the caller handed and compares it by
   `core.broker_clock_fault`, checks the order's last moment on a judged
   reading, and calls the broker. A firing this process holds, and the count of its firings
   since the checks began, are read last, under the lock the call is marked
   under.
9. The entry that says what the broker answered.

**A leg of the close after a broker's own trade goes out past a loss stop that
fired.** The gate decides which orders those are, from the `close` entry the
journal holds, so nothing a caller passes marks one. Five places here stop any
other order on a firing: the ask, the verdict step, the last checks' read of the
journal, their read of the stop's blob, and the test under the lock. None of them
stops a leg of a close on a firing that is wholly stored. The runtime page's
`##### Which firings still hold a close` says which firings do, and its table what
each place tests. A leg whose own check is the first to read the loss past its
stop pages, journals the firing and is checked again before its `verdict`, because
an entry between the `verdict` and the `sending` would end the order.

**Every time read here that a quote's age or an order's last moment is judged
by comes from a judged reading of the clock.** `judged` reads the clock once
and hands the reading to `core.clock_faults` before its time is used. A
reading past the clock's bound raises `ClockFault`, which journals the order
`abandoned` with the reason at a submit and halts the decision. It writes no
`quote_aged` hold, unlike a quote that aged past the order's last moment,
because a clock gone wrong says nothing about the quote. On shadow and paper
the next decision on a good clock goes on, and on live the hold that every
halt waits on from #11 applies to it as to any other. A cancel and the kill
switch judge no reading, because they read the clock only to stamp an entry.

**No new order goes out on a clock the broker has not vouched for just before
it.** Step 8 reads the broker's clock on the pass of checks it is about to
count, after the lease's renewal, so the read's own storing, each of its calls
retried up to its deadline, is the only store work between the read and the
call, and a read that takes the pass past `_PASS` makes the pass again. It
stores the read before it is judged, and raises `ClockFault` where the broker's
time lies outside the platform's send and receive times widened by
`core.BROKER_TOLERANCE` on each side, so the order is journaled `abandoned` and
the decision halts with no `quote_aged` hold. A cancel and the kill switch
never read the broker's clock. docs/architecture/06-runtime.md's `#### The
broker's clock before each new order` carries the reasoning.

The account's lease, which `execution/lease.py` holds, wraps those steps. `send`
reads the journal, then takes the lease, and journals a takeover where one is
owed, before step 1. The renewal of the lease is the fifth of step 8's checks,
and the release comes in a `finally`, whatever ends the send.
docs/architecture/06-runtime.md's `#### The account's lease, around each submit`
gives the steps.

An order reaches the broker at most once. Only the call whose `intent` the
journal took goes past step 2, and the account gives each `sending` entry's
acknowledgement to one submit. An order whose answer is unknown is `in_doubt`,
which `settle` settles by asking the broker. Nothing here sends it again.

`settle` takes an order of a plan whose send stage has ended, or the order the
send stage just sent, before any later order of its plan goes out, and moves it
to where only the broker moves it on, in this order. An entry about the order
that this process holds and the journal has not taken is stored first.

1. An order with no entry, `Intended` or `Approved` is journaled `abandoned`,
   with an `intent` first where it has none.
2. A `Sending` order gets the crash half of `in_doubt`, since only its writer
   may journal that nothing left.
3. An `InDoubt` order is found through `Broker.find_order`, read from its
   `sending` less `OVERLAP`, and that answer is stored and named by a `read`
   entry before it is judged. A list that failed or did not come whole settles
   nothing. A whole list that omits the order, asked for once its time in
   force ran out by `journal.lost_from`, journals it `lost`, and the caller
   whose entry landed, or may have, pages `GIVEN_UP`. One asked for sooner, or that omits an
   order the journal or any stored read of the broker since its `sending`
   shows the broker had, keeps it in doubt. One row that `copy_differs`
   finds no difference in is looked up by the broker's id, and that answer is
   stored and named the same way. A match journals the `ack`, unless a takeover
   named the order late under an older lease, whose `ack` the fold refuses, so
   it halts. A match whose copy shows the order
   rejected with nothing filled journals the `ack` and then `rejected`, from
   the same answer's bytes and time, since the broker took the order and then
   rejected it. One that shows it rejected with a fill keeps it in doubt and
   halts, and so does a rejected copy whose row shows a fill, or a state other
   than working, pending a cancel or rejected, since a fill never shrinks, an
   end never changes and a state the adapter does not map may hold a fill. Any
   other row, more than one, or a lookup that disagrees is journaled as an
   `unmatched_order`, which pulls the account's kill switch as `outside_pull`
   says, and halts. Each outcome that leaves the order in doubt and that a
   later lookup may settle raises `StillInDoubt`, which the send stage tries
   again on.

**What a person reads holds none of a broker's text.** A reason, an alarm and a
halt name the order, the step and an error's type or a store's code. Two things
of a broker's pass: its order id, where it is one the journal takes, and the
reason of a `Halt` an adapter raises. The broker's own bytes reach an entry's
`raw` and a read's pages alone. A store's own words are left out the same way,
apart from a halt `core.Storage` raises on a decision's files or the hard caps.
"""

from __future__ import annotations

import secrets
import threading
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from typing import NamedTuple

from ithildinruntime.core import (
    CLOCK_READ_FAILED,
    CLOCK_READ_UNSTORED,
    KILL_SWITCH_CANCELS,
    QUOTE_AGED,
    QUOTE_FAULT,
    SEND_STAGE,
    STORE_OUTAGE,
    SUITE,
    UNJUDGED_STAGE,
    AccountSettings,
    Ack,
    Alarm,
    Alerts,
    BeforeClose,
    BlobMissing,
    BlobRef,
    BlobStore,
    Book,
    Broker,
    BrokerOrder,
    BrokerState,
    BrokerUnavailable,
    CashRead,
    Clears,
    Clock,
    ClockRead,
    ClockReading,
    CodecError,
    FillsRead,
    FoundOrder,
    GateInputs,
    Halt,
    HardCaps,
    InstrumentId,
    JournalAck,
    KeyExists,
    Limit,
    LossReading,
    OrderEntry,
    OrderIntent,
    OrderLookup,
    OrderRecord,
    OrdersRead,
    OrderState,
    OrderType,
    Outage,
    Outcome,
    PlannedClose,
    PositionsRead,
    QuoteFault,
    RecordsRead,
    RiskGate,
    Snapshot,
    StopState,
    Storage,
    StoreError,
    StrategyConfig,
    Verdict,
    account_halt_key,
    broker_clock_fault,
    caps_alone,
    caps_key,
    clock_faults,
    encode,
    error_name,
    held,
    is_broker_id,
    journal_entry_key,
    load_sessions,
    parse_caps,
    parse_loss_stop,
    quote_faults,
    read_order_id,
    readable_until,
    require_current,
    sha256_of,
    smaller_stop,
    takeover_key,
    tighten,
    to_utc,
    written_loss_stop,
)
from ithildinruntime.core.budget import forget, held_back, not_after, reserving
from ithildinruntime.journal import (
    DOUBTFUL,
    ENDED,
    NOT_SENT,
    RAW_LIMIT,
    UNKNOWN_ANSWER,
    AbandonedEntry,
    AckEntry,
    CancelAnswerEntry,
    CancelEntry,
    CancelledEntry,
    CancelRefusedEntry,
    CloseEntry,
    DecisionEntry,
    ExpiredEntry,
    InDoubtEntry,
    IntentEntry,
    Journal,
    LostEntry,
    NumberTaken,
    ReadEntry,
    Record,
    RejectedEntry,
    Repeat,
    RowCancel,
    RowCancelAnswerEntry,
    RowCancelEntry,
    SendingEntry,
    StrategyOffEntry,
    SuiteEntry,
    TakeoverEntry,
    UnmatchedOrderEntry,
    VerdictEntry,
    View,
    kind_of,
    lost_from,
    record_of,
)

from .alarms import (
    ANSWER_REFUSED,
    GIVEN_UP,
    IN_DOUBT,
    LEASE_ABSENT,
    LEASE_RELEASE,
    LEASE_REWRITE,
    LEASE_TAKEN,
    LOSS_FIRED,
    LOSS_PAST,
    MOVED_BY_ANOTHER,
    TAKEOVER_FAILED,
    UNJOURNALED,
)
from .breaker import Breakers
from .controls import Controls, OffVersion, Stopping, Where
from .holds import hold
from .inputs import Inputs, read_held_to_caps, read_inputs, read_measured
from .latch import Latch
from .lease import (
    FORMAT,
    MARGIN,
    PERIOD,
    AbsentHalt,
    AccountLease,
    Held,
    Holder,
    LeaseHeld,
    LeaseLost,
    Taken,
    TakeoverRead,
)
from .matched import PLAN_MARGIN
from .outside_pull import OutsidePulls
from .patience import Patience, Tries, code_of
from .shown import shows

__all__ = [
    "HELD_BACK",
    "OVERLAP",
    "Asked",
    "CancelOutcome",
    "ClockFault",
    "Judged",
    "RowOutcome",
    "OrderPath",
    "Outage",
    "LOOKUPS_FOR",
    "Settled",
    "Shared",
    "TakenOver",
    "Unread",
    "UnreadFired",
    "Unstored",
    "cancel_entry",
    "LookupUnstored",
    "Unjudged",
    "StillInDoubt",
    "copy_differs",
    "ended_entry",
    "judged",
    "later_send",
    "unhedged_legs",
    "quietly",
    "read_loss",
    "row_answer",
]

# How many times a step that lost its number starts over.
_STARTS_OVER = 5
# How many numbers an answer may lose before it is kept for later. Each loss is another
# writer's entry.
_NUMBERS = 100
# How long one pass of a submit's checks may take, in seconds, for its first read to still hold
# at its last.
_PASS = 5.0
_NOT_SENT = NOT_SENT
# What an order or a cancel the request budget held back is journaled as, so no page sends a
# person to look for a fault at the broker.
HELD_BACK = "the request budget held it back, so nothing was sent"
_DOUBTFUL = DOUBTFUL
# The states an order can be cancelled from, and the one a cancel that settles nothing leaves.
_CANCELLABLE = frozenset({OrderState.ACKNOWLEDGED, OrderState.PARTLY_FILLED})
# A leg that keeps its pair whole: taken or filled. A leg whose cancel has no answer does not, since
# the broker may have cancelled it while its partner works on.
_WHOLE = frozenset({OrderState.ACKNOWLEDGED, OrderState.PARTLY_FILLED, OrderState.FILLED})
# How long a takeover of a dead runner's send stage holds the account's lease before it starts no
# more lookups: the lease's period, 30 seconds. That keeps an ordinary hold under the 70 seconds the
# kill switch's wait alarms at, twice the period and the margin. It bounds only when a lookup
# starts: one that started before it, and the cancels after it, still run, so a slow broker or
# store can hold the lease longer, and the kill switch's wait alarm then names the holder.
LOOKUPS_FOR = PERIOD.total_seconds()
_CANCEL_PENDING = frozenset({OrderState.CANCEL_SENT})
# What a broker's copy shows of an order nothing of which is left open.
_ENDED_COPY = frozenset(
    {BrokerState.CANCELLED, BrokerState.EXPIRED, BrokerState.FILLED, BrokerState.REJECTED}
)
# How many lists one takeover's time may hold before it halts.
_LISTS = 8
# The states a takeover finds an order late in, where a broker may still take it: a `sending`
# with no answer.
_LATE = frozenset({OrderState.SENDING, OrderState.IN_DOUBT})
# How far before an order's `sending` the list that finds it is read. It is larger than twice
# the clock's bound of 1 second, since the broker dates an order by a clock of its own.
OVERLAP = timedelta(seconds=60)

# Why a firing's entry says the stop fired, by the read that found the loss past its stop.
_DECIDED = "the day's loss at the decision's own time read past its stop"
_NOW = "the day's loss at the clock's time read past its stop"
_CHECKED = "an order's check read the day's loss past its stop"


def quietly(report: Callable[[], None]) -> Callable[[], None]:
    """`report`, which no error in it can turn into one of the order path's."""

    def call() -> None:
        try:
            report()
        except BaseException:
            return

    return call


def alarm_of(alerts: Alerts, alarm: Alarm) -> str:
    """`_alarm`, for the account's kill switch pulls, which send through the same channel."""
    return _alarm(alerts, alarm)


# What `_alarm` adds where an alarm could not be sent.
UNSENT = ". The alarm could not be sent: "


def _alarm(alerts: Alerts, alarm: Alarm) -> str:
    """Send one alarm, and say what a halt adds where it could not be sent.

    Nothing an alert channel raises stops what follows, such as an answer's
    entry. A worker runs its handlers in threads, where no error ends the process.
    """
    try:
        alerts.alarm(alarm)
    except BaseException as error:
        return f"{UNSENT}{error_name(error)}"
    return ""


def _reason(halt: Halt) -> str:
    """A halt's reason where it is text. An adapter's own kind of halt may hold another."""
    reason = _plain(lambda: halt.reason, str)
    return error_name(halt) if reason is None else reason


def _plain[T](read: Callable[[], object], kind: type[T]) -> T | None:
    """What a read of an adapter's object gives, where it is exactly `kind`.

    A subclass is none, because its own code would run wherever it is used next.
    """
    try:
        found = read()
    except BaseException:
        return None
    return found if type(found) is kind else None


def _said(error: BaseException) -> str:
    """An error in words of the platform's own: a halt's reason, a broker call's, or a code.

    A `BrokerUnavailable` names only the call and an error's type.
    """
    if isinstance(error, BrokerUnavailable):
        return f"{error}"
    return _reason(error) if isinstance(error, Halt) else code_of(error)


def _unproved(lost: LostEntry, sent: datetime) -> str:
    """Why an order is given up and when its `sending` was stored, for a look at the broker."""
    return (
        f"{lost.reason}. Its `sending` was stored at {sent.isoformat()}. Whether it was sent is "
        "unproved"
    )


class Named:
    """`Alerts` whose every alarm names the account first, by its alias, and is scoped to it."""

    def __init__(self, alerts: Alerts, account: str) -> None:
        self._alerts = alerts
        self._account = account

    def alarm(self, alarm: Alarm) -> None:
        self._alerts.alarm(alarm.about(f"account {self._account}", self._account))

    def heartbeat(self) -> None:
        self._alerts.heartbeat()


@dataclass(eq=False)
class _Kept:
    """One entry the journal has not taken, about an order the broker may have."""

    name: str
    record: Record
    at: datetime
    sent: str
    # What a halt adds where an alarm about this entry could not be sent.
    added: str = ""
    # The number of the `cancel` entry an answer to a cancel answers, or `None` for a submit's.
    answers: int | None = None

    @property
    def what(self) -> str:
        return f"the {kind_of(self.record)} of {self.name}, which was {self.sent}"


class Unstored:
    """The entries an account owes its journal, kept in one place for every path.

    An order's fate is known here alone once the broker has answered, so an
    entry stays until the journal takes it or shows that it already knows. An
    alarm about one that could not be sent waits in a queue of its own, which
    each `settle` tries once through, and halts nothing. So does one sent through
    `alarm`, as `Account.alarm` sends a stage's and the worker's.
    """

    def __init__(
        self, journal: Journal, alerts: Alerts, patience: Patience, owner_step: str
    ) -> None:
        self._journal = journal
        self._alerts = alerts
        self._patience = patience
        self._owner_step = owner_step
        self._kept: list[_Kept] = []
        # Each answer to a `row_cancel` the journal has not taken, which moves no order.
        self._rows: list[tuple[RowCancelAnswerEntry, str | None]] = []
        self._alarms: deque[Alarm] = deque()
        self._lock = threading.Lock()

    def names(self) -> tuple[str, ...]:
        with self._lock:
            return (
                *(kept.what for kept in self._kept),
                *(_row_what(row, broker) for row, broker in self._rows),
            )

    def put_row(
        self,
        cancel: int,
        record: RowCancelAnswerEntry,
        report: Callable[[], None],
        broker: str | None = None,
    ) -> str:
        """Store an answer to the `row_cancel` at entry `cancel`, and return what a halt adds.

        It is kept before the first try, as `put` keeps an order's, so a journal
        that does not take it loses no answer, and each `settle` tries it again.
        """
        with self._lock:
            self._rows.append((record, broker))
        added = ""
        try:
            self._store_row(record, report, once=True)
            return added
        except Exception as error:
            failed = _said(error)
            alarm = UNJOURNALED(
                f"the journal did not take it ({failed}): {_row_what(record, broker)}. The owner's "
                f"step: {self._owner_step}",
                scope=f"row-cancel-{cancel}",
            )
            if not self._alarm(alarm, report):
                added = ". An alarm about it could not be sent"
            if isinstance(error, StoreError):
                try:
                    self._store_row(record, report)
                    return added
                except Exception as again:
                    failed = _said(again)
        raise Halt(
            f"the journal did not take it ({failed}): {_row_what(record, broker)}. It is kept "
            f"and tried again before the next send{added}"
        )

    def _store_row(
        self, record: RowCancelAnswerEntry, report: Callable[[], None], once: bool = False
    ) -> None:
        """Append an answer to a `row_cancel` until it lands.

        It appends nothing where the journal already holds this very answer, as
        an append whose reply was lost leaves it, so one broker answer is never
        journaled twice. Another answer of the same cancel, such as a lookup's
        that settled it first, is another message of the broker's, so this one
        is journaled beside it, and the fold keeps the first settling one.
        """
        tries = None if once else self._patience.tries(report)

        def tried[R](call: Callable[[], R]) -> R:
            if tries is not None:
                return tries(call)
            try:
                return call()
            finally:
                report()

        for _ in range(_NUMBERS):
            view = tried(self._journal.view)
            # Read on every try, the first too: another thread's `settle` may land a kept answer
            # between its keeping and this try.
            held = tried(lambda: [record_of(e) for e in self._journal.read(after=record.answers)])
            if record in held:
                # An append whose reply was lost landed all the same.
                break
            try:
                tried(lambda v=view: self._journal.record(v, record, record.received_at))
            except NumberTaken:
                continue
            break
        else:
            raise Halt(f"other writers took {_NUMBERS} numbers in a row")
        with self._lock:
            self._rows = [kept for kept in self._rows if kept[0] is not record]

    def put(
        self,
        name: str,
        record: Record,
        at: datetime,
        sent: str,
        report: Callable[[], None],
        answers: int | None = None,
        paged: bool = True,
    ) -> tuple[OrderState, str]:
        """Store what became of an order, and return its state and what a halt adds.

        It is kept before the first try, so no error can lose it. An order in
        doubt alarms at once, ahead of its entry, unless `paged` is false, as
        for the send stage, which looks the order up and pages once its tries
        end, or at once where the journal cannot be read after the send.
        `answers` names the `cancel` entry an answer to a cancel answers, which
        its stand-in names too.
        """
        kept = _Kept(name, record, at, sent, answers=answers)
        with self._lock:
            self._kept.append(kept)
        if paged and isinstance(record, InDoubtEntry):
            self._say(
                kept,
                IN_DOUBT(f"the order {name} is in doubt, {sent}: {record.reason}", scope=name),
                report,
            )
        try:
            return self._store(kept, report, once=True), kept.added
        except Exception as error:
            failed = _said(error)
            self._say(
                kept,
                UNJOURNALED(
                    f"the journal did not take {kept.what}: {failed}. The owner's step: "
                    f"{self._owner_step}",
                    scope=name,
                ),
                report,
            )
            if isinstance(error, StoreError):
                try:
                    return self._store(kept, report), kept.added
                except Exception as again:
                    failed = _said(again)
        raise Halt(
            f"the journal did not take {kept.what}: {failed}. It is kept and tried again before "
            f"the next send{kept.added}"
        )

    def hold(
        self, name: str, record: Record, at: datetime, sent: str, report: Callable[[], None]
    ) -> OrderState | None:
        """Keep an entry and try it once, for a store that has just failed and paged.

        The one try sends no alarm about the journal's outage, since that paged
        already, and returns the state the order is in where it lands. Where the
        store does not answer it, the entry stays, and each `settle` tries it, as
        it tries every kept entry. An outage of another blob, such as the hard
        caps, leaves the journal answering, so the entry lands at once. A journal
        whose fold refuses the entry and takes the `in_doubt` that stands in for
        it pages that, as `put` does, and keeps nothing. One that refuses both
        raises its halt with the entry kept, and the caller's halt names it.
        """
        kept = _Kept(name, record, at, sent)
        with self._lock:
            self._kept.append(kept)
        try:
            return self._store(kept, report, once=True)
        except StoreError:
            return None

    def holds(self, name: str) -> bool:
        """Whether an entry about the order `name` waits here for the journal."""
        with self._lock:
            return any(kept.name == name for kept in self._kept)

    def settle_order(self, name: str, report: Callable[[], None]) -> None:
        """Store each kept entry about the order `name`, in the order kept, or halt.

        It is `settle` for one order, so a lookup of that order never writes a
        stand-in over the broker's own answer. An entry the journal still does
        not take raises a plain `Halt`, never an `Outage`, because the answer is
        then held only in memory.
        """
        with self._lock:
            waiting = [kept for kept in self._kept if kept.name == name]
        for kept in waiting:
            try:
                self._store(kept, report)
            except Exception as error:
                raise Halt(
                    f"the journal still does not take {kept.what}: {_said(error)}, so the "
                    f"broker's answer about {name} is held only in memory and nothing looks it up"
                ) from None

    def settle(self, report: Callable[[], None]) -> None:
        """Try each unsent alarm and each kept entry again, and halt naming each entry left."""
        with self._lock:
            waiting, owed = list(self._kept), len(self._alarms)
        for _ in range(owed):
            # Taken one at a time, so another thread that settles sends none of them twice.
            with self._lock:
                alarm = self._alarms.popleft() if self._alarms else None
            if alarm is not None:
                self._alarm(alarm, report)
        failing = []
        for kept in waiting:
            try:
                self._store(kept, report)
            except Exception as error:
                failing.append(f"the journal still does not take {kept.what}: {_said(error)}")
        with self._lock:
            rows = list(self._rows)
        for row, broker in rows:
            try:
                self._store_row(row, report)
            except Exception as error:
                failing.append(
                    f"the journal still does not take it ({_said(error)}): {_row_what(row, broker)}"
                )
        if failing:
            raise Halt(". ".join(failing))

    def _store(self, kept: _Kept, report: Callable[[], None], once: bool = False) -> OrderState:
        """Append the entry until it lands, and return the state the order is in."""
        tries = None if once else self._patience.tries(report)

        def tried[R](call: Callable[[], R]) -> R:
            if tries is not None:
                return tries(call)
            try:
                return call()
            finally:
                report()

        own = kept.record
        for _ in range(_NUMBERS):
            view = tried(self._journal.view)
            order = view.orders.get(kept.name)
            if order is None:
                raise Halt(f"the journal holds no order {kept.name}")
            doubt = _doubted(kept)
            if _holds(order, own):
                return self._done(kept, order.state)
            if any(
                tried(lambda s=e.seq: record_of(next(self._journal.read(after=s - 1)))) == doubt
                for e in order.entries
                if e.kind == kind_of(doubt)
            ):
                # An append whose answer was lost landed all the same.
                if own is not doubt:
                    self._in_doubt(kept, report, f", and the journal shows it {_now(order)}")
                return self._done(kept, order.state)
            if isinstance(own, RejectedEntry) and order.broker_order_id is not None:
                # The fold would take it, and the order another writer saw taken leaves the book.
                raise Halt(f"the journal shows it {_now(order)}")
            unsettled = _DOUBTFUL if isinstance(doubt, InDoubtEntry) else _CANCEL_PENDING
            if own is doubt and order.state not in unsettled:
                self._say(
                    kept,
                    ANSWER_REFUSED(
                        f"the order {kept.name} was kept as in doubt, {kept.sent}, and the "
                        f"journal shows it {_now(order)}",
                        scope=kept.name,
                    ),
                    report,
                )
                return self._done(kept, order.state)
            refused: list[str] = []
            for record in (own,) if own is doubt else (own, doubt):
                try:
                    _, after = tried(lambda v=view, r=record: self._journal.record(v, r, kept.at))
                except Halt as halt:
                    refused.append(halt.reason)
                    continue
                except NumberTaken:
                    break
                if record is not own:
                    self._in_doubt(kept, report)
                return self._done(kept, after.orders[kept.name].state)
            else:
                raise Halt(refused[0])
        raise Halt(f"other writers took {_NUMBERS} numbers in a row")

    def _in_doubt(self, kept: _Kept, report: Callable[[], None], shows: str = "") -> None:
        self._say(
            kept,
            ANSWER_REFUSED(
                f"the order {kept.name} is in doubt, {kept.sent}: the journal refused its "
                f"{kind_of(kept.record)}{shows}",
                scope=kept.name,
            ),
            report,
        )

    def _say(self, kept: _Kept, alarm: Alarm, report: Callable[[], None]) -> None:
        if not self._alarm(alarm, report):
            kept.added = ". An alarm about it could not be sent"

    def alarm(self, alarm: Alarm, report: Callable[[], None]) -> bool:
        """Send one alarm, or queue it to be tried at each later settle, and say whether it went."""
        return self._alarm(alarm, report)

    def unsent(self) -> tuple[str, ...]:
        """The reason of each alarm this process still owes, in the order it was raised."""
        with self._lock:
            return tuple(alarm.reason for alarm in self._alarms)

    def _alarm(self, alarm: Alarm, report: Callable[[], None]) -> bool:
        """Send one alarm, or queue it, and say whether it was sent."""
        sent = not _alarm(self._alerts, alarm)
        if not sent:
            with self._lock:
                self._alarms.append(alarm)
        report()
        return sent

    def _done(self, kept: _Kept, state: OrderState) -> OrderState:
        with self._lock:
            self._kept = [k for k in self._kept if k is not kept]
        return state


def _row_what(record: RowCancelAnswerEntry, broker: str | None = None) -> str:
    """An answer to a `row_cancel`, as a page names it: the broker's id, the entry and its words."""
    whose = "" if broker is None else f" of the broker's {_shown(broker)}"
    return (
        f"the answer to the cancel{whose} by its id at entry {record.answers}, which says: "
        f"{record.reason}"
    )


def _now(order: OrderRecord) -> str:
    """An order's state, with the broker's id where the journal holds one."""
    broker = order.broker_order_id
    return f"{order.state}" if broker is None else f"{order.state}, as the broker's {broker}"


# The states of a broker's list row that a rejection can follow, or that show it. Any other, a
# state the adapter does not map included, may hold a fill, so it contradicts a rejected lookup.
_BEFORE_REJECTION = frozenset(
    {BrokerState.WORKING, BrokerState.PENDING_CANCEL, BrokerState.REJECTED}
)


def _unheld(view: View, name: str, record: Record) -> Record | None:
    """`record`, or `None` where the journal already shows what it says of the order `name`."""
    order = view.orders.get(name)
    return None if order is not None and _holds(order, record) else record


def _holds(order: OrderRecord, record: Record) -> bool:
    """Whether the order's state already says what an entry would."""
    match record:
        case AckEntry():
            return order.broker_order_id == record.broker_order_id
        case RejectedEntry():
            return order.state == OrderState.REJECTED
        case AbandonedEntry():
            return order.state == OrderState.ABANDONED
        case InDoubtEntry() | CancelAnswerEntry():
            return False
        case CancelledEntry():
            return order.state == OrderState.CANCELLED
        case ExpiredEntry():
            return order.state == OrderState.EXPIRED
        case CancelRefusedEntry():
            return any(e.kind == "cancel_refused" and e.seq > record.answers for e in order.entries)
        case _:
            raise Halt(f"a {kind_of(record)} is never kept")


def _doubted(kept: _Kept) -> InDoubtEntry | CancelAnswerEntry:
    """What stands in for an entry the fold refuses, with the bytes it held.

    An answer to a cancel stands in as a `cancel_answer` of that cancel, since an
    `in_doubt` moves no order out of `CancelSent`.
    """
    record, raw, at = kept.record, None, kept.at
    if isinstance(record, InDoubtEntry | CancelAnswerEntry):
        return record
    if kept.answers is not None:
        reason = f"the journal refused the {kind_of(record)} of an order that was {kept.sent}"
        if isinstance(record, CancelledEntry | CancelRefusedEntry | ExpiredEntry):
            raw, at = record.raw, record.received_at
        return CancelAnswerEntry(kept.name, kept.answers, reason, raw, False, at)
    if isinstance(record, AckEntry | RejectedEntry):
        raw, at = record.raw, record.received_at
    reason = f"the journal refused the {kind_of(record)} of an order that was {kept.sent}"
    return InDoubtEntry(kept.name, reason, raw, False, at)


@dataclass(frozen=True)
class Shared:
    """What one account's paths share, built once by `Account`."""

    account: str
    store: BlobStore
    storage: Storage
    journal: Journal
    gate: RiskGate
    clock: Clock
    alerts: Alerts
    patience: Patience
    controls: Controls
    unstored: Unstored
    latch: Latch
    lease: AccountLease
    # Who takes the account's lease. Each take names a handler of its own under this one.
    holder: Holder
    # Whether the clock is measured against the time servers, so a reading with no answers
    # faults. It is false for a backtest alone, whose clock is history's.
    measured: bool
    # Each `sending` entry's acknowledgement that no submit has taken, by its number, with
    # the order's name, its last moment and the caps the gate was handed.
    cleared: dict[int, _Cleared] = field(default_factory=dict)
    # Each `sending` entry whose order the broker was called with, by its number.
    called: set[int] = field(default_factory=set)
    # The stored reads settle found not to show an order, by the order's name.
    unshown: dict[str, set[BlobRef]] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)
    # The process's breakers, whose open one refuses each `sending` entry, or `None` for none.
    breakers: Breakers | None = None
    # The kill switch pulls the account's unmatched orders and fills owe, or `None` for none.
    pulls: OutsidePulls | None = None

    def pull_owed(self, view: View, report: Callable[[], None]) -> str:
        """Pull the kill switch for each unmatched order or fill `view` owes: `outside_pull`.

        `view` is the caller's own, read or written just before, so no read of the
        journal whose failure stops the pull comes before the first create. It gives the words
        a halt adds for each pull that did not land. A journal that cannot be written once a
        switch stands leaves that pull for the next read to journal, and once every owed pull
        was tried it raises as any write of the journal does, naming each switch that stands.
        """
        if self.pulls is None:
            return ""
        tries = self.patience.tries(report)
        view_of = lambda: tries(self.journal.view)  # noqa: E731
        now = self.clock.now

        def append(view: View, record: Record) -> View:
            # Read once, so a resend builds the same bytes, as `Journal.record` asks.
            at = now()
            _, after = tries(lambda: self.journal.record(view, record, at))
            return after

        _, said, failed = self.pulls.pull_owed(view, view_of, append)
        if failed is not None:
            raise self.outage(f"a kill switch pull may not be journaled: {code_of(failed)}{said}")
        return said

    def lost_entry(self, record: Record, view: View) -> str:
        """Page the pull an unmatched entry whose answer was lost may owe: `outside_pull`.

        An account with no pulls, as the contract suite and replay run, gives none.
        """
        return "" if self.pulls is None else self.pulls.lost(record, view)

    def alarm(self, alarm: Alarm) -> str:
        """Send one alarm, and say what a halt adds where it could not be sent."""
        return _alarm(self.alerts, alarm)

    def hold(self, cause: str, at: datetime, reason: str, report: Callable[[], None]) -> str:
        """Hold the account on a fault of `cause` at the decision `at`: `holds.hold`.

        It returns the words the fault's halt adds, and never raises.
        """
        tries = self.patience.tries(report)
        return hold(
            self.store,
            self.storage,
            self.journal,
            self.clock,
            self.alarm,
            self.account,
            cause,
            at,
            reason,
            tries,
        )

    def judged(self) -> datetime:
        """The clock's time from one reading judged first: `judged`."""
        return judged(self.clock, self.measured)

    def outage(self, reason: str) -> Outage:
        """A store that did not answer, alarmed here, since no halt blob could be stored either."""
        reason = f"{reason}. The owner's step: {self.storage.owner_step}"
        return Outage(f"{reason}{self.alarm(STORE_OUTAGE(reason))}")

    def settle(self, report: Callable[[], None]) -> None:
        """Store each entry the journal has not taken, and complete the loss stop's firing.

        The kept broker answers come first, and a failure of the latch joins
        theirs rather than replacing it.
        """
        failing = []
        try:
            self.unstored.settle(report)
        except Halt as halt:
            failing.append(halt.reason)
        try:
            self.latch.complete(report)
        except Halt as halt:
            failing.append(halt.reason)
        except Exception as error:
            failing.append(f"completing the loss stop's firing raised {type(error).__name__}")
        if failing:
            raise Halt(". ".join(failing))


class _Last(NamedTuple):
    """The last moment an order may go out, and what sets it.

    `aged` says a quote's maximum age sets it, which the 2026-11-26 ruling on
    #206 holds the account on only where every cause holds.
    """

    at: datetime
    what: str
    aged: bool = False


class _Cleared(NamedTuple):
    ack: JournalAck
    name: str
    last: _Last
    caps: HardCaps


class _Planned(NamedTuple):
    """An order as its plan entry, number `seq`, plans it: a `decision`, a `close` or a `suite`.

    `decision` is the entry that names the files the gate reads and the read
    the plan was made on: the plan entry itself, or the `decision` a suite run
    names.
    """

    seq: int
    entry: DecisionEntry | CloseEntry | SuiteEntry
    order: OrderIntent
    decision: DecisionEntry | CloseEntry

    @property
    def close(self) -> PlannedClose | None:
        """What the gate reads of the `close` that plans it, or `None` for any other plan."""
        entry = self.entry
        return PlannedClose(entry.strategy, entry.orders) if isinstance(entry, CloseEntry) else None

    def closing(self, view: View) -> OffVersion | None:
        """The off switch the `close` that plans it goes out under, or `None` for any other plan.

        It raises `_Off` where the journal shows that close over, by a switch-on
        or a newer `outside_fill`, since nothing of it may go out then.
        """
        entry = self.entry
        if not isinstance(entry, CloseEntry):
            return None
        if view.closing(entry.strategy) != entry.fill:
            raise _Off(f"the close is over: the journal ended the close entry {entry.fill} started")
        return _off_version(view, entry.fill)

    @property
    def where(self) -> Where:
        """What the order's controls are filed under.

        A suite run's orders are filed under its start, a time no decision's
        send result is stored at, so the session's own send ending stops none.
        """
        entry = self.entry
        at = entry.started_at if isinstance(entry, SuiteEntry) else entry.decision_at
        return Where(self.order.strategy, entry.deployment, entry.run, at)

    @property
    def decided_at(self) -> datetime:
        """The time of the decision whose snapshot and V the gate reads."""
        return self.decision.decision_at

    @property
    def stress_of(self) -> str | None:
        """The strategy whose stress record holds the caps for a suite run's order, or `None`."""
        return self.entry.stress if isinstance(self.entry, SuiteEntry) else None


class _Approved(NamedTuple):
    """An order the gate approved, on the view its `verdict` left."""

    view: View
    last: _Last
    order: OrderIntent
    caps: HardCaps
    decision_at: datetime


class _Answer(NamedTuple):
    """What a submit of `order` came to: the broker's answer, or the type of what it raised.

    `went` is when the call went out, and `at` when its answer came, which is `went` where the
    clock could not be read after it. Both are when the `sending` was built, where an error of the
    path's own hid them.
    """

    order: OrderIntent
    went: datetime
    at: datetime
    ack: object
    error: str | None
    halt: str | None

    @property
    def broker(self) -> str | None:
        """The broker's id, where the answer is an `Ack` that holds one as plain text."""
        ack = self.ack
        return _plain(lambda: ack.broker_order_id, str) if type(ack) is Ack else None

    @property
    def sent(self) -> str:
        """Whether the order went out, in words, whatever else of the answer can be read."""
        if self.broker is None:
            return f"perhaps sent at {self.went.isoformat()}"
        return f"sent at {self.went.isoformat()}, as the broker's {_shown(self.broker)}"


class Asked(NamedTuple):
    """What the gate answered for one planned order before anything was journaled.

    `verdict` is `None` where the check raised `Halt`, and `reason` is empty
    for an approval and otherwise says, in words, what stopped the order.
    """

    client_order_id: str
    verdict: Verdict | None
    reason: str

    @property
    def approved(self) -> bool:
        return self.verdict is not None and self.verdict.approved


class Settled(NamedTuple):
    """The state `settle` left an order in, and what a person is to be told of it, or nothing.

    `copy` is the state the broker's copy of the order showed, where a lookup
    by the broker's id found it, and `None` otherwise.
    """

    state: OrderState
    said: str
    copy: BrokerState | None = None


class CancelOutcome(NamedTuple):
    """Where one cancel left its order, and what a person reads of it.

    `spent` says the kill switch's repeat stopped at its limit though the last
    lookup's copy showed the order working with no cancel pending, so no more
    cancels go out and a person acts now. `joined` is what the call joined to
    `said` that is not this cancel's own, such as a settle that failed.
    """

    state: OrderState
    said: str
    spent: bool = False
    joined: str = ""


class TakenOver(NamedTuple):
    """What a takeover of a dead runner's send stage did under its one hold of the account's lease.

    - `said` is each step's words, a step's failure among them, in the order they came.
    - `view` is the journal read after the last step, or `None` where it could not be read.
    - `tried` names each lone leg whose cancel may have reached the broker with no answer this
      takeover holds.
    - `plan` is each order planned at the decision, those of its closes among them, as the
      journal held it before the lease was taken, so a takeover whose last read failed still
      names every leg it took over.
    - `cancelled` names each lone leg whose cancel the takeover set out to send, whatever came of
      it. A page reads it only where the journal was read after the last step, since a takeover
      that could not read it names every leg anyway.
    - `closing` names each order of `plan` that a `close` of the decision plans, none of which
      is another's partner.
    """

    said: tuple[str, ...]
    view: View | None
    tried: tuple[str, ...]
    plan: tuple[OrderIntent, ...]
    cancelled: tuple[str, ...] = ()
    closing: tuple[OrderIntent, ...] = ()


class RowOutcome(NamedTuple):
    """What one cancel by the broker's id of a row came to.

    - `sent` says the cancel was journaled and the broker asked.
    - `settled` says the broker's answer shows the order ended.
    - `said` is what a person reads, the empty string where nothing needs saying.
    - `joined` is what the call joined to `said` that is not this cancel's own.
    """

    sent: bool
    settled: bool
    said: str
    joined: str = ""


class Judged(NamedTuple):
    """What one answer to a cancel comes to, by `cancel_entry`'s rule.

    - `record` is the entry it writes.
    - `said` is what a person reads.
    - `halt` is why it halts once the entry is journaled, or `None`.
    - `lost` says the answer settles nothing the broker said, so the order is
      looked up by the broker's id.
    """

    record: CancelledEntry | CancelRefusedEntry | CancelAnswerEntry | ExpiredEntry
    said: str
    halt: str | None
    lost: bool


class _Off(Exception):
    """A strategy that is off stops the order and not the decision."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Unjournaled(Exception):
    """An `abandoned` the store did not take, with what the journal last showed."""


class _StartOver(Exception):
    """An `intent` lost its number, so the order is decided again."""


class OrderPath:
    """The order path for one decision, and the only holder of its `Broker`.

    `report` tells the receive loop the handler is not hung. It is called after
    each store call made here, each broker call and each alarm about an answer,
    and nothing it raises reaches an order. `core.Storage` reports nothing while
    it tries a read again, so its retry's deadline has to be below the loop's
    heartbeat limit.
    No call here waits on a clock, so a stop cannot end one between the
    broker's answer and its entry.
    """

    def __init__(
        self,
        shared: Shared | Halt,
        broker: Broker,
        report: Callable[[], None],
        *,
        clocks: Callable[[str, ClockRead], BlobRef] | None = None,
    ) -> None:
        self._held = shared
        self._broker = broker
        self._report = quietly(report)
        # What stores each read of the broker's clock under its order's name, which the caller
        # hands in. A path handed none sends no new order.
        self._clocks = clocks
        # The account's lease as this path last wrote it, from a take until its release.
        self._lease: Held | None = None

    # Orders

    def send(self, client_order_id: str, *, paged: bool = True) -> OrderState:
        """Send one planned order, and return the state the journal then shows it in.

        An order that already has an entry is not sent again. One left
        `Intended` or `Approved` halts, and the state of any other is returned.
        A send that journals an order `ABANDONED` and returns it says the
        strategy is off, or, for a leg of a close, that the close is over, a
        strategy halt stands or the match record is too old. One the gate
        refused, the broker rejected or that is in doubt is returned too, for
        the send stage to look up or end its plan on.
        Anything else that stops an order raises `Halt`, or the error itself
        where the path does not expect it. A `Halt` raised once the broker's
        call went out has `after_call` set, since the broker may hold the order.
        An order in doubt pages at once unless `paged` is false, as for the send
        stage, which looks the order up and pages once its tries end, or at
        once where the journal cannot be read after the send.
        """
        self._one_account()
        self._shared.settle(self._report)
        try:
            self._take(client_order_id)
            return self._sent(client_order_id, paged)
        except Outage as outage:
            kept = self._let_go(paged=True)
            if kept:
                raise Outage(f"{outage.reason}. {kept}") from None
            raise
        finally:
            self._let_go()

    def _sent(self, client_order_id: str, paged: bool = True) -> OrderState:
        found = self._approve(client_order_id)
        if not isinstance(found, _Approved):
            return found
        went = self._shared.clock.now()
        ack = self._sending(client_order_id, found)
        try:
            answer = self._submit(ack)
        except _Off as off:
            return self._not_sent(client_order_id, off.reason, went)
        except Exception as error:
            if ack.seq not in self._shared.called:
                if isinstance(error, Outage):
                    # It paged, and each write the store would refuse would page it again.
                    whole = isinstance(error, _ReadUnstored)
                    raise self._held_unsent(client_order_id, error, went, whole) from None
                self._not_sent(client_order_id, _said(error), went)
                raise
            # The broker may have the order, whatever went wrong after its call.
            answer = _Answer(found.order, went, went, None, error_name(error), None)
        try:
            return self._journal_answer(client_order_id, answer, paged)
        except Halt as halt:
            # The broker may hold the order, so a caller that cannot read the journal says so.
            halt.after_call = True
            raise

    def _journal_answer(self, client_order_id: str, answer: _Answer, paged: bool) -> OrderState:
        """Journal the broker's answer to one order's submit, and return the state it leaves."""
        record, sent = self._read(answer)
        try:
            state, added = self._shared.unstored.put(
                client_order_id, record, answer.at, sent, self._report, paged=paged
            )
        except Halt as halt:
            if answer.halt is None:
                raise
            raise Halt(f"{_doubted_by(answer)}. {halt.reason}") from None
        if answer.halt is not None:
            raise Halt(f"{_doubted_by(answer)}{added}")
        if state is OrderState.ABANDONED:
            # The budget's word reaches the halt, so no page sends a person to the broker.
            held = isinstance(record, AbandonedEntry) and record.reason == HELD_BACK
            why = f": {HELD_BACK}" if held else ""
            raise Halt(f"the order {client_order_id} could not be sent to the broker{why}{added}")
        if isinstance(record, AckEntry) and state is not OrderState.ACKNOWLEDGED:
            self._late(client_order_id, state, sent, added)
        if added:
            raise Halt(f"the order {client_order_id} is {state}{added}")
        return state

    def _late(self, name: str, state: OrderState, sent: str, added: str) -> None:
        """Halt where the broker took an order a takeover found late, which the fold never acks."""
        try:
            late = self._view().late.get(name)
        except Halt:
            return
        if late is not None:
            raise Halt(
                f"the order {name} is a late order under an older lease, {sent}: the takeover at "
                f"entry {late} found it sent with no answer, and the broker's order list it "
                f"stored omits it, so it is {state} and never acknowledged. It may be working at "
                f"the broker, so a person looks it up there{added}"
            )

    def hold(self, client_order_ids: tuple[str, ...] | list[str]) -> tuple[OrderState, ...]:
        """Ask the gate about each order in turn and journal it, and send nothing.

        It stops at the first order that is not approved, and returns the state
        of each it reached.
        """
        self._one_account()
        self._shared.settle(self._report)
        states: list[OrderState] = []
        for name in client_order_ids:
            found = self._approve(name)
            states.append(OrderState.APPROVED if isinstance(found, _Approved) else found)
            if not isinstance(found, _Approved):
                break
        return tuple(states)

    def abandon(self, client_order_id: str, reason: str) -> OrderState:
        """Journal that a planned order was never sent, and why.

        It records the `intent` first where there is none, and halts, storing
        nothing, on an order that has a `sending` entry or has ended.
        """
        self._one_account()
        order = self._view().orders.get(client_order_id)
        state = None if order is None else order.state
        if state is None or state in _NOT_SENT:
            try:
                state = self._abandoned(client_order_id, reason)
            except _Unjournaled as failed:
                what = f"the abandoned of {client_order_id} was not stored: {failed}"
                raise self._outage(what) from None
            if state is OrderState.ABANDONED:
                return state
        raise Halt(f"the order {client_order_id} is {state}, so it is not abandoned")

    def ask(self, client_order_ids: tuple[str, ...] | list[str]) -> tuple[Asked, ...]:
        """Ask the gate about each planned order in turn, and store nothing but a hold.

        A quote fault at the gate's check holds the account, as `execution/holds.py`
        says, which writes its halt and journals its `hold` entry.

        Each order approved is counted open in the book the next is asked on, as
        a journal holding its `verdict` would count it. It stops at the first
        order the gate refuses or that raises `Halt`, and returns the answer of
        each it reached. An `Outage` is raised as it is, since it paged and is no
        refusal. An order the journal already holds an entry of halts,
        because a plan is asked about before any of it is journaled. It reads
        no control but the loss stop, which the gate is handed, and `send`
        reads every one again. It journals no order. It settles the account
        first, and a reading past the loss stop pages and fires the stop, as
        `Latch.fire` stores it, and ends the ask. For a leg of a close it does
        both once, where no firing stands, and keeps the gate's answer.
        """
        self._one_account()
        shared = self._shared
        shared.settle(self._report)
        view = self._book_view()
        book = view.account_book
        caps, caps_sha256 = self._caps()
        answers: list[Asked] = []
        read: dict[tuple[str, str, datetime], Inputs] = {}
        # Whether a leg of a close fired the stop here, which `view` is too old to show.
        fired = False
        for name in client_order_ids:
            if name in view.orders:
                raise Halt(f"the order {name} has an entry already, so its plan is not asked again")
            planned = self._planned(view, name)
            order = planned.order
            try:
                where = planned.where
                key = (where.deployment, where.run, where.decision_at)
                if key not in read:
                    read[key] = self._inputs(planned, caps, caps_sha256)
                inputs = read[key]
                limits = inputs.limits(order.strategy)
                state, error = shared.latch.state(view, shared.patience.tries(self._report))
                handed = GateInputs(
                    caps=caps,
                    valuation=inputs.valuation,
                    stop=state,
                    close_entry=planned.close,
                    stress_of=planned.stress_of,
                    loss_book=view.book,
                )
                now = shared.judged()
                verdict = shared.gate.check(order, book, inputs.snapshot, limits, handed, now)
            except Outage:
                # It paged, and is no refusal, so the stage asks and journals nothing more.
                raise
            except Halt as halt:
                reason = halt.reason
                if isinstance(halt, QuoteFault):
                    at = planned.decided_at
                    reason += shared.hold(QUOTE_FAULT, at, reason, self._report)
                answers.append(Asked(name, None, reason))
                break
            if verdict.loss.past and planned.close is not None:
                try:
                    fired = fired or self._fired_first(view, planned, verdict.loss)
                except Halt as halt:
                    answers.append(Asked(name, None, halt.reason))
                    break
            elif verdict.loss.past:
                # `loss` halts the decision on this before a plan is made. The gate read it
                # again here, and a loss past its stop sends nothing, pages and fires the stop.
                halt = self._fired(verdict.loss, where[1:], _CHECKED)
                answers.append(Asked(name, None, halt.reason))
                break
            if not verdict.approved:
                stop = shared.latch.said(view, state, error)
                answers.append(Asked(name, verdict, _refused(name, verdict, stop)))
                break
            answers.append(Asked(name, verdict, ""))
            book = _counted(book, order)
        return tuple(answers)

    def off(self, strategy: str) -> str | None:
        """Why a strategy is off as a plan is made, or `None` where nothing holds it.

        Its off switch, its halts and a match record too old for the whole plan
        each do. One that cannot be read halts the decision.
        """
        self._one_account()
        shared = self._shared
        tries = shared.patience.tries(self._report)
        stopping = shared.controls.strategy(
            strategy, tries, lambda: tries(shared.journal.view).clears, margin=PLAN_MARGIN
        )
        if stopping is None:
            return None
        if stopping.down:
            raise self._outage(stopping.reason)
        if stopping.halts:
            raise Halt(stopping.reason)
        return stopping.reason

    def close_held(self, view: View, strategy: str, fill: int) -> Stopping | None:
        """What stops the close the `outside_fill` at entry `fill` started, or `None`.

        That is an off switch other than the one the entry names, which ends the
        close, or one of the strategy's halts other than the retiring check's
        at its limit, or a match record too old, each of which holds it. One that
        cannot be read halts the decision, as `off` does.
        """
        self._one_account()
        shared = self._shared
        tries = shared.patience.tries(self._report)
        stopping = shared.controls.strategy(
            strategy, tries, lambda: view.clears, _off_version(view, fill)
        )
        if stopping is not None and stopping.down:
            raise self._outage(stopping.reason)
        if stopping is not None and stopping.halts:
            raise Halt(stopping.reason)
        return stopping

    def refused_on(self, client_order_id: str) -> Limit | None:
        """The limit the gate refused an order on, as its `verdict` holds it."""
        record = self._last_of(client_order_id, OrderState.REFUSED)
        return record.verdict.limit if isinstance(record, VerdictEntry) else None

    def abandoned_for(self, client_order_id: str) -> str:
        """Why an order was never sent, as its `abandoned` holds it."""
        record = self._last_of(client_order_id, OrderState.ABANDONED)
        return record.reason if isinstance(record, AbandonedEntry) else "the journal says no reason"

    def _last_of(self, client_order_id: str, state: OrderState) -> object:
        """The newest entry of an order in `state`, or `None` where it is not in it."""
        shared = self._shared
        tries = shared.patience.tries(self._report)
        order = self._view(tries).orders.get(client_order_id)
        if order is None or order.state is not state:
            return None
        seq = order.entries[-1].seq
        try:
            entry = tries(lambda: next(iter(shared.journal.read(after=seq - 1))))
        except StoreError as error:
            raise self._outage(f"the journal could not be read: {code_of(error)}") from None
        return record_of(entry)

    def settle(
        self,
        name: str,
        keep: Callable[[OrderLookup], BlobRef],
        stage: str,
        at: datetime,
        *,
        give_up: bool = True,
    ) -> Settled:
        """Settle one order of a plan, and never send it.

        It takes an order of a plan whose send stage has ended, and the send
        stage's own tries take the order it just sent, before any later order
        of the plan goes out. `keep` stores a broker's answer as it came and
        gives the stored file, which a `read` entry of `stage` at the decision
        `at` names before anything judges it. An order that already stands
        where only the broker moves it on is returned as it stands. Anything
        that leaves the order unsettled raises `Halt`, and `StillInDoubt` where
        a later lookup may settle it. Without `give_up` an order whose time ran
        out and that the list omits raises `TimeRanOut` in place of being given
        up, so the kill switch's pass sends its cancels before it reads back
        what the broker showed.

        An entry about the order that this process holds and the journal has
        not taken is stored first, in the order kept, so no stand-in `in_doubt`
        ever lands over the broker's own answer. One the journal still does not
        take raises a plain `Halt`.
        """
        self._one_account()
        unstored = self._shared.unstored
        if unstored.holds(name):
            unstored.settle_order(name, self._report)
        view = self._view()
        order = view.orders.get(name)
        state = None if order is None else order.state
        if state is None or state in _NOT_SENT:
            state = self.abandon(name, "its send stage ended before it was sent")
            return Settled(state, "")
        said = ""
        if state is OrderState.SENDING:
            reason = "its send stage ended with no answer journaled"
            state = self._journaled(
                name, lambda v: InDoubtEntry(name, reason, None, False, self._shared.clock.now())
            )
            said = (
                f"the order {name} is in doubt: {reason}, so it is looked up and never sent again"
            )
        if state is not OrderState.IN_DOUBT:
            return Settled(state, said)
        state, lost, copy = self._looked_up(name, keep, stage, at, give_up)
        return Settled(state, lost or said, copy)

    def _looked_up(
        self,
        name: str,
        keep: Callable[[OrderLookup], BlobRef],
        stage: str,
        at: datetime,
        give_up: bool,
    ) -> tuple[OrderState, str, BrokerState | None]:
        """Find an order in doubt in the broker's list, then look it up by the broker's id.

        A copy that matches journals the `ack`. Where `ended_entry` reads the
        copy as rejected with nothing filled, a `rejected` follows it, built from
        the same answer, so the order leaves the book in one settle. An `expired`
        is left to sync, which reads the fills the book checks it against. Each
        entry is skipped where the journal already shows it, as another writer
        may have appended it, and an entry the fold refuses halts naming the
        stored lookup. A rejected copy with a fill keeps the order in doubt, and
        so does a rejected copy whose list row shows a fill, or a state other
        than working, pending a cancel or rejected. Each outcome a later lookup
        may settle raises `StillInDoubt`, as that class lists. The copy's state
        is returned beside the order's, or `None` where no copy was read.
        """
        view = self._view()
        order = view.orders[name]
        sent = order.sent_at
        if sent is None:
            raise Halt(f"the order {name} is in doubt with no sending")
        since = sent - OVERLAP
        mapped = frozenset(
            o.broker_order_id for o in view.orders.values() if o.broker_order_id is not None
        )
        asked = self._shared.clock.now()
        try:
            found = self._called(
                "find_order", FoundOrder, lambda b: b.find_order(order.intent, since, mapped)
            )
        except (Halt, BrokerUnavailable) as failed:
            raise StillInDoubt(
                f"the order list that maps {name} could not be read: {_said(failed)}, so nothing "
                "settles it"
            ) from None
        ref, seq = self._kept(keep, OrderLookup(name, since, asked, found, None), stage, at)
        if found.whole_list is not True:
            raise StillInDoubt(
                f"the order list that maps {name} did not come whole, as {ref.key}, so nothing "
                "settles it"
            )
        rows = tuple(found.rows)
        if found.answer is Outcome.NOT_FOUND and not rows:
            after = lost_from(order.intent)
            if asked < after:
                raise StillInDoubt(
                    f"the order {name} is in no row of the broker's whole order list, as "
                    f"{ref.key}, and may still arrive until {after.isoformat()}"
                )
            if not give_up:
                raise TimeRanOut(
                    f"the order {name} is in no row of the broker's whole order list, as "
                    f"{ref.key}, and its time in force ran out. A later pass judges whether "
                    "to give it up"
                )
            reason = (
                f"the broker's whole order list, asked for at {asked.isoformat()} once its time "
                f"in force ran out, omits it, as {ref.key}"
            )
            lost: LostEntry | None = None

            def given_up(now: View) -> LostEntry | None:
                nonlocal lost
                lost = None
                if now.orders[name].state is not OrderState.IN_DOUBT:
                    # Another instance settled it while this one read, and paged where it gave
                    # the order up.
                    return None
                # Read on each view the entry is built on, since another instance can journal
                # what shows the broker had the order after this list was asked for.
                if (listed := now.listed_by(name)) is not None:
                    raise StillInDoubt(
                        f"the order {name} is in no row of the broker's whole order list, as "
                        f"{ref.key}, and {listed}, so the broker had it and it stays in doubt. "
                        "While the list omits it, the account stays halted and the owner rules on "
                        "it"
                    )
                if (answered := now.answered_by(name)) is not None:
                    raise StillInDoubt(
                        f"the order {name} is in no row of the broker's whole order list, as "
                        f"{ref.key}, and {answered}, so the broker may have it and it stays in "
                        "doubt. While the list omits it, the account stays halted and the owner "
                        "rules on it"
                    )
                self._unshown(now, name, ref)
                lost = LostEntry(name, seq, reason)
                return lost

            state = self._journaled(name, given_up)
            if lost is None:
                return state, "", None
            said = f"the order {name} is lost: {_unproved(lost, sent)}"
            # Sent here and not by a caller, so no caller can drop it. Nothing halts on an order
            # given up, so an alarm the channel refuses is tried again at each later settle.
            self._shared.unstored.alarm(GIVEN_UP(said, scope=name), self._report)
            return state, said, None
        if found.answer is not Outcome.ACCEPTED or len(rows) != 1:
            many = f"{len(rows)} rows" if rows else "no row"
            what = (
                f"the broker's order list answers {_outcome(found.answer)} with {many} for {name}"
            )
            raise self._unmatched(rows, seq, f"{what}, as {ref.key}")
        (row,) = rows
        if differs := copy_differs(order.intent, row, None, known=False):
            what = f"the broker's row for {name} differs in {', '.join(differs)}, as {ref.key}"
            raise self._unmatched(rows, seq, what)
        broker = row.broker_order_id
        listed = ref
        asked = self._shared.clock.now()
        try:
            ack = self.lookup(broker)
        except (Halt, BrokerUnavailable) as failed:
            raise StillInDoubt(
                f"the lookup of {name} by the broker's {broker} failed: {_said(failed)}, so it "
                "stays in doubt"
            ) from None
        ref, seq = self._kept(keep, OrderLookup(name, None, asked, None, ack), stage, at)
        copy = ack.order
        raw, came = _plain(lambda: ack.raw, bytes), _utc(ack.received_at)
        if ack.outcome is not Outcome.ACCEPTED or copy is None or ack.broker_order_id != broker:
            raise StillInDoubt(
                f"the lookup of {name} by the broker's {broker} answers {_outcome(ack.outcome)}"
                f"{'' if copy is not None else ' with no copy of the order'}, as {ref.key}, so it "
                "stays in doubt"
            )
        if differs := copy_differs(order.intent, copy, broker):
            what = f"the lookup of {name} by the broker's {broker} differs in {', '.join(differs)}"
            raise self._unmatched((copy,), seq, f"{what}, as {ref.key}")
        if raw is None or came is None:
            raise Halt(f"the lookup of {name} is not plain bytes at a UTC time, as {ref.key}")
        raw, cut = raw[:RAW_LIMIT], len(raw) > RAW_LIMIT
        ended = ended_entry(name, copy, raw, cut, came)
        if copy.state is BrokerState.REJECTED and not isinstance(ended, RejectedEntry):
            raise StillInDoubt(
                f"the lookup of {name} by the broker's {broker} shows it rejected with "
                f"{copy.filled} filled, as {ref.key}, so it stays in doubt. The account stays "
                "halted and the owner rules on it"
            )
        if isinstance(ended, RejectedEntry) and (
            row.filled != 0 or row.state not in _BEFORE_REJECTION
        ):
            # A fill never shrinks, an end never changes and an unmapped state may hold a fill.
            state = row.state.value if isinstance(row.state, BrokerState) else "in no state"
            raise Halt(
                f"the broker's row for {name} shows it {state} with {row.filled} filled, as "
                f"{listed.key}, and its lookup shows it rejected with nothing filled, as "
                f"{ref.key}, so it stays in doubt. The account stays halted and the owner rules "
                "on it"
            )
        entry = AckEntry(name, broker, raw, cut, came)
        try:
            state = self._journaled(name, lambda v: _unheld(v, name, entry))
            if not isinstance(ended, RejectedEntry):
                # A lookup reads no fills, so an `expired` it cannot check against them is sync's.
                return state, "", copy.state
            return self._journaled(name, lambda v: _unheld(v, name, ended)), "", copy.state
        except Outage:
            raise
        except Halt as halt:
            # A refused entry is never stored, so the fold's halt cannot name the lookup itself.
            raise Halt(f"{halt.reason}, as {ref.key}") from None

    def _kept(
        self, keep: Callable[[OrderLookup], BlobRef], found: OrderLookup, stage: str, at: datetime
    ) -> tuple[BlobRef, int]:
        """Store a broker's answer, and journal the `read` entry naming it before any judging.

        A store that does not take the answer raises `LookupUnstored`, an `Outage`
        that has paged, since the journal may still answer.
        """
        try:
            ref = keep(found)
        except LookupUnstored:
            raise
        except Outage as outage:
            raise LookupUnstored(outage.reason) from None
        self._report()
        try:
            return ref, self._named(ReadEntry(stage, at, ref, found.asked_at))
        except StoreError as error:
            what = f"the read of {ref.key} was not stored in the journal"
            raise self._outage(f"{what}: {code_of(error)}") from None

    def _named(self, read: ReadEntry) -> int:
        """Journal the `read` entry naming a stored read once, and give its number."""
        for _ in range(_NUMBERS):
            view = self._view()
            held = [n for n, entry in view.reads.items() if entry.ref == read.ref]
            if held:
                return held[0]
            try:
                _, view = self._record(view, read)
            except NumberTaken:
                continue
            return max(view.reads)
        raise Halt(f"other writers took {_NUMBERS} numbers in a row")

    def _unshown(self, view: View, name: str, listed: BlobRef) -> None:
        """Halt unless no stored read of the broker since an order's `sending` shows it.

        `listed` is the whole list that omits the order. Each file is read back
        and checked against the SHA-256 the journal names, and one that shows
        the order raises `StillInDoubt`. One that is missing, altered or no read
        of the broker raises `Unjudged`, and a store that does not answer is an
        outage, so nothing is given up on a read nobody could judge. A file that
        does not show the order is read once in a process, since its SHA-256
        pins what it holds.
        """
        shared = self._shared
        passed = shared.unshown.setdefault(name, set())
        for ref in view.broker_reads(name):
            if ref in passed:
                continue
            what = (
                f"the order {name} is in no row of the broker's whole order list, as "
                f"{listed.key}, and the stored read {ref.key}"
            )
            tries = shared.patience.tries(self._report)
            until = "until the owner rules on it"
            try:
                data = tries(lambda key=ref.key: shared.store.get(key))
            except BlobMissing:
                why, until = "the store holds nothing there", "at least until the file is back"
            except StoreError as error:
                raise self._outage(
                    f"{what} could not be read back: {code_of(error)}. The order stays in doubt"
                ) from None
            else:
                why = "its bytes are not the ones the journal names"
                if sha256_of(data) == ref.sha256:
                    try:
                        shown = shows(data, name)
                    except CodecError as error:
                        why = str(error)
                    else:
                        if not shown:
                            passed.add(ref)
                            continue
                        raise StillInDoubt(
                            f"{what} shows it, so the broker had it and it stays in doubt. While "
                            "the list omits it, the account stays halted and the owner rules on it"
                        )
            raise Unjudged(
                f"{what} could not be judged: {why}. It may show the order, so the order stays in "
                f"doubt and the account stays halted {until}"
            )

    def _journaled(self, name: str, made: Callable[[View], Record | None]) -> OrderState:
        """Journal what `settle` found of an order, and return the state it then shows."""
        return self._appended(name, made).orders[name].state

    def _appended(self, name: str, made: Callable[[View], Record | None]) -> View:
        """Journal one entry `settle` makes, on a new view each time its number goes.

        `made` gives `None` where the view already holds what it would say.
        """
        for _ in range(_NUMBERS):
            view = self._view()
            record = made(view)
            if record is None:
                return view
            try:
                _, view = self._record(view, record)
            except NumberTaken:
                continue
            except StoreError as error:
                what = f"the {kind_of(record)} of {name} was not stored in the journal"
                step = self._shared.lost_entry(record, view)
                if isinstance(record, LostEntry) and (sent := view.orders[name].sent_at):
                    # The entry may have landed all the same, and then no later settle pages it.
                    may = f"{what}, so the order may be lost: {_unproved(record, sent)}"
                    self._shared.unstored.alarm(GIVEN_UP(may, scope=name), self._report)
                raise self._outage(f"{what}: {code_of(error)}{step}") from None
            return view
        raise Halt(f"other writers took {_NUMBERS} numbers in a row")

    def _unmatched(self, rows: tuple[BrokerOrder, ...], seq: int, reason: str) -> Halt:
        """Keep each row as an order that traces to nothing, and give the halt that says why.

        A row the journal keeps already with this content is not kept twice, so a
        later decision's halt says the same. A store that does not answer is raised
        as an `Outage` that names the row's reason first, since every later write
        would meet it too.
        """
        said = [reason]
        # The view after the last row journaled, which the pull reads instead of a new one.
        after: View | None = None
        for row in rows:
            if not is_broker_id(row.broker_order_id):
                said.append(
                    "a row's broker id is one the journal refuses, so it is kept in the read alone"
                )
                continue

            def made(view: View, row: BrokerOrder = row) -> Record | None:
                held = view.unmatched_repeats("order", row.broker_order_id, row)
                return None if held is Repeat.HELD else UnmatchedOrderEntry(row, seq, _text(reason))

            try:
                after = self._appended(row.broker_order_id, made)
            except Outage as outage:
                # It paged already, and the halt still says why the row was kept. A row kept
                # before it, or this one where it landed with its answer lost, still owes its
                # pull, made first, whose own failure pages too. A new view holds the second.
                with suppress(Exception):
                    after = self._view()
                if after is not None:
                    with suppress(Outage, Halt):
                        self._shared.pull_owed(after, self._report)
                raise Outage(f"{reason}. {outage.reason}") from None
            except Halt as halt:
                said.append(halt.reason)
        # Each row kept owes a pull of the kill switch, made at once, as `outside_pull` says. A
        # lookup that journaled no row pulls nothing here, and recover, the close, the sync
        # thread and the kill switch's own worker pull whatever is still owed.
        try:
            pulled = "" if after is None else self._shared.pull_owed(after, self._report)
        except Outage as outage:
            # It paged already, and stays an outage, as each read's outage above does.
            raise Outage(f"{'. '.join(said)}. {outage.reason}") from None
        except Halt as halt:
            pulled = f". {halt.reason}"
        return Halt(". ".join(said) + pulled)

    # The day's loss

    def loss(
        self,
        deployment: str,
        run: str,
        decision_at: datetime,
        strategies: tuple[StrategyConfig, ...],
    ) -> tuple[LossReading, ...]:
        """The day's loss against each strategy's stop, with no order needed: `read_loss`.

        It first halts unless the broker trades this account. That is the
        reading's one touch of the broker, which `Account.loss` leaves out.
        Once the loss reads inside its stop, it also halts on caps an order
        could not use, the whole blob and its stress age, so a decision that
        plans no order halts on them before its plan.
        """
        self._one_account()
        shared = self._shared
        readings = read_loss(shared, self._report, (deployment, run, decision_at), strategies)
        # The loss reads the caps' loss_stop alone, so it fires on caps an order could not use.
        # Inside its stop, the decision still halts on them before its plan, as an order would.
        caps, _ = self._caps()
        _, valuation = read_measured(shared.storage, deployment, run, decision_at, self._report)
        require_current(caps, valuation, decision_at)
        return readings

    # Reads

    def positions(self) -> PositionsRead:
        return self._called("positions", PositionsRead, lambda b: b.positions())

    def open_orders(self) -> OrdersRead:
        return self._called("open_orders", OrdersRead, lambda b: b.open_orders())

    def account(self) -> CashRead:
        return self._called("account", CashRead, lambda b: b.account())

    def settings(self, account: CashRead, *, whitelist: bool = True) -> AccountSettings:
        """The account's settings beside its cash read, which #659's account check judges."""
        return self._called(
            "settings", AccountSettings, lambda b: b.settings(account, whitelist=whitelist)
        )

    def activities(self, since: datetime) -> RecordsRead:
        return self._called("activities", RecordsRead, lambda b: b.activities(since))

    def fills(self, since: datetime) -> FillsRead:
        return self._called("fills", FillsRead, lambda b: b.fills(since))

    def orders(self, since: datetime) -> OrdersRead:
        """Every order the broker lists since `since`, working or ended."""
        return self._called("orders", OrdersRead, lambda b: b.orders(since))

    def lookup(self, broker_order_id: str) -> Ack:
        return self._called("lookup", Ack, lambda b: b.lookup(broker_order_id))

    # Cancels

    @reserving
    def cancel(
        self,
        client_order_id: str,
        cause: int,
        keep: Callable[[OrderLookup], BlobRef],
        stage: str,
        at: datetime,
        *,
        cause_of: Callable[[View], int] | None = None,
        ruled_out: Callable[[View, OrderRecord], str | None] | None = None,
        repeat: bool = False,
    ) -> CancelOutcome:
        """Cancel one order the journal acknowledged, journaled before the broker is asked.

        `cause` is the number of the entry that caused the cancel. No cutoff,
        kill switch, stored halt, latch or off switch stops it, and a failure to
        settle what the account owes its journal joins what it says rather than
        stopping it. The account's lease is taken around it, renewed right
        before the broker's call, and released after the answer is journaled.

        An order already `CancelSent` sends nothing, since no cancel is sent
        again while one is pending, and a resend is #273's. `ruled_out`, where
        given, is asked on the view read under the lease with the order, and
        gives why no cancel goes out, or `None`, so two callers that each read
        the journal earlier cannot both send a cancel it rules out. The kill
        switch's pass uses it for its limit of cancels a pull sends one order.
        `cause_of`, where given, names the cause from that same view in place
        of `cause`, so the cause the rule later reads and the rule's own check
        are one step under the lease. No cancel goes out while a `row_cancel` of
        the order's broker id is pending, as none goes out while the order is
        `CancelSent`.

        An answer that is lost is looked up once by the broker's id, stored
        through `keep` as a `read` of `stage` at the decision `at` before it is
        judged. An answer that contradicts the record is journaled with its
        bytes, and then halts. Where `repeat` is set, as only the kill switch's
        pass sets it, a lookup whose copy shows the order working, with no
        cancel pending, sends the cancel again in the same call, under the same
        lease, naming that lookup's `read` as its cause, while `ruled_out`
        allows it and at most `core.KILL_SWITCH_CANCELS` in one call, and the
        outcome says when it stopped with the order still working. So the
        switch's repeat of a lost cancel never goes out on a copy that shows the
        cancel pending, nor after a restart, where the cancel's deadline pages
        instead.
        """
        self._one_account()
        joined: list[str] = []
        try:
            self._shared.settle(self._report)
        except Halt as halt:
            joined.append(halt.reason)
        try:
            joined += self._take(client_order_id, cancel=True)
            outcome = self._cancel(
                client_order_id, cause, keep, stage, at, cause_of, ruled_out, repeat
            )
        except Outage as outage:
            kept = self._let_go(paged=True)
            said = ". ".join([outage.reason, *([kept] if kept else []), *joined])
            again = Outage(said)
            again.after_call = outage.after_call
            raise again from None
        except Halt as halt:
            if joined:
                said = ". ".join([halt.reason, *joined])
                # A held lease keeps its type, so the kill switch's handler can wait on it.
                if isinstance(halt, LeaseHeld):
                    raise halt.joined(said) from None
                raise Halt(said) from None
            raise
        finally:
            self._let_go()
        if joined:
            return outcome._replace(
                said=". ".join([outcome.said, *joined]), joined=". ".join(joined)
            )
        return outcome

    def _cancel(
        self,
        name: str,
        cause: int,
        keep: Callable[[OrderLookup], BlobRef],
        stage: str,
        at: datetime,
        cause_of: Callable[[View], int] | None = None,
        ruled_out: Callable[[View, OrderRecord], str | None] | None = None,
        repeat: bool = False,
    ) -> CancelOutcome:
        for _ in range(_NUMBERS):
            view = self._view()
            order = view.orders.get(name)
            if order is None:
                raise Halt(f"the order {name} has no entry, so there is nothing to cancel")
            if order.state is OrderState.CANCEL_SENT:
                return CancelOutcome(
                    order.state, f"the order {name} has a cancel pending, which is not sent again"
                )
            if order.state not in _CANCELLABLE or order.broker_order_id is None:
                return CancelOutcome(
                    order.state, f"the order {name} is {order.state}, so nothing is cancelled"
                )
            pending = view.pending_row(order.broker_order_id)
            if pending is not None:
                return CancelOutcome(
                    order.state,
                    f"the cancel of {name}'s broker id {order.broker_order_id} at entry "
                    f"{pending.seq} is pending, so no other cancel of it goes out",
                )
            why = None if ruled_out is None else ruled_out(view, order)
            if why is not None:
                return CancelOutcome(order.state, why)
            broker = order.broker_order_id
            attempt = 1 + sum(1 for entry in order.entries if entry.kind == "cancel")
            named = cause if cause_of is None else cause_of(view)
            try:
                ack, view = self._record(view, CancelEntry(name, broker, attempt, named))
            except NumberTaken:
                continue
            except StoreError as error:
                raise self._outage(
                    f"the cancel of {name} was not stored in the journal: {code_of(error)}, so it "
                    "is not sent"
                ) from None
            except Halt as halt:
                raise Halt(
                    f"the journal refused the cancel of {name}, so it is not sent: {halt.reason}"
                ) from None
            break
        else:
            raise Halt(f"other writers took {_NUMBERS} numbers in a row")
        said: list[str] = []
        seq = ack.seq
        # One call sends at most the kill switch's limit, whatever `ruled_out` allows, so no rule
        # a caller hands in can make it loop.
        for sent in range(1, KILL_SWITCH_CANCELS + 1):
            state, told, read = self._cancel_sent(name, seq, view, keep, stage, at, repeat)
            said.append(told)
            if not repeat or read is None:
                return CancelOutcome(state, ". ".join(said))
            if sent == KILL_SWITCH_CANCELS:
                said.append(
                    f"the kill switch has sent {sent} cancels of {name} in one call, the most it "
                    "sends, and its lookup still shows the order working, so no more go out"
                )
                return CancelOutcome(state, ". ".join(said), spent=True)
            try:
                again = self._again(name, read, ruled_out)
            except Outage as outage:
                # The cancel before it went out before the store stopped answering.
                again = Outage(". ".join([*said, outage.reason]))
                again.after_call = True
                raise again from None
            except Halt as halt:
                raise Halt(". ".join([*said, halt.reason])) from None
            if isinstance(again, tuple) and isinstance(again[0], str):
                # Only the caller's rule, its limit, leaves the order working with no more to go.
                why, limited = again
                said.append(why)
                return CancelOutcome(state, ". ".join(said), spent=limited)
            seq, view = again
        raise AssertionError("unreachable")

    def _cancel_sent(
        self,
        name: str,
        seq: int,
        view: View,
        keep: Callable[[OrderLookup], BlobRef],
        stage: str,
        at: datetime,
        repeat: bool,
    ) -> tuple[OrderState, str, int | None]:
        """Ask the broker to cancel under the `cancel` entry `seq`, and journal what it answers.

        It gives the state the answer leaves, what a person reads, and, where
        `repeat` is set, the answer was lost and the lookup's stored copy shows
        the order working with no cancel pending, the number of that lookup's
        `read`.
        """
        shared = self._shared
        order = view.orders[name]
        broker = str(order.broker_order_id)
        try:
            went = shared.clock.now()
        except Exception:
            went = view.sent_or_cancel_at or order.sent_at or datetime.now(UTC)
        try:
            # The check right before the broker's call, as a submit's: the lease still carries
            # this path's own tag.
            self._renew(shared.patience.tries(self._report))
        except Halt as halt:
            reason = f"it was not sent: {halt.reason}"
            entry = CancelAnswerEntry(name, seq, _text(reason), None, False, went)
            state, added = shared.unstored.put(name, entry, went, "not sent", self._report, seq)
            stopped = f"the cancel of {name} was not sent, and it stays {state}: {halt.reason}"
            if isinstance(halt, Outage):
                raise Outage(f"{stopped}{added}") from None
            raise Halt(f"{stopped}{added}") from None
        found, error = self._asked_to_cancel(broker)
        try:
            came = shared.clock.now()
        except Exception:
            # The answer is the one thing that cannot be had again, so no clock can lose it.
            came = went
        judged = cancel_entry(name, order, seq, found, error, came)
        sent = f"cancelled under the broker's {_shown(broker)}"
        state, added = shared.unstored.put(name, judged.record, came, sent, self._report, seq)
        if judged.halt is not None:
            raise Halt(f"{judged.halt}{added}")
        said = judged.said
        read: int | None = None
        if judged.lost and state is OrderState.CANCEL_SENT:
            try:
                state, looked, read = self._lookup(name, keep, stage, at)
            except Outage as outage:
                # The cancel went out before the store stopped answering.
                outage.after_call = True
                raise
            if read is not None and not repeat:
                looked, read = f"{looked}, and it is not sent again", None
            said = f"{said}. {looked}"
        return state, f"{said}{added}", read

    def _again(
        self, name: str, read: int, ruled_out: Callable[[View, OrderRecord], str | None] | None
    ) -> tuple[int, View] | tuple[str, bool]:
        """Journal the repeat of a lost cancel whose lookup, the `read` numbered `read`, shows the
        order working, and give its number and view, or say why none goes out and whether the
        caller's rule was what stopped it.

        It is asked on a view read under the lease the cancel still holds, so the
        limit `ruled_out` keeps is the journal's, and the fold takes the repeat
        only from that lookup. Its checks that the order is still `CancelSent` and
        that no `row_cancel` of its broker id is pending guard what the lease
        already keeps out, and the fold refuses both too.
        """
        for _ in range(_NUMBERS):
            view = self._view()
            order = view.orders[name]
            broker = order.broker_order_id
            if order.state is not OrderState.CANCEL_SENT or broker is None:
                return f"the order {name} is {order.state}, so its cancel is not sent again", False
            if (pending := view.pending_row(broker)) is not None:
                return (
                    f"the cancel of {name}'s broker id {broker} at entry {pending.seq} is "
                    "pending, so its cancel is not sent again"
                ), False
            why = None if ruled_out is None else ruled_out(view, order)
            if why is not None:
                return why, True
            attempt = 1 + sum(1 for entry in order.entries if entry.kind == "cancel")
            try:
                ack, view = self._record(view, CancelEntry(name, broker, attempt, read))
            except NumberTaken:
                continue
            except StoreError as error:
                raise self._outage(
                    f"the repeat of the cancel of {name} was not stored in the journal: "
                    f"{code_of(error)}, so it is not sent"
                ) from None
            except Halt as halt:
                raise Halt(
                    f"the journal refused the repeat of the cancel of {name}, so it is not sent: "
                    f"{halt.reason}"
                ) from None
            return ack.seq, view
        raise Halt(f"other writers took {_NUMBERS} numbers in a row")

    def ended_lookup(
        self,
        name: str,
        broker: str,
        keep: Callable[[OrderLookup], BlobRef],
        stage: str,
        at: datetime,
    ) -> tuple[Ack, BlobRef]:
        """Look up by the broker's id an order the broker no longer lists, and store the answer.

        The answer is stored through `keep` as it came, and a `read` entry of
        `stage` at the decision `at` names it, before the sync judges it, so it
        is returned with the stored file. A lookup that fails halts naming the
        order, and stores nothing. A store or journal that stops answering
        raises its `Outage` unchanged.
        """
        self._one_account()
        asked = self._shared.clock.now()
        try:
            ack = self.lookup(broker)
        except (Halt, BrokerUnavailable) as failed:
            raise Halt(
                f"the lookup of {name} by the broker's {_shown(broker)} failed: {_said(failed)}, "
                "so nothing settles it"
            ) from None
        ref, _ = self._kept(keep, OrderLookup(name, None, asked, None, ack), stage, at)
        return ack, ref

    @reserving
    def cancel_lookup(
        self, name: str, keep: Callable[[OrderLookup], BlobRef], stage: str, at: datetime
    ) -> tuple[OrderState, str]:
        """Look up an order whose cancel is unsettled by the broker's id, and journal what settles.

        An answer that halts journals its `cancel_answer` once. A rerun after a
        kill, or a second instance, that gets the same answer at the same time
        finds it held and journals nothing more.

        The answer is stored through `keep` as it came, and a `read` entry names
        it, before it is judged by the same rule as a cancel's own answer. An
        answer that settles nothing journals nothing, so the order stays
        `CancelSent` at its worst case, and the cancel is never sent again. The
        sync and the kill switch's pass call it for a `CancelSent` order the
        broker no longer lists, and a cancel for one whose answer was lost.
        """
        state, said, working = self._lookup(name, keep, stage, at)
        return state, said if working is None else f"{said}, and it is not sent again"

    def _lookup(
        self, name: str, keep: Callable[[OrderLookup], BlobRef], stage: str, at: datetime
    ) -> tuple[OrderState, str, int | None]:
        """`cancel_lookup`, giving as well the number of the lookup's `read` where its copy shows
        the order working with no cancel pending, so the kill switch may repeat the cancel."""
        self._one_account()
        view = self._view()
        order = view.orders[name]
        if order.state is not OrderState.CANCEL_SENT or order.broker_order_id is None:
            return order.state, "", None
        broker = order.broker_order_id
        cancel = [entry.seq for entry in order.entries if entry.kind == "cancel"][-1]
        asked = self._shared.clock.now()
        try:
            ack = self.lookup(broker)
        except (Halt, BrokerUnavailable) as failed:
            return (
                order.state,
                (
                    f"the lookup of {name} by the broker's {_shown(broker)} failed: "
                    f"{_said(failed)}, so its cancel stays unsettled and is not sent again"
                ),
                None,
            )
        ref, read = self._kept(keep, OrderLookup(name, None, asked, None, ack), stage, at)
        judged = cancel_entry(name, order, cancel, ack, None, asked, lookup=True)
        if judged.halt is not None:
            record = judged.record
            self._journaled(
                name, lambda v: None if self._answered(v, name, cancel, record, ref) else record
            )
            raise Halt(f"{judged.halt}. The broker's answer is stored at {ref.key}")
        if not judged.lost and _working(ack):
            # The copy shows the order working and no cancel pending, so the cancel may go again.
            return order.state, f"{judged.said}, as {ref.key}", read
        if judged.lost or isinstance(judged.record, CancelAnswerEntry):
            return order.state, f"{judged.said}, as {ref.key}, and it is not sent again", None

        def made(v: View) -> Record | None:
            now = v.orders[name]
            return judged.record if now.state is OrderState.CANCEL_SENT else None

        return self._journaled(name, made), f"{judged.said}, as {ref.key}", None

    def _answered(self, view: View, name: str, cancel: int, record: Record, ref: BlobRef) -> bool:
        """Whether the order already holds `record` among the entries after its cancel `cancel`.

        A rerun or a second instance whose lookup got the same bytes at the same
        time comes to the same entry, so finding it held means it landed already.
        A read the journal does not answer is an outage that names the order and
        `ref`, where the broker's answer is stored, and journals nothing.
        """
        journal, tries = self._shared.journal, self._shared.patience.tries(self._report)
        for entry in view.orders[name].entries:
            if entry.kind != kind_of(record) or entry.seq <= cancel:
                continue
            try:
                held = tries(lambda s=entry.seq: record_of(next(journal.read(after=s - 1))))
            except StoreError as error:
                raise self._outage(
                    f"the {kind_of(record)} of {name} could not be checked against the journal: "
                    f"{code_of(error)}. The broker's answer is stored at {ref.key}"
                ) from None
            if held == record:
                return True
        return False

    @reserving
    def cancel_row(
        self,
        row: BrokerOrder,
        read: int,
        in_doubt: str | None,
        keep: Callable[[OrderLookup], BlobRef],
        stage: str,
        at: datetime,
        *,
        ruled_out: Callable[[View], str | None],
        cause_of: Callable[[View], int],
        where: Where,
    ) -> RowOutcome:
        """Cancel by the broker's id alone a row no cancel by client order id can reach.

        Only the kill switch's pass calls it, for a row the journal does not
        hold, a row of an order it holds ended or `Lost`, and, where `in_doubt`
        names it, a row of an order a lookup left in doubt. `read` is the number
        of the `read` entry whose list held the row.

        The `row_cancel` is journaled before the broker is asked, under the
        account's lease, renewed right before the broker's call, as a cancel's
        is. On the view read under the lease, `ruled_out` gives why no cancel goes
        out, such as one of this pull already sent, or `None`, and `cause_of`
        names the cause, so the rule and the cause are one step under the lease.
        `where` names the run a takeover of the lease files its list under, since
        the row is no order a decision planned. A row the journal has since
        mapped to an order a cancel by client order id reaches, or an order no
        longer in doubt, sends nothing either.

        The answer is journaled as a `row_cancel_answer`, which moves no order.
        One that is lost is looked up once by the broker's id, stored through
        `keep` as a `read` of `stage` at the decision `at` before it is judged.
        Where the journal does not take the answer, it is kept in `Unstored` and
        tried again before the next send, and the call halts naming it.
        """
        self._one_account()
        broker = row.broker_order_id
        joined: list[str] = []
        try:
            self._shared.settle(self._report)
        except Halt as halt:
            joined.append(halt.reason)
        try:
            joined += self._take(f"the broker's {_shown(broker)}", cancel=True, where=where)
            outcome = self._cancel_row(row, read, in_doubt, keep, stage, at, ruled_out, cause_of)
        except Outage as outage:
            kept = self._let_go(paged=True)
            said = ". ".join([outage.reason, *([kept] if kept else []), *joined])
            again = Outage(said)
            again.after_call = outage.after_call
            raise again from None
        except Halt as halt:
            if joined:
                said = ". ".join([halt.reason, *joined])
                if isinstance(halt, LeaseHeld):
                    raise halt.joined(said) from None
                raise Halt(said) from None
            raise
        finally:
            self._let_go()
        if joined:
            return outcome._replace(
                said=". ".join([s for s in (outcome.said, *joined) if s]), joined=". ".join(joined)
            )
        return outcome

    def _cancel_row(
        self,
        row: BrokerOrder,
        read: int,
        in_doubt: str | None,
        keep: Callable[[OrderLookup], BlobRef],
        stage: str,
        at: datetime,
        ruled_out: Callable[[View], str | None],
        cause_of: Callable[[View], int],
    ) -> RowOutcome:
        shared, broker = self._shared, row.broker_order_id
        what = f"the cancel of the broker's {_shown(broker)} by its id"
        for _ in range(_NUMBERS):
            view = self._view()
            held = view.acknowledged(broker)
            if held is not None and held.state in ENDED and held.entries[-1].seq > read:
                # It ended after the read listed its row, such as by the pass's own cancel.
                return RowOutcome(False, False, "")
            if held is not None and held.state not in ENDED:
                return RowOutcome(
                    False,
                    False,
                    f"the broker's {_shown(broker)} is {held.intent.client_order_id}, which the "
                    f"journal holds {held.state}, so no cancel by its id goes out",
                )
            if in_doubt is not None:
                order = view.orders.get(in_doubt)
                if order is None or order.state is not OrderState.IN_DOUBT:
                    shows = "no entry" if order is None else f"{order.state}"
                    return RowOutcome(
                        False,
                        False,
                        f"the order {in_doubt} is {shows}, so no cancel by the broker's "
                        f"{_shown(broker)} goes out",
                    )
            if (pending := view.pending_row(broker)) is not None:
                # No cancel of an id is sent while one is pending, as none is while an order is
                # `CancelSent`, so one whose answer was lost pages at its deadline.
                return RowOutcome(
                    False,
                    False,
                    f"the cancel of the broker's {_shown(broker)} by its id at entry "
                    f"{pending.seq} is pending, so it is not sent again",
                )
            why = ruled_out(view)
            if why is not None:
                return RowOutcome(False, False, why)
            attempt = 1 + sum(
                1 for one in view.row_cancels.values() if one.entry.broker_order_id == broker
            )
            entry = RowCancelEntry(broker, in_doubt, read, attempt, cause_of(view))
            try:
                ack, view = self._record(view, entry)
            except NumberTaken:
                continue
            except StoreError as error:
                raise self._outage(
                    f"{what} was not stored in the journal: {code_of(error)}, so it is not sent"
                ) from None
            except Halt as halt:
                raise Halt(
                    f"the journal refused {what}, so it is not sent: {halt.reason}"
                ) from None
            break
        else:
            raise Halt(f"other writers took {_NUMBERS} numbers in a row")
        seq = ack.seq
        try:
            went = shared.clock.now()
        except Exception:
            went = view.sent_or_cancel_at or datetime.now(UTC)
        try:
            self._renew(shared.patience.tries(self._report))
        except Halt as halt:
            reason = _text(f"it was not sent: {halt.reason}")
            unsent = RowCancelAnswerEntry(seq, "open", reason, None, False, went)
            added = shared.unstored.put_row(seq, unsent, self._report, broker)
            stopped = f"{what} was not sent: {halt.reason}{added}"
            if isinstance(halt, Outage):
                raise Outage(stopped) from None
            raise Halt(stopped) from None
        found, error = self._asked_to_cancel(broker)
        try:
            came = shared.clock.now()
        except Exception:
            came = went
        record, said, lost = row_answer(broker, seq, found, error, came)
        # Kept before the first try, so a journal that does not take it loses no answer.
        said = f"{said}{shared.unstored.put_row(seq, record, self._report, broker)}"
        if lost:
            row_cancel = self._view().row_cancels[seq]
            try:
                settled, looked = self.row_lookup(row_cancel, keep, stage, at)
            except Outage as outage:
                outage.after_call = True
                raise
            return RowOutcome(True, settled, f"{said}. {looked}")
        return RowOutcome(True, record.outcome == "settled", said)

    @reserving
    def row_lookup(
        self, row: RowCancel, keep: Callable[[OrderLookup], BlobRef], stage: str, at: datetime
    ) -> tuple[bool, str]:
        """Look up by the broker's id a row whose cancel by that id is unsettled.

        The answer is stored through `keep` as it came, and a `read` entry names
        it, before it is judged by `row_answer`'s rule. Only an answer that shows
        the order ended journals a `row_cancel_answer`, so an answer that settles
        nothing leaves the cancel unsettled and journals nothing, as a cancel's
        lookup does. It says whether the cancel is settled, and what a person
        reads.
        """
        self._one_account()
        broker = row.entry.broker_order_id
        if row.seq in self._view().rows_settled:
            return True, ""
        asked = self._shared.clock.now()
        try:
            ack = self.lookup(broker)
        except (Halt, BrokerUnavailable) as failed:
            return False, (
                f"the lookup of the broker's {_shown(broker)} failed: {_said(failed)}, so its "
                "cancel stays unsettled and is not sent again"
            )
        name = row.entry.client_order_id or ""
        ref, _ = self._kept(keep, OrderLookup(name, None, asked, None, ack), stage, at)
        record, said, _ = row_answer(broker, row.seq, ack, None, asked, lookup=True)
        if record.outcome != "settled":
            return False, f"{said}, as {ref.key}, and it is not sent again"
        added = self._shared.unstored.put_row(row.seq, record, self._report, broker)
        return True, f"{said}, as {ref.key}{added}"

    def _asked_to_cancel(self, broker: str) -> tuple[object, str | None]:
        """Ask the broker to cancel its order `broker`: the one call of a broker's cancel.

        It gives the answer, or `None` with why there is none.
        """
        # What the budget held back is read from this call alone, whatever the broker.
        forget()
        try:
            return self._called("cancel", Ack, lambda b: b.cancel(broker)), None
        except (Halt, BrokerUnavailable) as failed:
            return None, _said(failed)

    def _called[R](self, name: str, kind: type[R], call: Callable[[Broker], R]) -> R:
        self._one_account()
        refused: BaseException
        try:
            found = call(self._broker)
        except Halt as halt:
            refused = Halt(_reason(halt))
        except BaseException as error:
            refused = BrokerUnavailable(name, error)
        else:
            self._report()
            # The type alone is read, since an answer of another kind may say anything.
            if type(found) is kind:
                return found
            refused = BrokerUnavailable(name, type(found))
        # Raised outside the handler, so no broker's error is in its context.
        self._report()
        raise refused

    # A dead runner's send stage

    @reserving
    def take_over[R](
        self,
        at: datetime,
        keep: Callable[[OrderLookup], BlobRef],
        stage: str,
        end: Callable[[TakenOver], R],
    ) -> R:
        """Settle what the decision at `at` planned, whose runner is gone, sending no order.

        That is each `close` of the decision and its own plan, where the journal holds either.

        It does four things a cancel does, under one hold of the account's lease.

        1. It settles what the account owes its journal first.
        2. It takes the lease as a cancel does, so an absent lease, or a
           takeover of the lease that fails while the lease is this handler's,
           joins what it says and stops nothing. A lease another handler holds
           raises `LeaseHeld`, storing nothing, for the caller to wait on.
        3. It journals each cancel and checks the order's state first.
        4. It renews the lease right before each step that calls the broker.

        Under the lease it journals each planned order with no `sending` entry
        `Abandoned`, then settles each order in doubt by lookup with `settle`,
        then each order left `CancelSent` with `cancel_lookup`, and then cancels
        each accepted leg whose partner was not accepted, as `unhedged_legs` reads
        them, whatever the kill switch reads. An accepted leg of a close is left
        working, since each of its legs stands alone. It cancels nothing once the send of a
        decision later than `at` has journaled its read of the account, since that
        plan may count on the leg, and it sends no cancel of an order that has had
        `core.KILL_SWITCH_CANCELS` of them. Both are asked of the view that numbers
        the cancel's entry, so a later read journaled first stops the cancel, and a
        send whose read comes after the cancel halts on it. Abandons touch no
        broker, so they come first. No lookup starts once the lease has been held for
        `LOOKUPS_FOR` seconds, and the one it skips is named. A step that fails
        joins what it says and stops no later step, but a store that stops
        answering stops every later one, since it paged and a cancel it cannot
        journal is never sent. Then `end` is handed what the takeover did,
        while this handler still holds the lease, so whatever it stores lands
        before another handler can act. The lease is released after `end`
        returns or raises. `keep` stores each lookup as a `read` of `stage` at
        `at`. A plan of no order takes no lease. A store that does not answer
        before the lease is taken raises its `Outage`, which paged, and `end`
        is not called.
        """
        self._one_account()
        said: list[str] = []
        try:
            self._shared.settle(self._report)
        except Outage:
            # It paged, and the journal a takeover writes first is what stopped answering.
            raise
        except Halt as halt:
            said.append(halt.reason)
        # A journal that cannot be read raises, so nothing is taken over and nothing is stored.
        view = self._view()
        plan = view.orders_at(at)
        if not plan:
            return end(TakenOver(tuple(said), view, (), ()))
        closing = view.close_orders(at)
        try:
            said += self._take(plan[0].client_order_id, cancel=True)
        except LeaseHeld:
            # Nothing was taken, so nothing is let go.
            raise
        except Outage as outage:
            kept = self._let_go(paged=True)
            raise Outage(". ".join([outage.reason, *([kept] if kept else []), *said])) from None
        except Halt as halt:
            self._let_go()
            raise Halt(". ".join([halt.reason, *said])) from None
        try:
            took = self._took_over(at, plan, closing, keep, stage, said)
            return end(took)
        finally:
            self._let_go()

    def _took_over(
        self,
        at: datetime,
        plan: tuple[OrderIntent, ...],
        closing: tuple[OrderIntent, ...],
        keep: Callable[[OrderLookup], BlobRef],
        stage: str,
        said: list[str],
    ) -> TakenOver:
        """The steps `take_over` runs under the lease, each failure joined to `said`."""
        names = [order.client_order_id for order in plan]
        began = self._shared.clock.monotonic()
        tries = self._shared.patience.tries(self._report)

        chosen: list[str] = []

        def down(reason: str, tried: tuple[str, ...] = ()) -> TakenOver:
            said.append(reason)
            return TakenOver(tuple(said), None, tried, plan, tuple(chosen), closing)

        try:
            view = self._view()
        except Halt as halt:
            return down(halt.reason)
        for name in names:
            order = view.orders.get(name)
            if order is not None and order.state not in _NOT_SENT:
                continue
            try:
                self.abandon(name, "its send stage's runner is gone, so it is never sent")
            except Outage as outage:
                return down(outage.reason)
            except Halt as halt:
                said.append(halt.reason)
        steps: list[tuple[str, Callable[[str], str]]] = []
        try:
            view = self._view()
        except Halt as halt:
            return down(halt.reason)
        for name in names:
            order = view.orders.get(name)
            state = None if order is None else order.state
            if state in _LATE:
                steps.append((name, lambda n: self.settle(n, keep, stage, at).said))
        for name in names:
            order = view.orders.get(name)
            if order is not None and order.state is OrderState.CANCEL_SENT:
                steps.append((name, lambda n: self.cancel_lookup(n, keep, stage, at)[1]))
        for name, step in steps:
            held = self._shared.clock.monotonic() - began
            if held >= LOOKUPS_FOR:
                said.append(
                    f"the order {name} was not looked up, since the takeover had held the "
                    f"account's lease for {held:.0f} seconds, and its lookups stop at "
                    f"{LOOKUPS_FOR:.0f}"
                )
                continue
            try:
                # The check right before the step's broker calls: the lease still carries this
                # path's own tag.
                self._renew(tries)
            except Outage as outage:
                return down(outage.reason)
            except Halt as halt:
                said.append(f"the order {name} was not looked up: {halt.reason}")
                continue
            try:
                told = step(name)
            except Outage as outage:
                return down(outage.reason)
            except Halt as halt:
                said.append(halt.reason)
            except Exception as error:
                said.append(f"the lookup of {name} raised {error_name(error)}")
            else:
                if told:
                    said.append(told)
        try:
            view = self._view()
        except Halt as halt:
            return down(halt.reason)
        tried: list[str] = []
        # A close's legs are no pair, so one left alone is no reason to cancel it.
        for name, cause in unhedged_legs(view, view.decision_orders(at)):
            chosen.append(name)
            try:
                outcome = self._cancel(
                    name, cause, keep, stage, at, ruled_out=lambda v, o: _not_taken_over(v, o, at)
                )
            except Outage as outage:
                return down(outage.reason, (*tried, *([name] if outage.after_call else [])))
            except Halt as halt:
                # Some halts come after the broker's call, so the cancel may have reached it.
                said.append(halt.reason)
                tried.append(name)
                continue
            except Exception as error:
                said.append(f"the cancel of {name} raised {error_name(error)}")
                tried.append(name)
                continue
            said.append(outcome.said)
            if outcome.state is OrderState.CANCEL_SENT:
                tried.append(name)
        try:
            view = self._view()
        except Halt as halt:
            return down(halt.reason, tuple(tried))
        return TakenOver(tuple(said), view, tuple(tried), plan, tuple(chosen), closing)

    # The account's lease

    def _take(self, name: str, cancel: bool = False, where: Where | None = None) -> list[str]:
        """Take the account's lease for one order, and journal its takeover where one is owed.

        The journal is read before the lease, so a first use is told from a lost
        lease without racing another first use. A lease another handler holds
        ends the order with nothing journaled, and a failed takeover halts.

        A cancel's take, under `cancel`, still goes where the lease is absent: the
        absent lease's halt is stored first, and the lease is created with its
        takeover owed. A takeover that fails while the lease is still this
        handler's stops no cancel either. It returns what each of those says,
        which the cancel joins to its own words. `where` names the run a takeover
        files its list under, where `name` is no order a decision planned, as a
        cancel by the broker's id names none.
        """
        shared = self._shared
        tries = shared.patience.tries(self._report)
        view = self._view(tries=tries)
        holder = replace(shared.holder, handler=f"{shared.holder.handler}-{secrets.token_hex(8)}")
        said: list[str] = []

        def absent() -> Halt:
            halt = self._absent(view, tries)
            said.append(halt.reason)
            return halt

        try:
            taken = shared.lease.take(
                holder, tries, view.sent_or_cancel_at is not None, absent, create_owed=cancel
            )
        except StoreError as error:
            raise self._outage(
                f"the account's lease could not be read or taken: {code_of(error)}. Whether a "
                "take landed is unknown, so this handler does not act, and a take that landed "
                "expires into a takeover"
            ) from None
        self._lease = taken.held
        if taken.took is not None:
            try:
                self._takeover(name, taken, where)
            except Halt as halt:
                # A cancel goes on under a takeover that failed while the lease is still this
                # handler's, its stored list's outage included, which the takeover's own page
                # names, and the takeover stays owed. One whose rewrite found another handler's
                # dropped the lease, and halts. The renewal before the broker's call still stops
                # a cancel whose lease is gone.
                if not cancel or self._lease is None:
                    raise
                said.append(halt.reason)
        return said

    @reserving
    def _takeover(self, name: str, taken: Taken, where: Where | None = None) -> None:
        """Store the broker's order list and journal the takeover, before this handler acts.

        Any step that fails halts new orders, and the lease keeps the takeover
        owed, or expires into one, so the next take journals it. The one exception
        is the rewrite that clears `owed` finding the lease gone: the entry stands
        journaled, and the next take halts on the lease as absent where the
        journal holds a `sending`, and otherwise starts it anew.
        """
        shared, took = self._shared, taken.took
        assert took is not None and taken.tag is not None
        view = self._view()
        where = where or self._planned(view, name).where
        unsettled = [o for o in view.live.values() if o.state in _LATE and o.sent_at is not None]
        asked = shared.clock.now()
        since = min((o.sent_at for o in unsettled if o.sent_at is not None), default=asked)
        since -= OVERLAP
        try:
            read = self._called("orders", OrdersRead, lambda b: b.orders(since))
        except (Halt, BrokerUnavailable) as failed:
            raise self._failed("the broker's order list could not be read", _said(failed)) from None
        count, mine = taken.held.lease.count, taken.held.lease
        assert mine.handler is not None
        stored = TakeoverRead(
            FORMAT, shared.account, mine.handler, mine.release, count, since, asked, read
        )
        # Stored before it is judged, a list that did not come whole too, since the broker's
        # answer cannot be had again.
        ref = self._stored_list(where, stored)
        if read.whole is not True:
            short = f"the broker's order list did not come whole, as {ref.key}"
            # Named, since a row it holds keeps an order in doubt from being given up.
            try:
                self._named(ReadEntry(UNJUDGED_STAGE, where.decision_at, ref, asked))
            except StoreError as error:
                what = f"{short}, and its read was not journaled"
                raise self._failed(what, code_of(error), down=True) from None
            except Outage as outage:
                raise Outage(
                    f"the takeover of the account's lease failed: {short}, and its read was not "
                    "journaled. No new order goes out until a takeover stores the list and "
                    f"journals its entry. {outage.reason}"
                ) from None
            except Halt as halt:
                raise self._failed(
                    f"{short}, and its read was not journaled", halt.reason
                ) from None
            raise self._failed(short, "")
        listed = {row.client_order_id for row in read.orders}
        owed_from, expired = taken.held.lease.owed_from, taken.held.lease.owed_expired
        for _ in range(_STARTS_OVER + 1):
            late = tuple(
                sorted(
                    order.intent.client_order_id
                    for order in view.live.values()
                    if order.state in _LATE and order.intent.client_order_id not in listed
                )
            )
            entry = TakeoverEntry(taken.tag, count, owed_from, expired, since, ref, late)
            try:
                _, view = self._record(view, entry)
                break
            except NumberTaken:
                view = self._view()
            except StoreError as error:
                what = f"the takeover of the list at {ref.key} was not journaled"
                raise self._failed(what, code_of(error), down=True) from None
            except Outage as outage:
                # It paged, and a second page would name the same outage.
                raise Outage(
                    f"the takeover of the account's lease failed: the takeover of the list at "
                    f"{ref.key} was not journaled. No new order goes out until a takeover stores "
                    f"the list and journals its entry. {outage.reason}"
                ) from None
            except Halt as halt:
                what = f"the journal refused the takeover of the list at {ref.key}"
                raise self._failed(what, halt.reason) from None
        else:
            what = f"the takeover of the list at {ref.key} lost its number {_STARTS_OVER + 1} times"
            raise self._failed(what, "")
        late_said = f", and finds {', '.join(late)} late" if late else ""
        if owed_from is None and took.count == 0:
            whose = "a lease that was absent, which a cancel created again"
        elif owed_from is None:
            whose = "a lease a person cleared"
        else:
            run = f" of the run {took.run}" if took.handler == owed_from and took.run else ""
            ran_out = f", whose lease ran out at {expired.isoformat()}" if expired else ""
            whose = f"{owed_from}{run}{ran_out}"
        if took.handler is not None and took.handler != owed_from:
            # A taker that held the lease last with the takeover still owed: one whose takeover
            # failed, or whose entry stands journaled but whose rewrite clearing `owed` did not.
            whose = (
                f"{whose}, after {took.handler}, which held it last with the takeover still owed"
            )
        # The alarm goes before the rewrite that clears `owed`, so a journaled takeover alarms
        # even where that rewrite fails.
        shared.alarm(
            LEASE_TAKEN(
                f"the account's lease was taken over from {whose}, and the broker's order list "
                f"is stored at {ref.key}{late_said}",
                scope=ref.key,
                # A late order may be working at the broker, so a person looks it up there.
                clears=Clears.BY_MODE if late else None,
            )
        )
        held = self._lease
        assert held is not None
        try:
            self._lease = shared.lease.settled(held, shared.patience.tries(self._report))
        except LeaseLost as lost:
            if lost.unanswered:
                raise self._outage(lost.reason) from None
            if lost.gone:
                # The entry stands journaled, so the takeover is owed no more. The next take halts
                # on the lease as absent where the journal holds a sending, and otherwise starts it
                # anew. Nothing is left to release, so this is the one page.
                self._lease = None
                raise Halt(f"{lost.reason}{shared.alarm(LEASE_REWRITE(lost.reason))}") from None
            # `settled` reads back a write whose answer was lost, so a refusal here is another
            # handler's rewrite. A release on this handler's tag is sure to be refused, so this
            # halt is the one page, and it says the entry stands rather than the takeover failed.
            self._lease = None
            reason = (
                "the account's lease now carries another handler's rewrite, so this handler's "
                "rewrite after its takeover, which marks the takeover done, did not stand. This "
                "handler's takeover entry stands journaled. A handler took the lease over after "
                "this handler's ran out, and it journals a takeover of its own before it acts, if "
                "it has not already. This send halts, and the next order's take reads the lease "
                "again"
            )
            raise Halt(f"{reason}{shared.alarm(LEASE_REWRITE(reason))}") from None

    def _stored_list(self, where: Where, read: TakeoverRead) -> BlobRef:
        """Store a takeover's list create-only, at the first key its time leaves free.

        A backtest's clock reads one time for a whole decision, so a takeover tried
        again in that decision finds its earlier list there, and stores a later one.
        """
        shared, data = self._shared, encode(read)
        sha, tries = sha256_of(data), shared.patience.tries(self._report)
        for attempt in range(1, _LISTS + 1):
            key = takeover_key(where.deployment, where.run, read.asked_at, attempt)
            try:
                tries(lambda k=key: shared.store.create(k, data, sha))
            except KeyExists:
                try:
                    stands = tries(lambda k=key: shared.store.head(k)).ref.sha256
                except StoreError as error:
                    raise self._failed(
                        f"{key} could not be read", code_of(error), down=True
                    ) from None
                if stands == sha:
                    return BlobRef(key, sha)
                continue
            except StoreError as error:
                raise self._failed(
                    f"the order list was not stored at {key}", code_of(error), down=True
                ) from None
            return BlobRef(key, sha)
        raise self._failed(f"{_LISTS} keys of the takeover's list at its time are each taken", "")

    def _failed(self, what: str, why: str, down: bool = False) -> Halt:
        """A takeover that failed: new orders halt, and the lease owes it or expires into one.

        A store that refused or did not answer is an `Outage`, which pages once
        with the owner's step. A send then tries only the release of the lease. A
        cancel goes on, so it also tries its own entry, which pages again where
        the store still refuses it.
        """
        reason = (
            f"the takeover of the account's lease failed: {what}{': ' if why else ''}{why}. No new "
            "order goes out until a takeover stores the list and journals its entry"
        )
        if down:
            return self._shared.outage(reason)
        return Halt(f"{reason}{self._shared.alarm(TAKEOVER_FAILED(reason))}")

    def _absent(self, view: View, tries: Tries) -> Halt:
        """Raise the absent lease's one halt, at a key two finders of one journal share."""
        shared = self._shared
        sent = view.sent_or_cancel_at
        assert sent is not None
        key = account_halt_key(shared.account, "execution", "lease_absent", sent, view.through.seq)
        lost = (
            f"the account's lease is absent at {shared.lease.key}, and the journal holds a sending "
            f"or a cancel through entry {view.through.seq}, so the lease was lost"
        )
        reason = f"{lost}. New orders halt, and the halt stands at {key} until a person releases it"
        held = AbsentHalt(
            FORMAT, shared.account, view.through.seq, sent, shared.storage.halt_record(Halt(reason))
        )
        data = encode(held)
        try:
            tries(lambda: shared.store.create(key, data, sha256_of(data)))
        except KeyExists:
            pass
        except StoreError as error:
            # A store that did not take the halt is an outage, paged once with the owner's step.
            # No halt stands yet, so the page says what the next order does rather than a release.
            return shared.outage(
                f"{lost}. Its halt was not stored at {key}: {code_of(error)}. No halt stands yet, "
                "so each new order halts on the absent lease and tries to store the halt again"
            )
        return Halt(f"{reason}{shared.alarm(LEASE_ABSENT(reason))}")

    def _renew(self, tries: Tries) -> None:
        held = self._lease
        if held is None:
            raise Halt("no order goes out without the account's lease")
        try:
            self._lease = self._shared.lease.renew(held, tries)
        except LeaseLost as lost:
            if lost.unanswered:
                raise self._outage(lost.reason) from None
            raise

    def _let_go(self, paged: bool = False) -> str:
        """Release the lease this send holds, paging a release that did not land.

        Where the send is raising an `Outage`, which paged, the release is still
        tried, since the lease is its own key and a store that refused only another
        frees the lease at once. A release the store does not answer follows an
        outage that already paged, so it sends no second page and gives the words
        the halt adds.
        """
        held, self._lease = self._lease, None
        if held is None:
            return ""
        refused = self._shared.lease.release(held, self._shared.patience.tries(self._report))
        if refused is None:
            return ""
        # The lease keeps this handler's tag where nothing else wrote it, and this process's next
        # take takes it on that tag. Any other process halts on it as held at least until it
        # expires and the margin passes, so the cause is paged here, or after an outage that paged,
        # said in its halt. An exception that cut short the answer to this handler's own last
        # rewrite leaves that write unknown here, so the page can then name it as another
        # handler's.
        ends = held.lease.expires
        reason = refused.reason
        if ends is not None and not refused.gone:
            # A write of this handler's own that landed unanswered moved the expiry further on.
            reason = f"{reason}. It expires no earlier than {ends.isoformat()}"
        if refused.unanswered:
            # The release may have landed with its answer lost, so nothing here promises an alarm
            # that a free lease would never send.
            # A write of this handler's own whose answer was lost, as a renewal's, may have moved
            # the expiry on, so the time is a lower bound.
            until = f" at least until {(ends + MARGIN).isoformat()}" if ends is not None else ""
            reason = (
                f"{reason}. Whether it landed is unknown. Any take that finds the lease free takes "
                "it at once, and so does this process's next take where the lease still stands at "
                f"the tag this process kept. Any other take meets it as held{until}, then takes it "
                "over with an alarm"
            )
        if refused.unanswered and paged:
            return f"{reason[:1].upper()}{reason[1:]}"
        if refused.unanswered:
            self._shared.outage(reason)
        else:
            self._shared.alarm(LEASE_RELEASE(reason))
        return ""

    # Steps 1 to 6

    def _approve(self, name: str) -> _Approved | OrderState:
        for _ in range(_STARTS_OVER + 1):
            try:
                return self._asked(name)
            except _StartOver:
                continue
        raise Halt(f"the order {name} lost its intent's number {_STARTS_OVER + 1} times")

    def _asked(self, name: str) -> _Approved | OrderState:
        shared = self._shared
        view = self._view()
        planned = self._planned(view, name)
        found = view.orders.get(name)
        if found is not None:
            if found.state in _NOT_SENT:
                raise Halt(
                    f"the order {name} was left {found.state}, and the next recover settles it"
                )
            return found.state
        self._newest(view, planned)
        caps, caps_sha256 = self._caps()
        order = planned.order
        if Fraction(order.qty) % Fraction(caps.share_step) != 0:
            raise Halt(
                f"the order {name} is for {order.qty} shares, no multiple of the account's "
                f"share step of {caps.share_step}"
            )
        # The strategy's own cutoff is not read yet, and is never later than this one.
        until = _last(planned, caps.moc_cutoff).at
        try:
            _, view = self._record(view, IntentEntry(planned.seq, order), until)
        except NumberTaken:
            raise _StartOver from None
        except StoreError as error:
            raise self._ended(name, f"the intent of {name} was not stored", error) from None
        tries = shared.patience.tries(self._report, until)
        try:
            closing = planned.closing(view)
        except _Off as off:
            return self._switched_off(name, off.reason)
        stopping = shared.controls.stopping(
            planned.where, tries, with_stop=False, clears=lambda: view.clears, closing=closing
        )
        if stopping is not None:
            if stopping.down:
                # Its `intent` stands, so the next recover journals it abandoned.
                raise self._outage(stopping.reason)
            if not stopping.halts:
                return self._switched_off(name, stopping.reason)
            raise self._ended(name, stopping.reason)
        try:
            inputs = self._inputs(planned, caps, caps_sha256)
            limits = inputs.limits(order.strategy)
            last = _last(planned, tighten(limits, caps, inputs.valuation).moc_cutoff)
            for _ in range(_STARTS_OVER + 1):
                view = self._book_view(last.at)
                tries = shared.patience.tries(self._report, last.at)
                state, error = shared.latch.state(view, tries)
                handed = GateInputs(
                    caps=caps,
                    valuation=inputs.valuation,
                    stop=state,
                    close_entry=planned.close,
                    stress_of=planned.stress_of,
                    loss_book=view.book,
                )
                # One judged reading is both the time the order's last moment is checked at and
                # the gate's `now`, so a fault that flickers between two reads cannot pass both.
                now, book = self._before(name, last), view.account_book
                verdict = shared.gate.check(order, book, inputs.snapshot, limits, handed, now)
                if planned.close is None or not verdict.loss.past:
                    break
                if not self._fired_first(view, planned, verdict.loss):
                    break
                # The firing is in the journal now, so the leg is checked again on the view that
                # holds it, and nothing comes between its `verdict` and its `sending`.
            else:
                raise Halt(
                    f"the loss stop fired {_STARTS_OVER + 1} times while {name} was checked, with "
                    "a clear between each, and the day's loss is still past it"
                )
            # The gate read each quote's age once, and the call comes after two appends. The
            # verdict is no send, so its own append is not cut short.
            ends = min([last, *_aged(inputs.snapshot, {*held(book), order.instrument})])
        except Outage:
            # It paged, and an `abandoned` would page it again. Its `intent` stands, so the next
            # recover journals it abandoned.
            raise
        except Halt as halt:
            reason = halt.reason
            if isinstance(halt, QuoteFault):
                # The send stage asked the gate about the plan on this snapshot first, so a quote
                # every one of whose faults is its age passed there and aged since.
                marked = {*held(view.account_book), order.instrument}
                cause = _fault_cause(inputs.snapshot, marked)
                reason += shared.hold(cause, planned.decided_at, reason, self._report)
            raise self._ended(name, reason) from None
        except Exception as error:
            self._ended(name, f"the check of {name} raised {type(error).__name__}")
            raise
        entry = VerdictEntry(
            client_order_id=name,
            verdict=verdict,
            now=now,
            stop=state,
            close_entry=None if planned.close is None else planned.seq,
            book=view.through.seq,
            caps=encode(caps),
            caps_sha256=caps_sha256,
            snapshot=inputs.refs["snapshot"],
            constraints=inputs.refs["constraints"],
            valuation=inputs.refs["valuation"],
        )
        stop = shared.latch.said(view, state, error)
        _, view = self._recorded(name, view, entry, last.at)
        # A leg of a close ends on what the gate said, since its firing is journaled already.
        if verdict.loss.past and planned.close is None:
            where = planned.where
            halt = self._fired(
                verdict.loss, (where.deployment, where.run, where.decision_at), _CHECKED
            )
            raise self._ended(name, halt.reason) if verdict.approved else halt
        if verdict.limit is Limit.STOP:
            raise Halt(f"the gate refused {name}: {stop}")
        if not verdict.approved:
            return OrderState.REFUSED
        return _Approved(view, ends, order, caps, planned.decided_at)

    def _planned(self, view: View, name: str) -> _Planned:
        """The order as the journal's plan entry holds it, which halts on one in no plan.

        A contract-suite order's id names its run's start where a decision's
        time goes, so its plan is the `suite` entry of that start. Any other
        order's is the `close` of its strategy at the decision its id names,
        or that decision's own entry where there is none, since the fold lets
        only one of the two plan a strategy's orders.
        """
        strategy, at, place = read_order_id(name)
        if strategy == SUITE:
            seq = next((n for n, e in view.suites.items() if e.started_at == at), None)
        else:
            seq = view.close_at(at, strategy) or view.decided.get(at)
        if seq is not None:
            found = self._plan_of(view, seq, place)
            if found is not None and found.order.client_order_id == name:
                return found
        what = "suite run" if strategy == SUITE else "decision"
        raise Halt(f"the order {name} is in no {what} the journal holds")

    def _plan_of(self, view: View, seq: int, place: int) -> _Planned | None:
        """Order `place` of the plan entry `seq`, a decision, a close or a suite run, or `None`."""
        entry: DecisionEntry | CloseEntry | SuiteEntry | None = (
            view.decisions.get(seq) or view.closes.get(seq) or view.suites.get(seq)
        )
        if entry is None or not 1 <= place <= len(entry.orders):
            return None
        decision = view.decisions[entry.decision] if isinstance(entry, SuiteEntry) else entry
        return _Planned(seq, entry, entry.orders[place - 1], decision)

    def _newest(self, view: View, planned: _Planned) -> None:
        """Halt on an order of any decision but the newest, since decisions send in order.

        A `close` counts as its decision here, which can have no `decision` entry of its own.
        A suite run's order is of the decision whose files it reads, so a later
        decision leaves its quote and V another decision's.

        It halts too where a person's `outside_fill` moved the book after the
        broker's read the plan was made on. No other entry a person writes moves
        the book, and each of the platform's own fills is of an order the gate
        judged. The next decision plans on the book the entry left.

        And it halts on a fill journaled in dispute after that read, a dispute a
        `clear` ended included. No comparison with the broker has followed it,
        so the broker may hold the content the book does not. The next
        decision's recover makes that comparison.
        """
        at = planned.decided_at
        closed = [one.decision_at for one in view.closes.values()]
        if later := [other for other in (*view.decided, *closed) if other > at]:
            raise Halt(
                f"the order {planned.order.client_order_id} is of the decision at "
                f"{at.isoformat()}, and the journal holds a later one at {max(later).isoformat()}"
            )
        if moved := [seq for seq in view.outside_fills if seq > planned.decision.read]:
            raise Halt(
                f"entry {moved[0]}, an outside_fill, moved the book after the broker's read at "
                f"entry {planned.decision.read}, which the decision at "
                f"{planned.decided_at.isoformat()} was planned on"
            )
        if disputed := [one for one in view.disputes if one.seq > planned.decision.read]:
            _ = view.account_book  # A dispute no `clear` ended halts here, naming both contents.
            raise Halt(
                f"entry {disputed[0].seq} put the fill {disputed[0].fill.fill_id} in dispute "
                f"after the broker's read at entry {planned.decision.read}, which the decision at "
                f"{planned.decided_at.isoformat()} was planned on, so no `clear` lets this "
                "decision's orders go, and the next decision's recover compares the book again"
            )

    def _inputs(self, planned: _Planned, caps: HardCaps, caps_sha256: str) -> Inputs:
        """The decision's files, each the one the plan was made from.

        A suite run's order reads its decision's snapshot and V alone, and is
        held to the hard caps alone, so the caps blob stands as its constraints.
        """
        entry, decision = planned.entry, planned.decision
        deployment, run, at = decision.deployment, decision.run, decision.decision_at
        storage = self._shared.storage
        if isinstance(entry, SuiteEntry):
            seq, names = entry.decision, ("snapshot", "valuation")
            caps_ref = BlobRef(caps_key(self._shared.account), caps_sha256)
            limits = caps_alone(caps, SUITE)
            inputs = read_held_to_caps(storage, deployment, run, at, self._report, limits, caps_ref)
        else:
            seq, names = planned.seq, ("snapshot", "constraints", "valuation")
            inputs = None
        for name in names:
            if name not in decision.inputs:
                raise Halt(f"entry {seq}, a decision, names no {name}")
        if inputs is None:
            inputs = read_inputs(storage, deployment, run, at, self._report)
        for name in names:
            named: BlobRef = decision.inputs[name]
            ref = inputs.refs[name]
            if named != ref:
                raise Halt(
                    f"entry {seq} planned on {named.key} with SHA-256 {named.sha256}, and "
                    f"the {name} stored is {ref.key} with {ref.sha256}"
                )
        return inputs

    def _caps(self) -> tuple[HardCaps, str]:
        """The hard caps, read and parsed afresh, with their blob's SHA-256."""
        account = self._shared.account
        data = self._shared.storage.read_blob(caps_key(account))
        self._report()
        return parse_caps(data, account), sha256_of(data)

    def _caps_now(self, tries: Tries) -> HardCaps:
        """The hard caps, read among a submit's checks, whose tries they share."""
        account = self._shared.account
        try:
            data = tries(lambda: self._shared.store.get(caps_key(account)))
        except BlobMissing as error:
            # The store answered, so this is no outage.
            raise Halt(f"the hard caps could not be read again: {code_of(error)}") from None
        except StoreError as error:
            raise self._outage(f"the hard caps could not be read again: {code_of(error)}") from None
        try:
            return parse_caps(data, account)
        except Halt as halt:
            raise Halt(f"the hard caps read again are not whole: {halt.reason}") from None

    def _before(self, name: str, last: _Last) -> datetime:
        """The clock's time from a judged reading, which halts past the order's last moment.

        A reading past the clock's bound raises `ClockFault` before the moment is
        compared, so a caller holds the account on a halt here only where it is
        no `ClockFault`.
        """
        now = self._shared.judged()
        if now > last.at:
            raise _Late(
                f"the order {name} may go out until {last.at.isoformat()}, {last.what}, and it is "
                f"{now.isoformat()}",
                now,
            )
        return now

    # Steps 7 and 8

    def _sending(self, name: str, approved: _Approved) -> JournalAck:
        went = self._shared.clock.now()
        try:
            # The verdict may have waited past it, and a `sending` on its own reads as in doubt.
            self._before(name, approved.last)
        except ClockFault as fault:
            # The clock, not the quote, is at fault, so the account is not held.
            raise self._ended(name, fault.reason) from None
        except Halt as halt:
            reason = halt.reason
            if approved.last.aged:
                reason += self._shared.hold(QUOTE_AGED, approved.decision_at, reason, self._report)
            raise self._ended(name, reason) from None
        # A breaker that opened partway through the plan stops its later orders too. Its refusal
        # is no aged quote, so it holds nothing here, and the next decision's check holds the
        # account under the breaker's own cause where the caps say so.
        if self._shared.breakers is not None:
            try:
                self._shared.breakers.refusing()
            except Halt as halt:
                raise self._ended(name, halt.reason) from None
        if self._clocks is None:
            unsent = f"the order {name} is not sent"
            raise self._ended(name, f"{unsent}: nothing stores a read of the broker's clock here")
        try:
            ack, _ = self._record(approved.view, SendingEntry(name), approved.last.at)
        except NumberTaken:
            raise self._ended(name, _taken(name, "sending")) from None
        except Halt as halt:
            raise self._ended(name, halt.reason) from None
        except StoreError as error:
            # It may be stored, and only this call knows that nothing followed it. The journal
            # has stopped answering, so it pages once here and the `abandoned` is kept.
            outage = self._outage(f"the sending of {name} was not stored: {code_of(error)}")
            raise self._held_unsent(name, outage, went) from None
        with self._shared.lock:
            self._shared.cleared[ack.seq] = _Cleared(ack, name, approved.last, approved.caps)
        return ack

    def _broker_clock(self, name: str) -> tuple[float, float]:
        """Read the broker's clock, store the read under the order's name, then judge it.

        `_checked` calls it on the pass it is about to count, after the lease's
        renewal and before that pass's time is checked against `_PASS`, so a
        slow read makes the pass again, and the read's own storing is the only
        store work between the read and the broker's call. A pause of the VM
        during that storing is the stretch no check can see. The order's
        `sending` stands, and nothing has reached the broker, so every failure
        here raises, and `_sent` journals the order `abandoned` and keeps a
        pair whole. A read that fails, and one that cannot be stored, raise a
        `Halt`. A store that stopped answering raises `_ReadUnstored`, so
        `_sent` tries the `abandoned` once with no page and keeps the pair
        whole where the journal took it. A broker's time past the tolerance
        raises `ClockFault`, which holds nothing under `quote_aged`. A read the
        broker answered counts as an answer to the broker's breaker however
        skewed its time, and one with no answer counts toward opening it, as
        `breaker._CountedBroker` says, except one the request budget held back,
        which reached no broker. A cancel and the kill switch never come here.
        It returns the seconds the read took, any wait for a budget token
        included, and the seconds it took to store, each on the monotonic
        clock, so a halt on slow passes can name the longest of each.
        """
        keep = self._clocks
        unsent = f"the order {name} is not sent"
        if keep is None:
            raise Halt(f"{unsent}: nothing stores a read of the broker's clock here")
        went = self._shared.clock.monotonic()
        try:
            read = self._called("clock", ClockRead, lambda b: b.clock())
        except (Halt, BrokerUnavailable) as failed:
            raise Halt(f"{unsent}: {CLOCK_READ_FAILED}: {_said(failed)}") from None
        answered = self._shared.clock.monotonic()
        try:
            ref = keep(name, read)
        except Outage as outage:
            why = f"{unsent}: {CLOCK_READ_UNSTORED}: {outage.reason}"
            raise _ReadUnstored(why) from None
        except Halt as halt:
            why = f"{unsent}: {CLOCK_READ_UNSTORED}: {halt.reason}"
            raise Halt(why) from None
        except Exception as error:
            why = f"{unsent}: {CLOCK_READ_UNSTORED}: {error_name(error)}"
            raise Halt(why) from None
        stored = self._shared.clock.monotonic()
        self._report()
        fault = broker_clock_fault(read)
        if fault is not None:
            raise ClockFault(f"{unsent}: {fault}. The read is stored at {ref.key}")
        return answered - went, stored - answered

    def _submit(self, ack: JournalAck) -> _Answer:
        """Call the broker for the order whose `sending` entry `ack` acknowledges.

        What it raises after the broker's call is told apart by the mark in
        `called`, which stands before that call. An acknowledgement is good for
        one call, so one that was used, swapped or made up halts.
        """
        shared = self._shared
        with shared.lock:
            cleared = shared.cleared.pop(ack.seq, None)
            if cleared is not None and cleared.ack is not ack:
                shared.cleared[ack.seq] = cleared
                cleared = None
        if cleared is None:
            raise Halt("no order goes out on an acknowledgement this account is not holding")
        order, went, fired, closing = self._checked(cleared)
        found: object = None
        error = halted = None
        with shared.lock:
            # A firing counts itself under this lock as it is held, so one that another thread
            # held, or held and stored whole, since the checks began is seen here. A leg of a
            # close goes past one stored, and never past one the journal has not taken.
            holding = shared.latch.holding()
            if holding or (shared.latch.count() != fired and not closing):
                unjournaled = ", and the journal has not taken that firing" if holding else ""
                raise Halt(
                    f"the order {cleared.name} is not sent: the loss stop fired{unjournaled}"
                )
            shared.called.add(ack.seq)
        # What the budget held back is read from this call alone, whatever the broker.
        forget()
        try:
            # A token that would come after the order's last moment holds the submit back.
            with not_after(cleared.last.at):
                found = self._broker.submit(order.intent)
        except Halt as halt:
            error, halted = error_name(halt), _reason(halt)
        except BaseException as raised:
            error = error_name(raised)
        self._report()
        try:
            came = shared.clock.now()
        except BaseException:
            # The answer is the one thing that cannot be had again, so no clock can lose it.
            came = went
        return _Answer(order.intent, went, came, found, error, halted)

    def _checked(self, cleared: _Cleared) -> tuple[OrderRecord, datetime, int, bool]:
        """The order with every check read again in one pass, the time, a count, and its kind.

        A control that was read as absent may stand by the time the last is
        read. So a pass counts only where no read had to be tried again and it
        took no longer than `_PASS`. Any other is made again whole, until one
        counts or the deadline they share is over. The time is read last. The
        count is of the firings this process had made when the pass began, which
        the call compares.

        A firing stops every order here but a leg of a close, whose `close`
        entry the last part of the answer says it has. The gate approved it past
        a fired stop, and only a firing the journal has not taken, or a stop's
        blob that cannot be read or holds no firing of this account, stops it.
        """
        shared, name = self._shared, cleared.name
        tries = shared.patience.tries(self._report, cleared.last.at)
        # The longest the broker's clock took to read, any wait for a token included, and the
        # longest its read took to store, on any pass that read it, which a slow halt names apart.
        answer = store = None
        while True:
            tries.waited, began = False, shared.clock.monotonic()
            with shared.lock:
                # Read with the count, since a firing leaves memory only once the journal holds it,
                # so one counted before this pass is in memory here or in the view below.
                fired, holding = shared.latch.count(), shared.latch.holding()
            view = self._book_view(tries=tries)
            _, _, place = read_order_id(name)
            sent = view.orders.get(name)
            planned = None if sent is None else self._plan_of(view, sent.decision, place)
            closing = planned is not None and planned.close is not None
            # A firing held as the pass began and journaled by the view is one a close goes past.
            if shared.latch.held() or ((holding or view.stop.fired) and not closing):
                raise Halt(shared.latch.said(view, StopState.FIRED, ""))
            order = self._just_sending(view, cleared, tries)
            if planned is None:
                raise Halt(f"the order {name} is in no plan the journal holds")
            # The order as the journal holds it goes out, so a broker's check of the plan sees it.
            planned = planned._replace(order=order.intent)
            self._newest(view, planned)
            # A book in dispute halts here.
            _ = view.account_book
            if self._caps_now(tries) != cleared.caps:
                raise Halt(f"the hard caps' limits changed since the send of {name} began")
            # The strategy's two are the last blobs read, so a switch hides no other blob's halt.
            stopping = shared.controls.stopping(
                planned.where,
                tries,
                with_stop=True,
                clears=lambda seen=view: seen.clears,
                closing=planned.closing(view),
            )
            if stopping is not None:
                raise self._outage(stopping.reason) if stopping.down else _stopped(stopping)
            if not tries.waited and shared.clock.monotonic() - began <= _PASS:
                # The fifth check, on a pass that counts so far: the account's lease still
                # carries this path's own tag, which the renewal proves by rewriting it on that
                # tag. A renewal that waited leaves the pass behind as a read that waited does.
                self._renew(tries)
                answered, stored = self._broker_clock(name)
                answer = answered if answer is None else max(answer, answered)
                store = stored if store is None else max(store, stored)
                if not tries.waited and shared.clock.monotonic() - began <= _PASS:
                    try:
                        return order, self._before(name, cleared.last), fired, closing
                    except ClockFault:
                        # The clock, not the quote, is at fault, so it writes no `quote_aged`
                        # hold. `_sent` journals the order `abandoned` with its reason.
                        raise
                    except _Late as late:
                        # The judged reading that found the moment passed decides the hold.
                        raise self._aged_out(cleared.last, planned, late.reason, late.now) from None
            if tries.over:
                # The deadline is the order's last moment, which a quote's age can set.
                raise self._aged_out(
                    cleared.last,
                    planned,
                    f"the checks of {name} were not all read in one pass by the deadline: in every "
                    f"pass a read was tried again, or the pass took longer than {_PASS:g} seconds"
                    + (
                        f". The broker's clock took up to {answer:.1f} seconds to read, any wait "
                        f"for a token of the request budget included, and its read took up to "
                        f"{store:.1f} seconds to store"
                        if answer is not None and store is not None
                        else ""
                    ),
                )

    def _aged_out(
        self, last: _Last, planned: _Planned, reason: str, now: datetime | None = None
    ) -> Halt:
        """The halt on an order past its last moment, which holds the account where a quote set it.

        The 2026-11-26 ruling on #206 holds the account on a quote that ages
        after the gate and before the broker call wherever every cause holds,
        so it takes the cause `quote_aged`, which no draft for shadow or paper
        lists. A moment a quote did not set holds nothing, and neither does a
        deadline that ran out on the store's patience before the quote aged,
        nor a reading of the clock past its bound. `now` is the judged time
        that found the moment passed, and only a deadline that ran out, which
        read no time, takes a reading here. A
        store that does not answer up to the quote's last moment pages as an
        outage and holds nothing, and its order is not sent.
        """
        if not last.aged:
            return Halt(reason)
        if now is None:
            try:
                now = self._shared.judged()
            except ClockFault as fault:
                # A clock past its bound cannot say the quote aged, so it writes no hold.
                return Halt(f"{reason}. {fault.reason}")
        if now > last.at:
            reason += self._shared.hold(QUOTE_AGED, planned.decided_at, reason, self._report)
        return Halt(reason)

    def _just_sending(self, view: View, cleared: _Cleared, tries: Tries) -> OrderRecord:
        """The order, which halts unless its newest entry is this `sending`, right after a yes.

        The fold lets only an approved verdict lead to a `sending`, and a
        `sending` may follow it at any distance. One that does not follow at
        once was approved on a book that has since moved.
        """
        ack, name = cleared.ack, cleared.name
        order = view.live.get(name)
        if order is None or order.state is not OrderState.SENDING:
            raise Halt(f"the order {name} is not sending")
        if order.entries[1:] != (
            OrderEntry(ack.seq - 1, "verdict"),
            OrderEntry(ack.seq, "sending"),
        ):
            raise Halt(f"the order {name} has no verdict right before entry {ack.seq}")
        key = journal_entry_key(self._shared.account, ack.seq)
        try:
            stored = tries(lambda: self._shared.store.get(key))
        except BlobMissing as error:
            # The store answered, so this is no outage.
            raise Halt(f"entry {ack.seq} could not be read: {code_of(error)}") from None
        except StoreError as error:
            raise self._outage(f"entry {ack.seq} could not be read: {code_of(error)}") from None
        if sha256_of(stored) != ack.entry_hash:
            raise Halt(f"entry {ack.seq} is not stored as it was acknowledged")
        return order

    # Step 9

    def _read(self, answer: _Answer) -> tuple[Record, str]:
        """The entry a broker's answer comes to, and whether the order was sent, in words.

        Whatever an answer does as it is read ends in doubt, because the order
        may be at the broker. An entry holds only values of the platform's own
        types, so nothing of an adapter's runs once it is made.
        """
        try:
            return self._entry(answer)
        except BaseException as error:
            reason = f"its answer could not be read: {error_name(error)}"
        return self._doubt(answer, reason), answer.sent

    def _entry(self, answer: _Answer) -> tuple[Record, str]:
        name, ack = answer.order.client_order_id, answer.ack
        if answer.error is not None:
            return self._doubt(answer, f"the submit raised {answer.error}"), answer.sent
        if type(ack) is not Ack:
            return self._doubt(answer, f"the submit gave a {error_name(type(ack))}"), answer.sent
        raw, at = _plain(lambda: ack.raw, bytes), _utc(ack.received_at)
        broker, sent = answer.broker, answer.sent
        if broker is None and ack.broker_order_id is not None:
            reason = f"its broker's id is a {error_name(type(ack.broker_order_id))}"
        elif raw is None:
            reason = f"its bytes are a {error_name(type(ack.raw))}"
        elif at is None:
            reason = "its time is not a UTC datetime"
        elif len(raw) > RAW_LIMIT:
            reason = f"its answer is longer than {RAW_LIMIT} bytes"
        elif differs := _differs(answer.order, ack):
            reason = f"the broker's copy differs in {', '.join(differs)}"
        elif ack.outcome == Outcome.ACCEPTED and not is_broker_id(broker):
            reason = "the broker's id is one the journal refuses"
        elif contradicts := _contradicts(ack):
            reason = contradicts
        elif ack.outcome == Outcome.ACCEPTED and broker is not None:
            return AckEntry(name, broker, raw, False, at), sent
        elif ack.outcome == Outcome.REJECTED:
            said = sent if broker is not None else f"sent at {answer.went.isoformat()}"
            entry = RejectedEntry(name, "the broker rejected it", raw, False, at)
            return entry, f"{said}, and rejected"
        elif ack.outcome == Outcome.NOT_SENT:
            if held_back() is not None:
                return AbandonedEntry(name, HELD_BACK), "not sent, held back by the request budget"
            return AbandonedEntry(name, "the adapter says nothing was sent"), "not sent"
        elif ack.outcome == Outcome.MAY_HOLD:
            reason = "the broker's answer does not rule out that it holds the order"
        elif ack.outcome == Outcome.UNKNOWN:
            reason = UNKNOWN_ANSWER
        else:
            reason = f"the broker's answer is {Outcome(ack.outcome).value}"
        return self._doubt(answer, reason), sent

    def _doubt(self, answer: _Answer, reason: str) -> InDoubtEntry:
        """An order in doubt, with the bytes the broker sent where they are plain bytes."""
        ack = answer.ack
        raw = at = None
        if issubclass(type(ack), Ack):
            raw = _plain(lambda: ack.raw, bytes)
            at = _plain(lambda: _utc(ack.received_at), datetime)
        cut = raw is not None and len(raw) > RAW_LIMIT
        kept = raw[:RAW_LIMIT] if raw is not None else None
        return InDoubtEntry(answer.order.client_order_id, reason, kept, cut, at or answer.at)

    def _held_unsent(self, name: str, outage: Outage, at: datetime, whole: bool = False) -> Halt:
        """Keep the `abandoned` of an order with a `sending` that never left, and try it once.

        The store has just failed and paged, so the one try sends no page about it.
        Where it lands, or the store does not answer it, this gives an `Outage`, and
        a kept entry waits for the next settle. Where the journal's fold refuses
        it, and takes its `in_doubt` or refuses that too, this gives a plain
        `Halt`, so the send stage reads the journal, where another writer may have
        sent the order. A process that dies first
        leaves the `sending` with no answer, which the next recover looks up.
        `whole` is for an outage of a store outside the journal, the one that
        holds a read of the broker's clock, where a journal that shows the order
        `Abandoned` gives a plain `Halt`, so the send stage keeps a pair whole.
        """
        try:
            at = self._shared.clock.now()
        except Exception:
            pass
        reason = outage.reason
        record = AbandonedEntry(name, _text(reason))
        try:
            state = self._shared.unstored.hold(name, record, at, "not sent", self._report)
        except Exception as error:
            # The journal answered with a refusal, so this is a plain halt and the send stage
            # reads what the journal holds, where another writer may have sent the order.
            return Halt(
                f"{reason}. The journal did not take the abandoned of {name}: {_said(error)}. "
                "It is kept and tried again before the next send"
            )
        if state is OrderState.ABANDONED:
            if whole:
                return Halt(f"{reason}. The journal shows {name} {state}")
            return Outage(f"{reason}. The journal shows {name} {state}")
        if state is not None:
            # The journal's fold refused the entry and took the `in_doubt` that stands in for it,
            # which `Unstored` paged, so this is a plain halt and the send stage reads the journal.
            return Halt(
                f"{reason}. The journal refused the abandoned of {name} and shows it {state}"
            )
        return Outage(
            f"{reason}. The abandoned of {name} is kept and tried again before the next send"
        )

    def _not_sent(self, name: str, reason: str, at: datetime) -> OrderState:
        """Journal that an order with a `sending` entry never left, which only this call knows.

        `at` is the time its `sending` was built, for a clock that cannot be read now.
        """
        try:
            at = self._shared.clock.now()
        except Exception:
            pass
        record = AbandonedEntry(name, _text(reason))
        try:
            state, added = self._shared.unstored.put(name, record, at, "not sent", self._report)
        except Halt as halt:
            raise Halt(f"{reason}. {halt.reason}") from None
        if added:
            raise Halt(f"{reason}. The order {name} is {state}{added}")
        return state

    # The journal

    @property
    def _shared(self) -> Shared:
        if isinstance(self._held, Halt):
            raise Halt(self._held.reason)
        return self._held

    def _one_account(self) -> None:
        """Halt unless the journal, the controls and the broker name one account.

        `Account` builds the first two from one alias. What the broker names is
        never shown, since it could be a broker's number.
        """
        account, error = self._shared.account, None
        try:
            alias = self._broker.alias
            same = type(alias) is str and alias == account
        except BaseException as raised:
            same, error = False, error_name(raised)
        if error is not None:
            raise Halt(f"the broker's alias could not be read: {error}")
        if not same:
            raise Halt(f"the broker trades another account than {account!r}")

    def _view(self, tries: Tries | None = None) -> View:
        """A view for a caller that reads no book, such as a cancel, which waits on no blob."""
        return _viewed(self._shared, tries or self._shared.patience.tries(self._report))

    def _book_view(self, until: datetime | None = None, tries: Tries | None = None) -> View:
        """A view for a caller that reads the book, tried again as `Tries.view` says."""
        tries = tries or self._shared.patience.tries(self._report, until)
        return _viewed(self._shared, tries, book=True)

    def _record(
        self, view: View, record: Record, until: datetime | None = None
    ) -> tuple[JournalAck, View]:
        """Append one entry, built once and resent unchanged."""
        at, tries = self._shared.clock.now(), self._shared.patience.tries(self._report, until)
        return tries(lambda: self._shared.journal.record(view, record, at))

    def _recorded(
        self,
        name: str,
        view: View,
        record: Record,
        until: datetime | None,
    ) -> tuple[JournalAck, View]:
        """Append the `verdict` of an order, or end the order and halt."""
        kind = kind_of(record)
        try:
            return self._record(view, record, until)
        except NumberTaken:
            # The book has moved, or another call holds this entry. Nothing is asked twice.
            raise self._ended(name, _taken(name, kind)) from None
        except StoreError as error:
            raise self._ended(name, f"the {kind} of {name} was not stored", error) from None
        except Halt as halt:
            raise self._ended(name, halt.reason) from None

    def _switched_off(self, name: str, reason: str) -> OrderState:
        halt = self._ended(name, reason)
        if halt.reason != reason:
            raise halt
        return OrderState.ABANDONED

    def _ended(self, name: str, reason: str, error: StoreError | None = None) -> Halt:
        """Journal `abandoned` for an order with no `sending`, and give the halt that says why.

        An order the journal shows further on has been moved by another writer,
        which may have it at the broker, so it alarms and is left as it is.
        """
        if error is not None:
            reason = f"{reason}: {code_of(error)}"
        try:
            state = self._abandoned(name, reason)
        except _Unjournaled as failed:
            return self._outage(f"{reason}. The abandoned of {name} was not stored: {failed}")
        except Halt as halt:
            return Halt(f"{reason}. {name} was not journaled abandoned: {halt.reason}")
        if state is OrderState.ABANDONED:
            return Halt(reason)
        what = f"{reason}. The journal shows {name} {state}, which this call did not do"
        return Halt(f"{what}{_alarm(self._shared.alerts, MOVED_BY_ANOTHER(what, scope=name))}")

    def _abandoned(self, name: str, reason: str) -> OrderState:
        """Journal `abandoned` for an order with no `sending`, and return the state it is in."""
        journal, tries = self._shared.journal, self._shared.patience.tries(self._report)
        shows = "the journal could not be read"
        for _ in range(_STARTS_OVER + 1):
            try:
                view = tries(journal.view)
                order = view.orders.get(name)
                if order is None:
                    shows = f"the journal showed no entry of {name}"
                    planned = self._planned(view, name)
                    _, view = self._record(view, IntentEntry(planned.seq, planned.order))
                    order = view.orders[name]
                shows = f"the journal showed {name} {order.state}"
                if order.state not in _NOT_SENT:
                    return order.state
                self._record(view, AbandonedEntry(name, _text(reason)))
                return OrderState.ABANDONED
            except NumberTaken:
                continue
            except StoreError as error:
                raise _Unjournaled(f"{code_of(error)}, and {shows}") from None
        raise Halt(f"{name} lost its number {_STARTS_OVER + 1} times")

    def _outage(self, reason: str) -> Outage:
        return self._shared.outage(reason)

    def _fired(self, reading: LossReading, where: tuple[str, str, datetime], reason: str) -> Halt:
        """Alarm on a reading past its stop, fire the stop, and give the halt with both."""
        return _fired(self._shared, reading, where, reason, self._report)

    def _fired_first(self, view: View, planned: _Planned, reading: LossReading) -> bool:
        """Page and fire the stop for a leg of a close, unless a firing stands, and say whether.

        The leg's check read the day's loss past its stop, which stops every
        other order. The leg goes on, so no halt carries the words of a page the
        channel refused, and the page is kept for a later settle to send. Where
        this process holds a firing, or could not store this one's entry and
        blob, it halts, and the leg waits for a settle that stores them.
        """
        shared = self._shared
        if view.stop.standing is not None:
            return False
        if shared.latch.held():
            raise Halt(shared.latch.said(view, StopState.FIRED, ""))
        reason = _past_words(reading)
        shared.unstored.alarm(LOSS_PAST(reason), self._report)
        added = shared.latch.fire(reading, tuple(planned.where[1:]), _CHECKED, self._report)
        if added:
            raise Halt(f"{reason}{added}")
        return True


class StillInDoubt(Halt):
    """A lookup that leaves its order in doubt, which a later lookup may still settle.

    `OrderPath.settle` raises it for the outcomes the send stage tries again on.

    1. A list that failed or did not come whole.
    2. A whole list that holds no row of the order, while settle does not give
       the order up: it may still arrive, the caller asked for no giving up, or
       `View.listed_by`, `View.answered_by` or a stored read shows that the
       broker had it.
    3. A lookup by the broker's id that failed or answered without accepting the
       order.
    4. A copy that shows the order rejected with a fill.

    Every other halt of a lookup is a plain `Halt`.
    """


class TimeRanOut(StillInDoubt):
    """An order a whole list omits once its time ran out, for a caller that gives none up yet."""


class Unjudged(Halt):
    """A stored read of the broker that cannot be judged, met before an order was given up.

    It may show the order, and no later lookup heals it, so the send stage ends
    its tries on it as on a plain `Halt`. Execution's start pages it as a fault,
    since the supervisor's page names the order and never the file.
    """


class LookupUnstored(Outage):
    """A store that did not take a lookup's answer, whose outage has paged.

    The journal may still answer, since only the blob failed, so the send stage
    ends its tries on it as on a plain `Halt` and reads the journal after.
    """


class Unread(Halt):
    """A halt on an input of the day's loss, so the loss was not read at all.

    `sent` says whether the journal the reading read holds a `sending` entry,
    as `View.sent_at` answers it, and is `None` where the reading halted before
    it read the journal. The send stage holds the account on one under
    `loss_unread` unless `sent` is false, since an account that never sent an
    order cannot have lost on one.
    """

    def __init__(self, reason: str, sent: bool | None = None) -> None:
        super().__init__(reason)
        self.sent = sent


class PastStop(Halt):
    """The day's loss is past its stop, or a firing stands, and the firing is wholly stored.

    It halts the decision as any fired stop does, and the send stage sends the
    close after a broker's trade first. A stop that cannot be read, and a firing
    the journal or the store has not taken, raise a plain `Halt`, which sends no
    close.
    """


class UnreadFired(Halt):
    """The halt on a loss stop fired with no reading, for a claim of a decision with no entry.

    `outage` is true where a store that did not answer kept the loss from
    being read, so the send stage writes no hold on it, since that store could
    not take one either.
    """

    def __init__(self, reason: str, *, outage: bool) -> None:
        super().__init__(reason)
        self.outage = outage


class _ReadUnstored(Outage):
    """A store that stopped answering while it stored a read of the broker's clock.

    It paged as any outage does. The journal may still answer, since it may sit
    in another store, so `_sent` tries the order's `abandoned` once with no page,
    and gives a plain `Halt` where the journal took it, so the send stage cancels
    a pair's other leg. Where the journal does not answer either, it stays an
    `Outage`, nothing else is written, and the send stage's halt pages once more,
    naming each leg and the step at the broker.
    """


class ClockFault(Halt):
    """A halt on a reading of the clock past its bound, which writes no `quote_aged` hold.

    It is a kind of its own because a halt on an order's last moment holds the
    account under `quote_aged` where a quote set that moment. A clock gone
    wrong says nothing about the quote, so it must not read as one that aged.
    """


class _Late(Halt):
    """A halt on an order past its last moment, carrying the judged time that found it so."""

    def __init__(self, reason: str, now: datetime) -> None:
        super().__init__(reason)
        self.now = now


def judged(clock: Clock, measured: bool) -> datetime:
    """The clock's time, from one reading that `core.clock_faults` judges before it is used.

    The time is the reading's own `read_at`, so the judgement and the time
    come from one read. A fault raises `ClockFault`, whose reason names each
    fault and each server's offset, error and age, which is how a submit's
    `abandoned` entry records the reading. A history clock that holds no
    reading for the decision raises `ClockFault` too. `measured` has no default,
    because `core.clock_faults` reads only `False` as a clock nothing measures.
    """
    try:
        reading = clock.reading()
    except Halt as halt:
        raise ClockFault(f"the clock could not be read: {halt.reason}") from None
    faults = clock_faults(reading, measured=measured)
    if faults:
        raise ClockFault(
            f"the clock read at {reading.read_at.isoformat()} is past its bound, so nothing that "
            f"reads its time goes on: {'; '.join(faults)}{_answers(reading)}"
        )
    return reading.read_at


def _answers(reading: ClockReading) -> str:
    """Each server's answer in a reading, as a fault's reason records it."""
    if reading.answers is None:
        return ""
    said = []
    for answer in reading.answers:
        offset, error, age = answer.offset_us, answer.error_us, answer.age_us
        if offset is None or error is None or age is None:
            said.append(f"{answer.server} has given no answer")
        else:
            said.append(
                f"{answer.server} is {_us(offset, signed=True)} seconds off, give or take "
                f"{_us(error)}, on an answer {_us(age)} seconds old"
            )
    return f". The servers read: {'; '.join(said)}"


def _us(us: int, signed: bool = False) -> str:
    """Whole microseconds as seconds, to the microsecond."""
    sign = "-" if us < 0 else "+" if signed else ""
    us = abs(us)
    return f"{sign}{us // 10**6}.{us % 10**6:06d}"


def read_loss(
    shared: Shared,
    report: Callable[[], None],
    where: tuple[str, str, datetime],
    strategies: tuple[StrategyConfig, ...],
    *,
    after: str | None = None,
    unread: bool = False,
) -> tuple[LossReading, ...]:
    """The day's loss against each strategy's stop, which touches no broker.

    It settles the account first, which completes a firing a past write left
    part stored. The stop of each strategy is the smaller of its `[risk]`
    section's `loss_stop` and the caps blob's, each read alone, so no output of
    the risk stage and no field the loss never uses can stop it. The loss is
    read twice: at the decision's own time, from data's snapshot and recover's
    V, and then at the clock's time, from a judged reading. A reading past its
    stop at either pages, fires the stop and halts, and so does a loss stop that stands or cannot be
    read. A rerun after the close so fires on the decision's own loss, where the
    gate's check of the clock against the session's close halts the second read.

    A halt on an input, or a settle that halts, raises `Unread`, naming
    whether the journal holds a sent order where it read the journal, and an
    `Outage` passes through with no firing, since the outage has already paged
    and a caller stops its other writes on one. `after` is set
    where the decision has already halted, and names why, in the firing's
    entry. There a reading at the decision's own time inside its stop counts as
    read, even where the second reading halts. `unread` fires the stop with no
    reading where an input halts, for the claim halt of a decision the journal
    holds no `decision` entry of, since only that entry proves the loss was
    read inside its bound. A `close` alone does not count, because one
    is journaled after a fired stop too. It fires on an `Outage` too, since
    the call that claimed may have read the loss past its stop and died, and
    the latch holds a firing whose writes fail until a later settle stores it,
    and raises `UnreadFired`. A
    settle that halts fires nothing, as before, and neither does `unread` on a
    journal that holds no `sending` entry, which raises `Unread` or the
    `Outage` as a reading without `unread` does, since an account that never
    sent an order has no order of the claim's call to have lost on.
    """
    try:
        shared.settle(report)
    except Halt as halt:
        # A settle folds an outage into a plain halt, so nothing here tells the two apart.
        raise Unread(halt.reason) from None
    deployment, run, decision_at = where
    # Whether the journal holds a sent order, once it is read.
    sent: bool | None = None
    try:
        view = _viewed(shared, shared.patience.tries(report), book=True)
        sent = view.sent_at is not None
        # The strategies' book, which V values and the gate's check measures the loss on, so
        # the two agree. A contract suite's cash and holdings stay out of the day's loss.
        book = view.book
        state, error = shared.latch.state(view, shared.patience.tries(report))
        data = shared.storage.read_blob(caps_key(shared.account))
        report()
        caps = parse_loss_stop(data, shared.account)
        if not strategies:
            raise Halt("the stage runs no strategy, so no loss stop could be read")
        stops = tuple(smaller_stop(written_loss_stop(s), caps) for s in strategies)
        snapshot, valuation = read_measured(shared.storage, deployment, run, decision_at, report)
        decided = tuple(
            shared.gate.loss_against(book, snapshot, stop, valuation, state, decision_at)
            for stop in stops
        )
    except Halt as halt:
        reads = not unread or sent is False
        if isinstance(halt, Outage) and reads:
            raise
        if reads:
            raise Unread(halt.reason, sent) from None
        said = (
            f"the loss stop fired with no reading, because the day's loss of the decision at "
            f"{decision_at.isoformat()} could not be read and the journal holds no "
            f"`decision` entry of it: {halt.reason}"
        )
        alarmed = shared.alarm(LOSS_FIRED(said))
        added = shared.latch.fire(None, where, said, report)
        outage = isinstance(halt, Outage)
        raise UnreadFired(f"{said}{alarmed}{added}", outage=outage) from None
    for reading in decided:
        if reading.past:
            raise _fired(shared, reading, where, _because(_DECIDED, after), report)
    try:
        # A slow clock would mark the book on a stale quote, in a decision that may send nothing.
        now = shared.judged()
        readings = tuple(
            shared.gate.loss_against(book, snapshot, stop, valuation, state, now) for stop in stops
        )
    except Outage:
        raise
    except Halt:
        if after is None:
            raise
        return decided
    for reading in readings:
        if reading.past:
            raise _fired(shared, reading, where, _because(_NOW, after), report)
    if state is not StopState.ABSENT:
        whole = state is StopState.FIRED and not shared.latch.held()
        raise (PastStop if whole else Halt)(shared.latch.said(view, state, error))
    return readings


def _because(read: str, after: str | None) -> str:
    """Why a firing's entry says the stop fired, naming the halt it was read after."""
    return read if after is None else f"{read}, read after {after}"


def unhedged_legs(
    view: View, legs: tuple[OrderIntent, ...] | list[OrderIntent]
) -> list[tuple[str, int]]:
    """Each accepted leg whose partner was not accepted, by strategy, with its cancel's cause.

    A leg is accepted where it is `Acknowledged` or `PartlyFilled`, so a cancel
    can reach it. Its pair is whole where every leg of its strategy is accepted
    or filled, so a partner in doubt, rejected, lost, abandoned, never sent or
    with a cancel unanswered reads as not accepted. The cause is the newest
    entry of a partner that was not accepted, or the journal's last where none
    has one. The send stage keeps a pair whole by it, and so does a takeover of
    a dead runner's stage. It is asked of a decision's own orders alone, because
    each order of a close goes out and ends on its own.
    """
    by: dict[str, list[str]] = {}
    for leg in legs:
        by.setdefault(leg.strategy, []).append(leg.client_order_id)
    found: list[tuple[str, int]] = []
    for names in by.values():
        orders = {name: view.orders.get(name) for name in names}
        broken = [o for o in orders.values() if o is None or o.state not in _WHOLE]
        if not broken:
            continue
        cause = max(
            (o.entries[-1].seq for o in broken if o is not None and o.entries),
            default=view.through.seq,
        )
        found += [
            (name, cause) for name, o in orders.items() if o is not None and o.state in _CANCELLABLE
        ]
    return found


def _off_version(view: View, fill: int) -> OffVersion:
    """The version of `off.json` that stood as the `outside_fill` at entry `fill` was confirmed."""
    named = view.persons[view.outside_fills[fill].entry.off]
    assert isinstance(named, StrategyOffEntry)  # The fold takes no `outside_fill` naming another.
    return OffVersion(named.off, named.stored_at)


def _viewed(shared: Shared, tries: Tries, *, book: bool = False) -> View:
    try:
        return tries.view(shared.journal.view) if book else tries(shared.journal.view)
    except StoreError as error:
        raise shared.outage(f"the journal could not be read: {code_of(error)}") from None


def _past_words(reading: LossReading) -> str:
    return (
        f"the day's loss of {reading.loss} is past its stop of {reading.bound}, measured from "
        f"the valuation of {reading.session.isoformat()}"
    )


def _past(shared: Shared, reading: LossReading) -> Halt:
    """The halt on a reading past its stop, alarmed before the firing's writes are tried."""
    reason = _past_words(reading)
    return Halt(f"{reason}{_alarm(shared.alerts, LOSS_PAST(reason))}")


def _fired(
    shared: Shared,
    reading: LossReading,
    where: tuple[str, str, datetime],
    reason: str,
    report: Callable[[], None],
) -> Halt:
    """Alarm on a reading past its stop, fire the stop, and give the halt with both.

    The halt is a `PastStop` where the firing is wholly stored.
    """
    halt = _past(shared, reading)
    added = shared.latch.fire(reading, where, reason, report)
    return Halt(f"{halt.reason}{added}") if added else PastStop(halt.reason)


def _counted(book: Book, order: OrderIntent) -> Book:
    """The book with one more open order, as an approved `verdict` would leave it."""
    orders = dict(book.open_orders_by_strategy)
    orders[order.strategy] = (*orders.get(order.strategy, ()), order)
    return replace(book, open_orders_by_strategy=orders)


def _refused(name: str, verdict: Verdict, stop: str) -> str:
    """A refusal in words: the limit, and the figure and its bound where it has them.

    `stop` is the loss stop's state in words, which a refusal on it names.
    """
    if verdict.limit is Limit.STOP:
        return f"the gate refused {name}: {stop}"
    said = f"the gate refused {name} on {verdict.limit}"
    if verdict.value is not None:
        said = f"{said}, at {verdict.value} against its bound of {verdict.bound}"
    return said


def _last(planned: _Planned, minutes: int) -> _Last:
    """A market-on-close order's cutoff, and any other order's session close.

    The gate takes an order up to the close of its decision's session, and a
    broker may hold one sent after it for the next session's open. A quote the
    gate marked at ends it sooner, as `_aged` says.
    """
    session = load_sessions().opened_by(planned.decided_at)
    if planned.order.type == OrderType.MARKET_ON_CLOSE:
        return _Last(to_utc(session.day, BeforeClose(minutes)), "its market-on-close cutoff")
    return _Last(session.close, "its session's close")


def _fault_cause(snapshot: Snapshot, marked: set[InstrumentId]) -> str:
    """The cause a quote fault at an order's own gate check holds the account under.

    It is `quote_aged` where every quote the gate marks passes at the decision's
    own time, so only its age failed since, which the 2026-11-26 ruling on #206
    holds only where every cause holds. Any other is the gate's `quote_fault`.
    """
    for name, quote in snapshot.quotes.items():
        if name in marked and quote_faults(quote, snapshot.decision_at, snapshot.decision_at):
            return QUOTE_FAULT
    return QUOTE_AGED


def _aged(snapshot: Snapshot, marked: set[InstrumentId]) -> list[_Last]:
    """When each quote the gate marked an instrument at is past its written maximum age."""
    return [
        _Last(readable_until(quote), f"when the quote of {name} reaches its maximum age", True)
        for name, quote in snapshot.quotes.items()
        if name in marked
    ]


def _utc(at: object) -> datetime | None:
    """A time in UTC, or `None` for one that is not and for no plain time."""
    if type(at) is not datetime or at.utcoffset() != timedelta(0):
        return None
    return at.astimezone(UTC)


def _doubted_by(answer: _Answer) -> str:
    return f"the order {answer.order.client_order_id} is in doubt: {answer.halt}"


def _differs(order: OrderIntent, ack: Ack) -> list[str]:
    """Each field the broker's copy of the order gives another value, where it sent a copy."""
    found = ack.order
    return [] if found is None else copy_differs(order, found, ack.broker_order_id)


def _contradicts(ack: Ack) -> str | None:
    """How an answer says two things of one order, where it does.

    An order journaled as never sent or as rejected leaves the book, so the next
    order is checked as if the broker had none of it.
    """
    copy = ack.order
    if ack.outcome == Outcome.NOT_SENT:
        if ack.broker_order_id is not None or copy is not None or ack.raw:
            return "its answer says nothing was sent and holds something the broker sent"
    elif ack.outcome == Outcome.REJECTED and copy is not None:
        if copy.state != BrokerState.REJECTED or copy.filled != 0:
            return "its answer says it was rejected and its copy does not"
    elif ack.outcome == Outcome.ACCEPTED and copy is not None:
        if copy.state == BrokerState.REJECTED:
            return "its answer says it was accepted and its copy that it was rejected"
    return None


def _taken(name: str, kind: str) -> str:
    return f"another writer took the number of {name}'s {kind}"


def _stopped(stopping: Stopping) -> Exception:
    return Halt(stopping.reason) if stopping.halts else _Off(stopping.reason)


def copy_differs(
    intent: OrderIntent, copy: BrokerOrder, broker: str | None, known: bool = True
) -> list[str]:
    """Each detail a broker's copy of an order gives another value than its `sending` entry's.

    It is the order path's one comparison of a single copy the broker returns
    for an order against the order the platform sent, which a submit's answer, a
    settling list's row and lookup, and recover's lookup of an order the broker
    no longer lists each run. `core.reconcile` compares the open orders a broker
    lists by fields of its own, because `core` imports nothing of `execution`. It reads the client
    order id, the instrument, the quantity, whose sign is the side, the type, the
    time in force and the broker's id, which is `broker` where `known`, and any
    id the journal takes otherwise. A copy of a broker that keeps a client order
    id and gives none is no match.
    """
    pairs = [
        ("client_order_id", copy.client_order_id, intent.client_order_id),
        ("instrument", copy.instrument, intent.instrument),
        ("qty", copy.qty, intent.qty),
        ("type", copy.type, intent.type),
        ("time_in_force", copy.time_in_force, intent.time_in_force),
    ]
    if known:
        pairs.append(("broker_order_id", copy.broker_order_id, broker))
    else:
        pairs.append(("broker_order_id", is_broker_id(copy.broker_order_id), True))
    return [name for name, one, other in pairs if one != other]


def ended_entry(
    name: str, copy: BrokerOrder, raw: bytes, cut: bool, came: datetime
) -> RejectedEntry | ExpiredEntry | None:
    """The end entry a broker's copy of the order `name` shows it came to, or `None` where none.

    It is the one rule from a copy's state to an order's end, which a lookup of
    an order in doubt and sync's lookup of an order the broker no longer lists
    both run, once each has judged the copy the order's own. An `expired` copy
    comes to `expired` with its filled quantity, and a `rejected` copy with
    nothing filled to `rejected`, since the broker took the order and then
    rejected it. A copy in any other state, a `rejected` one with a fill
    included, comes to none. `raw`, `cut` and `came` are the answer's bytes as
    the journal keeps them and when it came.
    """
    if copy.state is BrokerState.EXPIRED:
        return ExpiredEntry(name, copy.filled, raw, cut, came)
    if copy.state is BrokerState.REJECTED and copy.filled == 0:
        return RejectedEntry(name, "the broker rejected it after it had taken it", raw, cut, came)
    return None


def _working(ack: object) -> bool:
    """Whether a lookup's answer is a copy of the order that shows it working, no cancel pending.

    `cancel_entry` has judged it the order's own copy before this is asked, and
    reads it as a cancel still pending, since a broker may show an order working
    while a cancel it took is on its way.
    """
    if type(ack) is not Ack or ack.outcome is not Outcome.ACCEPTED or ack.order is None:
        return False
    return ack.order.state is BrokerState.WORKING


def later_send(view: View, at: datetime) -> datetime | None:
    """The newest decision after `at` whose send has read the account, or `None` where none has.

    Its plan counts each order the journal holds from that read on. A cancel journaled
    before the read halts that send, as `send._synced` says, and one after it does not.
    """
    read = (
        one.decision_at
        for one in view.reads.values()
        if one.stage == SEND_STAGE and one.decision_at > at
    )
    return max(read, default=None)


def _not_taken_over(view: View, order: OrderRecord, at: datetime) -> str | None:
    """Why a takeover of the stage at `at` cancels this leg no more, or `None` where it does."""
    name = order.intent.client_order_id
    if (later := later_send(view, at)) is not None:
        return (
            f"the order {name} is of the decision at {at.isoformat()}, and the send of the later "
            f"one at {later.isoformat()} has read the account, so its plan may count on that "
            "order, which is not cancelled"
        )
    sent = sum(1 for entry in order.entries if entry.kind == "cancel")
    if sent >= KILL_SWITCH_CANCELS:
        return (
            f"the journal holds {sent} cancels of {name}, which still works, and a takeover sends "
            f"none past {KILL_SWITCH_CANCELS}, so a person settles it by the step for its pair"
        )
    return None


def cancel_entry(
    name: str,
    order: OrderRecord,
    cancel: int,
    ack: object,
    error: str | None,
    at: datetime,
    *,
    lookup: bool = False,
) -> Judged:
    """The entry one answer to a cancel, or one lookup of an order whose cancel is unsettled,
    comes to.

    It is the one rule for both, which the order path's cancel, its lookup and
    the sync all run. The broker's copy decides the entry, not the outcome, and
    never by the submit's rule.

    1. A `cancelled` copy writes `cancelled`, and an `expired` one `expired`,
       where its fills are the journal's. Otherwise each waits for the fills.
    2. A `filled` copy writes a `cancel_answer`, and the fills end the order.
    3. A refusal of the cancel with a `working` copy writes `cancel_refused`,
       before or past the close. A refused lookup with a `working` copy halts as
       rule 6 does, since it says nothing of whether the cancel was refused.
    4. A cancel taken with no copy, or with a `working` or `pending_cancel` copy,
       and any answer, refused or not, with a `pending_cancel` copy, writes a
       `cancel_answer`, since the cancel is pending.
    5. A lost answer, one that is not plain bytes at a UTC time, one past
       `RAW_LIMIT`, and an outcome that settles nothing write a `cancel_answer`,
       and the order is looked up.
    6. No such order, a refusal with no copy, a copy of another order, and a
       copy that says `rejected` or `unknown` write a `cancel_answer` with the
       bytes, and halt, since each contradicts the journal. A lookup refused with
       no copy halts the same way, saying whether the cancel landed is unknown.
    """
    broker = order.broker_order_id
    what = f"the lookup of {name}" if lookup else f"the cancel of {name}"
    what = f"{what}, the broker's {_shown(broker or '')},"

    def answer(
        reason: str,
        raw: bytes | None = None,
        cut: bool = False,
        when: datetime = at,
        *,
        halts: bool = False,
        lost: bool = False,
        unknown: bool = False,
    ) -> Judged:
        entry = CancelAnswerEntry(name, cancel, _text(reason), raw, cut, when)
        said = f"{what} {reason}"
        why = (
            "so whether the cancel landed is unknown"
            if unknown
            else "which contradicts the journal"
        )
        halt = f"{said}, {why}, so the decision halts" if halts else None
        return Judged(entry, said, halt, lost)

    if error is not None or type(ack) is not Ack:
        why = error if error is not None else f"the broker gave a {error_name(type(ack))}"
        return answer(f"has no answer: {why}", lost=True)
    raw, came = _plain(lambda: ack.raw, bytes), _utc(ack.received_at)
    if raw is None or came is None:
        return answer("has an answer that is not plain bytes at a UTC time", lost=True)
    if len(raw) > RAW_LIMIT:
        return answer(
            f"has an answer longer than {RAW_LIMIT} bytes", raw[:RAW_LIMIT], True, came, lost=True
        )
    copy, outcome = ack.order, ack.outcome
    if outcome is Outcome.NOT_FOUND:
        return answer("is answered with no such order", raw, False, came, halts=True)
    if outcome not in (Outcome.ACCEPTED, Outcome.REJECTED):
        if outcome is Outcome.NOT_SENT and not lookup and held_back() is not None:
            # Nothing left, so the order is looked up, and stays `CancelSent` unless that
            # settles it.
            return answer(f"was not sent: {HELD_BACK}", raw, False, came, lost=True)
        return answer(f"is answered {_outcome(outcome)}", raw, False, came, lost=True)
    if copy is None:
        if outcome is Outcome.ACCEPTED:
            return answer("was taken with no copy of the order, so it is pending", raw, False, came)
        return answer(
            "was refused with no copy of the order", raw, False, came, halts=True, unknown=lookup
        )
    if ack.broker_order_id not in (None, broker) or copy_differs(order.intent, copy, broker):
        return answer("is answered with a copy of another order", raw, False, came, halts=True)
    state, filled = copy.state, copy.filled
    if state in (BrokerState.CANCELLED, BrokerState.EXPIRED) and filled != order.filled:
        return answer(
            f"found it {state.value} with {filled} filled, and the journal holds {order.filled}, "
            "so it waits for the fills",
            raw,
            False,
            came,
        )
    if state is BrokerState.CANCELLED:
        entry = CancelledEntry(name, cancel, filled, raw, False, came)
        said = f"{what} found it cancelled" if lookup else f"{what} is confirmed"
        return Judged(entry, said, None, False)
    if state is BrokerState.EXPIRED:
        entry = ExpiredEntry(name, filled, raw, False, came)
        return Judged(entry, f"{what} found it expired", None, False)
    if state is BrokerState.FILLED:
        return answer("found it filled before the cancel, so its fills end it", raw, False, came)
    if state is BrokerState.WORKING and outcome is Outcome.REJECTED and lookup:
        # A refused lookup says nothing of whether the cancel was refused, so it never returns
        # the order from `CancelSent`. A copy that shows the order closed still settles it.
        return answer(
            "is refused, and its copy shows the order working",
            raw,
            False,
            came,
            halts=True,
            unknown=True,
        )
    if state is BrokerState.WORKING and outcome is Outcome.REJECTED:
        reason = "the broker refused the cancel, and the order is still working"
        entry = CancelRefusedEntry(name, cancel, reason, raw, False, came)
        return Judged(entry, f"{what} was refused, and the order is still working", None, False)
    if state in (BrokerState.WORKING, BrokerState.PENDING_CANCEL):
        return answer(f"found it {state.value}, so the cancel is pending", raw, False, came)
    shown = state.value if isinstance(state, BrokerState) else "in no state"
    return answer(f"is answered with a copy that says {shown}", raw, False, came, halts=True)


def row_answer(
    broker: str,
    cancel: int,
    ack: object,
    error: str | None,
    at: datetime,
    *,
    lookup: bool = False,
) -> tuple[RowCancelAnswerEntry, str, bool]:
    """The `row_cancel_answer` one answer to a cancel by the broker's id, or one lookup, comes to.

    It gives the entry, what a person reads, and whether the answer was lost,
    so the id is looked up. The broker's copy decides it, as `cancel_entry`'s
    rule does, and nothing it says moves an order.

    1. A copy of the order under the id that shows it cancelled, expired,
       filled or rejected settles the cancel, since nothing of it is left open.
    2. A copy that shows it working, after a refusal of the cancel, comes to
       `refused`, which leaves the cancel pending no more, since the broker has
       said no. A refused lookup says nothing of the cancel, so it comes to
       `open`, as every case below does.
    3. A copy that shows it working or waiting on a cancel, or a cancel taken
       with no copy, says the cancel is pending.
    4. A lost answer, one that is not plain bytes at a UTC time, one past
       `RAW_LIMIT`, and an outcome that settles nothing are lost, and the id is
       looked up.
    5. No such order, a refusal with no copy, a copy of another id and a copy in
       no state settle nothing, and the pass names them.
    """
    what = f"the {'lookup' if lookup else 'cancel'} of the broker's {_shown(broker)} by its id"

    def entry(
        reason: str,
        raw: bytes | None = None,
        cut: bool = False,
        when: datetime = at,
        outcome: str = "open",
        lost: bool = False,
    ) -> tuple[RowCancelAnswerEntry, str, bool]:
        record = RowCancelAnswerEntry(cancel, outcome, _text(reason), raw, cut, when)
        return record, f"{what} {reason}", lost

    if error is not None or type(ack) is not Ack:
        why = error if error is not None else f"the broker gave a {error_name(type(ack))}"
        return entry(f"has no answer: {why}", lost=True)
    raw, came = _plain(lambda: ack.raw, bytes), _utc(ack.received_at)
    if raw is None or came is None:
        return entry("has an answer that is not plain bytes at a UTC time", lost=True)
    if len(raw) > RAW_LIMIT:
        return entry(
            f"has an answer longer than {RAW_LIMIT} bytes", raw[:RAW_LIMIT], True, came, lost=True
        )
    copy, said = ack.order, ack.outcome
    if said is Outcome.NOT_FOUND:
        return entry("is answered with no such order", raw, False, came)
    if said not in (Outcome.ACCEPTED, Outcome.REJECTED):
        if said is Outcome.NOT_SENT and not lookup and held_back() is not None:
            return entry(f"was not sent: {HELD_BACK}", raw, False, came, lost=True)
        return entry(f"is answered {_outcome(said)}", raw, False, came, lost=True)
    if copy is None:
        if said is Outcome.ACCEPTED:
            return entry("was taken with no copy of the order, so it is pending", raw, False, came)
        return entry("was refused with no copy of the order", raw, False, came)
    if ack.broker_order_id not in (None, broker) or copy.broker_order_id != broker:
        return entry("is answered with a copy of another order", raw, False, came)
    state = copy.state
    if state in _ENDED_COPY:
        return entry(
            f"found it {state.value}, so nothing of it is open", raw, False, came, "settled"
        )
    if state is BrokerState.WORKING and said is Outcome.REJECTED and not lookup:
        return entry("was refused, and the order is still working", raw, False, came, "refused")
    if state in (BrokerState.WORKING, BrokerState.PENDING_CANCEL):
        return entry(f"found it {state.value}, so the cancel is pending", raw, False, came)
    shown = state.value if isinstance(state, BrokerState) else "in no state"
    return entry(f"is answered with a copy that says {shown}", raw, False, came)


def _outcome(outcome: object) -> str:
    return outcome.value if isinstance(outcome, Outcome) else "no outcome"


def _shown(broker_order_id: str) -> str:
    """A broker's id as an alarm shows it, where it is one the journal would take."""
    return broker_order_id if is_broker_id(broker_order_id) else "id the journal refuses"


def _text(reason: str) -> str:
    """A reason the codec can write. A lone surrogate has no form, so it is escaped."""
    return reason.encode("utf-8", "backslashreplace").decode()
