"""The one fold of the kill switch's kinds: which pulls the journal holds standing, by name."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from ithildinruntime.core import UNNAMED
from ithildinruntime.journal import (
    ClearEntry,
    Journal,
    Record,
    SwitchClearEntry,
    SwitchClearNamedEntry,
    SwitchPullEntry,
    SwitchPullNamedEntry,
    standing_pulls,
)
from tests.support.journals import ACCOUNT, BY, Memory, opening

T = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)
NONCE = "0f" * 16


def at(seconds: int) -> datetime:
    return T + timedelta(seconds=seconds)


def pull(name: str, seconds: int, *, created: bool = False) -> SwitchPullNamedEntry:
    return SwitchPullNamedEntry(f'"{name}-{seconds}"', at(seconds), name, NONCE, created, "why", BY)


def clear(name: str, seconds: int, *, nonce: str = NONCE, tag: str = "") -> SwitchClearNamedEntry:
    """A clear of `name` naming the version `tag`, by default the one `pull(name, seconds)` made."""
    tag = tag or f'"{name}-{seconds}"'
    return SwitchClearNamedEntry(tag, at(seconds), name, nonce, "done", BY)


def old_pull(seconds: int) -> SwitchPullEntry:
    return SwitchPullEntry(f'"old-{seconds}"', at(seconds), "why", BY)


def old_clear(seconds: int, *, tag: str = "") -> SwitchClearEntry:
    """A clear naming the version `tag`, by default the one `old_pull(seconds)` wrote."""
    return SwitchClearEntry(tag or f'"old-{seconds}"', at(seconds), "done", BY)


def fold(*records: Record) -> dict[str, tuple[int, ...]]:
    return dict(standing_pulls(enumerate(records, start=1)))


def test_nothing_journaled_stands_nothing() -> None:
    assert fold() == {}


# Rule 1: a named pull adds its name, and an old pull stands under `unnamed`.


def test_1_a_named_pull_stands_under_its_name_and_an_old_pull_under_unnamed() -> None:
    assert fold(pull("a", 1, created=True), old_pull(2), pull("a", 3)) == {
        "a": (1, 3),
        UNNAMED: (2,),
    }


def test_1_records_of_other_kinds_are_passed_over() -> None:
    other = ClearEntry("51", None, "a deposit", BY)
    assert fold(other, pull("a", 1), other) == {"a": (2,)}


# Rule 2: a pull that created the blob ends every pull stored before it.


def test_2_a_pull_that_created_the_blob_starts_afresh() -> None:
    assert fold(pull("a", 1), old_pull(2), pull("b", 3, created=True)) == {"b": (3,)}


def test_2_a_pull_that_created_the_blob_keeps_one_stored_after_it_and_journaled_first() -> None:
    """A pull journals after its write, so a rewrite over the created blob can journal first."""
    assert fold(pull("b", 5), pull("a", 3, created=True)) == {"b": (1,), "a": (2,)}


def test_2_a_pull_that_did_not_create_the_blob_ends_nothing() -> None:
    assert fold(pull("a", 1), pull("b", 3)) == {"a": (1,), "b": (2,)}


# Rule 3: a named clear removes only its own name, up to the version it names.


def test_3_a_named_clear_removes_only_its_name() -> None:
    records = (pull("a", 1, created=True), pull("b", 2), pull("a", 3), clear("a", 3))
    assert fold(*records) == {"b": (2,)}


def test_3_a_named_clear_of_unnamed_removes_the_old_pulls() -> None:
    assert fold(old_pull(1), pull("a", 2), clear(UNNAMED, 2)) == {"a": (2,)}


def test_3_a_named_clear_keeps_a_pull_of_its_name_stored_after_its_version() -> None:
    assert fold(pull("a", 1), pull("a", 5), clear("a", 3)) == {"a": (2,)}


def test_3_a_pull_journaled_after_the_named_clear_that_ended_it_stays_ended() -> None:
    assert fold(clear("a", 3), pull("a", 1)) == {}


# Rule 4: an old clear deleted the blob, so it ends every pull up to its version.


def test_4_an_old_clear_ends_every_pull_under_every_name() -> None:
    assert fold(old_pull(1), pull("a", 2), pull("b", 3), old_clear(3, tag='"b-3"')) == {}


def test_4_an_old_clear_keeps_a_pull_stored_after_its_version() -> None:
    assert fold(old_pull(1), old_pull(5), old_clear(3)) == {UNNAMED: (2,)}


def test_4_a_pull_replaced_then_cleared_does_not_stand() -> None:
    """Monitoring's defect: a pull a later one replaced stood for good once the later cleared."""
    assert fold(old_pull(1), old_pull(2), old_clear(2)) == {}


def test_4_a_pull_journaled_after_the_old_clear_that_ended_it_stays_ended() -> None:
    assert fold(old_clear(3), old_pull(1)) == {}


# Two of a kind: each rule keeps the latest stored time its kind names, in any journal order.


def test_two_old_clears_end_a_pull_stored_between_them_in_either_order() -> None:
    assert fold(old_pull(1), old_clear(1), old_pull(5), old_clear(5)) == {}
    assert fold(old_pull(1), pull("a", 3), old_clear(5, tag='"a-5"'), old_clear(1)) == {}


def test_two_named_clears_of_one_name_end_a_pull_stored_between_them_in_either_order() -> None:
    assert fold(pull("a", 1), clear("a", 1), pull("a", 5), clear("a", 5)) == {}
    assert fold(pull("a", 1), pull("a", 3), clear("a", 5), clear("a", 1)) == {}


def test_two_pulls_that_created_the_blob_start_afresh_from_the_later_in_either_order() -> None:
    records = (pull("x", 1, created=True), pull("y", 2, created=True), pull("z", 3, created=True))
    assert fold(*records) == {"z": (3,)}
    records = (pull("a", 1), pull("c", 3), pull("b", 5, created=True), pull("c", 4, created=True))
    assert fold(*records) == {"b": (3,)}


# The grain: a stored time has one-second grain, so in a clear's second a clear ends only the pull
# it names. Any other is in doubt, and stands where doubt stands, as the clear reads it.


def test_in_the_second_of_a_clear_it_ends_the_pull_whose_tag_it_names() -> None:
    assert fold(old_pull(3), old_clear(3)) == {}
    assert fold(pull("a", 3), old_clear(3, tag='"a-3"')) == {}
    assert fold(old_pull(3), clear(UNNAMED, 3, tag='"old-3"')) == {}


def test_in_the_second_of_a_named_clear_it_ends_its_names_pull_whose_nonce_it_names() -> None:
    """A rewrite in the clear's second keeps the cleared entry, whose nonce the clear names."""
    assert fold(pull("a", 3), pull("b", 3), clear("a", 3, tag='"b-3"')) == {"b": (2,)}


def test_a_named_clear_of_an_entry_that_held_no_random_value_names_no_pulls_nonce() -> None:
    assert fold(pull("a", 3), clear("a", 3, nonce="", tag='"b-3"')) == {"a": (1,)}
    assert fold(old_pull(3), clear(UNNAMED, 3, nonce="", tag='"old-3"')) == {}


def test_two_clears_in_one_second_each_end_the_pull_they_name() -> None:
    assert fold(old_pull(3), old_clear(3), pull("a", 3), old_clear(3, tag='"a-3"')) == {}
    other = "1f" * 16
    records = (pull("a", 3), clear("a", 3, tag='"x-3"'), clear("a", 3, nonce=other, tag='"y-3"'))
    assert fold(*records) == {}


def test_in_the_second_of_a_clear_a_pull_it_does_not_name_stands() -> None:
    """A clear that lost its delete to a pull in the same second leaves that pull standing."""
    assert fold(old_pull(3), old_clear(3), pull("a", 3, created=False)) == {"a": (3,)}
    assert fold(old_pull(3), old_clear(3), pull("a", 3), old_clear(4)) == {}
    other = "1f" * 16
    assert fold(pull("a", 3), clear("a", 3, nonce=other, tag='"b-3"')) == {"a": (1,)}
    assert fold(pull("a", 3), clear("b", 3)) == {"a": (1,)}


def test_in_the_second_of_a_pull_that_created_the_blob_another_pull_stands() -> None:
    assert fold(pull("a", 3), pull("b", 3, created=True)) == {"a": (1,), "b": (2,)}


# A pull in doubt: the replay reads it as removed, and only a pull in doubt reads differently.


def doubted(*records: Record) -> dict[str, tuple[int, ...]]:
    return dict(standing_pulls(enumerate(records, start=1), stand_in_doubt=False))


def test_a_pull_in_doubt_after_a_clear_reads_as_removed_where_doubt_does_not_stand() -> None:
    records = (pull("a", 3), pull("b", 3), old_clear(3, tag='"b-3"'))
    assert (fold(*records), doubted(*records)) == ({"a": (1,)}, {})
    records = (pull("a", 3), pull("a", 3), clear("a", 3, nonce="1f" * 16, tag='"x-3"'))
    assert (fold(*records), doubted(*records)) == ({"a": (1, 2)}, {})


def test_a_pull_in_doubt_beside_a_creating_pull_reads_as_removed_where_doubt_does_not_stand() -> (
    None
):
    records = (pull("a", 3), pull("b", 3, created=True))
    assert (fold(*records), doubted(*records)) == ({"a": (1,), "b": (2,)}, {"b": (2,)})
    records = (pull("a", 3, created=True), pull("b", 3, created=True))
    assert (fold(*records), doubted(*records)) == ({"a": (1,), "b": (2,)}, {"a": (1,), "b": (2,)})


def test_a_pull_no_second_puts_in_doubt_reads_the_same_either_way() -> None:
    for records in (
        (old_pull(1), pull("a", 2), old_clear(3)),
        (pull("a", 1), pull("b", 3), clear("a", 3)),
        (pull("a", 3), old_clear(3, tag='"a-3"'), pull("b", 4)),
        (pull("a", 1), pull("b", 2, created=True), pull("c", 3)),
    ):
        assert fold(*records) == doubted(*records), records


def test_a_journal_view_is_read_through_its_persons() -> None:
    journal = Journal(Memory(), ACCOUNT, "a" * 32)
    view = journal.view()
    for record in (opening(), old_pull(1), pull("a", 2), old_clear(1)):
        _, view = journal.record(view, record, at(10))
    assert dict(standing_pulls(view.persons.items())) == {"a": (3,)}
