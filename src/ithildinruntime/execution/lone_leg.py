"""The check for a lone leg a written time after its pair's first fill.

A pair whose first leg filled and whose second did not leaves an exposure its
decision did not ask for. The read after the close looks for one, but a read
that halts judges none. So this check runs apart from every stage, on a thread
of its own, and pages whether or not a halt holds the account, as
docs/design.md's `### A fill is measured from the decision, and a position
depends on a market it does not control` asks. It halts nothing and sends no
order.

One run goes in these steps.

1. **It pages a strategy with no written time**, once for each decision whose
   time has passed. A strategy that lists two or more instruments writes one as
   `[lone_leg] page_after_minutes`, a whole number of minutes from 1 to
   `LONE_LEG_MOST`, and any other value counts as none.
2. **It reads the journal**, and never the broker. A read that fails ends the
   run with no record, so monitoring's alarm on the check's age says so.
3. **It judges each pair `journal.timed_pairs` names**, whose legs have not
   filled the same share. One that still stands its written time after its
   first fill pages once in a process. The time comes from the journal, so a
   restart does not start it again, and neither does a later fill. Before the
   open the session is the one before, and a pair with a fill read late is
   judged for the whole session after the close it was read past. So a pair
   still lone pages again from each process started in that time. A pair whose strategy
   writes no time, or is no longer traded as a pair, pages at `LONE_LEG_MOST`.
4. **It stores a `LoneLegRun`** at the first run and then every
   `LONE_LEG_EVERY`, whose age monitoring reads at each scheduled entry.

It sees only fills the journal holds. A fill the platform could not read, behind
a partner in doubt or a broker that does not answer, has a page of its own, and
this check judges the pair once a later read journals it.

It runs about once a minute from the process's start until its end, after the
close too, because an order on the close fills then and the read after the close
journals the fill 5 minutes later, or 10 where the standby reads. Its thread is
its own rather than the sync thread's, whose pass has a limit and whose late
alarm counts it. Its calls of the store count on no breaker and page no outage,
since a breaker refuses new orders and this check may stop none. What a run
could not do goes to the host's journal, and the next run tries again.
"""

from __future__ import annotations

import sys
import textwrap
import traceback
from collections.abc import Callable, Sequence
from contextlib import suppress
from datetime import datetime, timedelta

from ithildinruntime.core import (
    LONE_LEG_EVERY,
    LONE_LEG_MOST,
    RUN_RECORD_FORMAT,
    Clock,
    Halt,
    LoneLegRun,
    Storage,
    StoreError,
    StrategyConfig,
    encode,
    load_sessions,
    lone_leg_key,
)
from ithildinruntime.journal import timed_pairs

from .account import Account
from .alarms import LONE_LEG_STANDS, LONE_LEG_UNTIMED
from .patience import code_of

__all__ = ["INTERVAL", "LoneLegCheck", "page_after"]

# How long the check waits between two runs, in seconds.
INTERVAL = 60.0
# How long after a pair's first fill is read its other leg's may still be on its way to the journal.
_BOTH_READ = timedelta(minutes=1)
_MOST = int(LONE_LEG_MOST.total_seconds() // 60)
_SECTION, _KEY = "lone_leg", "page_after_minutes"


def page_after(strategy: StrategyConfig) -> timedelta | str:
    """How long after a pair's first fill its lone leg pages, or what is wrong with the setting."""
    section = strategy.sections.get(_SECTION)
    if section is None:
        return f"it has no [{_SECTION}] section"
    if odd := sorted(key for key in section if key != _KEY):
        return f"[{_SECTION}] holds {', '.join(odd)}, and its one key is {_KEY}"
    minutes = section.get(_KEY)
    if type(minutes) is not int or not 1 <= minutes <= _MOST:
        return f"{_KEY} is {minutes!r}, and it is a whole number from 1 to {_MOST}"
    return timedelta(minutes=minutes)


class LoneLegCheck:
    """The timed check of one execution instance, which `run` makes about once a minute.

    `strategies` are the run's own, and `decisions` the plan's decision times.
    One call makes one run. It raises what stopped it, such as the `StoreError`
    of a journal it could not read or a record S3 did not take.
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

    def run(self, wait: Callable[[float], bool]) -> None:
        """Make a run, then wait, until `wait` says the process is ending.

        `wait` waits up to its seconds. No error of a run ends the loop.
        """
        while True:
            try:
                self()
            except Halt as halt:
                _write(halt.reason)
            except StoreError as error:
                _write(f"the store did not answer: {code_of(error)}")
            except Exception as error:
                _write("it raised an error", error)
            if wait(INTERVAL):
                return

    def __call__(self) -> None:
        now = self._clock.now()
        self._missing(now)
        view = self._account.glance()
        lone = 0
        for pair in timed_pairs(view, load_sessions().opened_by(now)):
            # A strategy the run no longer trades as a pair is not in the table.
            _, after = self._times.get(pair.strategy, ("", ""))
            if isinstance(after, str):
                after = LONE_LEG_MOST
            # A leg the journal holds filled with no row to date it is past any time. The journal
            # takes a pair's fills one entry at a time, so a pair already past its time when they
            # are read waits for its other leg's.
            if pair.first_fill is not None and pair.first_read is not None:
                if now < max(pair.first_fill + after, pair.first_read + _BOTH_READ):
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
                    "instruments and has no time after which a lone leg pages, so one of it "
                    f"pages at {_minutes(LONE_LEG_MOST)}: in {source}, {after}",
                    scope=f"{name}:{at:%Y%m%dT%H%M%SZ}",
                ),
                _quiet,
            )
            self._untimed.add((name, at))

    def _record(self, now: datetime, through: int, lone: int) -> None:
        if self._recorded_at is not None and now - self._recorded_at < LONE_LEG_EVERY:
            return
        ran = LoneLegRun(RUN_RECORD_FORMAT, self._deployment, self._run, through, lone, now)
        self._storage.keep(lone_leg_key(self._deployment, self._run, now), encode(ran), quiet=True)
        self._recorded_at = now


def _minutes(span: timedelta) -> str:
    count = int(span.total_seconds() // 60)
    return f"{count} minute{'' if count == 1 else 's'}"


def _write(why: str, error: Exception | None = None) -> None:
    """Write what stopped a run to the host's journal, each line behind a mark.

    A journal that cannot be written costs the words and never the thread.
    """
    said = f"the timed lone-leg check did not finish: {' '.join(why.split())}\n"
    if error is not None:
        said += "".join(traceback.format_exception(error))
    with suppress(OSError, ValueError):
        sys.stderr.write(textwrap.indent(said, "| ", lambda line: True))


def _quiet() -> None:
    """The check runs on no handler's thread, so nothing reads its progress."""
