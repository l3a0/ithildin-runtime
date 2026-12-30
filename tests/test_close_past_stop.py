"""A leg of the close after a broker's own trade goes out past a loss stop that fired (#117).

Every other order stops on a fired stop, a decision's order that only reduces included, so most
tests here send one of each. Each test's number is the item of #117's `## Tests` it shows. The
gate's half is asked directly, and the order path's half through a journal that holds the trade
and the `close` entry planned for it. `tests/test_gate_oracle.py` holds item 10 for the gate, and
`rebuilt` holds it here.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import timedelta

import pytest

from ithildinruntime.core import (
    Halt,
    InstrumentId,
    JournalEntry,
    Limit,
    OrderIntent,
    OrderState,
    OrderType,
    PlannedClose,
    StopState,
    TimeInForce,
    account_halts_prefix,
    account_lease_key,
    encode,
    kill_switch_key,
    off_switch_key,
    run_halt_key,
    strategy_halts_prefix,
)
from ithildinruntime.execution.latch import StopBlob
from ithildinruntime.execution.lease import free_lease
from ithildinruntime.journal import (
    AbandonedEntry,
    AckEntry,
    FillEntry,
    GateAnswer,
    IntentEntry,
    OpeningEntry,
    SendingEntry,
    StopClearedEntry,
    StopFiredEntry,
    StrategyOnEntry,
    VerdictEntry,
)
from ithildinruntime.monitoring.replay import _explaining, _plan_differs, _plans, _Shadow
from tests.support import gates, splits
from tests.support.gates import CENT, CHAN, GLD, OTHER, QTY, USO, book, d
from tests.support.journals import (
    BY,
    ack,
    add,
    bring_in,
    close,
    decision,
    fill,
    read,
    switch_off,
)
from tests.support.order_world import (
    ACCOUNT,
    AT,
    CASH,
    DEPLOYMENT,
    RUN,
    World,
    halted,
    order,
    planted_verdict,
)
from tests.test_latch import (
    KEY,
    PAST,
    answered,
    clear,
    entry_prefix,
    fire_in,
    past_verdict,
    standing,
    stop_kinds,
)

ABSENT, FIRED, UNREADABLE = StopState.ABSENT, StopState.FIRED, StopState.UNREADABLE
STOP = d(100)
TICK = timedelta(microseconds=1)

# The gate


def covered(intent: OrderIntent, held: Mapping | None = None, **changes: object) -> gates.World:
    """A check of an order its close plans, on a strategy that holds 10 GLD, or `held`."""
    made = gates.World(intent=intent, book=book(held or {CHAN: {GLD: 10}}), **changes)
    return made.given(close_entry=PlannedClose(CHAN, (intent,)))


def answer(world: gates.World) -> Limit | None:
    """The limit a verdict names, or `None` where it approves."""
    verdict = world.check()
    assert verdict.approved == (verdict.limit is None)
    return verdict.limit


# Each field of an order, and one step from the value the order below holds.
OFF: dict[str, tuple[object, ...]] = {
    "strategy": (OTHER,),
    "instrument": (USO,),
    "client_order_id": ("new-2",),
    "qty": (d(5), -5 - QTY, -5 + QTY),
    "type": (OrderType.MARKET,),
    "time_in_force": (TimeInForce.DAY,),
}


@pytest.mark.parametrize("stop", StopState)
def test_1_an_order_one_step_off_the_closes_own_is_refused_on_close_entry(stop: StopState) -> None:
    assert set(OFF) == set(OrderIntent.__dataclass_fields__)
    mine = gates.order(-5)
    world = covered(mine)
    # It only reduces and its own close covers it, so the one field is what refuses it.
    assert answer(world) is None and not world.check().adding
    for field, values in OFF.items():
        for value in values:
            theirs = replace(mine, **{field: value})
            other = world.given(close_entry=PlannedClose(CHAN, (theirs,)), stop=stop)
            assert answer(other) is Limit.CLOSE_ENTRY, (field, value)
    # The strategy of the entry itself, whose order names the strategy it is of.
    other = world.given(close_entry=PlannedClose(OTHER, (mine,)), stop=stop)
    assert answer(other) is Limit.CLOSE_ENTRY


@pytest.mark.parametrize("place", [0, 1])
def test_1_a_close_covers_each_of_its_orders(place: int) -> None:
    legs = (gates.order(-10, name="new-1"), gates.order(6, USO, name="new-2"))
    world = covered(legs[place], {CHAN: {GLD: 10, USO: -6}})
    world = world.given(close_entry=PlannedClose(CHAN, legs), stop=FIRED)
    assert answer(world) is None and not world.check().adding


ROOMS = {
    "flat": ({CHAN: {GLD: 10}}, [], 10),
    # A working order takes up four of the ten.
    "a working order": ({CHAN: {GLD: 10}}, [gates.order(-4, name="old-1")], 6),
    # The account holds seven, so it passes flat before the strategy's leg does.
    "another strategy": ({CHAN: {GLD: 10}, OTHER: {GLD: -3}}, [], 7),
    "both": ({CHAN: {GLD: 10}, OTHER: {GLD: -3}}, [gates.order(-4, name="old-1")], 3),
}


@pytest.mark.parametrize("room", ROOMS)
@pytest.mark.parametrize("side", [1, -1], ids=["long", "short"])
@pytest.mark.parametrize("stop", [ABSENT, FIRED])
def test_2_a_close_reaches_flat_and_never_past_it(room: str, side: int, stop: StopState) -> None:
    held, opens, left = ROOMS[room]
    held = {name: {i: side * qty for i, qty in legs.items()} for name, legs in held.items()}
    opens = [replace(o, qty=side * o.qty) for o in opens]
    for qty, named in ((left - QTY, None), (left, None), (left + QTY, Limit.CLOSE_ENTRY)):
        world = covered(gates.order(-side * qty)).at(book=book(held, opens)).given(stop=stop)
        assert answer(world) is named, qty


def test_2_a_close_that_grows_the_account_is_not_covered() -> None:
    """The strategy's leg shrinks, and the account's short grows, as another strategy is short."""
    held = {CHAN: {GLD: 10}, OTHER: {GLD: -10}}
    world = covered(gates.order(-1), held).given(stop=FIRED)
    assert world.check().adding and answer(world) is Limit.CLOSE_ENTRY


ANSWERS = {
    # The stop's state, then what refuses a covered order, one its close does not cover, and one
    # with no close entry.
    ABSENT: (None, Limit.CLOSE_ENTRY, None),
    FIRED: (None, Limit.CLOSE_ENTRY, Limit.STOP),
    UNREADABLE: (Limit.STOP, Limit.CLOSE_ENTRY, Limit.STOP),
}


@pytest.mark.parametrize("stop", StopState)
def test_3_each_state_of_the_stop_with_each_kind_of_order(stop: StopState) -> None:
    mine = covered(gates.order(-10)).given(stop=stop)
    uncovered = mine.given(close_entry=PlannedClose(CHAN, (gates.order(-9),)))
    none = mine.given(close_entry=None)
    assert tuple(answer(w) for w in (mine, uncovered, none)) == ANSWERS[stop]


@pytest.mark.parametrize("stop", [ABSENT, FIRED])
def test_4_a_days_loss_past_its_stop_holds_every_order_but_a_close(stop: StopState) -> None:
    for off, past in ((-1, False), (0, False), (1, True)):
        mine = covered(gates.order(-10)).losing(STOP + off * CENT).held_to(loss_stop=STOP)
        mine = mine.given(stop=stop)
        assert mine.check().loss.past is past
        assert answer(mine) is None
        reducing = answer(mine.given(close_entry=None))
        stopped = Limit.STOP if stop is FIRED else None
        assert reducing is (stopped or (Limit.LOSS_STOP if past else None))


type Move = Callable[[gates.World, int], gates.World]


def _legs(count: int) -> list[OrderIntent]:
    return [gates.order(1, USO, name=f"old-{n}") for n in range(count)]


# How each limit is set one step below its bound, at it and one past it, for the sale of 10 GLD.
HOLDS: dict[str, Move] = {
    "max_order_qty": lambda w, off: w.held_to(
        max_order_qty={GLD: 10 - off * QTY, USO: d(1)}, max_position={GLD: d(0), USO: d(0)}
    ),
    "max_open_orders": lambda w, off: w.at(book=book({CHAN: {GLD: 10}}, _legs(3 + off))).held_to(
        max_open_orders=4
    ),
    # Selling 10 GLD leaves another strategy's USO standing alone.
    "max_net": lambda w, off: w.at(book=book({CHAN: {GLD: 10}, OTHER: {USO: -10}})).held_to(
        max_net=10 - off * CENT
    ),
    "moc_cutoff": lambda w, off: w.at(now=gates.CLOSE - timedelta(minutes=12) + off * TICK).held_to(
        moc_cutoff=12
    ),
}


@pytest.mark.parametrize("limit", HOLDS)
@pytest.mark.parametrize("past", [False, True], ids=["inside", "past"])
def test_5_each_limit_still_holds_a_close_under_a_fired_stop(limit: str, past: bool) -> None:
    for off, named in ((-1, None), (0, None), (1, Limit(limit))):
        world = HOLDS[limit](covered(gates.order(-10)), off).given(stop=FIRED)
        if past:
            world = world.losing(STOP + CENT).held_to(loss_stop=STOP)
            assert world.check().loss.past
        assert answer(world) is named, off


def test_5_an_order_in_doubt_holds_a_close_of_its_instrument_alone() -> None:
    opens = [gates.order(1, GLD, name="old-1"), gates.order(1, USO, name="old-2")]
    world = covered(gates.order(-10)).at(book=book({CHAN: {GLD: 10}}, opens)).given(stop=FIRED)
    for name, named in ((GLD, Limit.IN_DOUBT), (USO, None)):
        assert answer(world.at(book=replace(world.book, in_doubt=(name,)))) is named


def test_5_no_limit_on_a_position_and_no_split_holds_a_close() -> None:
    world = covered(gates.order(-10)).given(stop=FIRED)
    tight = {GLD: d(0), USO: d(0)}
    order_qty = {GLD: d(10), USO: d(10)}
    assert answer(world.held_to(max_position=tight, max_order_qty=order_qty)) is None
    assert answer(world.held_to(max_gross=d(0))) is None
    row = splits.split(str(GLD), gates.TODAY, 1, 8)
    snap = replace(world.snapshot, splits=replace(world.snapshot.splits, rows={GLD: (row,)}))
    split = world.at(snapshot=snap)
    # The same split refuses an order that adds.
    assert split.at(intent=gates.order(1)).given(close_entry=None, stop=ABSENT).check().limit in (
        Limit.SPLIT,
    )
    assert answer(split) is None


@pytest.mark.parametrize("stop", [ABSENT, FIRED])
def test_5_a_loss_that_cannot_be_computed_holds_a_close(stop: StopState) -> None:
    world = covered(gates.order(-10)).given(stop=stop)
    assert answer(world) is None
    with pytest.raises(Halt, match="the valuation is missing"):
        world.given(valuation=None).check()
    early = replace(world.snapshot, bars={USO: world.snapshot.bars[USO]})
    with pytest.raises(Halt, match="GLD is fresh and has no bar"):
        world.at(snapshot=early).check()
    path = world_of(valuation=gates.valuation(CASH, replayed_through=1, session=gates.TODAY))
    if stop is FIRED:
        assert fire_in(path) == ""
    halted(path, "the valuation is of 2026-11-03")
    ended(path, "the valuation is of 2026-11-03")


PAIR = {CHAN: {GLD: 10, USO: -6}}
LARGE, SMALL = gates.order(-10, name="new-1"), gates.order(6, USO, name="new-2")
NETS = {
    # The book, the open orders and the leg, then the refused figure under a cap of 6 and of 5.
    "the larger leg, first": (PAIR, [], LARGE, None, 6),
    "the smaller leg, with the larger unfilled": (PAIR, [LARGE], SMALL, 10, 10),
    "the smaller leg, with the larger filled": ({CHAN: {USO: -6}}, [], SMALL, None, None),
    "a lone leg": ({CHAN: {GLD: 10}}, [], LARGE, None, None),
}


@pytest.mark.parametrize("row", NETS)
@pytest.mark.parametrize("cap", [6, 5])
def test_9_max_net_reads_each_leg_of_a_pair_alone(row: str, cap: int) -> None:
    held, opens, leg, *figures = NETS[row]
    world = covered(leg, held).at(book=book(held, opens)).held_to(max_net=d(cap))
    verdict = world.given(close_entry=PlannedClose(CHAN, (LARGE, SMALL)), stop=FIRED).check()
    figure = figures[0 if cap == 6 else 1]
    if figure is None:
        assert verdict.approved
    else:
        assert (verdict.limit, verdict.value, verdict.bound) == (Limit.MAX_NET, d(figure), d(cap))


def test_9_max_net_counts_another_strategys_position() -> None:
    world = covered(LARGE, {CHAN: {GLD: 10}, OTHER: {USO: -10}}).given(stop=FIRED)
    refused = world.held_to(max_net=d(6)).check()
    assert (refused.limit, refused.value) == (Limit.MAX_NET, d(10))
    assert answer(world.held_to(max_net=d(10))) is None


# The order path


def sale(place: int = 1, qty: object = -10, instrument: InstrumentId = GLD) -> OrderIntent:
    return order(place, qty, instrument)


PAIRED = (sale(), sale(2, 6, USO))
HELD = {GLD: 10, USO: -6}


def _loses(loss: object) -> dict[str, object]:
    """A valuation the account has lost `loss` since, and a stop of 100."""
    return {
        "valuation": gates.valuation(CASH + d(loss), replayed_through=1),
        "constraints": (gates.constraints(loss_stop=STOP),),
    }


def world_of(
    *orders: OrderIntent,
    by: str = "close",
    held: Mapping[InstrumentId, object] | None = None,
    theirs: Mapping[InstrumentId, object] | None = None,
    working: OrderIntent | None = None,
    **changes: object,
) -> World:
    """An account that holds `held` of a trade of the broker's own, and plans `orders`.

    They are the legs of a `close`, or of a `decision` where `by` says so, on the same book.
    Every fill is at 1, the price each instrument is marked at, so the day's loss is the
    valuation's alone. `theirs` is another strategy's, and `working` an order of the session
    before that the broker holds.
    """
    world = World(orders=orders or (sale(),), plan=False, **changes)  # type: ignore[arg-type]
    world.store.quiet = True
    journal = world.planner
    add(journal, OpeningEntry(ACCOUNT, CASH))
    add(journal, read())
    if working is not None:
        seq = world.decide((working,), AT - timedelta(days=1))
        name = working.client_order_id
        world.record(IntentEntry(seq, working))
        world.record(planted_verdict(name, seq + 1))
        world.record(SendingEntry(name))
        world.record(ack(name, "b-early"))
        world.plant_lease()

    def trade(strategy: str, legs: Mapping[InstrumentId, object]) -> int:
        made = [
            fill(f"{strategy}::{n}", f"{strategy}-{n}", qty, 1, name)
            for n, (name, qty) in enumerate(legs.items(), 1)
        ]
        return bring_in(journal, *made, strategy=strategy, switch=by == "close")

    if theirs:
        trade(OTHER, theirs)
    started_by = trade(CHAN, held or {GLD: 10})
    seen = add(journal, read(AT))
    if by == "close":
        world.record(
            close(
                *world.orders,
                fill=started_by,
                at=AT,
                strategy=CHAN,
                read=seen,
                deployment=DEPLOYMENT,
                run=RUN,
                refs=world.refs,
            )
        )
    else:
        world.decide(world.orders, read=seen)
    world.store.quiet = False
    return world


def verdicts(world: World) -> list[VerdictEntry]:
    names = {o.client_order_id for o in world.orders}
    return [
        r for r in world.entries() if isinstance(r, VerdictEntry) and r.client_order_id in names
    ]


def sent(world: World, place: int = 1, account=None) -> None:  # type: ignore[no-untyped-def]
    """Send one order, which goes out, and work the gate's answer out again from the journal."""
    before = world.submits
    assert world.send(place, account) is OrderState.ACKNOWLEDGED
    assert world.submits == before + 1
    assert world.rebuilt() == len([v for v in verdicts(world) if v.verdict.approved])


def held_on(world: World, limit: Limit, match: str = "") -> str:
    """Send one order, which the gate refuses on `limit`, and give the halt's reason if any."""
    try:
        state, reason = world.send(), ""
    except Halt as halt:
        state, reason = world.state(), halt.reason
    assert state is OrderState.REFUSED and world.submits == 0
    assert verdicts(world)[-1].verdict.limit is limit
    assert match in reason
    return reason


def ended(world: World, match: str, place: int = 1) -> str:
    """Why an order's `abandoned` entry says it never went, with nothing sent."""
    name = world.orders[place - 1].client_order_id
    (made,) = [
        r for r in world.entries() if isinstance(r, AbandonedEntry) and r.client_order_id == name
    ]
    assert match in made.reason and world.submits == 0
    return made.reason


@pytest.mark.parametrize("by", ["close", "decision"])
def test_the_two_worlds_send_the_same_order_while_no_stop_stands(by: str) -> None:
    world = world_of(by=by)
    sent(world)
    (made,) = verdicts(world)
    assert (made.close_entry is not None) == (by == "close")
    assert not made.verdict.adding and made.stop == ABSENT


@pytest.mark.parametrize("room", ["flat", "a working order", "another strategy"])
def test_2_the_path_sends_a_close_to_flat_and_refuses_one_past_it(room: str) -> None:
    given: dict[str, object] = {
        "flat": {},
        "a working order": {
            "working": order(1, -4, GLD, at=AT - timedelta(days=1)),
        },
        "another strategy": {"theirs": {GLD: -3}},
    }[room]
    left = ROOMS[room][2]
    for qty in (left - 1, left):
        world = world_of(sale(qty=-qty), **given)
        assert fire_in(world) == ""
        sent(world)
    world = world_of(sale(qty=-left - 1), **given)
    assert fire_in(world) == ""
    held_on(world, Limit.CLOSE_ENTRY)


@pytest.mark.parametrize("stop", StopState)
def test_3_the_path_sends_what_the_gate_lets_out_under_each_state(stop: StopState) -> None:
    kinds = (world_of(), world_of(sale(qty=-11)), world_of(by="decision"))
    for world, named in zip(kinds, ANSWERS[stop], strict=True):
        if stop is FIRED:
            assert fire_in(world) == ""
        elif stop is UNREADABLE:
            world.store.refuse(("get", KEY))
        if named is None:
            sent(world)
        else:
            held_on(world, named)
        assert verdicts(world)[-1].stop == stop
        assert world.alarms.sent == []


def test_4_the_path_fires_the_stop_before_the_verdict_of_a_close_and_sends_it() -> None:
    for loss, fires in ((STOP - CENT, False), (STOP, False), (STOP + CENT, True)):
        world = world_of(**_loses(loss))
        sent(world)
        firing = ["stop_fired", "stop_stored"] if fires else []
        kinds = world.kinds()
        assert kinds[kinds.index("intent") :] == ["intent", *firing, "verdict", "sending", "ack"]
        assert len(world.alarms.sent) == fires
        (made,) = verdicts(world)
        assert made.verdict.loss.past is fires and made.stop == (FIRED if fires else ABSENT)
        if fires:
            entry = standing(world).standing.entry
            assert (entry.deployment, entry.run, entry.decision_at) == (DEPLOYMENT, RUN, AT)
        # The same book and the same order, planned by a decision.
        other = world_of(by="decision", **_loses(loss))
        if fires:
            halted(other, "past its stop of 100")
            assert other.state() is not OrderState.ACKNOWLEDGED
        else:
            sent(other)


def test_4_a_close_that_fires_the_stop_pages_before_it_journals_the_firing() -> None:
    world = world_of(**_loses(STOP + CENT))
    paged: list[int] = []

    def after(number: int, op: str, key: str) -> None:
        if op == "create" and world.every_kind()[-1] == "stop_fired" and not paged:
            paged.append(len(world.alarms.sent))

    world.store.after = after
    sent(world)
    assert paged == [1]


@pytest.mark.parametrize("ask", [False, True], ids=["send", "ask"])
def test_5_the_cutoff_holds_a_close_past_a_fired_stop(ask: bool) -> None:
    for past in (False, True):
        world = world_of(caps=gates.caps(moc_cutoff=10))
        assert fire_in(world) == ""
        world.clock.at = gates.CLOSE - timedelta(minutes=10) + (TICK if past else timedelta(0))
        if ask:
            (asked,) = world.path().ask([world.orders[0].client_order_id])
            assert asked.verdict.approved is not past
            assert asked.verdict.limit is (Limit.MOC_CUTOFF if past else None)
        elif past:
            halted(world, "its market-on-close cutoff")
            ended(world, "its market-on-close cutoff")
        else:
            sent(world)


CAPPED: dict[str, dict[str, object]] = {
    "max_order_qty": {
        "max_order_qty": {GLD: d(9), USO: d(1)},
        "max_position": {GLD: d(0), USO: d(0)},
    },
    "max_open_orders": {"max_open_orders": 0},
    "max_net": {"max_net": d(9)},
}


@pytest.mark.parametrize("limit", [*CAPPED, "close_entry"])
@pytest.mark.parametrize("ask", [False, True], ids=["send", "ask"])
def test_8_a_leg_refused_on_a_limit_names_it_and_adds_no_page(limit: str, ask: bool) -> None:
    given = _loses(STOP + CENT)
    given["constraints"] = (gates.constraints(loss_stop=STOP, **CAPPED.get(limit, {})),)
    # A sale of 11 of the 10 GLD held is one its close does not cover.
    leg = sale(qty=-11) if limit == "close_entry" else sale()
    # Selling the GLD leaves another strategy's USO alone, which is what `max_net` reads.
    world = world_of(leg, theirs={USO: -10}, **given)
    if ask:
        (asked,) = world.path().ask([world.orders[0].client_order_id])
        assert asked.verdict.limit is Limit(limit)
        figure = "" if limit == "close_entry" else ", at"
        assert f"the gate refused {asked.client_order_id} on {limit}{figure}" in asked.reason
    else:
        assert held_on(world, Limit(limit)) == ""
    # One page, for the firing.
    assert len(world.alarms.sent) == 1 and stop_kinds(world) == ["stop_fired", "stop_stored"]
    # The next check of it, under the firing that stands, pages nothing more.
    path = world_of(leg, theirs={USO: -10}, **given)
    assert fire_in(path) == ""
    held_on(path, Limit(limit))
    assert path.alarms.sent == []


# 6. A firing that lands while the order is on its way


def _firing_at(world: World, at: int, account) -> Callable[[], bool]:  # type: ignore[no-untyped-def]
    """Fire the stop just before store call `at`, from this process or another one.

    It fires on a thread of its own, as the lease's renewal and the loss reading do. Where the
    send holds a lock the firing needs, the firing lands as soon as the lock is let go. The
    call it gives waits for the firing, and says whether it was wholly stored before call `at`.
    """
    added: list[str] = []
    landed: list[bool] = []
    thread = threading.Thread(target=lambda: added.append(fire_in(world, account)), daemon=True)

    def before(number: int, op: str, key: str) -> None:
        if number == at and thread.ident is None:
            thread.start()
            thread.join(timeout=0.5)
            landed.append(not thread.is_alive())

    def fired() -> bool:
        thread.join(timeout=10)
        assert added == [""]
        return landed[0]

    world.store.before = before
    return fired


def _calls(by: str) -> list[tuple[str, str]]:
    world = world_of(by=by)
    world.send()
    return list(world.store.calls)


EVERY = _calls("close")
CREATED = [
    n for n, (op, key) in enumerate(EVERY, 1) if op == "create" and key.startswith(entry_prefix())
]
INTENT, VERDICT, SENDING, ACK = CREATED
VIEWS = [n for n, (op, key) in enumerate(EVERY, 1) if op == "list" and key == entry_prefix()]
ASKED_ON = max(n for n in VIEWS if n < VERDICT)
# The journal's reads hold a lock that a firing of this process needs, so one started at them
# lands at no one call. Calls 1 to 10 are the first read, with every entry it folds.
BUSY = {*range(1, EVERY.index(("head", KEY)) + 1), *VIEWS}


def test_6_a_close_and_a_decisions_order_make_the_same_calls_but_for_the_off_switch() -> None:
    """A close reads which switch-off stands, and a decision's order whether any does."""
    off = off_switch_key(ACCOUNT, CHAN)
    assert _calls("decision") == [("get", key) if key == off else (op, key) for op, key in EVERY]
    assert EVERY.count(("head", off)) == 2 and ("get", off) not in EVERY


@pytest.mark.parametrize(
    ("at", "mine"),
    [(n, mine) for n in range(1, len(EVERY) + 1) for mine in (False, True)[: 1 + (n not in BUSY)]],
)
def test_6_a_firing_wholly_stored_before_any_call_never_stops_a_close(at: int, mine: bool) -> None:
    world = world_of()
    account = world.account()
    fired = _firing_at(world, at, account if mine else None)
    # The verdict and the `sending` each take the number after the view they were made on, so
    # any entry between the two ends the leg, a firing or not. The next decision plans it again.
    if ASKED_ON < at <= SENDING:
        halted(world, "another writer took the number", lambda: world.send(account=account))
        assert fired()
        assert world.submits == 0 and world.state() is not OrderState.ACKNOWLEDGED
    else:
        sent(world, account=account)
        assert fired()
    assert standing(world).fired and stop_kinds(world) == ["stop_fired", "stop_stored"]


def test_6_the_same_firing_before_any_call_but_the_last_stops_a_decisions_order() -> None:
    last_read = max(n for n, (_, key) in enumerate(EVERY, 1) if key == KEY)
    for at in range(1, last_read + 1):
        world = world_of(by="decision")
        fired = _firing_at(world, at, None)
        halted(world, "loss stop|took the number")
        assert fired() and world.state() is not OrderState.ACKNOWLEDGED, at


def test_6_the_ask_fires_the_stop_for_a_close_and_keeps_the_gates_answer() -> None:
    world = world_of(*PAIRED, held=HELD, **_loses(STOP + CENT))
    asked = world.path().ask([o.client_order_id for o in world.orders])
    assert [one.verdict.approved for one in asked] == [True, True]
    assert stop_kinds(world) == ["stop_fired", "stop_stored"] and len(world.alarms.sent) == 1
    assert standing(world).standing.entry.reading.past
    # The next ask reads the firing, and says the same with no page.
    asked = world.path().ask([o.client_order_id for o in world.orders])
    assert [one.verdict.approved for one in asked] == [True, True]
    assert len(world.alarms.sent) == 1
    # A decision's order ends the ask.
    other = world_of(by="decision", **_loses(STOP + CENT))
    (one,) = other.path().ask([other.orders[0].client_order_id])
    assert one.verdict is None and "past its stop" in one.reason


# 7. What still holds a close, and what does not


def firing_blob(account: str = ACCOUNT) -> bytes:
    return encode(StopBlob("b" * 32, account, None, None, None, PAST, "a firing", None))


UNREAD = "its blob holds no firing this release reads: CodecError"
# What the store holds, and all a halt says of it, which quotes none of the bytes.
BYTES = {
    "empty": (b"", UNREAD),
    "no firing": (b"{}", UNREAD),
    "a field nobody named": (b'{"AKIAPLANTED": 1}', UNREAD),
    "other bytes": (b"\xff\x00", UNREAD),
    "another account's": (firing_blob("paper-2"), "its blob holds a firing of another account"),
}


@pytest.mark.parametrize("fires", [False, True], ids=["no firing", "a firing stands"])
@pytest.mark.parametrize("held", BYTES)
def test_7_a_stop_blob_that_holds_no_firing_of_the_account_holds_a_close(
    held: str, fires: bool
) -> None:
    before = world_of()
    if fires:
        assert fire_in(before) == ""
    data, says = BYTES[held]
    before.store.put(KEY, data)
    reason = held_on(before, Limit.STOP, f"loss stop unreadable: {says}. loss stop stands: entry ")
    # The settle journals a blob no entry names, so the reason says which entry a clear names.
    firing = standing(before).standing
    assert f"--fired {firing.seq} --reason <why>` clears it" in reason
    if not fires:
        assert firing.entry.reason == f"{KEY} {says.removeprefix('its blob ')}"
    # The same bytes, once the `sending` is journaled.
    late = world_of()
    if fires:
        assert fire_in(late) == ""
    late.store.after = _at_sending(late, lambda: late.store.put(KEY, data))
    halted(late, f"loss stop unreadable: {says}")
    ended(late, f"loss stop unreadable: {says}")


def _at_sending(world: World, land: Callable[[], object]) -> Callable[[int, str, str], None]:
    """Run `land` once the order's `sending` is journaled, before the last check reads anything."""

    def after(number: int, op: str, key: str) -> None:
        if op == "create" and world.every_kind()[-1] == "sending":
            world.store.after = lambda n, o, k: None
            land()

    return after


@pytest.mark.parametrize("fires", [False, True], ids=["no firing", "a firing stands"])
def test_7_a_stop_blob_that_cannot_be_read_holds_a_close(fires: bool) -> None:
    before, late = world_of(), world_of()
    if fires:
        assert fire_in(before) == "" and fire_in(late) == ""
    before.store.refuse(("get", KEY))
    reason = held_on(before, Limit.STOP, "loss stop unreadable: StoreUnavailable AccessDenied")
    # No clear ends a read the store refuses, so none is named.
    assert "stop clear" not in reason
    late.store.after = _at_sending(late, lambda: late.store.refuse(("get", KEY)))
    halted(late, "loss stop")
    ended(late, "AccessDenied")


def test_7_a_firing_whose_blob_the_store_refuses_holds_a_close_until_it_is_stored() -> None:
    world = world_of(*PAIRED, held=HELD)
    account = world.account()
    world.store.refuse(("create", KEY))
    assert "is held" in fire_in(world, account)
    halted(world, "is not wholly stored", lambda: world.send(account=account))
    # Another process reads the entry with no blob, and cannot store one either.
    halted(world, "is not wholly stored", lambda: world.send(2))
    # Once the store takes it, the next account to settle stores the blob and sends.
    other = world_of(*PAIRED, held=HELD)
    other.store.refuse(("create", KEY))
    account = other.account()
    fire_in(other, account)
    answered(other)
    account._shared.storage.retry_held()
    sent(other, account=account)
    sent(other, 2)
    assert stop_kinds(other) == ["stop_fired", "stop_stored"]


@pytest.mark.parametrize("by", ["close", "decision"])
def test_7_a_leg_whose_own_firing_is_not_wholly_stored_waits(by: str) -> None:
    for ask in (False, True):
        world = world_of(by=by, **_loses(STOP + CENT))
        world.store.refuse(("create", KEY))
        if ask:
            (one,) = world.path().ask([world.orders[0].client_order_id])
            reason = one.reason
            assert one.verdict is None
        else:
            reason = halted(world, "past its stop")
        assert "past its stop of 100" in reason and "was not stored, and is held" in reason
        pages = [page for page in world.alarms.sent if "past its stop of 100" in page]
        assert len(pages) == 1 and stop_kinds(world) == ["stop_fired"]


def test_7_a_firing_held_in_memory_as_the_last_check_reads_holds_a_close() -> None:
    world = world_of()
    account = world.account()
    made = StopFiredEntry("a" * 32, "d-1", "r-1", AT, PAST, "a loss read past its stop")
    latch = account._shared.latch
    world.store.after = _at_sending(world, lambda: latch._pending.append(made))
    halted(world, "loss stop stands: this process holds", lambda: world.send(account=account))
    ended(world, "this process holds a firing the journal has not taken")


def test_7_a_firing_held_as_the_gate_reads_the_loss_past_its_stop_holds_a_close() -> None:
    """The firing this process holds stands for the reading, so the leg adds no page of its own."""
    world = world_of(**_loses(STOP + CENT))
    account = world.account()
    made = StopFiredEntry("a" * 32, "d-1", "r-1", AT, PAST, "a loss read past its stop")

    def after(number: int, op: str, key: str) -> None:
        if op == "create" and world.every_kind()[-1] == "intent":
            world.store.after = lambda n, o, k: None
            account._shared.latch._pending.append(made)

    world.store.after = after
    halted(world, "loss stop stands: this process holds", lambda: world.send(account=account))
    ended(world, "this process holds a firing the journal has not taken")
    assert verdicts(world) == [] and world.alarms.sent == []
    assert account._shared.latch.held() == (made,)


def test_7_a_firing_held_after_the_last_read_holds_a_close() -> None:
    """The test under the lock is the last thing before the broker, so memory is read there too."""
    world = world_of()
    account = world.account()
    made = StopFiredEntry("a" * 32, "d-1", "r-1", AT, PAST, "a loss read past its stop")
    last_read = max(n for n, (op, _) in enumerate(EVERY, 1) if op == "list" and n < VIEWS[-1])

    def before(number: int, op: str, key: str) -> None:
        if number == last_read:
            account._shared.latch._pending.append(made)

    world.store.before = before
    halted(world, "is not sent: the loss stop fired", lambda: world.send(account=account))
    ended(world, "the loss stop fired, and the journal has not taken that firing")


def test_7_a_cleared_firings_blob_left_behind_holds_no_close() -> None:
    for by in ("close", "decision"):
        world = world_of(by=by)
        assert fire_in(world) == ""
        seq = standing(world).standing.seq
        world.record(StopClearedEntry(seq, "a person looked at the stop", BY))
        assert not standing(world).fired and KEY in world.store.blobs
        if by == "close":
            sent(world)
            assert verdicts(world)[-1].stop == FIRED
        else:
            held_on(world, Limit.STOP, "or it is a cleared firing's blob")
        # It lands again between the `sending` and the last check.
        late = world_of(by=by)
        late.store.after = _at_sending(late, lambda late=late: late.store.put(KEY, firing_blob()))
        if by == "close":
            sent(late)
        else:
            halted(late, "loss stop stands")


def test_7_a_cleared_firings_blob_left_behind_that_holds_no_firing_says_how_to_clear_it() -> None:
    for by in ("close", "decision"):
        world = world_of(by=by)
        # The firing's own blob was damaged before its `stop_stored` named it.
        world.store.put(KEY, b"{}")
        assert fire_in(world) == ""
        world.record(StopClearedEntry(standing(world).standing.seq, "a person looked", BY))
        assert not standing(world).fired and KEY in world.store.blobs
        reason = held_on(world, Limit.STOP, f"loss stop unreadable: {UNREAD}. loss stop stands: ")
        assert "or it is a cleared firing's blob" in reason
        assert "`ithildin stop clear --account" in reason


def test_7_a_leg_fires_beside_a_cleared_firings_blob_and_goes() -> None:
    world = world_of(**_loses(STOP + CENT))
    assert fire_in(world) == ""
    clear_entry = StopClearedEntry(standing(world).standing.seq, "a person looked", BY)
    world.record(clear_entry)
    assert not standing(world).fired and KEY in world.store.blobs
    sent(world)
    # The new firing is journaled and stops every other order. Its blob waits for the clear,
    # since the cleared firing's stands in its place.
    fired = standing(world).standing
    assert fired is not None and fired.stored is None
    assert len(world.alarms.sent) == 1


def test_7_a_leg_whose_check_meets_a_past_verdict_with_no_firing_fires_the_stop() -> None:
    """Another process journals its verdict before its firing, and may end between the two."""
    world = world_of(*PAIRED, held=HELD, **_loses(STOP + CENT))

    def after(number: int, op: str, key: str) -> None:
        if op == "create" and world.every_kind()[-1] == "intent":
            world.store.after = lambda n, o, k: None
            mine = next(r for r in reversed(world.entries()) if isinstance(r, IntentEntry))
            seq = world.record(replace(mine, order=world.orders[1]))
            made = past_verdict(world.orders[1].client_order_id)
            world.record(replace(made, book=seq, close_entry=mine.decision))
            assert standing(world).alone and standing(world).standing is None

    world.store.after = after
    sent(world)
    fired = standing(world).standing
    assert fired is not None and fired.stored is not None and len(fired.verdicts) == 2


# 8. One page and one firing


def test_8_two_legs_past_the_stop_send_one_page_and_journal_one_firing() -> None:
    world = world_of(*PAIRED, held=HELD, **_loses(STOP + CENT))
    names = [o.client_order_id for o in world.orders]
    world.path().ask(names)
    sent(world, 1)
    sent(world, 2)
    (page,) = world.alarms.sent
    assert "the day's loss of 100.0001 is past its stop of 100" in page
    assert stop_kinds(world) == ["stop_fired", "stop_stored"]
    assert [v.verdict.loss.past for v in verdicts(world)] == [True, True]
    assert [v.stop for v in verdicts(world)] == [FIRED, FIRED]


def test_8_a_clear_between_two_legs_makes_the_next_one_fire_and_page_again() -> None:
    world = world_of(*PAIRED, held=HELD, **_loses(STOP + CENT))
    sent(world, 1)
    clear(world)
    sent(world, 2)
    assert len(world.alarms.sent) == 2
    assert stop_kinds(world) == [
        *("stop_fired", "stop_stored", "stop_cleared"),
        *("stop_fired", "stop_stored"),
    ]


def test_8_a_clear_at_every_check_of_one_leg_ends_it() -> None:
    """A firing cleared each time it is journaled would have the leg checked for ever."""
    world = world_of(**_loses(STOP + CENT))

    def after(number: int, op: str, key: str) -> None:
        if op == "create" and world.every_kind()[-1] == "stop_stored":
            stop = standing(world)
            world.record(StopClearedEntry(stop.standing.seq, "a person looked at the stop", BY))
            world.store.delete_if_match(KEY, stop.standing.stored.etag)

    world.store.after = after
    reason = halted(world, "the loss stop fired [0-9]+ times while .* with a clear between each")
    assert "the day's loss is still past it" in reason
    assert len(world.alarms.sent) == stop_kinds(world).count("stop_fired") > 1


@pytest.mark.parametrize("ask", [False, True], ids=["send", "ask"])
def test_8_a_page_the_channel_refuses_is_sent_at_a_later_settle(ask: bool) -> None:
    world = world_of(**_loses(STOP + CENT))
    account = world.account()
    world.alarms.error = RuntimeError("the channel is down")
    if ask:
        (one,) = world.path(account).ask([world.orders[0].client_order_id])
        assert one.verdict.approved
    else:
        sent(world, account=account)
    tried = len(world.alarms.sent)
    assert tried >= 1
    world.alarms.error = None
    account.settle(world.report)
    assert len(world.alarms.sent) == tried + 1
    assert "is past its stop of 100" in world.alarms.sent[-1]
    account.settle(world.report)
    assert len(world.alarms.sent) == tried + 1


# 9. The legs of a pair under `max_net`


def test_9_the_path_reads_each_leg_of_a_pair_alone() -> None:
    def paired(cap: int) -> World:
        world = world_of(*PAIRED, held=HELD, constraints=(gates.constraints(max_net=d(cap)),))
        assert fire_in(world) == ""
        return world

    held_on(paired(5), Limit.MAX_NET)
    world = paired(6)
    sent(world)
    first = world.orders[0]
    assert world.send(2) is OrderState.REFUSED
    refused = verdicts(world)[-1].verdict
    assert (refused.limit, refused.value) == (Limit.MAX_NET, d(10))
    # The larger leg fills before the smaller is planned again, here in a second account.
    world = paired(6)
    sent(world)
    (broker_id,) = [r.broker_order_id for r in world.entries() if isinstance(r, AckEntry)]
    whole = fill("f-1", broker_id, -10, 1, client_order_id=first.client_order_id)
    world.record(FillEntry(whole, 2))
    sent(world, 2)


# 12. Every other control still stops a close under a fired stop


def _switched_on(world: World) -> None:
    """Journal the switch-on `ithildin strategy on` writes before it deletes `off.json`."""
    off = world.store.head(off_switch_key(ACCOUNT, CHAN))
    world.record(StrategyOnEntry(CHAN, off.etag, off.stored_at, "back on", BY))


# Each one that ends the leg and halts nothing, since it stops this strategy alone.
ENDS_THE_LEG = {"strategy halt", "later switch-off", "off switch deleted", "switch-on journaled"}
CONTROLS: dict[str, tuple[Callable[[World], object], str]] = {
    "kill switch": (lambda w: w.store.put(kill_switch_key(ACCOUNT), b"{}"), "kill switch stands"),
    "account halt": (
        lambda w: w.store.put(account_halts_prefix(ACCOUNT) + "execution-cancel-1-1.json", b"{}"),
        "account halt stands",
    ),
    "run halt": (lambda w: w.store.put(run_halt_key(DEPLOYMENT, RUN), b"{}"), "run halt stands"),
    "strategy halt": (
        lambda w: w.store.put(strategy_halts_prefix(ACCOUNT, CHAN) + "a-b-1-1.json", b"{}"),
        "strategy halt stands",
    ),
    "lost lease": (
        lambda w: w.store.put(account_lease_key(ACCOUNT), encode(free_lease(9, False))),
        "lease",
    ),
    # Each of these ends the close itself, at the check the path makes just before the call.
    "later switch-off": (lambda w: switch_off(w.store, CHAN, ACCOUNT, "for good"), "switch"),
    "off switch deleted": (lambda w: w.store.drop(off_switch_key(ACCOUNT, CHAN)), "switch"),
    "switch-on journaled": (_switched_on, "the journal ended the close"),
    "off switch unreadable": (
        lambda w: w.store.refuse(("head", off_switch_key(ACCOUNT, CHAN))),
        "off",
    ),
    "changed caps": (
        lambda w: w.rewrite_caps(max_gross=d(1)),
        "the hard caps' limits changed since",
    ),
}


@pytest.mark.parametrize("control", CONTROLS)
def test_12_a_control_set_after_the_sending_stops_a_close_under_a_fired_stop(control: str) -> None:
    land, said = CONTROLS[control]
    world = world_of()
    assert fire_in(world) == ""
    world.store.after = _at_sending(world, lambda: land(world))
    if control in ENDS_THE_LEG:
        assert world.send() is OrderState.ABANDONED
    else:
        halted(world, said)
    ended(world, said)
    assert "sending" in world.kinds()


# 13. The replay


def test_13_a_standing_firing_explains_a_decisions_order_and_no_leg_of_a_close() -> None:
    mine = order(3, 1, strategy=OTHER)
    replayed = [close(*PAIRED, fill=9, at=AT), decision(mine, at=AT)]
    found = _plan_differs(_plans([], replayed, AT), (), ())
    assert {o for one in found for o in one.orders} == {o.client_order_id for o in (*PAIRED, mine)}
    stop = _Shadow(
        ((JournalEntry(1, 1, AT, {}, ""), StopFiredEntry("s", None, None, None, None, "a loss")),)
    )
    (explains,) = _explaining(stop, AT, gates.CLOSE, "execution/send", {}, (OTHER,), ())
    assert explains.said == "the loss stop fired at entry 1"
    for one in found:
        assert explains.explains(one) is (one.orders == {mine.client_order_id}) is not one.close
    # Both sides planned each order, and shadow stopped before its gate judged any.
    passed = [GateAnswer(o.client_order_id, True, "") for o in (*PAIRED, mine)]
    unjudged = _plan_differs(_plans(replayed, replayed, AT), (), passed)
    assert len(unjudged) == 3 and all(one.unjudged for one in unjudged)
    for one in unjudged:
        assert explains.explains(one) is (one.orders == {mine.client_order_id}) is not one.close
    # The page's reason says which are in a close, since a person takes another step for one.
    for one in (*found, *unjudged):
        assert one.said.endswith(", in a close after a broker's trade") is one.close
