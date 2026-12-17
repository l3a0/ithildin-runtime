"""#588: a lookup that finds an order rejected journals it rejected, not accepted.

An order whose submit's answer was lost is settled by a lookup at the broker.
Where the broker took the order and then rejected it with nothing filled, the
lookup journals `ack` and then `rejected` in one settle, so the order leaves
the book and a pair's accepted leg is cancelled. A rejected copy with a fill
keeps the order in doubt with a halt, and so does one whose list row shows a
fill, or a state other than working, pending a cancel or rejected. A copy in
any other state journals the `ack` alone, as before.

The first cases run through each of the six callers that settle an order in
doubt: recover, execution's start, the send stage's pair check, the takeover of
a dead runner's stage, the kill switch and the contract suite's release. The
simulated broker loses the submit's answer, and the fault is swapped to a
reject after acceptance before the next process, since the simulated broker
holds one fault per order. The rest run the order path over `FakeBroker`, whose
copy a case chooses. Every id, price and quantity is made up.
"""

from __future__ import annotations

import io
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from ithildinruntime.core import (
    SEND_STAGE,
    Ack,
    BlobRef,
    BrokerOrder,
    BrokerState,
    FoundOrder,
    Halt,
    OrderLookup,
    OrderState,
    Outage,
    Outcome,
    StoreError,
    decode_output,
    encode,
    kill_switch_key,
    order_id,
    sha256_of,
)
from ithildinruntime.execution.brokers.faults import CancelFault, Faults, OrderFault, ReadFault
from ithildinruntime.execution.brokers.simulated import SimulatedBroker
from ithildinruntime.execution.switch import KillSwitch
from ithildinruntime.execution.sync import _end_entry
from ithildinruntime.journal import (
    RAW_LIMIT,
    AckEntry,
    CancelEntry,
    ExpiredEntry,
    Journal,
    RejectedEntry,
    record_of,
)
from tests.support.fake_broker import copy, raising
from tests.support.journals import Memory
from tests.support.order_world import NOW, Kill, World, order
from tests.support.recover_world import RecoverWorld
from tests.support.send_world import CHAN, SendWorld
from tests.support.sim_world import ACCOUNT, DEPLOYMENT, FULL, GLD, USO, after, close_of
from tests.test_recover import DAYS, flat_prices
from tests.test_send_takeover import _halted, killed_when, read, restarted, start, taken
from tests.test_suite_run import ID as SUITE_ID
from tests.test_suite_run import bought, suite
from tests.test_suite_run import world as suite_world

_S = OrderState
REASON = "the broker rejected it after it had taken it"
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(DAYS)}, USO: {day: 20 for day in DAYS}}
PAIR = {CHAN: {GLD: 3, USO: -5}}
FIRST, SECOND = order_id(CHAN, close_of(FULL), 1), order_id(CHAN, close_of(FULL), 2)


def records(store_blobs) -> list[object]:
    return [record_of(entry) for entry in Journal(Memory(store_blobs), ACCOUNT).read()]


def ends(store_blobs, name: str) -> tuple[AckEntry, RejectedEntry]:
    """The order's `ack` and its `rejected`, which must be its last two entries."""
    mine = [r for r in records(store_blobs) if getattr(r, "client_order_id", None) == name]
    ack, rejected = mine[-2:]
    assert isinstance(ack, AckEntry) and isinstance(rejected, RejectedEntry), mine[-2:]
    return ack, rejected


def kinds_of(made: SendWorld, name: str) -> list[str]:
    return [entry.kind for entry in made.view().orders[name].entries]


def carries_the_acks_bytes(ack: AckEntry, rejected: RejectedEntry) -> None:
    assert rejected.reason == REASON
    assert (rejected.raw, rejected.cut, rejected.received_at) == (
        ack.raw,
        ack.cut,
        ack.received_at,
    )


# Through each caller


def recover_in_doubt() -> tuple[RecoverWorld, str]:
    """Day 1's first leg in doubt after a lost answer, then rejected by the broker."""
    world = RecoverWorld(flat_prices())
    at = close_of(DAYS[1])
    one, _ = world.decide(at, world.orders(at, [(10, GLD), (-20, USO)]))
    name = one.client_order_id
    world.faults = Faults(orders={name: OrderFault.LOSE_ANSWER})
    world.restart()
    world.send(one)
    world.faults = Faults(orders={name: OrderFault.REJECT_LATER})
    world.restart()
    world.prepare(close_of(DAYS[2]))
    return world, name


def test_recover_journals_a_rejected_lookup_ack_then_rejected_and_builds_syncs_entry() -> None:
    world, name = recover_in_doubt()
    result = world.attempt()
    assert result.halt is None, result.halt.reason
    order = world.view().orders[name]
    assert order.state is _S.REJECTED
    assert [e.kind for e in order.entries][-3:] == ["in_doubt", "ack", "rejected"]
    # The two entries follow the lookup's `read`, with no lookup of sync's between them.
    kinds = world.kinds()
    at = kinds.index("ack", kinds.index("in_doubt"))
    assert kinds[at - 2 : at + 2] == ["read", "read", "ack", "rejected"]
    ack, rejected = ends(world.store.blobs, name)
    carries_the_acks_bytes(ack, rejected)
    # Sync builds the same `rejected` from the same stored lookup, through the one rule.
    key = max((k for k in world.store.blobs if "/lookup-" in k), key=lambda k: k.split("-")[-1])
    stored = decode_output(world.store.blobs[key], OrderLookup).entries[0].answer
    assert _end_entry(name, order, stored, key) == rejected


def test_a_kill_between_the_two_appends_leaves_the_ack_for_the_next_recovers_sync() -> None:
    world, name = recover_in_doubt()

    def before(number: int, op: str, key: str) -> None:
        if op == "create" and key.startswith("journal/") and world.kinds()[-1:] == ["ack"]:
            raise Kill

    world.store.before = before
    with pytest.raises(Kill):
        world.attempt()
    world.store.before = lambda n, op, key: None
    assert world.view().orders[name].state is _S.ACKNOWLEDGED
    world.restart()
    result = world.attempt()
    assert result.halt is None, result.halt.reason
    order = world.view().orders[name]
    assert order.state is _S.REJECTED
    assert [e.kind for e in order.entries][-2:] == ["ack", "rejected"]
    # Sync's own lookup of an order the broker no longer lists writes the `rejected`.
    kinds = world.kinds()
    at = kinds.index("rejected")
    assert kinds[at - 1] == "read" and at > kinds.index("ack", kinds.index("in_doubt")) + 1
    _, rejected = ends(world.store.blobs, name)
    assert rejected.reason == REASON


def test_recover_keeps_a_rejected_lookup_with_a_fill_in_doubt_and_pages_it(monkeypatch) -> None:
    world, name = recover_in_doubt()
    real = SimulatedBroker.lookup

    def lookup(self, broker_order_id: str) -> Ack:
        found = real(self, broker_order_id)
        assert found.order is not None and found.order.state is BrokerState.REJECTED
        return replace(found, order=replace(found.order, filled=Decimal(4)))

    monkeypatch.setattr(SimulatedBroker, "lookup", lookup)
    result = world.attempt()
    key = max((k for k in world.store.blobs if "/lookup-" in k), key=lambda k: k.split("-")[-1])
    said = (
        f"the lookup of {name} by the broker's sim-o-1 shows it rejected with 4 filled, as "
        f"{key}, so it stays in doubt. The account stays halted and the owner rules on it"
    )
    assert result.halt is not None and said in result.halt.reason
    assert world.alarms.sent[-1] == f"account {ACCOUNT}: {said}"
    order = world.view().orders[name]
    assert order.state is _S.IN_DOUBT
    assert [e.kind for e in order.entries][-1] == "in_doubt"


def dead_runner() -> SendWorld:
    """Execution@1 dies once the second leg is in doubt, with the first leg acknowledged."""
    made = SendWorld(CLOSES, faults=Faults(orders={SECOND: OrderFault.LOSE_ANSWER}))
    made.ready(close_of(FULL), PAIR)
    killed_when(made, lambda kinds: kinds[-1:] == ["in_doubt"])
    assert made.states() == {FIRST: "Acknowledged", SECOND: "InDoubt"}
    made.faults = Faults(orders={SECOND: OrderFault.REJECT_LATER})
    return made


def test_the_takeover_journals_the_partner_rejected_and_cancels_the_accepted_leg() -> None:
    made = dead_runner()
    result = made.send_attempt(restarted(made))
    assert result.halt is not None and "its stage was taken over" in result.halt.reason
    assert made.states() == {FIRST: "Cancelled", SECOND: "Rejected"}
    assert kinds_of(made, SECOND)[-2:] == ["ack", "rejected"]
    carries_the_acks_bytes(*ends(made.store.blobs, SECOND))
    # The cancel is confirmed, so no page gives a step at the broker.
    assert taken(made) == []


def test_the_start_journals_the_partner_rejected_and_cancels_the_accepted_leg() -> None:
    made = dead_runner()
    made.store.put(made.result_key(SEND_STAGE), encode(_halted(made, "a halt")))
    assert start(made)() == ()
    assert made.states() == {FIRST: "Cancelled", SECOND: "Rejected"}
    assert kinds_of(made, SECOND)[-2:] == ["ack", "rejected"]
    carries_the_acks_bytes(*ends(made.store.blobs, SECOND))


def kept_whole(monkeypatch, cancel: CancelFault | None = None) -> SendWorld:
    """A pair whose second leg's answer is lost, and whose lookup shows it rejected.

    The send stage looks it up through the one broker it built, whose faults are
    fixed, so the lookup is patched. Where `cancel` is given, the first leg's
    cancel meets it and every lookup of the first leg fails.
    """
    faults = Faults(
        orders={SECOND: OrderFault.LOSE_ANSWER},
        cancels={} if cancel is None else {FIRST: cancel},
    )
    made = SendWorld(CLOSES, faults=faults)
    made.ready(close_of(FULL), PAIR)
    real = SimulatedBroker.lookup

    def lookup(self, broker_order_id: str) -> Ack:
        if broker_order_id == "sim-o-1" and cancel is not None:
            raise TimeoutError("the broker's own words")
        found = real(self, broker_order_id)
        if broker_order_id == "sim-o-2":
            assert found.order is not None and found.order.state is BrokerState.WORKING
            return replace(found, order=replace(found.order, state=BrokerState.REJECTED))
        return found

    monkeypatch.setattr(SimulatedBroker, "lookup", lookup)
    return made


def test_the_send_stage_journals_the_partner_rejected_and_cancels_the_accepted_leg(
    monkeypatch,
) -> None:
    made = kept_whole(monkeypatch)
    result = made.send_attempt()
    assert result.halt is not None
    assert made.states() == {FIRST: "Cancelled", SECOND: "Rejected"}
    assert kinds_of(made, SECOND)[-2:] == ["ack", "rejected"]
    carries_the_acks_bytes(*ends(made.store.blobs, SECOND))
    page = made.alarms.sent[-1]
    assert f"{SECOND} to sell 5 USO is Rejected" in page
    # The cancel is confirmed, so the page gives no step at the broker.
    assert "On the broker's site" not in page


# The step a person reads where the accepted leg's cancel has no answer, written out by hand.
UNANSWERED_STEP = (
    "On the broker's site, sim-o-1 to buy 3 GLD and sim-o-2 to sell 5 USO each count as open "
    "where the site lists it and does not show it fully filled, cancelled, rejected or expired, "
    "so a leg partly filled is open and one it does not list is neither open nor filled. The "
    "platform sent or tried to send a cancel of sim-o-1, and this page holds no answer to it, so "
    "the broker may still act on it. Where the site shows any leg of the pair fully filled, leave "
    "the rest to fill and take no step there. Otherwise cancel each one still open at once, since "
    "the platform does not resend. The platform's cancel cutoff is 2026-11-03 20:50 UTC"
)


def test_the_send_stages_page_names_the_partner_rejected_and_the_step_after_a_lost_cancel(
    monkeypatch,
) -> None:
    made = kept_whole(monkeypatch, CancelFault.LOSE_ANSWER)
    made.send_attempt()
    assert made.states() == {FIRST: "CancelSent", SECOND: "Rejected"}
    page = made.alarms.sent[-1]
    assert f"{SECOND} to sell 5 USO is Rejected, the broker's sim-o-2" in page
    assert page.startswith(f"account sim-1: {UNANSWERED_STEP}. The plan's orders stand so")


# What a takeover's page says first, since a later decision may pair a leg before it is read.
LATER_FIRST = (
    "A later decision, where the session has one, may count on a leg named here. So before "
    "cancelling one, once the send of each decision already due has ended, look on the broker's "
    "site for a later decision's order for its partner, and leave the leg where one is open or "
    "fully filled with no cancel pending. Where the step below would cancel a leg and such a send "
    "has not ended as the cancel cutoff nears, pull the account's kill switch with `ithildin "
    "switch pull --account sim-1 --name left-order`, which stops that send and cancels every open "
    "order. Clear that entry only once the send of each decision already due has ended and no leg "
    "rests unhedged, with `ithildin switch clear --account "
    "sim-1 --name left-order --reason <why>`, which on paper waits until the owner has read a "
    "passing record of the `named-pulls` drill. "
    "A send has ended once its result is stored, or once no "
    "running instance can still make it. `ithildin status` names only the newest result stored, "
    "so compare its decision's time with the newest decision due. "
)


def test_the_takeovers_page_names_the_partner_rejected_and_the_step_after_a_lost_cancel() -> None:
    made = dead_runner()
    # The takeover finds and looks up the partner, then every lookup of the first leg fails.
    failed = {("lookup", read(made, "lookup") + n) for n in range(2, 9)}
    made.faults = replace(
        made.faults,
        cancels={FIRST: CancelFault.LOSE_ANSWER},
        reads=dict.fromkeys(failed, ReadFault.FAILS),
    )
    made.send_attempt(restarted(made))
    assert made.states() == {FIRST: "CancelSent", SECOND: "Rejected"}
    assert len(taken(made)) == 1
    page = made.alarms.alarms[-1].reason
    assert page.startswith(f"account sim-1: {LATER_FIRST}{UNANSWERED_STEP}. After the takeover")
    assert f"{SECOND} is Rejected" in page


def test_the_kill_switch_journals_an_order_in_doubt_rejected() -> None:
    decided = close_of(after(FULL)) - timedelta(minutes=20)
    first = order_id(CHAN, decided, 1)
    # Every read of the order list fails, so the send stage's own lookups leave it in doubt.
    unlisted = dict.fromkeys((("orders", n) for n in range(1, 20)), ReadFault.FAILS)
    made = SendWorld(CLOSES, faults=Faults(orders={first: OrderFault.LOSE_ANSWER}, reads=unlisted))
    made.ready(decided, {CHAN: {GLD: 3}})
    assert made.send_stage().halt is not None
    assert made.states() == {first: "InDoubt"}
    made.faults = Faults(orders={first: OrderFault.REJECT_LATER})
    made.store.put(kill_switch_key(ACCOUNT), b'{"pulled": "drill"}')
    switch = KillSwitch(
        made.account,
        lambda at: made.broker(),
        made.store,  # type: ignore[arg-type]
        made.storage(),
        made.clock,  # type: ignore[arg-type]
        decisions=(decided,),
        deployment=DEPLOYMENT,
        run=made.run,
        release=made.release,
        config_hashes=dict(made.hashes),
    )
    assert switch(lambda: None) is True
    assert made.states() == {first: "Rejected"}
    assert kinds_of(made, first)[-2:] == ["ack", "rejected"]
    carries_the_acks_bytes(*ends(made.store.blobs, first))
    # A rejected order is not open, so the pass sends no cancel of it.
    assert "cancel" not in kinds_of(made, first)


def test_the_suites_release_journals_its_order_rejected_and_ends_the_run() -> None:
    made = suite_world(Faults(orders={SUITE_ID: OrderFault.LOSE_ANSWER}))
    assert bought(made) == 1
    assert made.view().orders[SUITE_ID].state is _S.IN_DOUBT
    (run,) = made.view().suites
    made.faults = Faults(orders={SUITE_ID: OrderFault.REJECT_LATER})
    out = io.StringIO()
    assert suite(made, out=out).release(run, "the run's order was looked up") == 0
    view = made.view()
    assert view.orders[SUITE_ID].state is _S.REJECTED
    assert run in view.suite_ends
    assert [e.kind for e in view.orders[SUITE_ID].entries][-2:] == ["ack", "rejected"]
    carries_the_acks_bytes(*ends(made.store.blobs, SUITE_ID))


# The order path's lookup, over a copy each case chooses

# When the broker's answer came, earlier than the clock reads at the lookup.
CAME = NOW - timedelta(seconds=30)


def doubted(world: World | None = None) -> tuple[World, str]:
    """The world's first order, sent with its answer lost, so the journal holds it in doubt."""
    world = world or World()
    world.broker.answer = raising(TimeoutError("the broker's own words"))
    assert world.send() is _S.IN_DOUBT
    world.clock.at = NOW + timedelta(minutes=5)
    return world, world.orders[0].client_order_id


def looked_up(
    world: World,
    name: str,
    found: BrokerOrder,
    raw: bytes = b'{"id": "b-1"}',
    row: BrokerOrder | None = None,
):
    """Settle `name` where the broker's list shows `row`, working by default, and its lookup
    shows `found`.

    Returns what `settle` returned, or the `Halt` it raised, and the keys it stored.
    """
    row = row or copy(world.orders[0])
    world.broker.reads["find_order"] = lambda: FoundOrder(Outcome.ACCEPTED, (row,), True, b"[]")
    world.broker.reads["lookup"] = lambda: Ack(Outcome.ACCEPTED, "b-1", found, raw, CAME)
    keys: list[str] = []

    def keep(asked: OrderLookup) -> BlobRef:
        data = encode(asked)
        key = f"runs/{DEPLOYMENT}/lookup-{len(keys) + 1}.json"
        keys.append(key)
        world.store.put(key, data)
        return BlobRef(key, sha256_of(data))

    try:
        return world.path().settle(name, keep, "execution/recover", NOW), keys
    except Halt as halt:
        return halt, keys


def of(world: World, name: str) -> list[object]:
    return [r for r in world.entries() if getattr(r, "client_order_id", None) == name]


def test_a_rejected_copy_with_nothing_filled_journals_ack_then_rejected_with_its_bytes() -> None:
    world, name = doubted()
    raw = b"x" * (RAW_LIMIT + 1)
    settled, _ = looked_up(world, name, copy(world.orders[0], state=BrokerState.REJECTED), raw)
    assert settled.state is _S.REJECTED, settled
    ack, rejected = of(world, name)[-2:]
    assert isinstance(ack, AckEntry) and isinstance(rejected, RejectedEntry)
    assert (ack.raw, ack.cut, ack.received_at) == (raw[:RAW_LIMIT], True, CAME)
    # The `rejected` carries the lookup's bytes and time, not the clock's.
    carries_the_acks_bytes(ack, rejected)
    assert world.state() is _S.REJECTED


@pytest.mark.parametrize(("qty", "filled"), [(2, 1), (-2, -1)], ids=["a buy", "a sale"])
def test_a_rejected_copy_with_a_fill_keeps_the_order_in_doubt_and_halts_naming_it(
    qty: int, filled: int
) -> None:
    held = Decimal(2) if qty < 0 else Decimal(0)
    world, name = doubted(World(orders=(order(1, qty),), position=held))
    found = copy(world.orders[0], state=BrokerState.REJECTED, filled=Decimal(filled))
    halt, keys = looked_up(world, name, found)
    assert isinstance(halt, Halt)
    assert halt.reason == (
        f"the lookup of {name} by the broker's b-1 shows it rejected with {filled} filled, as "
        f"{keys[-1]}, so it stays in doubt. The account stays halted and the owner rules on it"
    )
    assert world.state() is _S.IN_DOUBT
    assert world.kinds()[-1] == "in_doubt"


def test_a_rejected_copy_that_differs_is_kept_as_unmatched_before_its_state_is_read() -> None:
    world, name = doubted()
    intent = world.orders[0]
    found = copy(intent, state=BrokerState.REJECTED, qty=intent.qty + 1)
    halt, _ = looked_up(world, name, found)
    assert isinstance(halt, Halt) and "differs in qty" in halt.reason
    assert world.every_kind()[-1] == "unmatched_order"
    assert world.state() is _S.IN_DOUBT


@pytest.mark.parametrize(
    ("state", "filled"),
    [
        (BrokerState.WORKING, 0),
        (BrokerState.FILLED, 2),
        (BrokerState.PENDING_CANCEL, 0),
        (BrokerState.CANCELLED, 0),
        (BrokerState.EXPIRED, 0),
        (BrokerState.EXPIRED, 1),
        (BrokerState.UNKNOWN, 0),
    ],
    ids=["working", "filled", "pending", "cancelled", "expired", "expired in part", "unknown"],
)
def test_a_copy_in_any_other_state_journals_the_ack_alone(state: BrokerState, filled: int) -> None:
    world, name = doubted()
    found = copy(world.orders[0], state=state, filled=Decimal(filled))
    # The list row matches the lookup, so the halt on a row beside a rejected copy stays away.
    settled, _ = looked_up(world, name, found, row=found)
    assert settled.state is _S.ACKNOWLEDGED, settled
    assert isinstance(of(world, name)[-1], AckEntry)


@pytest.mark.parametrize("size", [RAW_LIMIT, RAW_LIMIT + 1], ids=["at the limit", "past it"])
def test_a_rejected_lookups_bytes_are_cut_only_past_the_limit(size: int) -> None:
    world, name = doubted()
    raw = b"x" * size
    settled, _ = looked_up(world, name, copy(world.orders[0], state=BrokerState.REJECTED), raw)
    assert settled.state is _S.REJECTED, settled
    for entry in of(world, name)[-2:]:
        assert (entry.raw, entry.cut) == (raw[:RAW_LIMIT], size > RAW_LIMIT), entry


def test_an_ack_another_writer_appended_under_another_broker_id_halts() -> None:
    world, name = doubted()
    found = copy(world.orders[0], state=BrokerState.REJECTED)
    done: list[int] = []

    def before(number: int, op: str, key: str) -> None:
        tail = world.every_kind()[-2:]
        if not done and op == "create" and key.startswith("journal/") and tail == ["read", "read"]:
            done.append(number)
            world.record(AckEntry(name, "b-2", b"{}", False, CAME))

    world.store.before = before
    halt, keys = looked_up(world, name, found)
    # The journal's `ack` names another order at the broker, so the settle's own is not skipped.
    assert done and isinstance(halt, Halt), halt
    assert f"is an ack of the order {name}, which is Acknowledged" in halt.reason, halt.reason
    assert halt.reason.endswith(f", as {keys[-1]}")
    acks = [r for r in of(world, name) if isinstance(r, AckEntry)]
    assert [a.broker_order_id for a in acks] == ["b-2"]
    assert world.state() is _S.ACKNOWLEDGED


@pytest.mark.parametrize("which", ["ack", "rejected"])
def test_an_entry_another_writer_appended_during_the_settle_is_not_written_again(
    which: str,
) -> None:
    world, name = doubted()
    found = copy(world.orders[0], state=BrokerState.REJECTED)
    raw = b'{"id": "b-1"}'
    theirs = (
        AckEntry(name, "b-1", raw, False, CAME)
        if which == "ack"
        else RejectedEntry(name, REASON, raw, False, CAME)
    )
    # Just before the settle's own append of `which`, as `_appended` reads the journal.
    due = ["read", "read"] if which == "ack" else ["read", "read", "ack"]
    done: list[int] = []

    def before(number: int, op: str, key: str) -> None:
        tail = world.every_kind()[-len(due) :]
        if not done and op == "create" and key.startswith("journal/") and tail == due:
            done.append(number)
            world.record(theirs)

    world.store.before = before
    settled, _ = looked_up(world, name, found, raw)
    assert done and settled.state is _S.REJECTED, settled
    assert [type(r).__name__ for r in of(world, name)].count(type(theirs).__name__) == 1
    assert world.every_kind()[-2:] == ["ack", "rejected"]


def test_a_rejected_entry_the_fold_refuses_halts_naming_the_stored_lookup() -> None:
    world, name = doubted()
    found = copy(world.orders[0], state=BrokerState.REJECTED)
    done: list[int] = []

    def before(number: int, op: str, key: str) -> None:
        # A cancel lands between the two entries, as the kill switch's pass can.
        if not done and op == "create" and world.every_kind()[-1:] == ["ack"]:
            done.append(number)
            world.record(CancelEntry(name, "b-1", 1, world.reader().view().through.seq))

    world.store.before = before
    halt, keys = looked_up(world, name, found)
    assert done and isinstance(halt, Halt), halt
    # The refused number is the one after the cancel another writer took.
    number = world.reader().view().through.seq + 1
    assert halt.reason == (
        f"journal paper-1: entry {number} is a rejected of the order {name}, which is "
        f"CancelSent, as {keys[-1]}"
    )
    assert world.state() is _S.CANCEL_SENT


@pytest.mark.parametrize(
    ("qty", "state", "filled"),
    [
        (2, BrokerState.FILLED, 2),
        (2, BrokerState.FILLED, 0),
        (2, BrokerState.CANCELLED, 0),
        (2, BrokerState.EXPIRED, 0),
        (2, BrokerState.UNKNOWN, 0),
        (2, BrokerState.WORKING, 1),
        (-2, BrokerState.WORKING, -1),
    ],
    ids=[
        "filled",
        "filled with nothing filled",
        "cancelled",
        "expired",
        "in no state the adapter maps",
        "a buy working in part",
        "a sale working in part",
    ],
)
def test_a_rejected_copy_whose_row_shows_a_fill_or_another_state_stays_in_doubt(
    qty: int, state: BrokerState, filled: int
) -> None:
    held = Decimal(2) if qty < 0 else Decimal(0)
    world, name = doubted(World(orders=(order(1, qty),), position=held))
    intent = world.orders[0]
    row = copy(intent, state=state, filled=Decimal(filled))
    halt, keys = looked_up(world, name, copy(intent, state=BrokerState.REJECTED), row=row)
    assert isinstance(halt, Halt), halt
    assert halt.reason == (
        f"the broker's row for {name} shows it {state.value} with {filled} filled, as "
        f"{keys[0]}, and its lookup shows it rejected with nothing filled, as {keys[1]}, so it "
        "stays in doubt. The account stays halted and the owner rules on it"
    )
    assert world.state() is _S.IN_DOUBT
    assert world.kinds()[-1] == "in_doubt"


@pytest.mark.parametrize(
    "state",
    [BrokerState.WORKING, BrokerState.PENDING_CANCEL, BrokerState.REJECTED],
    ids=lambda state: state.value,
)
def test_a_rejected_copy_whose_row_may_come_before_it_journals_rejected(
    state: BrokerState,
) -> None:
    # The broker may reject the order between its list and the lookup.
    world, name = doubted()
    intent = world.orders[0]
    row = copy(intent, state=state)
    settled, _ = looked_up(world, name, copy(intent, state=BrokerState.REJECTED), row=row)
    assert settled.state is _S.REJECTED, settled
    assert [type(r) for r in of(world, name)[-2:]] == [AckEntry, RejectedEntry]


def test_a_store_that_stops_answering_at_the_rejected_is_an_outage() -> None:
    world, name = doubted()

    def before(number: int, op: str, key: str) -> None:
        if op == "create" and key.startswith("journal/") and world.every_kind()[-1:] == ["ack"]:
            raise StoreError(key, "the bucket refused")

    world.store.before = before
    halt, _ = looked_up(world, name, copy(world.orders[0], state=BrokerState.REJECTED))
    # An outage stops the caller's later writes, so it is not turned into a plain halt.
    assert isinstance(halt, Outage), halt
    assert world.state() is _S.ACKNOWLEDGED


# The one rule from a copy's state to an end entry


@pytest.mark.parametrize(
    ("state", "filled", "ends"),
    [
        (BrokerState.REJECTED, 0, RejectedEntry),
        (BrokerState.EXPIRED, 1, ExpiredEntry),
        (BrokerState.REJECTED, -1, None),
        (BrokerState.WORKING, 0, None),
    ],
    ids=["rejected", "expired in part", "rejected with a fill", "working"],
)
def test_sync_and_the_lookup_read_a_copy_through_one_rule(state, filled, ends) -> None:
    # Imported here, so the file's other tests fail at the merge base on their assertions.
    from ithildinruntime.execution.order_path import ended_entry

    world, name = doubted()
    found = copy(world.orders[0], state=state, filled=Decimal(filled))
    made = ended_entry(name, found, b"{}", False, CAME)
    expected = {
        RejectedEntry: RejectedEntry(name, REASON, b"{}", False, CAME),
        ExpiredEntry: ExpiredEntry(name, Decimal(filled), b"{}", False, CAME),
        None: None,
    }
    assert made == expected[ends]
    # Sync reads the same copy to the same entry, and halts where the rule gives none.
    held = replace(world.reader().view().orders[name], broker_order_id="b-1")
    ack = Ack(Outcome.ACCEPTED, "b-1", found, b"{}", CAME)
    if made is None:
        with pytest.raises(Halt, match=f"its lookup says {state.value} with {filled} filled"):
            _end_entry(name, held, ack, "k")
    else:
        assert _end_entry(name, held, ack, "k") == made
