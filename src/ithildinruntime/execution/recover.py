"""Execution's recover stage: what the account holds, said before any model runs.

Every decision starts here. The stage reads the broker, brings the journal up to
what the broker did since, and compares the two. A difference halts. Agreement
gives the risk and portfolio stages the three files they read: the book, the hard
caps as this stage read them, and the session's valuation.

Its handler waits for the decision's time, having written nothing, and then works
in this order. docs/architecture/06-runtime.md's `#### What recover does, step by
step` says why each comes where it does.

1. Data's result and its snapshot. Where data halted on a snapshot it could
   not store or read back as stored, a price of unstated kind or a quote its
   own check refused, the
   account is held as `execution/holds.py` says, since data does not know the
   account.
2. The answers this process still owes the journal, then the breakers'
   check, `Breakers.check`, before the first call of the broker or the
   journal: an open breaker refuses the decision and asks whether the account
   holds, or makes its one probe once the 60-second hold has passed. Then the
   kill switch pulls an earlier unmatched entry still owes, as
   `execution/outside_pull.py` says, then a view of the journal, a `hold`
   entry for each halt in the account's halts folder that no entry names, and
   each plan a send stage left unfinished, settled by
   `OrderPath.settle`, which sends none of its orders. An order that stays
   unsettled halts here with an alarm.
3. Five reads of the broker, the records after the cash and the fills last.
4. The capture, `account.json`, stored before anything in it is compared.
5. A `read` entry that names the capture, and then whether each read is whole.
6. An entry for each new record, fill and open order the broker lists, as
   `execution/outside.py` sorts them: a record on the closed list moves the
   cash, a fill of an order the platform sent moves its book, a repeat that
   differs is a dispute, and anything else is kept as unmatched and holds the
   account. Each unmatched order or fill owes a pull of the kill switch, which
   `execution/outside_pull.py` makes before the halt. A dispute or an
   unmatched entry halts here, ahead of any lookup.
7. A lookup of each order the broker no longer lists, its answer stored before it
   is judged, and the entry of its end, and of each pending `row_cancel` whose id
   the broker no longer lists, journaled only where it settles.
8. A second view, and `core.reconcile`. A difference holds the account.
9. The account check of `execution/account_check.py`: the account's settings,
   read and stored as `settings.json` before they are judged against the caps'
   pins. The caps blob is read once, before the settings are asked for. A
   difference holds the account under `ACCOUNT_SETTINGS`.
10. The session's valuation, where an earlier decision of the session stored it,
   and whether each instrument it or the book holds or works is of one series in
   both decisions' snapshots, with the close it holds. The reads come before the
   first file is kept.
11. The hard caps, parsed from the blob step 9 read.
12. `caps.json`, `book.json`, `valuation.json`, `holdings.json` where a strategy
    of the run reads its own holdings, and the result.

A second attempt at one decision reads the broker again, and goes on from the
first attempt's capture and from each file it stored. So the owner can rewrite the
caps and the journal can grow between two attempts, and both end in the same files.
An attempt that finds caps another instance stored from a later blob, after it read
its own, halts and holds the account.
Where the account itself moved between the two reads, the attempt halts.

What a person reads shows a broker's order or fill id where it is one the journal
takes, an instrument where it is a name, and a client order id where it is a stamp
of the platform's, and no other text of the broker's. The broker's own words are in
`account.json`. An alarm goes once in a process, and again after a restart.
Monitoring alarms on a halt as design.md's `### Rule 7: monitoring tells the owner
once` says, once for a run of halts with one reason. Until #11 builds it, this
stage's alarm is the only page about an order a crash left.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Protocol

from ithildinruntime.core import (
    ACCOUNT_SETTINGS,
    BOOK_OUTPUT,
    CAPS_OUTPUT,
    HOLDINGS_OUTPUT,
    PRICE_KIND_UNSTATED,
    QUOTE_FAULT,
    RECOVER_SETTINGS_FORMAT,
    RECOVER_STAGE,
    SNAPSHOT_UNSTORED,
    VALUATION_OUTPUT,
    Alarm,
    BlobRef,
    Book,
    Broker,
    Clock,
    DecisionResult,
    Halt,
    HardCaps,
    Holdings,
    HoldingsRead,
    OrderRecord,
    OrderState,
    Progress,
    Snapshot,
    StageDecision,
    StageKind,
    StageRun,
    Storage,
    Valuation,
    WorkingOrder,
    caps_key,
    exact_product,
    exact_total,
    held,
    held_legs,
    load_sessions,
    names_quote_fault,
    names_unconfirmed_snapshot,
    names_unstated_kind,
    parse_caps,
    read_order_id,
    result_key,
    series_of,
    session_bar,
    value_book,
)
from ithildinruntime.core.stages import Own
from ithildinruntime.journal import (
    OPEN,
    CloseEntry,
    DecisionEntry,
    View,
    earlier_in_session,
)

from .account import Account, broker_at
from .account_check import checked_settings
from .alarms import NOT_SETTLED, OPEN_PAST_CLOSE
from .order_path import OrderPath, Outage
from .sync import UNSETTLED, account_moved, checked_read, differences, keeper, same_cause

__all__ = ["RecoverStage", "account_moved", "differences", "fills_since"]

# The format of the stage's files, each lookup it stores included, and of its result header.
# Format 2's capture holds the records read, which format 1's does not. Format 3's decision reads
# and stores the account's settings, which format 2's does not, so a replay reads from this number
# alone whether a decision ran #659's account check. #658 raises the send stage's number, never
# this one, so the two merge in either order.
_FORMAT = RECOVER_SETTINGS_FORMAT
# How long before the bound's own time the records and the fills are asked from, so one the
# broker posts late is still fetched.
_LATE = timedelta(days=1)


class _Item(Protocol):
    """The receive loop's item, of which recover reads only the decision time."""

    decision_at: datetime


class RecoverStage:
    """The handler the receive loop calls for the recover stage.

    `brokers` gives one decision's broker, or is the `Halt` that says why this
    run has none, which every decision then ends in. `holds_settings` says
    whether the deployment's broker can hold a configuration, and
    `may_skip_whitelist` whether its caps may leave the whitelist unread, which
    the account check reads. `readers` names each strategy whose model reads its
    own holdings, for which the stage stores `holdings.json`.
    """

    def __init__(
        self,
        account: Account,
        brokers: Callable[[datetime], Broker] | Halt,
        storage: Storage,
        clock: Clock,
        *,
        stage: str,
        kind: StageKind,
        data_stage: str,
        data_hashes: Mapping[str, str],
        deployment: str,
        run: str,
        release: str,
        config_hashes: Mapping[str, str],
        holds_settings: bool,
        may_skip_whitelist: bool,
        readers: Collection[str],
    ) -> None:
        if not release:
            raise ValueError("recover names its release, which a second attempt checks")
        self._account = account
        self._brokers = brokers
        self._holds_settings = holds_settings
        self._may_skip_whitelist = may_skip_whitelist
        self._readers = tuple(sorted(readers))
        # Each alarm this process has sent, so a cause that stands pages once and not at
        # every decision. Monitoring alarms on the halts themselves, by its own rule.
        self._said: set[str] = set()
        self._clock = clock
        self._data_stage = data_stage
        self._data_hashes = dict(data_hashes)
        self._run = StageRun(
            storage,
            format=_FORMAT,
            stage=stage,
            kind=kind,
            deployment=deployment,
            run=run,
            release=release,
            config_hashes=config_hashes,
        )

    def __call__(self, item: _Item, report: Progress) -> DecisionResult:
        # Nothing is written yet, so a stop may end this wait.
        self._clock.wait_until(item.decision_at, report)
        decision = self._run.decision(item.decision_at, report)
        try:
            files = self._recovered(decision, item.decision_at, report)
        except Halt as halt:
            return decision.halted(halt)
        return decision.done(*files)

    def _ready(self, decision: StageDecision, at: datetime, report: Callable[[], None]) -> Snapshot:
        """Read data's result, store what memory holds, and ask the breakers, or halt."""
        account, brokers = self._account, self._brokers
        if isinstance(brokers, Halt):
            # Decisions follow each other, and a raised exception gains its own traceback.
            raise Halt(brokers.reason)
        try:
            decision.result(self._data_stage, self._data_hashes)
        except Halt as halt:
            held = self._data_held(at, report)
            raise decision.joined(halt, f"{halt.reason}{held}") from None
        snapshot = decision.snapshot(self._data_stage)

        # Answers held only in memory are stored first. Then an open breaker refuses the decision
        # before recover's first call of the broker or the journal, or probes once it is due. Data's
        # result is read before, so the halt names the decision's inputs as every halt does.
        account.settle(report)
        account.breakers(
            at, lambda: broker_at(brokers, at, decision.names).account(), report, hold=True
        )
        return snapshot

    def _recovered(
        self, decision: StageDecision, at: datetime, report: Callable[[], None]
    ) -> tuple[BlobRef, ...]:
        account, brokers = self._account, self._brokers
        try:
            snapshot = self._ready(decision, at, report)
        except Halt as halt:
            # A pull still owed, such as one a crash or the sync thread's guard left, is made
            # before a halt here stops the decision, and the words of one that did not land join
            # the halt, as `outside_pull` says.
            account.pull_first(halt, report)
            raise
        view = account.view(report)
        if view.opened_at is None:
            # A journal with no entry has no book, whose own halt says so.
            _ = view.book
        if account.journal_holds(view, report):
            view = account.view(report)
        pulled = ""
        try:
            if view.unmatched:
                # A pull an unmatched entry still owes, such as one a crash left, is made
                # first, as `outside_pull` says. The read below makes it again where it did not
                # land. A halt before that read's own reads the journal again and gives a pull
                # still owed by hand, or this pull's words where the journal cannot be read.
                pulled = account.pull_owed(view, report)
                view = account.view(report)
            path = account.path(broker_at(brokers, at, decision.names), report)
            view = self._settled(decision, path, view, at, report)
            read, _, view, _ = checked_read(
                account,
                path,
                view,
                decision,
                fills_since(view),
                deployment=self._run.deployment,
                run=self._run.run,
                stage=self._run.stage,
                at=at,
                clock=self._clock,
                report=report,
                attempts="one decision",
            )
        except Halt as halt:
            # Only a pull that did not land is read for again, so a halt with none owed costs no
            # more calls.
            if pulled:
                account.pull_first(halt, report, pulled)
            raise
        # The caps file follows a pass, so where an earlier attempt stored it the check passed.
        stored = decision.own(CAPS_OUTPUT, HardCaps)
        # Read once, so the caps file this attempt stores is the blob that judged the settings.
        blob = decision.unnamed(caps_key(account.alias)) if stored is None else None
        why = checked_settings(
            path,
            decision,
            read.cash,
            blob,
            account=account.alias,
            holds_settings=self._holds_settings,
            may_skip_whitelist=self._may_skip_whitelist,
        )
        if why is not None:
            raise Halt(f"{why}{account.hold(ACCOUNT_SETTINGS, at, why, report)}")
        book = view.book
        self._past_their_session([o for o in view.live.values() if o.state in OPEN], at, report)

        # Read ahead of the first file kept, since a stage reads nothing after it writes.
        copied = self._session_value(decision, book, view, snapshot, at)
        caps = self._caps(decision, stored, blob, at, report)
        return (caps, *self._files(decision, book, view, snapshot, at, copied))

    def _data_held(self, at: datetime, report: Callable[[], None]) -> str:
        """Hold the account on data's halt where its cause holds, and say what the halt adds.

        Data does not know the account and imports no journal, so recover holds
        for it. A capture data's halt lists as not stored, or a stored snapshot
        data could not read back as stored, is a snapshot that cannot be stored
        or confirmed. A reason naming a field of unstated kind is a price of
        unstated kind. Any capture data's process still holds counts, an
        earlier decision's included, which holds the account once more and
        costs one more clear. A quote data's own check refused at the decision's time
        is the gate's quote fault, which the gate then never meets, and #206's
        two cases arise only at send time, so none of them is here. A result
        that cannot be read adds nothing, since its own halt already stops the
        decision.
        """
        run = self._run
        key = result_key(run.deployment, run.run, at, self._data_stage)
        try:
            found = run.storage.read_result(key, at)
        except Halt:
            return ""
        if found is None or found.halt is None:
            return ""
        halt, said = found.halt, ""
        if halt.unstored or names_unconfirmed_snapshot(halt.reason):
            said += self._account.hold(SNAPSHOT_UNSTORED, at, halt.reason, report)
        if names_unstated_kind(halt.reason):
            said += self._account.hold(PRICE_KIND_UNSTATED, at, halt.reason, report)
        if names_quote_fault(halt.reason):
            said += self._account.hold(QUOTE_FAULT, at, halt.reason, report)
        return said

    # Step 2

    def _settled(
        self,
        decision: StageDecision,
        path: OrderPath,
        view: View,
        at: datetime,
        report: Callable[[], None],
    ) -> View:
        """Settle each plan a send stage left unfinished, and halt on any order it cannot.

        A plan is a decision's or one `close` of it, in the journal's order.
        The receive loop runs recover only once the last decision's send stage
        has a result, so each such plan's stage has ended. Each order of it is
        settled by `OrderPath.settle`, which sends nothing. An order in doubt
        alarms, since a crash writes no entry and this can be the first a person
        hears of it. One given up as lost alarms from the order path.
        """
        held = sorted([*view.decisions.items(), *view.closes.items()], key=lambda one: one[0])
        plans = [entry for _, entry in held if not _settled_plan(entry, view)]
        if not plans:
            return view
        stage = self._run.stage

        keep = keeper(decision, self._run.deployment, self._run.run, stage, at)
        failed: list[str] = []
        added = ""
        for planned in [o for entry in plans for o in entry.orders]:
            name = planned.client_order_id
            try:
                settled = path.settle(name, keep, stage, at)
            except Outage as outage:
                # Every later order would meet the same outage, so nothing more is tried. Its
                # own alarm went, and this one names each order, which nothing else does.
                names = ", ".join(o.client_order_id for e in plans for o in e.orders)
                when = ", ".join(dict.fromkeys(e.decision_at.isoformat() for e in plans))
                left = (
                    f"nothing more is settled of the decisions at {when}, whose orders are {names}"
                )
                step = self._account.site("Look each up on the broker's site")
                page = f"a store stopped answering, so {left}. {step}"
                added = self._alarm(NOT_SETTLED(page, scope=name), report) or added
                said = [*failed, outage.reason, left[0].upper() + left[1:]]
                raise Halt(f"account {self._account.alias}: {'. '.join(said)}{added}") from None
            except Halt as halt:
                failed.append(halt.reason)
                added = self._alarm(NOT_SETTLED(halt.reason, scope=name), report) or added
                continue
            if settled.said and settled.state is not OrderState.LOST:
                added = self._alarm(NOT_SETTLED(settled.said, scope=name), report) or added
        view = self._account.view(report)
        said: list[str] = []
        for entry in plans:
            if _settled_plan(entry, view):
                continue
            stands = [
                _stands(o.client_order_id, view.orders.get(o.client_order_id)) for o in entry.orders
            ]
            what = f"close of {entry.strategy} at the " if isinstance(entry, CloseEntry) else ""
            when = entry.decision_at.isoformat()
            said.append(f"the {what}decision at {when} is not settled: {'; '.join(stands)}")
        if said:
            raise Halt(f"account {self._account.alias}: {'. '.join([*failed, *said])}{added}")
        return view

    def _alarm(self, alarm: Alarm, report: Callable[[], None]) -> str:
        """Send an alarm once in this process, and say what a halt adds where it went nowhere.

        A stored lookup's key is under each decision's own prefix, so it is left out of
        what makes two alarms the same cause.
        """
        said = same_cause(alarm.reason)
        if said in self._said:
            return ""
        self._said.add(said)
        return self._account.alarm(alarm, report)

    # Step 8

    def _past_their_session(
        self, orders: list[OrderRecord], at: datetime, report: Callable[[], None]
    ) -> None:
        """Alarm on each order still open past the close it was to end by, which halts nothing.

        Both sides hold it open, so the comparison agrees. A day with no bar
        for its instrument leaves a simulated order so. It goes once in a
        process, and a restart sends it again.
        """
        for order in orders:
            name = order.intent.client_order_id
            _, sent_for, _ = read_order_id(name)
            close = load_sessions().opened_by(sent_for).close
            if close < at:
                self._alarm(
                    OPEN_PAST_CLOSE(
                        f"the order {name} is still open after its session's close at "
                        f"{close.isoformat()}",
                        scope=name,
                    ),
                    report,
                )

    # Step 9

    def _session_value(
        self, decision: StageDecision, book: Book, view: View, snapshot: Snapshot, at: datetime
    ) -> Valuation | None:
        """V as the session's earliest decision that stored it did, or `None` where none did.

        The journal's recover `read` entries name each earlier decision of the
        session whose recover reached its read, and each recover journals its
        read before it stores V. Their results are read oldest first, halted
        ones included, up to the first that holds no halt, which lists
        `valuation.json` exactly once or halts this decision. A later decision
        copies that V rather than building its own, so a fee or a broker's
        correction journaled between the two is in the day's loss and the
        gate, and not folded into V.

        Each instrument V or the book holds or works must be of one series in
        both decisions' snapshots, at its bar of V's session. A change of series
        between the two is in neither snapshot's own lookback, and would read as
        a gain or a loss. So it halts, and halts every later decision of the
        session, which compares with the same source. So does a close of V's
        session in this decision's snapshot other than the mark V holds, since
        the copy would measure the day's loss from a close data has since
        replaced.
        """
        run = self._run
        stage = run.stage
        for source in earlier_in_session(view.reads.values(), stage, at):
            if decision.earlier(stage, source).halt is not None:
                continue
            value = decision.entry(stage, VALUATION_OUTPUT, Valuation, at=source)
            then = decision.snapshot(self._data_stage, at=source)
            for instrument in sorted({*value.positions, *held(book)}):
                bar = session_bar(snapshot, instrument, value.session)
                one = series_of(session_bar(then, instrument, value.session))
                two = series_of(bar)
                if one != two:
                    raise Halt(
                        f"{instrument}'s bar for {value.session.isoformat()} is of {one} in the "
                        f"snapshot of the decision at {source.isoformat()}, whose valuation this "
                        f"decision copies, and of {two} in this decision's, so the two are of "
                        "two series"
                    )
                mark = value.marks.get(instrument)
                if mark is not None and bar.close != mark:
                    raise Halt(
                        f"{instrument}'s close for {value.session.isoformat()} is {bar.close} in "
                        f"this decision's snapshot and {mark} in the valuation of the decision at "
                        f"{source.isoformat()}, which this decision copies"
                    )
            return value
        table = load_sessions()
        session = table.opened_by(at)
        before = table.before(session.day)
        if view.sent_at is not None and view.sent_at > before.close:
            raise Halt(
                f"an order was sent at {view.sent_at.isoformat()}, after the close of "
                f"{before.day.isoformat()}, and no earlier decision in the session of "
                f"{session.day.isoformat()} stored the valuation that order was checked against"
            )
        return None

    # Steps 10 and 11

    def _caps(
        self,
        decision: StageDecision,
        stored: Own[HardCaps] | None,
        blob: tuple[BlobRef, bytes] | None,
        at: datetime,
        report: Callable[[], None],
    ) -> BlobRef:
        """The stored caps file, whose header names the owner's blob it was parsed from.

        `stored` is the file an earlier attempt stored, and `blob` the owner's
        blob this attempt read, each read before the account check. Caps that
        did not judge this attempt's settings hold the account, since the other
        instance's result may stand, and this attempt's halt with it lost.
        """
        key = caps_key(self._account.alias)
        if stored is None:
            if blob is None:
                raise RuntimeError("recover read no caps and found none stored")
            parsed = parse_caps(blob[1], self._account.alias)
            stored = decision.keep(CAPS_OUTPUT, HardCaps, parsed)
        sha256 = stored.header.inputs.get(key)
        if sha256 is None:
            raise Halt(f"{stored.ref.key} does not name {key}, which its caps came from")
        if blob is not None and sha256 != blob[0].sha256:
            # Another instance stored the file while this one asked the broker, after a rewrite.
            why = (
                f"{stored.ref.key} came from another caps blob than the one this attempt judged "
                "the account's settings by, so the caps were rewritten while two instances ran "
                "this decision"
            )
            raise Halt(f"{why}{self._account.hold(ACCOUNT_SETTINGS, at, why, report)}")
        # The blob the stored file came from, whatever this attempt read.
        decision.names(BlobRef(key, sha256))
        return stored.ref

    def _files(
        self,
        decision: StageDecision,
        book: Book,
        view: View,
        snapshot: Snapshot,
        at: datetime,
        copied: Valuation | None,
    ) -> tuple[BlobRef, ...]:
        """`book.json`, `valuation.json` and any `holdings.json`, each as first stored.

        V is the copy `copied` where an earlier decision of the session stored
        it, and otherwise worked out from the stored book. The holdings are of
        the stored book too.
        """
        # Worked out ahead of the book's own file, so a book nothing can value, or whose shares
        # its fills do not give, is not stored.
        made = _value(book, view, snapshot, at) if copied is None else copied
        holdings = self._holdings(book, view)
        kept = decision.keep(BOOK_OUTPUT, Book, book)
        if kept.entry != book:
            # An earlier attempt's, which the journal may have grown past and nothing else.
            if replace(kept.entry, replayed_through=book.replayed_through) != book:
                raise Halt(f"{kept.ref.key} holds another book than the journal's")
            if copied is None:
                made = _value(kept.entry, view, snapshot, at)
            holdings = self._holdings(kept.entry, view)
        value = decision.keep(VALUATION_OUTPUT, Valuation, made)
        if value.entry != made:
            raise Halt(f"{value.ref.key} holds another valuation than this attempt built or copied")
        if holdings is None:
            return kept.ref, value.ref
        read = decision.keep(HOLDINGS_OUTPUT, HoldingsRead, holdings)
        if read.entry != holdings:
            raise Halt(f"{read.ref.key} holds other holdings than {kept.ref.key} and its fills")
        return kept.ref, value.ref, read.ref

    def _holdings(self, book: Book, view: View) -> HoldingsRead | None:
        """The holdings of each strategy that reads them, or `None` where none does.

        The shares and the working orders are `book`'s. The entry prices and the opening
        times come from the fills up to the last entry `book` was replayed through, which
        halts where those fills add up to other shares than the book's.
        """
        if not self._readers:
            return None
        fills = view.fills_by_strategy(book.replayed_through)
        found: dict[str, Holdings] = {}
        for name in self._readers:
            shares = dict(book.positions_by_strategy.get(name, {}))
            legs = held_legs(fills.get(name, ()))
            if (filled := {i: leg.qty for i, leg in legs.items()}) != shares:
                odd = [
                    f"{i} is {filled.get(i, 0)} by its fills and {shares.get(i, 0)} in the book"
                    for i in sorted({*filled, *shares})
                    if filled.get(i) != shares.get(i)
                ]
                raise Halt(
                    f"account {self._account.alias}: {name}'s fills do not add up to the shares "
                    f"its book holds: {'; '.join(odd)}. Its entry prices would be of other shares"
                )
            working = book.open_orders_by_strategy.get(name, ())
            found[name] = Holdings(
                strategy=name,
                legs={i: replace(leg, qty=shares[i]) for i, leg in legs.items()},
                working=tuple(WorkingOrder(o.instrument, o.qty) for o in working),
            )
        return HoldingsRead(found)


def fills_since(view: View) -> datetime:
    """The time the records and the fills are asked from, before any the journal may not hold.

    A record the broker dates earlier than this is never fetched, so the cash it
    moved shows as a difference and halts.

    It is one day before the earlier of two times, and never before the account
    was opened, whose opening cash holds every fill before it.

    1. The newest recover read whose decision has a `decision` entry after it. A
       read alone proves nothing, because a recover that stored one and then
       halted journaled no fill of it. A `close` of that decision does not count,
       which only asks from an earlier time.
    2. The `sending` of the oldest order that has not ended.
    """
    opened = view.opened_at
    if opened is None:
        raise Halt(f"the journal of {view.account} holds no opening, so no fill can be dated")
    decided = view.decided
    done = [
        entry.at
        for seq, entry in view.reads.items()
        if entry.stage == RECOVER_STAGE and decided.get(entry.decision_at, 0) > seq
    ]
    sent = [order.sent_at for order in view.live.values() if order.sent_at is not None]
    times = ([max(done)] if done else []) + ([min(sent)] if sent else [])
    return max(opened, min(times) - _LATE) if times else opened


def _settled_plan(entry: DecisionEntry | CloseEntry, view: View) -> bool:
    """Whether each order of a plan stands where a lookup or a fill alone moves it on."""
    return _finished(view.orders.get(o.client_order_id) for o in entry.orders)


def _finished(orders: Iterable[OrderRecord | None]) -> bool:
    """Whether a plan's orders each stand where a lookup or a fill alone moves them on."""
    found = list(orders)
    if any(order is not None and order.state in UNSETTLED for order in found):
        return False
    missing = found.count(None)
    return missing in (0, len(found))


def _stands(name: str, order: OrderRecord | None) -> str:
    if order is None:
        return f"the order {name} has no entry"
    when = "never" if order.sent_at is None else f"at {order.sent_at.isoformat()}"
    return f"the order {name} is {order.state}, its sending stored {when}"


def _value(book: Book, view: View, snapshot: Snapshot, at: datetime) -> Valuation:
    """V at the close of the session before the decision's, built where no earlier one stored it.

    `_session_value` halts first where an order was sent strictly after that
    close and no earlier decision stored V. One sent at the close itself belongs
    to the session that closed.

    A fill an `outside_fill` brought in can be dated after that close too. V
    leaves it out, so what the trade made or lost is in the day's loss.
    """
    table = load_sessions()
    before = table.before(table.opened_by(at).day)
    return value_book(_at_close(book, view, before.close), snapshot, before.day)


def _at_close(book: Book, view: View, close: datetime) -> Book:
    """`book` without each fill an `outside_fill` brought in that the broker dates past `close`.

    `book` can be one an earlier attempt stored, so only the entries it was
    built through are undone. A fill dated at the close belongs to the session
    that closed.
    """
    late = [
        (one.entry.strategy, fill)
        for seq, one in view.outside_fills.items()
        if seq <= book.replayed_through
        for fill in one.fills
        if fill.at > close
    ]
    if not late:
        return book
    positions = {name: dict(held) for name, held in book.positions_by_strategy.items()}
    cash = [book.cash]
    for strategy, fill in late:
        held = positions.setdefault(strategy, {})
        where = f"the position in {fill.instrument} at the last close"
        was = held.get(fill.instrument, Decimal(0))
        held[fill.instrument] = exact_total(where, (was, fill.qty.copy_negate()))
        cash.append(exact_product(f"the cost of the fill {fill.fill_id}", fill.qty, fill.price))
    # A book names no position of zero shares, so one the fills opened leaves it whole.
    positions = {name: {i: q for i, q in held.items() if q} for name, held in positions.items()}
    return replace(
        book,
        positions_by_strategy={name: held for name, held in positions.items() if held},
        cash=exact_total("the cash at the last close", cash),
    )
