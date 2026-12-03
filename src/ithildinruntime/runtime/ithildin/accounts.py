"""`ithildin account open`: a shadow account's opening, in its journal and its simulated broker.

An empty journal must never read as an account that holds nothing, so a person
opens shadow's account once, before its first session, as
docs/what-a-person-runs.md's `### Set up the shadow environment` says.

1. It calls `runtime.opening.open_simulated`, the one function a backtest
   opens its account through too, at the command's own UTC time. So
   recover never asks for fills before the opening, and the supervisor's hold
   walks back no further than its session.
2. It refuses an account whose mode builds no simulated broker. Paper takes its
   opening from its broker's cash (#153), and the account table names no live
   account.
3. It runs no release check. Every release reads `opening`, and
   `release_check.check` refuses each kind `core.READERS` does not name, which
   lists only the kinds a person alone writes.
4. It refuses an account whose journal holds more than its opening while the
   simulated broker holds no call, since that log was lost rather than never
   written, and a new call 1 would read as a flat account under a journal
   that holds positions. Nothing is written, and the owner decides.
5. Run again with the same cash it is done, and it finishes an opening a kill
   cut between the broker's half and the journal's. Cash is compared by value,
   so `100000.00` is the same cash as `100000`. With other cash it is refused,
   naming the cash entry 1 holds, and nothing is written.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal

from ithildinruntime.core import Account, BlobMissing, Halt, Mode, sim_account_key
from ithildinruntime.journal import Journal
from ithildinruntime.runtime.opening import open_simulated

from .clears import Tools
from .release_check import Refused

__all__ = ["account_open"]


def account_open(made: Tools, place: Account, cash: Decimal, say: Callable[[str], None]) -> None:
    """Open `place` with `cash`, or say it is already open with that cash."""
    if place.mode is not Mode.SHADOW:
        raise Refused(
            f"{place.name} is a {place.mode} account, whose broker is no simulated one, so this "
            "command does not open it. Paper takes its opening from its broker's cash (#153)"
        )
    name = place.name
    head = Journal(made.store, name).head()
    if head is not None and head.seq > 1 and not _called(made, name):
        raise Refused(
            f"the journal of {name} holds {head.seq} entries while its simulated broker holds no "
            "call, so the broker's log is lost rather than never written, and a new opening "
            "would read as a flat account. Nothing was written. Tell the owner"
        )
    try:
        already = open_simulated(place.mode, made.store, name, cash, made.now())
    except Halt as halt:
        raise Refused(halt.reason) from None
    if already:
        say(
            f"{name} is already open with {cash} of cash, in its journal's entry 1 and its "
            "simulated broker's call 1, so nothing was written"
        )
    else:
        say(
            f"{name} is open with {cash} of cash, in its journal's entry 1 and its simulated "
            "broker's call 1"
        )


def _called(made: Tools, name: str) -> bool:
    """Whether the simulated broker of account `name` holds its call 1."""
    try:
        made.store.get(sim_account_key(name, 1))
    except BlobMissing:
        return False
    return True
