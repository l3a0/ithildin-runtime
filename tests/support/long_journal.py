"""A journal long enough to fill checkpoints, and the ways one of its checkpoints can be wrong.

Building one costs a fold an entry, so each length is built once and handed out
as a fresh copy.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from functools import cache
from pathlib import Path

from ithildinruntime.core import JournalEntry, decode, encode, journal_entry_key, sha256_of
from ithildinruntime.core.keys import checkpoint_key
from ithildinruntime.journal import CHECKPOINT, JOURNAL_FORMAT, Journal
from tests.support.journals import (
    ACCOUNT,
    AT,
    GLD,
    WRITER,
    Memory,
    decision,
    opening,
    placed,
    planned,
    read,
    route,
)

__all__ = [
    "WRONG",
    "checkpoint_of",
    "entry_blobs",
    "forged",
    "long_journal",
    "lose",
    "put",
    "relinked",
    "write_out",
]


def long_journal(entries: int, opened: datetime = AT, checkpoints: bool = True) -> Memory:
    """A journal of `entries`, with each checkpoint they fill unless told otherwise.

    It holds an opening, a filled order and one still going near its start, and
    reads after them.
    """
    made = Memory(entry_blobs(entries, opened))
    if checkpoints:
        Journal(made, ACCOUNT).write_checkpoints()
        made.gets = made.lists = made.creates = 0
    return made


@cache
def entry_blobs(entries: int, opened: datetime = AT) -> dict[str, bytes]:
    """The journal's own entries by key, which no caller changes."""
    store = Memory()
    journal = Journal(store, ACCOUNT, WRITER)
    view = journal.view()

    def add(record: object) -> None:
        nonlocal view
        at = opened + timedelta(seconds=view.through.seq)
        _, view = journal.record(view, placed(journal, record), at)

    add(opening())
    add(read(opened))
    done, going = planned(1, 10, GLD, at=opened), planned(2, 20, GLD, at=opened)
    add(decision(done, going, at=opened, read=2))
    for record in (*route("Filled", done), *route("PartlyFilled", going, broker="b2")):
        add(record)
    while view.through.seq < entries:
        add(read(opened + timedelta(seconds=view.through.seq)))
    return store.blobs


def checkpoint_of(store: Memory, last: int) -> bytes:
    """The bytes the checkpoint that ends with entry `last` has to hold, from the entries' keys."""
    keys = [journal_entry_key(ACCOUNT, n) for n in range(last - CHECKPOINT + 1, last + 1)]
    return b"\n".join(store.blobs[key] for key in keys)


def forged(data: bytes, at: int) -> bytes:
    """`data` with its line `at`, counted from 0, changed and every link after it worked out again.

    Each entry then passes the reader's checks and links to the one before it,
    so only the last one's hash against its own key tells it from the journal's.
    """
    lines = data.split(b"\n")
    link = None
    for n in range(at, len(lines)):
        held = decode(lines[n], JournalEntry)
        built = held.built_at + timedelta(microseconds=1) if n == at else held.built_at
        prev = held.prev_hash if link is None else link
        lines[n] = encode(JournalEntry(held.seq, held.format, built, held.body, prev))
        link = sha256_of(lines[n])
    return b"\n".join(lines)


def relinked(data: bytes) -> bytes:
    """`data` with its first entry linked to another hash and every later link worked out again."""
    link = "f" * 64
    lines = data.split(b"\n")
    for n, line in enumerate(lines):
        held = decode(line, JournalEntry)
        lines[n] = encode(JournalEntry(held.seq, held.format, held.built_at, held.body, link))
        link = sha256_of(lines[n])
    return b"\n".join(lines)


def _later_format(data: bytes) -> bytes:
    lines = data.split(b"\n")
    held = decode(lines[7], JournalEntry)
    lines[7] = encode(
        JournalEntry(held.seq, JOURNAL_FORMAT + 1, held.built_at, held.body, held.prev_hash)
    )
    return b"\n".join(lines)


def _one_line_changed(data: bytes) -> bytes:
    """One entry inside changed and still canonical, with no link after it worked out again.

    The last entry is the journal's own, so only the links between show it.
    """
    lines = data.split(b"\n")
    lines[200] = forged(data, 200).split(b"\n")[200]
    return b"\n".join(lines)


def _last_line_changed(data: bytes) -> bytes:
    return data[:-3] + b"9" + data[-2:]


# Each way a checkpoint can be wrong, as a change to the right one's bytes.
WRONG: dict[str, Callable[[bytes], bytes]] = {
    "empty": lambda data: b"",
    "cut short in a line": lambda data: data[: len(data) // 2],
    "one entry short": lambda data: data.rpartition(b"\n")[0],
    "one line over": lambda data: data + b"\n",
    "a later format": _later_format,
    "another format of the whole": lambda data: b'{"entries":[],"format":2}',
    "no text": lambda data: b"\xff\xfe" * 9,
    "nested past what a parser takes": lambda data: b"[" * 200_000 + b"\n" * (CHECKPOINT - 1),
    "its last line changed": _last_line_changed,
    "its first entry forged": lambda data: forged(data, 0),
    "an entry inside it changed alone": _one_line_changed,
    "an entry inside it forged": lambda data: forged(data, 200),
    "its last entry forged": lambda data: forged(data, CHECKPOINT - 1),
}


def put(store: Memory, last: int, data: bytes) -> None:
    """Store `data` as the checkpoint at `last`, over whatever is there."""
    key = checkpoint_key(ACCOUNT, last)
    if key in store.blobs:
        store.blobs[key] = data
    else:
        store.create(key, data, sha256_of(data))


def lose(store: Memory, *numbers: int) -> None:
    """Take entries out of the journal, as a delete the bucket refuses would."""
    for number in numbers:
        key = journal_entry_key(ACCOUNT, number)
        del store.blobs[key]
        store._keys.remove(key)


def write_out(store: Memory, root: Path) -> None:
    """Lay the blobs under `root` as `FolderStore` lays them, with no wait for the disk."""
    for key, data in store.blobs.items():
        path = root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
