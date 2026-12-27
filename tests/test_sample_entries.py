"""A registered sample's opening and its end in the journal, for #910.

The journal reads both kinds one release before #914's command and #915's supervisor write
them. Neither moves the book, so one that lands between the book the recover stage stored and
the send's own read never halts the decision.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from ithildinruntime.core import Halt, sha256_of
from ithildinruntime.journal import (
    PERSON_KINDS,
    Journal,
    SampleEndedEntry,
    SampleOpenedEntry,
    past_bounds,
)
from tests.support.journals import ACCOUNT as MADE_UP
from tests.support.journals import AT, BY, CHAN, Memory, add, opening
from tests.support.send_world import CHAN as TRADED
from tests.support.send_world import SendWorld
from tests.support.sim_world import ACCOUNT, FULL, GLD, USO, close_of

SHA = sha256_of(b"made up")
OPENED = SampleOpenedEntry(
    "chan-1", SHA, CHAN, SHA, date(2026, 10, 2), b'{"max_gross":"1000"}', SHA, BY
)


def opened() -> Journal:
    journal = Journal(Memory(), MADE_UP, "d" * 32)
    add(journal, opening())
    return journal


def test_5_an_opening_and_an_end_that_land_while_a_decision_sends_halt_nothing() -> None:
    """Between recover's book and the send stage's own read, as `_synced` reads the journal."""
    made = SendWorld({GLD: {FULL: 100}, USO: {FULL: 20}})
    made.ready(close_of(FULL), {TRADED: {GLD: 3, USO: -5}})
    writer = Journal(made.store, ACCOUNT, "c" * 32)
    view, now = writer.view(), made.clock.now()
    _, view = writer.record(view, OPENED, now)
    first = view.through.seq
    # A second end of one sample, as two supervisors could write, is let through as well.
    for reason in ("the first", "the second"):
        _, view = writer.record(view, SampleEndedEntry(first, "declared", reason), now)
    result = made.send_stage()
    assert result.halt is None, result.halt.reason
    assert made.submits() == sorted(made.states()) and len(made.submits()) == 2


def test_an_opening_is_a_persons_entry_and_an_end_is_not() -> None:
    assert SampleOpenedEntry in PERSON_KINDS
    assert SampleEndedEntry not in PERSON_KINDS


def test_an_opening_and_an_end_leave_the_book_as_it_was() -> None:
    journal = opened()
    before = journal.view()
    first = add(journal, OPENED)
    assert journal.view().open_sample == first
    between = journal.view()
    second = add(journal, SampleEndedEntry(first, "retired", "the fall reached its limit"))
    after = journal.view()
    # A view taken before the end still reads its sample as open.
    assert after.open_sample is None and between.open_sample == first
    assert list(after.samples) == [first] and list(after.sample_ends) == [second]
    assert (after.live, dict(after.fills), after.unmatched) == (before.live, {}, before.unmatched)
    assert after._positions == before._positions and after._cash == before._cash
    # A reading taken before the opening holds neither.
    assert dict(before.samples) == {} and before.open_sample is None


def test_a_second_end_is_kept_and_the_next_registration_opens() -> None:
    journal = opened()
    first = add(journal, OPENED)
    ends = [add(journal, SampleEndedEntry(first, "declared", why)) for why in ("one", "two")]
    assert list(journal.view().sample_ends) == ends
    second = add(journal, replace(OPENED, registration="chan-2"))
    assert journal.view().open_sample == second
    # A late second end of the first sample leaves the newer one open.
    add(journal, SampleEndedEntry(first, "declared", "three"))
    assert journal.view().open_sample == second


def test_the_journal_refuses_an_opening_and_an_end_that_cannot_be() -> None:
    journal = opened()
    view = journal.view()
    with pytest.raises(Halt, match="ends entry 1, which opened no sample"):
        journal.record(view, SampleEndedEntry(1, "declared", "x"), AT)
    _, view = journal.record(view, OPENED, AT)
    first = view.through.seq
    with pytest.raises(Halt, match=f"while the one at entry {first} is open"):
        journal.record(view, replace(OPENED, registration="chan-2"), AT)
    _, view = journal.record(view, SampleEndedEntry(first, "declared", "x"), AT)
    with pytest.raises(Halt, match=f"chan-1, whose sample opened at entry {first}"):
        journal.record(view, OPENED, AT)


@pytest.mark.parametrize(
    ("changes", "past"),
    [
        ({}, None),
        ({"registration": "Chan"}, "it names no registration"),
        ({"registration": "chan.end"}, "it names no registration"),
        ({"registration": ""}, "it names no registration"),
        ({"registration_sha256": "a" * 63}, "its registration's SHA-256 is none"),
        ({"strategy": "a/b"}, "it names no strategy whose sample opens"),
        ({"strategy": "suite"}, "it names no strategy whose sample opens"),
        ({"decision_path": ""}, "its decision path's version is no SHA-256"),
        ({"caps": b""}, "the caps are empty, or their SHA-256 is none"),
        ({"caps_sha256": "x"}, "the caps are empty, or their SHA-256 is none"),
        ({"by": "someone"}, "it names no caller's ARN"),
    ],
)
def test_each_bound_of_an_opening(changes: dict[str, object], past: str | None) -> None:
    found = past_bounds(replace(OPENED, **changes))  # type: ignore[arg-type]
    assert found == (() if past is None else (past,))


@pytest.mark.parametrize(
    ("end", "past"),
    [
        (SampleEndedEntry(1, "a_1", "r" * 1_000), None),
        (SampleEndedEntry(0, "a", "r"), "it names entry 0, which no journal holds"),
        (SampleEndedEntry(1, "Retired", "r"), "its cause is not one word in lower case"),
        (SampleEndedEntry(1, "two words", "r"), "its cause is not one word in lower case"),
        (SampleEndedEntry(1, "a", ""), "it gives no reason"),
        (SampleEndedEntry(1, "a", "r" * 1_001), "its reason has 1001 characters, more than 1000"),
    ],
)
def test_each_bound_of_an_end(end: SampleEndedEntry, past: str | None) -> None:
    assert past_bounds(end) == (() if past is None else (past,))
