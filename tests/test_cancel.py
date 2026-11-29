"""#149: a cancel journaled first, settled from its answer or one lookup, and a pair kept whole.

Every figure is made up. The pair cases run through the real `SendStage` over the
simulated broker, whose second leg the broker rejects, so the first goes alone and
the stage cancels it. The rest read one rule at a time.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from ithildinruntime.adapters.ntfy import PAGE_BYTES, page_of
from ithildinruntime.core import (
    Ack,
    BrokerOrder,
    BrokerState,
    Halt,
    OrderIntent,
    OrderRecord,
    OrderState,
    OrderType,
    Outcome,
    StoreUnavailable,
    TimeInForce,
    account_halt_key,
    account_lease_key,
    kill_switch_key,
    load_sessions,
    off_switch_key,
    order_id,
)
from ithildinruntime.execution.alarms import LEGS_STAND
from ithildinruntime.execution.brokers.faults import CancelFault, Faults, OrderFault
from ithildinruntime.execution.order_path import _doubted, _Kept, cancel_entry
from ithildinruntime.execution.send import _no_cancel_pending
from ithildinruntime.journal import (
    RAW_LIMIT,
    CancelAnswerEntry,
    CancelledEntry,
    CancelRefusedEntry,
    ExpiredEntry,
    Journal,
)
from tests.support.fake_broker import FakeBroker, Refused
from tests.support.journals import ACCOUNT as PAPER
from tests.support.journals import (
    Memory,
    add,
    cancel,
    planned,
    route,
    started,
)
from tests.support.send_world import CHAN, SendWorld
from tests.support.sim_world import ACCOUNT, FULL, GLD, USO, after, close_of
from tests.support.watched_broker import watch_cancels

DAYS = [FULL, after(FULL), after(FULL, 2)]
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(DAYS)}, USO: {day: 20 for day in DAYS}}
PAIR = {CHAN: {GLD: 3, USO: -5}}
FIRST, SECOND = order_id(CHAN, close_of(FULL), 1), order_id(CHAN, close_of(FULL), 2)


def stranded(fault: CancelFault | None = None) -> SendWorld:
    """A pair whose second leg the broker rejects, so the first goes alone."""
    cancels = {} if fault is None else {FIRST: fault}
    faults = Faults(orders={SECOND: OrderFault.REJECT}, cancels=cancels)
    made = SendWorld(CLOSES, faults=faults)
    made.ready(close_of(FULL), PAIR)
    return made


def kinds(made: SendWorld, name: str = FIRST) -> list[str]:
    return [entry.kind for entry in made.view().orders[name].entries]


def journaled_first(made: SendWorld, monkeypatch) -> list[str]:
    """Watch each cancel the simulator gets, and fail unless its order's newest entry is one."""

    def before(broker: str) -> None:
        order = made.view().acknowledged(broker)
        assert order is not None and order.entries[-1].kind == "cancel", order

    return watch_cancels(monkeypatch, before)


# Keeping a pair whole, through the real send stage


def test_a_leg_left_alone_is_cancelled_journaled_first_and_confirmed(monkeypatch) -> None:
    made = stranded()
    calls = journaled_first(made, monkeypatch)
    result = made.send_attempt()
    assert result.halt is not None and f"the order {SECOND} is Rejected" in result.halt.reason
    assert made.states() == {FIRST: "Cancelled", SECOND: "Rejected"}
    assert kinds(made)[-2:] == ["cancel", "cancelled"]
    assert len(calls) == 1
    # The cancel's cause is the failing leg's newest entry, its `rejected`.
    view = made.view()
    (asked,) = [e for e in view.orders[FIRST].entries if e.kind == "cancel"]
    rejected = view.orders[SECOND].entries[-1]
    assert rejected.kind == "rejected"
    body = made.rows()[asked.seq - 1]["body"]
    assert (body["attempt"], body["cause"], body["broker_order_id"]) == (1, rejected.seq, "sim-o-1")


def test_a_refused_cancel_returns_the_leg_and_the_page_says_what_to_do(monkeypatch) -> None:
    made = stranded(CancelFault.REFUSE)
    calls = journaled_first(made, monkeypatch)
    made.send_attempt()
    assert made.states()[FIRST] == "Acknowledged"
    assert kinds(made)[-2:] == ["cancel", "cancel_refused"]
    assert len(calls) == 1
    page = made.alarms.sent[-1]
    assert page.index(f"{FIRST} to buy 3 GLD is Acknowledged, the broker's sim-o-1") < page.index(
        "was refused"
    )
    assert "If the broker's site shows sim-o-1 working, cancel it there before" in page
    assert "the platform does not resend" in page


def test_a_cancel_whose_answer_is_lost_after_it_landed_is_settled_by_one_lookup(
    monkeypatch,
) -> None:
    made = stranded(CancelFault.LOSE_ANSWER)
    calls = journaled_first(made, monkeypatch)
    made.send_attempt()
    assert made.states()[FIRST] == "Cancelled"
    assert kinds(made)[-3:] == ["cancel", "cancel_answer", "cancelled"]
    # Looked up, and never sent again.
    assert len(calls) == 1
    reads = list(made.view().reads.values())
    assert reads[-1].ref.key.endswith("lookup-1.json")


def test_a_cancel_whose_answer_is_lost_before_it_landed_stays_unsettled_and_is_not_resent(
    monkeypatch,
) -> None:
    made = stranded(CancelFault.LOSE_REQUEST)
    calls = journaled_first(made, monkeypatch)
    made.send_attempt()
    assert made.states()[FIRST] == "CancelSent"
    assert kinds(made)[-2:] == ["cancel", "cancel_answer"]
    assert len(calls) == 1
    page = made.alarms.sent[-1]
    assert f"{FIRST} to buy 3 GLD is CancelSent, the broker's sim-o-1" in page
    assert "it is not sent again" in page
    assert "cancel it there before" in page


def test_a_cancel_whose_entry_the_store_refuses_is_never_sent(monkeypatch) -> None:
    made = stranded()
    calls = watch_cancels(monkeypatch)
    failed = []

    def before(number: int, op: str, key: str) -> None:
        # Every write of the journal fails once the second leg is rejected, so the cancel's
        # entry never lands, however often the path tries it.
        if op == "create" and key.startswith("journal/") and made.kinds()[-1:] == ["rejected"]:
            failed.append(key)
            raise StoreUnavailable(key, "the store's own text")

    made.store.before = before
    result = made.send_attempt()
    assert failed and calls == []
    assert result.halt is not None and "the cancel of" in result.halt.reason
    assert "so it is not sent" in result.halt.reason
    assert made.states()[FIRST] == "Acknowledged"


@pytest.mark.parametrize("control", ["kill switch", "off switch", "account halt"])
def test_no_control_stops_the_cancel_that_keeps_a_pair_whole(control: str, monkeypatch) -> None:
    made = stranded()
    calls = watch_cancels(monkeypatch)
    keys = {
        "kill switch": kill_switch_key(ACCOUNT),
        "off switch": off_switch_key(ACCOUNT, CHAN),
        "account halt": account_halt_key(ACCOUNT, "execution", "test", close_of(FULL), 1),
    }

    def before(number: int, op: str, key: str) -> None:
        # The control stands from the moment the second leg is rejected.
        if made.kinds()[-1:] == ["rejected"] and keys[control] not in made.store.blobs:
            made.store.put(keys[control], b"on")

    made.store.before = before
    made.send_attempt()
    assert keys[control] in made.store.blobs
    assert len(calls) == 1
    assert made.states()[FIRST] == "Cancelled"


def test_a_loss_stop_whose_firing_does_not_complete_stops_no_cancel(monkeypatch) -> None:
    from ithildinruntime.execution.latch import Latch

    made = stranded()
    calls = watch_cancels(monkeypatch)
    real = Latch.complete

    def complete(self, report):
        if made.kinds()[-1:] == ["rejected"]:
            raise Halt("the loss stop's firing is only partly stored")
        return real(self, report)

    monkeypatch.setattr(Latch, "complete", complete)
    result = made.send_attempt()
    assert len(calls) == 1
    assert made.states()[FIRST] == "Cancelled"
    assert "the loss stop's firing is only partly stored" in result.halt.reason


@pytest.mark.parametrize("step", [-1, 0, 1], ids=["before", "at", "after"])
def test_the_cancel_cutoff_stops_no_cancel(step: int, monkeypatch) -> None:
    made = stranded()
    calls = watch_cancels(monkeypatch)
    close = load_sessions().session(FULL).close
    cutoff = close - timedelta(minutes=10)

    def before(number: int, op: str, key: str) -> None:
        # Between the cutoff and the close, where the simulator still takes a cancel.
        if made.kinds()[-1:] == ["rejected"]:
            made.clock.at = cutoff + timedelta(microseconds=step)

    made.store.before = before
    made.send_attempt()
    assert len(calls) == 1
    assert made.states()[FIRST] == "Cancelled"


def test_a_cancel_that_finds_the_lease_absent_stores_its_halt_takes_over_and_goes(
    monkeypatch,
) -> None:
    made = stranded()
    calls = watch_cancels(monkeypatch)
    lease = account_lease_key(ACCOUNT)
    dropped = []

    def before(number: int, op: str, key: str) -> None:
        # Lost once, after the second leg is rejected and before the cancel's take reads it.
        if not dropped and made.kinds()[-1:] == ["rejected"] and lease in made.store.blobs:
            if key != lease:
                dropped.append(key)
                made.store.drop(lease)

    made.store.before = before
    result = made.send_attempt()
    assert len(calls) == 1
    assert made.states()[FIRST] == "Cancelled"
    assert "takeover" in made.kinds()
    halts = [k for k in made.store.blobs if k.startswith(f"accounts/{ACCOUNT}/halts/")]
    assert any("lease_absent" in k for k in halts), halts
    assert "the account's lease is absent" in result.halt.reason


# The rule an answer is judged by


def _record(state: OrderState = OrderState.CANCEL_SENT, filled: str = "0") -> OrderRecord:
    intent = OrderIntent(FIRST, CHAN, GLD, Decimal(3), OrderType.MARKET_ON_CLOSE, TimeInForce.CLS)
    return OrderRecord(intent, 3, state, "b-1", Decimal(filled), (), close_of(FULL), None)


def _copy(order: OrderRecord, **changes: object) -> BrokerOrder:
    intent = order.intent
    made = BrokerOrder(
        "b-1",
        intent.client_order_id,
        intent.instrument,
        intent.qty,
        order.filled,
        intent.type,
        intent.time_in_force,
        BrokerState.WORKING,
        close_of(FULL),
    )
    return replace(made, **changes)  # type: ignore[arg-type]


AT = close_of(FULL)


def _ack(outcome: Outcome, copy: BrokerOrder | None, raw: bytes = b"{}") -> Ack:
    return Ack(outcome, "b-1" if copy is not None else None, copy, raw, AT)


ORDER = _record()
S, OUT = BrokerState, Outcome
A, R = OUT.ACCEPTED, OUT.REJECTED
CUT = b"x" * (RAW_LIMIT + 1)
NO = None
# Each answer: what the broker sent, the kind it writes, why it halts, and whether it is looked up.
CASES = {
    "accepted, a cancelled copy": (_ack(A, _copy(ORDER, state=S.CANCELLED)), CancelledEntry, NO, 0),
    "accepted, no copy": (Ack(A, "b-1", None, b"", AT), CancelAnswerEntry, NO, 0),
    "a pending copy": (_ack(A, _copy(ORDER, state=S.PENDING_CANCEL)), CancelAnswerEntry, NO, 0),
    "accepted, a working copy": (_ack(A, _copy(ORDER)), CancelAnswerEntry, NO, 0),
    "refused, a working copy": (_ack(R, _copy(ORDER)), CancelRefusedEntry, NO, 0),
    "refused, a filled copy": (
        _ack(R, _copy(ORDER, state=S.FILLED, filled=Decimal(3))),
        CancelAnswerEntry,
        NO,
        0,
    ),
    "an expired copy": (_ack(R, _copy(ORDER, state=S.EXPIRED)), ExpiredEntry, NO, 0),
    "a cancelled copy with fills the journal lacks": (
        _ack(A, _copy(ORDER, state=S.CANCELLED, filled=Decimal(1))),
        CancelAnswerEntry,
        NO,
        0,
    ),
    "not found": (Ack(OUT.NOT_FOUND, None, None, b"", AT), CancelAnswerEntry, "contradicts", 0),
    "unknown": (Ack(OUT.UNKNOWN, None, None, b"", AT), CancelAnswerEntry, NO, 1),
    "refused, no copy": (Ack(R, None, None, b"{}", AT), CancelAnswerEntry, "contradicts", 0),
    "a copy of another order": (
        _ack(A, _copy(ORDER, instrument=USO)),
        CancelAnswerEntry,
        "contradicts",
        0,
    ),
    "a rejected copy": (
        _ack(A, _copy(ORDER, state=S.REJECTED)),
        CancelAnswerEntry,
        "contradicts",
        0,
    ),
    "a cut answer": (_ack(A, _copy(ORDER, state=S.CANCELLED), CUT), CancelAnswerEntry, NO, 1),
}


@pytest.mark.parametrize("case", CASES)
def test_each_answer_to_a_cancel_writes_one_entry(case: str) -> None:
    ack, kind, halts, lost = CASES[case]
    judged = cancel_entry(FIRST, ORDER, 9, ack, None, AT)
    assert type(judged.record) is kind
    assert (judged.halt is not None) == (halts is not None)
    if halts:
        assert halts in judged.halt
        # The bytes are kept before the halt.
        assert judged.record.raw == ack.raw
    assert judged.lost is bool(lost)
    if kind is not ExpiredEntry:
        assert judged.record.answers == 9


def test_a_lost_answer_writes_a_cancel_answer_and_is_looked_up() -> None:
    judged = cancel_entry(FIRST, ORDER, 9, None, "BrokerUnavailable", AT)
    assert type(judged.record) is CancelAnswerEntry and judged.lost and judged.halt is None
    assert judged.record.raw is None and "BrokerUnavailable" in judged.record.reason


def test_a_refusal_past_the_close_with_a_working_copy_still_returns_the_order() -> None:
    """The simulator refuses past the close with a copy of an order still working, which the
    submit's rule would call wrong."""
    ack = Ack(Outcome.REJECTED, "b-1", _copy(ORDER), b"{}", AT + timedelta(hours=1))
    assert type(cancel_entry(FIRST, ORDER, 9, ack, None, AT).record) is CancelRefusedEntry


def test_a_refused_answer_the_journal_will_not_take_stands_in_as_an_answer_of_that_cancel() -> None:
    refused = CancelRefusedEntry(FIRST, 9, "no", b"{}", False, AT)
    stand = _doubted(_Kept(FIRST, refused, AT, "cancelled", answers=9))
    assert type(stand) is CancelAnswerEntry and stand.answers == 9 and stand.raw == b"{}"


# The book, the plan and the page


def test_a_cancel_moves_no_sending_time_so_recover_tells_a_second_decision_apart() -> None:
    order = planned(1, 4)
    journal = started(order)
    for record in route("Acknowledged", order):
        add(journal, record)
    sent = journal.view().sent_at
    add(journal, cancel(order.client_order_id))
    view = journal.view()
    assert view.sent_at == sent and view.sent_or_cancel_at is not None


def test_a_cancel_not_settled_halts_the_next_plan_naming_the_brokers_id() -> None:
    order = planned(1, 4)
    journal = started(order)
    for record in route("CancelSent", order):
        add(journal, record)
    with pytest.raises(Halt, match="the broker's b1, is not settled, so no plan is made"):
        _no_cancel_pending(journal.view())


def test_the_page_keeps_each_leg_and_the_step_whatever_the_rest_says() -> None:
    legs = (
        f"The plan's orders stand so: {FIRST} to buy 3 GLD is CancelSent, the broker's sim-o-1; "
        f"{SECOND} to sell 5 USO is Rejected. If the broker's site shows sim-o-1 working, cancel "
        "it there before 20:50 UTC; the platform does not resend"
    )
    alarm = LEGS_STAND(f"{legs}. {'x' * PAGE_BYTES}", scope=FIRST)
    page = page_of("paper", "execution", alarm)
    assert len(page.body.encode()) <= PAGE_BYTES
    assert legs in page.body


def test_a_fake_broker_refuses_a_cancel_with_no_cancel_entry_stored() -> None:
    store = Memory()
    journal = Journal(store, PAPER, "0" * 32)
    broker = FakeBroker(lambda: store.blobs, PAPER, AT)
    with pytest.raises(Refused, match="has no cancel entry stored"):
        broker.cancel("b1")
    broker.take_refusals()
    assert journal.view().through.seq == 0
