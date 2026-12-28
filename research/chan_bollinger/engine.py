"""`chan_bollinger` traded through every stage of the platform, over any source of its bars.

`tests/support/trading.py` runs test 1 the same way and stops at the first decision that
halts. This run goes on, because a long span can hold one. What it then does is what
`later_years.md` wrote down before any later price was read. Each decision is data's own stage
over the source, then every other stage in the table's order, then the simulated broker.

A run that meets anything the written test has no rule for raises `Void`, which holds no price.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from tests.support.trading import (
    ACCOUNT,
    DEPLOYMENT,
    RELEASE,
    RUN,
    Alarms,
    SetUp,
    _caps,
    _data,
    _entry,
    _run,
    caps_on,
    execution_worker,
    open_run,
    table_of,
)

from ithildinruntime.adapters import HistoryClock
from ithildinruntime.core import (
    DATA_STAGE,
    PORTFOLIO_STAGE,
    RECOVER_STAGE,
    SEND_STAGE,
    SIZING_OUTPUT,
    BeforeClose,
    Fill,
    Halt,
    HardCaps,
    InstrumentId,
    Limit,
    OrderState,
    Progress,
    SendOutcome,
    Sizing,
    Snapshot,
    StrategyConfig,
    load_sessions,
    loss_stop_key,
    to_utc,
)
from ithildinruntime.data import DataStage
from ithildinruntime.data.source import Reading
from ithildinruntime.data.stage import Source
from ithildinruntime.journal import Journal, StopClearedEntry

# Who the journal says cleared a fired loss stop. A run has no person, so it names a user of no
# account, in the form the journal takes.
CLEARED_BY = "arn:aws:iam::000000000000:user/modelled-by-the-run"
# What a session's trading met, in the words the report uses. The first four leave the
# decision not made, and the last does not.
UNDECIDED = "the model could not tell which unit it holds"
BAD_BAR = "data refused a bar whose prices contradict each other"
STOP = "the loss stop fired"
GATE = "the gate refused an order past a limit on shares or dollars"
CUT = "a limit cut the target"
NOT_MADE = (UNDECIDED, BAD_BAR, STOP, GATE)
# The only halts besides the loss stop's that the run goes on from, by the family of the stage
# and the words its reason holds. Any other can be a fault of the run's own set-up.
_EXPECTED = {
    "alpha": ("cannot tell which unit it holds", UNDECIDED),
    DATA_STAGE: ("has prices that contradict each other", BAD_BAR),
}
# How send's halt starts where the gate refused an order on a limit of its size. The gate counts
# each leg at the larger of what is held and what the order leaves, so a reversal can pass
# `max_gross` though its target is inside it. A refusal on anything else voids the run.
# The halt ends with the bound, so one that adds a second fault after it is no plain refusal.
_GATE = re.compile(
    r"nothing is sent: the gate refused \S+ on "
    f"({'|'.join((Limit.MAX_ORDER_QTY, Limit.MAX_POSITION, Limit.MAX_GROSS, Limit.MAX_NET))}), "
    r"at \S+ against its bound of [\d.E+-]*\d"
)
# How send's halt ends where the loss stop fired. It starts with the halt it was read after,
# where another stage had halted, and one that adds a fault after it is no plain firing.
_STOP = re.compile(
    r"(?:(?P<after>.+)\. )?the day's loss of -?[\d.E+-]+ is past its stop of [\d.E+-]+, "
    r"measured from the valuation of \d{4}-\d\d-\d\d"
)
_NUMBER = re.compile(r"\d[\d,.]*")


class Void(Exception):
    """A run that reports no figure. Its words carry no number, so no price or result."""

    def __init__(self, what: str, decided: int) -> None:
        self.decided = decided
        super().__init__(f"{hidden(what)}, after {decided} decisions")


def hidden(text: str) -> str:
    """`text` with each number in it masked, so a person can quote it before any figure is out."""
    return _NUMBER.sub("#", text)


@dataclass(frozen=True)
class Event:
    """One thing that stopped or changed one session's trading, by its kind and why."""

    session: date
    kind: str
    why: str


@dataclass(frozen=True)
class Flagged:
    """One price data flagged, as `core.SpikeFlag` gives it, and each decision it was flagged in.

    The move rule weighs a move against the rest of a decision's own lookback, so a later
    decision can be the first to flag it, or no longer do so.
    """

    leg: InstrumentId
    session: date
    rule: str
    field: str
    price: Decimal
    against: Decimal
    read_on: tuple[date, ...]


@dataclass
class Traded:
    """What the run leaves: each session's closes, the fills, the shares held and what it met."""

    sessions: tuple[date, ...]
    closes: dict[date, dict[InstrumentId, Decimal]] = field(default_factory=dict)
    fills: tuple[Fill, ...] = ()
    held: dict[InstrumentId, Decimal] = field(default_factory=dict)
    events: list[Event] = field(default_factory=list)
    flagged: dict[tuple, Flagged] = field(default_factory=dict)
    # The date of each instrument's price file, which says which splits it is adjusted for.
    as_of: dict[InstrumentId, date] = field(default_factory=dict)


class _Kept:
    """The source, keeping each session's closes as the first decision to read them did."""

    def __init__(self, source: Source, traded: Traded) -> None:
        self._source, self._traded = source, traded
        self.newest: Snapshot | None = None

    @property
    def instruments(self) -> tuple[InstrumentId, ...]:
        return self._source.instruments

    @property
    def measured(self) -> bool:
        return self._source.measured

    def read(self, decision_at: datetime, report: Progress) -> Reading:
        reading = self._source.read(decision_at, report)
        self.newest = reading.snapshot
        for leg, by in reading.snapshot.bars.items():
            for bar in by["1d"]:
                self._traded.closes.setdefault(bar.session, {}).setdefault(leg, bar.close)
                if bar.source_as_of is None or bar.basis != "adjusted":
                    raise Halt(f"a bar of {leg} names no date its source adjusted it on")
                if self._traded.as_of.setdefault(leg, bar.source_as_of) != bar.source_as_of:
                    raise Halt(f"the bars of {leg} are from files of two dates")
        return reading


@contextmanager
def voiding(decided: Callable[[], int]) -> Iterator[None]:
    """Turn a halt into a `Void` that says why, and any other error into one that says where.

    An error's own words are the code's, not the platform's, so they are left out whole.
    """
    try:
        yield
    except Void:
        raise
    except Halt as halt:
        raise Void(f"the run halted: {halt.reason}", decided()) from None
    except Exception as error:
        at = error.__traceback__
        while at is not None and at.tb_next is not None:
            at = at.tb_next
        where = "" if at is None else f" in {Path(at.tb_frame.f_code.co_filename).stem}"
        code = "" if at is None else f".{at.tb_frame.f_code.co_name}"
        # `from None`, so a printed traceback carries no message of the error's own.
        raise Void(f"{type(error).__name__} was raised{where}{code}", decided()) from None


def trade(
    source: Source,
    strategy: StrategyConfig,
    first: date,
    last: date,
    root: Path,
    clock: HistoryClock,
    progress: Callable[[str], None] = lambda words: None,
) -> Traded:
    """Decide at each session's close from `first` to `last`, and settle the last orders.

    `clock` is the one `source` reads, since data's stage is what sets its time.
    """
    table = load_sessions()
    days = [s.day for s in table.between(first, last)]
    traded = Traded(tuple(days))
    done = 0
    with voiding(lambda: done):
        before = table.sessions[max(d for d in table.sessions if d < first)].day
        stages = table_of(strategy)
        made = open_run([before, *days], 1, root, None, stages)
        kept = _Kept(source, traded)
        worker = execution_worker(made, Alarms())
        handlers = {
            DATA_STAGE: DataStage(
                kept,
                made.storage,
                clock,
                deployment=DEPLOYMENT,
                run=RUN,
                release=RELEASE,
                config_hashes=stages.hashes_for(DATA_STAGE),
            ),
            **made.handlers,
            RECOVER_STAGE: worker.recover,
            SEND_STAGE: worker.send,
        }
        journal = Journal(made.store, ACCOUNT, secrets.token_hex(16))
        written: list[HardCaps] = []
        # The newest snapshot data did not halt on, which holds the close its orders fill at.
        read: Snapshot | None = None
        for day in days:
            at = table.session(day).close
            _caps(made.store, caps_on(day), written)
            halts = {}
            for name in (DATA_STAGE, *made.order):
                result = _run(made.storage, handlers[name], name, at)
                if result.halt is not None:
                    halts[name] = result.halt.reason
                if DATA_STAGE in halts:
                    # Every later stage would halt on data's, and send would hold the account
                    # until a person released it. The orders of the decision before still fill.
                    if read is not None and journal.view().live:
                        _fill(made, worker.recover, read, to_utc(day, BeforeClose(20)), done)
                    break
            _judge(traded, made, journal, day, at, halts, kept.newest, done)
            read = read if DATA_STAGE in halts else kept.newest
            done += 1
            if done % 250 == 0:
                progress(f"{done} of {len(days)} decisions made")
        if read is None:
            raise Void("no decision read a snapshot data did not halt on", done)
        _settle(traded, made, journal, worker.recover, read, done)
    return traded


def _judge(
    traded: Traded,
    made: SetUp,
    journal: Journal,
    day: date,
    at: datetime,
    halts: dict[str, str],
    snapshot: Snapshot | None,
    done: int,
) -> None:
    """Record what stopped or changed the decision, clear a fired stop, or void the run."""

    def add(kind: str, why: str) -> None:
        traded.events.append(Event(day, kind, why))

    for leg, flags in snapshot.flags.items() if snapshot is not None else ():
        for flag in flags:
            key = (leg, flag.session, flag.rule, flag.field)
            new = Flagged(*key, flag.price, flag.against, ())
            seen = traded.flagged.get(key, new)
            # One bar can break the first rule twice, as with a high below both zero and its low.
            if day not in seen.read_on:
                traded.flagged[key] = replace(seen, read_on=(*seen.read_on, day))
    # The first stage to halt is the cause, and each later one that reads it halts on it.
    cause = next(iter(halts), None)
    if cause not in (None, SEND_STAGE):
        words, kind = _EXPECTED.get(cause.partition("/")[0], (None, ""))
        if words is None or any(words not in part for part in halts[cause].split("; ")):
            raise Void(f"{cause} halted: {halts[cause]}", done)
        if RECOVER_STAGE in halts:
            raise Void(f"{RECOVER_STAGE} halted: {halts[RECOVER_STAGE]}", done)
        add(kind, halts[cause])
    fired = journal.view().stop.standing
    if fired is not None:
        # Send judges the day's loss on a decision the model could not make as well.
        if fired.stored is None or SEND_STAGE not in halts:
            raise Void("the loss stop fired and was not stored", done)
        said = _STOP.fullmatch(halts[SEND_STAGE])
        # Send reads the loss after an earlier stage's halt too, and names that halt first.
        after = None if cause == SEND_STAGE else halts.get(PORTFOLIO_STAGE)
        named = said and said["after"] and said["after"].partition(" holds a halt: ")[2]
        if said is None or named != after:
            raise Void(f"{SEND_STAGE} halted: {halts[SEND_STAGE]}", done)
        add(STOP, halts[SEND_STAGE])
        journal.record(
            journal.view(),
            StopClearedEntry(fired.seq, "the written test clears each firing", CLEARED_BY),
            at,
        )
        made.store.delete_if_match(loss_stop_key(ACCOUNT), fired.stored.etag)
        return
    if cause == SEND_STAGE:
        if _GATE.fullmatch(halts[cause]) is None:
            raise Void(f"{cause} halted: {halts[cause]}", done)
        add(GATE, halts[cause])
    if cause is not None:
        return
    sizing = _entry(made.storage, at, PORTFOLIO_STAGE, SIZING_OUTPUT, Sizing)
    if sizing.cut:
        add(CUT, ", ".join(sizing.cut))
    outcome = _entry(made.storage, at, SEND_STAGE, "outcome", SendOutcome)
    states = {order.state for order in outcome.orders}
    if states - {OrderState.ACKNOWLEDGED}:
        raise Void(f"an order ended {' and '.join(sorted(states))}", done)


def _fill(made: SetUp, recover: Callable, read: Snapshot, at: datetime, done: int) -> None:
    """Run one recover at `at` on the prices a decision read, which fills that decision's orders."""
    _data(made.storage, replace(read, decision_at=at), table=made.table)
    result = _run(made.storage, recover, RECOVER_STAGE, at)
    if result.halt is not None:
        raise Void(f"{RECOVER_STAGE} halted: {result.halt.reason}", done)


def _settle(
    traded: Traded,
    made: SetUp,
    journal: Journal,
    recover: Callable,
    read: Snapshot,
    done: int,
) -> None:
    """Run one recover on the session after the last, which fills the last decision's orders."""
    table = load_sessions()
    after = min(d for d in table.sessions if d > traded.sessions[-1])
    at = to_utc(after, BeforeClose(20))
    # Where data halted on the last session, its first halted one already filled every order, and
    # the snapshot from before it holds no close to value the book at.
    if journal.view().live:
        _fill(made, recover, read, at, done)
    view = journal.view()
    if view.live:
        raise Void("an order is still working after the last session", done)
    traded.fills = tuple(view.fills.values())
    traded.held = dict(view.book.positions_by_strategy.get(made.table.strategies[0].name, {}))
    for day in traded.sessions:
        if short := sorted(
            {*made.table.strategies[0].instruments} - set(traded.closes.get(day, {}))
        ):
            raise Void(f"{short[0]} has no close on a session of the span", done)
