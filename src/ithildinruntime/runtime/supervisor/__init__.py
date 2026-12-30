"""The supervisor: it writes the run's plan, watches its results, and writes the run's stop.

design.md's `### Rule 7: how a run starts` and `### Rule 7: how a run stops`
give the rules. The supervisor starts and stops no process: the host's units
keep every worker running, and the host's path unit starts them once the
supervisor writes the local release file. It holds nothing in memory that a
restart would need, because it reads the plan, the results and the journal
from storage each time.

It imports `core`, `journal`, `adapters` and `runtime.loop` alone, as
05-building-blocks.md's import rule says, so `runtime/entry.py` builds the
table, the settings and the adapters and hands them in. It runs no receive
loop, because `ReceiveLoop` refuses a component with no stage. It reads
storage on its own tick instead, which its deadline needs in any case, and it
never waits on `Clock.wait_until`.

One start runs in this order.

1. A day the dead-man check expects no ping, a weekend, ends at once, with no
   plan and no release file. A weekday market holiday runs, with a plan of
   ping-only entries and no decision, as `core/plan.py` says.
2. It reads today's start records, so the hold can tell a machine that changed
   mid-session, which pages, from a restart, which does not, and count the
   session's unplanned replacements from the launch each record names.
3. Outside a backtest it runs the hold after an unclean stop, as `hold` says,
   and alarms on each strategy a halt still holds from before. A hold check
   that cannot finish writes no plan and no release file.
   Then it runs the outcome match and the retiring check to the journal's head,
   as `match` says. Where they could not run it alarms and still releases its
   workers, and a clear of the hold after an unclean stop waits for a match run
   past it.
4. It records its own start, numbered one past the newest of its boot, only now
   that the hold has finished, so a start that died mid-hold leaves none. The
   record names the VM's instance id and, on a machine that changed, whether an
   instance refresh launched it, as `hold` says.
5. It stores the run's plan, create-only. An equal plan already stored is
   done, and a different one ends the start.
6. It writes the local release file, naming the plan's release, the run and
   this boot.
7. On each tick, outside a backtest, it checks the deadline of each order in
   doubt, as `deadline` says, and halts the run past it. A journal it cannot read
   halts the run too, once `Storage.patient` has tried its reads again for as long
   as `core.Storage` tries one of its own. One an earlier session
   left halts only once `START_SETTLE_LIMIT` has passed since the run's earliest
   start record and it is still unsettled, so execution's start has had that
   long to look it up. It then stores its
   heartbeat, which monitoring reads, and runs the outcome match again. It also
   reports to the session-ready check every `READY_EVERY` seconds, from the first
   tick on, because the plan is stored or read by then. The check is due each
   weekday morning, and a report that fails is dropped as a beat is, since the
   check pages when reports stop.
8. It stores the run's stop once every stage has a result for every decision,
   monitoring has recorded every ping-only entry, and, outside a backtest,
   every blob a stored halt of the run names is stored, as `marks` says, a halt
   an instance waiting on another's claim stored beside a send result included,
   the run's end has passed by `STOP_AFTER_CLOSE`, the outcome match has
   run at or after `IN_FLIGHT_AFTER_CLOSE` past the close, and the retiring check
   has judged the session of each strategy with a sample. The run's end is the
   later of its session's close and its last ping-only entry, so a holiday's
   run ends after its ping and an early close's after the full day's ping. The
   first holds only once execution's read after the close, `execution/close`, a
   stage of the table, has a result at the session's last decision, a read that
   halted included, as design.md's `## Decisions` entry 13 of 2026-12-01 rules,
   and the daily report, `monitoring/report`, and the comparison with a replay
   of the same day, `monitoring/replay`, have one too. Outside a backtest it
   first reads the run's halt, and stores the stop only where the store answers
   that there is none. Where the run's halt could not be stored, a halt of each
   strategy stands in for it, and where none of those can be stored either, the
   supervisor stays up and tries again on each tick. Outside a backtest a start
   first looks for one naming its run, and stores the run's halt from it and
   ends with 3, and halts the run where those halts cannot be read. The stop
   reads them again, and stores no stop and ends with 1 where it cannot.
   Once the stop is stored, and outside a backtest, it stores each checkpoint of
   the journal that `CHECKPOINT` entries fill and that is not there, as
   `Journal.write_checkpoints` says, so one missed on another day is made up.
   No worker waits for it then. The host takes the session as over once this
   process exits, so its restart cap still counts until the write ends. A fault
   while it writes leaves the stop and the exit as they were, and one line of
   standard error names it.
9. A result still missing `STALL_AFTER_CLOSE` past the close, a blob a stored
   halt names that is still not stored or a result that cannot be read that
   long past the close, an outcome match
   that has not run since `IN_FLIGHT_AFTER_CLOSE` past the close, a retiring
   check that has not judged the session, or a ping-only
   entry monitoring has not recorded that long past the entry's own time,
   alarms, naming each against its own time, and the start ends with no stop.
   Where this start's alarms named a strategy held, by its own hold, by a halt
   no clear has released or by a read that failed, the alarm says it stays held
   while a halt no clear has released is there, and that a later start still
   stores the stop, rather than promise that the start keeps the next session
   from holding it.

It is safe as one instance, because each write it makes is create-only. A
second instance acting on the same read of the run needs the plan's lease,
which #210 builds.
"""

from __future__ import annotations

import os
import secrets
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path

from ithildinruntime.core import (
    HALTED_RESULT,
    HEARTBEAT_FORMAT,
    LAUNCH_REFRESH,
    LAUNCH_UNPLANNED,
    MATCH_BOUND,
    REGISTRATIONS,
    RETIRED_STANDS,
    RUN_RECORD_FORMAT,
    SUPERVISOR_START_FORMAT,
    Alerts,
    BlobHeader,
    BlobStore,
    CodecError,
    CostSchedule,
    DecisionResult,
    Halt,
    Heartbeat,
    Mode,
    OrderRecord,
    OrderState,
    Patient,
    Plan,
    RegistrationFiles,
    ReleaseTest,
    RunHalt,
    RunStop,
    ScheduleTime,
    SessionTable,
    Storage,
    StoreError,
    StrategyHalt,
    SupervisorStart,
    SwitchPosition,
    SwitchUnreadable,
    Timer,
    build_plan,
    day_start,
    decode,
    encode,
    heartbeat_key,
    is_halt_firing,
    is_retired_firing,
    journal_prefix,
    load_sessions,
    ping_entry_key,
    ping_times,
    plan_key,
    read_kill_switch,
    read_plan,
    read_start,
    release_said,
    result_key,
    run_halt_key,
    run_part,
    run_stop_key,
    sha256_of,
    starts_prefix,
    strategy_halts_prefix,
    supervisor_start_key,
    what_ran,
)
from ithildinruntime.core.broker_step import leg_name, site_step
from ithildinruntime.core.switch import clear_step, pull_step
from ithildinruntime.journal import DOUBTFUL, Journal, View
from ithildinruntime.runtime.loop import Table

from .alarms import (
    CANCEL_UNSETTLED,
    HALT_STANDS,
    LAUNCH_UNREAD,
    MATCH_STOPPED,
    PLAN_UNSTORED,
    RELEASE_UNWRITTEN,
    RESTART_SWITCH,
    RUN_HALT_IN_PLACE,
    RUN_HALT_STORED,
    RUN_HALT_UNREAD,
    RUN_HALT_UNSTORED,
    RUN_HALTED,
    STALL,
    START_UNRECORDED,
    START_UNWRITTEN,
    STARTS_UNREAD,
    STOP_ASKED,
    STOP_ASKED_BEFORE_HALT,
    raiser,
    run_again_for_the_plans,
    say,
)
from .deadline import (
    IN_FLIGHT_AFTER_CLOSE,
    STALL_AFTER_CLOSE,
    START_SETTLE_LIMIT,
    STOP_AFTER_CLOSE,
    past_deadline,
    rows_past_deadline,
)
from .hold import COMPONENT as HOLD_COMPONENT
from .hold import (
    HoldFailed,
    Launch,
    Starts,
    Unclean,
    clears_of,
    hold_after_unclean_stops,
    launch_step,
    launch_unread,
    replaced,
    who,
    write_halts,
)
from .marks import Marks
from .match import Match

__all__ = [
    "EXIT_ASKED",
    "EXIT_FAILED",
    "EXIT_HALTED",
    "EXIT_HELD",
    "EXIT_PLAN",
    "EXIT_STALLED",
    "EXIT_STOPPED",
    "READY_EVERY",
    "Outcome",
    "Supervisor",
    "read_release_file",
]

# What a start ends with, for the host's unit. 0 is a run stopped, or nothing to do.
EXIT_STOPPED = 0
EXIT_FAILED = 1
EXIT_HALTED = 3
EXIT_STALLED = 4
EXIT_HELD = 5
EXIT_PLAN = 6
EXIT_ASKED = 7
# How often the supervisor reports to the session-ready check once its plan is stored or read.
# The check's alarm reads five-minute periods, so this puts several reports in each.
READY_EVERY = 60.0
# The least time between two reads of the restart switches, in seconds, so a beat each tick costs
# one read a minute, of at most two tries on AWS. Each beat between carries the last read's
# positions.
SWITCHES_EVERY = 60.0
# The cause a strategy's halt names where it stands in for a run's halt that could not be stored.
RUN_HALT_CAUSE = "run_halt"
# How a strategy's halt that stands in for the run's own begins its reason.
OWED = "the run's halt could not be stored: "
_COMPONENT = "supervisor"

# The kill switch entry the pages on a run's halt that could not be stored tell a person to pull
# under, so clearing it once each position is confirmed ends that cause's pull and no other.
RUN_HALT_ENTRY = "run-halt-unstored"


def read_release_file(path: Path) -> tuple[str, str, str] | None:
    """The release, the run and the boot a local release file names, or `None`.

    The supervisor writes the file as those three lines, and each worker's unit reads
    the digest on the first through the host script's `digest`. A file that cannot be
    read or decoded, or holds another form, names nothing.
    """
    try:
        lines = path.read_text().split("\n")
    except (OSError, UnicodeDecodeError):
        return None
    if len(lines) != 4 or lines[3] or not all(lines[:3]):
        return None
    return lines[0], lines[1], lines[2]


@dataclass(frozen=True)
class Outcome:
    """How one start ended: the exit code, and the one line that says why."""

    code: int
    line: str


def _no_costs(strategy: str) -> CostSchedule:
    """The terms of a supervisor handed none, so a sample's session reads as not measured."""
    raise Halt(f"no cost terms of {strategy} were handed to the supervisor")


class Supervisor:
    """One deployment's supervisor, for one run."""

    def __init__(
        self,
        *,
        mode: Mode,
        deployment: str,
        account: str,
        store: BlobStore,
        storage: Storage,
        table: Table,
        schedules: Mapping[str, Sequence[ScheduleTime]],
        release: str,
        boot: str,
        timer: Timer,
        alerts: Alerts,
        release_file: Path | None,
        wait: Callable[[float], bool],
        tick: float = 10.0,
        sessions: SessionTable | None = None,
        span: tuple[date, date] | None = None,
        say: Callable[[str], None] = print,
        ready: Callable[[], None] | None = None,
        ready_every: float = READY_EVERY,
        launch: Launch | None = None,
        switches: Callable[[], Mapping[str, str]] | None = None,
        switches_every: float = SWITCHES_EVERY,
        costs: Callable[[str], CostSchedule] = _no_costs,
        registrations: Path | RegistrationFiles = REGISTRATIONS,
        bundle: str | None = None,
    ) -> None:
        self._mode = Mode(mode)
        if (self._mode is Mode.BACKTEST) != (span is not None):
            raise ValueError("a backtest's supervisor is handed its span, and only a backtest's")
        self._deployment = deployment
        self._account = account
        self._store = store
        self._storage = storage
        self._table = table
        self._schedules = schedules
        self._release = release
        self._boot = boot
        # Why Auto Scaling launched this VM, from the provisioning step, or `None` where nothing
        # handed one in, which counts a changed machine as an unplanned replacement.
        self._launch = launch
        self._timer = timer
        self._alerts = alerts
        # Who clears each alarm is read from the mode here, once, and no call site passes it.
        live = self._mode is Mode.LIVE
        self._raise: Callable[..., None] = raiser(alerts, deployment=deployment, live=live)
        self._release_file = release_file
        self._wait = wait
        self._tick = tick
        self._sessions = sessions or load_sessions()
        self._span = span
        self._say = say
        # The type of the error the last beat met, so each fault is named once as it starts.
        self._beat_fault: str | None = None
        self._ready = ready
        self._ready_every = ready_every
        self._ready_last: float | None = None
        self._ready_fault: str | None = None
        # The outcome match of this run, built once the run is known outside a backtest, the time
        # its last run finished, and the type of the error its last run met.
        self._match: Match | None = None
        self._matched_at: datetime | None = None
        self._match_fault: str | None = None
        # The read of every container's restart switch, `runtime.restart_switches`'s, or `None`
        # where nothing hands one in. Each beat carries the last read's positions, `None` until
        # a read and after one that failed. `_seen` is the last read that succeeded, which a
        # flip is told from, and `_switch_fault` the type of the error the last read met.
        self._switches = switches
        # A strategy's cost terms by its name, and the folder of the release's registrations,
        # which the retiring check reads. `runtime` hands the terms in, since this package may
        # not import the cost model.
        self._costs = costs
        self._registrations = registrations
        self._bundle = bundle
        self._switches_every = switches_every
        self._switches_last: float | None = None
        self._positions: tuple[SwitchPosition, ...] | None = None
        self._seen: dict[str, str] | None = None
        self._switch_fault: str | None = None

    @property
    def _trading(self) -> bool:
        return self._mode is not Mode.BACKTEST

    def run(self, today: date) -> Outcome:
        """One start of the supervisor on `today`, to the run's stop or the reason it ends."""
        if self._span is not None:
            first, last = self._span
        else:
            if today not in self._sessions.sessions:
                try:
                    due = ping_times(today, self._schedules, self._sessions)
                except Halt as halt:
                    self._raise(
                        PLAN_UNSTORED,
                        f"{self._deployment}: the supervisor could not tell whether "
                        f"{today.isoformat()} needs a run, so it writes no plan and the "
                        f"dead-man check pages at its time: {halt.reason}. A date past the "
                        "session table's range needs a release with a longer table",
                    )
                    return Outcome(EXIT_PLAN, halt.reason)
                if not due:
                    return Outcome(
                        EXIT_STOPPED,
                        f"no session and no ping due on {today.isoformat()}, so no run starts",
                    )
            first = last = today
        run = run_part(self._mode, first, last)
        count: int | None = None
        try:
            starts, count = self._read_starts(run)
        except Exception as error:
            # The hold cannot tell a restart from a machine that stopped uncleanly, so it holds,
            # and a boot name of its own for this start keeps a pause of it from covering any
            # other.
            unknown = f"unknown-{secrets.token_hex(4)}"
            starts = Starts(
                self._plan_may_stand(run),
                (),
                False,
                self._released_here(run),
                unread=unknown,
                boot=self._boot,
                launch=self._launch,
            )
            self._raise(
                STARTS_UNREAD,
                f"{self._deployment}: the start records of {run} could not be read: {_said(error)}",
            )
        unread_launch = launch_unread(self._launch)
        if unread_launch is not None and self._launch is not None and not starts.this_boot:
            self._raise(
                LAUNCH_UNREAD,
                f"{self._deployment}: this VM cannot tell a deploy from an unplanned replacement, "
                f"because {unread_launch}. Until it can, a change of machine in this session "
                f"counts as unplanned, and the second holds every strategy, a deploy included. "
                f"{launch_step(self._launch)}",
            )
        found: tuple[Unclean, ...] = ()
        standing: list[str] = []
        if self._trading:
            try:
                found = hold_after_unclean_stops(
                    storage=self._storage,
                    # Its reading of the book halts on a confirmation it could not read, so every
                    # blob is tried again here. The first check of orders in doubt waits for it.
                    journal=Journal(self._patient(), self._account, secrets.token_hex(16)),
                    mode=self._mode,
                    deployment=self._deployment,
                    account=self._account,
                    strategies=[s.name for s in self._table.strategies],
                    today=today,
                    starts=starts,
                    sessions=self._sessions,
                    now=self._timer.now,
                    alarm=self._alerts.alarm,
                    say=self._say,
                )
            except HoldFailed as failed:
                return Outcome(EXIT_HELD, f"the hold check could not finish: {failed}")
            if not found:
                # The hold's own alarm already names what it held on this start.
                standing = self._name_standing_halts(today)
            # Both checks run to the journal's head before any worker of this start is released.
            self._match = Match(
                store=self._store,
                storage=self._storage,
                mode=self._mode,
                deployment=self._deployment,
                account=self._account,
                run=run,
                today=today,
                sessions=self._sessions,
                now=self._timer.now,
                alarm=self._raise,
                strategies=self._table.strategies,
                costs=self._costs,
                registrations=self._registrations,
            )
            self._check(record=True)
        # Recorded only once the hold has finished, so a start that died mid-hold, or whose
        # hold failed, never makes its restart read as supervised. Without this boot's record,
        # a later start could not tell that this machine changed, so a start that cannot record
        # itself, and whose boot has no record yet, releases no worker.
        recorded = count is not None and self._record_start(run, count, starts)
        if not recorded and not starts.this_boot:
            after = (
                "the workers it released earlier run on with no supervisor"
                if starts.released
                else "no worker of it starts"
            )
            self._raise(
                START_UNRECORDED,
                f"{self._deployment}: no start record of {run} that names this machine could "
                f"be read or written, so it writes no plan and no release file, and {after}. "
                "Start the supervisor's unit "
                "again once the store answers",
            )
            return Outcome(EXIT_HELD, f"no start record of {run} names this machine")
        try:
            plan = self._store_plan(first, last)
        except Halt as halt:
            self._raise(
                PLAN_UNSTORED,
                f"{self._deployment}: the supervisor could not store the plan of {run}, so "
                "nothing watches its orders in doubt and nothing writes its stop: "
                f"{halt.reason}. A plan of another release means the pin moved during the "
                "session, and the next session runs the new release. A plan of other strategies "
                "than this machine holds means the strategies' pin moved. There, "
                f"{run_again_for_the_plans(self._mode)}. Otherwise start the supervisor's unit "
                "again once the store answers",
            )
            return Outcome(EXIT_PLAN, halt.reason)
        try:
            self._write_release_file(plan.release, plan.run)
        except OSError as error:
            # No worker starts without the file, so this fails closed, and says so.
            after = (
                "the workers it released earlier run on with no supervisor"
                if self._released_here(plan.run)
                else "no worker on this machine starts"
            )
            self._raise(
                RELEASE_UNWRITTEN,
                f"{self._deployment}: the local release file could not be written, so {after}: "
                f"{type(error).__name__}: {error}. Start the supervisor's unit again once its "
                "directory is writable by the supervisor alone",
            )
            return Outcome(EXIT_PLAN, f"the local release file could not be written: {error}")
        return self._watch(plan, held=bool(found) or bool(standing))

    def _name_standing_halts(self, today: date) -> list[str]:
        """Alarm on each strategy a halt still holds, which a later clean start never clears,
        and return those it named.

        A halt stands while its folder holds a firing the release test does not
        release. The journal is read only once a folder lists a blob. The alarm
        says, for each strategy, why a clear naming its halt released nothing,
        or that the journal could not be read, so no clear of it is known.
        """
        held = []
        # Each standing halt's id, as `ithildin halt clear` takes it, so the alarm can name it.
        ids: list[str] = []
        # A retired strategy's halt, which that command refuses.
        retired: list[str] = []
        strays: list[str] = []
        test: ReleaseTest | None = None
        unknown = False
        for strategy in sorted(s.name for s in self._table.strategies):
            prefix = strategy_halts_prefix(self._account, strategy)
            try:
                keys = self._patient().list(prefix, None)
            except StoreError as error:
                held.append(f"{strategy} (whose halts could not be read: {_said(error)})")
                continue
            if not keys:
                continue
            if test is None:
                clears = clears_of(Journal(self._journal_reads(), self._account))
                test = ReleaseTest(self._storage.find_blob, self._account, clears)
                unknown = clears is None
            found = test.standing(keys, prefix)
            if found is None:
                continue
            named = f"{strategy}/{found[0].removesuffix('.json')}"
            if is_retired_firing(named) and found[1] is None:
                retired.append(named)
            elif is_halt_firing(named):
                ids.append(named)
            else:
                # A blob whose name is no firing's id no clear can name, so it is named apart.
                strays.append(f"{prefix}{found[0]}")
            if unknown:
                held.append(f"{strategy} (whose journal could not be read, so no clear is known)")
            elif found[1] is not None:
                held.append(f"{strategy} (whose clear released nothing: {found[1]})")
            else:
                held.append(strategy)
        if held:
            words = (
                f"{self._deployment}: on {today.isoformat()} {', '.join(held)} is still held "
                f"by a halt no clear has released, so it sends no new order"
            )
            if ids or not retired:
                words += (
                    f". {who(self._mode)}, with `ithildin halt clear --account {self._account} "
                    "<id> --reason <why>` for each halt"
                )
            if ids:
                words += f", the first standing of each strategy being {', '.join(ids)}"
            if retired:
                words += (
                    f". {', '.join(retired)} says its strategy is retired, which `ithildin halt "
                    f"clear` refuses: {RETIRED_STANDS}"
                )
            if strays:
                words += (
                    f". {', '.join(strays)} holds as well, a blob no clear can name. The owner "
                    "reads it, and since the bucket refuses every delete in a halts folder, "
                    "removing it waits on #11"
                )
            self._raise(HALT_STANDS, words)
        return held

    # Starting

    def _read_starts(self, run: str) -> tuple[Starts, int]:
        """What today's start records say, and the count this start's record will take.

        Each other boot's records are read whole, for the instance each names and
        whether one counted an unplanned replacement. A record that cannot be read
        fails the whole read, which holds.
        """
        prefix = starts_prefix(self._deployment, run)
        counts: dict[str, int] = {}
        unplanned: set[str] = set()
        instances: set[str] = set()
        for key in self._patient().list(prefix, None):
            boot, _, name = key.removeprefix(prefix).partition("/")
            counts[boot] = max(counts.get(boot, 0), int(name.removesuffix(".json")))
            if boot == self._boot:
                continue
            record = read_start(self._storage.read_blob(key))
            if (record.deployment, record.run, record.boot) != (self._deployment, run, boot):
                raise CodecError(f"{key} holds the start of {record.run} on boot {record.boot}")
            if record.launch == LAUNCH_UNPLANNED:
                unplanned.add(boot)
            if record.instance is not None:
                instances.add(record.instance)
        plan_stored = self._storage.exists(plan_key(self._deployment, run))
        others = tuple(sorted(b for b in counts if b != self._boot))
        starts = Starts(
            plan_stored,
            others,
            self._boot in counts,
            self._released_here(run),
            boot=self._boot,
            launch=self._launch,
            unplanned=tuple(sorted(unplanned)),
            instances=tuple(sorted(instances)),
        )
        return starts, counts.get(self._boot, 0) + 1

    def _plan_may_stand(self, run: str) -> bool:
        """Whether today's plan is stored, reading a store that does not answer as yes."""
        try:
            return self._storage.exists(plan_key(self._deployment, run))
        except Exception:
            return True

    def _released_here(self, run: str) -> bool:
        """Whether this machine's local release file already released its workers into `run`."""
        if self._release_file is None:
            return False
        named = read_release_file(self._release_file)
        return named is not None and named[1:] == (run, self._boot)

    def _record_start(self, run: str, count: int, starts: Starts) -> bool:
        """Record this start on its boot, which a later start reads, and say whether it landed.

        The record names this VM's instance and, where the machine changed,
        whether an instance refresh launched it, so a later start counts the
        session's unplanned replacements.
        """
        this_boot = starts.this_boot
        change = replaced(starts)
        launch = None if change is None else LAUNCH_REFRESH if change.planned else LAUNCH_UNPLANNED
        record = SupervisorStart(
            format=SUPERVISOR_START_FORMAT,
            deployment=self._deployment,
            run=run,
            boot=self._boot,
            count=count,
            release=self._release,
            started_at=self._timer.now(),
            instance=self._launch.instance if self._launch is not None else None,
            launch=launch,
        )
        try:
            self._storage.keep(
                supervisor_start_key(self._deployment, run, self._boot, count), encode(record)
            )
        except Exception as error:
            self._raise(
                START_UNWRITTEN,
                f"{self._deployment}: the start record of {run} could not be written: "
                f"{_said(error)}"
                + (". This boot's first record stands, so it watches on" if this_boot else ""),
            )
            return False
        return True

    def _store_plan(self, first: date, last: date) -> Plan:
        built = build_plan(
            deployment=self._deployment,
            mode=self._mode,
            release=self._release,
            schedules=self._schedules,
            first=first,
            last=last,
            table=self._sessions,
            bundle=self._bundle,
        )
        plan, key = built.plan, plan_key(self._deployment, built.plan.run)
        if not plan.decisions and not plan.pings:
            raise Halt(f"the plan of {plan.run} holds no decision and no ping-only entry")
        if self._storage.claim(key, encode(plan)):
            return plan
        try:
            stored = read_plan(self._storage.read_blob(key))
        except CodecError as error:
            raise Halt(f"{key} holds no plan the codec reads: {error}") from None
        if stored.mode is not self._mode:
            raise Halt(
                f"the stored plan of {plan.run} is for {stored.mode.value}, and this environment "
                f"runs {self._mode.value}"
            )
        raise Halt(
            f"another plan of {plan.run} is stored, on release "
            f"{release_said(what_ran(stored.release, stored.bundle))}, so this start, on "
            f"{release_said(what_ran(plan.release, plan.bundle))}, writes none"
        )

    def _write_release_file(self, release: str, run: str) -> None:
        """Name the plan's release, its run and this boot in the local release file, whole.

        Its first line is the release the host's path unit reads. The run and the
        boot follow, so a file left from another run or from before a reboot
        releases no worker.
        """
        if self._release_file is None:
            return
        self._release_file.parent.mkdir(parents=True, exist_ok=True)
        partial = self._release_file.with_name(self._release_file.name + ".partial")
        partial.unlink(missing_ok=True)
        # Created afresh and never through a link someone planted at its name.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        descriptor = os.open(partial, flags, 0o644)
        with os.fdopen(descriptor, "w") as file:
            file.write(f"{release}\n{run}\n{self._boot}\n")
        os.replace(partial, self._release_file)

    # Watching

    def _watch(self, plan: Plan, *, held: bool = False) -> Outcome:
        """Watch the run to its stop, or to the reason it ends. `held` says this start's alarms
        named a strategy held, by its own hold, by a halt no clear has released or by a read that
        failed, so the stall alarm says it stays held while a halt no clear has released is there,
        rather than promise a restart can keep the next session from holding it."""
        stages = [stage.name for stage in self._table.stages]
        decisions = [d.at for d in plan.decisions]
        end = _end(plan, self._sessions)
        close = _close(plan, self._sessions)
        # The time past which a match run lets the stop be stored, or `None` for a plan with no
        # decision. A request still in flight then is left for a later run, as `match` says.
        last = None if close is None else close + IN_FLIGHT_AFTER_CLOSE
        first_open = dict.fromkeys(stages, 0)
        marks = Marks(self._storage, self._store, self._account, self._deployment, plan.run)
        unrecorded = list(plan.pings)
        reads = self._journal_reads()
        journal = Journal(reads, self._account)
        # Until when an earlier session's unsettled order waits for execution's start, or `None`.
        settles_until: datetime | None = None
        if self._trading:
            settles_until = self._settles_until(plan.run)
            try:
                owed = self._owed_run_halt(plan.run)
            except Exception as error:
                # A halt still owed cannot be ruled out, so the run halts, as it does on a
                # journal it cannot read.
                owed = (
                    "the halts that may stand in for the run's halt cannot be read, so a halt "
                    f"still owed cannot be ruled out: {_said(error)}"
                )
            if owed is not None:
                return self._halt_run(plan, stages, decisions, [owed])
        while True:
            now = self._timer.now()
            if self._trading:
                reads.renew()
                late = self._late(journal, plan, settles_until)
                if late:
                    return self._halt_run(plan, stages, decisions, late)
                # After the check of orders in doubt, so a slow or failing beat delays no halt.
                self._beat(self._timer.now())
                self._report_ready()
                self._check(record=last is not None and now >= last and not self._matched(last))
            missing = self._missing(plan.run, stages, decisions, first_open)
            stored = [(s, at) for s in stages for at in decisions[: first_open[s]]]
            # A backtest runs no hold after an unclean stop, so its stop waits for no mark.
            owed = marks.owed(stored) if self._trading else []
            unrecorded = self._unrecorded(plan.run, unrecorded)
            ready = (
                not missing
                and not owed
                and not unrecorded
                and (
                    not self._trading
                    or (
                        now >= end + STOP_AFTER_CLOSE and self._matched(last) and not self._unjudged
                    )
                )
            )
            if ready and self._trading:
                # A waiting instance's halt may land after its decision's send result, so it is
                # read only once nothing else keeps the stop out, as `marks` says.
                owed = marks.waits(stored)
                ready = not owed
            if ready:
                ended = self._stop(plan, stages, decisions)
                if self._trading and ended.code == EXIT_STOPPED:
                    self._write_checkpoints(journal)
                return ended
            # Each counts from its own time: a missing result from the close, and a ping-only
            # entry monitoring has not recorded from that entry.
            stalled = close is not None and now >= close + STALL_AFTER_CLOSE
            results = missing if stalled else []
            blobs = owed if stalled else []
            pings = [at for at in unrecorded if now >= at + STALL_AFTER_CLOSE]
            unmatched = (
                close is not None and now >= close + STALL_AFTER_CLOSE and not self._matched(last)
            )
            unjudged = stalled and self._unjudged
            if self._trading and (results or pings or unmatched or blobs or unjudged):
                # A waiting instance's halt is read above only once nothing else keeps the stop
                # out, so the tick that stalls reads it here, and its alarm names its blobs.
                # `waits` gives what `owed` gave, less any blob that landed since, and where that
                # leaves nothing, `owed`'s list stands, so the reason is never empty.
                blobs = marks.waits(stored) or blobs
                parts = []
                if results:
                    stages = "; ".join(f"{stage} at {at:%Y-%m-%dT%H:%M}Z" for stage, at in results)
                    parts.append(f"{plan.run} has no result for {stages} an hour after the close")
                if blobs:
                    parts.append(
                        f"{plan.run}'s stop still waits an hour after the close for what its "
                        f"stored halts name: {'; '.join(blobs)}"
                    )
                if unmatched:
                    parts.append(
                        f"the outcome match of {plan.run} has not run since thirty minutes after "
                        "the close, an hour after it"
                    )
                if unjudged and not unmatched:
                    parts.append(
                        f"the retiring check has not judged {plan.run}'s session an hour after "
                        "the close"
                    )
                parts += [
                    f"monitoring has not recorded {plan.run}'s ping-only entry at "
                    f"{at:%Y-%m-%dT%H:%M}Z an hour after it"
                    for at in pings
                ]
                said = "; and ".join(parts)
                if held:
                    after = (
                        "Each strategy this start's alarms name as held stays held while a halt "
                        "no clear has released is there. Once every missing result and record "
                        "lands, and every blob a stored halt names is stored, a person who "
                        "starts the supervisor's unit again on this boot before midnight in New "
                        "York on the run's day still stores the stop, or the run's halt where "
                        "one is owed, and otherwise the next session's start holds every "
                        "strategy"
                    )
                else:
                    after = (
                        "The next session's start holds every strategy, unless every missing "
                        "result and record lands, every blob a stored halt names is stored, and "
                        "a person starts the supervisor's unit again on this boot before "
                        "midnight in New York on the run's day, which stores the stop, or the "
                        "run's halt where one is owed"
                    )
                self._raise(
                    STALL,
                    f"{self._deployment}: {said}, so the supervisor ends with no stop. {after}",
                )
                return Outcome(EXIT_STALLED, f"{plan.run} stalled: {said}")
            if self._wait(self._tick):
                self._raise(
                    STOP_ASKED,
                    f"{self._deployment}: the supervisor was asked to stop before {plan.run}'s "
                    "stop was stored, so nothing watches the rest of the session until it "
                    "starts "
                    "again. If its unit shows stopped, start the supervisor's unit again",
                )
                return Outcome(EXIT_ASKED, f"asked to stop before {plan.run} stopped")

    def _check(self, *, record: bool = False) -> None:
        """Run the outcome match and the retiring check, and alarm once as a fault in them starts.

        A run that cannot finish leaves its position where it was, and the next
        tick tries again. While none finishes since `IN_FLIGHT_AFTER_CLOSE` past the
        close, the stop waits, and the stall alarms an hour after the close.
        """
        if self._match is None:
            return
        try:
            self._matched_at = self._match.run(record=record)
        except Exception as error:
            fault = type(error).__name__
            if fault != self._match_fault:
                self._raise(
                    MATCH_STOPPED,
                    f"{self._deployment}: the outcome match and the retiring check could not "
                    f"run: {_said(error)}. The supervisor tries again on each tick. While they "
                    "cannot, a request lost without a record halts nothing, a losing strategy is "
                    f"not retired, execution refuses new orders once their record is "
                    f"{MATCH_BOUND // timedelta(minutes=1)} minutes old, the run's stop waits, "
                    "and the stall alarms an hour after the close",
                )
            self._match_fault = fault
        else:
            self._match_fault = None

    def _matched(self, last: datetime | None) -> bool:
        """Whether a match run finished at or past `last`, or there is no decision to wait on."""
        return last is None or (self._matched_at is not None and self._matched_at >= last)

    @property
    def _unjudged(self) -> bool:
        """Whether the retiring check has still to judge today for a strategy with a sample."""
        return self._match is not None and self._match.owes

    def _beat(self, now: datetime) -> None:
        """Store this instance's heartbeat, which monitoring reads to tell that a supervisor runs.

        Every instance writes under the one writer `supervisor`, so the newest key
        is the newest beat of any instance, and the blob names the instance. One
        try and no retry, since a beat the store does not take is the next tick's
        to make. It runs after the tick's check of orders in doubt, and any error
        it meets is dropped, because a beat is only a signal and must never stop a
        halt: monitoring pages when beats stop, whatever stopped them. One line of
        standard error names the error's type each time a fault starts, so a
        stale-heartbeat page on a running supervisor has its cause in the journal.
        """
        beat = encode(
            Heartbeat(
                format=HEARTBEAT_FORMAT,
                writer=f"{_COMPONENT}@{self._boot}",
                at=now,
                restarts=self._read_switches(),
            )
        )
        try:
            self._store.create(
                heartbeat_key(self._deployment, _COMPONENT, now), beat, sha256_of(beat)
            )
        except Exception as error:
            fault = type(error).__name__
            if fault != self._beat_fault:
                print(
                    f"ithildin-supervisor: the heartbeat was not written: {fault}", file=sys.stderr
                )
            self._beat_fault = fault
        else:
            self._beat_fault = None

    def _read_switches(self) -> tuple[SwitchPosition, ...] | None:
        """Every restart switch's position for this beat, read at most each `switches_every`.

        The first read of this process alarms for each switch that is not on, which at
        the morning's start is the session's start. A later read alarms for each switch
        whose position changed since the last read that succeeded. A read that fails
        alarms once as its fault starts, and its beats carry no positions until a read
        succeeds. Any error is caught, so a beat still goes out and no halt waits on it.
        """
        if self._switches is None:
            return None
        moment = self._timer.monotonic()
        if self._switches_last is not None and moment - self._switches_last < self._switches_every:
            return self._positions
        self._switches_last = moment
        try:
            read = {str(c): str(p) for c, p in self._switches().items()}
        except Exception as error:
            # A read's error names its code, so a refusal after a lost connection alarms again.
            fault = f"{type(error).__name__}: {error}"
            if fault != self._switch_fault:
                self._raise(
                    RESTART_SWITCH,
                    f"{self._deployment}: the restart switches could not be read: "
                    f"{_said(error)}. The supervisor reads them again each minute, and its "
                    "heartbeat carries no position until a read succeeds. The host reads each "
                    "container's own switch at its start, so a capped container takes no "
                    "restart and execution comes up halted only where that read fails too",
                    scope="read",
                )
            self._switch_fault = fault
            self._positions = None
            return None
        self._switch_fault = None
        for component, position in read.items():
            before = None if self._seen is None else self._seen.get(component)
            if self._seen is None and position != "on":
                said = f"is {_POSITIONS.get(position, position)} at this supervisor's start"
                scope = component
            elif self._seen is not None and before != position:
                said = (
                    f"was turned from {_POSITIONS.get(before or '', before)} to "
                    f"{_POSITIONS.get(position, position)}"
                )
                # Each flip pages under a cause of its own, since a pager holds a repeat of
                # one cause for a while and a flip back within it would otherwise not page.
                scope = f"{component}:{self._timer.now():%Y%m%dT%H%M%SZ}"
            else:
                continue
            self._raise(
                RESTART_SWITCH,
                f"{self._deployment}: the restart switch of {component} {said}. "
                f"{_SWITCH_DOES.get(position, '')}",
                scope=scope,
            )
        self._seen = read
        self._positions = tuple(SwitchPosition(c, p) for c, p in read.items())
        return self._positions

    def _report_ready(self) -> None:
        """Report to the session-ready check, at most every `ready_every` seconds.

        One try and no retry, and any error is dropped, as a beat's is, because the
        check pages when the reports stop, whatever stopped them. One line of
        standard error names the error's type each time a fault starts.
        """
        if self._ready is None:
            return
        moment = self._timer.monotonic()
        if self._ready_last is not None and moment - self._ready_last < self._ready_every:
            return
        self._ready_last = moment
        try:
            self._ready()
        except Exception as error:
            fault = type(error).__name__
            if fault != self._ready_fault:
                print(
                    f"ithildin-supervisor: the session-ready report was not sent: {fault}",
                    file=sys.stderr,
                )
            self._ready_fault = fault
        else:
            self._ready_fault = None

    def _unrecorded(self, run: str, pings: list[datetime]) -> list[datetime]:
        """Each ping-only entry monitoring has not recorded yet, reading only those not found."""
        left = []
        for at in pings:
            try:
                if self._storage.exists(ping_entry_key(self._deployment, run, at)):
                    continue
            except Halt:
                # A store that does not answer says nothing yet, and the next tick reads again.
                pass
            left.append(at)
        return left

    def _missing(
        self, run: str, stages: list[str], decisions: list[datetime], first_open: dict[str, int]
    ) -> list[tuple[str, datetime]]:
        """Each stage and decision with no result yet, reading only past what is known stored."""
        missing = []
        for stage in stages:
            n = first_open[stage]
            try:
                while n < len(decisions) and self._storage.exists(
                    result_key(self._deployment, run, decisions[n], stage)
                ):
                    n += 1
            except Halt:
                # A store that does not answer says nothing yet, and the next tick reads again.
                pass
            first_open[stage] = n
            missing += [(stage, at) for at in decisions[n:]]
        return missing

    def _patient(self, folder: str | None = None) -> Patient:
        """The store for reads outside `storage` that one refusal must not decide.

        One that fails halts the run, holds the strategies, ends this process for
        the session or pages that a strategy is held. Each call is one look, with
        a deadline of its own.
        """
        return self._storage.patient(folder, say)

    def _journal_reads(self) -> Patient:
        """The store the watch's `Journal` reads with, which retries its lists and entries alone.

        A confirmation, a release or the caps that cannot be read leaves its entry
        held, and a checkpoint that cannot be read gives way to its entries, so
        waiting on one of those would only delay the check of orders in doubt.
        """
        return self._patient(journal_prefix(self._account))

    def _late(self, journal: Journal, plan: Plan, settles_until: datetime | None) -> list[str]:
        """Each order in doubt or unsettled cancel past its deadline, or why none is ruled out.

        The clock is read after the view, so an answer journaled while the view was
        read is missing from it. So where the first look finds one late, one more look
        settles it. A look that cannot read the journal gets no second, and a second
        that cannot leaves what the first one found, so the halt names its orders.
        """
        late: list[str] = []
        try:
            late = self._overdue(journal, plan, settles_until)
            return self._overdue(journal, plan, settles_until) if late else []
        except Exception as error:
            # Whatever fails, no order in doubt can be ruled out, so the run halts.
            return late or [
                "the journal or an order's deadline cannot be read, so no order in doubt can be "
                f"ruled out: {_said(error)}"
            ]

    def _overdue(self, journal: Journal, plan: Plan, settles_until: datetime | None) -> list[str]:
        """What one look at the journal finds past its deadline.

        An order planned before the run's day, which an earlier session left, is
        left out while `now` is at or before `settles_until`, the time
        execution's start has to look it up, and judged by its deadline after.
        """
        view = journal.view()
        # After the view, whose reads may have been tried again for a while, so a deadline
        # that passed meanwhile counts on this tick.
        now = self._timer.now()
        # Read inside the check, so a day the session table cannot place halts as a journal
        # that cannot be read does.
        waiting = settles_until is not None and now <= settles_until
        starts = day_start(date.fromisoformat(plan.run), self._sessions) if waiting else None

        def earlier(at: datetime) -> bool:
            return starts is not None and at < starts

        doubtful = [
            (order, at)
            for order in view.live.values()
            if order.state in DOUBTFUL or order.state is OrderState.CANCEL_SENT
            if not earlier(at := view.planned_at(order.decision))
        ]
        partners = {
            order.intent.client_order_id: _partners(view, order)
            for order, _ in doubtful
            if order.state is OrderState.CANCEL_SENT
        }
        site = partial(site_step, self._mode)
        closing = {name for name, order in view.live.items() if order.decision in view.closes}
        late = past_deadline(doubtful, now, self._sessions, partners, self._switched, site, closing)
        rows = [row for row in view.pending_rows if not earlier(row.decision_at)]
        return late + rows_past_deadline(rows, now, self._sessions, self._switched, site)

    def _settles_until(self, run: str) -> datetime | None:
        """When an earlier session's unsettled order stops waiting for execution's start.

        It is `START_SETTLE_LIMIT` past the earliest start record of `run`, of
        any boot, so a restart of the supervisor cannot move it. Where the
        records cannot be read, or none is stored, it is `None`, and such an
        order halts at its deadline, which has passed, as before the start
        settled anything.
        """
        prefix = starts_prefix(self._deployment, run)
        try:
            starts = [
                read_start(self._storage.read_blob(key))
                for key in self._patient().list(prefix, None)
            ]
        except Exception as error:
            # The halt that follows names the order, and this line says why it did not wait.
            print(
                f"ithildin-supervisor: the run's start records could not be read, so an earlier "
                f"session's unsettled order, if any, halts at once: {_said(error)}",
                file=sys.stderr,
            )
            return None
        times = [s.started_at for s in starts if (s.deployment, s.run) == (self._deployment, run)]
        return min(times) + START_SETTLE_LIMIT if times else None

    def _switched(self) -> str | None:
        """`"pulled"`, the reason the account's kill switch could not be read, or `None`.

        Any answer but no such blob reads as pulled, by `core.read_kill_switch`.
        """
        try:
            found = read_kill_switch(self._store, self._account)
        except SwitchUnreadable as unread:
            # The error's type alone, since a store's own words reach no page.
            return f"kill switch unreadable: {type(unread.error).__name__}"
        return None if found is None else "pulled"

    def _halt_run(
        self, plan: Plan, stages: list[str], decisions: list[datetime], late: list[str]
    ) -> Outcome:
        """Halt the whole run: its halt first, then a halt as every result still missing."""
        reason = "; ".join(late)
        cancels = [one for one in late if one.startswith("the cancel ")]
        doubts = [one for one in late if one not in cancels]
        # Alarmed first, so the orders are named even where the halt cannot be stored. A cancel
        # past its deadline has a row of its own, and its step leads its page.
        if cancels:
            # A cancel by the broker's id settles once a lookup of its id finds the order ended.
            # Past its deadline the supervisor halts each run before its sync, so only a pulled
            # kill switch's pass makes that lookup then, and execution's start in the next trading
            # session.
            rows = [one for one in cancels if one.startswith("the cancel by its id ")]
            by_id = (
                " A cancel by the broker's id settles once the broker no longer lists its order "
                "and a lookup of its id finds the order ended, which a pulled kill switch's pass "
                "makes on its own while the switch is pulled, so where it was released, pulling it "
                "again looks it up. While the switch cannot be read, no pass looks it up until it "
                "can. Execution's start looks it up as it does any cancel, whether or not the "
                "broker lists it."
                if rows
                else ""
            )
            self._raise(
                CANCEL_UNSETTLED,
                f"{'; '.join(cancels)}. {self._deployment}: the supervisor halts {plan.run}, and "
                "the run ends with no stop. Once the halt is stored, the next session's start "
                f"holds every strategy.{by_id} Clearing this alarm settles nothing. Execution's "
                "start in the next trading session looks each cancel up, and where that settles "
                "it, `ithildin halt clear` resumes each strategy with no step at the broker. "
                "Where a later session halts on the cancel too, the owner rules on the account",
            )
        if doubts:
            self._raise(
                RUN_HALTED,
                f"{self._deployment}: the supervisor halts {plan.run}, and the run ends with no "
                f"stop: {'; '.join(doubts)}. Settle at the broker each order this names that its "
                "site shows, and confirm the account's positions there. Once the halt is stored, "
                "the next session's start holds every strategy, unless `ithildin run unhalt` lifts "
                "it and the run then stops. Execution's start in the next "
                "trading session looks each order up, and gives up one the broker never showed. "
                "Where that settles it, `ithildin halt clear` resumes each strategy, for an order "
                "given up only after the step the page of an order given up as lost names. Where "
                "the cause was false and no order is in doubt, `ithildin run unhalt` resumes "
                "today's run. "
                f"{who(self._mode)}",
            )
        record = RunHalt(
            format=RUN_RECORD_FORMAT,
            deployment=self._deployment,
            run=plan.run,
            reason=reason,
            halted_at=self._timer.now(),
        )
        key = run_halt_key(self._deployment, plan.run)
        try:
            self._storage.keep(key, encode(record))
        except Exception as error:
            stored = self._halt_in_place(plan, key, record, error)
            if stored is not None:
                return stored
        halt = Halt(f"{HALTED_RESULT}{reason}")
        for at in decisions:
            for stage in stages:
                key = result_key(self._deployment, plan.run, at, stage)
                if self._storage.exists(key):
                    continue
                self._storage.put_result(key, self._halt_result(plan, stage, at, halt))
        return Outcome(EXIT_HALTED, f"halted {plan.run}: {reason}")

    def _halt_in_place(
        self, plan: Plan, key: str, record: RunHalt, error: Exception
    ) -> Outcome | None:
        """Hold the run where its halt cannot be stored, and `None` once the halt itself lands.

        A halt of each strategy, at keys of its own, stops every new order, since
        execution's controls read those too, and a later start stores the run's halt
        from one of them. Where none can be stored either, the supervisor stays up and
        tries again on each tick, because a restart would know nothing of the halt,
        until it is asked to stop, when it makes one more try and ends with 3. Its
        alarm that a halt holds a strategy can predate a person's clear of it, so the
        strategy's halts folder decides.
        """
        strategies = sorted(s.name for s in self._table.strategies)
        # One time for every try, so a halt whose create landed unanswered is not written twice.
        at = self._timer.now()
        alarmed = False
        asked = False
        # One journal for every try, whose view reads only the entries since the last.
        journal = Journal(self._store, self._account)
        known: Mapping[str, tuple[str | None, ...]] | None = None
        while True:
            # Read on each try, so a clear journaled between two tries is seen. A read that
            # fails keeps the last one that did, since the journal only grows, so a key an
            # earlier try found released is never taken for this halt.
            fresh = clears_of(journal)
            known = fresh if fresh is not None else known
            held = write_halts(
                self._storage,
                self._account,
                strategies,
                plan.run,
                f"{OWED}{record.reason}",
                at,
                at,
                cause=RUN_HALT_CAUSE,
                journal_clears=known,
                quiet=True,
            )
            if held:
                unheld = [s for s in strategies if s not in held]
                said = f"a halt holds {', '.join(held)}"
                if unheld:
                    said += (
                        f", and no halt of {', '.join(unheld)} could be stored, so it is not held"
                    )
                # One wording whether or not a stop was asked, since a stop can arrive while a
                # write is still being tried, before the supervisor can see it.
                after = (
                    "The host restarts the supervisor after this exit, unless a `systemctl stop` "
                    "or a shutdown ended it. A start in this session finds the halt in its place "
                    "and stores the run's halt. So if `systemctl status` shows the supervisor's "
                    "unit is not running, or a restart ended with 5 or 6, start it by hand in "
                    "this session once the store answers. A start in a later session holds every "
                    "strategy instead"
                )
                self._raise(
                    RUN_HALT_IN_PLACE,
                    f"{self._deployment}: the run's halt of {plan.run} could not be stored: "
                    f"{_said(error)}. In its place {said}. Pull the account's kill switch now "
                    f"with {pull_step(self._account, RUN_HALT_ENTRY)}, keep that entry pulled "
                    "until each position is confirmed at the broker, then clear it with "
                    f"{clear_step(self._account, RUN_HALT_ENTRY)}. {after}",
                )
                return Outcome(EXIT_FAILED, f"the run's halt of {plan.run} could not be stored")
            if asked:
                # Exit 3, which the host never restarts, since a restart in this session would
                # judge the run afresh and could store its stop.
                self._raise(
                    STOP_ASKED_BEFORE_HALT,
                    f"{self._deployment}: the supervisor was asked to stop before the run's "
                    f"halt of {plan.run}, or any halt in its place, was stored, so nothing "
                    "records the halt. It ends with a code the host does not restart. Leave "
                    "the supervisor's unit stopped for the rest of the session: with no stop "
                    "stored, the next session's start holds every strategy. A start in this "
                    "session judges the run afresh, and stores the run's stop unless an order "
                    "is still late. Keep the kill switch's entry "
                    f"{RUN_HALT_ENTRY} pulled until each position is confirmed at the broker, "
                    f"then clear it with {clear_step(self._account, RUN_HALT_ENTRY)}",
                )
                return Outcome(EXIT_HALTED, f"asked to stop before {plan.run}'s halt was stored")
            if not alarmed:
                self._raise(
                    RUN_HALT_UNSTORED,
                    f"{self._deployment}: the run's halt of {plan.run} could not be stored: "
                    f"{_said(error)}, and no halt holds any strategy in its place. Pull the "
                    f"account's kill switch now with {pull_step(self._account, RUN_HALT_ENTRY)}. "
                    "The supervisor tries the halt again on each "
                    "tick until one lands, and the store alarms on each try it fails",
                )
                alarmed = True
            asked = self._wait(self._tick)
            # Tried once more after a stop is asked, the run's halt here and the halts in its
            # place at the top of the loop, since the store may answer by then.
            try:
                self._storage.keep(key, encode(record))
            except Exception as again:
                error = again
            else:
                self._raise(
                    RUN_HALT_STORED,
                    f"{self._deployment}: the run's halt of {plan.run} is stored now, so the "
                    "next session's start holds every strategy. Keep the kill switch's entry "
                    f"{RUN_HALT_ENTRY} pulled until each position is confirmed at the broker, "
                    f"then clear it with {clear_step(self._account, RUN_HALT_ENTRY)}",
                )
                return None

    def _halt_result(self, plan: Plan, stage: str, at: datetime, halt: Halt) -> DecisionResult:
        row = self._table.stage(stage)
        header = BlobHeader(
            format=1,
            deployment=self._deployment,
            run=plan.run,
            stage=stage,
            kind=str(row.kind),
            decision_at=at,
            inputs={},
            release=plan.release,
            config_hashes=self._table.hashes_for(stage),
        )
        return DecisionResult(header=header, outputs=(), halt=self._storage.halt_record(halt))

    def _owed_run_halt(self, run: str) -> str | None:
        """The reason of a strategy's halt that stands in for `run`'s halt, which is still owed.

        `_halt_run` writes one where the run's own halt could not be stored, so a
        later start stores the run's halt from it rather than a stop.
        """
        mark = f"{HOLD_COMPONENT}-{RUN_HALT_CAUSE}-"
        for strategy in sorted(s.name for s in self._table.strategies):
            prefix = strategy_halts_prefix(self._account, strategy)
            for key in sorted(self._patient().list(prefix, None)):
                if not key.removeprefix(prefix).startswith(mark):
                    continue
                blob = self._storage.find_blob(key)
                if blob is None:
                    continue
                try:
                    halt = decode(blob, StrategyHalt)
                except Exception as error:
                    raise Halt(f"the halt at {key} cannot be read: {_said(error)}") from error
                if halt.run == run:
                    return halt.reason.removeprefix(OWED)
        return None

    def _stop(self, plan: Plan, stages: list[str], decisions: list[datetime]) -> Outcome:
        if self._trading:
            try:
                halted = self._storage.find_blob(run_halt_key(self._deployment, plan.run))
                owed = None if halted is not None else self._owed_run_halt(plan.run)
            except Exception as error:
                halt = error if isinstance(error, Halt) else Halt(_said(error))
                # No stop is stored, and the host restarts the supervisor to read them again.
                self._raise(
                    RUN_HALT_UNREAD,
                    f"{self._deployment}: the run's halt of {plan.run}, or a halt of a "
                    "strategy standing in for it, could not be read, so no stop is stored "
                    "yet: "
                    f"{halt.reason}. The host restarts the supervisor",
                )
                return Outcome(
                    EXIT_FAILED, f"the run's halt could not be read, so no stop: {halt.reason}"
                )
            if halted is not None:
                return Outcome(EXIT_HALTED, f"{plan.run} is halted, so it stores no stop")
            if owed is not None:
                return self._halt_run(plan, stages, decisions, [owed])
        record = RunStop(
            format=RUN_RECORD_FORMAT,
            deployment=self._deployment,
            run=plan.run,
            release=plan.release,
            stopped_at=self._timer.now(),
        )
        self._storage.keep(run_stop_key(self._deployment, plan.run), encode(record))
        return Outcome(EXIT_STOPPED, f"{plan.run} stopped cleanly")

    def _write_checkpoints(self, journal: Journal) -> None:
        """Store the checkpoints the journal's entries fill, once the run's stop is stored.

        Any error is dropped, because the stop stands and no worker waits for this.
        The next stop makes up what this one missed, and the daily report pages
        once too many entries sit in no good checkpoint.
        """
        try:
            made = journal.write_checkpoints()
        except Exception as error:
            print(
                f"ithildin-supervisor: the journal's checkpoints were not all written: "
                f"{_said(error)}",
                file=sys.stderr,
            )
            return
        if made:
            self._say(f"stored the journal's checkpoints at entries {', '.join(map(str, made))}")


def _close(plan: Plan, sessions: SessionTable) -> datetime | None:
    """The close of the run's last decision's session, or `None` for a plan with no decision."""
    if not plan.decisions:
        return None
    return sessions.session(sessions.opened_by(plan.decisions[-1].at).day).close


def _end(plan: Plan, sessions: SessionTable) -> datetime:
    """The run's end: the later of its last decision's close and its last ping-only entry."""
    ends = list(plan.pings[-1:])
    close = _close(plan, sessions)
    if close is not None:
        ends.append(close)
    return max(ends)


# How a switch's position reads in an alarm, and what it does from then on.
_POSITIONS = {
    "on": "on",
    "off": "off",
    "absent": "absent from the store",
    "unread": "neither on nor off",
}
_SWITCH_DOES = {
    "on": (
        "Turning it on restarts nothing: a unit that stayed down while it was off waits for "
        "the next session's start or the owner's restart by hand on the VM"
    ),
    "off": (
        "A crash of it now takes no restart, apart from execution's, which restarts halted. "
        "The next session's start still starts it"
    ),
    "absent": (
        "A crash of it takes no restart, apart from execution's, which comes up halted at "
        "any start. `ithildin restart on` refuses a switch that is absent, so ask the owner to "
        "apply the environment's bootstrap, which writes it on, before the next session's start"
    ),
    "unread": (
        "A crash of it takes no restart, apart from execution's, which comes up halted at "
        "any start. Write the switch back on or off before the next session's start"
    ),
}


def _said(error: BaseException) -> str:
    return error.reason if isinstance(error, Halt) else f"{type(error).__name__}: {error}"


def _partners(view: View, order: OrderRecord) -> list[str]:
    """Each other leg of `order`'s strategy in its decision, as the unsettled cancel names it.

    A contract-suite run's orders are no strategy's legs, so one has none. Nor
    has an order of a close, each of whose legs stands alone.
    """
    legs = []
    if order.decision in view.suites or order.decision in view.closes:
        return legs
    for intent in view.planned(order.decision):
        name = intent.client_order_id
        if intent.strategy != order.intent.strategy or name == order.intent.client_order_id:
            continue
        found = view.orders.get(name)
        shown = found.broker_order_id if found is not None and found.broker_order_id else name
        legs.append(leg_name(intent, shown))
    return legs
