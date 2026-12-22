"""`core.read_ahead`: blobs read side by side, handed over in order, and no more than are wanted."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator

import pytest

from ithildinruntime.core import AT_ONCE, read_ahead
from tests.support.side_by_side import Meeting

LONG = 20 * AT_ONCE


def _keys(n: int) -> list[str]:
    return [f"k{i:04d}" for i in range(n)]


def _names() -> set[str]:
    return {t.name for t in threading.enumerate() if t.name.startswith("read-ahead")}


@pytest.fixture(autouse=True)
def no_thread_left() -> Iterator[None]:
    yield
    end = time.monotonic() + 10
    while _names() and time.monotonic() < end:
        time.sleep(0.01)
    assert not _names()


def test_each_blob_comes_in_its_keys_order_however_the_reads_end() -> None:
    keys = _keys(LONG)

    def get(key: str) -> bytes:
        # The later of each few keys answers first.
        time.sleep(0.002 * (3 - int(key[1:]) % 4))
        return key.encode()

    assert [(key, take()) for key, take in read_ahead(get, keys)] == [(k, k.encode()) for k in keys]


def test_it_has_at_once_reads_under_way_and_never_more() -> None:
    meeting = Meeting(AT_ONCE)

    def get(key: str) -> bytes:
        if key != "k0000":
            meeting.join()
        return b""

    # Each batch of reads waits for `AT_ONCE` to be under way together, so fewer never end.
    for _, take in read_ahead(get, _keys(1 + 4 * AT_ONCE)):
        take()
    assert meeting.most == AT_ONCE
    assert meeting.met == 4


def test_one_blob_taken_is_one_read() -> None:
    asked: list[str] = []

    def get(key: str) -> bytes:
        asked.append(key)
        return b""

    ahead = read_ahead(get, _keys(LONG))
    _, take = next(ahead)
    assert asked == []
    take()
    ahead.close()
    assert asked == ["k0000"]


@pytest.mark.parametrize(("more", "side_by_side"), [(AT_ONCE, False), (AT_ONCE + 1, True)])
def test_a_short_read_stays_on_the_callers_thread(more: int, side_by_side: bool) -> None:
    here = threading.get_ident()
    elsewhere: list[str] = []

    def get(key: str) -> bytes:
        if threading.get_ident() != here:
            elsewhere.append(key)
        return b""

    keys = _keys(1 + more)
    for _, take in read_ahead(get, keys):
        take()
    assert sorted(elsewhere) == (keys[1:] if side_by_side else [])


def test_a_read_that_fails_raises_in_its_own_turn() -> None:
    keys = _keys(LONG)

    def get(key: str) -> bytes:
        if key in ("k0040", "k0030"):
            raise LookupError(key)
        # The failures land well before the blobs ahead of them do.
        time.sleep(0.005)
        return b""

    seen = []
    with pytest.raises(LookupError, match="k0030"):
        for key, take in read_ahead(get, keys):
            take()
            seen.append(key)
    assert seen == keys[:30]


def test_a_slow_blob_bounds_what_is_asked_for_ahead_of_it() -> None:
    slow, asked, lock = threading.Event(), [], threading.Lock()

    def get(key: str) -> bytes:
        with lock:
            asked.append(key)
        if key == "k0001":
            assert slow.wait(10)
        return b""

    ahead = read_ahead(get, _keys(LONG))
    next(ahead)[1]()
    _, take = next(ahead)
    end = time.monotonic() + 10
    while len(asked) < 1 + 4 * AT_ONCE and time.monotonic() < end:
        time.sleep(0.01)
    time.sleep(0.05)
    assert len(asked) == 1 + 4 * AT_ONCE
    slow.set()
    take()
    ahead.close()


def test_closing_it_starts_no_further_read_and_waits_for_none() -> None:
    go, asked = threading.Event(), []

    def get(key: str) -> bytes:
        asked.append(key)
        if key != "k0000":
            assert go.wait(10)
        return b""

    ahead = read_ahead(get, _keys(LONG))
    next(ahead)[1]()
    next(ahead)
    end = time.monotonic() + 10
    while len(asked) < 1 + AT_ONCE and time.monotonic() < end:
        time.sleep(0.01)
    started = time.monotonic()
    ahead.close()
    assert time.monotonic() - started < 5
    go.set()
    end = time.monotonic() + 10
    while _names() and time.monotonic() < end:
        time.sleep(0.01)
    assert len(asked) == 1 + AT_ONCE
