"""The hold after an unclean stop: every strategy stays off until a person clears it.

#33's `## The running match and the strategy halts, for #11` item 3 sets the
rule. After a stop that left no clean-shutdown record, startup keeps every
strategy switched off and pages the owner to confirm, or on shadow and paper
the operator, and journals the stop as a pause. The page sends the reader to
the broker's site for each position and order, and names none of them, because
a page leaves the platform for a third-party channel. The run's stop,
`core.RunStop`, is the clean-shutdown record. A run the host's timer ended
stored none.

1. **Which runs it checks.** Every earlier run with a plan, walking back one
   day at a time from the day before today, so a weekday market holiday's
   run is checked as a session's is, until a run with a stop, a run whose end a
   pause covers, or the session of the account's opening entry.
   Today's run is checked only where its plan may be stored and its start
   records could not be read. A failed read is missing input, so it holds,
   under a boot name of its own so no pause of one failure covers another.
   An account whose journal has no entry has never traded, so its first run
   holds nothing.
2. **Which strategies it holds.** Every strategy of the deployment's table,
   and every strategy the journal's book holds a position or an order that has
   not ended for.
3. **What it writes, in order.** First the halts of every stop it found: for
   each held strategy a `StrategyHalt` at `strategy_halt_key(account,
   strategy, "supervisor", "unclean_stop", at, n)`, created once, where `at` is
   the run's last journaled decision, or the plan's first entry where the
   journal names none, a decision or, on a holiday's plan, a ping-only entry,
   and `n` counts the run's pauses from 1, so each pause's halts have keys of
   their own. A key already holding another write's halt is reused only where
   the release test proves that firing unreleased, and otherwise `n` moves on
   until a key is free or holds such a firing. Then for each stop, the oldest first, one
   `pause` journal entry and its alarm. A crash anywhere leaves halts a rerun
   finds, as #33 asks of every strategy halt, and a pause of a newer run never
   lands before the older run's.
4. **Safe to repeat.** A pause covers only what it names: the boot names of
   the failed reads it judged, or the run's own end. So a halt a person
   cleared stays cleared, while a later failed read or the run's unclean end
   after a pause written in its session holds again. A halt already stored
   with no pause still gets its pause. A pause journaled before 2026-12-15
   may name the boots of machines the hold then judged lost, and reads the
   same way.
5. **A failure holds.** Only a store's answer of "missing" reads as absent.
   Any failure holds every strategy of the table at the open of today's
   session, or at midnight UTC of today where it has none, alarms with what
   failed and raises `HoldFailed`, so the supervisor writes no plan and no
   release file. Workers this machine released before, on a restart in the
   session, run on with no supervisor, and no other worker starts. It journals
   no pause, because the check did not finish, and the next start runs it all
   again. A store that does not answer is a failure only once the tries end, at
   the store's 20 second deadline, for the journal's reads and for the pause's
   write.

A machine that changed mid-session pages under `MACHINE_CHANGED` with its
steps and names no position or order. That is a start whose plan is stored and
whose run's start records name another boot and none of this one, or a stored
plan with no start record of any boot. A restart on the same boot records
itself, so it pages no more. Whether the change holds depends on why the VM
was launched, which the provisioning step reads from the Auto Scaling group's
scaling activities at boot and hands the supervisor in `Launch`.

1. **A deploy holds nothing.** A VM an instance refresh launched, on an
   instance no earlier start record of the run names, counts toward no limit.
   It writes no halt and no pause, so it reads no book, and an empty journal
   pages the same way.
2. **Anything else is an unplanned replacement.** A launch for another cause,
   a reboot of a VM that ran the run on an earlier boot, a launch the step
   could not read or find, and a stored plan with no start record each count
   one. Missing input means stop, so no answer reads as a deploy.
3. **Past `UNPLANNED_LIMIT` in one session, every strategy is held.** The
   start's record names its launch, so a later start counts the boots before
   it. The start that passes the limit holds as an unclean stop does, under
   the run of today with this boot's name, so a restart on the same boot
   holds no second time, and its page says why.

Execution's `Controls.strategy` refuses every new order of a strategy whose
halts folder holds a firing the release test does not release, at three points
on the order path, so the halt is what stops the orders. Nothing on the
platform cancels a held strategy's working orders that add to a position until
#306's sort lands. So the hold's page and the outcome match's page tell a
person to cancel each one at the broker's site before today's cancel cutoff,
`core.cancel_cutoff`, when the closing auction stops taking cancels. A page
sent at or after that cutoff says it passed, and tells the person to confirm
that no working order rests into the next session and cancel any that does,
other than an order of a close after a broker's own trade.
`ithildin halt explain`, run on the owner's laptop, lists the journal's book with each
order's broker id, which the page never names. Clearing the hold is a journaled
`clear`, which `ithildin halt clear` writes once the outcome match has run
since the hold was written and judged past it.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from pathlib import Path

from ithildinruntime.core import (
    LAUNCH_REFRESH,
    RUN_RECORD_FORMAT,
    SUITE,
    Alarm,
    CodecError,
    Halt,
    Kind,
    Mode,
    ReleaseTest,
    RunStop,
    SessionTable,
    Storage,
    StoreError,
    StrategyHalt,
    decode,
    encode,
    firing_of,
    plan_key,
    read_plan,
    run_part,
    run_stop_key,
    sha256_of,
    strategy_halt_key,
)
from ithildinruntime.core.broker_step import BUT_A_CLOSES, site_step
from ithildinruntime.core.switch import pull_step
from ithildinruntime.journal import Journal, NumberTaken, PauseEntry, View

from .alarms import HOLD_UNFINISHED, MACHINE_CHANGED, UNCLEAN_HOLD, raised
from .deadline import cancel_cutoff

__all__ = [
    "CAUSE",
    "COMPARE_STEP",
    "COMPONENT",
    "UNPLANNED_LIMIT",
    "HoldFailed",
    "Launch",
    "Replaced",
    "Starts",
    "Unclean",
    "book_steps",
    "hold_after_unclean_stops",
    "clears_of",
    "launch_step",
    "launch_unread",
    "read_launch",
    "replaced",
    "who",
    "write_halts",
]

COMPONENT = "supervisor"
# The kill switch entry a hold check that could not finish tells a person to pull under.
HOLD_ENTRY = "hold-unfinished"
CAUSE = "unclean_stop"
# The page's step for the book, which the page itself never names and `ithildin halt explain`
# lists on the owner's laptop.
COMPARE_STEP = (
    "Compare each position and working order at the broker's site with what "
    "`ithildin halt explain` lists, and confirm there each order with a cancel sent and each "
    "order in doubt"
)
# How many times a pause is tried again after another writer took its number.
_TRIES = 3
# How many keys past its first a halt tries before it gives up, each holding a released firing.
_FIRINGS = 100
# How many unplanned replacements of the VM one session takes before the supervisor holds every
# strategy. The metric that sets it is how many replacements in one session that no deploy
# explains are acceptable before a person must look. Shadow's group showed none mid-session at
# 2026-12-15, so one is already rare and a second is a fault that keeps recurring. A refresh
# whose cause the provisioning step read never counts, and one whose cause it could not read
# does. The price is that two unrelated faults in one session hold the strategies until a person
# clears them.
UNPLANNED_LIMIT = 1
# An EC2 instance id, as the provisioning step writes it.
_INSTANCE = re.compile(r"i-[0-9a-f]{8,17}")
# What each cause word the provisioning step writes says, other than a refresh.
_CAUSES = {
    "other": "Auto Scaling launched it for a cause other than an instance refresh, such as a "
    "failed health check",
    "unread": "the provisioning step could not read the group's scaling activities at boot",
    "unfound": "the group's scaling activities name no launch of it",
    "missing": "no launch file was handed to the supervisor",
    "unreadable": "its launch file could not be read",
}
# What a person reads first for each cause `launch_unread` names. The settings step's log
# names a failed read's code and the instance and word it wrote to the launch file, which
# sits where no person prints it. A log with no such line ran a host script without it.
_UNREAD_STEP = (
    "Run `sudo journalctl -u ithildin-settings` on the VM for the refusal's code, and check that "
    "the VM's role holds the statement `ReadWhyItsGroupLaunchedIt`"
)
_FILE_STEP = (
    "Run `sudo journalctl -u ithildin-settings` on the VM for the last run of the step that "
    "writes the supervisor's launch file. Its line on that file names the instance and word "
    "it wrote, and no such line means the VM's host script is older than the release"
)


class HoldFailed(Exception):
    """The hold check could not finish, so every strategy it could hold is held, and no plan
    or release file is written."""


@dataclass(frozen=True)
class Unclean:
    """One run that stopped with no clean-shutdown record, and why it counts as unclean."""

    run: str
    reason: str
    since: datetime | None
    at: datetime
    # The boot names of the failed reads of today's start records this stop covers, or none
    # where it is the run's own end.
    boots: tuple[str, ...] = ()
    # This pause's number among the run's, from 1, so each one's halts have keys of their own.
    count: int = 1

    @property
    def ended(self) -> bool:
        return not self.boots


@dataclass(frozen=True)
class Launch:
    """Why Auto Scaling launched this VM, as the provisioning step read it at boot.

    `instance` is the VM's instance id, or `None` where the file named none.
    `cause` is `LAUNCH_REFRESH` where an instance refresh launched it, and
    otherwise a word of `_CAUSES` or one this release does not know.
    """

    instance: str | None
    cause: str


def read_launch(path: Path) -> Launch:
    """The launch the provisioning step wrote at `path`, as two lines: instance id and cause.

    A file that is missing or of another form reads as a launch with no
    instance and a cause that counts as unplanned.
    """
    try:
        lines = path.read_text().split("\n")
    except FileNotFoundError:
        return Launch(None, "missing")
    except (OSError, UnicodeDecodeError):
        return Launch(None, "unreadable")
    if len(lines) != 3 or lines[2] or not _INSTANCE.fullmatch(lines[0]):
        return Launch(None, "unreadable")
    return Launch(lines[0], lines[1])


def launch_unread(launch: Launch | None) -> str | None:
    """Why the provisioning step could not tell why this VM was launched, or `None` where it
    could, a refresh or another cause, or where nothing hands the supervisor a launch."""
    if launch is None or launch.cause in (LAUNCH_REFRESH, "other"):
        return None
    return _CAUSES.get(launch.cause, "its launch file names a cause this release does not know")


def launch_step(launch: Launch) -> str:
    """What a person reads first about a launch `launch_unread` names a cause for."""
    if launch.cause == "unread":
        return _UNREAD_STEP
    if launch.cause == "unfound":
        return (
            f"List the Auto Scaling group's scaling activities with the environment's profile and "
            f"group, and look for the launch of {launch.instance}, as Clear a failed VM rollout "
            "in what-a-person-runs.md says for this environment"
        )
    return _FILE_STEP


@dataclass(frozen=True)
class Starts:
    """What today's start records said before this start wrote its own."""

    plan_stored: bool
    other_boots: tuple[str, ...]
    this_boot: bool
    # Whether this machine's local release file names this run and this boot, so its
    # workers already run.
    released: bool = False
    # A boot name of its own where the start records could not be read, which holds.
    unread: str | None = None
    # This start's boot, and why its VM was launched, or `None` where nothing said.
    boot: str = ""
    launch: Launch | None = None
    # The other boots whose record counted an unplanned replacement, and the instance ids the
    # other boots' records name.
    unplanned: tuple[str, ...] = ()
    instances: tuple[str, ...] = ()


@dataclass(frozen=True)
class Replaced:
    """A machine that changed mid-session: whether a deploy explains it, and the session's count.

    `count` is how many unplanned replacements the session has had, this one
    included where it is one.
    """

    how: str
    planned: bool
    why: str
    count: int

    @property
    def over(self) -> bool:
        """Whether this replacement is unplanned and passes the session's limit."""
        return not self.planned and self.count > UNPLANNED_LIMIT


def replaced(starts: Starts) -> Replaced | None:
    """How the machine running today's run changed, or `None` where it did not."""
    how = _changed(starts)
    if how is None:
        return None
    before = len(starts.unplanned)
    why = _unplanned(starts)
    if why is None:
        return Replaced(how, True, "an instance refresh, a deploy, launched it", before)
    return Replaced(how, False, why, before + 1)


def _unplanned(starts: Starts) -> str | None:
    """Why the change is no deploy, or `None` where an instance refresh launched this VM."""
    launch = starts.launch
    if not starts.other_boots:
        return "no start record names any machine, so the store lost one and no launch explains it"
    if launch is None:
        return "this machine names no launch of its own"
    if launch.instance is not None and launch.instance in starts.instances:
        return f"VM {launch.instance} ran this run on an earlier boot, so it rebooted"
    if launch.cause != LAUNCH_REFRESH or launch.instance is None:
        return _CAUSES.get(launch.cause, "its launch file names a cause this release does not know")
    return None


def hold_after_unclean_stops(
    *,
    storage: Storage,
    journal: Journal,
    mode: Mode,
    deployment: str,
    account: str,
    strategies: Sequence[str],
    today: date,
    starts: Starts,
    sessions: SessionTable,
    now: Callable[[], datetime],
    alarm: Callable[[Alarm], None],
    say: Callable[[str], None] = print,
) -> tuple[Unclean, ...]:
    """Hold every strategy after each unclean stop it finds, and return those stops.

    It raises `HoldFailed` where a read or a write fails, after holding every
    strategy of `strategies` at the open of today's session.
    """
    today_run = run_part(mode, today, today)
    # Who clears each alarm is read from the mode here, once, and no call site passes it.
    live = mode is Mode.LIVE

    def raise_(kind: Kind, reason: str) -> None:
        alarm(raised(kind, reason, deployment=deployment, live=live))

    try:
        return _hold(
            storage,
            journal,
            mode,
            deployment,
            account,
            strategies,
            today,
            starts,
            sessions,
            now,
            raise_,
            say,
        )
    except Exception as error:
        # Any failure holds, so an error nobody foresaw never reads as nothing to hold.
        reason = error.reason if isinstance(error, Halt) else f"{type(error).__name__}: {error}"
        at = _held_at(today, sessions)
        held = write_halts(
            storage,
            account,
            sorted(set(strategies)),
            today_run,
            f"the hold check could not finish: {reason}",
            at,
            now(),
            journal_clears=clears_of(journal),
            quiet=True,
        )
        if starts.released:
            # Started in the session, after the workers had their release file.
            after = "the workers run today's plan and no supervisor watches it"
        else:
            after = "no worker starts"
        free = sorted(set(strategies) - set(held))
        if held:
            unheld = (
                f" No halt of {', '.join(free)} could be stored, so it is not held: pull the kill "
                f"switch of the account with {pull_step(account, HOLD_ENTRY)}, and clear that "
                "entry once a later start's hold check finishes."
                if free
                else ""
            )
            raise_(
                HOLD_UNFINISHED,
                f"{deployment}: the check for an unclean stop could not finish, so "
                f"{', '.join(held)} stays held and {after}: {reason}.{unheld} The strategies "
                "held stay held after a later start succeeds. Start the supervisor's unit "
                "again once "
                f"the cause is fixed. {who(mode)}",
            )
        else:
            raise_(
                HOLD_UNFINISHED,
                f"{deployment}: the check for an unclean stop could not finish and stored no "
                f"halt of its own, so it holds no strategy and {after}: {reason}. A halt "
                "written earlier may still stand. Pull the kill switch of the account with "
                f"{pull_step(account, HOLD_ENTRY)}, then start the supervisor's unit again once "
                "the cause is fixed, and clear that entry once a later start's hold check "
                "finishes",
            )
        raise HoldFailed(reason) from error


def _hold(
    storage: Storage,
    journal: Journal,
    mode: Mode,
    deployment: str,
    account: str,
    strategies: Sequence[str],
    today: date,
    starts: Starts,
    sessions: SessionTable,
    now: Callable[[], datetime],
    raise_: Callable[[Kind, str], None],
    say: Callable[[str], None],
) -> tuple[Unclean, ...]:
    view = journal.view()
    # An empty journal has never traded, so its first run holds nothing.
    traded = view.through.seq != 0
    change = replaced(starts)
    if change is not None:
        today_run = run_part(mode, today, today)
        raise_(
            MACHINE_CHANGED,
            _changed_words(mode, deployment, today_run, change, traded),
        )
    if not traded:
        say(
            f"{deployment}: account {account} has no journal entry, so this first run holds nothing"
        )
        return ()
    found = list(_unclean(storage, view, mode, deployment, today, starts, sessions, change))
    if not found:
        return ()
    book = view.book
    held = set(strategies)
    held |= {s for s, positions in book.positions_by_strategy.items() if any(positions.values())}
    # Every order that has not ended, an open one or one in doubt among them. A contract-suite
    # run's order is no strategy's, and its run's own record says whether it ended clean.
    held |= {o.intent.strategy for o in view.live.values() if o.intent.strategy != SUITE}
    names = sorted(held)
    # Every halt lands before any pause, and the pauses go oldest first, because a pause
    # of a run's end covers every run before it.
    for unclean in found:
        write_halts(
            storage,
            account,
            names,
            unclean.run,
            unclean.reason,
            unclean.at,
            now(),
            journal_clears=view.clears,
            count=unclean.count,
        )
    for unclean in reversed(found):
        view = _pause(storage, journal, view, deployment, unclean, names, now, say)
        raise_(UNCLEAN_HOLD, _alarm(mode, deployment, unclean, names, today, sessions, now()))
    return tuple(found)


def _unclean(
    storage: Storage,
    view: View,
    mode: Mode,
    deployment: str,
    today: date,
    starts: Starts,
    sessions: SessionTable,
    change: Replaced | None = None,
):
    """Each unclean stop no pause covers yet, newest first.

    A pause covers the boot names it holds, or the run's own end, and nothing
    else. Today's run is judged only where its start records could not be read,
    or where this start is an unplanned replacement past the session's limit.
    """
    today_run = run_part(mode, today, today)
    if change is not None and change.over:
        covered, _, made = _covered(view, deployment, today_run)
        if starts.boot not in covered:
            yield _judged(
                storage,
                view,
                deployment,
                today_run,
                f"the machine running {today_run} was replaced mid-session {change.count} times "
                f"for a cause other than a deploy, past the limit of {UNPLANNED_LIMIT}, and this "
                f"time {change.why}",
                boots=(starts.boot,),
                count=made + 1,
            )
    if starts.plan_stored and starts.unread is not None:
        _, _, made = _covered(view, deployment, today_run)
        yield _judged(
            storage,
            view,
            deployment,
            today_run,
            f"the start records of {today_run} could not be read, so a restart on this "
            "machine cannot be told from a machine that stopped uncleanly",
            boots=(starts.unread,),
            count=made + 1,
        )
    opened = view.opened_at
    # Read once, since it never changes during the walk. One out of the table's range halts,
    # which the hold reads as a failure that holds every strategy.
    first = sessions.opened_by(opened).day if opened is not None else sessions.first
    day = today
    while True:
        # One calendar day at a time, so a weekday market holiday's run, which has a plan of
        # ping-only entries, is judged as a session's is. A day with no stored plan, such as a
        # weekend, is passed over by the check of its plan below.
        day -= timedelta(days=1)
        if day < first:
            return
        run = run_part(mode, day, day)
        _, ended, made = _covered(view, deployment, run)
        if ended:
            # A pause written after the run ended covers it, and every run before it.
            return
        if not storage.exists(plan_key(deployment, run)):
            continue
        stop = storage.find_blob(run_stop_key(deployment, run))
        if stop is not None and _is_stop_of(stop, deployment, run):
            return
        why = "it stored no stop" if stop is None else "its stop is not this run's stop record"
        yield _judged(
            storage, view, deployment, run, f"{run} ended uncleanly: {why}", count=made + 1
        )


def _covered(view: View, deployment: str, run: str) -> tuple[set[str], bool, int]:
    """The boots the run's pauses cover, whether one covers its end, and how many there are."""
    boots: set[str] = set()
    ended, made = False, 0
    for pause in view.pauses.values():
        if (pause.deployment, pause.run) == (deployment, run):
            boots |= set(pause.boots)
            ended = ended or pause.ended
            made += 1
    return boots, ended, made


def _is_stop_of(data: bytes, deployment: str, run: str) -> bool:
    try:
        stop = decode(data, RunStop)
    except CodecError:
        return False
    return (stop.format, stop.deployment, stop.run) == (RUN_RECORD_FORMAT, deployment, run)


def _judged(
    storage: Storage,
    view: View,
    deployment: str,
    run: str,
    reason: str,
    *,
    boots: tuple[str, ...] = (),
    count: int = 1,
) -> Unclean:
    """The unclean run, from its last journaled decision or else its plan's first."""
    decided = [
        entry.decision_at
        for entry in (*view.decisions.values(), *view.closes.values())
        if (entry.deployment, entry.run) == (deployment, run)
    ]
    if decided:
        return Unclean(run, reason, max(decided), max(decided), boots, count)
    data = storage.read_blob(plan_key(deployment, run))
    plan = read_plan(data)
    entries = [d.at for d in plan.decisions] + list(plan.pings)
    if not entries:
        raise Halt(f"the plan of {run} holds no entry, so no halt can name one")
    return Unclean(run, reason, None, min(entries), boots, count)


def _held_at(today: date, sessions: SessionTable) -> datetime:
    """When a hold that could not finish holds: today's open, or midnight UTC on a day with none.

    A fixed time of the day, so each retry on that day writes the same keys.
    """
    if today in sessions.sessions:
        return sessions.session(today).open
    return datetime.combine(today, time(0), UTC)


def write_halts(
    storage: Storage,
    account: str,
    strategies: Sequence[str],
    run: str,
    reason: str,
    at: datetime,
    written_at: datetime,
    *,
    journal_clears: Mapping[str, tuple[str | None, ...]] | None,
    count: int = 1,
    quiet: bool = False,
    cause: str = CAUSE,
) -> list[str]:
    """Create each strategy's halt once, and return the strategies whose halt stands.

    `journal_clears` gives the journal's clears, or `None` where it could not be
    read. A key that holds another write's halt is reused only where the release
    test proves that firing unreleased. Otherwise the count moves on, so a
    released firing never stands for this hold, and any answer the test cannot
    read writes a new firing. A key this write creates is passed over too where
    the clears it reads show a clear already releases it. Where they cannot be
    read, it keeps its own key, which a reader that cannot read them holds too.
    """
    test = ReleaseTest(storage.find_blob, account, journal_clears)
    held = []
    for strategy in strategies:
        record = StrategyHalt(
            format=RUN_RECORD_FORMAT,
            account=account,
            strategy=strategy,
            cause=cause,
            reason=reason,
            run=run,
            halted_at=written_at,
        )
        try:
            _hold_one(storage, test, account, strategy, cause, at, count, encode(record))
        except (Halt, StoreError):
            if not quiet:
                raise
            continue
        held.append(strategy)
    return held


def _hold_one(
    storage: Storage,
    test: ReleaseTest,
    account: str,
    strategy: str,
    cause: str,
    at: datetime,
    count: int,
    data: bytes,
) -> None:
    """Store one strategy's halt at the first key that is free or holds an unreleased firing."""
    sha = sha256_of(data)
    for n in range(count, count + _FIRINGS):
        key = strategy_halt_key(account, strategy, COMPONENT, cause, at, n)
        firing = firing_of(key, account)
        # Bytes of this write's own stand where it created the key or an earlier try did.
        ours = storage.keep(key, data).sha256 == sha
        if firing is not None and test.proves_held(firing):
            return
        if ours and firing is not None and not test.released(firing):
            # Not proved held only because an answer could not be read: this write's own
            # firing stands, since a reader that cannot read releases nothing either.
            return
    raise Halt(
        f"the halt of {strategy} found {_FIRINGS} keys from count {count} each holding a "
        "firing a person released or that could not be read"
    )


def clears_of(journal: Journal) -> Mapping[str, tuple[str | None, ...]] | None:
    """The journal's clears, or `None` where it cannot be read, which releases nothing."""
    try:
        return journal.view().clears
    except Exception:
        return None


def _pause(
    storage: Storage,
    journal: Journal,
    view: View,
    deployment: str,
    unclean: Unclean,
    strategies: Sequence[str],
    now: Callable[[], datetime],
    say: Callable[[str], None],
) -> View:
    """Journal the stop as a pause once, viewing again where another writer took the number.

    A write the store does not answer is tried again until the store's deadline.
    Each try builds the same bytes at the same number, its time read once here,
    so a try that landed with its answer lost is found, and no second pause is
    written.
    """
    for _ in range(_TRIES):
        boots, ended, _ = _covered(view, deployment, unclean.run)
        if (unclean.ended and ended) or (unclean.boots and set(unclean.boots) <= boots):
            # Another writer's pause covers this stop already.
            return view
        entry = PauseEntry(
            deployment,
            unclean.run,
            unclean.since,
            tuple(strategies),
            unclean.reason,
            unclean.boots,
            unclean.ended,
        )
        what = f"entry {view.through.seq + 1} of journal {view.account}"
        try:
            _, view = storage.repeat(what, partial(journal.record, view, entry, now()), say)
            return view
        except NumberTaken:
            view = journal.view()
    raise Halt(f"the pause of {unclean.run} lost its number {_TRIES} times to other writers")


def who(mode: Mode) -> str:
    """Who clears a hold in `mode`, as an alarm says it."""
    if mode is Mode.LIVE:
        return "The owner clears it, after confirming each position at the broker"
    return "The operator clears it, after confirming each position at the broker"


def _changed(starts: Starts) -> str | None:
    """How the machine running today's run changed mid-session, or `None` where it did not.

    A start whose own boot has a record is a restart the host supervised, and a
    start whose records could not be read holds instead, so neither pages here.
    A start on another boot means a changed machine only while one VM runs the
    environment. In a group of several VMs every VM has its own boot, so there
    a machine counts as changed only once the plan's lease has expired, which
    #210 builds before a second supervisor runs.
    """
    if not starts.plan_stored or starts.this_boot or starts.unread is not None:
        return None
    if starts.other_boots:
        return f"it started on boot {', '.join(starts.other_boots)}, and this start is on another"
    return "its plan is stored and no start record names any machine"


def _changed_words(mode: Mode, deployment: str, run: str, change: Replaced, traded: bool) -> str:
    """The page that the machine running `run` changed mid-session, and whether it holds.

    It names no position, quantity or order, because a page leaves the platform
    for a third-party channel, and gives no cancel time, since no step of it
    cancels. Where the change holds, the hold's own page gives the steps for the
    book. The long-wait page gives the step for a leg that may rest unhedged.
    """
    if change.planned:
        held = (
            f"{change.why[0].upper()}{change.why[1:]}, so it counts toward no limit. No strategy "
            "is held. The workers on this machine trade on once it releases them"
        )
    elif not change.over:
        held = (
            f"It is no deploy: {change.why}. That is unplanned replacement {change.count} of the "
            f"{UNPLANNED_LIMIT} a session takes before every strategy is held. No strategy is "
            "held. The workers on this machine trade on once it releases them"
        )
    elif traded:
        held = (
            f"It is no deploy: {change.why}. That is unplanned replacement {change.count} this "
            f"session, past the limit of {UNPLANNED_LIMIT}, so every strategy is held. The "
            "hold's own page, supervisor.unclean-hold, gives the steps to clear it"
        )
    else:
        held = (
            f"It is no deploy: {change.why}. That is unplanned replacement {change.count} this "
            f"session, past the limit of {UNPLANNED_LIMIT}, but the account has no journal "
            "entry, so nothing is held"
        )
    parts = [
        f"{deployment}: the machine running {run} changed mid-session: {change.how}",
        held,
        "Replacing or rebooting the VM emptied monitoring's withheld-ping state. So take the "
        "four reads in docs/halts-and-drills.md under `What each reason of a withheld ping asks`",
        "On a replaced VM, execution takes over a send stage the old VM claimed and never "
        "finished, sending no new order, once the host's list of ended VMs names the old VM. "
        "Until then each later decision waits behind that stage, and a strategy that is held "
        "sends nothing until its hold is cleared. After a reboot of the same VM, this boot takes "
        "over a stage the old boot claimed. Where every instance on a replaced VM came up "
        "halted, a page gives the step for what the old VM's stage left",
        "The long-wait page, execution.claim-wait-long, gives the kill switch's pull for a leg "
        "that may rest unhedged",
        site_step(mode, "Confirm each position and working order at the broker's site"),
    ]
    return ". ".join(parts)


def _alarm(
    mode: Mode,
    deployment: str,
    unclean: Unclean,
    strategies: Sequence[str],
    today: date,
    sessions: SessionTable,
    at: datetime,
) -> str:
    """The hold's page, which names the held strategies and no position, quantity or order."""
    parts = [
        f"{deployment}: {unclean.reason}, so {', '.join(strategies)} stays held and sends "
        "no new order",
        book_steps(mode, ", ".join(strategies), today, sessions, at),
        who(mode),
    ]
    return ". ".join(parts)


def book_steps(
    mode: Mode, strategies: str, today: date, sessions: SessionTable, at: datetime
) -> str:
    """A held strategy's steps for its book at the broker's site, as a reason gives them.

    `strategies` names the held strategies as the reason writes them, and `at` is
    when the alarm is raised. The reason names no position or order, so the steps
    send the reader to `ithildin halt explain` for them. Nothing on the platform
    cancels a held strategy's working orders until #306's sort lands, so the
    steps give the cancel cutoff, when the closing auction stops taking cancels,
    as the time to cancel by. A page sent at or after the cutoff says it passed
    and asks for a check that no working order rests into the next session.
    On shadow, whose simulated broker has no site, `NO_SITE` stands in for all
    of it, with no time.
    """
    if mode is Mode.SHADOW:
        return site_step(mode, COMPARE_STEP)
    listed = "`ithildin halt explain` lists them with their broker ids"
    cancel = (
        f"cancel at the broker's site each working order of {strategies} that adds to a "
        f"position, since nothing on the platform cancels it. {listed}"
    )
    if today in sessions.sessions:
        cutoff = cancel_cutoff(sessions.session(today).close, sessions)
        if at < cutoff:
            when = f"Before {cutoff:%H:%M} UTC today, the cancel cutoff, {cancel}"
        else:
            when = (
                f"Today's cancel cutoff passed at {cutoff:%H:%M} UTC. Confirm at the broker's "
                f"site that no working order of {strategies} rests into the next session, and "
                f"cancel any that does, {BUT_A_CLOSES}. {listed}"
            )
    else:
        when = (
            f"{today.isoformat()} has no session, so nothing trades today. Before the next "
            f"session opens, {cancel}"
        )
    return f"{COMPARE_STEP}. {when}"
