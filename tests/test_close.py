"""Execution's read after the close, #151.

A session's last decision reads the broker once the close has passed, journals
what it finds as recover does, reconciles, and stores which orders of the
session settled. The supervisor waits for its result before it stores the
run's stop, because the stage is a row of the table. Every figure is made up.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from ithildinruntime.core import (
    ACCOUNT_OUTPUT,
    AFTER_CLOSE_OUTPUT,
    CLOSE_STAGE,
    MONITORING_STAGE,
    RECOVER_STAGE,
    SEND_STAGE,
    SETTINGS_OUTPUT,
    AccountRead,
    AfterClose,
    Broker,
    DecisionResult,
    Halt,
    OrderIntent,
    OrderState,
    OrderType,
    StageKind,
    Stopped,
    TimeInForce,
    account_halts_prefix,
    attempt_key,
    capture_claim_key,
    decode_output,
    encode,
    output_key,
    result_key,
)
from ithildinruntime.execution.alarms import CLOSE_READ, LONE_LEG
from ithildinruntime.execution.brokers.alpaca import CALL_DEADLINE
from ithildinruntime.execution.brokers.faults import (
    EditCash,
    Faults,
    ForeignOrder,
    OrderFault,
    ReadFault,
)
from ithildinruntime.execution.close import HANDOFF, READ_AFTER, CloseStage, lone_legs
from ithildinruntime.execution.recover import fills_since
from ithildinruntime.journal import TakeoverEntry
from ithildinruntime.runtime.deployment import stage_table
from ithildinruntime.runtime.execution_worker import CLOSE_ROW, RECOVER_ROW
from ithildinruntime.runtime.loop import Item
from ithildinruntime.runtime.supervisor.deadline import IN_FLIGHT_AFTER_CLOSE
from tests.support import gates
from tests.support.order_world import order
from tests.support.recover_world import HASHES, RecoverWorld, Waits
from tests.support.sim_world import ACCOUNT, DEPLOYMENT, GLD, USO, close_of
from tests.test_recover import DAYS, READS, doctored, flat_prices
from tests.test_risk import CHAN

MOC, MARKET = (OrderType.MARKET_ON_CLOSE, TimeInForce.CLS), (OrderType.MARKET, TimeInForce.DAY)


def stage(
    world: RecoverWorld,
    brokers: Callable[[datetime], Broker] | Halt | None = None,
    decisions: tuple[datetime, ...] = (),
    reported: Halt | None = None,
    holds_settings: bool = False,
    may_skip_whitelist: bool = False,
) -> CloseStage:
    return CloseStage(
        world.account,
        brokers or (lambda at: world.broker()),
        world.storage(),
        world.clock,  # type: ignore[arg-type]
        stage=CLOSE_STAGE,
        kind=StageKind.CAPTURING,
        decisions=decisions,
        deployment=DEPLOYMENT,
        run=world.run,
        release=world.release,
        config_hashes=HASHES,
        holds_settings=holds_settings,
        may_skip_whitelist=may_skip_whitelist,
        reported=reported,
    )


def closed(world: RecoverWorld, made: CloseStage | None = None) -> DecisionResult:
    """The read after the close of the newest decision, stored as the loop stores it."""
    result = (made or stage(world))(Item(world.at, CLOSE_STAGE), Waits())
    world.store.put(result_key(DEPLOYMENT, world.run, world.at, CLOSE_STAGE), encode(result))
    return result


def after_close(world: RecoverWorld) -> AfterClose:
    key = output_key(DEPLOYMENT, world.run, world.at, CLOSE_STAGE, AFTER_CLOSE_OUTPUT)
    (found,) = decode_output(world.store.blobs[key], AfterClose).entries
    return found


def traded(*legs: tuple[int, str, tuple]) -> tuple[RecoverWorld, tuple[OrderIntent, ...]]:
    """A decision 20 minutes before the close of `DAYS[1]`, with each leg sent."""
    world = RecoverWorld(flat_prices(5))
    at = close_of(DAYS[1]) - timedelta(minutes=20)
    wanted = [
        order(n, qty, instrument, at=at, kind=kind, tif=tif)
        for n, (qty, instrument, (kind, tif)) in enumerate(legs, start=1)
    ]
    planned = world.decide(at, wanted)
    for intent in planned:
        world.send(intent)
    return world, planned


def names(*orders: OrderIntent) -> tuple[str, ...]:
    return tuple(o.client_order_id for o in orders)


# The row, and the supervisor's wait


def test_the_close_row_reads_send_and_recover_follows_it() -> None:
    assert (CLOSE_ROW.inputs, CLOSE_ROW.keeps_order, CLOSE_ROW.kind) == (
        (SEND_STAGE,),
        True,
        StageKind.CAPTURING,
    )
    assert RECOVER_ROW.follows == (SEND_STAGE, CLOSE_STAGE)


def test_every_deployments_table_holds_the_close_and_monitoring_reads_none_of_it() -> None:
    table = stage_table([CHAN])
    assert table.stage(CLOSE_STAGE) == CLOSE_ROW
    # So a decision's ping never waits for the close, and the supervisor, which
    # waits for every stage of the table, waits for it before it stores the run's stop.
    assert CLOSE_STAGE not in table.stage(MONITORING_STAGE).inputs
    assert RECOVER_STAGE in table.stage(MONITORING_STAGE).inputs


# A session's other decisions


def test_a_decision_that_is_not_its_sessions_last_reads_nothing() -> None:
    world, _ = traded((5, GLD, MOC))
    later = close_of(DAYS[1]) - timedelta(minutes=5)
    clock, calls, rows = world.clock.at, world.log.calls, len(world.rows())
    result = closed(world, stage(world, decisions=(world.at, later)))
    assert result.halt is None and result.outputs == ()
    # No wait, no read of the broker and no entry.
    assert (world.clock.at, world.log.calls, len(world.rows())) == (clock, calls, rows)


def test_a_decision_of_another_session_does_not_make_one_not_its_sessions_last() -> None:
    world, _ = traded((5, GLD, MOC))
    result = closed(world, stage(world, decisions=(world.at, close_of(DAYS[2]))))
    assert result.halt is None
    assert after_close(world).session == DAYS[1]


# The session's last decision


def test_the_last_decision_reads_after_the_close_and_names_what_settled() -> None:
    world, planned = traded((5, GLD, MARKET), (-3, USO, MOC))
    before = len(world.rows())
    result = closed(world)
    assert result.halt is None, result.halt.reason
    # It waited for the close and the five minutes 06-runtime.md's `### After the close` gives.
    assert (
        world.clock.at == close_of(DAYS[1]) + timedelta(minutes=5) == close_of(DAYS[1]) + READ_AFTER
    )
    keys = [ref.key.rpartition("/")[2] for ref in result.outputs]
    assert keys == [
        f"{ACCOUNT_OUTPUT}.json",
        f"{SETTINGS_OUTPUT}.json",
        f"{AFTER_CLOSE_OUTPUT}.json",
    ]
    # The market order's fill, which the send stage left to the next read.
    assert world.kinds(before) == ["read", "fill"]
    found = after_close(world)
    # The market order filled at once. The market-on-close order is still working, since the
    # decision's prices hold no close of its session, as on shadow.
    assert found == AfterClose(DAYS[1], before + 1, names(planned[0]), names(planned[1]))
    view = world.view()
    assert view.reads[found.read].stage == CLOSE_STAGE
    assert view.orders[planned[1].client_order_id].state is OrderState.ACKNOWLEDGED


def test_the_next_sessions_recover_journals_the_closing_auctions_fill() -> None:
    world, planned = traded((5, GLD, MOC))
    assert closed(world).halt is None
    world.decide(close_of(DAYS[2]) - timedelta(minutes=20))
    assert world.view().orders[planned[0].client_order_id].state is OrderState.FILLED


def test_a_second_attempt_goes_on_from_the_first_ones_files() -> None:
    world, _ = traded((5, GLD, MOC))
    first = closed(world)
    rows = len(world.rows())
    again = closed(world)
    assert again == first
    # The read entry names the first capture, so nothing more is journaled.
    assert len(world.rows()) == rows


def test_a_read_after_its_close_waits_for_nothing() -> None:
    world, _ = traded((5, GLD, MOC))
    world.clock.at = close_of(DAYS[1]) + timedelta(hours=2)
    assert closed(world).halt is None
    assert world.clock.at == close_of(DAYS[1]) + timedelta(hours=2)


# One instance reads, and the other stands by


def claim(world: RecoverWorld, attempt: int = 1) -> str:
    return capture_claim_key(DEPLOYMENT, world.run, world.at, CLOSE_STAGE, attempt)


def later_capture(world: RecoverWorld) -> str:
    return attempt_key(DEPLOYMENT, world.run, world.at, CLOSE_STAGE, ACCOUNT_OUTPUT, 2)


def test_two_close_stages_whose_clocks_wake_together_read_once_and_page_nothing() -> None:
    world, _ = traded((5, GLD, MOC))
    sent = list(world.alarms.sent)
    first = closed(world, stage(world))
    rows, calls = len(world.rows()), world.log.calls
    # The second instance's clock woke at the same close and READ_AFTER as the first's.
    world.clock.at = close_of(DAYS[1]) + READ_AFTER
    second = stage(world)(Item(world.at, CLOSE_STAGE), Waits())
    assert first.halt is None and second == first
    assert claim(world) in world.store.blobs
    assert later_capture(world) not in world.store.blobs
    # The standby read no broker, journaled nothing and paged nothing.
    assert (len(world.rows()), world.log.calls, world.alarms.sent) == (rows, calls, sent)
    # It waited the handoff past the close and READ_AFTER before it read the stored result.
    assert world.clock.at == close_of(DAYS[1]) + READ_AFTER + HANDOFF


def test_a_standby_returns_the_holders_halt_and_pages_nothing() -> None:
    world, _ = traded((5, GLD, MOC))
    halted = closed(world, stage(world, brokers=Halt("the table's row is another")))
    assert halted.halt is not None
    pages = [a for a in world.alarms.alarms if a.cause.startswith("execution.close-read")]
    assert len(pages) == 1
    again = stage(world)(Item(world.at, CLOSE_STAGE), Waits())
    assert again == halted
    assert [a for a in world.alarms.alarms if a.cause.startswith("execution.close-read")] == pages


def test_a_standby_whose_holder_died_before_its_capture_claims_again_and_reads_once() -> None:
    world, _ = traded((5, GLD, MOC))
    world.store.put(claim(world), b'{"format":1,"token":"a holder that died"}')
    sent = list(world.alarms.sent)
    result = closed(world)
    assert result.halt is None
    assert claim(world, 2) in world.store.blobs
    assert later_capture(world) not in world.store.blobs
    assert world.alarms.sent == sent
    assert world.clock.at == close_of(DAYS[1]) + READ_AFTER + HANDOFF


def test_a_standby_after_a_holder_that_stored_its_capture_pages_a_crash_or_a_slow_holder() -> None:
    world, _ = traded((5, GLD, MOC))
    # The holder stores its capture and journals its read, and dies before its result.
    assert stage(world)(Item(world.at, CLOSE_STAGE), Waits()).halt is None
    result = closed(world)
    assert result.halt is None
    assert claim(world, 2) in world.store.blobs
    assert later_capture(world) in world.store.blobs
    # One page for each capture the standby read again: the account's and its settings'.
    pages = [a for a in world.alarms.alarms if a.cause.startswith("storage.later-capture")]
    assert sorted(p.cause.rpartition("/")[2] for p in pages) == ["account.json", "settings.json"]
    for page in pages:
        assert page.reason.endswith(
            "came differ, as on a second attempt after a crash, "
            "or a standby's read after the claim's holder took past the handoff"
        )


def test_a_stop_during_the_standbys_wait_ends_it_having_written_nothing() -> None:
    world, _ = traded((5, GLD, MOC))
    world.store.put(claim(world), b'{"format":1,"token":"another holder"}')
    start = close_of(DAYS[1]) + READ_AFTER
    rows, calls, blobs = len(world.rows()), world.log.calls, dict(world.store.blobs)

    def wait(at: datetime, report: object) -> None:
        if at > start:
            raise Stopped()
        world.clock.at = max(at, world.clock.at)

    world.clock.wait_until = wait  # type: ignore[method-assign]
    with pytest.raises(Stopped):
        stage(world)(Item(world.at, CLOSE_STAGE), Waits())
    assert (len(world.rows()), world.log.calls, dict(world.store.blobs)) == (rows, calls, blobs)


def test_a_decision_that_is_not_its_sessions_last_writes_no_claim() -> None:
    world, _ = traded((5, GLD, MOC))
    later = close_of(DAYS[1]) - timedelta(minutes=5)
    assert closed(world, stage(world, decisions=(world.at, later))).halt is None
    assert claim(world) not in world.store.blobs


def test_s3_not_answering_the_claim_still_reads() -> None:
    world, _ = traded((5, GLD, MOC))
    world.store.refuse(("create", claim(world)))
    result = closed(world)
    world.store.before = lambda number, op, key: None
    assert result.halt is None
    assert claim(world) not in world.store.blobs
    keys = [ref.key.rpartition("/")[2] for ref in result.outputs]
    assert keys == [
        f"{ACCOUNT_OUTPUT}.json",
        f"{SETTINGS_OUTPUT}.json",
        f"{AFTER_CLOSE_OUTPUT}.json",
    ]


def test_the_handoff_outlasts_three_times_the_five_reads_at_the_brokers_call_deadline() -> None:
    # Shadow's reads took about a second. Paper's broker may take CALL_DEADLINE on each of five.
    assert HANDOFF >= 3 * 5 * timedelta(seconds=CALL_DEADLINE)


def test_a_dead_holders_standby_reads_before_the_outcome_match_lets_the_run_stop() -> None:
    # So a holder that dies delays the close's result and not the run's stop or its stall page,
    # even where the standby's five reads each take the broker's whole call deadline.
    assert READ_AFTER + HANDOFF + 5 * timedelta(seconds=CALL_DEADLINE) < IN_FLIGHT_AFTER_CLOSE


# What halts it


def test_no_broker_halts_the_read_and_pages_nothing() -> None:
    world, _ = traded((5, GLD, MOC))
    sent = list(world.alarms.sent)
    none = Halt("no broker is built on shadow")
    result = closed(world, stage(world, brokers=none, reported=none))
    assert result.halt is not None and result.halt.reason == "no broker is built on shadow"
    # Recover pages that halt at every decision, so the read does not page it again.
    assert world.alarms.sent == sent


def test_a_halt_given_as_the_broker_that_recover_does_not_page_pages() -> None:
    world, _ = traded((5, GLD, MOC))
    result = closed(world, stage(world, brokers=Halt("the table's row is another")))
    assert result.halt is not None
    assert any(a.cause.startswith("execution.close-read") for a in world.alarms.alarms)


def test_a_wrong_row_on_a_run_with_no_broker_still_pages() -> None:
    world, _ = traded((5, GLD, MOC))
    none = Halt("no broker is built on shadow")
    result = closed(world, stage(world, brokers=Halt("the table's row is another"), reported=none))
    assert result.halt is not None and result.halt.reason.startswith("the table's row is another")
    pages = [a for a in world.alarms.alarms if a.cause.startswith("execution.close-read")]
    assert len(pages) == 1


def test_a_stop_during_the_wait_ends_it_before_anything_is_written() -> None:
    world, _ = traded((5, GLD, MOC))
    rows, calls, blobs = len(world.rows()), world.log.calls, dict(world.store.blobs)

    def stopped(at: datetime, report: object) -> None:
        raise Stopped()

    world.clock.wait_until = stopped  # type: ignore[method-assign]
    with pytest.raises(Stopped):
        stage(world)(Item(world.at, CLOSE_STAGE), Waits())
    assert (len(world.rows()), world.log.calls, dict(world.store.blobs)) == (rows, calls, blobs)


def test_a_second_attempt_where_the_account_moved_halts_and_journals_its_read_alone() -> None:
    world, _ = traded((5, GLD, MOC))
    # The first attempt stores its capture and journals its read, and no result is stored.
    assert stage(world)(Item(world.at, CLOSE_STAGE), Waits()).halt is None
    rows = len(world.rows())
    off = doctored(world, account=lambda: replace(world.broker().account(), cash=Decimal(1)))
    result = stage(world, brokers=off)(Item(world.at, CLOSE_STAGE), Waits())
    assert result.halt is not None
    assert "differ in cash, so the account may have moved between two attempts at the read " in (
        result.halt.reason
    )
    assert world.kinds(rows) == ["read"]


def test_a_difference_after_the_close_halts_and_pages_once_in_a_process() -> None:
    world, _ = traded((5, GLD, MOC))
    off = doctored(world, account=lambda: replace(world.broker().account(), cash=Decimal(1)))
    made = stage(world, brokers=off)
    result = closed(world, made)
    assert result.halt is not None
    assert result.halt.reason.startswith(f"after the close of {DAYS[1].isoformat()}, the book")
    assert "cash is" in result.halt.reason
    pages = [a for a in world.alarms.alarms if a.cause.startswith("execution.close-read")]
    assert [a.reason for a in pages] == [f"account sim-1: {result.halt.reason}"]
    made(Item(world.at, CLOSE_STAGE), Waits())
    assert len([a for a in world.alarms.alarms if a.cause.startswith("execution.close-read")]) == 1


def test_a_broker_passed_as_reported_silences_nothing() -> None:
    world, _ = traded((5, GLD, MOC))
    off = doctored(world, account=lambda: replace(world.broker().account(), cash=Decimal(1)))
    # Only a Halt that recover already pages may go unpaged, never a broker.
    result = closed(world, stage(world, brokers=off, reported=off))  # type: ignore[arg-type]
    assert result.halt is not None
    assert len([a for a in world.alarms.alarms if a.cause.startswith("execution.close-read")]) == 1


def next_recover(world: RecoverWorld) -> DecisionResult:
    """The next session's recover, which the owner's ruling of 2026-12-01 rests on."""
    world.prepare(close_of(DAYS[2]) - timedelta(minutes=20))
    return world.recover()


def test_after_a_difference_at_the_close_the_next_recover_halts_on_it_before_any_order() -> None:
    world, _ = traded((5, GLD, MOC))
    world.faults = Faults(events={1: EditCash(gates.d("-1.25"))})
    world.restart()
    world.broker().positions()
    assert closed(world).halt is not None
    result = next_recover(world)
    assert result.halt is not None and "the book and the broker differ" in result.halt.reason


def test_a_difference_at_the_close_holds_nothing_and_the_next_recover_holds_it() -> None:
    world, _ = traded((5, GLD, MOC))
    world.faults = Faults(events={1: EditCash(gates.d("-1.25"))})
    world.restart()
    world.broker().positions()
    halts = account_halts_prefix(ACCOUNT)
    assert closed(world).halt is not None
    # The owner's ruling of 2026-12-01: the read after the close holds nothing.
    assert not [k for k in world.store.blobs if k.startswith(halts)]
    assert "hold" not in world.kinds()
    result = next_recover(world)
    assert result.halt is not None and "the book and the broker differ" in result.halt.reason
    assert [k for k in world.store.blobs if k.startswith(halts)]


def test_after_an_order_the_platform_did_not_send_the_next_recover_halts_on_it() -> None:
    world, _ = traded((5, GLD, MOC))
    world.faults = Faults(events={1: ForeignOrder(GLD, gates.d(7))})
    world.restart()
    world.broker().positions()
    assert closed(world).halt is not None
    result = next_recover(world)
    assert result.halt is not None and "keeps an unmatched order" in result.halt.reason


def test_an_order_the_platform_did_not_send_is_kept_as_unmatched_and_halts() -> None:
    world, _ = traded((5, GLD, MOC))
    world.faults = Faults(events={1: ForeignOrder(GLD, gates.d(7))})
    world.restart()
    # Someone places an order at the broker before the close, which the next call books.
    world.broker().positions()
    result = closed(world)
    assert result.halt is not None
    assert "keeps an unmatched order" in result.halt.reason
    assert "unmatched_order" in world.kinds()
    assert any(a.cause.startswith("execution.close-read") for a in world.alarms.alarms)


def in_doubt() -> tuple[RecoverWorld, OrderIntent]:
    """A decision whose one order's answer was lost, so it is in doubt."""
    world = RecoverWorld(flat_prices(5))
    at = close_of(DAYS[1]) - timedelta(minutes=20)
    (planned,) = world.decide(at, [order(1, 5, GLD, at=at)])
    world.faults = Faults(orders={planned.client_order_id: OrderFault.LOSE_ANSWER})
    world.restart()
    world.send(planned)
    world.faults = Faults()
    world.restart()
    assert world.view().orders[planned.client_order_id].state is OrderState.IN_DOUBT
    return world, planned


def test_a_late_order_under_an_older_lease_halts_named_as_late() -> None:
    world, planned = in_doubt()
    name = planned.client_order_id
    view = world.view()
    # A takeover named the order late, as one an older holder may still send.
    seq = world._record(
        TakeoverEntry(
            tag="t-2",
            count=2,
            holder="h" * 32,
            expired=world.at,
            since=world.at,
            orders=view.reads[max(view.reads)].ref,
            late=(name,),
        )
    )
    calls = world.log.calls
    result = closed(world)
    assert result.halt is not None
    assert f"{name} is InDoubt, a late order under an older lease, as entry {seq}" in (
        result.halt.reason
    )
    assert world.log.calls == calls


def test_an_order_no_answer_settled_halts_before_any_read() -> None:
    world, planned = in_doubt()
    calls = world.log.calls
    result = closed(world)
    assert result.halt is not None and "settles nothing" in result.halt.reason
    assert f"{planned.client_order_id} is InDoubt" in result.halt.reason
    assert world.log.calls == calls


@pytest.mark.parametrize("fault", [ReadFault.FAILS, ReadFault.SHORT])
@pytest.mark.parametrize("read", READS)
def test_a_read_that_fails_or_comes_short_halts_and_pages(read: str, fault: ReadFault) -> None:
    world, _ = traded((5, GLD, MOC))
    world.faults = Faults(reads={(read, 1): fault})
    world.restart()
    rows = len(world.rows())
    result = closed(world)
    assert result.halt is not None
    assert any(a.cause.startswith("execution.close-read") for a in world.alarms.alarms)
    if fault is ReadFault.SHORT:
        # The read entry is journaled before the halt on a read that did not come whole.
        assert world.kinds(rows) == ["read"]
        assert "did not come whole" in result.halt.reason


def test_a_page_that_differs_only_in_a_stored_lookups_key_is_sent_once() -> None:
    world, _ = traded((5, GLD, MOC))
    made = stage(world)
    # A number of one digit and one of two.
    for n in (2, 10):
        made._alarm(CLOSE_READ, f"looked up, as runs/d-7/x/lookup-{n}.json", "s", lambda: None)
    assert len([a for a in world.alarms.alarms if a.cause.startswith("execution.close-read")]) == 1


def test_the_read_asks_fills_from_the_time_recovers_next_read_would() -> None:
    world, _ = traded((5, GLD, MOC))
    # A later session's decision, whose recover read moves the bound past the opening.
    world.decide(close_of(DAYS[2]) - timedelta(minutes=20))
    since = fills_since(world.view())
    assert since != world.view().opened_at
    assert closed(world).halt is None
    key = output_key(DEPLOYMENT, world.run, world.at, CLOSE_STAGE, ACCOUNT_OUTPUT)
    (read,) = decode_output(world.store.blobs[key], AccountRead).entries
    assert read.since == since


def test_after_close_names_the_orders_of_its_own_session_alone() -> None:
    world, first = traded((5, GLD, MARKET))
    assert closed(world).halt is None
    at = close_of(DAYS[2]) - timedelta(minutes=20)
    (second,) = world.decide(at, [order(1, -2, GLD, at=at)])
    world.send(second)
    assert closed(world).halt is None
    found = after_close(world)
    assert (found.session, found.settled, found.open) == (DAYS[2], (), names(second))
    assert first[0].client_order_id not in found.settled


# A lone leg


def test_one_leg_filled_and_its_partner_open_is_a_lone_leg_that_halts_nothing() -> None:
    world, planned = traded((5, GLD, MARKET), (-3, USO, MOC))
    result = closed(world)
    assert result.halt is None
    (alarm,) = [a for a in world.alarms.alarms if a.cause.startswith("execution.lone-leg")]
    assert alarm.cause.startswith(f"execution.lone-leg:{planned[0].client_order_id}")
    fill = next(iter(world.view().fills.values()))
    assert f"to buy 5 {GLD} filled 5 of 5" in alarm.reason
    assert f"to sell 3 {USO} filled 0 of -3, Acknowledged" in alarm.reason
    assert f"a net exposure of {5 * fill.price} at its fill prices" in alarm.reason


def test_each_cause_pages_once_in_a_process_and_two_causes_page_apart() -> None:
    world, _ = traded((5, GLD, MOC))
    made = stage(world)
    for reason in ("one pair is alone", "another pair is alone", "one pair is alone"):
        made._alarm(LONE_LEG, reason, "scope", lambda: None)
    pages = [a.reason for a in world.alarms.alarms if a.cause.startswith("execution.lone-leg")]
    assert [p.removeprefix("account sim-1: ") for p in pages] == [
        "one pair is alone",
        "another pair is alone",
    ]


def test_a_halted_read_says_it_judged_no_lone_leg() -> None:
    world, _ = traded((5, GLD, MARKET), (-3, USO, MOC))
    off = doctored(world, account=lambda: replace(world.broker().account(), cash=Decimal(1)))
    result = closed(world, stage(world, brokers=off))
    assert result.halt is not None
    assert result.halt.reason.endswith("No lone leg was judged, since the read halted")
    assert not [a for a in world.alarms.alarms if a.cause.startswith("execution.lone-leg")]


def test_a_pair_with_no_leg_filled_or_every_leg_filled_is_no_lone_leg() -> None:
    world, _ = traded((5, GLD, MOC), (-3, USO, MOC))
    assert closed(world).halt is None
    assert not [a for a in world.alarms.alarms if a.cause.startswith("execution.lone-leg")]
    world, planned = traded((5, GLD, MARKET), (-3, USO, MARKET))
    assert closed(world).halt is None
    assert not [a for a in world.alarms.alarms if a.cause.startswith("execution.lone-leg")]
    assert after_close(world).settled == names(*planned)


def test_a_strategy_with_one_order_has_no_pair() -> None:
    world, planned = traded((5, GLD, MARKET))
    view = world.view()
    (entry,) = view.decisions.values()
    # Filled in part, which a leg of a pair would be alone at.
    leg = view.orders[planned[0].client_order_id]
    held = SimpleNamespace(
        orders={leg.intent.client_order_id: replace(leg, filled=Decimal(2))}, order_fills=()
    )
    assert lone_legs(held, [(entry, planned[0])], DAYS[1]) == []  # type: ignore[arg-type]


def test_a_leg_the_journal_holds_no_entry_of_is_named_so() -> None:
    world, planned = traded((5, GLD, MARKET), (-3, USO, MOC))
    view = world.view()
    (entry,) = view.decisions.values()
    gld = view.orders[planned[0].client_order_id]
    held = SimpleNamespace(
        orders={gld.intent.client_order_id: replace(gld, filled=Decimal(5))}, order_fills=()
    )
    ((scope, reason),) = lone_legs(held, [(entry, o) for o in planned], DAYS[1])  # type: ignore[arg-type]
    assert scope == planned[0].client_order_id
    assert f"{planned[1].client_order_id} to sell 3 {USO} filled 0 of -3, with no entry" in reason


def test_two_decisions_of_one_strategy_are_no_pair() -> None:
    world, planned = traded((5, GLD, MARKET), (-3, USO, MOC))
    view = world.view()
    (entry,) = view.decisions.values()
    later = replace(entry, decision_at=entry.decision_at + timedelta(minutes=1))
    gld, uso = (view.orders[o.client_order_id] for o in planned)
    orders = {
        gld.intent.client_order_id: replace(gld, filled=Decimal(5)),
        uso.intent.client_order_id: uso,
    }
    held = SimpleNamespace(orders=orders, order_fills=())
    found = lone_legs(held, [(entry, planned[0]), (later, planned[1])], DAYS[1])  # type: ignore[arg-type]
    assert found == []


def test_the_net_exposure_counts_the_pairs_fills_alone() -> None:
    world, planned = traded((5, GLD, MARKET), (-3, USO, MOC))
    assert closed(world).halt is None
    view = world.view()
    (fill,) = view.fills.values()
    stranger = replace(fill, fill_id="other-1", broker_order_id="other-order")
    held = SimpleNamespace(orders=view.orders, order_fills=(*view.order_fills, stranger))
    (entry,) = view.decisions.values()
    ((_, reason),) = lone_legs(held, [(entry, o) for o in planned], DAYS[1])  # type: ignore[arg-type]
    assert f"a net exposure of {5 * fill.price} at its fill prices" in reason
    # Each leg is named by the id the broker's site shows.
    for o in planned:
        assert f"{view.orders[o.client_order_id].broker_order_id} to " in reason


@pytest.mark.parametrize(
    ("first", "second", "lone"),
    [
        (Decimal(5), Decimal(2), True),
        (Decimal(5), Decimal(0), True),
        (Decimal(0), Decimal(-1), True),
        # Each leg filled the same share of what it asked, so the pair holds its own ratio.
        (Decimal("2.5"), Decimal("-1.5"), False),
        (Decimal(5), Decimal(-3), False),
        (Decimal(0), Decimal(0), False),
    ],
)
def test_a_pair_is_lone_only_where_its_legs_filled_different_shares(
    first: Decimal, second: Decimal, lone: bool
) -> None:
    world, planned = traded((5, GLD, MARKET), (-3, USO, MOC))
    view = world.view()
    (entry,) = view.decisions.values()
    gld, uso = (view.orders[o.client_order_id] for o in planned)
    orders = {
        gld.intent.client_order_id: replace(gld, filled=first),
        uso.intent.client_order_id: replace(uso, filled=second),
    }
    held = SimpleNamespace(orders=orders, order_fills=view.order_fills)
    found = lone_legs(held, [(entry, o) for o in planned], DAYS[1])  # type: ignore[arg-type]
    assert [scope for scope, _ in found] == ([planned[0].client_order_id] if lone else [])
