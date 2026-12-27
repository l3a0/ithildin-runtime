"""The day's loss read on a halt of the send stage's steps 2 to 4, for #247.

Every figure is made up. A short GLD position of 3 shares, filled at the first
close of 100, reads a loss of 3 at the next decision, where GLD is marked at
101 against V. On the session after that the price is back at 100, the stop is
loosened to 1000 and the target covers the short. A case plants one fault on
the first of those two days. Where the stop latched, the next day halts on
"loss stop stands"; where it did not, the order to cover goes out, which is the
defect #247 closes.

Each firing asserts the reading itself, a loss of 3.0000 against a stop of
1.0000, the `stop_fired` reason, and exactly one alarm sent during the run
under test that names the loss and the stop. A count of orders alone passes a
fix that fires on every halt.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.core import (
    DATA_STAGE,
    LOSS_UNREAD,
    PORTFOLIO_STAGE,
    RECOVER_STAGE,
    RISK_SECTION,
    RISK_STAGE,
    SEND_STAGE,
    VALUATION_OUTPUT,
    DecisionResult,
    FillsRead,
    Halt,
    ReceivedPage,
    Stopped,
    StopState,
    account_halt_key,
    account_halts_prefix,
    caps_key,
    claim_key,
    decode,
    loss_stop_key,
    off_switch_key,
    result_key,
    wait_halt_key,
)
from ithildinruntime.core.storage import StoreUnavailable
from ithildinruntime.execution import send
from ithildinruntime.execution.account import Account
from ithildinruntime.execution.brokers.faults import EditPosition, Faults
from ithildinruntime.execution.holds import HoldBlob
from ithildinruntime.execution.order_path import Unread, UnreadFired
from ithildinruntime.journal import ClearEntry, DecisionEntry, VerdictEntry
from tests.support import gates
from tests.support.journals import BY
from tests.support.order_world import CASH, RUN, SHADOW_TOP, World, caps_blob
from tests.support.order_world import DEPLOYMENT as PAPER
from tests.support.recover_world import Polls
from tests.support.send_world import (
    BEFORE_BOOT,
    CHAN,
    ONE,
    RESTARTED,
    SendWorld,
    risked,
    strategy,
)
from tests.support.send_world import TWO as EXECUTION_2
from tests.support.sim_world import ACCOUNT, DEPLOYMENT, FULL, GLD, USO, after, close_of
from tests.support.stop_records import stops_of

DAYS = [FULL, after(FULL), after(FULL, 2), after(FULL, 3)]
CLOSES = {GLD: dict(zip(DAYS, (100, 101, 100, 100), strict=True)), USO: dict.fromkeys(DAYS, 20)}
SHORT = {CHAN: {GLD: -3, USO: 0}}
COVER = {CHAN: {GLD: 0, USO: 0}}
TWO = "two"
FIRED = "the day's loss of 3.0000 is past its stop of 1.0000"
MISSING = "the forecast of chan is missing"


def short_then(stop: Decimal = Decimal(1), targets=SHORT, **changes) -> SendWorld:
    """The short sent and filled on the first day, and the second day made ready."""
    made = SendWorld(CLOSES, **changes)
    made.ready(close_of(DAYS[0]), targets)
    first = made.send_stage()
    assert first.halt is None, first.halt.reason
    made.constraints = replace(made.constraints, loss_stop=stop)
    made.ready(close_of(DAYS[1]), SHORT)
    made.keeper.losses.clear()
    return made


def day_two(made: SendWorld) -> DecisionResult:
    """The price back, the stop loosened and the target covering the short, with no fault."""
    made.constraints = replace(made.constraints, loss_stop=Decimal(1000))
    made.store.before = lambda number, op, key: None
    made.faults = Faults()
    made.ready(close_of(DAYS[2]), COVER)
    return made.send_stage()


def stop_kinds(made: SendWorld) -> list[str]:
    return [k for k in made.kinds() if k.startswith("stop_")]


def loss_key(made: SendWorld) -> str:
    """Where the loss that could not be read holds the account, at the newest decision."""
    return account_halt_key(ACCOUNT, "execution", LOSS_UNREAD, made.at, 1)


def listed(made: SendWorld) -> list[str]:
    return made.store.list(account_halts_prefix(ACCOUNT), None)


def held_on_loss(made: SendWorld, result: DecisionResult, paged: int) -> str:
    """The account held under `loss_unread`: its blob, its `hold` entry and one page, by firing.

    The blob keeps the halt's reason, so the person who clears it reads that the day's loss
    could not be read, whatever other cause held the decision too.
    """
    key = loss_key(made)
    assert result.halt is not None
    assert f"The account is held at {key}" in result.halt.reason
    assert key in listed(made)
    stored = decode(made.store.blobs[key], HoldBlob)
    assert (stored.account, stored.cause, stored.decision_at) == (ACCOUNT, LOSS_UNREAD, made.at)
    assert "The day's loss could not be read" in stored.halt.reason
    firing = key.rsplit("/", 1)[1].removesuffix(".json")
    assert firing in made.view().holds
    pages = [a for a in made.alarms.sent[paged:] if f"the hold {firing}" in a]
    assert len(pages) == 1 and "of the cause loss_unread" in pages[0]
    return firing


def refused_until_cleared(made: SendWorld, firing: str) -> None:
    """The next session's cover is refused on the hold, and goes out once a person clears it."""
    sent = len(made.submits())
    refused = day_two(made)
    assert refused.halt is not None
    assert f"account halt stands: {firing}.json" in refused.halt.reason
    assert len(made.submits()) == sent
    made._record(ClearEntry(firing, None, "a person read the day's loss by hand", BY))
    made.ready(close_of(DAYS[3]), COVER)
    traded = made.send_stage()
    assert traded.halt is None, traded.halt.reason
    assert len(made.submits()) == sent + 1


def latched(made: SendWorld, result: DecisionResult, paged: int, upstream: str) -> None:
    """What a firing on a halt leaves: the reading, its reason, one page and no order."""
    assert result.halt is not None
    reason = result.halt.reason
    assert reason.startswith(upstream) and reason.count(upstream) == 1
    assert FIRED in reason
    entry = made.view().stop.standing.entry
    assert (entry.reading.loss, entry.reading.bound, entry.reading.past) == (
        Decimal("3.0000"),
        Decimal("1.0000"),
        True,
    )
    assert entry.reason.startswith("the day's loss at the decision's own time read past its stop")
    assert f"read after the decision halted: {upstream}" in entry.reason
    # A sync that finds the book differs from the broker also holds the account, which pages
    # under its own kind, apart from the firing.
    (page,) = [a for a in made.alarms.sent[paged:] if ": the hold " not in a]
    assert FIRED in page
    # A reading past its stop pages under its own kind and row, not the firing with no reading.
    (raised,) = [a for a in made.alarms.alarms[paged:] if not a.cause.startswith("execution.held")]
    assert raised.cause == f"execution.loss-past:{ACCOUNT}"
    assert raised.row == "The day's loss read past its stop"
    assert stop_kinds(made) == ["stop_fired", "stop_stored"]
    assert "decision" not in made.kinds(made.before) and "intent" not in made.kinds(made.before)
    assert len(made.submits()) == 1


def holds(made: SendWorld) -> None:
    """The next session halts on the standing stop, and covers nothing."""
    result = day_two(made)
    assert result.halt is not None and "loss stop stands" in result.halt.reason
    assert len(made.submits()) == 1


def control(made: SendWorld, result: DecisionResult, paged: int, upstream: str, stage: str) -> None:
    """A loss inside its stop of 10 on a halt: the halt as it was, with its cause, and no more."""
    assert result.halt is not None and result.halt.reason == upstream
    assert result.halt.cause == made.result_ref(stage)
    assert made.keeper.losses, "the loss was not read"
    assert stop_kinds(made) == [] and made.alarms.sent[paged:] == []
    assert "decision" not in made.kinds(made.before) and "intent" not in made.kinds(made.before)
    assert len(made.submits()) == 1


# 1 and 2. A caps blob rewritten after recover is read at step 5 for its loss_stop alone.


@pytest.mark.parametrize(
    "rewrite",
    [
        {"stress_move": gates.d("0.01"), "stress_low": gates.d("0.02")},
        {"stress_through": date(2026, 1, 2), "stress_max_age_days": 1},
    ],
    ids=["stress-move-below-its-low", "stress-through-past-its-age"],
)
def test_a_caps_blob_rewritten_after_recover_still_latches_a_loss_past_its_stop(rewrite) -> None:
    made = short_then()
    made.rewrite_caps(**rewrite)
    paged = len(made.alarms.sent)
    result = made.send_stage()
    assert result.halt is not None and FIRED in result.halt.reason
    entry = made.view().stop.standing.entry
    assert entry.reading.loss == Decimal("3.0000") and entry.reading.bound == 1
    # No step before 5 halted, so the firing is step 5's own.
    assert entry.reason == "the day's loss at the decision's own time read past its stop"
    (page,) = made.alarms.sent[paged:]
    assert FIRED in page
    holds(made)


@pytest.mark.parametrize("stop", [Decimal(1), Decimal(10)], ids=["past", "control"])
def test_a_stress_move_past_its_age_still_latches_a_loss_past_its_stop(stop: Decimal) -> None:
    """The risk stage halts first when the age passes on the calendar, and the loss is read."""
    made = short_then(stop)
    reason = "the hard caps' stress_through is 2026-01-02, past the 1 allowed"
    made.stage_halted(made.at, RISK_STAGE, reason)
    paged = len(made.alarms.sent)
    result = made.send_stage()
    upstream = f"{made.result_key(RISK_STAGE)} holds a halt: {reason}"
    if stop == 10:
        control(made, result, paged, upstream, RISK_STAGE)
        return
    latched(made, result, paged, upstream)
    holds(made)


# 3 to 6. A halt before step 5 reads the loss.


def test_a_missing_forecast_still_latches_a_loss_past_its_stop() -> None:
    made = short_then()
    made.portfolio_halted(made.at, MISSING)
    paged = len(made.alarms.sent)
    result = made.send_stage()
    latched(made, result, paged, f"{made.result_key(PORTFOLIO_STAGE)} holds a halt: {MISSING}")
    holds(made)


@pytest.mark.parametrize("stop", [Decimal(1), Decimal(10)], ids=["past", "control"])
def test_a_halted_risk_stage_latches_a_loss_past_its_stop(stop: Decimal) -> None:
    made = short_then(stop)
    reason = "the deployment runs 2 strategies"
    made.stage_halted(made.at, RISK_STAGE, reason)
    paged = len(made.alarms.sent)
    result = made.send_stage()
    upstream = f"{made.result_key(RISK_STAGE)} holds a halt: {reason}"
    if stop == 10:
        control(made, result, paged, upstream, RISK_STAGE)
        return
    latched(made, result, paged, upstream)
    holds(made)


def garbled(made: SendWorld, key: str) -> None:
    """A read of `key` that answers with something other than a blob or a refusal."""

    def before(number: int, op: str, at: str) -> None:
        if op == "get" and at == key:
            raise ValueError("a read that answers with no switch")

    made.store.before = before


@pytest.mark.parametrize("stop", [Decimal(1), Decimal(10)], ids=["past", "control"])
def test_an_unreadable_off_switch_still_latches_a_loss_past_its_stop(stop: Decimal) -> None:
    made = short_then(stop)
    garbled(made, off_switch_key(ACCOUNT, CHAN))
    paged = len(made.alarms.sent)
    result = made.send_stage()
    upstream = "strategy off switch unreadable: ValueError"
    if stop == 10:
        # The switch's halt is the stage's own, so it carries no cause.
        assert result.halt is not None and result.halt.reason == upstream
        assert result.halt.cause is None and made.keeper.losses
        assert stop_kinds(made) == [] and made.alarms.sent[paged:] == []
        assert "decision" not in made.kinds(made.before)
        return
    latched(made, result, paged, upstream)
    holds(made)


class _Down:
    """A broker of the account that answers no call."""

    alias = ACCOUNT

    def __getattr__(self, name: str):
        def call(*args, **kwargs):
            raise ConnectionError("no answer")

        return call


@pytest.mark.parametrize("fault", ["the broker flat", "a broker that does not answer"])
def test_a_sync_halt_fires_on_a_loss_past_its_stop(fault: str) -> None:
    """The journal's book is read, which the sync found differs, so this reading can only fire."""
    made = short_then()
    if fault == "the broker flat":
        # Someone covers the short by hand, at the send's first read of the broker.
        made.faults = Faults(events={made.log.calls + 1: EditPosition(GLD, Decimal(3))})
        stage = made.sender()
    else:
        stage = made.sender(brokers=lambda at: _Down())  # type: ignore[arg-type,return-value]
    paged = len(made.alarms.sent)
    result = made.send_attempt(stage)
    assert result.halt is not None
    upstream = result.halt.reason.split(f". {FIRED}")[0]
    latched(made, result, paged, upstream)
    held = [a for a in made.alarms.sent[paged:] if ": the hold execution-book_differs-" in a]
    assert len(held) == (1 if fault == "the broker flat" else 0)
    # A reading past its stop fires, as before #264, and holds nothing for the loss.
    assert loss_key(made) not in listed(made)
    if fault == "a broker that does not answer":
        # With the broker flat, the next recover halts on the difference first.
        holds(made)


# 7. A loss inside its stop reads and leaves the halt as it was.


@pytest.mark.parametrize(
    ("stop", "fires"),
    [(Decimal("3.0001"), False), (Decimal(3), False), (Decimal("2.9999"), True)],
    ids=["a-step-below-the-stop", "at-the-stop", "a-step-above-the-stop"],
)
def test_a_loss_inside_its_stop_during_a_halt_fires_nothing(stop: Decimal, fires: bool) -> None:
    made = short_then(stop)
    made.portfolio_halted(made.at, MISSING)
    upstream = f"{made.result_key(PORTFOLIO_STAGE)} holds a halt: {MISSING}"
    paged = len(made.alarms.sent)
    result = made.send_stage()
    assert result.halt is not None
    assert made.keeper.losses, "the loss was not read"
    if fires:
        assert "past its stop of 2.9999" in result.halt.reason and stop_kinds(made)
        return
    assert result.halt.reason == upstream
    assert result.halt.cause == made.result_ref(PORTFOLIO_STAGE)
    assert stop_kinds(made) == [] and made.alarms.sent[paged:] == []
    assert "decision" not in made.kinds(made.before) and "intent" not in made.kinds(made.before)
    assert len(made.submits()) == 1


# 8 to 10. What the reading still halts on, and what it no longer does.


@pytest.mark.parametrize(
    ("blob", "why"),
    [
        (
            lambda: caps_blob(gates.caps(), ACCOUNT).replace(b'"loss_stop"', b'"stop"'),
            "holds no loss_stop",
        ),
        (
            lambda: caps_blob(gates.caps(loss_stop=Decimal(0)), ACCOUNT),
            "loss_stop is 0, not above zero",
        ),
        (lambda: caps_blob(gates.caps(), "paper-2"), "does not name the account"),
        (lambda: b"[]", "not a JSON object"),
    ],
    ids=["no-loss-stop", "a-stop-of-zero", "another-account", "no-object"],
)
def test_the_loss_reading_still_halts_on_a_caps_blob_that_is_not_whole(blob, why) -> None:
    made = short_then()
    made.portfolio_halted(made.at, MISSING)
    made.store.put(caps_key(ACCOUNT), blob())
    result = made.send_stage()
    assert result.halt is not None and "The day's loss could not be read: " in result.halt.reason
    assert why in result.halt.reason and stop_kinds(made) == []
    assert result.halt.cause == made.result_ref(PORTFOLIO_STAGE)


def reading(world: World) -> tuple:
    """The halt path's reading, on an order path's world."""
    where = (PAPER, RUN, gates.DECISION)
    return world.account().loss(where, world.strategies(), world.report, after="a halt")


def test_the_loss_reading_still_halts_on_a_valuation_of_another_session() -> None:
    world = World(valuation=gates.valuation(10**9, replayed_through=1, session=gates.TODAY))
    with pytest.raises(Unread, match="the valuation is of .*, the session before the decision's"):
        reading(world)
    assert world.every_kind().count("stop_fired") == 0


@pytest.mark.parametrize(
    "value",
    [Decimal(0), Decimal(-5), Decimal("0.0001")],
    ids=["zero", "below-zero", "a-step-above-zero"],
)
def test_the_loss_reading_fires_on_a_valuation_at_or_below_zero(value: Decimal) -> None:
    """`tighten` halts on a V at or below zero, and the halt path's reading, which never calls it,
    fires there as it does on a V a step above."""
    # Short 1,000 GLD sold at 1 and marked at 1,002 leaves the account worth -1,000.
    world = World(
        position=Decimal(-1000),
        snapshot=gates.snapshot({gates.GLD: 1002, gates.USO: 1}),
        valuation=gates.valuation(value, replayed_through=1),
        constraints=(gates.constraints(loss_stop=Decimal(1)),),
    )
    loss = (1000 + value).quantize(Decimal("0.0001"))
    with pytest.raises(Halt, match=f"the day's loss of {loss} is past its stop of 1"):
        reading(world)
    assert world.every_kind().count("stop_fired") == 1


def test_the_gate_reads_a_valuation_at_or_below_zero_that_its_check_halts_on() -> None:
    """`tighten` halts there, where the loss is largest, and the reading measures it."""
    for value in (0, -5):
        world = gates.World(book=gates.book(cash=-10)).given(valuation=gates.valuation(value))
        world = world.held_to(loss_stop=Decimal(1))
        with pytest.raises(Halt, match="not above zero"):
            world.check()
        read = world.loss()
        assert read.past and read.loss == value + 10 and read.bound == 1
        stop = world.constraints.loss_stop
        again = world.gate().loss_against(
            world.book, world.snapshot, stop, world.inputs.valuation, StopState.ABSENT, world.now
        )
        assert again == read


# 11 to 14. The halt's reason, its cause, and an outage.


def test_a_halt_joined_to_its_loss_reading_names_each_once() -> None:
    made = short_then()
    reason = "recover could not read the broker"
    made.stage_halted(made.at, RECOVER_STAGE, reason)
    result = made.send_stage()
    upstream = f"{made.result_key(RECOVER_STAGE)} holds a halt: {reason}"
    assert result.halt is not None
    assert result.halt.reason == (
        f"{upstream}. The day's loss could not be read, for that same reason. The account is held "
        f"at {loss_key(made)} until the owner alone clears it, as the hard caps do not set "
        "release_needs_blob to false"
    )
    assert stop_kinds(made) == []


@pytest.mark.parametrize("stop", [Decimal(10), Decimal(1)], ids=["inside", "past"])
def test_an_upstream_halt_keeps_its_cause_after_the_loss_is_read(stop: Decimal) -> None:
    made = short_then(stop)
    made.portfolio_halted(made.at, MISSING)
    result = made.send_stage()
    assert result.halt is not None and made.keeper.losses
    assert result.halt.cause == made.result_ref(PORTFOLIO_STAGE)
    assert (FIRED in result.halt.reason) is (stop == 1)


def test_an_upstream_outage_passes_through_with_no_reading() -> None:
    made = short_then()
    made.store.refuse(("get", made.result_key(PORTFOLIO_STAGE)))
    paged = len(made.alarms.sent)
    result = made.send_attempt()
    assert result.halt is not None and "did not answer" in result.halt.reason
    assert made.keeper.losses == [] and stop_kinds(made) == []
    assert FIRED not in " ".join(made.alarms.sent[paged:])


@pytest.mark.parametrize("path", ["a-halt", "a-claim", "a-claim-no-runner", "the-off-switch"])
def test_an_outage_during_the_reading_fires_only_on_a_claim_with_no_plan(path: str) -> None:
    """An outage fires nothing, but on the claim's halt of a decision with no plan.

    The call that claimed it may have read the loss past its stop and died, and the latch holds
    a firing whose writes fail, so there the stop fires with no reading, as before #247.
    """
    claimed = path.startswith("a-claim")
    made = short_then(Decimal(1000) if claimed else Decimal(1))
    valuation = made.key(VALUATION_OUTPUT)
    if path == "a-halt":
        made.portfolio_halted(made.at, MISSING)
        made.store.refuse(("get", valuation))
    elif claimed:
        # Execution@2 claimed it on the boot before this one. A process with a runner takes the
        # stage over, and one with none only halts, and either reads the loss the same way.
        made.claimed_by(BEFORE_BOOT)
        made.store.refuse(("get", valuation))
    else:
        made.store.refuse(("get", off_switch_key(ACCOUNT, CHAN)))
    paged = len(made.alarms.sent)
    result = made.send_attempt(made.sender(runner=None if path == "a-claim-no-runner" else ONE))
    assert result.halt is not None
    # A store that does not answer could not take a hold either, so the loss writes none.
    assert listed(made) == [] and "hold" not in made.kinds()
    sent = made.alarms.sent[paged:]
    if claimed:
        assert stop_kinds(made) == ["stop_fired", "stop_stored"]
        assert made.view().stop.standing.entry.reading is None
        assert "the loss stop fired with no reading" in result.halt.reason
        # The outage pages, and so does the firing.
        assert len(sent) == 2 and "did not answer" in sent[0]
        assert "the loss stop fired with no reading" in sent[1]
        causes = [a.cause for a in made.alarms.alarms[paged:]]
        assert causes == ["storage.outage", f"execution.loss-stop:{ACCOUNT}"]
        return
    assert stop_kinds(made) == []
    assert not any("loss stop fired" in s or FIRED in s for s in sent)
    if path == "a-halt":
        assert "The day's loss could not be read" in result.halt.reason
        # The outage alone pages, once.
        assert len(sent) == 1 and "did not answer" in sent[0]


@pytest.mark.parametrize(("stop", "fires"), [(Decimal(1), True), (Decimal(1000), False)])
def test_a_call_waiting_on_a_live_claim_reads_the_loss_once_and_fires_only_past_its_stop(
    tmp_path: Path, stop: Decimal, fires: bool
) -> None:
    """Execution@2 may be sending well, so a reading inside the stop leaves it be, for #570."""
    made = short_then(stop)
    sent = made.submits()
    made.claimed_by(EXECUTION_2)
    paged = len(made.alarms.sent)
    stops = stops_of(tmp_path)
    stage = made.sender(runner=ONE, stops=stops)
    polls = Polls(made.clock, step=lambda number: number == 3)
    with pytest.raises(Stopped):
        made.send_attempt(stage, polls)
    # One reading over three polls. Inside its stop it asks the gate at the decision's time and
    # again at the clock's, and past it the first answer fires.
    assert made.keeper.losses == [made.at] * (1 if fires else 2) and polls.polls == 3
    assert made.submits() == sent
    if fires:
        assert stop_kinds(made) == ["stop_fired", "stop_stored"]
        entry = made.view().stop.standing.entry
        assert (entry.reading.loss, entry.reading.bound) == (Decimal("3.0000"), Decimal("1.0000"))
        assert [s for s in made.alarms.sent[paged:] if FIRED in s]
        # The stop ended the wait, and a rerun in a new process finds the firing stored and
        # writes no second one, which is why the stop rule lets this wait end on a stop.
        made.account = made.fresh_account()
        again = made.sender(runner=ONE, stops=stops)
        with pytest.raises(Stopped):
            made.send_attempt(again, Polls(made.clock, step=lambda number: True))
        assert stop_kinds(made) == ["stop_fired", "stop_stored"]
    else:
        assert stop_kinds(made) == []
        assert not any("loss stop" in s for s in made.alarms.sent[paged:])


@pytest.mark.parametrize("fault", ["an-outage", "no-valuation"])
def test_a_call_waiting_on_a_live_claim_fires_nothing_on_a_loss_it_cannot_read(
    tmp_path: Path, fault: str
) -> None:
    """Unlike the claim's halt with no plan, since the runner is alive and holds the plan.

    It holds nothing either, since the runner that holds the plan reads the loss itself.
    """
    made = short_then(caps_top=SHADOW_TOP)
    made.claimed_by(EXECUTION_2)
    if fault == "an-outage":
        made.store.refuse(("get", made.key(VALUATION_OUTPUT)))
    else:
        made.store.drop(made.key(VALUATION_OUTPUT))
    paged = len(made.alarms.sent)
    stage = made.sender(runner=ONE, stops=stops_of(tmp_path))
    polls = Polls(made.clock, step=lambda number: number == 2)
    with pytest.raises(Stopped):
        made.send_attempt(stage, polls)
    made.store.before = lambda number, op, key: None
    assert stop_kinds(made) == []
    assert not any("loss stop fired" in s or FIRED in s for s in made.alarms.sent[paged:])
    assert listed(made) == [] and "hold" not in made.kinds()


@pytest.mark.parametrize(
    "refused",
    [(), ("journal/", loss_stop_key(ACCOUNT)), ("journal/", loss_stop_key(ACCOUNT), "wait")],
    ids=["stored", "unstored", "unstored-and-its-halt"],
)
def test_a_call_waiting_on_a_live_claim_stores_a_halt_naming_a_firing_s3_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], refused: tuple[str, ...]
) -> None:
    """Its wait ends with execution@2's result, so its own halt goes beside it, for #641.

    The supervisor's stop waits for each blob it names, so a process that dies
    holding the firing leaves the run stalled, not stopped cleanly.
    """
    made = short_then()
    made.claimed_by(EXECUTION_2)
    # One `Storage` for the process, as the execution worker builds its account and stages.
    storage = made.storage()
    made.account = made.fresh_account(storage=storage)
    stop = loss_stop_key(ACCOUNT)
    key = wait_halt_key(DEPLOYMENT, made.run, made.at)
    prefixes = [key if r == "wait" else r for r in refused]
    made.store.refuse(*(("create", r) for r in prefixes))
    refuse = made.store.before
    polls = Polls(made.clock, step=lambda number: number == 2)
    # Each call to the store, with how many reports the handler had made by then.
    calls: list[tuple[str, str, int]] = []

    def before(number: int, op: str, at: str) -> None:
        calls.append((op, at, polls.reports))
        refuse(number, op, at)

    made.store.before = before
    stage = made.sender(runner=ONE, stops=stops_of(tmp_path), storage=storage)
    with pytest.raises(Stopped):
        made.send_attempt(stage, polls)
    made.store.before = lambda number, op, key: None
    # The wait went on to its polls, and nothing stands as the decision's send result.
    assert polls.polls == 2 and made.keeper.losses == [made.at]
    assert result_key(DEPLOYMENT, made.run, made.at, SEND_STAGE) not in made.store.blobs
    # Its own halt, stored or held, is no case for a line.
    assert capsys.readouterr().err == ""
    if not refused:
        assert stop in made.store.blobs and key not in made.store.blobs
        return
    assert stop not in made.store.blobs and stop_kinds(made) == []
    (firing,) = [ref for ref in storage.unstored() if ref.key == stop]
    if "wait" in refused:
        # Held as the firing is, so it is retried and the process kept alive until it lands.
        assert key not in made.store.blobs
        assert key in [ref.key for ref in storage.unstored()]
        return
    assert key in made.store.blobs, "the waiting instance stored no halt"
    # The latch's create of the firing and the halt's each wait out the store's deadline
    # unreported, so a report on each side keeps the loop's heartbeat going.
    creates = [n for op, at, n in calls if op == "create" and at in (stop, key)]
    last_stop = max(n for op, at, n in calls if op == "create" and at == stop)
    first_key = min(n for op, at, n in calls if op == "create" and at == key)
    after_key = calls[max(i for i, (op, at, _) in enumerate(calls) if at == key) + 1][2]
    assert creates and last_stop < first_key < after_key
    halted = decode(made.store.blobs[key], DecisionResult)
    assert halted.header.decision_at == made.at and halted.header.stage == SEND_STAGE
    assert halted.halt is not None and FIRED in halted.halt.reason
    assert halted.halt.unstored == (firing,)


@pytest.mark.parametrize("case", ["unbuilt", "another"])
def test_a_waiting_instances_halt_whose_blobs_get_no_wait_writes_a_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    """A halt the store never held, and one another instance's halt stands for, each leave the
    firing with no wait at the run's stop, so a line says so where nothing else would."""
    made = short_then()
    made.claimed_by(EXECUTION_2)
    storage = made.storage()
    made.account = made.fresh_account(storage=storage)
    key = wait_halt_key(DEPLOYMENT, made.run, made.at)
    made.store.refuse(("create", "journal/"), ("create", loss_stop_key(ACCOUNT)))
    if case == "another":
        made.store.put(key, b"another instance's halt")
    else:
        real = send.encode

        def encode(value: object) -> bytes:
            if isinstance(value, DecisionResult):
                raise ValueError("a test")
            return real(value)

        monkeypatch.setattr(send, "encode", encode)
    stage = made.sender(runner=ONE, stops=stops_of(tmp_path), storage=storage)
    with pytest.raises(Stopped):
        made.send_attempt(stage, Polls(made.clock, step=lambda number: number == 2))
    made.store.before = lambda number, op, key: None
    said = capsys.readouterr().err
    if case == "another":
        assert made.store.blobs[key] == b"another instance's halt"
        assert said == (
            f"ithildin-execution: {key} holds an earlier halt with other bytes, which stands for "
            "this one, so the run's stop waits for what that halt names, not this one\n"
        )
    else:
        assert key not in made.store.blobs
        assert key not in [ref.key for ref in storage.unstored()]
        assert said == (
            f"ithildin-execution: {key} was neither stored nor held: ValueError, so the run's "
            "stop waits for no blob through this halt\n"
        )


# 15 and 16. A wrong send row builds no broker, and the loss is read all the same.


def test_a_wrong_send_row_with_a_position_held_still_reads_the_loss() -> None:
    made = short_then(Decimal(10))
    result = made.send_attempt(made.sender(brokers=Halt("the send row names another stage")))
    assert result.halt is not None and result.halt.reason == "the send row names another stage"
    assert made.keeper.losses and stop_kinds(made) == []
    assert claim_key(DEPLOYMENT, made.run, made.at) not in made.store.blobs


def test_a_wrong_send_row_with_a_loss_past_its_stop_fires_and_writes_no_claim() -> None:
    made = short_then()
    paged = len(made.alarms.sent)
    result = made.send_stage(made.sender(brokers=Halt("the send row names another stage")))
    latched(made, result, paged, "the send row names another stage")
    assert claim_key(DEPLOYMENT, made.run, made.at) not in made.store.blobs
    holds(made)


# 17 to 19. Settling first, the close, and one reading.


class _Killed(BaseException):
    """The process dies."""


def test_a_firing_journaled_without_its_blob_is_completed_before_the_reading() -> None:
    made = short_then()
    made.portfolio_halted(made.at, MISSING)

    def before(number: int, op: str, key: str) -> None:
        # The process dies once the firing is journaled, before its blob is stored.
        if op == "create" and key == loss_stop_key(ACCOUNT):
            raise _Killed

    made.store.before = before
    with pytest.raises(_Killed):
        made.send_attempt()
    made.store.before = lambda number, op, key: None
    assert stop_kinds(made) == ["stop_fired"] and loss_stop_key(ACCOUNT) not in made.store.blobs
    made.restart()
    made.keeper.losses.clear()
    # The stop is loosened, so no firing of this reading can complete the old one.
    made.constraints = replace(made.constraints, loss_stop=Decimal(1000))
    again = made.send_attempt()
    assert stop_kinds(made) == ["stop_fired", "stop_stored"]
    assert loss_stop_key(ACCOUNT) in made.store.blobs
    # The completed firing stands, which the reading after the claim's halt says.
    assert again.halt is not None and "loss stop stands" in again.halt.reason
    assert FIRED not in again.halt.reason and made.keeper.losses


def test_a_reading_at_the_decision_inside_the_stop_counts_as_read_past_the_close() -> None:
    made = short_then(Decimal(10))
    made.portfolio_halted(made.at, MISSING)
    made.clock.at = gates.TABLE.opened_by(made.at).close + timedelta(hours=1)
    result = made.send_stage()
    upstream = f"{made.result_key(PORTFOLIO_STAGE)} holds a halt: {MISSING}"
    assert result.halt is not None and result.halt.reason == upstream
    assert made.keeper.losses[0] == made.at and len(made.keeper.losses) == 2
    assert stop_kinds(made) == []


def test_step_5_and_the_halt_path_return_the_same_reading() -> None:
    for loss in (Decimal(40), Decimal(60)):
        world = World(
            valuation=gates.valuation(CASH + loss, replayed_through=1),
            constraints=(gates.constraints(loss_stop=Decimal(100)),),
        )
        step_5 = world.path().loss(PAPER, RUN, gates.DECISION, world.strategies())
        assert step_5 == reading(world) and step_5[0].loss == loss
        # The order's own check reads the same figure against the same stop.
        world.send()
        (entry,) = [e for e in world.entries() if isinstance(e, VerdictEntry)]
        assert entry.verdict.loss == step_5[0]


def test_a_reading_past_its_stop_is_the_same_on_both_paths() -> None:
    world = World(
        valuation=gates.valuation(CASH + Decimal(101), replayed_through=1),
        constraints=(gates.constraints(loss_stop=Decimal(100)),),
    )
    with pytest.raises(Halt) as halt:
        reading(world)
    with pytest.raises(Halt) as step_5:
        world.path().loss(PAPER, RUN, gates.DECISION, world.strategies())
    assert halt.value.reason.split(". entry")[0] == step_5.value.reason.split(". entry")[0]


# 20 and 21. Whose stop is read.


def test_a_strategy_that_holds_nothing_fires_on_the_accounts_loss_past_its_stop() -> None:
    made = short_then(
        Decimal(10),
        {**SHORT, TWO: {GLD: 0, USO: 0}},
        strategies=(strategy(), strategy(TWO)),
        others=(gates.constraints(strategy=TWO, loss_stop=Decimal(1)),),
    )
    made.stage_halted(made.at, RISK_STAGE, "the deployment runs 2 strategies")
    paged = len(made.alarms.sent)
    result = made.send_stage()
    upstream = f"{made.result_key(RISK_STAGE)} holds a halt: the deployment runs 2 strategies"
    latched(made, result, paged, upstream)
    made.others = (gates.constraints(strategy=TWO, loss_stop=Decimal(1000)),)
    holds(made)


@pytest.mark.parametrize("stop", [1, 10], ids=["past", "control"])
def test_a_risk_section_with_a_bad_field_the_loss_never_uses_still_reads_the_loss(stop) -> None:
    bad = risked(strategy(), Decimal(stop))
    sections = {**bad.sections, RISK_SECTION: {"loss_stop": stop, "max_net": -1}}
    made = short_then(strategies=(replace(bad, sections=sections),))
    made.stage_halted(made.at, RISK_STAGE, "max_net is -1, below zero")
    paged = len(made.alarms.sent)
    result = made.send_stage()
    upstream = f"{made.result_key(RISK_STAGE)} holds a halt: max_net is -1, below zero"
    if stop == 10:
        control(made, result, paged, upstream, RISK_STAGE)
        return
    latched(made, result, paged, upstream)
    # The section keeps its stop of 1 the next session too, so the firing stands either way.
    holds(made)


# What round 1 of the review asked for.


@pytest.mark.parametrize("where", ["step-5", "a-halt"])
def test_the_caps_own_loss_stop_binds_where_it_is_the_tighter(where: str) -> None:
    """The caps blob is the one place the owner's stop enters the reading, read alone."""
    made = short_then(Decimal(10))
    # The owner tightens the caps' own stop, which recover's copy of them does not hold yet.
    made.rewrite_caps(loss_stop=Decimal(1))
    if where == "a-halt":
        made.portfolio_halted(made.at, MISSING)
    paged = len(made.alarms.sent)
    result = made.send_stage()
    assert result.halt is not None and FIRED in result.halt.reason
    entry = made.view().stop.standing.entry
    assert (entry.reading.loss, entry.reading.bound) == (Decimal("3.0000"), Decimal("1.0000"))
    (page,) = made.alarms.sent[paged:]
    assert FIRED in page
    holds(made)


def losing_world(**changes) -> World:
    """An order path's world whose loss of 101 is past its stop of 100."""
    return World(
        valuation=gates.valuation(CASH + Decimal(101), replayed_through=1),
        constraints=(gates.constraints(loss_stop=Decimal(100)),),
        **changes,
    )


@pytest.mark.parametrize(
    ("section", "why"),
    [
        (None, r"has no \[risk\] section"),
        ({"max_net": 1}, "states no loss_stop"),
        ({"loss_stop": True}, "core refuses: the strategy's loss_stop is True"),
        ({"loss_stop": "1"}, "core refuses: the strategy's loss_stop is '1'"),
        ({"loss_stop": 0}, "core refuses: the strategy's loss_stop is 0, not above zero"),
        ({"loss_stop": -1}, "core refuses: the strategy's loss_stop is -1, not above zero"),
        ({"loss_stop": Decimal("NaN")}, "core refuses: the strategy's loss_stop"),
    ],
    ids=["no-section", "no-stop", "a-bool", "text", "zero", "negative", "nan"],
)
def test_a_stop_the_risk_section_holds_wrongly_reads_as_unread(section, why) -> None:
    """Such a decision cannot read its loss, so nothing fires here, and the send stage holds.

    `test_an_input_the_reading_refuses_holds_the_account` drives the hold through the stage.
    """
    world = losing_world()
    (made,) = world.strategies()
    sections = {k: v for k, v in made.sections.items() if k != RISK_SECTION}
    if section is not None:
        sections[RISK_SECTION] = section
    strategies = (replace(made, sections=sections),)
    where = (PAPER, RUN, gates.DECISION)
    with pytest.raises(Unread, match=why) as halt:
        world.account().loss(where, strategies, world.report, after="a halt")
    assert gates.CHAN in halt.value.reason
    assert world.every_kind().count("stop_fired") == 0 and world.alarms.sent == []


def test_a_stage_that_runs_no_strategy_cannot_read_its_loss() -> None:
    world = losing_world()
    where = (PAPER, RUN, gates.DECISION)
    with pytest.raises(Unread, match="runs no strategy"):
        world.account().loss(where, (), world.report, after="a halt")
    assert world.every_kind().count("stop_fired") == 0
    # This journal holds no `sending` entry, so even the claim's halt with no plan fires nothing.
    with pytest.raises(Unread, match="runs no strategy") as unread:
        world.account().loss(where, (), world.report, after="a claim", unread=True)
    assert unread.value.sent is False
    assert world.every_kind().count("stop_fired") == 0


def test_an_account_that_cannot_be_used_reads_no_loss_and_says_so() -> None:
    made = short_then()
    made.portfolio_halted(made.at, MISSING)
    broken = Account(
        store=made.store,  # type: ignore[arg-type]
        storage=made.storage(),
        account="a/b",
        writer="d" * 32,
        gate=made.keeper,  # type: ignore[arg-type]
        clock=made.clock,  # type: ignore[arg-type]
        alerts=made.alarms,
        retry=made.retry,
        pause=made.clock.wait,
        measured=False,
    )
    result = made.send_attempt(made.sender(account=broken, brokers=Halt("no broker")))
    assert result.halt is not None
    assert result.halt.reason == (
        "no broker. The day's loss could not be read: the account 'a/b' is no alias a journal "
        "is kept under"
    )
    assert stop_kinds(made) == [] and made.keeper.losses == []


@pytest.mark.parametrize("path", ["a-halt", "a-claim"])
def test_a_settle_that_halts_reads_as_unread_and_fires_nothing(path: str) -> None:
    """On the claim's halt with no plan too, where an input that cannot be read fires the stop."""
    made = short_then()
    if path == "a-halt":
        made.portfolio_halted(made.at, MISSING)
        upstream = f"{made.result_key(PORTFOLIO_STAGE)} holds a halt: {MISSING}"
    else:
        key = claim_key(DEPLOYMENT, made.run, made.at)
        # Execution@2 claimed it on the boot before this one.
        made.claimed_by(BEFORE_BOOT)
        upstream = (
            f"{key} holds another call's claim, whose runner is gone, "
            "so this one sends no new order"
        )
    calls: list[int] = []

    def refused(report) -> None:
        # The claim's own settle passes, and the reading's settle halts.
        calls.append(1)
        if path == "a-halt" or len(calls) > 1:
            raise Halt("the journal still does not take the answer of order X")

    made.account._shared.unstored.settle = refused  # type: ignore[method-assign]
    result = made.send_attempt(made.sender(runner=ONE))
    suffix = (
        ". The day's loss could not be read: the journal still does not take the answer of order X"
        f". The account is held at {loss_key(made)} until the owner alone clears it, as the hard "
        "caps do not set release_needs_blob to false"
    )
    assert result.halt is not None
    # Step 2 halts on the upstream result, or the claim halts, and the reading's own settle halts.
    if path == "a-halt":
        assert result.halt.reason == upstream + suffix
    else:
        # The claim's own settle was the first call, and the reading's the second.
        assert len(calls) == 2
        assert result.halt.reason.startswith(upstream) and result.halt.reason.endswith(suffix)
    assert "fired with no reading" not in result.halt.reason
    assert stop_kinds(made) == []


@pytest.mark.parametrize(
    ("rewrite", "why"),
    [
        (
            {"stress_move": gates.d("0.01"), "stress_low": gates.d("0.02")},
            "the hard caps' stress_move is 0.01",
        ),
        ({"stress_through": date(2026, 1, 2), "stress_max_age_days": 1}, "past the 1 allowed"),
        (None, "the caps blob holds no share_step"),
    ],
    ids=["stress-move-below-its-low", "stress-through-past-its-age", "no-share-step"],
)
def test_step_5_still_halts_on_caps_an_order_could_not_use(rewrite, why: str) -> None:
    """The loss reads inside its stop, and a decision that plans no order halts before its plan."""
    made = short_then(Decimal(1000))
    if rewrite is None:
        blob = caps_blob(made.caps, ACCOUNT).replace(b'"share_step"', b'"step"')
        made.store.put(caps_key(ACCOUNT), blob)
    else:
        made.rewrite_caps(**rewrite)
    result = made.send_stage()
    assert result.halt is not None and FIRED not in result.halt.reason
    assert why in result.halt.reason
    assert "decision" not in made.kinds(made.before) and stop_kinds(made) == []


def test_a_journal_that_does_not_answer_at_the_claim_fires_nothing() -> None:
    """The claim cannot tell whether a plan exists, so it halts as an outage, as before #247."""
    made = short_then()
    made.claimed_by(BEFORE_BOOT)
    made.store.refuse(("*", "journal/"))
    paged = len(made.alarms.sent)
    result = made.send_attempt(made.sender(runner=ONE))
    assert result.halt is not None and "the journal could not be read" in result.halt.reason
    assert "fired with no reading" not in result.halt.reason
    assert made.keeper.losses == []
    made.store.before = lambda number, op, key: None
    assert stop_kinds(made) == []
    (page,) = made.alarms.sent[paged:]
    assert "the journal could not be read" in page


# #264: a loss that cannot be read holds the account until a person clears it.

GONE = "recover could not read the broker"


def test_a_data_halt_whose_loss_cannot_be_read_holds_the_account() -> None:
    """Data halted, so there is no snapshot to read the loss from, and shadow holds as live does."""
    made = short_then(caps_top=SHADOW_TOP)
    made.stage_halted(made.at, DATA_STAGE, "GLD's bar is missing")
    paged = len(made.alarms.sent)
    result = made.send_stage()
    upstream = f"{made.result_key(DATA_STAGE)} holds a halt: GLD's bar is missing"
    assert result.halt is not None
    assert result.halt.reason.startswith(f"{upstream}. The day's loss could not be read, for that")
    held = "until the operator or the owner clears it, as the hard caps' holding_causes names"
    assert f"{held} loss_unread" in result.halt.reason
    firing = held_on_loss(made, result, paged)
    assert stop_kinds(made) == []
    refused_until_cleared(made, firing)


def test_a_halted_recover_does_as_the_owner_ruled() -> None:
    """Recover halted, so there is no valuation, and the halt repeats until the next session."""
    made = short_then(caps_top=SHADOW_TOP)
    made.stage_halted(made.at, RECOVER_STAGE, GONE)
    paged = len(made.alarms.sent)
    result = made.send_stage()
    upstream = f"{made.result_key(RECOVER_STAGE)} holds a halt: {GONE}"
    assert result.halt is not None
    assert result.halt.reason.startswith(
        f"{upstream}. The day's loss could not be read, for that same reason. The account is held"
    )
    # The halt keeps recover's cause, as a joined halt does.
    assert result.halt.cause == made.result_ref(RECOVER_STAGE)
    firing = held_on_loss(made, result, paged)
    refused_until_cleared(made, firing)


def no_loss_stop(made: SendWorld) -> None:
    made.store.put(
        caps_key(ACCOUNT), caps_blob(made.caps, ACCOUNT, SHADOW_TOP).replace(b'"loss_stop"', b'"x"')
    )


def a_wrong_risk_section(made: SendWorld) -> None:
    (one,) = made.strategies
    made.strategies = (replace(one, sections={**one.sections, RISK_SECTION: {"max_net": 1}}),)


@pytest.mark.parametrize(
    ("fault", "halted", "why"),
    [
        (no_loss_stop, True, "holds no loss_stop"),
        (a_wrong_risk_section, True, "states no loss_stop"),
        (no_loss_stop, False, "holds no loss_stop"),
        (a_wrong_risk_section, False, "states no loss_stop"),
    ],
    ids=["no-loss-stop", "a-wrong-risk-section", "step-5-no-loss-stop", "step-5-a-wrong-section"],
)
def test_an_input_the_reading_refuses_holds_the_account(fault, halted: bool, why: str) -> None:
    """On the halt path, and at step 5, whose own reading raises `Unread` outside its guard."""
    made = short_then(caps_top=SHADOW_TOP)
    if halted:
        made.portfolio_halted(made.at, MISSING)
    fault(made)
    paged = len(made.alarms.sent)
    result = made.send_stage()
    assert result.halt is not None and why in result.halt.reason
    assert "The day's loss could not be read" in result.halt.reason
    held_on_loss(made, result, paged)
    assert stop_kinds(made) == [] and "decision" not in made.kinds(made.before)
    if halted:
        assert result.halt.cause == made.result_ref(PORTFOLIO_STAGE)


def moved_the_book(made: SendWorld) -> None:
    """Another writer's plan, journaled after the book recover stored, before the sync's read."""
    view = made.view()
    made._record(
        DecisionEntry(
            deployment=DEPLOYMENT,
            run=made.run,
            decision_at=made.at - timedelta(minutes=1),
            targets=(),
            orders=(),
            off=(),
            inputs={},
            read=max(view.reads),
            synced=view.through.seq,
        )
    )


@pytest.mark.parametrize("fault", ["a-difference", "a-moved-entry"])
def test_a_sync_halt_does_as_the_owner_ruled(fault: str) -> None:
    """A loss read inside its stop on a book the sync found may not be the broker's proves nothing.

    A difference holds under `book_differs`, whose reason never says the loss could not be read,
    so the loss writes its own hold beside it.
    """
    made = short_then(Decimal(1000), caps_top=SHADOW_TOP)
    if fault == "a-difference":
        # Someone covers the short by hand, at the send's first read of the broker.
        made.faults = Faults(events={made.log.calls + 1: EditPosition(GLD, Decimal(3))})
    else:
        moved_the_book(made)
    paged = len(made.alarms.sent)
    result = made.send_attempt()
    assert result.halt is not None and made.keeper.losses, "the loss was not read"
    said = "The day's loss could not be read, since the book it is measured on may differ"
    assert said in result.halt.reason
    held_on_loss(made, result, paged)
    differs = account_halt_key(ACCOUNT, "execution", "book_differs", made.at, 1)
    expected = [differs, loss_key(made)] if fault == "a-difference" else [loss_key(made)]
    assert listed(made) == sorted(expected)
    assert stop_kinds(made) == [] and len(made.submits()) == 1


class _ShortFills:
    """A broker of the account whose fills come back short, and every other call the simulator's."""

    def __init__(self, inner: object, at) -> None:
        self._inner = inner
        self._at = at

    def __getattr__(self, name: str) -> object:
        if name == "fills":
            return lambda since: FillsRead((), (ReceivedPage(b"[]", self._at),), False)
        return getattr(self._inner, name)


@pytest.mark.parametrize("fault", ["a-broker-that-does-not-answer", "a-short-read"])
def test_a_sync_halt_that_compared_nothing_holds_nothing_for_the_loss(fault: str) -> None:
    """A read of the broker that failed or came back short compares nothing, so a loss inside its
    stop holds nothing, as entry 5 of 2026-12-15 rules."""
    made = short_then(Decimal(1000), caps_top=SHADOW_TOP)
    if fault == "a-broker-that-does-not-answer":
        stage = made.sender(brokers=lambda at: _Down())  # type: ignore[arg-type,return-value]
        said = "the broker's positions failed with ConnectionError"
    else:
        stage = made.sender(brokers=lambda at: _ShortFills(made.broker(), made.at))  # type: ignore[arg-type,return-value]
        said = "did not come whole"
    result = made.send_attempt(stage)
    assert result.halt is not None and made.keeper.losses, "the loss was not read"
    assert said in result.halt.reason
    assert "could not be read" not in result.halt.reason
    assert listed(made) == [] and stop_kinds(made) == []


class _Book:
    def __init__(self, doubt: tuple[str, ...]) -> None:
        self.in_doubt = doubt


class _Stop:
    entries: frozenset[int] = frozenset()


class _View:
    """What `_synced` reads of a view, with one order in doubt or none."""

    def __init__(self, doubt: tuple[str, ...], sent: bool) -> None:
        self.stop, self.persons, self.suite_ends, self.breaker_releases = _Stop(), {}, {}, {}
        self.sample_ends: dict[int, object] = {}
        self.reads: dict[int, object] = {}
        self.account_book = _Book(doubt)
        self.sent_at = gates.DECISION if sent else None


@pytest.mark.parametrize("sent", [True, False])
@pytest.mark.parametrize(
    ("doubt", "recovered", "seq", "why"),
    [
        (("GLD",), 1, 2, "an order is in doubt in GLD"),
        ((), 1, 3, "entries 2 came after the book recover stored"),
    ],
    ids=["an-order-in-doubt", "a-moved-entry"],
)
def test_the_syncs_halts_that_prove_nothing_of_the_loss_are_marked(
    doubt, recovered: int, seq: int, why: str, sent: bool
) -> None:
    """The send stage holds on a reading inside its stop after these alone, naming `sent`."""
    view = _View(doubt, sent)
    with pytest.raises(send._Unproven, match=why) as halted:
        send._synced(view, recovered, seq, None, None)  # type: ignore[arg-type]
    assert halted.value.sent is sent


def test_a_sample_s_entries_never_let_another_writer_s_through() -> None:
    """An opening at 2 and an end at 3 pass, and the entry at 4 halts and is the one named."""
    view = _View((), False)
    view.persons, view.sample_ends = {2: object()}, {3: object()}
    with pytest.raises(send._Unproven, match="entries 4 came after the book recover stored"):
        send._synced(view, 1, 5, None, None)  # type: ignore[arg-type]


def test_an_account_that_never_sent_an_order_holds_nothing() -> None:
    """No `sending` entry, so no order of the platform's can have lost: nothing holds or fires.

    A reading that halts before it reads the journal, such as a settle that halts, still holds.
    """
    made = SendWorld(CLOSES, caps_top=SHADOW_TOP)
    made.ready(close_of(DAYS[0]), SHORT)
    assert made.view().sent_at is None
    made.stage_halted(made.at, RECOVER_STAGE, GONE)
    result = made.send_attempt()
    assert result.halt is not None and "The day's loss could not be read" in result.halt.reason
    assert "The account is held" not in result.halt.reason
    assert listed(made) == [] and "hold" not in made.kinds()
    # The claim's halt of a decision the journal holds no plan of fires nothing either.
    made.claimed_by(BEFORE_BOOT)
    result = made.send_attempt(made.sender(runner=ONE))
    assert result.halt is not None and "holds another call's claim" in result.halt.reason
    assert "fired with no reading" not in result.halt.reason
    assert stop_kinds(made) == [] and listed(made) == []
    # A settle that halts reads no journal, so it cannot tell, and holds.
    made.store.drop(claim_key(DEPLOYMENT, made.run, made.at))

    def refused(report) -> None:
        raise Halt("the journal still does not take the answer of order X")

    made.account._shared.unstored.settle = refused  # type: ignore[method-assign]
    result = made.send_attempt()
    assert result.halt is not None and f"held at {loss_key(made)}" in result.halt.reason


def test_the_first_attempt_and_a_rerun_after_a_death_both_hold_the_account() -> None:
    """A rerun writes the same key, so one hold stands, and it still fires the stop unread."""
    made = short_then(Decimal(1000), caps_top=SHADOW_TOP)
    made.stage_halted(made.at, RECOVER_STAGE, GONE)
    paged = len(made.alarms.sent)
    # Execution@1 halts and dies before its result is stored.
    first = made.send_attempt(made.sender(runner=ONE))
    firing = held_on_loss(made, first, paged)
    assert stop_kinds(made) == []
    made.restart()
    again = made.send_attempt(made.sender(writer="f" * 32, runner=RESTARTED))
    assert again.halt is not None
    # The journal holds no plan, so the call that died may have read the loss past its stop.
    assert "the loss stop fired with no reading" in again.halt.reason
    assert f"The account is held at {loss_key(made)}" in again.halt.reason
    assert stop_kinds(made) == ["stop_fired", "stop_stored"]
    assert listed(made) == [loss_key(made)]
    assert list(made.view().holds) == [firing]


@pytest.mark.parametrize("fault", ["step-5", "a-difference"])
def test_an_account_that_never_sent_an_order_holds_nothing_at_step_5_or_on_a_sync(
    fault: str,
) -> None:
    """Step 5's own reading, and a sync that finds the book differs, hold no loss either.

    A difference still holds under `book_differs`, which is the sync's own cause.
    """
    made = SendWorld(CLOSES, caps_top=SHADOW_TOP)
    made.ready(close_of(DAYS[0]), SHORT)
    assert made.view().sent_at is None
    if fault == "step-5":
        no_loss_stop(made)
    else:
        made.faults = Faults(events={made.log.calls + 1: EditPosition(GLD, Decimal(3))})
    result = made.send_attempt()
    assert result.halt is not None
    assert not any(LOSS_UNREAD in key for key in listed(made))
    assert f"held at {loss_key(made)}" not in result.halt.reason
    if fault == "step-5":
        assert "holds no loss_stop" in result.halt.reason
        assert listed(made) == []
    else:
        differs = account_halt_key(ACCOUNT, "execution", "book_differs", made.at, 1)
        assert listed(made) == [differs]
    assert made.submits() == []


def test_a_claim_whose_journal_does_not_answer_inside_the_reading_still_fires() -> None:
    """The reading cannot tell whether an order was sent, so the claim's firing stands.

    The journal answered the settle's read and then did not answer the reading's, which is an
    outage: the stop fires with no reading. That an outage's firing holds nothing is the send
    stage's to decide, which `test_an_outage_during_the_reading_fires_only_on_a_claim_with_no_plan`
    pins.
    """
    made = short_then(caps_top=SHADOW_TOP)
    where = (DEPLOYMENT, made.run, made.at)

    journal = made.account._shared.journal
    view, calls = journal.view, []

    def down():
        # The settle reads the journal first, and the reading's own read does not answer.
        calls.append(1)
        if len(calls) > 1:
            raise StoreUnavailable("journal", "no answer")
        return view()

    journal.view = down  # type: ignore[method-assign]
    with pytest.raises(UnreadFired) as fired:
        made.account.loss(where, made.strategies, lambda: None, after="a claim", unread=True)
    assert fired.value.outage is True
    assert "the loss stop fired with no reading" in fired.value.reason
    # The latch keeps the firing the store did not take, and the next settle stores it.
    journal.view = view  # type: ignore[method-assign]
    made.account._shared.settle(lambda: None)
    assert stop_kinds(made) == ["stop_fired", "stop_stored"]
