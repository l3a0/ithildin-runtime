"""Each command's entry point: the supervisor's, every worker's and the host's forwarder's.

`pyproject.toml`'s `[project.scripts]` names one command per process, each a
`main` here. A `main` reads the machine's settings once, as `runtime/settings.py`
says, builds the adapters the environment's row in `runtime/deployment.py`
names, and hands plain values to a core, `run_<worker>` or `run_supervisor`.
CI starts the same cores with a folder, named pipes and stand-in time servers,
and a backtest runs through them with a folder, pipes and the history clock, so
what CI tests is what a VM runs. Where the environment's row names
`OnOneMachine`, as CI's units check's does, a `main` builds those same folder,
pipes and stand-in time servers from the settings' paths and the row, so the
real unit files run each command in CI.

How a worker runs, in order.

1. **It waits for its run's plan.** A worker that starts before the supervisor
   has stored the plan, or before the local release file names the plan's
   release, its run and this boot, reads both every `PLAN_EVERY` seconds, beating its heartbeat, and
   never exits for want of them, as design.md's `### Rule 7: how a run starts`
   says. The supervisor writes that file only after its hold check.
   `ReceiveLoop` and every handler take the plan's run and release when they
   are built, so they are built once it is read.
2. **It builds its handlers and its loop.** Data's, execution's and
   monitoring's entry points start the time servers first and stop them after,
   and data's measures its clock outside a backtest, so no trading decision
   halts on "no time server was asked". Data and monitoring wait up to
   `SERVERS_WAIT` for both servers' first answers before they serve. Execution
   serves a cancel and the kill switch from its start, so its send stage waits
   up to `SERVERS_WAIT` at the start of each decision instead.
3. **It runs the loop to the run's stop.** SIGTERM asks the loop to stop, and
   the process exits once the loop has drained.

Where a strategy file the deployment names does not load, no stage table
builds, and design.md's `### Strategies, schedules and decisions` says what
follows, as #307 builds it. Every worker but execution, and the supervisor,
alarm under `STRATEGY_UNLOADED`, naming the strategy and the file, and end
with 6, so the unit does not restart into the same file. Execution alarms the
same way and serves the account's kill switch alone, through `run_switch`: a
loop with no stage that keeps the switch's pass, built from the plan the
deployment's schedules give the run, which it stores nowhere. The process waits
for neither a stored plan nor the local release file, and it sends nothing. On a
host the unit waits for that file all the same, since it runs the image the file
names, and the supervisor writes none on such a release. So there no worker
starts on it, while workers released earlier in the session run on, and the
supervisor's alarm says to pull the kill switch at once and gives the broker's step.

Where nothing says whether the deployment runs the image's strategies or a bundle's, or the
bundle is refused, `deployment.what_runs` halts before any adapter is built. Every worker,
execution included, and the supervisor then alarm under `STRATEGIES_UNKNOWN` and end with 6.
Execution serves no kill switch there, unlike on a strategy file of the image's, because the
switch's own blobs and closes name the strategies the account runs, and nothing says what those
are. So the alarm says to pull the kill switch, which a process that started earlier serves,
and gives the step at the broker where none does.

Each command ends with one of these codes, which #202's units read.

- 0: the run's stop is stored, or SIGTERM ended a worker, or a weekend, a day the
  dead-man check expects no ping, started nothing.
- 1, or any other: a failure, whose traceback goes to the host's journal, and
  so does a crash by a signal. The supervisor also ends with 1, and alarms, where
  it cannot read the run's halt, or store it, so the host restarts it to try
  again, unless that restart ends with 5 or 6, after which a person starts it.
  A restart that finds a halt of a strategy standing in for the run's own
  stores the run's halt from it rather than a stop. Where the halt cannot be
  stored, each strategy is halted in its place and the alarm says to pull the
  kill switch. Where none of those can be stored either, the supervisor does not
  end, and tries the halt again on each tick until one lands, unless it is asked
  to stop, when it ends with 3.
- 2: a setting is missing or malformed, the credential file it names cannot be
  read, or the release pin file is missing or empty, named in one line on
  standard error and in an alarm line.
- 3: the supervisor halted the run, which stores no stop, or was asked to stop
  before a run's halt it could not store, or any halt in its place, had landed,
  and alarms that nothing records the halt.
- 4: the supervisor found a result still missing an hour after the close, a
  ping-only entry monitoring had not recorded an hour after its time, the
  outcome match not run since thirty minutes after the close, or a blob a
  stored halt names still not stored an hour after the close.
- 5: the hold check after an unclean stop could not finish, or the start could
  not be recorded or its records read, so the supervisor writes no plan and no release file.
  Workers this machine released before run on with no supervisor, and no
  other worker starts.
- 6: the supervisor could not store its run's plan or write the local release
  file, or a worker found a plan it cannot read or one of another mode, or,
  for execution, a run's day the session table cannot place or a run that names
  no date, or a worker but execution, or the supervisor, found a strategy file
  that does not load, or any of them found no answer on what the deployment runs, or a
  strategy bundle that is refused, or a worker found a plan of other strategies than it
  holds. Each alarms.
- 7: SIGTERM ended the supervisor before the run's stop was stored, so nothing
  watches the rest of the session. It alarms.

The forwarder, `forwarder_main`, ends with 2 on a setting it cannot use, and
otherwise only with an error, when the journal ends or gives an entry it cannot
read. Its unit restarts it from its saved cursor, as `runtime/forwarder.py` says.

#202's units restart a process that ends with 1 or 7 or by a signal. The
supervisor's unit carries `RestartPreventExitStatus=2 3 4 5 6 8` and each worker's
but execution's `RestartPreventExitStatus=2 6 8`, where 8 is a restart its switch
refused, because a restart into the same
setting, halt, stall, failed hold, plan, refused bundle or strategy file that does not load
raises the same alarm again and spends
the day's restarts. Execution's units have no start limit and restart on any
exit while a session is open, so a cancel and the kill switch are served again as
soon as the cause of an exit is fixed, as design.md's `#### Automatic restarts:
the two components that keep on past their cap` says. A start past
`runtime.units.EXECUTION_HALTED_PAST` restarts of its instance on its boot in a session comes
up halted, serving the kill switch and sending no new order, as `runtime/restarts.py` says. A
start on another boot than the session's first start of its instance counts from its own boot.
After 4, 5 or 6 a person starts the supervisor's unit again once the cause is fixed.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import NoReturn
from zoneinfo import ZoneInfo

from ithildinruntime.adapters import (
    TIME_SERVERS,
    AwsClients,
    CloudWatchReady,
    CredentialFileError,
    FolderStore,
    LogAlerts,
    PipeQueue,
    ProcHost,
    S3Store,
    SqsQueue,
    SystemTimer,
    TimeServers,
    WallClock,
)
from ithildinruntime.adapters.ntfy import (
    DayCount,
    Load,
    NtfyAlerts,
    Pager,
    PingPost,
    Post,
    Refusal,
    Repeats,
    SummedDayCount,
    dead_man_ping,
    https_ping,
    https_post,
    monitoring_line,
)
from ithildinruntime.core import (
    DATA_STAGE,
    PORTFOLIO_STAGE,
    RISK_STAGE,
    SEND_STAGE,
    STRESS_MOVES,
    Alarm,
    Alerts,
    BlobStore,
    Clock,
    CodecError,
    Halt,
    Host,
    Mode,
    Plan,
    Queue,
    Retry,
    ScheduleTime,
    Storage,
    StressRecords,
    Timer,
    build_plan,
    hold_to_plan,
    kill_switch_key,
    load_sessions,
    newest_match,
    plan_key,
    read_plan,
    run_part,
    run_stop_key,
)
from ithildinruntime.core.broker_step import NO_SITE, SEND_ENDS, SENDS_ENDED, site_step
from ithildinruntime.core.switch import clear_step, pull_step
from ithildinruntime.data.reference import QuoteKinds
from ithildinruntime.data.splits import SplitRecord
from ithildinruntime.execution.retrying import STOP_TIMEOUT
from ithildinruntime.execution.runner import Runner
from ithildinruntime.monitoring import LoadFinding

from .alarms import (
    EXECUTION_HALTED,
    EXECUTION_SLOW_START,
    PLAN_UNRUN,
    SETTING,
    STRATEGIES_UNKNOWN,
    STRATEGY_UNLOADED,
)
from .alpha_worker import alpha_handlers
from .cost_worker import cost_handlers, stated_costs
from .data_worker import NOTHING_ADDED, DataBuckets, data_buckets, data_handler
from .deployment import (
    Environment,
    Runs,
    key_name,
    release_load,
    switch_table,
    what_runs,
)
from .execution_worker import ExecutionWorker, SwitchWorker
from .forwarder import (
    ONCE_ENDS,
    FileDayCount,
    Forwarder,
    ForwarderState,
    Journalctl,
    JournalEnded,
    NotSent,
)
from .loop import Beside, Handler, Kept, ReceiveLoop, Table, routes
from .monitoring_worker import MonitoringWorker
from .portfolio_worker import portfolio_handler
from .restart_switches import folder_switches, parameter_switches
from .restarts import (
    WatchQueue,
    checks_restarts,
    halted_words,
    instance_of,
    record_start,
    recorder,
    slow_start,
    slow_words,
    start_halt,
)
from .risk_worker import risk_handler
from .settings import (
    ENDED,
    LAUNCH,
    STOPS,
    ForwarderSettings,
    MonitoringSettings,
    SettingError,
    Settings,
    read_forwarder_settings,
    read_monitoring_settings,
    read_settings,
)
from .supervisor import Outcome, Supervisor, read_release_file
from .supervisor.alarms import RUN_AGAIN, run_again_for_the_plans
from .supervisor.deadline import (
    CAUSE_ENDS_AFTER,
    PAGE_AGAIN_FIRST,
    PAGE_AGAIN_FIRST_FOR,
    PAGE_AGAIN_LATER,
    PAGES_A_DAY,
    PAGES_WARN_AT,
)
from .supervisor.hold import read_launch

__all__ = [
    "EXIT_PLAN",
    "EXIT_SETTING",
    "PLAN_EVERY",
    "Parts",
    "RETRY",
    "Worker",
    "alpha_main",
    "cost_main",
    "data_main",
    "execution_main",
    "forwarder_for",
    "forwarder_main",
    "measures",
    "monitoring_alerts",
    "monitoring_main",
    "one_storage",
    "parts_for",
    "portfolio_main",
    "risk_main",
    "run_alpha",
    "run_cost",
    "run_data",
    "run_execution",
    "run_monitoring",
    "run_portfolio",
    "run_risk",
    "run_switch",
    "serve",
    "supervise",
    "supervisor_for",
    "supervisor_main",
    "trading_day",
]

EXIT_SETTING = 2
EXIT_PLAN = 6

# The kill switch entry the supervisor's alarm asks for where a strategy file does not
# load, so its clear ends this cause's pull and no other.
STRATEGY_UNLOADED_ENTRY = "strategy-unloaded"
# The same where nothing says what the deployment runs, or its bundle is refused.
STRATEGIES_UNKNOWN_ENTRY = "strategies-unknown"
PLAN_EVERY = 5.0
# Below the loop's 30-second heartbeat limit, since `core.Storage` reports
# nothing while it tries a read again, as runtime/execution_worker.py says.
RETRY = Retry(timedelta(seconds=20), 0.5, 4.0)
OWNER_STEP = "check the account's orders and positions on the broker's own site"
# The same where nothing on the machine cancels an order or serves the kill switch.
_CHECK_AND_CANCEL = f"{OWNER_STEP}, and cancel there each order still open"
# What a worker refused its plan over, besides the plan itself.
_ITS_SETTINGS = (
    "what this machine holds, which is the settings' environment and the strategies the host's pin "
    "step gave it from the plan"
)
# What ends an alarm on what a deployment runs, whose answer the session's start wrote down.
_NEXT_START = (
    "The session's start read that answer, and `sudo journalctl -u ithildin-pin` on the VM says "
    "what it read and why it could give none. Where only a read failed, "
    f"{RUN_AGAIN}, which reads it again. Where the pin or its bundle is wrong, move the pin with "
    "`ithildin bundle set`, or pin a release that reads the bundle. The stop and start then "
    "take that change today where today's plan is not stored, and where it is, the next session "
    "takes it. A start of this unit alone reads the same answer again"
)


def owner_step(mode: Mode | str | None) -> str:
    """The owner's step where something may be left at the broker, as `mode`'s broker has it.

    With no mode, as when a setting stops a command before it reads one, it names both.
    """
    if mode is None:
        return f"{OWNER_STEP}, or {NO_SITE}"
    return site_step(mode, OWNER_STEP)


# How long a process that judges its clock waits for both time servers' first answers
# before its first decision, or execution's send stage before each decision, so the first
# decision does not halt on "no answer yet".
SERVERS_WAIT = 5.0
_NEW_YORK = ZoneInfo("America/New_York")


def measures(mode: Mode) -> bool:
    """Whether a run judges its clock: every mode but a backtest, whose clock is history's."""
    return Mode(mode) is not Mode.BACKTEST


def trading_day(now: datetime) -> date:
    """The exchange's date at `now`, which names the day's run."""
    return now.astimezone(_NEW_YORK).date()


@dataclass(frozen=True)
class Worker:
    """What every worker's core is handed, whatever its component."""

    mode: Mode
    deployment: str
    account: str
    run: str
    store: BlobStore
    storage: Storage
    queue: Queue
    bucket: str
    table: Table
    timer: Timer
    alerts: Alerts
    beat: Callable[[], None]
    stop: threading.Event
    pause: Callable[[float], None] = time.sleep
    # The file of stress records, or the records already read where a bundle adds its own.
    stress_moves: Path | StressRecords = STRESS_MOVES
    plan_every: float = PLAN_EVERY
    # The local release file, which the supervisor writes once its hold check is done.
    release_file: Path | None = None
    # This machine's boot, which the local release file must name.
    boot: str | None = None
    # The load the release fixes for a plan, which monitoring's watch pages, or `None`.
    load: Callable[[Plan], Sequence[LoadFinding]] | None = None
    # How many of the worker's decisions its loop runs side by side. A test sets 1 for
    # data until #215 fixes the mirror's race between decisions read side by side.
    pool_size: int = 4
    # How many execution instances run across the deployment, where the VM's settings name
    # them, which execution's share of the broker's limit divides by, or `None`.
    executions: int | None = None
    # The SHA-256 of the strategy bundle this process holds, or `None` for the image's strategies.
    bundle: str | None = None


def wait_for_plan(worker: Worker) -> Plan | None:
    """The run's plan once it is stored, or `None` once SIGTERM asked the process to stop.

    Where the worker is handed the local release file, it also waits until that
    file names the plan's release, its run and this boot. The supervisor writes
    it only after its hold check, so a worker started early, or after a lost
    machine whose plan is already stored, sends nothing before every strategy
    that needs one is held.
    """
    key = plan_key(worker.deployment, worker.run)
    while not worker.stop.is_set():
        worker.beat()
        try:
            data = worker.storage.find_blob(key)
        except Halt:
            # A store that does not answer says nothing yet. Storage alarmed on it.
            data = None
        if data is not None:
            try:
                plan = read_plan(data)
            except CodecError as error:
                raise Halt(f"{key} holds no plan the codec reads: {error}") from None
            if plan.mode is not worker.mode:
                raise Halt(
                    f"{key} is a plan for {plan.mode.value}, and this worker runs "
                    f"{worker.mode.value}"
                )
            hold_to_plan(plan, worker.bundle)
            if _released(worker.release_file, plan.release, plan.run, worker.boot):
                return plan
        worker.stop.wait(worker.plan_every)
    return None


def _released(path: Path | None, release: str, run: str, boot: str | None) -> bool:
    """Whether the local release file names `release` for `run` on this boot, or none is handed in.

    A file left from another run, or from before a reboot, releases nothing, so a
    worker never starts ahead of this boot's hold. A worker handed a file and no
    boot is released by nothing, since every command names its boot.
    """
    if path is None:
        return True
    return boot is not None and read_release_file(path) == (release, run, boot)


def _other_strategies(worker: Worker) -> str:
    """The step a plan of other strategies asks for, which no start of one unit alone ends."""
    return (
        ". Where the plan names other strategies than this machine holds, do this instead: "
        + run_again_for_the_plans(worker.mode)
    )


def _serve(
    worker: Worker,
    component: str,
    handlers_for: Callable[[Plan], Mapping[str, Handler]],
    run: Callable[[ReceiveLoop], None] | None = None,
    kept_for: Callable[[], Kept] | None = None,
    check: Callable[[Plan], None] | None = None,
    beside_for: Callable[[], Beside] | None = None,
    divert: Callable[[Plan], int | None] | None = None,
) -> int:
    try:
        plan = wait_for_plan(worker)
        if plan is not None and check is not None:
            # A check of the plan this component makes before it builds anything halts here
            # too, so it pages as a plan this worker cannot run, rather than crashing.
            check(plan)
    except Halt as halt:
        # A plan this worker cannot run is no reason to restart into the same plan.
        worker.alerts.alarm(
            PLAN_UNRUN(
                f"{component}@{worker.deployment}: {halt.reason}, so it runs nothing. Correct the "
                f"plan or {_ITS_SETTINGS}, then start the unit again"
                + _other_strategies(worker)
                + _serves_no_cancel(component, worker.mode),
                scope=f"{component}@{worker.deployment}",
            )
        )
        return EXIT_PLAN
    if plan is None:
        return 0
    if divert is not None:
        # A start that runs another loop than the plan's stages, as execution's halted start does.
        diverted = divert(plan)
        if diverted is not None:
            return diverted
    handlers = handlers_for(plan)
    loop = ReceiveLoop(
        worker=f"{component}@{worker.deployment}",
        component=component,
        table=worker.table,
        plan=plan,
        queue=worker.queue,
        storage=worker.storage,
        bucket=worker.bucket,
        handlers=handlers,
        alerts=worker.alerts,
        timer=worker.timer,
        beat=worker.beat,
        pool_size=worker.pool_size,
        stop_key=run_stop_key(worker.deployment, plan.run),
        # Execution's send stage may be looking up its own unanswered order when a stop comes,
        # so its loop waits that out, and every other loop takes the default.
        stop_timeout=STOP_TIMEOUT if component == "execution" else 30.0,
        kept=None if kept_for is None else kept_for(),
        beside=None if beside_for is None else beside_for(),
    )
    return _run_loop(worker, component, loop, run)


def _run_loop(
    worker: Worker,
    component: str,
    loop: ReceiveLoop,
    run: Callable[[ReceiveLoop], None] | None = None,
) -> int:
    """Run `loop` to its end, which SIGTERM's `stop` asks for too, and return 0."""
    done = threading.Event()

    def watch() -> None:
        # SIGTERM sets `stop`, and the loop drains as its own stop says.
        while not done.is_set():
            if worker.stop.wait(0.5):
                loop.stop()
                return

    watcher = threading.Thread(target=watch, name=f"{component}-stop", daemon=True)
    watcher.start()
    try:
        (run or (lambda made: made.run()))(loop)
    finally:
        done.set()
    return 0


def run_data(
    worker: Worker,
    *,
    clock: Clock,
    measured: bool,
    lake: DataBuckets,
    mirror: Path,
    servers: TimeServers | None,
    quote_kinds: QuoteKinds | None = None,
    splits: SplitRecord | None = None,
    added: Mapping[str, str] = NOTHING_ADDED,
) -> int:
    """Data's worker. `servers` is started before the loop and stopped after it.

    `added` holds the text of each reference file a strategy bundle adds rows to.
    """

    def handlers(plan: Plan) -> Mapping[str, Handler]:
        return {
            DATA_STAGE: data_handler(
                mode=worker.mode,
                bucket=lake.lake,
                live=lake.live,
                mirror=mirror,
                storage=worker.storage,
                clock=clock,
                timer=worker.timer,
                measured=measured,
                deployment=worker.deployment,
                run=plan.run,
                release=plan.release,
                table=worker.table,
                quote_kinds=quote_kinds,
                splits=splits,
                added=added,
            )
        }

    return _with_servers(servers, lambda: _serve(worker, "data", handlers))


def run_alpha(worker: Worker) -> int:
    return _serve(worker, "alpha", lambda plan: alpha_handlers(**_common(worker, plan)))


def run_cost(worker: Worker) -> int:
    return _serve(worker, "cost", lambda plan: cost_handlers(**_common(worker, plan)))


def run_risk(worker: Worker) -> int:
    return _serve(
        worker,
        "risk",
        lambda plan: {
            RISK_STAGE: risk_handler(**_common(worker, plan), stress_moves=worker.stress_moves)
        },
    )


def run_portfolio(worker: Worker) -> int:
    return _serve(
        worker,
        "portfolio",
        lambda plan: {
            PORTFOLIO_STAGE: portfolio_handler(
                **_common(worker, plan), stress_moves=worker.stress_moves
            )
        },
    )


def closed_day(plan: Plan) -> bool:
    """Whether a run's day holds no session, as a weekday market holiday's does.

    A day the session table cannot place, past its range or on a weekend, halts
    rather than reading as closed, since closed lets the kill switch's pass skip
    the broker.
    """
    if Mode(plan.mode) is Mode.BACKTEST:
        return False
    try:
        day = date.fromisoformat(plan.run)
    except ValueError:
        raise Halt(f"the plan's run {plan.run!r} is no date") from None
    table = load_sessions()
    table.offset_on(day)
    return day not in table.sessions


def run_execution(
    worker: Worker,
    *,
    clock: Clock,
    measured: bool,
    servers: TimeServers | None,
    key: Callable[[], str] | None = None,
    runner: Runner | None = None,
    stops: Path | None = None,
    ended: Path | None = None,
    caller: Callable[[], str] | None = None,
    started: datetime | None = None,
) -> int:
    """Execution's worker, which settles its account once the loop has ended.

    `measured` says whether the clock is judged, and the send stage waits up to
    `SERVERS_WAIT` for `servers`' first answers before each decision where it
    is. `servers` is started before the loop and stopped after it. `runner`,
    `stops` and `ended` are what the worker's claim and lease name and read, and `caller`
    what its pull of the kill switch journals, as `ExecutionWorker` says.

    Where a host's unit runs it, the start asks `runtime.restarts.start_halt`
    whether it comes up halted, once it has the plan and before it builds
    anything that sends, unless the run's stop is stored. A halted start runs
    the kill switch's pass and sends no new order, as `_run_halted` says. Either way, the start
    stores its record once its loop serves the kill switch, timed from
    `started`, the unit's own start where the unit handed one in, or else from
    this call.
    It raises `EXECUTION_SLOW_START` once, where `runtime.restarts.slow_start`
    finds the start too slow, as soon as its wait to serve passes the bound or as
    it stores its record, whether or not the store took the record.
    """
    made: list[ExecutionWorker] = []
    counts = runner is not None and checks_restarts(worker.mode, runner)
    unit_time = started is not None
    # The time this start's record is timed from, read here only where a start is recorded.
    started_at = started if started is not None or not counts else worker.timer.now()
    # Why this start comes up halted, by run, and which runs the check was asked for.
    halted: dict[str, str] = {}
    checked: set[str] = set()
    # The run whose stages this start runs.
    runs: list[str] = []

    def record(loop: ReceiveLoop, run_id: str) -> None:
        if runner is None or started_at is None or run_id not in checked:
            return
        reason = halted.get(run_id)
        timed_from = started_at
        instance = instance_of(runner)
        scope = f"execution@{worker.deployment}" + (f"/{instance}" if instance else "")
        # Whether this start already raised its slow start's alarm, so it raises it once.
        raised: list[bool] = []

        def slow(at: datetime, served: bool) -> None:
            took = slow_start(timed_from, at)
            if took is None or raised:
                return
            raised.append(True)
            words = slow_words(scope, runner, took, unit_time, served=served)
            worker.alerts.alarm(EXECUTION_SLOW_START(words, scope=scope))

        def store(at: datetime) -> None:
            record_start(
                worker.storage,
                deployment=worker.deployment,
                run=run_id,
                runner=runner,
                halted=reason,
                started_at=timed_from,
                unit_time=unit_time,
                serving_at=at,
            )
            # The alarm goes whether or not the store took the record, which is only a measurement.
            slow(at, served=True)

        recorder(
            loop.wait_started,
            worker.stop.is_set,
            store,
            worker.timer.now,
            lambda at: slow(at, served=False),
        ).start()

    def wait() -> None:
        if measured and servers is not None:
            servers.wait(SERVERS_WAIT)

    # Whether the run's day holds no session, which the plan's check in `_serve` reads first.
    closed: dict[str, bool] = {}

    def handlers(plan: Plan) -> Mapping[str, Handler]:
        runs.append(plan.run)
        made.append(
            ExecutionWorker(
                mode=worker.mode,
                store=worker.store,
                storage=worker.storage,
                account=worker.account,
                clock=clock,
                alerts=worker.alerts,
                retry=RETRY,
                pause=worker.pause,
                deployment=worker.deployment,
                run=plan.run,
                release=plan.release,
                table=worker.table,
                stress_moves=worker.stress_moves,
                measured=measured,
                wait=wait,
                decisions=tuple(decision.at for decision in plan.decisions),
                closed=closed[plan.run],
                key=key,
                runner=runner,
                stops=stops,
                ended=ended,
                caller=caller,
                executions=worker.executions,
                # A backtest runs no outcome match, so it keeps no record whose age could be read.
                matched=(
                    (lambda day: newest_match(worker.store, worker.deployment, worker.mode, day))
                    if measured
                    else None
                ),
            )
        )
        return made[0].handlers

    def run(loop: ReceiveLoop) -> None:
        one_storage(made[0], loop)
        record(loop, runs[0])
        made[0].run(loop)

    def kept() -> Kept:
        # One handler of the pool is kept for the account's kill switch alone.
        return made[0].kept

    def check(plan: Plan) -> None:
        closed[plan.run] = closed_day(plan)
        if runner is None or not counts:
            return
        if _run_stopped(worker.storage, worker.deployment, plan.run):
            # Starts after the run's stop neither halt nor page.
            return
        checked.add(plan.run)
        reason = start_halt(runner)
        if reason is not None:
            halted[plan.run] = reason

    def divert(plan: Plan) -> int | None:
        reason = halted.get(plan.run)
        if reason is None or runner is None:
            return None
        return _run_halted(
            worker,
            plan,
            reason,
            runner=runner,
            clock=clock,
            measured=measured,
            key=key,
            closed=closed[plan.run],
            record=lambda loop: record(loop, plan.run),
            stops=stops,
            ended=ended,
            caller=caller,
        )

    def beside() -> Beside:
        # The sync thread's alarm on the loop's ticker, and its wake on a stored send result.
        return made[0].beside

    return _with_servers(
        servers,
        lambda: _serve(worker, "execution", handlers, run, kept, check, beside, divert),
        wait=False,
    )


def _run_stopped(storage: Storage, deployment: str, run: str) -> bool:
    """Whether the run's stop is stored. A store that does not answer reads as not stored."""
    try:
        return storage.exists(run_stop_key(deployment, run))
    except Exception:  # noqa: BLE001 - not stored, so the restart check runs
        return False


def _run_halted(
    worker: Worker,
    plan: Plan,
    reason: str,
    *,
    runner: Runner,
    clock: Clock,
    measured: bool,
    key: Callable[[], str] | None,
    closed: bool,
    record: Callable[[ReceiveLoop], None],
    stops: Path | None = None,
    ended: Path | None = None,
    caller: Callable[[], str] | None = None,
) -> int:
    """Execution's start that came up halted past its restarts: the kill switch's pass.

    It pages under `EXECUTION_HALTED` and runs `SwitchWorker`, which sends no
    new order and no plan's own cancel, on `deployment.switch_table`. Beside
    its loop runs the start's lookups and its takeover, as a trading start's
    does, which reaches a send stage only where its result is already stored,
    as `runtime/restarts.py` says, after each pull of the kill switch still
    owed. Its loop
    reads no queue, through `runtime.restarts.WatchQueue`, which hears the
    account's kill switch and the run's stop by reading their blobs, because a
    loop with no stage would delete every event of execution's queue that the
    instance still trading needs. It ends at the run's stop, as any execution
    loop does.
    """
    instance = instance_of(runner)
    scope = f"execution@{worker.deployment}" + (f"/{instance}" if instance else "")
    words = halted_words(scope, runner, reason, worker.account)
    worker.alerts.alarm(EXECUTION_HALTED(words, scope=scope))
    stages = {stage.name for stage in worker.table.stages}
    made = SwitchWorker(
        mode=worker.mode,
        store=worker.store,
        storage=worker.storage,
        account=worker.account,
        clock=clock,
        alerts=worker.alerts,
        retry=RETRY,
        pause=worker.pause,
        deployment=worker.deployment,
        run=plan.run,
        release=plan.release,
        hashes=worker.table.hashes_for(SEND_STAGE) if SEND_STAGE in stages else {},
        stress_moves=worker.stress_moves,
        measured=measured,
        decisions=tuple(decision.at for decision in plan.decisions),
        closed=closed,
        key=key,
        runner=runner,
        settles=True,
        stops=stops,
        ended=ended,
        strategies=worker.table.strategies if SEND_STAGE in stages else None,
        caller=caller,
        executions=worker.executions,
    )
    stop_key = run_stop_key(worker.deployment, plan.run)
    loop = ReceiveLoop(
        worker=f"execution@{worker.deployment}",
        component="execution",
        table=switch_table(),
        plan=plan,
        queue=WatchQueue(worker.store, worker.bucket, (kill_switch_key(worker.account), stop_key)),
        storage=worker.storage,
        bucket=worker.bucket,
        handlers={},
        alerts=worker.alerts,
        timer=worker.timer,
        beat=worker.beat,
        pool_size=worker.pool_size,
        stop_key=stop_key,
        kept=made.kept,
    )

    def run(built: ReceiveLoop) -> None:
        one_storage(made, built)
        record(built)
        made.run(built)

    return _run_loop(worker, "execution", loop, run)


def run_switch(
    worker: Worker,
    *,
    unloaded: Halt,
    schedules: Mapping[str, Sequence[ScheduleTime]],
    release: str,
    hashes: Mapping[str, str],
    clock: Clock,
    measured: bool,
    servers: TimeServers | None,
    key: Callable[[], str] | None = None,
    runner: Runner | None = None,
    caller: Callable[[], str] | None = None,
) -> int:
    """Execution where the deployment's strategy files do not load: the kill switch alone.

    `unloaded` is `core.load_strategies`' refusal, which names the strategy and
    the file, and the alarm that opens this names it too. `worker.table` is
    `deployment.switch_table`, which holds no stage. The plan comes from
    `schedules` and the session table for the run's day, through the same
    `core.build_plan` the supervisor stores, and is stored nowhere. Its decision
    times and whether the day holds a session are what the switch's pass builds
    its broker for. `release` is the pin's, and `hashes` the files' own, as
    `deployment.Runs.hashes` gives them. A day the session table cannot
    place pages and ends with `EXIT_PLAN`, as `run_execution` does.

    The process waits for neither the stored plan nor the local release file,
    because the supervisor builds the same table, stops, and writes neither, and
    the hold check that file waits on guards sends, while this sends nothing. A
    host's unit still waits for that file, since it runs the image the file
    names, so this runs on a host only where execution's own read of the files
    fails and the supervisor's did not.
    """
    scope = f"execution@{worker.deployment}"
    worker.alerts.alarm(
        STRATEGY_UNLOADED(
            f"{scope}: {unloaded.reason}, so no stage table builds. Execution sends no new "
            "order, and serves cancels and the kill switch alone. On a host the supervisor "
            "read these files from the same release, so the fault is outside the files, and a "
            "restart of execution's unit reads them again in this session. A pin moved now "
            f"takes the next session. Meanwhile, {owner_step(worker.mode)}",
            scope=scope,
        )
    )
    day = trading_day(worker.timer.now())
    try:
        plan = build_plan(
            deployment=worker.deployment,
            mode=worker.mode,
            release=release,
            schedules=schedules,
            first=day,
            last=day,
        ).plan
        closed = closed_day(plan)
    except Halt as halt:
        worker.alerts.alarm(
            PLAN_UNRUN(
                f"{scope}: {halt.reason}, so it runs nothing. Correct the plan or "
                f"{_ITS_SETTINGS}, then start the unit again"
                + _serves_no_cancel("execution", worker.mode),
                scope=scope,
            )
        )
        return EXIT_PLAN
    made = SwitchWorker(
        mode=worker.mode,
        store=worker.store,
        storage=worker.storage,
        account=worker.account,
        clock=clock,
        alerts=worker.alerts,
        retry=RETRY,
        pause=worker.pause,
        deployment=worker.deployment,
        run=plan.run,
        release=release,
        hashes=hashes,
        stress_moves=worker.stress_moves,
        measured=measured,
        decisions=tuple(decision.at for decision in plan.decisions),
        closed=closed,
        key=key,
        runner=runner,
        caller=caller,
        executions=worker.executions,
    )

    def serve_switch() -> int:
        loop = ReceiveLoop(
            worker=scope,
            component="execution",
            table=worker.table,
            plan=plan,
            queue=worker.queue,
            storage=worker.storage,
            bucket=worker.bucket,
            handlers={},
            alerts=worker.alerts,
            timer=worker.timer,
            beat=worker.beat,
            pool_size=worker.pool_size,
            stop_key=run_stop_key(worker.deployment, plan.run),
            kept=made.kept,
        )

        def run(built: ReceiveLoop) -> None:
            one_storage(made, built)
            made.run(built)

        return _run_loop(worker, "execution", loop, run)

    return _with_servers(servers, serve_switch, wait=False)


def one_storage(execution: ExecutionWorker | SwitchWorker, loop: ReceiveLoop) -> None:
    """Refuse an execution worker whose account and loop hold blobs through two `Storage`s.

    A fired loss stop's blob S3 has not stored is held by the account's
    `Storage`, and the loop keeps the process alive only while its own holds
    something, so over two a clean end in an S3 outage would drop the blob.
    """
    if execution.storage is not loop.storage:
        raise RuntimeError(
            "execution's account and its loop are built over two Storages, so a blob held "
            "unstored by one could be dropped when the other ends"
        )


def _common(worker: Worker, plan: Plan) -> dict[str, object]:
    return {
        "storage": worker.storage,
        "deployment": worker.deployment,
        "run": plan.run,
        "release": plan.release,
        "table": worker.table,
    }


def run_monitoring(
    worker: Worker,
    *,
    clock: Clock | None,
    servers: TimeServers | None,
    refused_at: Callable[[], datetime | None] = lambda: None,
    record: Callable[[str], None] | None = None,
    own: Path | None = None,
    host: Host | None = None,
) -> int:
    """Monitoring's worker, whose watch runs beside its loop from its start to its end.

    `host` reads the VM's own load. Only `serve` hands it one, on a VM, so a test that
    runs monitoring reads no runner's `/proc`.
    """
    made: list[MonitoringWorker] = []
    said = record or _record

    def handlers(plan: Plan) -> Mapping[str, Handler]:
        made.append(
            MonitoringWorker(
                mode=worker.mode,
                storage=worker.storage,
                store=worker.store,
                alerts=worker.alerts,
                timer=worker.timer,
                clock=clock,
                plan=plan,
                deployment=worker.deployment,
                table=worker.table,
                record=said,
                counts=servers.counts if servers is not None else dict,
                refused_at=refused_at,
                load=worker.load,
                host=host,
                boot=worker.boot,
                account=worker.account,
                stress_moves=worker.stress_moves,
                # The replay's folder sits on monitoring's own state mount, the one it can write.
                replay_root=None if own is None else own / "replay",
                **_own_refusals(own),
            )
        )
        return made[0].handlers

    def run(loop: ReceiveLoop) -> None:
        watch = made[0].watch
        if watch is not None:
            watch.start()
        try:
            loop.run()
        finally:
            if watch is not None:
                watch.stop()

    return _with_servers(servers, lambda: _serve(worker, "monitoring", handlers, run))


def _own_refusals(own: Path | None) -> dict[str, Callable]:
    """Where monitoring keeps the time a push with no claim behind it was refused, if anywhere.

    It is its own state directory, through the forwarder's reader and writer of a
    marker, so a restart of monitoring's unit still withholds for that refusal.
    """
    if own is None:
        return {}

    def remember(at: datetime) -> None:
        # Timed by the moment `Pages` hands it, the one its own clock gave the refusal.
        kept = ForwarderState(own, now=lambda: at)
        kept.mark_refused(Refusal("monitoring.unclaimed", at, "refused with no claim"))

    return {"recall": ForwarderState(own).refused_at, "remember": remember}


def _record(line: str) -> None:
    """One line of the host's journal, through standard error."""
    print(line, file=sys.stderr, flush=True)


def _with_servers(servers: TimeServers | None, serve: Callable[[], int], wait: bool = True) -> int:
    """Start `servers`, serve, and stop them, waiting first for their answers where `wait` asks.

    A first decision before both servers answer would halt on "no answer yet", so data
    and monitoring, which judge the clock, wait up to `SERVERS_WAIT`. One that still has
    none then halts on it, as it should. Execution passes no wait, because it serves a
    cancel and the kill switch from its start, and no cancel waits on a first answer. Its
    send stage waits instead, at the start of each decision, before it judges a reading.
    """
    if servers is None:
        return serve()
    servers.start()
    if wait:
        servers.wait(SERVERS_WAIT)
    try:
        return serve()
    finally:
        servers.stop()


# The commands


def _serves_no_cancel(component: str, mode: Mode | None = None) -> str:
    """What execution's alarm adds where it ends before its loop: nothing serves a cancel."""
    if component != "execution":
        return ""
    return (
        ". Execution serves no cancel and no kill switch on this machine until the cause is "
        f"fixed, though its unit restarts on its own. Meanwhile, {owner_step(mode)}"
    )


def _refuse(component: str, error: Exception) -> NoReturn:
    """End a command on a setting it cannot use: one line, and an alarm line beside it."""
    print(f"ithildin: {error}", file=sys.stderr)
    LogAlerts(component).alarm(
        SETTING(
            f"{error}. Fix it, then start the unit again{_serves_no_cancel(component)}",
            scope=component,
        )
    )
    raise SystemExit(EXIT_SETTING) from None


def _settings(component: str = "ithildin") -> Settings:
    try:
        return read_settings()
    except SettingError as error:
        _refuse(component, error)


def _clients(settings: Settings, component: str = "ithildin") -> AwsClients:
    """The clients over the settings' credential file, which must be readable at the start."""
    try:
        return AwsClients(settings.environment.region, _path(settings.credentials, "credentials"))
    except CredentialFileError as error:
        _refuse(component, error)


def _stop_on_sigterm() -> threading.Event:
    """An event that SIGTERM sets, from a thread of its own rather than from the handler.

    Python runs a signal's handler on the main thread, between two of its
    bytecodes. `Event.set` takes the event's lock, which is not reentrant, and
    the main thread holds that lock for a few bytecodes inside every
    `stop.wait()`. A handler that set the event itself would then wait on a lock
    its own thread holds, and the worker would hang until killed rather than end
    with code 0. So the handler only writes a byte to a pipe, which takes no
    lock, and a daemon thread that reads the pipe sets the event.

    Each call keeps a pipe and a thread for the life of the process, so a command
    calls it once. A child forked after it keeps the pipe but not the thread, so
    nothing forks once it is armed.
    """
    stop = threading.Event()
    read, write = os.pipe()
    # A burst of signals that fills the pipe drops the extra bytes rather than blocking the
    # main thread, since one byte already stops the worker.
    os.set_blocking(write, False)

    def on_sigterm(*_: object) -> None:
        with suppress(BlockingIOError):
            os.write(write, b"\0")

    def set_on_byte() -> None:
        os.read(read, 1)
        stop.set()

    threading.Thread(target=set_on_byte, name="sigterm", daemon=True).start()
    signal.signal(signal.SIGTERM, on_sigterm)
    return stop


def _beat(path: Path | None) -> Callable[[], None]:
    if path is None:
        return lambda: None

    def beat() -> None:
        path.touch()

    return beat


@dataclass(frozen=True)
class Parts:
    """What one worker's core is handed in its environment, as `parts_for` builds it."""

    worker: Worker
    clock: Clock | None
    servers: TimeServers | None
    lake: DataBuckets | None
    mirror: Path
    measured: bool
    # The reader of the VM's own load, for monitoring alone.
    host: Host | None = None
    # The reader of the broker key, for execution on paper alone.
    key: Callable[[], str] | None = None
    # The process's runner as the host handed it in, for execution alone, and the folder
    # of each execution instance's stop records.
    runner: Runner | None = None
    stops: Path | None = None
    # The host's list of the VMs the group has ended, for execution in AWS alone.
    ended: Path | None = None
    # `core.load_strategies`' refusal of the deployment's strategy files, where no stage table
    # builds. `worker.table` is then `deployment.switch_table`, which holds no stage.
    unloaded: Halt | None = None
    # The ARN STS names execution's login by, which its pull of the kill switch for an order
    # it did not send journals, for execution in AWS alone.
    caller: Callable[[], str] | None = None
    # The text of each reference file the deployment's bundle adds rows to, for data alone.
    added: Mapping[str, str] = NOTHING_ADDED


# The workers whose clock is the machine's, judged against the time servers.
_TIMED = ("data", "execution", "monitoring")


def parts_for(
    settings: Settings,
    component: str,
    stop: threading.Event,
    clients: AwsClients | None = None,
    timer: Timer | None = None,
    alerts: Alerts | None = None,
    runs: Runs | None = None,
) -> Parts:
    """Every adapter `component`'s core takes in the environment `settings` names.

    It is the one place a command wires its adapters, so a test that hands it
    stand-in clients checks the wiring a VM runs. Monitoring is handed its
    `alerts`, the push topic's, and every other component writes to the journal.
    `runs` is what the deployment runs where the caller has worked it out already.
    Otherwise it is worked out here, before any adapter is built, and halts as
    `deployment.what_runs` says.
    """
    place = settings.environment
    timer = timer or SystemTimer()
    alerts = alerts or LogAlerts(component)
    runs = runs or what_runs(place)
    unloaded: Halt | None = None
    try:
        table = runs.table()
    except Halt as halt:
        # Execution serves the kill switch over a table of no stage, and `serve` stops the rest.
        table, unloaded = switch_table(), halt
    queue: Queue
    if place.machine is not None:
        store: BlobStore = _folder(settings, table)
        queue = PipeQueue(_path(settings.pipes, "pipes"), component)
    else:
        clients = clients or _clients(settings, component)
        store = S3Store(clients.s3(), place.bucket)
        sqs = clients.sqs()
        queue = SqsQueue(
            sqs,
            clients.queue_url(sqs, place.queue_name(component)),
            visibility_timeout=place.visibility,
        )
    storage = Storage(
        store,
        timer=timer,
        pause=time.sleep,
        retry=RETRY,
        alerts=alerts,
        owner_step=owner_step(place.mode),
    )
    day = trading_day(timer.now())
    worker = Worker(
        mode=place.mode,
        deployment=place.deployment.name,
        account=place.deployment.account,
        run=run_part(place.mode, day, day),
        store=store,
        storage=storage,
        queue=queue,
        bucket=place.bucket,
        table=table,
        timer=timer,
        alerts=alerts,
        beat=_beat(settings.heartbeat),
        stop=stop,
        stress_moves=runs.source.stress_moves,
        release_file=settings.release_file,
        boot=settings.boot,
        load=partial(release_load, place) if component == "monitoring" else None,
        executions=settings.executions,
        bundle=runs.bundle,
    )
    asked = place.machine.time_servers if place.machine is not None else TIME_SERVERS
    servers = TimeServers(asked, now=timer.now) if component in _TIMED else None
    clock = WallClock(timer, servers=servers) if servers is not None else None
    lake = data_lake(settings, clients) if component == "data" else None
    host = ProcHost() if component == "monitoring" else None
    key = None
    if component == "execution" and place.mode is Mode.PAPER and clients is not None:
        # Read at each build of the broker, so a rotated key needs no restart.
        key = clients.secret(key_name(place.name)).read
    runner, stops = (settings.runner, STOPS) if component == "execution" else (None, None)
    ended = ENDED if component == "execution" and place.machine is None else None
    caller = clients.caller if component == "execution" and clients is not None else None
    return Parts(
        worker,
        clock,
        servers,
        lake,
        settings.mirror,
        measures(place.mode),
        host,
        key,
        runner,
        stops,
        ended,
        unloaded,
        caller,
        runs.source.reference if component == "data" else NOTHING_ADDED,
    )


def supervisor_storage(store: BlobStore, timer: Timer, alerts: Alerts, mode: Mode) -> Storage:
    """The `Storage` the supervisor writes through, which shadow's evening match shares."""
    return Storage(
        store,
        timer=timer,
        pause=time.sleep,
        retry=RETRY,
        alerts=alerts,
        owner_step=owner_step(mode),
    )


def supervisor_store(
    settings: Settings, table: Table, clients: AwsClients | None = None
) -> tuple[BlobStore, AwsClients | None]:
    """The store the supervisor reads and writes, and the AWS clients it was built from.

    One machine's folder takes no clients, so the second value is None there. Shadow's
    evening match reads the same store through this, so the two cannot pick apart.
    """
    place = settings.environment
    if place.machine is not None:
        return _folder(settings, table), None
    clients = clients or _clients(settings, "supervisor")
    return S3Store(clients.s3(), place.bucket), clients


def supervisor_for(
    settings: Settings,
    stop: threading.Event,
    clients: AwsClients | None = None,
    timer: Timer | None = None,
    table: Table | None = None,
    runs: Runs | None = None,
) -> Supervisor:
    """The supervisor of the environment `settings` names, reading its release from the pin.

    `table` is the deployment's stage table where the caller has built it already, as
    `supervise` does so that only the strategy files' refusal reads as one. `runs` is
    what the deployment runs, worked out here where the caller has not.
    """
    place = settings.environment
    timer = timer or SystemTimer()
    alerts = LogAlerts("supervisor")
    runs = runs or what_runs(place)
    table = table if table is not None else runs.table()
    ready: Callable[[], None]
    store, clients = supervisor_store(settings, table, clients)
    if clients is None:
        # The session-ready check is a CloudWatch alarm, which one machine with no AWS has none of.
        ready = _no_ready
        # The restart switches are files under the store's folder, which the host reads too.
        switches = folder_switches(_path(settings.store, "store"))
    else:
        ready = CloudWatchReady(clients.cloudwatch(), place.deployment.name)
        # Two tries, so one dropped connection does not page.
        switches = parameter_switches(clients.parameters(tries=2), place.name)
    storage = supervisor_storage(store, timer, alerts, place.mode)
    return Supervisor(
        mode=place.mode,
        deployment=place.deployment.name,
        account=place.deployment.account,
        store=store,
        storage=storage,
        table=table,
        schedules=runs.schedules,
        release=settings.release(),
        boot=settings.boot,
        timer=timer,
        alerts=alerts,
        release_file=settings.release_file,
        wait=stop.wait,
        ready=ready,
        # Only a VM's provisioning step writes the launch file, so a machine with no AWS hands
        # in none, and a change of machine there counts as unplanned.
        launch=read_launch(LAUNCH) if place.machine is None else None,
        switches=switches,
        costs=stated_costs(table),
        registrations=runs.source.registrations,
        bundle=runs.bundle,
    )


def _no_ready() -> None:
    """The session-ready report of an environment with no CloudWatch, which sends nothing."""


def _path(value: Path | None, key: str) -> Path:
    """A folder the settings of an environment on one machine must name, which they checked."""
    if value is None:
        raise SettingError(f"the settings name no {key}")
    return value


def data_lake(settings: Settings, clients: AwsClients | None) -> DataBuckets:
    """The buckets of marketlake's that data reads, in the environment `settings` names.

    A machine of its own reads folders, and every other environment reads S3
    through `clients`, which it then needs.
    """
    place = settings.environment
    if place.machine is not None:
        return data_buckets(place.mode, folder=_path(settings.lake, "lake"), on_one_machine=True)
    if clients is None:
        raise ValueError("an environment in AWS reads marketlake's bucket through its clients")
    return data_buckets(
        place.mode,
        client=clients.s3(),
        bucket=settings.lake_bucket,
        prefix=settings.lake_prefix,
    )


def _folder(settings: Settings, table: Table) -> FolderStore:
    """The folder that plays an environment's bucket, announcing each write down its pipes."""
    place = settings.environment
    return FolderStore(
        _path(settings.store, "store"),
        bucket=place.bucket,
        routes=routes(table, place.deployment.name),
        pipes=_path(settings.pipes, "pipes"),
    )


def serve(
    settings: Settings,
    component: str,
    stop: threading.Event,
    clients: AwsClients | None = None,
    timer: Timer | None = None,
    alerts: Alerts | None = None,
    refused_at: Callable[[], datetime | None] = lambda: None,
    own: Path | None = None,
) -> int:
    """Run `component`'s worker in the environment `settings` names, and return its exit code."""
    place = settings.environment
    try:
        runs = what_runs(place)
    except Halt as halt:
        return _unknown(place, component, alerts or LogAlerts(component), halt)
    parts = parts_for(settings, component, stop, clients, timer, alerts, runs)
    worker = parts.worker
    if parts.unloaded is not None:
        return _unloaded(settings, component, parts, runs, parts.unloaded)
    if component == "monitoring":
        return run_monitoring(
            worker,
            clock=parts.clock,
            servers=parts.servers,
            refused_at=refused_at,
            own=own,
            host=parts.host,
        )
    if component == "data":
        if parts.lake is None or parts.clock is None:
            raise RuntimeError("data's parts hold no lake or no clock")
        return run_data(
            worker,
            clock=parts.clock,
            measured=parts.measured,
            lake=parts.lake,
            mirror=parts.mirror,
            servers=parts.servers,
            added=parts.added,
        )
    if component == "execution":
        if parts.clock is None:
            raise RuntimeError("execution's parts hold no clock")
        return run_execution(
            worker,
            clock=parts.clock,
            measured=parts.measured,
            servers=parts.servers,
            key=parts.key,
            runner=parts.runner,
            stops=parts.stops,
            ended=parts.ended,
            caller=parts.caller,
            started=settings.unit_started,
        )
    cores = {"alpha": run_alpha, "cost": run_cost, "risk": run_risk, "portfolio": run_portfolio}
    return cores[component](worker)


def _pulled_first(place: Environment) -> str:
    """The pull, what ends it, its clear, and the broker's step where nothing served it.

    Every unit's pull is one entry, so one unit that starts well does not end it.
    """
    account = place.deployment.account
    return (
        f"{pull_step(account, STRATEGIES_UNKNOWN_ENTRY)} and a reason saying it ends once each "
        f"unit that raised this alarm has started without it and {SENDS_ENDED}, and clear it "
        f"then with {clear_step(account, STRATEGIES_UNKNOWN_ENTRY)}. {SEND_ENDS}. The pull's "
        "output says whether "
        f"anything served it. Where nothing did, {site_step(place.mode, _CHECK_AND_CANCEL)}"
    )


def _unknown(place: Environment, component: str, alerts: Alerts, halt: Halt) -> int:
    """Alarm that nothing says what `place` runs, or its bundle is refused, and return 6."""
    scope = f"{component}@{place.deployment.name}"
    again = (
        "The unit starts execution again on its own, and this repeats until then"
        if component == "execution"
        else "The unit does not start again on its own in this session"
    )
    alerts.alarm(
        STRATEGIES_UNKNOWN(
            f"{scope}: {halt.reason}, so {component} runs nothing. No process that starts on this "
            "sends an order, measures a loss stop or serves a cancel or the kill switch. "
            "A process that started earlier may still send orders, so pull the kill switch at "
            f"once with {_pulled_first(place)}. "
            f"{_NEXT_START}. {again}",
            scope=scope,
        )
    )
    return EXIT_PLAN


def _unloaded(settings: Settings, component: str, parts: Parts, runs: Runs, unloaded: Halt) -> int:
    """Serve `component` where the deployment's strategy files do not load, as #307 asks.

    Execution serves the kill switch alone, through `run_switch`. Every other
    worker alarms naming the file and ends with `EXIT_PLAN`, which its unit does
    not restart into.
    """
    worker = parts.worker
    if component == "execution":
        if parts.clock is None:
            raise RuntimeError("execution's parts hold no clock")
        try:
            # The release the plan names, which the supervisor reads from the same pin.
            release = settings.release()
        except SettingError as error:
            _refuse(component, error)
        return run_switch(
            worker,
            unloaded=unloaded,
            schedules=runs.schedules,
            release=release,
            hashes=runs.hashes(),
            clock=parts.clock,
            measured=parts.measured,
            servers=parts.servers,
            key=parts.key,
            runner=parts.runner,
            caller=parts.caller,
        )
    scope = f"{component}@{worker.deployment}"
    worker.alerts.alarm(
        STRATEGY_UNLOADED(
            f"{scope}: {unloaded.reason}, so no stage table builds and {component} runs no "
            "stage. Execution serves cancels and the kill switch "
            "only where it started on these files. Where it did not, nothing serves them. "
            f"Meanwhile, {owner_step(worker.mode)}. A release whose strategy files load ends "
            "this, and a pin moved now takes the next session. On a host, where the supervisor "
            "did not raise this alarm too, the fault is outside the files, and a start of this "
            "unit reads them again. The unit does not restart in this session until a person "
            "starts it",
            scope=scope,
        )
    )
    return EXIT_PLAN


def supervise(
    settings: Settings,
    stop: threading.Event,
    clients: AwsClients | None = None,
    timer: Timer | None = None,
) -> Outcome:
    """Run the supervisor of the environment `settings` names, for today's run."""
    timer = timer or SystemTimer()
    place = settings.environment
    scope = f"supervisor@{place.deployment.name}"
    account = place.deployment.account
    try:
        # Before the supervisor is built, because an empty schedule on a holiday would read as
        # no session due.
        runs = what_runs(place)
    except Halt as halt:
        LogAlerts("supervisor").alarm(
            STRATEGIES_UNKNOWN(
                f"{scope}: {halt.reason}, so the supervisor writes no plan and no local release "
                "file. No process that starts on this sends an order, measures a loss stop or "
                "serves the kill switch. Workers this machine released earlier in the session run "
                "on with no supervisor and may send orders, so pull the kill switch at once with "
                f"{_pulled_first(place)}. "
                f"{_NEXT_START}. The unit does not restart on its own",
                scope=scope,
            )
        )
        return Outcome(EXIT_PLAN, halt.reason)
    try:
        table = runs.table()
    except Halt as halt:
        LogAlerts("supervisor").alarm(
            STRATEGY_UNLOADED(
                f"{scope}: {halt.reason}, so no stage table builds, and the supervisor writes "
                "no plan and no local release file. The host starts no worker without that "
                "file, but workers this machine released earlier in the session run on with no "
                "supervisor and may send orders. So pull the kill switch at once with "
                f"{pull_step(account, STRATEGY_UNLOADED_ENTRY)} and a reason saying it ends "
                "once a start of the supervisor's unit writes the local release file again, "
                "which a start that fails leaves as it was, and clear it then with "
                f"{clear_step(account, STRATEGY_UNLOADED_ENTRY)}. The pull's output says "
                f"whether anything served it, and meanwhile, {owner_step(place.mode)}. A "
                "release whose strategy files load ends this, and a pin moved now takes the "
                "next session, because the supervisor's unit reads the pin the session's "
                "start resolved. So a start of this unit alone in this session reads the "
                "same release again, which clears only a fault outside the files. The unit "
                "does not restart on its own",
                scope=scope,
            )
        )
        return Outcome(EXIT_PLAN, halt.reason)
    supervisor = supervisor_for(settings, stop, clients, timer, table=table, runs=runs)
    return supervisor.run(trading_day(timer.now()))


def _main(component: str) -> None:
    settings, stop = _settings(component), _stop_on_sigterm()
    raise SystemExit(serve(settings, component, stop))


def data_main() -> None:
    _main("data")


def alpha_main() -> None:
    _main("alpha")


def cost_main() -> None:
    _main("cost")


def risk_main() -> None:
    _main("risk")


def portfolio_main() -> None:
    _main("portfolio")


def execution_main() -> None:
    _main("execution")


def _pager(
    environment: str,
    address: str,
    post: Post,
    count: DayCount,
    refused: Callable[[Refusal], None] = lambda refusal: None,
    record: Callable[[Alarm], None] = lambda alarm: None,
) -> Pager:
    return Pager(
        environment=environment,
        address=address,
        post=post,
        repeats=Repeats(PAGE_AGAIN_FIRST, PAGE_AGAIN_FIRST_FOR, PAGE_AGAIN_LATER, CAUSE_ENDS_AFTER),
        load=Load(PAGES_A_DAY, PAGES_WARN_AT),
        count=count,
        refused=refused,
        record=record,
    )


def refused_since(forwarder_state: Path) -> Callable[[], datetime | None]:
    """When the forwarder's marker says its latest push was refused, read through its own reader."""
    return ForwarderState(forwarder_state).refused_at


def monitoring_alerts(
    settings: MonitoringSettings,
    timer: Timer,
    post: Post = https_post,
    ping_post: PingPost = https_ping,
) -> NtfyAlerts:
    """Monitoring's channel: the push topic, with its count beside the forwarder's, and its ping.

    Its pages count in a file in monitoring's own state directory, with the
    forwarder's added for the warning, since both post from one address. Each
    push the server refuses is one `MONITORING` line of the host's journal, unless
    the journal cannot take it, naming
    the cause, the time and the answer and never the address, which is where the
    dead-man check's description sends the owner. The ping goes through
    `ping_post`, which returns the answer's body too, so a ping healthchecks.io
    did not record reads as refused.
    """
    count = SummedDayCount(
        FileDayCount(settings.state / "pages.json"),
        ForwarderState(settings.forwarder_state).pages_on,
    )

    def refused(refusal: Refusal) -> None:
        said = {"refused": refusal.cause, "at": refusal.at.isoformat(), "answer": refusal.answer}
        try:
            _record("MONITORING " + json.dumps(said, sort_keys=True))
        except Exception:
            # A journal that cannot take the line changes no push's outcome.
            pass

    pager = _pager(
        settings.worker.environment.name,
        settings.push_address,
        post,
        count,
        refused,
        lambda alarm: _record(monitoring_line(alarm)),
    )
    return NtfyAlerts(
        pager,
        timer.now,
        ping=dead_man_ping(settings.dead_man_address, ping_post),
        record=_record,
    )


def monitoring_main() -> None:
    """Monitoring's worker, which alone of the workers pages and pings through its own channel."""
    try:
        settings = read_monitoring_settings()
    except SettingError as error:
        _refuse("monitoring", error)
    stop = _stop_on_sigterm()
    timer = SystemTimer()
    raise SystemExit(
        serve(
            settings.worker,
            "monitoring",
            stop,
            timer=timer,
            alerts=monitoring_alerts(settings, timer),
            refused_at=refused_since(settings.forwarder_state),
            own=settings.state,
        )
    )


def forwarder_for(
    settings: ForwarderSettings, post: Post = https_post, follow: bool = True
) -> Forwarder:
    """The host's forwarder for the environment `settings` names, posting through `post`.

    With `follow` false its journal ends at the last line written, as `--once` needs.
    """
    state = ForwarderState(settings.state)
    pager = _pager(
        settings.environment.name,
        settings.address,
        post,
        state.count(),
        refused=state.mark_refused,
        record=_forwarder_line,
    )
    return Forwarder(
        journal=Journalctl(directory=settings.journal, follow=follow).entries,
        pager=pager,
        state=state,
        beat=_beat(settings.heartbeat),
        record=_forwarder_line,
    )


def _forwarder_line(alarm: Alarm) -> None:
    """One of the forwarder's own alarms, as an `ALARM` line of the forwarder's own unit.

    The forwarder pages `ALARM` lines of the runtime's units alone, so it never pages this one.
    """
    LogAlerts("forwarder").alarm(alarm)


@contextmanager
def _ends_within(seconds: float) -> Iterator[None]:
    """End the process with an error where the block still runs after `seconds`.

    A thread ends it, because a call that hangs, such as a push's name lookup, lets
    no exception in, and the push catches every `Exception` of its own.
    """

    done = threading.Event()

    def end() -> None:
        if done.wait(seconds):
            return
        print(
            f"ithildin-forwarder: still running after {seconds:.0f} seconds, so a line may "
            "have paged nobody",
            file=sys.stderr,
            flush=True,
        )
        os._exit(1)

    threading.Thread(target=end, name="ends-within", daemon=True).start()
    try:
        yield
    finally:
        done.set()


def forwarder_main() -> None:
    """Forward the runtime's alarm lines until the journal ends, which ends with an error.

    With `--once` it pages the lines that wait, then ends.
    """
    try:
        settings = read_forwarder_settings()
    except SettingError as error:
        _refuse("forwarder", error)
    if "--once" in sys.argv[1:]:
        try:
            with _ends_within(ONCE_ENDS):
                forwarder_for(settings, follow=False).once()
        except (JournalEnded, NotSent) as error:
            raise SystemExit(f"ithildin-forwarder: {error}") from None
        return
    forwarder_for(settings).run()


def supervisor_main() -> None:
    settings, stop = _settings("supervisor"), _stop_on_sigterm()
    try:
        outcome = supervise(settings, stop)
    except SettingError as error:
        _refuse("supervisor", error)
    print(f"ithildin-supervisor: {outcome.line}")
    raise SystemExit(outcome.code)
