"""The execution worker's rows, its one account and its broker, which `runtime.entry` starts.

The mode builds the broker, and this is the one file that does. It also hands
the opening of a backtest's or shadow's account the simulated broker's own,
through `open_simulated`, since `execution` imports no broker.

1. A backtest over a folder trades through the simulated broker, with the faults
   it is handed and none by default. Test 2 of #4 hands it the ones it replays.
2. Shadow trades through the same simulated broker, over the store the entry
   point hands it, which is `S3Store`. It takes its faults at each build of the
   broker, for each decision and each kill switch pass, from `_drilled`, which
   returns none until #326 reads the run's own drill blob there. A shadow run
   handed faults through the constructor halts instead, so a fault meant for a
   test never reaches shadow by that route.
3. Every other mode, a backtest over any other store, and a stage table whose row of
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

import secrets
from collections.abc import Callable, Mapping
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from ithildinruntime.adapters import FolderStore
from ithildinruntime.core import (
    CLOSE_STAGE,
    DATA_STAGE,
    PORTFOLIO_STAGE,
    RECOVER_STAGE,
    RISK_STAGE,
    SEND_STAGE,
    SHADOW_NO_BROKER,
    Alerts,
    BlobStore,
    Broker,
    Clock,
    Halt,
    Mode,
    Retry,
    StageKind,
    Storage,
    read_records,
)
from ithildinruntime.execution.account import Account
from ithildinruntime.execution.alarms import (
    LEASE_HELD_LONG,
    PROCESS_ENDING,
    PROCESS_ENDS,
    SWITCH_CANCEL_LATE,
    SWITCH_NOT_DONE,
)
from ithildinruntime.execution.brokers.faults import Faults
from ithildinruntime.execution.brokers.log import SimulatedAccount
from ithildinruntime.execution.brokers.prices import StoredPrices
from ithildinruntime.execution.brokers.simulated import SimulatedBroker
from ithildinruntime.execution.close import CloseStage
from ithildinruntime.execution.lease import MARGIN, PERIOD
from ithildinruntime.execution.opening import open_account
from ithildinruntime.execution.recover import RecoverStage
from ithildinruntime.execution.send import SendStage
from ithildinruntime.execution.switch import KillSwitch
from ithildinruntime.risk import Gate

from .loop import Kept, ReceiveLoop, Stage, Table

__all__ = [
    "CLOSE_ROW",
    "HELD_AFTER",
    "RECOVER_ROW",
    "SEND_ROW",
    "ExecutionWorker",
    "open_simulated",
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
# send, and at most 35 seconds before a dead holder's lease can be taken over, twice over.
HELD_AFTER = 2 * (PERIOD + MARGIN).total_seconds()

# The parts of #10 paper waits for: its own, and all of #150, which shadow needed only part of.
_SHADOW = "#150"
_PAPER = "#153"


class ExecutionWorker:
    """One execution process: its `Account`, its broker by the mode, and its stages' handlers.

    Nothing here raises while it is built but a table with no row of its own.
    `account` is the platform's alias, never the broker's number, and has no
    default. Two of these for one run draw two writers. `measured` says whether
    the clock is judged against the time servers, and `wait` waits for their
    first answers before each decision of the send stage. Neither has a default.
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
        stress_moves: Path,
        measured: bool,
        wait: Callable[[], object],
        faults: Faults | None = None,
        decisions: tuple[datetime, ...] = (),
        closed: bool = False,
    ) -> None:
        self._owner_step = storage.owner_step
        self.storage = storage
        writer = secrets.token_hex(16)
        self.account = Account(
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
        )
        self._wait = wait
        made = (store, storage, account, clock, deployment, run, faults or Faults())
        self._brokers = _brokers(mode, *made)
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
                # Recover pages the worker's own halt at every decision, so the read does not.
                reported=self._brokers if isinstance(self._brokers, Halt) else None,
            )
        # The kill switch's pass, which the loop's kept handler runs.
        hashes = (
            table.hashes_for(SEND_STAGE) if SEND_STAGE in {r.name for r in table.stages} else {}
        )
        self.switch = KillSwitch(
            self.account,
            self._brokers,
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
        return Kept(
            key=self.switch.key,
            handler=self.switch,
            failed=SWITCH_NOT_DONE,
            held=LEASE_HELD_LONG,
            overdue=SWITCH_CANCEL_LATE,
            held_after=HELD_AFTER,
        )

    def run(self, loop: ReceiveLoop) -> None:
        """Run the loop to its end, then store what the journal still lacks.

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
        builds the two builds them over one (#200).
        """
        try:
            loop.run()
        finally:
            self._settle()

    def _settle(self) -> None:
        # The loop has ended, so there is nothing left to report to, and nothing beats.
        account, plain = self.account, f"The owner's step: {self._owner_step}"
        held = f"{_HOLD} {plain}"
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
            reason = f"{reason}. {_HOLD}"
        if failed and not owed:
            # A settle that failed cannot vouch for its own count of what it owes,
            # so the owner checks the broker's site as where something was lost.
            reason = f"{reason}. {step}"
            if account.alarm(PROCESS_ENDS(reason), lambda: None):
                reason = f"{reason}. The alarm that says so was not sent"
        # Raised outside each handler, so what ended the loop is what it shows beside it.
        raise Halt(reason)


# What the owner does when a firing of the loss stop may end with the process.
_HOLD = (
    "The loss stop fired and the journal has not taken it, so pull the account's kill switch at "
    "once: the host restarts execution on its own, and only stop.json may hold the firing."
)


def _fired(owed: tuple[str, ...]) -> bool:
    """Whether what the account owes holds a firing of the loss stop."""
    return any(one.startswith("the loss stop's firing") for one in owed)


def _brokers(
    mode: Mode | str,
    store: BlobStore,
    storage: Storage,
    account: str,
    clock: Clock,
    deployment: str,
    run: str,
    faults: Faults,
) -> Callable[[datetime], Broker] | Halt:
    """One decision's broker as the mode builds it, or why this run has none.

    `faults` is what a backtest's simulated broker fails by. Shadow takes its own from
    `_drilled` at each build, and halts where it is handed any here.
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
                    "A drill on shadow reads them from the run's own blob (#326)"
                )
            return _simulated(
                store, storage, account, clock, deployment, run, lambda: _drilled(storage, run)
            )
        case Mode.PAPER:
            return Halt(f"no broker is built on paper until {_PAPER} is, once {_SHADOW} is closed")
        case Mode.LIVE:
            return Halt("no broker is built on live, which only the owner switches an account to")
        case Mode.BACKTEST:
            pass
    if not isinstance(store, FolderStore):
        return Halt(
            "no broker is built for a backtest over any store but a folder, since nothing its "
            "account stores elsewhere can be deleted"
        )
    return _simulated(store, storage, account, clock, deployment, run, lambda: faults)


def _simulated(
    store: BlobStore,
    storage: Storage,
    account: str,
    clock: Clock,
    deployment: str,
    run: str,
    faults: Callable[[], Faults],
) -> Callable[[datetime], Broker]:
    """The simulated broker over one log, built afresh for each decision with `faults()`."""
    log = SimulatedAccount.load(store, account, secrets.token_hex(16))

    def broker(at: datetime) -> Broker:
        prices = StoredPrices(storage, deployment, run, at)
        return SimulatedBroker(log, clock, prices, faults())

    return broker


def _drilled(storage: Storage, run: str) -> Faults:
    """The faults shadow's run `run` is drilled with: none, until #326 reads its drill blob."""
    del storage, run
    return Faults()


def open_simulated(
    mode: Mode | str, store: BlobStore, account: str, cash: Decimal, at: datetime
) -> None:
    """Open a backtest's or shadow's account with `cash`, in its journal and its simulated broker.

    For a backtest, `at` is the close of the session before its first decision,
    and the store must be a folder, where everything the account stores can be
    deleted. For shadow, `ithildin account open` calls it with the command's own
    UTC time, over shadow's bucket. Paper and live halt, since paper takes its
    opening from its broker's cash (#153) and nothing here reaches live.
    """
    try:
        known = Mode(mode)
    except ValueError:
        known = None
    if known not in (Mode.BACKTEST, Mode.SHADOW):
        raise Halt(
            "an account is opened here only for a backtest or shadow, which trade through the "
            f"simulated broker, and the mode is {mode}"
        )
    if known is Mode.BACKTEST and not isinstance(store, FolderStore):
        raise Halt("a backtest's account is opened only over a folder")
    open_account(store, SimulatedBroker.open, account, cash, at, secrets.token_hex(16))
