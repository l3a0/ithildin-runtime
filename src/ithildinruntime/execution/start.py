"""Execution's start: look up what an earlier session left unsettled, before the supervisor halts.

An earlier session can leave an order left `Sending` or `InDoubt`, an order
left `CancelSent`, or a cancel by the broker's id that no answer settled. Each
is past its deadline once the next session starts, and recover would settle it
only after data's result, so without this the supervisor halts every later run
at its first tick. docs/architecture/06-runtime.md's `### A restart before the
data is ready` gives the reasoning, and `runtime/supervisor/deadline.py` the
bound the supervisor gives this start, `START_SETTLE_LIMIT`.

One start runs in five steps.

1. **It waits for the receive loop.** `ExecutionWorker.run` starts it on a
   thread of its own once `ReceiveLoop.wait_started` returns, so the loop has
   already started the handler it keeps for the kill switch and beats beside
   it. No lookup here holds back a cancel or the heartbeat.
2. **It finds what an earlier session left.** That is each order the journal
   holds `Sending`, `InDoubt` or `CancelSent`, and each cancel by the broker's id
   still pending, planned before `core.day_start` of the run's day. An order's
   time is `View.planned_at`, a decision's or a contract-suite run's start, and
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
   A closing-auction order that the broker's whole list omits once its time
   in force has run out is given up as `Lost`, which settles it, so no
   supervisor page names it. That pages under `NOT_SETTLED`, as recover's
   lookup of a lost order does, and its reason goes to standard error too.
5. **It returns each fault it met**, an `Outage`, a journal it cannot read, a
   broker it cannot build, or any error that is not a halt of one order's
   lookup, which the worker pages once. A lookup that
   leaves an order unsettled is no fault, because the supervisor's page names
   it at the bound, so one order reaches the owner as one page.

Two instances that start together look the same order up twice, and the order
path journals its end once, as it does for recover.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from datetime import date, datetime

from ithildinruntime.core import (
    START_STAGE,
    Broker,
    Clock,
    Halt,
    OrderState,
    Outage,
    StageKind,
    StageRun,
    Storage,
    day_start,
    error_name,
    start_lookup_key,
)
from ithildinruntime.journal import RowCancel

from .account import Account, broker_at
from .alarms import NOT_SETTLED
from .sync import keep_at

__all__ = ["FORMAT", "StartSettle"]

# The format of the lookups the start stores, which the order path writes.
FORMAT = 1

# An order an earlier session can leave unsettled, which the start looks up.
_LOOKED_UP = frozenset({OrderState.SENDING, OrderState.IN_DOUBT, OrderState.CANCEL_SENT})


class StartSettle:
    """One start's lookups of what an earlier session left unsettled.

    `brokers` builds the broker for a decision's time, or is the `Halt` that
    says why this run has none. `decisions` are the plan's decision times, and
    `day` is the run's day, or `None` where no earlier session's order is
    looked up, as in a backtest, whose run spans its days.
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
    ) -> None:
        self._account = account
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

    def __call__(self, ending: Callable[[], bool] = lambda: False) -> tuple[str, ...]:
        """Look up each order and cancel an earlier session left, and return each fault met.

        `ending` says the process is ending, and no further lookup starts once
        it does. A fault that stops the start before its first lookup, such as
        a journal that cannot be read, is the one fault returned.
        """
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
                    if settled.state is not OrderState.LOST:
                        return None
                    # A lost order is settled, so the supervisor's page never names it.
                    account.alarm(NOT_SETTLED(settled.said, scope=n), report)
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

    def _at(self) -> datetime:
        """The decision the broker is built for: the newest at or before now, or the first."""
        now = self._clock.now()
        before = [at for at in self._decisions if at <= now]
        return before[-1] if before else self._decisions[0]


def _looked(look: Callable[[], str | None], what: str, faults: list[str]) -> None:
    """Run one lookup, adding to `faults` what it raised other than a halt of its order.

    `look` gives the reason it left its order unsettled, or `None`. That reason,
    or a halt that is no `Outage`, leaves the order for the supervisor's page at
    its bound, so it is no fault here. It goes to standard error, so the host's
    journal says why the lookup settled nothing.
    """
    try:
        said = look()
    except Outage as outage:
        faults.append(outage.reason)
    except Halt as halt:
        print(f"ithildin-execution: {what} left it unsettled: {halt.reason}", file=sys.stderr)
    except Exception as error:
        faults.append(f"{what} raised {error_name(error)}")
    else:
        if said:
            print(f"ithildin-execution: {what} left it unsettled: {said}", file=sys.stderr)


def _quiet() -> None:
    """The start runs on no handler's thread, so nothing reads its progress."""
