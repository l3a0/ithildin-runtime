"""The execution worker's rows, its one account and its broker, which `runtime.entry` starts.

The mode builds the broker, and this is the one file that does. The opening of
a backtest's or shadow's account lives in `runtime/opening.py`, so the
`ithildin` tool can reach it without reaching this file.

1. A backtest over a folder trades through the simulated broker, with the faults
   it is handed and none by default. Test 2 of #4 hands it the ones it replays.
2. Shadow trades through the same simulated broker, over the store the entry
   point hands it, which is `S3Store`. It takes its faults at each build of the
   broker, for each decision, each kill switch pass, each sync thread pass and
   each probe of the broker's breaker, from the run's own faults blob, which
   `_drilled` reads and only the owner writes. An absent blob names no fault. A
   blob that cannot be read or names a fault wrongly halts the decision it is
   read for, and the kill switch's pass and the sync thread's pass run with no
   fault instead on any error, so a drill never stops a cancel. Each decision a
   blob shaped names it by its SHA-256 in every header it writes. A shadow run
   handed faults through the constructor halts instead, so a fault meant for a
   test never reaches shadow by that route.
3. The replay of a decision of shadow or paper, `runtime/replay.py`, hands the worker its
   broker through `brokers`, an explicit argument that no mode chooses. That
   broker, `StoredBrokers`, answers each call from what the run stored for the
   decision and acknowledges each order it is sent, filling none. The worker
   keeps the run's mode, so its stages judge the account's
   settings, and name each owner step, as the run's did.
   The argument takes a `StoredBrokers` alone, and a worker built with it in
   any mode but those two raises, so it never stands in for live's refusal.
4. Paper trades through Alpaca's adapter, `execution.brokers.alpaca`, at
   `PAPER_URL`, which is fixed here so a key pasted from a live account reaches
   no live account. It reads the broker key at each build of the broker, so a
   key rotated between sessions needs no restart. A build, and so a read,
   comes at recover and at send of each decision, at the read after the
   close, at each pass of a pulled kill switch, at each pass of the sync
   thread that finds its decision's send result stored, about once a minute,
   and at each probe of the broker's breaker, at most once each 60 seconds
   while it is open. A
   key that cannot be read, or that is not the JSON object of `key_id` and
   `secret_key`, halts the decision it is read for under `KEY_UNREADABLE`,
   naming the error's code alone and no part of the value. A run handed no
   reader of the key builds no broker.
5. Every other mode, a backtest over any other store, and a stage table whose row of
   recover is not the one this file declares, build no broker. A row of send that is
   not the one this file declares halts send alone, and one of the read after the
   close halts that read alone. Each decision of recover and send, and the read
   after each session's close, halts with the reason stored, and the
   worker starts all the same, because a start that fails only restarts it. The
   reason names the parts of #10 that lift it.

A backtest's account goes to no real store, where its opening entry and its
simulated fills could never be deleted. Shadow's account lives in its bucket for
good, which is why a person opens it, with `ithildin account open`.

`core.Storage` reports nothing while it tries a read again, so the retry's
deadline has to be below the loop's heartbeat limit. `runtime.entry.RETRY`
sets it so, at 20 seconds against the loop's 30.
"""

from __future__ import annotations

import json
import secrets
import sys
import textwrap
import threading
import traceback
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from ithildinruntime.adapters import FolderStore, KeyUnreadable
from ithildinruntime.core import (
    CLOSE_STAGE,
    DATA_STAGE,
    PORTFOLIO_STAGE,
    RECOVER_STAGE,
    RISK_STAGE,
    SEND_STAGE,
    SHADOW_NO_BROKER,
    AccountRead,
    AccountSettings,
    Ack,
    Alarm,
    Alerts,
    BlobRef,
    BlobStore,
    Broker,
    BrokerOrder,
    BrokerState,
    BrokerUnavailable,
    CashRead,
    Clock,
    ClockRead,
    FillsRead,
    FoundOrder,
    Halt,
    Mode,
    OrderIntent,
    OrderLookup,
    OrdersRead,
    Outage,
    Outcome,
    PositionsRead,
    ReceivedPage,
    RecordsRead,
    Retry,
    StageKind,
    Storage,
    StressRecords,
    clear_step,
    drill_faults_key,
    encode,
    error_name,
    loss_stop_key,
    pull_step,
    read_records,
    sha256_of,
)
from ithildinruntime.core.broker_step import site_step
from ithildinruntime.core.budget import Budget, instance_share
from ithildinruntime.core.strategy import StrategyConfig
from ithildinruntime.execution.account import Account
from ithildinruntime.execution.alarms import (
    BUDGET_NEAR,
    KEY_UNREADABLE,
    LEASE_HELD_LONG,
    PROCESS_ENDING,
    PROCESS_ENDS,
    RATE_LIMITED,
    START_FAULT,
    SWITCH_CANCEL_LATE,
    SWITCH_NOT_DONE,
    TAKEN_OVER,
)
from ithildinruntime.execution.breaker import CANCEL_STEP, Breakers, KeyFailed
from ithildinruntime.execution.brokers.alpaca import AlpacaBroker
from ithildinruntime.execution.brokers.faults import Faults, read_drill
from ithildinruntime.execution.brokers.log import SimulatedAccount
from ithildinruntime.execution.brokers.prices import StoredPrices
from ithildinruntime.execution.brokers.simulated import SimulatedBroker
from ithildinruntime.execution.close import CloseStage
from ithildinruntime.execution.lease import MARGIN, PERIOD
from ithildinruntime.execution.lone_leg import LoneLegCheck
from ithildinruntime.execution.matched import NewestMatch
from ithildinruntime.execution.recover import RecoverStage
from ithildinruntime.execution.runner import Runner
from ithildinruntime.execution.send import SendStage
from ithildinruntime.execution.start import ENDED_EVERY, StartSettle
from ithildinruntime.execution.switch import KillSwitch
from ithildinruntime.execution.sync_thread import SyncPass, SyncThread, SyncWatch
from ithildinruntime.risk import Gate

from .loop import Beside, Kept, ReceiveLoop, Stage, Table

__all__ = [
    "CLOSE_ROW",
    "HELD_AFTER",
    "RECOVER_ROW",
    "SEND_ROW",
    "ExecutionWorker",
    "StoredAnswers",
    "StoredBrokers",
    "SwitchWorker",
    "paper_brokers",
]

# Recover follows the read after the close too, so a session's first read of the broker
# comes after the last session's read after its close.
RECOVER_ROW = Stage(
    RECOVER_STAGE,
    StageKind.CAPTURING,
    inputs=(DATA_STAGE,),
    keeps_order=True,
    follows=(SEND_STAGE, CLOSE_STAGE),
)

SEND_ROW = Stage(
    SEND_STAGE,
    StageKind.CAPTURING,
    inputs=(DATA_STAGE, RECOVER_STAGE, RISK_STAGE, PORTFOLIO_STAGE),
    keeps_order=True,
)

# The read after the close, which runs once the send stage has a result and keeps the plan's
# order. Monitoring's stage reads none of its results, so a decision's ping never waits for the
# close. The daily report, `monitoring/report`, reads them after it.
CLOSE_ROW = Stage(CLOSE_STAGE, StageKind.CAPTURING, inputs=(SEND_STAGE,), keeps_order=True)

# How long the account's lease may be held while the kill switch's cancels wait on it, before
# the wait alarms: twice the lease's period and its margin. That is one broker call for a live
# send, and at most 35 seconds before a dead holder's lease can be taken over, twice over. The
# send stage's wait on a live call's claim, and a takeover's wait on the account's lease, alarm
# past the same bound, as `send.WAITED_LONG`, and the wait on a claim holds that alarm while the
# journal shows an order of the decision in doubt.
HELD_AFTER = 2 * (PERIOD + MARGIN).total_seconds()

# Alpaca's paper API. A live key pasted into paper's parameter reaches no live account here.
PAPER_URL = "https://paper-api.alpaca.markets"
# How long the process waits for the sync thread once the loop has ended, in seconds, before its
# last settle. `run` says why it stays well under the watchdog's 30 seconds.
_SYNC_JOIN = 10.0


def _executions(named: int | None) -> int:
    """How many execution instances share the broker's limit: the VM's count where its
    settings name one, and otherwise the release's own table's, as before #726."""
    if named is not None:
        return named
    # Read here, since units.py reads this module through deployment.py.
    from .units import INSTANCES

    return len(INSTANCES)


class ExecutionWorker:
    """One execution process: its `Account`, its broker by the mode, and its stages' handlers.

    Nothing here raises while it is built but a table with no row of its own.
    `account` is the platform's alias, never the broker's number, and has no
    default. Two of these for one run draw two writers. `measured` says whether
    the clock is judged against the time servers, and `wait` waits for their
    first answers before each decision of the send stage. Neither has a default.
    `runner` is the process's runner as the host handed it in, which the send
    stage's claim and the account's lease name, `stops` the folder of each
    execution instance's stop records, and `ended` the host's list of the VMs
    the group has ended. A process built with none of them, such as a
    replay, has a send stage that never waits on another call's claim.
    `caller` gives the ARN STS names the login by, and only a process given
    one, and no replay, pulls the kill switch for an order or fill it did not
    send, as `execution.outside_pull` says. `executions` is how many execution
    instances the VM's settings say run across the deployment, which its share
    of the broker's rate limit divides by, or `None` where the VM's units came
    from a table by its VM apply, and the release's own count stands. `matched`
    gives the newest record of the outcome match and the retiring check, whose
    age refuses new orders past its bound. A backtest, a replay and shadow's
    evening read pass none, since no supervisor keeps one beside them or they
    send nothing.
    """

    def __init__(
        self,
        *,
        mode: Mode | str,
        store: BlobStore,
        storage: Storage,
        account: str,
        clock: Clock,
        alerts: Alerts,
        retry: Retry,
        pause: Callable[[float], None],
        deployment: str,
        run: str,
        release: str,
        table: Table,
        stress_moves: Path | StressRecords,
        measured: bool,
        wait: Callable[[], object],
        faults: Faults | None = None,
        decisions: tuple[datetime, ...] = (),
        closed: bool = False,
        brokers: StoredBrokers | None = None,
        key: Callable[[], str] | None = None,
        runner: Runner | None = None,
        stops: Path | None = None,
        ended: Path | None = None,
        caller: Callable[[], str] | None = None,
        executions: int | None = None,
        matched: NewestMatch | None = None,
    ) -> None:
        if brokers is not None and (
            Mode(mode) not in (Mode.SHADOW, Mode.PAPER) or type(brokers) is not StoredBrokers
        ):
            raise ValueError("a replay's stored broker is built on shadow and paper alone")
        self._owner_step = storage.owner_step
        self._name = account
        self.storage = storage
        writer = secrets.token_hex(16)
        # The broker's and the store's breakers, which a replay, on stored answers, has none of.
        self.breakers: Breakers | None = None
        if brokers is None:
            self.breakers = Breakers(
                clock,
                account=account,
                deployment=deployment,
                run=run,
                decisions=decisions,
                alarm=lambda alarm: self.account.alarm(alarm, lambda: None),
                owner_step=storage.owner_step,
                cancel_step=site_step(mode, CANCEL_STEP),
            )
            storage.count_by(self.breakers.store.record)
        named = runner.container if runner is not None and runner.container else None
        process = named or f"the instance whose writer is {writer[:8]}"
        # The request budget, one for the process, which every broker it builds draws on, on
        # shadow, paper and live alone, so no backtest or replay waits on it.
        self.budget: Budget | None = None
        if brokers is None and _budgeted(mode):
            self.budget = Budget(
                clock,
                instance_share(_executions(executions)),
                process=process,
                pause=pause,
                alarm=lambda alarm: self.account.alarm(alarm, lambda: None),
                near=BUDGET_NEAR,
                refused=RATE_LIMITED,
            )
        self.account = _account(
            store=store,
            storage=storage,
            account=account,
            writer=writer,
            stress_moves=stress_moves,
            clock=clock,
            alerts=alerts,
            retry=retry,
            pause=pause,
            measured=measured,
            release=release,
            run=run,
            mode=mode,
            runner=runner,
            breakers=self.breakers,
            # A replay pulls no switch, since its answers are a past decision's.
            caller=caller if brokers is None else None,
            matched=matched if brokers is None else None,
        )
        self._wait = wait
        self._runner = runner
        self._stops = stops
        self._ended_file = ended
        made = (store, storage, account, clock, deployment, run, faults or Faults())
        # The replay's broker is chosen by this argument alone, on shadow and paper alone.
        built: Callable[[datetime], Broker] | Halt = (
            _brokers(mode, *made, key=key, alarm=self._key_alarm, budget=self.budget)
            if brokers is None
            else brokers
        )
        self._brokers = self._counted(built)
        stage = table.stage(RECOVER_STAGE)
        if stage != RECOVER_ROW:
            # Recover would read the broker before the last send went out, or before the
            # last session's read after its close.
            self._brokers = Halt(
                f"the table's row of {RECOVER_STAGE} is not the one it declares, so set "
                "recover's row in the deployment's stage table to "
                "ithildinruntime.runtime.execution_worker.RECOVER_ROW, which captures, reads "
                f"data, keeps the plan's order and follows {SEND_STAGE} and {CLOSE_STAGE}"
            )
        # A row that reads nothing still builds the stage from a table that declares the
        # data row, and the stage then halts each decision before it reads data.
        data_stage = (stage.inputs or RECOVER_ROW.inputs)[0]
        self.recover = RecoverStage(
            self.account,
            self._brokers,
            storage,
            clock,
            stage=stage.name,
            kind=stage.kind,
            data_stage=data_stage,
            data_hashes=table.hashes_for(data_stage),
            deployment=deployment,
            run=run,
            release=release,
            config_hashes=table.hashes_for(stage.name),
            holds_settings=_holds_settings(mode),
            may_skip_whitelist=_may_skip_whitelist(mode),
            readers=[one.name for one in table.strategies if one.reads_holdings],
        )

        self.send: SendStage | None = None
        if SEND_STAGE in {row.name for row in table.stages}:
            self.send = self._send(table, storage, clock, writer, deployment, run, release)
        self.close: CloseStage | None = None
        if CLOSE_STAGE in {row.name for row in table.stages}:
            close = table.stage(CLOSE_STAGE)
            brokers = self._brokers
            if close != CLOSE_ROW:
                # The read could start before the last send went out.
                brokers = Halt(
                    f"the table's row of {CLOSE_STAGE} is not the one it declares, so set its "
                    "row in the deployment's stage table to "
                    "ithildinruntime.runtime.execution_worker.CLOSE_ROW, which captures, reads "
                    f"{SEND_STAGE} and keeps the plan's order"
                )
            self.close = CloseStage(
                self.account,
                brokers,
                storage,
                clock,
                stage=close.name,
                kind=close.kind,
                decisions=decisions,
                deployment=deployment,
                run=run,
                release=release,
                config_hashes=table.hashes_for(close.name),
                holds_settings=_holds_settings(mode),
                may_skip_whitelist=_may_skip_whitelist(mode),
                # Recover pages the worker's own halt at every decision, so the read does not.
                reported=self._brokers if isinstance(self._brokers, Halt) else None,
            )
        # The kill switch's pass, which the loop's kept handler runs. On shadow it builds its
        # broker with no fault on any error reading the faults blob, so a drill stops no cancel.
        switch_brokers = self._brokers
        if isinstance(built, _Shadow) and not isinstance(self._brokers, Halt):
            switch_brokers = self._counted(_lenient(built))
        hashes = (
            table.hashes_for(SEND_STAGE) if SEND_STAGE in {r.name for r in table.stages} else {}
        )
        self.switch = KillSwitch(
            self.account,
            switch_brokers,
            store,
            storage,
            clock,
            decisions=decisions,
            deployment=deployment,
            run=run,
            release=release,
            config_hashes=dict(hashes),
            closed=closed,
        )
        # The start's lookups of what an earlier session left, over the kill switch's broker, so a
        # drill's faults blob that cannot be read stops no lookup either.
        self.start = StartSettle(
            self.account,
            switch_brokers,
            storage,
            clock,
            decisions=decisions,
            day=_run_day(mode, run),
            deployment=deployment,
            run=run,
            release=release,
            config_hashes=dict(hashes),
            runner=runner,
            stops=stops,
            ended=ended,
            strategies=table.strategies if self.send is not None else None,
        )
        # The sync thread, over the kill switch's broker too, so a drill's faults blob that cannot
        # be read stops no pass. A run with no send stage stores no send result to sync after.
        sync_brokers: Callable[[datetime], Broker] | Halt = switch_brokers
        if self.send is None:
            sync_brokers = Halt("the stage table runs no send stage")
        self.sync = SyncPass(
            self.account,
            sync_brokers,
            storage,
            clock,
            decisions=decisions,
            deployment=deployment,
            run=run,
            release=release,
            config_hashes=dict(hashes),
        )
        # The timed lone-leg check, on a thread of its own. A backtest's clock jumps from one
        # decision to the next, and monitoring reads no job's age there, so it runs none.
        self._lone_leg: LoneLegCheck | None = None
        if mode != Mode.BACKTEST:
            self._lone_leg = LoneLegCheck(
                self.account,
                storage,
                clock,
                strategies=table.strategies,
                decisions=decisions,
                deployment=deployment,
                run=run,
            )
        self._watch = SyncWatch(
            lambda alarm: self.account.alarm(alarm, lambda: None),
            process,
            self._owner_step,
        )
        # Set when this worker stores a send result, or when the process ends, so the sync wakes.
        self._wake = threading.Event()

    def _counted(
        self, brokers: Callable[[datetime], Broker] | Halt
    ) -> Callable[[datetime], Broker] | Halt:
        """`brokers`, counted by the broker's breaker where this process has breakers."""
        return brokers if self.breakers is None else self.breakers.counted(brokers)

    def _key_alarm(self, alarm: Alarm) -> None:
        """Page that paper's broker key could not be read, before the decision halts."""
        self.account.alarm(alarm, lambda: None)

    def _send(
        self,
        table: Table,
        storage: Storage,
        clock: Clock,
        writer: str,
        deployment: str,
        run: str,
        release: str,
    ) -> SendStage:
        """The send stage, which halts each decision where the table's row is not `SEND_ROW`."""
        stage = table.stage(SEND_STAGE)
        brokers, inputs = self._brokers, {}
        if stage != SEND_ROW:
            # The stage would plan on a target nothing sized, or before recover's book.
            brokers = Halt(
                f"the table's row of {SEND_STAGE} is not the one it declares, so set send's row "
                "in the deployment's stage table to "
                "ithildinruntime.runtime.execution_worker.SEND_ROW, which captures, reads data, "
                "recover, risk and portfolio construction, and keeps the plan's order"
            )
        else:
            inputs = {name: table.hashes_for(name) for name in stage.inputs}
        return SendStage(
            self.account,
            brokers,
            storage,
            clock,
            strategies=table.strategies,
            writer=writer,
            stage=stage.name,
            kind=stage.kind,
            inputs=inputs,
            deployment=deployment,
            run=run,
            release=release,
            config_hashes=table.hashes_for(stage.name),
            wait=self._wait,
            runner=self._runner,
            stops=self._stops,
            ended=self._ended_file,
        )

    @property
    def handlers(self) -> Mapping[str, RecoverStage | SendStage | CloseStage]:
        """Each of this worker's stages that is built, by its name."""
        built: dict[str, RecoverStage | SendStage | CloseStage] = {RECOVER_STAGE: self.recover}
        if self.send is not None:
            built[SEND_STAGE] = self.send
        if self.close is not None:
            built[CLOSE_STAGE] = self.close
        return built

    @property
    def kept(self) -> Kept:
        """The handler the loop keeps for the account's kill switch."""
        return _kept(self.switch)

    @property
    def beside(self) -> Beside:
        """What the loop runs beside its handlers: the sync's alarm, its wake on a result, and
        the entries the account keeps for its journal, which the loop's hold names, with the
        step to pull the kill switch where one is a loss stop's firing, as `PROCESS_ENDS` gives."""
        return Beside(
            tick=self._watch.tick,
            stored=self._stored,
            owed=self.account.unstored,
            step=self._step,
        )

    def _step(self, named: tuple[str, ...]) -> str:
        """The kill-switch step where a reason names a loss stop's firing or this account's
        `stop.json`, which a dropped halt's reason names by its key."""
        if _fired(named):
            return _hold(self._name)
        key = loss_stop_key(self._name)
        if any(one.startswith(f"{key} ") for one in named):
            return _dropped(self._name)
        return ""

    def _stored(self, stage: str, at: datetime) -> None:
        """Wake the sync once the loop has stored a send result, so a fill reaches the journal at
        once."""
        if stage == SEND_STAGE:
            self._wake.set()

    def run(self, loop: ReceiveLoop) -> None:
        """Run the loop to its end, then store what the journal still lacks.

        Beside the loop, on a thread of its own, execution's start looks up what
        an earlier session left unsettled, as `execution/start.py` says. It
        begins once `loop.wait_started` returns, so the loop's kept handler for
        the kill switch has started and its heartbeat runs, and no lookup holds
        either back. Any fault it meets pages once, under `START_FAULT`, and the
        loop goes on. No lookup starts once the loop has ended.

        Beside it too, on a thread of its own from the same moment, the sync
        thread journals the broker's fills about once a minute between a
        decision's send result and the next decision, as
        `execution/sync_thread.py` says. Once the loop ends, the worker waits
        for it at most `_SYNC_JOIN` seconds before the last settle.

        The timed lone-leg check runs on a third thread from the same moment, as
        `execution/lone_leg.py` says. The worker waits for no run of it, since it
        journals nothing and the next process judges the same pairs again.

        An answer of a broker's that the journal has not taken is known to this
        process alone. So the worker pages before its last tries, naming each
        entry it owes. One that still cannot be stored alarms again, naming each
        entry lost with the process, and ends the process with an error, so the
        host's restart record says it too. An alarm the channel would not take
        ends it the same way. A last settle that raised an error other than a halt pages
        with the error's type and the owner's step and ends it the same way, and the
        error says where that page was not sent. While a firing of the loss stop is
        owed, each page and the error tell the owner to pull the kill switch at once.

        A loss stop's blob that S3 has not stored keeps the process alive only
        where the loop holds the account's own `core.Storage`, so whatever
        builds the two builds them over one, which `runtime.entry.one_storage`
        checks.
        """
        ending = threading.Event()
        start = threading.Thread(
            target=self._start, args=(loop, ending), name="execution-start", daemon=True
        )
        start.start()
        sync = threading.Thread(
            target=self._sync, args=(loop, ending), name="execution-sync", daemon=True
        )
        sync.start()
        if self._lone_leg is not None:
            threading.Thread(
                target=self._lone_legs, args=(loop, ending), name="execution-lone-leg", daemon=True
            ).start()
        try:
            loop.run()
        finally:
            ending.set()
            self._wake.set()
            # Nothing beats once the loop has ended, and the host's watchdog kills a worker whose
            # heartbeat is 30 seconds old, so the wait stays well under that. A pass still running
            # then starts no further step, a journal write lands whole or not at all, and the
            # settle's own writes take entry numbers beside it.
            sync.join(_SYNC_JOIN)
            self._settle()

    def _sync(self, loop: ReceiveLoop, ending: threading.Event) -> None:
        """Run the sync thread's passes once the loop has started, until the process ends."""
        while not loop.wait_started(1.0):
            if ending.is_set():
                return

        def wait(seconds: float) -> bool:
            self._wake.wait(seconds)
            self._wake.clear()
            return ending.is_set()

        SyncThread(self.sync, self._watch, wait=wait, ending=ending.is_set).run()

    def _lone_legs(self, loop: ReceiveLoop, ending: threading.Event) -> None:
        """Run the timed lone-leg check once the loop has started, until the process ends."""
        while not loop.wait_started(1.0):
            if ending.is_set():
                return
        if self._lone_leg is not None:
            self._lone_leg.run(ending.wait)

    def _start(self, loop: ReceiveLoop, ending: threading.Event) -> None:
        """Run the start's lookups once the loop has started, and page any fault they meet."""
        _start_then_watch(self.start, self.account, self._owner_step, loop, ending)

    def _settle(self) -> None:
        _settle(self.account, self._name, self._owner_step)


def _tell(words: str) -> None:
    """Write `words` to the host's journal, and go on where the write itself fails."""
    try:
        sys.stderr.write(words)
    except OSError:
        pass


def _pull_owed(account: Account, owner_step: str) -> None:
    """Make each pull of the kill switch still owed, where no recover or sync pass will.

    A pull that does not land pages on its own. No halt follows to carry its words, so
    they go to the host's journal. A store that stopped answering has paged already.
    Any other halt or fault of the pull goes to the host's journal too, and pages under
    `START_FAULT` with the scope `outside-pull`, so a fault page of the start's lookups
    that follows it is not held back behind it. The caller goes on.
    """
    try:
        words = account.pull_owed(account.view(lambda: None), lambda: None)
    except Outage as outage:
        words = outage.reason
    except Halt as halt:
        _tell(f"execution made no pull still owed: {halt.reason.strip()}\n")
        _pull_fault(account, "the pull halted, with the reason", owner_step)
        return
    except Exception as error:
        told = "".join(traceback.format_exception(error))
        _tell(textwrap.indent(told, "| ", lambda line: True))
        _pull_fault(account, f"the pull raised {error_name(error)}, with the traceback", owner_step)
        return
    if words:
        _tell(f"execution made no pull still owed: {words.strip()}\n")


def _pull_fault(account: Account, why: str, owner_step: str) -> None:
    """Page that the pull of each kill switch still owed did not run, under its own cause."""
    alias = account.alias
    try:
        account.alarm(
            START_FAULT(
                f"execution did not make each pull of the kill switch still owed for an "
                f"order or fill the platform did not send, since {why} in the host's "
                f"journal, under execution's unit. Run `ithildin status --account {alias}`. "
                "Each such entry pulls the switch under its own name, `outside-<n>`, and "
                f"where no `kill switch entry outside-<n>` line stands, run "
                f"{pull_step(alias, 'outside-<n>')}. Where `ithildin status` cannot read the "
                f"journal, run {pull_step(alias, 'outside-unread')}, and clear it once each "
                "entry's own pull stands. "
                f"The owner's step: {owner_step}",
                scope="outside-pull",
            ),
            lambda: None,
        )
    except Halt:
        # An account with no journal can send no page. `_pull_owed` has already written
        # its halt to the host's journal, and the start's lookups still run.
        pass


def _run_start(
    start: StartSettle | None,
    account: Account,
    owner_step: str,
    loop: ReceiveLoop,
    ending: threading.Event,
    pulls_first: bool = False,
) -> None:
    """Run a start's lookups and takeovers once the loop has started, and page any fault.

    Both `ExecutionWorker` and `SwitchWorker` run it, so the rule lives once. A
    `SwitchWorker` passes `pulls_first`, so each pull of the kill switch still owed is
    made before any lookups, since no recover or sync pass runs beside it, and passes
    no start where it was built with none.
    """
    while not loop.wait_started(1.0):
        if ending.is_set():
            return
    if ending.is_set():
        return
    if pulls_first:
        _pull_owed(account, owner_step)
    if start is None:
        return
    _looked(lambda: start(ending.is_set, ending.wait), account, owner_step)


def _start_then_watch(
    start: StartSettle | None,
    account: Account,
    owner_step: str,
    loop: ReceiveLoop,
    ending: threading.Event,
    pulls_first: bool = False,
) -> None:
    """Run the start's lookups, then look for a stage an ended VM claimed until the process ends.

    The second part looks every `ENDED_EVERY` seconds, as `execution/start.py`'s step 7 says.
    """

    def passed(at: datetime, said: str) -> None:
        # Its own cause, so a page of a takeover's fault just before does not hold it back.
        scope = f"passed-{at:%Y%m%dT%H%M%SZ}"
        account.alarm(
            TAKEN_OVER(f"{said}. The owner's step: {owner_step}", scope=scope), lambda: None
        )

    _run_start(start, account, owner_step, loop, ending, pulls_first)
    while start is not None and start.watches and not ending.wait(ENDED_EVERY):
        _looked(lambda: start.ended(ending.is_set, ending.wait, passed), account, owner_step)


def _looked(look: Callable[[], tuple[str, ...]], account: Account, owner_step: str) -> None:
    """Make one look of the start's, and page any fault it returns or raises."""
    try:
        faults = look()
    except Exception as error:
        # Its traceback goes to the host's journal, each line behind a mark, as the kill
        # switch's does, since a page carries no error's own words.
        told = "".join(traceback.format_exception(error))
        _tell(textwrap.indent(told, "| ", lambda line: True))
        faults = (
            f"the start raised {error_name(error)}, whose traceback is in the host's "
            "journal, under execution's unit",
        )
    if not faults:
        return
    account.alarm(
        START_FAULT(
            f"execution's start did not finish looking up what an earlier session left "
            f"unsettled, or taking over a send stage whose runner is gone: "
            f"{'; '.join(faults)}. An order it did not settle stays as the journal holds it, "
            "and the supervisor halts the run naming it once its bound passes. A stage it "
            "did not take over may hold a leg resting unhedged, so look the decision's legs "
            "up at the broker's site. "
            f"The owner's step: {owner_step}"
        ),
        lambda: None,
    )


class SwitchWorker:
    """Execution where the deployment's strategy files do not load: the kill switch's pass alone.

    No stage table builds, so no stage runs and no order goes out, and the
    loop that keeps this pass runs no stage either, as #307 asks. It builds the
    account and the pass as `ExecutionWorker` does, over the same broker the
    mode builds, with shadow's faults read leniently so a drill stops no
    cancel, and with no breakers, for the reason `_account` gives.
    Its parts come from what does not need the files.

    1. `decisions` and `closed` come from the plan the deployment's schedules
       and the session table give the run, which `runtime.entry` builds and
       stores nowhere, since the supervisor stores none either.
    2. `hashes` are what each blob of the pass names, as
       `runtime.deployment.Runs.hashes` gives them: each file's own
       SHA-256, or the SHA-256 of no bytes where it cannot be read.

    The send stage's claim, its sync thread and its lookups belong to a send
    stage, and none is built. Where the deployment's files do not load, the
    start's lookups of what an earlier session left are left out too,
    because the supervisor that would page an order they leave unsettled is
    down as well, so only the pull of each kill switch still owed runs beside
    the loop. The pass's own lookup of each order in doubt still runs.

    A start halted past its restarts, `runtime.restarts` says, passes
    `settles`. Its supervisor runs, and a send stage whose result is already
    stored, whose runner is gone, may hold an accepted leg whose partner was
    not accepted, which only a start reaches. So it runs the start's lookups
    and takeover, as `ExecutionWorker` does, beside the loop once it serves
    the kill switch, and starts no step once the loop has ended. The takeover
    sends no new order, and its only cancel keeps a pair whole.

    Either kind runs no recover or sync pass, so once its loop serves the
    kill switch it makes each pull of the kill switch still owed for an order
    or fill the platform did not send, before any lookups. It makes that try
    once, so a pull that finds another switch standing waits for the next
    trading recover. `caller` is as `ExecutionWorker` takes it, and only a
    process given one pulls, as `execution.outside_pull` says. `executions` is
    as `ExecutionWorker` takes it.
    """

    def __init__(
        self,
        *,
        mode: Mode | str,
        store: BlobStore,
        storage: Storage,
        account: str,
        clock: Clock,
        alerts: Alerts,
        retry: Retry,
        pause: Callable[[float], None],
        deployment: str,
        run: str,
        release: str,
        hashes: Mapping[str, str],
        stress_moves: Path | StressRecords,
        measured: bool,
        decisions: tuple[datetime, ...],
        closed: bool,
        key: Callable[[], str] | None = None,
        runner: Runner | None = None,
        settles: bool = False,
        stops: Path | None = None,
        ended: Path | None = None,
        strategies: tuple[StrategyConfig, ...] | None = None,
        caller: Callable[[], str] | None = None,
        executions: int | None = None,
    ) -> None:
        self._owner_step = storage.owner_step
        self._name = account
        self.storage = storage
        self.account = _account(
            store=store,
            storage=storage,
            account=account,
            writer=secrets.token_hex(16),
            stress_moves=stress_moves,
            clock=clock,
            alerts=alerts,
            retry=retry,
            pause=pause,
            measured=measured,
            release=release,
            run=run,
            mode=mode,
            runner=runner,
            caller=caller,
        )
        # The kill switch alone still calls the account in an instance's place, so it holds an
        # instance's share, and a 429 on its cancels pages as on any instance's.
        self.budget: Budget | None = None
        if _budgeted(mode):
            named = runner.container if runner is not None and runner.container else None
            self.budget = Budget(
                clock,
                instance_share(_executions(executions)),
                process=named or "execution with the kill switch alone",
                pause=pause,
                alarm=lambda alarm: self.account.alarm(alarm, lambda: None),
                near=BUDGET_NEAR,
                refused=RATE_LIMITED,
            )
        brokers = _brokers(
            mode,
            store,
            storage,
            account,
            clock,
            deployment,
            run,
            Faults(),
            key=key,
            alarm=lambda alarm: self.account.alarm(alarm, lambda: None),
            budget=self.budget,
        )
        self.switch = KillSwitch(
            self.account,
            _lenient(brokers),
            store,
            storage,
            clock,
            decisions=decisions,
            deployment=deployment,
            run=run,
            release=release,
            config_hashes=dict(hashes),
            closed=closed,
        )
        # A halted start's lookups and takeovers, over the switch's broker, as execution's own.
        self.start = (
            StartSettle(
                self.account,
                _lenient(brokers),
                storage,
                clock,
                decisions=decisions,
                day=_run_day(mode, run),
                deployment=deployment,
                run=run,
                release=release,
                config_hashes=dict(hashes),
                runner=runner,
                stops=stops,
                ended=ended,
                strategies=strategies,
                trading=False,
            )
            if settles
            else None
        )

    @property
    def kept(self) -> Kept:
        """The handler the loop keeps for the account's kill switch."""
        return _kept(self.switch)

    def run(self, loop: ReceiveLoop) -> None:
        """Run the loop to its end, then store what the journal still lacks, as execution does.

        Once the loop serves the kill switch, a thread of its own makes each
        pull still owed and then, where the start is built, runs the start,
        which starts no step once the loop has ended.
        """
        ending = threading.Event()
        threading.Thread(
            target=_start_then_watch,
            args=(self.start, self.account, self._owner_step, loop, ending, True),
            name="execution-start",
            daemon=True,
        ).start()
        try:
            loop.run()
        finally:
            ending.set()
            _settle(self.account, self._name, self._owner_step)


def _lenient(
    brokers: Callable[[datetime], Broker] | Halt,
) -> Callable[[datetime], Broker] | Halt:
    """The kill switch's broker: shadow's reads its faults leniently, so a drill stops no cancel.

    Both `ExecutionWorker` and `SwitchWorker` build the switch's pass over it, so the
    rule lives once.
    """
    if isinstance(brokers, _Shadow):
        return brokers.lenient()
    return brokers


def _holds_settings(mode: Mode | str) -> bool:
    """Whether the deployment's broker can hold a configuration, which #659's account check reads.

    Paper and live trade through Alpaca, whose account holds one. Shadow and a
    backtest trade through the simulated broker, which holds none, and so does
    a replay of shadow.
    """
    return mode in (Mode.PAPER, Mode.LIVE)


def _may_skip_whitelist(mode: Mode | str) -> bool:
    """Whether the deployment's caps may leave the whitelist of withdrawal addresses unread.

    Only paper's may, since its account holds no money to withdraw. Live reads
    it whatever its caps say, so caps copied from paper's cannot switch it off.
    """
    return mode == Mode.PAPER


def _account(
    *,
    store: BlobStore,
    storage: Storage,
    account: str,
    writer: str,
    stress_moves: Path | StressRecords,
    clock: Clock,
    alerts: Alerts,
    retry: Retry,
    pause: Callable[[float], None],
    measured: bool,
    release: str,
    run: str,
    mode: Mode | str,
    runner: Runner | None,
    breakers: Breakers | None = None,
    caller: Callable[[], str] | None = None,
    matched: NewestMatch | None = None,
) -> Account:
    """One execution process's `Account`, which both workers build the same way.

    `SwitchWorker` passes no `breakers`, since it sends no new order and no
    breaker refuses the kill switch's pass or a start's cancel.
    """
    return Account(
        store=store,
        storage=storage,
        account=account,
        writer=writer,
        gate=Gate(read_records(stress_moves)),
        clock=clock,
        alerts=alerts,
        retry=retry,
        pause=pause,
        measured=measured,
        release=release,
        run=run,
        mode=mode,
        runner=runner,
        breakers=breakers,
        caller=caller,
        matched=matched,
    )


def _kept(switch: KillSwitch) -> Kept:
    """The handler the loop keeps for the account's kill switch, and how it pages."""
    return Kept(
        key=switch.key,
        handler=switch,
        failed=SWITCH_NOT_DONE,
        held=LEASE_HELD_LONG,
        overdue=SWITCH_CANCEL_LATE,
        held_after=HELD_AFTER,
    )


def _settle(account: Account, name: str, owner_step: str) -> None:
    """Store what the journal still lacks once the loop has ended, as `ExecutionWorker.run` says."""
    # The loop has ended, so there is nothing left to report to, and nothing beats.
    plain = f"The owner's step: {owner_step}"
    held = f"{_hold(name)} {plain}"
    if owed := account.unstored():
        # A firing the journal has not taken may reach the next process as the blob alone,
        # and the host restarts execution on its own.
        step = held if _fired(owed) else plain
        # Paged ahead of the tries, which can outlast the host's stop.
        account.alarm(
            PROCESS_ENDING(
                f"the process is ending before the journal holds {'; '.join(owed)}, and "
                f"tries once more. {step}"
            ),
            lambda: None,
        )
    failed = False
    try:
        # The loss stop's firing too, which no stage's settle tries.
        account.settle(lambda: None, stop=True)
        said = ""
    except Halt as halt:
        said = f": {halt.reason}"
    except Exception as error:
        said, failed = f": {type(error).__name__}", True
    owed = account.unstored()
    firing = _fired(owed)
    step = held if firing else plain
    if owed:
        reason = f"the process ends and the journal was not given {'; '.join(owed)}{said}"
        account.alarm(PROCESS_ENDS(f"{reason}. {step}"), lambda: None)
    unsent = account.unsent()
    if not owed and not unsent and not failed:
        # An account that cannot be used holds nothing, so it loses nothing.
        return
    lost = [*(f"the journal was not given {one}" for one in owed)]
    lost += [f"the alarm '{one}' was not sent" for one in unsent]
    reason = f"the process ends and {'; '.join(lost) or 'its last settle failed'}{said}"
    if firing:
        reason = f"{reason}. {_hold(name)}"
    if failed and not owed:
        # A settle that failed cannot vouch for its own count of what it owes,
        # so the owner checks the broker's site as where something was lost.
        reason = f"{reason}. {step}"
        if account.alarm(PROCESS_ENDS(reason), lambda: None):
            reason = f"{reason}. The alarm that says so was not sent"
    # Raised outside each handler, so what ended the loop is what it shows beside it.
    raise Halt(reason)


# The kill switch entry a firing of the loss stop the journal has not taken is pulled under.
LOSS_ENTRY = "loss-stop-unjournaled"


def _hold(account: str) -> str:
    """What the owner does when a firing of the loss stop may end with the process."""
    return (
        "The loss stop fired and the journal has not taken it, so pull the account's kill switch "
        f"at once with {pull_step(account, LOSS_ENTRY)}, and clear that entry once the journal "
        "holds the firing: the host restarts execution on its own, and only stop.json may hold "
        "the firing."
    )


def _dropped(account: str) -> str:
    """What the owner does where a dropped halt named the account's `stop.json`.

    The step says only what must hold: pull now, and clear on words `ithildin status` prints.
    """
    return (
        "The halt named the account's stop.json, and no longer keeps the run's stop waiting for "
        "it. Pull the account's kill switch at once with "
        f"{pull_step(account, LOSS_ENTRY)}, and clear it "
        f"with {clear_step(account, LOSS_ENTRY)}, once `ithildin status --account {account}`'s "
        "`loss stop:` line says `entry <n> fired it`, and before `ithildin stop clear`, which "
        "ends that line."
    )


def _fired(owed: tuple[str, ...]) -> bool:
    """Whether what the account owes holds a firing of the loss stop."""
    return any(one.startswith("the loss stop's firing") for one in owed)


def _run_day(mode: Mode | str, run: str) -> date | None:
    """The run's day, whose earlier sessions the start looks back on, or `None` for none.

    A backtest's run spans its days, and a run that names no date has none, so
    neither looks anything up.
    """
    try:
        if Mode(mode) is Mode.BACKTEST:
            return None
        return date.fromisoformat(run)
    except ValueError:
        return None


def _budgeted(mode: Mode | str) -> bool:
    """Whether the mode's brokers draw on a request budget: shadow's, paper's and live's.

    A backtest's clock is the machine's own timer, so a budget there would sleep
    in real time. Live builds no broker yet, and its budget waits for one.
    """
    try:
        return Mode(mode) in (Mode.SHADOW, Mode.PAPER, Mode.LIVE)
    except ValueError:
        return False


def _brokers(
    mode: Mode | str,
    store: BlobStore,
    storage: Storage,
    account: str,
    clock: Clock,
    deployment: str,
    run: str,
    faults: Faults,
    *,
    key: Callable[[], str] | None = None,
    alarm: Callable[[Alarm], object] = lambda alarm: None,
    budget: Budget | None = None,
) -> Callable[[datetime], Broker] | Halt:
    """One decision's broker as the mode builds it, or why this run has none.

    `faults` is what a backtest's simulated broker fails by. Shadow takes its own from
    its run's faults blob at each build, through `_Shadow`, and halts where it is handed
    any here. `key` reads paper's broker key, and `alarm` pages where it cannot.
    `budget` is the process's request budget, which shadow's and paper's brokers
    draw on and a backtest's never does.
    """
    try:
        known = Mode(mode)
    except ValueError:
        return Halt("no broker is built: the mode is none of backtest, shadow, paper and live")
    match known:
        case Mode.SHADOW:
            if faults != Faults():
                return Halt(
                    f"{SHADOW_NO_BROKER} for a run handed faults, which only a backtest takes. "
                    "A drill on shadow reads them from the run's own blob"
                )
            return _Shadow(
                _simulated(store, storage, account, clock, deployment, run, budget),
                storage,
                drill_faults_key(deployment, run),
            )
        case Mode.PAPER:
            if faults != Faults():
                return Halt(
                    "no broker is built on paper for a run handed faults, which only a backtest "
                    "takes"
                )
            if key is None:
                return Halt("no broker is built on paper: the run has no reader of its broker key")
            return _Paper(account, clock, key, alarm, budget=budget)
        case Mode.LIVE:
            return Halt("no broker is built on live, which only the owner switches an account to")
        case Mode.BACKTEST:
            pass
    if not isinstance(store, FolderStore):
        return Halt(
            "no broker is built for a backtest over any store but a folder, since nothing its "
            "account stores elsewhere can be deleted"
        )
    built = _simulated(store, storage, account, clock, deployment, run)
    return lambda at: built(at, faults)


def _simulated(
    store: BlobStore,
    storage: Storage,
    account: str,
    clock: Clock,
    deployment: str,
    run: str,
    budget: Budget | None = None,
) -> Callable[[datetime, Faults], Broker]:
    """The simulated broker over one log, built afresh for each decision with its faults."""
    reads = storage.patient(tell=lambda line: _tell(f"ithildin-execution: {line}\n"))
    log = SimulatedAccount.load(store, account, secrets.token_hex(16), reads)

    def broker(at: datetime, faults: Faults) -> Broker:
        prices = StoredPrices(storage, deployment, run, at)
        return SimulatedBroker(log, clock, prices, faults, budget)

    return broker


class _Paper:
    """Paper's broker for each decision: Alpaca's adapter, under the key read at each build.

    The key is one `SecureString` holding a JSON object of `key_id` and
    `secret_key`. A read that fails, or a value of another form, pages under
    `KEY_UNREADABLE` and halts the decision, naming the error's code or the
    form's fault alone, so no part of the value reaches a halt or a page.
    `page`, where given, is the most rows each page of a list asks for, which only
    a contract-suite run's measurement of Alpaca's paging sets. `budget` is the
    process's request budget, which each adapter it builds draws on.
    """

    def __init__(
        self,
        account: str,
        clock: Clock,
        key: Callable[[], str],
        alarm: Callable[[Alarm], object],
        page: int | None = None,
        *,
        budget: Budget | None = None,
    ) -> None:
        self._account = account
        self._clock = clock
        self._key = key
        self._alarm = alarm
        self._page = page
        self._budget = budget

    def __call__(self, at: datetime) -> Broker:
        try:
            key_id, secret = _key_parts(self._key())
        except KeyUnreadable as error:
            code = error.code
        except _KeyForm:
            code = "NotTheKeysForm"
        except Exception as error:
            code = error_name(error)
        else:
            # A fault building the adapter is no fault of the key, so it is not paged as one.
            pages = (
                {} if self._page is None else {"order_page": self._page, "record_page": self._page}
            )
            return AlpacaBroker(
                self._account, key_id, secret, PAPER_URL, self._clock, budget=self._budget, **pages
            )
        reason = (
            f"the broker key cannot be read ({code}), so no broker is built for the decision "
            f"at {at.isoformat()}"
        )
        self._alarm(KEY_UNREADABLE(reason))
        # A failed call of the broker, which its breaker counts.
        raise KeyFailed(reason)


def paper_brokers(
    account: str,
    clock: Clock,
    key: Callable[[], str],
    alarm: Callable[[Alarm], object],
    page: int | None = None,
    *,
    budget: Budget | None = None,
) -> Callable[[datetime], Broker]:
    """Paper's builder of its broker, as the worker builds it, for a contract-suite run.

    `page` sets the most rows a page of each list asks for, as `_Paper` says, and
    `budget` is the run's own request budget.
    """
    return _Paper(account, clock, key, alarm, page, budget=budget)


class _KeyForm(Exception):
    """A key that is not a JSON object of exactly `key_id` and `secret_key`, each text."""


def _key_parts(value: str) -> tuple[str, str]:
    try:
        held = json.loads(value)
    except ValueError:
        held = None
    # Raised after the handler, so the decode error, which holds the key, is not chained.
    if not isinstance(held, dict) or set(held) != {"key_id", "secret_key"}:
        raise _KeyForm()
    key_id, secret = held["key_id"], held["secret_key"]
    if not (isinstance(key_id, str) and key_id and isinstance(secret, str) and secret):
        raise _KeyForm()
    return key_id, secret


class _Shadow:
    """Shadow's broker for each decision, with the faults its run's faults blob names then.

    The blob is read at each build, so one the owner writes while the worker
    runs reaches the next decision and the next pass of the kill switch or the
    sync thread. An absent blob names no fault. `drilled` gives the blob's key
    and SHA-256 with the broker, so each decision it shaped names it in its
    headers.
    Where the blob cannot be read or names a fault wrongly, a strict build
    halts the decision, and a lenient one, the kill switch's and the sync
    thread's, builds the broker with no fault on any error, because nothing a
    drill writes may stop a cancel.

    The blob names lost cancel confirmations and a failure of every read of the
    fills, each ending at its own time, orders that rest unfilled, or one order
    whose request is lost, as `read_drill` says, so a restarted worker, whose
    log has a new writer, reads the same faults and ends them at the same time.
    """

    def __init__(
        self,
        build: Callable[[datetime, Faults], Broker],
        storage: Storage,
        key: str,
        *,
        strict: bool = True,
    ) -> None:
        self._make = build
        self._storage = storage
        self._key = key
        self._strict = strict

    def lenient(self) -> _Shadow:
        """The same builder, which builds with no fault where the blob cannot be used."""
        return _Shadow(self._make, self._storage, self._key, strict=False)

    def __call__(self, at: datetime) -> Broker:
        return self.drilled(at)[0]

    def drilled(self, at: datetime) -> tuple[Broker, BlobRef | None]:
        try:
            ref, faults = _drilled(self._storage, self._key)
        except Exception:
            # The kill switch's build cancels with no fault whatever went wrong reading the blob.
            if self._strict:
                raise
            ref, faults = None, Faults()
        return self._make(at, faults), ref


def _drilled(storage: Storage, key: str) -> tuple[BlobRef | None, Faults]:
    """The faults blob at `key` and the faults it names, or no blob and no fault where none is.

    A store that does not answer halts, as `Storage.find_blob` does, and so
    does a blob `read_drill` refuses, naming the key and why.
    """
    data = storage.find_blob(key)
    if data is None:
        return None, Faults()
    try:
        faults = read_drill(data)
    except ValueError as error:
        raise Halt(
            f"{key} holds no drill shadow's simulated broker can take, since {error}. A blob "
            "under runs/ cannot be rewritten, so each later decision of this run halts on it, "
            "the kill switch still cancels with no fault, and the next run reads a blob of its own"
        ) from None
    return BlobRef(key, sha256_of(data)), faults


@dataclass(frozen=True)
class StoredAnswers:
    """What a run's broker answered at one decision, as the run stored it.

    - `reads` holds the five reads of each capture the run's stages made, in the
      order the stages read the broker: recover's `account.json`, then the
      `broker-read-<n>.json` the send stage's sync used.
    - `lookups` holds each `lookup-<n>.json` either stage stored, in the order
      they were stored. A lookup of execution's start, of the kill switch's
      pass or of the sync thread's pass is not one of them, because its file
      name begins with the time of the start or the pass, as
      `core.start_lookup_key`, `core.switch_capture_key` and
      `core.sync_capture_key` build it.
    - `settings` is recover's `settings.json`, the account's settings that #659's
      account check judged, or `None` where recover stored none.
    - `predates` says recover's result is of a format before that check, so
      its decision read no settings, and the replay answers the read as the
      simulated broker does, with none. A decision of a later format with no
      stored settings has no answer, so it is not compared rather than passed.
    - `clocks` holds the read of the broker's clock each new order of the
      send stage was judged on, in the order the orders were read. It is empty
      for a decision whose send stage stored its files under a format before
      `core.CLOCK_FORMAT`, which compared no clock.
    """

    account: str
    reads: tuple[AccountRead, ...]
    lookups: tuple[OrderLookup, ...]
    settings: AccountSettings | None = None
    predates: bool = False
    clocks: tuple[ClockRead, ...] = ()


class StoredBrokers:
    """The replay's broker, which answers each call of one decision from `StoredAnswers`.

    Called with a decision time, it gives the same broker each time, so the
    send stage's reads follow recover's. Each call of `positions` starts the
    next stored read, since every sync asks the positions first, and the other
    four reads of a sync answer from that one. A read of the records or the
    fills asked from another time than the stored read's has no stored answer.
    A lookup by the broker's id answers from the stored lookup that names that
    id, and else from the first unused one that names no id, in the order they
    were stored. A search for an order answers from the newest stored search
    for its id from the same time. A read of the clock answers from the first
    stored read not yet used, in the order the orders were read, which is the
    order of the plan's sends. Past the last, it answers the replay's own
    clock: monitoring replays a decision only where every order the run sent
    has its read, so a later read is for an order the run never sent, which the
    comparison already reads as a difference. For a decision whose send stage
    compared no clock, it answers the replay's own clock throughout.

    Each order sent is acknowledged as working under a replay id, and nothing
    fills it. A call with no stored answer fails as an unanswered call,
    which the order path turns into a halt, and `missing` names it. The
    replayer keeps each one beside the stage that made it, and the comparison
    decides what it means: a decision it could not replay, or, where the run's
    send stage stopped before the broker answered it, a halt set aside.
    """

    def __init__(self, answers: StoredAnswers, clock: Clock) -> None:
        self._answers = answers
        self._clock = clock
        self._read = -1
        self._used: set[int] = set()
        self._clocks = 0
        self.missing: list[str] = []
        self.sent: list[OrderIntent] = []

    def __call__(self, at: datetime) -> Broker:
        del at
        return self  # type: ignore[return-value]

    @property
    def alias(self) -> str:
        return self._answers.account

    def submit(self, intent: OrderIntent) -> Ack:
        now = self._clock.now()
        self.sent.append(intent)
        order = BrokerOrder(
            broker_order_id=f"replay-o-{len(self.sent)}",
            client_order_id=intent.client_order_id,
            instrument=intent.instrument,
            qty=intent.qty,
            filled=intent.qty - intent.qty,
            type=intent.type,
            time_in_force=intent.time_in_force,
            state=BrokerState.WORKING,
            submitted_at=now,
        )
        return Ack(Outcome.ACCEPTED, order.broker_order_id, order, encode(order), now)

    def positions(self) -> PositionsRead:
        self._read += 1
        return self._stored("a read of positions").positions

    def open_orders(self) -> OrdersRead:
        return self._stored("a read of open orders").open_orders

    def account(self) -> CashRead:
        return self._stored("a read of cash").cash

    def activities(self, since: datetime) -> RecordsRead:
        return self._stored("a read of activities", since).records

    def settings(self, account: CashRead, *, whitelist: bool = True) -> AccountSettings:
        stored = self._answers.settings
        if stored is not None:
            return stored
        if not self._answers.predates:
            raise self._missed("a read of the account's settings")
        del account, whitelist
        body = encode({"configuration": None, "crypto_status": None, "whitelist": []})
        return AccountSettings(None, None, (), (ReceivedPage(body, self._clock.now()),), True)

    def fills(self, since: datetime) -> FillsRead:
        return self._stored("a read of fills", since).fills

    def find_order(self, intent: OrderIntent, since: datetime, mapped: object) -> FoundOrder:
        del mapped
        found = [
            one.found
            for one in self._answers.lookups
            if one.found is not None
            and one.client_order_id == intent.client_order_id
            and one.since == since
        ]
        if not found:
            raise self._missed("a search for an order")
        return found[-1]

    def lookup(self, broker_order_id: str) -> Ack:
        answers = [
            (n, one.answer)
            for n, one in enumerate(self._answers.lookups)
            if one.answer is not None and n not in self._used
        ]
        named = [(n, a) for n, a in answers if _names(a, broker_order_id)]
        unnamed = [(n, a) for n, a in answers if not _names(a)]
        chosen = named[-1:] or unnamed[:1]
        if not chosen:
            raise self._missed("a lookup")
        n, answer = chosen[0]
        self._used.add(n)
        return answer

    def orders(self, since: datetime) -> OrdersRead:
        raise self._missed("a list of orders")

    def cancel(self, broker_order_id: str) -> Ack:
        raise self._missed("a cancel")

    def clock(self) -> ClockRead:
        clocks = self._answers.clocks
        self._clocks += 1
        if self._clocks <= len(clocks):
            return clocks[self._clocks - 1]
        now = self._clock.now()
        return ClockRead.measured(now, now, 0, (ReceivedPage(now.isoformat().encode(), now),))

    def _stored(self, call: str, since: datetime | None = None) -> AccountRead:
        reads = self._answers.reads
        if not 0 <= self._read < len(reads):
            raise self._missed(call)
        read = reads[self._read]
        if since is not None and since != read.since:
            raise self._missed(call)
        return read

    def _missed(self, call: str) -> BrokerUnavailable:
        """The failure of a call with no stored answer, named in `missing`."""
        self.missing.append(call)
        return BrokerUnavailable(call, LookupError)


def _names(answer: Ack, broker_order_id: str | None = None) -> bool:
    """Whether `answer` names a broker's id, or `broker_order_id` where one is given."""
    named = {answer.broker_order_id, answer.order.broker_order_id if answer.order else None}
    named.discard(None)
    return bool(named) if broker_order_id is None else broker_order_id in named
