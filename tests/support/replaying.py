"""Test 1's run of every handler, compared decision by decision with a replay of it.

`tests/support/trading.py` runs each decision's handlers in order over one
folder store, the history clock and the simulated broker, and writes the files
shadow writes: data's result, `account.json`, `broker-read-<n>.json`, the
journal's `decision` and `verdict` entries. Here each decision of the run is
followed at once by the comparison's stage, `monitoring/replay`, with a
`runtime.replay.Replayer` over that store, as monitoring runs it after each
shadow session. So the replay is tested on real stage output with no shadow
data.

The run trades as a backtest and the replay as shadow, which is the mode its
worker keeps. The comparison's stage writes its result into the run's store,
under a row the run's table does not hold, which no handler of the run reads.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from ithildinruntime.core import (
    RECOVER_STAGE,
    REPLAY_OUTPUT,
    REPLAY_STAGE,
    SEND_STAGE,
    HardCaps,
    Snapshot,
    StageKind,
    decode_output,
    output_key,
)
from ithildinruntime.monitoring import Pages, ReplayResult, ReplayStage
from ithildinruntime.runtime.replay import REPLAY_LIMIT, Replayer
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
    """Test 1's run, one decision at a time, each compared with its replay."""

    def __init__(self, every_session: Snapshot, root: Path, *, limit: int = REPLAY_LIMIT) -> None:
        self.every_session = every_session
        self.made: SetUp = set_up(every_session, root)
        self.worker = execution_worker(self.made, Alarms())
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
            source=self.made.store,
            storage=self.made.storage,
            root=self.folder,
            account=ACCOUNT,
            deployment=DEPLOYMENT,
            run=RUN,
            release=RELEASE,
            table=TABLE,
            stress_moves=self.made.records,
            timer=self.timer,
            limit=limit,
        )

    def decide(self, n: int, caps: HardCaps | None = None) -> datetime:
        """Run the decision `n` sessions after the first, with `caps` if given, giving its time."""
        days, first = self.made.days, self.made.first
        held = cut(self.every_session, first + n, LOOKBACK)
        _caps(self.made.store, caps or caps_on(days[first + n]), self.written)
        _data(self.made.storage, held)
        for name in self.made.order:
            _run(self.made.storage, self.handlers[name], name, held.decision_at)
        return held.decision_at

    def compare(self, at: datetime, replayer: Callable | None = None) -> ReplayResult:
        """Run the comparison's stage at `at`, its session's one decision, and read its result."""
        stage = ReplayStage(
            self.made.storage,
            pages=self.pages,
            stage=REPLAY_STAGE,
            kind=StageKind.DETERMINISTIC,
            decisions=(at,),
            send=SEND_STAGE,
            send_inputs=TABLE.stage(SEND_STAGE).inputs,
            deployment=DEPLOYMENT,
            run=RUN,
            release=RELEASE,
            config_hashes=TABLE.hashes_for(SEND_STAGE),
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
        key = output_key(DEPLOYMENT, RUN, at, REPLAY_STAGE, REPLAY_OUTPUT)
        (found,) = decode_output(self.made.store.get(key), ReplayResult).entries
        return found


@dataclass(frozen=True)
class _At:
    decision_at: datetime


# Far past any comparison here, so none pages for its time.
REPLAY_SLOW = timedelta(hours=1)
