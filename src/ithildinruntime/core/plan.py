"""The plan builder, which turns schedules and the trading calendar into a plan's decisions.

docs/design.md's `### Strategies, schedules and decisions` gives the rules.
The supervisor calls it for one trading day and a backtest for its whole
span, so both build their plans the same way. A decision time stated as
minutes before the close moves with an early close, and one stated as a time
on the exchange's clock that falls at or after an early close is dropped. The
builder halts on a decision that falls outside its session in any other way,
such as a clock time after the regular close or a time before the open,
because a schedule that names one is wrong, and an order sent then would
trade at a later price than the decision read. One strategy's wrong time
halts the whole plan, so every strategy waits until it is fixed. The builder also reports
how many sessions the table holds after the plan's last, so an alarm can fire
before a run meets the table's end. #11 sets that bound and builds the alarm.

The dead-man check runs on the deployment's schedule as a full day would hold
it, by one cron expression on the exchange's clock, on every weekday. So
outside a backtest the plan also carries a ping-only entry at each of the
check's times on its day that no decision falls at: every one of them on a
weekday market holiday, whose plan holds no decision, and the full day's times
on an early close, whose decisions moved earlier or were dropped. Monitoring pings from each
entry, and the run's stop waits for its record of it. A backtest carries none,
because no dead-man check watches it. `check_cron` writes the check's
expression, and `runtime/deployment.py` pins it beside each deployment, so a
release whose schedule moves fails a test before its session.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from .halt import Halt
from .keys import run_part
from .records import Mode, Plan, PlanDecision
from .sessions import (
    BeforeClose,
    ExchangeTime,
    ScheduleTime,
    Session,
    SessionTable,
    load_sessions,
    to_utc,
)

__all__ = [
    "PLAN_FORMAT",
    "BuiltPlan",
    "build_plan",
    "check_cron",
    "check_times",
    "decision_on",
    "ping_times",
]

# 2 adds the plan's ping-only entries, `Plan.pings`.
PLAN_FORMAT = 2


@dataclass(frozen=True)
class BuiltPlan:
    plan: Plan
    sessions_left: int


def build_plan(
    *,
    deployment: str,
    mode: Mode,
    release: str,
    schedules: Mapping[str, Sequence[ScheduleTime]],
    first: date,
    last: date,
    table: SessionTable | None = None,
) -> BuiltPlan:
    """Build the plan for the sessions from `first` to `last`.

    `schedules` maps each strategy to its decision times on a trading day.
    Each decision holds its UTC time and the strategies deciding at it, in
    time order, with the strategies sorted.
    """
    table = table or load_sessions()
    run = run_part(mode, first, last)
    deciding: dict[datetime, set[str]] = {}
    regular_close = table.regular_close()
    mode = Mode(mode)
    if mode is not Mode.BACKTEST and first == last and first not in table.sessions:
        # A day with no session holds no decision, and only its ping-only entries.
        sessions: tuple = ()
    else:
        sessions = table.between(first, last)
    for session in sessions:
        for strategy, times in schedules.items():
            for when in times:
                what = f"{strategy} decides at {when!r}"
                at = decision_on(session, when, table, what, regular_close=regular_close)
                if at is not None:
                    deciding.setdefault(at, set()).add(strategy)
    decisions = tuple(
        PlanDecision(at=at, strategies=tuple(sorted(deciding[at]))) for at in sorted(deciding)
    )
    pings: tuple[datetime, ...] = ()
    if mode is not Mode.BACKTEST:
        days = (first + timedelta(days=n) for n in range((last - first).days + 1))
        due = sorted({at for day in days for at in ping_times(day, schedules, table)})
        pings = tuple(at for at in due if at not in deciding)
    plan = Plan(
        format=PLAN_FORMAT,
        deployment=deployment,
        run=run,
        mode=mode,
        release=release,
        decisions=decisions,
        pings=pings,
    )
    return BuiltPlan(plan=plan, sessions_left=table.sessions_after(last))


def decision_on(
    session: Session, when: ScheduleTime, table: SessionTable, what: str, *, regular_close: time
) -> datetime | None:
    """`when` on `session` as a UTC time, or None where an early close drops it.

    A time on the exchange's clock at or after an early close and not after the
    regular close is dropped, as a half day drops 13:00 to 15:40, because a clock
    time names a moment of the full day, and on a half day that moment falls
    where the session no longer trades. Any other time inside the session, its
    open and its close included, is a decision, so a full day's 16:00 and close−0
    on a half day decide at the close. Any other time outside the session halts,
    naming `what`, because a schedule that names one is wrong. The plan builder
    and the quote-refusal command both decide by this rule. `regular_close` is
    `table.regular_close()`, which a caller reads once, because it scans the
    whole table.
    """
    at = to_utc(session.day, when, table)
    early = (session.close + session.utc_offset).time() < regular_close
    clock = isinstance(when, ExchangeTime)
    if early and clock and at >= session.close and when.local <= regular_close:
        return None
    if session.open <= at <= session.close:
        return at
    raise Halt(
        f"{what} on {session.day.isoformat()}, "
        f"outside that session's {session.open:%H:%M} to {session.close:%H:%M} UTC"
    )


def check_times(
    schedules: Mapping[str, Sequence[ScheduleTime]], table: SessionTable | None = None
) -> tuple[time, ...]:
    """The dead-man check's times on the exchange's clock, which are the schedules' on a full day.

    A time stated as minutes before the close counts back from the regular
    close, 16:00 in New York, so an early close leaves the check's times where
    they are.
    """
    table = table or load_sessions()
    close = datetime.combine(date(2000, 1, 3), table.regular_close())
    times = set()
    for when in (when for whens in schedules.values() for when in whens):
        if isinstance(when, BeforeClose):
            times.add((close - timedelta(minutes=when.minutes)).time())
        elif isinstance(when, ExchangeTime):
            times.add(when.local)
        else:
            raise TypeError(f"{when!r} is not a schedule time")
    return tuple(sorted(times))


def check_cron(
    schedules: Mapping[str, Sequence[ScheduleTime]], table: SessionTable | None = None
) -> str:
    """The dead-man check's cron expression, on the exchange's clock, every weekday.

    One expression crosses its minutes with its hours, so a set of times that
    the cross would add to, such as 10:00 and 15:40, which would also fire at
    10:40 and 15:00, raises `ValueError`, and so does a time with seconds.
    """
    times = check_times(schedules, table)
    if not times:
        raise ValueError("the schedules hold no time, so the check has none")
    if any(t.second or t.microsecond for t in times):
        raise ValueError(f"a cron expression holds whole minutes only, not {times}")
    minutes = sorted({t.minute for t in times})
    hours = sorted({t.hour for t in times})
    if len(minutes) * len(hours) != len(times):
        said = ", ".join(f"{t:%H:%M}" for t in times)
        raise ValueError(f"no one cron expression fires at {said} alone")
    return f"{','.join(map(str, minutes))} {','.join(map(str, hours))} * * 1-5"


def ping_times(
    day: date, schedules: Mapping[str, Sequence[ScheduleTime]], table: SessionTable | None = None
) -> tuple[datetime, ...]:
    """When the dead-man check expects a ping on `day`, in UTC: none on a weekend.

    Each of the check's times is read at the day's offset from UTC, which on a
    weekday market holiday is its week's, so the times follow a clock change as
    the check's own expression does. A date outside the table's range halts.
    """
    table = table or load_sessions()
    if not table.first <= day <= table.last:
        raise Halt(
            f"{day.isoformat()} is outside the session table's range, "
            f"{table.first.isoformat()} to {table.last.isoformat()}"
        )
    if day.weekday() >= 5:
        return ()
    offset = table.offset_on(day)
    return tuple(
        (datetime.combine(day, t) - offset).replace(tzinfo=UTC)
        for t in check_times(schedules, table)
    )
