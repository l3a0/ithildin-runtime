"""Each kind of alarm the supervisor and its hold check raise, each scoped to its deployment.

`core.alarms` says what a `Kind` carries, and `tests/test_alarms.py` checks
each row it names. The supervisor knows its mode, so every alarm it and its
hold check raise goes through `raised`, which turns a kind's "by the mode" into
the operator or the owner on paper and the owner alone on live. No call site
passes who clears on its own. An attempt and its outcome,
such as a start record that could not be read and the start it then left
unrecorded, are two kinds, so a pager never holds the outcome as a repeat.
"""

from __future__ import annotations

import sys

from ithildinruntime.core import EXPLAIN, STATUS, Alarm, Clears, Kind, Mode, pull_step
from ithildinruntime.core.broker_step import (
    BUT_A_CLOSES,
    CANCEL_NOW,
    ON_SHADOW,
    READ_REASON,
    pull_named,
)
from ithildinruntime.core.runs import CANCEL_CUTOFF

__all__ = [
    "RESTART_SWITCH",
    "HALT_STANDS",
    "HOLD_UNFINISHED",
    "LAUNCH_UNREAD",
    "MACHINE_CHANGED",
    "MATCH_STOPPED",
    "OUTCOME_MISMATCH",
    "PLAN_UNSTORED",
    "RELEASE_UNWRITTEN",
    "RUN_HALTED",
    "RUN_HALT_IN_PLACE",
    "RUN_HALT_STORED",
    "RUN_HALT_UNREAD",
    "RUN_HALT_UNSTORED",
    "STALL",
    "STARTS_UNREAD",
    "REGISTRATION_MISSING",
    "RETIRE_MISSED",
    "RETIRE_REACHED",
    "RETIRE_UNMEASURED",
    "RELEASE_UNREPLAYED",
    "SAMPLE_ENDED",
    "SAMPLE_RECORDS",
    "START_UNRECORDED",
    "START_UNWRITTEN",
    "STOP_ASKED",
    "STOP_ASKED_BEFORE_HALT",
    "UNCLEAN_HOLD",
    "raised",
    "raiser",
    "say",
]


def say(line: str) -> None:
    """Write `line` to the supervisor's journal, which pages nobody."""
    print(f"ithildin-supervisor: {line}", file=sys.stderr)


_SUPERVISOR = "Alarms of the supervisor and the commands"
_OPERATIONS = "Alarms on operations"
_ORDER = "Alarms on the order path"
_START = "A start that could not be recorded"
_SAMPLES = "Alarms on strategy samples"
# The step a page gives for a held strategy's book, which `hold.book_steps` gives in full,
# with the day's cutoff, in the reason the journal and the stored halt keep.
_HELD_REST = (
    "nothing on the platform cancels its working "
    "orders. At the broker's site, cancel each working order of a held strategy that adds to "
    f"a position by today's cancel cutoff, {CANCEL_CUTOFF} minutes before the close. Where the "
    "cutoff has passed, or the day has no session, confirm that none rests into the next "
    f"session and cancel any that does, {BUT_A_CLOSES}. {READ_REASON}, with each order's broker "
    f"id. {ON_SHADOW}"
)
_HELD_STEP = f"A held strategy sends no new order, and {_HELD_REST}"
# The step a page gives where a run's halt could not be stored. `runtime.supervisor`'s
# `RUN_HALT_ENTRY` names the entry, which a test holds equal.
_RUN_HALT_STEP = (
    "Pull the account's kill switch now with "
    f"{pull_step('<account>', 'run-halt-unstored')}, and keep that entry pulled until each "
    f"position is confirmed at the broker. {READ_REASON}"
)
_STOPPED = (
    "A retiring check, an outcome match, or the check of orders back to their causes has stopped"
)

# The start records' read failing holds every strategy, which the hold's own alarm names.
STARTS_UNREAD = Kind("supervisor.starts-unread", _SUPERVISOR, _START, clears=Clears.BY_MODE)
START_UNWRITTEN = Kind("supervisor.start-unwritten", _SUPERVISOR, _START)
START_UNRECORDED = Kind("supervisor.start-unrecorded", _SUPERVISOR, _START)
HOLD_UNFINISHED = Kind(
    "supervisor.hold-unfinished",
    _SUPERVISOR,
    "A hold check that could not finish",
    clears=Clears.BY_MODE,
    # `supervisor.hold`'s `HOLD_ENTRY` names the entry, which a test holds equal.
    step=pull_named("hold-unfinished"),
)
UNCLEAN_HOLD = Kind(
    "supervisor.unclean-hold",
    _ORDER,
    "The hold after a stop with no clean-shutdown record",
    EXPLAIN,
    Clears.BY_MODE,
    _HELD_STEP,
)
# A container's restart switch the supervisor reads off, absent or unreadable at its first read,
# flipped between two reads, or every switch unread. It asks nothing at the phone, so its row
# holds the step.
RESTART_SWITCH = Kind(
    "supervisor.restart-switch",
    _OPERATIONS,
    "A restart or scaling switch found off at a session's start, flipped or unreadable",
)
# A start on another boot mid-session, which pages, and holds past the session's limit of
# unplanned replacements, as `hold` says.
MACHINE_CHANGED = Kind(
    "supervisor.machine-changed",
    _SUPERVISOR,
    "A machine that changed mid-session",
    # The page carries no reason, so the step says nothing of whether this change held.
    step=(
        "Read the alarm's reason for whether this change held the strategies, since a hold "
        "pages on its own. Take the four reads the row names, since replacing or rebooting "
        "the VM emptied monitoring's withheld-ping state, and confirm each position and working "
        f"order at the broker's site. {ON_SHADOW}"
    ),
)
# A boot's first start whose VM's launch could not be read, so a change of machine counts as
# unplanned. It pages before the first replacement rather than at the second.
LAUNCH_UNREAD = Kind(
    "supervisor.launch-unread",
    _SUPERVISOR,
    "A VM whose launch could not be read",
    # The page carries no reason, so it points at the reason, which gives each cause's step.
    step="Read the alarm's reason for the first step for its cause, and run "
    "`sudo journalctl -u ithildin-settings` on the VM for the step that wrote its launch file.",
)
# What starts the whole run on its VM again, so the pin step reads the day's plan, or else the pins.
_STOP = "run `sudo systemctl start ithildin-stop.service` on the VM"
_START = "`sudo systemctl start ithildin-start.service`"
RUN_AGAIN = f"{_STOP} and then {_START}"


def run_again_for_the_plans(mode: Mode | str | None) -> str:
    """The step where the day's plan names other strategies than a machine holds.

    The stop ends execution too. So a person cancels at the broker between the two commands,
    when nothing here can send an order any more and nothing here can cancel one.
    """
    gives = "which gives each unit the plan's"
    if mode == Mode.SHADOW:
        return f"{RUN_AGAIN}, {gives}"
    return (
        f"{_STOP}. That ends execution too, so cancel each order still open in the account on the "
        "broker's own site, because nothing else serves a cancel or the kill switch until "
        f"execution runs again. Then run {_START}, {gives}"
    )


PLAN_UNSTORED = Kind("supervisor.plan-unstored", _SUPERVISOR, "A plan that could not be stored")
RELEASE_UNWRITTEN = Kind(
    "supervisor.release-unwritten", _SUPERVISOR, "A release file that could not be written"
)
HALT_STANDS = Kind(
    "supervisor.halt-stands", _SUPERVISOR, "A halt that still stands", EXPLAIN, Clears.BY_MODE
)
STALL = Kind("supervisor.stall", _SUPERVISOR, "A stall", clears=Clears.BY_MODE)
STOP_ASKED = Kind(
    "supervisor.stop-asked",
    _SUPERVISOR,
    "A stop asked before the run's stop",
    clears=Clears.BY_MODE,
)
RUN_HALTED = Kind(
    "supervisor.run-halted",
    _ORDER,
    "An order in doubt, once the send stage's lookups of it end"
    " or another caller first journals it `InDoubt`,"
    " and again once it is in doubt past its limit",
    EXPLAIN,
    Clears.BY_MODE,
)
CANCEL_UNSETTLED = Kind(
    "supervisor.cancel-unsettled",
    _ORDER,
    "A cancel left `CancelSent` past its deadline",
    EXPLAIN,
    Clears.BY_MODE,
    step=CANCEL_NOW,
)
RUN_HALT_UNSTORED = Kind(
    "supervisor.run-halt-unstored",
    _SUPERVISOR,
    "A run's halt that could not be stored",
    STATUS,
    Clears.BY_MODE,
    step=_RUN_HALT_STEP,
)
# The outcome of a run's halt that could not be stored: halts in its place, and an exit.
RUN_HALT_IN_PLACE = Kind(
    "supervisor.run-halt-in-place",
    _SUPERVISOR,
    "A run's halt that could not be stored",
    STATUS,
    Clears.BY_MODE,
    step=_RUN_HALT_STEP,
)
STOP_ASKED_BEFORE_HALT = Kind(
    "supervisor.stop-asked-before-halt",
    _SUPERVISOR,
    "A run's halt that could not be stored",
    STATUS,
    Clears.BY_MODE,
)
RUN_HALT_STORED = Kind(
    "supervisor.run-halt-stored",
    _SUPERVISOR,
    "A run's halt that could not be stored",
    EXPLAIN,
    Clears.BY_MODE,
)
RUN_HALT_UNREAD = Kind(
    "supervisor.run-halt-unread",
    _SUPERVISOR,
    "A run's halt that could not be read",
    clears=Clears.BY_MODE,
)

OUTCOME_MISMATCH = Kind(
    "supervisor.outcome-mismatch",
    _SAMPLES,
    "A strategy's outcome match found a dropped or duplicated outcome",
    EXPLAIN,
    Clears.BY_MODE,
    _HELD_STEP,
)
# The match could not run, at a start or once a fault begins on the tick. Monitoring's own alarm
# on the newest record's age pages under the same row where the supervisor cannot.
MATCH_STOPPED = Kind("supervisor.match-stopped", _SAMPLES, _STOPPED)
# What the retiring check pages. Each is scoped by strategy too, and the first two name what the
# strategy holds nowhere, as every page does.
_RETIRED = "A strategy's retiring result was reached, or its measure could not be computed"
RETIRE_REACHED = Kind(
    "supervisor.retired",
    _SAMPLES,
    _RETIRED,
    EXPLAIN,
    Clears.OWNER,
    "A retired strategy sends no new order but those of a close after a broker's own trade, and "
    f"{_HELD_REST}. No command clears this halt before a newer registration's sample starts",
)
RETIRE_UNMEASURED = Kind(
    "supervisor.retiring-unmeasured", _SAMPLES, _RETIRED, EXPLAIN, Clears.BY_MODE, _HELD_STEP
)
# The first session in a row the check could not measure, which halts nothing.
RETIRE_MISSED = Kind(
    "supervisor.retiring-missed",
    _SAMPLES,
    "A session's retiring check could not be measured, which alone halts nothing",
    STATUS,
)
REGISTRATION_MISSING = Kind(
    "supervisor.registration-lost",
    _SAMPLES,
    "An invalid stress move, or a lost registration",
    EXPLAIN,
    Clears.BY_MODE,
    _HELD_STEP,
)
SAMPLE_ENDED = Kind("supervisor.sample-ended", _SAMPLES, "A strategy's registered sample ended")
# Nothing else says the overnight job never ran, since a timer that is off or missing fails nothing.
RELEASE_UNREPLAYED = Kind(
    "supervisor.release-unreplayed",
    _SAMPLES,
    "Paper runs a release that no overnight replay has run an open sample on",
)
SAMPLE_RECORDS = Kind(
    "supervisor.sample-records",
    _SAMPLES,
    "The journal and the stored records name different open samples",
)


def raised(kind: Kind, reason: str, *, deployment: str, live: bool, within: str = "") -> Alarm:
    """`kind`'s alarm, scoped to `deployment` and to `within` where given, with who clears read
    from the mode where it can."""
    clears = Clears.on(live) if kind.clears is Clears.BY_MODE else None
    scope = f"{deployment}:{within}" if within else deployment
    return kind(reason, scope=scope, clears=clears)


def raiser(alerts, *, deployment: str, live: bool):
    """The supervisor's alarm call: `(kind, reason, scope="")` sends `raised`'s alarm to `alerts`.

    The supervisor and shadow's evening match both raise through this, so an alarm of one
    mismatch carries the same cause and the same clearer from either.
    """

    def raise_(kind: Kind, reason: str, scope: str = "") -> None:
        alerts.alarm(raised(kind, reason, deployment=deployment, live=live, within=scope))

    return raise_
