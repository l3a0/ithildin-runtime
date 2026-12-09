"""Data's stage: wait for the decision time, read the snapshot, store it, then judge it.

`data` is a capturing stage that reads no other stage's result, so the receive
loop hands it every decision the moment the plan exists, side by side. No event
starts it, so every instance of the data worker waits for each decision, and
all of them wake at its time together. A capture holds its own read time, so
two instances that both read would store two captures that differ, and the
second would page. So one instance reads and the others stand by, as step 2
says. Its handler does six things, in order.

1. **It waits for the decision time** through `Clock.wait_until`, handing the
   loop's `report` along, so a wall clock keeps the heartbeat beating while
   it waits and a history clock returns at once. Data holds no branch on the
   mode. A stop ends a wall clock's wait at once with `Stopped`, which this
   handler lets through. The loop then stores nothing for the decision, and
   nothing is written before the wait, so a later check that finds no result
   stored starts the decision again safely.
2. **It claims the decision**, through `Storage.claim` at `data/claim.json`
   with a token drawn for the call, so one call alone holds it. The call
   that holds it goes on to step 3. A call that finds another's claim stands
   by: it waits on the clock until `HANDOFF` past the decision time, and then
   returns data's result for the decision where one is stored, reading and
   storing nothing, because the loop keeps what is stored. Where none is
   stored by then, the claim's holder died or is slow, so the call claims
   again at `claim.attempt-2.json`, and so on, so that of several standbys
   one alone reads. The one that holds the later claim waits until the
   decision time again, which sets a history clock's read time back, and
   goes on to step 3 as a redelivery does. The others stand by for another
   `HANDOFF`. A stop ends the wait with `Stopped`, as in step 1, since the
   call has stored nothing of its own. Where S3 does not answer the claim,
   the call goes on to step 3 all the same, because a snapshot not taken at
   the decision cannot be taken later. Where S3 does not answer a standby's
   read of the result, the standby waits until the decision time again, as a
   later claim's holder does, and goes on to step 3. The price is twofold. A
   decision whose holder dies after its claim gets its result `HANDOFF` late,
   and a restarted process that finds its own earlier claim waits the same,
   since the token tells no process apart. An outage costs at most one more
   capture for each data instance, each of which pages.
3. **It reads the snapshot** through `LakeSource`. A read that cannot give a
   snapshot raises `Halt`, which the loop stores as data's result. The read
   comes before the store, so it halts this way even when a redelivery finds
   a first capture already stored. Settings that could not be built from the
   strategies' files halt here too, at each decision, so the reason is stored
   as the decision's result rather than lost with a worker that fails to start.
   A worker may wrap the read, as shadow's does with its move drill blob. The
   reading then names each blob besides the lake that shaped it, which the
   snapshot's header names in its inputs, and why any of them halts the
   decision, which holds whichever capture counts, because a redelivery reads
   the same blobs. Step 6 says which of them the result names.
4. **It stores the snapshot** through `core.Storage`'s rule for a capturing
   stage. The first capture wins, and a later read that differs, even only in
   its read time, is stored under its own attempt number, which alarms. The
   alarm's reason names what differs: the header's format, release,
   strategies' configuration hashes or blobs read besides the lake, and any
   bar, status, flag, ledger, quote, segment, partition, row, fault,
   provisional mark or read of the record of splits, and whether the clock
   was past a bound, or says that a capture holds other than one
   snapshot, that the first capture is no snapshot the codec reads, or that only
   the read time or the clock's reading differs, as on a redelivery after a crash,
   or a standby's read after the claim's holder took past the handoff.
   Where only the segments and their rows differ, the later capture names one
   the first lacks, and every segment both name kept its version and SHA-256,
   it says so, and that a later listing adds them where it names all the first does.
   It names no cause beyond that, because the same difference can come from a
   restatement by marketlake, a nightly upload or a redeploy.
5. **It judges the snapshot that counts.** That is the read just made, unless
   an earlier capture of the decision is stored, in which case it is that
   first capture, because every later stage reads it. A first capture that
   cannot be read to judge it halts, and so does one that holds other than
   one snapshot or was written under another release or other strategy
   configuration hashes.
   That read is the alarm's single try, so one failed read of the first
   capture halts its decision. A clock past a bound, a missing or stale
   instrument, a bar of unstated kind, a bar whose prices contradict each
   other, two consecutive bars of one instrument that are of two series, but
   for the one change `data.source` passes, a fault in the read of the
   quotes, or a quote that is absent or cannot be read, and on a redelivery
   each case `data.source.judge` lists, ends the decision with a halt as
   data's result that names the stored snapshot, as hard limit 3 asks. A
   close or a midpoint past the written multiple, or a
   close below its bar's low, halts nothing. Its flag stays in the stored snapshot beside the
   price, monitoring pages the owner once per flag, and the decision
   trades on the price as it arrived.
6. **It returns the result**, which the loop stores last. The result lists
   the snapshot that counts first, and the attempt that differed after it.
   Its header names the blobs that shaped the snapshot that counts, and the
   later read's blobs wherever any of them halts the decision.
"""

from __future__ import annotations

import dataclasses
import secrets
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Protocol

from ithildinruntime.core import (
    DATA_STAGE,
    SNAPSHOT_OUTPUT,
    BlobHeader,
    BlobRef,
    Clock,
    DecisionResult,
    Halt,
    InstrumentId,
    Outage,
    OutputFile,
    Progress,
    Snapshot,
    StageKind,
    Storage,
    attempt_key,
    capture_claim_key,
    clock_faults,
    decode_output,
    encode,
    encode_output,
    output_key,
    result_key,
    sha256_of,
)

from .source import Reading, judge

__all__ = ["COMPARED", "HANDOFF", "SNAPSHOT", "STAGE", "DataStage", "Source", "differences"]

STAGE = DATA_STAGE
SNAPSHOT = SNAPSHOT_OUTPUT
# The format of data's snapshot file and result header.
_FORMAT = 5
_READ_TIME = datetime(2000, 1, 1, tzinfo=UTC)
# How long past the decision time a call that finds another's claim stands by before it reads.
# Shadow's captures took 12 to 13 seconds from the decision time to the stored result on
# each of 2026-12-03, 12-04, 12-07 and 12-08, read from S3's time on data/result.json, so this
# is about 4.6 times the slowest. 2026-12-02's result was stored 67 minutes after its
# decision, so its time measures something other than a capture's.
HANDOFF = timedelta(seconds=60)
_CLAIM_FORMAT = 1
# The fields of a snapshot `differences` compares by value, besides its bars, which it
# compares without their read time. The rest are the decision time, which a key names, the
# quotes' read time and the clock, which `differences` reads as a redelivery's.
COMPARED = (
    "status",
    "flags",
    "ledgers",
    "quotes",
    "segments",
    "partitions",
    "rows",
    "faults",
    "provisional",
    "splits",
)


@dataclasses.dataclass(frozen=True)
class _Claim:
    """A call's claim on a decision's capture. `token` is drawn for each call."""

    format: int
    token: str


class _Item(Protocol):
    """The receive loop's item, of which data reads only the decision time."""

    decision_at: datetime


class Source(Protocol):
    """The read the stage calls: `LakeSource`, or a caller's wrapper of it."""

    @property
    def instruments(self) -> tuple[InstrumentId, ...]: ...

    @property
    def measured(self) -> bool: ...

    def read(self, decision_at: datetime, report: Progress) -> Reading: ...


class DataStage:
    """The handler the receive loop calls for data's stage, for any number of decisions at once.

    `source` is the read, or the `Halt` that refused its settings, which every
    decision then raises. Its reading's `inputs` are the blobs besides the lake
    that shaped it, which the snapshot's header names, and the result's where
    that snapshot counts, as step 6 of the module's docstring says.
    """

    def __init__(
        self,
        source: Source | Halt,
        storage: Storage,
        clock: Clock,
        *,
        deployment: str,
        run: str,
        release: str,
        config_hashes: Mapping[str, str],
    ) -> None:
        if not release:
            raise ValueError("data's stage names its release, which a redelivery checks")
        self._source = source
        self._storage = storage
        self._clock = clock
        self._deployment = deployment
        self._run = run
        self._release = release
        self._config_hashes = dict(config_hashes)

    def __call__(self, item: _Item, report: Progress) -> DecisionResult:
        at = item.decision_at
        self._clock.wait_until(at, report)
        source = self._source
        if isinstance(source, Halt):
            # Decisions run side by side, and a raised exception gains its own traceback.
            raise Halt(source.reason)
        if (stored_result := self._stand_by(at, report)) is not None:
            return stored_result
        reading = source.read(at, report)
        report()
        header = BlobHeader(
            format=_FORMAT,
            deployment=self._deployment,
            run=self._run,
            stage=STAGE,
            kind=str(StageKind.CAPTURING),
            decision_at=at,
            inputs={ref.key: ref.sha256 for ref in reading.inputs},
            release=self._release,
            config_hashes=self._config_hashes,
        )
        data = encode_output(Snapshot, OutputFile(header, (reading.snapshot,), False))
        first: list[bytes] = []

        def explain(held: bytes) -> str:
            first.append(held)
            return differences(held, data, measured=source.measured)

        stored = self._storage.put(
            StageKind.CAPTURING,
            output_key(self._deployment, self._run, at, STAGE, SNAPSHOT),
            data,
            attempt=lambda n: attempt_key(self._deployment, self._run, at, STAGE, SNAPSHOT, n),
            explain=explain,
        )
        report()
        outputs = (stored.counts,) if stored.ref == stored.counts else (stored.counts, stored.ref)
        if stored.ref == stored.counts:
            reasons = reading.halts
        else:
            reasons = _counted(
                stored.counts,
                first,
                source.instruments,
                self._release,
                self._config_hashes,
                source.measured,
            )
        reasons = (*reasons, *reading.input_halts)
        halt = None
        if reasons:
            halt = self._storage.halt_record(Halt("; ".join(reasons)), cause=stored.counts)
        if stored.ref != stored.counts:
            inputs = _counted_inputs(stored.counts, first, reading)
            header = dataclasses.replace(header, inputs=inputs)
        return DecisionResult(header=header, outputs=outputs, halt=halt)

    def _stand_by(self, at: datetime, report: Progress) -> DecisionResult | None:
        """Claim the decision, or stand by while another call reads, as step 2 says.

        It returns the stored result a standby finds, and `None` where this
        call is to read, having waited until the decision time again. Each
        handoff that finds no result opens the next claim, so of two standbys
        whose holder died, one reads and the other stands by again.

        S3 not answering the claim or the standby's read of the result means
        this call reads all the same. A snapshot not taken at the decision
        cannot be taken later, and `Storage.put` holds a capture S3 does not
        store, so the outage costs at most one more capture for each data
        instance, each of which pages.
        """
        attempt = 1
        while True:
            key = capture_claim_key(self._deployment, self._run, at, STAGE, attempt)
            claim = _Claim(_CLAIM_FORMAT, secrets.token_hex(16))
            try:
                claimed = self._storage.claim(key, encode(claim))
            except Outage:
                claimed = True
            report()
            if claimed:
                if attempt > 1:
                    self._clock.wait_until(at, report)
                return None
            self._clock.wait_until(at + HANDOFF * attempt, report)
            try:
                found = self._storage.read_result(
                    result_key(self._deployment, self._run, at, STAGE), at
                )
            except Outage:
                self._clock.wait_until(at, report)
                return None
            report()
            if found is not None:
                return found
            attempt += 1


def _counted_inputs(counts: BlobRef, first: Sequence[bytes], reading: Reading) -> dict[str, str]:
    """The inputs a result names where an earlier capture counts.

    Every later stage reads the capture that counts, so the result names the
    blobs that shaped it, read from its own header once its SHA-256 matches
    the stored one, and not those of a later read it never saw. A blob that
    halts the decision shaped the result through that halt, so the result
    names the later read's blobs too wherever any of them halts it.
    """
    inputs: dict[str, str] = {}
    try:
        if first and sha256_of(first[0]) == counts.sha256:
            inputs.update(decode_output(first[0], Snapshot).header.inputs)
    except Exception:
        # A capture that cannot be read halts in `_counted`, which says why.
        inputs = {}
    if reading.input_halts:
        inputs.update({ref.key: ref.sha256 for ref in reading.inputs})
    return inputs


def _counted(
    counts: BlobRef,
    first: Sequence[bytes],
    instruments: Sequence[InstrumentId],
    release: str,
    config_hashes: Mapping[str, str],
    measured: bool,
) -> tuple[str, ...]:
    """The halts of the capture that counts, which every later stage reads.

    A later read that differs judges nothing, because the decision trades from
    the first capture. A first capture that cannot be read, does not match its
    stored SHA-256, cannot be decoded or holds other than one snapshot halts,
    since it cannot be judged. So does one written under another release or
    other strategy configuration hashes: only this release's code, under the
    settings those hashes name, reads its fields and status as it wrote them,
    so `judge` repeats this release's read and no other's. Data's own settings
    come from the files those hashes name, so a change to one moves a hash.
    """
    if not first:
        return (f"{counts.key} counts and could not be read to judge it",)
    if sha256_of(first[0]) != counts.sha256:
        return (
            f"{counts.key} counts and was read back with SHA-256 {sha256_of(first[0])}, "
            f"not the stored {counts.sha256}",
        )
    try:
        stored = decode_output(first[0], Snapshot)
    except Exception as error:
        return (f"{counts.key} counts and is no snapshot the codec reads: {error}",)
    if stored.header.release != release:
        return (
            f"{counts.key} counts and was written by release {stored.header.release!r}, "
            f"not this release {release!r}, so it cannot be judged",
        )
    if dict(stored.header.config_hashes) != dict(config_hashes):
        return (
            f"{counts.key} counts and was written under configuration hashes "
            f"{dict(stored.header.config_hashes)}, not this stage's {dict(config_hashes)}, "
            "so it cannot be judged",
        )
    if len(stored.entries) != 1:
        return (f"{counts.key} counts and holds {len(stored.entries)} snapshots, not one",)
    snapshot = stored.entries[0]
    reasons = judge(snapshot, instruments, measured=measured)
    return tuple(f"{counts.key}, which counts: {r}" for r in reasons)


def differences(first: bytes, later: bytes, *, measured: bool) -> str:
    """What differs between two captures of one decision's snapshot, for the alarm."""
    try:
        one = decode_output(first, Snapshot)
        two = decode_output(later, Snapshot)
    except Exception as error:
        return f"the first capture is no snapshot the codec reads: {type(error).__name__}: {error}"
    if len(one.entries) != 1 or len(two.entries) != 1:
        return (
            f"The captures hold {len(one.entries)} and {len(two.entries)} snapshots, "
            "where each should hold one"
        )
    a, b = one.entries[0], two.entries[0]
    header = []
    if one.header.format != two.header.format:
        header.append("the format")
    if one.header.release != two.header.release:
        header.append("the release")
    if dict(one.header.config_hashes) != dict(two.header.config_hashes):
        header.append("the strategies' configuration hashes")
    if dict(one.header.inputs) != dict(two.header.inputs):
        header.append("the blobs besides the lake it read")
    snapshot = []
    if _without_read_time(a.bars) != _without_read_time(b.bars):
        snapshot.append("bars")
    for name in COMPARED:
        if getattr(a, name) != getattr(b, name):
            snapshot.append(name)
    past = [bool(clock_faults(s.clock, measured=measured)) for s in (a, b)]
    if past[0] != past[1]:
        snapshot.append("whether the clock was past a bound")
    named = ", ".join(header + snapshot)
    if not named:
        return (
            "Only the read time or the clock's reading differs, as on a redelivery after a crash, "
            "or a standby's read after the claim's holder took past the handoff"
        )
    if not header and set(snapshot) <= {"segments", "rows"}:
        return f"These differ: {named}{_listings(a, b)}"
    return f"These differ: {named}"


def _listings(a: Snapshot, b: Snapshot) -> str:
    """What two captures' segments say of two listings of one prefix, where nothing else differs.

    It names a cause only where the later capture holds all the first does. A
    longer listing moves the newest five on, and so drops the oldest, which
    reads here as a segment that left the bucket does.
    """
    one = {segment.key: segment for segment in a.segments}
    two = {segment.key: segment for segment in b.segments}
    added, gone = two.keys() - one.keys(), one.keys() - two.keys()
    if not added or any(one[key] != two[key] for key in one.keys() & two.keys()):
        return ""
    kept = "very segment both captures name kept its version and SHA-256"
    return f". E{kept}" if gone else f". A later listing adds them, and e{kept}"


def _without_read_time(bars: object) -> object:
    return {
        instrument: {
            interval: tuple(dataclasses.replace(bar, first_seen=_READ_TIME) for bar in series)
            for interval, series in by_interval.items()
        }
        for instrument, by_interval in bars.items()  # type: ignore[attr-defined]
    }
