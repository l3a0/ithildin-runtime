"""Opening an account: the journal's `opening` entry and the broker's own first record, together.

An empty journal must never read as an account that holds nothing, so an
account's first entry says its cash and that it is flat, and nothing but this
function writes it. A backtest's starting code calls it with the simulated
broker's own opening, which `runtime/opening.py` hands it, so this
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
not. A journal past its entry 1 with no broker call 1, and a broker's log past
its call 1 with an empty journal, are both refused, and nothing is written.

1. A journal whose `opening` holds this cash is opened, and the broker's half is
   called again, which finishes an opening a kill cut between its two writes,
   or writes a broker's half that was lost.
2. A journal whose `opening` holds other cash, or whose first entry is no
   opening, is refused, and nothing is written.
3. An empty journal has the broker's half written first, which refuses other
   cash on its own, and then the `opening` entry.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from decimal import Decimal

from ithildinruntime.core import BlobStore, Halt
from ithildinruntime.journal import Journal, NumberTaken, OpeningEntry

__all__ = ["open_account"]


def open_account(
    store: BlobStore,
    open_simulator: Callable[[BlobStore, str, Decimal], bool],
    simulator_holds: Callable[[BlobStore, str, int], bool],
    account: str,
    cash: Decimal,
    at: datetime,
    writer: str,
) -> bool:
    """Write account `account`'s opening with `cash` in the journal and at the broker, at `at`.

    `writer` is drawn for this call, as a `Journal` that records needs.
    `open_simulator` says whether it wrote the broker's half, and
    `simulator_holds` whether the broker's log holds a call by its number. The
    result is true when both halves were already there, so nothing was written.
    """
    journal = Journal(store, account, writer)
    head = journal.head()
    if head is not None and head.seq > 1 and not simulator_holds(store, account, 1):
        _lost(account, "journal", "simulated broker")
    if head is None and simulator_holds(store, account, 2):
        _lost(account, "simulated broker", "journal")
    if head is not None:
        _same(journal, account, cash)
        return not open_simulator(store, account, cash)
    open_simulator(store, account, cash)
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
        "read as a flat account. Nothing was written. A lost record is not opened again: trade "
        "on another account, which needs its own row in `core.ACCOUNTS` and its own grant under "
        "`sim/`"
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
