"""Journals a test writes: a store in memory, one record of each kind, and seeded journals.

Every id, price and quantity is made up. A seeded journal walks `LIVES`, the
lives an order may lead, which are written here from #142's prose and share
nothing with the table in `journal/orders.py`.
"""

from __future__ import annotations

import random
from bisect import bisect_left, bisect_right, insort
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from ithildinruntime.core import (
    BlobMissing,
    BlobRef,
    BrokerOrder,
    BrokerRecord,
    BrokerState,
    Fill,
    InstrumentId,
    KeyExists,
    Limit,
    LossReading,
    OrderIntent,
    OrderType,
    RecordKind,
    StaleTag,
    StopState,
    StoredBlob,
    TargetPortfolio,
    TimeInForce,
    Verdict,
    encode,
    off_switch_key,
    order_id,
    release_key,
    sha256_of,
)
from ithildinruntime.journal import (
    AbandonedEntry,
    AckEntry,
    CancelAnswerEntry,
    CancelEntry,
    CancelledEntry,
    CancelRefusedEntry,
    CloseEntry,
    DecisionEntry,
    DisputedFillEntry,
    ExpiredEntry,
    FillEntry,
    InDoubtEntry,
    IntentEntry,
    Journal,
    LostEntry,
    OpeningEntry,
    OutsideFillEntry,
    OutsideRecordEntry,
    ReadEntry,
    Record,
    RejectedEntry,
    SendingEntry,
    StrategyOffEntry,
    UnmatchedFillEntry,
    UnmatchedOrderEntry,
    UnmatchedRecordEntry,
    VerdictEntry,
    View,
    body_of,
)
from ithildinruntime.risk import Gate
from tests.support import gates

ACCOUNT, WRITER = "paper-1", "0" * 32
# The caller a person's entry names, an ARN of the form STS gives, in an account no one holds.
BY = "arn:aws:sts::000000000000:assumed-role/owner/session"
AT = datetime(2026, 10, 1, 19, 40, tzinfo=UTC)
GLD, USO = InstrumentId("GLD"), InstrumentId("USO")
CHAN, OTHER = "chan_bollinger", "other-one.2"
# A day after `AT`, once every order planned at `AT` has had its close.
LATE = AT + timedelta(days=1)
REF = BlobRef("runs/d/2026-10-01/x/y.json", "a" * 64)
LOSS = LossReading(Decimal(1), Decimal(2), False, date(2026, 9, 30))


class Memory:
    """A `BlobStore` in memory that counts its calls, so thousands of entries cost no fsync."""

    def __init__(self, blobs: Mapping[str, bytes] | None = None) -> None:
        self.blobs = dict(blobs or {})
        self._keys = sorted(self.blobs)
        self.gets = self.lists = self.creates = 0

    def create(self, key: str, data: bytes, sha256: str) -> str:
        self.creates += 1
        if key in self.blobs:
            raise KeyExists(key, "the key already holds a blob")
        self.blobs[key] = data
        insort(self._keys, key)
        return tag_of(data)

    def get(self, key: str) -> bytes:
        self.gets += 1
        try:
            return self.blobs[key]
        except KeyError:
            raise BlobMissing(key, "no blob at the key") from None

    def list(self, prefix: str, after: str | None) -> list[str]:
        self.lists += 1
        keys = self._keys
        start = bisect_left(keys, prefix) if after is None else bisect_right(keys, after)
        return [key for key in keys[start:] if key.startswith(prefix)]

    def head(self, key: str) -> StoredBlob:
        try:
            data = self.blobs[key]
        except KeyError:
            raise BlobMissing(key, "no blob at the key") from None
        return StoredBlob(BlobRef(key, sha256_of(data)), tag_of(data), AT)

    def replace_if_match(self, key: str, data: bytes, sha256: str, etag: str) -> str:
        """Rewrite a blob only while it carries `etag`, whose tag comes from its bytes."""
        if key not in self.blobs:
            raise BlobMissing(key, "no blob at the key to rewrite")
        if tag_of(self.blobs[key]) != etag:
            raise StaleTag(key, "the blob carries another tag")
        self.blobs[key] = data
        return tag_of(data)

    def delete_if_match(self, key: str, etag: str) -> None:
        """Delete a blob only while it carries `etag`, as the `ithildin` tool's clears do."""
        if key not in self.blobs:
            raise BlobMissing(key, "no blob at the key to delete")
        if tag_of(self.blobs[key]) != etag:
            raise StaleTag(key, "the blob carries another tag")
        del self.blobs[key]
        self._keys.remove(key)


def tag_of(data: bytes) -> str:
    """The tag a fake store gives a blob, where the same bytes get the same tag, as in S3.

    S3's own is the MD5 of a blob stored in one part. Nothing here reads a tag as one, and
    CodeQL fails an MD5 of anything it takes for an account's id, so this is a SHA-256's start.
    """
    return f'"{sha256_of(data)[:32]}"'


def add(journal: Journal, record: Record, at: datetime = AT) -> int:
    """Plant a record as the next entry, built at `at`, with none of the fold's checks."""
    record = placed(journal, record)
    return journal._append(journal._build(body_of(record, WRITER), at)).seq


def plant_body(journal: Journal, body: dict[str, object], at: datetime) -> int:
    """Plant a body no record gives, such as one of a kind no release reads, as the next entry."""
    return journal._append(journal._build(body, at)).seq


def placed(journal: Journal, record: Record) -> Record:
    """A verdict that names no book, on the entry before its own."""
    if isinstance(record, VerdictEntry) and record.book is None:
        head = journal.head()
        return replace(record, book=head.seq if head else 0)
    return record


def planned(
    place: int, qty: object, instrument: InstrumentId = GLD, strategy: str = CHAN, at: datetime = AT
) -> OrderIntent:
    return OrderIntent(
        order_id(strategy, at, place),
        strategy,
        instrument,
        Decimal(str(qty)),
        OrderType.MARKET,
        TimeInForce.DAY,
    )


def opening(cash: object = 100_000, account: str = ACCOUNT) -> OpeningEntry:
    return OpeningEntry(account, Decimal(str(cash)))


def read(at: datetime = AT) -> ReadEntry:
    return ReadEntry("execution/send", at, REF, at)


def decision(
    *orders: OrderIntent,
    at: datetime = AT,
    read: int = 2,
    synced: int | None = None,
    off: tuple[str, ...] = ("idle",),
) -> DecisionEntry:
    return DecisionEntry(
        deployment="paper",
        run=at.date().isoformat(),
        decision_at=at,
        targets=(TargetPortfolio(at, CHAN, {GLD: Decimal(1)}),),
        orders=orders,
        off=off,
        inputs={"snapshot": REF, f"forecast/{CHAN}": REF},
        read=read,
        synced=read if synced is None else synced,
    )


def close(
    *orders: OrderIntent,
    fill: int,
    at: datetime = AT,
    strategy: str = CHAN,
    read: int | None = None,
    synced: int | None = None,
    deployment: str = "paper",
    run: str | None = None,
    refs: Mapping[str, BlobRef] | None = None,
) -> CloseEntry:
    """What the decision at `at` closes of `strategy` for the `outside_fill` at entry `fill`.

    It names the read of the broker at `read`, or the entry after the fill.
    """
    read = fill + 1 if read is None else read
    return CloseEntry(
        deployment=deployment,
        run=run or at.date().isoformat(),
        decision_at=at,
        strategy=strategy,
        fill=fill,
        orders=orders,
        inputs=refs or dict.fromkeys(("snapshot", "constraints", "valuation"), REF),
        read=read,
        synced=read if synced is None else synced,
    )


def verdict(name: str, approved: bool = True, book: int | None = None) -> VerdictEntry:
    limit = None if approved else Limit.IN_DOUBT
    answer = Verdict(approved, limit, None, None, None, True, Decimal(1), Decimal("0.2"), LOSS, ())
    return VerdictEntry(
        client_order_id=name,
        verdict=answer,
        now=AT,
        stop=StopState.ABSENT,
        close_entry=None,
        book=book,  # type: ignore[arg-type]
        caps=b"{}",
        caps_sha256="b" * 64,
        snapshot=REF,
        constraints=REF,
        valuation=REF,
    )


def abandoned(name: str) -> AbandonedEntry:
    return AbandonedEntry(name, "a check failed")


def ack(name: str, broker: str = "b1", raw: bytes = b'{"id":"b"}', cut: bool = False) -> AckEntry:
    return AckEntry(name, broker, raw, cut, AT)


def rejected(name: str, raw: bytes = b"\xff", cut: bool = False) -> RejectedEntry:
    return RejectedEntry(name, "no", raw, cut, AT)


def in_doubt(name: str, raw: bytes | None = None, cut: bool = False) -> InDoubtEntry:
    return InDoubtEntry(name, "no answer", raw, cut, AT)


def lost(name: str, read: int = 2) -> LostEntry:
    return LostEntry(name, read, "a whole list omits it")


def expired(name: str, filled: object, raw: bytes = b"{}", cut: bool = False) -> ExpiredEntry:
    return ExpiredEntry(name, Decimal(str(filled)), raw, cut, AT)


def cancel(name: str, broker: str = "b1", attempt: int = 1, cause: int = 3) -> CancelEntry:
    return CancelEntry(name, broker, attempt, cause)


def cancelled(name: str, answers: int, filled: object = 0, raw: bytes = b"{}") -> CancelledEntry:
    return CancelledEntry(name, answers, Decimal(str(filled)), raw, False, AT)


def cancel_refused(name: str, answers: int, raw: bytes = b"{}") -> CancelRefusedEntry:
    return CancelRefusedEntry(name, answers, "the broker refused the cancel", raw, False, AT)


def cancel_answer(name: str, answers: int, raw: bytes | None = None) -> CancelAnswerEntry:
    return CancelAnswerEntry(name, answers, "no answer", raw, False, AT)


def fill(
    fill_id: str,
    broker_order_id: str = "b1",
    qty: object = 2,
    price: object = "10.25",
    instrument: InstrumentId = GLD,
    **changes: object,
) -> Fill:
    fields: dict[str, object] = {
        "fill_id": fill_id,
        "correction_id": None,
        "broker_order_id": broker_order_id,
        "client_order_id": None,
        "instrument": instrument,
        "qty": Decimal(str(qty)),
        "price": Decimal(str(price)),
        "at_text": "2026-10-01T15:40:00-04:00",
        "at": AT,
        "received_at": AT,
        "excess_places": (),
        "basis": None,
    }
    return Fill(**fields | changes)  # type: ignore[arg-type]


def filled(made: Fill, read: int = 2) -> FillEntry:
    return FillEntry(made, read)


def disputed(made: Fill, read: int = 2) -> DisputedFillEntry:
    return DisputedFillEntry(made, read)


def broker_record(
    record_id: str = "r::1",
    amount: object = "-1.25",
    kind: RecordKind = RecordKind.FEE,
    instrument: InstrumentId | None = None,
    **changes: object,
) -> BrokerRecord:
    """A broker's record, every value made up."""
    fields: dict[str, object] = {
        "record_id": record_id,
        "kind": kind,
        "amount": Decimal(str(amount)),
        "instrument": instrument,
        "at": AT,
        "received_at": AT,
        "excess_places": (),
    }
    return BrokerRecord(**fields | changes)  # type: ignore[arg-type]


def foreign(broker_order_id: str = "x1", qty: object = 7, **changes: object) -> BrokerOrder:
    """An order the broker lists that the platform never sent, every value made up."""
    fields: dict[str, object] = {
        "broker_order_id": broker_order_id,
        "client_order_id": None,
        "instrument": GLD,
        "qty": Decimal(str(qty)),
        "filled": Decimal(0),
        "type": OrderType.MARKET_ON_CLOSE,
        "time_in_force": TimeInForce.CLS,
        "state": BrokerState.WORKING,
        "submitted_at": AT,
    }
    return BrokerOrder(**fields | changes)  # type: ignore[arg-type]


def outside(made: BrokerRecord, read: int = 2) -> OutsideRecordEntry:
    return OutsideRecordEntry(made, read)


def unmatched_record(made: BrokerRecord, read: int = 2) -> UnmatchedRecordEntry:
    return UnmatchedRecordEntry(made, read, f"the record {made.record_id} is off the list")


def unmatched_fill(made: Fill, read: int = 2) -> UnmatchedFillEntry:
    return UnmatchedFillEntry(made, read, f"the fill {made.fill_id} is no order's")


def unmatched_order(made: BrokerOrder, read: int = 2) -> UnmatchedOrderEntry:
    return UnmatchedOrderEntry(made, read, f"the order {made.broker_order_id} is no ack's")


def confirmation(
    entries: tuple[int, ...],
    strategy: str = CHAN,
    source: str = "broker",
    account: str = ACCOUNT,
    changes: Mapping[str, object] | None = None,
) -> bytes:
    """The owner's blob that confirms an `outside_fill`, with any member changed or added."""
    body = {"account": account, "entries": list(entries), "strategy": strategy, "source": source}
    return encode(body | dict(changes or {}))


def outside_fill(
    *entries: int,
    off: int,
    strategy: str = CHAN,
    source: str = "broker",
    record: str | None = None,
    account: str = ACCOUNT,
) -> OutsideFillEntry:
    """A person's entry of the fills at `entries`, naming the blob `confirmation` makes."""
    sha = record or sha256_of(confirmation(entries, strategy, source, account))
    said = "read at the broker as its own trade"
    return OutsideFillEntry(entries, strategy, source, off, sha, said, BY)


def bring_in(
    journal: Journal,
    *fills: Fill,
    strategy: str = CHAN,
    source: str = "broker",
    stored: bool = True,
    account: str = ACCOUNT,
    at: datetime = AT,
    read: int = 2,
    switch: bool = False,
) -> int:
    """Keep each fill unmatched, switch the strategy off and bring the fills in, as a person does.

    The owner's blob is stored only where `stored`. `switch` stores the `off.json` the
    switch-off names too, which a close goes out under. It returns the `outside_fill`'s number.
    """
    kept = tuple(add(journal, unmatched_fill(made, read), at) for made in fills)
    version = f'"off-{kept[0]}"', at
    if switch:
        version = switch_off(journal._store, strategy, account, f"trade {kept[0]}")
    off = add(journal, StrategyOffEntry(strategy, *version, "a trade", BY), at)
    if stored:
        confirm(journal, kept, strategy, source, account)
    made = outside_fill(*kept, off=off, strategy=strategy, source=source, account=account)
    return add(journal, made, at)


def switch_off(
    store: Memory, strategy: str = CHAN, account: str = ACCOUNT, why: str = "a drill"
) -> tuple[str, datetime]:
    """Write a strategy's `off.json`, over one that stands, and give its tag and stored time."""
    key, body = off_switch_key(account, strategy), encode({"off": True, "why": why})
    try:
        store.create(key, body, sha256_of(body))
    except KeyExists:
        store.replace_if_match(key, body, sha256_of(body), store.head(key).etag)
    stands = store.head(key)
    return stands.etag, stands.stored_at


def confirm(
    journal: Journal,
    entries: tuple[int, ...],
    strategy: str = CHAN,
    source: str = "broker",
    account: str = ACCOUNT,
) -> str:
    """Store the owner's blob that confirms `entries`, and return its key."""
    body = confirmation(entries, strategy, source, account)
    key = release_key(account, sha256_of(body))
    journal._store.create(key, body, sha256_of(body))
    return key


def started(*orders: OrderIntent, cash: object = 100_000, writer: str | None = WRITER) -> Journal:
    """A journal in memory that holds an opening, a read and one decision."""
    journal = Journal(Memory(), ACCOUNT, writer)
    add(journal, opening(cash))
    add(journal, read())
    add(journal, decision(*orders))
    return journal


def route(
    state: str, order: OrderIntent, decided: int = 3, broker: str = "b1", closing: bool = False
) -> list[Record]:
    """The entries, after its decision, that bring one order to a state.

    Two states have two routes. A late one passed through a broker's answer.
    With `closing` the entry `decided` is a `close`, which each verdict then names.
    """
    name, half = order.client_order_id, order.qty / 2
    intent: list[Record] = [IntentEntry(decided, order)]
    approved = [*intent, verdict(name)]
    sending = [*approved, SendingEntry(name)]
    acked = [*sending, ack(name, broker)]
    first, rest = (
        filled(fill(f"{broker}-f{n}", broker, half, instrument=order.instrument)) for n in (1, 2)
    )
    records = {
        "none": [],
        "Intended": intent,
        "Refused": [*intent, verdict(name, approved=False)],
        "Approved": approved,
        "Abandoned": [*intent, abandoned(name)],
        "Abandoned late": [*sending, abandoned(name)],
        "Sending": sending,
        "InDoubt": [*sending, in_doubt(name)],
        # The list is asked for a day later, and is entry `decided` + 5.
        "Lost": [*sending, in_doubt(name), read(LATE), lost(name, decided + 5)],
        "Acknowledged": acked,
        "PartlyFilled": [*acked, first],
        "Filled": [*acked, first, rest],
        "Rejected": [*sending, rejected(name)],
        "Rejected late": [*acked, rejected(name)],
        "Expired": [*acked, first, expired(name, half)],
        "Expired unfilled": [*acked, expired(name, 0)],
        # The cancel is entry `decided` + 5, after the intent, verdict, sending and ack.
        "CancelSent": [*acked, cancel(name, broker, cause=decided)],
        "CancelSent part": [*acked, first, cancel(name, broker, cause=decided)],
        "Cancelled": [
            *acked,
            cancel(name, broker, cause=decided),
            cancelled(name, decided + 5),
        ],
    }[state]
    return [
        replace(one, close_entry=decided) if closing and isinstance(one, VerdictEntry) else one
        for one in records
    ]


def shown(view: View) -> dict[str, object]:
    """Everything a view shows, as plain values two views can be compared by."""
    return {
        "account": view.account,
        "through": view.through,
        "opened_at": view.opened_at,
        "sent_at": view.sent_at,
        "sent_or_cancel_at": view.sent_or_cancel_at,
        "orders": dict(view.orders),
        "live": list(view.live.items()),
        "decisions": dict(view.decisions),
        "decided": dict(view.decided),
        "reads": dict(view.reads),
        "fills": list(view.fills.items()),
        "disputes": view.disputes,
        "records": list(view.records.items()),
        "unmatched": view.unmatched,
        "book": view.book,
    }


# The lives an order may lead. One that stops short of an end is one a journal
# holds while the order is still going, or after a crash.
LIVES: tuple[tuple[str, ...], ...] = (
    ("intent",),
    ("intent", "abandoned"),
    ("intent", "refused"),
    ("intent", "approved"),
    ("intent", "approved", "abandoned"),
    ("intent", "approved", "sending"),
    ("intent", "approved", "sending", "abandoned"),
    ("intent", "approved", "sending", "rejected"),
    ("intent", "approved", "sending", "in_doubt"),
    ("intent", "approved", "sending", "in_doubt", "ack", "whole"),
    ("intent", "approved", "sending", "in_doubt", "in_doubt", "ack", "whole"),
    ("intent", "approved", "sending", "in_doubt", "lost"),
    ("intent", "approved", "sending", "ack"),
    ("intent", "approved", "sending", "ack", "rejected"),
    ("intent", "approved", "sending", "ack", "expired"),
    ("intent", "approved", "sending", "ack", "part"),
    ("intent", "approved", "sending", "ack", "part", "expired"),
    ("intent", "approved", "sending", "ack", "part", "part", "expired"),
    ("intent", "approved", "sending", "ack", "part", "repeat", "whole", "repeat"),
    ("intent", "approved", "sending", "ack", "part", "part", "whole"),
    ("intent", "approved", "sending", "ack", "cancel"),
    ("intent", "approved", "sending", "ack", "cancel", "cancelled"),
    ("intent", "approved", "sending", "ack", "part", "cancel", "cancelled"),
    ("intent", "approved", "sending", "ack", "cancel", "cancel_refused"),
    ("intent", "approved", "sending", "ack", "part", "cancel", "cancel_refused", "expired"),
    ("intent", "approved", "sending", "ack", "cancel", "cancel_answer", "cancelled"),
    ("intent", "approved", "sending", "ack", "cancel", "part", "whole"),
    ("intent", "approved", "sending", "ack", "cancel", "expired"),
    ("intent", "approved", "sending", "ack", "cancel", "cancel_refused", "cancel", "cancelled"),
    *(("intent", "approved", "sending", "ack", "whole"),) * 12,
)
NAMES = tuple(InstrumentId(name) for name in ("GLD", "USO", "SPY", "QQQ", "EWA", "EWC", "IGE"))
MARKS = {name: Decimal(10 + 7 * n) for n, name in enumerate(NAMES)}
STRATEGIES = (CHAN, OTHER)
# What every check of a seeded journal is handed, loose enough to approve.
LIMITS = {name: dict.fromkeys(NAMES, gates.LOOSE) for name in ("max_order_qty", "max_position")}
CAPS = gates.caps(**LIMITS)
VALUATION = gates.valuation(50_000, replayed_through=1)
# A quote of each instrument at the decision, whose midpoint is its mark, good for longer than
# the walk, since the gate halts on a market order for the day whose instrument has none.
SNAPSHOT = gates.quoted(
    {name: (mark - gates.CENT, mark + gates.CENT) for name, mark in MARKS.items()}, max_age=3600
)
SNAPSHOT_BYTES = encode(SNAPSHOT)
_ENDS = {"abandoned", "refused", "rejected", "whole", "repeat", "expired", "cancelled", "lost"}
_STEP = Decimal("1E-9")


@dataclass(frozen=True)
class Checked:
    """One verdict entry, the blobs its check was handed, by SHA-256, and the m it was held to."""

    entry: VerdictEntry
    intent: OrderIntent
    blobs: Mapping[str, bytes]
    stress_move: Decimal


class Seeded:
    """One seeded journal, written a record at a time as a writer does.

    Each verdict is the gate's own answer on the view before it. Quantities
    come from the held position, because blind draws almost never close one.
    """

    def __init__(self, seed: int, entries: int = 60) -> None:
        self.seed = seed
        self.rng = random.Random(seed)
        self.store = Memory()
        self.journal = Journal(self.store, ACCOUNT, WRITER)
        self.checks: list[Checked] = []
        self._left = entries
        self._view = self.journal.view()
        self._number = 0

    def walk(self) -> Iterator[tuple[Record, View]]:
        """Each record as it is stored, with the view `record` gave after it."""
        yield self._put(opening(Decimal(self.rng.randint(0, 10**9)).scaleb(-4)))
        while self._left > 0:
            self._number += 1
            at = gates.DECISION + timedelta(seconds=self._number)
            yield self._put(read(at))
            reading = self._view.through.seq
            if self._left <= 0:
                return
            orders = [self._order(place, at) for place in range(1, self.rng.randint(2, 4))]
            yield self._put(decision(*orders, at=at, read=reading))
            decided = self._view.through.seq
            lives = [self._live(order, decided, reading) for order in orders]
            while lives and self._left > 0:
                life = self.rng.choice(lives)
                record = next(life, None)
                if record is None:
                    lives.remove(life)
                else:
                    yield self._put(record)

    def _put(self, record: Record) -> tuple[Record, View]:
        self._left -= 1
        _, self._view = self.journal.record(self._view, record, AT + timedelta(days=self._number))
        return record, self._view

    def _order(self, place: int, at: datetime) -> OrderIntent:
        strategy, instrument = self.rng.choice(STRATEGIES), self.rng.choice(NAMES)
        held = self._view.book.positions_by_strategy.get(strategy, {})
        if held and self.rng.random() < 0.7:
            instrument = self.rng.choice(sorted(held))
            qty = held[instrument] * self.rng.choice((-1, -1, Decimal("-0.5"), -2, 1))
        else:
            qty = Decimal(self.rng.randint(1, 5 * 10**10)).scaleb(-9) * self.rng.choice((1, -1))
        return planned(place, qty.quantize(_STEP) or Decimal(1), instrument, strategy, at)

    def _live(self, order: OrderIntent, decided: int, reading: int) -> Iterator[Record]:
        name, broker = order.client_order_id, f"b-{order.client_order_id[-19:]}"
        # The gate's second implementation lists every case of which open orders fill,
        # so few orders are left open for good.
        lives = [life for life in LIVES if len(self._view.live) < 3 or life[-1] in _ENDS]
        life, left, made, attempts = self.rng.choice(lives), order.qty, None, 0
        for step in life:
            match step:
                case "intent":
                    yield IntentEntry(decided, order)
                case "approved" | "refused":
                    checked = self._check(order, refuse=step == "refused")
                    yield checked.entry
                    if not checked.entry.verdict.approved:
                        return
                case "abandoned":
                    yield abandoned(name)
                case "sending":
                    yield SendingEntry(name)
                case "ack":
                    yield ack(name, broker)
                case "rejected":
                    yield rejected(name)
                case "in_doubt":
                    yield in_doubt(name, self.rng.choice((None, b"?")))
                case "lost":
                    # A list asked for days after the order's session, whose `read` is an entry
                    # of its own. Another order's life may add entries between the two.
                    asked = gates.DECISION + timedelta(days=7)
                    yield read(asked)
                    yield lost(name, max(n for n, r in self._view.reads.items() if r.at == asked))
                case "part" | "whole":
                    qty = left
                    if step == "part":
                        share = Decimal(self.rng.randint(1, 9)) / 10
                        qty = (left * share).quantize(_STEP)
                        if qty in (0, left):
                            return
                    price = Decimal(self.rng.randint(1000, 900_000)).scaleb(-4)
                    left -= qty
                    made = fill(f"f-{broker}-{left}".replace(".", "_"), broker, qty, price)
                    made = replace(made, instrument=order.instrument)
                    yield filled(made, reading)
                case "repeat":
                    assert made is not None
                    yield filled(replace(made, received_at=AT + timedelta(days=9)), reading)
                case "expired":
                    yield expired(name, order.qty - left)
                case "cancel":
                    attempts += 1
                    yield cancel(name, broker, attempts, decided)
                case "cancelled":
                    yield cancelled(name, self._cancel_of(name), order.qty - left)
                case "cancel_refused":
                    yield cancel_refused(name, self._cancel_of(name))
                case "cancel_answer":
                    yield cancel_answer(name, self._cancel_of(name), self.rng.choice((None, b"?")))

    def _cancel_of(self, name: str) -> int:
        """The number of the order's newest `cancel` entry, which an answer names."""
        return [e.seq for e in self._view.orders[name].entries if e.kind == "cancel"][-1]

    def _check(self, order: OrderIntent, *, refuse: bool) -> Checked:
        """The gate's answer on the newest view, which a small order limit refuses where asked.

        Some checks hold a larger stress record than the caps name, which shows in the
        verdict's m and its worst loss, since every other limit but the small one is loose.
        """
        none = dict.fromkeys(NAMES, Decimal(0))
        small = {"max_order_qty": none, "max_position": none} if refuse else {}
        constraints = gates.constraints(strategy=order.strategy, **LIMITS | small)
        inputs = gates.inputs(caps=CAPS, valuation=VALUATION)
        blobs: dict[str, bytes] = {}

        def stored(data: bytes) -> BlobRef:
            blobs[sha256_of(data)] = data
            return BlobRef("runs/d/x.json", sha256_of(data))

        view = self._view
        named = gates.fitting(constraints, inputs.caps)
        # A draw of its own, so the rest of each journal is what it was without it.
        raised = random.Random(f"{self.seed} {order.client_order_id}").random() < 0.5
        more = replace(named[0], vintage="c" * 64, stress_move=Decimal("0.25"))
        gate = Gate((*named, more) if raised else named)
        answer = gate.check(order, view.book, SNAPSHOT, constraints, inputs, gates.DECISION)
        assert refuse <= (not answer.approved)
        entry = VerdictEntry(
            client_order_id=order.client_order_id,
            verdict=answer,
            now=gates.DECISION,
            stop=StopState.ABSENT,
            close_entry=None,
            book=view.through.seq,
            caps=encode(CAPS),
            caps_sha256=sha256_of(b"the blob the owner wrote"),
            snapshot=stored(SNAPSHOT_BYTES),
            constraints=stored(encode(constraints)),
            valuation=stored(encode(VALUATION)),
        )
        made = Checked(entry, order, blobs, more.stress_move if raised else CAPS.stress_move)
        self.checks.append(made)
        return made
