"""Monitoring's watch, on its own timer: the clock, the supervisor's heartbeat and owed pages.

A decision runs a few times a day, and a fault between two of them must still
page. So monitoring runs a watch beside its receive loop, every `WATCH_EVERY`
seconds from its start through the session, and each tick does four things.

1. **It reads the clock** through `Clock.reading`, from the time servers'
   answers in memory, and records each reading as one line of the host's
   journal, with each server's asks and failures so far. It pages a fault and a
   warning, each once per server, kind and hour through a claim.
   - A fault is the rule data's stage halts on, `core.answer_fault`: no answer,
     a last answer older than `SYNC_BOUND`, or an offset past `CLOCK_BOUND`.
   - A warning halts nothing and pages before a decision would halt, which is
     final for it: an offset past a quarter of `CLOCK_BOUND`, or a last answer
     older than `NEAR_AGE`, half of `SYNC_BOUND`.
2. **It reads the supervisor's newest heartbeat**, under the writer
   `supervisor`, and judges the time the blob holds. One older than
   `SUPERVISOR_LIMIT` pages once for that newest beat, so a supervisor that
   stays gone pages once. The watch stops judging once the run's stop or halt is
   stored, so a run that ended raises no second alarm for the supervisors that
   exited after it.
3. **It pushes again each claim left unsent** past `pages.CLAIM_LIMIT`, at its
   start and every `SWEEP_EVERY` seconds, under the run's pages and the
   deployment's flags.
4. **It takes each ping-only entry whose time has come**, as
   `monitoring/entries.py` says, after the sweep, so a page the sweep pushed
   again no longer holds the entry's ping back.

A tick that raises is caught, so one bad read stops no later tick. A watch
whose thread has stopped is caught by the next decision, which pages it as
silent, as `monitoring/stage.py` says.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta

from ithildinruntime.core import (
    CLOCK_BOUND,
    SYNC_BOUND,
    BlobStore,
    Clock,
    ClockReading,
    CodecError,
    Heartbeat,
    StoreError,
    Timer,
    answer_fault,
    decode,
    flags_prefix,
    heartbeat_key,
    heartbeats_prefix,
    page_claim_key,
    pages_prefix,
    run_halt_key,
    run_stop_key,
    utc_time_part,
)

from .alarms import CLOCK_FAULT, CLOCK_NEAR, SUPERVISOR_STALE
from .entries import PingOnly
from .pages import Paged, Pages

__all__ = [
    "FUTURE_ALLOWANCE",
    "NEAR_AGE",
    "NEAR_OFFSET",
    "SUPERVISOR_LIMIT",
    "SUPERVISOR_WRITER",
    "SWEEP_EVERY",
    "WATCH_EVERY",
    "Watch",
    "clock_alarms",
]

WATCH_EVERY = 10.0
SWEEP_EVERY = 60.0
# The supervisor beats on each tick of its watch, every 10 seconds. The limit is a working
# value until #11 sets it above the delivery delay measured on paper.
SUPERVISOR_WRITER = "supervisor"
SUPERVISOR_LIMIT = timedelta(seconds=60)
NEAR_OFFSET = CLOCK_BOUND / 4
NEAR_AGE = SYNC_BOUND / 2
# How far back the watch lists the supervisor's heartbeats, a few limits, so a list returns
# a few dozen keys rather than hours of them.
_WINDOW = 5 * SUPERVISOR_LIMIT
# How far past now a heartbeat's own time may be and still count, for two clocks' difference.
# A later one is skipped, so a record that names a time to come hides no silence.
FUTURE_ALLOWANCE = timedelta(seconds=30)
_MICROSECOND = timedelta(microseconds=1)


def clock_alarms(reading: ClockReading) -> list[tuple[str, str, bool]]:
    """Each fault and warning of a reading: its scope, its reason, and whether it is a fault."""
    if reading.answers is None:
        return [("asked", "no time server was asked", True)]
    found = []
    for answer in reading.answers:
        fault = answer_fault(answer)
        if fault is not None:
            kind = (
                "answer"
                if answer.offset_us is None
                else "age"
                if answer.age_us is not None and answer.age_us > SYNC_BOUND // _MICROSECOND
                else "offset"
            )
            found.append((f"{answer.server}:{kind}", fault, True))
            continue
        offset, error, age = answer.offset_us, answer.error_us, answer.age_us
        assert offset is not None and error is not None and age is not None
        if age > NEAR_AGE // _MICROSECOND:
            found.append(
                (
                    f"{answer.server}:age",
                    f"time server {answer.server}'s last answer is {age / 10**6:.1f} seconds old, "
                    f"past {NEAR_AGE.total_seconds():.0f} seconds and short of the bound of "
                    f"{SYNC_BOUND.total_seconds():.0f}: "
                    f"{answer.failed or 'no ask has ended since'}",
                    False,
                )
            )
        elif abs(offset) + error > NEAR_OFFSET // _MICROSECOND:
            found.append(
                (
                    f"{answer.server}:offset",
                    f"the clock is {abs(offset) / 10**6:.6f} seconds off time server "
                    f"{answer.server}, give or take {error / 10**6:.6f}, past a quarter of the "
                    f"bound of {CLOCK_BOUND.total_seconds():.0f} second",
                    False,
                )
            )
    return found


class Watch:
    """Monitoring's timer: the clock, the supervisor's heartbeat and owed pages, each tick."""

    def __init__(
        self,
        *,
        pages: Pages,
        store: BlobStore,
        deployment: str,
        run: str,
        timer: Timer,
        clock: Clock | None,
        record: Callable[[str], None],
        counts: Callable[[], Mapping[str, tuple[int, int]]] = dict,
        every: float = WATCH_EVERY,
        sweep_every: float = SWEEP_EVERY,
        supervisor_limit: timedelta = SUPERVISOR_LIMIT,
        ping_only: PingOnly | None = None,
    ) -> None:
        self._pages = pages
        self._store = store
        self._deployment = deployment
        self._run = run
        self._timer = timer
        self._clock = clock
        self._record = record
        self._counts = counts
        self._every = every
        self._sweep_every = sweep_every
        self._supervisor_limit = supervisor_limit
        self._ping_only = ping_only
        self._started: datetime | None = None
        self._started_moment: float | None = None
        self._last_tick: float | None = None
        self._last_tick_at: datetime | None = None
        self._last_sweep = float("-inf")
        self._ended = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def silent_for(self) -> float | None:
        """Seconds since the last tick ended, or since the start where none has, or `None`."""
        silence = self.silence()
        return None if silence is None else silence[0]

    def silence(self) -> tuple[float, datetime] | None:
        """Seconds without a finished tick, and the time that silence began, or `None` unstarted.

        Before the first tick ends it counts from the start, so a first tick that
        hangs still reads as silent.
        """
        last, began = self._last_tick, self._last_tick_at
        if last is None:
            last, began = self._started_moment, self._started
        if last is None or began is None:
            return None
        return self._timer.monotonic() - last, began

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("monitoring's watch is already started")
        self._started = self._timer.now()
        self._started_moment = self._timer.monotonic()
        self._thread = threading.Thread(target=self._loop, name="monitoring-watch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(5.0)

    def _loop(self) -> None:
        while True:
            self.tick()
            if self._stop.wait(self._every):
                return

    def tick(self) -> list[Paged]:
        """One round of the watch. Each part's error is caught, so the next round still runs."""
        now = self._timer.now()
        if self._started is None:
            self._started = now
        outcomes: list[Paged] = []
        for part in (self._watch_clock, self._watch_supervisor, self._sweep, self._take_pings):
            try:
                outcomes += part(now)
            except Exception as error:
                self._record(
                    "MONITORING "
                    + json.dumps(
                        {"watch": part.__name__.strip("_"), "error": type(error).__name__},
                        sort_keys=True,
                    )
                )
        self._last_tick = self._timer.monotonic()
        self._last_tick_at = self._timer.now()
        return outcomes

    def _take_pings(self, now: datetime) -> list[Paged]:
        if self._ping_only is not None:
            self._ping_only.take(now)
        return []

    def _watch_clock(self, now: datetime) -> list[Paged]:
        if self._clock is None:
            return []
        reading = self._clock.reading()
        counts = self._counts()
        line = {
            "read_at": reading.read_at.isoformat(),
            "answers": None
            if reading.answers is None
            else [
                {
                    "server": a.server,
                    "offset_us": a.offset_us,
                    "error_us": a.error_us,
                    "age_us": a.age_us,
                    "failed": a.failed,
                    "asks": counts.get(a.server, (None, None))[0],
                    "failures": counts.get(a.server, (None, None))[1],
                }
                for a in reading.answers
            ],
        }
        self._record("CLOCK " + json.dumps(line, sort_keys=True))
        hour = reading.read_at.strftime("%Y%m%dT%HZ")
        outcomes = []
        for scope, reason, fault in clock_alarms(reading):
            kind = CLOCK_FAULT if fault else CLOCK_NEAR
            said = (
                f"{reason}. Each decision halts on it while it lasts"
                if fault
                else f"{reason}. Nothing halts yet, and a decision would at the bound"
            )
            digest = hashlib.sha256(scope.encode()).hexdigest()[:12]
            name = f"{'clock' if fault else 'clock-near'}-{digest}-{hour}"
            claim = page_claim_key(self._deployment, self._run, name)
            outcomes.append(self._pages.page(kind(said, scope=scope), claim))
        return outcomes

    def _watch_supervisor(self, now: datetime) -> list[Paged]:
        if self._ended:
            return []
        for key in (
            run_stop_key(self._deployment, self._run),
            run_halt_key(self._deployment, self._run),
        ):
            try:
                self._store.head(key)
            except StoreError:
                continue
            self._ended = True
            return []
        started = self._started or now
        if now - started < self._supervisor_limit:
            return []
        prefix = heartbeats_prefix(self._deployment, SUPERVISOR_WRITER)
        after = heartbeat_key(self._deployment, SUPERVISOR_WRITER, now - _WINDOW)
        newest: Heartbeat | None = None
        for key in reversed(sorted(self._store.list(prefix, after))):
            try:
                beat = decode(self._store.get(key), Heartbeat)
            except (StoreError, CodecError):
                continue
            if beat.at - now > FUTURE_ALLOWANCE:
                continue
            newest = beat
            break
        if newest is not None and now - newest.at <= self._supervisor_limit:
            return []
        seen = (
            f"its newest heartbeat, from {newest.writer}, is of {newest.at:%Y-%m-%dT%H:%M:%S}Z"
            if newest is not None
            else f"no heartbeat of it is stored since {now - _WINDOW:%Y-%m-%dT%H:%M}Z"
        )
        alarm = SUPERVISOR_STALE(
            f"no supervisor instance of {self._deployment} has beaten in the last "
            f"{self._supervisor_limit.total_seconds():.0f} seconds of {self._run}: {seen}. So "
            "nothing watches orders in doubt or writes the run's stop. Read the supervisor's "
            "journal, which names its exit or any heartbeat it could not write, then start its "
            "unit again",
            scope=self._deployment,
        )
        part = utc_time_part(newest.at) if newest is not None else "none"
        claim = page_claim_key(self._deployment, self._run, f"supervisor-stale-{part}")
        return [self._pages.page(alarm, claim)]

    def hold_unsent(self) -> None:
        """Hold owed each page the sweep covers with no sent record, before the first decision."""
        for prefix in self._prefixes():
            self._pages.hold_unsent(prefix)

    def _prefixes(self) -> tuple[str, str]:
        return pages_prefix(self._deployment, self._run), flags_prefix(self._deployment)

    def _sweep(self, now: datetime) -> list[Paged]:
        moment = self._timer.monotonic()
        if moment - self._last_sweep < self._sweep_every:
            return []
        self._last_sweep = moment
        outcomes = []
        for prefix in self._prefixes():
            outcomes += [paged for _, paged in self._pages.resend(prefix)]
        return outcomes
