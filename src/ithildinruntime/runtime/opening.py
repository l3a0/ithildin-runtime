"""The opening of a backtest's or shadow's account, in its journal and its simulated broker.

`execution` imports no broker, so the opening that writes both halves lives
here, where `runtime` puts the two together. A backtest's harness and
`ithildin account open` both call `open_simulated`, so a backtest and shadow
open an account the same way.

It is a box of its own in docs/architecture/05-building-blocks.md's import
rule, so the `ithildin` tool can reach it without reaching the execution
worker. The import test admits only `execution.opening` and the simulated
broker of the two boxes it reaches, so nothing on the order path: no send, no
kill switch and no risk gate.

`execution.opening` refuses an account where one half has gone past its
opening and the other holds nothing, so a backtest and shadow both meet that
refusal.
"""

from __future__ import annotations

import secrets
from datetime import datetime
from decimal import Decimal

from ithildinruntime.adapters import FolderStore
from ithildinruntime.core import BlobStore, Halt, Mode
from ithildinruntime.execution.brokers.simulated import SimulatedBroker
from ithildinruntime.execution.opening import open_account

__all__ = ["open_simulated"]


def open_simulated(
    mode: Mode | str, store: BlobStore, account: str, cash: Decimal, at: datetime
) -> bool:
    """Open a backtest's or shadow's account with `cash`, and say whether it was already open.

    For a backtest, `at` is the close of the session before its first decision,
    and the store must be a folder, where everything the account stores can be
    deleted. For shadow, `ithildin account open` calls it with the command's own
    UTC time, over shadow's bucket. Paper and live halt, since paper takes its
    opening from its broker's cash (#153) and nothing here reaches live.
    """
    try:
        known = Mode(mode)
    except ValueError:
        known = None
    if known not in (Mode.BACKTEST, Mode.SHADOW):
        raise Halt(
            "an account is opened here only for a backtest or shadow, which trade through the "
            f"simulated broker, and the mode is {mode}"
        )
    if known is Mode.BACKTEST and not isinstance(store, FolderStore):
        raise Halt("a backtest's account is opened only over a folder")
    return open_account(
        store, SimulatedBroker.open, SimulatedBroker.holds, account, cash, at, secrets.token_hex(16)
    )
