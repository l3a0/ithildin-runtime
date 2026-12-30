"""The pull request that first reads each thing an environment's store can hold.

docs/architecture/08-crosscutting-concepts.md's rule on kinds asks that a kind
be read one release before it is written. A release before that one halts every
fold of an account whose journal holds the kind, because `journal.record_of`
halts on a kind it does not read. So two questions read this table.

1. **May the `ithildin` tool write this kind now?** A worker writes only what its
   own release reads, but the tool runs from a person's checkout while the VM
   runs the pinned image. So before it appends a kind, the tool asks whether
   each release still running, and the pin, contains the pull request named for
   it.
2. **May an environment go back to this release?** `ithildin pin set` refuses a
   digest whose commit does not contain the pull request of each kind the
   environment's journals already hold, whoever wrote it. So the table names
   every kind in `journal.KINDS`, a worker's included, and a test fails when a
   kind has no row.

Four more limits on that second question are not kinds.

- `START_READERS` names the first reader of each format of a supervisor's start
  record above 1, which a release reads back for each run still open.
- `LENGTH_READERS` names, for a journal of more than so many entries, the first
  release that reads one that long before the host's watchdog kills it.
- `BUNDLE_READER` names the first release that reads the pin of an environment's
  strategies. While that pin names a bundle, no environment goes back past it,
  because an earlier release runs the image's strategies whatever the pin says.
  Nor does one whose pin has ever named a bundle, because an earlier release
  cannot read the stored plan of a session that ran one. It would halt on it as
  it starts after a run that ended badly with no decision journaled, in the next
  daily report, and in the check of an open sample.
- `EARLIEST` is option 2's first release, the first whose image carries the
  host's files. No environment goes back past it. Every other stored format
  that moved after the first recorded digest moved before it, apart from the
  heartbeat's, which needs no row because monitoring skips one it cannot read.
  A test pins those formats, so one that moves later asks for a row here.

This repository squash-merges, so a pull request cannot name its own merge
commit. The table names the pull request, and the tool resolves its merge
commit through GitHub.

A kind's row names the first release whose fold accepts every entry of the kind
that may be stored, and whose book counts what ends a halt the kind causes. That
is the release that first read the kind, unless a later one widened either, and
then the row moves to that one. Five rows did. PR #363 added `by` to `clear` and
`stop_cleared` before any journal outside a test held either. PR #366 let a
`cancel` repeat a refused or lost one, PR #881 widened the orders a `lost` may
name, and PR #896 let a `clear` end a `disputed_fill`, and in all three the entry
does not say which case it is.
The two sample kinds moved as well, to the release that first holds a strategy to its
registration's limit, since the one before it reads both and checks nothing.
Otherwise a kind whose fields change is a new kind with a row of its own.

The table does not cover an account's caps, whose fields an older release may
halt on, nor an order in doubt, which one from before #893 may give up. The
runbook's table of what no rollback may go past lists those.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

__all__ = [
    "BUNDLE_READER",
    "EARLIEST",
    "LENGTH_READERS",
    "READERS",
    "REPOSITORY",
    "START_READERS",
]

# The repository whose pull requests the table names.
REPOSITORY = "l3a0/ithildin-runtime"

# #322's pull request, #345, wrote the first deploy record, so every digest a record names reads
# the kinds that release read.
_FIRST = 345
# #336 is older by number and merged after #345, so not every recorded digest holds it.
_ROW_CANCEL = 336
# #351's pull request, #363, rewrote `clear` and `stop_cleared` with `by`, and is the first to read
# the four kinds #352 writes.
_TOOL = 363
# #366 lets the kill switch repeat a refused or lost cancel, which an earlier fold halts on.
_REPEATED = 366
# #535's pull request reads the kill switch's two named kinds one release before #533's tool
# writes them.
_NAMED = 538
_SUITE = 544
_BREAKER = 667
# #874's first pull request reads a person's confirmation of an outside fill one release before the
# tool's `fill confirm` writes it.
_OUTSIDE = 876
# #881 reads a `lost` of an order for the day, and no field of the entry says which kind of order
# it names, so any `lost` asks for it.
_DAY_LOST = 881
# #354's pull request lets a `clear` end a fill in dispute, on which an earlier book still halts.
_ENDED_DISPUTE = 896
# #152's first pull request reads a `close` one release before the send stage writes it.
_CLOSE = 921
# #910's pull request reads a registered sample's opening and its end, and #915's builds the
# retiring check. A release between the two reads both kinds and holds no strategy to its limit, so
# a journal that holds either asks for the later one.
_SAMPLE = 936

READERS: Mapping[str, int] = MappingProxyType(
    {
        "opening": _FIRST,
        "read": _FIRST,
        "decision": _FIRST,
        "intent": _FIRST,
        "verdict": _FIRST,
        "abandoned": _FIRST,
        "sending": _FIRST,
        "ack": _FIRST,
        "rejected": _FIRST,
        "in_doubt": _FIRST,
        "takeover": _FIRST,
        "lost": _DAY_LOST,
        "cancel": _REPEATED,
        "cancel_answer": _FIRST,
        "cancel_refused": _FIRST,
        "row_cancel": _ROW_CANCEL,
        "row_cancel_answer": _ROW_CANCEL,
        "cancelled": _FIRST,
        "expired": _FIRST,
        "fill": _FIRST,
        "disputed_fill": _ENDED_DISPUTE,
        "unmatched_fill": _FIRST,
        "unmatched_order": _FIRST,
        "unmatched_record": _FIRST,
        "outside_record": _FIRST,
        "outside_fill": _OUTSIDE,
        "close": _CLOSE,
        "hold": _FIRST,
        "pause": _FIRST,
        "breaker_release": _BREAKER,
        "stop_fired": _FIRST,
        "stop_stored": _FIRST,
        "stop_cleared": _TOOL,
        "clear": _TOOL,
        "switch_done": _FIRST,
        "switch_pull": _TOOL,
        "switch_clear": _TOOL,
        "switch_pull_named": _NAMED,
        "switch_clear_named": _NAMED,
        "strategy_off": _TOOL,
        "strategy_on": _TOOL,
        "suite": _SUITE,
        "suite_end": _SUITE,
        "sample_opened": _SAMPLE,
        "sample_ended": _SAMPLE,
    }
)

# Every release that reads a start record reads its format 1.
START_READERS: Mapping[int, int] = MappingProxyType({2: 754})

# #845 reads a journal 16 entries at a time, and #868 starts from its checkpoints.
LENGTH_READERS: Mapping[int, int] = MappingProxyType({2000: 845, 5000: 868})

# #954's second pull request.
BUNDLE_READER = 983

# #726's pull request.
EARLIEST = 737
