"""#211: a market order for the day that the broker never took is given up the next morning.

An order in doubt is one whose request got no answer. A broker can queue a day
order that arrives after the close, so settle gives one up as `Lost` only once a
whole order list asked for past midnight in New York omits it. Each order here
goes through the real order path to the simulated broker, which loses its
request or its answer. Every figure is made up.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from ithildinruntime.adapters.ntfy import page_of
from ithildinruntime.core import (
    RECOVER_STAGE,
    SWITCH_STAGE,
    VALUATION_OUTPUT,
    BlobRef,
    BrokerState,
    BrokerUnavailable,
    FoundOrder,
    Halt,
    OrderLookup,
    OrdersRead,
    OrderState,
    OrderType,
    Outage,
    Outcome,
    Overdue,
    ReceivedPage,
    TimeInForce,
    Valuation,
    encode,
    kill_switch_key,
    sha256_of,
)
from ithildinruntime.execution.alarms import GIVEN_UP
from ithildinruntime.execution.brokers.faults import (
    CancelFault,
    Faults,
    ForeignOrder,
    OrderFault,
)
from ithildinruntime.execution.brokers.simulated import SimulatedBroker
from ithildinruntime.execution.lease import Holder
from ithildinruntime.execution.order_path import OrderPath, StillInDoubt, TimeRanOut
from ithildinruntime.execution.outside import fill_entry, order_entry
from ithildinruntime.execution.switch import KillSwitch
from ithildinruntime.journal import InDoubtEntry, UnmatchedFillEntry, UnmatchedOrderEntry
from tests.support import gates
from tests.support.gates import d as D
from tests.support.journals import fill, foreign
from tests.support.recover_world import RecoverWorld
from tests.support.send_world import SendWorld
from tests.support.sim_world import ACCOUNT, CASH, DEPLOYMENT, FULL, GLD, USO, after, close_of
from tests.support.watched_broker import watch_cancels, watch_submits
from tests.test_order_lease import NOW, _taken_over, _two
from tests.test_order_lease import _row as lease_row
from tests.test_recover import DAYS, doctored
from tests.test_settle import EARLY, _name, sent, states
from tests.test_settle import _row as broker_row
from tests.test_shown import _takeover

D2 = close_of(DAYS[2])
ARN = "arn:aws:sts::000000000000:assumed-role/made-up/i-1"
NOTHING = FoundOrder(Outcome.NOT_FOUND, (), True, b"[]")
# Midnight in New York at the end of Tuesday 2026-11-03, by hand: 05:00 UTC in winter time.
BOUND = datetime(2026, 11, 4, 5, 0, tzinfo=UTC)
FIRST = _name(EARLY, 1)


def lost_request(**changes: object) -> tuple[RecoverWorld, str]:
    """A day order whose request the simulator lost, and the next session's decision ready."""
    world, (name,) = sent(Faults(orders={FIRST: OrderFault.LOSE_REQUEST}), day=True, **changes)
    assert states(world, name) == [OrderState.IN_DOUBT]
    return world, name


def kept(world: object, stage: str = "recover") -> Callable[[OrderLookup], BlobRef]:
    """Keep each lookup of one caller in the store, as a stage's keeper does."""
    made: list[str] = []

    def keep(found: OrderLookup) -> BlobRef:
        made.append(f"runs/{DEPLOYMENT}/given-up-{stage}-{len(made) + 1}.json")
        data = encode(found)
        world.store.put(made[-1], data)
        return BlobRef(made[-1], sha256_of(data))

    return keep


def pages(world: object, name: str) -> list[str]:
    """The text of each page about an order given up."""
    return [
        page_of("paper", "execution", alarm).body
        for alarm in world.alarms.alarms
        if alarm.cause.startswith(f"{GIVEN_UP.cause}:{name}")
    ]


# When


@pytest.mark.parametrize(
    ("asked", "state"),
    [
        (BOUND - timedelta(seconds=1), OrderState.IN_DOUBT),
        (BOUND, OrderState.LOST),
    ],
    ids=["a second before midnight", "at midnight"],
)
def test_a_day_order_is_given_up_from_midnight_in_new_york(asked, state) -> None:
    world, name = lost_request(then=BOUND - timedelta(seconds=1))
    world.clock.at = asked
    result = world.attempt()
    assert states(world, name) == [state]
    if state is OrderState.IN_DOUBT:
        assert result.halt is not None
        assert "may still arrive until 2026-11-04T05:00:00+00:00" in result.halt.reason
        assert pages(world, name) == []


def test_the_bound_is_judged_at_the_time_the_list_was_asked_for() -> None:
    """A list asked for before midnight says nothing of an order that landed at midnight."""
    world, name = lost_request(then=BOUND - timedelta(seconds=1))

    def find_order(*asked: object) -> FoundOrder:
        world.clock.at = BOUND + timedelta(seconds=1)
        return NOTHING

    broker = doctored(world, find_order=find_order)(world.at)
    with pytest.raises(StillInDoubt, match="may still arrive until 2026-11-04T05:00:00"):
        world.path(broker).settle(name, kept(world), RECOVER_STAGE, world.at)
    assert states(world, name) == [OrderState.IN_DOUBT]


# What the owner is told, by whichever caller gave the order up


def test_the_page_says_what_to_look_for_and_names_no_order() -> None:
    world, name = lost_request()
    assert world.attempt().halt is None
    assert states(world, name) == [OrderState.LOST]
    (page,) = pages(world, name)
    assert page.startswith("paper execution: An order in doubt given up as `Lost`")
    assert (
        "Then look at the broker's own site for an order or a fill the platform does not count"
        in (page)
    )
    assert "Where the site shows one, clear nothing and tell the owner" in page
    assert "Where it shows none, clear each hold whose reason says a run ended uncleanly" in page
    assert "Any other halt has a page of its own" in page
    # The reason names the order and its time, so it comes before the look at the site.
    assert page.index("Read its reason now") < page.index("look at the broker's own site")
    assert "Run first: ithildin halt explain" in page
    assert name not in page and "GLD" not in page
    # The alarm's reason, in execution's journal, is what names the order.
    (alarm,) = [a for a in world.alarms.alarms if a.cause.startswith(GIVEN_UP.cause)]
    assert f"the order {name} is lost: " in alarm.reason
    assert alarm.reason.endswith(
        f"Its `sending` was stored at {world.view().orders[name].sent_at.isoformat()}. "
        "Whether it was sent is unproved"
    )


@pytest.mark.parametrize("landed", [True, False], ids=["landed", "did not land"])
def test_a_store_that_stops_answering_at_the_lost_entry_still_pages_the_order(landed) -> None:
    """The entry may stand, and then no later settle gives the order up again."""
    world, name = lost_request()
    real = world.store.create

    def create(key: str, data: bytes, sha256: str) -> str:
        if key.startswith("journal/") and b'"lost"' in data:
            if landed:
                real(key, data, sha256)
            world.store.refuse(("*", "journal/"))
        return real(key, data, sha256)

    world.store.create = create
    # A channel that refuses the page as well hides neither the outage nor the order.
    world.alarms.error = OSError("the channel refused it")
    with pytest.raises(Outage, match=f"the lost of {name} was not stored in the journal"):
        world.path().settle(name, kept(world), RECOVER_STAGE, world.at)
    world.store.before = lambda n, op, key: None
    assert states(world, name) == [OrderState.LOST if landed else OrderState.IN_DOUBT]
    (alarm,) = [a for a in world.alarms.alarms if a.cause.startswith(GIVEN_UP.cause)]
    assert len(pages(world, name)) == 1
    assert f"the lost of {name} was not stored in the journal, so the order may be lost" in (
        alarm.reason
    )
    assert world.view().orders[name].sent_at.isoformat() in alarm.reason


def test_a_second_caller_pages_nothing() -> None:
    world, name = lost_request()
    path = world.path()
    first = path.settle(name, kept(world, "one"), RECOVER_STAGE, world.at)
    again = path.settle(name, kept(world, "two"), SWITCH_STAGE, world.at)
    assert (first.state, again.state) == (OrderState.LOST, OrderState.LOST)
    assert "is lost" in first.said and again.said == ""
    assert world.kinds().count("lost") == 1 and len(pages(world, name)) == 1


@pytest.mark.parametrize("winner", ["gives it up", "acknowledges it"])
def test_two_instances_that_give_one_order_up_store_one_lost_and_page_once(winner: str) -> None:
    """The second one's `lost` finds its number taken, and its new view shows the order settled."""
    fault = OrderFault.LOSE_REQUEST if winner == "gives it up" else OrderFault.LOSE_ANSWER
    world, (name,) = sent(Faults(orders={FIRST: fault}), day=True)
    one = world.path(doctored(world, find_order=lambda *asked: NOTHING)(world.at))
    raced: list[OrderState] = []

    def before(number: int, op: str, key: str) -> None:
        # The first one's lookup is journaled by then, so its next entry is the `lost`.
        named = [e.ref.key for e in world.view().reads.values()]
        if op == "create" and key.startswith("journal/") and "given-up-one" in named[-1]:
            world.store.before = lambda n, op, key: None
            world.restart()
            other = world.path()
            raced.append(other.settle(name, kept(world, "two"), RECOVER_STAGE, world.at).state)

    world.store.before = before
    settled = one.settle(name, kept(world, "one"), RECOVER_STAGE, world.at)
    lost = winner == "gives it up"
    assert raced == [OrderState.LOST if lost else OrderState.ACKNOWLEDGED]
    assert (settled.state, settled.said) == (raced[0], "")
    assert world.kinds().count("lost") == len(pages(world, name)) == (1 if lost else 0)


# What still settles nothing, or settles it another way


def test_a_list_that_shows_yesterdays_order_working_acknowledges_it() -> None:
    """A broker that queued it for the next open. The broker is scripted, since the simulator
    drops such an order."""
    world, (name,) = sent(Faults(orders={FIRST: OrderFault.LOSE_ANSWER}), day=True)
    row = replace(broker_row(world, name), state=BrokerState.WORKING, filled=D(0))
    broker = doctored(
        world,
        find_order=lambda *asked: FoundOrder(Outcome.ACCEPTED, (row,), True, b"[]"),
        lookup=lambda asked: replace(real, order=row),
    )
    real = world.broker().lookup(row.broker_order_id)
    settled = world.path(broker(world.at)).settle(name, kept(world), RECOVER_STAGE, world.at)
    assert settled.state is OrderState.ACKNOWLEDGED
    assert "lost" not in world.kinds() and pages(world, name) == []


def test_a_fill_that_turns_up_after_a_day_order_is_given_up_halts_and_pulls_the_switch(
    monkeypatch,
) -> None:
    world, (name,) = sent(
        Faults(orders={FIRST: OrderFault.LOSE_ANSWER}), day=True, caller=lambda: ARN
    )
    submits: list[object] = []
    watch_submits(monkeypatch, after=submits.append)
    result = world.attempt(world.stage(brokers=doctored(world, find_order=lambda *a: NOTHING)))
    assert states(world, name) == [OrderState.LOST]
    assert result.halt is not None
    assert "which no order was acknowledged under" in result.halt.reason
    assert "unmatched_fill" in world.kinds(world.before)
    assert kill_switch_key(ACCOUNT) in world.store.blobs
    assert submits == []


@pytest.mark.parametrize("late_order", [False, True], ids=["", "a takeover named it late"])
def test_an_order_that_turns_up_open_after_it_was_given_up_halts_and_pulls_the_switch(
    late_order: bool, monkeypatch
) -> None:
    world, name = lost_request(caller=lambda: ARN)
    if late_order:
        _takeover(world, name, OrdersRead((), (ReceivedPage(b"[]", EARLY),), True), (name,))
    submits: list[object] = []
    watch_submits(monkeypatch, after=submits.append)
    late = foreign("b-late", 1, instrument=GLD, client_order_id=name, submitted_at=EARLY)
    listed = world.broker().open_orders()
    brokers = doctored(world, open_orders=lambda: replace(listed, orders=(late,)))
    result = world.attempt(world.stage(brokers=brokers))
    assert states(world, name) == [OrderState.LOST]
    assert (
        result.halt is not None and "the broker lists its order b-late open" in result.halt.reason
    )
    assert "unmatched_order" in world.kinds(world.before)
    assert kill_switch_key(ACCOUNT) in world.store.blobs
    assert submits == []


def test_a_day_order_a_takeover_named_late_is_given_up_and_never_sent_again() -> None:
    world = _two()
    late, _ = _taken_over(world)
    world.record(InDoubtEntry(late, "its send stage ended", None, False, NOW))
    world.clock.at = NOW + timedelta(days=1)
    world.broker.reads["find_order"] = lambda: NOTHING
    calls = list(world.broker.calls)
    settled = world.path().settle(late, kept(world), RECOVER_STAGE, NOW)
    assert settled.state is OrderState.LOST
    assert "submit" not in world.broker.calls[len(calls) :]
    # What turns up of it later is another's, and an unmatched entry holds the account.
    view = world.reader().view()
    row = lease_row(world.orders[0])
    assert isinstance(order_entry(view, row, 2), UnmatchedOrderEntry)
    made = fill("f-late", row.broker_order_id, 2, 1, GLD, client_order_id=late)
    assert isinstance(fill_entry(view, made, 2), UnmatchedFillEntry)


# The kill switch's pass


# A third session, so an order of the day after the lost one can rest while the switch is pulled.
SESSIONS = [FULL, after(FULL), after(FULL, 2)]
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(SESSIONS)}, USO: {day: 20 for day in SESSIONS}}
SENT_AT = close_of(SESSIONS[1]) - timedelta(minutes=20)
NEXT = close_of(SESSIONS[2]) - timedelta(minutes=20)
LOST, BESIDE, RESTING = _name(SENT_AT, 1), _name(SENT_AT, 2), _name(NEXT, 1)


def overnight(
    resting: bool = False, cancels: CancelFault | None = None, beside: OrderFault | None = None
) -> SendWorld:
    """A day order whose request was lost yesterday, with the switch pulled today.

    With `resting`, an order of today's decision rests at the broker, whose cancel meets
    `cancels`. With `beside`, a second order of yesterday's decision met that fault.
    """
    faults = Faults(orders={LOST: OrderFault.LOSE_REQUEST})
    if beside is not None:
        faults = Faults(orders={LOST: OrderFault.LOSE_REQUEST, BESIDE: beside})
    if cancels is not None:
        faults = replace(faults, cancels={RESTING: cancels})
    made = SendWorld(CLOSES, faults=faults)
    planned = [(3, GLD)] if beside is None else [(3, GLD), (2, USO)]
    days = [
        replace(order, type=OrderType.MARKET, time_in_force=TimeInForce.DAY)
        for order in made.orders(SENT_AT, planned)
    ]
    made.decide(SENT_AT, days)
    for day in days:
        made.send(day)
    made.prepare(NEXT)
    # Recover's valuation by hand, since recover itself would give the order up.
    held = gates.valuation(CASH, session=SESSIONS[1], replayed_through=1)
    made._file(NEXT, RECOVER_STAGE, VALUATION_OUTPUT, Valuation, held)
    if resting:
        (order,) = made.plan(made.orders(NEXT, [(-5, USO)]))
        assert made.send(order) is OrderState.ACKNOWLEDGED
    assert made.states()[LOST] == "InDoubt"
    made.alarms.alarms.clear()
    made.store.put(kill_switch_key(ACCOUNT), b'{"pulled": "drill"}')
    return made


def switch(made: SendWorld, brokers=None) -> KillSwitch:
    return KillSwitch(
        made.account,
        brokers or (lambda at: made.broker()),
        made.store,  # type: ignore[arg-type]
        made.storage(),
        made.clock,  # type: ignore[arg-type]
        decisions=(NEXT,),
        deployment=DEPLOYMENT,
        run=made.run,
        release=made.release,
        config_hashes=dict(made.hashes),
        closed=False,
    )


def test_the_kill_switchs_pass_gives_a_day_order_up_pages_once_and_is_done() -> None:
    made = overnight()
    stage = switch(made)
    assert stage(lambda: None) is True
    assert made.states()[LOST] == "Lost"
    (page,) = pages(made, LOST)
    assert "An order in doubt given up as `Lost`" in page
    # The next pass finds it given up.
    assert stage(lambda: None) is True
    assert len(pages(made, LOST)) == 1


def test_the_pass_cancels_what_rests_before_it_reads_back_what_the_broker_showed(
    monkeypatch,
) -> None:
    """Reading back every stored read since the order's `sending` can take minutes."""
    made = overnight(resting=True)
    steps: list[str] = []
    watch_cancels(monkeypatch, before=lambda broker: steps.append("cancel"))
    real = OrderPath._unshown

    def unshown(self, *asked) -> None:
        steps.append("read back")
        real(self, *asked)

    monkeypatch.setattr(OrderPath, "_unshown", unshown)
    assert switch(made)(lambda: None) is True
    assert steps == ["cancel", "read back"]
    assert made.states() == {LOST: "Lost", RESTING: "Cancelled"}


def test_the_pass_reads_nothing_back_while_a_cancel_is_unsettled(monkeypatch) -> None:
    made = overnight(resting=True, cancels=CancelFault.LOSE_REQUEST)
    read_back: list[object] = []
    monkeypatch.setattr(OrderPath, "_unshown", lambda self, *asked: read_back.append(asked))
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    assert RESTING in halted.value.reason
    # The order in doubt is named too, so holding it back is never silent.
    assert f"the order {LOST} is in no row of the broker's whole order list" in halted.value.reason
    assert "A later pass judges whether to give it up" in halted.value.reason
    assert read_back == [] and made.states()[LOST] == "InDoubt"
    assert pages(made, LOST) == []


def test_the_pass_gives_nothing_up_while_a_cancel_by_the_brokers_id_is_pending(
    monkeypatch,
) -> None:
    """The broker lists nothing any more, and nothing yet says the cancel settled."""
    made = overnight()
    made.faults = replace(
        made.faults,
        events={made.log.calls + 1: ForeignOrder(USO, D(3))},
        cancels={"": CancelFault.LOSE_REQUEST},
    )
    with pytest.raises(Halt):
        switch(made)(lambda: None)
    assert len(made.view().pending_rows) == 1
    read_back: list[object] = []
    monkeypatch.setattr(OrderPath, "_unshown", lambda self, *asked: read_back.append(asked))

    def lookup(self, broker_order_id):
        raise BrokerUnavailable("lookup", TimeoutError)

    monkeypatch.setattr(SimulatedBroker, "lookup", lookup)
    nothing = OrdersRead((), (ReceivedPage(b"[]", made.clock.now()),), True)
    with pytest.raises(Halt) as halted:
        switch(made, doctored(made, open_orders=lambda: nothing))(lambda: None)
    assert "is unsettled though the broker no longer lists it" in halted.value.reason
    assert f"the order {LOST} is in no row" in halted.value.reason
    assert read_back == [] and made.states()[LOST] == "InDoubt"
    assert "switch_done" not in made.kinds()


@pytest.mark.parametrize("raises", [False, True], ids=["a stored read shows it", "it raises"])
def test_the_pass_names_an_order_it_cannot_give_up(raises: bool, monkeypatch) -> None:
    made = overnight()

    def unshown(self, *asked) -> None:
        raise ValueError if raises else StillInDoubt("the stored read runs/shown.json shows it")

    monkeypatch.setattr(OrderPath, "_unshown", unshown)
    said = f"the lookup of {LOST} raised ValueError" if raises else "runs/shown.json shows it"
    with pytest.raises(Halt, match=said):
        switch(made)(lambda: None)
    assert made.states()[LOST] == "InDoubt" and "switch_done" not in made.kinds()


def test_a_pass_with_no_order_in_doubt_starts_no_giving_up(monkeypatch) -> None:
    """A done pass reads the journal no more than it did before an order could be given up."""
    made = overnight()
    stage = switch(made)
    assert stage(lambda: None) is True
    given: list[object] = []
    monkeypatch.setattr(KillSwitch, "_give_up", lambda self, *asked: given.append(asked))
    assert stage(lambda: None) is True
    assert given == []


def test_one_pass_gives_up_every_order_that_ran_out() -> None:
    made = overnight(beside=OrderFault.LOSE_REQUEST)
    assert switch(made)(lambda: None) is True
    assert made.states() == {LOST: "Lost", BESIDE: "Lost"}
    assert len(pages(made, LOST)) == len(pages(made, BESIDE)) == 1


def test_an_order_another_instance_finds_meanwhile_is_cancelled_before_a_read_back(
    monkeypatch,
) -> None:
    """Two orders ran out, and another instance's list shows one once this pass's omitted it."""
    made = overnight(beside=OrderFault.LOSE_ANSWER)
    real = OrderPath.settle

    def settle(self, name, *asked, **how):
        try:
            return real(self, name, *asked, **how)
        finally:
            if name == BESIDE and made.states()[BESIDE] == "InDoubt":
                real(made.path(), BESIDE, kept(made), RECOVER_STAGE, NEXT)

    read_back: list[object] = []
    monkeypatch.setattr(OrderPath, "_unshown", lambda self, *asked: read_back.append(asked))
    monkeypatch.setattr(OrderPath, "settle", settle)
    # The order it finds is sent its cancel, which the broker leaves pending.
    with pytest.raises(Overdue) as late:
        switch(made, doctored(made, find_order=lambda *asked: NOTHING))(lambda: None)
    assert f"the order {LOST} is in no row" in f"{late.value.fault}"
    assert read_back == []
    assert made.states() == {LOST: "InDoubt", BESIDE: "CancelSent"}


def test_the_pass_is_done_where_another_instance_gives_the_order_up_meanwhile(monkeypatch) -> None:
    made = overnight()
    real = OrderPath.settle

    def settle(self, name, *asked, **how):
        try:
            return real(self, name, *asked, **how)
        finally:
            if how.get("give_up") is False:
                real(made.path(), name, kept(made), RECOVER_STAGE, NEXT)

    monkeypatch.setattr(OrderPath, "settle", settle)
    assert switch(made)(lambda: None) is True
    assert made.states()[LOST] == "Lost" and len(pages(made, LOST)) == 1


def test_a_pass_is_not_done_where_a_cancel_went_pending_while_it_gave_an_order_up(
    monkeypatch,
) -> None:
    """A second instance's pass finds a row meanwhile, and its cancel gets no answer."""
    made = overnight()
    real = KillSwitch._give_up

    def meanwhile(self, *args):
        monkeypatch.setattr(KillSwitch, "_give_up", real)
        made.faults = replace(
            made.faults,
            events={made.log.calls + 1: ForeignOrder(USO, D(3))},
            cancels={"": CancelFault.LOSE_REQUEST},
        )
        with pytest.raises(Halt):
            switch(made)(lambda: None)
        return real(self, *args)

    monkeypatch.setattr(KillSwitch, "_give_up", meanwhile)
    done = switch(made)(lambda: None)
    view = made.view()
    assert view.orders[LOST].state is OrderState.LOST and len(view.pending_rows) == 1
    assert not done and not view.switched


def test_a_pass_that_waits_on_a_held_lease_names_the_order_it_holds_back() -> None:
    made = overnight(resting=True)
    shared = made.account._held()
    other = Holder("f" * 32 + "-other")
    shared.lease.take(other, shared.patience.tries(lambda: None), True, lambda: Halt("x"))
    with pytest.raises(Overdue) as waits:
        switch(made)(lambda: None)
    assert waits.value.waiting is not None and waits.value.late == ()
    assert f"the order {LOST} is in no row" in f"{waits.value.fault}"


@pytest.mark.parametrize("read", ["fails", "comes short"])
def test_the_pass_gives_nothing_up_beside_a_read_that_did_not_come_whole(read: str) -> None:
    """Its lookup of the order is whole, and what rests at the broker is unknown."""
    made = overnight()

    def open_orders() -> OrdersRead:
        if read == "fails":
            raise BrokerUnavailable("open_orders", TimeoutError)
        return OrdersRead((), (ReceivedPage(b"[]", made.clock.now()),), False)

    with pytest.raises(Halt, match="could not be read|did not come whole"):
        switch(made, doctored(made, open_orders=open_orders))(lambda: None)
    assert made.states()[LOST] == "InDoubt" and pages(made, LOST) == []


def test_an_order_of_today_still_in_doubt_keeps_the_pass_from_reading_back(monkeypatch) -> None:
    """The broker may hold today's order, so the next pass's cancel of it must not wait."""
    made = overnight()
    made.store.drop(kill_switch_key(ACCOUNT))
    made.faults = Faults(orders={RESTING: OrderFault.LOSE_REQUEST})
    made.restart()
    (order,) = made.orders(NEXT, [(-5, USO)])
    made.plan([order])
    made.send(order)
    made.store.put(kill_switch_key(ACCOUNT), b'{"pulled": "drill"}')
    read_back: list[object] = []
    monkeypatch.setattr(OrderPath, "_unshown", lambda self, *asked: read_back.append(asked))
    with pytest.raises(Halt, match="may still arrive"):
        switch(made)(lambda: None)
    assert read_back == []
    assert made.states() == {LOST: "InDoubt", RESTING: "InDoubt"}


def test_settle_told_to_give_nothing_up_says_the_orders_time_ran_out() -> None:
    world, name = lost_request()
    with pytest.raises(TimeRanOut) as ran_out:
        world.path().settle(name, kept(world), SWITCH_STAGE, world.at, give_up=False)
    assert isinstance(ran_out.value, StillInDoubt)
    assert f"the order {name} is in no row of the broker's whole order list" in (
        ran_out.value.reason
    )
    assert states(world, name) == [OrderState.IN_DOUBT] and pages(world, name) == []


# After it


def test_the_next_decision_sends_once_the_lost_order_is_given_up() -> None:
    world, name = lost_request()
    assert world.recover().halt is None
    assert states(world, name) == [OrderState.LOST]
    (order,) = world.plan(world.orders(D2, [(10, GLD)]))
    assert world.send(order) is OrderState.ACKNOWLEDGED
    assert world.view().orders[order.client_order_id].state is OrderState.ACKNOWLEDGED
