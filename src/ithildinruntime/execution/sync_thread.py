"""Execution's sync thread: journal the broker's fills about once a minute between decisions.

A market order is journaled `Acknowledged`, and becomes `Filled` only when a
stage reads the broker's fills. Without this thread only recover, the send
stage and the read after the close read them, so a decision's fill would reach
the journal at the next decision's recover. The outcome match judges a day
order within minutes of its decision, so the fill has to reach the journal
sooner. `OrderPath` is the only holder of a broker, so the thread lives in
execution, beside the receive loop, as execution's start does.

One pass goes in these steps, and a pass that finds nothing new writes nothing.

1. **It finds its span.** It reads the newest decision whose time has passed,
   and runs only once that decision's send result is stored, and only before
   the next decision, or before the session's close after its last. Before the
   session's first send result, and from the close until the run ends, it
   skips. Each bound has a reader that would halt on an entry written across
   it: the send stage halts on any entry but a read between recover's book and
   its own read, the replay copies the journal only up to the decision's time,
   and the read after the close reconciles.
2. **It never crosses the next decision.** It starts only where one pass at
   its limits, `PASS_LIMIT`, ends before the next decision, and no write or
   lookup starts within `NEAR` of it, or where it could end past the pass's
   limit. So every entry it writes lands in the journal before the next
   decision, a write retried to its limit included. A pass that meets the
   next decision stops, and the next reader reads the rest.
3. **It skips while an order is `Sending` or `InDoubt`**, which `journal_read`
   could neither map a broker row to nor keep as unmatched.
4. **It builds its own path**, from the lenient brokers the kill switch uses,
   so a drill's faults blob shadow refuses does not also stop it. On paper
   that reads the broker key once a pass.
5. **It reads the broker with `read_broker`** from the time `fills_since`
   gives, and takes the journal's view after that read, so a cancel journaled
   between the two does not halt it.
6. **It journals nothing where the read changes nothing**, as `sync.changes`
   says. Otherwise it stores the read under `SYNC_STAGE` at the pass's own
   time, as `core.sync_capture_key` builds the key, and journals it through
   `sync.journal_read`, whose `read` entry names that capture before any value
   in it changes the journal. Its lookups are stored the same way, so the
   replay counts none of them as a decision's own. It compares no holdings.

A pass that skips, finds nothing new, or stops near the next decision has
finished. So has one whose only halt is a hold the journal already holds, such
as an unmatched entry, whose own page is the one page. Any other halt, such as
a fill in dispute or a broker that did not answer, has not, and journals
nothing past its `read` entry. The next recover meets the same answer and halts
that decision. `SyncWatch` pages once no pass has finished for
`ALARM_AFTER` seconds, naming the last pass's halt, on the receive loop's
ticker.

Two instances of execution run all day on shadow and paper, so two threads run
at once. They journal nothing twice, because a writer that finds an entry's
number taken views the journal again, and a lookup that finds its answer held
journals nothing more.
"""

from __future__ import annotations

import sys
import textwrap
import threading
import traceback
from collections.abc import Callable
from datetime import datetime, timedelta

from ithildinruntime.core import (
    SEND_STAGE,
    SYNC_STAGE,
    AccountRead,
    Alarm,
    Broker,
    Clock,
    Halt,
    StageKind,
    StageRun,
    Storage,
    error_name,
    load_sessions,
    result_key,
    sync_capture_key,
)
from ithildinruntime.journal import DOUBTFUL, View

from .account import Account, broker_at
from .alarms import SYNC_LATE
from .recover import fills_since
from .sync import WRITE_LIMIT, Keep, changes, journal_read, read_broker

__all__ = [
    "ALARM_AFTER",
    "FORMAT",
    "INTERVAL",
    "NEAR",
    "PASS_LIMIT",
    "READ_LIMIT",
    "SyncPass",
    "SyncThread",
    "SyncWatch",
]

# The format of the files a pass stores, the broker's read and each lookup.
FORMAT = 1
# How long the thread waits between passes, in seconds, unless its worker stores a send result.
INTERVAL = 60.0
# The longest a pass runs, from its start to its last write. It starts only where this much time
# is left before the next decision, and starts no step that could end past it.
PASS_LIMIT = timedelta(seconds=240)
# No write to the journal and no lookup starts within this long of the next decision.
NEAR = timedelta(seconds=60)
# The longest a pass's reads run at their limits before it writes anything: the send result and
# the journal's view, each a read of the store retried to its deadline with one try's overrun,
# and the broker's build and its five reads, each within its own deadline.
_BROKER_CALL = timedelta(seconds=20)
READ_LIMIT = 2 * WRITE_LIMIT + 6 * _BROKER_CALL + WRITE_LIMIT
# How long after the last finished pass the alarm pages, in seconds: the interval, one pass at its
# limit, and a minute to spare. `tests/test_sync_thread.py` pins that it stays above that sum.
ALARM_AFTER = 360.0
# How often the alarm is sent again while no pass finishes. The forwarder pages once per cause
# and repeats at its own interval, so this only keeps the cause fresh.
_RESEND = 60.0


class _Near(Halt):
    """A pass that met the next decision, which stops there and counts as finished."""


class _Stopping(Exception):
    """The process is ending, so the pass stops between two steps."""


class _Guard:
    """The bounds one pass holds before each step, as the module docstring's step 2 says."""

    def __init__(
        self, clock: Clock, started: datetime, bound: datetime, ending: Callable[[], bool]
    ) -> None:
        self._clock = clock
        self._started = started
        self._bound = bound
        self._ending = ending

    def __call__(self, limit: timedelta) -> None:
        """Raise unless a step that takes up to `limit` may start now."""
        if self._ending():
            raise _Stopping()
        now = self._clock.now()
        if now + max(limit, NEAR) > self._bound:
            raise _Near(
                f"the sync thread stopped within {NEAR.total_seconds():.0f} seconds of "
                f"{self._bound.isoformat()}, and the next reader reads the rest"
            )
        if now + limit > self._started + PASS_LIMIT:
            raise Halt(
                f"the sync thread's pass reached its limit of {PASS_LIMIT.total_seconds():.0f} "
                "seconds before it journaled what it read, so the reads of the broker or the "
                "store are slow, and the next pass reads again"
            )


class SyncPass:
    """One pass of the sync thread, which `SyncThread` runs about once a minute.

    `brokers` builds the broker for a decision's time, as the kill switch's
    lenient builder does, or is the `Halt` that says why this run has none.
    `decisions` are the plan's decision times. A pass returns what it did, and
    raises `Halt` where it did not finish, as the module docstring says.
    """

    def __init__(
        self,
        account: Account,
        brokers: Callable[[datetime], Broker] | Halt,
        storage: Storage,
        clock: Clock,
        *,
        decisions: tuple[datetime, ...],
        deployment: str,
        run: str,
        release: str,
        config_hashes: dict[str, str],
    ) -> None:
        self._account = account
        self._brokers = brokers
        self._storage = storage
        self._clock = clock
        self._decisions = tuple(sorted(decisions))
        self._deployment = deployment
        self._run_name = run
        self._run = StageRun(
            storage,
            format=FORMAT,
            stage=SYNC_STAGE,
            kind=StageKind.CAPTURING,
            deployment=deployment,
            run=run,
            release=release,
            config_hashes=config_hashes,
        )

    def __call__(self, ending: Callable[[], bool] = lambda: False) -> str:
        try:
            return self._pass(ending)
        except _Near as near:
            return f"stopped: {near.reason}"

    def _pass(self, ending: Callable[[], bool]) -> str:
        if isinstance(self._brokers, Halt):
            # Recover halts every decision of such a run and pages, so the sync adds no page.
            return f"skipped: this run has no broker, since {self._brokers.reason}"
        started = self._clock.now()
        span = self._span(started)
        if isinstance(span, str):
            return f"skipped: {span}"
        at, bound = span
        if started + PASS_LIMIT > bound:
            return f"skipped: a pass could not end before {bound.isoformat()}"
        guard = _Guard(self._clock, started, bound, ending)
        account, report = self._account, _quiet
        guard(WRITE_LIMIT)
        key = result_key(self._deployment, self._run_name, at, SEND_STAGE)
        if self._storage.read_result(key, at) is None:
            return f"skipped: {key} is not stored"
        guard(WRITE_LIMIT)
        before = account.view(report)
        if doubtful := _doubtful(before):
            return f"skipped: the order {doubtful} may be with the broker under no id"
        guard(READ_LIMIT - 2 * WRITE_LIMIT)
        decision = self._run.decision(at, report)
        path = account.path(broker_at(self._brokers, at, decision.names), report)
        read = read_broker(path, fills_since(before))
        view = account.view(report)
        if doubtful := _doubtful(view):
            return f"skipped: the order {doubtful} may be with the broker under no id"
        if short := read.short:
            raise Halt(
                f"the broker's {', '.join(short)} did not come whole, so the sync thread "
                "journaled nothing"
            )
        if view.disputes:
            # A fill in dispute halts every reader of the book, and no pass finishes past it.
            _ = view.book
        if not changes(view, read):
            return "quiet"
        guard(2 * WRITE_LIMIT)

        def key_of(name: str) -> Callable[[int], str]:
            return lambda n: sync_capture_key(
                self._deployment, self._run_name, at, started, name, n
            )

        ref = decision.fresh(key_of("account"), AccountRead, read).ref
        try:
            journal_read(
                account,
                path,
                view,
                ref,
                read,
                stage=SYNC_STAGE,
                at=at,
                clock=self._clock,
                keep=Keep(decision, key_of("lookup")),
                report=report,
                guard=guard,
            )
        except _Near:
            raise
        except Halt as halt:
            if _held_only(account, halt):
                return f"journaled {ref.key}, and the account is held: {halt.reason}"
            raise
        return f"journaled {ref.key}"

    def _span(self, now: datetime) -> tuple[datetime, datetime] | str:
        """The newest decision at or before `now` and the time the pass must end before, or why
        none."""
        passed = [at for at in self._decisions if at <= now]
        if not passed:
            return "no decision's time has passed"
        at = passed[-1]
        close = load_sessions().opened_by(at).close
        if now >= close:
            return f"the session closed at {close.isoformat()}"
        later = [d for d in self._decisions if d > at]
        return at, min(later[0], close) if later else close


def _doubtful(view: View) -> str | None:
    for name, order in sorted(view.live.items()):
        if order.state in DOUBTFUL:
            return name
    return None


def _held_only(account: Account, halt: Halt) -> bool:
    """Whether `halt` is the book's halt on a hold the journal holds, with no fill in dispute."""
    try:
        view = account.view(_quiet)
    except Halt:
        return False
    if view.disputes:
        return False
    try:
        _ = view.book
    except Halt as book:
        return book.reason == halt.reason
    return False


def _quiet() -> None:
    """The thread runs on no handler's thread, so nothing reads its progress."""


class SyncWatch:
    """When the sync thread last finished a pass, and the page once it has not for too long.

    `alarm` sends a page. `instance` names this execution instance, so two
    instances page apart. The receive loop calls `tick` on its ticker with its
    own `timer.monotonic()`, so the watch measures on the loop's clock and the
    thread needs none of its own.
    """

    def __init__(self, alarm: Callable[[Alarm], object], instance: str, owner_step: str) -> None:
        self._alarm = alarm
        self._instance = instance
        self._owner_step = owner_step
        self._lock = threading.Lock()
        self._finished = 0
        self._halt: str | None = None
        self._seen = -1
        self._since: float | None = None
        self._paged: float | None = None

    def finished(self) -> None:
        """A pass finished, so the watch counts from now."""
        with self._lock:
            self._finished += 1
            self._halt = None

    def halted(self, reason: str) -> None:
        """A pass did not finish, for `reason`, which the next page names."""
        with self._lock:
            self._halt = reason

    def tick(self, now: float) -> None:
        """Page where no pass has finished for `ALARM_AFTER` seconds, and again each minute."""
        with self._lock:
            finished, halt = self._finished, self._halt
        if finished != self._seen or self._since is None:
            self._seen, self._since, self._paged = finished, now, None
            return
        if now - self._since < ALARM_AFTER:
            return
        if self._paged is not None and now - self._paged < _RESEND:
            return
        self._paged = now
        minutes = int((now - self._since) // 60)
        last = (
            f"The last pass halted: {halt}"
            if halt is not None
            else "No pass has ended, so the thread may have died or be stuck in one call"
        )
        self._alarm(
            SYNC_LATE(
                f"execution's sync thread on {self._instance} has finished no pass for "
                f"{minutes} minutes. {last}. Fills now wait for the next recover, so the outcome "
                "match may halt a strategy whose order filled. Read the halt this page names. A "
                "thread that died left its traceback in the host's journal, under execution's "
                "unit, and a restart of this instance's execution unit starts it again. A halt "
                "on the broker's answer waits for the next recover, which halts that decision. "
                f"The owner's step: {self._owner_step}",
                scope=self._instance,
            )
        )


class SyncThread:
    """The sync thread's loop: one pass, then a wait of `interval` seconds or until woken.

    `wait` waits up to its seconds, or until `wake` is called or the process
    ends, and says whether the process is ending. `ending` says the process is
    ending, which the pass checks between its steps. So a test drives the
    thread with no real wait.
    """

    def __init__(
        self,
        sync: Callable[[Callable[[], bool]], str],
        watch: SyncWatch,
        *,
        wait: Callable[[float], bool],
        ending: Callable[[], bool],
        interval: float = INTERVAL,
    ) -> None:
        self._sync = sync
        self._watch = watch
        self._wait = wait
        self._ending = ending
        self._interval = interval

    def run(self) -> None:
        """Run passes until the process ends, catching every error a pass did not expect."""
        while not self._ending():
            try:
                self._sync(self._ending)
            except _Stopping:
                return
            except Halt as halt:
                self._watch.halted(halt.reason)
            except Exception as error:
                # Its traceback goes to the host's journal, each line behind a mark, as the kill
                # switch's does, since a page carries no error's own words.
                told = "".join(traceback.format_exception(error))
                sys.stderr.write(textwrap.indent(told, "| ", lambda line: True))
                self._watch.halted(
                    f"the pass raised {error_name(error)}, whose traceback is in the host's "
                    "journal, under execution's unit"
                )
            else:
                self._watch.finished()
            if self._wait(self._interval):
                return
