"""The replay that runs a shadow decision's stages again on its recorded inputs (#390).

`runtime/replay.py` says what the replay reads and runs, and
`monitoring/replay.py` what the comparison reads and when a difference is
explained. Most tests here run test 1's handlers decision by decision through
`tests/support/replaying.py`, which writes the files shadow writes, and then
run the comparison's stage on each, so the replay is tested on real stage
output. One runs its decision through the receive loop instead, as shadow does,
so the replay is compared with the order the loop runs stages in. Each test
runs its own decisions in a folder of its own, since a record one test
journals would change every later decision of another.

A difference is made by handing the comparison a replayer that changes one
input on its way in, such as a strategy switched off in the replay alone, so
the run itself stays as shadow ran it.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.core import (
    RECOVER_STAGE,
    SEND_STAGE,
    STRATEGIES,
    VALUATION_OUTPUT,
    BlobRef,
    DecisionResult,
    Halt,
    InstrumentId,
    KeyExists,
    Mode,
    OrderIntent,
    OrderState,
    OrderType,
    Retry,
    Storage,
    StoreUnavailable,
    TimeInForce,
    Valuation,
    caps_key,
    decode,
    decode_output,
    encode,
    order_id,
    output_key,
    parse_strategy,
    release_key,
    result_key,
    sha256_of,
)
from ithildinruntime.journal import (
    ClearEntry,
    HoldEntry,
    Journal,
    Record,
    StrategyOffEntry,
    StrategyOnEntry,
    SwitchClearEntry,
    SwitchClearNamedEntry,
    SwitchPullEntry,
    SwitchPullNamedEntry,
    record_of,
)
from ithildinruntime.monitoring import (
    ORDER_FIELDS,
    REPLAY_DIFFERS,
    REPLAY_UNCOMPARED,
    Compared,
    DecisionCompared,
    Replayed,
    ReplayInputs,
    ReplayResult,
)
from ithildinruntime.monitoring.replay import _orders_differ
from tests.support.journals import BY, close, confirmation, fill, outside_fill, read, unmatched_fill
from tests.support.order_world import caps_blob
from tests.support.replaying import Replaying
from tests.support.trading import ACCOUNT, DEPLOYMENT, RUN, STRATEGY, caps_on
from tests.support.trading import TABLE as TEST_1_TABLE
from tests.test_monitoring import Timer

NAME = STRATEGY.name
# The writer of the records a test journals on shadow's account, as a person's command would.
WRITER = "e" * 32


class Changed:
    """A replayer that hands the real one changed inputs, or a judge that also looks."""

    def __init__(
        self,
        replayer: Callable,
        change: Callable[[ReplayInputs], ReplayInputs] = lambda inputs: inputs,
        look: Callable[[ReplayInputs, Replayed], None] = lambda inputs, made: None,
    ) -> None:
        self._replayer = replayer
        self._change = change
        self._look = look
        self.seen: list[ReplayInputs] = []

    def __call__(self, inputs, report, judge):
        changed = self._change(inputs)
        self.seen.append(changed)

        def looked(made: Replayed) -> DecisionCompared:
            self._look(changed, made)
            return judge(made)

        return self._replayer(changed, report, looked)


def off_in_the_replay(inputs: ReplayInputs) -> ReplayInputs:
    """The strategy switched off in the replay alone, so it plans no order shadow planned."""
    return replace(inputs, off=(NAME,))


def on_in_the_replay(inputs: ReplayInputs) -> ReplayInputs:
    """The strategy on in the replay alone, so it plans the orders shadow did not."""
    return replace(inputs, off=())


def stopped_on_shadow(made: Replaying) -> datetime:
    """Shadow's first decision, run with the strategy switched off, so shadow plans nothing."""
    from ithildinruntime.core import off_switch_key

    off = encode({"reason": "a drill"})
    made.made.store.create(off_switch_key(ACCOUNT, NAME), off, sha256_of(off))
    return made.decide(0)


def journaled(made: Replaying, record: Record, at: datetime) -> int:
    """Journal `record` on shadow's account at `at`, and give its entry's number."""
    journal = Journal(made.made.store, ACCOUNT, WRITER)
    ack, _ = journal.record(journal.view(), record, at)
    return ack.seq


def only(result: ReplayResult) -> DecisionCompared:
    (one,) = result.decisions
    return one


def pages(made: Replaying) -> list[str]:
    return [a.row for a in made.channel.alarms]


@pytest.fixture
def made(every_session, tmp_path: Path) -> Replaying:
    return Replaying(every_session, tmp_path)


# Test 1 and 2: a run of every handler, replayed, matches


def test_2_each_decision_of_a_run_matches_its_replay(made: Replaying) -> None:
    days, first = made.made.days, made.made.first
    sent = made.decide(0)
    sent_result = made.compare(sent)
    # The next decision's recover reads the first one's fills from its stored capture.
    filled = made.decide(1)
    filled_result = made.compare(filled)
    # The gate refuses the third decision's first order, past an open-order limit of none.
    refusing = replace(caps_on(days[first + 2]), max_open_orders=0)
    refused = made.decide(2, refusing)
    refused_result = made.compare(refused)
    for result in (sent_result, filled_result, refused_result):
        assert only(result).end is Compared.MATCHED, only(result).why
        assert result.replayed == 1
    assert "same 2 orders" in only(sent_result).why
    records = [record_of(e) for e in Journal(made.made.store, ACCOUNT).read()]
    verdicts = {
        r.client_order_id: r.verdict.approved for r in records if type(r).__name__ == "VerdictEntry"
    }
    assert False in verdicts.values() and True in verdicts.values()
    assert pages(made) == []


def test_2_a_decision_replayed_with_the_deployments_own_table_matches(made: Replaying) -> None:
    """The replay runs the deployment's table in its listed order, which lists each stage after
    the stages it reads, the order shadow's receive loop runs them in (#565).

    Shadow's replay once listed risk before recover, which risk reads, and so replayed risk
    with no recovery result and mismatched every decision. The 2 is the count of orders test
    1's first decision journals on shadow, which `test_2_each_decision_of_a_run_matches_its_replay`
    pins too.
    """
    from ithildinruntime.runtime.deployment import stage_table

    at = made.decide(0)
    one = only(made.compare(at, _replayer(made, table=stage_table([STRATEGY]))))
    assert one.end is Compared.MATCHED, one.why
    assert "same 2 orders" in one.why


def test_2_a_decision_the_receive_loop_ran_matches_its_replay(every_session, tmp_path) -> None:
    """Shadow's side comes from the receive loop over the deployment's table, as on shadow (#567).

    The loop starts each stage once the results it reads are stored, while the replay runs the
    table's rows one at a time in their listed order. Test 1's runner, which makes shadow's side
    in every other test here, runs them in their listed order too. So a table that lists a stage
    before one it reads halts both of those sides alike, and their comparison matches. The loop
    runs risk after recover whatever the order, so such a table halts the replay alone here, and
    the comparison differs as shadow's did in #565. The 2 is the count of orders test 1's first
    decision journals on shadow, as in the test above.
    """
    from ithildinruntime.runtime.deployment import stage_table

    table = stage_table([STRATEGY])
    made = Replaying(every_session, tmp_path, table=table, pipes=tmp_path / "queues")
    at = made.receive(0)
    one = only(made.compare(at))
    assert one.end is Compared.MATCHED, one.why
    assert "same 2 orders" in one.why


def test_2_the_table_refuses_the_order_that_hid_565() -> None:
    """The deployment's table as it stood before #565, with risk and portfolio before recover."""
    from ithildinruntime.runtime.alpha_worker import alpha_rows
    from ithildinruntime.runtime.cost_worker import cost_rows
    from ithildinruntime.runtime.data_worker import DATA_ROW
    from ithildinruntime.runtime.execution_worker import CLOSE_ROW, RECOVER_ROW, SEND_ROW
    from ithildinruntime.runtime.loop.table import Table
    from ithildinruntime.runtime.portfolio_worker import portfolio_row
    from ithildinruntime.runtime.risk_worker import RISK_ROW

    rows = (
        DATA_ROW,
        *alpha_rows([STRATEGY]),
        *cost_rows([STRATEGY]),
        RISK_ROW,
        portfolio_row([STRATEGY]),
        RECOVER_ROW,
        SEND_ROW,
        CLOSE_ROW,
    )
    with pytest.raises(ValueError, match="risk is listed before execution/recover, which it reads"):
        Table(stages=rows, strategies=(STRATEGY,))


def test_2_the_test_table_lists_its_stages_in_the_deployments_order() -> None:
    """Test 1 and the replay tests run TABLE, so it must not hide an order the deployment uses."""
    from ithildinruntime.runtime.deployment import stage_table
    from tests.support.trading import TABLE

    ours = [row.name for row in TABLE.stages]
    theirs = [row.name for row in stage_table([STRATEGY]).stages if row.name in ours]
    assert ours == theirs


def test_1_the_replay_plans_the_orders_shadow_journaled_on_all_six_fields(
    every_session, tmp_path: Path
) -> None:
    """The strategy holds the close keys, so the replay reproduces `close_order` (#582).

    Its `order` is `market`, so orders of the closing auction show that the run
    and its replay each took `close_order` for this decision at the close. That
    the type reads the decision's own time, not the clock's, is
    `test_send.py`'s to show.
    """
    timed = parse_strategy(NAME, _timed((STRATEGIES / f"{NAME}.toml").read_bytes()))
    made = Replaying(every_session, tmp_path, table=replace(TEST_1_TABLE, strategies=(timed,)))
    looked: list[tuple[tuple, tuple]] = []

    def look(inputs: ReplayInputs, replayed: Replayed) -> None:
        ours = _decided(Journal(made.made.store, ACCOUNT), inputs.decision_at)
        theirs = _decided(Journal(replayed.store, ACCOUNT), inputs.decision_at)
        looked.append((ours, theirs))

    at = made.decide(0)
    assert only(made.compare(at, Changed(made.replayer, look=look))).end is Compared.MATCHED
    ((ours, theirs),) = looked
    assert len(ours) == 2 and ours == theirs
    assert {(o.type, o.time_in_force) for o in ours} == {
        (OrderType.MARKET_ON_CLOSE, TimeInForce.CLS)
    }


def _timed(data: bytes) -> bytes:
    """A strategy file whose `[execution]` takes a market order before close−20."""
    one = b'[execution]\norder = "market_on_close"\n'
    assert data.count(one) == 1
    return data.replace(
        one, b'[execution]\norder = "market"\nclose_order = "market_on_close"\nclose_minutes = 20\n'
    )


def _decided(journal: Journal, at: datetime) -> tuple[OrderIntent, ...]:
    found = [record_of(e) for e in journal.read()]
    (planned,) = [r for r in found if type(r).__name__ == "DecisionEntry" and r.decision_at == at]
    return planned.orders


def _intent(**changes: object) -> OrderIntent:
    fields: dict[str, object] = {
        "client_order_id": "ith-chan_bollinger-20260101T200000Z-01",
        "strategy": NAME,
        "instrument": InstrumentId("GLD"),
        "qty": Decimal(5),
        "type": OrderType.MARKET,
        "time_in_force": TimeInForce.CLS,
    }
    return OrderIntent(**fields | changes)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("client_order_id", "ith-chan_bollinger-20260101T200000Z-02"),
        ("strategy", "another"),
        ("instrument", InstrumentId("USO")),
        ("qty", Decimal(-5)),
        ("type", OrderType.MARKET_ON_CLOSE),
        ("time_in_force", TimeInForce.DAY),
    ],
)
def test_1_each_of_the_six_fields_is_compared(field: str, value: object) -> None:
    assert field in ORDER_FIELDS and len(ORDER_FIELDS) == 6
    ours, theirs = _intent(), _intent(**{field: value})
    [said] = _orders_differ((ours,), (theirs,))
    assert f"in its {field}" in said.said
    assert _orders_differ((ours,), (ours,)) == []


def test_1_an_order_only_one_side_planned_is_a_difference() -> None:
    [said] = _orders_differ((_intent(),), ())
    assert "shadow planned 1 orders and the replay 0" in said.said


# Test 3: what explains a difference


def test_3_a_switch_pull_standing_at_the_decision_explains_where_shadow_stopped(
    made: Replaying,
) -> None:
    at = stopped_on_shadow(made)
    seq = journaled(made, SwitchPullEntry('"p"', at, "a drill", BY), at)
    result = made.compare(at, Changed(made.replayer, on_in_the_replay))
    one = only(result)
    assert one.end is Compared.EXPLAINED, one.why
    assert f"the kill switch pulled at entry {seq}" in one.why
    assert "shadow planned 0 orders and the replay 2" in one.why
    assert pages(made) == []


def test_3_a_pull_replaced_by_a_later_pull_then_cleared_explains_nothing(made: Replaying) -> None:
    """A clear deleted the blob, so the pull the later one replaced ended with it.

    The replay once kept a pull by its stored time until a clear named that time, so the
    first pull here stood for good and explained every later order missing from shadow.
    """
    at = stopped_on_shadow(made)
    first, second = at - timedelta(seconds=2), at - timedelta(seconds=1)
    journaled(made, SwitchPullEntry('"p1"', first, "a drill", BY), at)
    journaled(made, SwitchPullEntry('"p2"', second, "another cause", BY), at)
    journaled(made, SwitchClearEntry('"p2"', second, "both causes are done", BY), at)
    result = made.compare(at, Changed(made.replayer, on_in_the_replay))
    one = only(result)
    assert one.end is Compared.DIFFERS, one.why
    assert "the kill switch pulled" not in one.why
    assert pages(made) == [REPLAY_DIFFERS.row]


def test_3_a_pull_in_the_second_of_a_clear_it_does_not_name_explains_nothing(
    made: Replaying,
) -> None:
    """The store cannot order two pulls in one second, so the clear may have deleted both.

    The tool's clear reads the first pull as standing and refuses nothing on it, while the
    replay reads it as removed, since read as standing it would explain every difference
    where shadow stopped until a clear of a later second.
    """
    at = stopped_on_shadow(made)
    second = at - timedelta(seconds=1)
    journaled(made, SwitchPullEntry('"p1"', second, "a drill", BY), at)
    journaled(made, SwitchPullEntry('"p2"', second, "another cause", BY), at)
    journaled(made, SwitchClearEntry('"p2"', second, "both causes are done", BY), at)
    result = made.compare(at, Changed(made.replayer, on_in_the_replay))
    one = only(result)
    assert one.end is Compared.DIFFERS, one.why
    assert pages(made) == [REPLAY_DIFFERS.row]


def test_3_a_named_pull_standing_explains_and_one_cleared_by_name_does_not(
    made: Replaying,
) -> None:
    at = stopped_on_shadow(made)
    nonce = "0f" * 16
    pulled = at - timedelta(seconds=1)
    gone = journaled(made, SwitchPullNamedEntry('"p"', pulled, "a", nonce, True, "a", BY), at)
    stands = journaled(made, SwitchPullNamedEntry('"p"', pulled, "b", nonce, False, "b", BY), at)
    # A second pull under `b`, so a replay that read only a name's last pull names it instead.
    journaled(made, SwitchPullNamedEntry('"q"', pulled, "b", nonce, False, "b2", BY), at)
    journaled(made, SwitchClearNamedEntry('"p"', pulled, "a", nonce, "a is done", BY), at)
    one = only(made.compare(at, Changed(made.replayer, on_in_the_replay)))
    assert one.end is Compared.EXPLAINED, one.why
    assert f"the kill switch pulled at entry {stands}" in one.why
    assert f"the kill switch pulled at entry {gone}" not in one.why


def test_3_a_hold_standing_at_the_decision_explains_where_shadow_stopped(made: Replaying) -> None:
    at = stopped_on_shadow(made)
    firing = f"execution-book_differs-{at:%Y%m%dT%H%M%SZ}-1"
    seq = journaled(made, HoldEntry(firing, "the book and the broker differ"), at)
    one = only(made.compare(at, Changed(made.replayer, on_in_the_replay)))
    assert one.end is Compared.EXPLAINED and f"the hold at entry {seq}" in one.why


def test_3_a_standing_pull_explains_nothing_where_the_replay_stopped(made: Replaying) -> None:
    at = made.decide(0)
    journaled(made, SwitchPullEntry('"p"', at, "a drill", BY), at)
    one = only(made.compare(at, Changed(made.replayer, off_in_the_replay)))
    assert one.end is Compared.DIFFERS, one.why
    assert one.why.startswith("shadow planned 2 orders and the replay 0")


def test_3_a_run_halt_stored_before_the_decision_explains_nothing(
    made: Replaying,
) -> None:
    # The restart cap's drill on shadow stops the supervisor only once the session's last
    # decision has stored its send result, because a run's halt stored sooner makes each later
    # decision with an order to send read as `differs`, which holds the digest from paper.
    from ithildinruntime.core import run_halt_key
    from tests.support.trading import DEPLOYMENT, RUN

    halt = encode({"reason": "a drill"})
    made.made.store.create(run_halt_key(DEPLOYMENT, RUN), halt, sha256_of(halt))
    one = only(made.compare(made.decide(0)))
    assert one.end is Compared.DIFFERS, one.why
    assert one.why.startswith(f"{SEND_STAGE} stored a halt on shadow alone: ")
    assert one.why.endswith("run halt stands")


def test_3_a_hold_cleared_before_the_decision_explains_nothing_and_pages_once(
    made: Replaying,
) -> None:
    at = stopped_on_shadow(made)
    firing = f"execution-book_differs-{at:%Y%m%dT%H%M%SZ}-1"
    journaled(made, HoldEntry(firing, "the book and the broker differ"), at)
    journaled(made, ClearEntry(firing, None, "put right at the broker", BY), at)
    result = made.compare(at, Changed(made.replayer, on_in_the_replay))
    one = only(result)
    assert one.end is Compared.DIFFERS
    assert one.why.startswith("shadow planned 0 orders and the replay 2")
    assert pages(made) == [REPLAY_DIFFERS.row]
    reason = made.channel.alarms[0].reason
    assert f"{at:%Y-%m-%dT%H:%M}Z" in reason and "replay.json" in reason
    assert "promotion holds that session's digest" in reason
    # The comparison's result stands, so a second run pages nothing more.
    made.compare(at, Changed(made.replayer, on_in_the_replay))
    assert pages(made) == [REPLAY_DIFFERS.row]


def test_3_a_record_journaled_past_the_session_close_explains_nothing(made: Replaying) -> None:
    from ithildinruntime.core import load_sessions

    at = stopped_on_shadow(made)
    later = load_sessions().opened_by(at).close.replace(microsecond=1)
    journaled(made, SwitchPullEntry('"p"', later, "after the close", BY), later)
    one = only(made.compare(at, Changed(made.replayer, on_in_the_replay)))
    assert one.end is Compared.DIFFERS, one.why


# Test 4: an input the replay cannot read, and a stage that halts on one side alone


def test_4_a_broker_call_with_no_stored_answer_is_not_compared(made: Replaying) -> None:
    at = made.decide(0)
    result = made.compare(at, Changed(made.replayer, lambda i: replace(i, captures=())))
    one = only(result)
    assert one.end is Compared.UNCOMPARED
    assert "no answer at this decision to the broker's calls: a read of" in one.why
    assert pages(made) == [REPLAY_UNCOMPARED.row]


def test_4_a_replayed_stage_that_halts_where_shadows_did_not_differs(made: Replaying) -> None:
    at = made.decide(0)
    # The replay's stress records hold none, so its risk stage halts where shadow's did not.
    empty = made.folder.parent / "no_stress_moves.toml"
    empty.write_text("")
    replayer = _replayer(made, stress_moves=empty)
    # A hold standing on shadow explains where shadow stopped, never where the replay did.
    firing = f"execution-book_differs-{at:%Y%m%dT%H%M%SZ}-1"
    journaled(made, HoldEntry(firing, "the book and the broker differ"), at)
    one = only(made.compare(at, replayer))
    assert one.end is Compared.DIFFERS, one.why
    # The replay keeps the words of a halt its stage made on purpose.
    alone = "risk stored a halt on the replay alone: there is no stress record, so none holds"
    assert one.why.startswith(alone), one.why


def test_4_shadows_send_halt_reaches_the_record_that_explains_it(made: Replaying) -> None:
    from ithildinruntime.core import AGED_WORDS, SEND_STAGE, DecisionResult, decode, result_key
    from ithildinruntime.core.records import HaltRecord
    from tests.support.trading import DEPLOYMENT, RUN

    at = made.decide(0)
    # Shadow's send stage halted on a quote's age after it planned, which the replay, on the
    # decision's own time, does not meet. Its stored result is rewritten to say so.
    store, key = made.made.store, result_key(DEPLOYMENT, RUN, at, SEND_STAGE)
    sent = decode(store.get(key), DecisionResult)
    why = f"a quote is 9 {AGED_WORDS} {at:%H:%M}:09Z"
    halted = replace(sent, halt=HaltRecord(why, None, (), (), ()))
    data = encode(halted)
    store.replace_if_match(key, data, sha256_of(data), store.head(key).etag)
    one = only(made.compare(at, made.replayer))
    assert one.end is Compared.EXPLAINED, one.why
    assert one.why.startswith(f"{SEND_STAGE} stored a halt on shadow alone: {why}")
    assert "which the quote's age that halted shadow's send stage explains" in one.why


@pytest.mark.parametrize(
    ("error", "ours", "theirs"),
    [
        (KeyError("SPY"), None, "risk raised KeyError"),
        (KeyError("SPY"), "risk's own halt", "risk raised KeyError"),
        (ValueError("SPY"), None, "risk raised ValueError"),
        (Halt("the caps are stale"), None, "the caps are stale"),
    ],
    ids=[
        "its code raised, shadow went on",
        "its code raised, shadow halted",
        "another error",
        "it halted",
    ],
)
def test_4_a_replayed_stage_that_raises_differs_in_its_own_words(
    made: Replaying,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    ours: str | None,
    theirs: str,
) -> None:
    import ithildinruntime.runtime.replay as replaying
    from ithildinruntime.core import RISK_STAGE, DecisionResult, decode, result_key
    from ithildinruntime.core.records import HaltRecord
    from tests.support.trading import DEPLOYMENT, RUN

    at = made.decide(0)
    if ours is not None:
        store, key = made.made.store, result_key(DEPLOYMENT, RUN, at, RISK_STAGE)
        found = decode(store.get(key), DecisionResult)
        data = encode(replace(found, halt=HaltRecord(ours, None, (), (), ())))
        store.replace_if_match(key, data, sha256_of(data), store.head(key).etag)

    def broken(**_: object) -> Callable[..., DecisionResult]:
        def handle(*_: object) -> DecisionResult:
            raise error

        return handle

    # A replayed stage whose code raises reads as a halt, as the receive loop stores one, so a
    # fault of the replay's own differs whether or not shadow's risk stage halted. A halt it
    # raises on purpose keeps its own words.
    monkeypatch.setattr(replaying, "risk_handler", broken)
    one = only(made.compare(at, made.replayer))
    assert one.end is Compared.DIFFERS, one.why
    if ours is None:
        assert one.why == f"risk stored a halt on the replay alone: {theirs}"
    else:
        assert one.why == f"risk halted on both sides: {ours} on shadow, {theirs} on the replay"


def _send_halted(made: Replaying, at: datetime, why: str, **changes: object) -> None:
    """Rewrite shadow's stored send result at `at` to say its send stage halted for `why`,
    with any other field of the result in `changes`."""
    from ithildinruntime.core import SEND_STAGE, DecisionResult, decode, result_key
    from ithildinruntime.core.records import HaltRecord
    from tests.support.trading import DEPLOYMENT, RUN

    store, key = made.made.store, result_key(DEPLOYMENT, RUN, at, SEND_STAGE)
    sent = decode(store.get(key), DecisionResult)
    data = encode(replace(sent, halt=HaltRecord(why, None, (), (), ()), **changes))
    store.replace_if_match(key, data, sha256_of(data), store.head(key).etag)


def test_4_a_takeover_journaled_from_the_decision_on_explains_shadows_send_halt(
    made: Replaying,
) -> None:
    from ithildinruntime.journal import TakeoverEntry

    at = made.decide(0)
    _send_halted(made, at, "the broker refused the call")
    # The takeover is journaled after the replay's copy ends, whatever time it carries.
    takeover = TakeoverEntry("t", 2, None, None, at, BlobRef("orders.json", "0" * 64), ())
    seq = journaled(made, takeover, at)
    one = only(made.compare(at, made.replayer))
    assert one.end is Compared.EXPLAINED, one.why
    assert f"which the takeover at entry {seq} explains" in one.why


def _taken_over(made: Replaying, tmp_path: Path) -> datetime:
    """The long wait's drill: a planted claim whose runner is gone, taken over at close-20.

    The send stage claims before it reads the broker, so the call that takes the stage over
    stores its halt having read nothing. It gives the decision's time.
    """
    from ithildinruntime.core import SEND_STAGE, encode, result_key, sha256_of
    from ithildinruntime.core.keys import claim_key
    from ithildinruntime.execution.runner import Runner, claim_of
    from ithildinruntime.runtime.execution_worker import ExecutionWorker
    from tests.support.replication import LOOKBACK, cut
    from tests.support.trading import DEPLOYMENT, RELEASE, RUN, HistoryClock, Mode, Retry

    vm, boot = "i-0123456789abcdef0", "6b1e3c2a-0d4f-4a5b-9c8d-7e6f5a4b3c2d"
    here = Runner(vm, boot, "ithildin-execution-1", "a" * 32, 0)
    # Another boot of this VM: a short way to a runner that reads as gone. The drill gets there
    # through step 8's restart, which tests/test_runner.py's runbook tests follow.
    gone = Runner(vm, "0" + boot[1:], "ithildin-execution-2", "b" * 32, 3)
    (tmp_path / "stops").mkdir()
    made.worker = ExecutionWorker(
        mode=Mode.BACKTEST,
        store=made.made.store,
        storage=made.made.storage,
        account=ACCOUNT,
        clock=HistoryClock(readings=None),
        alerts=made.worker_alarms,
        retry=Retry(deadline=timedelta(seconds=1), pause=0.1, longest_pause=0.1),
        pause=lambda s: None,
        deployment=DEPLOYMENT,
        run=RUN,
        release=RELEASE,
        table=made.made.table,
        stress_moves=made.made.records,
        measured=False,
        wait=lambda: None,
        faults=None,
        runner=here,
        stops=tmp_path / "stops",
    )
    made.handlers[RECOVER_STAGE] = made.worker.recover
    made.handlers[SEND_STAGE] = made.worker.send
    # The session's last decision, at close-20, as the drill plants it.
    at = cut(made.every_session, made.made.first, LOOKBACK).decision_at - timedelta(minutes=20)
    data = encode(claim_of("1f" * 16, "2e" * 16, gone))
    made.made.store.create(claim_key(DEPLOYMENT, RUN, at), data, sha256_of(data))
    assert made.decide(0, before=timedelta(minutes=20)) == at
    sent = made.made.storage.read_result(result_key(DEPLOYMENT, RUN, at, SEND_STAGE), at)
    assert sent.halt is not None
    # The takeover stored this halt itself, rather than failing and quoting it.
    assert sent.halt.reason.startswith(
        f"{claim_key(DEPLOYMENT, RUN, at)} holds another call's claim, whose runner is gone, so "
        "this one sends no new order, and its stage was taken over: "
    )
    return at


def _claim_wait_pull(made: Replaying, at: datetime, after: timedelta = timedelta(minutes=2)) -> int:
    """The drill's pull under claim-wait, `after` the decision, giving its entry."""
    pulled = at + after
    pull = SwitchPullNamedEntry('"p"', pulled, "claim-wait", "0f" * 16, True, "drill", BY)
    return journaled(made, pull, pulled)


# The words a difference adds where shadow's send stage stopped before the broker answered it.
UNANSWERED = "and shadow's send stage stored no answer from the broker at this decision"


def test_4_a_send_stage_taken_over_before_any_broker_read_reads_as_shadows_stop(
    made: Replaying, tmp_path: Path
) -> None:
    """A standing pull explains the takeover's halt, as it explains any stop on shadow.

    The replay's own send halt, on the broker call shadow never made, is set aside.
    """
    at = _taken_over(made, tmp_path)
    seq = _claim_wait_pull(made, at)
    result = made.compare(at, made.replayer)
    one = only(result)
    assert one.end is Compared.EXPLAINED, one.why
    assert f"which the kill switch pulled at entry {seq} explains" in one.why
    assert UNANSWERED in one.why and "taken over" in one.why
    assert pages(made) == []


def test_4_a_takeover_before_any_broker_read_with_nothing_standing_differs(
    made: Replaying, tmp_path: Path
) -> None:
    at = _taken_over(made, tmp_path)
    result = made.compare(at, made.replayer)
    one = only(result)
    assert one.end is Compared.DIFFERS, one.why
    assert one.why.startswith(f"{SEND_STAGE} stored a halt on shadow alone, {UNANSWERED}: ")
    assert "taken over" in one.why
    assert pages(made) == [REPLAY_DIFFERS.row]
    assert UNANSWERED in made.channel.alarms[0].reason


def test_4_a_pull_cleared_after_the_close_still_explains_a_takeover(
    made: Replaying, tmp_path: Path
) -> None:
    """A pull explains a difference only while it stands until the session's close."""
    from ithildinruntime.core import load_sessions

    at = _taken_over(made, tmp_path)
    nonce, pulled = "0f" * 16, at + timedelta(minutes=2)
    _claim_wait_pull(made, at)
    close = load_sessions().opened_by(at).close
    later = close + timedelta(minutes=1)
    clear = SwitchClearNamedEntry('"p"', pulled, "claim-wait", nonce, "the drill is done", BY)
    journaled(made, clear, later)
    one = only(made.compare(at, made.replayer))
    assert one.end is Compared.EXPLAINED, one.why


def test_4_a_pull_cleared_before_the_comparison_explains_no_takeover(
    made: Replaying, tmp_path: Path
) -> None:
    """A clear journaled before the comparison reads the journal ends the pull before the close."""
    at = _taken_over(made, tmp_path)
    nonce, pulled = "0f" * 16, at + timedelta(minutes=2)
    _claim_wait_pull(made, at)
    clear = SwitchClearNamedEntry('"p"', pulled, "claim-wait", nonce, "the drill is done", BY)
    journaled(made, clear, at + timedelta(minutes=5))
    one = only(made.compare(at, made.replayer))
    assert one.end is Compared.DIFFERS, one.why
    assert pages(made) == [REPLAY_DIFFERS.row]


def test_4_a_takeover_entry_journaled_from_the_decision_on_explains_a_takeover_before_any_read(
    made: Replaying, tmp_path: Path
) -> None:
    from ithildinruntime.journal import TakeoverEntry

    at = _taken_over(made, tmp_path)
    takeover = TakeoverEntry("t", 2, None, None, at, BlobRef("orders.json", "0" * 64), ())
    seq = journaled(made, takeover, at + timedelta(minutes=1))
    one = only(made.compare(at, made.replayer))
    assert one.end is Compared.EXPLAINED, one.why
    assert f"which the takeover at entry {seq} explains" in one.why


def test_4_a_send_stage_that_journaled_its_read_then_met_an_unanswered_call_is_not_compared(
    made: Replaying,
) -> None:
    """Shadow's send stage read the broker, so its halt is no stop before any answer.

    Its `read` entry alone says so here: its result lists no file, and the replay is handed no
    capture of its sync, so the replay's send stage meets a call with no stored answer.
    """
    at = stopped_on_shadow(made)
    _send_halted(made, at, "a lookup failed after the sync", outputs=())
    result = made.compare(at, Changed(made.replayer, lambda i: replace(i, captures=i.captures[:1])))
    one = only(result)
    assert one.end is Compared.UNCOMPARED, one.why
    assert f"a read of positions by {SEND_STAGE}" in one.why
    assert pages(made) == [REPLAY_UNCOMPARED.row]


def test_4_a_send_stage_whose_result_lists_a_capture_of_the_broker_is_not_compared(
    made: Replaying, tmp_path: Path
) -> None:
    """A capture stored before its `read` entry was journaled is still an answer from the broker.

    The takeover journaled no `read` entry, so the capture its result lists alone says so.
    """
    from ithildinruntime.core.keys import broker_read_key
    from tests.support.trading import DEPLOYMENT, RUN

    at = _taken_over(made, tmp_path)
    capture = BlobRef(broker_read_key(DEPLOYMENT, RUN, at, 1), "0" * 64)
    _send_halted(made, at, "the journal refused the sync's read entry", outputs=(capture,))
    _claim_wait_pull(made, at)
    one = only(made.compare(at, made.replayer))
    assert one.end is Compared.UNCOMPARED, one.why
    assert f"a read of positions by {SEND_STAGE}" in one.why


def test_4_a_broker_call_recover_could_not_answer_is_not_compared_after_a_takeover(
    made: Replaying, tmp_path: Path
) -> None:
    """Every unanswered call must be the send stage's, or the decision is not compared."""
    at = _taken_over(made, tmp_path)
    _claim_wait_pull(made, at)
    result = made.compare(at, Changed(made.replayer, lambda i: replace(i, captures=())))
    one = only(result)
    assert one.end is Compared.UNCOMPARED, one.why
    assert "shadow stored no answer at this decision to the broker's calls" in one.why
    # Recover halts on its call, so the replay's send stage reads a halted input and calls nothing.
    assert f"calls: a read of positions by {RECOVER_STAGE}, so the replay" in one.why
    assert pages(made) == [REPLAY_UNCOMPARED.row]


class _AlsoUnanswered(Changed):
    """A replayer whose judge also sees a call recover left unanswered, beside send's own."""

    def __call__(self, inputs, report, judge):
        def also(made: Replayed) -> DecisionCompared:
            extra = ((RECOVER_STAGE, "a read of positions"),)
            return judge(replace(made, unanswered=extra + made.unanswered))

        return super().__call__(inputs, report, also)


def test_4_a_send_call_beside_one_recover_could_not_answer_is_not_compared(
    made: Replaying, tmp_path: Path
) -> None:
    """A takeover's send call sets nothing aside while another stage's call is unanswered."""
    at = _taken_over(made, tmp_path)
    _claim_wait_pull(made, at)
    seen: list[Replayed] = []
    one = only(made.compare(at, _AlsoUnanswered(made.replayer, look=lambda i, m: seen.append(m))))
    assert any(name == SEND_STAGE for name, _ in seen[0].unanswered), seen[0].unanswered
    assert one.end is Compared.UNCOMPARED, one.why
    assert f"a read of positions by {RECOVER_STAGE}" in one.why
    assert pages(made) == [REPLAY_UNCOMPARED.row]


def test_4_a_replayed_risk_halt_still_differs_after_a_takeover(
    made: Replaying, tmp_path: Path
) -> None:
    """A halt on the replay alone in another stage is still compared, whatever pull stands.

    The replay's send stage reads its halted input and calls no broker, so it leaves no call
    unanswered, and the comparison reads the risk stage's halt as it did before the rule.
    """
    at = _taken_over(made, tmp_path)
    _claim_wait_pull(made, at)
    empty = made.folder.parent / "no_stress_moves.toml"
    empty.write_text("")
    one = only(made.compare(at, _replayer(made, stress_moves=empty)))
    assert one.end is Compared.DIFFERS, one.why
    assert one.why.startswith("risk stored a halt on the replay alone: "), one.why


def _refusing(made: Replaying) -> None:
    """Shadow's send stage meets its broker's breaker open, once its claim is its own.

    The breaker is the worker's own, opened by failures recorded just before the send stage
    runs, so its refusal goes through `Breakers.check` as on shadow.
    """
    from tests.test_breaker import opened

    send = made.handlers[SEND_STAGE]
    breakers = made.worker.breakers
    assert breakers is not None

    def refused(item, report):
        if not breakers.broker.open:
            opened(breakers.broker)
        return send(item, report)

    made.handlers[SEND_STAGE] = refused


def _caps_of(monkeypatch: pytest.MonkeyPatch, top: dict) -> None:
    """The run's caps written with `top`'s account-wide fields, such as shadow's draft."""
    import tests.support.trading as trading
    from tests.support.order_world import caps_blob as written

    monkeypatch.setattr(trading, "caps_blob", lambda caps, account: written(caps, account, top))


def _clock_faulted(made: Replaying, monkeypatch: pytest.MonkeyPatch) -> None:
    """Shadow's send stage finds its clock past its bound, before its claim and its sync."""
    from ithildinruntime.execution.order_path import ClockFault

    send = made.handlers[SEND_STAGE]

    def fault() -> datetime:
        raise ClockFault("the clock is 9 seconds from the time servers, past its bound")

    def faulted(item, report):
        with monkeypatch.context() as patched:
            patched.setattr(made.worker.account, "judged", fault)
            return send(item, report)

    made.handlers[SEND_STAGE] = faulted


def test_4_a_breaker_refusal_whose_caps_hold_the_account_is_explained_by_its_own_hold(
    made: Replaying,
) -> None:
    """Caps that name no holding cause hold on every one, so the refusal journals a hold first.

    That hold stops shadow and pages on its own, so it explains the refusal while it stands.
    """
    _refusing(made)
    at = made.decide(0)
    one = only(made.compare(at, made.replayer))
    assert one.end is Compared.EXPLAINED, one.why
    assert UNANSWERED in one.why and "which the hold at entry" in one.why


@pytest.mark.parametrize("pulled", [False, True], ids=["nothing standing", "a pull standing"])
@pytest.mark.parametrize("kind", ["breaker", "read", "clock"])
def test_4_a_send_stage_stopped_before_the_broker_answered_reads_as_shadows_stop(
    every_session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, pulled: bool
) -> None:
    """A breaker's refusal, a failed first read of the sync, or a clock fault, on shadow alone.

    The replay builds no breakers, reads stored answers and reads the decision's own time, so
    it meets none of them. Each reads as `differs`, and a standing pull explains it.
    """
    from ithildinruntime.core import result_key
    from ithildinruntime.execution.brokers.faults import Faults, ReadFault
    from tests.support.trading import DEPLOYMENT, RUN

    # Recover reads the positions first, so the send stage's sync makes the second read.
    faults = Faults(reads={("positions", 2): ReadFault.FAILS}) if kind == "read" else None
    if kind == "breaker":
        # Shadow's caps hold the account on no breaker, so its refusal journals no hold.
        from tests.support.order_world import SHADOW_TOP

        _caps_of(monkeypatch, SHADOW_TOP)
    made = Replaying(every_session, tmp_path, faults=faults)
    if kind == "breaker":
        _refusing(made)
    if kind == "clock":
        _clock_faulted(made, monkeypatch)
    at = made.decide(0)
    sent = made.made.storage.read_result(result_key(DEPLOYMENT, RUN, at, SEND_STAGE), at)
    assert sent.halt is not None
    # Each injection is what halted shadow's send stage, in its own words.
    cause = {"breaker": "breaker", "read": "positions failed with", "clock": "past its bound"}
    assert cause[kind] in sent.halt.reason, sent.halt.reason
    # The decision is at the session's close, so the pull comes at its own time.
    seq = _claim_wait_pull(made, at, timedelta(0)) if pulled else None
    one = only(made.compare(at, made.replayer))
    assert UNANSWERED in one.why, one.why
    if pulled:
        assert one.end is Compared.EXPLAINED, one.why
        assert f"which the kill switch pulled at entry {seq} explains" in one.why
        assert pages(made) == []
    else:
        assert one.end is Compared.DIFFERS, one.why
        assert one.why == (
            f"{SEND_STAGE} stored a halt on shadow alone, {UNANSWERED}: {sent.halt.reason}"
        )
        assert pages(made) == [REPLAY_DIFFERS.row]


def test_4_a_switch_off_journaled_before_the_decision_explains_no_send_halt(
    made: Replaying,
) -> None:
    from ithildinruntime.journal import StrategyOffEntry

    first = made.decide(0)
    # Another strategy switched off before the second decision, so the replay's copy holds it,
    # and it explains that strategy's orders alone.
    journaled(made, StrategyOffEntry("another", "tag", first, "a drill", BY), first)
    second = made.decide(1)
    _send_halted(made, second, "the broker refused the call")
    one = only(made.compare(second, made.replayer))
    assert one.end is Compared.DIFFERS, one.why
    assert one.why == "execution/send stored a halt on shadow alone: the broker refused the call"


@pytest.mark.parametrize(
    ("name", "end"),
    [("another", Compared.EXPLAINED), ("anothr", Compared.DIFFERS)],
    ids=["one that decides later in the run", "a name the run does not run"],
)
def test_4_a_late_switch_off_explains_where_the_run_has_the_strategy_at_any_time(
    name: str, end: Compared, made: Replaying
) -> None:
    """The send stage reads the off switch of every strategy of the run at each decision."""
    from datetime import timedelta

    from ithildinruntime.journal import StrategyOffEntry

    at = made.decide(0)
    journaled(made, StrategyOffEntry(name, "tag", at, "a drill", BY), at)
    _send_halted(made, at, "the broker refused the call")
    others = {at + timedelta(hours=1): ("another",)}
    one = only(made.compare(at, made.replayer, others=others))
    assert one.end is end, one.why


def _replayer(made: Replaying, **changes: object):
    from ithildinruntime.runtime.replay import Replayer
    from tests.support.trading import DEPLOYMENT, RELEASE, RUN, TABLE

    fields: dict[str, object] = {
        "mode": Mode.SHADOW,
        "source": made.made.store,
        "root": made.folder,
        "account": ACCOUNT,
        "deployment": DEPLOYMENT,
        "run": RUN,
        "release": RELEASE,
        "table": TABLE,
        "stress_moves": made.made.records,
        "timer": made.timer,
    }
    return Replayer(**fields | changes)  # type: ignore[arg-type]


# #183: a later decision of a session copies the session's valuation, and so does its replay


def test_183_a_later_decision_in_a_session_matches_its_replay(made: Replaying) -> None:
    from tests.support.trading import DEPLOYMENT, RUN

    first = made.decide(0)
    later = made.decide(0, after=timedelta(minutes=20))

    def value(at: datetime) -> Valuation:
        key = output_key(DEPLOYMENT, RUN, at, RECOVER_STAGE, VALUATION_OUTPUT)
        (found,) = decode_output(made.made.store.get(key), Valuation).entries
        return found

    # Shadow's later recover copied the first decision's valuation.
    assert value(later) == value(first)
    spy = Changed(made.replayer)
    one = only(made.compare(later, spy))
    assert one.end is Compared.MATCHED, one.why
    [inputs] = spy.seen
    assert inputs.earlier == (first,)
    # Without the first decision's files, the replayed recover halts where shadow's did not.
    halts: list[tuple[tuple[str, str | None], ...]] = []

    def judge(replayed: Replayed) -> DecisionCompared:
        halts.append(replayed.halts)
        return one

    made.replayer(replace(inputs, earlier=()), lambda: None, judge)
    (recovered,) = [why for name, why in halts[0] if name == RECOVER_STAGE]
    assert recovered is not None and "is not stored, and stage execution/recover reads it" in (
        recovered
    )


def test_183_a_replay_reads_past_a_halted_earlier_decision(made: Replaying) -> None:
    from ithildinruntime.core import result_key
    from tests.support.replication import LOOKBACK, cut
    from tests.support.trading import DEPLOYMENT, RUN, _caps, _data, _run

    m = made.made
    # The session's first decision halts at recover on caps it cannot read.
    held = cut(made.every_session, m.first, LOOKBACK)
    _caps(m.store, caps_on(m.days[m.first]), made.written)
    key = caps_key(ACCOUNT)
    good = m.store.get(key)
    m.store.replace_if_match(key, b"garbage", sha256_of(b"garbage"), m.store.head(key).etag)
    _data(m.storage, held)
    for name in m.order:
        _run(m.storage, made.handlers[name], name, held.decision_at)
    m.store.replace_if_match(key, good, sha256_of(good), m.store.head(key).etag)
    first = held.decision_at
    halted = m.storage.read_result(result_key(DEPLOYMENT, RUN, first, RECOVER_STAGE), first)
    assert halted is not None and halted.halt is not None
    # The second builds V, and the third copies it.
    second = made.decide(0, after=timedelta(minutes=10))
    third = made.decide(0, after=timedelta(minutes=20))

    def value(at: datetime) -> Valuation:
        key = output_key(DEPLOYMENT, RUN, at, RECOVER_STAGE, VALUATION_OUTPUT)
        (found,) = decode_output(m.store.get(key), Valuation).entries
        return found

    assert value(third) == value(second)
    spy = Changed(made.replayer)
    one = only(made.compare(third, spy))
    [inputs] = spy.seen
    assert inputs.earlier == (first, second)
    assert one.end is Compared.MATCHED, one.why


def test_183_a_copied_valuation_rewritten_since_is_not_compared(made: Replaying) -> None:
    from tests.support.trading import DEPLOYMENT, RUN

    first = made.decide(0)
    later = made.decide(0, after=timedelta(minutes=20))
    key, store = (
        output_key(DEPLOYMENT, RUN, first, RECOVER_STAGE, VALUATION_OUTPUT),
        made.made.store,
    )
    store.replace_if_match(key, b"{}", sha256_of(b"{}"), store.head(key).etag)
    one = only(made.compare(later))
    assert one.end is Compared.UNCOMPARED
    assert one.why.startswith(f"{key} has another SHA-256 than the")


@pytest.mark.parametrize("times", [0, 2])
def test_183_an_earlier_result_with_no_halt_listing_v_other_than_once_halts_the_replayed_recover(
    made: Replaying, times: int
) -> None:
    from ithildinruntime.core import DecisionResult, decode, result_key
    from tests.support.trading import DEPLOYMENT, RUN

    first = made.decide(0)
    later = made.decide(0, after=timedelta(minutes=20))
    spy = Changed(made.replayer)
    assert only(made.compare(later, spy)).end is Compared.MATCHED
    [inputs] = spy.seen
    # The first decision's result, damaged since, holds no halt and lists its valuation 0 or 2
    # times.
    store = made.made.store
    key = result_key(DEPLOYMENT, RUN, first, RECOVER_STAGE)
    stored = decode(store.get(key), DecisionResult)
    value = output_key(DEPLOYMENT, RUN, first, RECOVER_STAGE, VALUATION_OUTPUT)
    (ref,) = [r for r in stored.outputs if r.key == value]
    others = tuple(r for r in stored.outputs if r.key != value)
    damaged = encode(replace(stored, outputs=others + (ref,) * times))
    store.replace_if_match(key, damaged, sha256_of(damaged), store.head(key).etag)
    halts: list[tuple[tuple[str, str | None], ...]] = []

    def judge(replayed: Replayed) -> DecisionCompared:
        halts.append(replayed.halts)
        return DecisionCompared(later, Compared.MATCHED, "")

    # The replay copies the result alone, and its recover halts on it, as shadow's would.
    made.replayer(inputs, lambda: None, judge)
    (recovered,) = [why for name, why in halts[0] if name == RECOVER_STAGE]
    assert recovered == f"{key} lists {value} {times} times, not once"


# Test 5: each decision starts from shadow's journal at its own time


def test_5_the_journal_copy_ends_at_the_first_entry_built_from_the_decision_on(
    made: Replaying,
) -> None:
    from datetime import timedelta

    from ithildinruntime.journal import StrategyOffEntry

    first = made.decide(0)
    # After a clock step, an entry built from the second decision on is followed by one stamped
    # before it. The copy ends before the first, in the journal's order, so it holds neither.
    later = first + timedelta(days=30)
    ahead = journaled(made, StrategyOffEntry("another", "a", later, "a drill", BY), later)
    behind = journaled(made, StrategyOffEntry("another", "b", first, "a drill", BY), first)
    second = made.decide(1)
    spy = Changed(made.replayer)
    made.compare(second, spy)
    [inputs] = spy.seen
    assert [e.seq for e in inputs.journal] == list(range(1, ahead))
    assert behind > ahead


def test_5_two_decisions_in_a_row_each_start_from_shadows_journal(made: Replaying) -> None:
    acks: list[list[str]] = []

    def look(inputs: ReplayInputs, replayed: Replayed) -> None:
        records = [record_of(e) for e in Journal(replayed.store, ACCOUNT).read()]
        acks.append([r.broker_order_id for r in records if type(r).__name__ == "AckEntry"])

    spy = Changed(made.replayer, look=look)
    first = made.decide(0)
    assert only(made.compare(first, spy)).end is Compared.MATCHED
    second = made.decide(1)
    assert only(made.compare(second, spy)).end is Compared.MATCHED
    one, two = spy.seen
    assert all(e.built_at < first for e in one.journal)
    assert all(e.built_at < second for e in two.journal)
    assert max(e.built_at for e in two.journal) == first
    # The second replay's journal holds shadow's acknowledgements of the first decision and the
    # replay's own of the second, and none the first replay wrote.
    # Each replay's journal holds its own two acknowledgements alone, beside shadow's of the
    # decisions before it, so the first replay's never reach the second.
    assert [a.startswith("replay-o-") for a in acks[0]] == [True, True]
    assert sum(a.startswith("replay-o-") for a in acks[1]) == 2
    assert sum(a.startswith("sim-") for a in acks[1]) == 2


# Test 6: the account's own blobs


def test_6_a_strategy_off_on_shadow_is_off_in_the_replay(made: Replaying) -> None:
    from ithildinruntime.core import off_switch_key

    off = encode({"reason": "a drill"})
    made.made.store.create(off_switch_key(ACCOUNT, NAME), off, sha256_of(off))
    at = made.decide(0)
    spy = Changed(made.replayer)
    one = only(made.compare(at, spy))
    assert spy.seen[0].off == (NAME,)
    assert one.end is Compared.MATCHED and "no orders" in one.why


def test_6_caps_rewritten_since_the_verdicts_are_not_compared(made: Replaying) -> None:
    days, first = made.made.days, made.made.first
    at = made.decide(0)
    store, key = made.made.store, caps_key(ACCOUNT)
    blob = caps_blob(replace(caps_on(days[first]), max_open_orders=99), ACCOUNT)
    store.replace_if_match(key, blob, sha256_of(blob), store.head(key).etag)
    one = only(made.compare(at))
    assert one.end is Compared.UNCOMPARED and "rewrote the caps since" in one.why


def test_6_each_release_blob_a_clear_names_is_copied(made: Replaying) -> None:
    at = made.decide(0)
    body = encode({"release": "the owner's"})
    sha = sha256_of(body)
    made.made.store.create(release_key(ACCOUNT, sha), body, sha)
    copied: list[bytes] = []

    def with_clear(inputs: ReplayInputs) -> ReplayInputs:
        return replace(inputs, releases=(sha,))

    def look(inputs: ReplayInputs, replayed: Replayed) -> None:
        copied.append(replayed.store.get(release_key(ACCOUNT, sha)))

    made.compare(at, Changed(made.replayer, with_clear, look))
    assert copied == [body]


def _brokers_trade(made: Replaying, day: int = 0, stands: bool = False) -> tuple[int, str]:
    """Bring a trade of the broker's into the strategy's book before the decisions of `day`.

    It returns the number of the `outside_fill` and the SHA-256 of the owner's blob.
    With `stands`, the switch-off it names is the one in force, so decisions close.
    """
    from ithildinruntime.core import off_switch_key

    store = made.made.store
    at = made.made.days[made.made.first + day]
    now = datetime(at.year, at.month, at.day, 9, tzinfo=UTC)
    reading = journaled(made, read(now), now)
    # A fill bought and sold back at one price, so the broker's account needs no change.
    kept = tuple(
        journaled(made, unmatched_fill(fill(name, name, qty, "45", at=now), reading), now)
        for name, qty in (("x-1", 1), ("x-2", -1))
    )
    version = ('"off-1"', now)
    if stands:
        data = encode({"reason": "a trade"})
        store.create(off_switch_key(ACCOUNT, NAME), data, sha256_of(data))
        found = store.head(off_switch_key(ACCOUNT, NAME))
        version = (found.etag, found.stored_at)
    off = journaled(made, StrategyOffEntry(NAME, *version, "a trade", BY), now)
    body = confirmation(kept, NAME, account=ACCOUNT)
    sha = sha256_of(body)
    store.create(release_key(ACCOUNT, sha), body, sha)
    entry = outside_fill(*kept, off=off, strategy=NAME, account=ACCOUNT)
    return journaled(made, entry, now), sha


def test_6_the_confirmation_an_outside_fill_names_is_copied(made: Replaying) -> None:
    """Without the owner's blob the replay's book would halt where shadow's went on."""
    store = made.made.store
    _, sha = _brokers_trade(made)
    spy = Changed(made.replayer)
    when = made.decide(0)
    recovered = decode(store.get(result_key(DEPLOYMENT, RUN, when, RECOVER_STAGE)), DecisionResult)
    assert recovered.halt is None
    one = only(made.compare(when, spy))
    assert spy.seen[0].releases == (sha,)
    assert one.end is Compared.MATCHED


def test_4_a_close_only_shadow_planned_differs(made: Replaying) -> None:
    """A close is compared beside the decision's own plan, so one the replay did not plan shows."""
    trade, _ = _brokers_trade(made)
    at = stopped_on_shadow(made)
    after = at + timedelta(minutes=1)
    view = Journal(made.made.store, ACCOUNT, WRITER).view()
    seen = view.decisions[view.decided[at]].read
    order = _intent(client_order_id=order_id(NAME, at, 1))
    changes = {"deployment": DEPLOYMENT, "run": RUN, "strategy": NAME, "at": at}
    journaled(made, close(order, fill=trade, read=seen, **changes), after)
    one = only(made.compare(at))
    assert one.end is Compared.DIFFERS, one.why
    assert "shadow planned 1 orders and the replay 0" in one.why


@pytest.mark.parametrize("told", [True, False])
def test_4_a_close_shadow_sent_is_planned_by_the_replay_too(made: Replaying, told: bool) -> None:
    """The replay's off switch reads as the version the trade names, so its close matches.

    Under a tag of the replay's own it would read as a later switch-off, which ends the close.
    """
    from ithildinruntime.core import off_switch_key

    made.decide(0)
    # A switch-off and a switch-on before the trade, whose version the replay must not take.
    day = made.made.days[made.made.first + 1]
    early = datetime(day.year, day.month, day.day, 8, tzinfo=UTC)
    journaled(made, StrategyOffEntry(NAME, '"off-0"', early, "a check", BY), early)
    journaled(made, StrategyOnEntry(NAME, '"off-0"', early, "over", BY), early)
    trade, _ = _brokers_trade(made, day=1, stands=True)
    # A switch-off stored before the trade's own and journaled after it, which never stood.
    late = datetime.combine(day, datetime.min.time(), UTC).replace(hour=9)
    journaled(made, StrategyOffEntry(NAME, '"off-1"', early, "at once", BY), late)
    at = made.decide(1)
    # A person declines the close after the decision, under a version newer than the trade's.
    after = made.made.store.head(off_switch_key(ACCOUNT, NAME)).stored_at + timedelta(days=1)
    declined = StrategyOffEntry(NAME, '"off-2"', after, "leave it", BY)
    journaled(made, declined, at + timedelta(minutes=5))
    journal = Journal(made.made.store, ACCOUNT)
    (entry,) = journal.view().closes.values()
    assert entry.fill == trade and entry.decision_at == at and len(entry.orders) == 2
    seen: list[ReplayInputs] = []

    def change(inputs: ReplayInputs) -> ReplayInputs:
        seen.append(inputs)
        return inputs if told else replace(inputs, off_versions={})

    one = only(made.compare(at, Changed(made.replayer, change)))
    assert one.end is (Compared.MATCHED if told else Compared.DIFFERS), one.why
    assert ("same 2 orders" in one.why) is told
    stored = made.made.store.head(off_switch_key(ACCOUNT, NAME))
    assert seen[0].off_versions == {NAME: (stored.etag, stored.stored_at)}


def test_6_each_read_that_can_show_an_order_in_doubt_is_copied(
    every_session, tmp_path: Path
) -> None:
    """Recover reads each back before it gives an order up, so the replay's recover does too."""
    from ithildinruntime.execution.brokers.faults import Faults, OrderFault
    from tests.support.replication import LOOKBACK, cut

    probe = Replaying(every_session, tmp_path / "probe")
    # Ahead of the cancel cutoff, so the send stage looks the order up and stores each answer.
    early = timedelta(minutes=20)
    first = cut(every_session, probe.made.first, LOOKBACK).decision_at - early
    name = order_id(NAME, first, 1)
    made = Replaying(every_session, tmp_path, faults=Faults(orders={name: OrderFault.LOSE_REQUEST}))
    assert made.decide(0, before=early) == first
    store = made.made.store
    view = Journal(store, ACCOUNT).view()
    assert view.orders[name].state is OrderState.IN_DOUBT
    named = view.broker_reads(name)
    assert named
    at = made.decide(1)
    assert Journal(store, ACCOUNT).view().orders[name].state is OrderState.LOST
    copied: list[bool] = []

    def look(inputs: ReplayInputs, replayed: Replayed) -> None:
        copied.extend(replayed.store.get(ref.key) == store.get(ref.key) for ref in named)
        assert Journal(replayed.store, ACCOUNT).view().orders[name].state is OrderState.LOST

    spy = Changed(made.replayer, look=look)
    one = only(made.compare(at, spy))
    assert one.end is Compared.MATCHED, one.why
    assert len(copied) == len(named) and all(copied)

    # A file rewritten or gone since is met by recover as it stands, which halts the replay's
    # recover where it reads that file back, and leaves every other decision compared.
    [inputs] = spy.seen
    key = named[0].key

    def doubted(replayed: Replayed) -> DecisionCompared:
        assert Journal(replayed.store, ACCOUNT).view().orders[name].state is OrderState.IN_DOUBT
        why = decode(
            replayed.store.get(result_key(DEPLOYMENT, RUN, at, RECOVER_STAGE)), DecisionResult
        ).halt
        assert why is not None
        halts.append(why.reason)
        return one

    halts: list[str] = []
    store.replace_if_match(key, b"{}", sha256_of(b"{}"), store.head(key).etag)
    made.replayer(inputs, lambda: None, doubted)
    store._path(key).unlink()
    made.replayer(inputs, lambda: None, doubted)
    assert f"{key} could not be judged: its bytes are not the ones" in halts[0]
    assert f"{key} could not be judged: the store holds nothing there" in halts[1]


def test_6_a_decision_after_shadows_first_send_takes_the_free_lease_and_sends(
    made: Replaying,
) -> None:
    acks: list[str] = []

    def look(inputs: ReplayInputs, replayed: Replayed) -> None:
        records = [record_of(e) for e in Journal(replayed.store, ACCOUNT).read()]
        assert any(type(r).__name__ == "SendingEntry" for r in records[: len(inputs.journal)])
        acks.extend(r.broker_order_id for r in records if type(r).__name__ == "AckEntry")

    made.decide(0)
    at = made.decide(1)
    assert only(made.compare(at, Changed(made.replayer, look=look))).end is Compared.MATCHED
    assert sum(a.startswith("replay-o-") for a in acks) == 2


def _with_clear(inputs: ReplayInputs) -> ReplayInputs:
    """A clear in the journal copy naming a release blob that is not stored."""
    return replace(inputs, releases=("0" * 64,))


def test_6_a_release_blob_that_is_not_stored_is_skipped(made: Replaying) -> None:
    at = made.decide(0)
    assert only(made.compare(at, Changed(made.replayer, _with_clear))).end is Compared.MATCHED


def test_6_a_release_blob_that_cannot_be_read_is_not_compared(made: Replaying) -> None:
    at = made.decide(0)
    sha = "0" * 64
    unreadable = _Unreadable(made.made.store, release_key(ACCOUNT, sha))
    one = only(made.compare(at, Changed(_replayer(made, source=unreadable), _with_clear)))
    assert one.end is Compared.UNCOMPARED, one.why
    assert one.why == f"{release_key(ACCOUNT, sha)} could not be read: StoreUnavailable"


def test_a_read_of_the_runs_bucket_s3_drops_is_tried_again_by_the_replay(made: Replaying) -> None:
    """#988: the replayer's first read of every key it copies is dropped, and it still compares."""
    from ithildinruntime.runtime.monitoring_worker import _TriedAgain

    at = made.decide(0)
    dropping = _FirstDropped(made.made.store)
    # Each wait is longer than the deadline, which each read has to itself.
    timer = Timer()
    storage = Storage(
        dropping,
        timer=timer,
        pause=lambda seconds: timer.move(21),
        retry=Retry(timedelta(seconds=20), 0.5, 4.0),
        alerts=made.channel,
        owner_step="nothing to do: a test",
    )
    one = only(made.compare(at, _replayer(made, source=_TriedAgain(storage))))
    assert one.end is Compared.MATCHED, one.why
    assert len(dropping.seen) > 1


def test_6_a_doubted_file_the_store_does_not_answer_for_is_not_compared(made: Replaying) -> None:
    """Left out, it would read as a missing file, and the replay's recover would halt on it."""
    at = made.decide(0)
    ref = BlobRef("runs/shadow/elsewhere/lookup-1.json", "0" * 64)
    unreadable = _Unreadable(made.made.store, ref.key)
    doubted = Changed(_replayer(made, source=unreadable), lambda i: replace(i, doubted=(ref,)))
    one = only(made.compare(at, doubted))
    assert one.end is Compared.UNCOMPARED, one.why
    assert one.why == f"{ref.key} could not be read: StoreUnavailable"


def test_6_a_release_blob_whose_bytes_are_not_its_keys_is_not_compared(made: Replaying) -> None:
    at = made.decide(0)
    body = encode({"release": "other bytes"})
    made.made.store.create(release_key(ACCOUNT, "0" * 64), body, sha256_of(body))
    one = only(made.compare(at, Changed(made.replayer, _with_clear)))
    assert one.end is Compared.UNCOMPARED, one.why
    assert one.why == f"{release_key(ACCOUNT, '0' * 64)} has another SHA-256 than its key names"


class _Unreadable:
    """Shadow's store, which cannot read one key, as during a fault of S3."""

    def __init__(self, store, key: str) -> None:
        self._store = store
        self._key = key

    def __getattr__(self, name: str):
        return getattr(self._store, name)

    def get(self, key: str) -> bytes:
        if key == self._key:
            raise StoreUnavailable(key, "Timeout")
        return self._store.get(key)


class _FirstDropped:
    """Shadow's store, whose first read of each key is dropped, as by a closed connection."""

    def __init__(self, store) -> None:
        self._store = store
        self.seen: set[str] = set()

    def get(self, key: str) -> bytes:
        if key not in self.seen:
            self.seen.add(key)
            raise StoreUnavailable(key, "no answer: ConnectionClosedError")
        return self._store.get(key)


# The replay's checks of what it reads


def test_a_snapshot_data_does_not_list_is_not_compared(made: Replaying) -> None:
    at = made.decide(0)
    other = BlobRef("runs/shadow/elsewhere/snapshot.json", "0" * 64)
    one = only(made.compare(at, Changed(made.replayer, lambda i: replace(i, snapshot=other))))
    assert one.end is Compared.UNCOMPARED and "lists no snapshot with the SHA-256" in one.why


def test_an_output_of_data_rewritten_since_is_not_compared(made: Replaying) -> None:
    from ithildinruntime.core import DATA_STAGE, result_key
    from tests.support.trading import DEPLOYMENT, RUN

    at = made.decide(0)
    found = made.made.storage.read_result(result_key(DEPLOYMENT, RUN, at, DATA_STAGE), at)
    assert found is not None and found.outputs
    key, store = found.outputs[0].key, made.made.store
    store.replace_if_match(key, b"{}", sha256_of(b"{}"), store.head(key).etag)
    one = only(made.compare(at))
    assert one.end is Compared.UNCOMPARED
    assert one.why.startswith(f"{key} has another SHA-256 than the")


def test_a_capture_whose_bytes_differ_from_its_named_sha256_is_not_compared(
    made: Replaying,
) -> None:
    at = made.decide(0)

    def wrong(inputs: ReplayInputs) -> ReplayInputs:
        first = replace(inputs.captures[0], sha256="0" * 64)
        return replace(inputs, captures=(first, *inputs.captures[1:]))

    one = only(made.compare(at, Changed(made.replayer, wrong)))
    assert one.end is Compared.UNCOMPARED and "has another SHA-256 than the 000" in one.why


def test_a_fault_of_the_folder_during_a_stage_is_not_compared(made: Replaying) -> None:
    from ithildinruntime.adapters import FolderStore
    from ithildinruntime.runtime.replay import Replayer

    class Full(FolderStore):
        def create(self, key: str, data: bytes, sha256: str) -> str:
            if "/risk/" in key:
                raise StoreUnavailable(key, "OSError: no space left on the device")
            return super().create(key, data, sha256)

    class OnAFullMount(Replayer):
        def _folder(self, folder: Path) -> FolderStore:
            return Full(folder)

    class Moving(type(made.timer)):
        """A timer that moves a second at each reading, so a retry reaches its deadline."""

        def monotonic(self) -> float:
            self.elapsed += 1
            return self.elapsed

    at = made.decide(0)
    base = _replayer(made, timer=Moving(made.timer.at))
    full = OnAFullMount.__new__(OnAFullMount)
    full.__dict__.update(base.__dict__)
    one = only(made.compare(at, full))
    assert one.end is Compared.UNCOMPARED, one.why
    assert one.why.startswith("the replay's folder failed during a stage: runs/")


def test_a_stage_the_send_stage_reads_with_no_handler_in_the_replay_is_not_compared(
    made: Replaying, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = made.decide(0)
    monkeypatch.setattr("ithildinruntime.runtime.replay.alpha_handlers", lambda **made: {})
    one = only(made.compare(at))
    assert one.end is Compared.UNCOMPARED
    assert one.why.startswith("the replay runs no alpha/chan_bollinger, which the send stage")


def test_the_folder_of_test_1s_first_decision_stays_far_under_the_limit(made: Replaying) -> None:
    from ithildinruntime.runtime.replay import PAGE, REPLAY_LIMIT

    used: list[int] = []
    at = made.decide(0)
    made.compare(at, Changed(made.replayer, look=lambda i, r: used.append(r.used)))
    (one,) = used
    assert one % PAGE == 0 and 0 < one < REPLAY_LIMIT // 100
    assert pages(made) == []


def test_a_folder_past_three_quarters_of_its_limit_pages_once(every_session, tmp_path) -> None:
    from ithildinruntime.monitoring import REPLAY_FULL

    first = Replaying(every_session, tmp_path / "first")
    used: list[int] = []
    at = first.decide(0)
    first.compare(at, Changed(first.replayer, look=lambda i, r: used.append(r.used)))
    # A limit the same replay fills to five sixths, past three quarters and short of full.
    near = Replaying(every_session, tmp_path / "near", limit=used[0] + used[0] // 5)
    at = near.decide(0)
    assert only(near.compare(at)).end is Compared.MATCHED
    assert pages(near) == [REPLAY_FULL.row]
    assert f"took {used[0]} of its folder's" in near.channel.alarms[0].reason
    near.compare(at)
    assert pages(near) == [REPLAY_FULL.row]


@pytest.mark.parametrize(("short", "paged"), [(0, False), (1, True)], ids=["at", "past"])
def test_the_folder_pages_only_past_the_share_every_limit_counts_as_near(
    every_session, tmp_path, short: int, paged: bool
) -> None:
    from ithildinruntime.monitoring import REPLAY_FULL
    from ithildinruntime.monitoring.load import NEAR

    first = Replaying(every_session, tmp_path / "first")
    used: list[int] = []
    at = first.decide(0)
    first.compare(at, Changed(first.replayer, look=lambda i, r: used.append(r.used)))
    # The smallest limit the replay fills to `NEAR` or less, and one byte under it.
    limit = math.ceil(used[0] / NEAR) - short
    assert (used[0] > NEAR * limit) is paged
    made = Replaying(every_session, tmp_path / "made", limit=limit)
    at = made.decide(0)
    assert only(made.compare(at)).end is Compared.MATCHED
    assert pages(made) == ([REPLAY_FULL.row] if paged else [])


# Test 7 and 8: the replay's own folder


def test_7_a_folder_past_its_size_is_not_compared_and_removed(every_session, tmp_path) -> None:
    made = Replaying(every_session, tmp_path, limit=1_000)
    at = made.decide(0)
    one = only(made.compare(at))
    assert one.end is Compared.UNCOMPARED and "passed its 1000 bytes" in one.why
    assert list(made.folder.iterdir()) == []


def test_7_the_folder_is_gone_after_a_replay_that_matched(made: Replaying) -> None:
    at = made.decide(0)
    assert only(made.compare(at)).end is Compared.MATCHED
    assert list(made.folder.iterdir()) == []


class _Refusing:
    """Shadow's store, which refuses every write, as the replay must never write to it."""

    def __init__(self, store) -> None:
        self._store = store
        self.writes = 0

    def __getattr__(self, name: str):
        return getattr(self._store, name)

    def create(self, key: str, data: bytes, sha256: str) -> str:
        self.writes += 1
        raise StoreUnavailable("shadow's store takes no write from the replay")

    def replace_if_match(self, key: str, data: bytes, sha256: str, etag: str) -> str:
        self.writes += 1
        raise StoreUnavailable("shadow's store takes no write from the replay")


def test_8_the_replay_writes_nothing_outside_its_folder(made: Replaying) -> None:
    at = made.decide(0)
    refusing = _Refusing(made.made.store)
    assert only(made.compare(at, _replayer(made, source=refusing))).end is Compared.MATCHED
    assert refusing.writes == 0


def test_8_a_second_attempt_starts_from_an_empty_folder(made: Replaying) -> None:
    at = made.decide(0)
    left = made.folder / "replay-left" / "journal"
    left.mkdir(parents=True)
    (left / "x.json").write_text("{}")
    folders: list[list[str]] = []

    def look(inputs: ReplayInputs, replayed: Replayed) -> None:
        folders.append(sorted(p.name for p in made.folder.iterdir()))
        # The replay's own store refuses a key it already holds, so nothing was there before.
        with pytest.raises(KeyExists):
            data = encode(inputs.journal[0])
            replayed.store.create(
                f"journal/{ACCOUNT}/{inputs.journal[0].seq:012d}.json", data, sha256_of(data)
            )

    spy = Changed(made.replayer, look=look)
    made.compare(at, spy)
    made.replayer(spy.seen[0], lambda: None, lambda replayed: look(spy.seen[0], replayed))
    assert len(folders) == 2
    assert all(len(names) == 1 and names[0] != "replay-left" for names in folders)
    assert folders[0] != folders[1]
    assert list(made.folder.iterdir()) == []


# #659: the account's settings, which recover reads from its format 3 on


def _recover_stored(made: Replaying, at: datetime, format: int) -> None:
    """Rewrite shadow's stored recover result at `at` as one of `format`, with no settings read."""
    from ithildinruntime.core import (
        RECOVER_STAGE,
        SETTINGS_OUTPUT,
        DecisionResult,
        decode,
        result_key,
    )
    from tests.support.trading import DEPLOYMENT, RUN

    store, key = made.made.store, result_key(DEPLOYMENT, RUN, at, RECOVER_STAGE)
    found = decode(store.get(key), DecisionResult)
    outputs = tuple(o for o in found.outputs if not o.key.endswith(f"/{SETTINGS_OUTPUT}.json"))
    assert len(outputs) == len(found.outputs) - 1
    data = encode(replace(found, header=replace(found.header, format=format), outputs=outputs))
    store.replace_if_match(key, data, sha256_of(data), store.head(key).etag)


def test_659_a_recover_of_the_settings_format_with_no_settings_read_is_not_compared(
    made: Replaying,
) -> None:
    from ithildinruntime.core import RECOVER_SETTINGS_FORMAT

    at = made.decide(0)
    _recover_stored(made, at, RECOVER_SETTINGS_FORMAT)
    one = only(made.compare(at))
    assert one.end is Compared.UNCOMPARED
    assert "a read of the account's settings" in one.why


def test_659_a_recover_of_a_format_before_the_settings_replays_with_no_read(
    made: Replaying,
) -> None:
    from ithildinruntime.core import RECOVER_SETTINGS_FORMAT

    at = made.decide(0)
    _recover_stored(made, at, RECOVER_SETTINGS_FORMAT - 1)
    one = only(made.compare(at))
    assert "a read of the account's settings" not in one.why
    assert one.end is not Compared.UNCOMPARED, one.why
