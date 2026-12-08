"""#581: execution's sync thread journals the broker's fills about once a minute between decisions.

Each pass runs here on a backtest's clock over the simulated broker, as
`tests/support/send_world.py` builds it, so a market order for the day fills
at once at the broker and stays `Acknowledged` in the journal until a stage
reads the fill. The module docstring of `execution/sync_thread.py` says what
one pass does, and docs/architecture/06-runtime.md's `### What the sync
thread does between decisions` says why.
"""

from __future__ import annotations

import io
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from ithildinruntime.core import (
    SEND_STAGE,
    SYNC_STAGE,
    FillsRead,
    Halt,
    InstrumentId,
    PositionsRead,
    ReceivedPage,
    lookup_key,
    order_id,
    sync_capture_key,
)
from ithildinruntime.execution.alarms import SYNC_LATE
from ithildinruntime.execution.brokers.faults import Faults, OrderFault
from ithildinruntime.execution.sync import LOOKUP_LIMIT, WRITE_LIMIT
from ithildinruntime.execution.sync_thread import (
    ALARM_AFTER,
    INTERVAL,
    NEAR,
    PASS_LIMIT,
    READ_LIMIT,
    SyncPass,
    SyncThread,
    SyncWatch,
)
from ithildinruntime.monitoring import replay
from ithildinruntime.runtime.loop import Beside
from tests.support.send_world import CHAN, SendWorld, strategy
from tests.support.sim_world import DEPLOYMENT, FULL, GLD, USO, after, close_of

DAYS = [FULL, after(FULL), after(FULL, 2)]
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(DAYS)}, USO: {day: 20 for day in DAYS}}
PAIR = {CHAN: {GLD: 3, USO: -5}}
MARKET = '[execution]\norder = "market"\n'
TICK = timedelta(microseconds=1)
# The decision every case sends at, 20 minutes before the second session's close.
CLOSE = close_of(DAYS[1])
DECIDED = CLOSE - timedelta(minutes=20)
# The #585 window a day order's fill is judged in, which one pass at its limit fits inside.
DAY_ORDER_WINDOW = timedelta(minutes=5)


def world(order: str = MARKET, send: bool = True, faults: Faults | None = None) -> SendWorld:
    """A run that sent PAIR at DECIDED, as market orders for the day unless `order` says other.

    A market order fills at once at the simulated broker, and the journal holds it
    `Acknowledged`. A market-on-close order rests until the close. `faults` shape
    the broker, and with them the send stage's result may hold a halt.
    """
    made = SendWorld(CLOSES, strategies=(strategy(execution=order),), faults=faults or Faults())
    made.ready(close_of(FULL), {CHAN: {GLD: 0, USO: 0}})
    assert made.send_stage().halt is None
    made.ready(DECIDED, PAIR)
    if send:
        result = made.send_stage()
        assert faults is not None or result.halt is None, result.halt
    return made


def sync(
    made: SendWorld,
    decisions: tuple[datetime, ...] = (DECIDED,),
    brokers: Callable[[datetime], object] | Halt | None = None,
) -> SyncPass:
    return SyncPass(
        made.account,
        brokers if brokers is not None else (lambda at: made.broker()),  # type: ignore[arg-type]
        made.storage(),
        made.clock,  # type: ignore[arg-type]
        decisions=decisions,
        deployment=DEPLOYMENT,
        run=made.run,
        release=made.release,
        config_hashes=dict(made.hashes),
    )


class Doctored:
    """A broker whose every call is the simulator's, apart from the reads a test answers."""

    def __init__(self, inner: object, reads: dict[str, Callable[..., object]]) -> None:
        self._inner = inner
        self._reads = reads

    def __getattr__(self, name: str) -> object:
        return self._reads[name] if name in self._reads else getattr(self._inner, name)


def doctored(made: SendWorld, **reads: Callable[..., object]) -> Callable[[datetime], object]:
    return lambda at: Doctored(made.broker(), reads)


def page() -> tuple[ReceivedPage, ...]:
    return (ReceivedPage(b"[]", CLOSE),)


def synced(made: SendWorld) -> list[str]:
    """Every key the sync thread stored, oldest first."""
    prefix = f"runs/{DEPLOYMENT}/{made.run}/"
    return sorted(k for k in made.store.blobs if k.startswith(prefix) and f"/{SYNC_STAGE}/" in k)


# One pass


def test_a_pass_journals_a_fill_in_one_pass_and_compares_no_holdings() -> None:
    made = world()
    assert set(made.states().values()) == {"Acknowledged"}
    rows = len(made.rows())
    passed = DECIDED + timedelta(seconds=60)
    made.clock.at = passed
    # The broker's holdings disagree with the book, and the pass compares none of them.
    odd = PositionsRead({InstrumentId("SPY"): Decimal(7)}, page(), True)
    told = sync(made, brokers=doctored(made, positions=lambda: odd))()
    key = sync_capture_key(DEPLOYMENT, made.run, DECIDED, passed, "account", 1)
    assert told == f"journaled {key}"
    assert set(made.states().values()) == {"Filled"}
    # The read entry names the capture before any fill changes the journal.
    assert made.kinds(rows) == ["read", "fill", "fill"]
    assert made.rows()[rows]["body"]["ref"]["key"] == key
    assert synced(made) == [key]
    assert key.startswith(f"runs/{DEPLOYMENT}/{made.run}/")
    assert f"/{SYNC_STAGE}/" in key


def test_a_quiet_pass_writes_nothing() -> None:
    """A pass that finds nothing new stores no capture and journals no entry."""
    made = world()
    made.clock.at = DECIDED + timedelta(seconds=60)
    assert sync(made)().startswith("journaled ")
    made.clock.at += timedelta(seconds=60)
    before = dict(made.store.blobs)
    assert sync(made)() == "quiet"
    assert made.store.blobs == before


def test_a_resting_order_reads_as_quiet() -> None:
    made = world(order='[execution]\norder = "market_on_close"\n')
    made.clock.at = DECIDED + timedelta(seconds=60)
    before = dict(made.store.blobs)
    assert sync(made)() == "quiet"
    assert made.store.blobs == before
    assert set(made.states().values()) == {"Acknowledged"}


def test_the_replay_counts_no_lookup_the_sync_thread_stored() -> None:
    """The replay counts a decision's own lookups by their file's name, which a sync's never has."""
    for name in ("account", "lookup"):
        key = sync_capture_key(DEPLOYMENT, "2026-11-03", DECIDED, DECIDED, name, 1)
        assert not replay._LOOKUP.fullmatch(key.rpartition("/")[2])
        assert f"/{SYNC_STAGE}/" in key and f"/{SEND_STAGE}/" not in key
    # The send stage's own lookup still matches, so the pattern is not simply dead.
    own = lookup_key(DEPLOYMENT, "2026-11-03", DECIDED, SEND_STAGE, 1)
    assert replay._LOOKUP.fullmatch(own.rpartition("/")[2])


@pytest.mark.parametrize("name", ["read", "fill", "order", ""])
def test_a_sync_capture_key_names_only_a_read_of_the_account_or_a_lookup(name: str) -> None:
    with pytest.raises(ValueError, match="a sync pass stores no"):
        sync_capture_key(DEPLOYMENT, "2026-11-03", DECIDED, DECIDED, name, 1)


def test_a_sync_capture_key_begins_with_the_pass_time() -> None:
    passed = DECIDED + timedelta(seconds=61, microseconds=5)
    first = sync_capture_key(DEPLOYMENT, "2026-11-03", DECIDED, passed, "lookup", 2)
    later = sync_capture_key(DEPLOYMENT, "2026-11-03", DECIDED, passed + TICK, "account", 1)
    assert first.rpartition("/")[2].endswith("-lookup-2.json")
    # Two passes of one decision store apart, in the order they ran.
    assert first < later


# When a pass skips


def skipped_before_any_decision() -> tuple[SendWorld, SyncPass]:
    made = world()
    made.clock.at = DECIDED - TICK
    return made, sync(made)


def skipped_before_the_send_result() -> tuple[SendWorld, SyncPass]:
    made = world(send=False)
    made.clock.at = DECIDED + timedelta(seconds=60)
    return made, sync(made)


def skipped_from_the_close() -> tuple[SendWorld, SyncPass]:
    made = world()
    made.clock.at = CLOSE
    return made, sync(made)


def skipped_near_the_next_decision() -> tuple[SendWorld, SyncPass]:
    made = world()
    later = DECIDED + timedelta(minutes=6)
    made.clock.at = later - PASS_LIMIT + TICK
    return made, sync(made, (DECIDED, later))


def skipped_with_no_broker() -> tuple[SendWorld, SyncPass]:
    made = world()
    made.clock.at = DECIDED + timedelta(seconds=60)
    return made, sync(made, brokers=Halt("the stage table runs no send stage"))


SKIPS = {
    "before any decision": (skipped_before_any_decision, "no decision's time has passed"),
    "before the send result": (skipped_before_the_send_result, "is not stored"),
    "from the close": (skipped_from_the_close, f"the session closed at {CLOSE.isoformat()}"),
    "near the next decision": (skipped_near_the_next_decision, "a pass could not end before"),
    "with no broker": (skipped_with_no_broker, "this run has no broker"),
}


@pytest.mark.parametrize("case", SKIPS)
def test_each_skip_counts_as_finished(case: str) -> None:
    build, said = SKIPS[case]
    made, one = build()
    before = dict(made.store.blobs)
    told: list[str] = []
    watch = SyncWatch(lambda alarm: pytest.fail(alarm.reason), "one", "step")
    SyncThread(
        lambda ending: told.append(one(ending)) or "",
        watch,
        wait=lambda s: True,
        ending=lambda: False,
    ).run()
    assert len(told) == 1 and told[0].startswith("skipped: ") and said in told[0], told
    assert watch._finished == 1 and watch._halt is None
    assert made.store.blobs == before


def test_a_pass_starts_where_one_at_its_limit_ends_before_the_next_decision() -> None:
    made = world()
    later = DECIDED + timedelta(minutes=6)
    made.clock.at = later - PASS_LIMIT
    assert sync(made, (DECIDED, later))().startswith("journaled ")


def test_a_pass_skips_while_an_order_may_be_with_the_broker_under_no_id() -> None:
    """The first leg's answer is lost, so the journal holds it `InDoubt`, and the pass skips."""
    first = order_id(CHAN, DECIDED, 1)
    made = world(faults=Faults(orders={first: OrderFault.LOSE_ANSWER}))
    assert made.states()[first] == "InDoubt"
    made.clock.at = DECIDED + timedelta(seconds=60)
    before = dict(made.store.blobs)
    assert sync(made)() == f"skipped: the order {first} may be with the broker under no id"
    assert made.store.blobs == before


# The bounds a pass holds


def test_no_entry_lands_after_the_next_decision_with_each_write_at_its_limit() -> None:
    """The reads end late and each journal write takes its whole limit, and every write that
    starts ends before the next decision, while the pass stops short of one that could not."""
    made = world()
    later = DECIDED + timedelta(minutes=6)
    made.clock.at = later - PASS_LIMIT
    rows = len(made.rows())
    starts: list[datetime] = []

    def slow(at: datetime) -> object:
        made.clock.at = later - timedelta(seconds=100)
        return made.broker()

    def write(number: int, op: str, key: str) -> None:
        if op == "create" and key.startswith("journal/"):
            starts.append(made.clock.at)
            made.clock.at += WRITE_LIMIT

    made.store.before = write
    told = sync(made, (DECIDED, later), brokers=slow)()
    made.store.before = lambda n, op, key: None
    assert told.startswith("stopped: the sync thread stopped within 60 seconds of "), told
    assert made.kinds(rows) == ["read", "fill"]
    assert starts and all(start <= later - NEAR for start in starts)
    assert all(start + WRITE_LIMIT <= later for start in starts)
    # The next reader journals what the pass left.
    assert sorted(made.states().values()) == ["Acknowledged", "Filled"]


def test_a_pass_that_meets_the_next_decision_before_it_writes_writes_nothing() -> None:
    made = world()
    later = DECIDED + timedelta(minutes=6)
    made.clock.at = later - PASS_LIMIT
    before = dict(made.store.blobs)

    def slow(at: datetime) -> object:
        made.clock.at = later - NEAR + TICK
        return made.broker()

    told = sync(made, (DECIDED, later), brokers=slow)()
    assert told.startswith("stopped: "), told
    assert made.store.blobs == before
    assert set(made.states().values()) == {"Acknowledged"}


def test_a_pass_past_its_limit_halts_before_it_writes() -> None:
    made = world()
    started = DECIDED + timedelta(seconds=60)
    made.clock.at = started
    before = dict(made.store.blobs)

    def slow(at: datetime) -> object:
        made.clock.at = started + PASS_LIMIT - 2 * WRITE_LIMIT + TICK
        return made.broker()

    with pytest.raises(Halt, match="reached its limit of 240 seconds"):
        sync(made, brokers=slow)()
    assert made.store.blobs == before


def test_a_pass_stops_between_steps_once_the_process_ends() -> None:
    made = world()
    made.clock.at = DECIDED + timedelta(seconds=60)
    before = dict(made.store.blobs)
    watch = SyncWatch(lambda alarm: pytest.fail(alarm.reason), "one", "step")
    ended: list[bool] = []

    def ending() -> bool:
        # The thread's own check passes, and the pass's first step meets the end.
        ended.append(True)
        return len(ended) > 1

    SyncThread(sync(made), watch, wait=lambda s: pytest.fail("waited"), ending=ending).run()
    assert made.store.blobs == before
    assert watch._finished == 0 and watch._halt is None


def test_the_limits_fit_one_another() -> None:
    # A pass's reads and its first two writes fit inside its limit.
    assert READ_LIMIT <= PASS_LIMIT
    # The alarm waits longer than an interval and a pass at its limit.
    assert INTERVAL + PASS_LIMIT.total_seconds() < ALARM_AFTER
    # One pass at its limit fits inside the window #585 judges a day order in.
    assert PASS_LIMIT < DAY_ORDER_WINDOW
    # A lookup starts only where it ends before the next decision.
    assert LOOKUP_LIMIT < PASS_LIMIT


# When a pass halts


def test_a_hold_the_pass_journals_counts_as_finished_and_a_dispute_does_not() -> None:
    made = world()
    made.clock.at = DECIDED + timedelta(seconds=60)
    assert sync(made)().startswith("journaled ")
    first, second = made.broker().fills(DECIDED).fills
    # A fill no order of the platform's takes is kept as unmatched, which holds the account.
    stranger = replace(second, broker_order_id="b-unknown", fill_id="sim-f-9")
    read = FillsRead((first, second, stranger), page(), True)
    made.clock.at += timedelta(seconds=60)
    watch = SyncWatch(lambda alarm: pytest.fail(alarm.reason), "one", "step")
    told: list[str] = []
    one = sync(made, brokers=doctored(made, fills=lambda since: read))
    SyncThread(
        lambda e: told.append(one(e)) or "", watch, wait=lambda s: True, ending=lambda: False
    ).run()
    assert told[0].startswith("journaled ") and ", and the account is held: " in told[0], told
    assert watch._finished == 1
    assert made.kinds()[-2:] == ["read", "unmatched_fill"]
    # A fill in dispute beside the hold halts the pass, which does not finish.
    disputed = FillsRead((replace(first, price=first.price + 1), second), page(), True)
    made.clock.at += timedelta(seconds=60)
    one = sync(made, brokers=doctored(made, fills=lambda since: disputed))
    SyncThread(one, watch, wait=lambda s: True, ending=lambda: False).run()
    assert watch._finished == 1
    assert watch._halt is not None and "is in dispute" in watch._halt


def test_a_fill_in_dispute_halts_the_pass_and_it_does_not_finish() -> None:
    made = world()
    made.clock.at = DECIDED + timedelta(seconds=60)
    assert sync(made)().startswith("journaled ")
    first, second = made.broker().fills(DECIDED).fills
    read = FillsRead((replace(first, price=first.price + 1), second), page(), True)
    made.clock.at += timedelta(seconds=60)
    watch = SyncWatch(lambda alarm: pytest.fail(alarm.reason), "one", "step")
    one = sync(made, brokers=doctored(made, fills=lambda since: read))
    SyncThread(one, watch, wait=lambda s: True, ending=lambda: False).run()
    assert watch._finished == 0
    assert watch._halt is not None and "is in dispute" in watch._halt
    # A pass past it reads the dispute again and finishes no pass either.
    made.clock.at += timedelta(seconds=60)
    with pytest.raises(Halt, match="is in dispute"):
        sync(made)()


def test_a_broker_that_does_not_answer_halts_and_journals_nothing() -> None:
    made = world()
    made.clock.at = DECIDED + timedelta(seconds=60)
    before = dict(made.store.blobs)
    short = FillsRead((), page(), False)
    with pytest.raises(Halt, match="did not come whole, so the sync thread journaled nothing"):
        sync(made, brokers=doctored(made, fills=lambda since: short))()
    assert made.store.blobs == before


def test_an_error_a_pass_did_not_expect_is_caught_and_its_traceback_written(monkeypatch) -> None:
    err = io.StringIO()
    monkeypatch.setattr("sys.stderr", err)
    watch = SyncWatch(lambda alarm: pytest.fail(alarm.reason), "one", "step")

    def broken(ending: Callable[[], bool]) -> str:
        raise KeyError("a bug")

    waits: list[float] = []

    def wait(seconds: float) -> bool:
        waits.append(seconds)
        return len(waits) == 2

    SyncThread(broken, watch, wait=wait, ending=lambda: False).run()
    # The thread lives on past the error, and passes again after its interval.
    assert waits == [INTERVAL, INTERVAL]
    assert watch._finished == 0
    assert watch._halt is not None and watch._halt.startswith("the pass raised KeyError, ")
    lines = err.getvalue().splitlines()
    assert lines and all(line.startswith("| ") for line in lines)
    assert "KeyError" in lines[-1]


# The alarm


class Pages:
    def __init__(self) -> None:
        self.sent: list[object] = []

    def __call__(self, alarm: object) -> None:
        self.sent.append(alarm)


def test_the_alarm_pages_once_no_pass_has_finished_for_6_minutes() -> None:
    pages = Pages()
    watch = SyncWatch(pages, "ithildin-execution-1", "restart it")
    watch.tick(0.0)
    watch.tick(ALARM_AFTER - 0.001)
    assert pages.sent == []
    watch.tick(ALARM_AFTER)
    (alarm,) = pages.sent
    assert alarm.cause == f"{SYNC_LATE.cause}:ithildin-execution-1"  # type: ignore[attr-defined]
    assert alarm.reason.startswith(  # type: ignore[attr-defined]
        "execution's sync thread on ithildin-execution-1 has finished no pass for 6 minutes. "
        "No pass has ended, so the thread may have died or be stuck in one call. "
    )
    assert alarm.reason.endswith("The owner's step: restart it")  # type: ignore[attr-defined]
    # It is sent again each minute while no pass finishes, and not between.
    watch.tick(ALARM_AFTER + 59)
    assert len(pages.sent) == 1
    watch.tick(ALARM_AFTER + 60)
    assert len(pages.sent) == 2


def test_the_alarm_names_the_last_halt_and_stops_once_a_pass_finishes() -> None:
    pages = Pages()
    watch = SyncWatch(pages, "two", "step")
    watch.tick(0.0)
    watch.halted("the broker's fills did not come whole")
    watch.tick(ALARM_AFTER)
    (alarm,) = pages.sent
    assert "The last pass halted: the broker's fills did not come whole. " in alarm.reason  # type: ignore[attr-defined]
    watch.finished()
    for now in (ALARM_AFTER + 60, ALARM_AFTER + 120, 2 * ALARM_AFTER - 0.001):
        watch.tick(now)
    assert len(pages.sent) == 1
    # Counting starts again from the tick that saw the finish.
    watch.tick(ALARM_AFTER + 60 + ALARM_AFTER)
    assert len(pages.sent) == 2


def test_the_alarm_waits_longer_than_an_interval_and_a_pass_at_its_limit() -> None:
    """A thread that passes each interval, each pass at its limit, never pages."""
    pages = Pages()
    watch = SyncWatch(pages, "one", "step")
    now = 0.0
    watch.tick(now)
    for _ in range(20):
        # A tick each second through one interval and one pass at its limit, then the finish.
        for _ in range(int(INTERVAL + PASS_LIMIT.total_seconds())):
            now += 1
            watch.tick(now)
        watch.finished()
    assert pages.sent == []


def test_two_instances_page_apart() -> None:
    pages = Pages()
    one, two = SyncWatch(pages, "one", "step"), SyncWatch(pages, "two", "step")
    for watch in (one, two):
        watch.tick(0.0)
        watch.tick(ALARM_AFTER)
    causes = [a.cause for a in pages.sent]  # type: ignore[attr-defined]
    assert causes == [f"{SYNC_LATE.cause}:one", f"{SYNC_LATE.cause}:two"]


# The thread


def test_the_thread_passes_each_interval_until_the_process_ends() -> None:
    passes: list[int] = []
    waits: list[float] = []
    watch = SyncWatch(lambda alarm: pytest.fail(alarm.reason), "one", "step")

    def wait(seconds: float) -> bool:
        waits.append(seconds)
        return len(waits) == 3

    SyncThread(lambda e: passes.append(1) or "quiet", watch, wait=wait, ending=lambda: False).run()
    assert len(passes) == 3 and waits == [INTERVAL] * 3
    assert watch._finished == 3


def test_a_stored_send_result_wakes_the_thread_and_no_other_does() -> None:
    from ithildinruntime.runtime import execution_worker

    worker = execution_worker.ExecutionWorker.__new__(execution_worker.ExecutionWorker)
    import threading

    worker._wake = threading.Event()
    worker._stored("recover", DECIDED)
    assert not worker._wake.is_set()
    worker._stored(SEND_STAGE, DECIDED)
    assert worker._wake.is_set()


def test_beside_carries_the_ticker_and_the_word_on_a_result() -> None:
    ticks: list[float] = []
    stored: list[tuple[str, datetime]] = []
    beside = Beside(tick=ticks.append, stored=lambda stage, at: stored.append((stage, at)))
    beside.tick(1.5)
    beside.stored(SEND_STAGE, DECIDED)
    assert ticks == [1.5] and stored == [(SEND_STAGE, DECIDED)]
