"""What the run's stop waits for beside its results: every blob a stored halt names.

A process that cannot store a capture or a mark keeps it in memory and retries
it, and every halt it raises after that names it in `HaltRecord.unstored`. A
fired loss stop and the account's hold are such marks, written by
`Storage.hold_create`. Once the process holding one is gone, nothing else has it,
and a run that stopped cleanly gets no hold after an unclean stop. So the
supervisor stores no run's stop while a halt among this run's results names a
blob storage does not hold, outside a backtest, which runs no such hold. The run
then stalls, and the next start holds every strategy. Five rules hold.

1. **Each result is read once.** A result is written once and never changed, so
   the blobs its halt names are read on the first tick it exists. One that
   cannot be read, such as a body the codec refuses or a store that does not
   answer, keeps the stop out too, since it may be the one naming a mark, and is
   read again on the next tick.
2. **A blob lands when storage holds it with the SHA-256 the halt names.**
   Another writer's bytes at the key, or a capture a retry stored at a later
   attempt key, leave it not landed, as `ithildin halt clear` reads them. The
   run then stalls, which holds every strategy at the next start, a stop rather
   than a trade past a mark.
3. **A blob that landed stays landed for this start.** `ithildin stop clear`
   deletes `stop.json` once the journal holds its firing, so a later absence is
   a clear rather than a refusal. A supervisor restarted after such a clear
   finds the key empty and stalls, a price taken because it needs an outage, a
   stored firing, a clear and a restart in one session.
4. **It reads only storage**, so it needs no channel to the process that holds
   the blob.
5. **An instance that waited on another's claim on a send has a halt of its
   own.** Its wait ends with the runner's result, so where its read of the day's
   loss halts while it holds a blob S3 has not stored, such as a fired loss
   stop's `stop.json`, it stores that halt at `core.wait_halt_key` beside the
   send result, as `execution.send` says. It may land after the runner's
   result, at a retry, so it is read only on a tick where nothing else keeps
   the stop out, and one not found is read again on the next such tick. The
   stop is stored on the first such tick where none is found or every blob
   each found one names is stored, so one that lands after that tick is never
   read. So it costs one read of each send decision's key at the stop, more
   only after a found one's blob kept the stop out, and none before. The tick
   that stalls reads them too, so its alarm names their blobs. One that cannot
   be read keeps the stop out and is read again on every tick, as a result is.
6. **Each halt the stall names comes with the command that shows it.** That is
   `ithildin halt explain` with the account and the halt's id, which for a
   waiting instance's halt ends in `core.WAIT_HALT_ID`.

It waits only for what a stored halt names. The latch tries `stop.json` on
every exit that holds a firing the journal never took, so the halt that comes
with such a firing names it wherever S3 has not stored it.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from ithildinruntime.core import (
    SEND_STAGE,
    WAIT_HALT_ID,
    BlobRef,
    BlobStore,
    Halt,
    Storage,
    decision_part,
    explain_command,
    result_key,
    wait_halt_key,
)

__all__ = ["Marks"]


class Marks:
    """The blobs this run's stored halts name that storage does not hold yet, for one start."""

    def __init__(
        self, storage: Storage, store: BlobStore, account: str, deployment: str, run: str
    ) -> None:
        self._storage = storage
        self._store = store
        self._account = account
        self._deployment = deployment
        self._run = run
        # Each result read whole, which is never read again.
        self._read: set[str] = set()
        # Each result whose read failed or found nothing, and each waiting instance's halt whose
        # read failed, by key, as the stall names it.
        self._unread: dict[str, str] = {}
        # Each blob a halt names that this start has not found stored, with the halt naming it
        # and the command that shows that halt.
        self._waiting: dict[BlobRef, tuple[str, str]] = {}
        # Each waiting instance's halt whose read failed, by key, with its decision.
        self._unread_waits: dict[str, datetime] = {}

    def owed(self, stored: Iterable[tuple[str, datetime]]) -> list[str]:
        """What the stop still waits for, given each stage and decision whose result exists.

        Each is said as the stall alarm names it: a result that cannot be read,
        a waiting instance's halt that cannot be read, by its key, or a blob by
        its key and SHA-256 with the halt that names it.
        """
        for stage, at in stored:
            key = result_key(self._deployment, self._run, at, stage)
            if key not in self._read:
                self._read_result(key, stage, at)
        for key, at in list(self._unread_waits.items()):
            self._read_wait(key, at)
        return self._said()

    def waits(self, stored: Iterable[tuple[str, datetime]]) -> list[str]:
        """What the stop still waits for once nothing else keeps it out, as `owed` says.

        It reads too each waiting instance's halt of a send decision whose result
        is stored, and not found yet, which may name more blobs.
        """
        for stage, at in stored:
            key = wait_halt_key(self._deployment, self._run, at)
            if stage == SEND_STAGE and key not in self._read and key not in self._unread_waits:
                self._read_wait(key, at)
        return self._said()

    def _said(self) -> list[str]:
        for ref in list(self._waiting):
            if self._holds(ref):
                del self._waiting[ref]
        waiting = [
            f"{ref.key} with SHA-256 {ref.sha256}, which {named} names, and `{shows}` shows"
            for ref, (named, shows) in self._waiting.items()
        ]
        return [*self._unread.values(), *waiting]

    def _read_result(self, key: str, stage: str, at: datetime) -> None:
        named = f"{stage} at {at:%Y-%m-%dT%H:%M}Z"
        try:
            result = self._storage.read_result(key, at)
        except Exception as error:
            said = error.reason if isinstance(error, Halt) else type(error).__name__
            self._unread[key] = f"{named}, whose result cannot be read: {said}"
            return
        if result is None:
            self._unread[key] = f"{named}, whose result cannot be read: it is missing"
            return
        self._unread.pop(key, None)
        self._read.add(key)
        if result.halt is not None:
            shows = self._shows(at, stage)
            for ref in result.halt.unstored:
                self._waiting.setdefault(ref, (f"the halt of {named}", shows))

    def _read_wait(self, key: str, at: datetime) -> None:
        """Read the halt an instance waiting on the send at `at` stored, where it stored one."""
        named = f"the halt the instance waiting on {SEND_STAGE} at {at:%Y-%m-%dT%H:%M}Z stored"
        try:
            result = self._storage.read_result(key, at)
        except Exception as error:
            said = error.reason if isinstance(error, Halt) else type(error).__name__
            # A read that fails cannot say whether a halt is there, so the alarm names the key.
            self._unread[key] = (
                f"{key}, where the instance waiting on {SEND_STAGE} at {at:%Y-%m-%dT%H:%M}Z may "
                f"have stored a halt, which cannot be read: {said}. "
                f"`{self._shows(at, WAIT_HALT_ID)}` reads it again, and fails the same way where "
                "its bytes are not a halt"
            )
            self._unread_waits[key] = at
            return
        self._unread.pop(key, None)
        self._unread_waits.pop(key, None)
        if result is None:
            # None stored yet. The next tick where nothing else keeps the stop out, or that
            # stalls, reads again, and where none comes, because none was owed, the stop is
            # stored on this one.
            return
        self._read.add(key)
        if result.halt is not None:
            shows = self._shows(at, WAIT_HALT_ID)
            for ref in result.halt.unstored:
                self._waiting.setdefault(ref, (named, shows))

    def _shows(self, at: datetime, stage: str) -> str:
        """The command a person pastes to read the halt of `stage` at `at`."""
        return explain_command(self._account, self._deployment, self._run, decision_part(at), stage)

    def _holds(self, ref: BlobRef) -> bool:
        """Whether storage holds `ref` with its own bytes, where any failure says not yet."""
        try:
            return self._store.head(ref.key).ref.sha256 == ref.sha256
        except Exception:
            return False
