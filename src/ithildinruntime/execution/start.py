"""Execution's start: look up what an earlier session left unsettled, before the supervisor halts.

An earlier session can leave an order left `Sending` or `InDoubt`, an order
left `CancelSent`, or a cancel by the broker's id that no answer settled. Each
is past its deadline once the next session starts, and recover would settle it
only after data's result, so without this the supervisor halts every later run
at its first tick. docs/architecture/06-runtime.md's `### A restart before the
data is ready` gives the reasoning, and `runtime/supervisor/deadline.py` the
bound the supervisor gives this start, `START_SETTLE_LIMIT`.

One start runs in seven steps.

1. **It waits for the receive loop.** `ExecutionWorker.run`, or a halted
   start's `SwitchWorker.run`, starts it on a thread of its own once
   `ReceiveLoop.wait_started` returns, so the loop has already started the
   handler it keeps for the kill switch and beats beside it. No lookup here
   holds back a cancel or the heartbeat.
2. **It finds what an earlier session left.** That is each order the journal
   holds `Sending`, `InDoubt` or `CancelSent`, and each cancel by the broker's id
   still pending, planned before `core.day_start` of the run's day. An order's
   time is `View.planned_at`, a decision's, a close's or a contract-suite run's start, and
   a cancel by the broker's id takes the decision its read was made for. An
   order of the run's own day is the send stage's or its suite run's.
3. **It builds its broker as the kill switch's pass does**, for the newest
   decision of the plan at or before the clock's time, or the first, and stores
   each answer under `START_STAGE` at that decision, in a file named by the
   start's own time to the microsecond, as `core.start_lookup_key` builds it.
   Two instances that start together therefore store at keys of their own,
   unless their clocks read the same microsecond. At one key the second's
   answer would find the first's in the place it read as free and be held
   unstored until the process is killed, which #557 covers. A plan with no decision, or a
   run with no broker, settles nothing.
4. **It looks each one up through the order path, and sends nothing.**
   `OrderPath.settle` takes an order left `Sending` or `InDoubt`, and journals
   `in_doubt` first for one left `Sending`, and reads the broker's list from
   before the order's send to find its broker id. `OrderPath.cancel_lookup`
   takes one left `CancelSent`, and `OrderPath.row_lookup` a cancel by the
   broker's id, each by the broker's id whether or not the broker still lists
   the order, so neither reads the list. Each stores the answer and journals
   the `read` that names it before anything judges it. No order and no cancel
   goes out, no halt or hold is cleared, and an order not settled stays as its
   lookup left it, for the supervisor's page at its bound. The reason a lookup
   left it unsettled goes to standard error, which reaches the host's journal.
   An order that the broker's whole list omits once its time in force has run
   out is given up as `Lost`, which settles it, so no supervisor page names
   it. For an order for the day that is midnight in New York at the end of its
   own session's day, which every session's start comes after. The order path
   pages one it gives up under `GIVEN_UP`, and the reason goes to standard
   error too. One that the journal or a stored read shows the broker had is
   not given up, and stays unsettled like any other.
5. **It returns each fault it met**, an `Outage`, a journal it cannot read, a
   broker it cannot build, a stored read of the broker that is missing,
   altered or unreadable when an order would be given up, or any error that
   is not a halt of one order's lookup, which the worker pages once. A lookup that
   leaves an order unsettled is no fault, because the supervisor's page names
   it at the bound, so one order reaches the owner as one page.
6. **It takes over each of the run's own send stages whose runner is gone**,
   once the lookups above are done. That is each decision up to the clock's
   time whose send result is already stored, whose claim names a runner
   `execution.runner.gone` reads as gone, and whose plan still holds an order
   that is not sent or not settled, or an accepted leg whose partner was not
   accepted. An order of a close stands alone, so an accepted one leaves nothing
   to do. A send result stored first, such as the supervisor's halt once
   an order in doubt passed its deadline, is never handed out again, so no
   handler would reach that plan. `execution.send.take_over` settles it,
   sending no new order, as the send handler's takeover does, and stores its
   lookups as this start's own, at the decision taken over. It stores no
   result, since one is stored. Its halt goes to standard error, its alarms
   page as the handler's do, and a fault it meets is returned as step 5
   says. While another handler holds the account's lease it waits, in this
   thread, which no handler's poll serves, until the lease is free or the
   process ends, and alarms past 70 seconds. A process handed no runner, and
   a run whose table has no send stage, takes nothing over.
7. **It looks again for a stage another VM claimed, until that VM has ended.**
   A refresh starts the new VM minutes before it ends the old one, so step 6
   finds the old VM's claim alive. `StartSettle.ended` therefore runs every
   `ENDED_EVERY` seconds until the process ends. It takes over only a decision
   whose send result is stored and whose claim names another VM, waits until
   the host's list of ended VMs names that VM, and then takes the stage over
   as step 6 does. A look that meets a fault leaves the stage for the next
   look, and returns that decision's fault once, so a fault that lasts pages
   once. A takeover that ran and still left something, such as an order its
   lookup did not settle, is made again at each look for `AGAIN_FOR` seconds
   after the first. Taking over again sends no order. It looks up a cancel with
   no answer rather than sending it again, and it sends again one the broker
   refused, up to `KILL_SWITCH_CANCELS` cancels of one order. No look
   takes a stage over once a later decision's time has come, because that
   decision's plan may count on an order the takeover would cancel, and a cancel
   journaled between its recover and its send's read of the account would halt it.
   Where an order of such a stage may still be at the broker, the look says so
   once, so a person looks. A stage with no stored result stays the send
   handler's. Where every instance came up halted no handler runs, so a halted
   one that still finds it `WAITED_LONG` seconds after its VM ended says so once.

Two instances that start together look the same order up twice, and the order
path journals its end once, as it does for recover. Two that take one stage
over are serialised by the account's lease, and the second finds what the
first settled.
"""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path

from ithildinruntime.core import (
    SEND_STAGE,
    START_STAGE,
    Broker,
    Clock,
    Halt,
    OrderIntent,
    OrderState,
    Outage,
    StageKind,
    StageRun,
    Stopped,
    Storage,
    StrategyConfig,
    claim_key,
    day_start,
    error_name,
    result_key,
    start_lookup_key,
)
from ithildinruntime.core.budget import reserving
from ithildinruntime.journal import NOT_SENT, RowCancel, View

from .account import Account, broker_at
from .order_path import Unjudged, unhedged_legs
from .runner import Runner, ended_vms, gone, read_claim
from .send import WAITED_LONG, passed_step, take_over
from .sync import keep_at

__all__ = ["ENDED_EVERY", "FORMAT", "StartSettle"]

# The format of the lookups the start stores, which the order path writes.
FORMAT = 1
# The seconds between two looks for a stored stage an ended VM claimed. The host reads the group's
# record every 20 seconds, so a takeover starts within about 40 seconds of the record, well
# inside the 10 minutes from a decision at close-20 to its cancel cutoff.
ENDED_EVERY = 20.0

# How long a later look goes on taking over a stage that a takeover left something of, in seconds
# after the first. Each takeover journals what it looks up and may send a refused cancel again, so
# it has an end, and ten minutes outlast an outage of a few. A later decision's time ends it sooner.
AGAIN_FOR = 600.0

# An order an earlier session can leave unsettled, which the start looks up.
_LOOKED_UP = frozenset({OrderState.SENDING, OrderState.IN_DOUBT, OrderState.CANCEL_SENT})


class StartSettle:
    """One start's lookups of what an earlier session left unsettled.

    `brokers` builds the broker for a decision's time, or is the `Halt` that
    says why this run has none. `decisions` are the plan's decision times, and
    `day` is the run's day, or `None` where no earlier session's order is
    looked up, as in a backtest, whose run spans its days. `runner` is the
    process's runner, `stops` the folder of each execution instance's stop
    records, `ended` the host's list of the VMs the group has ended, and
    `strategies` the run's, where its table has a send stage. `trading` says this
    process sends orders, which one that came up halted does not.
    Without a runner or strategies the start takes no send stage over.
    """

    def __init__(
        self,
        account: Account,
        brokers: Callable[[datetime], Broker] | Halt,
        storage: Storage,
        clock: Clock,
        *,
        decisions: tuple[datetime, ...],
        day: date | None,
        deployment: str,
        run: str,
        release: str,
        config_hashes: dict[str, str],
        runner: Runner | None = None,
        stops: Path | None = None,
        ended: Path | None = None,
        strategies: tuple[StrategyConfig, ...] | None = None,
        trading: bool = True,
    ) -> None:
        self._account = account
        self._storage = storage
        self._runner = runner
        self._stops = stops
        self._ended_file = ended
        self._trading = trading
        # The decisions whose claim another VM could hold that need no further look.
        self._looked: set[datetime] = set()
        # The decisions whose later look met a fault, each returned once.
        self._faulted: set[datetime] = set()
        # When a later look first took each decision over, on the clock's monotonic time.
        self._first: dict[datetime, float] = {}
        # The decisions taken over for `AGAIN_FOR` with something left, for `passed` to say.
        self._spent: set[datetime] = set()
        # When a look first found each ended VM's stage with no result, on the monotonic clock.
        self._bare: dict[datetime, float] = {}
        # Those whose page has gone, each paged once.
        self._told: set[datetime] = set()
        self._strategies = strategies
        self._brokers = brokers
        self._clock = clock
        self._decisions = tuple(sorted(decisions))
        self._day = day
        self._deployment = deployment
        self._run_name = run
        self._run = StageRun(
            storage,
            format=FORMAT,
            stage=START_STAGE,
            kind=StageKind.CAPTURING,
            deployment=deployment,
            run=run,
            release=release,
            config_hashes=config_hashes,
        )

    @reserving
    def __call__(
        self,
        ending: Callable[[], bool] = lambda: False,
        pause: Callable[[float], bool] | None = None,
    ) -> tuple[str, ...]:
        """Look up what an earlier session left, take over each gone runner's send stage of this
        run, and return each fault met.

        `ending` says the process is ending, and no further lookup or takeover
        starts once it does. `pause` waits up to its seconds while a takeover
        waits on the account's lease, and returns whether the process is
        ending. A fault that stops the earlier session's lookups before their
        first, such as a journal that cannot be read, is the one fault of that
        step.
        """
        faults = self._earlier(ending)
        if ending():
            return faults
        return (*faults, *self._taken_over(ending, pause or _sleeping(ending)))

    def _earlier(self, ending: Callable[[], bool]) -> tuple[str, ...]:
        """Steps 2 to 5 for what an earlier session left, returning each fault met."""
        if self._day is None or isinstance(self._brokers, Halt) or not self._decisions:
            return ()
        report = _quiet
        account = self._account
        started = self._clock.now()
        try:
            starts = day_start(self._day)
            view = account.view(report)
        except Halt as halt:
            return (halt.reason,)
        faults: list[str] = []
        orders: list[tuple[str, OrderState]] = []
        for name, order in sorted(view.live.items()):
            if order.state not in _LOOKED_UP:
                continue
            try:
                planned = view.planned_at(order.decision)
            except KeyError:
                faults.append(f"the plan entry of {name} cannot be read from the journal")
                continue
            if planned < starts:
                orders.append((name, order.state))
        rows = [row for row in view.pending_rows if row.decision_at < starts]
        if not orders and not rows:
            return tuple(faults)
        at = self._at()
        try:
            decision = self._run.decision(at, report)
        except Halt as halt:
            return (*faults, halt.reason)
        try:
            path = account.path(broker_at(self._brokers, at, decision.names), report)
        except Halt as halt:
            built = f"no broker was built for the decision at {at.isoformat()}: {halt.reason}"
            return (*faults, built)
        keep = keep_at(
            decision,
            lambda n: start_lookup_key(self._deployment, self._run_name, at, started, n),
        )
        for name, state in orders:
            if ending():
                return tuple(faults)
            if state is OrderState.CANCEL_SENT:

                def look(n: str = name) -> str | None:
                    left, said = path.cancel_lookup(n, keep, START_STAGE, at)
                    return said if left is OrderState.CANCEL_SENT else None

            else:

                def look(n: str = name) -> str | None:
                    settled = path.settle(n, keep, START_STAGE, at)
                    if settled.state is OrderState.LOST and settled.said:
                        # The order path paged it. The supervisor's page never names a lost order.
                        print(f"ithildin-execution: {settled.said}", file=sys.stderr)
                    return None

            _looked(look, f"the lookup of {name}", faults)
        for row in rows:
            if ending():
                return tuple(faults)
            broker = row.entry.broker_order_id

            def asked(r: RowCancel = row) -> str | None:
                settled, said = path.row_lookup(r, keep, START_STAGE, at)
                return None if settled else said

            _looked(asked, f"the lookup of the broker's {broker}", faults)
        return tuple(faults)

    def _taken_over(
        self, ending: Callable[[], bool], pause: Callable[[float], bool]
    ) -> tuple[str, ...]:
        """Step 6: take over each of the run's send stages whose runner is gone."""
        runner, strategies, brokers = self._runner, self._strategies, self._brokers
        if runner is None or strategies is None or isinstance(brokers, Halt):
            return ()
        faults: list[str] = []
        now = self._clock.now()
        for at in self._decisions:
            if at > now or ending():
                break
            if self._take_left(at, runner, brokers, strategies, pause, faults) is None:
                break
        return tuple(faults)

    def _take_left(
        self,
        at: datetime,
        runner: Runner,
        brokers: Callable[[datetime], Broker],
        strategies: tuple[StrategyConfig, ...],
        pause: Callable[[float], bool],
        faults: list[str],
        until: datetime | None = None,
    ) -> bool | None:
        """Take the send stage at `at` over where it left something, adding a fault it meets.

        A wait on the account's lease ends as a fault once `until` has come. It
        returns whether it met no fault, or `None` where the process is
        ending, which looks at no further decision.
        """
        try:
            if self._left(at, runner):
                said = self._take(at, brokers, strategies, pause, until)
                print(f"ithildin-execution: {said}", file=sys.stderr)
        except Stopped:
            return None
        except Outage as outage:
            faults.append(outage.reason)
        except Halt as halt:
            faults.append(f"the takeover of the send stage at {at.isoformat()}: {halt.reason}")
        except Exception as error:
            faults.append(
                f"the takeover of the send stage at {at.isoformat()} raised {error_name(error)}"
            )
        else:
            return True
        return False

    @property
    def watches(self) -> bool:
        """Whether `ended` can find anything, which needs a runner, a send stage and the list."""
        return (
            self._runner is not None
            and self._strategies is not None
            and self._ended_file is not None
            and not isinstance(self._brokers, Halt)
        )

    @reserving
    def ended(
        self,
        ending: Callable[[], bool],
        pause: Callable[[float], bool],
        passed: Callable[[datetime, str], None],
    ) -> tuple[str, ...]:
        """Step 7: take over each stored stage another VM claimed, once that VM has ended.

        The caller asks again and again, so each decision is looked at until its
        claim is known to be this VM's, to name no runner, or to be an ended
        VM's whose stage holds nothing more to take over. A fault leaves the
        decision for the next call, and is returned once for it. A takeover that
        ran with no fault and left something is made again for `AGAIN_FOR`
        seconds, and returns nothing, because it pages what it left. Past that
        it is left until a later decision comes due, for `passed` below. A read
        here that the store does not answer leaves the decision for the next
        call and returns nothing, because the store pages its own outage. Once
        a later decision's time has come no look starts a takeover, and where
        an order of the stage may still be at the broker, `passed` is handed
        the decision and what to say, once, so it pages apart from a fault. A
        takeover that began before then cancels nothing once the later
        decision's send has read the account, as `OrderPath.take_over` says. A
        stage with no result is a send handler's, and one that none takes over
        is handed to `passed` too, as `_untaken` says.
        """
        runner, strategies, brokers = self._runner, self._strategies, self._brokers
        if runner is None or strategies is None or isinstance(brokers, Halt):
            return ()
        if not ended_vms(self._ended_file):
            return ()
        faults: list[str] = []
        now = self._clock.now()
        for at in self._decisions:
            if at > now or ending():
                break
            if at in self._looked:
                continue
            try:
                key = result_key(self._deployment, self._run_name, at, SEND_STAGE)
                if self._storage.read_result(key, at) is None:
                    self._untaken(at, key, runner, passed)
                    continue
                data = self._storage.find_blob(claim_key(self._deployment, self._run_name, at))
            except Halt:
                continue
            if data is None:
                continue
            claim = read_claim(data)
            elsewhere = claim is not None and claim.runner.whole and claim.vm != runner.vm
            if elsewhere and not gone(claim, runner, self._stops, self._ended_file):
                continue
            later = self._later(at)
            if elsewhere and later is not None and self._clock.now() >= later:
                try:
                    left = self._plan_left(at, runner)
                    step = "" if left is None else passed_step(self._account, left[0], at, _quiet)
                except Halt:
                    continue
                if step:
                    passed(
                        at,
                        f"the send stage at {at.isoformat()}, whose VM has ended, left an order "
                        "unsettled or with no partner, and no look takes it over now, because the "
                        f"decision at {later.isoformat()} has come due and its plan may count on "
                        f"that order. {step}",
                    )
            elif elsewhere:
                if at in self._spent:
                    continue
                met: list[str] = []
                done = self._take_left(at, runner, brokers, strategies, pause, met, later)
                if done is None:
                    break
                if later is not None and self._clock.now() >= later:
                    # The next look says what it left, and takes nothing over.
                    continue
                if not done:
                    if at not in self._faulted:
                        self._faulted.add(at)
                        again = (
                            f"Execution tries that takeover again every {ENDED_EVERY:.0f} seconds"
                        )
                        faults.extend(f"{fault.rstrip('.')}. {again}" for fault in met)
                    continue
                first = self._first.setdefault(at, self._clock.monotonic())
                if self._still(at, runner):
                    if self._clock.monotonic() - first < AGAIN_FOR:
                        continue
                    if later is not None:
                        self._spent.add(at)
                        continue
            self._looked.add(at)
        return tuple(faults)

    def _untaken(
        self, at: datetime, key: str, runner: Runner, passed: Callable[[datetime, str], None]
    ) -> None:
        """Page an ended VM's stage with no result that no send handler has taken over.

        That stage is a send handler's, which the loop still hands out, and a
        trading instance takes it over within a poll of the VM's end while its
        receive loop runs, under alarms of its own where it waits. Where every
        instance came up halted no handler runs, so nothing else names an
        order left there. So only a process that does not trade pages,
        `WAITED_LONG` seconds after the first look that finds the VM ended. It
        cannot tell whether another instance trades, and a takeover changes no
        claim, so its words say whose step it is.
        """
        if self._trading or at in self._told:
            return
        data = self._storage.find_blob(claim_key(self._deployment, self._run_name, at))
        claim = None if data is None else read_claim(data)
        if claim is None or not claim.runner.whole or claim.vm == runner.vm:
            return
        if not gone(claim, runner, self._stops, self._ended_file):
            return
        since = self._bare.setdefault(at, self._clock.monotonic())
        if self._clock.monotonic() - since <= WAITED_LONG:
            return
        step = passed_step(self._account, self._account.view(_quiet), at, _quiet)
        if not step or self._storage.read_result(key, at) is not None:
            # A takeover that ended while this read left its own pages.
            return
        self._told.add(at)
        passed(
            at,
            f"the send stage at {at.isoformat()}, whose VM has ended, left an order unsettled "
            "or with no partner and has no stored result. This instance came up halted, so it "
            "cannot take that stage over. An instance that trades does, and pages where its "
            "takeover waits. So only where no instance trades, take this step in place of the one "
            f"a halted start's page gives. {step}",
        )

    def _later(self, at: datetime) -> datetime | None:
        """The decision after `at`, or `None` where `at` is the run's last."""
        return next((other for other in self._decisions if other > at), None)

    def _still(self, at: datetime, runner: Runner) -> bool:
        """Whether a takeover left something, read as so where the store cannot say."""
        try:
            return self._left(at, runner)
        except Halt:
            return True

    def _left(self, at: datetime, runner: Runner) -> bool:
        """Whether the send stage at `at` holds a result and a gone runner's plan to settle."""
        left = self._plan_left(at, runner)
        if left is None:
            return False
        view, plan = left
        for order in plan:
            found = view.orders.get(order.client_order_id)
            if found is None or found.state in (*NOT_SENT, *_LOOKED_UP):
                return True
        # A close's legs are no pair, so one that works alone is nothing left to take over.
        return bool(unhedged_legs(view, view.decision_orders(at)))

    def _plan_left(
        self, at: datetime, runner: Runner
    ) -> tuple[View, tuple[OrderIntent, ...]] | None:
        """The journal and the plan at `at`, where its send stage has a result and a gone runner."""
        storage, deployment, run = self._storage, self._deployment, self._run_name
        if storage.read_result(result_key(deployment, run, at, SEND_STAGE), at) is None:
            # The send handler's to take over, which the loop still hands out.
            return None
        data = storage.find_blob(claim_key(deployment, run, at))
        if data is None or not gone(read_claim(data), runner, self._stops, self._ended_file):
            return None
        view = self._account.view(_quiet)
        return view, view.orders_at(at)

    def _take(
        self,
        at: datetime,
        brokers: Callable[[datetime], Broker],
        strategies: tuple[StrategyConfig, ...],
        pause: Callable[[float], bool],
        until: datetime | None,
    ) -> str:
        """Take the send stage at `at` over, and return its halt's reason, storing no result."""

        def waited() -> None:
            if until is not None and self._clock.now() >= until:
                raise Halt(f"the decision at {until.isoformat()} came due first")

        account = self._account
        decision = self._run.decision(at, _quiet)
        path = account.path(broker_at(brokers, at, decision.names), _quiet)
        started = self._clock.now()
        keep = keep_at(
            decision,
            lambda n: start_lookup_key(self._deployment, self._run_name, at, started, n),
        )
        halt = take_over(
            account,
            path,
            at,
            key=claim_key(self._deployment, self._run_name, at),
            keep=keep,
            stage=START_STAGE,
            strategies=strategies,
            where=(self._deployment, self._run_name, at),
            clock=self._clock,
            report=_Paused(pause),
            waited=waited,
            store=lambda made: made,
        )
        return halt.reason

    def _at(self) -> datetime:
        """The decision the broker is built for: the newest at or before now, or the first."""
        now = self._clock.now()
        before = [at for at in self._decisions if at <= now]
        return before[-1] if before else self._decisions[0]


def _looked(look: Callable[[], str | None], what: str, faults: list[str]) -> None:
    """Run one lookup, adding to `faults` what it raised other than a halt of its order.

    `look` gives the reason it left its order unsettled, or `None`. That reason,
    or a halt that is no `Outage` and no `Unjudged`, leaves the order for the
    supervisor's page at its bound, so it is no fault here. It goes to standard
    error, so the host's journal says why the lookup settled nothing.
    """
    try:
        said = look()
    except (Outage, Unjudged) as fault:
        faults.append(fault.reason)
    except Halt as halt:
        print(f"ithildin-execution: {what} left it unsettled: {halt.reason}", file=sys.stderr)
    except Exception as error:
        faults.append(f"{what} raised {error_name(error)}")
    else:
        if said:
            print(f"ithildin-execution: {what} left it unsettled: {said}", file=sys.stderr)


def _quiet() -> None:
    """The start runs on no handler's thread, so nothing reads its progress."""


class _Paused:
    """The start's progress for a takeover's wait: it reports to nothing, and `pause` waits."""

    def __init__(self, pause: Callable[[float], bool]) -> None:
        self._pause = pause

    def __call__(self) -> None:
        """Nothing reads the start's progress."""

    def wait_for_stop(self, timeout: float) -> bool:
        return self._pause(timeout)

    def stopping(self) -> bool:
        return self._pause(0.0)


def _sleeping(ending: Callable[[], bool]) -> Callable[[float], bool]:
    """A pause that sleeps its seconds and then says whether the process is ending."""

    def pause(timeout: float) -> bool:
        threading.Event().wait(timeout)
        return ending()

    return pause
