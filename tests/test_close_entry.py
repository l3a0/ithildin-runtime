"""The `close` entry, which plans the exit of a position the broker's own trade left (#152).

A trade of the broker's own has no exit: its strategy is off, and no decision asked for what it
left. #152's second pull request plans one `close` for each such strategy at a decision. This
release reads the kind first, and holds everything that settles, takes over, looks up or compares
a decision's plan to do the same for a close. So each close here is recorded by hand.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from ithildinruntime.core import (
    SUITE,
    BlobRef,
    Halt,
    Limit,
    OrderIntent,
    OrderLookup,
    OrderState,
    encode,
    load_sessions,
    off_switch_key,
    order_id,
    sha256_of,
)
from ithildinruntime.execution.order_path import TakenOver
from ithildinruntime.execution.send import _standing, _together, passed_step
from ithildinruntime.execution.start import StartSettle
from ithildinruntime.journal import (
    GateAnswer,
    IntentEntry,
    Journal,
    ReadEntry,
    Record,
    SendingEntry,
    StrategyOnEntry,
    VerdictEntry,
    View,
    record_of,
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
    opening,
    placed,
    planned,
    read,
    route,
    started,
    verdict,
)
from tests.support.order_world import DEPLOYMENT, PLANNER, RUN, World, order
from tests.support.recover_world import RecoverWorld
from tests.support.sim_world import close_of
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

    It returns the number of the `outside_fill` that starts the close.
    """
    legs = planned(1, 10), planned(2, -10, USO)
    journal = started(*legs)
    for n, leg in enumerate(legs, start=1):
        for made in route("Acknowledged", leg, broker=f"b{n}"):
            add(journal, made)
        add(journal, filled(fill(f"f{n}", f"b{n}", leg.qty, instrument=leg.instrument)))
    return journal, bring_in(journal, fill("x::1", "x-1", 7, instrument=USO), source=source)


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
    assert view.close_entry(seq).seq == seq and record_of(view.close_entry(seq)) == record
    assert view.close_entry(started_by) is None and before.close_entry(seq) is None
    assert view.planned(seq) == LEGS and view.planned_at(seq) == NEXT
    assert view.closed_at(NEXT) == LEGS == view.orders_at(NEXT) and view.decided_at(NEXT) == ()
    assert before.closed_at(NEXT) == () and view.closed_at(AT) == ()
    # It plans orders and moves nothing.
    assert view.book.cash == before.book.cash
    assert view.book.positions_by_strategy == before.book.positions_by_strategy


@pytest.mark.parametrize("synced", [2, None])
def test_a_close_holds_one_leg_and_names_an_earlier_sync(synced: int | None) -> None:
    journal, started_by = broken()
    accepts(journal, close(SELL, fill=started_by, at=NEXT, synced=synced or started_by))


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


def test_one_decision_closes_a_strategy_once() -> None:
    journal, seq = closing()
    started_by = journal.view().closes[seq].fill
    with pytest.raises(Halt, match=f"is a second close of 'chan_bollinger' at .*entry {seq}"):
        journal.record(journal.view(), close(*LEGS, fill=started_by, at=NEXT), AT)
    # The next decision plans one of its own, which is how a leg left unfilled is tried again.
    later = NEXT + timedelta(minutes=20)
    accepts(journal, close(planned(1, -10, GLD, at=later), fill=started_by, at=later))


@pytest.mark.parametrize(
    ("changes", "said"),
    [
        ({"read": 1}, "entry 1, which is no read"),
        ({"synced": 0}, "was synced through entry 0, no entry before it"),
        ({"synced": 99}, "was synced through entry 99, no entry before it"),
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
    assert (view.decided_at(NEXT), view.closed_at(NEXT)) == ((other,), LEGS)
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


def test_a_closes_order_reaches_each_end_as_a_decisions_does() -> None:
    journal, seq = closing()
    for made in route("Filled", SELL, decided=seq, broker="b9", closing=True):
        view = accepts(journal, made)
    assert view.orders[SELL.client_order_id].state is OrderState.FILLED
    assert view.book.positions_by_strategy[CHAN] == {USO: D(-3)}


# The order path


def _world(*orders: OrderIntent) -> tuple[World, int]:
    """An order path whose journal holds a close of `orders` at the decision, and no plan."""
    world = World(orders=orders or (order(1, -10), order(2, 1, gates.USO)), plan=False)
    world.store.quiet = True
    journal = Journal(world.store, ACCOUNT, PLANNER)  # type: ignore[arg-type]
    add(journal, opening())
    add(journal, read())
    seq = bring_in(journal, fill("x::1", "x-1", 10), strategy=gates.CHAN)
    # The plan is made on a read of the broker after the trade came into the book.
    made = close(
        *world.orders,
        fill=seq,
        at=gates.DECISION,
        strategy=gates.CHAN,
        read=add(journal, read()),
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


def test_the_gate_is_handed_the_close_and_refuses_its_order_until_it_reads_one() -> None:
    world, seq = _world()
    assert world.send() is OrderState.REFUSED
    (made,) = [r for r in world.entries() if isinstance(r, VerdictEntry)]
    assert made.close_entry == seq and made.verdict.limit is Limit.CLOSE_ENTRY
    assert world.submits == 0


def test_the_gate_is_handed_no_close_on_a_decisions_order() -> None:
    world = World()
    assert world.send() is OrderState.ACKNOWLEDGED
    (made,) = [r for r in world.entries() if isinstance(r, VerdictEntry)]
    assert made.close_entry is None


def test_an_order_of_a_close_is_abandoned_while_its_strategy_is_off() -> None:
    """The second pull request teaches the controls the close, so until then none passes them."""
    world, _ = _world()
    data = encode({"off": True})
    world.store.create(off_switch_key(ACCOUNT, gates.CHAN), data, sha256_of(data))
    assert world.send() is OrderState.ABANDONED
    assert world.submits == 0 and "verdict" not in world.kinds()


def test_an_order_neither_a_close_nor_a_decision_plans_is_not_sent() -> None:
    world, _ = _world()
    with pytest.raises(Halt):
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


def _taken(world: World) -> TakenOver:
    def keep(lookup: OrderLookup) -> BlobRef:
        data = encode(lookup)
        ref = BlobRef(f"kept/{sha256_of(data)}", sha256_of(data))
        world.store.create(ref.key, data, ref.sha256)
        return ref

    return world.path().take_over(gates.DECISION, keep, "execution/send", lambda took: took)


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
    assert world.reader().view().orders[first].state in (OrderState.IN_DOUBT, OrderState.LOST)


def test_a_takeover_settles_the_close_and_the_plan_of_one_decision() -> None:
    world, seq = _world()
    mine = order(1, 2, strategy=OTHER)
    world.decide((mine,))
    took = _taken(world)
    assert took.plan == (*world.orders, mine) and took.closing == world.orders
    states = {name: one.state for name, one in world.reader().view().orders.items()}
    assert states == {o.client_order_id: OrderState.ABANDONED for o in took.plan}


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
        f"On the broker's site, look up {first} to sell 10 GLD, since where it stands is not known"
    )
    _, doubts = _standing(world.reader().view(), gates.DECISION)
    assert len(doubts) == 1 and first in doubts[0]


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
    states: tuple[str, str], left: bool
) -> None:
    world, seq = _world()
    _brought(world, seq, *states)
    view = world.reader().view()
    start = SimpleNamespace(_plan_left=lambda at, runner: (view, view.orders_at(at)))
    assert StartSettle._left(start, gates.DECISION, None) is left  # type: ignore[arg-type]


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
        assert "On the broker's site, look up o-1 to sell 10 GLD, which closes what" in said
        assert "leave it to fill" in said and "cancel each one still open" not in said
    else:
        assert "The account's kill switch is pulled, so on the broker's site cancel o-1" in said
