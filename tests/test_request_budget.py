"""#510: the request budget, each process's share of the broker account's requests a minute.

The cases follow the issue's items. Every figure is made up except the
budget's own, which `core.budget` holds and the rate-limit section of
docs/architecture/05-building-blocks.md quotes. The clock is the order
world's, whose monotonic reading moves only as the budget pauses, so each
wait is measured exactly.
"""

from __future__ import annotations

import ast
import importlib
import re
import threading
from contextlib import suppress
from datetime import timedelta
from pathlib import Path

import pytest

from ithildinruntime.core import CANCEL_LIMIT, BrokerUnavailable, Halt, Mode, OrderState, Outcome
from ithildinruntime.core import budget as budget_module
from ithildinruntime.core.budget import (
    LIMIT,
    NEAR_SHARE,
    ORDERS,
    ORDERS_LANE,
    PLANNED,
    REQUEST_TIME,
    RESERVE,
    RESERVE_LANE,
    SUITE,
    TOKENS,
    Budget,
    HeldBack,
    Share,
    forget,
    held_back,
    instance_share,
    lane,
    not_after,
    planned,
    reserved,
    reserving,
)
from ithildinruntime.execution import breaker as breaker_module
from ithildinruntime.execution.alarms import BUDGET_NEAR, RATE_LIMITED
from ithildinruntime.execution.breaker import FAILURES, Breaker
from ithildinruntime.execution.brokers import alpaca, simulated
from ithildinruntime.execution.brokers.alpaca import (
    CALL_DEADLINE,
    CONNECT_TIMEOUT,
    ORDER_PAGE,
    READ_TIMEOUT,
    AlpacaBroker,
    Reply,
)
from ithildinruntime.execution.order_path import HELD_BACK, cancel_entry, row_answer
from ithildinruntime.journal import AbandonedEntry, CancelAnswerEntry
from ithildinruntime.monitoring import load
from ithildinruntime.runtime import units
from ithildinruntime.runtime.execution_worker import StoredAnswers, StoredBrokers
from ithildinruntime.runtime.units import MOST
from tests.support.fake_broker import accepted, says
from tests.support.order_world import Alarms, Clock, World, last
from tests.test_alpaca import (
    AT,
    BASE,
    CONFIGURATION,
    KEY_ID,
    SECRET,
    SETTINGS_PAGE,
    Script,
    an_order,
    body,
    intent,
    uuid,
)
from tests.test_cancel import AT as CANCELLED_AT
from tests.test_cancel import CLOSES, FIRST, ORDER, PAIR, SECOND
from tests.test_execution_worker import ACCOUNT as WORKER_ACCOUNT
from tests.test_execution_worker import AT as DECIDED
from tests.test_execution_worker import Case

ROOT = Path(__file__).resolve().parents[1]
BUILDING_BLOCKS = ROOT / "docs" / "architecture" / "05-building-blocks.md"
PROCESS = "execution-1"
# Two instances' share, as `units.INSTANCES` counts them.
TWO = instance_share(2)


@pytest.fixture(autouse=True)
def _forgotten():
    """Each case starts and ends with nothing held back on its thread."""
    forget()
    yield
    forget()


@pytest.fixture
def case(tmp_path: Path):
    made = Case(tmp_path)
    yield made
    made.queue.close()


def shadow(case: Case):
    """Shadow's worker over the case's opened account, whose clock has reached the decision."""
    from ithildinruntime.adapters import HistoryClock

    case.opened()
    clock = HistoryClock(readings=None)
    clock.wait_until(DECIDED[0], lambda: None)  # type: ignore[arg-type]
    return case.worker(Mode.SHADOW, clock=clock)


def budget(clock: Clock, share: Share = TWO, alarms: Alarms | None = None) -> Budget:
    """A budget whose pause moves the test clock, so each wait is measured."""
    sent = alarms or Alarms()
    return Budget(
        clock,
        share,
        process=PROCESS,
        pause=clock.wait,
        alarm=sent.alarm,
        near=BUDGET_NEAR,
        refused=RATE_LIMITED,
    )


def adapter(budgeted: Budget, clock: Clock, *answers: object) -> tuple[AlpacaBroker, Script]:
    script = Script(*answers)
    made = AlpacaBroker(ACCOUNT, KEY_ID, SECRET, BASE, clock, transport=script, budget=budgeted)
    return made, script


ACCOUNT = "paper-1"


# 1. Two buckets a process, starting empty.


def test_1_each_bucket_starts_empty_refills_at_its_share_and_holds_at_most_its_tokens() -> None:
    clock = Clock(AT)
    made = budget(clock, Share(60, 30))
    with reserved():
        made.take("cancel", 20.0, moves=True)
    # Each starts empty, so the reserve's first token comes after 2 seconds at 30 a minute,
    # and the orders bucket, its own, had only those 2 seconds of 60 a minute.
    assert clock.waits == [2.0]
    for _ in range(3):
        made.take("open_orders", 20.0, moves=False)
    assert clock.waits == [2.0, 1.0]
    clock.wait(100.0)
    clock.waits.clear()
    for _ in range(TOKENS):
        made.take("open_orders", 20.0, moves=False)
    # A full bucket holds `TOKENS`, and the next waits for the refill.
    assert clock.waits == []
    made.take("open_orders", 20.0, moves=False)
    assert clock.waits == [1.0]


def test_1_a_process_with_no_reserve_draws_both_kinds_on_its_one_bucket() -> None:
    clock = Clock(AT)
    made = budget(clock, Share(SUITE, 0))
    assert made.reserve is None
    with reserved():
        made.take("cancel", 20.0, moves=False)
    made.take("open_orders", 20.0, moves=False)
    # 12 a minute is a token every 5 seconds, and both requests took one.
    assert clock.waits == [5.0, 5.0]


# 2 and 3. Every share and every bucket's tokens stay under 75% of the documented limit.


def test_2_every_share_and_token_adds_to_at_most_75_percent_of_the_limit_at_two_and_three() -> None:
    assert LIMIT == 200 and PLANNED == LIMIT * 3 // 4 == 150
    assert RESERVE * 4 == LIMIT
    assert planned(2) == 2 * (30 + 25 + 2 * TOKENS) + SUITE + TOKENS == 142
    assert planned(3) == 3 * (20 + 16 + 2 * TOKENS) + SUITE + TOKENS == 148
    assert planned(2) <= PLANNED and planned(3) <= PLANNED
    # A fourth instance breaks the sum, so a layout past three changes the figures first.
    assert planned(4) == 156 > PLANNED
    assert instance_share(2) == Share(ORDERS // 2, RESERVE // 2) == Share(30, 25)
    assert instance_share(3) == Share(20, 16)
    # The most execution instances a release allows a VM to run keeps the sum under it (#726).
    assert planned(MOST["execution"]) <= PLANNED


def test_7_drill_rests_busiest_minute_fits_an_instances_share_and_pages_at_three() -> None:
    """05-building-blocks.md quotes this minute: recover, the send stage and one sync pass."""
    account_read = 5
    # Recover's account check reads the settings, as measured below: 2 on paper, 1 on shadow.
    paper_check, shadow_check = SETTINGS_REQUESTS
    # Each of the two new orders reads the broker's clock before its submit, as measured below.
    orders = 2 * _new_orders_requests()
    busiest = account_read + paper_check + account_read + orders + account_read
    assert busiest - paper_check + shadow_check == 20 == instance_share(3).orders
    # On paper the minute passes the share by one, which the bucket's stored tokens carry.
    assert instance_share(3).orders < busiest == 21 <= instance_share(3).orders + TOKENS
    # That minute passes 75% of the orders bucket at three instances, and not at two.
    assert NEAR_SHARE * instance_share(3).orders == 15 < busiest
    assert NEAR_SHARE * instance_share(2).orders == 22.5 > busiest
    text = BUILDING_BLOCKS.read_text()
    assert "That is 21 requests on paper against its 20 a minute at three instances" in text
    assert "and 20 on shadow" in text
    # An unread whitelist leaves the one request a page of settings costs, as shadow's read does.
    assert busiest - paper_check + 1 == 20
    assert "the check sends 1 request and paper's minute is 20 too" in text
    assert "above that minute's 21, so no page fires" in text
    assert "The busiest minute passes 15, 75% of the orders bucket's 20" in text
    assert "the orders bucket's 30 puts the page at 22.5" in text
    assert "A fourth instance would bring the sum to 156" in text


def test_every_429_pages_naming_the_call_under_one_cause_for_the_process() -> None:
    clock, alarms = Clock(AT), Alarms()
    made, script = adapter(budget(clock, alarms=alarms), clock, Reply(429, b""), Reply(429, b""))
    with pytest.raises(BrokerUnavailable):
        made.account()
    with pytest.raises(BrokerUnavailable):
        made.positions()
    assert len(script.asked) == 2
    first, second = alarms.alarms
    assert first.row == second.row == RATE_LIMITED.row
    # One cause for the process, so the pager's hold collapses a flood of them.
    assert first.cause == second.cause == f"{RATE_LIMITED.cause}:{PROCESS}"
    assert "execution-1's account with a 429" in first.reason
    assert "at 1 of its requests in the last minute against a share of 55 a minute" in first.reason
    assert "execution-1's positions with a 429" in second.reason
    assert "at 2 of its requests" in second.reason


def test_3_a_page_that_cannot_be_sent_changes_no_request() -> None:
    clock, alarms = Clock(AT), Alarms()
    alarms.error = OSError("the pager is down")
    made, script = adapter(budget(clock, alarms=alarms), clock, Reply(429, b""))
    with pytest.raises(BrokerUnavailable, match="RateLimited"):
        made.account()
    assert len(script.asked) == 1


# 4. The instance count comes from one place.


def test_4_the_workers_budget_divides_by_the_instances_units_counts(case: Case) -> None:
    worker = case.worker(Mode.SHADOW)
    assert units.INSTANCES == (1, 2)
    assert worker.budget is not None
    assert worker.budget.share == instance_share(len(units.INSTANCES)) == TWO


# 5. One budget a process, shared by every broker it builds on every thread.


def test_5_every_builder_of_the_worker_draws_on_its_one_budget(case: Case) -> None:
    worker = shadow(case)
    assert worker.budget is not None
    worker._brokers(DECIDED[0]).open_orders()  # type: ignore[operator]
    worker.switch._brokers(DECIDED[0]).open_orders()  # type: ignore[operator]
    assert worker.budget.count() == 2
    # A second build of either builder draws on the same one.
    worker._brokers(DECIDED[1]).open_orders()  # type: ignore[operator]
    assert worker.budget.count() == 3


def test_5_a_wait_on_the_orders_bucket_never_holds_back_a_request_on_the_reserve() -> None:
    clock = Clock(AT)
    waiting, release = threading.Event(), threading.Event()

    def pause(seconds: float) -> None:
        if threading.current_thread().name == "reader":
            waiting.set()
            release.wait(10)

    made = Budget(
        clock,
        TWO,
        process=PROCESS,
        pause=pause,
        alarm=lambda alarm: None,
        near=BUDGET_NEAR,
        refused=RATE_LIMITED,
    )
    reader = threading.Thread(
        target=lambda: made.take("open_orders", 20.0, moves=False), name="reader"
    )
    reader.start()
    try:
        assert waiting.wait(5)
        done = threading.Event()

        def cancel() -> None:
            with reserved():
                made.take("cancel", 20.0, moves=True)
            done.set()

        canceller = threading.Thread(target=cancel)
        canceller.start()
        # The cancel's token comes while the read still waits on the other bucket.
        assert done.wait(5)
        canceller.join(5)
        assert reader.is_alive()
    finally:
        release.set()
        reader.join(5)


# 6. The bucket a request draws on follows its caller.


def _table(heading: str) -> list[list[str]]:
    text = BUILDING_BLOCKS.read_text()
    start = text.index(heading)
    lines = text[start:].splitlines()[1:]
    rows = []
    for line in lines:
        if not line.startswith("|"):
            if rows:
                break
            continue
        rows.append([cell.strip() for cell in line.strip("|").split("|")])
    return rows[2:]


def _resolve(dotted: str) -> object:
    module, *names = dotted.split(":")
    found: object = importlib.import_module(f"ithildinruntime.{module}")
    for name in names[0].split("."):
        found = getattr(found, name)
    return found


CALLERS = "**Table:** Which bucket each caller's requests draw on"


def test_6_the_send_stage_settles_a_pairs_leg_in_doubt_on_the_reserve(monkeypatch) -> None:
    from ithildinruntime.execution.brokers.faults import Faults, OrderFault
    from ithildinruntime.execution.order_path import OrderPath
    from tests.support.send_world import SendWorld
    from tests.support.sim_world import FULL, close_of

    made = SendWorld(CLOSES, faults=Faults(orders={SECOND: OrderFault.LOSE_ANSWER}))
    made.ready(close_of(FULL), PAIR)
    lanes: list[str] = []
    settle = OrderPath.settle

    def watched(self, *args, **kwargs):
        lanes.append(lane())
        return settle(self, *args, **kwargs)

    monkeypatch.setattr(OrderPath, "settle", watched)
    made.send_attempt()
    # The partner in doubt is settled before its leg's cancel, on the reserve the cancel draws on.
    assert RESERVE_LANE in lanes, lanes


def test_6_each_callers_row_names_the_bucket_its_code_draws_on() -> None:
    rows = _table(CALLERS)
    assert len(rows) >= 9
    for caller, code, bucket in rows:
        assert bucket in ("Orders", "The reserve"), caller
        for name in re.findall(r"`([^`]+)`", code):
            drawn = getattr(_resolve(name), "reserves", False)
            assert drawn is (bucket == "The reserve"), (caller, name)


def test_6_every_method_that_draws_on_the_reserve_has_a_row() -> None:
    named = {n for _, code, _ in _table(CALLERS) for n in re.findall(r"`([^`]+)`", code)}
    found = set()
    for path in (ROOT / "src" / "ithildinruntime").rglob("*.py"):
        tree = ast.parse(path.read_text())
        module = ".".join(path.relative_to(ROOT / "src" / "ithildinruntime").with_suffix("").parts)
        for cls in (n for n in tree.body if isinstance(n, ast.ClassDef)):
            for method in cls.body:
                if isinstance(method, ast.FunctionDef) and any(
                    isinstance(d, ast.Name) and d.id == "reserving" for d in method.decorator_list
                ):
                    found.add(f"{module}:{cls.name}.{method.name}")
    assert found and found <= named, found - named


def test_6_a_reserving_call_draws_on_the_reserve_and_leaves_it_as_it_returns_or_raises() -> None:
    assert lane() == ORDERS_LANE
    assert reserving(lane)() == RESERVE_LANE
    assert lane() == ORDERS_LANE

    @reserving
    def fails() -> None:
        raise ValueError("made up")

    with pytest.raises(ValueError):
        fails()
    assert lane() == ORDERS_LANE
    with reserved():
        # A call nested inside another stays on the reserve until the outer one returns.
        assert reserving(lane)() == RESERVE_LANE
        assert lane() == RESERVE_LANE


def test_6_a_sync_read_draws_on_orders_while_a_cancel_on_another_thread_draws_on_the_reserve() -> (
    None
):
    seen: dict[str, str] = {}
    inside, leave = threading.Event(), threading.Event()

    @reserving
    def cancel() -> None:
        inside.set()
        leave.wait(5)
        seen["cancel"] = lane()

    other = threading.Thread(target=cancel)
    other.start()
    assert inside.wait(5)
    seen["sync"] = lane()
    leave.set()
    other.join(5)
    assert seen == {"sync": ORDERS_LANE, "cancel": RESERVE_LANE}


@pytest.mark.parametrize("instances", [2, 3])
def test_6_lookups_on_the_reserve_never_queue_ahead_of_a_cancel(instances: int) -> None:
    """The sync's and the start's lookups draw on the reserve beside the kill switch's pass.

    Back to back they once took every token a cancel was waiting for, so the cancel was held
    back and the switch spent its limit of cancels having sent nothing.
    """
    clock = Clock(AT)
    claimed, leave = threading.Semaphore(0), threading.Event()

    def pause(seconds: float) -> None:
        # Each lookup holds its claim and waits on its own thread, so the claims stand
        # together ahead of the cancel.
        if threading.current_thread().name.startswith("lookup"):
            claimed.release()
            leave.wait(10)
        else:
            clock.wait(seconds)

    made = Budget(
        clock,
        instance_share(instances),
        process=PROCESS,
        pause=pause,
        alarm=lambda alarm: None,
        near=BUDGET_NEAR,
        refused=RATE_LIMITED,
    )

    @reserving
    def lookup() -> None:
        try:
            made.take("lookup", CALL_DEADLINE, moves=False)
        except HeldBack:
            claimed.release()

    others = [threading.Thread(target=lookup, name=f"lookup-{n}") for n in range(TOKENS)]
    for each in others:
        each.start()
    for _ in others:
        assert claimed.acquire(timeout=10)
    try:
        with reserved():
            made.take("cancel_order", CALL_DEADLINE, moves=True)
    finally:
        leave.set()
        for each in others:
            each.join(10)
    assert held_back() is None
    # The cancel waits at most one token's refill, whatever the lookups before it.
    assert clock.elapsed <= 60 / instance_share(instances).reserve


@pytest.mark.parametrize("instances", sorted({1, 2, 3, len(units.INSTANCES)}))
def test_6_one_tokens_refill_on_the_reserve_fits_the_wait_a_cancel_may_make(
    instances: int,
) -> None:
    assert 60 / instance_share(instances).reserve + REQUEST_TIME <= CALL_DEADLINE


def test_6_a_lookup_the_reserve_cannot_serve_at_once_draws_on_orders() -> None:
    clock = Clock(AT)
    made = budget(clock, Share(60, 1))
    # The first request starts both buckets empty, and a minute fills the reserve's one token.
    made.take("open_orders", CALL_DEADLINE, moves=False)
    clock.wait(60.0)
    clock.waits.clear()
    with reserved():
        made.take("lookup", CALL_DEADLINE, moves=False)
        assert clock.waits == [] and len(made.reserve.sent) == 1
        # The reserve is empty now, so the next lookup draws on orders' full bucket at once,
        # where it would have waited a minute behind the reserve's refill.
        made.take("lookup", CALL_DEADLINE, moves=False)
    assert clock.waits == [] and made.count() == 2
    # The second drew on orders, so the reserve still counts only the first.
    assert len(made.reserve.sent) == 1


# 7. A token for each request that leaves.


def test_7_each_page_of_a_paged_read_and_each_clock_read_takes_a_token() -> None:
    clock = Clock(AT)
    made = budget(clock)
    first = [an_order(n) for n in range(ORDER_PAGE)]
    second = [an_order(ORDER_PAGE + 1)]
    broker, script = adapter(
        made,
        clock,
        Reply(200, body(first)),
        Reply(200, body(second)),
        Reply(200, body({"timestamp": "2026-12-03T15:40:00-05:00", "is_open": True})),
    )
    found = broker.open_orders()
    assert found.whole and len(found.received) == 2
    assert made.count() == 2
    with suppress(BrokerUnavailable):
        broker.clock()
    assert len(script.asked) == 3 and made.count() == 3


def test_7_the_simulated_broker_takes_one_token_a_call_its_clock_included(case: Case) -> None:
    worker = shadow(case)
    assert worker.budget is not None
    made = worker._brokers(DECIDED[0])  # type: ignore[operator]
    made.open_orders()
    made.positions()
    made.clock()
    assert worker.budget.count() == 3


# 8. A wait counts inside the call's deadline, and a request too late is never sent.


def test_8_1_a_later_page_whose_token_comes_too_late_ends_the_read_not_whole() -> None:
    clock = Clock(AT)
    # 5 a minute is a token every 12 seconds: the first page has 20, the second 8.
    made = budget(clock, Share(5, 0))
    first = [an_order(n) for n in range(ORDER_PAGE)]
    broker, script = adapter(made, clock, Reply(200, body(first)), Reply(200, body([])))
    found = broker.open_orders()
    assert not found.whole and len(found.received) == 1 and len(script.asked) == 1
    assert len(found.orders) == ORDER_PAGE
    assert clock.waits == [12.0]
    assert "open_orders" in str(held_back())


def test_8_2_a_first_page_whose_token_never_comes_fails_the_read_with_nothing_sent() -> None:
    clock = Clock(AT)
    made = budget(clock, Share(1, 0))
    broker, script = adapter(made, clock, Reply(200, body([])))
    with pytest.raises(BrokerUnavailable) as failed:
        broker.open_orders()
    # The halt that quotes it says the budget held it back, not that the broker failed.
    assert str(failed.value) == (
        "the request budget held back the broker's open_orders, so nothing was sent"
    )
    assert failed.value.error == "HeldBack" and failed.value.__context__ is None
    assert script.asked == [] and clock.waits == [] and made.count() == 0


# 6 a minute is a token every 10 seconds: a read's wait fits its 20, and a submit or a cancel,
# which keeps 15 after its wait, does not.
TEN_SECONDS = Share(6, 0)


def test_8_alpacas_submit_and_cancel_keep_15_seconds_and_its_reads_do_not() -> None:
    clock = Clock(AT)
    broker, script = adapter(budget(clock, TEN_SECONDS), clock, Reply(200, body([])))
    assert broker.submit(intent()).outcome is Outcome.NOT_SENT
    assert broker.cancel(uuid(7)).outcome is Outcome.NOT_SENT
    assert script.asked == [] and clock.waits == []
    found = broker.open_orders()
    assert found.whole and len(script.asked) == 1 and clock.waits == [10.0]


def test_8_the_simulated_brokers_submit_and_cancel_keep_15_seconds_and_its_reads_do_not(
    case: Case,
) -> None:
    worker = shadow(case)
    # The breaker wraps the broker the builder makes, and the budget is the broker's own.
    broker = worker._brokers(DECIDED[0])._inner  # type: ignore[operator]
    assert isinstance(broker, simulated.SimulatedBroker)
    clock = Clock(AT)
    broker._budget = budget(clock, TEN_SECONDS)
    submitted = broker.submit(intent())
    assert submitted.outcome is Outcome.NOT_SENT and held_back() is not None
    assert broker.cancel("sim-o-1").outcome is Outcome.NOT_SENT
    assert clock.waits == []
    broker.open_orders()
    assert clock.waits == [10.0] and held_back() is None


def test_8_3_a_submit_whose_token_never_comes_is_not_sent_and_says_the_budget_held_it() -> None:
    clock = Clock(AT)
    broker, script = adapter(budget(clock, Share(1, 0)), clock, Reply(200, b"{}"))
    ack = broker.submit(intent())
    assert ack.outcome is Outcome.NOT_SENT and script.asked == []
    # Nothing is known about Alpaca, so its breaker hears of no failure.
    assert broker.failure() is None
    assert held_back() is not None and "send_order" in held_back()


def test_8_3_a_submit_the_budget_held_back_is_journaled_abandoned_with_that_reason() -> None:
    world = World()
    not_sent = says(Outcome.NOT_SENT, None, b"")
    held = budget(Clock(AT), Share(1, 0))

    def answer(order: object, number: int) -> object:
        with suppress(HeldBack):
            held.take("send_order", 20.0, moves=True)
        return not_sent(order, number)

    world.broker.answer = answer  # type: ignore[assignment]
    with pytest.raises(Exception, match=f"could not be sent to the broker: {HELD_BACK}"):
        world.send()
    assert last(world) == AbandonedEntry(last(world).client_order_id, HELD_BACK)


def _budgeted(world: World, share: Share) -> Budget:
    """`world`'s broker with its clock read and its submit each taking a token of a budget.

    Each takes its token as an adapter does, and a submit held back answers
    `not_sent`, as Alpaca's and the simulated broker's do.
    """
    made = budget(world.clock, share)
    read = world.broker.clock

    def clock() -> object:
        made.take("clock", 20.0, moves=False)
        return read()

    def answer(order: object, number: int) -> object:
        try:
            made.take("send_order", 20.0, moves=True)
        except HeldBack:
            return says(Outcome.NOT_SENT, None, b"")(order, number)
        return accepted(order, number, world.clock.now())

    world.broker.clock = clock  # type: ignore[method-assign]
    world.broker.answer = answer  # type: ignore[assignment]
    return made


def _new_orders_requests() -> int:
    """The requests one new order makes of its broker, counted by a budget."""
    world = World()
    made = _budgeted(world, Share(60, 0))
    assert world.send() is OrderState.ACKNOWLEDGED
    return made.count()


def test_7_a_new_order_reads_the_brokers_clock_and_submits_so_takes_two_tokens() -> None:
    assert _new_orders_requests() == 2


# The account check's read of the settings, on Alpaca and on the simulated broker.
SETTINGS_REQUESTS = (2, 1)


def test_7_the_account_checks_settings_read_takes_two_tokens_on_alpaca_and_one_on_shadow(
    case: Case,
) -> None:
    clock = Clock(AT)
    on_paper = budget(clock, Share(60, 0))
    made, _script = adapter(
        on_paper,
        clock,
        Reply(200, body(SETTINGS_PAGE)),
        Reply(200, body(CONFIGURATION)),
        Reply(200, body([])),
    )
    cash = made.account()
    before = on_paper.count()
    made.settings(cash)
    worker = shadow(case)
    broker = worker._brokers(DECIDED[0])._inner  # type: ignore[operator]
    assert isinstance(broker, simulated.SimulatedBroker)
    on_shadow = budget(Clock(AT), Share(60, 0))
    broker._budget = on_shadow
    broker.settings(cash)
    assert (on_paper.count() - before, on_shadow.count()) == SETTINGS_REQUESTS
    # A token the budget does not give holds the read back, as on every other call.
    broker._budget = budget(Clock(AT), Share(1, 0))
    with pytest.raises(BrokerUnavailable) as failed:
        broker.settings(cash)
    assert failed.value.error == "HeldBack"


def test_7_a_settings_read_the_budget_holds_back_sends_nothing_and_a_429_on_it_pages() -> None:
    clock = Clock(AT)
    made, script = adapter(budget(clock, Share(60, 0)), clock, Reply(200, body(SETTINGS_PAGE)))
    cash = made.account()
    made._budget = budget(clock, Share(1, 0))
    with pytest.raises(BrokerUnavailable) as failed:
        made.settings(cash)
    assert failed.value.error == "HeldBack" and len(script.asked) == 1
    for answers in ((Reply(429, b""),), (Reply(200, body(CONFIGURATION)), Reply(429, b""))):
        alarms = Alarms()
        made, script = adapter(
            budget(clock, Share(60, 0), alarms), clock, Reply(200, body(SETTINGS_PAGE)), *answers
        )
        with pytest.raises(BrokerUnavailable) as failed:
            made.settings(made.account())
        assert failed.value.error == "RateLimited"
        (alarm,) = alarms.alarms
        assert alarm.cause == f"{RATE_LIMITED.cause}:{PROCESS}" and "settings" in alarm.reason


def test_8_3_a_submit_whose_token_would_come_after_its_last_moment_is_held_back() -> None:
    """A wait for the submit's token never carries an order past the moment its checks read."""
    world = World()
    world.clock.moves = True
    world.clock.at = world.clock.at.replace(hour=20, minute=59, second=53)
    made = _budgeted(world, Share(20, 0))
    # The bucket starts, and its tokens go, so the clock read and the submit each wait.
    made.take("drained", 20.0, moves=False)
    with pytest.raises(Halt, match=f"could not be sent to the broker: {HELD_BACK}"):
        world.send()
    assert world.state() is OrderState.ABANDONED
    assert last(world) == AbandonedEntry(last(world).client_order_id, HELD_BACK)
    said = held_back()
    assert said is not None and "the order's last moment" in said
    # Its token would have come after the cutoff, 21:00 on this day.
    assert world.clock.now() < world.clock.now().replace(hour=21, minute=0, second=0)


@pytest.mark.parametrize(
    ("started", "token", "sent"),
    [(50, "20:59:59", True), (51, "21:00:00", True), (52, "21:00:01", False)],
)
def test_8_3_a_submit_is_sent_where_its_token_comes_by_its_last_moment(
    started: int, token: str, sent: bool
) -> None:
    """The edge of the cap: a token at the order's last moment is in time, and one after is not.

    The bucket starts drained at 20:59 and `started` seconds, so the drain,
    the clock read and the submit each wait 3 seconds, and the submit's token
    comes at `token`. The cutoff, 21:00, is the order's last moment.
    """
    world = World()
    world.clock.moves = True
    world.clock.at = world.clock.at.replace(hour=20, minute=59, second=started)
    made = _budgeted(world, Share(20, 0))
    made.take("drained", 20.0, moves=False)
    if sent:
        assert world.send() is OrderState.ACKNOWLEDGED
        assert world.clock.now().time().isoformat() == token
        assert world.clock.waits == [3.0, 3.0, 3.0]
    else:
        with pytest.raises(Halt, match=f"could not be sent to the broker: {HELD_BACK}"):
            world.send()
        assert world.clock.waits == [3.0, 3.0]
    # The cap ends with the submit, so nothing after it on this thread is held to it.
    assert budget_module._local.not_after is None


def test_a_clock_read_times_from_its_own_threads_request_on_a_shared_adapter() -> None:
    """Another thread's request while the read waits for its answer moves none of its times."""
    clock = Clock(AT)
    clock.moves = True
    times: dict[str, object] = {}

    def answered(_: object) -> Reply:
        # The clock's request has left. Another thread's read leaves 5 seconds later.
        times["left"] = clock.now()
        clock.wait(5.0)
        other = threading.Thread(target=positions)
        other.start()
        other.join()
        return Reply(200, body({"timestamp": clock.now().isoformat(), "is_open": True}))

    def positions() -> None:
        with suppress(BrokerUnavailable):
            made.positions()

    made, script = adapter(budget(clock, Share(60, 0)), clock, answered, Reply(200, b"[]"))
    read = made.clock()
    assert len(script.asked) == 2
    assert read.asked_at == times["left"]
    assert read.round_trip_us == 5_000_000


def test_a_read_inside_a_past_last_moment_waits_for_its_token_as_ever() -> None:
    """The cap reaches only a request that moves the account."""
    clock = Clock(AT)
    made = budget(clock, Share(20, 0))
    made.take("drained", 20.0, moves=False)
    with not_after(AT - timedelta(seconds=30)):
        made.take("positions", 20.0, moves=False)
    assert held_back() is None and clock.waits == [3.0, 3.0]


def test_a_clock_read_times_its_round_trip_from_after_its_wait_for_a_token() -> None:
    """A wait for a token widens no window and moves no offset of Alpaca's clock read."""
    clock = Clock(AT)
    clock.moves = True
    made = budget(clock, Share(15, 0))
    # A broker whose time agrees with the platform's once the 4-second wait is over.
    said = (AT + timedelta(seconds=4)).isoformat()
    broker, _ = adapter(made, clock, Reply(200, body({"timestamp": said, "is_open": True})))
    read = broker.clock()
    assert clock.waits == [4.0]
    assert read.asked_at == AT + timedelta(seconds=4)
    assert (read.round_trip_us, read.offset_us) == (0, 0)


def test_8_3_a_clock_read_the_budget_held_back_abandons_its_order_naming_the_budget() -> None:
    """Each new order reads the broker's clock first, and that read draws on the budget too."""
    world = World()

    def held() -> object:
        raise BrokerUnavailable("clock", HeldBack)

    world.broker.reads["clock"] = held
    with pytest.raises(Halt) as halted:
        world.send()
    budget_said = "the request budget held back the broker's clock, so nothing was sent"
    assert budget_said in halted.value.reason
    assert world.submits == 0
    (abandoned,) = [e for e in world.entries() if isinstance(e, AbandonedEntry)]
    assert budget_said in abandoned.reason


def test_8_3_a_submit_not_sent_for_another_reason_keeps_the_adapters_words() -> None:
    """What an earlier call held back does not reach the next one's entry."""
    held = budget(Clock(AT), Share(1, 0))
    with suppress(HeldBack):
        held.take("send_order", 20.0, moves=True)
    assert held_back() is not None
    world = World()
    world.broker.answer = says(Outcome.NOT_SENT, None, b"")
    with pytest.raises(Exception, match="could not be sent to the broker"):
        world.send()
    assert last(world).reason == "the adapter says nothing was sent"  # type: ignore[union-attr]


def test_8_4_a_cancel_whose_token_never_comes_is_not_sent_and_its_order_is_looked_up() -> None:
    clock = Clock(AT)
    broker, script = adapter(budget(clock, Share(1, 0)), clock, Reply(204, b""))
    with reserved():
        ack = broker.cancel(uuid(7))
    assert ack.outcome is Outcome.NOT_SENT and script.asked == []
    judged = cancel_entry(FIRST, ORDER, 9, ack, None, CANCELLED_AT)
    assert type(judged.record) is CancelAnswerEntry and judged.lost and judged.halt is None
    assert HELD_BACK in judged.record.reason
    # Without the budget's word, the same answer reads as the adapter's.
    forget()
    plain = cancel_entry(FIRST, ORDER, 9, ack, None, CANCELLED_AT)
    assert HELD_BACK not in plain.record.reason and plain.lost


def test_8_4_a_cancel_by_the_brokers_id_the_budget_held_back_says_so() -> None:
    """The kill switch cancels a row the journal does not hold by the broker's id."""
    clock = Clock(AT)
    broker, script = adapter(budget(clock, Share(1, 0)), clock, Reply(204, b""))
    with reserved():
        ack = broker.cancel(uuid(7))
    assert ack.outcome is Outcome.NOT_SENT and script.asked == []
    record, said, lost = row_answer(uuid(7), 9, ack, None, CANCELLED_AT)
    assert (record.outcome, lost) == ("open", True)
    assert HELD_BACK in record.reason and HELD_BACK in said
    forget()
    plain, _, _ = row_answer(uuid(7), 9, ack, None, CANCELLED_AT)
    assert HELD_BACK not in plain.reason
    # A lookup's not-sent is never the budget's word on a cancel.
    with reserved():
        broker.cancel(uuid(7))
    looked, _, _ = row_answer(uuid(7), 9, ack, None, CANCELLED_AT, lookup=True)
    assert HELD_BACK not in looked.reason


def test_8_4_a_lookups_not_sent_is_never_read_as_the_budgets() -> None:
    clock = Clock(AT)
    broker, _ = adapter(budget(clock, Share(1, 0)), clock)
    ack = broker.cancel(uuid(7))
    judged = cancel_entry(FIRST, ORDER, 9, ack, None, CANCELLED_AT, lookup=True)
    assert HELD_BACK not in judged.record.reason


def test_8_a_request_that_moves_the_account_keeps_the_time_its_answer_had_before() -> None:
    clock = Clock(AT)
    made = budget(clock, Share(5, 0))
    # A read may wait 12 of its 20 seconds, as its answer needs no more.
    made.take("open_orders", 20.0, moves=False)
    assert clock.waits == [12.0]
    # A submit keeps its 15 seconds, so a wait of 12 is too long.
    with pytest.raises(HeldBack):
        made.take("send_order", 20.0, moves=True)
    assert REQUEST_TIME == CONNECT_TIMEOUT + READ_TIMEOUT == 15.0


def test_8_the_adapters_deadline_counts_the_wait() -> None:
    clock = Clock(AT)
    made = budget(clock, Share(6, 0))
    first = [an_order(n) for n in range(ORDER_PAGE)]
    broker, script = adapter(made, clock, Reply(200, body(first)), Reply(200, body([])))
    broker.open_orders()
    # A token every 10 seconds: the first request had 10 of its 20 left, the second none.
    assert script.left == [10.0]


# 9. A wait ends at no stop, and never outlasts the watchdog.


def test_9_the_wait_is_the_workers_plain_pause_and_sits_inside_the_deadline(case: Case) -> None:
    paused: list[float] = []
    worker = case.worker(Mode.SHADOW, pause=paused.append)
    assert worker.budget is not None and worker.budget._pause == paused.append
    assert CALL_DEADLINE == simulated.CALL_TIME == 20.0
    assert CALL_DEADLINE < units.STALE_AFTER


@pytest.mark.parametrize("share", [Share(1, 0), Share(5, 0), TWO, instance_share(3)])
@pytest.mark.parametrize("moves", [False, True])
def test_9_no_wait_outlasts_the_seconds_the_call_has_left(share: Share, moves: bool) -> None:
    clock = Clock(AT)
    made = budget(clock, share)
    for _ in range(40):
        with suppress(HeldBack):
            made.take("cancel", CALL_DEADLINE, moves=moves)
    room = REQUEST_TIME if moves else 0.0
    assert all(wait + room <= CALL_DEADLINE for wait in clock.waits)


# 10. The budget never holds back a cancel of the kill switch's pass, and each waits one refill.


@pytest.mark.parametrize("fault", [None, "lose_answer", "lose_request", "lose_confirmation"])
def test_10_a_real_pass_from_empty_buckets_holds_back_nothing_and_waits_one_refill_at_most(
    fault: str | None,
) -> None:
    from ithildinruntime.execution.brokers.faults import CancelFault
    from tests.test_kill_switch import faulted, passed, pull, resting, switch

    made = resting() if fault is None else faulted(CancelFault(fault))
    pull(made)
    clock = Clock(AT)
    shared = budget(clock, instance_share(3))
    held: list[str] = []
    asked: list[tuple[str, str]] = []
    take = shared.take

    def watched(name: str, left: float, *, moves: bool) -> None:
        asked.append((name, lane()))
        try:
            take(name, left, moves=moves)
        except HeldBack:
            held.append(name)
            raise

    shared.take = watched  # type: ignore[method-assign]

    def brokers(at: object) -> simulated.SimulatedBroker:
        broker = made.broker()
        broker._budget = shared
        return broker

    result = passed(switch(made, brokers=brokers))
    # The pass's cancels reach the budget on the reserve, and none is held back.
    assert ("cancel_order", RESERVE_LANE) in asked
    assert held == [] and shared.reserve is not None and shared.reserve.sent
    # The pass ends as it does with no budget: done where the broker's answers settle each
    # cancel, and halted, with a leg still pending its cancel, where they never do.
    if fault in (None, "lose_answer"):
        assert result is True
        assert list(made.states().values()) == ["Cancelled", "Cancelled"]
    else:
        assert isinstance(result, Halt) and "cancels are not done" in result.reason
    # Cancels go out one at a time and no read queues on the reserve, so a cancel waits at
    # most one token's refill, and a read on orders no longer than that.
    assert clock.waits and max(clock.waits) <= 60 / instance_share(3).reserve
    # At the table's figures the whole pass ends inside the 2 minutes a cancel may stay pending.
    assert clock.elapsed < CANCEL_LIMIT.total_seconds()


@pytest.mark.parametrize("landed", [False, True])
@pytest.mark.parametrize("held_back", [False, True])
def test_10_a_lost_cancel_whose_lookup_the_budget_holds_back_is_sent_no_more(
    monkeypatch, held_back: bool, landed: bool
) -> None:
    """The broker loses the first leg's first cancel, and the lookup after it may be held back.

    Answered, the lookup leads to the cancel sent again and the pass done. Held back, the
    cancel is sent no more, as for any failed lookup, which is the order path's rule today and
    the price the pass section quotes. Where the cancel reached the broker, a later read finds
    the order gone and its lookup settles it. Where it did not, the order stays pending until
    its deadline halts the run.
    """
    from ithildinruntime.core import Overdue
    from ithildinruntime.execution.brokers.faults import CancelFault
    from tests.test_kill_switch import faulted, passed, pull, switch

    lose = CancelFault.LOSE_ANSWER if landed else CancelFault.LOSE_REQUEST
    made = faulted(lose)
    pull(made)
    shared = budget(Clock(AT), instance_share(3))
    take = shared.take
    sent: list[str] = []

    def watched(name: str, left: float, *, moves: bool) -> None:
        if held_back and name == "lookup" and sent == ["cancel_order"]:
            sent.append("held")
            raise HeldBack("the orders bucket had no token")
        if name == "cancel_order":
            sent.append(name)
        take(name, left, moves=moves)

    shared.take = watched  # type: ignore[method-assign]
    fault = simulated.SimulatedBroker._cancel_fault
    lost: list[object] = []

    def once(self: simulated.SimulatedBroker, order: object, now: object) -> object:
        found = fault(self, order, now)  # type: ignore[arg-type]
        if found is lose:
            lost.append(found)
            return found if len(lost) == 1 else None
        return found

    monkeypatch.setattr(simulated.SimulatedBroker, "_cancel_fault", once)

    def brokers(at: object) -> simulated.SimulatedBroker:
        broker = made.broker()
        broker._budget = shared
        return broker

    stage = switch(made, brokers=brokers)
    if held_back and landed:
        # The other leg's cancel, then the read that no longer lists the first, whose lookup
        # settles it, with no cancel sent again.
        assert passed(stage) is True
        assert list(made.states().values()) == ["Cancelled", "Cancelled"]
        assert sent == ["cancel_order", "held", "cancel_order"]
    elif held_back:
        results = [passed(stage) for _ in range(3)]
        assert results == [False, False, False]
        assert sorted(made.states().values()) == ["CancelSent", "Cancelled"]
        # The leg's one cancel, then the other leg's, and none sent again after the lookup.
        assert sent == ["cancel_order", "held", "cancel_order"]
        (first,) = (n for n, state in made.states().items() if state == "CancelSent")
        deadline = made.view().orders[first].cancel_at + CANCEL_LIMIT
        # At the deadline itself the pass is still owed again, with no page.
        made.clock.at = deadline
        assert passed(stage) is False
        made.clock.at = deadline + timedelta(seconds=1)
        with pytest.raises(Overdue) as late:
            stage(lambda: None)
        ((name, _),) = late.value.late
        assert name == first
    else:
        results = [passed(stage) for _ in range(3)]
        assert results[0] is True
        assert list(made.states().values()) == ["Cancelled", "Cancelled"]
    text = BUILDING_BLOCKS.read_text()
    assert "A lookup that fails leaves the cancel pending and sends it no more" in text
    assert "a later read or lookup may settle the order, and otherwise the page" in text


def test_10_the_figures_the_doc_quotes_for_a_pass() -> None:
    """05-building-blocks.md's pass section quotes these, so each is held here."""
    assert 60 / instance_share(3).reserve == 3.75
    assert CALL_DEADLINE - REQUEST_TIME == 5
    text = BUILDING_BLOCKS.read_text()
    for quoted in (
        "The budget never holds back a cancel of the pass.",
        "3.75 seconds at three instances. A cancel may wait 5 seconds",
        "lookups made on the reserve from other threads while a cancel waits",
        "The pass is held to the two guarantees rather than to a count",
        "The two guarantees stand in place of a count of the pass's requests",
    ):
        assert quoted in text, quoted


# 11 and 13. The alarm at 75% of a bucket's share, under one cause for each bucket of the process.


def test_a_flood_through_the_workers_builder_pages_once_past_75_percent(case: Case) -> None:
    """Lookups alone flood the orders bucket, which never reaches 75% of both shares together."""
    worker = shadow(case)
    assert worker.budget is not None
    broker = worker._brokers(DECIDED[0])  # type: ignore[operator]
    for _ in range(90):
        broker.open_orders()
    near = [a for a in case.alarms.alarms if a.row == BUDGET_NEAR.row]
    assert len(near) == 1, [a.reason for a in near]
    (alarm,) = near
    # The account adds its own name, so the cause stays one for the process and the account.
    assert alarm.cause == f"{BUDGET_NEAR.cause}:{worker.budget.process}:orders:{WORKER_ACCOUNT}"
    assert "on its orders bucket" in alarm.reason
    assert "past 75% of that bucket's share of 30 a minute" in alarm.reason
    assert worker.budget.orders.threshold == NEAR_SHARE * TWO.orders and NEAR_SHARE == load.NEAR


@pytest.mark.parametrize("instances", [1, 2, 3])
@pytest.mark.parametrize("lane_name", [ORDERS_LANE, RESERVE_LANE])
def test_11_one_bucket_alone_pages_past_75_percent_of_its_share(
    instances: int, lane_name: str
) -> None:
    clock, alarms = Clock(AT), Alarms()
    share = instance_share(instances)
    made = budget(clock, share, alarms=alarms)
    bucket = made.orders if lane_name == ORDERS_LANE else made.reserve
    assert bucket is not None
    # Cancels wait on the reserve, and reads on orders, so each floods its bucket alone.
    for _ in range(2 * bucket.per_minute):
        if lane_name == RESERVE_LANE:
            with reserved():
                made.take("cancel_order", 60.0, moves=True)
        else:
            made.take("open_orders", 60.0, moves=False)
    assert len(alarms.alarms) == 1, [a.reason for a in alarms.alarms]
    assert f"on its {lane_name} bucket" in alarms.alarms[0].reason
    # One bucket never reaches 75% of both together, so a count of both could not page.
    assert bucket.per_minute + TOKENS <= NEAR_SHARE * share.total


def test_11_reads_on_the_reserve_page_on_the_reserve() -> None:
    clock, alarms = Clock(AT), Alarms()
    made = budget(clock, instance_share(3), alarms=alarms)
    assert made.reserve is not None
    # Reads take each token the reserve holds and draw on orders between, so in a minute the
    # reserve serves its 4 tokens and its refill, past 75% of its 16.
    with reserved():
        for _ in range(30):
            made.take("lookup", CALL_DEADLINE, moves=False)
    assert len(made.reserve.sent) > made.reserve.threshold == 12
    reasons = [alarm.reason for alarm in alarms.alarms]
    assert any("on its reserve bucket" in reason for reason in reasons), reasons


def test_11_both_buckets_page_under_causes_of_their_own() -> None:
    clock, alarms = Clock(AT), Alarms()
    made = budget(clock, instance_share(3), alarms=alarms)
    for _ in range(30):
        made.take("open_orders", CALL_DEADLINE, moves=False)
        with reserved():
            made.take("cancel_order", CALL_DEADLINE, moves=True)
    # The pager holds a cause, so the reserve's page is never held behind the orders bucket's.
    assert {alarm.cause for alarm in alarms.alarms} == {
        f"{BUDGET_NEAR.cause}:{PROCESS}:orders",
        f"{BUDGET_NEAR.cause}:{PROCESS}:reserve",
    }


def test_11_each_bucket_counts_only_its_own_requests_toward_its_page() -> None:
    clock, alarms = Clock(AT), Alarms()
    made = budget(clock, instance_share(3), alarms=alarms)
    assert made.reserve is not None
    # Below each bucket's 75% on its own, and past either together.
    reads, cancels = 14, 11
    assert reads < made.orders.threshold == 15 and cancels < made.reserve.threshold == 12
    for i in range(max(reads, cancels)):
        if i < cancels:
            with reserved():
                made.take("cancel_order", 60.0, moves=True)
        if i < reads:
            made.take("open_orders", 60.0, moves=False)
    assert made.count() == reads + cancels > made.orders.threshold
    assert alarms.alarms == []


@pytest.mark.parametrize(("sent", "pages"), [(9, 0), (10, 1)])
def test_11_the_suites_one_bucket_pages_past_9_of_its_12(sent: int, pages: int) -> None:
    clock, alarms = Clock(AT), Alarms()
    made = budget(clock, Share(SUITE, 0), alarms=alarms)
    assert made.orders.threshold == 9.0
    for _ in range(sent):
        made.take("open_orders", 60.0, moves=False)
    assert len(alarms.alarms) == pages


def test_11_a_process_pages_again_only_after_its_requests_fall_back() -> None:
    clock, alarms = Clock(AT), Alarms()
    made = budget(clock, alarms=alarms)

    def flood(count: int) -> None:
        for _ in range(count):
            made.take("open_orders", 60.0, moves=False)

    flood(60)
    assert len(alarms.alarms) == 1
    clock.wait(61.0)
    assert made.count() == 0
    flood(60)
    assert len(alarms.alarms) == 2
    assert {a.cause for a in alarms.alarms} == {f"{BUDGET_NEAR.cause}:{PROCESS}:orders"}


def test_2_the_contract_suite_run_holds_one_bucket_of_its_own_share(monkeypatch) -> None:
    """`runtime.suite._built` hands its one budget to both of the run's brokers."""
    from types import SimpleNamespace

    from ithildinruntime.runtime import entry, execution_worker, settings, suite

    worker = SimpleNamespace(
        mode=Mode.PAPER,
        store=None,
        storage=None,
        account="paper-account",
        stress_moves=None,
        alerts=None,
        pause=None,
        run="run",
        deployment="deployment",
        table=SimpleNamespace(strategies=()),
    )
    parts = SimpleNamespace(
        unloaded=None, worker=worker, clock=Clock(AT), key=lambda: "key", measured=False
    )
    parts.servers = "servers"
    handed: list[object] = []

    def brokers(account, clock, key, alarm, *page, budget=None):
        handed.append(budget)
        return lambda at: None

    monkeypatch.setattr(settings, "read_settings", lambda: None)
    monkeypatch.setattr(entry, "parts_for", lambda *args: parts)
    monkeypatch.setattr(execution_worker, "paper_brokers", brokers)
    monkeypatch.setattr(suite, "Account", lambda **kw: SimpleNamespace(**kw))
    monkeypatch.setattr(suite, "Gate", lambda records: None)
    monkeypatch.setattr(suite, "read_records", lambda moves: None)
    monkeypatch.setattr(suite, "Suite", lambda **kw: SimpleNamespace(**kw))
    built, servers = suite._built(None)
    built.paged(1)
    assert servers == "servers" and len(handed) == 2
    made = handed[0]
    assert isinstance(made, Budget) and handed[1] is made
    assert made.share == Share(SUITE, 0) and made.reserve is None
    assert made.process == "the contract-suite run"


# 12. No backtest or replay carries the budget.


def test_12_a_replays_worker_carries_no_budget(case: Case) -> None:
    stored = StoredBrokers(StoredAnswers(WORKER_ACCOUNT, (), ()), DECIDED_CLOCK())
    assert case.worker(Mode.SHADOW, brokers=stored).budget is None
    assert case.worker(Mode.BACKTEST).budget is None


def DECIDED_CLOCK():  # noqa: N802
    from ithildinruntime.adapters import HistoryClock

    return HistoryClock(readings=None)


# How the budget and the breakers sit together.


ONE = Share(1, 0)


def _counted(*answers: object, share: Share = ONE):
    clock = Clock(AT)
    broker, script = adapter(budget(clock, share), clock, *answers)
    one = Breaker("broker", clock, lambda b: None)  # type: ignore[arg-type]
    return breaker_module._CountedBroker(broker, one), one, script


def test_a_call_the_budget_held_back_neither_counts_nor_clears_the_broker_breaker() -> None:
    counted, one, script = _counted()
    for n in range(FAILURES - 1):
        one.record(f"made up {n}")
    before = one.failures()
    with pytest.raises(BrokerUnavailable, match="the request budget held back"):
        counted.open_orders()
    assert counted.submit(intent()).outcome is Outcome.NOT_SENT
    with reserved():
        assert counted.cancel(uuid(7)).outcome is Outcome.NOT_SENT
    assert one.failures() == before and not one.open and script.asked == []


def test_a_flood_the_budget_absorbs_opens_no_breaker() -> None:
    counted, one, _ = _counted()
    for _ in range(3 * FAILURES):
        with suppress(BrokerUnavailable):
            counted.open_orders()
        counted.submit(intent())
    assert not one.open and one.failures() == ""


def test_an_answer_after_a_held_back_call_still_counts() -> None:
    counted, one, _ = _counted(Reply(500, b""), share=Share(60, 0))
    with pytest.raises(BrokerUnavailable):
        counted.account()
    assert one.failures() != ""


def test_a_refusal_of_new_work_takes_no_token(case: Case) -> None:
    from ithildinruntime.runtime.execution_worker import RECOVER_STAGE
    from ithildinruntime.runtime.loop import Item
    from tests.test_execution_worker import _Quiet

    case.opened()
    worker = case.worker(Mode.SHADOW)
    assert worker.breakers is not None and worker.budget is not None
    case.data(0, case.silent)
    for n in range(FAILURES):
        worker.breakers.broker.record(f"made-up failure {n}")
    result = worker.recover(Item(DECIDED[0], RECOVER_STAGE), _Quiet())
    assert result.halt is not None and "the broker breaker is open" in result.halt.reason
    assert worker.budget.count() == 0


def test_the_adapters_and_the_simulators_take_through_the_same_budget() -> None:
    assert alpaca.Budget is simulated.Budget is Budget
