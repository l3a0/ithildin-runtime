"""Each environment and deployment the release knows, and the one stage table of a deployment.

07-deployment.md's rule that the environment is read once, at the edge, puts one
table in the release: each environment's bucket, queues and deployments, and
each deployment's account alias. The mode follows from the environment. A
VM's provisioning step names only which environment it is in, and the entry
points read everything else here, so a module is handed a store, a queue and
an alert channel and never the environment's name.

1. **What the table holds.** Names, and no secret. The account alias is the
   platform's own, and the broker account behind it stays under the
   environment's parameter path, because the image and this repository are
   public. marketlake's bucket and prefix are machine values the provisioning
   step writes, as `runtime/settings.py` says.
2. **The one stage table.** `stage_table` puts every worker's rows together
   for the strategies a deployment names, monitoring's last, since it reads
   every other row, with a `Hears` row of the run's stop for each worker and
   one of the account's kill switch for execution. Every worker builds its
   table here, and #202 generates a deployment's routes file from the same one,
   so no second table drifts.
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
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import MappingProxyType

from ithildinruntime.core import (
    STRATEGIES,
    BeforeClose,
    EventKind,
    Mode,
    Plan,
    ScheduleTime,
    Session,
    SessionTable,
    StrategyConfig,
    load_sessions,
    load_strategies,
)
from ithildinruntime.monitoring import NEAR, LoadFinding

from .alpha_worker import alpha_rows
from .cost_worker import cost_rows
from .data_worker import DATA_ROW
from .execution_worker import RECOVER_ROW, SEND_ROW
from .loop import Hears, Table
from .monitoring_worker import monitoring_row
from .portfolio_worker import portfolio_row
from .risk_worker import RISK_ROW

__all__ = [
    "DECISIONS_A_MINUTE",
    "ENVIRONMENTS",
    "GROUP_LIMIT",
    "PLANNING_LEVEL",
    "STOP_ROUTE",
    "SWITCH_ROUTE",
    "WORKERS",
    "Deployment",
    "Environment",
    "deployment_table",
    "environment",
    "release_load",
    "stage_table",
]

# The route of the run's stop, which every worker hears.
STOP_ROUTE = "runs/{deployment}/*/stop.json"
# Every account's kill switch, `core.kill_switch_key`'s form.
SWITCH_ROUTE = "accounts/*/switch.json"
# Every worker, by the component its rows name, in the order a person reads them.
WORKERS = ("data", "alpha", "cost", "risk", "portfolio", "execution", "monitoring")

# The 1x limit of one deployment's decisions, from its own path of about a second on S3 and
# its event delivery for each, as design.md's performance quality says. A session's limit is
# its length in minutes, 390 on a full day and 210 on a half day.
DECISIONS_A_MINUTE = 1
# Portfolios in an environment at which the rewrite's planning starts, 75% of the 10 the
# design promises, rounded up, as design.md's `## Design for 10x, plan the rewrite before
# 100x, build at 1x` proposes.
PLANNING_LEVEL = 8
# Deployments a VM group holds. design.md proposes it for #11, to be measured on paper, and
# at the estimate of 100 MB a process it is one, so a second listed for a group pages.
GROUP_LIMIT = 1


@dataclass(frozen=True)
class Deployment:
    """One deployment: its account's alias, its strategies and when each decides."""

    name: str
    account: str
    schedules: Mapping[str, tuple[ScheduleTime, ...]]

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "schedules", MappingProxyType({k: tuple(v) for k, v in self.schedules.items()})
        )
        if not self.schedules:
            raise ValueError(f"deployment {self.name} names no strategy")

    @property
    def strategies(self) -> tuple[str, ...]:
        return tuple(sorted(self.schedules))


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

    @property
    def deployments(self) -> tuple[Deployment, ...]:
        """Every deployment the environment lists, which the load alarms count."""
        return (self.deployment,)

    def queue_name(self, component: str) -> str:
        """Each reader's queue is `<prefix>-<reader>`, as the test environment's are."""
        return f"{self.queue_prefix}-{component}"


ENVIRONMENTS: Mapping[str, Environment] = MappingProxyType(
    {
        "shadow": Environment(
            name="shadow",
            mode=Mode.SHADOW,
            region="us-east-1",
            bucket="ithildin-runtime-shadow",
            queue_prefix="ithildin-shadow",
            deployment=Deployment("shadow", "shadow1", {"chan_bollinger": (BeforeClose(20),)}),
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


def stage_table(strategies: Iterable[StrategyConfig]) -> Table:
    """Every worker's rows for `strategies`, with each worker's `Hears` rows.

    Each worker hears the run's stop, and execution the account's kill switch too.
    """
    strategies = tuple(strategies)
    rows = (
        DATA_ROW,
        *alpha_rows(strategies),
        *cost_rows(strategies),
        RISK_ROW,
        portfolio_row(strategies),
        RECOVER_ROW,
        SEND_ROW,
    )
    rows = (*rows, monitoring_row(rows))
    hears = tuple(Hears(component, EventKind.CREATED, STOP_ROUTE) for component in WORKERS)
    # Execution hears its account's kill switch, whose pass the loop's kept handler runs.
    hears += (Hears("execution", EventKind.CREATED, SWITCH_ROUTE),)
    return Table(stages=rows, hears=hears, strategies=strategies)


def deployment_table(deployment: Deployment, folder: Path = STRATEGIES) -> Table:
    """The stage table of `deployment`, over the strategy files in `folder`."""
    return stage_table(load_strategies(folder, list(deployment.strategies)))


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
