"""The close the send stage plans and sends after a broker's own trade (#152).

Each world is the real send stage after the real recover. The strategy holds a pair the platform
bought, and the broker's own trade is one share bought and sold back at one price, so the
simulated broker, which never saw it, still agrees with the journal's book. Every figure is made
up.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from ithildinruntime.core import (
    DecisionResult,
    Halt,
    Limit,
    OrderState,
    StrategyEnd,
    encode,
    kill_switch_key,
    loss_stop_key,
    off_switch_key,
    order_id,
    sha256_of,
    strategy_halts_prefix,
)
from ithildinruntime.core.broker_step import CLOSE_RULE
from ithildinruntime.execution.brokers.faults import Faults, Late
from ithildinruntime.execution.retrying import TRIES
from ithildinruntime.journal import (
    CloseEntry,
    Journal,
    StrategyOffEntry,
    StrategyOnEntry,
    VerdictEntry,
    open_closes,
    record_of,
)
from tests.support import gates
from tests.support.journals import BY, add, bring_in, fill, read, switch_off
from tests.support.recover_world import Waits
from tests.support.send_world import CHAN, ONE, RESTARTED, SendWorld, lapsing, strategy
from tests.support.sim_world import ACCOUNT, FULL, GLD, USO, after, close_of
from tests.support.watched_broker import watch_cancels, watch_submits
from tests.test_close import closed

DAYS = [FULL, after(FULL), after(FULL, 2), after(FULL, 3)]
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(DAYS)}, USO: dict.fromkeys(DAYS, 20)}
OTHER = "other"
HELD = {GLD: 3, USO: -5}
# Another strategy's name sorts after Chan's, so its order is the second of a plan of both.
BOTH = {
    "strategies": (strategy(), strategy(OTHER)),
    "others": (gates.constraints(strategy=OTHER),),
}
PLANNED, OPEN = "execution.close-planned", "execution.close-leg-open"


class Killed(BaseException):
    """The process ends here."""


def trade(made: SendWorld, name: str = CHAN) -> int:
    """The broker's own trade, confirmed by the owner, with the strategy switched off."""
    made.store.quiet = True
    writer = Journal(made.store, ACCOUNT, "c" * 32)
    writer.view()
    at = made.clock.at
    seen = add(writer, read(at), at)
    legs = [fill(f"x::{seen}-{n}", f"x-{seen}-{n}", qty, 1) for n, qty in enumerate((1, -1))]
    given = {"account": ACCOUNT, "at": at, "read": seen, "switch": True}
    found = bring_in(writer, *legs, strategy=name, **given)
    made.store.quiet = False
    return found


def world(
    held: dict = HELD, targets: dict | None = None, at: datetime | None = None, **changes
) -> SendWorld:
    """A strategy that holds `held` as a broker's trade stops it, ready at the next session."""
    made = SendWorld(CLOSES, **changes)
    made.ready(close_of(FULL), {CHAN: held, **(targets or {})})
    assert made.send_stage().halt is None
    trade(made)
    # The target still asks for the whole pair, as a strategy that is off still forecasts.
    made.ready(at or close_of(DAYS[1]), {CHAN: held, **(targets or {})})
    made.alarms.alarms.clear()
    return made


def ids(made: SendWorld, count: int = 2, name: str = CHAN) -> tuple[str, ...]:
    return tuple(order_id(name, made.at, n) for n in range(1, count + 1))


def closes(made: SendWorld) -> list[CloseEntry]:
    return list(made.view().closes.values())


def pages(made: SendWorld, cause: str) -> list[str]:
    return [a.reason for a in made.alarms.alarms if a.cause.startswith(f"{cause}:")]


def holds(made: SendWorld, name: str = CHAN) -> dict:
    book = made.view().book.positions_by_strategy.get(name, {})
    return {instrument: qty for instrument, qty in book.items() if qty}


def reason_of(result: DecisionResult) -> str:
    assert result.halt is not None
    return result.halt.reason


# The close goes out


def test_the_next_decision_closes_what_the_strategy_holds_and_the_one_after_finds_it_flat() -> None:
    made = world()
    result = made.send_stage()
    larger, smaller = ids(made)
    (entry,) = closes(made)
    assert [(o.client_order_id, o.instrument, o.qty) for o in entry.orders] == [
        (larger, GLD, -3),
        (smaller, USO, 5),
    ]
    # The entry comes before any order of it, and the decision's own plan after the last.
    assert made.kinds(made.before) == [
        "read",
        "fill",
        "fill",
        "read",
        "close",
        *["intent", "verdict", "sending", "ack"] * 2,
        "decision",
    ]
    outcome = made.outcome(result)
    assert [(o.client_order_id, o.state) for o in outcome.orders] == [
        (larger, OrderState.ACKNOWLEDGED),
        (smaller, OrderState.ACKNOWLEDGED),
    ]
    assert [s.end for s in outcome.strategies] == [StrategyEnd.OFF]
    assert len(pages(made, PLANNED)) == 1 and pages(made, OPEN) == []
    assert made.rebuilt() == 4
    made.ready(close_of(DAYS[2]), {CHAN: HELD})
    assert made.send_stage().halt is None
    assert holds(made) == {} and len(closes(made)) == 1
    assert len(pages(made, PLANNED)) == 1
    made.agree()


def test_the_page_names_the_strategy_and_the_step_and_no_quantity_or_order() -> None:
    made = world()
    made.send_stage()
    (page,) = [a for a in made.alarms.alarms if a.cause.startswith(PLANNED)]
    assert CHAN in page.reason and "ithildin strategy on` ends the close" in page.reason
    assert "close nothing by hand" in page.step and "Leave the strategy off" in page.step
    for name in ids(made):
        assert name not in page.reason


def test_a_lone_leg_is_closed_alone() -> None:
    made = world({GLD: 3, USO: 0})
    assert made.send_stage().halt is None
    (entry,) = closes(made)
    assert [(o.instrument, o.qty) for o in entry.orders] == [(GLD, -3)]


def test_a_strategy_that_holds_nothing_gets_no_close_and_no_page() -> None:
    made = world({GLD: 0, USO: 0})
    assert made.send_stage().halt is None
    assert closes(made) == [] and pages(made, PLANNED) == []


# What a fired stop halts


def test_a_fired_loss_stop_halts_the_decision_only_once_the_close_has_gone() -> None:
    """The broker's trade, the stop, the close, and a decision with no order of its own."""
    made = world({GLD: -3, USO: 0}, {OTHER: {GLD: 0, USO: 0}}, **BOTH)
    made.constraints = gates.constraints(loss_stop=Decimal(1))
    # The other strategy asks for an order, which the stop keeps out.
    made.ready(made.at, {CHAN: {GLD: -3, USO: 0}, OTHER: {GLD: 0, USO: 1}}, recover=False)
    result = made.send_stage()
    assert "past its stop of 1" in reason_of(result)
    kinds = made.kinds(made.before)
    assert "decision" not in kinds
    # The firing is journaled and stored before the close, and the close before its order.
    assert kinds[kinds.index("stop_fired") :] == [
        "stop_fired",
        "stop_stored",
        "close",
        "intent",
        "verdict",
        "sending",
        "ack",
    ]
    assert made.states()[ids(made)[0]] == "Acknowledged"
    assert made.submits()[1:] == [ids(made)[0]]


def test_a_stop_that_already_stands_lets_a_later_close_out_too() -> None:
    made = world({GLD: -3, USO: 0})
    made.constraints = gates.constraints(loss_stop=Decimal(1))
    made.ready(made.at, {CHAN: {GLD: -3, USO: 0}}, recover=False)
    made.keeper.planted[ids(made)[0]] = ["refuse"]
    assert "past its stop" in reason_of(made.send_stage())
    assert len(made.submits()) == 1
    # A looser stop lets nothing out while the firing stands.
    made.constraints = gates.constraints(loss_stop=Decimal(1000))
    made.ready(close_of(DAYS[2]), {CHAN: {GLD: -3, USO: 0}})
    assert "loss stop stands" in reason_of(made.send_stage())
    assert made.states()[ids(made)[0]] == "Acknowledged" and len(closes(made)) == 2
    made.ready(close_of(DAYS[3]), {CHAN: {GLD: -3, USO: 0}})
    assert "loss stop stands" in reason_of(made.send_stage())
    assert holds(made) == {} and len(closes(made)) == 2


@pytest.mark.parametrize("held", ["the stop cannot be read", "the firing is not stored"])
def test_a_stop_that_is_not_wholly_known_sends_no_close(held: str) -> None:
    made = world({GLD: -3, USO: 0})
    if held == "the stop cannot be read":
        made.store.refuse(("get", loss_stop_key(ACCOUNT)))
    else:
        made.constraints = gates.constraints(loss_stop=Decimal(1))
        made.ready(made.at, {CHAN: {GLD: -3, USO: 0}}, recover=False)
        made.store.refuse(("create", loss_stop_key(ACCOUNT)))
    assert "loss stop" in reason_of(made.send_stage()).lower()
    assert closes(made) == [] and len(made.submits()) == 1


def test_a_loss_that_cannot_be_read_sends_no_close(monkeypatch) -> None:
    made = world()

    def unread(*args, **kwargs):
        raise Halt("the valuation holds no mark")

    monkeypatch.setattr(made.keeper, "loss_against", unread)
    assert "loss could not be read" in reason_of(made.send_stage())
    assert closes(made) == [] and len(made.submits()) == 2


# Each leg on its own


@pytest.mark.parametrize("place", [0, 1])
def test_a_refused_leg_stops_neither_its_partner_nor_another_strategy(
    place: int, monkeypatch
) -> None:
    cancels = watch_cancels(monkeypatch)
    made = world(targets={OTHER: {GLD: 0, USO: 0}}, **BOTH)
    made.ready(made.at, {CHAN: HELD, OTHER: {GLD: 0, USO: 1}}, recover=False)
    mine = ids(made)
    made.keeper.planted[mine[place]] = ["refuse"]
    outcome = made.outcome(made.send_stage())
    states = made.states()
    assert states[mine[place]] == "Refused" and states[mine[1 - place]] == "Acknowledged"
    assert states[ids(made, 1, OTHER)[0]] == "Acknowledged"
    assert {s.strategy: s.end for s in outcome.strategies} == {
        CHAN: StrategyEnd.OFF,
        OTHER: StrategyEnd.SENT,
    }
    assert cancels == []
    (page,) = pages(made, OPEN)
    leg = (GLD, USO)[place]
    assert f"the gate refuses its {leg} leg on {Limit.MAX_ORDER_QTY}" in page
    assert mine[place] not in page


def test_two_strategies_close_at_one_decision_each_under_its_own_entry() -> None:
    made = SendWorld(CLOSES, **BOTH)
    targets = {CHAN: HELD, OTHER: {GLD: 2, USO: 0}}
    made.ready(close_of(FULL), targets)
    assert made.send_stage().halt is None
    trades = {name: trade(made, name) for name in (CHAN, OTHER)}
    made.ready(close_of(DAYS[1]), targets)
    # The first strategy's refused leg withholds nothing of the second's.
    made.keeper.planted[ids(made)[0]] = ["refuse"]
    outcome = made.outcome(made.send_stage())
    assert {e.strategy: (e.fill, len(e.orders)) for e in closes(made)} == {
        CHAN: (trades[CHAN], 2),
        OTHER: (trades[OTHER], 1),
    }
    assert made.states()[ids(made, 1, OTHER)[0]] == "Acknowledged"
    assert len(outcome.orders) == 3 and len(pages(made, PLANNED)) == 2
    assert [s.end for s in outcome.strategies] == [StrategyEnd.OFF] * 2


def test_a_leg_left_open_is_planned_again_and_pages_once_a_session_for_its_cause() -> None:
    made = world(at=close_of(DAYS[1]) - timedelta(minutes=60))
    stage = made.sender()
    # Before the close each instrument is marked at one quote, so USO's five are the larger leg.
    for minutes, place in ((60, 1), (30, 0)):
        if minutes == 30:
            made.ready(close_of(DAYS[1]) - timedelta(minutes=30), {CHAN: HELD})
        made.keeper.planted[ids(made)[place]] = ["refuse"]
        assert made.send_stage(stage).halt is None
        assert len(pages(made, OPEN)) == 1
    # The other leg still works, so the later decision plans the refused one alone.
    first, second = closes(made)
    assert [o.instrument for o in first.orders] == [USO, GLD]
    assert [o.instrument for o in second.orders] == [GLD] and second.fill == first.fill
    made.ready(close_of(DAYS[2]), {CHAN: HELD})
    made.keeper.planted[ids(made)[0]] = ["refuse"]
    assert made.send_stage().halt is None
    assert len(pages(made, OPEN)) == 2 and len(pages(made, PLANNED)) == 1
    assert holds(made) == {GLD: 3}


def test_a_leg_a_strategy_halt_holds_pages_and_is_planned_once_it_ends() -> None:
    made = world()
    key = f"{strategy_halts_prefix(ACCOUNT, CHAN)}a-check.json"
    body = encode({"why": "a check"})
    made.store.create(key, body, sha256_of(body))
    assert made.send_stage().halt is None
    assert closes(made) == [] and len(made.submits()) == 2
    (page,) = pages(made, OPEN)
    assert "strategy halt" in page


@pytest.mark.parametrize("ends", ["a later switch-off", "a switch-on"])
def test_a_close_a_person_ended_sends_nothing_and_pages_nothing(ends: str) -> None:
    made = world()
    if ends == "a later switch-off":
        switch_off(made.store, CHAN, ACCOUNT, "stopped for good")
    else:
        off = made.store.head(off_switch_key(ACCOUNT, CHAN))
        entry = StrategyOnEntry(CHAN, off.etag, off.stored_at, "back on", BY)
        writer = Journal(made.store, ACCOUNT, "c" * 32)
        writer.record(writer.view(), entry, made.clock.now())
        made.store.drop(off_switch_key(ACCOUNT, CHAN))
    result = made.send_stage()
    assert result.halt is None, reason_of(result)
    assert closes(made) == [] and len(made.submits()) == 2
    assert pages(made, OPEN) == [] and pages(made, PLANNED) == []


def test_a_switch_off_between_two_legs_ends_the_close_and_leaves_the_first_to_fill(
    monkeypatch,
) -> None:
    cancels = watch_cancels(monkeypatch)
    made = world()
    first, second = ids(made)

    def later(intent) -> None:
        if intent.client_order_id == first:
            switch_off(made.store, CHAN, ACCOUNT, "stopped for good")

    watch_submits(monkeypatch, before=later)
    assert made.send_stage().halt is None
    assert made.states()[first] == "Acknowledged" and made.states()[second] == "Abandoned"
    assert cancels == [] and pages(made, OPEN) == []


def test_a_kill_switch_between_two_legs_holds_the_second_and_pages() -> None:
    made = world()
    first, second = ids(made)
    written = []

    def pull(number: int, op: str, key: str) -> None:
        if op == "create" and not written and b'"ack"' in made.store.blobs.get(key, b""):
            written.append(key)
            made.store.put(kill_switch_key(ACCOUNT), encode({"pulls": {}}))

    made.store.after = pull
    made.send_stage()
    assert written and made.states()[first] == "Acknowledged"
    assert made.states()[second] == "Abandoned"
    (page,) = pages(made, OPEN)
    assert "kill switch" in page and second not in page


# An order in doubt, a rerun and a kill


def test_a_leg_left_in_doubt_halts_the_stage_and_no_page_asks_for_a_cancel(monkeypatch) -> None:
    cancels = watch_cancels(monkeypatch)
    at = close_of(DAYS[1]) - timedelta(minutes=20)
    first, second = order_id(CHAN, at, 1), order_id(CHAN, at, 2)
    made = SendWorld(CLOSES, faults=Faults(orders={first: Late(TRIES + 1)}))
    made.ready(close_of(FULL), {CHAN: HELD})
    assert made.send_stage().halt is None
    trade(made)
    made.ready(at, {CHAN: HELD})
    made.alarms.alarms.clear()
    result = made.send_stage()
    assert first in reason_of(result)
    assert made.states()[first] == "InDoubt" and made.states()[second] == "Abandoned"
    assert "decision" not in made.kinds(made.before) and cancels == []
    (page,) = pages(made, "execution.in-doubt")
    assert CLOSE_RULE in page and "cancel it" not in page
    assert pages(made, "execution.legs-stand") == []


def test_a_stop_asked_while_a_leg_is_looked_up_sends_no_later_leg(monkeypatch) -> None:
    cancels = watch_cancels(monkeypatch)
    at = close_of(DAYS[1]) - timedelta(minutes=20)
    first, second = order_id(CHAN, at, 1), order_id(CHAN, at, 2)
    made = SendWorld(CLOSES, faults=Faults(orders={first: Late(2)}))
    made.ready(close_of(FULL), {CHAN: HELD})
    assert made.send_stage().halt is None
    trade(made)
    made.ready(at, {CHAN: HELD})

    class Stopped(Waits):
        def stopping(self) -> bool:
            return first in made.states()

    result = made.send_stage(report=Stopped())
    assert "asked to stop" in reason_of(result)
    assert made.states()[second] == "Abandoned" and cancels == []
    assert "decision" not in made.kinds(made.before)


def test_a_leg_whose_answer_comes_late_is_found_and_the_next_leg_goes() -> None:
    at = close_of(DAYS[1]) - timedelta(minutes=20)
    first, second = order_id(CHAN, at, 1), order_id(CHAN, at, 2)
    made = SendWorld(CLOSES, faults=Faults(orders={first: Late(2)}))
    made.ready(close_of(FULL), {CHAN: HELD})
    assert made.send_stage().halt is None
    trade(made)
    made.ready(at, {CHAN: HELD})
    result = made.send_stage()
    assert result.halt is None, reason_of(result)
    assert made.states()[first] == made.states()[second] == "Acknowledged"
    assert len(made.submits()) == 4 and pages(made, OPEN) == []


def _killed_at(made: SendWorld, when: str, kind: bytes) -> None:
    """End the process just before or just after the first journal entry of `kind` is written."""

    real = type(made.store).create

    def create(key: str, data: bytes, sha256: str) -> str:
        ours = "/journal/" in f"/{key}" and kind in data
        if ours and when == "before":
            raise Killed
        found = real(made.store, key, data, sha256)
        if ours:
            raise Killed
        return found

    made.store.create = create
    with pytest.raises(Killed):
        made.send_attempt(made.sender(runner=ONE))
    del made.store.create


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_kill_beside_the_close_entry_still_pages_and_the_next_decision_closes(when: str) -> None:
    made = world()
    _killed_at(made, when, b'"kind":"close"')
    assert len(closes(made)) == (when == "after") and len(made.submits()) == 2
    # The page went before the entry, so no close is journaled that nobody was told of.
    assert len(pages(made, PLANNED)) == 1
    made.restart()
    again = made.send_attempt(made.sender(writer="f" * 32, runner=RESTARTED), lapsing(made))
    assert "claim" in reason_of(again) and len(made.submits()) == 2
    made.ready(close_of(DAYS[2]), {CHAN: HELD})
    assert made.send_stage().halt is None
    assert len(made.submits()) == 4
    assert len(pages(made, PLANNED)) == (1 if when == "after" else 2)


def test_a_decision_that_holds_its_close_already_sends_nothing_new() -> None:
    made = world()
    made.send_stage()
    before = made.submits()
    run = made.run
    for key in [k for k in made.store.blobs if f"/{run}/" in k and "/execution/send/" in k]:
        if key.endswith(("claim.json", "result.json", "outcome.json")):
            made.store.drop(key)
    made.restart()
    made.send_attempt()
    assert made.submits() == before and len(closes(made)) == 1


# What is left after the close


def test_the_read_after_the_close_names_a_strategy_that_still_holds_something() -> None:
    made = world()
    day = DAYS[1]
    assert [name for name, _ in open_closes(made.view(), day)] == [CHAN]
    (found,) = open_closes(made.view(), day)
    assert "no decision of the session planned one" in found[1]
    made.keeper.planted[ids(made)[0]] = ["refuse"]
    made.send_stage()
    made.ready(close_of(DAYS[2]), {CHAN: HELD})
    ((name, reason),) = open_closes(made.view(), day)
    assert name == CHAN and "GLD Refused, USO Filled" in reason and "holds GLD after" in reason
    assert made.send_stage().halt is None
    made.ready(close_of(DAYS[3]), {CHAN: HELD})
    assert open_closes(made.view(), DAYS[2]) == []


def test_a_strategy_whose_close_a_person_ended_is_not_named_after_the_close() -> None:
    made = world()
    version = switch_off(made.store, CHAN, ACCOUNT, "stopped for good")
    writer = Journal(made.store, ACCOUNT, "c" * 32)
    entry = StrategyOffEntry(CHAN, *version, "stopped for good", BY)
    writer.record(writer.view(), entry, made.clock.now())
    assert open_closes(made.view(), DAYS[1]) == []


def test_each_verdict_of_a_close_names_its_entry() -> None:
    made = world()
    made.send_stage()
    (seq,) = made.view().closes
    reader = Journal(made.store, ACCOUNT)
    named = [
        r.close_entry
        for r in map(record_of, reader.read())
        if isinstance(r, VerdictEntry) and r.client_order_id in ids(made)
    ]
    assert named == [seq, seq]


def test_the_read_after_the_close_pages_each_strategy_that_still_holds_something() -> None:
    made = world()
    made.keeper.planted[ids(made)[0]] = ["refuse"]
    made.send_stage()
    made.alarms.alarms.clear()
    result = closed(made)
    assert result.halt is None, reason_of(result)
    (page,) = pages(made, f"{OPEN}:{CHAN}")
    assert "still holds" in page and "GLD Refused" in page
    for name in ids(made):
        assert name not in page
