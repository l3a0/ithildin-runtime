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
3. A `switch_clear_named` removes each pull under its own name stored before
   the version it names, and no other name's.
4. An old `switch_clear` deleted the blob, so it removes each pull stored
   before the version it names, under every name.

Stored times have a grain of one second, so within the second of the version
a clear names, the store's order of two versions is unknown. There a clear
removes only the pull it can name: an old clear the pull whose tag it names,
and a named clear a pull of its own name whose tag or nonce it names. Any other
pull stored in that second reads as standing, until a clear of a later second
removes it. A pull read as standing that a clear removed keeps the switch
pulled. A pull read as removed that stands would let a clear delete the switch
under a cause that still stands, and so resume trading.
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
    pulls: dict[int, tuple[str, datetime, str, str | None]] = {}
    created: datetime | None = None
    cleared = _Cleared()
    named: dict[str, _Cleared] = {}
    for seq, record in entries:
        match record:
            case SwitchPullNamedEntry():
                pulls[seq] = (record.name, record.pulled_at, record.switch, record.nonce)
                if record.created:
                    created = _later(created, record.pulled_at)
            case SwitchPullEntry():
                pulls[seq] = (UNNAMED, record.pulled_at, record.switch, None)
            case SwitchClearNamedEntry():
                named.setdefault(record.name, _Cleared()).add(
                    record.pulled_at, record.switch, record.nonce
                )
            case SwitchClearEntry():
                cleared.add(record.pulled_at, record.switch, None)
            case _:
                pass
    found: dict[str, list[int]] = {}
    for seq, (name, at, tag, nonce) in pulls.items():
        gone = (
            (created is not None and at < created)
            or cleared.removes(at, tag, None)
            or (name in named and named[name].removes(at, tag, nonce))
        )
        if not gone:
            found.setdefault(name, []).append(seq)
    return MappingProxyType({name: tuple(seqs) for name, seqs in found.items()})


class _Cleared:
    """The clears of one kind, or of one name: the latest version each names, and per second
    the tags and nonces its clears named in it."""

    def __init__(self) -> None:
        self.latest: datetime | None = None
        self.named: dict[datetime, set[str]] = {}

    def add(self, at: datetime, tag: str, nonce: str | None) -> None:
        self.latest = _later(self.latest, at)
        self.named.setdefault(at, set()).update(
            [f"tag:{tag}"] + ([] if nonce is None else [f"nonce:{nonce}"])
        )

    def removes(self, at: datetime, tag: str, nonce: str | None) -> bool:
        """Whether a pull stored at `at` under `tag` and `nonce` is gone: stored before a
        version a clear names, or in its second with a tag or a nonce a clear there named."""
        if self.latest is not None and at < self.latest:
            return True
        here = self.named.get(at, set())
        return f"tag:{tag}" in here or (nonce is not None and f"nonce:{nonce}" in here)


def _later(one: datetime | None, other: datetime) -> datetime:
    return other if one is None or other > one else one
