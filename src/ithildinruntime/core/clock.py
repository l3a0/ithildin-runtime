"""The bounds on the machine's clock, and the rules that halt on a reading of it.

docs/design.md's `### Time comes from one clock, and order from sequence
numbers` says why: the machine's offset from reference time and the age of its
last answer are readings of the clock, and either past its bound halts trading.
Every component that judges a reading calls `clock_faults`.

The time servers cannot see a pause of the VM, which stops both of its clocks,
or an error common to both servers, which moves them together. So the order
path also compares the broker's clock with the platform's before each new
order, and `broker_clock_fault` is that rule.
"""

from __future__ import annotations

from datetime import timedelta

from .records import ClockRead, ClockReading, TimeAnswer

__all__ = [
    "ANSWER_BOUND",
    "BROKER_TOLERANCE",
    "CLOCK_BOUND",
    "CLOCK_FORMAT",
    "CLOCK_READ_FAILED",
    "CLOCK_READ_UNSTORED",
    "DRIFT_PPM",
    "SYNC_BOUND",
    "answer_fault",
    "broker_clock_fault",
    "clock_faults",
]

# How far the machine's clock may be from a server's time, its error included. It
# bounds one clock, so a time measured between two stamps, or between two
# machines, can be off by twice it.
CLOCK_BOUND = timedelta(seconds=1)
# How far the broker's time may fall outside the platform's send and receive times, on each
# side, before no new order goes out. Twice `CLOCK_BOUND`, so a skew the time servers already
# bound halts there first. The owner set it on #658.
BROKER_TOLERANCE = timedelta(seconds=2)
# The send stage's format number from which it stores a read of the broker's clock before each
# new order. A replay reads whether a decision compared the clock from this number alone, never
# from a read being absent, so a decision of a later format with no stored read halts its replay.
CLOCK_FORMAT = 3
# What an order's `abandoned` says, after `the order <id> is not sent: `, where its read of the
# broker's clock failed or was not stored. A replay reads either as an order it cannot judge,
# since a read stored on an earlier pass of the same order is not the one that stopped it.
CLOCK_READ_FAILED = "the read of the broker's clock failed"
CLOCK_READ_UNSTORED = "the read of the broker's clock was not stored"
# How old a server's last answer may be.
SYNC_BOUND = timedelta(seconds=300)
# An answer less sure than this says too little to judge by, unless it proves a fault.
ANSWER_BOUND = CLOCK_BOUND / 4
# How far Linux lets a clock drift, in parts per million.
DRIFT_PPM = 500

_MICROSECOND = timedelta(microseconds=1)


def clock_faults(reading: ClockReading, *, measured: bool) -> tuple[str, ...]:
    """Each server's first fault, in the reading's order. A reading at a bound has none.

    Every server has to be fresh and within the bound, so there is no vote for a
    forged or broken answer to win. A history clock measures nothing, so a
    reading with no answers is one fault where the run measures its clock, and
    none where `measured` is `False`. An absent `measured` is not `False`.
    """
    if reading.answers is None:
        return () if measured is False else ("no time server was asked",)
    return tuple(fault for answer in reading.answers if (fault := answer_fault(answer)) is not None)


def answer_fault(answer: TimeAnswer) -> str | None:
    """One server's fault, which `clock_faults` gives for each server, or `None` within bounds."""
    offset, error, age = answer.offset_us, answer.error_us, answer.age_us
    if offset is None or error is None or age is None:
        return (
            f"time server {answer.server} has given no answer yet: "
            f"{answer.failed or 'no ask has ended'}"
        )
    if age > SYNC_BOUND // _MICROSECOND:
        return (
            f"time server {answer.server}'s last answer is {_seconds(age)} seconds old, past the "
            f"bound of {_shown(SYNC_BOUND)}: {answer.failed or 'no ask has ended since'}"
        )
    if abs(offset) + error > CLOCK_BOUND // _MICROSECOND:
        side = "slow against" if offset < 0 else "fast against" if offset > 0 else "from"
        return (
            f"the clock is {_seconds(abs(offset))} seconds {side} time server "
            f"{answer.server}, give or take {_seconds(error)}, past the bound of "
            f"{_shown(CLOCK_BOUND)}"
        )
    return None


def broker_clock_fault(read: ClockRead) -> str | None:
    """Why the broker's time in `read` stops a new order, or `None` where it passes.

    The window runs from the platform's time just before the request to that
    time plus the round trip, measured on the monotonic clock, so a slow
    answer is not read as a skewed clock. It is widened by `BROKER_TOLERANCE`
    on each side, and a broker's time on its edge passes. The read's own
    fields decide, so a replay of a stored read judges it as the run did.
    """
    since = (read.at - read.asked_at) // _MICROSECOND
    tolerance = BROKER_TOLERANCE // _MICROSECOND
    if -tolerance <= since <= read.round_trip_us + tolerance:
        return None
    side = "ahead of" if since > 0 else "behind"
    return (
        f"the broker's clock read {read.at.isoformat()}, {_seconds(abs(read.offset_us))} seconds "
        f"{side} the platform's, which asked at {read.asked_at.isoformat()} and had its answer "
        f"{_seconds(read.round_trip_us)} seconds later, past the tolerance of "
        f"{_shown(BROKER_TOLERANCE)} on each side"
    )


def _shown(bound: timedelta) -> str:
    return f"{_seconds(bound // _MICROSECOND)} seconds"


def _seconds(us: int) -> str:
    return f"{us // 10**6}.{us % 10**6:06d}"
