"""The step that loads a held-out window, and the record of each load it stores first.

docs/design.md's rule that a held-out window is spent once it is loaded lets a
research or backtest run reach a window only through this step. A load nobody
recorded cannot be recovered later, so `load` stores its record before it reads
a price. How it runs, in order. Every refusal is an exception to the run.

1. **What it was asked for.** The span must overlap a window of
   data/held_out.toml, superseded ones included. The checkout must be clean, on
   a commit GitHub holds, and its list and written test must equal the ones
   GitHub's `main` holds at that moment. A local `origin/main` is only as new as
   the last fetch, so it does not serve.
2. **The place.** An empty listing reads the same from the wrong bucket as from
   one that holds no load. So the store must hold the newest saved split answer
   data/split_answers.csv lists, and every load data/held_out.toml lists, with
   the same bytes. The numbers of its records must run from 1 with no gap, and
   each record must read. A load by the strategy and the written test of a stored
   one must name the newest such load, whatever its span, and why it is loaded
   again. The written test is told by its path or its bytes, because a mend of the
   run's code may add a line to it, and a tidy-up may rename it, and neither must
   hide the earlier load.
3. **The lake.** Its manifest, which holds no price, must list a partition for
   each instrument and session, from the file the window's entry names. So no
   load is spent on the wrong folder.
4. **The record**, created at the next number and never rewritten. Where
   another load took the number first, step 2's checks run again on what is
   stored now and the next number is tried. Where the store gives no answer, the
   record's own bytes read back at its number count as one. Anything short of
   that hands nothing over.
5. **The prices.** `Loaded` reads them as `data.LakeSource` does, one decision
   at a time, and refuses a read the record does not cover. It also reads no
   price from a lake whose manifest is not the recorded one, and no quotes,
   which the record does not name.

A failure after step 4 leaves the record, so the load still counts. The time of
a record is the one the store gives it, and the record's own `run_clock` is the
run's word for it.

The step holds by convention: a script that reads the lake folder itself leaves
no record. No worker imports this module, which tests/test_held_out.py sweeps
for, so no decision waits on the store.
"""

from __future__ import annotations

import base64
import binascii
import bisect
import json
import re
import subprocess
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import NamedTuple, Protocol
from urllib.parse import quote

from ithildinruntime.adapters import WallClock
from ithildinruntime.core import (
    REPOSITORY,
    BlobMissing,
    BlobStore,
    Bucket,
    BucketObject,
    Clock,
    CodecError,
    Conflict,
    Halt,
    InstrumentId,
    KeyExists,
    Snapshot,
    StoreError,
    StoreUnavailable,
    StrategyConfig,
    Timer,
    decode,
    encode,
    load_sessions,
    load_strategies,
    sha256_of,
    vintage_of,
)
from ithildinruntime.data import DataSettings, LakeSource, Mirror, Reading, data_settings
from ithildinruntime.data.held_out import (
    HELD_OUT,
    HeldOut,
    ListedBar,
    ListedRead,
    Window,
    listed_bars,
    overlap,
    parse_held_out,
)
from ithildinruntime.data.mirror import MANIFEST
from ithildinruntime.data.reference import PriceKinds, load_master
from ithildinruntime.data.split_answers import ANSWERS, Answer, parse_answers
from ithildinruntime.data.splits import SplitRecord

from .save_answer import COPY_PREFIX

__all__ = [
    "CHECKOUT",
    "FORMAT",
    "GhMain",
    "GitHub",
    "Label",
    "LoadRecord",
    "Loaded",
    "PREFIX",
    "STRATEGIES",
    "StoredLoad",
    "check_place",
    "commit_of",
    "label_of",
    "load",
    "load_key",
    "stored_loads",
    "tracked_strategies",
    "unknown_instruments",
]

# Beside the saved split answers, in marketlake's backup bucket, until #11 gives the runtime
# a prefix of its own.
PREFIX = "ithildin-runtime/held-out/loads/"
FORMAT = 1
CHECKOUT = Path(__file__).parents[3]
_LIST = HELD_OUT.relative_to(CHECKOUT)
_ANSWERS = ANSWERS.relative_to(CHECKOUT)
STRATEGIES = Path("src/ithildinruntime/strategies")
# How many numbers a load tries before it gives up, far past any count of loads made at once.
_TRIES = 50
_COMMIT = re.compile(r"[0-9a-f]{40}")
# A GitHub login, and the longest reason. Both stay in a record nobody can correct, and the
# command prints `by`, whose output is quoted on a public pull request.
_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,38}")
_REASON = 500
# The largest record read, far past any the step writes.
_RECORD_BYTES = 65_536
# How GitHub answers for a path it does not hold, and for a commit it does not.
_ABSENT = ("404", "422")


class GitHub(Protocol):
    """What the step asks GitHub."""

    def main_head(self) -> str:
        """The commit `main` is at, as GitHub holds it now."""
        ...

    def holds(self, commit: str) -> bool:
        """Whether GitHub holds `commit`."""
        ...

    def file(self, path: str, commit: str) -> bytes | None:
        """The bytes of the file at `path` in `commit`, or `None` where it holds no such file."""
        ...

    def last_change(self, path: str) -> str | None:
        """The newest commit of `main` that changed the file at `path`, or `None` for none."""
        ...


class GhMain:
    """GitHub through the `gh` command, under the person's own login.

    `runtime.ithildin.release_check` asks GitHub other questions the same way.
    The import rule draws no arrow from `runtime` to the tool, and this one also
    tells an absent file from no answer, so each keeps its own few lines of it.
    It names the host, because `gh` otherwise follows the person's `GH_HOST`.
    """

    def __init__(
        self,
        repository: str = REPOSITORY,
        run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    ) -> None:
        self._repository = repository
        self._run = run

    def main_head(self) -> str:
        found = (self._api("git/ref/heads/main") or {}).get("object")
        sha = found.get("sha") if isinstance(found, dict) else None
        if not isinstance(sha, str) or _COMMIT.fullmatch(sha) is None:
            raise Halt("GitHub gave main no commit")
        return sha

    def holds(self, commit: str) -> bool:
        found = self._api(f"commits/{commit}")
        return found is not None and found.get("sha") == commit

    def file(self, path: str, commit: str) -> bytes | None:
        found = self._api(f"contents/{quote(path)}?ref={commit}")
        if found is None:
            return None
        content = found.get("content")
        try:
            if found.get("encoding") != "base64" or not isinstance(content, str):
                raise ValueError
            return base64.b64decode(content)
        except (ValueError, binascii.Error):
            raise Halt(f"GitHub gave {path} in a form the step does not read") from None

    def last_change(self, path: str) -> str | None:
        # GitHub lists the newest commit first, and the head of `main` is where it starts.
        asked = f"commits?path={quote(path, safe='')}&sha=main&per_page=1"
        found = self._answer(asked)
        if found is None or found == []:
            return None
        newest = found[0] if isinstance(found, list) else None
        sha = newest.get("sha") if isinstance(newest, dict) else None
        if not isinstance(sha, str) or _COMMIT.fullmatch(sha) is None:
            raise Halt(f"GitHub named no commit that changed {path}")
        return sha

    def _api(self, path: str) -> Mapping[str, object] | None:
        found = self._answer(path)
        if found is None or isinstance(found, dict):
            return found
        raise Halt(f"GitHub answered {path} with a list, which the step does not read")

    def _answer(self, path: str) -> dict[str, object] | list[object] | None:
        """GitHub's answer at `path`, or `None` where it answers that it holds no such thing.

        `gh` prints GitHub's own answer as JSON beside its failure, which tells
        an absent commit or file from no answer.
        """
        try:
            done = self._run(
                ["gh", "api", "--hostname", "github.com", f"repos/{self._repository}/{path}"],
                check=False,
                capture_output=True,
                text=True,
            )
        except OSError as error:
            raise Halt(f"the gh command could not run ({type(error).__name__})") from None
        try:
            found = json.loads(done.stdout)
        except ValueError:
            found = None
        if isinstance(found, dict | list) and done.returncode == 0:
            return found
        if isinstance(found, dict) and found.get("status") in _ABSENT:
            return None
        raise Halt(
            "GitHub did not answer through gh. Sign in with gh auth login, or try again once "
            "GitHub answers"
        )


# The record


@dataclass(frozen=True)
class LoadRecord:
    """One load of a held-out window, as its blob holds it. A field is never added to a format.

    `main` is the commit of `main` the list and the written test were checked
    against, and `commit` the one that ran. `manifest` is the SHA-256 of the
    whole lake's manifest, which changes when no bar does, so `bars` is
    `core.vintage_of` the partitions loaded, the form a stress record's vintage
    takes, and confirms later whether a set of bars is the one loaded. `sources`
    names each instrument's files as the manifest does. `by` is a GitHub login.
    `repeats` is the newest earlier load of the same strategy and written test,
    whatever its span, and `reason` says why this one follows it.
    `run_clock` is the run's own clock. `id` tells the run's own record from an
    equal one.
    """

    format: int
    number: int
    id: str
    instruments: tuple[InstrumentId, ...]
    first: date
    last: date
    windows: tuple[str, ...]
    main: str
    manifest: str
    sources: Mapping[str, tuple[str, ...]]
    bars: str
    strategy: str
    config_hash: str
    commit: str
    by: str
    test: str
    test_sha256: str
    repeats: int | None
    reason: str | None
    run_clock: datetime


class StoredLoad(NamedTuple):
    """A record as the store holds it, with its key and the SHA-256 of its bytes."""

    key: str
    sha256: str
    record: LoadRecord

    def describe(self) -> str:
        record = self.record
        repeat = "" if record.repeats is None else f", loaded again after load {record.repeats}"
        return (
            f"load {record.number} by {record.strategy}, of {_spelled(record.instruments)} "
            f"from {record.first} to {record.last}{repeat}"
        )


def load_key(number: int) -> str:
    """A record's key. Both stores list keys as text, so the width is fixed."""
    return f"{PREFIX}{number:06d}.json"


def stored_loads(store: BlobStore, listed: HeldOut) -> tuple[StoredLoad, ...]:
    """Every record of a load, in order, or a halt on one that is missing or cannot be read."""
    keys = list(store.list(PREFIX, None))
    for number, key in enumerate(keys, 1):
        if key != load_key(number):
            raise Halt(f"the records of loads hold {key} where {load_key(number)} should be")
    loads = tuple(_stored(key, number, store.get(key)) for number, key in enumerate(keys, 1))
    for row in listed.loads:
        if row.number > len(loads):
            raise Halt(f"the list names load {row.number}, and the store holds no such record")
        if loads[row.number - 1].sha256 != row.sha256:
            raise Halt(f"{load_key(row.number)} holds other bytes than the list names")
    return loads


def _stored(key: str, number: int, data: bytes) -> StoredLoad:
    if len(data) > _RECORD_BYTES:
        raise Halt(f"{key} is no record of a load: it holds {len(data)} bytes")
    try:
        found = json.loads(data)
        written = found.get("format") if isinstance(found, dict) else None
    except (ValueError, RecursionError):
        raise Halt(f"{key} is no record of a load: it is not JSON") from None
    if type(written) is not int or written != FORMAT:
        raise Halt(f"{key} is of format {written!r}, and this checkout reads {FORMAT} alone")
    try:
        record = decode(data, LoadRecord)
    except CodecError as error:
        raise Halt(f"{key} is no record of a load: {error}") from None
    if record.number != number:
        raise Halt(f"{key} holds the record of load {record.number}")
    if fault := _fault(record):
        raise Halt(f"{key} is no record of a load: {fault}")
    return StoredLoad(key, sha256_of(data), record)


def _fault(record: LoadRecord) -> str | None:
    """What no load the step makes could hold, or `None`.

    A record another writer left would otherwise match no span, and a spent
    window would read as one with no earlier read.
    """
    if not record.instruments or len(set(record.instruments)) != len(record.instruments):
        return "it does not name its instruments, each once"
    if others := unknown_instruments(record.instruments):
        return f"the security master holds no {others[0]!r}"
    if record.last < record.first:
        return "its span ends before it starts"
    if record.repeats is not None and not 1 <= record.repeats < record.number:
        return "it repeats a load that is not an earlier one"
    texts = (record.id, record.strategy, record.by, record.test, record.commit, record.reason or "")
    if not all(text.isprintable() for text in (*texts, *record.windows)):
        return "a line of its text cannot be printed"
    return None


def tracked_strategies(folder: Path) -> frozenset[str]:
    """Each strategy's name as its file spells it, since a disk may open one in another case."""
    return frozenset(path.stem for path in folder.glob("*.toml"))


def unknown_instruments(names: Sequence[InstrumentId]) -> list[InstrumentId]:
    """Each name the security master does not hold, such as one in lower case."""
    held = {row.id for row in load_master().rows}
    return [name for name in names if name not in held]


def check_place(store: BlobStore, answers: Sequence[Answer]) -> Answer:
    """The saved split answer that proves `store` is the place, or a halt where it lacks it.

    Every answer listed was copied there before it was listed, so a store
    without the newest is another bucket, or one that lost what it held.
    """
    newest = answers[-1]
    try:
        held = sha256_of(store.get(COPY_PREFIX + newest.key))
    except BlobMissing:
        raise Halt(
            f"the store holds no {COPY_PREFIX}{newest.key}, which data/split_answers.csv lists, "
            "so it is not the place the records of loads are kept"
        ) from None
    if held != newest.sha256:
        raise Halt(f"the store holds other bytes at {COPY_PREFIX}{newest.key} than are listed")
    return newest


# The label


@dataclass(frozen=True)
class Label:
    """What earlier reads say of a span: each load and listed read that overlaps it.

    `settings` are the strategy's settings chosen or checked on an overlapping
    read, and `others` each other strategy that had one, whose value this one may
    have copied.
    """

    loads: tuple[StoredLoad, ...]
    reads: tuple[ListedRead, ...]
    settings: tuple[str, ...]
    others: tuple[str, ...]

    @property
    def in_sample(self) -> bool:
        return bool(self.loads or self.reads)

    def __str__(self) -> str:
        lines = ["in-sample" if self.in_sample else "no earlier read is recorded"]
        lines += [f"- {stored.describe()}" for stored in self.loads]
        lines += [f"- a listed read of {read.describe()}" for read in self.reads]
        lines += [f"- {s} was chosen or checked on one of these reads" for s in self.settings]
        lines += [
            f"- settings of {other} were too, so a value copied from it counts the same"
            for other in self.others
        ]
        lines.append("A read that is neither stored nor listed is unknown.")
        lines.append("A count of loads is not a count of runs, because one load can feed many.")
        return "\n".join(lines)


def label_of(
    instruments: Sequence[InstrumentId],
    first: date,
    last: date,
    listed: HeldOut,
    loads: Sequence[StoredLoad],
    strategy: str | None = None,
) -> Label:
    """The label of a span, with the settings of `strategy`, or of every strategy at `None`."""
    span = (instruments, first, last)
    reads = tuple(r for r in listed.reads if overlap(*span, r.instruments, r.first, r.last))
    named = {setting for read in reads for setting in read.settings}
    owners = {setting.partition(".")[0] for setting in named}
    return Label(
        loads=tuple(
            s for s in loads if overlap(*span, s.record.instruments, s.record.first, s.record.last)
        ),
        reads=reads,
        settings=tuple(
            sorted(s for s in named if strategy is None or s.partition(".")[0] == strategy)
        ),
        others=() if strategy is None else tuple(sorted(owners - {strategy})),
    )


def _spelled(instruments: Sequence[InstrumentId]) -> str:
    return " and ".join(instruments)


# What is handed over


class Loaded:
    """A recorded span, read one decision at a time as `data.LakeSource` reads one.

    It is a `Source` data's stage takes. A read raises where it would reach a
    session or an instrument the record does not name, or a lake whose manifest
    changed. So does one that would read quotes, which the record does not name:
    a decision inside its session, or one on raw bars no covered row of the
    record of splits holds, which data checks against each sealed day's quotes.
    The receive loop turns any such error into one halted decision and goes on,
    so `refused` keeps every read that raised, and a run with one in it reports
    no figure.
    """

    def __init__(
        self,
        source: LakeSource,
        pinned: _Pinned,
        stored: StoredLoad,
        label: Label,
        days: Sequence[date],
        back: int,
    ) -> None:
        self._source = source
        self._pinned = pinned
        self._first, self._last, self._back = days[0], days[-1], back
        self._refused: list[tuple[datetime, str]] = []
        table = load_sessions()
        self._days = sorted(table.sessions)
        self._closes = [table.sessions[day].close for day in self._days]
        self._opens = [table.sessions[day].open for day in self._days]
        self.stored = stored
        self.label = label
        # The first session whose lookback fits the span, from which a run decides.
        self.first_decision = days[back - 1]

    @property
    def instruments(self) -> tuple[InstrumentId, ...]:
        return self._source.instruments

    @property
    def measured(self) -> bool:
        return self._source.measured

    @property
    def refused(self) -> tuple[tuple[datetime, str], ...]:
        """Each read that raised, as its decision and why."""
        return tuple(self._refused)

    def read(self, decision_at: datetime, report: Callable[[], None] = lambda: None) -> Reading:
        """One decision's reading, or a halt where the record does not cover it."""
        try:
            self._check(decision_at)
            self._pinned.asked.clear()
            reading = self._source.read(decision_at, report)
            # Data keeps a failed read of a sealed day as a fault, so its error stops here alone.
            if self._pinned.asked:
                raise Halt(
                    f"the decision would read {self._pinned.asked[0]}, and the record of the load "
                    "names no quotes"
                )
            return reading
        except Exception as error:
            why = error.reason if isinstance(error, Halt) else f"{type(error).__name__}: {error}"
            self._refused.append((decision_at, why))
            raise

    def snapshot(self, decision_at: datetime) -> Snapshot:
        """The port's read, which halts on any reason a stored snapshot would halt on."""
        reading = self.read(decision_at)
        if reading.halts:
            raise Halt("; ".join(reading.halts))
        return reading.snapshot

    def _check(self, at: datetime) -> None:
        if at.utcoffset() != timedelta(0):
            raise ValueError(f"a decision time is UTC, not {at!r}")
        ended = bisect.bisect_right(self._closes, at)
        if bisect.bisect_right(self._opens, at) > ended:
            raise Halt(
                f"the decision at {at.isoformat()} is inside its session, so it would read "
                "quotes, which the record of the load does not name"
            )
        back = self._days[max(0, ended - self._back) : ended]
        if not back or back[0] < self._first or back[-1] > self._last:
            raise Halt(
                f"the decision at {at.isoformat()} would read outside the recorded span, "
                f"{self._first.isoformat()} to {self._last.isoformat()}"
            )


class _Pinned:
    """A lake that gives its manifest only while it is the recorded one, and no quotes.

    Every read opens the manifest first, so a changed one stops it before a price.
    `asked` holds each quotes file the newest decision's read was refused.
    """

    def __init__(self, lake: Bucket, manifest: str) -> None:
        self._lake = lake
        self._manifest = manifest
        self.asked: list[str] = []

    def list(self, prefix: str) -> Sequence[str]:
        return self._lake.list(prefix)

    def read(self, key: str, version: str | None = None) -> BucketObject:
        if key.startswith("quotes/"):
            self.asked.append(key)
            raise Halt(f"the record of the load names no {key}")
        found = self._lake.read(key, version)
        if key == MANIFEST and sha256_of(found.data) != self._manifest:
            raise Halt(f"{MANIFEST} changed since the load was recorded")
        return found


# The step


def load(
    first: date,
    last: date,
    instruments: Sequence[InstrumentId],
    strategy: str,
    test: str,
    *,
    by: str,
    lake: Bucket,
    mirror: Path,
    store: BlobStore,
    clock: Clock,
    timer: Timer,
    repeats: int | None = None,
    reason: str | None = None,
    github: GitHub | None = None,
    checkout: Path = CHECKOUT,
    wall: Clock | None = None,
    kinds: PriceKinds | None = None,
    splits: SplitRecord | None = None,
) -> Loaded:
    """Record one load of `instruments` from `first` to `last`, then hand its prices over.

    `strategy` names the tracked strategy that will run, `test` the written test
    by its path in the repository, and `by` the GitHub login of who runs it.
    `repeats` and `reason` name the newest load of the same strategy and written
    test, over this span or another, and why it is loaded again. `by` and
    `reason` stay in the record for good, so neither holds a path or anything
    private. `mirror` is an empty folder of the caller's, where the lake's files
    are copied as they are read. `clock` and `timer` are the run's own, as
    `LakeSource` takes them.
    `github`, `checkout`, `wall`, `kinds` and `splits` are for tests. The record
    names none of them, so a run passes none.
    """
    asked = _asked(first, last, instruments, by, repeats, reason)
    # A file an earlier read left there would be read with nothing asked of the lake.
    if mirror.exists() and any(mirror.iterdir()):
        raise Halt(
            "the folder the step copies files into is not empty. Each try gets a new empty one, "
            "and the lake's own copy stays as it is"
        )
    list_bytes = _bytes(checkout, _LIST)
    listed = parse_held_out(list_bytes)
    windows = tuple(
        w for w in listed.windows if overlap(asked, first, last, w.instruments, w.first, w.last)
    )
    if not windows:
        raise Halt(
            f"no window on the list overlaps {_spelled(asked)} from {first.isoformat()} to "
            f"{last.isoformat()}, so there is nothing held out to load"
        )
    test_path = _inside(checkout, test)
    test_bytes = _bytes(checkout, test_path)
    commit, main = _checked_out(
        checkout, github or GhMain(), {_LIST: list_bytes, test_path: test_bytes}
    )
    config, settings, days = _settings(checkout, strategy, asked, first, last)

    answers = parse_answers(_bytes(checkout, _ANSWERS).decode("utf-8")).entries

    def earlier() -> tuple[StoredLoad, ...]:
        loads = stored_loads(store, listed)
        _refuse_unnamed_repeat(
            loads, config.name, test_path.as_posix(), sha256_of(test_bytes), repeats
        )
        return loads

    check_place(store, answers)
    earlier()
    manifest, bars = listed_bars(lake, mirror, asked, days)
    _refuse_other_source(bars, windows)

    record = LoadRecord(
        format=FORMAT,
        number=1,
        id=uuid.uuid4().hex,
        instruments=asked,
        first=first,
        last=last,
        windows=tuple(w.name for w in windows),
        main=main,
        manifest=manifest,
        sources={i: tuple(sorted({b.source for b in bars if b.instrument == i})) for i in asked},
        bars=vintage_of((b.instrument, b.day, b.key, b.sha256) for b in bars),
        strategy=config.name,
        config_hash=config.config_hash,
        commit=commit,
        by=by,
        test=test_path.as_posix(),
        test_sha256=sha256_of(test_bytes),
        repeats=repeats,
        reason=reason,
        run_clock=(wall or WallClock(timer, servers=None)).now(),
    )
    stored, before = _record(store, record, earlier)

    pinned = _Pinned(lake, manifest)
    pinned.read(MANIFEST)
    source = LakeSource(
        Mirror(pinned, mirror),
        settings,
        # No decision it reads is inside a session, so no segment is ever asked for.
        live=pinned,
        clock=clock,
        timer=timer,
        measured=False,
        kinds=kinds,
        splits=splits,
    )
    label = label_of(asked, first, last, listed, before, config.name)
    return Loaded(source, pinned, stored, label, days, settings.lookback)


def _asked(
    first: date,
    last: date,
    instruments: Sequence[InstrumentId],
    by: str,
    repeats: int | None,
    reason: str | None,
) -> tuple[InstrumentId, ...]:
    asked = tuple(instruments)
    if isinstance(instruments, str) or not asked or len(set(asked)) != len(asked):
        raise Halt("a load names its instruments, each once")
    if last < first:
        raise Halt(f"the span ends on {last.isoformat()}, before {first.isoformat()}")
    if _LOGIN.fullmatch(by) is None:
        raise Halt("a load names who runs it by a GitHub login")
    if (repeats is None) != (reason is None) or (reason is not None and not reason.strip()):
        raise Halt("a second load names both the earlier one and why it is loaded again")
    if reason is not None and (len(reason) > _REASON or not reason.isprintable()):
        raise Halt(f"a reason is one line of at most {_REASON} characters")
    return asked


def _settings(
    checkout: Path, strategy: str, asked: tuple[InstrumentId, ...], first: date, last: date
) -> tuple[StrategyConfig, DataSettings, list[date]]:
    if strategy not in tracked_strategies(checkout / STRATEGIES):
        raise Halt(f"no strategy {strategy!r} is tracked")
    (config,) = load_strategies(checkout / STRATEGIES, [strategy])
    settings = replace(data_settings([config]), instruments=asked)
    if others := sorted(set(asked) - set(config.instruments)):
        raise Halt(f"{strategy} does not trade {_spelled(others)}")
    days = [session.day for session in load_sessions().between(first, last)]
    if len(days) < settings.lookback:
        raise Halt(
            f"the span holds {len(days)} sessions, and a decision of {strategy} reads "
            f"{settings.lookback}, so no decision fits it"
        )
    return config, settings, days


def _refuse_unnamed_repeat(
    loads: Sequence[StoredLoad], strategy: str, test: str, sha256: str, repeats: int | None
) -> None:
    """Halt on a run already loaded that does not say so, and on one that names another load.

    A repeat names the newest load of its run, since an older one says nothing of whether the
    newest left a result.
    """
    same = [
        s.record.number
        for s in loads
        if s.record.strategy == strategy
        and (s.record.test == test or s.record.test_sha256 == sha256)
    ]
    if repeats is None and same:
        raise Halt(
            f"load {same[-1]} is of the same strategy and written test, so this one names that "
            "load and why it is loaded again"
        )
    if repeats is not None and repeats not in same:
        raise Halt(
            f"no load {repeats} of the same strategy and written test is stored, so this one is "
            "no second load"
        )
    if repeats is not None and repeats != same[-1]:
        raise Halt(
            f"load {same[-1]} is the newest of the same strategy and written test, so this one "
            f"names that load and not load {repeats}"
        )


def _refuse_other_source(bars: Sequence[ListedBar], windows: Sequence[Window]) -> None:
    """Halt on a partition from another file than the newest window over its session names."""
    for bar in bars:
        over = [
            w for w in windows if bar.instrument in w.instruments and w.first <= bar.day <= w.last
        ]
        if over and bar.source != over[-1].bars[bar.instrument].manifest_source:
            raise Halt(
                f"the lake's {bar.key} came from {bar.source}, and window {over[-1].name!r} was "
                f"written against {over[-1].bars[bar.instrument].manifest_source}"
            )


def _record(
    store: BlobStore, record: LoadRecord, earlier: Callable[[], tuple[StoredLoad, ...]]
) -> tuple[StoredLoad, tuple[StoredLoad, ...]]:
    """Create the record at the next free number, and give it with every load before it.

    A create the store refused as racing another one landed nothing, so it is
    tried again. A create with no answer may have landed, so its number is read
    back, and only its own bytes there say it did. The bytes are first read as
    every later load will read them, because a record that did not read would
    refuse each of those and could never be corrected.
    """
    for _ in range(_TRIES):
        before = earlier()
        number = len(before) + 1
        data, key = encode(replace(record, number=number)), load_key(number)
        try:
            stored = _stored(key, number, data)
        except Halt as halt:
            raise Halt(
                f"this load's record would not read back, so none was stored: {halt}"
            ) from None
        try:
            store.create(key, data, stored.sha256)
            return stored, before
        except (Conflict, KeyExists):
            continue
        except StoreUnavailable as error:
            try:
                landed = store.get(key) == data
            except StoreError:
                landed = False
            if landed:
                return stored, before
            raise Halt(
                f"the store gave no answer to the record of this load ({error.answer}) and does "
                f"not show it at {key}, so nothing was handed over. It may still land there, "
                "so read the stored loads before another try"
            ) from None
    raise Halt(f"{_TRIES} tries found no free number for the record, so nothing was handed over")


# The checkout


def _checked_out(checkout: Path, github: GitHub, read: Mapping[Path, bytes]) -> tuple[str, str]:
    """The clean commit that runs and `main`'s, once `main` holds each file as it was read."""
    if uncommitted(checkout):
        raise Halt("the checkout holds uncommitted changes, so no commit names what would run")
    commit = commit_of(checkout)
    if _COMMIT.fullmatch(commit) is None or not github.holds(commit):
        raise Halt(f"GitHub does not hold the commit that would run, {commit}. Push it first")
    main = github.main_head()
    for path, held in read.items():
        if github.file(path.as_posix(), main) != held:
            raise Halt(
                f"{path.as_posix()} differs from the one GitHub's main holds at {main}, so it "
                "is merged, or main is, before a load"
            )
    return commit, main


def commit_of(checkout: Path) -> str:
    """The commit a checkout is at."""
    return _git(checkout, "rev-parse", "HEAD").strip()


def uncommitted(checkout: Path) -> bool:
    """Whether a checkout holds a change no commit does."""
    return bool(_git(checkout, "status", "--porcelain", "--untracked-files=normal"))


def _git(checkout: Path, *argv: str) -> str:
    try:
        done = subprocess.run(
            ["git", "-C", str(checkout), *argv], check=False, capture_output=True, text=True
        )
    except OSError as error:
        raise Halt(f"git could not run ({type(error).__name__})") from None
    if done.returncode != 0:
        raise Halt(f"git {argv[0]} refused the checkout, so nothing names what would run")
    return done.stdout


def _inside(checkout: Path, path: str) -> Path:
    root = checkout.resolve()
    found = (root / path).resolve()
    if not found.is_relative_to(root):
        raise Halt("the written test is not a file of the repository")
    return found.relative_to(root)


def _bytes(checkout: Path, path: Path) -> bytes:
    try:
        return (checkout / path).read_bytes()
    except OSError as error:
        raise Halt(f"{path.as_posix()} cannot be read ({type(error).__name__})") from None
