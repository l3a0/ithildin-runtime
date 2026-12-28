"""The one test of `chan_bollinger` on GLD and USO from 2012-04-10 to 2026-09-03, for #922.

`later_years.md` beside this file is the written test, and every rule here is one of its. The
first command loads the held-out window once, trades it through `engine.py`, saves the result
on this machine and then in marketlake's backup bucket, and only then works the figures out. The
second sends a saved file the bucket lacks and works them out again, and reads no price of the lake.

    python -m research.chan_bollinger.later --bucket NAME --prefix LAKE --work FOLDER --by LOGIN \
        [--repeats NUMBER --reason TEXT --after FOLDER]
    python -m research.chan_bollinger.later --bucket NAME --saved FILE

A run that fails before its result is saved prints why with each number masked, and no figure.
docs/what-a-person-runs.md holds the steps that work the figures out again from the saved file.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, NoReturn, TextIO

from tests.support import trading

from ithildinruntime.adapters import AwsClients, HistoryClock, S3Bucket, S3Store
from ithildinruntime.adapters.clocks import SystemTimer
from ithildinruntime.core import (
    BlobStore,
    Bucket,
    BucketObject,
    Fill,
    Halt,
    InstrumentId,
    KeyExists,
    StoreError,
    StoreUnavailable,
    StrategyConfig,
    decode,
    encode,
    load_strategies,
    sha256_of,
)
from ithildinruntime.data.mirror import MANIFEST
from ithildinruntime.runtime import held_out_load as step
from research.chan_bollinger import engine, later_figures
from research.chan_bollinger.runs import LEGS, STRATEGY

TEST = "research/chan_bollinger/later_years.md"
FIRST, LAST = date(2012, 4, 10), date(2026, 9, 3)
RESULTS = "ithildin-runtime/held-out/results/"
FORMAT = 1
_REGION = "us-east-1"
# How often a read of the lake that got no answer is asked again, and the seconds between.
_ASKS, _PAUSE = 6, 10.0
_LOG = "log.txt"
# What the file beside a saved result ends in, which holds the result's SHA-256.
_HASH = ".sha256"


@dataclass(frozen=True)
class DayCloses:
    """One session's close of each leg, as the run read it."""

    session: date
    closes: Mapping[InstrumentId, Decimal]


@dataclass(frozen=True)
class Saved:
    """What one run left, as its file holds it.

    `loads` and `reads` count the earlier uses of the window the load's label names, and
    `settings` names the strategy's own that came from one. `closes` holds every session of
    the window, the ones before the first decision included.
    """

    format: int
    load: str
    load_sha256: str
    commit: str
    strategy: str
    config_hash: str
    loads: int
    reads: int
    settings: tuple[str, ...]
    as_of: Mapping[InstrumentId, date]
    closes: tuple[DayCloses, ...]
    sessions: tuple[date, ...]
    fills: tuple[Fill, ...]
    held: Mapping[InstrumentId, Decimal]
    events: tuple[engine.Event, ...]
    flagged: tuple[engine.Flagged, ...]


class Steady:
    """The lake's bucket, asked again where it does not answer, with its manifest read once.

    A decision reads the whole manifest, and one held here cannot change during the run. Each
    price file is still checked against it, so a run reads the files its record names.
    """

    def __init__(self, lake: Bucket, pause: Callable[[float], None] = time.sleep) -> None:
        self._lake, self._pause = lake, pause
        self._manifest: BucketObject | None = None

    def list(self, prefix: str) -> Sequence[str]:
        return self._lake.list(prefix)

    def read(self, key: str, version: str | None = None) -> BucketObject:
        if key == MANIFEST and self._manifest is not None:
            return self._manifest
        for left in reversed(range(_ASKS)):
            try:
                found = self._lake.read(key, version)
                break
            except StoreUnavailable:
                if not left:
                    raise
                self._pause(_PAUSE)
        if key == MANIFEST:
            self._manifest = found
        return found


# The run


def run(
    first: date,
    last: date,
    test: str,
    *,
    by: str,
    lake: Bucket,
    store: BlobStore,
    work: Path,
    repeats: int | None = None,
    reason: str | None = None,
    after: Path | None = None,
    github: step.GitHub | None = None,
    checkout: Path = step.CHECKOUT,
    progress: Callable[[str], None] = lambda words: None,
    **given: Any,
) -> Path:
    """Load the window, trade it once and save the result, giving the file on this machine.

    `after` is the work folder of the load a repeat follows. Nothing is worked out from the
    result here. `given` is what a test hands the load.
    """
    github = github or step.GhMain()
    _refuse_other_commit(checkout, github, test)
    if _tracked(work):
        raise Halt("the work folder is inside a git checkout, and the result stays out of one")
    if work.exists() and any(work.iterdir()):
        raise Halt("the work folder is not empty. Each try gets a new empty one")
    if repeats is not None:
        _refuse_a_saved_result(repeats, after)
    # A result saved for any load ends the loading, and a person reads it back instead.
    if kept := list(store.list(RESULTS, None)):
        raise Halt(f"the bucket already holds the result {kept[-1]}, so nothing is loaded again")
    (strategy,) = load_strategies(checkout / step.STRATEGIES, [STRATEGY.name])
    if strategy.config_hash != STRATEGY.config_hash:
        raise Halt("the checkout's strategy is not the one this code was loaded with")
    work.mkdir(parents=True, exist_ok=True)
    with _logged(work / _LOG):
        return _load_and_trade(
            first,
            last,
            test,
            strategy,
            work,
            progress,
            **{
                "by": by,
                "lake": lake,
                "store": store,
                "repeats": repeats,
                "reason": reason,
                "github": github,
                "checkout": checkout,
                **given,
            },
        )


def _load_and_trade(
    first: date,
    last: date,
    test: str,
    strategy: StrategyConfig,
    work: Path,
    progress: Callable[[str], None],
    **given: Any,
) -> Path:
    clock = HistoryClock(readings=None)
    loaded = step.load(
        first,
        last,
        LEGS,
        strategy.name,
        test,
        mirror=work / "mirror",
        clock=clock,
        timer=SystemTimer(),
        **given,
    )
    number = loaded.stored.record.number
    # Names the load this folder is of, so a repeat that names the folder is checked by it.
    (work / _mark(number)).touch()
    progress(f"load {number} is recorded, and the run begins")
    traded = engine.trade(
        loaded, strategy, loaded.first_decision, last, work / "run", clock, progress
    )
    if loaded.refused:
        raise engine.Void(f"a read was refused: {loaded.refused[0][1]}", len(traded.sessions))
    data = encode(
        Saved(
            format=FORMAT,
            load=loaded.stored.key,
            load_sha256=loaded.stored.sha256,
            commit=loaded.stored.record.commit,
            strategy=strategy.name,
            config_hash=strategy.config_hash,
            loads=len(loaded.label.loads),
            reads=len(loaded.label.reads),
            settings=loaded.label.settings,
            as_of=traded.as_of,
            closes=tuple(DayCloses(*day) for day in sorted(traded.closes.items())),
            sessions=traded.sessions,
            fills=traded.fills,
            held=traded.held,
            events=tuple(traded.events),
            flagged=tuple(traded.flagged.values()),
        )
    )
    decode(data, Saved)
    path = work / Path(loaded.stored.key).name
    # First, so that a run that dies between the two leaves no result without its hash.
    _write_whole(path.with_suffix(_HASH), sha256_of(data).encode())
    _write_whole(path, data)
    # The two names are on the disk only once the folder is. Last, so that a folder that will
    # not sync loses no result.
    folder = os.open(work, os.O_RDONLY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)
    return path


def _write_whole(path: Path, data: bytes) -> None:
    """Write a file under its own name only once all of it is on the disk."""
    part = path.with_suffix(".part")
    with open(part, "wb") as held:
        held.write(data)
        held.flush()
        os.fsync(held.fileno())
    os.replace(part, path)


def _tracked(folder: Path) -> bool:
    """Whether a folder is, or would be made, inside a git checkout, this one or any other."""
    held = next(at for at in (folder.resolve(), *folder.resolve().parents) if at.exists())
    asked = subprocess.run(
        ["git", "-C", str(held), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "LC_ALL": "C"},
    )
    # Git can also refuse to answer, as over who owns a checkout, which is no sign of none.
    return asked.returncode == 0 or "not a git repository" not in asked.stderr


def _mark(number: int) -> str:
    return f"load-{number:06d}"


def _refuse_a_saved_result(repeats: int, after: Path | None) -> None:
    """Halt on a repeat of a load whose own folder shows that a result was begun.

    The step takes only the newest load, so no other folder can hold a later result.
    """
    if after is None or [p.name for p in after.glob("load-*")] != [_mark(repeats)]:
        raise Halt(
            f"a repeat names with --after the work folder of the load it follows, which holds "
            f"the file {_mark(repeats)}, so a result saved there is not loaded again. Where no "
            "folder holds it, the owner rules"
        )
    with open(after / _LOG, "a") as log:
        try:
            fcntl.flock(log, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Halt("the load it follows is still running, so nothing is loaded again") from None
    # The hash and the unfinished file are named after the load too, so any of them says that
    # a result was begun here, wherever it is now.
    if begun := sorted(p.name for p in after.glob(f"{repeats:06d}.*")):
        raise Halt(
            f"that folder holds {begun[0]}, so a result was begun. Send the .json file with "
            "--saved. Where there is none, the owner rules"
        )


class _LogFile(logging.FileHandler):
    def handleError(self, record: logging.LogRecord) -> None:  # noqa: N802
        """Say nothing where a line cannot be written, since the default prints it to stderr."""


@contextmanager
def _logged(path: Path) -> Iterator[None]:
    """Send every log line to one file, since an error's own words hold paths and prices.

    The file is locked until the run ends, however it ends, which is how a repeat tells.
    """
    handler, root = _LogFile(path, encoding="utf-8"), logging.getLogger()
    fcntl.flock(handler.stream, fcntl.LOCK_EX)
    root.addHandler(handler)
    try:
        yield
    finally:
        root.removeHandler(handler)
        handler.close()


def _refuse_other_commit(checkout: Path, github: step.GitHub, test: str) -> None:
    """Halt unless the checkout is at the commit of `main` that last changed the written test."""
    named = github.last_change(test)
    if named is None:
        raise Halt(f"GitHub's main holds no {test}, so no written test is merged")
    here = step.commit_of(checkout)
    if here != named:
        raise Halt(
            f"the checkout is at {here}, and the commit of main that last changed {test} is "
            f"{named}. The run is made from that one, whose code its merge approved"
        )


def _refuse_other_code(checkout: Path) -> None:
    """Halt unless the code that runs is the checkout's, whose commit the run is checked by."""
    for held in (__file__, trading.__file__):
        if held is None or not Path(held).resolve().is_relative_to(checkout.resolve()):
            raise Halt("the code that runs is not this checkout's. Unset PYTHONPATH and run again")


def send(path: Path, store: BlobStore) -> bytes:
    """The saved file's bytes, once the bucket holds them beside the load they came from."""
    data = path.read_bytes()
    saved = read(data)
    if sha256_of(store.get(saved.load)) != saved.load_sha256:
        raise Halt(f"the bucket's {saved.load} is not the record this result came from")
    key, held = RESULTS + Path(saved.load).name, list(store.list(RESULTS, None))
    if others := [other for other in held if other != key]:
        raise Halt(f"the bucket holds the result {others[0]} of another load. The owner rules")
    beside = path.with_suffix(_HASH)
    # A file fetched back from the bucket has none, and is compared with the bucket's below.
    if not held and not (beside.is_file() and beside.read_text() == sha256_of(data)):
        raise Halt("the saved file is not the one its run wrote, by the SHA-256 beside it")
    try:
        store.create(key, data, sha256_of(data))
    except KeyExists:
        pass
    if store.get(key) != data:
        raise Halt(f"the bucket holds another result at {key}, so this one is not sent")
    return data


def read(data: bytes) -> Saved:
    saved = decode(data, Saved)
    if saved.format != FORMAT:
        raise Halt(f"the saved file is of format {saved.format}, and this code reads {FORMAT}")
    return saved


# The command


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # argparse repeats what was typed, which can be a path.
        named = "required" in message
        raise Halt(message if named else "an argument is unknown, or its value was not read")


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = _Parser(prog="later", allow_abbrev=False)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--saved", type=Path)
    parser.add_argument("--prefix")
    parser.add_argument("--work", type=Path)
    parser.add_argument("--by")
    parser.add_argument("--repeats", type=int)
    parser.add_argument("--reason")
    parser.add_argument("--after", type=Path)
    given = parser.parse_args(argv)
    asked = (given.prefix, given.work, given.by)
    if given.saved is None and None in asked:
        raise Halt("a run names --prefix, --work and --by, and --saved names a run already made")
    if given.saved is not None and any((*asked, given.repeats, given.reason, given.after)):
        raise Halt("--saved reads a run already made, so it takes nothing a run does")
    return given


def main(
    argv: Sequence[str] | None = None,
    *,
    span: tuple[date, date, str] = (FIRST, LAST, TEST),
    store: BlobStore | None = None,
    lake: Bucket | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
    **given: Any,
) -> int:
    """The command. Every argument past `argv` is a test's or a rehearsal's."""
    asked: argparse.Namespace | None = None

    def say(words: str) -> None:
        print(words, file=out or sys.stdout, flush=True)

    try:
        asked = _arguments(argv)
        if store is None:
            clients = AwsClients(_REGION)
            if clients.method() is None:
                raise Halt("no AWS login was found, so sign in and set AWS_PROFILE to its profile")
            store = S3Store(clients.s3(), asked.bucket)
            if asked.saved is None:
                _refuse_other_code(step.CHECKOUT)
                lake = S3Bucket(clients.s3(), asked.bucket, asked.prefix)
        path = asked.saved
        if path is not None and _tracked(path.parent):
            raise Halt("the saved file is inside a git checkout, and the result stays out of one")
        if path is None:
            assert lake is not None
            path = run(
                *span,
                by=asked.by,
                lake=Steady(lake),
                store=store,
                work=asked.work,
                repeats=asked.repeats,
                reason=asked.reason,
                after=asked.after,
                progress=say,
                **given,
            )
            held = path.with_suffix(_HASH).read_text()
            say(f"the result is saved in the work folder as {path.name}, at SHA-256 {held}")
        data = send(path, store)
        say(f"the bucket holds the result, at SHA-256 {sha256_of(data)}")
        here = given.get("checkout", step.CHECKOUT)
        worked = {"commit": step.commit_of(here), "uncommitted": step.uncommitted(here)}
        try:
            figures = later_figures.work_out(
                read(data), sha256_of(data), worked, given.get("splits")
            )
        except Halt as halt:
            # Its words can hold a price, and it stops the report before any figure is out.
            raise Halt(engine.hidden(halt.reason)) from None
        say(json.dumps(figures, indent=1))
        say("\n\n".join(later_figures.tables(figures).values()))
    except Exception as error:
        print(f"later: {_said(error, asked)}", file=err or sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("later: stopped by hand", file=err or sys.stderr)
        return 1
    return 0


def _said(error: Exception, asked: argparse.Namespace | None) -> str:
    """Why the command stopped, on one line, with no bucket, folder, price or result in it."""
    match error:
        case Halt():
            said = error.reason
        case engine.Void():
            said = f"the run is void and reports no figure: {error}"
        case StoreError():
            said = f"the bucket did not answer for {error.key}"
        case _:
            # An error's own words can hold a value the run worked with.
            said = f"{type(error).__name__}"
    named = (asked.bucket, asked.work, asked.saved, asked.after) if asked is not None else ()
    # The longest first, since one folder's path can start another's. A void run's words have
    # their digits hidden already, so each name is also looked for in that form.
    for text in (*sorted(map(str, filter(None, named)), key=len, reverse=True), str(Path.home())):
        put = "~" if text == str(Path.home()) else "<given>"
        said = said.replace(text, put).replace(engine.hidden(text), put)
    return " ".join(said.split())


if __name__ == "__main__":
    sys.exit(main())
