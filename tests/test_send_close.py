"""The close the send stage plans and sends after a broker's own trade (#152).

Each world is the real send stage after the real recover. The strategy holds a pair the platform
bought, and the broker's own trade is one share bought and sold back at one price, so the
simulated broker, which never saw it, still agrees with the journal's book. Every figure is made
up.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from ithildinruntime.core import (
    Ack,
    BrokerState,
    DecisionResult,
    Halt,
    Limit,
    MatchRecord,
    OrderIntent,
    OrderState,
    OrderType,
    StoreError,
    StoreUnavailable,
    StrategyEnd,
    TimeInForce,
    account_halts_prefix,
    encode,
    kill_switch_key,
    loss_stop_key,
    off_switch_key,
    order_id,
    release_key,
    sha256_of,
    strategy_halt_key,
    strategy_halts_prefix,
)
from ithildinruntime.core.broker_step import CLOSE_RULE
from ithildinruntime.execution import send as send_module
from ithildinruntime.execution.brokers.faults import Faults, Late, OrderFault
from ithildinruntime.execution.brokers.simulated import SimulatedBroker
from ithildinruntime.execution.latch import Latch
from ithildinruntime.execution.order_path import OrderPath
from ithildinruntime.execution.retrying import TRIES
from ithildinruntime.journal import (
    CancelEntry,
    ClearEntry,
    CloseEntry,
    Journal,
    StopFiredEntry,
    StrategyOffEntry,
    StrategyOnEntry,
    VerdictEntry,
    closing_of,
    open_closes,
    record_of,
)
from tests.support import gates
from tests.support.journals import BY, add, bring_in, fill, read, switch_off
from tests.support.order_world import SHADOW_TOP
from tests.support.recover_world import Waits
from tests.support.send_world import CHAN, ONE, RESTARTED, SendWorld, lapsing, strategy
from tests.support.sim_world import ACCOUNT, FULL, GLD, USO, after, close_of
from tests.support.watched_broker import watch_cancels, watch_submits
from tests.test_close import closed
from tests.test_close_past_stop import PAST

DAYS = [FULL, after(FULL), after(FULL, 2), after(FULL, 3), after(FULL, 4)]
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
    view = made.view()
    decided = view.decisions[max(view.decisions)]
    assert decided.synced >= view.orders[smaller].entries[-1].seq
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


def test_a_close_goes_out_as_the_strategys_own_order_type(monkeypatch) -> None:
    """One that trades at the market before close−20 closes that way too."""
    toml = "\n".join(
        ["[execution]", 'order = "market"', 'close_order = "market_on_close"', "close_minutes = 20"]
    )
    sent: list[OrderIntent] = []
    watch_submits(monkeypatch, before=sent.append)
    early = close_of(DAYS[1]) - timedelta(minutes=60)
    made = world(at=early, strategies=(strategy(CHAN, toml),))
    sent.clear()
    assert made.send_stage().halt is None
    assert sorted((o.instrument, o.type, o.time_in_force) for o in sent) == [
        (GLD, OrderType.MARKET, TimeInForce.DAY),
        (USO, OrderType.MARKET, TimeInForce.DAY),
    ]


def test_a_close_is_sized_to_the_accounts_share_step(monkeypatch) -> None:
    sent: list[OrderIntent] = []
    watch_submits(monkeypatch, before=sent.append)
    made = world({GLD: Decimal("2.5"), USO: 0}, share_step=Decimal("0.1"))
    sent.clear()
    assert made.send_stage().halt is None
    assert [(o.instrument, o.qty) for o in sent] == [(GLD, Decimal("-2.5"))]


def test_the_page_names_the_strategy_and_the_step_and_no_quantity_or_order() -> None:
    made = world()
    made.send_stage()
    (page,) = [a for a in made.alarms.alarms if a.cause.startswith(PLANNED)]
    assert CHAN in page.reason and "ithildin strategy on` ends the close" in page.reason
    assert "close nothing by hand" in page.step and "Leave the strategy off" in page.step
    (entry,) = closes(made)
    assert page.reason == (
        f"account {ACCOUNT}: the close of what {CHAN} still holds after the broker's own trade, "
        f"which entry {entry.fill} confirmed, is first planned at the decision of "
        f"{made.at.isoformat()}. Each later decision plans again what is left. Leave {CHAN} off "
        "until it holds nothing, since `ithildin strategy on` ends the close"
    )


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


def test_a_leg_refused_on_a_cap_stops_nothing_else_though_its_verdicts_answer_is_lost() -> None:
    """The path raises then too, and only a stop nobody could read halts the decision."""
    made = world(targets={OTHER: {GLD: 0, USO: 0}}, **BOTH)
    made.ready(made.at, {CHAN: HELD, OTHER: {GLD: 0, USO: 1}}, recover=False)
    mine, lost = ids(made), []
    made.keeper.planted[mine[0]] = ["refuse"]
    create = made.store.create

    def unanswered(key: str, data: bytes, sha256: str) -> object:
        """Each write of the verdict lands or finds it there, and no answer comes back."""
        if b'"kind":"verdict"' not in data or mine[0].encode() not in data:
            return create(key, data, sha256)
        lost.append(key)
        if key not in made.store.blobs:
            create(key, data, sha256)
        raise StoreUnavailable(key, "no answer")

    made.store.create = unanswered
    assert made.send_stage().halt is None and lost
    states = made.states()
    assert states[mine[0]] == "Refused" and states[mine[1]] == "Acknowledged"
    assert states[ids(made, 1, OTHER)[0]] == "Acknowledged"
    (page,) = pages(made, OPEN)
    assert f"the gate refuses its GLD leg on {Limit.MAX_ORDER_QTY}" in page


def test_a_leg_the_broker_rejects_pages_where_its_words_are_and_the_other_goes() -> None:
    at = close_of(DAYS[1])
    first, second = order_id(CHAN, at, 1), order_id(CHAN, at, 2)
    made = SendWorld(CLOSES, faults=Faults(orders={first: OrderFault.REJECT}))
    made.ready(close_of(FULL), {CHAN: HELD})
    assert made.send_stage().halt is None
    trade(made)
    made.ready(at, {CHAN: HELD})
    made.alarms.alarms.clear()
    assert made.send_stage().halt is None
    assert made.states()[first] == "Rejected" and made.states()[second] == "Acknowledged"
    (page,) = pages(made, OPEN)
    assert "the broker rejected its GLD leg" in page
    # The entry it names holds that leg's answer, whatever was rejected after it.
    named = made.view().orders[first].entries[-1].seq
    assert f"journal entry {named} holds the broker's answer" in page and first not in page


def test_a_leg_its_lookup_finds_rejected_names_the_entry_and_the_other_goes(monkeypatch) -> None:
    """The broker's answer was lost, so the leg ended on a lookup with its fault still held."""
    at = close_of(DAYS[1]) - timedelta(minutes=20)
    first, second = order_id(CHAN, at, 1), order_id(CHAN, at, 2)
    made = SendWorld(CLOSES, faults=Faults(orders={first: OrderFault.LOSE_ANSWER}))
    made.ready(close_of(FULL), {CHAN: HELD})
    assert made.send_stage().halt is None
    trade(made)
    made.ready(at, {CHAN: HELD})
    made.alarms.alarms.clear()
    real = SimulatedBroker.lookup

    def lookup(self, broker_order_id: str) -> Ack:
        found = real(self, broker_order_id)
        if found.order is None or found.order.client_order_id != first:
            return found
        return replace(found, order=replace(found.order, state=BrokerState.REJECTED))

    monkeypatch.setattr(SimulatedBroker, "lookup", lookup)
    result = made.send_stage()
    assert result.halt is None, reason_of(result)
    assert made.states()[first] == "Rejected" and made.states()[second] == "Acknowledged"
    (page,) = pages(made, OPEN)
    named = made.view().orders[first].entries[-1].seq
    # Off the close, this world quotes both at one price, so USO's five are the larger leg.
    assert "the broker rejected its USO leg" in page
    assert f"journal entry {named} holds the broker's answer" in page and first not in page


def test_a_leg_its_lookup_finds_ending_stays_open_and_pages(monkeypatch) -> None:
    """The lookup found it at the broker, but not working, so its fault still stands."""
    at = close_of(DAYS[1]) - timedelta(minutes=20)
    first = order_id(CHAN, at, 1)
    made = SendWorld(CLOSES, faults=Faults(orders={first: OrderFault.LOSE_ANSWER}))
    made.ready(close_of(FULL), {CHAN: HELD})
    assert made.send_stage().halt is None
    trade(made)
    made.ready(at, {CHAN: HELD})
    made.alarms.alarms.clear()
    real = SimulatedBroker.lookup

    def lookup(self, broker_order_id: str) -> Ack:
        found = real(self, broker_order_id)
        if found.order is None or found.order.client_order_id != first:
            return found
        return replace(found, order=replace(found.order, state=BrokerState.PENDING_CANCEL))

    monkeypatch.setattr(SimulatedBroker, "lookup", lookup)
    made.send_stage()
    (page,) = pages(made, OPEN)
    assert "its USO leg stopped" in page and "pending_cancel" in page and first not in page


@pytest.mark.parametrize("place", [0, 1])
def test_a_stop_the_gate_cannot_read_ends_a_leg_and_halts_the_decision(place: int) -> None:
    """A fired stop lets a close past, so this refusal is missing input, and nothing more goes."""
    made = world(targets={OTHER: {GLD: 0, USO: 0}}, **BOTH)
    made.ready(made.at, {CHAN: HELD, OTHER: {GLD: 0, USO: 1}}, recover=False)
    mine, before = ids(made), len(made.submits())
    real = type(made.store).get

    def get(key: str) -> bytes:
        name = mine[place].encode()
        planned = any(b'"kind":"intent"' in b and name in b for b in made.store.blobs.values())
        if planned and key == loss_stop_key(ACCOUNT):
            raise StoreUnavailable(key, "AccessDenied")
        return real(made.store, key)

    made.store.get = get
    result = made.send_stage()
    assert "loss stop" in reason_of(result) and "AccessDenied" in reason_of(result)
    states = made.states()
    assert states[mine[place]] == "Refused"
    if place == 0:
        assert states[mine[1]] == "Abandoned"
    assert ids(made, 1, OTHER)[0] not in states and len(made.submits()) == before + place
    (page,) = pages(made, OPEN)
    assert "AccessDenied" in page and mine[place] not in page


def _both() -> SendWorld:
    """A close of CHAN's pair, beside a plan of OTHER's that sells its one share."""
    made = world(targets={OTHER: {GLD: 0, USO: 0}}, **BOTH)
    made.ready(made.at, {CHAN: HELD, OTHER: {GLD: 0, USO: 1}}, recover=False)
    return made


def _has(made: SendWorld, kind: str, name: str) -> bool:
    entry = f'"kind":"{kind}"'.encode()
    return any(entry in blob and name.encode() in blob for blob in made.store.blobs.values())


def test_a_store_that_stops_answering_as_a_leg_is_checked_halts_the_decision() -> None:
    """It is an outage and no end of the leg, so no other leg or strategy's order goes."""
    made = _both()
    mine, before = ids(made), len(made.submits())

    def down(number: int, op: str, key: str) -> None:
        asked = op == "head" and key == off_switch_key(ACCOUNT, CHAN)
        if asked and _has(made, "intent", mine[0]):
            raise StoreUnavailable(key, "AccessDenied")

    made.store.before = down
    assert "strategy off switch unreadable" in reason_of(made.send_stage())
    assert len(made.submits()) == before and ids(made, 1, OTHER)[0] not in made.states()


def test_a_refusal_the_journal_cannot_show_halts_the_decision() -> None:
    """Which limit refused the leg decides whether more goes, so an unread one stops the rest."""
    made = _both()
    mine, before = ids(made), len(made.submits())
    real, lost = type(made.store).get, []

    def get(key: str) -> bytes:
        asked = _has(made, "intent", mine[0]) and not _has(made, "verdict", mine[0])
        if key == loss_stop_key(ACCOUNT) and asked:
            raise StoreUnavailable(key, "AccessDenied")
        blob = made.store.blobs.get(key, b"")
        if b'"kind":"verdict"' in blob and mine[0].encode() in blob:
            lost.append(key)
            raise StoreUnavailable(key, "no answer")
        return real(made.store, key)

    made.store.get = get
    result = made.send_stage()
    assert lost and "the journal could not be read" in reason_of(result)
    assert len(made.submits()) == before and ids(made, 1, OTHER)[0] not in made.states()


def test_a_held_leg_whose_reason_the_journal_cannot_show_halts_the_decision() -> None:
    made = _both()
    before = len(made.submits())
    real, held, lost = type(made.store).get, [], []

    def on(number: int, op: str, key: str) -> None:
        if op == "create" and not held and b'"intent"' in made.store.blobs.get(key, b""):
            held.append(key)
            halted_by(made, "outcome_match")

    def get(key: str) -> bytes:
        if b'"kind":"abandoned"' in made.store.blobs.get(key, b""):
            lost.append(key)
            raise StoreUnavailable(key, "no answer")
        return real(made.store, key)

    made.store.after, made.store.get = on, get
    result = made.send_stage()
    assert lost and "the journal could not be read" in reason_of(result)
    assert len(made.submits()) == before and ids(made, 1, OTHER)[0] not in made.states()


def test_a_strategy_halt_between_two_legs_holds_the_second_and_pages_why() -> None:
    made = world()
    first, second = ids(made)
    done: list[str] = []

    def on(number: int, op: str, key: str) -> None:
        if op == "create" and not done and b'"ack"' in made.store.blobs.get(key, b""):
            done.append(key)
            body = encode({"why": "a check"})
            halts = f"{strategy_halts_prefix(ACCOUNT, CHAN)}a-check.json"
            made.store.create(halts, body, sha256_of(body))

    made.store.after = on
    assert made.send_stage().halt is None
    states = made.states()
    assert states[first] == "Acknowledged" and states[second] == "Abandoned"
    (page,) = [a for a in made.alarms.alarms if a.cause.startswith(f"{OPEN}:")]
    assert page.cause.startswith(f"{OPEN}:{CHAN}:strategy-halt:")
    assert "its USO leg is not sent: strategy off: strategy halt stands" in page.reason


@pytest.mark.parametrize("live", [True, False])
def test_a_quote_too_old_at_a_leg_holds_the_account_only_where_the_caps_name_it(
    live: bool, monkeypatch
) -> None:
    early = close_of(DAYS[1]) - timedelta(minutes=20)
    made = world(at=early, caps_top={} if live else SHADOW_TOP)
    late = made.at + timedelta(seconds=31)
    watch_submits(monkeypatch, before=lambda _: setattr(made.clock, "at", late))
    made.send_attempt()
    # The first leg went on a fresh quote. The second leg's was too old by then.
    assert [made.states()[name] for name in ids(made)] == ["Acknowledged", "Abandoned"]
    [why] = pages(made, OPEN)
    assert "quote" in why
    held = made.store.list(account_halts_prefix(ACCOUNT), None)
    assert ["quote_aged" in key for key in held] == [True] * live


@pytest.mark.parametrize("garbled", [False, True])
@pytest.mark.parametrize("what", ["strategy off switch", "strategy halt"])
def test_a_control_nobody_can_read_as_a_close_is_planned_halts_the_decision(
    what: str, garbled: bool
) -> None:
    """It is missing input, so no `close` is planned and no other strategy's order goes.

    A store that does not answer also pages, and an answer nobody can read halts alone.
    """
    made = SendWorld(CLOSES, **BOTH)
    made.ready(close_of(FULL), {CHAN: HELD, OTHER: {GLD: 2, USO: 0}})
    assert made.send_stage().halt is None
    trade(made)
    made.ready(close_of(DAYS[1]), {CHAN: HELD, OTHER: {GLD: 4, USO: 0}})
    before = made.submits()

    def down(number: int, op: str, key: str) -> None:
        switch = op == "head" and key == off_switch_key(ACCOUNT, CHAN)
        halts = op == "list" and key.startswith(strategy_halts_prefix(ACCOUNT, CHAN))
        if switch if what == "strategy off switch" else halts:
            raise ValueError("no such form") if garbled else StoreUnavailable(key, "AccessDenied")

    made.store.before = down
    made.alarms.alarms.clear()
    assert f"{what} unreadable" in reason_of(made.send_stage())
    assert made.submits() == before and not closes(made)
    assert len([p for p in made.alarms.sent if "The owner's step" in p]) == (not garbled)


def test_a_working_order_no_close_planned_halts_the_plan_though_its_strategy_is_off() -> None:
    made = SendWorld(CLOSES, **BOTH)
    at = close_of(DAYS[1]) - timedelta(minutes=60)
    made.ready(at, {CHAN: HELD, OTHER: {GLD: 0, USO: 0}})
    assert made.send_stage().halt is None
    switch_off(made.store, CHAN, ACCOUNT, "by a person")
    before = made.submits()
    made.ready(at + timedelta(minutes=30), {CHAN: {GLD: 4, USO: -6}, OTHER: {GLD: 1, USO: 0}})
    assert "has an open order in" in reason_of(made.send_stage())
    assert made.submits() == before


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
    # The second is planned on a journal that holds what the first one's orders came to.
    orders = made.view().orders
    last = max(entry.seq for name in ids(made) for entry in orders[name].entries)
    assert closes(made)[1].synced >= last
    assert len(outcome.orders) == 3 and len(pages(made, PLANNED)) == 2
    assert [s.end for s in outcome.strategies] == [StrategyEnd.OFF] * 2


def test_two_strategies_refused_on_one_limit_and_instrument_each_page() -> None:
    made = SendWorld(CLOSES, **BOTH)
    targets = {CHAN: HELD, OTHER: {GLD: 2, USO: 0}}
    made.ready(close_of(FULL), targets)
    assert made.send_stage().halt is None
    for name in (CHAN, OTHER):
        trade(made, name)
    made.ready(close_of(DAYS[1]), targets)
    for name in (CHAN, OTHER):
        made.keeper.planted[ids(made, 1, name)[0]] = ["refuse"]
    made.send_stage()
    assert len(pages(made, f"{OPEN}:{CHAN}")) == len(pages(made, f"{OPEN}:{OTHER}")) == 1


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
    # The next session pages the same cause again, from the process that paged it before.
    made.ready(close_of(DAYS[2]), {CHAN: HELD})
    stage._run = made.sender()._run
    made.keeper.planted[ids(made)[0]] = ["refuse"]
    assert made.send_stage(stage).halt is None
    assert len(pages(made, OPEN)) == 2 and len(pages(made, PLANNED)) == 1
    assert holds(made) == {GLD: 3}


def test_a_leg_a_strategy_halt_holds_pages_and_is_planned_once_it_ends() -> None:
    made = world()
    halt = "supervisor-unclean_stop-20261001T194000Z-1"
    key = f"{strategy_halts_prefix(ACCOUNT, CHAN)}{halt}.json"
    body = encode({"why": "a check"})
    made.store.create(key, body, sha256_of(body))
    assert made.send_stage().halt is None
    assert closes(made) == [] and len(made.submits()) == 2
    (page,) = pages(made, OPEN)
    assert "strategy halt" in page
    # The clear the page asks for ends it, and the halt's file stays.
    firing = f"{CHAN}/{halt}"
    release = encode({"account": ACCOUNT, "firing": firing})
    digest = sha256_of(release)
    made.store.create(release_key(ACCOUNT, digest), release, digest)
    writer = Journal(made.store, ACCOUNT, "c" * 32)
    writer.record(writer.view(), ClearEntry(firing, digest, "over", BY), made.clock.now())
    made.ready(close_of(DAYS[2]), {CHAN: HELD})
    assert made.send_stage().halt is None and made.store.head(key) is not None
    assert len(closes(made)) == 1 and len(made.submits()) == 4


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


@pytest.mark.parametrize("journaled", [True, False])
def test_a_switch_on_between_two_legs_ends_the_close_and_leaves_the_first_to_fill(
    journaled: bool,
) -> None:
    """`ithildin strategy on` journals before it deletes `off.json`, so each half is met alone."""
    made = world()
    first, second = ids(made)
    done = []

    def on(number: int, op: str, key: str) -> None:
        if op == "create" and not done and b'"ack"' in made.store.blobs.get(key, b""):
            done.append(key)
            if journaled:
                off = made.store.head(off_switch_key(ACCOUNT, CHAN))
                writer = Journal(made.store, ACCOUNT, "c" * 32)
                entry = StrategyOnEntry(CHAN, off.etag, off.stored_at, "back on", BY)
                writer.record(writer.view(), entry, made.clock.now())
            else:
                made.store.drop(off_switch_key(ACCOUNT, CHAN))

    made.store.after = on
    assert made.send_stage().halt is None
    assert done and made.states()[first] == "Acknowledged"
    assert made.states()[second] == "Abandoned" and pages(made, OPEN) == []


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


# The retiring check's halt


def halted_by(made: SendWorld, cause: str, component: str = "supervisor") -> None:
    """Store a halt of Chan's strategy as `component` names one."""
    key = strategy_halt_key(ACCOUNT, CHAN, component, cause, made.clock.now(), 1)
    body = encode({"why": cause})
    made.store.create(key, body, sha256_of(body))


# Each is the journal entry of the first leg the halt lands after, or no entry.
LANDS = {"before the plan": None, "before the gate": b'"intent"', "before the call": b'"sending"'}


@pytest.mark.parametrize("lands", LANDS)
def test_a_retired_strategys_halt_holds_no_leg_of_its_close(lands: str) -> None:
    made = world()
    done: list[str] = []

    def on(number: int, op: str, key: str) -> None:
        if op == "create" and not done and LANDS[lands] in made.store.blobs.get(key, b""):
            done.append(key)
            halted_by(made, "retired")

    if LANDS[lands] is None:
        halted_by(made, "retired")
        done.append("already")
    else:
        made.store.after = on
    assert made.send_stage().halt is None
    assert done and made.store.list(strategy_halts_prefix(ACCOUNT, CHAN), None)
    assert len(closes(made)) == 1 and pages(made, OPEN) == []
    assert [made.states()[one] for one in ids(made)] == ["Acknowledged"] * 2


def test_a_retired_strategys_halt_still_holds_every_order_that_is_not_of_a_close() -> None:
    made = SendWorld(CLOSES)
    made.ready(close_of(FULL), {CHAN: HELD})
    halted_by(made, "retired")
    assert made.send_stage().halt is None
    assert made.submits() == []


def record_aged(made: SendWorld, age: timedelta) -> list[datetime]:
    """Have execution read a match record this old from here on, at the last time in the list."""
    ran = [made.clock.now() - age]
    made.matched = lambda day: MatchRecord(1, "shadow", "2026-12-01", 1, 0, 0, "nothing", ran[-1])
    made.account = made.fresh_account()
    return ran


# A folder lists its halts by name, so these come before the retired one and after it.
BESIDE = {
    "an earlier halt": ("outcome_match", "supervisor"),
    "a later halt": ("unclean_stop", "supervisor"),
    "sessions not measured": ("retiring_unmeasured", "supervisor"),
    "another component's": ("retired", "execution"),
}


@pytest.mark.parametrize("stop", [*BESIDE, "kill switch", "old record"])
def test_another_stop_beside_a_retired_halt_still_holds_the_close(stop: str) -> None:
    made = world()
    sent = len(made.submits())
    halted_by(made, "retired")
    said = "strategy halt stands"
    if stop in BESIDE:
        halted_by(made, *BESIDE[stop])
    elif stop == "kill switch":
        made.store.put(kill_switch_key(ACCOUNT), encode({"pulls": {}}))
        said = "kill switch"
    else:
        record_aged(made, timedelta(minutes=31))
        said = "match"
    made.send_stage()
    assert len(made.submits()) == sent
    found = pages(made, OPEN)
    assert found and all(said in page and "supervisor-retired" not in page for page in found)


LATER = {"before the gate": b'"intent"', "before the call": b'"sending"', "after a leg": b'"ack"'}
# Two seconds inside the bound, so three seconds later a record is too old for any order.
ALMOST = timedelta(minutes=30) - timedelta(seconds=2)


@pytest.mark.parametrize("lands", LATER)
@pytest.mark.parametrize("stop", ["another halt", "old record"])
def test_a_stop_that_lands_once_a_close_is_planned_holds_each_leg_not_yet_called(
    stop: str, lands: str
) -> None:
    made = world()
    sent = len(made.submits())
    halted_by(made, "retired")
    record_aged(made, ALMOST)
    done: list[str] = []

    def on(number: int, op: str, key: str) -> None:
        if op == "create" and not done and LATER[lands] in made.store.blobs.get(key, b""):
            done.append(key)
            if stop == "old record":
                made.clock.at += timedelta(seconds=3)
            else:
                halted_by(made, "outcome_match")

    made.store.after = on
    made.send_stage()
    assert done and len(closes(made)) == 1
    assert len(made.submits()) == sent + (lands == "after a leg")
    said = "strategy halt stands" if stop == "another halt" else "the outcome match"
    found = pages(made, OPEN)
    assert found and all(said in page for page in found)


@pytest.mark.parametrize("since", ["nothing", "another halt"])
def test_a_leg_an_old_record_held_pages_that_whatever_stands_since(since: str) -> None:
    made = world()
    ran = record_aged(made, ALMOST)
    first, second = ids(made)

    def on(number: int, op: str, key: str) -> None:
        body = made.store.blobs.get(key, b"")
        if op == "create" and b'"ack"' in body:
            made.clock.at += timedelta(seconds=3)
        elif op == "create" and b'"abandoned"' in body:
            ran.append(made.clock.at)
            if since == "another halt":
                halted_by(made, "outcome_match")

    made.store.after = on
    assert made.send_stage().halt is None
    assert made.states()[first] == "Acknowledged" and made.states()[second] == "Abandoned"
    (page,) = pages(made, OPEN)
    assert "is not sent: strategy off: the outcome match and" in page and second not in page


def test_a_close_is_planned_on_a_record_too_old_for_the_plan_of_a_pair() -> None:
    made = world()
    record_aged(made, timedelta(minutes=27))
    assert made.send_stage().halt is None
    assert len(closes(made)) == 1 and pages(made, OPEN) == []
    assert [made.states()[one] for one in ids(made)] == ["Acknowledged"] * 2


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


@pytest.mark.parametrize("fired", [False, True])
def test_an_order_whose_cancel_is_not_settled_halts_before_any_close(fired: bool) -> None:
    """The book counts it as one that will fill, so a close planned on it could pass flat."""
    made = world(at=close_of(DAYS[1]) - timedelta(minutes=60))
    stage = made.sender()
    made.keeper.planted[ids(made)[1]] = ["refuse"]
    assert made.send_stage(stage).halt is None
    working = made.view().orders[ids(made)[0]]
    if fired:
        # Any loss at all is past it, and the halt then gives both reasons.
        made.constraints = gates.constraints(loss_stop=Decimal("0.0001"))
    # Recover finds the order still listed at the broker, so nothing settles its cancel.
    writer = Journal(made.store, ACCOUNT, "c" * 32)
    view = writer.view()
    named = working.intent.client_order_id, working.broker_order_id
    writer.record(view, CancelEntry(*named, 1, view.through.seq), made.clock.now())
    made.ready(close_of(DAYS[1]) - timedelta(minutes=30), {CHAN: HELD})
    before = made.submits()
    reason = reason_of(made.send_stage())
    assert "is not settled" in reason and ("past its stop" in reason) == fired
    assert made.submits() == before and len(closes(made)) == 1


def test_a_journal_that_cannot_be_read_after_a_leg_went_pages_the_leg_once(monkeypatch) -> None:
    made = world()
    first, _ = ids(made)
    before = len(made.submits())

    def lost(intent: OrderIntent) -> None:
        def down(number: int, op: str, key: str) -> None:
            if "/journal/" in f"/{key}":
                raise StoreUnavailable(key, "no answer")

        made.store.before = down

    watch_submits(monkeypatch, after=lost)
    assert made.send_stage().halt is not None
    made.store.before = None
    (page,) = pages(made, "execution.in-doubt")
    assert first in page and CLOSE_RULE in page
    assert len(made.submits()) == before + 1


def test_a_leg_whose_send_faults_pages_and_the_next_leg_goes(monkeypatch) -> None:
    made = world()
    first, second = ids(made)
    real = OrderPath.send

    def faulty(self: OrderPath, name: str, **given) -> object:
        if name == first:
            raise ValueError("a fault")
        return real(self, name, **given)

    monkeypatch.setattr(OrderPath, "send", faulty)
    assert made.send_stage().halt is None
    assert made.states()[first] == "Abandoned" and made.states()[second] == "Acknowledged"
    (page,) = pages(made, OPEN)
    assert "raised ValueError" in page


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


def test_a_leg_whose_answer_the_store_refused_is_found_and_pages_nothing() -> None:
    """The broker took it and only the `ack` was lost, so its lookup leaves nothing open."""
    made = world(at=close_of(DAYS[1]) - timedelta(minutes=20))
    first, second = ids(made)
    refused = []
    real = type(made.store).create

    def create(key: str, data: bytes, sha256: str) -> str:
        if len(refused) < 2 and b'"kind":"ack"' in data and first.encode() in data:
            refused.append(key)
            raise StoreError(key, "503 SlowDown")
        return real(made.store, key, data, sha256)

    made.store.create = create
    result = made.send_stage()
    assert result.halt is None, reason_of(result)
    assert refused and made.states()[first] == made.states()[second] == "Acknowledged"
    assert len(made.submits()) == 4 and pages(made, OPEN) == []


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


@pytest.mark.parametrize("closes_late", [2, 1])
def test_a_close_and_the_plan_after_it_share_the_stages_one_window_of_lookups(
    closes_late: int,
) -> None:
    at = close_of(DAYS[1]) - timedelta(minutes=40)
    legs = [order_id(CHAN, at, n) for n in (1, 2)]
    plan = [order_id(OTHER, at, n) for n in (1, 2)]
    late = [*legs[:closes_late], *plan][:2]
    made = SendWorld(CLOSES, faults=Faults(orders=dict.fromkeys(late, Late(3))), **BOTH)
    made.ready(close_of(FULL), {CHAN: HELD, OTHER: {GLD: 0, USO: 0}})
    assert made.send_stage().halt is None
    trade(made)
    made.ready(at, {CHAN: HELD, OTHER: {GLD: 1, USO: -1}})
    assert late[1] in reason_of(made.send_stage())
    # The first late order used up most of the tries, so the second stays in doubt.
    states = made.states()
    assert states[late[0]] == "Acknowledged" and states[late[1]] == "InDoubt"
    # Nothing after it goes out, which a window of its own would have let go.
    unsent = plan if closes_late == 2 else plan[1:]
    assert {states.get(name) for name in unsent} <= {None, "Abandoned"}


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
    ((_, left),) = open_closes(made.view(), DAYS[1])
    ends = "GLD with no entry, USO with no entry" if when == "after" else "no decision of the"
    assert ends in left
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
    # The next session's reason names what its own decisions planned, not the day before's.
    made.keeper.planted[ids(made)[0]] = ["refuse"]
    assert made.send_stage().halt is None
    ((_, later),) = open_closes(made.view(), DAYS[2])
    assert "planned ended GLD Refused" in later and "USO" not in later
    made.ready(close_of(DAYS[3]), {CHAN: HELD})
    assert made.send_stage().halt is None
    made.ready(close_of(DAYS[4]), {CHAN: HELD})
    assert open_closes(made.view(), DAYS[3]) == []


def test_the_read_after_the_close_names_the_entry_of_a_leg_the_broker_rejected() -> None:
    at = close_of(DAYS[1])
    first = order_id(CHAN, at, 1)
    made = SendWorld(CLOSES, faults=Faults(orders={first: OrderFault.REJECT}))
    made.ready(close_of(FULL), {CHAN: HELD})
    assert made.send_stage().halt is None
    trade(made)
    made.ready(at, {CHAN: HELD})
    assert made.send_stage().halt is None
    ((_, reason),) = open_closes(made.view(), DAYS[1])
    named = made.view().orders[first].entries[-1].seq
    assert named < made.view().through.seq
    assert f"GLD Rejected (journal entry {named} holds the broker's answer)" in reason


def _just_before_the_close(monkeypatch, act) -> list[CloseEntry]:
    """Run `act` once, between the plan of a `close` and the write that stores it."""
    real, seen = send_module.recorded, []

    def recorded(account, view, decide, report):
        entry = decide(view)
        if isinstance(entry, CloseEntry) and not seen:
            seen.append(entry)
            act(entry)
        return real(account, view, decide, report)

    monkeypatch.setattr(send_module, "recorded", recorded)
    return seen


def test_a_close_another_writer_planned_first_sends_no_order_of_this_one(monkeypatch) -> None:
    made = world()
    before = len(made.submits())

    def another(entry: CloseEntry) -> None:
        writer = Journal(made.store, ACCOUNT, "d" * 32)
        view = writer.view()
        _, view = writer.record(view, view.reads[entry.read], made.clock.now())
        seq = view.through.seq
        writer.record(view, replace(entry, read=seq, synced=seq), made.clock.now())

    seen = _just_before_the_close(monkeypatch, another)
    assert made.send_stage().halt is None
    (stored,) = closes(made)
    assert len(seen) == 1 and stored != seen[0] and len(made.submits()) == before


def test_a_switch_on_just_before_the_close_is_stored_ends_it_and_halts_nothing(monkeypatch) -> None:
    made = world()
    before = len(made.submits())

    def on(_: CloseEntry) -> None:
        off = made.store.head(off_switch_key(ACCOUNT, CHAN))
        assert off is not None
        writer = Journal(made.store, ACCOUNT, "d" * 32)
        entry = StrategyOnEntry(CHAN, off.etag, off.stored_at, "back on", BY)
        writer.record(writer.view(), entry, made.clock.now())

    seen = _just_before_the_close(monkeypatch, on)
    assert made.send_stage().halt is None
    assert len(seen) == 1 and closes(made) == [] and len(made.submits()) == before


def test_a_firing_the_journal_has_not_taken_sends_no_close(monkeypatch) -> None:
    """The process holds the firing in memory as the stage reads the stop."""
    made = world({GLD: -3, USO: 0})
    before = len(made.submits())
    real, held = Latch.state, []

    def state(self, *args, **given):
        if not held:
            held.append(StopFiredEntry("a" * 32, "d-1", "r-1", made.at, PAST, "a loss past it"))
            self._pending.extend(held)
        return real(self, *args, **given)

    monkeypatch.setattr(Latch, "state", state)
    assert "a firing the journal has not taken yet" in reason_of(made.send_stage())
    assert held and closes(made) == [] and len(made.submits()) == before


def test_a_switch_off_stored_first_and_journaled_last_ends_no_close() -> None:
    """The version the trade names still stands, so the close goes out and what it leaves pages."""
    made = world(faults=Faults(orders={order_id(CHAN, close_of(DAYS[1]), 1): OrderFault.REJECT}))
    (named,) = (e for e in made.view().persons.values() if isinstance(e, StrategyOffEntry))
    writer = Journal(made.store, ACCOUNT, "c" * 32)
    early = named.stored_at - timedelta(seconds=1)
    older = StrategyOffEntry(CHAN, "an-older-version", early, "at once", BY)
    writer.record(writer.view(), older, made.clock.now())
    # A later one of another strategy ends no close of this one either.
    others = replace(older, strategy=OTHER, off="others", stored_at=made.clock.now())
    writer.record(writer.view(), others, made.clock.now())
    closing = closing_of(made.view(), CHAN)
    assert closing is not None and not closing.declined
    assert made.send_stage().halt is None
    assert [made.states()[name] for name in ids(made)] == ["Rejected", "Acknowledged"]
    assert [name for name, _ in open_closes(made.view(), DAYS[1])] == [CHAN]


def test_the_read_after_the_close_pages_each_closing_strategy_with_its_own_legs() -> None:
    made = SendWorld(CLOSES, **BOTH)
    targets = {CHAN: HELD, OTHER: {GLD: 2, USO: 0}}
    made.ready(close_of(FULL), targets)
    assert made.send_stage().halt is None
    for name in (CHAN, OTHER):
        trade(made, name)
    made.ready(close_of(DAYS[1]), targets)
    for name in (CHAN, OTHER):
        made.keeper.planted[ids(made, 1, name)[0]] = ["refuse"]
    assert made.send_stage().halt is None
    made.alarms.alarms.clear()
    closed(made)
    chan, other = sorted(pages(made, OPEN), key=lambda page: f"{OTHER} still" in page)
    assert f"{CHAN} still" in chan and "USO" in chan
    assert f"{OTHER} still" in other and "USO" not in other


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
