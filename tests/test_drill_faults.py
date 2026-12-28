"""#326: the cancel faults a drill hands shadow's running worker, through the run's faults blob.

Shadow's builder reads `runs/<deployment>/<run>/drills/faults.json` at each
build of the broker. These tests run the same builder over a backtest's
simulated broker, so the drill the owner runs on shadow is first run here:
a cancel whose answer and lookups are lost until a time the blob names, the
pages that follow, and the lookup that settles the cancel once the fault ends.
"""

from __future__ import annotations

import json
import tomllib
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

import ithildinruntime
from ithildinruntime.core import (
    CANCEL_LIMIT,
    PORTFOLIO_STAGE,
    RUN_RECORD_FORMAT,
    SEND_STAGE,
    SWITCH_STAGE,
    TARGET_OUTPUT,
    BlobRef,
    BrokerUnavailable,
    Halt,
    MatchRecord,
    Mode,
    OrdersRead,
    OrderState,
    OrderType,
    Outcome,
    Overdue,
    StoredBlob,
    TargetPortfolio,
    TimeInForce,
    decode_output,
    drill_faults_key,
    encode,
    kill_switch_key,
    match_key,
    order_id,
    result_key,
    sha256_of,
    strategy_halts_prefix,
)
from ithildinruntime.execution.account import broker_at
from ithildinruntime.execution.brokers.faults import (
    DRILL_FORMAT,
    CancelFault,
    CancelUntil,
    Faults,
    OrderFault,
    read_drill,
)
from ithildinruntime.execution.brokers.simulated import SimulatedBroker
from ithildinruntime.execution.switch import KillSwitch
from ithildinruntime.execution.sync_thread import (
    ALARM_AFTER,
    INTERVAL,
    SyncPass,
    SyncThread,
    SyncWatch,
)
from ithildinruntime.journal import DecisionEntry, ReadEntry, SwitchDoneEntry, record_of
from ithildinruntime.runtime import execution_worker
from ithildinruntime.runtime.supervisor.deadline import DAY_ORDER_WINDOW
from ithildinruntime.runtime.supervisor.match import Match
from ithildinruntime.runtime.supervisor.retiring import NOTHING
from tests.support import gates
from tests.support.order_world import order
from tests.support.send_world import CHAN, SendWorld, no_costs, strategy
from tests.support.sim_world import (
    ACCOUNT,
    DEPLOYMENT,
    FULL,
    GLD,
    TABLE,
    USO,
    SimWorld,
    after,
    close_of,
)
from tests.support.watched_broker import watch_cancels

DAYS = [FULL]
while len(DAYS) < 3:
    DAYS.append(after(DAYS[-1]))
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(DAYS)}, USO: {day: 20 for day in DAYS}}
PAIR = {CHAN: {GLD: 3, USO: -5}}
# Shadow decides 20 minutes before the close, and the cancel cutoff is 10 minutes before it.
CLOSE = close_of(after(FULL))
DECIDED = CLOSE - timedelta(minutes=20)
CUTOFF = CLOSE - timedelta(minutes=10)
FIRST, SECOND = order_id(CHAN, DECIDED, 1), order_id(CHAN, DECIDED, 2)
# The runbook's end: close−12, after the pull's deadline and before the cancel cutoff.
END = CLOSE - timedelta(minutes=12)
# An order of a decision no session in the table covers.
OUTSIDE = order_id(CHAN, datetime(2099, 6, 1, 20, 40, tzinfo=UTC), 1)


def stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


# The market order of the decision at close−40, the session's last for the day, which the
# window's drill rests unfilled.
WINDOW_DECIDED = CLOSE - timedelta(minutes=40)
NEXT, NEXT_SECOND = order_id(CHAN, WINDOW_DECIDED, 1), order_id(CHAN, WINDOW_DECIDED, 2)


# The drill strategy's `[execution]`: a market order for the day before close−20, and a
# market-on-close order from it.
DRILL_EXECUTION = (
    '[execution]\norder = "market"\nclose_order = "market_on_close"\nclose_minutes = 20\n'
)


def rests(orders: object) -> bytes:
    """A blob of format 2 that rests `orders` unfilled and loses no cancel's confirmation."""
    return json.dumps({"format": 2, "orders": orders}).encode()


def blob(cancels: dict[str, object] | None = None, **top: object) -> bytes:
    """A faults blob losing what confirms FIRST's cancel until END, with any member changed."""
    made: dict[str, object] = {
        "format": 1,
        "cancels": cancels
        if cancels is not None
        else {FIRST: {"fault": "lose_confirmation", "until": stamp(END)}},
    }
    return json.dumps({**made, **top}).encode()


def fills_blob(fault: str = "read_fails", until: object = None) -> bytes:
    """A format 3 faults blob failing every read of the fills until END, or `until`."""
    ends = stamp(END) if until is None else until
    return json.dumps({"format": 3, "fills": {"fault": fault, "until": ends}}).encode()


# The blob's reader


def test_a_format_3_blob_fails_the_fills_until_its_end_beside_the_other_faults() -> None:
    assert read_drill(fills_blob()) == Faults(reads_until={"fills": END})
    every = blob(
        format=3,
        orders={NEXT: "fill_none"},
        fills={"fault": "read_fails", "until": stamp(END)},
    )
    assert read_drill(every) == Faults(
        orders={NEXT: OrderFault.FILL_NONE},
        cancels={FIRST: CancelUntil(CancelFault.LOSE_CONFIRMATION, END)},
        reads_until={"fills": END},
    )
    # Format 3 reads what format 2 holds as format 2 does.
    assert read_drill(blob(format=3)) == read_drill(blob())
    assert read_drill(json.dumps({"format": 3, "orders": {NEXT: "fill_none"}}).encode()) == (
        read_drill(rests({NEXT: "fill_none"}))
    )


def test_a_drill_blob_names_each_lost_confirmation_with_its_end() -> None:
    assert read_drill(blob()) == Faults(
        cancels={FIRST: CancelUntil(CancelFault.LOSE_CONFIRMATION, END)}
    )
    # The codec's form of a time, with six fractional digits, is read too, and so is a shorter one.
    half = {FIRST: {"fault": "lose_confirmation", "until": stamp(END).replace("Z", ".5Z")}}
    assert read_drill(blob(half)).cancels[FIRST].until == END + timedelta(milliseconds=500)
    both = {
        FIRST: {"fault": "lose_confirmation", "until": END.strftime("%Y-%m-%dT%H:%M:%S.%fZ")},
        SECOND: {"fault": "lose_confirmation", "until": stamp(CUTOFF)},
    }
    assert read_drill(blob(both)).cancels == {
        FIRST: CancelUntil(CancelFault.LOSE_CONFIRMATION, END),
        SECOND: CancelUntil(CancelFault.LOSE_CONFIRMATION, CUTOFF),
    }


def test_a_blob_of_format_2_rests_one_decisions_orders_and_loses_cancels() -> None:
    assert read_drill(rests({NEXT: "fill_none", NEXT_SECOND: "fill_none"})) == Faults(
        orders={NEXT: OrderFault.FILL_NONE, NEXT_SECOND: OrderFault.FILL_NONE}
    )
    # Format 2 still reads the late-cancel drill's member, alone or beside the window's.
    assert read_drill(blob(format=2)) == read_drill(blob())
    both = read_drill(blob(format=2, orders={NEXT: "fill_none"}))
    assert both == Faults(
        orders={NEXT: OrderFault.FILL_NONE},
        cancels={FIRST: CancelUntil(CancelFault.LOSE_CONFIRMATION, END)},
    )


def loses(orders: object, **top: object) -> bytes:
    """A blob of format 4 that loses the request of the one order it names."""
    return json.dumps({"format": 4, "orders": orders, **top}).encode()


def test_a_blob_of_format_4_loses_one_orders_request_and_no_later_format_is_read() -> None:
    assert read_drill(loses({NEXT: "lose_request"})) == Faults(
        orders={NEXT: OrderFault.LOSE_REQUEST}
    )
    # The newest format is the one the lost order's drill writes.
    assert DRILL_FORMAT == 4
    with pytest.raises(ValueError, match="its format is 5, not 1, 2, 3 or 4"):
        read_drill(loses({NEXT: "lose_request"}, format=5))


ORDERS_ALONE = 'it is not an object of exactly "format" and "orders"'
ONE_ORDER = 'its "orders" is not an object that names exactly one order'

REFUSED = {
    "not JSON": (b"{", "it is not JSON"),
    "not UTF-8": (b"\xff", "it is not JSON"),
    "a list": (b"[]", 'it is not an object with a "format"'),
    "a list of the member names": (
        json.dumps(["cancels", "format"]).encode(),
        'it is not an object with a "format"',
    ),
    "another member": (blob(by="owner"), 'it is not an object of exactly "format" and "cancels"'),
    "orders in format 1": (
        blob(orders={NEXT: "fill_none"}),
        'it is not an object of exactly "format" and "cancels"',
    ),
    "fills in format 1": (
        blob(fills={"fault": "read_fails", "until": stamp(END)}),
        'it is not an object of exactly "format" and "cancels"',
    ),
    "no format": (json.dumps({"cancels": {}}).encode(), 'it is not an object with a "format"'),
    "format 1 with nothing": (
        json.dumps({"format": 1}).encode(),
        'it is not an object of exactly "format" and "cancels"',
    ),
    "format 5": (blob(format=5), "its format is 5, not 1, 2, 3 or 4"),
    "format true": (blob(format=True), "its format is True, not 1, 2, 3 or 4"),
    "format 1.0": (blob(format=1.0), "its format is 1.0, not 1, 2, 3 or 4"),
    "format 2 with another member": (
        blob(format=2, by="owner"),
        'a blob of format 2 holds "format" and one or both of "cancels" and "orders", not by, '
        "cancels",
    ),
    "format 2 with nothing": (
        json.dumps({"format": 2}).encode(),
        'a blob of format 2 holds "format" and one or both of "cancels" and "orders", not '
        "nothing else",
    ),
    "fills in format 2": (
        json.dumps({"format": 2, "fills": {"fault": "read_fails", "until": stamp(END)}}).encode(),
        'a blob of format 2 holds "format" and one or both of "cancels" and "orders", not fills',
    ),
    "format 3 with nothing": (
        json.dumps({"format": 3}).encode(),
        'a blob of format 3 holds "format" and one or more of "cancels", "orders" and "fills", '
        "not nothing else",
    ),
    "format 3 with another member": (
        blob(format=3, by="owner"),
        'a blob of format 3 holds "format" and one or more of "cancels", "orders" and "fills", '
        "not by, cancels",
    ),
    "format 3 failing another read": (
        json.dumps(
            {"format": 3, "open_orders": {"fault": "read_fails", "until": stamp(END)}}
        ).encode(),
        'a blob of format 3 holds "format" and one or more of "cancels", "orders" and "fills", '
        "not open_orders",
    ),
    "another member of the fills": (
        json.dumps(
            {"format": 3, "fills": {"fault": "read_fails", "until": stamp(END), "by": "owner"}}
        ).encode(),
        'its "fills" is not an object of exactly "fault" and "until"',
    ),
    "fills cut short": (
        fills_blob(fault="read_short"),
        "the fault of the fills is 'read_short', and a drill takes read_fails alone",
    ),
    "fills with no end": (
        json.dumps({"format": 3, "fills": {"fault": "read_fails"}}).encode(),
        'its "fills" is not an object of exactly "fault" and "until"',
    ),
    "fills a list": (
        json.dumps({"format": 3, "fills": []}).encode(),
        'its "fills" is not an object of exactly "fault" and "until"',
    ),
    "fills ending at an offset": (
        fills_blob(until="2026-11-03T20:48:00+00:00"),
        "the fault of the fills ends at '2026-11-03T20:48:00+00:00', not a UTC time",
    ),
    "no order": (rests({}), 'its "orders" names no order'),
    "orders a list": (rests([NEXT]), 'its "orders" names no order'),
    "an order no platform id names": (
        rests({"ith-chan": "fill_none"}),
        "'ith-chan' is not an order id the platform writes",
    ),
    **{
        f"an order fault of {fault}": (
            rests({NEXT: fault}),
            f"the fault of {NEXT} is {fault!r}, and a drill of an order takes fill_none alone",
        )
        for fault in (
            "reject",
            "reject_later",
            "lose_request",
            "lose_answer",
            {"fault": "fill_none"},
        )
    },
    "a lost request in format 3": (
        json.dumps({"format": 3, "orders": {NEXT: "lose_request"}}).encode(),
        f"the fault of {NEXT} is 'lose_request', and a drill of an order takes fill_none alone",
    ),
    "a lost request beside a cancel": (
        blob(format=4, orders={NEXT: "lose_request"}),
        ORDERS_ALONE,
    ),
    "a lost request beside the fills": (
        loses({NEXT: "lose_request"}, fills={"fault": "read_fails", "until": stamp(END)}),
        ORDERS_ALONE,
    ),
    "a lost request beside another member": (
        loses({NEXT: "lose_request"}, by="owner"),
        ORDERS_ALONE,
    ),
    "format 4 with nothing": (json.dumps({"format": 4}).encode(), ORDERS_ALONE),
    "format 4 with a cancel alone": (blob(format=4), ORDERS_ALONE),
    "two lost requests of one decision": (
        loses({NEXT: "lose_request", NEXT_SECOND: "lose_request"}),
        ONE_ORDER,
    ),
    "two lost requests of two decisions": (
        loses({NEXT: "lose_request", FIRST: "lose_request"}),
        ONE_ORDER,
    ),
    "no lost request": (loses({}), ONE_ORDER),
    "a lost request in a list": (loses([NEXT]), ONE_ORDER),
    "a lost request of an order no platform id names": (
        loses({"ith-chan": "lose_request"}),
        "'ith-chan' is not an order id the platform writes",
    ),
    **{
        f"an order fault of {fault} in format 4": (
            loses({NEXT: fault}),
            f"the fault of {NEXT} is {fault!r}, and a blob of format 4 takes lose_request alone",
        )
        for fault in ("fill_none", "lose_answer", "duplicate", None, {"fault": "lose_request"})
    },
    "orders of two decisions": (
        rests({NEXT: "fill_none", FIRST: "fill_none"}),
        'its "orders" names orders of 2 decisions, and a drill rests one decision\'s orders',
    ),
    "no cancel": (blob({}), 'its "cancels" names no order'),
    "cancels a list": (blob(cancels=[]), 'its "cancels" names no order'),  # type: ignore[arg-type]
    "no stamp": (
        blob({"ith-chan": {"fault": "lose_confirmation", "until": stamp(END)}}),
        "'ith-chan' is not an order id the platform writes",
    ),
    "no end": (
        blob({FIRST: {"fault": "lose_request"}}),
        f'the fault of {FIRST} is not an object of exactly "fault" and "until"',
    ),
    "another member of a fault": (
        blob({FIRST: {"fault": "lose_confirmation", "until": stamp(END), "count": 3}}),
        f'the fault of {FIRST} is not an object of exactly "fault" and "until"',
    ),
    "an order fault": (
        blob({FIRST: {"fault": "reject", "until": stamp(END)}}),
        f"the fault of {FIRST} is 'reject', and a drill takes lose_confirmation alone",
    ),
    **{
        f"a fault of {fault}": (
            blob({FIRST: {"fault": fault, "until": stamp(END)}}),
            f"the fault of {FIRST} is {fault}, and a drill takes lose_confirmation alone",
        )
        for fault in ("lose_request", "lose_answer", "refuse")
    },
    "nested too deeply": (b"[" * 100_000 + b"]" * 100_000, "it nests too deeply"),
    "an order outside the session table": (
        blob({OUTSIDE: {"fault": "lose_confirmation", "until": "2099-06-01T20:48:00Z"}}),
        f"the session of {OUTSIDE} has no cancel cutoff: ",
    ),
    "an end in a later session": (
        blob({FIRST: {"fault": "lose_confirmation", "until": stamp(END + timedelta(days=1))}}),
        f"the fault of {FIRST} ends at {stamp(END + timedelta(days=1))}, after its session's "
        f"cancel cutoff at {stamp(CUTOFF)}",
    ),
    "an end with an offset": (
        blob({FIRST: {"fault": "lose_confirmation", "until": "2026-11-03T20:48:00+00:00"}}),
        f"the fault of {FIRST} ends at '2026-11-03T20:48:00+00:00', not a UTC time",
    ),
    "an end that is a number": (
        blob({FIRST: {"fault": "lose_confirmation", "until": 1}}),
        f"the fault of {FIRST} ends at 1, not a UTC time",
    ),
    "an end past the cancel cutoff": (
        blob(
            {FIRST: {"fault": "lose_confirmation", "until": stamp(CUTOFF + timedelta(seconds=1))}}
        ),
        f"the fault of {FIRST} ends at {stamp(CUTOFF + timedelta(seconds=1))}, after its "
        f"session's cancel cutoff at {stamp(CUTOFF)}",
    ),
}


@pytest.mark.parametrize("name", REFUSED)
def test_a_drill_blob_that_names_a_fault_wrongly_is_refused_saying_why(name: str) -> None:
    data, said = REFUSED[name]
    with pytest.raises(ValueError) as refused:
        read_drill(data)
    assert said in str(refused.value)


def test_an_end_at_the_cancel_cutoff_itself_is_read() -> None:
    at_cutoff = blob({FIRST: {"fault": "lose_confirmation", "until": stamp(CUTOFF)}})
    assert read_drill(at_cutoff).cancels[FIRST] == CancelUntil(
        CancelFault.LOSE_CONFIRMATION, CUTOFF
    )


@pytest.mark.parametrize(
    "until",
    [
        END.replace(tzinfo=None),
        END.astimezone(timezone(timedelta(hours=-5))),
        "2026-11-03T20:48:00Z",
    ],
)
def test_a_cancel_faults_end_is_a_utc_time(until: object) -> None:
    with pytest.raises(ValueError, match="not a UTC time"):
        CancelUntil(CancelFault.LOSE_REQUEST, until)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="nothing that happens to a cancel"):
        CancelUntil("lose_request", END)  # type: ignore[arg-type]


# The simulator's end


def faulted(fault: object = None) -> SendWorld:
    """A resting pair whose first leg's cancel meets `fault` at the simulated broker, if any."""
    faults = Faults() if fault is None else Faults(cancels={FIRST: fault})  # type: ignore[dict-item]
    made = SendWorld(CLOSES, faults=faults)
    made.ready(DECIDED, PAIR)
    assert made.send_stage().halt is None
    return made


@pytest.mark.parametrize("fault", list(CancelFault))
@pytest.mark.parametrize("step", [-1, 0])
def test_a_cancel_fault_acts_until_its_end_and_not_from_it(fault: CancelFault, step: int) -> None:
    made = faulted(CancelUntil(fault, END))
    made.clock.at = END + timedelta(microseconds=step)
    broker = made.broker()
    if step == 0:
        # From the end on, the cancel takes the ordinary path and lands.
        ack = broker.cancel("sim-o-1")
        assert ack.order is not None and str(ack.order.state) == "cancelled"
        return
    if fault is CancelFault.REFUSE:
        ack = broker.cancel("sim-o-1")
        assert ack.outcome is Outcome.REJECTED
        assert ack.order is not None and str(ack.order.state) == "working"
        return
    with pytest.raises(BrokerUnavailable):
        broker.cancel("sim-o-1")
    if fault is CancelFault.LOSE_CONFIRMATION:
        # Its lookups are lost too until the end, and from it the lookup shows the cancel landed.
        with pytest.raises(BrokerUnavailable):
            made.broker().lookup("sim-o-1")
        made.clock.at = END
    # A lost answer still landed the cancel, and a lost request did not.
    landed = made.broker().lookup("sim-o-1").order
    assert landed is not None
    assert str(landed.state) == ("working" if fault is CancelFault.LOSE_REQUEST else "cancelled")


@pytest.mark.parametrize("fault", [CancelFault.LOSE_REQUEST, CancelFault.LOSE_CONFIRMATION])
def test_a_fault_with_no_end_acts_at_any_time(fault: CancelFault) -> None:
    made = faulted(fault)
    made.clock.at = CLOSE
    with pytest.raises(BrokerUnavailable):
        broker = made.broker()
        broker.cancel("sim-o-1")


def test_a_lookup_of_an_order_no_fault_names_is_answered() -> None:
    made = faulted(CancelUntil(CancelFault.LOSE_CONFIRMATION, END))
    made.clock.at = DECIDED
    assert str(made.broker().lookup("sim-o-2").order.state) == "working"  # type: ignore[union-attr]


# Shadow's builder


def shadow(made: SendWorld, *, strict: bool = True) -> execution_worker._Shadow:
    """Shadow's builder over the world's own simulated broker, as `_brokers` makes it."""

    def build(at: datetime, faults: Faults):
        made.faults = faults
        return made.broker()

    built = execution_worker._Shadow(build, made.storage(), drill_faults_key(DEPLOYMENT, made.run))
    return built if strict else built.lenient()


def drilled(made: SendWorld, data: bytes) -> BlobRef:
    key = drill_faults_key(DEPLOYMENT, made.run)
    made.store.put(key, data)
    return BlobRef(key, sha256_of(data))


def test_an_absent_drill_blob_names_no_fault_and_nothing_in_a_header() -> None:
    made = faulted()
    for strict in (True, False):
        broker, ref = shadow(made, strict=strict).drilled(DECIDED)
        assert ref is None and made.faults == Faults()
        assert broker.cancel("sim-o-2").order is not None


def test_a_drill_blob_shapes_the_broker_and_is_named_by_its_hash() -> None:
    made = faulted()
    ref = drilled(made, blob())
    broker, found = shadow(made).drilled(DECIDED)
    assert found == ref
    with pytest.raises(BrokerUnavailable):
        broker.cancel("sim-o-1")
    # The other leg is no order the blob names.
    assert str(broker.cancel("sim-o-2").order.state) == "cancelled"  # type: ignore[union-attr]
    named: list[BlobRef] = []
    assert broker_at(shadow(made), DECIDED, named.append) is not None
    assert named == [ref]


@pytest.mark.parametrize("data", [b"{", blob(format=5), b"[" * 100_000 + b"]" * 100_000])
def test_a_bad_drill_blob_halts_a_decision_and_never_the_kill_switch(data: bytes) -> None:
    made = faulted()
    key = drilled(made, data).key
    with pytest.raises(Halt) as halted:
        shadow(made).drilled(DECIDED)
    assert halted.value.reason.startswith(
        f"{key} holds no drill shadow's simulated broker can take, since "
    )
    assert halted.value.reason.endswith(
        "each later decision of this run halts on it, the kill switch still cancels with no "
        "fault, and the next run reads a blob of its own"
    )
    # The kill switch's builder cancels with no fault, and names nothing.
    broker, ref = shadow(made, strict=False).drilled(DECIDED)
    assert ref is None and made.faults == Faults()
    assert str(broker.cancel("sim-o-1").order.state) == "cancelled"  # type: ignore[union-attr]


def test_a_blob_written_while_the_worker_runs_reaches_its_next_build() -> None:
    made = faulted()
    built = shadow(made)
    assert built.drilled(DECIDED)[1] is None and made.faults == Faults()
    ref = drilled(made, blob())
    assert built.drilled(DECIDED)[1] == ref
    assert made.faults == read_drill(blob())


@pytest.mark.parametrize("error", [Halt, RuntimeError])
def test_a_store_that_does_not_answer_halts_a_decision_and_never_the_kill_switch(
    monkeypatch, error: type[Exception]
) -> None:
    """A store's outage halts, and an error of any other kind stops no cancel either."""
    made = faulted()
    drilled(made, blob())
    storage = made.storage()

    def unanswered(key: str) -> bytes | None:
        raise error(f"the store did not answer a read of {key}")

    monkeypatch.setattr(storage, "find_blob", unanswered)
    key = drill_faults_key(DEPLOYMENT, made.run)
    strict = execution_worker._Shadow(lambda at, f: made.broker(), storage, key)
    with pytest.raises(error, match="the store did not answer"):
        strict.drilled(DECIDED)
    seen: list[Faults] = []

    def build(at: datetime, faults: Faults):
        seen.append(faults)
        return made.broker()

    broker, ref = execution_worker._Shadow(build, storage, key).lenient().drilled(DECIDED)
    assert ref is None and seen == [Faults()]


def test_the_send_stage_names_the_drill_blob_that_shaped_its_broker() -> None:
    made = SendWorld(CLOSES)
    made.ready(DECIDED, PAIR)
    ref = drilled(made, blob())
    result = made.send_stage(made.sender(brokers=shadow(made)))
    assert result.halt is None, result.halt
    assert result.header.inputs[ref.key] == ref.sha256


def test_a_builder_that_reads_no_drill_names_nothing() -> None:
    named: list[BlobRef] = []
    assert broker_at(lambda at: "broker", DECIDED, named.append) == "broker"  # type: ignore[arg-type,return-value]
    assert named == []


@pytest.mark.parametrize("mode", [Mode.PAPER, Mode.LIVE, Mode.BACKTEST])
def test_no_mode_but_shadow_reads_the_drill_key(monkeypatch, mode: Mode) -> None:
    """Paper and live build no simulator, and a backtest takes its faults by hand."""

    def read(*args: object) -> object:
        raise AssertionError("the faults blob was read")

    monkeypatch.setattr(execution_worker, "_drilled", read)
    made = SendWorld(CLOSES)
    from ithildinruntime.adapters import FolderStore

    store = FolderStore.__new__(FolderStore) if mode is Mode.BACKTEST else made.store
    monkeypatch.setattr(execution_worker.SimulatedAccount, "load", lambda *a: made.log)
    built = execution_worker._brokers(
        mode,
        store,  # type: ignore[arg-type]
        made.storage(),
        ACCOUNT,
        made.clock,  # type: ignore[arg-type]
        DEPLOYMENT,
        "2026-11-03",
        Faults(),
        key=lambda: pytest.fail("the key was read"),
    )
    if mode is Mode.PAPER:
        assert isinstance(built, execution_worker._Paper)
    elif mode is Mode.BACKTEST:
        assert not isinstance(built, Halt | execution_worker._Shadow)
        made.at, made.run = DECIDED, "2026-11-03"
        broker_at(built, DECIDED, lambda ref: pytest.fail(f"named {ref}"))
    else:
        assert isinstance(built, Halt)


def test_shadow_builds_through_the_drill_blob() -> None:
    made = SendWorld(CLOSES)
    from unittest import mock

    with mock.patch.object(execution_worker.SimulatedAccount, "load", lambda *a: made.log):
        built = execution_worker._brokers(
            Mode.SHADOW,
            made.store,  # type: ignore[arg-type]
            made.storage(),
            ACCOUNT,
            made.clock,  # type: ignore[arg-type]
            DEPLOYMENT,
            "2026-11-03",
            Faults(),
        )
    assert isinstance(built, execution_worker._Shadow)
    assert built._key == "runs/" + DEPLOYMENT + "/2026-11-03/drills/faults.json"
    assert built._strict and not built.lenient()._strict


# The drill, run in a backtest


def entries(made: SendWorld) -> list[object]:
    return [record_of(entry) for entry in made.account._held().journal.read()]


def pull(made: SendWorld, body: bytes) -> None:
    made.store.put(kill_switch_key(ACCOUNT), body)


def switch(made: SendWorld) -> KillSwitch:
    return KillSwitch(
        made.account,
        shadow(made, strict=False),
        made.store,  # type: ignore[arg-type]
        made.storage(),
        made.clock,  # type: ignore[arg-type]
        decisions=(DECIDED,),
        deployment=DEPLOYMENT,
        run=made.run,
        release=made.release,
        config_hashes=dict(made.hashes),
        closed=False,
    )


def test_the_drill_pages_a_cancel_left_unconfirmed_late_and_settles_it_at_the_faults_end(
    monkeypatch,
) -> None:
    """The steps of the runbook's drill, on a backtest's clock.

    The owner writes the blob once the order rests, and pulls. The pass sends
    one cancel, which lands with its answer lost, and its lookups fail, so the
    pass halts saying its cancels are not done. Past the deadline it also pages
    the late cancel. From the fault's end, the pass's lookup settles the order
    and the pass is done, with no second pull and no cancel sent again.
    """
    made = faulted()
    ref = drilled(made, blob())
    calls = watch_cancels(monkeypatch)
    pull(made, b'{"pulled": "drill"}')
    stage = switch(made)
    sent = made.clock.at
    for at in (sent, sent + CANCEL_LIMIT):
        made.clock.at = at
        with pytest.raises(Halt) as halted:
            stage(lambda: None)
        assert not isinstance(halted.value, Overdue)
        assert halted.value.reason.startswith(
            f"the kill switch's cancels are not done: the cancel of {FIRST} is unsettled though "
            f"the broker no longer lists it: the lookup of {FIRST} by the broker's sim-o-1 failed"
        )
    assert made.states() == {FIRST: "CancelSent", SECOND: "Cancelled"}
    assert done_entries(made) == []
    # Past the deadline the late page joins the fault, and before the end nothing settles it.
    for at in (sent + CANCEL_LIMIT + timedelta(microseconds=1), END - timedelta(microseconds=1)):
        made.clock.at = at
        with pytest.raises(Overdue) as late:
            stage(lambda: None)
        ((name, reason),) = late.value.late
        assert name == FIRST
        assert f"past its deadline of {sent + CANCEL_LIMIT:%Y-%m-%d %H:%M:%S} UTC" in reason
        assert late.value.fault is not None
    # Every read of the open orders the pass stored names the faults blob that shaped its broker.
    reads = [
        e.ref.key
        for e in entries(made)
        if isinstance(e, ReadEntry) and e.stage == SWITCH_STAGE and "-orders-" in e.ref.key
    ]
    assert reads
    for key in reads:
        header = decode_output(made.storage().read_blob(key), OrdersRead).header
        assert header.inputs[ref.key] == ref.sha256
    # From the fault's end, the lookup settles the cancel and the pass is done.
    made.clock.at = END
    assert stage(lambda: None) is True
    assert made.states() == {FIRST: "Cancelled", SECOND: "Cancelled"}
    assert len(done_entries(made)) == 1
    # One cancel of each leg went out, and none was sent again.
    assert sorted(calls) == ["sim-o-1", "sim-o-2"]
    assert made.clock.at < CUTOFF


def done_entries(made: SendWorld) -> list[SwitchDoneEntry]:
    return [e for e in entries(made) if isinstance(e, SwitchDoneEntry)]


def sync_drill(ends: datetime) -> tuple[list[tuple[datetime, str]], list[tuple[datetime, str]]]:
    """Run the runbook's sync drill with the fault ending at `ends`, and give each pass's result
    and each page, both by the time they came. The thread runs until close−4, after which every
    pass skips."""
    made = faulted()
    paged: list[tuple[datetime, str]] = []
    watch = SyncWatch(lambda alarm: paged.append((made.clock.at, alarm.reason)), "one", "step")
    one = SyncPass(
        made.account,
        shadow(made, strict=False),
        made.storage(),
        made.clock,  # type: ignore[arg-type]
        decisions=(DECIDED,),
        deployment=DEPLOYMENT,
        run=made.run,
        release=made.release,
        config_hashes=dict(made.hashes),
    )
    first = DECIDED + timedelta(seconds=60)
    made.clock.at = first
    told: list[tuple[datetime, str]] = []

    def elapsed() -> float:
        return (made.clock.at - first).total_seconds()

    def wait(seconds: float) -> bool:
        for _ in range(int(seconds)):
            made.clock.at += timedelta(seconds=1)
            if made.clock.at == WRITTEN:
                drilled(made, fills_blob(until=stamp(ends)))
            watch.tick(elapsed())
        return made.clock.at >= CLOSE - timedelta(minutes=4)

    def passed(ending) -> str:
        at = made.clock.at
        try:
            said = one(ending)
        except Halt as halt:
            told.append((at, f"halted: {halt.reason}"))
            raise
        told.append((at, said))
        return said

    watch.tick(elapsed())
    SyncThread(passed, watch, wait=wait, ending=lambda: False).run()
    assert made.states() == {FIRST: "Acknowledged", SECOND: "Acknowledged"}
    return told, paged


# The last moment the runbook lets the owner write the drill's blob.
WRITTEN = CLOSE - timedelta(minutes=17)


def test_the_sync_drill_pages_while_the_fills_fail_and_stops_at_the_faults_end() -> None:
    """#581: the runbook's drill of the sync thread's alarm, on a backtest's clock.

    The owner writes a format 3 blob, once a pass has finished, that fails
    every read of the fills until close−8, as the runbook's steps say. Each
    pass from the write halts on the broker's answer, so none finishes, and
    the alarm pages within 7 minutes of the write, which is no more than 6
    minutes from the last finished pass and one interval. From close−8 the
    reads answer, a pass finishes, and the pages stop.
    """
    ends = CLOSE - timedelta(minutes=8)
    told, paged = sync_drill(ends)
    written = WRITTEN
    assert all(said == "quiet" for at, said in told if at < written or at >= ends)
    assert all("the broker's fills failed" in said for at, said in told if written <= at < ends)
    last = max(at for at, said in told if at < written)
    # The first page names the halt and comes 6 minutes after the last finished pass, within 7
    # minutes of the write, and the pages stop once a pass finishes at the fault's end.
    assert paged and last + timedelta(seconds=ALARM_AFTER) <= paged[0][0]
    assert paged[0][0] <= written + timedelta(seconds=ALARM_AFTER + INTERVAL)
    assert "The last pass halted: the broker's fills failed with TimeoutError" in paged[0][1]
    assert max(at for at, _ in paged) <= ends


def test_the_sync_drill_tells_a_thread_that_recovered_from_one_that_did_not() -> None:
    """The runbook's last step counts the thread's own alarm lines from close−6 to close−4. A
    thread that recovered at the fault's end sends none there, and one whose reads still fail
    sends its alarm each minute, which the forwarder's 15-minute hold keeps off the phone."""
    window = (CLOSE - timedelta(minutes=6), CLOSE - timedelta(minutes=4))
    for ends, sent in ((CLOSE - timedelta(minutes=8), False), (CLOSE, True)):
        _, paged = sync_drill(ends)
        inside = [at for at, _ in paged if window[0] <= at < window[1]]
        assert bool(inside) is sent, (ends, paged)


# The window's drill: a market order the blob rests stays unfilled past its window


class _Targets(SimWorld):
    """A world whose decisions name portfolio's target file, as execution's do."""

    def _record(self, record: object) -> int:
        if isinstance(record, DecisionEntry):
            target = TargetPortfolio(record.decision_at, gates.CHAN, {GLD: Decimal(1)})
            ref = self._file(
                record.decision_at, PORTFOLIO_STAGE, TARGET_OUTPUT, TargetPortfolio, target
            )
            record = replace(record, inputs={**record.inputs, "targets": ref})
        return super()._record(record)


# The session before the drill's, the drill's own and the next, so its bars and quote are read.
_PRIOR = TABLE.before(after(FULL)).day
_SERIES = {
    TABLE.before(_PRIOR).day: Decimal(1),
    _PRIOR: Decimal("10.25"),
    after(FULL): Decimal("12.5"),
    after(FULL, 2): Decimal(9),
}


@pytest.mark.parametrize("rested", [False, True])
def test_the_window_drill_pages_once_the_rested_orders_window_runs_out(
    monkeypatch: pytest.MonkeyPatch, rested: bool
) -> None:
    """The runbook's steps: the blob rests one market order, and the match halts its strategy."""
    intent = order(1, 1, GLD, at=WINDOW_DECIDED, kind=OrderType.MARKET, tif=TimeInForce.DAY)
    assert intent.client_order_id == NEXT
    faults = read_drill(rests({NEXT: "fill_none"})) if rested else Faults()
    made = _Targets({GLD: _SERIES, USO: {d: p + 1000 for d, p in _SERIES.items()}}, faults)
    made.decide(WINDOW_DECIDED, (intent,))
    (decided,) = made.view().decisions
    acked = WINDOW_DECIDED + timedelta(seconds=30)
    made.clock.at = acked
    assert made.send(intent) is OrderState.ACKNOWLEDGED
    assert made.view().orders[NEXT].acked_at == acked
    # A read of the fills inside the window, as #581's sync makes, journals the fill unless the
    # blob rested the order.
    made.clock.at = acked + timedelta(minutes=1)
    made.recover()
    assert made.view().orders[NEXT].state is (
        OrderState.ACKNOWLEDGED if rested else OrderState.FILLED
    )
    # The send stage stores its result a little after the ack, and the window counts from then.
    sent_key = result_key(DEPLOYMENT, made.run, WINDOW_DECIDED, SEND_STAGE)
    made.store.put(sent_key, b"{}")
    stored = acked + timedelta(seconds=10)
    real = made.store.head

    def head(key: str) -> StoredBlob:
        found = real(key)
        return replace(found, stored_at=stored) if key == sent_key else found

    monkeypatch.setattr(made.store, "head", head)
    made.store.put(
        match_key(DEPLOYMENT, made.run, WINDOW_DECIDED),
        encode(
            MatchRecord(RUN_RECORD_FORMAT, DEPLOYMENT, made.run, decided - 1, 0, 0, NOTHING, acked)
        ),
    )
    raised: list[str] = []

    def matched(at: datetime) -> Match:
        made.clock.at = at
        match = Match(
            store=made.store,  # type: ignore[arg-type]
            storage=made.storage(),
            mode=Mode.SHADOW,
            deployment=DEPLOYMENT,
            account=ACCOUNT,
            run=made.run,
            today=after(FULL),
            sessions=TABLE,
            now=lambda: made.clock.at,
            alarm=lambda kind, reason, scope="": raised.append(reason),
            strategies=(strategy(),),
            costs=no_costs,
        )
        match.run()
        return match

    assert matched(stored + DAY_ORDER_WINDOW - timedelta(microseconds=1)).through == (
        decided - 1 if rested else made.view().through.seq
    )
    assert raised == []
    matched(stored + DAY_ORDER_WINDOW)
    if not rested:
        assert raised == []
        return
    (page,) = raised
    # The page counts the order rather than naming it, so it carries no order id.
    tail = "has no entry that ends it past its time in flight, and is Acknowledged"
    assert f"an order of {gates.CHAN} the decision entry planned {tail}" in page
    assert NEXT not in page
    # The simulator expires the rested order at its close, and the next recover journals that.
    made.clock.at = close_of(after(FULL)) + timedelta(minutes=1)
    made.recover()
    assert made.view().orders[NEXT].state is OrderState.EXPIRED


# Each case: whether the blob rests close−40's order, the share held before it, the target at
# close−20, and how many more shares close−20's halt says it needs, or `None` where it halts not.
@pytest.mark.parametrize(
    ("rested", "held", "wanted", "needs"),
    [(False, 0, 0, None), (True, 0, 0, "-1"), (True, 0, 1, None), (True, 1, 1, "1")],
    ids=["filled", "rested-buy", "rested-buy-target-holds", "rested-sale"],
)
def test_the_window_drills_rested_order_halts_the_next_send_only_where_its_target_moves(
    rested: bool, held: int, wanted: int, needs: str | None
) -> None:
    """The runbook's steps: the decision after close−40's rested order halts in the send stage.

    The order is still open at close−20, and the strategy needs another quantity of GLD
    where its alternating target moves, so `plan_orders` halts the decision, though the
    outcome match's halt of the strategy stands. That halt pages as a stored halt, which
    is why the drill rests close−40's order, the session's last market order for the day.
    A full day rests a buy and a half day a sale, so the halt needs -1 or 1 more.
    """
    faults = read_drill(rests({NEXT: "fill_none"})) if rested else Faults()
    made = SendWorld(CLOSES, faults=faults, strategies=(strategy(execution=DRILL_EXECUTION),))
    if held:
        made.ready(WINDOW_DECIDED - timedelta(minutes=20), {CHAN: {GLD: held, USO: 0}})
        assert made.send_stage().halt is None
    made.ready(WINDOW_DECIDED, {CHAN: {GLD: 1 - held, USO: 0}})
    assert made.send_stage().halt is None
    assert made.view().orders[NEXT].intent.type is OrderType.MARKET
    # The outcome match halts the strategy once the rested order's window runs out.
    made.store.put(strategy_halts_prefix(ACCOUNT, CHAN) + "a-b-1-1.json", b"{}")
    made.ready(DECIDED, {CHAN: {GLD: wanted, USO: 0}})
    # Recover's read journals the fill unless the blob rested the order.
    assert made.view().orders[NEXT].state is (
        OrderState.ACKNOWLEDGED if rested else OrderState.FILLED
    )
    halt = made.send_stage().halt
    # No case plans an order at close−20. The strategy's halt stops the filled case, the send
    # stage's halt stops the rested ones, and a target that holds needs none.
    assert order_id(CHAN, DECIDED, 1) not in made.view().orders
    if needs is None:
        assert halt is None
        return
    assert halt is not None
    assert f"{CHAN} has an open order in {GLD} and needs {needs} more" in halt.reason


def test_the_lost_order_drill_ends_the_next_morning_and_the_next_decision_sends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runbook's steps: one lost request stays in doubt overnight, and nothing sends it again.

    `tests/test_start_settle.py` runs the start's own lookup over a day order, and
    `tests/test_supervisor.py` the hold, so here recover gives the order up.
    """
    # Each call's one token, which a send takes before the broker can refuse or lose it.
    taken: list[str] = []
    spent = SimulatedBroker._spent

    def counted(broker: SimulatedBroker, name: str, *, moves: bool = False) -> bool:
        taken.append(name)
        return spent(broker, name, moves=moves)

    monkeypatch.setattr(SimulatedBroker, "_spent", counted)
    made = SendWorld(CLOSES, strategies=(strategy(execution=DRILL_EXECUTION),))
    made.ready(WINDOW_DECIDED, {CHAN: {GLD: 1, USO: 0}})
    drilled(made, loses({NEXT: "lose_request"}))
    result = made.send_stage(made.sender(brokers=shadow(made)))
    # The drilled order is a market order for the day, which the reader cannot see in its id.
    lost = made.view().orders[NEXT]
    assert lost.intent.type is OrderType.MARKET
    assert lost.intent.time_in_force is TimeInForce.DAY
    assert lost.state is OrderState.IN_DOUBT
    assert result.halt is not None and "is in doubt" in result.halt.reason
    # The two pages of execution that step 4 expects, about 2 minutes after the send.
    raised = [alarm.cause.split(":")[0] for alarm in made.alarms.alarms]
    assert raised == ["execution.in-doubt", "execution.legs-stand"], raised
    ended = (WINDOW_DECIDED + timedelta(minutes=2)).isoformat()
    assert f"No lookup settled it by {ended}" in result.halt.reason
    # A halted send stage writes no outcome file, so step 4 reads the order from `status`.
    assert not [key for key in made.store.blobs if key.endswith("/execution/send/outcome.json")]
    # A lookup that evening cannot rule the order out, since its day has not ended.
    made.prepare(close_of(DAYS[1]) + timedelta(hours=1))
    made.recover()
    assert made.view().orders[NEXT].state is OrderState.IN_DOUBT
    # The next session's run reads a blob of its own, which is absent, so no fault acts.
    second = close_of(DAYS[2]) - timedelta(hours=6)
    made.prepare(second)
    broker, ref = shadow(made).drilled(second)
    assert ref is None and made.faults == Faults()
    assert made.recover().halt is None
    assert made.view().orders[NEXT].state is OrderState.LOST
    pages = [a for a in made.alarms.alarms if a.cause.startswith("execution.given-up")]
    assert len(pages) == 1
    # The book took nothing in, so the next decision's order is the same buy, under its own id.
    made.ready(second, {CHAN: {GLD: 1, USO: 0}}, recover=False)
    result = made.send_stage(made.sender(brokers=shadow(made)))
    assert result.halt is None, result.halt
    order_now = made.view().orders[order_id(CHAN, second, 1)]
    assert order_now.intent.qty == 1 and order_now.state is OrderState.ACKNOWLEDGED
    # Two sends in all, the lost one and this one, so nothing sent the lost one again.
    assert taken.count("send_order") == 2
    assert made.submits() == [order_id(CHAN, second, 1)]


def test_the_drill_strategys_execution_is_the_one_these_tests_send_with() -> None:
    """The rested order's send test sends as `drill_rest` does, so its `[execution]` is theirs."""
    path = Path(ithildinruntime.__file__).parent / "strategies" / "drill_rest.toml"
    section = tomllib.loads(path.read_text())["execution"]
    assert section == tomllib.loads(DRILL_EXECUTION)["execution"]
