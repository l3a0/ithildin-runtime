"""A meeting point for reads: one leaves only once as many as it asks for are under way."""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping

from ithildinruntime.core import BlobStore

__all__ = ["Failing", "Holding", "Meeting", "MeetingStore", "reads_ended"]


def reads_ended() -> bool:
    """Whether every thread of `core.read_ahead` ends within ten seconds.

    A reader that closes waits for none, so one of them may still have a read to
    note after it.
    """
    end = time.monotonic() + 10
    while any(t.name.startswith("read-ahead") for t in threading.enumerate()):
        if time.monotonic() > end:
            return False
        time.sleep(0.005)
    return True


class Meeting:
    """Holds each read until `size` have joined, and counts the most ever inside.

    A reader with fewer under way never fills it, and each of its reads fails
    after `wait` seconds rather than hanging the test.
    """

    def __init__(self, size: int, wait: float = 10.0) -> None:
        self._barrier = threading.Barrier(size, self._all_in)
        self._wait = wait
        self._lock = threading.Lock()
        self._inside = 0
        self.most = 0
        self.met = 0

    def _all_in(self) -> None:
        self.met += 1

    def join(self) -> None:
        with self._lock:
            self._inside += 1
            self.most = max(self.most, self._inside)
        try:
            self._barrier.wait(self._wait)
        finally:
            with self._lock:
                self._inside -= 1


class MeetingStore:
    """A store whose reads of `meet`'s keys wait at one `Meeting`, and all else as `store` does."""

    def __init__(self, store: BlobStore, meeting: Meeting, meet: frozenset[str]) -> None:
        self._store = store
        self.meeting = meeting
        self._meet = meet

    def get(self, key: str) -> bytes:
        if key in self._meet:
            self.meeting.join()
        return self._store.get(key)

    def __getattr__(self, name: str) -> object:
        return getattr(self._store, name)


class Failing:
    """A store whose reads of the keys in `down` raise what each holds. It notes every read."""

    def __init__(self, store: BlobStore, down: Mapping[str, Exception]) -> None:
        self._store = store
        self.down = dict(down)
        self.asked: list[str] = []
        self._lock = threading.Lock()

    def __getattr__(self, name: str) -> object:
        return getattr(self._store, name)

    def get(self, key: str) -> bytes:
        with self._lock:
            self.asked.append(key)
        if key in self.down:
            raise self.down[key]
        return self._store.get(key)


class Holding(Failing):
    """A store whose reads, other than those of `free`'s keys, wait until `go` is set."""

    def __init__(self, store: BlobStore, free: frozenset[str]) -> None:
        super().__init__(store, {})
        self._free = free
        self.go = threading.Event()

    def get(self, key: str) -> bytes:
        found = super().get(key)
        if key not in self._free:
            assert self.go.wait(10)
        return found
