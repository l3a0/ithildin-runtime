"""The fold from a journal's entries to the book, the orders and the fills.

A `View` is one reading of the journal, through one entry, and never changes.
`after` works out the view one entry on, and raises `Halt` where a check on
that entry fails, having changed nothing. docs/architecture/05-building-blocks.md's
`#### The book comes from the journal` says what each part is.

A view copies what does not grow: the positions, the cash and every order not
in an end state. Orders that ended, decisions, broker reads, fills and the
broker's ids are kept once, in maps every view of one `Journal` reads, and a
view shows none whose entry is past its own.
"""

from __future__ import annotations

import threading
from bisect import bisect_right
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from functools import cached_property
from itertools import islice
from types import MappingProxyType
from typing import NamedTuple

from ithildinruntime.core import (
    SUITE,
    SWITCH_STAGE,
    BlobRef,
    Book,
    BrokerOrder,
    BrokerRecord,
    CodecError,
    Confirmation,
    Fill,
    Halt,
    InstrumentId,
    JournalAck,
    JournalEntry,
    OrderEntry,
    OrderIntent,
    OrderRecord,
    OrderState,
    StoreUnavailable,
    broker_id_shown,
    exact_product,
    exact_total,
    from_received,
    load_sessions,
    pull_name,
    read_order_id,
    shows_instrument,
)

from .entries import (
    PERSON_KINDS,
    SOURCE_BROKER,
    UNKNOWN_ANSWER,
    AbandonedEntry,
    AckEntry,
    BreakerReleaseEntry,
    CancelAnswerEntry,
    CancelEntry,
    CancelledEntry,
    CancelRefusedEntry,
    ClearEntry,
    CloseEntry,
    DecisionEntry,
    DisputedFillEntry,
    ExpiredEntry,
    FillEntry,
    HoldEntry,
    InDoubtEntry,
    IntentEntry,
    LostEntry,
    OpeningEntry,
    OutsideFillEntry,
    OutsideRecordEntry,
    PauseEntry,
    ReadEntry,
    Record,
    RejectedEntry,
    RowCancelAnswerEntry,
    RowCancelEntry,
    SampleEndedEntry,
    SampleOpenedEntry,
    SendingEntry,
    StopClearedEntry,
    StopFiredEntry,
    StopStoredEntry,
    StrategyOffEntry,
    StrategyOnEntry,
    SuiteEndEntry,
    SuiteEntry,
    SwitchClearEntry,
    SwitchClearNamedEntry,
    SwitchDoneEntry,
    SwitchPullEntry,
    SwitchPullNamedEntry,
    TakeoverEntry,
    UnmatchedFillEntry,
    UnmatchedOrderEntry,
    UnmatchedRecordEntry,
    VerdictEntry,
    kind_of,
    named,
    past_bounds,
    record_of,
)
from .orders import DOUBTFUL, ENDED, MOVES, OPEN, Move, lost_from, moved
from .stop import Latched, is_latch_entry, latched, refusal

__all__ = [
    "Dispute",
    "OutsideFill",
    "Repeat",
    "Unmatched",
    "View",
    "after",
    "empty",
    "stamped",
    "taken_in",
]

_ZERO = Decimal(0)
# The states a takeover finds an order late in: a `sending` with no answer.
_LATE = frozenset({OrderState.SENDING, OrderState.IN_DOUBT})
# What a fill read twice must repeat. Every other field is one a second
# endpoint may leave out or write another way.
_CONTENT = ("fill_id", "broker_order_id", "instrument", "qty", "price", "at")
# What a broker's record read twice must repeat.
_RECORD = ("record_id", "kind", "amount", "instrument", "at")
# What an order the platform did not send, listed twice, must repeat. Its fills and state may
# move between two reads.
_ORDER = (
    "broker_order_id",
    "client_order_id",
    "instrument",
    "qty",
    "type",
    "time_in_force",
    "submitted_at",
)


class Repeat(StrEnum):
    """What a fill the broker reports is to a view, going by its content."""

    NEW = "new"
    HELD = "held"
    DIFFERS = "differs"


class Dispute(NamedTuple):
    """A repeat of a fill whose content differs, under its entry's number."""

    seq: int
    fill: Fill


class Unmatched(NamedTuple):
    """What the journal keeps and gives to no book, under its entry's number.

    `kind` is `record`, `fill` or `order`, `name` the broker's id for it, and
    `reason` why no rule let it reach a book.
    """

    seq: int
    kind: str
    name: str
    held: BrokerRecord | Fill | BrokerOrder
    reason: str


class OutsideFill(NamedTuple):
    """An `outside_fill` entry, under its own number, with the fills it brought into the book.

    `fills` are the broker's fills its entries keep, in the entries' order.
    """

    seq: int
    entry: OutsideFillEntry
    fills: tuple[Fill, ...]

    @property
    def confirmation(self) -> Confirmation:
        """What the owner's blob must hold for the entry to count, as `core.unconfirmed` reads."""
        entry = self.entry
        return Confirmation(entry.record, entry.entries, entry.strategy, entry.source)


class RowCancel(NamedTuple):
    """A `row_cancel` entry, with when it was journaled and the decision its read was made for.

    `at` is the entry's `built_at`, which the unsettled cancel's deadline counts
    from, and `decision_at` the decision of the `read` that listed the row,
    whose session's cancel cutoff bounds that deadline.
    """

    seq: int
    entry: RowCancelEntry
    at: datetime
    decision_at: datetime


class _Kept[K, V]:
    """Values that are only ever added, each under the number of the entry that gave it."""

    def __init__(self) -> None:
        self.found: dict[K, tuple[int, V]] = {}
        self.keys: list[K] = []
        self.seqs: list[int] = []

    def add(self, seq: int, key: K, value: V) -> None:
        # An entry folded twice, such as by an append and by a read forward on
        # another thread, gives the same value.
        if key not in self.found:
            self.found[key] = (seq, value)
            self.keys.append(key)
            self.seqs.append(seq)


class _Upto[K, V](Mapping[K, V]):
    """What `_Kept` holds from the entries up to one, in their order."""

    def __init__(self, kept: _Kept[K, V], through: int) -> None:
        self._kept = kept
        self._through = through

    def __getitem__(self, key: K) -> V:
        seq, value = self._kept.found[key]
        if seq > self._through:
            raise KeyError(key)
        return value

    def __iter__(self) -> Iterator[K]:
        return islice(self._kept.keys, len(self))

    def __len__(self) -> int:
        return bisect_right(self._kept.seqs, self._through)


class _Orders(Mapping[str, OrderRecord]):
    """Every order by client order id: the ended ones as they ended, then the rest as planned."""

    def __init__(self, live: Mapping[str, OrderRecord], ended: Mapping[str, OrderRecord]) -> None:
        self._live = live
        self._ended = ended

    def __getitem__(self, key: str) -> OrderRecord:
        found = self._live.get(key)
        return self._ended[key] if found is None else found

    def __iter__(self) -> Iterator[str]:
        yield from self._ended
        yield from self._live

    def __len__(self) -> int:
        return len(self._ended) + len(self._live)


class _Shared:
    """What grows with the journal, kept once for every view of one fold."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.ended: _Kept[str, OrderRecord] = _Kept()
        self.decisions: _Kept[int, DecisionEntry] = _Kept()
        self.decided: _Kept[datetime, int] = _Kept()
        # Each `close` entry by its number, and that number by its decision's time and the strategy
        # it closes.
        self.closes: _Kept[int, CloseEntry] = _Kept()
        self.closed: _Kept[tuple[datetime, str], int] = _Kept()
        self.reads: _Kept[int, ReadEntry] = _Kept()
        self.fills: _Kept[str, Fill] = _Kept()
        # Each `outside_fill` entry, by its number. Its fills are in `fills` too, so one id can
        # enter a book once, whichever kind brings it.
        self.outside_fills: _Kept[int, OutsideFill] = _Kept()
        self.records: _Kept[str, BrokerRecord] = _Kept()
        self.brokers: _Kept[str, str] = _Kept()
        # Each entry the loss stop's state is worked out from, by its number.
        self.stops: _Kept[int, Record] = _Kept()
        self.pauses: _Kept[int, PauseEntry] = _Kept()
        # Each `cancel` entry's cause, by the cancel's number, which the kill switch's limit reads.
        self.causes: _Kept[int, int] = _Kept()
        # The number of the first `cancel_answer` of each `cancel`, by the cancel's number, which
        # the fold reads before it takes the kill switch's repeat of that cancel.
        self.answered: _Kept[int, int] = _Kept()
        # Each `row_cancel` entry, by its number, and the number of the first answer that settled
        # it, and of the first that said the broker refused it, by the cancel's number.
        self.rows: _Kept[int, RowCancel] = _Kept()
        self.rows_settled: _Kept[int, int] = _Kept()
        self.rows_refused: _Kept[int, int] = _Kept()
        # Each kill switch's pull, its tag and stored time, whose cancels a `switch_done` entry
        # says are done, by its number.
        self.switched: _Kept[tuple[str, datetime], int] = _Kept()
        # Each order a takeover found late, by its client order id, with the takeover's number.
        self.late: _Kept[str, int] = _Kept()
        # The broker's order list each takeover stored, by the takeover's number.
        self.takeovers: _Kept[int, BlobRef] = _Kept()
        # What each broker's answer to a submit says of its order, where the order stayed in
        # doubt and the answer may show the broker had it, by the `in_doubt` entry's number.
        self.submits: _Kept[int, str] = _Kept()
        # Each `clear`'s firing and release blob SHA-256, with its own number, by that number.
        self.clears: _Kept[tuple[str, str | None, int], int] = _Kept()
        # The number of the first `hold` entry of each firing.
        self.holds: _Kept[str, int] = _Kept()
        # Each entry a person wrote through the `ithildin` tool, by its number. None moves a
        # book, and the tool reads each command's retry key here.
        self.persons: _Kept[int, Record] = _Kept()
        # Each contract-suite run by its `suite` entry's number, the number by the run's start,
        # and the number of each run's first `suite_end` by the run's number.
        self.suites: _Kept[int, SuiteEntry] = _Kept()
        self.suite_started: _Kept[datetime, int] = _Kept()
        self.suite_ends: _Kept[int, int] = _Kept()
        # Each `breaker_release` entry, by its number, a second entry of one key included, which
        # the breakers' count of a session's releases reads.
        self.breakers: _Kept[int, BreakerReleaseEntry] = _Kept()
        # The writer of each `breaker_release` entry, by its number, so a breaker whose record
        # failed tells its own entry from another instance's of the same count.
        self.breaker_writers: _Kept[int, str] = _Kept()
        # Each `sample_opened` and `sample_ended` entry by its number, a second end of one sample
        # included, and the number of each sample's first end by its opening's number.
        self.samples: _Kept[int, SampleOpenedEntry] = _Kept()
        self.sample_ends: _Kept[int, SampleEndedEntry] = _Kept()
        self.samples_ended: _Kept[int, int] = _Kept()


@dataclass(frozen=True, eq=False)
class View:
    """One consistent reading of a journal, through one entry's number and hash.

    - `orders` holds each order by its client order id, and `live` those that
      have not ended, in the order their intents were journaled.
    - `decisions` holds each `decision` entry by its number, and `decided` the
      number by the decision time. `reads` holds each `read` entry by its number.
    - `closes` holds each `close` entry by its number. One decision time can
      have a close for each of several strategies, and a decision or none.
    - `fills` holds each fill as first applied, by its id, and `disputes` each
      repeat whose content differs. `records` holds each broker's record that
      moved the cash, by its id. `outside_fills` holds each `outside_fill`
      entry by its number, whose fills `fills` holds as well.
    - `unmatched` holds each record, fill and order the journal kept and gave
      to no book when it came. One holds the account until the release test
      releases its entry number, or an `outside_fill` brings it in, which
      `brought_in` says. A fill brought in stays here, because the pull of the
      kill switch it owes is read from here.
    - `releases` holds, by an entry's number, the release test's answer for
      each unmatched entry and each fill in dispute a `clear` names, and for
      each `outside_fill` whether the owner's blob confirms it: `None` where it
      is released or confirmed, and otherwise why it still holds. The fold
      leaves it empty, because each answer is read from the store, and
      `Journal.view` fills it with `releasing`. A view `Journal.record` returns
      carries the answers of the view it was built on, read before the entry it
      adds.
    - `unread` is the store's refusal of the last read behind those answers
      that it did not answer, or `None` where it answered each one or no
      entry holds. The view stands all the same, since a cancel needs no
      answer, and a reader of the book can ask again.
    - `opened_at` is the `opening` entry's `built_at`, and `sent_at` the newest
      `sending` entry's, or `None` where there is none. Recover reads `sent_at` to
      halt where an order went out after the prior session's close and no
      earlier decision of the session stored V, so a cancel never moves it.
    - `sent_or_cancel_at` is the newest `sending` or `cancel` entry's `built_at`,
      or `None` where there is neither, which the lease's first-use test reads,
      since either may have reached the broker.
    - `late` holds each order a `takeover` entry named as late that has not
      ended or been answered, by its client order id, with that entry's number.
    - `suites` holds each contract-suite run's `suite` entry by its number, and
      `suite_ends` the number of each run's first `suite_end` by the run's.
    - `breaker_releases` holds each `breaker_release` entry by its number, a
      second entry of one key included.
    - `samples` holds each `sample_opened` entry by its number, and `sample_ends`
      each `sample_ended`. `open_sample` is the number of the opening no end has
      followed, or `None`.

    A suite run's orders, fills and cash stay out of `book`, which recover
    stores and every strategy's stage reads, and `account_book` adds them.
    """

    account: str
    through: JournalAck
    opened_at: datetime | None
    sent_at: datetime | None
    sent_or_cancel_at: datetime | None
    live: Mapping[str, OrderRecord]
    disputes: tuple[Dispute, ...]
    unmatched: tuple[Unmatched, ...]
    releases: Mapping[int, str | None]
    unread: StoreUnavailable | None = field(repr=False, compare=False)
    # The `Journal` that gave this view, so no other one builds an entry on it.
    _owner: object = field(repr=False)
    _cash: Decimal = field(repr=False)
    _positions: Mapping[str, Mapping[InstrumentId, Decimal]] = field(repr=False)
    # What the fills of contract-suite orders hold and moved, kept out of every strategy's book.
    _suite: Mapping[InstrumentId, Decimal] = field(repr=False)
    _suite_cash: Decimal = field(repr=False)
    # Who wrote the `sending` entry of each order that is still `Sending`.
    _senders: Mapping[str, object] = field(repr=False)
    _shared: _Shared = field(repr=False)

    @property
    def orders(self) -> Mapping[str, OrderRecord]:
        return _Orders(self.live, _Upto(self._shared.ended, self.through.seq))

    @property
    def decisions(self) -> Mapping[int, DecisionEntry]:
        return _Upto(self._shared.decisions, self.through.seq)

    @property
    def decided(self) -> Mapping[datetime, int]:
        return _Upto(self._shared.decided, self.through.seq)

    @property
    def closes(self) -> Mapping[int, CloseEntry]:
        """Each `close` entry, by its number."""
        return _Upto(self._shared.closes, self.through.seq)

    def close_at(self, at: datetime, strategy: str) -> int | None:
        """The number of the `close` of `strategy` at the decision of `at`, or `None`."""
        return _Upto(self._shared.closed, self.through.seq).get((at, strategy))

    def closing(self, strategy: str) -> int | None:
        """The `outside_fill` whose close of `strategy` nothing in the journal has ended, or `None`.

        That is the strategy's newest `outside_fill`, where a person confirmed
        it as the broker's own trade and no `strategy_on` came after it. The
        journal cannot show whether the `off.json` it names still stands, or
        whether the owner's blob confirms it, so a reader about to act on the
        answer checks both.
        """
        mine = [one for one in self.outside_fills.values() if one.entry.strategy == strategy]
        if not mine or mine[-1].entry.source != SOURCE_BROKER:
            return None
        newest = mine[-1].seq
        ended = any(
            seq > newest and isinstance(entry, StrategyOnEntry) and entry.strategy == strategy
            for seq, entry in self.persons.items()
        )
        return None if ended else newest

    @property
    def reads(self) -> Mapping[int, ReadEntry]:
        return _Upto(self._shared.reads, self.through.seq)

    @property
    def suites(self) -> Mapping[int, SuiteEntry]:
        """Each contract-suite run's `suite` entry, by its number."""
        return _Upto(self._shared.suites, self.through.seq)

    @property
    def suite_ends(self) -> Mapping[int, int]:
        """The number of each suite run's first `suite_end`, by the run's own number."""
        return _Upto(self._shared.suite_ends, self.through.seq)

    @property
    def breaker_releases(self) -> Mapping[int, BreakerReleaseEntry]:
        """Each `breaker_release` entry, by its number, a second entry of one key included.

        Each one is here, so the send's check for another writer can let every
        one through, since none moves a book. Every one counts as a release,
        and a second entry of one key pages once, as `execution/breaker.py`
        says.
        """
        return _Upto(self._shared.breakers, self.through.seq)

    @property
    def breaker_writers(self) -> Mapping[int, str]:
        """The writer of each `breaker_release` entry, by its number."""
        return _Upto(self._shared.breaker_writers, self.through.seq)

    @property
    def samples(self) -> Mapping[int, SampleOpenedEntry]:
        """Each `sample_opened` entry, by its number."""
        return _Upto(self._shared.samples, self.through.seq)

    @property
    def sample_ends(self) -> Mapping[int, SampleEndedEntry]:
        """Each `sample_ended` entry, by its number, a second end of one sample included.

        Each one is here, so the send's check for another writer can let every
        one through, since none moves a book.
        """
        return _Upto(self._shared.sample_ends, self.through.seq)

    @property
    def open_sample(self) -> int | None:
        """The number of the `sample_opened` entry whose sample no end has followed, or `None`.

        The fold refuses an opening while one is open, so at most one is.
        """
        ended = _Upto(self._shared.samples_ended, self.through.seq)
        return next((seq for seq in self.samples if seq not in ended), None)

    def planned_at(self, seq: int) -> datetime:
        """The time of the plan entry `seq` is: a decision's, a close's or a suite run's start.

        An order's `decision` names one of the three, and its session's cancel
        cutoff and the deadlines of an order in doubt count from this time. It
        raises `KeyError` where entry `seq` is none of them.
        """
        found = self.decisions.get(seq) or self.closes.get(seq)
        return self.suites[seq].started_at if found is None else found.decision_at

    def planned(self, seq: int) -> tuple[OrderIntent, ...]:
        """The orders the plan entry `seq` plans, a decision's, a close's or a suite run's.

        It raises `KeyError` where entry `seq` is none of them.
        """
        found = self.decisions.get(seq) or self.closes.get(seq) or self.suites[seq]
        return found.orders

    def close_orders(self, at: datetime) -> tuple[OrderIntent, ...]:
        """Each order a `close` of the decision at `at` plans, in the journal's order.

        Each goes out and ends on its own, so a reader that pairs a decision's
        orders keeps these apart from them.
        """
        return tuple(o for one in self.closes.values() if one.decision_at == at for o in one.orders)

    def decision_orders(self, at: datetime) -> tuple[OrderIntent, ...]:
        """Each order the `decision` entry at `at` plans, or none where there is no such entry."""
        seq = self.decided.get(at)
        return () if seq is None else self.decisions[seq].orders

    def orders_at(self, at: datetime) -> tuple[OrderIntent, ...]:
        """Every order planned at the decision `at`: each of its closes', then its own."""
        return (*self.close_orders(at), *self.decision_orders(at))

    @property
    def causes(self) -> Mapping[int, int]:
        """The cause each `cancel` entry names, by the cancel's own number."""
        return _Upto(self._shared.causes, self.through.seq)

    @property
    def row_cancels(self) -> Mapping[int, RowCancel]:
        """Each `row_cancel` entry, by its number."""
        return _Upto(self._shared.rows, self.through.seq)

    @property
    def rows_settled(self) -> Mapping[int, int]:
        """The number of the first answer that settled each `row_cancel`, by the cancel's number."""
        return _Upto(self._shared.rows_settled, self.through.seq)

    @property
    def rows_refused(self) -> Mapping[int, int]:
        """The number of the first answer that said the broker refused each `row_cancel`."""
        return _Upto(self._shared.rows_refused, self.through.seq)

    @property
    def pending_rows(self) -> tuple[RowCancel, ...]:
        """Each `row_cancel` no answer has settled or refused, oldest first.

        Each is a cancel whose fate the broker has not told, so no other cancel
        of its id is sent while it stands, as none is while an order is
        `CancelSent`, and it pages once past its deadline.
        """
        settled, refused = self.rows_settled, self.rows_refused
        return tuple(
            row
            for seq, row in self.row_cancels.items()
            if seq not in settled and seq not in refused
        )

    def pending_row(self, broker_order_id: str) -> RowCancel | None:
        """The pending `row_cancel` of a broker's id, or `None` where none stands."""
        mine = [row for row in self.pending_rows if row.entry.broker_order_id == broker_order_id]
        return mine[-1] if mine else None

    @property
    def switched(self) -> Mapping[tuple[str, datetime], int]:
        """The number of the first `switch_done` entry of each pull, by its tag and stored time."""
        return _Upto(self._shared.switched, self.through.seq)

    @property
    def clears(self) -> Mapping[str, tuple[str | None, ...]]:
        """Each firing a `clear` names, with each release blob's SHA-256 its clears name.

        `None` stands for a clear that names no release blob. Each SHA-256 is
        named once, in the order the clears were journaled.
        """
        return self.clears_after(0)

    @property
    def persons(self) -> Mapping[int, Record]:
        """Each entry a person wrote through the `ithildin` tool, by its number.

        Those are `clear`, `stop_cleared`, `switch_pull`, `switch_clear`,
        `strategy_off`, `strategy_on`, `switch_pull_named`,
        `switch_clear_named` and `sample_opened`. None moves a book recover stored, so an
        `outside_fill`, which a person writes and which moves it, is not here.
        """
        return _Upto(self._shared.persons, self.through.seq)

    @property
    def holds(self) -> Mapping[str, int]:
        """The number of the first `hold` entry of each firing, by the firing's name."""
        return _Upto(self._shared.holds, self.through.seq)

    def clears_after(self, seq: int) -> Mapping[str, tuple[str | None, ...]]:
        """`clears`, counting only the clears journaled after entry `seq`.

        An unmatched entry or a fill in dispute is tested on the clears after
        its own number, so a clear written before the entry existed, such as one
        with a mistyped number, never releases it.
        """
        found: dict[str, tuple[str | None, ...]] = {}
        for firing, sha, number in _Upto(self._shared.clears, self.through.seq):
            if number > seq and sha not in found.get(firing, ()):
                found[firing] = (*found.get(firing, ()), sha)
        return MappingProxyType(found)

    def releasing(
        self, releases: Mapping[int, str | None], unread: StoreUnavailable | None = None
    ) -> View:
        """This view with the answers `releases` holds, by each entry's number, and `unread`.

        Only `None` releases an entry. One the mapping leaves out still holds.
        """
        return replace(self, releases=MappingProxyType(dict(releases)), unread=unread)

    @property
    def pauses(self) -> Mapping[int, PauseEntry]:
        """Each `pause` entry, by its number."""
        return _Upto(self._shared.pauses, self.through.seq)

    @property
    def fills(self) -> Mapping[str, Fill]:
        """Each fill a book took, by its id, those an `outside_fill` brought in among them."""
        return _Upto(self._shared.fills, self.through.seq)

    @property
    def outside_fills(self) -> Mapping[int, OutsideFill]:
        """Each `outside_fill` entry with its fills, by its number."""
        return _Upto(self._shared.outside_fills, self.through.seq)

    @property
    def confirmations(self) -> Mapping[int, Confirmation]:
        """What the owner's blob must hold for each `outside_fill` to count, by its number."""
        return MappingProxyType({seq: one.confirmation for seq, one in self.outside_fills.items()})

    @property
    def order_fills(self) -> tuple[Fill, ...]:
        """Each fill of an order the platform sent, which none an `outside_fill` brought in is.

        A fill brought in can name an order of the platform's, such as one that
        came after the order ended, and that order's own count leaves it out.
        """
        brought = {fill.fill_id for one in self.outside_fills.values() for fill in one.fills}
        return tuple(fill for name, fill in self.fills.items() if name not in brought)

    def fills_by_strategy(self, through: int) -> Mapping[str, tuple[Fill, ...]]:
        """Each strategy's fills up to entry `through`, in the order they moved its book.

        A fill an `outside_fill` brought in counts there, at its confirmation, and is that
        entry's strategy's, because its broker's order id can name no order of the platform's.
        A contract-suite order's fills are under `core.SUITE`.
        """
        brought = {
            fill.fill_id: one.entry.strategy
            for one in self.outside_fills.values()
            for fill in one.fills
        }
        found: dict[str, list[Fill]] = {}
        kept = _Upto(self._shared.fills, min(through, self.through.seq))
        for name, fill in kept.items():
            strategy = brought.get(name)
            if strategy is None:
                order = self.acknowledged(fill.broker_order_id)
                assert order is not None
                strategy = order.intent.strategy
            found.setdefault(strategy, []).append(fill)
        return MappingProxyType({name: tuple(fills) for name, fills in found.items()})

    @property
    def brought_in(self) -> Mapping[int, int]:
        """The `outside_fill` that brought in each unmatched fill, by the fill's entry number."""
        return MappingProxyType(
            {n: seq for seq, one in self.outside_fills.items() for n in one.entry.entries}
        )

    @property
    def entry_clears(self) -> Mapping[int, Mapping[str, tuple[str | None, ...]]]:
        """The clears of each entry that holds the account until a `clear` ends it, by its number.

        Those are each unmatched entry, less the fills an `outside_fill` brought
        in, and each fill in dispute. Only the clears journaled after an entry
        count for it. A fill brought in has no halt of its own left, since its
        `outside_fill` holds the account instead wherever the owner's blob does
        not confirm it.
        """
        brought = self.brought_in
        held = [one.seq for one in self.unmatched if one.seq not in brought]
        held += [dispute.seq for dispute in self.disputes]
        return MappingProxyType({seq: self.clears_after(seq) for seq in held})

    @property
    def standing_disputes(self) -> tuple[Dispute, ...]:
        """Each fill in dispute the release test has not released, which halts the book.

        A released one stays in `disputes`, so a repeat of its content is still
        one the journal holds.
        """
        return tuple(one for one in self.disputes if self.releases.get(one.seq, "") is not None)

    def contents(self, dispute: Dispute) -> str:
        """Both contents of a fill in dispute, each with the number of the entry that holds it.

        The first is the one the book keeps, whether or not a `clear` ended the dispute.
        For a fill a person brought in, that is the `unmatched_fill` that keeps it, since
        the `outside_fill` that moved the book holds no content of its own.
        """
        seq, first = self._shared.fills.found[dispute.fill.fill_id]
        if (outside := self.outside_fills.get(seq)) is not None:
            brought = zip(outside.entry.entries, outside.fills, strict=True)
            seq = next(n for n, fill in brought if fill.fill_id == first.fill_id)
        again = f"entry {dispute.seq} holds {_said(dispute.fill)}"
        return f"entry {seq} holds {_said(first)}, and {again}"

    @property
    def records(self) -> Mapping[str, BrokerRecord]:
        return _Upto(self._shared.records, self.through.seq)

    @property
    def late(self) -> Mapping[str, int]:
        """Each late order under an older lease that is still sending or in doubt."""
        kept = _Upto(self._shared.late, self.through.seq)
        return MappingProxyType(
            {
                name: seq
                for name, seq in kept.items()
                if (order := self.live.get(name)) is not None and order.state in _LATE
            }
        )

    @cached_property
    def stop(self) -> Latched:
        """The loss stop's state as the journal holds it, which `journal.stop` works out."""
        kept = _Upto(self._shared.stops, self.through.seq)
        return latched((seq, kept[seq]) for seq in kept)

    def record_repeats(self, record: BrokerRecord) -> Repeat:
        """Whether a broker's record is new, held as applied or as unmatched, or differs from each.

        Its content decides, as `_RECORD` lists it, and not when it was received.
        """
        first = self.records.get(record.record_id)
        held = [*([first] if first is not None else []), *self._kept("record", record.record_id)]
        if not held:
            return Repeat.NEW
        if any(_alike(record, one, _RECORD) for one in held):
            return Repeat.HELD
        return Repeat.DIFFERS

    def unmatched_repeats(self, kind: str, name: str, held: Fill | BrokerOrder) -> Repeat:
        """Whether a fill or an order is kept as unmatched already, with this content or another."""
        kept = self._kept(kind, name)
        if not kept:
            return Repeat.NEW
        fields = _CONTENT if kind == "fill" else _ORDER
        return Repeat.HELD if any(_alike(held, one, fields) for one in kept) else Repeat.DIFFERS

    def unowned(self, fill: Fill) -> str | None:
        """Why a new fill cannot be any order's the platform sent, or `None` where it is one's.

        A fill past its kind's own bounds, such as one for zero shares, at a
        price not above zero or carrying a correction's id, is not refused here
        for that reason and may get `None`, because `entries.past_bounds`
        refuses it, so a caller asks both.

        The words name the fill and the order and none of the broker's text, so
        a halt and an unmatched entry can both hold them.
        """
        return _unowned(self, fill)

    def _kept(self, kind: str, name: str) -> list[BrokerRecord | Fill | BrokerOrder]:
        return [one.held for one in self.unmatched if (one.kind, one.name) == (kind, name)]

    def repeats(self, fill: Fill) -> Repeat:
        """Whether a fill is new, or one held, as applied or as a dispute, or differs from each.

        Its content decides, as `_CONTENT` lists it. When it was received and
        what a second endpoint leaves out do not.
        """
        first = self.fills.get(fill.fill_id)
        if first is None:
            return Repeat.NEW
        if _same(fill, first) or any(_same(fill, dispute.fill) for dispute in self.disputes):
            return Repeat.HELD
        return Repeat.DIFFERS

    def listed_by(self, name: str) -> str | None:
        """What shows that a broker's list held an order in doubt, or `None` with nothing.

        Two entries show it, and the first of them is named.

        - A `row_cancel` that names the order cancels a row a list returned.
        - An `unmatched_order` keeps a broker's row that carries the order's
          client order id and differs from its `sending`. A clear of that entry
          releases the account, and the row still shows the broker had the order.

        Such an order is never given up as lost, whatever a later list omits.
        The fold and settle both read this. A list can show the order and leave
        neither entry, so settle also reads back each file `broker_reads` names,
        which the fold cannot, since it reads no file.
        """
        found = {
            entry.seq: "cancels a row of it that the broker listed"
            for entry in self.orders[name].entries
            if entry.kind == "row_cancel"
        }
        for one in self.unmatched:
            if isinstance(one.held, BrokerOrder) and one.held.client_order_id == name:
                found[one.seq] = "keeps a row of the broker's that names it"
        return f"entry {min(found)} {found[min(found)]}" if found else None

    def answered_by(self, name: str) -> str | None:
        """What says the broker's answer to an order's submit may show it had the order, or `None`.

        That is an `in_doubt` entry of the order `_submit_shows` reads so.
        Settle reads this and the fold does not, so a journal that already
        gave such an order up still replays.
        """
        said = _Upto(self._shared.submits, self.through.seq)
        for entry in self.orders[name].entries:
            if entry.seq in said:
                return f"entry {entry.seq} keeps its submit's answer: {said[entry.seq]}"
        return None

    def broker_reads(self, name: str) -> tuple[BlobRef, ...]:
        """Each stored read of the broker that may show an order, in the journal's order.

        That is the file of every `read` entry, and the list of every
        `takeover`, after the order's `sending`. A read before it cannot show an
        order nobody had sent, and an order with no `sending` gets none.
        """
        sent = [entry.seq for entry in self.orders[name].entries if entry.kind == "sending"]
        if not sent:
            return ()
        named = {seq: entry.ref for seq, entry in self.reads.items()}
        named.update(_Upto(self._shared.takeovers, self.through.seq))
        return tuple(named[seq] for seq in sorted(named) if seq > sent[0])

    def acknowledged(self, broker_order_id: str) -> OrderRecord | None:
        """The order acknowledged under a broker's id, or `None` where there is none."""
        name = _Upto(self._shared.brokers, self.through.seq).get(broker_order_id)
        return None if name is None else self.orders[name]

    def senders(self, broker_order_id: str) -> dict[str, str]:
        """Each of the platform's client order ids the journal holds for the broker's order, with
        the strategy the id names.

        It reads every entry kind that ties the two: the `ack`, each
        `disputed_fill` and `unmatched_fill` of the order, each
        `unmatched_order` that listed it and each `row_cancel` of it. A `cancel`
        or a `fill` only follows the `ack`. The broker gives an order one id, so
        more than one here says its answers disagree on whose the order is.
        """
        acked = self.acknowledged(broker_order_id)
        held = [
            *(dispute.fill for dispute in self.disputes),
            *(one.held for one in self.unmatched if isinstance(one.held, Fill | BrokerOrder)),
            *(row.entry for row in self.row_cancels.values()),
        ]
        return stamped(
            [
                None if acked is None else acked.intent.client_order_id,
                *(one.client_order_id for one in held if one.broker_order_id == broker_order_id),
            ]
        )

    def holders(self, instrument: InstrumentId) -> tuple[str, ...]:
        """Each strategy whose fills leave it a position in `instrument`, sorted by name.

        `core.SUITE` stands among them where a contract-suite run holds some.
        It reads what the fills moved, so it answers where `book` halts.
        """
        held = [name for name, book in self._positions.items() if instrument in book]
        return tuple(sorted([*held, *([SUITE] if instrument in self._suite else [])]))

    @property
    def owed_pulls(self) -> tuple[tuple[int, str], ...]:
        """Each unmatched order or fill whose pull the journal names neither pulled nor cleared.

        Each comes with the name its pull of the kill switch goes under. A cash
        record owes none, and a fill an `outside_fill` brought in still owes its own.
        """
        named = {
            entry.name
            for entry in self.persons.values()
            if isinstance(entry, SwitchPullNamedEntry | SwitchClearNamedEntry)
        }
        return tuple(
            (one.seq, pull_name(one.seq))
            for one in self.unmatched
            if one.kind in ("order", "fill") and pull_name(one.seq) not in named
        )

    @property
    def book(self) -> Book:
        """The book, or a halt on an empty journal, a fill in dispute or an unmatched entry held.

        An empty journal reads the same as a wrong account or a lost store, so
        it never reads as a flat book. An unmatched entry holds the account
        until `releases` says the release test released it or an `outside_fill`
        brings it in, and that entry holds it until `releases` says the owner's
        blob confirms it. A fill in dispute holds it until `releases` says the
        release test released it, and the book keeps the content first applied
        before and after. A contract-suite run's orders, fills and cash are left
        out, as `account_book` says.
        """
        return self._booked(suite=False)

    def _readable(self) -> None:
        """Halt where no book can be read, as `book` says, and do nothing otherwise."""
        if self.through.seq == 0:
            raise Halt(
                f"journal {self.account}: it holds no entry, so there is no book. An account's "
                "first entry is its opening, which on shadow a person writes with `ithildin "
                f"account open --account {self.account} --cash <cash>`"
            )
        brought = self.brought_in
        held = [
            one
            for one in self.unmatched
            if one.seq not in brought and self.releases.get(one.seq, "") is not None
        ]
        # Nothing but the owner's blob ends this one, whatever a `clear` or the hard caps say.
        waiting = [seq for seq in self.outside_fills if self.releases.get(seq, "") is not None]
        disputes = self.standing_disputes
        if disputes or held or waiting:
            said = [
                *map(self._disputed, disputes),
                *(_held(one, self.releases.get(one.seq)) for one in held),
                *(_waiting(self.outside_fills[seq], self.releases.get(seq)) for seq in waiting),
            ]
            raise Halt(f"journal {self.account}: {'; '.join(said)}")

    @property
    def account_book(self) -> Book:
        """The whole account's book: `book` with each contract-suite order, fill and cash added.

        The suite's positions and open orders are filed under `core.SUITE`, as
        a strategy's are under its name, so a sum over the account counts them
        and a reader by strategy can tell them apart. Reconciliation with the
        broker, the gate's limits and the halt on an order in doubt read this
        one, and halt as `book` halts. The day's loss is measured on `book`,
        since V values the strategies' book alone.
        """
        return self._booked(suite=True)

    def _booked(self, *, suite: bool) -> Book:
        self._readable()
        filed: dict[str, tuple[OrderIntent, ...]] = {}
        doubtful: set[InstrumentId] = set()
        for order in self.live.values():
            if order.intent.strategy == SUITE and not suite:
                continue
            if order.state in OPEN:
                strategy = order.intent.strategy
                rest = replace(order.intent, qty=_left(order.intent, order.filled))
                filed[strategy] = (*filed.get(strategy, ()), rest)
            if order.state in DOUBTFUL:
                doubtful.add(order.intent.instrument)
        positions = self._positions
        cash = self._cash
        if suite:
            if self._suite:
                positions = MappingProxyType({**positions, SUITE: self._suite})
            cash = exact_total("the account's cash", (cash, self._suite_cash))
        return Book(
            positions_by_strategy=positions,
            open_orders_by_strategy=filed,
            cash=cash,
            replayed_through=self.through.seq,
            in_doubt=tuple(sorted(doubtful)),
            corrections=(),
        )

    def _disputed(self, dispute: Dispute) -> str:
        said = f"the fill {dispute.fill.fill_id} is in dispute: {self.contents(dispute)}"
        why = self.releases.get(dispute.seq)
        return f"{said}{_nothing_released(why)}"


def empty(account: str, owner: object, entry_hash: str) -> View:
    """The view of a journal with no entry, whose book halts."""
    return View(
        account=account,
        through=JournalAck(0, entry_hash),
        opened_at=None,
        sent_at=None,
        sent_or_cancel_at=None,
        live=MappingProxyType({}),
        disputes=(),
        unmatched=(),
        releases=MappingProxyType({}),
        unread=None,
        _owner=owner,
        _cash=_ZERO,
        _positions=MappingProxyType({}),
        _suite=MappingProxyType({}),
        _suite_cash=_ZERO,
        _senders=MappingProxyType({}),
        _shared=_Shared(),
    )


class Step:
    """One entry worked out on a view, with nothing kept until `keep`."""

    def __init__(self, entry: JournalEntry, view: View) -> None:
        self.seq = entry.seq
        self.at = entry.built_at
        self.writer = entry.body["writer"]
        self.view = view
        self._changes: dict[str, object] = {}
        self._news: list[tuple[_Kept, object, object]] = []

    def change(self, **changes: object) -> None:
        self._changes |= changes

    def add[K, V](self, kept: _Kept[K, V], key: K, value: V) -> None:
        # Every value here is added once, so a second one this view already
        # shows would be dropped without a word.
        held = kept.found.get(key)
        if held is not None and held[0] <= self.view.through.seq:
            raise Halt(f"entry {self.seq} gives {key!r} a second value, after entry {held[0]}'s")
        self._news.append((kept, key, value))

    def order(self, kind: str, order: OrderRecord, state: OrderState, **changes: object) -> None:
        """The order as this entry leaves it, kept with the live ones until it ends."""
        made = replace(
            order,
            state=state,
            entries=(*order.entries, OrderEntry(self.seq, kind)),
            **changes,  # type: ignore[arg-type]
        )
        name = made.intent.client_order_id
        senders = {n: w for n, w in self.view._senders.items() if n != name}
        if state is OrderState.SENDING:
            senders[name] = self.writer
        self.change(_senders=MappingProxyType(senders))
        live = dict(self.view.live)
        if state in ENDED:
            live.pop(name, None)
            self.add(self.view._shared.ended, name, made)
        else:
            live[name] = made
        self.change(live=MappingProxyType(live))

    def keep(self, entry_hash: str) -> View:
        """The view through this entry, once the entry is known to be stored."""
        shared = self.view._shared
        with shared.lock:
            for kept, key, value in self._news:
                kept.add(self.seq, key, value)
        return replace(
            self.view,
            through=JournalAck(self.seq, entry_hash),
            **self._changes,  # type: ignore[arg-type]
        )


def after(view: View, entry: JournalEntry) -> Step:
    """One entry on from `view`, or a halt naming the account and entry where a check fails."""
    try:
        return _worked_out(view, entry)
    except Halt as halt:
        raise Halt(f"journal {view.account}: {halt.reason}") from None


def doubted_reads(account: str, entries: Iterable[JournalEntry]) -> tuple[BlobRef, ...]:
    """Each file `View.broker_reads` names for an order `entries` leaves sending or in doubt.

    `entries` is a journal from its first entry, in order, and none after the
    last is read. Settle reads these files back before it gives such an order
    up, so a replay that starts from the same entries copies them. A journal
    whose fold halts gives none, since recover halts on it before it settles.
    """
    view = empty(account, None, "")
    try:
        for entry in entries:
            view = after(view, entry).keep(entry.hash())
    except Halt:
        return ()
    doubted = [name for name, order in view.live.items() if order.state in DOUBTFUL]
    return tuple(dict.fromkeys(ref for name in doubted for ref in view.broker_reads(name)))


def _worked_out(view: View, entry: JournalEntry) -> Step:
    record = record_of(entry)
    seq, kind = entry.seq, kind_of(record)
    if seq != view.through.seq + 1:
        raise Halt(f"entry {seq} is folded after entry {view.through.seq}")
    if isinstance(record, OpeningEntry) != (seq == 1):
        raise Halt(
            f"entry {seq} is of the kind {kind}, and an account's entry 1 is its opening and no "
            "other is"
        )
    step = Step(entry, view)
    match record:
        case OpeningEntry():
            _opening(step, record)
        case ReadEntry():
            step.add(view._shared.reads, seq, record)
        case DecisionEntry():
            _decision(step, record)
        case CloseEntry():
            _close(step, record)
        case SuiteEntry():
            _suite(step, record)
        case SuiteEndEntry():
            _suite_end(step, record)
        case IntentEntry():
            _intent(step, record)
        case VerdictEntry():
            order, state = _next(
                step,
                record.client_order_id,
                Move.APPROVED if record.verdict.approved else Move.REFUSED,
            )
            if record.book != seq - 1:
                raise Halt(
                    f"entry {seq} is a verdict on the book through entry {record.book}, not "
                    "through the entry before it"
                )
            planned = order.decision if order.decision in view.closes else None
            if record.close_entry != planned:
                raise Halt(
                    f"entry {seq} is a verdict on {record.client_order_id} that names "
                    f"{_close_said(record.close_entry)}, and {_close_said(planned)} plans it"
                )
            step.order(kind, order, state)
            if is_latch_entry(record):
                step.add(view._shared.stops, seq, record)
        case StopFiredEntry() | StopStoredEntry() | StopClearedEntry():
            refused = refusal(view.stop, seq, record)
            if refused is not None:
                raise Halt(refused)
            step.add(view._shared.stops, seq, record)
        case AbandonedEntry():
            order, state = _next(step, record.client_order_id, Move.ABANDONED)
            # No other writer can know that an order whose `sending` is stored never left.
            if order.state is OrderState.SENDING and (
                view._senders[record.client_order_id] != step.writer
            ):
                raise Halt(
                    f"entry {seq} abandons {record.client_order_id}, whose sending another "
                    "writer stored"
                )
            step.order(kind, order, state)
        case SendingEntry():
            order, state = _next(step, record.client_order_id, Move.SENDING)
            step.order(kind, order, state, sent_at=step.at)
            step.change(sent_at=step.at if view.sent_at is None else max(view.sent_at, step.at))
            _touched(step)
        case CancelEntry():
            _cancel(step, record)
        case CancelledEntry():
            _cancelled(step, record)
        case CancelRefusedEntry():
            order = _answered(step, record.client_order_id, record.answers)
            if _repeated(order, record.answers):
                # An answer to a cancel the kill switch has since repeated moves nothing, so it
                # cannot return the order from `CancelSent` under the newer cancel.
                return step
            if order.state in (OrderState.FILLED, OrderState.EXPIRED):
                # The broker refused the cancel with the order still working, and the order filled
                # or expired before the refusal reached the journal, so it moves nothing. Any
                # other mismatch still halts.
                return step
            move = Move.CANCEL_REFUSED if order.filled == 0 else Move.CANCEL_REFUSED_AFTER_FILL
            step.order(kind, order, moved(seq, record.client_order_id, move, order.state))
        case CancelAnswerEntry():
            order = _answered(step, record.client_order_id, record.answers)
            if _repeated(order, record.answers):
                # As a refusal of a cancel since repeated, it moves nothing.
                return step
            step.order(
                kind, order, moved(seq, record.client_order_id, Move.CANCEL_ANSWER, order.state)
            )
            if record.answers not in _Upto(view._shared.answered, view.through.seq):
                step.add(view._shared.answered, record.answers, seq)
        case RowCancelEntry():
            _row_cancel(step, record)
        case RowCancelAnswerEntry():
            # It moves no order. A second answer that settles one cancel, such as a lookup after
            # the cancel's own answer, is kept by the first one's number and halts nothing.
            if record.answers not in view.row_cancels:
                raise Halt(f"entry {seq} answers entry {record.answers}, which is no row_cancel")
            done = record.answers in view.rows_settled
            if record.outcome == "settled" and not done:
                step.add(view._shared.rows_settled, record.answers, seq)
            elif record.outcome == "refused" and not done:
                if record.answers not in view.rows_refused:
                    step.add(view._shared.rows_refused, record.answers, seq)
        case AckEntry():
            _ack(step, record)
        case TakeoverEntry():
            _takeover(step, record)
        case RejectedEntry():
            step.order(kind, *_next(step, record.client_order_id, Move.REJECTED))
        case InDoubtEntry():
            step.order(kind, *_next(step, record.client_order_id, Move.IN_DOUBT))
            if (said := _submit_shows(record)) is not None:
                step.add(view._shared.submits, seq, said)
        case LostEntry():
            _lost(step, record)
        case FillEntry():
            _fill(step, record)
        case DisputedFillEntry():
            _disputed_fill(step, record)
        case OutsideRecordEntry():
            _outside(step, record)
        case UnmatchedRecordEntry():
            _unmatched(
                step, record.read, "record", record.record.record_id, record.record, record.reason
            )
        case UnmatchedFillEntry():
            _unmatched(step, record.read, "fill", record.fill.fill_id, record.fill, record.reason)
        case OutsideFillEntry():
            _outside_fill(step, record)
        case UnmatchedOrderEntry():
            order = record.order
            _unmatched(step, record.read, "order", order.broker_order_id, order, record.reason)
        case ExpiredEntry():
            order, state = _next(step, record.client_order_id, Move.EXPIRED)
            if record.filled != order.filled:
                raise Halt(
                    f"entry {seq} says {record.client_order_id} expired with {record.filled} "
                    f"filled, and its fills come to {order.filled}"
                )
            step.order(kind, order, state)
        case PauseEntry():
            # A pause moves no order and leaves the book as it was. A second
            # pause of one run, such as two supervisors could write, is kept
            # beside the first and halts nothing.
            step.add(view._shared.pauses, seq, record)
        case SwitchDoneEntry():
            # It moves no order. A second one for one pull, such as two instances could write,
            # is kept by its first number and halts nothing.
            _require_read(step, record.read)
            pull = (record.switch, record.pulled_at)
            if pull not in view.switched:
                step.add(view._shared.switched, pull, seq)
        case ClearEntry():
            # It moves no order. Every one is kept under its own number, so a repeat changes
            # nothing the test reads, and one naming another release blob stands beside the
            # first, so a clear whose release did not pass can be followed by one that does.
            # One for a firing nothing raised is kept too, and releases nothing.
            step.add(view._shared.clears, (record.firing, record.release, seq), seq)
        case SwitchPullEntry() | SwitchClearEntry() | StrategyOffEntry() | StrategyOnEntry():
            # None moves an order or the book. The kill switch's blob and each strategy's
            # off.json are what stop trading, and the send reads both before each order, so
            # these only record a person's act, and every one is kept under its own number.
            # #352 writes them, and this release reads them first.
            pass
        case SwitchPullNamedEntry() | SwitchClearNamedEntry():
            # Neither moves an order or the book, for the same reason. `journal/switch.py`'s fold
            # reads them from `persons` to say which of the switch's entries stand. #533 writes
            # them, and this release reads them first.
            pass
        case BreakerReleaseEntry():
            # It moves no order or the book. The breaker's own stored halt is what stops new
            # work, and the breakers count a session's releases from these. `execution/breaker.py`
            # writes them, and the release before it read them first. Every one is kept under its
            # own number.
            step.add(view._shared.breakers, seq, record)
            step.add(view._shared.breaker_writers, seq, step.writer)
        case SampleOpenedEntry():
            _sample_opened(step, record)
        case SampleEndedEntry():
            _sample_ended(step, record)
        case HoldEntry():
            # It moves no order. The blob in the account's halts folder is what holds, and a
            # second entry of one firing is kept by its first number and changes nothing.
            if record.firing not in view.holds:
                step.add(view._shared.holds, record.firing, seq)
        case _:
            raise Halt(f"entry {seq} is of the kind {kind}, which the book does not read")
    # `PERSON_KINDS` is the one list of what a person writes, which the send's check for
    # another writer lets through, so this is the only place an entry joins `persons`.
    if isinstance(record, PERSON_KINDS):
        step.add(view._shared.persons, seq, record)
    return step


def _next(step: Step, name: str, move: Move) -> tuple[OrderRecord, OrderState]:
    """The order an entry names, and the state the entry leaves it in."""
    order = step.view.orders.get(name)
    state = moved(step.seq, name, move, None if order is None else order.state)
    # Only an intent moves an order that has no entry, so the move above halted on one.
    assert order is not None
    return order, state


def _opening(step: Step, record: OpeningEntry) -> None:
    if record.account != step.view.account:
        raise Halt(
            f"entry {step.seq} opens the account {record.account!r}, not {step.view.account!r}"
        )
    if record.cash < 0:
        raise Halt(f"entry {step.seq} opens the account with {record.cash}, below zero")
    step.change(_cash=record.cash, opened_at=step.at)


def _decision(step: Step, record: DecisionEntry) -> None:
    seq, at = step.seq, record.decision_at
    if (other := step.view.decided.get(at)) is not None:
        raise Halt(f"entry {seq} is a second decision at {at.isoformat()}, after entry {other}")
    _require_read(step, record.read)
    if not 1 <= record.synced < seq:
        raise Halt(f"entry {seq} was synced through entry {record.synced}, no entry before it")
    for place, order in enumerate(record.orders, start=1):
        if order.strategy == SUITE:
            raise Halt(
                f"entry {seq} plans {order.client_order_id} as a contract suite's order, which "
                "only a suite entry plans"
            )
        if order.strategy in record.off:
            raise Halt(
                f"entry {seq} plans {order.client_order_id}, an order of {order.strategy!r}, "
                "which was off"
            )
        if (other := step.view.close_at(at, order.strategy)) is not None:
            raise Halt(
                f"entry {seq} plans {order.client_order_id}, an order of {order.strategy!r}, "
                f"which entry {other} closes at the same decision"
            )
        _stamped_as(seq, order, order.strategy, at, place)
    step.add(step.view._shared.decisions, seq, record)
    step.add(step.view._shared.decided, at, seq)


def _stamped_as(seq: int, order: OrderIntent, strategy: str, at: datetime, place: int) -> None:
    """Halt unless an order's id says it is order `place` of `strategy` at `at`."""
    try:
        said = read_order_id(order.client_order_id)
    except Halt as halt:
        raise Halt(f"entry {seq} plans an order whose id is no stamp: {halt.reason}") from None
    if said != (strategy, at, place):
        raise Halt(
            f"entry {seq} plans {order.client_order_id} as order {place} of "
            f"{strategy!r} at {at.isoformat()}, which is not what the id says"
        )


def _close_said(seq: int | None) -> str:
    return "no close" if seq is None else f"the close at entry {seq}"


def _close(step: Step, record: CloseEntry) -> None:
    """What one decision closes of one strategy after the broker's own trade.

    Each check is here from the first release that reads a close, because one
    added later could refuse an entry already stored. The read has to follow
    the trade, since a plan on an earlier read would size its orders on the
    book before it, and to be the decision's own, since fills may have moved
    the book after another's. What the journal cannot show, such as the version
    `off.json` is, stays with the send, and whether an order's side and size
    close the position stays with the gate.
    """
    seq, view, at, strategy = step.seq, step.view, record.decision_at, record.strategy
    when = at.isoformat()
    if (other := view.close_at(at, strategy)) is not None:
        raise Halt(f"entry {seq} is a second close of {strategy!r} at {when}, after entry {other}")
    if (started := view.closing(strategy)) != record.fill:
        stands = "none does" if started is None else f"entry {started} does"
        raise Halt(
            f"entry {seq} closes {strategy!r} for entry {record.fill}, which is not the fill that "
            f"starts its close, and {stands}"
        )
    _require_read(step, record.read)
    if not record.fill < record.read <= record.synced < seq:
        raise Halt(
            f"entry {seq} closes {strategy!r} for entry {record.fill} on the read at entry "
            f"{record.read}, synced through entry {record.synced}, and a close is planned on a "
            "read of the broker made after the trade it closes for"
        )
    if (read_for := view.reads[record.read].decision_at) != at:
        raise Halt(
            f"entry {seq} closes {strategy!r} at {when} on the read at entry {record.read}, "
            f"which is of the decision at {read_for.isoformat()}"
        )
    legs: set[InstrumentId] = set()
    for place, order in enumerate(record.orders, start=1):
        _stamped_as(seq, order, strategy, at, place)
        if order.strategy != strategy:
            raise Halt(
                f"entry {seq} closes {strategy!r} and plans {order.client_order_id}, an order of "
                f"{order.strategy!r}"
            )
        if order.instrument in legs:
            raise Halt(f"entry {seq} plans two orders of {named(order.instrument)}")
        legs.add(order.instrument)
    if any(order.strategy == strategy for order in view.decision_orders(at)):
        raise Halt(
            f"entry {seq} closes {strategy!r} at {when}, and entry {view.decided[at]} plans "
            "orders of it at the same decision"
        )
    step.add(view._shared.closes, seq, record)
    step.add(view._shared.closed, (at, strategy), seq)


def _suite(step: Step, record: SuiteEntry) -> None:
    """A contract-suite run, which plans orders of no strategy's, read on a decision's files."""
    seq, view, at = step.seq, step.view, record.started_at
    if (other := _Upto(view._shared.suite_started, view.through.seq).get(at)) is not None:
        raise Halt(
            f"entry {seq} is a second suite run started at {at.isoformat()}, after entry {other}"
        )
    decision = view.decisions.get(record.decision)
    if decision is None:
        raise Halt(f"entry {seq} names entry {record.decision}, which is no decision before it")
    sessions = load_sessions()
    if at <= decision.decision_at or (
        sessions.opened_by(at).day != sessions.opened_by(decision.decision_at).day
    ):
        raise Halt(
            f"entry {seq} starts a suite run at {at.isoformat()}, not after the decision at "
            f"{decision.decision_at.isoformat()} in its session"
        )
    for place, order in enumerate(record.orders, start=1):
        try:
            said = read_order_id(order.client_order_id)
        except Halt as halt:
            raise Halt(f"entry {seq} plans an order whose id is no stamp: {halt.reason}") from None
        if order.strategy != SUITE or said != (SUITE, at, place):
            raise Halt(
                f"entry {seq} plans {order.client_order_id} as order {place} of the suite run "
                f"started at {at.isoformat()}, which is not what the order or its id says"
            )
    step.add(view._shared.suites, seq, record)
    step.add(view._shared.suite_started, at, seq)


def _suite_end(step: Step, record: SuiteEndEntry) -> None:
    """A suite run's end. The first of each run counts, and a repeat changes nothing."""
    view = step.view
    if record.run not in view.suites:
        raise Halt(f"entry {step.seq} ends entry {record.run}, which is no suite run before it")
    if record.run not in view.suite_ends:
        step.add(view._shared.suite_ends, record.run, step.seq)


def _sample_opened(step: Step, record: SampleOpenedEntry) -> None:
    """A sample's opening, which moves no order or the book. One is open at a time.

    A registration opens one sample, so a second opening under its name halts. The writer
    works both out from the view its entry lands on, as `ithildin sample open` does.
    """
    view = step.view
    if (standing := view.open_sample) is not None:
        raise Halt(f"entry {step.seq} opens a sample while the one at entry {standing} is open")
    for seq, earlier in view.samples.items():
        if earlier.registration == record.registration:
            raise Halt(
                f"entry {step.seq} opens the registration {record.registration}, whose sample "
                f"opened at entry {seq}"
            )
    step.add(view._shared.samples, step.seq, record)


def _sample_ended(step: Step, record: SampleEndedEntry) -> None:
    """A sample's end, which moves no order or the book. The first of each counts.

    A second end, such as two supervisors could write, is kept and changes nothing.
    """
    view = step.view
    if record.opened not in view.samples:
        raise Halt(f"entry {step.seq} ends entry {record.opened}, which opened no sample before it")
    step.add(view._shared.sample_ends, step.seq, record)
    if record.opened not in _Upto(view._shared.samples_ended, view.through.seq):
        step.add(view._shared.samples_ended, record.opened, step.seq)


def _intent(step: Step, record: IntentEntry) -> None:
    seq, order = step.seq, record.order
    name = order.client_order_id
    known = step.view.orders.get(name)
    state = moved(seq, name, Move.INTENT, None if known is None else known.state)
    try:
        planned = step.view.planned(record.decision)
    except KeyError:
        raise Halt(
            f"entry {seq} names entry {record.decision}, which is no decision, close or suite "
            "run before it"
        ) from None
    if order not in planned:
        raise Halt(f"entry {seq}'s order {name} is not one entry {record.decision} plans")
    step.order(
        "intent",
        OrderRecord(order, record.decision, state, None, _ZERO, (), None, None, None),
        state,
    )


def _touched(step: Step) -> None:
    """Move the newest time a `sending` or a `cancel` may have reached the broker."""
    was = step.view.sent_or_cancel_at
    step.change(sent_or_cancel_at=step.at if was is None else max(was, step.at))


def _cancel(step: Step, record: CancelEntry) -> None:
    """A cancel of an order the journal acknowledged, under the id it acknowledged."""
    seq, name = step.seq, record.client_order_id
    order = step.view.orders.get(name)
    again = order is not None and order.state is OrderState.CANCEL_SENT
    order, state = _next(step, name, Move.CANCEL_AGAIN if again else Move.CANCEL)
    if again:
        _again(step, record, order)
    if record.broker_order_id != order.broker_order_id:
        raise Halt(
            f"entry {seq} cancels {name} under a broker's id that is not the one the journal "
            "acknowledged it under"
        )
    if (pending := step.view.pending_row(record.broker_order_id)) is not None:
        raise Halt(
            f"entry {seq} cancels {name} while the cancel by its broker's id at entry "
            f"{pending.seq} is pending"
        )
    if not 1 <= record.cause < seq:
        raise Halt(f"entry {seq} names entry {record.cause} as its cause, no entry before it")
    attempts = sum(1 for one in order.entries if one.kind == "cancel") + 1
    if record.attempt != attempts:
        raise Halt(
            f"entry {seq} is attempt {record.attempt} to cancel {name}, and the journal holds it "
            f"as attempt {attempts}"
        )
    if again:
        # A resend of a cancel still pending keeps the clock of the cancel the order waits on.
        step.order("cancel", order, state)
    else:
        # A cancel of an order that is not `CancelSent` starts the clock of the cancel the order
        # then waits on, so a refused cancel lends a later one none of its age.
        step.order("cancel", order, state, cancel_at=step.at)
    step.add(step.view._shared.causes, seq, record.cause)
    _touched(step)


def _again(step: Step, record: CancelEntry, order: OrderRecord) -> None:
    """Halt unless a cancel of an order already `CancelSent` is the kill switch's repeat.

    The repeat of a cancel whose answer was lost goes out only after a lookup the
    kill switch's pass stored shows the order working, so its cause is that
    lookup's `read`, of the switch's stage, journaled after the order's newest
    cancel, and an answer to that cancel is journaled before it. So no other
    caller can send a cancel again while one is pending, and no repeat goes out
    while the answer to the cancel before it waits to be journaled.
    """
    seq, name = step.seq, record.client_order_id
    newest = _newest_cancel(order)
    read = step.view.reads.get(record.cause)
    if read is None or read.stage != SWITCH_STAGE or record.cause <= newest:
        raise Halt(
            f"entry {seq} cancels {name}, whose cancel at entry {newest} is pending, and its cause "
            f"is no read of the kill switch's stored after that cancel"
        )
    if _Upto(step.view._shared.answered, step.view.through.seq).get(newest) is None:
        raise Halt(
            f"entry {seq} cancels {name} again before an answer to its cancel at entry {newest} "
            "is journaled"
        )


def _newest_cancel(order: OrderRecord) -> int:
    """The number of the order's newest `cancel` entry."""
    return max(one.seq for one in order.entries if one.kind == "cancel")


def _repeated(order: OrderRecord, cancel: int) -> bool:
    """Whether the kill switch repeated the `cancel` entry numbered `cancel` while it was pending.

    A later `cancel` with no `cancel_refused` between the two went out while the
    order was still `CancelSent`, which only the kill switch's repeat does. An
    answer to any other earlier cancel folds as it always has.
    """
    after = [one for one in order.entries if one.seq > cancel]
    for one in after:
        if one.kind == "cancel_refused":
            return False
        if one.kind == "cancel":
            return True
    return False


def _row_cancel(step: Step, record: RowCancelEntry) -> None:
    """A cancel by the broker's id of a row no cancel by client order id can reach.

    The row's order is one the journal does not hold, one it holds ended, or,
    where `client_order_id` names it, one it holds in doubt, which stays in
    doubt, since the row is not its acknowledgment.
    """
    seq, view, broker = step.seq, step.view, record.broker_order_id
    _require_read(step, record.read)
    if not 1 <= record.cause < seq:
        raise Halt(f"entry {seq} names entry {record.cause} as its cause, no entry before it")
    attempts = 1 + sum(
        1 for row in view.row_cancels.values() if row.entry.broker_order_id == broker
    )
    if record.attempt != attempts:
        raise Halt(
            f"entry {seq} is attempt {record.attempt} to cancel the broker's {broker}, and the "
            f"journal holds it as attempt {attempts}"
        )
    if (pending := view.pending_row(broker)) is not None:
        raise Halt(
            f"entry {seq} cancels the broker's {broker} by its id while its cancel at entry "
            f"{pending.seq} is pending"
        )
    held = view.acknowledged(broker)
    if held is not None and held.state not in ENDED:
        raise Halt(
            f"entry {seq} cancels by the broker's id {held.intent.client_order_id}, which the "
            f"journal holds {held.state.value}, and a cancel by its client order id reaches it"
        )
    name = record.client_order_id
    if name is not None:
        if held is not None:
            raise Halt(
                f"entry {seq} cancels {name} under the broker's {broker}, which is "
                f"{held.intent.client_order_id}'s"
            )
        order, state = _next(step, name, Move.ROW_CANCEL)
        step.order("row_cancel", order, state)
    decision_at = view.reads[record.read].decision_at
    step.add(view._shared.rows, seq, RowCancel(seq, record, step.at, decision_at))
    _touched(step)


def _answered(step: Step, name: str, cancel: int) -> OrderRecord:
    """The order an answer to a cancel names, once the cancel it names is that order's own."""
    order = step.view.orders.get(name)
    if order is None:
        raise Halt(f"entry {step.seq} answers a cancel of {name}, which has no entry")
    if OrderEntry(cancel, "cancel") not in order.entries:
        raise Halt(f"entry {step.seq} answers entry {cancel}, which is no cancel of {name}")
    return order


def _cancelled(step: Step, record: CancelledEntry) -> None:
    seq, name = step.seq, record.client_order_id
    order = _answered(step, name, record.answers)
    if order.state is OrderState.CANCELLED and record.filled == order.filled:
        # The same answer read twice, such as the order path's after the sync journaled it. It
        # moves no order, since an ended order is never added again.
        return
    state = moved(seq, name, Move.CANCELLED, order.state)
    if record.filled != order.filled:
        raise Halt(
            f"entry {seq} says {name} was cancelled with {record.filled} filled, and its fills "
            f"come to {order.filled}"
        )
    step.order("cancelled", order, state)


def _submit_shows(record: InDoubtEntry) -> str | None:
    """Why an `in_doubt` entry may show the broker had its order, or `None`.

    An entry with bytes holds an answer the broker gave to the submit. Its
    reason says what kept that answer from settling the order, and each reason
    but `UNKNOWN_ANSWER` may mean that the broker has the order. An entry with
    no bytes shows nothing, as after a submit that raised, a process that died
    or an answer whose bytes were no bytes.
    An older release wrote `UNKNOWN_ANSWER` for a refusal of a repeated id too,
    so bytes that name the order or its field count under any reason. So does
    an error page that echoes the request, which only keeps an order in doubt.
    """
    raw = record.raw
    if raw is None:
        return None
    if record.reason != UNKNOWN_ANSWER:
        return record.reason
    named = record.client_order_id.encode() in raw or b"client_order_id" in raw.lower()
    return "its bytes name the order" if named else None


def _takeover(step: Step, record: TakeoverEntry) -> None:
    """A take of the account's lease, naming the orders an older holder may still send."""
    view = step.view
    late = view.late
    for name in record.late:
        order = view.live.get(name)
        if order is None or order.state not in _LATE:
            shows = "no order that has not ended" if order is None else f"{order.state}"
            raise Halt(f"entry {step.seq} names {name} as late, and it is {shows}")
        if name not in late:
            step.add(view._shared.late, name, step.seq)
    step.add(view._shared.takeovers, step.seq, record.orders)


def _ack(step: Step, record: AckEntry) -> None:
    if (took := step.view.late.get(record.client_order_id)) is not None:
        raise Halt(
            f"entry {step.seq} acknowledges {record.client_order_id}, a late order under an older "
            f"lease: the takeover at entry {took} found it sent with no answer, and the broker's "
            "order list it stored omits it. It may be working at the broker, so a person looks it "
            "up there"
        )
    order, state = _next(step, record.client_order_id, Move.ACK)
    broker = record.broker_order_id
    if kept := [
        one.seq for one in step.view.unmatched if (one.kind, one.name) == ("order", broker)
    ]:
        raise Halt(
            f"entry {step.seq} gives {record.client_order_id} the broker's id {broker}, an order "
            f"entry {kept[0]} keeps as one the platform did not send"
        )
    brokers = _Upto(step.view._shared.brokers, step.view.through.seq)
    if (other := brokers.get(broker)) is not None:
        raise Halt(
            f"entry {step.seq} gives {record.client_order_id} the broker's id {broker}, which "
            f"is {other}'s"
        )
    step.add(step.view._shared.brokers, broker, record.client_order_id)
    step.order("ack", order, state, broker_order_id=broker, acked_at=step.at)


def _lost(step: Step, record: LostEntry) -> None:
    """An order in doubt that a whole list omitted, asked for once the order could not arrive.

    `lost_from` says when that is for each kind of order, and the order path
    reads the same function before it writes one.
    """
    order, state = _next(step, record.client_order_id, Move.LOST)
    _require_read(step, record.read)
    if (listed := step.view.listed_by(record.client_order_id)) is not None:
        raise Halt(
            f"entry {step.seq} gives up on {record.client_order_id}, and {listed}, so the broker "
            "had it"
        )
    asked, after = step.view.reads[record.read].at, lost_from(order.intent)
    if asked < after:
        raise Halt(
            f"entry {step.seq} gives up on {record.client_order_id} on the list entry "
            f"{record.read} names, asked for at {asked.isoformat()}, before {after.isoformat()}, "
            "when the order could still arrive"
        )
    step.order("lost", order, state)


def _fill(step: Step, record: FillEntry) -> None:
    seq, view, fill = step.seq, step.view, record.fill
    _require_read(step, record.read)
    repeat = view.repeats(fill)
    if repeat is Repeat.HELD:
        # A repeat changes nothing. One of a dispute that is past a fill's bounds
        # halted before it came here.
        return
    if repeat is Repeat.DIFFERS:
        raise Halt(
            f"entry {seq}'s fill {fill.fill_id} holds {_said(fill)}, and the one applied holds "
            f"{_said(view.fills[fill.fill_id])}"
        )
    if view._kept("fill", fill.fill_id):
        raise Halt(f"entry {seq}'s fill {fill.fill_id} is one the journal keeps as unmatched")
    if (why := _unowned(view, fill)) is not None:
        raise Halt(f"entry {seq}'s {why}")
    order = view.acknowledged(fill.broker_order_id)
    assert order is not None
    intent, name = order.intent, order.intent.client_order_id
    filled = exact_total(f"the shares filled of {name}", (order.filled, fill.qty))
    move = Move.LAST_FILL if filled == intent.qty else Move.PART_FILL
    state = moved(seq, name, move, order.state)
    suite = intent.strategy == SUITE
    # A suite order's fill moves the suite's own cash and position, which no strategy's book holds.
    was = view._suite_cash if suite else view._cash
    held = dict(view._suite if suite else view._positions.get(intent.strategy, {}))
    cash = _taken(f"entry {seq}", fill, was, held)
    _storable(f"entry {seq}", f"what is left of {name}", _left(intent, filled))
    if suite:
        step.change(_suite_cash=cash, _suite=MappingProxyType(held))
    else:
        _booked(step, intent.strategy, cash, held)
    step.add(view._shared.fills, fill.fill_id, fill)
    step.order("fill", order, state, filled=filled)


def _taken(what: str, fill: Fill, cash: Decimal, held: dict[InstrumentId, Decimal]) -> Decimal:
    """The cash after a fill at its own quantity and price, with its shares moved in `held`.

    `what` names, for a halt, what moves the book.
    """
    paid = exact_product(f"the cost of the fill {fill.fill_id}", fill.qty, fill.price)
    left = exact_total("the cash", (cash, paid.copy_negate()))
    where = f"the position in {fill.instrument}"
    shares = exact_total(where, (held.get(fill.instrument, _ZERO), fill.qty))
    _storable(what, "the cash", left)
    _storable(what, where, shares)
    if shares == 0:
        held.pop(fill.instrument, None)
    else:
        held[fill.instrument] = shares
    return left


def _storable(mover: str, what: str, value: Decimal) -> None:
    try:
        from_received(value)
    except CodecError as error:
        raise Halt(f"{mover} leaves {what} where no record holds it: {error}") from None


def _booked(step: Step, strategy: str, cash: Decimal, held: dict[InstrumentId, Decimal]) -> None:
    """Leave the book with `cash`, and with one strategy's positions as `held`."""
    positions = {**step.view._positions, strategy: MappingProxyType(held)}
    if not held:
        del positions[strategy]
    step.change(_cash=cash, _positions=MappingProxyType(positions))


def _outside_fill(step: Step, record: OutsideFillEntry) -> None:
    """Move one strategy's book by fills a person confirmed, each at what the broker gave.

    `taken_in` says which fills no book takes, so an entry copied from an
    earlier one, or a second person's of the same fills, is stored by no writer
    and halts every reader. The switch-off is one no later `strategy_on` ended,
    so the strategy stays off until a person switches it on.
    """
    seq, view = step.seq, step.view
    off = view.persons.get(record.off)
    if not isinstance(off, StrategyOffEntry) or off.strategy != record.strategy:
        raise Halt(
            f"entry {seq} names entry {record.off} as the switch-off of {record.strategy}, which "
            "is no strategy_off of it before this entry"
        )
    if on := [
        n
        for n, one in view.persons.items()
        if n > record.off
        and isinstance(one, StrategyOnEntry)
        and (one.strategy, one.off, one.stored_at) == (off.strategy, off.off, off.stored_at)
    ]:
        raise Halt(
            f"entry {seq} names the switch-off of {record.strategy} at entry {record.off}, which "
            f"entry {on[0]} ended"
        )
    cash, held, fills = taken_in(view, record.strategy, record.entries, f"entry {seq}")
    _booked(step, record.strategy, cash, held)
    for fill in fills:
        step.add(view._shared.fills, fill.fill_id, fill)
    step.add(view._shared.outside_fills, seq, OutsideFill(seq, record, fills))


def stamped(names: Iterable[str | None]) -> dict[str, str]:
    """Each of `names` that is a client order id the platform writes, with the strategy it names.

    An id names its strategy whether or not the journal holds the order. A
    person's own order carries an id of another form, or none.
    """
    found: dict[str, str] = {}
    for name in names:
        try:
            strategy, _, _ = read_order_id(name or "")
        except Halt:
            continue
        assert name is not None
        found[name] = strategy
    return found


def taken_in(
    view: View,
    strategy: str,
    entries: tuple[int, ...],
    what: str,
    listed: Mapping[str, Mapping[str, str]] | None = None,
) -> tuple[Decimal, dict[InstrumentId, Decimal], tuple[Fill, ...]]:
    """The cash, `strategy`'s positions and the fills once the fills at `entries` are in its book.

    It halts on a fill no book takes, with `what` naming what brings the fills
    in. The fold asks it of an `outside_fill`, and `ithildin fill confirm` asks
    it before it writes one, so the two refuse the same fills. `listed` is what
    the command alone can add, which `ithildin fill confirm` reads from the
    store: by the broker's id, the ids `View.senders` cannot find.

    1. An entry that keeps no unmatched fill.
    2. A fill already in a book, by its id.
    3. A fill of a contract-suite order, whose shares are no strategy's.
    4. A fill of an order that any id in `View.senders` or `listed` says another
       strategy sent, whose fill it is.
    5. A fill of an order that has not ended, since nothing would then end it.
    6. A fill past a `fill` entry's own bounds, since it moves a book the same way.
    """
    kept = {one.seq: one for one in view.unmatched if one.kind == "fill"}
    cash, held = view._cash, dict(view._positions.get(strategy, {}))
    fills: list[Fill] = []
    for number in entries:
        one = kept.get(number)
        if one is None:
            raise Halt(f"{what} brings in entry {number}, which keeps no unmatched fill before it")
        fill = one.held
        assert isinstance(fill, Fill)
        if fill.fill_id in view.fills or any(fill.fill_id == f.fill_id for f in fills):
            raise Halt(
                f"{what} brings in the fill {fill.fill_id} at entry {number}, which a book "
                "already holds"
            )
        more = (listed or {}).get(fill.broker_order_id, {})
        for name, sender in {**view.senders(fill.broker_order_id), **more}.items():
            if sender == SUITE:
                raise Halt(
                    f"{what} brings in entry {number}, a fill of a contract-suite order, whose "
                    "shares are no strategy's"
                )
            if sender != strategy:
                raise Halt(
                    f"{what} brings in entry {number}, a fill of the order {name}, which {sender} "
                    f"sent, so it is not {strategy}'s"
                )
            if name in view.live:
                raise Halt(
                    f"{what} brings in entry {number}, a fill of the order {name}, which has not "
                    "ended"
                )
        # The read stands in for the entry's own, which its fold already checked.
        for past in past_bounds(FillEntry(fill, 1)):
            raise Halt(f"{what} brings in entry {number}, which no book takes: {past}")
        if not shows_instrument(fill.instrument):
            raise Halt(f"{what} brings in entry {number}, in {named(fill.instrument)}")
        cash = _taken(what, fill, cash, held)
        fills.append(fill)
    return cash, held, tuple(fills)


def _disputed_fill(step: Step, record: DisputedFillEntry) -> None:
    seq, view, fill = step.seq, step.view, record.fill
    _require_read(step, record.read)
    first = view.fills.get(fill.fill_id)
    if first is None:
        raise Halt(f"entry {seq} disputes the fill {fill.fill_id}, which no entry applied")
    if _same(fill, first):
        raise Halt(f"entry {seq} disputes the fill {fill.fill_id} with the content it has")
    if held := [dispute.seq for dispute in view.disputes if _same(fill, dispute.fill)]:
        raise Halt(
            f"entry {seq} disputes the fill {fill.fill_id} with the content entry {held[0]} holds"
        )
    step.change(disputes=(*view.disputes, Dispute(seq, fill)))


def _unowned(view: View, fill: Fill) -> str | None:
    """Why a fill cannot be applied to any order the journal sent, from `the fill`, or `None`.

    A fill past its kind's own bounds, such as one for zero shares, is refused
    by `entries.past_bounds`, which `record_of` runs before the fold.
    """
    what = f"fill {broker_id_shown(fill.fill_id)}"
    order = view.acknowledged(fill.broker_order_id)
    if order is None:
        return (
            f"{what} is of the broker's order {broker_id_shown(fill.broker_order_id)}, which no "
            "order was acknowledged under"
        )
    intent, name = order.intent, order.intent.client_order_id
    if (Move.PART_FILL, order.state) not in MOVES:
        return f"{what} is of the order {name}, which is {order.state.value}"
    if fill.client_order_id not in (None, name):
        return f"{what} names another client order id than {name}, which its broker's order is"
    if fill.instrument != intent.instrument:
        return f"{what} is in {named(fill.instrument)}, and {name} is in {intent.instrument}"
    if (fill.qty > 0) != (intent.qty > 0):
        return f"{what} of {fill.qty} is not on {name}'s side"
    filled = exact_total(f"the shares filled of {name}", (order.filled, fill.qty))
    if filled.copy_abs() > intent.qty.copy_abs():
        return f"{what} takes {name} to {filled} filled of {intent.qty}"
    return None


def _outside(step: Step, record: OutsideRecordEntry) -> None:
    seq, view, kept = step.seq, step.view, record.record
    name = kept.record_id
    _require_read(step, record.read)
    if held := [one.seq for one in view.unmatched if (one.kind, one.name) == ("record", name)]:
        raise Halt(
            f"entry {seq} applies the record {name}, which entry {held[0]} keeps as unmatched"
        )
    first = view.records.get(name)
    if first is not None:
        if _alike(kept, first, _RECORD):
            # A repeat changes nothing.
            return
        raise Halt(
            f"entry {seq}'s record {name} holds {_record_said(kept)}, and the one applied holds "
            f"{_record_said(first)}"
        )
    cash = exact_total("the cash", (view._cash, kept.amount))
    try:
        from_received(cash)
    except CodecError as error:
        raise Halt(f"entry {seq} leaves the cash where no record holds it: {error}") from None
    step.change(_cash=cash)
    step.add(view._shared.records, name, kept)


def _unmatched(
    step: Step,
    read: int,
    kind: str,
    name: str,
    held: BrokerRecord | Fill | BrokerOrder,
    reason: str,
) -> None:
    """Keep what no book takes, after the checks that it was not one a book already took."""
    seq, view = step.seq, step.view
    _require_read(step, read)
    fields = {"record": _RECORD, "fill": _CONTENT, "order": _ORDER}[kind]
    applied = {"record": view.records, "fill": view.fills}.get(kind, {}).get(name)
    if kind == "fill" and applied is not None:
        raise Halt(f"entry {seq} keeps the fill {name} as unmatched, which an entry applied")
    if applied is not None and _alike(held, applied, fields):
        raise Halt(f"entry {seq} keeps the {kind} {name} as unmatched with the content applied")
    if kind == "order" and view.acknowledged(name) is not None:
        raise Halt(f"entry {seq} keeps the order {name} as unmatched, which an ack mapped")
    if same := [
        one.seq
        for one in view.unmatched
        if (one.kind, one.name) == (kind, name) and _alike(held, one.held, fields)
    ]:
        raise Halt(f"entry {seq} keeps the {kind} {name} with the content entry {same[0]} holds")
    step.change(unmatched=(*view.unmatched, Unmatched(seq, kind, name, held, reason)))


def _held(one: Unmatched, why: str | None) -> str:
    return (
        f"entry {one.seq} keeps an unmatched {one.kind}, which holds the account until a person "
        f"releases it: {one.reason}{_nothing_released(why)}"
    )


def _nothing_released(why: str | None) -> str:
    return f", and its clear released nothing: {why}" if why else ""


def _waiting(one: OutsideFill, why: str | None) -> str:
    numbers = ", ".join(map(str, one.entry.entries))
    return (
        f"entry {one.seq} brings the fills at {numbers} into {one.entry.strategy}'s book, and "
        f"holds the account until the owner's confirmation of it is read: "
        f"{why or 'it has not been read since the entry was stored'}"
    )


def _alike(one: object, other: object, fields: tuple[str, ...]) -> bool:
    return all(getattr(one, name) == getattr(other, name) for name in fields)


def _record_said(record: BrokerRecord) -> str:
    on = "" if record.instrument is None else f" on {named(record.instrument)}"
    return f"{record.amount} as a {record.kind.value}{on}, dated {record.at.isoformat()}"


def _require_read(step: Step, read: int) -> None:
    if read not in step.view.reads:
        raise Halt(f"entry {step.seq} names entry {read}, which is no read before it")


def _left(intent: OrderIntent, filled: Decimal) -> Decimal:
    name = intent.client_order_id
    return exact_total(f"what is left of {name}", (intent.qty, filled.copy_negate()))


def _same(one: Fill, other: Fill) -> bool:
    return all(getattr(one, name) == getattr(other, name) for name in _CONTENT)


def _said(fill: Fill) -> str:
    return (
        f"{fill.qty} of {named(fill.instrument)} at {fill.price} on the order "
        f"{fill.broker_order_id}, filled {fill.at.isoformat()}"
    )
