"""How long the send stage looks up its own unanswered order, and what that bounds.

An order is unanswered while the journal shows it `Sending` or `InDoubt`. The
send stage that sent it looks it up through `OrderPath.settle` every
`INTERVAL` seconds and never sends it again, as docs/architecture/06-runtime.md's
`#### Send, once per order` says. These numbers set how long that may take.

1. **One window a stage.** No try of any order of a plan starts after the first
   retried order's `sent_at` plus `WINDOW`, or after the decision's cancel
   cutoff less `MARGIN`, whichever comes first. `sent_at` is written before
   the submit, so the submit's own wait counts inside the window. The tries are
   also capped at `TRIES`, so a clock stepped back cannot stretch the window,
   and a clock that stands still, as a replay's does, ends at the cap.
2. **Each step of a broker call or a store call has its own 20 second
   deadline**, `STEP`, which is `runtime.entry.RETRY`'s and Alpaca's
   `CALL_DEADLINE`. A test holds the three equal.
3. **One settle takes up to `SETTLE`**: two broker calls and six stored writes,
   as `runtime.supervisor.deadline.START_SETTLE_LIMIT` counts it.
4. **The send stage's own failure takes up to `FAILED`**, five steps around the
   cancel that keeps a pair whole. Before it come the read after the last try,
   the order's in-doubt page and `_failed`'s read, and after it come a read
   and the page that names the plan's legs. `_failed` reads again only after an
   abandon, and `_kept_whole` only after a settle, so a pair whose second leg
   the lookups leave in doubt takes at most these five, and four where a stop
   sent the page before the last try.
5. **A cancel takes `CANCEL`**, seven steps, `CANCEL_BEFORE_CALL` of them before
   its broker call: a read and the take of the lease, a read, the `cancel`
   entry, the lease's renewal, then the broker's call, its answer's entry and
   the lease's release.

`MARGIN` is one settle, the failure's steps and the cancel's steps up to its
broker call, so a cancel the window's end leads to reaches the broker before the
cutoff. It counts the two steps after the cancel too, so it errs early by 40
seconds. `BOUND` is the most the whole send stage can add to its own sends: the
window, one settle, the failure's steps and the cancel. It sits above
`IN_DOUBT_LIMIT`, 5 minutes, so in the worst case the run's halt lands before the
cancel, which no halt stops. `STOP_TIMEOUT`, the seconds execution's receive loop
waits on a stop, covers `BOUND`, so a deploy waits for a retry to finish rather
than cutting it. Every figure here is an estimate built from the call
sequence, and `tests/test_send_retry.py` pins each to exact seconds, and the
steps each route of a pair takes after the last lookup.

Some routes of a pair take more than `FAILED` and `CANCEL`'s 12 steps, and
none has run, since shadow and paper send one order a plan.

1. A copy in a state the platform does not map takes a second cancel.
2. A later strategy's order takes an abandon and a read.
3. A second leg the gate or a switch refuses after the first leg's lookups
   leaves the refused send's steps after them.
4. A quote the lookups aged takes the account's hold, an abandon and a read.

One more misses `MARGIN` while it fits `BOUND`. A second leg sent after the
first leg's lookups closed the window gets one settle and no try, so its cancel
reaches the broker 21 steps after its own `sending`. #620 holds these five,
and the owner's choice between pinning them and changing the bound or the
stage.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from ithildinruntime.core import SessionTable, cancel_cutoff

__all__ = [
    "BOUND",
    "CANCEL",
    "CANCEL_BEFORE_CALL",
    "FAILED",
    "INTERVAL",
    "MARGIN",
    "PAUSE",
    "SETTLE",
    "STEP",
    "STOP_TIMEOUT",
    "TRIES",
    "WINDOW",
    "window_end",
]

# The window the owner's ruling on #578 sets: no try starts after the first retried order's
# `sent_at` plus this.
WINDOW = timedelta(minutes=2)
# The seconds between two tries.
INTERVAL = 30.0
# The longest one pause lasts between two reports, under the receive loop's 30 second heartbeat.
PAUSE = 10.0
# The tries a window holds: one at the start and one each interval after it.
TRIES = int(WINDOW.total_seconds() // INTERVAL) + 1
# The deadline of one read, write, lease step or broker call.
STEP = timedelta(seconds=20)
SETTLE = 8 * STEP
FAILED = 5 * STEP
CANCEL_BEFORE_CALL = 5 * STEP
CANCEL = CANCEL_BEFORE_CALL + 2 * STEP
MARGIN = SETTLE + FAILED + CANCEL_BEFORE_CALL
BOUND = WINDOW + SETTLE + FAILED + CANCEL
# The seconds execution's receive loop waits for its handlers on a stop: the bound, and ten
# seconds for the stage's result and its last report. `runtime.units.STOP_TIMEOUTS` gives
# execution's unit room past this, the loop's last wait on its pages and docker's margin.
STOP_TIMEOUT = BOUND.total_seconds() + 10.0


def window_end(sent_at: datetime, decision_at: datetime, sessions: SessionTable) -> datetime:
    """When the last try of a stage may start, for a window opened by an order sent at `sent_at`.

    It is the earlier of `sent_at` plus `WINDOW` and the cancel cutoff of the
    decision's session less `MARGIN`, the cutoff the run's halt on an order in
    doubt reads.
    """
    return min(sent_at + WINDOW, cancel_cutoff(decision_at, sessions) - MARGIN)
