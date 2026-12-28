"""Whether an execution start comes up halted past its restarts, and the record of each start.

Execution has no start limit, because stopping it would leave nothing serving a
cancel or the kill switch, so a crash loop in its trading path would restart it
for ever, sending new orders at each start. A start that comes up halted sends
none, and still serves the kill switch. docs/design.md's `#### Automatic
restarts: the two components that keep on past their cap` gives the reasoning.

`runtime.entry.run_execution` asks `start_halt` once it has the run's plan, and
before it builds anything that sends.

1. **It asks only where a host's unit runs execution.** That is a process
   handed a runner, in shadow, paper or live. A backtest is never handed one,
   so it never comes up halted.
2. **It asks only during a session.** Once the run's stop is stored, execution
   exits cleanly and its unit restarts it until the stop timer, and those starts
   neither halt nor page. A stop the store cannot say is stored reads as not
   stored, so the check runs.
3. **It counts on the start's own boot.** The count is systemd's `NRestarts`,
   which starts at 0 on every boot, so a start on a replaced or rebooted VM
   counts from there and trades. A crash loop that also replaces or reboots
   the VM gets a fresh count on each boot, so that loop is bounded by how fast
   the Auto Scaling group replaces VMs, which takes minutes.
4. **It halts on an absent count, and on a count past the written number.**
   A clean exit raises the count as a crash does, so a loop of clean exits
   halts too. `EXECUTION_HALTED_PAST` is that number, so an instance's fourth
   restart on one boot in a session comes up halted. A start handed no
   container's name comes up halted too, since its count cannot be told from
   another instance's, and so does one handed no boot id.
5. **It halts on its restart switch.** The unit reads execution's restart
   switch at every start and hands its position in. A switch absent or
   unread brings any start up halted, the morning's included, and a switch
   off brings a restart up halted, a start counting at least one restart on
   its boot. A start with no restart counted, the morning's or the owner's by
   hand, trades with the switch off. A unit that hands no position in at all
   was written before the switch, as on a VM whose units the owner has not yet
   applied, so its start reads no switch. docs/design.md's `#### Automatic
   restarts: the switch that turns healing off` gives the reasoning.

Each instance's count and halt are its own. One halted instance leaves the other
trading, so the run goes on, and the halt is never the run's.

A halted start runs `SwitchWorker`, the kill switch's pass, which sends no new
order and no plan's own cancel. Beside it runs the start's lookups and its
takeover, as a trading start's does, which cancels an accepted leg whose
partner was not accepted only where the stage's send result is already stored,
the start's own runner is whole and the stage's runner reads as gone, such as
an earlier invocation on this VM or the other instance's removed container. A
stage with no stored result is left to the send handler of an instance still
trading, and one another VM left reads as gone only once the Auto Scaling
group has ended that VM. So a lone leg no instance
reaches waits for the kill switch's pull, which the page names.
It reads no queue, through `WatchQueue`, because the instances share
execution's queue and a loop with no stage deletes every event it has no stage
for, which the instance still trading needs. It pages under
`EXECUTION_HALTED`, naming the instance, its count and the owner's step.

Every start this checks stores a `core.ExecutionStart` once its loop serves the
kill switch, naming how long that took from the unit's start. design.md's
written limit asks that execution's maximum restart delay plus that time sit
below `core.CANCEL_LIMIT`, the 2 minutes a pull of the kill switch has to get
its cancels done. So `slow_start` finds a start whose time plus
`EXECUTION_MAX_DELAY` passes `SLOW_BOUND`, 75% of that limit, and the start
raises `EXECUTION_SLOW_START` once: as soon as its wait to serve passes the
bound, while it still waits, or as it stores its record. The alarm's reason, in
the host's journal, names the instance and the seconds. A start that hangs
after building its loop and never serves the kill switch stores no record, and
still raises the alarm once its wait passes the bound. One that hangs before
its loop is built starts no recorder, so raises nothing here.
"""

from __future__ import annotations

import re
import sys
import threading
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta

from ithildinruntime.core import (
    CANCEL_LIMIT,
    RUN_RECORD_FORMAT,
    BlobMissing,
    BlobStore,
    Event,
    EventKind,
    ExecutionStart,
    Mode,
    Storage,
    clear_step,
    encode,
    error_name,
    execution_start_key,
)
from ithildinruntime.core.broker_step import RESTS_ALONE, SEND_ENDS, SENDS_ENDED
from ithildinruntime.execution.runner import Runner

from .units import EXECUTION_HALTED_PAST, EXECUTION_MAX_DELAY

__all__ = [
    "HALTED_POLL",
    "SLOW_BOUND",
    "UNNAMED",
    "WatchQueue",
    "checks_restarts",
    "halted_words",
    "instance_of",
    "record_start",
    "slow_start",
    "slow_words",
    "start_halt",
]

# How often a halted instance reads the kill switch's blob and the run's stop, in seconds. A pull
# reaches its pass within this, well inside monitoring's 2 minute deadline.
HALTED_POLL = 5.0
# The instance a start's record names where systemd handed it no container's name.
UNNAMED = "unnamed"
# The most a start's time to serve the kill switch plus execution's longest restart delay may
# take before it pages: 75% of the time a pull has to get its cancels done, so 90 seconds.
SLOW_BOUND = CANCEL_LIMIT * 3 / 4
# The modes a host's unit runs execution in.
_HOSTED = frozenset({Mode.SHADOW, Mode.PAPER, Mode.LIVE})
# An execution container's name, as `runtime/units.py` names it.
_CONTAINER = re.compile(r"ithildin-execution-[1-9][0-9]{0,2}")


def checks_restarts(mode: Mode | str, runner: Runner | None) -> bool:
    """Whether a start counts its restarts: a host's unit runs it, in shadow, paper or live."""
    return runner is not None and Mode(mode) in _HOSTED


def instance_of(runner: Runner) -> str | None:
    """The instance's container name, or `None` where systemd handed in none well formed."""
    name = runner.container
    return name if name is not None and _CONTAINER.fullmatch(name) else None


def start_halt(runner: Runner, *, limit: int = EXECUTION_HALTED_PAST) -> str | None:
    """Why this start comes up halted, or `None` where it trades, as this module's rules say."""
    if instance_of(runner) is None:
        return (
            "systemd handed it no container's name, so its count cannot be told from another "
            "instance's"
        )
    if runner.boot is None:
        return "it was handed no boot id, so its count cannot be told from another boot's"
    count = runner.restart_count
    if count is None:
        return "systemd handed it no count of its restarts"
    switch = runner.restart_switch
    if switch is not None and switch not in ("on", "off"):
        if switch == "absent":
            return "its restart switch is absent from the store"
        return "its restart switch could not be read"
    if switch == "off" and count > 0:
        return (
            f"its restart switch is off and it restarted {count} times on this boot in this "
            "session. Turning the switch on restarts nothing, so it stays halted until the owner "
            "restarts it by hand, until the next session's start, until the VM is replaced, or "
            "until, with the switch on, it crashes and restarts within its limit"
        )
    if count > limit:
        return f"it restarted {count} times on this boot in this session, past its limit of {limit}"
    return None


# The kill switch entry a halted start's page names, so its clear ends this cause and no other.
HALTED_ENTRY = "halted-start"


def halted_words(scope: str, runner: Runner, reason: str, account: str | None = None) -> str:
    """The page that an instance came up halted, naming it, its count and the owner's step.

    The start's takeover reaches only some stages, so the page names the kill
    switch's pull, on `account` where it is known, for a leg it may leave.
    """
    instance = instance_of(runner)
    named = instance or "an execution instance with no container's name"
    count = runner.restart_count
    counted = "no count of its restarts" if count is None else f"{count} restarts on this boot"
    unit = instance.replace("ithildin-execution-", "ithildin-execution@") if instance else None
    why = (
        "--reason 'a leg may rest unhedged; clear once "
        f"{SENDS_ENDED}, the broker shows no leg resting unhedged and no other VM still runs the "
        "session'"
    )
    pull = (
        f"`ithildin switch pull --account {account} --name {HALTED_ENTRY} {why}`"
        if account
        else f"`ithildin switch pull --account <account> --name {HALTED_ENTRY} {why}` for each "
        "account `ithildin status` lists"
    )
    when = (
        "So where no instance trades and a leg may rest unhedged"
        if runner.whole
        else "This start's own facts are not whole, so its takeover reaches no stage at all, "
        "and a leg an earlier invocation of it left is reached by no instance. So where a leg "
        "may rest unhedged, even while the other instance trades"
    )
    step = (
        f"On the VM, once the cause is fixed, run `systemctl reset-failed {unit}`, then "
        f"`systemctl restart {unit}`, which clears its count, and it comes up trading"
        if unit is not None
        else "Read `journalctl -u 'ithildin-execution@*'` on the VM to learn which unit it is"
    )
    return (
        f"{scope}: {named} came up halted, with {counted}: {reason}. It sends no new order "
        "and no plan's own cancel, serves the kill switch, and reads no queue. The other "
        "instance trades on where it runs, and where none does, each decision halts at its "
        "deadline and the session waits for the owner. Its start cancels an accepted leg whose "
        "partner was not accepted only where the stage's send result is already stored, its own "
        "runner's facts are whole and the stage's runner reads as gone. A stage with no stored "
        "result is left to the send handler of an instance still trading, and a stage another "
        f"VM left reads as gone only once the Auto Scaling group has ended that VM. {when}, first "
        "pull the kill switch with "
        f"{pull}. {RESTS_ALONE}. Then look each planned order up at the broker's site. Once "
        f"{SENDS_ENDED}, the broker shows no leg resting unhedged and no other VM still runs the "
        "session, clear the entry"
        f"{'' if account else ', for each account pulled,'} with "
        f"{clear_step(account or '<account>', HALTED_ENTRY)}. {SEND_ENDS}. {step}"
    )


def record_start(
    storage: Storage,
    *,
    deployment: str,
    run: str,
    runner: Runner,
    halted: str | None,
    started_at: datetime,
    unit_time: bool,
    serving_at: datetime,
    limit: int = EXECUTION_HALTED_PAST,
) -> str | None:
    """Store this start's record, and return its key, or `None` where the store did not take it.

    The record is a measurement, so a store that does not take it costs the
    reading and stops nothing. It says so on standard error.
    """
    instance = instance_of(runner) or UNNAMED
    key = execution_start_key(deployment, run, instance, started_at)
    record = ExecutionStart(
        format=RUN_RECORD_FORMAT,
        deployment=deployment,
        run=run,
        instance=instance,
        boot=runner.boot or "",
        count=runner.restart_count,
        limit=limit,
        halted=halted,
        started_at=started_at,
        unit_time=unit_time,
        serving_at=serving_at,
    )
    try:
        storage.keep(key, encode(record))
    except Exception as error:  # noqa: BLE001 - a measurement that cannot be stored stops nothing
        sys.stderr.write(
            f"execution: the record of this start, {key}, was not stored: {error_name(error)}\n"
        )
        return None
    return key


def slow_start(
    started_at: datetime, serving_at: datetime, *, max_delay: int = EXECUTION_MAX_DELAY
) -> timedelta | None:
    """How long a start took to serve the kill switch, where that plus `max_delay` passes the bound.

    `max_delay` is execution's longest restart delay, in seconds. It returns
    `None` where the sum is at or within `SLOW_BOUND`.
    """
    took = serving_at - started_at
    return took if took + timedelta(seconds=max_delay) > SLOW_BOUND else None


def slow_words(
    scope: str,
    runner: Runner,
    took: timedelta,
    unit_time: bool,
    *,
    served: bool = True,
    max_delay: int = EXECUTION_MAX_DELAY,
) -> str:
    """The alarm that a start was so slow to serve the kill switch a pull's cancels may be late.

    `served` says whether the start served it after `took`, or still waits.
    It names the instance and the seconds, and no order or position.
    """
    instance = instance_of(runner)
    named = instance or "an execution instance with no container's name"
    unit = instance.replace("ithildin-execution-", "ithildin-execution@") if instance else None
    seconds = took.total_seconds()
    since = (
        "its unit's start"
        if unit_time
        else "its process's start, which leaves out the container's own start, so it took "
        "longer still"
    )
    lines = f"`journalctl -u {unit}`" if unit else "`journalctl -u 'ithildin-execution@*'`"
    did = (
        f"took {seconds:.0f} seconds from {since} to serving the kill switch"
        if served
        else f"has not served the kill switch {seconds:.0f} seconds after {since}"
    )
    return (
        f"{scope}: {named} {did}. "
        f"With execution's longest restart delay of {max_delay} seconds that is "
        f"{seconds + max_delay:.0f} seconds, past {SLOW_BOUND.total_seconds():.0f}, 75% of the "
        f"{CANCEL_LIMIT.total_seconds():.0f} seconds a pull of the kill switch has to get its "
        "cancels done. So a pull made while it restarts may have its cancels late, which "
        f"monitoring pages at the deadline. Read {lines} on the VM for what the start waited on"
    )


def recorder(
    started: Callable[[float], bool],
    ending: Callable[[], bool],
    store: Callable[[datetime], object],
    now: Callable[[], datetime],
    waiting: Callable[[datetime], object] | None = None,
) -> threading.Thread:
    """A thread that stores the start's record once `started` says the loop serves the switch.

    `started` is the loop's `wait_started`, asked each second, and `ending` says
    the process is ending, which stores nothing. `waiting`, where given, is
    handed the time after each second the loop does not yet serve, so a start
    that hangs can raise its alarm before it serves or without serving. An
    error in it is written to standard error and stops neither the wait nor the
    record.
    """

    def wait() -> None:
        while not started(1.0):
            if ending():
                return
            if waiting is not None:
                try:
                    waiting(now())
                except Exception as error:  # noqa: BLE001 - an alarm's error loses no record
                    sys.stderr.write(
                        f"execution: the wait's alarm on this start failed: {error_name(error)}\n"
                    )
        store(now())

    return threading.Thread(target=wait, name="execution-start-record", daemon=True)


class WatchQueue:
    """A queue that reads no queue: it hears its blobs by reading each one's tag.

    A halted instance hears the account's kill switch and the run's stop this
    way. Each `receive` waits `every` seconds, then reads each key's tag and
    hands out one created event for each key whose tag differs from the last
    one it read, its first read included where the blob is stored. An event is
    only a reason to read, as for any queue. A blob that is gone is read as
    absent, so its next creation is heard. A key the store does not answer for
    gives no event and keeps its last tag, so the read after the outage hears
    a change. `done`, `extend` and `release` hold nothing, since nothing was
    taken from a queue.
    """

    def __init__(
        self,
        store: BlobStore,
        bucket: str,
        keys: Sequence[str],
        every: float = HALTED_POLL,
        wait: Callable[[float], object] = time.sleep,
    ) -> None:
        self._store = store
        self._bucket = bucket
        self._keys = tuple(keys)
        self._every = every
        self._wait = wait
        self._seen: dict[str, str | None] = {}
        self._reads = 0

    def receive(self, limit: int) -> Sequence[Event]:
        self._wait(self._every)
        self._reads += 1
        events: list[Event] = []
        for key in self._keys:
            try:
                tag: str | None = self._store.head(key).etag
            except BlobMissing:
                tag = None
            except Exception:  # noqa: BLE001 - a store that does not answer says nothing yet
                continue
            if key in self._seen and self._seen[key] == tag:
                continue
            if tag is not None and len(events) >= limit:
                # Left unread, so the next receive hears it.
                continue
            self._seen[key] = tag
            if tag is not None:
                handle = f"watch-{self._reads}-{len(events)}"
                events.append(Event(self._bucket, key, EventKind.CREATED, tag, None, handle))
        return events

    def done(self, event: Event) -> None:
        return None

    def extend(self, event: Event) -> None:
        return None

    def release(self, event: Event) -> None:
        return None
