"""The age of the record the outcome match and the retiring check share, read before each order.

The supervisor runs both and stores one `MatchRecord` for the two, at least every
`MATCH_EVERY`. A supervisor that died stores none, and a strategy that is losing
for good, or whose requests are being lost, would then trade on with nothing to
stop it. So each order is refused while the newest record is older than
`MATCH_BOUND`, which monitoring pages at too. One exactly that old is fresh.

Nothing is stored, so orders go again once a new record lands. It holds a
strategy and never the decision, as the strategy's own switch does, and the
decision's stored result says why. A record that cannot be read halts the
decision, as any other control that cannot be read does.

It reads the store only once the record it last read is past the bound, so a run
costs one list and one read each half hour rather than two an order.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta

from ithildinruntime.core import MATCH_BOUND, Alarm, Clock, MatchRecord

from .alarms import MATCH_STALE
from .patience import Tries

__all__ = ["MatchAge", "NewestMatch"]

# The newest match record of the run of a day, or of one before it, or `None` where there is none.
type NewestMatch = Callable[[date], MatchRecord | None]


class MatchAge:
    """Whether the newest match record is too old for an order to go, for one account.

    `alarm` pages, once for each time the record goes stale.
    """

    def __init__(self, newest: NewestMatch, clock: Clock, alarm: Callable[[Alarm], object]) -> None:
        self._newest = newest
        self._clock = clock
        self._alarm = alarm
        self._ran_at: datetime | None = None
        self._paged = False

    def stale(self, tries: Tries) -> str | None:
        """Why no order goes on the newest record, or `None` where it is fresh.

        An error of the store, or a record that is none, is raised.
        """
        now = self._clock.now()
        if not self._fresh(now):
            found = tries(lambda: self._newest(now.date()))
            self._ran_at = None if found is None else found.ran_at
        if self._fresh(now):
            self._paged = False
            return None
        bound = MATCH_BOUND // timedelta(minutes=1)
        ran = "have no record"
        if self._ran_at is not None:
            ran = f"last ran at {self._ran_at.isoformat()}, more than {bound} minutes ago"
        why = f"the outcome match and the retiring check {ran}"
        if not self._paged:
            self._paged = True
            self._alarm(
                MATCH_STALE(
                    f"{why}, so no strategy sends a new order. Nothing is stored and nothing was "
                    "cancelled, and orders go again once the supervisor records a new run. Find "
                    "why its supervisor stopped"
                )
            )
        return why

    def _fresh(self, now: datetime) -> bool:
        return self._ran_at is not None and now - self._ran_at <= MATCH_BOUND
