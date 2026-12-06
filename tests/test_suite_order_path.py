"""How `OrderPath` finds, checks and sends a contract-suite run's order, on the simulated broker.

Each case tells apart a choice the path makes for a suite order from a near
neighbour that reads the wrong entry or the wrong time. Every order goes
through `OrderPath` and its gate. The simulated broker's own rule for a suite
order's prices is asked directly, since the journal's fold refuses each suite
run that would reach it, so no order of those can be sent.
"""

from __future__ import annotations

import io
import re
from dataclasses import replace
from datetime import timedelta

import pytest

from ithildinruntime.core import (
    DATA_STAGE,
    RECOVER_STAGE,
    SNAPSHOT_OUTPUT,
    SUITE,
    VALUATION_OUTPUT,
    BlobRef,
    DecisionResult,
    Halt,
    OrderState,
    OutputFile,
    Snapshot,
    Valuation,
    decode,
    decode_output,
    encode,
    encode_output,
    order_id,
    output_key,
    result_key,
    sha256_of,
)
from tests.support.send_world import SendWorld
from tests.support.sim_world import DEPLOYMENT, FULL, GLD, after, close_of
from tests.test_suite_run import DECIDED, ID, STARTED, _suite_entry, decided, suite, world

# A second run of the same session, started after the first was journaled.
LATER = STARTED + timedelta(seconds=5)
LATER_ID = order_id(SUITE, LATER, 1)


def _two_runs(made: SendWorld) -> None:
    """Two suite runs of one session, each journaled on the session's decision."""
    decided(made)
    made._record(_suite_entry(made))
    made._record(_suite_entry(made, at=LATER))
    assert [e.started_at for e in made.view().suites.values()] == [STARTED, LATER]


def test_the_first_runs_order_is_found_in_its_own_run_and_not_the_newest() -> None:
    made = world()
    _two_runs(made)
    made.clock.at = LATER + timedelta(seconds=1)
    broker = made.broker()
    sent: list[object] = []
    submit = broker.submit

    def recorded(intent):
        sent.append(intent)
        return submit(intent)

    broker.submit = recorded  # type: ignore[method-assign]
    assert made.path(broker).send(ID) is OrderState.ACKNOWLEDGED
    view = made.view()
    first = next(n for n, e in view.suites.items() if e.started_at == STARTED)
    assert view.orders[ID].decision == first
    # The broker receives the order as the journal's `intent` holds it.
    assert sent == [view.orders[ID].intent] and made.submits() == [ID]


@pytest.mark.parametrize("name", [SNAPSHOT_OUTPUT, VALUATION_OUTPUT])
def test_a_suite_order_halts_on_a_file_that_is_not_the_one_its_decision_names(name: str) -> None:
    made = world()
    decided(made)
    _relisted(made, name)
    made.clock.at = STARTED
    out = io.StringIO()
    assert suite(made, out=out).order("buy") == 1
    said = out.getvalue()
    assert "the send halted: " in said and f"and the {name} stored is" in said
    assert made.view().orders[ID].state is OrderState.ABANDONED and made.submits() == []


def _relisted(made: SendWorld, name: str) -> None:
    """Another file of the decision, stored whole and listed by its stage's result as its own.

    The store's own checks pass, so only the `decision` entry's SHA-256 tells it apart.
    """
    stage, kind = {
        SNAPSHOT_OUTPUT: (DATA_STAGE, Snapshot),
        VALUATION_OUTPUT: (RECOVER_STAGE, Valuation),
    }[name]
    key = output_key(DEPLOYMENT, made.run, DECIDED, stage, name)
    result = result_key(DEPLOYMENT, made.run, DECIDED, stage)
    stored = decode_output(made.store.blobs[key], kind)
    (entry,) = stored.entries
    if isinstance(entry, Snapshot):
        # GLD's newest close doubled, which still reads as a valid bar of its session.
        *older, newest = entry.bars[GLD]["1d"]
        doubled = replace(newest, high=newest.high * 2, close=newest.close * 2)
        other: object = replace(entry, bars={**entry.bars, GLD: {"1d": (*older, doubled)}})
    else:
        other = replace(entry, replayed_through=entry.replayed_through + 1)
    data = encode_output(kind, OutputFile(stored.header, (other,), False))
    made.store.put(key, data)
    held = decode(made.store.blobs[result], DecisionResult)
    outputs = tuple(BlobRef(key, sha256_of(data)) if r.key == key else r for r in held.outputs)
    made.store.put(result, encode(replace(held, outputs=outputs)))


def test_a_decision_between_the_runs_decision_and_its_start_stops_its_order() -> None:
    # The run's start is after its decision's time, so a later decision timed between the two
    # is later than the decision whose quote and V the order reads, and not later than the start.
    made = world()
    decided(made)
    made._record(_suite_entry(made))
    ((_, decision),) = made.view().decisions.items()
    between = DECIDED + timedelta(seconds=2)
    assert decision.decision_at < between < STARTED
    made._record(replace(decision, decision_at=between, orders=()))
    made.clock.at = STARTED + timedelta(seconds=1)
    with pytest.raises(
        Halt, match=re.escape(f"and the journal holds a later one at {between.isoformat()}")
    ):
        made.path().send(ID)
    assert made.submits() == [] and ID not in made.view().orders


@pytest.mark.parametrize(
    ("at", "of"),
    [
        (DECIDED, True),
        (DECIDED + timedelta(seconds=1), True),
        (DECIDED - timedelta(seconds=1), False),
        (close_of(after(FULL)) - timedelta(minutes=30), False),
    ],
    ids=["at-the-decision", "after-it", "a-second-before", "next-session"],
)
def test_the_simulated_broker_takes_a_suite_order_of_its_decisions_session_from_its_time(
    at, of: bool
) -> None:
    made = world()
    decided(made)
    broker = made.broker()
    assert broker._prices.decision_at == DECIDED
    assert broker._of_these_prices(order_id(SUITE, at, 1)) is of
