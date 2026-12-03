"""`ithildin account open`: a shadow account's opening, in its journal and its simulated broker.

An empty journal must never read as an account that holds nothing, so a person
opens shadow's account once, before its first session, as
docs/what-a-person-runs.md's `### Set up the shadow environment` says.

1. It calls `runtime.execution_worker.open_simulated`, the one function a
   backtest opens its account through too, at the command's own UTC time. So
   recover never asks for fills before the opening, and the supervisor's hold
   walks back no further than its session.
2. It refuses an account whose mode builds no simulated broker. Paper takes its
   opening from its broker's cash (#153), and the account table names no live
   account.
3. It runs no release check. Every release reads `opening`, and
   `release_check.check` refuses each kind `core.READERS` does not name, which
   lists only the kinds a person alone writes.
4. Run again with the same cash it is done, and it finishes an opening a kill
   cut between the broker's half and the journal's. With other cash it is
   refused, naming the cash entry 1 holds, and nothing is written.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal

from ithildinruntime.core import Account, BlobMissing, Halt, Mode, sim_account_key
from ithildinruntime.journal import Journal
from ithildinruntime.runtime.execution_worker import open_simulated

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
    store, name = made.store, place.name
    head = Journal(store, name).head()
    try:
        store.get(sim_account_key(name, 1))
        simulated = True
    except BlobMissing:
        simulated = False
    try:
        open_simulated(place.mode, store, name, cash, made.now())
    except Halt as halt:
        raise Refused(halt.reason) from None
    if head is not None and simulated:
        say(
            f"{name} is already open with {cash} of cash, in its journal's entry 1 and its "
            "simulated broker's call 1, so nothing was written"
        )
    else:
        say(
            f"{name} is open with {cash} of cash, in its journal's entry 1 and its simulated "
            "broker's call 1"
        )
