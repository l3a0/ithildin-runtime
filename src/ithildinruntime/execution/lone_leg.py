"""The check for a lone leg a written time after its pair's first fill.

A pair whose first leg filled and whose second did not leaves an exposure its
decision did not ask for. The read after the close looks for one, but a read
that halts judges none. So this check runs apart from every stage, in the sync
thread's loop, and pages whether or not a halt holds the account, as
docs/design.md's `### A fill is measured from the decision, and a position
depends on a market it does not control` asks. It halts nothing and sends no
order.

One run goes in these steps.

1. **It pages a strategy with no written time**, once for each decision whose
   time has passed. A strategy that lists two or more instruments writes one as
   `[lone_leg] page_after_minutes`, a whole number from 1 to `MOST_MINUTES`,
   and any other value counts as none.
2. **It reads the journal**, and never the broker. A read that halts ends the
   run with no record, so monitoring's alarm on the check's age says so.
3. **It judges each pair of the session.** `journal.lone_pairs` names each pair
   whose legs have not filled the same share. One that still stands its written
   time after its first fill, by the broker's own time of that fill, pages once
   in a process. The time comes from the journal, so a restart does not start
   it again, and neither does a later fill. Before the open the session is the
   one before, so a fill journaled after that session's run stopped is judged too.
4. **It stores a `LoneLegRun`** at the first run and then every
   `LONE_LEG_EVERY`, whose age monitoring reads at each scheduled entry.

`SyncThread` runs it before each pass, and one the pass skips or halts does not
stop it. That matters because a market-on-close order fills at the close, when
every pass skips and the read after the close journals the fill 5 minutes
later, or 10 where the standby reads.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

from ithildinruntime.core import (
    LONE_LEG_EVERY,
    RUN_RECORD_FORMAT,
    Clock,
    LoneLegRun,
    Storage,
    StrategyConfig,
    encode,
    load_sessions,
    lone_leg_key,
)
from ithildinruntime.journal import lone_pairs, planned_orders

from .account import Account
from .alarms import LONE_LEG_STANDS, LONE_LEG_UNTIMED

__all__ = ["MOST_MINUTES", "LoneLegCheck", "page_after"]

# The longest time a strategy may write. A fill at the close then comes due 20 minutes after it,
# and the run's stop, which ends this check, comes no sooner than 30 minutes after it.
MOST_MINUTES = 20
_SECTION, _KEY = "lone_leg", "page_after_minutes"


def page_after(strategy: StrategyConfig) -> timedelta | str:
    """How long after a pair's first fill its lone leg pages, or what is wrong with the setting."""
    section = strategy.sections.get(_SECTION)
    if section is None:
        return f"it has no [{_SECTION}] section"
    if odd := sorted(key for key in section if key != _KEY):
        return f"[{_SECTION}] holds {', '.join(odd)}, and its one key is {_KEY}"
    minutes = section.get(_KEY)
    if type(minutes) is not int or not 1 <= minutes <= MOST_MINUTES:
        return f"{_KEY} is {minutes!r}, and it is a whole number from 1 to {MOST_MINUTES}"
    return timedelta(minutes=minutes)


class LoneLegCheck:
    """The timed check of one execution instance, which `SyncThread` runs about once a minute.

    `strategies` are the run's own, and `decisions` the plan's decision times.
    A run raises the `Halt` of a journal it cannot read or a record S3 did not
    take, and the next run tries again.
    """

    def __init__(
        self,
        account: Account,
        storage: Storage,
        clock: Clock,
        *,
        strategies: Sequence[StrategyConfig],
        decisions: Sequence[datetime],
        deployment: str,
        run: str,
    ) -> None:
        self._account = account
        self._storage = storage
        self._clock = clock
        pairs = [s for s in strategies if len(s.instruments) > 1]
        self._times = {s.name: (s.source, page_after(s)) for s in pairs}
        self._decisions = tuple(sorted(decisions))
        self._deployment = deployment
        self._run = run
        # Each page this process sent, by strategy and decision, so each goes out once.
        self._untimed: set[tuple[str, datetime]] = set()
        self._stood: set[tuple[str, datetime]] = set()
        self._recorded_at: datetime | None = None

    def __call__(self) -> None:
        now = self._clock.now()
        self._missing(now)
        view = self._account.view(_quiet)
        planned = planned_orders(view, load_sessions().opened_by(now).day)
        lone = 0
        for pair in lone_pairs(view, planned):
            _, after = self._times.get(pair.strategy, ("", ""))
            if isinstance(after, str):
                # The missing time has paged already.
                continue
            # A leg the journal holds filled with no row to date it is past any time.
            if pair.first_fill is not None and now < pair.first_fill + after:
                continue
            lone += 1
            if (pair.strategy, pair.decision_at) in self._stood:
                continue
            since = "with no time the journal holds"
            if pair.first_fill is not None:
                since = f"at {pair.first_fill.isoformat()}"
            self._account.alarm(
                LONE_LEG_STANDS(
                    f"the pair of {pair.strategy} decided at {pair.decision_at.isoformat()} still "
                    f"has a lone leg {_minutes(after)} after its first fill, {since}: "
                    f"{pair.said}. This check halts nothing and sends no order. The owner's "
                    f"step: {self._storage.owner_step}",
                    scope=f"{pair.strategy}:{pair.decision_at:%Y%m%dT%H%M%SZ}",
                ),
                _quiet,
            )
            self._stood.add((pair.strategy, pair.decision_at))
        self._record(now, view.through.seq, lone)

    def _missing(self, now: datetime) -> None:
        """Page each strategy of two or more instruments with no written time, at each decision."""
        passed = [at for at in self._decisions if at <= now]
        if not passed:
            return
        at = passed[-1]
        for name, (source, after) in self._times.items():
            if not isinstance(after, str) or (name, at) in self._untimed:
                continue
            self._account.alarm(
                LONE_LEG_UNTIMED(
                    f"at the decision of {at.isoformat()} the strategy {name} lists two or more "
                    "instruments and has no time after which a lone leg pages, so only the read "
                    f"after the close looks for one: in {source}, {after}",
                    scope=f"{name}:{at:%Y%m%dT%H%M%SZ}",
                ),
                _quiet,
            )
            self._untimed.add((name, at))

    def _record(self, now: datetime, through: int, lone: int) -> None:
        if self._recorded_at is not None and now - self._recorded_at < LONE_LEG_EVERY:
            return
        ran = LoneLegRun(RUN_RECORD_FORMAT, self._deployment, self._run, through, lone, now)
        self._storage.keep(lone_leg_key(self._deployment, self._run, now), encode(ran))
        self._recorded_at = now


def _minutes(span: timedelta) -> str:
    count = int(span.total_seconds() // 60)
    return f"{count} minute{'' if count == 1 else 's'}"


def _quiet() -> None:
    """The check runs on no handler's thread, so nothing reads its progress."""
