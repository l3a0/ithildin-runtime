"""A cold read of a simulated account's log long enough to be read side by side.

tests/test_simulated_log.py holds each check on a short log, which is read one
call at a time. Each fault here has another behind it.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from ithildinruntime.core import (
    AT_ONCE,
    BlobMissing,
    BrokerUnavailable,
    Halt,
    StoreUnavailable,
    sim_account_key,
)
from ithildinruntime.execution.brokers.log import SimEdit, SimEvents, SimulatedAccount
from tests.support.journals import Memory
from tests.support.side_by_side import (
    Failing,
    Holding,
    Meeting,
    MeetingStore,
    readers,
    readers_left,
)

ACCOUNT, WRITER = "sim-1", "b" * 32
AT = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)
LONG = 6 * AT_ONCE
FAULT, LATER = 2 * AT_ONCE + 3, 2 * AT_ONCE + 5


def key(number: int) -> str:
    return sim_account_key(ACCOUNT, number)


@pytest.fixture
def store() -> Memory:
    """A log of `LONG` calls. Each after the opening sets the cash by hand."""
    made = Memory()
    SimulatedAccount.open(made, ACCOUNT, Decimal(1))
    log = SimulatedAccount.load(made, ACCOUNT, WRITER)
    log.catch_up()
    for n in range(2, LONG + 1):
        edit = SimEdit(n, Decimal(n), None, None, None)
        now = AT + timedelta(minutes=n)
        assert log.append(SimEvents(edits=(edit,)), now, now) is None
    made.gets = 0
    return made


def cold(store: object) -> SimulatedAccount:
    return SimulatedAccount.load(store, ACCOUNT, "c" * 32)  # type: ignore[arg-type]


def test_a_cold_read_has_sixteen_reads_under_way_at_once_and_never_more(store: Memory) -> None:
    meet = frozenset(key(n) for n in range(2, 2 + 4 * AT_ONCE))
    met = MeetingStore(store, Meeting(AT_ONCE), meet)
    log = cold(met)
    log.catch_up()
    assert (log.number, log.account_now.cash) == (LONG, LONG)
    assert (met.meeting.most, met.meeting.met) == (AT_ONCE, 4)
    # Each call once, and the number after the last, which holds nothing.
    assert store.gets == LONG + 1


def _not_canonical(store: Memory, number: int) -> None:
    store.blobs[key(number)] += b"\n"


def _another_number(store: Memory, number: int) -> None:
    store.blobs[key(number)] = store.blobs[key(number + 1)]


def _gone(store: Memory, number: int) -> None:
    del store.blobs[key(number)]
    store._keys.remove(key(number))


FAULTS: dict[str, tuple[Callable[[Memory, int], None], str]] = {
    "bytes": (_not_canonical, f"call {FAULT} is not a canonical call"),
    "number": (_another_number, f"call {FAULT} holds call {FAULT + 1} of"),
    "gap": (_gone, f"call {FAULT} is missing, and the next key is {key(FAULT + 1)}"),
}


@pytest.mark.parametrize("later", FAULTS)
@pytest.mark.parametrize("fault", FAULTS)
def test_each_fault_halts_in_its_turn_whatever_fault_comes_later(
    store: Memory, fault: str, later: str
) -> None:
    FAULTS[later][0](store, LATER)
    make, match = FAULTS[fault]
    make(store, FAULT)
    log = cold(store)
    with pytest.raises(Halt, match=match):
        log.catch_up()
    assert log.number == FAULT - 1


def test_a_call_listed_and_then_missing_halts_in_its_turn(store: Memory) -> None:
    gone = Failing(store, {key(n): BlobMissing(key(n), "no blob") for n in (FAULT, LATER)})
    log = cold(gone)
    with pytest.raises(Halt, match=f"{key(FAULT)} was there and then missing"):
        log.catch_up()
    assert log.number == FAULT - 1


def test_a_store_that_fails_partway_fails_the_call_and_the_next_goes_on_from_there(
    store: Memory,
) -> None:
    down = Failing(store, {key(FAULT): StoreUnavailable(key(FAULT), "503 SlowDown")})
    log = cold(down)
    before = readers()
    with pytest.raises(BrokerUnavailable, match="account_log failed with StoreUnavailable"):
        log.catch_up()
    assert log.number == FAULT - 1
    assert readers_left(before) == []
    down.down = {}
    down.asked.clear()
    log.catch_up()
    assert (log.number, log.account_now.cash) == (LONG, LONG)
    assert sorted(down.asked) == [key(n) for n in range(FAULT, LONG + 2)]


def test_calls_a_listing_left_out_are_found_by_their_own_keys(store: Memory) -> None:
    class Short(Failing):
        def list(self, prefix: str, after: str | None) -> list[str]:
            left_out = {key(1), key(FAULT), key(FAULT + 1)}
            return [k for k in store.list(prefix, after) if k not in left_out]

    short = Short(store, {})
    log = cold(short)
    log.catch_up()
    assert log.number == LONG
    assert sorted(short.asked) == [key(n) for n in range(1, LONG + 2)]


def test_a_halt_stops_the_reads_behind_it(store: Memory) -> None:
    _not_canonical(store, 2)
    held = Holding(store, frozenset({key(1), key(2)}))
    before = readers()
    with pytest.raises(Halt) as raised:
        cold(held).catch_up()
    held.go.set()
    assert readers_left(before) == []
    # As the journal's own test says, nothing but the reader's close can have stopped the rest.
    assert len(held.asked) <= 2 + AT_ONCE
    assert "canonical" in raised.value.reason
