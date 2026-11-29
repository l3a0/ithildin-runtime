"""#150's items 1 and 2 with #237: the kill switch's pass, and its wait on a held lease.

Every figure is made up. Each case runs the pass `execution/switch.py` builds
over the simulated broker, with a pair the send stage left resting at the broker,
since its orders are market-on-close orders that rest until the close.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from ithildinruntime.core import (
    BrokerUnavailable,
    Halt,
    OrderState,
    Waiting,
    account_lease_key,
    kill_switch_key,
    order_id,
)
from ithildinruntime.execution.brokers.faults import CancelFault, Faults
from ithildinruntime.execution.brokers.simulated import SimulatedBroker
from ithildinruntime.execution.lease import Holder
from ithildinruntime.execution.order_path import OrderPath
from ithildinruntime.execution.switch import KillSwitch
from ithildinruntime.journal import ReadEntry, SwitchDoneEntry, record_of
from tests.support.send_world import CHAN, SendWorld
from tests.support.sim_world import ACCOUNT, DEPLOYMENT, FULL, GLD, USO, after, close_of
from tests.support.watched_broker import watch_cancels

DAYS = [FULL, after(FULL)]
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(DAYS)}, USO: {day: 20 for day in DAYS}}
PAIR = {CHAN: {GLD: 3, USO: -5}}
FIRST, SECOND = order_id(CHAN, close_of(FULL), 1), order_id(CHAN, close_of(FULL), 2)


def resting() -> SendWorld:
    """A pair the send stage sent, each leg acknowledged and resting at the broker."""
    made = SendWorld(CLOSES)
    made.ready(close_of(FULL), PAIR)
    result = made.send_stage()
    assert result.halt is None, result.halt.reason
    assert made.states() == {FIRST: "Acknowledged", SECOND: "Acknowledged"}
    return made


def pull(made: SendWorld, body: bytes = b'{"pulled": "drill"}') -> str:
    """Pull the account's switch, and give the tag its blob carries."""
    made.store.put(kill_switch_key(ACCOUNT), body)
    return made.store.head(kill_switch_key(ACCOUNT)).etag


def switch(made: SendWorld, brokers=None) -> KillSwitch:
    return KillSwitch(
        made.account,
        brokers or (lambda at: made.broker()),
        made.store,  # type: ignore[arg-type]
        made.storage(),
        made.clock,  # type: ignore[arg-type]
        decisions=(close_of(FULL),),
        deployment=DEPLOYMENT,
        run=made.run,
        release=made.release,
        config_hashes=dict(made.hashes),
    )


def entries(made: SendWorld) -> list[object]:
    return [record_of(entry) for entry in made.account._held().journal.read()]


def done_entries(made: SendWorld) -> list[SwitchDoneEntry]:
    return [entry for entry in entries(made) if isinstance(entry, SwitchDoneEntry)]


def journaled_first(made: SendWorld, monkeypatch) -> list[str]:
    def before(broker: str) -> None:
        order = made.view().acknowledged(broker)
        assert order is not None and order.entries[-1].kind == "cancel", order

    return watch_cancels(monkeypatch, before)


# Item 2: an absent switch, as every start reads it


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
    assert "/execution/switch/orders-" in read.ref.key
    assert made.view().switched == {tag: len(entries(made))}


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

    def empty(self):
        return replace(real(self), orders=())

    monkeypatch.setattr(SimulatedBroker, "open_orders", empty)
    calls = journaled_first(made, monkeypatch)
    switch(made)(lambda: None)
    assert len(calls) == 2
    assert made.states() == {FIRST: "Cancelled", SECOND: "Cancelled"}


def test_a_row_the_journal_does_not_hold_is_named_with_the_console_and_no_done(
    monkeypatch,
) -> None:
    made = resting()
    pull(made)
    real = SimulatedBroker.open_orders

    def foreign(self):
        listed = real(self)
        (one, *_) = listed.orders or [None]
        if one is None:
            # Once the pair is cancelled, the broker still lists an order nobody journaled.
            row = self._last_row
            return replace(listed, orders=(row,))
        self._last_row = replace(one, broker_order_id="outside-1", client_order_id=None)
        return replace(listed, orders=(*listed.orders, self._last_row))

    monkeypatch.setattr(SimulatedBroker, "open_orders", foreign)
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    said = halted.value.reason
    assert "outside-1 open, which the journal does not hold" in said
    assert "at the broker's own site" in said
    assert done_entries(made) == []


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


def test_a_pass_after_a_wait_sends_no_cancel_already_journaled(monkeypatch) -> None:
    made = resting()
    pull(made)
    shared = made.account._held()
    calls = journaled_first(made, monkeypatch)
    stage = switch(made)
    real = OrderPath.cancel
    taken: list = []

    def cancel_then_hold(path, name, *args):
        outcome = real(path, name, *args)
        if not taken:
            # Another handler takes the lease between the pass's two cancels.
            other = Holder("f" * 32 + "-other")
            tries = shared.patience.tries(lambda: None)
            taken.append(shared.lease.take(other, tries, True, lambda: Halt("x")))
        return outcome

    monkeypatch.setattr(OrderPath, "cancel", cancel_then_hold)
    with pytest.raises(Waiting):
        stage(lambda: None)
    assert made.states() == {FIRST: "Cancelled", SECOND: "Acknowledged"}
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
    made.ready(close_of(FULL), PAIR)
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


def faulted(fault) -> SendWorld:
    """A resting pair whose first leg's cancel meets `fault` at the simulated broker."""
    made = SendWorld(CLOSES, faults=Faults(cancels={FIRST: fault}))
    made.ready(close_of(FULL), PAIR)
    assert made.send_stage().halt is None
    return made


def test_a_cancel_whose_answer_is_lost_is_looked_up_and_the_pass_is_done() -> None:
    made = faulted(CancelFault.LOSE_ANSWER)
    pull(made)
    assert switch(made)(lambda: None) is True
    assert made.states() == {FIRST: "Cancelled", SECOND: "Cancelled"}
    assert len(done_entries(made)) == 1


def test_a_cancel_left_pending_leaves_the_pass_owed_again_with_no_fault(monkeypatch) -> None:
    made = faulted(CancelFault.LOSE_REQUEST)
    pull(made)
    stage = switch(made)
    calls = watch_cancels(monkeypatch)
    # The first leg's cancel never reached the broker, and its lookup shows it working.
    assert stage(lambda: None) is False
    assert made.view().orders[FIRST].state is OrderState.CANCEL_SENT
    assert done_entries(made) == []
    # The next pass sends no cancel again, and is still owed.
    assert stage(lambda: None) is False
    assert calls.count("sim-o-1") == 1


def test_a_read_that_lists_nothing_is_not_done_while_the_journal_holds_an_order_open(
    monkeypatch,
) -> None:
    made = faulted(CancelFault.LOSE_REQUEST)
    pull(made)
    real = SimulatedBroker.open_orders

    def empty(self):
        return replace(real(self), orders=())

    monkeypatch.setattr(SimulatedBroker, "open_orders", empty)
    # The broker lists nothing, and the journal still holds the first leg's cancel pending.
    assert switch(made)(lambda: None) is False
    assert made.view().orders[FIRST].state is OrderState.CANCEL_SENT
    assert done_entries(made) == []
