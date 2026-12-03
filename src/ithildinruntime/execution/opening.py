"""Opening an account: the journal's `opening` entry and the broker's own first record, together.

An empty journal must never read as an account that holds nothing, so an
account's first entry says its cash and that it is flat, and nothing but this
function writes it. A backtest's starting code calls it with the simulated
broker's class, which `runtime/opening.py` hands it as a `Simulator`, so this
module imports no broker. On shadow a person opens the account with
`ithildin account open`, which calls it the same way. Paper takes its opening from
its broker's cash (#153).

The cash goes to both halves in one call, and the call is safe to repeat. Cash
is compared by value in both halves, so `100000` and `100000.00` are one opening.
It returns whether the account was already open in both halves, so nothing was
written.

It first refuses an account where one half has gone past its opening and the
other holds nothing, because that half's record was lost rather than never
written, and a new opening would read as a flat account beside a record that is
not. A journal past its entry 1 with no broker call 1, and a broker's log
holding any call after its call 1 beside an empty journal, are both refused,
and nothing is written.

1. A journal whose `opening` holds this cash is opened, and the broker's half is
   called again, which finishes an opening a kill cut between its two writes,
   or writes a broker's half that was lost.
2. A journal whose `opening` holds other cash, or whose first entry is no
   opening, is refused, and nothing is written.
3. An empty journal has the broker's half written first, which refuses other
   cash on its own, and then the `opening` entry.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Protocol

from ithildinruntime.core import BlobStore, Halt
from ithildinruntime.journal import Journal, NumberTaken, OpeningEntry

__all__ = ["Simulator", "open_account"]


class Simulator(Protocol):
    """What an opening asks of a simulated broker, which `runtime/opening.py` hands it."""

    @staticmethod
    def open(store: BlobStore, account: str, cash: Decimal) -> bool:
        """Write the log's call 1 with `cash`, and say whether it wrote it."""
        ...

    @staticmethod
    def holds(store: BlobStore, account: str, number: int) -> bool:
        """Whether the log holds its call `number`."""
        ...

    @staticmethod
    def past_opening(store: BlobStore, account: str) -> bool:
        """Whether the log holds any call after its call 1."""
        ...


def open_account(
    store: BlobStore,
    simulator: type[Simulator],
    account: str,
    cash: Decimal,
    at: datetime,
    writer: str,
) -> bool:
    """Write account `account`'s opening with `cash` in the journal and at the broker, at `at`.

    `writer` is drawn for this call, as a `Journal` that records needs.
    `simulator` writes and reads the broker's half. The result is true when
    both halves were already there, so nothing was written.
    """
    journal = Journal(store, account, writer)
    head = journal.head()
    if head is not None and head.seq > 1 and not simulator.holds(store, account, 1):
        _lost(account, "journal", "simulated broker")
    if head is None and simulator.past_opening(store, account):
        _lost(account, "simulated broker", "journal")
    if head is not None:
        _same(journal, account, cash)
        return not simulator.open(store, account, cash)
    simulator.open(store, account, cash)
    try:
        journal.record(journal.view(), OpeningEntry(account, cash), at)
    except NumberTaken:
        # Another call opened it between the view and the append.
        _same(journal, account, cash)
    return False


def _lost(account: str, half: str, others: str) -> None:
    raise Halt(
        f"the {half} of {account} has gone past its opening while its {others} holds nothing, "
        f"so the {others}'s record is lost rather than never written, and a new opening would "
        "read as a flat account. Nothing was written. Tell the owner. On shadow the bucket "
        "keeps either half from deletion, so the way out is another account, as "
        "docs/what-a-person-runs.md's `ithildin account open` says, and a backtest starts "
        "again from an empty folder"
    )


def _same(journal: Journal, account: str, cash: Decimal) -> None:
    """Halt unless the journal's entry 1 opens the account flat with `cash`.

    The journal's fold halts on an entry 1 that is no opening, so `view` raises
    that halt here before any cash is compared.
    """
    book = journal.view(through=1).book
    if book.cash != cash or book.positions_by_strategy:
        raise Halt(
            f"the journal of {account}'s entry 1 opens it with {book.cash} of cash, not {cash}, "
            "so it is not opened again"
        )
