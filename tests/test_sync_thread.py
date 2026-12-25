"""#581: execution's sync thread journals the broker's fills about once a minute between decisions.

Each pass runs here on a backtest's clock over the simulated broker, as
`tests/support/send_world.py` builds it, so a market order for the day fills
at once at the broker and stays `Acknowledged` in the journal until a stage
reads the fill. The module docstring of `execution/sync_thread.py` says what
one pass does, and docs/architecture/06-runtime.md's `### What the sync
thread does between decisions` says why.
"""

from __future__ import annotations

import inspect
import io
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from ithildinruntime.core import (
    SEND_STAGE,
    SYNC_STAGE,
    BrokerRecord,
    BrokerState,
    FillsRead,
    Halt,
    InstrumentId,
    PositionsRead,
    ReceivedPage,
    RecordKind,
    RecordsRead,
    StoreError,
    caps_key,
    kill_switch_key,
    lookup_key,
    order_id,
    sync_capture_key,
)
from ithildinruntime.execution.alarms import SYNC_LATE
from ithildinruntime.execution.brokers.alpaca import CALL_DEADLINE
from ithildinruntime.execution.brokers.faults import (
    CancelFault,
    CancelUntil,
    Faults,
    ForeignOrder,
    OrderFault,
    ReadFault,
)
from ithildinruntime.execution.sync import (
    LOOKUP_LIMIT,
    PULL_LIMIT,
    WRITE_LIMIT,
    changes,
    read_broker,
)
from ithildinruntime.execution.sync_thread import (
    _BROKER_CALL,
    ALARM_AFTER,
    INTERVAL,
    NEAR,
    PASS_LIMIT,
    READ_LIMIT,
    SyncPass,
    SyncThread,
    SyncWatch,
)
from ithildinruntime.journal import ClearEntry, Journal
from ithildinruntime.journal.chain import NumberTaken
from ithildinruntime.journal.entries import ReadEntry
from ithildinruntime.monitoring import replay
from ithildinruntime.runtime.entry import RETRY
from ithildinruntime.runtime.execution_worker import _SYNC_JOIN
from ithildinruntime.runtime.loop import Beside, ReceiveLoop
from ithildinruntime.runtime.supervisor.deadline import DAY_ORDER_WINDOW
from tests.support.journals import BY, WRITER
from tests.support.order_world import caps_blob
from tests.support.send_world import CHAN, SendWorld, strategy
from tests.support.sim_world import ACCOUNT, DEPLOYMENT, FULL, GLD, USO, after, close_of
from tests.test_kill_switch import pull, resting, switch
from tests.test_row_cancel import planted

DAYS = [FULL, after(FULL), after(FULL, 2)]
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(DAYS)}, USO: {day: 20 for day in DAYS}}
PAIR = {CHAN: {GLD: 3, USO: -5}}
MARKET = '[execution]\norder = "market"\n'
TICK = timedelta(microseconds=1)
# The decision every case sends at, 20 minutes before the second session's close.
CLOSE = close_of(DAYS[1])
DECIDED = CLOSE - timedelta(minutes=20)


def world(order: str = MARKET, send: bool = True, faults: Faults | None = None) -> SendWorld:
    """A run that sent PAIR at DECIDED, as market orders for the day unless `order` says other.

    A market order fills at once at the simulated broker, and the journal holds it
    `Acknowledged`. A market-on-close order rests until the close. `faults` shape
    the broker, and with them the send stage's result may hold a halt.
    """
    made = SendWorld(CLOSES, strategies=(strategy(execution=order),), faults=faults or Faults())
    made.ready(close_of(FULL), {CHAN: {GLD: 0, USO: 0}})
    assert made.send_stage().halt is None
    made.ready(DECIDED, PAIR)
    if send:
        result = made.send_stage()
        assert faults is not None or result.halt is None, result.halt
    return made


def sync(
    made: SendWorld,
    decisions: tuple[datetime, ...] = (DECIDED,),
    brokers: Callable[[datetime], object] | Halt | None = None,
) -> SyncPass:
    return SyncPass(
        made.account,
        brokers if brokers is not None else (lambda at: made.broker()),  # type: ignore[arg-type]
        made.storage(),
        made.clock,  # type: ignore[arg-type]
        decisions=decisions,
        deployment=DEPLOYMENT,
        run=made.run,
        release=made.release,
        config_hashes=dict(made.hashes),
    )


class Doctored:
    """A broker whose every call is the simulator's, apart from the reads a test answers."""

    def __init__(self, inner: object, reads: dict[str, Callable[..., object]]) -> None:
        self._inner = inner
        self._reads = reads

    def __getattr__(self, name: str) -> object:
        return self._reads[name] if name in self._reads else getattr(self._inner, name)


def doctored(made: SendWorld, **reads: Callable[..., object]) -> Callable[[datetime], object]:
    return lambda at: Doctored(made.broker(), reads)


def page() -> tuple[ReceivedPage, ...]:
    return (ReceivedPage(b"[]", CLOSE),)


def synced(made: SendWorld) -> list[str]:
    """Every key the sync thread stored, oldest first."""
    prefix = f"runs/{DEPLOYMENT}/{made.run}/"
    return sorted(k for k in made.store.blobs if k.startswith(prefix) and f"/{SYNC_STAGE}/" in k)


# One pass


def test_a_pass_journals_a_fill_in_one_pass_and_compares_no_holdings() -> None:
    made = world()
    assert set(made.states().values()) == {"Acknowledged"}
    rows = len(made.rows())
    passed = DECIDED + timedelta(seconds=60)
    made.clock.at = passed
    # The broker's holdings disagree with the book, and the pass compares none of them.
    odd = PositionsRead({InstrumentId("SPY"): Decimal(7)}, page(), True)
    told = sync(made, brokers=doctored(made, positions=lambda: odd))()
    key = sync_capture_key(DEPLOYMENT, made.run, DECIDED, passed, "account", 1)
    assert told == f"journaled {key}"
    assert set(made.states().values()) == {"Filled"}
    # The read entry names the capture before any fill changes the journal.
    assert made.kinds(rows) == ["read", "fill", "fill"]
    assert made.rows()[rows]["body"]["ref"]["key"] == key
    assert synced(made) == [key]
    assert key.startswith(f"runs/{DEPLOYMENT}/{made.run}/")
    assert f"/{SYNC_STAGE}/" in key


def test_a_quiet_pass_writes_nothing() -> None:
    """A pass that finds nothing new stores no capture and journals no entry."""
    made = world()
    made.clock.at = DECIDED + timedelta(seconds=60)
    assert sync(made)().startswith("journaled ")
    made.clock.at += timedelta(seconds=60)
    before = dict(made.store.blobs)
    assert sync(made)() == "quiet"
    assert made.store.blobs == before


def test_a_resting_order_reads_as_quiet() -> None:
    made = world(order='[execution]\norder = "market_on_close"\n')
    made.clock.at = DECIDED + timedelta(seconds=60)
    before = dict(made.store.blobs)
    assert sync(made)() == "quiet"
    assert made.store.blobs == before
    assert set(made.states().values()) == {"Acknowledged"}


# A pass that looks an order up


def rejected_later() -> SendWorld:
    """A pair whose first leg the broker takes and rejects later, so it no longer lists it."""
    return world(faults=Faults(orders={order_id(CHAN, DECIDED, 1): OrderFault.REJECT_LATER}))


def test_a_pass_looks_up_an_order_the_broker_no_longer_lists_and_stores_it_as_its_own() -> None:
    made = rejected_later()
    first, second = order_id(CHAN, DECIDED, 1), order_id(CHAN, DECIDED, 2)
    passed = DECIDED + timedelta(seconds=60)
    made.clock.at = passed
    rows = len(made.rows())
    assert sync(made)().startswith("journaled ")
    assert made.states() == {first: "Rejected", second: "Filled"}
    looked = sync_capture_key(DEPLOYMENT, made.run, DECIDED, passed, "lookup", 1)
    assert synced(made) == sorted(
        [sync_capture_key(DEPLOYMENT, made.run, DECIDED, passed, "account", 1), looked]
    )
    # The lookup's own `read` entry names its stored answer, ahead of the order's end.
    kinds = made.kinds(rows)
    assert kinds[:2] == ["read", "fill"] and kinds[-2:] == ["read", "rejected"]
    assert made.rows()[rows + len(kinds) - 2]["body"]["ref"]["key"] == looked
    # The replay counts it as no decision's own.
    assert not replay._LOOKUP.fullmatch(looked.rpartition("/")[2])
    # The next pass finds nothing new.
    made.clock.at += timedelta(seconds=60)
    assert sync(made)() == "quiet"


def test_a_lookup_starts_only_where_it_ends_before_the_next_decision() -> None:
    """The fill lands, and the lookup that would end past the next decision is not started."""
    made = rejected_later()
    first, second = order_id(CHAN, DECIDED, 1), order_id(CHAN, DECIDED, 2)
    later = DECIDED + timedelta(minutes=6)
    made.clock.at = later - LOOKUP_LIMIT + TICK
    told = sync(made, (DECIDED, later))()
    assert told.startswith("stopped: the sync thread stopped within 260 seconds of "), told
    assert made.states() == {first: "Acknowledged", second: "Filled"}
    assert not [k for k in synced(made) if "-lookup-" in k]
    # Where the lookup ends before the next decision, it runs.
    made = rejected_later()
    made.clock.at = later - LOOKUP_LIMIT
    assert sync(made, (DECIDED, later))().startswith("journaled ")
    assert made.states() == {first: "Rejected", second: "Filled"}


def test_a_held_account_looks_nothing_up_and_a_pass_on_it_writes_nothing() -> None:
    """`journal_read` halts at the book ahead of every lookup, so `changes` reads that as quiet."""
    made = rejected_later()
    made.clock.at = DECIDED + timedelta(seconds=60)
    fills = made.broker().fills(DECIDED).fills
    stranger = replace(fills[0], broker_order_id="b-unknown", fill_id="sim-f-9")
    read = FillsRead((*fills, stranger), page(), True)
    told = sync(made, brokers=doctored(made, fills=lambda since: read))()
    assert ", and the account is held: " in told
    first = order_id(CHAN, DECIDED, 1)
    assert made.states()[first] == "Acknowledged"
    before = dict(made.store.blobs)
    for _ in range(3):
        made.clock.at += timedelta(seconds=60)
        assert sync(made)() == "quiet"
    assert made.store.blobs == before


def test_each_kind_of_news_changes_the_journal_and_a_read_of_nothing_new_does_not() -> None:
    """`changes` answers as `journal_read` writes: a fill, an order the platform did not send, and
    an order the broker no longer lists are each news, and the read the journal holds is not."""
    made = world(order='[execution]\norder = "market_on_close"\n')
    made.clock.at = DECIDED + timedelta(seconds=60)
    path = made.path()
    view = made.account.view(lambda: None)
    whole = read_broker(path, DECIDED - timedelta(days=1))
    assert not changes(view, whole)
    listed = whole.open_orders
    stranger = replace(listed.orders[0], broker_order_id="b-unknown", client_order_id="x-1")
    cases = {
        "an order the platform did not send": replace(
            whole, open_orders=replace(listed, orders=(*listed.orders, stranger))
        ),
        "an order the broker no longer lists": replace(
            whole, open_orders=replace(listed, orders=listed.orders[1:])
        ),
    }
    for name, read in cases.items():
        assert changes(view, read), name


def test_a_pass_looks_up_no_cancel_whose_answer_the_broker_lost() -> None:
    """A `CancelSent` order the broker no longer lists keeps its cancel's own deadline, and
    recover, the kill switch's pass and execution's start look it up, so the pass is quiet."""
    first, second = order_id(CHAN, DECIDED, 1), order_id(CHAN, DECIDED, 2)
    lost = CancelUntil(CancelFault.LOSE_CONFIRMATION, DECIDED + timedelta(seconds=30))
    faults = Faults(orders={second: OrderFault.REJECT}, cancels={first: lost})
    made = world(order='[execution]\norder = "market_on_close"\n', faults=faults)
    assert made.states()[first] == "CancelSent"
    made.clock.at = DECIDED + timedelta(seconds=60)
    view = made.account.view(lambda: None)
    read = read_broker(made.path(), DECIDED - timedelta(days=1))
    cancelled = view.orders[first].broker_order_id
    assert cancelled not in {o.broker_order_id for o in read.open_orders.orders}
    assert not changes(view, read)
    before = dict(made.store.blobs)
    assert sync(made)() == "quiet"
    assert made.store.blobs == before
    assert made.states()[first] == "CancelSent"
    # Beside other news, a fee the broker booked, the pass journals the fee and still looks up
    # neither the cancel nor any cancel by the broker's id.
    made.clock.at += timedelta(seconds=60)
    fee = BrokerRecord("sim-r-1", RecordKind.FEE, Decimal("-0.05"), None, DECIDED, DECIDED, ())
    booked = RecordsRead((fee,), page(), True)
    told = sync(made, brokers=doctored(made, activities=lambda since: booked))()
    assert told.startswith("journaled "), told
    assert made.states()[first] == "CancelSent"
    assert not [k for k in synced(made) if "-lookup-" in k]


def test_a_pass_looks_up_no_cancel_by_the_brokers_id_left_pending() -> None:
    """A cancel by the broker's id the kill switch's pass left pending stays pending through a
    pass with other news, even once the switch is cleared and the broker no longer lists the row,
    because the switch's next pass and execution's start look it up."""
    made = resting()
    lose = {"": CancelFault.LOSE_REQUEST}
    (foreign,) = planted(made, ForeignOrder(USO, Decimal(3)), cancels=lose)
    pull(made)
    with pytest.raises(Halt):
        switch(made)(lambda: None)
    (row,) = made.view().pending_rows
    made.faults = Faults()
    sim = made.broker()
    sim.cancel(foreign)
    del made.store.blobs[kill_switch_key(ACCOUNT)]
    made.clock.at = DECIDED + timedelta(seconds=90)
    fee = BrokerRecord("sim-r-1", RecordKind.FEE, Decimal("-0.05"), None, DECIDED, DECIDED, ())
    booked = RecordsRead((fee,), page(), True)
    told = sync(made, brokers=doctored(made, activities=lambda since: booked))()
    assert told.startswith("journaled "), told
    assert made.view().pending_rows == (row,)
    assert not [k for k in synced(made) if "-lookup-" in k]


def stray_cancel() -> SendWorld:
    """A resting order the broker cancelled where no cancel of the platform's asked it to."""
    made = world(order='[execution]\norder = "market_on_close"\n')
    sim = made.broker()
    sim.cancel(made.view().orders[order_id(CHAN, DECIDED, 1)].broker_order_id)
    return made


def test_a_lookup_that_halts_ends_the_threads_writes_until_the_next_decision() -> None:
    """The same halting lookup is not journaled each minute: later passes of the span halt on it
    and write nothing, and the next decision's span looks again."""
    made = stray_cancel()
    later = DECIDED + timedelta(minutes=10)
    passes = sync(made, (DECIDED, later))
    made.clock.at = DECIDED + timedelta(seconds=60)
    with pytest.raises(Halt) as first:
        passes()
    assert [k for k in synced(made) if "-lookup-" in k]
    rows = len(made.rows())
    before = dict(made.store.blobs)
    for _ in range(3):
        made.clock.at += timedelta(seconds=60)
        with pytest.raises(Halt) as again:
            passes()
        assert again.value.reason.startswith("a lookup at this decision halted, ")
        assert again.value.reason.endswith(first.value.reason)
    assert made.store.blobs == before and len(made.rows()) == rows
    # The halt belongs to its decision's span, so the next decision's pass goes its own way, here
    # waiting for that decision's send result.
    made.clock.at = later + timedelta(seconds=60)
    assert passes().startswith("skipped: "), "the next span still halts on the last one's lookup"


def test_a_broker_that_does_not_answer_a_later_lookup_leaves_the_next_pass_free() -> None:
    """A halt on a lookup that stored no answer of its own ends nothing, even where an earlier
    lookup of the same pass stored one."""
    both = {order_id(CHAN, DECIDED, n): OrderFault.REJECT_LATER for n in (1, 2)}
    made = world(faults=Faults(orders=both))
    made.clock.at = DECIDED + timedelta(seconds=60)
    asked: list[str] = []

    def lookup(broker_order_id: str) -> object:
        asked.append(broker_order_id)
        if len(asked) == 2:
            raise TimeoutError("the broker did not answer")
        return made.broker().lookup(broker_order_id)

    answers = {"lookup": lookup}
    passes = sync(made, brokers=lambda at: Doctored(made.broker(), answers))
    with pytest.raises(Halt) as halted:
        passes()
    assert "TimeoutError" in halted.value.reason
    assert len([k for k in synced(made) if "-lookup-" in k]) == 1
    answers.clear()
    made.clock.at += timedelta(seconds=60)
    assert passes().startswith("journaled ")
    assert set(made.states().values()) == {"Rejected"}


@pytest.mark.parametrize("said", ["filled", "expired", "a sale filled"])
def test_an_answer_ahead_of_the_brokers_fills_leaves_one_more_pass_free(said: str) -> None:
    """A lookup that says filled, or expired with shares filled, while the fills read shows
    none of them may only be ahead of the fills, so the next pass reads again and journals the
    fill. A sale is ahead the same way. A second such halt ends the span's writes."""
    for slow in (1, 2):
        made = world()
        made.clock.at = DECIDED + timedelta(seconds=60)
        # The buy's fills show and the sale's do not, so the sale's lookup is the one ahead.
        buys = tuple(f for f in made.broker().fills(DECIDED).fills if f.qty > 0)
        empty = FillsRead(buys if said == "a sale filled" else (), page(), True)

        def expired(broker_order_id: str, made: SendWorld = made) -> object:
            ack = made.broker().lookup(broker_order_id)
            assert ack.order is not None and ack.order.filled != 0
            return replace(ack, order=replace(ack.order, state=BrokerState.EXPIRED))

        reads: dict[str, Callable[..., object]] = {"fills": lambda since, e=empty: e}
        if said == "expired":
            reads["lookup"] = expired
        passes = sync(made, brokers=lambda at, r=reads, m=made: Doctored(m.broker(), r))
        for _ in range(slow):
            with pytest.raises(Halt) as ahead:
                passes()
            assert " filled, as " in ahead.value.reason or "expired with" in ahead.value.reason, (
                ahead.value.reason
            )
            if said == "a sale filled":
                assert " with -" in ahead.value.reason, ahead.value.reason
            made.clock.at += timedelta(seconds=60)
        reads.clear()
        if slow == 1:
            assert passes().startswith("journaled ")
            assert set(made.states().values()) == {"Filled"}
        else:
            with pytest.raises(Halt) as stuck:
                passes()
            assert stuck.value.reason.startswith("a lookup at this decision halted, ")


@pytest.mark.parametrize(
    "said",
    [
        "fewer filled",
        "expired fewer",
        "the other side",
        "past its size",
        "expired past its size",
        "a sale fewer",
        "cancelled with the journal's fills",
        "rejected fewer",
        "no such order",
        "another order",
    ],
)
def test_an_answer_no_wait_explains_ends_the_spans_writes_at_its_first_halt(said: str) -> None:
    """An answer with fewer shares filled than the journal holds, a fill on the order's other
    side or past its size, no order, or another order is not the fills running late, so the next
    pass of the span halts on it and writes nothing."""
    made = world()
    first = order_id(CHAN, DECIDED, 1)
    made.clock.at = DECIDED + timedelta(seconds=60)
    every = made.broker().fills(DECIDED).fills
    fill = next(f for f in every if f.client_order_id == first)
    partly = FillsRead((replace(fill, qty=fill.qty / 3),), page(), True)
    empty = FillsRead((), page(), True)
    # The buy's fills show in full and three fifths of the sale's, so the sale's lookup is the
    # one that halts, showing a fifth.
    sale = next(f for f in every if f.qty < 0)
    sold = FillsRead(
        (*(f for f in every if f.qty > 0), replace(sale, qty=sale.qty * 3 / 5)), page(), True
    )

    def lookup(broker_order_id: str) -> object:
        ack = made.broker().lookup(broker_order_id)
        assert ack.order is not None
        if said == "fewer filled":
            return replace(ack, order=replace(ack.order, filled=ack.order.filled * 0))
        if said == "expired fewer":
            none = replace(ack.order, filled=ack.order.filled * 0, state=BrokerState.EXPIRED)
            return replace(ack, order=none)
        if said == "cancelled with the journal's fills":
            held = replace(ack.order, filled=ack.order.filled / 3, state=BrokerState.CANCELLED)
            return replace(ack, order=held)
        if said == "rejected fewer":
            none = replace(ack.order, filled=ack.order.filled * 0, state=BrokerState.REJECTED)
            return replace(ack, order=none)
        if said == "a sale fewer":
            return replace(ack, order=replace(ack.order, filled=ack.order.filled / 5))
        if said == "the other side":
            return replace(ack, order=replace(ack.order, filled=-ack.order.filled))
        if said == "past its size":
            return replace(ack, order=replace(ack.order, filled=ack.order.filled * 2))
        if said == "expired past its size":
            over = replace(ack.order, filled=ack.order.filled * 2, state=BrokerState.EXPIRED)
            return replace(ack, order=over)
        if said == "no such order":
            return replace(ack, order=None)
        return replace(ack, broker_order_id="b-another")

    fills = (
        sold
        if said == "a sale fewer"
        else partly
        if said
        in ("fewer filled", "expired fewer", "cancelled with the journal's fills", "rejected fewer")
        else empty
    )
    reads = {"fills": lambda since: fills, "lookup": lookup}
    passes = sync(made, brokers=lambda at: Doctored(made.broker(), reads))
    with pytest.raises(Halt) as halted:
        passes()
    whose = order_id(CHAN, DECIDED, 2) if said == "a sale fewer" else first
    assert whose in halted.value.reason, halted.value.reason
    rows = len(made.rows())
    made.clock.at += timedelta(seconds=60)
    with pytest.raises(Halt) as again:
        passes()
    assert again.value.reason.startswith("a lookup at this decision halted, ")
    assert len(made.rows()) == rows


def test_a_broker_that_does_not_answer_a_lookup_is_read_again_next_pass() -> None:
    """A lookup that stored no answer leaves the next pass free to look again."""
    made = rejected_later()
    first = order_id(CHAN, DECIDED, 1)
    made.clock.at = DECIDED + timedelta(seconds=60)

    def lookup(broker_order_id: str) -> object:
        raise TimeoutError("the broker did not answer")

    answers = {"lookup": lookup}
    passes = sync(made, brokers=lambda at: Doctored(made.broker(), answers))
    with pytest.raises(Halt):
        passes()
    assert not [k for k in synced(made) if "-lookup-" in k]
    answers.clear()
    made.clock.at += timedelta(seconds=60)
    assert passes().startswith("journaled ")
    assert made.states()[first] == "Rejected"


def test_no_write_starts_within_a_minute_of_the_next_decision_however_short() -> None:
    """A write of 40 seconds that would end 20 seconds before the next decision is not started."""
    made = world()
    later = DECIDED + timedelta(minutes=6)
    made.clock.at = later - PASS_LIMIT
    rows = len(made.rows())

    def slow(at: datetime) -> object:
        made.clock.at = later - 2 * WRITE_LIMIT
        return made.broker()

    def capture(number: int, op: str, key: str) -> None:
        if op == "create" and f"/{SYNC_STAGE}/" in key:
            made.clock.at = later - NEAR + TICK

    made.store.before = capture
    told = sync(made, (DECIDED, later), brokers=slow)()
    made.store.before = lambda n, op, key: None
    assert told.startswith("stopped: "), told
    assert made.rows()[rows:] == []


def test_a_read_entry_retried_after_another_writer_took_its_number_is_guarded_again(
    monkeypatch,
) -> None:
    """Another writer takes the number of the pass's `read` entry while the clock reaches the next
    decision's minute, so the retry is not started."""
    made = world()
    later = DECIDED + timedelta(minutes=6)
    made.clock.at = later - PASS_LIMIT
    rows = len(made.rows())
    record = made.account.record

    def taken(view, entry, report):  # type: ignore[no-untyped-def]
        if isinstance(entry, ReadEntry) and made.clock.at < later - NEAR:
            made.clock.at = later - NEAR + TICK
            raise NumberTaken("sim-1", view.through.seq + 1)
        return record(view, entry, report)

    monkeypatch.setattr(made.account, "record", taken)
    told = sync(made, (DECIDED, later))()
    assert told.startswith("stopped: "), told
    assert made.rows()[rows:] == []


def test_the_replay_counts_no_lookup_the_sync_thread_stored() -> None:
    """The replay counts a decision's own lookups by their file's name, which a sync's never has."""
    for name in ("account", "lookup"):
        key = sync_capture_key(DEPLOYMENT, "2026-11-03", DECIDED, DECIDED, name, 1)
        assert not replay._LOOKUP.fullmatch(key.rpartition("/")[2])
        assert f"/{SYNC_STAGE}/" in key and f"/{SEND_STAGE}/" not in key
    # The send stage's own lookup still matches, so the pattern is not simply dead.
    own = lookup_key(DEPLOYMENT, "2026-11-03", DECIDED, SEND_STAGE, 1)
    assert replay._LOOKUP.fullmatch(own.rpartition("/")[2])


@pytest.mark.parametrize("name", ["read", "fill", "order", ""])
def test_a_sync_capture_key_names_only_a_read_of_the_account_or_a_lookup(name: str) -> None:
    with pytest.raises(ValueError, match="a sync pass stores no"):
        sync_capture_key(DEPLOYMENT, "2026-11-03", DECIDED, DECIDED, name, 1)


def test_a_sync_capture_key_begins_with_the_pass_time() -> None:
    passed = DECIDED + timedelta(seconds=61, microseconds=5)
    first = sync_capture_key(DEPLOYMENT, "2026-11-03", DECIDED, passed, "lookup", 2)
    later = sync_capture_key(DEPLOYMENT, "2026-11-03", DECIDED, passed + TICK, "account", 1)
    assert first.rpartition("/")[2].endswith("-lookup-2.json")
    # Two passes of one decision store apart, in the order they ran.
    assert first < later


# When a pass skips


def skipped_before_any_decision() -> tuple[SendWorld, SyncPass]:
    made = world()
    made.clock.at = DECIDED - TICK
    return made, sync(made)


def skipped_before_the_send_result() -> tuple[SendWorld, SyncPass]:
    made = world(send=False)
    made.clock.at = DECIDED + timedelta(seconds=60)
    return made, sync(made)


def skipped_from_the_close() -> tuple[SendWorld, SyncPass]:
    made = world()
    made.clock.at = CLOSE
    return made, sync(made)


def skipped_near_the_next_decision() -> tuple[SendWorld, SyncPass]:
    made = world()
    later = DECIDED + timedelta(minutes=6)
    made.clock.at = later - PASS_LIMIT + TICK
    return made, sync(made, (DECIDED, later))


def skipped_with_no_broker() -> tuple[SendWorld, SyncPass]:
    made = world()
    made.clock.at = DECIDED + timedelta(seconds=60)
    return made, sync(made, brokers=Halt("the stage table runs no send stage"))


def lost_answer() -> SendWorld:
    """A run whose first leg's answer is lost, and whose every list of the broker's orders fails.

    So the send stage's lookups of that leg, every 30 seconds for 2 minutes (#580), each
    fail, and the journal holds it `InDoubt`.
    """
    unlisted = dict.fromkeys((("orders", n) for n in range(1, 20)), ReadFault.FAILS)
    first = order_id(CHAN, DECIDED, 1)
    return world(faults=Faults(orders={first: OrderFault.LOSE_ANSWER}, reads=unlisted))


def skipped_in_doubt() -> tuple[SendWorld, SyncPass]:
    made = lost_answer()
    made.clock.at = DECIDED + timedelta(seconds=60)
    return made, sync(made)


def skipped_near_the_close() -> tuple[SendWorld, SyncPass]:
    made = world()
    made.clock.at = CLOSE - PASS_LIMIT + TICK
    return made, sync(made)


SKIPS = {
    "in doubt": (skipped_in_doubt, "may be with the broker under no id"),
    "near the close": (skipped_near_the_close, f"a pass could not end before {CLOSE.isoformat()}"),
    "before any decision": (skipped_before_any_decision, "no decision's time has passed"),
    "before the send result": (skipped_before_the_send_result, "is not stored"),
    "from the close": (skipped_from_the_close, f"the session closed at {CLOSE.isoformat()}"),
    "near the next decision": (skipped_near_the_next_decision, "a pass could not end before"),
    "with no broker": (skipped_with_no_broker, "this run has no broker"),
}


@pytest.mark.parametrize("case", SKIPS)
def test_each_skip_counts_as_finished(case: str) -> None:
    build, said = SKIPS[case]
    made, one = build()
    before = dict(made.store.blobs)
    told: list[str] = []
    watch = SyncWatch(lambda alarm: pytest.fail(alarm.reason), "one", "step")
    SyncThread(
        lambda ending: told.append(one(ending)) or "",
        watch,
        wait=lambda s: True,
        ending=lambda: False,
    ).run()
    assert len(told) == 1 and told[0].startswith("skipped: ") and said in told[0], told
    assert watch._finished == 1 and watch._halt is None
    assert made.store.blobs == before


def test_a_pass_starts_where_one_at_its_limit_ends_before_the_next_decision() -> None:
    made = world()
    later = DECIDED + timedelta(minutes=6)
    made.clock.at = later - PASS_LIMIT
    assert sync(made, (DECIDED, later))().startswith("journaled ")


def test_a_pass_skips_while_an_order_may_be_with_the_broker_under_no_id() -> None:
    """The first leg's answer is lost, so the journal holds it `InDoubt`, and the pass skips."""
    first = order_id(CHAN, DECIDED, 1)
    made = lost_answer()
    assert made.states()[first] == "InDoubt"
    made.clock.at = DECIDED + timedelta(seconds=60)
    before = dict(made.store.blobs)
    assert sync(made)() == f"skipped: the order {first} may be with the broker under no id"
    assert made.store.blobs == before


# The bounds a pass holds


def test_no_entry_lands_after_the_next_decision_with_each_write_at_its_limit() -> None:
    """The reads end late and each journal write takes its whole limit, and every write that
    starts ends before the next decision, while the pass stops short of one that could not."""
    made = world()
    later = DECIDED + timedelta(minutes=6)
    made.clock.at = later - PASS_LIMIT
    rows = len(made.rows())
    starts: list[datetime] = []

    def slow(at: datetime) -> object:
        made.clock.at = later - timedelta(seconds=100)
        return made.broker()

    def write(number: int, op: str, key: str) -> None:
        if op == "create" and key.startswith("journal/"):
            starts.append(made.clock.at)
            made.clock.at += WRITE_LIMIT

    made.store.before = write
    told = sync(made, (DECIDED, later), brokers=slow)()
    made.store.before = lambda n, op, key: None
    assert told.startswith("stopped: the sync thread stopped within 60 seconds of "), told
    assert made.kinds(rows) == ["read", "fill"]
    assert starts and all(start <= later - NEAR for start in starts)
    assert all(start + WRITE_LIMIT <= later for start in starts)
    # The next reader journals what the pass left.
    assert sorted(made.states().values()) == ["Acknowledged", "Filled"]


def test_a_pass_that_meets_the_next_decision_before_it_writes_writes_nothing() -> None:
    made = world()
    later = DECIDED + timedelta(minutes=6)
    made.clock.at = later - PASS_LIMIT
    before = dict(made.store.blobs)

    def slow(at: datetime) -> object:
        made.clock.at = later - NEAR + TICK
        return made.broker()

    told = sync(made, (DECIDED, later), brokers=slow)()
    assert told.startswith("stopped: "), told
    assert made.store.blobs == before
    assert set(made.states().values()) == {"Acknowledged"}


def test_a_pass_past_its_limit_halts_before_it_writes() -> None:
    made = world()
    started = DECIDED + timedelta(seconds=60)
    made.clock.at = started
    before = dict(made.store.blobs)

    def slow(at: datetime) -> object:
        # The pass's limit is elapsed time, so the monotonic reading moves, and the time of day
        # stays far from the close.
        made.clock.elapsed += (PASS_LIMIT - 2 * WRITE_LIMIT).total_seconds() + 1e-6
        return made.broker()

    with pytest.raises(Halt, match="reached its limit of 240 seconds"):
        sync(made, brokers=slow)()
    assert made.store.blobs == before


def test_the_pass_limit_counts_elapsed_time_and_not_the_time_of_day() -> None:
    """A clock stepped forward, with no time elapsed, leaves the pass inside its limit."""
    made = world()
    made.clock.at = DECIDED + timedelta(seconds=60)

    def stepped(at: datetime) -> object:
        made.clock.at += PASS_LIMIT
        return made.broker()

    assert sync(made, brokers=stepped)().startswith("journaled ")


def test_a_pass_stops_between_steps_once_the_process_ends() -> None:
    made = world()
    made.clock.at = DECIDED + timedelta(seconds=60)
    before = dict(made.store.blobs)
    watch = SyncWatch(lambda alarm: pytest.fail(alarm.reason), "one", "step")
    ended: list[bool] = []

    def ending() -> bool:
        # The thread's own check passes, and the pass's first step meets the end.
        ended.append(True)
        return len(ended) > 1

    SyncThread(sync(made), watch, wait=lambda s: pytest.fail("waited"), ending=ending).run()
    assert made.store.blobs == before
    assert watch._finished == 0 and watch._halt is None


def test_the_limits_fit_one_another() -> None:
    # A pass's reads and its first two writes fit inside its limit.
    assert READ_LIMIT <= PASS_LIMIT
    # The alarm waits longer than an interval and a pass at its limit.
    assert INTERVAL + PASS_LIMIT.total_seconds() < ALARM_AFTER
    # One pass at its limit fits inside the window #585 judges a day order in.
    assert PASS_LIMIT < DAY_ORDER_WINDOW
    # A lookup is the broker's call and three writes, each after a read of the journal.
    assert LOOKUP_LIMIT == _BROKER_CALL + 6 * WRITE_LIMIT
    # The docs quote it as 260 seconds.
    assert LOOKUP_LIMIT == timedelta(seconds=260)
    # The alarm's title says 6 minutes, and the drill expects its page within 7 of a fault.
    assert ALARM_AFTER == 360 and ALARM_AFTER + INTERVAL <= 420
    # The worker's wait for the thread at shutdown fits well inside the watchdog's 30 seconds,
    # which the loop's own heartbeat limit copies.
    beat = inspect.signature(ReceiveLoop.__init__).parameters["heartbeat_limit"].default
    assert _SYNC_JOIN <= beat / 2


def test_the_limits_hold_the_deadlines_they_copy() -> None:
    """A write's limit is the store's retry deadline and one try past it, and a broker call's is
    the broker's own deadline, so raising either source fails here."""
    assert WRITE_LIMIT >= 2 * RETRY.deadline
    assert _BROKER_CALL.total_seconds() >= CALL_DEADLINE


# When a pass halts


def test_a_hold_the_pass_journals_counts_as_finished_and_a_dispute_does_not() -> None:
    made = world()
    made.clock.at = DECIDED + timedelta(seconds=60)
    assert sync(made)().startswith("journaled ")
    first, second = made.broker().fills(DECIDED).fills
    # A fill no order of the platform's takes is kept as unmatched, which holds the account.
    stranger = replace(second, broker_order_id="b-unknown", fill_id="sim-f-9")
    read = FillsRead((first, second, stranger), page(), True)
    made.clock.at += timedelta(seconds=60)
    watch = SyncWatch(lambda alarm: pytest.fail(alarm.reason), "one", "step")
    told: list[str] = []
    one = sync(made, brokers=doctored(made, fills=lambda since: read))
    SyncThread(
        lambda e: told.append(one(e)) or "", watch, wait=lambda s: True, ending=lambda: False
    ).run()
    assert told[0].startswith("journaled ") and ", and the account is held: " in told[0], told
    assert watch._finished == 1
    assert made.kinds()[-2:] == ["read", "unmatched_fill"]
    # A fill in dispute beside the hold halts the pass, which does not finish.
    disputed = FillsRead((replace(first, price=first.price + 1), second), page(), True)
    made.clock.at += timedelta(seconds=60)
    one = sync(made, brokers=doctored(made, fills=lambda since: disputed))
    SyncThread(one, watch, wait=lambda s: True, ending=lambda: False).run()
    assert watch._finished == 1
    assert watch._halt is not None and "is in dispute" in watch._halt


def test_a_halt_beside_a_hold_that_is_not_the_holds_own_does_not_finish() -> None:
    """With an unmatched fill held, a pass whose journal write fails has not finished."""
    made = world()
    made.clock.at = DECIDED + timedelta(seconds=60)
    assert sync(made)().startswith("journaled ")
    first, second = made.broker().fills(DECIDED).fills
    stranger = replace(second, broker_order_id="b-unknown", fill_id="sim-f-9")
    held = FillsRead((first, second, stranger), page(), True)
    made.clock.at += timedelta(seconds=60)
    assert (
        ", and the account is held: " in sync(made, brokers=doctored(made, fills=lambda s: held))()
    )
    another = replace(stranger, fill_id="sim-f-10")
    more = FillsRead((first, second, stranger, another), page(), True)
    made.clock.at += timedelta(seconds=60)
    made.store.refuse(("create", "journal/"))
    watch = SyncWatch(lambda alarm: None, "one", "step")
    one = sync(made, brokers=doctored(made, fills=lambda s: more))
    SyncThread(one, watch, wait=lambda s: True, ending=lambda: False).run()
    assert watch._finished == 0
    assert watch._halt is not None and "keeps an unmatched fill" not in watch._halt


def test_a_fill_in_dispute_halts_the_pass_and_it_does_not_finish() -> None:
    made = world()
    made.clock.at = DECIDED + timedelta(seconds=60)
    assert sync(made)().startswith("journaled ")
    first, second = made.broker().fills(DECIDED).fills
    read = FillsRead((replace(first, price=first.price + 1), second), page(), True)
    made.clock.at += timedelta(seconds=60)
    watch = SyncWatch(lambda alarm: pytest.fail(alarm.reason), "one", "step")
    one = sync(made, brokers=doctored(made, fills=lambda since: read))
    SyncThread(one, watch, wait=lambda s: True, ending=lambda: False).run()
    assert watch._finished == 0
    assert watch._halt is not None and "is in dispute" in watch._halt
    # A pass past it reads the dispute again and finishes no pass either.
    made.clock.at += timedelta(seconds=60)
    with pytest.raises(Halt, match="is in dispute"):
        sync(made)()


@pytest.mark.parametrize("held", [False, True], ids=["alone", "beside an unmatched fill"])
def test_a_pass_past_a_dispute_a_clear_released_finishes(held: bool) -> None:
    """The repeat still comes with each read, and the pass journals it no second time."""
    made = world()
    made.store.put(caps_key(ACCOUNT), caps_blob(made.caps, ACCOUNT, {"release_needs_blob": False}))
    made.clock.at = DECIDED + timedelta(seconds=60)
    assert sync(made)().startswith("journaled ")
    first, second = made.broker().fills(DECIDED).fills
    both = (replace(first, price=first.price + 1), second)
    made.clock.at += timedelta(seconds=60)
    with pytest.raises(Halt, match="is in dispute"):
        sync(made, brokers=doctored(made, fills=lambda s: FillsRead(both, page(), True)))()
    journal = Journal(made.store, ACCOUNT, WRITER)
    (dispute,) = journal.view().disputes
    clear = ClearEntry(str(dispute.seq), None, "the first is the broker's own", BY)
    journal.record(journal.view(), clear, made.clock.at)
    if held:
        # A hold of an unmatched fill counts as finished only where no dispute stands beside it.
        both += (replace(second, broker_order_id="b-unknown", fill_id="sim-f-9"),)
    made.clock.at += timedelta(seconds=60)
    watch = SyncWatch(lambda alarm: pytest.fail(alarm.reason), "one", "step")
    one = sync(made, brokers=doctored(made, fills=lambda s: FillsRead(both, page(), True)))
    told: list[str] = []
    SyncThread(
        lambda e: told.append(one(e)) or "", watch, wait=lambda s: True, ending=lambda: False
    ).run()
    assert watch._finished == 1, watch._halt
    # The pass goes on past the dispute, so it says what it journaled beside the hold.
    assert len(told) == 1 and (", and the account is held: " in told[0]) is held, told
    # Nor does the next one halt at its start on the hold the journal now has.
    made.clock.at += timedelta(seconds=60)
    assert one() == "quiet"
    assert made.kinds().count("disputed_fill") == 1


def test_a_broker_that_does_not_answer_halts_and_journals_nothing() -> None:
    made = world()
    made.clock.at = DECIDED + timedelta(seconds=60)
    before = dict(made.store.blobs)
    short = FillsRead((), page(), False)
    with pytest.raises(Halt, match="did not come whole, so the sync thread journaled nothing"):
        sync(made, brokers=doctored(made, fills=lambda since: short))()
    assert made.store.blobs == before


@pytest.mark.parametrize("chained", [False, True], ids=["alone", "chained"])
def test_an_error_a_pass_did_not_expect_is_caught_and_its_traceback_written(
    monkeypatch, chained: bool
) -> None:
    """Every line of the traceback carries the mark, the blank lines of a chained one included."""
    err = io.StringIO()
    monkeypatch.setattr("sys.stderr", err)
    watch = SyncWatch(lambda alarm: pytest.fail(alarm.reason), "one", "step")

    def broken(ending: Callable[[], bool]) -> str:
        if chained:
            raise KeyError("a bug") from ValueError("its cause")
        raise KeyError("a bug")

    waits: list[float] = []

    def wait(seconds: float) -> bool:
        waits.append(seconds)
        return len(waits) == 2

    SyncThread(broken, watch, wait=wait, ending=lambda: False).run()
    # The thread lives on past the error, and passes again after its interval.
    assert waits == [INTERVAL, INTERVAL]
    assert watch._finished == 0
    assert watch._halt is not None and watch._halt.startswith("the pass raised KeyError, ")
    lines = err.getvalue().splitlines()
    assert lines and all(line.startswith("| ") for line in lines)
    assert "KeyError" in lines[-1]
    assert ("| " in lines and "| ValueError: its cause" in lines) is chained


# The alarm


class Pages:
    def __init__(self) -> None:
        self.sent: list[object] = []

    def __call__(self, alarm: object) -> None:
        self.sent.append(alarm)


def test_the_alarm_pages_once_no_pass_has_finished_for_6_minutes() -> None:
    pages = Pages()
    watch = SyncWatch(pages, "ithildin-execution-1", "restart it")
    watch.tick(0.0)
    watch.tick(ALARM_AFTER - 0.001)
    assert pages.sent == []
    watch.tick(ALARM_AFTER)
    (alarm,) = pages.sent
    assert alarm.cause == f"{SYNC_LATE.cause}:ithildin-execution-1"  # type: ignore[attr-defined]
    assert alarm.reason.startswith(  # type: ignore[attr-defined]
        "execution's sync thread on ithildin-execution-1 has finished no pass for 6 minutes. "
        "No pass is running, so the thread may have stopped or never started. "
    )
    assert alarm.reason.endswith("The owner's step: restart it")  # type: ignore[attr-defined]
    # It is sent again each minute while no pass finishes, and not between.
    watch.tick(ALARM_AFTER + 59)
    assert len(pages.sent) == 1
    watch.tick(ALARM_AFTER + 60)
    assert len(pages.sent) == 2


def test_the_alarm_names_the_last_halt_and_stops_once_a_pass_finishes() -> None:
    pages = Pages()
    watch = SyncWatch(pages, "two", "step")
    watch.tick(0.0)
    watch.halted("the broker's fills did not come whole")
    watch.tick(ALARM_AFTER)
    (alarm,) = pages.sent
    assert "The last pass halted: the broker's fills did not come whole. " in alarm.reason  # type: ignore[attr-defined]
    watch.finished()
    for now in (ALARM_AFTER + 60, ALARM_AFTER + 120, 2 * ALARM_AFTER - 0.001):
        watch.tick(now)
    assert len(pages.sent) == 1
    # Counting starts again from the tick that saw the finish, and the halt it cleared is gone.
    watch.tick(ALARM_AFTER + 60 + ALARM_AFTER)
    assert len(pages.sent) == 2
    assert "No pass is running" in pages.sent[1].reason  # type: ignore[attr-defined]
    assert "The last pass halted" not in pages.sent[1].reason  # type: ignore[attr-defined]


def test_the_alarm_names_a_pass_still_running_and_not_the_halt_before_it() -> None:
    """A read that failed and then a pass slow in its lookups pages as the slow pass once it has
    run past its limit, and a pass still within its limit leaves the page naming the halt."""
    for began, named in ((ALARM_AFTER - 60, "TimeoutError"), (60.0, "A pass has run for 5 ")):
        pages = Pages()
        watch = SyncWatch(pages, "one", "step")
        watch.tick(0.0)
        watch.started()
        watch.halted("the broker's fills failed with TimeoutError")
        watch.tick(began - 1)
        watch.started()
        watch.tick(began)
        watch.tick(ALARM_AFTER)
        (alarm,) = pages.sent
        reason = alarm.reason  # type: ignore[attr-defined]
        assert named in reason, reason
        assert ("TimeoutError" in reason) == (named == "TimeoutError")


def test_the_alarm_names_a_running_pass_from_the_pass_limit_and_never_an_ended_one(
    monkeypatch,
) -> None:
    """A pass that has run exactly its limit is named over an earlier halt, one a second short is
    not, a pass with no halt before it is named however short, and a pass that halted or finished
    and started no other is never named."""
    limit = PASS_LIMIT.total_seconds()
    halt = "the broker's fills failed with TimeoutError"
    # The page reads the lookup's seconds from the limit, so a limit moved moves the page.
    monkeypatch.setattr(
        "ithildinruntime.execution.sync_thread.LOOKUP_LIMIT", timedelta(seconds=300)
    )
    restart = (
        "For a stuck pass or a dead thread, restart this instance's execution unit, but only "
        "before the close and once the send result of the latest decision whose time has passed "
        "is stored, so the restart stops no send. After the close restart nothing, since the read "
        "after the close journals the fills. "
    )
    cases = {
        "at the limit": (True, "running", ALARM_AFTER - limit, "A pass has run for 4 "),
        "a second short": (True, "running", ALARM_AFTER - limit + 1, "The last pass halted: "),
        "no halt before": (False, "running", ALARM_AFTER - 60, "A pass has run for 1 "),
        "halted": (False, "halted", 0.0, "The last pass halted: "),
        "finished": (False, "finished", 0.0, "No pass is running, "),
    }
    for name, (before, end, began, named) in cases.items():
        pages = Pages()
        watch = SyncWatch(pages, "one", "step")
        watch.tick(0.0)
        if before:
            watch.started()
            watch.halted(halt)
        watch.started()
        watch.tick(began)
        if end == "halted":
            watch.halted(halt)
        elif end == "finished":
            watch.finished()
            watch.tick(1.0)
        watch.tick(ALARM_AFTER + (1.0 if end == "finished" else 0.0))
        (alarm,) = pages.sent
        reason = alarm.reason  # type: ignore[attr-defined]
        assert named in reason, (name, reason)
        if named.startswith("A pass has run for 4 "):
            assert "where 300 seconds remain" in reason, reason
            assert "past the next decision or the close is likely stuck. " in reason, reason
        # The one restart the page gives waits until no send can be running.
        assert reason.count(restart) == 1, (name, reason)


@pytest.mark.parametrize("death", [SystemExit(3), KeyboardInterrupt()])
def test_a_thread_that_dies_pages_its_death_and_not_a_pass_still_running(
    monkeypatch, death: BaseException
) -> None:
    """The page names the death. SystemExit's traceback is written by hand, since Python's own
    hook writes none for it and writes every other one."""
    err = io.StringIO()
    monkeypatch.setattr("sys.stderr", err)
    pages = Pages()
    watch = SyncWatch(pages, "one", "step")
    kind = type(death).__name__

    def dies(ending: Callable[[], bool]) -> str:
        raise death

    watch.tick(0.0)
    with pytest.raises(type(death)):
        SyncThread(dies, watch, wait=lambda seconds: True, ending=lambda: False).run()
    watch.tick(PASS_LIMIT.total_seconds() + ALARM_AFTER)
    (alarm,) = pages.sent
    assert f"The last pass halted: the thread died of {kind}. " in alarm.reason  # type: ignore[attr-defined]
    if kind != "SystemExit":
        assert err.getvalue() == ""
        return
    lines = err.getvalue().splitlines()
    assert lines and all(line.startswith("| ") for line in lines)
    assert lines[0] == "| Traceback (most recent call last):", lines
    assert any("in dies" in line for line in lines), lines
    assert "SystemExit" in lines[-1]


class Unwritable:
    """A host's journal that refuses every write, as a full disk does with `OSError` and a
    closed stream with `ValueError`."""

    def __init__(self, refusal: Exception) -> None:
        self.refusal = refusal

    def write(self, text: str) -> int:
        raise self.refusal


@pytest.mark.parametrize(
    "refusal",
    [OSError("the journal cannot be written"), ValueError("I/O operation on closed file.")],
    ids=["full", "closed"],
)
@pytest.mark.parametrize("raised", [KeyError("a bug"), SystemExit(3)])
def test_a_journal_that_cannot_be_written_loses_only_the_traceback(
    monkeypatch, raised: BaseException, refusal: Exception
) -> None:
    """The halt is kept, a pass's error leaves the thread passing again, and a death still ends
    it, so the page names what happened rather than a pass still running."""
    monkeypatch.setattr("sys.stderr", Unwritable(refusal))
    watch = SyncWatch(lambda alarm: None, "one", "step")
    waits: list[float] = []

    def broken(ending: Callable[[], bool]) -> str:
        raise raised

    def wait(seconds: float) -> bool:
        waits.append(seconds)
        return len(waits) == 2

    thread = SyncThread(broken, watch, wait=wait, ending=lambda: False)
    if isinstance(raised, SystemExit):
        with pytest.raises(SystemExit):
            thread.run()
        assert watch._halt == "the thread died of SystemExit"
    else:
        thread.run()
        assert waits == [INTERVAL, INTERVAL]
        assert watch._halt is not None and watch._halt.startswith("the pass raised KeyError, ")
    assert not watch._running


def test_the_alarm_waits_longer_than_an_interval_and_a_pass_at_its_limit() -> None:
    """A thread that passes each interval, each pass at its limit, never pages."""
    pages = Pages()
    watch = SyncWatch(pages, "one", "step")
    now = 0.0
    watch.tick(now)
    for _ in range(20):
        # A tick each second through one interval and one pass at its limit, then the finish.
        for _ in range(int(INTERVAL + PASS_LIMIT.total_seconds())):
            now += 1
            watch.tick(now)
        watch.finished()
    assert pages.sent == []


def test_two_instances_page_apart() -> None:
    pages = Pages()
    one, two = SyncWatch(pages, "one", "step"), SyncWatch(pages, "two", "step")
    for watch in (one, two):
        watch.tick(0.0)
        watch.tick(ALARM_AFTER)
    causes = [a.cause for a in pages.sent]  # type: ignore[attr-defined]
    assert causes == [f"{SYNC_LATE.cause}:one", f"{SYNC_LATE.cause}:two"]


# The thread


def test_the_thread_passes_each_interval_until_the_process_ends() -> None:
    passes: list[int] = []
    waits: list[float] = []
    watch = SyncWatch(lambda alarm: pytest.fail(alarm.reason), "one", "step")

    def wait(seconds: float) -> bool:
        waits.append(seconds)
        return len(waits) == 3

    SyncThread(lambda e: passes.append(1) or "quiet", watch, wait=wait, ending=lambda: False).run()
    assert len(passes) == 3 and waits == [INTERVAL] * 3
    assert watch._finished == 3


def test_a_page_sent_while_a_pass_runs_names_that_pass() -> None:
    pages = Pages()
    watch = SyncWatch(pages, "one", "step")

    def slow(ending: Callable[[], bool]) -> str:
        watch.tick(0.0)
        watch.tick(ALARM_AFTER)
        return "quiet"

    SyncThread(slow, watch, wait=lambda seconds: True, ending=lambda: False).run()
    (alarm,) = pages.sent
    assert "A pass has run for 6 minutes, " in alarm.reason  # type: ignore[attr-defined]


def test_a_stored_send_result_wakes_the_thread_and_no_other_does() -> None:
    from ithildinruntime.runtime import execution_worker

    worker = execution_worker.ExecutionWorker.__new__(execution_worker.ExecutionWorker)
    import threading

    worker._wake = threading.Event()
    worker._stored("recover", DECIDED)
    assert not worker._wake.is_set()
    worker._stored(SEND_STAGE, DECIDED)
    assert worker._wake.is_set()


def test_beside_carries_the_ticker_and_the_word_on_a_result() -> None:
    ticks: list[float] = []
    stored: list[tuple[str, datetime]] = []
    beside = Beside(tick=ticks.append, stored=lambda stage, at: stored.append((stage, at)))
    beside.tick(1.5)
    beside.stored(SEND_STAGE, DECIDED)
    assert ticks == [1.5] and stored == [(SEND_STAGE, DECIDED)]


# An order or fill the platform did not send

PULLER = "arn:aws:iam::000000000000:role/ithildin-paper-execution"


def strangers(made: SendWorld, count: int) -> Callable[[datetime], object]:
    """The broker as it stands, its fills joined by `count` the platform did not send."""
    made.caller = lambda: PULLER
    made.restart()
    made.clock.at = DECIDED + timedelta(seconds=60)
    assert sync(made)().startswith("journaled ")
    fills = made.broker().fills(DECIDED).fills
    odd = [
        replace(fills[-1], broker_order_id=f"b-unknown-{n}", fill_id=f"sim-f-{9 + n}")
        for n in range(count)
    ]
    return doctored(made, fills=lambda since: FillsRead((*fills, *odd), page(), True))


def test_a_quiet_pass_makes_a_pull_still_owed() -> None:
    """A pull whose create failed stays owed, and the next pass finds nothing new yet makes it."""
    made = world()
    brokers = strangers(made, 1)
    key = kill_switch_key(ACCOUNT)

    def refuse(number: int, op: str, at: str) -> None:
        if op == "create" and at == key:
            raise StoreError(key, "503 SlowDown")

    made.store.before = refuse
    made.clock.at += timedelta(seconds=60)
    with pytest.raises(Halt, match="the pull under outside-"):
        sync(made, brokers=brokers)()
    assert key not in made.store.blobs
    made.store.before = lambda n, op, at: None
    made.clock.at += timedelta(seconds=60)
    assert sync(made, brokers=brokers)() == "quiet"
    assert key in made.store.blobs
    assert made.kinds()[-1] == "switch_pull_named"
    # Once the journal names the pull, a quiet pass near the next decision owes no write.
    later = DECIDED + timedelta(minutes=6)
    made.clock.at = later - PASS_LIMIT

    def slow(at: datetime) -> object:
        made.clock.at = later - 2 * WRITE_LIMIT + TICK
        return brokers(at)

    assert sync(made, (DECIDED, later), brokers=slow)() == "quiet"


def test_a_pass_the_guard_stops_leaves_the_pull_to_the_next_reader() -> None:
    """No write starts near the next decision, the pull included, so recover makes it."""
    made = world()
    base = strangers(made, 2)
    later = DECIDED + timedelta(minutes=6)
    made.clock.at = later - PASS_LIMIT
    rows = len(made.rows())

    def slow(at: datetime) -> object:
        made.clock.at = later - timedelta(seconds=100)
        return base(at)

    def write(number: int, op: str, key: str) -> None:
        if op == "create" and key.startswith("journal/"):
            made.clock.at += WRITE_LIMIT

    made.store.before = write
    told = sync(made, (DECIDED, later), brokers=slow)()
    made.store.before = lambda n, op, key: None
    assert told.startswith("stopped: the sync thread stopped within 60 seconds of "), told
    assert made.kinds(rows) == ["read", "unmatched_fill"]
    assert kill_switch_key(ACCOUNT) not in made.store.blobs


def test_a_pass_whose_read_is_short_still_makes_a_pull_still_owed_and_halts_on_the_read() -> None:
    """A pass that reads the broker makes a pull still owed before it halts on what it read."""
    made = world()
    strangers(made, 1)
    key = kill_switch_key(ACCOUNT)
    fills = made.broker().fills(DECIDED).fills
    odd = replace(fills[-1], broker_order_id="b-unknown-0", fill_id="sim-f-9")
    whole = doctored(made, fills=lambda since: FillsRead((*fills, odd), page(), True))

    def refuse(number: int, op: str, at: str) -> None:
        if op == "create" and at == key:
            raise StoreError(key, "503 SlowDown")

    made.store.before = refuse
    made.clock.at += timedelta(seconds=60)
    with pytest.raises(Halt, match="the pull under outside-"):
        sync(made, brokers=whole)()
    made.store.before = lambda n, op, at: None
    made.clock.at += timedelta(seconds=60)
    short = doctored(made, fills=lambda since: FillsRead((), page(), False))
    with pytest.raises(Halt, match="^the broker's fills did not come whole, so the sync thread"):
        sync(made, brokers=short)()
    assert key in made.store.blobs


def owed_pull(made: SendWorld) -> tuple[str, list[object]]:
    """A pull left owed by a refused create, the switch's key and the fills that owe it."""
    strangers(made, 1)
    key = kill_switch_key(ACCOUNT)
    fills = made.broker().fills(DECIDED).fills
    odd = replace(fills[-1], broker_order_id="b-unknown-0", fill_id="sim-f-9")

    def refuse(number: int, op: str, at: str) -> None:
        if op == "create" and at == key:
            raise StoreError(key, "503 SlowDown")

    made.store.before = refuse
    made.clock.at += timedelta(seconds=60)
    whole = doctored(made, fills=lambda since: FillsRead((*fills, odd), page(), True))
    with pytest.raises(Halt, match="the pull under outside-"):
        sync(made, brokers=whole)()
    return key, [*fills, odd]


def test_a_pass_that_halts_on_a_dispute_still_makes_a_pull_still_owed() -> None:
    made = world()
    key, (first, *rest) = owed_pull(made)
    disputed = FillsRead((replace(first, price=first.price + 1), *rest), page(), True)
    made.clock.at += timedelta(seconds=60)
    with pytest.raises(Halt):
        sync(made, brokers=doctored(made, fills=lambda since: disputed))()
    assert key not in made.store.blobs
    made.store.before = lambda n, op, at: None
    made.clock.at += timedelta(seconds=60)
    with pytest.raises(Halt, match="is in dispute"):
        sync(made, brokers=doctored(made, fills=lambda since: disputed))()
    assert key in made.store.blobs


def test_a_pass_that_skips_on_an_order_in_doubt_after_its_read_still_makes_a_pull_still_owed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another writer's order in doubt, seen only after the read, skips the pass after the pull."""
    from ithildinruntime.execution import sync_thread

    made = world()
    key, fills = owed_pull(made)
    made.store.before = lambda n, op, at: None
    seen = [0]

    def doubtful(view: object) -> str | None:
        seen[0] += 1
        return "o-1" if seen[0] == 2 else None

    monkeypatch.setattr(sync_thread, "_doubtful", doubtful)
    made.clock.at += timedelta(seconds=60)
    read = FillsRead(tuple(fills), page(), True)
    told = sync(made, brokers=doctored(made, fills=lambda since: read))()
    assert told == "skipped: the order o-1 may be with the broker under no id"
    assert key in made.store.blobs


def test_a_quiet_pass_at_its_limit_names_the_pull_it_still_owes() -> None:
    """The late page quotes this halt, so it says a pull is still owed."""
    made = world()
    key, fills = owed_pull(made)
    made.store.before = lambda n, op, at: None
    read = FillsRead(tuple(fills), page(), True)

    def slow(since: datetime) -> object:
        made.clock.elapsed += (PASS_LIMIT - PULL_LIMIT).total_seconds() + 1
        return read

    made.clock.at += timedelta(seconds=60)
    with pytest.raises(Halt) as raised:
        sync(made, brokers=doctored(made, fills=slow))()
    reason = raised.value.reason
    assert reason.startswith("the sync thread's pass reached its limit of 240 seconds"), reason
    assert "The kill switch pull still owed under outside-" in reason, reason
    assert key not in made.store.blobs


def test_a_short_read_whose_pull_meets_the_next_decision_keeps_its_own_halt() -> None:
    """A pull that would end past the next decision is left to recover, and the pass halts."""
    made = world()
    key, fills = owed_pull(made)
    made.store.before = lambda n, op, at: None
    later = DECIDED + timedelta(minutes=6)
    made.clock.at = later - PASS_LIMIT

    def short(since: datetime) -> object:
        made.clock.at = later - PULL_LIMIT + TICK
        return FillsRead((), page(), False)

    with pytest.raises(Halt) as raised:
        sync(made, (DECIDED, later), brokers=doctored(made, fills=short))()
    reason = raised.value.reason
    assert (
        reason
        == "the broker's fills did not come whole, so the sync thread journaled nothing it read"
    )
    assert key not in made.store.blobs


def test_a_pass_with_new_entries_stopped_at_its_limit_names_the_pull_it_still_owes() -> None:
    made = world()
    key, fills = owed_pull(made)
    made.store.before = lambda n, op, at: None
    more = (*fills, replace(fills[-1], broker_order_id="b-unknown-1", fill_id="sim-f-10"))
    read = FillsRead(tuple(more), page(), True)

    def slow(since: datetime) -> object:
        made.clock.elapsed += (PASS_LIMIT - 2 * WRITE_LIMIT).total_seconds() + 1
        return read

    made.clock.at += timedelta(seconds=60)
    with pytest.raises(Halt) as raised:
        sync(made, brokers=doctored(made, fills=slow))()
    reason = raised.value.reason
    assert reason.startswith("the sync thread's pass reached its limit of 240 seconds"), reason
    assert "The kill switch pull still owed under outside-" in reason, reason
    assert key not in made.store.blobs


def test_a_short_read_whose_pull_meets_the_outage_keeps_its_own_halt_and_the_pulls_words() -> None:
    made = world()
    key, fills = owed_pull(made)
    made.store.refuse(("create", "journal/"))
    made.clock.at += timedelta(seconds=60)
    short = doctored(made, fills=lambda since: FillsRead((), page(), False))
    with pytest.raises(Halt) as raised:
        sync(made, brokers=short)()
    reason = raised.value.reason
    assert reason.startswith("the broker's fills did not come whole"), reason
    assert "may not be journaled" in reason, reason
    assert key in made.store.blobs


def test_a_pass_past_its_limit_once_its_entries_land_names_the_pull_it_owes() -> None:
    """The halt says the entries are journaled and the pull is left to the next reader."""
    made = world()
    brokers = strangers(made, 1)
    made.clock.at += timedelta(seconds=60)

    def landed(number: int, op: str, key: str) -> None:
        if op == "create" and b'"unmatched_fill"' in made.store.blobs.get(key, b""):
            made.clock.elapsed += PASS_LIMIT.total_seconds()

    made.store.after = landed
    with pytest.raises(Halt) as raised:
        sync(made, brokers=brokers)()
    reason = raised.value.reason
    assert reason.startswith("the sync thread's pass reached its limit of 240 seconds"), reason
    assert "The entries it read are journaled, and the kill switch pull they owe under " in reason
    assert "unmatched_fill" in made.kinds()
    assert kill_switch_key(ACCOUNT) not in made.store.blobs


def test_a_quiet_pass_near_the_next_decision_leaves_the_pull_to_recover() -> None:
    """The pull still owed starts only where its own limit remains before the next decision."""
    made = world()
    brokers = strangers(made, 1)
    key = kill_switch_key(ACCOUNT)

    def refuse(number: int, op: str, at: str) -> None:
        if op == "create" and at == key:
            raise StoreError(key, "503 SlowDown")

    made.store.before = refuse
    made.clock.at += timedelta(seconds=60)
    with pytest.raises(Halt, match="the pull under outside-"):
        sync(made, brokers=brokers)()
    made.store.before = lambda n, op, at: None
    later = DECIDED + timedelta(minutes=6)
    made.clock.at = later - PASS_LIMIT

    def slow(at: datetime) -> object:
        made.clock.at = later - PULL_LIMIT + TICK
        return brokers(at)

    told = sync(made, (DECIDED, later), brokers=slow)()
    assert told.startswith("stopped: the sync thread stopped within 160 seconds of "), told
    assert key not in made.store.blobs


def test_a_failed_write_near_the_next_decision_leaves_the_pull_to_recover() -> None:
    """After a write fails, the read and the pull start only where both their limits remain."""
    made = world()
    base = strangers(made, 2)
    later = DECIDED + timedelta(minutes=6)
    made.clock.at = later - PASS_LIMIT
    landed = [False]

    def slow(at: datetime) -> object:
        made.clock.at = later - timedelta(seconds=200)
        return base(at)

    def write(number: int, op: str, key: str) -> None:
        if op == "create" and key.startswith("journal/"):
            made.clock.at += WRITE_LIMIT / 2
            if landed[0]:
                raise StoreError(key, "503 SlowDown")

    def seen(number: int, op: str, key: str) -> None:
        if op == "create" and b'"unmatched_fill"' in made.store.blobs.get(key, b""):
            landed[0] = True

    made.store.before, made.store.after = write, seen
    with pytest.raises(Halt, match="unmatched_fill was not stored"):
        sync(made, (DECIDED, later), brokers=slow)()
    # Three writes' limits remain, which would let a read and two writes start, but not a read
    # and a whole pull.
    assert made.clock.at + 3 * WRITE_LIMIT <= later < made.clock.at + WRITE_LIMIT + PULL_LIMIT
    assert kill_switch_key(ACCOUNT) not in made.store.blobs


@pytest.mark.parametrize("late", [False, True], ids=["at the limit", "a tick past it"])
def test_a_failed_write_pulls_only_where_a_read_and_a_whole_pull_remain(late: bool) -> None:
    """The read and the pull after a failed write start only where both their limits remain."""
    made = world()
    base = strangers(made, 2)
    later = DECIDED + timedelta(minutes=6)
    made.clock.at = later - PASS_LIMIT
    landed = [False]

    def write(number: int, op: str, key: str) -> None:
        if op == "create" and key.startswith("journal/") and landed[0]:
            made.clock.at = later - (WRITE_LIMIT + PULL_LIMIT) + (TICK if late else timedelta(0))
            raise StoreError(key, "503 SlowDown")

    def seen(number: int, op: str, key: str) -> None:
        if op == "create" and b'"unmatched_fill"' in made.store.blobs.get(key, b""):
            landed[0] = True

    made.store.before, made.store.after = write, seen
    with pytest.raises(Halt, match="unmatched_fill was not stored"):
        sync(made, (DECIDED, later), brokers=base)()
    assert (kill_switch_key(ACCOUNT) in made.store.blobs) is not late


def test_a_quiet_pass_whose_pull_meets_the_outage_has_not_finished_and_pages_late() -> None:
    """A quiet pass that cannot journal its pull halts on the outage, so the late page names it."""
    made = world()
    brokers = strangers(made, 1)
    key = kill_switch_key(ACCOUNT)

    def refuse(number: int, op: str, at: str) -> None:
        if op == "create" and at == key:
            raise StoreError(key, "503 SlowDown")

    made.store.before = refuse
    made.clock.at += timedelta(seconds=60)
    with pytest.raises(Halt, match="the pull under outside-"):
        sync(made, brokers=brokers)()

    def journal_down(number: int, op: str, at: str) -> None:
        if op == "create" and at.startswith("journal/") and key in made.store.blobs:
            raise StoreError(at, "503 SlowDown")

    made.store.before = journal_down
    made.clock.at += timedelta(seconds=60)
    pages = Pages()
    watch = SyncWatch(pages, "one", "step")
    watch.tick(0.0)
    SyncThread(sync(made, brokers=brokers), watch, wait=lambda s: True, ending=lambda: False).run()
    assert key in made.store.blobs and made.kinds()[-1] != "switch_pull_named"
    assert watch._finished == 0
    watch.tick(ALARM_AFTER)
    (alarm,) = pages.sent
    assert "The last pass halted: a kill switch pull may not be journaled" in alarm.reason  # type: ignore[attr-defined]


def test_a_pass_whose_entries_land_near_the_next_decision_leaves_the_pull_to_recover() -> None:
    """The pull after the entries starts only where the pull's own limit remains."""
    made = world()
    brokers = strangers(made, 1)
    later = DECIDED + timedelta(minutes=6)
    made.clock.at = later - PASS_LIMIT

    def landed(number: int, op: str, key: str) -> None:
        if op == "create" and b'"unmatched_fill"' in made.store.blobs.get(key, b""):
            made.clock.at = later - PULL_LIMIT + TICK

    made.store.after = landed
    told = sync(made, (DECIDED, later), brokers=brokers)()
    assert told.startswith("stopped: the sync thread stopped within 160 seconds of "), told
    assert "unmatched_fill" in made.kinds()
    assert kill_switch_key(ACCOUNT) not in made.store.blobs
