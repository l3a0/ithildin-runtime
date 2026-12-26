"""The kill switch's pass: once the account's switch is pulled, cancel what rests at the broker.

docs/design.md's `### Rule 10: the kill switch is a blob` gives the rules, and
docs/architecture/06-runtime.md's `##### What is built of the pull` the steps
built so far. The receive loop keeps one handler of each execution instance for
this pass alone, runs it once at every start before the run's stop and on every
event of the switch's key, and runs it again until it says the cancels are done, as
`runtime/loop/receive.py` says. One pass goes in nine steps, of which the
sixth can end the pass early.

1. **It reads the switch**, through `core.read_kill_switch`. An absent switch
   ends the pass done, with nothing journaled. Any other answer, a timeout
   included, reads as pulled and halts with the reason "kill switch
   unreadable", which the loop alarms and tries again. The blob's tag and the
   time the store says it stored it name the pull, since two pulls of the same
   bytes can share a tag. Where the run's plan holds no decision, no broker
   can be built. On a day with no session, such as a weekday market holiday, a
   pull the journal already holds done, with no order open since, then ends the
   pass done. Any other pull, and any pull on an open day whose plan holds no
   decision, halts with the reason "the run's plan holds no decision".
2. **It reads the broker's open orders**, stores the list under the decision
   the broker is built for, in a folder named for the pull under
   `SWITCH_STAGE`, at the pass's own time, and journals a `read` naming it
   before any value in it is used. So each pass of each pull has keys of its own. A read that
   fails, or does not come whole, still lets the pass cancel every order the
   journal holds open, so an empty or failed answer never reads as nothing to
   cancel.
3. **It looks up each order the journal holds in doubt**, through
   `OrderPath.settle`, so one the broker holds is acknowledged before the
   cancels, and one the broker took and then rejected with nothing filled is
   journaled rejected and needs no cancel, unless its list row shows a fill,
   or a state other than working, pending a cancel or rejected. A lookup that
   leaves an order in doubt is named, apart from one whose time in force ran
   out and that the broker's whole list omits, which step 8 comes back to.
4. **It cancels each order the journal holds acknowledged or partly filled**,
   whether or not the read lists it, through `OrderPath.cancel`, which journals
   the cancel before the broker's call. So a read that lists nothing, and one
   that disagrees with the journal, leave no such order uncancelled. A cancel
   that never reached its entry, such as one whose lease the store would not
   take, leaves the order as it was, so the next pass sends it. A cancel the
   broker refused leaves the order working, so the next pass, 10 seconds
   later, sends it again, and below the limit the refusal is no fault, so
   nothing pages meanwhile. A cancel whose answer was lost goes again in the
   same call where its lookup's stored copy shows the order working with no
   cancel pending. The limit, which the order path asks on the journal it
   reads under the lease, so a restart or a second instance meets it too,
   sends no cancel in two cases.
    1. The pull has sent the order `core.KILL_SWITCH_CANCELS` cancels, a
       refused one counting as one. The pull's cancels of an order are each
       `cancel` whose cause names a `read` stored in the pull's own folder, an
       open-orders read or a lookup, and each `row_cancel` of its broker id
       whose `read` is the pull's. A cancel names as its cause the pass's own
       `read`, or the pull's newest read of the broker's open orders where this
       pass's read failed, chosen on that same view under the lease, and a
       repeat of a lost cancel names its lookup's. So a pair's, a plan's or an
       earlier pull's cancel counts for none.
    2. Any refused cancel of the order while no read of the pull stands, as
       while every read of the broker's open orders fails, since none can be
       told apart.
   A cancel sent while no read of the pull stands names the journal's newest
   entry, so it cannot be told from another caller's, and it does not count.
   Where the broker refuses it and a later read succeeds, the pull sends the
   order at most one cancel past the limit, which errs toward cancelling.
5. **It cancels by the broker's id each row a read lists, whole or not, that no
   cancel by client order id reaches**, through `OrderPath.cancel_row`, which journals a
   `row_cancel` first. Those are a row the journal does not hold, stamped or
   not, a row of an order it holds ended or `Lost`, and a row of an order the
   lookup of step 3 left in doubt, which stays in doubt. A row under an id the
   journal refuses is named and left for the broker's own site, since a cancel
   keyed by that id meets the same refusal. Such a cancel goes out again after
   the broker refuses it, within the same limit, and none while an earlier one
   of the id is pending, ruled on the journal read under the lease, so one whose
   answer was lost pages at its deadline. It ends no hold an `unmatched_order` keeps.
6. **A take that finds the account's lease held ends the pass with a wait.**
   `core.Waiting` carries the lease's key, the holder's words, the lease's
   `taken` and this handler's clock at the take, and the loop tries the pass
   again on its ticker. The take comes before the cancel's entry, so no answer
   of the broker's is left unjournaled. The pass after the wait reads the
   journal again, and an order whose cancel is pending is not sent again, while
   step 4's rule decides one the broker refused. Where a cancel is already
   late, or the pass met a fault before the take, it ends instead with
   `core.Overdue` carrying the wait, as below.
7. **It reads the broker again where it tried any cancel**, and looks up by
   the broker's id each order left `CancelSent` that the read no longer lists,
   and each row whose cancel by its id is pending, where the read came whole,
   storing each answer before it is judged. A lookup that settles nothing is named, since
   the broker lists no such order open. Each row the read still lists that no
   cancel by client order id serves is named, so it alarms until its cancel
   settles, apart from one whose refused cancel the next pass sends again within
   the limit.
8. **It gives up each order step 3 left for here**, once nothing else is open:
   the newest read came whole and listed no open order, no cancel is pending
   and each order the journal holds live is one of these. `OrderPath.settle`
   asks for the broker's list again and reads back every stored read of the
   broker since the order's `sending` before it journals `lost` and pages. One
   store read for each can take minutes on an order that spanned a day of these
   passes, so it holds back no cancel. While anything else is open the pass
   names the order and halts, and a later one judges whether to give it up.
9. **It journals `switch_done`** naming the pull and that read, only where the
   read came whole and listed no open order, the journal holds no order that
   has not ended, and no cancel by the broker's id is pending. One
   already journaled for the pull is not written again.

A pass that is not done, because a cancel is pending, an order is in doubt or a
send stopped at the switch has not journaled its orders `Abandoned` yet, says so,
and the loop runs it again. A pass that meets a fault halts, naming each fault,
or, where it met the fault before a wait on the lease, ends with `core.Overdue`
carrying the wait, as below. Every halt that leaves the pass ends with the
person's step at the broker's own site, or on shadow says no step waits at a
broker. The loop alarms it and runs the pass again.

A cancel left `CancelSent` past its deadline, `core.cancel_deadline`, ends the
pass with `core.Overdue` rather than a halt, naming each such order with the
step a person takes at the broker's site, and any fault beside them. The
deadline is the one the supervisor's halt on an unsettled cancel reads: 2
minutes from the first `cancel` entry since the order last left `CancelSent`,
or the cancel cutoff where that comes first. A cancel by the broker's id left
unsettled pages the same way, 2 minutes from its own `row_cancel` entry, or the
cutoff of the session its read was made for. So a cancel the broker answered as
pending, or whose answer was lost while the broker still lists the order, pages
once it is late, and before that only once, where the pass spent its repeats on an
order its lookups show working. The loop pages each order under a scope of
its own, so one late cancel is never hidden behind another, or behind a fault
the pass collects that is already paging, or behind a wait on the lease
another holds, which the `core.Overdue` then carries so the loop wakes the pass
as it wakes a wait. A fault the pass met before such a wait pages in the same
`core.Overdue`, with no late piece where none is late, so the wait never drops
it, and the loop runs the pass again 2 seconds later rather than 10. The pass
judges a cancel late on the journal read again at the wait, so one the lease's
holder settled meanwhile does not page, and a read that fails there is a fault
beside the earlier view's late cancel. A fault that ends the pass before
it reaches its end, such as a switch it cannot read, pages alone.

The pass whose refused cancel spends the limit halts, naming the refusal,
that no more go out and the broker's own site, as does every later pass of the
pull. A lost cancel whose repeats are spent while its last lookup still shows the
order working halts the pass that spent them in the same words, and one left
`CancelSent` otherwise pages at its deadline.

Where the journal's entries cannot be read, or the store cannot take a write,
no cancel goes out, because `OrderPath.cancel` journals every cancel first and
`Account.view` halts on a journal it cannot read.
"""

from __future__ import annotations

import sys
import textwrap
import traceback
from collections.abc import Callable
from datetime import datetime

from ithildinruntime.core import (
    KILL_SWITCH_CANCELS,
    SWITCH_STAGE,
    BlobStore,
    Broker,
    BrokerOrder,
    BrokerUnavailable,
    Clock,
    Halt,
    OrderRecord,
    OrdersRead,
    OrderState,
    Overdue,
    StageKind,
    StageRun,
    Storage,
    SwitchUnreadable,
    Waiting,
    account_lease_key,
    cancel_cutoff,
    cancel_deadline,
    error_name,
    is_broker_id,
    kill_switch_key,
    pull_part,
    read_kill_switch,
    switch_capture_key,
)
from ithildinruntime.core.broker_step import CONSOLE_STEP, leg_name, pulled_step
from ithildinruntime.core.budget import reserving
from ithildinruntime.journal import ENDED, ReadEntry, RowCancel, SwitchDoneEntry, View

from .account import Account, StageRecord, broker_at
from .controls import Where
from .lease import LeaseHeld
from .order_path import OrderPath, TimeRanOut
from .patience import code_of
from .sync import keep_at, recorded

__all__ = ["FORMAT", "KillSwitch"]

# The format of the files the pass stores, the broker's list of open orders.
FORMAT = 1

# An order the broker took and has not finished, which a cancel can reach.
_ACCEPTED = frozenset({OrderState.ACKNOWLEDGED, OrderState.PARTLY_FILLED})

# An order a row of which this pass names no more: a cancel by client order id serves it, or it
# ended after the read listed it.
_SERVED = _ACCEPTED | {OrderState.CANCEL_SENT} | ENDED

# Where a person cancels when the platform cannot.
_CONSOLE = CONSOLE_STEP


class KillSwitch:
    """The pass the loop's kept handler runs for one account's kill switch.

    `brokers` builds the broker for a decision's time, or is the `Halt` that
    says why this run has none. `decisions` are the plan's decision times in
    order, and none on a weekday market holiday or on an open day whose plan
    holds no decision, where step 1 of the module's docstring says what the
    pass does. `closed` says the run's day holds no
    session in the session table. The broker is built for the newest one
    at or before the clock's time, or the first one where the clock reads
    earlier, because a simulated broker prices its account by a decision.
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
        closed: bool = False,
    ) -> None:
        self._account = account
        self._closed = closed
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

    @reserving
    def __call__(self, report: Callable[[], None]) -> bool:
        """Run one pass, and say whether the switch is absent or its cancels are done.

        It raises `core.Waiting` on a lease another handler holds where it met
        no fault and no cancel is late, `core.Overdue` where a cancel it waits on
        is past its deadline or it met a fault before such a wait, carrying the
        wait where it waits on that lease, and `Halt` on any other fault. Every
        halt that leaves the pass ends with the person's step at the broker's
        own site, since a pass that halts may have cancelled nothing, and so
        does an overdue's fault and each late cancel. On shadow each says
        instead that no step waits at a broker.
        """
        try:
            return self._pass(report)
        except Halt as halt:
            console = self._account.site(_CONSOLE)
            if halt.reason.endswith(console):
                raise
            raise Halt(f"{halt.reason}. {console}") from None
        except (Waiting, Overdue):
            raise
        except Exception as error:
            # An error the pass did not handle still tells the person where to cancel. Its
            # traceback goes to the host's journal, under execution's unit, since a page
            # carries no error's own words, each line behind a mark, so no line of an
            # error's text can read as an alarm's.
            told = "".join(traceback.format_exception(error))
            sys.stderr.write(textwrap.indent(told, "| ", lambda line: True))
            raise Halt(
                f"the kill switch's pass raised {error_name(error)}, whose traceback is in the "
                f"host's journal, under execution's unit. {self._account.site(_CONSOLE)}"
            ) from None

    def _pass(self, report: Callable[[], None]) -> bool:
        if self._unnamed is not None:
            raise self._unnamed
        pull = self._switch(report)
        if pull is None:
            return True
        if isinstance(self._brokers, Halt):
            raise Halt(
                f"the kill switch is pulled and this run has no broker, since "
                f"{self._brokers.reason}, so the platform cancels nothing"
            )
        account = self._account
        if not self._decisions and self._closed:
            # A weekday market holiday's run builds no broker, and no order fills before the next
            # session's start reads the broker again. A pull a pass already journaled done, with
            # no order open since, needs none. An open day whose plan holds no decision, such as
            # an early close that dropped every decision, halts in `_at` instead.
            held = account.view(report)
            if pull in held.switched and not held.live and not held.pending_rows:
                return True
        at = self._at()
        faults: list[str] = []
        try:
            account.settle(report)
        except Halt as halt:
            # What the account still owes its journal stops no cancel, as a cancel's own
            # settle says, and it joins the pass's faults.
            faults.append(halt.reason)
        decision = self._run.decision(at, report)
        path = account.path(broker_at(self._brokers, at, decision.names), report)
        # Every capture of this pass goes under the pull's own folder, at the pass's own time,
        # so the pull is told from any other and no pass runs out of keys.
        part = pull_part(*pull)

        passed_at = self._clock.now()

        def key(name: str, n: int) -> str:
            return switch_capture_key(
                self._deployment, self._run_name, at, part, passed_at, name, n
            )

        keep = keep_at(decision, lambda n: key("lookup", n))
        view = account.view(report)
        view, read, seq = self._read(
            path, decision, view, lambda n: key("orders", n), at, faults, report
        )
        read_seq = seq

        def cause_of(under_lease: View) -> int:
            # Named on the view the order path reads under the lease, so another instance's
            # read of the pull stored meanwhile is the cause, and its refusal is this pull's.
            if read_seq is not None:
                return read_seq
            return _newest_read(under_lease, part) or under_lease.through.seq

        # An order in doubt is looked up first, so one the broker holds is acknowledged and a
        # cancel by its client order id reaches it, and one it rejected leaves the book unless
        # the lookup leaves it in doubt.
        view, ran_out = self._doubts(path, view, keep, at, faults, report)
        try:
            cancelled = self._cancel(path, view, cause_of, keep, at, faults, _limit(part), report)
            if read is not None and seq is not None:
                view = account.view(report)
                cancelled = (
                    self._cancel_rows(
                        path, view, read, seq, cause_of, keep, at, faults, part, report
                    )
                    or cancelled
                )
        except Waiting as waiting:
            faults += ran_out.values()
            # A lease another holder keeps renewing would hold a late cancel's page back, and a
            # fault the pass met before the take, for as long as it is held. So each pages now,
            # and the loop wakes the pass as it wakes a wait.
            now = self._clock.now()
            late = _late(view, now, self._account.site)
            if late:
                # The view was read before the cancels, and the lease's holder may have settled
                # the late order since, so a late cancel is judged again on the journal as it
                # stands. A read that fails is a fault, and the earlier view's late cancel
                # still pages, so the wait still reaches the loop.
                try:
                    late = _late(account.view(report), now, self._account.site)
                except Halt as halt:
                    faults.append(halt.reason)
            if not late and not faults:
                raise
            console = self._account.site(_CONSOLE)
            told = f"the kill switch's cancels are not done: {'; '.join(faults)}. {console}"
            raise Overdue(late, told if faults else None, waiting) from None
        if cancelled:
            view = account.view(report)
            view, read, seq = self._read(
                path, decision, view, lambda n: key("orders", n), at, faults, report
            )
        if read is not None and read.whole:
            # Only a whole read says the broker no longer lists an order.
            view = self._settle(path, view, read, keep, at, faults, report)
        if read is not None:
            self._unserved(view, read, seq, faults, part)
        clear = read is not None and read.whole and not read.orders and not view.pending_rows
        left = [n for n in ran_out if n in view.live and view.live[n].state is OrderState.IN_DOUBT]
        if left and clear and len(left) == len(view.live):
            # Nothing is left that a cancel could reach, so what this takes holds none back.
            view = self._give_up(path, left, keep, at, faults, report)
        else:
            faults += [ran_out[name] for name in left]
        # The giving up takes a newer view, where another instance's cancel may be pending.
        done = clear and not view.live and not view.pending_rows
        if done and seq is not None and pull not in view.switched:
            recorded(account, view, lambda v: _done(v, pull, seq), report)
        fault = f"the kill switch's cancels are not done: {'; '.join(faults)}" if faults else None
        late = _late(view, self._clock.now(), self._account.site)
        if late:
            console = self._account.site(_CONSOLE)
            raise Overdue(late, None if fault is None else f"{fault}. {console}")
        if fault is not None:
            raise Halt(fault)
        return done

    # The steps

    def _switch(self, report: Callable[[], None]) -> tuple[str, datetime] | None:
        """The pull, as its blob's tag and stored time, `None` where no blob stands, or a halt.

        Two pulls of the same bytes can share a tag, and the stored time tells
        them apart.
        """
        try:
            found = read_kill_switch(self._store, self._account.alias, self._account.tries(report))
        except SwitchUnreadable as unread:
            raise Halt(f"kill switch unreadable: {code_of(unread.error)}") from None
        return None if found is None else (found.etag, found.stored_at)

    def _at(self) -> datetime:
        """The decision the broker is built for: the newest at or before now, or the first."""
        if not self._decisions:
            day = "a weekday market holiday" if self._closed else "an open day"
            raise Halt(
                f"the run's plan holds no decision, on {day}, so no broker can be built for "
                f"the pass"
            )
        now = self._clock.now()
        before = [at for at in self._decisions if at <= now]
        return before[-1] if before else self._decisions[0]

    def _read(
        self,
        path: OrderPath,
        decision,
        view: View,
        key_of: Callable[[int], str],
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
        try:
            ref = decision.fresh(key_of, OrdersRead, orders).ref
        except Halt as halt:
            faults.append(f"the broker's open orders were not stored: {halt.reason}")
            return view, None, None
        # Never later than now, whatever clock an adapter dates its pages by, as the sync's
        # read entry is.
        came = min([self._clock.now(), *(page.at for page in orders.received)])

        def entry(v: View) -> StageRecord | None:
            if any(one.ref == ref for one in v.reads.values()):
                return None
            return ReadEntry(SWITCH_STAGE, at, ref, came)

        view = recorded(self._account, view, entry, report)
        seq = next(n for n, one in view.reads.items() if one.ref == ref)
        if not orders.whole:
            # Each row it lists is still at the broker, so the pass cancels it, and only the
            # absence of a row waits on a read that comes whole.
            faults.append(f"the broker's open orders did not come whole, as {ref.key}")
        return view, orders, seq

    def _cancel(
        self,
        path: OrderPath,
        view: View,
        cause_of: Callable[[View], int],
        keep,
        at: datetime,
        faults: list[str],
        ruled_out: Callable[[View, OrderRecord], str | None],
        report: Callable[[], None],
    ) -> bool:
        """Cancel each order the journal holds acknowledged, whatever the broker's read listed.

        `ruled_out` is the limit the module docstring's step 4 states, which the
        order path asks on the view it reads under the lease. A cancel the broker
        refused while the limit allows another is no fault, since the next pass
        sends it again, and the one that spends the limit names it. A cancel
        that never reached its entry, such as one whose lease could not be
        taken, leaves the order as it was, so the next pass sends it. It says
        whether any cancel was tried, and raises `core.Waiting` on a held lease.
        """
        tried = False
        for name, order in _live_in_order(view):
            if order.state not in _ACCEPTED or order.broker_order_id is None:
                continue
            try:
                outcome = path.cancel(
                    name,
                    cause_of(view),
                    keep,
                    SWITCH_STAGE,
                    at,
                    cause_of=cause_of,
                    ruled_out=ruled_out,
                    repeat=True,
                )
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
                faults.append(halt.reason)
                continue
            except Exception as error:
                tried = True
                faults.append(f"the cancel of {name} raised {error_name(error)}")
                continue
            tried = True
            if outcome.spent:
                # Its lookup shows the order working and no more cancels go out, so a person acts
                # now rather than at the cancel's deadline.
                faults.append(outcome.said)
                continue
            if outcome.state in _ACCEPTED:
                # The broker refused it, or the order's copy shows it working.
                try:
                    now = self._account.view(report)
                except Halt as halt:
                    faults.append(f"{outcome.said}. {halt.reason}")
                    continue
                held = now.orders.get(name)
                why = None if held is None else ruled_out(now, held)
                if why is None and held is not None and _refused_last(held):
                    # The next pass sends it again, so the page waits for the limit, and only what
                    # the cancel joined that is not the refusal is named.
                    if outcome.joined:
                        faults.append(outcome.joined)
                    continue
                faults.append(outcome.said if why is None else f"{outcome.said}. {why}")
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
        for name, order in _live_in_order(view):
            if order.state is not OrderState.CANCEL_SENT or order.broker_order_id in listed:
                continue
            try:
                state, said = path.cancel_lookup(name, keep, SWITCH_STAGE, at)
            except Halt as halt:
                faults.append(halt.reason)
            except Exception as error:
                faults.append(f"the lookup of {name} raised {error_name(error)}")
            else:
                if state is OrderState.CANCEL_SENT:
                    # The broker no longer lists it, and its lookup settles nothing.
                    faults.append(
                        f"the cancel of {name} is unsettled though the broker no longer lists "
                        f"it: {said or 'its lookup settled nothing'}"
                    )
            looked = True
        for row in view.pending_rows:
            if row.entry.broker_order_id in listed:
                continue
            # The broker no longer lists it, so its lookup says whether the cancel settled.
            try:
                settled, said = path.row_lookup(row, keep, SWITCH_STAGE, at)
            except Halt as halt:
                faults.append(halt.reason)
            except Exception as error:
                faults.append(
                    f"the lookup of the broker's {row.entry.broker_order_id} raised "
                    f"{error_name(error)}"
                )
            else:
                if not settled:
                    faults.append(
                        f"the cancel at entry {row.seq} of the broker's "
                        f"{row.entry.broker_order_id} by its id is unsettled though the broker "
                        f"no longer lists it: {said}"
                    )
            looked = True
        return self._account.view(report) if looked else view

    def _doubts(
        self,
        path: OrderPath,
        view: View,
        keep,
        at: datetime,
        faults: list[str],
        report: Callable[[], None],
    ) -> tuple[View, dict[str, str]]:
        """Look up each order the journal holds in doubt, through `OrderPath.settle`.

        One the broker holds is acknowledged, so the pass's cancel by client order
        id reaches it. One the broker took and then rejected with nothing filled
        is journaled rejected, so no cancel goes out for it, unless its list row
        shows a fill, or a state other than working, pending a cancel or
        rejected. One the lookup
        leaves in doubt is named, and a row of it the read lists is cancelled by
        the broker's id. One whose time in force ran out and that the whole list
        omits is no fault yet, and is returned with what to say of it, since what
        comes before giving an order up can take longer than a cancel may wait.
        """
        looked = False
        ran_out: dict[str, str] = {}
        for name, order in _live_in_order(view):
            if order.state is not OrderState.IN_DOUBT:
                continue
            looked = True
            try:
                path.settle(name, keep, SWITCH_STAGE, at, give_up=False)
            except TimeRanOut as halt:
                ran_out[name] = halt.reason
            except Halt as halt:
                faults.append(halt.reason)
            except Exception as error:
                faults.append(f"the lookup of {name} raised {error_name(error)}")
        return self._account.view(report) if looked else view, ran_out

    def _give_up(
        self,
        path: OrderPath,
        names: list[str],
        keep,
        at: datetime,
        faults: list[str],
        report: Callable[[], None],
    ) -> View:
        """Settle each order `_doubts` left, now that the pass has nothing left to cancel.

        The order path pages each one it gives up. One it keeps in doubt, such as
        one a stored read shows, is named.
        """
        for name in names:
            try:
                path.settle(name, keep, SWITCH_STAGE, at)
            except Halt as halt:
                faults.append(halt.reason)
            except Exception as error:
                faults.append(f"the lookup of {name} raised {error_name(error)}")
        return self._account.view(report)

    def _cancel_rows(
        self,
        path: OrderPath,
        view: View,
        read: OrdersRead,
        seq: int,
        cause_of: Callable[[View], int],
        keep,
        at: datetime,
        faults: list[str],
        part: str,
        report: Callable[[], None],
    ) -> bool:
        """Cancel by the broker's id each row the read lists that no other cancel can reach.

        Those are a row the journal does not hold, stamped or not, a row of an
        order it holds ended or `Lost`, and a row of an order a lookup left in
        doubt. A row under an id the journal refuses is left for the broker's
        site, since a cancel keyed by that id meets the same refusal. A refused
        cancel of a row goes out again within the pull's limit. It says whether
        any cancel was tried, and raises `core.Waiting` on a held lease.
        """
        tried = False
        for row in read.orders:
            reached, in_doubt = _reach(view, row, seq)
            if not reached or not is_broker_id(row.broker_order_id):
                continue
            try:
                outcome = path.cancel_row(
                    row,
                    seq,
                    in_doubt,
                    keep,
                    SWITCH_STAGE,
                    at,
                    ruled_out=_row_limit(row, part),
                    cause_of=cause_of,
                    where=Where("", self._deployment, self._run_name, at),
                )
            except LeaseHeld as held:
                raise Waiting(
                    f"the kill switch's cancel of the broker's {row.broker_order_id} waits on the "
                    f"account's lease: {held.reason}",
                    key=self.lease_key,
                    holder=held.holder,
                    taken=held.taken,
                    seen=held.seen,
                ) from None
            except Halt as halt:
                tried = True
                faults.append(halt.reason)
                continue
            except Exception as error:
                tried = True
                faults.append(
                    f"the cancel of the broker's {row.broker_order_id} raised {error_name(error)}"
                )
                continue
            tried = tried or outcome.sent
            if outcome.sent and not outcome.settled:
                try:
                    now = self._account.view(report)
                except Halt as halt:
                    faults.append(f"{outcome.said}. {halt.reason}")
                    continue
                why = _row_limit(row, part)(now)
                if why is None and _row_refused_last(now, row.broker_order_id):
                    # The next pass sends it again, so the page waits for the limit, and only what
                    # the cancel joined that is not the refusal is named.
                    if outcome.joined:
                        faults.append(outcome.joined)
                    continue
                faults.append(outcome.said if why is None else f"{outcome.said}. {why}")
        return tried

    def _unserved(
        self, view: View, read: OrdersRead, seq: int | None, faults: list[str], part: str
    ) -> None:
        """Name each row the read lists that this pass's cancels have not ended.

        A row whose order a cancel by client order id serves is named by that
        cancel's own words, so it is left out here. Each other row is named until
        the broker stops listing it, so it alarms until its cancel settles, apart
        from one whose refused cancel the next pass sends again within the limit.
        """
        for row in read.orders:
            broker = row.broker_order_id
            if not is_broker_id(broker):
                faults.append(
                    "the broker lists an order open under an id the journal refuses, so the "
                    "platform cannot cancel it by that id"
                )
                continue
            reached, in_doubt = _reach(view, row, seq or 0)
            held = _held(view, row)
            if not reached:
                # A row of an order a cancel by client order id serves is named by that cancel,
                # and one of an order that ended after the read by the next read.
                if held is not None and held.state not in _SERVED:
                    faults.append(
                        f"the broker lists the order {held.intent.client_order_id}, the broker's "
                        f"{broker}, open, which the journal holds {held.state}, so the platform "
                        "does not cancel it"
                    )
                continue
            if held is None:
                what = f"its order {broker}, which the journal does not hold"
            elif in_doubt is not None:
                what = (
                    f"the order {in_doubt}, the broker's {broker}, which the journal holds in doubt"
                )
            else:
                what = (
                    f"the order {held.intent.client_order_id}, the broker's {broker}, which the "
                    f"journal holds {held.state}"
                )
            mine = [one for one in view.row_cancels.values() if one.entry.broker_order_id == broker]
            if not mine:
                faults.append(
                    f"the broker lists {what}, and no cancel of it by its id has gone out"
                )
                continue
            last = mine[-1]
            if last.seq in view.rows_settled:
                state = "settled"
            elif last.seq in view.rows_refused:
                sent = _spent(view, part, broker, in_doubt or _name(held))
                if sent < KILL_SWITCH_CANCELS:
                    # The next pass sends it again, so the page waits for the limit.
                    continue
                state = (
                    f"refused by the broker, and the pull has sent the {sent} cancels it sends "
                    "one order"
                )
            else:
                state = "pending"
            faults.append(
                f"the broker still lists {what}, and the kill switch's cancel of it by its id at "
                f"entry {last.seq} is {state}"
            )


def _late(view: View, now: datetime, site: Callable[[str], str]) -> tuple[tuple[str, str], ...]:
    """Each order whose cancel is pending past its deadline, by its name, with its page's words.

    `site` gives a step at the broker's site as the account's mode gives it.

    The deadline is the one the supervisor's halt on an unsettled cancel reads,
    so the two pages fire at one time, and the step is the supervisor's under a
    pulled switch. The cancel may be the pass's own or one sent before the pull,
    such as a pair-keeping cancel still pending, which the pass does not send
    again.
    """
    late = []
    for name, order in _live_in_order(view):
        if order.state is not OrderState.CANCEL_SENT or order.cancel_at is None:
            continue
        # A decision's time, or a contract-suite run's start, whose session's cutoff bounds it.
        decision_at = view.planned_at(order.decision)
        deadline = cancel_deadline(order.cancel_at, decision_at)
        if now <= deadline:
            continue
        shown = leg_name(order.intent, str(order.broker_order_id))
        cutoff = cancel_cutoff(decision_at)
        late.append(
            (
                name,
                f"the cancel of {name}, the broker's {order.broker_order_id}, which the kill "
                f"switch's pass waits on, has been pending since "
                f"{order.cancel_at:%Y-%m-%d %H:%M:%S} UTC, past its deadline "
                f"of {deadline:%Y-%m-%d %H:%M:%S} UTC. The account's kill switch is pulled, so "
                f"{site(pulled_step(shown))}, and leave the kill switch pulled. The platform's "
                f"cancel cutoff is {cutoff:%Y-%m-%d %H:%M} UTC",
            )
        )
    for row in view.pending_rows:
        late.extend(_row_late(row, now, site))
    return tuple(late)


def _row_late(row: RowCancel, now: datetime, site: Callable[[str], str]) -> list[tuple[str, str]]:
    """The page of a cancel by the broker's id pending past its deadline, or nothing.

    Its deadline counts from its own `row_cancel` entry, bounded by the cancel
    cutoff of the session of the decision the read that listed the row was made
    for, so it pages at the time the supervisor's halt reads.
    """
    deadline = cancel_deadline(row.at, row.decision_at)
    if now <= deadline:
        return []
    broker = row.entry.broker_order_id
    whose = (
        f"the order {row.entry.client_order_id}, which the journal holds in doubt"
        if row.entry.client_order_id is not None
        else "an order the journal holds no open order for"
    )
    cutoff = cancel_cutoff(row.decision_at)
    return [
        (
            f"row-{broker}",
            f"the cancel by its id of the broker's {broker}, {whose}, which the kill switch's "
            f"pass waits on, has been pending since {row.at:%Y-%m-%d %H:%M:%S} UTC, past its "
            f"deadline of {deadline:%Y-%m-%d %H:%M:%S} UTC. The account's kill switch is pulled, "
            f"so {site(pulled_step(broker))}, and leave the kill switch pulled. The platform's "
            f"cancel cutoff is {cutoff:%Y-%m-%d %H:%M} UTC",
        )
    ]


def _ended_by(order) -> int:
    """The number of the entry that ended an order, its last."""
    return order.entries[-1].seq if order.entries else 0


def _held(view: View, row: BrokerOrder):
    """The order the journal holds for a row: by the broker's id, or by a client order id it has
    not acknowledged under another id, or `None`."""
    held = view.acknowledged(row.broker_order_id)
    if held is None and row.client_order_id is not None:
        named = view.orders.get(row.client_order_id)
        if named is not None and named.broker_order_id is None:
            held = named
    return held


def _reach(view: View, row: BrokerOrder, read: int) -> tuple[bool, str | None]:
    """Whether a cancel by the broker's id is the one that reaches a row of the `read` entry
    numbered `read`, and the order in doubt it names, if any.

    A row of an order the journal holds acknowledged, partly filled or with a
    cancel pending is a cancel by client order id's, and a row of an order still
    being sent or not yet sent is the send's. A row of an order that ended after
    the read, such as by this pass's own cancel, was open when it was listed, and
    the next read says whether it still stands.
    """
    held = _held(view, row)
    if held is None:
        return True, None
    if held.state in ENDED:
        return _ended_by(held) <= read, None
    if held.state is OrderState.IN_DOUBT:
        return True, held.intent.client_order_id
    return False, None


def _refused_last(order: OrderRecord) -> bool:
    """Whether the order's newest entry other than a fill is a refusal of its cancel."""
    moved = [entry for entry in order.entries if entry.kind != "fill"]
    return bool(moved) and moved[-1].kind == "cancel_refused"


def _row_refused_last(view: View, broker: str) -> bool:
    """Whether the broker refused the newest cancel by the broker's id `broker`."""
    mine = [seq for seq, row in view.row_cancels.items() if row.entry.broker_order_id == broker]
    return bool(mine) and max(mine) in view.rows_refused


def _name(order: OrderRecord | None) -> str | None:
    return None if order is None else order.intent.client_order_id


def _spent(view: View, part: str, broker: str | None, name: str | None) -> int:
    """How many cancels the pull has sent the order under the broker's id `broker` or the client
    order id `name`, a refused one counting as one.

    They are each `cancel` of it whose cause names a `read` stored in the pull's
    own folder, and each `row_cancel` of its broker id whose `read` is the pull's,
    so the count is the journal's and survives a restart. A `row_cancel` naming
    the order in doubt counts too, which matters only where a lookup later
    acknowledges the order under another broker id than the row's.
    """
    held = view.acknowledged(broker) if broker is not None else None
    names = {one for one in (name, _name(held)) if one is not None}
    count = 0
    for one in names:
        order = view.orders.get(one)
        if order is None:
            continue
        for entry in order.entries:
            # The fold keeps a cause for each `cancel` entry alone.
            cause = view.causes.get(entry.seq)
            read = None if cause is None else view.reads.get(cause)
            if read is not None and _in_pull(read, part):
                count += 1
    for row in view.row_cancels.values():
        mine = row.entry.broker_order_id == broker or (
            row.entry.client_order_id is not None and row.entry.client_order_id in names
        )
        read = view.reads.get(row.entry.read)
        if mine and read is not None and _in_pull(read, part):
            count += 1
    return count


def _limit(part: str) -> Callable[[View, OrderRecord], str | None]:
    """Why no more cancels by client order id go out this pull, asked by the order path.

    The order path asks it on the view it reads under the lease, for a first
    cancel and for the repeat of a lost one, as the module docstring's step 4
    says.
    """

    def rule(view: View, order: OrderRecord) -> str | None:
        name, broker = order.intent.client_order_id, order.broker_order_id
        # Counted first, so a repeat of a lost cancel, which names the pull's own lookup, stops at
        # the limit whether or not a read of the open orders stands.
        sent = _spent(view, part, broker, name)
        if sent >= KILL_SWITCH_CANCELS:
            return (
                f"the kill switch has sent {sent} cancels of {name}, the broker's {broker}, for "
                f"this pull, the most it sends one order, and the journal holds it "
                f"{order.state}, so no more go out"
            )
        if _newest_read(view, part) is None and any(
            entry.kind == "cancel_refused" for entry in order.entries
        ):
            return (
                f"the broker refused a cancel of {name}, the broker's {broker}, and no read "
                "of the broker's open orders stands for this pull to tell whose, so this "
                "cancel is not sent"
            )
        return None

    return rule


def _row_limit(row: BrokerOrder, part: str) -> Callable[[View], str | None]:
    """Why no more cancels by the broker's id of a row go out this pull, asked by the order path."""

    def rule(view: View) -> str | None:
        broker = row.broker_order_id
        sent = _spent(view, part, broker, row.client_order_id)
        if sent >= KILL_SWITCH_CANCELS:
            return (
                f"the kill switch has sent {sent} cancels of the broker's {broker} for this pull, "
                "the most it sends one order, so no more go out"
            )
        return None

    return rule


def _live_in_order(view: View) -> list[tuple[str, OrderRecord]]:
    """The orders the journal holds live, in their names' order, so each pass goes the same way."""
    return sorted(view.live.items())


def _of_pull(read: ReadEntry, part: str) -> bool:
    """Whether a `read` entry is one of this pull's reads of the broker's open orders.

    The pass's lookups of single orders sit in the same folder, and are none, so a
    lookup of one order never stands as another's cause or as a read of the pull.
    """
    folder, _, name = read.ref.key.rpartition("/")
    return read.stage == SWITCH_STAGE and folder.endswith(f"/{part}") and "-orders-" in name


def _in_pull(read: ReadEntry, part: str) -> bool:
    """Whether a `read` entry is stored in this pull's own folder: a read of the broker's open
    orders or a lookup of one order, which a cancel of the pull names as its cause."""
    folder = read.ref.key.rpartition("/")[0]
    return read.stage == SWITCH_STAGE and folder.endswith(f"/{part}")


def _newest_read(view: View, part: str) -> int | None:
    """The number of this pull's newest read of the open orders, a cause where a read failed."""
    mine = [seq for seq, read in view.reads.items() if _of_pull(read, part)]
    return max(mine) if mine else None


def _done(view: View, pull: tuple[str, datetime], read: int) -> StageRecord | None:
    """The done entry, unless the journal holds one for the pull, an order has not ended, or a
    cancel by the broker's id is pending."""
    if pull in view.switched or view.live or view.pending_rows:
        return None
    return SwitchDoneEntry(pull[0], pull[1], read)


def _said(error: BaseException) -> str:
    if isinstance(error, Halt):
        return error.reason
    return f"{error}"
