"""Execution's sync thread: journal the broker's fills about once a minute between decisions.

A market order is journaled `Acknowledged`, and becomes `Filled` only when a
stage reads the broker's fills. Without this thread only recover, the send
stage and the read after the close read them, so a decision's fill would reach
the journal at the next decision's recover. The outcome match judges a day
order within minutes of its decision, so the fill has to reach the journal
sooner. `OrderPath` is the only holder of a broker, so the thread lives in
execution, beside the receive loop, as execution's start does.

One pass goes in these steps, and a pass that finds nothing new writes nothing
but a pull of the kill switch still owed, as `outside_pull` says.

1. **It finds its span.** It reads the newest decision whose time has passed,
   and runs only once that decision's send result is stored, and only before
   the next decision, or before the session's close after its last. Before the
   session's first send result, and from the close until the run ends, it
   skips. Each bound has a reader that would halt on an entry written across
   it: the send stage halts on an entry between recover's book and its own
   read unless it is a `read`, an entry of the loss stop or of a person, a
   contract-suite run's `suite_end`, a `breaker_release` or a
   `sample_ended`, the replay copies the journal only up to the decision's
   time, and the read after the close reconciles.
2. **It never crosses the next decision.** It starts only where one pass at
   its limits, `PASS_LIMIT`, ends before the next decision, and no write or
   lookup starts within `NEAR` of it. No write starts where it could end past
   `PASS_LIMIT` on the monotonic clock. A lookup comes after every fill is
   journaled and takes up to `LOOKUP_LIMIT`, so it starts only where that much
   remains before the next decision, and `PASS_LIMIT` does not bound it. A
   pass that looks up orders on a slow broker can run long enough to page. A
   pull of the kill switch makes two reads and two writes, so it starts only
   where `PULL_LIMIT` remains. So every write but four starts and ends before
   the next decision, a write retried to its limit included.
   1. A lookup's own two entries, its `read` and its end, try again with no
      check when another writer takes their number, so one may land just
      after the next decision. Each append still claims its number, so the
      journal holds each entry once.
   2. A breaker's `breaker_release` entry, which step 3's probe writes, tries
      again the same way, so a release can land late too. It moves no book,
      and the send stage's check for another writer's entries lets it
      through.
   3. A lookup that keeps an order as unmatched pulls the kill switch right
      after its entry, as `outside_pull` says, outside the lookup's limit, so
      that pull may land late too. It is a stop, and the send stage lets its
      `switch_pull_named` through.
   4. A pull's own entry tries again when another writer takes its number,
      and a pass that owes several pulls makes each after the first with no
      check of its own, so one may land late too, as the third does.

   A pass that meets the next decision stops, and the next reader reads the
   rest.
3. **It meets the breakers next**, before it reads the send result, through
   `Breakers.check` with no hold. An open breaker refuses the pass, or makes
   its one probe once the 60-second hold has passed, which on paper builds a
   broker and so reads the broker key. A refused pass writes nothing more and
   has finished.
4. **It skips while an order is `Sending` or `InDoubt`**, which `journal_read`
   could neither map a broker row to nor keep as unmatched.
5. **It builds its own path**, from the lenient brokers the kill switch uses,
   so a drill's faults blob shadow refuses does not also stop it. On paper
   that reads the broker key once a pass.
6. **It reads the broker with `read_broker`** from the time `fills_since`
   gives, and takes the journal's view after that read, so a cancel journaled
   between the two does not halt it.
7. **It journals nothing where the read changes nothing**, as `sync.changes`
   says, beyond a pull still owed. That pull is made on every pass that reads
   the broker, before the pass skips or halts on the read, and its own failure
   pages while the pass's halt still says why it stopped. It
   looks up no `CancelSent` order and no cancel by the broker's id,
   which keep their own deadline and which recover, the kill switch's pass and
   execution's start look up. Otherwise it stores the read under `SYNC_STAGE` at the pass's own
   time, as `core.sync_capture_key` builds the key, and journals it through
   `sync.journal_read`, whose `read` entry names that capture before any value
   in it changes the journal. Its lookups are stored the same way, so the
   replay counts none of them as a decision's own. It compares no holdings.

A pass that skips, finds nothing new, stops near the next decision, or is
refused by a breaker has finished, unless the pull it still owes meets the
store's outage or the pass's own limit first. So has one whose only halt is a
hold the journal already holds, such as an unmatched entry. The thread sends no
page for the hold, and the next recover or the read after the close meets it,
halts and pages. A pull of the kill switch an unmatched order or fill owes is
made in the pass, and one that does not land pages until its page is sent, as
`outside_pull` says. Its words may join the pass's halt on what it read, and a
pass stopped at its own limit just before its writes or its pull names each
pull it still owes. Any other halt has not finished. A fill in dispute is
journaled as a `disputed_fill`, which halts every reader of the book until a
person's `clear` of its entry passes the release test. A broker or a store that
did not answer leaves nothing stored or journaled past what the pass had
written, and the next pass reads again. A lookup whose own stored answer halts
it, as `sync.Answered` marks, ends the thread's writes until the next decision.
Each later pass of that span halts on it and writes nothing, so the journal
does not gain the same lookup each minute, and the next recover reads it. An
answer that shows more shares filled than the journal holds, on the order's
side and within its size, may only be ahead of the broker's fills, so the first
such halt at a decision leaves the next pass free to read again, and a second
ends the writes the same way. Any other ends them at once. The thread keeps this in memory, so an
instance started again looks the order up once more before its writes stop, or
twice more where the answer is ahead. `SyncWatch` pages once no pass has
finished for `ALARM_AFTER` seconds, on the receive loop's ticker. The page
names a pass still running, with how long it has run, once it has run
`PASS_LIMIT` or where no pass halted before it. Otherwise it names the last
pass's halt, the thread's death among them, or says no pass is running. Every
page carries one restart step for a stuck pass or a dead thread, taken only
before the close and while no send can run.

The timed lone-leg check of `execution/lone_leg.py` runs before each pass, in the
same loop. It reads the journal alone and writes no entry, so it runs where a
pass skips or halts, and goes on after the close until the process ends. What it
could not finish goes to the host's journal and stops no pass, and monitoring
pages once its last record is too old.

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
from contextlib import suppress
from datetime import datetime, timedelta

from ithildinruntime.core import (
    SEND_STAGE,
    SYNC_STAGE,
    AccountRead,
    Alarm,
    BlobRef,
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

from .account import Account, broker_at, joined
from .alarms import SYNC_LATE
from .breaker import Refused
from .recover import fills_since
from .sync import (
    LOOKUP_LIMIT,
    PULL_LIMIT,
    WRITE_LIMIT,
    Answered,
    Keep,
    changes,
    journal_read,
    read_broker,
)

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
# The longest a pass runs, from its start to its last write before any lookup, on the monotonic
# clock. It starts only where this much time is left before the next decision, and starts no
# such step that could end past it. A lookup is bounded by the next decision alone.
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
    """The bounds one pass holds before each step, as the module docstring's step 2 says.

    The next decision is a time of day, so the bound on it reads `now`. The
    pass's own limit is elapsed time, so it reads the monotonic clock, as every
    deadline does. A lookup comes after every write that journals a fill, and
    takes longer than a pass's limit at its worst, so it starts only where its
    whole limit remains before the next decision, and the pass's limit does not
    bound it.
    """

    def __init__(self, clock: Clock, bound: datetime, ending: Callable[[], bool]) -> None:
        self._clock = clock
        self._began = clock.monotonic()
        self._bound = bound
        self._ending = ending

    def __call__(self, limit: timedelta) -> None:
        """Raise unless a step that takes up to `limit` may start now."""
        if self._ending():
            raise _Stopping()
        now = self._clock.now()
        if now + max(limit, NEAR) > self._bound:
            raise _Near(
                f"the sync thread stopped within {max(limit, NEAR).total_seconds():.0f} "
                "seconds of "
                f"{self._bound.isoformat()}, and the next reader reads the rest"
            )
        if limit >= LOOKUP_LIMIT:
            return
        elapsed = self._clock.monotonic() - self._began
        if elapsed + limit.total_seconds() > PASS_LIMIT.total_seconds():
            raise Halt(
                f"the sync thread's pass reached its limit of {PASS_LIMIT.total_seconds():.0f} "
                "seconds before its next step, so the reads of the broker or the store are "
                "slow, and the next pass reads again"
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
        # The decision whose pass halted on a lookup's own stored answer, and that halt. Every
        # later pass of its span halts on it, so the same lookup is not journaled again each minute.
        self._stuck: tuple[datetime, str] | None = None
        # The decision whose pass last halted on an answer showing more shares filled than the
        # journal holds, on the order's side and within its size, which the broker's fills may
        # only be slow to show, so the next pass reads again. Both name their decision, so the
        # next decision of the session, 20 minutes later on shadow and paper, starts afresh.
        self._ahead: datetime | None = None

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
        if self._stuck is not None and self._stuck[0] == at:
            raise Halt(
                "a lookup at this decision halted, so the sync thread journals nothing more "
                f"before {bound.isoformat()}, and the next recover reads it: {self._stuck[1]}"
            )
        guard = _Guard(self._clock, bound, ending)
        account, report, brokers = self._account, _quiet, self._brokers
        guard(WRITE_LIMIT)
        try:
            account.breakers(
                at, lambda: broker_at(brokers, at, _unnamed).account(), report, hold=False
            )
        except Refused as refused:
            # A refusal finishes the pass, so `SyncWatch` adds no page beside the breaker's own.
            return f"refused: {refused.reason}"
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

        def pull_owed() -> str:
            # A pull still owed, such as one whose entry landed with its answer lost, is made on
            # every pass that reads the broker until the journal names it, before the pass skips
            # or halts, as `outside_pull` says, and gives the words of one that did not land.
            # With none owed it makes no call. A stop at the pass's own limit names the pull.
            if not view.owed_pulls:
                return ""
            naming(PULL_LIMIT)
            return account.pull_owed(view, report)

        def naming(limit: timedelta) -> None:
            # A stop at the pass's own limit names each pull still owed, which the late page
            # quotes, so a person learns of it where its own page was not sent.
            try:
                guard(limit)
            except Halt as halt:
                names = ", ".join(name for _, name in view.owed_pulls)
                if type(halt) is not Halt or not names:
                    raise
                raise Halt(
                    f"{halt.reason}. The kill switch pull still owed under {names} is not made, "
                    "so the next pass or recover makes it"
                ) from None

        def halting(halt: Halt) -> Halt:
            # The pull's own failure pages, and its words join the pass's halt, which still
            # says why the pass stopped.
            try:
                words = pull_owed()
            except _Near:
                words = ""
            except Halt as failed:
                words = f". {failed.reason}"
            joined(halt, words)
            return halt

        if doubtful := _doubtful(view):
            pull_owed()
            return f"skipped: the order {doubtful} may be with the broker under no id"
        if short := read.short:
            raise halting(
                Halt(
                    f"the broker's {', '.join(short)} did not come whole, so the sync thread "
                    "journaled nothing it read"
                )
            )
        if view.standing_disputes:
            # A fill in dispute halts every reader of the book, and no pass finishes past it
            # until the release test releases it.
            try:
                _ = view.book
            except Halt as halt:
                raise halting(halt) from None
        if not changes(view, read):
            pull_owed()
            return "quiet"
        naming(2 * WRITE_LIMIT)

        def key_of(name: str) -> Callable[[int], str]:
            return lambda n: sync_capture_key(
                self._deployment, self._run_name, at, started, name, n
            )

        ref = decision.fresh(key_of("account"), AccountRead, read).ref
        keep = Keep(decision, key_of("lookup"))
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
                keep=keep,
                report=report,
                guard=guard,
                cancels=False,
            )
        except _Near:
            raise
        except Halt as halt:
            if _held_only(account, halt):
                return f"journaled {ref.key}, and the account is held: {halt.reason}"
            if isinstance(halt, Answered):
                if halt.ahead and self._ahead != at:
                    self._ahead = at
                else:
                    self._stuck = (at, halt.reason)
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
    """Whether `halt` is the book's halt on a hold the journal holds, with no dispute standing."""
    try:
        view = account.view(_quiet)
    except Halt:
        return False
    if view.standing_disputes:
        return False
    try:
        _ = view.book
    except Halt as book:
        return book.reason == halt.reason
    return False


def _quiet() -> None:
    """The thread runs on no handler's thread, so nothing reads its progress."""


def _unnamed(ref: BlobRef) -> None:
    """A probe's broker names no faults blob, since the pass names its own later."""


# A restart while this instance sends would hand its send to the other instance, and one after
# the close has nothing to serve, since the read after the close journals the fills.
_RESTART = (
    "restart this instance's execution unit, but only before the close and once the send result "
    "of the latest decision whose time has passed is stored, so the restart stops no send. After "
    "the close restart nothing, since the read after the close journals the fills"
)


def _write_halt(reason: str) -> None:
    """Write why the lone-leg check halted to the host's journal, on a line behind a mark."""
    with suppress(OSError, ValueError):
        sys.stderr.write(f"| the timed lone-leg check halted: {' '.join(reason.split())}\n")


def _write_traceback(error: BaseException) -> None:
    """Write `error`'s traceback to the host's journal, each line behind a mark, as the kill
    switch's is, since a page carries no error's own words. A journal that cannot be written
    loses the traceback and nothing else."""
    told = "".join(traceback.format_exception(error))
    with suppress(OSError, ValueError):
        sys.stderr.write(textwrap.indent(told, "| ", lambda line: True))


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
        # Passes started, and whether one is running, so a page names the pass that is running
        # rather than the halt of one before it.
        self._started = 0
        self._running = False
        self._began_seen = -1
        self._began: float | None = None

    def started(self) -> None:
        """A pass started, which the next page names until it ends."""
        with self._lock:
            self._started += 1
            self._running = True

    def finished(self) -> None:
        """A pass finished, so the watch counts from now."""
        with self._lock:
            self._finished += 1
            self._halt = None
            self._running = False

    def halted(self, reason: str) -> None:
        """A pass did not finish, for `reason`, which the next page names."""
        with self._lock:
            self._halt = reason
            self._running = False

    def tick(self, now: float) -> None:
        """Page where no pass has finished for `ALARM_AFTER` seconds, and again each minute."""
        with self._lock:
            finished, halt, started, running = (
                self._finished,
                self._halt,
                self._started,
                self._running,
            )
        if started != self._began_seen:
            self._began_seen, self._began = started, now
        if finished != self._seen or self._since is None:
            self._seen, self._since, self._paged = finished, now, None
            return
        if now - self._since < ALARM_AFTER:
            return
        if self._paged is not None and now - self._paged < _RESEND:
            return
        self._paged = now
        minutes = int((now - self._since) // 60)
        ran = now - self._began if running and self._began is not None else None
        if ran is not None and (ran >= PASS_LIMIT.total_seconds() or halt is None):
            # Past its own limit, a pass is the cause, whatever halted before it.
            last = (
                f"A pass has run for {int(ran // 60)} minutes, so it may be stuck in one call, or "
                "be looking orders up on a slow broker, each lookup starting only where "
                f"{int(LOOKUP_LIMIT.total_seconds())} seconds remain before the next decision. "
                "One still running past the next decision or the close is likely stuck"
            )
        elif halt is not None:
            last = f"The last pass halted: {halt}"
        else:
            last = "No pass is running, so the thread may have stopped or never started"
        self._alarm(
            SYNC_LATE(
                f"execution's sync thread on {self._instance} has finished no pass for "
                f"{minutes} minutes. {last}. Fills now wait for the next recover, so the outcome "
                "match may halt a strategy whose order filled. A thread that died left its "
                "traceback in the host's journal, under execution's unit. For a stuck pass or a "
                f"dead thread, {_RESTART}. A halt "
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
    thread with no real wait. `check` runs before each pass, and an error of its
    own stops no pass.
    """

    def __init__(
        self,
        sync: Callable[[Callable[[], bool]], str],
        watch: SyncWatch,
        *,
        wait: Callable[[float], bool],
        ending: Callable[[], bool],
        interval: float = INTERVAL,
        check: Callable[[], object] = _quiet,
    ) -> None:
        self._sync = sync
        self._check = check
        self._watch = watch
        self._wait = wait
        self._ending = ending
        self._interval = interval

    def run(self) -> None:
        """Run passes until the process ends, catching every error a pass did not expect."""
        while not self._ending():
            self._watch.started()
            try:
                self._checked()
                self._sync(self._ending)
            except _Stopping:
                return
            except Halt as halt:
                self._watch.halted(halt.reason)
            except Exception as error:
                self._watch.halted(
                    f"the pass raised {error_name(error)}, whose traceback is in the host's "
                    "journal, under execution's unit"
                )
                _write_traceback(error)
            except BaseException as error:
                # The thread dies here, so the page names it rather than a pass still running.
                # Python's own hook writes every traceback but SystemExit's, which is written here.
                self._watch.halted(f"the thread died of {error_name(error)}")
                if isinstance(error, SystemExit):
                    _write_traceback(error)
                raise
            else:
                self._watch.finished()
            if self._wait(self._interval):
                return

    def _checked(self) -> None:
        try:
            self._check()
        except Halt as halt:
            _write_halt(halt.reason)
        except Exception as error:
            _write_traceback(error)
