"""A dead runner's send stage is taken over, sending nothing, for #571.

The send handler that finds a claim whose runner is gone takes its stage over,
and so does each instance's start for a decision whose send result is already
stored. Either settles the plan under one hold of the account's lease: it
abandons each order never sent, settles each order in doubt and each cancel
left unanswered by lookup, cancels each accepted leg whose partner was not
accepted, and stores its halt before it lets the lease go. Every runner here is
made up, on one VM and one boot, and every figure is made up too.
"""

from __future__ import annotations

import threading
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from ithildinruntime.core import (
    SEND_STAGE,
    START_STAGE,
    BlobHeader,
    DecisionResult,
    HaltRecord,
    Lease,
    OrderState,
    StageKind,
    Stopped,
    account_lease_key,
    claim_key,
    decode,
    encode,
    order_id,
    result_key,
)
from ithildinruntime.execution.alarms import TAKEN_OVER, TAKEOVER_WAIT_LONG
from ithildinruntime.execution.brokers.faults import Faults, OrderFault
from ithildinruntime.execution.brokers.simulated import SimulatedBroker
from ithildinruntime.execution.order_path import LOOKUPS_FOR
from ithildinruntime.execution.send import POLL, WAITED_LONG
from ithildinruntime.execution.start import StartSettle
from tests.support.recover_world import HASHES, Polls
from tests.support.send_world import CHAN, ONE, RESTARTED, TWO, SendWorld, lapsing
from tests.support.sim_world import ACCOUNT, DEPLOYMENT, FULL, GLD, USO, after, close_of
from tests.support.stop_records import stopped, stops_of

DAYS = [FULL, after(FULL)]
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(DAYS)}, USO: {day: 20 for day in DAYS}}
PAIR = {CHAN: {GLD: 3, USO: -5}}
# Execution@1 started a second time by systemd, after its first restart died too.
AGAIN = replace(RESTARTED, invocation="d" * 32, restart_count=2)


class _Killed(BaseException):
    """The process dies here."""


def world(faults: Faults | None = None) -> SendWorld:
    made = SendWorld(CLOSES, faults=faults or Faults())
    made.ready(close_of(FULL), PAIR)
    return made


def legs(made: SendWorld) -> tuple[str, str]:
    seq = made.view().decided[made.at]
    first, second = (o.client_order_id for o in made.view().decisions[seq].orders)
    return first, second


def killed_when(made: SendWorld, dies) -> None:
    """Run execution@1's send stage until `dies(kinds)` holds as a journal entry is created."""

    def before(number: int, op: str, key: str) -> None:
        if op == "create" and key.startswith("journal/") and dies(made.kinds()):
            raise _Killed

    made.store.before = before
    with pytest.raises(_Killed):
        made.send_attempt(made.sender(runner=ONE))
    made.store.before = lambda number, op, key: None
    made.restart()


def first_leg_sending(made: SendWorld) -> None:
    """Execution@1 dies once the broker placed the first leg, as the journal is to take its ack."""
    killed_when(made, lambda kinds: kinds[-1:] == ["sending"] and bool(made.submits()))


def taken(made: SendWorld) -> list[str]:
    return [a.cause for a in made.alarms.alarms if a.cause.startswith(TAKEN_OVER.cause)]


def restarted(made: SendWorld, runner=RESTARTED, **changes):
    return made.sender(writer="f" * 32, runner=runner, **changes)


class _Watched:
    """A broker that counts each call by name, and can fail or hold the order list's read."""

    def __init__(self, broker: SimulatedBroker, unlisted: bool = False, held=None) -> None:
        self._broker = broker
        self._unlisted = unlisted
        self._held = held
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> object:
        found = getattr(self._broker, name)
        if not callable(found):
            return found

        def call(*args: object, **kwargs: object) -> object:
            self.calls.append(name)
            return found(*args, **kwargs)

        return call

    def find_order(self, *args: object) -> object:
        self.calls.append("find_order")
        if self._held is not None:
            self._held()
        if self._unlisted:
            raise ConnectionError("the order list did not answer")
        return self._broker.find_order(*args)


# The handler's takeover


def test_a_leg_a_kill_left_sending_is_settled_its_lone_leg_cancelled_and_the_halt_stored() -> None:
    made = world()
    first_leg_sending(made)
    first, second = legs(made)
    result = made.send_attempt(restarted(made))
    assert result.halt is not None
    reason = result.halt.reason
    assert "holds another call's claim, whose runner is gone, so this one sends nothing" in reason
    assert "its stage was taken over" in reason
    assert made.states() == {first: "Cancelled", second: "Abandoned"}
    assert made.submits() == [first]
    # The leg was put in doubt and looked up before it was cancelled, once.
    kinds = made.kinds()
    assert kinds.index("in_doubt") < kinds.index("cancel") and kinds.count("cancel") == 1
    # The takeover stored the halt itself, and every order settled, so it sends no alarm.
    assert made.store.blobs[made.result_key(SEND_STAGE)] == encode(result)
    assert taken(made) == []


def test_each_planned_order_never_sent_is_abandoned_and_nothing_is_cancelled() -> None:
    made = world()
    # Execution@1 dies once its plan is journaled, before the gate is asked about any order.
    killed_when(made, lambda kinds: kinds[-1:] == ["decision"])
    first, second = legs(made)
    assert made.states() == {}
    result = made.send_attempt(restarted(made))
    assert result.halt is not None and "its stage was taken over" in result.halt.reason
    assert made.states() == {first: "Abandoned", second: "Abandoned"}
    assert made.submits() == [] and "cancel" not in made.kinds()
    assert taken(made) == []


def test_a_cancel_the_dead_runner_left_unanswered_is_looked_up_and_not_sent_again() -> None:
    made = world(Faults(orders={order_id(CHAN, close_of(FULL), 2): OrderFault.REJECT}))
    # The second leg is rejected, so execution@1 cancels the first, and dies as the journal is to
    # take the broker's answer to that cancel.
    killed_when(made, lambda kinds: kinds[-1:] == ["cancel"])
    first, second = legs(made)
    assert made.states()[first] == "CancelSent"
    watched = _Watched(made.broker())
    result = made.send_attempt(restarted(made, brokers=lambda at: watched))
    assert result.halt is not None
    assert made.states() == {first: "Cancelled", second: "Rejected"}
    # The cancel is looked up by the broker's id, and never sent a second time.
    assert "cancel" not in watched.calls and "lookup" in watched.calls
    assert made.kinds().count("cancel") == 1


def test_a_failed_lookup_still_cancels_the_lone_leg_and_pages_the_order_in_doubt() -> None:
    made = world()
    # The first leg is acknowledged, and execution@1 dies once the broker placed the second.
    killed_when(made, lambda kinds: kinds.count("sending") == 2 and len(made.submits()) == 2)
    first, second = legs(made)
    assert made.states() == {first: "Acknowledged", second: "Sending"}
    watched = _Watched(made.broker(), unlisted=True)
    result = made.send_attempt(restarted(made, brokers=lambda at: watched))
    assert result.halt is not None
    assert f"the order list that maps {second} could not be read" in result.halt.reason
    # The partner stays in doubt, and the lone leg is cancelled all the same.
    assert made.states() == {first: "Cancelled", second: "InDoubt"}
    key = claim_key(DEPLOYMENT, made.run, made.at)
    assert taken(made) == [
        f"{TAKEN_OVER.cause}:{key}#0:{ACCOUNT}",
        f"{TAKEN_OVER.cause}:{key}#{CHAN}:{ACCOUNT}",
    ]


def test_no_lookup_starts_once_the_hold_passes_its_bound() -> None:
    made = world()
    first_leg_sending(made)
    first, second = legs(made)
    hooked = made.store.after

    def after_(number: int, op: str, key: str) -> None:
        hooked(number, op, key)
        # The takeover's abandon of the partner lands as a slow store makes the hold pass 30s.
        if op == "create" and key.startswith("journal/") and made.kinds()[-1:] == ["abandoned"]:
            made.clock.elapsed += LOOKUPS_FOR

    made.store.after = after_
    watched = _Watched(made.broker())
    result = made.send_attempt(restarted(made, brokers=lambda at: watched))
    assert result.halt is not None
    assert f"the order {first} was not looked up, since the takeover had held" in (
        result.halt.reason
    )
    assert "find_order" not in watched.calls
    assert made.states() == {first: "Sending", second: "Abandoned"}


def test_the_takeover_renews_the_lease_before_each_lookup() -> None:
    made = world()
    first_leg_sending(made)
    first, second = legs(made)
    key = account_lease_key(ACCOUNT)
    hooked = made.store.after

    def after_(number: int, op: str, at: str) -> None:
        hooked(number, op, at)
        # Another handler rewrites the lease once the takeover has abandoned the partner.
        if op == "create" and at.startswith("journal/") and made.kinds()[-1:] == ["abandoned"]:
            lease = decode(made.store.blobs[key], Lease)
            made.store.put(key, encode(replace(lease, handler="9" * 32, count=lease.count + 1)))

    made.store.after = after_
    watched = _Watched(made.broker())
    result = made.send_attempt(restarted(made, brokers=lambda at: watched))
    assert result.halt is not None
    assert f"the order {first} was not looked up" in result.halt.reason
    assert "find_order" not in watched.calls and "lookup" not in watched.calls
    assert made.states() == {first: "Sending", second: "Abandoned"}


def test_the_halt_is_stored_while_the_lease_is_still_held() -> None:
    made = world()
    first_leg_sending(made)
    lease_key = account_lease_key(ACCOUNT)
    stored = made.result_key(SEND_STAGE)
    holders: list[str | None] = []
    hooked = made.store.before

    def before(number: int, op: str, key: str) -> None:
        hooked(number, op, key)
        if key == stored and op == "create":
            holders.append(decode(made.store.blobs[lease_key], Lease).handler)

    made.store.before = before
    result = made.send_attempt(restarted(made))
    assert result.halt is not None
    assert len(holders) == 1 and holders[0] is not None
    # And the lease is let go once the halt stands.
    assert decode(made.store.blobs[lease_key], Lease).handler is None


def test_two_takers_cancel_once_and_return_the_first_ones_result(tmp_path: Path) -> None:
    made = world()
    first_leg_sending(made)
    first, second = legs(made)
    stops = stops_of(tmp_path)
    # Execution@1's first start is gone for execution@2 too, whose host removed its container.
    stopped(stops, 1, ONE.invocation or "")
    entered, go = threading.Event(), threading.Event()

    def hold() -> None:
        entered.set()
        go.wait(10)

    watched = _Watched(made.broker(), held=hold)
    one = restarted(made, brokers=lambda at: watched)
    results: list[DecisionResult] = []
    thread = threading.Thread(target=lambda: results.append(made.send_attempt(one)))
    thread.start()
    assert entered.wait(10)

    def step(number: int) -> bool:
        # Execution@2 met the held lease, so execution@1's restart goes on and finishes.
        go.set()
        thread.join(10)
        return False

    two = made.sender(
        account=made.fresh_account(writer="9" * 32), writer="9" * 32, runner=TWO, stops=stops
    )
    polls = Polls(made.clock, step)
    other = made.send_attempt(two, polls)
    assert polls.polls >= 1
    assert results == [other]
    assert made.states() == {first: "Cancelled", second: "Abandoned"}
    assert made.kinds().count("cancel") == 1 and made.submits() == [first]


def test_a_taker_that_dies_partway_leaves_what_the_next_one_finishes() -> None:
    made = world()
    first_leg_sending(made)
    first, second = legs(made)

    def before(number: int, op: str, key: str) -> None:
        # The first restart dies once it has found the leg and abandoned its partner.
        if op == "create" and key.startswith("journal/") and made.kinds()[-1:] == ["ack"]:
            raise _Killed

    made.store.before = before
    with pytest.raises(_Killed):
        made.send_attempt(restarted(made))
    made.store.before = lambda number, op, key: None
    made.restart()
    assert made.states()[second] == "Abandoned" and "cancel" not in made.kinds()
    result = made.send_attempt(restarted(made, runner=AGAIN), lapsing(made))
    assert result.halt is not None and "its stage was taken over" in result.halt.reason
    assert made.states() == {first: "Cancelled", second: "Abandoned"}
    assert made.kinds().count("cancel") == 1 and made.submits() == [first]


def test_a_takeover_waits_on_a_held_lease_and_alarms_past_70_seconds() -> None:
    made = world()
    first_leg_sending(made)
    first, second = legs(made)
    key = account_lease_key(ACCOUNT)
    # A live handler holds the lease, and keeps renewing it, so it never runs out.
    lease = decode(made.store.blobs[key], Lease)
    ahead = made.clock.at + timedelta(days=1)
    made.store.put(
        key,
        encode(replace(lease, handler="9" * 32, taken=made.clock.at, expires=ahead, count=99)),
    )
    stop_at = int(WAITED_LONG // POLL) + 3
    polls = Polls(made.clock, lambda number: number >= stop_at)
    with pytest.raises(Stopped):
        made.send_attempt(restarted(made), polls)
    waits = [a for a in made.alarms.alarms if a.cause.startswith(TAKEOVER_WAIT_LONG.cause)]
    assert len(waits) == 1 and "has waited" in waits[0].reason
    # It stored nothing and journaled nothing while it waited.
    assert made.result_key(SEND_STAGE) not in made.store.blobs
    assert made.states() == {first: "Sending"}


def test_a_result_stored_while_the_takeover_waits_is_returned_unchanged() -> None:
    made = world()
    first_leg_sending(made)
    key = account_lease_key(ACCOUNT)
    lease = decode(made.store.blobs[key], Lease)
    ahead = made.clock.at + timedelta(days=1)
    made.store.put(
        key,
        encode(replace(lease, handler="9" * 32, taken=made.clock.at, expires=ahead, count=99)),
    )
    stored = _halted(made, "another taker's halt")

    def step(number: int) -> bool:
        if number == 3:
            made.store.put(made.result_key(SEND_STAGE), encode(stored))
        return False

    result = made.send_attempt(restarted(made), Polls(made.clock, step))
    assert result == stored


# The start's takeover


def _halted(made: SendWorld, reason: str) -> DecisionResult:
    """A halt stored as the decision's send result, as the supervisor stores one."""
    header = BlobHeader(
        format=2,
        deployment=DEPLOYMENT,
        run=made.run,
        stage=SEND_STAGE,
        kind=str(StageKind.CAPTURING),
        decision_at=made.at,
        inputs={},
        release=made.release,
        config_hashes=HASHES,
    )
    return DecisionResult(header, (), HaltRecord(reason, None, (), (), ()))


def start(made: SendWorld, runner=RESTARTED) -> StartSettle:
    return StartSettle(
        made.account,
        lambda at: made.broker(),
        made.storage(),
        made.clock,  # type: ignore[arg-type]
        decisions=(made.at,),
        day=FULL,
        deployment=DEPLOYMENT,
        run=made.run,
        release=made.release,
        config_hashes=dict(made.hashes),
        runner=runner,
        strategies=made.risked(),
    )


def test_the_start_takes_over_a_stage_whose_halt_the_supervisor_stored(capsys) -> None:
    made = world()
    first_leg_sending(made)
    first, second = legs(made)
    halt = encode(_halted(made, "an order in doubt passed its deadline"))
    made.store.put(made.result_key(SEND_STAGE), halt)
    assert start(made)() == ()
    assert made.states() == {first: "Cancelled", second: "Abandoned"}
    assert made.kinds().count("cancel") == 1 and made.submits() == [first]
    # The supervisor's halt stands, and the takeover's own goes to the host's journal.
    assert made.store.blobs[made.result_key(SEND_STAGE)] == halt
    assert "its stage was taken over" in capsys.readouterr().err
    # Its lookups are stored as the start's own, at the decision taken over.
    prefix = result_key(DEPLOYMENT, made.run, made.at, START_STAGE).rsplit("/", 1)[0]
    assert any(k.startswith(prefix) and "lookup" in k for k in made.store.blobs)
    # A second start finds nothing left and journals nothing more.
    kinds = made.kinds()
    assert start(made, AGAIN)() == ()
    assert made.kinds() == kinds


def test_the_start_leaves_a_stage_whose_runner_is_alive_or_whose_result_is_not_stored() -> None:
    made = world()
    first_leg_sending(made)
    first, _ = legs(made)
    # No send result is stored, so the stage is the send handler's to take over.
    assert start(made)() == ()
    assert made.states() == {first: "Sending"}
    made.store.put(made.result_key(SEND_STAGE), encode(_halted(made, "a halt")))
    # Execution@1's own start reads its claim's runner as alive.
    assert start(made, ONE)() == ()
    # And a process handed no runner takes nothing over.
    assert start(made, None)() == ()
    assert made.states() == {first: "Sending"}


def test_an_absent_lease_stops_no_takeover_as_it_stops_no_cancel() -> None:
    made = world()
    first_leg_sending(made)
    first, second = legs(made)
    # The lease is gone from its key, though the journal holds a sending.
    del made.store.blobs[account_lease_key(ACCOUNT)]
    result = made.send_attempt(restarted(made))
    assert result.halt is not None
    assert "the account's lease is absent" in result.halt.reason
    assert made.states() == {first: "Cancelled", second: "Abandoned"}


def test_a_partner_with_no_entry_leaves_its_accepted_leg_lone() -> None:
    from types import SimpleNamespace

    from ithildinruntime.core import OrderIntent
    from ithildinruntime.execution.order_path import lone_legs

    def leg(name: str) -> OrderIntent:
        return SimpleNamespace(client_order_id=name, strategy=CHAN)  # type: ignore[return-value]

    accepted = SimpleNamespace(state=OrderState.ACKNOWLEDGED, entries=[SimpleNamespace(seq=7)])
    view = SimpleNamespace(orders={"a": accepted}, through=SimpleNamespace(seq=9))
    assert lone_legs(view, [leg("a"), leg("b")]) == [("a", 9)]  # type: ignore[arg-type]
    whole = SimpleNamespace(state=OrderState.FILLED, entries=[SimpleNamespace(seq=8)])
    view.orders["b"] = whole
    assert lone_legs(view, [leg("a"), leg("b")]) == []  # type: ignore[arg-type]
