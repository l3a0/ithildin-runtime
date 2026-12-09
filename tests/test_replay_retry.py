"""A send stage's lookups of an order it sent, replayed, for #580.

The replay compares the plan's orders, each verdict and each stage's halt, and
never an order's state or its lookups. So a run whose order settled on a later
lookup reads `matched`, and one whose lookups all ran out stores a send halt the
replay cannot explain, and reads `differs`. The run decides an hour before the
close, so its first order's window for lookups is open. Its clock stands still
and its pause does nothing, as the replay's do, so only the cap on tries ends
the lookups, and a `Late` fault of at most that many calls settles.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from ithildinruntime.core import SEND_STAGE, Snapshot, order_id, result_key
from ithildinruntime.execution.brokers.faults import Faults, Late
from ithildinruntime.execution.retrying import TRIES
from ithildinruntime.monitoring import Compared
from tests.support.replaying import Replaying
from tests.support.replication import LOOKBACK, cut
from tests.support.trading import DEPLOYMENT, RUN

# Far enough ahead of the close that the cancel cutoff less its margin is still ahead.
BEFORE = timedelta(minutes=60)
STRATEGY = "chan_bollinger"


def replaying(every_session: Snapshot, root: Path, calls: int) -> tuple[Replaying, datetime]:
    """Test 1's first decision, an hour before the close, its first order `calls` calls late."""
    first = Replaying(every_session, root / "plain").made.first
    at = cut(every_session, first, LOOKBACK).decision_at - BEFORE
    faults = Faults(orders={order_id(STRATEGY, at, 1): Late(calls)})
    made = Replaying(every_session, root, faults=faults)
    assert made.decide(0, before=BEFORE) == at
    return made, at


@pytest.mark.parametrize("calls", [1, TRIES])
def test_an_order_settled_on_a_later_lookup_replays_as_matched(
    every_session: Snapshot, tmp_path: Path, calls: int
) -> None:
    made, at = replaying(every_session, tmp_path, calls)
    sent = made.made.storage.read_result(result_key(DEPLOYMENT, RUN, at, SEND_STAGE), at)
    assert sent is not None and sent.halt is None
    # One list read per try, and the lookup by the broker's id of the order it found.
    assert sum("/lookup-" in ref.key for ref in sent.outputs) == calls + 1
    (one,) = made.compare(at).decisions
    assert one.end is Compared.MATCHED, one.why


def test_an_order_whose_lookups_ran_out_replays_as_differs(
    every_session: Snapshot, tmp_path: Path
) -> None:
    made, at = replaying(every_session, tmp_path, TRIES + 1)
    sent = made.made.storage.read_result(result_key(DEPLOYMENT, RUN, at, SEND_STAGE), at)
    assert sent is not None and sent.halt is not None
    assert "No lookup settled it by" in sent.halt.reason
    (one,) = made.compare(at).decisions
    assert one.end is Compared.DIFFERS, one.why
