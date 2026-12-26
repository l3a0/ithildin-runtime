"""A dead runner's send stage is taken over, sending no new order, for #571.

The send handler that finds a claim whose runner is gone takes its stage over,
and so does each instance's start for a decision whose send result is already
stored. Either settles the plan under one hold of the account's lease: it
abandons each order never sent, settles each order in doubt and each cancel
left unanswered by lookup, cancels each accepted leg whose partner was not
accepted, and stores its halt before it lets the lease go. Every runner here is
made up, on one VM and one boot, and every figure is made up too.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from ithildinruntime.core import (
    LOSS_UNREAD,
    SEND_STAGE,
    START_STAGE,
    VALUATION_OUTPUT,
    BlobHeader,
    DecisionResult,
    Halt,
    HaltRecord,
    Lease,
    Mode,
    OrderState,
    Overdue,
    StageKind,
    Stopped,
    StoreUnavailable,
    account_halt_key,
    account_lease_key,
    claim_key,
    decode,
    encode,
    kill_switch_key,
    order_id,
    result_key,
)
from ithildinruntime.core.broker_step import (
    LATER_PARTNER,
    LEFT_ENTRY,
    NO_SITE,
    SEND_ENDS,
    later_partner,
)
from ithildinruntime.execution.alarms import TAKEN_OVER, TAKEOVER_WAIT_LONG
from ithildinruntime.execution.brokers.faults import CancelFault, Faults, OrderFault, ReadFault
from ithildinruntime.execution.lease import LeaseHeld
from ithildinruntime.execution.order_path import LOOKUPS_FOR, OrderPath
from ithildinruntime.execution.runner import claim_of
from ithildinruntime.execution.send import POLL, REPEAT, WAITED_LONG, passed_step
from ithildinruntime.execution.start import AGAIN_FOR, StartSettle
from ithildinruntime.execution.switch import KillSwitch
from ithildinruntime.runtime.ithildin.reads import _run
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


def read(made: SendWorld, name: str) -> int:
    """How many times this process has read `name` at the simulated broker."""
    return made.log.reads.get(name, 0)


def unlisted(made: SendWorld) -> None:
    """The broker's next read of its order list fails, as a takeover's lookup meets it."""
    failed = {("orders", read(made, "orders") + 1): ReadFault.FAILS}
    made.faults = replace(made.faults, reads=failed)


# The handler's takeover


def test_a_leg_a_kill_left_sending_is_settled_its_lone_leg_cancelled_and_the_halt_stored() -> None:
    made = world()
    first_leg_sending(made)
    first, second = legs(made)
    result = made.send_attempt(restarted(made))
    assert result.halt is not None
    reason = result.halt.reason
    gone = "holds another call's claim, whose runner is gone, so this one sends no new order"
    assert gone in reason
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
    lookups = read(made, "lookup")
    result = made.send_attempt(restarted(made))
    assert result.halt is not None
    assert made.states() == {first: "Cancelled", second: "Rejected"}
    # The cancel is looked up by the broker's id, and never sent a second time.
    assert read(made, "lookup") > lookups
    assert made.kinds().count("cancel") == 1


@pytest.mark.parametrize(("lost", "left"), [(False, "Cancelled"), (True, "CancelSent")])
def test_a_leg_whose_cancel_is_unanswered_leaves_its_accepted_partner_lone(
    lost: bool, left: str
) -> None:
    made = world(Faults(orders={order_id(CHAN, close_of(FULL), 2): OrderFault.LOSE_ANSWER}))
    # The second leg's answer is lost and the order list cannot be read, so execution@1 holds it
    # in doubt and cancels the first leg. It dies as the journal is to take that cancel's answer,
    # once the broker has cancelled the first leg.
    count = read(made, "orders")
    failed = {("orders", count + n): ReadFault.FAILS for n in range(1, 20)}
    made.faults = replace(made.faults, reads=failed)
    killed_when(made, lambda kinds: kinds[-1:] == ["cancel"])
    made.faults = replace(made.faults, reads={})
    first, second = legs(made)
    assert made.states() == {first: "CancelSent", second: "InDoubt"}
    hooked = made.store.after

    def after_(number: int, op: str, key: str) -> None:
        hooked(number, op, key)
        # The partner is found accepted, and the hold then passes 30s, so no lookup settles the
        # first leg's cancel.
        found = made.states()[second] == "Acknowledged"
        if op == "create" and key.startswith("journal/") and found:
            made.store.after = hooked
            made.clock.elapsed += LOOKUPS_FOR

    made.store.after = after_
    if lost:
        # The partner's own cancel lands and its answer is lost. The takeover reads the order list
        # once and looks up once before it finds the partner, and every read after those fails.
        after = {(name, read(made, name) + n) for name in ("orders", "lookup") for n in range(2, 9)}
        made.faults = replace(
            made.faults,
            cancels={second: CancelFault.LOSE_ANSWER},
            reads=dict.fromkeys(after, ReadFault.FAILS),
        )
    result = made.send_attempt(restarted(made))
    assert result.halt is not None
    assert f"the order {first} was not looked up" in result.halt.reason
    # A leg whose cancel has no answer may still fill, so the pair is not whole, and the
    # accepted partner is cancelled rather than left working alone.
    assert made.states() == {first: "CancelSent", second: left}
    assert made.kinds().count("cancel") == 2
    # Two cancels with no answer still leave the pair for a person to check at the broker.
    key = claim_key(DEPLOYMENT, made.run, made.at)
    assert f"{TAKEN_OVER.cause}:{key}#{CHAN}:{ACCOUNT}" in taken(made)


def _kill(made: SendWorld, says: str) -> None:
    """Pull the kill switch, with each cancel its pass sends left unanswered."""
    made.store.put(kill_switch_key(ACCOUNT), b'{"pulled": "drill"}')
    pulled = KillSwitch(
        made.account,
        lambda at: made.broker(),
        made.store,  # type: ignore[arg-type]
        made.storage(),
        made.clock,  # type: ignore[arg-type]
        decisions=(made.at,),
        deployment=DEPLOYMENT,
        run=made.run,
        release=made.release,
        config_hashes=dict(made.hashes),
        closed=False,
    )
    # The pass pages its own late cancels with the switch's step, and ends its run unfinished.
    with pytest.raises((Halt, Overdue), match=says):
        pulled(lambda: None)


@pytest.mark.parametrize(
    "switch",
    [
        "pulled",
        "unreadable",
        "cleared",
        "pulled, journal down",
        "cleared, journal down",
        "pulled, on shadow",
        "cleared, on shadow",
    ],
)
def test_a_pair_the_kill_switch_left_unanswered_pages_the_switchs_own_step(switch: str) -> None:
    made = world()
    # Execution@1 has both legs acknowledged, and dies before its send result is stored.
    made.send_attempt(made.sender(runner=ONE))
    made.restart()
    first, second = legs(made)
    assert made.states() == {first: "Acknowledged", second: "Acknowledged"}
    # The kill switch is pulled, and its cancels land with every answer and lookup lost.
    lost = dict.fromkeys((first, second), CancelFault.LOSE_CONFIRMATION)
    made.faults = replace(made.faults, cancels=lost)
    _kill(made, "The account's kill switch is pulled")
    assert made.states() == {first: "CancelSent", second: "CancelSent"}
    if switch == "unreadable":
        made.store.refuse(("head", kill_switch_key(ACCOUNT)))
    elif switch.startswith("cleared"):
        del made.store.blobs[kill_switch_key(ACCOUNT)]
    if switch.endswith("on shadow"):
        # The takeover's process runs on shadow.
        made.mode = Mode.SHADOW
        made.restart()
    hooked = made.store.before
    down: list[bool] = []
    if switch.endswith("journal down"):

        def before(number: int, op: str, key: str) -> None:
            hooked(number, op, key)
            # The journal stops answering once the takeover holds the lease, so it never sees
            # the switch's cancels, and stays down.
            if key.startswith("journal/") and down:
                raise StoreUnavailable(key, "the store did not answer")
            if "lease" in key and op not in ("get", "head"):
                down.append(True)

        made.store.before = before
    seen = len(made.alarms.alarms)
    result = made.send_attempt(restarted(made))
    made.store.before = hooked
    assert result.halt is not None
    (page,) = [a.reason for a in made.alarms.alarms[seen:] if a.cause.startswith(TAKEN_OVER.cause)]
    # Under a switch that is pulled, or reads as pulled, the page gives the switch's own step for
    # both legs, never the pair's rule that would leave one to fill.
    every = "and every other order still open in the account at once"
    assert bool(down) == switch.endswith("journal down")
    if switch == "cleared, on shadow":
        # Shadow has no site to act at, so the pair's rule gives way to saying so.
        assert NO_SITE[0].upper() + NO_SITE[1:] in page and "kill switch is pulled" not in page
        assert LATER_PARTNER not in page
    elif switch.startswith("cleared"):
        assert every not in page and "leave the rest to fill" in page
        # A journal that could not be read hides the switch's cancels, so the page never reads
        # the pair as whole.
        assert ("The journal could not be read, so a cancel" in page) == bool(down)
        assert "the pair is whole" not in page
    else:
        unread = "could not be read (kill switch unreadable"
        said = unread if switch == "unreadable" else "is pulled"
        assert f"The account's kill switch {said}" in page
        assert "The platform's cancel cutoff is " in page
        if switch == "pulled, on shadow":
            # Shadow has no site to act at, and its page still says what the switch reads.
            assert f"The account's kill switch is pulled, so {NO_SITE}" in page
            return
        assert every in page and "leave the rest to fill" not in page
        if down:
            # The journal held no answer, so every leg is named by the platform's own id.
            assert "the journal could not be read after the takeover" in page
            assert f"{first} to buy 3 GLD and {second} to sell 5 USO" in page
        else:
            assert "sim-o-1 to buy 3 GLD and sim-o-2 to sell 5 USO" in page


@pytest.mark.parametrize("pulled", [False, True])
def test_a_failed_lookup_still_cancels_the_lone_leg_and_pages_the_order_in_doubt(
    pulled: bool,
) -> None:
    made = world()
    # The first leg is acknowledged, and execution@1 dies once the broker placed the second.
    killed_when(made, lambda kinds: kinds.count("sending") == 2 and len(made.submits()) == 2)
    first, second = legs(made)
    assert made.states() == {first: "Acknowledged", second: "Sending"}
    unlisted(made)
    if pulled:
        made.store.put(kill_switch_key(ACCOUNT), b'{"pulled": "drill"}')
    result = made.send_attempt(restarted(made))
    assert result.halt is not None
    assert f"the order list that maps {second} could not be read" in result.halt.reason
    # The partner stays in doubt, and the lone leg is cancelled all the same.
    assert made.states() == {first: "Cancelled", second: "InDoubt"}
    key = claim_key(DEPLOYMENT, made.run, made.at)
    assert taken(made) == [
        f"{TAKEN_OVER.cause}:{key}#0:{ACCOUNT}",
        f"{TAKEN_OVER.cause}:{key}#{CHAN}:{ACCOUNT}",
    ]
    # Every cancel was answered, so even under a pulled kill switch the pair gets the pair's rule.
    page = made.alarms.alarms[-1].reason
    assert "every other order still open" not in page and "kill switch is pulled" not in page


def test_a_cancel_the_takeover_tried_with_no_answer_gets_the_switchs_step(monkeypatch) -> None:
    made = world()
    first_leg_sending(made)
    first, second = legs(made)
    made.store.put(kill_switch_key(ACCOUNT), b'{"pulled": "drill"}')

    def halted(self, name, *args, **kwargs):  # type: ignore[no-untyped-def]
        raise Halt(f"the answer to the cancel of {name} could not be told")

    # The takeover's cancel of the lone leg halts, so the journal holds no answer for it.
    monkeypatch.setattr(OrderPath, "_cancel", halted)
    result = made.send_attempt(restarted(made))
    assert result.halt is not None
    assert made.states()[first] == "Acknowledged"
    (page,) = [a.reason for a in made.alarms.alarms if a.cause.startswith(TAKEN_OVER.cause)]
    # A cancel the takeover tried, with no answer, gets the switch's step as one the switch sent.
    broker = made.view().orders[first].broker_order_id
    assert f"The account's kill switch is pulled, so on the broker's site cancel {broker}" in page
    assert "every other order still open" in page and "leave the rest to fill" not in page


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
    listed = read(made, "orders")
    result = made.send_attempt(restarted(made))
    assert result.halt is not None
    assert f"the order {first} was not looked up, since the takeover had held" in (
        result.halt.reason
    )
    assert read(made, "orders") == listed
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
    listed, lookups = read(made, "orders"), read(made, "lookup")
    result = made.send_attempt(restarted(made))
    assert result.halt is not None
    assert f"the order {first} was not looked up" in result.halt.reason
    assert (read(made, "orders"), read(made, "lookup")) == (listed, lookups)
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
    one = restarted(made)
    results: list[DecisionResult] = []
    thread = threading.Thread(target=lambda: results.append(made.send_attempt(one)))

    def before(number: int, op: str, key: str) -> None:
        # Execution@1's restart holds the lease as it abandons the partner, and waits there.
        if threading.current_thread() is thread and op == "create" and key.startswith("journal/"):
            if not entered.is_set():
                entered.set()
                go.wait(10)

    made.store.before = before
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


def start(
    made: SendWorld, runner=RESTARTED, ended: Path | None = None, decisions=(), trading=True
) -> StartSettle:
    return StartSettle(
        made.account,
        lambda at: made.broker(),
        made.storage(),
        made.clock,  # type: ignore[arg-type]
        decisions=decisions or (made.at,),
        day=FULL,
        deployment=DEPLOYMENT,
        run=made.run,
        release=made.release,
        config_hashes=dict(made.hashes),
        runner=runner,
        ended=ended,
        strategies=made.risked(),
        trading=trading,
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
    # A second start finds nothing left, so it takes nothing over and journals nothing more.
    kinds = made.kinds()
    assert start(made, AGAIN)() == ()
    assert made.kinds() == kinds
    assert capsys.readouterr().err == ""


def test_the_start_cancels_an_accepted_leg_whose_partner_was_rejected() -> None:
    made = world(Faults(orders={order_id(CHAN, close_of(FULL), 2): OrderFault.REJECT}))
    # The second leg is rejected, and execution@1 dies before it cancels the first.
    killed_when(made, lambda kinds: kinds[-1:] == ["rejected"])
    first, second = legs(made)
    assert made.states() == {first: "Acknowledged", second: "Rejected"}
    made.store.put(made.result_key(SEND_STAGE), encode(_halted(made, "a halt")))
    # Every order is settled, so only the lone leg makes the start take the stage over.
    assert start(made)() == ()
    assert made.states() == {first: "Cancelled", second: "Rejected"}
    assert made.kinds().count("cancel") == 1
    # No page of the stored result names the cancel, so the start pages it.
    key = claim_key(DEPLOYMENT, made.run, made.at)
    (page,) = taken(made)
    assert page.startswith(f"{TAKEN_OVER.cause}:{key}#{CHAN}:{ACCOUNT}")
    broker = made.view().orders[first].broker_order_id
    reason = made.alarms.alarms[-1].reason
    assert f"The start took over {key}, whose runner is gone, and set out to cancel {broker}" in (
        reason
    )
    assert "On the broker's site, check that the pair stands as meant" in reason
    assert f"The legs stand so: {first} is Cancelled" in reason


def test_the_start_leaves_a_lone_leg_to_the_send_handler_while_no_result_is_stored() -> None:
    """A halted start's page promises a takeover only once the stage's result is stored."""
    made = world(Faults(orders={order_id(CHAN, close_of(FULL), 2): OrderFault.REJECT}))
    killed_when(made, lambda kinds: kinds[-1:] == ["rejected"])
    first, second = legs(made)
    assert made.states() == {first: "Acknowledged", second: "Rejected"}
    # The runner is gone, as above, but no result is stored, so the stage is the send handler's.
    assert made.result_key(SEND_STAGE) not in made.store.blobs
    kinds = made.kinds()
    assert start(made)() == ()
    assert made.states() == {first: "Acknowledged", second: "Rejected"}
    assert made.kinds() == kinds and taken(made) == []


def test_the_start_pages_the_partner_it_cancels_after_a_person_cancelled_a_leg(capsys) -> None:
    made = world()
    result = made.send_attempt(made.sender(runner=ONE))
    first, second = legs(made)
    assert result.halt is None
    made.store.put(made.result_key(SEND_STAGE), encode(result))
    # The second leg of a pair the stage left whole is cancelled, as a person's cancel leaves it.
    # It goes through the path here, so the journal holds the cancel as the start reads it.
    path = made.path()
    path.cancel(second, made.view().through.seq, lambda look: None, START_STAGE, made.at)
    made.restart()
    assert start(made)() == ()
    assert made.states() == {first: "Cancelled", second: "Cancelled"}
    # The page names the cancel, and the start's words say it followed a stored result.
    (page,) = [a.reason for a in made.alarms.alarms if a.cause.startswith(TAKEN_OVER.cause)]
    assert f"and set out to cancel {made.view().orders[first].broker_order_id} to buy 3" in page
    assert "On the broker's site, check that the pair stands as meant" in page
    assert f"{second} is Cancelled" in page.split("The legs stand so: ", 1)[1]
    err = capsys.readouterr().err
    assert "the stage's result is stored, so the start sends no new order" in err
    assert "another call's claim" not in err


def test_a_stop_the_starts_takeover_fires_names_the_stored_result(monkeypatch) -> None:
    made = world()
    first_leg_sending(made)
    made.store.put(made.result_key(SEND_STAGE), encode(_halted(made, "a halt")))
    real = made.keeper.loss_against

    def past(book, snapshot, stop, valuation, state, now):  # type: ignore[no-untyped-def]
        read = real(book, snapshot, stop, valuation, state, now)
        return replace(read, loss=read.bound + 1, past=True)

    # The day's loss at the clock's time reads past its stop once the takeover has cancelled.
    monkeypatch.setattr(made.keeper, "loss_against", past)
    start(made)()
    key = claim_key(DEPLOYMENT, made.run, made.at)
    # The firing names the start's own case, a runner gone after the stage's result was stored.
    reason = made.view().stop.standing.entry.reason
    assert reason.endswith(
        f"read after {key} named a runner that is gone, after the stage's result was stored"
    )


def test_the_start_abandons_a_planned_order_with_no_entry() -> None:
    made = world()
    # Execution@1 dies once its plan is journaled, before any order has an entry.
    killed_when(made, lambda kinds: kinds[-1:] == ["decision"])
    first, second = legs(made)
    made.store.put(made.result_key(SEND_STAGE), encode(_halted(made, "a halt")))
    assert start(made)() == ()
    assert made.states() == {first: "Abandoned", second: "Abandoned"}
    assert made.submits() == []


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
    from ithildinruntime.core import OrderIntent
    from ithildinruntime.execution.order_path import unhedged_legs

    def leg(name: str) -> OrderIntent:
        return SimpleNamespace(client_order_id=name, strategy=CHAN)  # type: ignore[return-value]

    accepted = SimpleNamespace(state=OrderState.ACKNOWLEDGED, entries=[SimpleNamespace(seq=7)])
    view = SimpleNamespace(orders={"a": accepted}, through=SimpleNamespace(seq=9))
    assert unhedged_legs(view, [leg("a"), leg("b")]) == [("a", 9)]  # type: ignore[arg-type]
    whole = SimpleNamespace(state=OrderState.FILLED, entries=[SimpleNamespace(seq=8)])
    view.orders["b"] = whole
    assert unhedged_legs(view, [leg("a"), leg("b")]) == []  # type: ignore[arg-type]


# What a takeover that cannot finish leaves


def test_a_process_with_no_runner_names_an_order_in_doubt_and_alarms_on_it() -> None:
    first = order_id(CHAN, close_of(FULL), 1)
    made = world(Faults(orders={first: OrderFault.LOSE_ANSWER}))
    result = made.send_attempt(made.sender(runner=ONE))
    assert result.halt is not None
    made.alarms.alarms.clear()
    # A process the host handed no runner cannot tell a dead runner from a live one, so it only
    # halts, and each order in doubt pages under a cause of its own.
    again = made.send_attempt(made.sender(writer="f" * 32, runner=None))
    assert again.halt is not None and "in doubt" in again.halt.reason
    assert "its stage was taken over" not in again.halt.reason
    key = claim_key(DEPLOYMENT, made.run, made.at)
    claimed = [a.cause for a in made.alarms.alarms if a.cause.startswith("execution.claim")]
    assert claimed == [f"execution.claim-taken:{key}#0:{ACCOUNT}"]
    assert taken(made) == [] and "cancel" not in made.kinds()


def test_a_takeover_whose_broker_cannot_be_built_halts_and_cancels_nothing() -> None:
    made = world()
    first_leg_sending(made)
    first, second = legs(made)

    def built(at):
        raise Halt("the broker's key could not be read")

    result = made.send_attempt(restarted(made, brokers=built))
    assert result.halt is not None
    assert "Its stage was not taken over, and nothing is cancelled" in result.halt.reason
    assert "no broker was built: the broker's key could not be read" in result.halt.reason
    assert made.states() == {first: "Sending"} and "cancel" not in made.kinds()
    key = claim_key(DEPLOYMENT, made.run, made.at)
    claimed = [a.cause for a in made.alarms.alarms if a.cause.startswith("execution.claim")]
    assert claimed == [f"execution.claim-taken:{key}#0:{ACCOUNT}"]


def test_a_store_that_stops_answering_ends_the_takeover_and_pages_each_leg_unread() -> None:
    made = world()
    first_leg_sending(made)
    first, second = legs(made)
    hooked = made.store.before

    def before(number: int, op: str, key: str) -> None:
        hooked(number, op, key)
        # The journal stops answering as the takeover is to abandon the partner.
        if op == "create" and key.startswith("journal/") and made.kinds()[-1:] == ["sending"]:
            raise StoreUnavailable(key, "the store did not answer")

    made.store.before = before
    result = made.send_attempt(restarted(made))
    made.store.before = hooked
    assert result.halt is not None
    assert "the journal could not be read after the takeover" in result.halt.reason
    # No cancel goes out that the journal could not take, and the store's outage paged.
    assert "cancel" not in made.kinds() and made.submits() == [first]
    assert any(a.cause.startswith("storage.outage") for a in made.alarms.alarms)
    # Where each leg stands is not known, so the pair pages with both named for the broker's site.
    key = claim_key(DEPLOYMENT, made.run, made.at)
    assert taken(made) == [f"{TAKEN_OVER.cause}:{key}#{CHAN}:{ACCOUNT}"]
    (paged,) = [a.reason for a in made.alarms.alarms if a.cause.startswith(TAKEN_OVER.cause)]
    assert first in paged and second in paged
    # A cancel the journal held could not be seen, so the page never reads the pair as whole.
    assert "The journal could not be read, so a cancel" in paged
    assert "the pair is whole" not in paged


@pytest.mark.parametrize("pulled", [False, True])
def test_a_store_that_stops_answering_after_a_cancel_pages_that_cancel_as_unanswered(
    pulled: bool,
) -> None:
    made = world()
    first_leg_sending(made)
    first, second = legs(made)
    if pulled:
        made.store.put(kill_switch_key(ACCOUNT), b'{"pulled": "drill"}')
    hooked = made.store.before
    down: list[bool] = []

    def before(number: int, op: str, key: str) -> None:
        hooked(number, op, key)
        # The journal stops answering once the broker took the lone leg's cancel, and stays down.
        if key.startswith("journal/") and (down or made.kinds()[-1:] == ["cancel"]):
            down.append(True)
            raise StoreUnavailable(key, "the store did not answer")

    made.store.before = before
    result = made.send_attempt(restarted(made))
    made.store.before = hooked
    assert result.halt is not None
    assert "the journal could not be read after the takeover" in result.halt.reason
    assert made.kinds().count("cancel") == 1
    # The cancel reached the broker and its answer was never journaled, so the page says so.
    (paged,) = [a.reason for a in made.alarms.alarms if a.cause.startswith(TAKEN_OVER.cause)]
    if pulled:
        # Only the journal stopped answering, so the switch reads as pulled, and its step names
        # every leg, since where none stands can be read.
        assert "The account's kill switch is pulled" in paged
        assert f"cancel {first} to buy 3 GLD and {second} to sell 5 USO and every other" in paged
        assert "leave the rest to fill" not in paged
        # The switch's step cancels every open order, so nothing beside it says to spare one.
        assert LATER_PARTNER not in paged
    else:
        assert f"sent or tried to send a cancel of {first}, and this page holds no answer" in paged
        assert second in paged
        # The journal's outage hides any cancel it held, so the page says so beside its own.
        assert "The journal could not be read, so a cancel" in paged
        assert "the pair is whole" not in paged
        # No view shows whether a later decision counted a leg, so the page has a person look.
        assert LATER_PARTNER in paged


@pytest.mark.parametrize("pulled", [False, True])
def test_a_store_that_stops_answering_pages_a_lone_order_for_a_lookup(pulled: bool) -> None:
    made = SendWorld(CLOSES, faults=Faults())
    made.ready(close_of(FULL), {CHAN: {GLD: 3}})
    first_leg_sending(made)
    if pulled:
        made.store.put(kill_switch_key(ACCOUNT), b'{"pulled": "drill"}')
    view = made.view()
    (only,) = (o.client_order_id for o in view.decisions[view.decided[made.at]].orders)
    hooked = made.store.before

    def before(number: int, op: str, key: str) -> None:
        hooked(number, op, key)
        # The journal stops answering as the takeover is to journal its lookup.
        if op == "create" and key.startswith("journal/") and made.kinds()[-1:] == ["sending"]:
            raise StoreUnavailable(key, "the store did not answer")

    made.store.before = before
    result = made.send_attempt(restarted(made))
    made.store.before = hooked
    assert result.halt is not None
    # A strategy of one order has no pair, so its page asks for that order to be looked up,
    # unless the kill switch is pulled, which may have sent a cancel the journal never showed.
    (paged,) = [a.reason for a in made.alarms.alarms if a.cause.startswith(TAKEN_OVER.cause)]
    if pulled:
        said = f"The account's kill switch is pulled, so on the broker's site cancel {only}"
        assert said in paged
        assert "look up" not in paged
    else:
        assert LATER_PARTNER not in paged
        assert f"look up {only} to buy 3 GLD, since the journal could not be read" in paged


def test_the_start_journals_its_lookups_under_its_own_stage() -> None:
    made = world()
    first_leg_sending(made)
    made.store.put(made.result_key(SEND_STAGE), encode(_halted(made, "a halt")))
    before = set(made.view().reads)
    assert start(made)() == ()
    added = [entry for n, entry in made.view().reads.items() if n not in before]
    assert added and {(e.stage, e.decision_at) for e in added} == {(START_STAGE, made.at)}
    prefix = result_key(DEPLOYMENT, made.run, made.at, START_STAGE).rsplit("/", 1)[0]
    assert all(e.ref.key.startswith(prefix) for e in added)


def test_the_handler_journals_its_lookups_under_the_send_stage() -> None:
    made = world()
    first_leg_sending(made)
    before = set(made.view().reads)
    made.send_attempt(restarted(made))
    added = [entry for n, entry in made.view().reads.items() if n not in before]
    assert added and {(e.stage, e.decision_at) for e in added} == {(SEND_STAGE, made.at)}


def test_a_takeover_fault_at_the_start_is_returned_for_its_page(capsys) -> None:
    made = world()
    first_leg_sending(made)
    made.store.put(made.result_key(SEND_STAGE), encode(_halted(made, "a halt")))
    settle = start(made)
    settle._brokers = lambda at: (_ for _ in ()).throw(Halt("no key"))  # type: ignore[assignment]
    (fault,) = settle()
    assert fault.startswith(f"the takeover of the send stage at {made.at.isoformat()}")
    hooked = made.store.before

    def before(number: int, op: str, key: str) -> None:
        hooked(number, op, key)
        if op == "create" and key.startswith("journal/"):
            raise StoreUnavailable(key, "the store did not answer")

    made.store.before = before
    made.alarms.alarms.clear()
    # A takeover the store ends still pages each leg it could not read, as the handler's does.
    assert start(made)() == ()
    key = claim_key(DEPLOYMENT, made.run, made.at)
    assert taken(made) == [f"{TAKEN_OVER.cause}:{key}#{CHAN}:{ACCOUNT}"]


def test_the_start_ends_its_wait_on_a_held_lease_when_the_process_ends() -> None:
    made = world()
    first_leg_sending(made)
    first, _ = legs(made)
    made.store.put(made.result_key(SEND_STAGE), encode(_halted(made, "a halt")))
    key = account_lease_key(ACCOUNT)
    lease = decode(made.store.blobs[key], Lease)
    ahead = made.clock.at + timedelta(days=1)
    made.store.put(
        key,
        encode(replace(lease, handler="9" * 32, taken=made.clock.at, expires=ahead, count=99)),
    )
    pauses: list[float] = []

    def pause(seconds: float) -> bool:
        pauses.append(seconds)
        return len(pauses) >= 3

    assert start(made)(lambda: False, pause) == ()
    assert pauses == [POLL] * 3
    assert made.states() == {first: "Sending"}


def test_the_start_takes_over_no_decision_after_its_clock() -> None:
    made = world()
    first_leg_sending(made)
    first, _ = legs(made)
    made.store.put(made.result_key(SEND_STAGE), encode(_halted(made, "a halt")))
    made.clock.at = made.at - timedelta(seconds=1)
    assert start(made)() == ()
    assert made.states() == {first: "Sending"}


def test_the_wait_alarms_only_past_70_seconds_and_again_each_hour() -> None:
    made = world()
    first_leg_sending(made)
    key = account_lease_key(ACCOUNT)
    lease = decode(made.store.blobs[key], Lease)
    ahead = made.clock.at + timedelta(days=2)
    made.store.put(
        key,
        encode(replace(lease, handler="9" * 32, taken=made.clock.at, expires=ahead, count=99)),
    )
    seen: list[int] = []
    started = made.clock.monotonic()

    def step(number: int) -> bool:
        waits = [a for a in made.alarms.alarms if a.cause.startswith(TAKEOVER_WAIT_LONG.cause)]
        seen.append(len(waits))
        return made.clock.monotonic() - started > WAITED_LONG + REPEAT + POLL

    with pytest.raises(Stopped):
        made.send_attempt(restarted(made), Polls(made.clock, step))
    polls_to_70 = int(WAITED_LONG // POLL)
    # No alarm by the poll at 70 seconds, one at the next, and a second an hour later.
    # Each poll records the alarms after the check made before it, two seconds earlier.
    assert seen[polls_to_70] == 0 and seen[polls_to_70 + 1] == 1
    assert seen[-1] == 2


def test_a_lone_leg_is_read_within_its_own_strategy_and_cites_its_newest_broken_partner() -> None:
    from ithildinruntime.execution.order_path import unhedged_legs

    def leg(name: str, strategy: str) -> object:
        return SimpleNamespace(client_order_id=name, strategy=strategy)

    def order(state: OrderState, seq: int) -> object:
        return SimpleNamespace(state=state, entries=[SimpleNamespace(seq=seq)])

    view = SimpleNamespace(
        orders={
            # Strategy a: one leg accepted, two partners refused at entries 7 and 8.
            "a1": order(OrderState.ACKNOWLEDGED, 3),
            "a2": order(OrderState.REFUSED, 7),
            "a3": order(OrderState.REFUSED, 8),
            # Strategy b: both legs accepted, so whole.
            "b1": order(OrderState.ACKNOWLEDGED, 4),
            "b2": order(OrderState.ACKNOWLEDGED, 5),
        },
        through=SimpleNamespace(seq=9),
    )
    legs = [leg("a1", "a"), leg("a2", "a"), leg("a3", "a"), leg("b1", "b"), leg("b2", "b")]
    # Only strategy a's accepted leg is lone, and its cancel cites the newer refusal.
    assert unhedged_legs(view, legs) == [("a1", 8)]  # type: ignore[arg-type]


def test_a_takeover_of_a_journaled_plan_fires_no_stop_on_a_loss_it_cannot_read() -> None:
    made = world()
    # Execution@1 dies once its plan is journaled, so the takeover finds the plan in the journal.
    killed_when(made, lambda kinds: kinds[-1:] == ["decision"])
    made.store.refuse(("get", made.key(VALUATION_OUTPUT)))
    result = made.send_attempt(restarted(made))
    assert result.halt is not None and "its stage was taken over" in result.halt.reason
    # A journaled plan shows the dead runner read the loss before it planned, so an unread loss
    # fires nothing, as a claim's halt with a plan fires nothing.
    assert "The day's loss could not be read" in result.halt.reason
    assert not [k for k in made.kinds() if k.startswith("stop_")]


@pytest.mark.parametrize("before", ["an-order-sent", "nothing-sent"])
def test_a_takeover_of_a_plan_never_journaled_fires_the_stop_on_a_loss_it_cannot_read(
    before: str,
) -> None:
    """An account whose journal holds no `sending` entry fires nothing and holds nothing."""
    made = world()
    if before == "an-order-sent":
        assert made.send_stage().halt is None
        made.ready(close_of(DAYS[1]), {CHAN: {GLD: 6, USO: -10}})
    # Execution@1 dies as its plan is to be journaled, so the journal holds no plan for it.
    killed_when(made, lambda kinds: True)
    assert made.view().decided.get(made.at) is None
    # Missing rather than refused, since a store that does not answer takes no hold either.
    made.store.drop(made.key(VALUATION_OUTPUT))
    result = made.send_attempt(restarted(made))
    assert result.halt is not None and "its stage was taken over" in result.halt.reason
    stops = [k for k in made.kinds() if k.startswith("stop_")]
    held = account_halt_key(ACCOUNT, "execution", LOSS_UNREAD, made.at, 1)
    if before == "nothing-sent":
        assert stops == [] and f"held at {held}" not in result.halt.reason
        return
    # No plan shows the dead runner never read the loss, so an unread loss fires the stop, and
    # the loss holds the account until a person clears it.
    assert stops
    assert f"The account is held at {held}" in result.halt.reason


def test_a_halt_storing_the_takeovers_result_passes_through_unworded(monkeypatch) -> None:
    made = world()
    first_leg_sending(made)
    first, second = legs(made)

    def refused(self, key, result):
        raise Halt("the store refused the result")

    monkeypatch.setattr(type(made.storage()), "put_result", refused)
    result = made.send_attempt(restarted(made))
    # The takeover cancelled its lone leg, so its halt never reads as one that cancelled nothing.
    assert result.halt is not None and result.halt.reason == "the store refused the result"
    assert made.states() == {first: "Cancelled", second: "Abandoned"}


# The takeover of a stage another VM claimed, for #788

# Execution@1 on the VM a refresh put in the place of `ONE`'s.
NEW_VM = replace(ONE, vm="i-0fedcba9876543210", boot="1" * 8 + ONE.boot[8:], invocation="e" * 32)  # type: ignore[index]


def ended_list(tmp_path: Path, *vms: str | None) -> Path:
    path = tmp_path / "ended"
    path.write_text("".join(f"{vm}\n" for vm in vms))
    return path


def looks(settle: StartSettle) -> tuple[str, ...]:
    """What one look says: each stage it passes by, then each fault."""
    passed: list[str] = []
    faults = settle.ended(
        lambda: False, lambda seconds: False, lambda at, said: passed.append(said)
    )
    return (*passed, *faults)


def test_a_new_vm_waits_for_the_old_ones_stage_then_takes_it_over_with_no_new_order(
    tmp_path: Path,
) -> None:
    made = world()
    first_leg_sending(made)
    first, second = legs(made)
    ended = ended_list(tmp_path)
    stage = made.sender(
        account=made.fresh_account(writer="9" * 32), writer="9" * 32, runner=NEW_VM, ended=ended
    )
    kinds = made.kinds()

    def step(number: int) -> bool:
        if number == 3:
            # Nothing is touched while the old VM could still be running.
            assert made.kinds() == kinds and made.states() == {first: "Sending"}
            ended_list(tmp_path, ONE.vm)
        return False

    polls = Polls(made.clock, step)
    result = made.send_attempt(stage, polls)
    assert polls.polls >= 3
    assert result.halt is not None and "its stage was taken over" in result.halt.reason
    assert made.states() == {first: "Cancelled", second: "Abandoned"}
    # The one order the old VM sent is the one order sent.
    assert made.submits() == [first] and made.kinds().count("cancel") == 1
    # Once the halt is stored, the next decision plans its own pair and sends it.
    made.store.put(made.result_key(SEND_STAGE), encode(result))
    made.ready(close_of(after(FULL)), PAIR)
    later = made.send_attempt(made.sender(runner=NEW_VM, ended=ended))
    assert later.halt is None, later.halt.reason
    assert len(made.submits()) == 3


def test_a_stage_whose_vm_has_already_ended_is_taken_over_at_once(
    monkeypatch, tmp_path: Path
) -> None:
    made = world()
    first_leg_sending(made)
    first, second = legs(made)
    ended = ended_list(tmp_path, ONE.vm)
    polls = Polls(made.clock, lambda number: False)
    stage, read = made.sender(runner=NEW_VM, ended=ended), []
    loss = stage._account.loss

    def spied(*args, **kwargs):
        read.append(kwargs.get("after", ""))
        return loss(*args, **kwargs)

    monkeypatch.setattr(stage._account, "loss", spied)
    result = made.send_attempt(stage, polls)
    assert result.halt is not None and "its stage was taken over" in result.halt.reason
    assert polls.polls == 0
    # The wait on a live runner's claim, which reads the day's loss first, never starts.
    assert not [said for said in read if "live call" in said]
    assert made.states() == {first: "Cancelled", second: "Abandoned"}


def test_a_later_look_takes_over_the_stored_stage_of_a_vm_that_has_ended(
    tmp_path: Path, capsys
) -> None:
    made = world()
    first_leg_sending(made)
    first, second = legs(made)
    halt = encode(_halted(made, "an order in doubt passed its deadline"))
    made.store.put(made.result_key(SEND_STAGE), halt)
    ended = ended_list(tmp_path)
    settle = start(made, NEW_VM, ended)
    assert settle.watches
    # The start's own look, and one with the old VM still up, find its claim alive.
    assert settle() == () and looks(settle) == ()
    assert made.states() == {first: "Sending"}
    # So does a look while the list names only another VM.
    ended_list(tmp_path, "i-0aaaaaaaaaaaaaaaa")
    assert looks(settle) == () and made.states() == {first: "Sending"}
    ended_list(tmp_path, ONE.vm)
    assert looks(settle) == ()
    assert made.states() == {first: "Cancelled", second: "Abandoned"}
    assert made.kinds().count("cancel") == 1 and made.submits() == [first]
    assert made.store.blobs[made.result_key(SEND_STAGE)] == halt
    assert "its stage was taken over" in capsys.readouterr().err
    # It is done with that decision, so it reads the store for it no more.
    reads = made.store.calls
    assert looks(settle) == () and made.store.calls == reads


def test_a_look_leaves_a_stage_with_no_stored_result_until_one_is_stored(tmp_path: Path) -> None:
    made = world()
    first_leg_sending(made)
    first, second = legs(made)
    settle = start(made, NEW_VM, ended_list(tmp_path, ONE.vm))
    assert looks(settle) == () and made.states() == {first: "Sending"}
    made.store.put(made.result_key(SEND_STAGE), encode(_halted(made, "a halt")))
    assert looks(settle) == ()
    assert made.states() == {first: "Cancelled", second: "Abandoned"}


def test_a_look_takes_over_no_stage_this_vm_claimed_and_none_after_its_clock(
    tmp_path: Path,
) -> None:
    made = world()
    first_leg_sending(made)
    first, _ = legs(made)
    made.store.put(made.result_key(SEND_STAGE), encode(_halted(made, "a halt")))
    # Execution@1 restarted on the same VM: step 6's to take over, never a later look's.
    ended = ended_list(tmp_path, "i-0aaaaaaaaaaaaaaaa")
    assert looks(start(made, RESTARTED, ended)) == ()
    assert made.states() == {first: "Sending"}
    made.clock.at = made.at - timedelta(seconds=1)
    assert looks(start(made, NEW_VM, ended_list(tmp_path, ONE.vm))) == ()
    assert made.states() == {first: "Sending"}


def test_a_look_that_meets_a_fault_returns_it_once_and_the_next_look_tries_again(
    tmp_path: Path,
) -> None:
    made = world()
    first_leg_sending(made)
    first, second = legs(made)
    made.store.put(made.result_key(SEND_STAGE), encode(_halted(made, "a halt")))
    settle = start(made, NEW_VM, ended_list(tmp_path, ONE.vm))
    brokers = settle._brokers
    settle._brokers = lambda at: (_ for _ in ()).throw(Halt("no key"))  # type: ignore[assignment]
    (fault,) = looks(settle)
    assert fault.startswith(f"the takeover of the send stage at {made.at.isoformat()}")
    assert fault.endswith("Execution tries that takeover again every 20 seconds")
    # A fault that lasts is returned once, and the stage waits for a look that meets none.
    assert looks(settle) == () and made.states() == {first: "Sending"}
    settle._brokers = brokers
    assert looks(settle) == ()
    assert made.states() == {first: "Cancelled", second: "Abandoned"}
    assert made.submits() == [first] and made.kinds().count("cancel") == 1


@pytest.mark.parametrize("what", ["claim.json", "journal/", "leases/"])
def test_a_store_that_fails_inside_a_later_takeover_leaves_it_for_the_next_look(
    tmp_path: Path, what: str
) -> None:
    made = world()
    first_leg_sending(made)
    first, second = legs(made)
    made.store.put(made.result_key(SEND_STAGE), encode(_halted(made, "a halt")))
    settle = start(made, NEW_VM, ended_list(tmp_path, ONE.vm))
    seen: list[str] = []

    def before(number: int, op: str, key: str) -> None:
        if what in key:
            seen.append(key)
            # The look's own first read of the claim answers, so the takeover begins.
            if what != "claim.json" or len(seen) > 1:
                raise StoreUnavailable(key, "the store did not answer")

    made.store.before = before
    assert len(looks(settle)) == 1 and seen
    assert made.states() == {first: "Sending"}
    made.store.before = lambda number, op, key: None
    assert looks(settle) == ()
    assert made.states() == {first: "Cancelled", second: "Abandoned"}
    assert made.submits() == [first] and made.kinds().count("cancel") == 1


@pytest.mark.parametrize("what", ["a journal write", "a broker read"])
def test_a_takeover_that_left_a_leg_resting_is_made_again_by_the_next_look(
    tmp_path: Path, what: str
) -> None:
    """It ran to its end and raised nothing, so only what it left says to look again."""
    made = world()
    first_leg_sending(made)
    first, second = legs(made)
    made.store.put(made.result_key(SEND_STAGE), encode(_halted(made, "a halt")))
    settle = start(made, NEW_VM, ended_list(tmp_path, ONE.vm))
    if what == "a broker read":
        unlisted(made)
    else:

        def before(number: int, op: str, key: str) -> None:
            if op == "create" and key.startswith("journal/"):
                raise StoreUnavailable(key, "the store did not answer")

        made.store.before = before
    looks(settle)
    assert made.states()[first] in ("Sending", "InDoubt") and not settle._looked
    made.store.before = lambda number, op, key: None
    assert looks(settle) == ()
    assert made.states() == {first: "Cancelled", second: "Abandoned"}
    assert made.submits() == [first] and settle._looked == {made.at}


def test_a_stage_a_takeover_cannot_finish_is_taken_over_for_ten_minutes_and_no_longer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = world()
    first_leg_sending(made)
    made.store.put(made.result_key(SEND_STAGE), encode(_halted(made, "a halt")))
    settle = start(made, NEW_VM, ended_list(tmp_path, ONE.vm))
    taken: list[datetime] = []
    monkeypatch.setattr(settle, "_take", lambda at, *a: taken.append(at) or "left as it was")
    at = [0.0]
    monkeypatch.setattr(made.clock, "monotonic", lambda: at[0])
    assert AGAIN_FOR == 600.0
    for at[0] in (0.0, 599.0, 600.0, 620.0):
        assert looks(settle) == ()
    assert taken == [made.at] * 3 and settle._looked == {made.at}


@pytest.mark.parametrize("earlier", ["no result", "a claim that reads as alive"])
def test_a_look_passes_an_earlier_decision_it_leaves_and_takes_the_later_one_over(
    tmp_path: Path, earlier: str
) -> None:
    made = world()
    first_leg_sending(made)
    first, second = legs(made)
    made.store.put(made.result_key(SEND_STAGE), encode(_halted(made, "a halt")))
    before = made.at - timedelta(minutes=5)
    if earlier != "no result":
        alive = replace(ONE, vm="i-0aaaaaaaaaaaaaaaa")
        halt = _halted(made, "a halt")
        halt = replace(halt, header=replace(halt.header, decision_at=before))
        made.store.put(result_key(DEPLOYMENT, made.run, before, SEND_STAGE), encode(halt))
        claim = claim_of("dead", "f" * 32, alive)
        made.store.put(claim_key(DEPLOYMENT, made.run, before), encode(claim))
    settle = start(made, NEW_VM, ended_list(tmp_path, ONE.vm), decisions=(before, made.at))
    assert looks(settle) == ()
    assert made.states() == {first: "Cancelled", second: "Abandoned"}
    assert settle._looked == {made.at}


def _a_later_decision(
    tmp_path: Path, dies: Callable[[SendWorld], None] = first_leg_sending
) -> tuple[SendWorld, StartSettle, datetime]:
    """A stored stage of an ended VM an hour before the close, and the decision 20 minutes after it.

    The broker still takes a cancel there, so a takeover that should not run would show."""
    made = SendWorld(CLOSES, faults=Faults())
    made.ready(close_of(after(FULL)) - timedelta(minutes=60), PAIR)
    dies(made)
    made.store.put(made.result_key(SEND_STAGE), encode(_halted(made, "a halt")))
    later = made.at + timedelta(minutes=20)
    ended = ended_list(tmp_path, ONE.vm)
    last = later + timedelta(minutes=20)
    return made, start(made, NEW_VM, ended, decisions=(made.at, later, last)), later


def test_no_look_takes_a_stage_over_once_a_later_decision_is_due_and_it_says_so_once(
    tmp_path: Path,
) -> None:
    """The later plan may count on the leg a takeover would cancel, which would leave it alone."""
    made, settle, later = _a_later_decision(tmp_path)
    states, kinds = made.states(), made.kinds()
    made.clock.at = later
    (said,) = looks(settle)
    assert f"the decision at {later.isoformat()} has come due" in said
    assert said.index(LATER_PARTNER) < said.index("cancel each one still open")
    assert "cancel cutoff is 2026-" in said
    assert looks(settle) == () and settle._looked == {made.at}
    assert made.states() == states and made.kinds() == kinds


@pytest.mark.parametrize("pulled", [True, False])
def test_a_passed_stage_gives_the_step_the_takeovers_own_page_gave(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pulled: bool
) -> None:
    """Two steps for one pair could leave both legs resting under a pulled switch."""
    made, settle, later = _a_later_decision(
        tmp_path, lambda w: w.send_attempt(w.sender(runner=ONE))
    )
    first, second = legs(made)
    made.restart()
    made.faults = Faults(
        cancels=dict.fromkeys((first, second), CancelFault.LOSE_CONFIRMATION),
    )
    _kill(made, "cancels are not done")
    assert made.states() == {first: "CancelSent", second: "CancelSent"}
    if not pulled:
        del made.store.blobs[kill_switch_key(ACCOUNT)]
    passed = [0.0]
    monkeypatch.setattr(made.clock, "monotonic", lambda: passed[0])
    assert looks(settle) == ()
    (page,) = (
        a.reason
        for a in made.alarms.alarms
        if a.cause.startswith("execution.taken-over") and "cancel cutoff is" in a.reason
    )
    step = page[page.index("account sim-1: ") + 15 : page.index(" UTC. After the takeover")]
    assert ("kill switch is pulled, so" in step) is pulled
    made.clock.at = later
    (said,) = looks(settle)
    assert f"{step} UTC" in said


# A clear before the later send ends lets that send go on, and leaves its order alone.
CLEARED = (
    "Clear that entry only once the send of each decision already due has ended and no leg rests "
    "unhedged, with "
)


def test_the_line_that_shows_a_sends_end_is_the_one_status_prints_for_it() -> None:
    """The stages before a send store that decision's results while its send still runs."""
    made = world()
    made.send_stage()
    later = close_of(after(FULL))
    made.ready(later, PAIR)
    account = SimpleNamespace(deployment=DEPLOYMENT, name=ACCOUNT)

    def status() -> list[str]:
        said: list[str] = []
        blobs = made.store.blobs
        read = SimpleNamespace(
            _results={}, say=said.append, get=lambda k, _: blobs[k], stored=lambda *_: None
        )
        runs: dict[str, list[str]] = {}
        for key in blobs:
            if key.startswith("runs/"):
                runs.setdefault(key.split("/")[2], []).append(key)
        for run, keys in sorted(runs.items()):
            _run(read, account, run, keys, made.clock.at)  # type: ignore[arg-type]
        return said

    (named,) = re.findall("`(stage [^`]+)`", SEND_ENDS)
    newest = f"decision {later:%Y%m%dT%H%M%SZ}"
    said = status()
    assert any(newest in line for line in said) and any(named in line for line in said)
    assert not any(named in line and newest in line for line in said)
    made.send_stage()
    assert any(named in line and newest in line for line in status())


def test_a_switch_that_cannot_be_read_has_a_person_pull_it_before_any_cancel(
    tmp_path: Path,
) -> None:
    """Where the switch does not stand, a later send could pair a leg the person cancels."""
    made, settle, later = _a_later_decision(
        tmp_path, lambda w: w.send_attempt(w.sender(runner=ONE))
    )
    first, second = legs(made)
    made.restart()
    made.faults = Faults(
        cancels=dict.fromkeys((first, second), CancelFault.LOSE_CONFIRMATION),
    )
    _kill(made, "cancels are not done")
    del made.store.blobs[kill_switch_key(ACCOUNT)]
    made.store.refuse(("head", kill_switch_key(ACCOUNT)))
    made.clock.at = later
    (said,) = looks(settle)
    pull = f"first pull it with `ithildin switch pull --account {ACCOUNT} --name {LEFT_ENTRY}`"
    assert "could not be read (kill switch unreadable: " in said
    assert said.index(pull) < said.index("on the broker's site cancel")
    assert (
        CLEARED in said
        and f"`ithildin switch clear --account {ACCOUNT} --name {LEFT_ENTRY} " in said
    )


def test_a_pull_for_a_hung_later_send_is_only_for_a_leg_the_step_would_cancel() -> None:
    said = later_partner(ACCOUNT)
    assert said.startswith(LATER_PARTNER) and "pull" not in LATER_PARTNER
    assert "Where the step below would cancel a leg and such a send has not ended" in said
    assert f"`ithildin switch pull --account {ACCOUNT} --name {LEFT_ENTRY}`" in said
    assert (
        CLEARED in said
        and f"`ithildin switch clear --account {ACCOUNT} --name {LEFT_ENTRY} " in said
    )


@pytest.mark.parametrize("due", [False, True])
def test_a_halted_instance_pages_an_ended_vms_stage_once_past_70_seconds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, due: bool
) -> None:
    """With every instance halted no send handler runs, so nothing else names the order left."""
    made, _, later = _a_later_decision(tmp_path)
    del made.store.blobs[made.result_key(SEND_STAGE)]
    ended = ended_list(tmp_path, "i-0bbbbbbbbbbbbbbbb")
    settle = start(made, NEW_VM, ended, decisions=(made.at, later), trading=False)
    at = [0.0]
    monkeypatch.setattr(made.clock, "monotonic", lambda: at[0])
    if due:
        made.clock.at = later
    # The wait starts at the VM's end, however long it lived past the stage.
    assert looks(settle) == ()
    at[0] = 500.0
    ended_list(tmp_path, ONE.vm)
    states, kinds = made.states(), made.kinds()
    assert looks(settle) == ()
    at[0] += WAITED_LONG
    assert looks(settle) == ()
    at[0] += 1.0
    (said,) = looks(settle)
    assert "only where no instance trades, take this step in place of the one a halted" in said
    assert said.index(LATER_PARTNER) < said.index("cancel each one still open")
    at[0] += 1000.0
    assert looks(settle) == ()
    assert made.states() == states and made.kinds() == kinds


def test_a_stage_with_no_result_pages_only_from_a_halted_instance_and_only_while_it_lasts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A takeover changes no claim, so a trading instance's look cannot tell one is under way."""
    made, trading, later = _a_later_decision(tmp_path)
    del made.store.blobs[made.result_key(SEND_STAGE)]
    ended = ended_list(tmp_path, ONE.vm)
    halted = start(made, NEW_VM, ended, decisions=(made.at, later), trading=False)
    at = [0.0]
    monkeypatch.setattr(made.clock, "monotonic", lambda: at[0])
    assert looks(trading) == looks(halted) == ()
    at[0] = WAITED_LONG + 1.0
    assert looks(trading) == ()
    with monkeypatch.context() as patch:
        # An order that needs no step, such as one never sent, pages nobody.
        patch.setattr("ithildinruntime.execution.start.passed_step", lambda *a: "")
        assert looks(halted) == () and not halted._told

        def finishes(*a: object) -> str:
            made.store.put(made.result_key(SEND_STAGE), encode(_halted(made, "taken over")))
            return "a step"

        # A store that fails the last read before the page leaves it to the next look.
        def fails(*a: object) -> str:
            patch.setattr(halted._storage, "read_result", refuses)
            return "a step"

        def refuses(*a: object) -> None:
            raise Halt("the store refused the read")

        read = halted._storage.read_result
        patch.setattr("ithildinruntime.execution.start.passed_step", fails)
        looks(halted)
        assert not halted._told
        patch.setattr(halted._storage, "read_result", read)

        # A takeover that stores its halt while the look reads has paged what it left.
        patch.setattr("ithildinruntime.execution.start.passed_step", finishes)
        assert looks(halted) == () and not halted._told
    del made.store.blobs[made.result_key(SEND_STAGE)]
    with monkeypatch.context() as patch:
        # A claim of this VM is for the restart's own page, though its runner is gone too.
        patch.setattr("ithildinruntime.execution.start.gone", lambda *a: True)
        key = claim_key(DEPLOYMENT, made.run, made.at)
        old = made.store.blobs[key]
        made.store.put(key, encode(claim_of("new", "9" * 32, NEW_VM)))
        assert looks(halted) == ()
        made.store.blobs[key] = old
    assert len(looks(halted)) == 1


def test_a_passed_stage_has_a_person_look_up_a_lone_order_in_doubt(tmp_path: Path) -> None:
    """The plan meant it to rest alone, so the step cancels nothing."""
    made, _, later = _a_later_decision(tmp_path)
    first, _ = legs(made)
    view = made.account.view(lambda: None)
    seq = view.decided[made.at]
    entry = view.decisions[seq]
    alone = SimpleNamespace(
        decided=view.decided,
        decisions={seq: SimpleNamespace(orders=entry.orders[:1])},
        orders=view.orders,
    )
    said = passed_step(made.account, alone, made.at, lambda: None)
    assert said == (
        f"On the broker's site, look up {first} to buy 3 GLD, since where it stands is not known"
    )
    # A cancel of it with no answer, under a pulled kill switch, gets the switch's step.
    alone.orders = {first: replace(view.orders[first], state=OrderState.CANCEL_SENT)}
    made.store.put(kill_switch_key(ACCOUNT), b'{"pulled": "drill"}')
    said = passed_step(made.account, alone, made.at, lambda: None)
    assert said.startswith("The account's kill switch is pulled, so on the broker's site cancel")
    del made.store.blobs[kill_switch_key(ACCOUNT)]
    made.mode = Mode.SHADOW
    made.restart()
    said = passed_step(made.account, alone, made.at, lambda: None)
    assert said == NO_SITE[0].upper() + NO_SITE[1:]


def test_a_passed_stage_on_shadow_names_no_step_at_a_site(tmp_path: Path) -> None:
    made, _, later = _a_later_decision(tmp_path)
    made.mode = Mode.SHADOW
    made.restart()
    settle = start(made, NEW_VM, ended_list(tmp_path, ONE.vm), decisions=(made.at, later))
    made.clock.at = later
    (said,) = looks(settle)
    assert "has come due" in said and said.endswith(NO_SITE[0].upper() + NO_SITE[1:])


def test_a_look_takes_a_stage_over_until_the_next_decision_is_due(tmp_path: Path) -> None:
    made, settle, later = _a_later_decision(tmp_path)
    first, second = legs(made)
    made.clock.at = later - timedelta(seconds=1)
    assert looks(settle) == ()
    assert made.states() == {first: "Cancelled", second: "Abandoned"}


def test_a_later_decisions_recover_alone_stops_no_takeover(tmp_path: Path) -> None:
    """Its send halts on a cancel that came after recover, so nothing counts the leg yet."""
    made, settle, later = _a_later_decision(tmp_path)
    first, second = legs(made)
    made.ready(later, PAIR)
    made.clock.at = later - timedelta(seconds=1)
    assert looks(settle) == ()
    assert made.states() == {first: "Cancelled", second: "Abandoned"}
    made.clock.at = later
    halt = made.send_attempt(
        made.sender(account=made.fresh_account(writer="9" * 32), writer="9" * 32, runner=NEW_VM)
    ).halt
    assert halt is not None and "came after the book recover stored" in halt.reason


@pytest.mark.parametrize(
    "when", ["before the lease", "under the lease", "at the cancel", "before its plan"]
)
@pytest.mark.parametrize("look", ["a later look", "a start"])
def test_a_takeover_cancels_no_leg_once_a_later_decisions_send_has_read_the_account(
    tmp_path: Path, when: str, look: str
) -> None:
    """The later plan counts the resting leg and sends its partner, so a cancel would unhedge it."""
    made, settle, later = _a_later_decision(tmp_path)
    first, second = legs(made)
    made.clock.at = later - timedelta(seconds=1)
    main, ready, done = threading.current_thread(), threading.Event(), threading.Event()
    sending, results = threading.Event(), list[object]()

    def decide() -> None:
        made.ready(later, PAIR)
        sending.set()
        account = made.fresh_account(writer="9" * 32)
        results.append(
            made.send_stage(made.sender(account=account, writer="9" * 32, runner=NEW_VM))
        )
        ready.set()

    deciding = threading.Thread(target=decide)
    began: list[str] = []
    entries: list[str] = []

    def before(number: int, op: str, key: str) -> None:
        here = threading.current_thread()
        if here is deciding:
            if when == "under the lease" and key.startswith("leases/") and not ready.is_set():
                # Its plan is journaled, and its first send waits on the lease.
                ready.set()
                assert done.wait(20)
            if sending.is_set() and op == "create" and key.startswith("journal/"):
                entries.append(key)
            if (
                when in ("before its plan", "at the cancel")
                and len(entries) == 2
                and not ready.is_set()
            ):
                # Its send has journaled a first read of the account, and no plan yet.
                ready.set()
                assert done.wait(20)
            return
        if here is not main or began:
            return
        if when in ("before the lease", "before its plan"):
            reached = key.startswith("leases/")
        elif when == "at the cancel":
            # The entry about to be created is the cancel's, numbered from a view read before it.
            reached = (
                op == "create"
                and key.startswith("journal/")
                and made.states() == {first: "Acknowledged", second: "Abandoned"}
            )
        else:
            reached = (
                op == "create" and key.startswith("journal/") and made.states()[first] != "Sending"
            )
        if reached:
            began.append(key)
            made.clock.at = later
            deciding.start()
            assert ready.wait(20)

    made.store.before = before
    if look == "a start":
        settle(lambda: False)
    else:
        looks(settle)
    done.set()
    deciding.join(20)
    made.store.before = lambda number, op, key: None
    assert began and not deciding.is_alive() and len(results) == 1
    assert "cancel" not in made.kinds() and made.states()[first] == "Acknowledged"
    (page,) = (a.reason for a in made.alarms.alarms if a.cause.startswith("execution.taken-over"))
    # It says so before the step that cancels an open leg at the broker.
    assert page.index(LATER_PARTNER) < page.index("cancel each one still open")


def test_a_page_sent_before_the_later_decision_still_has_a_person_look_for_its_partner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The later send pairs the leg after the page went out, and a takeover spent says so then."""
    made, settle, later = _a_later_decision(tmp_path)
    first, second = legs(made)
    made.faults = Faults(cancels={first: CancelFault.REFUSE})
    passed = [0.0]
    monkeypatch.setattr(made.clock, "monotonic", lambda: passed[0])
    while passed[0] <= AGAIN_FOR:
        assert looks(settle) == ()
        made.clock.at += timedelta(seconds=20)
        passed[0] += 20.0
    pages = [a.reason for a in made.alarms.alarms if a.cause.startswith("execution.taken-over")]
    stepped = [page for page in pages if "cancel each one still open" in page]
    assert stepped and all(LATER_PARTNER in page for page in stepped)
    # The page that stops at 3 cancels gives no step of its own, which would lack that check.
    said = capsys.readouterr().err
    assert "a takeover sends none past 3, so a person settles it by the step for its pair" in said
    assert "Cancel it in the broker's console" not in said
    assert settle._spent == {made.at} and not settle._looked
    cancels = made.kinds().count("cancel")
    assert looks(settle) == () and len(made.alarms.alarms) == len(pages)
    made.clock.at = later
    (said,) = looks(settle)
    assert "has come due" in said and settle._looked == {made.at}
    assert made.kinds().count("cancel") == cancels and looks(settle) == ()


def test_a_takeover_sends_a_refused_cancel_three_times_and_no_more(tmp_path: Path) -> None:
    made, settle, later = _a_later_decision(tmp_path)
    first, _ = legs(made)
    made.faults = Faults(cancels={first: CancelFault.REFUSE})
    for _ in range(6):
        assert looks(settle) == ()
        made.clock.at += timedelta(seconds=20)
    assert made.kinds().count("cancel") == 3 and made.states()[first] == "Acknowledged"


def test_an_order_never_sent_pages_nobody_once_a_later_decision_is_due(tmp_path: Path) -> None:
    made, settle, later = _a_later_decision(tmp_path)
    made.clock.at = later
    (said,) = looks(settle)
    assert "unsettled or with no partner" in said
    # The same plan, whose old VM died before it sent either leg.
    made, settle, _ = _a_later_decision(
        tmp_path, lambda w: killed_when(w, lambda kinds: kinds[-1:] == ["decision"])
    )
    made.clock.at = later
    assert looks(settle) == () and settle._looked == {made.at}


def test_a_decision_that_comes_due_inside_a_look_stops_its_takeover(tmp_path: Path) -> None:
    made, settle, later = _a_later_decision(tmp_path)
    states = made.states()
    made.clock.at = later - timedelta(seconds=1)

    def before(number: int, op: str, key: str) -> None:
        if key == claim_key(DEPLOYMENT, made.run, made.at):
            made.clock.at = later

    made.store.before = before
    (said,) = looks(settle)
    assert "has come due" in said and made.states() == states


def test_a_stage_this_vm_claimed_is_never_paged_as_an_ended_vms(tmp_path: Path) -> None:
    made, _, later = _a_later_decision(tmp_path)
    here = replace(NEW_VM, vm=ONE.vm)
    settle = start(made, here, ended_list(tmp_path, TWO.vm), decisions=(made.at, later))
    made.clock.at = later
    assert looks(settle) == ()


def test_a_takeover_the_store_cannot_judge_is_made_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made, settle, _ = _a_later_decision(tmp_path)
    left = settle._left

    def down(*args: object, **kwargs: object) -> bool:
        raise Halt("the store did not answer")

    def take(at: datetime, *rest: object) -> str:
        monkeypatch.setattr(settle, "_left", down)
        return "left as it was"

    with monkeypatch.context() as once:
        once.setattr(settle, "_take", take)
        assert looks(settle) == () and not settle._looked
    monkeypatch.setattr(settle, "_left", left)
    assert looks(settle) == () and settle._looked == {made.at}


def test_a_settled_stage_passed_by_a_later_decision_says_nothing(tmp_path: Path) -> None:
    made, settle, later = _a_later_decision(tmp_path)
    assert looks(start(made, NEW_VM, ended_list(tmp_path, ONE.vm))) == ()
    made.clock.at = later
    assert looks(settle) == () and settle._looked == {made.at}


def test_a_store_that_fails_at_a_passed_stage_leaves_it_for_the_next_look(tmp_path: Path) -> None:
    made, settle, later = _a_later_decision(tmp_path)
    made.clock.at = later

    def before(number: int, op: str, key: str) -> None:
        if key.startswith("journal/"):
            raise StoreUnavailable(key, "the store did not answer")

    made.store.before = before
    assert looks(settle) == () and settle._looked == set()
    made.store.before = lambda number, op, key: None
    assert len(looks(settle)) == 1


def test_a_takeover_waiting_on_the_lease_ends_once_the_next_decision_is_due(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made, settle, later = _a_later_decision(tmp_path)
    states = made.states()

    def held(*args: object, **kwargs: object) -> None:
        raise LeaseHeld("another handler holds the lease")

    monkeypatch.setattr(OrderPath, "take_over", held)
    waits: list[float] = []

    def pause(seconds: float) -> bool:
        waits.append(seconds)
        made.clock.at = later
        assert len(waits) < 3, "the wait goes on past the next decision"
        return False

    assert settle.ended(lambda: False, pause, lambda *said: None) == () and len(waits) == 1
    monkeypatch.undo()
    (said,) = looks(settle)
    assert "has come due" in said and made.states() == states


def test_a_look_in_a_process_that_is_ending_moves_nothing(tmp_path: Path) -> None:
    made = world()
    first_leg_sending(made)
    first, _ = legs(made)
    made.store.put(made.result_key(SEND_STAGE), encode(_halted(made, "a halt")))
    settle = start(made, NEW_VM, ended_list(tmp_path, ONE.vm))
    assert settle.ended(lambda: True, lambda seconds: True, lambda *said: None) == ()
    assert made.states() == {first: "Sending"} and settle._looked == set()


def test_a_look_the_store_does_not_answer_is_made_again(tmp_path: Path) -> None:
    made = world()
    first_leg_sending(made)
    first, second = legs(made)
    made.store.put(made.result_key(SEND_STAGE), encode(_halted(made, "a halt")))
    settle = start(made, NEW_VM, ended_list(tmp_path, ONE.vm))

    def before(number: int, op: str, key: str) -> None:
        if key == claim_key(DEPLOYMENT, made.run, made.at):
            raise StoreUnavailable(key, "the store did not answer")

    made.store.before = before
    assert looks(settle) == () and made.states() == {first: "Sending"}
    made.store.before = lambda number, op, key: None
    assert looks(settle) == ()
    assert made.states() == {first: "Cancelled", second: "Abandoned"}


def test_the_page_of_a_passed_stage_has_a_cause_of_its_own(tmp_path: Path, monkeypatch) -> None:
    """The pager holds a cause back for 15 minutes, and nothing raises this page again."""
    from ithildinruntime.runtime import execution_worker

    monkeypatch.setattr(execution_worker, "ENDED_EVERY", 0.01)
    made, settle, later = _a_later_decision(tmp_path)
    ending = threading.Event()

    class Loop:
        def wait_started(self, timeout: float | None = None) -> bool:
            return True

    def take(at: datetime, *rest: object) -> str:
        raise Halt("the broker could not be built")

    monkeypatch.setattr(settle, "_take", take)
    thread = threading.Thread(
        target=execution_worker._start_then_watch,
        args=(settle, made.account, "step", Loop(), ending),
    )
    thread.start()

    def causes(count: int) -> list[str]:
        for _ in range(500):
            found = [a.cause for a in made.alarms.alarms if "start-fault" in a.cause]
            found += [a.cause for a in made.alarms.alarms if "passed-" in a.cause]
            if len(found) >= count:
                break
            time.sleep(0.01)
        return found

    try:
        # The start's takeover and the first later look each page the fault, under one cause.
        faults = causes(2)
        assert len(faults) == 2 and len(set(faults)) == 1
        made.clock.at = later
        found = causes(3)
    finally:
        # A failure above would leave the thread looking, and pytest would never exit.
        ending.set()
        thread.join(10)
    assert found[:2] == faults and len(found) == 3 and found[2] not in faults
    assert f"passed-{made.at:%Y%m%dT%H%M%SZ}" in found[2]
    # Its fixed step says to read which order to cancel, where the fault's says to pull at once.
    assert found[2].startswith("execution.taken-over")


def test_a_start_with_no_list_of_ended_vms_makes_no_later_look() -> None:
    made = world()
    assert not start(made, NEW_VM).watches
    assert not start(made, None, Path("ended")).watches


def test_execution_looks_again_for_an_ended_vms_stage_until_the_process_ends(
    tmp_path: Path, monkeypatch
) -> None:
    """Both a trading and a halted start run this one function beside their loop."""
    from ithildinruntime.runtime import execution_worker

    monkeypatch.setattr(execution_worker, "ENDED_EVERY", 0.01)
    made = world()
    first_leg_sending(made)
    first, second = legs(made)
    made.store.put(made.result_key(SEND_STAGE), encode(_halted(made, "a halt")))
    ended = ended_list(tmp_path)
    settle = start(made, NEW_VM, ended)
    ending, looked = threading.Event(), threading.Event()
    look = settle.ended

    def once(*given) -> tuple[str, ...]:
        try:
            return look(*given)
        finally:
            looked.set()

    monkeypatch.setattr(settle, "ended", once)

    class Loop:
        def wait_started(self, timeout: float | None = None) -> bool:
            return True

    thread = threading.Thread(
        target=execution_worker._start_then_watch,
        args=(settle, made.account, "step", Loop(), ending),
    )
    thread.start()
    try:
        # The start and one later look have both left a live VM's stage alone.
        assert looked.wait(20)
        assert made.states() == {first: "Sending"} and thread.is_alive()
        ended_list(tmp_path, ONE.vm)
        for _ in range(500):
            if settle._looked:
                break
            time.sleep(0.01)
    finally:
        ending.set()
        thread.join(10)
    assert not thread.is_alive()
    assert made.states() == {first: "Cancelled", second: "Abandoned"}
    assert made.submits() == [first]
