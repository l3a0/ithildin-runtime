"""#304 item 5: the kill switch's pull, served across two execution instances that share a queue.

Each case runs the real pass, `execution/switch.py`'s `KillSwitch`, as the
handler a real `ReceiveLoop` keeps, over the simulated broker, with a pair the
send stage left resting. The loops share one `SharedQueue`, which hides a
message it hands out, shows it again when a loop's drain returns it, and moves
it to a dead-letter list after a set number of receives, as SQS does. The
queue is a model of SQS that this repository wrote, so these cases hold the
loop and the pass, and the queue suite holds the SQS adapter itself. Every
figure is made up.

docs/design.md's `### Rule 10: the kill switch is a blob` states the bound
these cases drill: how long a pull waits when the instance that heard it stops
receiving, and what serves it then. The last case pins the bound's figures to
the code's defaults.
"""

from __future__ import annotations

import threading
import time
from datetime import timedelta

import pytest

from ithildinruntime.core import EventKind, Halt, Retry, kill_switch_key, order_id, result_key
from ithildinruntime.execution.switch import KillSwitch
from ithildinruntime.journal import SwitchDoneEntry, record_of
from ithildinruntime.runtime.loop import Hears, Item, Kept, ReceiveLoop, Table, receive
from tests.support.queues import (
    DEPLOYMENT as LOOP_DEPLOYMENT,
)
from tests.support.queues import (
    FIRST as LOOP_FIRST,
)
from tests.support.queues import (
    RUN as LOOP_RUN,
)
from tests.support.queues import (
    TABLE,
    Alarms,
    Calls,
    Folder,
    Refusing,
    SharedDoor,
    SharedQueue,
    SystemTimer,
    handlers,
    plan,
    storage,
)
from tests.support.send_world import CHAN, SendWorld
from tests.support.sim_world import ACCOUNT, DEPLOYMENT, FULL, GLD, USO, after, close_of

DAYS = [FULL, after(FULL)]
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(DAYS)}, USO: {day: 20 for day in DAYS}}
PAIR = {CHAN: {GLD: 3, USO: -5}}
DECIDED = close_of(after(FULL)) - timedelta(minutes=20)
FIRST, SECOND = order_id(CHAN, DECIDED, 1), order_id(CHAN, DECIDED, 2)
KEY = kill_switch_key(ACCOUNT)
WITH_SWITCH = Table(
    stages=TABLE.stages,
    hears=(*TABLE.hears, Hears("alpha", EventKind.CREATED, "/sim-1/switch.json")),
    strategies=TABLE.strategies,
)
# How long a pull may wait, in these cases, once the instance holding it stops receiving: the
# other instance's receive and one pass, at the cases' own short intervals, with room to spare.
BOUND = 5.0


class Counted:
    """A kept handler that counts its runs, around the real pass."""

    def __init__(self, switch: KillSwitch) -> None:
        self.switch = switch
        self.calls = 0

    def __call__(self, report) -> bool:
        self.calls += 1
        return self.switch(report)


def resting() -> SendWorld:
    made = SendWorld(CLOSES)
    made.ready(DECIDED, PAIR)
    assert made.send_stage().halt is None
    assert made.states() == {FIRST: "Acknowledged", SECOND: "Acknowledged"}
    return made


def the_switch(made: SendWorld, account, brokers) -> Counted:
    return Counted(
        KillSwitch(
            account,
            brokers,
            made.store,  # type: ignore[arg-type]
            made.storage(),
            made.clock,  # type: ignore[arg-type]
            decisions=(DECIDED,),
            deployment=DEPLOYMENT,
            run=made.run,
            release=made.release,
            config_hashes=dict(made.hashes),
        )
    )


def instance(root, name: str, door: SharedDoor, kept, *, alpha=None, refusing=(), stop_timeout=2.0):
    """One instance's receive loop over its own folder, with the kept pass and the shared queue.

    `alpha`, where given, is the instance's one stage handler, whose decision
    is ready from the start. `refusing` names keys its store will not create.
    `stop_timeout` is how long its drain waits for its stage handlers.
    """
    folder = Folder(root / name / "store", root / name / "queues")
    alarms = Alarms()
    store = Refusing(folder.store(announce=False), creates=refusing)
    stored = storage(store, alarms)
    # A write the store refuses gives up within a fifth of a second, as the loop's own cases do.
    stored._retry = Retry(timedelta(seconds=0.2), 0.05, 0.05)
    the_plan = plan(1)
    by_stage = handlers(stored, the_plan, Calls())
    if alpha is not None:
        feed = by_stage["feed"]
        stored.put_result(
            result_key(LOOP_DEPLOYMENT, LOOP_RUN, LOOP_FIRST, "feed"),
            feed(Item(LOOP_FIRST, "feed"), lambda: None),
        )
        by_stage["alpha"] = alpha
    made = ReceiveLoop(
        worker=f"execution-{name}",
        component="alpha",
        table=WITH_SWITCH,
        plan=the_plan,
        queue=door,
        storage=stored,
        bucket=folder.bucket,
        handlers={"alpha": by_stage["alpha"]},
        alerts=alarms,
        timer=SystemTimer(),
        beat=lambda: None,
        pool_size=4,
        kept=Kept(key=KEY, handler=kept, failed=_kind("failed"), held=_kind("held")),
        tick=0.01,
        extend_every=0.05,
        stop_timeout=stop_timeout,
    )
    return made, alarms, store


def _kind(name: str):
    from ithildinruntime.core import Kind

    return Kind(f"execution.drill-{name}", "Alarms on the order path", "The kill switch")


def running(made: ReceiveLoop) -> tuple[threading.Thread, list[BaseException]]:
    failures: list[BaseException] = []

    def run() -> None:
        try:
            made.run()
        except BaseException as error:  # noqa: BLE001 - the case reads it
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


def done_entries(made: SendWorld) -> list[SwitchDoneEntry]:
    found = [record_of(entry) for entry in made.account._held().journal.read()]
    return [entry for entry in found if isinstance(entry, SwitchDoneEntry)]


def test_a_pull_held_by_an_instance_that_stops_receiving_is_served_by_the_other(tmp_path) -> None:
    """One instance fails a plan's item while it holds the pull, and the other serves the pull.

    Instance A hears the pull and cannot serve it, since it has no broker. Its
    plan's item then halts with a halt its store will not take, so A holds that
    halt, stops receiving and drains, returning the pull's message at once.
    Instance B, which the queue kept from the message while A held it, then
    serves the pull inside the bound.
    """
    made = resting()
    # A message the drain did not return shows again only after 30 seconds, far past the bound,
    # so only the drain's return lets B serve the pull in time.
    queue = SharedQueue(visibility=30.0)
    door_a, door_b = queue.consumer(), queue.consumer()
    door_b.open.clear()
    started, gate = threading.Event(), threading.Event()

    def alpha(item, report):
        started.set()
        assert gate.wait(10)
        raise Halt("the drill fails this plan's item")

    held_halt = result_key(LOOP_DEPLOYMENT, LOOP_RUN, LOOP_FIRST, "alpha")
    switch_a = the_switch(made, made.account, Halt("instance A has no broker in this drill"))
    a, alarms_a, store_a = instance(
        tmp_path, "a", door_a, switch_a, alpha=alpha, refusing=(held_halt,)
    )
    switch_b = the_switch(made, made.fresh_account(), lambda at: made.broker())
    b, alarms_b, _ = instance(tmp_path, "b", door_b, switch_b)
    thread_a, failures_a = running(a)
    thread_b, failures_b = running(b)
    # Each instance runs the pass once at its start, with no switch pulled yet.
    assert until(lambda: started.is_set() and switch_a.calls == 1 and switch_b.calls == 1)

    made.store.put(KEY, b'{"pulled": "drill"}')
    queue.put(KEY)
    assert until(lambda: switch_a.calls >= 2)
    assert until(lambda: any("has no broker" in reason for reason in alarms_a.reasons))
    # While A holds the pull, B receives nothing of it. The kept handler's own cases in
    # tests/test_kept_handler.py hold that A extends the message while it holds it.
    door_b.open.set()
    time.sleep(0.3)
    assert switch_b.calls == 1
    assert done_entries(made) == []

    gate.set()
    failed_at = time.monotonic()
    assert until(lambda: len(done_entries(made)) == 1, BOUND)
    served = time.monotonic() - failed_at
    assert served < BOUND
    assert switch_b.calls >= 2
    assert made.states() == {FIRST: "Cancelled", SECOND: "Cancelled"}
    assert until(lambda: KEY in queue.done_keys)
    # A still holds the halt its store would not take, so it stays alive.
    assert thread_a.is_alive()

    b.stop()
    thread_b.join(10)
    assert not thread_b.is_alive() and failures_b == []
    store_a.down = False
    a.stop()
    thread_a.join(10)
    assert not thread_a.is_alive()
    assert all(not isinstance(error, AssertionError) for error in failures_a)


def test_a_pull_drained_past_the_receive_count_is_served_only_by_a_start(tmp_path) -> None:
    """Three drains send the pull to the dead-letter queue, after which only a start serves it.

    This is case 4 of the bound: with the test environment's `max_receive_count`
    of 3, a pull whose instance drains three times leaves the queue, so no
    running instance receives it again, and the next start's own pass serves it.
    """
    made = resting()
    # A receive under way as a loop shuts down can take the message after the loop can no
    # longer return it, so it shows again only once its visibility runs out, as a crashed
    # instance's message does. A short visibility keeps that case quick here.
    queue = SharedQueue(visibility=0.5, max_receives=3)
    made.store.put(KEY, b'{"pulled": "drill"}')
    queue.put(KEY)
    starts = 0
    while not queue.dead:
        assert starts < 3, "the pull should leave the queue within three receives"
        starts += 1
        door = queue.consumer()
        switch_a = the_switch(made, made.account, Halt("instance A has no broker in this drill"))
        a, _, _ = instance(tmp_path, f"a{starts}", door, switch_a)
        thread, failures = running(a)
        # Each start's pass fails, and so does the event's where the queue still hands it
        # out, so the drain returns the message. A receive under way as the drain returns it
        # takes it once more, so one instance can spend two of the three receives.
        assert until(lambda ran=switch_a: ran.calls >= 2 or bool(queue.dead))
        a.stop()
        thread.join(10)
        assert not thread.is_alive()
        if not queue.dead:
            # One more receive moves a message taken three times to the dead-letter list.
            queue.consumer().receive(1)
    assert queue.dead == [KEY] and queue.held == []

    # No event of the pull is left to receive, so only the next start's own pass serves it.
    switch_b = the_switch(made, made.fresh_account(), lambda at: made.broker())
    b, _, _ = instance(tmp_path, "b", queue.consumer(), switch_b)
    thread_b, failures_b = running(b)
    assert until(lambda: len(done_entries(made)) == 1, BOUND)
    assert switch_b.calls == 1
    assert made.states() == {FIRST: "Cancelled", SECOND: "Cancelled"}
    b.stop()
    thread_b.join(10)
    assert not thread_b.is_alive() and failures_b == []


@pytest.mark.parametrize("pass_", ["fails", "hangs"])
def test_a_pull_leaves_a_drain_once_its_pass_is_done_or_capped_whatever_the_stop_timeout(
    tmp_path, monkeypatch, pass_: str
) -> None:
    """#580 item 8: a pull held by a stopping instance waits on its pass, never on a stage.

    Instance A holds the pull while its stage handler runs, as execution's send
    stage does while it looks up its own order, under a stop timeout far past the
    bound. Its pass either fails at once, or hangs past the kept handler's own
    drain cap, which the case shortens. Either way A's drain returns the pull's
    message while the stage still runs, so instance B serves it inside the bound.
    """
    monkeypatch.setattr(receive, "KEPT_DRAIN", 0.5)
    made = resting()
    queue = SharedQueue(visibility=30.0)
    door_a, door_b = queue.consumer(), queue.consumer()
    door_b.open.clear()
    started, gate, hold = threading.Event(), threading.Event(), threading.Event()

    def alpha(item, report):
        started.set()
        assert gate.wait(30)
        return None

    switch_a = the_switch(made, made.account, Halt("instance A has no broker in this drill"))

    def kept_a(report) -> bool:
        if switch_a.calls and pass_ == "hangs":
            switch_a.calls += 1
            hold.wait(30)
            raise Halt("the drill's pass hung")
        return switch_a(report)

    a, _, _ = instance(tmp_path, "a", door_a, kept_a, alpha=alpha, stop_timeout=60.0)
    switch_b = the_switch(made, made.fresh_account(), lambda at: made.broker())
    b, _, _ = instance(tmp_path, "b", door_b, switch_b)
    thread_a, failures_a = running(a)
    thread_b, failures_b = running(b)
    assert until(lambda: started.is_set() and switch_a.calls == 1 and switch_b.calls == 1)

    made.store.put(KEY, b'{"pulled": "drill"}')
    queue.put(KEY)
    assert until(lambda: switch_a.calls >= 2)
    door_b.open.set()
    stopped_at = time.monotonic()
    a.stop()
    assert until(lambda: len(done_entries(made)) == 1, BOUND)
    assert time.monotonic() - stopped_at < BOUND
    # A's stage still runs, so only the pass's own end returned the message.
    assert thread_a.is_alive() and not gate.is_set()
    assert made.states() == {FIRST: "Cancelled", SECOND: "Cancelled"}

    gate.set()
    hold.set()
    thread_a.join(10)
    b.stop()
    thread_b.join(10)
    assert not thread_a.is_alive() and not thread_b.is_alive()
    assert failures_a == [] and failures_b == []


def test_the_bounds_figures_are_the_codes_defaults() -> None:
    """Rule 10 quotes about 50 and about 80 seconds, which these defaults sum to.

    The 50 starts from the kill switch's own drain cap, which holds whatever stop
    timeout a loop takes, execution's included.
    """
    import dataclasses
    from pathlib import Path

    from ithildinruntime.adapters.sqs import LONGEST_WAIT
    from ithildinruntime.execution.retrying import STOP_TIMEOUT
    from ithildinruntime.runtime.deployment import Environment

    drain = receive.KEPT_DRAIN
    # Execution's loop waits far longer for its stages, and its pass's drain does not.
    assert drain < STOP_TIMEOUT
    visibility = {f.name: f.default for f in dataclasses.fields(Environment)}["visibility"]
    rerun = {f.name: f.default for f in dataclasses.fields(Kept)}
    assert (drain, LONGEST_WAIT, visibility) == (30.0, 20, 60)
    assert (rerun["again_after"], rerun["wake_after"]) == (10.0, 2.0)
    design = (Path(__file__).parents[1] / "docs" / "design.md").read_text()
    assert f"at most about {drain + LONGEST_WAIT:.0f} seconds" in design
    assert f"about {visibility + LONGEST_WAIT:.0f} where the instance died" in design
