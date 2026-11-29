"""The kill switch's pass: once the account's switch is pulled, cancel what rests at the broker.

docs/design.md's `### Rule 10: the kill switch is a blob` gives the rules, and
docs/architecture/06-runtime.md's `##### What happens after a pull` the steps.
The receive loop keeps one handler of each execution instance for this pass
alone, runs it once at every start and on every event of the switch's key, and
runs it again until it says the cancels are done, as `runtime/loop/receive.py`
says. One pass goes in six steps.

1. **It reads the switch.** An absent switch ends the pass done, with nothing
   journaled. Any other answer, a timeout included, reads as pulled and halts
   with the reason "kill switch unreadable", which the loop alarms and tries
   again. The blob's tag names the pull the pass serves.
2. **It reads the broker's open orders**, stores the list under the decision
   the broker is built for, at `orders-<n>.json` under `SWITCH_STAGE`, and
   journals a `read` naming it before any value in it is used. A read that
   fails, or does not come whole, still lets the pass cancel every order the
   journal holds open, so an empty or failed answer never reads as nothing to
   cancel.
3. **It cancels each order the journal holds acknowledged or partly filled**,
   whether or not the read lists it, through `OrderPath.cancel`, which journals
   the cancel before the broker's call. So a read that lists nothing, and one
   that disagrees with the journal, leave no such order uncancelled. An
   order is cancelled once in each process for each pull, since the repeat of
   a cancel the broker refused or did not answer, with its written number, is
   #150's. A cancel names as its cause the newest entry the pass read, because
   no entry records the pull until #203's command journals it.
4. **A take that finds the account's lease held ends the pass with a wait.**
   `core.Waiting` carries the lease's key, the holder's words, the lease's
   `taken` and this handler's clock at the take, and the loop tries the pass
   again on its ticker. The take comes before the cancel's entry, so no answer
   of the broker's is left unjournaled. The pass after the wait reads the
   journal again, and an order whose cancel is journaled is not sent again.
5. **It reads the broker again where it cancelled anything**, and looks up by
   the broker's id each order left `CancelSent` that the read no longer lists,
   storing each answer before it is judged.
6. **It journals `switch_done`** naming the switch's tag and that read, only
   where the read came whole and listed no open order and the journal holds no
   order that has not ended. One already journaled for the tag is not written
   again.

A pass that is not done, because a cancel is pending, an order is in doubt or a
send stopped at the switch has not journaled its orders `Abandoned` yet, says so,
and the loop runs it again. A pass that meets a fault halts, naming each fault
and the broker's own console, and the loop alarms and runs it again. Three
faults are what the cut of #150's item 1 leaves to that issue, each needing an
entry of a kind the fold does not hold yet.

1. A row the broker lists that the journal does not hold, stamped or not.
2. A row whose order the journal holds in doubt, which a cancel could reach by the
   row's id.
3. A cancel the broker refused, or one this process already sent for this pull,
   which only a repeat would send again.

Where the journal's entries cannot be read, or the store cannot take a write,
no cancel goes out, because `OrderPath.cancel` journals every cancel first and
`Account.view` halts on a journal it cannot read.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import datetime

from ithildinruntime.core import (
    SWITCH_STAGE,
    BlobMissing,
    BlobStore,
    Broker,
    BrokerUnavailable,
    Clock,
    Halt,
    OrdersRead,
    OrderState,
    StageKind,
    StageRun,
    Storage,
    StoreError,
    Waiting,
    account_lease_key,
    error_name,
    kill_switch_key,
    switch_read_key,
)
from ithildinruntime.journal import ReadEntry, SwitchDoneEntry, View

from .account import Account, StageRecord
from .lease import LeaseHeld
from .order_path import OrderPath
from .patience import code_of
from .sync import keeper, recorded

__all__ = ["FORMAT", "KillSwitch"]

# The format of the files the pass stores, the broker's list of open orders.
FORMAT = 1

# An order the broker took and has not finished, which a cancel can reach.
_ACCEPTED = frozenset({OrderState.ACKNOWLEDGED, OrderState.PARTLY_FILLED})

# Where a person cancels when the platform cannot.
_CONSOLE = (
    "Cancel each order still open in the account at the broker's own site, and leave the "
    "kill switch pulled"
)


class KillSwitch:
    """The pass the loop's kept handler runs for one account's kill switch.

    `brokers` builds the broker for a decision's time, or is the `Halt` that
    says why this run has none. `decisions` are the plan's decision times in
    order. The broker is built for the newest one at or before the clock's
    time, or the first one where the clock reads earlier, because a simulated
    broker prices its account by a decision.
    """

    def __init__(
        self,
        account: Account,
        brokers: Callable[[datetime], Broker] | Halt,
        store: BlobStore,
        storage: Storage,
        clock: Clock,
        *,
        decisions: tuple[datetime, ...],
        deployment: str,
        run: str,
        release: str,
        config_hashes: dict[str, str],
    ) -> None:
        self._account = account
        self._brokers = brokers
        self._store = store
        self._clock = clock
        self._decisions = tuple(sorted(decisions))
        self._deployment = deployment
        self._run_name = run
        self._run = StageRun(
            storage,
            format=FORMAT,
            stage=SWITCH_STAGE,
            kind=StageKind.CAPTURING,
            deployment=deployment,
            run=run,
            release=release,
            config_hashes=config_hashes,
        )
        # Nothing here raises while it is built, so an alias no key can hold halts each pass.
        try:
            self.key = kill_switch_key(account.alias)
            self.lease_key = account_lease_key(account.alias)
            self._unnamed: Halt | None = None
        except ValueError:
            self.key = self.lease_key = f"accounts/{account.alias}/switch.json"
            self._unnamed = Halt(
                f"the account {account.alias!r} is no alias a switch is kept under"
            )
        # Each order this process has cancelled, by the pull's tag, so no pass sends a second.
        self._sent: set[tuple[str, str]] = set()
        self._lock = threading.Lock()

    def __call__(self, report: Callable[[], None]) -> bool:
        """Run one pass, and say whether the switch is absent or its cancels are done.

        It raises `core.Waiting` on a lease another handler holds, and `Halt`
        on any fault, naming each one and the broker's own console.
        """
        if self._unnamed is not None:
            raise Halt(f"{self._unnamed.reason}. {_CONSOLE}")
        tag = self._switch(report)
        if tag is None:
            return True
        if isinstance(self._brokers, Halt):
            raise Halt(
                f"the kill switch is pulled and this run has no broker, since "
                f"{self._brokers.reason}, so the platform cancels nothing. {_CONSOLE}"
            )
        account = self._account
        at = self._at()
        try:
            account.settle(report)
        except Halt as halt:
            # What the account still owes its journal stops no cancel, as a cancel's own
            # settle says, and it joins the pass's faults.
            owed = [halt.reason]
        else:
            owed = []
        path = account.path(self._brokers(at), report)
        decision = self._run.decision(at, report)
        keep = keeper(decision, self._deployment, self._run_name, SWITCH_STAGE, at)
        view = account.view(report)
        faults: list[str] = list(owed)
        view, first, seq = self._read(path, decision, view, at, faults, report)
        cause = view.through.seq if seq is None else seq
        sent = self._cancel(path, view, tag, cause, keep, at, faults)
        view = account.view(report)
        read, seq = first, seq
        if sent:
            view, read, seq = self._read(path, decision, view, at, faults, report)
        if read is not None:
            view = self._settle(path, view, read, keep, at, faults, report)
            self._unserved(view, read, tag, faults)
        done = read is not None and read.whole and not read.orders and not view.live
        if done and seq is not None and tag not in view.switched:
            recorded(account, view, lambda v: _done(v, tag, seq), report)
        if faults:
            raise Halt(f"the kill switch's cancels are not done: {'; '.join(faults)}. {_CONSOLE}")
        return done

    # The steps

    def _switch(self, report: Callable[[], None]) -> str | None:
        """The switch's tag where it is pulled, `None` where no blob stands, or a halt."""
        tries = self._account.tries(report)
        try:
            return tries(lambda: self._store.head(self.key)).etag
        except BlobMissing:
            return None
        except StoreError as error:
            raise Halt(f"kill switch unreadable: {code_of(error)}") from None
        except Exception as error:
            raise Halt(f"kill switch unreadable: {code_of(error)}") from None

    def _at(self) -> datetime:
        """The decision the broker is built for: the newest at or before now, or the first."""
        if not self._decisions:
            raise Halt("the run's plan holds no decision, so no broker can be built for the pass")
        now = self._clock.now()
        before = [at for at in self._decisions if at <= now]
        return before[-1] if before else self._decisions[0]

    def _read(
        self,
        path: OrderPath,
        decision,
        view: View,
        at: datetime,
        faults: list[str],
        report: Callable[[], None],
    ) -> tuple[View, OrdersRead | None, int | None]:
        """Read the broker's open orders, store them and journal the `read`, or say why not."""
        try:
            orders = path.open_orders()
        except (Halt, BrokerUnavailable) as failed:
            faults.append(f"the broker's open orders could not be read: {_said(failed)}")
            return view, None, None
        key_of = lambda n: switch_read_key(self._deployment, self._run_name, at, n)  # noqa: E731
        try:
            ref = decision.fresh(key_of, OrdersRead, orders).ref
        except Halt as halt:
            faults.append(f"the broker's open orders were not stored: {halt.reason}")
            return view, None, None
        try:
            came = min([self._clock.now(), *(page.at for page in orders.received)])
        except Exception:
            came = orders.received[0].at

        def entry(v: View) -> StageRecord | None:
            if any(one.ref == ref for one in v.reads.values()):
                return None
            return ReadEntry(SWITCH_STAGE, at, ref, came)

        view = recorded(self._account, view, entry, report)
        seq = next(n for n, one in view.reads.items() if one.ref == ref)
        if not orders.whole:
            faults.append(f"the broker's open orders did not come whole, as {ref.key}")
            return view, None, seq
        return view, orders, seq

    def _cancel(
        self,
        path: OrderPath,
        view: View,
        tag: str,
        cause: int,
        keep,
        at: datetime,
        faults: list[str],
    ) -> bool:
        """Cancel each order the journal holds acknowledged, whatever the broker's read listed.

        It says whether any cancel was tried, and raises `core.Waiting` on a held lease.
        """
        tried = False
        for name, order in sorted(view.live.items()):
            if order.state not in _ACCEPTED or order.broker_order_id is None:
                continue
            with self._lock:
                if (tag, name) in self._sent:
                    faults.append(
                        f"the order {name}, the broker's {order.broker_order_id}, is still "
                        "working after this pull's cancel, which is not sent again"
                    )
                    continue
            try:
                outcome = path.cancel(name, cause, keep, SWITCH_STAGE, at)
            except LeaseHeld as held:
                raise Waiting(
                    f"the kill switch's cancel of {name} waits on the account's lease: "
                    f"{held.reason}",
                    key=self.lease_key,
                    holder=held.holder,
                    taken=held.taken,
                    seen=held.seen,
                ) from None
            except Halt as halt:
                tried = True
                self._mark(tag, name)
                faults.append(halt.reason)
                continue
            except Exception as error:
                tried = True
                self._mark(tag, name)
                faults.append(f"the cancel of {name} raised {error_name(error)}")
                continue
            tried = True
            self._mark(tag, name)
            if outcome.state in _ACCEPTED:
                # The broker refused it, or the order's copy shows it working.
                faults.append(outcome.said)
        return tried

    def _settle(
        self,
        path: OrderPath,
        view: View,
        read: OrdersRead,
        keep,
        at: datetime,
        faults: list[str],
        report: Callable[[], None],
    ) -> View:
        """Look up each order left `CancelSent` that the read no longer lists."""
        listed = {row.broker_order_id for row in read.orders}
        looked = False
        for name, order in sorted(view.live.items()):
            if order.state is not OrderState.CANCEL_SENT or order.broker_order_id in listed:
                continue
            try:
                path.cancel_lookup(name, keep, SWITCH_STAGE, at)
            except Halt as halt:
                faults.append(halt.reason)
            except Exception as error:
                faults.append(f"the lookup of {name} raised {error_name(error)}")
            looked = True
        return self._account.view(report) if looked else view

    def _unserved(self, view: View, read: OrdersRead, tag: str, faults: list[str]) -> None:
        """Name each row the read lists that no cancel of this pass can reach."""
        for row in read.orders:
            held = view.acknowledged(row.broker_order_id)
            if held is None and row.client_order_id is not None:
                held = view.orders.get(row.client_order_id)
            if held is None:
                faults.append(
                    f"the broker lists its order {row.broker_order_id} open, which the journal "
                    "does not hold, so the platform does not cancel it"
                )
            elif held.state is OrderState.IN_DOUBT:
                faults.append(
                    f"the broker lists the order {held.intent.client_order_id}, the broker's "
                    f"{row.broker_order_id}, which the journal holds in doubt, so the platform "
                    "does not cancel it"
                )
            elif held.state not in _ACCEPTED and held.state is not OrderState.CANCEL_SENT:
                faults.append(
                    f"the broker lists the order {held.intent.client_order_id}, the broker's "
                    f"{row.broker_order_id}, open, which the journal holds {held.state}, so the "
                    "platform does not cancel it"
                )

    def _mark(self, tag: str, name: str) -> None:
        with self._lock:
            self._sent.add((tag, name))


def _done(view: View, tag: str, read: int) -> StageRecord | None:
    """The done entry, unless the journal holds one for the tag or an order has not ended."""
    if tag in view.switched or view.live:
        return None
    return SwitchDoneEntry(tag, read)


def _said(error: BaseException) -> str:
    if isinstance(error, Halt):
        return error.reason
    return f"{error}"
