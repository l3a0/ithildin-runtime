"""Execution's send stage, run for real after the real recover, for #146's acceptance 2 to 5.

Every figure is made up. `tests/support/send_world.py` stores what stands before
the stage at each decision. Each case reads what the journal and the simulated
broker hold afterwards, never only what the stage returned.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from ithildinruntime.core import (
    CAPS_OUTPUT,
    LOSS_UNREAD,
    RECOVER_STAGE,
    SEND_STAGE,
    VALUATION_OUTPUT,
    Ack,
    BeforeClose,
    Halt,
    Lease,
    OrderLookup,
    OrderState,
    OrderType,
    Outcome,
    Stopped,
    StoreUnavailable,
    StrategyEnd,
    TimeInForce,
    account_halt_key,
    account_halts_prefix,
    account_lease_key,
    caps_key,
    claim_key,
    decode,
    decode_output,
    encode,
    journal_entry_key,
    kill_switch_key,
    loss_stop_key,
    off_switch_key,
    order_id,
    output_key,
    to_utc,
)
from ithildinruntime.execution.account import Account
from ithildinruntime.execution.brokers.faults import (
    EditCash,
    EditPosition,
    Faults,
    OrderFault,
    ReadFault,
)
from ithildinruntime.execution.brokers.simulated import SimulatedBroker
from ithildinruntime.execution.holds import HoldBlob
from ithildinruntime.execution.order_path import Asked, OrderPath
from ithildinruntime.execution.send import SendStage
from ithildinruntime.journal import (
    BreakerReleaseEntry,
    ClearEntry,
    DecisionEntry,
    Journal,
    ReadEntry,
    StopClearedEntry,
    StopFiredEntry,
    StopStoredEntry,
    StrategyOffEntry,
    StrategyOnEntry,
    SwitchClearEntry,
    SwitchPullEntry,
)
from tests.support import gates
from tests.support.journals import BY
from tests.support.recover_world import Polls
from tests.support.send_world import (
    BEFORE_BOOT,
    CHAN,
    ONE,
    RESTARTED,
    SendWorld,
    lapsing,
    strategy,
)
from tests.support.sim_world import ACCOUNT, DEPLOYMENT, FULL, GLD, USO, after, close_of
from tests.support.watched_broker import watch_submits

DAYS = [FULL, after(FULL), after(FULL, 2)]
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(DAYS)}, USO: {day: 20 for day in DAYS}}
PAIR = {CHAN: {GLD: 3, USO: -5}}


def world(**changes) -> SendWorld:
    return SendWorld(CLOSES, **changes)


def sent(made: SendWorld, day: date, targets=None):
    made.ready(close_of(day), targets if targets is not None else PAIR)
    return made.send_stage()


def names(made: SendWorld) -> list[str]:
    return sorted(made.states())


# A day that sends


def test_a_pair_goes_out_in_the_plans_order_and_the_outcome_names_each() -> None:
    made = world()
    result = sent(made, FULL)
    outcome = made.outcome(result)
    first, second = names(made)
    assert [(o.client_order_id, o.state) for o in outcome.orders] == [
        (first, OrderState.ACKNOWLEDGED),
        (second, OrderState.ACKNOWLEDGED),
    ]
    assert [(s.strategy, s.end) for s in outcome.strategies] == [(CHAN, StrategyEnd.SENT)]
    assert made.submits() == [first, second]
    assert made.kinds(made.before) == [
        "read",
        "read",
        "decision",
        "intent",
        "verdict",
        "sending",
        "ack",
        "intent",
        "verdict",
        "sending",
        "ack",
    ]


def test_the_fills_land_at_the_next_decision_and_the_book_holds_the_target() -> None:
    made = world()
    sent(made, FULL)
    result = sent(made, DAYS[1], PAIR)
    assert made.outcome(result).strategies[0].end is StrategyEnd.NO_ORDER_NEEDED
    book = made.view().book
    assert dict(book.positions_by_strategy[CHAN]) == {GLD: 3, USO: -5}
    made.agree()


def test_a_decision_with_no_order_needed_journals_its_plan_and_says_so() -> None:
    made = world()
    result = sent(made, FULL, {CHAN: {GLD: 0, USO: 0}})
    outcome = made.outcome(result)
    assert outcome.orders == () and outcome.strategies[0].end is StrategyEnd.NO_ORDER_NEEDED
    assert made.kinds(made.before)[-1] == "decision"
    assert made.submits() == []


def test_the_decision_entry_names_every_file_the_plan_was_made_from() -> None:
    made = world()
    sent(made, FULL)
    (entry,) = made.view().decisions.values()
    assert sorted(entry.inputs) == [
        "constraints",
        f"forecast/{CHAN}",
        f"schedule/{CHAN}",
        "snapshot",
        "targets",
        "valuation",
    ]


def test_a_stop_while_the_stage_waits_ends_it_before_it_writes_anything() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    before = dict(made.store.blobs)

    def stopped(at, report) -> None:
        raise Stopped

    made.clock.wait_until = stopped
    with pytest.raises(Stopped):
        made.send_attempt()
    assert made.store.blobs == before


# Halts before anything is planned


def test_a_strategy_with_no_execution_section_halts_before_any_entry() -> None:
    made = world(strategies=(strategy(execution=""),))
    result = sent(made, FULL)
    assert result.halt is not None and "[execution]" in result.halt.reason
    assert "decision" not in made.kinds(made.before)


TIMED = 'order = "market"\nclose_order = "market_on_close"\nclose_minutes = 20\n'


def planned_types(at: datetime, clock: datetime) -> set[tuple[OrderType, TimeInForce]]:
    """The types the `decision` entry plans for a decision at `at` whose send starts at `clock`."""
    made = world(strategies=(strategy(execution=f"[execution]\n{TIMED}"),))
    made.clock.at = clock
    made.ready(at, PAIR)
    assert made.clock.at == clock
    made.send_stage()
    (entry,) = made.view().decisions.values()
    assert len(entry.orders) == 2
    return {(o.type, o.time_in_force) for o in entry.orders}


def test_a_decision_before_close_less_20_plans_a_market_order_sent_after_it() -> None:
    """The type reads the decision's own time, never the clock's when the send starts (#582)."""
    # A second before, since a decision's time holds no fraction of a second.
    at = to_utc(FULL, BeforeClose(20)) - timedelta(seconds=1)
    planned = planned_types(at, at + timedelta(minutes=5))
    assert planned == {(OrderType.MARKET, TimeInForce.DAY)}


def test_a_decision_at_close_less_20_plans_the_market_on_close_order() -> None:
    at = to_utc(FULL, BeforeClose(20))
    planned = planned_types(at, at)
    assert planned == {(OrderType.MARKET_ON_CLOSE, TimeInForce.CLS)}


def test_a_strategy_that_is_off_gets_no_order_and_is_named() -> None:
    made = world()
    made.store.put(off_switch_key("sim-1", CHAN), b"off")
    result = sent(made, FULL)
    outcome = made.outcome(result)
    assert outcome.orders == ()
    ((line),) = outcome.strategies
    assert line.end is StrategyEnd.OFF and "off switch stands" in line.reason
    (entry,) = made.view().decisions.values()
    assert entry.off == (CHAN,) and entry.orders == ()


def test_a_read_journaled_after_recovers_book_moves_nothing_and_lets_the_sync_on() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    made._record(ReadEntry(RECOVER_STAGE, made.at, made.ref(RECOVER_STAGE, CAPS_OUTPUT), made.at))
    # A read alone moves no book, so it is let through.
    assert made.send_attempt().halt is None


@pytest.mark.parametrize(
    "event",
    [EditCash(Decimal(5)), EditPosition(GLD, Decimal(2))],
    ids=["cash", "position"],
)
def test_the_broker_moving_between_recover_and_send_halts_before_any_plan(event) -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    # The simulator counts every call of the account, so this edit lands at the send's first read.
    made.faults = Faults(events={made.log.calls + 1: event})
    result = made.send_attempt()
    assert result.halt is not None and "the book and the broker differ" in result.halt.reason
    assert "decision" not in made.kinds(made.before)
    assert made.submits() == []


def test_a_claim_whose_runner_is_gone_halts_naming_every_planned_order() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    # Execution@2 sent the plan on the boot before this one.
    made.send_stage(made.sender(runner=BEFORE_BOOT))
    made.store.drop(made.result_key(SEND_STAGE))
    again = made.send_attempt(made.sender(writer="f" * 32, runner=ONE))
    assert again.halt is not None
    reason = again.halt.reason
    gone = "holds another call's claim, whose runner is gone, so this one sends no new order"
    assert gone in reason
    for name in names(made):
        assert f"{name} is Acknowledged" in reason
    assert len(made.submits()) == 2


def test_a_second_call_in_one_process_returns_the_first_ones_stored_result() -> None:
    """Its token differs, so it reads the claim as another call's, whose runner is alive."""
    made = world()
    made.ready(close_of(FULL), PAIR)
    stage = made.sender(runner=ONE)
    first = made.send_stage(stage)
    assert first.halt is None
    polls = Polls(made.clock)
    again = made.send_attempt(stage, polls)
    assert again == first and polls.polls == 0
    assert len(made.submits()) == 2


def test_an_order_a_takeover_cannot_settle_stays_in_doubt_and_alarms_on_it() -> None:
    first = order_id(CHAN, close_of(FULL), 1)
    made = world(faults=Faults(orders={first: OrderFault.LOSE_ANSWER}))
    made.ready(close_of(FULL), PAIR)
    result = made.send_attempt(made.sender(runner=ONE))
    assert result.halt is not None
    made.alarms.sent.clear()
    made.alarms.alarms.clear()
    # Systemd started execution@1 again after the halt, as a crash would, and the broker's
    # order list cannot be read, so the takeover's lookup settles nothing.
    listed = made.log.reads.get("orders", 0) + 1
    made.faults = replace(made.faults, reads={("orders", listed): ReadFault.FAILS})
    again = made.send_attempt(made.sender(writer="f" * 32, runner=RESTARTED))
    assert again.halt is not None and f"{first} is in doubt" in again.halt.reason
    assert f"the order list that maps {first} could not be read" in again.halt.reason
    assert any("in doubt" in reason for reason in made.alarms.sent)
    # The order in doubt pages under a cause of its own, scoped to the claim and its place, and
    # so does the pair it leaves with a leg that may rest at the broker, with the step there.
    key = claim_key(DEPLOYMENT, made.run, made.at)
    claimed = [a.cause for a in made.alarms.alarms if a.cause.startswith("execution.taken")]
    assert claimed == [
        f"execution.taken-over:{key}#0:{ACCOUNT}",
        f"execution.taken-over:{key}#{CHAN}:{ACCOUNT}",
    ]
    assert "cancel" not in made.kinds()


# Asking about the whole plan


def test_a_second_leg_the_gate_refuses_sends_nothing_and_ends_every_order() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    made.keeper.planted[second] = ["refuse", "refuse"]
    result = made.send_attempt()
    assert result.halt is not None and "nothing is sent" in result.halt.reason
    assert "max_order_qty" in result.halt.reason
    assert made.submits() == []
    assert made.states() == {first: "Abandoned", second: "Refused"}
    assert any("nothing is sent" in reason for reason in made.alarms.sent)


@pytest.mark.parametrize(
    ("limits", "refused"),
    [
        (
            {
                "max_order_qty": {GLD: gates.LOOSE, USO: Decimal(4)},
                "max_position": {GLD: gates.LOOSE, USO: Decimal(4)},
            },
            1,
        ),
        (
            {
                "max_order_qty": {GLD: Decimal(2), USO: gates.LOOSE},
                "max_position": {GLD: Decimal(2), USO: gates.LOOSE},
            },
            0,
        ),
        ({"max_position": {GLD: gates.LOOSE, USO: Decimal(4)}}, 1),
    ],
    ids=["second-leg-order-size", "first-leg-order-size", "second-leg-position"],
)
def test_a_real_limit_on_either_leg_sends_nothing_with_its_figure_and_bound(
    limits, refused
) -> None:
    made = world()
    made.constraints = gates.constraints(**limits)
    made.ready(close_of(FULL), PAIR)
    planned = gates_names(made)
    result = made.send_attempt()
    assert result.halt is not None and "nothing is sent" in result.halt.reason
    limit = next(iter(limits))
    assert f"on {limit}, at " in result.halt.reason and "against its bound of" in result.halt.reason
    assert made.submits() == []
    states = made.states()
    assert states[planned[refused]] == "Refused"
    assert {states[n] for n in planned if n != planned[refused]} == {"Abandoned"}


def test_a_first_leg_the_gate_refuses_leaves_the_second_with_an_intent_and_abandoned() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    made.keeper.planted[first] = ["refuse", "refuse"]
    assert made.send_attempt().halt is not None
    assert made.submits() == []
    assert made.states() == {first: "Refused", second: "Abandoned"}


@pytest.mark.parametrize("place", [0, 1], ids=["first", "last"])
def test_a_check_that_raises_sends_nothing(place) -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    planned = gates_names(made)
    made.keeper.planted[planned[place]] = [Halt("the gate cannot read a leg")]
    result = made.send_attempt()
    assert result.halt is not None and "the gate cannot read a leg" in result.halt.reason
    assert made.submits() == []
    assert set(made.states().values()) <= {"Abandoned"}
    assert set(made.states()) == set(planned)


def test_a_leg_refused_at_the_ask_and_approved_after_is_abandoned_and_never_sent() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    # Refused at the ask, approved when `hold` asks again.
    made.keeper.planted[second] = ["refuse", None]
    assert made.send_attempt().halt is not None
    assert made.submits() == []
    view = made.view()
    assert made.states() == {first: "Abandoned", second: "Abandoned"}
    kinds = [e.kind for e in view.orders[second].entries]
    assert kinds == ["intent", "verdict", "abandoned"]


# What a send answers


def test_a_second_leg_refused_at_its_send_halts_and_cancels_the_first() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    # Approved at the ask, refused at the send's own check.
    made.keeper.planted[second] = [None, "refuse"]
    result = made.send_attempt()
    assert result.halt is not None
    assert f"the order {second} is Refused" in result.halt.reason
    assert made.submits() == [first]
    # The first leg went alone, so the stage cancels it, journaled first, before it halts.
    assert made.states() == {first: "Cancelled", second: "Refused"}
    assert [e.kind for e in made.view().orders[first].entries][-2:] == ["cancel", "cancelled"]
    assert f"{first} to buy 3 GLD is Cancelled, the broker's" in made.alarms.sent[-1]
    assert f"the cancel of {first}" in made.alarms.sent[-1]


def test_a_first_leg_refused_at_its_send_abandons_the_second() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    made.keeper.planted[first] = [None, "refuse"]
    result = made.send_attempt()
    assert result.halt is not None and made.submits() == []
    assert made.states() == {first: "Refused", second: "Abandoned"}


def test_a_lease_another_handler_holds_abandons_the_plan_and_halts_naming_the_holder() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    holder = "e" * 32 + "-0123456789abcdef"
    now = made.clock.at
    held = Lease(
        format=1,
        vm=None,
        boot=None,
        container=None,
        restart_count=None,
        handler=holder,
        release=None,
        run=None,
        taken=now,
        expires=now + timedelta(seconds=30),
        status=None,
        count=7,
        owed=False,
        owed_from=None,
        owed_expired=None,
    )
    made.store.put(account_lease_key(ACCOUNT), encode(held))
    result = made.send_attempt()
    assert result.halt is not None and f"held by {holder}" in result.halt.reason
    assert made.submits() == []
    assert made.states() == {first: "Abandoned", second: "Abandoned"}


@pytest.mark.parametrize("fault", ["unanswered", "landed unanswered"])
def test_a_pair_whose_first_release_did_not_land_sends_its_second_leg(fault: str) -> None:
    # The stage's one `Account` keeps the tag of leg 1's lease, so leg 2's take finds the lease
    # as this process last wrote it, or free where the release landed, and takes it (#256).
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    key = account_lease_key(ACCOUNT)
    state = {"on": False, "releases": 0}

    def no_answer() -> None:
        # A refusal S3 gives with a 403 reads as no answer, as every outage does.
        raise StoreUnavailable(key, "AccessDenied: the store's own text")

    def before(number: int, op: str, key_: str) -> None:
        if key_ != key:
            # The release reads only the lease, so any other call means it has returned.
            state["on"] = False
            return
        if op == "replace" and made.kinds()[-1:] == ["ack"] and not state["releases"]:
            state["on"] = True
        if not state["on"]:
            return
        if op == "replace":
            state["releases"] += 1
            if fault == "landed unanswered" and state["releases"] == 1:
                return
            no_answer()
        if op == "head" and fault == "landed unanswered":
            no_answer()

    def after(number: int, op: str, key_: str) -> None:
        if state["on"] and fault == "landed unanswered" and op == "replace":
            if key_ == key and state["releases"] == 1:
                no_answer()

    made.store.before, made.store.after = before, after
    result = made.send_attempt()
    assert state["releases"] > 0, "leg 1's release met the fault"
    assert result.halt is None
    assert made.submits() == [first, second]
    assert made.states() == {first: "Acknowledged", second: "Acknowledged"}
    assert "takeover" not in made.kinds()


def test_an_off_switch_before_the_first_leg_ends_in_partly_sent() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    switch = off_switch_key("sim-1", CHAN)

    def before(number: int, op: str, key: str) -> None:
        # Switched off once the plan is journaled, before the first leg's own check.
        if op == "create" and key.startswith("journal/") and made.kinds()[-1:] == ["decision"]:
            made.store.put(switch, b"off")

    made.store.before = before
    outcome = made.outcome(made.send_attempt())
    assert outcome.strategies[0].end is StrategyEnd.PARTLY_SENT
    assert made.submits() == []
    assert made.states() == {first: "Abandoned", second: "Abandoned"}


def test_an_off_switch_after_the_first_leg_went_halts_and_cancels_it() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    switch = off_switch_key("sim-1", CHAN)

    def before(number: int, op: str, key: str) -> None:
        if op == "create" and key.startswith("journal/") and made.kinds()[-1:] == ["ack"]:
            made.store.put(switch, b"off")

    made.store.before = before
    result = made.send_attempt()
    assert result.halt is not None and f"the order {second} is Abandoned" in result.halt.reason
    assert made.submits() == [first]
    # An off switch stops no cancel, so the leg that went alone is cancelled.
    assert made.states() == {first: "Cancelled", second: "Abandoned"}


# Hard limit 2, through the stage


def test_no_order_reaches_the_broker_around_the_gate() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    sent_before = len(made.keeper.asked)
    made.send_attempt()
    planned = gates_names(made)
    # Each order is asked at the plan's ask and again at its send.
    assert made.keeper.asked[sent_before:] == [planned[0], planned[1], planned[0], planned[1]]


# A kill after every write


def _creates(made: SendWorld) -> int:
    """How many blobs one send stage creates, counted on a clean run."""
    made.ready(close_of(FULL), PAIR)
    made.store.calls.clear()
    assert made.send_attempt().halt is None
    return len(_ours(made))


def _ours(made: SendWorld) -> list[str]:
    """Each blob the platform created, less the simulator's, whose writes are the broker's."""
    return [key for op, key in made.store.calls if op == "create" and not key.startswith("sim/")]


class _Killed(BaseException):
    pass


def test_a_kill_after_any_write_and_a_rerun_send_each_order_once_at_most() -> None:
    count = _creates(world())
    assert count >= 12
    for n in range(1, count + 1):
        made = world()
        made.ready(close_of(FULL), PAIR)
        made.store.calls.clear()

        def after(number: int, op: str, key: str, n=n, made=made) -> None:
            if op == "create" and not key.startswith("sim/") and len(_ours(made)) == n:
                raise _Killed

        made.store.after = after
        with pytest.raises(_Killed):
            made.send_attempt(made.sender(runner=ONE))
        made.store.after = lambda number, op, key: None
        made.restart()
        # Systemd starts the killed unit again, under a new invocation, which takes the stage
        # over once any lease the kill left runs out.
        again = made.send_attempt(made.sender(writer="f" * 32, runner=RESTARTED), lapsing(made))
        placed = made.submits()
        assert len(placed) == len(set(placed)) <= 2, n
        assert again.halt is not None, n
        if claim_key(DEPLOYMENT, made.run, made.at) in made.store.blobs:
            assert "claim" in again.halt.reason, n
            for name in gates_names(made, planned_only=True):
                assert name in again.halt.reason, n
        # The rerun sent nothing of its own.
        assert made.submits() == placed, n


# Round 1's cases: each guard of the stage, held by a test that fails without it


@pytest.mark.parametrize(
    "limits",
    [{"max_open_orders": 1}, {"max_gross": Decimal(350)}],
    ids=["open-orders", "gross"],
)
def test_a_pair_whose_legs_fit_alone_and_not_together_sends_nothing(limits) -> None:
    made = world()
    made.constraints = gates.constraints(**limits)
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    result = made.send_attempt()
    assert result.halt is not None and "nothing is sent" in result.halt.reason
    assert made.submits() == []
    assert made.states() == {first: "Abandoned", second: "Refused"}


def _short_then(made: SendWorld, day2: dict) -> None:
    """Short GLD at the first close, which fills there, and a loss stop of 1 at the second."""
    sent(made, FULL, {CHAN: {GLD: -3, USO: 0}})
    made.constraints = gates.constraints(loss_stop=Decimal(1))
    made.ready(close_of(DAYS[1]), day2)


def test_a_loss_past_its_stop_halts_a_decision_that_plans_no_order() -> None:
    made = world()
    _short_then(made, {CHAN: {GLD: -3, USO: 0}})
    result = made.send_attempt()
    assert result.halt is not None and "past its stop" in result.halt.reason
    assert "decision" not in made.kinds(made.before)


def test_a_loss_past_its_stop_at_the_ask_sends_nothing() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    made.keeper.planted[first] = ["loss_past"]
    result = made.send_attempt()
    assert result.halt is not None and "past its stop" in result.halt.reason
    assert made.submits() == []


def test_a_loss_stop_that_fired_refuses_the_next_sessions_order_until_a_clear() -> None:
    """The drill row of the latch: the price recovers, and only a person's clear trades again."""
    days = [FULL, after(FULL), after(FULL, 2), after(FULL, 3)]
    gld = dict(zip(days, (100, 101, 100.5, 100.5), strict=True))
    closes = {GLD: gld, USO: dict.fromkeys(days, 20)}
    made = SendWorld(closes)
    sent(made, days[0], {CHAN: {GLD: -3, USO: 0}})
    made.constraints = gates.constraints(loss_stop=Decimal(1))
    made.ready(close_of(days[1]), {CHAN: {GLD: -3, USO: 0}})
    result = made.send_stage()
    assert result.halt is not None and "past its stop of 1" in result.halt.reason
    # The price recovers, and the stop is loosened: the firing stands all the same.
    made.constraints = gates.constraints(loss_stop=Decimal(1000))
    made.ready(close_of(days[2]), {CHAN: {GLD: 0, USO: 0}})
    result = made.send_stage()
    assert result.halt is not None and "loss stop stands: entry" in result.halt.reason
    assert "`ithildin stop clear --account" in result.halt.reason
    assert len(made.submits()) == 1
    # A clear by hand, in the command's steps.
    made.account._shared.latch.complete(lambda: None)
    standing = made.view().stop.standing
    clearer = Journal(made.store, ACCOUNT, "c" * 32)
    clearer.record(
        clearer.view(),
        StopClearedEntry(standing.seq, "a person looked at the stop", BY),
        made.clock.now(),
    )
    made.store.delete_if_match(loss_stop_key(ACCOUNT), standing.stored.etag)
    made.ready(close_of(days[3]), {CHAN: {GLD: 0, USO: 0}})
    result = made.send_stage()
    assert result.halt is None, result.halt.reason
    assert len(made.submits()) == 2


def _claimed_by_a_dead_call(made: SendWorld) -> None:
    made.claimed_by(BEFORE_BOOT)


@pytest.mark.parametrize("before", ["an-order-sent", "nothing-sent"])
def test_a_claim_with_no_plan_whose_loss_cannot_be_read_fires_the_stop_and_pages(
    before: str,
) -> None:
    """The call that claimed it may have read the loss past its stop and died before storing it.

    An account whose journal holds no `sending` entry has sent no order to lose on, so there
    it fires nothing and holds nothing.
    """
    made = world()
    if before == "an-order-sent":
        sent(made, FULL)
        made.ready(close_of(after(FULL)), PAIR)
    else:
        made.ready(close_of(FULL), PAIR)
    _claimed_by_a_dead_call(made)
    made.store.drop(made.key(VALUATION_OUTPUT))
    result = made.send_attempt(made.sender(runner=ONE))
    assert result.halt is not None
    said = "the loss stop fired with no reading"
    held = account_halt_key(ACCOUNT, "execution", LOSS_UNREAD, made.at, 1)
    stops = [k for k in made.kinds() if k.startswith("stop_")]
    if before == "nothing-sent":
        assert said not in result.halt.reason and stops == []
        assert "The day's loss could not be read" in result.halt.reason
        assert made.store.list(account_halts_prefix(ACCOUNT), None) == []
        return
    assert said in result.halt.reason and any(said in sent for sent in made.alarms.sent)
    assert stops == ["stop_fired", "stop_stored"]
    assert made.view().stop.standing.entry.reading is None
    assert f"The account is held at {held}" in result.halt.reason
    assert made.store.list(account_halts_prefix(ACCOUNT), None) == [held]
    # The hold keeps the firing's words, so whoever clears it reads why the account stopped.
    assert said in decode(made.store.blobs[held], HoldBlob).halt.reason


def test_a_claim_on_a_decision_the_journal_holds_a_plan_of_fires_nothing() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    made.send_stage()
    made.store.drop(made.result_key(SEND_STAGE))
    _claimed_by_a_dead_call(made)
    made.store.drop(made.key(VALUATION_OUTPUT))
    result = made.send_attempt(made.sender(writer="f" * 32, runner=ONE))
    assert result.halt is not None and "the loss stop fired" not in result.halt.reason
    assert not [k for k in made.kinds() if k.startswith("stop_")]
    # The plan's orders were sent, so the loss that could not be read holds the account.
    held = account_halt_key(ACCOUNT, "execution", LOSS_UNREAD, made.at, 1)
    assert f"The account is held at {held}" in result.halt.reason


def test_the_stops_entries_between_recovers_book_and_the_sync_move_no_book() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    # A firing another thread journaled and a person cleared, after recover stored its book.
    writer = Journal(made.store, ACCOUNT, "c" * 32)
    entry = StopFiredEntry("e" * 32, None, None, None, None, "a firing cleared at once")
    _, view = writer.record(writer.view(), entry, made.clock.now())
    seq = view.through.seq
    _, view = writer.record(view, StopStoredEntry(seq, "t"), made.clock.now())
    writer.record(view, StopClearedEntry(seq, "a person looked at the stop", BY), made.clock.now())
    result = made.send_stage()
    assert result.halt is None, result.halt.reason


def test_a_persons_entries_between_recovers_book_and_the_sync_move_no_book() -> None:
    """A clear, a pull and a switch-off a person journals mid-decision halt no strategy's send."""
    made = world()
    made.ready(close_of(FULL), PAIR)
    writer = Journal(made.store, ACCOUNT, "c" * 32)
    view, now = writer.view(), made.clock.now()
    for entry in (
        ClearEntry("99", None, "a firing nothing raised", BY),
        SwitchPullEntry('"pull-1"', now, "a drill", BY),
        SwitchClearEntry('"pull-1"', now, "the drill is done", BY),
        StrategyOffEntry("idle", '"off-1"', now, "a fault in its data", BY),
        StrategyOnEntry("idle", '"off-1"', now, "its data is mended", BY),
    ):
        _, view = writer.record(view, entry, now)
    result = made.send_stage()
    assert result.halt is None, result.halt.reason
    assert made.submits() == gates_names(made)


def test_another_instances_breaker_release_between_recovers_book_and_the_sync_moves_no_book() -> (
    None
):
    """A release another instance's breaker journals mid-decision halts no strategy's send.

    `execution/breaker.py` writes the kind. A second entry of one key is let through as well,
    since neither moves a book, and every entry counts as a release.
    """
    made = world()
    made.ready(close_of(FULL), PAIR)
    writer = Journal(made.store, ACCOUNT, "c" * 32)
    view, now = writer.view(), made.clock.now()
    release = BreakerReleaseEntry("broker", DEPLOYMENT, made.run, 1, now, None, "a list answered")
    for entry in (release, release):
        _, view = writer.record(view, entry, now)
    result = made.send_stage()
    assert result.halt is None, result.halt.reason
    assert made.submits() == gates_names(made)


def test_the_ask_halts_on_an_order_the_journal_already_holds() -> None:
    made = world()
    sent(made, FULL)
    with pytest.raises(Halt, match="has an entry already"):
        made.path().ask(gates_names(made))


def test_another_writers_entry_after_recovers_book_halts_before_any_plan() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    view = made.view()
    read = max(view.reads)
    earlier = made.at - timedelta(minutes=1)
    made._record(
        DecisionEntry(
            deployment=DEPLOYMENT,
            run=made.run,
            decision_at=earlier,
            targets=(),
            orders=(),
            off=(),
            inputs={},
            read=read,
            synced=view.through.seq,
        )
    )
    result = made.send_attempt()
    assert result.halt is not None and "another writer moved the book" in result.halt.reason
    assert made.submits() == []


def test_another_writers_plan_for_this_decision_is_never_sent_as_this_ones() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    planned = world()
    planned.ready(close_of(FULL), PAIR)
    assert planned.send_attempt().halt is None
    (theirs,) = planned.view().decisions.values()
    done = []

    def before(number: int, op: str, key: str) -> None:
        # Once this stage's own read is journaled, another writer journals a plan for the
        # decision, at ten times the size.
        if done or op != "create" or not key.startswith("journal/"):
            return
        if made.kinds().count("read") >= 2:
            done.append(True)
            read = max(made.view().reads)
            gld, uso = theirs.orders
            bigger = (replace(gld, qty=gld.qty * 10), uso)
            made._record(replace(theirs, orders=bigger, read=read, synced=read))

    made.store.before = before
    result = made.send_attempt()
    assert done and result.halt is not None and "another plan" in result.halt.reason
    first, second = gates_names(made)
    # Both plans are named, theirs at ten times this one's first leg.
    moc = "as market_on_close"
    assert f"it plans {first} for 30 {moc}, {second} for -5 {moc}" in result.halt.reason
    assert f"this stage planned {first} for 3 {moc}, {second} for -5 {moc}" in result.halt.reason
    assert any("another plan" in reason for reason in made.alarms.sent)
    assert made.submits() == []


def test_another_plan_that_differs_only_in_an_orders_type_halts_naming_both_types() -> None:
    """A plan whose ids and quantities match still differs, so its words name each type."""
    made = world()
    made.ready(close_of(FULL), PAIR)
    planned = world()
    planned.ready(close_of(FULL), PAIR)
    assert planned.send_attempt().halt is None
    (theirs,) = planned.view().decisions.values()
    done = []

    def before(number: int, op: str, key: str) -> None:
        if done or op != "create" or not key.startswith("journal/"):
            return
        if made.kinds().count("read") >= 2:
            done.append(True)
            read = max(made.view().reads)
            gld, uso = theirs.orders
            market = replace(gld, type=OrderType.MARKET, time_in_force=TimeInForce.DAY)
            made._record(replace(theirs, orders=(market, uso), read=read, synced=read))

    made.store.before = before
    result = made.send_attempt()
    assert done and result.halt is not None and "another plan" in result.halt.reason
    first, _ = gates_names(made)
    assert f"it plans {first} for 3 as market," in result.halt.reason
    assert f"this stage planned {first} for 3 as market_on_close," in result.halt.reason
    assert made.submits() == []


def test_an_identical_plan_in_the_journal_is_this_stages_own_and_goes_out_once() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    planned = world()
    planned.ready(close_of(FULL), PAIR)
    assert planned.send_attempt().halt is None
    (same,) = planned.view().decisions.values()
    done = []

    def before(number: int, op: str, key: str) -> None:
        # The same plan, with this stage's own read, lands just before the stage records it,
        # as an append whose answer was lost would leave it.
        if done or op != "create" or not key.startswith("journal/"):
            return
        if made.kinds().count("read") >= 2:
            done.append(True)
            view = made.view()
            read = max(view.reads)
            made._record(replace(same, read=read, synced=view.through.seq))

    made.store.before = before
    result = made.send_attempt()
    assert done and result.halt is None
    assert made.kinds(made.before).count("decision") == 1
    assert made.submits() == gates_names(made)


def test_a_takeover_looks_up_a_leg_a_kill_left_sending_and_cancels_it() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)

    def before(number: int, op: str, key: str) -> None:
        # The broker has placed the first leg, and the process dies as the journal is to take
        # its answer.
        if op == "create" and key.startswith("journal/") and made.kinds()[-1:] == ["sending"]:
            if made.submits():
                raise _Killed

    made.store.before = before
    with pytest.raises(_Killed):
        made.send_attempt(made.sender(runner=ONE))
    made.store.before = lambda number, op, key: None
    first = gates_names(made)[0]
    assert made.states() == {first: "Sending"} and made.submits() == [first]
    made.alarms.sent.clear()
    made.restart()
    again = made.send_attempt(made.sender(writer="f" * 32, runner=RESTARTED))
    second = gates_names(made)[1]
    assert again.halt is not None and "its stage was taken over" in again.halt.reason
    assert f"{first} of {CHAN} went and its partner {second} did not" in again.halt.reason
    # Execution@1's runner is gone, so its leg is looked up, found, and cancelled, its partner is
    # abandoned, and nothing is sent again.
    assert made.states() == {first: "Cancelled", second: "Abandoned"}
    assert made.submits() == [first]
    assert made.kinds().count("cancel") == 1
    # The takeover stored the halt as the decision's send result itself, and every order
    # settled, so it sends no alarm of its own.
    assert made.store.blobs[made.result_key(SEND_STAGE)] == encode(again)
    assert not any(a.cause.startswith("execution.taken") for a in made.alarms.alarms)


@pytest.mark.parametrize("why", ["after the close", "with the snapshot unreadable"])
def test_a_claim_names_every_planned_order_however_the_loss_reads(why) -> None:
    made = world()
    sent(made, FULL)
    if why == "after the close":
        made.clock.at = made.at + timedelta(hours=1)
    else:
        made.store.drop(output_key(DEPLOYMENT, made.run, made.at, "data", "snapshot"))
    again = made.send_attempt(made.sender(writer="f" * 32))
    assert again.halt is not None
    reason = again.halt.reason
    for name in gates_names(made):
        assert f"{name} is Acknowledged" in reason
    if why == "after the close":
        # The reading at the decision's own time is inside its stop, so it counts as read, and
        # the second reading's halt past the close joins nothing.
        assert "session's close at" not in reason and "could not be read" not in reason
    else:
        assert reason.index("Acknowledged") < reason.index("The day's loss could not be read")


def test_a_run_with_no_broker_halts_the_send_stage_before_its_claim() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    result = made.send_attempt(made.sender(brokers=Halt("no broker is built on shadow")))
    assert result.halt is not None and result.halt.reason == "no broker is built on shadow"
    assert claim_key(DEPLOYMENT, made.run, made.at) not in made.store.blobs


def test_a_strategy_switch_that_cannot_be_read_halts() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    made.store.refuse(("get", off_switch_key("sim-1", CHAN)))
    alarms = len(made.alarms.sent)
    result = made.send_attempt()
    assert result.halt is not None and "off switch unreadable" in result.halt.reason
    assert "decision" not in made.kinds(made.before)
    # The store did not answer, so it pages once with the owner's step (#211).
    (page,) = made.alarms.sent[alarms:]
    assert "strategy off switch unreadable" in page and "The owner's step" in page


def test_a_switch_cleared_between_the_legs_never_sends_the_second_alone() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    switch = off_switch_key("sim-1", CHAN)

    def before(number: int, op: str, key: str) -> None:
        kinds = made.kinds()
        if op == "create" and key.startswith("journal/"):
            if kinds[-1:] == ["decision"]:
                made.store.put(switch, b"off")
            elif kinds[-1:] == ["abandoned"] and switch in made.store.blobs:
                made.store.drop(switch)

    made.store.before = before
    outcome = made.outcome(made.send_attempt())
    assert outcome.strategies[0].end is StrategyEnd.PARTLY_SENT
    assert made.submits() == []


def test_a_send_that_raises_after_a_sending_abandons_the_rest_and_names_each_leg(
    monkeypatch,
) -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    real = OrderPath.send

    def send(self, name, **kwargs):
        if name == second:
            raise RuntimeError("the path broke")
        return real(self, name, **kwargs)

    monkeypatch.setattr(OrderPath, "send", send)
    result = made.send_attempt()
    assert result.halt is not None and "raised RuntimeError" in result.halt.reason
    # The second leg never went, so the first is cancelled rather than left alone.
    assert made.states() == {first: "Cancelled", second: "Abandoned"}
    assert f"{first} to buy 3 GLD is Cancelled" in made.alarms.sent[-1]


def test_a_failing_order_left_approved_is_abandoned_with_the_rest(monkeypatch) -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    real = OrderPath.send

    def send(self, name, **kwargs):
        if name == first:
            # The order is approved and journaled so, and then the path breaks.
            self.hold([name])
            raise RuntimeError("the path broke")
        return real(self, name, **kwargs)

    monkeypatch.setattr(OrderPath, "send", send)
    result = made.send_attempt()
    assert result.halt is not None and "raised RuntimeError" in result.halt.reason
    assert made.states() == {first: "Abandoned", second: "Abandoned"}
    assert made.submits() == []


def test_an_ended_plans_order_the_journal_will_not_take_still_alarms_on_every_leg() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    switch = off_switch_key("sim-1", CHAN)

    def before(number: int, op: str, key: str) -> None:
        kinds = made.kinds()
        if op == "create" and key.startswith("journal/"):
            if kinds[-1:] == ["decision"]:
                made.store.put(switch, b"off")
            elif kinds[-1:] == ["abandoned"]:
                # The store takes no more of the journal once the first leg is abandoned.
                raise StoreUnavailable(key, "the store's own text")

    made.store.before = before
    result = made.send_attempt()
    assert result.halt is not None
    assert "The plan's orders stand so" in result.halt.reason
    assert any("The plan's orders stand so" in reason for reason in made.alarms.sent)
    assert made.submits() == []


def test_a_failure_whose_journal_cannot_be_read_still_names_its_cause_and_every_leg(
    monkeypatch,
) -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    real = OrderPath.send

    def send(self, name, **kwargs):
        if name == second:
            made.store.refuse(("*", "journal/"))
            raise RuntimeError("the path broke")
        return real(self, name, **kwargs)

    monkeypatch.setattr(OrderPath, "send", send)
    alarms = len(made.alarms.sent)
    result = made.send_attempt()
    reason = result.halt.reason
    assert "raised RuntimeError" in reason and "could not be read" in reason
    # The leg this call saw acknowledged is named, and the one it cannot read back is not known.
    assert f"stand so: {first} acknowledged, {second} not known, since the journal" in reason
    # The leg whose call failed may be at the broker, so nothing says it was not sent.
    assert "none of them was sent" not in reason
    assert made.submits() == [first]
    # One alarm for the outage and one naming every leg, and no abandon is tried on it.
    sent = made.alarms.sent[alarms:]
    assert len(sent) == 2 and sent[0].startswith("account sim-1: the journal could not be read")
    assert "The plan's orders stand so" in sent[1]


def test_a_journal_that_turns_unreadable_after_the_abandons_names_each_leg_as_last_read(
    monkeypatch,
) -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    real = OrderPath.send

    def send(self, name, **kwargs):
        if name == second:
            raise RuntimeError("the path broke")
        return real(self, name, **kwargs)

    def before(number: int, op: str, key: str) -> None:
        if op != "create" and key.startswith("journal/") and "abandoned" in made.kinds():
            raise StoreUnavailable(key, "the store's own text")

    monkeypatch.setattr(OrderPath, "send", send)
    made.store.before = before
    result = made.send_attempt()
    reason = result.halt.reason
    # The page names each leg as the journal last read it, and says the read is old.
    assert f"stand so: {first} to buy 3 GLD is Acknowledged, the broker's sim-o-1" in reason
    assert "as the journal last read them, before a later read or write failed" in reason
    assert f"{second} to sell 5 USO has no entry" in reason
    assert "the store's own text" not in reason
    # The second leg was abandoned before the journal went, so nothing says it was not.
    assert "not journaled abandoned" not in reason
    assert made.kinds()[-1] == "abandoned"


@pytest.mark.parametrize("leg", [0, 1], ids=["first", "second"])
@pytest.mark.parametrize(
    ("fault", "state"),
    [(OrderFault.REJECT, "Rejected"), (OrderFault.LOSE_ANSWER, "InDoubt")],
    ids=["rejected", "in-doubt"],
)
def test_a_leg_the_broker_rejects_or_leaves_in_doubt_ends_the_plan(leg, fault, state) -> None:
    planned = [order_id(CHAN, close_of(FULL), 1), order_id(CHAN, close_of(FULL), 2)]
    made = world(faults=Faults(orders={planned[leg]: fault}))
    made.ready(close_of(FULL), PAIR)
    result = made.send_attempt()
    assert result.halt is not None and f"the order {planned[leg]} is {state}" in result.halt.reason
    # The broker placed each leg before the one that failed, that one too where it took it
    # and its answer was lost, and none after it. A rejected leg is never placed.
    taken = [planned[leg]] if fault is OrderFault.LOSE_ANSWER else []
    assert made.submits() == planned[:leg] + taken
    states = made.states()
    if leg == 0:
        # No leg went before it, so nothing is cancelled.
        assert states[planned[leg]] == state
        assert states[planned[1]] == "Abandoned"
    elif fault is OrderFault.LOSE_ANSWER:
        # One settle finds the second leg at the broker, so the pair is whole and nothing is
        # cancelled.
        assert states == {planned[0]: "Acknowledged", planned[1]: "Acknowledged"}
    else:
        # The second leg was rejected, so the first is cancelled.
        assert states == {planned[0]: "Cancelled", planned[1]: "Rejected"}


def test_a_kill_switch_pulled_before_the_second_leg_halts_and_cancels_the_first() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)

    def before(number: int, op: str, key: str) -> None:
        if op == "create" and key.startswith("journal/") and made.kinds()[-1:] == ["ack"]:
            made.store.put(kill_switch_key("sim-1"), b"pulled")

    made.store.before = before
    result = made.send_attempt()
    assert result.halt is not None and "kill switch stands" in result.halt.reason
    assert made.submits() == [first]
    # No kill switch stops a cancel, so the leg that went alone is cancelled.
    assert made.states() == {first: "Cancelled", second: "Abandoned"}


def test_a_portfolio_result_that_names_no_forecast_halts_before_any_plan() -> None:
    made = world()
    made.ready(close_of(FULL), PAIR)
    made.targets(made.at, PAIR, named=False)
    result = made.send_attempt()
    assert result.halt is not None and "names no" in result.halt.reason
    assert "decision" not in made.kinds(made.before)


# Helpers


def _item(made: SendWorld):
    from ithildinruntime.runtime.loop import Item
    from tests.support.recover_world import Waits

    return Item(made.at, "execution/send"), Waits()


def gates_names(made: SendWorld, planned_only: bool = False) -> list[str]:
    """The ids the plan at the newest decision gives its orders, as `plan_orders` numbers them."""
    from ithildinruntime.core import order_id

    if planned_only:
        seq = made.view().decided.get(made.at)
        if seq is None:
            return []
        return [o.client_order_id for o in made.view().decisions[seq].orders]
    return [order_id(CHAN, made.at, 1), order_id(CHAN, made.at, 2)]


_ = (output_key, gates)


def test_a_leg_the_broker_took_whose_ack_the_journal_lost_is_never_called_unsent(
    monkeypatch,
) -> None:
    """The journal goes once the broker has the second leg, so only the broker knows its fate."""
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)

    def refuse(intent) -> None:
        if intent.client_order_id == second:
            made.store.refuse(("*", "journal/"))

    watch_submits(monkeypatch, after=refuse)
    result = made.send_attempt()
    reason = result.halt.reason
    assert made.submits() == [first, second]
    assert "none of them was sent" not in reason
    assert f"stand so: {first} acknowledged, {second} not known, since the journal" in reason


def test_an_outage_the_path_raises_stops_every_write_and_pages_the_legs_once(
    monkeypatch,
) -> None:
    """The path raises an `Outage` before the broker's call, so the leg was not sent."""
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    real = OrderPath.send
    tried: list[str] = []

    def send(self, name, **kwargs):
        if name == second:
            made.store.refuse(("*", "journal/"))
            raise self._outage("the journal could not be read: StoreUnavailable")
        return real(self, name, **kwargs)

    def abandon(self, name, reason):
        tried.append(name)
        raise AssertionError("no abandon is tried once the store did not answer")

    monkeypatch.setattr(OrderPath, "send", send)
    monkeypatch.setattr(OrderPath, "abandon", abandon)
    alarms = len(made.alarms.sent)
    result = made.send_attempt()
    reason = result.halt.reason
    assert tried == [] and made.submits() == [first]
    down = "since a store stopped answering"
    assert f"{second} was not journaled abandoned by this stage, {down}" in reason
    assert f"stand so: {first} acknowledged, {second} not sent, {down}" in reason
    # The outage's own page and the one naming every leg.
    sent = made.alarms.sent[alarms:]
    assert len(sent) == 2 and "The plan's orders stand so" in sent[1]


def test_an_outage_at_a_legs_last_checks_pages_once_and_keeps_its_abandoned(monkeypatch) -> None:
    """The real path meets the outage after the `sending`, so the leg was not sent (#211 item 11).

    Its `abandoned` is tried once with no page, kept while the store is down, and stored at the
    next settle.
    """
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    real = OrderPath._checked

    def checked(self, cleared):
        if cleared.name == second:
            made.store.refuse(("*", "journal/"))
        return real(self, cleared)

    monkeypatch.setattr(OrderPath, "_checked", checked)
    alarms = len(made.alarms.sent)
    result = made.send_attempt()
    reason = result.halt.reason
    assert made.submits() == [first]
    assert f"The abandoned of {second} is kept and tried again before the next send" in reason
    down = "since a store stopped answering"
    assert f"stand so: {first} acknowledged, {second} not sent, {down}" in reason
    # The outage's own page and the one naming every leg.
    sent = made.alarms.sent[alarms:]
    assert len(sent) == 2, sent
    assert "could not be read" in sent[0] and "The plan's orders stand so" in sent[1]
    made.store.refuse()
    made.account.settle(lambda: None)
    assert made.view().orders[second].state is OrderState.ABANDONED


def test_an_outage_at_an_orders_gate_check_pages_once_and_leaves_it_for_recover(
    monkeypatch,
) -> None:
    """The journal goes between the order's `intent` and its check, so no `abandoned` is tried."""
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    real = OrderPath._before
    calls: list[str] = []

    def before(self, name, last):
        calls.append(name)
        if len(calls) == 1:
            # The first `_before` of a send is the gate check's, inside `_asked`.
            made.store.refuse(("*", "journal/"))
        return real(self, name, last)

    monkeypatch.setattr(OrderPath, "_before", before)
    alarms = len(made.alarms.sent)
    result = made.send_attempt()
    assert result.halt is not None
    assert made.submits() == []
    sent = made.alarms.sent[alarms:]
    assert len(sent) == 2, sent
    assert "could not be read" in sent[0] and "The plan's orders stand so" in sent[1]
    made.store.refuse()
    assert made.view().orders[first].state is OrderState.INTENDED
    assert second not in made.view().orders


def test_a_sending_missing_at_its_read_back_is_no_outage(monkeypatch) -> None:
    """The store answered that the entry is gone, so it halts as before and pages no outage."""
    from ithildinruntime.core import BlobMissing, journal_entry_key

    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    real = OrderPath._just_sending
    once: list[str] = []

    def just_sending(self, view, cleared, tries):
        if cleared.name == second:
            key = journal_entry_key(ACCOUNT, cleared.ack.seq)

            def gone(number: int, op: str, k: str) -> None:
                if op == "get" and k == key and not once:
                    once.append(k)
                    raise BlobMissing(k, "no such key")

            made.store.before = gone
        return real(self, view, cleared, tries)

    monkeypatch.setattr(OrderPath, "_just_sending", just_sending)
    alarms = len(made.alarms.sent)
    result = made.send_attempt()
    assert made.submits() == [first] and once
    assert "could not be read: BlobMissing" in result.halt.reason
    (page,) = made.alarms.sent[alarms:]
    assert "The owner's step" not in page
    assert made.view().orders[second].state is OrderState.ABANDONED


def test_an_outage_reading_back_a_legs_sending_pages_once_and_keeps_its_abandoned(
    monkeypatch,
) -> None:
    """The read back of the `sending` among the last checks is an outage like the rest."""
    from ithildinruntime.core import journal_entry_key

    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    real = OrderPath._just_sending

    def just_sending(self, view, cleared, tries):
        if cleared.name == second:
            made.store.refuse(("get", journal_entry_key(ACCOUNT, cleared.ack.seq)))
        return real(self, view, cleared, tries)

    monkeypatch.setattr(OrderPath, "_just_sending", just_sending)
    alarms = len(made.alarms.sent)
    result = made.send_attempt()
    assert made.submits() == [first]
    sent = made.alarms.sent[alarms:]
    assert len(sent) == 2, sent
    assert "could not be read" in sent[0] and "The owner's step" in sent[0]
    made.store.refuse()
    assert "could not be read" in result.halt.reason
    assert made.view().orders[second].state is OrderState.ABANDONED


@pytest.mark.parametrize(
    ("key", "said"),
    [
        (lambda: caps_key(ACCOUNT), "the hard caps could not be read again"),
        (lambda: kill_switch_key(ACCOUNT), "kill switch unreadable"),
    ],
    ids=["the hard caps", "a control"],
)
def test_an_outage_at_a_read_among_the_last_checks_pages_once_and_keeps_its_abandoned(
    monkeypatch, key, said: str
) -> None:
    """A read the store does not answer is an outage, not a halt that pages nowhere."""
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    real = OrderPath._checked

    def checked(self, cleared):
        if cleared.name == second:
            made.store.refuse(("get", key()))
        return real(self, cleared)

    monkeypatch.setattr(OrderPath, "_checked", checked)
    alarms = len(made.alarms.sent)
    result = made.send_attempt()
    reason = result.halt.reason
    assert made.submits() == [first]
    assert said in reason
    sent = made.alarms.sent[alarms:]
    assert len(sent) == 2, sent
    assert said in sent[0]
    assert "The owner's step" in sent[0] and "The plan's orders stand so" in sent[1]
    # The path's outage stops every later read, so the legs come from what this call saw.
    down = "since a store stopped answering"
    assert f"stand so: {first} acknowledged, {second} not sent, {down}" in reason
    made.store.refuse()
    made.account.settle(lambda: None)
    assert made.view().orders[second].state is OrderState.ABANDONED


def test_an_outage_at_an_abandon_after_a_failed_send_names_a_store(monkeypatch) -> None:
    """The send's halt is no outage and the journal answers, then the first abandon meets one."""
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    real = OrderPath.send

    def send(self, name, **kwargs):
        if name == first:
            raise Halt("the first leg halted")
        return real(self, name, **kwargs)

    def abandon(self, name, reason):
        made.store.refuse(("*", "journal/"))
        raise self._outage("the journal could not be read: StoreUnavailable")

    monkeypatch.setattr(OrderPath, "send", send)
    monkeypatch.setattr(OrderPath, "abandon", abandon)
    alarms = len(made.alarms.sent)
    result = made.send_attempt()
    reason = result.halt.reason
    down = "since a store stopped answering"
    assert f"{first}, {second} were not journaled abandoned by this stage, {down}" in reason
    said = f"The plan's orders stand so: {first} to buy 3 GLD was not sent; {second} to sell 5 USO"
    assert f"{said} was not sent, as the journal last read them" in reason
    # The abandon's own outage page and the one naming every leg.
    assert len(made.alarms.sent[alarms:]) == 2


def test_a_first_leg_whose_call_failed_with_the_journal_gone_leaves_the_second_unsent(
    monkeypatch,
) -> None:
    """The second leg was never tried, so it alone is named not sent, and never submitted."""
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)

    def send(self, name, **kwargs):
        made.store.refuse(("*", "journal/"))
        raise RuntimeError("the path broke")

    monkeypatch.setattr(OrderPath, "send", send)
    result = made.send_attempt()
    reason = result.halt.reason
    assert made.submits() == []
    unread = "since the journal could not be read"
    assert f"{second} was not journaled abandoned by this stage, {unread}" in reason
    assert f"stand so: {first} not known, {second} not sent, since the journal" in reason


@pytest.mark.parametrize("at", ["hold", "abandon"], ids=["at the hold", "at the first abandon"])
def test_a_refused_plan_stops_its_writes_at_the_first_outage(monkeypatch, at: str) -> None:
    """A store that stopped answering paged once, and each later write would page it again."""
    made = world()
    made.ready(close_of(FULL), PAIR)
    names = [f"ith-{CHAN}-x-{n}" for n in (1, 2, 3)]
    tried: list[str] = []

    def outage(self) -> Halt:
        return self._outage("the journal could not be read: StoreUnavailable")

    def hold(self, client_order_ids):
        if at == "hold":
            # The store has stopped answering, so a read after the hold would page again.
            made.store.refuse(("*", "journal/"))
            raise outage(self)
        return ()

    def abandon(self, name, reason):
        tried.append(name)
        raise outage(self)

    monkeypatch.setattr(OrderPath, "ask", lambda self, n: (Asked(n[0], None, "refused"),))
    monkeypatch.setattr(OrderPath, "hold", hold)
    monkeypatch.setattr(OrderPath, "abandon", abandon)
    stage = made.sender()
    path = made.path()
    alarms = len(made.alarms.sent)
    with pytest.raises(Halt) as halted:
        stage._asked(path, names, lambda: None)
    assert tried == ([] if at == "hold" else names[:1])
    assert halted.value.reason.count("the journal could not be read") == 1
    # The outage's own page and the one that says nothing is sent.
    sent = made.alarms.sent[alarms:]
    assert len(sent) == 2 and sent[1].startswith("account sim-1: nothing is sent: refused")
    assert sum("could not be read" in a for a in sent) == 2


@pytest.mark.parametrize("whole", [False, True], ids=["its inputs", "the whole store"])
def test_an_outage_reading_a_plans_inputs_at_the_ask_pages_once_and_asks_nothing_more(
    monkeypatch, whole: bool
) -> None:
    """The ask meets the outage, which is no refusal, so the hold never reads the inputs again."""
    made = world()
    made.ready(close_of(FULL), PAIR)
    real = OrderPath._inputs

    def down(number: int, op: str, key: str) -> None:
        # Each input of the decision, and not the stage's own files, so its halt is stored.
        inputs = op == "get" and key.startswith("runs/") and "/execution/" not in key
        if inputs or (whole and key.startswith("journal/")):
            raise StoreUnavailable(key, "AccessDenied: the store's own text")

    def inputs(self, planned, *more):
        made.store.before = down
        return real(self, planned, *more)

    held: list[str] = []
    monkeypatch.setattr(OrderPath, "_inputs", inputs)
    monkeypatch.setattr(OrderPath, "hold", lambda self, n: held.append("hold"))
    alarms = len(made.alarms.sent)
    result = made.send_attempt()
    assert result.halt is not None and held == []
    assert made.submits() == []
    sent = made.alarms.sent[alarms:]
    assert len(sent) == 2, sent
    assert "did not answer a read" in sent[0]
    assert sent[1].startswith("account sim-1: nothing is sent")
    # Nothing is journaled after the plan, for the next recover to settle.
    made.store.before = lambda n, o, k: None
    assert made.view().orders == {}


def test_a_refused_plan_whose_journal_cannot_be_read_still_pages_that_nothing_is_sent(
    monkeypatch,
) -> None:
    """A fold that refuses an entry after the hold is named, and no abandon is tried."""
    made = world()
    made.ready(close_of(FULL), PAIR)
    names = [f"ith-{CHAN}-x-{n}" for n in (1, 2)]
    tried: list[str] = []
    monkeypatch.setattr(OrderPath, "ask", lambda self, n: (Asked(n[0], None, "refused"),))
    monkeypatch.setattr(OrderPath, "hold", lambda self, n: ())
    monkeypatch.setattr(OrderPath, "abandon", lambda self, name, why: tried.append(name))
    stage = made.sender()
    path = made.path()
    monkeypatch.setattr(
        Account, "view", lambda *a, **_: (_ for _ in ()).throw(Halt("entry 9 is refused"))
    )
    alarms = len(made.alarms.sent)
    with pytest.raises(Halt) as halted:
        stage._asked(path, names, lambda: None)
    assert tried == []
    assert "entry 9 is refused" in halted.value.reason
    (page,) = made.alarms.sent[alarms:]
    assert page.startswith("account sim-1: nothing is sent: refused") and "entry 9" in page


def test_a_journal_whose_fold_refuses_an_entry_names_its_cause_and_every_leg_in_order(
    monkeypatch,
) -> None:
    """The journal answers and cannot be read, which is no outage, and nothing is abandoned."""
    made = world()
    made.ready(close_of(FULL), PAIR)
    first, second = gates_names(made)
    real = Account.view

    def send(self, name, **kwargs):
        monkeypatch.setattr(
            Account, "view", lambda *a, **_: (_ for _ in ()).throw(Halt("entry 9 is refused"))
        )
        raise RuntimeError("the path broke")

    tried: list[str] = []
    monkeypatch.setattr(OrderPath, "send", send)
    monkeypatch.setattr(OrderPath, "abandon", lambda self, name, why: tried.append(name))
    result = made.send_attempt()
    monkeypatch.setattr(Account, "view", real)
    reason = result.halt.reason
    assert "entry 9 is refused" in reason and "did not answer" not in reason
    assert f"stand so: {first} not known, {second} not sent, since the journal" in reason
    assert made.submits() == []
    # No abandon is tried on a journal that cannot be read.
    assert tried == []


# The sync's lookup of an order the broker no longer lists


def _dropped_at_the_send(monkeypatch, lookup=None) -> SendWorld:
    """A pair working at day 2's recover that the broker no longer lists at its send stage."""
    first, second = order_id(CHAN, close_of(FULL), 1), order_id(CHAN, close_of(FULL), 2)
    made = world(faults=Faults(orders={first: OrderFault.FILL_NONE, second: OrderFault.FILL_NONE}))
    made.ready(close_of(FULL), PAIR)
    assert made.send_attempt().halt is None
    working = made.broker().open_orders().orders
    assert {o.client_order_id for o in working} == {first, second}
    real = SimulatedBroker.open_orders
    shown = {"working": True}

    def open_orders(self):
        read = real(self)
        return replace(read, orders=working) if shown["working"] else read

    monkeypatch.setattr(SimulatedBroker, "open_orders", open_orders)
    if lookup is not None:
        monkeypatch.setattr(SimulatedBroker, "lookup", lookup)
    made.ready(close_of(DAYS[1]), {CHAN: {GLD: 0, USO: 0}})
    # From here the broker lists neither: they expired at day 1's close.
    shown["working"] = False
    return made


def _send_lookups(made: SendWorld) -> list[tuple[str, OrderLookup]]:
    prefix = output_key(DEPLOYMENT, made.run, made.at, SEND_STAGE, "x").rpartition("/")[0]
    keys = sorted(k for k in made.store.blobs if k.startswith(f"{prefix}/lookup-"))
    return [(k, decode_output(made.store.blobs[k], OrderLookup).entries[0]) for k in keys]


def test_the_send_stages_sync_stores_its_lookup_of_an_order_gone_from_the_list(
    monkeypatch,
) -> None:
    made = _dropped_at_the_send(monkeypatch)
    before = len(made.kinds())
    result = made.send_attempt()
    assert result.halt is None, result.halt.reason
    # Each end follows the send stage's own `read` entry for its stored lookup.
    assert made.kinds()[before:][:5] == ["read", "read", "expired", "read", "expired"]
    stored = _send_lookups(made)
    assert [k.rpartition("/")[2] for k, _ in stored] == ["lookup-1.json", "lookup-2.json"]
    reads = list(made.view().reads.values())[-3:]
    assert [r.stage for r in reads] == [SEND_STAGE] * 3
    assert [r.ref.key for r in reads[1:]] == [k for k, _ in stored]
    assert all(found.answer is not None and found.answer.raw for _, found in stored)
    assert {k for k, _ in stored} <= {ref.key for ref in result.outputs}


def test_the_send_stages_sync_halts_naming_the_lookup_it_stored(monkeypatch) -> None:
    def lookup(self, broker_order_id):
        return Ack(Outcome.NOT_FOUND, None, None, b"{}", self._stamp()[0])

    made = _dropped_at_the_send(monkeypatch, lookup)
    submits = made.submits()
    result = made.send_attempt()
    assert result.halt is not None
    ((key, found),) = _send_lookups(made)
    assert key.endswith("/execution/send/lookup-1.json")
    assert f"its lookup found no such order, as {key}" in result.halt.reason
    assert found.answer is not None and found.answer.raw == b"{}"
    assert made.view().reads[max(made.view().reads)].stage == SEND_STAGE
    assert made.submits() == submits


def _watch_loss(monkeypatch) -> list[str]:
    """Each reading of the day's loss after a halt, which an outage never reaches."""
    calls: list[str] = []
    real = SendStage._loss_after

    def loss_after(self, halted, *args, **kwargs):
        calls.append(halted)
        return real(self, halted, *args, **kwargs)

    monkeypatch.setattr(SendStage, "_loss_after", loss_after)
    return calls


def test_a_lookup_in_the_send_stages_sync_that_halts_reads_the_days_loss(monkeypatch) -> None:
    def lookup(self, broker_order_id):
        return Ack(Outcome.NOT_FOUND, None, None, b"{}", self._stamp()[0])

    made = _dropped_at_the_send(monkeypatch, lookup)
    read = _watch_loss(monkeypatch)
    result = made.send_attempt()
    assert result.halt is not None
    assert len(read) == 1 and "found no such order, as " in read[0]


@pytest.mark.parametrize("refused", ["the lookup", "its read", "the end"])
def test_an_outage_in_the_send_stages_sync_stays_an_outage_and_reads_no_loss(
    monkeypatch, refused: str
) -> None:
    made = _dropped_at_the_send(monkeypatch)
    read = _watch_loss(monkeypatch)
    # The send stage's read, then the first order's lookup and its `read`, then its end.
    n = len(made.rows())
    if refused == "the lookup":

        def down(number: int, op: str, key: str) -> None:
            if op == "create" and "/execution/send/lookup-" in key:
                raise StoreUnavailable(key, "AccessDenied: the store's own text")

        made.store.before = down
    else:
        made.store.refuse(
            ("create", journal_entry_key(ACCOUNT, n + (2 if refused == "its read" else 3)))
        )
    submits = made.submits()
    result = made.send_attempt()
    made.store.before = lambda number, op, key: None
    assert result.halt is not None
    # An outage passes through the sync unchanged, so the loss is not read against a store
    # that does not answer.
    assert read == [], read
    assert made.submits() == submits
    if refused == "the end":
        # The journal's own words, with no stored key joined on as a plain halt's are.
        assert "expired was not stored in the journal" in result.halt.reason
        assert "/execution/send/lookup-" not in result.halt.reason, result.halt.reason
    if refused != "the lookup":
        # The answer this attempt stored is listed and named, with no read of the store.
        lookups = [ref.key.rpartition("/")[2] for ref in result.outputs if "/lookup-" in ref.key]
        assert lookups == ["lookup-1.json"]
        named = [k.rpartition("/")[2] for k in result.header.inputs if "/lookup-" in k]
        assert named == ["lookup-1.json"]


def test_a_journal_down_after_a_lookup_halts_keeps_the_halt_and_names_the_lookup(
    monkeypatch,
) -> None:
    def lookup(self, broker_order_id):
        return Ack(Outcome.NOT_FOUND, None, None, b"{}", self._stamp()[0])

    made = _dropped_at_the_send(monkeypatch, lookup)
    read = _watch_loss(monkeypatch)
    # The send stage's read, then the lookup's `read`, after which the journal lists nothing.
    landed = journal_entry_key(ACCOUNT, len(made.rows()) + 2)
    down = {"now": False}

    def before(number: int, op: str, key: str) -> None:
        if down["now"] and op == "list":
            raise StoreUnavailable(key, "AccessDenied: the store's own text")

    def after(number: int, op: str, key: str) -> None:
        if op == "create" and key == landed:
            down["now"] = True

    made.store.before, made.store.after = before, after
    result = made.send_attempt()
    made.store.before = made.store.after = lambda number, op, key: None
    assert result.halt is not None
    # The lookup's own halt is the one told, naming where its answer is kept, and the loss is
    # read after it as after any plain halt.
    key = next(ref.key for ref in result.outputs if "/lookup-" in ref.key)
    assert key.endswith("/execution/send/lookup-1.json")
    assert f"its lookup found no such order, as {key}" in result.halt.reason, result.halt.reason
    assert len(read) == 1
    assert [k for k in result.header.inputs if "/lookup-" in k] == [key]


def test_a_whole_store_down_after_the_lookup_still_names_it(monkeypatch) -> None:
    made = _dropped_at_the_send(monkeypatch)
    # The send stage's read and the first lookup's `read` land, then every call fails.
    refused = journal_entry_key(ACCOUNT, len(made.rows()) + 3)
    down = {"now": False}

    def before(number: int, op: str, key: str) -> None:
        if op == "create" and key == refused:
            down["now"] = True
        if down["now"]:
            raise StoreUnavailable(key, "AccessDenied: the store's own text")

    made.store.before = before
    result = made.send_attempt()
    made.store.before = lambda number, op, key: None
    assert result.halt is not None
    # Listed and named with no read of the store, which answers nothing.
    lookups = [ref.key.rpartition("/")[2] for ref in result.outputs if "/lookup-" in ref.key]
    assert lookups == ["lookup-1.json"]
    assert [k.rpartition("/")[2] for k in result.header.inputs if "/lookup-" in k] == lookups
