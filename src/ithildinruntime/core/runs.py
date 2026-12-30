"""The records the supervisor and the host store at keys of their own, and the cancel cutoff.

docs/architecture/08-crosscutting-concepts.md's `#### What an output file
holds` gives every blob stored at a key of its own a `format` of its own, so a
reader can tell one release's record from another's. Each record here is at
format 1, except `SupervisorStart`, which is at `SUPERVISOR_START_FORMAT`.

1. **`RunStop`** is the run's clean-shutdown record, at `run_stop_key`. A run
   with no stop ended some other way, and the next start holds its strategies.
2. **`RunHalt`** halts the whole run, at `run_halt_key`. Execution's controls
   refuse every order while one exists, and the supervisor stores no stop
   after one. The supervisor writes one, and so does the host's failure
   handler, `host/ithildin_host.py`, when a component the order path depends
   on reaches its restart cap.
3. **`SupervisorStart`** records one start of the supervisor on one boot of
   its machine, at `supervisor_start_key`. A start on another boot of the same
   run is a machine that changed mid-session, which pages, and one on the same
   boot is a restart the host supervised. `RestartRecord` is the host's record
   of an exit and names no boot, so it cannot tell the two apart. From format
   `SUPERVISOR_START_FORMAT`, 2, it also names the VM's instance id and, on a
   machine that changed, whether an instance refresh launched it, so a later
   start counts the session's unplanned replacements, as the supervisor's `hold`
   says. `read_start` reads a format 1 record, written before #744, as one that
   names neither.
4. **`StrategyHalt`** is one halt of one strategy on one account, in the
   strategy's halts folder. Execution's controls refuse every new order of a
   strategy while its folder holds a firing the release test in `release.py`
   does not release, and read nothing inside the blob.
5. **`MatchRecord`** is one run of the outcome match and the retiring check,
   at `match_key`. It names the journal position the match reached, so the
   next run judges only the requests past it, and monitoring reads the newest
   one's age.
6. **`CapReached`** is the host's failure handler's record of the cap, at `run_cap_key`,
   naming the component, its count across its instances, its last exit and how
   many of its instances still run. The handler writes it before the run's
   halt, so `ithildin halt explain` names the cap even where an earlier halt
   already stood, and `ithildin halt clear` refuses while the newest run from
   yesterday on, in UTC, up to today, holds one. The handler runs without this
   package, so it writes the record's canonical bytes itself, and
   tests/test_restart_cap.py decodes them here.
7. **`ExecutionStart`** records one start of an execution instance, at
   `execution_start_key`: its boot, the count systemd handed it, whether it
   came up halted and why, and how long it took from its unit's start to
   serving the kill switch.
8. **`LoneLegRun`** is one run of execution's timed lone-leg check, at
   `lone_leg_key`. Monitoring reads the newest one's age, so a check that
   stopped pages.
9. **`RunUnhalt`** is a person's lifting of a run's halt, at `unhalt_key`,
   written before anything is removed, and **`RunUnhaltDone`** beside it says
   the run is watched again. `ithildin run unhalt` writes both.

`CANCEL_CUTOFF` is how many minutes before the close the exchange's closing
auction stops taking cancels, as 06-runtime.md's `#### The cancel cutoff`
says. It errs early, and a change to it is a change to a limit.

`CANCEL_LIMIT` is how long a cancel may stay pending, counted from the `cancel`
entry the order waits on, before it pages. `cancel_deadline` takes the earlier
of that and the cancel cutoff of the order's own decision's session. The
supervisor's halt on an unsettled cancel and the kill switch's page on a cancel
left pending both read these, so the two fire at one deadline. They live here
and not in a caps blob, so a caps blob that is missing or unreadable cannot
move them. #513 measures the 2 minutes against Alpaca's own time to confirm a
cancel.

`switch_deadline` is when a pull of the kill switch must have its cancels done:
`CANCEL_LIMIT` after it, or the cancel cutoff of its session where that comes
first. A pull at or past the cutoff has the whole `CANCEL_LIMIT`. The `ithildin`
tool reads the journal at it, and monitoring pages at it, so for a pull before
the cutoff the tool's warning and the page come at one moment. The tool names
the broker's site at once for a pull at or past the cutoff, where monitoring
gives it the whole limit. `runtime.restarts.SLOW_BOUND` is 75% of
`CANCEL_LIMIT`, and bounds an execution start's time to serve the kill switch
plus its longest restart delay, so a start slower than 60 seconds alarms.

`day_start` is midnight in New York at the start of a run's day, as a UTC time.
An order or a cancel by the broker's id planned before it belongs to an earlier
session, which execution's start looks up and the supervisor gives that start a
bounded time to settle. A session before the run's day ends before it, and a
contract-suite run started on the run's day before the open is the run's own.

`MATCH_EVERY` is how often the supervisor records a run of the outcome match
while nothing new moves its position, and `MATCH_BOUND` how old the newest record
may be when monitoring reads it at a decision or a ping-only entry, and when
execution reads it before an order. Six records fit inside the bound, so one
write the store refused pages nothing.

`LONE_LEG_EVERY` and `LONE_LEG_BOUND` are the same two times for the timed
lone-leg check. Three records fit inside the bound, so one write the store
refused pages nothing. `LONE_LEG_MOST` is the longest time a strategy may write
before its lone leg pages. A leg filled at the close comes due that long after
it, so monitoring asks each session's newest record to reach that far past its
close. A change to any of the three is reviewed like a change to a limit.

`newest_match` finds the newest such record of a deployment, in the run of a
given day or one up to `MATCH_LOOK_BACK` before it. The supervisor's first match
run of a process starts from it, execution asks its age before an order, `ithildin
halt clear` reads it before it clears a hold, and `ithildin status` shows it.

`KILL_SWITCH_CANCELS` is how many cancels the kill switch's pass sends one order
in one pull, a cancel the broker refused counting as one, before it leaves the
order to a person at the broker's own site. A takeover of a dead runner's send
stage sends one order no more than that, counting every cancel the journal
holds. A change to it is a change to a
limit.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from .codec import CodecError, decode
from .keys import match_keys, match_prefix, run_part
from .ports import BlobStore
from .records import BlobRef, Mode, _Record
from .sessions import BeforeClose, SessionTable, load_sessions, to_utc

__all__ = [
    "CANCEL_CUTOFF",
    "CANCEL_LIMIT",
    "CapReached",
    "ExecutionStart",
    "IN_DOUBT_LIMIT",
    "KILL_SWITCH_CANCELS",
    "LAUNCH_REFRESH",
    "LAUNCH_UNPLANNED",
    "LONE_LEG_BOUND",
    "LONE_LEG_EVERY",
    "LONE_LEG_MOST",
    "LoneLegRun",
    "MATCH_EVERY",
    "MATCH_LOOK_BACK",
    "MATCH_BOUND",
    "HALTED_RESULT",
    "RUN_RECORD_FORMAT",
    "SUPERVISOR_START_FORMAT",
    "MatchRecord",
    "RunHalt",
    "RunUnhalt",
    "RunUnhaltDone",
    "RunStop",
    "StrategyHalt",
    "SupervisorStart",
    "cancel_cutoff",
    "cancel_deadline",
    "day_start",
    "newest_match",
    "read_start",
    "switch_deadline",
]

RUN_RECORD_FORMAT = 1
# What the reason of each result a run's halt left starts with, before the halt's own reason. The
# supervisor writes it, and `ithildin run unhalt` knows a halt's own results by it.
HALTED_RESULT = "the supervisor halted the run: "
# The format of a supervisor start record that names its instance and its launch, from #744.
SUPERVISOR_START_FORMAT = 2
CANCEL_CUTOFF = 10
CANCEL_LIMIT = timedelta(minutes=2)
# How long an order may stay in doubt, from its `sending`, before the supervisor halts the run:
# `runtime.supervisor.deadline.in_doubt_deadline` reads it, and the send stage's page on an order
# its lookups left in doubt names the halt's time from it. One lookup settles whether the broker
# holds an order of any type, and the send stage looks its own up for 2 minutes, which
# `execution/retrying.py` bounds.
IN_DOUBT_LIMIT = timedelta(minutes=5)
KILL_SWITCH_CANCELS = 3
# How often the supervisor records a run of the outcome match while nothing moves its position,
# and how old the newest record may be at a decision or a ping-only entry before monitoring pages.
MATCH_EVERY = timedelta(minutes=5)
MATCH_BOUND = timedelta(minutes=30)
# The same two for execution's timed lone-leg check, which runs on a thread of its own.
LONE_LEG_EVERY = timedelta(minutes=5)
LONE_LEG_BOUND = timedelta(minutes=15)
# The longest a strategy may let a lone leg stand before it pages. The run stops no sooner than
# 30 minutes past the close, so 10 minutes are left for the check's last records.
LONE_LEG_MOST = timedelta(minutes=20)
# How far back a reader looks for the newest match record, from the run of a given day.
MATCH_LOOK_BACK = timedelta(days=14)


def cancel_cutoff(at: datetime, sessions: SessionTable | None = None) -> datetime:
    """The cancel cutoff of the session the time `at` falls in."""
    table = sessions or load_sessions()
    return to_utc(table.opened_by(at).day, BeforeClose(CANCEL_CUTOFF), table)


def cancel_deadline(
    cancel_at: datetime, decision_at: datetime, sessions: SessionTable | None = None
) -> datetime:
    """When a cancel journaled at `cancel_at` and still pending pages, once past it.

    It is the earlier of `CANCEL_LIMIT` after the cancel and the cancel cutoff
    of the session of the order's decision, `decision_at`.
    """
    return min(cancel_at + CANCEL_LIMIT, cancel_cutoff(decision_at, sessions))


def switch_deadline(at: datetime, sessions: SessionTable | None = None) -> datetime:
    """When the cancels of a pull counted from `at` must be done.

    It is `CANCEL_LIMIT` after `at`, or the cancel cutoff of the session `at`
    falls in where that comes first. From the cutoff on it is `CANCEL_LIMIT`
    after `at`. It halts where the session table cannot say when the cutoff falls.
    """
    cutoff = cancel_cutoff(at, sessions)
    end = at + CANCEL_LIMIT
    return end if at >= cutoff else min(end, cutoff)


def day_start(day: date, sessions: SessionTable | None = None) -> datetime:
    """Midnight in New York at the start of `day`, a session or a weekday with none, in UTC.

    The exchange's offset on `day` comes from the session table, which halts on
    a weekend and on a date outside its range.
    """
    table = sessions or load_sessions()
    return datetime.combine(day, datetime.min.time(), UTC) - table.offset_on(day)


@dataclass(frozen=True)
class RunStop(_Record):
    """The run's clean-shutdown record.

    Every decision had a result, outside a backtest every blob a stored halt
    names was stored, and the run ended.
    """

    format: int
    deployment: str
    run: str
    release: str
    stopped_at: datetime


@dataclass(frozen=True)
class RunHalt(_Record):
    """A halt of the whole run, and why."""

    format: int
    deployment: str
    run: str
    reason: str
    halted_at: datetime


@dataclass(frozen=True)
class RunUnhalt(_Record):
    """A person's lifting of a run's halt, at `unhalt_key`, written before anything is removed.

    - `halt` is the halt it lifts, whole, since its blob goes last.
    - `others` is the reason of each later halt of the run it lifts too. No blob
      but the halted results holds one, since a halt that stands is not replaced.
    - `reason` is the person's own, for lifting it.
    - `removed` names each blob it removes, with its SHA-256, and each result an
      earlier lifting that did not end removed and that is still gone. The bucket
      keeps each one's bytes as an old version, which no role may delete.
    """

    format: int
    deployment: str
    run: str
    halt: RunHalt
    others: tuple[str, ...]
    reason: str
    by: str
    began_at: datetime
    removed: tuple[BlobRef, ...]


@dataclass(frozen=True)
class RunUnhaltDone(_Record):
    """That the lifting which began at `began_at` ended with the run watched again.

    A `RunUnhalt` with none beside it stopped part way, and the next
    `ithildin run unhalt` finishes it.
    """

    format: int
    deployment: str
    run: str
    began_at: datetime
    by: str
    ended_at: datetime


@dataclass(frozen=True)
class CapReached(_Record):
    """A component the order path depends on reached its restart cap in one run.

    - `count` is how many restarts its instances ran in the session, together.
    - `cap` is the component's written cap, which `count` passed, or did not
      where every instance was down.
    - `running` is how many of its `instances` were running when the cap was
      reached, 0 where every instance was down.
    - `last_exit` is the instance whose failure reached the cap, with its
      result and the status its main process ended with.
    """

    format: int
    deployment: str
    run: str
    component: str
    count: int
    cap: int
    running: int
    instances: int
    last_exit: str
    reached_at: datetime


@dataclass(frozen=True)
class SupervisorStart(_Record):
    """One start of the supervisor on one boot of its machine, counted from 1 on that boot.

    - `instance` is the VM's instance id the provisioning step handed the
      start, or `None` where it handed none or the record is of format 1.
    - `launch` is `None` on a start that found no machine changed. On one that
      did, it is `LAUNCH_REFRESH` where an instance refresh, a deploy, launched this
      VM, and `LAUNCH_UNPLANNED` otherwise, which counts toward the session's limit.
    """

    format: int
    deployment: str
    run: str
    boot: str
    count: int
    release: str
    started_at: datetime
    instance: str | None = None
    launch: str | None = None


# The two values of `SupervisorStart.launch` on a start that found its machine changed.
LAUNCH_REFRESH = "refresh"
LAUNCH_UNPLANNED = "unplanned"


@dataclass(frozen=True)
class _SupervisorStartBefore744(_Record):
    """A supervisor start record of format 1, which names no instance and no launch."""

    format: int
    deployment: str
    run: str
    boot: str
    count: int
    release: str
    started_at: datetime


def read_start(data: bytes) -> SupervisorStart:
    """A supervisor start record of either format, refusing bytes that are neither.

    A format 1 record reads with no instance and no launch, so it never counts
    toward the session's unplanned replacements. A record whose format does not
    match what it holds, or whose launch is a word this release does not know,
    is refused, so a caller holds rather than reading it as a deploy.
    """
    try:
        record = decode(data, SupervisorStart)
    except CodecError:
        old = decode(data, _SupervisorStartBefore744)
        if old.format != RUN_RECORD_FORMAT:
            raise CodecError(f"a start of format {old.format} names its launch") from None
        record = SupervisorStart(
            old.format, old.deployment, old.run, old.boot, old.count, old.release, old.started_at
        )
    if record.format == RUN_RECORD_FORMAT:
        if record.instance is not None or record.launch is not None:
            raise CodecError("a supervisor start of format 1 names no instance and no launch")
    elif record.format != SUPERVISOR_START_FORMAT:
        raise CodecError(f"a supervisor start of format {record.format} is not one this reads")
    if record.launch not in (None, LAUNCH_REFRESH, LAUNCH_UNPLANNED):
        raise CodecError(f"a supervisor start's launch {record.launch!r} is not one this reads")
    return record


@dataclass(frozen=True)
class ExecutionStart(_Record):
    """One start of an execution instance, and how long it took to serve the kill switch.

    - `count` is the restarts systemd handed the start, or `None` where it
      handed none, and `limit` the number past which a start comes up halted.
    - `halted` is why the start came up halted, or `None` where it trades.
    - `started_at` is when its unit started it, after the restart's delay, or
      when the process started where the unit handed no time, which `unit_time`
      says. `serving_at` is when the loop's kept handler, which runs the kill
      switch's pass and so every cancel this start serves, had started.
    """

    format: int
    deployment: str
    run: str
    instance: str
    boot: str
    count: int | None
    limit: int
    halted: str | None
    started_at: datetime
    unit_time: bool
    serving_at: datetime


@dataclass(frozen=True)
class StrategyHalt(_Record):
    """One halt of one strategy on one account, naming the run that caused it."""

    format: int
    account: str
    strategy: str
    cause: str
    reason: str
    run: str
    halted_at: datetime


@dataclass(frozen=True)
class MatchRecord(_Record):
    """One run of the outcome match and the retiring check, which the supervisor writes.

    - `through` is the journal position the match reached: every `decision`
      entry numbered at or below it has had each of its requests judged, and
      none past it has. A request still in flight holds it below its entry.
    - `checked` is how many requests this run judged, and `unmatched` how many
      of those it found with no outcome, whose strategies it halted.
    - `retiring` says where the retiring check left the sample it judges for
      each strategy, in the text `core.retiring` writes and reads. An older
      release's text reads as no place.
    - `ran_at` is when the run finished.
    """

    format: int
    deployment: str
    run: str
    through: int
    checked: int
    unmatched: int
    retiring: str
    ran_at: datetime


@dataclass(frozen=True)
class LoneLegRun(_Record):
    """One run of the timed lone-leg check, which an execution instance writes.

    - `through` is the journal's newest entry the run read.
    - `lone` is how many pairs the run judged as past their written time with
      their legs filled in different shares.
    - `ran_at` is when the run read the clock, before it read the journal.
    """

    format: int
    deployment: str
    run: str
    through: int
    lone: int
    ran_at: datetime


def newest_match(store: BlobStore, deployment: str, mode: Mode, today: date) -> MatchRecord | None:
    """The newest match record of the run of `today`, or of one up to `MATCH_LOOK_BACK` before.

    It reads each day's run from `today` back, and stops at the first that holds
    a record. A store's error, and a record that is not one, are raised.
    """
    day = today
    while day >= today - MATCH_LOOK_BACK:
        prefix = match_prefix(deployment, run_part(mode, day, day))
        keys = match_keys(store.list(prefix, None), prefix)
        if keys:
            return decode(store.get(keys[-1]), MatchRecord)
        day -= timedelta(days=1)
    return None
