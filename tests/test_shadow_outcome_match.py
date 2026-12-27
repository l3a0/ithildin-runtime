"""The outcome match over a market-on-close order shadow's simulated broker holds working.

#207's test 1.6. The simulated broker fills a market-on-close order only at the
first call after the close that reads a price. On shadow that is the evening
step after marketlake's sweep, which `tests/test_after_sweep.py` covers, or the
next decision's recover where that step's last try found no close, which this
file covers. So 30 minutes past the close the order is still working. The match
keeps it in flight until 30 minutes past the next session's close, by the
owner's ruling of 2026-12-03, and judges it once the next recover has filled it. An order the
broker still holds then is unmatched, as in every mode.

Each test runs the match through its own start: a record of the run before
names the position just before the decision, as a supervisor started earlier
in the session would have left it.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

from ithildinruntime.core import (
    PORTFOLIO_STAGE,
    RUN_RECORD_FORMAT,
    TARGET_OUTPUT,
    BrokerState,
    MatchRecord,
    Mode,
    OrderState,
    TargetPortfolio,
    encode,
    match_key,
    run_part,
)
from ithildinruntime.journal import DecisionEntry
from ithildinruntime.runtime.supervisor.deadline import IN_FLIGHT_AFTER_CLOSE
from ithildinruntime.runtime.supervisor.match import Match
from ithildinruntime.runtime.supervisor.retiring import NOTHING
from tests.support import gates
from tests.support.send_world import no_costs, strategy
from tests.support.sim_world import ACCOUNT, DEPLOYMENT, FULL, GLD, TABLE, SimWorld, after, close_of

NEXT = after(FULL)
DAYS = [TABLE.before(TABLE.before(FULL).day).day, TABLE.before(FULL).day, FULL, NEXT]


class _Targets(SimWorld):
    """A world whose decisions name portfolio's target file, as execution's do."""

    def _record(self, record: object) -> int:
        if isinstance(record, DecisionEntry):
            target = TargetPortfolio(record.decision_at, gates.CHAN, {GLD: Decimal(1)})
            ref = self._file(
                record.decision_at, PORTFOLIO_STAGE, TARGET_OUTPUT, TargetPortfolio, target
            )
            record = replace(record, inputs={**record.inputs, "targets": ref})
        return super()._record(record)


def _traded() -> tuple[_Targets, int]:
    """A shadow world whose order on close went out on FULL, and the decision's number."""
    world = _Targets({GLD: dict.fromkeys(DAYS, 100)})
    (state,) = world.day(FULL, [(5, GLD)], early=20)
    assert state is OrderState.ACKNOWLEDGED
    (decided,) = world.view().decisions
    # The run before names the position just before the decision, so the match starts there.
    before = TABLE.before(FULL).day
    ran = close_of(before)
    made = MatchRecord(
        RUN_RECORD_FORMAT,
        DEPLOYMENT,
        run_part(Mode.SHADOW, before, before),
        decided - 1,
        0,
        0,
        NOTHING,
        ran,
    )
    world.store.put(match_key(DEPLOYMENT, made.run, ran), encode(made))
    return world, decided


def _match(world: _Targets, raised: list[str], today) -> Match:
    return Match(
        store=world.store,  # type: ignore[arg-type]
        storage=world.storage(),
        mode=Mode.SHADOW,
        deployment=DEPLOYMENT,
        account=ACCOUNT,
        run=world.run,
        today=today,
        sessions=TABLE,
        now=lambda: world.clock.at,
        alarm=lambda kind, reason, scope="": raised.append(reason),
        strategies=(strategy(),),
        costs=no_costs,
    )


def _at(world: _Targets, when: datetime) -> None:
    world.clock.at = when


def test_a_working_order_on_close_waits_for_the_next_recover_and_then_matches() -> None:
    world, decided = _traded()
    raised: list[str] = []
    # Thirty minutes past the close the simulator still holds it, since no call read the close.
    _at(world, close_of(FULL) + IN_FLIGHT_AFTER_CLOSE)
    (held,) = world.path().open_orders().orders
    assert held.state is BrokerState.WORKING
    match = _match(world, raised, FULL)
    match.run()
    assert (raised, match.through) == ([], decided - 1)
    # The next decision's recover reads the close and fills it.
    world.day(NEXT, [], early=20)
    (order,) = world.view().orders.values()
    assert order.state is OrderState.FILLED
    _at(world, close_of(NEXT) + IN_FLIGHT_AFTER_CLOSE)
    match = _match(world, raised, NEXT)
    match.run()
    assert raised == []
    assert match.through is not None and match.through >= decided


def test_a_working_order_on_close_still_open_at_the_next_close_is_unmatched() -> None:
    world, decided = _traded()
    raised: list[str] = []
    # The next decision runs no recover, so the order stays working past the next close too.
    world.day(NEXT, [], early=20, recover=False)
    _at(world, close_of(NEXT) + IN_FLIGHT_AFTER_CLOSE - timedelta(microseconds=1))
    _match(world, raised, NEXT).run()
    assert raised == []
    _at(world, close_of(NEXT) + IN_FLIGHT_AFTER_CLOSE)
    _match(world, raised, NEXT).run()
    assert len(raised) == 1 and "is Acknowledged" in raised[0], raised
