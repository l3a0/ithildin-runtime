"""#882: an order the broker once showed is never given up as lost, whichever read showed it.

A lookup, recover's sync, the kill switch's pass and a lease takeover each read
the broker, and each stores what came. A row of an order in doubt in any of them
shows the broker had it, so a later whole list that omits it settles nothing.
Every figure is made up.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

import pytest

from ithildinruntime.core import (
    UNJUDGED_STAGE,
    AccountRead,
    Ack,
    BlobRef,
    BrokerState,
    FillsRead,
    FoundOrder,
    Halt,
    OrderLookup,
    OrdersRead,
    OrderState,
    Outcome,
    Overdue,
    ReceivedPage,
    encode,
    kill_switch_key,
    lookup_key,
    sha256_of,
    takeover_key,
)
from ithildinruntime.execution.brokers.faults import Faults, OrderFault
from ithildinruntime.execution.lease import Holder, TakeoverRead
from ithildinruntime.execution.order_path import StillInDoubt
from ithildinruntime.execution.recover import fills_since
from ithildinruntime.execution.shown import shows
from ithildinruntime.execution.sync import checked_read
from ithildinruntime.journal import (
    InDoubtEntry,
    Journal,
    ReadEntry,
    TakeoverEntry,
    doubted_reads,
    lost_from,
)
from tests.support.gates import d as D
from tests.support.recover_world import RecoverWorld
from tests.support.send_world import SendWorld
from tests.support.sim_world import ACCOUNT, DEPLOYMENT, GLD, USO, close_of
from tests.test_kill_switch import CLOSES, DECIDED, FIRST, PAIR, switch
from tests.test_order_lease import NOW, _held, _plant, _row, _sent_by_another, _two
from tests.test_recover import DAYS, doctored
from tests.test_settle import _name, sent, states
from tests.test_settle import _row as broker_row

D1, D2 = close_of(DAYS[1]), close_of(DAYS[2])
NOTHING = FoundOrder(Outcome.NOT_FOUND, (), True, b"[]")
SHOWN = "and the stored read {} shows it, so the broker had it and it stays in doubt"


def omitting(world: RecoverWorld, found: FoundOrder = NOTHING):
    """Recover once more, on a broker whose whole order list omits the order."""
    return world.attempt(world.stage(brokers=doctored(world, find_order=lambda *asked: found)))


def in_doubt(fault: OrderFault = OrderFault.LOSE_ANSWER) -> tuple[RecoverWorld, str]:
    world, (name,) = sent(Faults(orders={_name(D1, 1): fault}))
    assert states(world, name) == [OrderState.IN_DOUBT]
    return world, name


def lookup(world: RecoverWorld, n: int) -> str:
    return lookup_key(DEPLOYMENT, world.run, world.at, "execution/recover", n)


def stays(world: RecoverWorld, name: str, key: str) -> None:
    """The order is in doubt still, and the halt names the stored read that shows it."""
    result = omitting(world)
    assert states(world, name) == [OrderState.IN_DOUBT]
    assert result.halt is not None and SHOWN.format(key) in result.halt.reason, result.halt


# The order's own lookups, whose list found a row


def _fails(broker_order_id: str) -> Ack:
    raise TimeoutError


def _rejected(ack: Ack, filled: int) -> Ack:
    return replace(ack, order=replace(ack.order, state=BrokerState.REJECTED, filled=D(filled)))


OWN: dict[str, tuple[Callable, Callable, str]] = {
    "the lookup fails": (lambda row: row, lambda ack: None, "failed: the broker's lookup"),
    "the lookup shows it rejected with a fill": (
        lambda row: row,
        lambda ack: _rejected(ack, 10),
        "shows it rejected with 10 filled",
    ),
    "the lookup answers otherwise": (
        lambda row: row,
        lambda ack: replace(ack, outcome=Outcome.UNKNOWN),
        "answers unknown",
    ),
    "the lookup shows it rejected beside a filled row": (
        lambda row: replace(row, filled=D(10)),
        lambda ack: _rejected(ack, 0),
        "with 10 filled",
    ),
    "the row's id is one the journal refuses": (
        lambda row: replace(row, broker_order_id="a b", qty=D(11)),
        lambda ack: ack,
        "a row's broker id is one the journal refuses",
    ),
    "the copy names no order": (
        lambda row: row,
        lambda ack: replace(ack, order=replace(ack.order, client_order_id=None)),
        "differs in client_order_id",
    ),
}


@pytest.mark.parametrize("path", OWN)
def test_a_row_the_orders_own_lookup_found_keeps_it_in_doubt(path: str) -> None:
    world, name = in_doubt()
    of_row, of_ack, said = OWN[path]
    row = of_row(broker_row(world, name))
    ack = of_ack(world.broker().lookup("sim-o-1"))
    found = FoundOrder(Outcome.ACCEPTED, (row,), True, b"[]")
    reads = {"find_order": lambda *a: found, "lookup": _fails if ack is None else lambda b: ack}
    first = world.attempt(world.stage(brokers=doctored(world, **reads)))
    assert first.halt is not None and said in first.halt.reason, first.halt
    assert world.view().listed_by(name) is None
    stays(world, name, lookup(world, 1))


def _stored(world, key: str, data: bytes) -> BlobRef:
    world.store.put(key, data)
    return BlobRef(key, sha256_of(data))


def _takeover(world: RecoverWorld, name: str, orders: OrdersRead, late: tuple[str, ...]) -> str:
    """Journal another handler's takeover, on the broker's list `orders`."""
    since = world.view().orders[name].sent_at
    read = TakeoverRead(1, ACCOUNT, "h", None, 9, since, since, orders)
    ref = _stored(world, takeover_key(DEPLOYMENT, world.run, since), encode(read))
    world._record(TakeoverEntry('"t"', 9, None, None, since, ref, late))
    return ref.key


def test_a_row_whose_ack_the_fold_refuses_keeps_the_order_in_doubt() -> None:
    """A takeover's list omitted the order, so its `ack` is refused once a lookup finds it."""
    world, name = in_doubt()
    _takeover(world, name, OrdersRead((), (ReceivedPage(b"[]", D1),), True), (name,))
    first = world.attempt()
    assert first.halt is not None and "a late order under an older lease" in first.halt.reason
    stays(world, name, lookup(world, 1))


# Every other read of the broker


def test_a_row_recovers_sync_read_keeps_the_order_in_doubt() -> None:
    world, name = in_doubt()
    row = replace(broker_row(world, name), state=BrokerState.WORKING)
    listed = OrdersRead((row,), (ReceivedPage(b"[]", D2),), True)
    with pytest.raises(Halt, match=f"of the order {name}|under {name}|{name}"):
        _sync(world, listed)
    assert world.view().listed_by(name) is None
    stays(world, name, world.key("account"))


def _sync(world: RecoverWorld, listed: OrdersRead) -> AccountRead:
    """Recover's read of the broker, as an order another instance left in doubt would meet it."""
    decision = world.stage()._run.decision(world.at, lambda: None)
    # The row alone shows the order, since a fill can name it too.
    no_fills = FillsRead((), listed.received, True)
    view = world.account.view(lambda: None)
    read, *_ = checked_read(
        world.account,
        world.path(
            doctored(world, open_orders=lambda: listed, fills=lambda since: no_fills)(world.at)
        ),
        view,
        decision,
        fills_since(view),
        deployment=DEPLOYMENT,
        run=world.run,
        stage="execution/recover",
        at=world.at,
        clock=world.clock,
        report=lambda: None,
        attempts="one decision",
    )
    return read


def test_two_reads_that_may_be_a_moved_account_are_each_named_and_keep_the_order_in_doubt() -> None:
    """The second attempt's read halts before it is judged, and it alone shows the order."""
    world, name = in_doubt()
    row = replace(broker_row(world, name), state=BrokerState.WORKING)
    pages = (ReceivedPage(b"[]", D2),)
    with pytest.raises(Halt, match="the order"):
        _sync(world, OrdersRead((), pages, True))
    before = world.view().through.seq
    with pytest.raises(Halt, match="may have moved between two attempts at one decision"):
        _sync(world, OrdersRead((row,), pages, True))
    (entry,) = [e for n, e in world.view().reads.items() if n > before]
    assert entry.stage == UNJUDGED_STAGE
    stays(world, name, entry.ref.key)


def test_a_page_of_another_orders_lookup_keeps_the_order_in_doubt() -> None:
    """A lookup reads the broker's whole list, so one order's pages can show another."""
    first, second = _name(D1, 1), _name(D1, 2)
    lost = Faults(orders={first: OrderFault.LOSE_ANSWER, second: OrderFault.LOSE_ANSWER})
    world, _ = sent(lost, (10, GLD), (-20, USO))
    page = b'[{"client_order_id": "%s"}]' % first.encode()

    def find_order(intent, *asked) -> FoundOrder:
        raw = page if intent.client_order_id == second else b"[]"
        whole = intent.client_order_id == second
        return FoundOrder(Outcome.NOT_FOUND, (), whole, raw)

    world.attempt(world.stage(brokers=doctored(world, find_order=find_order)))
    assert states(world, first) == [OrderState.IN_DOUBT]
    stays(world, first, lookup(world, 2))


def test_a_row_its_own_whole_list_could_not_read_keeps_the_order_in_doubt() -> None:
    world, name = in_doubt()
    unread = replace(NOTHING, raw=b'[{"client_order_id": "%s", "qty": "?"}]' % name.encode())
    result = omitting(world, unread)
    assert states(world, name) == [OrderState.IN_DOUBT]
    assert result.halt is not None and SHOWN.format(lookup(world, 1)) in result.halt.reason


def test_a_row_the_kill_switch_listed_and_did_not_cancel_keeps_the_order_in_doubt() -> None:
    made = SendWorld(CLOSES)
    made.ready(DECIDED, PAIR)
    made.faults = Faults(orders={FIRST: OrderFault.LOSE_ANSWER})
    made.restart()

    def down(*asked: object) -> FoundOrder:
        raise TimeoutError

    failing = doctored(made, find_order=down)
    made.send_stage(made.sender(brokers=failing))
    assert made.states()[FIRST] == "InDoubt"
    made.store.put(kill_switch_key(ACCOUNT), b'{"pulled": "drill"}')
    # Another handler holds the lease, so the pass lists the order and cancels nothing.
    shared = made.account._held()
    other = Holder("f" * 32 + "-other")
    shared.lease.take(other, shared.patience.tries(lambda: None), True, lambda: Halt("x"))
    with pytest.raises(Overdue):
        switch(made, failing)(lambda: None)
    view = made.view()
    assert not view.row_cancels and view.listed_by(FIRST) is None
    (read,) = [e for e in view.reads.values() if e.stage == "execution/switch"]
    made.clock.at = lost_from(view.orders[FIRST].intent)
    with pytest.raises(StillInDoubt) as raised:
        _settled(made, doctored(made, find_order=lambda *a: NOTHING)(made.at), FIRST)
    assert SHOWN.format(read.ref.key) in raised.value.reason
    assert made.states()[FIRST] == "InDoubt"


def _settled(world, broker, name: str):
    """Settle one order on `broker`, whose answers go to the store as recover's do."""
    made: list[str] = []

    def keep(found: OrderLookup) -> BlobRef:
        made.append(f"runs/{DEPLOYMENT}/settled-{len(made) + 1}.json")
        return _stored(world, made[-1], encode(found))

    return world.path(broker).settle(name, keep, "execution/recover", world.at)


@pytest.mark.parametrize("whole", [True, False], ids=["whole", "not whole"])
def test_a_row_a_takeovers_list_held_keeps_the_order_in_doubt(whole: bool) -> None:
    world = _two()
    name = _sent_by_another(world)
    _plant(world, _held())
    row = _row(world.orders[0])
    world.broker.reads["orders"] = lambda: OrdersRead((row,), (ReceivedPage(b"[]", NOW),), whole)
    if whole:
        assert world.send(2) is OrderState.ACKNOWLEDGED
    else:
        with pytest.raises(Halt, match="did not come whole"):
            world.send(2)
    key = next(k for k in world.store.blobs if "/takeovers/" in k)
    world.record(InDoubtEntry(name, "its send stage ended", None, False, NOW))
    world.clock.at = lost_from(world.orders[0])
    world.broker.reads["find_order"] = lambda: NOTHING

    def keep(found: OrderLookup) -> BlobRef:
        return _stored(world, f"runs/{DEPLOYMENT}/lookup-1.json", encode(found))

    with pytest.raises(StillInDoubt) as raised:
        world.path().settle(name, keep, "execution/recover", NOW)
    assert SHOWN.format(key) in raised.value.reason
    assert world.state(1) is OrderState.IN_DOUBT


# What gives nothing up, and what still does


def _read_before(world: RecoverWorld, name: str) -> BlobRef:
    """A stored read that shows nothing, which the next lookup has to read back."""
    result = omitting(world, replace(NOTHING, whole_list=False))
    assert result.halt is not None and "did not come whole" in result.halt.reason
    # Kept under a key no stage stores at, so only the reading back meets what a test does to it.
    ref = _stored(world, f"runs/{DEPLOYMENT}/kept.json", world.store.blobs[lookup(world, 1)])
    world._record(ReadEntry("execution/recover", world.at, ref, world.at))
    return ref


def test_an_order_no_stored_read_shows_is_still_given_up() -> None:
    world, name = in_doubt(OrderFault.LOSE_REQUEST)
    _read_before(world, name)
    assert omitting(world).halt is None
    assert states(world, name) == [OrderState.LOST]


@pytest.mark.parametrize(
    ("harm", "said"),
    [
        (lambda blobs, key: blobs.drop(key), "the store holds nothing there"),
        (lambda blobs, key: blobs.put(key, b"{}"), "its bytes are not the ones the journal names"),
    ],
    ids=["missing", "altered"],
)
def test_a_stored_read_that_cannot_be_read_back_gives_nothing_up(harm, said: str) -> None:
    world, name = in_doubt(OrderFault.LOSE_REQUEST)
    ref = _read_before(world, name)
    harm(world.store, ref.key)
    result = omitting(world)
    assert states(world, name) == [OrderState.IN_DOUBT]
    assert result.halt is not None and f"{ref.key} could not be read back: {said}" in (
        result.halt.reason
    )


def test_a_stored_read_of_no_known_shape_gives_nothing_up() -> None:
    world, name = in_doubt(OrderFault.LOSE_REQUEST)
    ref = _stored(world, f"runs/{DEPLOYMENT}/odd.json", b'{"format": 1}')
    world._record(ReadEntry("execution/recover", world.at, ref, world.at))
    result = omitting(world)
    assert states(world, name) == [OrderState.IN_DOUBT]
    assert result.halt is not None and "it holds no read of the broker" in result.halt.reason


def test_a_store_that_does_not_answer_gives_nothing_up_and_pages() -> None:
    world, name = in_doubt(OrderFault.LOSE_REQUEST)
    ref = _read_before(world, name)
    world.store.refuse(("get", ref.key))
    result = omitting(world)
    assert states(world, name) == [OrderState.IN_DOUBT]
    assert result.halt is not None
    assert f"{ref.key} could not be read back: StoreUnavailable AccessDenied" in result.halt.reason
    assert any(ref.key in said for said in world.alarms.sent)
    # Once the store answers, the same list gives the order up.
    world.store.before = lambda n, op, key: None
    assert omitting(world).halt is None
    assert states(world, name) == [OrderState.LOST]


def test_a_read_journaled_before_the_sending_is_never_read_back() -> None:
    """The broker cannot have shown an order nobody had sent."""
    world, name = in_doubt(OrderFault.LOSE_REQUEST)
    sending = next(e.seq for e in world.view().orders[name].entries if e.kind == "sending")
    before = [e.ref.key for n, e in world.view().reads.items() if n < sending]
    assert before
    for key in before:
        world.store.drop(key)
    assert omitting(world).halt is None
    assert states(world, name) == [OrderState.LOST]


def test_a_read_another_instance_journals_while_the_list_is_asked_for_counts() -> None:
    world, name = in_doubt()
    row = replace(broker_row(world, name), state=BrokerState.WORKING)
    seen: list[BlobRef] = []

    def find_order(*asked: object) -> FoundOrder:
        orders = OrdersRead((row,), (ReceivedPage(b"[]", D2),), True)
        seen.append(BlobRef(_takeover(world, name, orders, ()), ""))
        return NOTHING

    result = world.attempt(world.stage(brokers=doctored(world, find_order=find_order)))
    assert states(world, name) == [OrderState.IN_DOUBT]
    assert result.halt is not None and SHOWN.format(seen[0].key) in result.halt.reason


def test_a_clean_lookup_after_a_failed_one_still_acknowledges_the_order() -> None:
    world, name = in_doubt()
    world.attempt(world.stage(brokers=doctored(world, lookup=_fails)))
    stays(world, name, lookup(world, 1))
    assert world.attempt().halt is None
    assert states(world, name) == [OrderState.FILLED]


# One file, and what of it counts


def _lookups(world: RecoverWorld, name: str) -> dict[str, OrderLookup]:
    row = replace(broker_row(world, name), client_order_id=None)
    ack = Ack(Outcome.UNKNOWN, None, None, b"{}", D2)
    return {
        "a row that names no order": OrderLookup(
            name, D1, D2, FoundOrder(Outcome.ACCEPTED, (row,), True, b"[]"), None
        ),
        "an answer by the broker's id that names no order": OrderLookup(name, None, D2, None, ack),
    }


@pytest.mark.parametrize(
    "what", ["a row that names no order", "an answer by the broker's id that names no order"]
)
def test_an_orders_own_lookup_shows_it_by_any_row_or_answer(what: str) -> None:
    """Stored bare, as a contract-suite run stores each lookup."""
    world, name = in_doubt()
    found = _lookups(world, name)[what]
    assert shows(encode(found), name)
    # The same answer to a lookup of another order says nothing of this one.
    assert not shows(encode(replace(found, client_order_id=_name(D1, 2))), name)


def test_an_orders_own_lookup_that_found_nothing_does_not_show_it() -> None:
    assert not shows(encode(OrderLookup(_name(D1, 1), D1, D2, NOTHING, None)), _name(D1, 1))


def test_the_files_a_replay_copies_are_those_of_an_order_its_entries_leave_in_doubt() -> None:
    world, name = in_doubt()
    world.attempt(world.stage(brokers=doctored(world, lookup=_fails)))
    entries = tuple(Journal(world.store, ACCOUNT).read())
    assert doubted_reads(ACCOUNT, entries) == world.view().broker_reads(name) != ()
    # Before the order is sent it is in no doubt, so nothing would be read back.
    sending = next(e.seq for e in world.view().orders[name].entries if e.kind == "sending")
    assert doubted_reads(ACCOUNT, [e for e in entries if e.seq < sending]) == ()
    # A journal whose fold halts gives none, since recover halts on it first.
    assert doubted_reads(ACCOUNT, entries[1:]) == ()


def test_a_replay_copies_no_file_for_an_order_that_left_doubt() -> None:
    world, name = in_doubt()
    world.attempt(world.stage(brokers=doctored(world, fills=_fails)))
    assert states(world, name) == [OrderState.ACKNOWLEDGED]
    assert world.view().broker_reads(name) != ()
    assert doubted_reads(ACCOUNT, Journal(world.store, ACCOUNT).read()) == ()
