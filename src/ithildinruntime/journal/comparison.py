"""The daily read of every entry from its own key, and each checkpoint compared with it.

A start folds from the checkpoints and no longer reads each older entry, so an
older entry that is gone or changed halts no start. The daily report reads them
all once a session, and this is that read, which its figures share. design.md's
`### Rule 8: the journal is the one numbered log` holds the rule. In short:

- Each checkpoint's lines are compared with the entries as read, and the
  comparison goes on to the newest entry where a figure halts partway.
- **A checkpoint is wrong** where every entry it covers passes the journal's own
  read, and it holds other bytes that fail the reader's checks. The journal is
  whole, so nothing waits on it but finding what wrote it. One past the newest
  entry that fails those checks is wrong too.
- **The journal lost or changed an entry** where its own read halts, and where a
  checkpoint whose entries pass every check holds an entry the journal does not
  hold at that number. The supervisor stored that checkpoint only once it
  matched the journal, so the journal is what moved, and an entry added since
  the loss hides it from every other check. The book may then lack a fill.
- **A read the store did not answer is neither.** That checkpoint counts as not
  good, and the next day's read compares it again.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import NamedTuple

from ithildinruntime.core import Halt, JournalEntry, StoreError, sha256_of

from .chain import CHECKPOINT, FIRST_PREV_HASH, Journal

__all__ = ["Comparison", "Moved"]


class Moved(NamedTuple):
    """The first entry the journal lost or changed, as one check found it, and how it shows."""

    seq: int
    why: str


class Comparison:
    """One read of a journal from its first entry, comparing each checkpoint on the way.

    `entries` is that read, once, and it raises what `Journal.read` raises. A
    caller that stops partway calls `finish`, and reads the findings after it.

    - `wrong` holds the last entry's number of each checkpoint that is wrong.
    - `moved` holds each entry the journal lost or changed.
    - `through` is the newest entry read, and `good` the count of checkpoints
      that hold exactly the entries read.
    - `listed` is false where the store did not list the checkpoints, so none
      was compared and `good` says nothing.
    """

    def __init__(self, journal: Journal) -> None:
        self._journal = journal
        self.wrong: list[int] = []
        self.moved: list[Moved] = []
        self.through = 0
        self.good = 0
        self.listed = False
        self.entries: Iterator[tuple[JournalEntry, str]] = self._read()

    @property
    def uncovered(self) -> int:
        """How many of the entries read sit in no checkpoint that holds exactly them."""
        return self.through - CHECKPOINT * self.good

    def finish(self) -> None:
        """Read on to the newest entry. What stops the read is in the findings, or is neither."""
        try:
            for _ in self.entries:
                pass
        except (Halt, StoreError):
            pass

    def _read(self) -> Iterator[tuple[JournalEntry, str]]:
        # Listed before the entries, so each one listed was stored after every entry it holds.
        try:
            ends = self._journal.checkpoints()
            self.listed = True
        except StoreError:
            ends = []
        stored = frozenset(ends)
        # The hashes of the entries read since the last full run, and that run's last one.
        run: list[str] = []
        link = FIRST_PREV_HASH
        try:
            for entry, digest in self._journal.read_hashed():
                self.through = entry.seq
                run.append(digest)
                if entry.seq % CHECKPOINT == 0:
                    if entry.seq in stored:
                        self._compare(entry.seq, link, run)
                    run, link = [], digest
                yield entry, digest
        except Halt as halt:
            self._move(self.through + 1, halt.reason)
            raise
        for last in ends:
            if last > self.through:
                self._past_the_end(last, link if last - CHECKPOINT <= self.through else None)

    def _compare(self, last: int, link: str, run: list[str]) -> None:
        """Compare the checkpoint that ends with entry `last` with the hashes of its entries."""
        try:
            data = self._journal.checkpoint(last)
        except StoreError:
            return
        held = [sha256_of(line) for line in data.split(b"\n")]
        if held == run:
            self.good += 1
        elif self._passes(last, data, link):
            first = last - CHECKPOINT + 1
            seq = next(n for n, (a, b) in enumerate(zip(held, run, strict=True), first) if a != b)
            self._move(
                seq,
                f"the checkpoint at entry {last} holds another entry {seq} than the journal "
                "does, and its entries pass every check",
            )
        else:
            self._wrong(last, data)

    def _past_the_end(self, last: int, link: str | None) -> None:
        """Judge a checkpoint that ends past the newest entry read."""
        gone = self.through + 1
        try:
            data = self._journal.checkpoint(last)
            # A folder listed beside a writer can miss an entry its own key holds.
            if self._journal.holds(gone):
                return
        except StoreError:
            return
        if self._passes(last, data, link):
            self._move(
                gone,
                f"entry {gone} is gone, and the checkpoint at entry {last}, whose entries pass "
                "every check, shows the journal held it",
            )
        else:
            self._wrong(last, data)

    def _wrong(self, last: int, data: bytes) -> None:
        # One stored before the loss an earlier checkpoint showed links to an entry that is gone,
        # so it fails on that link alone and is no fault of its own.
        if not (self.moved and self._passes(last, data, None)):
            self.wrong.append(last)

    def _passes(self, last: int, data: bytes, link: str | None) -> bool:
        try:
            self._journal.held_in(last, data, link)
        except Exception:
            # Bytes no reader can take are the checkpoint's fault, whatever they raise.
            return False
        return True

    def _move(self, seq: int, why: str) -> None:
        if all(seq != one.seq for one in self.moved):
            self.moved.append(Moved(seq, why))
