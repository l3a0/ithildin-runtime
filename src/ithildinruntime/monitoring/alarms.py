"""Each kind of alarm monitoring raises.

`core.alarms` says what a `Kind` carries. Each names the opening words of its
row in `docs/halts-and-drills.md`, which `tests/test_alarms.py` checks. A flag,
the clock and a cut target name the rows their own sections already held, the
kill switch's three are under `### Alarms on the order path`, the three on the
journal's checkpoints are under `### Alarms on storage and backups`, and the
rest name their section in the code below.

Two of the kill switch's carry a fixed step, since a person at the phone may
need to cancel at the broker's site at once. The third says its cancels are
done, so no cancel waits on a person. The two faults a checkpoint can show share
one row and ask for different things, so each carries a step that says which it
is. A claim stores no step, so `STEPS` gives it back by the alarm's cause when a
claim is pushed again.
"""

from __future__ import annotations

from ithildinruntime.core import EXPLAIN, STATUS, Clears, Kind
from ithildinruntime.core.broker_step import CONSOLE_STEP, ON_SHADOW
from ithildinruntime.core.runs import CANCEL_CUTOFF
from ithildinruntime.core.switch import pull_step

__all__ = [
    "BELOW_LOW_FLAG",
    "CHECKPOINTS_BEHIND",
    "CHECKPOINT_WRONG",
    "CLAIM_UNREAD",
    "CLOCK_FAULT",
    "CLOCK_NEAR",
    "CUT_TARGET",
    "HALT_STORED",
    "JOB_UNREAD",
    "JOURNAL_MOVED",
    "JOURNAL_MOVED_ENTRY",
    "LOAD_NEAR",
    "LOAD_PLANNING",
    "LONE_LEG_CHECK_LATE",
    "MATCH_LATE",
    "MOVE_FLAG",
    "PAPER_DIFFERS",
    "PAPER_UNCOMPARED",
    "RELEASE_DIFFERS",
    "RELEASE_REPLAY_TIME",
    "RELEASE_UNREAD",
    "REPLAY_DIFFERS",
    "REPLAY_FULL",
    "REPLAY_HALT",
    "REPLAY_LATE",
    "REPLAY_SLOW",
    "REPLAY_UNCOMPARED",
    "REPORT_FIGURE",
    "REPORT_HALT",
    "REPORT_LATE",
    "STEPS",
    "SUPERVISOR_STALE",
    "SWITCH_LATE",
    "SWITCH_PULLED",
    "SWITCH_UNREAD",
    "WATCH_SILENT",
]

_MONITORING = "Alarms of monitoring"
_DATA = "Alarms on data"
_OPERATIONS = "Alarms on operations"
_SAMPLES = "Alarms on strategy samples"
_FILLS = "Alarms on a fill and a quote"
_ORDERS = "Alarms on the order path"
_STORAGE = "Alarms on storage and backups"

HALT_STORED = Kind(
    "monitoring.halt",
    _MONITORING,
    "A stage stored a halt that names no earlier one",
    first=EXPLAIN,
    clears=Clears.BY_MODE,
)
MOVE_FLAG = Kind(
    "monitoring.move",
    _DATA,
    "A close, or a quote's midpoint, past the written multiple",
)
BELOW_LOW_FLAG = Kind("monitoring.below-low", _DATA, "A close below its bar's low")
# An alert and no halt, so nothing waits on a clear.
CUT_TARGET = Kind(
    "monitoring.cut-target", _ORDERS, "A limit cut a target to less than its strategy holds"
)
SUPERVISOR_STALE = Kind(
    "monitoring.supervisor-stale", _OPERATIONS, "No supervisor instance's heartbeat is fresh"
)
CLOCK_FAULT = Kind(
    "monitoring.clock",
    _OPERATIONS,
    "The machine's clock is past its bound of a time server",
)
CLOCK_NEAR = Kind(
    "monitoring.clock-near",
    _MONITORING,
    "The machine's clock nears its bound of a time server",
)
LOAD_NEAR = Kind("monitoring.load-near", _OPERATIONS, "Load nears the 1x limit")
LOAD_PLANNING = Kind(
    "monitoring.load-planning",
    _OPERATIONS,
    "Load reaches the level where the rewrite's planning starts",
)
CLAIM_UNREAD = Kind(
    "monitoring.claim-unread",
    _MONITORING,
    "A claim on a page that monitoring cannot read",
    # The sent record that frees the claim is the owner's alone to write.
    clears=Clears.OWNER,
)
WATCH_SILENT = Kind("monitoring.watch-silent", _MONITORING, "Monitoring's watch has gone silent")
# Nothing waits on the report's halt, so it needs no clear.
REPORT_HALT = Kind("monitoring.report", _MONITORING, "The daily report halts", first=EXPLAIN)
REPORT_FIGURE = Kind("monitoring.report-figure", _FILLS, "A report figure is missing")
REPORT_LATE = Kind(
    "monitoring.report-late", _SAMPLES, "The daily report's last run is past its bound"
)
MATCH_LATE = Kind(
    "monitoring.match-late",
    _SAMPLES,
    "A retiring check, an outcome match, or the check of orders back to their causes has stopped",
)
LONE_LEG_CHECK_LATE = Kind(
    "monitoring.lone-leg-check-late", _FILLS, "The check of fills went silent"
)
JOB_UNREAD = Kind("monitoring.job-unread", _MONITORING, "Monitoring cannot tell whether a job ran")
_CHECKPOINT_ROW = "A checkpoint of the journal does not match the journal's own entry at its number"
# A start reads a wrong checkpoint's entries from their own keys, so nothing waits on this one.
# An entry the journal lost beside it pages on its own.
CHECKPOINT_WRONG = Kind(
    "monitoring.checkpoint-wrong",
    _STORAGE,
    _CHECKPOINT_ROW,
    STATUS,
    step=(
        "The checkpoint's own bytes fail a reader's check, so no start uses it. Read this alarm's "
        "reason, which says whether the journal ends before it, and find what wrote it"
    ),
)
# The kill switch entry the page below has a person pull under, so clearing it ends this cause's
# pull and no other.
JOURNAL_MOVED_ENTRY = "journal-moved"
# The daily report's full read is the one check that sees an older entry's loss, since a start folds
# it from its checkpoint. No command puts an entry back, so the owner decides how the account goes
# on.
JOURNAL_MOVED = Kind(
    "monitoring.journal-moved",
    _STORAGE,
    _CHECKPOINT_ROW,
    STATUS,
    Clears.OWNER,
    "The journal lost or changed an entry, so the book may lack a fill: pull at once with "
    f"{pull_step('<account>', JOURNAL_MOVED_ENTRY)} from a checkout of current main, and tell the "
    "owner",
)
CHECKPOINTS_BEHIND = Kind(
    "monitoring.checkpoints-behind",
    _STORAGE,
    "More than 2,500 entries of the journal sit in no good checkpoint",
    STATUS,
)
# Nothing waits on the comparison's halt, so it needs no clear. Paper's promotion holds the
# digest of a session that stopped with its comparison missing.
REPLAY_HALT = Kind(
    "monitoring.replay", _MONITORING, "The comparison with the replay halts", first=EXPLAIN
)
# A difference no record explains is most often one in code, which a later digest fixes, so
# nothing waits on a clear and no strategy is switched off.
REPLAY_DIFFERS = Kind("monitoring.replay-differs", _SAMPLES, "A decision differs from its replay")
REPLAY_UNCOMPARED = Kind(
    "monitoring.replay-uncompared", _SAMPLES, "A decision is not compared with the replay"
)
# Paper's own rows, since a found error on paper names a strategy to switch off, which a session
# holding the operator's role does. The code switches nothing off, by the owner's ruling on #908.
# The kill switch entry a found error's pull stands under, as the runbook names it too.
DIFFERS_ENTRY = "replay-differs"
PAPER_DIFFERS = Kind(
    "monitoring.paper-differs",
    _SAMPLES,
    "A paper session's comparison with its replay found an error",
    step=(
        "Read this alarm's reason now, and run `ithildin status`. Switch off each strategy the "
        "reason names that it shows on, with `ithildin strategy off`. For any other one, pull the "
        "kill switch at once, because a switch-off can end its close after a broker's trade. An "
        "order the switch-off lists as open can still fill at the close. Where one "
        "should not, or where the comparison cannot be read in time, "
        f"pull the kill switch with {pull_step('<account>', DIFFERS_ENTRY)}, which "
        f"cancels every open order in the account, before the cancel cutoff {CANCEL_CUTOFF} "
        "minutes before the close. Past the cutoff, pull at once all the same. Where the "
        "comparison says an order went out past a stop or a stored halt, tell the owner and pull "
        "at once, whether or not an order is open"
    ),
)
PAPER_UNCOMPARED = Kind(
    "monitoring.paper-uncompared",
    _SAMPLES,
    "A paper session's comparison cannot read the session's recorded inputs, journaled orders "
    "or fills",
)
REPLAY_LATE = Kind(
    "monitoring.replay-late",
    _SAMPLES,
    "A session has no result of its comparison with its replay within its bound",
)
# A release paper has taken, replayed overnight over an open sample's sessions. Nothing waits on
# any of the three: the job holds no release back, and the supervisor alone ends a sample.
RELEASE_DIFFERS = Kind(
    "monitoring.release-differs",
    _SAMPLES,
    "A release changes an order of an open sample",
    step=(
        "Read this alarm's reason first. Where it says paper has run no decision on the release, "
        "a rollback before the next session's first decision keeps the sample open: pause "
        "promotion with `ithildin promotion pause`, and roll paper back with `ithildin pin set` "
        "to the release the reason names. Where paper's strategies' pin names other strategies "
        "than the reason does, move it too, with `ithildin bundle set`. Where the reason says "
        "anything else, no rollback helps"
    ),
)
RELEASE_UNREAD = Kind(
    "monitoring.release-unread", _SAMPLES, "A release's replay of a sample cannot read a decision"
)
RELEASE_REPLAY_TIME = Kind(
    "monitoring.release-replay-time",
    _SAMPLES,
    "A release's replay of a sample nears or passes its time limit",
)
# A replay folder past `load.NEAR` of its limit starts the plan for a mount of its own.
REPLAY_FULL = Kind("monitoring.replay-full", _OPERATIONS, "A replay's folder nears its limit")
REPLAY_SLOW = Kind(
    "monitoring.replay-slow",
    _OPERATIONS,
    "The comparison with the replay passes half the time from the close to the stall",
)
# A pull whose cancels execution journaled done, so new orders are stopped and no cancel waits
# on a person. One whose cancels are late pages `SWITCH_LATE`, and this too
# once they are done, so the title says so and never reads as a second pull.
SWITCH_PULLED = Kind(
    "monitoring.switch-pulled",
    _ORDERS,
    "Kill switch pulled, and its cancels are done",
    STATUS,
    Clears.BY_MODE,
)
# Execution has not journaled a pull's cancels done by the pull's deadline, so it may have stopped
# or may still be cancelling, and the step is the broker's site either way. On shadow, whose
# simulated broker has no site, a pull again is the one step, and the owner hears of one that
# fails the same way.
SWITCH_LATE = Kind(
    "monitoring.switch-late",
    _ORDERS,
    "The kill switch was pulled and execution has not journaled its cancels done within the "
    "deadline",
    STATUS,
    Clears.BY_MODE,
    f"{CONSOLE_STEP}. {ON_SHADOW}, so there pull the switch again at once, and tell the owner "
    "if its cancels are again not done",
)
# Monitoring cannot judge the switch's pulls, so no late pull pages while it lasts, and where the
# switch is pulled the broker's site is the step.
SWITCH_UNREAD = Kind(
    "monitoring.switch-unread",
    _ORDERS,
    "Monitoring cannot read or judge the kill switch's pulls",
    STATUS,
    Clears.NOBODY,
    "Where the account's kill switch is pulled, cancel each order still open in the account at "
    "the broker's own site, and leave the kill switch pulled. While this lasts a late cancel may "
    "get no page of its own, so check the account at the broker's own site each time the switch "
    "is pulled, and "
    "restore monitoring's read of the journal, the run's plan and its stop, or where all three "
    "read, find the check's fault on the MONITORING line of the host's journal. "
    f"{ON_SHADOW}",
)

# The fixed step of each kind monitoring raises that has one, by its cause.
STEPS = {
    kind.cause: kind.step
    for kind in (
        SWITCH_LATE,
        SWITCH_UNREAD,
        CHECKPOINT_WRONG,
        JOURNAL_MOVED,
        PAPER_DIFFERS,
        RELEASE_DIFFERS,
    )
    if kind.step
}
