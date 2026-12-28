"""The release test every reader of a halt calls, the `clear` entry it reads, and each reader.

`core.release` holds the test. docs/halts-and-drills.md's `## How a sort runs`,
under "What releases a firing", gives the rule.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Callable, Mapping
from datetime import timedelta
from pathlib import Path

import pytest

import ithildinruntime
from ithildinruntime.core import (
    Halt,
    ReleaseTest,
    StoreUnavailable,
    account_halts_prefix,
    caps_key,
    find_in,
    firing_of,
    is_firing,
    journal_entry_key,
    parse_caps,
    parse_release_needs_blob,
    release_key,
    result_key,
    sha256_of,
    strategy_halt_key,
    strategy_halts_prefix,
)
from ithildinruntime.execution.controls import Controls, Stopping, Where
from ithildinruntime.journal import ClearEntry, Journal, Repeat
from ithildinruntime.journal.initial_risk import positions
from ithildinruntime.runtime.supervisor import EXIT_HELD, EXIT_STALLED, EXIT_STOPPED
from ithildinruntime.runtime.supervisor.hold import clears_of, write_halts
from tests.support.journals import (
    ACCOUNT,
    AT,
    BY,
    CHAN,
    Memory,
    add,
    broker_record,
    disputed,
    fill,
    planned,
    route,
    started,
    unmatched_record,
)
from tests.test_limits import blob
from tests.test_supervisor import TODAY, World

HALT = "supervisor-unclean_stop-20261001T194000Z-1"
OTHER_HALT = "risk-loss-20261001T194000Z-2"


def caps(account: str = ACCOUNT, **top: object) -> bytes:
    """A caps blob whose top level holds `top` beside `limits`, which this test never reads."""
    return json.dumps({"format": 1, "account": account, "limits": {}, **top}).encode()


def release(firing: str, account: str = ACCOUNT, **more: object) -> bytes:
    return json.dumps({"account": account, "firing": firing, **more}).encode()


def stored(blobs: Mapping[str, bytes]) -> Callable[[str], bytes | None]:
    return find_in(Memory(blobs).get)


def release_of(
    blobs: Mapping[str, bytes], clears: Mapping[str, tuple[str | None, ...]] | None
) -> ReleaseTest:
    return ReleaseTest(stored(blobs), ACCOUNT, clears)


# The caps' own setting.


@pytest.mark.parametrize(
    ("blob", "needs"),
    [
        (caps(release_needs_blob=False), False),
        (caps(release_needs_blob=True), True),
        (caps(), True),
        (caps(release_needs_blob="false"), True),
        (caps(release_needs_blob=0), True),
        (caps(release_needs_blob=None), True),
        (caps("paper-2", release_needs_blob=False), True),
        (json.dumps({"format": 2, "account": ACCOUNT, "release_needs_blob": False}).encode(), True),
        (json.dumps({"format": 1, "account": ACCOUNT, "release_needs_blob": False}).encode(), True),
        (b"not json", True),
        (b"", True),
    ],
)
def test_the_caps_field_reads_as_set_unless_it_is_the_json_false(blob: bytes, needs: bool) -> None:
    assert parse_release_needs_blob(blob, ACCOUNT) is needs


def test_the_caps_field_sits_outside_limits_so_the_caps_parse_as_before() -> None:
    marked = blob(release_needs_blob=False)
    assert parse_caps(marked, "paper") == parse_caps(blob(), "paper")
    assert parse_release_needs_blob(marked, "paper") is False


# A firing's id.


@pytest.mark.parametrize(
    ("value", "firing"),
    [
        (HALT, True),
        ("a.b-c_d-20261001T194000Z-12", True),
        ("1", True),
        ("4096", True),
        ("0", False),
        ("012", False),
        ("-1", False),
        ("a-b-1-1", False),
        ("a-b-20261001T194000Z-0", False),
        ("a..b-c-20261001T194000Z-1", False),
        ("a-b-c-20261001T194000Z-1", False),
        (f"{CHAN}/{HALT}", True),
        (f"{CHAN}/17", False),
        (f"a/{CHAN}/{HALT}", False),
        (f"/{HALT}", False),
        ("", False),
        (17, False),
    ],
)
def test_a_firings_id_is_a_halts_name_or_an_entry_number(value: object, firing: bool) -> None:
    assert is_firing(value) is firing


def test_a_blobs_firing_names_its_strategy_and_a_name_that_is_none_reads_as_no_firing() -> None:
    prefix, folder = account_halts_prefix(ACCOUNT), strategy_halts_prefix(ACCOUNT, CHAN)
    assert firing_of(f"{prefix}{HALT}.json", ACCOUNT) == HALT
    assert firing_of(f"{folder}{HALT}.json", ACCOUNT) == f"{CHAN}/{HALT}"
    assert firing_of(f"{prefix}a.json", ACCOUNT) is None
    assert firing_of(f"{prefix}{HALT}", ACCOUNT) is None
    assert firing_of(f"elsewhere/{HALT}.json", ACCOUNT) is None
    assert firing_of(f"{prefix}{HALT}.json", "paper-2") is None
    # An entry number is a firing of the journal's, never of a blob.
    assert firing_of(f"{prefix}17.json", ACCOUNT) is None


def test_every_halt_key_the_keys_build_reads_back_as_its_firing() -> None:
    from ithildinruntime.core import account_halt_key, strategy_halt_key

    for component, cause in (("supervisor", "unclean_stop"), ("a.b", "c_d"), ("x9", "Y")):
        for count in (1, 12):
            name = f"{component}-{cause}-20261001T194000Z-{count}"
            built = account_halt_key(ACCOUNT, component, cause, AT, count)
            assert firing_of(built, ACCOUNT) == name and is_firing(name)
            built = strategy_halt_key(ACCOUNT, CHAN, component, cause, AT, count)
            assert firing_of(built, ACCOUNT) == f"{CHAN}/{name}" and is_firing(f"{CHAN}/{name}")


# The test itself.


def test_a_clear_alone_releases_where_the_caps_say_false() -> None:
    found = release_of({caps_key(ACCOUNT): caps(release_needs_blob=False)}, {HALT: (None,)})
    assert found.released(HALT) and found.why_held(HALT) is None
    assert not found.proves_held(HALT)


@pytest.mark.parametrize("top", [{"release_needs_blob": True}, {}])
def test_where_the_caps_need_a_blob_a_clear_naming_none_releases_nothing(top: dict) -> None:
    found = release_of({caps_key(ACCOUNT): caps(**top)}, {HALT: (None,)})
    assert not found.released(HALT) and found.proves_held(HALT)
    assert found.why_held(HALT) == "a clear names it and no release blob, which the hard caps need"


def test_the_owners_blob_naming_the_firing_releases_it() -> None:
    body = release(HALT, reason="confirmed at the broker")
    sha = sha256_of(body)
    found = release_of({caps_key(ACCOUNT): caps(), release_key(ACCOUNT, sha): body}, {HALT: (sha,)})
    assert found.released(HALT)


@pytest.mark.parametrize(
    ("body", "said"),
    [
        (release(OTHER_HALT), "names another firing"),
        (release(HALT, "paper-2"), "does not name the account paper-1"),
        (json.dumps({"account": ACCOUNT}).encode(), "names another firing"),
        (b"[]", "is not a JSON object"),
        (b"\xff", "is not JSON"),
        (b"{", "is not JSON"),
    ],
)
def test_a_release_blob_that_names_anything_else_releases_nothing(body: bytes, said: str) -> None:
    sha = sha256_of(body)
    found = release_of({caps_key(ACCOUNT): caps(), release_key(ACCOUNT, sha): body}, {HALT: (sha,)})
    assert not found.released(HALT) and found.proves_held(HALT)
    assert said in (found.why_held(HALT) or "")


def test_a_later_clears_release_passes_where_an_earlier_ones_did_not() -> None:
    body = release(HALT)
    wrong, right = sha256_of(release(OTHER_HALT)), sha256_of(body)
    blobs = {
        caps_key(ACCOUNT): caps(),
        release_key(ACCOUNT, wrong): release(OTHER_HALT),
        release_key(ACCOUNT, right): body,
    }
    assert not release_of(blobs, {HALT: (None, wrong)}).released(HALT)
    assert release_of(blobs, {HALT: (None, wrong, right)}).released(HALT)


def test_a_release_that_cannot_be_read_is_the_one_said_and_proves_nothing() -> None:
    body = release(OTHER_HALT)
    wrong = sha256_of(body)

    def find(key: str) -> bytes | None:
        if key == caps_key(ACCOUNT):
            return caps()
        if key == release_key(ACCOUNT, wrong):
            return body
        return failing(key)

    found = ReleaseTest(find, ACCOUNT, {HALT: (wrong, "b" * 64)})
    assert not found.released(HALT) and not found.proves_held(HALT)
    assert "could not be read" in (found.why_held(HALT) or "")


def test_one_release_that_passes_is_enough_whatever_its_place() -> None:
    body = release(HALT)
    wrong, right = sha256_of(release(OTHER_HALT)), sha256_of(body)
    blobs = {
        caps_key(ACCOUNT): caps(),
        release_key(ACCOUNT, wrong): release(OTHER_HALT),
        release_key(ACCOUNT, right): body,
    }
    assert release_of(blobs, {HALT: (right, wrong)}).released(HALT)


def test_a_release_that_cannot_be_read_proves_nothing_whatever_its_place() -> None:
    body = release(OTHER_HALT)
    wrong = sha256_of(body)

    def find(key: str) -> bytes | None:
        if key == caps_key(ACCOUNT):
            return caps()
        if key == release_key(ACCOUNT, wrong):
            return body
        return failing(key)

    found = ReleaseTest(find, ACCOUNT, {HALT: ("b" * 64, wrong)})
    assert not found.released(HALT) and not found.proves_held(HALT)


@pytest.mark.parametrize(("size", "passes"), [(4_096, True), (4_097, False)])
def test_a_release_blob_past_4096_bytes_releases_nothing(size: int, passes: bool) -> None:
    body = release(HALT, pad="")
    body = release(HALT, pad="x" * (size - len(body)))
    assert len(body) == size
    sha = sha256_of(body)
    found = release_of({caps_key(ACCOUNT): caps(), release_key(ACCOUNT, sha): body}, {HALT: (sha,)})
    assert found.released(HALT) is passes


def test_a_release_blob_whose_bytes_are_not_its_sha256_releases_nothing() -> None:
    body = release(HALT)
    sha = sha256_of(b"other bytes")
    found = release_of({caps_key(ACCOUNT): caps(), release_key(ACCOUNT, sha): body}, {HALT: (sha,)})
    assert not found.released(HALT)
    assert "does not hold the bytes of its SHA-256" in (found.why_held(HALT) or "")


def test_a_release_blob_not_yet_stored_releases_nothing_until_it_is() -> None:
    body = release(HALT)
    sha = sha256_of(body)
    blobs = {caps_key(ACCOUNT): caps()}
    assert "is not stored" in (release_of(blobs, {HALT: (sha,)}).why_held(HALT) or "")
    blobs[release_key(ACCOUNT, sha)] = body
    assert release_of(blobs, {HALT: (sha,)}).released(HALT)


def test_no_clear_releases_nothing_and_proves_it_held() -> None:
    found = release_of({caps_key(ACCOUNT): caps(release_needs_blob=False)}, {OTHER_HALT: (None,)})
    assert not found.released(HALT) and found.proves_held(HALT)
    assert found.why_held(HALT) == "no clear names it"


def failing(key: str) -> bytes | None:
    raise StoreUnavailable(key, "503 SlowDown: the store's own text")


@pytest.mark.parametrize(
    ("find", "clears", "said"),
    [
        (stored({}), None, "the journal could not be read"),
        (stored({}), {HALT: (None,)}, "accounts/paper-1/caps.json is missing"),
        (failing, {HALT: (None,)}, "could not be read (StoreUnavailable 503 SlowDown)"),
        (
            lambda key: caps() if key == caps_key(ACCOUNT) else failing(key),
            {HALT: ("a" * 64,)},
            "could not be read (StoreUnavailable 503 SlowDown)",
        ),
    ],
)
def test_an_answer_that_cannot_be_read_releases_nothing_and_proves_nothing(
    find: Callable[[str], bytes | None],
    clears: Mapping[str, tuple[str | None, ...]] | None,
    said: str,
) -> None:
    found = ReleaseTest(find, ACCOUNT, clears)
    assert not found.released(HALT) and not found.proves_held(HALT)
    why = found.why_held(HALT) or ""
    assert said in why and "own text" not in why


def test_the_caps_are_read_once_for_a_test_and_only_once_a_clear_names_a_firing() -> None:
    store = Memory({caps_key(ACCOUNT): caps(release_needs_blob=False)})
    found = ReleaseTest(find_in(store.get), ACCOUNT, {HALT: (None,), OTHER_HALT: (None,)})
    assert not found.released("1")
    assert store.gets == 0
    assert found.released(HALT) and found.released(OTHER_HALT)
    assert store.gets == 1


# The `clear` entry, as the fold keeps it.


def test_each_release_a_firings_clears_name_is_kept_once() -> None:
    journal = started()
    first = add(journal, ClearEntry(HALT, None, "confirmed", BY))
    add(journal, ClearEntry(HALT, None, "confirmed by a second writer", BY))
    add(journal, ClearEntry(HALT, "a" * 64, "confirmed again", BY))
    add(journal, ClearEntry(HALT, "a" * 64, "and again", BY))
    add(journal, ClearEntry("99", None, "a firing nothing raised", BY))
    view = journal.view()
    assert dict(view.clears) == {HALT: (None, "a" * 64), "99": (None,)}
    assert dict(journal.view(through=first).clears) == {HALT: (None,)}
    assert dict(journal.view(through=first - 1).clears) == {}
    # It moves no order and leaves the book as it was.
    before = journal.view(through=first - 1).book
    assert (view.book.cash, view.book.positions_by_strategy) == (
        before.cash,
        before.positions_by_strategy,
    )


# An unmatched entry, which `Journal.view` tests.


def held_journal(caps_blob: bytes | None) -> tuple[Journal, int]:
    """A journal with an unmatched record kept at an entry, whose book halts on it."""
    journal = started()
    seq = add(journal, unmatched_record(broker_record("r::9", "100")))
    if caps_blob is not None:
        journal._store.blobs[caps_key(ACCOUNT)] = caps_blob  # type: ignore[attr-defined]
    return journal, seq


def test_an_unmatched_entry_holds_until_a_clear_releases_it() -> None:
    journal, seq = held_journal(caps(release_needs_blob=False))
    with pytest.raises(Halt, match=f"entry {seq} keeps an unmatched record"):
        _ = journal.view().book
    add(journal, ClearEntry(str(seq), None, "the owner's own deposit", BY))
    view = journal.view()
    assert view.releases == {seq: None}
    assert view.book.cash == journal.view(through=seq - 1).book.cash
    # Initial risk reads every view after it, and halts on none.
    assert positions(journal) == ()


def test_an_unmatched_entry_a_clear_does_not_release_says_why() -> None:
    journal, seq = held_journal(caps())
    add(journal, ClearEntry(str(seq), None, "the owner's own deposit", BY))
    with pytest.raises(Halt) as halted:
        _ = journal.view().book
    assert (
        f"entry {seq} keeps an unmatched record, which holds the account until a person releases "
        "it: "
    ) in halted.value.reason
    assert (
        "and its clear released nothing: a clear names it and no release blob, which the hard "
        "caps need"
    ) in halted.value.reason
    with pytest.raises(Halt, match="released nothing"):
        positions(journal)


def test_an_unmatched_entry_is_released_by_the_owners_blob_where_the_caps_need_one() -> None:
    journal, seq = held_journal(caps())
    body = release(str(seq))
    journal._store.blobs[release_key(ACCOUNT, sha256_of(body))] = body  # type: ignore[attr-defined]
    add(journal, ClearEntry(str(seq), sha256_of(body), "the owner's own deposit", BY))
    assert journal.view().releases == {seq: None}
    _ = journal.view().book


def test_a_journal_with_no_clear_of_an_unmatched_entry_reads_nothing_more() -> None:
    journal, seq = held_journal(caps(release_needs_blob=False))
    add(journal, ClearEntry(HALT, None, "a halt's firing, not this entry's", BY))
    store, keys = journal._store, []
    real = store.get
    store.get = lambda key: keys.append(key) or real(key)  # type: ignore[method-assign]
    view = journal.view()
    assert caps_key(ACCOUNT) not in keys and view.releases == {}
    with pytest.raises(Halt, match=f"entry {seq} keeps"):
        _ = view.book


def test_a_clear_journaled_before_its_entry_releases_nothing() -> None:
    journal = started()
    journal._store.blobs[caps_key(ACCOUNT)] = caps(release_needs_blob=False)  # type: ignore[attr-defined]
    ahead = journal.view().through.seq + 2
    add(journal, ClearEntry(str(ahead), None, "a mistyped number", BY))
    assert add(journal, unmatched_record(broker_record("r::9", "100"))) == ahead
    with pytest.raises(Halt, match=f"entry {ahead} keeps an unmatched record"):
        _ = journal.view().book
    add(journal, ClearEntry(str(ahead), None, "the owner's own deposit", BY))
    assert journal.view().releases == {ahead: None}


@pytest.mark.parametrize("cleared", [2, 1])
def test_each_cleared_unmatched_entry_is_released_on_one_caps_read(cleared: int) -> None:
    journal = started()
    journal._store.blobs[caps_key(ACCOUNT)] = caps(release_needs_blob=False)  # type: ignore[attr-defined]
    first = add(journal, unmatched_record(broker_record("r::8", "100")))
    second = add(journal, unmatched_record(broker_record("r::9", "200")))
    for seq in (first, second)[:cleared]:
        add(journal, ClearEntry(str(seq), None, "the owner's own deposit", BY))
    store, keys = journal._store, []
    real = store.get
    store.get = lambda key: keys.append(key) or real(key)  # type: ignore[method-assign]
    view = journal.view()
    assert view.releases == {seq: None for seq in (first, second)[:cleared]}
    assert keys.count(caps_key(ACCOUNT)) == 1
    if cleared == 2:
        _ = view.book
    else:
        with pytest.raises(Halt, match=f"entry {second} keeps an unmatched record"):
            _ = view.book


def test_an_unmatched_entry_holds_where_the_caps_cannot_be_read() -> None:
    journal, seq = held_journal(None)
    add(journal, ClearEntry(str(seq), None, "the owner's own deposit", BY))
    with pytest.raises(Halt, match="the hard caps could not be read"):
        _ = journal.view().book


# A fill in dispute, which the same test releases.


def disputed_journal(caps_blob: bytes | None) -> tuple[Journal, int]:
    """A journal whose fill of 2 GLD came again as 3, and the number of the entry that says so."""
    order = planned(1, 4)
    journal = started(order)
    for record in route("PartlyFilled", order):
        add(journal, record)
    seq = add(journal, disputed(fill("b1-f1", "b1", 3)))
    if caps_blob is not None:
        journal._store.blobs[caps_key(ACCOUNT)] = caps_blob  # type: ignore[attr-defined]
    return journal, seq


def test_a_fill_in_dispute_holds_until_a_clear_releases_it_and_the_first_content_stays() -> None:
    journal, seq = disputed_journal(caps(release_needs_blob=False))
    with pytest.raises(Halt, match="the fill b1-f1 is in dispute") as halted:
        _ = journal.view().book
    assert "released nothing" not in halted.value.reason
    with pytest.raises(Halt, match="is in dispute"):
        positions(journal)
    add(journal, ClearEntry(str(seq), None, "the first is the broker's own", BY))
    view = journal.view()
    assert view.releases == {seq: None} and view.standing_disputes == ()
    # The book is the one before the dispute, with the first content's 2 shares and not 3.
    before = journal.view(through=seq - 1).book
    assert (view.book.cash, view.book.positions_by_strategy) == (
        before.cash,
        before.positions_by_strategy,
    )
    assert view.fills["b1-f1"].qty == 2
    journal.replay()
    (position,) = positions(journal)
    assert (position.strategy, position.closed) == (CHAN, None)
    # It stays in the record, and a view before its clear still halts on it.
    assert [one.seq for one in view.disputes] == [seq]
    with pytest.raises(Halt, match="is in dispute"):
        _ = journal.view(through=seq).book


def test_a_fill_in_dispute_a_clear_does_not_release_says_why() -> None:
    journal, seq = disputed_journal(caps())
    add(journal, ClearEntry(str(seq), None, "the first is the broker's own", BY))
    with pytest.raises(Halt) as halted:
        _ = journal.view().book
    assert "the fill b1-f1 is in dispute: entry " in halted.value.reason
    assert (
        "and its clear released nothing: a clear names it and no release blob, which the hard "
        "caps need"
    ) in halted.value.reason
    assert [one.seq for one in journal.view().standing_disputes] == [seq]
    with pytest.raises(Halt, match="released nothing"):
        positions(journal)


@pytest.mark.parametrize("names", ["this entry", "another entry"])
def test_a_fill_in_dispute_needs_the_owners_blob_for_its_own_entry_where_the_caps_do(
    names: str,
) -> None:
    journal, seq = disputed_journal(caps())
    body = release(str(seq if names == "this entry" else seq - 1))
    journal._store.blobs[release_key(ACCOUNT, sha256_of(body))] = body  # type: ignore[attr-defined]
    add(journal, ClearEntry(str(seq), sha256_of(body), "the first is the broker's own", BY))
    if names == "this entry":
        assert journal.view().releases == {seq: None}
        _ = journal.view().book
    else:
        with pytest.raises(Halt, match="is in dispute: .* and its clear released nothing: "):
            _ = journal.view().book


def test_a_fill_in_dispute_holds_where_the_caps_cannot_be_read() -> None:
    journal, seq = disputed_journal(None)
    add(journal, ClearEntry(str(seq), None, "the first is the broker's own", BY))
    with pytest.raises(Halt, match="is in dispute: .*the hard caps could not be read"):
        _ = journal.view().book


def test_a_clear_journaled_before_a_dispute_releases_nothing() -> None:
    order = planned(1, 4)
    journal = started(order)
    for record in route("PartlyFilled", order):
        add(journal, record)
    journal._store.blobs[caps_key(ACCOUNT)] = caps(release_needs_blob=False)  # type: ignore[attr-defined]
    ahead = journal.view().through.seq + 2
    add(journal, ClearEntry(str(ahead), None, "a mistyped number", BY))
    assert add(journal, disputed(fill("b1-f1", "b1", 3))) == ahead
    with pytest.raises(Halt, match="is in dispute"):
        _ = journal.view().book


def test_a_released_disputes_content_is_still_held_and_a_third_content_halts() -> None:
    journal, seq = disputed_journal(caps(release_needs_blob=False))
    add(journal, ClearEntry(str(seq), None, "the first is the broker's own", BY))
    view = journal.view()
    # Neither content is new, so recover and the sync thread journal neither again.
    assert [view.repeats(fill("b1-f1", "b1", qty)) for qty in (2, 3, 1)] == [
        Repeat.HELD,
        Repeat.HELD,
        Repeat.DIFFERS,
    ]
    _ = view.book
    # The fold refuses the released content a second time, as another writer could send it.
    with pytest.raises(Halt) as refused:
        journal.record(view, disputed(fill("b1-f1", "b1", 3)), AT)
    assert f"with the content entry {seq} holds" in refused.value.reason
    ack, view = journal.record(view, disputed(fill("b1-f1", "b1", 1)), AT)
    third = ack.seq
    assert [one.seq for one in view.disputes] == [seq, third]
    assert view.repeats(fill("b1-f1", "b1", 3)) is Repeat.HELD
    view = journal.view()
    assert [one.seq for one in view.standing_disputes] == [third]
    with pytest.raises(Halt) as halted:
        _ = view.book
    # The halt names the one that stands and not the one a person ended.
    assert f"entry {third} holds 1 of" in halted.value.reason
    assert f"entry {seq} holds" not in halted.value.reason


def test_a_clear_of_one_dispute_releases_no_other() -> None:
    journal, first = disputed_journal(caps(release_needs_blob=False))
    second = add(journal, disputed(fill("b1-f1", "b1", 1)))
    add(journal, ClearEntry(str(second), None, "looked at", BY))
    assert journal.view().releases == {second: None}
    with pytest.raises(Halt, match=f"entry {first} holds 3 of"):
        _ = journal.view().book


# Execution's controls.


WHERE = Where(CHAN, "paper", "2026-10-01", AT)


def controls(blobs: Mapping[str, bytes]) -> tuple[Controls, Memory]:
    store = Memory(blobs)
    return Controls(store, ACCOUNT), store


def tries(call: Callable[[], object]) -> object:
    return call()


@pytest.mark.parametrize(
    ("prefix", "name", "halts", "owner"),
    [
        (account_halts_prefix(ACCOUNT), "account halt", True, ""),
        (strategy_halts_prefix(ACCOUNT, CHAN), "strategy halt", False, f"{CHAN}/"),
    ],
)
def test_a_released_halt_stops_no_order_and_an_unreleased_one_still_does(
    prefix: str, name: str, halts: bool, owner: str
) -> None:
    # The released firing sorts first, so the read has to pass it to find the other.
    first, second = "a-x-20261001T194000Z-1", "z-x-20261001T194000Z-1"
    released, held = f"{prefix}{first}.json", f"{prefix}{second}.json"
    cleared = {f"{owner}{first}": (None,)}
    made, _ = controls({caps_key(ACCOUNT): caps(release_needs_blob=False), released: b"{}"})
    assert made.stopping(WHERE, tries, with_stop=True, clears=lambda: cleared) is None
    stops = made.stopping(WHERE, tries, with_stop=True, clears=dict)
    assert stops is not None and stops.halts is halts and f"{name} stands" in stops.reason
    made, _ = controls(
        {caps_key(ACCOUNT): caps(release_needs_blob=False), released: b"{}", held: b"{}"}
    )
    stops = made.stopping(WHERE, tries, with_stop=True, clears=lambda: cleared)
    assert stops is not None and stops.reason.endswith(f"{name} stands: {second}.json")


def test_a_halt_whose_clear_released_nothing_says_why() -> None:
    prefix = account_halts_prefix(ACCOUNT)
    made, _ = controls({caps_key(ACCOUNT): caps(), f"{prefix}{HALT}.json": b"{}"})
    stops = made.stopping(WHERE, tries, with_stop=False, clears=lambda: {HALT: (None,)})
    assert stops is not None and stops.halts
    assert stops.reason == (
        f"account halt stands: {HALT}.json, whose clear released nothing: a clear names it and "
        "no release blob, which the hard caps need"
    )


def test_a_journal_that_cannot_be_read_halts_the_decision_where_a_halt_is_listed() -> None:
    prefix = account_halts_prefix(ACCOUNT)
    made, _ = controls(
        {caps_key(ACCOUNT): caps(release_needs_blob=False), f"{prefix}{HALT}.json": b"{}"}
    )

    def unreadable() -> Mapping[str, tuple[str | None, ...]]:
        raise StoreUnavailable("journal/", "503")

    stops = made.stopping(WHERE, tries, with_stop=False, clears=unreadable)
    said = "unreadable: its journal: StoreUnavailable 503"
    assert stops == Stopping(f"account halt {said}", True, True)
    prefix = strategy_halts_prefix(ACCOUNT, CHAN)
    made, _ = controls(
        {caps_key(ACCOUNT): caps(release_needs_blob=False), f"{prefix}{HALT}.json": b"{}"}
    )
    stops = made.strategy(CHAN, tries, unreadable)
    assert stops == Stopping(f"strategy halt {said}", True, True)


class Refusing(Memory):
    """A store whose reads of the named keys do not answer."""

    def __init__(self, blobs: Mapping[str, bytes], refused: set[str]) -> None:
        super().__init__(blobs)
        self.refused = refused

    def get(self, key: str) -> bytes:
        if key in self.refused:
            raise StoreUnavailable(key, "503")
        return super().get(key)


@pytest.mark.parametrize("unread", ["caps", "release"])
def test_a_halt_whose_release_cannot_be_read_still_stops_the_order(unread: str) -> None:
    prefix = account_halts_prefix(ACCOUNT)
    body = release(HALT)
    sha = sha256_of(body)
    blobs = {
        caps_key(ACCOUNT): caps(),
        release_key(ACCOUNT, sha): body,
        f"{prefix}{HALT}.json": b"",
    }
    refused = {caps_key(ACCOUNT) if unread == "caps" else release_key(ACCOUNT, sha)}
    made = Controls(Refusing(blobs, refused), ACCOUNT)
    stops = made.stopping(WHERE, tries, with_stop=False, clears=lambda: {HALT: (sha,)})
    assert stops is not None and stops.halts
    assert stops.reason.startswith(
        f"account halt stands: {HALT}.json, whose clear released nothing"
    )
    assert "could not be read (StoreUnavailable 503)" in stops.reason


def test_a_folder_that_holds_nothing_reads_no_journal_and_no_caps() -> None:
    made, store = controls({})
    read: list[int] = []
    assert made.stopping(WHERE, tries, with_stop=False, clears=lambda: read.append(1) or {}) is None
    assert read == [] and store.gets == 4


def test_a_blob_whose_name_is_no_firing_stands_for_ever() -> None:
    prefix = strategy_halts_prefix(ACCOUNT, CHAN)
    made, _ = controls({caps_key(ACCOUNT): caps(release_needs_blob=False), f"{prefix}a.json": b""})
    stops = made.strategy(CHAN, tries, lambda: {f"{CHAN}/a": (None,), "a": (None,)})
    assert stops is not None and stops.reason == "strategy off: strategy halt stands: a.json"


# The supervisor: its hold's raiser and its alarm at each start.


def halt_key(n: int) -> str:
    return (
        f"{strategy_halts_prefix(ACCOUNT, CHAN)}supervisor-unclean_stop-20261001T194000Z-{n}.json"
    )


def hold(
    world: World, clears: Mapping[str, tuple[str | None, ...]] | None, written: int = 0
) -> list[str]:
    return write_halts(
        world.storage,
        ACCOUNT,
        [CHAN],
        "2026-10-01",
        "the run's stop is missing",
        AT,
        AT + timedelta(seconds=written),
        journal_clears=clears,
    )


FIRST = f"{CHAN}/supervisor-unclean_stop-20261001T194000Z-1"


def test_a_raiser_writes_a_new_firing_past_one_a_person_released(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.put(caps_key(ACCOUNT), caps(release_needs_blob=False))
    assert hold(world, {}) == [CHAN]
    first = world.blob(halt_key(1))
    assert hold(world, {FIRST: (None,)}, written=5) == [CHAN]
    assert world.blob(halt_key(1)) == first and world.blob(halt_key(2)) is not None
    # The new firing is then reused, while no clear names it.
    assert hold(world, {FIRST: (None,)}, written=9) == [CHAN]
    assert world.held() == [halt_key(1).rsplit("/", 1)[1], halt_key(2).rsplit("/", 1)[1]]


def test_a_raiser_passes_over_a_fresh_key_a_clear_written_in_advance_releases(
    tmp_path: Path,
) -> None:
    world = World(tmp_path)
    world.put(caps_key(ACCOUNT), caps(release_needs_blob=False))
    assert hold(world, {FIRST: (None,)}) == [CHAN]
    assert world.blob(halt_key(1)) is not None and world.blob(halt_key(2)) is not None


def test_a_clear_of_one_strategys_halt_leaves_the_others_held(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.put(caps_key(ACCOUNT), caps())
    held = write_halts(
        world.storage, ACCOUNT, [CHAN, "other"], "r", "why", AT, AT, journal_clears={}
    )
    assert held == [CHAN, "other"]
    body = release(FIRST)
    world.put(release_key(ACCOUNT, sha256_of(body)), body)
    clears = {FIRST: (sha256_of(body),)}
    made = Controls(world.store, ACCOUNT)
    assert made.strategy(CHAN, tries, lambda: clears) is None
    stops = made.strategy("other", tries, lambda: clears)
    assert stops is not None and "strategy halt stands" in stops.reason


def test_a_raiser_gives_up_past_its_written_number_of_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ithildinruntime.runtime.supervisor import hold as module

    monkeypatch.setattr(module, "_FIRINGS", 3)
    world = World(tmp_path)
    world.put(caps_key(ACCOUNT), caps(release_needs_blob=False))
    released = {f"{CHAN}/supervisor-unclean_stop-20261001T194000Z-{n}": (None,) for n in (1, 2)}
    for n in (1, 2):
        world.put(halt_key(n), f"firing {n}".encode())
    assert hold(world, released) == [CHAN]
    assert world.blob(halt_key(3)) is not None
    released[f"{CHAN}/supervisor-unclean_stop-20261001T194000Z-3"] = (None,)
    with pytest.raises(Halt, match="found 3 keys from count 1"):
        hold(world, released, written=5)


def test_the_hold_reads_a_journal_it_cannot_read_as_no_clears_known(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.opened()
    world.put(journal_entry_key(ACCOUNT, 4), b"not an entry")
    assert clears_of(Journal(world.store, ACCOUNT)) is None
    (world.root / journal_entry_key(ACCOUNT, 4)).unlink()
    assert clears_of(Journal(world.store, ACCOUNT)) == {}


def test_a_raiser_reuses_a_firing_a_read_proves_unreleased(tmp_path: Path) -> None:
    world = World(tmp_path)
    assert hold(world, {}) == [CHAN]
    assert hold(world, {}, written=5) == [CHAN]
    assert len(world.held()) == 1


def test_a_raiser_that_cannot_read_the_journal_writes_a_new_firing(tmp_path: Path) -> None:
    world = World(tmp_path)
    assert hold(world, {}) == [CHAN]
    assert hold(world, None, written=5) == [CHAN]
    assert len(world.held()) == 2
    # A try of the same write, with its own bytes, is that firing, not another.
    assert hold(world, None, written=5) == [CHAN]
    assert len(world.held()) == 2


def _held_at_a_start(world: World) -> None:
    world.opened()
    world.ran()
    world.results()
    bad = journal_entry_key(ACCOUNT, 4)
    world.put(bad, b"not an entry")
    assert world.supervisor().run(TODAY).code == EXIT_HELD
    (world.root / bad).unlink()
    world.lines.truncate(0)
    world.lines.seek(0)


def test_a_hold_that_cannot_finish_writes_a_new_firing_past_one_it_cannot_prove_held(
    tmp_path: Path,
) -> None:
    from tests.test_supervisor import SESSIONS

    world = World(tmp_path)
    world.put(caps_key(ACCOUNT), caps(release_needs_blob=False))
    opened = SESSIONS.session(TODAY).open
    first = strategy_halt_key(ACCOUNT, CHAN, "supervisor", "unclean_stop", opened, 1)
    world.put(first, b"an earlier firing, which a person released")
    _held_at_a_start(world)
    assert world.blob(first) == b"an earlier firing, which a person released"
    second = strategy_halt_key(ACCOUNT, CHAN, "supervisor", "unclean_stop", opened, 2)
    assert world.blob(second) is not None


def test_a_start_names_a_blob_whose_name_is_no_firing(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.opened()
    world.ran()
    world.results()
    world.put(f"{strategy_halts_prefix(ACCOUNT, CHAN)}a.json", b"")
    add(world.journal, ClearEntry(f"{CHAN}/{HALT}", None, "another halt's firing", BY))
    world.put(caps_key(ACCOUNT), caps(release_needs_blob=False))
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED
    (alarm,) = world.alarms()
    assert f"{CHAN} is still held by a halt no clear has released" in alarm
    # A name no clear can take is named apart, and offered as no id to clear.
    stray = f"{strategy_halts_prefix(ACCOUNT, CHAN)}a.json"
    assert f"{stray} holds as well, a blob no clear can name. The owner reads it" in alarm
    assert "the bucket refuses every delete in a halts folder, removing it waits on #11" in alarm
    assert "the first standing of each strategy being" not in alarm


def test_a_start_names_a_halt_whose_caps_cannot_be_read(tmp_path: Path) -> None:
    world = World(tmp_path)
    _held_at_a_start(world)
    for name in world.held():
        add(
            world.journal, ClearEntry(f"{CHAN}/{name.removesuffix('.json')}", None, "confirmed", BY)
        )
    # No caps blob is stored, so the release test cannot tell whether a clear alone releases.
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED
    (alarm,) = world.alarms()
    assert f"{CHAN} (whose clear released nothing: a clear names it, and the hard caps" in alarm


def test_a_start_says_when_its_journal_could_not_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ithildinruntime.runtime.supervisor as supervisor

    world = World(tmp_path)
    _held_at_a_start(world)
    # The hold read the journal, and the read for the alarm right after it fails.
    monkeypatch.setattr(supervisor, "clears_of", lambda journal: None)
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED
    (alarm,) = world.alarms()
    assert f"{CHAN} (whose journal could not be read, so no clear is known)" in alarm


def test_a_start_names_no_halt_a_person_released(tmp_path: Path) -> None:
    world = World(tmp_path)
    _held_at_a_start(world)
    world.put(caps_key(ACCOUNT), caps(release_needs_blob=False))
    for name in world.held():
        add(
            world.journal, ClearEntry(f"{CHAN}/{name.removesuffix('.json')}", None, "confirmed", BY)
        )
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED
    assert not any("still held by a halt" in alarm for alarm in world.alarms())


def test_a_start_names_a_halt_whose_clear_released_nothing(tmp_path: Path) -> None:
    world = World(tmp_path)
    _held_at_a_start(world)
    world.put(caps_key(ACCOUNT), caps())
    for name in world.held():
        add(
            world.journal, ClearEntry(f"{CHAN}/{name.removesuffix('.json')}", None, "confirmed", BY)
        )
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED
    (alarm,) = world.alarms()
    assert (
        f"{CHAN} (whose clear released nothing: a clear names it and no release blob, which the "
        "hard caps need) is still held by a halt no clear has released"
    ) in alarm


@pytest.mark.parametrize("unknown", ["journal", "caps"])
def test_a_stall_after_a_halt_no_clear_is_known_to_release_says_it_stays_while_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unknown: str
) -> None:
    """A halt stands at a start whose release test cannot tell whether a clear releases it,
    because the journal or the hard caps could not be read, and the run stalls. The stall
    alarm keeps its held wording rather than promise a restart keeps the next session clear."""
    import ithildinruntime.runtime.supervisor as supervisor
    from tests.test_supervisor import CLOSE, DECIDED, DEPLOYMENT

    world = World(tmp_path)
    _held_at_a_start(world)
    for name in world.held():
        add(
            world.journal, ClearEntry(f"{CHAN}/{name.removesuffix('.json')}", None, "confirmed", BY)
        )
    if unknown == "journal":
        world.put(caps_key(ACCOUNT), caps(release_needs_blob=False))
        monkeypatch.setattr(supervisor, "clears_of", lambda journal: None)
    # With no caps stored, the release test cannot tell whether a clear alone releases.
    send = result_key(DEPLOYMENT, TODAY.isoformat(), DECIDED[TODAY], "execution/send")
    (world.root / send).unlink()
    world.timer.at = CLOSE
    assert world.supervisor().run(TODAY).code == EXIT_STALLED
    named, stall = world.alarms()
    reason = "whose journal could not be read" if unknown == "journal" else "hard caps"
    assert f"{CHAN} (" in named and reason in named and "is still held" in named
    assert "stays held while a halt no clear has released is there" in stall
    assert "unless" not in stall


# The order path's three checks, each reading the journal's clears.


@pytest.mark.parametrize("released", [False, True])
def test_a_released_halt_lets_an_order_through_every_check_on_the_order_path(
    released: bool,
) -> None:
    from ithildinruntime.core import OrderState
    from tests.support import gates
    from tests.support.order_world import World as Orders

    world = Orders()
    blob = json.loads(world.store.blobs[caps_key(ACCOUNT)])
    world.store.put(caps_key(ACCOUNT), json.dumps({**blob, "release_needs_blob": False}).encode())
    world.store.put(f"{account_halts_prefix(ACCOUNT)}{HALT}.json", b"{}")
    world.store.put(f"{strategy_halts_prefix(ACCOUNT, gates.CHAN)}{HALT}.json", b"{}")
    if released:
        world.record(ClearEntry(HALT, None, "the account's halt, confirmed", BY))
        world.record(ClearEntry(f"{gates.CHAN}/{HALT}", None, "the strategy's, confirmed", BY))
    # The send stage asks each strategy's controls before it sends.
    if released:
        assert world.path().off(gates.CHAN) is None
        # The check after the intent and the check right before the broker call.
        assert world.send() is OrderState.ACKNOWLEDGED and world.submits == 1
    else:
        assert world.path().off(gates.CHAN) == f"strategy off: strategy halt stands: {HALT}.json"
        with pytest.raises(Halt, match="account halt stands"):
            world.send()
        assert world.submits == 0


# Every reader of a halts folder, and every raiser of a halt, goes through the test.

# Each function in `src` that builds a halts folder's key, and whether it reads the folder
# through `ReleaseTest.standing`. Three do not. The supervisor's lookup of a run halt it still
# owes reads the halt's own record rather than whether it holds. Recover's `journal_holds`
# journals a `hold` entry for every blob, released or not, and decides nothing. `holding_keys`
# reads no store: it gives `Controls.stopping` the holds S3 has not stored, which that reader
# tests with the folder's listing.
READERS = {
    ("execution/controls.py", "Controls.stopping"): True,
    ("execution/controls.py", "Controls.strategy"): True,
    ("execution/holds.py", "holding_keys"): False,
    ("execution/holds.py", "journal_holds"): False,
    ("runtime/supervisor/__init__.py", "Supervisor._name_standing_halts"): True,
    ("runtime/supervisor/__init__.py", "Supervisor._owed_run_halt"): False,
    # The retiring check asks `released` of each retired halt by name, to clear one that is not.
    ("runtime/supervisor/retiring.py", "Retiring._release"): False,
    # It asks whether a sample ever raised a retired halt, released or not, and `write_halts` then
    # asks the test of that firing before it raises another.
    ("runtime/supervisor/retiring.py", "Retiring._keep_retired"): False,
    # It asks when each account halt stopped standing, so it asks `released` of each clear.
    ("runtime/supervisor/retiring.py", "Retiring._pauses"): False,
    ("core/firings.py", "open_firings"): True,
    # A result key's halt ended with its decision, so `halt clear` lists the account's folder only
    # to name the hold its fault wrote, and releases nothing by what it finds.
    ("runtime/ithildin/clears.py", "_result"): False,
    # `strategy on` reads the strategy's halts through `core.open_firings`, which goes through the
    # test, and builds the folder's prefix only to pick that strategy's firings from the list.
    ("runtime/ithildin/switches.py", "_no_halt"): False,
    # `ithildin halt explain` lists the account's folder only to name the hold a result's fault
    # wrote, and reads one halt by the id a person gives. Neither asks what stands, and whether a
    # clear released the halt goes through `ReleaseTest.why_held`, as `halt clear` asks it.
    ("runtime/ithildin/reads.py", "_result"): False,
    ("runtime/ithildin/reads.py", "_halt"): False,
    # `ithildin dashboard` names each open firing an account halt or a strategy halt by its key's
    # folder. The firings come from `_open_firings`, which reads as `core.open_firings` does, so
    # what stands has already gone through the test, and the label reads no store.
    ("runtime/ithildin/health.py", "_kind"): False,
}
# Each function that builds a halt's own key to write it, and whether it reuses a firing only
# where `ReleaseTest.proves_held` says so. The absent lease's halt counts by the journal's entry
# number, which a clear moves on, so it keeps its own key. The account's hold names its decision,
# which halts whatever the blob says, so a clear of it releases nothing later. `held` is the hold
# `hold` returns the words of. A breaker builds the key of each hold it could write in a run only
# to name the firings a clear of its own hold carries, and writes nothing there.
RAISERS = {
    ("runtime/supervisor/hold.py", "_hold_one"): True,
    ("execution/order_path.py", "OrderPath._absent"): False,
    ("execution/holds.py", "held"): False,
    ("execution/breaker.py", "Breakers._firings"): False,
}
FOLDERS = {"account_halts_prefix", "strategy_halts_prefix"}
KEYS = {"account_halt_key", "strategy_halt_key"}


def _called(node: ast.AST) -> set[str]:
    """The last part of the name of each function `node` calls."""
    return {
        ast.unparse(n.func).rsplit(".", 1)[-1] for n in ast.walk(node) if isinstance(n, ast.Call)
    }


def _functions(node: ast.AST, where: str = "") -> dict[str, ast.FunctionDef]:
    found: dict[str, ast.FunctionDef] = {}
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.ClassDef):
            found |= _functions(child, f"{where}{child.name}.")
        elif isinstance(child, ast.FunctionDef):
            found[f"{where}{child.name}"] = child
        else:
            found |= _functions(child, where)
    return found


def _reaches(functions: dict[str, ast.FunctionDef], start: str) -> set[str]:
    """Every name `start` calls, and every name the module's functions it calls call in turn."""
    seen, todo, called = {start}, [start], set()
    while todo:
        names = _called(functions[todo.pop()])
        called |= names
        for name, _ in [(q, f) for q, f in functions.items() if q.rsplit(".", 1)[-1] in names]:
            if name not in seen:
                seen.add(name)
                todo.append(name)
    return called


def _builders(names: set[str]) -> dict[tuple[str, str], set[str]]:
    root = Path(ithildinruntime.__file__).parent
    found: dict[tuple[str, str], set[str]] = {}
    for path in sorted(root.rglob("*.py")):
        module = path.relative_to(root).as_posix()
        if module == "core/keys.py":
            continue
        functions = _functions(ast.parse(path.read_text()))
        for name, function in functions.items():
            if _called(function) & names:
                found[(module, name)] = _reaches(functions, name)
    return found


def test_only_the_tools_pull_and_clear_build_the_kill_switchs_entries() -> None:
    """The tool's pull and clear, and execution's pull on an outside order, are the only builders
    of a named switch entry, each of its own kind, and no module builds the old kinds any more,
    which the fold still reads."""
    pulls = _builders({"SwitchPullNamedEntry"})
    assert set(pulls) == {
        ("runtime/ithildin/switches.py", "switch_pull"),
        ("execution/outside_pull.py", "OutsidePulls._journal"),
    }
    clears = _builders({"SwitchClearNamedEntry"})
    assert set(clears) == {("runtime/ithildin/switches.py", "_cleared")}
    assert _builders({"SwitchPullEntry", "SwitchClearEntry"}) == {}


@pytest.mark.parametrize(
    ("names", "known", "through"),
    [(FOLDERS, READERS, "standing"), (KEYS, RAISERS, "proves_held")],
    ids=["readers", "raisers"],
)
def test_every_reader_and_raiser_of_a_halt_goes_through_the_test(
    names: set[str], known: dict[tuple[str, str], bool], through: str
) -> None:
    found = _builders(names)
    assert set(found) == set(known)
    for where, reaches in found.items():
        assert (through in reaches) is known[where], where
