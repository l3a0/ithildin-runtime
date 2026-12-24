"""The journal's checkpoints: what a start does with them, what writes them, what judges them.

A checkpoint holds the stored bytes of 500 entries in a row. design.md's
`### Rule 8: the journal is the one numbered log` gives the rules, and
docs/architecture/08-crosscutting-concepts.md's `#### How a log is read from
its start` how a start uses one. No bad checkpoint can be deleted, so each test
of one asks three things: the view is the one the entries give, no byte of the
bad one is folded, and only its own entries cost a read.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import fields, replace

import pytest

from ithildinruntime.core import (
    AT_ONCE,
    BlobMissing,
    Halt,
    JournalEntry,
    OrderState,
    StoreUnavailable,
    decode,
    encode,
    journal_entry_key,
)
from ithildinruntime.core.keys import checkpoint_key
from ithildinruntime.journal import CHECKPOINT, JOURNAL_FORMAT, Comparison, Journal, View, chain
from tests.support.journals import (
    ACCOUNT,
    AT,
    WRITER,
    Memory,
    add,
    planned,
    read,
    route,
    started,
)
from tests.support.long_journal import (
    WRONG,
    checkpoint_of,
    forged,
    long_journal,
    lose,
    put,
    relinked,
)
from tests.support.side_by_side import Failing, readers, readers_left

LONG = 3 * CHECKPOINT + 40
ENDS = [CHECKPOINT, 2 * CHECKPOINT, 3 * CHECKPOINT]
NOT_SERVED = {"_owner", "_shared"}


def key(seq: int) -> str:
    return journal_entry_key(ACCOUNT, seq)


def held(view: View) -> dict[str, object]:
    """Everything a view serves, without the journal it belongs to."""
    own = {f.name: getattr(view, f.name) for f in fields(view) if f.name not in NOT_SERVED}
    return own | {"reads": dict(view.reads)}


def entries_of(first: int, last: int) -> list[str]:
    return [key(n) for n in range(first, last + 1)]


def in_run(end: int) -> list[str]:
    """The keys of the entries the checkpoint at `end` covers."""
    return entries_of(end - CHECKPOINT + 1, end)


@pytest.fixture(scope="module")
def whole() -> dict[str, object]:
    """What a view of the long journal serves where no checkpoint stands."""
    return held(Journal(long_journal(LONG, checkpoints=False), ACCOUNT).view())


@pytest.fixture
def store() -> Memory:
    return long_journal(LONG)


# What a start reads


def test_a_checkpoint_holds_the_stored_bytes_of_500_entries_one_a_line(store: Memory) -> None:
    # Part of the stored form, since nothing can replace a checkpoint already written.
    assert CHECKPOINT == 500
    names = sorted(k for k in store.blobs if "/checkpoints/" in k)
    assert names == [checkpoint_key(ACCOUNT, n) for n in (500, 1000, 1500)]
    for end in ENDS:
        assert store.blobs[checkpoint_key(ACCOUNT, end)] == checkpoint_of(store, end)


def test_a_start_from_checkpoints_gives_the_view_of_every_entry(
    store: Memory, whole: dict[str, object]
) -> None:
    noted = Failing(store, {})
    view = Journal(noted, ACCOUNT).view()
    assert held(view) == whole
    assert view.live and view.fills and view.through.seq == LONG
    # Each checkpoint, its last entry, and each entry past the last checkpoint.
    ends = [k for n in ENDS for k in (checkpoint_key(ACCOUNT, n), key(n))]
    assert sorted(noted.asked) == sorted(ends + entries_of(ENDS[-1] + 1, LONG))
    # One listing of the checkpoints, and one of the entries.
    assert store.lists == 2


def test_a_start_from_a_checkpoint_holds_a_day_order_given_up_as_lost() -> None:
    order = planned(1, 4)
    journal = started(order)
    name = order.client_order_id
    for record in route("Lost", order):
        add(journal, record)
    while (seq := add(journal, read())) < CHECKPOINT:
        pass
    assert seq == CHECKPOINT
    entries = held(Journal(Memory(journal._store.blobs), ACCOUNT).view())
    Journal(journal._store, ACCOUNT).write_checkpoints()
    noted = Failing(journal._store, {})
    view = Journal(noted, ACCOUNT).view()
    # The one entry read by its own key is the checkpoint's last, so the `lost` came from it.
    assert sorted(noted.asked) == sorted([checkpoint_key(ACCOUNT, CHECKPOINT), key(CHECKPOINT)])
    assert held(view) == entries
    assert view.orders[name].state is OrderState.LOST and view.live == {}


class Listing(Memory):
    """A store that notes each listing's prefix and the key it starts after."""

    def __init__(self, blobs: dict[str, bytes]) -> None:
        super().__init__(blobs)
        self.asked: list[tuple[str, str | None]] = []

    def list(self, prefix: str, after: str | None) -> list[str]:
        self.asked.append((prefix, after))
        return super().list(prefix, after)


def test_a_start_lists_no_entry_a_checkpoint_gave(store: Memory) -> None:
    listing = Listing(store.blobs)
    Journal(listing, ACCOUNT).view()
    own = f"journal/{ACCOUNT}/"
    assert listing.asked == [(own + "checkpoints/", None), (own, key(ENDS[-1]))]


def test_a_view_asks_for_no_checkpoint_once_one_has_reached_the_newest_entry(
    store: Memory,
) -> None:
    noted = Failing(store, {})
    journal = Journal(noted, ACCOUNT)
    journal.view()
    add(Journal(store, ACCOUNT, WRITER), read())
    noted.asked.clear()
    store.lists = 0
    assert journal.view().through.seq == LONG + 1
    assert (noted.asked, store.lists) == ([key(LONG + 1)], 1)


def test_the_full_read_and_a_view_at_an_earlier_entry_use_no_checkpoint(store: Memory) -> None:
    noted = Failing(store, {})
    assert [e.seq for e in Journal(noted, ACCOUNT).read()] == list(range(1, LONG + 1))
    assert sorted(noted.asked) == entries_of(1, LONG)
    noted.asked.clear()
    assert Journal(noted, ACCOUNT).view(CHECKPOINT + 1).through.seq == CHECKPOINT + 1
    assert not any("/checkpoints/" in asked for asked in noted.asked)


def test_a_writer_appends_on_a_view_from_checkpoints(store: Memory) -> None:
    journal = Journal(store, ACCOUNT, WRITER)
    assert add(journal, read()) == LONG + 1
    assert [e.seq for e in Journal(store, ACCOUNT).read()][-1] == LONG + 1


def test_a_journal_that_ends_on_a_checkpoint_starts_from_it_alone() -> None:
    noted = Failing(long_journal(CHECKPOINT), {})
    assert Journal(noted, ACCOUNT).view().through.seq == CHECKPOINT
    assert sorted(noted.asked) == sorted([checkpoint_key(ACCOUNT, CHECKPOINT), key(CHECKPOINT)])


def test_a_journal_knows_its_newest_entry_from_a_checkpoint_alone() -> None:
    noted = Failing(long_journal(CHECKPOINT), {})
    journal = Journal(noted, ACCOUNT)
    through = journal.view().through
    noted.asked.clear()
    assert journal.head() == through and noted.asked == []


# A checkpoint no start can use


def _absent(store: Memory, end: int) -> None:
    del store.blobs[checkpoint_key(ACCOUNT, end)]
    store._keys.remove(checkpoint_key(ACCOUNT, end))


@pytest.mark.parametrize(
    ("fault", "end"),
    [*((f, ENDS[1]) for f in [*WRONG, "missing"]), ("empty", ENDS[0]), ("empty", ENDS[-1])],
)
def test_a_bad_checkpoint_costs_its_own_entries_and_no_more(
    store: Memory, whole: dict[str, object], fault: str, end: int
) -> None:
    good = store.blobs[checkpoint_key(ACCOUNT, end)]
    if fault == "missing":
        _absent(store, end)
    else:
        assert WRONG[fault](good) != good
        put(store, end, WRONG[fault](good))
    noted = Failing(store, {})
    assert held(Journal(noted, ACCOUNT).view()) == whole
    others = [n for n in ENDS if n != end]
    ends = [k for n in others for k in (checkpoint_key(ACCOUNT, n), key(n))]
    own = in_run(end) + entries_of(ENDS[-1] + 1, LONG)
    # Its last entry may be read twice: once to judge the checkpoint, and once to fold it.
    asked = [k for k in noted.asked if k != checkpoint_key(ACCOUNT, end)]
    assert sorted(set(asked)) == sorted({*ends, *own})
    assert len(asked) - len(set(asked)) <= 1


@pytest.mark.parametrize("error", [StoreUnavailable("k", "no answer"), BlobMissing("k", "gone")])
def test_a_checkpoint_the_store_does_not_give_costs_its_own_entries(
    store: Memory, whole: dict[str, object], error: Exception
) -> None:
    down = Failing(store, {checkpoint_key(ACCOUNT, ENDS[1]): error})
    assert held(Journal(down, ACCOUNT).view()) == whole
    read_own = [k for k in down.asked if "/checkpoints/" not in k]
    assert set(read_own) == {
        key(ENDS[0]),
        *in_run(ENDS[1]),
        key(ENDS[2]),
        *entries_of(ENDS[2] + 1, LONG),
    }


def test_every_checkpoint_bad_still_starts(store: Memory, whole: dict[str, object]) -> None:
    for end in ENDS:
        put(store, end, b"{}")
    assert held(Journal(store, ACCOUNT).view()) == whole


@pytest.mark.parametrize("fault", ["a later format", *(f for f in WRONG if "forged" in f)])
def test_no_entry_of_a_bad_checkpoint_is_folded_before_its_fault_is_found(
    store: Memory, fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    folded: list[JournalEntry] = []
    fold = chain.after

    def watched(view: View, entry: JournalEntry):  # noqa: ANN202
        folded.append(entry)
        return fold(view, entry)

    put(store, ENDS[1], WRONG[fault](checkpoint_of(store, ENDS[1])))
    monkeypatch.setattr(chain, "after", watched)
    Journal(store, ACCOUNT).view()
    # Each entry once, in order, and each the journal's own.
    assert [encode(e) for e in folded] == [store.blobs[k] for k in entries_of(1, LONG)]


def test_a_checkpoint_of_another_place_in_the_journal_is_not_used(
    store: Memory, whole: dict[str, object]
) -> None:
    put(store, ENDS[1], store.blobs[checkpoint_key(ACCOUNT, ENDS[0])])
    assert held(Journal(store, ACCOUNT).view()) == whole


def test_a_checkpoint_at_a_number_no_writer_uses_is_never_asked_for(
    store: Memory, whole: dict[str, object]
) -> None:
    for number in (1, CHECKPOINT - 1, CHECKPOINT + 1):
        put(store, number, b"{}")
    noted = Failing(store, {})
    assert Journal(noted, ACCOUNT).checkpoints() == ENDS
    assert held(Journal(noted, ACCOUNT).view()) == whole
    assert checkpoint_key(ACCOUNT, 1) not in noted.asked


def test_a_checkpoint_past_the_newest_entry_costs_less_than_one_run(
    store: Memory, whole: dict[str, object]
) -> None:
    put(store, 1000 * CHECKPOINT, b"{}")
    noted = Failing(store, {})
    assert held(Journal(noted, ACCOUNT).view()) == whole
    # The entries are asked for by number, one run at a time, until one is missing. So however
    # far past the end it sits, nothing past the run the journal ends in is asked for.
    own = key(1000 * CHECKPOINT)  # the one read that tells a lost end from a bad checkpoint
    past = [k for k in noted.asked if "/checkpoints/" not in k and key(LONG) < k != own]
    assert past and max(past) <= key(ENDS[-1] + CHECKPOINT)


def test_an_entry_missing_past_the_checkpoints_is_still_a_gap(store: Memory) -> None:
    lose(store, ENDS[-1] + 5)
    with pytest.raises(Halt, match=f"entry {ENDS[-1] + 5} is missing, and the next key"):
        Journal(store, ACCOUNT).view()


def test_an_entry_missing_where_its_checkpoint_is_bad_is_a_gap(store: Memory) -> None:
    lose(store, CHECKPOINT + 5)
    put(store, ENDS[1], b"{}")
    with pytest.raises(Halt, match=f"entry {CHECKPOINT + 5} is missing, and the next key"):
        Journal(store, ACCOUNT).view()


@pytest.mark.parametrize(("changed", "bad"), [(250, CHECKPOINT), (CHECKPOINT, None)])
def test_a_changed_entry_read_from_its_own_key_halts_the_start(
    store: Memory, changed: int, bad: int | None
) -> None:
    """The next entry's link shows the change, whether its checkpoint is bad or does not match."""
    if bad is not None:
        put(store, bad, b"{}")
    store.blobs[key(changed)] = forged(store.blobs[key(changed)], 0)
    with pytest.raises(Halt, match=f"entry {changed + 1}'s prev_hash"):
        Journal(store, ACCOUNT).view()


def test_an_entry_of_a_later_format_halts_the_start(store: Memory) -> None:
    put(store, CHECKPOINT, b"{}")
    made = decode(store.blobs[key(250)], JournalEntry)
    store.blobs[key(250)] = encode(replace(made, format=JOURNAL_FORMAT + 1))
    with pytest.raises(Halt, match=f"entry 250 has format {JOURNAL_FORMAT + 1}"):
        Journal(store, ACCOUNT).view()


def test_an_older_entry_that_is_gone_halts_no_start_from_its_checkpoint(
    store: Memory, whole: dict[str, object]
) -> None:
    lose(store, 7)
    # The price the design names: the bytes are proved against the journal's own hash chain, so
    # the view is right, and the daily report is what finds the loss.
    assert held(Journal(store, ACCOUNT).view()) == whole
    with pytest.raises(Halt, match="entry 7 is missing"):
        list(Journal(store, ACCOUNT).read())


@pytest.mark.parametrize("count", [1, 10, CHECKPOINT])
def test_a_newest_entry_a_good_checkpoint_shows_is_gone_halts_the_start(count: int) -> None:
    store = long_journal(ENDS[1])
    lose(store, *range(ENDS[1] - count + 1, ENDS[1] + 1))
    before = dict(store.blobs)
    journal = Journal(store, ACCOUNT, WRITER)
    # A view short of it would plan on a book that may lack a fill, and the next entry recorded
    # would take the lost one's number and hide the loss.
    for _ in range(2):
        first = ENDS[1] - count + 1
        with pytest.raises(Halt, match=f"entry {first} is gone, and the checkpoint at entry"):
            journal.view()
    assert store.blobs == before


def test_an_unanswered_look_for_a_lost_last_entry_stops_the_start_until_the_next_try() -> None:
    whole_store = long_journal(ENDS[1])
    lose(whole_store, ENDS[1])

    class Unanswered(Memory):
        asked = 0

        def get(self, name: str) -> bytes:
            if name == key(ENDS[1]):
                # The third read is the look for the last entry, once the fold has reached the
                # loss. Only these reads count, and each is made once the one before it ended.
                self.asked += 1
                if self.asked == 3:
                    raise StoreUnavailable(name, "503 SlowDown")
            return super().get(name)

    journal = Journal(Unanswered(whole_store.blobs), ACCOUNT, WRITER)
    with pytest.raises(StoreUnavailable):
        journal.view()
    with pytest.raises(Halt, match=f"entry {ENDS[1]} is gone"):
        journal.view()


@pytest.mark.parametrize("unread", [checkpoint_key(ACCOUNT, ENDS[1]), key(ENDS[1])])
@pytest.mark.parametrize("failures", [1, 2, 3])
def test_a_read_with_no_answer_never_lets_a_start_go_on_past_a_lost_entry(
    unread: str, failures: int
) -> None:
    class Unanswered(Memory):
        left = failures

        def get(self, name: str) -> bytes:
            if name == unread and self.left:
                self.left -= 1
                raise StoreUnavailable(name, "503 SlowDown")
            return super().get(name)

    whole_store = long_journal(ENDS[1])
    lose(whole_store, ENDS[1])
    journal = Journal(Unanswered(whole_store.blobs), ACCOUNT, WRITER)
    # The first try keeps what it folded, so the next one starts inside the checkpoint.
    for _ in range(failures):
        with pytest.raises((Halt, StoreUnavailable)):
            journal.view()
    with pytest.raises(Halt, match=f"entry {ENDS[1]} is gone"):
        journal.view()


@pytest.mark.parametrize("bad", ENDS[:2])
def test_any_good_checkpoint_past_a_lost_entry_halts_the_start(bad: int) -> None:
    store = long_journal(ENDS[1])
    lose(store, *range(ENDS[0] - 20, ENDS[1] + 1))
    put(store, bad, b"{}")
    with pytest.raises(Halt, match=f"entry {ENDS[0] - 20} is gone"):
        Journal(store, ACCOUNT).view()


def test_a_start_asks_for_no_checkpoint_twice_where_nothing_is_lost(store: Memory) -> None:
    down = Failing(store, {})
    Journal(down, ACCOUNT).view()
    for end in ENDS:
        assert down.asked.count(checkpoint_key(ACCOUNT, end)) == 1


@pytest.mark.parametrize("fault", WRONG)
def test_a_bad_checkpoint_past_the_newest_entry_halts_no_start(fault: str) -> None:
    store = long_journal(ENDS[1])
    data = WRONG[fault](checkpoint_of(store, ENDS[1]))
    lose(store, ENDS[1])
    put(store, ENDS[1], data)
    if "forged" in fault:
        # Its entries pass every check, so nothing tells it from a right one.
        with pytest.raises(Halt, match="is gone"):
            Journal(store, ACCOUNT).view()
    else:
        assert Journal(store, ACCOUNT).view().through.seq == ENDS[1] - 1


def test_a_checkpoint_past_the_newest_entry_that_links_to_another_halts_the_start() -> None:
    store = long_journal(ENDS[1])
    data = relinked(checkpoint_of(store, ENDS[1]))
    lose(store, ENDS[1])
    put(store, ENDS[1], data)
    # The supervisor proved its link before it stored it, so the journal moved, as the report says.
    with pytest.raises(Halt, match="is gone"):
        Journal(store, ACCOUNT).view()


# A store that fails partway


class Outage(Memory):
    """A store that gives no answer to `length` reads in a row, from its `start`th read on."""

    start = length = 0

    def __init__(self, blobs: dict[str, bytes]) -> None:
        super().__init__(blobs)
        self.asked: list[str] = []

    def get(self, key: str) -> bytes:
        self.asked.append(key)
        if self.start <= len(self.asked) < self.start + self.length:
            raise StoreUnavailable(key, "503 SlowDown")
        return super().get(key)


@pytest.mark.parametrize("start", range(1, 8))
@pytest.mark.parametrize("length", [1, 2, 3, 6])
def test_a_store_that_fails_partway_costs_those_reads_and_one_checkpoints_entries(
    store: Memory, whole: dict[str, object], start: int, length: int
) -> None:
    steady = Failing(store, {})
    Journal(steady, ACCOUNT).view()
    down = Outage(store.blobs)
    down.start, down.length = start, length
    journal = Journal(down, ACCOUNT)
    for _ in range(length + 1):
        try:
            view = journal.view()
            break
        except StoreUnavailable:
            continue
    assert held(view) == whole
    # Every read past the ones a steady store takes: the failed ones, those already under way
    # beside a failed one, and one checkpoint's own entries.
    assert len(down.asked) <= len(steady.asked) + length * (AT_ONCE + 2) + CHECKPOINT


def test_a_start_cut_off_goes_on_from_the_next_checkpoint(store: Memory) -> None:
    second = (checkpoint_key(ACCOUNT, ENDS[1]), key(CHECKPOINT + 1))
    listing = Listing(store.blobs)
    down = Failing(listing, {k: StoreUnavailable(k, "503") for k in second})
    journal = Journal(down, ACCOUNT)
    with pytest.raises(StoreUnavailable):
        journal.view()
    down.down = {}
    down.asked.clear()
    listing.asked.clear()
    assert journal.view().through.seq == LONG
    ends = [k for n in ENDS[1:] for k in (checkpoint_key(ACCOUNT, n), key(n))]
    assert sorted(down.asked) == sorted(ends + entries_of(ENDS[-1] + 1, LONG))
    # It lists only the checkpoints past the one it used.
    own = f"journal/{ACCOUNT}/checkpoints/"
    assert listing.asked[0] == (own, checkpoint_key(ACCOUNT, ENDS[0]))


def test_a_start_keeps_the_entries_it_read_past_a_bad_checkpoint(store: Memory) -> None:
    put(store, ENDS[0], b"{}")
    second = (checkpoint_key(ACCOUNT, ENDS[1]), key(CHECKPOINT + 1))
    down = Failing(store, {k: StoreUnavailable(k, "503") for k in second})
    journal = Journal(down, ACCOUNT)
    with pytest.raises(StoreUnavailable):
        journal.view()
    down.down = {}
    down.asked.clear()
    assert journal.view().through.seq == LONG
    assert not set(in_run(ENDS[0])) & set(down.asked)


# The writer


def test_the_writer_writes_none_under_500_entries() -> None:
    store = long_journal(CHECKPOINT - 1, checkpoints=False)
    assert Journal(store, ACCOUNT).write_checkpoints() == []
    assert store.creates == 0
    add(Journal(store, ACCOUNT, WRITER), read())
    assert Journal(store, ACCOUNT).write_checkpoints() == [CHECKPOINT]


def test_the_writer_writes_each_run_that_has_none_and_a_second_call_writes_nothing() -> None:
    store = long_journal(LONG, checkpoints=False)
    assert Journal(store, ACCOUNT).write_checkpoints() == ENDS
    # A run whose checkpoint a day missed is made up, and the ones there are left alone.
    _absent(store, ENDS[1])
    before = dict(store.blobs)
    assert Journal(store, ACCOUNT).write_checkpoints() == [ENDS[1]]
    assert store.blobs[checkpoint_key(ACCOUNT, ENDS[1])] == checkpoint_of(store, ENDS[1])
    assert {k: v for k, v in store.blobs.items() if k in before} == before
    creates = store.creates
    assert Journal(store, ACCOUNT).write_checkpoints() == []
    assert store.creates == creates


def test_a_journal_that_has_viewed_already_writes_the_same(store: Memory) -> None:
    grown = long_journal(LONG, checkpoints=False)
    journal = Journal(grown, ACCOUNT, WRITER)
    journal.view()
    assert journal.write_checkpoints() == ENDS
    assert grown.blobs == store.blobs


def test_the_writer_leaves_a_wrong_checkpoint_and_writes_the_ones_after_it() -> None:
    store = long_journal(LONG, checkpoints=False)
    put(store, ENDS[0], b"{}")
    assert Journal(store, ACCOUNT).write_checkpoints() == ENDS[1:]
    assert store.blobs[checkpoint_key(ACCOUNT, ENDS[0])] == b"{}"


def test_two_writers_at_one_key_both_end_well() -> None:
    class Raced(Memory):
        """A store whose listing of the checkpoints misses them, as one beside a writer can."""

        def list(self, prefix: str, after: str | None) -> list[str]:
            return [] if prefix.endswith("/checkpoints/") else super().list(prefix, after)

    raced = Raced(long_journal(2 * CHECKPOINT).blobs)
    before = dict(raced.blobs)
    assert Journal(raced, ACCOUNT).write_checkpoints() == []
    assert raced.blobs == before


def test_the_writer_reads_each_entry_from_its_own_key() -> None:
    store = long_journal(CHECKPOINT, checkpoints=False)
    journal = Journal(store, ACCOUNT)
    journal.view()
    noted = Failing(store, {})
    journal._store = noted
    assert journal.write_checkpoints() == [CHECKPOINT]
    assert set(noted.asked) == set(in_run(CHECKPOINT))


@pytest.mark.parametrize("at", [3, CHECKPOINT - 1, CHECKPOINT])
def test_the_writer_stores_nothing_where_an_entry_it_read_fails_a_check(at: int) -> None:
    store = long_journal(CHECKPOINT + 5, checkpoints=False)
    journal = Journal(store, ACCOUNT)
    journal.view()
    # The entry changed after this journal had checked it, so only the writer's own read sees it.
    store.blobs[key(at)] = store.blobs[key(at)] + b"\n"
    with pytest.raises(Halt, match=f"entry {at} is not a canonical"):
        journal.write_checkpoints()
    assert store.creates == 0


def test_a_read_the_store_did_not_answer_is_named_as_that_by_the_writer() -> None:
    class Once(Memory):
        """A store that gives no answer to the last entry's second read, which the check makes."""

        reads = 0

        def get(self, name: str) -> bytes:
            if name == key(CHECKPOINT):
                self.reads += 1
                if self.reads == 2:
                    raise StoreUnavailable(name, "503 SlowDown")
            return super().get(name)

    store = Once(long_journal(CHECKPOINT, checkpoints=False).blobs)
    journal = Journal(store, ACCOUNT)
    journal.view()
    store.reads = 0
    with pytest.raises(StoreUnavailable, match="503 SlowDown"):
        journal.write_checkpoints()
    assert store.creates == 0
    assert journal.write_checkpoints() == [CHECKPOINT]


def test_the_writer_stores_nothing_where_an_entry_is_gone() -> None:
    store = long_journal(CHECKPOINT, checkpoints=False)
    journal = Journal(store, ACCOUNT)
    journal.view()
    lose(store, 9)
    with pytest.raises(BlobMissing):
        journal.write_checkpoints()
    assert store.creates == 0


@pytest.mark.parametrize("fault", WRONG)
def test_the_writer_stores_no_blob_a_starts_check_would_refuse(
    fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = long_journal(CHECKPOINT, checkpoints=False)
    journal = Journal(store, ACCOUNT)
    journal.view()
    lines = WRONG[fault](checkpoint_of(store, CHECKPOINT)).split(b"\n")
    # A fault between the entries read and the blob built, which only the last check can see.
    monkeypatch.setattr(journal, "_by_own_keys", lambda on, last: [(None, x) for x in lines])
    with pytest.raises(Halt):
        journal.write_checkpoints()
    assert store.creates == 0


# The daily comparison


def judged(store: object) -> tuple[list[int], list[int], int]:
    """The wrong checkpoints, the entries the journal lost, and the entries in no good one."""
    found = Comparison(Journal(store, ACCOUNT))
    found.finish()
    return found.wrong, [m.seq for m in found.moved], found.uncovered


def test_a_whole_journal_with_right_checkpoints_shows_nothing(store: Memory) -> None:
    noted = Failing(store, {})
    assert judged(noted) == ([], [], LONG - ENDS[-1])
    # Every entry comes from its own key, whatever the checkpoints hold.
    assert set(entries_of(1, LONG)) <= set(noted.asked)


@pytest.mark.parametrize(
    ("fault", "end"),
    [
        *((f, ENDS[1]) for f in WRONG if "forged" not in f),
        ("empty", ENDS[0]),
        ("empty", ENDS[-1]),
    ],
)
def test_a_checkpoint_that_fails_the_readers_checks_is_wrong(
    store: Memory, fault: str, end: int
) -> None:
    put(store, end, WRONG[fault](checkpoint_of(store, end)))
    assert judged(store) == ([end], [], LONG - ENDS[-1] + CHECKPOINT)


@pytest.mark.parametrize("at", [0, 200, CHECKPOINT - 1])
def test_a_checkpoint_whose_other_entries_pass_every_check_shows_the_journal_moved(
    store: Memory, at: int
) -> None:
    # Execution wrote a new entry over a lost one's number before the report ran, so the journal
    # reads whole. The supervisor had proved the checkpoint, so the journal is what moved.
    put(store, ENDS[1], forged(checkpoint_of(store, ENDS[1]), at))
    assert judged(store) == ([], [ENDS[0] + 1 + at], LONG - ENDS[-1] + CHECKPOINT)


def test_a_checkpoint_that_links_to_another_entry_shows_the_journal_moved(store: Memory) -> None:
    # Its own entries pass every check, and the supervisor proved its link before it stored it.
    put(store, ENDS[1], relinked(checkpoint_of(store, ENDS[1])))
    assert judged(store) == ([], [ENDS[0] + 1], LONG - ENDS[-1] + CHECKPOINT)


def _why(store: Memory) -> list[str]:
    found = Comparison(Journal(store, ACCOUNT))
    found.finish()
    return [one.why for one in found.moved]


def test_a_newest_entry_that_is_gone_shows_where_a_checkpoint_holds_it() -> None:
    end = 2 * CHECKPOINT
    shows = f"as the checkpoint at entry {end} shows, whose entries pass every check"
    store = long_journal(2 * CHECKPOINT)
    lose(store, 2 * CHECKPOINT)
    assert judged(store) == ([], [2 * CHECKPOINT], CHECKPOINT - 1)
    assert _why(store) == [f"entry {2 * CHECKPOINT} is gone, {shows}"]
    # The same after another entry took the number.
    add(Journal(store, ACCOUNT, WRITER), read())
    assert judged(store) == ([], [2 * CHECKPOINT], CHECKPOINT)
    assert _why(store) == [f"entry {2 * CHECKPOINT} is not the one it held, {shows}"]


def test_newest_entries_gone_past_a_whole_checkpoint_name_the_first_of_them_once() -> None:
    store = long_journal(3 * CHECKPOINT)
    lose(store, *range(CHECKPOINT - 4, 3 * CHECKPOINT + 1))
    # Every later checkpoint links to an entry that is gone, and none of them is wrong.
    assert judged(store) == ([], [CHECKPOINT - 4], CHECKPOINT - 5)


@pytest.mark.parametrize("more", [1, 4, CHECKPOINT + 1])
def test_one_loss_is_one_finding_under_one_number_however_far_execution_writes_on(
    more: int,
) -> None:
    store = long_journal(3 * CHECKPOINT)
    lose(store, *range(CHECKPOINT - 9, 3 * CHECKPOINT + 1))
    journal = Journal(store, ACCOUNT, WRITER)
    view = journal.view(CHECKPOINT - 10)
    for _ in range(more):
        _, view = journal.record(view, read(), AT)
    # The checkpoints at 1,000 and 1,500 were right when stored, and link to an entry now gone.
    assert judged(store)[:2] == ([], [CHECKPOINT - 9])


@pytest.mark.parametrize("before", ["bad", "missing", "unanswered"])
def test_a_loss_shows_whatever_the_checkpoint_before_it_is(before: str) -> None:
    store = long_journal(3 * CHECKPOINT)
    lose(store, *range(CHECKPOINT - 50, 3 * CHECKPOINT + 1))
    first = checkpoint_key(ACCOUNT, CHECKPOINT)
    if before == "bad":
        put(store, CHECKPOINT, b"{}")
    elif before == "missing":
        _absent(store, CHECKPOINT)
    found = judged(_unread(store, *([first] if before == "unanswered" else [])))
    # The next checkpoint holds the first entry any of them can still show is gone.
    assert found[:2] == ([CHECKPOINT] if before == "bad" else [], [CHECKPOINT + 1])


def test_the_comparison_goes_on_past_a_lost_entry(store: Memory) -> None:
    lose(store, 7, 20, 21, CHECKPOINT + 3)
    put(store, ENDS[2], b"{}")
    assert judged(store)[:2] == ([ENDS[2]], [7, 20, CHECKPOINT + 3])
    # The figures' own read still halts at the first, as `Journal.read` does.
    before = readers()
    found = Comparison(Journal(store, ACCOUNT))
    with pytest.raises(Halt, match="entry 7 is missing"):
        list(found.entries)
    found.finish()
    assert readers_left(before) == []


def test_entries_past_a_lost_one_still_count_as_in_no_checkpoint() -> None:
    store = long_journal(LONG, checkpoints=False)
    lose(store, 7)
    assert judged(store) == ([], [7], LONG)


def test_an_entry_changed_with_its_bytes_whole_is_named_and_not_the_one_after_it(
    store: Memory,
) -> None:
    other = forged(checkpoint_of(store, CHECKPOINT), 6).split(b"\n")[6]
    store.blobs[key(7)] = other
    # Entry 8's link shows it first, and the checkpoint shows which entry changed.
    assert judged(store)[:2] == ([], [7])
    _absent(store, CHECKPOINT)
    assert judged(store)[:2] == ([], [8])


@pytest.mark.parametrize("name", ["stray.json", "000000000000.json", "000000000005.json.tmp"])
def test_a_key_that_is_no_entrys_halts_the_figures_and_hides_no_loss(
    store: Memory, name: str
) -> None:
    store.create(f"journal/{ACCOUNT}/{name}", b"{}", "")
    store.create(f"journal/{ACCOUNT}/zz-another.json", b"{}", "")
    lose(store, CHECKPOINT + 3)
    found = Comparison(Journal(store, ACCOUNT))
    with pytest.raises(Halt, match=name if name != "stray.json" else "entry 503"):
        list(found.entries)
    found.finish()
    assert [one.seq for one in found.moved] == [CHECKPOINT + 3] and found.through == LONG


def test_a_start_halts_on_a_key_that_is_no_entrys_only_past_the_checkpoints_it_used(
    store: Memory, whole: dict[str, object]
) -> None:
    for name in ("000000000000.json", "000000000005.json.tmp"):
        store.create(f"journal/{ACCOUNT}/{name}", b"{}", "")
    assert held(Journal(store, ACCOUNT).view()) == whole
    store.create(f"journal/{ACCOUNT}/stray.json", b"{}", "")
    with pytest.raises(Halt, match="stray.json is not an entry's key"):
        Journal(store, ACCOUNT).view()


def test_a_key_that_is_no_entrys_leaves_the_next_entrys_link_checked(store: Memory) -> None:
    store.blobs[key(5)] = forged(checkpoint_of(store, CHECKPOINT), 4).split(b"\n")[4]
    _absent(store, CHECKPOINT)
    changed = judged(store)
    store.create(f"journal/{ACCOUNT}/000000000005.json.tmp", b"{}", "")
    # Entry 6 is the one whose link shows it, and the key sorts between the two.
    assert judged(store) == changed and changed[1] == [6]


def test_a_far_number_in_the_listing_ends_the_read_and_is_not_asked_for_one_by_one(
    store: Memory,
) -> None:
    store.create(key(900_000_000), b"{}", "")
    down = Failing(store, {})
    assert judged(down)[:2] == ([], [LONG + 1])
    assert len(down.asked) < 2 * LONG
    # A gap as long as one checkpoint is still read past.
    short = long_journal(ENDS[2])
    lose(short, *range(7, 7 + CHECKPOINT), ENDS[2] - 1)
    assert judged(short)[:2] == ([], [7, ENDS[2] - 1])
    # One number more ends the read there.
    lose(short, 7 + CHECKPOINT)
    assert judged(short)[:2] == ([], [7])


@pytest.mark.parametrize("seq", [1, 7, CHECKPOINT, CHECKPOINT + 1, LONG - 1])
def test_an_entry_that_is_gone_or_changed_shows_the_journal_moved(store: Memory, seq: int) -> None:
    changed = Memory(store.blobs)
    changed.blobs[key(seq)] += b"\n"
    lose(store, seq)
    for one in (store, changed):
        wrong, moved, _ = judged(one)
        assert (wrong, moved) == ([], [seq])


@pytest.mark.parametrize("end", [ENDS[-1] + CHECKPOINT, 1000 * CHECKPOINT])
def test_a_wrong_checkpoint_past_the_newest_entry_is_wrong(store: Memory, end: int) -> None:
    put(store, end, b"{}")
    assert judged(store) == ([end], [], LONG - ENDS[-1])


def test_a_listing_that_misses_the_newest_entry_names_no_fault() -> None:
    class Behind(Memory):
        def list(self, prefix: str, after: str | None) -> list[str]:
            return [k for k in super().list(prefix, after) if k != key(CHECKPOINT)]

    # The entry is at its own key, so nothing is lost.
    assert judged(Behind(long_journal(CHECKPOINT).blobs)) == ([], [], CHECKPOINT - 1)


def _unread(store: Memory, *keys: str) -> Failing:
    return Failing(store, {k: StoreUnavailable(k, "no answer") for k in keys})


def test_a_read_the_store_did_not_answer_names_neither_fault(store: Memory) -> None:
    down = _unread(store, checkpoint_key(ACCOUNT, ENDS[1]))
    # A start would read its entries one by one too, so they count towards the page.
    assert judged(down) == ([], [], LONG - ENDS[-1] + CHECKPOINT)
    # An entry unanswered ends the read there, and the checkpoints past it are not judged.
    assert judged(_unread(store, key(CHECKPOINT + 3))) == ([], [], 2)
    lose(store, LONG)
    past = 4 * CHECKPOINT
    put(store, past, b"{}")
    assert judged(_unread(store, checkpoint_key(ACCOUNT, past)))[:2] == ([], [])


def test_a_newest_entry_the_listing_missed_and_the_store_did_not_answer_for_is_not_lost() -> None:
    class Behind(Memory):
        def list(self, prefix: str, after: str | None) -> list[str]:
            return [k for k in super().list(prefix, after) if k != key(CHECKPOINT)]

    behind = Behind(long_journal(CHECKPOINT).blobs)
    assert judged(_unread(behind, key(CHECKPOINT)))[:2] == ([], [])


def test_a_loss_found_before_a_read_the_store_did_not_answer_still_shows(store: Memory) -> None:
    lose(store, 7, CHECKPOINT + 3)
    assert judged(_unread(store, key(CHECKPOINT + 1)))[:2] == ([], [7])
    # A loss among the same 500 entries as the unanswered one shows too.
    assert judged(_unread(store, key(CHECKPOINT + 200)))[:2] == ([], [7, CHECKPOINT + 3])


def test_a_listing_of_the_checkpoints_that_fails_leaves_the_entries_read(store: Memory) -> None:
    class Down(Memory):
        def list(self, prefix: str, after: str | None) -> list[str]:
            if prefix.endswith("/checkpoints/"):
                raise StoreUnavailable(prefix, "no answer")
            return super().list(prefix, after)

    found = Comparison(Journal(Down(store.blobs), ACCOUNT))
    assert [e.seq for e, _ in found.entries] == list(range(1, LONG + 1))
    assert (found.wrong, found.moved, found.listed) == ([], [], False)


def test_a_caller_that_stops_partway_leaves_the_rest_to_finish(store: Memory) -> None:
    put(store, ENDS[-1], b"{}")
    found = Comparison(Journal(store, ACCOUNT))
    for entry, digest in found.entries:
        assert digest == entry.hash()
        if entry.seq == 4:
            break
    assert found.wrong == [] and found.through == 4
    found.finish()
    assert found.wrong == [ENDS[-1]] and found.through == LONG
    found.finish()
    assert found.wrong == [ENDS[-1]]


_CALLS: list[Callable[[Journal], object]] = [Journal.view, Journal.write_checkpoints]


@pytest.mark.parametrize("call", _CALLS)
def test_an_empty_journal_has_no_checkpoint(call: Callable[[Journal], object]) -> None:
    store = Memory()
    call(Journal(store, ACCOUNT))
    assert store.creates == 0 and judged(store) == ([], [], 0)
