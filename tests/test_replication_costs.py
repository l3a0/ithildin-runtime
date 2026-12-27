"""Test 1's sessions traded once more with the costs `chan_bollinger.toml` tracks, for #912.

`tests/test_replication.py` runs the strategy with every cost at zero and pins a
digest of its orders. This run changes the cost terms alone, so the same digest
here shows that no order rests on them. A stage that starts to weigh a cost
breaks it, and the change that adds the stage says what moves.

It is a file of its own, after test 1's in the order pytest runs them, so the
`replication` job builds one run at a time and `tests/test_printout.py`'s bounds
hold for both.
"""

from __future__ import annotations

import pytest

from ithildinruntime.core import STRATEGIES, load_strategies
from tests.support.printout import printout_later
from tests.support.replication import REPLICATION
from tests.support.trading import NAME, Traded, table_of, trade
from tests.test_replication import ORDERS, orders_of

pytestmark = [pytest.mark.replication, REPLICATION]


@pytest.fixture(scope="module")
def traded_at_cost(request: pytest.FixtureRequest, tmp_path_factory) -> Traded:
    """Test 1's run over the file as it is tracked, which takes minutes as test 1's does."""
    printout_later(request.config)
    every_session = request.getfixturevalue("every_session")
    table = table_of(*load_strategies(STRATEGIES, [NAME]))
    return trade(every_session, tmp_path_factory.mktemp("at-cost"), table=table)


def test_the_tracked_costs_change_no_order_of_test_1(traded_at_cost) -> None:
    assert len(traded_at_cost.decided) == 1461
    assert orders_of(traded_at_cost) == ORDERS
