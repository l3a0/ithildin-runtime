"""Readers that must see a contract-suite run's share of the account, for #542.

A contract-suite run's orders carry `core.SUITE` where a strategy's name goes,
and `View.book` leaves them out while `View.account_book` adds them. Each case
here shows one reader that must take the whole account's view, or must pass over
a suite run's own entry, by a result that only that choice gives. Every id,
price and quantity is made up.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.core import SUITE, OrderIntent, off_switch_key, order_id
from ithildinruntime.execution.brokers.faults import CancelFault, Faults
from ithildinruntime.journal import Journal, SuiteEndEntry, SuiteEntry
from tests.support.journals import AT, CHAN, GLD, add, route
from tests.support.send_world import CHAN as SENT_CHAN
from tests.support.send_world import SendWorld
from tests.support.sim_world import ACCOUNT, FULL, USO, after, close_of
from tests.test_send_quotes import older
from tests.test_suite_run import ID, MOC, _suite_entry, bought, decided
from tests.test_suite_run import world as suite_world
from tests.test_supervisor import DEPLOYMENT, TODAY, YESTERDAY, World

# The supervisor's hold after an unclean stop


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path / "store")


def _suite_share_at_an_unclean_stop(world: World) -> OrderIntent:
    """Yesterday's run stored no stop, with a suite run's order of 2 GLD half filled."""
    world.opened()
    started = AT + timedelta(seconds=4)
    order = OrderIntent(order_id(SUITE, started, 1), SUITE, GLD, Decimal(2), *MOC)
    run = add(
        world.journal,
        SuiteEntry(DEPLOYMENT, YESTERDAY.isoformat(), started, 3, (order,), CHAN),
    )
    for record in route("PartlyFilled", order, decided=run, broker="bk-9"):
        add(world.journal, record)
    world.ran(stopped=False)
    world.results()
    return order


def test_the_unclean_holds_page_names_no_suite_runs_share(world: World) -> None:
    """#745: the page names no position, the suite's included, and sends a person to the broker."""
    order = _suite_share_at_an_unclean_stop(world)
    view = world.journal.view()
    # Only the whole account's book shows the share.
    assert SUITE not in view.book.positions_by_strategy
    world.supervisor().run(TODAY)
    (alarm,) = world.alarms()
    assert "ended uncleanly" in alarm
    assert "GLD" not in alarm and "+1" not in alarm and order.client_order_id not in alarm
    assert "Compare each position and working order at the broker's site" in alarm


def test_a_suite_runs_working_order_holds_no_strategy_named_suite(world: World) -> None:
    order = _suite_share_at_an_unclean_stop(world)
    world.supervisor().run(TODAY)
    (pause,) = world.pauses()
    assert pause.strategies == (CHAN,)
    assert world.held(CHAN) and world.held(SUITE) == []
    (alarm,) = world.alarms()
    assert f"so {CHAN} stays held" in alarm
    assert order.client_order_id not in alarm and "bk-9" not in alarm


# The send stage's check that recover's book still stands


def test_a_suite_end_a_person_journals_after_recover_halts_no_send() -> None:
    """A release of a run with no end may land between recover's book and the send's read."""
    made = suite_world()
    decided(made)
    run = made._record(_suite_entry(made))
    assert not made.view().suite_ends
    made.ready(close_of(after(FULL)) - timedelta(minutes=20))
    releaser = Journal(made.store, ACCOUNT, "c" * 32)
    end = SuiteEndEntry(run, True, "the run's order was never sent")
    releaser.record(releaser.view(), end, made.clock.now())
    assert made.view().suite_ends == {run: made.view().through.seq}
    result = made.send_stage()
    assert result.halt is None, result.halt.reason


# The send stage's check that each quote its plan's gate marks lasts the plan


def test_a_suite_runs_share_whose_quote_would_not_last_halts_the_plan() -> None:
    """The suite holds GLD and the strategy orders USO alone, so only the account's book has GLD.

    GLD's quote passes at the decision and runs out three seconds past it, inside the
    five-second margin of the plan's one order. The gate marks GLD for the USO order,
    since the whole account holds it, so a check of the strategies' book would send USO.
    """
    made: SendWorld = suite_world(Faults(cancels={ID: CancelFault.REFUSE}))
    assert bought(made) == 1
    day = after(FULL)
    at = close_of(day) - timedelta(minutes=20)
    older(made, GLD, timedelta(seconds=27))
    del made.store.blobs[off_switch_key(ACCOUNT, SENT_CHAN)]
    made.ready(at, {SENT_CHAN: {GLD: 0, USO: -5}})
    made.clock.at = at
    view = made.view()
    assert view.account_book.positions_by_strategy[SUITE] == {GLD: Decimal(1)}
    assert not any(GLD in held for held in view.book.positions_by_strategy.values())
    result = made.send_attempt()
    assert result.halt is not None
    reason = result.halt.reason
    assert "a quote would not last its plan" in reason
    assert "GLD's quote cannot be read" in reason and "USO's quote" not in reason
    after_view = made.view()
    planned = after_view.decisions[after_view.decided[at]].orders
    assert [o.instrument for o in planned] == [USO]
    assert planned[0].client_order_id not in made.submits()
