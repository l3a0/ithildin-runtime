"""The parts of the replay of a shadow decision that run without a replay (#390).

`tests/test_replay.py` runs whole replays on test 1's run. These tests hold
the parts of it that a whole replay reaches only through a contrived run:

1. which record of shadow's explains which difference, and the bound on when
   a record stands;
2. a difference in the gate's verdicts;
3. the replay folder's size limit and its faults;
4. the stored broker's answers;
5. the worker's refusal of a stored broker outside shadow, and where the
   monitoring worker builds a replayer.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.adapters import FolderStore, HistoryClock
from ithildinruntime.core import (
    AccountRead,
    AccountSettings,
    Ack,
    BlobRef,
    BrokerUnavailable,
    CashRead,
    FillsRead,
    InstrumentId,
    JournalEntry,
    Mode,
    OrderIntent,
    OrderLookup,
    OrdersRead,
    OrderType,
    Outcome,
    PositionsRead,
    ReceivedPage,
    RecordsRead,
    StoreUnavailable,
    TimeInForce,
    load_sessions,
)
from ithildinruntime.journal import (
    AbandonedEntry,
    ClearEntry,
    GateAnswer,
    HoldEntry,
    OutsideFillEntry,
    Record,
    StopClearedEntry,
    StopFiredEntry,
    StrategyOffEntry,
    StrategyOnEntry,
    SwitchClearEntry,
    SwitchPullEntry,
    TakeoverEntry,
    UnmatchedOrderEntry,
)
from ithildinruntime.monitoring import Compared
from ithildinruntime.monitoring.replay import (
    _bound,
    _Difference,
    _explaining,
    _fuller,
    _halts_differ,
    _orders_differ,
    _plan_differs,
    _Shadow,
    _Side,
    _verdict,
    _verdicts_differ,
)
from ithildinruntime.runtime.execution_worker import StoredAnswers, StoredBrokers
from ithildinruntime.runtime.replay import PAGE, _Bounded, read_by_send

# A decision at 20:00 UTC on a Monday the market is open, and its session's close.
AT = datetime(2026, 11, 2, 20, 0, tzinfo=UTC)
CLOSE = load_sessions().opened_by(AT).close
SEND = "execution/send"
BY = "arn:aws:sts::000000000000:assumed-role/owner/session"
ONE = f"ith-chan_bollinger-{AT:%Y%m%dT%H%M%SZ}-01"
TWO = f"ith-other-{AT:%Y%m%dT%H%M%SZ}-02"
THREE = f"ith-other-{AT:%Y%m%dT%H%M%SZ}-03"


def _order(client_order_id: str, strategy: str, qty: int) -> OrderIntent:
    return OrderIntent(
        client_order_id,
        strategy,
        InstrumentId("GLD"),
        Decimal(qty),
        OrderType.MARKET,
        TimeInForce.CLS,
    )


# The three kinds of difference: shadow stopped, the replay stopped, both went on.
SHADOW_STOPPED = _Difference(
    "shadow planned 0 orders and the replay 1",
    _Side.SHADOW,
    orders=frozenset({ONE}),
    strategies=frozenset({"chan_bollinger"}),
)
REPLAY_STOPPED = _Difference(
    "shadow planned 1 orders and the replay 0",
    _Side.REPLAY,
    orders=frozenset({ONE}),
    strategies=frozenset({"chan_bollinger"}),
)
REPLAY_HALTED = _Difference("risk stored a halt on the replay alone", _Side.REPLAY, stage="risk")
SHADOW_HALTED = _Difference("send stored a halt on shadow alone", _Side.SHADOW, stage=SEND)
# A difference in an order's fields, one touching two orders, the replay's send halt and
# shadow's risk halt: the rows of 06-runtime's table each say which of these they explain.
FIELDS = _Difference(
    "qty differs",
    _Side.NEITHER,
    orders=frozenset({ONE}),
    strategies=frozenset({"chan_bollinger"}),
)
TWO_ORDERS = _Difference(
    "two orders stopped",
    _Side.SHADOW,
    orders=frozenset({ONE, TWO}),
    strategies=frozenset({"chan_bollinger", "other"}),
)
REPLAY_SEND_HALTED = _Difference("send halted on the replay alone", _Side.REPLAY, stage=SEND)
RISK_HALTED = _Difference("risk stored a halt on shadow alone", _Side.SHADOW, stage="risk")
MODEL_HALTED = _Difference(
    "alpha/chan_bollinger stored a halt on shadow alone", _Side.SHADOW, stage="alpha/chan_bollinger"
)


def shadow(*records: tuple[datetime, Record]) -> _Shadow:
    """Shadow's journal of `records`, each built at its time, numbered from 1."""
    return _Shadow(
        tuple(
            (JournalEntry(seq, 1, at, {}, ""), record)
            for seq, (at, record) in enumerate(records, 1)
        )
    )


def explained(
    found: _Shadow,
    difference: _Difference,
    send: tuple[str | None, str | None] = (None, None),
) -> list[str]:
    """What explains `difference` among the records of `found` standing at `AT`."""
    halts = {SEND: send, "risk": ("risk's", None)}
    standing = _explaining(found, AT, CLOSE, SEND, halts)
    return [one.said for one in standing if one.explains(difference)]


BEFORE = AT - timedelta(hours=1)
DURING = AT + timedelta(minutes=1)
FIRING = "execution-book_differs-20261102T190000Z-1"
PULLED = AT - timedelta(hours=2)
STOP = StopFiredEntry("stop-1", None, None, None, None, "the loss passed its limit")
TAKEOVER = TakeoverEntry("t", 2, None, None, AT, BlobRef("orders.json", "0" * 64), ())
OUTSIDE = UnmatchedOrderEntry(None, 3, "an order no ack mapped")  # type: ignore[arg-type]
CONFIRMED = OutsideFillEntry((3,), "chan_bollinger", "broker", 4, "0" * 64, "a trade", BY)


# 1. Which record explains which difference


@pytest.mark.parametrize(
    ("standing", "cleared"),
    [
        (HoldEntry(FIRING, "the book differs"), ClearEntry(FIRING, None, "put right", BY)),
        (
            SwitchPullEntry('"p"', PULLED, "a drill", BY),
            SwitchClearEntry('"p"', PULLED, "done", BY),
        ),
        (STOP, StopClearedEntry(1, "looked at", BY)),
    ],
    ids=["hold", "switch pull", "loss stop"],
)
def test_a_record_that_stops_shadow_explains_where_shadow_stopped_until_cleared(
    standing: Record, cleared: Record
) -> None:
    alone = shadow((BEFORE, standing))
    assert len(explained(alone, SHADOW_STOPPED)) == 1
    assert len(explained(alone, SHADOW_HALTED)) == 1
    # A record that stops shadow causes nothing where the replay stopped and shadow went on.
    assert explained(alone, REPLAY_STOPPED) == []
    assert explained(alone, REPLAY_HALTED) == []
    # A model stage reads data alone, so no record of the journal causes its halt.
    assert explained(alone, MODEL_HALTED) == []
    assert len(explained(alone, RISK_HALTED)) == 1
    for stage in ("execution/recover", "portfolio"):
        halted = _Difference(f"{stage} stored a halt on shadow alone", _Side.SHADOW, stage=stage)
        assert len(explained(alone, halted)) == 1, stage
    # Both sides went on, so a record that stops shadow causes no difference in the fields.
    assert explained(alone, FIELDS) == []
    assert explained(shadow((BEFORE, standing), (BEFORE, cleared)), SHADOW_STOPPED) == []


def test_a_hold_journaled_after_its_own_clear_explains_nothing() -> None:
    """Recover journals the hold of a blob it finds, though a person cleared it first."""
    hold, clear = HoldEntry(FIRING, "the book differs"), ClearEntry(FIRING, None, "put right", BY)
    assert explained(shadow((BEFORE, clear), (BEFORE, hold)), SHADOW_STOPPED) == []
    other = dataclasses.replace(clear, firing="another")
    assert len(explained(shadow((BEFORE, other), (BEFORE, hold)), SHADOW_STOPPED)) == 1


def test_a_fired_stop_explains_no_close_and_a_hold_still_does() -> None:
    """A stop lets a close out, so one shadow did not send pages. A hold stops every order."""
    leg = dataclasses.replace(SHADOW_STOPPED, close=True)
    stop, hold = shadow((BEFORE, STOP)), shadow((BEFORE, HoldEntry(FIRING, "the book differs")))
    assert explained(stop, SHADOW_STOPPED) == ["the loss stop fired at entry 1"]
    assert explained(stop, leg) == []
    assert len(explained(hold, leg)) == len(explained(hold, SHADOW_STOPPED)) == 1


def test_a_strategy_off_explains_that_strategys_orders_alone_until_back_on() -> None:
    off = StrategyOffEntry("chan_bollinger", "tag", BEFORE, "a drill", BY)
    on = StrategyOnEntry("chan_bollinger", "tag", BEFORE, "back", BY)
    assert explained(shadow((BEFORE, off)), SHADOW_STOPPED) == [
        "chan_bollinger switched off at entry 1"
    ]
    # A switch-off stops shadow alone, so it causes nothing where the replay stopped.
    assert explained(shadow((BEFORE, off)), REPLAY_STOPPED) == []
    neither = _Difference("qty differs", _Side.NEITHER, strategies=frozenset({"chan_bollinger"}))
    assert explained(shadow((BEFORE, off)), neither) == []
    assert explained(shadow((BEFORE, off)), TWO_ORDERS) == []
    assert explained(shadow((BEFORE, off), (BEFORE, on)), SHADOW_STOPPED) == []
    # A second switch-off writes over the first, so the switch-on that names it ends both.
    again = dataclasses.replace(off, off="again", stored_at=BEFORE + timedelta(minutes=1))
    both = dataclasses.replace(on, off="again", stored_at=again.stored_at)
    read = (BEFORE, off), (BEFORE, again)
    assert explained(shadow(*read, (BEFORE, both)), SHADOW_STOPPED) == []
    # One journaled late, for the first, takes nothing back.
    assert explained(shadow(*read, (BEFORE, both), (BEFORE, on)), SHADOW_STOPPED) == []
    # One written after that ending stands, wherever the switch-on that ended the last one sits.
    assert explained(shadow(*read, (BEFORE, on)), SHADOW_STOPPED) == [
        "chan_bollinger switched off at entry 2"
    ]
    # A halt is no strategy's, and another strategy's switch-off explains nothing here.
    assert explained(shadow((BEFORE, off)), SHADOW_HALTED) == []
    retired = StrategyOffEntry("some_retired_strategy", "tag", BEFORE, "retired", BY)
    assert explained(shadow((BEFORE, retired)), SHADOW_STOPPED) == []


def test_a_strategy_off_from_the_decision_on_explains_where_shadow_stopped_as_a_hold_does() -> None:
    late = StrategyOffEntry("chan_bollinger", "tag", DURING, "a drill", BY)
    other = _Difference("other's order", _Side.SHADOW, strategies=frozenset({"other"}))
    assert explained(shadow((DURING, late)), SHADOW_HALTED) == [
        "chan_bollinger switched off at entry 1"
    ]
    assert explained(shadow((DURING, late)), other) == ["chan_bollinger switched off at entry 1"]
    assert explained(shadow((DURING, late)), REPLAY_STOPPED) == []
    assert explained(shadow((DURING, late)), MODEL_HALTED) == []
    # One journaled at the decision's own time is past the cut too.
    exact = StrategyOffEntry("chan_bollinger", "tag", AT, "a drill", BY)
    assert explained(shadow((AT, exact)), SHADOW_HALTED) == [
        "chan_bollinger switched off at entry 1"
    ]
    # One journaled after the cut and stamped before it, as after a clock step, is late too.
    stepped = StrategyOffEntry("chan_bollinger", "tag", BEFORE, "a drill", BY)
    hold = HoldEntry(FIRING, "the book differs")
    assert "chan_bollinger switched off at entry 2" in explained(
        shadow((DURING, hold), (BEFORE, stepped)), other
    )


@pytest.mark.parametrize(
    "record",
    [TAKEOVER, OUTSIDE, CONFIRMED],
    ids=["takeover", "broker's own order", "outside fill confirmed"],
)
def test_a_takeover_or_broker_record_from_the_decision_on_explains_all_but_a_replay_stop(
    record: Record,
) -> None:
    assert len(explained(shadow((DURING, record)), SHADOW_STOPPED)) == 1
    assert len(explained(shadow((AT, record)), SHADOW_HALTED)) == 1
    assert explained(shadow((DURING, record)), REPLAY_STOPPED) == []
    assert explained(shadow((DURING, record)), MODEL_HALTED) == []
    assert len(explained(shadow((DURING, record)), FIELDS)) == 1
    # One journaled before the decision is in the replay's journal copy too.
    assert explained(shadow((BEFORE, record)), SHADOW_STOPPED) == []
    # The journal's order says which side of the cut an entry falls, not the time it carries,
    # so one journaled after the cut and stamped before it, as after a clock step, still counts.
    stepped = shadow((DURING, HoldEntry(FIRING, "the book differs")), (BEFORE, record))
    assert len([s for s in explained(stepped, SHADOW_STOPPED) if "entry 2" in s]) == 1
    # A stage that halted on both sides for different reasons may be the replay's fault, and
    # so is a halt on the replay alone in a stage that reads the journal.
    raised = _halts_differ("risk", "risk's own halt", "risk raised KeyError")
    assert raised is not None
    assert explained(shadow((DURING, record)), raised) == []
    assert explained(shadow((DURING, record)), REPLAY_SEND_HALTED) == []


def test_a_confirmed_outside_fill_is_named_by_its_entry() -> None:
    assert explained(shadow((DURING, CONFIRMED)), SHADOW_HALTED) == ["the outside fill at entry 1"]


def test_a_halt_both_send_stages_stored_explains_a_verdict_one_side_never_gave() -> None:
    both = (SEND, "a halt on each side")
    unjudged = _verdicts_differ((), (GateAnswer(ONE, True, "c"),), {ONE: "chan_bollinger"})[0]
    assert unjudged.unjudged
    assert explained(shadow(), unjudged, both) == ["the halt shadow's send stage stored"]
    # The send stage journals its plan before either halt and asks the gate after, so its halt
    # changes no order either side planned and no verdict both sides gave.
    assert explained(shadow(), SHADOW_STOPPED, both) == []
    assert explained(shadow(), FIELDS, both) == []
    passed, refused = GateAnswer(ONE, True, "c"), GateAnswer(ONE, False, "c")
    [judged] = _verdicts_differ((refused,), (passed,), {ONE: "chan_bollinger"})
    assert not judged.unjudged and explained(shadow(), judged, both) == []
    assert explained(shadow(), REPLAY_HALTED, both) == []
    # Shadow's refusal against a replay that judged nothing is a verdict one side never gave.
    [never] = _verdicts_differ((refused,), (), {ONE: "chan_bollinger"})
    assert never.unjudged and never.side is _Side.NEITHER
    assert explained(shadow(), never, both) == ["the halt shadow's send stage stored"]
    # Where the replay judged nothing, the replay stopped, and shadow's send halt causes none.
    [mine] = _verdicts_differ((passed,), (), {ONE: "chan_bollinger"})
    assert explained(shadow(), mine, both) == []
    assert explained(shadow(), unjudged, (SEND, None)) == []
    assert explained(shadow(), unjudged, (None, SEND)) == []


def test_the_runs_halt_explains_shadows_send_halt_and_nothing_else() -> None:
    from ithildinruntime.core import HALTED_RESULT

    ours = f"{HALTED_RESULT}the journal cannot be read"
    alone = _Difference("send halted on shadow alone", _Side.SHADOW, stage=SEND)
    said = ["the run's halt, which shadow's supervisor stored"]
    assert explained(shadow(), alone, (ours, None)) == said
    assert explained(shadow(), alone, ("the snapshot is short", None)) == []
    risk = _Difference("risk halted on shadow alone", _Side.SHADOW, stage="risk")
    assert explained(shadow(), risk, (ours, None)) == []
    replay = _Difference("send halted on the replay alone", _Side.REPLAY, stage=SEND)
    assert explained(shadow(), replay, (ours, None)) == []


def test_a_quotes_age_explains_its_own_order_and_shadows_send_halt() -> None:
    from ithildinruntime.core import AGED_WORDS

    aged = AbandonedEntry(ONE, f"the order was abandoned: {AGED_WORDS} on shadow")
    assert explained(shadow((DURING, aged)), SHADOW_STOPPED) == [
        f"the quote's age that ended {ONE}"
    ]
    other = _Difference("the gate refused it", _Side.SHADOW, orders=frozenset({TWO}))
    assert explained(shadow((DURING, aged)), other) == []
    # The quote's age stops shadow alone, so the replay refusing the order is not explained.
    refused = _Difference("the replay refused it", _Side.REPLAY, orders=frozenset({ONE}))
    assert explained(shadow((DURING, aged)), refused) == []
    assert explained(shadow((DURING, aged)), TWO_ORDERS) == []
    # An order of another decision, abandoned for its quote's age, explains nothing here.
    before = f"ith-chan_bollinger-{AT - timedelta(days=1):%Y%m%dT%H%M%SZ}-01"
    stale = AbandonedEntry(before, f"the order was abandoned: {AGED_WORDS} on shadow")
    its = _Difference("the gate gave no verdict", _Side.SHADOW, orders=frozenset({before}))
    assert explained(shadow((BEFORE, stale)), its) == []
    plain = AbandonedEntry(ONE, "the order was abandoned for another reason")
    assert explained(shadow((DURING, plain)), SHADOW_STOPPED) == []
    halted = (f"a quote's {AGED_WORDS}", None)
    assert explained(shadow(), SHADOW_HALTED, halted) == [
        "the quote's age that halted shadow's send stage"
    ]
    assert explained(shadow(), REPLAY_HALTED, halted) == []
    assert explained(shadow(), REPLAY_SEND_HALTED, halted) == []
    assert explained(shadow(), RISK_HALTED, halted) == []
    # Only a quote's age: a send halt on shadow alone for anything else explains nothing.
    assert explained(shadow(), SHADOW_HALTED, ("the broker refused the order", None)) == []


def test_a_record_past_the_bound_explains_nothing() -> None:
    late = CLOSE + timedelta(microseconds=1)
    assert explained(shadow((late, SwitchPullEntry('"p"', late, "late", BY))), SHADOW_STOPPED) == []
    assert explained(shadow((CLOSE, SwitchPullEntry('"p"', CLOSE, "x", BY))), SHADOW_STOPPED)


def test_the_bound_is_the_plans_next_decision_or_the_close_whichever_is_earlier() -> None:
    soon, later = AT + timedelta(minutes=5), AT + timedelta(minutes=10)
    assert _bound(AT, (later, AT - timedelta(minutes=5), soon, AT)) == soon
    assert _bound(AT, (AT,)) == CLOSE
    assert _bound(AT, (CLOSE + timedelta(days=1),)) == CLOSE


def test_every_difference_needs_a_record_that_explains_it() -> None:
    hold = shadow((BEFORE, HoldEntry(FIRING, "the book differs")))
    standing = _explaining(hold, AT, CLOSE, SEND, {})
    one = _verdict(AT, (SHADOW_STOPPED,), standing)
    assert one.end is Compared.EXPLAINED and "the hold at entry 1 explains" in one.why
    two = _verdict(AT, (SHADOW_STOPPED, REPLAY_HALTED), standing)
    assert two.end is Compared.DIFFERS and two.why == REPLAY_HALTED.said


# 2. A difference in the gate's verdicts


def test_a_verdict_the_gate_gave_differently_is_a_difference_with_its_side() -> None:
    passed, refused = GateAnswer(ONE, True, "c"), GateAnswer(ONE, False, "c")
    strategies = {ONE: "chan_bollinger"}
    [found] = _verdicts_differ((refused,), (passed,), strategies)
    assert found.said == f"the gate refused {ONE} on shadow and passed it on the replay"
    assert found.side is _Side.SHADOW and found.strategies == {"chan_bollinger"}
    [back] = _verdicts_differ((passed,), (refused,), strategies)
    assert back.side is _Side.REPLAY
    [none] = _verdicts_differ((), (passed,), strategies)
    assert "gave no verdict on" in none.said
    assert none.side is _Side.SHADOW and none.orders == {ONE}
    [unjudged] = _verdicts_differ((passed,), (), strategies)
    assert unjudged.side is _Side.REPLAY
    # Neither side passed it, so neither went on past the other.
    [neither] = _verdicts_differ((refused,), (), strategies)
    assert neither.side is _Side.NEITHER
    assert (
        neither.said == f"the gate refused {ONE} on shadow and gave no verdict on it on the replay"
    )
    assert _verdicts_differ((passed,), (passed,), strategies) == []


def test_every_order_and_verdict_that_differs_is_its_own_difference() -> None:
    two = GateAnswer(TWO, True, "c")
    strategies = {ONE: "chan_bollinger", TWO: "other"}
    both = _verdicts_differ(
        (GateAnswer(ONE, False, "c"), GateAnswer(TWO, False, "c")),
        (GateAnswer(ONE, True, "c"), two),
        strategies,
    )
    assert [d.orders for d in both] == [{ONE}, {TWO}]
    mine = (_order(ONE, "chan_bollinger", 5), _order(TWO, "other", 5))
    theirs = (_order(ONE, "chan_bollinger", 6), _order(TWO, "other", 6), _order(THREE, "other", 1))
    found = _orders_differ(mine, theirs)
    assert [d.side for d in found] == [_Side.NEITHER, _Side.NEITHER, _Side.SHADOW]
    assert found[2].orders == {THREE}
    # Every order one side alone planned is its own difference, so a strategy switched off
    # explains the first, its own, and leaves the second, another strategy's, unexplained.
    alone = _orders_differ((), (_order(ONE, "chan_bollinger", 5), _order(TWO, "other", 5)))
    assert [d.orders for d in alone] == [{ONE}, {TWO}]
    off = shadow((BEFORE, StrategyOffEntry("chan_bollinger", "tag", BEFORE, "a drill", BY)))
    standing = _explaining(off, AT, CLOSE, SEND, {})
    assert _verdict(AT, alone, standing).end is Compared.DIFFERS
    assert [d.strategies for d in found] == [{"chan_bollinger"}, {"other"}, {"other"}]


def test_a_halt_differs_where_one_side_alone_halted_or_both_halted_for_different_reasons() -> None:
    assert _halts_differ(SEND, None, None) is None
    assert _halts_differ(SEND, "the broker refused", "the broker refused") is None
    # Words that differ only in the times they read, a quote's age or whether the alarm went
    # out agree, since shadow reads the wall clock and sends alarms and the replay does neither.
    wall, own = DURING.replace(second=3, microsecond=120), AT
    aged = "a quote would not last its plan: each quote passes now, at {}, and these fail at {}"
    late = aged.format(wall.isoformat(), (wall + timedelta(minutes=1)).isoformat())
    assert _halts_differ(SEND, late, aged.format(own.isoformat(), DURING.isoformat())) is None
    old = "the quote for SPY is {} seconds old at {}"
    ours, theirs = old.format("9.5", wall.isoformat()), old.format(6, own.isoformat())
    assert _halts_differ(SEND, ours, theirs) is None
    zulu = f"the plan was made at {wall:%Y-%m-%dT%H:%M:%S}Z"
    assert _halts_differ(SEND, zulu, f"the plan was made at {own.isoformat()}") is None
    unsent = "the order is refused. The alarm could not be sent: TimeoutError"
    assert _halts_differ(SEND, unsent, "the order is refused") is None
    unsent = "the capture is held, and that alarm could not be sent: TimeoutError"
    assert _halts_differ(SEND, unsent, "the capture is held") is None
    unsent = "the order O-1 could not be sent to the broker. An alarm about it could not be sent"
    assert _halts_differ(SEND, unsent, "the order O-1 could not be sent to the broker") is None
    retried = "the fill is held. The alarm could not be sent, and is tried again at the next stage"
    retried += "'s start"
    assert _halts_differ(SEND, retried, "the fill is held") is None
    # What follows the suffix is still compared, so a second fault after it differs.
    held = ". The loss stop's firing is held, and not wholly stored: put raised StoreError"
    after = f"the loss stop fired. The alarm could not be sent: AlertError{held}"
    assert _halts_differ(SEND, after, "the loss stop fired") is not None
    assert _halts_differ(SEND, after, f"the loss stop fired{held}") is None
    # Any other pair differs: a fault of either side's code, and a halt on another order.
    on_shadow = f"execution-1 failed in stage {SEND} at decision d with an error it did not handle"
    ours = _halts_differ(SEND, on_shadow, "the broker refused")
    assert ours is not None and ours.side is _Side.NEITHER and ours.stage == SEND
    both = _halts_differ(SEND, "the broker refused", "execution/send raised KeyError")
    assert both is not None and both.side is _Side.NEITHER and both.stage == SEND
    assert _halts_differ(SEND, f"the order {ONE} is refused", f"the order {TWO} is refused")
    assert _halts_differ(SEND, "the call for SPY raised KeyError", "the order is refused")
    alone = _halts_differ(SEND, "the broker refused", None)
    assert alone is not None and alone.side is _Side.SHADOW and alone.stage == SEND
    theirs_alone = _halts_differ(SEND, None, "execution/send raised KeyError")
    assert theirs_alone is not None and theirs_alone.side is _Side.REPLAY
    # A record of shadow's that stops shadow does not explain the replay's own fault.
    hold = shadow((BEFORE, HoldEntry(FIRING, "the book differs")))
    assert explained(hold, both, ("the broker refused", "execution/send raised KeyError")) == []


def test_a_plan_differs_in_its_orders_and_then_in_its_verdicts() -> None:
    mine = (_order(ONE, "chan_bollinger", 5),)
    passed, refused = GateAnswer(ONE, True, "c"), GateAnswer(ONE, False, "c")
    [verdict] = _plan_differs([(mine, mine)], (passed,), (refused,))
    assert verdict.orders == {ONE} and verdict.strategies == {"chan_bollinger"}
    found = _plan_differs([(mine, (_order(ONE, "chan_bollinger", 6),))], (passed,), (refused,))
    assert [d.said.startswith("the gate") for d in found] == [False, True]
    assert _plan_differs([(mine, mine)], (passed,), (passed,)) == []
    # An order the replay alone planned and passed takes its strategy from the replay's plan.
    [_, unjudged] = _plan_differs([((), mine)], (), (passed,))
    assert unjudged.strategies == {"chan_bollinger"}


def test_the_session_keeps_its_fullest_folder_by_share_of_its_limit() -> None:
    fullest = _fuller(None, 3, 10)
    assert fullest == (3, 10)
    assert _fuller(fullest, 2, 10) == (3, 10)
    assert _fuller(fullest, 2, 4) == (2, 4)


def test_a_record_that_explains_the_first_difference_leaves_the_second_unexplained() -> None:
    off = shadow((BEFORE, StrategyOffEntry("chan_bollinger", "tag", BEFORE, "a drill", BY)))
    standing = _explaining(off, AT, CLOSE, SEND, {})
    first = _Difference(
        "one", _Side.SHADOW, orders=frozenset({ONE}), strategies=frozenset({"chan_bollinger"})
    )
    second = _Difference(
        "two", _Side.SHADOW, orders=frozenset({TWO}), strategies=frozenset({"other"})
    )
    found = _verdict(AT, (first, second), standing)
    assert found.end is Compared.DIFFERS and found.why == "two"


# 3. The replay folder's size and its faults


def test_the_folder_counts_whole_pages_and_allows_exactly_its_limit(tmp_path: Path) -> None:
    folder = _Bounded(FolderStore(tmp_path), 2 * PAGE)
    folder.create(
        "a.json", b"1", "6b86b273ff34fce19d6b804eff5a3f5747ada4eaa22f1d49c01e52ddb7875b4b"
    )
    assert folder.used == PAGE
    folder.create(
        "b.json", b"2", "d4735e3a265e16eee03f59718b9b5d03019c07d8b6c51f90da3a666eec13ab35"
    )
    assert folder.used == 2 * PAGE and not folder.past
    with pytest.raises(StoreUnavailable):
        folder.create(
            "c.json", b"3", "4e07408562bedb8b60ce05c1decfe3ad16b72230967de01f640b7e4729b49fce"
        )
    assert folder.past and folder.used == 2 * PAGE
    # The replay deletes nothing, even in its own folder.
    with pytest.raises(StoreUnavailable):
        folder.delete_if_match("a.json", folder.head("a.json").etag)
    assert folder.get("a.json") == b"1"


class _Broken(FolderStore):
    def get(self, key: str) -> bytes:
        raise StoreUnavailable(key, "OSError: no space left on the device")


class _Down(FolderStore):
    def get(self, key: str) -> bytes:
        raise StoreUnavailable(key, "OSError: no space left on the device")

    def head(self, key: str):
        raise StoreUnavailable(key, "OSError: the mount is gone")

    def list(self, prefix: str, after: str | None):
        raise StoreUnavailable(prefix, "OSError: the mount is gone")


def test_a_fault_of_the_folder_itself_is_kept(tmp_path: Path) -> None:
    folder = _Bounded(_Broken(tmp_path), PAGE)
    with pytest.raises(StoreUnavailable):
        folder.get("journal/x.json")
    assert folder.fault == "journal/x.json: StoreUnavailable"
    # The first fault is the one kept.
    with pytest.raises(StoreUnavailable):
        folder.get("journal/y.json")
    assert folder.fault == "journal/x.json: StoreUnavailable"


@pytest.mark.parametrize("call", ["head", "list"])
def test_a_fault_of_a_head_or_a_list_is_kept(tmp_path: Path, call: str) -> None:
    folder = _Bounded(_Down(tmp_path), PAGE)
    with pytest.raises(StoreUnavailable):
        folder.head("a.json") if call == "head" else folder.list("journal/", None)
    assert folder.fault is not None


def test_a_rewrite_counts_its_pages_too(tmp_path: Path) -> None:
    folder = _Bounded(FolderStore(tmp_path), PAGE)
    one = b"1"
    sha = "6b86b273ff34fce19d6b804eff5a3f5747ada4eaa22f1d49c01e52ddb7875b4b"
    etag = folder.create("a.json", one, sha)
    with pytest.raises(StoreUnavailable):
        folder.replace_if_match("a.json", one, sha, etag)
    assert folder.past and folder.used == PAGE


# 4. The stored broker's answers


PAGES = (ReceivedPage(b"[]", AT),)
SINCE = AT - timedelta(days=1)


def _read() -> AccountRead:
    return AccountRead(
        positions=PositionsRead({}, PAGES, True),
        open_orders=OrdersRead((), PAGES, True),
        cash=CashRead(Decimal(1000), PAGES, True),
        since=SINCE,
        records=RecordsRead((), PAGES, True),
        fills=FillsRead((), PAGES, True),
    )


def _brokers(*lookups: OrderLookup) -> StoredBrokers:
    clock = HistoryClock(readings=None)
    return StoredBrokers(StoredAnswers("shadow1", (_read(),), lookups), clock)


def test_a_read_asked_from_another_time_has_no_stored_answer() -> None:
    broker = _brokers()
    broker.positions()
    assert broker.fills(SINCE).whole
    with pytest.raises(BrokerUnavailable):
        broker.fills(SINCE - timedelta(seconds=1))
    assert broker.missing == ["a read of fills"]


def test_a_lookup_takes_the_answer_that_names_its_id_over_one_that_names_none() -> None:
    unnamed = Ack(Outcome.NOT_FOUND, None, None, b"", AT)
    named = Ack(Outcome.ACCEPTED, "b-7", None, b"", AT)
    broker = _brokers(
        OrderLookup(ONE, None, AT, None, unnamed), OrderLookup(ONE, None, AT, None, named)
    )
    assert broker.lookup("b-7") is named
    assert broker.lookup("b-9") is unnamed
    with pytest.raises(BrokerUnavailable):
        broker.lookup("b-9")
    assert broker.missing == ["a lookup"]


def _settings(*, predates: bool, stored: AccountSettings | None) -> StoredBrokers:
    answers = StoredAnswers("shadow1", (_read(),), (), stored, predates)
    clock = HistoryClock(readings=None)
    # A replay reads its clock once it has waited for the decision's time.
    clock.wait_until(AT, lambda: None)
    return StoredBrokers(answers, clock)


def test_the_settings_a_decision_stored_are_its_replays_answer() -> None:
    stored = AccountSettings(None, None, (), PAGES, True)
    broker = _settings(predates=False, stored=stored)
    assert broker.settings(_read().cash) is stored
    assert broker.missing == []


def test_a_decision_stored_before_the_check_reads_no_settings() -> None:
    """A recover of an older format asked for none, so its replay answers as the simulator."""
    broker = _settings(predates=True, stored=None)
    answer = broker.settings(_read().cash)
    assert (answer.crypto, answer.configuration, answer.whitelist) == (None, None, ())
    assert [page.at for page in answer.received] == [AT]
    assert broker.missing == []


def test_a_later_decision_with_no_stored_settings_has_no_answer() -> None:
    """Its replay halts and names the read, so the decision is not compared rather than passed."""
    broker = _settings(predates=False, stored=None)
    with pytest.raises(BrokerUnavailable):
        broker.settings(_read().cash)
    assert broker.missing == ["a read of the account's settings"]


# 5. Where a stored broker and a replayer are built


def _worker(mode: Mode, brokers: object) -> None:
    """Build an execution worker handed `brokers`, which refuses before it reads anything else."""
    from ithildinruntime.runtime.execution_worker import ExecutionWorker

    nothing = None
    ExecutionWorker(
        mode=mode,
        store=nothing,  # type: ignore[arg-type]
        storage=nothing,  # type: ignore[arg-type]
        account="shadow1",
        clock=nothing,  # type: ignore[arg-type]
        alerts=nothing,  # type: ignore[arg-type]
        retry=nothing,  # type: ignore[arg-type]
        pause=nothing,  # type: ignore[arg-type]
        deployment="shadow",
        run="r",
        release="x",
        table=nothing,  # type: ignore[arg-type]
        stress_moves=nothing,  # type: ignore[arg-type]
        measured=False,
        wait=nothing,  # type: ignore[arg-type]
        brokers=brokers,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize("mode", [Mode.LIVE, Mode.BACKTEST])
def test_9_a_worker_refuses_a_stored_broker_outside_shadow_and_paper(mode: Mode) -> None:
    with pytest.raises(ValueError, match="on shadow and paper alone"):
        _worker(mode, _brokers())


@pytest.mark.parametrize("mode", [Mode.SHADOW, Mode.PAPER])
def test_9_a_worker_refuses_a_broker_that_is_not_a_stored_one(mode: Mode) -> None:
    with pytest.raises(ValueError, match="on shadow and paper alone"):
        _worker(mode, lambda at: None)

    class Sending(StoredBrokers):
        """A stored broker with a send of its own, which the worker must not take."""

    with pytest.raises(ValueError, match="on shadow and paper alone"):
        _worker(mode, Sending(StoredAnswers("shadow1", (), ()), HistoryClock(readings=None)))


def test_the_replay_runs_the_send_stage_and_every_stage_it_reads_and_no_other() -> None:
    from tests.support.trading import TABLE

    assert read_by_send(TABLE) == {
        "data",
        "cost/chan_bollinger",
        "alpha/chan_bollinger",
        "execution/recover",
        "risk",
        "portfolio",
        "execution/send",
    }
