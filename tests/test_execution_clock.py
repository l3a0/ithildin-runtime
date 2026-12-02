"""Execution's judged reads of the clock, for #165 and #269.

Every figure is made up. Each read in execution that hands a time to a quote's
judge or to an order's last moment judges the clock first, through
`order_path.judged`. These tests hold five things.

1. A fault at each of a submit's three reads, and at the gate's ask, journals
   the order `abandoned` and halts the decision. On live caps, where every
   cause holds, none of them writes a `quote_aged` hold, even where the clock
   also reads past a last moment a quote set. A good reading past that moment
   still holds, whatever the next reading says.
2. One reading serves the judgement and the time, so a fault that flickers
   between reads is caught by the read it lands on.
3. The day's loss read at the clock's time judges its reading, in a decision
   that plans no order and after one that halted.
4. The send stage's entry waits for the time servers, then judges one
   reading before its claim. A fault there writes no claim and no plan, and
   the kill switch is still served.
5. The next decision on a good clock goes on.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta

import pytest

from ithildinruntime.core import ClockReading, claim_key, kill_switch_key
from ithildinruntime.execution.order_path import ClockFault, judged
from ithildinruntime.execution.switch import KillSwitch
from ithildinruntime.journal import record_of
from tests.support.clocks import answer, good, slow
from tests.support.order_world import Clock
from tests.support.send_world import CHAN, SendWorld
from tests.support.sim_world import ACCOUNT, DEPLOYMENT, FULL, GLD, USO, after, close_of

DAYS = [FULL, after(FULL), after(FULL, 2)]
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(DAYS)}, USO: {day: 20 for day in DAYS}}
ONE = {CHAN: {GLD: 3, USO: 0}}
PAIR = {CHAN: {GLD: 3, USO: -5}}
TICK = timedelta(microseconds=1)
# The caps of live, which leave both holding fields out, so every cause holds.
LIVE: Mapping[str, object] = {}
FAULT = "the clock read at"


def early(day: date) -> datetime:
    return close_of(day) - timedelta(minutes=20)


def world() -> SendWorld:
    """A live world whose first decision sent nothing, now judging its clock on good readings."""
    made = SendWorld(CLOSES, caps_top=LIVE)
    made.ready(close_of(FULL), {CHAN: {GLD: 0, USO: 0}})
    result = made.send_stage()
    assert result.halt is None, result.halt.reason
    made.measured = True
    made.account = made.fresh_account()
    made.clock.read = good
    return made


def entries(made: SendWorld) -> list[object]:
    return [record_of(entry) for entry in made.account._held().journal.read()]


def held(made: SendWorld) -> list[str]:
    return made.store.list(f"accounts/{ACCOUNT}/halts/", None)


def slow_from(made: SendWorld) -> Callable[[], None]:
    """A call that turns the clock's readings slow from then on."""

    def turn() -> None:
        made.clock.read = slow

    return turn


def once_slow(made: SendWorld) -> Callable[[datetime], ClockReading]:
    """Readings that fault once, then read good from then on."""

    def read(at: datetime) -> ClockReading:
        made.clock.read = good
        return slow(at)

    return read


def at_before(made: SendWorld, call: int, then: Callable[[object], None]) -> list[object]:
    """Run `then` with the order's last moment just before the `call`th check of it.

    The first check is the gate's, the second the one before the `sending`
    entry, and the third the last before the broker call.
    """
    path = made.account.path(made.broker(), lambda: None)
    real, seen = path._before, []

    def before(name, last):
        seen.append(last)
        if len(seen) == call:
            then(last)
        return real(name, last)

    path._before = before  # type: ignore[method-assign]
    made.account.path = lambda *a: path  # type: ignore[method-assign]
    return seen


def next_decision_sends(made: SendWorld) -> None:
    """The next decision, on a good clock, goes on and sends its order."""
    made.clock.read = good
    made.account = made.fresh_account()
    later = early(DAYS[2])
    made.ready(later, {CHAN: {GLD: 6, USO: 0}})
    made.clock.at = later
    result = made.send_attempt()
    assert result.halt is None, result.halt.reason


# 1. A fault at each read of a submit, which writes no `quote_aged` hold


@pytest.mark.parametrize("call", [1, 2, 3], ids=["gate", "before-sending", "last-checks"])
def test_a_fault_at_each_check_of_the_last_moment_abandons_the_order_and_holds_nothing(
    call: int,
) -> None:
    """The clock also reads past a last moment a quote set, which alone would hold on live."""
    made = world()
    at = early(DAYS[1])
    made.ready(at, ONE)
    made.clock.at = at

    def fault(last) -> None:
        # The gate's own check comes before the gate reads a quote, so only the later two
        # read a last moment a quote set.
        assert last.aged is (call > 1)
        made.clock.at = last.at + TICK
        # One reading faults and the next is good, so no later read can say the quote aged.
        made.clock.read = once_slow(made)

    seen = at_before(made, call, fault)
    result = made.send_attempt()
    assert len(seen) == call
    assert result.halt is not None and FAULT in result.halt.reason
    assert "is 2.000000 seconds slow against time server near" in result.halt.reason
    assert "may go out until" not in result.halt.reason
    assert held(made) == [] and "hold" not in made.kinds()
    assert made.submits() == []
    assert list(made.states().values()) == ["Abandoned"]
    # The order's own entry says why, rather than a partner's fallback.
    (abandoned,) = [e for e in entries(made) if type(e).__name__ == "AbandonedEntry"]
    assert abandoned.reason.startswith(FAULT)
    if call == 3:
        # The `sending` stands, so only this call could journal that nothing left.
        assert made.kinds()[-3:] == ["verdict", "sending", "abandoned"]
    next_decision_sends(made)


def test_a_good_reading_past_a_quotes_moment_holds_whatever_the_next_reading_says() -> None:
    """The last check's good reading found the quote aged, and the clock faults just after."""
    made = world()
    at = early(DAYS[1])
    made.ready(at, ONE)
    made.clock.at = at

    def late_then_slow(last) -> None:
        made.clock.at = last.at + TICK

        def read(now: datetime) -> ClockReading:
            made.clock.read = slow
            return good(now)

        made.clock.read = read

    at_before(made, 3, late_then_slow)
    result = made.send_attempt()
    assert result.halt is not None and "may go out until" in result.halt.reason
    assert FAULT not in result.halt.reason
    assert len(held(made)) == 1 and made.submits() == []


@pytest.mark.parametrize("measured", [True, False])
def test_a_reading_with_no_answers_halts_only_a_run_that_measures_its_clock(
    measured: bool,
) -> None:
    """A wall clock built with no servers, or a history clock, wired into a trading run."""
    made = world()
    made.measured = measured
    made.account = made.fresh_account()
    at = early(DAYS[1])
    made.ready(at, ONE)
    made.clock.at = at
    made.clock.read = lambda now: ClockReading(now, None)
    result = made.send_attempt()
    if not measured:
        assert result.halt is None, result.halt.reason
        return
    assert result.halt is not None and result.halt.reason.startswith(FAULT)
    assert "no time server was asked" in result.halt.reason
    assert claim_key(DEPLOYMENT, made.run, at) not in made.store.blobs
    assert made.submits() == []


def test_a_reading_with_no_answers_at_a_submit_abandons_the_order_on_a_measured_run() -> None:
    """The paths' own judged reads, past the stage's entry, read the same `measured`."""
    made = world()
    at = early(DAYS[1])
    made.ready(at, ONE)
    made.clock.at = at

    def unmeasured(last) -> None:
        made.clock.read = lambda now: ClockReading(now, None)

    at_before(made, 3, unmeasured)
    result = made.send_attempt()
    assert result.halt is not None and "no time server was asked" in result.halt.reason
    assert held(made) == [] and made.submits() == []
    assert list(made.states().values()) == ["Abandoned"]


def test_the_abandoned_entry_names_each_servers_offset_error_and_age() -> None:
    made = world()
    at = early(DAYS[1])
    made.ready(at, ONE)
    made.clock.at = at
    at_before(made, 3, lambda last: slow_from(made)())
    made.send_attempt()
    (entry,) = [e for e in entries(made) if type(e).__name__ == "AbandonedEntry"]
    assert entry.reason.startswith(f"{FAULT} {at.isoformat()} is past its bound")
    assert "near is -2.000000 seconds off, give or take 0.000011, on an answer 0.000013" in (
        entry.reason
    )
    assert "far is -0.000007 seconds off" in entry.reason


@pytest.mark.parametrize("aged", [True, False], ids=["clock-slow", "clock-good"])
def test_a_deadline_past_a_quotes_moment_holds_only_on_a_good_clock(aged: bool) -> None:
    """The last checks run out of time past a quote's last moment, read on each clock.

    A good clock holds the account on live, as #309 says. A clock past its bound
    cannot say the quote aged, so it holds nothing.
    """
    made = world()
    at = early(DAYS[1])
    made.ready(at, ONE)
    made.clock.at = at
    path = made.account.path(made.broker(), lambda: None)
    real = path._renew

    def renew(tries):
        found = real(tries)
        made.clock.at = at + timedelta(minutes=5)
        if aged:
            made.clock.read = slow
        made.clock.elapsed += 600
        return found

    path._renew = renew  # type: ignore[method-assign]
    made.account.path = lambda *a: path  # type: ignore[method-assign]
    result = made.send_attempt()
    assert result.halt is not None
    assert "were not all read in one pass by the deadline" in result.halt.reason
    if aged:
        assert FAULT in result.halt.reason and held(made) == []
    else:
        assert "The account is held at" in result.halt.reason and len(held(made)) == 1


def test_a_fault_at_the_gates_ask_sends_nothing_and_holds_nothing() -> None:
    """The ask before a plan's first order, which the send stage makes on the whole plan."""
    made = world()
    at = early(DAYS[1])
    made.ready(at, PAIR)
    made.clock.at = at
    path = made.account.path(made.broker(), lambda: None)
    real = path.ask

    def ask(names):
        made.clock.read = slow
        try:
            return real(names)
        finally:
            made.clock.read = good

    path.ask = ask  # type: ignore[method-assign]
    made.account.path = lambda *a: path  # type: ignore[method-assign]
    result = made.send_attempt()
    assert result.halt is not None and "nothing is sent" in result.halt.reason
    assert FAULT in result.halt.reason
    assert held(made) == [] and made.submits() == []
    assert set(made.states().values()) == {"Abandoned"}


def test_a_fault_at_the_check_that_each_quote_lasts_its_plan_holds_nothing() -> None:
    """A fast clock there would read every quote as aged and hold a live account."""
    made = world()
    at = early(DAYS[1])
    made.ready(at, PAIR)
    made.clock.at = at
    account, calls = made.account, []
    real = account.judged

    def judged_second_slow():
        calls.append(len(calls))
        if len(calls) == 2:
            made.clock.read = slow
        try:
            return real()
        finally:
            made.clock.read = good

    account.judged = judged_second_slow  # type: ignore[method-assign]
    result = made.send_attempt()
    assert len(calls) == 2
    assert result.halt is not None and "nothing is sent" in result.halt.reason
    assert FAULT in result.halt.reason and "quote_aged" not in result.halt.reason
    assert held(made) == [] and made.submits() == []
    assert set(made.states().values()) == {"Abandoned"}


# 2. One reading serves the judgement and the time


def test_the_gate_is_handed_the_time_of_the_one_reading_it_judged() -> None:
    """Each reading is dated a millisecond later than the last, so a second read shows."""
    made = world()
    at = early(DAYS[1])
    made.ready(at, ONE)
    made.clock.at = at
    count = iter(range(1, 10**6))
    made.clock.read = lambda now: good(now + timedelta(milliseconds=next(count)))
    path = made.account.path(made.broker(), lambda: None)
    real, judged_at = path._before, []

    def before(name, last):
        found = real(name, last)
        judged_at.append(found)
        return found

    path._before = before  # type: ignore[method-assign]
    made.account.path = lambda *a: path  # type: ignore[method-assign]
    result = made.send_attempt()
    assert result.halt is None, result.halt.reason
    assert len(judged_at) == 3
    (verdict,) = [e for e in entries(made) if type(e).__name__ == "VerdictEntry"][-1:]
    # The gate's `now` is the very reading the order's last moment was checked on.
    assert verdict.now == judged_at[0]


def test_a_fault_that_flickers_between_reads_stops_the_order_at_the_read_it_lands_on() -> None:
    made = world()
    at = early(DAYS[1])
    made.ready(at, ONE)
    made.clock.at = at
    flips = iter(range(10**6))

    def flicker(at: datetime) -> ClockReading:
        return slow(at) if next(flips) % 2 else good(at)

    made.clock.read = flicker
    result = made.send_attempt()
    assert result.halt is not None and FAULT in result.halt.reason
    assert held(made) == [] and made.submits() == []


# 3. The day's loss at the clock's time


def test_a_fault_at_the_loss_read_halts_a_decision_before_its_plan() -> None:
    made = world()
    at = early(DAYS[1])
    made.ready(at, ONE)
    made.clock.at = at
    path = made.account.path(made.broker(), lambda: None)
    real = path.loss

    def loss(*args):
        made.clock.read = slow
        return real(*args)

    path.loss = loss  # type: ignore[method-assign]
    made.account.path = lambda *a: path  # type: ignore[method-assign]
    result = made.send_attempt()
    assert result.halt is not None and result.halt.reason.startswith(FAULT)
    assert "decision" not in made.kinds()[-1:] and made.states() == {}
    assert held(made) == [] and made.submits() == []


def test_the_loss_after_a_halted_decision_judges_its_second_reading() -> None:
    """The entry's fault halts the decision, and the loss read after it counts the first reading."""
    made = world()
    at = early(DAYS[1])
    made.ready(at, ONE)
    made.clock.at = at
    made.clock.read = slow
    before = len(made.clock.readings)
    result = made.send_attempt()
    assert result.halt is not None and result.halt.reason.startswith(FAULT)
    # The entry's reading and the loss's second, both judged, and no other.
    assert len(made.clock.readings) == before + 2
    assert "could not be read" not in result.halt.reason
    assert "stop_fired" not in made.kinds()


# 4. The send stage's entry


def no_answer(at: datetime) -> ClockReading:
    """A reading of a worker restarted a moment ago, which no server has answered yet."""
    empty: dict[str, object] = dict(
        offset_us=None, error_us=None, age_us=None, received=None, failed=None
    )
    return ClockReading(at, (answer("near", **empty), answer("far", **empty)))


def test_a_restarted_worker_waits_then_halts_at_the_entry_with_no_claim_and_no_plan() -> None:
    made = world()
    at = early(DAYS[1])
    made.ready(at, ONE)
    made.clock.at = at
    made.restart()
    made.measured = True
    made.account = made.fresh_account()
    made.clock.read = no_answer
    rows = len(made.kinds())
    made.waited.clear()
    result = made.send_attempt()
    assert made.waited == [at]
    assert result.halt is not None and result.halt.reason.startswith(FAULT)
    assert "time server near has given no answer yet" in result.halt.reason
    assert claim_key(DEPLOYMENT, made.run, at) not in made.store.blobs
    assert made.kinds()[rows:] == []
    assert held(made) == [] and made.submits() == []
    next_decision_sends(made)


def test_a_restarted_worker_judges_only_once_the_wait_has_given_the_servers_answers() -> None:
    made = world()
    at = early(DAYS[1])
    made.ready(at, ONE)
    made.clock.at = at
    made.restart()
    made.measured = True
    made.account = made.fresh_account()
    made.clock.read = no_answer

    def answered() -> None:
        made.clock.read = good

    made.on_wait = answered
    result = made.send_attempt()
    assert result.halt is None, result.halt.reason
    assert claim_key(DEPLOYMENT, made.run, at) in made.store.blobs


def test_the_kill_switch_is_served_on_a_restarted_worker_with_no_answer_yet() -> None:
    made = SendWorld(CLOSES)
    at = early(DAYS[1])
    made.ready(at, PAIR)
    made.clock.at = at
    assert made.send_stage().halt is None
    assert set(made.states().values()) == {"Acknowledged"}
    made.restart()
    made.measured = True
    made.account = made.fresh_account()
    made.clock.read = no_answer
    made.store.put(kill_switch_key(ACCOUNT), b'{"pulled": "drill"}')
    switch = KillSwitch(
        made.account,
        lambda when: made.broker(),
        made.store,  # type: ignore[arg-type]
        made.storage(),
        made.clock,  # type: ignore[arg-type]
        decisions=(at,),
        deployment=DEPLOYMENT,
        run=made.run,
        release=made.release,
        config_hashes=dict(made.hashes),
        closed=False,
    )
    taken = len(made.clock.readings)
    assert switch(lambda: None) is True
    assert set(made.states().values()) == {"Cancelled"}
    assert len(made.clock.readings) == taken


# The rule itself


@pytest.mark.parametrize(
    ("reading", "measured", "fault"),
    [
        (good, True, None),
        (slow, True, "2.000000 seconds slow"),
        (lambda at: ClockReading(at, None), True, "no time server was asked"),
        (lambda at: ClockReading(at, None), False, None),
        (slow, False, "2.000000 seconds slow"),
    ],
)
def test_judged_gives_the_readings_own_time_or_a_clock_fault(
    reading: Callable[[datetime], ClockReading], measured: bool, fault: str | None
) -> None:
    clock = Clock(early(DAYS[1]))
    clock.read = reading
    if fault is None:
        assert judged(clock, measured) == clock.at  # type: ignore[arg-type]
        return
    with pytest.raises(ClockFault, match=fault):
        judged(clock, measured)  # type: ignore[arg-type]


def test_a_history_clock_with_no_reading_for_the_decision_is_a_clock_fault() -> None:
    from ithildinruntime.adapters import HistoryClock

    clock = HistoryClock(readings={})
    clock.wait_until(early(DAYS[1]), None)  # type: ignore[arg-type]
    with pytest.raises(ClockFault, match="no reading of the clock is recorded"):
        judged(clock, True)
