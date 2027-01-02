"""The overnight replay of an open sample's sessions under paper's newest release.

`monitoring/release_replay.py` says what it compares and what each end means, and
docs/architecture/06-runtime.md's `### A new release over an open sample, on paper` how a
night runs. This module wires it on paper's host, where a timer starts `ithildin-release-replay`
every `RELEASE_REPLAY_EVERY` from `RELEASE_REPLAY_FIRST` to `RELEASE_REPLAY_LAST`, in a
container of monitoring's own user and the image the pin names at that moment. Each try works in
this order.

1. It reads the clock, and does nothing outside the night's window, so a start by hand never
   runs beside a session's workers.
2. It replays what the release owes until nothing is left, `RELEASE_REPLAY_SLICE` has passed or
   `RELEASE_REPLAY_STOP` comes. A try that stops early loses no more than the session it was on,
   since each session's result is stored as it ends. The next try starts under the pin that then
   stands, so a release promoted meanwhile waits for one try at most. Where one decision never
   returns, the program ends itself `RELEASE_REPLAY_GRACE` later, so none is left by 07:50.
3. Once nothing is left it writes the night, and the release with any bundle it runs, to `done`
   in its own state folder, which the host reads before it starts a container for the rest of
   that night.

A page with no record that it went leaves its claim, so the try ends with 1 and writes no `done`.
The unit then fails, the host's own alarm pages, and a later try pushes the claim again. Any
other error ends the try with 1 too. A try ends with 6, and its unit fails the same way, where
nothing says what the deployment runs or its strategy bundle is refused.

The table of a session's replay is built from the strategies `deployment.what_runs` gives, for the
ones that session ran, and names each by the hash the session's own files carry, since a stage halts
on a file whose hash is not its own. `monitoring/release_replay.py` says why that is safe.
"""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from ithildinruntime.adapters import AwsClients, LogAlerts, S3Store
from ithildinruntime.core import (
    SEND_STAGE,
    BlobStore,
    Halt,
    Mode,
    Outage,
    Storage,
    StoreUnavailable,
    StrategySource,
    StressRecords,
    Timer,
    caps_key,
    load_sessions,
    what_ran,
)
from ithildinruntime.monitoring import Pages, ReleaseReplay, Replayer, ReplayUnreadable
from ithildinruntime.monitoring.release_replay import Run, Setting

from . import entry, replay
from .deployment import (
    RELEASE_REPLAY_FIRST,
    RELEASE_REPLAY_GRACE,
    RELEASE_REPLAY_SLICE,
    RELEASE_REPLAY_STOP,
    stage_table,
    what_runs,
)
from .loop import Table
from .replay import Reads
from .settings import MonitoringSettings, SettingError, read_monitoring_settings

__all__ = ["DONE", "Settings", "longest", "main", "night_of", "run", "until"]

# The file of the job's own state folder that says a night's work for one release is done,
# which host/ithildin_provision.py reads.
DONE = "done"
_NEW_YORK = ZoneInfo("America/New_York")


def night_of(now: datetime) -> date:
    """The New York date the night `now` falls in began on, which noon turns over."""
    return (now.astimezone(_NEW_YORK) - timedelta(hours=12)).date()


def until(now: datetime) -> datetime | None:
    """When a try started at `now` ends on its own, or `None` where `now` is in no night's window.

    The window runs from `RELEASE_REPLAY_FIRST` to `RELEASE_REPLAY_STOP` the next morning.
    """
    night = night_of(now)

    def at(day: date, local: time) -> datetime:
        return datetime.combine(day, local, _NEW_YORK).astimezone(now.tzinfo)

    stop = at(night + timedelta(days=1), RELEASE_REPLAY_STOP.local)
    if not at(night, RELEASE_REPLAY_FIRST.local) <= now < stop:
        return None
    return min(stop, now + RELEASE_REPLAY_SLICE)


@dataclass(frozen=True)
class _WithCaps:
    """The run's bucket, with the caps a decision read in place of the ones that stand now.

    A read the store does not answer ends the try, so the next one reads it again. A blob that is
    missing or spoilt leaves its decision unread, as the replayer says.
    """

    source: Reads
    key: str
    caps: bytes

    def get(self, key: str) -> bytes:
        try:
            return self.caps if key == self.key else self.source.get(key)
        except StoreUnavailable as error:
            raise Outage(f"{key} could not be read: {error.answer}") from None


class Settings:
    """Builds what runs one session again from this release's own files, as `Settings` in
    `monitoring/release_replay.py` states."""

    def __init__(
        self,
        *,
        store: BlobStore,
        root: Path,
        account: str,
        deployment: str,
        release: str,
        timer: Timer,
        source: StrategySource,
        stress_moves: Path | StressRecords | None = None,
        table: Callable[..., Table] = stage_table,
    ) -> None:
        self._store = store
        self._root = root
        self._account = account
        self._deployment = deployment
        self._release = release
        self._timer = timer
        self._source = source
        self._stress_moves = source.stress_moves if stress_moves is None else stress_moves
        self._table = table

    def __call__(self, run: Run) -> Setting:
        table = self._as_recorded(run.strategies, run.config_hashes)

        def replayer(caps: bytes) -> Replayer:
            return replay.Replayer(
                mode=Mode.PAPER,
                source=_WithCaps(self._store, caps_key(self._account), caps),
                root=self._root,
                account=self._account,
                deployment=self._deployment,
                run=run.run,
                release=self._release,
                table=table,
                stress_moves=self._stress_moves,
                timer=self._timer,
            )

        return Setting(table.stage(SEND_STAGE).inputs, replayer)

    def _as_recorded(self, planned: Sequence[str], hashes: Mapping[str, str]) -> Table:
        """This release's stage table over the session's strategies, under its recorded hashes."""
        # A strategy the plan gave no decision still holds positions the shared stages read.
        names = [*(name for name in planned if name in hashes), *sorted(set(hashes) - {*planned})]
        try:
            configs = self._source.strategies(names)
            return self._table([replace(one, config_hash=hashes[one.name]) for one in configs])
        except Halt as halt:
            raise ReplayUnreadable(
                f"this release cannot build the session's stages: {halt.reason}"
            ) from None


def _say(words: str) -> None:
    print(f"ithildin-release-replay: {words}", file=sys.stderr, flush=True)


def longest(now: datetime, ends: datetime) -> float:
    """The seconds a try that ends at `ends` has before the program ends itself."""
    return (ends - now + RELEASE_REPLAY_GRACE).total_seconds()


def _give_up() -> None:
    """End the program where a decision never returns, so no session starts beside it."""
    _say("one decision outlasted the try, so the program ends itself, and the next try goes on")
    os._exit(1)


def main() -> None:
    """`ithildin-release-replay`: one try of the night the clock falls in.

    It ends with 0 where it replayed, or had nothing to, and names which on standard error. The
    module's docstring says when it ends with 1 or 6.
    """
    try:
        settings = read_monitoring_settings()
    except SettingError as error:
        entry._refuse("monitoring", error)
    raise SystemExit(run(settings, entry._stop_on_sigterm()))


def run(
    settings: MonitoringSettings,
    stop: threading.Event,
    clients: AwsClients | None = None,
    timer: Timer | None = None,
    alerts: object | None = None,
    store: BlobStore | None = None,
    make: Callable[..., Settings] = Settings,
    give_up: Callable[[], None] = _give_up,
) -> int:
    """Run one try for the environment `settings` names, and return its exit code."""
    worker = settings.worker
    place = worker.environment
    if place.mode is not Mode.PAPER:
        _say(f"{place.mode.value} holds no sample, so nothing runs")
        return 0
    timer = timer or entry.SystemTimer()
    ends = until(timer.now())
    if ends is None:
        _say(
            f"{timer.now().isoformat()} is outside {RELEASE_REPLAY_FIRST.local:%H:%M} to "
            f"{RELEASE_REPLAY_STOP.local:%H:%M} New York, so nothing runs"
        )
        return 0
    try:
        runs = what_runs(place)
    except Halt as halt:
        _say(f"{halt.reason}, so nothing runs")
        return entry.EXIT_PLAN
    source, night, release = runs.source, night_of(timer.now()), worker.release()
    ran = what_ran(release, runs.bundle)
    account = place.deployment.account
    if store is None:
        store = S3Store((clients or entry._clients(worker, "monitoring")).s3(), place.bucket)
    storage = Storage(
        store,
        timer=timer,
        pause=stop.wait,
        retry=entry.RETRY,
        # A read that fails ends the try, and the unit's own alarm pages it.
        alerts=LogAlerts("monitoring"),
        owner_step=entry.owner_step(place.mode),
    )
    pages = Pages(
        storage=storage,
        store=store,
        alerts=alerts or entry.monitoring_alerts(settings, timer),  # type: ignore[arg-type]
        instance="monitoring@release-replay",
        now=timer.now,
    )
    job = ReleaseReplay(
        store=store,
        storage=storage,
        pages=pages,
        mode=place.mode,
        deployment=place.deployment.name,
        account=account,
        release=ran,
        night=night,
        sessions=load_sessions(),
        settings=make(
            store=store,
            root=settings.state / "replay",
            account=account,
            deployment=place.deployment.name,
            release=release,
            timer=timer,
            source=source,
        ),
        now=timer.now,
        monotonic=timer.monotonic,
        stop=lambda: stop.is_set() or timer.now() >= ends,
        say=_say,
    )
    over = threading.Event()
    wait = longest(timer.now(), ends)
    threading.Thread(target=lambda: over.wait(wait) or give_up(), daemon=True).start()
    try:
        finished = job.run()
    except Halt as halt:
        _say(f"stopped, and the next try goes on: {halt.reason}")
        return 1
    finally:
        over.set()
    if job.unsent:
        _say("a page has no record that it went, so a later try pushes it again")
        return 1
    if finished:
        (settings.state / DONE).write_text(f"{night.isoformat()} {ran}\n")
    else:
        _say("the try's time is over, and the next one goes on")
    return 0
