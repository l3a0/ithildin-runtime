"""The steps every model's stage takes around its model: read, write and return.

Alpha, cost, risk and portfolio construction each read other stages' results
and the files they list, write files under one header, and return a result.
No worker module imports another, so the steps live here, once.

A handler builds one `StageDecision` per decision, does its whole work inside
one `try`, and turns any `Halt` it meets into its result through `halted`. The
header of that result names each blob the stage had read and storage had
accepted, so a stored halt says what it was judged from. docs/design.md's
`### Rule 7: a halt is passed on` says what a stage does with a halt it reads.

It serves a deterministic stage, and a capturing one that stores a capture before
it judges it and, in a later attempt, goes on from what it stored in the first,
or stores a new one at each attempt where a read must be new each time. It also
reads what a stage stored for an earlier decision of the run, as recover reads
the session's valuation. A stage that needs another form extends this class
rather than writing beside it.
Data's stage still stores its capture beside it, until #185 moves it here.

`stand_by` serves a capturing stage that waits on the clock long after its
inputs land, so every instance of its worker is waiting when the time comes.
Data's stage and execution's read after the close call it, so one call reads
and the others return what it stored, as docs/design.md's
`### How a component learns of a change` says.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from .codec import CodecError, encode
from .halt import Halt, Outage
from .keys import attempt_key, capture_claim_key, output_key, result_key
from .names import SNAPSHOT_OUTPUT
from .ports import Clock, Progress
from .records import BlobHeader, BlobRef, DecisionResult, Snapshot
from .storage import (
    OutputFile,
    StageKind,
    Storage,
    decode_output,
    encode_output,
    sha256_of,
)

__all__ = ["Own", "StageDecision", "StageRun", "stand_by"]

# How many attempts at one decision a capture made afresh each time may number.
_FRESH = 999
# The format of a capturing stage's claim on a decision, `_Claim`.
_CLAIM_FORMAT = 1


@dataclass(frozen=True)
class _Claim:
    """A call's claim on a decision's capture. `token` is drawn for each call.

    It names no runner, unlike the send stage's claim, so a process restarted
    after a crash finds its own earlier claim and stands by like any other.
    """

    format: int
    token: str


def stand_by(
    storage: Storage,
    clock: Clock,
    *,
    deployment: str,
    run: str,
    stage: str,
    decision_at: datetime,
    start: datetime,
    handoff: timedelta,
    report: Progress,
) -> DecisionResult | None:
    """Claim the decision for this call, or stand by while another call reads.

    The caller has waited until `start`, the time its read begins, and has
    written nothing. This writes a claim at `core.capture_claim_key` with a
    token drawn for the call, through `Storage.claim`. It returns `None` where
    this call holds the claim and is to read. A call that finds another's
    claim waits until `handoff` past `start` and returns the stage's result
    for the decision where one is stored, a halt included, so the caller reads,
    writes and pages nothing. Where none is stored by then, the claim's holder
    died or is slow, so the call claims again at `claim.attempt-2.json`, and
    so on, so that of several standbys one alone reads. The one that holds the
    later claim waits until `start` again, which sets a history clock's read
    time back, and reads as a redelivery does. The others stand by until
    `handoff` times the attempt past `start`.

    A stop ends a standby's wait with `Stopped`, as any wait before a write,
    because the claim it waits on is another call's and it has written
    nothing. S3 not answering the claim or the standby's read of the result means
    this call reads all the same. A capture not taken when it is due may not
    be taken later, and `Storage.put` holds a capture S3 does not store, so
    the outage costs at most one more capture for each instance, each of which
    pages.
    """
    result = result_key(deployment, run, decision_at, stage)
    attempt = 1
    while True:
        key = capture_claim_key(deployment, run, decision_at, stage, attempt)
        claim = _Claim(_CLAIM_FORMAT, secrets.token_hex(16))
        try:
            claimed = storage.claim(key, encode(claim))
        except Outage:
            claimed = True
        report()
        if claimed:
            if attempt > 1:
                clock.wait_until(start, report)
            return None
        clock.wait_until(start + handoff * attempt, report)
        try:
            found = storage.read_result(result, decision_at)
        except Outage:
            clock.wait_until(start, report)
            return None
        report()
        if found is not None:
            return found
        attempt += 1


@dataclass(frozen=True)
class Own[T]:
    """One of the stage's own files as it is stored: its key and SHA-256, its header, its entry.

    `later` is where this attempt's own capture was stored, where it differs from the one
    that counts, and `None` otherwise.
    """

    ref: BlobRef
    header: BlobHeader
    entry: T
    later: BlobRef | None = None


class StageRun:
    """What a stage's every header names, and the storage it reads and writes through.

    `format` is the number of the stage's own files and result, which the
    stage raises when their fields change.
    """

    def __init__(
        self,
        storage: Storage,
        *,
        format: int,
        stage: str,
        kind: StageKind,
        deployment: str,
        run: str,
        release: str,
        config_hashes: Mapping[str, str],
    ) -> None:
        self.storage = storage
        self.format = format
        self.stage = stage
        self.kind = StageKind(kind)
        self.deployment = deployment
        self.run = run
        self.release = release
        self.config_hashes = dict(config_hashes)

    def decision(self, at: datetime, report: Callable[[], None]) -> StageDecision:
        """One decision, which calls `report`, the loop's, after each read and each write."""
        return StageDecision(self, at, report)


class StageDecision:
    """One decision of one stage: the blobs it has read, what it writes and its result.

    A stage reads everything before it writes, because a file's header names
    the blobs read by the time it is written. A read of another blob after the
    first write raises `RuntimeError`, which the loop alarms on and stores as a
    halt. A capture is a read of something outside, so it does not end the
    reads, and neither does a read of the stage's own stored file, which no
    header names.
    """

    def __init__(self, run: StageRun, at: datetime, report: Callable[[], None]) -> None:
        self._run = run
        self._at = at
        self._report = report
        self._read: dict[str, BlobRef] = {}
        # Each result read, by its stage and its decision's time.
        self._results: dict[tuple[str, datetime], tuple[DecisionResult, BlobRef]] = {}
        # Each halt `result` raised for an upstream halt, with the result that holds it.
        self._passed_on: list[tuple[Halt, BlobRef]] = []
        # Each capture this decision stored, the one that counts first.
        self._captures: tuple[BlobRef, ...] = ()
        self._wrote = False

    def result(
        self,
        upstream: str,
        config_hashes: Mapping[str, str] | None = None,
        *,
        at: datetime | None = None,
    ) -> DecisionResult:
        """The result stage `upstream` stored for this decision, or for the run's decision `at`.

        It raises `Halt` where none is stored, where storage refuses the read,
        and where the result holds a halt, which `halted` then passes on where
        the result is this decision's. Given `config_hashes`, the ones the
        stage table gives `upstream`, it also halts on a result that names any
        other. Storage compares a file only with the result that lists it, so a
        backtest rerun into one folder would otherwise read a file that an older
        configuration wrote.
        """
        when = self._at if at is None else at
        result, ref = self._result(upstream, when)
        if result.halt is not None:
            halt = Halt(f"{ref.key} holds a halt: {result.halt.reason}")
            if when == self._at:
                self._passed_on.append((halt, ref))
            raise halt
        if config_hashes is not None:
            carried = result.header.config_hashes
            names = sorted({*carried, *config_hashes})
            if odd := [n for n in names if carried.get(n) != config_hashes.get(n)]:
                raise Halt(
                    f"{ref.key} does not carry the configuration of {', '.join(odd)} that stage "
                    f"{self._run.stage} runs"
                )
        return result

    def earlier(self, upstream: str, at: datetime) -> DecisionResult:
        """The result stage `upstream` stored for the run's earlier decision `at`, halted or not.

        It raises `Halt` where none is stored and where storage refuses the
        read, and names the result in every later header.
        """
        if at >= self._at:
            raise ValueError(f"{at.isoformat()} is not before the decision's own time")
        return self._result(upstream, at)[0]

    def _result(self, upstream: str, when: datetime) -> tuple[DecisionResult, BlobRef]:
        """A result as first read in this decision, and the key and SHA-256 it was read under.

        No stage reads a later decision's files, which a replay of this one
        would not copy.
        """
        if when > self._at:
            raise ValueError(f"{when.isoformat()} is after the decision's own time")
        if (upstream, when) not in self._results:
            key = result_key(self._run.deployment, self._run.run, when, upstream)
            found = self._run.storage.read_result(key, when)
            if found is None:
                raise Halt(f"{key} is not stored, and stage {self._run.stage} reads it")
            # The codec reads only canonical bytes, so this is the stored blob's SHA-256.
            ref = BlobRef(key, sha256_of(encode(found)))
            self._note(ref)
            self._results[(upstream, when)] = (found, ref)
        return self._results[(upstream, when)]

    def entry[T](self, upstream: str, name: str, kind: type[T], *, at: datetime | None = None) -> T:
        """The one `kind` in the file `name` that stage `upstream` stored for this decision.

        Given `at`, it is the file of the run's decision at that time. It raises
        `Halt` where `entries` does, and where the file holds other than one
        entry.
        """
        counts, found = self._opened(upstream, name, kind, self._at if at is None else at)
        if len(found) != 1:
            raise Halt(f"{counts} holds {len(found)} entries, not one")
        return found[0]

    def entries[T](self, upstream: str, name: str, kind: type[T]) -> tuple[T, ...]:
        """Every `kind` in the file `name` that stage `upstream` stored for this decision.

        It raises `Halt` where `upstream`'s result lists that file other than
        once, where storage refuses the read, and where the file holds no entry,
        as one that carries the "trade nothing" mark does.
        """
        counts, found = self._opened(upstream, name, kind, self._at)
        if not found:
            raise Halt(f"{counts} holds no entries")
        return found

    def _opened[T](
        self, upstream: str, name: str, kind: type[T], when: datetime
    ) -> tuple[str, tuple[T, ...]]:
        """The key that counts of a file of the decision at `when`, and its entries."""
        result = self.result(upstream, at=when)
        run = self._run
        key = result_key(run.deployment, run.run, when, upstream)
        # A capturing stage lists the capture that counts under its own key, and
        # any later capture that differed under an attempt key.
        counts = output_key(run.deployment, run.run, when, upstream, name)
        listed = [ref for ref in result.outputs if ref.key == counts]
        if len(listed) != 1:
            raise Halt(f"{key} lists {counts} {len(listed)} times, not once")
        file = run.storage.read_output(key, result, listed[0], when, kind)
        self._note(listed[0])
        return counts, file.entries

    def snapshot(self, data_stage: str, *, at: datetime | None = None) -> Snapshot:
        """The snapshot `data_stage` stored, which halts where it is of another decision.

        Given `at`, it is the snapshot of the run's decision at that time.
        """
        when = self._at if at is None else at
        snapshot = self.entry(data_stage, SNAPSHOT_OUTPUT, Snapshot, at=when)
        # Storage checks the decision the file's header names. A reader goes by the
        # snapshot's own, which decides what is stale.
        if snapshot.decision_at != when:
            key = output_key(self._run.deployment, self._run.run, when, data_stage, SNAPSHOT_OUTPUT)
            raise Halt(
                f"{key} holds a snapshot of {snapshot.decision_at.isoformat()}, not of "
                f"{when.isoformat()}"
            )
        return snapshot

    def blob(self, key: str) -> bytes:
        """A blob with a reader of its own, such as the hard caps, named in every later header."""
        ref, data = self.unnamed(key)
        self._note(ref)
        return data

    def unnamed(self, key: str) -> tuple[BlobRef, bytes]:
        """A blob read before a capture whose header must not name it, with its ref.

        The caller gives the ref to `names` once the capture is stored, so a
        resumed attempt that does not read the blob stores the same capture.
        """
        data = self._run.storage.read_blob(key)
        return BlobRef(key, sha256_of(data)), data

    def names(self, ref: BlobRef) -> None:
        """Name in every later header a blob read in an earlier attempt, or through `unnamed`."""
        self._note(ref)

    def lists(self, refs: Sequence[BlobRef]) -> None:
        """List captures stored for this decision in the result, in `refs`' order, and name them.

        It is for captures the journal names, whichever attempt or instance
        stored them, such as the lookups of a sync, which `fresh` stores
        without naming, and for those this attempt stored that the journal
        does not name, as after an outage. Each goes after every other capture, in the order
        given, and is named in every header from here on. So the result and
        the headers are the same whichever attempt asked the broker.
        """
        listed = tuple(dict.fromkeys(refs))
        self._captures = (*(r for r in self._captures if r not in listed), *listed)
        for ref in listed:
            self._note(ref)

    def capture[T](
        self, name: str, kind: type[T], entry: T, explain: Callable[[T, T], str]
    ) -> Own[T]:
        """Store one capture before anything in it is judged, and give the one that counts.

        The first capture of a decision counts. A later one that differs is
        stored at its attempt number, with an alarm that ends with what
        `explain` says of the first and it. A first capture this stage cannot
        read back, or that another release or configuration wrote, halts. The
        capture that counts is named in every header from here on, and the
        result lists it first, a halt's too.
        """
        run = self._run
        key = self._key(name)
        try:
            data = encode_output(kind, OutputFile(self._header(), (entry,), False))
        except CodecError:
            # Its text quotes a field, and the field came from outside.
            raise Halt(f"{key} was not stored: what was read is no {kind.__name__}") from None

        def described(held: bytes) -> str:
            return self._differ(key, held, kind, entry, explain)

        stored = run.storage.put(
            run.kind,
            key,
            data,
            attempt=lambda n: attempt_key(run.deployment, run.run, self._at, run.stage, name, n),
            explain=described,
        )
        made = (stored.counts,) if stored.ref == stored.counts else (stored.counts, stored.ref)
        # A decision may capture more than one thing, and each stays listed.
        self._captures = (*self._captures, *(r for r in made if r not in self._captures))
        self._note(stored.counts)
        if stored.ref == stored.counts:
            return Own(stored.counts, self._header(), entry)
        return replace(self._read_back(stored.counts, kind), later=stored.ref)

    def fresh[T](
        self,
        key_of: Callable[[int], str],
        kind: type[T],
        entry: T,
        *,
        named: bool = True,
        start: int = 1,
    ) -> Own[T]:
        """Store a capture made afresh on every attempt, at the first number its key leaves free.

        It is for a read that must be new each time, such as the send stage's
        read of the broker right before it plans, where the first capture
        counting would plan on what an earlier attempt saw. A number whose key
        holds these bytes already is this attempt's own, as after a try whose
        answer was lost. A capture that is not stored is held and named by
        every later halt, as `put` holds one. The result lists the capture.
        Where `named` holds, it is also named in every header from here on.
        Where it does not, the caller names it through `lists`, so the capture's
        own bytes do not hang on which captures came before it in this attempt.
        In the send stage a second attempt waits or halts at its claim, so of a capture
        made once each attempt, such as the broker's read, only a takeover
        that resumes the plan (#211) reaches a number above 1. The takeover of a
        dead runner's stage (#571) reads no broker's account, only its lookups.
        A capture made many times in one attempt, such as each lookup the send
        stage makes of an order it just sent, reaches higher numbers, so `start`
        names the first number to read, and the numbers below it are not read.
        """
        run = self._run
        data = encode_output(kind, OutputFile(self._header(), (entry,), False))
        for n in range(start, _FRESH + 1):
            key = key_of(n)
            held = run.storage.find_blob(key)
            self._report()
            if held is not None and held != data:
                continue
            ref = run.storage.put(run.kind, key, data).ref
            self._captures = (*self._captures, ref)
            if named:
                self._note(ref)
            return Own(ref, self._header(), entry)
        raise Halt(f"{key_of(1)} and the {_FRESH - 1} keys after it are each taken")

    def own[T](self, name: str, kind: type[T]) -> Own[T] | None:
        """A file this stage stored in an earlier attempt at this decision, or `None`.

        It halts on one this stage cannot read, on one of another release,
        format or configuration, and on one that holds other than one entry.
        """
        key = self._key(name)
        data = self._run.storage.find_blob(key)
        self._report()
        return None if data is None else self._checked(key, data, kind)

    def keep[T](self, name: str, kind: type[T], entry: T) -> Own[T]:
        """Store a file of the stage's, or give the one an earlier attempt stored under its name.

        So a second attempt, on this instance or another, goes on from the
        first one's file rather than its own.
        """
        key = self._key(name)
        data = encode_output(kind, OutputFile(self._header(), (entry,), False))
        self._wrote = True
        ref = self._run.storage.keep(key, data)
        self._report()
        if ref.sha256 == sha256_of(data):
            return Own(ref, self._header(), entry)
        return self._read_back(ref, kind)

    def put[T](self, name: str, kind: type[T], entries: tuple[T, ...]) -> BlobRef:
        """Store an output file of the stage's, whose header names each blob read so far."""
        run = self._run
        key = self._key(name)
        data = encode_output(kind, OutputFile(self._header(), entries, False))
        self._wrote = True
        ref = run.storage.put(run.kind, key, data).ref
        self._report()
        return ref

    def done(self, *outputs: BlobRef) -> DecisionResult:
        """The result that lists each capture and then `outputs`, which the loop stores last."""
        listed = (*self._captures, *outputs)
        return DecisionResult(header=self._header(), outputs=listed, halt=None)

    def halted(self, halt: Halt) -> DecisionResult:
        """The result that holds `halt`, and lists each capture the decision stored.

        Its `cause` is the result that holds the upstream halt `result` raised
        as `halt`, and empty for any other halt, which is what monitoring alarms
        on.
        """
        cause = next((ref for passed, ref in self._passed_on if passed is halt), None)
        record = self._run.storage.halt_record(halt, cause=cause)
        return DecisionResult(header=self._header(), outputs=self._captures, halt=record)

    def joined(self, halt: Halt, reason: str) -> Halt:
        """A halt with `reason` in place of `halt`'s, which `halted` links to `halt`'s cause.

        The send stage joins what it read of the day's loss to an upstream halt,
        and the joined halt is still that upstream halt's, so monitoring, which
        alarms only on a halt with no cause, does not page on it twice.
        """
        made = Halt(reason)
        self._passed_on += [(made, ref) for passed, ref in self._passed_on if passed is halt]
        return made

    def _key(self, name: str) -> str:
        run = self._run
        return output_key(run.deployment, run.run, self._at, run.stage, name)

    def _read_back[T](self, ref: BlobRef, kind: type[T]) -> Own[T]:
        """The file that stands at a key this attempt's own bytes did not take."""
        data = self._run.storage.read_blob(ref.key)
        self._report()
        if (found := sha256_of(data)) != ref.sha256:
            raise Halt(f"{ref.key} was read back with SHA-256 {found}, not the stored {ref.sha256}")
        return self._checked(ref.key, data, kind)

    def _checked[T](self, key: str, data: bytes, kind: type[T]) -> Own[T]:
        try:
            file = decode_output(data, kind)
        except CodecError:
            raise Halt(f"{key} is no {kind.__name__} file this release reads") from None
        if odd := self._odd(file.header):
            raise Halt(
                f"{key} was stored under another {', '.join(odd)}, and nothing goes on from it"
            )
        if len(file.entries) != 1:
            raise Halt(f"{key} holds {len(file.entries)} entries, not one")
        return Own(BlobRef(key, sha256_of(data)), file.header, file.entries[0])

    def _odd(self, header: BlobHeader) -> list[str]:
        """Each field but the inputs in which a header is not this stage's for this decision."""
        mine = self._header()
        same = ("format", "deployment", "run", "stage", "kind", "decision_at", "release")
        odd = [
            name.replace("_", " ") for name in same if getattr(header, name) != getattr(mine, name)
        ]
        if dict(header.config_hashes) != dict(mine.config_hashes):
            odd.append("configuration")
        return odd

    def _differ[T](
        self, key: str, held: bytes, kind: type[T], entry: T, explain: Callable[[T, T], str]
    ) -> str:
        """What a later capture's alarm says of the first."""
        try:
            first = self._checked(key, held, kind)
        except Halt as halt:
            return halt.reason
        if first.header.inputs != self._header().inputs:
            return f"What the stage had read differs. {explain(first.entry, entry)}"
        return explain(first.entry, entry)

    def _note(self, ref: BlobRef) -> None:
        """Name a blob the stage has read in every header from here on."""
        if self._wrote and ref.key not in self._read:
            raise RuntimeError(f"stage {self._run.stage} read {ref.key} after it had written")
        self._read[ref.key] = ref
        self._report()

    def _header(self) -> BlobHeader:
        run = self._run
        return BlobHeader(
            format=run.format,
            deployment=run.deployment,
            run=run.run,
            stage=run.stage,
            kind=str(run.kind),
            decision_at=self._at,
            inputs={ref.key: ref.sha256 for ref in self._read.values()},
            release=run.release,
            config_hashes=run.config_hashes,
        )
