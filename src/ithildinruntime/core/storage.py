"""The storage contract: create-only writes, decision results and the reader's checks.

This module is the one place the storage rules are applied, so no worker
branches on its stage's kind. design.md holds the rules:

- `### Rule 1: every write is a blob, created once` and `### Rule 2: two kinds
  of stage, declared in one place`, for what a refused create means;
- `### Rule 1: a write S3 refuses or does not answer`, for the outage and the
  captures a process holds through it;
- `### Rule 6: an absent, stale or empty input halts`, for the reader's checks.

The refusals below are the answers every `BlobStore` adapter gives, so the
folder and S3 answer a refusal the same way.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from functools import cache

from .alarms import EXPLAIN, Clears, Kind
from .broker import error_name
from .codec import CodecError, decode, encode
from .halt import Halt, Outage
from .ports import Alerts, BlobStore, StoredBlob, Timer
from .records import BlobHeader, BlobRef, DecisionResult, HaltRecord, RestartRecord, _Record

__all__ = [
    "LATER_CAPTURE",
    "STORE_OUTAGE",
    "BlobMissing",
    "ChecksumMismatch",
    "Conflict",
    "KeyExists",
    "OutputFile",
    "Patient",
    "Retry",
    "StageKind",
    "StaleTag",
    "StoreError",
    "StoreUnavailable",
    "Storage",
    "Stored",
    "code_of",
    "decode_output",
    "encode_output",
    "sha256_of",
]


# A store that does not answer pages once per process and repeats while it lasts, whatever
# key each call tried, so its cause names no key.
STORE_OUTAGE = Kind(
    "storage.outage",
    "Alarms on storage and backups",
    "A write S3 refuses for a reason other than an existing key, or a write or read S3 does not "
    "answer by the deadline",
    EXPLAIN,
    Clears.BY_MODE,
)
LATER_CAPTURE = Kind(
    "storage.later-capture",
    "Alarms on storage and backups",
    "A deterministic step that writes different bytes for the same inputs, or any create-only "
    "write S3 refuses whose stored SHA-256 differs",
)

# How many decoded output files one `Storage` keeps, which covers every file of a decision at
# today's count of strategies. More strategies cost only speed.
_DECODED = 32


class StoreError(Exception):
    """A store's answer to a call it did not carry out. `answer` is what the store said."""

    def __init__(self, key: str, answer: str) -> None:
        super().__init__(f"{key}: {answer}")
        self.key = key
        self.answer = answer


# A store's code, such as `403 AccessDenied`, which `code_of` keeps from its answer.
_CODE = re.compile(r"[A-Za-z0-9_]{1,40}( [A-Za-z0-9_]{1,40})?")


def code_of(error: BaseException) -> str:
    """An error as a reason names it: its type, and a store's code where it gave one.

    A store's code is what stands before the first colon of its answer, such as
    `403 AccessDenied`, which tells a denied grant from an outage. The rest of
    the answer is the store's own text and is left out. Execution's halts and
    the loss stop's entries name an error this way, wherever they are written.
    """
    name = error_name(error)
    code = error.answer.partition(":")[0] if isinstance(error, StoreError) else ""
    return f"{name} {code}" if _CODE.fullmatch(code) else name


class KeyExists(StoreError):
    """A create refused because its key already holds a blob."""


class ChecksumMismatch(StoreError):
    """A write refused because its bytes do not hash to the SHA-256 it sent."""


class StaleTag(StoreError):
    """A rewrite refused because the blob did not carry the tag it named when S3 judged it.

    A client that resends a rewrite whose first try landed meets its own new
    tag, so it reads this too. #10's lease rules hold how a lease reads it.
    """


class BlobMissing(StoreError):
    """A read or a rewrite of a key that holds no blob."""


class StoreUnavailable(StoreError):
    """Any other refusal, or no answer at all. Whether the write landed is unknown."""


class Conflict(StoreUnavailable):
    """S3's 409: a conditional write raced another one, and this one did not land."""


class StageKind(StrEnum):
    """A stage's kind, which the one table in `runtime` declares beside its inputs."""

    DETERMINISTIC = "deterministic"
    CAPTURING = "capturing"


def sha256_of(data: bytes) -> str:
    """The lowercase hex SHA-256 every write sends and every listing names."""
    return hashlib.sha256(data).hexdigest()


def _no_entries_with_the_mark(trade_nothing: bool, entries: tuple) -> None:
    if trade_nothing and entries:
        raise ValueError("an output file that trades nothing holds no entries")


@dataclass(frozen=True)
class OutputFile[T]:
    """An output file: its header, its entries and the "trade nothing" mark.

    On the wire it is one object with two members, `header` and `body`, and
    `body` holds `entries` and `trade_nothing`. The mark means hold every
    position and send no order, never a target of zero, so a file that carries
    it holds no entries. Portfolio construction halts on one, because a target
    portfolio has no form for it.
    """

    header: BlobHeader
    entries: tuple[T, ...]
    trade_nothing: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "entries", tuple(self.entries))
        _no_entries_with_the_mark(self.trade_nothing, self.entries)


@cache
def _wire(entry: type) -> tuple[type, type]:
    """The two records an output file of `entry` travels as, built once per kind."""

    def check(body: object) -> None:
        _Record.__post_init__(body)  # type: ignore[arg-type]
        _no_entries_with_the_mark(body.trade_nothing, body.entries)  # type: ignore[attr-defined]

    body = dataclasses.make_dataclass(
        f"{entry.__name__}Body",
        [("entries", tuple[entry, ...]), ("trade_nothing", bool)],
        bases=(_Record,),
        frozen=True,
        namespace={"__post_init__": check},
    )
    file = dataclasses.make_dataclass(
        f"{entry.__name__}File",
        [("header", BlobHeader), ("body", body)],
        bases=(_Record,),
        frozen=True,
    )
    return file, body


def encode_output[T](entry: type[T], output: OutputFile[T]) -> bytes:
    """Write an output file whose entries are each an `entry`, through the one codec."""
    file, body = _wire(entry)
    return encode(file(output.header, body(output.entries, output.trade_nothing)))


def decode_output[T](data: bytes, entry: type[T]) -> OutputFile[T]:
    """Read an output file back, refusing bytes the codec would not have written."""
    file, _ = _wire(entry)
    value = decode(data, file)
    return OutputFile(value.header, value.body.entries, value.body.trade_nothing)


@dataclass(frozen=True)
class Retry:
    """How long a call S3 refuses or does not answer is retried before it halts.

    The pause between tries doubles from `pause` up to `longest_pause`, in
    seconds. The deadline is checked after each try, so a halt can come one
    try's worst case after it, which a client's own timeout bounds.
    """

    deadline: timedelta
    pause: float
    longest_pause: float

    def __post_init__(self) -> None:
        if self.deadline <= timedelta(0) or self.pause <= 0 or self.longest_pause < self.pause:
            raise ValueError("a retry needs a positive deadline and pauses that grow")


@dataclass(frozen=True)
class Stored:
    """Where a write's bytes are stored, and the blob at its first key, which counts.

    For a deterministic write, and for a capture whose key was free or held the
    same bytes, the two are the same. For a capture that differed from the one
    already stored, `ref` is its attempt key and `counts` the first capture,
    which the stage derives every remaining output from. The decision result
    names both.
    """

    ref: BlobRef
    counts: BlobRef


@dataclass(eq=False)
class _Held:
    key: str
    data: bytes
    sha256: str
    attempt: Callable[[int], str] | None
    trying: str
    explain: Callable[[bytes], str] | None = None
    # Any blob already at the key stands for this one, as a fired loss stop's does.
    stands_in: bool = False


class _Deadline(Exception):
    def __init__(self, key: str, answer: str) -> None:
        super().__init__(key)
        self.key = key
        self.answer = answer


class Patient:
    """A store whose reads are tried again, as `Storage.patient` says."""

    def __init__(
        self,
        store: BlobStore,
        storage: Storage,
        folder: str | None,
        tell: Callable[[str], None] | None,
    ) -> None:
        self._store = store
        self._storage = storage
        self._folder = folder
        self._tell = tell
        self._lock = threading.Lock()
        # When this look's first refused read was asked, or `None` while none was refused.
        self._since: float | None = None
        # When the call this look serves began, where `renew` was told.
        self._began: float | None = None
        # Whether the fault under way was told, which lasts until a look is refused nothing.
        self._told = False
        # How many reads the store has refused, over every look.
        self._refusals = 0

    @property
    def refusals(self) -> int:
        """How many reads the store has refused, for a caller to see whether it waited on one."""
        with self._lock:
            return self._refusals

    def monotonic(self) -> float:
        """The clock the deadline is measured on, for a caller to hand `renew` its start."""
        return self._storage._timer.monotonic()

    def renew(self, began: float | None = None) -> None:
        """Start a new look, whose reads have the whole deadline again.

        With `began`, a reading of `monotonic`, the deadline counts from there
        instead of from the first refused read, for a look that serves a call
        with a time limit of its own.
        """
        with self._lock:
            self._told = self._since is not None
            self._since = None
            self._began = began

    def _refused(self, key: str, asked: float, answer: str) -> float:
        """When the look's tries began, for a read of `key` asked at `asked` and refused."""
        with self._lock:
            self._refusals += 1
            if self._since is not None:
                return self._since
            since = self._since = asked if self._began is None else self._began
            told, self._told = self._told, True
        if self._tell is not None and not told:
            self._tell(f"S3 did not answer a read of {key}, so it is tried again: {answer}")
        return since

    def get(self, key: str) -> bytes:
        if self._folder is not None and key.rpartition("/")[0] + "/" != self._folder:
            return self._store.get(key)
        return self._storage._patiently(key, lambda: self._store.get(key), self._refused)

    def head(self, key: str) -> StoredBlob:
        return self._storage._patiently(key, lambda: self._store.head(key), self._refused)

    def list(self, prefix: str, after: str | None) -> Sequence[str]:
        return self._storage._patiently(
            prefix, lambda: self._store.list(prefix, after), self._refused
        )

    def create(self, key: str, data: bytes, sha256: str) -> str:
        return self._store.create(key, data, sha256)

    def replace_if_match(self, key: str, data: bytes, sha256: str, etag: str) -> str:
        return self._store.replace_if_match(key, data, sha256, etag)

    def delete_if_match(self, key: str, etag: str) -> None:
        raise NotImplementedError("only the ithildin tool deletes, and it takes no patient store")

    def announce(self, key: str) -> None:
        self._store.announce(key)


class _Differs(Exception):
    pass


class _AlarmFailed(Exception):
    """A capture is stored, and the alarm that says so could not be sent."""

    def __init__(self, reason: str, error: BaseException, stored: Stored) -> None:
        super().__init__(reason)
        self.reason = reason
        self.error = error
        self.stored = stored


class Storage:
    """The storage contract every worker writes and reads through.

    `timer` is the time port whose monotonic reading a deadline measures, and
    `pause` waits between tries, so a test fakes both. `alerts` sends the
    alarm for a later capture stored at its attempt key, and for every halt
    raised because S3 would not answer, since no halt blob reaches monitoring
    while S3 is down.
    `owner_step` names the broker's interface, which such a halt gives the
    owner as the step to take. One `Storage` serves every handler of a worker,
    so it keeps each held capture behind a lock.
    """

    def __init__(
        self,
        store: BlobStore,
        *,
        timer: Timer,
        pause: Callable[[float], None],
        retry: Retry,
        alerts: Alerts,
        owner_step: str,
    ) -> None:
        self._store = store
        self._timer = timer
        self._pause = pause
        self._retry = retry
        self._alerts = alerts
        self._owner_step = owner_step
        self._held: list[_Held] = []
        # A held capture one handler is retrying stays in `_held`, so every
        # halt still names it, and sits here so a second handler skips it.
        self._claimed: list[_Held] = []
        self._files: OrderedDict[tuple[str, type], OutputFile] = OrderedDict()
        self._lock = threading.Lock()
        self._count: Callable[[str | None], None] | None = None

    def count_by(self, count: Callable[[str | None], None]) -> None:
        """Tell `count` of each call, where its retries give up or where S3 answers.

        Execution's store breaker counts by it, once per call and never per
        try. A `Conflict`, the race of two conditional writes, counts nowhere,
        since two instances write one journal all day, and neither does a quiet
        `keep`.
        """
        self._count = count

    @property
    def owner_step(self) -> str:
        """The step an outage gives the owner, the broker's interface."""
        return self._owner_step

    def patient(
        self, folder: str | None = None, tell: Callable[[str], None] | None = None
    ) -> Patient:
        """The same store, whose reads are tried again as this one's own are.

        It is for a reader that takes a store rather than a `Storage`, such as
        a `Journal`, and that acts on a failure no later read can undo. A `get`,
        a `head` or a `list` that S3 does not answer is tried again until the
        deadline, and S3's last refusal is then raised as it came. No breaker
        counts it. A missing blob is an answer, and every write goes to the
        store once, unchanged.

        The deadline is one for all the reads of a look, counted from when the
        first refused one was asked, so a store that drops many reads and
        answers each in time still ends the look. `renew` starts the next look.
        `tell` is handed one line at a look's first refusal, so a slow look says
        why, and none where the look before it was refused a read too. With
        `folder`, a `get` of a blob that is not directly in it is sent once, for
        a reader that carries on without that blob.
        """
        return Patient(self._store, self, folder, tell)

    def repeat[R](self, what: str, call: Callable[[], R], tell: Callable[[str], None]) -> R:
        """Make `call`, a write of `what` that is safe to repeat, until S3 answers it.

        It is for a write through a store of the caller's own, such as a
        `Journal`'s, whose loss no later call makes up for. `call` has to write
        the same bytes at the same key each time, so one whose answer was lost
        is found by the next. It is tried again until the deadline, and S3's
        last refusal is then raised as it came. No breaker counts it. `tell` is
        handed one line at the first refusal.
        """
        told = False

        def refused(key: str, asked: float, answer: str) -> float:
            nonlocal told
            if not told:
                told = True
                tell(f"S3 did not answer a write of {key}, so it is tried again: {answer}")
            return asked

        return self._patiently(what, call, refused)

    def _patiently[R](
        self, key: str, call: Callable[[], R], refused: Callable[[str, float, str], float]
    ) -> R:
        try:
            return self._retrying(key, call, once=False, quiet=True, refused=refused)
        except _Deadline as late:
            refusal = late.__cause__
        assert refusal is not None
        raise refusal

    # Writing

    def put(
        self,
        kind: StageKind,
        key: str,
        data: bytes,
        *,
        attempt: Callable[[int], str] | None = None,
        explain: Callable[[bytes], str] | None = None,
    ) -> Stored:
        """Create `key` holding `data`, under the rule for the stage's kind.

        A capturing stage's output passes `attempt`, which builds its attempt
        key from a count starting at 2, such as `core.attempt_key` with every
        part but the count given. A capture stored at a key of its own, such as
        the send stage's broker read, passes none, and a different blob already
        at its key halts. A capture that is not stored, for any reason, is held
        and named by every later halt. A deterministic output is not held,
        since its stage can compute it again.

        `explain` says how a later capture differs from the first. It is handed
        the first capture's bytes, and what it returns ends the alarm that a
        later capture is stored at its attempt key. An `explain` that raises
        leaves the alarm saying so.
        """
        kind = StageKind(kind)
        if kind is StageKind.DETERMINISTIC and (attempt is not None or explain is not None):
            raise ValueError("a deterministic output has no attempt keys")
        held = _Held(key, data, sha256_of(data), attempt, key, explain)
        try:
            return self._place(kind, held)
        except _AlarmFailed as failed:
            # The capture is stored, so it is not held, and the halt says so.
            # The channel's own words stay out, as `order_path._alarm` leaves them out.
            raise self._halt(
                f"{failed.reason}, and that alarm could not be sent: {type(failed.error).__name__}"
            ) from failed.error
        except _Deadline as late:
            self._hold(kind, held)
            raise self._outage(f"S3 did not store {late.key}", late) from None
        except Halt as halt:
            self._hold(kind, held)
            raise self._halt(halt.reason) from None
        except Exception as error:
            if kind is StageKind.DETERMINISTIC:
                raise
            self._hold(kind, held)
            raise self._halt(
                f"{held.trying} was not stored: {type(error).__name__}: {error}"
            ) from error
        except BaseException:
            # Raised on as it is, such as `KeyboardInterrupt`. The capture is
            # held all the same, so the halt its handler ends in names it.
            self._hold(kind, held)
            raise

    def put_result(self, key: str, result: DecisionResult, *, once: bool = False) -> DecisionResult:
        """Create a decision's result, and return the result its key holds.

        A key that already holds another result is not an error here. The
        caller reads what is stored, such as the supervisor's halt, which is
        final for the decision.

        `once` tries the write, and the read of a key that already holds a
        blob, once each with no pause, for a process retrying a halt it holds.
        S3 refusing either or not answering then raises `StoreUnavailable`
        and sends no alarm, since the first try sent one, and so does a key
        refused as existing and then read as missing.
        """
        data = encode(result)
        try:
            self._place(
                StageKind.CAPTURING, _Held(key, data, sha256_of(data), None, key), True, once
            )
        except _Deadline as late:
            if once:
                raise StoreUnavailable(late.key, late.answer) from None
            raise self._outage(f"S3 did not store {late.key}", late) from None
        except _Differs:
            pass
        stored = self._read(key, once)
        if stored is None:
            if once:
                raise StoreUnavailable(key, "refused as existing and then read as missing")
            raise self._halt(f"{key} was refused as existing and then read as missing")
        try:
            return decode(stored, DecisionResult)
        except CodecError as error:
            raise self._halt(f"{key} holds no decision result the codec reads: {error}") from None

    def keep(self, key: str, data: bytes, *, quiet: bool = False) -> BlobRef:
        """Create `key` holding `data`, or leave the blob that stands there, and name which does.

        It is for a file a second attempt goes on from rather than writes again,
        such as the hard caps as a capturing stage read them. Nothing is held,
        because the caller can make its own again or read the one that stands.

        `quiet` is for a record of a check that runs beside the stages and may
        stop none of them. S3 refusing it raises `StoreUnavailable`, sends no
        alarm, and counts on no breaker, and neither does an answer.
        """
        sha = sha256_of(data)
        try:
            stands = self._create(key, data, sha, False, quiet)
        except _Deadline as late:
            if quiet:
                raise StoreUnavailable(late.key, late.answer) from None
            raise self._outage(f"S3 did not store {late.key}", late) from None
        return BlobRef(key, stands or sha)

    def hold_create(self, key: str, data: bytes) -> BlobRef:
        """Create `key` holding `data`, where any blob already there stands for it.

        It is for a mark that must outlive the process, such as a fired loss
        stop, which any one firing's blob says. The blob that stands is named,
        so a caller compares its SHA-256 with its own. One S3 does not take is
        held as a capture is: every later halt names it, `retry_held` tries it
        again, and the receive loop keeps the process alive until it is stored.
        """
        held = _Held(key, data, sha256_of(data), None, key, stands_in=True)
        try:
            return self._place(StageKind.CAPTURING, held).counts
        except _Deadline as late:
            self._hold(StageKind.CAPTURING, held)
            raise self._outage(f"S3 did not store {late.key}", late) from None
        except BaseException:
            self._hold(StageKind.CAPTURING, held)
            raise

    def release(self, key: str) -> None:
        """Let go of each blob `hold_create` holds at `key`, which its caller no longer needs.

        One that `retry_held` is placing may still land, and is not tried again if it fails.
        """
        with self._lock:
            self._held = [h for h in self._held if not (h.stands_in and h.key == key)]

    def claim(self, key: str, data: bytes) -> bool:
        """Create `key` holding `data`, and say whether the blob that stands there is these bytes.

        It is for a mark that one writer alone may hold, such as the send
        stage's claim on a decision. A key that already holds a blob is
        compared by its SHA-256, so a try whose answer was lost and that landed
        reads as this call's own. Nothing is held, since a claim that was not
        stored is one nobody holds, and a store that does not answer by the
        deadline halts.
        """
        sha = sha256_of(data)
        try:
            stands = self._create(key, data, sha, False)
        except _Deadline as late:
            raise self._outage(f"S3 did not store {late.key}", late) from None
        return stands is None or stands == sha

    def announce(self, key: str) -> bool:
        """Announce a stored blob again, once, and say whether the store took the call.

        A restarted writer announces its newest result, because it may have
        died between storing it and the folder's delivery. An event is only a
        reason to wake, so a store that refuses the call costs a reader time
        and nothing else, and the writer does not retry it.
        """
        try:
            self._store.announce(key)
        except StoreError:
            return False
        return True

    def unstored(self) -> tuple[BlobRef, ...]:
        """Each capture this process holds that S3 has not stored, by key and SHA-256.

        The key is the one the capture was last trying, an attempt key where
        its first key holds another capture.
        """
        with self._lock:
            return tuple(BlobRef(h.trying, h.sha256) for h in self._held)

    def retry_held(self) -> tuple[Stored, ...]:
        """Try each held capture once more, with no pause, and return the ones now stored.

        A capture stored at its attempt key is returned even when the alarm
        that says so could not be sent.

        A capture S3 still will not take stays held. The process that holds a
        halt calls this while it lives, so each capture is stored once S3
        answers. Each capture is claimed under the lock, so two handlers
        calling this at once store it once.
        """
        stored: list[Stored] = []
        with self._lock:
            waiting = list(self._held)
        for held in waiting:
            with self._lock:
                if held not in self._held or held in self._claimed:
                    continue
                self._claimed.append(held)
            try:
                done = self._place(StageKind.CAPTURING, held, once=True)
            except _AlarmFailed as failed:
                # Stored at its attempt key, and returned, so the caller names
                # it even though the alarm that says so could not be sent.
                with self._lock:
                    self._held.remove(held)
                stored.append(failed.stored)
                continue
            except BaseException:
                # A capture S3 still will not take stays held and named by
                # every halt, whatever the error, so one cannot block the rest.
                continue
            else:
                with self._lock:
                    if held in self._held:
                        self._held.remove(held)
                stored.append(done)
            finally:
                with self._lock:
                    self._claimed.remove(held)
        return tuple(stored)

    def halt_record(
        self,
        halt: Halt,
        *,
        cause: BlobRef | None = None,
        restart_records: Sequence[RestartRecord] = (),
        found_outputs: Sequence[BlobRef] = (),
    ) -> HaltRecord:
        """The record a halt becomes at a worker's edge, naming each capture still held.

        A lone surrogate, as in a file name Python could not decode, has no
        UTF-8 form, and the codec refuses a reason that holds one, so it is
        escaped.
        """
        return HaltRecord(
            reason=halt.reason.encode("utf-8", "backslashreplace").decode(),
            cause=cause,
            restart_records=tuple(restart_records),
            found_outputs=tuple(found_outputs),
            unstored=self.unstored(),
        )

    # Reading

    def exists(self, key: str) -> bool:
        """Whether `key` holds a blob, which a reader checks before it starts a decision.

        A store that does not answer by the deadline halts, as every read does,
        so an outage never reads as a missing blob.
        """
        return self._read(key) is not None

    def read_blob(self, key: str) -> bytes:
        """The bytes at `key`, for a blob with a reader of its own, such as the hard caps.

        A missing blob halts, and so does a store that does not answer by the
        deadline, so neither ever reads as a blob that says nothing.
        """
        data = self._read(key)
        if data is None:
            raise self._halt(f"{key} is missing")
        return data

    def find_blob(self, key: str) -> bytes | None:
        """The bytes at `key`, or `None` where it holds no blob.

        It is for a file this stage may have stored in an earlier attempt. A
        store that does not answer by the deadline halts, so an outage never
        reads as a file that was not stored.
        """
        return self._read(key)

    def read_result(self, key: str, decision_at: datetime) -> DecisionResult | None:
        """The decision result at `key`, or `None` while the stage has written none.

        `None` means not yet. The caller waits for the result and halts at its
        deadline, and never reads `None` as nothing to trade.
        """
        data = self._read(key)
        if data is None:
            return None
        try:
            result = decode(data, DecisionResult)
        except CodecError as error:
            raise self._halt(f"{key} holds no decision result the codec reads: {error}") from None
        self._same_decision(key, result.header, decision_at)
        return result

    def read_output[T](
        self,
        result_key: str,
        result: DecisionResult,
        listed: BlobRef,
        decision_at: datetime,
        entry: type[T],
        *,
        of_a_halt: bool = False,
    ) -> OutputFile[T]:
        """An output file that `result` lists, after the reader's checks.

        A result that holds a halt lists no output to read, so reading one
        halts, and so does a file the result does not list, and one whose
        header names other configuration hashes than the result's, so one
        strategy's version cannot pass from one stage to the next as another's.
        `of_a_halt` reads a capture a halted result lists, under the same checks,
        for a reader that trades on none of it, as monitoring reads a halted
        snapshot's flags to page them.
        """
        if result.halt is not None and not of_a_halt:
            raise self._halt(f"{result_key} holds a halt: {result.halt.reason}")
        if listed not in result.outputs:
            raise self._halt(f"{listed.key} is not an output file {result_key} lists")
        data = self._read(listed.key)
        if data is None:
            raise self._halt(f"output file {listed.key}, listed by {result_key}, is missing")
        actual = sha256_of(data)
        if actual != listed.sha256:
            raise self._halt(
                f"output file {listed.key} has SHA-256 {actual}, and {result_key} "
                f"lists {listed.sha256}"
            )
        try:
            output = self._decoded(actual, data, entry)
        except CodecError as error:
            raise self._halt(
                f"output file {listed.key} is no {entry.__name__} file: {error}"
            ) from None
        self._same_decision(listed.key, output.header, decision_at)
        if dict(output.header.config_hashes) != dict(result.header.config_hashes):
            raise self._halt(
                f"output file {listed.key} names the configuration hashes "
                f"{_hashes(output.header.config_hashes)}, and {result_key} names "
                f"{_hashes(result.header.config_hashes)}"
            )
        if not output.entries and not output.trade_nothing:
            raise self._halt(
                f"output file {listed.key} for {_when(decision_at)} has no entries "
                'and no "trade nothing" mark'
            )
        return output

    def _decoded[T](self, sha256: str, data: bytes, entry: type[T]) -> OutputFile[T]:
        """A file's decoding, kept for the last few files by their SHA-256.

        Every stage of a decision reads the same snapshot, and decoding one is
        most of a decision's time. A decoded file is frozen and its bytes are
        named by their hash, so the same bytes give the same value.
        """
        key = (sha256, entry)
        with self._lock:
            found = self._files.get(key)
            if found is not None:
                self._files.move_to_end(key)
                return found
        made = decode_output(data, entry)
        with self._lock:
            self._files[key] = made
            while len(self._files) > _DECODED:
                self._files.popitem(last=False)
        return made

    # The rules

    def _place(
        self, kind: StageKind, held: _Held, quiet: bool = False, once: bool = False
    ) -> Stored:
        counts = BlobRef(held.key, held.sha256)
        tried: set[str] = set()
        n = 1
        while True:
            key = held.key if n == 1 else held.attempt(n)  # type: ignore[misc]
            if key in tried:
                raise Halt(f"the attempt key for {held.key} at count {n} repeats {key}")
            tried.add(key)
            held.trying = key
            stored = self._create(key, held.data, held.sha256, once)
            if stored is not None and held.stands_in:
                return Stored(BlobRef(key, stored), BlobRef(key, stored))
            if stored is None or stored == held.sha256:
                if n > 1:
                    # Raised whether this call stored it or found it stored by
                    # a try whose reply was lost, so the alarm is never missed.
                    reason = (
                        f"{held.key} holds a capture with SHA-256 {counts.sha256}, and a "
                        f"later capture with SHA-256 {held.sha256} is stored at {key}"
                        f"{self._explained(held)}"
                    )
                    done = Stored(BlobRef(key, held.sha256), counts)
                    try:
                        self._alerts.alarm(LATER_CAPTURE(reason, scope=held.key))
                    except BaseException as error:
                        raise _AlarmFailed(reason, error, done) from error
                    return done
                return Stored(BlobRef(key, held.sha256), counts)
            if n == 1:
                counts = BlobRef(held.key, stored)
            if kind is StageKind.DETERMINISTIC:
                raise Halt(
                    f"{key} is stored with SHA-256 {stored}, and the step wrote "
                    f"{held.sha256}, so the step is not deterministic"
                )
            if quiet:
                raise _Differs()
            if held.attempt is None:
                raise Halt(
                    f"{key} is stored with SHA-256 {stored}, and a capture with SHA-256 "
                    f"{held.sha256} has no other key to go to"
                )
            n += 1

    def _explained(self, held: _Held) -> str:
        """What `held.explain` says of the difference, as the end of an alarm's reason."""
        if held.explain is None:
            return ""
        try:
            # One try with no retry, so a read that fails sends no outage alarm
            # and does not hold back the alarm this reason belongs to.
            first = self._read(held.key, True)
            if first is None:
                return f". {held.key} read as missing, so the difference is not known"
            return f". {held.explain(first)}"
        except BaseException as error:
            return f". The difference could not be described: {type(error).__name__}: {error}"

    def _create(
        self, key: str, data: bytes, sha: str, once: bool, quiet: bool = False
    ) -> str | None:
        """Create the key. `None` means stored, and a hash means the key holds that blob."""

        def call() -> str | None:
            try:
                self._store.create(key, data, sha)
            except KeyExists:
                try:
                    return self._store.head(key).ref.sha256
                except BlobMissing as missing:
                    # Refused as existing, then not found: no answer to trust yet.
                    raise StoreUnavailable(
                        key, f"refused as existing, then {missing.answer}"
                    ) from None
            return None

        return self._retrying(key, call, once, quiet)

    def _read(self, key: str, once: bool = False) -> bytes | None:
        def call() -> bytes | None:
            try:
                return self._store.get(key)
            except BlobMissing:
                return None

        try:
            return self._retrying(key, call, once)
        except _Deadline as late:
            if once:
                raise StoreUnavailable(late.key, late.answer) from None
            raise self._outage(f"S3 did not answer a read of {late.key}", late) from None

    def _retrying[R](
        self,
        key: str,
        call: Callable[[], R],
        once: bool,
        quiet: bool = False,
        refused: Callable[[str, float, str], float] | None = None,
    ) -> R:
        # Elapsed time is read on the monotonic clock, so a wall clock stepped
        # back never stretches the deadline.
        start = self._timer.monotonic()
        deadline = self._retry.deadline.total_seconds()
        pause = self._retry.pause
        count = None if quiet else self._count
        while True:
            try:
                found = call()
            except (StoreUnavailable, ChecksumMismatch) as error:
                answer = f"{type(error).__name__}: {error.answer}"
                last: BaseException = error
                if refused is not None:
                    start = refused(key, start, answer)
            else:
                if count is not None:
                    count(None)
                return found
            if once or self._timer.monotonic() - start >= deadline:
                if count is not None and not isinstance(last, Conflict):
                    count(f"S3 gave up on {key}")
                raise _Deadline(key, answer) from last
            self._pause(pause)
            pause = min(pause * 2, self._retry.longest_pause)

    def _hold(self, kind: StageKind, held: _Held) -> None:
        if kind is StageKind.CAPTURING:
            with self._lock:
                self._held.append(held)

    def _halt(self, reason: str) -> Halt:
        """A halt whose reason names each capture still held, when there is one."""
        held = self.unstored()
        if not held:
            return Halt(reason)
        listed = "; ".join(f"{ref.key} with SHA-256 {ref.sha256}" for ref in held)
        return Halt(f"{reason}. Captures not yet stored: {listed}")

    def _outage(self, what: str, late: _Deadline) -> Outage:
        """The halt on S3 not answering, alarmed here, as the order path's `Outage` for one."""
        listed = "; ".join(f"{r.key} with SHA-256 {r.sha256}" for r in self.unstored()) or "none"
        halt = Outage(
            f"{what} by the deadline: {late.answer}. Captures not yet stored: {listed}. "
            f"The owner's step: {self._owner_step}"
        )
        try:
            self._alerts.alarm(STORE_OUTAGE(halt.reason))
        except BaseException as error:
            return Outage(f"{halt.reason}. The alarm could not be sent: {type(error).__name__}")
        return halt

    def _same_decision(self, key: str, header: BlobHeader, decision_at: datetime) -> None:
        if header.decision_at != decision_at:
            raise self._halt(
                f"{key} names the decision at {_when(header.decision_at)}, "
                f"not {_when(decision_at)}, so it is stale"
            )


def _when(at: datetime) -> str:
    return at.isoformat().replace("+00:00", "Z")


def _hashes(hashes: Mapping[str, str]) -> str:
    return "{" + ", ".join(f"{k}: {v}" for k, v in sorted(hashes.items())) + "}"
