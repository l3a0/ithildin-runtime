"""A contract-suite run the owner starts by hand on paper, on the simulated broker.

Each test's number is the item of #542's "Done when" it shows. A day here is
paper's first-order day: the session's real recover and send stages decide at
close−20 with the strategy switched off, and the run then sends, cancels or
sells through `OrderPath`.
"""

from __future__ import annotations

import io
import json
import re
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from fnmatch import fnmatch
from types import SimpleNamespace

import pytest

from ithildinruntime.core import (
    CANCEL_LIMIT,
    SUITE,
    BeforeClose,
    BlobRef,
    BrokerUnavailable,
    ClockRead,
    Halt,
    Mode,
    OrderIntent,
    OrderState,
    OrderType,
    TimeInForce,
    build_plan,
    cancel_deadline,
    decode,
    off_switch_key,
    order_id,
    parse_strategy,
    suite_record_key,
    to_utc,
)
from ithildinruntime.core.storage import StoreUnavailable
from ithildinruntime.execution import suite as runs
from ithildinruntime.execution import switch
from ithildinruntime.execution.alarms import GIVEN_UP
from ithildinruntime.execution.brokers.alpaca import ORDER_PAGE, RECORD_PAGE, RateLimited
from ithildinruntime.execution.brokers.faults import (
    CancelFault,
    CancelUntil,
    Faults,
    OrderFault,
    ReadFault,
)
from ithildinruntime.execution.order_path import OrderPath
from ithildinruntime.execution.suite import _Refused
from ithildinruntime.journal import (
    REASON_LIMIT,
    ClearEntry,
    DisputedFillEntry,
    Journal,
    ReadEntry,
    SuiteEndEntry,
    SuiteEntry,
    VerdictEntry,
    record_of,
)
from ithildinruntime.runtime import suite as command
from ithildinruntime.runtime.deployment import ENVIRONMENTS
from ithildinruntime.runtime.suite import CANCEL_AT, SEND_BY, START_AFTER, Suite
from tests.support.journals import BY, WRITER
from tests.support.send_world import CHAN, SendWorld
from tests.support.sim_world import (
    ACCOUNT,
    DEPLOYMENT,
    FULL,
    GLD,
    TABLE,
    USO,
    Plain,
    after,
    close_of,
)
from tests.support.watched_broker import watch_cancels

# A session before the first-order day, so the day's snapshot holds a bar of each instrument.
DAYS = [TABLE.before(FULL).day, FULL, after(FULL), after(FULL, 2)]
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(DAYS)}, USO: {day: 20 for day in DAYS}}
DECIDED = close_of(FULL) - timedelta(minutes=20)
# The owner starts the run a few seconds before the session's decision, and the run waits for a
# decision made after its start, so its quote is fresh at the send. Its start is then the second
# after the decision, whose send result it never reads.
START = DECIDED - timedelta(seconds=4)
STARTED = DECIDED + timedelta(seconds=1)
ID = order_id(SUITE, STARTED, 1)
MOC = (OrderType.MARKET_ON_CLOSE, TimeInForce.CLS)
LOOKUP = ReadFault.FAILS


def world(faults: Faults | None = None, **others: object) -> SendWorld:
    made = SendWorld(CLOSES, faults=faults or Faults(), mode=Mode.PAPER, **others)
    made.store.put(off_switch_key(ACCOUNT, CHAN), b"off")
    return made


def decided(made: SendWorld, day=FULL) -> None:
    """The session's own decision at close−20, with every strategy off.

    A test then sets the clock back to a run's start before the decision, and the run finds
    the decision journaled. `suite` moves the clock on to when it was journaled once the run
    finds it, as a run waiting in real time would be.
    """
    made.ready(close_of(day) - timedelta(minutes=20))
    result = made.send_stage()
    assert result.halt is None, result.halt.reason
    made.journaled = made.clock.at  # type: ignore[attr-defined]


def suite(made: SendWorld, mode: Mode = Mode.PAPER, out: io.StringIO | None = None) -> Suite:
    made.clock.moves = True
    run = _suite(made, mode, out)
    found = run._decision

    def decision(session, since):
        answer = found(session, since)
        made.clock.at = max(made.clock.at, getattr(made, "journaled", made.clock.at))
        return answer

    run._decision = decision  # type: ignore[method-assign]
    return run


def _suite(made: SendWorld, mode: Mode, out: io.StringIO | None) -> Suite:
    return Suite(
        mode=mode,
        account=made.fresh_account(),
        brokers=lambda at: made.broker(),
        paged=lambda page: made.broker(),
        storage=made.storage(),
        clock=made.clock,  # type: ignore[arg-type]
        sleep=made.clock.wait,
        deployment=DEPLOYMENT,
        run=made.run,
        strategies=made.strategies,
        out=out or io.StringIO(),
    )


def bought(made: SendWorld) -> int:
    decided(made)
    made.clock.at = START
    return suite(made).order("buy")


def entries(made: SendWorld) -> list[object]:
    return [record_of(entry) for entry in Journal(Plain(made.store.blobs), ACCOUNT).read()]


def records(made: SendWorld, started: datetime = STARTED) -> list[dict]:
    prefix = suite_record_key(DEPLOYMENT, made.run, started, 1, "x").rpartition("/")[0] + "/"
    return [
        json.loads(data)
        for key, data in sorted(made.store.blobs.items())
        if key.startswith(prefix) and not key.rpartition("/")[2].startswith(("lookup-", "clock-"))
    ]


# 1. A run's order is journaled, approved by the gate, sent, cancelled and settled


def test_1_a_buy_goes_through_the_order_path_and_is_cancelled_at_close_13() -> None:
    made = world()
    assert bought(made) == 0
    view = made.view()
    ((run, entry),) = view.suites.items()
    assert entry.started_at == STARTED and entry.stress == CHAN
    assert view.orders[ID].state is OrderState.CANCELLED
    assert view.suite_ends == {run: max(view.suite_ends.values())}
    kinds = made.kinds(made.before)
    assert kinds[kinds.index("suite") :] == [
        "suite",
        "intent",
        "verdict",
        "sending",
        "ack",
        "cancel",
        "cancelled",
        "suite_end",
    ]
    steps = [r["step"] for r in records(made)]
    assert steps == ["start", "send", "listed", "lookup", "cancel", "settled", "lists", "end"]
    # The read of the broker's clock before the send is stored beside the run's own records.
    prefix = suite_record_key(DEPLOYMENT, made.run, STARTED, 1, "x").rpartition("/")[0]
    clock = decode(made.store.blobs[f"{prefix}/clock-{ID}-1.json"], ClockRead)
    assert clock.offset_us == 0
    cancel = records(made)[4]
    assert datetime.fromisoformat(cancel["at"]) >= close_of(FULL) - timedelta(minutes=13)


def test_1_every_blob_the_run_writes_is_where_papers_execution_role_may_create_one() -> None:
    made = world()
    decided(made)
    made.clock.at = START
    before = set(made.store.blobs)
    assert suite(made).order("buy") == 0
    written = sorted(set(made.store.blobs) - before)
    # Paper's execution role may create blobs under its stages' folders, the journal and the
    # account's lease, as its pinned policy in infra/modules/bootstrap/tests/policies/paper
    # says with paper's names. The simulated broker's log stands in for Alpaca's account.
    allowed = (
        f"runs/{DEPLOYMENT}/*/execution/*",
        f"journal/{ACCOUNT}/*",
        f"leases/accounts/{ACCOUNT}.json",
        f"sim/{ACCOUNT}/*",
    )
    assert written and all(any(fnmatch(key, rule) for rule in allowed) for key in written)
    assert any("/execution/suite/" in key for key in written)


# 2. Its fill lands in no strategy's book, and 7. the next session plans with no halt


def test_2_and_7_a_fill_stays_out_of_every_strategys_book_and_the_next_day_plans() -> None:
    # The broker refuses the cancel, so the order fills at the close.
    # The run fails, since its cancel did not hold, and still journals its end.
    made = world(Faults(cancels={ID: CancelFault.REFUSE}))
    assert bought(made) == 1
    assert len(made.view().suite_ends) == 1
    assert made.view().orders[ID].state is OrderState.ACKNOWLEDGED
    # The next session's real recover reads the fill, reconciles and plans, with no halt.
    decided(made, after(FULL))
    view = made.view()
    assert view.orders[ID].state is OrderState.FILLED
    book, whole = view.book, view.account_book
    assert SUITE not in book.positions_by_strategy
    assert not any(GLD in held for held in book.positions_by_strategy.values())
    assert whole.positions_by_strategy[SUITE] == {GLD: Decimal(1)}
    assert whole.cash == book.cash - Decimal(100 + 1)
    # A sale the session after sells it at the close, and the session after that agrees.
    made.clock.at = close_of(after(FULL)) - timedelta(minutes=20, seconds=4)
    assert suite(made).order("sell") == 0
    (sold,) = [o for o in made.view().live.values() if o.intent.strategy == SUITE]
    assert sold.intent.qty == Decimal(-1)
    decided(made, after(FULL, 2))
    assert made.view().account_book.positions_by_strategy.get(SUITE, {}) == {}


def test_2_a_decision_entry_that_plans_a_suite_order_halts_the_fold() -> None:
    made = world()
    decided(made)
    ((_, entry),) = made.view().decisions.items()
    later = entry.decision_at + timedelta(seconds=1)
    planned = OrderIntent(order_id(SUITE, later, 1), SUITE, GLD, Decimal(1), *MOC)
    with pytest.raises(Halt, match="only a suite entry plans"):
        made._record(replace(entry, decision_at=later, orders=(planned,)))


# 3. A suite order in doubt halts the account


def test_3_a_suite_order_in_doubt_halts_the_next_decision_and_the_run_ends_with_no_end() -> None:
    made = world(Faults(orders={ID: OrderFault.LOSE_ANSWER}))
    assert bought(made) == 1
    view = made.view()
    assert view.orders[ID].state is OrderState.IN_DOUBT
    assert not view.suite_ends
    assert view.account_book.in_doubt == (GLD,) and view.book.in_doubt == ()
    end = records(made)[-1]
    assert end["step"] == "end" and end["code"] == 1 and f"{ID} is unsettled" in end["said"]
    made.prepare(close_of(after(FULL)) - timedelta(minutes=20))
    result = made.recover()
    # The broker's order and its fill are the run's, which the journal holds in doubt.
    assert result.halt is not None and f"while the order {ID} may be with the broker" in (
        result.halt.reason
    )


def test_3_a_suite_cancel_left_pending_reaches_the_kill_switchs_page_past_its_deadline() -> None:
    # The cancel lands and nothing confirms it, so the run waits out its limit and ends failed.
    made = world(Faults(cancels={ID: CancelFault.LOSE_CONFIRMATION}))
    assert bought(made) == 1
    view = made.view()
    held = view.orders[ID]
    assert held.state is OrderState.CANCEL_SENT and held.cancel_at is not None
    deadline = cancel_deadline(held.cancel_at, DECIDED)
    assert deadline == to_utc(FULL, CANCEL_AT) + CANCEL_LIMIT
    assert switch._late(view, deadline, str) == ()
    (settled,) = [r for r in records(made) if r["step"] == "settled"]
    assert settled["said"].startswith(f"the cancel of {ID} did not settle by")
    ((name, page),) = switch._late(view, deadline + timedelta(microseconds=1), str)
    assert name == ID and f"past its deadline of {deadline:%Y-%m-%d %H:%M:%S} UTC" in page


# 4. A second run refuses while the first has no clean-shutdown record


def test_4_a_second_run_refuses_until_the_first_is_released_and_a_release_journals_once() -> None:
    made = world(Faults(orders={ID: OrderFault.LOSE_ANSWER}))
    assert bought(made) == 1
    (run,) = made.view().suites
    made.clock.at = close_of(after(FULL)) - timedelta(minutes=19)
    out = io.StringIO()
    assert suite(made, out=out).order("buy") == 2
    assert f"run {run} has no record of its end" in out.getvalue()
    assert len(made.view().suites) == 1
    # The release looks the order up, which the broker holds working, and ends the run once.
    assert suite(made).release(run, "the run's order was looked up and is working") == 0
    again = io.StringIO()
    assert suite(made, out=again).release(run, "again") == 0
    assert f"run {run} has a record of its end already" in again.getvalue()
    assert "is released: again" not in again.getvalue()
    view = made.view()
    assert view.orders[ID].state is OrderState.ACKNOWLEDGED
    ends = [r for r in entries(made) if isinstance(r, SuiteEndEntry)]
    assert ends == [SuiteEndEntry(run, True, "the run's order was looked up and is working")]


def test_4_a_release_gives_up_an_order_the_broker_never_took_and_alarms_once() -> None:
    made = world(Faults(orders={ID: OrderFault.LOSE_REQUEST}))
    assert bought(made) == 1
    (run,) = made.view().suites
    made.clock.at = close_of(FULL) + timedelta(minutes=10)
    assert suite(made).release(run, "Alpaca never received the order") == 0
    assert made.view().orders[ID].state is OrderState.LOST
    (alarm,) = [a for a in made.alarms.alarms if a.cause.startswith(GIVEN_UP.cause)]
    assert f"the order {ID} is lost: " in alarm.reason


def test_4_a_release_of_a_run_whose_order_stays_unsettled_journals_nothing() -> None:
    # Every read of the order list fails, so the order in doubt is never found.
    reads = {("orders", n): LOOKUP for n in range(1, 20)}
    made = world(Faults(orders={ID: OrderFault.LOSE_ANSWER}, reads=reads))
    assert bought(made) == 1
    (run,) = made.view().suites
    assert suite(made).release(run, "settled") == 1
    assert not made.view().suite_ends


# 5. The command refuses a non-paper account and a strategy switched on


@pytest.mark.parametrize("why", ["shadow", "on", "late", "none"])
def test_5_a_run_refuses_to_start_and_journals_nothing(why: str) -> None:
    made = world()
    decided(made)
    made.clock.at = START
    mode = Mode.SHADOW if why == "shadow" else Mode.PAPER
    if why == "on":
        del made.store.blobs[off_switch_key(ACCOUNT, CHAN)]
    if why == "late":
        made.clock.at = to_utc(FULL, SEND_BY)
    before = made.kinds()
    out = io.StringIO()
    side = "sell" if why == "none" else "buy"
    assert suite(made, mode, out).order(side) == 2
    assert made.kinds() == before and made.submits() == []
    said = {
        "shadow": "the paper account's, not shadow's",
        "on": f"strategy {CHAN} is on",
        "late": "which has passed",
        "none": "no earlier run holds GLD",
    }[why]
    assert said in out.getvalue()


def test_5_a_strategy_switched_on_before_the_order_abandons_it_and_ends_the_run() -> None:
    made = world()
    decided(made)
    made.clock.at = START
    key = off_switch_key(ACCOUNT, CHAN)

    def before(number: int, op: str, key_: str) -> None:
        # The switch goes on the moment the run is journaled.
        if "suite" in made.kinds()[-1:] and key in made.store.blobs:
            del made.store.blobs[key]

    made.store.before = before
    assert suite(made).order("buy") == 1
    made.store.before = None
    view = made.view()
    assert view.orders[ID].state is OrderState.ABANDONED and made.submits() == []
    assert len(view.suite_ends) == 1


def test_5_the_run_waits_for_the_sessions_decision_and_refuses_without_one() -> None:
    made = world()
    made.ready(DECIDED)
    made.clock.at = DECIDED - timedelta(minutes=10)
    out = io.StringIO()
    assert suite(made, out=out).order("buy") == 2
    assert "holds no decision of 2026-11-03" in out.getvalue()
    assert made.clock.at >= to_utc(FULL, SEND_BY)


def test_a_run_started_after_the_sessions_decision_waits_for_a_later_one_and_takes_none() -> None:
    """The gate reads a quote's age at the send, so a decision older than the run is not taken.

    With decisions 20 minutes apart, an earlier decision's quote could be 20 minutes old.
    """
    made = world()
    decided(made)
    made.clock.at = DECIDED + timedelta(seconds=4)
    out = io.StringIO()
    assert suite(made, out=out).order("buy") == 2
    assert "holds no decision of 2026-11-03 made after the run started at" in out.getvalue()
    assert made.clock.at >= to_utc(FULL, SEND_BY)
    assert made.submits() == [] and made.view().suites == {}


@pytest.mark.parametrize("before", [timedelta(0), timedelta(hours=4)])
def test_a_run_started_by_close_40_is_refused_and_takes_no_earlier_decision(
    before: timedelta,
) -> None:
    """A run started earlier would take an earlier decision and rest its order for hours."""
    assert START_AFTER == BeforeClose(40)
    made = world()
    decided(made)
    made.clock.at = to_utc(FULL, START_AFTER) - before
    out = io.StringIO()
    assert suite(made, out=out).order("buy") == 2
    assert "it starts after close−40 of the session of 2026-11-03" in out.getvalue()
    assert made.submits() == [] and made.view().suites == {}


def test_a_run_started_a_second_after_close_40_takes_close_20s_decision() -> None:
    made = world()
    decided(made)
    made.clock.at = to_utc(FULL, START_AFTER) + timedelta(seconds=1)
    suite(made).order("buy")
    (entry,) = made.view().suites.values()
    assert entry.started_at == STARTED and made.submits() == [ID]


@pytest.mark.parametrize("day", [date(2026, 12, 8), date(2026, 11, 27)], ids=str)
def test_papers_only_decision_after_close_40_is_its_last_at_close_20(day: date) -> None:
    """The run takes the one decision after its start, so close−20's must be paper's only one."""
    plan = build_plan(
        deployment="paper",
        mode=Mode.PAPER,
        release="r",
        schedules=ENVIRONMENTS["paper"].deployment.schedules,
        first=day,
        last=day,
    ).plan
    times = [d.at for d in plan.decisions]
    after = [at for at in times if at > to_utc(day, START_AFTER)]
    assert after == [times[-1]] == [to_utc(day, BeforeClose(20))]
    assert to_utc(day, BeforeClose(20)) < to_utc(day, SEND_BY)


# 6. A run whose worst loss cannot be computed sends nothing


def test_6_an_order_with_no_stress_record_behind_it_sends_nothing() -> None:
    made = world()
    decided(made)
    made.clock.at = START
    other = parse_strategy("other", b'instruments = ["GLD"]\n')
    made.store.put(off_switch_key(ACCOUNT, "other"), b"off")
    run = suite(made)
    run._strategies = (other,)
    assert run.order("buy") == 1
    view = made.view()
    (entry,) = view.suites.values()
    assert entry.stress == "other"
    assert made.submits() == [] and view.orders[ID].state is not OrderState.ACKNOWLEDGED


# A run's start, its race with a second run, and an error after its send


def test_a_buy_started_before_the_decision_waits_for_it_and_sends_after_it() -> None:
    made = world()
    made.ready(DECIDED)
    made.clock.at = DECIDED - timedelta(minutes=2)
    run = suite(made)
    decisions: list[int] = []

    def sleep(seconds: float) -> None:
        # The session's own send stage decides at close−20 while the run waits.
        made.clock.wait(seconds)
        if not decisions and made.clock.at >= DECIDED:
            at = made.clock.at
            result = made.send_stage()
            assert result.halt is None, result.halt.reason
            decisions.append(1)
            made.clock.at = max(at, made.clock.at)

    run._sleep = sleep
    assert run.order("buy") == 0
    (entry,) = made.view().suites.values()
    # The run starts in the second after the decision, whose send result it never reads.
    assert entry.started_at == DECIDED + timedelta(seconds=1)
    assert made.submits() == [order_id(SUITE, entry.started_at, 1)]


def _racing(
    made: SendWorld, side: str, *, to_end: bool, a: Suite | None = None, own_start: bool = True
) -> tuple[int, Suite]:
    """Run A, inside whose wait for the decision a run B starts 3 s later and is journaled.

    Both start before the decision, so both wait for it, and both take the second after it as
    their start. Two runs of one release always share that start, and so their whole entry, so
    the check for a run another process journaled refuses A, and that is what an operator sees.
    With `own_start`, a stub gives B a start 2 s later, standing in for an entry that differs in
    some other field, such as the strategy its stress record names under another release. Only
    the check that A makes again on the view it journals on then refuses A.
    """
    a, b = a or suite(made), suite(made)
    found = a._decision
    if own_start:
        b_found = b._decision

        def b_decision(session, since):
            seq, entry = b_found(session, since)
            return seq, replace(entry, decision_at=entry.decision_at + timedelta(seconds=2))

        b._decision = b_decision  # type: ignore[method-assign]

    def decision(session, since):
        answer = found(session, since)
        made.clock.at = since + timedelta(seconds=3)
        if not to_end:
            # B is journaled and has not sent yet when A goes to journal its own run.
            b._steps = lambda *args, **kwargs: 0  # type: ignore[method-assign]
        b._wait_until = lambda at: None  # type: ignore[method-assign]
        b.order(side)
        return answer

    a._decision = decision  # type: ignore[method-assign]
    return a.order(side), a


def test_a_second_buy_journaled_while_the_first_waits_is_refused_and_sends_nothing() -> None:
    made = world()
    decided(made)
    made.clock.at = START
    out = io.StringIO()
    code, _ = _racing(made, "buy", to_end=False, a=suite(made, out=out))
    assert code == 2 and "has no record of its end" in out.getvalue()
    assert len(made.view().suites) == 1 and made.submits() == []


def test_a_second_buy_started_before_the_same_decision_is_refused_rather_than_taking_over() -> None:
    made = world()
    decided(made)
    # Both runs start before the decision, so both take the second after it as their start.
    made.clock.at = DECIDED - timedelta(minutes=2)
    out = io.StringIO()
    a = suite(made, out=out)
    code, _ = _racing(made, "buy", to_end=True, a=a, own_start=False)
    assert code == 2 and "another process journaled this run" in out.getvalue()
    assert len(made.view().suites) == 1


def test_a_run_whose_order_cannot_be_abandoned_after_a_lost_record_fails() -> None:
    made = world()
    decided(made)
    made.clock.at = START
    out = io.StringIO()
    run = suite(made, out=out)
    run._storage = _Failing(run._storage, "-start.json")
    path = run._account.path

    def unabandoned(*args: object, **kwargs: object) -> OrderPath:
        built = path(*args, **kwargs)

        def abandon(name: str, reason: str) -> OrderState:
            raise Halt("the journal does not answer")

        built.abandon = abandon  # type: ignore[method-assign]
        return built

    run._account.path = unabandoned  # type: ignore[method-assign]
    assert run.order("buy") == 1 and made.submits() == []
    assert "The order was not abandoned: the journal does not answer" in out.getvalue()
    assert not made.view().suite_ends


def test_a_runs_own_entry_whose_answer_was_lost_is_its_own_and_not_a_twins() -> None:
    # The journal takes a key holding this writer's own bytes as its earlier write.
    made = world()
    decided(made)
    made.clock.at = START
    real = made.store.create
    lost: list[str] = []

    def create(key, data, digest):
        stored = real(key, data, digest)
        if not lost and key.startswith("journal/") and b'"kind":"suite"' in data:
            lost.append(key)
            raise StoreUnavailable(key, "503 SlowDown")
        return stored

    made.store.create = create  # type: ignore[method-assign]
    assert suite(made).order("buy") == 0 and lost
    assert len(made.view().suites) == 1 and made.submits() == [ID]


def test_a_run_whose_end_record_cannot_be_stored_fails() -> None:
    made = world()
    decided(made)
    made.clock.at = START
    run = suite(made)
    run._storage = _Failing(run._storage, "-end.json")
    assert run.order("buy") == 1 and made.view().suite_ends


def test_a_twin_journaled_between_a_runs_read_and_its_append_is_refused() -> None:
    made = world()
    decided(made)
    made.clock.at = DECIDED
    a, b = suite(made), suite(made)
    a._steps = lambda *args, **kwargs: 0  # type: ignore[method-assign]
    inner = b._account.record
    raced: list[int] = []

    def record(view, entry, report):
        if not raced:
            # A journals the same run after B read the journal and before B appends.
            raced.append(a.order("buy"))
        return inner(view, entry, report)

    b._account.record = record  # type: ignore[method-assign]
    assert b.order("buy") == 2 and raced == [0]
    assert len(made.view().suites) == 1 and made.submits() == []


def test_a_second_sell_of_the_one_share_held_is_refused_and_leaves_the_account_flat() -> None:
    made = world(Faults(cancels={ID: CancelFault.REFUSE}))
    assert bought(made) == 1
    decided(made, after(FULL))
    made.clock.at = close_of(after(FULL)) - timedelta(minutes=20, seconds=4)
    out = io.StringIO()
    code, _ = _racing(made, "sell", to_end=True, a=suite(made, out=out))
    assert code == 2 and len(made.view().suites) == 2
    assert "has not ended" in out.getvalue()
    decided(made, after(FULL, 2))
    assert made.view().account_book.positions_by_strategy.get(SUITE, {}) == {}


def _dispute(made: SendWorld, cleared: bool) -> int:
    """The suite's own fill come again for one share more, and a person's clear of it."""
    journal = Journal(made.store, ACCOUNT, WRITER)
    view = journal.view()
    (held,) = view.fills.values()
    dispute = DisputedFillEntry(replace(held, qty=held.qty + 1), max(view.reads))
    ack, view = journal.record(view, dispute, made.clock.at)
    if cleared:
        journal.record(view, ClearEntry(str(ack.seq), None, "looked at", BY), made.clock.at)
        _ = journal.view().account_book
    return ack.seq


@pytest.mark.parametrize("cleared", [False, True], ids=["standing", "cleared"])
def test_a_fill_disputed_after_the_decisions_read_stops_the_runs_order(cleared: bool) -> None:
    """No recover has compared the book with the broker since, whatever a clear says."""
    made = world(Faults(cancels={ID: CancelFault.REFUSE}))
    made.caps_top = {"release_needs_blob": False}
    assert bought(made) == 1
    day = after(FULL)
    decided(made, day)
    journal = Journal(made.store, ACCOUNT, WRITER)
    view = journal.view()
    seq = _dispute(made, cleared)
    # A read of the sync thread's compares nothing, so the decision's own still counts.
    late = ReadEntry("execution/sync", made.clock.at, BlobRef("r", "a" * 64), made.clock.at)
    journal.record(journal.view(), late, made.clock.at)
    before = len(made.submits())
    made.clock.at = close_of(day) - timedelta(minutes=20, seconds=4)
    said = io.StringIO()
    # Refused before its `suite` entry, so no run is left open for a person to release.
    kinds = made.kinds()
    assert suite(made, out=said).order("sell") == 2
    assert (len(made.submits()), made.kinds()) == (before, kinds)
    assert "in dispute" in said.getvalue()
    why = f"entry {seq} put a fill in dispute after the decision's read of the broker at entry "
    why += f"{max(view.reads)}, so run it again in the next session"
    assert (why in said.getvalue()) is cleared


def test_a_dispute_between_the_decisions_read_and_its_entry_refuses_the_run() -> None:
    made = world(Faults(cancels={ID: CancelFault.REFUSE}))
    made.caps_top = {"release_needs_blob": False}
    assert bought(made) == 1
    day = after(FULL)
    made.ready(close_of(day) - timedelta(minutes=20))
    seqs: list[int] = []

    def before(number: int, op: str, key: str) -> None:
        kinds = made.kinds()
        if not seqs and key.startswith("journal/") and kinds[-1] == "read":
            seqs.append(0)
            seqs[0] = _dispute(made, cleared=True)

    made.store.before = before
    result = made.send_stage()
    made.store.before = lambda number, op, key: None
    assert result.halt is None and seqs[0] > 0
    assert made.kinds()[-4:] == ["read", "disputed_fill", "clear", "decision"]
    made.clock.at = close_of(day) - timedelta(minutes=20, seconds=4)
    kinds, said = made.kinds(), io.StringIO()
    assert suite(made, out=said).order("sell") == 2
    assert made.kinds() == kinds
    assert f"entry {seqs[0]} put a fill in dispute after the decision's read" in said.getvalue()


def test_a_dispute_cleared_before_the_decisions_read_stops_no_order() -> None:
    """The decision's recover compared the book with the broker, so the run's order goes."""
    made = world(Faults(cancels={ID: CancelFault.REFUSE}))
    made.caps_top = {"release_needs_blob": False}
    assert bought(made) == 1
    day = after(FULL)
    made.prepare(close_of(day) - timedelta(minutes=20))
    # A dispute needs the fill journaled, which the day's own recover does.
    assert made.recover().halt is None
    _dispute(made, cleared=True)
    day = after(day)
    decided(made, day)
    before = len(made.submits())
    made.clock.at = close_of(day) - timedelta(minutes=20, seconds=4)
    suite(made).order("sell")
    assert len(made.submits()) == before + 1


def test_a_second_sell_started_before_the_same_decision_is_refused_as_the_same_run() -> None:
    made = world(Faults(cancels={ID: CancelFault.REFUSE}))
    assert bought(made) == 1
    decided(made, after(FULL))
    made.clock.at = close_of(after(FULL)) - timedelta(minutes=20, seconds=4)
    out = io.StringIO()
    code, _ = _racing(made, "sell", to_end=True, a=suite(made, out=out), own_start=False)
    assert code == 2 and "another process journaled this run" in out.getvalue()
    assert len(made.view().suites) == 2


class _Failing:
    """The store, but for each write whose key ends as given, which fails."""

    def __init__(self, inner, ending: str) -> None:
        self._inner, self._ending = inner, ending

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def keep(self, key, data):
        if key.endswith(self._ending):
            raise Halt(f"a write of {key} failed")
        return self._inner.keep(key, data)


def test_a_record_that_cannot_be_stored_fails_the_run_and_its_cancel_still_goes_out() -> None:
    made = world()
    decided(made)
    made.clock.at = START
    out = io.StringIO()
    run = suite(made, out=out)
    run._storage = _Failing(run._storage, "-send.json")
    assert run.order("buy") == 1
    assert made.view().orders[ID].state is OrderState.CANCELLED
    assert "send: " in out.getvalue() and "its record was not stored" in out.getvalue()


def test_a_run_whose_start_record_cannot_be_stored_sends_nothing() -> None:
    made = world()
    decided(made)
    made.clock.at = START
    out = io.StringIO()
    run = suite(made, out=out)
    run._storage = _Failing(run._storage, "-start.json")
    assert run.order("buy") == 1
    view = made.view()
    assert made.submits() == [] and view.orders[ID].state is OrderState.ABANDONED
    assert len(view.suite_ends) == 1
    assert "stored: a record of the run was not stored" in out.getvalue()


def test_a_step_that_raises_after_the_send_cancels_the_buy_and_ends_with_no_end() -> None:
    made = world()
    decided(made)
    made.clock.at = START
    out = io.StringIO()
    run = suite(made, out=out)

    def listed(*args: object) -> bool:
        raise RuntimeError("the list broke")

    run._listed = listed  # type: ignore[method-assign]
    assert run.order("buy") == 1
    view = made.view()
    assert view.orders[ID].state in (OrderState.CANCEL_SENT, OrderState.CANCELLED)
    assert not view.suite_ends
    assert "a step raised RuntimeError: the list broke" in out.getvalue()
    assert f"cancel: {ID} is {view.orders[ID].state} after the error" in out.getvalue()


def _raising_listed(run: Suite) -> None:
    def listed(*args: object) -> bool:
        raise RuntimeError("the list broke")

    run._listed = listed  # type: ignore[method-assign]


def test_a_cancel_that_raises_after_a_step_raised_still_fails_the_run() -> None:
    made = world()
    decided(made)
    made.clock.at = START
    out = io.StringIO()
    run = suite(made, out=out)

    def unread() -> object:
        raise RuntimeError("the journal broke")

    def listed(*args: object) -> bool:
        run._view = unread  # type: ignore[method-assign]
        raise RuntimeError("the list broke")

    run._listed = listed  # type: ignore[method-assign]
    assert run.order("buy") == 1
    said = out.getvalue()
    assert "cancel: the cancel after the error failed: RuntimeError: the journal broke" in said
    assert not made.view().suite_ends


def test_a_step_that_raises_once_the_order_ended_sends_no_cancel() -> None:
    made = world()
    decided(made)
    made.clock.at = START
    out = io.StringIO()
    run = suite(made, out=out)

    def timed(*args: object) -> bool:
        raise RuntimeError("the step broke")

    run._timed = timed  # type: ignore[method-assign]
    assert run.order("buy") == 1
    assert made.view().orders[ID].state is OrderState.CANCELLED
    assert f"cancel: {ID} is Cancelled, so no cancel goes out" in out.getvalue()


def test_a_sell_whose_step_raises_sends_no_cancel(monkeypatch) -> None:
    made = world(Faults(cancels={ID: CancelFault.REFUSE}))
    assert bought(made) == 1
    decided(made, after(FULL))
    made.clock.at = close_of(after(FULL)) - timedelta(minutes=20, seconds=4)
    out = io.StringIO()
    run = suite(made, out=out)
    _raising_listed(run)
    cancels = watch_cancels(monkeypatch)
    assert run.order("sell") == 1
    assert cancels == [] and "cancel: " not in out.getvalue()


def test_a_send_that_halts_with_its_order_ended_journals_the_runs_end() -> None:
    made = world()
    decided(made)
    made.clock.at = START
    made.keeper.planted[ID] = [Halt("the gate could not read its inputs")]
    out = io.StringIO()
    assert suite(made, out=out).order("buy") == 1
    view = made.view()
    assert view.orders[ID].state is OrderState.ABANDONED and made.submits() == []
    assert len(view.suite_ends) == 1
    assert "the send halted: " in out.getvalue()


# Its loss and its limits


def test_a_suite_round_trip_leaves_the_day_loss_the_strategies_alone() -> None:
    made = world(Faults(cancels={ID: CancelFault.REFUSE}))
    assert bought(made) == 1
    decided(made, after(FULL))
    made.clock.at = close_of(after(FULL)) - timedelta(minutes=20, seconds=4)
    assert suite(made).order("sell") == 0
    # The sale reduces the account's one share, and the suite's gain on it is no strategy's.
    (sold,) = [
        r
        for r in entries(made)
        if isinstance(r, VerdictEntry)
        and r.client_order_id != ID
        and r.client_order_id.startswith("ith-suite-")
    ]
    assert sold.verdict.approved and not sold.verdict.adding
    assert sold.verdict.loss.loss == 0
    # Once it is sold at a gain, the next session reads no loss from it either: not the loss
    # stop's reading, nor either check of a strategy's order, the send stage's and the send's.
    readings: list[Decimal] = []
    real, check = made.keeper.loss_against, made.keeper._gate.check

    def read(book, snapshot, stop, valuation, state, now):
        reading = real(book, snapshot, stop, valuation, state, now)
        readings.append(reading.loss)
        return reading

    def checked(*args):
        verdict = check(*args)
        readings.append(verdict.loss.loss)
        return verdict

    made.keeper.loss_against = read  # type: ignore[method-assign]
    made.keeper._gate.check = checked  # type: ignore[method-assign]
    del made.store.blobs[off_switch_key(ACCOUNT, CHAN)]
    made.ready(close_of(after(FULL, 2)) - timedelta(minutes=20), targets={CHAN: {GLD: 3, USO: 0}})
    result = made.send_stage()
    assert result.halt is None, result.halt.reason
    assert made.view().account_book.cash != made.view().book.cash
    assert len(readings) > 2 and set(readings) == {Decimal(0)}


def test_the_gate_checks_a_strategys_order_against_the_whole_accounts_book() -> None:
    # The run's share stays held, and the next session's strategy plans with it switched on.
    made = world(Faults(cancels={ID: CancelFault.REFUSE}))
    assert bought(made) == 1
    books: list[object] = []
    check = made.keeper._gate.check

    def checked(intent, book, *args):
        books.append(book.positions_by_strategy.get(SUITE))
        return check(intent, book, *args)

    made.keeper._gate.check = checked  # type: ignore[method-assign]
    del made.store.blobs[off_switch_key(ACCOUNT, CHAN)]
    made.ready(close_of(after(FULL)) - timedelta(minutes=20), targets={CHAN: {GLD: 3, USO: 0}})
    result = made.send_stage()
    assert result.halt is None, result.halt.reason
    # The send stage asks the gate about the plan first, and the send asks again.
    assert len(books) == 2 and books == [{GLD: Decimal(1)}] * 2


# What the run measures of the broker


def _measured(fault=None, **faults: object) -> tuple[int, list[dict]]:
    """A `buy` whose broker fails as given, its exit code and its records.

    `fault(n)` gives the reads to fail, where `n` counts the order lists read
    before the run, so the run's own first list is `n + 1`.
    """
    made = world()
    decided(made)
    made.clock.at = START
    reads = {} if fault is None else fault(made.log.reads.get("orders", 0))
    made.faults = Faults(reads=reads, **faults)  # type: ignore[arg-type]
    code = suite(made).order("buy")
    return code, records(made)


def test_the_send_and_cancel_times_are_the_ones_542_names() -> None:
    # #542's build audit: the order goes out by close−16 and is cancelled at close−13.
    assert (SEND_BY, CANCEL_AT) == (BeforeClose(16), BeforeClose(13))
    code, found = _measured()
    assert code == 0
    (cancel,) = [r for r in found if r["step"] == "cancel"]
    at = datetime.fromisoformat(cancel["at"])
    cutoff = close_of(FULL) - timedelta(minutes=13)
    assert cutoff <= at <= cutoff + timedelta(seconds=5)
    (lists,) = [r for r in found if r["step"] == "lists"]
    assert len(lists["seconds"]) == 5 and lists["whole"] == [True] * 5


def test_an_order_list_that_fails_while_the_order_lists_fails_the_run() -> None:
    code, found = _measured(lambda n: {("orders", n + 1): LOOKUP})
    assert code == 1
    said = {r["step"]: r["said"] for r in found}
    assert said["listed"].startswith("a read of the order list failed")
    assert said["lists"].startswith("the longest of 5")
    assert said["end"] == "the run took every step, and listed failed"


def test_an_order_the_broker_never_lists_fails_the_run_and_is_still_cancelled() -> None:
    # A short list leaves out its last row, which is the run's one order.
    code, found = _measured(lambda n: {("orders", n + k): ReadFault.SHORT for k in range(1, 62)})
    assert code == 1
    said = {r["step"]: r["said"] for r in found}
    assert said["listed"] == f"{ID} was not listed within 0:01:00"
    assert said["settled"].startswith(f"{ID} is Cancelled")


@pytest.mark.parametrize(
    ("fault", "said"), [(LOOKUP, "a full order list failed"), (ReadFault.SHORT, "the longest of 5")]
)
def test_a_full_order_list_that_fails_or_comes_short_fails_the_run(fault, said) -> None:
    code, found = _measured(lambda n: {("orders", n + 2): fault})
    assert code == 1
    (lists,) = [r for r in found if r["step"] == "lists"]
    assert lists["said"].startswith(said)
    assert fault is LOOKUP or lists["whole"] == [False, True, True, True, True]


def test_an_order_the_broker_rejects_ends_the_run_at_once() -> None:
    code, found = _measured(orders={ID: OrderFault.REJECT})
    assert code == 1
    assert [(r["step"], r["said"]) for r in found][1:] == [
        ("send", f"{ID} is Rejected"),
        ("end", "its order is Rejected"),
    ]


def test_a_cancel_that_halts_ends_the_run_with_no_end() -> None:
    code, found = _measured(orders={ID: OrderFault.REJECT_LATER})
    assert code == 1
    assert [r["step"] for r in found][-1] == "cancel"
    assert found[-1]["said"].startswith("the cancel halted")


def test_a_cancel_confirmed_after_a_wait_is_looked_up_until_it_settles() -> None:
    until = to_utc(FULL, CANCEL_AT) + timedelta(seconds=30)
    fault = CancelUntil(CancelFault.LOSE_CONFIRMATION, until)
    code, found = _measured(cancels={ID: fault})
    said = {r["step"]: r["said"] for r in found}
    assert said["cancel"] == f"{ID} is CancelSent"
    assert said["settled"] == f"{ID} is Cancelled, 30 s after its cancel"


def test_the_end_record_names_each_step_that_failed_and_the_exit_code() -> None:
    # A detached run's records are all the owner reads, so its end says what its code says.
    code, found = _measured(cancels={ID: CancelFault.REFUSE})
    assert code == 1
    assert found[-1]["step"] == "end" and found[-1]["code"] == 1
    assert found[-1]["said"] == "the run took every step, and settled failed"
    code, found = _measured()
    assert code == 0 and found[-1]["code"] == 0
    assert found[-1]["said"] == "the run took every step"
    # Two steps that fail are both named.
    code, found = _measured(lambda n: {("orders", n + 1): LOOKUP}, cancels={ID: CancelFault.REFUSE})
    assert code == 1 and found[-1]["said"] == "the run took every step, and listed, settled failed"


def test_a_lookup_whose_answer_cannot_be_stored_fails_the_run_and_stops_no_step() -> None:
    made = world()
    decided(made)
    made.clock.at = START
    run = suite(made)
    run._storage = _Failing(run._storage, "lookup-1.json")
    assert run.order("buy") == 1
    said = {r["step"]: r["said"] for r in records(made)}
    assert said["lookup"].startswith("the lookup by the broker's id names the order's own id, and")
    assert said["settled"].startswith(f"{ID} is Cancelled")
    assert said["end"] == "the run took every step, and a record failed"


@pytest.mark.parametrize("where", ["the broker", "the wait"])
def test_an_error_before_the_run_is_journaled_refuses_it_and_records_why(where: str) -> None:
    made = world()
    decided(made)
    made.clock.at = START
    out = io.StringIO()
    run = suite(made, out=out)

    def broken(*args: object) -> object:
        raise RuntimeError("the key could not be read")

    if where == "the broker":
        run._brokers = broken
    else:
        run._decision = broken  # type: ignore[method-assign]
    assert run.order("buy") == 2
    assert "refused: RuntimeError: the key could not be read" in out.getvalue()
    assert not made.view().suites and made.submits() == []


def test_a_run_started_before_the_open_is_refused_naming_no_session() -> None:
    made = world()
    decided(made)
    made.clock.at = TABLE.opened_by(DECIDED).open - timedelta(hours=1)
    out = io.StringIO()
    assert suite(made, out=out).order("buy") == 2
    assert "refused: no session is open at" in out.getvalue()


def test_a_step_that_raises_before_the_order_is_journaled_sends_no_cancel() -> None:
    made = world()
    decided(made)
    made.clock.at = START
    out = io.StringIO()
    run = suite(made, out=out)

    def steps(*args: object, **kwargs: object) -> int:
        raise RuntimeError("the switch could not be read")

    run._steps = steps  # type: ignore[method-assign]
    assert run.order("buy") == 1
    assert f"{ID} was never journaled, so no cancel goes out" in out.getvalue()


# The run's checks


def test_a_run_refuses_while_an_earlier_runs_order_still_works() -> None:
    made = world(Faults(cancels={ID: CancelFault.REFUSE}))
    assert bought(made) == 1
    view = made.view()
    assert view.suite_ends and view.orders[ID].state is OrderState.ACKNOWLEDGED
    with pytest.raises(_Refused, match=f"an earlier run's order {ID} has not ended"):
        suite(made)._may_start(view)


def test_a_buy_refuses_while_an_earlier_run_holds_a_share() -> None:
    made = world(Faults(cancels={ID: CancelFault.REFUSE}))
    assert bought(made) == 1
    decided(made, after(FULL))
    made.clock.at = close_of(after(FULL)) - timedelta(minutes=20, seconds=4)
    out = io.StringIO()
    assert suite(made, out=out).order("buy") == 2
    assert "an earlier run holds 1 GLD, which `sell` sells" in out.getvalue()


def test_a_run_waits_for_its_own_sessions_decision_and_not_yesterdays() -> None:
    made = world()
    decided(made)
    made.clock.at = close_of(after(FULL)) - timedelta(minutes=30)
    out = io.StringIO()
    assert suite(made, out=out).order("buy") == 2
    assert f"holds no decision of {after(FULL).isoformat()}" in out.getvalue()
    assert not made.view().suites


def test_a_run_past_its_send_time_once_journaled_abandons_its_order() -> None:
    made = world()
    decided(made)
    made.clock.at = START

    def before(number: int, op: str, key_: str) -> None:
        if "suite" in made.kinds()[-1:]:
            made.clock.at = max(made.clock.at, to_utc(FULL, SEND_BY) + timedelta(seconds=1))

    made.store.before = before
    out = io.StringIO()
    assert suite(made, out=out).order("buy") == 1
    made.store.before = None
    view = made.view()
    assert view.orders[ID].state is OrderState.ABANDONED and made.submits() == []
    assert "its order would go out past close−16" in out.getvalue() and view.suite_ends


@pytest.mark.parametrize(
    ("mode", "run", "reason", "said"),
    [
        (Mode.SHADOW, 0, "done", "the paper account's, not shadow's"),
        (Mode.PAPER, 0, "", "a reason of 1 to"),
        (Mode.PAPER, 0, "x" * (REASON_LIMIT + 1), "a reason of 1 to"),
        (Mode.PAPER, 1, "done", "is no contract-suite run"),
    ],
)
def test_a_release_refuses_and_journals_nothing(mode, run, reason, said) -> None:
    made = world(Faults(orders={ID: OrderFault.LOSE_ANSWER}))
    assert bought(made) == 1
    (suite_run,) = made.view().suites
    before = made.kinds()
    out = io.StringIO()
    assert suite(made, mode, out).release(run or suite_run, reason) == 2
    assert said in out.getvalue() and made.kinds() == before


def test_a_release_whose_record_cannot_be_stored_fails() -> None:
    made = world(Faults(orders={ID: OrderFault.LOSE_ANSWER}))
    assert bought(made) == 1
    (run,) = made.view().suites
    released = suite(made)
    released._storage = _Failing(released._storage, "-released.json")
    assert released.release(run, "settled") == 1
    assert run in made.view().suite_ends


def test_a_release_of_an_ended_run_whose_record_cannot_be_stored_fails() -> None:
    made = world(Faults(orders={ID: OrderFault.LOSE_ANSWER}))
    assert bought(made) == 1
    (run,) = made.view().suites
    assert suite(made).release(run, "settled") == 0
    again = suite(made)
    again._storage = _Failing(again._storage, "-released.json")
    before = made.kinds()
    assert again.release(run, "again") == 1
    assert made.kinds() == before


def test_a_release_that_cannot_build_its_broker_fails_and_journals_nothing() -> None:
    made = world(Faults(orders={ID: OrderFault.LOSE_ANSWER}))
    assert bought(made) == 1
    (run,) = made.view().suites
    out = io.StringIO()
    released = suite(made, out=out)

    def unbuilt(at: datetime) -> object:
        raise RuntimeError("the broker key could not be read")

    released._brokers = unbuilt  # type: ignore[assignment]
    assert released.release(run, "settled") == 1
    assert "released: no broker was built: RuntimeError: the broker key" in out.getvalue()
    assert run not in made.view().suite_ends


def test_a_run_whose_end_is_not_journaled_says_so_with_code_1(monkeypatch) -> None:
    made = world()
    decided(made)
    made.clock.at = START
    real = runs.recorded

    def refused(account, view, decide, report):
        if isinstance(decide(view), SuiteEndEntry):
            raise Halt("the journal does not answer")
        return real(account, view, decide, report)

    monkeypatch.setattr(runs, "recorded", refused)
    assert suite(made).order("buy") == 1
    end = records(made)[-1]
    assert end["step"] == "end" and end["code"] == 1
    assert end["said"] == "the run's end was not journaled: the journal does not answer"


def test_pages_that_agree_fail_where_a_record_cannot_be_stored(monkeypatch) -> None:
    made = world(Faults(cancels={ID: CancelFault.REFUSE}))
    assert bought(made) == 1
    decided(made, after(FULL))
    made.clock.at = close_of(after(FULL)) - timedelta(minutes=20, seconds=4)
    assert suite(made).order("sell") == 0
    made.clock.at = close_of(after(FULL)) + timedelta(minutes=1)
    # Two orders and two activities, so both reads measure something in pages of one row.
    two = SimpleNamespace(
        records=(SimpleNamespace(record_id="a"), SimpleNamespace(record_id="b")), whole=True
    )
    monkeypatch.setattr(OrderPath, "activities", lambda path, since: two)
    assert suite(made).pages(1) == 0
    run = suite(made)
    run._storage = _Failing(run._storage, "-orders.json")
    assert run.pages(1) == 1


def test_pages_that_cannot_build_a_broker_are_refused() -> None:
    made = world()
    bought(made)
    made.clock.at = close_of(FULL) + timedelta(minutes=1)
    out = io.StringIO()
    run = suite(made, out=out)

    def unbuilt(at: datetime) -> object:
        raise RuntimeError("the broker key could not be read")

    run._brokers = unbuilt  # type: ignore[assignment]
    assert run.pages(1) == 2
    assert "refused: RuntimeError: the broker key could not be read" in out.getvalue()


def test_a_release_takes_a_reason_of_the_longest_length() -> None:
    made = world(Faults(orders={ID: OrderFault.LOSE_ANSWER}))
    assert bought(made) == 1
    (run,) = made.view().suites
    assert suite(made).release(run, "x" * REASON_LIMIT) == 0
    assert run in made.view().suite_ends


def test_the_pages_step_compares_each_read_after_the_close() -> None:
    made = world(Faults(cancels={ID: CancelFault.REFUSE}))
    assert bought(made) == 1
    decided(made, after(FULL))
    made.clock.at = close_of(after(FULL)) - timedelta(minutes=20, seconds=4)
    assert suite(made).order("sell") == 0
    out = io.StringIO()
    # Before the close it reads nothing, and on any account but paper's either.
    assert suite(made, out=out).pages(1) == 2
    assert suite(made, Mode.SHADOW, out).pages(1) == 2
    made.clock.at = close_of(after(FULL)) + timedelta(minutes=1)
    # The simulated broker lists the two orders and no activity, so the activities measure
    # nothing and the step fails, while the orders read the same in pages of one row.
    paged = io.StringIO()
    assert suite(made, out=paged).pages(1) == 1
    assert "orders: 2 rows in pages of 1 and 2 read whole, the same\n" in paged.getvalue()
    assert "activities: 0 rows" in paged.getvalue()
    # A page as large as every row measures nothing either.
    whole = io.StringIO()
    assert suite(made, out=whole).pages(1000) == 1
    assert "orders: 2 rows in pages of 1000 and 2 read whole, the same, and" in whole.getvalue()
    said = out.getvalue()
    assert "after now" in said and "not shadow's" in said
    run = suite(made, out=out)
    run._paged = None
    assert run.pages(1) == 2 and "the run builds no broker with smaller pages" in out.getvalue()


# A read's ids, and whether it is whole. An id stands for an order's and an activity's alike.
Read = tuple[list[str], bool]
SAME: Read = (["a", "b", "c"], True)


def _paging(
    monkeypatch, name: str, paged: Read | Exception, whole: Read | Exception, page: int = 1
) -> tuple[int, dict]:
    """The pages step in pages of `page` rows, where list `name` reads `paged` in pages and `whole`
    whole, and its exit code and `name`'s record."""
    code, found = _paged_lists(monkeypatch, name, paged, whole, page)
    return code, found[name]


def _paged_lists(
    monkeypatch, name: str, paged: Read | Exception, whole: Read | Exception, page: int = 1
) -> tuple[int, dict[str, dict]]:
    """`_paging`'s run, with the record of each list.

    The other list reads three rows the same both ways, so only `name` can fail the step. A
    read may hold an id twice, as Alpaca's adapter keeps a page that repeats one and ends the
    read as not whole, which no fault of the simulated broker does.
    """
    made = world()
    bought(made)
    made.clock.at = close_of(FULL) + timedelta(minutes=1)
    reads = {"orders": (SAME, SAME), "activities": (SAME, SAME), name: (paged, whole)}
    run = suite(made)
    small = made.broker()
    asked: list[int] = []
    run._paged = lambda size: asked.append(size) or small  # type: ignore[method-assign]
    # The order paths built on the broker with small pages, so a read is told apart by the
    # broker its path holds rather than by the order the step reads in.
    paging: set[int] = set()
    built = run._account.path

    def path(broker, report) -> OrderPath:
        made_path = built(broker, report)
        if broker is small:
            paging.add(id(made_path))
        return made_path

    monkeypatch.setattr(run._account, "path", path)

    def listed(kind: str):
        def read(path: OrderPath, since: datetime) -> SimpleNamespace:
            got = reads[kind][0 if id(path) in paging else 1]
            if isinstance(got, Exception):
                raise got
            ids, is_whole = got
            rows = tuple(SimpleNamespace(broker_order_id=i, record_id=i) for i in ids)
            return SimpleNamespace(orders=rows, records=rows, whole=is_whole)

        return read

    monkeypatch.setattr(OrderPath, "orders", listed("orders"))
    monkeypatch.setattr(OrderPath, "activities", listed("activities"))
    code = run.pages(page)
    # The step builds its small-page broker with the page it was asked for.
    assert asked == [page]
    found = {}
    for kind in ("orders", "activities"):
        (found[kind],) = [
            json.loads(data)
            for key, data in made.store.blobs.items()
            if key.endswith(f"-{kind}.json")
        ]
    return code, found


CUT = "unmeasured: the read in pages was cut short"
TWICE = "so the broker broke a paging rule, which a rerun with a larger page can hide"
MOVED = "so a paging rule broke or a row was booked between the reads"


@pytest.mark.parametrize("name", ["orders", "activities"])
@pytest.mark.parametrize(
    ("paged", "whole", "same", "said"),
    [
        # Both whole and the same, which is the one case that holds.
        (SAME, SAME, True, "3 rows in pages of 1 and 3 read whole, the same"),
        # Both whole and different, by a row or by the order of the rows.
        ((["a", "c"], True), SAME, False, "2 rows in pages of 1 and 3 read whole, not the same"),
        # A read in pages that stops after one page and says it is whole, as a cursor that
        # ends paging early shows, is measured by the whole read's rows.
        ((["a"], True), SAME, False, "1 rows in pages of 1 and 3 read whole, not the same"),
        (
            (["b", "a", "c"], True),
            SAME,
            False,
            "3 rows in pages of 1 and 3 read whole, not the same",
        ),
        # The read in pages cut short, which is no difference, and names a page to rerun with.
        (
            (["a"], False),
            SAME,
            None,
            f"1 rows in pages of 1 and 3 read whole, {CUT}, so rerun with --page 2 to measure "
            "this list",
        ),
        (
            ([], False),
            (["a"], True),
            None,
            f"0 rows in pages of 1 and 1 read whole, {CUT}, and 1 rows fit in one page of any "
            "size, which measures nothing",
        ),
        # The whole read cut short, so the list's length is unknown and no page is named.
        (
            SAME,
            (["a", "b"], False),
            None,
            "3 rows in pages of 1 and 2 read whole, unmeasured: the whole read was cut short, "
            "so how many rows the list holds is unknown and no page is named to rerun with",
        ),
        (
            (["a"], False),
            (["a", "b"], False),
            None,
            "1 rows in pages of 1 and 2 read whole, unmeasured: the whole read was cut short, "
            "and so was the read in pages, so how many rows the list holds is unknown and no "
            "page is named to rerun with",
        ),
        (
            (["a", "b"], False),
            (["a"], False),
            None,
            "2 rows in pages of 1 and 1 read whole, unmeasured: the whole read was cut short, "
            "and so was the read in pages, so how many rows the list holds is unknown and no "
            "page is named to rerun with",
        ),
        # A read cut short whose rows are not the first rows of the other read, which is a
        # difference, though a row booked between the reads shows the same way.
        (
            (["a", "c"], False),
            SAME,
            False,
            f"2 rows in pages of 1 and 3 read whole, not the same: the reads disagree within "
            f"their first 2 rows, {MOVED}",
        ),
        (
            SAME,
            (["b"], False),
            False,
            f"3 rows in pages of 1 and 1 read whole, not the same: the reads disagree within "
            f"their first 1 rows, {MOVED}",
        ),
        (
            (["b", "a"], False),
            SAME,
            False,
            f"2 rows in pages of 1 and 3 read whole, not the same: the reads disagree within "
            f"their first 2 rows, {MOVED}",
        ),
        (
            (["a", "b", "c", "d"], False),
            SAME,
            False,
            f"4 rows in pages of 1 and 3 read whole, not the same: the reads disagree within "
            f"their first 4 rows, {MOVED}",
        ),
        (
            (["b"], False),
            (["a", "b"], False),
            False,
            f"1 rows in pages of 1 and 2 read whole, not the same: the reads disagree within "
            f"their first 1 rows, {MOVED}",
        ),
        (
            (["a"], True),
            (["a", "b"], False),
            False,
            f"1 rows in pages of 1 and 2 read whole, not the same: the reads disagree within "
            f"their first 2 rows, {MOVED}",
        ),
        # A read not whole that holds an id twice, which is a difference and names no page.
        (
            (["a", "b", "b"], False),
            SAME,
            False,
            f"3 rows in pages of 1 and 3 read whole, not the same: the read in pages holds b "
            f"twice, {TWICE}",
        ),
        (
            SAME,
            (["a", "b", "b"], False),
            False,
            f"3 rows in pages of 1 and 3 read whole, not the same: the whole read holds b "
            f"twice, {TWICE}",
        ),
        (
            (["a", "a"], False),
            (["c", "b", "c"], True),
            False,
            f"2 rows in pages of 1 and 3 read whole, not the same: each read holds an id twice, "
            f"a in pages and c whole, {TWICE}",
        ),
    ],
)
def test_pages_read_a_repeat_or_a_mismatched_prefix_as_a_difference_and_a_cut_read_as_unmeasured(
    monkeypatch, name, paged, whole, same, said
) -> None:
    code, found = _paging(monkeypatch, name, paged, whole)
    assert code == (0 if same else 1)
    assert found["said"] == said and found["same"] is same
    # A list cut short is unmeasured unless its rows show a difference, which is measured.
    assert found["measured"] is (same is not None)
    assert (found["paged_rows"], found["paged_whole"]) == (len(paged[0]), paged[1])
    assert (found["rows"], found["whole"]) == (len(whole[0]), whole[1])


@pytest.mark.parametrize("name", ["orders", "activities"])
@pytest.mark.parametrize("failed", ["paged", "whole"])
@pytest.mark.parametrize("halted", [False, True])
def test_a_read_that_fails_fails_the_step_and_names_the_error(
    monkeypatch, name, failed, halted
) -> None:
    """A read that raises fails the step, though the other list read the same both ways."""
    if halted:
        refused: Exception = Halt("the broker answered for another account")
        said = "a read failed: the broker answered for another account"
    else:
        refused = BrokerUnavailable(name, RateLimited)
        said = f"a read failed: BrokerUnavailable: the broker's {name} failed with RateLimited"
    reads = {"paged": SAME, "whole": SAME, failed: refused}
    code, found = _paged_lists(monkeypatch, name, reads["paged"], reads["whole"])
    assert code == 1
    assert found[name]["said"] == said
    # The other list still gets its line after the failed one.
    (other,) = {"orders", "activities"} - {name}
    assert found[other]["said"] == "3 rows in pages of 1 and 3 read whole, the same"
    assert found[other]["same"] is True


def test_a_list_cut_short_in_pages_names_a_page_alpacas_adapter_takes() -> None:
    # One `--page` sets both lists' page, and the adapter refuses an order page past 500 and
    # an activity page past 100.
    assert runs.RERUN_PAGE == min(ORDER_PAGE, RECORD_PAGE)


@pytest.mark.parametrize("name", ["orders", "activities"])
@pytest.mark.parametrize(
    ("paged", "same", "said"),
    [
        (SAME, True, "3 rows in pages of 3 and 3 read whole, the same"),
        # Two whole reads that differ within one page measured no paging either.
        ((["a", "c"], True), False, "2 rows in pages of 3 and 3 read whole, not the same"),
    ],
)
def test_a_list_that_fills_one_page_exactly_measures_nothing(
    monkeypatch, name, paged, same, said
) -> None:
    code, found = _paging(monkeypatch, name, paged, SAME, page=3)
    assert code == 1 and (found["same"], found["measured"]) == (same, False)
    assert (
        found["said"] == f"{said}, and 3 rows a page reads them in one page, which measures nothing"
    )


@pytest.mark.parametrize("name", ["orders", "activities"])
def test_a_read_in_pages_that_takes_two_pages_measures_the_list(monkeypatch, name) -> None:
    """A read in pages that holds more rows than one page paged, though the whole read fits."""
    code, found = _paging(monkeypatch, name, (["a", "b", "c", "d"], True), SAME, page=3)
    assert code == 1 and (found["same"], found["measured"]) == (False, True)
    assert found["said"] == "4 rows in pages of 3 and 3 read whole, not the same"


MANY = [str(n) for n in range(250)]


@pytest.mark.parametrize("name", ["orders", "activities"])
@pytest.mark.parametrize(
    ("kept", "total", "page", "ending"),
    [
        (40, 250, 1, "so rerun with --page 100 to measure this list"),
        # Pages of 100 cut short again name the same page, and say a rerun may be cut short.
        (
            200,
            250,
            100,
            "so rerun with --page 100, though no page of at most 100 that measures this list "
            "reads it in fewer requests than pages of 100, so the rerun may be cut short again",
        ),
        # A page smaller than the one cut short, which reads the list in as few requests.
        (
            49,
            50,
            50,
            "so rerun with --page 49, though no page of at most 100 that measures this list "
            "reads it in fewer requests than pages of 50, so the rerun may be cut short again",
        ),
    ],
)
def test_a_list_cut_short_in_pages_names_a_page_of_at_most_100(
    monkeypatch, name, kept, total, page, ending
) -> None:
    paged, whole = (MANY[:kept], False), (MANY[:total], True)
    code, found = _paging(monkeypatch, name, paged, whole, page=page)
    assert code == 1 and found["said"].endswith(f"{CUT}, {ending}")


@pytest.mark.parametrize(
    ("nth", "said"),
    [
        (
            1,
            f"orders: 1 rows in pages of 1 and 2 read whole, {CUT}, so rerun with --page 1, though",
        ),
        (2, "orders: 2 rows in pages of 1 and 1 read whole, unmeasured: the whole read was cut"),
    ],
)
def test_an_order_list_the_simulated_broker_cuts_short_is_unmeasured(nth, said) -> None:
    made = world(Faults(cancels={ID: CancelFault.REFUSE}))
    assert bought(made) == 1
    decided(made, after(FULL))
    made.clock.at = close_of(after(FULL)) - timedelta(minutes=20, seconds=4)
    assert suite(made).order("sell") == 0
    made.clock.at = close_of(after(FULL)) + timedelta(minutes=1)
    # The step reads the orders in pages first, then whole.
    made.faults = Faults(reads={("orders", made.log.reads.get("orders", 0) + nth): ReadFault.SHORT})
    out = io.StringIO()
    assert suite(made, out=out).pages(1) == 1
    assert said in out.getvalue() and "not the same" not in out.getvalue()


def test_no_strategy_takes_the_suites_name() -> None:
    with pytest.raises(Halt, match="is the contract suite's, which no strategy takes"):
        parse_strategy(SUITE, b'instruments = ["GLD"]\n')


def test_the_runs_stress_record_is_the_first_strategy_by_name_that_trades_gld() -> None:
    made = world()
    run = suite(made)
    uso = parse_strategy("aaa", b'instruments = ["USO"]\n')
    later = parse_strategy("zzz", b'instruments = ["GLD"]\n')
    earlier = parse_strategy("mmm", b'instruments = ["USO", "GLD"]\n')
    run._strategies = (later, uso, earlier)
    assert run._stress() == "mmm"
    run._strategies = (uso,)
    with pytest.raises(_Refused, match="no strategy of the deployment trades GLD"):
        run._stress()


# What the journal's fold refuses of a suite run


def _suite_entry(made: SendWorld, **changes: object) -> SuiteEntry:
    ((seq, decision),) = made.view().decisions.items()
    at = changes.pop("at", decision.decision_at + timedelta(seconds=1))
    order = OrderIntent(order_id(SUITE, at, 1), SUITE, GLD, Decimal(1), *MOC)
    fields = {
        "deployment": DEPLOYMENT,
        "run": made.run,
        "started_at": at,
        "decision": seq,
        "orders": (order,),
        "stress": CHAN,
    }
    return SuiteEntry(**(fields | changes))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ("again", "is a second suite run"),
        ("no decision", "which is no decision before it"),
        ("at the decision", "not after the decision at"),
        ("next session", "not after the decision at"),
        ("a strategy's", "which is not what the order or its id says"),
        ("wrong place", "which is not what the order or its id says"),
    ],
)
def test_the_fold_halts_on_a_suite_run_that_does_not_hold(change: str, said: str) -> None:
    made = world()
    decided(made)
    ((seq, decision),) = made.view().decisions.items()
    entry = _suite_entry(made)
    at = entry.started_at
    (order,) = entry.orders
    if change == "again":
        made._record(entry)
        entry = replace(entry, stress="other")
    bad = {
        "again": entry,
        "no decision": replace(entry, decision=seq + 1000),
        "at the decision": _suite_entry(made, at=decision.decision_at),
        "next session": _suite_entry(made, at=close_of(after(FULL)) - timedelta(minutes=30)),
        "a strategy's": replace(entry, orders=(replace(order, strategy=CHAN),)),
        "wrong place": replace(
            entry, orders=(replace(order, client_order_id=order_id(SUITE, at, 2)),)
        ),
    }[change]
    with pytest.raises(Halt, match=re.escape(said)):
        made._record(bad)


def test_the_fold_keeps_a_runs_first_end_and_halts_on_the_end_of_no_run() -> None:
    made = world()
    decided(made)
    run = made._record(_suite_entry(made))
    first = made._record(SuiteEndEntry(run, False, "first"))
    made._record(SuiteEndEntry(run, True, "second"))
    assert made.view().suite_ends == {run: first}
    with pytest.raises(Halt, match="which is no suite run before it"):
        made._record(SuiteEndEntry(run + 1000, False, "none"))


# The command


class _Asked:
    """A run that records which step the command asked of it."""

    def __init__(self) -> None:
        self.asked: list[tuple[object, ...]] = []

    def order(self, side: str) -> int:
        self.asked.append(("order", side))
        return 0

    def pages(self, page: int) -> int:
        self.asked.append(("pages", page))
        return 0

    def release(self, run: int, reason: str) -> int:
        self.asked.append(("release", run, reason))
        return 0


def test_5_the_command_refuses_a_container_it_cannot_build_a_paper_run_in(monkeypatch) -> None:
    def built(out):
        raise ValueError("a contract-suite run is the paper account's, not shadow's")

    monkeypatch.setattr(command, "_built", built)
    out = io.StringIO()
    assert command.main(["buy"], out=out) == 2
    assert (
        out.getvalue()
        == "unrun: ValueError: a contract-suite run is the paper account's, not shadow's\n"
    )


def test_the_command_runs_the_step_it_names(monkeypatch) -> None:
    run = _Asked()
    monkeypatch.setattr(command, "_built", lambda out: (run, None))
    for argv in (["buy"], ["sell"], ["pages"], ["pages", "--page", "3"], ["release", "7", "done"]):
        assert command.main(argv) == 0
    # One row a page measures the paging once the account holds a bought and a sold order.
    assert run.asked == [
        ("order", "buy"),
        ("order", "sell"),
        ("pages", 1),
        ("pages", 3),
        ("release", 7, "done"),
    ]


def test_the_command_says_what_raised_and_fails(monkeypatch) -> None:
    class Raising(_Asked):
        def order(self, side: str) -> int:
            raise RuntimeError("the journal broke")

    monkeypatch.setattr(command, "_built", lambda out: (Raising(), None))
    out = io.StringIO()
    assert command.main(["buy"], out=out) == 1
    assert out.getvalue() == "failed: RuntimeError: the journal broke\n"
