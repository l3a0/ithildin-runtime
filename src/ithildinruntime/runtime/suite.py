"""A contract-suite run the owner starts by hand on paper, and what it measures of the broker.

docs/what-a-person-runs.md's `### Send paper's first order` gives the owner's
steps, and design.md's `### Orders the platform did not send` why a run's
orders belong to no strategy.
The owner runs it inside execution's container, through a Session Manager
session on paper's VM, so it acts as execution's user with the one credential
that reads the broker key. It runs detached, so a session that drops neither
stops it nor loses what it found:

    sudo docker exec -d ithildin-execution-1 python -m ithildinruntime.runtime.suite buy
    sudo docker exec -d ithildin-execution-1 python -m ithildinruntime.runtime.suite sell
    sudo docker exec ithildin-execution-1 python -m ithildinruntime.runtime.suite pages
    sudo docker exec ithildin-execution-1 python -m ithildinruntime.runtime.suite \\
        release <run> <reason>

1. **`buy`** sends one market-on-close order for one share of GLD and cancels
   it. It waits for the session's first decision made after it starts, since
   only a decision's files hold a quote and the V the gate checks against, and
   only a decision that recent holds a quote young enough for the gate, and
   sends at once, before close−16. It looks the order up until the broker lists it,
   cancels it at close−13, looks it up until the cancel settles or
   `CANCEL_LIMIT` and a minute pass, and times a full order list five times.
   Where a step raises after the send, it cancels the order at once and ends
   with no record of its end, so the owner releases it.
2. **`sell`** sends a market-on-close sale of every share an earlier run's
   fill left, the same way, and never cancels it.
3. **`pages`**, after the session's read after the close, reads the
   account's orders and activities with pages of `--page` rows, 1 unless
   given, and once with whole pages, and compares the rows. A list counts only
   where both its reads are whole and either read holds more rows than one
   small page, or where its rows already show a difference. A difference holds
   whatever else the read says: an id that either read holds twice, or rows a
   read cut short kept that are not the first rows of the other read. The
   second can also be a row booked between the two reads, and its line says
   so. Otherwise a read cut short, by the call's deadline, its size limit or
   the run's own request budget, leaves its list unmeasured and fails the
   step. The list's line then names how many rows each read kept and a
   `--page` of at most 100 to rerun with. It names none where the whole read
   was cut short, since the list's length is then unknown, or where the list
   holds one row or none, which no page measures.
4. **`release`** ends a run that left no record of its end, once each of its
   orders is settled. It looks each order a crash left unsettled up, through
   `OrderPath.settle`, which sends nothing, and journals the end once however
   often it runs.

Each order goes through `OrderPath`, so the risk gate checks it, the journal
holds it before it is sent, and the account's lease covers each send and
cancel. A run's orders are held to the hard caps alone, under the stress record
of the deployment's strategy that trades GLD. The run refuses to start on any
account but paper's, while any of paper's strategies is on, while an earlier
run has no record of its end, by close−40, and once its sending step's
time has passed. It
reads each strategy's switch again just before its order. A cancel is never
refused for its time, since nothing stops a cancel.

Each step's record is a blob under `runs/paper/<the session's run>/<the run's
start>/execution/suite/`, where execution's role may already create blobs, and
the run writes it as it goes. A line names the step and the time, and never a
word of the broker's or the key, since the broker's answers stay in the stored
records. It ends 0 where every step held, 1 where one failed once the run had
started, a record could not be stored or the broker refused the cancel, and
2 where it could not start, as `runtime/drill.py` does.
"""

from __future__ import annotations

import argparse
import secrets
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from ithildinruntime.core import Mode, read_records
from ithildinruntime.execution.account import Account
from ithildinruntime.execution.suite import CANCEL_AT, FAILED, SEND_BY, START_AFTER, UNRUN, Suite
from ithildinruntime.risk import Gate

__all__ = ["CANCEL_AT", "SEND_BY", "START_AFTER", "Suite", "main"]


def _quiet() -> None:
    """No report: the run's own records say what it did."""


def main(argv: Sequence[str] | None = None, *, out: Any = None) -> int:
    """Run one step of a contract-suite run in execution's container, and return its exit code."""
    out = out or sys.stdout
    parser = argparse.ArgumentParser(prog="python -m ithildinruntime.runtime.suite")
    steps = parser.add_subparsers(dest="step", required=True)
    steps.add_parser("buy")
    steps.add_parser("sell")
    pages = steps.add_parser("pages")
    pages.add_argument("--page", type=int, default=1)
    release = steps.add_parser("release")
    release.add_argument("run", type=int)
    release.add_argument("reason")
    given = parser.parse_args(argv)
    try:
        suite, servers = _built(out)
    except Exception as error:
        print(f"unrun: {type(error).__name__}: {error}", file=out)
        return UNRUN
    if servers is not None:
        servers.start()
        servers.wait(5.0)
    try:
        if given.step == "pages":
            return suite.pages(given.page)
        if given.step == "release":
            return suite.release(given.run, given.reason)
        return suite.order(given.step)
    except Exception as error:
        # A detached step's traceback reaches no one, so the line says what stopped it.
        print(f"failed: {type(error).__name__}: {error}", file=out)
        return FAILED
    finally:
        if servers is not None:
            servers.stop()


def _built(out: Any) -> tuple[Suite, Any]:
    """The run as execution's worker would be built in this container, and its time servers."""
    import threading
    import time

    from ithildinruntime.core.budget import SUITE, Budget, Share
    from ithildinruntime.execution.alarms import BUDGET_NEAR, RATE_LIMITED

    from .entry import RETRY, parts_for
    from .execution_worker import paper_brokers
    from .settings import read_settings

    settings = read_settings()
    # It halts where nothing says what the account runs, or its bundle is refused.
    parts = parts_for(settings, "execution", threading.Event())
    if parts.unloaded is not None:
        # Every step refuses naming the file, as each did before execution served the switch
        # with no stage table. `order` would otherwise refuse because no strategy trades GLD.
        raise parts.unloaded
    worker = parts.worker
    clock = parts.clock
    if clock is None or parts.key is None or worker.mode is not Mode.PAPER:
        raise ValueError(f"a contract-suite run is the paper account's, not {worker.mode}'s")
    # No `matched`, so no age is read here. Every strategy is switched off for the run, and its
    # orders are no strategy's, so neither check the record's age speaks for judges them.
    account = Account(
        store=worker.store,
        storage=worker.storage,
        account=worker.account,
        writer=secrets.token_hex(16),
        gate=Gate(read_records(worker.stress_moves)),
        clock=clock,
        alerts=worker.alerts,
        retry=RETRY,
        pause=worker.pause,
        measured=parts.measured,
        run=worker.run,
        mode=worker.mode,
    )

    def alarm(alarm: Any) -> None:
        account.alarm(alarm, _quiet)

    key = parts.key
    # The run's own share of the account's requests, in one bucket its cancels draw on too.
    budget = Budget(
        clock,
        Share(SUITE, 0),
        process="the contract-suite run",
        pause=time.sleep,
        alarm=alarm,
        near=BUDGET_NEAR,
        refused=RATE_LIMITED,
    )
    suite = Suite(
        mode=worker.mode,
        account=account,
        brokers=paper_brokers(worker.account, clock, key, alarm, budget=budget),
        paged=lambda page: paper_brokers(worker.account, clock, key, alarm, page, budget=budget)(
            datetime.now(UTC)
        ),
        storage=worker.storage,
        clock=clock,
        sleep=time.sleep,
        deployment=worker.deployment,
        run=worker.run,
        strategies=worker.table.strategies,
        out=out,
    )
    return suite, parts.servers


if __name__ == "__main__":
    sys.exit(main())
