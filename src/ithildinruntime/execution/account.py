"""One broker account, as the execution worker holds it for its whole life.

The worker builds one `Account` and keeps it across decisions, because a cold
view of a long journal is slow and because the account keeps each answer the
journal has not taken. `path` gives the `OrderPath` for one decision's broker.
`broker_at` builds that broker from a run's builder, and where the builder is
`Drilled`, names the faults blob that shaped it in the decision's headers.

A stage reads the journal through `view`, and reads the day's loss of a
decision that has halted through `loss`, with no broker. It reads the clock's
time for a quote's judge through `judged`, so every judged read in execution
follows one rule and `measured` is held in one place. It adds what the
broker said of an order, the send stage its plan, a record the broker booked or
what the platform did not send through `record`, which takes the thirteen kinds a
stage or a contract-suite run may write and no entry of the path's own.

Nothing here raises while it is built. A worker whose start raises is restarted
by the host and read by no person, so an account that cannot be used halts each
call with the reason instead.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from datetime import datetime
from typing import Protocol, runtime_checkable

from ithildinruntime.core import (
    Alarm,
    Alerts,
    BlobRef,
    BlobStore,
    Broker,
    Clock,
    ClockRead,
    Halt,
    LossReading,
    Mode,
    Retry,
    RiskGate,
    Storage,
    StoreError,
    StrategyConfig,
    SwitchUnreadable,
    caps_key,
    find_in,
    holds,
    read_kill_switch,
)
from ithildinruntime.core.broker_step import site_step
from ithildinruntime.journal import (
    BreakerReleaseEntry,
    CloseEntry,
    DecisionEntry,
    DisputedFillEntry,
    ExpiredEntry,
    FillEntry,
    Journal,
    OutsideRecordEntry,
    ReadEntry,
    RejectedEntry,
    SuiteEndEntry,
    SuiteEntry,
    SwitchDoneEntry,
    UnmatchedFillEntry,
    UnmatchedOrderEntry,
    UnmatchedRecordEntry,
    View,
    kind_of,
)

from .breaker import Breakers
from .controls import Controls
from .holds import held, holding_keys, journal_holds
from .latch import Latch
from .lease import AccountLease, Holder
from .matched import MatchAge, NewestMatch
from .order_path import (
    UNSENT,
    Named,
    OrderPath,
    Shared,
    Unread,
    Unstored,
    alarm_of,
    judged,
    quietly,
    read_loss,
)
from .outside_pull import OutsidePulls
from .patience import Patience, Tries, code_of
from .runner import Runner

__all__ = ["Account", "Drilled", "StageRecord", "broker_at"]


@runtime_checkable
class Drilled(Protocol):
    """A run's builder of brokers that says which faults blob shaped each broker it builds.

    Shadow's is one: it reads the run's faults blob at each build, and a
    blob that names faults shapes how its simulated broker answers.
    """

    def __call__(self, at: datetime) -> Broker: ...

    def drilled(self, at: datetime) -> tuple[Broker, BlobRef | None]:
        """The broker for the decision at `at`, and the faults blob read for it, or `None`."""
        ...


def broker_at(
    brokers: Callable[[datetime], Broker], at: datetime, names: Callable[[BlobRef], None]
) -> Broker:
    """The broker `brokers` builds for the decision at `at`, naming any faults blob it read.

    `names` is the decision's, so the blob's key and SHA-256 go in every header
    the decision writes from then on, as each input's do.
    """
    if not isinstance(brokers, Drilled):
        return brokers(at)
    broker, ref = brokers.drilled(at)
    if ref is not None:
        names(ref)
    return broker


# What a stage may record: a read of the broker, what it says became of an order, a plan, a
# record the broker booked, what the platform did not send, and the kill switch's cancels done.
StageRecord = (
    ReadEntry
    | FillEntry
    | DisputedFillEntry
    | ExpiredEntry
    | RejectedEntry
    | DecisionEntry
    | CloseEntry
    | OutsideRecordEntry
    | UnmatchedRecordEntry
    | UnmatchedFillEntry
    | UnmatchedOrderEntry
    | SwitchDoneEntry
    | SuiteEntry
    | SuiteEndEntry
)


def _holder(writer: str, release: str | None, run: str | None, runner: Runner | None) -> Holder:
    """The lease's holder: the handler, its release and run, and its runner where it is whole."""
    if runner is None or not runner.whole:
        return Holder(writer, release=release, run=run)
    return Holder(
        writer,
        release=release,
        run=run,
        vm=runner.vm,
        boot=runner.boot,
        container=runner.container,
        restart_count=runner.restart_count,
    )


# Each "could not be sent" a pull's words may carry, one per page.
_UNSENT = re.compile(re.escape(UNSENT) + r"[^.]*")


def joined(halt: Halt, words: str) -> None:
    """Add the words of a pull that did not land to `halt`, unless it holds them already.

    Words that differ only in saying a page could not be sent are the same
    words, for each pull they name, and words naming one more pull are new.
    The halt keeps its type, so its caller raises it as it was: `outside_pull`.
    """
    if words and _UNSENT.sub("", words) not in _UNSENT.sub("", halt.reason):
        halt.reason += words
        halt.args = (halt.reason,)


class Account:
    """The journal of one account, what its paths share, and the answers it still owes the journal.

    `account` is the platform's alias, never the broker's number. `writer` is
    drawn afresh for this `Account`, as `Journal` says, and names every handler
    that takes the account's lease. `gate` is the one risk gate, and `pause`
    waits between two tries of a store. `measured` is whether the clock is
    measured against the time servers, false for a backtest alone, and has no
    default, as `order_path.judged` says. `release` and `run` are what the
    lease's holder records of the process, and so is `runner` where the host
    handed in every fact of it. `caller` gives the ARN STS names the process's
    login by, and only an `Account` given one pulls the kill switch for an
    order or fill it did not send, as `outside_pull` says. A backtest and a
    replay pass none, since neither stores a switch any process reads. `matched`
    gives the newest match record, whose age stops every new order past its
    bound, and is `None` where no supervisor keeps one.
    """

    def __init__(
        self,
        store: BlobStore,
        storage: Storage,
        account: str,
        writer: str,
        gate: RiskGate,
        clock: Clock,
        alerts: Alerts,
        retry: Retry,
        pause: Callable[[float], None],
        measured: bool,
        release: str | None = None,
        run: str | None = None,
        mode: Mode | str | None = None,
        runner: Runner | None = None,
        breakers: Breakers | None = None,
        caller: Callable[[], str] | None = None,
        matched: NewestMatch | None = None,
    ) -> None:
        self.alias = account
        self._mode = mode
        self._clock = clock
        self._pause = pause
        self._measured = measured
        self._shared: Shared | Halt
        count = None if breakers is None else breakers.store.record
        patience = Patience(clock, retry, pause, count)
        try:
            journal = Journal(store, account, writer)
            lease = AccountLease(store, account, clock)
        except ValueError:
            self._shared = Halt(f"the account {account!r} is no alias a journal is kept under")
        else:
            named = Named(alerts, account)
            lock = threading.Lock()
            pulls = None
            if caller is not None:
                pulls = OutsidePulls(store, account, clock, caller, lambda a: alarm_of(named, a))
            self._shared = Shared(
                account=account,
                store=store,
                storage=storage,
                journal=journal,
                gate=gate,
                clock=clock,
                alerts=named,
                patience=patience,
                controls=Controls(
                    store,
                    account,
                    holding_keys(storage, account),
                    None
                    if matched is None
                    else MatchAge(matched, clock, lambda a: alarm_of(named, a)),
                ),
                unstored=Unstored(journal, named, patience, storage.owner_step),
                latch=Latch(account, journal, store, storage, patience, clock, lock),
                lease=lease,
                holder=_holder(writer, release, run, runner),
                measured=measured,
                lock=lock,
                breakers=breakers,
                pulls=pulls,
            )

    def pause(self, seconds: float) -> None:
        """Wait `seconds` with the pause between two tries of a store, which no stop ends.

        It is `time.sleep` in production, and a test's clock's `wait`.
        """
        self._pause(seconds)

    def clock(self) -> Clock:
        """The clock this account stamps its entries by, `sending`'s `sent_at` included."""
        return self._clock

    @property
    def name(self) -> str:
        """The account's name, as a command a page gives names it."""
        return self._held().account

    def site(self, step: str) -> str:
        """`step`, a person's step at the broker's site, or on shadow, one saying it has none."""
        return site_step(self._mode, step) if self._mode is not None else step

    def path(
        self,
        broker: Broker,
        report: Callable[[], None],
        *,
        clocks: Callable[[str, ClockRead], BlobRef] | None = None,
    ) -> OrderPath:
        """The order path for one decision's broker, calling `report` as it works.

        `clocks` stores each read of the broker's clock under its order's name,
        and a path built without it sends no new order.
        """
        return OrderPath(self._shared, broker, report, clocks=clocks)

    def loss(
        self,
        where: tuple[str, str, datetime],
        strategies: tuple[StrategyConfig, ...],
        report: Callable[[], None],
        *,
        after: str,
        unread: bool = False,
    ) -> tuple[LossReading, ...]:
        """The day's loss of a decision that has halted, read with no broker: `read_loss`.

        `where` is the decision's deployment, run and time, and `after` names
        why it halted. An account that cannot be used raises `Unread`, so it
        fires nothing.
        """
        if isinstance(self._shared, Halt):
            raise Unread(self._shared.reason)
        return read_loss(
            self._shared, quietly(report), where, strategies, after=after, unread=unread
        )

    def judged(self) -> datetime:
        """The clock's time from one reading judged first, or `ClockFault`: `order_path.judged`.

        It reads through the paths' `Shared` where the account can be used, so
        `measured` is read from one place. An account that cannot be used still
        judges, so a decision on it halts on the clock where the clock is at
        fault.
        """
        if isinstance(self._shared, Halt):
            return judged(self._clock, self._measured)
        return self._shared.judged()

    def view(self, report: Callable[[], None], *, book: bool = False) -> View:
        """One consistent reading of the journal, which halts and alarms on a store that is down.

        A caller about to read the book passes `book`, and its view is tried
        again while the store leaves an owner's blob unread. No other caller
        waits on that blob, so a cancel, or a pull of the kill switch still
        owed, goes out at once.
        """
        shared = self._held()
        tries = shared.patience.tries(quietly(report))
        try:
            return tries.view(shared.journal.view) if book else tries(shared.journal.view)
        except StoreError as error:
            raise shared.outage(f"the journal could not be read: {code_of(error)}") from None

    def glance(self) -> View:
        """One reading of the journal for a check that runs beside the stages and may stop none.

        It is tried as `view` is. A store that does not answer raises its own
        `StoreError`, counts on no breaker and sends no alarm, and an answer
        clears no count.
        """
        shared = self._held()
        return shared.patience.uncounted().tries(lambda: None)(shared.journal.view)

    def booked(self, view: View, report: Callable[[], None]) -> View:
        """`view`, or a new one where the store left an owner's blob its book waits on unread."""
        return view if view.unread is None else self.view(report, book=True)

    def record(self, view: View, record: StageRecord, report: Callable[[], None]) -> View:
        """Add one record on `view`, and return the view after it.

        It is built once and resent unchanged. Another writer's entry at that
        number raises `NumberTaken`, for the caller to view again and decide
        again, and an entry the fold refuses halts with nothing stored.
        """
        if not isinstance(record, StageRecord):
            raise TypeError(f"a stage does not record a {kind_of(record)}")
        shared = self._held()
        at, tries = shared.clock.now(), shared.patience.tries(quietly(report))
        try:
            _, after = tries(lambda: shared.journal.record(view, record, at))
        except StoreError as error:
            what = f"a {kind_of(record)} was not stored in the journal"
            step = shared.lost_entry(record, view)
            raise shared.outage(f"{what}: {code_of(error)}{step}") from None
        return after

    def hold(self, cause: str, at: datetime, reason: str, report: Callable[[], None]) -> str:
        """Hold the account on a fault of `cause` at the decision `at`, as `holds.hold` says.

        It returns the words the fault's halt adds, and never raises. An account
        that cannot be used halts every call already, so it holds nothing.
        """
        if isinstance(self._shared, Halt):
            return ""
        return self._shared.hold(cause, at, reason, quietly(report))

    def journal_holds(self, view: View, report: Callable[[], None]) -> bool:
        """Journal a `hold` entry for each of the account's halts that `view` names none of.

        It says whether it journaled any, so the caller views the journal again.
        A store that does not answer halts and alarms, as a view does.
        """
        shared = self._held()
        tries = shared.patience.tries(quietly(report))
        try:
            return journal_holds(
                shared.store, shared.journal, shared.clock, shared.account, view, tries
            )
        except StoreError as error:
            what = f"the account's halts could not be listed to journal them: {code_of(error)}"
            raise shared.outage(what) from None

    def pull_first(self, halt: Halt, report: Callable[[], None], said: str = "") -> None:
        """Make each pull still owed before `halt` stops a decision: `outside_pull`.

        Recover and the read after the close call it where they halt before
        their own pull, so a missing input, a breaker or a missing broker cannot
        leave an outside order resting. It reads the journal with the account's
        patience and no page, so a store that is down sends no second page, and
        the next sync pass or the next decision's recover makes the pull. The
        words of a pull that did not land join `halt`'s reason, since its page
        may not be sent and the halt is then the only place that gives the pull
        by hand. `halt` keeps its type, so the caller raises it as it was.

        `said` holds the words of an earlier pull in the same attempt. They join
        `halt` only where the journal cannot be read again, since a read that
        answers shows whether that pull has landed since.
        """
        try:
            shared = self._held()
            view = shared.patience.tries(quietly(report))(shared.journal.view)
        except (StoreError, Halt):
            joined(halt, said)
            return
        if not view.unmatched:
            return
        try:
            words = self.pull_owed(view, report)
        except Halt as failed:
            words = f". {failed.reason}"
        joined(halt, words)

    def pull_owed(self, view: View, report: Callable[[], None]) -> str:
        """Pull the kill switch for each unmatched order or fill `view` owes: `outside_pull`.

        It gives the words a halt adds for each pull that did not land.
        """
        return self._held().pull_owed(view, quietly(report))

    def switched(self, report: Callable[[], None]) -> str | None:
        """`"pulled"`, the reason the account's kill switch could not be read, or `None`.

        Any answer but no such blob reads as pulled, by `core.read_kill_switch`,
        as the supervisor's own read of it says.
        """
        shared = self._held()
        try:
            found = read_kill_switch(shared.store, shared.account, self.tries(report))
        except SwitchUnreadable as unread:
            # The error's type alone, since a store's own words reach no page.
            return f"kill switch unreadable: {type(unread.error).__name__}"
        return None if found is None else "pulled"

    def tries(self, report: Callable[[], None]) -> Tries:
        """The account's patience with a store, calling `report` between tries."""
        return self._held().patience.tries(quietly(report))

    def alarm(self, alarm: Alarm, report: Callable[[], None]) -> str:
        """Send one alarm that names the account, and say what a halt adds where it could not.

        One that could not be sent is tried again at each later settle, the
        worker's last one included, which names it where it is still owed.
        """
        if self._held().unstored.alarm(alarm, quietly(report)):
            return ""
        return ". The alarm could not be sent, and is tried again at the next stage's start"

    def unsent(self) -> tuple[str, ...]:
        """The reason of each alarm this process owes, which the channel would not take."""
        return () if isinstance(self._shared, Halt) else self._shared.unstored.unsent()

    def settle(self, report: Callable[[], None], *, stop: bool = False) -> None:
        """Store each entry the journal has not taken, or halt naming each still owed.

        An alarm about one that could not be sent is tried again here too, and
        never halts.

        Each stage's handler calls it before its first view of the journal. An
        order a lookup leaves in doubt halts recover, so an answer held back
        until the next send would never be written. It leaves the loss stop's
        firing to the order path's settle before each send, hold, ask and loss,
        so a blob S3 will not take holds up no read of the broker. `stop`
        completes the firing too, as the worker's last settle does, whose
        failure joins the entries'.
        """
        held = self._held()
        if stop:
            held.settle(quietly(report))
        else:
            held.unstored.settle(quietly(report))

    def breakers(
        self,
        at: datetime,
        probe: Callable[[], object],
        report: Callable[[], None],
        *,
        hold: bool,
    ) -> None:
        """Refuse new work at the decision `at` while a breaker is open: `Breakers.check`.

        `probe` makes one read of the broker. `hold` is whether a refusal asks
        whether the account holds. A process built with no breakers, such as a
        replay, refuses nothing.
        """
        shared = self._held()
        if shared.breakers is not None:
            shared.breakers.check(at, _Ledger(shared, quietly(report)), probe, hold=hold)

    def unstored(self) -> tuple[str, ...]:
        """Each entry this process holds that the journal has not taken, a firing included."""
        if isinstance(self._shared, Halt):
            return ()
        held = tuple(
            f"the loss stop's firing {entry.firing}, which the journal has not taken"
            for entry in self._shared.latch.held()
        )
        return (*self._shared.unstored.names(), *held)

    def _held(self) -> Shared:
        if isinstance(self._shared, Halt):
            raise Halt(self._shared.reason)
        return self._shared


class _Ledger:
    """What a breaker's check reads and writes for one stage's call, over the account's `Shared`."""

    def __init__(self, shared: Shared, report: Callable[[], None]) -> None:
        self._shared = shared
        self._report = report

    def _tries(self, once: bool) -> Tries:
        patience = self._shared.patience
        return patience.once(self._report) if once else patience.tries(self._report)

    def view(self, once: bool) -> View:
        return self._tries(once)(self._shared.journal.view)

    @property
    def writer(self) -> str:
        return self._shared.journal.writer

    def append(self, view: View, entry: BreakerReleaseEntry) -> None:
        shared = self._shared
        at, tries = shared.clock.now(), self._tries(False)
        tries(lambda: shared.journal.record(view, entry, at))

    def hold(
        self,
        cause: str,
        at: datetime,
        reason: str,
        force: str | None,
        once: bool,
        lost: str | None = None,
    ) -> tuple[bool, str]:
        shared = self._shared
        return held(
            shared.store,
            shared.storage,
            shared.journal,
            shared.clock,
            shared.alarm,
            shared.account,
            cause,
            at,
            reason,
            self._tries(once),
            force,
            lost,
        )

    def probe_store(self) -> None:
        # One read with no retry, which a missing blob answers as well as a stored one.
        find_in(self._shared.store.get)(caps_key(self._shared.account))

    def holding(self, cause: str) -> bool:
        shared, tries = self._shared, self._tries(False)
        return holds(
            lambda k: tries(lambda: find_in(shared.store.get)(k)), shared.account, cause
        ).holds
