"""Whether a registered sample is open, which decides what a release owes, for #910.

The promotion to paper records the replay each release owes a sample that is open, and holds no
release back for one. These hold when a sample counts as open.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ithildinruntime.adapters import FolderStore
from ithildinruntime.core import (
    SAMPLE_FORMAT,
    SampleEnded,
    SampleNeverOpened,
    SampleOpened,
    StoreError,
    encode,
    sample_ended_key,
    sample_opened_key,
    sha256_of,
)
from ithildinruntime.runtime import sample

ROOT = Path(__file__).resolve().parents[1]
ACCOUNT = "paper1"
NAME = "chan-1"
AT = datetime(2027, 1, 4, 13, 0, tzinfo=UTC)
SHA = "a" * 64
OPENED = SampleOpened(SAMPLE_FORMAT, ACCOUNT, NAME, SHA, AT, "arn:aws:sts::1:assumed-role/a/b")
ENDED = SampleEnded(SAMPLE_FORMAT, ACCOUNT, NAME, SHA, 40, 90, AT)
WITHDRAWN = SampleNeverOpened(SAMPLE_FORMAT, ACCOUNT, NAME, SHA, 40, AT, OPENED.by, "a crash")
OPENED_KEY, ENDED_KEY = sample_opened_key(ACCOUNT, NAME), sample_ended_key(ACCOUNT, NAME)


def _put(store: FolderStore, key: str, record: object) -> None:
    data = record if isinstance(record, bytes) else encode(record)
    store.create(key, data, sha256_of(data))


def test_an_account_with_no_sample_has_none_open(tmp_path: Path) -> None:
    store = FolderStore(tmp_path)
    _put(store, "accounts/paper1/caps.json", b"{}")
    # Another account's sample is not this one's.
    _put(store, sample_opened_key("paper2", NAME), OPENED)
    assert sample.open_samples(store, ACCOUNT) == ()
    assert sample.sample_open(store, ACCOUNT) is False


def test_3_an_opening_alone_is_open_and_one_with_its_end_is_closed(tmp_path: Path) -> None:
    store = FolderStore(tmp_path)
    _put(store, OPENED_KEY, OPENED)
    assert sample.sample_open(store, ACCOUNT)
    (one,) = sample.open_samples(store, ACCOUNT)
    assert one == sample.OpenSample(NAME, "it has opened and has not ended")
    _put(store, ENDED_KEY, ENDED)
    assert sample.open_samples(store, ACCOUNT) == ()
    # The next registration's opening is read on its own.
    _put(store, sample_opened_key(ACCOUNT, "chan-2"), replace(OPENED, registration="chan-2"))
    assert [one.registration for one in sample.open_samples(store, ACCOUNT)] == ["chan-2"]


def test_a_withdrawn_opening_is_closed_and_one_of_another_file_is_not(tmp_path: Path) -> None:
    store = FolderStore(tmp_path)
    _put(store, OPENED_KEY, OPENED)
    _put(store, ENDED_KEY, WITHDRAWN)
    assert sample.open_samples(store, ACCOUNT) == ()
    sha = {"registration_sha256": "b" * 64}
    for n, change in enumerate(({"registration": "chan-9"}, {"account": "p"}, {"format": 9}, sha)):
        other = FolderStore(tmp_path / str(n))
        _put(other, OPENED_KEY, OPENED)
        _put(other, ENDED_KEY, replace(WITHDRAWN, **change))
        assert [one.unread for one in sample.open_samples(other, ACCOUNT)] == [True], change


@pytest.mark.parametrize(
    ("opened", "ended", "why", "unread"),
    [
        # The opening is stored first and no role may delete it, so its record was lost.
        (None, ENDED, "its end is stored and its opening is not", True),
        (b"{", None, "its opening could not be read: it is not one this release reads", True),
        (b"{", ENDED, "its opening could not be read: it is not one this release reads", True),
        (replace(OPENED, format=2), ENDED, "its opening is another sample's", True),
        (replace(OPENED, account="paper2"), ENDED, "its opening is another sample's", True),
        (replace(OPENED, registration="chan-2"), ENDED, "its opening is another sample's", True),
        (OPENED, b"", "its end could not be read: it is not one this release reads", True),
        (OPENED, replace(ENDED, format=2), "its end is another sample's", True),
        (OPENED, replace(ENDED, account="paper2"), "its end is another sample's", True),
        (OPENED, replace(ENDED, registration="chan-2"), "its end is another sample's", True),
        (OPENED, replace(ENDED, registration_sha256="b" * 64), "its end is another", True),
        (OPENED, replace(ENDED, opened=0), "its end names no journal entry", True),
        (OPENED, replace(ENDED, entry=40), "its end names no journal entry", True),
    ],
)
def test_3_each_half_written_or_unreadable_state_is_open(
    tmp_path: Path, opened: object, ended: object, why: str, unread: bool
) -> None:
    store = FolderStore(tmp_path)
    if opened is not None:
        _put(store, OPENED_KEY, opened)
    if ended is not None:
        _put(store, ENDED_KEY, ended)
    (one,) = sample.open_samples(store, ACCOUNT)
    assert one.registration == NAME and one.unread is unread
    assert one.why.startswith(why), one.why
    # This goes into the release's promotion record, so it carries nothing a sample's record says.
    assert "assumed-role" not in str(one) and len(one.why) < 90
    assert sample.sample_open(store, ACCOUNT)


@pytest.mark.parametrize("key", ["chan-1/notes.json", "chan-1/opened.json/x", "Chan/opened.json"])
def test_3_a_key_this_release_does_not_know_is_open(tmp_path: Path, key: str) -> None:
    store = FolderStore(tmp_path)
    _put(store, f"accounts/paper1/samples/{key}", OPENED)
    (one,) = sample.open_samples(store, ACCOUNT)
    # A folder that is no registration's could hold any text, so its name is never kept.
    assert one.unread and one.registration == ("chan-1" if key.startswith("chan-1/") else "")
    assert "Chan" not in str(one)


@pytest.mark.parametrize("fails", ["list", OPENED_KEY, ENDED_KEY])
def test_3_a_read_the_store_refuses_is_open(tmp_path: Path, fails: str) -> None:
    class Refusing(FolderStore):
        def list(self, prefix: str, after: str | None):
            if fails == "list":
                raise StoreError(prefix, "403 AccessDenied")
            return super().list(prefix, after)

        def get(self, key: str) -> bytes:
            if key == fails:
                raise StoreError(key, "403 AccessDenied")
            return super().get(key)

    _put(FolderStore(tmp_path), OPENED_KEY, OPENED)
    _put(FolderStore(tmp_path), ENDED_KEY, ENDED)
    (one,) = sample.open_samples(Refusing(tmp_path), ACCOUNT)
    assert one.unread and "403 AccessDenied" in one.why
    assert one.registration == ("" if fails == "list" else NAME)


def test_sample_open_answers_from_open_samples(monkeypatch) -> None:
    # The promotion job calls `open_samples`, and `sample_open` answers from the same function, so
    # the two never answer apart.
    for found in ((), (sample.OpenSample(NAME, "it has opened"),)):
        monkeypatch.setattr(sample, "open_samples", lambda store, account, found=found: found)
        assert sample.sample_open(FolderStore(ROOT), ACCOUNT) is bool(found)
