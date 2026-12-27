"""The list of held-out windows, data/held_out.toml, its reader, and what a lake holds of a span.

docs/design.md's rule that a held-out window is spent once it is loaded asks
for each window to be written down, by its dates and instruments, before the
first search that could load it. This module reads that list. It holds three
kinds of entry, and entries are only ever added, so tests/test_data_files.py
pins every one.

1. **A window**: its name, its instruments, its first and last session, the
   date it was added, the source and SHA-256 of each instrument's bars it was
   written against, a link to the ruling, and the window it supersedes where
   it replaces one. A superseded window stays, because dates once held out
   stay known as held out.
2. **A read already made**: its instruments, its span, when it was made, what
   it computed, whether that included a strategy's return, each strategy's
   setting chosen or checked from it, and where it is. A read not listed is
   unknown, not absent. A bound nobody knows is written `"unknown"` and counts
   as overlapping.
3. **A load**: the number of its record, the record's SHA-256, the time the
   store gave it and a link to the pull request that reports its run.

No worker reads the file, so a fault in it halts no decision. Only
`runtime.held_out_load`, the step that loads a window, and `runtime.held_out`,
the command that prints the list, import this module.
tests/test_held_out.py sweeps `src` for any other.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import NamedTuple

from ithildinruntime.core import Bucket, Halt, InstrumentId, load_sessions

from .mirror import Mirror
from .reference import SecurityMaster, load_master
from .source import _partition_key

__all__ = [
    "HELD_OUT",
    "Bars",
    "HeldOut",
    "ListedBar",
    "ListedLoad",
    "ListedRead",
    "Window",
    "listed_bars",
    "load_held_out",
    "overlap",
    "parse_held_out",
]

HELD_OUT = Path(__file__).with_name("held_out.toml")
_FILE = "data/held_out.toml"
_UNKNOWN = "unknown"
_SHA256 = re.compile(r"[0-9a-f]{64}")
# A strategy's setting, such as `chan_bollinger.data.lookback`: its strategy, then its key.
_SETTING = re.compile(r"[a-z0-9_]+(\.[A-Za-z0-9_]+)+")


@dataclass(frozen=True)
class Bars:
    """The file one instrument's bars were imported from: its source's name and its SHA-256."""

    source: str
    sha256: str

    @property
    def manifest_source(self) -> str:
        """How marketlake's manifest names the source of a partition imported from the file."""
        return f"bar-import:sha256:{self.sha256}"


@dataclass(frozen=True)
class Window:
    """One written window, which a later one supersedes and never edits."""

    name: str
    instruments: tuple[InstrumentId, ...]
    first: date
    last: date
    added: date
    bars: Mapping[InstrumentId, Bars]
    ruling: str
    supersedes: str | None


@dataclass(frozen=True)
class ListedRead:
    """One read made before a record of loads existed. `None` is a bound nobody knows."""

    instruments: tuple[InstrumentId, ...]
    first: date | None
    last: date | None
    made_from: date | None
    made_to: date | None
    computed: str
    returns: bool
    settings: tuple[str, ...]
    where: str

    def describe(self) -> str:
        """The read in one line, for a label and for the command that prints the list."""
        made = f"from {_bound(self.made_from)} to {_bound(self.made_to)}"
        if self.made_from == self.made_to:
            made = f"on {_bound(self.made_to)}"
        what = "with a strategy's returns" if self.returns else "with no strategy's return"
        return (
            f"{' and '.join(self.instruments)} from {_bound(self.first)} to {_bound(self.last)}, "
            f"made {made}, {what}: {self.computed} ({self.where})"
        )


def _bound(day: date | None) -> str:
    return "an unknown date" if day is None else day.isoformat()


@dataclass(frozen=True)
class ListedLoad:
    """One load's second trace: its record's number, SHA-256 and time in the store."""

    number: int
    sha256: str
    stored_at: datetime
    where: str


@dataclass(frozen=True)
class HeldOut:
    """The list as read."""

    windows: tuple[Window, ...]
    reads: tuple[ListedRead, ...]
    loads: tuple[ListedLoad, ...]

    def superseded(self) -> frozenset[str]:
        """The name of each window a later one replaced."""
        return frozenset(w.supersedes for w in self.windows if w.supersedes is not None)


def overlap(
    instruments: Collection[InstrumentId],
    first: date,
    last: date,
    others: Collection[InstrumentId],
    others_first: date | None,
    others_last: date | None,
) -> bool:
    """Whether two spans share an instrument and a session. A bound of `None` is unknown."""
    return (
        not set(instruments).isdisjoint(others)
        and (others_first is None or others_first <= last)
        and (others_last is None or first <= others_last)
    )


# What a lake holds of a span


class ListedBar(NamedTuple):
    """One session's partition as the manifest lists it, with none of its prices."""

    instrument: InstrumentId
    day: date
    key: str
    source: str
    sha256: str


def listed_bars(
    bucket: Bucket,
    mirror: Path,
    instruments: Sequence[InstrumentId],
    days: Sequence[date],
    master: SecurityMaster | None = None,
) -> tuple[str, tuple[ListedBar, ...]]:
    """The manifest's SHA-256, and what it lists for each instrument and session.

    It opens the manifest and the reader files, which hold no price, and no
    partition. A session the manifest does not list halts, and so does one
    whose file the lake does not hold, which a listing of file names shows.
    """
    master = master or load_master()
    root = Mirror(bucket, mirror).open()
    try:
        found = []
        for instrument in instruments:
            held: dict[str, frozenset[str]] = {}
            for day in days:
                key = _partition_key(master.ticker(instrument, day), day)
                entry = root.entries.get(key)
                if entry is None:
                    raise Halt(f"the lake's manifest lists no {key}")
                folder = key.rpartition("/")[0] + "/"
                if folder not in held:
                    held[folder] = frozenset(bucket.list(folder))
                if key not in held[folder]:
                    raise Halt(f"the lake's manifest lists {key}, and the lake does not hold it")
                source, sha = entry.get("source"), entry.get("sha256")
                if not isinstance(source, str) or not isinstance(sha, str):
                    raise Halt(f"the lake's manifest names no source or no SHA-256 for {key}")
                found.append(ListedBar(instrument, day, key, source, sha))
        return root.manifest.sha256, tuple(found)
    finally:
        root.remove()


# The reader


def load_held_out(path: Path = HELD_OUT) -> HeldOut:
    """Read the list, raising `Halt` on any fault in it."""
    name = _FILE if path == HELD_OUT else path.name
    try:
        data = path.read_bytes()
    except OSError as error:
        raise Halt(f"{name} cannot be read ({type(error).__name__})") from None
    return parse_held_out(data, name)


def parse_held_out(data: bytes, name: str = _FILE) -> HeldOut:
    """The list in a file's bytes, raising `Halt` on any fault, naming the entry."""
    try:
        document = tomllib.loads(data.decode("utf-8"))
    except (ValueError, RecursionError) as error:
        raise Halt(f"{name} cannot be read: {type(error).__name__}: {error}") from None
    if unknown := sorted(set(document) - {"window", "read", "load"}):
        raise Halt(f"{name} holds {unknown[0]!r}, which is no kind of entry")
    windows = tuple(_window(t) for t in _tables(document, "window", name))
    reads = tuple(_read(t) for t in _tables(document, "read", name))
    loads = tuple(_load(t) for t in _tables(document, "load", name))
    if not windows:
        raise Halt(f"{name} holds no window, and an empty list is a missing one")
    names: set[str] = set()
    for window in windows:
        if window.name in names:
            raise Halt(f"{name} holds two windows named {window.name!r}")
        if window.supersedes is not None and window.supersedes not in names:
            raise Halt(
                f"{name}'s window {window.name!r} supersedes {window.supersedes!r}, which is "
                "no window above it"
            )
        names.add(window.name)
    numbers = [load.number for load in loads]
    if repeated := sorted({n for n in numbers if numbers.count(n) > 1}):
        raise Halt(f"{name} holds load {repeated[0]} twice")
    return HeldOut(windows, reads, loads)


class _Table:
    """One entry of the list, whose every key is read once and by one form."""

    def __init__(self, where: str, value: object) -> None:
        if not isinstance(value, dict):
            raise Halt(f"{where} is no table")
        self.where = where
        self._held = dict(value)

    def read[T](self, key: str, form: Callable[[object], T | None], what: str) -> T:
        """The value at `key`, which `form` gives back, or `None` where it is not one."""
        if key not in self._held:
            raise Halt(f"{self.where} states no {key}")
        value = self._held.pop(key)
        found = form(value)
        if found is None:
            raise Halt(f"{self.where} has a {key} that is no {what}")
        return found

    def bound(self, key: str) -> date | None:
        """A date, or `None` where the entry says nobody knows it."""
        if self._held.get(key) == _UNKNOWN:
            del self._held[key]
            return None
        return self.read(key, _date, f'date, nor "{_UNKNOWN}"')

    def holds(self, key: str) -> bool:
        return key in self._held

    def done(self) -> None:
        if self._held:
            raise Halt(f"{self.where} holds {sorted(self._held)[0]!r}, which it does not have")


def _tables(document: Mapping[str, object], kind: str, name: str) -> list[_Table]:
    written = document.get(kind, [])
    if not isinstance(written, list):
        raise Halt(f"{name} holds {kind} as something other than a list of entries")
    return [_Table(f"{name}'s {kind} {n}", value) for n, value in enumerate(written, 1)]


def _window(table: _Table) -> Window:
    name = table.read("name", _text, "text")
    instruments = table.read("instruments", _instruments, "list of instruments, each once")
    first = table.read("first", _date, "date")
    last = table.read("last", _date, "date")
    _in_order(table, first, last)
    sessions = load_sessions()
    for day in (first, last):
        try:
            sessions.session(day)
        except Halt as halt:
            raise Halt(f"{table.where} has a bound that is no session: {halt.reason}") from None
    written = _Table(f"{table.where}'s bars", table.read("bars", _dict, "table"))
    bars = {}
    for instrument in instruments:
        of = _Table(f"{written.where} of {instrument}", written.read(instrument, _dict, "table"))
        bars[instrument] = Bars(
            of.read("source", _text, "text"),
            of.read("sha256", _sha256, "SHA-256 of 64 lowercase hex digits"),
        )
        of.done()
    written.done()
    window = Window(
        name=name,
        instruments=instruments,
        first=first,
        last=last,
        added=table.read("added", _date, "date"),
        bars=bars,
        ruling=table.read("ruling", _text, "text"),
        supersedes=(table.read("supersedes", _text, "text") if table.holds("supersedes") else None),
    )
    table.done()
    return window


def _read(table: _Table) -> ListedRead:
    read = ListedRead(
        instruments=table.read("instruments", _instruments, "list of instruments, each once"),
        first=table.bound("first"),
        last=table.bound("last"),
        made_from=table.bound("made_from"),
        made_to=table.bound("made_to"),
        computed=table.read("computed", _text, "text"),
        returns=table.read("returns", _bool, "true or false"),
        settings=table.read("settings", _settings, "list of settings, each a strategy's"),
        where=table.read("where", _text, "text"),
    )
    _in_order(table, read.first, read.last)
    _in_order(table, read.made_from, read.made_to)
    table.done()
    return read


def _load(table: _Table) -> ListedLoad:
    load = ListedLoad(
        number=table.read("number", _number, "whole number of 1 or more"),
        sha256=table.read("sha256", _sha256, "SHA-256 of 64 lowercase hex digits"),
        stored_at=table.read("stored_at", _instant, "UTC time"),
        where=table.read("where", _text, "text"),
    )
    table.done()
    return load


def _in_order(table: _Table, first: date | None, last: date | None) -> None:
    if first is not None and last is not None and last < first:
        raise Halt(f"{table.where} ends on {last.isoformat()}, before {first.isoformat()}")


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() and value.isprintable() else None


def _dict(value: object) -> dict[str, object] | None:
    return value if isinstance(value, dict) else None


def _bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _date(value: object) -> date | None:
    # A datetime is a date to Python, and no session.
    return value if type(value) is date else None


def _instant(value: object) -> datetime | None:
    if not isinstance(value, datetime) or value.utcoffset() != UTC.utcoffset(None):
        return None
    return value.astimezone(UTC)


def _number(value: object) -> int | None:
    return value if type(value) is int and value >= 1 else None


def _sha256(value: object) -> str | None:
    return value if isinstance(value, str) and _SHA256.fullmatch(value) else None


def _each(value: object, matches: Callable[[str], object]) -> tuple[str, ...] | None:
    if not isinstance(value, list) or len(value) != len({str(v) for v in value}):
        return None
    return tuple(value) if all(isinstance(v, str) and matches(v) for v in value) else None


def _instruments(value: object) -> tuple[InstrumentId, ...] | None:
    found = _each(value, str.isalnum)
    return tuple(InstrumentId(v) for v in found) if found else None


def _settings(value: object) -> tuple[str, ...] | None:
    return _each(value, _SETTING.fullmatch)
