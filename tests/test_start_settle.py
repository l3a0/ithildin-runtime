"""#470: execution's start looks up what an earlier session left, before the supervisor halts.

Each case plants a journal in memory whose earlier session, 2026-10-01, left
orders unsettled, and runs paper's execution worker for 2026-10-02 over it
through `ExecutionWorker.run` and a real `ReceiveLoop`, or calls its start
alone where only the order path's journal is read. Alpaca's adapter is replaced
by `Scripted`, a broker that answers lookups as a case says and whose submit
and cancel record the call and raise. The last case runs the supervisor and the
start over one store. Every id, price and quantity is made up.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.adapters import PipeQueue
from ithildinruntime.adapters.pipe import send
from ithildinruntime.core import (
    PLAN_FORMAT,
    START_STAGE,
    SUITE,
    Ack,
    BeforeClose,
    Broker,
    BrokerOrder,
    BrokerState,
    ClockRead,
    EventKind,
    FoundOrder,
    Halt,
    Mode,
    OrderIntent,
    OrdersRead,
    OrderType,
    Outcome,
    Plan,
    PlanDecision,
    ReceivedPage,
    Retry,
    Storage,
    TimeInForce,
    day_start,
    event_body,
    kill_switch_key,
    load_sessions,
    order_id,
    sha256_of,
    to_utc,
    utc_time_part,
)
from ithildinruntime.execution.alarms import GIVEN_UP, START_FAULT
from ithildinruntime.execution.order_path import OrderPath
from ithildinruntime.journal import (
    Journal,
    ReadEntry,
    RowCancelEntry,
    SuiteEntry,
    SwitchDoneEntry,
    record_of,
)
from ithildinruntime.runtime import execution_worker
from ithildinruntime.runtime.deployment import Deployment
from ithildinruntime.runtime.execution_worker import ExecutionWorker
from ithildinruntime.runtime.loop import ReceiveLoop
from tests.support.journals import (
    ACCOUNT,
    AT,
    CHAN,
    GLD,
    USO,
    add,
    decision,
    opening,
    placed,
    planned,
    read,
    route,
)
from tests.support.order_world import Wired
from tests.support.queues import Alarms, SystemTimer
from tests.support.tables import deployment_table
from tests.test_risk import MOVES

SESSIONS = load_sessions()
DEPLOYMENT, RELEASE = "paper", "sha256:release"
YESTERDAY, TODAY = date(2026, 10, 1), date(2026, 10, 2)
RUN = TODAY.isoformat()
DECIDED = to_utc(TODAY, BeforeClose(20), SESSIONS)
OPEN = SESSIONS.session(TODAY).open
# The start's clock, a minute after today's open.
NOW = OPEN + timedelta(minutes=1)
TABLE = deployment_table(Deployment(DEPLOYMENT, ACCOUNT, {CHAN: (BeforeClose(20),)}))
KEY = json.dumps({"key_id": "k", "secret_key": "s"})

# Yesterday's pair, a cancel by the broker's id, a contract-suite run's order, and today's order.
IN_DOUBT, SENDING = planned(1, 3), planned(2, -5, USO)
CANCELLED, LISTED = planned(3, 4), planned(4, -2, USO)
SUITE_ORDER = OrderIntent(
    order_id(SUITE, AT + timedelta(seconds=4), 1),
    SUITE,
    GLD,
    Decimal(1),
    OrderType.MARKET_ON_CLOSE,
    TimeInForce.CLS,
)
TODAYS = planned(1, 6, at=DECIDED)
TODAYS_SUITE = OrderIntent(
    order_id(SUITE, DECIDED + timedelta(seconds=4), 1),
    SUITE,
    GLD,
    Decimal(1),
    OrderType.MARKET_ON_CLOSE,
    TimeInForce.CLS,
)
# Two orders of a decision the day before yesterday that the start must leave as they are: one
# the gate approved and nobody sent, and one the broker took. The start looks neither up.
OLDER_AT = AT - timedelta(days=1)
KEPT_APPROVED, KEPT_ACKED = planned(1, 2, at=OLDER_AT), planned(2, -1, USO, at=OLDER_AT)
# Contract-suite runs started at the run's day's start and a second before it, since an order id
# names whole seconds: the first is the run's own, and only the second is an earlier session's.
DAY_STARTS = day_start(TODAY, SESSIONS)
EDGE = OrderIntent(
    order_id(SUITE, DAY_STARTS, 1),
    SUITE,
    GLD,
    Decimal(1),
    OrderType.MARKET_ON_CLOSE,
    TimeInForce.CLS,
)
JUST_BEFORE = OrderIntent(
    order_id(SUITE, DAY_STARTS - timedelta(seconds=1), 1),
    SUITE,
    GLD,
    Decimal(1),
    OrderType.MARKET_ON_CLOSE,
    TimeInForce.CLS,
)
BROKER = {
    IN_DOUBT.client_order_id: "b-1",
    SENDING.client_order_id: "b-2",
    CANCELLED.client_order_id: "b-3",
    LISTED.client_order_id: "b-4",
    SUITE_ORDER.client_order_id: "b-5",
    TODAYS.client_order_id: "b-6",
    TODAYS_SUITE.client_order_id: "b-7",
    KEPT_APPROVED.client_order_id: "b-10",
    KEPT_ACKED.client_order_id: "b-11",
    EDGE.client_order_id: "b-12",
    JUST_BEFORE.client_order_id: "b-13",
}
ROW = "x9"
# A row the kill switch cancelled by its id on today's decision, which the start leaves alone.
TODAYS_ROW = "x10"
# The one order of a decision whose only order is a cancel pending, under the broker's b-3.
ONE = planned(1, 4)


def copy(intent: OrderIntent, state: BrokerState) -> BrokerOrder:
    """The broker's copy of `intent`, under its broker id, in `state`."""
    return BrokerOrder(
        broker_order_id=BROKER[intent.client_order_id],
        client_order_id=intent.client_order_id,
        instrument=intent.instrument,
        qty=intent.qty,
        filled=intent.qty - intent.qty,
        type=intent.type,
        time_in_force=intent.time_in_force,
        state=state,
        submitted_at=AT,
    )


def row_copy(state: BrokerState) -> BrokerOrder:
    """The broker's copy of the row the kill switch cancelled by its id, which no order names."""
    return BrokerOrder(ROW, None, GLD, Decimal(2), Decimal(0), None, None, state, AT)


@dataclass(eq=False)
class Scripted:
    """A broker that answers lookups from `copies`, by the broker's id, and sends nothing.

    `fail` names broker ids whose lookup raises, and `missing` client order ids
    a list read to find them does not hold. `hold`, where set, runs before each
    lookup on the start's own thread, so a case can stall it.
    """

    copies: dict[str, BrokerOrder]
    fail: set[str] = field(default_factory=set)
    missing: set[str] = field(default_factory=set)
    calls: list[str] = field(default_factory=list)
    hold: Callable[[], None] = lambda: None
    alias: str = ACCOUNT

    def _held(self) -> None:
        if threading.current_thread().name == "execution-start":
            self.hold()

    def find_order(self, intent: OrderIntent, since: datetime, mapped: object) -> FoundOrder:
        self.calls.append(f"find_order {intent.client_order_id}")
        self._held()
        if intent.client_order_id in self.missing:
            return FoundOrder(Outcome.NOT_FOUND, (), True, b"[]")
        broker = BROKER[intent.client_order_id]
        row = replace(self.copies[broker], state=BrokerState.WORKING)
        return FoundOrder(Outcome.ACCEPTED, (row,), True, b"[{}]")

    def lookup(self, broker_order_id: str) -> Ack:
        self.calls.append(f"lookup {broker_order_id}")
        self._held()
        if broker_order_id in self.fail:
            raise TimeoutError("no answer")
        found = self.copies[broker_order_id]
        return Ack(Outcome.ACCEPTED, broker_order_id, found, b'{"id": "x"}', NOW)

    def open_orders(self) -> OrdersRead:
        self.calls.append("open_orders")
        return OrdersRead((), (ReceivedPage(b"[]", NOW),), True)

    def submit(self, intent: OrderIntent) -> Ack:
        self.calls.append(f"submit {intent.client_order_id}")
        raise RuntimeError("the start sends no order")

    def cancel(self, broker_order_id: str) -> Ack:
        self.calls.append(f"cancel {broker_order_id}")
        raise RuntimeError("the start sends no cancel")

    def clock(self) -> ClockRead:
        return ClockRead.measured(NOW, NOW, 0, (ReceivedPage(b"{}", NOW),))

    def sent(self) -> list[str]:
        return [c for c in self.calls if c.startswith(("submit", "cancel"))]


class Fixed:
    """The worker's clock, which reads `at` and never waits."""

    def __init__(self, at: datetime = NOW) -> None:
        self.at = at

    def now(self) -> datetime:
        return self.at

    def monotonic(self) -> float:
        return time.monotonic()

    def reading(self) -> object:
        raise AssertionError("the start judges no clock")

    def wait_until(self, at: datetime, report: object) -> None:
        raise AssertionError("the start waits for no decision")


def settled_copies() -> dict[str, BrokerOrder]:
    """Each order's copy as a lookup that settles it answers: taken, or cancelled."""
    return {
        "b-1": copy(IN_DOUBT, BrokerState.FILLED),
        "b-2": copy(SENDING, BrokerState.FILLED),
        "b-3": copy(CANCELLED, BrokerState.CANCELLED),
        "b-4": copy(LISTED, BrokerState.CANCELLED),
        "b-5": copy(SUITE_ORDER, BrokerState.CANCELLED),
        "b-6": copy(TODAYS, BrokerState.FILLED),
        "b-7": copy(TODAYS_SUITE, BrokerState.CANCELLED),
        ROW: row_copy(BrokerState.CANCELLED),
        "b-11": copy(KEPT_ACKED, BrokerState.WORKING),
        "b-12": copy(EDGE, BrokerState.CANCELLED),
        "b-13": copy(JUST_BEFORE, BrokerState.CANCELLED),
    }


class World:
    """A journal in memory that yesterday's session left unsettled, and a paper worker over it."""

    # `serving` makes both. It sets the event once the start's thread has begun and then ended, and
    # the list holds each error the start's thread or the loop's raised.
    start_ended: threading.Event
    errors: list[BaseException]

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.store = Wired()
        self.journal = Journal(self.store, ACCOUNT, "0" * 32)
        self.alarms = Alarms()
        self.broker = Scripted(settled_copies())
        self._monkeypatch = monkeypatch
        # The last entry a case planted, after which each entry is the code's own.
        self.planted = 0
        monkeypatch.setattr(execution_worker, "AlpacaBroker", lambda *a, **k: self.broker)

    def left(self, *, today: bool = False, older: bool = False) -> None:
        """Yesterday's decision with an order in doubt, one sending and two cancels pending,
        a suite run's cancel pending, and a cancel by the broker's id. With `today`, today's
        decision has an order mid-send on another instance, and today's suite run a cancel.
        With `older`, a decision before yesterday's has one order approved and never sent and
        one the broker acknowledged."""
        add(self.journal, opening())
        if older:
            got = add(self.journal, read(OLDER_AT))
            before = add(self.journal, decision(KEPT_APPROVED, KEPT_ACKED, at=OLDER_AT, read=got))
            self.route("Approved", KEPT_APPROVED, before)
            self.route("Acknowledged", KEPT_ACKED, before)
        got = add(self.journal, read())
        decided = add(self.journal, decision(IN_DOUBT, SENDING, CANCELLED, LISTED, read=got))
        self.route("InDoubt", IN_DOUBT, decided)
        self.route("Sending", SENDING, decided)
        self.route("CancelSent", CANCELLED, decided)
        self.route("CancelSent", LISTED, decided)
        self.suite(SUITE_ORDER, YESTERDAY, AT + timedelta(seconds=4), decided)
        listed = add(self.journal, read())
        add(self.journal, RowCancelEntry(ROW, None, listed, 1, listed))
        if today:
            ours = add(self.journal, decision(TODAYS, at=DECIDED))
            self.route("Sending", TODAYS, ours)
            self.suite(TODAYS_SUITE, TODAY, DECIDED + timedelta(seconds=4), ours)
            listed = add(self.journal, read(DECIDED))
            add(self.journal, RowCancelEntry(TODAYS_ROW, None, listed, 1, listed))
        self.planted = self.journal.head().seq

    def one_cancel(self) -> None:
        """Yesterday's decision whose one order, `ONE`, has a cancel pending."""
        add(self.journal, opening())
        add(self.journal, read())
        decided = add(self.journal, decision(ONE))
        for record in route("CancelSent", ONE, decided=decided, broker="b-3"):
            add(self.journal, placed(self.journal, record))
        self.broker.copies["b-3"] = replace(
            copy(CANCELLED, BrokerState.CANCELLED), client_order_id=ONE.client_order_id
        )
        self.planted = self.journal.head().seq

    def pull(self) -> None:
        """Pull the account's kill switch, and announce it to the loop as the folder does."""
        key = kill_switch_key(ACCOUNT)
        self.store.create(key, b"{}", sha256_of(b"{}"))
        body = event_body("folder", key, EventKind.CREATED, "tag", "1")
        assert send(self.root / "queues", "execution", body)

    def route(self, state: str, order: OrderIntent, decided: int) -> None:
        broker = BROKER[order.client_order_id]
        for record in route(state, order, decided=decided, broker=broker):
            add(self.journal, placed(self.journal, record))

    def suite(self, order: OrderIntent, day: date, started: datetime, decided: int) -> None:
        run = SuiteEntry(DEPLOYMENT, day.isoformat(), started, decided, (order,), CHAN)
        seq = add(self.journal, run)
        self.route("CancelSent", order, seq)

    def storage(self) -> Storage:
        return Storage(
            self.store,
            timer=SystemTimer(),
            pause=lambda s: None,
            retry=Retry(timedelta(seconds=0.5), 0.01, 0.05),
            alerts=self.alarms,
            owner_step="the broker's site",
        )

    def worker(
        self,
        storage: Storage | None = None,
        *,
        clock: Fixed | None = None,
        decisions: tuple[datetime, ...] = (DECIDED,),
    ) -> ExecutionWorker:
        return ExecutionWorker(
            mode=Mode.PAPER,
            store=self.store,
            storage=storage or self.storage(),
            account=ACCOUNT,
            clock=clock or Fixed(),
            alerts=self.alarms,
            retry=Retry(timedelta(seconds=0.5), 0.01, 0.05),
            pause=lambda s: None,
            deployment=DEPLOYMENT,
            run=RUN,
            release=RELEASE,
            table=TABLE,
            stress_moves=MOVES,
            measured=False,
            wait=lambda: None,
            decisions=decisions,
            key=lambda: KEY,
        )

    def states(self) -> dict[str, str]:
        return {name: str(o.state) for name, o in self.journal.view().orders.items()}

    def entries(self) -> list[tuple[int, object]]:
        return [(e.seq, record_of(e)) for e in self.journal.read()]

    def starts(self) -> list[tuple[int, ReadEntry]]:
        """Each `read` entry the start journaled, by its number."""
        return [
            (seq, entry)
            for seq, entry in self.entries()
            if isinstance(entry, ReadEntry) and entry.stage == START_STAGE
        ]

    def kinds(self, name: str) -> list[str]:
        return [e.kind for e in self.journal.view().orders[name].entries]

    def faults(self) -> list[str]:
        return [a.reason for a in self.alarms.alarms if a.cause.startswith(START_FAULT.cause)]

    @contextmanager
    def serving(
        self, worker: ExecutionWorker, beat: Callable[[], None] = lambda: None
    ) -> Iterator[ReceiveLoop]:
        """Run `worker` through its loop on a thread of its own, and stop it on leaving.

        The worker may make the start's thread only after this yields, so a case that needs the
        whole start done waits for `start_ended`. A check that no such thread is alive would also
        pass before the thread has begun. An error either thread raises before this ends fails the
        case, and a case that lets the start go on longer checks `errors` itself.
        """
        ended = self.start_ended = threading.Event()
        errors = self.errors = []
        body = worker._start

        def start(loop: ReceiveLoop, ending: threading.Event) -> None:
            try:
                body(loop, ending)
            except BaseException as error:
                errors.append(error)
            finally:
                ended.set()

        worker._start = start  # type: ignore[method-assign]
        queue = PipeQueue(self.root / "queues", "execution", wait_seconds=0.1)
        plan = Plan(
            PLAN_FORMAT, DEPLOYMENT, RUN, Mode.PAPER, RELEASE, (PlanDecision(DECIDED, (CHAN,)),), ()
        )
        loop = ReceiveLoop(
            worker="execution-1",
            component="execution",
            table=TABLE,
            plan=plan,
            queue=queue,
            storage=worker.storage,
            bucket="folder",
            handlers=worker.handlers,  # type: ignore[arg-type]
            alerts=self.alarms,
            timer=SystemTimer(),
            beat=beat,
            tick=0.05,
            extend_every=0.2,
            stop_timeout=5.0,
            kept=worker.kept,
        )

        def run() -> None:
            try:
                worker.run(loop)
            except BaseException as error:
                errors.append(error)

        thread = threading.Thread(target=run, name="worker")
        thread.start()
        try:
            yield loop
        finally:
            loop.stop()
            thread.join(30)
            queue.close()
        assert not thread.is_alive()
        assert errors == []


def wait_for(check: Callable[[], bool], timeout: float = 20.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(tmp_path, monkeypatch)


EARLIER = [IN_DOUBT, SENDING, CANCELLED, LISTED, SUITE_ORDER]
ENDS = {
    IN_DOUBT.client_order_id: "Acknowledged",
    SENDING.client_order_id: "Acknowledged",
    CANCELLED.client_order_id: "Cancelled",
    LISTED.client_order_id: "Cancelled",
    SUITE_ORDER.client_order_id: "Cancelled",
}


def settled(world: World) -> bool:
    view = world.journal.view()
    ended = all(view.orders[n].state == s for n, s in ENDS.items())
    return ended and all(row.entry.broker_order_id == TODAYS_ROW for row in view.pending_rows)


# Item 2.1: each kind an earlier session left settles, and nothing is sent


def test_the_start_settles_each_kind_an_earlier_session_left_and_sends_nothing(
    world: World, capfd: pytest.CaptureFixture[str]
) -> None:
    world.left()
    # The broker still lists one cancel's order, which the start reads no list to learn.
    world.broker.copies["b-4"] = copy(LISTED, BrokerState.CANCELLED)
    with world.serving(world.worker()):
        assert wait_for(lambda: settled(world)), world.states()
        assert world.start_ended.wait(20)
    assert world.broker.sent() == []
    assert world.faults() == []
    # An order left `Sending` is journaled in doubt before its lookup.
    assert world.kinds(SENDING.client_order_id)[-3:] == ["sending", "in_doubt", "ack"]
    # Each stored answer is named by a `read` of the start's own stage before the end it settles.
    starts = world.starts()
    assert len(starts) == 8, "two each for the orders in doubt, and one each for the four cancels"
    for _seq, entry in starts:
        assert entry.decision_at == DECIDED
        folder = f"/{DECIDED:%Y%m%dT%H%M%SZ}/execution/start/"
        assert f"{folder}{utc_time_part(NOW)}-lookup-" in entry.ref.key
        assert world.store.blobs[entry.ref.key]
    by_end = {
        e.client_order_id: seq
        for seq, e in world.entries()
        if type(e).__name__ in ("AckEntry", "CancelledEntry")
    }
    reads = [seq for seq, _ in starts]
    for name in ENDS:
        assert any(r < by_end[name] for r in reads), name
    answers = [seq for seq, e in world.entries() if type(e).__name__ == "RowCancelAnswerEntry"]
    assert len(answers) == 1 and min(reads) < answers[0]
    # No list of the broker's orders is read, and only lookups are asked.
    assert {c.split()[0] for c in world.broker.calls} == {"find_order", "lookup"}
    # A lookup that settles its order or its row says nothing on standard error.
    assert "left it unsettled" not in capfd.readouterr().err


# Item 2.2: today's orders are left as they are


def test_the_start_leaves_todays_orders_alone(world: World) -> None:
    world.left(today=True)
    with world.serving(world.worker()):
        assert wait_for(lambda: settled(world)), world.states()
        assert world.start_ended.wait(20)
    states = world.states()
    assert states[TODAYS.client_order_id] == "Sending"
    assert states[TODAYS_SUITE.client_order_id] == "CancelSent"
    asked = " ".join(world.broker.calls)
    for name in (TODAYS.client_order_id, TODAYS_SUITE.client_order_id):
        assert name not in asked and BROKER[name] not in asked
    assert TODAYS_ROW not in asked
    (row,) = world.journal.view().pending_rows
    assert row.entry.broker_order_id == TODAYS_ROW


def test_an_earlier_sessions_order_a_lookup_finds_rejected_is_journaled_rejected(
    world: World,
) -> None:
    world.left()
    name = IN_DOUBT.client_order_id
    world.broker.copies["b-1"] = copy(IN_DOUBT, BrokerState.REJECTED)
    ends = {**ENDS, name: "Rejected"}

    def ended() -> bool:
        view = world.journal.view()
        return all(str(view.orders[n].state) == s for n, s in ends.items())

    with world.serving(world.worker()):
        assert wait_for(ended), world.states()
        assert world.start_ended.wait(20)
    # The `ack` and the `rejected` come from the one lookup, after its `read`.
    assert world.kinds(name)[-3:] == ["in_doubt", "ack", "rejected"]
    assert world.broker.sent() == []
    assert world.faults() == []


# Item 2.3: a lookup that fails, or settles nothing, leaves the order as rule 6 says


def test_a_lookup_that_fails_or_settles_nothing_journals_only_its_read_and_pages_nothing(
    world: World, capfd: pytest.CaptureFixture[str]
) -> None:
    world.left()
    broker = world.broker
    broker.fail = {"b-1", "b-2", "b-3"}
    # A cancel whose order the broker still shows working, and a row still working.
    broker.copies["b-5"] = copy(SUITE_ORDER, BrokerState.WORKING)
    broker.copies[ROW] = row_copy(BrokerState.WORKING)
    with world.serving(world.worker()):
        assert wait_for(lambda: world.states()[LISTED.client_order_id] == "Cancelled")
        assert wait_for(lambda: f"lookup {ROW}" in broker.calls)
        assert world.start_ended.wait(20)
        states = world.states()
    assert states[IN_DOUBT.client_order_id] == "InDoubt"
    # One left `Sending` is journaled in doubt, and nothing more.
    assert states[SENDING.client_order_id] == "InDoubt"
    assert world.kinds(SENDING.client_order_id)[-2:] == ["sending", "in_doubt"]
    assert states[CANCELLED.client_order_id] == "CancelSent"
    assert world.kinds(CANCELLED.client_order_id)[-1] == "cancel"
    assert states[SUITE_ORDER.client_order_id] == "CancelSent"
    assert world.journal.view().pending_rows
    assert broker.sent() == []
    # The supervisor's page at its bound names each, so the start pages none of its own.
    assert world.faults() == []
    # Each one left unsettled says why on standard error, which reaches the host's journal.
    told = capfd.readouterr().err.splitlines()
    # Each line carries the reason its lookup gave, in the order path's own words.
    reasons = {
        IN_DOUBT.client_order_id: "failed with TimeoutError, so it stays in doubt",
        SENDING.client_order_id: "failed with TimeoutError, so it stays in doubt",
        CANCELLED.client_order_id: "so its cancel stays unsettled and is not sent again",
        SUITE_ORDER.client_order_id: "found it working, so the cancel is pending",
        f"the broker's {ROW}": "found it working, so the cancel is pending",
    }
    for name, reason in reasons.items():
        opens = f"ithildin-execution: the lookup of {name} left it unsettled: "
        (line,) = [t for t in told if t.startswith(opens)]
        assert reason in line.removeprefix(opens), line
    assert not any(LISTED.client_order_id in t for t in told)


@pytest.mark.parametrize("state", ["Sending", "InDoubt"])
def test_a_day_order_the_whole_list_omits_is_given_up_as_lost_before_any_decision(
    world: World, state: str
) -> None:
    """The start's list is asked for past midnight in New York, so the supervisor has no order to
    halt on 15 minutes later. A crash leaves one `Sending`, which the start first puts in doubt."""
    add(world.journal, opening())
    got = add(world.journal, read())
    world.route(state, IN_DOUBT, add(world.journal, decision(IN_DOUBT, read=got)))
    world.planted = world.journal.head().seq
    name = IN_DOUBT.client_order_id
    world.broker.missing = {name}
    with world.serving(world.worker()):
        assert wait_for(lambda: world.states()[name] == "Lost"), world.states()
        assert world.start_ended.wait(20)
    assert world.broker.sent() == [] and world.faults() == []
    (page,) = world.alarms.alarms
    assert page.cause.startswith(f"{GIVEN_UP.cause}:{name}")


def test_a_closing_auction_order_the_whole_list_omits_is_given_up_as_lost_and_pages(
    world: World, capfd: pytest.CaptureFixture[str]
) -> None:
    # A lost order is settled, so no supervisor page at the bound names it, and the start's page
    # is the only one the owner gets, as recover's lookup of a lost order sends.
    closing = replace(IN_DOUBT, type=OrderType.MARKET_ON_CLOSE, time_in_force=TimeInForce.CLS)
    add(world.journal, opening())
    got = add(world.journal, read())
    world.route("InDoubt", closing, add(world.journal, decision(closing, read=got)))
    world.planted = world.journal.head().seq
    world.broker.missing = {closing.client_order_id}
    name = closing.client_order_id
    with world.serving(world.worker()):
        assert wait_for(lambda: world.states()[name] == "Lost"), world.states()
        assert world.start_ended.wait(20)
    assert world.broker.sent() == []
    assert world.faults() == []
    (page,) = world.alarms.alarms
    assert page.cause.startswith(f"{GIVEN_UP.cause}:{name}")
    assert f"the order {name} is lost: " in page.reason
    assert page.reason.endswith("Whether it was sent is unproved")
    assert f"ithildin-execution: the order {name} is lost: " in capfd.readouterr().err


def test_a_stored_read_that_is_gone_keeps_the_order_in_doubt_and_pages_the_file(
    world: World,
) -> None:
    # The supervisor's page at the bound names the order and never the file, and the halted run
    # reaches no recover that would.
    closing = replace(IN_DOUBT, type=OrderType.MARKET_ON_CLOSE, time_in_force=TimeInForce.CLS)
    add(world.journal, opening())
    got = add(world.journal, read())
    world.route("InDoubt", closing, add(world.journal, decision(closing, read=got)))
    gone = add(world.journal, read())
    world.planted = world.journal.head().seq
    world.broker.missing = {closing.client_order_id}
    with world.serving(world.worker()):
        assert world.start_ended.wait(20)
    assert world.states()[closing.client_order_id] == "InDoubt"
    (fault,) = world.faults()
    key = world.journal.view().reads[gone].ref.key
    assert f"the stored read {key} could not be judged: the store holds nothing there" in fault


def test_a_contract_suite_order_the_whole_list_omits_is_given_up_as_lost_and_pages(
    world: World,
) -> None:
    add(world.journal, opening())
    decided = add(world.journal, decision(ONE, read=add(world.journal, read())))
    started = AT + timedelta(seconds=4)
    run = SuiteEntry(DEPLOYMENT, YESTERDAY.isoformat(), started, decided, (SUITE_ORDER,), CHAN)
    world.route("InDoubt", SUITE_ORDER, add(world.journal, run))
    world.planted = world.journal.head().seq
    name = SUITE_ORDER.client_order_id
    world.broker.missing = {name}
    with world.serving(world.worker()):
        assert wait_for(lambda: world.states()[name] == "Lost"), world.states()
        assert world.start_ended.wait(20)
    assert world.broker.sent() == []
    (page,) = world.alarms.alarms
    assert page.cause.startswith(f"{GIVEN_UP.cause}:{name}")
    assert f"the order {name} is lost: " in page.reason


def test_a_closing_auction_order_a_row_cancel_names_stays_in_doubt_and_pages_nothing(
    world: World, capfd: pytest.CaptureFixture[str]
) -> None:
    # The supervisor's page at the bound names it, as it names any order the start leaves unsettled.
    closing = replace(IN_DOUBT, type=OrderType.MARKET_ON_CLOSE, time_in_force=TimeInForce.CLS)
    name = closing.client_order_id
    add(world.journal, opening())
    got = add(world.journal, read())
    world.route("InDoubt", closing, add(world.journal, decision(closing, read=got)))
    row = add(world.journal, RowCancelEntry(ROW, name, got, 1, got))
    world.planted = world.journal.head().seq
    world.broker.missing = {name}
    with world.serving(world.worker()):
        assert world.start_ended.wait(20)
    assert world.states()[name] == "InDoubt"
    assert world.broker.sent() == []
    assert world.alarms.alarms == []
    assert f"and entry {row} cancels a row of it that the broker listed" in capfd.readouterr().err


# The start's page opens and ends with these words, so the owner reads its cause and their step.
PAGE_OPENS = (
    f"account {ACCOUNT}: execution's start did not finish looking up what an earlier session "
    "left unsettled, or taking over a send stage whose runner is gone: "
)
PAGE_ENDS = (
    "An order it did not settle stays as the journal holds it, and the supervisor halts the run "
    "naming it once its bound passes. A stage it did not take over may hold a leg resting "
    "unhedged, so look the decision's legs up at the broker's site. The owner's step: the "
    "broker's site"
)


# Item 2.4: a settle that raises pages once, and nothing it does holds back the switch or the beat


class _JournalRefused(Wired):
    """A store that refuses every journal entry once `refusing` is set."""

    refusing = False

    def create(self, key: str, data: bytes, sha256: str) -> str:
        if self.refusing and key.startswith("journal/"):
            from ithildinruntime.core import StoreUnavailable

            raise StoreUnavailable(key, "no answer")
        return super().create(key, data, sha256)


def test_a_store_that_stops_answering_after_a_lookup_pages_once_with_its_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path, monkeypatch)
    world.store = _JournalRefused()
    world.journal = Journal(world.store, ACCOUNT, "0" * 32)
    world.left()
    store = world.store
    assert isinstance(store, _JournalRefused)

    def refuse() -> None:
        store.refusing = True

    world.broker.hold = refuse
    with world.serving(world.worker()) as loop:
        assert wait_for(lambda: bool(world.faults()))
        assert world.start_ended.wait(20)
        (fault,) = world.faults()
        assert loop.wait_started(0)
    assert fault.startswith(PAGE_OPENS)
    assert fault.endswith(PAGE_ENDS)
    assert "was not stored in the journal" in fault
    assert "the supervisor halts the run naming it once its bound passes" in fault
    assert world.broker.sent() == []


def test_a_start_that_raises_pages_once_and_the_loop_serves_a_pulled_switch(
    world: World,
) -> None:
    world.one_cancel()
    worker = world.worker()

    def broken(ending: Callable[[], bool], pause: object = None) -> tuple[str, ...]:
        raise ValueError("a bug")

    broken.watches = False  # type: ignore[attr-defined]
    worker.start = broken  # type: ignore[assignment,method-assign]
    beats: list[float] = []
    with world.serving(worker, beat=lambda: beats.append(time.monotonic())):
        assert wait_for(lambda: bool(world.faults()))
        assert world.start_ended.wait(20)
        world.pull()
        assert wait_for(lambda: _done(world)), world.states()
        mark = time.monotonic()
        assert wait_for(lambda: beats[-1] > mark + 0.2)
    (fault,) = world.faults()
    assert fault.startswith(PAGE_OPENS) and fault.endswith(PAGE_ENDS)
    assert "the start raised ValueError" in fault and "a bug" not in fault


def _done(world: World) -> bool:
    return any(isinstance(e, SwitchDoneEntry) for _, e in world.entries())


def test_a_stalled_lookup_holds_back_no_beat_or_cancel(
    world: World,
) -> None:
    world.one_cancel()
    released = threading.Event()
    stalled = threading.Event()

    def stall() -> None:
        stalled.set()
        released.wait(30)

    world.broker.hold = stall
    beats: list[float] = []
    with world.serving(world.worker(), beat=lambda: beats.append(time.monotonic())) as loop:
        assert stalled.wait(20)
        assert not world.start_ended.is_set()
        # The loop's heartbeat limit is 30 seconds, and a stalled lookup is no handler of it.
        mark = time.monotonic()
        assert wait_for(lambda: beats[-1] > mark + 0.3)
        # A pull is served while the start's lookup still waits: the pass looks the cancels up
        # on its own thread and journals done.
        world.pull()
        assert wait_for(lambda: _done(world)), world.states()
        assert world.states()[ONE.client_order_id] == "Cancelled"
        assert not released.is_set()
        released.set()
        assert loop.wait_started(0)
        # The start's own lookup then answers for an order already ended, and journals no end.
        assert world.start_ended.wait(20)
    assert world.broker.sent() == []
    assert world.faults() == []
    assert ends(world) == [ONE.client_order_id]


# Item 2.5: two instances, any interleaving, and a restart journal one end


def ends(world: World) -> list[str]:
    """The name of each end the journal holds, an order's or a row's, once per entry."""
    kinds = ("AckEntry", "CancelledEntry", "RowCancelAnswerEntry")
    found = []
    for seq, entry in world.entries():
        if seq > world.planted and type(entry).__name__ in kinds:
            found.append(getattr(entry, "client_order_id", None) or "row")
    return sorted(found)


ONE_EACH = sorted([*ENDS, "row"])


def test_two_instances_starting_together_journal_one_end_each(world: World) -> None:
    world.left()
    # Each instance's clock reads its own microsecond here, since one shared microsecond is #557's
    # case, so each stores under its own keys.
    first = world.worker()
    second = world.worker(clock=Fixed(NOW + timedelta(microseconds=1)))
    done: list[tuple[str, ...]] = []

    def other() -> None:
        world.broker.hold = lambda: None
        done.append(second.start())

    world.broker.hold = other
    start = threading.Thread(target=lambda: done.append(first.start()), name="execution-start")
    start.start()
    start.join(30)
    assert done == [(), ()]
    assert first.storage.unstored() == () and second.storage.unstored() == ()
    assert ends(world) == ONE_EACH
    assert world.broker.sent() == []


def calls_of(world: World) -> int:
    world.store.calls.clear()
    assert world.worker().start() == ()
    return len(world.store.calls)


# The store calls one start over `World.left` makes, so the next case covers each of them,
# the first view's list of the journal's checkpoints among them.
CALLS = 128


def test_the_store_calls_of_one_start_are_counted(world: World) -> None:
    world.left()
    assert calls_of(world) == CALLS


@pytest.mark.parametrize("at", range(1, CALLS + 1))
def test_a_second_instance_between_any_two_store_calls_journals_one_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: int
) -> None:
    """The whole of the other's start runs ahead of one store call of this one's."""
    world = World(tmp_path, monkeypatch)
    world.left()
    # Each instance's clock reads its own microsecond here, since one shared microsecond is #557's
    # case, so each stores under its own keys.
    kept, held = world.storage(), world.storage()
    mine = world.worker(kept)
    other = world.worker(held, clock=Fixed(NOW + timedelta(microseconds=1)))
    ran: list[tuple[str, ...]] = []

    def hook(number: int, op: str, key: str) -> None:
        if number == at and not ran:
            world.store.quiet = True
            ran.append(other.start())
            world.store.quiet = False

    world.store.calls.clear()
    world.store.before = hook
    assert mine.start() == ()
    world.store.before = lambda n, op, key: None
    assert ends(world) == ONE_EACH
    assert ran == [()]
    # Neither holds an answer it could not store, which would keep its process from ending.
    assert kept.unstored() == () and held.unstored() == ()


def test_a_restart_after_an_answer_is_stored_and_before_its_end_is_journaled(
    world: World,
) -> None:
    world.left()

    class Killed(BaseException):
        pass

    def kill(number: int, op: str, key: str) -> None:
        # The first lookup's answer is stored and named, and the process dies before its end.
        if op == "create" and key.startswith("journal/") and world.starts():
            raise Killed()

    world.store.before = kill
    with pytest.raises(Killed):
        world.worker().start()
    world.store.before = lambda n, op, key: None
    assert len(world.starts()) == 1 and ends(world) == []
    # The restarted process starts later, so it stores under its own time.
    assert world.worker(clock=Fixed(NOW + timedelta(minutes=1))).start() == ()
    assert ends(world) == ONE_EACH
    assert world.broker.sent() == []


def test_a_start_with_no_earlier_order_builds_no_broker(world: World, monkeypatch) -> None:
    add(world.journal, opening())
    built: list[object] = []
    monkeypatch.setattr(execution_worker, "AlpacaBroker", lambda *a, **k: built.append(a))
    assert world.worker().start() == ()
    assert built == []


def test_a_backtest_looks_nothing_up() -> None:
    assert execution_worker._run_day(Mode.BACKTEST, "2026-10-01_2026-10-02") is None
    assert execution_worker._run_day(Mode.PAPER, RUN) == TODAY
    assert execution_worker._run_day(Mode.SHADOW, "not-a-day") is None


def test_the_day_starts_at_midnight_in_new_york() -> None:
    from ithildinruntime.core import day_start

    assert day_start(TODAY, SESSIONS) == datetime(2026, 10, 2, 4, tzinfo=UTC)
    # A contract-suite run before the open of the run's day is the run's own.
    assert day_start(TODAY, SESSIONS) < OPEN


# Test 3: the supervisor and execution's start over one store


@pytest.mark.parametrize(
    "stopped", [False, True], ids=["earlier run halted", "earlier run stopped"]
)
def test_the_starts_settle_lands_inside_the_supervisors_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stopped: bool
) -> None:
    """Today's run stops, and where the earlier run halted, its hold still holds the strategy."""
    from ithildinruntime.core import RUN_RECORD_FORMAT, RunHalt, encode, run_halt_key, run_stop_key
    from ithildinruntime.runtime.supervisor import EXIT_STOPPED
    from tests.test_supervisor import CLOSE as SUPERVISED_CLOSE
    from tests.test_supervisor import World as Supervised

    supervised = Supervised(tmp_path / "store", OPEN)
    world = World(tmp_path, monkeypatch)
    world.store, world.journal = supervised.store, supervised.journal  # type: ignore[assignment]
    world.left()
    supervised.ran(YESTERDAY, stopped=stopped)
    if not stopped:
        halt = RunHalt(RUN_RECORD_FORMAT, DEPLOYMENT, YESTERDAY.isoformat(), "a test", AT)
        supervised.put(run_halt_key(DEPLOYMENT, YESTERDAY.isoformat()), encode(halt))
    worker = world.worker()
    ran: list[tuple[str, ...]] = []

    def tick(s: Supervised) -> None:
        # Execution's start runs while the supervisor waits out its bound, then the day closes.
        if s.ticks == 0:
            ran.append(worker.start())
            s.results()
            s.timer.at = SUPERVISED_CLOSE - timedelta(minutes=1)

    supervised.on_tick = tick
    outcome = supervised.supervisor().run(TODAY)
    assert ran == [()]
    assert outcome.code == EXIT_STOPPED, outcome.line
    assert supervised.blob(run_halt_key(DEPLOYMENT, RUN)) is None
    assert supervised.blob(run_stop_key(DEPLOYMENT, RUN)) is not None
    assert ends(world) == ONE_EACH
    assert world.broker.sent() == []
    # A halted run's hold is no order's to clear: the owner clears it once the orders settled.
    assert bool(supervised.held()) is not stopped


# Round 1 of the review on PR #556: what else the start does and does not do


@pytest.mark.parametrize(
    "stop", ["after its first order", "after its last order"], ids=["orders", "rows"]
)
def test_a_start_told_the_process_is_ending_starts_no_further_lookup(
    world: World, stop: str
) -> None:
    world.left()
    worker = world.worker()
    if stop == "after its first order":
        ending = lambda: bool(world.broker.calls)  # noqa: E731
    else:
        ending = lambda: world.states()[SUITE_ORDER.client_order_id] == "Cancelled"  # noqa: E731
    assert worker.start(ending) == ()
    states = world.states()
    pending = world.journal.view().pending_rows
    assert f"lookup {ROW}" not in world.broker.calls and len(pending) == 1
    if stop == "after its first order":
        # The orders are taken in the order of their names, so the first is the one in doubt.
        assert states[IN_DOUBT.client_order_id] == "Acknowledged"
        assert states[SENDING.client_order_id] == "Sending"
        assert states[CANCELLED.client_order_id] == "CancelSent"
        assert ends(world) == [IN_DOUBT.client_order_id]
    else:
        assert ends(world) == sorted(ENDS)


def test_a_loop_that_ends_while_a_lookup_waits_lets_no_further_lookup_start(
    world: World,
) -> None:
    world.left()
    released = threading.Event()
    stalled = threading.Event()

    def stall() -> None:
        stalled.set()
        released.wait(30)

    world.broker.hold = stall
    with world.serving(world.worker()):
        assert stalled.wait(20)
    # The loop has ended, and only then does the waiting lookup get its answer.
    asked = len(world.broker.calls)
    released.set()
    assert world.start_ended.wait(20)
    assert world.errors == []
    # The one in doubt reads the list, then looks its id up, and nothing else is asked.
    assert world.broker.calls[asked:] in ([], [f"lookup {BROKER[IN_DOUBT.client_order_id]}"])
    assert world.states()[SENDING.client_order_id] == "Sending"
    assert world.faults() == []


def test_a_journal_that_cannot_be_read_pages_once_with_its_cause(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.left()
    worker = world.worker()

    def unreadable(report: object) -> object:
        raise Halt("journal paper1 could not be read: StoreUnavailable")

    monkeypatch.setattr(worker.account, "view", unreadable)
    with world.serving(worker):
        assert wait_for(lambda: bool(world.faults()))
        assert world.start_ended.wait(20)
    (fault,) = world.faults()
    assert fault == f"{PAGE_OPENS}journal paper1 could not be read: StoreUnavailable. {PAGE_ENDS}"
    assert world.broker.calls == []


def test_a_broker_that_cannot_be_built_pages_once_and_looks_nothing_up(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ithildinruntime.execution import start

    world.left()

    def refused(brokers: object, at: datetime, names: object) -> Broker:
        raise Halt("the faults blob cannot be read")

    monkeypatch.setattr(start, "broker_at", refused)
    faults = world.worker().start()
    assert faults == (
        f"no broker was built for the decision at {DECIDED.isoformat()}: "
        "the faults blob cannot be read",
    )
    assert world.broker.calls == []
    assert ends(world) == []


def test_a_lookup_that_raises_is_a_fault_and_the_rest_still_settle(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.left()
    settle = OrderPath.settle

    def broken(path: OrderPath, name: str, *args: object, **kwargs: object) -> object:
        if name == IN_DOUBT.client_order_id:
            raise ValueError("a bug")
        return settle(path, name, *args, **kwargs)

    monkeypatch.setattr(OrderPath, "settle", broken)
    faults = world.worker().start()
    assert faults == (f"the lookup of {IN_DOUBT.client_order_id} raised ValueError",)
    assert world.states()[IN_DOUBT.client_order_id] == "InDoubt"
    assert ends(world) == sorted([*ENDS, "row"][1:])


def test_a_run_with_no_broker_looks_nothing_up_and_pages_nothing(world: World) -> None:
    from ithildinruntime.execution.start import StartSettle

    world.left()
    worker = world.worker()
    start = StartSettle(
        worker.account,
        Halt("paper's broker key cannot be read"),
        worker.storage,
        Fixed(),
        decisions=(DECIDED,),
        day=TODAY,
        deployment=DEPLOYMENT,
        run=RUN,
        release=RELEASE,
        config_hashes={},
    )
    assert start() == ()
    assert world.broker.calls == [] and ends(world) == []


def test_orders_an_earlier_session_left_approved_or_taken_are_not_looked_up(
    world: World,
) -> None:
    world.left(older=True)
    assert world.worker().start() == ()
    states = world.states()
    assert states[KEPT_APPROVED.client_order_id] == "Approved"
    assert states[KEPT_ACKED.client_order_id] == "Acknowledged"
    asked = " ".join(world.broker.calls)
    for name in (KEPT_APPROVED.client_order_id, KEPT_ACKED.client_order_id):
        assert name not in asked and BROKER[name] not in asked
    assert ends(world) == ONE_EACH


def test_an_order_planned_at_the_days_start_is_the_runs_own(world: World) -> None:
    add(world.journal, opening())
    decided = add(world.journal, decision(ONE, read=add(world.journal, read())))
    world.suite(EDGE, TODAY, DAY_STARTS, decided)
    world.suite(JUST_BEFORE, YESTERDAY, DAY_STARTS - timedelta(seconds=1), decided)
    world.route("Acknowledged", ONE, decided)
    world.planted = world.journal.head().seq
    assert world.worker().start() == ()
    states = world.states()
    assert states[EDGE.client_order_id] == "CancelSent"
    assert states[JUST_BEFORE.client_order_id] == "Cancelled"
    assert "b-12" not in " ".join(world.broker.calls)


EARLY = DECIDED - timedelta(hours=1)


@pytest.mark.parametrize(
    ("now", "built_for"),
    [(NOW, EARLY), (EARLY + timedelta(minutes=1), EARLY), (DECIDED, DECIDED)],
    ids=["before both", "between", "at the second"],
)
def test_the_broker_is_built_for_the_newest_decision_at_or_before_now(
    world: World, now: datetime, built_for: datetime
) -> None:
    world.left()
    worker = world.worker(clock=Fixed(now), decisions=(DECIDED, EARLY))
    assert worker.start() == ()
    assert {entry.decision_at for _, entry in world.starts()} == {built_for}
    assert ends(world) == ONE_EACH


def test_a_stage_decision_that_cannot_be_read_pages_once_with_its_cause(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ithildinruntime.core import StageRun

    world.left()

    def unreadable(self: StageRun, at: datetime, report: object) -> object:
        raise Halt("the start's stage cannot be read")

    monkeypatch.setattr(StageRun, "decision", unreadable)
    with world.serving(world.worker()):
        assert wait_for(lambda: bool(world.faults()))
        assert world.start_ended.wait(20)
    (fault,) = world.faults()
    assert fault == f"{PAGE_OPENS}the start's stage cannot be read. {PAGE_ENDS}"
    assert world.broker.calls == [] and ends(world) == []


def test_a_stage_decision_that_cannot_be_read_keeps_a_fault_met_before_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ithildinruntime.core import StageRun
    from ithildinruntime.journal import View

    world.left()
    planned_at = View.planned_at

    def one_unread(self: View, decision: int) -> datetime:
        if decision == self.orders[IN_DOUBT.client_order_id].decision:
            raise KeyError(decision)
        return planned_at(self, decision)

    def unreadable(self: StageRun, at: datetime, report: object) -> object:
        raise Halt("the start's stage cannot be read")

    monkeypatch.setattr(View, "planned_at", one_unread)
    monkeypatch.setattr(StageRun, "decision", unreadable)
    faults = world.worker().start()
    assert faults[-1] == "the start's stage cannot be read"
    assert any("cannot be read from the journal" in f for f in faults[:-1]), faults


def test_a_plan_entry_that_cannot_be_read_is_a_fault_and_its_order_is_not_looked_up(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ithildinruntime.journal import View

    world.left()

    def unread(self: View, decision: int) -> datetime:
        raise KeyError(decision)

    monkeypatch.setattr(View, "planned_at", unread)
    faults = world.worker().start()
    names = sorted(o.client_order_id for o in EARLIER)
    assert faults == tuple(f"the plan entry of {n} cannot be read from the journal" for n in names)
    # No order is looked up, and the cancel by the broker's id, read from its own entry, still is.
    assert world.broker.calls == [f"lookup {ROW}"]
    assert ends(world) == ["row"]
