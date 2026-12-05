"""`ithildin account open`: an account's opening, before its first session.

An empty journal must never read as an account that holds nothing, so a person
opens each account once, before its first session, as
docs/what-a-person-runs.md's `### Set up the shadow environment` and
`### Set up the paper environment` say.

Shadow opens in its journal and its simulated broker. Paper opens in its
journal alone, with the cash the owner reads from Alpaca's dashboard, since
the laptop cannot read Alpaca's key. Execution's first recover is paper's
broker half: it reads Alpaca's cash, positions and open orders, and holds the
account on any difference from a flat account with that cash.

1. It calls `runtime.opening.open_simulated`, the one function a backtest
   opens its account through too, at the command's own UTC time. So
   recover never asks for fills before the opening, and the supervisor's hold
   walks back no further than its session.
2. Paper calls `runtime.opening.open_paper` instead, which writes the
   journal's `opening` alone, and the account table names no live account.
3. It runs no release check. Every release reads `opening`, and
   `release_check.check` refuses each kind `core.READERS` does not name, which
   lists only the kinds a person alone writes.
4. `open_simulated` refuses an account where one half has gone past its
   opening while the other holds nothing, since that half's record was lost
   rather than never written, and a new opening would read as a flat account.
   Nothing is written, and the refusal says to tell the owner, since a record
   the bucket keeps from deletion is gone.
5. Run again with the same cash it is done, and it finishes an opening a kill
   cut between the broker's half and the journal's. Cash is compared by value,
   so `100000.00` is the same cash as `100000`. With other cash it is refused,
   naming the cash entry 1 holds, and nothing is written.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal

from ithildinruntime.core import Account, Halt, Mode
from ithildinruntime.runtime.opening import open_paper, open_simulated

from .clears import Tools
from .release_check import Refused

__all__ = ["account_open"]


def account_open(made: Tools, place: Account, cash: Decimal, say: Callable[[str], None]) -> None:
    """Open `place` with `cash`, or say it is already open with that cash."""
    name = place.name
    if place.mode is Mode.PAPER:
        try:
            already = open_paper(place.mode, made.store, name, cash, made.now())
        except Halt as halt:
            raise Refused(halt.reason) from None
        if already:
            say(
                f"{name} is already open with {cash} of cash in its journal's entry 1, so "
                "nothing was written"
            )
        else:
            say(
                f"{name} is open with {cash} of cash in its journal's entry 1. Execution's next "
                "recover reads Alpaca's account and holds it if Alpaca shows other cash, a "
                "position or an open order"
            )
        return
    if place.mode is not Mode.SHADOW:
        raise Refused(f"{place.name} is a {place.mode} account, which this command does not open")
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
