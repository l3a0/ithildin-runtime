"""#237: the handler a receive loop keeps for a control blob, and its wait on a held lease.

Each case runs a real `ReceiveLoop` over a stub queue, with a stand-in kept
handler that a case scripts, so the loop's rules are read one at a time. The
kill switch's own pass is `tests/test_kill_switch.py`'s.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta

import pytest

from ithildinruntime.core import EventKind, Halt, Kind, Overdue, Waiting, result_key
from ithildinruntime.runtime.deployment import STOP_ROUTE, SWITCH_ROUTE
from ithildinruntime.runtime.loop import Hears, Item, Kept, ReceiveLoop, Table
from tests.support.queues import (
    DEPLOYMENT,
    FIRST,
    RUN,
    TABLE,
    Alarms,
    Calls,
    Folder,
    StubQueue,
    SystemTimer,
    handlers,
    loop,
    plan,
    storage,
)

KEY = "accounts/a-1/switch.json"
LEASE = "leases/accounts/a-1.json"
FAILED = Kind("execution.switch-not-done", "Alarms on the order path", "The kill switch")
HELD = Kind("execution.lease-held-long", "Alarms on leases and takeover", "The kill switch")
LATE = Kind("execution.switch-cancel-late", "Alarms on the order path", "A cancel")
WITH_KEPT = Table(
    stages=TABLE.stages,
    # Execution's own ending, which every account's switch shares, and the run's stop's,
    # which an account's loss stop shares, so the handler's exact key check is what
    # keeps another account's pull from running it.
    hears=(
        *TABLE.hears,
        Hears("alpha", EventKind.CREATED, SWITCH_ROUTE),
        Hears("alpha", EventKind.CREATED, STOP_ROUTE),
    ),
    strategies=TABLE.strategies,
)
TAKEN = datetime(2026, 11, 29, 20, 40, tzinfo=UTC)


class Script:
    """A kept handler that gives each answer in turn, and the last one for ever after."""

    def __init__(self, *answers: object) -> None:
        self.answers = list(answers)
        self.calls = 0
        self.lock = threading.Lock()
        self.gate: threading.Event | None = None

    def __call__(self, report) -> bool:
        if self.gate is not None:
            assert self.gate.wait(10)
        with self.lock:
            self.calls += 1
            answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        report()
        if isinstance(answer, BaseException):
            raise answer
        return answer  # type: ignore[return-value]


def waiting(taken: datetime | None, held_for: float, holder: str = "the send of decision 1"):
    seen = None if taken is None else taken + timedelta(seconds=held_for)
    return Waiting("the lease is held", key=LEASE, holder=holder, taken=taken, seen=seen)


def made_loop(tmp_path, script, *, queue=None, alpha=None, pool_size=4, **limits):
    folder = Folder(tmp_path / "store", tmp_path / "queues")
    alarms = Alarms()
    store = storage(folder.store(announce=False), alarms)
    the_plan = plan(limits.pop("decisions", 1))
    by_stage = handlers(store, the_plan, Calls())
    if alpha is not None:
        by_stage["alpha"] = alpha
    kept = Kept(
        key=KEY,
        handler=script,
        failed=FAILED,
        held=HELD,
        overdue=limits.pop("overdue", LATE),
        held_after=limits.pop("held_after", 70.0),
        again_after=limits.pop("again_after", 0.05),
        wake_after=limits.pop("wake_after", 0.05),
    )
    queue = queue or StubQueue()
    beat = limits.pop("beat", lambda: None)
    made = ReceiveLoop(
        worker="alpha-1",
        component="alpha",
        table=WITH_KEPT,
        plan=the_plan,
        queue=queue,
        storage=store,
        bucket=folder.bucket,
        handlers={"alpha": by_stage["alpha"]},
        alerts=alarms,
        timer=limits.pop("timer", None) or SystemTimer(),
        beat=beat,
        pool_size=pool_size,
        kept=kept,
        tick=limits.pop("tick", 0.01),
        extend_every=limits.pop("extend_every", 0.05),
        stop_timeout=limits.pop("stop_timeout", 2.0),
        **limits,
    )
    return made, queue, alarms, store, the_plan


def in_thread(made: ReceiveLoop) -> tuple[threading.Thread, list[BaseException]]:
    failures: list[BaseException] = []

    def run() -> None:
        try:
            made.run()
        except BaseException as error:  # noqa: BLE001 - the test reads it
            failures.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, failures


def until(check, timeout: float = 10.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.01)
    return False


def stopped(made: ReceiveLoop, thread: threading.Thread, failures: list) -> None:
    made.stop()
    thread.join(10)
    assert not thread.is_alive() and failures == []


# #150 item 2: a start before the run's stop runs the kept handler, serving a pull made while down


def test_every_start_runs_the_kept_handler_once_with_no_event(tmp_path) -> None:
    script = Script(True)
    made, queue, alarms, *_ = made_loop(tmp_path, script)
    thread, failures = in_thread(made)
    assert until(lambda: script.calls == 1)
    time.sleep(0.2)
    stopped(made, thread, failures)
    # Done with nothing owed, so it is not run again on a clock.
    assert script.calls == 1 and alarms.reasons == []


def test_a_start_runs_the_kept_handler_before_its_first_full_check_returns(tmp_path) -> None:
    """A first full check slowed by the store holds back no start's pass of the switch."""
    script = Script(True)
    made, *_ = made_loop(tmp_path, script)
    held = threading.Event()
    checking = threading.Event()
    real = made._ready_items

    def slow(*args, **kwargs):
        checking.set()
        # Longer than the test's own wait, so a failure is the test's assertion alone.
        assert held.wait(30)
        return real(*args, **kwargs)

    made._ready_items = slow  # type: ignore[method-assign]
    thread, failures = in_thread(made)
    try:
        assert until(checking.is_set)
        # The first full check is still out, and the kept handler has already run.
        assert until(lambda: script.calls == 1)
    finally:
        held.set()
        stopped(made, thread, failures)


def test_a_pool_that_keeps_a_handler_holds_one_more(tmp_path) -> None:
    with pytest.raises(ValueError, match="one more for the stages"):
        made_loop(tmp_path, Script(True), pool_size=1)


# An event of the key is held until the work is done


def test_an_event_of_the_key_runs_it_and_is_deleted_only_once_it_is_done(tmp_path) -> None:
    script = Script(True, False, False, True)
    made, queue, alarms, *_ = made_loop(tmp_path, script)
    thread, failures = in_thread(made)
    assert until(lambda: script.calls == 1)
    queue.put(KEY)
    assert until(lambda: script.calls >= 2)
    assert queue.done_keys == []
    assert until(lambda: queue.done_keys == [KEY])
    stopped(made, thread, failures)
    assert script.calls == 4 and queue.released == []


def test_an_event_while_it_runs_runs_it_again_before_its_message_goes(tmp_path) -> None:
    script = Script(True)
    script.gate = threading.Event()
    made, queue, alarms, *_ = made_loop(tmp_path, script)
    thread, failures = in_thread(made)
    # The start's run is held open while a new pull's event arrives.
    queue.put(KEY)
    kept = made._kept_run
    assert kept is not None and until(lambda: kept.again)
    script.gate.set()
    assert until(lambda: queue.done_keys == [KEY])
    stopped(made, thread, failures)
    assert script.calls == 2


# #237 items 1 to 3: a wait takes no handler, holds its message and wakes on the ticker


def test_a_wait_holds_its_message_extends_it_and_is_tried_again_on_the_ticker(tmp_path) -> None:
    script = Script(*[waiting(TAKEN, 1)] * 6, True)
    made, queue, alarms, *_ = made_loop(tmp_path, script)
    thread, failures = in_thread(made)
    assert until(lambda: script.calls == 1)
    queue.put(KEY)
    assert until(lambda: KEY in queue.extended)
    assert queue.done_keys == []
    assert until(lambda: queue.done_keys == [KEY])
    stopped(made, thread, failures)
    assert script.calls == 7 and alarms.reasons == []


def test_a_wait_takes_no_handler_the_stages_use(tmp_path) -> None:
    """Item 2: with a pool of two, one handler serves the stages whatever the kept one does."""
    script = Script(waiting(TAKEN, 1))
    made, queue, alarms, store, the_plan = made_loop(tmp_path, script, pool_size=2)
    thread, failures = in_thread(made)
    assert until(lambda: script.calls >= 2)
    assert made._free() == 1
    feed = handlers(store, the_plan, Calls())["feed"]
    store.put_result(
        result_key(DEPLOYMENT, RUN, FIRST, "feed"), feed(Item(FIRST, "feed"), lambda: None)
    )
    queue.put(result_key(DEPLOYMENT, RUN, FIRST, "feed"))
    alpha = result_key(DEPLOYMENT, RUN, FIRST, "alpha")
    assert until(lambda: store.exists(alpha))
    stopped(made, thread, failures)


def test_its_event_is_received_while_every_stage_handler_is_busy(tmp_path) -> None:
    release = threading.Event()
    running = threading.Event()

    def alpha(item, report):
        running.set()
        while not release.wait(0.02):
            report()
        raise Halt("the stand-in ends")

    script = Script(True)
    made, queue, alarms, store, the_plan = made_loop(tmp_path, script, alpha=alpha, pool_size=2)
    feed = handlers(store, the_plan, Calls())["feed"]
    store.put_result(
        result_key(DEPLOYMENT, RUN, FIRST, "feed"), feed(Item(FIRST, "feed"), lambda: None)
    )
    thread, failures = in_thread(made)
    assert until(running.is_set)
    assert made._free() == 0
    queue.put(KEY)
    assert until(lambda: queue.done_keys == [KEY])
    assert script.calls == 2
    release.set()
    stopped(made, thread, failures)


# #237 item 6: a holder past 70 seconds alarms once for each `taken`, with the holder named


def test_a_holder_past_the_bound_alarms_once_for_each_taken(tmp_path) -> None:
    later = TAKEN + timedelta(minutes=5)
    script = Script(
        waiting(TAKEN, 60),
        waiting(TAKEN, 71),
        waiting(TAKEN, 75),
        waiting(TAKEN, 90),
        waiting(later, 71, "the takeover of decision 2"),
        waiting(later, 80, "the takeover of decision 2"),
        True,
    )
    made, queue, alarms, *_ = made_loop(tmp_path, script)
    thread, failures = in_thread(made)
    assert until(lambda: script.calls == 7)
    stopped(made, thread, failures)
    assert [alarm.cause.split(":", 1)[0] for alarm in alarms.alarms] == [HELD.cause] * 2
    first, second = alarms.alarms
    assert "held by the send of decision 1 for 71 seconds" in first.reason
    assert TAKEN.isoformat() in first.reason and LEASE in first.reason
    assert "held by the takeover of decision 2 for 71 seconds" in second.reason
    assert first.cause != second.cause


def test_a_wait_from_a_lost_race_counts_toward_no_bound(tmp_path) -> None:
    script = Script(*[waiting(None, 0)] * 5, True)
    made, queue, alarms, *_ = made_loop(tmp_path, script, held_after=0.0)
    thread, failures = in_thread(made)
    assert until(lambda: script.calls == 6)
    stopped(made, thread, failures)
    assert alarms.alarms == []


def test_a_restart_alarms_again_on_a_holder_still_past_the_bound(tmp_path) -> None:
    for _ in range(2):
        script = Script(waiting(TAKEN, 80))
        made, queue, alarms, *_ = made_loop(tmp_path, script)
        thread, failures = in_thread(made)
        assert until(lambda s=script: s.calls >= 3)
        stopped(made, thread, failures)
        assert len(alarms.alarms) == 1


# #237 item 5: anything but a held lease alarms, and the work is tried again


def test_a_run_that_fails_alarms_and_is_tried_again(tmp_path) -> None:
    script = Script(Halt("kill switch unreadable: AccessDenied"), True)
    made, queue, alarms, *_ = made_loop(tmp_path, script)
    thread, failures = in_thread(made)
    assert until(lambda: script.calls == 2)
    stopped(made, thread, failures)
    (alarm,) = alarms.alarms
    assert alarm.cause.startswith(f"{FAILED.cause}:{KEY}")
    assert "kill switch unreadable: AccessDenied" in alarm.reason


@pytest.mark.parametrize("fault", [None, "the broker's open orders could not be read"])
def test_an_overdue_run_pages_each_late_piece_apart_and_is_tried_again(tmp_path, fault) -> None:
    """#304 item 2: each late cancel pages under its own scope, beside the run's fault."""
    late = (("o-1", "the cancel of o-1 is late"), ("o-2", "the cancel of o-2 is late"))
    script = Script(Overdue(late, fault), True)
    made, queue, alarms, *_ = made_loop(tmp_path, script)
    thread, failures = in_thread(made)
    assert until(lambda: script.calls == 2)
    stopped(made, thread, failures)
    # The loop scopes every alarm by its component too, after the kept handler's scope.
    pages = {alarm.cause.removesuffix(":alpha"): alarm.reason for alarm in alarms.alarms}
    want = {f"{LATE.cause}:{KEY}:o-1", f"{LATE.cause}:{KEY}:o-2"}
    if fault is not None:
        want.add(f"{FAILED.cause}:{KEY}")
        assert fault in pages[f"{FAILED.cause}:{KEY}"]
    assert set(pages) == want
    assert "the cancel of o-1 is late" in pages[f"{LATE.cause}:{KEY}:o-1"]
    assert "o-2" not in pages[f"{LATE.cause}:{KEY}:o-1"]


def test_an_overdue_run_with_no_kind_of_its_own_pages_each_piece_as_a_failure(tmp_path) -> None:
    script = Script(Overdue((("o-1", "the cancel of o-1 is late"),)), True)
    made, queue, alarms, *_ = made_loop(tmp_path, script, overdue=None)
    thread, failures = in_thread(made)
    assert until(lambda: script.calls == 2)
    stopped(made, thread, failures)
    (alarm,) = alarms.alarms
    assert alarm.cause == f"{FAILED.cause}:{KEY}:o-1:alpha"


def test_a_stage_handler_that_raises_a_wait_halts_its_decision(tmp_path) -> None:
    def alpha(item, report):
        raise waiting(TAKEN, 1)

    made, queue, alarms, store, the_plan = made_loop(tmp_path, Script(True), alpha=alpha)
    feed = handlers(store, the_plan, Calls())["feed"]
    store.put_result(
        result_key(DEPLOYMENT, RUN, FIRST, "feed"), feed(Item(FIRST, "feed"), lambda: None)
    )
    thread, failures = in_thread(made)
    key = result_key(DEPLOYMENT, RUN, FIRST, "alpha")
    assert until(lambda: store.exists(key))
    stopped(made, thread, failures)
    halt = store.read_result(key, FIRST).halt
    assert halt is not None and "error it did not handle: Waiting" in halt.reason


# #237 item 7: a restart finds the waiting pull again


def test_a_stop_while_waiting_returns_its_message_and_a_restart_serves_the_pull(
    tmp_path,
) -> None:
    script = Script(waiting(TAKEN, 1))
    made, queue, alarms, *_ = made_loop(tmp_path, script)
    thread, failures = in_thread(made)
    queue.put(KEY)
    assert until(lambda: script.calls >= 3)
    stopped(made, thread, failures)
    assert queue.released == [KEY] and queue.done_keys == []
    # The restarted instance hears no event, since a named pipe drops one, and its start
    # runs the pass, which finds the lease free.
    again = Script(True)
    restarted, queue2, *_ = made_loop(tmp_path, again)
    thread, failures = in_thread(restarted)
    assert until(lambda: again.calls == 1)
    stopped(restarted, thread, failures)


# Round 1 of the review of PR #279: each case below failed under a mutant no test caught


@pytest.mark.parametrize("late", [True, False], ids=["a late piece", "a fault alone"])
def test_a_late_piece_found_while_waiting_pages_and_counts_toward_the_held_alarm(
    tmp_path, late
) -> None:
    """An overdue run that waited on a lease pages its late piece and the lease held too long.

    #327 item 1: one that names no late piece, only a fault met before the wait, counts
    toward the alarm on the lease the same way.
    """
    pieces = (("o-1", "the cancel of o-1 is late"),) if late else ()
    fault = None if late else "the kill switch's cancels are not done: a fault"
    script = Script(Overdue(pieces, fault, waiting(TAKEN, 71)), True)
    made, queue, alarms, *_ = made_loop(tmp_path, script)
    thread, failures = in_thread(made)
    assert until(lambda: script.calls == 2)
    stopped(made, thread, failures)
    pages = {alarm.cause.removesuffix(":alpha"): alarm.reason for alarm in alarms.alarms}
    first = f"{LATE.cause}:{KEY}:o-1" if late else f"{FAILED.cause}:{KEY}"
    assert set(pages) == {first, f"{HELD.cause}:{LEASE}:{TAKEN.isoformat()}"}


def test_a_holder_held_for_exactly_the_bound_does_not_alarm(tmp_path) -> None:
    """Ruling 3 on #237: the alarm fires once the lease has been held more than 70 seconds."""
    script = Script(waiting(TAKEN, 70), waiting(TAKEN + timedelta(minutes=1), 70.000001), True)
    made, queue, alarms, *_ = made_loop(tmp_path, script)
    thread, failures = in_thread(made)
    assert until(lambda: script.calls == 3)
    stopped(made, thread, failures)
    (alarm,) = alarms.alarms
    assert (TAKEN + timedelta(minutes=1)).isoformat() in alarm.reason


@pytest.mark.parametrize(
    "ends",
    ["wait", "late", "fault"],
    ids=["a wait", "a late piece with a wait", "a fault with a wait"],
)
def test_a_wait_comes_back_after_wake_after_and_not_again_after(tmp_path, ends) -> None:
    """A late piece, or a fault with no late piece, found while the run waits on a lease reruns
    as the wait does.

    #327 item 1: the fault pages once, under the key's scope, as a halt's does.
    """
    wait = waiting(TAKEN, 1)
    fault = "the kill switch's cancels are not done: a fault met before the wait"
    first = {
        "wait": wait,
        "late": Overdue((("o-1", "the cancel of o-1 is late"),), None, wait),
        "fault": Overdue((), fault, wait),
    }[ends]
    script = Script(first, True)
    made, queue, alarms, *_ = made_loop(tmp_path, script, wake_after=0.05, again_after=30.0)
    thread, failures = in_thread(made)
    assert until(lambda: script.calls == 2, timeout=5.0)
    stopped(made, thread, failures)
    if ends == "fault":
        (alarm,) = alarms.alarms
        assert alarm.cause.removesuffix(":alpha") == f"{FAILED.cause}:{KEY}"
        assert fault in alarm.reason


@pytest.mark.parametrize(
    "first",
    [False, Halt("a fault"), Overdue((("o-1", "the cancel of o-1 is late"),))],
    ids=["not done", "a fault", "a late piece"],
)
def test_a_run_that_is_not_done_comes_back_after_again_after(tmp_path, first) -> None:
    """A run not done, one that fails and one with a late piece all rerun after `again_after`."""
    script = Script(first, True)
    made, queue, alarms, *_ = made_loop(tmp_path, script, wake_after=30.0, again_after=0.05)
    thread, failures = in_thread(made)
    assert until(lambda: script.calls == 2, timeout=5.0)
    stopped(made, thread, failures)


def test_a_kept_run_that_stops_reporting_stops_the_heartbeat(tmp_path) -> None:
    beats: list[float] = []
    script = Script(True)
    script.gate = threading.Event()
    made, queue, alarms, *_ = made_loop(
        tmp_path, script, beat=lambda: beats.append(time.monotonic()), heartbeat_limit=0.2
    )
    thread, failures = in_thread(made)
    time.sleep(0.6)
    # The start's run has reported nothing past the limit, so nothing beat since.
    last = beats[-1] if beats else 0.0
    time.sleep(0.4)
    assert (beats[-1] if beats else 0.0) == last
    script.gate.set()
    assert until(lambda: len(beats) > 0 and beats[-1] > last)
    stopped(made, thread, failures)


def test_a_stop_after_an_event_came_during_a_run_returns_that_event(tmp_path) -> None:
    script = Script(True)
    script.gate = threading.Event()
    made, queue, alarms, *_ = made_loop(tmp_path, script)
    thread, failures = in_thread(made)
    queue.put(KEY)
    kept = made._kept_run
    assert kept is not None and until(lambda: kept.again)
    made.stop()
    # The run then ends done, but the event came after it read the switch, so it is owed.
    script.gate.set()
    thread.join(10)
    assert not thread.is_alive() and failures == []
    assert queue.released == [KEY] and queue.done_keys == []


def test_a_loop_that_keeps_no_handler_receives_again_as_soon_as_a_handler_frees(tmp_path) -> None:
    """Only a loop that keeps a handler waits a tick after a receive that fills its pool."""
    folder = Folder(tmp_path / "store", tmp_path / "queues")
    alarms = Alarms()
    store = storage(folder.store(announce=False), alarms)
    the_plan = plan(2)
    real = handlers(store, the_plan, Calls())
    queue = StubQueue()
    made = loop(
        "alpha",
        the_plan=the_plan,
        queue=queue,
        store=store,
        bucket=folder.bucket,
        alarms=alarms,
        handlers_by_stage={"alpha": real["alpha"]},
        pool_size=1,
        tick=3.0,
    )
    thread, failures = in_thread(made)
    assert made.wait_started(10)
    feed = real["feed"]
    for n in range(2):
        at = FIRST + timedelta(minutes=n)
        key = result_key(DEPLOYMENT, RUN, at, "feed")
        store.put_result(key, feed(Item(at, "feed"), lambda: None))
        queue.put(key)
        alpha = result_key(DEPLOYMENT, RUN, at, "alpha")
        start = time.monotonic()
        assert until(lambda a=alpha: store.exists(a), timeout=10)
        # Each is served well inside the 3-second tick.
        assert time.monotonic() - start < 2.0
    stopped(made, thread, failures)


# #312 item 2: a queue that refuses the kept slot's receives ends the loop while the stages are busy


def test_a_queue_that_refuses_the_kept_slot_past_the_bound_ends_the_loop_while_the_stages_are_busy(
    tmp_path,
) -> None:
    """The kept slot asks the queue while the one stage handler is busy, so its refusals count.

    A refused receive there is a worker that cannot hear the kill switch's
    event, so after `deaf_after` of refusals the loop stops receiving, alarms
    and ends, without waiting for the stage handler to free. The count starts
    at the first refusal since the queue last answered, here reading 0, and ends the
    loop only once the refusals last longer than the bound.
    """
    from ithildinruntime.core import QueueUnavailable
    from ithildinruntime.runtime.loop import LoopFailed
    from tests.test_receive_loop import CountedQueue, HeldClock

    release = threading.Event()
    busy = threading.Event()

    def alpha(item, report):
        busy.set()
        while not release.wait(0.02):
            report()
        raise Halt("the stand-in ends")

    clock = HeldClock()
    queue = CountedQueue(clock)
    queue.error = QueueUnavailable("AccessDenied: the role may not receive")
    made, queue, alarms, store, the_plan = made_loop(
        tmp_path, Script(True), queue=queue, alpha=alpha, pool_size=2, deaf_after=0.3, timer=clock
    )
    feed = handlers(store, the_plan, Calls())["feed"]
    store.put_result(
        result_key(DEPLOYMENT, RUN, FIRST, "feed"), feed(Item(FIRST, "feed"), lambda: None)
    )

    def two_more_receives() -> None:
        # The second receive starting shows the loop dealt with the first.
        asked = queue.received
        assert until(lambda: queue.received >= asked + 2 or not thread.is_alive())

    def stopped_receiving() -> list[str]:
        return [reason for reason in alarms.reasons if "stopped receiving" in reason]

    thread, failures = in_thread(made)
    try:
        assert until(busy.is_set)
        assert made._free() == 0
        # Refused at reading 0, once the pool has filled.
        two_more_receives()
        # Refused for exactly the bound, so the loop goes on.
        clock.at = 0.3
        two_more_receives()
        assert thread.is_alive() and stopped_receiving() == []
        # Refused for longer than the bound, with the stage handler still busy.
        clock.at = 0.31
        assert until(lambda: bool(stopped_receiving()))
        assert not release.is_set() and made._running
        (reason,) = stopped_receiving()
        assert "refused every receive" in reason and "AccessDenied" in reason
    finally:
        # The held clock never runs the stop timeout out, so the drain waits for
        # it, and a loop a failing case leaves receiving is stopped.
        release.set()
        made.stop()
    thread.join(10)
    assert not thread.is_alive()
    assert len(failures) == 1 and isinstance(failures[0], LoopFailed)
    assert not [reason for reason in alarms.reasons if "answered no receive" in reason]


def test_a_refill_of_the_stage_handlers_starts_no_count_afresh_on_a_kept_loop(tmp_path) -> None:
    """A backlog that refills the one stage handler within the bound does not hold the end back.

    The queue refuses every receive from reading 0. At 0.2 decision 0 ends and
    decision 1 fills the stage handler again. The kept slot was asking all the
    while, so the count that ends the loop runs on from reading 0. At 0.3 the
    refusals have lasted exactly the bound and the loop goes on. At 0.31 they
    pass it, and the loop stops receiving with decision 1 still busy. Both
    counts start at the same refusal, so the alarm that the queue has answered
    nothing never goes out.
    """
    from ithildinruntime.core import QueueUnavailable
    from ithildinruntime.runtime.loop import LoopFailed
    from tests.test_receive_loop import CountedQueue, HeldClock

    gates = [threading.Event(), threading.Event()]
    started: list[datetime] = []

    def alpha(item, report):
        started.append(item.decision_at)
        gate = gates[int((item.decision_at - FIRST) / timedelta(minutes=1))]
        while not gate.wait(0.02):
            report()
        raise Halt("the stand-in ends")

    clock = HeldClock()
    queue = CountedQueue(clock)
    queue.error = QueueUnavailable("ServiceUnavailable: the queue is down")
    made, queue, alarms, store, the_plan = made_loop(
        tmp_path,
        Script(True),
        queue=queue,
        alpha=alpha,
        pool_size=2,
        deaf_after=0.3,
        timer=clock,
        decisions=2,
    )
    feed = handlers(store, the_plan, Calls())["feed"]

    def feed_one(n: int) -> None:
        at = the_plan.decisions[n].at
        store.put_result(
            result_key(DEPLOYMENT, RUN, at, "feed"), feed(Item(at, "feed"), lambda: None)
        )

    def two_more_receives() -> None:
        # The second receive starting shows the loop dealt with the first,
        # which was asked after everything the case did before.
        asked = queue.received
        assert until(lambda: queue.received >= asked + 2 or not thread.is_alive())

    def said(words: str) -> list[str]:
        return [reason for reason in alarms.reasons if words in reason]

    feed_one(0)
    thread, failures = in_thread(made)
    try:
        assert until(lambda: len(started) == 1)
        two_more_receives()
        clock.at = 0.2
        two_more_receives()
        # Decision 0 ends, and the check after it starts decision 1.
        feed_one(1)
        gates[0].set()
        assert until(lambda: len(started) == 2)
        two_more_receives()
        clock.at = 0.3
        two_more_receives()
        assert thread.is_alive() and said("stopped receiving") == []
        clock.at = 0.31
        assert until(lambda: bool(said("stopped receiving")))
        assert not gates[1].is_set() and made._running
    finally:
        # The held clock never runs the stop timeout out, so the drain waits for
        # them, and a loop a failing case leaves receiving is stopped.
        for gate in gates:
            gate.set()
        made.stop()
    thread.join(10)
    assert not thread.is_alive()
    assert len(failures) == 1 and isinstance(failures[0], LoopFailed)
    assert said("answered no receive") == []


def test_another_accounts_switch_or_a_loss_stop_only_wakes_the_loop(tmp_path) -> None:
    """A route matches the end of a key, so these reach execution and run nothing."""
    script = Script(True)
    made, queue, _alarms, *_ = made_loop(tmp_path, script)
    thread, failures = in_thread(made)
    assert until(lambda: script.calls == 1)
    others = ("accounts/a-2/switch.json", "accounts/a-1/stop.json", "x/a-1/switch.json")
    for key in others:
        queue.put(key)
    assert until(lambda: all(key in queue.done_keys for key in others))
    time.sleep(0.3)
    stopped(made, thread, failures)
    assert script.calls == 1
