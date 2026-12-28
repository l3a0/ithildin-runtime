"""The loss stop's state as the journal holds it, worked out from four kinds of entry.

docs/architecture/06-runtime.md's `#### What happens when the stop fires` says
why each rule holds. The fold keeps every `stop_fired`, `stop_stored` and
`stop_cleared` entry, and every `verdict` that read the day's loss past its
stop, by its number, and `latched` reads them in order.

1. A past `verdict` belongs to the firing standing when it was journaled, or
   else to the first `stop_fired` after it. Until one comes it stands alone.
2. A `stop_fired` is refused while a firing stands, so at most one stands.
3. A `stop_stored` is refused unless it names the standing firing, which has
   none yet, and a tag no covered firing's blob had.
4. A `stop_cleared` is refused unless it names the standing firing, whose
   `stop_stored` is before it. It covers that firing and its verdicts.

`read_firing` reads the blob, through a callable its caller gives, and raises
`NoFiringHeld` where its bytes hold no firing of the account. `read_stop`
decides the stop's state from it and the fold, for `execution.latch` and for
`ithildin status` alike, and the submit's last checks in `execution.controls`
read the blob through it too. The latch adds only the firings its process holds
in memory, which no other reader can see.

`owed` decides the one write that completes a firing, from this state and the
tag of the blob at `accounts/<account>/stop.json`, and `verdict_firing`,
`stop_blob` and `orphan_firing` build what that write holds. Both completers
call them: the latch's settle in `execution`, and `ithildin stop clear` in
`runtime.ithildin`, which completes a firing before it clears it. So the two
cannot complete a firing two ways.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import TYPE_CHECKING

from ithildinruntime.core import (
    BlobMissing,
    CodecError,
    Halt,
    StopBlob,
    StopState,
    StoreError,
    code_of,
    decode,
)

from .entries import (
    Record,
    StopClearedEntry,
    StopFiredEntry,
    StopStoredEntry,
    VerdictEntry,
    record_of,
)

if TYPE_CHECKING:
    from .chain import Journal

__all__ = [
    "LATCH_KINDS",
    "Firing",
    "Latched",
    "NoFiringHeld",
    "Owed",
    "is_latch_entry",
    "latched",
    "orphan_firing",
    "owed",
    "read_firing",
    "read_stop",
    "refusal",
    "stop_blob",
    "stop_spans",
    "verdict_firing",
]

LATCH_KINDS = (StopFiredEntry, StopStoredEntry, StopClearedEntry)


@dataclass(frozen=True)
class Firing:
    """The standing firing: its entry, its `stop_stored` where one came, and its verdicts."""

    seq: int
    entry: StopFiredEntry
    stored: StopStoredEntry | None = None
    verdicts: tuple[int, ...] = ()


@dataclass(frozen=True)
class Latched:
    """What the journal says of the loss stop.

    - `standing` is the firing no clear covers, or `None`.
    - `alone` holds each past verdict that belongs to no firing, by number.
    - `tags` maps each tag a `stop_stored` named to the firing it named, and
      `covered` holds those of the firings a clear covered.
    - `firings` maps each firing's id to its entry, and `entries` holds the
      number of each entry of the three kinds, which move no book.
    """

    standing: Firing | None = None
    alone: tuple[tuple[int, VerdictEntry], ...] = ()
    tags: dict[str, int] = field(default_factory=dict)
    covered: frozenset[str] = frozenset()
    firings: dict[str, int] = field(default_factory=dict)
    entries: frozenset[int] = frozenset()

    @property
    def fired(self) -> bool:
        """Whether the journal alone holds the stop fired."""
        return self.standing is not None or bool(self.alone)


class NoFiringHeld(Exception):
    """The loss stop's blob was read, and its bytes hold no firing of the account.

    `holds` says what they hold, in words with none of the blob's own text.
    """

    def __init__(self, holds: str) -> None:
        super().__init__(f"its blob {holds}")
        self.holds = holds


def read_firing(read: Callable[[], bytes], account: str) -> StopBlob:
    """The firing the blob `read` gives holds, or `NoFiringHeld` where it holds none of `account`.

    An error `read` raises passes through, `BlobMissing` included.
    """
    try:
        blob = decode(read(), StopBlob)
    except CodecError as error:
        raise NoFiringHeld(f"holds no firing this release reads: {code_of(error)}") from None
    if blob.account != account:
        raise NoFiringHeld("holds a firing of another account")
    return blob


def read_stop(
    latch: Latched, read: Callable[[], bytes], account: str
) -> tuple[StopState, BaseException | None]:
    """The loss stop's state from the journal and its blob, as execution and the tool read it.

    `read` reads the blob at `loss_stop_key`, raising `BlobMissing` where none
    is stored. The stop reads as fired where the journal holds a firing or a
    past verdict, or where the blob is stored, such as a cleared firing's blob a
    delete did not remove. A blob that cannot be read reads as unreadable
    whatever else is found, because an unreadable stop holds the close after a
    broker's trade too, and the error comes back beside it. So does a blob whose
    bytes hold no firing of `account`, whose error is a `NoFiringHeld`, by which
    a reader that says how to clear the stop tells it from a blob the store did
    not give. The latch adds the firings its process holds in memory, which no
    other reader can see.
    """
    try:
        read_firing(read, account)
    except BlobMissing:
        found = False
    except Exception as error:
        return StopState.UNREADABLE, error
    else:
        found = True
    return (StopState.FIRED if latch.fired or found else StopState.ABSENT), None


def is_latch_entry(record: object) -> bool:
    """Whether the fold keeps this record for the stop: a stop kind, or a past verdict."""
    if isinstance(record, VerdictEntry):
        return record.verdict.loss.past
    return isinstance(record, LATCH_KINDS)


def refusal(state: Latched, seq: int, record: Record) -> str | None:
    """Why the fold refuses entry `seq`, of one of the stop's kinds, or `None` where it takes it."""
    standing = state.standing
    match record:
        case StopFiredEntry():
            if standing is not None:
                return f"entry {seq} fires the loss stop, and entry {standing.seq} stands already"
            if record.firing in state.firings:
                return (
                    f"entry {seq} fires the loss stop under the id entry "
                    f"{state.firings[record.firing]} took"
                )
        case StopStoredEntry():
            if standing is None or standing.seq != record.fired:
                return f"entry {seq} stores entry {record.fired}, which is no firing that stands"
            if standing.stored is not None:
                return f"entry {seq} stores entry {record.fired}, whose blob is stored already"
            if record.etag in state.covered:
                return f"entry {seq} names a tag a covered firing's blob had"
        case StopClearedEntry():
            if standing is None or standing.seq != record.fired:
                return f"entry {seq} clears entry {record.fired}, which is no firing that stands"
            if standing.stored is None:
                return f"entry {seq} clears entry {record.fired}, whose blob was never stored"
        case _:
            pass
    return None


def latched(kept: Iterable[tuple[int, Record]]) -> Latched:
    """The stop's state after each entry the fold kept for it, oldest first.

    Each was checked by `refusal` when it was folded, so none is refused here.
    """
    state = Latched()
    standing: Firing | None = None
    alone: list[tuple[int, VerdictEntry]] = []
    tags: dict[str, int] = {}
    covered: set[str] = set()
    firings: dict[str, int] = {}
    entries: set[int] = set()
    for seq, record in kept:
        match record:
            case VerdictEntry():
                if standing is not None:
                    standing = replace(standing, verdicts=(*standing.verdicts, seq))
                else:
                    alone.append((seq, record))
            case StopFiredEntry():
                entries.add(seq)
                firings[record.firing] = seq
                standing = Firing(seq, record, verdicts=tuple(n for n, _ in alone))
                alone = []
            case StopStoredEntry():
                entries.add(seq)
                tags[record.etag] = record.fired
                if standing is None:
                    raise Halt(f"entry {seq} stores a firing, and none stands")
                standing = replace(standing, stored=record)
            case StopClearedEntry():
                entries.add(seq)
                if standing is None or standing.stored is None:
                    raise Halt(f"entry {seq} clears a firing, and none stands with its blob")
                covered.add(standing.stored.etag)
                standing = None
            case _:
                raise Halt(f"entry {seq} is kept for the loss stop, and is of no kind it reads")
    return replace(
        state,
        standing=standing,
        alone=tuple(alone),
        tags=tags,
        covered=frozenset(covered),
        firings=firings,
        entries=frozenset(entries),
    )


class Owed(Enum):
    """The one write that completes a firing next, or that none is owed."""

    # Nothing is owed: no firing stands and no blob does, or the standing one is wholly stored.
    NOTHING = "nothing"
    # A past verdict stands alone, so a `stop_fired` is journaled for it.
    VERDICT = "verdict"
    # The standing firing has no blob, so one is created for it.
    BLOB = "blob"
    # The standing firing's blob has a tag no entry names, so its `stop_stored` is journaled.
    STORED = "stored"
    # The blob is a cleared firing's, left by a clear whose delete did not land.
    COVERED = "covered"
    # A blob no entry names stands with no firing, so a `stop_fired` is journaled from it.
    ORPHAN = "orphan"


def owed(state: Latched, tag: str | None) -> Owed:
    """What completes a firing next, from the journal's state and the blob's tag or `None`.

    A past verdict alone is owed its firing whatever the blob holds, so a
    caller may pass `None` before it reads the tag, and reads it only where
    the answer is not `VERDICT` and a firing stands unstored or none stands.
    """
    standing = state.standing
    if standing is None:
        if state.alone:
            return Owed.VERDICT
        if tag is None:
            return Owed.NOTHING
        return Owed.COVERED if tag in state.tags else Owed.ORPHAN
    if standing.stored is not None:
        return Owed.NOTHING
    if tag is None:
        return Owed.BLOB
    return Owed.COVERED if tag in state.tags else Owed.STORED


def verdict_firing(state: Latched) -> StopFiredEntry:
    """The firing a past verdict that stands alone is owed, under a fresh random id."""
    seq, verdict = state.alone[-1]
    return StopFiredEntry(
        secrets.token_hex(16),
        None,
        None,
        None,
        verdict.verdict.loss,
        f"the verdict of {verdict.client_order_id} at entry {seq} read the day's loss past its "
        "stop",
    )


def stop_blob(entry: StopFiredEntry, account: str, fired: int | None) -> StopBlob:
    """What `stop.json` holds for a firing, with its entry's number where one was stored."""
    return StopBlob(
        entry.firing,
        account,
        entry.deployment,
        entry.run,
        entry.decision_at,
        entry.reading,
        entry.reason,
        fired,
    )


def orphan_firing(
    read: Callable[[], bytes], key: str, account: str, taken: Mapping[str, int]
) -> StopFiredEntry:
    """The firing a blob no entry names holds, or one that says it holds none this reads.

    A firing whose id an entry took already gets a new one, since its blob is
    then a copy no entry names. A read's error is named by `core.code_of`, so
    each completer records the same reason for the same blob.
    """
    try:
        blob = read_firing(read, account)
    except (StoreError, NoFiringHeld) as error:
        holds = (
            error.holds
            if isinstance(error, NoFiringHeld)
            else f"holds no firing this release reads: {code_of(error)}"
        )
        reason = f"{key} {holds}"
        return StopFiredEntry(secrets.token_hex(16), None, None, None, None, reason)
    firing = secrets.token_hex(16) if blob.firing in taken else blob.firing
    return StopFiredEntry(
        firing, blob.deployment, blob.run, blob.decision_at, blob.reading, blob.reason
    )


def stop_spans(journal: Journal, latch: Latched) -> tuple[tuple[int, int | None], ...]:
    """Each time the stop stood: its firing's entry, and its clear's or `None` while it stands.

    The supervisor's retiring check leaves a decision made in one of them out of a
    sample's count.
    """
    spans: dict[int, int | None] = {}
    for number in sorted(latch.entries):
        record = record_of(next(iter(journal.read(after=number - 1))))
        if isinstance(record, StopFiredEntry):
            spans[number] = None
        elif isinstance(record, StopClearedEntry):
            spans[record.fired] = number
    return tuple(spans.items())
