"""#150's items 1 and 2 with #237, and #304: the kill switch's pass, its wait on a held lease,
its page on a cancel left pending past its deadline, and a journal it cannot replay.

Every figure is made up. Each case runs the pass `execution/switch.py` builds
over the simulated broker, with a pair the send stage left resting at the broker,
since its orders are market-on-close orders that rest until the close.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

import pytest

from ithildinruntime.core import (
    BOOK_DIFFERS,
    CANCEL_LIMIT,
    KILL_SWITCH_CANCELS,
    BlobRef,
    BrokerUnavailable,
    Halt,
    Mode,
    OrderState,
    Overdue,
    StoreUnavailable,
    Waiting,
    account_halt_key,
    account_halts_prefix,
    account_lease_key,
    journal_entry_key,
    kill_switch_key,
    order_id,
    sha256_of,
)
from ithildinruntime.core.broker_step import NO_SITE, pulled_step
from ithildinruntime.execution.brokers.faults import CancelFault, Faults
from ithildinruntime.execution.brokers.simulated import SimulatedBroker
from ithildinruntime.execution.lease import Holder, LeaseHeld
from ithildinruntime.execution.order_path import OrderPath
from ithildinruntime.execution.switch import KillSwitch
from ithildinruntime.journal import ReadEntry, SwitchDoneEntry, record_of
from tests.support.journals import plant_body
from tests.support.send_world import CHAN, SendWorld
from tests.support.sim_world import ACCOUNT, DEPLOYMENT, FULL, GLD, USO, after, close_of
from tests.support.watched_broker import watch_cancels

DAYS = [FULL, after(FULL)]
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(DAYS)}, USO: {day: 20 for day in DAYS}}
PAIR = {CHAN: {GLD: 3, USO: -5}}
# Slice 1 decides 20 minutes before the close, so a cancel the pass sends has 2 minutes before
# its deadline, and the cancel cutoff 10 minutes before the close comes later. The account opens
# at the first day's close, so the decision is on the second day.
DECIDED = close_of(after(FULL)) - timedelta(minutes=20)
FIRST, SECOND = order_id(CHAN, DECIDED, 1), order_id(CHAN, DECIDED, 2)


@pytest.fixture(autouse=True, params=["names", "reversed"])
def pass_order(request, monkeypatch) -> str:
    """Each test runs twice, once with the pass's orders in their names' order, once reversed.

    A test with two live legs then holds what it claims whichever leg the pass meets
    first, rather than catching a fault only because the first leg's name sorts first.
    """
    if request.param == "reversed":
        from ithildinruntime.execution import switch as module

        real = module._live_in_order
        monkeypatch.setattr(module, "_live_in_order", lambda view: real(view)[::-1])
    return request.param


def resting(mode: Mode | None = None) -> SendWorld:
    """A pair the send stage sent, each leg acknowledged and resting at the broker.

    `mode` is the account's, which sets the step a page names for a person at the broker.
    """
    made = SendWorld(CLOSES, mode=mode)
    made.ready(DECIDED, PAIR)
    result = made.send_stage()
    assert result.halt is None, result.halt.reason
    assert made.states() == {FIRST: "Acknowledged", SECOND: "Acknowledged"}
    return made


def pull(made: SendWorld, body: bytes = b'{"pulled": "drill"}') -> str:
    """Pull the account's switch, and give the tag its blob carries."""
    made.store.put(kill_switch_key(ACCOUNT), body)
    return made.store.head(kill_switch_key(ACCOUNT)).etag


def switch(made: SendWorld, brokers=None, decisions=None, closed=False) -> KillSwitch:
    return KillSwitch(
        made.account,
        brokers or (lambda at: made.broker()),
        made.store,  # type: ignore[arg-type]
        made.storage(),
        made.clock,  # type: ignore[arg-type]
        decisions=(DECIDED,) if decisions is None else decisions,
        deployment=DEPLOYMENT,
        run=made.run,
        release=made.release,
        config_hashes=dict(made.hashes),
        closed=closed,
    )


def entries(made: SendWorld) -> list[object]:
    return [record_of(entry) for entry in made.account._held().journal.read()]


def spends(stage) -> Halt:
    """A pass whose lost cancel's repeats are spent on a working order halts at once, naming them
    and the broker's console, rather than waiting for the cancel's deadline."""
    with pytest.raises(Halt) as spent:
        stage(lambda: None)
    assert not isinstance(spent.value, Overdue)
    assert "so no more go out" in spent.value.reason
    assert spent.value.reason.endswith("leave the kill switch pulled")
    return spent.value


def passed(stage) -> bool | Halt:
    """One pass's result, or the halt it raised, for a pass that may end either way."""
    try:
        return stage(lambda: None)
    except Halt as halt:
        return halt


def done_entries(made: SendWorld) -> list[SwitchDoneEntry]:
    return [entry for entry in entries(made) if isinstance(entry, SwitchDoneEntry)]


def journaled_first(made: SendWorld, monkeypatch) -> list[str]:
    def before(broker: str) -> None:
        order = made.view().acknowledged(broker)
        assert order is not None and order.entries[-1].kind == "cancel", order

    return watch_cancels(monkeypatch, before)


# Item 2: an absent switch, as every start before the run's stop reads it


def test_an_absent_switch_is_done_and_journals_nothing() -> None:
    made = resting()
    before = len(entries(made))
    assert switch(made)(lambda: None) is True
    assert len(entries(made)) == before
    assert made.states() == {FIRST: "Acknowledged", SECOND: "Acknowledged"}


def test_a_switch_that_cannot_be_read_halts_naming_it_and_cancels_nothing(monkeypatch) -> None:
    made = resting()
    pull(made)

    def refused(key: str):
        raise BrokerUnavailable("head", PermissionError)

    monkeypatch.setattr(made.store, "head", refused)
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    assert halted.value.reason.startswith("kill switch unreadable")
    assert made.states() == {FIRST: "Acknowledged", SECOND: "Acknowledged"}


# Item 1: a pull cancels what rests, journaled first, and journals done


def test_a_pull_cancels_each_resting_order_journaled_first_and_journals_done(monkeypatch) -> None:
    made = resting()
    tag = pull(made)
    calls = journaled_first(made, monkeypatch)
    assert switch(made)(lambda: None) is True
    assert made.states() == {FIRST: "Cancelled", SECOND: "Cancelled"}
    assert len(calls) == 2
    (done,) = done_entries(made)
    assert done.switch == tag
    read = entries(made)[done.read - 1]
    assert isinstance(read, ReadEntry) and read.stage == "execution/switch"
    assert "/execution/switch/" in read.ref.key and "-orders-" in read.ref.key
    assert done.pulled_at == made.store.head(kill_switch_key(ACCOUNT)).stored_at
    assert made.view().switched == {(tag, done.pulled_at): len(entries(made))}


def test_a_second_pass_after_done_journals_nothing_more() -> None:
    made = resting()
    pull(made)
    stage = switch(made)
    assert stage(lambda: None) is True
    before = len(entries(made))
    assert stage(lambda: None) is True
    # One more read is journaled, and no second done entry for the same pull.
    assert len(done_entries(made)) == 1
    assert len(entries(made)) == before + 1


def test_a_failed_list_still_cancels_every_order_the_journal_holds_and_journals_no_done(
    monkeypatch,
) -> None:
    made = resting()
    pull(made)

    def failed(self):
        raise BrokerUnavailable("open_orders", TimeoutError)

    monkeypatch.setattr(SimulatedBroker, "open_orders", failed)
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    assert "the broker's open orders could not be read" in halted.value.reason
    assert made.states() == {FIRST: "Cancelled", SECOND: "Cancelled"}
    assert done_entries(made) == []


def test_an_empty_list_still_cancels_every_order_the_journal_holds(monkeypatch) -> None:
    made = resting()
    pull(made)
    real = SimulatedBroker.open_orders

    emptied: list[int] = []

    def empty(self):
        listed = real(self)
        emptied.append(len(listed.orders))
        return replace(listed, orders=())

    monkeypatch.setattr(SimulatedBroker, "open_orders", empty)
    calls = journaled_first(made, monkeypatch)
    switch(made)(lambda: None)
    # The broker listed both orders, and the read the pass stored holds none.
    assert emptied and emptied[0] == 2
    first = next(e for e in entries(made) if isinstance(e, ReadEntry) and "-orders-" in e.ref.key)
    raw = made.store.get(first.ref.key)
    assert json.loads(raw[raw.index(b"{") :])["body"]["entries"][0]["orders"] == []
    assert len(calls) == 2
    assert made.states() == {FIRST: "Cancelled", SECOND: "Cancelled"}


# tests/test_row_cancel.py holds the cancel of a row the journal does not hold open, #305's.


# #237: a pull that meets the account's lease held waits on it


def test_a_held_lease_ends_the_pass_with_a_wait_that_carries_the_holder_and_taken() -> None:
    made = resting()
    pull(made)
    shared = made.account._held()
    other = Holder("f" * 32 + "-other", release="r0", run=made.run)
    taken = shared.lease.take(other, shared.patience.tries(lambda: None), True, lambda: Halt("x"))
    before = len(entries(made))
    with pytest.raises(Waiting) as waited:
        switch(made)(lambda: None)
    wait = waited.value
    assert wait.key == account_lease_key(ACCOUNT)
    assert wait.holder is not None and wait.holder.startswith(other.handler)
    assert wait.taken == taken.held.lease.taken
    assert wait.seen is not None and wait.seen >= wait.taken
    # A wait comes at a take, before any cancel is journaled.
    assert not any(e.kind == "cancel" for o in made.view().orders.values() for e in o.entries)
    assert len(entries(made)) == before + 1
    # Once the holder lets go, the next pass cancels and journals done.
    shared.lease.release(taken.held, shared.patience.tries(lambda: None))
    assert switch(made)(lambda: None) is True
    assert made.states() == {FIRST: "Cancelled", SECOND: "Cancelled"}


def test_a_pass_after_a_wait_sends_no_cancel_already_journaled(monkeypatch, pass_order) -> None:
    made = resting()
    pull(made)
    shared = made.account._held()
    calls = journaled_first(made, monkeypatch)
    stage = switch(made)
    real = OrderPath.cancel
    taken: list = []

    def cancel_then_hold(path, name, *args, **kwargs):
        outcome = real(path, name, *args, **kwargs)
        if not taken:
            # Another handler takes the lease between the pass's two cancels.
            other = Holder("f" * 32 + "-other")
            tries = shared.patience.tries(lambda: None)
            taken.append(shared.lease.take(other, tries, True, lambda: Halt("x")))
        return outcome

    monkeypatch.setattr(OrderPath, "cancel", cancel_then_hold)
    with pytest.raises(Waiting):
        stage(lambda: None)
    # The leg the pass met first is cancelled, and the other waits on the lease.
    first, second = (FIRST, SECOND) if pass_order == "names" else (SECOND, FIRST)
    assert made.states() == {first: "Cancelled", second: "Acknowledged"}
    shared.lease.release(taken[0].held, shared.patience.tries(lambda: None))
    assert stage(lambda: None) is True
    assert made.states() == {FIRST: "Cancelled", SECOND: "Cancelled"}
    assert sorted(calls) == sorted(set(calls)) and len(calls) == 2


def test_a_lease_left_past_its_expiry_is_taken_over_and_the_pull_served() -> None:
    made = resting()
    pull(made)
    shared = made.account._held()
    other = Holder("f" * 32 + "-dead")
    # The holder took the lease 40 seconds ago and died, so its lease is past expiry and margin.
    now = made.clock.at
    made.clock.at = now - timedelta(seconds=40)
    shared.lease.take(other, shared.patience.tries(lambda: None), True, lambda: Halt("x"))
    made.clock.at = now
    # The takeover journals and alarms, and the cancels still go out.
    assert switch(made)(lambda: None) is True
    assert made.states() == {FIRST: "Cancelled", SECOND: "Cancelled"}
    assert any(type(entry).__name__ == "TakeoverEntry" for entry in entries(made))


def test_a_send_that_finds_the_lease_held_keeps_its_halt() -> None:
    """Ruling 1: a send keeps #148's halt, and only the switch's pass waits."""
    made = SendWorld(CLOSES)
    made.ready(DECIDED, PAIR)
    shared = made.account._held()
    other = Holder("f" * 32 + "-other")
    shared.lease.take(other, shared.patience.tries(lambda: None), False, lambda: Halt("x"))
    result = made.send_attempt()
    assert result.halt is not None and "the account's lease is held by" in result.halt.reason
    assert made.states() == {FIRST: "Abandoned", SECOND: "Abandoned"}


def test_no_broker_halts_the_pass_naming_the_console() -> None:
    made = resting()
    pull(made)
    with pytest.raises(Halt) as halted:
        switch(made, Halt("no broker is built on shadow"))(lambda: None)
    assert "no broker is built on shadow" in halted.value.reason
    assert "at the broker's own site" in halted.value.reason
    assert made.states() == {FIRST: "Acknowledged", SECOND: "Acknowledged"}


@pytest.mark.parametrize("mode", [Mode.PAPER, Mode.SHADOW])
def test_a_halt_of_the_pass_names_no_site_on_shadow_and_the_console_elsewhere(mode: Mode) -> None:
    """Shadow's simulated broker has no site, so the halt's step at the broker is `NO_SITE`."""
    made = resting(mode)
    pull(made)
    with pytest.raises(Halt) as halted:
        switch(made, Halt("no broker is built"))(lambda: None)
    reason = halted.value.reason
    assert "no broker is built" in reason
    if mode is Mode.SHADOW:
        assert reason.endswith(NO_SITE[0].upper() + NO_SITE[1:])
        assert "at the broker's own site" not in reason
    else:
        assert reason.endswith("at the broker's own site, and leave the kill switch pulled")
        assert NO_SITE[1:] not in reason


# A weekday market holiday's run, whose plan holds ping-only entries and no decision


def no_broker(at):
    raise AssertionError("a pass on a plan with no decision builds no broker")


def test_a_holidays_pass_reads_a_pull_already_done_as_done_and_journals_nothing() -> None:
    """A switch left pulled after a session's pass, as a rollback leaves it, pages nothing."""
    made = resting()
    pull(made)
    assert switch(made)(lambda: None) is True
    before = len(entries(made))
    assert switch(made, no_broker, decisions=(), closed=True)(lambda: None) is True
    assert len(entries(made)) == before


def test_a_holidays_pass_halts_on_a_pull_not_yet_done() -> None:
    """With no order open, only the pull's missing done entry keeps the pass from done."""
    made = SendWorld(CLOSES)
    assert not made.view().live
    pull(made)
    with pytest.raises(Halt) as halted:
        switch(made, no_broker, decisions=(), closed=True)(lambda: None)
    assert "the run's plan holds no decision, on a weekday market holiday" in halted.value.reason
    assert "at the broker's own site" in halted.value.reason
    assert done_entries(made) == []


def test_a_holidays_pass_halts_where_an_order_is_open_after_the_pull_was_done(
    monkeypatch,
) -> None:
    from ithildinruntime.execution.account import Account

    made = resting()
    pull(made)
    assert switch(made)(lambda: None) is True
    real = Account.view
    order = made.view().orders[FIRST]

    def with_one_sending(self, report):
        view = real(self, report)
        sending = replace(order, state=OrderState.SENDING, broker_order_id=None)
        return replace(view, live={**view.live, FIRST: sending})

    monkeypatch.setattr(Account, "view", with_one_sending)
    with pytest.raises(Halt) as halted:
        switch(made, no_broker, decisions=(), closed=True)(lambda: None)
    assert "the run's plan holds no decision" in halted.value.reason


def test_a_holidays_pass_halts_on_a_second_pull_after_the_first_was_done() -> None:
    made = resting()
    pull(made)
    assert switch(made)(lambda: None) is True
    pull(made, b'{"pulled": "again"}')
    with pytest.raises(Halt) as halted:
        switch(made, no_broker, decisions=(), closed=True)(lambda: None)
    assert "the run's plan holds no decision" in halted.value.reason


def test_a_closed_days_pass_with_a_decision_reads_the_broker_and_takes_no_shortcut() -> None:
    """The shortcut needs both a day with no session and a plan with no decision."""
    made = resting()
    pull(made)
    assert switch(made)(lambda: None) is True
    before = len(entries(made))
    assert switch(made, closed=True)(lambda: None) is True
    # The pass read the broker again, which journals one more read.
    assert len(entries(made)) == before + 1


def test_an_open_days_pass_with_no_decision_halts_on_a_pull_already_done() -> None:
    """An open day whose plan holds no decision trades, so a pull already done still halts."""
    made = resting()
    pull(made)
    assert switch(made)(lambda: None) is True
    with pytest.raises(Halt) as halted:
        switch(made, no_broker, decisions=(), closed=False)(lambda: None)
    assert "the run's plan holds no decision, on an open day" in halted.value.reason
    assert "at the broker's own site" in halted.value.reason


def faulted(fault) -> SendWorld:
    """A resting pair whose first leg's cancel meets `fault` at the simulated broker."""
    made = SendWorld(CLOSES, faults=Faults(cancels={FIRST: fault}))
    made.ready(DECIDED, PAIR)
    assert made.send_stage().halt is None
    return made


def test_a_cancel_whose_answer_is_lost_is_looked_up_and_the_pass_is_done() -> None:
    from ithildinruntime.core import SWITCH_STAGE, OrdersRead, decode_output

    made = faulted(CancelFault.LOSE_ANSWER)
    pull(made)
    assert switch(made)(lambda: None) is True
    assert made.states() == {FIRST: "Cancelled", SECOND: "Cancelled"}
    assert len(done_entries(made)) == 1
    # The lookup is stored and named in the header of the read the pass stores after it.
    reads = [
        e.ref.key for e in entries(made) if isinstance(e, ReadEntry) and e.stage == SWITCH_STAGE
    ]
    (lookup,) = [key for key in reads if "-lookup-" in key]
    after = [key for key in reads if "-orders-" in key and reads.index(key) > reads.index(lookup)]
    stored = decode_output(made.storage().read_blob(after[0]), OrdersRead)
    assert lookup in stored.header.inputs


@pytest.mark.parametrize(("halts", "other"), [("sim-o-1", SECOND), ("sim-o-2", FIRST)])
def test_one_orders_lookup_that_halts_leaves_the_next_orders_lookup_running(
    monkeypatch, halts, other
) -> None:
    """A lookup that halts is the pass's fault, and the pass looks the other order up still.

    Each leg in turn is the one whose lookup halts, so whichever order the pass looks
    the legs up in, one case looks the other leg up after the halt.
    """
    from ithildinruntime.core import Ack, Outcome

    made = SendWorld(
        CLOSES,
        faults=Faults(cancels={FIRST: CancelFault.LOSE_REQUEST, SECOND: CancelFault.LOSE_REQUEST}),
    )
    made.ready(DECIDED, PAIR)
    assert made.send_stage().halt is None
    pull(made)
    stage = switch(made)
    spends(stage)
    assert {made.view().orders[n].state for n in (FIRST, SECOND)} == {OrderState.CANCEL_SENT}
    # The broker now cancels both where the platform cannot see it, and loses one.
    sim = made.broker()
    sim._faults = replace(sim._faults, cancels={})
    sim.cancel("sim-o-1")
    sim.cancel("sim-o-2")
    real = SimulatedBroker.lookup

    def lookup(self, broker_order_id):
        if broker_order_id == halts:
            return Ack(Outcome.NOT_FOUND, None, None, b"{}", DECIDED)
        return real(self, broker_order_id)

    monkeypatch.setattr(SimulatedBroker, "lookup", lookup)
    with pytest.raises(Halt) as halted:
        stage(lambda: None)
    assert halted.value.reason.startswith("the kill switch's cancels are not done")
    assert f"the broker's {halts}, is answered with no such order" in halted.value.reason
    assert made.view().orders[other].state is OrderState.CANCELLED


def test_the_switch_and_a_sync_look_up_one_order_and_journal_one_end(monkeypatch) -> None:
    """Both look one cancel up, and each lookup is stored in its own stage's folder alone.

    A sync's lookup of the order lands while the pass's own lookup of it is out, so the
    sync journals the order's end first and the pass's answer journals nothing more.
    """
    from ithildinruntime.core import SEND_STAGE, StageKind, StageRun
    from ithildinruntime.execution.sync import keeper
    from ithildinruntime.journal import CancelledEntry

    made = faulted(CancelFault.LOSE_REQUEST)
    pull(made)
    stage = switch(made)
    spends(stage)
    # The broker now cancels the order where the platform cannot see it.
    sim = made.broker()
    sim._faults = replace(sim._faults, cancels={})
    sim.cancel("sim-o-1")
    run = StageRun(
        made.storage(),
        format=1,
        stage=SEND_STAGE,
        kind=StageKind.CAPTURING,
        deployment=DEPLOYMENT,
        run=made.run,
        release=made.release,
        config_hashes=dict(made.hashes),
    )
    decision = run.decision(DECIDED, lambda: None)
    keep = keeper(decision, DEPLOYMENT, made.run, SEND_STAGE, DECIDED)
    real = SimulatedBroker.lookup
    calls: list[str] = []

    def lookup(self, broker_order_id):
        calls.append(broker_order_id)
        if len(calls) == 1:
            path = made.account.path(made.broker(), lambda: None)
            state, _ = path.cancel_lookup(FIRST, keep.quietly, SEND_STAGE, DECIDED)
            assert state is OrderState.CANCELLED
        return real(self, broker_order_id)

    monkeypatch.setattr(SimulatedBroker, "lookup", lookup)
    assert stage(lambda: None) is True
    assert len(calls) == 2
    ends = [e for e in entries(made) if isinstance(e, CancelledEntry)]
    assert [e.client_order_id for e in ends].count(FIRST) == 1
    reads = [e for e in entries(made) if isinstance(e, ReadEntry) and "lookup-" in e.ref.key]
    # The first pass looked the lost cancel up after each of its 3 cancels, and the second pass
    # and the sync once each.
    assert len(reads) == KILL_SWITCH_CANCELS + 2
    mine = [r.ref for r in reads if r.stage == SEND_STAGE]
    assert all("/execution/switch/" in r.ref.key for r in reads if r.stage != SEND_STAGE)
    # The sync names its own lookup alone, whichever lookups it is handed.
    keep.listed([r.ref for r in reads])
    assert decision._captures == tuple(mine)


@pytest.mark.parametrize("step", [0, 1])
def test_a_cancel_left_pending_pages_once_spent_and_again_only_past_its_deadline(
    monkeypatch, step
) -> None:
    """#304 item 1, with #310: a lost cancel pages once its repeats are spent, then only late."""
    made = faulted(CancelFault.LOSE_REQUEST)
    pull(made)
    stage = switch(made)
    calls = watch_cancels(monkeypatch)
    sent = made.clock.at
    # The first leg's cancel never reached the broker, and its lookup shows it working.
    spends(stage)
    assert made.view().orders[FIRST].state is OrderState.CANCEL_SENT
    assert made.view().orders[FIRST].cancel_at == sent
    assert done_entries(made) == []
    made.clock.at = sent + CANCEL_LIMIT + timedelta(microseconds=step)
    if not step:
        # At the deadline itself the pass is still owed again, with no new fault and no page.
        assert stage(lambda: None) is False
    else:
        with pytest.raises(Overdue) as late:
            stage(lambda: None)
        ((name, reason),) = late.value.late
        assert name == FIRST and late.value.fault is None
        assert reason.startswith(
            f"the cancel of {FIRST}, the broker's sim-o-1, which the kill switch's pass waits on,"
        )
        assert f"pending since {sent:%Y-%m-%d %H:%M:%S} UTC" in reason
        assert f"deadline of {sent + CANCEL_LIMIT:%Y-%m-%d %H:%M:%S} UTC" in reason
        # The supervisor's step under a pulled switch, from the one function both pages read.
        assert pulled_step("sim-o-1 to buy 3 GLD") in reason
        assert "leave the kill switch pulled" in reason
        assert reason.endswith(
            f"cancel cutoff is {close_of(after(FULL)) - timedelta(minutes=10):%Y-%m-%d %H:%M} UTC"
        )
    # The first pass sent the cancel again after each lookup that showed the order working, up to
    # the limit, and no later pass sends it again.
    assert calls.count("sim-o-1") == KILL_SWITCH_CANCELS


@pytest.mark.parametrize("shows", ["working", "pending_cancel", "a failed lookup"])
def test_a_lost_cancel_goes_again_only_where_its_lookup_shows_the_order_working(
    monkeypatch, shows
) -> None:
    """#310 items 4 and 9: a lookup's copy that shows a cancel pending, or none, sends nothing.

    The simulated broker never answers `pending_cancel`, so the lookup's copy is changed
    to say it, as a broker that took the cancel would.
    """
    from ithildinruntime.core import BrokerState

    made = faulted(CancelFault.LOSE_REQUEST)
    pull(made)
    real = SimulatedBroker.lookup

    def lookup(self, broker_order_id):
        if shows == "a failed lookup":
            raise BrokerUnavailable("lookup", TimeoutError)
        ack = real(self, broker_order_id)
        if shows == "pending_cancel" and ack.order is not None:
            return replace(ack, order=replace(ack.order, state=BrokerState.PENDING_CANCEL))
        return ack

    monkeypatch.setattr(SimulatedBroker, "lookup", lookup)
    calls = watch_cancels(monkeypatch)
    result = passed(switch(made))
    # Repeats spent on a working order page at once, and any other answer is left to the deadline.
    if shows == "working":
        assert isinstance(result, Halt) and "so no more go out" in result.reason
    else:
        assert result is False
    view = made.view()
    order = view.orders[FIRST]
    assert order.state is OrderState.CANCEL_SENT
    cancels = [e.seq for e in order.entries if e.kind == "cancel"]
    if shows != "working":
        assert calls.count("sim-o-1") == 1 and len(cancels) == 1
        return
    assert calls.count("sim-o-1") == len(cancels) == KILL_SWITCH_CANCELS
    # Each repeat names as its cause the switch's lookup stored after the cancel before it.
    for before, again in zip(cancels, cancels[1:], strict=False):
        cause = view.causes[again]
        assert before < cause < again
        assert "-lookup-" in view.reads[cause].ref.key
    # The repeats keep the first cancel's clock, so its deadline pages as it would have.
    assert order.cancel_at == made.clock.at


def test_the_limit_is_the_owners_written_number() -> None:
    """The owner ruled on 2026-11-30 that the kill switch sends one order at most 3 cancels a
    pull, so a change to the number is a change to this test as well.

    https://github.com/l3a0/ithildin-runtime/issues/310#issuecomment-7300413082
    """
    assert KILL_SWITCH_CANCELS == 3


def test_a_repeat_the_journal_does_not_take_is_not_sent(monkeypatch) -> None:
    """A lost cancel's repeat is journaled before it is sent, so one the store refuses never goes.

    The first cancel went out, so the outage says so, and the journal holds one cancel.
    """
    from ithildinruntime.core import SWITCH_STAGE
    from ithildinruntime.execution.order_path import Outage
    from ithildinruntime.journal import CancelEntry

    made = faulted(CancelFault.LOSE_REQUEST)
    path = made.account.path(made.broker(), lambda: None)
    keep = lambda found: BlobRef("unused", "0" * 64)  # noqa: E731
    calls = watch_cancels(monkeypatch)

    def before(number: int, op: str, key: str) -> None:
        # The first cancel's lookup is stored and its read journaled, so the next entry is the
        # repeat's cancel, which the store refuses on every try.
        if op == "create" and key.startswith("journal/"):
            if made.kinds()[-2:] == ["cancel_answer", "read"]:
                raise StoreUnavailable(key, "the store's own text")

    made.store.before = before
    with pytest.raises(Outage) as out:
        path.cancel(FIRST, made.view().through.seq, keep, SWITCH_STAGE, DECIDED, repeat=True)
    made.store.before = lambda number, op, key: None
    assert out.value.after_call is True
    assert f"the repeat of the cancel of {FIRST} was not stored" in out.value.reason
    assert calls == ["sim-o-1"]
    mine = [e for e in entries(made) if isinstance(e, CancelEntry) and e.client_order_id == FIRST]
    assert len(mine) == 1


def test_a_lost_cancel_stops_at_the_limit_while_every_read_of_the_broker_fails(monkeypatch) -> None:
    """Round 1 of PR #366's review: the limit binds a lost cancel's repeats with no read standing.

    The first cancel names no read of the pull, so it counts for none, and each repeat names
    the pull's own lookup, which counts. One call of the order path also sends no more than
    the limit, so the pass ends with the order sent at most one cancel past it.
    """

    def failed(self):
        raise BrokerUnavailable("open_orders", TimeoutError)

    from ithildinruntime.journal import CancelEntry

    made = faulted(CancelFault.LOSE_REQUEST)
    pull(made)
    monkeypatch.setattr(SimulatedBroker, "open_orders", failed)
    calls = watch_cancels(monkeypatch)
    stage = switch(made)
    for _ in range(2):
        with pytest.raises(Halt) as halted:
            stage(lambda: None)
        assert "the broker's open orders could not be read" in halted.value.reason
        assert "raised" not in halted.value.reason
    # The first cancel counts for none, so the call's own bound is what stops it at the limit.
    assert calls.count("sim-o-1") == KILL_SWITCH_CANCELS
    mine = [e for e in entries(made) if isinstance(e, CancelEntry) and e.client_order_id == FIRST]
    assert len(mine) == KILL_SWITCH_CANCELS


def test_the_pulls_count_stops_a_lost_cancel_before_the_calls_own_bound(monkeypatch) -> None:
    """Round 2 of PR #366's review: the count, asked before the no-read rule, binds on its own.

    The switch's limit is lowered to 1 here, so only the count can stop the repeats before the
    order path's own bound of 3 sends: the first cancel counts for none, and its one repeat
    names the pull's lookup.
    """
    from ithildinruntime.execution import switch as module

    def failed(self):
        raise BrokerUnavailable("open_orders", TimeoutError)

    made = faulted(CancelFault.LOSE_REQUEST)
    pull(made)
    monkeypatch.setattr(SimulatedBroker, "open_orders", failed)
    monkeypatch.setattr(module, "KILL_SWITCH_CANCELS", 1)
    calls = watch_cancels(monkeypatch)
    passed(switch(made))
    assert calls.count("sim-o-1") == 2


def test_one_call_sends_no_more_than_the_limit_whatever_its_rule_allows(monkeypatch) -> None:
    """Round 2 of PR #366's review: the order path's own bound, with a caller's rule that allows
    every repeat."""
    from itertools import count

    from ithildinruntime.core import SWITCH_STAGE

    made = faulted(CancelFault.LOSE_REQUEST)
    path = made.account.path(made.broker(), lambda: None)
    numbers = count(1)

    def keep(found):
        return BlobRef(f"runs/x/{SWITCH_STAGE}/lookup-{next(numbers)}.json", "0" * 64)

    calls = watch_cancels(monkeypatch)
    outcome = path.cancel(
        FIRST,
        made.view().through.seq,
        keep,
        SWITCH_STAGE,
        DECIDED,
        ruled_out=lambda view, order: None,
        repeat=True,
    )
    assert calls == ["sim-o-1"] * KILL_SWITCH_CANCELS
    assert outcome.spent is True
    assert f"the kill switch has sent {KILL_SWITCH_CANCELS} cancels of {FIRST} in one call" in (
        outcome.said
    )


def test_a_lost_cancel_the_pulls_count_stops_pages_at_once(monkeypatch) -> None:
    """Round 3 of PR #366's review: the count, not the call's own bound, can spend the repeats.

    Two refusals count toward the pull, so the third cancel's answer is lost, its lookup shows
    the order working, and the count stops the repeat, which pages at once.
    """
    made = faulted(CancelFault.REFUSE)
    pull(made)
    calls = watch_cancels(monkeypatch)
    for _ in range(KILL_SWITCH_CANCELS - 1):
        assert switch(made)(lambda: None) is False
    made.faults = Faults(cancels={FIRST: CancelFault.LOSE_REQUEST})
    spent = spends(switch(made))
    assert calls.count("sim-o-1") == KILL_SWITCH_CANCELS
    assert f"the kill switch has sent {KILL_SWITCH_CANCELS} cancels of {FIRST}" in spent.reason


def test_a_repeat_stopped_by_anything_but_the_limit_pages_nothing_at_once(monkeypatch) -> None:
    """Round 3 of PR #366's review: an order that ended, or a cancel of its id still pending,
    between the lookup and the repeat is no spent limit, so the pass pages nothing at once."""
    made = faulted(CancelFault.LOSE_REQUEST)
    pull(made)

    def ended(path, name, read, ruled_out):
        return f"the order {name} is Filled, so its cancel is not sent again", False

    monkeypatch.setattr(OrderPath, "_again", ended)
    calls = watch_cancels(monkeypatch)
    assert switch(made)(lambda: None) is False
    assert calls.count("sim-o-1") == 1


def test_a_journal_read_that_fails_after_a_refusal_leaves_the_next_cancel_going(
    monkeypatch, pass_order
) -> None:
    """Round 3 of PR #366's review: the read that decides whether a refusal pages joins the
    pass's faults, so the other leg is still cancelled in the same pass."""
    made = faulted(CancelFault.REFUSE)
    pull(made)
    real = made.account.view
    failed: list[bool] = []

    def view(report):
        if not failed and made.kinds()[-1:] == ["cancel_refused"]:
            failed.append(True)
            raise Halt("the journal could not be read: a probe")
        return real(report)

    monkeypatch.setattr(made.account, "view", view)
    calls = watch_cancels(monkeypatch)
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    assert failed
    assert sorted(calls) == ["sim-o-1", "sim-o-2"]
    assert made.states()[SECOND] == "Cancelled"
    assert f"the cancel of {FIRST}, the broker's sim-o-1, was refused" in halted.value.reason
    assert "the journal could not be read: a probe" in halted.value.reason
    assert "raised" not in halted.value.reason


def test_a_refusal_below_the_limit_still_names_what_its_call_joined(monkeypatch) -> None:
    """Round 3 of PR #366's review: a settle that fails inside the refused cancel's call pages,
    though the refusal itself waits for the next pass."""
    from ithildinruntime.execution.order_path import Shared

    made = faulted(CancelFault.REFUSE)
    pull(made)
    real_cancel, real_settle = OrderPath.cancel, Shared.settle
    armed: list[bool] = []

    def cancel(path, name, *args, **kwargs):
        if name == FIRST:
            armed.append(True)
        return real_cancel(path, name, *args, **kwargs)

    def settle(shared, report):
        if armed and armed.pop():
            raise Halt("the journal still does not take a probe's entry")
        return real_settle(shared, report)

    monkeypatch.setattr(OrderPath, "cancel", cancel)
    monkeypatch.setattr(Shared, "settle", settle)
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    assert "the journal still does not take a probe's entry" in halted.value.reason
    assert "was refused" not in halted.value.reason


def test_a_fill_after_a_refusal_leaves_it_the_newest_move() -> None:
    """Round 2 of PR #366's review: a fill journaled after a refusal does not make it page early."""
    from ithildinruntime.core import OrderEntry
    from ithildinruntime.execution.switch import _refused_last

    made = resting()
    order = made.view().orders[FIRST]
    refused = (OrderEntry(90, "cancel"), OrderEntry(91, "cancel_refused"))
    assert _refused_last(replace(order, entries=(*order.entries, *refused)))
    filled = (*order.entries, *refused, OrderEntry(92, "fill"))
    assert _refused_last(replace(order, entries=filled))
    again = (*order.entries, *refused, OrderEntry(93, "cancel"))
    assert not _refused_last(replace(order, entries=again))


@pytest.mark.parametrize("step", [0, 1])
def test_a_cancel_sent_near_the_cutoff_pages_at_the_cutoff(step) -> None:
    """The deadline is the earlier of 2 minutes and the cancel cutoff, 10 minutes before close."""
    made = faulted(CancelFault.LOSE_REQUEST)
    cutoff = close_of(after(FULL)) - timedelta(minutes=10)
    made.clock.at = cutoff - timedelta(minutes=1)
    pull(made)
    stage = switch(made)
    spends(stage)
    made.clock.at = cutoff + timedelta(microseconds=step)
    if not step:
        assert stage(lambda: None) is False
        return
    with pytest.raises(Overdue) as late:
        stage(lambda: None)
    ((name, reason),) = late.value.late
    assert name == FIRST
    assert f"deadline of {cutoff:%Y-%m-%d %H:%M:%S} UTC" in reason


@pytest.mark.parametrize("unread", [False, True], ids=["read", "unread"])
@pytest.mark.parametrize("step", [0, 1])
def test_a_late_cancel_pages_while_the_pass_waits_on_a_held_lease(
    monkeypatch, pass_order, step, unread
) -> None:
    """A lease another holder keeps does not hold a late cancel's page back.

    The cancel of the leg the pass meets first is lost, and another holder then
    takes the account's lease, so the pass waits on it before it reaches the
    other leg. That first pass spent the lost cancel's repeats, and #327 item 1
    pages that fault beside the wait. At the deadline the wait is all the pass
    raises where it met no fault, and a fault it met, such as a broker that
    could not list its open orders, pages beside the wait. Past it the late
    cancel pages too, each carrying the wait so the loop wakes the pass as a
    wait.
    """
    first, second = (FIRST, SECOND) if pass_order == "names" else (SECOND, FIRST)
    made = SendWorld(CLOSES, faults=Faults(cancels={first: CancelFault.LOSE_REQUEST}))
    made.ready(DECIDED, PAIR)
    assert made.send_stage().halt is None
    pull(made)
    shared = made.account._held()
    stage = switch(made)
    real = OrderPath.cancel
    sent = made.clock.at

    def hold(name: str):
        other = Holder("f" * 32 + f"-{name}")
        tries = shared.patience.tries(lambda: None)
        return shared.lease.take(other, tries, True, lambda: Halt("held"))

    def cancel_then_hold(path, name, *args, **kwargs):
        outcome = real(path, name, *args, **kwargs)
        hold("other")
        return outcome

    monkeypatch.setattr(OrderPath, "cancel", cancel_then_hold)
    with pytest.raises(Overdue) as spent:
        stage(lambda: None)
    monkeypatch.setattr(OrderPath, "cancel", real)
    assert spent.value.late == ()
    assert spent.value.fault is not None
    assert spent.value.fault.startswith("the kill switch's cancels are not done: ")
    assert f"cancels of {first}" in spent.value.fault
    assert "so no more go out" in spent.value.fault
    assert spent.value.fault.endswith("leave the kill switch pulled")
    assert spent.value.waiting is not None
    assert spent.value.waiting.key == account_lease_key(ACCOUNT)
    assert made.states() == {first: "CancelSent", second: "Acknowledged"}
    # The other holder is live, and holds the lease again as the clock reaches the deadline.
    made.clock.at = sent + CANCEL_LIMIT + timedelta(microseconds=step)
    hold("again")
    if unread:

        def failed(self):
            raise BrokerUnavailable("open_orders", TimeoutError)

        monkeypatch.setattr(SimulatedBroker, "open_orders", failed)
    if not step and not unread:
        with pytest.raises(Waiting):
            stage(lambda: None)
        return
    with pytest.raises(Overdue) as late:
        stage(lambda: None)
    if step:
        ((name, reason),) = late.value.late
        assert name == first and reason.startswith(f"the cancel of {first},")
    else:
        assert late.value.late == ()
    fault = late.value.fault
    if unread:
        assert fault is not None
        assert fault.startswith(
            "the kill switch's cancels are not done: the broker's open orders could not be read"
        )
        assert fault.endswith("leave the kill switch pulled")
    else:
        assert fault is None
    waited = late.value.waiting
    assert waited is not None and waited.key == account_lease_key(ACCOUNT)
    assert waited.reason.startswith(f"the kill switch's cancel of {second} waits on the account's")
    assert made.states() == {first: "CancelSent", second: "Acknowledged"}


@pytest.mark.parametrize("mode", [Mode.PAPER, Mode.SHADOW])
def test_a_refusal_that_spends_the_limit_pages_while_the_pass_waits_on_a_held_lease(
    monkeypatch, pass_order, mode: Mode
) -> None:
    """#327 item 1: the pass whose refused cancel spends the limit pages it beside the wait.

    The broker refuses every cancel of the leg the pass meets first, and another holder
    takes the account's lease after each, so the pass waits before it reaches the other
    leg. Below the limit a refusal is no fault, so the wait is all the pass raises. The
    page's step is the account's, so on shadow it names no broker's site.
    """
    first, second = (FIRST, SECOND) if pass_order == "names" else (SECOND, FIRST)
    made = SendWorld(CLOSES, mode=mode, faults=Faults(cancels={first: CancelFault.REFUSE}))
    made.ready(DECIDED, PAIR)
    assert made.send_stage().halt is None
    pull(made)
    shared = made.account._held()
    real = OrderPath.cancel
    taken: list = []

    def cancel_then_hold(path, name, *args, **kwargs):
        outcome = real(path, name, *args, **kwargs)
        other = Holder("f" * 32 + "-other")
        tries = shared.patience.tries(lambda: None)
        taken.append(shared.lease.take(other, tries, True, lambda: Halt("held")))
        return outcome

    monkeypatch.setattr(OrderPath, "cancel", cancel_then_hold)
    for _ in range(1, KILL_SWITCH_CANCELS):
        with pytest.raises(Waiting):
            switch(made)(lambda: None)
        shared.lease.release(taken.pop().held, shared.patience.tries(lambda: None))
    with pytest.raises(Overdue) as spent:
        switch(made)(lambda: None)
    assert spent.value.late == ()
    fault = spent.value.fault
    assert fault is not None
    assert fault.startswith("the kill switch's cancels are not done: ")
    assert f"the cancel of {first}" in fault and "was refused" in fault
    assert f"the kill switch has sent {KILL_SWITCH_CANCELS} cancels of {first}" in fault
    if mode is Mode.SHADOW:
        assert fault.endswith(NO_SITE[0].upper() + NO_SITE[1:])
    else:
        assert fault.endswith("at the broker's own site, and leave the kill switch pulled")
    waited = spent.value.waiting
    assert waited is not None and waited.key == account_lease_key(ACCOUNT)
    assert waited.reason.startswith(f"the kill switch's cancel of {second} waits on the account's")
    assert made.states() == {first: "Acknowledged", second: "Acknowledged"}


def test_each_fault_met_before_a_wait_pages_beside_it(monkeypatch) -> None:
    """#327 item 1: a failed settle and a failed read of the broker's open orders, both met
    before a take that finds the lease held, each page in the one `Overdue` that carries the
    wait, with no late piece."""
    from ithildinruntime.execution.account import Account

    made = resting()
    pull(made)
    shared = made.account._held()
    other = Holder("f" * 32 + "-other")
    shared.lease.take(other, shared.patience.tries(lambda: None), True, lambda: Halt("held"))

    def owed(self, report, *, stop=False):
        raise Halt("an answer the journal owes was not stored")

    def failed(self):
        raise BrokerUnavailable("open_orders", TimeoutError)

    monkeypatch.setattr(Account, "settle", owed)
    monkeypatch.setattr(SimulatedBroker, "open_orders", failed)
    with pytest.raises(Overdue) as waits:
        switch(made)(lambda: None)
    assert waits.value.late == ()
    fault = waits.value.fault
    assert fault is not None
    assert fault.startswith("the kill switch's cancels are not done: ")
    assert "an answer the journal owes was not stored" in fault
    assert "the broker's open orders could not be read" in fault
    assert fault.endswith("leave the kill switch pulled")
    waited = waits.value.waiting
    assert waited is not None and waited.key == account_lease_key(ACCOUNT)
    assert made.states() == {FIRST: "Acknowledged", SECOND: "Acknowledged"}


def test_a_wait_with_nothing_late_reads_the_journal_no_more(monkeypatch) -> None:
    """#327 item 2: the journal is read again at a wait only where a cancel was late, so a read
    that would fail there turns no plain wait into a page."""
    made = resting()
    pull(made)
    shared = made.account._held()
    real = OrderPath.cancel
    armed: list[bool] = []

    def cancel_then_hold(path, name, *args, **kwargs):
        try:
            outcome = real(path, name, *args, **kwargs)
        except LeaseHeld:
            armed.append(True)
            raise
        other = Holder("f" * 32 + "-other")
        shared.lease.take(other, shared.patience.tries(lambda: None), True, lambda: Halt("x"))
        return outcome

    real_view = made.account.view

    def view(report):
        if armed:
            raise Halt("the journal could not be read: a probe")
        return real_view(report)

    monkeypatch.setattr(OrderPath, "cancel", cancel_then_hold)
    monkeypatch.setattr(made.account, "view", view)
    with pytest.raises(Waiting):
        switch(made)(lambda: None)
    assert armed


def test_a_late_cancel_the_holder_settled_before_the_wait_pages_nothing(
    monkeypatch, pass_order
) -> None:
    """#327 item 2: a late cancel is judged on the journal as it stands when the pass waits.

    The pass reads the late order before its cancels, and the lease's holder settles it
    as cancelled before the take that waits, so the wait is all the pass raises.
    """
    first, second = (FIRST, SECOND) if pass_order == "names" else (SECOND, FIRST)
    made = SendWorld(CLOSES, faults=Faults(cancels={first: CancelFault.LOSE_REQUEST}))
    made.ready(DECIDED, PAIR)
    assert made.send_stage().halt is None
    pull(made)
    shared = made.account._held()
    stage = switch(made)
    sent = made.clock.at
    real = OrderPath.cancel
    tries = lambda: shared.patience.tries(lambda: None)  # noqa: E731
    holder = Holder("f" * 32 + "-other")
    held: list = []

    def cancel_then_hold(path, name, *args, **kwargs):
        outcome = real(path, name, *args, **kwargs)
        held.append(shared.lease.take(holder, tries(), True, lambda: Halt("held")))
        return outcome

    monkeypatch.setattr(OrderPath, "cancel", cancel_then_hold)
    with pytest.raises(Overdue):
        stage(lambda: None)
    assert made.states() == {first: "CancelSent", second: "Acknowledged"}
    made.clock.at = sent + CANCEL_LIMIT + timedelta(seconds=1)
    # The broker cancels the order where the platform cannot see it, and the lease's holder
    # looks it up and journals its end before the pass's take of the other leg.
    sim = made.broker()
    sim._faults = replace(sim._faults, cancels={})
    sim.cancel("sim-o-1" if first == FIRST else "sim-o-2")
    keep = lambda found: BlobRef("unused", "0" * 64)  # noqa: E731

    def settle_then_cancel(path, name, *args, **kwargs):
        if name == second:
            shared.lease.release(held.pop().held, tries())
            other = made.account.path(made.broker(), lambda: None)
            state, _ = other.cancel_lookup(first, keep, "execution/send", DECIDED)
            assert state is OrderState.CANCELLED
            held.append(shared.lease.take(holder, tries(), True, lambda: Halt("held")))
        return real(path, name, *args, **kwargs)

    monkeypatch.setattr(OrderPath, "cancel", settle_then_cancel)
    with pytest.raises(Waiting):
        stage(lambda: None)
    assert made.states() == {first: "Cancelled", second: "Acknowledged"}


@pytest.mark.parametrize("mode", [Mode.PAPER, Mode.SHADOW])
def test_a_failed_second_read_still_pages_the_late_cancel_and_its_fault(
    monkeypatch, pass_order, mode: Mode
) -> None:
    """#327 item 2: a journal read again in the wait branch that fails joins the faults, and the
    late cancel the earlier view holds still pages, carrying the wait, with the account's step,
    which on shadow names no broker's site."""
    first, second = (FIRST, SECOND) if pass_order == "names" else (SECOND, FIRST)
    made = SendWorld(CLOSES, mode=mode, faults=Faults(cancels={first: CancelFault.LOSE_REQUEST}))
    made.ready(DECIDED, PAIR)
    assert made.send_stage().halt is None
    pull(made)
    shared = made.account._held()
    stage = switch(made)
    sent = made.clock.at
    real = OrderPath.cancel
    holder = Holder("f" * 32 + "-other")
    armed: list[bool] = []

    def cancel_then_hold(path, name, *args, **kwargs):
        outcome = real(path, name, *args, **kwargs)
        tries = shared.patience.tries(lambda: None)
        shared.lease.take(holder, tries, True, lambda: Halt("held"))
        return outcome

    monkeypatch.setattr(OrderPath, "cancel", cancel_then_hold)
    with pytest.raises(Overdue):
        stage(lambda: None)
    made.clock.at = sent + CANCEL_LIMIT + timedelta(seconds=1)
    # The other holder is live, and holds the lease again as the clock passes the deadline.
    again = Holder("f" * 32 + "-again")
    shared.lease.take(again, shared.patience.tries(lambda: None), True, lambda: Halt("held"))

    def arm_on_wait(path, name, *args, **kwargs):
        # The order path raises the held lease, which the pass turns into its wait.
        try:
            return real(path, name, *args, **kwargs)
        except LeaseHeld:
            armed.append(True)
            raise

    real_view = made.account.view

    def view(report):
        if armed:
            raise Halt("the journal could not be read: a probe")
        return real_view(report)

    monkeypatch.setattr(OrderPath, "cancel", arm_on_wait)
    monkeypatch.setattr(made.account, "view", view)
    with pytest.raises(Overdue) as late:
        stage(lambda: None)
    assert armed
    ((name, reason),) = late.value.late
    assert name == first and reason.startswith(f"the cancel of {first},")
    if mode is Mode.SHADOW:
        assert NO_SITE in reason and "on the broker's site" not in reason
    else:
        assert "so on the broker's site cancel " in reason and NO_SITE not in reason
    fault = late.value.fault
    assert fault is not None
    assert fault.startswith("the kill switch's cancels are not done: ")
    assert "the journal could not be read: a probe" in fault
    if mode is Mode.SHADOW:
        assert fault.endswith(NO_SITE[0].upper() + NO_SITE[1:])
    else:
        assert fault.endswith("at the broker's own site, and leave the kill switch pulled")
    waited = late.value.waiting
    assert waited is not None and waited.key == account_lease_key(ACCOUNT)
    assert made.states() == {first: "CancelSent", second: "Acknowledged"}


def test_a_fault_that_ends_the_pass_early_pages_alone_without_the_late_cancel(
    monkeypatch,
) -> None:
    """A switch the pass cannot read ends it before the late check, so only its halt pages."""
    made = faulted(CancelFault.LOSE_REQUEST)
    pull(made)
    stage = switch(made)
    spends(stage)
    made.clock.at += CANCEL_LIMIT + timedelta(seconds=1)
    real = made.store.head

    def refused(key: str):
        if key == kill_switch_key(ACCOUNT):
            raise StoreUnavailable(key, "503 SlowDown: the endpoint is blocked")
        return real(key)

    monkeypatch.setattr(made.store, "head", refused)
    with pytest.raises(Halt) as halted:
        stage(lambda: None)
    assert not isinstance(halted.value, Overdue)
    assert halted.value.reason.startswith("kill switch unreadable")
    assert halted.value.reason.endswith("leave the kill switch pulled")


def test_a_cancel_refused_before_the_pull_lends_the_pulls_cancel_none_of_its_age(
    monkeypatch,
) -> None:
    """#304 item 1: the deadline counts from this pull's cancel, never from a refused one.

    The pair-keeping cancel is refused at the decision, 5 minutes before the pull, which is
    past the 2-minute limit while still before the cancel cutoff.
    """
    made = faulted(CancelFault.REFUSE)
    path = made.account.path(made.broker(), lambda: None)
    keep = lambda found: BlobRef("unused", "0" * 64)  # noqa: E731
    refused = path.cancel(FIRST, made.view().through.seq, keep, "execution/send", DECIDED)
    assert refused.state is OrderState.ACKNOWLEDGED
    # The broker takes cancels again, and loses the request of the pull's own.
    made.faults = Faults(cancels={FIRST: CancelFault.LOSE_REQUEST})
    made.clock.at = DECIDED + timedelta(minutes=5)
    pull(made)
    stage = switch(made)
    spends(stage)
    assert made.view().orders[FIRST].cancel_at == made.clock.at
    made.clock.at += CANCEL_LIMIT
    assert stage(lambda: None) is False
    made.clock.at += timedelta(microseconds=1)
    with pytest.raises(Overdue):
        stage(lambda: None)


def test_a_late_cancel_pages_beside_a_fault_of_the_pass(monkeypatch) -> None:
    """#304 item 2: a late cancel is named in its own page, not hidden behind the pass's fault."""
    made = faulted(CancelFault.LOSE_REQUEST)
    pull(made)
    stage = switch(made)
    spends(stage)
    made.clock.at += CANCEL_LIMIT + timedelta(seconds=1)

    def failed(self):
        raise BrokerUnavailable("open_orders", TimeoutError)

    monkeypatch.setattr(SimulatedBroker, "open_orders", failed)
    with pytest.raises(Overdue) as late:
        stage(lambda: None)
    ((name, _),) = late.value.late
    assert name == FIRST
    fault = late.value.fault
    assert fault is not None
    assert fault.startswith("the kill switch's cancels are not done: ")
    assert "the broker's open orders could not be read" in fault
    assert fault.endswith("leave the kill switch pulled")


# #304 item 6: a journal the pass cannot read, or that reads and does not replay, sends no
# cancel, since every cancel is journaled first, and the page names the broker's own site.


def _unreadable(made: SendWorld, how: str, monkeypatch) -> None:
    journal = made.account._held().journal
    if how == "a kind this release does not know":
        plant_body(journal, {"kind": "fixture", "n": 1}, made.clock.at)
    elif how == "bytes that are not canonical":
        seq = made.view().through.seq + 1
        data = b'{"seq": %d}' % seq
        made.store.create(journal_entry_key(ACCOUNT, seq), data, sha256_of(data))
    else:
        real = made.store.get

        def refused(key: str):
            if key.startswith(journal_entry_key(ACCOUNT, 1).rsplit("/", 1)[0]):
                raise StoreUnavailable(key, "503 SlowDown: the endpoint is blocked")
            return real(key)

        monkeypatch.setattr(made.store, "get", refused)
        # A fresh account reads the whole journal again, through the refusing store.
        made.restart()


@pytest.mark.parametrize(
    "how",
    ["a kind this release does not know", "bytes that are not canonical", "a store that refuses"],
)
def test_a_journal_that_does_not_replay_sends_no_cancel_and_names_the_console(
    monkeypatch, how
) -> None:
    made = resting()
    pull(made)
    _unreadable(made, how, monkeypatch)
    folder = journal_entry_key(ACCOUNT, 1).rsplit("/", 1)[0]
    stored = sorted(key for key in made.store.blobs if key.startswith(folder))
    calls = watch_cancels(monkeypatch)
    for _ in range(2):
        with pytest.raises(Halt) as halted:
            switch(made)(lambda: None)
        assert halted.value.reason.endswith(
            "Cancel each order still open in the account at the broker's own site, and leave "
            "the kill switch pulled"
        )
    # No cancel reached the broker, and no entry, a `switch_done` included, joined the journal.
    assert calls == []
    assert sorted(key for key in made.store.blobs if key.startswith(folder)) == stored


def test_a_read_that_lists_nothing_is_not_done_while_the_journal_holds_an_order_open(
    monkeypatch,
) -> None:
    made = faulted(CancelFault.LOSE_REQUEST)
    pull(made)
    real = SimulatedBroker.open_orders

    def empty(self):
        return replace(real(self), orders=())

    monkeypatch.setattr(SimulatedBroker, "open_orders", empty)
    # The broker lists nothing, and its lookup finds the first leg working with its cancel
    # pending, so the pass names it rather than reading the empty list as done.
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    assert f"the cancel of {FIRST} is unsettled though the broker no longer lists it" in (
        halted.value.reason
    )
    assert made.view().orders[FIRST].state is OrderState.CANCEL_SENT
    assert done_entries(made) == []


# Round 1 of the review of PR #279: each case below failed under a mutant no test caught


def test_an_unreadable_switch_as_a_store_answers_it_halts_and_cancels_nothing(
    monkeypatch,
) -> None:
    """Hard limit 3: a switch the store will not read is no absent switch."""
    made = resting()
    pull(made)
    real = made.store.head

    def refused(key: str):
        if key == kill_switch_key(ACCOUNT):
            raise StoreUnavailable(key, "403 AccessDenied: no")
        return real(key)

    monkeypatch.setattr(made.store, "head", refused)
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    assert halted.value.reason.startswith("kill switch unreadable: StoreUnavailable")
    assert halted.value.reason.endswith("leave the kill switch pulled")
    assert made.states() == {FIRST: "Acknowledged", SECOND: "Acknowledged"}


def test_a_take_that_fails_once_leaves_the_order_for_the_next_pass_to_cancel(
    monkeypatch, pass_order
) -> None:
    """A cancel that never reached its entry is not counted as sent, so the next pass sends it."""
    from ithildinruntime.execution.lease import AccountLease

    made = resting()
    pull(made)
    calls = journaled_first(made, monkeypatch)
    real = AccountLease.take
    failed: list[bool] = []

    def take_once(self, *args, **kwargs):
        if not failed:
            failed.append(True)
            raise StoreUnavailable(self.key, "SlowDown: try again")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(AccountLease, "take", take_once)
    stage = switch(made)
    with pytest.raises(Halt) as halted:
        stage(lambda: None)
    assert "the account's lease could not be read or taken" in halted.value.reason
    # The leg the pass met first, whose take failed, is left working, and the other is cancelled.
    first, second = (FIRST, SECOND) if pass_order == "names" else (SECOND, FIRST)
    assert made.states() == {first: "Acknowledged", second: "Cancelled"}
    assert stage(lambda: None) is True
    assert made.states() == {FIRST: "Cancelled", SECOND: "Cancelled"}
    assert sorted(calls) == ["sim-o-1", "sim-o-2"]


def test_a_refused_cancel_goes_out_up_to_the_limit_and_no_more_even_after_a_restart(
    monkeypatch,
) -> None:
    """#310 items 1 and 8: each pass sends a refused cancel once more, until the pull has sent 3.

    Each pass is a new process, as after a restart, so the count is the journal's.
    """
    made = faulted(CancelFault.REFUSE)
    pull(made)
    calls = watch_cancels(monkeypatch)
    # Below the limit a refusal is no fault, so nothing pages while the next pass sends it again.
    for sent in range(1, KILL_SWITCH_CANCELS):
        assert switch(made)(lambda: None) is False
        assert calls.count("sim-o-1") == sent
        assert made.view().orders[FIRST].state is OrderState.ACKNOWLEDGED
    # The pass that spends the limit names the refusal, that no more go out, and the console.
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    assert calls.count("sim-o-1") == KILL_SWITCH_CANCELS
    assert f"the cancel of {FIRST}, the broker's sim-o-1, was refused" in halted.value.reason
    assert f"the kill switch has sent {KILL_SWITCH_CANCELS} cancels of {FIRST}" in (
        halted.value.reason
    )
    assert halted.value.reason.endswith("leave the kill switch pulled")
    for stage in (switch(made), switch(made)):
        with pytest.raises(Halt) as again:
            stage(lambda: None)
        assert (
            f"the kill switch has sent {KILL_SWITCH_CANCELS} cancels of {FIRST}, the broker's "
            "sim-o-1, for this pull, the most it sends one order"
        ) in again.value.reason
        assert again.value.reason.endswith("leave the kill switch pulled")
    assert calls.count("sim-o-1") == KILL_SWITCH_CANCELS
    assert done_entries(made) == []


def test_a_refused_cancel_past_two_minutes_goes_again_and_pages_no_late_cancel(
    monkeypatch,
) -> None:
    """A refused cancel leaves the order working with its `cancel_at`, and no cancel pending.

    So past the 2-minute limit the pass sends it again below the limit, ends with no
    fault, and names no cancel as pending.
    """
    made = faulted(CancelFault.REFUSE)
    pull(made)
    assert switch(made)(lambda: None) is False
    order = made.view().orders[FIRST]
    assert order.state is OrderState.ACKNOWLEDGED and order.cancel_at is not None
    made.clock.at = order.cancel_at + CANCEL_LIMIT + timedelta(seconds=1)
    # No cancel is pending, so no late page is raised, and the refusal sends it again.
    assert switch(made)(lambda: None) is False
    # The repeat after a refusal starts its own clock, under the ruling of 2026-12-01 on #304.
    assert made.view().orders[FIRST].cancel_at == made.clock.at


def test_a_held_lease_with_an_owed_settle_still_ends_in_a_wait(monkeypatch) -> None:
    """A cancel that joins the settle's failure to a held lease keeps the lease's type."""
    from ithildinruntime.execution.order_path import Shared

    made = resting()
    pull(made)
    shared = made.account._held()
    other = Holder("f" * 32 + "-other")
    taken = shared.lease.take(other, shared.patience.tries(lambda: None), True, lambda: Halt("x"))

    def owed(self, report):
        raise Halt("the journal was not given an answer it owes")

    monkeypatch.setattr(Shared, "settle", owed)
    with pytest.raises(Waiting) as waited:
        switch(made)(lambda: None)
    assert "the journal was not given an answer it owes" in waited.value.reason
    assert waited.value.taken == taken.held.lease.taken


def test_a_settle_that_fails_stops_no_cancel_and_is_named(monkeypatch) -> None:
    from ithildinruntime.execution.account import Account

    made = resting()
    pull(made)

    def owed(self, report, *, stop=False):
        raise Halt("an answer the journal owes was not stored")

    monkeypatch.setattr(Account, "settle", owed)
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    assert "an answer the journal owes was not stored" in halted.value.reason
    assert made.states() == {FIRST: "Cancelled", SECOND: "Cancelled"}


def test_a_cancel_that_halts_is_named(monkeypatch) -> None:
    made = resting()
    pull(made)

    def halts(self, name, *args, **kwargs):
        raise Halt(f"the journal refused the cancel of {name}, so it is not sent")

    monkeypatch.setattr(OrderPath, "cancel", halts)
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    assert f"the journal refused the cancel of {FIRST}" in halted.value.reason
    assert f"the journal refused the cancel of {SECOND}" in halted.value.reason


def test_the_states_a_pass_cancels_are_the_two_a_cancel_reaches() -> None:
    """No simulated fault leaves an order partly filled, so the set is pinned here."""
    from ithildinruntime.execution import switch as module

    assert module._ACCEPTED == frozenset({OrderState.ACKNOWLEDGED, OrderState.PARTLY_FILLED})


def test_a_read_that_did_not_come_whole_is_named_and_journals_no_done(monkeypatch) -> None:
    made = resting()
    pull(made)
    real = SimulatedBroker.open_orders

    def cut(self):
        return replace(real(self), orders=(), whole=False)

    monkeypatch.setattr(SimulatedBroker, "open_orders", cut)
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    assert "the broker's open orders did not come whole" in halted.value.reason
    assert made.states() == {FIRST: "Cancelled", SECOND: "Cancelled"}
    assert done_entries(made) == []


def test_a_cancel_the_broker_settles_out_of_sight_is_looked_up_and_the_pass_is_done(
    monkeypatch,
) -> None:
    """The pass looks up a cancel left pending that the broker no longer lists."""
    made = faulted(CancelFault.LOSE_REQUEST)
    pull(made)
    stage = switch(made)
    spends(stage)
    assert made.view().orders[FIRST].state is OrderState.CANCEL_SENT
    # The broker cancels the order by some other route, so its list no longer shows it.
    sim = made.broker()
    sim._faults = replace(sim._faults, cancels={})
    sim.cancel("sim-o-1")
    assert stage(lambda: None) is True
    assert made.view().orders[FIRST].state is OrderState.CANCELLED
    looked = [e for e in entries(made) if isinstance(e, ReadEntry) and "lookup-" in e.ref.key]
    assert looked and all("/execution/switch/" in e.ref.key for e in looked)


def test_a_second_pull_of_the_same_bytes_is_its_own_pull(monkeypatch) -> None:
    """Two pulls of the same bytes can share a tag, so a pull is named by its tag and time."""
    from ithildinruntime.core import StoredBlob

    made = resting()
    tag = pull(made, b"{}")
    assert switch(made)(lambda: None) is True
    (first,) = done_entries(made)
    real = made.store.head

    def later(key: str):
        found = real(key)
        if key == kill_switch_key(ACCOUNT):
            return StoredBlob(found.ref, found.etag, found.stored_at + timedelta(minutes=5))
        return found

    monkeypatch.setattr(made.store, "head", later)
    assert made.store.head(kill_switch_key(ACCOUNT)).etag == tag
    assert switch(made)(lambda: None) is True
    second = done_entries(made)[-1]
    assert len(done_entries(made)) == 2
    assert (second.switch, second.pulled_at) != (first.switch, first.pulled_at)


# Round 2 of the review of PR #279


def test_a_refused_pair_keeping_cancel_stops_none_of_the_switchs_own(monkeypatch) -> None:
    """A refusal of another cancel than this pull's own counts for none of the pull's cancels."""
    made = faulted(CancelFault.REFUSE)
    shared = made.account._held()
    path = made.account.path(made.broker(), lambda: None)
    view = made.view()
    keep = lambda found: BlobRef("unused", "0" * 64)  # noqa: E731
    outcome = path.cancel(FIRST, view.through.seq, keep, "execution/send", DECIDED)
    assert outcome.state is OrderState.ACKNOWLEDGED
    assert shared is made.account._held()
    pull(made)
    calls = watch_cancels(monkeypatch)
    # The switch sends its own cancels, which the broker refuses too, up to the pull's limit.
    for sent in range(1, KILL_SWITCH_CANCELS + 1):
        passed(switch(made))
        assert calls.count("sim-o-1") == sent
    with pytest.raises(Halt) as again:
        switch(made)(lambda: None)
    assert (
        f"the kill switch has sent {KILL_SWITCH_CANCELS} cancels of {FIRST}" in again.value.reason
    )
    assert calls.count("sim-o-1") == KILL_SWITCH_CANCELS


@pytest.mark.parametrize("before", [FIRST, SECOND])
def test_each_orders_refusal_is_read_by_its_own_cancels_cause(monkeypatch, before) -> None:
    """One order's refusal of this pull's cancel stops none of another order's cancel.

    Each leg in turn is the one refused before the pull, so whichever order the pass
    cancels the legs in, one case cancels that leg after the other leg's refusal.
    """
    made = SendWorld(
        CLOSES, faults=Faults(cancels={FIRST: CancelFault.REFUSE, SECOND: CancelFault.REFUSE})
    )
    made.ready(DECIDED, PAIR)
    assert made.send_stage().halt is None
    # One leg's cancel that would keep the pair whole is refused, before any pull.
    path = made.account.path(made.broker(), lambda: None)
    keep = lambda found: BlobRef("unused", "0" * 64)  # noqa: E731
    done = path.cancel(before, made.view().through.seq, keep, "execution/send", DECIDED)
    assert done.state is OrderState.ACKNOWLEDGED
    pull(made)
    calls = watch_cancels(monkeypatch)
    # Below the limit a refusal is no fault, since the next pass sends the cancel again.
    assert switch(made)(lambda: None) is False
    # The switch's refused cancel of one leg names the pull's read, and the other leg's
    # earlier refusal names the pair's entry, so each leg gets the pass's cancel.
    assert calls.count("sim-o-1") == 1
    assert calls.count("sim-o-2") == 1
    # The broker refused both legs' cancels, so both still rest.
    assert made.states() == {FIRST: "Acknowledged", SECOND: "Acknowledged"}


def test_an_earlier_pulls_refusal_stops_none_of_a_new_pulls_cancels(monkeypatch) -> None:
    made = faulted(CancelFault.REFUSE)
    pull(made, b'{"pulled": "first"}')
    assert switch(made)(lambda: None) is False
    # The broker takes cancels again, and a second pull of other bytes is stored.
    made.faults = Faults()
    pull(made, b'{"pulled": "second"}')
    calls = watch_cancels(monkeypatch)
    assert switch(made)(lambda: None) is True
    assert calls == ["sim-o-1"]
    assert made.states()[FIRST] == "Cancelled"


def test_a_second_instance_that_read_before_the_limit_sends_none(monkeypatch) -> None:
    """A second instance whose pass begins on a view read before the first one's cancels sends
    none once they reach the limit.

    The order path reads the journal again under the lease, so the stale start changes no
    outcome. The rule's view under the lease is pinned by
    `test_instances_whose_view_predates_the_pulls_first_read_send_no_extra_cancel`.
    """
    made = faulted(CancelFault.REFUSE)
    pull(made)
    calls = watch_cancels(monkeypatch)
    late = switch(made)
    real_view = made.account.view
    stale = real_view(lambda: None)
    # The stale view was read before any cancel, so it holds none of FIRST's.
    assert all(entry.kind != "cancel" for entry in stale.orders[FIRST].entries)
    first = switch(made)
    for _ in range(KILL_SWITCH_CANCELS):
        passed(first)
    assert calls.count("sim-o-1") == KILL_SWITCH_CANCELS
    # The second instance's pass starts from a view read before the first one's cancels.
    seen: list[bool] = []

    def old_then_fresh(report):
        if not seen:
            seen.append(True)
            return stale
        return real_view(report)

    monkeypatch.setattr(made.account, "view", old_then_fresh)
    with pytest.raises(Halt) as halted:
        late(lambda: None)
    # The second instance's pass was handed the stale view.
    assert seen == [True]
    assert calls.count("sim-o-1") == KILL_SWITCH_CANCELS
    assert (
        f"the kill switch has sent {KILL_SWITCH_CANCELS} cancels of {FIRST}" in halted.value.reason
    )


def test_passes_past_a_decisions_numbered_keys_each_store_their_read() -> None:
    """Each pass stores under its own time, so a pull owed for hours never runs out of keys."""
    made = faulted(CancelFault.REFUSE)
    pull(made)
    stage = switch(made)
    for _ in range(5):
        assert passed(stage) is not True
        made.clock.at += timedelta(seconds=10)
    reads = [e for e in entries(made) if isinstance(e, ReadEntry) and "-orders-" in e.ref.key]
    assert len({e.ref.key for e in reads}) == len(reads)
    # Each pass numbers its keys from 1 under its own time and reads the open orders twice,
    # so its two reads are stored as 1 and 2, in that order.
    passes: dict[str, list[int]] = {}
    for e in reads:
        when, _, n = e.ref.key.rsplit("/", 1)[1].removesuffix(".json").rpartition("-orders-")
        passes.setdefault(when, []).append(int(n))
    assert len(passes) == 5 and all(ns == [1, 2] for ns in passes.values())


def test_an_order_left_sending_keeps_the_pass_from_reading_done(monkeypatch) -> None:
    """A send stopped at the switch may still hold an order no broker read lists."""
    from ithildinruntime.execution.account import Account

    made = resting()
    pull(made)
    assert switch(made)(lambda: None) is True
    before = len(done_entries(made))
    real = Account.view
    order = made.view().orders[FIRST]

    def with_one_sending(self, report):
        view = real(self, report)
        sending = replace(order, state=OrderState.SENDING, broker_order_id=None)
        return replace(view, live={**view.live, FIRST: sending})

    monkeypatch.setattr(Account, "view", with_one_sending)
    pull(made, b'{"pulled": "again"}')
    assert switch(made)(lambda: None) is False
    assert len(done_entries(made)) == before


def test_an_error_the_pass_did_not_handle_still_names_the_step(monkeypatch, capsys) -> None:
    made = resting()
    pull(made)

    def broken(self, report):
        # Chained, so the traceback holds the blank line between its two parts.
        raise RuntimeError("a bug\nALARM execution {}") from KeyError("first")

    from ithildinruntime.execution.account import Account

    monkeypatch.setattr(Account, "settle", broken)
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    assert halted.value.reason.startswith("the kill switch's pass raised RuntimeError, whose")
    assert "in the host's journal, under execution's unit" in halted.value.reason
    assert halted.value.reason.endswith("leave the kill switch pulled")
    # The traceback reaches the host's journal, each line marked, so none reads as an alarm.
    err = capsys.readouterr().err
    assert "Traceback" in err and "RuntimeError: a bug" in err
    assert all(line.startswith("| ") for line in err.splitlines())
    assert "a bug" not in halted.value.reason


def test_a_refused_cancel_goes_out_once_while_every_read_of_the_broker_fails(monkeypatch) -> None:
    """With no read of the pull to tell whose a refusal was, any refusal stops the cancel."""
    made = faulted(CancelFault.REFUSE)
    pull(made)

    def failed(self):
        raise BrokerUnavailable("open_orders", TimeoutError)

    monkeypatch.setattr(SimulatedBroker, "open_orders", failed)
    calls = watch_cancels(monkeypatch)
    stage = switch(made)
    for _ in range(4):
        with pytest.raises(Halt) as halted:
            stage(lambda: None)
        assert "the broker's open orders could not be read" in halted.value.reason
        made.clock.at += timedelta(seconds=10)
    assert calls.count("sim-o-1") == 1
    # The broker refused that cancel, so FIRST still rests.
    assert made.view().orders[FIRST].state is OrderState.ACKNOWLEDGED


def test_a_cancel_sent_after_a_failed_read_names_a_read_of_the_pull(monkeypatch) -> None:
    """It then counts toward the pull, so later passes whose reads fail send it no more than the
    limit."""
    from ithildinruntime.execution.lease import AccountLease

    made = faulted(CancelFault.REFUSE)
    pull(made)
    real_take = AccountLease.take
    real_cancel = OrderPath.cancel
    cancelling: list[str] = []
    failed_take: list[bool] = []

    def cancel(path, name, *args, **kwargs):
        cancelling.append(name)
        try:
            return real_cancel(path, name, *args, **kwargs)
        finally:
            cancelling.pop()

    def take(self, holder, *args, **kwargs):
        # The first take for FIRST's cancel fails, whichever leg the pass meets first, so
        # the first pass sends nothing for FIRST and cancels SECOND.
        if cancelling == [FIRST] and not failed_take:
            failed_take.append(True)
            raise StoreUnavailable(self.key, "SlowDown: try again")
        return real_take(self, holder, *args, **kwargs)

    real_read = SimulatedBroker.open_orders
    reads: list[bool] = []

    def first_read_only(self):
        # Only the first read of all comes back, so no later read of the pull stands, and
        # FIRST's cancel in a later pass names the pull's one read.
        if not reads:
            reads.append(True)
            return real_read(self)
        raise BrokerUnavailable("open_orders", TimeoutError)

    monkeypatch.setattr(OrderPath, "cancel", cancel)
    monkeypatch.setattr(AccountLease, "take", take)
    monkeypatch.setattr(SimulatedBroker, "open_orders", first_read_only)
    calls = watch_cancels(monkeypatch)
    stage = switch(made)
    for n in range(KILL_SWITCH_CANCELS + 2):
        with pytest.raises(Halt) as halted:
            stage(lambda: None)
        assert "the broker's open orders could not be read" in halted.value.reason
        made.clock.at += timedelta(seconds=10)
        if n == 0:
            # The setup held: FIRST's take failed, and the first pass cancelled SECOND alone.
            assert failed_take == [True] and calls == ["sim-o-2"]
    assert calls.count("sim-o-1") == KILL_SWITCH_CANCELS


def test_a_cancel_names_the_pass_own_read_or_else_the_pulls_newest(monkeypatch) -> None:
    """A cancel's cause is the read its pass made, and the pull's newest where that failed."""
    from ithildinruntime.execution.lease import AccountLease
    from ithildinruntime.execution.sync import recorded
    from ithildinruntime.journal import CancelEntry

    made = resting()
    pull(made)
    real_take = AccountLease.take
    real_cancel = OrderPath.cancel
    real_read = SimulatedBroker.open_orders
    cancelling: list[str] = []
    failed_take: list[bool] = []
    others: list[int] = []
    reads: list[bool] = []

    def cancel(path, name, *args, **kwargs):
        cancelling.append(name)
        try:
            return real_cancel(path, name, *args, **kwargs)
        finally:
            cancelling.pop()

    def pull_reads() -> list[int]:
        view = made.view()
        return sorted(n for n, read in view.reads.items() if "-orders-" in read.ref.key)

    def take(self, holder, *args, **kwargs):
        # FIRST's first take fails, so its cancel waits for a pass whose read fails.
        if cancelling == [FIRST] and not failed_take:
            failed_take.append(True)
            raise StoreUnavailable(self.key, "SlowDown: try again")
        # Before SECOND's cancel, another instance stores a later read of the pull. It copies
        # this pass's read entry, so it carries the switch's stage and an open-orders key in
        # the pull's folder, which make it a read of the pull. The rule never opens the capture.
        if cancelling == [SECOND] and not others:
            read = made.view().reads[pull_reads()[-1]]
            recorded(made.account, made.account.view(lambda: None), lambda w: read, lambda: None)
            others.append(pull_reads()[-1])
        return real_take(self, holder, *args, **kwargs)

    def first_two_reads(self):
        reads.append(True)
        if len(reads) <= 2:
            return real_read(self)
        raise BrokerUnavailable("open_orders", TimeoutError)

    monkeypatch.setattr(OrderPath, "cancel", cancel)
    monkeypatch.setattr(AccountLease, "take", take)
    monkeypatch.setattr(SimulatedBroker, "open_orders", first_two_reads)
    stage = switch(made)
    with pytest.raises(Halt):
        stage(lambda: None)
    own, other, after = pull_reads()
    assert failed_take == [True] and others == [other] and own < other < after
    made.clock.at += timedelta(seconds=10)
    with pytest.raises(Halt) as halted:
        stage(lambda: None)
    assert "the broker's open orders could not be read" in halted.value.reason
    causes = {e.client_order_id: e.cause for e in entries(made) if isinstance(e, CancelEntry)}
    # SECOND's cancel names its pass's own read, not another instance's later one.
    assert causes[SECOND] == own
    # FIRST's cancel, sent after its pass's read failed, names the pull's newest read.
    assert causes[FIRST] == after


# Round 3 of the review of PR #279


@pytest.mark.parametrize("bodies", [(b'{"pulled": "a"}', b'{"pulled": "a"}')], ids=["same-bytes"])
def test_an_earlier_pull_of_the_same_bytes_leaves_a_new_pull_its_cancel(
    monkeypatch, bodies
) -> None:
    """The pull's folder carries its stored time, so a pull of the same bytes is its own."""
    from ithildinruntime.core import StoredBlob

    made = faulted(CancelFault.REFUSE)
    pull(made, bodies[0])
    assert switch(made)(lambda: None) is False
    made.faults = Faults()
    real = made.store.head

    def later(key: str):
        found = real(key)
        if key == kill_switch_key(ACCOUNT):
            return StoredBlob(found.ref, found.etag, found.stored_at + timedelta(minutes=5))
        return found

    monkeypatch.setattr(made.store, "head", later)
    pull(made, bodies[1])
    calls = watch_cancels(monkeypatch)
    assert switch(made)(lambda: None) is True
    assert calls == ["sim-o-1"]


def test_a_cancel_refused_before_the_pulls_first_read_adds_one_past_the_limit(monkeypatch) -> None:
    """With no read of the pull its cancel names none and counts for none, so once a read stands
    the pull sends the limit more, one past it in all."""
    made = faulted(CancelFault.REFUSE)
    pull(made)
    real_read = SimulatedBroker.open_orders
    reads: list[bool] = []

    def first_read_fails(self):
        if not reads:
            reads.append(True)
            raise BrokerUnavailable("open_orders", TimeoutError)
        return real_read(self)

    monkeypatch.setattr(SimulatedBroker, "open_orders", first_read_fails)
    calls = watch_cancels(monkeypatch)
    stage = switch(made)
    for _ in range(KILL_SWITCH_CANCELS + 3):
        assert passed(stage) is not True
        made.clock.at += timedelta(seconds=10)
    assert calls.count("sim-o-1") == KILL_SWITCH_CANCELS + 1


@pytest.mark.parametrize("stale", [1, 2])
def test_instances_whose_view_predates_the_pulls_first_read_send_no_extra_cancel(
    monkeypatch, stale
) -> None:
    """The cause is named on the view read under the lease, so a stale view adds no cancel.

    One pass cancels while no read of the pull stands, and the broker refuses it. Then
    `stale` instances each read the journal, and while each one's broker read fails,
    another instance stores the pull's first read. Each stale instance's cancel then
    meets that read under the lease and counts toward the pull, so in all the order gets
    one cancel past the limit, as one instance alone would give it. Another stage's entry
    lands after the pull's read, so the pull's read is not the journal's newest and only
    the view under the lease finds it.
    """
    from ithildinruntime.execution.sync import recorded

    real = SimulatedBroker.open_orders
    made = faulted(CancelFault.REFUSE)
    pull(made)
    calls = watch_cancels(monkeypatch)
    hooks: list = []
    state = {"fail": True}

    def hooked(self):
        if hooks:
            hooks.pop()()
        if state["fail"]:
            raise BrokerUnavailable("open_orders", TimeoutError)
        return real(self)

    def run(stage) -> None:
        try:
            stage(lambda: None)
        except Halt:
            pass

    monkeypatch.setattr(SimulatedBroker, "open_orders", hooked)
    run(switch(made))
    reader = switch(made)
    deferred: list = []
    reader._cancel = lambda *a, **k: deferred.append((a, k)) or False

    def read_the_pull() -> None:
        state["fail"] = False
        run(reader)
        state["fail"] = True
        view = made.view()
        read = view.reads[max(view.reads)]
        other = replace(read, stage="other")
        recorded(made.account, made.account.view(lambda: None), lambda w: other, lambda: None)
        after = made.view()
        landed.append(getattr(after.reads.get(after.through.seq), "stage", None))

    landed: list = []
    hooks.append(read_the_pull)
    stales = [switch(made) for _ in range(stale)]
    inner_runs: list[int] = []
    for inner in reversed(stales[1:]):
        hooks.append(lambda inner=inner: inner_runs.append(1) or run(inner))
    run(stales[0])
    assert len(inner_runs) == stale - 1
    # Each stale instance has sent its cancel before the deferred one goes. The rule asked on
    # the view under the lease finds the pull's read there and lets it go, where the stale
    # view, which holds no read of the pull, would have held it back, and names that read as
    # its cause, so it counts toward the pull.
    assert calls.count("sim-o-1") == 1 + stale, calls
    ((args, kwargs),) = deferred
    # The other stage's entry landed after the pull's read, so the read is not the newest.
    assert landed == ["other"]
    KillSwitch._cancel(reader, *args, **kwargs)
    state["fail"] = False
    for _ in range(KILL_SWITCH_CANCELS + 1):
        run(switch(made))
    assert calls.count("sim-o-1") == KILL_SWITCH_CANCELS + 1


def test_a_lookup_of_another_order_is_no_read_of_the_pull(monkeypatch, pass_order) -> None:
    """Only an open-orders read stands for the pull, so a lookup names no other order's cause."""
    refused, lost = (FIRST, SECOND) if pass_order == "names" else (SECOND, FIRST)
    sim = "sim-o-1" if refused == FIRST else "sim-o-2"
    made = SendWorld(
        CLOSES, faults=Faults(cancels={refused: CancelFault.REFUSE, lost: CancelFault.LOSE_ANSWER})
    )
    made.ready(DECIDED, PAIR)
    assert made.send_stage().halt is None
    pull(made)

    def failed(self):
        raise BrokerUnavailable("open_orders", TimeoutError)

    monkeypatch.setattr(SimulatedBroker, "open_orders", failed)
    calls = watch_cancels(monkeypatch)
    stage = switch(made)
    for _ in range(5):
        with pytest.raises(Halt) as halted:
            stage(lambda: None)
        assert "the broker's open orders could not be read" in halted.value.reason
        made.clock.at += timedelta(seconds=10)
    # While every open-orders read fails, the refused cancel goes out once.
    assert calls.count(sim) == 1
    # The broker refused that cancel, so the refused leg still rests.
    assert made.view().orders[refused].state is OrderState.ACKNOWLEDGED
    assert any(isinstance(e, ReadEntry) and "-lookup-" in e.ref.key for e in entries(made))


def test_the_limit_reads_the_cause_the_view_holds_and_no_store(monkeypatch) -> None:
    """The fold keeps each cancel's cause from the checked chain, so the limit reads no entry.

    So the pull's count is read under the lease with no read of the store, however long the
    journal has grown since it.
    """
    made = faulted(CancelFault.REFUSE)
    pull(made)
    for _ in range(KILL_SWITCH_CANCELS):
        passed(switch(made))
    order = made.view().orders[FIRST]
    cancel_seq = next(e.seq for e in order.entries if e.kind == "cancel")
    assert made.view().causes[cancel_seq] in made.view().reads
    shared = made.account._held()

    def no_entry_reads(after: int = 0):
        raise AssertionError("the limit read a journal entry")

    monkeypatch.setattr(shared.journal, "read", no_entry_reads)
    calls = watch_cancels(monkeypatch)
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    assert (
        f"the kill switch has sent {KILL_SWITCH_CANCELS} cancels of {FIRST}" in halted.value.reason
    )
    assert calls.count("sim-o-1") == 0


@pytest.mark.parametrize("stored", [True, False], ids=["stored", "held-in-memory"])
def test_a_pulled_switch_cancels_on_an_account_a_hold_holds(stored: bool, monkeypatch) -> None:
    """A hold refuses new orders and never the switch's cancels, stored or held in memory."""
    made = resting()
    key = account_halt_key(ACCOUNT, "execution", BOOK_DIFFERS, DECIDED, 1)
    if not stored:
        made.store.refuse(("create", key))
    made.account.hold(BOOK_DIFFERS, DECIDED, "the book and the broker differ", lambda: None)
    assert (key in made.store.list(account_halts_prefix(ACCOUNT), None)) is stored
    if not stored:
        made.store.refuse()
        unstored = made.account._shared.storage.unstored()  # type: ignore[union-attr]
        assert key in [ref.key for ref in unstored]
    calls = watch_cancels(monkeypatch)
    pull(made)
    switch(made)(lambda: None)
    assert len(calls) == 2
    assert {made.states()[FIRST], made.states()[SECOND]} <= {"Cancelled", "CancelSent"}
