"""The `close` entry, which plans the exit of a position the broker's own trade left (#152).

A trade of the broker's own has no exit: its strategy is off, and no decision asked for what it
left. The send stage plans one `close` for each such strategy at a decision, which
`tests/test_send_close.py` holds. These tests hold everything that settles, takes over, looks up
or compares a decision's plan to do the same for a close, so each close here is recorded by hand.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from functools import partial
from types import SimpleNamespace

import pytest

from ithildinruntime.core import (
    SUITE,
    Ack,
    BlobRef,
    BrokerState,
    FoundOrder,
    Halt,
    Limit,
    OrderIntent,
    OrderLookup,
    OrdersRead,
    OrderState,
    Outcome,
    ReceivedPage,
    encode,
    kill_switch_key,
    load_sessions,
    off_switch_key,
    order_id,
    sha256_of,
)
from ithildinruntime.core.broker_step import CLOSE_RULE
from ithildinruntime.execution.alarms import CLAIM_TAKEN, TAKEN_OVER
from ithildinruntime.execution.order_path import OrderPath, TakenOver
from ithildinruntime.execution.send import (
    SendStage,
    _left_step,
    _standing,
    _together,
    passed_step,
    take_over,
)
from ithildinruntime.execution.start import StartSettle
from ithildinruntime.execution.switch import KillSwitch
from ithildinruntime.journal import (
    GateAnswer,
    IntentEntry,
    Journal,
    ReadEntry,
    Record,
    SendingEntry,
    StrategyOffEntry,
    StrategyOnEntry,
    VerdictEntry,
    View,
    lone_legs,
    planned_orders,
    session_orders,
)
from ithildinruntime.monitoring.replay import (
    _closes,
    _Comparing,
    _of_strategy,
    _plan_differs,
    _plans,
    _Side,
)
from ithildinruntime.runtime.supervisor import _partners
from ithildinruntime.runtime.supervisor.deadline import past_deadline
from ithildinruntime.runtime.supervisor.hold import _judged
from tests.support import gates
from tests.support.fake_broker import copy
from tests.support.journals import (
    ACCOUNT,
    AT,
    BY,
    CHAN,
    GLD,
    OTHER,
    REF,
    USO,
    add,
    bring_in,
    cancel,
    close,
    decision,
    fill,
    filled,
    foreign,
    opening,
    placed,
    planned,
    read,
    route,
    started,
    switch_off,
    verdict,
)
from tests.support.order_world import DEPLOYMENT, PLANNER, RUN, World, order
from tests.support.recover_world import RecoverWorld, Waits
from tests.support.sim_world import close_of
from tests.test_close import after_close, closed, names, stage
from tests.test_journal_book import accepts, refuses
from tests.test_outside_fill import _sold, stopped
from tests.test_recover import DAYS, doctored

D = Decimal
NEXT = AT + timedelta(minutes=20)
# The two legs a close sells and buys back, the larger first.
SELL, BUY = planned(1, -10, GLD, at=NEXT), planned(2, 3, USO, at=NEXT)
LEGS = (SELL, BUY)


def broken(source: str = "broker") -> tuple[Journal, int]:
    """A journal whose strategy holds 10 GLD and is short 3 USO after a trade from outside.

    It returns the number of the `outside_fill` that starts the close. The entry after it is
    the read of the broker a close is planned on, as `close` names one.
    """
    legs = planned(1, 10), planned(2, -10, USO)
    journal = started(*legs)
    for n, leg in enumerate(legs, start=1):
        for made in route("Acknowledged", leg, broker=f"b{n}"):
            add(journal, made)
        add(journal, filled(fill(f"f{n}", f"b{n}", leg.qty, instrument=leg.instrument)))
    started_by = bring_in(journal, fill("x::1", "x-1", 7, instrument=USO), source=source)
    add(journal, read(NEXT))
    return journal, started_by


def closing(*orders: OrderIntent) -> tuple[Journal, int]:
    """`broken`, with a close of `orders`, or of both legs. It returns the close's number."""
    journal, started_by = broken()
    return journal, add(journal, close(*(orders or LEGS), fill=started_by, at=NEXT))


# The fields and their bounds


@pytest.mark.parametrize(
    ("changes", "said"),
    [
        ({"orders": ()}, "it plans no order"),
        ({"orders": (replace(SELL, qty=D(0)),)}, "zero"),
        ({"strategy": SUITE}, "names no strategy to close"),
        ({"strategy": "not a name"}, "names no strategy to close"),
        ({"fill": 0}, "it names entry 0, which no journal holds"),
        ({"inputs": {"snapshot": REF, "constraints": REF}}, "its inputs are not a snapshot"),
        (
            {"inputs": dict.fromkeys(("snapshot", "constraints", "valuation", "targets"), REF)},
            "its inputs are not a snapshot",
        ),
        (
            {
                "inputs": {
                    "snapshot": BlobRef("k", "no hash"),
                    "constraints": REF,
                    "valuation": REF,
                }
            },
            "SHA-256",
        ),
    ],
)
def test_a_close_past_its_bounds_is_never_stored(changes: dict[str, object], said: str) -> None:
    journal, started_by = broken()
    stopped(journal, replace(close(*LEGS, fill=started_by, at=NEXT), **changes), said)


# The fold's checks


def test_a_close_of_the_strategy_a_brokers_trade_stopped_is_stored_and_read() -> None:
    journal, started_by = broken()
    before = journal.view()
    record = close(*LEGS, fill=started_by, at=NEXT)
    view = accepts(journal, record)
    seq = view.through.seq
    assert dict(view.closes) == {seq: record} and dict(before.closes) == {}
    assert view.planned(seq) == LEGS and view.planned_at(seq) == NEXT
    assert view.close_orders(NEXT) == LEGS == view.orders_at(NEXT)
    assert view.decision_orders(NEXT) == ()
    assert before.close_orders(NEXT) == () and view.close_orders(AT) == ()
    assert view.close_at(NEXT, CHAN) == seq and before.close_at(NEXT, CHAN) is None
    # It plans orders and moves nothing.
    assert view.book.cash == before.book.cash
    assert view.book.positions_by_strategy == before.book.positions_by_strategy


@pytest.mark.parametrize("later", [0, 1])
def test_a_close_holds_one_leg_and_is_planned_on_a_read_after_the_trade(later: int) -> None:
    journal, started_by = broken()
    seen = started_by + 1
    for _ in range(later):
        add(journal, read(NEXT))
    accepts(journal, close(SELL, fill=started_by, at=NEXT, read=seen, synced=seen + later))


@pytest.mark.parametrize(
    ("read_at", "synced"),
    [
        (lambda fill: 2, lambda fill: fill + 1),
        (lambda fill: fill + 1, lambda fill: 0),
        (lambda fill: fill + 1, lambda fill: fill),
        (lambda fill: fill + 1, lambda fill: fill + 2),
        (lambda fill: fill + 1, lambda fill: 99),
    ],
)
def test_a_close_not_planned_on_a_read_after_the_trade_is_refused(
    read_at: Callable[[int], int], synced: Callable[[int], int]
) -> None:
    """An earlier read would size the orders on the book before the trade."""
    journal, started_by = broken()
    made = close(
        *LEGS, fill=started_by, at=NEXT, read=read_at(started_by), synced=synced(started_by)
    )
    stopped(journal, made, "is planned on a read of the broker made after the trade it closes for")


def test_a_close_planned_on_another_decisions_read_is_refused() -> None:
    """Fills since that read may have moved the book its orders would be sized on."""
    journal, started_by = broken()
    for at in (AT, NEXT + timedelta(minutes=20)):
        seen = add(journal, read(at))
        made = close(*LEGS, fill=started_by, at=NEXT, read=seen)
        stopped(journal, made, "on the read at entry .*, which is of the decision at")


def test_a_close_names_the_newest_trade_that_started_it() -> None:
    journal, started_by = broken()
    for number in (1, 3, started_by - 1, started_by + 1, 99):
        said = f"closes 'chan_bollinger' for entry {number}, .*and entry {started_by} does"
        stopped(journal, close(*LEGS, fill=number, at=NEXT), said)
    newer = bring_in(journal, fill("x::2", "x-2", -1, instrument=USO))
    assert journal.view().closing(CHAN) == newer
    stopped(
        journal,
        close(*LEGS, fill=started_by, at=NEXT),
        f"for entry {started_by}, .*and entry {newer} does",
    )
    add(journal, read(NEXT))
    accepts(journal, close(*LEGS, fill=newer, at=NEXT))


@pytest.mark.parametrize(
    "ends", ["a trade that was not the broker's", "a switch-on", "no trade", "another strategy's"]
)
def test_nothing_closes_a_strategy_no_trade_of_the_brokers_stopped(ends: str) -> None:
    if ends == "no trade":
        journal, started_by = started(), 2
    elif ends == "a trade that was not the broker's":
        journal, started_by = broken("other")
    else:
        journal, started_by = broken()
    if ends == "a switch-on":
        off = journal.view().outside_fills[started_by].entry.off
        version = journal.view().persons[off].off
        add(journal, StrategyOnEntry(CHAN, version, AT, "closed by hand", BY))
    strategy = OTHER if ends == "another strategy's" else CHAN
    assert journal.view().closing(strategy) is None
    legs = tuple(
        replace(o, strategy=strategy, client_order_id=order_id(strategy, NEXT, n))
        for n, o in enumerate(LEGS, start=1)
    )
    record = close(*legs, fill=started_by, at=NEXT, strategy=strategy)
    said = "is not the fill that starts its close, and none does"
    if ends == "no trade":
        refuses(journal, record, said)
        return
    with pytest.raises(Halt, match=said):
        journal.record(journal.view(), record, AT)


def test_a_newer_trade_of_another_source_ends_the_close_before_it() -> None:
    """The newest trade of either source says what the position is now."""
    journal, started_by = broken()
    assert journal.view().closing(CHAN) == started_by
    earlier = journal.view()
    bring_in(journal, fill("x::2", "x-2", -1, instrument=USO), source="other")
    assert journal.view().closing(CHAN) is None and earlier.closing(CHAN) == started_by


def test_another_strategys_switch_on_ends_no_close() -> None:
    journal, started_by = broken()
    off = add(journal, StrategyOffEntry(OTHER, '"9"', AT, "a drill", BY))
    version = journal.view().persons[off].off
    add(journal, StrategyOnEntry(OTHER, version, AT, "the drill is over", BY))
    assert journal.view().closing(CHAN) == started_by


def test_a_close_folds_after_a_decision_that_plans_another_strategys_order_alone() -> None:
    journal, started_by = broken()
    other = planned(1, 1, GLD, OTHER, NEXT)
    add(journal, decision(other, at=NEXT, off=(CHAN,)))
    view = accepts(journal, close(*LEGS, fill=started_by, at=NEXT))
    assert view.close_at(NEXT, CHAN) == view.through.seq and view.close_at(NEXT, OTHER) is None
    assert view.orders_at(NEXT) == (*LEGS, other)


def test_one_decision_closes_a_strategy_once() -> None:
    journal, seq = closing()
    started_by = journal.view().closes[seq].fill
    with pytest.raises(Halt, match=f"is a second close of 'chan_bollinger' at .*entry {seq}"):
        journal.record(journal.view(), close(*LEGS, fill=started_by, at=NEXT), AT)
    # The next decision plans one of its own, which is how a leg left unfilled is tried again.
    later = NEXT + timedelta(minutes=20)
    seen = add(journal, read(later))
    made = close(planned(1, -10, GLD, at=later), fill=started_by, at=later, read=seen)
    accepts(journal, made)


@pytest.mark.parametrize(
    ("changes", "said"),
    [
        ({"read": 1}, "entry 1, which is no read"),
        ({"orders": (BUY,)}, "which is not what the id says"),
        ({"orders": (planned(1, -10, GLD, at=AT),)}, "which is not what the id says"),
        ({"orders": (planned(1, -10, GLD, OTHER, NEXT),)}, "which is not what the id says"),
        ({"orders": (replace(SELL, strategy=OTHER),)}, "an order of 'other"),
        ({"orders": (replace(SELL, client_order_id="mine"),)}, "whose id is no stamp"),
        ({"orders": (SELL, planned(2, -1, GLD, at=NEXT))}, "plans two orders of 'GLD'|of GLD"),
    ],
)
def test_a_close_that_does_not_say_one_thing_is_refused(
    changes: dict[str, object], said: str
) -> None:
    journal, started_by = broken()
    stopped(journal, replace(close(*LEGS, fill=started_by, at=NEXT), **changes), said)


def test_a_decision_and_a_close_never_both_plan_one_strategy() -> None:
    """Both would number their orders from 01, so two orders would share one client order id."""
    journal, seq = closing()
    mine = decision(planned(1, 1, at=NEXT), at=NEXT)
    with pytest.raises(Halt, match=f"which entry {seq} closes at the same decision"):
        journal.record(journal.view(), mine, AT)
    other = planned(1, 1, GLD, OTHER, NEXT)
    view = accepts(journal, decision(other, at=NEXT, off=(CHAN,)))
    assert view.orders_at(NEXT) == (*LEGS, other)
    assert (view.decision_orders(NEXT), view.close_orders(NEXT)) == ((other,), LEGS)
    journal, started_by = broken()
    planning = add(journal, mine)
    said = f"and entry {planning} plans orders of it at the same decision"
    with pytest.raises(Halt, match=said):
        journal.record(journal.view(), close(*LEGS, fill=started_by, at=NEXT), AT)


# The orders a close plans, and the verdict on one


def test_an_order_of_a_close_is_one_it_plans() -> None:
    journal, seq = closing()
    for changed in (
        replace(SELL, qty=D(-9)),
        replace(SELL, instrument=USO),
        planned(3, 1, at=NEXT),
    ):
        with pytest.raises(Halt, match=f"is not one entry {seq} plans"):
            journal.record(journal.view(), IntentEntry(seq, changed), AT)
    view = accepts(journal, IntentEntry(seq, SELL))
    assert view.orders[SELL.client_order_id].decision == seq


def test_a_verdict_on_a_closes_order_names_that_close() -> None:
    journal, seq = closing()
    add(journal, IntentEntry(seq, SELL))
    name = SELL.client_order_id
    for number in (None, 1, seq - 1, seq + 1, seq + 5):
        record = replace(verdict(name, book=seq + 1), close_entry=number)
        with pytest.raises(Halt, match=f"is a verdict on {name} that names .*the close at entry"):
            journal.record(journal.view(), record, AT)
    accepts(journal, replace(verdict(name, book=seq + 1), close_entry=seq))


@pytest.mark.parametrize(
    ("end", "state"),
    [
        ("Refused", OrderState.REFUSED),
        ("Abandoned", OrderState.ABANDONED),
        ("Lost", OrderState.LOST),
        ("Rejected", OrderState.REJECTED),
        ("Expired unfilled", OrderState.EXPIRED),
        ("Cancelled", OrderState.CANCELLED),
        ("Filled", OrderState.FILLED),
    ],
)
def test_a_closes_order_reaches_each_end_as_a_decisions_does(end: str, state: OrderState) -> None:
    journal, seq = closing()
    before = journal.view().book.positions_by_strategy[CHAN]
    for made in route(end, SELL, decided=seq, broker="b9", closing=True):
        view = accepts(journal, made)
    assert view.orders[SELL.client_order_id].state is state
    held = view.book.positions_by_strategy[CHAN]
    assert held == ({USO: D(-3)} if end == "Filled" else before)


# The order path


def _world(*orders: OrderIntent) -> tuple[World, int]:
    """An order path whose journal holds a close of `orders` at the decision, and no plan."""
    world = World(orders=orders or (order(1, -10), order(2, 1, gates.USO)), plan=False)
    world.store.quiet = True
    journal = Journal(world.store, ACCOUNT, PLANNER)  # type: ignore[arg-type]
    add(journal, opening())
    add(journal, read())
    seq = bring_in(journal, fill("x::1", "x-1", 10), strategy=gates.CHAN, switch=True)
    # The plan is made on a read of the broker after the trade came into the book.
    made = close(
        *world.orders,
        fill=seq,
        at=gates.DECISION,
        strategy=gates.CHAN,
        read=add(journal, read(gates.DECISION)),
        deployment=DEPLOYMENT,
        run=RUN,
        refs=world.refs,
    )
    number = world.record(made)
    world.store.quiet = False
    return world, number


def _brought(world: World, seq: int, *states: str) -> tuple[str, ...]:
    """Bring each order of the close at entry `seq` to its state, and give their ids."""
    for n, (made, state) in enumerate(zip(world.orders, states, strict=True), start=1):
        for record in route(state, made, decided=seq, broker=f"o-{n}", closing=True):
            world.record(placed(world.reader(), record))
    return tuple(made.client_order_id for made in world.orders)


def test_the_gate_is_handed_the_close_and_its_order_goes_out() -> None:
    world, seq = _world()
    assert world.send() is OrderState.ACKNOWLEDGED
    (made,) = [r for r in world.entries() if isinstance(r, VerdictEntry)]
    assert made.close_entry == seq and not made.verdict.adding
    assert world.submits == 1 and world.rebuilt() == 1


def test_the_gate_asked_about_a_whole_plan_is_handed_the_close_too() -> None:
    """The second leg buys what the strategy does not hold, so its close does not cover it."""
    world, _ = _world()
    first, second = world.path().ask([made.client_order_id for made in world.orders])
    assert first.verdict.approved
    assert not second.verdict.approved and second.verdict.limit is Limit.CLOSE_ENTRY


def test_the_gate_is_handed_no_close_on_a_decisions_order() -> None:
    world = World()
    assert world.send() is OrderState.ACKNOWLEDGED
    (made,) = [r for r in world.entries() if isinstance(r, VerdictEntry)]
    assert made.close_entry is None


@pytest.mark.parametrize("ends", ["a later switch-off", "no switch-off stands"])
def test_a_close_goes_out_only_under_the_switch_off_its_trade_names(ends: str) -> None:
    world, _ = _world()
    if ends == "a later switch-off":
        switch_off(world.store, gates.CHAN, why="the strategy is stopped for good")
    else:
        world.store.drop(off_switch_key(ACCOUNT, gates.CHAN))
    assert world.send() is OrderState.ABANDONED
    assert world.submits == 0 and "verdict" not in world.kinds()


def test_an_order_neither_a_close_nor_a_decision_plans_is_not_sent() -> None:
    world, _ = _world()
    with pytest.raises(Halt, match="is in no decision the journal holds"):
        world.path().send(order(3, 1).client_order_id)
    assert world.submits == 0


# Recover, which settles what a dead or halted send stage left


def _left_by_a_crash(*kinds: Callable[[str, int], Record]) -> tuple[RecoverWorld, str]:
    """A close of 50 USO at an earlier decision, whose one order a crash left after `kinds`."""
    world, _, started_by = _sold(close_of(DAYS[2]) + timedelta(hours=16), D(50))
    at = close_of(DAYS[3]) - timedelta(minutes=20)
    leg = order(1, -50, gates.USO, at=at)
    seen = world._record(ReadEntry("execution/send", at, REF, at))
    made = close(leg, fill=started_by, at=at, strategy=gates.CHAN, read=seen)
    seq = world._record(made)
    world._record(IntentEntry(seq, leg))
    for kind in kinds:
        world._record(kind(leg.client_order_id, seq))
    return world, leg.client_order_id


def _approved(name: str, seq: int) -> Record:
    return replace(verdict(name, book=seq + 1), close_entry=seq)


def test_recover_gives_up_a_closes_order_that_was_never_sent() -> None:
    world, name = _left_by_a_crash()
    result = world.recover()
    assert result.halt is None, result.halt.reason
    assert world.view().orders[name].state is OrderState.ABANDONED


def test_recover_looks_up_a_closes_order_left_sending_and_names_its_close() -> None:
    world, name = _left_by_a_crash(_approved, lambda name, seq: SendingEntry(name))
    calls: list[str] = []
    result = world.attempt(world.stage(brokers=doctored(world, calls=calls)))
    assert "find_order" in calls and "submit" not in calls
    # The list was asked for in the order's own session, when a broker can still list it later.
    assert world.view().orders[name].state is OrderState.IN_DOUBT
    at = close_of(DAYS[3]) - timedelta(minutes=20)
    assert result.halt is not None
    said = f"the close of {gates.CHAN} at the decision at {at.isoformat()} is not settled"
    assert f"{said}: the order {name} is InDoubt" in result.halt.reason


def test_an_order_of_a_decision_before_a_later_close_is_not_sent() -> None:
    """A close counts as its decision, which can hold no `decision` entry of its own."""
    world, _ = _world()
    path, view = world.path(), world.reader().view()
    earlier = SimpleNamespace(order=order(1, 1), decided_at=gates.DECISION - timedelta(minutes=20))
    with pytest.raises(Halt, match="the journal holds a later one at 2026-11-03T20:40"):
        path._newest(view, earlier)  # type: ignore[arg-type]


# A takeover of a dead runner's stage, and what each page says of a close


def _keep(world: World) -> Callable[[OrderLookup], BlobRef]:
    def keep(lookup: OrderLookup) -> BlobRef:
        data = encode(lookup)
        ref = BlobRef(f"kept/{sha256_of(data)}", sha256_of(data))
        world.store.create(ref.key, data, ref.sha256)
        return ref

    return keep


def _taken(world: World) -> TakenOver:
    return world.path().take_over(gates.DECISION, _keep(world), "execution/send", lambda took: took)


def test_a_takeover_leaves_a_closes_accepted_leg_working_and_gives_up_the_unsent_one() -> None:
    """A leg of a decision whose partner never went is cancelled. One of a close is not."""
    world, seq = _world()
    first, second = _brought(world, seq, "Acknowledged", "none")
    took = _taken(world)
    orders = world.reader().view().orders
    assert orders[first].state is OrderState.ACKNOWLEDGED
    assert orders[second].state is OrderState.ABANDONED
    assert "cancel" not in world.kinds() and "cancel" not in world.broker.calls
    assert took.plan == took.closing == world.orders and took.tried == ()
    # The same two legs under a decision: the accepted one is cancelled.
    other = World(orders=world.orders)
    for record in route("Acknowledged", world.orders[0], decided=3, broker="o-1"):
        other.record(placed(other.reader(), record))
    assert _taken(other).tried == (first,)


def test_a_takeover_looks_up_a_closes_order_left_in_doubt() -> None:
    world, seq = _world()
    first, _ = _brought(world, seq, "Sending", "Acknowledged")
    _taken(world)
    assert "find_order" in world.broker.calls and world.submits == 0
    assert "in_doubt" in world.kinds()
    assert world.reader().view().orders[first].state is OrderState.IN_DOUBT


def test_a_takeover_settles_the_close_and_the_plan_of_one_decision() -> None:
    world, seq = _world()
    mine = order(1, 2, strategy=OTHER)
    world.decide((mine,))
    took = _taken(world)
    assert took.plan == (*world.orders, mine) and took.closing == world.orders
    states = {name: one.state for name, one in world.reader().view().orders.items()}
    assert states == {o.client_order_id: OrderState.ABANDONED for o in took.plan}


def _halt(world: World) -> str:
    """The reason of the halt the send stage's takeover of the decision ends with."""
    account = world.account()
    halt = take_over(
        account,
        world.path(account),
        gates.DECISION,
        key="claim",
        keep=_keep(world),
        stage="execution/send",
        strategies=world.strategies(),
        where=(DEPLOYMENT, RUN, gates.DECISION),
        clock=world.clock,  # type: ignore[arg-type]
        report=Waits(),
        waited=lambda: None,
        store=lambda halt: halt,
    )
    return halt.reason


def _pages(world: World) -> dict[str, str]:
    """The reason of each page a takeover sent, by its scope."""
    start = f"{TAKEN_OVER.cause}:"
    sent = [a for a in world.alarms.alarms if a.cause.startswith(start)]
    return {a.cause.removeprefix(start).removesuffix(f":{ACCOUNT}"): a.reason for a in sent}


def test_a_takeover_pages_nothing_of_a_close_with_one_leg_working_and_one_never_sent() -> None:
    world, seq = _world()
    _brought(world, seq, "Acknowledged", "none")
    reason = _halt(world)
    assert _pages(world) == {} and "partner" not in reason
    assert "cancel" not in world.kinds()
    # The same two legs under a decision are a pair, which the takeover pages.
    other = World(orders=world.orders)
    for record in route("Acknowledged", world.orders[0], decided=3, broker="o-1"):
        other.record(placed(other.reader(), record))
    assert "partner" in _halt(other) and set(_pages(other)) == {f"claim#{gates.CHAN}"}


def test_a_takeover_pages_each_order_of_a_close_in_doubt_and_leaves_it_to_fill() -> None:
    world, seq = _world()
    names = _brought(world, seq, "Sending", "Sending")
    # A list that is not whole settles nothing.
    world.broker.reads["find_order"] = lambda: FoundOrder(Outcome.NOT_FOUND, (), False, b"")
    _halt(world)
    pages = _pages(world)
    assert len(pages) == 2
    for name, reason in zip(names, pages.values(), strict=True):
        assert f"the order {name} is in doubt" in reason and reason.endswith(CLOSE_RULE)


def test_a_takeover_that_cannot_read_its_journal_pages_each_order_of_a_close_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No page of one names the other or asks for its cancel, since neither is a partner."""
    world, seq = _world()
    names = _brought(world, seq, "Acknowledged", "Acknowledged")
    took = OrderPath._took_over

    def unread(path: OrderPath, *args: object) -> TakenOver:
        """The steps under the lease, where no read of the journal answers."""

        def fails(**changes: object) -> View:
            raise Halt("the journal could not be read")

        monkeypatch.setattr(path, "_view", fails)
        return took(path, *args)

    monkeypatch.setattr(OrderPath, "_took_over", unread)
    _halt(world)
    pages = _pages(world)
    assert set(pages) == {f"claim#{name}" for name in names}
    for name, other in (names, names[::-1]):
        said = pages[f"claim#{name}"]
        assert f"look up {name} to" in said and CLOSE_RULE in said
        assert other not in said and "pair" not in said and "cancel each one" not in said


def test_a_takeover_that_reads_no_loss_fires_the_stop_where_a_close_alone_was_planned() -> None:
    """A `close` is journaled whether or not the stop fired, so it proves nothing of the loss."""
    world, seq = _world()
    _brought(world, seq, "Acknowledged", "none")
    world.store.drop(world.refs["valuation"].key)
    reason = _halt(world)
    assert "the loss stop fired with no reading" in reason
    assert "the journal holds no `decision` entry of it" in reason
    # With the decision's own entry beside the close, the loss was read inside its stop.
    world, seq = _world()
    world.decide((order(1, 2, strategy=OTHER),))
    world.store.drop(world.refs["valuation"].key)
    assert "fired with no reading" not in _halt(world)


def test_the_wait_on_a_live_claim_holds_its_page_for_a_closes_order_in_doubt() -> None:
    world, seq = _world()
    _brought(world, seq, "Acknowledged", "none")
    waiting = SimpleNamespace(_account=world.account())
    held = SendStage._held_until
    assert held(waiting, gates.DECISION, lambda: None) is None  # type: ignore[arg-type]
    world, seq = _world()
    _brought(world, seq, "Sending", "none")
    waiting = SimpleNamespace(_account=world.account())
    assert held(waiting, gates.DECISION, lambda: None) is not None  # type: ignore[arg-type]


def test_the_kill_switch_cancels_an_accepted_order_of_a_close() -> None:
    """Only the kill switch cancels one, whatever else stops."""
    world, seq = _world()
    first, _ = _brought(world, seq, "Acknowledged", "none")
    ended = copy(world.orders[0], broker_order_id="o-1", state=BrokerState.CANCELLED)
    for call, held in (("cancel", None), ("lookup", ended)):
        answer = Ack(Outcome.ACCEPTED, "o-1", held, b"{}", gates.DECISION)
        world.broker.reads[call] = partial(lambda one: one, answer)
    world.store.put(kill_switch_key(ACCOUNT), b'{"pulled": "drill"}')
    world.plant_lease()
    switch = KillSwitch(
        world.account(),
        lambda at: world.broker,
        world.store,  # type: ignore[arg-type]
        world.storage(),
        world.clock,  # type: ignore[arg-type]
        decisions=(gates.DECISION,),
        deployment=DEPLOYMENT,
        run=RUN,
        release="r1",
        config_hashes={gates.CHAN: "c" * 64},
    )
    switch(lambda: None)
    assert "cancel" in world.broker.calls and "cancel" in world.kinds()
    assert world.reader().view().orders[first].state is OrderState.CANCELLED


def test_a_decisions_orders_stand_together_and_each_of_a_close_alone() -> None:
    pair = (planned(1, 1, GLD, OTHER, NEXT), planned(2, -1, USO, OTHER, NEXT))
    assert _together((*LEGS, *pair), LEGS) == [(OTHER, pair), (CHAN, (SELL,)), (CHAN, (BUY,))]
    assert _together(pair, ()) == [(OTHER, pair)]


def test_no_page_calls_a_closes_legs_partners_or_asks_for_a_cancel() -> None:
    world, seq = _world()
    first, second = _brought(world, seq, "Acknowledged", "none")
    view = world.reader().view()
    said, doubts = _standing(view, gates.DECISION)
    assert first in said and second in said and "partner" not in said and doubts == []
    assert passed_step(world.account(), view, gates.DECISION, lambda: None) == ""
    world, seq = _world()
    first, _ = _brought(world, seq, "InDoubt", "Acknowledged")
    step = passed_step(world.account(), world.reader().view(), gates.DECISION, lambda: None)
    assert step == (
        f"On the broker's site, look up {first} to sell 10 GLD, since where it stands is not "
        f"known. {CLOSE_RULE}"
    )
    _, doubts = _standing(world.reader().view(), gates.DECISION)
    ((doubt, rule),) = doubts
    assert first in doubt and rule == f". {CLOSE_RULE}"
    # An order of the decision's own plan in doubt has no such rule.
    world, _ = _world()
    mine = order(1, 2, strategy=OTHER)
    seq = world.decide((mine,))
    for record in route("InDoubt", mine, decided=seq, broker="o-9"):
        world.record(placed(world.reader(), record))
    view = world.reader().view()
    ((doubt, rule),) = _standing(view, gates.DECISION)[1]
    assert mine.client_order_id in doubt and rule == ""
    step = passed_step(world.account(), view, gates.DECISION, lambda: None)
    assert mine.client_order_id in step and CLOSE_RULE not in step


@pytest.mark.parametrize("page", ["the takeover's", "a passed stage's"])
def test_under_a_pulled_kill_switch_a_page_on_a_close_gives_the_switchs_step(page: str) -> None:
    """The switch cancels a close's orders too, so no page says to leave one to fill."""
    world, seq = _world()
    first, _ = _brought(world, seq, "Acknowledged", "Acknowledged")
    world.record(cancel(first, "o-1", 1, seq))
    world.store.put(kill_switch_key(ACCOUNT), b'{"pulled": "drill"}')
    account, view = world.account(), world.reader().view()
    if page == "the takeover's":
        leg, pulled = world.orders[:1], lambda: "the account's kill switch is pulled"
        said = _left_step(account, leg, None, gates.DECISION, gates.CHAN, (), pulled, close=True)
    else:
        said = passed_step(account, view, gates.DECISION, lambda: None)
    assert "kill switch is pulled" in said and "every other order still open" in said
    assert CLOSE_RULE not in said


def test_a_claim_with_no_takeover_pages_a_closes_order_in_doubt_and_leaves_it_to_fill() -> None:
    world, seq = _world()
    first, _ = _brought(world, seq, "InDoubt", "none")
    asked: list[dict[str, object]] = []

    def loss(*args: object, **kwargs: object) -> str:
        asked.append(kwargs)
        return ""

    waiting = SimpleNamespace(_account=world.account(), _loss_after=loss)
    with pytest.raises(Halt, match="sends nothing"):
        SendStage._taken(waiting, "claim", gates.DECISION, Waits(), ended=True)  # type: ignore[arg-type]
    (said,) = [a.reason for a in world.alarms.alarms if a.cause.startswith(CLAIM_TAKEN.cause)]
    assert first in said and said.endswith(CLOSE_RULE)
    # A close alone does not say the loss was read inside its stop.
    assert asked == [{"unread": True}]


def test_a_decision_with_neither_a_close_nor_a_plan_stands_nowhere() -> None:
    assert _standing(started().view(), NEXT)[0] == "the journal holds no plan of this decision"
    assert _standing(started().view(), AT)[0] == "the plan holds no order"


@pytest.mark.parametrize(
    ("states", "left"),
    [
        (("Acknowledged", "none"), True),
        (("Acknowledged", "Sending"), True),
        (("Acknowledged", "CancelSent"), True),
        # One leg works and the other never went. No partner is missing, so nothing is left.
        (("Acknowledged", "Refused"), False),
        (("Acknowledged", "Filled"), False),
    ],
)
def test_executions_start_takes_over_a_close_only_where_an_order_is_unsettled(
    states: tuple[str, str], left: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, seq = _world()
    _brought(world, seq, *states)
    assert _start_left(world, monkeypatch) is left


@pytest.mark.parametrize("states", [("InDoubt",), ("Acknowledged", "Refused")])
def test_executions_start_reads_the_decisions_own_orders_beside_a_close(
    states: tuple[str, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The close is settled, and another strategy's order is in doubt or its pair is broken."""
    world, seq = _world()
    _brought(world, seq, "Acknowledged", "Acknowledged")
    pair = order(1, 2, strategy=OTHER), order(2, -1, gates.USO, strategy=OTHER)
    legs = pair[: len(states)]
    decided = world.decide(legs)
    for n, (leg, state) in enumerate(zip(legs, states, strict=True), start=7):
        for record in route(state, leg, decided=decided, broker=f"o-{n}"):
            world.record(placed(world.reader(), record))
    assert _start_left(world, monkeypatch)


def _start_left(world: World, monkeypatch: pytest.MonkeyPatch) -> bool:
    """Whether execution's start finds the decision's stage left something to take over.

    A send result is stored, and its claim names a runner that is gone.
    """
    start = SimpleNamespace(
        _storage=SimpleNamespace(read_result=lambda *a: "a result", find_blob=lambda key: b"{}"),
        _account=world.account(),
        _deployment=DEPLOYMENT,
        _run_name=RUN,
        _stops=None,
        _ended_file=None,
    )
    start._plan_left = lambda at, runner: StartSettle._plan_left(start, at, runner)
    monkeypatch.setattr("ithildinruntime.execution.start.gone", lambda *a: True)
    monkeypatch.setattr("ithildinruntime.execution.start.read_claim", lambda data: None)
    return StartSettle._left(start, gates.DECISION, None)  # type: ignore[arg-type]


# The comparison with a replay


def _at(*records: Record) -> list[Record]:
    return list(records)


def test_a_replay_compares_each_close_beside_the_decisions_own_plan() -> None:
    other = planned(1, 1, GLD, OTHER, NEXT)
    plan = decision(other, at=NEXT)
    both = _at(close(*LEGS, fill=9, at=NEXT), plan)
    assert _plans(both, both, NEXT) == [(LEGS, LEGS), ((other,), (other,))]
    assert _plan_differs(_plans(both, both, NEXT), (), ()) == []
    assert _plans(both, both, AT) == [((), ())]
    # A close only shadow planned moves no order of the decision's plan to another place.
    found = _plan_differs(_plans(both, _at(plan), NEXT), (), ())
    assert [one.orders for one in found] == [{o.client_order_id} for o in LEGS]
    assert {one.side for one in found} == {_Side.REPLAY}
    assert all(one.close for one in found)
    smaller = _at(close(replace(SELL, qty=D(-9)), BUY, fill=9, at=NEXT), plan)
    (one,) = _plan_differs(_plans(both, smaller, NEXT), (), ())
    assert "differs from the replay's in its qty" in one.said and one.close
    (one,) = _plan_differs(_plans(both, both[:1], NEXT), (), ())
    assert one.orders == {other.client_order_id} and not one.close


def test_a_strategy_that_is_off_explains_no_difference_in_its_close() -> None:
    """A close is planned only while its strategy is off, so being off cannot be why it differs."""
    plan = decision(at=NEXT)
    theirs = _at(close(*LEGS, fill=9, at=NEXT), plan)
    explains = _of_strategy(CHAN)
    (first, second) = _plan_differs(_plans(_at(plan), theirs, NEXT), (), ())
    assert first.side is second.side is _Side.SHADOW
    assert not explains(first) and not explains(second)
    passed = GateAnswer(SELL.client_order_id, True, "c")
    *_, verdict_ = _plan_differs(_plans(theirs, theirs, NEXT), (), (passed,))
    assert verdict_.close and not explains(verdict_)
    mine = _at(decision(planned(1, 1, at=NEXT), at=NEXT))
    (one,) = _plan_differs(_plans(_at(plan), mine, NEXT), (), ())
    assert explains(one)


def test_a_close_is_found_by_its_strategy_at_its_decision() -> None:
    mine = close(*LEGS, fill=9, at=NEXT)
    theirs = close(planned(1, 1, GLD, OTHER, NEXT), fill=9, at=NEXT, strategy=OTHER)
    records = _at(mine, theirs, close(SELL, fill=9, at=AT))
    assert _closes(records, NEXT) == {CHAN: mine, OTHER: theirs}


def test_the_replay_reads_a_close_where_a_halt_came_before_the_decisions_own_plan() -> None:
    ref = BlobRef("snapshot", "b" * 64)
    made = replace(close(*LEGS, fill=9, at=NEXT), inputs={"snapshot": ref})
    entry = SimpleNamespace(seq=1, built_at=NEXT)
    shadow = SimpleNamespace(entries=((entry, made),))
    stage = SimpleNamespace(send="execution/send", account=ACCOUNT)
    comparer = SimpleNamespace(_stage=stage, _read=lambda at, name: None)
    got = _Comparing._inputs(comparer, NEXT, shadow)  # type: ignore[arg-type]
    assert got.snapshot == ref and got.off == (CHAN,)


# The supervisor


def test_an_unclean_run_that_only_planned_a_close_is_dated_from_it() -> None:
    journal, _ = closing()
    found = _judged(None, journal.view(), "paper", NEXT.date().isoformat(), "a crash")  # type: ignore[arg-type]
    assert (found.since, found.at) == (NEXT, NEXT)


def _asked(world: World, seq: int) -> View:
    name, _ = _brought(world, seq, "Acknowledged", "Acknowledged")
    world.record(cancel(name, "o-1", 1, seq))
    return world.reader().view()


@pytest.mark.parametrize("switch", [None, "pulled"])
def test_an_unsettled_cancel_of_a_close_names_no_pair_and_asks_for_no_cancel(
    switch: str | None,
) -> None:
    world, seq = _world()
    view = _asked(world, seq)
    order_ = view.orders[world.orders[0].client_order_id]
    assert _partners(view, order_) == []
    name = order_.intent.client_order_id
    late = past_deadline(
        [(order_, gates.DECISION)],
        gates.CLOSE,
        load_sessions(),
        {name: []},
        lambda: switch,
        closing={name},
    )
    (said,) = late
    assert f"the cancel of {name}, the broker's o-1, has been unsettled since" in said
    assert "Every order of the pair" not in said and ".." not in said
    if switch is None:
        assert "On the broker's site, look up o-1 to sell 10 GLD. It closes what" in said
        assert "leave it to fill" in said and "cancel each one still open" not in said
    else:
        assert "The account's kill switch is pulled, so on the broker's site cancel o-1" in said


def test_an_order_of_a_close_in_doubt_past_its_deadline_is_left_to_fill() -> None:
    world, seq = _world()
    name, _ = _brought(world, seq, "InDoubt", "none")
    order_ = world.reader().view().orders[name]
    late = partial(past_deadline, [(order_, gates.DECISION)], gates.CLOSE, load_sessions(), {})
    (said,) = late(closing={name})
    (other,) = late()
    assert said == f"{other}. {CLOSE_RULE}" and "has been in doubt since" in said


# The read after the close


def test_the_read_after_the_close_names_a_closes_order_as_settled() -> None:
    world, name = _left_by_a_crash()
    assert world.recover().halt is None
    result = closed(world)
    assert result.halt is None, result.halt.reason
    assert after_close(world).settled == (name,)


def test_the_read_after_the_close_names_a_working_leg_as_open() -> None:
    """One leg given up and the other works, at a broker that only lists it."""
    world, _, started_by = _sold(close_of(DAYS[2]) + timedelta(hours=16), D(50))
    at = close_of(DAYS[3]) - timedelta(minutes=20)
    world.prepare(at)
    legs = order(1, -50, gates.USO, at=at), order(2, -5, at=at)
    seen = world._record(ReadEntry("execution/send", at, REF, at))
    seq = world._record(close(*legs, fill=started_by, at=at, strategy=gates.CHAN, read=seen))
    for leg, state in zip(legs, ("Abandoned", "Acknowledged"), strict=True):
        for record in route(state, leg, decided=seq, broker="b9", closing=True):
            world._record(placed(world.planner, record))
    works = legs[1]
    listed = foreign(
        "b9",
        works.qty,
        client_order_id=works.client_order_id,
        instrument=works.instrument,
        type=works.type,
        time_in_force=works.time_in_force,
        submitted_at=at,
    )
    page = (ReceivedPage(b"[]", at),)
    brokers = doctored(world, open_orders=lambda: OrdersRead((listed,), page, True))
    result = closed(world, stage(world, brokers=brokers))
    assert result.halt is None, result.halt.reason
    found = after_close(world)
    assert (found.settled, found.open) == (names(legs[0]), names(works))


def test_the_sessions_orders_hold_a_closes_and_no_order_of_one_is_a_lone_leg() -> None:
    """One leg filled and one not would be a lone leg of a decision."""
    journal, seq = closing()
    for made in route("Filled", SELL, decided=seq, broker="b9", closing=True):
        add(journal, made)
    other = planned(1, 1, GLD, OTHER, NEXT)
    add(journal, decision(other, at=NEXT, off=(CHAN,)))
    view = journal.view()
    held = planned_orders(view, NEXT.date())[:2]
    assert session_orders(view, NEXT.date()) == [*(o for _, o in held), *LEGS, other]
    mine = planned_orders(view, NEXT.date())
    assert [order_ for _, order_ in mine[2:]] == [other]
    assert lone_legs(view, mine, NEXT.date()) == []
    assert session_orders(view, NEXT.date() + timedelta(days=1)) == []
