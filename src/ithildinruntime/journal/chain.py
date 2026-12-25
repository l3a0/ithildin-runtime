"""The journal: one numbered, hash-chained log per broker account, read and added to.

docs/design.md's `### Rule 8: the journal is the one numbered log` gives
the rules, and docs/architecture/08-crosscutting-concepts.md's `#### How a
journal entry is hashed and checked` says how an entry is hashed. In short:

- An entry is one canonical blob at `journal/<account>/<seq>.json`, created
  once and never replaced, and an account's first entry is number 1.
- Its `prev_hash` is the SHA-256 of the stored bytes of the entry before it,
  and sixty-four zeros on the first entry. `JournalEntry.hash()` is the one
  function that computes it, and it equals the SHA-256 of the stored bytes
  only because `core.decode` refuses bytes that are not canonical.
- S3's refusal of an existing key keeps two writers from taking one number,
  and `record`, the one way an entry is added, never renumbers one itself. It
  adds the entry after the view it was handed or raises `NumberTaken`, and the
  refused writer views the journal again and decides again.
- A reader halts on bytes that are not canonical, a key whose number differs
  from the `seq` inside it, a `format` it does not know, a link that does not
  chain and a gap in the numbers.
- A checkpoint is one blob at `journal/<account>/checkpoints/<seq>.json` that
  holds the stored bytes of `CHECKPOINT` entries in a row, one a line, ending
  with entry `seq`. The supervisor writes them after the run's stop, and a
  `Journal`'s first `view` folds from them, so a start does not read each older
  entry from its own key. The entries stay the only authority: a checkpoint is
  used only once its entries pass every check above and its last one's hash is
  that of the entry at its own key. Any other reads as absent and halts nothing.
  Where a start meets a missing entry, a checkpoint past it that passes its own
  checks shows that the journal lost the entry, and that halts the start.
  08-crosscutting-concepts.md's `#### How a log is read from its start` holds
  the rules, and `comparison.py` the daily check of each checkpoint.

What an entry's body holds is in `entries.py`, the moves of an order in
`orders.py`, and the book the entries replay to in `book.py`.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable, Generator, Iterator, Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime

from ithildinruntime.core import (
    BlobMissing,
    BlobStore,
    Book,
    CodecError,
    Halt,
    JournalAck,
    JournalEntry,
    KeyExists,
    OrderRecord,
    ReleaseTest,
    StoreUnavailable,
    decode,
    encode,
    find_in,
    journal_entry_key,
    read_ahead,
    sha256_of,
    unconfirmed,
)
from ithildinruntime.core.keys import checkpoint_key

from .book import Step, View, after, empty
from .entries import Record, body_of, is_writer
from .orders import DOUBTFUL

__all__ = [
    "CHECKPOINT",
    "FIRST_PREV_HASH",
    "FIRST_SEQ",
    "FORMATS",
    "JOURNAL_FORMAT",
    "Fault",
    "Journal",
    "NumberTaken",
]

# The format this release writes, and every format it reads. A format ever
# written stays in FORMATS for good, because the book is replayed from the
# first entry, and tests/fixtures/journal holds a committed journal for each.
JOURNAL_FORMAT = 1
FORMATS = frozenset({1})

FIRST_SEQ = 1
FIRST_PREV_HASH = "0" * 64

# How many entries a checkpoint holds. It is part of the stored form: a checkpoint's key names its
# last entry, and one already written can be neither replaced nor deleted.
CHECKPOINT = 500

_ENTRY_NAME = re.compile(r"[0-9]{12}\.json")
_CHECKPOINTS = "checkpoints/"


@dataclass(frozen=True, slots=True)
class Fault:
    """An entry that is gone or that fails a reader's check, with the halt a reader raises on it.

    `seq` is 0 for a key the listing holds that is no entry's, or is out of order.
    """

    seq: int
    halt: Halt


class NumberTaken(Exception):
    """Another writer, or another call of this one, already holds this number.

    The refused writer decides its step again on what it reads, as design.md's
    `### Rule 8: the journal is the one numbered log` says. Resending the
    refused entry under another number would record a step decided on a book
    that has since moved.
    """

    def __init__(self, account: str, seq: int) -> None:
        super().__init__(f"journal {account}: entry {seq} is already taken")
        self.account = account
        self.seq = seq


class Journal:
    """One account's journal, read and added to through a `BlobStore`.

    Execution builds the one `OrderPath` holds and monitoring's `ReportStage`
    one for each daily report, each from the store and the account handed to it. No
    code outside execution, monitoring, the supervisor and the `ithildin` tool
    may import this package, which tests/test_import_rule.py holds.

    `view` reads the journal and `record` adds an entry on a view, and no
    writer in any worker adds one another way. An entry that halts a replay
    ends the account, because no entry can be deleted, so `record` applies each
    entry to its view in memory and stores nothing the fold would refuse.

    The `Journal` remembers the newest entry it has checked or stored, and the
    fold through it. A memory behind the store costs a refused create and a
    read forward, never a wrong entry, because the store's create-only rule
    decides who holds each number. The memory is trusted for the link to the
    entry before, so a store that lost entries after this `Journal` checked
    them is not caught here, and neither is an older entry a checkpoint gave.
    The daily report's full read finds such a gap. A lost newest entry halts a
    start where a checkpoint holds it and no other entry has taken its number.
    Any other is left to the bucket's refusal of deletes, its Object Lock and
    its alarm on a delete, to the daily report where a checkpoint holds it, and
    to the head comparison that is #844's.

    One `Journal` may be shared between threads. Of two that record on the same
    view, one is acknowledged and the other gets `NumberTaken`, even where both
    built the same bytes.
    """

    def __init__(self, store: BlobStore, account: str, writer: str | None = None) -> None:
        """`writer` is unique to each `Journal` that records, and a reader needs none.

        It is 32 lower case hex characters, drawn afresh at each process start,
        that name no host, path, user or account. Two that share one build the
        same bytes under one clock, and both hold the entry's acknowledgement.
        """
        self._store = store
        self._account = account
        self._writer = writer
        # The prefix every entry key of this account starts with, built by the
        # one key builder so the two cannot disagree.
        self._prefix = journal_entry_key(account, FIRST_SEQ).rpartition("/")[0] + "/"
        self._head: JournalAck | None = None
        # The newest view, and the numbers `record` has acknowledged. One
        # number is acknowledged once, so two calls never both hold it.
        self._view = empty(account, self, FIRST_PREV_HASH)
        # Whether a view has read to the newest entry once, after which none asks for a checkpoint.
        self._caught_up = False
        self._acknowledged: set[int] = set()
        self._lock = threading.Lock()
        # Held across the storage reads a view needs, so `_lock`, which an
        # append takes, never is.
        self._reading = threading.Lock()

    def head(self) -> JournalAck | None:
        """The newest entry's number and hash, or `None` for a journal with no entry.

        It reads every entry after the newest one this `Journal` has checked,
        with all of `read`'s checks.
        """
        known = self._known()
        for _ in self.read(after=known.seq if known else 0):
            pass
        return self._known()

    @property
    def writer(self) -> str:
        """The writer this journal records as, which each entry's body carries."""
        return self._writer

    def view(self, through: int | None = None) -> View:
        """One consistent reading of the journal, through its newest entry.

        Each unmatched entry and each fill in dispute a `clear` names carries the
        release test's answer, and each `outside_fill` whether the owner's blob
        confirms it, both read afresh, which the view's `book` reads.

        It reads forward from what this `Journal` has folded, to the end,
        before it returns, so nothing is acted on ahead of a later entry's
        check. An entry that halts stays unfolded and halts the next view too.
        A call with nothing new costs one listing. Until a call has once reached
        the newest entry, each folds from the checkpoints past what is folded
        first, so a start that a failed read cut off goes on from the next one.
        It halts where a checkpoint shows the journal lost an entry whose own
        key it had to read.

        `through` gives the reading at an earlier entry, folded from the first
        with nothing past it checked or folded, which at a verdict's `book` is
        the book it was given on. It halts past the end.
        """
        if through is not None:
            return self._released(self._view_at(through))
        with self._reading:
            with self._lock:
                found = self._view
            if not self._caught_up:
                found = self._from_checkpoints(found)
            for entry, digest in self._read_on(found.through):
                found = self._keep(after(found, entry), digest)
            self._caught_up = True
        return self._released(found)

    def _released(self, view: View) -> View:
        """`view` with the release test's answer for each entry of its own a later `clear` names.

        Those are the unmatched entries and the fills in dispute, as
        `View.entry_clears` gives them. It also carries, for each `outside_fill`,
        whether the owner's blob confirms it, which the hard caps never relax.
        The store is read only where such an entry stands, so a journal with none
        costs nothing more.
        Where one does, each view reads the caps once, each release blob a later
        clear names, once for each entry that names it, and each confirmation.
        A released entry stays in `unmatched` or `disputes` and an
        `outside_fill` stays for good, so that count grows with the entries ever
        released or confirmed.
        The answers are read afresh at each view, because the owner's caps and
        blobs can change with no entry. The view keeps the refusal of a read
        the store did not answer, so a caller can try again and count it.
        """
        # Only a clear journaled after the entry counts, so one written before it, such as with
        # a mistyped number, releases nothing. Each entry's number is its own firing, so one
        # test, and one read of the caps, serves every entry.
        named: dict[str, tuple[str | None, ...]] = {}
        for seq, clears in view.entry_clears.items():
            later = clears.get(str(seq))
            if later is not None:
                named[str(seq)] = later
        confirmations = view.confirmations
        if not named and not confirmations:
            return view
        read = find_in(self._store.get)
        unread: StoreUnavailable | None = None

        def find(key: str) -> bytes | None:
            nonlocal unread
            try:
                return read(key)
            except StoreUnavailable as error:
                unread = error
                raise

        test = ReleaseTest(find, self._account, named)
        answers = {int(firing): test.why_held(firing) for firing in named}
        for seq, said in confirmations.items():
            answers[seq] = unconfirmed(find, self._account, said)
        # A refusal that left no entry held, such as of one of two clears' blobs, holds no book.
        held = any(why is not None for why in answers.values())
        return view.releasing(answers, unread if held else None)

    def replay(self) -> Book:
        """The book through the newest entry."""
        return self.view().book

    def in_doubt(self) -> tuple[OrderRecord, ...]:
        """Each order that may or may not be with the broker, in the order they were planned."""
        return tuple(o for o in self.view().live.values() if o.state in DOUBTFUL)

    def record(self, view: View, record: Record, at: datetime) -> tuple[JournalAck, View]:
        """Add one record on `view`, and return its acknowledgement and the view after it.

        The entry is the one after `view` and no other, so a step is stored
        only on the reading it was decided on. `at` is the writer's own clock
        read. It halts, storing nothing, where the fold would refuse the entry,
        and where this `Journal` has no writer or did not give the view.
        Another writer's entry at that number, or another call's, raises
        `NumberTaken`, for the caller to view again and decide again. A store
        that does not answer raises `StoreUnavailable`, and the same call is
        then safe to repeat, because it builds the same bytes. Only an append
        the store acknowledged moves the fold.
        """
        if not is_writer(self._writer):
            raise Halt(f"journal {self._account}: its writer is {self._writer!r}, no writer")
        if not isinstance(view, View) or view._owner is not self:
            raise Halt(f"journal {self._account}: the view is not one this journal gave")
        try:
            entry = self._build(body_of(record, self._writer), at, view.through)
        except CodecError as error:
            raise Halt(
                f"journal {self._account}: entry {view.through.seq + 1} cannot be written: {error}"
            ) from None
        step = after(view, entry)
        ack = self._append(entry)
        with self._lock:
            if ack.seq in self._acknowledged:
                raise NumberTaken(self._account, ack.seq)
            self._acknowledged.add(ack.seq)
        return ack, self._keep(step, ack.entry_hash)

    def checkpoints(self, after: int = 0) -> list[int]:
        """The last entry's number of each checkpoint stored past entry `after`, in order.

        A key no checkpoint sits at is left out, since no reader would use it.
        """
        prefix = self._prefix + _CHECKPOINTS
        start = checkpoint_key(self._account, after) if after else None
        listed = self._store.list(prefix, start)
        names = [key[len(prefix) :] for key in listed if key.startswith(prefix)]
        ends = [int(name[:12]) for name in names if _ENTRY_NAME.fullmatch(name)]
        return [last for last in ends if last > 0 and last % CHECKPOINT == 0]

    def checkpoint(self, last: int) -> bytes:
        """The bytes of the checkpoint that ends with entry `last`, unchecked."""
        return self._store.get(checkpoint_key(self._account, last))

    def holds(self, seq: int) -> bool:
        """Whether entry `seq`'s own key holds a blob, unchecked."""
        try:
            self._store.get(journal_entry_key(self._account, seq))
        except BlobMissing:
            return False
        return True

    def held_in(
        self, last: int, data: bytes, link: str | None
    ) -> tuple[tuple[JournalEntry, str], ...]:
        """The entries of the checkpoint `data` that ends with entry `last`, each with its hash.

        It halts unless they are `CHECKPOINT` entries that pass the reader's
        checks and link one to the next, the first to the hash `link`. A `link`
        of `None` leaves the first one's link unchecked.
        """
        lines = data.split(b"\n")
        if len(lines) != CHECKPOINT:
            raise Halt(
                f"journal {self._account}: the checkpoint at entry {last} holds {len(lines)} "
                f"lines, not {CHECKPOINT}"
            )
        held = []
        for seq, line in enumerate(lines, last - CHECKPOINT + 1):
            entry = self._checked(seq, line) if link is None else self._linked(seq, link, line)
            # `entry.hash()` without encoding the entry again, since the read of it has just
            # refused any bytes but its canonical ones.
            link = sha256_of(line)
            held.append((entry, link))
        return tuple(held)

    def passes(self, last: int, data: bytes) -> bool:
        """Whether the checkpoint `data` ending with entry `last` passes a reader's checks alone.

        They leave out its first entry's link and its last one's own key. The
        supervisor stores a checkpoint only where both agree, so where this
        passes and the journal differs, it is the journal that moved.
        """
        try:
            self.held_in(last, data, None)
        except Halt:
            return False
        return True

    def write_checkpoints(self) -> list[int]:
        """Store each checkpoint the journal's entries fill and that is not there, and name them.

        Each entry is read from its own key and checked as a reader checks it,
        and the blob is stored only where a start's own check of it passes,
        because nothing can replace or delete a wrong one. It is created only
        where its key holds nothing. Its bytes follow from the entries alone, so
        another writer's at the same key is the same. The first fault raises,
        and what is left is made up by the next call.
        """
        newest = self.view().through.seq
        stored = set(self.checkpoints())
        made = []
        for last in range(CHECKPOINT, newest + 1, CHECKPOINT):
            if last in stored:
                continue
            on = JournalAck(last - CHECKPOINT, self._hash_of(last - CHECKPOINT))
            data = b"\n".join(line for _, line in self._by_own_keys(on, last))
            self._proved(on, last, data)
            try:
                self._store.create(checkpoint_key(self._account, last), data, sha256_of(data))
            except KeyExists:
                continue
            made.append(last)
        return made

    def _from_checkpoints(self, found: View) -> View:
        """The view after the newest checkpoint, from `found`.

        Each run of entries whose checkpoint is missing or fails its check is
        read from the entries' own keys, and the next checkpoint is used after
        it. Where an entry's own key holds nothing it stops there, unless a
        checkpoint shows the journal lost it, because only the listing the
        caller reads next tells a gap from the journal's end.
        """
        ends = self.checkpoints(found.through.seq)
        for last in ends:
            while (seq := found.through.seq) < last:
                if seq == last - CHECKPOINT:
                    try:
                        held = self._proved(found.through, last, self.checkpoint(last))
                    except Exception:
                        # Whatever is wrong with a checkpoint, its entries' own keys still hold
                        # them, and nothing can remove it, so it may stop no start.
                        held = None
                    if held is not None:
                        for entry, digest in held:
                            self._advance(JournalAck(entry.seq, digest))
                            found = self._keep(after(found, entry), digest)
                        continue
                # To the end of this run, which is where the next checkpoint could start.
                run = seq - seq % CHECKPOINT + CHECKPOINT
                try:
                    for entry, _ in self._by_own_keys(found.through, run):
                        digest = entry.hash()
                        self._advance(JournalAck(entry.seq, digest))
                        found = self._keep(after(found, entry), digest)
                except BlobMissing:
                    self._check_not_lost(found.through.seq + 1, [end for end in ends if end >= run])
                    return found
        return found

    def _check_not_lost(self, gone: int, ends: list[int]) -> None:
        """Halt where a checkpoint past entry `gone`, whose own key holds nothing, shows its loss.

        A fold short of it would lack what the journal held, and the next entry
        recorded would take a lost one's number and hide the loss. A checkpoint
        is stored only after each entry it holds, so a journal that lost nothing
        never asks. A read the store does not answer raises, because a start
        that went on without it could go on past a loss.
        """
        for last in ends:
            if not self.holds(last) and self.passes(last, self.checkpoint(last)):
                raise Halt(
                    f"journal {self._account}: entry {gone} is gone, and the checkpoint at entry "
                    f"{last}, whose entries pass every check, shows the journal went on past it"
                )

    def _proved(
        self, on: JournalAck, last: int, data: bytes
    ) -> tuple[tuple[JournalEntry, str], ...]:
        """The entries of the checkpoint `data` that ends with entry `last`, or a halt.

        They are proved to be the journal's before any is given: they chain on
        from `on`, and the last one's hash is that of the entry read from its
        own key.
        """
        held = self.held_in(last, data, on.entry_hash)
        own = self._store.get(journal_entry_key(self._account, last))
        if held[-1][1] != sha256_of(own):
            raise Halt(
                f"journal {self._account}: the checkpoint at entry {last} ends with another "
                f"entry than the journal holds there"
            )
        return held

    def _by_own_keys(self, on: JournalAck, last: int) -> Iterator[tuple[JournalEntry, bytes]]:
        """Each entry after `on` through `last` with its bytes, read by its number and checked.

        It lists nothing. An entry whose key holds nothing raises `BlobMissing`.
        """
        link = on.entry_hash
        numbers = range(on.seq + 1, last + 1)
        keys = [journal_entry_key(self._account, seq) for seq in numbers]
        with closing(read_ahead(self._store.get, keys)) as blobs:
            for seq, (_, take) in zip(numbers, blobs, strict=True):
                data = take()
                entry = self._linked(seq, link, data)
                link = entry.hash()
                yield entry, data

    def _view_at(self, through: int) -> View:
        if isinstance(through, bool) or not isinstance(through, int) or through < 0:
            raise ValueError(f"through {through!r} is not an entry number or 0")
        found = empty(self._account, self, FIRST_PREV_HASH)
        if through == 0:
            return found
        for entry, digest in self._read_on(found.through):
            found = after(found, entry).keep(digest)
            if entry.seq == through:
                return found
        raise Halt(f"journal {self._account}: entry {through} is missing")

    def _keep(self, step: Step, entry_hash: str) -> View:
        """The view after a stored entry, which becomes the newest where it is."""
        made = step.keep(entry_hash)
        with self._lock:
            if made.through.seq > self._view.through.seq:
                self._view = made
        return made

    def _build(
        self, body: Mapping[str, object], built_at: datetime, on: JournalAck | None = None
    ) -> JournalEntry:
        """The next entry for `body`, chained to the entry `on`.

        With no `on` it is the newest entry this `Journal` knows, which reads
        the journal only when it knows no entry yet. The entry is built once
        and resent unchanged on a retry, so a live writer recognises its own
        earlier attempt by its bytes. The codec refuses a body that is not
        plain JSON values, here rather than at the write.
        """
        head = on or self._known() or self.head()
        entry = JournalEntry(
            seq=head.seq + 1 if head else FIRST_SEQ,
            format=JOURNAL_FORMAT,
            built_at=built_at,
            body=body,
            prev_hash=head.entry_hash if head else FIRST_PREV_HASH,
        )
        encode(entry)
        return entry

    def _append(self, entry: JournalEntry) -> JournalAck:
        """Store `entry` at its number's key, and return its number and hash.

        It halts, storing nothing, on an entry that does not chain to the entry
        before it, as stored or as this `Journal` remembers it, since a
        create-only entry with a wrong link breaks the chain for good. An
        existing key holding these same bytes is this writer's own earlier
        attempt whose answer was lost, so the append is done. One holding other
        bytes raises `NumberTaken`, once this `Journal` has read forward past
        it, so its next entry takes the next free number. A key refused as
        existing and then missing halts, because the bucket refuses deletes. A
        store that does not answer raises `StoreUnavailable`, and resending the
        same entry is then safe.
        """
        if entry.format not in FORMATS:
            raise Halt(
                f"journal {self._account}: entry {entry.seq} has format {entry.format}, "
                f"which this release does not read"
            )
        self._check_link(entry)
        data = encode(entry)
        digest = entry.hash()
        key = journal_entry_key(self._account, entry.seq)
        try:
            self._store.create(key, data, digest)
        except KeyExists:
            try:
                stored = self._store.get(key)
            except BlobMissing:
                raise Halt(
                    f"journal {self._account}: entry {entry.seq} was refused as existing "
                    f"and then missing"
                ) from None
            if stored != data:
                self.head()
                raise NumberTaken(self._account, entry.seq) from None
        ack = JournalAck(seq=entry.seq, entry_hash=digest)
        self._advance(ack)
        return ack

    def read(self, after: int = 0) -> Iterator[JournalEntry]:
        """Every entry numbered above `after`, in order, each checked before it is yielded.

        With no `after` the walk starts at the first entry, which is the full
        check. A later `after` checks the first entry's link against the
        stored bytes of entry `after`, so the chain is checked from there on.
        It halts on bytes that are not canonical, a key whose number differs
        from the `seq` inside it, a format it does not know, a link that does
        not chain, a gap in the numbers, a key listed at or below the entry
        last read and a key that is not an entry's. A number the listing left
        out is a gap where its own key holds nothing.
        Checkpoints, which sit under the same prefix, are skipped, so every
        entry comes from its own key.
        """
        for entry, _ in self.read_hashed(after):
            yield entry

    def read_hashed(self, after: int = 0) -> Iterator[tuple[JournalEntry, str]]:
        """`read`, with each entry's hash beside it."""
        if isinstance(after, bool) or not isinstance(after, int) or after < 0:
            raise ValueError(f"after {after!r} is not an entry number or 0")
        yield from self._read_on(JournalAck(after, self._hash_of(after)))

    def survey(self) -> Iterator[tuple[JournalEntry, str] | Fault]:
        """`read_hashed` from the first entry, going on past each entry that would halt it.

        Such an entry is a `Fault` in its place, and the one after it is checked
        without its link, because the hash it has to carry is not known. A key
        that is no entry's is a `Fault` too, and is passed over. It ends at a
        gap of more than `CHECKPOINT` numbers, because each is asked for alone
        and one stray key with a large number would keep it asking for hours.
        It raises what the store does.
        """
        return self._each(JournalAck(0, FIRST_PREV_HASH))

    def _read_on(self, on: JournalAck) -> Iterator[tuple[JournalEntry, str]]:
        """Every entry after `on` with its hash. `on`'s is trusted as the first one's link."""
        with closing(self._each(on)) as found:
            for one in found:
                if isinstance(one, Fault):
                    raise one.halt
                entry, digest = one
                self._advance(JournalAck(seq=entry.seq, entry_hash=digest))
                yield one

    def _each(self, on: JournalAck) -> Generator[tuple[JournalEntry, str] | Fault]:
        """Every entry after `on` with its hash, or its fault, as `survey` says."""
        seq = on.seq
        link: str | None = on.entry_hash
        start = journal_entry_key(self._account, seq) if seq else None
        checkpoints = self._prefix + _CHECKPOINTS
        listed = self._store.list(self._prefix, start)
        keys = [key for key in listed if not key.startswith(checkpoints)]
        with closing(read_ahead(self._store.get, keys)) as blobs:
            for key, take in blobs:
                try:
                    number = self._number_of(key, seq)
                except Halt as halt:
                    yield Fault(0, halt)
                    continue
                # A folder listed while a writer adds to it can show an entry
                # and miss the one before it, so the missing one is asked for
                # by its own key before its gap halts.
                while seq < number:
                    seq += 1
                    try:
                        data = (
                            self._taken(key, take) if seq == number else self._unlisted(seq, number)
                        )
                        entry = (
                            self._checked(seq, data)
                            if link is None
                            else self._linked(seq, link, data)
                        )
                    except Halt as halt:
                        link = None
                        yield Fault(seq, halt)
                        if number - seq > CHECKPOINT:
                            return
                        continue
                    link = entry.hash()
                    yield entry, link

    def _number_of(self, key: str, seq: int) -> int:
        """The entry number the listed `key` names, which has to be past entry `seq`."""
        if not key.startswith(self._prefix):
            raise Halt(f"journal {self._account}: the listing returned {key}")
        name = key[len(self._prefix) :]
        if not _ENTRY_NAME.fullmatch(name):
            raise Halt(f"journal {self._account}: {key} is not an entry's key")
        number = int(name[:12])
        if number <= seq:
            raise Halt(f"journal {self._account}: the listing returned {key} after entry {seq}")
        return number

    def _check_link(self, entry: JournalEntry) -> None:
        if isinstance(entry.seq, bool) or not isinstance(entry.seq, int) or entry.seq < FIRST_SEQ:
            raise Halt(f"journal {self._account}: {entry.seq!r} is not an entry number")
        if entry.prev_hash != self._hash_of(entry.seq - 1):
            raise Halt(
                f"journal {self._account}: entry {entry.seq}'s prev_hash does not "
                f"match the SHA-256 of entry {entry.seq - 1}'s stored bytes"
            )

    def _hash_of(self, seq: int) -> str:
        """The hash entry `seq + 1` must carry: entry `seq`'s, or the zeros before the first."""
        if seq == 0:
            return FIRST_PREV_HASH
        known = self._known()
        if known is not None and known.seq == seq:
            return known.entry_hash
        key = journal_entry_key(self._account, seq)
        try:
            data = self._store.get(key)
        except BlobMissing:
            raise Halt(f"journal {self._account}: entry {seq} is missing") from None
        return self._checked(seq, data).hash()

    def _taken(self, key: str, take: Callable[[], bytes]) -> bytes:
        try:
            return take()
        except BlobMissing:
            raise Halt(f"journal {self._account}: {key} was listed and then missing") from None

    def _unlisted(self, seq: int, listed: int) -> bytes:
        """Entry `seq`'s bytes, which the listing left out before entry `listed`."""
        try:
            return self._store.get(journal_entry_key(self._account, seq))
        except BlobMissing:
            raise Halt(
                f"journal {self._account}: entry {seq} is missing, "
                f"and the next key is entry {listed}"
            ) from None

    def _linked(self, seq: int, link: str, data: bytes) -> JournalEntry:
        """Entry `seq` from `data`, checked, and linked to the entry before it by its hash."""
        entry = self._checked(seq, data)
        if entry.prev_hash != link:
            raise Halt(
                f"journal {self._account}: entry {seq}'s prev_hash does not "
                f"match the SHA-256 of entry {seq - 1}'s stored bytes"
            )
        return entry

    def _checked(self, seq: int, data: bytes) -> JournalEntry:
        """Entry `seq`'s stored bytes, read back with the reader's three checks."""
        # A blob that decodes holds an integer format, so this one check
        # covers every format the decode below could accept.
        written = _written_format(data)
        if written is not None and written not in FORMATS:
            raise Halt(
                f"journal {self._account}: entry {seq} has format {written}, "
                f"which this release does not read"
            )
        try:
            entry = decode(data, JournalEntry)
        except CodecError as error:
            raise Halt(
                f"journal {self._account}: entry {seq} is not a canonical journal entry: {error}"
            ) from None
        if entry.seq != seq:
            raise Halt(f"journal {self._account}: the key of entry {seq} holds seq {entry.seq}")
        return entry

    def _known(self) -> JournalAck | None:
        with self._lock:
            return self._head

    def _advance(self, ack: JournalAck) -> None:
        with self._lock:
            if self._head is None or ack.seq > self._head.seq:
                self._head = ack


def _written_format(data: bytes) -> int | None:
    """The `format` a blob names, read before decoding, so a later format's halt names it.

    A blob in a format this release does not know may hold fields this
    release cannot decode, and its halt should say the format rather than
    that the bytes are not canonical.
    """
    try:
        parsed = json.loads(data)
    except (ValueError, RecursionError):
        return None
    if isinstance(parsed, dict):
        written = parsed.get("format")
        if isinstance(written, int) and not isinstance(written, bool):
            return written
    return None
