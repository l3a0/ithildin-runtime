"""The daily read of every entry from its own key, and each checkpoint compared with it.

A start folds from the checkpoints and no longer reads each older entry, so an
older entry that is gone or changed halts no start. The daily report reads them
all once a session, and this is that read, which its figures share. design.md's
`### Rule 8: the journal is the one numbered log` holds the rule. In short:

- The read goes on past a fault, and past a figure that halts partway, to the
  newest entry. A lost entry stays lost, so a read that ended there would find
  nothing after it on any later day.
- **A checkpoint is wrong** where its own entries fail a reader's check. No
  start uses it, so nothing waits on it but finding what wrote it.
- **The journal lost or changed an entry** where that entry fails its own read,
  and where a checkpoint whose own entries pass every check holds another entry
  at that number, or one past the newest. The supervisor stored that checkpoint
  only once it matched the journal, so the journal is what moved, and an entry
  added since the loss hides it from every other check. The book may then lack
  a fill. Its first entry's link to the entry before it is not asked, because a
  link to an entry the journal no longer holds is how a loss shows.
- **Numbers in a row that are gone or changed are one loss**, named by the
  first, so one loss is one finding on every day it stands.
- **A read the store did not answer is neither.** The next day's read compares
  again.
"""

from __future__ import annotations

from collections.abc import Generator, Iterator
from contextlib import closing
from typing import NamedTuple

from ithildinruntime.core import Halt, JournalEntry, StoreError, sha256_of

from .chain import CHECKPOINT, Fault, Journal

__all__ = ["Comparison"]


class Moved(NamedTuple):
    """The first entry of one loss or change, and how it shows."""

    seq: int
    why: str


class Comparison:
    """One read of a journal from its first entry, comparing each checkpoint on the way.

    `entries` is that read for the figures, once, and it raises what
    `Journal.read` raises, at the first fault. `finish` then reads on to the
    newest entry, and the findings are read after it.

    - `wrong` holds the last entry's number of each checkpoint that is wrong.
    - `moved` holds the first entry of each loss or change.
    - `through` is the newest number read.
    - `uncovered` is how many of the entries read sit in no checkpoint that holds
      exactly them, less those whose checkpoint the store did not give.
    - `listed` is false where the store did not list the checkpoints, so none
      was compared and `uncovered` says nothing.
    """

    def __init__(self, journal: Journal) -> None:
        self._journal = journal
        self.wrong: list[int] = []
        self.moved: list[Moved] = []
        self.through = 0
        self.uncovered = 0
        self.listed = False
        # Whether the last number judged was gone or changed, so one after it is the same loss.
        self._in_loss = False
        self._read = self._compared()
        self.entries: Iterator[tuple[JournalEntry, str]] = self._until_a_fault()

    def finish(self) -> None:
        """Read on to the newest entry. A read the store does not answer ends it there."""
        with closing(self._read) as read:
            try:
                for _ in read:
                    pass
            except StoreError:
                pass

    def _until_a_fault(self) -> Iterator[tuple[JournalEntry, str]]:
        for one in self._read:
            if isinstance(one, Halt):
                raise one
            yield one

    def _compared(self) -> Generator[tuple[JournalEntry, str] | Halt]:
        """Every entry with its hash, or the halt on it, judging each run of `CHECKPOINT`."""
        # Listed before the entries, so each one listed was stored after every entry it holds.
        try:
            ends = self._journal.checkpoints()
            self.listed = True
        except StoreError:
            ends = []
        stored = frozenset(ends)
        # The hash of each entry since the last full run, and the halt on each that has one.
        run: list[str | Halt] = []
        try:
            for one in self._journal.survey():
                if isinstance(one, Fault):
                    self.through = one.seq
                    run.append(one.halt)
                    yield one.halt
                else:
                    self.through = one[0].seq
                    run.append(one[1])
                    yield one
                if len(run) == CHECKPOINT:
                    self._judge(self.through, run, self.through in stored)
                    run = []
        except (Halt, StoreError) as error:
            # The store did not answer, or its listing holds a key no reader can take.
            self._judge(self._end_of(run), run, False)
            if isinstance(error, StoreError):
                raise
            self.moved.append(Moved(self.through + 1, error.reason))
            yield error
            return
        past = [last for last in ends if last > self.through]
        # A folder listed beside a writer can miss an entry its own key holds.
        if past and self._is_there(self.through + 1):
            past = []
        end = self._end_of(run)
        self._judge(end, run, end in past)
        for last in past:
            if last != end:
                self._judge(last, [], True)

    def _end_of(self, run: list[str | Halt]) -> int:
        """The number of the last entry a full `run` would hold."""
        return self.through - len(run) + CHECKPOINT

    def _judge(self, last: int, run: list[str | Halt], stored: bool) -> None:
        """Judge the entries of `run`, and the checkpoint at entry `last` where one is stored.

        `run` holds fewer than `CHECKPOINT` entries only where the journal ends inside it.
        """
        first = last - CHECKPOINT + 1
        lost = {n: own.reason for n, own in enumerate(run, first) if isinstance(own, Halt)}
        reached = len(run)
        self.uncovered += len(run)
        if stored:
            try:
                data = self._journal.checkpoint(last)
            except StoreError:
                self.uncovered -= len(run)
            else:
                held = [sha256_of(line) for line in data.split(b"\n")]
                if held == run:
                    self.uncovered -= len(run)
                elif self._passes(last, data):
                    reached = CHECKPOINT
                    for n, digest in enumerate(held, first):
                        own = run[n - first] if n - first < len(run) else None
                        if own != digest:
                            how = "is gone" if own is None else "is not the one it held"
                            lost.setdefault(
                                n,
                                f"entry {n} {how}, as the checkpoint at entry {last} shows, "
                                "whose entries pass every check",
                            )
                else:
                    self.wrong.append(last)
        for n in range(first, first + reached):
            if n in lost and not self._in_loss:
                self.moved.append(Moved(n, lost[n]))
            self._in_loss = n in lost

    def _is_there(self, seq: int) -> bool:
        """Whether entry `seq`'s own key holds a blob, or may, where the store did not answer."""
        try:
            return self._journal.holds(seq)
        except StoreError:
            return True

    def _passes(self, last: int, data: bytes) -> bool:
        try:
            self._journal.held_in(last, data, None)
        except Exception:
            # Bytes no reader can take are the checkpoint's fault, whatever they raise.
            return False
        return True
