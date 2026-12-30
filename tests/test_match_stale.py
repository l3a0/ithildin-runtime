"""Execution refuses new orders while the match and retiring check's record is stale (#915).

`execution/matched.py` reads the newest `MatchRecord`'s time, and `Controls` asks it
before the plan, before the gate and before the broker call. One exactly
`MATCH_BOUND` old is fresh. Nothing is stored, so orders go again with a new record, or,
after one stamped ahead, once this clock reaches its stamp.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

import pytest

from ithildinruntime.core import (
    MATCH_BOUND,
    MatchRecord,
    Mode,
    StoreUnavailable,
    StrategyEnd,
    encode,
    match_key,
    newest_match,
)
from ithildinruntime.core.storage import STORE_OUTAGE
from ithildinruntime.execution import matched
from ithildinruntime.execution.alarms import MATCH_STALE
from ithildinruntime.execution.matched import PLAN_MARGIN, MatchAge
from ithildinruntime.runtime import entry
from tests.support.journals import Memory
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
    [
        (timedelta(minutes=25), True),
        # Fresh now, and not for as long as the plan's orders may take to go.
        (timedelta(minutes=25) + STEP, False),
        (timedelta(minutes=30) + STEP, False),
        # Stamped ahead of this clock, by as much as two clocks may differ and by more.
        (timedelta(minutes=-1), True),
        (timedelta(minutes=-1) - STEP, False),
        (None, False),
    ],
    ids=["inside", "inside the margin", "past", "just ahead", "ahead", "none stored"],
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
        stopped = "Find why its supervisor stopped" in _stale(made)[0]
        assert stopped is (age is None or age > timedelta(0))
        # The decision's stored result says why, and nothing holds the next decision.
        assert line.end is StrategyEnd.OFF and "the retiring check" in line.reason
        assert not [k for k in made.store.blobs if "/halts/" in k or k.endswith("off.json")]


def test_a_record_goes_stale_between_the_plan_and_the_first_order() -> None:
    records = Records(None)
    made = _world(records)
    # Fresh for the margin at the plan, and a minute past it no longer.
    records.ran_at = made.clock.now() - timedelta(minutes=25)
    planned = made.clock.now()

    def before(number: int, op: str, key: str) -> None:
        if op == "create" and key.startswith("journal/") and made.kinds()[-1:] == ["decision"]:
            made.clock.at = planned + timedelta(minutes=5) + STEP

    made.store.before = before
    outcome = made.outcome(made.send_attempt())
    assert outcome.strategies[0].end is StrategyEnd.PARTLY_SENT
    assert made.submits() == [] and set(made.states().values()) == {"Abandoned"}


def test_a_record_that_goes_stale_after_the_gate_stops_the_broker_call(monkeypatch) -> None:
    records = Records(None)
    made = _world(records)
    records.ran_at = made.clock.now() - STEP

    def before(number: int, op: str, key: str) -> None:
        # The bound shrinks once the gate has answered, so the clock need not pass the cutoff.
        if op == "create" and key.startswith("journal/") and made.kinds()[-1:] == ["verdict"]:
            monkeypatch.setattr(matched, "MATCH_BOUND", timedelta(0))

    made.store.before = before
    made.send_attempt()
    assert "verdict" in made.kinds() and made.submits() == []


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
    clock.at = ran + timedelta(minutes=30)
    assert age.stale(_tries) is None and len(records.asked) == 1  # type: ignore[arg-type]
    clock.at += timedelta(microseconds=1)
    for _ in range(3):
        assert "30 minutes ago" in (age.stale(_tries) or "")  # type: ignore[arg-type]
    # One page for each time it goes stale, however many orders it refuses.
    assert len(records.asked) == 4 and len(paged) == 1
    assert "Find why its supervisor stopped" in paged[0].reason
    # Past the bound a close waits too, so the page excepts none.
    assert "sends a new order. " in paged[0].reason
    records.ran_at = clock.at
    assert age.stale(_tries) is None  # type: ignore[arg-type]
    clock.at += MATCH_BOUND + STEP
    assert age.stale(_tries) is not None and len(paged) == 2  # type: ignore[arg-type]
    records.ran_at = clock.at + timedelta(hours=1)
    assert "still to come" in (age.stale(_tries) or "")  # type: ignore[arg-type]
    assert (
        len(paged) == 3 and "clock and the supervisor's agree and pass that time" in paged[2].reason
    )
    # A clock set back leaves the record already read ahead of it.
    records.ran_at = clock.at
    assert age.stale(_tries) is None  # type: ignore[arg-type]
    clock.at -= timedelta(hours=1)
    assert age.stale(_tries) is not None  # type: ignore[arg-type]


def test_a_record_stamped_ahead_stops_orders_until_its_stamp_whatever_comes_between() -> None:
    store, ran = Memory(), datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
    ahead, run = ran + timedelta(hours=3), "2026-12-01"
    for at in (ahead, ran, ran + timedelta(hours=1)):
        made = MatchRecord(1, "shadow", run, 1, 0, 0, "nothing", at)
        store.create(match_key("shadow", run, at), encode(made), "")
    clock, paged = _Clock(ran), []
    age = MatchAge(
        lambda day: newest_match(store, "shadow", Mode.SHADOW, day),
        clock,  # type: ignore[arg-type]
        paged.append,
    )
    whys = []
    for minutes in (0, 60, 178, 179, 210, 211):
        clock.at = ran + timedelta(minutes=minutes)
        whys.append(age.stale(_tries))  # type: ignore[arg-type]
    assert all("still to come" in str(why) for why in whys[:3])
    assert whys[3:5] == [None, None] and "30 minutes ago" in str(whys[5])
    # One page for the record, at the start, though it stops orders twice.
    (page,) = paged
    assert "clock and the supervisor's agree and pass that time" in page.reason


def test_the_next_sessions_record_replaces_one_stamped_ahead() -> None:
    store, today = Memory(), datetime(2026, 12, 2, 15, 0, tzinfo=UTC)
    for run, at in (("2026-12-01", today + timedelta(hours=2)), ("2026-12-02", today)):
        made = MatchRecord(1, "shadow", run, 1, 0, 0, "nothing", at)
        store.create(match_key("shadow", run, at), encode(made), "")
    found = newest_match(store, "shadow", Mode.SHADOW, today.date())
    assert found is not None and found.run == "2026-12-02"


def test_one_stale_record_pages_once_though_the_plan_asks_more_of_it_than_the_order_does() -> None:
    ran = datetime(2026, 12, 1, 15, 0, tzinfo=close_of(FULL).tzinfo)
    records, clock, paged = Records(ran), _Clock(ran + MATCH_BOUND - STEP), []
    age = MatchAge(records, clock, paged.append)  # type: ignore[arg-type]
    for _ in range(2):
        assert age.stale(_tries, PLAN_MARGIN) is not None  # type: ignore[arg-type]
        assert age.stale(_tries) is None  # type: ignore[arg-type]
    (page,) = paged
    close = "sends a new order but one of a close after a broker's own trade, which goes while"
    assert close in page.reason


@pytest.mark.parametrize(
    ("error", "outage"), [(StoreUnavailable("k", "503"), True), (ValueError("no record"), False)]
)
def test_a_record_that_cannot_be_read_halts_the_decision(error: Exception, outage: bool) -> None:
    records = Records(None, error)
    made = _world(records)
    result = made.send_attempt()
    assert result.halt is not None and "match record unreadable" in result.halt.reason
    assert made.submits() == []
    # A store that did not answer pages as an outage, and a record that is none does not.
    assert any(a.cause.startswith(STORE_OUTAGE.cause) for a in made.alarms.alarms) is outage


def test_the_real_execution_worker_holds_a_strategy_off_on_a_stale_record(
    every_session, tmp_path
) -> None:
    """`SendWorld` builds an `Account` itself, so this goes through `ExecutionWorker`."""
    from tests.support.trading import trade

    old = MatchRecord(1, "d", "r", 1, 0, 0, "nothing", datetime(2000, 1, 1, tzinfo=UTC))
    made = trade(every_session, tmp_path, stop=lambda n: n >= 1, matched=lambda day: old)
    (line,) = made.decided[0].outcome.strategies
    assert line.end is StrategyEnd.OFF and "the retiring check last ran" in line.reason


class _Built(Exception):
    pass


@pytest.mark.parametrize("measured", [True, False], ids=["a real run", "a backtest"])
def test_the_entry_point_hands_execution_the_record_of_its_deployment(
    tmp_path, monkeypatch, measured: bool
) -> None:
    from ithildinruntime.adapters import HistoryClock
    from ithildinruntime.core import Plan
    from tests.test_entry_points import DEPLOYMENT, Run

    run = Run(tmp_path, tmp_path / "lake")
    plan = Plan(2, DEPLOYMENT, "2026-11-26", Mode.SHADOW, "r", (), ())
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
