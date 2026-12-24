"""What tests of reads side by side share: stores that hold or fail them, and a check they end."""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping

from ithildinruntime.core import BlobStore

__all__ = ["Failing", "Holding", "Meeting", "MeetingStore", "readers", "readers_left"]


def readers() -> frozenset[threading.Thread]:
    """Each thread of `core.read_ahead` alive now, whichever test started it."""
    return frozenset(t for t in threading.enumerate() if t.name.startswith("read-ahead"))


def readers_left(before: frozenset[threading.Thread], wait: float = 10.0) -> list[str]:
    """The names of the threads of `core.read_ahead` not in `before` that outlast `wait` seconds.

    A test takes `before` from `readers` ahead of its own read, because a reader
    an earlier test dropped partway can run on until Python's garbage collector
    reaches it. A reader that closes waits for none of its threads, so one of
    them may still have a read to note after it.
    """
    end = time.monotonic() + wait
    while (left := readers() - before) and time.monotonic() < end:
        time.sleep(0.005)
    return sorted(t.name for t in left)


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
