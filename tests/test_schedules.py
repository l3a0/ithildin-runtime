"""The schedules that resolve New York time on their own, held to `core`'s calendar.

The dead-man check's cron expression on healthchecks.io, the host's systemd
timer and the session-ready check's EventBridge Scheduler cron each read their
own time zone data. design.md's rule that the dead-man check follows the
schedule asks that they fire when `core`'s calendar says, across a clock change
and a half day, and that a release whose schedule differs from the check's is
caught before its session. Each test here reads the zone through Python's
`zoneinfo` or systemd's own calendar, never through `core`, and compares.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from ithildinruntime import core
from ithildinruntime.core import BeforeClose, ExchangeTime, Halt, Mode
from ithildinruntime.runtime.deployment import (
    ENVIRONMENTS,
    SESSION_READY_MARGIN,
    SESSION_STOP,
    SESSION_TIMER,
    ready_schedule,
    stop_calendar,
    timer_calendar,
)

NEW_YORK = ZoneInfo("America/New_York")
SESSIONS = core.load_sessions()
# Two spans, each across a clock change: March's start of summer time, and November's end of
# it, with Thanksgiving, a weekday market holiday, and the early close the day after.
SPANS = ((date(2026, 3, 2), date(2026, 3, 13)), (date(2026, 10, 26), date(2026, 12, 4)))


def _weekdays():
    for first, last in SPANS:
        day = first
        while day <= last:
            if day.weekday() < 5:
                yield day
            day += timedelta(days=1)


def _cron_fires(expression: str, day: date) -> list[datetime]:
    """When a cron expression of the form `M H * * 1-5` fires on `day`, read in New York time.

    It reads only that form, which is the one `core.check_cron` writes, and refuses any other,
    so a change of form fails here rather than passing unread.
    """
    found = re.fullmatch(r"([0-9,]+) ([0-9,]+) \* \* 1-5", expression)
    assert found is not None, f"{expression!r} is not a form this test reads"
    if day.weekday() >= 5:
        return []
    minutes, hours = (sorted(int(n) for n in part.split(",")) for part in found.groups())
    return sorted(
        datetime.combine(day, time(h, m), NEW_YORK).astimezone(UTC) for h in hours for m in minutes
    )


@pytest.mark.parametrize("name", sorted(ENVIRONMENTS))
def test_each_deployment_pins_the_cron_its_schedules_give(name: str) -> None:
    deployment = ENVIRONMENTS[name].deployment
    assert deployment.check_cron, f"{name} pins no dead-man check expression"
    assert core.check_cron(deployment.schedules) == deployment.check_cron


def test_a_schedule_moved_without_its_pin_gives_another_expression() -> None:
    deployment = ENVIRONMENTS["shadow"].deployment
    moved = {strategy: (BeforeClose(30),) for strategy in deployment.schedules}
    assert core.check_cron(moved) != deployment.check_cron


@pytest.mark.parametrize("day", list(_weekdays()), ids=str)
def test_the_checks_cron_fires_at_cores_ping_times_and_every_plan_holds_one(day: date) -> None:
    deployment = ENVIRONMENTS["shadow"].deployment
    fires = _cron_fires(deployment.check_cron, day)
    assert list(core.ping_times(day, deployment.schedules)) == fires
    plan = core.build_plan(
        deployment=deployment.name,
        mode=Mode.SHADOW,
        release="r",
        schedules=deployment.schedules,
        first=day,
        last=day,
    ).plan
    entries = [d.at for d in plan.decisions] + list(plan.pings)
    # Every time the check expects a ping, the plan holds a decision or a ping-only entry.
    assert set(fires) <= set(entries)


def test_the_holiday_and_the_half_day_carry_the_ping_the_check_expects() -> None:
    schedules = ENVIRONMENTS["shadow"].deployment.schedules

    def plan(day: date) -> core.Plan:
        built = core.build_plan(
            deployment="shadow",
            mode=Mode.SHADOW,
            release="r",
            schedules=schedules,
            first=day,
            last=day,
        )
        return built.plan

    def every_20_minutes(day: date, first: time, last: time) -> list[datetime]:
        """Each time from `first` to `last` on `day`, 20 minutes apart, in UTC, 5 hours ahead."""
        start, end = (datetime.combine(day, t, UTC) + timedelta(hours=5) for t in (first, last))
        return [start + timedelta(minutes=20 * n) for n in range((end - start) // MINUTES_20 + 1)]

    thanksgiving, half, monday = date(2026, 11, 26), date(2026, 11, 27), date(2026, 11, 30)
    # The holiday holds no decision and a ping at each of the 18 times, 10:00 to 15:40.
    assert plan(thanksgiving).decisions == ()
    assert list(plan(thanksgiving).pings) == every_20_minutes(thanksgiving, time(10), time(15, 40))
    assert len(plan(thanksgiving).pings) == 18
    # The half day closes at 13:00 and decides at the 9 times before it, 10:00 to 12:40, and
    # pings at the 9 from 13:00 to 15:40, which the check still expects.
    decided = [d.at for d in plan(half).decisions]
    assert decided == every_20_minutes(half, time(10), time(12, 40)) and len(decided) == 9
    assert list(plan(half).pings) == every_20_minutes(half, time(13), time(15, 40))
    assert len(plan(monday).decisions) == 18
    assert plan(monday).pings == ()
    # A weekend is no day of the check's, so it starts no run at all.
    assert core.ping_times(date(2026, 11, 28), schedules) == ()
    assert core.ping_times(date(2026, 11, 29), schedules) == ()


MINUTES_20 = timedelta(minutes=20)


def test_shadows_check_fires_every_20_minutes_from_10_00_to_15_40() -> None:
    # The prose quotes this expression, so the pinned value is held here as well as derived.
    assert ENVIRONMENTS["shadow"].deployment.check_cron == "0,20,40 10,11,12,13,14,15 * * 1-5"


def test_a_backtest_plan_carries_no_ping_only_entry() -> None:
    built = core.build_plan(
        deployment="backtest",
        mode=Mode.BACKTEST,
        release="r",
        schedules={"s": (BeforeClose(20),)},
        first=date(2026, 11, 25),
        last=date(2026, 11, 30),
    )
    assert built.plan.pings == ()


@pytest.mark.parametrize(
    "schedules",
    [
        {"a": (ExchangeTime(time(10, 0)), BeforeClose(20))},
        {"a": (ExchangeTime(time(10, 0, 30)),)},
        {"a": ()},
    ],
    ids=["two times one expression would cross", "a time with seconds", "no time"],
)
def test_a_schedule_no_one_expression_states_is_refused(schedules) -> None:
    with pytest.raises(ValueError):
        core.check_cron(schedules)


def test_two_times_one_expression_states_share_one() -> None:
    schedules = {"a": (ExchangeTime(time(10, 40)), BeforeClose(20))}
    assert core.check_cron(schedules) == "40 10,15 * * 1-5"


def test_a_holiday_takes_its_weeks_offset() -> None:
    # 2026-07-03 is a Friday the exchange keeps for the Fourth, in summer time.
    assert SESSIONS.offset_on(date(2026, 7, 3)) == timedelta(hours=-4)
    assert SESSIONS.offset_on(date(2026, 11, 26)) == timedelta(hours=-5)
    # Labor Day, a Monday, reads its offset from a later day of its week.
    assert SESSIONS.offset_on(date(2026, 9, 7)) == timedelta(hours=-4)
    with pytest.raises(Halt, match="is a weekend"):
        SESSIONS.offset_on(date(2026, 11, 28))
    with pytest.raises(Halt, match="outside the session table's range"):
        SESSIONS.offset_on(date(2028, 1, 4))


def test_a_week_with_no_session_halts_rather_than_guess_its_offset() -> None:
    import hashlib

    text = (
        "range,2026-11-23,2026-12-04\n"
        "session,open_utc,close_utc,utc_offset_minutes\n"
        "2026-12-04,14:30,21:00,-300\n"
    )
    table = core.parse_sessions(text.encode(), hashlib.sha256(text.encode()).hexdigest())
    with pytest.raises(Halt, match="no session in the week of 2026-11-25"):
        table.offset_on(date(2026, 11, 25))


def _timer_utc(day: date) -> datetime:
    """When `core`'s calendar puts the timer's New York time on `day`, in UTC."""
    return (datetime.combine(day, SESSION_TIMER.local) - SESSIONS.offset_on(day)).replace(
        tzinfo=UTC
    )


def test_the_timers_line_names_every_weekday_in_new_york() -> None:
    assert timer_calendar() == "Mon..Fri *-*-* 09:00:00 America/New_York"
    for day in _weekdays():
        local = datetime.combine(day, SESSION_TIMER.local, NEW_YORK)
        assert local.astimezone(UTC) == _timer_utc(day)


# With TZ=UTC, systemd-analyze prints each elapse in UTC, as "Next elapse: Mon 2026-03-02
# 14:00:00 UTC" and then "Iteration #2: ...".
_ELAPSE = re.compile(
    r"(?:Next elapse|Iteration #\d+): \w{3} (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) UTC"
)


@pytest.mark.skipif(
    shutil.which("systemd-analyze") is None and not os.environ.get("CI"),
    reason="systemd-analyze reads the timer's line on Linux, as CI's runner does",
)
@pytest.mark.parametrize("first", [first for first, _ in SPANS], ids=str)
def test_systemd_fires_the_timer_at_cores_times(first: date) -> None:
    base = datetime.combine(first, time(0), UTC) - timedelta(days=1)
    days = [d for d in _weekdays() if first <= d <= first + timedelta(days=13)]
    run = subprocess.run(
        [
            "systemd-analyze",
            "calendar",
            f"--iterations={len(days)}",
            f"--base-time={base:%Y-%m-%d %H:%M:%S} UTC",
            timer_calendar(),
        ],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "TZ": "UTC", "SYSTEMD_COLORS": "0"},
    )
    fired = [
        datetime.fromisoformat(found).replace(tzinfo=UTC) for found in _ELAPSE.findall(run.stdout)
    ]
    assert fired == [_timer_utc(day) for day in days], run.stdout


@pytest.mark.skipif(
    shutil.which("systemd-analyze") is None and not os.environ.get("CI"),
    reason="systemd-analyze reads the timer's line on Linux, as CI's runner does",
)
@pytest.mark.parametrize("first", [first for first, _ in SPANS], ids=str)
def test_systemd_fires_the_stop_timer_at_1730_new_york_each_weekday(first: date) -> None:
    base = datetime.combine(first, time(0), UTC) - timedelta(days=1)
    days = [d for d in _weekdays() if first <= d <= first + timedelta(days=13)]
    run = subprocess.run(
        [
            "systemd-analyze",
            "calendar",
            f"--iterations={len(days)}",
            f"--base-time={base:%Y-%m-%d %H:%M:%S} UTC",
            stop_calendar(),
        ],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "TZ": "UTC", "SYSTEMD_COLORS": "0"},
    )
    fired = [
        datetime.fromisoformat(found).replace(tzinfo=UTC) for found in _ELAPSE.findall(run.stdout)
    ]
    expected = [datetime.combine(d, SESSION_STOP.local, NEW_YORK).astimezone(UTC) for d in days]
    assert fired == expected, run.stdout


def test_the_session_ready_check_is_due_at_0930_new_york_time() -> None:
    # The prose quotes 09:30, so the pinned values are held here as well as derived below.
    assert ready_schedule() == ("cron(30 9 ? * MON-FRI *)", "America/New_York")


def test_the_session_ready_check_is_due_the_margin_after_the_timer_each_weekday() -> None:
    expression, zone = ready_schedule()
    found = re.fullmatch(r"cron\((\d+) (\d+) \? \* MON-FRI \*\)", expression)
    assert found is not None, expression
    due = time(int(found[2]), int(found[1]))
    # Read in the schedule's own zone through zoneinfo on each weekday of both spans, across
    # each clock change, Thanksgiving and the early close after it.
    for day in _weekdays():
        fired = datetime.combine(day, due, ZoneInfo(zone)).astimezone(UTC)
        assert fired == _timer_utc(day) + SESSION_READY_MARGIN, day
    # Due in the morning, before the first decision it guards, on every day the plan decides.
    for day in _weekdays():
        plan = core.build_plan(
            deployment="shadow",
            mode=Mode.SHADOW,
            release="r",
            schedules=ENVIRONMENTS["shadow"].deployment.schedules,
            first=day,
            last=day,
        ).plan
        if plan.decisions:
            assert _timer_utc(day) + SESSION_READY_MARGIN < plan.decisions[0].at, day


def test_a_due_time_past_midnight_is_refused() -> None:
    with pytest.raises(ValueError):
        ready_schedule(ExchangeTime(time(23, 50)), timedelta(minutes=30))
