"""Execution refuses new orders while the match and retiring check's record is stale (#915).

`execution/matched.py` reads the newest `MatchRecord`'s time, and `Controls` asks it
before the plan, before the gate and before the broker call. One exactly
`MATCH_BOUND` old is fresh. Nothing is stored, so orders go again with a new record.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import pytest

from ithildinruntime.core import MATCH_BOUND, MatchRecord, StoreUnavailable, StrategyEnd
from ithildinruntime.execution.alarms import MATCH_STALE
from ithildinruntime.execution.matched import MatchAge
from ithildinruntime.runtime import entry
from tests.support.send_world import CHAN, SendWorld
from tests.support.sim_world import FULL, GLD, USO, close_of

CLOSES = {GLD: {FULL: 100}, USO: {FULL: 20}}
PAIR = {CHAN: {GLD: 3, USO: -5}}
STEP = timedelta(minutes=1)


@dataclass
class Records:
    """The newest match record, as the store would give it, counting each read."""

    ran_at: datetime | None
    error: Exception | None = None
    asked: list[date] = field(default_factory=list)

    def __call__(self, day: date) -> MatchRecord | None:
        self.asked.append(day)
        if self.error is not None:
            raise self.error
        if self.ran_at is None:
            return None
        return MatchRecord(1, "shadow", "2026-12-01", 1, 0, 0, "nothing", self.ran_at)


def _world(records: Records) -> SendWorld:
    made = SendWorld(CLOSES, matched=records)
    made.ready(close_of(FULL), PAIR)
    return made


def _stale(made: SendWorld) -> list[str]:
    return [a.reason for a in made.alarms.alarms if a.cause.startswith(MATCH_STALE.cause)]


@pytest.mark.parametrize(
    ("age", "goes"),
    [(MATCH_BOUND - STEP, True), (MATCH_BOUND + STEP, False), (None, False)],
    ids=["inside", "past", "none stored"],
)
def test_an_order_goes_only_while_the_record_is_fresh(age: timedelta | None, goes: bool) -> None:
    records = Records(None)
    made = _world(records)
    records.ran_at = None if age is None else made.clock.now() - age
    result = made.send_attempt()
    outcome = made.outcome(result)
    ((line,),) = (outcome.strategies,)
    assert (len(made.submits()), len(_stale(made))) == ((2, 0) if goes else (0, 1))
    if not goes:
        # The decision's stored result says why, and nothing holds the next decision.
        assert line.end is StrategyEnd.OFF and "the retiring check" in line.reason
        assert not [k for k in made.store.blobs if "/halts/" in k or k.endswith("off.json")]


def test_a_record_goes_stale_between_the_plan_and_the_first_order() -> None:
    records = Records(None)
    made = _world(records)
    # Fresh by a minute at the plan, and two minutes later no longer.
    records.ran_at = made.clock.now() - MATCH_BOUND + STEP
    planned = made.clock.now()

    def before(number: int, op: str, key: str) -> None:
        if op == "create" and key.startswith("journal/") and made.kinds()[-1:] == ["decision"]:
            made.clock.at = planned + 2 * STEP

    made.store.before = before
    outcome = made.outcome(made.send_attempt())
    assert outcome.strategies[0].end is StrategyEnd.PARTLY_SENT
    assert made.submits() == [] and set(made.states().values()) == {"Abandoned"}


class _Clock:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def now(self) -> datetime:
        return self.at


def _tries(call):  # type: ignore[no-untyped-def]
    return call()


def test_the_bound_is_met_exactly_and_the_store_is_read_only_past_it() -> None:
    ran = datetime(2026, 12, 1, 15, 0, tzinfo=close_of(FULL).tzinfo)
    records, clock, paged = Records(ran), _Clock(ran), []
    age = MatchAge(records, clock, paged.append)  # type: ignore[arg-type]
    assert age.stale(_tries) is None and len(records.asked) == 1  # type: ignore[arg-type]
    clock.at = ran + MATCH_BOUND
    assert age.stale(_tries) is None and len(records.asked) == 1  # type: ignore[arg-type]
    clock.at += timedelta(microseconds=1)
    for _ in range(3):
        assert "30 minutes ago" in (age.stale(_tries) or "")  # type: ignore[arg-type]
    # One page for each time it goes stale, however many orders it refuses.
    assert len(records.asked) == 4 and len(paged) == 1
    records.ran_at = clock.at
    assert age.stale(_tries) is None  # type: ignore[arg-type]
    clock.at += MATCH_BOUND + STEP
    assert age.stale(_tries) is not None and len(paged) == 2  # type: ignore[arg-type]


@pytest.mark.parametrize("error", [StoreUnavailable("k", "503"), ValueError("no record")])
def test_a_record_that_cannot_be_read_halts_the_decision(error: Exception) -> None:
    records = Records(None, error)
    made = _world(records)
    result = made.send_attempt()
    assert result.halt is not None and "match record unreadable" in result.halt.reason
    assert made.submits() == []


class _Built(Exception):
    pass


@pytest.mark.parametrize("measured", [True, False], ids=["a real run", "a backtest"])
def test_the_entry_point_hands_execution_the_record_of_its_deployment(
    tmp_path, monkeypatch, measured: bool
) -> None:
    from ithildinruntime.adapters import HistoryClock
    from ithildinruntime.core import Mode, Plan
    from tests.test_entry_points import DEPLOYMENT, Run

    run = Run(tmp_path, tmp_path / "lake")
    plan = Plan(1, DEPLOYMENT, "2026-11-26", Mode.SHADOW, "r", (), ())
    monkeypatch.setattr(entry, "wait_for_plan", lambda worker: plan)
    asked: list[tuple] = []
    monkeypatch.setattr(entry, "newest_match", lambda *given: asked.append(given))
    seen: dict = {}

    def build(**given: object) -> None:
        seen.update(given)
        raise _Built

    monkeypatch.setattr(entry, "ExecutionWorker", build)
    worker = run.worker("execution")
    with pytest.raises(_Built):
        entry.run_execution(
            worker, clock=HistoryClock(readings=None), measured=measured, servers=None
        )
    if not measured:
        assert seen["matched"] is None
        return
    day = date(2026, 11, 25)
    seen["matched"](day)
    assert asked == [(worker.store, worker.deployment, worker.mode, day)]
