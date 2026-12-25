"""Each strategy's positions, and the initial risk of each, from one account's journal alone.

docs/design.md's `### A result is measured against the risk it took, and size
answers to what the owner can bear` gives the rule, in its rule 1, and
docs/architecture/05-building-blocks.md's `##### A position's initial risk
comes from the journal alone` says how this module reads it. In short:

- The entries are folded with the journal's own fold, and a position's legs
  are read from the book each view gives, as the gate reads them. So an entry
  the fold refuses halts this read with the fold's reason, and so does what
  halts the book: a journal with no entry, a fill in dispute or an entry kept
  as unmatched that the release test has not released, and an `outside_fill`
  the owner's blob does not confirm. While a strategy
  with a position open holds no share, an order of it that has not ended, in a
  state outside `NOT_SENT` and `WORKING`, halts it too.
- A strategy is flat when it holds no share and has no order working or in
  doubt. A position opens at the `sending` entry of an order of a flat
  strategy, or at the `outside_fill` that brings a fill into one, and closes
  at the first entry after which the strategy is flat.
- Every order whose `sending` falls inside a position counts, with the worst
  loss its verdict journaled, whatever came after its sending. Initial risk is
  the largest of those figures, and missing where any one is not finite and
  positive. It is missing too where an `outside_fill` opened the position,
  because no verdict judged what it took on.
- A contract-suite run's orders belong to no strategy, so none opens or
  counts in a position.
- A position's result before cost is the cash its counted orders' fills and
  the fills an `outside_fill` brought into it moved, each fill's shares at its
  price, a sale adding. Fees are left out, since the
  journal carries no fee on a fill, and the daily report reads the result over
  initial risk as its R multiple.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import NamedTuple

from ithildinruntime.core import SUITE, Halt, JournalEntry, exact_product, exact_total

from .book import View, after
from .chain import Journal
from .entries import OutsideFillEntry, SendingEntry, VerdictEntry, record_of
from .orders import NOT_SENT, OPEN

__all__ = ["WORKING", "Counted", "Position", "positions", "result_before_cost"]

# An order in one of these is with the broker, or may be, so it keeps its strategy off flat.
# An order in `NOT_SENT` has no `sending`, so nothing of it can have left.
WORKING = OPEN - NOT_SENT


class Counted(NamedTuple):
    """One order a position counts: its client order id, its `sending` entry's number and its
    verdict's worst loss."""

    client_order_id: str
    sent: int
    worst_loss: Decimal


@dataclass(frozen=True)
class Position:
    """One strategy's position in one account, from flat to flat.

    - `opened` is the number of the `sending` or `outside_fill` entry that took
      the strategy off flat, and `closed` that of the entry after which it was
      flat again, or `None` while it is still open.
    - `counted` holds each order sent inside it, in the order they were sent.
      It can be empty where an `outside_fill` opened the position.
    """

    account: str
    strategy: str
    opened: int
    closed: int | None
    counted: tuple[Counted, ...]

    @property
    def opened_outside(self) -> bool:
        """Whether an `outside_fill` took the strategy off flat, rather than its first order."""
        return not self.counted or self.counted[0].sent != self.opened

    @property
    def initial_risk(self) -> Decimal | None:
        """The largest worst loss counted, or `None` where any one is not finite and positive.

        It is `None` too where an `outside_fill` opened the position, whatever
        orders followed, because no verdict judged that fill's worst loss.
        """
        if self.opened_outside:
            return None
        figures = [one.worst_loss for one in self.counted]
        if any(not figure.is_finite() or figure <= 0 for figure in figures):
            return None
        return max(figures)


def positions(
    journal: Journal, entries: Iterable[tuple[JournalEntry, str]] | None = None
) -> tuple[Position, ...]:
    """Every position the journal holds, in the order they opened, or a halt.

    `entries` is one read of it from the first entry that halts as
    `Journal.read_hashed` does, for a caller that shares the read, and a read of
    its own otherwise.

    It reads the journal's entries, checked as `Journal.read` checks them, and
    the release test's answers the newest view holds. It halts where the fold
    halts and where the book of the newest view halts, which an empty journal,
    a fill in dispute or an unmatched entry the test has not released, and an
    `outside_fill` the owner's blob does not confirm do,
    since a position read past them could close where the record does not say
    it did. While a strategy with a position open holds no share, an order of
    it that has not ended, in a state outside `NOT_SENT` and `WORKING`, halts
    it too.
    """
    # The reading through no entry, which every reading of this journal folds from, with the
    # answers the newest view holds, so an unmatched entry or a fill in dispute a person released
    # stops halting each view after it. A fill an `outside_fill` brings in later stops halting the
    # views between the two as well. That entry's own answer still halts each view from it on, and
    # the last book below reads without this, so a read that ends between the two halts there.
    newest = journal.view()
    between = dict.fromkeys(newest.brought_in)
    view = journal.view(through=0).releasing({**newest.releases, **between})
    figures: dict[str, Decimal] = {}
    held: dict[str, Position] = {}
    found: list[Position] = []
    for entry, digest in journal.read_hashed() if entries is None else entries:
        view = after(view, entry).keep(digest)
        record = record_of(entry)
        if isinstance(record, VerdictEntry) and record.verdict.approved:
            # An approval always names a strategy, so it always carries a finite worst loss.
            assert record.verdict.worst_loss is not None
            figures[record.client_order_id] = record.verdict.worst_loss
        elif isinstance(record, SendingEntry) and (
            view.orders[record.client_order_id].intent.strategy != SUITE
        ):
            name = record.client_order_id
            strategy = view.orders[name].intent.strategy
            one = Counted(name, entry.seq, figures[name])
            was = held.get(strategy)
            if was is None:
                held[strategy] = Position(view.account, strategy, entry.seq, None, (one,))
            else:
                held[strategy] = Position(
                    was.account, strategy, was.opened, None, (*was.counted, one)
                )
        elif isinstance(record, OutsideFillEntry) and record.strategy not in held:
            # It opens a position even where its own fills net to flat, so their result is counted.
            held[record.strategy] = Position(view.account, record.strategy, entry.seq, None, ())
        for strategy, position in list(held.items()):
            if _flat(view, strategy, entry.seq):
                del held[strategy]
                found.append(
                    Position(
                        position.account, strategy, position.opened, entry.seq, position.counted
                    )
                )
    # The newest view's book halts on each dispute and each unmatched entry the release test did not
    # release, and each confirmation it could not read that the read passed, and on a journal that
    # holds no entry.
    view.releasing(newest.releases).book  # noqa: B018
    found.extend(held.values())
    return tuple(sorted(found, key=lambda position: position.opened))


def result_before_cost(view: View, position: Position) -> Decimal:
    """The cash a position's fills moved, a sale adding and fees left out.

    They are the fills of its counted orders, and those each `outside_fill` of
    its strategy brought in from its opening to its close. `view` is a view of
    the journal through the position's close or later, so it holds every one.
    An order with no broker's id has no fill.
    """
    names = {one.client_order_id for one in position.counted}
    ids = {
        order.broker_order_id
        for name, order in view.orders.items()
        if name in names and order.broker_order_id is not None
    }
    last = view.through.seq if position.closed is None else position.closed
    fills = [fill for fill in view.order_fills if fill.broker_order_id in ids]
    for seq, one in view.outside_fills.items():
        if one.entry.strategy == position.strategy and position.opened <= seq <= last:
            fills += one.fills
    moves = [exact_product("a fill's cash", -fill.qty, fill.price) for fill in fills]
    return exact_total("the result before cost", (Decimal(0), *moves))


def _flat(view: View, strategy: str, seq: int) -> bool:
    """Whether a strategy holds no share and has no order working or in doubt, after entry `seq`."""
    shares = view.book.positions_by_strategy.get(strategy, {})
    if any(qty != 0 for qty in shares.values()):
        return False
    for order in view.live.values():
        if order.intent.strategy != strategy or order.state in NOT_SENT:
            continue
        if order.state not in WORKING:
            raise Halt(
                f"journal {view.account}: after entry {seq} the order "
                f"{order.intent.client_order_id} is {order.state.value}, which the reading of "
                "initial risk does not read"
            )
        return False
    return True
