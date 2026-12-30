"""A cold read of a journal long enough to be read side by side, and what each fault still does.

tests/test_journal.py holds each check of the reader on a short journal, which it
reads one entry at a time. Each case here has a second fault later in the
journal, so a reader that met its faults out of turn would report that one.
No journal here fills a checkpoint, and tests/test_journal_checkpoints.py holds
what a start does with those.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import fields
from datetime import UTC, datetime, timedelta

import pytest

from ithildinruntime.adapters import SystemTimer
from ithildinruntime.adapters.alerts import RecordedAlerts
from ithildinruntime.core import (
    AT_ONCE,
    BlobMissing,
    BlobStore,
    Halt,
    JournalEntry,
    Patient,
    Retry,
    Storage,
    StoreUnavailable,
    encode,
    journal_entry_key,
)
from ithildinruntime.journal import JOURNAL_FORMAT, Journal, View
from tests.support.journals import ACCOUNT, Memory, add, opening, read
from tests.support.side_by_side import (
    Failing,
    Holding,
    Meeting,
    MeetingStore,
    readers,
    readers_left,
)

AT = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)
LONG = 6 * AT_ONCE
NOT_SERVED = {"_owner", "_shared"}
# The entry each fault sits at, and a later one, both well past the entries read on this thread.
FAULT, LATER = 2 * AT_ONCE + 3, 2 * AT_ONCE + 5


def key(seq: int) -> str:
    return journal_entry_key(ACCOUNT, seq)


@pytest.fixture
def store() -> Memory:
    """A journal of `LONG` entries, all of kinds the fold takes."""
    made = Memory()
    journal = Journal(made, ACCOUNT)
    add(journal, opening())
    for n in range(2, LONG + 1):
        add(journal, read(AT + timedelta(minutes=n)))
    made.gets = 0
    return made


def seen(journal: Journal, fault: type[Exception], match: str) -> list[int]:
    """The entries `journal` yields before it raises `fault`."""
    found: list[int] = []
    with pytest.raises(fault, match=match):
        for entry in journal.read():
            found.append(entry.seq)
    return found


def held(view: View) -> dict[str, object]:
    """Everything a view serves, without the journal it belongs to."""
    own = {f.name: getattr(view, f.name) for f in fields(view) if f.name not in NOT_SERVED}
    return own | {"reads": dict(view.reads)}


def test_a_cold_read_has_sixteen_reads_under_way_at_once_and_never_more(store: Memory) -> None:
    assert AT_ONCE == 16
    # Entries 2 to 65 are four full rounds of 16.
    meet = frozenset(key(n) for n in range(2, 2 + 4 * AT_ONCE))
    met = MeetingStore(store, Meeting(AT_ONCE), meet)
    assert Journal(met, ACCOUNT).view().through.seq == LONG
    assert met.meeting.most == AT_ONCE
    assert met.meeting.met == 4


class _Dropped(Failing):
    """A store that drops the first read of each key, as S3 closing its connections does."""

    def get(self, key: str) -> bytes:
        with self._lock:
            self.asked.append(key)
            first = self.asked.count(key) == 1
        if first:
            raise StoreUnavailable(key, "no answer: ConnectionClosedError")
        return self._store.get(key)


def _patient(store: BlobStore) -> Patient:
    return Storage(
        store,
        timer=SystemTimer(),
        pause=lambda seconds: None,
        retry=Retry(timedelta(seconds=20), 0.5, 4.0),
        alerts=RecordedAlerts(),
        owner_step="nothing to do: a test",
    ).patient()


def test_a_cold_read_whose_every_first_try_is_dropped_still_reads_each_entry(
    store: Memory,
) -> None:
    """#984: the read S3 dropped was one of sixteen under way, on a VM's first read."""
    dropped = _Dropped(store, {})
    assert Journal(_patient(dropped), ACCOUNT).view().through.seq == LONG
    assert sorted(dropped.asked) == sorted(2 * [key(n) for n in range(1, LONG + 1)])


class _DropsThenMeets(MeetingStore):
    """Drops each of `meet`'s keys once, and meets on its second read."""

    def __init__(self, store: BlobStore, meeting: Meeting, meet: frozenset[str]) -> None:
        super().__init__(store, meeting, meet)
        self._due = set(meet)

    def get(self, key: str) -> bytes:
        if key in self._due:
            self._due.discard(key)
            raise StoreUnavailable(key, "dropped")
        return super().get(key)


def test_a_cold_read_that_tries_again_keeps_sixteen_reads_under_way(store: Memory) -> None:
    """The sixteen meet on their second tries, so no second try waits for another."""
    meet = frozenset(key(n) for n in range(2, 2 + 4 * AT_ONCE))
    met = _DropsThenMeets(store, Meeting(AT_ONCE), meet)
    assert Journal(_patient(met), ACCOUNT).view().through.seq == LONG
    assert (met.meeting.most, met.meeting.met) == (AT_ONCE, 4)


def test_a_cold_read_gives_the_view_and_the_chain_of_one_entry_at_a_time(store: Memory) -> None:
    entries = list(Journal(store, ACCOUNT).read())
    assert [e.seq for e in entries] == list(range(1, LONG + 1))
    # A second journal takes each entry in as it is stored, so its reads never pass one.
    grown = Memory({key(1): store.blobs[key(1)]})
    one = Journal(grown, ACCOUNT)
    one.view()
    for n in range(2, LONG + 1):
        grown.create(key(n), store.blobs[key(n)], "")
        followed = one.view()
    view = Journal(store, ACCOUNT).view()
    assert held(view) == held(followed)
    assert view.through.entry_hash == entries[-1].hash()


def test_a_cold_read_costs_one_read_an_entry_and_the_next_view_reads_none(store: Memory) -> None:
    noted = Failing(store, {})
    journal = Journal(noted, ACCOUNT)
    journal.view()
    assert sorted(noted.asked) == [key(n) for n in range(1, LONG + 1)]
    add(Journal(store, ACCOUNT), read(AT + timedelta(days=1)))
    noted.asked.clear()
    assert journal.view().through.seq == LONG + 1
    assert noted.asked == [key(LONG + 1)]


@pytest.mark.parametrize("after", [0, 3])
def test_one_entry_taken_from_a_long_journal_costs_one_read(store: Memory, after: int) -> None:
    entries = Journal(store, ACCOUNT).read(after)
    assert next(entries).seq == after + 1
    entries.close()
    # A read from a later entry also reads that entry, whose hash it links to.
    assert store.gets == (2 if after else 1)


def _not_canonical(store: Memory, seq: int) -> None:
    store.blobs[key(seq)] += b"\n"


def _another_number(store: Memory, seq: int) -> None:
    store.blobs[key(seq)] = store.blobs[key(seq + 1)]


def _another_format(store: Memory, seq: int) -> None:
    held = JournalEntry(seq, JOURNAL_FORMAT + 1, AT, {"kind": "x"}, "0" * 64)
    store.blobs[key(seq)] = encode(held)


def _another_link(store: Memory, seq: int) -> None:
    held = JournalEntry(seq, JOURNAL_FORMAT, AT, {"kind": "x"}, "f" * 64)
    store.blobs[key(seq)] = encode(held)


def _gone(store: Memory, seq: int) -> None:
    del store.blobs[key(seq)]
    store._keys.remove(key(seq))


FAULTS: dict[str, tuple[Callable[[Memory, int], None], str]] = {
    "bytes": (_not_canonical, "canonical"),
    "number": (_another_number, f"the key of entry {FAULT} holds seq {FAULT + 1}"),
    "format": (_another_format, f"entry {FAULT}.*format"),
    "link": (_another_link, f"entry {FAULT}'s prev_hash"),
    "gap": (_gone, f"entry {FAULT} is missing, and the next key is entry {FAULT + 1}"),
}


@pytest.mark.parametrize("later", FAULTS)
@pytest.mark.parametrize("fault", FAULTS)
def test_each_fault_halts_in_its_turn_whatever_fault_comes_later(
    store: Memory, fault: str, later: str
) -> None:
    FAULTS[later][0](store, LATER)
    make, match = FAULTS[fault]
    make(store, FAULT)
    assert seen(Journal(store, ACCOUNT), Halt, match) == list(range(1, FAULT))


def test_an_entry_listed_and_then_missing_halts_in_its_turn(store: Memory) -> None:
    gone = Failing(store, {key(n): BlobMissing(key(n), "no blob") for n in (FAULT, LATER)})
    match = f"{key(FAULT)} was listed and then missing"
    assert seen(Journal(gone, ACCOUNT), Halt, match) == list(range(1, FAULT))


def test_a_fault_in_the_chain_comes_before_a_later_read_that_fails(store: Memory) -> None:
    _another_link(store, FAULT)
    down = Failing(store, {key(LATER): StoreUnavailable(key(LATER), "503 SlowDown")})
    assert seen(Journal(down, ACCOUNT), Halt, "prev_hash") == list(range(1, FAULT))


def test_a_store_that_fails_partway_raises_then_and_the_next_view_goes_on_from_there(
    store: Memory,
) -> None:
    down = Failing(store, {key(FAULT): StoreUnavailable(key(FAULT), "503 SlowDown")})
    journal = Journal(down, ACCOUNT)
    before = readers()
    with pytest.raises(StoreUnavailable, match=key(FAULT)):
        journal.view()
    assert readers_left(before) == []
    down.down = {}
    down.asked.clear()
    assert held(journal.view()) == held(Journal(store, ACCOUNT).view())
    # No entry already folded is read again, and each one after it is read once.
    assert sorted(down.asked) == [key(n) for n in range(FAULT, LONG + 1)]


def test_a_store_that_is_down_is_asked_once(store: Memory) -> None:
    down = Failing(store, {key(n): StoreUnavailable(key(n), "503") for n in range(1, LONG + 1)})
    with pytest.raises(StoreUnavailable):
        Journal(down, ACCOUNT).view()
    assert down.asked == [key(1)]


def test_entries_a_listing_left_out_are_found_by_their_own_keys(store: Memory) -> None:
    class Short(Failing):
        def list(self, prefix: str, after: str | None) -> list[str]:
            left_out = {key(1), key(FAULT), key(FAULT + 1)}
            return [k for k in store.list(prefix, after) if k not in left_out]

    short = Short(store, {})
    assert [e.seq for e in Journal(short, ACCOUNT).read()] == list(range(1, LONG + 1))
    assert sorted(short.asked) == [key(n) for n in range(1, LONG + 1)]


def test_a_halt_stops_the_reads_behind_it(store: Memory) -> None:
    _not_canonical(store, 2)
    held = Holding(store, frozenset({key(1), key(2)}))
    before = readers()
    with pytest.raises(Halt) as raised:
        Journal(held, ACCOUNT).view()
    held.go.set()
    assert readers_left(before) == []
    # Entry 1, the 16 under way at the halt, and one more its thread may have begun by then. The
    # halt is still held here, so nothing but the reader's own close can have stopped the rest.
    assert len(held.asked) <= 2 + AT_ONCE
    assert "canonical" in raised.value.reason


def test_a_view_through_an_entry_checks_and_folds_nothing_past_it(store: Memory) -> None:
    whole = Journal(store, ACCOUNT).view()
    _not_canonical(store, LATER)
    view = Journal(store, ACCOUNT).view(FAULT)
    assert view.through.seq == FAULT
    assert dict(view.reads) == {n: r for n, r in whole.reads.items() if n <= FAULT}
