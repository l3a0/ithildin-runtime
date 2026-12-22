"""Blobs read several at a time and handed over in order, for a log read from its first blob.

A process that starts reads an account's journal whole, and on shadow the
simulated account's log too. Nearly all of each S3 read is waiting for the
answer. One read at a time, a journal of 1,149 entries took about 30 seconds on
shadow's VM on 2026-12-22, which is as long as the host's watchdog lets a
process go without a beat once its loop has ended. #841 holds the measurements.

Nothing a reader checks changes: each blob is still read, and handed over to be
checked in its turn.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from functools import partial

__all__ = ["AT_ONCE", "Take", "read_ahead"]

# How many reads are under way at once. Python runs one thread's code at a time and a read costs
# the VM's processor about 5 ms, so past this most of what is left is the processor's.
AT_ONCE = 16
# How many blobs may be asked for and not yet handed over. It is more than are under way, so one
# slow read leaves no thread idle, and it bounds what a log of any length holds in memory.
_HELD = 4 * AT_ONCE

type Take = Callable[[], bytes]


def read_ahead(get: Callable[[str], bytes], keys: Iterable[str]) -> Iterator[tuple[str, Take]]:
    """Each of `keys` in order, with a call that gives its bytes or raises what `get` raised.

    A read that failed raises only when its own turn comes, so a fault in an
    earlier blob is the one the caller meets. The first key is read on the
    caller's thread as it is taken, and so is each key after it where no more
    than `AT_ONCE` follow. So a caller that wants one blob reads one, and a read
    of the few blobs added since the last starts no thread.

    `get` is called from several threads. Closing the iterator starts no further
    read, and waits for none under way.
    """
    waiting = deque(keys)
    if waiting:
        yield _here(get, waiting.popleft())
    if len(waiting) <= AT_ONCE:
        while waiting:
            yield _here(get, waiting.popleft())
        return
    pool = ThreadPoolExecutor(AT_ONCE, "read-ahead")
    asked: deque[tuple[str, Future[bytes]]] = deque()
    try:
        while waiting or asked:
            while waiting and len(asked) < _HELD:
                key = waiting.popleft()
                asked.append((key, pool.submit(get, key)))
            key, read = asked.popleft()
            yield key, read.result
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _here(get: Callable[[str], bytes], key: str) -> tuple[str, Take]:
    return key, partial(get, key)
