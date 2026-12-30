"""The command that stores the sealed rows of each quote a provisional snapshot used.

    python -m ithildinruntime.runtime.sealed_rows [--date YYYY-MM-DD]

It runs in the data worker's role, as a job apart from any decision, so it
stops none and needs no next run. #11 schedules it, and its comparison reads
what it stores. `data.sealed_rows` reads marketlake, and this only wires it.
How a run goes, in order.

1. **It reads each session of its window.** The window is the last `WINDOW`
   sessions whose close has passed, or the one session `--date` names. For each,
   the run is the session's date, and its plan is at `plan_key`. A session with
   no plan ran nothing.
2. **It reads each decision's first capture of data's snapshot**, at its
   `output_key`, whatever data's result says, because a snapshot can sit under
   a result with no output or under no result at all. A later capture at
   `attempt_key` traded on nothing, so it is owed nothing, and so is a snapshot
   that is not provisional. One snapshot that cannot be read stops no other.
3. **It stores marketlake's answer** as a `core.SealedRows` at
   `output_key(..., "data", "sealed")`, beside the snapshot, under a header that
   names the snapshot by key and SHA-256, the snapshot's own configuration
   hashes and the command's own release. A day whose partitions are not all
   listed and linked has no answer yet, so nothing is stored, and the next run
   reads it again.
4. **No stored answer is final.** marketlake publishes no time by which its
   battery's verdict exists, so a later read whose answer differs from the
   newest stored record lands at the next `attempt_key`, counting from 2, and
   never over one. `SealedRows.same_answer` says what counts, and the release
   and the read time do not, so a run after a release writes nothing new. A
   later record pages nothing of its own, since #11's comparison pages on what
   it finds.
5. **At the window's end**, a session whose partitions the manifest never
   listed gets a record naming each, why, and the manifest's SHA-256, so a day that never
   arrived reads apart from a command that never ran. A run by `--date` has no
   window, so it writes no such record. A run that never reached the window's
   end writes none either, so a missed run is seen only by #11's check that
   the job ran.

It prints one line for each snapshot owed a record, and one for a session
with no plan or no provisional snapshot, which is owed nothing. It exits 0 when every such
snapshot got its record or waits on marketlake, because the manifest does not
list a partition yet. It exits 1 when the session's plan could not be read or
was refused, a snapshot could not be read, was refused or did not hold exactly
one snapshot, a record could not be stored, marketlake's manifest or a file it
lists for every read could not be read, or a listed partition's download
failed or differed from the manifest. None of those stores a record, the last
two because the fault may be the runtime's own, so the session stays owed and
the next run, or a run by `--date`, reads it again. A plan or snapshot of a
format this release's codec refuses stays owed until a step runs the release
that wrote it. A session whose plan names other strategies than the environment
runs now stays owed too, and exits 1, because a bundle adds rows to the security
master, so an answer read with another's could replace a good record with a worse
one. A setting it cannot read, strategies nothing names, a `--date` that is no session, a
session table, security master or other reference file it cannot load, or a
mirror folder it cannot make exits 2.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable, Sequence
from datetime import date, datetime
from typing import TextIO

from ithildinruntime.adapters import LogAlerts, S3Store, SystemTimer
from ithildinruntime.core import (
    DATA_STAGE,
    SEALED_OUTPUT,
    SNAPSHOT_OUTPUT,
    BlobHeader,
    BlobStore,
    CodecError,
    Halt,
    Mode,
    OutputFile,
    SealedRows,
    SessionTable,
    Snapshot,
    StageKind,
    Storage,
    Timer,
    attempt_key,
    decode_output,
    encode_output,
    hold_to_plan,
    load_sessions,
    output_key,
    plan_key,
    read_plan,
    run_part,
    sha256_of,
)
from ithildinruntime.data import Mirror
from ithildinruntime.data.added import load_reference
from ithildinruntime.data.mirror import LakeRoot
from ithildinruntime.data.reference import SecurityMaster
from ithildinruntime.data.sealed_rows import NotYet, read_sealed_rows

from .data_worker import DataBuckets
from .deployment import what_runs
from .settings import SettingError, Settings, read_settings

__all__ = [
    "SEALED_FORMAT",
    "WINDOW",
    "Owed",
    "chosen",
    "main",
    "store_sealed_rows",
    "window",
    "wire",
]

# The format of the record's header.
SEALED_FORMAT = 1

# How many sessions a scheduled run reads, newest first. #11's comparison bound
# sets it once written: a day is read again until #11 would page for it. Until
# then it stands at a week of sessions.
WINDOW = 5

# What a run exits with.
OK, FAILED, SETTING = 0, 1, 2


def window(sessions: SessionTable, now: datetime, size: int = WINDOW) -> tuple[date, ...]:
    """The last `size` sessions whose close is at or before `now`, oldest first."""
    days = sorted(d for d, s in sessions.sessions.items() if s.close <= now)
    return tuple(days[-size:])


class Owed:
    """One run's lines and whether any snapshot failed, written to `out` as they come."""

    def __init__(self, out: TextIO) -> None:
        self._out = out
        self.failed = False
        self.lines = 0

    def say(self, key: str, what: str, *, failed: bool = False) -> None:
        print(f"{key}: {what}", file=self._out, flush=True)
        self.failed = self.failed or failed
        self.lines += 1


def store_sealed_rows(
    *,
    storage: Storage,
    mirror: Mirror,
    deployment: str,
    mode: Mode,
    release: str,
    bundle: str | None,
    sessions: SessionTable,
    master: SecurityMaster,
    days: Sequence[date],
    window_end: date | None,
    out: TextIO,
    report: Callable[[], None] = lambda: None,
) -> int:
    """Store the sealed rows each provisional snapshot of `days` is owed, and give the exit code.

    `window_end` is the oldest session of a scheduled run's window, whose
    partitions that never arrived get a record of their own, and `None` for a
    run by date. `bundle` is the strategy bundle whose rows `master` holds, or
    `None` for the image's own, and a session that ran another is left as it is.
    """
    owed = Owed(out)
    roots: list[LakeRoot | Halt] = []

    def root() -> LakeRoot | Halt:
        if not roots:
            try:
                roots.append(mirror.open())
            except Halt as halt:
                roots.append(halt)
        return roots[0]

    try:
        for day in days:
            _session(
                storage,
                mirror,
                root,
                deployment,
                mode,
                release,
                bundle,
                sessions,
                master,
                day,
                day == window_end,
                owed,
                report,
            )
    finally:
        for made in roots:
            if isinstance(made, LakeRoot):
                made.remove()
    return FAILED if owed.failed else OK


def _session(
    storage: Storage,
    mirror: Mirror,
    root: Callable[[], LakeRoot | Halt],
    deployment: str,
    mode: Mode,
    release: str,
    bundle: str | None,
    sessions: SessionTable,
    master: SecurityMaster,
    day: date,
    at_end: bool,
    owed: Owed,
    report: Callable[[], None],
) -> None:
    run = run_part(mode, day, day)
    key = plan_key(deployment, run)
    try:
        data = storage.find_blob(key)
        plan = None if data is None else read_plan(data)
    except Halt as halt:
        owed.say(key, f"could not be read: {halt.reason}", failed=True)
        return
    except CodecError as error:
        owed.say(
            key,
            f"holds no plan this release's codec reads, {error}, so the session stays owed "
            "until a step runs the release that wrote it",
            failed=True,
        )
        return
    if plan is None:
        owed.say(key, "holds no plan, so the session is owed nothing")
        return
    session = sessions.session(day)
    before = owed.lines
    for decision in plan.decisions:
        snap_key = output_key(deployment, run, decision.at, DATA_STAGE, SNAPSHOT_OUTPUT)
        try:
            found = storage.find_blob(snap_key)
        except Halt as halt:
            owed.say(snap_key, f"could not be read: {halt.reason}", failed=True)
            continue
        if found is None:
            continue
        try:
            file = decode_output(found, Snapshot)
        except CodecError as error:
            owed.say(
                snap_key,
                f"is of a format this release's codec refuses, {error}, so it stays owed "
                "until a step runs the release that wrote it",
                failed=True,
            )
            continue
        if len(file.entries) != 1:
            owed.say(snap_key, f"holds {len(file.entries)} snapshots, not one", failed=True)
            continue
        (snapshot,) = file.entries
        if not snapshot.provisional:
            continue
        try:
            hold_to_plan(plan, bundle)
        except Halt as halt:
            owed.say(
                key,
                f"stays owed until a step holds the strategies it ran, because {halt.reason}",
                failed=True,
            )
            return
        made = root()
        if isinstance(made, Halt):
            said = f"marketlake could not be read, so nothing is stored: {made.reason}"
            owed.say(snap_key, said, failed=True)
            continue
        answer = read_sealed_rows(mirror, made, snapshot, session, master, report)
        if isinstance(answer, NotYet):
            since = "; ".join(answer.reasons)
            if answer.unread:
                said = f"a listed partition could not be downloaded, so nothing is stored: {since}"
                owed.say(snap_key, said, failed=True)
                continue
            if not at_end:
                owed.say(snap_key, f"waits on marketlake, since {since}")
                continue
            answer = SealedRows(
                decision_at=snapshot.decision_at,
                day=day,
                quarantine=None,
                legs={},
                never=answer.never,
                why=answer.reasons,
                manifest=made.manifest.sha256,
            )
        header = BlobHeader(
            format=SEALED_FORMAT,
            deployment=deployment,
            run=run,
            stage=DATA_STAGE,
            kind=str(StageKind.CAPTURING),
            decision_at=snapshot.decision_at,
            inputs={snap_key: sha256_of(found)},
            release=release,
            config_hashes=file.header.config_hashes,
        )
        _store(storage, deployment, run, snapshot.decision_at, snap_key, header, answer, owed)
    if owed.lines == before:
        owed.say(key, "holds no provisional snapshot, so the session is owed nothing")


def _store(
    storage: Storage,
    deployment: str,
    run: str,
    at: datetime,
    snap_key: str,
    header: BlobHeader,
    answer: SealedRows,
    owed: Owed,
) -> None:
    """Store `answer` at the first free key, unless the newest record already holds it."""
    data = encode_output(SealedRows, OutputFile(header, (answer,), False))

    def key_for(n: int) -> str:
        if n == 1:
            return output_key(deployment, run, at, DATA_STAGE, SEALED_OUTPUT)
        return attempt_key(deployment, run, at, DATA_STAGE, SEALED_OUTPUT, n)

    try:
        n, newest = 1, None
        while (held := storage.find_blob(key_for(n))) is not None:
            newest, n = held, n + 1
        if newest is not None:
            if answer.never:
                owed.say(snap_key, f"{key_for(n - 1)} already holds a record, so nothing is added")
                return
            if _same(newest, answer):
                owed.say(snap_key, f"{key_for(n - 1)} already holds this answer")
                return
        stood = storage.keep(key_for(n), data)
    except Halt as halt:
        owed.say(snap_key, f"its record could not be stored: {halt.reason}", failed=True)
        return
    if stood.sha256 != sha256_of(data):
        owed.say(
            snap_key,
            f"another run stored {key_for(n)} first, so the next run compares with it",
        )
        return
    said = "never arrived, so " if answer.never else ""
    owed.say(snap_key, f"{said}stored {key_for(n)}")


def _same(data: bytes, answer: SealedRows) -> bool:
    """Whether a stored record holds `answer`. One this release cannot read never does."""
    try:
        file = decode_output(data, SealedRows)
    except CodecError:
        return False
    return len(file.entries) == 1 and file.entries[0].same_answer(answer)


def _storage(store: BlobStore, mode: Mode, timer: Timer) -> Storage:
    from .entry import RETRY, owner_step

    return Storage(
        store,
        timer=timer,
        pause=time.sleep,
        retry=RETRY,
        alerts=LogAlerts("data"),
        owner_step=owner_step(mode),
    )


def chosen(
    sessions: SessionTable, when: date | None, now: datetime
) -> tuple[tuple[date, ...], date | None]:
    """The sessions a run reads, and the window's end, which a run by date has none of.

    A scheduled run's window ends on its oldest session only once it holds
    `WINDOW` of them, so a table too short for a whole window records nothing as
    never arrived. A date the session table holds no session on halts.
    """
    if when is not None:
        sessions.session(when)
        return (when,), None
    days = window(sessions, now)
    return days, days[0] if len(days) == WINDOW else None


def wire(settings: Settings, clients: object | None = None) -> tuple[BlobStore, DataBuckets]:
    """The runtime's store and marketlake's buckets, in the environment `settings` names.

    marketlake's buckets are the ones the data worker reads, from
    `entry.data_lake`. On a machine of its own the store is the environment's
    folder with no routes or pipes, because no worker waits on the record this
    command writes.
    """
    from .entry import _clients, _path, data_lake

    place = settings.environment
    if place.machine is not None:
        from ithildinruntime.adapters import FolderStore

        store: BlobStore = FolderStore(_path(settings.store, "store"), bucket=place.bucket)
        return store, data_lake(settings, None)
    made = clients or _clients(settings, "data")
    return S3Store(made.s3(), place.bucket), data_lake(settings, made)  # type: ignore[attr-defined,arg-type]


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m ithildinruntime.runtime.sealed_rows",
        description="Store the sealed rows of each quote a provisional snapshot used.",
    )
    parser.add_argument("--date", type=date.fromisoformat, help="read this one session alone")
    return parser.parse_args(argv)


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    clients: object | None = None,
    timer: Timer | None = None,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
) -> int:
    """Read the machine's settings, wire the data role's adapters, and store what is owed."""
    args = _arguments(argv)
    timer = timer or SystemTimer()
    try:
        settings = settings or read_settings()
        release = settings.release()
    except SettingError as error:
        print(f"a setting stops the command: {error}", file=err)
        return SETTING
    try:
        sessions = load_sessions()
        runs = what_runs(settings.environment)
        master = load_reference(runs.source.reference, sessions).master
        days, end = chosen(sessions, args.date, timer.now())
    except Halt as halt:
        print(f"the command cannot start: {halt.reason}", file=err)
        return SETTING
    place = settings.environment
    store, lake = wire(settings, clients)
    try:
        mirror = Mirror(lake.lake, settings.mirror)
    except OSError as error:
        print(f"the mirror's folder {settings.mirror} cannot be made: {error.strerror}", file=err)
        return SETTING
    return store_sealed_rows(
        storage=_storage(store, place.mode, timer),
        mirror=mirror,
        deployment=place.deployment.name,
        mode=place.mode,
        release=release,
        bundle=runs.bundle,
        sessions=sessions,
        master=master,
        days=days,
        window_end=end,
        out=out,
    )


if __name__ == "__main__":
    raise SystemExit(main())
