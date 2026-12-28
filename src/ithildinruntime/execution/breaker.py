"""The order path's two breakers, the broker's and the store's, as #511 builds them.

A broker or a store that stops answering should stop being called for new work,
rather than have each decision wait out every timeout. docs/design.md's
subsections from `#### Timeouts and breakers: which dependencies get a limit and
a breaker` to `#### Timeouts and breakers: how a breaker closes and its halt
releases` give the rules, and this module builds them in six parts.

1. **A count of failures in a row, in this process.** `FAILURES` calls in a row
   with no usable answer open a breaker. The broker's counts each call through
   `counted`, which wraps the builder each stage gets, so paper's read of its
   key is a broker call too. The store's counts each call once, where the
   retries of `Tries` or `core.Storage` give up, and a `Conflict` counts
   nowhere, since two instances write one journal all day. Neither do the
   lone-leg check's calls. `failed` says which answers count. A call that passes
   while a breaker is open closes nothing. A call any of whose requests the
   request budget, `core.budget`, held back is not recorded, so it counts
   nowhere and clears nothing, and a flood the budget absorbs opens no breaker.
   A paged read whose first page the broker answered is not recorded either,
   which leaves the breaker as it was. A refusal of new work comes before any
   call, so it takes no token from the budget.
2. **A page at each opening**, `BREAKER_OPEN`, which leaves by the forwarder.
3. **A refusal of new work, as a `Halt`.** `Breakers.check` runs where a
   decision would start new work: recover, the send stage once its claim is
   its own, and a sync pass. While a breaker is open it raises `Refused`, which
   no retry loop retries and which the stage stores as its result, so both
   instances and a restart read it. The store's is a `StoreRefused`, an
   `Outage`, so the send stage reads no loss on it, apart from a refusal on a
   broken count whose own read of the store answered, which is a plain
   `Refused`. `refusing` is the last check before each `sending` entry, which
   keeps only its reason. A cancel, the kill switch, a takeover,
   execution's start and the read after the close never meet a refusal.
4. **One probe each `HOLD` seconds.** Once the hold has passed, the first check
   makes one read of the dependency. A success releases the breaker where it
   may, and any probe that leaves it open holds it for another hold.
5. **A release recorded before the work goes on.** A release is a
   `breaker_release` journal entry whose `count` is worked out from the view it
   lands on, viewed and decided again after another writer takes its number. A
   retry after a record that failed closes only on an entry equal to its
   own in every field and written by its own journal's writer, so another
   instance's entry of the same count is never taken for it. Every entry
   counts, a second entry of one key included, which pages once. A record
   that fails leaves the breaker open.
6. **A hold past the count.** Each refused decision of recover or the send
   stage asks `core.holds` about the breaker's own cause, so live, whose caps
   set `release_needs_blob`, holds an opening at the first decision it
   refuses. An opening no such decision meets holds nothing: one met only by
   a later order of a plan, a sync pass, a cancel, the kill switch or the read
   after the close, or one whose process ends first. Past `RELEASES`
   releases in a session, or where the releases cannot be read, the hold
   applies whatever the caps' `holding_causes` says. A release that follows a
   hold, or that is past the count, names an earlier `clear` of the breaker's
   own hold that no other release named, so one clear allows one release. A
   release that breaks this holds as an unreadable count does, and each
   refusal until the breaker closes says so, with the type part 3 gives.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Protocol, runtime_checkable

from ithildinruntime.core import (
    AccountSettings,
    Ack,
    Alarm,
    BlobRef,
    Broker,
    BrokerUnavailable,
    CashRead,
    Clock,
    ClockRead,
    FillsRead,
    FoundOrder,
    Halt,
    OrderIntent,
    OrdersRead,
    Outage,
    PositionsRead,
    RecordsRead,
    StoreError,
    account_halt_key,
    code_of,
    error_name,
    firing_of,
)
from ithildinruntime.core.broker_step import NO_SITE
from ithildinruntime.core.budget import HeldBack, forget, held_back
from ithildinruntime.core.switch import pull_step
from ithildinruntime.journal import (
    BREAKERS,
    BreakerReleaseEntry,
    ClearEntry,
    NumberTaken,
    View,
)

from .alarms import BREAKER_OPEN, BREAKER_TWICE
from .holds import COMPONENT, LOST_ENTRY

__all__ = [
    "CAUSES",
    "FAILURES",
    "HOLD",
    "RELEASES",
    "Breaker",
    "Breakers",
    "KeyFailed",
    "Ledger",
    "Refused",
    "StoreRefused",
    "failed",
]

BROKER, STORE = BREAKERS
# Failed calls in a row, in one process, that open a breaker.
FAILURES = 3
# Seconds a breaker refuses before its probe, and between two probes.
HOLD = 60.0
# Releases a breaker has in one session before its next opening holds the account. Live's caps
# set `release_needs_blob`, so there an opening holds the account at the first decision whose
# recover or send stage it refuses.
RELEASES = 2
# The step that cancels a working order while the store is down, which no command can journal.
CANCEL_STEP = "cancel in the broker's own interface"
# The cause word each breaker's hold names, which `core.holds` reads.
CAUSES = {BROKER: "broker_breaker", STORE: "store_breaker"}
_DEPENDENCY = {BROKER: "the broker", STORE: "the store that holds the lease and the journal"}
# How many views one release is tried on, since another writer can take each number.
_VIEWS = 4
# The errors a `BrokerUnavailable` can name that are answers refusing the request, which count
# nowhere: Alpaca's 401, 4xx and redirect, the two names a 4xx takes on the settings read, and
# the simulated broker's store answering.
_ANSWERS = frozenset(
    {
        "Unauthorized",
        "Refused",
        "ConfigurationRefused",
        "WhitelistRefused",
        "Redirected",
        "Conflict",
        "KeyExists",
        "StaleTag",
        "BlobMissing",
    }
)
# The simulated broker's word for its log taken by other writers 100 times in a row.
_CONTENDED = "contended_log"
# The error a read the request budget held back raises under, which reached no broker.
_HELD_BACK = HeldBack.__name__


class Refused(Halt):
    """A breaker refused new work. `breaker` names it, one of `BREAKERS`."""

    def __init__(self, breaker: str, reason: str) -> None:
        super().__init__(reason)
        self.breaker = breaker


class StoreRefused(Refused, Outage):
    """The store's breaker refused, which a caller reads as it reads an outage: no loss is read."""


class KeyFailed(Halt):
    """Paper's read of its broker key failed, which is a failed call of the broker."""


def failed(error: BaseException) -> str | None:
    """Why a broker call that raised `error` had no usable answer, or `None` where it answered.

    No answer by its deadline, a refused connection, a key read that fails, a
    429, a 5xx and an answer that cannot be read count. An answer that refuses
    the request does not: a 401, a 403, a 404, a 422, a redirect, the store's
    `KeyExists`, `StaleTag`, `BlobMissing` or `Conflict` under the simulated
    broker's log, and that log contended 100 times in a row. Any other error is
    no answer about the service, and counts nowhere, and so is a request the
    request budget held back, which never reached the broker.
    """
    if isinstance(error, KeyFailed):
        return "the broker key's read failed"
    if isinstance(error, BrokerUnavailable):
        if error.call == _CONTENDED or error.error in _ANSWERS or error.error == _HELD_BACK:
            return None
        return str(error)
    return None


class Breaker:
    """One breaker's state in this process: its failures in a row, and whether it is open.

    `opened` is told of each opening outside the lock. `opened_at` is the
    first opening since the breaker's last release in this process, in UTC.
    A failed probe opens it again without moving `opened_at`.
    """

    def __init__(self, name: str, clock: Clock, opened: Callable[[Breaker], None]) -> None:
        self.name = name
        self._clock = clock
        self._opened = opened
        self._lock = threading.Lock()
        # Held from the check of whether a probe is due through its release, so two callers in
        # one process, such as a sync pass and the send stage, make one probe and one release.
        self.checking = threading.Lock()
        self._failures: list[str] = []
        self._since: float | None = None
        self.opened_at: datetime | None = None
        # Whether this opening has held the account, so its release names a clear.
        self.held = False
        # The release whose record failed, which a retry recognises by every field, so an entry
        # another instance wrote under the same count is never taken for it.
        self.pending: BreakerReleaseEntry | None = None
        # Why its probe found its releases break the count, which stays so until it closes.
        self.broken: str | None = None

    @property
    def open(self) -> bool:
        with self._lock:
            return self._since is not None

    def due(self) -> bool:
        """Whether the breaker is open and its hold has passed, so a probe may go."""
        with self._lock:
            since = self._since
        return since is not None and self._clock.monotonic() - since >= HOLD

    def failures(self) -> str:
        """The failures that opened it, oldest first."""
        with self._lock:
            return "; ".join(self._failures)

    def record(self, failure: str | None) -> None:
        """Count one call: `None` for an answer, or why it had none."""
        with self._lock:
            if self._since is not None:
                # A call that passes while it is open reports and closes nothing.
                return
            if failure is None:
                self._failures.clear()
                return
            self._failures = [*self._failures, failure][-FAILURES:]
            if len(self._failures) < FAILURES:
                return
            self._since = self._clock.monotonic()
        # It opens only from closed, where `close` left no `opened_at`.
        self.opened_at = _now(self._clock)
        self._opened(self)

    def reopen(self) -> None:
        """A probe failed, or answered with the breaker still open, so it holds again from now.

        The failures that opened it stay as they were, so its refusal reads the
        same at each decision of the opening and monitoring pages it once.
        """
        with self._lock:
            self._since = self._clock.monotonic()

    def close(self) -> None:
        """Its release is recorded, so it counts afresh."""
        with self._lock:
            self._failures = []
            self._since = None
        self.opened_at = None
        self.held = False
        self.pending = None
        self.broken = None


def _now(clock: Clock) -> datetime | None:
    # The history clock has no time on a thread that has waited for no decision.
    try:
        return clock.now()
    except Exception:
        return None


class Ledger(Protocol):
    """What a check reads and writes, which `Account` gives for one stage's call."""

    def view(self, once: bool) -> View:
        """The journal, raising `Halt` or `StoreError` where it cannot be read."""
        ...

    @property
    def writer(self) -> str:
        """The writer this process's journal records as."""
        ...

    def append(self, view: View, entry: BreakerReleaseEntry) -> None:
        """Journal `entry` on `view`, raising `NumberTaken`, `Halt` or `StoreError`."""
        ...

    def hold(
        self,
        cause: str,
        at: datetime,
        reason: str,
        force: str | None,
        once: bool,
        lost: str | None = None,
    ) -> tuple[bool, str]:
        """Hold the account through `holds.held`: whether it is held, and the words.

        `lost`, where given, is the step a hold S3 did not store pages in place
        of pulling the kill switch at once, as with the store down.
        """
        ...

    def probe_store(self) -> None:
        """One read of the store, raising where it had no answer."""
        ...

    def holding(self, cause: str) -> bool:
        """Whether the caps hold the account on a fault of `cause`, writing nothing.

        Caps that cannot be read, or are missing, hold, as `core.holds` says.
        """
        ...


class Breakers:
    """The broker's and the store's breakers of one execution process.

    `deployment` and `run` name the session whose releases are counted, and
    `decisions` the plan's decision times, whose holds a release's clear names.
    `alarm` sends a page. `owner_step` is the step each opening's page gives,
    and `cancel_step` the cancel a person makes while the store is down, which
    the page of a store-breaker hold S3 did not store gives.
    """

    def __init__(
        self,
        clock: Clock,
        *,
        account: str,
        deployment: str,
        run: str,
        decisions: Iterable[datetime],
        alarm: Callable[[Alarm], object],
        owner_step: str,
        cancel_step: str,
    ) -> None:
        self._clock = clock
        self._account = account
        self._deployment = deployment
        self._run = run
        self._decisions = tuple(decisions)
        self._alarm = alarm
        self._owner_step = owner_step
        self._cancel_step = cancel_step
        self._twice: set[tuple[str, str, str, int]] = set()
        self.broker = Breaker(BROKER, clock, self._paged)
        self.store = Breaker(STORE, clock, self._paged)

    def counted(
        self, brokers: Callable[[datetime], Broker] | Halt
    ) -> Callable[[datetime], Broker] | Halt:
        """`brokers`, each broker it builds counted by the broker's breaker, its build included."""
        if isinstance(brokers, Halt):
            return brokers
        if hasattr(brokers, "drilled"):
            return _CountedDrilled(brokers, self.broker)
        return _Counted(brokers, self.broker)

    def refusing(self) -> None:
        """Raise `Refused` while either breaker is open, with no probe, as `sending` checks."""
        for breaker in (self.store, self.broker):
            if breaker.open:
                said = f"{self._opening(breaker)}. No new order goes out"
                if breaker.broken is not None:
                    # The same words as `check` gives, so monitoring pages them once.
                    said = self._reason(breaker, None, breaker.broken, broken=True)
                # `sending` keeps only the reason, so the type is the breaker's own.
                raise _refusal(breaker, said)

    def check(
        self,
        at: datetime,
        ledger: Ledger,
        probe: Callable[[], object],
        *,
        hold: bool,
    ) -> None:
        """Refuse new work at the decision `at` while a breaker is open, probing once it is due.

        `probe` makes one read of the broker. `hold` is whether a refusal asks
        whether the account holds, as recover and the send stage do and a sync
        pass does not.
        """
        for breaker in (self.store, self.broker):
            if not breaker.open:
                continue
            with breaker.checking:
                # Another caller in this process may have probed and released it meanwhile.
                if not breaker.open:
                    continue
                why = None
                if breaker.due():
                    try:
                        if breaker is self.store:
                            ledger.probe_store()
                        else:
                            probe()
                    except Exception:
                        breaker.reopen()
                    else:
                        try:
                            why = self._release(breaker, ledger)
                        except _BrokenCount as broken:
                            # The probe answered and the breaker stays open, so it holds
                            # again before its next probe.
                            breaker.reopen()
                            breaker.broken = broken.reason
                        else:
                            if why is None:
                                continue
                            breaker.reopen()
                # A broken count stays broken until the breaker closes, so every refusal of the
                # opening says so.
                if breaker.broken is not None:
                    raise self._refused(
                        breaker,
                        at,
                        ledger,
                        hold=hold,
                        why=breaker.broken,
                        broken=True,
                    )
                raise self._refused(breaker, at, ledger, hold=hold, why=why)

    # The release

    def _release(self, breaker: Breaker, ledger: Ledger) -> str | None:
        """Record the release and close, or say why the breaker stays open."""
        for _ in range(_VIEWS):
            try:
                view = ledger.view(False)
            except (Halt, StoreError) as error:
                return (
                    f"Its probe answered, and its releases could not be read ({_named(error)}), "
                    "which counts as past the count"
                )
            own = self._own(breaker.name, view)
            self._paged_twice(view)
            try:
                _checked(view, own)
            except Halt as halt:
                raise _BrokenCount(halt.reason) from None
            if breaker.pending is not None and any(
                e == breaker.pending and view.breaker_writers.get(n) == ledger.writer
                for n, e in own
            ):
                breaker.close()
                return None
            used = len(own)
            if not breaker.held and used < RELEASES and ledger.holding(CAUSES[breaker.name]):
                # Live, and any caps that hold the cause, hold at the first decision refused.
                # An opening no decision met before its hold passed has written no hold yet, so
                # it stays open until a decision's check writes one and a person clears it.
                return (
                    "Its probe answered, and the caps hold the account at the first decision it "
                    "refuses, so it stays open until a decision holds the account and a person "
                    "clears the hold"
                )
            clear = None
            if breaker.held or used >= RELEASES:
                clear = self._clear(view, CAUSES[breaker.name])
                if clear is None:
                    return (
                        "Its probe answered, and it waits for `ithildin halt clear` of its hold, "
                        "which allows one more release"
                    )
            if breaker.opened_at is None:
                # The history clock gave no time at the opening, so a retry keeps this one.
                breaker.opened_at = self._clock.now()
            entry = BreakerReleaseEntry(
                breaker=breaker.name,
                deployment=self._deployment,
                run=self._run,
                count=used + 1,
                opened_at=breaker.opened_at,
                clear=clear,
                reason=_words(
                    f"{_DEPENDENCY[breaker.name]} failed {FAILURES} times in a row, last with "
                    f"{breaker.failures()}, and a read answered"
                ),
            )
            try:
                ledger.append(view, entry)
            except NumberTaken:
                continue
            except (Halt, StoreError) as error:
                breaker.pending = entry
                return f"Its probe answered, and its release was not stored ({_named(error)})"
            breaker.close()
            return None
        return (
            f"Its probe answered, and each of {_VIEWS} numbers its release was tried at was taken"
        )

    def _own(self, name: str, view: View) -> list[tuple[int, BreakerReleaseEntry]]:
        """Each release of the breaker `name` in this session, by its number, oldest first."""
        return sorted(
            (n, e)
            for n, e in view.breaker_releases.items()
            if e.breaker == name and e.deployment == self._deployment and e.run == self._run
        )

    def _paged_twice(self, view: View) -> None:
        """Page once for each key the journal holds two releases of."""
        seen: set[tuple[str, str, str, int]] = set()
        for _, entry in sorted(view.breaker_releases.items()):
            if entry.deployment != self._deployment or entry.run != self._run:
                # An earlier session's pair paged in its own session.
                continue
            key = (entry.breaker, entry.deployment, entry.run, entry.count)
            if key in seen and key not in self._twice:
                self._twice.add(key)
                self._alarm(
                    BREAKER_TWICE(
                        f"the journal holds two breaker_release entries of the {key[0]} breaker "
                        f"under the count {key[3]} in {key[1]}'s run {key[2]}, which count as two "
                        "releases, so a writer skipped its check of the journal",
                        scope=f"{key[0]}:{key[1]}:{key[2]}:{key[3]}",
                    )
                )
            seen.add(key)

    def _clear(self, view: View, cause: str) -> int | None:
        """The number of the first `clear` of this breaker's own hold that no release named."""
        named = {e.clear for e in view.breaker_releases.values() if e.clear is not None}
        firings = self._firings(cause)
        for number, record in sorted(view.persons.items()):
            if isinstance(record, ClearEntry) and number not in named:
                if _ours(record.firing, cause, firings):
                    return number
        return None

    def _firings(self, cause: str) -> frozenset[str]:
        """The firing of each hold this breaker could write in this run, one per decision."""
        found = set()
        for at in self._decisions:
            firing = firing_of(
                account_halt_key(self._account, COMPONENT, cause, at, 1), self._account
            )
            if firing is not None:
                found.add(firing)
        return frozenset(found)

    # The refusal

    def _refused(
        self,
        breaker: Breaker,
        at: datetime,
        ledger: Ledger,
        *,
        hold: bool,
        why: str | None,
        broken: bool = False,
    ) -> Refused:
        """The refusal, after asking whether the account holds where `hold` says to.

        A `broken` count, which the journal's releases break, holds as an
        unreadable count does. Its refusal is a plain `Refused` on the broker's
        breaker, and on the
        store's breaker where this call's own read of the store answers, so the
        send stage still reads the day's loss, and a `StoreRefused` where the
        store fails that read, so no stage reads a loss from a store that is down.
        """
        store = breaker is self.store
        try:
            # The store's breaker reads once, since its store just failed. The broker's retries
            # as every journal read does, so one store error does not count as past the count.
            used: int | None = len(self._own(breaker.name, ledger.view(store)))
            down = False
        except StoreError:
            used, down = None, store
        except Halt:
            # A journal entry that halts the read came from a store that answered.
            used, down = None, False
        if hold and not breaker.held:
            force = None
            if broken:
                force = (
                    f"a release the journal holds breaks the {breaker.name} breaker's count, so no "
                    "clear lifts that breaker in this process"
                )
            elif used is None:
                force = f"the {breaker.name} breaker's releases this session cannot be read"
            elif used >= RELEASES:
                force = f"the {breaker.name} breaker has used its {RELEASES} releases this session"
            # The hold stores the reason as it reads once held.
            reason = self._reason(breaker, used, why, holding=True, broken=broken)
            # Only the page of a hold S3 did not store gives a step, this in place of a pull at
            # once, which the store that is down would refuse.
            lost = self._store_step() if store else None
            breaker.held, _ = ledger.hold(CAUSES[breaker.name], at, reason, force, store, lost)
        said = self._reason(breaker, used, why, broken=broken)
        # A refusal like any other, so a sync pass counts it as finished and pages nothing.
        return Refused(breaker.name, said) if broken and not down else _refusal(breaker, said)

    def _reason(
        self,
        breaker: Breaker,
        used: int | None,
        why: str | None,
        *,
        holding: bool = False,
        broken: bool = False,
    ) -> str:
        """The refusal's reason, the same at each decision apart from its times and numbers.

        A held account's reason gives no count of releases left, since on live,
        whose caps hold every opening, none is. A broken count's gives neither a
        count nor a hold, since the breaking release's own words say what broke the count
        and a clear can lift the hold while the count stays broken.
        """
        said = self._opening(breaker)
        if why is not None:
            said = f"{said}. {why[:1].upper()}{why[1:]}"
        if broken:
            return f"{said}. {_BROKEN_STEP}"
        held = breaker.held or holding
        if used is None:
            said = (
                f"{said}. Its releases this session cannot be read, which counts as past its "
                f"count of {RELEASES}"
            )
        elif held:
            said = f"{said}. It has used {used} releases this session"
        else:
            said = f"{said}. It has used {used} of the session's {RELEASES} releases"
        if held:
            said = f"{said}, and the account is held until a person clears it"
        elif used is None or used + 1 >= RELEASES:
            said = f"{said}, and its next opening holds the account"
        else:
            said = f"{said}, and its next opening holds the account only where the caps hold it"
        return said

    def _store_step(self) -> str:
        """What a person does while the store is down, which no `ithildin` command can do yet.

        The held page that carries it quotes the store's own error, which gives
        the owner's step. A pull is a write to the store, so it waits until the
        store reads again.
        """
        # Shadow's cancel step is the no-site words the store's deadline error already gives.
        cancel = "" if self._cancel_step == NO_SITE else f": {self._cancel_step}"
        return (
            f". While the store is down no cancel can be journaled, so none is sent{cancel}. "
            "Once `ithildin status` can read the store again, before "
            f"execution's next decision, pull the account's kill switch with "
            f"{pull_step(self._account, LOST_ENTRY)}, and clear that entry once `ithildin status` "
            "shows the hold stored"
        )

    def _opening(self, breaker: Breaker) -> str:
        return (
            f"the {breaker.name} breaker is open: {_DEPENDENCY[breaker.name]} failed "
            f"{FAILURES} times in a row, last with {breaker.failures()}"
        )

    def _paged(self, breaker: Breaker) -> None:
        reason = (
            f"{self._opening(breaker)}. Execution starts no new work that calls it, and reads it "
            f"once each {HOLD:.0f} seconds until it answers"
        )
        if breaker is self.store:
            reason = (
                f"{reason}. While the store is down no cancel can be journaled, so none is sent, "
                "and a pull of the kill switch waits until the store answers, since it writes "
                "to the store"
            )
        else:
            reason = f"{reason}, while every cancel and the kill switch still call it"
        self._alarm(
            BREAKER_OPEN(f"{reason}. The owner's step: {self._owner_step}", scope=breaker.name)
        )


# What every refusal on a broken count ends with, the person's step included.
_BROKEN_STEP = (
    "No clear releases this process's breaker while that release stays in the journal. The "
    "person's step: file the fault of the writer that journaled the release"
)


class _BrokenCount(Exception):
    """The journal's releases break the count, which the refusal names and holds on."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _refusal(breaker: Breaker, reason: str) -> Refused:
    if breaker.name == STORE:
        return StoreRefused(breaker.name, reason)
    return Refused(breaker.name, reason)


def _checked(view: View, own: list[tuple[int, BreakerReleaseEntry]]) -> None:
    """Halt where a release past the count, or one that names a clear, names no clear of its own.

    Each must name an earlier `clear` entry of the breaker's own hold that no
    other release named.
    """
    used: set[int] = set()
    for number, entry in sorted(view.breaker_releases.items()):
        if entry.clear is None:
            continue
        mine = (number, entry) in own
        record = view.persons.get(entry.clear)
        fault = None
        if entry.clear >= number or not isinstance(record, ClearEntry):
            fault = f"names entry {entry.clear}, which is no earlier clear"
        elif not _ours(record.firing, CAUSES[entry.breaker], frozenset()):
            fault = f"names the clear {entry.clear} of {record.firing}, no hold of its breaker's"
        elif entry.clear in used:
            fault = f"names the clear {entry.clear}, which an earlier release named"
        used.add(entry.clear)
        if fault is not None and mine:
            raise Halt(f"the {entry.breaker} breaker's release at entry {number} {fault}")
    for count, (number, entry) in enumerate(own, start=1):
        if count > RELEASES and entry.clear is None:
            raise Halt(
                f"the {entry.breaker} breaker's release at entry {number} is past the session's "
                f"{RELEASES} releases and names no clear"
            )


def _ours(firing: str, cause: str, firings: frozenset[str]) -> bool:
    if firings:
        return firing in firings
    return firing.startswith(f"{COMPONENT}-{cause}-")


def _named(error: BaseException) -> str:
    if isinstance(error, Halt):
        return error.reason
    if isinstance(error, StoreError):
        return code_of(error)
    if isinstance(error, BrokerUnavailable):
        return str(error)
    return error_name(error)


def _words(reason: str) -> str:
    # A release's reason is bounded, and failures can name long keys.
    return reason if len(reason) <= 400 else f"{reason[:397]}..."


class _Counted:
    """A builder of brokers whose every call, and its build, the broker's breaker counts."""

    def __init__(self, brokers: Callable[[datetime], Broker], breaker: Breaker) -> None:
        self._brokers = brokers
        self._breaker = breaker

    @property
    def inner(self) -> Callable[[datetime], Broker]:
        """The builder it counts the brokers of."""
        return self._brokers

    def __call__(self, at: datetime) -> Broker:
        return _CountedBroker(self._built(lambda: self._brokers(at)), self._breaker)

    def _built[R](self, build: Callable[[], R]) -> R:
        try:
            return build()
        except Exception as error:
            if (failure := failed(error)) is not None:
                self._breaker.record(failure)
            raise


class _CountedDrilled(_Counted):
    """`_Counted` over shadow's builder, which names the faults blob that shaped each broker."""

    def drilled(self, at: datetime) -> tuple[Broker, BlobRef | None]:
        broker, ref = self._built(lambda: self._brokers.drilled(at))  # type: ignore[attr-defined]
        return _CountedBroker(broker, self._breaker), ref


@runtime_checkable
class Failing(Protocol):
    """A broker that says why its last call that returned had no usable answer, as Alpaca's does."""

    def failure(self) -> str | None: ...


class _CountedBroker:
    """A broker whose every call the breaker counts, as `failed` and the adapter's `failure` say."""

    def __init__(self, broker: Broker, breaker: Breaker) -> None:
        self._inner = broker
        self._breaker = breaker

    @property
    def inner(self) -> Broker:
        """The broker it counts the calls of."""
        return self._inner

    @property
    def alias(self) -> str:
        return self._inner.alias

    def _call[R](self, call: Callable[[], R]) -> R:
        # What the budget held back is read from this call alone, whatever the broker.
        forget()
        try:
            answer = call()
        except Exception as error:
            if (failure := failed(error)) is not None:
                self._breaker.record(failure)
            raise
        if held_back() is not None:
            # The budget held a request of the call back, which says nothing about the broker.
            return answer
        self._breaker.record(self._inner.failure() if isinstance(self._inner, Failing) else None)
        return answer

    def submit(self, intent: OrderIntent) -> Ack:
        return self._call(lambda: self._inner.submit(intent))

    def find_order(self, intent: OrderIntent, since: datetime, mapped: object) -> FoundOrder:
        return self._call(lambda: self._inner.find_order(intent, since, mapped))

    def orders(self, since: datetime) -> OrdersRead:
        return self._call(lambda: self._inner.orders(since))

    def lookup(self, broker_order_id: str) -> Ack:
        return self._call(lambda: self._inner.lookup(broker_order_id))

    def fills(self, since: datetime) -> FillsRead:
        return self._call(lambda: self._inner.fills(since))

    def positions(self) -> PositionsRead:
        return self._call(self._inner.positions)

    def open_orders(self) -> OrdersRead:
        return self._call(self._inner.open_orders)

    def account(self) -> CashRead:
        return self._call(self._inner.account)

    def settings(self, account: CashRead, *, whitelist: bool = True) -> AccountSettings:
        return self._call(lambda: self._inner.settings(account, whitelist=whitelist))

    def activities(self, since: datetime) -> RecordsRead:
        return self._call(lambda: self._inner.activities(since))

    def cancel(self, broker_order_id: str) -> Ack:
        return self._call(lambda: self._inner.cancel(broker_order_id))

    def clock(self) -> ClockRead:
        # A read with no answer counts, as any call's does. A read the broker answered counts as
        # an answer, however far its time is from the platform's, since a skewed clock says
        # nothing of whether the broker answers.
        return self._call(self._inner.clock)
