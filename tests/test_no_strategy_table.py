"""#307: what each entry point does when a strategy file its deployment names does not load.

design.md's `### Strategies, schedules and decisions` says such a file stops every
worker's stages at the start, names the strategy and the file, halts new orders
only, and leaves execution serving cancels and the kill switch. These cases hold
each part.

1. The files' hashes, which the kill switch's blobs name when no table builds.
2. The table and the receive loop that run no stage and keep the switch's pass.
3. The drill the runbook's row names, which runs only here, because a release
   carries only strategy files CI has already loaded: a malformed file, new
   orders halted, a resting pair cancelled through that loop, and the file named.
4. Every worker's entry point, and the supervisor's, on such a file.

Every figure is made up.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ithildinruntime.core import (
    NO_BYTES,
    STRATEGIES,
    STRESS_MOVES,
    EventKind,
    Halt,
    Mode,
    build_plan,
    drill_faults_key,
    file_hashes,
    kill_switch_key,
    load_strategies,
    run_stop_key,
)
from ithildinruntime.core.budget import instance_share
from ithildinruntime.execution.alarms import RATE_LIMITED
from ithildinruntime.execution.switch import KillSwitch
from ithildinruntime.runtime import deployment, entry
from ithildinruntime.runtime.alarms import PLAN_UNRUN, STRATEGY_UNLOADED
from ithildinruntime.runtime.deployment import (
    ENVIRONMENTS,
    FROM_IMAGE,
    SWITCH_ROUTE,
    WORKERS,
    stage_table,
    switch_table,
)
from ithildinruntime.runtime.execution_worker import SwitchWorker
from ithildinruntime.runtime.loop import Hears, Kept, ReceiveLoop, Stage, Table, routes
from ithildinruntime.runtime.units import INSTANCES
from tests.support.queues import Alarms, Folder, SharedQueue, SystemTimer, plan, storage
from tests.support.send_world import CHAN, SendWorld
from tests.support.sim_world import ACCOUNT, DEPLOYMENT, FULL, GLD, USO, after, close_of
from tests.test_commands import FixedTimer, StandInClients, _settings_of

DRILL = "drill_rest"
SHADOW = replace(ENVIRONMENTS["shadow"], strategies_from=FROM_IMAGE)
# A file whose TOML no reader takes, which is what the drill breaks.
BROKEN = b'instruments = ["GLD"\n'


@pytest.fixture
def boot(tmp_path: Path) -> Path:
    made = tmp_path / "boot_id"
    made.write_text("0f3c9b8e-1d2a-4c5b-9e6f-7a8b9c0d1e2f\n")
    return made


@pytest.fixture
def broken(tmp_path: Path, monkeypatch) -> Path:
    """The strategy folder with shadow's drill file broken, which every builder of a table reads."""
    folder = tmp_path / "strategies"
    folder.mkdir()
    (folder / f"{DRILL}.toml").write_bytes(BROKEN)
    monkeypatch.setattr(deployment, "STRATEGIES", folder)
    return folder


# 1. The files' hashes


def test_a_files_hash_is_its_config_hash_and_no_bytes_where_it_cannot_be_read(tmp_path) -> None:
    (tmp_path / "bad.toml").write_bytes(BROKEN)
    names = [DRILL, "chan_bollinger"]
    found = file_hashes(STRATEGIES, names)
    assert found == {s.name: s.config_hash for s in load_strategies(STRATEGIES, names)}
    (tmp_path / "folder.toml").mkdir()
    found = file_hashes(tmp_path, ["bad", "missing", "folder", "Not A Name"])
    # A file that does not parse still has its bytes' hash, and one that is missing or
    # cannot be read, such as a folder, the hash of none.
    assert found == {
        "bad": hashlib.sha256(BROKEN).hexdigest(),
        "missing": NO_BYTES,
        "folder": NO_BYTES,
    }
    assert NO_BYTES == hashlib.sha256(b"").hexdigest()


# 2. The table and the loop with no stage


def test_executions_table_with_no_stage_hears_what_the_full_table_gives_it() -> None:
    full = stage_table(load_strategies(STRATEGIES, [DRILL]))
    alone = switch_table()
    assert alone.stages == () and alone.strategies == ()
    assert alone.hears == tuple(h for h in full.hears if h.component == "execution")
    assert [r.key for r in routes(alone, "shadow")] == ["/stop.json", SWITCH_ROUTE]


def test_a_table_with_stages_still_refuses_a_component_that_hears_and_runs_none() -> None:
    stages = (Stage("feed", "capturing"),)
    with pytest.raises(ValueError, match="execution hears a blob and runs no stage"):
        Table(stages=stages, hears=(Hears("execution", EventKind.CREATED, SWITCH_ROUTE),))


def _loop(tmp_path: Path, queue, kept: Kept | None, alarms: Alarms) -> ReceiveLoop:
    folder = Folder(tmp_path / "store", tmp_path / "queues")
    return ReceiveLoop(
        worker="execution@ci",
        component="execution",
        table=switch_table(),
        plan=plan(1),
        queue=queue,
        storage=storage(folder.store(announce=False), alarms),
        bucket=folder.bucket,
        handlers={},
        alerts=alarms,
        timer=SystemTimer(),
        beat=lambda: None,
        kept=kept,
        tick=0.01,
        extend_every=0.05,
        stop_timeout=2.0,
    )


def _running(made: ReceiveLoop) -> tuple[threading.Thread, list[BaseException]]:
    failures: list[BaseException] = []

    def run() -> None:
        try:
            made.run()
        except BaseException as error:  # noqa: BLE001 - the case reads it
            failures.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, failures


def _until(check, timeout: float = 10.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.01)
    return False


def test_a_loop_with_no_stage_and_no_kept_handler_is_refused(tmp_path) -> None:
    with pytest.raises(ValueError, match="execution runs no stage in the table"):
        _loop(tmp_path, SharedQueue().consumer(), None, Alarms())


def test_a_loop_with_no_stage_runs_its_kept_handler_and_deletes_every_other_event(
    tmp_path,
) -> None:
    """It runs the kept handler at its start and on its key's event, and nothing else."""
    from tests.test_kill_switch_drill import _kind

    calls: list[float] = []

    def handler(report) -> bool:
        calls.append(time.monotonic())
        return True

    key = kill_switch_key(ACCOUNT)
    queue = SharedQueue(visibility=30.0)
    kept = Kept(key=key, handler=handler, failed=_kind("failed"), held=_kind("held"))
    made = _loop(tmp_path, queue.consumer(), kept, Alarms())
    thread, failures = _running(made)
    assert _until(lambda: len(calls) == 1)
    # An event of a stage's result names nothing this loop runs, so it is deleted unrun.
    queue.put("runs/ci/2026-11-02/20261102T150000Z/alpha/result.json")
    queue.put(key)
    assert _until(lambda: len(calls) == 2)
    assert _until(lambda: len(queue.done_keys) == 2)
    made.stop()
    thread.join(10)
    assert not thread.is_alive() and failures == []
    assert len(calls) == 2


# 3. The drill: a malformed file, new orders halted, cancels served, the file named

DAYS = [FULL, after(FULL)]
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(DAYS)}, USO: {day: 20 for day in DAYS}}
DECIDED = close_of(after(FULL)) - timedelta(minutes=20)


def test_a_malformed_strategy_file_halts_new_orders_and_its_switch_still_cancels(
    tmp_path, broken
) -> None:
    """The runbook's drill: the file is named, no stage runs, and a pulled switch cancels."""
    from ithildinruntime.core import order_id
    from ithildinruntime.journal import SwitchDoneEntry, record_of

    with pytest.raises(Halt) as refused:
        deployment.what_runs(SHADOW).table()
    # The refusal names the strategy and its file, which every alarm below carries.
    assert f"strategy {DRILL}'s configuration strategies/{DRILL}.toml is not TOML" in str(
        refused.value
    )
    made = SendWorld(CLOSES)
    made.ready(DECIDED, {CHAN: {GLD: 3, USO: -5}})
    assert made.send_stage().halt is None
    first, second = order_id(CHAN, DECIDED, 1), order_id(CHAN, DECIDED, 2)
    assert made.states() == {first: "Acknowledged", second: "Acknowledged"}
    hashes = deployment.what_runs(SHADOW).hashes()
    assert hashes == {DRILL: hashlib.sha256(BROKEN).hexdigest()}
    worker = SwitchWorker(
        mode=Mode.SHADOW,
        store=made.store,  # type: ignore[arg-type]
        storage=made.storage(),
        account=ACCOUNT,
        clock=made.clock,  # type: ignore[arg-type]
        alerts=made.alarms,
        retry=made.retry,
        pause=made.clock.wait,
        deployment=DEPLOYMENT,
        run=made.run,
        release=made.release,
        hashes=hashes,
        stress_moves=STRESS_MOVES,
        measured=False,
        decisions=(DECIDED,),
        closed=False,
        executions=3,
    )
    # A drill's faults blob that cannot be read stops no cancel, as on the full table.
    made.store.put(drill_faults_key(DEPLOYMENT, made.run), b"not a faults blob")
    queue = SharedQueue(visibility=30.0)
    alarms = Alarms()
    loop = _loop(tmp_path, queue.consumer(), worker.kept, alarms)
    thread, failures = _running(loop)
    key = kill_switch_key(ACCOUNT)
    made.store.put(key, b'{"pulled": "drill"}')
    queue.put(key)

    def done() -> bool:
        found = [record_of(entry) for entry in made.account._held().journal.read()]
        return any(isinstance(entry, SwitchDoneEntry) for entry in found)

    assert _until(done)
    assert made.states() == {first: "Cancelled", second: "Cancelled"}
    # The kill switch alone holds an instance's share, and its pass drew on the reserve (#510).
    assert worker.budget is not None
    # Its share is one of the VM's execution count, which its settings name (#726).
    assert worker.budget.share == instance_share(3) != instance_share(len(INSTANCES))
    assert worker.budget.reserve is not None and worker.budget.reserve.sent
    # A 429 on its cancels pages as on any instance's.
    worker.budget.rate_limited("cancel_order")
    assert made.alarms.alarms[-1].cause.startswith(f"{RATE_LIMITED.cause}:")
    assert "answered" in made.alarms.sent[-1] and "with a 429" in made.alarms.sent[-1]
    loop.stop()
    thread.join(10)
    assert not thread.is_alive() and failures == []
    assert alarms.reasons == []


def test_execution_with_no_table_builds_no_breaker_so_a_store_that_gives_up_pages_none() -> None:
    """Only the kill switch's pass runs, which no breaker refuses, so no breaker is built.

    A store breaker there would page that execution reads the store once each 60 seconds
    until it answers, and nothing in this process would ever make that read. A breaker
    counts by three routes, the account's store calls, the storage's and each broker call,
    and none is wired here.
    """
    from ithildinruntime.core.halt import Outage
    from ithildinruntime.execution.alarms import BREAKER_OPEN
    from ithildinruntime.execution.breaker import FAILURES, _Counted

    made = SendWorld(CLOSES)
    made.ready(DECIDED, {CHAN: {GLD: 3, USO: -5}})
    storage = made.storage()
    worker = SwitchWorker(
        mode=Mode.SHADOW,
        store=made.store,  # type: ignore[arg-type]
        storage=storage,
        account=ACCOUNT,
        clock=made.clock,  # type: ignore[arg-type]
        alerts=made.alarms,
        retry=made.retry,
        pause=made.clock.wait,
        deployment=DEPLOYMENT,
        run=made.run,
        release=made.release,
        hashes={},
        stress_moves=STRESS_MOVES,
        measured=False,
        decisions=(DECIDED,),
        closed=False,
    )
    # Settings that name no execution count, as with option 2 off, give the release's own.
    assert worker.budget is not None
    assert worker.budget.share == instance_share(len(INSTANCES))
    made.store.refuse(("*", ""))
    for _ in range(FAILURES + 1):
        with pytest.raises(Outage):
            storage.find_blob("runs/made-up/blob.json")
        with pytest.raises(Outage):
            worker.account.view(lambda: None)
    assert [a.reason for a in made.alarms.alarms if a.row == BREAKER_OPEN.row] == []
    # The switch's broker is the mode's own, which no breaker counts.
    assert not isinstance(worker.switch._brokers, _Counted)


def test_execution_with_no_table_settles_its_account_once_its_loop_ends(monkeypatch) -> None:
    """What the journal still lacks is stored at the end, as execution's own worker does."""
    from ithildinruntime.runtime import execution_worker

    settled: list[tuple] = []
    monkeypatch.setattr(execution_worker, "_settle", lambda *args: settled.append(args))
    made = SendWorld(CLOSES)
    made.ready(DECIDED, {CHAN: {GLD: 3, USO: -5}})
    worker = SwitchWorker(
        mode=Mode.SHADOW,
        store=made.store,  # type: ignore[arg-type]
        storage=made.storage(),
        account=ACCOUNT,
        clock=made.clock,  # type: ignore[arg-type]
        alerts=made.alarms,
        retry=made.retry,
        pause=made.clock.wait,
        deployment=DEPLOYMENT,
        run=made.run,
        release=made.release,
        hashes={DRILL: NO_BYTES},
        stress_moves=STRESS_MOVES,
        measured=False,
        decisions=(DECIDED,),
        closed=False,
    )

    class Ends:
        def wait_started(self, timeout: float | None = None) -> bool:
            # It never serves, so the start's thread makes no pull of a kill switch, whose
            # read of a store that cannot answer would outlive the test.
            return False

        def run(self) -> None:
            raise RuntimeError("the loop failed")

    with pytest.raises(RuntimeError):
        worker.run(Ends())  # type: ignore[arg-type]
    assert settled == [(worker.account, ACCOUNT, made.storage().owner_step)]


# 4. Every entry point on such a file

NOON = FixedTimer(datetime(2026, 12, 9, 17, 0, tzinfo=UTC))


@pytest.mark.parametrize(
    ("mode", "step"),
    [
        ("shadow", "no step waits at a broker on shadow"),
        ("paper", "check the account's orders and positions on the broker's own site"),
    ],
)
@pytest.mark.parametrize("component", [w for w in WORKERS if w != "execution"])
def test_every_worker_but_execution_alarms_naming_the_file_and_ends_with_6(
    tmp_path, boot, broken, component, monkeypatch, mode, step
) -> None:
    from tests.test_commands import _settings_in

    def no_plan(worker):
        raise AssertionError("a worker with no table waits for no plan")

    monkeypatch.setattr(entry, "wait_for_plan", no_plan)
    settings = _settings_in(tmp_path, boot, mode)
    alarms = Alarms()
    code = entry.serve(
        settings, component, threading.Event(), StandInClients(), NOON, alerts=alarms
    )
    assert code == entry.EXIT_PLAN == 6
    (alarm,) = alarms.alarms
    assert alarm.row == STRATEGY_UNLOADED.row
    assert alarm.cause == f"{STRATEGY_UNLOADED.cause}:{component}@{mode}"
    assert f"strategies/{DRILL}.toml is not TOML" in alarm.reason
    assert "Execution serves cancels and the kill switch only where it started" in alarm.reason
    assert f"nothing serves them. Meanwhile, {step}" in alarm.reason
    assert "a pin moved now takes the next session" in alarm.reason
    assert (
        "On a host, where the supervisor did not raise this alarm too, the fault is outside "
        "the files, and a start of this unit reads them again." in alarm.reason
    )
    assert "The unit does not restart in this session until a person starts it" in alarm.reason


def test_execution_with_no_table_serves_the_switch_alone_from_its_start(
    tmp_path, boot, broken, monkeypatch
) -> None:
    def no_plan(worker):
        raise AssertionError("execution with no table waits for no stored plan")

    monkeypatch.setattr(entry, "wait_for_plan", no_plan)
    seen: dict = {}

    class Recorder:
        def __init__(self, **kwargs) -> None:
            seen.update(kwargs)
            self.storage = kwargs["storage"]

        def wait_started(self, timeout: float | None = None) -> bool:
            # It never serves, so the start's thread makes no pull of a kill switch, whose
            # read of a store that cannot answer would outlive the test.
            return False

        def run(self) -> None:
            seen["ran"] = True

    monkeypatch.setattr(entry, "ReceiveLoop", Recorder)
    built: list[object] = []

    class Switch(entry.SwitchWorker):  # type: ignore[misc, valid-type]
        def __init__(self, **given) -> None:
            super().__init__(**given)
            built.append(self)

    monkeypatch.setattr(entry, "SwitchWorker", Switch)
    settings = _settings_of(tmp_path, boot)
    alarms = Alarms()
    code = entry.serve(
        settings, "execution", threading.Event(), StandInClients(), NOON, alerts=alarms
    )
    assert code == 0 and seen["ran"] is True
    # The supervisor is down too, so no start's lookups or takeover run beside the pass.
    (worker,) = built
    assert worker.start is None  # type: ignore[attr-defined]
    (alarm,) = alarms.alarms
    assert alarm.cause == f"{STRATEGY_UNLOADED.cause}:execution@shadow"
    assert f"strategies/{DRILL}.toml is not TOML" in alarm.reason
    assert "sends no new order, and serves cancels and the kill switch alone" in alarm.reason
    # A loop of no stage, keeping the switch's pass, ended by the run's stop.
    assert seen["table"] == switch_table() and seen["handlers"] == {}
    assert seen["stop_key"] == run_stop_key("shadow", "2026-12-09")
    switch = seen["kept"].handler
    assert isinstance(switch, KillSwitch) and seen["kept"].key == kill_switch_key("shadow1")
    # The plan the supervisor would store, from the schedules alone, on the pin's release.
    expected = build_plan(
        deployment="shadow",
        mode=Mode.SHADOW,
        release="sha256:pinned",
        schedules=ENVIRONMENTS["shadow"].deployment.schedules,
        first=datetime(2026, 12, 9).date(),
        last=datetime(2026, 12, 9).date(),
    ).plan
    assert seen["plan"] == expected and len(expected.decisions) == 18
    assert switch._decisions == tuple(d.at for d in expected.decisions)
    assert switch._closed is False
    assert switch._run.release == "sha256:pinned"
    assert dict(switch._run.config_hashes) == {DRILL: hashlib.sha256(BROKEN).hexdigest()}


def test_execution_with_no_table_on_paper_gives_the_owners_step_at_the_broker(
    tmp_path, boot, broken, monkeypatch
) -> None:
    """Orders from earlier in the session may rest at paper's broker, so the alarm sends there."""
    from tests.test_commands import _settings_in

    class Recorder:
        def __init__(self, **kwargs) -> None:
            self.storage = kwargs["storage"]

        def wait_started(self, timeout: float | None = None) -> bool:
            # It never serves, so the start's thread makes no pull of a kill switch, whose
            # read of a store that cannot answer would outlive the test.
            return False

        def run(self) -> None:
            pass

    monkeypatch.setattr(entry, "ReceiveLoop", Recorder)
    settings = _settings_in(tmp_path, boot, "paper")
    alarms = Alarms()
    code = entry.serve(
        settings, "execution", threading.Event(), StandInClients(), NOON, alerts=alarms
    )
    assert code == 0
    (alarm,) = alarms.alarms
    assert alarm.cause == f"{STRATEGY_UNLOADED.cause}:execution@paper"
    assert (
        "Meanwhile, check the account's orders and positions on the broker's own site"
        in alarm.reason
    )
    assert (
        "so the fault is outside the files, and a restart of execution's unit reads them again "
        "in this session." in alarm.reason
    )


def test_execution_with_no_table_names_no_bytes_for_a_missing_file(
    tmp_path, boot, monkeypatch
) -> None:
    folder = tmp_path / "empty"
    folder.mkdir()
    monkeypatch.setattr(deployment, "STRATEGIES", folder)
    seen: dict = {}

    class Recorder:
        def __init__(self, **kwargs) -> None:
            seen.update(kwargs)
            self.storage = kwargs["storage"]

        def wait_started(self, timeout: float | None = None) -> bool:
            # It never serves, so the start's thread makes no pull of a kill switch, whose
            # read of a store that cannot answer would outlive the test.
            return False

        def run(self) -> None:
            pass

    monkeypatch.setattr(entry, "ReceiveLoop", Recorder)
    alarms = Alarms()
    settings = _settings_of(tmp_path, boot)
    entry.serve(settings, "execution", threading.Event(), StandInClients(), NOON, alerts=alarms)
    assert f"strategy {DRILL} has no configuration file" in alarms.reasons[0]
    assert dict(seen["kept"].handler._run.config_hashes) == {DRILL: NO_BYTES}


def test_execution_with_no_table_on_a_holiday_tells_its_switch_the_day_is_closed(
    tmp_path, boot, broken, monkeypatch
) -> None:
    seen: dict = {}

    class Recorder:
        def __init__(self, **kwargs) -> None:
            seen.update(kwargs)
            self.storage = kwargs["storage"]

        def wait_started(self, timeout: float | None = None) -> bool:
            # It never serves, so the start's thread makes no pull of a kill switch, whose
            # read of a store that cannot answer would outlive the test.
            return False

        def run(self) -> None:
            pass

    monkeypatch.setattr(entry, "ReceiveLoop", Recorder)
    thanksgiving = FixedTimer(datetime(2026, 11, 26, 17, 0, tzinfo=UTC))
    settings = _settings_of(tmp_path, boot)
    entry.serve(settings, "execution", threading.Event(), StandInClients(), thanksgiving, Alarms())
    switch = seen["kept"].handler
    assert switch._decisions == () and switch._closed is True


def test_execution_with_no_table_on_a_day_the_table_cannot_place_pages_and_ends_with_6(
    tmp_path, boot, broken, monkeypatch
) -> None:
    def no_loop(**kwargs):
        raise AssertionError("no loop is built for a day the session table cannot place")

    monkeypatch.setattr(entry, "ReceiveLoop", no_loop)
    saturday = FixedTimer(datetime(2026, 11, 28, 17, 0, tzinfo=UTC))
    alarms = Alarms()
    settings = _settings_of(tmp_path, boot)
    code = entry.serve(settings, "execution", threading.Event(), StandInClients(), saturday, alarms)
    assert code == entry.EXIT_PLAN
    unloaded, unrun = alarms.alarms
    assert (unloaded.row, unrun.row) == (STRATEGY_UNLOADED.row, PLAN_UNRUN.row)
    assert "2026-11-28 is a weekend" in unrun.reason
    assert "Execution serves no cancel and no kill switch on this machine" in unrun.reason


def test_execution_with_no_table_and_a_pin_it_cannot_read_exits_2(
    tmp_path, boot, broken, capsys
) -> None:
    settings = _settings_of(tmp_path, boot)
    (tmp_path / "release" / "pin").unlink()
    with pytest.raises(SystemExit) as ended:
        entry.serve(settings, "execution", threading.Event(), StandInClients(), NOON, Alarms())
    assert ended.value.code == entry.EXIT_SETTING
    assert "the release pin file" in capsys.readouterr().err


def test_a_supervisor_restart_that_fails_to_load_leaves_the_earlier_release_file(
    tmp_path, boot, broken
) -> None:
    """Workers released earlier in the session run on, so the supervisor removes nothing."""
    from ithildinruntime.runtime.supervisor import read_release_file
    from tests.test_commands import _settings_in

    settings = _settings_in(tmp_path, boot, "paper")
    released = settings.release_file
    released.parent.mkdir(parents=True, exist_ok=True)
    # What the first, successful start of this session wrote: its release, today's run and boot.
    today = entry.trading_day(NOON.now()).isoformat()
    booted = boot.read_text().strip()
    released.write_text(f"sha256:{'a' * 64}\n{today}\n{booted}\n")
    assert read_release_file(released) == (f"sha256:{'a' * 64}", today, booted)
    before = released.read_bytes()
    # The runbook reads the file's time, so a failed start must leave that as well.
    os.utime(released, ns=(0, 0))
    outcome = entry.supervise(settings, threading.Event(), StandInClients(), NOON)
    assert outcome.code == 6
    assert released.read_bytes() == before
    assert released.stat().st_mtime_ns == 0


@pytest.mark.parametrize(
    ("mode", "step"),
    [
        ("shadow", "no step waits at a broker on shadow"),
        ("paper", "check the account's orders and positions on the broker's own site"),
    ],
)
def test_the_supervisor_alarms_naming_the_file_and_ends_with_6(
    tmp_path, boot, broken, capsys, mode, step
) -> None:
    from ithildinruntime.core import Alarm
    from tests.test_commands import _settings_in

    settings = _settings_in(tmp_path, boot, mode)
    account = settings.environment.deployment.account
    outcome = entry.supervise(settings, threading.Event(), StandInClients(), NOON)
    assert outcome.code == 6
    assert f"strategies/{DRILL}.toml is not TOML" in outcome.line
    (line,) = [one for one in capsys.readouterr().err.splitlines() if one.startswith("ALARM")]
    component, alarm = Alarm.from_line(line)
    assert component == "supervisor"
    assert alarm.cause == f"{STRATEGY_UNLOADED.cause}:supervisor@{mode}"
    assert f"strategies/{DRILL}.toml is not TOML" in alarm.reason
    # A host starts no worker without the release file, while workers released earlier run on.
    assert "writes no plan and no local release file" in alarm.reason
    assert (
        "workers this machine released earlier in the session run on with no supervisor and "
        "may send orders. So pull the kill switch at once with `ithildin switch pull --account "
        f"{account} --name strategy-unloaded` and a reason saying it ends once a start of the "
        "supervisor's unit writes the local release file again, which a start that fails leaves "
        "as it was, and clear it then with "
        f"`ithildin switch clear --account {account} --name strategy-unloaded --reason <why>`, "
        "which on paper waits until the owner has read a passing record of the `named-pulls` "
        "drill. The pull's output says whether anything served it" in alarm.reason
    )
    assert f"meanwhile, {step}" in alarm.reason
    # Its unit reads the pin the session's start resolved, so a new pin takes the next session.
    assert "a pin moved now takes the next session" in alarm.reason
    assert (
        "So a start of this unit alone in this session reads the same release again, which "
        "clears only a fault outside the files. The unit does not restart on its own"
        in alarm.reason
    )


def test_the_supervisor_lets_any_other_halt_at_its_build_pass(tmp_path, boot, monkeypatch) -> None:
    """Only the strategy files' refusal reads as one, so a bad session table still fails."""
    from ithildinruntime.runtime import supervisor

    def refused():
        raise Halt("the session table's SHA-256 is x, not y")

    monkeypatch.setattr(supervisor, "load_sessions", refused)
    settings = _settings_of(tmp_path, boot)
    with pytest.raises(Halt, match="session table"):
        entry.supervise(settings, threading.Event(), StandInClients(), NOON)


def test_the_contract_suite_refuses_a_run_naming_the_file_that_does_not_load(
    tmp_path, boot, broken, monkeypatch
) -> None:
    """A suite run with no stage table would read no strategy and refuse for another reason."""
    import io

    from ithildinruntime.runtime import settings as read
    from ithildinruntime.runtime import suite
    from tests.test_commands import _settings_in

    paper = _settings_in(tmp_path, boot, "paper")
    monkeypatch.setattr(read, "read_settings", lambda: paper)
    monkeypatch.setattr(entry, "_clients", lambda settings, component="ithildin": StandInClients())
    out = io.StringIO()
    assert suite.main(["buy"], out=out) == suite.UNRUN
    assert f"unrun: Halt: strategy {DRILL}'s configuration" in out.getvalue()
    assert f"strategies/{DRILL}.toml is not TOML" in out.getvalue()


def test_execution_with_no_table_checks_one_storage_starts_its_servers_and_runs_its_worker(
    tmp_path, boot, broken, monkeypatch
) -> None:
    """The wiring `run_switch` owns: the servers, one storage, the worker's run and its beat."""
    calls: list = []
    built: dict = {}
    seen: dict = {}
    real = entry.parts_for

    def parts_for(*args, **kwargs):
        built["parts"] = real(*args, **kwargs)
        return built["parts"]

    class Recorder:
        def __init__(self, **kwargs) -> None:
            seen.update(kwargs)
            self.storage = kwargs["storage"]

        def wait_started(self, timeout: float | None = None) -> bool:
            return True

        def run(self) -> None:
            calls.append("the loop ran alone")

    def with_servers(servers, call, wait=True):
        calls.append(("servers", servers, wait))
        return call()

    monkeypatch.setattr(entry, "parts_for", parts_for)
    monkeypatch.setattr(entry, "ReceiveLoop", Recorder)
    monkeypatch.setattr(entry, "_with_servers", with_servers)
    monkeypatch.setattr(
        entry, "one_storage", lambda made, loop: calls.append(("one storage", made, loop))
    )
    monkeypatch.setattr(SwitchWorker, "run", lambda self, loop: calls.append(("ran", loop)))
    settings = _settings_of(tmp_path, boot)
    code = entry.serve(
        settings, "execution", threading.Event(), StandInClients(), NOON, alerts=Alarms()
    )
    parts = built["parts"]
    assert code == 0 and parts.servers is not None
    (servers, (ran, loop)) = calls[0], calls[2]
    # Execution serves the switch from its start, so it waits for no server's first answer.
    assert servers == ("servers", parts.servers, False)
    (checked, made, checked_loop) = calls[1]
    assert checked == "one storage" and isinstance(made, SwitchWorker) and checked_loop is loop
    # Its pass's lookups pull the kill switch for an order or fill the platform did not send.
    assert parts.caller is not None and made.account._held().pulls is not None
    assert ran == "ran" and isinstance(loop, Recorder)
    assert len(calls) == 3
    # The loop beats the unit's heartbeat, which the host's watchdog reads.
    assert seen["beat"] == parts.worker.beat


def test_execution_with_no_table_runs_its_real_loop_and_settles_once_it_stops(
    tmp_path, boot, monkeypatch
) -> None:
    """On one machine, as CI's units check runs it, with the real loop and the real settle."""
    from ithildinruntime.runtime import execution_worker
    from tests.test_commands import _settings_in

    folder = tmp_path / "no strategies"
    folder.mkdir()
    monkeypatch.setattr(deployment, "STRATEGIES", folder)
    settled: list[str] = []
    real = execution_worker._settle

    def settle(account, name, owner_step) -> None:
        settled.append(name)
        real(account, name, owner_step)

    monkeypatch.setattr(execution_worker, "_settle", settle)
    settings = _settings_in(tmp_path, boot, "ci")
    stop, alarms, ended = threading.Event(), Alarms(), {}

    def serve() -> None:
        ended["code"] = entry.serve(settings, "execution", stop, None, NOON, alerts=alarms)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        assert _until(lambda: bool(alarms.alarms))
        (alarm,) = alarms.alarms
        assert alarm.cause == f"{STRATEGY_UNLOADED.cause}:execution@ci"
        assert "strategy chan_bollinger has no configuration file" in alarm.reason
        assert "a restart of execution's unit reads them again" in alarm.reason
        assert "A pin moved now takes the next session" in alarm.reason
        # The ci environment runs a shadow-mode broker, so its step is shadow's.
        assert "Meanwhile, no step waits at a broker on shadow" in alarm.reason
        time.sleep(1.0)
        assert thread.is_alive() and settled == []
    finally:
        stop.set()
        thread.join(30)
    assert not thread.is_alive() and ended == {"code": 0}
    # What the journal still lacks is stored at the end, through the switch's own account.
    assert settled == ["ci1"]


def test_execution_with_no_table_on_paper_builds_its_switchs_broker_from_the_key_reader() -> None:
    """Paper builds no broker without its key's reader, so a pull would cancel nothing."""
    made = SendWorld(CLOSES)
    made.ready(DECIDED, {CHAN: {GLD: 3, USO: -5}})

    def worker(key) -> SwitchWorker:
        return SwitchWorker(
            mode=Mode.PAPER,
            store=made.store,  # type: ignore[arg-type]
            storage=made.storage(),
            account=ACCOUNT,
            clock=made.clock,  # type: ignore[arg-type]
            alerts=made.alarms,
            retry=made.retry,
            pause=made.clock.wait,
            deployment=DEPLOYMENT,
            run=made.run,
            release=made.release,
            hashes={DRILL: NO_BYTES},
            stress_moves=STRESS_MOVES,
            measured=False,
            decisions=(DECIDED,),
            closed=False,
            key=key,
        )

    assert not isinstance(worker(lambda: "the key").switch._brokers, Halt)
    assert isinstance(worker(None).switch._brokers, Halt)
