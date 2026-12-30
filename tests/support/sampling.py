"""A sample of paper sessions on real stage output, for a later release to replay.

`Sampled` runs `tests/support/replaying.py`'s decisions, each as a session and a run of its own
as paper's are, on whichever release the test names, and stores each session's plan and its
in-session comparison. `replayed` then runs the overnight job of
`runtime/release_replay.py` over that store, as a release of the test's choosing.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, time
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from ithildinruntime.core import (
    BUNDLE_PLAN_FORMAT,
    BundlePlan,
    HardCaps,
    Mode,
    Plan,
    PlanDecision,
    StrategyConfig,
    StrategySource,
    encode,
    plan_key,
    sha256_of,
)
from ithildinruntime.journal import Journal, SampleEndedEntry, SampleOpenedEntry
from ithildinruntime.monitoring import ReleaseReplay, ReplayResult
from ithildinruntime.runtime import release_replay
from ithildinruntime.runtime.deployment import FROM_IMAGE, FromBundle, what_runs
from ithildinruntime.runtime.loop import Table
from tests.support import replaying, trading
from tests.support.journals import BY, WRITER, add
from tests.support.replaying import Replaying
from tests.test_monitoring import Channel

A, B, C = (f"sha256:{one * 64}" for one in "abc")
SAMPLE = "chan-1"
NEW_YORK = ZoneInfo("America/New_York")
REAL_DECISIONS = ReleaseReplay._decisions
__all__ = ["A", "B", "C", "SAMPLE", "Clock", "Sampled", "at_night"]


def at_night(day: date, local: time = time(20)) -> datetime:
    """`local` in New York on `day`, in UTC."""
    return datetime.combine(day, local, NEW_YORK).astimezone(UTC)


class Clock:
    """A clock a test sets, which moves only where the test moves it."""

    def __init__(self, at: datetime) -> None:
        self.at, self.elapsed = at, 0.0

    def now(self) -> datetime:
        return self.at

    def monotonic(self) -> float:
        return self.elapsed


class Sampled:
    """One open sample of `chan_bollinger`, and the sessions the test runs in it."""

    def __init__(
        self,
        every_session: object,
        root: Path,
        monkeypatch: pytest.MonkeyPatch,
        opened: bool = True,
    ) -> None:
        self.root = root
        self.patch = monkeypatch
        self.run = Replaying(every_session, root / "sessions", mode=Mode.PAPER)  # type: ignore[arg-type]
        self.made = self.run.made
        self.store = self.made.store
        self.journal = Journal(self.store, trading.ACCOUNT, WRITER)
        self.days = self.made.days[self.made.first :]
        self.channel = Channel()
        self.said: list[str] = []
        # This release's strategy files, which a test may rewrite as a release would.
        self.strategies = root / "strategies"
        self.strategies.mkdir()
        self.file.write_bytes(
            trading.free_of_cost((trading.STRATEGIES / self.file.name).read_bytes())
        )
        self.table: Callable[[Sequence[StrategyConfig]], Table] = lambda made: trading.table_of(
            made[0]
        )
        self.records = self.made.records
        if opened:
            self.opened = self.open()

    @property
    def file(self) -> Path:
        return self.strategies / f"{trading.NAME}.toml"

    def open(self, session: date | None = None, name: str = SAMPLE) -> int:
        session = session or self.days[0]
        caps = encode(trading.caps_on(session))
        entry = SampleOpenedEntry(
            name, "a" * 64, trading.NAME, "b" * 64, session, caps, sha256_of(caps), BY
        )
        return add(self.journal, entry, at_night(session, time(8, 50)))

    def end(self, cause: str, at: datetime, opened: int | None = None) -> None:
        entry = SampleEndedEntry(opened or self.opened, cause, "a test ended it")
        add(Journal(self.store, trading.ACCOUNT, WRITER), entry, at)

    def session(
        self,
        n: int,
        release: str = A,
        caps: HardCaps | None = None,
        bundle: str | None = None,
    ) -> ReplayResult:
        """Run the session `n` after the first on `release`, with its in-session comparison.

        `bundle` is the name its plan gives the strategies, which stay the same here.
        """
        day = self.days[n]
        for module in (trading, replaying):
            self.patch.setattr(module, "RUN", day.isoformat())
            self.patch.setattr(module, "RELEASE", release)
        made = self.made
        run = self.run
        run.made = trading.handlers_over(
            made.store, made.storage, made.records, made.days, made.first, made.table
        )
        run.worker = trading.execution_worker(run.made, run.worker_alarms)
        run.worker.recover._holds_settings = True
        run.handlers = {
            **run.made.handlers,
            "execution/recover": run.worker.recover,
            "execution/send": run.worker.send,
        }
        run.replayer._run, run.replayer._release = day.isoformat(), release
        at = run.decide(n, caps)
        self.plan(day, release, at, bundle=bundle)
        return run.compare(at, stored=True)

    def plan(self, day: date, release: str, *times: datetime, bundle: str | None = None) -> None:
        decisions = tuple(PlanDecision(at, (trading.NAME,)) for at in times)
        plan = Plan(2, trading.DEPLOYMENT, day.isoformat(), Mode.PAPER, release, decisions, ())
        if bundle is not None:
            plan = BundlePlan(**vars(plan) | {"format": BUNDLE_PLAN_FORMAT, "bundle": bundle})
        data = encode(plan)
        self.store.create(plan_key(trading.DEPLOYMENT, day.isoformat()), data, sha256_of(data))

    def replayed(
        self,
        release: str = B,
        at: datetime | None = None,
        step: float = 0.0,
        stop: threading.Event | None = None,
        clock: Clock | None = None,
        bundle: FromBundle | None = None,
        **named: object,
    ) -> int:
        """One try of the job, at `at` or at 20:00 New York on the newest session, on `release`.

        Each session it runs again takes `step` seconds of the job's own clock. `bundle` is what
        the environment runs, whose strategies here stay the fixture's own.
        """
        state = self.root / "state"
        state.mkdir(exist_ok=True)
        clock = clock or Clock(at or at_night(self.newest))
        real = REAL_DECISIONS if step else None
        if real is not None:

            def timed(job, strategy, session):  # noqa: ANN001, ANN202
                clock.elapsed += step
                return real(job, strategy, session)

            self.patch.setattr(ReleaseReplay, "_decisions", timed)
        settings = SimpleNamespace(
            state=state,
            worker=SimpleNamespace(
                release=lambda: release,
                environment=SimpleNamespace(
                    mode=Mode.PAPER,
                    deployment=SimpleNamespace(
                        name=trading.DEPLOYMENT, account=trading.ACCOUNT, schedules={}
                    ),
                    strategies_from=bundle or FROM_IMAGE,
                ),
            ),
        )

        def make(**named: object) -> release_replay.Settings:
            return release_replay.Settings(
                **(named | {"source": StrategySource(folder=self.strategies)}),  # type: ignore[arg-type]
                stress_moves=self.records,
                table=self.table,  # type: ignore[arg-type]
            )

        def of_paper1(place: SimpleNamespace) -> object:
            # A bundle lists the platform's own accounts, and this fixture's is none of them.
            named = SimpleNamespace(**vars(place.deployment) | {"account": "paper1"})
            return what_runs(SimpleNamespace(**vars(place) | {"deployment": named}))  # type: ignore[arg-type]

        self.patch.setattr(release_replay, "what_runs", what_runs if bundle is None else of_paper1)
        self.patch.setattr(release_replay, "_say", self.said.append)
        return release_replay.run(
            settings,  # type: ignore[arg-type]
            stop or threading.Event(),
            timer=clock,  # type: ignore[arg-type]
            alerts=self.channel,
            store=self.store,
            make=make,
            **named,  # type: ignore[arg-type]
        )

    @property
    def newest(self) -> date:
        """The newest session with a plan."""
        folder = self.run.store_root / "runs" / trading.DEPLOYMENT
        return max(date.fromisoformat(one.name) for one in folder.iterdir() if one.is_dir())

    def keys(self) -> list[str]:
        """Each record of the sample's replays, by its key below the sample's own folder."""
        prefix = (
            f"runs/{trading.DEPLOYMENT}/{self.days[0].isoformat()}/monitoring/replays/{SAMPLE}/"
        )
        return [key.removeprefix(prefix) for key in self.store.list(prefix, None)]
