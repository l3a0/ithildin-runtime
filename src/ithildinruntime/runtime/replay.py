"""The replay of one decision of shadow or paper: its stages run again on what the run recorded.

The comparison with a replay of the same day, `monitoring/replay.py`, hands
this replayer what the run recorded for one decision, and the replayer runs
that decision's stages again, as test 1 runs them in `tests/support/trading.py`,
in a folder of its own. The stages run in the run's own mode, since recover's
check of the account's settings reads paper's and shadow's by different answers.
It works in this order.

1. **A folder of its own**, made empty for each attempt under monitoring's
   state directory, with any folder an earlier attempt left removed first. The
   container's root is read-only and its `/tmp` holds 16 MB, so the folder
   lives on the state mount, which is memory shared with every container. Each
   write to it counts toward `limit` in whole 4 KiB pages, as the mount
   allocates them, and a write past it is refused and leaves the decision not
   compared, as does any other fault of the folder itself. The folder is
   removed when the replay returns or raises, and a process killed before then
   leaves it for the next attempt to remove.
2. **The run's journal as it stood at the decision.** The folder takes every
   entry up to the first one built at or after the decision's time, as the
   entries' own bytes, which is every entry built before it while each entry's
   time follows the one before. Recover
   writes nothing before then, and every view folds from entry 1. So a
   decision starts from what the run held, and neither a difference nor the
   replay's own acknowledgements carry into the next decision.
3. **The account's own blobs.** The owner's caps blob, read from the run's
   bucket and checked against the SHA-256 each of the decision's `verdict`
   entries names, so a blob rewritten since leaves the decision not compared.
   Each release blob a `clear` in the journal copy names, and each confirmation
   an `outside_fill` names, by its key, which names its SHA-256, checked against
   it. One that is not stored is skipped, since it releases or confirms nothing
   in the run either, and one that cannot be read leaves the decision not
   compared. An off switch for each strategy the `decision` entry names as off
   and each a `close` entry of the decision closes, which reads under the tag
   and the stored time the journal gives that switch-off. A free account lease, with
   no holder and no takeover owed, so an order after the run's first send meets
   a lease it can take, where an absent one would halt it.
4. **Data's result and its snapshot**, each output checked against the SHA-256
   data's result lists, and the snapshot against the one the `decision` entry
   names, or a `close` entry where a halt came before it, where the run wrote either.
5. **Each stored read of the broker that can show an order in doubt**, where the
   journal copy leaves one. Recover reads each back, and checks it against the
   SHA-256 the journal names, before it gives the order up as lost. So a file is
   copied as it is stored, and one that is not stored is left out.
6. **What recover reads of the session's valuation.** A later decision of a
   session copies the valuation its earliest decision stored, so its recover
   reads each earlier decision's recover result, oldest first and halted ones
   included, up to that source. The replay copies each of those results, then
   the source's `valuation.json`, data's result and its snapshot, each output
   checked against the SHA-256 its result lists. Storage reads an output only
   through the result that lists it, so each file goes with its result.
7. **The stages**: the send stage and every stage it reads, at any remove,
   which are each model's, recover, risk and portfolio construction, in the
   table's order. The table lists each stage after every stage it reads, so
   each one runs after its inputs are stored, as the run ran it (#565). Any
   other stage is skipped, and a stage the send stage reads
   with no handler here leaves the decision not compared. They run on the
   history clock with no time server, so each reads the decision's own time
   and waits for nothing.
   The broker answers each call from what the run stored, through
   `StoredBrokers`. A call it has no answer for halts the stage that made it,
   and the replayer keeps the call beside that stage's name. Each stage is
   handed the row's own `report`, and the copies above report between their
   reads, because the receive loop stops the heartbeat
   once a handler goes 30 seconds without reporting.
8. **The comparison's `judge`**, handed the folder, each stage's halt and each
   broker call no stored answer met, by stage, while the folder still exists.
   The judge decides what an unanswered call means: in most cases the decision
   is not compared, and where the run's send stage stopped before the broker
   answered it, the replay's send halt on that call is set aside.

Nothing here writes to the run's bucket, and no call reaches a broker. The
replayer reads that bucket through the store it is handed, and builds every
writer over its own folder alone.
Monitoring's role reads `runs/<deployment>/*` and `journal/<account>/*`, and
the account's `caps.json` and `releases/*`, and nothing else of the account.
"""

from __future__ import annotations

import secrets
import shutil
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Context, localcontext
from pathlib import Path
from typing import Protocol

from ithildinruntime.adapters import FolderStore, HistoryClock
from ithildinruntime.core import (
    DATA_STAGE,
    PORTFOLIO_STAGE,
    RECOVER_STAGE,
    RISK_STAGE,
    SEND_STAGE,
    VALUATION_OUTPUT,
    AccountRead,
    AccountSettings,
    Alarm,
    BlobMissing,
    BlobRef,
    ClockRead,
    CodecError,
    DecisionResult,
    Halt,
    Mode,
    OrderLookup,
    Progress,
    Retry,
    Storage,
    StoredBlob,
    StoreError,
    StoreUnavailable,
    StressRecords,
    Timer,
    account_lease_key,
    caps_key,
    decode,
    decode_output,
    encode,
    journal_entry_key,
    off_switch_key,
    output_key,
    release_key,
    result_key,
    sha256_of,
)
from ithildinruntime.execution.lease import free_lease
from ithildinruntime.monitoring import (
    DecisionCompared,
    Replayed,
    ReplayInputs,
    ReplayUnreadable,
)
from ithildinruntime.monitoring.replay import FOLDER

from .alpha_worker import alpha_handlers
from .cost_worker import cost_handlers
from .execution_worker import ExecutionWorker, StoredAnswers, StoredBrokers
from .loop import Item, Table
from .portfolio_worker import portfolio_handler
from .risk_worker import risk_handler

__all__ = ["PAGE", "REPLAY_LIMIT", "Reads", "Replayer", "read_by_send"]

# The most bytes one replay may write to its folder, counted in the mount's 4 KiB pages.
# The load it is measured in is the account's journal: the folder copies every entry from
# the first, so it grows with each decision the account has made since it opened.
# `test_the_folder_of_test_1s_first_decision_stays_far_under_the_limit` holds what test 1's
# run, the replication traded through every stage, uses. Shadow's own folder is not yet
# measured. Two replays at once, as `@1` and `@2` can run after a restart, then hold at
# most 128 MiB of the VM's 4 GiB. The replay-full page, at the share where every limit is
# near, is the 1x alarm. The step to 10x it starts is a disk-backed mount of the replay's
# own with ten times this limit, a change to this constant in a release. The same page on
# that limit, at 7.5 times this one, starts the rewrite's planning, for a replay that starts
# from a folded copy of the journal rather than its first entry. Either keeps the
# comparison's result, its format and its key.
REPLAY_LIMIT = 64 * 1024 * 1024
# The size of one page of the state mount, which is a tmpfs.
PAGE = 4096
# How long a read of the replay's own folder is tried again, which a folder never needs.
_RETRY = Retry(deadline=timedelta(seconds=1), pause=0.1, longest_pause=0.1)


class Reads(Protocol):
    """The one call the replayer makes on the run's bucket. The worker hands it a whole store,
    so this states what the replayer calls rather than what it could. Monitoring's role may
    write there only its own stage's blobs, its heartbeats, flags and load records."""

    def get(self, key: str) -> bytes: ...


class Replayer:
    """Runs one decision's stages again, in a folder under `root`, on what its run stored.

    `mode` is the run's, shadow or paper, and the execution worker refuses any other.
    `source` reads the run's bucket through `Reads`, its one call. `table` and
    `stress_moves` are the run's, and `deployment`, `run` and `release` name
    it. `limit` is the most bytes the folder may take.
    """

    def __init__(
        self,
        *,
        mode: Mode,
        source: Reads,
        root: Path,
        account: str,
        deployment: str,
        run: str,
        release: str,
        table: Table,
        stress_moves: Path | StressRecords,
        timer: Timer,
        limit: int = REPLAY_LIMIT,
    ) -> None:
        self._mode = Mode(mode)
        self._source = source
        self._root = root
        self._account = account
        self._deployment = deployment
        self._run = run
        self._release = release
        self._table = table
        self._stress_moves = stress_moves
        self._timer = timer
        self._limit = limit

    def __call__(
        self,
        inputs: ReplayInputs,
        report: Progress,
        judge: Callable[[Replayed], DecisionCompared],
    ) -> DecisionCompared:
        self._clean()
        folder = self._root / f"replay-{secrets.token_hex(8)}"
        try:
            store = _Bounded(self._folder(folder), self._limit)
            full = ReplayUnreadable(
                f"{FOLDER} passed its {self._limit} bytes, so the decision is not replayed"
            )
            try:
                self._seed(store, inputs, report)
            except StoreError as error:
                if store.past:
                    raise full from None
                why = f"{FOLDER} refused {error.key}: {type(error).__name__}"
                raise ReplayUnreadable(why) from None
            answers = self._answers(inputs, report)
            halts, unanswered = self._replay(store, inputs.decision_at, answers, report)
            # A stage halted on the refused write, which says nothing of the code.
            if store.past:
                raise full
            if store.fault is not None:
                why = f"{FOLDER} failed during a stage: {store.fault}"
                raise ReplayUnreadable(why)
            return judge(Replayed(store, halts, store.used, self._limit, unanswered))
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def _folder(self, folder: Path) -> FolderStore:
        """The store over the replay's folder, which a test may fail."""
        return FolderStore(folder)

    def _clean(self) -> None:
        """Remove every folder an earlier attempt left, which a killed process cannot."""
        self._root.mkdir(parents=True, exist_ok=True)
        for left in self._root.glob("replay-*"):
            shutil.rmtree(left, ignore_errors=True)

    def _seed(self, store: _Bounded, inputs: ReplayInputs, report: Progress) -> None:
        """Store the journal copy, the account's own blobs and data's result in the folder."""
        at, account = inputs.decision_at, self._account
        for entry in inputs.journal:
            data = encode(entry)
            store.create(journal_entry_key(account, entry.seq), data, sha256_of(data))
            report()
        for ref in inputs.doubted:
            # Copied as it is stored, and left out where it is missing, since recover checks each
            # one it reads back, and most decisions read back none.
            try:
                data = self._source.get(ref.key)
            except BlobMissing:
                continue
            except StoreError as error:
                raise ReplayUnreadable(
                    f"{ref.key} could not be read: {type(error).__name__}"
                ) from None
            store.create(ref.key, data, sha256_of(data))
            report()
        caps = self._read(caps_key(account))
        if (found := sha256_of(caps)) not in inputs.caps_sha256 and inputs.caps_sha256:
            raise ReplayUnreadable(
                f"{caps_key(account)} has the SHA-256 {found}, not the "
                f"{', '.join(sorted(inputs.caps_sha256))} the decision's verdicts name, so the "
                f"owner rewrote the caps since and the gate cannot read what {self._mode}'s read"
            )
        store.create(caps_key(account), caps, found)
        for sha256 in inputs.releases:
            key = release_key(account, sha256)
            try:
                data = self._source.get(key)
            except BlobMissing:
                # A clear or an `outside_fill` naming a blob that is not stored counts for nothing
                # in the run too.
                continue
            except StoreError as error:
                raise ReplayUnreadable(f"{key} could not be read: {type(error).__name__}") from None
            if sha256_of(data) != sha256:
                raise ReplayUnreadable(f"{key} has another SHA-256 than its key names")
            store.create(key, data, sha256)
            report()
        for strategy in inputs.off:
            data = encode({"replay": True, "strategy": strategy})
            store.create(off_switch_key(account, strategy), data, sha256_of(data))
            if strategy in inputs.off_versions:
                store.versions[off_switch_key(account, strategy)] = inputs.off_versions[strategy]
        lease = encode(free_lease(1, False))
        store.create(account_lease_key(account), lease, sha256_of(lease))
        self._data(store, at, inputs.snapshot, report)
        self._session_value(store, inputs.earlier, report)

    def _session_value(
        self, store: _Bounded, earlier: Sequence[datetime], report: Progress
    ) -> None:
        """Copy each earlier recover result up to the session's source of V, and the source's files.

        It reads what recover's search reads, in its order, so a replayed later
        decision copies the same V the run's did. A decision with no source copies
        the results alone, and its recover then builds V or halts as the run's did.
        """
        for at in earlier:
            key = result_key(self._deployment, self._run, at, RECOVER_STAGE)
            raw = self._read(key)
            try:
                result = decode(raw, DecisionResult)
            except CodecError as error:
                raise ReplayUnreadable(f"{key} holds no result the codec reads: {error}") from None
            store.create(key, raw, sha256_of(raw))
            report()
            if result.halt is not None:
                continue
            value = output_key(self._deployment, self._run, at, RECOVER_STAGE, VALUATION_OUTPUT)
            listed = [ref for ref in result.outputs if ref.key == value]
            if len(listed) != 1:
                # The replayed recover halts on it, as the run's did.
                return
            (ref,) = listed
            data = self._read(ref.key)
            if sha256_of(data) != ref.sha256:
                raise ReplayUnreadable(
                    f"{ref.key} has another SHA-256 than the {ref.sha256} {key} lists"
                )
            store.create(ref.key, data, ref.sha256)
            report()
            self._data(store, at, None, report)
            return

    def _data(
        self, store: _Bounded, at: datetime, snapshot: BlobRef | None, report: Progress
    ) -> None:
        """Copy data's result and each output it lists, each checked against its SHA-256."""
        key = result_key(self._deployment, self._run, at, DATA_STAGE)
        raw = self._read(key)
        try:
            result = decode(raw, DecisionResult)
        except CodecError as error:
            raise ReplayUnreadable(f"{key} holds no result the codec reads: {error}") from None
        listed = set(result.outputs)
        if snapshot is not None and snapshot not in listed:
            raise ReplayUnreadable(
                f"{key} lists no snapshot with the SHA-256 {snapshot.sha256} that the decision "
                f"entry names, so the replay would read another snapshot than {self._mode}'s "
                "send did"
            )
        for ref in result.outputs:
            data = self._read(ref.key)
            if sha256_of(data) != ref.sha256:
                raise ReplayUnreadable(
                    f"{ref.key} has another SHA-256 than the {ref.sha256} {key} lists"
                )
            store.create(ref.key, data, ref.sha256)
            report()
        store.create(key, raw, sha256_of(raw))

    def _answers(self, inputs: ReplayInputs, report: Progress) -> StoredAnswers:
        """What the run's broker answered at the decision, each file checked as it is read."""
        reads = tuple(self._file(ref, AccountRead) for ref in inputs.captures)
        report()
        lookups = tuple(self._file(ref, OrderLookup) for ref in inputs.lookups)
        report()
        settings = None if inputs.settings is None else self._file(inputs.settings, AccountSettings)
        clocks = tuple(self._file(ref, ClockRead) for ref in inputs.clocks or ())
        report()
        return StoredAnswers(
            self._account, reads, lookups, settings, inputs.predates, clocks=clocks
        )

    def _file[T](self, ref: BlobRef, kind: type[T]) -> T:
        data = self._read(ref.key)
        if sha256_of(data) != ref.sha256:
            raise ReplayUnreadable(f"{ref.key} has another SHA-256 than the {ref.sha256} named")
        try:
            (entry,) = decode_output(data, kind).entries
        except (CodecError, ValueError) as error:
            raise ReplayUnreadable(f"{ref.key} holds no {kind.__name__}: {error}") from None
        return entry

    def _read(self, key: str) -> bytes:
        try:
            return self._source.get(key)
        except BlobMissing:
            raise ReplayUnreadable(f"{key} is not stored") from None
        except StoreError as error:
            raise ReplayUnreadable(f"{key} could not be read: {type(error).__name__}") from None

    def _replay(
        self, store: _Bounded, at: datetime, answers: StoredAnswers, report: Progress
    ) -> tuple[tuple[tuple[str, str | None], ...], tuple[tuple[str, str], ...]]:
        """Run each stage the replay runs, in the table's order, and give each one's halt, then
        each broker call no stored answer met, beside the stage that made it."""
        storage = Storage(
            store,
            timer=self._timer,
            pause=lambda seconds: None,
            retry=_RETRY,
            alerts=_Quiet(),
            owner_step=f"none: the replay of a {self._mode} decision sends nothing to any broker",
        )
        clock = HistoryClock(readings=None)
        brokers = StoredBrokers(answers, clock)
        made = {
            "storage": storage,
            "deployment": self._deployment,
            "run": self._run,
            "release": self._release,
            "table": self._table,
        }
        worker = ExecutionWorker(
            mode=self._mode,
            store=store,
            storage=storage,
            account=self._account,
            clock=clock,
            alerts=_Quiet(),
            retry=_RETRY,
            pause=lambda seconds: None,
            deployment=self._deployment,
            run=self._run,
            release=self._release,
            table=self._table,
            stress_moves=self._stress_moves,
            measured=False,
            wait=lambda: None,
            brokers=brokers,
        )
        handlers: dict[str, Callable[[Item, Progress], DecisionResult]] = {
            **cost_handlers(**made),  # type: ignore[arg-type]
            **alpha_handlers(**made),  # type: ignore[arg-type]
            RECOVER_STAGE: worker.recover,
            RISK_STAGE: risk_handler(**made, stress_moves=self._stress_moves),  # type: ignore[arg-type]
            PORTFOLIO_STAGE: portfolio_handler(**made, stress_moves=self._stress_moves),  # type: ignore[arg-type]
        }
        if worker.send is not None:
            handlers[SEND_STAGE] = worker.send
        needed = read_by_send(self._table)
        halts: list[tuple[str, str | None]] = []
        unanswered: list[tuple[str, str]] = []
        for row in self._table.stages:
            if row.name not in needed or row.name == DATA_STAGE:
                # Data's result is copied, and a stage the send stage never reads changes nothing.
                continue
            handler = handlers.get(row.name)
            if handler is None:
                raise ReplayUnreadable(
                    f"the replay runs no {row.name}, which the send stage reads, so it cannot "
                    "run the decision again"
                )
            # The stages run one at a time, so each call `missing` gains while one runs is its own.
            before = len(brokers.missing)
            halts.append((row.name, _ran(storage, handler, row.name, at, report)))
            unanswered += [(row.name, call) for call in brokers.missing[before:]]
            report()
        return tuple(halts), tuple(unanswered)


def read_by_send(table: Table) -> frozenset[str]:
    """The send stage and every stage it reads, directly or through another."""
    rows = {row.name: row for row in table.stages}
    found: set[str] = set()
    waiting = [SEND_STAGE]
    while waiting:
        name = waiting.pop()
        if name in found or name not in rows:
            continue
        found.add(name)
        waiting.extend(rows[name].inputs)
    return frozenset(found)


def _ran(
    storage: Storage,
    handler: Callable[[Item, Progress], DecisionResult],
    name: str,
    at: datetime,
    report: Progress,
) -> str | None:
    """Run one stage at `at` and store its result, as the receive loop does, and give its halt."""
    try:
        # Every stage shares this thread, while a deployment runs each kind in its own process.
        # So a decimal context a bundle's model left changed rounds nothing in the next stage.
        with localcontext(Context()):
            result = handler(Item(at, name), report)
    except Halt as halt:
        return halt.reason
    except Exception as error:
        # A stage the receive loop would store a halt for. The replay's own halt names the
        # error's type alone, so it never reads as agreeing with the loop's.
        return f"{name} raised {type(error).__name__}"
    deployment, run = result.header.deployment, result.header.run
    try:
        storage.put_result(result_key(deployment, run, at, name), result)
    except Halt as halt:
        return halt.reason
    return result.halt.reason if result.halt is not None else None


class _Quiet:
    """The alarms of the replay's stages, which are kept and sent to nobody."""

    def __init__(self) -> None:
        self.alarms: list[Alarm] = []

    def alarm(self, alarm: Alarm) -> None:
        self.alarms.append(alarm)

    def heartbeat(self) -> None:
        pass


@dataclass
class _Bounded:
    """A folder store that refuses a write past `limit` bytes in all, and says it did.

    Each write counts its whole 4 KiB pages, a rewrite included, so the count
    never falls below what the mount holds. A folder of exactly `limit` bytes is
    allowed. `fault` keeps the first fault of the folder itself, such as a full
    mount, so the decision reads as not compared rather than as a stage's halt.
    `versions` holds the tag and the stored time `head` gives a key in place of
    the folder's own, which a new file never shares with the blob it stands for.
    """

    store: FolderStore
    limit: int
    used: int = 0
    past: bool = False
    fault: str | None = None
    versions: dict[str, tuple[str, datetime]] = field(default_factory=dict)

    def _count(self, key: str, data: bytes) -> None:
        pages = -(-len(data) // PAGE) * PAGE
        if self.used + pages > self.limit:
            self.past = True
            raise StoreUnavailable(key, "Full: the replay's folder is past its size")
        self.used += pages

    def _kept[T](self, call: Callable[[], T]) -> T:
        try:
            return call()
        except StoreUnavailable as error:
            if self.fault is None:
                self.fault = f"{error.key}: {type(error).__name__}"
            raise

    def create(self, key: str, data: bytes, sha256: str) -> str:
        self._count(key, data)
        return self._kept(lambda: self.store.create(key, data, sha256))

    def replace_if_match(self, key: str, data: bytes, sha256: str, etag: str) -> str:
        self._count(key, data)
        return self._kept(lambda: self.store.replace_if_match(key, data, sha256, etag))

    def get(self, key: str) -> bytes:
        return self._kept(lambda: self.store.get(key))

    def head(self, key: str) -> StoredBlob:
        found = self._kept(lambda: self.store.head(key))
        etag, stored_at = self.versions.get(key, (found.etag, found.stored_at))
        return replace(found, etag=etag, stored_at=stored_at)

    def list(self, prefix: str, after: str | None) -> Sequence[str]:
        return self._kept(lambda: self.store.list(prefix, after))

    def delete_if_match(self, key: str, etag: str) -> None:
        raise StoreUnavailable(key, "Refused: the replay deletes nothing")

    def announce(self, key: str) -> None:
        pass
