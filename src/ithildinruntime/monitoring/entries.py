"""Monitoring's step at each ping-only entry of the plan: ping as a decision's last step does.

On a weekday market holiday the plan holds no decision, and on an early close
its decisions come before the dead-man check's time, so the plan carries a
ping-only entry at each time the check expects a ping that no decision falls
at, as `core/plan.py` says. Monitoring's watch takes each entry once its time
has come, in five steps.

1. **It reads the entry's record**, at `ping_entry_key`. One already stored
   means an earlier start or another instance took the entry, so it pings
   nothing. A store that refuses or does not answer the read leaves the entry
   for the next tick, and writes a `MONITORING` line naming the entry and the
   error's type, once for each type of error it meets.
2. **It waits for each earlier decision of the plan.** While a decision at or
   before the entry has no result of monitoring's stored, or the store does not
   answer for one, it leaves the entry for the next tick, recording and caching
   nothing. A decision that hangs therefore sends no ping from the entry either,
   so the dead-man check pages it as it would on a full day, and one that is
   only slow lets the entry ping late, once its result lands.
3. **It reads the age of each job** that runs apart from a decision, as
   `monitoring/jobs.py` says, and pages one past its bound.
4. **It pings, or withholds**, through `ping_last`, the step a decision ends
   with, so a page owed or a refused push holds this ping back too, and a
   withheld or failed ping is one `MONITORING` line of the host's journal. It
   pings once in a process, so a record that will not store is written again on
   each tick and the ping is not sent again.
5. **It records the entry**, create-only, as a `PingEntry` naming whether the
   ping went and why not where it did not. The supervisor's stop waits for this
   record, as it waits for each decision's results. A store that refuses or does
   not answer the record leaves it for the next tick, and writes a
   `MONITORING` line naming the entry and the error's type, once for each type
   of error it meets, since the stall alarm an hour later names the entry but
   not why.

An entry whose time came while monitoring was down is taken when it starts, so
the ping is late and the check, already down, comes back up.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from datetime import datetime

from ithildinruntime.core import (
    MONITORING_STAGE,
    BlobMissing,
    BlobStore,
    Halt,
    KeyExists,
    PingEntry,
    Storage,
    StoreError,
    encode,
    ping_entry_key,
    result_key,
    sha256_of,
)

from .jobs import JobAges
from .pages import Pages
from .ping import DeadMan, Pinged

__all__ = ["PingOnly", "ping_last"]

_FORMAT = 1


def ping_last(
    dead_man: DeadMan, pages: Pages, record: Callable[[str], None], at: datetime, entry: str
) -> Pinged:
    """Ping the dead-man check, or withhold it, as the last step of `entry` at `at`.

    A push refused with no claim behind it counts as a refusal the forwarder
    marked, so it holds the ping back for the same hour. A withheld or failed
    ping is one `MONITORING` line naming the entry, the outcome and why.
    """
    refused, why = pages.refused_unclaimed_with_why
    owed, unlisted = pages.owed_with_unlisted
    pinged = dead_man.finish(owed, refused, why, unlisted=unlisted)
    if not pinged.sent:
        ping = "failed" if pinged.failed else "withheld"
        said = {entry: at.isoformat(), "ping": ping, "why": pinged.why}
        record("MONITORING " + json.dumps(said, sort_keys=True))
    return pinged


class PingOnly:
    """The plan's ping-only entries, each taken once its time has come."""

    def __init__(
        self,
        *,
        store: BlobStore,
        storage: Storage,
        pages: Pages,
        dead_man: DeadMan,
        deployment: str,
        run: str,
        pings: Sequence[datetime],
        decisions: Sequence[datetime],
        instance: str,
        now: Callable[[], datetime],
        record: Callable[[str], None],
        jobs: JobAges | None = None,
    ) -> None:
        self._jobs = jobs
        self._store = store
        self._storage = storage
        self._decisions = tuple(sorted(decisions))
        # Each decision known to hold monitoring's result, so it is read once.
        self._decided: set[datetime] = set()
        self._pages = pages
        self._dead_man = dead_man
        self._deployment = deployment
        self._run = run
        self._pings = tuple(sorted(pings))
        self._instance = instance
        self._now = now
        self._record = record
        self._recorded: set[datetime] = set()
        self._pinged: dict[datetime, Pinged] = {}
        # Each entry, step and error already written to the journal, so a fault that lasts
        # writes one line rather than one a tick.
        self._said: set[tuple[datetime, str, str]] = set()

    def take(self, now: datetime) -> list[datetime]:
        """Take each entry whose time has come and that is not yet recorded, and return those
        recorded now."""
        done = []
        for at in self._pings:
            if at > now or at in self._recorded:
                continue
            key = ping_entry_key(self._deployment, self._run, at)
            if at not in self._pinged:
                try:
                    self._store.get(key)
                except BlobMissing:
                    pass
                except StoreError as error:
                    # A store that refuses or does not answer says nothing yet, so the next tick
                    # reads again.
                    self._say(at, "read", error)
                    continue
                else:
                    self._recorded.add(at)
                    continue
                if not self._decided_by(at):
                    continue
                if self._jobs is not None:
                    # A late job pages here, as at a decision, and withholds no ping.
                    self._jobs.check(at)
                self._pinged[at] = ping_last(
                    self._dead_man, self._pages, self._record, at, "ping_only"
                )
            pinged = self._pinged[at]
            body = encode(
                PingEntry(
                    format=_FORMAT,
                    deployment=self._deployment,
                    run=self._run,
                    at=at,
                    writer=self._instance,
                    sent=pinged.sent,
                    failed=pinged.failed,
                    why=pinged.why,
                    recorded_at=self._now(),
                )
            )
            try:
                self._store.create(key, body, sha256_of(body))
            except KeyExists:
                # Another instance recorded it first, which serves the stop as well.
                pass
            except StoreError as error:
                self._say(at, "record", error)
                continue
            self._recorded.add(at)
            done.append(at)
        return done

    def _say(self, at: datetime, step: str, error: StoreError) -> None:
        """Write one `MONITORING` line naming an entry whose record the store would not read or
        take, once for each step and error type, since the stall alarm does not say why."""
        name = type(error).__name__
        if (at, step, name) in self._said:
            return
        self._said.add((at, step, name))
        said = {"ping_only": at.isoformat(), "record": f"not {step}", "why": name}
        self._record("MONITORING " + json.dumps(said, sort_keys=True))

    def _decided_by(self, at: datetime) -> bool:
        """Whether every decision at or before `at` holds monitoring's result, reading only those
        not yet known to. A store that does not answer reads as not yet."""
        for decision in self._decisions:
            if decision > at or decision in self._decided:
                continue
            key = result_key(self._deployment, self._run, decision, MONITORING_STAGE)
            try:
                if not self._storage.exists(key):
                    return False
            except Halt:
                return False
            self._decided.add(decision)
        return True
