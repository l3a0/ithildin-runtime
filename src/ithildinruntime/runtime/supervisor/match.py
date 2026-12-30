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
   after a broker's trade, is judged by the journal's fold instead. It refuses an
   intent that is not one its own entry plans, and a cancel that names no earlier
   entry, so every reader's view halts.

A strategy whose target the entry copies and that planned no order, such as a
change that rounds to zero shares, is matched by the entry itself. A second end
entry for one order never reaches the match, because the journal's fold refuses
it and every reader's view halts.

**When a request leaves flight.** A market-on-close order's request is in flight
until `IN_FLIGHT_AFTER_CLOSE` past its session's close. A day order's request is
in flight for `DAY_ORDER_WINDOW` from the later of its decision's last
acknowledgement, the newest `acked_at` of any order the decision planned, and
the time the store stored the decision's send result, which `head` gives. While
that result is not stored, a decision with an acknowledged order stays in flight,
unless every day order of it has ended. The supervisor's stall an hour past the close
stores none, and its page names the missing result. The window counts from the
decision's last acknowledgement rather than each order's own, because the match
judges nothing while any order of the decision is pending, so an order
acknowledged at once would run out its window while a second order's lookup ran.
A day order of a decision that has no acknowledged order is in flight until its
decision plus `IN_DOUBT_LIMIT`. A market-on-close order the broker acknowledged
and has not ended, `Acknowledged` or `PartlyFilled`, stays in
flight until `IN_FLIGHT_AFTER_CLOSE` past the next session's close, in every
mode. The simulated broker fills one only at the first call after the close
that reads the close's price. On shadow that is the evening step after
marketlake's sweep, in runtime/after_sweep.py, or the next decision's recover
where the close is still missing at its last try. A broker that fills or expires
it at the close has ended it by then. A request exactly at its time counts as unmatched. A decision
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
   pages each strategy under a cause of its own, whose reason names it, the
   decision and why, with no order named, though the halt names each. For its
   positions and its working orders that add to a position, which a person
   cancels before today's cancel cutoff until #306 does, the reason sends the
   reader to the broker's site and to `ithildin halt explain`, and names none of
   them.
3. It judges each request once. The position moves past every entry it judged,
   matched or not, so a halt a person cleared is never raised again for the
   same request.
4. It records the position, the count it judged and what the retiring check
   found, in a `MatchRecord` at a key of its own under the run. It writes one
   each time either changes and at least every `MATCH_EVERY`, so monitoring
   can read the newest one's age.

**Where a run starts.** The first run of a process reads the newest record of
its run, or of a run in the `MATCH_LOOK_BACK` before it, through `newest_match`.
Where none is found, as on the first start of the release that builds the
match, it starts at the journal's head and judges nothing before it, since a
request made before any check asked for its outcome is not one it can hold a
strategy on.

**The retiring check.** `retiring.py` beside this module holds it. It runs after the
match in the same pass, and its text goes in the same record, so one age says both
ran. A check that could not run leaves no record, and the match's position is then
recorded by the next pass that finishes. So a process that dies before that pass
leaves the next to judge the same requests again, and a mismatch whose halt a
person cleared in between is raised once more.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from ithildinruntime.core import (
    MATCH_EVERY,
    PORTFOLIO_STAGE,
    REGISTRATIONS,
    RUN_RECORD_FORMAT,
    SEND_STAGE,
    TARGET_OUTPUT,
    BlobMissing,
    BlobStore,
    CodecError,
    CostSchedule,
    Kind,
    MatchRecord,
    Mode,
    OrderState,
    RegistrationFiles,
    SessionTable,
    Storage,
    StoredBlob,
    StrategyConfig,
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
from ithildinruntime.journal import DOUBTFUL, ENDED, DecisionEntry, Journal, View

from .alarms import OUTCOME_MISMATCH
from .deadline import DAY_ORDER_WINDOW, IN_DOUBT_LIMIT, IN_FLIGHT_AFTER_CLOSE
from .hold import book_steps, who, write_halts
from .retiring import Retiring

__all__ = [
    "MATCH_CAUSE",
    "Match",
    "Unmatched",
    "in_flight_until",
    "judge",
    "window_start",
]

# The cause a strategy's halt on a mismatch names, in its key and its blob.
MATCH_CAUSE = "outcome_match"
# The states an order waits in under the supervisor's own deadline, so its request stays in flight.
_PENDING = DOUBTFUL | {OrderState.CANCEL_SENT}
# The states of an order the broker acknowledged and holds working, whose request on the close stays
# in flight to the next session's close.
_WORKING = frozenset({OrderState.ACKNOWLEDGED, OrderState.PARTLY_FILLED})
# How a mismatch's reason writes a day order's window.
_UTC = "%Y-%m-%dT%H:%M:%SZ"


@dataclass(frozen=True)
class Unmatched:
    """One strategy's request at one decision that has no recorded outcome, and why.

    `why` names each order it is about, for the halt a person reads with
    `ithildin halt explain`. `said` gives the same reason with no order named,
    for the page, which leaves the platform for a third-party channel.
    """

    seq: int
    run: str
    decision_at: datetime
    strategy: str
    why: str
    said: str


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
    acked = [
        order.acked_at
        for intent in entry.orders
        if (order := view.orders.get(intent.client_order_id)) is not None
        and order.acked_at is not None
    ]
    if not acked:
        return None
    key = result_key(entry.deployment, entry.run, entry.decision_at, SEND_STAGE)
    return max(*acked, head(key).stored_at)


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
    and its `BlobMissing` holds the decision in flight.
    """
    started: datetime | None = None
    read_start = False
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
                # The send result is not stored yet, so the window has not started.
                return None
        if now < in_flight_until(
            intent.time_in_force, entry.decision_at, sessions, working=working, started=started
        ):
            return None
    published, everyone = _published(entry, read)
    copied = {target.strategy: target for target in entry.targets}
    planned: dict[str, list[str]] = defaultdict(list)
    daily: set[str] = set()
    for intent in entry.orders:
        planned[intent.strategy].append(intent.client_order_id)
        if intent.time_in_force is not TimeInForce.CLS:
            daily.add(intent.strategy)
    strategies = sorted(
        set(copied) | set(planned) | set(published or {}) | (set(table) if everyone else set())
    )
    found = []
    for strategy in strategies:
        both = (everyone, everyone) if everyone else None
        both = both or _why(strategy, copied, planned[strategy], published or {}, view)
        if both is None:
            continue
        why, said = both
        if started is not None and strategy in daily:
            ended = started + DAY_ORDER_WINDOW
            window = f", past its day order's window from {started:{_UTC}} to {ended:{_UTC}}"
            why, said = why + window, said + window
        found.append(Unmatched(seq, entry.run, entry.decision_at, strategy, why, said))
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
) -> tuple[str, str] | None:
    """Why `strategy`'s request has no outcome, or `None` where it has one.

    It gives the reason twice: naming each order, for the halt, and with no
    order named, for the page.
    """
    target = published.get(strategy)
    if target is None:
        if orders:
            tail = f", and portfolio's target holds no request of {strategy}"
            return (
                f"the decision entry planned {', '.join(orders)}{tail}",
                f"the decision entry planned {len(orders)} order(s) of {strategy}{tail}",
            )
        said = (
            f"the decision entry copies a target of {strategy} that portfolio's file does not hold"
        )
        return said, said
    if copied.get(strategy) != target:
        said = f"the decision entry copies another target of {strategy} than portfolio's file holds"
        return said, said
    for name in orders:
        order = view.orders.get(name)
        if order is None:
            return (
                f"the decision entry planned {name}, and no intent of it is journaled",
                f"the decision entry planned an order of {strategy}, and no intent of it is "
                "journaled",
            )
        if order.state not in ENDED:
            tail = f"has no entry that ends it past its time in flight, and is {order.state.value}"
            return f"{name} {tail}", f"an order of {strategy} the decision entry planned {tail}"
    return None


class Match:
    """The outcome match and the retiring check of one deployment's account, for one run.

    `strategies` are the deployment's, and `costs` gives one's cost terms by its name, which
    the retiring check charges. `registrations` is the folder of the release's registrations.
    """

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
        strategies: Sequence[StrategyConfig],
        costs: Callable[[str], CostSchedule],
        registrations: Path | RegistrationFiles = REGISTRATIONS,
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
        self._strategies = tuple(one.name for one in strategies)
        self._journal = Journal(store, account)
        # The journal position judged through, read once from the newest record.
        self._through: int | None = None
        self._recorded_at: datetime | None = None
        # The position and the retiring check's text the last record held.
        self._recorded: tuple[int, str] | None = None
        self._retiring = Retiring(
            store=store,
            storage=storage,
            mode=mode,
            deployment=deployment,
            account=account,
            run=run,
            today=today,
            sessions=sessions,
            now=now,
            alarm=alarm,
            strategies=strategies,
            costs=costs,
            folder=registrations,
        )

    @property
    def through(self) -> int | None:
        return self._through

    @property
    def owes(self) -> bool:
        """Whether the retiring check has still to judge today, which the run's stop waits on."""
        return self._retiring.owes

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
        self._through = through
        self._retiring.run()
        reached = (through, self._retiring.text)
        due = (
            record
            or reached != self._recorded
            or self._recorded_at is None
            or now - self._recorded_at >= MATCH_EVERY
        )
        if due:
            done = MatchRecord(
                format=RUN_RECORD_FORMAT,
                deployment=self._deployment,
                run=self._run,
                through=through,
                checked=checked,
                unmatched=len(found),
                retiring=self._retiring.text,
                ran_at=now,
            )
            self._storage.keep(match_key(self._deployment, self._run, now), encode(done))
            self._recorded_at, self._recorded = now, reached
        return now

    def _started(self, view: View) -> int:
        """The position the newest record names, of this run or one before it, or the head.

        The retiring check goes on from the same record."""
        found = newest_match(self._store, self._deployment, self._mode, self._today)
        self._retiring.start("" if found is None else found.retiring)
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
            found = (
                f"the outcome match found no recorded outcome for {strategy}'s request at the "
                f"decision of {first.decision_at.isoformat()} in run {first.run}, entry "
                f"{first.seq}"
            )
            # The halt names each order, for `ithildin halt explain`, and the page names none.
            reason = f"{found}: {'; '.join(one.why for one in ones)}"
            said = f"{found}: {'; '.join(one.said for one in ones)}"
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
            held = book_steps(self._mode, strategy, self._today, self._sessions, now)
            self._alarm(
                OUTCOME_MISMATCH,
                f"{self._deployment}: {said}. A halt holds {strategy}, so it sends no new "
                f"order, and each strategy no mismatch halts trades on. {held}. "
                f"{who(self._mode)}, with `ithildin halt clear` once the cause is found, and "
                "`ithildin halt explain` names the halt",
                strategy,
            )
