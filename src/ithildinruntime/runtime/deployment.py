"""Each environment and deployment the release knows, and the one stage table of a deployment.

07-deployment.md's rule that the environment is read once, at the edge, puts one
table in the release: each environment's bucket, queues and deployments, and
each deployment's account alias. The mode follows from the environment. A
VM's provisioning step names only which environment it is in, and the entry
points read everything else here, so a module is handed a store, a queue and
an alert channel and never the environment's name.

1. **What the table holds.** Names, and no secret. Each environment on AWS takes
   its bucket, region and account from `core.ACCOUNTS`, the one copy the `ithildin`
   tool reads too. The account alias is the
   platform's own, and the broker account behind it stays under the
   environment's parameter path, because the image and this repository are
   public. marketlake's bucket and prefix are machine values the provisioning
   step writes, as `runtime/settings.py` says.
2. **The one stage table.** `stage_table` puts every worker's rows together for
   the strategies a deployment names, monitoring's after every row it reads,
   execution's read after the close after monitoring's, which reads none of its
   results so no decision's ping waits for the close, the daily report after it,
   which reads the close's result, and the comparison with a replay of the same
   day last, which reads the send stage's, with a `Hears` row of
   the run's stop for each worker and one of the account's kill switch for
   execution. Every worker builds its table here, and #202 generates a
   deployment's routes file from the same one, so no second table drifts.
   Where the deployment's strategy files do not load, execution builds
   `switch_table` instead, which holds no stage and hears only execution's two
   control blobs, from the same `Hears` rows, so it serves the kill switch
   alone, as #307 asks.
3. **The load the release allows lives here.** `release_load` judges the day's
   decisions, the portfolios in an environment and the deployments on a VM
   group against the limits below, which move only by a merge, and monitoring's
   watch pages what it finds. It reads the one environment the machine is in and
   the plan, never all of `ENVIRONMENTS`, because each environment reads only its
   own entry. It takes a sequence of deployments, so a test can feed it more than
   the one `Environment` holds. Monitoring is handed it bound to the environment,
   the one exception to the rule above, because the plan is known only once
   monitoring's worker is built, and a computation that fails must page from the
   watch rather than stop the worker. Monitoring never reads which environment it
   is in.
4. **Schedules live here.** design.md's `### Strategies, schedules and
   decisions` leaves where schedules live to #11. A schedule here stays outside
   its strategy's hash, so changing one moves no hash, until #11 folds the
   schedule into the strategy's file.
4. **So do the schedules that resolve New York time on their own.** Each
   deployment pins its dead-man check's cron expression, which the owner sets
   by hand on healthchecks.io, and `tests/test_schedules.py` fails a release
   whose schedules give `core.check_cron` another one, so a moved schedule is
   caught before its session. The host's timer starts each weekday's run at
   `SESSION_TIMER`, and the session-ready check is due `SESSION_READY_MARGIN`
   after it. Each environment's timer unit and its apply of the session-ready
   module, which infra/shadow/session_ready.tf instantiates on shadow, read these
   through `timer_calendar` and `ready_schedule`. The host's stop timer stops the run's units at
   `SESSION_STOP`, through `stop_calendar`, and `runtime/units.py` writes both
   timers.
5. **One row runs on one machine with no AWS.** The `ci` row names `OnOneMachine`,
   so its store is a folder, its queues are named pipes and its lake is a folder,
   each at a path its settings name, and its time servers are the stand-ins CI's
   units check starts. Its mode is shadow, and it names the alias `ci1`, which
   `core.ACCOUNTS` holds no row for, so the `ithildin` tool cannot reach it. It
   exists so the real unit files can run in CI, as #320 asks, and the choice
   lives in this table rather than in a mode check in a command.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from pathlib import Path
from types import MappingProxyType

from ithildinruntime.adapters.time_servers import TimeServer
from ithildinruntime.core import (
    ACCOUNTS,
    BUNDLE_STRATEGIES,
    DRILL_STRATEGIES,
    NO_BYTES,
    STRATEGIES,
    BeforeClose,
    EventKind,
    ExchangeTime,
    Halt,
    Mode,
    Plan,
    Route,
    ScheduleTime,
    Session,
    SessionTable,
    StrategyConfig,
    StrategySource,
    load_sessions,
    load_strategies,
    read_bundle,
)
from ithildinruntime.monitoring import NEAR, LoadFinding

from .alpha_worker import alpha_rows
from .cost_worker import cost_rows
from .data_worker import DATA_ROW
from .execution_worker import CLOSE_ROW, RECOVER_ROW, SEND_ROW
from .loop import Hears, Table, routes
from .monitoring_worker import REPLAY_ROW, REPORT_ROW, monitoring_row
from .portfolio_worker import portfolio_row
from .risk_worker import RISK_ROW

__all__ = [
    "AFTER_SWEEP_EVERY",
    "AFTER_SWEEP_FIRST",
    "AFTER_SWEEP_LAST",
    "DECISIONS_A_MINUTE",
    "ENVIRONMENTS",
    "GROUP_LIMIT",
    "IMAGE",
    "PLANNING_LEVEL",
    "RELEASE_REPLAY_EVERY",
    "RELEASE_REPLAY_FIRST",
    "RELEASE_REPLAY_GRACE",
    "RELEASE_REPLAY_LAST",
    "RELEASE_REPLAY_SLICE",
    "RELEASE_REPLAY_STOP",
    "SESSION_READY_MARGIN",
    "SESSION_STOP",
    "SESSION_TIMER",
    "STOP_ROUTE",
    "SWITCH_ROUTE",
    "WORKERS",
    "FROM_IMAGE",
    "Deployment",
    "Environment",
    "FromBundle",
    "OnOneMachine",
    "Runs",
    "broker_path",
    "deployment_table",
    "listed_routes",
    "environment",
    "key_name",
    "ready_schedule",
    "release_load",
    "stage_table",
    "stop_calendar",
    "switch_table",
    "timer_calendar",
    "what_runs",
]

# The end of the run's stop's key, which every worker hears. An account's loss stop
# ends the same way, so it wakes each worker too, which reads the exact stop key its
# plan names and finds nothing to do.
STOP_ROUTE = "/stop.json"
# The end of every account's kill switch's key, `core.kill_switch_key`'s form.
SWITCH_ROUTE = "/switch.json"
# Every worker, by the component its rows name, in the order a person reads them.
WORKERS = ("data", "alpha", "cost", "risk", "portfolio", "execution", "monitoring")
# When the host's timer starts each weekday's run, on the exchange's clock: half an hour before
# the open, time for the hold and the plan. A working value until shadow measures the start, as
# docs/what-a-person-runs.md's `#### Measure the session timer's start` says, on #324.
SESSION_TIMER = ExchangeTime(time(9, 0))
# How long after the timer the session-ready check is due, before the first decision, at 10:00.
SESSION_READY_MARGIN = timedelta(minutes=30)
# When the host's stop timer stops every unit of the run, on the exchange's clock. The run ends at
# the later of the close and its last ping-only entry, and the supervisor stalls the run
# `STALL_AFTER_CLOSE`, an hour, after that, so 17:00 on a full day. Half an hour past that lets
# the supervisor store its stop, or its stall, first. `tests/test_host_units.py` holds it past
# that bound on every day the session table holds.
SESSION_STOP = ExchangeTime(time(17, 30))
# On shadow, the first try of the evening step that fills an order on the close once marketlake's
# 18:30 sweep has stored the session's official close, on the exchange's clock. marketlake's
# sweep starts at 18:30 whatever the close, as l3a0/marketlake#962 publishes, and its upload of
# the bars follows from about 18:32, so ten minutes gives it room on a usual night.
AFTER_SWEEP_FIRST = ExchangeTime(time(18, 40))
# The last try. marketlake's evening upload can run past 20:00 on a night it retries a failed
# seal or upload, as its README's deploy window says, so the tries run well past that.
AFTER_SWEEP_LAST = ExchangeTime(time(21, 40))
# How often the timer tries, which is also how long one try may take before the next.
AFTER_SWEEP_EVERY = timedelta(minutes=10)
# On paper, when a newer release's replay of an open sample's sessions first starts, on the
# exchange's clock. It is `SESSION_STOP` and the 780 seconds `ithildin-stop.service` may take,
# so the replay never runs beside a session's workers.
RELEASE_REPLAY_FIRST = ExchangeTime(time(17, 45))
# The last start of the night, and how often it starts.
# A promotion lands from 18:00 in winter and 19:00 in summer, so a release waits minutes.
RELEASE_REPLAY_LAST = ExchangeTime(time(7, 45))
RELEASE_REPLAY_EVERY = timedelta(minutes=15)
# When a try ends between two decisions, and how long after its end the program ends itself where
# one decision never returns. That is by 08:45, whenever the try started, which leaves 15 minutes
# before the next session's 09:00 start.
RELEASE_REPLAY_STOP = ExchangeTime(time(8, 40))
RELEASE_REPLAY_GRACE = timedelta(minutes=5)
# How long one try replays before it ends for the next to go on, under the pin that then stands.
RELEASE_REPLAY_SLICE = timedelta(minutes=45)
# The repository every environment on AWS pulls the release's image from, by digest.
IMAGE = "ghcr.io/l3a0/ithildin-runtime"
# The exchange's zone, which both schedules below name, as healthchecks.io's check does.
_ZONE = "America/New_York"

# The 1x limit of one deployment's decisions, from its own path of about a second on S3 and
# its event delivery for each, as design.md's performance quality says. A session's limit is
# its length in minutes, 390 on a full day and 210 on a half day.
DECISIONS_A_MINUTE = 1
# Portfolios in an environment at which the rewrite's planning starts, 75% of the 10 the
# design promises, rounded up, as design.md's `## Design for 10x, plan the rewrite before
# 100x, build at 1x` proposes.
PLANNING_LEVEL = 8
# Deployments a VM group holds. design.md proposes it for #11, to be measured on paper. It
# stays one until that measurement, so a second listed for a group pages.
GROUP_LIMIT = 1


@dataclass(frozen=True)
class Deployment:
    """One deployment: its account's alias, its strategies and when each decides."""

    name: str
    account: str
    schedules: Mapping[str, tuple[ScheduleTime, ...]]
    # The dead-man check's cron expression on healthchecks.io, in New York time, as the owner
    # set it by hand. `tests/test_schedules.py` holds it equal to `core.check_cron(schedules)`.
    check_cron: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "schedules", MappingProxyType({k: tuple(v) for k, v in self.schedules.items()})
        )
        if not self.schedules:
            raise ValueError(f"deployment {self.name} names no strategy")

    @property
    def strategies(self) -> tuple[str, ...]:
        return tuple(sorted(self.schedules))


# The answer that says a deployment runs the strategies the release's own image holds.
FROM_IMAGE = "image"


@dataclass(frozen=True)
class FromBundle:
    """The answer that says a deployment runs one bundle: its SHA-256, and the bytes read."""

    sha256: str
    data: bytes = field(repr=False)


@dataclass(frozen=True)
class OnOneMachine:
    """An environment that runs on one machine with no AWS, which only CI's units check does.

    Its store, its queues' folder and its lake are folders, at the paths the settings name
    as `store`, `pipes` and `lake`. Its time servers are the stand-ins the check starts, and
    its image comes from the registry the check starts, so the units the check runs differ
    from shadow's only in the folders they mount, the repository they pull from, and the
    provisioning step's units and pin check, which the check stands in for.
    """

    time_servers: tuple[TimeServer, ...]
    image: str


@dataclass(frozen=True)
class Environment:
    """One environment: its mode, its bucket, its queues' prefix and its one deployment."""

    name: str
    mode: Mode
    region: str
    bucket: str
    queue_prefix: str
    deployment: Deployment
    # Seconds a received message stays hidden before SQS hands it out again.
    visibility: int = field(default=60)
    # Set only for the row that runs on one machine with no AWS.
    machine: OnOneMachine | None = None
    # Whether the environment runs the release's layer: each container's unit and the code
    # root runs for it, from the pinned image, which the pin step installs. Off, its VM apply
    # installs every host file, as before #726. `runtime/units.py` writes the VM's layer alone
    # where it is on, and every file where it is off.
    layered: bool = False
    # Where the deployment's strategies come from, `FROM_IMAGE` or a `FromBundle`. A row that
    # says neither halts every process, since nothing else says which was meant.
    strategies_from: str | FromBundle | None = None

    def __post_init__(self) -> None:
        # A live run takes the image's strategies from here, and a row needs no account, so the
        # account table's refusal of a drill strategy on live is checked here as well, before a
        # release ships it. `what_runs` checks what a process is about to run, whatever its source.
        drills = sorted(DRILL_STRATEGIES & set(self.deployment.strategies))
        if self.mode == Mode.LIVE and drills:
            raise ValueError(
                f"environment {self.name} is live and runs the drill strategy {', '.join(drills)}"
            )

    @property
    def image(self) -> str:
        """The repository the host pulls this environment's image from, by digest."""
        return self.machine.image if self.machine is not None else IMAGE

    @property
    def deployments(self) -> tuple[Deployment, ...]:
        """Every deployment the environment lists, which the load alarms count."""
        return (self.deployment,)

    def queue_name(self, component: str) -> str:
        """Each reader's queue is `<prefix>-<reader>`, as the test environment's are."""
        return f"{self.queue_prefix}-{component}"


# Shadow's and paper's one account each, whose bucket, region and deployment `core.ACCOUNTS`
# holds, so the `ithildin` tool, which cannot import this module, reads the same copy.
_SHADOW = ACCOUNTS["shadow1"]
_PAPER = ACCOUNTS["paper1"]
# Paper runs shadow's strategies on shadow's schedules, to confirm the release shadow ran, so
# both rows read these two values and cannot drift apart. Both run the drill strategy alone,
# as `core.accounts` says. The drill decides every 20 minutes from 10:00 to 15:40 New York time,
# 18 times on a full day. A half day drops the times at and after its 13:00 close and keeps 9, as
# `core.plan.decision_on` says. The drill's `[alpha]` section states the same grid, which
# `tests/test_drill_strategy.py` holds equal to this one. The cron names each minute and each
# hour, because `tests/test_schedules.py` reads only that form.
_SHADOWS_SCHEDULES = {
    "drill_rest": tuple(
        ExchangeTime(time(hour, minute)) for hour in range(10, 16) for minute in (0, 20, 40)
    )
}
_SHADOWS_CHECK_CRON = "0,20,40 10,11,12,13,14,15 * * 1-5"

ENVIRONMENTS: Mapping[str, Environment] = MappingProxyType(
    {
        "shadow": Environment(
            name=_SHADOW.environment,
            mode=_SHADOW.mode,
            region=_SHADOW.region,
            bucket=_SHADOW.bucket,
            queue_prefix="ithildin-shadow",
            deployment=Deployment(
                _SHADOW.deployment,
                _SHADOW.name,
                dict(_SHADOWS_SCHEDULES),
                check_cron=_SHADOWS_CHECK_CRON,
            ),
            strategies_from=FROM_IMAGE,
        ),
        # Paper's schedules and dead-man cron are shadow's, above. Its queue prefix is the
        # one infra/modules/bootstrap/main.tf grants paper's roles, `ithildin-paper-*`.
        "paper": Environment(
            name=_PAPER.environment,
            mode=_PAPER.mode,
            region=_PAPER.region,
            bucket=_PAPER.bucket,
            queue_prefix="ithildin-paper",
            deployment=Deployment(
                _PAPER.deployment,
                _PAPER.name,
                dict(_SHADOWS_SCHEDULES),
                check_cron=_SHADOWS_CHECK_CRON,
            ),
            # Paper takes the release's layer from the image, and before shadow does, as
            # docs/design.md's decisions of 2026-12-14 allow while no registered sample is open.
            layered=True,
            strategies_from=FROM_IMAGE,
        ),
        # CI's units check: the real unit files over a folder, named pipes and a lake folder,
        # with stand-in time servers on two documentation addresses the check gives the runner.
        "ci": Environment(
            name="ci",
            mode=Mode.SHADOW,
            region="us-east-1",
            bucket="ithildin-runtime-ci",
            queue_prefix="ithildin-ci",
            deployment=Deployment(
                "ci",
                "ci1",
                {"chan_bollinger": (BeforeClose(20),)},
                check_cron="40 15 * * 1-5",
            ),
            machine=OnOneMachine(
                time_servers=(TimeServer("192.0.2.1", 16), TimeServer("192.0.2.2", 64)),
                image="localhost:5000/ithildin-runtime",
            ),
            # CI's units check installs the release's layer from the image CI built, through
            # the VM layer's own reader and install, so the refusals it runs are a VM's.
            layered=True,
            strategies_from=FROM_IMAGE,
        ),
    }
)


def environment(name: str) -> Environment:
    """The environment the release's table names `name`, or a `KeyError` naming each it knows."""
    try:
        return ENVIRONMENTS[name]
    except KeyError:
        known = ", ".join(sorted(ENVIRONMENTS))
        raise KeyError(f"the release knows no environment {name!r}, only {known}") from None


def broker_path(environment: str) -> str:
    """The path every value of an environment's broker sits under in SSM's parameters."""
    return f"/ithildin/{environment}/broker"


def key_name(environment: str) -> str:
    """The one `SecureString` that holds an environment's broker key, its id and its secret.

    Execution reads it on paper, and both drills on the key read it by this name,
    so a renamed key cannot leave a drill checking another parameter.
    """
    return f"{broker_path(environment)}/key"


def timer_calendar(start: ExchangeTime = SESSION_TIMER) -> str:
    """The host's timer's `OnCalendar` line: every weekday at `start`, in New York time.

    A weekday market holiday starts a run too, whose plan holds its ping-only
    entries, so the timer does not skip one.
    """
    return f"Mon..Fri *-*-* {start.local:%H:%M:%S} {_ZONE}"


def stop_calendar(stop: ExchangeTime = SESSION_STOP) -> str:
    """The host's stop timer's `OnCalendar` line: every weekday at `stop`, in New York time."""
    return f"Mon..Fri *-*-* {stop.local:%H:%M:%S} {_ZONE}"


def ready_schedule(
    start: ExchangeTime = SESSION_TIMER, margin: timedelta = SESSION_READY_MARGIN
) -> tuple[str, str]:
    """When the session-ready check is due, as EventBridge Scheduler's cron and its time zone.

    It is `margin` after the timer on every weekday, the days the timer starts a
    run. A due time past midnight is refused, since the check would fall on the
    next day.
    """
    due = datetime.combine(datetime(2000, 1, 3), start.local) + margin
    if due.date() != datetime(2000, 1, 3).date() or due.second:
        raise ValueError(f"the session-ready check cannot be due at {due:%H:%M:%S} that day")
    return f"cron({due.minute} {due.hour} ? * MON-FRI *)", _ZONE


def stage_table(strategies: Iterable[StrategyConfig]) -> Table:
    """Every worker's rows for `strategies`, with each worker's `Hears` rows.

    Each worker hears the run's stop, and execution the account's kill switch too.
    """
    strategies = tuple(strategies)
    rows = (
        DATA_ROW,
        *alpha_rows(strategies),
        *cost_rows(strategies),
        RECOVER_ROW,
        RISK_ROW,
        portfolio_row(strategies),
        SEND_ROW,
    )
    # The read after the close comes after monitoring's row, which reads none of its results,
    # the daily report after the close, which it reads, and the comparison with the replay last,
    # which monitoring's row reads none of either.
    rows = (*rows, monitoring_row(rows), CLOSE_ROW, REPORT_ROW, REPLAY_ROW)
    return Table(stages=rows, hears=_hears(WORKERS), strategies=strategies)


def listed_routes(deployment: str) -> tuple[Route, ...]:
    """The rules a strategy of a bundle needs, for every id one may take, 4 to an id.

    A rule names a strategy only in its stages' names, so the ids alone give them.
    """
    listed = [StrategyConfig(name, NO_BYTES, (), {}, "") for name in BUNDLE_STRATEGIES]
    named = {f"/{part}/{name}/" for part in ("alpha", "cost") for name in BUNDLE_STRATEGIES}
    return tuple(
        route
        for route in routes(stage_table(listed), deployment)
        if any(part in route.key for part in named)
    )


def _hears(components: Iterable[str]) -> tuple[Hears, ...]:
    """The run's stop for each of `components`, and the account's kill switch for execution."""
    components = tuple(components)
    hears = tuple(Hears(component, EventKind.CREATED, STOP_ROUTE) for component in components)
    if "execution" in components:
        # Execution hears its account's kill switch, whose pass the loop's kept handler runs.
        hears += (Hears("execution", EventKind.CREATED, SWITCH_ROUTE),)
    return hears


def switch_table() -> Table:
    """Execution's table where the deployment's strategy files do not load: no stage at all.

    It hears the run's stop and the account's kill switch, the same two rows
    `stage_table` gives execution, so the loop that keeps the switch's pass
    hears both and runs nothing else. It declares no strategy, so nothing it
    runs names a stage's hashes, and the switch's own blobs name
    `Runs.hashes` instead.
    """
    return Table(stages=(), hears=_hears(("execution",)))


@dataclass(frozen=True)
class Runs:
    """What one deployment runs, whole, from the image or from one bundle.

    `source` gives its strategies, their models' code, their registrations, their stress
    records and the reference rows beside the image's. `schedules` maps each strategy to its
    decision times.
    """

    source: StrategySource
    schedules: Mapping[str, tuple[ScheduleTime, ...]]

    def table(self) -> Table:
        """The stage table, or a halt naming a strategy file of the image's that does not load."""
        return stage_table(self.source.strategies(self.schedules))

    def hashes(self) -> dict[str, str]:
        """Each strategy file's SHA-256, which the kill switch's blobs name where no table builds.

        A file of the image's that cannot be read gets the hash of no bytes, as
        `core.file_hashes` says.
        """
        return self.source.hashes(sorted(self.schedules))


def what_runs(place: Environment) -> Runs:
    """What `place`'s deployment runs, which each process works out once and whole.

    Every caller takes its strategies, schedules, settings, registrations and models from the
    value this gives, and `tests/test_what_runs.py` fails one that reads the image's past it,
    because on an account that runs a bundle that would trade the image's strategies.

    It halts where `place` says neither the image nor a bundle, where the bundle is refused or
    lists nothing for the account, and where a live account would run a drill strategy. A
    strategy file of the image's that does not load halts later, at `Runs.table`, since
    execution still serves the kill switch from the schedules then.
    """
    deployment, chosen = place.deployment, place.strategies_from
    if chosen == FROM_IMAGE:
        # `STRATEGIES` is read when this is called, as `deployment_table` reads it.
        runs = Runs(StrategySource(folder=STRATEGIES), deployment.schedules)
    elif isinstance(chosen, FromBundle):
        bundle = read_bundle(chosen.data, chosen.sha256)
        runs = Runs(StrategySource(bundle), bundle.schedules(deployment.account))
    else:
        raise Halt(
            f"nothing says whether {deployment.name} runs the image's strategies or a bundle's"
        )
    if place.mode is Mode.LIVE and (drills := sorted(DRILL_STRATEGIES & set(runs.schedules))):
        raise Halt(f"{deployment.name} is live and would run the drill strategy {drills[0]}")
    return runs


def deployment_table(deployment: Deployment, folder: Path | None = None) -> Table:
    """The stage table of `deployment`'s own schedules, over the image's strategy files.

    It reads a deployment's row and never a bundle, so a process of an environment takes
    `what_runs` instead. The files are `folder`'s.

    `folder` defaults to `core.STRATEGIES`, read when this is called.
    """
    return stage_table(load_strategies(folder or STRATEGIES, list(deployment.strategies)))


def release_load(
    place: Environment,
    plan: Plan,
    deployments: Sequence[Deployment] | None = None,
    sessions: SessionTable | None = None,
) -> tuple[LoadFinding, ...]:
    """What of the load the release fixes for `place` and `plan` is past its limit.

    `deployments` defaults to every one `place` lists. Every deployment of an
    environment sits on its one VM group today, so the group's count is theirs.
    The decisions are `plan`'s own, counted for each session, because the limit is
    one deployment's, and a sum across deployments would hide one past it.
    """
    listed = tuple(place.deployments if deployments is None else deployments)
    table = sessions or load_sessions()
    found: list[LoadFinding] = []
    by_session: dict[Session, list[datetime]] = {}
    for decision in plan.decisions:
        by_session.setdefault(table.opened_by(decision.at), []).append(decision.at)
    for session, times in sorted(by_session.items(), key=lambda item: item[0].day):
        day = f"{session.day:%Y%m%d}"
        minutes = round((session.close - session.open).total_seconds() / 60)
        limit = minutes * DECISIONS_A_MINUTE
        if _near(len(times), limit):
            found.append(
                LoadFinding(
                    False,
                    "decisions",
                    day,
                    f"{plan.deployment}'s plan for {plan.run} holds {len(times)} decisions in "
                    f"the session of {session.day.isoformat()}, past 75% of its limit of "
                    f"{limit}, a decision a minute over its {minutes} minutes",
                    False,
                )
            )
        gaps = [(b - a).total_seconds() for a, b in zip(times, times[1:], strict=False)]
        shortest = 60 / (DECISIONS_A_MINUTE * NEAR)
        if gaps and min(gaps) < shortest:
            found.append(
                LoadFinding(
                    False,
                    "gap",
                    day,
                    f"{plan.deployment}'s plan for {plan.run} holds two decisions "
                    f"{min(gaps):g} seconds apart in the session of "
                    f"{session.day.isoformat()}, under the {shortest:.0f} seconds that keep "
                    f"them within 75% of the limit of {DECISIONS_A_MINUTE} a minute",
                    False,
                )
            )
    names = ", ".join(d.name for d in listed)
    if len(listed) >= PLANNING_LEVEL:
        found.append(
            LoadFinding(
                True,
                "portfolios",
                str(PLANNING_LEVEL),
                f"the release lists {len(listed)} portfolios in the {place.name} environment "
                f"({names}), at or past the level of {PLANNING_LEVEL} where the rewrite's "
                "planning starts. design.md's `## Design for 10x, plan the rewrite before "
                "100x, build at 1x` says what the rewrite replaces, and proposes holding at "
                "ten portfolios until it lands",
                True,
            )
        )
    # At a limit of one deployment, a second pages. #11 writes the 75% rule for a group when
    # it measures a larger limit on paper.
    if len(listed) > GROUP_LIMIT:
        found.append(
            LoadFinding(
                False,
                "vm_group_deployments",
                str(GROUP_LIMIT + 1),
                f"the release lists {len(listed)} deployments on the {place.name} "
                f"environment's VM group ({names}), past its limit of {GROUP_LIMIT}. A "
                "second group, or a measured limit, comes before another deployment",
                True,
            )
        )
    return tuple(found)


def _near(count: int, limit: int) -> bool:
    """Whether `count` passes 75% of `limit`."""
    return count > limit * NEAR
