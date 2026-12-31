"""Monitoring's row in the stage table and its handler and watch, which `runtime.entry` starts.

Monitoring's stage reads every other stage's result but the read after the
close, the daily report and the comparison with a replay of the same day, which
page their own halts so no decision's ping waits for them, so its row is built
from the rows before them, and it keeps the plan's order. The worker builds one
`Pages`, which its stage and its watch share, so a page the watch owes
withholds the stage's ping too. The watch
also takes the plan's ping-only entries, so a holiday's run pings with no
decision. A backtest runs the stage alone, with no watch and no ping, because
its clock is history's and no dead-man check watches it. So a backtest judges
no load either: the watch pages the load the release fixes and reads the VM's
own, as `monitoring/watch.py` says.

The worker also runs the daily report's row, `REPORT_ROW`, where the table holds
it, after the read after the close, in the plan's order, because a report
carries figures on from the report before it. The report reads the deployment's account's
journal, which the worker names, and the tracked stress records. In shadow, paper
and live its stage and its ping-only entries read the age of the report, of the
outcome match's newest record and of the timed lone-leg check's, and on shadow
and paper whether each earlier session has its comparison, through one
`JobAges`. A backtest reads none, since its one run spans many sessions and runs no match.

It runs the comparison with a replay of the same day, `REPLAY_ROW`, where the
table holds it, after the send stage. Its bound is half of the supervisor's
`STALL_AFTER_CLOSE`. Shadow and paper compare, each by its own rules, as
`monitoring/replay.py` and `monitoring/paper.py` say. A backtest is its own
replay, and the Live step decides whether live compares. The worker hands that
stage a `Replayer`, which runs a decision's stages again in a folder under
`replay_root`, monitoring's own state directory, and reads the account's
journal and blobs through the worker's store. A worker that names no account or
no folder replays nothing, so each decision whose send stage read every input
is not compared.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path

from ithildinruntime.core import (
    ALPHA_COMPONENT,
    CLOSE_STAGE,
    MONITORING_STAGE,
    RECOVER_STAGE,
    REPLAY_STAGE,
    REPORT_STAGE,
    SEND_STAGE,
    STRESS_MOVES,
    BlobStore,
    Clock,
    Host,
    Mode,
    Plan,
    StageKind,
    Storage,
    StressRecords,
    Timer,
    read_records,
)
from ithildinruntime.monitoring import (
    DeadMan,
    Job,
    JobAges,
    LoadFinding,
    LoneLegJob,
    MatchJob,
    MonitoringStage,
    Pages,
    PaperReplayStage,
    PingOnly,
    Pushes,
    ReplayJob,
    ReplayStage,
    ReportJob,
    ReportStage,
    Watch,
)

from .loop import Stage, Table
from .replay import Replayer
from .supervisor.deadline import STALL_AFTER_CLOSE

__all__ = ["REPLAY_ROW", "REPLAY_SLOW_AFTER", "REPORT_ROW", "MonitoringWorker", "monitoring_row"]

# The daily report, after the read after the close, which it reads, halted or not. It reads the
# session before's report too, so it keeps the plan's order.
REPORT_ROW = Stage(REPORT_STAGE, StageKind.DETERMINISTIC, inputs=(CLOSE_STAGE,), keeps_order=True)
# The comparison with a replay of the same day, after the send stage, which it reads, halted or
# not. Monitoring's stage reads none of its results.
REPLAY_ROW = Stage(REPLAY_STAGE, StageKind.DETERMINISTIC, inputs=(SEND_STAGE,))
# How long the comparison may take before it pages: half the time from the close to the
# supervisor's stall, which is where planning a row per decision starts.
REPLAY_SLOW_AFTER = STALL_AFTER_CLOSE / 2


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
        account: str | None = None,
        stress_moves: Path | StressRecords = STRESS_MOVES,
        replay_root: Path | None = None,
    ) -> None:
        """`account` is the deployment's account, whose journal the daily report and the watch's
        check of the kill switch's pulls read.

        A worker that names none writes a report with each figure it reads from the
        journal missing, which pages.
        """
        instance = f"monitoring@{deployment}-{secrets.token_hex(4)}"
        record = _guarded(record)

        def again(line: str) -> None:
            """Say that a read is tried again, since a wait nobody can see reads as a hang."""
            record(f"ithildin-monitoring: {line}")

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
        compares = Mode(mode) in (Mode.SHADOW, Mode.PAPER)
        # The jobs whose age monitoring reads at each entry: the daily report, the match, the timed
        # lone-leg check, and the comparison with a replay where the mode runs one.
        aged: list[Job] = (
            [
                ReportJob(store, deployment=deployment, mode=mode),
                MatchJob(store, deployment=deployment, run=plan.run),
                LoneLegJob(store, deployment=deployment, run=plan.run),
            ]
            if trading
            else []
        )
        if compares:
            aged.append(ReplayJob(store, deployment=deployment, run=plan.run))
        jobs = (
            JobAges(
                aged,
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
                account=account,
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
                account=account,
                mode=mode,
                records=read_records(stress_moves),
                tell=again,
            )
        if REPLAY_STAGE in {stage.name for stage in table.stages}:
            replayed = table.stage(REPLAY_STAGE)
            replayer = (
                Replayer(
                    mode=mode,
                    source=_TriedAgain(storage, again),
                    root=replay_root,
                    account=account,
                    deployment=deployment,
                    run=plan.run,
                    release=plan.release,
                    table=table,
                    stress_moves=stress_moves,
                    timer=timer,
                )
                if compares and account is not None and replay_root is not None
                else None
            )
            # Paper is judged by its orders, and shadow by its plans, verdicts and halts.
            made = PaperReplayStage if Mode(mode) is Mode.PAPER else ReplayStage
            self.handlers[REPLAY_STAGE] = made(
                storage,
                pages=self.pages,
                stage=replayed.name,
                kind=replayed.kind,
                decisions=[d.at for d in plan.decisions],
                ran={d.at: d.strategies for d in plan.decisions},
                send=SEND_STAGE,
                send_inputs=table.stage(SEND_STAGE).inputs,
                holders=[
                    row.name
                    for row in table.stages_of(ALPHA_COMPONENT)
                    if RECOVER_STAGE in row.inputs
                ],
                deployment=deployment,
                run=plan.run,
                release=plan.release,
                config_hashes=table.hashes_for(replayed.name),
                now=timer.now,
                monotonic=timer.monotonic,
                slow_after=REPLAY_SLOW_AFTER,
                compares=compares,
                account=account,
                replayer=replayer,
                tell=again,
            )


class _TriedAgain:
    """The run's bucket as the replayer reads it, each read with a deadline of its own.

    A decision whose input could not be read is stored as not compared for good,
    so one read S3 drops may not decide it.
    """

    def __init__(self, storage: Storage, tell: Callable[[str], None] | None = None) -> None:
        self._storage = storage
        self._tell = tell

    def get(self, key: str) -> bytes:
        return self._storage.patient(tell=self._tell).get(key)


def _guarded(record: Callable[[str], None]) -> Callable[[str], None]:
    """`record`, whose failure is swallowed, so a journal that cannot be written stops no
    watch, sweep or decision. Pages, the watch and the stage all write through it."""

    def line(text: str) -> None:
        try:
            record(text)
        except Exception:
            pass

    return line
