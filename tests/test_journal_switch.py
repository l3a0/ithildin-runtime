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


def clear(name: str, seconds: int) -> SwitchClearNamedEntry:
    return SwitchClearNamedEntry(f'"{name}-{seconds}"', at(seconds), name, NONCE, "done", BY)


def old_pull(seconds: int) -> SwitchPullEntry:
    return SwitchPullEntry(f'"old-{seconds}"', at(seconds), "why", BY)


def old_clear(seconds: int) -> SwitchClearEntry:
    return SwitchClearEntry(f'"old-{seconds}"', at(seconds), "done", BY)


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
    assert fold(old_pull(1), pull("a", 2), pull("b", 3), old_clear(3)) == {}


def test_4_an_old_clear_keeps_a_pull_stored_after_its_version() -> None:
    assert fold(old_pull(1), old_pull(5), old_clear(3)) == {UNNAMED: (2,)}


def test_4_a_pull_replaced_then_cleared_does_not_stand() -> None:
    """Monitoring's defect: a pull a later one replaced stood for good once the later cleared."""
    assert fold(old_pull(1), old_pull(2), old_clear(2)) == {}


def test_4_a_pull_journaled_after_the_old_clear_that_ended_it_stays_ended() -> None:
    assert fold(old_clear(3), old_pull(1)) == {}


# The grain: a stored time has one-second grain, so a pull in a clear's second reads as cleared.


def test_a_pull_stored_in_the_second_of_a_clear_reads_as_cleared() -> None:
    assert fold(old_pull(3), clear(UNNAMED, 3)) == {}
    assert fold(pull("a", 3), old_clear(3)) == {}
    assert fold(pull("a", 3), pull("b", 3, created=True)) == {"a": (1,), "b": (2,)}


def test_a_journal_view_is_read_through_its_persons() -> None:
    journal = Journal(Memory(), ACCOUNT, "a" * 32)
    view = journal.view()
    for record in (opening(), old_pull(1), pull("a", 2), old_clear(1)):
        _, view = journal.record(view, record, at(10))
    assert dict(standing_pulls(view.persons.items())) == {"a": (3,)}
