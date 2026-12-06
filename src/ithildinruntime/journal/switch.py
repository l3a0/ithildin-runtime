"""Which of the kill switch's pulls the journal holds standing: the one fold of its four kinds.

Monitoring's replay reads it to explain an order missing from shadow, and the
`ithildin` tool's clear reads it before it deletes, so the two never disagree
about what stands.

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
3. A `switch_clear_named` removes each pull under its own name stored no later
   than the version it names, and no other name's.
4. An old `switch_clear` deleted the blob, so it removes each pull stored no
   later than the version it names, under every name.

Stored times have a grain of one second, so a pull stored in the same second
as the version a clear names reads as cleared, as two pulls in one second read
as one pull.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from types import MappingProxyType

from ithildinruntime.core import UNNAMED

from .entries import (
    Record,
    SwitchClearEntry,
    SwitchClearNamedEntry,
    SwitchPullEntry,
    SwitchPullNamedEntry,
)

__all__ = ["standing_pulls"]


def standing_pulls(entries: Iterable[tuple[int, Record]]) -> Mapping[str, tuple[int, ...]]:
    """Each name a pull stands under, with the numbers of its standing pulls in journal order.

    `entries` are a journal's records by number, in order, such as a view's
    `persons`. Records of any other kind are passed over. A name with no pull
    standing is left out, so an empty mapping says no pull stands.
    """
    pulls: dict[int, tuple[str, datetime]] = {}
    created: datetime | None = None
    cleared: datetime | None = None
    named: dict[str, datetime] = {}
    for seq, record in entries:
        match record:
            case SwitchPullNamedEntry():
                pulls[seq] = (record.name, record.pulled_at)
                if record.created:
                    created = _later(created, record.pulled_at)
            case SwitchPullEntry():
                pulls[seq] = (UNNAMED, record.pulled_at)
            case SwitchClearNamedEntry():
                named[record.name] = _later(named.get(record.name), record.pulled_at)
            case SwitchClearEntry():
                cleared = _later(cleared, record.pulled_at)
            case _:
                pass
    found: dict[str, list[int]] = {}
    for seq, (name, at) in pulls.items():
        gone = (
            (created is not None and at < created)
            or (cleared is not None and at <= cleared)
            or (name in named and at <= named[name])
        )
        if not gone:
            found.setdefault(name, []).append(seq)
    return MappingProxyType({name: tuple(seqs) for name, seqs in found.items()})


def _later(one: datetime | None, other: datetime) -> datetime:
    return other if one is None or other > one else one
