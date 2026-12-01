"""Monitoring's watch, on its own timer: the clock, the supervisor, load, pages and entries.

A decision runs a few times a day, and a fault between two of them must still
page. So monitoring runs a watch beside its receive loop, every `WATCH_EVERY`
seconds from its start through the session, and each tick does six things.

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
3. **It pages the load the release fixes**, once, at its first tick: the
   findings `runtime/deployment.py`'s `release_load` computes from the plan and
   the release's table, as `monitoring/load.py` says. A finding at the rewrite's
   planning level, or past a VM group's deployments, is claimed under `load/`,
   so it pages once in an environment whatever run or release meets it. A
   computation that raises pages that the figures could not be read.
4. **It reads the VM's memory and CPU** through its `Host`, records each reading
   as one `LOAD` line of the host's journal, and pages a use past its limit, or a
   reading that fails, once per measure, VM and hour through a claim under the
   run's pages. The claim names the VM by its boot id, so each VM of a cluster
   pages its own. CPU is averaged over the last `CPU_WINDOW`, which lives in
   memory, so it pages nothing until the watch has read a whole hour.
5. **It pushes again each claim left unsent** past `pages.CLAIM_LIMIT`, at its
   start and every `SWEEP_EVERY` seconds, under the run's pages, the
   deployment's flags and the load pages.
6. **It takes each ping-only entry whose time has come**, as
   `monitoring/entries.py` says, after the sweep, so a page the sweep pushed
   again no longer holds the entry's ping back.

A tick that raises is caught, so one bad read stops no later tick. A watch
whose thread has stopped is caught by the next decision, which pages it as
silent, as `monitoring/stage.py` says. For a ping-only entry with no decision after
it, as on a market holiday or after an early close's last decision, the dead-man
check catches it instead, because the entry's ping does not come.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta

from ithildinruntime.core import (
    CLOCK_BOUND,
    SYNC_BOUND,
    BlobStore,
    Clock,
    ClockReading,
    CodecError,
    Heartbeat,
    Host,
    StoreError,
    Timer,
    answer_fault,
    decode,
    flags_prefix,
    heartbeat_key,
    heartbeats_prefix,
    load_claim_key,
    load_prefix,
    page_claim_key,
    pages_prefix,
    run_halt_key,
    run_stop_key,
    utc_time_part,
)

from .alarms import CLOCK_FAULT, CLOCK_NEAR, LOAD_NEAR, LOAD_PLANNING, SUPERVISOR_STALE
from .entries import PingOnly
from .load import (
    CPU_BASELINE,
    CPU_LIMIT,
    CPU_WINDOW,
    MEMORY_LIMIT,
    LoadFinding,
    cpu_times,
    memory_of,
)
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
    """Monitoring's timer: the clock, the supervisor, load, owed pages and ping-only entries."""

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
        load: Callable[[], Sequence[LoadFinding]] | None = None,
        host: Host | None = None,
        boot: str | None = None,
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
        if host is not None and boot is None:
            raise ValueError("a watch that reads the VM's load is handed the VM's boot id")
        self._load = load
        self._load_paged = False
        self._host = host
        self._boot = boot
        # Each CPU reading as (moment, busy, total), back to the newest at least a window old.
        self._cpu: deque[tuple[float, int, int]] = deque()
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
        parts = (
            self._watch_clock,
            self._watch_supervisor,
            self._watch_release_load,
            self._watch_host,
            self._sweep,
            self._take_pings,
        )
        for part in parts:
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

    def _watch_release_load(self, now: datetime) -> list[Paged]:
        if self._load is None or self._load_paged:
            return []
        try:
            findings = list(self._load())
        except Exception as error:
            findings = [
                LoadFinding(
                    False,
                    "release",
                    "unread",
                    f"the load the release fixes for {self._run} could not be computed from "
                    f"the plan and the release's table: {type(error).__name__}. Nothing reads "
                    "it as no load, so the decisions, portfolios and deployments on a VM group "
                    "are unjudged until monitoring's unit restarts on a release that computes "
                    "them",
                    False,
                )
            ]
        outcomes = []
        for found in findings:
            kind = LOAD_PLANNING if found.planning else LOAD_NEAR
            claim = (
                load_claim_key(found.parameter, found.level)
                if found.lasting
                else page_claim_key(
                    self._deployment, self._run, f"load-{found.parameter}-{found.level}"
                )
            )
            outcomes.append(self._pages.page(kind(found.reason, scope=found.parameter), claim))
        self._load_paged = True
        return outcomes

    def _watch_host(self, now: datetime) -> list[Paged]:
        if self._host is None:
            return []
        boot = self._boot
        assert boot is not None
        line: dict[str, object] = {"read_at": now.isoformat(), "boot": boot}
        found: list[tuple[str, str]] = []
        try:
            total, available = memory_of(self._host.meminfo())
            used = 1 - available / total
        except Exception as error:
            line["memory"] = {"failed": type(error).__name__}
            found.append(("memory-unread", _unread("memory", "/proc/meminfo", error)))
        else:
            line["memory"] = {"total_kb": total, "available_kb": available, "used": round(used, 4)}
            if used > MEMORY_LIMIT:
                found.append(
                    (
                        "memory",
                        f"the VM's memory use is {used:.1%}, past its limit of "
                        f"{MEMORY_LIMIT:.0%}: {(total - available) / 2**20:.2f} GiB of "
                        f"{total / 2**20:.2f} GiB is in use and not available",
                    )
                )
        moment = self._timer.monotonic()
        try:
            busy, ticks = cpu_times(self._host.stat())
            hour = self._cpu_over_window(moment, busy, ticks)
        except Exception as error:
            line["cpu"] = {"failed": type(error).__name__}
            found.append(("cpu-unread", _unread("CPU", "/proc/stat", error)))
        else:
            line["cpu"] = {
                "busy": busy,
                "total": ticks,
                "hour": None if hour is None else round(hour, 4),
            }
            if hour is not None and hour > CPU_LIMIT:
                found.append(
                    (
                        "cpu",
                        f"the VM's CPU use averaged {hour:.1%} over the last "
                        f"{CPU_WINDOW.total_seconds() / 3600:.0f} hour, past its limit of "
                        f"{CPU_LIMIT:.0%}, which is 75% of the machine's baseline of "
                        f"{CPU_BASELINE:.0%}. Above the baseline it spends its CPU credits "
                        "and then bills for more",
                    )
                )
        self._record("LOAD " + json.dumps(line, sort_keys=True))
        hour_part = now.strftime("%Y%m%dT%HZ")
        outcomes = []
        for measure, reason in found:
            alarm = LOAD_NEAR(
                f"{reason}, read at {now:%Y-%m-%dT%H:%M}Z on the VM of boot {boot}",
                scope=f"{measure}:{boot}",
            )
            claim = page_claim_key(
                self._deployment, self._run, f"load-{measure}-{boot}-{hour_part}"
            )
            outcomes.append(self._pages.page(alarm, claim))
        return outcomes

    def _cpu_over_window(self, moment: float, busy: int, ticks: int) -> float | None:
        """The share of CPU time busy over the last window, or `None` before a whole window."""
        window = CPU_WINDOW.total_seconds()
        if self._cpu and (busy < self._cpu[-1][1] or ticks < self._cpu[-1][2]):
            # Counters since boot only grow, so a reading that goes back is not one to trust.
            raise ValueError(f"/proc/stat's cpu times went back to {busy} of {ticks}")
        self._cpu.append((moment, busy, ticks))
        while len(self._cpu) > 1 and moment - self._cpu[1][0] >= window:
            self._cpu.popleft()
        first_at, first_busy, first_ticks = self._cpu[0]
        if moment - first_at < window:
            return None
        if ticks == first_ticks:
            raise ValueError(f"/proc/stat's cpu times stood still at {ticks} for a window")
        return (busy - first_busy) / (ticks - first_ticks)

    def hold_unsent(self) -> None:
        """Hold owed each page the sweep covers with no sent record, before the first ping."""
        for prefix in self._prefixes():
            self._pages.hold_unsent(prefix)

    def _prefixes(self) -> tuple[str, str, str]:
        """Every prefix the watch and the stage claim a page under, which the sweep reads."""
        return (
            pages_prefix(self._deployment, self._run),
            flags_prefix(self._deployment),
            load_prefix(),
        )

    def _sweep(self, now: datetime) -> list[Paged]:
        moment = self._timer.monotonic()
        if moment - self._last_sweep < self._sweep_every:
            return []
        self._last_sweep = moment
        outcomes = []
        for prefix in self._prefixes():
            outcomes += [paged for _, paged in self._pages.resend(prefix)]
        return outcomes


def _unread(measure: str, source: str, error: Exception) -> str:
    return (
        f"the VM's {measure} could not be read from {source}: {type(error).__name__}. Nothing "
        "reads it as no load, so it is unjudged while it stays unread"
    )
