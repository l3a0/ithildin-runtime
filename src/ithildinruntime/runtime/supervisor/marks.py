"""What the run's stop waits for beside its results: every blob a stored halt names.

A process that cannot store a capture or a mark keeps it in memory and retries
it, and every halt it raises after that names it in `HaltRecord.unstored`. A
fired loss stop and the account's hold are such marks, written by
`Storage.hold_create`. Once the process holding one is gone, nothing else has it,
and a run that stopped cleanly gets no hold after an unclean stop. So the
supervisor stores no run's stop while a halt among this run's results names a
blob storage does not hold, outside a backtest, which runs no such hold. The run
then stalls, and the next start holds every strategy. Four rules hold.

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

It waits only for what a stored halt names. A loss stop's firing the journal
never took, which the latch holds without trying `stop.json`, and a firing by
an execution instance waiting on another's claim, which stores no halt, get no
wait. Issue 638 tracks both.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from ithildinruntime.core import BlobRef, BlobStore, Halt, Storage, result_key

__all__ = ["Marks"]


class Marks:
    """The blobs this run's stored halts name that storage does not hold yet, for one start."""

    def __init__(self, storage: Storage, store: BlobStore, deployment: str, run: str) -> None:
        self._storage = storage
        self._store = store
        self._deployment = deployment
        self._run = run
        # Each result read whole, which is never read again.
        self._read: set[str] = set()
        # Each result that exists and could not be read, by key, as the stall names it.
        self._unread: dict[str, str] = {}
        # Each blob a halt names that this start has not found stored, with the halt naming it.
        self._waiting: dict[BlobRef, str] = {}

    def owed(self, stored: Iterable[tuple[str, datetime]]) -> list[str]:
        """What the stop still waits for, given each stage and decision whose result exists.

        Each is said as the stall alarm names it: a result that cannot be read,
        or a blob by its key and SHA-256 with the halt that names it.
        """
        for stage, at in stored:
            key = result_key(self._deployment, self._run, at, stage)
            if key not in self._read:
                self._read_result(key, stage, at)
        for ref in list(self._waiting):
            if self._holds(ref):
                del self._waiting[ref]
        waiting = [
            f"{ref.key} with SHA-256 {ref.sha256}, which the halt of {named} names"
            for ref, named in self._waiting.items()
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
            for ref in result.halt.unstored:
                self._waiting.setdefault(ref, named)

    def _holds(self, ref: BlobRef) -> bool:
        """Whether storage holds `ref` with its own bytes, where any failure says not yet."""
        try:
            return self._store.head(ref.key).ref.sha256 == ref.sha256
        except Exception:
            return False
