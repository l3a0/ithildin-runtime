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
    BrokerOrder,
    BrokerState,
    CodecError,
    FillsRead,
    FoundOrder,
    Halt,
    OrderIntent,
    OrderLookup,
    OrdersRead,
    OrderState,
    Outcome,
    Overdue,
    ReceivedPage,
    StoreUnavailable,
    encode,
    kill_switch_key,
    lookup_key,
    sha256_of,
    takeover_key,
)
from ithildinruntime.execution.alarms import GIVEN_UP
from ithildinruntime.execution.brokers.faults import Faults, OrderFault
from ithildinruntime.execution.lease import Holder, TakeoverRead
from ithildinruntime.execution.order_path import StillInDoubt, Unjudged
from ithildinruntime.execution.recover import fills_since
from ithildinruntime.execution.shown import shows
from ithildinruntime.execution.sync import checked_read
from ithildinruntime.journal import (
    RAW_LIMIT,
    InDoubtEntry,
    Journal,
    LostEntry,
    ReadEntry,
    TakeoverEntry,
    doubted_reads,
    lost_from,
)
from tests.support.gates import d as D
from tests.support.recover_world import RecoverWorld
from tests.support.send_world import SendWorld
from tests.support.sim_world import ACCOUNT, DEPLOYMENT, GLD, USO, close_of
from tests.support.watched_broker import watch_submits
from tests.test_alpaca import Reply, an_error, body, told
from tests.test_kill_switch import CLOSES, DECIDED, FIRST, PAIR, switch
from tests.test_order_lease import NOW, _held, _plant, _row, _sent_by_another, _two
from tests.test_recover import DAYS, Kill, doctored, flat_prices
from tests.test_settle import _name, sent, states
from tests.test_settle import _row as broker_row

D1, D2 = close_of(DAYS[1]), close_of(DAYS[2])
NOTHING = FoundOrder(Outcome.NOT_FOUND, (), True, b"[]")
RULED = "the account stays halted and the owner rules on it"
SHOWN = (
    "and the stored read {} shows it, so the broker had it and it stays in doubt. While the list "
    f"omits it, {RULED}"
)
UNJUDGED = (
    "could not be judged: {}. It may show the order, so the order stays in doubt and the account "
    "stays halted "
)
PUT_BACK = "at least until the file is back. "
UNTIL_RULED = "until the owner rules on it. "


def omitting(world: RecoverWorld, found: FoundOrder = NOTHING):
    """Recover once more, on a broker whose whole order list omits the order."""
    return world.attempt(world.stage(brokers=doctored(world, find_order=lambda *asked: found)))


def in_doubt(fault: OrderFault = OrderFault.LOSE_ANSWER) -> tuple[RecoverWorld, str]:
    world, (name,) = sent(Faults(orders={_name(D1, 1): fault}))
    assert states(world, name) == [OrderState.IN_DOUBT]
    return world, name


def _crashed_sending(monkeypatch) -> tuple[RecoverWorld, str]:
    """An order whose sender died once the broker took it, before any answer was journaled."""
    world = RecoverWorld(flat_prices())
    (order,) = world.decide(D1, world.orders(D1, [(10, GLD)]))

    def killed(number: int, op: str, key: str) -> None:
        raise Kill

    def dies(intent: OrderIntent) -> None:
        world.store.before = killed

    with monkeypatch.context() as patched:
        watch_submits(patched, after=dies)
        with pytest.raises(Kill):
            world.path().send(order.client_order_id)
    world.store.before = lambda n, op, key: None
    world.restart()
    world.prepare(D2)
    assert states(world, order.client_order_id) == [OrderState.SENDING]
    return world, order.client_order_id


def lookup(world: RecoverWorld, n: int) -> str:
    return lookup_key(DEPLOYMENT, world.run, world.at, "execution/recover", n)


def stays(world: RecoverWorld, name: str, key: str) -> None:
    """The order is in doubt still, and the halt names the stored read that shows it."""
    result = omitting(world)
    assert states(world, name) == [OrderState.IN_DOUBT]
    assert result.halt is not None and SHOWN.format(key) in result.halt.reason, result.halt


# The broker's answer to the order's submit


def answered(monkeypatch, says: Callable[[OrderIntent], Ack]) -> tuple[RecoverWorld, str]:
    """An order the broker holds, whose submit it answered with `says`, now in doubt."""
    world = RecoverWorld(flat_prices())
    (order,) = world.decide(D1, world.orders(D1, [(10, GLD)]))
    name = order.client_order_id
    watch_submits(
        monkeypatch, answers=lambda ack: replace(says(order), received_at=ack.received_at)
    )
    world.path().send(name)
    world.restart()
    world.prepare(D2)
    assert states(world, name) == [OrderState.IN_DOUBT]
    return world, name


def unknown(raw: Callable[[str], bytes]) -> Callable[[OrderIntent], Ack]:
    """An answer an older release journaled as unknown, whatever its bytes said."""
    return lambda intent: Ack(Outcome.UNKNOWN, None, None, raw(intent.client_order_id), D1)


def alpacas(status: int, raw: bytes) -> Callable[[OrderIntent], Ack]:
    """What Alpaca's adapter makes of one answer to the submit."""
    return lambda intent: told(Reply(status, raw), intent)


def copied(**changed: object) -> Callable[[OrderIntent], Ack]:
    """An accepted answer with the broker's copy, whose bytes name no order."""

    def says(intent: OrderIntent) -> Ack:
        copy = BrokerOrder(
            "b-1",
            intent.client_order_id,
            intent.instrument,
            intent.qty,
            D(0),
            intent.type,
            intent.time_in_force,
            BrokerState.WORKING,
            D1,
        )
        broker = changed.get("broker_order_id", "b-1")
        return Ack(Outcome.ACCEPTED, broker, replace(copy, **changed), b"{}", D1)

    return says


MAY = "the broker's answer does not rule out that it holds the order"
NAMED = "its bytes name the order"
SUBMITS: dict[str, tuple[Callable[[OrderIntent], Ack], str]] = {
    "a success with no body": (alpacas(200, b""), MAY),
    "a success with a page": (alpacas(200, b"<html>"), MAY),
    "a success cut short": (alpacas(201, b'{"id": "0'), MAY),
    "a success of another status": (alpacas(202, b""), MAY),
    "a copy whose quantity differs": (copied(qty=D(11)), "the broker's copy differs in qty"),
    "a broker's id the journal refuses": (
        copied(broker_order_id="b 1/"),
        "the broker's id is one the journal refuses",
    ),
    "a copy that says it was rejected": (
        copied(state=BrokerState.REJECTED),
        "its answer says it was accepted and its copy that it was rejected",
    ),
    "a refusal with no body": (alpacas(422, b""), MAY),
    "a refusal of a repeated id": (
        alpacas(422, body(an_error(40010001, "client_order_id must be unique"))),
        MAY,
    ),
    "a conflict": (alpacas(409, body(an_error(40910000, "duplicate order"))), MAY),
    "an answer past the entry's limit": (
        unknown(lambda name: b" " * (RAW_LIMIT + 1)),
        f"its answer is longer than {RAW_LIMIT} bytes",
    ),
    "an older release's copy that names the order": (
        unknown(lambda name: b'{"id": "b-1", "client_order_id": "%s"}' % name.encode()),
        NAMED,
    ),
    "an older release's page that holds the bare id": (
        unknown(lambda name: b"<p>%s</p>" % name.encode()),
        NAMED,
    ),
    "an older release's refusal of a repeated id": (
        unknown(lambda name: b'{"message": "Client_Order_Id must be unique"}'),
        NAMED,
    ),
}


@pytest.mark.parametrize("case", SUBMITS)
def test_a_submits_own_answer_that_may_show_the_order_keeps_it_in_doubt(
    case: str, monkeypatch
) -> None:
    says, how = SUBMITS[case]
    world, name = answered(monkeypatch, says)
    entry = next(e.seq for e in world.view().orders[name].entries if e.kind == "in_doubt")
    result = omitting(world)
    assert states(world, name) == [OrderState.IN_DOUBT]
    assert result.halt is not None
    said = f"entry {entry} keeps its submit's answer: {how}, so the broker may have it"
    assert said in result.halt.reason and RULED in result.halt.reason
    # A lookup that finds the order still settles it.
    assert world.attempt().halt is None
    assert states(world, name) == [OrderState.FILLED]


@pytest.mark.parametrize(
    "says",
    [
        alpacas(502, b"<html>Bad Gateway</html>"),
        alpacas(500, b""),
        alpacas(429, body(an_error(42900000, "rate limit"))),
        alpacas(400, body(an_error(40010000, "made up"))),
    ],
    ids=["a gateway's page", "nothing", "a rate limit", "a bad request"],
)
def test_a_submits_answer_that_says_nothing_of_the_order_does_not_keep_it(
    says: Callable[[OrderIntent], Ack], monkeypatch
) -> None:
    world, name = answered(monkeypatch, says)
    (entry,) = [e for e in Journal(world.store, ACCOUNT).read() if e.body["kind"] == "in_doubt"]
    # The words themselves, since journals already hold them and every other reason keeps the order.
    assert entry.body["reason"] == "the broker's answer is unknown"
    omitting(world)
    assert states(world, name) == [OrderState.LOST]


def _doubted(name: str, raw: bytes | None) -> InDoubtEntry:
    return InDoubtEntry(name, "the journal refused the ack of an order", raw, False, D2)


def test_a_later_in_doubt_entry_whose_answer_may_show_the_order_keeps_it() -> None:
    """A submit that raised leaves an entry with no bytes, and its late answer may follow."""
    world, name = in_doubt()
    world._record(_doubted(name, None))
    world._record(_doubted(name, b"{}"))
    result = omitting(world)
    assert states(world, name) == [OrderState.IN_DOUBT]
    assert result.halt is not None and "keeps its submit's answer" in result.halt.reason


def test_an_answer_another_instance_journals_under_the_losts_number_counts() -> None:
    world, name = in_doubt()
    planted = _under_the_losts_number(world, lambda: world._record(_doubted(name, b"{}")))
    result = omitting(world)
    assert planted and states(world, name) == [OrderState.IN_DOUBT]
    assert result.halt is not None and "keeps its submit's answer" in result.halt.reason


def test_a_journal_that_gave_up_an_order_its_submits_answer_shows_still_folds(monkeypatch) -> None:
    """An older release wrote such a `lost`, and refusing it now would halt the account."""
    world, name = answered(monkeypatch, SUBMITS["a success with no body"][0])
    world.clock.at = lost_from(world.view().orders[name].intent)
    seq = world._record(ReadEntry("execution/recover", world.at, _nothing(world), world.clock.at))
    world._record(LostEntry(name, seq, "a whole list omits it"))
    assert states(world, name) == [OrderState.LOST]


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


def _nothing(world: RecoverWorld) -> BlobRef:
    """A stored lookup of another order, whose whole list is empty."""
    looked = OrderLookup(_name(D1, 2), D1, D2, NOTHING, None)
    return _stored(world, f"runs/{DEPLOYMENT}/nothing.json", encode(looked))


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
    assert entry.stage == UNJUDGED_STAGE != "execution/recover"
    stays(world, name, entry.ref.key)


def test_a_second_read_whose_page_alone_shows_the_order_keeps_it_in_doubt() -> None:
    """A page that differs is no move of the account, and its row is in no list of rows."""
    world, name = in_doubt()
    page = b'[{"client_order_id": "%s", "qty": "?"}]' % name.encode()
    for raw in (b"[]", page):
        with pytest.raises(Halt, match="the order"):
            _sync(world, OrdersRead((), (ReceivedPage(raw, D2),), True))
    (key,) = [e.ref.key for e in world.view().reads.values() if e.stage == UNJUDGED_STAGE]
    stays(world, name, key)


def test_the_read_that_alone_shows_the_order_is_named_before_the_first(monkeypatch) -> None:
    """A crash between the two entries must leave the later one, which nothing else names."""
    world, name = in_doubt()
    row = replace(broker_row(world, name), state=BrokerState.WORKING)
    pages = (ReceivedPage(b"[]", D2),)

    def refused(*asked: object, **named: object) -> None:
        raise Kill

    with monkeypatch.context() as patched:
        patched.setattr("ithildinruntime.execution.sync.journal_read", refused)
        with pytest.raises(Kill):
            _sync(world, OrdersRead((), pages, True))
    before = world.view().through.seq
    creates: list[str] = []

    def second(number: int, op: str, key: str) -> None:
        if op == "create" and key.startswith("journal/"):
            creates.append(key)
            if len(creates) == 2:
                raise Kill

    world.store.before = second
    with pytest.raises(Kill):
        _sync(world, OrdersRead((row,), pages, True))
    world.store.before = lambda n, op, key: None
    (entry,) = [e for n, e in world.view().reads.items() if n > before]
    assert entry.stage == UNJUDGED_STAGE
    stays(world, name, entry.ref.key)


def test_a_second_read_is_named_while_an_order_a_crash_left_is_sending(monkeypatch) -> None:
    """The kill comes after the broker took the order, so its entry still says `Sending`."""
    world, name = _crashed_sending(monkeypatch)
    page = b'[{"client_order_id": "%s", "qty": "?"}]' % name.encode()
    for raw in (b"[]", page):
        with pytest.raises(Halt):
            _sync(world, OrdersRead((), (ReceivedPage(raw, D2),), True))
    assert states(world, name) == [OrderState.SENDING]
    assert [e.stage for e in world.view().reads.values()].count(UNJUDGED_STAGE) == 1


@pytest.mark.parametrize("harm", ["another release", "altered"])
def test_a_later_read_is_named_though_the_first_cannot_be_read_back(harm: str) -> None:
    """The halt on the first capture comes before anything compares the two."""
    world, name = in_doubt()
    row = replace(broker_row(world, name), state=BrokerState.WORKING)
    pages = (ReceivedPage(b"[]", D2),)
    with pytest.raises(Halt, match="the order"):
        _sync(world, OrdersRead((), pages, True))
    first = max(world.view().reads.items())[1].ref.key
    held = world.store.blobs[first]
    if harm == "altered":
        world.store.put(first, b"{}")
    else:
        world.release = "r2"
    with pytest.raises(Halt, match="another release|is no AccountRead"):
        _sync(world, OrdersRead((row,), pages, True))
    (key,) = [e.ref.key for e in world.view().reads.values() if e.stage == UNJUDGED_STAGE]
    world.store.put(first, held)
    with pytest.raises(StillInDoubt) as raised:
        _settled(world, doctored(world, find_order=lambda *asked: NOTHING)(world.at), name)
    assert SHOWN.format(key) in raised.value.reason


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
    ("harm", "said", "until"),
    [
        (lambda blobs, key: blobs.drop(key), "the store holds nothing there", PUT_BACK),
        (
            lambda blobs, key: blobs.put(key, b"{}"),
            "its bytes are not the ones the journal names",
            UNTIL_RULED,
        ),
    ],
    ids=["missing", "altered"],
)
def test_a_stored_read_that_cannot_be_read_back_gives_nothing_up(
    harm, said: str, until: str
) -> None:
    world, name = in_doubt(OrderFault.LOSE_REQUEST)
    ref = _read_before(world, name)
    held = world.store.blobs[ref.key]
    harm(world.store, ref.key)
    result = omitting(world)
    assert states(world, name) == [OrderState.IN_DOUBT]
    assert (
        result.halt is not None
        and f"{ref.key} {UNJUDGED.format(said)}{until}" in result.halt.reason
    )
    # No later lookup heals it, so the send stage must not try again on it.
    with pytest.raises(Unjudged) as raised:
        _settled(world, doctored(world, find_order=lambda *asked: NOTHING)(world.at), name)
    assert not isinstance(raised.value, StillInDoubt)
    # The file's stored version copied back ends the halt.
    world.store.put(ref.key, held)
    assert omitting(world).halt is None
    assert states(world, name) == [OrderState.LOST]


def test_a_stored_read_of_no_known_shape_gives_nothing_up() -> None:
    world, name = in_doubt(OrderFault.LOSE_REQUEST)
    ref = _stored(world, f"runs/{DEPLOYMENT}/odd.json", b'{"format": 1}')
    world._record(ReadEntry("execution/recover", world.at, ref, world.at))
    result = omitting(world)
    assert states(world, name) == [OrderState.IN_DOUBT]
    assert result.halt is not None
    said = UNJUDGED.format("it holds no read of the broker")
    assert f"{said}{UNTIL_RULED}" in result.halt.reason


def test_a_page_that_is_not_utf_8_is_not_judged() -> None:
    """The codec writes such a page in another encoding, where a search would miss the id."""
    name = _name(D1, 1)
    page = replace(NOTHING, raw=b'[{"client_order_id": "%s", "note": "\xe9"}]' % name.encode())
    with pytest.raises(CodecError, match="a page of it is not UTF-8"):
        shows(encode(OrderLookup(name, D1, D2, page, None)), name)


def test_an_id_in_a_readable_page_counts_beside_a_page_that_is_not_utf_8() -> None:
    name = _name(D1, 1)
    readable = b'[{"client_order_id": "%s"}]' % name.encode()
    pages = tuple(ReceivedPage(raw, D2) for raw in (b"\xe9", readable))
    read = TakeoverRead(1, ACCOUNT, "h", None, 9, D1, D2, OrdersRead((), pages, True))
    assert shows(encode(read), name)


def test_a_store_that_does_not_answer_gives_nothing_up_and_pages() -> None:
    world, name = in_doubt(OrderFault.LOSE_REQUEST)
    ref = _read_before(world, name)
    world.store.refuse(("get", ref.key))
    result = omitting(world)
    assert states(world, name) == [OrderState.IN_DOUBT]
    assert result.halt is not None
    said = f"{ref.key} could not be read back: StoreUnavailable AccessDenied. The order stays in "
    assert said in result.halt.reason
    # The store's own page, which carries its owner's step, and not recover's alone.
    (page,) = [a for a in world.alarms.sent if "The owner's step" in a and ref.key in a]
    assert said in page
    # Once the store answers, the same list gives the order up.
    world.store.before = lambda n, op, key: None
    assert omitting(world).halt is None
    assert states(world, name) == [OrderState.LOST]


def test_a_store_that_misses_one_answer_is_asked_again_while_the_heartbeat_goes_on() -> None:
    world, name = in_doubt(OrderFault.LOSE_REQUEST)
    ref = _read_before(world, name)
    broker = doctored(world, find_order=lambda *asked: NOTHING)(world.at)
    asked: list[int] = []
    reported: list[int] = []

    def before(number: int, op: str, key: str) -> None:
        if (op, key) == ("get", ref.key):
            asked.append(len(reported))
            if len(asked) == 1:
                raise StoreUnavailable(key, "SlowDown: the store's own text")

    world.store.before = before
    path = world.account.path(broker, lambda: reported.append(1), clocks=world.clocks)
    world.alarms.alarms.clear()
    keep = lambda found: _stored(world, f"runs/{DEPLOYMENT}/late.json", encode(found))  # noqa: E731
    settled = path.settle(name, keep, "execution/recover", world.at)
    assert settled.state is OrderState.LOST
    assert len(asked) == 2 and asked[1] > asked[0]
    # The page of the order given up is the only one, so the miss paged nothing.
    (page,) = world.alarms.alarms
    assert page.cause.startswith(f"{GIVEN_UP.cause}:{name}")


def test_a_file_that_does_not_show_the_order_is_read_back_once() -> None:
    """The kill switch's pass settles again every ten seconds, ahead of its cancels."""
    world, name = in_doubt(OrderFault.LOSE_REQUEST)
    clean = _read_before(world, name)
    odd = _stored(world, f"runs/{DEPLOYMENT}/odd.json", b'{"format": 1}')
    world._record(ReadEntry("execution/recover", world.at, odd, world.at))
    path = world.path(doctored(world, find_order=lambda *asked: NOTHING)(world.at))
    gets: list[str] = []
    world.store.before = lambda n, op, key: gets.append(key) if op == "get" else None
    for n in range(3):
        keep = lambda found, n=n: _stored(world, f"runs/{DEPLOYMENT}/late-{n}.json", encode(found))  # noqa: E731
        with pytest.raises(Unjudged):
            path.settle(name, keep, "execution/recover", world.at)
    assert gets.count(clean.key) == 1 and gets.count(odd.key) == 3


def test_a_file_that_shows_the_order_is_read_back_each_time() -> None:
    """A second look on one path must meet the same file, or it gives the order up."""
    world, name = in_doubt()
    world.attempt(world.stage(brokers=doctored(world, lookup=_fails)))
    path = world.path(doctored(world, find_order=lambda *asked: NOTHING)(world.at))
    for n in range(2):
        keep = lambda found, n=n: _stored(world, f"runs/{DEPLOYMENT}/late-{n}.json", encode(found))  # noqa: E731
        with pytest.raises(StillInDoubt, match="shows it"):
            path.settle(name, keep, "execution/recover", world.at)
    assert states(world, name) == [OrderState.IN_DOUBT]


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


def _under_the_losts_number(world: RecoverWorld, plant: Callable[[], object]) -> list[object]:
    """Have another instance journal `plant` right before the `lost` entry is created."""
    planted: list[object] = []

    def before(number: int, op: str, key: str) -> None:
        # The lookup's own `read` entry has landed, so the next create is the `lost`.
        newest = max(world.view().reads.items())[1].ref.key
        if op == "create" and key.startswith("journal/") and "/lookup-" in newest and not planted:
            world.store.before = lambda n, op, key: None
            planted.append(plant())

    world.store.before = before
    return planted


def test_a_read_another_instance_journals_under_the_losts_number_counts() -> None:
    """The check runs again on the view a taken number leaves, not on the first alone."""
    world, name = in_doubt()
    row = replace(broker_row(world, name), state=BrokerState.WORKING)
    orders = OrdersRead((row,), (ReceivedPage(b"[]", D2),), True)
    planted = _under_the_losts_number(world, lambda: _takeover(world, name, orders, ()))
    result = omitting(world)
    assert states(world, name) == [OrderState.IN_DOUBT]
    assert result.halt is not None and SHOWN.format(planted[0]) in result.halt.reason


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


def test_a_replay_copies_the_files_of_an_order_a_crash_left_sending(monkeypatch) -> None:
    world, _ = _crashed_sending(monkeypatch)
    ref = _nothing(world)
    world._record(ReadEntry("execution/recover", world.at, ref, world.clock.at))
    assert doubted_reads(ACCOUNT, Journal(world.store, ACCOUNT).read()) == (ref,)


def test_a_replay_copies_no_file_for_an_order_that_left_doubt() -> None:
    world, name = in_doubt()
    world.attempt(world.stage(brokers=doctored(world, fills=_fails)))
    assert states(world, name) == [OrderState.ACKNOWLEDGED]
    assert world.view().broker_reads(name) != ()
    assert doubted_reads(ACCOUNT, Journal(world.store, ACCOUNT).read()) == ()
