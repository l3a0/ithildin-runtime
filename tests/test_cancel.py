"""#149: a cancel journaled first, settled from its answer or one lookup, and a pair kept whole.

Every figure is made up. The pair cases run through the real `SendStage` over the
simulated broker, whose second leg the broker rejects, so the first goes alone and
the stage cancels it. The rest read one rule at a time.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from ithildinruntime.adapters.ntfy import PAGE_BYTES, page_of
from ithildinruntime.core import (
    Ack,
    BrokerOrder,
    BrokerState,
    BrokerUnavailable,
    Halt,
    Mode,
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
from ithildinruntime.core.broker_step import NO_SITE
from ithildinruntime.execution.alarms import LEGS_STAND
from ithildinruntime.execution.brokers.faults import CancelFault, Faults, OrderFault
from ithildinruntime.execution.brokers.simulated import SimulatedBroker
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
from tests.support import gates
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
from tests.support.send_world import CHAN, SendWorld, strategy
from tests.support.sim_world import ACCOUNT, FULL, GLD, USO, after, close_of
from tests.support.watched_broker import watch_cancels

DAYS = [FULL, after(FULL), after(FULL, 2)]
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(DAYS)}, USO: {day: 20 for day in DAYS}}
PAIR = {CHAN: {GLD: 3, USO: -5}}
TWO = "two"
FIRST, SECOND = order_id(CHAN, close_of(FULL), 1), order_id(CHAN, close_of(FULL), 2)
CUTOFF = "The platform's cancel cutoff is 2026-11-03 20:50 UTC"
CANCEL = "cancel each one still open at once"


def step_of(*names: str, unanswered: tuple[str, ...] = ()) -> str:
    """The step at the broker a leg page gives for the legs `names`, with the cutoff.

    It copies the code's own words, so it catches a change to them and not a
    wrong rule. The rule is argued in `core/broker_step.py`'s module docstring.
    `unanswered` names each leg whose cancel has no answer.
    """
    opened = (
        f"On the broker's site, {' and '.join(names)} each count as open where the site lists it "
        "and does not show it fully filled, cancelled, rejected or expired, so a leg partly filled "
        "is open and one it does not list is neither open nor filled. "
    )
    if unanswered:
        return (
            f"{opened}The platform sent or tried to send a cancel of {' and '.join(unanswered)}, "
            "and this page holds no answer to it, so the broker may still act on it. Where the "
            "site shows any leg of the pair fully filled, leave the rest to fill and take no step "
            "there. Otherwise cancel each one still open at once, "
            f"since the platform does not resend. {CUTOFF}"
        )
    return (
        f"{opened}Where every one is open or fully filled and none has a cancel pending, the pair "
        "is whole and needs no step there. Otherwise cancel each one still open at once, since "
        f"the platform does not resend. {CUTOFF}"
    )


def legs_of(first: str = FIRST, second: str = SECOND) -> tuple[str, str]:
    """The pair's two legs as a step names them, by the ids given."""
    return f"{first} to buy 3 GLD", f"{second} to sell 5 USO"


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
    assert step_of(*legs_of("sim-o-1")) in page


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
    assert CANCEL in page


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
    # The leg nothing watches gets the step that removes it, and the page names what stands.
    page = made.alarms.sent[-1]
    assert f"{FIRST} to buy 3 GLD is Acknowledged, the broker's sim-o-1" in page
    # The path stopped the cancel before the broker's call, so the pair's own rule holds.
    assert step_of(*legs_of("sim-o-1")) in page
    assert "the journal could not be read" not in page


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
    return OrderRecord(intent, 3, state, "b-1", Decimal(filled), (), close_of(FULL), None, None)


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
    "an answer of exactly the limit": (
        _ack(A, _copy(ORDER, state=S.CANCELLED), b"x" * RAW_LIMIT),
        CancelledEntry,
        NO,
        0,
    ),
    "an answer under another broker's id": (
        Ack(A, "b-2", _copy(ORDER, state=S.CANCELLED), b"{}", AT),
        CancelAnswerEntry,
        "contradicts",
        0,
    ),
}


# What a lookup must show for the kill switch to send a lost cancel again, #310 item 4.
WORKING = {"accepted, a working copy"}


@pytest.mark.parametrize("case", CASES)
def test_only_an_accepted_working_copy_lets_a_lost_cancel_go_again(case: str) -> None:
    """A pending copy, a refusal, no copy and every other answer send no repeat.

    The lookup halts first on an answer that contradicts the journal, as `_lookup` does,
    so only an answer that neither halts nor is lost is asked.
    """
    from ithildinruntime.execution.order_path import _working

    ack = CASES[case][0]
    judged = cancel_entry(FIRST, ORDER, 9, ack, None, AT, lookup=True)
    goes = judged.halt is None and not judged.lost and _working(ack)
    assert goes is (case in WORKING)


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


def test_the_reason_keeps_the_step_and_the_page_names_no_leg() -> None:
    made = stranded(CancelFault.LOSE_REQUEST)
    made.send_attempt()
    # The step the code itself wrote leads the reason, which the host's journal keeps whole.
    said = made.alarms.sent[-1].removeprefix(f"account {ACCOUNT}: ")
    step = said[: said.index(CUTOFF) + len(CUTOFF)]
    # The cancel was lost before it reached the broker, so it has no answer.
    assert step == step_of(*legs_of("sim-o-1"), unanswered=("sim-o-1",))
    assert said[len(step) :].startswith(". The plan's orders stand so:")
    # A page leaves the platform, so it carries the kind's row and none of the legs.
    page = page_of("paper", "execution", LEGS_STAND(said, scope=FIRST))
    assert len(page.body.encode()) <= PAGE_BYTES
    assert page.body.startswith(f"paper execution: {LEGS_STAND.row}. {LEGS_STAND.step}\n")
    for named in ("sim-o-1", FIRST, GLD, USO, CUTOFF):
        assert named not in page.body and named not in page.title


def test_a_fake_broker_refuses_a_cancel_with_no_cancel_entry_stored() -> None:
    store = Memory()
    journal = Journal(store, PAPER, "0" * 32)
    broker = FakeBroker(lambda: store.blobs, PAPER, AT)
    with pytest.raises(Refused, match="has no cancel entry stored"):
        broker.cancel("b1")
    broker.take_refusals()
    assert journal.view().through.seq == 0


# What a mutant of round 1 of the review left standing


def test_a_cancel_whose_lease_is_lost_before_the_brokers_call_is_never_sent(monkeypatch) -> None:
    made = stranded()
    calls = watch_cancels(monkeypatch)
    lease = account_lease_key(ACCOUNT)
    taken = []

    def after(number: int, op: str, key: str) -> None:
        # Another handler rewrites the lease once the cancel's entry is stored.
        if not taken and op == "create" and made.kinds()[-1:] == ["cancel"]:
            taken.append(key)
            held = json.loads(made.store.blobs[lease])
            made.store.put(lease, json.dumps({**held, "handler": "another-handler"}).encode())

    made.store.after = after
    result = made.send_attempt()
    assert taken and calls == []
    assert made.states()[FIRST] == "CancelSent"
    assert kinds(made)[-2:] == ["cancel", "cancel_answer"]
    assert "was not sent" in made.rows()[-1]["body"]["reason"]
    assert f"the cancel of {FIRST} was not sent" in result.halt.reason


def test_the_pair_cancel_touches_only_the_failing_strategys_legs(monkeypatch) -> None:
    at = close_of(FULL)
    rejected = order_id(TWO, at, 4)
    made = SendWorld(
        CLOSES,
        strategies=(strategy(), strategy(TWO)),
        others=(gates.constraints(strategy=TWO),),
        faults=Faults(orders={rejected: OrderFault.REJECT}),
    )
    made.ready(at, {**PAIR, TWO: {GLD: 2, USO: -1}})
    calls = watch_cancels(monkeypatch)
    made.send_attempt()
    assert made.states() == {
        order_id(CHAN, at, 1): "Acknowledged",
        order_id(CHAN, at, 2): "Acknowledged",
        order_id(TWO, at, 3): "Cancelled",
        rejected: "Rejected",
    }
    assert len(calls) == 1
    # The other strategy's pair is whole and the failing one's leg is cancelled, so no step names
    # a leg to cancel by hand.
    assert CANCEL not in made.alarms.sent[-1]


def test_a_cancel_left_unsettled_halts_the_next_plan_before_any_order(monkeypatch) -> None:
    faults = Faults(
        orders={SECOND: OrderFault.REJECT, FIRST: OrderFault.FILL_NONE},
        cancels={FIRST: CancelFault.LOSE_REQUEST},
    )
    made = SendWorld(CLOSES, faults=faults)
    made.ready(close_of(FULL), PAIR)
    made.send_attempt()
    # The broker still lists the order working the next day, so nothing settles the cancel.
    (listed,) = [o for o in made.broker().open_orders().orders if o.client_order_id == FIRST]
    real = SimulatedBroker.open_orders

    def open_orders(self):
        read = real(self)
        return replace(read, orders=(*read.orders, listed))

    monkeypatch.setattr(SimulatedBroker, "open_orders", open_orders)
    made.ready(close_of(DAYS[1]), PAIR)
    before = len(made.kinds())
    result = made.send_attempt()
    assert f"the cancel of {FIRST}, the broker's sim-o-1, is not settled" in result.halt.reason
    assert "decision" not in made.kinds()[before:]
    assert made.submits() == [FIRST]


def test_the_next_recover_settles_a_cancel_whose_answer_and_lookup_were_both_lost(
    monkeypatch,
) -> None:
    made = stranded(CancelFault.LOSE_ANSWER)
    calls = watch_cancels(monkeypatch)
    real = SimulatedBroker.lookup

    def lookup(self, broker_order_id):
        raise BrokerUnavailable("lookup", TimeoutError)

    monkeypatch.setattr(SimulatedBroker, "lookup", lookup)
    made.send_attempt()
    assert made.states()[FIRST] == "CancelSent"
    monkeypatch.setattr(SimulatedBroker, "lookup", real)
    # The next decision's recover finds the order gone from the broker's list and looks it up,
    # storing the answer before it is judged.
    made.ready(close_of(DAYS[1]), PAIR)
    assert made.states()[FIRST] == "Cancelled"
    assert kinds(made)[-2:] == ["cancel_answer", "cancelled"]
    lookups = [r.ref.key for r in made.view().reads.values() if "lookup-" in r.ref.key]
    assert any("/execution/recover/lookup-" in key for key in lookups), lookups
    assert len(calls) == 1


def test_the_page_names_a_sell_leg_by_its_side_and_size(monkeypatch) -> None:
    made = stranded()
    made.send_attempt()
    assert f"{SECOND} to sell 5 USO is Rejected" in made.alarms.sent[-1]


def test_a_cancel_that_raises_joins_the_stages_halt_and_the_page_still_goes(monkeypatch) -> None:
    from ithildinruntime.execution.order_path import OrderPath

    made = stranded()

    def cancel(self, *args, **kwargs):
        raise RuntimeError("the vendor's own words")

    monkeypatch.setattr(OrderPath, "cancel", cancel)
    result = made.send_attempt()
    assert f"the cancel of {FIRST} raised RuntimeError" in result.halt.reason
    # It joins the stage's own reason rather than replacing it.
    assert f"the order {SECOND} is Rejected" in result.halt.reason
    assert "the vendor's own words" not in result.halt.reason
    assert step_of(*legs_of("sim-o-1")) in made.alarms.sent[-1]


@pytest.mark.parametrize("end", ["Filled", "Expired"])
def test_a_refusal_that_reaches_the_journal_after_the_order_ended_moves_nothing(end: str) -> None:
    from tests.support.journals import cancel_refused, expired, fill, filled

    order = planned(1, 4)
    journal = started(order)
    for record in route("CancelSent", order):
        add(journal, record)
    asked = journal.view().orders[order.client_order_id].entries[-1].seq
    if end == "Filled":
        add(journal, filled(fill("b1-f1", "b1", 4)))
    else:
        add(journal, expired(order.client_order_id, 0))
    add(journal, cancel_refused(order.client_order_id, asked))
    assert journal.view().orders[order.client_order_id].state.value == end


@pytest.mark.parametrize("fails", ["the list's read", "the list's store"])
def test_a_takeover_that_fails_stops_no_cancel_and_stays_owed(fails: str, monkeypatch) -> None:
    made = stranded()
    calls = watch_cancels(monkeypatch)
    lease = account_lease_key(ACCOUNT)
    dropped = []

    def before(number: int, op: str, key: str) -> None:
        if not dropped and made.kinds()[-1:] == ["rejected"] and lease in made.store.blobs:
            if key != lease:
                dropped.append(key)
                made.store.drop(lease)
        if fails == "the list's store" and op == "create" and "/execution/takeovers/" in key:
            raise StoreUnavailable(key, "the store's own text")

    if fails == "the list's read":

        def orders(self, since):
            raise BrokerUnavailable("orders", TimeoutError)

        monkeypatch.setattr(SimulatedBroker, "orders", orders)
    made.store.before = before
    result = made.send_attempt()
    assert dropped and len(calls) == 1
    assert made.states()[FIRST] == "Cancelled"
    assert "takeover" not in made.kinds()
    # The takeover stays owed, so the next take journals it.
    assert json.loads(made.store.blobs[lease])["owed"] is True
    assert "the takeover of the account's lease failed" in result.halt.reason


def test_a_lookup_that_is_refused_halts_and_keeps_the_order_cancel_sent() -> None:
    judged = cancel_entry(FIRST, ORDER, 9, _ack(R, _copy(ORDER)), None, AT, lookup=True)
    assert type(judged.record) is CancelAnswerEntry
    assert judged.halt is not None and "whether the cancel landed is unknown" in judged.halt
    assert "is refused" in judged.said
    # A refused lookup whose copy shows the order closed still settles the cancel.
    closed = _ack(R, _copy(ORDER, state=S.CANCELLED))
    assert (
        type(cancel_entry(FIRST, ORDER, 9, closed, None, AT, lookup=True).record) is CancelledEntry
    )


@pytest.mark.parametrize(
    ("entry", "refused"),
    [
        (lambda name, at: cancel(name, "b1", 2, 3), "is attempt 2 to cancel"),
        (lambda name, at: cancel(name, "b1", 1, at), "as its cause, no entry before it"),
        (lambda name, at: cancel(name, "b2", 1, 3), "not the one the journal acknowledged"),
    ],
    ids=["a second first attempt", "itself as its cause", "another broker's id"],
)
def test_the_fold_refuses_a_cancel_that_does_not_fit_its_order(entry, refused: str) -> None:
    order = planned(1, 4)
    journal = started(order)
    for record in route("Acknowledged", order):
        add(journal, record)
    nxt = journal.view().through.seq + 1
    with pytest.raises(Halt, match=refused):
        journal.record(journal.view(), entry(order.client_order_id, nxt), close_of(FULL))
    # One below its own number is a cause the journal holds.
    journal.record(journal.view(), cancel(order.client_order_id, "b1", 1, nxt - 1), close_of(FULL))


def test_the_fold_refuses_a_confirmation_whose_fills_are_not_the_journals() -> None:
    from tests.support.journals import cancelled

    order = planned(1, 4)
    journal = started(order)
    for record in route("CancelSent", order):
        add(journal, record)
    asked = journal.view().orders[order.client_order_id].entries[-1].seq
    with pytest.raises(Halt, match="was cancelled with 1 filled, and its fills come to 0"):
        journal.record(journal.view(), cancelled(order.client_order_id, asked, 1), close_of(FULL))


def test_an_outage_at_an_abandon_still_pages_each_leg_and_the_step() -> None:
    at = close_of(FULL)
    made = SendWorld(
        CLOSES,
        strategies=(strategy(), strategy(TWO)),
        others=(gates.constraints(strategy=TWO),),
        faults=Faults(orders={SECOND: OrderFault.REJECT}),
    )
    made.ready(at, {**PAIR, TWO: {GLD: 2, USO: -1}})

    def before(number: int, op: str, key: str) -> None:
        # The journal stops taking writes once the second leg is rejected, so the abandons of
        # the other strategy's orders fail first.
        if op == "create" and key.startswith("journal/") and made.kinds()[-1:] == ["rejected"]:
            raise StoreUnavailable(key, "the store's own text")

    made.store.before = before
    made.send_attempt()
    page = made.alarms.sent[-1]
    assert f"{FIRST} to buy 3 GLD is Acknowledged, the broker's sim-o-1" in page
    assert f"{SECOND} to sell 5 USO is Rejected" in page
    assert "as the journal last read them, before a later read or write failed" in page
    assert step_of(*legs_of("sim-o-1")) in page


def test_a_settle_that_raises_joins_the_halt_and_the_leg_alone_is_cancelled(monkeypatch) -> None:
    from ithildinruntime.execution.order_path import OrderPath

    faults = Faults(orders={SECOND: OrderFault.LOSE_ANSWER})
    made = SendWorld(CLOSES, faults=faults)
    made.ready(close_of(FULL), PAIR)
    calls = watch_cancels(monkeypatch)

    def settle(self, *args, **kwargs):
        raise RuntimeError("the vendor's own words")

    monkeypatch.setattr(OrderPath, "settle", settle)
    result = made.send_attempt()
    assert f"the settle of {SECOND} raised RuntimeError" in result.halt.reason
    # The partner stays in doubt, so it reads as not accepted, and the first leg is cancelled.
    assert len(calls) == 1 and made.states()[FIRST] == "Cancelled"
    # The cancel may have left the leg in doubt alone, so the page names it by its id.
    assert step_of(*legs_of("sim-o-1")) in made.alarms.sent[-1]


def test_a_takeover_whose_rewrite_finds_another_handler_stops_the_cancel(monkeypatch) -> None:
    from ithildinruntime.execution.lease import AccountLease, LeaseLost

    made = stranded()
    calls = watch_cancels(monkeypatch)
    lease = account_lease_key(ACCOUNT)
    dropped = []

    def before(number: int, op: str, key: str) -> None:
        if not dropped and made.kinds()[-1:] == ["rejected"] and lease in made.store.blobs:
            if key != lease:
                dropped.append(key)
                made.store.drop(lease)

    def settled(self, held, tries):
        raise LeaseLost("another handler rewrote the lease")

    made.store.before = before
    monkeypatch.setattr(AccountLease, "settled", settled)
    result = made.send_attempt()
    assert dropped and calls == []
    assert "cancel" not in kinds(made)
    assert made.states()[FIRST] == "Acknowledged"
    assert "another handler" in result.halt.reason


def test_a_lookup_the_broker_refuses_is_journaled_with_its_bytes_and_halts(monkeypatch) -> None:
    made = stranded(CancelFault.LOSE_ANSWER)
    calls = watch_cancels(monkeypatch)

    def lookup(self, broker_order_id):
        working = BrokerOrder(
            broker_order_id, FIRST, GLD, Decimal(3), Decimal(0), OrderType.MARKET_ON_CLOSE,
            TimeInForce.CLS, BrokerState.WORKING, close_of(FULL),
        )  # fmt: skip
        return Ack(Outcome.REJECTED, broker_order_id, working, b'{"refused":1}', close_of(FULL))

    monkeypatch.setattr(SimulatedBroker, "lookup", lookup)
    result = made.send_attempt()
    assert len(calls) == 1
    assert made.states()[FIRST] == "CancelSent"
    assert kinds(made)[-2:] == ["cancel_answer", "cancel_answer"]
    assert made.rows()[-1]["body"]["raw"] is not None
    assert "is refused" in result.halt.reason
    assert "whether the cancel landed is unknown" in result.halt.reason
    (stored,) = [r.ref.key for r in made.view().reads.values() if "/send/lookup-" in r.ref.key]
    assert f"The broker's answer is stored at {stored}" in result.halt.reason
    assert any("/execution/send/lookup-" in r.ref.key for r in made.view().reads.values())


@pytest.mark.parametrize(
    ("copy", "kind"),
    [
        (_copy(ORDER, state=S.EXPIRED), ExpiredEntry),
        (_copy(ORDER, state=S.FILLED, filled=Decimal(3)), CancelAnswerEntry),
        (_copy(ORDER, state=S.PENDING_CANCEL), CancelAnswerEntry),
        (_copy(ORDER, state=S.CANCELLED, filled=Decimal(1)), CancelAnswerEntry),
    ],
    ids=["expired", "filled", "pending", "cancelled with other fills"],
)
def test_a_refused_lookup_whose_copy_is_not_working_is_judged_by_the_copy(copy, kind) -> None:
    judged = cancel_entry(FIRST, ORDER, 9, _ack(R, copy), None, AT, lookup=True)
    assert type(judged.record) is kind and judged.halt is None


def test_an_outage_at_a_cancels_own_write_pages_each_leg_as_last_read(monkeypatch) -> None:
    made = stranded(CancelFault.LOSE_ANSWER)
    calls = watch_cancels(monkeypatch)

    def before(number: int, op: str, key: str) -> None:
        # The cancel lands and its answer is lost, then the store refuses its lookup's capture.
        if op == "create" and "/execution/send/lookup-" in key:
            raise StoreUnavailable(key, "the store's own text")

    made.store.before = before
    made.send_attempt()
    page = made.alarms.sent[-1]
    assert len(calls) == 1
    assert "as the journal last read them, before a later read or write failed" in page
    # The cancel went out after the last read, so the step counts it as one with no answer.
    assert step_of(*legs_of("sim-o-1"), unanswered=("sim-o-1",)) in page


def test_a_one_order_plan_in_doubt_gets_no_step_at_the_broker() -> None:
    made = SendWorld(CLOSES, faults=Faults(orders={FIRST: OrderFault.LOSE_ANSWER}))
    made.ready(close_of(FULL), {CHAN: {GLD: 3}})
    made.send_attempt()
    # Nothing is left alone, and the order's own deadline settles it.
    assert CANCEL not in made.alarms.sent[-1]


def test_a_pair_that_settles_whole_gets_no_step_at_the_broker(monkeypatch) -> None:
    made = SendWorld(CLOSES, faults=Faults(orders={SECOND: OrderFault.LOSE_ANSWER}))
    made.ready(close_of(FULL), PAIR)
    calls = watch_cancels(monkeypatch)
    made.send_attempt()
    assert calls == [] and made.states() == {FIRST: "Acknowledged", SECOND: "Acknowledged"}
    assert CANCEL not in made.alarms.sent[-1]


def test_a_refused_lookup_with_no_copy_says_whether_the_cancel_landed_is_unknown() -> None:
    judged = cancel_entry(FIRST, ORDER, 9, Ack(R, None, None, b"{}", AT), None, AT, lookup=True)
    assert type(judged.record) is CancelAnswerEntry
    assert judged.halt is not None and "whether the cancel landed is unknown" in judged.halt
    assert "contradicts the journal" not in judged.halt


def _unread_after(monkeypatch, made: SendWorld, name: str) -> None:
    """Refuse every read and write of the journal once the broker has answered `name`."""
    from tests.support.watched_broker import watch_submits

    def refuse(intent) -> None:
        if intent.client_order_id == name:
            made.store.refuse(("*", "journal/"))

    watch_submits(monkeypatch, after=refuse)


def test_a_page_with_no_read_after_both_legs_went_gives_the_rule_for_a_pair_left_alone(
    monkeypatch,
) -> None:
    """Both legs may be at the broker, so the step cancels only where it holds some, not all."""
    made = SendWorld(CLOSES)
    made.ready(close_of(FULL), PAIR)
    calls = watch_cancels(monkeypatch)
    _unread_after(monkeypatch, made, SECOND)
    made.send_attempt()
    page = made.alarms.sent[-1]
    assert made.submits() == [FIRST, SECOND]
    assert calls == [] and f"{SECOND} not known, since the journal could not be read" in page
    assert step_of(*legs_of()) in page


def test_a_page_with_no_read_names_a_first_leg_whose_partner_was_never_sent(monkeypatch) -> None:
    """The first leg may be at the broker and the second never went, so it may stand alone."""
    made = SendWorld(CLOSES)
    made.ready(close_of(FULL), PAIR)
    _unread_after(monkeypatch, made, FIRST)
    made.send_attempt()
    page = made.alarms.sent[-1]
    assert made.submits() == [FIRST]
    assert f"{FIRST} not known, {SECOND} not sent, since the journal could not be read" in page
    assert step_of(*legs_of()) in page


@pytest.mark.parametrize("mode", [Mode.PAPER, Mode.SHADOW])
def test_a_leg_page_names_no_site_on_shadow_and_the_brokers_step_elsewhere(
    monkeypatch, mode: Mode
) -> None:
    """Shadow's simulated broker has no site, so the step at the broker gives way to `NO_SITE`."""
    made = SendWorld(CLOSES, mode=mode)
    made.ready(close_of(FULL), PAIR)
    _unread_after(monkeypatch, made, FIRST)
    made.send_attempt()
    page = made.alarms.sent[-1]
    assert f"{FIRST} not known, {SECOND} not sent, since the journal could not be read" in page
    if mode is Mode.SHADOW:
        shown = NO_SITE[0].upper() + NO_SITE[1:]
        assert f"{shown}. The plan's orders stand so" in page
        assert "On the broker's site" not in page
    else:
        assert step_of(*legs_of()) in page
        assert NO_SITE[1:] not in page


def test_a_one_order_plan_with_no_read_gets_no_step_at_the_broker(monkeypatch) -> None:
    made = SendWorld(CLOSES)
    made.ready(close_of(FULL), {CHAN: {GLD: 3}})
    _unread_after(monkeypatch, made, FIRST)
    made.send_attempt()
    page = made.alarms.sent[-1]
    assert f"{FIRST} not known, since the journal could not be read" in page
    assert "at once" not in page


def test_a_page_with_no_read_names_only_the_failing_strategys_legs(monkeypatch) -> None:
    """The other strategy's pair went whole, so the step at the broker leaves it out."""
    at = close_of(FULL)
    third, fourth = order_id(TWO, at, 3), order_id(TWO, at, 4)
    made = SendWorld(
        CLOSES,
        strategies=(strategy(), strategy(TWO)),
        others=(gates.constraints(strategy=TWO),),
    )
    made.ready(at, {**PAIR, TWO: {GLD: 2, USO: -1}})
    _unread_after(monkeypatch, made, third)
    made.send_attempt()
    page = made.alarms.sent[-1]
    assert made.submits() == [FIRST, SECOND, third]
    assert step_of(f"{third} to buy 2 GLD", f"{fourth} to sell 1 USO") in page
    named = page[page.index("On the broker's site") : page.index(CUTOFF)]
    assert FIRST not in named and SECOND not in named


def test_a_page_with_no_read_names_a_rejected_leg_by_its_state(monkeypatch) -> None:
    """The broker's answer said the second leg is rejected, so the page says so, not unknown."""
    from ithildinruntime.execution.send import SendStage

    made = stranded()
    monkeypatch.setattr(SendStage, "_read", lambda self, said, report: None)
    made.send_attempt()
    page = made.alarms.sent[-1]
    assert f"the order {SECOND} is Rejected" in page
    assert f"{FIRST} acknowledged, {SECOND} Rejected, since the journal could not be read" in page
    # A rejected order still shows on the broker's site, so the step names the statuses.
    assert step_of(*legs_of()) in page


def test_a_page_from_an_earlier_read_gives_the_rule_where_both_legs_may_be_whole(
    monkeypatch,
) -> None:
    """The settle of the leg in doubt fails, so the page names both legs as last read."""
    made = SendWorld(CLOSES, faults=Faults(orders={SECOND: OrderFault.LOSE_ANSWER}))
    made.ready(close_of(FULL), PAIR)
    calls = watch_cancels(monkeypatch)

    def before(number: int, op: str, key: str) -> None:
        if op == "create" and "/execution/send/lookup-" in key:
            raise StoreUnavailable(key, "the store's own text")

    made.store.before = before
    made.send_attempt()
    page = made.alarms.sent[-1]
    assert calls == [] and made.submits() == [FIRST, SECOND]
    assert "as the journal last read them, before a later read or write failed" in page
    # The broker may hold the pair whole, so the step cancels only where it does not.
    assert step_of(*legs_of("sim-o-1")) in page


def test_a_page_with_no_read_gives_no_step_where_the_broker_rejected_the_first_leg(
    monkeypatch,
) -> None:
    """No leg went, so nothing is at the broker for a person to cancel."""
    from ithildinruntime.execution.send import SendStage

    made = SendWorld(CLOSES, faults=Faults(orders={FIRST: OrderFault.REJECT}))
    made.ready(close_of(FULL), PAIR)
    monkeypatch.setattr(SendStage, "_read", lambda self, said, report: None)
    made.send_attempt()
    page = made.alarms.sent[-1]
    assert f"{FIRST} Rejected" in page and CANCEL not in page


def test_a_page_after_the_paths_outage_on_the_first_leg_gives_no_step(monkeypatch) -> None:
    """The path raises an `Outage` only before the broker's call, so no leg is at the broker."""
    from ithildinruntime.execution.order_path import OrderPath, Outage

    made = SendWorld(CLOSES)
    made.ready(close_of(FULL), PAIR)

    def send(self, name, **kwargs):
        raise Outage("the store's own text")

    monkeypatch.setattr(OrderPath, "send", send)
    made.send_attempt()
    page = made.alarms.sent[-1]
    assert f"{FIRST} not sent, {SECOND} not sent, since a store stopped answering" in page
    assert CANCEL not in page


def test_a_page_with_no_read_gives_the_step_for_a_first_leg_the_path_calls_lost(
    monkeypatch,
) -> None:
    """A lost order's sending is unproved, so it may be working at the broker alone."""
    from ithildinruntime.execution.order_path import OrderPath
    from ithildinruntime.execution.send import SendStage

    made = SendWorld(CLOSES)
    made.ready(close_of(FULL), PAIR)
    monkeypatch.setattr(OrderPath, "send", lambda self, name, **kw: OrderState.LOST)
    monkeypatch.setattr(SendStage, "_read", lambda self, said, report: None)
    made.send_attempt()
    page = made.alarms.sent[-1]
    assert f"{FIRST} Lost" in page
    assert step_of(*legs_of()) in page


@pytest.mark.parametrize(
    ("fault", "raised", "ended", "unanswered"),
    [
        (None, None, "Cancelled", ()),
        (CancelFault.LOSE_REQUEST, None, "CancelSent", ("sim-o-1",)),
        (None, Halt("the cancel's answer was not stored"), "Cancelled", ("sim-o-1",)),
        (None, RuntimeError("the vendor's own words"), "Cancelled", ("sim-o-1",)),
    ],
    ids=[
        "a confirmed cancel is an answer",
        "a cancel still CancelSent has none",
        "a halt after the call leaves it unknown",
        "an error after the call leaves it unknown",
    ],
)
def test_a_cancel_whose_read_back_fails_counts_only_while_the_page_holds_no_answer(
    monkeypatch,
    fault: CancelFault | None,
    raised: Exception | None,
    ended: str,
    unanswered: tuple[str, ...],
) -> None:
    """The cancel went out, then the journal could not be read, so the page names it from before.

    Where the call raised after the broker answered, the journal holds the answer and this call
    does not, so the page counts the cancel as one it holds no answer to.
    """
    from ithildinruntime.execution.order_path import OrderPath
    from ithildinruntime.execution.send import SendStage

    made = stranded(fault)
    calls = watch_cancels(monkeypatch)
    real_read, real_cancel = SendStage._read, OrderPath.cancel

    def read(self, said, report):
        if len(calls) == 1:
            said.append("the journal could not be read back")
            return None
        return real_read(self, said, report)

    def cancel(self, *args, **kwargs):
        outcome = real_cancel(self, *args, **kwargs)
        if raised is not None:
            raise raised
        return outcome

    monkeypatch.setattr(SendStage, "_read", read)
    monkeypatch.setattr(OrderPath, "cancel", cancel)
    made.send_attempt()
    page = made.alarms.sent[-1]
    assert len(calls) == 1 and made.states()[FIRST] == ended
    assert "as the journal last read them, before a later read or write failed" in page
    assert step_of(*legs_of("sim-o-1"), unanswered=unanswered) in page
