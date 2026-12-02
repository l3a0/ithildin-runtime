"""Monitoring's row in the stage table and its handler and watch, which `runtime.entry` starts.

Monitoring's stage reads every other stage's result but the read after the
close and the daily report, which page their own halts so no decision's ping
waits for the close, so its row is built from the rows before them, and it
keeps the plan's order. The worker builds one `Pages`, which its stage and its
watch share, so a page the watch owes withholds the stage's ping too. The watch
also takes the plan's ping-only entries, so a holiday's run pings with no
decision. A backtest runs the stage alone, with no watch and no ping, because
its clock is history's and no dead-man check watches it. So a backtest judges
no load either: the watch pages the load the release fixes and reads the VM's
own, as `monitoring/watch.py` says.

The worker also runs the daily report's row, `REPORT_ROW`, where the table holds
it, after the read after the close. In shadow, paper and live its stage and its
ping-only entries read the age of the report and of the outcome match's newest
record, through one `JobAges`. A backtest reads neither, since its one run spans
many sessions and runs no match.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime

from ithildinruntime.core import (
    CLOSE_STAGE,
    MONITORING_STAGE,
    REPORT_STAGE,
    BlobStore,
    Clock,
    Host,
    Mode,
    Plan,
    StageKind,
    Storage,
    Timer,
)
from ithildinruntime.monitoring import (
    DeadMan,
    JobAges,
    LoadFinding,
    MatchJob,
    MonitoringStage,
    Pages,
    PingOnly,
    Pushes,
    ReportJob,
    ReportStage,
    Watch,
)

from .loop import Stage, Table

__all__ = ["REPORT_ROW", "MonitoringWorker", "monitoring_row"]

# The daily report, after the read after the close, which it reads, halted or not.
REPORT_ROW = Stage(REPORT_STAGE, StageKind.DETERMINISTIC, inputs=(CLOSE_STAGE,))


def monitoring_row(rows: Sequence[Stage]) -> Stage:
    """Monitoring's row, which reads every stage of `rows` and keeps the plan's order."""
    return Stage(
        MONITORING_STAGE,
        StageKind.DETERMINISTIC,
        inputs=tuple(row.name for row in rows),
        keeps_order=True,
    )


class MonitoringWorker:
    """Monitoring's handler and its watch for one plan."""

    def __init__(
        self,
        *,
        mode: Mode,
        storage: Storage,
        store: BlobStore,
        alerts: Pushes,
        timer: Timer,
        clock: Clock | None,
        plan: Plan,
        deployment: str,
        table: Table,
        record: Callable[[str], None],
        counts: Callable[[], Mapping[str, tuple[int, int]]] = dict,
        refused_at: Callable[[], datetime | None] = lambda: None,
        recall: Callable[[], datetime | None] = lambda: None,
        remember: Callable[[datetime], None] = lambda at: None,
        load: Callable[[Plan], Sequence[LoadFinding]] | None = None,
        host: Host | None = None,
        boot: str | None = None,
    ) -> None:
        instance = f"monitoring@{deployment}-{secrets.token_hex(4)}"
        record = _guarded(record)
        self.pages = Pages(
            storage=storage,
            store=store,
            alerts=alerts,
            instance=instance,
            now=timer.now,
            recall=recall,
            remember=remember,
            record=record,
        )
        trading = Mode(mode) is not Mode.BACKTEST
        dead_man = (
            DeadMan(
                store=store,
                alerts=alerts,
                deployment=deployment,
                instance=instance,
                now=timer.now,
                refused_at=refused_at,
            )
            if trading
            else None
        )
        # The jobs whose age monitoring reads at each entry: the daily report and the match.
        jobs = (
            JobAges(
                [
                    ReportJob(store, deployment=deployment, mode=mode),
                    MatchJob(store, deployment=deployment, run=plan.run),
                ],
                pages=self.pages,
                deployment=deployment,
                run=plan.run,
            )
            if trading
            else None
        )
        ping_only = (
            PingOnly(
                store=store,
                storage=storage,
                pages=self.pages,
                dead_man=dead_man,
                deployment=deployment,
                run=plan.run,
                pings=plan.pings,
                decisions=[d.at for d in plan.decisions],
                instance=instance,
                now=timer.now,
                record=record,
                jobs=jobs,
            )
            if dead_man is not None and plan.pings
            else None
        )
        self.watch = (
            Watch(
                pages=self.pages,
                store=store,
                deployment=deployment,
                run=plan.run,
                timer=timer,
                clock=clock,
                record=record,
                counts=counts,
                ping_only=ping_only,
                load=None if load is None else lambda: load(plan),
                host=host,
                boot=boot,
            )
            if trading
            else None
        )
        if self.watch is not None:
            # A page refused before a restart is owed again before the first ping.
            self.watch.hold_unsent()
        row = table.stage(MONITORING_STAGE)
        watch = self.watch
        self.handlers = {
            MONITORING_STAGE: MonitoringStage(
                storage,
                pages=self.pages,
                stage=row.name,
                kind=row.kind,
                reads=row.inputs,
                decisions=[d.at for d in plan.decisions],
                deployment=deployment,
                run=plan.run,
                release=plan.release,
                config_hashes=table.hashes_for(row.name),
                live=Mode(mode) is Mode.LIVE,
                dead_man=dead_man,
                watch_silence=watch.silence if watch is not None else lambda: None,
                record=record,
                jobs=jobs,
            )
        }
        if REPORT_STAGE in {stage.name for stage in table.stages}:
            reported = table.stage(REPORT_STAGE)
            self.handlers[REPORT_STAGE] = ReportStage(
                storage,
                pages=self.pages,
                stage=reported.name,
                kind=reported.kind,
                decisions=[d.at for d in plan.decisions],
                deployment=deployment,
                run=plan.run,
                release=plan.release,
                config_hashes=table.hashes_for(reported.name),
            )


def _guarded(record: Callable[[str], None]) -> Callable[[str], None]:
    """`record`, whose failure is swallowed, so a journal that cannot be written stops no
    watch, sweep or decision. Pages, the watch and the stage all write through it."""

    def line(text: str) -> None:
        try:
            record(text)
        except Exception:
            pass

    return line
