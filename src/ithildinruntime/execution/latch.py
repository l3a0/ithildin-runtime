"""The loss stop's latch for one account: its firing, its completion, and its state.

docs/architecture/06-runtime.md's `#### What happens when the stop fires` gives
the rules. A firing is kept three ways, and each alone reads as fired.

1. In this process's memory, from before any write until the journal holds it.
2. In the journal, as a `stop_fired` entry or as a `verdict` that read the
   day's loss past its stop, which `journal.stop` folds.
3. As the blob at `accounts/<account>/stop.json`, which
   `core.Storage.hold_create` writes and holds through an outage, so the
   receive loop keeps the process alive until S3 stores it.

`complete` writes whichever part is missing, at the order path's settle before
each send, hold, ask and loss, and at the worker's last settle. It
deletes nothing, since no worker deletes, and writes no clear. Only the
`ithildin stop clear` command in `runtime.ithildin` clears a firing.
`StopBlob`, what the blob holds, lives in `core`, because that command
completes a firing the same way before it clears it.
"""

from __future__ import annotations

import secrets
import threading
from collections.abc import Callable
from datetime import datetime
from enum import Enum

from ithildinruntime.core import (
    BlobMissing,
    BlobStore,
    Clock,
    Halt,
    LossReading,
    StopBlob,
    StopState,
    Storage,
    StoreError,
    encode,
    loss_stop_key,
)
from ithildinruntime.journal import (
    Journal,
    NoFiringHeld,
    NumberTaken,
    Owed,
    Record,
    StopFiredEntry,
    StopStoredEntry,
    View,
    orphan_firing,
    owed,
    read_stop,
    stop_blob,
    verdict_firing,
)

from .patience import Patience, Tries, code_of

__all__ = ["Latch", "StopBlob"]

# How many writes one completion makes at most, each on a fresh view.
_PASSES = 8


class _Wrote(Enum):
    WROTE = "wrote"
    TAKEN = "taken"
    FAILED = "failed"


class Latch:
    """The loss stop of one account, which every path of the account shares.

    `lock` is the account's own. A firing is held and counted under it, and the
    submit holds it while it reads `holding` and `count` and marks a call, so
    no firing of this process falls between the last check and the broker's
    call, whether it is still held or was stored whole in between.
    """

    def __init__(
        self,
        account: str,
        journal: Journal,
        store: BlobStore,
        storage: Storage,
        patience: Patience,
        clock: Clock,
        lock: threading.Lock,
    ) -> None:
        self._account = account
        self._journal = journal
        self._store = store
        self._storage = storage
        self._patience = patience
        self._clock = clock
        self._lock = lock
        self._key = loss_stop_key(account)
        self._pending: list[StopFiredEntry] = []
        # How many firings this process has held, which only rises.
        self._count = 0

    # Firing

    def fire(
        self,
        reading: LossReading | None,
        where: tuple[str, str, datetime] | None,
        reason: str,
        report: Callable[[], None],
    ) -> str:
        """Hold a firing, write what can be written of it, and say what a halt adds.

        It never raises for a write that failed, since the firing is held
        either way and the halt it comes with matters more.
        """
        deployment, run, at = where if where is not None else (None, None, None)
        entry = StopFiredEntry(secrets.token_hex(16), deployment, run, at, reading, reason)
        with self._lock:
            self._pending.append(entry)
            self._count += 1
        failing: list[str] = []
        try:
            self._complete(report, failing)
        except Exception as error:
            # What `_complete` tried before it raised stays named, such as a blob it holds.
            failing = [f"completing it raised {type(error).__name__}", *failing]
        if not failing:
            return ""
        return f". The loss stop's firing is held, and not wholly stored: {'; '.join(failing)}"

    def complete(self, report: Callable[[], None]) -> None:
        """Write whatever part of a firing is missing, and halt naming each that failed.

        A read that fails with nothing to complete raises nothing, and the
        gate's read of the state finds it unreadable.
        """
        failing = self._complete(report)
        if failing:
            held = self.held()
            said = _on(held[-1].reading, held[-1].reason) if held else ""
            raise Halt(f"the loss stop fired{said}, and is not wholly stored: {'; '.join(failing)}")

    def holding(self) -> bool:
        """Whether this process holds a firing the journal has not taken. Call it under the lock."""
        return bool(self._pending)

    def count(self) -> int:
        """How many firings this process has held, which only rises. Call it under the lock.

        The submit compares the count its checks began with and the count as
        it marks the call, so a firing another thread held and stored whole in
        between is seen.
        """
        return self._count

    def held(self) -> tuple[StopFiredEntry, ...]:
        with self._lock:
            return tuple(self._pending)

    # The state

    def state(self, view: View, tries: Tries) -> tuple[StopState, str | NoFiringHeld]:
        """The stop's state, from memory, the journal and the blob, with an error's code.

        A blob that cannot be read reads as unreadable whatever else is found,
        because an unreadable stop holds the close after a broker's trade too. So
        does one whose bytes hold no firing of this account, whose `NoFiringHeld`
        comes back in the code's place, so `said` can say how to clear it.
        """
        # journal.stop.read_stop decides the state, and `ithildin status` asks it too. It says a
        # blob that holds no firing as fired, with what the blob holds, because a clear ends it.
        state, error = read_stop(
            view.stop, lambda: tries(lambda: self._store.get(self._key)), self._account
        )
        if error is not None:
            return state, error if isinstance(error, NoFiringHeld) else code_of(error)
        with self._lock:
            held = bool(self._pending)
        return (StopState.FIRED if held else state), ""

    def said(self, view: View, state: StopState, error: str | NoFiringHeld) -> str:
        """A stop that stands, in words: what fired it, its reading, and what clears it.

        A blob the store did not give says only its error, since no clear ends
        that. One whose bytes hold no firing of the account says so first, and
        then what a fired stop says, since the clear is what ends it.
        """
        latch, held = view.stop, self.held()
        if state is StopState.UNREADABLE and not isinstance(error, NoFiringHeld):
            return f"loss stop unreadable: {error}"
        unread = f"loss stop unreadable: {error}. " if state is StopState.UNREADABLE else ""
        if latch.standing is not None:
            entry = latch.standing.entry
            what = f"entry {latch.standing.seq} fired it{_on(entry.reading, entry.reason)}"
        elif latch.alone:
            seq, verdict = latch.alone[-1]
            what = f"the verdict at entry {seq} fired it{_on(verdict.verdict.loss, '')}"
        elif held:
            what = (
                "this process holds a firing the journal has not taken yet"
                f"{_on(held[-1].reading, held[-1].reason)}"
            )
        else:
            what = f"{self._key} stands, and the journal holds no firing of it yet" + (
                ", or it is a cleared firing's blob a clear's delete did not remove, which "
                "`ithildin stop clear` deletes under a login that may delete it"
                if latch.covered
                else ""
            )
        # The command clears only the firing it is told, so the page names the entry where one
        # stands, and otherwise the command journals one and names it.
        fired = latch.standing.seq if latch.standing is not None else "<entry>"
        return (
            f"{unread}loss stop stands: {what}. `ithildin stop clear --account {self._account} "
            f"--fired {fired} --reason <why>` clears it"
        )

    # Completing

    def _complete(self, report: Callable[[], None], failing: list[str] | None = None) -> list[str]:
        """Complete what is missing, and say what failed.

        Every exit that still holds a firing the journal has not taken has tried
        its blob, so the halt that comes with it names the blob where S3 has not
        stored it, and the supervisor's stop waits for it. `_next` tries it on a
        write or a read that failed. The passes running out, and any exception
        `_next` raises, try it here.
        """
        if failing is None:
            failing = []
        try:
            for _ in range(_PASSES):
                if not self._next(report, failing):
                    return failing
        except Exception:
            self._create_held(failing)
            raise
        failing.append(f"other writers took its numbers {_PASSES} times in a row")
        self._create_held(failing)
        return failing

    def _create_held(self, failing: list[str]) -> None:
        """Try the blob of each firing still held, as a read of the journal that failed does."""
        for entry in self.held():
            self._create(entry, None, failing)

    def _next(self, report: Callable[[], None], failing: list[str]) -> bool:
        """Make the one write that comes next, and say whether to look again.

        A read that finds nothing owed is tried once, because a settle comes
        before every order and must not wait out the store's deadline ahead of
        an order's cutoff. Each write, and each read a firing is owed, has the
        whole deadline.
        """
        tries = self._patience.tries(report)
        once = self._patience.once(report)
        try:
            view = (tries if self.held() else once)(self._journal.view)
        except (StoreError, Halt) as error:
            held = self.held()
            if held:
                failing.append(f"the journal could not be read: {_said(error)}")
                for entry in held:
                    self._create(entry, None, failing)
            return False
        latch = view.stop
        with self._lock:
            # The journal keeps a firing it holds, and one that stands covers this one, so
            # nothing more is journaled for it.
            self._pending = [
                entry
                for entry in self._pending
                if entry.firing not in latch.firings and latch.standing is None
            ]
            held = tuple(self._pending)
        if held:
            entry = held[0]
            wrote = self._write(view, entry, tries, failing, "its entry")
            if wrote is _Wrote.FAILED:
                self._create(entry, None, failing)
            return wrote is not _Wrote.FAILED
        if owed(latch, None) is Owed.VERDICT:
            entry = verdict_firing(latch)
            wrote = self._write(view, entry, tries, failing, "the entry of a verdict's firing")
            if wrote is _Wrote.FAILED:
                self._create(entry, None, failing)
            return wrote is not _Wrote.FAILED
        standing = latch.standing
        if standing is None or standing.stored is not None:
            # Nothing needs a blob, so a copy `core.Storage` holds is let go rather than stored
            # after a clear has deleted the one that counts. It is let go under the lock and only
            # while no firing is held, which a firing on another thread is before its create. A
            # view older than another thread's entry lets that blob go too, and the next settle
            # makes it again for the firing that stands. A create already under way can still
            # land after a clear, and then reads as a blob no entry names.
            with self._lock:
                if not self._pending:
                    self._storage.release(self._key)
        if standing is not None and standing.stored is not None:
            return False
        wanted = standing is not None
        try:
            found = self._tag(tries if wanted else once)
        except StoreError as error:
            if wanted:
                failing.append(f"{self._key} could not be read: {code_of(error)}")
            return False
        # `journal.stop.owed` decides the write, as it does for `ithildin stop clear`. A covered
        # firing's blob, left by a clear between its entry and its delete, is owed nothing here.
        step = owed(latch, found)
        if step is Owed.BLOB:
            if standing is None:
                raise Halt("journal.stop.owed asked for a blob with no firing standing")
            if not self._create(standing.entry, standing.seq, failing):
                return False
            try:
                found = self._tag(tries)
            except StoreError as error:
                failing.append(f"the tag of {self._key} could not be read: {code_of(error)}")
                return False
            step = owed(latch, found)
        if step is Owed.STORED:
            if standing is None or found is None:
                raise Halt("journal.stop.owed asked for a stop_stored with no firing or no tag")
            stored = StopStoredEntry(standing.seq, found)
            made = self._write(
                view, stored, tries, failing, "its stop_stored", standing.entry.decision_at
            )
            return made in (
                _Wrote.WROTE,
                _Wrote.TAKEN,
            )
        if step is not Owed.ORPHAN:
            return False
        # A blob no entry names, with no firing standing.
        entry = orphan_firing(
            lambda: tries(lambda: self._store.get(self._key)),
            self._key,
            self._account,
            latch.firings,
        )
        return self._write(view, entry, tries, failing, "the entry of a blob's firing") in (
            _Wrote.WROTE,
            _Wrote.TAKEN,
        )

    def _write(
        self,
        view: View,
        record: Record,
        tries: Tries,
        failing: list[str],
        what: str,
        stamp: datetime | None = None,
    ) -> _Wrote:
        try:
            at = self._clock.now()
        except RuntimeError:
            # The history clock has no time on a thread that waited for no decision, such as
            # the one a worker ends on, so an entry is stamped with its firing's decision's
            # time, which can be earlier than an entry the journal holds already. A firing
            # that names no decision waits for a process with a time.
            named = record.decision_at if isinstance(record, StopFiredEntry) else stamp
            if named is None:
                raise
            at = named
        try:
            tries(lambda: self._journal.record(view, record, at))
        except NumberTaken:
            return _Wrote.TAKEN
        except (StoreError, Halt) as error:
            failing.append(f"{what} was not stored: {_said(error)}")
            return _Wrote.FAILED
        return _Wrote.WROTE

    def _create(self, entry: StopFiredEntry, fired: int | None, failing: list[str]) -> bool:
        """Create the blob for a firing, or find one there, and say whether one now stands.

        A blob `core.Storage` holds already is left to its retry, so one
        outage holds one blob.
        """
        if any(ref.key == self._key for ref in self._storage.unstored()):
            failing.append(f"{self._key} is held until S3 stores it")
            return False
        blob = stop_blob(entry, self._account, fired)
        try:
            self._storage.hold_create(self._key, encode(blob))
        except Exception as error:
            failing.append(f"{self._key} was not stored, and is held: {_said(error)}")
            return False
        return True

    def _tag(self, tries: Tries) -> str | None:
        """The blob's tag, or `None` where no blob stands."""
        try:
            return tries(lambda: self._store.head(self._key)).etag
        except BlobMissing:
            return None


def _on(reading: LossReading | None, reason: str) -> str:
    if reading is None:
        return f", with no reading: {reason}"
    return (
        f", on a day's loss of {reading.loss} past its stop of {reading.bound}, measured from "
        f"the valuation of {reading.session.isoformat()}"
    )


def _said(error: BaseException) -> str:
    return error.reason if isinstance(error, Halt) else code_of(error)
