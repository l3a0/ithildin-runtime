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
3. **It reads the first start's boot from the store, off the VM.** Each start
   creates `core.ExecutionBoot` at `execution_boot_key`, holding the run, the
   container's name and this boot, the same bytes at every start of that
   instance on that boot. A create that finds other bytes standing means
   another boot wrote it, so the VM was replaced or rebooted mid-session, and
   systemd's count, which starts at 0 on every boot, cannot say how often the
   instance restarted. A store that does not answer cannot say either. Both
   read as an absent count. A replacement VM holds nothing of the old one's and
   finds the old one's blob, so it comes up halted.
4. **It halts on an absent count, and on a count past the written number.**
   The count is systemd's `NRestarts`, which a clean exit raises as a crash
   does, so a loop of clean exits halts too. `EXECUTION_HALTED_PAST` is that
   number, so the start after its fourth restart in a session comes up halted.
   A start handed no container's name comes up halted too, since its count
   cannot be told from another instance's.

Each instance's count and halt are its own. One halted instance leaves the other
trading, so the run goes on, and the halt is never the run's.

A halted start runs `SwitchWorker`, the kill switch's pass, which sends no new
order and no plan's own cancel. Beside it runs the start's lookups and its
takeover, as a trading start's does, which cancels an accepted leg whose
partner was not accepted only where the stage's send result is already stored,
the start's own runner is whole and the stage's runner reads as gone, such as
an earlier invocation on this VM or the other instance's removed container. A
stage with no stored result is left to the send handler of an instance still
trading, and one another VM left reads as alive. So a lone leg no instance
reaches waits for the kill switch's pull, which the page names.
It reads no queue, through `WatchQueue`, because the instances share
execution's queue and a loop with no stage deletes every event it has no stage
for, which the instance still trading needs. It pages under
`EXECUTION_HALTED`, naming the instance, its count and the owner's step.

Every start this checks stores a `core.ExecutionStart` once its loop serves the
kill switch, naming how long that took from the unit's start. design.md's
written limit on execution's maximum restart delay plus that time reads it.
"""

from __future__ import annotations

import re
import sys
import threading
import time
from collections.abc import Callable, Sequence
from datetime import datetime

from ithildinruntime.core import (
    RUN_RECORD_FORMAT,
    BlobMissing,
    BlobStore,
    Event,
    EventKind,
    ExecutionBoot,
    ExecutionStart,
    Mode,
    Storage,
    clear_step,
    encode,
    error_name,
    execution_boot_key,
    execution_start_key,
)
from ithildinruntime.execution.runner import Runner

from .units import EXECUTION_HALTED_PAST

__all__ = [
    "HALTED_POLL",
    "UNNAMED",
    "WatchQueue",
    "checks_restarts",
    "halted_words",
    "instance_of",
    "record_start",
    "start_halt",
]

# How often a halted instance reads the kill switch's blob and the run's stop, in seconds. A pull
# reaches its pass within this, well inside monitoring's 2 minute deadline.
HALTED_POLL = 5.0
# The instance a start's record names where systemd handed it no container's name.
UNNAMED = "unnamed"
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


def start_halt(
    storage: Storage,
    *,
    deployment: str,
    run: str,
    runner: Runner,
    limit: int = EXECUTION_HALTED_PAST,
) -> str | None:
    """Why this start comes up halted, or `None` where it trades, as this module's rules say.

    It creates the instance's boot record first, whatever its count, so the
    session's first start of an instance always leaves the boot it ran on.
    """
    instance = instance_of(runner)
    if instance is None:
        return (
            "systemd handed it no container's name, so its count cannot be told from another "
            "instance's"
        )
    boot = runner.boot
    if boot is None:
        return "it was handed no boot id, so its count cannot be told from another boot's"
    key = execution_boot_key(deployment, run, instance)
    record = ExecutionBoot(
        format=RUN_RECORD_FORMAT, deployment=deployment, run=run, instance=instance, boot=boot
    )
    try:
        first = storage.claim(key, encode(record))
    except Exception as error:  # noqa: BLE001 - a record that cannot be read leaves no count
        return (
            f"the record of the boot its first start in this session ran on, {key}, could not "
            f"be read or created: {error_name(error)}. So its count cannot be trusted"
        )
    if not first:
        return (
            f"it starts on a boot other than the one its first start in this session ran on, as "
            f"{key} says, so the VM was replaced or rebooted, and systemd's count, which starts "
            "at 0 on every boot, cannot say how often it restarted"
        )
    count = runner.restart_count
    if count is None:
        return "systemd handed it no count of its restarts"
    if count > limit:
        return f"it restarted {count} times in this session, past its limit of {limit}"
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
    counted = "no count of its restarts" if count is None else f"{count} restarts this session"
    unit = instance.replace("ithildin-execution-", "ithildin-execution@") if instance else None
    why = (
        "--reason 'a leg may rest unhedged; clear once any replaced VM is terminated and the "
        "broker shows no leg resting unhedged'"
    )
    pull = (
        f"`ithildin switch pull --account {account} --name {HALTED_ENTRY} {why}`"
        if account
        else f"`ithildin switch pull --account <account> --name {HALTED_ENTRY} {why}` for each "
        "account `ithildin status` lists"
    )
    when = (
        "So where no instance trades and a leg may rest unhedged, as after a reboot or a "
        "replaced VM brings both up halted"
        if runner.whole
        else "This start's own facts are not whole, so its takeover reaches no stage at all, "
        "and a leg an earlier invocation of it left is reached by no instance. So where a leg "
        "may rest unhedged, even while the other instance trades"
    )
    step = (
        f"On the VM, once the cause is fixed, run `systemctl reset-failed {unit}`, then "
        f"`systemctl restart {unit}`, which clears its count, and it comes up trading if its "
        "boot is the session's first. A start on a replaced or rebooted VM comes up halted "
        "until the next session"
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
        f"VM left reads as alive. {when}, first pull the kill switch with "
        f"{pull}, then look each planned order up at the broker's site. Once any replaced VM "
        "is terminated and no leg rests unhedged there, clear the entry"
        f"{'' if account else ', for each account pulled,'} with "
        f"{clear_step(account or '<account>', HALTED_ENTRY)}. {step}"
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


def recorder(
    started: Callable[[float], bool],
    ending: Callable[[], bool],
    store: Callable[[datetime], object],
    now: Callable[[], datetime],
) -> threading.Thread:
    """A thread that stores the start's record once `started` says the loop serves the switch.

    `started` is the loop's `wait_started`, asked each second, and `ending` says
    the process is ending, which stores nothing.
    """

    def wait() -> None:
        while not started(1.0):
            if ending():
                return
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
