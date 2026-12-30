"""The execution worker's entry point, through the receive loop over a folder.

#145's acceptance 5 and 9 name the cases. The table declares a stand-in send row,
because the send stage is #146's. Every price and quantity is made up.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import boto3
import pytest
from botocore.config import Config

from ithildinruntime.adapters import FolderStore, HistoryClock, KeyUnreadable, PipeQueue, S3Store
from ithildinruntime.core import (
    BOOK_OUTPUT,
    CLOSE_STAGE,
    DATA_STAGE,
    RECOVER_STAGE,
    SEND_STAGE,
    SNAPSHOT_OUTPUT,
    BlobHeader,
    BlobRef,
    Book,
    DecisionResult,
    EventKind,
    Halt,
    HaltRecord,
    Mode,
    OrderState,
    OutputFile,
    Plan,
    PlanDecision,
    Retry,
    Route,
    Snapshot,
    StageKind,
    Storage,
    StoreUnavailable,
    cancel_cutoff,
    caps_key,
    decode_output,
    drill_faults_key,
    encode,
    encode_output,
    lone_leg_prefix,
    loss_stop_key,
    order_id,
    output_key,
    result_key,
    sha256_of,
    sim_account_key,
)
from ithildinruntime.core.broker_step import NO_SITE, site_step
from ithildinruntime.core.budget import instance_share
from ithildinruntime.execution.breaker import CANCEL_STEP
from ithildinruntime.execution.brokers.faults import EditCash, Faults
from ithildinruntime.execution.brokers.simulated import SimulatedBroker
from ithildinruntime.execution.lone_leg import LoneLegCheck
from ithildinruntime.journal import Journal, OpeningEntry, StopFiredEntry, record_of
from ithildinruntime.runtime import execution_worker
from ithildinruntime.runtime.data_worker import DATA_ROW
from ithildinruntime.runtime.execution_worker import CLOSE_ROW, RECOVER_ROW, ExecutionWorker
from ithildinruntime.runtime.loop import Item, ReceiveLoop, Stage, Table, routes
from ithildinruntime.runtime.units import INSTANCES
from tests.support import gates
from tests.support.order_world import Wired, caps_blob, order
from tests.support.queues import Alarms, SystemTimer, running
from tests.support.send_world import ONE
from tests.support.sim_world import ACCOUNT as SIM_ACCOUNT
from tests.support.sim_world import CASH, SimWorld, after, close_of
from tests.support.sim_world import DEPLOYMENT as SIM_DEPLOYMENT
from tests.test_lone_leg import AFTER as LONE_LEG_AFTER
from tests.test_lone_leg import config as lone_leg_config
from tests.test_lone_leg import first_fill, half_filled
from tests.test_risk import CHAN, MOVES

ACCOUNT, DEPLOYMENT, RELEASE = "bt-1", "ci", "sha256:release"
DAYS = [date(2026, 11, 2)]
while len(DAYS) < 5:
    DAYS.append(after(DAYS[-1]))
AT = [close_of(day) for day in DAYS[1:]]
RUN = f"{DAYS[1].isoformat()}_{DAYS[4].isoformat()}"
SEND_ROW = Stage(
    SEND_STAGE, StageKind.CAPTURING, inputs=(DATA_STAGE, RECOVER_STAGE), keeps_order=True
)
ROWS = (DATA_ROW, RECOVER_ROW, SEND_ROW, CLOSE_ROW)
STAGES = Table(stages=ROWS, strategies=(CHAN,))


def header(stage: str, at: datetime) -> BlobHeader:
    return BlobHeader(
        format=1,
        deployment=DEPLOYMENT,
        run=RUN,
        stage=stage,
        kind="capturing",
        decision_at=at,
        inputs={},
        release=RELEASE,
        config_hashes=STAGES.hashes_for(stage),
    )


def key(stage: str, n: int) -> str:
    return result_key(DEPLOYMENT, RUN, AT[n], stage)


@dataclass
class Case:
    """One deployment's folder, with data's results stored and the account opened."""

    root: Path
    decisions: int = 2
    alarms: Alarms = field(default_factory=Alarms)

    def __post_init__(self) -> None:
        self.pipes = self.root / "queues"
        self.folder = self.root / "store"
        self.queue = PipeQueue(self.pipes, "execution", wait_seconds=0.2)
        self.store = FolderStore(
            self.folder, bucket="folder", routes=routes(STAGES, DEPLOYMENT), pipes=self.pipes
        )
        # One that stores and announces nothing, as an event that is lost reads.
        self.silent = FolderStore(self.folder, bucket="folder")
        self.storage = self.storage_over(self.store)
        closes = {i: dict.fromkeys(DAYS, 100) for i in (gates.GLD, gates.USO)}
        self.world = SimWorld(closes)

    # How long a read the store refuses is tried again, on the machine's own clock.
    deadline = timedelta(seconds=2)

    def storage_over(self, store: FolderStore) -> Storage:
        return Storage(
            store,
            timer=SystemTimer(),
            pause=lambda s: None,
            retry=Retry(self.deadline, 0.05, 0.2),
            alerts=self.alarms,
            owner_step="the broker's site",
        )

    def opened(self) -> None:
        clock = HistoryClock(readings=None)
        clock.wait_until(close_of(DAYS[0]), lambda: None)  # type: ignore[arg-type]
        journal = Journal(self.silent, ACCOUNT, "a" * 32)
        journal.record(journal.view(), OpeningEntry(ACCOUNT, CASH), close_of(DAYS[0]))
        SimulatedBroker.open(self.silent, ACCOUNT, CASH)
        blob = caps_blob(self.world.caps, ACCOUNT)
        self.silent.create(caps_key(ACCOUNT), blob, sha256_of(blob))

    def data(self, n: int, store: FolderStore | None = None) -> None:
        head = header(DATA_STAGE, AT[n])
        made = self.world.snapshot(AT[n])
        blob = encode_output(Snapshot, OutputFile(head, (made,), False))
        ref = BlobRef(
            output_key(DEPLOYMENT, RUN, AT[n], DATA_STAGE, SNAPSHOT_OUTPUT), sha256_of(blob)
        )
        target = store or self.store
        target.create(ref.key, blob, ref.sha256)
        self.result(DecisionResult(head, (ref,), None), n, DATA_STAGE, target)

    def result(
        self, result: DecisionResult, n: int, stage: str, store: FolderStore | None = None
    ) -> None:
        blob = encode(result)
        (store or self.store).create(key(stage, n), blob, sha256_of(blob))

    def sent(self, n: int, store: FolderStore | None = None, halt: str | None = None) -> None:
        record = None if halt is None else HaltRecord(halt, None, (), (), ())
        self.result(DecisionResult(header(SEND_STAGE, AT[n]), (), record), n, SEND_STAGE, store)

    def worker(self, mode: object = Mode.BACKTEST, **changes: object) -> ExecutionWorker:
        given: dict[str, object] = {
            "mode": mode,
            "store": self.store,
            "storage": self.storage,
            "account": ACCOUNT,
            "clock": HistoryClock(readings=None),
            "alerts": self.alarms,
            "retry": Retry(timedelta(seconds=2), 0.05, 0.2),
            "pause": lambda s: None,
            "deployment": DEPLOYMENT,
            "run": RUN,
            "release": RELEASE,
            "table": STAGES,
            "stress_moves": MOVES,
            "measured": False,
            "wait": lambda: None,
        }
        return ExecutionWorker(**given | changes)  # type: ignore[arg-type]

    def loop(self, handlers: dict[str, Callable], table: Table = STAGES) -> ReceiveLoop:
        deciding = tuple(PlanDecision(at, (CHAN.name,)) for at in AT[: self.decisions])
        return ReceiveLoop(
            worker="execution-1",
            component="execution",
            table=table,
            plan=Plan(2, DEPLOYMENT, RUN, Mode.BACKTEST, RELEASE, deciding, ()),
            queue=self.queue,
            storage=self.storage,
            bucket="folder",
            handlers=handlers,  # type: ignore[arg-type]
            alerts=self.alarms,
            timer=SystemTimer(),
            beat=lambda: None,
            tick=0.05,
            stop_timeout=5.0,
        )

    def stored(self, stage: str, n: int) -> bool:
        return (self.folder / key(stage, n)).exists()

    def read(self, stage: str, n: int) -> DecisionResult:
        found = self.storage.read_result(key(stage, n), AT[n])
        assert found is not None
        return found


@pytest.fixture
def case(tmp_path: Path) -> Iterator[Case]:
    made = Case(tmp_path)
    yield made
    made.queue.close()


def send(item: Item, report: Callable[[], None]) -> DecisionResult:
    """A stand-in send stage, which sends nothing."""
    return DecisionResult(header(SEND_STAGE, item.decision_at), (), None)


def close(item: Item, report: Callable[[], None]) -> DecisionResult:
    """A stand-in read after the close, which reads nothing."""
    return DecisionResult(header(CLOSE_STAGE, item.decision_at), (), None)


# Acceptance 9: each mode


def test_9_a_backtest_over_a_folder_recovers_through_the_loop(case: Case, monkeypatch) -> None:
    built: list[tuple] = []

    def simulated(*args: object) -> SimulatedBroker:
        built.append(args)
        return SimulatedBroker(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(execution_worker, "SimulatedBroker", simulated)
    case.opened()
    worker = case.worker()
    assert set(worker.handlers) == {RECOVER_STAGE, SEND_STAGE, CLOSE_STAGE}
    case.data(0)
    case.data(1)
    with running({"execution": case.loop({**worker.handlers, SEND_STAGE: send})}) as started:
        assert started.wait_for(lambda: case.stored(CLOSE_STAGE, 1), 20)
    for n in (0, 1):
        result = case.read(RECOVER_STAGE, n)
        assert result.halt is None, result.halt
        # The read after each session's close, which the next recover follows.
        closed = case.read(CLOSE_STAGE, n)
        assert closed.halt is None, closed.halt
        (ref,) = [r for r in result.outputs if r.key.endswith(f"/{BOOK_OUTPUT}.json")]
        blob = (case.folder / ref.key).read_bytes()
        (book,) = decode_output(blob, Book).entries
        assert (book.cash, dict(book.positions_by_strategy)) == (CASH, {})
    assert case.alarms.reasons == []
    # One broker for each read of a decision, recover's and the read after the close, over the
    # one log, at the decision's prices, with no fault.
    assert len(built) == 4
    log, clock, prices, faults, budget = built[0]
    assert all(made[0] is log for made in built) and log.account == ACCOUNT
    # A backtest's brokers draw on no request budget, whose wait would run in real time.
    assert worker.budget is None and all(made[4] is None for made in built)
    assert [made[2].decision_at for made in built] == [AT[0], AT[0], AT[1], AT[1]]
    assert all(made[3] == Faults() for made in built)
    assert isinstance(clock, HistoryClock) and faults.events == faults.reads == faults.orders == {}


@pytest.mark.parametrize("call", ["list", "get"])
def test_a_dropped_read_of_the_simulators_log_halts_no_recover(
    case: Case, call: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """#988: after a restart recover reads the whole log, and one closed connection halted it."""
    # The 20 seconds a worker has, so a stalled machine does not end the tries.
    case.deadline = timedelta(seconds=20)
    case.opened()
    folder = sim_account_key(ACCOUNT, 1).rpartition("/")[0] + "/"
    dropped: list[str] = []
    real = getattr(case.store, call)

    def dropping(key: str, *rest: object) -> object:
        if key.startswith(folder) and not dropped:
            dropped.append(key)
            raise StoreUnavailable(key, "no answer: ConnectionClosedError")
        return real(key, *rest)

    setattr(case.store, call, dropping)
    worker = case.worker()
    case.data(0)
    with running({"execution": case.loop({**worker.handlers, SEND_STAGE: send})}) as started:
        assert started.wait_for(lambda: case.stored(CLOSE_STAGE, 0), 20)
    assert len(dropped) == 1
    for stage in (RECOVER_STAGE, CLOSE_STAGE):
        result = case.read(stage, 0)
        assert result.halt is None, result.halt
    assert case.alarms.reasons == []
    said = [line for line in capsys.readouterr().err.splitlines() if "did not answer" in line]
    assert len(said) == 1, said
    assert said[0].startswith(f"ithildin-execution: S3 did not answer a read of {dropped[0]}")


def s3_store() -> S3Store:
    """A store in S3 that nothing here calls."""
    client = boto3.client(
        "s3",
        region_name="us-east-1",
        aws_access_key_id="emulator",
        aws_secret_access_key="emulator",
        config=Config(retries={"total_max_attempts": 1}),
    )
    return S3Store(client, "no-bucket")


# The fault a shadow run is handed through the constructor, which only a backtest takes.
DRILLED = Faults(events={1: EditCash(Decimal(5))})

MODES = {
    # Each names the parts still open. A part that closes is taken out here and in the reason.
    "shadow handed a fault": (
        Mode.SHADOW,
        "no broker is built on shadow for a run handed faults, which only a backtest takes. A "
        "drill on shadow reads them from the run's own blob",
    ),
    "paper with no reader of its key": (
        Mode.PAPER,
        "no broker is built on paper: the run has no reader of its broker key",
    ),
    "live": (
        Mode.LIVE,
        "no broker is built on live, which only the owner switches an account to",
    ),
    "unknown": (
        "sandbox",
        "no broker is built: the mode is none of backtest, shadow, paper and live",
    ),
    "no mode": (
        None,
        "no broker is built: the mode is none of backtest, shadow, paper and live",
    ),
    "a backtest over s3": (
        Mode.BACKTEST,
        "no broker is built for a backtest over any store but a folder, since nothing its account "
        "stores elsewhere can be deleted",
    ),
    "a backtest over another store": (
        Mode.BACKTEST,
        "no broker is built for a backtest over any store but a folder, since nothing its account "
        "stores elsewhere can be deleted",
    ),
}


@pytest.mark.parametrize("name", MODES)
def test_9_every_other_mode_halts_each_decision_and_builds_no_broker(
    case: Case, monkeypatch, name: str
) -> None:
    mode, reason = MODES[name]

    def built(*args: object) -> object:
        raise AssertionError("a broker was built")

    monkeypatch.setattr(execution_worker, "SimulatedBroker", built)
    monkeypatch.setattr(execution_worker.SimulatedAccount, "load", built)
    case.opened()
    stores = {"a backtest over s3": s3_store, "a backtest over another store": Wired}
    changes: dict[str, object] = {"store": stores[name]()} if name in stores else {}
    if name == "shadow handed a fault":
        changes["faults"] = DRILLED
    worker = case.worker(mode, **changes)
    assert isinstance(worker._brokers, Halt) and worker._brokers.reason == reason
    case.data(0)
    case.data(1)
    with running({"execution": case.loop({**worker.handlers, SEND_STAGE: send})}) as started:
        assert started.wait_for(lambda: case.stored(SEND_STAGE, 1), 20)
    for n in (0, 1):
        result = case.read(RECOVER_STAGE, n)
        assert result.halt is not None and result.halt.reason == reason
        assert (result.outputs, dict(result.header.inputs)) == ((), {})
    # Nothing was journaled, and no page of the loop's own went out.
    assert case.alarms.reasons == []
    assert [p.name for p in (case.folder / "journal" / ACCOUNT).iterdir()] == ["000000000001.json"]


def test_9_shadow_trades_through_the_simulated_broker_over_a_store_that_is_not_a_folder() -> None:
    """A shadow decision's order goes through the gate, is journaled first, and fills.

    Shadow's run is one session, so the fill lands at the next session's run,
    which builds its broker afresh over the same log, as shadow's next process does.
    """
    days = [DAYS[0], DAYS[1], DAYS[2]]
    world = SimWorld({gates.GLD: dict.fromkeys(days, 100)})
    assert not isinstance(world.store, FolderStore)

    def built() -> Callable[[datetime], object]:
        made = execution_worker._brokers(
            Mode.SHADOW,
            world.store,  # type: ignore[arg-type]
            world.storage(),
            SIM_ACCOUNT,
            world.clock,  # type: ignore[arg-type]
            SIM_DEPLOYMENT,
            world.run,
            Faults(),
        )
        assert not isinstance(made, Halt), made
        return made

    first = close_of(DAYS[1]) - timedelta(minutes=20)
    (buy,) = world.decide(first, world.orders(first, [(5, gates.GLD)]))
    assert world.send(buy, broker=built()(first)) is OrderState.ACKNOWLEDGED
    # The intent is journaled before the order is sent, and the gate approved it between.
    kinds = [type(record_of(e)).__name__ for e in Journal(world.store, SIM_ACCOUNT).read()][-4:]
    assert kinds == ["IntentEntry", "VerdictEntry", "SendingEntry", "AckEntry"], kinds
    # The next session's run reads the close the first one could not, and the order fills.
    second = close_of(DAYS[2]) - timedelta(minutes=20)
    world.decide(second, recover=False)
    found = world.path(built()(second)).fills(first - timedelta(days=1)).fills
    assert [(f.client_order_id, f.qty, f.price) for f in found] == [
        (buy.client_order_id, Decimal(5), Decimal(100))
    ]
    world.recover()
    assert world.view().orders[buy.client_order_id].state is OrderState.FILLED
    assert world.blobs()


# Paper's broker, built under the key read at each build of the broker (#153).

KEY = json.dumps({"key_id": "PKTESTKEYID0000000000", "secret_key": "the-test-secret-value"})


def test_9_paper_handed_a_fault_builds_no_broker(case: Case) -> None:
    worker = case.worker(Mode.PAPER, faults=DRILLED, key=lambda: KEY)
    assert isinstance(worker._brokers, Halt)
    assert worker._brokers.reason.startswith("no broker is built on paper for a run handed faults")


def test_9_paper_builds_alpacas_adapter_at_its_fixed_url_reading_the_key_each_time(
    case: Case, monkeypatch
) -> None:
    built: list[tuple[object, ...]] = []
    budgets: list[object] = []
    reads: list[int] = []

    def adapter(*args: object, budget: object) -> object:
        built.append(args)
        budgets.append(budget)
        return object()

    def key() -> str:
        reads.append(1)
        return KEY

    monkeypatch.setattr(execution_worker, "AlpacaBroker", adapter)
    case.opened()
    worker = case.worker(Mode.PAPER, key=key)
    assert not isinstance(worker._brokers, Halt)
    worker._brokers(AT[0])
    worker._brokers(AT[1])
    assert len(reads) == 2
    alias, key_id, secret, url, clock = built[0]
    assert (alias, key_id, secret) == (ACCOUNT, "PKTESTKEYID0000000000", "the-test-secret-value")
    assert url == execution_worker.PAPER_URL == "https://paper-api.alpaca.markets"
    # The adapter stamps each answer with the worker's own clock, and draws on its one budget.
    assert clock is worker.account._clock
    assert worker.budget is not None
    assert budgets == [worker.budget, worker.budget]
    # Its share follows the VM's execution count where the settings name one (#726).
    assert worker.budget.share == instance_share(len(INSTANCES))
    three = case.worker(Mode.PAPER, key=key, executions=3)
    assert three.budget is not None and three.budget.share == instance_share(3)
    assert case.alarms.reasons == []


def test_9_a_suite_runs_paper_broker_asks_for_the_page_it_is_given(monkeypatch) -> None:
    """A contract-suite run measures Alpaca's paging with pages smaller than the account holds."""
    built: list[dict[str, object]] = []

    def adapter(*args: object, **pages: object) -> object:
        built.append(pages)
        return object()

    monkeypatch.setattr(execution_worker, "AlpacaBroker", adapter)
    clock = HistoryClock(readings=None)
    for page in (None, 2):
        execution_worker.paper_brokers(ACCOUNT, clock, lambda: KEY, lambda alarm: None, page)(AT[0])
    assert built == [{"budget": None}, {"order_page": 2, "record_page": 2, "budget": None}]


@pytest.mark.parametrize(
    ("read", "code"),
    [
        ("raise", "AccessDeniedException"),
        ("the-test-secret-value", "NotTheKeysForm"),
        (json.dumps({"key_id": "PKTEST", "secret": "the-test-secret-value"}), "NotTheKeysForm"),
        (json.dumps({"key_id": "", "secret_key": "the-test-secret-value"}), "NotTheKeysForm"),
        (json.dumps({"key_id": "PKTEST", "secret_key": ""}), "NotTheKeysForm"),
        (json.dumps({"key_id": 7, "secret_key": "the-test-secret-value"}), "NotTheKeysForm"),
        (json.dumps({"key_id": "PKTEST", "secret_key": ["the-test-secret"]}), "NotTheKeysForm"),
        (
            json.dumps({"key_id": "PKTEST", "secret_key": "the-test-secret-value", "x": "1"}),
            "NotTheKeysForm",
        ),
        ('{"key_id": "PKTEST", "secret_key": "the-test-secret-value"', "NotTheKeysForm"),
        ("other", "RuntimeError"),
    ],
)
def test_9_a_key_that_cannot_be_read_halts_the_decision_and_pages_its_code_alone(
    case: Case, read: str, code: str
) -> None:
    def key() -> str:
        if read == "raise":
            raise KeyUnreadable("AccessDeniedException")
        if read == "other":
            raise RuntimeError("arn:aws:ssm:us-east-1:123456789012:parameter/the-test-secret-value")
        return read

    case.opened()
    worker = case.worker(Mode.PAPER, key=key)
    with pytest.raises(Halt) as halted:
        worker._brokers(AT[0])
    assert halted.value.reason.startswith(f"the broker key cannot be read ({code})")
    (alarm,) = case.alarms.alarms
    assert alarm.row == "The broker key cannot be read"
    assert alarm.reason.endswith(halted.value.reason)
    for said in (halted.value.reason, alarm.reason, alarm.cause):
        assert "the-test-secret-value" not in said and "123456789012" not in said
    # Raised after its handlers, so no error that holds the key is chained.
    assert halted.value.__cause__ is None and halted.value.__context__ is None
    # A key that cannot be read is a failed call of the broker, which its breaker counts.
    assert worker.breakers is not None
    assert worker.breakers.broker.failures() == "the broker key's read failed"


def test_9_the_workers_storage_counts_into_its_store_breaker(case: Case) -> None:
    """The worker hands its storage the store breaker's count."""
    worker = case.worker(Mode.SHADOW)
    assert worker.breakers is not None
    for _ in range(3):
        worker.storage._count("made up")  # type: ignore[attr-defined]
    assert worker.breakers.store.open


@pytest.mark.parametrize("mode", [Mode.SHADOW, Mode.PAPER])
def test_9_a_replays_worker_builds_no_breakers(case: Case, mode: Mode) -> None:
    """A replay hands in stored answers, so its worker builds no breaker and counts nothing."""
    from ithildinruntime.execution.breaker import _Counted
    from ithildinruntime.runtime.execution_worker import StoredAnswers, StoredBrokers

    stored = StoredBrokers(StoredAnswers(ACCOUNT, (), ()), HistoryClock(readings=None))
    worker = case.worker(mode, brokers=stored)
    assert worker.breakers is None and worker.budget is None
    assert worker.storage._count is None  # type: ignore[attr-defined]
    # Nor does a breaker reach its account's store calls, its stages' broker or its switch's.
    assert worker.account._held().breakers is None
    assert not isinstance(worker._brokers, _Counted)
    assert not isinstance(worker.switch._brokers, _Counted)


@pytest.mark.parametrize("mode", [Mode.SHADOW, Mode.PAPER])
def test_659_the_worker_hands_its_account_the_login_its_pulls_name_and_a_replay_none(
    case: Case,
    mode: Mode,
) -> None:
    """Only a worker given STS's caller pulls the kill switch, and a replay pulls nothing."""
    from ithildinruntime.runtime.execution_worker import StoredAnswers, StoredBrokers

    def caller() -> str:
        return "arn:aws:sts::000000000000:assumed-role/stand-in/session"

    assert case.worker(Mode.PAPER, caller=caller).account._held().pulls is not None
    assert case.worker(Mode.PAPER).account._held().pulls is None
    stored = StoredBrokers(StoredAnswers(ACCOUNT, (), ()), HistoryClock(readings=None))
    replay = case.worker(mode, brokers=stored, caller=caller)
    assert replay.account._held().pulls is None


@pytest.mark.parametrize("mode", list(Mode))
def test_659_only_paper_and_live_hold_a_configuration_the_account_check_reads(mode: Mode) -> None:
    holds = execution_worker._holds_settings(mode)
    assert holds is (mode in (Mode.PAPER, Mode.LIVE))


@pytest.mark.parametrize("mode", list(Mode))
def test_786_only_papers_caps_may_leave_the_whitelist_unread(case: Case, mode: Mode) -> None:
    assert execution_worker._may_skip_whitelist(mode) is (mode is Mode.PAPER)
    if mode in (Mode.SHADOW, Mode.PAPER, Mode.LIVE):
        worker = case.worker(mode)
        assert worker.recover._may_skip_whitelist is (mode is Mode.PAPER)
        assert worker.close is not None
        assert worker.close._may_skip_whitelist is (mode is Mode.PAPER)


@pytest.mark.parametrize("which", ["broker", "store"])
def test_9_the_workers_account_refuses_a_decision_while_its_breaker_is_open(
    case: Case, which: str
) -> None:
    """The worker hands its account its own breakers, so recover refuses through them."""
    case.opened()
    worker = case.worker(Mode.SHADOW)
    assert worker.breakers is not None
    case.data(0, case.silent)
    breaker = getattr(worker.breakers, which)
    for n in range(3):
        breaker.record(f"made-up failure {n}")
    result = worker.recover(Item(AT[0], RECOVER_STAGE), _Quiet())
    assert result.halt is not None and f"the {which} breaker is open" in result.halt.reason


@pytest.mark.parametrize("mode", [Mode.SHADOW, Mode.PAPER])
def test_9_the_workers_breakers_page_the_modes_own_steps(case: Case, mode: Mode) -> None:
    """Each page gives the storage's owner step, and the unstored hold's the cancel the mode has."""
    worker = case.worker(mode, key=lambda: KEY)
    assert worker.breakers is not None
    for breaker in (worker.breakers.broker, worker.breakers.store):
        for n in range(3):
            breaker.record(f"made-up failure {n}")
    pages = {a.cause: a.reason for a in case.alarms.alarms if "breaker is open" in a.reason}
    assert len(pages) == 2, pages
    (broker,) = [r for r in pages.values() if "the broker breaker is open" in r]
    (store,) = [r for r in pages.values() if "the store breaker is open" in r]
    for page in (broker, store):
        assert page.endswith(f"The owner's step: {worker.storage.owner_step}")
    # The cancel the mode has reaches the step of a hold S3 did not store, and on shadow, whose
    # broker has no site, no cancel at a broker does.
    step = worker.breakers._store_step()
    if mode is Mode.SHADOW:
        assert NO_SITE not in step and "so none is sent. Once" in step
    else:
        assert f"so none is sent: {site_step(mode, CANCEL_STEP)}. " in step


def test_9_a_key_that_is_not_json_chains_no_error_that_holds_it() -> None:
    """The decode error holds the whole value, so the parse raises after its handler."""
    with pytest.raises(execution_worker._KeyForm) as raised:
        execution_worker._key_parts('{"key_id": "PKTEST", "secret_key": "the-test-secret-value"')
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_9_a_fault_building_alpacas_adapter_is_not_paged_as_the_key(
    case: Case, monkeypatch
) -> None:
    """It rises as its own error, which the loop pages and stores as the decision's halt."""

    def adapter(*args: object, **kwargs: object) -> object:
        raise ValueError("the SDK refused its settings")

    monkeypatch.setattr(execution_worker, "AlpacaBroker", adapter)
    case.opened()
    worker = case.worker(Mode.PAPER, key=lambda: KEY)
    with pytest.raises(ValueError, match="refused its settings"):
        worker._brokers(AT[0])
    assert case.alarms.alarms == []


def test_9_a_pulled_switch_on_paper_cancels_nothing_while_the_key_fails_and_runs_once_it_reads(
    case: Case, monkeypatch
) -> None:
    """A pass that cannot read the key builds no broker, halts naming the console, and pages.

    The next pass reads the key again, so a failed read is never cached and a
    pulled switch is not left inert (#153).
    """
    from ithildinruntime.core import kill_switch_key
    from ithildinruntime.execution.brokers.alpaca import AlpacaBroker
    from tests.test_alpaca import Reply, Script

    reads: list[int] = []

    def key() -> str:
        reads.append(1)
        if len(reads) == 1:
            raise KeyUnreadable("ThrottlingException")
        return KEY

    scripts: list[Script] = []

    def adapter(alias, key_id, secret, url, clock, budget):  # type: ignore[no-untyped-def]
        scripts.append(Script(*[Reply(200, b"[]")] * 6))
        return AlpacaBroker(alias, key_id, secret, url, clock, transport=scripts[-1], budget=budget)

    monkeypatch.setattr(execution_worker, "AlpacaBroker", adapter)
    case.opened()
    worker = case.worker(Mode.PAPER, key=key, decisions=tuple(AT[:2]))
    worker.switch._clock.wait_until(AT[0], lambda: None)
    pulled = b'{"pulled": "drill"}'
    case.store.create(kill_switch_key(ACCOUNT), pulled, sha256_of(pulled))
    with pytest.raises(Halt) as first:
        worker.switch(lambda: None)
    assert first.value.reason.startswith("the broker key cannot be read (ThrottlingException)")
    assert "the broker's own site" in first.value.reason
    assert scripts == []
    (alarm,) = case.alarms.alarms
    assert alarm.row == "The broker key cannot be read"
    assert worker.switch(lambda: None) is True
    assert len(reads) == 2
    assert [asked["method"] for asked in scripts[0].asked][:1] == ["GET"]


def test_9_two_starts_of_one_run_draw_two_writers(case: Case) -> None:
    case.opened()
    writers = []
    for _ in range(2):
        worker = case.worker()
        journals = worker.account._shared.journal._writer
        log = worker._brokers(AT[0]).inner._log  # type: ignore[operator]
        writers += [journals, log.writer]
    assert len(set(writers)) == 4
    for writer in writers:
        assert len(writer) == 32 and set(writer) <= set("0123456789abcdef")
        assert DEPLOYMENT not in writer and ACCOUNT not in writer


@pytest.mark.parametrize("measured", [True, False])
def test_the_worker_hands_its_account_whether_it_measures_and_its_send_stage_the_wait(
    case: Case, measured: bool
) -> None:
    """`measured` reaches the paths' `Shared`, and the wait reaches the send stage."""
    case.opened()
    waits: list[str] = []
    worker = case.worker(measured=measured, wait=lambda: waits.append("waited"))
    assert worker.account._shared.measured is measured  # type: ignore[union-attr]
    assert worker.send is not None
    worker.send._wait()
    assert waits == ["waited"]


def test_the_worker_hands_its_send_stage_and_its_lease_the_runner_and_the_stop_records(
    case: Case, tmp_path: Path
) -> None:
    """The deployed send stage waits on a live runner only where these reach it."""
    case.opened()
    stops = tmp_path / "stops"
    ended = tmp_path / "ended"
    worker = case.worker(runner=ONE, stops=stops, ended=ended)
    assert worker.send is not None
    assert (worker.send._runner, worker.send._stops) == (ONE, stops)
    # Without the host's list neither takes over a stage an ended VM claimed.
    assert worker.send._ended_file == worker.start._ended_file == ended and worker.start.watches
    # Its start gets them too, with the strategies, so the start can take a gone runner's stage
    # over.
    assert (worker.start._runner, worker.start._stops) == (ONE, stops)
    assert worker.start._strategies is not None and worker.start._trading
    holder = worker.account._shared.holder  # type: ignore[union-attr]
    assert (holder.vm, holder.boot, holder.container, holder.restart_count) == (
        ONE.vm,
        ONE.boot,
        ONE.container,
        ONE.restart_count,
    )


@pytest.mark.parametrize("mode", [Mode.BACKTEST, Mode.PAPER, Mode.SHADOW])
def test_the_worker_hands_its_account_the_mode_that_sets_a_pages_step_at_the_broker(
    case: Case, mode: Mode
) -> None:
    """Shadow's simulated broker has no site, so its account names `NO_SITE` for a step there."""
    case.opened()
    step = "Cancel each order still open in the account at the broker's own site"
    worker = case.worker(mode)
    if mode is Mode.SHADOW:
        assert worker.account.site(step) == NO_SITE[0].upper() + NO_SITE[1:]
    else:
        assert worker.account.site(step) == step


class _Loop:
    """A loop that has started, and whose `run` waits until a test's own end."""

    def __init__(self, until: Callable[[], bool]) -> None:
        self._until = until

    def wait_started(self, seconds: float) -> bool:
        return True

    def run(self) -> None:
        end = time.monotonic() + 10
        while not self._until() and time.monotonic() < end:
            time.sleep(0.01)


def test_the_worker_runs_the_lone_leg_check_on_its_own_run_and_a_backtest_runs_none(
    case: Case,
) -> None:
    """Its thread pages the pair the journal holds, and stores its record under the run."""
    case.opened()
    for mode, kind in ((Mode.SHADOW, True), (Mode.PAPER, True), (Mode.BACKTEST, False)):
        assert isinstance(case.worker(mode)._lone_leg, LoneLegCheck) is kind
    world = half_filled()
    world.clock.at = first_fill(world) + LONE_LEG_AFTER
    paged = len(world.alarms.alarms)
    timed, untimed = lone_leg_config(), lone_leg_config("", name="untimed")
    worker = case.worker(
        Mode.SHADOW,
        account=SIM_ACCOUNT,
        deployment=SIM_DEPLOYMENT,
        run=world.run,
        store=world.store,
        storage=world.storage(),
        clock=world.clock,
        alerts=world.alarms,
        table=Table(stages=ROWS, strategies=(timed, untimed)),
        decisions=(world.at,),
    )
    # The other two threads have nothing to do here.
    worker._start = worker._sync = lambda *_: None  # type: ignore[method-assign]
    prefix = lone_leg_prefix(SIM_DEPLOYMENT, world.run)
    worker.run(_Loop(lambda: any(k.startswith(prefix) for k in world.store.blobs)))  # type: ignore[arg-type]
    causes = [a.cause.partition(":")[0] for a in world.alarms.alarms[paged:]]
    assert causes == ["execution.lone-leg-untimed", "execution.lone-leg-stands"]
    assert [k for k in world.store.blobs if k.startswith(prefix)]


def test_the_lone_leg_check_waits_for_the_loop_and_stops_with_the_process(case: Case) -> None:
    case.opened()
    worker = case.worker(Mode.SHADOW)
    ran = list[Callable[[float], bool]]()

    class _Check:
        def run(self, wait: Callable[[float], bool]) -> None:
            ran.append(wait)

    worker._lone_leg = _Check()  # type: ignore[assignment]
    ending, asked = threading.Event(), list[float]()

    class _Slow:
        def wait_started(self, seconds: float) -> bool:
            asked.append(seconds)
            assert ran == []
            return len(asked) == 3

    worker._lone_legs(_Slow(), ending)  # type: ignore[arg-type]
    (wait,) = ran
    assert len(asked) == 3 and not wait(0)
    # A process that ends before its loop started runs no check.
    asked.clear()
    ran.clear()
    ending.set()
    assert wait(0)
    worker._lone_legs(_Slow(), ending)  # type: ignore[arg-type]
    assert (len(asked), ran) == (1, [])


def test_the_shadow_worker_hands_only_its_kill_switch_a_builder_no_drill_blob_halts(
    case: Case,
) -> None:
    """#326: a faults blob shadow cannot take halts each decision and never stops a cancel."""
    case.opened()
    worker = case.worker(Mode.SHADOW)
    assert worker.close is not None
    # This table's send row is a stand-in, so the worker hands send its halt here.
    # Each builder is counted by the broker's breaker, #511's, around shadow's own.
    for stage in (worker.recover, worker.close):
        inner = stage._brokers.inner
        assert isinstance(inner, execution_worker._Shadow) and inner._strict
    built = worker.switch._brokers
    assert isinstance(built.inner, execution_worker._Shadow) and not built.inner._strict
    # The sync thread reads with the kill switch's builder, so a bad blob halts none of its passes.
    assert worker.sync._brokers is built
    key = drill_faults_key(DEPLOYMENT, RUN)
    case.store.create(key, b"{", sha256_of(b"{"))
    with pytest.raises(Halt, match=f"^{key} holds no drill"):
        worker.recover._brokers.drilled(AT[0])
    broker, ref = built.drilled(AT[0])
    assert ref is None and broker.inner._faults == Faults()


def test_recover_and_the_read_after_the_close_name_a_drill_blob_in_their_results(
    case: Case, monkeypatch
) -> None:
    """#326: each decision a faults blob shaped names it, through `broker_at`, in its headers.

    The backtest's builder stands in for shadow's, behind the faults blob's reader.
    """
    real = execution_worker._brokers

    def drilled(mode, store, storage, account, clock, deployment, run, faults, **kw):  # type: ignore[no-untyped-def]
        built = real(mode, store, storage, account, clock, deployment, run, faults, **kw)
        return execution_worker._Shadow(
            lambda at, given: built(at), storage, drill_faults_key(deployment, run)
        )

    monkeypatch.setattr(execution_worker, "_brokers", drilled)
    case.opened()
    worker = case.worker()
    data = json.dumps(
        {
            "format": 1,
            "cancels": {
                order_id(CHAN.name, AT[0], 1): {
                    "fault": "lose_confirmation",
                    "until": cancel_cutoff(AT[0]).strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
            },
        }
    ).encode()
    ref = BlobRef(drill_faults_key(DEPLOYMENT, RUN), sha256_of(data))
    case.store.create(ref.key, data, ref.sha256)
    case.data(0)
    with running({"execution": case.loop({**worker.handlers, SEND_STAGE: send})}) as started:
        assert started.wait_for(lambda: case.stored(CLOSE_STAGE, 0), 20)
    for stage in (RECOVER_STAGE, CLOSE_STAGE):
        result = case.read(stage, 0)
        assert result.halt is None, result.halt
        assert result.header.inputs[ref.key] == ref.sha256


def test_9_no_account_has_a_default() -> None:
    with pytest.raises(TypeError, match="account"):
        ExecutionWorker(mode=Mode.BACKTEST)  # type: ignore[call-arg]


@pytest.mark.parametrize("account", ["", "a/b", ".."])
def test_9_an_alias_that_names_no_account_halts_each_decision_and_not_the_start(
    case: Case, account: str
) -> None:
    worker = case.worker(account=account)
    case.data(0, case.silent)
    result = worker.recover(Item(AT[0], RECOVER_STAGE), _Quiet())
    assert result.halt is not None and "is no alias a journal is kept under" in result.halt.reason


@pytest.mark.parametrize("account", ["", "a/b", ".."])
def test_9_an_alias_that_names_no_account_keeps_the_halt_that_came_first(
    case: Case, account: str
) -> None:
    """The pull before a halt adds nothing where no journal is kept, so data's halt stands."""
    worker = case.worker(account=account)
    result = worker.recover(Item(AT[0], RECOVER_STAGE), _Quiet())
    assert result.halt is not None
    assert "is no alias a journal is kept under" not in result.halt.reason, result.halt.reason


def test_9_stress_records_that_cannot_be_read_stop_no_start(case: Case, tmp_path: Path) -> None:
    """The gate halts each order on them. Recover reads none."""
    case.opened()
    worker = case.worker(stress_moves=tmp_path / "none.toml")
    case.data(0, case.silent)
    assert worker.recover(Item(AT[0], RECOVER_STAGE), _Quiet()).halt is None


class _Quiet:
    def __call__(self) -> None:
        pass

    def wait_for_stop(self, timeout: float) -> bool:
        raise AssertionError("a history clock waits for nothing")

    def stopping(self) -> bool:
        return False


# The end of the loop


class Looped:
    """A loop that ends as a test says."""

    def __init__(self, error: BaseException | None = None) -> None:
        self.error = error
        self.ran = 0

    def run(self) -> None:
        self.ran += 1
        if self.error is not None:
            raise self.error

    def wait_started(self, timeout: float | None = None) -> bool:
        return self.ran > 0


def owing(case: Case, refuse: bool) -> tuple[ExecutionWorker, Wired, list[str]]:
    """A worker that holds an answer its journal has not taken, over a store in memory.

    The third value is the list of what the account's alarms said.
    """
    store = Wired()
    worker = case.worker(store=store)
    planner = SimWorld({i: dict.fromkeys(DAYS, 100) for i in (gates.GLD, gates.USO)}, store=store)
    (made,) = planner.decide(AT[0], (order(1, 5, gates.GLD, at=AT[0]),))
    refused = f"journal/{planner.planner._account}/{len(planner_rows(store)) + 4:012d}.json"
    store.refuse(("create", refused))
    with pytest.raises(Halt, match="did not take the ack"):
        planner.send(made)
    assert planner.account.unstored()
    # The process under test holds it, and its account is the one that sent.
    worker.account = planner.account
    if not refuse:
        store.before = lambda n, op, key: None
    planner.alarms.sent.clear()
    planner.alarms.alarms.clear()
    case.raised = planner.alarms.alarms  # type: ignore[attr-defined]
    return worker, store, planner.alarms.sent


def planner_rows(store: Wired) -> list[str]:
    return [k for k in store.blobs if k.startswith("journal/")]


ACK = "the ack of ith-chan-20261103T210000Z-01, which was sent"
STEP = "The owner's step: the broker's site"


@pytest.mark.parametrize("error", [None, RuntimeError("the loop failed")])
def test_10_an_answer_still_owed_is_stored_once_the_loop_ends(case: Case, error) -> None:
    worker, store, said = owing(case, refuse=False)
    loop = Looped(error)
    if error is None:
        worker.run(loop)  # type: ignore[arg-type]
    else:
        with pytest.raises(RuntimeError, match="the loop failed"):
            worker.run(loop)  # type: ignore[arg-type]
    assert loop.ran == 1 and worker.account.unstored() == ()
    (held,) = Journal(store, "sim-1").view().live.values()
    assert held.state is OrderState.ACKNOWLEDGED
    # It paged ahead of the tries, which can outlast the host's stop, naming what it owed.
    (first,) = said
    assert (
        first.startswith(f"account sim-1: the process is ending before the journal holds {ACK}")
        and STEP in first
    )


@pytest.mark.parametrize("error", [None, RuntimeError("the loop failed")])
def test_10_an_answer_that_is_lost_with_the_process_alarms_and_ends_it_with_an_error(
    case: Case, error
) -> None:
    worker, _, said = owing(case, refuse=True)
    with pytest.raises(Halt, match="the process ends and the journal was not given") as raised:
        worker.run(Looped(error))  # type: ignore[arg-type]
    assert ACK in raised.value.reason
    assert len(said) == 2 and said[1] == f"account sim-1: {raised.value.reason}. {STEP}"
    # The page before the last tries and the one after them are two causes, so neither holds
    # the other back as a repeat.
    causes = [a.cause for a in case.raised]  # type: ignore[attr-defined]
    assert causes == ["execution.process-ending:sim-1", "execution.process-ends:sim-1"]
    # What the loop ended with is in the error's context, for the host's restart record.
    assert (raised.value.__context__ is error) if error else True


def test_10_an_alarm_the_channel_will_not_take_is_named_as_the_process_ends(case: Case) -> None:
    worker, _, _ = owing(case, refuse=False)
    worker.account._shared.alerts._alerts.error = RuntimeError("PKFAKEKEY")  # type: ignore[union-attr]
    with pytest.raises(Halt, match="was not sent") as raised:
        worker.run(Looped())  # type: ignore[arg-type]
    assert raised.value.reason.startswith("the process ends and the alarm 'the process is ending")
    assert raised.value.reason.endswith("was not sent")
    assert "PKFAKEKEY" not in raised.value.reason


def test_10_an_answer_and_its_alarm_both_lost_are_named_as_the_process_ends(case: Case) -> None:
    worker, _, _ = owing(case, refuse=True)
    worker.account._shared.alerts._alerts.error = RuntimeError("PKFAKEKEY")  # type: ignore[union-attr]
    with pytest.raises(Halt) as raised:
        worker.run(Looped())  # type: ignore[arg-type]
    said = raised.value.reason
    assert f"the journal was not given {ACK}" in said
    assert "the alarm 'the process is ending before the journal holds" in said
    assert "the alarm 'the process ends and the journal was not given" in said
    assert "PKFAKEKEY" not in said


def test_10_a_last_settle_that_fails_with_nothing_owed_ends_with_an_error(case: Case) -> None:
    worker = case.worker()

    def broken(report: Callable[[], None], **_: object) -> None:
        raise RuntimeError("PKFAKEKEY")

    worker.account.settle = broken  # type: ignore[method-assign]
    with pytest.raises(Halt) as raised:
        worker.run(Looped())  # type: ignore[arg-type]
    said = "the process ends and its last settle failed: RuntimeError. The owner's step: "
    assert raised.value.reason == f"{said}the broker's site"
    assert case.alarms.reasons == [f"account {ACCOUNT}: {raised.value.reason}"]


def test_10_a_failed_last_settle_whose_alarm_is_refused_says_so(case: Case) -> None:
    worker = case.worker()

    def broken(report: Callable[[], None], **_: object) -> None:
        raise RuntimeError("PKFAKEKEY")

    def refused(reason: str) -> None:
        raise RuntimeError("PKFAKEKEY")

    worker.account.settle = broken  # type: ignore[method-assign]
    case.alarms.alarm = refused  # type: ignore[method-assign]
    with pytest.raises(Halt) as raised:
        worker.run(Looped())  # type: ignore[arg-type]
    said = "the process ends and its last settle failed: RuntimeError. The owner's step: "
    assert raised.value.reason == f"{said}the broker's site. The alarm that says so was not sent"


def test_10_an_error_that_is_no_halt_at_the_end_names_its_type_alone(case: Case) -> None:
    worker, _, said = owing(case, refuse=True)

    def broken(report: Callable[[], None], **_: object) -> None:
        raise RuntimeError("PKFAKEKEY")

    worker.account.settle = broken  # type: ignore[method-assign]
    with pytest.raises(Halt, match=": RuntimeError$") as raised:
        worker.run(Looped())  # type: ignore[arg-type]
    assert "PKFAKEKEY" not in raised.value.reason + str(said)


def test_10_an_account_that_owes_nothing_ends_quietly_under_the_history_clock(case: Case) -> None:
    """The thread that ends the loop has waited for no decision, so its clock has no time."""
    worker = case.worker()
    worker.run(Looped())  # type: ignore[arg-type]
    assert case.alarms.reasons == []


def test_10_an_account_that_cannot_be_used_loses_nothing_as_the_process_ends(case: Case) -> None:
    worker = case.worker(account="a/b")
    worker.run(Looped())  # type: ignore[arg-type]
    assert case.alarms.reasons == []


@pytest.mark.parametrize(
    "changed",
    [
        {"follows": ()},
        {"keeps_order": False},
        {"kind": StageKind.DETERMINISTIC},
        {"inputs": ()},
    ],
)
def test_9_a_table_whose_recover_row_is_another_halts_each_decision(
    case: Case, changed: dict
) -> None:
    case.opened()
    rows = (DATA_ROW, replace(RECOVER_ROW, **changed), SEND_ROW, CLOSE_ROW)
    worker = case.worker(table=Table(stages=rows, strategies=(CHAN,)))
    case.data(0, case.silent)
    result = worker.recover(Item(AT[0], RECOVER_STAGE), _Quiet())
    assert result.halt is not None
    assert result.halt.reason == (
        "the table's row of execution/recover is not the one it declares, so set recover's row "
        "in the deployment's stage table to ithildinruntime.runtime.execution_worker.RECOVER_ROW, "
        "which captures, reads data, keeps the plan's order and follows execution/send and "
        "execution/close"
    )


def test_9_a_table_whose_send_row_is_another_halts_send_alone(case: Case) -> None:
    # This file's own row of send reads data and recover alone, so it is not the worker's.
    case.opened()
    worker = case.worker()
    case.data(0, case.silent)
    assert worker.send is not None
    result = worker.send(Item(AT[0], SEND_STAGE), _Quiet())
    assert result.halt is not None
    assert result.halt.reason.startswith(
        "the table's row of execution/send is not the one it declares, so set send's row in the "
        "deployment's stage table to ithildinruntime.runtime.execution_worker.SEND_ROW"
    )
    # Recover still runs, since its row is the one the worker declares.
    assert worker.recover(Item(AT[0], RECOVER_STAGE), _Quiet()).halt is None


def test_9_a_table_whose_close_row_is_another_halts_the_read_alone_and_pages(case: Case) -> None:
    case.opened()
    rows = (DATA_ROW, RECOVER_ROW, SEND_ROW, replace(CLOSE_ROW, keeps_order=False))
    worker = case.worker(table=Table(stages=rows, strategies=(CHAN,)))
    case.data(0, case.silent)
    assert worker.close is not None
    result = worker.close(Item(AT[0], CLOSE_STAGE), _Quiet())
    assert result.halt is not None
    assert result.halt.reason == (
        "the table's row of execution/close is not the one it declares, so set its row in the "
        "deployment's stage table to ithildinruntime.runtime.execution_worker.CLOSE_ROW, which "
        "captures, reads execution/send and keeps the plan's order. No lone leg was judged, since "
        "the read halted"
    )
    # Recover reads the broker and pages nothing, so the read pages its own halt.
    pages = [a for a in case.alarms.alarms if a.cause.startswith("execution.close-read")]
    assert len(pages) == 1 and result.halt.reason in pages[0].reason
    assert worker.recover(Item(AT[0], RECOVER_STAGE), _Quiet()).halt is None


def test_9_the_worker_reads_after_the_close_at_its_sessions_last_decision_alone(
    case: Case,
) -> None:
    case.opened()
    earlier = AT[0] - timedelta(hours=1)
    worker = case.worker(decisions=(earlier, AT[0]))
    assert worker.close is not None
    result = worker.close(Item(earlier, CLOSE_STAGE), _Quiet())
    # The plan holds a later decision in the session, so this one reads nothing.
    assert result.halt is None and result.outputs == ()


def test_9_a_read_after_the_close_that_finds_a_difference_pages_once(case: Case) -> None:
    case.opened()
    case.data(0, case.silent)
    # The simulated account's cash moves on its first call, as no entry of the journal says.
    worker = case.worker(faults=Faults(events={1: EditCash(gates.d("-1.25"))}))
    assert worker.close is not None
    result = worker.close(Item(AT[0], CLOSE_STAGE), _Quiet())
    assert result.halt is not None and "the book and the broker differ" in result.halt.reason
    pages = [a for a in case.alarms.alarms if a.cause.startswith("execution.close-read")]
    assert len(pages) == 1


def test_9_with_no_broker_the_read_after_the_close_halts_and_pages_nothing(case: Case) -> None:
    case.opened()
    worker = case.worker(mode=Mode.PAPER)
    assert worker.close is not None
    result = worker.close(Item(AT[0], CLOSE_STAGE), _Quiet())
    assert result.halt is not None
    assert (
        result.halt.reason == "no broker is built on paper: the run has no reader of its broker key"
    )
    assert not [a for a in case.alarms.alarms if a.cause.startswith("execution.close-read")]


# Acceptance 5: the order of stages


@dataclass
class Order:
    """Stand-in handlers that note each start and the results stored by then."""

    case: Case
    starts: list[tuple[str, int, bool]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)
    halts: frozenset[int] = frozenset()

    def recover(self, item: Item, report: Callable[[], None]) -> DecisionResult:
        n = AT.index(item.decision_at)
        before = n == 0 or all(self.case.stored(s, n - 1) for s in (SEND_STAGE, CLOSE_STAGE))
        with self.lock:
            self.starts.append((item.stage, n, before))
        return DecisionResult(header(RECOVER_STAGE, item.decision_at), (), None)

    def send(self, item: Item, report: Callable[[], None]) -> DecisionResult:
        n = AT.index(item.decision_at)
        with self.lock:
            self.starts.append((item.stage, n, self.case.stored(RECOVER_STAGE, n)))
        if n in self.halts:
            raise Halt("the stand-in send stage halts")
        return send(item, report)

    @property
    def handlers(self) -> dict[str, Callable]:
        return {RECOVER_STAGE: self.recover, SEND_STAGE: self.send, CLOSE_STAGE: close}


@contextmanager
def ordered(case: Case, halts: frozenset[int] = frozenset()) -> Iterator[tuple[Order, object]]:
    order_ = Order(case, halts=halts)
    with running({"execution": case.loop(order_.handlers)}) as started:
        yield order_, started


def test_5_recover_starts_once_the_send_before_it_is_stored(case: Case) -> None:
    case.decisions = 4
    with ordered(case, frozenset({1})) as (order_, started):
        # Every data result is there at once, so every decision is ready but for the order.
        for n in reversed(range(4)):
            case.data(n)
        assert started.wait_for(lambda: case.stored(SEND_STAGE, 3), 20)
    assert order_.starts == [
        (stage, n, True) for n in range(4) for stage in (RECOVER_STAGE, SEND_STAGE)
    ]
    # One of the sends halted, and the next decision went on.
    assert case.read(SEND_STAGE, 1).halt is not None


@contextmanager
def recovering(case: Case) -> Iterator[tuple[list[int], object]]:
    """A loop whose send handler never finishes, so each send result comes from elsewhere."""
    starts: list[int] = []
    release = threading.Event()

    def recover(item: Item, report: Callable[[], None]) -> DecisionResult:
        starts.append(AT.index(item.decision_at))
        return DecisionResult(header(RECOVER_STAGE, item.decision_at), (), None)

    def hung(item: Item, report: Callable[[], None]) -> DecisionResult:
        while not release.wait(0.05):
            report()
        return send(item, report)

    try:
        handlers = {RECOVER_STAGE: recover, SEND_STAGE: hung, CLOSE_STAGE: close}
        with running({"execution": case.loop(handlers)}) as s:
            yield starts, s
            release.set()
    finally:
        release.set()


@pytest.mark.parametrize("halt", [None, "another instance's send halted"])
def test_5_a_send_result_another_process_stored_starts_the_recover_after_it(
    case: Case, halt: str | None
) -> None:
    with recovering(case) as (starts, started):
        case.data(0)
        case.data(1)
        assert started.wait_for(lambda: case.stored(RECOVER_STAGE, 0), 10)
        # The second decision's data is stored and nothing starts it yet.
        assert not started.wait_for(lambda: len(starts) > 1, 0.5)
        case.sent(0, halt=halt)
        assert started.wait_for(lambda: starts == [0, 1], 10)


def test_5_with_the_event_lost_the_next_event_starts_it(case: Case) -> None:
    with recovering(case) as (starts, started):
        case.data(0)
        case.data(1)
        assert started.wait_for(lambda: case.stored(RECOVER_STAGE, 0), 10)
        case.sent(0, case.silent)
        # Another event of this component's, about a result already stored, only wakes it.
        case.store.announce(key(DATA_STAGE, 1))
        assert started.wait_for(lambda: starts == [0, 1], 10)


def test_5_a_loop_that_starts_after_the_send_was_stored_starts_it(case: Case) -> None:
    case.data(0, case.silent)
    case.data(1, case.silent)
    case.result(
        DecisionResult(header(RECOVER_STAGE, AT[0]), (), None), 0, RECOVER_STAGE, case.silent
    )
    case.sent(0, case.silent)
    with recovering(case) as (starts, started):
        assert started.wait_for(lambda: starts == [1], 10)


def test_5_the_routes_bring_recover_the_results_it_reads_and_follows() -> None:
    heard = {
        r.key
        for r in routes(Table(stages=ROWS, strategies=(CHAN,)), "ci")
        if r.reader == "execution"
    }
    assert heard == {
        "/data/result.json",
        "/execution/recover/result.json",
        "/execution/send/result.json",
        "/execution/close/result.json",
    }
    follower = Stage("after", StageKind.DETERMINISTIC, follows=(SEND_STAGE,))
    only = routes(Table(stages=(*ROWS, follower), strategies=(CHAN,)), "ci")
    assert Route("after", EventKind.CREATED, "/execution/send/result.json") in only
    # A stage that follows another and keeps no order of its own hears no result of its own.
    assert not [r for r in only if r.reader == "after" and "after/result" in r.key]


def test_5_the_row_is_the_one_the_contract_gives() -> None:
    assert RECOVER_ROW == Stage(
        "execution/recover",
        StageKind.CAPTURING,
        inputs=("data",),
        keeps_order=True,
        follows=("execution/send", "execution/close"),
    )


@pytest.mark.parametrize(
    ("rows", "said"),
    [
        ((DATA_ROW, RECOVER_ROW), "follows execution/send, which no row declares"),
        (
            (DATA_ROW, replace(RECOVER_ROW, follows=(RECOVER_STAGE,)), SEND_ROW),
            "execution/recover follows itself",
        ),
    ],
)
def test_5_the_table_refuses_a_follow_it_cannot_hold(rows: tuple, said: str) -> None:
    with pytest.raises(ValueError, match=said):
        Table(stages=rows, strategies=(CHAN,))


def test_5_two_stages_that_follow_each_other_are_no_cycle() -> None:
    """Each waits for the other's result of the decision before, which is always further back."""
    one = Stage("one", StageKind.DETERMINISTIC, follows=("two",))
    two = Stage("two", StageKind.DETERMINISTIC, follows=("one",))
    assert Table(stages=(one, two), strategies=(CHAN,)).stage("one").follows == ("two",)


def test_5_a_stage_that_follows_and_keeps_no_order_starts_at_its_event(case: Case) -> None:
    """It waits for the followed result alone, and an earlier decision not ready holds it back not.

    A check goes no further than the first decision that is not ready, so only the
    event's own decision starts here.
    """
    case.decisions = 3
    follower = Stage("execution/after", StageKind.DETERMINISTIC, follows=(DATA_STAGE,))
    table = Table(stages=(DATA_ROW, follower), strategies=(CHAN,))
    case.store._routes = routes(table, DEPLOYMENT)
    starts: list[int] = []

    def after_(item: Item, report: Callable[[], None]) -> DecisionResult:
        starts.append(AT.index(item.decision_at))
        head = replace(header(DATA_STAGE, item.decision_at), stage="execution/after")
        return DecisionResult(head, (), None)

    with running({"execution": case.loop({"execution/after": after_}, table)}) as started:
        # The first decision of a plan follows nothing.
        assert started.wait_for(lambda: starts == [0], 10)
        # Decision 2 follows decision 1's result, and decision 1 still waits for decision 0's.
        case.data(1)
        assert started.wait_for(lambda: starts == [0, 2], 10)
        case.data(0)
        assert started.wait_for(lambda: starts == [0, 2, 1], 10)


def test_10_the_last_settle_journals_a_firing_the_process_holds(case: Case) -> None:
    """A firing held in memory alone is tried once more, and the journal takes it."""
    case.opened()
    worker = case.worker()
    latch = worker.account._shared.latch
    latch._pending.append(
        StopFiredEntry("a" * 32, DEPLOYMENT, RUN, AT[0], None, "a firing no write took")
    )
    worker.run(Looped())  # type: ignore[arg-type]
    assert latch.held() == ()
    standing = worker.account.view(lambda: None).stop.standing
    assert standing.entry.firing == "a" * 32 and standing.stored is not None
    assert any("the loss stop's firing" in reason for reason in case.alarms.reasons)


def test_10_the_loops_hold_names_what_the_account_keeps_for_its_journal(case: Case) -> None:
    """#472: the loop's hold names a firing held in memory, which a kill would lose."""
    case.opened()
    worker = case.worker()
    assert worker.beside.owed() == ()
    latch = worker.account._shared.latch
    latch._pending.append(StopFiredEntry("c" * 32, DEPLOYMENT, RUN, AT[0], None, "no write took"))
    (owed,) = worker.beside.owed()
    assert owed.startswith(f"the loss stop's firing {'c' * 32}")


def test_10_the_loops_hold_gives_the_kill_switch_step_for_a_held_firing(case: Case) -> None:
    """#638: the hold's alarm tells the person to pull, as `PROCESS_ENDS` does."""
    case.opened()
    worker = case.worker()
    assert worker.beside.step(worker.beside.owed()) == ""
    assert worker.beside.step(("the submit of x, which was sent",)) == ""
    latch = worker.account._shared.latch
    latch._pending.append(StopFiredEntry("c" * 32, DEPLOYMENT, RUN, AT[0], None, "no write took"))
    step = worker.beside.step(worker.beside.owed())
    assert "pull the account's kill switch at once" in step
    assert f"`ithildin switch pull --account {ACCOUNT} --name loss-stop-unjournaled`" in step
    assert "and clear that entry once the journal holds the firing" in step


def test_10_a_dropped_halts_stop_json_gets_the_pull_and_the_clear_on_status_words(
    case: Case,
) -> None:
    """#638: a dropped halt names stop.json as S3 had it then, so its step claims nothing about
    the journal now, pulls at once, and clears on the words `ithildin status` prints for a
    firing the journal holds."""
    case.opened()
    worker = case.worker()
    named = f"{loss_stop_key(ACCOUNT)} with SHA-256 {'d' * 64}"
    step = worker.beside.step((named,))
    assert "the journal has not taken it" not in step
    assert (
        f"Pull the account's kill switch at once with `ithildin switch pull --account {ACCOUNT} "
        "--name loss-stop-unjournaled`, and clear it with `ithildin switch clear --account "
        f"{ACCOUNT} --name loss-stop-unjournaled --reason <why>`"
    ) in step
    assert (
        f"once `ithildin status --account {ACCOUNT}`'s `loss stop:` line says `entry <n> fired it`"
        ", and before `ithildin stop clear`, which ends that line." in step
    )
    assert worker.beside.step((f"{loss_stop_key('another')} with SHA-256 {'d' * 64}",)) == ""
    assert worker.beside.step((f"{loss_stop_key(ACCOUNT)}x with SHA-256 {'d' * 64}",)) == ""


def test_10_the_hold_alarm_carries_the_workers_own_kill_switch_step(case: Case) -> None:
    """#638: the HOLDING page carries the step from the worker's own `Beside`, wired here by hand
    as `entry.py` wires it."""
    case.opened()
    worker = case.worker()
    latch = worker.account._shared.latch
    latch._pending.append(StopFiredEntry("c" * 32, DEPLOYMENT, RUN, AT[0], None, "no write took"))
    made = case.loop(worker.handlers)
    made._beside = worker.beside
    assert made._alarm_holding([loss_stop_key(ACCOUNT)])
    (holding,) = [r for r in case.alarms.reasons if "S3 has not stored" in r]
    assert f"`ithildin switch pull --account {ACCOUNT} --name loss-stop-unjournaled`" in holding


def test_10_a_firing_that_may_end_with_the_process_pages_to_hold_the_account(case: Case) -> None:
    case.opened()
    worker = case.worker()
    latch = worker.account._shared.latch
    latch._pending.append(StopFiredEntry("a" * 32, DEPLOYMENT, RUN, AT[0], None, "no write took"))
    latch.complete = lambda report: None  # type: ignore[method-assign]
    with pytest.raises(Halt) as raised:
        worker.run(Looped())  # type: ignore[arg-type]
    hold = "pull the account's kill switch at once"
    assert hold in raised.value.reason
    assert all(hold in reason for reason in case.alarms.reasons)
    # #533: the pull goes under its own entry, so a clear of another cause leaves it standing.
    pull = f"`ithildin switch pull --account {ACCOUNT} --name loss-stop-unjournaled`"
    assert pull in raised.value.reason
    assert all(pull in reason for reason in case.alarms.reasons)


def test_10_the_hold_step_follows_what_is_still_owed_after_the_last_settle(case: Case) -> None:
    """A firing the last settle journals drops the step, and one it leaves owed keeps it."""
    hold = "pull the account's kill switch at once"
    for before, stays in ((True, False), (False, True)):
        worker, _, sent = owing(case, refuse=True)
        latch = worker.account._shared.latch
        entry = StopFiredEntry("b" * 32, DEPLOYMENT, RUN, AT[0], None, "no write took")
        if before:
            latch._pending.append(entry)

        def settled(report, before=before, latch=latch, entry=entry):  # type: ignore[no-untyped-def]
            # The journal takes the firing held before, or a firing comes during the settle.
            latch._pending[:] = [] if before else [entry]

        latch.complete = settled  # type: ignore[method-assign]
        with pytest.raises(Halt) as raised:
            worker.run(Looped())  # type: ignore[arg-type]
        assert (hold in raised.value.reason) is stays
        assert (hold in sent[-1]) is stays and (hold in sent[0]) is before
        assert ACK in raised.value.reason
