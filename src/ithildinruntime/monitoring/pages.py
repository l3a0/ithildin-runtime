"""A page monitoring owes, claimed create-only before it is pushed, so two tries page once.

Rule 7 of design.md, `### Rule 7: monitoring tells the owner once`, asks for one
page per fault, whichever instance meets it and however often it restarts. The
pager in memory, `adapters.ntfy.Pager`, collapses repeats only within one
process. So each page here goes through three steps.

1. **Claim.** Monitoring creates a claim at a key that names the fault, not
   the decision that met it, holding the alarm it is about to push. Its own
   halt on a store outage names the 15-minute window its decision falls in, as
   that rule says. A key that
   already holds another claim means another try owns the page, and this one
   stays quiet. The claim's bytes name this instance, the time and a random
   attempt, so no other call's claim reads as this one's, and a try of this
   call whose answer was lost and that landed does. An instance also remembers
   each claim it has settled, and asks the store about it no more.
2. **Push.** The alarm goes to the channel. A claim the store would not take,
   for any reason but an existing key, still pushes, and its reason says another
   instance, or this one after a restart, may page it too and names the broker's
   console. That push, where the channel takes it, writes a `MONITORING` line
   naming the key.
3. **Record the push.** A sent record beside the claim says the push went. A
   push the channel refused leaves no sent record, and the page is owed. Every
   channel `Pages` takes has `push`, which posts whatever a cause's interval,
   because the claim has already decided the page is due and a channel that
   collapses repeats would hold it, and a held page would read as sent.

`resend` finds each claim with no sent record older than `CLAIM_LIMIT` and
pushes it again, which is how a monitoring killed between its claim and its
push still pages. It skips a page this instance saw go. It can repeat a page,
rarely, across a restart or another instance, or where a claim's push stalls
past `CLAIM_LIMIT`, and within a run never drops one, a repeat being the
cheaper failure. A run's own page still owed when the run ends is pushed again
by no later run, which #277 builds, while a flag's page or a page under `load/` is.
While a page is owed, `owed` says so, `unlisted` names a prefix the store
would not list as monitoring started, and `refused_unclaimed` says when a
push with no claim behind it was last refused, which a file in monitoring's
own state directory keeps across a restart. Each holds the dead-man ping
back, as `monitoring/ping.py` says.
"""

from __future__ import annotations

import json
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol, runtime_checkable

from ithildinruntime.core import (
    Alarm,
    Alerts,
    BlobStore,
    Clears,
    CodecError,
    Halt,
    Storage,
    StoreError,
    decode,
    encode,
)

from .alarms import CLAIM_UNREAD, STEPS
from .ping import unreadable

__all__ = [
    "NOT_KEPT",
    "CLAIM_LIMIT",
    "PAGE_FORMAT",
    "PageClaim",
    "PageSent",
    "Paged",
    "Pages",
    "Pushes",
]

PAGE_FORMAT = 1
# How old a claim with no sent record is before an instance pushes it again.
CLAIM_LIMIT = timedelta(minutes=2)

# How a withheld ping's reason says a refused push's time lives only in memory, which the
# watch-silent page names too, so a restart is not taken on its word alone.
NOT_KEPT = "its time could not be kept across a restart"
_CLAIM = "claim.json"
_SENT = "sent.json"


@dataclass(frozen=True)
class PageClaim:
    """A page one instance is about to push: who claimed it, when, and the alarm whole."""

    format: int
    claimed_by: str
    claimed_at: datetime
    attempt: str
    cause: str
    reason: str
    section: str
    row: str
    first: str
    clears: str

    def alarm(self) -> Alarm:
        """The alarm whole, its kind's fixed step taken back from `alarms.STEPS` by its cause."""
        step = STEPS.get(self.cause.partition(":")[0], "")
        return Alarm(
            self.cause, self.reason, self.section, self.row, self.first, Clears(self.clears), step
        )


@dataclass(frozen=True)
class PageSent:
    """That a claimed page was pushed, by whom and when.

    A sent record the owner writes by hand, to free a claim monitoring cannot read, is
    empty, so every reader goes by whether one is listed and none decodes it.
    """

    format: int
    sent_by: str
    sent_at: datetime


class Paged(StrEnum):
    SENT = "sent"
    QUIET = "quiet"
    REFUSED = "refused"


@runtime_checkable
class Pushes(Alerts, Protocol):
    """An `Alerts` that also posts a page now, never held as a repeat, raising if it went nowhere.

    `Pages` needs it because its claim has already decided a page is due.
    """

    def push(self, alarm: Alarm) -> None: ...


class Pages:
    """Claims each page before it pushes it, and pushes again a claim left unsent."""

    def __init__(
        self,
        *,
        storage: Storage,
        store: BlobStore,
        alerts: Pushes,
        instance: str,
        now: Callable[[], datetime],
        limit: timedelta = CLAIM_LIMIT,
        recall: Callable[[], datetime | None] = lambda: None,
        remember: Callable[[datetime], None] = lambda at: None,
        record: Callable[[str], None] = lambda line: None,
    ) -> None:
        if not isinstance(alerts, Pushes):
            # One with no push would refuse every page and hold every one owed.
            raise TypeError(f"monitoring's pages need a channel with push, not {alerts!r}")
        self._storage = storage
        self._store = store
        self._alerts = alerts
        self._instance = instance
        self._now = now
        self._limit = limit
        self._record = record
        # Each claim whose push the channel refused, that monitoring cannot read, or that had
        # no sent record as monitoring started, and that no later push has sent.
        self._owed: set[str] = set()
        # Each prefix whose claims the store would not list as monitoring started, which the
        # next listing of it that succeeds clears.
        self._unlisted: set[str] = set()
        # Each claim this instance pushed or found another's, which it asks about no more.
        self._settled: set[str] = set()
        # Each claim whose page this instance pushed and saw go, whether or not its sent
        # record was written, so a listing that shows no sent record for it, or is older
        # than the push, neither holds it owed nor pushes it again.
        self._sent: set[str] = set()
        # Each claim this instance cannot read, which it has paged once.
        self._unreadable: set[str] = set()
        # When a push was last refused with no claim behind it to push again, which the
        # dead-man ping treats as a refusal the forwarder marked. `remember` keeps it where a
        # restart's `recall` reads it back. One that cannot be read back reads as now, and one
        # that cannot be written is lost by a restart within the hour, each named in the reason
        # where monitoring's own refusal is the later one.
        self._remember = remember
        # What the kept time's reader or writer met, which the ping's reason names.
        self._kept_fault: str | None = None
        try:
            self._refused_unclaimed: datetime | None = recall()
        except Exception as error:
            self._refused_unclaimed = now()
            self._kept_fault = (
                "monitoring's kept time of a refused push could not be read at its start, "
                f"{unreadable(error)}"
            )
        self._lock = threading.Lock()

    @property
    def refused_unclaimed(self) -> datetime | None:
        """When a push with no claim behind it was last refused, which nothing can push again."""
        with self._lock:
            return self._refused_unclaimed

    @property
    def refused_unclaimed_with_why(self) -> tuple[datetime | None, str | None]:
        """`refused_unclaimed` and `refused_unclaimed_why` read together, under one lock."""
        with self._lock:
            return self._refused_unclaimed, self._kept_fault

    @property
    def refused_unclaimed_why(self) -> str | None:
        """What to say of `refused_unclaimed` where its time is not a refusal's own, or `None`."""
        with self._lock:
            return self._kept_fault

    @property
    def owed(self) -> tuple[str, ...]:
        """Each claim whose push was refused, that cannot be read, or that had no sent record
        as monitoring started, and is not yet sent."""
        with self._lock:
            return tuple(sorted(self._owed))

    @property
    def unread(self) -> tuple[str, ...]:
        """Each owed claim that cannot be read, which only a person's sent record clears."""
        with self._lock:
            return tuple(sorted(self._unreadable))

    @property
    def unlisted(self) -> tuple[str, ...]:
        """Each prefix whose claims the store would not list as monitoring started."""
        with self._lock:
            return tuple(sorted(self._unlisted))

    @property
    def owed_with_unlisted(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """`owed` and `unlisted` read together, under one lock, so a sweep between two
        reads cannot move a claim from one to the other unseen."""
        with self._lock:
            return tuple(sorted(self._owed)), tuple(sorted(self._unlisted))

    def page(self, alarm: Alarm, claim: str) -> Paged:
        """Claim `alarm` at `claim`, a key ending `claim.json`, and push it if the claim is ours."""
        if not claim.endswith(f"/{_CLAIM}"):
            raise ValueError(f"a page's claim key ends /{_CLAIM}, not {claim}")
        with self._lock:
            if claim in self._settled:
                return Paged.QUIET
        record = PageClaim(
            format=PAGE_FORMAT,
            claimed_by=self._instance,
            claimed_at=self._now(),
            attempt=secrets.token_hex(8),
            cause=alarm.cause,
            reason=alarm.reason,
            section=alarm.section,
            row=alarm.row,
            first=alarm.first,
            clears=alarm.clears.value,
        )
        try:
            mine = self._storage.claim(claim, encode(record))
        except Exception as error:
            said = error.reason if isinstance(error, Halt) else type(error).__name__
            unclaimed = replace(
                alarm,
                reason=(
                    f"{alarm.reason}. Monitoring could not store its claim on this page, so "
                    "another instance, or this one after a restart, may page it too: "
                    f"{said}. Until the store answers, "
                    f"{self._storage.owner_step}"
                ),
            )
            pushed = self._push(unclaimed, None, unclaimed=True)
            # This instance pushes a page with no claim until one push goes, so a store that
            # will not take claims costs one page a key, not one at every try. The key is one this
            # instance saw go, so its sweep skips the key, whether this instance's claim
            # landed with its answer lost or another instance left one unsent there: this
            # push paged the fault the key names. A restart or another instance pushes it
            # again. A sweep's "Pushed again" page, for a claim that landed, points to
            # this journal line.
            if pushed is Paged.SENT:
                with self._lock:
                    self._settled.add(claim)
                    self._sent.add(claim)
                self._journal(
                    {
                        "page": claim,
                        "claim": "not confirmed",
                        "sent_record": "not confirmed",
                        "error": type(error).__name__,
                    }
                )
            return pushed
        with self._lock:
            self._settled.add(claim)
        if not mine:
            return Paged.QUIET
        return self._push(alarm, claim)

    def hold_unsent(self, prefix: str) -> None:
        """Hold owed each claim under `prefix` with no sent record, as monitoring starts.

        Which pages are owed lives in memory, so a restart would forget a refused page
        until the watch's sweep pushes it again, which waits for its claim's age. Each
        one held here withholds the ping until a sweep finds it sent or sends it. A
        listing the store will not give holds `prefix` as unlisted, which withholds the
        ping with a reason of its own until a listing of it succeeds.
        """
        try:
            keys = set(self._store.list(prefix, None))
        except StoreError:
            with self._lock:
                self._unlisted.add(prefix)
            return
        with self._lock:
            self._owed |= _unsent(keys)

    def resend(self, prefix: str) -> list[tuple[str, Paged]]:
        """Push again each claim under `prefix` older than the limit with no sent record."""
        with self._lock:
            # Taken before the listing, so a page owed while the store lists is never
            # compared with a listing older than it.
            held = {k for k in self._owed | self._unreadable if k.startswith(prefix)}
        keys = set(self._store.list(prefix, None))
        with self._lock:
            if prefix in self._unlisted:
                # The start could not hold these, so this listing does what it would have.
                self._unlisted.discard(prefix)
                # A page this instance saw go is left out, so a read while the loop below
                # reads the store does not see it owed.
                self._owed |= _unsent(keys) - self._sent
            # A claim gone from the listing, however it went, is owed no more, so the ping comes
            # back without a restart. No grant lets a role delete a claim, so to free one the owner
            # writes a sent record beside it, which the loop below reads the same way.
            gone = held - keys
            self._owed -= gone
            self._unreadable -= gone
        done = []
        for key in sorted(keys):
            if not key.endswith(f"/{_CLAIM}"):
                continue
            with self._lock:
                if _sent_of(key) in keys or key in self._sent:
                    # A page this instance saw go is not pushed again for want of its record.
                    self._owed.discard(key)
                    continue
            try:
                record = decode(self._store.get(key), PageClaim)
            except StoreError as error:
                # One key the store will not give hides none of the claims after it. Its
                # page may be another instance's that never went, so it is owed until read.
                with self._lock:
                    if key not in self._sent:
                        self._owed.add(key)
                self._journal({"page": key, "claim": "not read", "error": type(error).__name__})
                continue
            except CodecError:
                done.append((key, self._unread(key)))
                continue
            if self._now() - record.claimed_at < self._limit:
                continue
            again = replace(
                record.alarm(),
                reason=(
                    f"{record.reason}. Pushed again: {record.claimed_by} claimed this page at "
                    f"{record.claimed_at:%Y-%m-%dT%H:%M:%S}Z and recorded no push. A "
                    f"MONITORING line naming {key} with a sent record not confirmed means "
                    "the first push went"
                ),
            )
            done.append((key, self._push(again, key)))
        return done

    def _unread(self, key: str) -> Paged:
        """Page once that a claim cannot be read, and hold it owed, so the ping is withheld.

        Its page may never have gone, and nothing here can push it again. A person
        reads the claim and pages by hand what it held, the owner writes an empty sent
        record beside it, and the next sweep that lists that record owes it no more.
        """
        with self._lock:
            self._owed.add(key)
            if key in self._unreadable:
                return Paged.QUIET
        alarm = CLAIM_UNREAD(
            f"monitoring cannot read its claim {key}, so the page it held may never have gone "
            "and the dead-man ping is withheld until a person reads it and pages what it held, "
            "and the owner writes an empty sent record beside it. A claim written by another "
            "release's format reads this way too"
        )
        paged = self._push(alarm, None)
        if paged is Paged.SENT:
            # Only a page that went is not tried again, so a refused one goes at the next sweep.
            with self._lock:
                self._unreadable.add(key)
        return paged

    def _keep_refused(self, at: datetime) -> None:
        """Keep `at` as the latest refused push with no claim, under the caller's lock.

        Two threads that both meet a refusal keep only the later time. One at the same
        instant as the time held is kept again, so it is written and its reason replaces
        the one held, such as a kept time that could not be read at start. The time and
        what to say of it change together, so a reader never pairs one refusal with
        another's.
        """
        if not _later(self._refused_unclaimed, at):
            return
        fault = None
        try:
            self._remember(at)
        except Exception as error:
            # Kept in memory still, so this instance withholds, and its reason says a
            # restart before the hour ends would not.
            fault = (
                f"a push of monitoring's own was refused at {at:%Y-%m-%dT%H:%M:%S}Z, "
                f"and {NOT_KEPT}: {type(error).__name__}"
            )
        self._refused_unclaimed, self._kept_fault = at, fault

    def _push(self, alarm: Alarm, claim: str | None, unclaimed: bool = False) -> Paged:
        # A channel that collapses repeats, as `adapters.ntfy.NtfyAlerts` does, would hold a page
        # the claim has let through, and the sent record would name a post that never happened.
        # So every channel `Pages` takes has `push`, which posts whatever its interval.
        try:
            self._alerts.push(alarm)
        except Exception:
            at = self._now()
            with self._lock:
                if claim is not None:
                    self._owed.add(claim)
                elif unclaimed:
                    # Only a page no claim can push again. An unreadable claim's page goes at
                    # the next sweep, and its claim is owed meanwhile.
                    self._keep_refused(at)
            return Paged.REFUSED
        if claim is None:
            return Paged.SENT
        with self._lock:
            self._owed.discard(claim)
            self._sent.add(claim)
        sent = PageSent(format=PAGE_FORMAT, sent_by=self._instance, sent_at=self._now())
        try:
            self._storage.claim(_sent_of(claim), encode(sent))
        except Exception as error:
            # The page went, and this instance pushes it no more. With no sent record a
            # restart's or another instance's sweep pushes it again, a repeat, so the
            # journal says the record is not confirmed.
            # An answer that timed out may still have landed, so it is not confirmed.
            self._journal(
                {"page": claim, "sent_record": "not confirmed", "error": type(error).__name__}
            )
        return Paged.SENT

    def _journal(self, said: dict[str, str]) -> None:
        """One `MONITORING` line, whose failure undoes nothing a push did."""
        try:
            self._record("MONITORING " + json.dumps(said, sort_keys=True))
        except Exception:
            pass


def _later(held: datetime | None, at: datetime) -> bool:
    return held is None or at >= held


def _unsent(keys: set[str]) -> set[str]:
    """Each claim among `keys` with no sent record beside it."""
    return {k for k in keys if k.endswith(f"/{_CLAIM}") and _sent_of(k) not in keys}


def _sent_of(claim: str) -> str:
    return claim[: -len(_CLAIM)] + _SENT
