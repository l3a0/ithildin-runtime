"""A contract-suite run the owner starts by hand on paper: its steps, each through `OrderPath`.

`runtime/suite.py` is the command that builds one in execution's container and
runs a step, and its docstring says what each step does. This module holds the
steps, since only execution and the modules the import rule names beside it
may read the journal, as docs/architecture/05-building-blocks.md's `### Which
module may import which` draws.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from ithildinruntime.core import (
    CANCEL_LIMIT,
    SUITE,
    SUITE_STAGE,
    BeforeClose,
    BlobRef,
    Broker,
    BrokerUnavailable,
    Clock,
    ClockRead,
    Halt,
    InstrumentId,
    Mode,
    OrderIntent,
    OrderLookup,
    OrdersRead,
    OrderState,
    OrderType,
    RecordsRead,
    Session,
    Storage,
    StrategyConfig,
    TimeInForce,
    encode,
    load_sessions,
    order_id,
    suite_clock_key,
    suite_lookup_key,
    suite_record_key,
    to_utc,
)
from ithildinruntime.journal import REASON_LIMIT, DecisionEntry, SuiteEndEntry, SuiteEntry, View

from .account import Account
from .order_path import OrderPath
from .sync import UNSETTLED, recorded

__all__ = [
    "CANCEL_AT",
    "DONE",
    "FAILED",
    "INSTRUMENT",
    "LISTS",
    "SEND_BY",
    "START_AFTER",
    "UNRUN",
    "Suite",
]

DONE, FAILED, UNRUN = 0, 1, 2
INSTRUMENT: InstrumentId = "GLD"
# The last moment the run sends its order, and when a `buy` cancels it. A cancel pending past
# the earlier of `CANCEL_LIMIT` after it and close−10 halts the account, so close−13 leaves
# it the whole limit.
SEND_BY = BeforeClose(16)
CANCEL_AT = BeforeClose(13)
# The earliest a run may start. Paper decides every 20 minutes, and its last decision is at
# close−20, so a run started after close−40 takes close−20's decision. A run started earlier
# would send its market-on-close order hours before the close, while later decisions run.
START_AFTER = BeforeClose(40)
# How many times the run times a full order list.
LISTS = 5
# The largest page the paging step names to rerun with. One `--page` sets both lists' page, and
# Alpaca's adapter refuses an activity page past its `RECORD_PAGE` of 100, so a larger one
# leaves the rerun unrun.
RERUN_PAGE = 100
# How often the run reads the journal for the decision, the broker's list for its order and
# the broker's copy for its cancel, and how long it waits for the order to list.
_POLL = timedelta(seconds=5)
_LIST_POLL = timedelta(seconds=1)
_LIST_WAIT = timedelta(seconds=60)
_ENDED = frozenset(
    {
        OrderState.REFUSED,
        OrderState.ABANDONED,
        OrderState.REJECTED,
        OrderState.CANCELLED,
        OrderState.FILLED,
        OrderState.EXPIRED,
        OrderState.LOST,
    }
)


class _Refused(Exception):
    """Why the run does not start, or stops before its order."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class _Records:
    """The run's records, one blob a step under the run's own folder, and a line each."""

    storage: Storage
    deployment: str
    run: str
    started_at: datetime
    clock: Clock
    out: Any
    count: int = 0
    lookups: int = 0
    clocks: int = 0
    # Whether a record could not be stored, which fails the run, since it measured nothing.
    lost: bool = False

    def __call__(self, step: str, said: str, **found: object) -> None:
        """Store one step's record and print its line. A record that cannot be stored says
        so on the line and never raises, because the order may still need its cancel. The
        run then sends nothing where its order has not gone out, and fails where it has."""
        self.count += 1
        at = self.clock.now()
        line = f"{at.strftime('%H:%M:%SZ')} {step}: {said}"
        try:
            key = suite_record_key(self.deployment, self.run, self.started_at, self.count, step)
            body = {"step": step, "at": at.isoformat(), "said": said, **found}
            self.storage.keep(key, json.dumps(body, indent=1, sort_keys=True).encode())
        except Exception as error:
            self.lost = True
            line += f" (its record was not stored: {_reason(error)})"
        print(line, file=self.out)

    def keep(self, found: OrderLookup) -> BlobRef:
        """Store one broker's answer about an order as it came, at the next free number."""
        self.lookups += 1
        key = suite_lookup_key(self.deployment, self.run, self.started_at, self.lookups)
        return self.storage.keep(key, encode(found))

    def keep_clock(self, order: str, read: ClockRead) -> BlobRef:
        """Store the read of the broker's clock made before `order` went, before it is judged."""
        self.clocks += 1
        key = suite_clock_key(self.deployment, self.run, self.started_at, order, self.clocks)
        return self.storage.keep(key, encode(read))


class Suite:
    """One contract-suite run over one account, its broker and its records.

    `brokers` builds the account's broker for a time, as the execution worker's
    builder does, and `paged` builds it with pages of a given size, for
    `pages` alone. `strategies` are the deployment's, every one of which must
    be off. `sleep` waits a number of seconds.
    """

    def __init__(
        self,
        *,
        mode: Mode,
        account: Account,
        brokers: Callable[[datetime], Broker],
        storage: Storage,
        clock: Clock,
        sleep: Callable[[float], None],
        deployment: str,
        run: str,
        strategies: Sequence[StrategyConfig],
        paged: Callable[[int], Broker] | None = None,
        out: Any = None,
    ) -> None:
        self._mode = mode
        self._account = account
        self._brokers = brokers
        self._paged = paged
        self._storage = storage
        self._clock = clock
        self._sleep = sleep
        self._deployment = deployment
        self._run = run
        self._strategies = tuple(strategies)
        self._out = out or sys.stdout

    # The orders

    def order(self, side: str) -> int:
        """Run `buy` or `sell`, and return its exit code."""
        now = self._clock.now()
        started = now.replace(microsecond=0)
        records = self._records(self._deployment, self._run, started)
        try:
            session = self._session(now)
            view = self._account.view(_quiet, book=True)
            self._may_start(view)
            qty = self._qty(view, side)
            stress = self._stress()
            seq, decision = self._decision(session, now)
        except Exception as refused:
            # Nothing is journaled yet, so the run did not start, whatever stopped it.
            records("refused", _reason(refused))
            return UNRUN
        # A run's start is after its decision's time, whose send result the session stored,
        # so the order's controls never read the session's result as its own.
        started = max(started, decision.decision_at.replace(microsecond=0) + timedelta(seconds=1))
        # The records of a run that starts go under the session's run and the run's own start.
        records = self._records(decision.deployment, decision.run, started)
        try:
            broker = self._brokers(decision.decision_at)
            path = self._account.path(broker, _quiet, clocks=records.keep_clock)
            self._all_off(path)
        except Exception as refused:
            records("refused", _reason(refused))
            return UNRUN
        name = order_id(SUITE, started, 1)
        intent = OrderIntent(
            name, SUITE, INSTRUMENT, qty, OrderType.MARKET_ON_CLOSE, TimeInForce.CLS
        )
        entry = SuiteEntry(decision.deployment, decision.run, started, seq, (intent,), stress)
        try:
            run = self._started(entry)
        except _Refused as refused:
            records("refused", _reason(refused))
            return UNRUN
        except Halt as halt:
            records("start", f"the run was not journaled: {halt.reason}")
            return FAILED
        records("start", f"run {run} plans {name}", run=run, decision=seq, order=name, qty=str(qty))
        try:
            return self._steps(path, records, run, intent, session, cancel=side == "buy")
        except Exception as error:
            return self._broke(path, records, run, name, error, cancel=side == "buy")

    def _broke(
        self,
        path: OrderPath,
        records: _Records,
        run: int,
        name: str,
        error: Exception,
        *,
        cancel: bool,
    ) -> int:
        """After a step raised, cancel a `buy`'s order where it may still work, and fail.

        The run journals no end, so no later run starts until the owner
        releases this one once its order is settled.
        """
        records("error", f"a step raised {_reason(error)}")
        if not cancel:
            return FAILED
        try:
            found = self._view().orders.get(name)
            if found is None:
                records("cancel", f"{name} was never journaled, so no cancel goes out")
                return FAILED
            state = found.state
            if state not in (OrderState.ACKNOWLEDGED, OrderState.PARTLY_FILLED):
                records("cancel", f"{name} is {state}, so no cancel goes out")
                return FAILED
            outcome = path.cancel(name, run, records.keep, SUITE_STAGE, records.started_at)
        except Exception as again:
            records("cancel", f"the cancel after the error failed: {_reason(again)}")
            return FAILED
        records("cancel", f"{name} is {outcome.state} after the error", state=str(outcome.state))
        return FAILED

    def _steps(
        self,
        path: OrderPath,
        records: _Records,
        run: int,
        intent: OrderIntent,
        session: Session,
        *,
        cancel: bool,
    ) -> int:
        name = intent.client_order_id

        def unsent(step: str, reason: str, abandoned: str) -> int:
            try:
                path.abandon(name, abandoned)
            except Halt as halt:
                records(step, f"{reason}. The order was not abandoned: {halt.reason}")
                return FAILED
            records(step, reason)
            return self._ended(records, run, f"it sent nothing: {reason}", FAILED)

        if records.lost:
            # A run whose records cannot be stored would measure nothing anyone can read.
            reason = "a record of the run was not stored"
            return unsent("stored", reason, reason)
        try:
            self._all_off(path)
        except (_Refused, Halt) as refused:
            reason = _reason(refused)
            return unsent("off", reason, f"its contract-suite run stopped before it: {reason}")
        if self._clock.now() > to_utc(session.day, SEND_BY):
            reason = f"its order would go out past {_minutes(SEND_BY)}"
            return unsent("late", reason, reason)
        went = self._clock.monotonic()
        try:
            state = path.send(name)
        except Halt as halt:
            records("send", f"the send halted: {halt.reason}", state=self._state(name))
            return self._ended(records, run, f"its send halted: {halt.reason}", FAILED)
        seconds = self._clock.monotonic() - went
        records("send", f"{name} is {state}", state=str(state), seconds=seconds)
        if state is not OrderState.ACKNOWLEDGED:
            return self._ended(records, run, f"its order is {state}", FAILED)
        failed = [] if self._listed(path, records, name, went) else ["listed"]
        if cancel:
            cancelled = self._cancelled(path, records, run, name, session)
            if cancelled is None:
                return FAILED
            failed += [] if cancelled else ["settled"]
        failed += [] if self._timed(path, records, session) else ["lists"]
        if records.lost:
            failed.append("a record")
        said = f", and {', '.join(failed)} failed" if failed else ""
        return self._ended(
            records, run, f"the run took every step{said}", FAILED if failed else DONE
        )

    def _listed(self, path: OrderPath, records: _Records, name: str, went: float) -> bool:
        """Read the order list until it holds the order, and look the order up by its id."""
        since = self._clock.now() - timedelta(minutes=1)
        until = self._clock.monotonic() + _LIST_WAIT.total_seconds()
        listed: float | None = None
        tries = 0
        while listed is None and self._clock.monotonic() <= until:
            tries += 1
            try:
                found = path.orders(since)
            except (Halt, BrokerUnavailable) as failed:
                records("listed", f"a read of the order list failed: {_reason(failed)}")
                return False
            if any(row.client_order_id == name for row in found.orders):
                listed = self._clock.monotonic() - went
            else:
                self._sleep(_LIST_POLL.total_seconds())
        if listed is None:
            records("listed", f"{name} was not listed within {_LIST_WAIT}", tries=tries)
            return False
        records("listed", f"{name} listed {listed:.3f} s after its submit", seconds=listed)
        broker = self._view().orders[name].broker_order_id
        if broker is None:
            records("lookup", f"{name} has no broker's id in the journal")
            return False
        asked = self._clock.now()
        try:
            ack = path.lookup(broker)
        except (Halt, BrokerUnavailable) as failed:
            records("lookup", f"the lookup failed: {_reason(failed)}")
            return False
        given = None if ack.order is None else ack.order.client_order_id
        same = given == name
        said = "names the order's own id" if same else "does not name the order's own id"
        try:
            stored: str | None = records.keep(OrderLookup(name, None, asked, None, ack)).key
        except Exception as error:
            # The lookup is the run's own measurement, which no journal entry names, so a lost
            # copy fails the run and stops none of its steps.
            records.lost = True
            stored = None
            said += f", and its answer was not stored: {_reason(error)}"
        records("lookup", f"the lookup by the broker's id {said}", same=same, stored=stored)
        return same

    def _cancelled(
        self, path: OrderPath, records: _Records, run: int, name: str, session: Session
    ) -> bool | None:
        """Cancel at close−13, then look up until the cancel settles. `None` where it halted."""
        self._wait_until(to_utc(session.day, CANCEL_AT))
        state = self._view().orders[name].state
        if state not in (OrderState.ACKNOWLEDGED, OrderState.PARTLY_FILLED):
            records("cancel", f"{name} is {state}, so no cancel goes out", state=str(state))
            return True
        sent = self._clock.now()
        try:
            outcome = path.cancel(name, run, records.keep, SUITE_STAGE, records.started_at)
        except Halt as halt:
            records("cancel", f"the cancel halted: {halt.reason}", state=self._state(name))
            return None
        records(
            "cancel", f"{name} is {outcome.state}", state=str(outcome.state), answer=outcome.said
        )
        until = sent + CANCEL_LIMIT + timedelta(minutes=1)
        state = outcome.state
        while state is OrderState.CANCEL_SENT and self._clock.now() <= until:
            self._sleep(_POLL.total_seconds())
            try:
                state, said = path.cancel_lookup(
                    name, records.keep, SUITE_STAGE, records.started_at
                )
            except Halt as halt:
                records("settled", f"the cancel's lookup halted: {halt.reason}")
                return None
        seconds = (self._clock.now() - sent).total_seconds()
        if state is OrderState.CANCEL_SENT:
            records("settled", f"the cancel of {name} did not settle by {until.isoformat()}")
            return False
        if state in (OrderState.ACKNOWLEDGED, OrderState.PARTLY_FILLED):
            records(
                "settled",
                f"the broker refused the cancel, so {name} works until the close",
                state=str(state),
            )
            return False
        records(
            "settled",
            f"{name} is {state}, {seconds:.0f} s after its cancel",
            state=str(state),
            seconds=seconds,
        )
        return True

    def _timed(self, path: OrderPath, records: _Records, session: Session) -> bool:
        """Time a full order list of the session `LISTS` times."""
        seconds: list[float] = []
        whole: list[bool] = []
        for _ in range(LISTS):
            began = self._clock.monotonic()
            try:
                found = path.orders(session.open)
            except (Halt, BrokerUnavailable) as failed:
                records("lists", f"a full order list failed: {_reason(failed)}", seconds=seconds)
                return False
            seconds.append(self._clock.monotonic() - began)
            whole.append(found.whole)
        said = f"the longest of {LISTS} full order lists took {max(seconds):.3f} s"
        records("lists", said, seconds=seconds, whole=whole)
        return all(whole)

    def _ended(self, records: _Records, run: int, reason: str, code: int) -> int:
        """Journal the run's end, and return `code`, or `FAILED` where the end was not journaled.

        A run with an order unsettled, such as one in doubt, ends with no record of
        its end, so no later run starts until the owner releases it.
        """
        view = self._view()
        if left := [
            o.client_order_id
            for o in view.suites[run].orders
            if _unsettled(view, o.client_order_id)
        ]:
            records(
                "end",
                f"{reason}, and {', '.join(left)} is unsettled, so the run has no record of its "
                "end until the owner releases it",
                code=FAILED,
            )
            return FAILED
        try:
            recorded(
                self._account,
                view,
                lambda v: None if run in v.suite_ends else SuiteEndEntry(run, False, reason),
                _quiet,
            )
        except Halt as halt:
            records("end", f"the run's end was not journaled: {halt.reason}", code=FAILED)
            return FAILED
        # A step's record lost before this one already counts as a failed step.
        records("end", reason, code=code)
        return FAILED if records.lost else code

    # Paging

    def pages(self, page: int) -> int:
        """Read the orders and activities in pages of `page` rows and whole, and compare them.

        `_compared` says what each list's two reads show. A list cut short is unmeasured unless
        the rows it kept already show a difference.
        """
        now = self._clock.now()
        records = self._records(self._deployment, self._run, now.replace(microsecond=0))
        try:
            self._paper()
            if self._paged is None:
                raise _Refused("the run builds no broker with smaller pages")
            session = load_sessions().opened_by(now)
            if now <= session.close:
                raise _Refused(f"the session closes at {session.close.isoformat()}, after now")
            opened = self._view().opened_at
            if opened is None:
                raise _Refused("the journal holds no opening, so there is nothing to read")
            small = self._account.path(self._paged(page), _quiet)
            whole = self._account.path(self._brokers(now), _quiet)
        except Exception as refused:
            # Nothing is journaled or sent, whatever stopped the read.
            records("refused", _reason(refused))
            return UNRUN
        held = True
        for what, read in (
            ("orders", lambda p: _order_ids(p.orders(opened))),
            ("activities", lambda p: _record_ids(p.activities(opened))),
        ):
            try:
                (rows, paged_whole), (all_rows, all_whole) = read(small), read(whole)
            except (Halt, BrokerUnavailable) as failed:
                records(what, f"a read failed: {_reason(failed)}")
                held = False
                continue
            said, same, measured = _compared(page, rows, paged_whole, all_rows, all_whole)
            records(
                what,
                said,
                same=same,
                measured=measured,
                rows=len(all_rows),
                whole=all_whole,
                paged_rows=len(rows),
                paged_whole=paged_whole,
                page=page,
            )
            held = held and bool(same) and measured
        return DONE if held and not records.lost else FAILED

    # Release

    def release(self, run: int, reason: str) -> int:
        """End run `run`, which left no record of its end, once each of its orders is settled."""
        try:
            self._paper()
            if not reason or len(reason) > REASON_LIMIT:
                raise _Refused(f"a release gives a reason of 1 to {REASON_LIMIT} characters")
            view = self._view()
            entry = view.suites.get(run)
            if entry is None:
                raise _Refused(f"entry {run} is no contract-suite run")
        except (_Refused, Halt) as refused:
            now = self._clock.now().replace(microsecond=0)
            self._records(self._deployment, self._run, now)("refused", _reason(refused))
            return UNRUN
        # Each release keeps its records in a folder of its own start, beside the run's.
        now = self._clock.now().replace(microsecond=0)
        records = self._records(entry.deployment, entry.run, now)
        # A release run again finds the run's end and changes nothing.
        if run in view.suite_ends:
            records("released", f"run {run} has a record of its end already")
            return FAILED if records.lost else DONE
        left = [o.client_order_id for o in entry.orders if _unsettled(view, o.client_order_id)]
        if left:
            try:
                path = self._account.path(self._brokers(entry.started_at), _quiet)
            except Exception as failed:
                records("released", f"no broker was built: {_reason(failed)}")
                return FAILED
            for name in left:
                try:
                    settled = path.settle(name, records.keep, SUITE_STAGE, entry.started_at)
                except Halt as halt:
                    records("released", f"{name} was not settled: {halt.reason}")
                    return FAILED
                records("settle", f"{name} is {settled.state}", state=str(settled.state))
            view = self._view()
            if still := [n for n in left if _unsettled(view, n)]:
                records("released", f"{', '.join(still)} stays unsettled, so run {run} is not")
                return FAILED
        try:
            recorded(
                self._account,
                view,
                lambda v: None if run in v.suite_ends else SuiteEndEntry(run, True, reason),
                _quiet,
            )
        except Halt as halt:
            records("released", f"the release was not journaled: {halt.reason}")
            return FAILED
        records("released", f"run {run} is released: {reason}")
        return FAILED if records.lost else DONE

    # What a run reads

    def _records(self, deployment: str, run: str, started_at: datetime) -> _Records:
        return _Records(self._storage, deployment, run, started_at, self._clock, self._out)

    def _view(self) -> View:
        return self._account.view(_quiet)

    def _state(self, name: str) -> str:
        found = self._view().orders.get(name)
        return "unjournaled" if found is None else str(found.state)

    def _paper(self) -> None:
        if self._mode is not Mode.PAPER:
            raise _Refused(f"a contract-suite run is the paper account's, not {self._mode}'s")

    def _session(self, now: datetime) -> Session:
        self._paper()
        session = load_sessions().opened_by(now)
        if now > session.close:
            raise _Refused(
                f"no session is open at {now.isoformat()}, so the run starts after the next open"
            )
        start_after = to_utc(session.day, START_AFTER)
        if now <= start_after:
            raise _Refused(
                f"it starts after {_minutes(START_AFTER)} of the session of "
                f"{session.day.isoformat()}, {start_after.isoformat()}, so the decision it "
                "takes is the session's last"
            )
        send_by = to_utc(session.day, SEND_BY)
        if now >= send_by:
            raise _Refused(
                f"its order goes out by {_minutes(SEND_BY)} of the session of "
                f"{session.day.isoformat()}, {send_by.isoformat()}, which has passed"
            )
        return session

    def _may_start(self, view: View) -> None:
        """Refuse while an earlier run has no end or an order of a run has not ended."""
        if open_runs := [n for n in view.suites if n not in view.suite_ends]:
            raise _Refused(
                f"run {', '.join(map(str, open_runs))} has no record of its end, so the owner "
                "releases it first, once each of its orders is settled"
            )
        if working := [name for name, order in view.live.items() if order.intent.strategy == SUITE]:
            raise _Refused(f"an earlier run's order {', '.join(working)} has not ended")

    def _qty(self, view: View, side: str) -> Decimal:
        held = view.account_book.positions_by_strategy.get(SUITE, {}).get(INSTRUMENT, Decimal(0))
        if side == "buy":
            if held:
                raise _Refused(f"an earlier run holds {held} {INSTRUMENT}, which `sell` sells")
            return Decimal(1)
        if held <= 0:
            raise _Refused(f"no earlier run holds {INSTRUMENT} to sell")
        return -held

    def _stress(self) -> str:
        """The deployment's strategy whose stress record holds the run's order to the caps."""
        for strategy in sorted(self._strategies, key=lambda s: s.name):
            if INSTRUMENT in strategy.instruments:
                return strategy.name
        raise _Refused(f"no strategy of the deployment trades {INSTRUMENT}, so no stress record")

    def _decision(self, session: Session, since: datetime) -> tuple[int, DecisionEntry]:
        """Wait for the session's first decision at or after `since`, whose files the orders read.

        The gate reads the age of the decision's quote at the send, and the
        session decides every 20 minutes, so an earlier decision's quote could be
        up to 20 minutes old and past the strategy's maximum age. A decision
        made after the run starts was quoted at most a few seconds before it is
        journaled. A run starts after close−40, so the one decision it can take
        is close−20's.
        """
        send_by = to_utc(session.day, SEND_BY)
        while True:
            view = self._view()
            later = [
                (seq, entry)
                for seq, entry in view.decisions.items()
                if entry.decision_at >= since
                and load_sessions().opened_by(entry.decision_at).day == session.day
            ]
            if later:
                return min(later, key=lambda found: found[0])
            if self._clock.now() >= send_by:
                raise _Refused(
                    f"the journal holds no decision of {session.day.isoformat()} made after "
                    f"the run started at {since.isoformat()}, by {_minutes(SEND_BY)}, so "
                    "nothing is sent"
                )
            self._sleep(_POLL.total_seconds())

    def _all_off(self, path: OrderPath) -> None:
        """Refuse while any of the deployment's strategies is on."""
        if on := [s.name for s in self._strategies if path.off(s.name) is None]:
            raise _Refused(f"strategy {', '.join(on)} is on, so the run sends nothing")

    def _started(self, entry: SuiteEntry) -> int:
        """Journal the run, once the view it goes on still lets it start.

        Two runs started seconds apart each pass their checks before either is
        journaled, so the checks run again on each view the entry goes on, and
        the later run is refused rather than sending a second order. Two runs
        started before the same decision share a start, and so an order id. An
        entry of this run found on any view is another process's, because the
        journal takes a write it answered late as this writer's own and raises
        nothing, so it is refused too.
        """

        def decide(view: View) -> SuiteEntry | None:
            found = _run_of(view, entry)
            if found is not None:
                raise _Refused(f"another process journaled this run, as run {found}")
            # A run journaled since holds no end or an order working until the close, since
            # every run's order goes out before close−16, so what the run holds is unchanged.
            self._may_start(view)
            # The path would halt the run's one order, and leave the run open for the owner.
            read = view.decisions[entry.decision].read
            if moved := [seq for seq in view.outside_fills if seq > read]:
                raise _Refused(
                    f"entry {moved[0]}, an outside_fill, moved the book after the decision's read "
                    f"of the broker at entry {read}, so run it again in the next session"
                )
            if disputed := [one.seq for one in view.disputes if one.seq > read]:
                raise _Refused(
                    f"entry {disputed[0]} says a fill is in dispute, after the decision's read of "
                    f"the broker at entry {read}, so run it again in the next session"
                )
            return entry

        view = recorded(self._account, self._view(), decide, _quiet)
        found = _run_of(view, entry)
        if found is None:
            raise Halt("the journal does not hold the run after it was recorded")
        return found

    def _wait_until(self, at: datetime) -> None:
        while (left := (at - self._clock.now()).total_seconds()) > 0:
            self._sleep(min(left, _POLL.total_seconds()))


def _run_of(view: View, entry: SuiteEntry) -> int | None:
    return next((seq for seq, held in view.suites.items() if held == entry), None)


def _unsettled(view: View, name: str) -> bool:
    found = view.orders.get(name)
    return found is None or found.state in UNSETTLED


def _quiet() -> None:
    pass


def _reason(error: BaseException) -> str:
    if isinstance(error, (Halt, _Refused)) and error.reason:
        return error.reason
    return f"{type(error).__name__}: {error}" if str(error) else type(error).__name__


def _minutes(at: BeforeClose) -> str:
    return f"close−{at.minutes}"


def _order_ids(read: OrdersRead) -> tuple[list[str], bool]:
    """A read's order ids in the order it listed them, and whether the read is whole."""
    return [order.broker_order_id for order in read.orders], read.whole


def _record_ids(read: RecordsRead) -> tuple[list[str], bool]:
    """A read's record ids in the order it listed them, and whether the read is whole."""
    return [record.record_id for record in read.records], read.whole


def _twice(ids: Sequence[str]) -> str | None:
    """The first id that `ids` holds a second time, or `None`."""
    seen: set[str] = set()
    for found in ids:
        if found in seen:
            return found
        seen.add(found)
    return None


def _compared(
    page: int, rows: list[str], paged_whole: bool, all_rows: list[str], all_whole: bool
) -> tuple[str, bool | None, bool]:
    """The line for one list read in pages of `page` and whole, whether the two reads are the
    same, and whether they measured the paging rules.

    1. An id that either read holds twice is a difference, whatever `whole` says. The
       adapter keeps a page that repeats an id, and a repeat is how a broken paging rule
       shows, which a larger page can hide, so the line names no page to rerun with.
    2. Otherwise, where a read is not whole, the rows it kept are compared with the same
       number of rows at the start of the other read, since both list oldest first. Where
       they differ, a row is missing or out of place, which is a difference too. A row
       booked between the two reads shows the same way, and the line names both.
    3. Otherwise a read that is not whole leaves the list unmeasured, with `None` for whether
       the two are the same. A read cut short by the call's deadline, its size or the run's
       request budget says nothing more about the paging rules. Where only the read in pages was
       cut short, the line names the largest page, of at most `RERUN_PAGE`, that still reads the
       list in more than one page, and says where no such page reads it in fewer requests than
       `page` did. Where the whole read was cut short, the list's length is unknown, so it names
       none, and a list of one row or none fits in one page of any size, so it names none
       either.
    4. Otherwise the two are compared, and two reads that each fit in one page measure nothing.
    """
    said = f"{len(rows)} rows in pages of {page} and {len(all_rows)} read whole"
    paged_twice, whole_twice = _twice(rows), _twice(all_rows)
    broken = "so the broker broke a paging rule, which a rerun with a larger page can hide"
    if paged_twice is not None or whole_twice is not None:
        if paged_twice is not None and whole_twice is not None:
            which = f"each read holds an id twice, {paged_twice} in pages and {whole_twice} whole"
        elif paged_twice is not None:
            which = f"the read in pages holds {paged_twice} twice"
        else:
            which = f"the whole read holds {whole_twice} twice"
        return f"{said}, not the same: {which}, {broken}", False, True
    if not (paged_whole and all_whole):
        # The rows the cut read kept, or where both were cut short the rows both kept. A cut
        # read that kept more rows than the whole one holds a row the other lacks.
        if all_whole:
            kept = len(rows)
        elif paged_whole:
            kept = len(all_rows)
        else:
            kept = min(len(rows), len(all_rows))
        if rows[:kept] != all_rows[:kept]:
            return (
                f"{said}, not the same: the reads disagree within their first {kept} rows, so a "
                "paging rule broke or a row was booked between the reads",
                False,
                True,
            )
    if not all_whole:
        also = ", and so was the read in pages" if not paged_whole else ""
        return (
            f"{said}, unmeasured: the whole read was cut short{also}, so how many rows the "
            "list holds is unknown and no page is named to rerun with",
            None,
            False,
        )
    if not paged_whole:
        if len(all_rows) < 2:
            return (
                f"{said}, unmeasured: the read in pages was cut short, and {len(all_rows)} "
                "rows fit in one page of any size, which measures nothing",
                None,
                False,
            )
        rerun = min(RERUN_PAGE, len(all_rows) - 1)
        if rerun > page:
            again = " to measure this list"
        else:
            again = (
                f", though no page of at most {RERUN_PAGE} that measures this list reads it in "
                f"fewer requests than pages of {page}, so the rerun may be cut short again"
            )
        return (
            f"{said}, unmeasured: the read in pages was cut short, so rerun with "
            f"--page {rerun}{again}",
            None,
            False,
        )
    same = rows == all_rows
    measured = max(len(rows), len(all_rows)) > page
    said += f", {'the same' if same else 'not the same'}"
    if not measured:
        said += f", and {page} rows a page reads them in one page, which measures nothing"
    return said, same, measured
