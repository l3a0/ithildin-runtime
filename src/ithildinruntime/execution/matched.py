"""The age of the record the outcome match and the retiring check share, read before each order.

The supervisor runs both and stores one `MatchRecord` for the two, at least every
`MATCH_EVERY`. A supervisor that died stores none, and a strategy that is losing
for good, or whose requests are being lost, would then trade on with nothing to
stop it. So each order is refused while the newest record is older than
`MATCH_BOUND`, which monitoring pages at too. One exactly that old is fresh, and
one stamped more than `MATCH_AHEAD` past this clock is stale. Orders then wait until
this clock reaches that stamp, whatever records of the same run come between, and the
record stands for `MATCH_BOUND` from there. Monitoring does not ask that, since a slow
decision's record is stamped after the time it judges.

Nothing is stored, so after a record too old, orders go again once a new one lands. It
holds a strategy and never the decision, as the strategy's own switch does, and the
decision's stored result says why. A record that cannot be read halts the
decision, as any other control that cannot be read does.

An order's check comes before each leg of a pair, so a record that went stale
between the two would leave the first leg alone. So the check at the plan asks
for a record at least `PLAN_MARGIN` inside the bound, longer than a plan's orders
take to go. A plan refused there sends neither leg.

It reads the store only once the record it last read is past the bound, so a run
costs one list and one read each half hour rather than two an order.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta

from ithildinruntime.core import MATCH_BOUND, Alarm, Clock, MatchRecord

from .alarms import MATCH_STALE
from .patience import Tries

__all__ = ["MATCH_AHEAD", "PLAN_MARGIN", "MatchAge", "NewestMatch"]

# How far inside the bound the record has to be when a plan is made. The supervisor stores one
# every `MATCH_EVERY`, so only a supervisor that missed several is refused by it.
PLAN_MARGIN = timedelta(minutes=5)
# How far ahead of this clock a record may be stamped. One further ahead was written while one of
# the two clocks was wrong, so its age says nothing.
MATCH_AHEAD = timedelta(minutes=1)

# The newest match record of the run of a day, or of one before it, or `None` where there is none.
type NewestMatch = Callable[[date], MatchRecord | None]


class MatchAge:
    """Whether the newest match record is too old for an order to go, for one account.

    `alarm` pages, once for each record that went stale.
    """

    def __init__(self, newest: NewestMatch, clock: Clock, alarm: Callable[[Alarm], object]) -> None:
        self._newest = newest
        self._clock = clock
        self._alarm = alarm
        self._ran_at: datetime | None = None
        self._paged = False

    def stale(self, tries: Tries, margin: timedelta = timedelta(0)) -> str | None:
        """Why no order goes on the newest record, or `None` where it is fresh.

        It has to stay fresh for `margin` more. An error of the store, or a record
        that is none, is raised.
        """
        now = self._clock.now()
        if not self._fresh(now, margin):
            found = tries(lambda: self._newest(now.date()))
            ran_at = None if found is None else found.ran_at
            self._paged = self._paged and ran_at == self._ran_at
            self._ran_at = ran_at
        if self._fresh(now, margin):
            return None
        bound = (MATCH_BOUND - margin) // timedelta(minutes=1)
        ran = "have no record"
        again = "once the supervisor records a new run. Find why its supervisor stopped"
        if self._ran_at is not None:
            ran = f"last ran at {self._ran_at.isoformat()}, more than {bound} minutes ago"
            if self._ran_at > now:
                ran = f"say they last ran at {self._ran_at.isoformat()}, which is still to come"
                # The newest record is the one stamped last, so a correct one does not replace it.
                again = (
                    "once this machine's clock and the supervisor's agree and pass that time. "
                    "One of the two is wrong, so check both"
                )
        why = f"the outcome match and the retiring check {ran}"
        # Too old only for the margin a plan asks, which a close does not.
        closes = ""
        if self._fresh(now, timedelta(0)):
            minutes = MATCH_BOUND // timedelta(minutes=1)
            closes = (
                " but one of a close after a broker's own trade, which goes while that record is "
                f"at most {minutes} minutes old"
            )
        if not self._paged:
            self._paged = True
            self._alarm(
                MATCH_STALE(
                    f"{why}, so no strategy sends a new order{closes}. Nothing is stored and "
                    f"nothing was cancelled, and orders go again {again}"
                )
            )
        return why

    def _fresh(self, now: datetime, margin: timedelta) -> bool:
        ran_at = self._ran_at
        return ran_at is not None and -MATCH_AHEAD <= now - ran_at <= MATCH_BOUND - margin
