"""One read of the broker and what the journal takes from it, which every execution stage runs.

Recover reads the broker before any model runs, the send stage reads it again
right before it plans, and the read after the close reads it once a session's
close has passed. Between one decision's send result and the next decision,
execution's sync thread reads it about once a minute, as
`execution/sync_thread.py` says, so a fill reaches the journal within minutes
rather than at the next recover. Each does the same four things, from here, so
they never drift apart. Recover and the read after the close also store the
read as a capture first and reconcile after it, through `checked_read`, so a
second attempt at either halts the same way where the account moved. The sync
thread compares no holdings, because a fill can post before the broker's
position catches up.

1. `read_broker` asks for the positions, the open orders, the cash, the records
   the broker booked on its own and the fills since a time, in that order, so a
   record or a fill that lands between two reads is a difference and never a match.
2. `journal_read` records the `read` entry that names the stored capture, before
   any value in it changes the journal, and halts on a read that did not come
   whole. `changes` says whether a read would change the journal at all, so the
   sync thread stores and journals nothing for a read that would not, beyond a
   pull of the kill switch still owed.
3. It records an entry for each new record, fill and open order the broker
   lists, as `execution/outside.py` sorts them, and halts on a fill in dispute
   or anything kept as unmatched, ahead of any lookup. Before it halts, it makes
   each pull of the kill switch an unmatched order or fill owes, as
   `execution/outside_pull.py` says.
4. It looks up each order the journal holds at the broker that the broker no
   longer lists, and records the entry of its end, or halts. Every answer is
   stored as it came, and a `read` entry names it, before anything judges it.
   A `CancelSent` order's lookup goes through `OrderPath.cancel_lookup` and is
   judged by the cancel's own rule. Any other goes through
   `OrderPath.ended_lookup`, and each halt names the stored answer where one
   was stored. Each pending `row_cancel` whose id the broker no longer lists
   is looked up through `OrderPath.row_lookup`, which journals an answer only
   where it settles the cancel.

What a person reads shows a broker's order or fill id where it is one the
journal takes, and no other text of the broker's.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial

from ithildinruntime.core import (
    ACCOUNT_OUTPUT,
    BOOK_DIFFERS,
    UNJUDGED_STAGE,
    AccountRead,
    Ack,
    BlobRef,
    BrokerOrder,
    BrokerState,
    BrokerUnavailable,
    Clock,
    ClockRead,
    CodecError,
    Halt,
    OrderLookup,
    OrderRecord,
    OrderState,
    Outage,
    Outcome,
    StageDecision,
    clock_key,
    lookup_key,
    reconcile,
)
from ithildinruntime.journal import (
    DOUBTFUL,
    ENDED,
    NOT_SENT,
    OPEN,
    RAW_LIMIT,
    ExpiredEntry,
    NumberTaken,
    ReadEntry,
    RejectedEntry,
    View,
)

from .account import Account, StageRecord
from .order_path import OrderPath, copy_differs, ended_entry
from .outside import fill_entry, load_ranges, order_entry, record_entry

__all__ = [
    "AT_THE_BROKER",
    "LOOKUP_LIMIT",
    "PULL_LIMIT",
    "Answered",
    "WRITE_LIMIT",
    "UNSETTLED",
    "Keep",
    "clock_keeper",
    "account_moved",
    "changes",
    "checked_read",
    "differences",
    "journal_read",
    "keep_at",
    "keeper",
    "read_broker",
    "recorded",
    "same_cause",
]

# The longest one write to the store takes: its retry's deadline, 20 seconds, and one try's
# overrun past it, as `core.Retry` says.
WRITE_LIMIT = timedelta(seconds=40)
# The longest one lookup of an order the broker no longer lists takes, as the sync thread makes
# it: the broker's call, and three writes, each after a read of the journal at the same limit as a
# write. The three are its answer stored, the `read` entry that names it and the entry of its end,
# as `OrderPath._kept` and `_journaled` make them. A cancel's lookup takes longer, and the sync
# makes none.
LOOKUP_LIMIT = timedelta(seconds=20) + 6 * WRITE_LIMIT
# The longest one pull of the kill switch takes, as `outside_pull` makes it: a read of the journal
# before the switch's create, the create, a read before its entry, and the entry, each at the
# limit of a write.
PULL_LIMIT = 4 * WRITE_LIMIT
# How many numbers one entry may lose to another writer.
_NUMBERS = 100
# An order the broker has, as the journal's own groups of states give it, and every other
# state that has not ended, which only a lookup, a person or recover's settling moves on.
# A state no group names is unsettled, so it halts rather than being looked up.
AT_THE_BROKER = OPEN - NOT_SENT - DOUBTFUL
UNSETTLED = frozenset(OrderState) - ENDED - AT_THE_BROKER
_RECEIVED = datetime(2000, 1, 1, tzinfo=UTC)
# A stored lookup's key, which names its decision.
_STORED = re.compile(r"runs/\S+?/lookup-[0-9]+\.json")


def same_cause(reason: str) -> str:
    """A reason with each stored lookup's key left out, so two pages of one cause read the same.

    A stored lookup's key is under each decision's own prefix, so it would
    otherwise make one cause standing across decisions page at every one.
    """
    return _STORED.sub("a stored lookup", reason)


class Answered(Halt):
    """A halt on a lookup's own stored answer, which the same lookup would give again.

    `ahead` says the answer may only be ahead of the broker's fills: for a buy or
    a sale alike, it shows more shares filled than the journal holds, on the
    order's own side and no more than its size. Any other answer, such as fewer
    shares filled, is a conflict no wait explains.
    """

    def __init__(self, reason: str, *, ahead: bool) -> None:
        super().__init__(reason)
        self.ahead = ahead


class Keep:
    """What stores one answer of a broker's about one order, as it came, and gives the stored file.

    Called, it stores the answer and names it in every later header. The sync
    stores through `quietly` instead, which leaves naming to `listed`, so each
    stored answer's bytes, and the result and headers that follow, are the
    same whichever attempt or instance asked the broker. `key_of` gives the
    key of the answer numbered `n`, such as `keeper`'s `lookup-<n>.json` under
    a stage's prefix, or the sync thread's key under its pass's time. It
    remembers the last number it stored at and starts there, so the send
    stage's late lookups of an order read no key below it.
    """

    def __init__(self, decision: StageDecision, key_of: Callable[[int], str]) -> None:
        self._decision = decision
        self._key = key_of
        self._folder = self._key(1).rpartition("/")[0]
        # The number of the last answer stored, where the next store starts reading.
        self._last = 1
        # What `quietly` stored, in order, which no read of the store is needed to list.
        self.made: list[BlobRef] = []

    def __call__(self, found: OrderLookup) -> BlobRef:
        return self._stored(found, named=True)

    def quietly(self, found: OrderLookup) -> BlobRef:
        """Store the answer, listed in the result and named in no header until `listed` names it."""
        ref = self._stored(found, named=False)
        if ref not in self.made:
            self.made.append(ref)
        return ref

    def _stored(self, found: OrderLookup, *, named: bool) -> BlobRef:
        asked: list[int] = []

        def key_of(n: int) -> str:
            asked.append(n)
            return self._key(n)

        ref = _stored(self._decision, key_of, found, named=named, start=self._last)
        self._last = asked[-1]
        return ref

    def listed(self, refs: Sequence[BlobRef]) -> None:
        """List and name, in `refs`' order, each lookup of this stage at this decision alone."""
        self._decision.lists([ref for ref in refs if self._mine(ref.key)])

    def _mine(self, key: str) -> bool:
        folder, _, name = key.rpartition("/")
        number = name.removesuffix(".json").rpartition("-")[2]
        return folder == self._folder and number.isdigit() and self._key(int(number)) == key


def keeper(decision: StageDecision, deployment: str, run: str, stage: str, at: datetime) -> Keep:
    """Store each lookup of a decision afresh, at `lookup-<n>.json` under the stage's prefix."""
    return Keep(decision, lambda n: lookup_key(deployment, run, at, stage, n))


def clock_keeper(
    decision: StageDecision, deployment: str, run: str, stage: str, at: datetime
) -> Callable[[str, ClockRead], BlobRef]:
    """Store each read of the broker's clock afresh, at `clock-<order>-<n>.json` under the stage.

    Each is stored before it is judged, listed in the result and named in every
    later header, so a replay finds each order's read.
    """

    def stored(order: str, read: ClockRead) -> BlobRef:
        try:
            key_of = partial(clock_key, deployment, run, at, stage, order)
            return decision.fresh(key_of, ClockRead, read).ref
        except CodecError:
            # Its text quotes a field, and the field came from the broker.
            raise Halt(
                f"what the broker answered of its clock before {order} is no stored read"
            ) from None

    return stored


def keep_at(
    decision: StageDecision, key_of: Callable[[int], str]
) -> Callable[[OrderLookup], BlobRef]:
    """Store each lookup afresh, at the first number `key_of` leaves free, named in every header.

    The kill switch's pass hands it keys under the pull's own folder.
    """
    return lambda found: _stored(decision, key_of, found, named=True)


def _stored(
    decision: StageDecision,
    key_of: Callable[[int], str],
    found: OrderLookup,
    *,
    named: bool,
    start: int = 1,
) -> BlobRef:
    try:
        return decision.fresh(key_of, OrderLookup, found, named=named, start=start).ref
    except CodecError:
        # Its text quotes a field, and the field came from the broker.
        raise Halt(
            f"what the broker answered of {found.client_order_id} is no stored lookup, so it "
            "is not stored and nothing settles the order"
        ) from None


def read_broker(path: OrderPath, since: datetime) -> AccountRead:
    """The five reads of the broker, the fills last, each failure a halt naming the call."""
    # In this order, so a fill that lands between two reads is a difference and never a match.
    return AccountRead(
        positions=_asked(path.positions),
        open_orders=_asked(path.open_orders),
        cash=_asked(path.account),
        since=since,
        records=_asked(lambda: path.activities(since)),
        fills=_asked(lambda: path.fills(since)),
    )


def checked_read(
    account: Account,
    path: OrderPath,
    view: View,
    decision: StageDecision,
    since: datetime,
    *,
    deployment: str,
    run: str,
    stage: str,
    at: datetime,
    clock: Clock,
    report: Callable[[], None],
    attempts: str,
    when: str = "",
    holds: bool = True,
    standby: bool = False,
) -> tuple[AccountRead, BlobRef, View, int]:
    """Read the broker, store the capture, journal it and reconcile, or halt.

    It gives the read that counts, the capture's ref, the view after it and the
    number of its `read` entry. The first attempt's capture counts, and a later
    attempt whose read differs from it in a way that may be a move halts,
    naming `attempts`. A difference between the book and the broker halts,
    with `when` ahead of the words, each late order a takeover named included.
    Where `holds`, as for recover, the difference also holds the account on
    `BOOK_DIFFERS` until a person clears it. The read after the close passes
    false, since the next recover reads the same fills and holds where it still
    stands. It also passes `standby`, since one instance there stands by while
    another reads, so a later capture's alarm names a slow holder beside a crash.
    """
    made = read_broker(path, since)
    doubted = any(order.state in DOUBTFUL for order in view.live.values())

    def unjudged(later: BlobRef) -> None:
        # Named though nothing judges it, since a row or a page of it can show an order in doubt,
        # which is then never given up.
        nonlocal view
        view = recorded(
            account, view, lambda v: _read_entry(v, UNJUDGED_STAGE, later, made, at, clock), report
        )

    capture = decision.capture(
        ACCOUNT_OUTPUT,
        AccountRead,
        made,
        lambda a, b: differences(a, b, standby=standby),
        unjudged if doubted else lambda later: None,
    )
    read = capture.entry
    if moved := account_moved(read, made) if read != made else ():
        # The two reads differ, so the account may have moved and its files would be stale. Both
        # are named, the later one first, as another instance may have sent an order since `view`.
        if capture.later is not None:
            unjudged(capture.later)
        recorded(
            account, view, lambda v: _read_entry(v, stage, capture.ref, read, at, clock), report
        )
        raise Halt(
            f"{capture.ref.key} and this attempt's read of the broker differ in "
            f"{', '.join(moved)}, so the account may have moved between two attempts at "
            f"{attempts}"
        )
    _, seq = journal_read(
        account,
        path,
        view,
        capture.ref,
        read,
        stage=stage,
        at=at,
        clock=clock,
        keep=keeper(decision, deployment, run, stage, at),
        report=report,
    )
    view = account.view(report, book=True)
    # The account's book, a contract-suite run's orders and fills with it, as the broker holds them.
    if found := reconcile(view.account_book, view.live.values(), read, view.late):
        said = "; ".join(str(difference) for difference in found)
        reason = f"{when}the book and the broker differ, as {capture.ref.key} holds it: {said}"
        held = account.hold(BOOK_DIFFERS, at, reason, report) if holds else ""
        raise Halt(f"{reason}{held}")
    return read, capture.ref, view, seq


def journal_read(
    account: Account,
    path: OrderPath,
    view: View,
    ref: BlobRef,
    read: AccountRead,
    *,
    stage: str,
    at: datetime,
    clock: Clock,
    keep: Keep,
    report: Callable[[], None],
    guard: Callable[[timedelta], None] = lambda limit: None,
    cancels: bool = True,
) -> tuple[View, int]:
    """Journal one stored read of the broker, and return the view after it and its entry's number.

    `ref` is the stored capture that holds `read`. A read that did not come
    whole halts once its `read` entry is stored, and so does a fill in
    dispute or anything kept as unmatched, ahead of any lookup. `keep` stores
    the lookup of each order the broker no longer lists, before it is judged.
    Once the lookups end, or one halts, every lookup a `read` entry of this
    stage at this decision names after the capture's own is listed in the
    decision's result, in the journal's order, whichever attempt or instance
    stored it, and then any this attempt stored that the journal does not
    name. The journal is read for this no more: the listing takes the view the
    lookups last read, so a halt or an outage that stopped them goes on
    unchanged. Another instance's lookup journaled after that view is left to
    its own result.

    `guard` is called before each write to the journal, with `WRITE_LIMIT`,
    before each pull of the kill switch, with `PULL_LIMIT`, after a failed
    write with `WRITE_LIMIT + PULL_LIMIT`, and before each lookup, with
    `LOOKUP_LIMIT`, and raises to stop there, as
    the sync thread's does near the next decision. A guard's halt goes on as
    any other, the lookups listed first. A write of its own retried after
    another writer took its number is guarded again. A pull's own entry is
    not, as the sync thread's step 2 says.

    `cancels` false looks up no `CancelSent` order and no cancel by the
    broker's id, as the sync thread asks: their cancels keep their own
    deadline, and recover, the kill switch's pass and execution's start look
    them up.
    """

    # Whether `guard` stopped the writes, which leaves an owed pull to the next reader.
    stopped = [False]

    def guarded(
        decide: Callable[[View], StageRecord | None],
    ) -> Callable[[View], StageRecord | None]:
        # Asked only where there is something to write, so a held entry costs no guard.
        def decided(v: View) -> StageRecord | None:
            made = decide(v)
            if made is not None:
                try:
                    guard(WRITE_LIMIT)
                except BaseException:
                    stopped[0] = True
                    raise
            return made

        return decided

    view = recorded(
        account, view, guarded(lambda v: _read_entry(v, stage, ref, read, at, clock)), report
    )
    seq = next(n for n, entry in view.reads.items() if entry.ref == ref)
    if short := read.short:
        raise Halt(f"the broker's {', '.join(short)} did not come whole, as {ref.key}")
    ranges = load_ranges()
    try:
        for one in read.records.records:
            made = guarded(lambda v, r=one: record_entry(v, r, seq, ranges))
            view = recorded(account, view, made, report)
        for fill in read.fills.fills:
            made = guarded(lambda v, f=fill: fill_entry(v, f, seq))
            view = recorded(account, view, made, report)
        for listed_order in read.open_orders.orders:
            made = guarded(lambda v, o=listed_order: order_entry(v, o, seq))
            view = recorded(account, view, made, report)
    except Exception as error:
        # A write that fails after an unmatched entry landed still owes that entry its pull, made
        # first, as `outside_pull` says. A new view holds a write that landed with its answer
        # lost, and the last one stands where none can be read. A pull that fails pages on its
        # own, and this stop goes on. A stop `guard` made writes nothing more, and the next
        # reader pulls. Nor does the read and the pull start unless the limits of the read and
        # the pull remain, so the guard is asked again first. Where it stops them, near the next
        # decision, past the pass's own limit or as the process ends, the next pass or recover
        # pulls, and recover makes the pull before anything that can halt it.
        if stopped[0]:
            raise
        try:
            guard(WRITE_LIMIT + PULL_LIMIT)
        except BaseException:
            raise error from None
        with suppress(Exception):
            view = account.view(report)
        if view.unmatched:
            with suppress(Outage, Halt):
                account.pull_owed(view, report)
        raise
    # Each order or fill kept as unmatched owes a pull of the kill switch, made here at once,
    # as `outside_pull` says, and its words join the halt the book raises below.
    pulled = ""
    if view.owed_pulls:
        # The pull starts only where its limit remains, as a quiet pass's does. Where the guard
        # stops it, the pass stops, and the next pass or recover pulls. A stop at the pass's own
        # limit says so, since the entries it read are journaled and only the pull is not.
        try:
            guard(PULL_LIMIT)
        except Halt as halt:
            if type(halt) is not Halt:
                raise
            names = ", ".join(name for _, name in view.owed_pulls)
            raise Halt(
                f"{halt.reason}. The entries it read are journaled, and the kill switch pull "
                f"they owe under {names} is not made, so the next pass or recover makes it"
            ) from None
    if view.unmatched:
        try:
            pulled = account.pull_owed(view, report)
        except Outage:
            raise
        except Halt as halt:
            pulled = f". {halt.reason}"
    if view.unread is not None and not pulled:
        # The book below reads an owner's blob the store did not give, so it is asked again. That
        # comes after the pull, which waits on no blob.
        guard(WRITE_LIMIT)
        view = account.booked(view, report)
    # A fill in dispute, and anything kept as unmatched, halts here, ahead of any lookup.
    try:
        _ = view.book
    except Halt as halt:
        raise Halt(f"{halt.reason}{pulled}") from None
    listed = {order.broker_order_id for order in read.open_orders.orders}
    try:
        for name, order in view.live.items():
            if order.state is OrderState.CANCEL_SENT and order.broker_order_id not in listed:
                if not cancels:
                    continue
                # A cancel's lookup is stored before it is judged, by the cancel's own rule.
                guard(LOOKUP_LIMIT)
                path.cancel_lookup(name, keep.quietly, stage, at)
                view = account.view(report)
            elif order.state in AT_THE_BROKER and order.broker_order_id not in listed:
                guard(LOOKUP_LIMIT)
                view = _ended(account, name, order, path, report, keep, stage, at)
        for row in view.pending_rows if cancels else ():
            if row.entry.broker_order_id not in listed:
                guard(LOOKUP_LIMIT)
                # A cancel by the broker's id the kill switch's pass left pending, whose lookup
                # settles it once the broker no longer lists the order, whatever the switch reads.
                path.row_lookup(row, keep.quietly, stage, at)
                view = account.view(report)
    except Halt:
        # With no read of the journal, which may be what stopped answering, so the halt or the
        # outage that stopped the lookups goes on unchanged.
        _lookups(keep, view, seq, stage, at)
        raise
    _lookups(keep, view, seq, stage, at)
    return view, seq


def _lookups(keep: Keep, view: View, seq: int, stage: str, at: datetime) -> None:
    """List the sync's lookups `view` names after the capture's own `read`, in the journal's order.

    Then each this attempt stored that `view` does not name, as an outage
    leaves one, in the order it was stored.
    """
    named = [
        entry.ref
        for n, entry in sorted(view.reads.items())
        if n > seq and entry.stage == stage and entry.decision_at == at
    ]
    keep.listed([*named, *(ref for ref in keep.made if ref not in named)])


def changes(view: View, read: AccountRead) -> bool:
    """Whether journaling `read` on `view` would write any entry past its own `read`.

    That is a record, a fill or an open order `execution/outside.py` turns into
    an entry the view does not hold, or an order at the broker that
    `journal_read` would look up because the broker no longer lists it, unless
    the book halts on a hold, ahead of every lookup, as `journal_read`'s does.
    A `CancelSent` order and a cancel by the broker's id are not news, because
    the sync passes `cancels` false. It halts where `journal_read` would halt on one of
    the entries, as on a fill of an order under an id the journal refuses. A read that did not come
    whole changes nothing here, and its caller says so.
    """
    ranges = load_ranges()
    # The number of the read's own entry, which no entry asked of here is written under.
    unwritten = view.through.seq + 1
    if any(record_entry(view, r, unwritten, ranges) for r in read.records.records):
        return True
    if any(fill_entry(view, f, unwritten) for f in read.fills.fills):
        return True
    if any(order_entry(view, o, unwritten) for o in read.open_orders.orders):
        return True
    try:
        _ = view.book
    except Halt:
        # `journal_read` halts at the book ahead of every lookup, so a held account looks nothing
        # up, and a pass that would only have looked up writes nothing.
        return False
    listed = {order.broker_order_id for order in read.open_orders.orders}
    return any(
        order.state in AT_THE_BROKER - {OrderState.CANCEL_SENT}
        and order.broker_order_id not in listed
        for order in view.live.values()
    )


def recorded(
    account: Account,
    view: View,
    decide: Callable[[View], StageRecord | None],
    report: Callable[[], None],
) -> View:
    """Record what `decide` says on a view, deciding again on a new one each time a number goes.

    It says nothing where the view already holds it, so an entry another
    instance recorded is seen and not repeated.
    """
    for _ in range(_NUMBERS):
        record = decide(view)
        if record is None:
            return view
        try:
            return account.record(view, record, report)
        except NumberTaken:
            view = account.view(report)
    raise Halt(f"other writers took {_NUMBERS} numbers of the journal in a row")


def _read_entry(
    view: View, stage: str, ref: BlobRef, read: AccountRead, at: datetime, clock: Clock
) -> ReadEntry | None:
    if any(entry.ref == ref for entry in view.reads.values()):
        return None
    # Never later than now, whatever clock an adapter dates its pages by, since the next
    # recover asks for the fills from this time.
    came = [page.at for part in read.reads.values() for page in part.received]
    return ReadEntry(stage, at, ref, min(clock.now(), *came))


def _ended(
    account: Account,
    name: str,
    order: OrderRecord,
    path: OrderPath,
    report: Callable[[], None],
    keep: Keep,
    stage: str,
    at: datetime,
) -> View:
    """Journal how an order the broker no longer lists ended, or halt naming its stored lookup."""
    broker = order.broker_order_id
    if broker is None:
        raise Halt(f"the order {name} is {order.state} under no broker's id")
    ack, ref = path.ended_lookup(name, broker, keep.quietly, stage, at)
    record = _end_entry(name, order, ack, ref.key)

    def decide(v: View) -> StageRecord | None:
        return record if name in v.live else None

    try:
        return recorded(account, account.view(report), decide, report)
    except Outage:
        raise
    except Halt as halt:
        # A refused entry is never stored, so the fold's halt cannot name the answer itself. An
        # expiry whose fills the journal does not yet hold is refused, and is ahead of them where
        # its fill is on the order's side and within its size.
        ahead = isinstance(record, ExpiredEntry) and _ahead(record.filled, order)
        raise Answered(f"{halt.reason}, as {ref.key}", ahead=ahead) from None


def _asked[R](call: Callable[[], R]) -> R:
    """A read of the broker, whose failure halts naming the call and the kind of error alone."""
    try:
        return call()
    except BrokerUnavailable as error:
        reason = f"{error}"
    raise Halt(reason)


def _end_entry(name: str, order: OrderRecord, ack: Ack, key: str) -> ExpiredEntry | RejectedEntry:
    """The entry a lookup of an order the broker no longer lists comes to, or a halt naming `key`.

    `key` is where the answer is stored.
    """
    what = f"the order {name}, the broker's {order.broker_order_id}, is not listed open"
    copy = ack.order
    if ack.outcome is not Outcome.ACCEPTED or copy is None:
        raise Answered(f"{what}, and its lookup found no such order, as {key}", ahead=False)
    broker = order.broker_order_id
    if ack.broker_order_id != broker or copy_differs(order.intent, copy, broker):
        raise Answered(f"{what}, and its lookup found another order, as {key}", ahead=False)
    ended = ended_entry(name, copy, ack.raw[:RAW_LIMIT], len(ack.raw) > RAW_LIMIT, ack.received_at)
    if ended is not None:
        return ended
    state = copy.state.value if isinstance(copy.state, BrokerState) else "in no state"
    said = f"{what}, and its lookup says {state} with {copy.filled} filled, as {key}"
    raise Answered(said, ahead=_ahead(copy.filled, order))


def _ahead(filled: Decimal, order: OrderRecord) -> bool:
    """Whether an answer's `filled` is more of the order than the journal holds, on its side.

    A fill on the other side, or past the order's own size, is a conflict no wait explains.
    """
    size = order.intent.qty
    return filled * size > 0 and abs(order.filled) < abs(filled) <= abs(size)


def differences(first: AccountRead, later: AccountRead, *, standby: bool = False) -> str:
    """What differs between two captures of one decision's account, for the alarm.

    `standby` is true for a stage where one instance reads while another stands
    by, so a second attempt also comes from a holder slower than the handoff.
    """
    one, two = _undated(first), _undated(later)
    named = [name for name, part in one.items() if part != two[name]]
    if not named:
        said = "Only the times the pages came differ, as on a second attempt after a crash"
        if standby:
            said += ", or a standby's read after the claim's holder took past the handoff"
        return said
    return f"These differ: {', '.join(named)}"


def _undated(read: AccountRead) -> dict[str, object]:
    """Each part of a capture without the times it came."""
    fills = tuple(replace(fill, received_at=_RECEIVED) for fill in read.fills.fills)
    records = tuple(replace(one, received_at=_RECEIVED) for one in read.records.records)
    return {
        "positions": dict(read.positions.positions),
        "open orders": read.open_orders.orders,
        "cash": read.cash.cash,
        "records": records,
        "fills": fills,
        "the time the records and fills were asked from": read.since,
        "whether each came whole": [part.whole for part in read.reads.values()],
        "the pages' bytes": [[p.body for p in part.received] for part in read.reads.values()],
    }


# The parts of two reads that may differ while the account stands still: when the pages
# came, and their bytes. A later read that did not come whole could hide a fill, so it
# counts as a move.
_UNMOVED = frozenset({"the time the records and fills were asked from", "the pages' bytes"})


def account_moved(first: AccountRead, later: AccountRead) -> list[str]:
    """What differs between two reads in a way that may be a move.

    A fill or a record only the first holds counts as no move where the later read
    asked from a later time than its own, as a bound moved by the first attempt's
    own fills does. Open orders are compared by the broker's id, so a list in another order is
    the same list, and one that holds an order twice is another. A fill listed twice
    is no move, since each is applied once by its id.
    """
    one, two = _undated(first), _undated(later)
    dated = ("records", "fills")
    named = [p for p in one if p not in _UNMOVED and p not in dated and one[p] != two[p]]
    if "open orders" in named and _by_id(first) == _by_id(later):
        named.remove("open orders")
    for part in dated:
        gone = [f for f in one[part] if f not in two[part]]  # type: ignore[attr-defined]
        new = [f for f in two[part] if f not in one[part]]  # type: ignore[attr-defined]
        if new or any(f.at >= later.since for f in gone):
            named.append(part)
    return named


def _by_id(read: AccountRead) -> list[BrokerOrder]:
    """The open orders sorted by the broker's id, so one listed twice stays twice."""
    return sorted(read.open_orders.orders, key=lambda order: order.broker_order_id)
