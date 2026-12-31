"""The read after marketlake's sweep, on shadow: each order on the close filled that evening.

docs/architecture/06-runtime.md's `### After the sweep, on shadow` gives the
rules. The simulated broker fills a market-on-close order at the first call
after its close that reads a snapshot holding the session's official close,
and marketlake stores that close at its 18:30 New York sweep, after the run has
stopped. So a timer on shadow's host starts this step from `FIRST_TRY`, outside
the run, and again every `EVERY` until `LAST_TRY`. Each try runs three
commands in order, each in its own component's container as its own user, so
no grant changes.

1. **`ithildin-after-sweep data`** reads a snapshot at the try's time through
   the same handler every decision's data stage runs, and stores it and its
   result where a decision's go, under the try's time. A read after the close
   reads no quote, and a bar counts only once marketlake's `fetch_end_ts` is at
   or before the try, so the close it reads is the one a backtest's next
   decision reads.
2. **`ithildin-after-sweep execution`** runs the read after the close again at
   the try's time, through the same `CloseStage`, with the simulated broker's
   prices read from that snapshot. It reads only once the session's own read
   after the close has stored its result, the journal holds an order on the
   close still working, and data's result at the try holds no halt. A halt
   there means the close is absent, which under hard limit 3 stops the work
   and never reads as a fill, so the try reads nothing and the next one reads
   again. The last try reads all the same, so its halt pages once that the
   close was not stored, and the order is left to the next session's first
   recover, which halts on the missing close as before.
3. **`ithildin-after-sweep supervisor`** runs the outcome match once and stores
   its record, so the walk passes a decision whose order filled, and a hold
   stored before the try can be cleared that evening.

Each try's time is the timer's slot, `FIRST_TRY` plus a whole number of
`EVERY`, worked out from the wall clock by each command, so the three name one
decision time. Every step is safe to repeat. Data and the read keep the first
result stored at the try's time, a fill already journaled is skipped by its id,
and the match goes on from its newest record. A step reads only what storage
holds, and does nothing where the plan names another release than the pin,
since a run's files are each written by the release the plan names.

Paper and live run none of this, because their brokers end orders on the
close themselves. A backtest needs none either, since its next decision reads the
close.
"""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime

from ithildinruntime.adapters import AwsClients, LogAlerts
from ithildinruntime.core import (
    CLOSE_STAGE,
    DATA_STAGE,
    BlobStore,
    DecisionResult,
    Halt,
    Mode,
    Plan,
    SessionTable,
    Storage,
    Timer,
    hold_to_plan,
    load_sessions,
    match_keys,
    match_prefix,
    plan_key,
    read_plan,
    release_said,
    result_key,
    run_part,
    to_utc,
    utc_time_part,
    what_ran,
)
from ithildinruntime.execution.close import on_the_close_working

from . import entry, loop
from .cost_worker import stated_costs
from .deployment import AFTER_SWEEP_EVERY, AFTER_SWEEP_FIRST, AFTER_SWEEP_LAST, what_runs
from .execution_worker import ExecutionWorker
from .loop import Item, Table
from .settings import Settings
from .supervisor.alarms import raiser
from .supervisor.match import Match

__all__ = [
    "EVERY",
    "FIRST_TRY",
    "LAST_TRY",
    "Skipped",
    "Try",
    "fill_close",
    "halted_by",
    "filled_at",
    "main",
    "read_close",
    "run",
    "try_at",
    "wants_match",
]

# The first and last try, on the exchange's clock, and how often the timer tries.
# runtime/deployment.py says why each is what it is, and runtime/units.py writes the timer.
FIRST_TRY = AFTER_SWEEP_FIRST
LAST_TRY = AFTER_SWEEP_LAST
EVERY = AFTER_SWEEP_EVERY


@dataclass(frozen=True)
class Try:
    """One try: the session it fills the close of, its run, its time and whether it is the last."""

    day: date
    run: str
    at: datetime
    last: bool


def try_at(now: datetime, mode: Mode, sessions: SessionTable | None = None) -> Try | None:
    """The try `now` falls in, or `None` outside every try's slot.

    `now` falls in a try where its New York date is a session's, and it is at or
    after that session's `FIRST_TRY` and before `LAST_TRY` plus `EVERY`. A
    weekday market holiday holds no session, so it has no try.
    """
    table = sessions or load_sessions()
    session = table.opened_by(now)
    if (now + session.utc_offset).date() != session.day:
        return None
    first, last = to_utc(session.day, FIRST_TRY, table), to_utc(session.day, LAST_TRY, table)
    if now < first or now >= last + EVERY:
        return None
    at = first + (now - first) // EVERY * EVERY
    return Try(session.day, run_part(mode, session.day, session.day), at, at >= last)


@dataclass(frozen=True)
class Skipped:
    """Why a step read nothing, which its line on standard error names."""

    why: str


Halted = Callable[[Item, Halt], DecisionResult]


def halted_by(storage: Storage, table: Table, *, deployment: str, run: str, release: str) -> Halted:
    """The halted result a raised `Halt` stores, built by the receive loop's own `halt_result`."""

    def made(item: Item, halt: Halt) -> DecisionResult:
        return loop.halt_result(
            storage, table, item, halt, deployment=deployment, run=run, release=release
        )

    return made


def _handled(
    handler: Callable[[Item, _Report], DecisionResult],
    item: Item,
    halted: Halted,
    table: Table,
) -> DecisionResult:
    """`handler`'s result for `item`, checked as the receive loop checks one before storing it,
    or the halted one where it raised a `Halt`.

    Any other error, a result the check refuses included, propagates: the step ends as a
    traceback, which fails the unit and pages at once through its `OnFailure` handler, and
    nothing is stored at the try's time, so the next try runs the step again.
    """
    try:
        result = handler(item, _Report())
    except Halt as halt:
        return halted(item, halt)
    loop.check_result(table, item, result)
    return result


def read_close(
    handler: Callable[[Item, _Report], DecisionResult],
    storage: Storage,
    *,
    deployment: str,
    run: str,
    at: datetime,
    halted: Halted,
    table: Table,
) -> DecisionResult:
    """Data's read at the try's time, stored as the loop stores a decision's, or the one stored.

    A `Halt` the handler raises is stored through `halted`, as the loop stores it.
    """
    key = result_key(deployment, run, at, DATA_STAGE)
    stored = storage.read_result(key, at)
    if stored is not None:
        return stored
    return storage.put_result(key, _handled(handler, Item(at, DATA_STAGE), halted, table))


def fill_close(
    close: Callable[[Item, _Report], DecisionResult],
    working: Callable[[], bool],
    storage: Storage,
    *,
    deployment: str,
    run: str,
    decisions: Sequence[datetime],
    at: datetime,
    last: bool,
    halted: Halted,
    table: Table,
) -> DecisionResult | Skipped:
    """The read after the close at the try's time, stored, or why it read nothing.

    `close` is the session's `CloseStage`, whose broker reads its prices from the
    decision it is handed, and `working` says whether the journal holds an order
    on the close the broker has not ended. `decisions` are the plan's.
    """
    key = result_key(deployment, run, at, CLOSE_STAGE)
    if storage.read_result(key, at) is not None:
        return Skipped(f"the read at {at.isoformat()} is already stored")
    if not decisions:
        return Skipped(f"run {run}'s plan holds no decision")
    newest = max(decisions)
    if storage.read_result(result_key(deployment, run, newest, CLOSE_STAGE), newest) is None:
        return Skipped(
            f"the read after the close of run {run} has stored no result, so the next "
            "session's first recover reads the fills"
        )
    if not working():
        return Skipped("the journal holds no order on the close still working")
    data = storage.read_result(result_key(deployment, run, at, DATA_STAGE), at)
    if not last and (data is None or data.halt is not None):
        said = "stored no snapshot" if data is None else f"halted: {data.halt.reason}"
        return Skipped(f"data's read at {at.isoformat()} {said}, so the next try reads again")
    return storage.put_result(key, _handled(close, Item(at, CLOSE_STAGE), halted, table))


def filled_at(
    storage: Storage,
    *,
    deployment: str,
    run: str,
    day: date,
    at: datetime,
    sessions: SessionTable | None = None,
    unhalted: bool = False,
) -> datetime | None:
    """The earliest try of `day`'s evening up to `at` whose read after the close is stored.

    With `unhalted`, only a read that holds no halt counts, so a read that halted for a
    passing cause, such as a store that did not answer, leaves later tries to read again.
    """
    table = sessions or load_sessions()
    slot = to_utc(day, FIRST_TRY, table)
    while slot <= at:
        stored = storage.read_result(result_key(deployment, run, slot, CLOSE_STAGE), slot)
        if stored is not None and not (unhalted and stored.halt is not None):
            return slot
        slot += EVERY
    return None


def wants_match(
    store: BlobStore,
    storage: Storage,
    *,
    deployment: str,
    run: str,
    day: date,
    at: datetime,
    sessions: SessionTable | None = None,
) -> datetime | None:
    """The evening read the match has yet to judge, or `None` where there is none.

    The match runs once an evening read has stored a result with no halt, and again on a later
    try only where no match record of the run is newer than that read, as when the first match
    failed. A read that halted fills nothing, so the match waits for the read that fills.
    """
    filled = filled_at(
        storage, deployment=deployment, run=run, day=day, at=at, sessions=sessions, unhalted=True
    )
    if filled is None:
        return None
    prefix = match_prefix(deployment, run)
    newest = max(match_keys(list(store.list(prefix, None)), prefix), default=None)
    if newest is not None and newest.removeprefix(prefix) >= f"{utc_time_part(filled)}.json":
        return None
    return filled


class _Report:
    """The report a step hands its handler: a step runs alone, so no loop waits on it."""

    def __init__(self, stop: threading.Event | None = None) -> None:
        self._stop = stop or threading.Event()

    def __call__(self) -> None:
        pass

    def wait_for_stop(self, timeout: float) -> bool:
        return self._stop.wait(timeout)


def _plan(storage: Storage, deployment: str, run: str) -> Plan | None:
    data = storage.find_blob(plan_key(deployment, run))
    return None if data is None else read_plan(data)


def _say(component: str, words: str) -> None:
    print(f"ithildin-after-sweep {component}: {words}", file=sys.stderr, flush=True)


def main(argv: Sequence[str] | None = None) -> None:
    """`ithildin-after-sweep data|execution|supervisor`: one step of the try the clock falls in.

    It ends with 0 where the step did its work or had none to do, and names
    which on standard error. It ends with 6 where nothing says what the
    deployment runs, its strategy bundle is refused, or the run's plan names other
    strategies than this step holds. Any error it does not expect ends it as a
    traceback, which fails the unit and pages through its `OnFailure` handler.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or args[0] not in ("data", "execution", "supervisor"):
        print("usage: ithildin-after-sweep data|execution|supervisor", file=sys.stderr)
        raise SystemExit(2)
    component = args[0]
    settings = entry._settings(component)
    raise SystemExit(run(settings, component, entry._stop_on_sigterm()))


def run(
    settings: Settings,
    component: str,
    stop: threading.Event,
    clients: AwsClients | None = None,
    timer: Timer | None = None,
) -> int:
    """Run one step for the environment `settings` names, and return its exit code."""
    place = settings.environment
    if place.mode is not Mode.SHADOW:
        _say(
            component,
            f"{place.mode.value}'s broker ends orders on the close itself, so nothing runs",
        )
        return 0
    try:
        runs = what_runs(place)
    except Halt as halt:
        # The session's own processes alarm on this. The step reads nothing, and the host pages
        # its failed unit.
        _say(component, f"{halt.reason}, so nothing runs")
        return entry.EXIT_PLAN
    if component == "supervisor":
        table = runs.table()
        store, storage, alerts, now = _supervisor_parts(settings, table, clients, timer)
    else:
        parts = entry.parts_for(settings, component, stop, clients, timer, runs=runs)
        if parts.unloaded is not None:
            _say(component, f"no stage table builds: {parts.unloaded.reason}")
            return 0
        storage, now, store = parts.worker.storage, parts.worker.timer.now, parts.worker.store
    found = try_at(now(), place.mode)
    if found is None:
        _say(component, f"{now().isoformat()} falls in no try, so nothing runs")
        return 0
    plan = _plan(storage, place.deployment.name, found.run)
    if plan is None:
        _say(component, f"run {found.run} stored no plan, so nothing runs")
        return 0
    try:
        pinned = settings.release()
    except Exception as error:
        _say(component, f"the release pin cannot be read, so nothing runs: {error}")
        return 0
    if pinned != plan.release:
        _say(
            component,
            f"run {found.run} ran {release_said(what_ran(plan.release, plan.bundle))} and the pin "
            f"names {pinned}, so nothing runs and "
            "the next session's first recover reads the fills",
        )
        return 0
    try:
        hold_to_plan(plan, runs.bundle)
    except Halt as halt:
        _say(
            component,
            f"{halt.reason}, so nothing runs and the next session's first recover reads the fills",
        )
        return entry.EXIT_PLAN
    decisions = tuple(d.at for d in plan.decisions)
    if decisions and found.at <= max(decisions):
        _say(component, f"the try at {found.at.isoformat()} is not after the run's last decision")
        return 0
    deployment = place.deployment.name
    if component == "supervisor":
        filled = wants_match(
            store, storage, deployment=deployment, run=found.run, day=found.day, at=found.at
        )
        if filled is None:
            _say(component, "no evening read waits on the match, so nothing runs")
            return 0
        match = Match(
            store=store,
            storage=storage,
            mode=place.mode,
            deployment=deployment,
            account=place.deployment.account,
            run=found.run,
            today=found.day,
            sessions=load_sessions(),
            now=now,
            alarm=raiser(alerts, deployment=deployment, live=place.mode is Mode.LIVE),
            strategies=table.strategies,
            costs=stated_costs(table),
            registrations=runs.source.registrations,
        )
        ran = match.run(record=True)
        _say(component, f"the match ran at {ran.isoformat()} through entry {match.through}")
        return 0
    worker = parts.worker
    if component == "data":
        earlier = filled_at(
            storage,
            deployment=deployment,
            run=found.run,
            day=found.day,
            at=found.at - EVERY,
            unhalted=True,
        )
        if earlier is not None:
            _say(component, f"the try at {earlier.isoformat()} already filled, so nothing runs")
            return 0
        handler = entry.data_handler(
            mode=worker.mode,
            bucket=parts.lake.lake,  # type: ignore[union-attr]
            live=parts.lake.live,  # type: ignore[union-attr]
            mirror=parts.mirror,
            storage=storage,
            clock=parts.clock,
            timer=worker.timer,
            measured=parts.measured,
            deployment=deployment,
            run=found.run,
            release=plan.release,
            table=worker.table,
            added=parts.added,
        )

        halted = halted_by(
            storage, worker.table, deployment=deployment, run=found.run, release=plan.release
        )

        def read() -> int:
            result = read_close(
                handler,
                storage,
                deployment=deployment,
                run=found.run,
                at=found.at,
                halted=halted,
                table=worker.table,
            )
            said = "holds no halt" if result.halt is None else f"halted: {result.halt.reason}"
            _say(component, f"the read at {found.at.isoformat()} {said}")
            return 0

        return entry._with_servers(parts.servers, read)
    made = ExecutionWorker(
        mode=worker.mode,
        store=worker.store,
        storage=storage,
        account=worker.account,
        clock=parts.clock,  # type: ignore[arg-type]
        alerts=worker.alerts,
        retry=entry.RETRY,
        pause=worker.pause,
        deployment=deployment,
        run=found.run,
        release=plan.release,
        table=worker.table,
        stress_moves=worker.stress_moves,
        measured=parts.measured,
        wait=lambda: None,
        decisions=(*decisions, found.at),
        caller=parts.caller,
        executions=worker.executions,
    )
    if made.close is None:
        _say(component, "the stage table runs no read after the close, so nothing runs")
        return 0
    account = made.account

    def fill() -> int:
        done = fill_close(
            made.close,  # type: ignore[arg-type]
            lambda: on_the_close_working(account.view(lambda: None)),
            storage,
            deployment=deployment,
            run=found.run,
            decisions=decisions,
            at=found.at,
            last=found.last,
            halted=halted_by(
                storage, worker.table, deployment=deployment, run=found.run, release=plan.release
            ),
            table=worker.table,
        )
        if isinstance(done, Skipped):
            _say(component, done.why)
        else:
            said = "holds no halt" if done.halt is None else f"halted: {done.halt.reason}"
            _say(component, f"the read at {found.at.isoformat()} {said}")
        return 0

    return entry._with_servers(parts.servers, fill, wait=False)


def _supervisor_parts(
    settings: Settings, table: Table, clients: AwsClients | None, timer: Timer | None
) -> tuple[BlobStore, Storage, LogAlerts, Callable[[], datetime]]:
    """The store, storage, alerts and clock the supervisor's match runs over, as its own."""
    place = settings.environment
    timer = timer or entry.SystemTimer()
    alerts = LogAlerts("supervisor")
    store, _ = entry.supervisor_store(settings, table, clients)
    storage = entry.supervisor_storage(store, timer, alerts, place.mode)
    return store, storage, alerts, timer.now
