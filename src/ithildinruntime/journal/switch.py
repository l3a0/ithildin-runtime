"""Which of the kill switch's pulls stand, and which `switch_done` covers a pull's cancels.

Monitoring's replay reads it to explain an order missing from shadow, and the
`ithildin` tool's clear reads it before it deletes, so the two disagree only
where a stored time cannot say what stands, as below.

A pull is named by the version of `switch.json` it wrote, its tag and the
time the store says it stored it. A pull's entry is journaled after its
write, so a pull can reach the journal after the clear that already removed
it, and two pulls can reach it in another order than the store kept them. So
each rule compares stored times, never entry numbers. Four rules decide what
stands.

1. A `switch_pull_named` adds a pull under its name, and an old `switch_pull`
   adds one under `unnamed`, the name a pull from before named entries stands
   under.
2. A `switch_pull_named` whose `created` is true wrote a blob where none stood,
   so every pull stored before it is gone.
3. A `switch_clear_named` removes each pull under its own name stored before
   the version it names, and no other name's.
4. An old `switch_clear` deleted the blob, so it removes each pull stored
   before the version it names, under every name.

Stored times have a grain of one second, so within the second of the version
a clear or a creating pull names, the store's order of two versions is
unknown. There a clear removes for certain only the pull it can name: an old
clear the pull whose tag it names, and a named clear a pull of its own name
whose tag or nonce it names. A creating pull is certain only of itself. Any
other pull stored in that second is in doubt, and each reader says which way a
doubt falls, by the error that costs it less.

- The tool's clear reads a pull in doubt as standing. Read as removed while it
  stands, it would let the clear delete the switch under a cause that still
  stands, and so resume trading, while read as standing it keeps the switch
  pulled until a clear of a later second removes it.
- Monitoring's replay reads a pull in doubt as removed. Read as standing while
  it is gone, it would explain every difference where shadow stopped, so the
  replay would stay silent until a clear of a later second, while read as
  removed it pages.
- On paper that replay also asks which orders went out past a pull, and there it
  reads one in doubt as standing. Read as removed while it stands, it would hide
  such an order, while read as standing it pages.

`cancels_done` is the one rule for which `switch_done` covers a pull: its own
version's, or one of a version stored strictly later, since execution journals
`switch_done` only on a broker read made after it read the version it names.
The `ithildin` tool reads it at a pull's deadline, and monitoring's watch pages
where it finds none by then, and once it finds one of its own run. That second
page's reason counts what the pull cancelled, which `cancelled_by` works out.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from types import MappingProxyType
from typing import NamedTuple

from ithildinruntime.core import SWITCH_STAGE, UNNAMED, OrderState, pull_part

from .book import View
from .entries import (
    Record,
    SwitchClearEntry,
    SwitchClearNamedEntry,
    SwitchPullEntry,
    SwitchPullNamedEntry,
)

__all__ = ["CancelledBy", "cancelled_by", "cancels_done", "done_read_at", "standing_pulls"]


class CancelledBy(NamedTuple):
    """What a pull's cancels ended.

    - `orders` counts the orders the journal ends `Cancelled` that the pull
      sent a cancel by client order id.
    - `rows` counts the broker's rows a cancel by the broker's id alone
      settled, which is how the pass reaches an order without the platform's
      stamp. A row settles once the broker's copy shows the order ended, by the
      cancel or by a fill that beat it.
    """

    orders: int
    rows: int


def cancels_done(view: View, tag: str, stored_at: datetime) -> int | None:
    """The number of the `switch_done` that covers the pull of version `tag` at `stored_at`.

    It is the pull's own version's, or else the first of a version stored
    strictly later. Stored times have a grain of one second, so a version in
    the same second, under another tag, may be older, and counts for nothing.
    A rewrite by another cause makes a new version, so without the later
    versions a pull's wait would be defeated by any other cause's pull or clear.
    `None` says no entry covers it.
    """
    own = view.switched.get((tag, stored_at))
    if own is not None:
        return own
    later = [seq for (_, at), seq in view.switched.items() if at > stored_at]
    return min(later) if later else None


def done_read_at(view: View, done: int) -> datetime:
    """When the newest broker read before the `switch_done` of number `done` was made.

    Execution journals a `switch_done` only on a read, so one always stands before it. It
    is that read, or one another stage made since, so it is never older than the read the
    entry rests on, and it tells which run the entry belongs to.
    """
    return view.reads[max(seq for seq in view.reads if seq < done)].at


def cancelled_by(view: View, tag: str, stored_at: datetime) -> CancelledBy:
    """What the cancels of the pull of version `tag` at `stored_at` ended.

    A cancel is the pull's where its cause is a `read` in the folder
    `core.pull_part` names for the pull, as `execution/switch.py` counts it.
    A pass serves the switch's newest version, so the version whose
    `switch_done` covers the pull counts too. A cancel sent while no read of
    the pull stood names no such read, so it is left out.
    """
    done = cancels_done(view, tag, stored_at)
    versions = {(tag, stored_at)} | {v for v, seq in view.switched.items() if seq == done}
    folders = tuple(f"/{pull_part(*version)}" for version in versions)
    reads = {
        seq
        for seq, read in view.reads.items()
        if read.stage == SWITCH_STAGE and read.ref.key.rpartition("/")[0].endswith(folders)
    }
    cancels = {seq for seq, cause in view.causes.items() if cause in reads}
    orders = sum(
        order.state is OrderState.CANCELLED and any(e.seq in cancels for e in order.entries)
        for order in view.orders.values()
    )
    settled = view.rows_settled
    rows = {
        row.entry.broker_order_id
        for seq, row in view.row_cancels.items()
        if seq in settled and row.entry.read in reads
    }
    return CancelledBy(orders, len(rows))


def standing_pulls(
    entries: Iterable[tuple[int, Record]], *, stand_in_doubt: bool = True
) -> Mapping[str, tuple[int, ...]]:
    """Each name a pull stands under, with the numbers of its standing pulls in journal order.

    `entries` are a journal's records by number, in order, such as a view's
    `persons`. Records of any other kind are passed over. A name with no pull
    standing is left out, so an empty mapping says no pull stands.
    `stand_in_doubt` says whether a pull in doubt, as the module says, reads as
    standing, as the clear reads it and paper's check of sent orders does, or as
    removed, as the replay reads it.
    """
    pulls: dict[int, tuple[str, datetime, str, str | None]] = {}
    created = _Cleared()
    cleared = _Cleared()
    named: dict[str, _Cleared] = {}
    for seq, record in entries:
        match record:
            case SwitchPullNamedEntry():
                pulls[seq] = (record.name, record.pulled_at, record.switch, record.nonce)
                if record.created:
                    created.add(record.pulled_at, record.switch, None)
            case SwitchPullEntry():
                pulls[seq] = (UNNAMED, record.pulled_at, record.switch, None)
            case SwitchClearNamedEntry():
                named.setdefault(record.name, _Cleared()).add(
                    record.pulled_at, record.switch, record.nonce or None
                )
            case SwitchClearEntry():
                cleared.add(record.pulled_at, record.switch, None)
            case _:
                pass
    found: dict[str, list[int]] = {}
    for seq, (name, at, tag, nonce) in pulls.items():
        gone = (
            created.removes(at, tag, None, stand_in_doubt, keeps_named=True)
            or cleared.removes(at, tag, None, stand_in_doubt)
            or (name in named and named[name].removes(at, tag, nonce, stand_in_doubt))
        )
        if not gone:
            found.setdefault(name, []).append(seq)
    return MappingProxyType({name: tuple(seqs) for name, seqs in found.items()})


class _Cleared:
    """The clears of one kind or one name, or the creating pulls: the latest version they
    name, and per second the tags and nonces they named in it."""

    def __init__(self) -> None:
        self.latest: datetime | None = None
        self.named: dict[datetime, set[str]] = {}

    def add(self, at: datetime, tag: str, nonce: str | None) -> None:
        self.latest = _later(self.latest, at)
        self.named.setdefault(at, set()).update(
            [f"tag:{tag}"] + ([] if nonce is None else [f"nonce:{nonce}"])
        )

    def removes(
        self,
        at: datetime,
        tag: str,
        nonce: str | None,
        stand_in_doubt: bool,
        *,
        keeps_named: bool = False,
    ) -> bool:
        """Whether a pull stored at `at` under `tag` and `nonce` is gone.

        A pull stored before the latest version is gone. In the second of a
        version named here, a pull whose tag or nonce is named here is certain:
        gone after a clear, and standing where `keeps_named` says the version
        is a creating pull's own. Any other pull in that second is in doubt,
        and is gone only where `stand_in_doubt` is false.
        """
        if self.latest is not None and at < self.latest:
            return True
        if at not in self.named:
            return False
        here = self.named[at]
        if f"tag:{tag}" in here or (nonce is not None and f"nonce:{nonce}" in here):
            return not keeps_named
        return not stand_in_doubt


def _later(one: datetime | None, other: datetime) -> datetime:
    return other if one is None or other > one else one
