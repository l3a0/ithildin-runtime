"""`core.read_ahead`: blobs read side by side, handed over in order, and no more than are wanted."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError

import pytest

from ithildinruntime.core import AT_ONCE, read_ahead
from tests.support.side_by_side import Meeting, readers, readers_left

LONG = 20 * AT_ONCE


def _keys(n: int) -> list[str]:
    return [f"k{i:04d}" for i in range(n)]


def _taken(take: Callable[[], bytes]) -> bytes | BaseException:
    """What a take gives or raises, or a failed test where it gives neither in ten seconds."""
    found: list[bytes | BaseException] = []

    def run() -> None:
        try:
            found.append(take())
        except BaseException as error:
            found.append(error)

    taker = threading.Thread(target=run, daemon=True)
    taker.start()
    taker.join(10)
    assert found, "the take never ended"
    return found[0]


@pytest.fixture(autouse=True)
def before() -> Iterator[frozenset[threading.Thread]]:
    """The readers alive before the test, which has to leave no other."""
    found = readers()
    yield found
    assert readers_left(found) == []


def test_only_a_reader_started_since_counts_as_left_and_it_is_named(
    before: frozenset[threading.Thread],
) -> None:
    ahead = read_ahead(lambda _: b"", _keys(LONG))
    next(ahead)
    next(ahead)
    assert readers_left(before, wait=0.05) == sorted(f"read-ahead-{n}" for n in range(AT_ONCE))
    # As a reader another test left running is.
    assert readers_left(readers()) == []
    ahead.close()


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


def test_closing_it_starts_no_further_read_and_waits_for_none(
    before: frozenset[threading.Thread],
) -> None:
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
    assert readers_left(before) == []
    assert len(asked) == 1 + AT_ONCE


def test_a_blob_not_taken_before_the_close_is_never_waited_for() -> None:
    go, under_way = threading.Event(), threading.Barrier(AT_ONCE + 1)

    def get(key: str) -> bytes:
        if key != "k0000":
            under_way.wait(10)
            assert go.wait(10)
        return b""

    ahead = read_ahead(get, _keys(LONG))
    next(ahead)[1]()
    takes = [next(ahead)[1] for _ in range(2 * AT_ONCE)]
    under_way.wait(10)
    ahead.close()
    go.set()
    # The first 16 were under way, and each one behind them was never begun.
    assert [_taken(take) for take in takes[:AT_ONCE]] == [b""] * AT_ONCE
    assert all(isinstance(_taken(take), CancelledError) for take in takes[AT_ONCE:])


@pytest.mark.parametrize("error", [KeyboardInterrupt, SystemExit, StopIteration])
def test_whatever_a_read_raises_reaches_its_take(error: type[BaseException]) -> None:
    def get(key: str) -> bytes:
        if key == "k0020":
            raise error
        return b""

    for key, take in read_ahead(get, _keys(LONG)):
        found = _taken(take) if key != "k0000" else take()
        assert isinstance(found, error) if key == "k0020" else found == b""


def test_a_thread_that_cannot_start_raises_and_leaves_none(
    monkeypatch: pytest.MonkeyPatch, before: frozenset[threading.Thread]
) -> None:
    start, started = threading.Thread.start, []

    def sixth_refused(thread: threading.Thread) -> None:
        if len(started) == 5:
            raise RuntimeError("can't start new thread")
        started.append(thread)
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", sixth_refused)
    ahead = read_ahead(lambda _: b"", _keys(LONG))
    next(ahead)[1]()
    with pytest.raises(RuntimeError, match="can't start new thread"):
        next(ahead)
    assert len(started) == 5
    assert readers_left(before) == []


ENDING = """
import sys, threading, time
from concurrent.futures import ThreadPoolExecutor
from ithildinruntime.core import read_ahead

wait, begun = float(sys.argv[2]), threading.Event()

def get(key):
    if key == "40":
        begun.set()
    time.sleep(wait if int(key) >= 40 else 0)
    return b"x"

def read(after):
    time.sleep(after)
    blobs = [take() for _, take in read_ahead(get, [str(n) for n in range(200)])]
    print(len(blobs), "read")

if sys.argv[1] == "daemon":
    threading.Thread(target=read, args=(0,), daemon=True).start()
    begun.wait(10)
else:
    pool = ThreadPoolExecutor(1)
    pool.submit(read, float(sys.argv[3])).add_done_callback(lambda f: f.result())
    pool.shutdown(wait=False)
"""


def _ending(*args: str) -> tuple[str, str, float]:
    """What a process prints, and how long it takes, whose main thread returns during a read."""
    began = time.monotonic()
    ran = subprocess.run(
        [sys.executable, "-c", ENDING, *args], capture_output=True, text=True, timeout=60
    )
    return ran.stdout, ran.stderr, time.monotonic() - began


def test_a_process_that_ends_waits_for_no_read_of_a_daemon_thread() -> None:
    # Monitoring's watch and execution's start read a journal on a daemon thread. One left behind
    # says nothing, where an error would page, and its reads of 30 seconds hold nothing up.
    out, err, took = _ending("daemon", "30")
    assert (out, err) == ("", "")
    assert took < 25


@pytest.mark.parametrize("after", ["0", "0.5"])
def test_a_read_goes_on_once_the_main_thread_has_returned(after: str) -> None:
    # The receive loop leaves a handler that outlasts its stop timeout to finish by itself. An
    # error raised in one would store a halt as its decision's result.
    out, err, _ = _ending("handler", "0.02", after)
    assert (out, err) == ("200 read\n", "")
