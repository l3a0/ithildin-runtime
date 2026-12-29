"""The records that say whether an account has a registered sample open.

A registered sample opens and ends in the account's journal. The promotion job has to
know whether one is open, and its role reads no journal, so each of the two leaves a
record beside it, under `accounts/<account>/samples/<registration>/`.
docs/architecture/08-crosscutting-concepts.md's `##### The two records of a sample`
says the order each is written in, so a writer that stops halfway always leaves the
sample reading as open.

1. `opened.json` is a `SampleOpened`, which the opening command stores before it
   journals its `sample_opened` entry.
2. `ended.json` is a `SampleEnded`, which the supervisor stores after its
   `sample_ended` entry is in the journal, and which names that entry.

`ithildin sample open` writes the first, and `runtime.supervisor.retiring` the second.
`open_samples` below reads both, for the promotion job through `runtime.sample` and for the
`ithildin` tool, which may not import `runtime.sample`.

An opening that stopped between its two writes, and whose session has since passed, can
never be journaled. `ithildin sample withdraw` closes it with a `SampleNeverOpened` at
`ended.json`, which names no entry because the journal holds none.

A sample is open from the moment its `opened.json` is stored, and closed only by an
`ended.json` that names the same registration, and the journal entry that ended it or that
the sample never opened. Any other state counts as open, because missing input means stop: a
record that cannot be read, an end with no opening, and a key this release does not know.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from .codec import CodecError, decode
from .keys import sample_ended_key, sample_opened_key, samples_prefix
from .ports import BlobStore
from .storage import BlobMissing, StoreError

__all__ = [
    "LONGEST_SPAN",
    "MOST_TRADES",
    "REGISTERED_SIZE",
    "SAMPLE_FORMAT",
    "VERDICT_ENDS",
    "OpenSample",
    "SampleEnded",
    "SampleNeverOpened",
    "SampleOpened",
    "open_samples",
    "replays_owed",
]

SAMPLE_FORMAT = 1

# The ends that leave a sample with a verdict to give, by the cause its `sample_ended` entry
# carries: it reached its registered size, its most trades or its longest span.
REGISTERED_SIZE = "registered_size"
MOST_TRADES = "most_trades"
LONGEST_SPAN = "longest_span"
VERDICT_ENDS = frozenset({REGISTERED_SIZE, MOST_TRADES, LONGEST_SPAN})


@dataclass(frozen=True)
class SampleOpened:
    """A sample that opened, or whose opening command stopped before its journal entry."""

    format: int
    account: str
    registration: str
    # The SHA-256 of the registration's file in the release that opened the sample.
    registration_sha256: str
    at: datetime
    # The ARN AWS's STS gave for the login that opened it.
    by: str


@dataclass(frozen=True)
class SampleEnded:
    """A sample whose end the journal holds, at entry `entry`."""

    format: int
    account: str
    registration: str
    registration_sha256: str
    # The numbers of the `sample_opened` entry and of the `sample_ended` that ends it.
    opened: int
    entry: int
    at: datetime


@dataclass(frozen=True)
class SampleNeverOpened:
    """An opening no journal entry follows, which a person closed once its session had passed."""

    format: int
    account: str
    registration: str
    registration_sha256: str
    # The newest entry of the journal, which held no opening of this registration.
    through: int
    at: datetime
    # The ARN AWS's STS gave for the login that closed it, and why.
    by: str
    reason: str


@dataclass(frozen=True)
class OpenSample:
    """One sample that counts as open, and why.

    `registration` is empty where the listing could not be read, or names a folder that is no
    registration's. `unread` is true where a record is missing or could not be read, so the
    sample may have ended.
    """

    registration: str
    why: str
    unread: bool = False


def open_samples(store: BlobStore, account: str) -> tuple[OpenSample, ...]:
    """Each sample of `account` that counts as open, by its registration's name.

    Neither field ever holds what a record says, or a folder's name that is no registration's,
    because both go into the release's promotion record. The promotion job's log is public, and
    prints neither.
    """
    prefix = samples_prefix(account)
    try:
        keys = sorted(store.list(prefix, None))
    except StoreError as error:
        return (OpenSample("", f"the samples could not be listed: {error.answer}", True),)
    names = sorted({key.removeprefix(prefix).partition("/")[0] for key in keys})
    found = (_open(store, account, name, keys) for name in names)
    return tuple(one for one in found if one is not None)


def replays_owed(samples: Iterable[OpenSample]) -> list[dict[str, str]]:
    """What a release's record says it owes: a replay over each open sample's sessions.

    The sample's verdict waits for each one.
    """
    return [{"registration": one.registration, "why": one.why} for one in samples]


def _open(store: BlobStore, account: str, name: str, keys: list[str]) -> OpenSample | None:
    prefix = f"{samples_prefix(account)}{name}/"
    held = {key for key in keys if key.startswith(prefix)}
    try:
        first, last = sample_opened_key(account, name), sample_ended_key(account, name)
    except ValueError:
        return OpenSample("", "a folder of samples has no registration's name", True)
    if held - {first, last} or not held:
        return OpenSample(name, "its folder holds a key this release does not know", True)
    if first not in held:
        return OpenSample(name, "its end is stored and its opening is not", True)
    opened = _record(store, first, SampleOpened)
    if not isinstance(opened, SampleOpened):
        return OpenSample(name, f"its opening could not be read: {opened}", True)
    if (opened.format, opened.account, opened.registration) != (SAMPLE_FORMAT, account, name):
        return OpenSample(name, "its opening is another sample's or of another format", True)
    if last not in held:
        return OpenSample(name, "it has opened and has not ended")
    ended = _record(store, last, SampleEnded, SampleNeverOpened)
    if isinstance(ended, str):
        return OpenSample(name, f"its end could not be read: {ended}", True)
    if (ended.format, ended.account, ended.registration, ended.registration_sha256) != (
        SAMPLE_FORMAT,
        account,
        name,
        opened.registration_sha256,
    ):
        return OpenSample(name, "its end is another sample's or of another format", True)
    if isinstance(ended, SampleNeverOpened):
        return None
    if not 1 <= ended.opened < ended.entry:
        return OpenSample(name, "its end names no journal entry after its opening's", True)
    return None


def _record[T](store: BlobStore, key: str, *kinds: type[T]) -> T | str:
    """The record at `key`, as the first of `kinds` its fields are, or why it could not be read."""
    try:
        data = store.get(key)
    except BlobMissing:
        return "it was listed and is gone"
    except StoreError as error:
        return error.answer
    for kind in kinds:
        try:
            return decode(data, kind)
        except CodecError:
            continue
    return "it is not one this release reads"
