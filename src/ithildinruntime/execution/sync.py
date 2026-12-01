"""One read of the broker and what the journal takes from it, which both execution stages run.

Recover reads the broker before any model runs, and the send stage reads it
again right before it plans. Each does the same four things, from here, so the
two never drift apart.

1. `read_broker` asks for the positions, the open orders, the cash, the records
   the broker booked on its own and the fills since a time, in that order, so a
   record or a fill that lands between two reads is a difference and never a match.
2. `journal_read` records the `read` entry that names the stored capture, before
   any value in it is used, and halts on a read that did not come whole.
3. It records an entry for each new record, fill and open order the broker
   lists, as `execution/outside.py` sorts them, and halts on a fill in dispute
   or anything kept as unmatched, ahead of any lookup.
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

from collections.abc import Callable, Sequence
from datetime import datetime
from decimal import Decimal

from ithildinruntime.core import (
    AccountRead,
    Ack,
    BlobRef,
    BrokerState,
    BrokerUnavailable,
    Clock,
    CodecError,
    Halt,
    OrderLookup,
    OrderRecord,
    OrderState,
    Outage,
    Outcome,
    StageDecision,
    lookup_key,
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
from .order_path import OrderPath, copy_differs
from .outside import fill_entry, load_ranges, order_entry, record_entry

__all__ = [
    "AT_THE_BROKER",
    "UNSETTLED",
    "Keep",
    "journal_read",
    "keep_at",
    "keeper",
    "read_broker",
    "recorded",
]

# How many numbers one entry may lose to another writer.
_NUMBERS = 100
_ZERO = Decimal(0)
# An order the broker has, as the journal's own groups of states give it, and every other
# state that has not ended, which only a lookup, a person or recover's settling moves on.
# A state no group names is unsettled, so it halts rather than being looked up.
AT_THE_BROKER = OPEN - NOT_SENT - DOUBTFUL
UNSETTLED = frozenset(OrderState) - ENDED - AT_THE_BROKER


class Keep:
    """What stores one answer of a broker's about one order, as it came, and gives the stored file.

    Called, it stores the answer and names it in every later header. The sync
    stores through `quietly` instead, which leaves naming to `listed`, so each
    stored answer's bytes, and the result and headers that follow, are the
    same whichever attempt or instance asked the broker.
    """

    def __init__(
        self, decision: StageDecision, deployment: str, run: str, stage: str, at: datetime
    ) -> None:
        self._decision = decision
        self._key: Callable[[int], str] = lambda n: lookup_key(deployment, run, at, stage, n)
        self._folder = self._key(1).rpartition("/")[0]
        # What `quietly` stored, in order, which no read of the store is needed to list.
        self.made: list[BlobRef] = []

    def __call__(self, found: OrderLookup) -> BlobRef:
        return _stored(self._decision, self._key, found, named=True)

    def quietly(self, found: OrderLookup) -> BlobRef:
        """Store the answer, listed in the result and named in no header until `listed` names it."""
        ref = _stored(self._decision, self._key, found, named=False)
        if ref not in self.made:
            self.made.append(ref)
        return ref

    def listed(self, refs: Sequence[BlobRef]) -> None:
        """List and name, in `refs`' order, each lookup of this stage at this decision alone."""
        self._decision.lists([ref for ref in refs if self._mine(ref.key)])

    def _mine(self, key: str) -> bool:
        folder, _, name = key.rpartition("/")
        number = name.removeprefix("lookup-").removesuffix(".json")
        return folder == self._folder and number.isdigit() and self._key(int(number)) == key


def keeper(decision: StageDecision, deployment: str, run: str, stage: str, at: datetime) -> Keep:
    """Store each lookup of a decision afresh, at `lookup-<n>.json` under the stage's prefix."""
    return Keep(decision, deployment, run, stage, at)


def keep_at(
    decision: StageDecision, key_of: Callable[[int], str]
) -> Callable[[OrderLookup], BlobRef]:
    """Store each lookup afresh, at the first number `key_of` leaves free, named in every header.

    The kill switch's pass hands it keys under the pull's own folder.
    """
    return lambda found: _stored(decision, key_of, found, named=True)


def _stored(
    decision: StageDecision, key_of: Callable[[int], str], found: OrderLookup, *, named: bool
) -> BlobRef:
    try:
        return decision.fresh(key_of, OrderLookup, found, named=named).ref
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
    """
    view = recorded(account, view, lambda v: _read_entry(v, stage, ref, read, at, clock), report)
    seq = next(n for n, entry in view.reads.items() if entry.ref == ref)
    if short := read.short:
        raise Halt(f"the broker's {', '.join(short)} did not come whole, as {ref.key}")
    ranges = load_ranges()
    for one in read.records.records:
        view = recorded(account, view, lambda v, r=one: record_entry(v, r, seq, ranges), report)
    for fill in read.fills.fills:
        view = recorded(account, view, lambda v, f=fill: fill_entry(v, f, seq), report)
    for listed_order in read.open_orders.orders:
        view = recorded(account, view, lambda v, o=listed_order: order_entry(v, o, seq), report)
    # A fill in dispute, and anything kept as unmatched, halts here, ahead of any lookup.
    _ = view.book
    listed = {order.broker_order_id for order in read.open_orders.orders}
    try:
        for name, order in view.live.items():
            if order.state is OrderState.CANCEL_SENT and order.broker_order_id not in listed:
                # A cancel's lookup is stored before it is judged, by the cancel's own rule.
                path.cancel_lookup(name, keep.quietly, stage, at)
                view = account.view(report)
            elif order.state in AT_THE_BROKER and order.broker_order_id not in listed:
                view = _ended(account, name, order, path, report, keep, stage, at)
        for row in view.pending_rows:
            if row.entry.broker_order_id not in listed:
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
        # A refused entry is never stored, so the fold's halt cannot name the answer itself.
        raise Halt(f"{halt.reason}, as {ref.key}") from None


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
        raise Halt(f"{what}, and its lookup found no such order, as {key}")
    broker = order.broker_order_id
    if ack.broker_order_id != broker or copy_differs(order.intent, copy, broker):
        raise Halt(f"{what}, and its lookup found another order, as {key}")
    raw, cut = ack.raw[:RAW_LIMIT], len(ack.raw) > RAW_LIMIT
    if copy.state is BrokerState.EXPIRED:
        return ExpiredEntry(name, copy.filled, raw, cut, ack.received_at)
    if copy.state is BrokerState.REJECTED and copy.filled == _ZERO:
        reason = "the broker rejected it after it had taken it"
        return RejectedEntry(name, reason, raw, cut, ack.received_at)
    state = copy.state.value if isinstance(copy.state, BrokerState) else "in no state"
    raise Halt(f"{what}, and its lookup says {state} with {copy.filled} filled, as {key}")
