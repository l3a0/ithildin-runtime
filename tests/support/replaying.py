"""Test 1's run of every handler, compared decision by decision with a replay of it.

`tests/support/trading.py` runs each decision's handlers in order over one
folder store, the history clock and the simulated broker, and writes the files
shadow writes: data's result, `account.json`, `broker-read-<n>.json`, the
journal's `decision` and `verdict` entries. `Replaying.receive` runs a decision
through a receive loop for each component instead, as shadow runs it, where
each stage starts once the results it reads are stored (#567). Here each
decision of the run is followed at once by the comparison's stage, `monitoring/replay`, with a
`runtime.replay.Replayer` over that store, as monitoring runs it after each
shadow session. So the replay is tested on real stage output with no shadow
data.

The run trades as a backtest and the replay as shadow, or as paper where `mode`
says so, which is the mode its worker keeps and whose rules judge it. So a match
in paper's mode shows that the replay repeats the platform's own stages from
what they stored. It shows nothing of paper's broker, its credentials or the
rights of its roles, which only a paper session does. The
comparison's stage writes its result into the run's store, under a row the run's
table does not hold, which no handler of the run reads.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path

from ithildinruntime.adapters import FolderStore, PipeQueue
from ithildinruntime.core import (
    DATA_STAGE,
    RECOVER_STAGE,
    REPLAY_OUTPUT,
    REPLAY_STAGE,
    SEND_STAGE,
    Bar,
    HardCaps,
    Mode,
    Plan,
    PlanDecision,
    Snapshot,
    StageKind,
    decode_output,
    output_key,
    result_key,
)
from ithildinruntime.execution.brokers.faults import Faults
from ithildinruntime.monitoring import Pages, PaperReplayStage, ReplayResult, ReplayStage
from ithildinruntime.runtime.loop import Item, ReceiveLoop, Table, routes
from ithildinruntime.runtime.replay import REPLAY_LIMIT, Replayer, read_by_send
from tests.support import queues
from tests.support.replication import LOOKBACK, cut
from tests.support.trading import (
    ACCOUNT,
    DEPLOYMENT,
    RELEASE,
    RUN,
    TABLE,
    SetUp,
    _caps,
    _data,
    _run,
    caps_on,
    execution_worker,
    set_up,
)
from tests.test_monitoring import Channel, Timer
from tests.test_storage_contract import Alarms

__all__ = ["Replaying", "Run"]


@dataclass
class Run:
    """One decision of the run and the comparison that followed it."""

    day: date
    at: datetime
    result: ReplayResult


class Replaying:
    """Test 1's run, one decision at a time, each compared with its replay.

    `table` is the stage table the run, its replay and the comparison use, test
    1's own unless given. `pipes` is the queue folder `receive` needs, where the
    store announces each write to the components that read it. `faults`, where
    given, are the run's broker faults, which its replay never sees. `mode` is
    the run the comparison judges, shadow's or paper's.
    """

    def __init__(
        self,
        every_session: Snapshot,
        root: Path,
        *,
        limit: int = REPLAY_LIMIT,
        table: Table = TABLE,
        pipes: Path | None = None,
        faults: Faults | None = None,
        mode: Mode = Mode.SHADOW,
    ) -> None:
        self.every_session = every_session
        self.mode = mode
        self.account = ACCOUNT
        self.table = table
        self.pipes = pipes
        # The folder `set_up` makes the run's store in.
        self.store_root = root / "store"
        store = None
        if pipes is not None:
            store = FolderStore(self.store_root, routes=routes(table, DEPLOYMENT), pipes=pipes)
        self.made: SetUp = set_up(every_session, root, store, table)
        # The execution worker's alarms, which `receive` expects none of.
        self.worker_alarms = Alarms()
        self.worker = execution_worker(self.made, self.worker_alarms, faults)
        if mode is Mode.PAPER:
            # The run's own worker trades as a backtest, whose broker holds no settings, and
            # paper's holds them, so recover checks and stores them as it does on paper.
            self.worker.recover._holds_settings = True
        self.handlers = {
            **self.made.handlers,
            RECOVER_STAGE: self.worker.recover,
            SEND_STAGE: self.worker.send,
        }
        self.written: list[HardCaps] = []
        self.channel = Channel()
        self.timer = Timer()
        self.folder = root / "replay"
        self.pages = Pages(
            storage=self.made.storage,
            store=self.made.store,
            alerts=self.channel,
            instance="monitoring@replay",
            now=self.timer.now,
        )
        self.replayer = Replayer(
            mode=mode,
            source=self.made.store,
            root=self.folder,
            account=ACCOUNT,
            deployment=DEPLOYMENT,
            run=RUN,
            release=RELEASE,
            table=table,
            stress_moves=self.made.records,
            timer=self.timer,
            limit=limit,
        )

    def decide(
        self,
        n: int,
        caps: HardCaps | None = None,
        after: timedelta = timedelta(0),
        before: timedelta = timedelta(0),
    ) -> datetime:
        """Run the decision `n` sessions after the first, with `caps` if given, giving its time.

        `after` moves the decision past the session's close, on the same bars, so a second
        decision of one session reads what the first read. `before` moves it ahead of the
        close, and the session's own bars with it, so the decision reads them, as a send
        stage's lookups need a decision ahead of its cancel cutoff (#580).
        """
        days, first = self.made.days, self.made.first
        held = cut(self.every_session, first + n, LOOKBACK)
        if before:
            bars = {
                i: {"1d": (*by["1d"][:-1], _earlier(by["1d"][-1], before))}
                for i, by in held.bars.items()
            }
            held = replace(held, bars=bars)
        held = replace(held, decision_at=held.decision_at + after - before)
        _caps(self.made.store, caps or caps_on(days[first + n]), self.written)
        _data(self.made.storage, held, table=self.table)
        for name in self.made.order:
            _run(self.made.storage, self.handlers[name], name, held.decision_at)
        return held.decision_at

    def receive(self, n: int, caps: HardCaps | None = None, timeout: float = 60.0) -> datetime:
        """Run the decision `n` sessions after the first through the receive loop, giving its time.

        Each component holding a stage the send stage reads runs its own loop
        on a thread, over the table, a plan of this one decision, its named pipe
        and the run's store. Data's result is stored as `decide` stores it, and
        the store's announcement of it starts the rest. So each stage runs once
        the results it reads are stored, whatever order the table lists them in,
        as on shadow. The loops stop once every stage of theirs has stored a
        result, and each stage must have run once, with no alarm from the loops
        or the execution worker.

        The loops are built here rather than by `runtime/entry.py`, so execution's
        start runs none of what shadow's does around its loop: the kill switch's
        kept handler, the lookups that settle what an earlier session left, and
        the plan's decision times. None of them changes the order stages run in
        at a freshly opened account's first decision, which is what this runs.
        """
        if self.pipes is None:
            raise ValueError("a decision through the receive loop needs the queue folder")
        days, first, table = self.made.days, self.made.first, self.table
        held = cut(self.every_session, first + n, LOOKBACK)
        at = held.decision_at
        _caps(self.made.store, caps or caps_on(days[first + n]), self.written)
        plan = Plan(
            2,
            DEPLOYMENT,
            RUN,
            Mode.BACKTEST,
            RELEASE,
            (PlanDecision(at, tuple(s.name for s in table.strategies)),),
            (),
        )
        calls = queues.Calls()
        handlers = {**self.made.handlers, **self.worker.handlers}

        def counted(handler: Callable) -> Callable:
            def run(item: Item, report) -> object:
                calls.add(item)
                return handler(item, report)

            return run

        read = read_by_send(table)
        components = sorted({table.stage(name).component for name in read} - {DATA_STAGE})
        alarms = queues.Alarms()
        raised = len(self.worker_alarms.reasons)
        pipes = {c: PipeQueue(self.pipes, c, wait_seconds=0.2) for c in components}
        loops = {
            c: ReceiveLoop(
                worker=f"{c}-1",
                component=c,
                table=table,
                plan=plan,
                queue=pipes[c],
                storage=self.made.storage,
                bucket="folder",
                handlers={s.name: counted(handlers[s.name]) for s in table.stages_of(c)},
                alerts=alarms,
                timer=queues.SystemTimer(),
                beat=lambda: None,
                tick=0.05,
                stop_timeout=5.0,
            )
            for c in components
        }
        stages = [s.name for c in components for s in table.stages_of(c)]
        keys = [self.store_root / result_key(DEPLOYMENT, RUN, at, s) for s in stages]
        running = queues.start(loops)
        try:
            _data(self.made.storage, held, table=self.table)
            done = running.wait_for(lambda: all(key.exists() for key in keys), timeout)
        finally:
            running.stop()
            for pipe in pipes.values():
                pipe.close()
        assert done, f"the loops stored no result for {[k for k in keys if not k.exists()]}"
        assert alarms.reasons == []
        assert self.worker_alarms.reasons[raised:] == []
        assert sorted(calls.counts) == sorted(Item(at, s) for s in stages)
        assert set(calls.counts.values()) == {1}
        return at

    def compare(
        self,
        at: datetime,
        replayer: Callable | None = None,
        stored: bool = False,
        others: Mapping[datetime, tuple[str, ...]] | None = None,
    ) -> ReplayResult:
        """Run the comparison's stage at `at`, its session's one decision, and read its result.

        `others` gives the strategies the run's plan has at any other time.
        `stored` stores the stage's own result too, as the receive loop does."""
        made = PaperReplayStage if self.mode is Mode.PAPER else ReplayStage
        stage = made(
            self.made.storage,
            pages=self.pages,
            stage=REPLAY_STAGE,
            kind=StageKind.DETERMINISTIC,
            decisions=(at,),
            send=SEND_STAGE,
            ran={**(others or {}), at: tuple(s.name for s in self.table.strategies)},
            send_inputs=self.table.stage(SEND_STAGE).inputs,
            holders=[
                row.name for row in self.table.stages_of("alpha") if RECOVER_STAGE in row.inputs
            ],
            deployment=DEPLOYMENT,
            run=RUN,
            release=RELEASE,
            config_hashes=self.table.hashes_for(SEND_STAGE),
            now=self.timer.now,
            monotonic=self.timer.monotonic,
            slow_after=REPLAY_SLOW,
            compares=True,
            store=self.made.store,
            account=ACCOUNT,
            replayer=replayer or self.replayer,
        )
        result = stage(_At(at), lambda: None)
        assert result.halt is None, result.halt.reason
        if stored:
            self.made.storage.put_result(result_key(DEPLOYMENT, RUN, at, REPLAY_STAGE), result)
        key = output_key(DEPLOYMENT, RUN, at, REPLAY_STAGE, REPLAY_OUTPUT)
        (found,) = decode_output(self.made.store.get(key), ReplayResult).entries
        return found


@dataclass(frozen=True)
class _At:
    decision_at: datetime


# Far past any comparison here, so none pages for its time.
REPLAY_SLOW = timedelta(hours=1)


def _earlier(bar: Bar, by: timedelta) -> Bar:
    """`bar` as if it ended `by` earlier, and could be known as much earlier."""
    return replace(bar, end=bar.end - by, knowable_at=bar.knowable_at - by)
