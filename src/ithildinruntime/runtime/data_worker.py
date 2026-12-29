"""The data worker's row in the stage table, its buckets and its handler.

Each worker's file declares its own stage's row, and `runtime/deployment.py`
puts every row into one table, as `runtime.loop.table` says. `runtime.entry`
starts the worker. Data's stage is capturing and reads no other
stage's result.

The entry point builds the two read-only buckets and hands them to `data`, which
imports no adapter, so every mode runs one `LakeSource` and differs only in
the buckets, the clock, whether that clock is measured and, on shadow alone,
the run's move drill blob. One bucket holds marketlake's lake and the other,
beside it, the capture segments of days not yet sealed. Both come from one
configured name, with `-live` after it for the second.

Shadow wraps its `LakeSource` in `ShadowMoveDrill`, which reads the run's
`runs/shadow/<run>/drills/move.json` at each decision, as execution's
`_Shadow` reads the run's faults blob. The blob plants one move flag on one
instrument's quote midpoint at one decision, so a drill pages a flagged move
from a running shadow with no price planted. A backtest, paper and live never
build the wrapper, and the `data` package holds no branch on the mode.

1. A backtest reads a folder that holds marketlake's lake and the folder beside
   it, with no credential. A folder that is not there lists no segment.
2. Shadow, paper and live read two prefixes of marketlake's bucket in S3, through
   the data worker's read-only role. Each environment's bucket name, its prefix
   and the mirror's directory are configuration, as docs/design.md's `##
   Configuration` says. The `ci` row, which names `OnOneMachine`, reads two
   folders as a backtest does, whatever its mode.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, NamedTuple

from ithildinruntime.adapters import FolderBucket, S3Bucket
from ithildinruntime.core import (
    DAILY,
    BlobRef,
    Bucket,
    Clock,
    Halt,
    InstrumentId,
    Mode,
    MoveDrill,
    SessionTable,
    Snapshot,
    StageKind,
    Storage,
    Timer,
    drill_move_key,
    load_sessions,
    read_move_drill,
    sha256_of,
)
from ithildinruntime.data import STAGE, DataStage, LakeSource, Mirror, data_settings
from ithildinruntime.data.added import Reference, load_reference
from ithildinruntime.data.reference import QuoteKinds
from ithildinruntime.data.source import Reading
from ithildinruntime.data.spikes import MOVE, quote_flags
from ithildinruntime.data.splits import SplitRecord

from .loop import Stage, Table

__all__ = [
    "DATA_ROW",
    "NOTHING_ADDED",
    "DataBuckets",
    "ShadowMoveDrill",
    "data_buckets",
    "data_handler",
]

# The reference rows of a deployment that runs the image's strategies, which adds none.
NOTHING_ADDED: Mapping[str, str] = MappingProxyType({})


DATA_ROW = Stage(STAGE, StageKind.CAPTURING)


_LIVE = "-live"


class DataBuckets(NamedTuple):
    """marketlake's lake, and the capture segments of the days it has not sealed."""

    lake: Bucket
    live: Bucket


def data_buckets(
    mode: Mode,
    *,
    folder: str | Path | None = None,
    client: Any = None,
    bucket: str | None = None,
    prefix: str | None = None,
    on_one_machine: bool = False,
) -> DataBuckets:
    """The buckets data reads in `mode`: folders in a backtest, marketlake's S3 bucket otherwise.

    `on_one_machine` is set by an environment whose row names `OnOneMachine`, which has
    no AWS, so it reads folders whatever its mode, as a backtest does.
    """
    mode = Mode(mode)
    if mode is Mode.BACKTEST or on_one_machine:
        if folder is None or client is not None or bucket is not None or prefix is not None:
            raise ValueError(
                "a backtest, or an environment on one machine, reads marketlake's lake from a "
                "folder, and only that"
            )
        lake = Path(folder)
        if lake.name in ("", ".."):
            raise ValueError(f"{folder} names no folder, so nothing names the one beside it")
        return DataBuckets(FolderBucket(lake), FolderBucket(lake.with_name(lake.name + _LIVE)))
    if folder is not None or client is None or not bucket or not prefix:
        raise ValueError(
            f"{mode} reads marketlake's bucket in S3, through a client, its name and its prefix"
        )
    return DataBuckets(S3Bucket(client, bucket, prefix), S3Bucket(client, bucket, prefix + _LIVE))


def data_handler(
    *,
    mode: Mode,
    bucket: Bucket,
    live: Bucket,
    mirror: str | Path,
    storage: Storage,
    clock: Clock,
    timer: Timer,
    measured: bool,
    deployment: str,
    run: str,
    release: str,
    table: Table,
    quote_kinds: QuoteKinds | None = None,
    splits: SplitRecord | None = None,
    added: Mapping[str, str] = NOTHING_ADDED,
) -> DataStage:
    """Data's handler for the receive loop, reading `bucket` through a mirror in `mirror`.

    `live` holds the capture segments of the days marketlake has not sealed.

    Data's stage is shared by every strategy in `table`, so each blob it writes
    names every strategy's configuration hash, read from `table` as the receive
    loop checks it. The settings are built from the same strategies, so a change
    to one moves the hash of the file that writes it. Files that build no
    settings halt each decision with the reason stored, and never the worker's
    start. One `LakeSource` serves every decision, because it keeps each
    session's answer for the run. `measured` is true where the clock is the
    machine's, so a history clock wired into a trading run halts.
    `quote_kinds` is the tracked quote-kind table unless a test hands it a
    made-up row, since the tracked one holds none yet. `splits` is the tracked
    record of splits unless a test hands it one that covers its made-up dates.
    `added` maps the path of each reference file a strategy bundle adds rows to
    onto its text, and a fault in one halts each decision as a bad tracked file does.
    On shadow alone, `ShadowMoveDrill` wraps the source, reading the run's move
    drill blob from `storage`.
    """
    source: LakeSource | ShadowMoveDrill | Halt
    reference: Reference | None = None
    try:
        settings = data_settings(table.strategies)
        if added:
            reference = load_reference(added, load_sessions())
    except Halt as halt:
        source = halt
    else:
        source = LakeSource(
            Mirror(bucket, mirror),
            settings,
            live=live,
            clock=clock,
            timer=timer,
            measured=measured,
            quote_kinds=quote_kinds,
            master=None if reference is None else reference.master,
            kinds=None if reference is None else reference.kinds,
            splits=splits if reference is None else reference.splits,
        )
        if Mode(mode) is Mode.SHADOW:
            source = ShadowMoveDrill(source, storage, drill_move_key(deployment, run))
    return DataStage(
        source,
        storage,
        clock,
        deployment=deployment,
        run=run,
        release=release,
        config_hashes=table.hashes_for(STAGE),
    )


class ShadowMoveDrill:
    """Shadow's read of each decision, with the move flag the run's move drill blob plants then.

    The blob is read at each decision, so one the owner writes while the
    worker runs reaches the next decision. An absent blob plants nothing, and
    so does one that names another decision. At the decision it names, the
    midpoint of its instrument's quote is judged by the move rule, through
    `quote_flags`, at the blob's multiple against the same bars, and a flag it
    finds joins that decision's snapshot with a note naming the blob and the
    drill. Every price, bar, quote and other flag stays as read, and where the
    written multiple already flagged that midpoint, the snapshot keeps its one
    flag. The snapshot's header names the blob at the decision it names.

    A blob that `read_move_drill` refuses halts the decision with a reason
    naming the key and why. The reason joins the reading's `input_halts`, so
    data stores the snapshot it read, unplanted, and then halts, and a
    redelivery that finds the first capture stored halts on it too. A store that does
    not answer the read halts as `Storage.find_blob` does, before the lake is
    read, so the decision stores nothing and its halt names no capture of it.
    """

    def __init__(
        self,
        source: LakeSource,
        storage: Storage,
        key: str,
        *,
        sessions: SessionTable | None = None,
    ) -> None:
        self._source = source
        self._storage = storage
        self._key = key
        self._sessions = sessions or load_sessions()

    @property
    def instruments(self) -> tuple[InstrumentId, ...]:
        return self._source.instruments

    @property
    def measured(self) -> bool:
        return self._source.measured

    def read(self, decision_at: datetime, report: Callable[[], None] = lambda: None) -> Reading:
        # The blob is read first, so a store that does not answer it costs no read of the lake.
        data = self._storage.find_blob(self._key)
        reading = self._source.read(decision_at, report)
        if data is None:
            return reading
        ref = BlobRef(self._key, sha256_of(data))
        try:
            drill = read_move_drill(data, self._source.instruments)
        except ValueError as error:
            reason = (
                f"{self._key} holds no move drill shadow's data can take, since {error}. A blob "
                "under runs/ cannot be rewritten, so each later decision of this run halts on it, "
                "and the next run reads a blob of its own"
            )
            return dataclasses.replace(
                reading,
                inputs=(*reading.inputs, ref),
                input_halts=(*reading.input_halts, reason),
            )
        if drill.decision_at != decision_at:
            return reading
        snapshot = _planted(reading.snapshot, drill, self._key, self._sessions)
        return dataclasses.replace(reading, snapshot=snapshot, inputs=(*reading.inputs, ref))


def _planted(snapshot: Snapshot, drill: MoveDrill, key: str, sessions: SessionTable) -> Snapshot:
    """`snapshot` with the move flag `drill` plants, or as it was where the rule finds none.

    A snapshot holds a quote only where its decision read its session's quotes,
    so the session is the one the decision is inside, as data reads it.
    """
    quote = snapshot.quotes.get(drill.instrument)
    if quote is None:
        return snapshot
    session = sessions.opened_by(snapshot.decision_at).day
    held = snapshot.flags.get(drill.instrument, ())
    if any(f.rule == MOVE and f.field == "midpoint" and f.session == session for f in held):
        return snapshot
    bars = snapshot.bars.get(drill.instrument, {}).get(DAILY, ())
    found = [f for f in quote_flags(quote, session, bars, drill.multiple) if f.rule == MOVE]
    if not found:
        return snapshot
    (flag,) = found
    # The rule's own text calls the multiple it judged at the written one, which here it is not.
    said = flag.note.replace(
        f"past the written {drill.multiple}", f"past the drill's {drill.multiple}", 1
    )
    note = (
        f"a drill planted this flag through {key}, judging the midpoint at the multiple "
        f"{drill.multiple} the blob names rather than the written one. {said}"
    )
    flags = dict(snapshot.flags)
    flags[drill.instrument] = (*held, dataclasses.replace(flag, note=note))
    return dataclasses.replace(snapshot, flags=flags)
