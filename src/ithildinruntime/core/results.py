"""What a strategy made each session, net of cost, worked out one way for every reader.

The retiring check, the research behind a registration and a sample's verdict
are each to read this number, so a sample is judged by the figure its limits were
set on. The code lives in `core` because the supervisor, monitoring and a backtest
may all import it. None of them may import `ithildinruntime.cost`, so `runtime`
reads the terms and hands them in. docs/architecture/05-building-blocks.md's
`##### A strategy's daily result comes from one function` says how each part is
counted and why.

The caller picks the marks, and they decide which measure comes out. A sample's
registered measure marks at each session's official close, and the retiring
check at the session's last decision. The two differ within a day and agree
over a whole position, because a closed position is worth the cash its fills
moved, whatever the marks were.

**What each trade is charged.** `cost/model.py`'s terms are of two kinds. A
`charge` is a fee the broker books, and a `gap` runs from the quote's midpoint
to the fill. A fill priced away from the midpoint already holds its gap, so
`_KINDS` says which kinds each fill is charged, and no gap is counted twice.
An open position is also charged, at every session, both kinds of the trade
that would close it, so the series always stands where it would if it ended
there. That estimate comes off again once the position's own closing fills are
charged.

**What a missing input does.** A held instrument with no mark, a fill the
strategy's shares show is missing, and a term nobody wrote each halt, naming
what is missing (hard limit 3). None reads as zero, and no session is skipped
or carried forward. So a session with no mark halts every later span that holds
it too, until the caller has a mark for it.

**What the caller has to know**, because the inputs cannot show it.

- That the fills and the book's shares are current and settled. Both come from the
  journal, so a fill it keeps as unmatched is in neither, and one in dispute keeps
  its first price.
- That each mark is of its own session, and that `last` has happened.
- Which flat sessions had a decision that did not run. Each gives a zero here,
  as one that chose to hold nothing does.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import NamedTuple

from .exact import exact_product, exact_total, finite, worth
from .halt import Halt
from .records import (
    BrokerRecord,
    CostKind,
    CostSchedule,
    Fill,
    FillBasis,
    InstrumentId,
    RecordKind,
)
from .sessions import load_sessions

__all__ = [
    "INTEREST_RATE",
    "SESSIONS_A_YEAR",
    "DayResult",
    "PositionResult",
    "Sharpe",
    "StrategyResult",
    "WonOrLost",
    "sharpe_ratio",
    "strategy_result",
]

# The sessions a Sharpe ratio is scaled to a year by, as the replication's pins are.
SESSIONS_A_YEAR = 252
# The yearly rate taken off a strategy's results before its Sharpe ratio. It is zero because a
# result here holds no interest: neither what the account's cash earns nor what a borrowed dollar
# costs. A rate taken off would charge for money the result never earned. A strategy that pays to
# finance its position needs that cost in its results first.
INTEREST_RATE = 0.0

_ZERO = Decimal(0)

# Which kinds of term each fill is charged, by the price it was given. `None` as the kind asks for
# both, as `CostSchedule.estimate` reads it. A broker's own fill, whose basis is `None`, and a
# simulated one at the ask or the bid already hold the gap from the midpoint. A simulated fill at a
# close holds none.
_KINDS: Mapping[FillBasis | None, CostKind | None] = {
    None: CostKind.CHARGE,
    FillBasis.QUOTE: CostKind.CHARGE,
    FillBasis.SIGNAL_CLOSE: None,
    FillBasis.OFFICIAL_CLOSE: None,
}

# The records that move the owner's own cash, which is neither a gain nor a loss.
_OWNERS = frozenset({RecordKind.DEPOSIT, RecordKind.WITHDRAWAL})


class WonOrLost(StrEnum):
    """What a closed position came to, net of cost.

    One that closes at exactly zero is `even`. It counts as a position, and as
    neither a win nor a loss.
    """

    WON = "won"
    LOST = "lost"
    EVEN = "even"


class DayResult(NamedTuple):
    """One session's result.

    - `before_cost` is what the session made from the shares held and the fills.
    - `net` is that less the session's costs, the change in what closing the
      open position would cost among them.
    - `total` is the sum of every `net` so far.
    - `fall` is how far `total` stands below the highest it has been. The
      series starts at zero, so a strategy that only lost has fallen from zero.

    Only `net`, `total` and `fall` compare a paper run with a backtest. A paper
    fill's price holds the gap from the midpoint, so there the gap is in
    `before_cost`, and at a simulated close it is in the costs.
    """

    session: date
    before_cost: Decimal
    net: Decimal
    total: Decimal
    fall: Decimal


@dataclass(frozen=True)
class PositionResult:
    """One position, from flat to flat, whatever its count of fills, orders or legs.

    - `opened` and `closed` are the sessions of its first fill and of the fill
      that left it flat, and `closed` is `None` while it is open.
    - `before_cost` is the cash its fills moved, and `cost` what they were
      charged. An open position's also hold its shares at the last session's
      marks, and what closing it there would cost.

    A position is flat once every leg is at zero and no order that has begun to
    fill has a fill still to come. The fills show nothing of an order sent and not
    filled, so a reader that holds the journal takes a position's bounds from
    `journal/initial_risk.py`. The module docstring's section of the docs says how
    the two differ.
    """

    opened: date
    closed: date | None
    before_cost: Decimal
    cost: Decimal

    @property
    def net(self) -> Decimal:
        return exact_total("a position's result", (self.before_cost, -self.cost))

    @property
    def came_to(self) -> WonOrLost | None:
        """Whether it won or lost, or `None` while it is open."""
        if self.closed is None:
            return None
        if self.net == 0:
            return WonOrLost.EVEN
        return WonOrLost.WON if self.net > 0 else WonOrLost.LOST


class StrategyResult(NamedTuple):
    """A strategy's results over a span of sessions.

    - `days` holds one result for every session of the span, a flat one's of
      zero among them.
    - `positions` holds each position in the order they opened, the one still
      open last. Their `net` sums to the last day's `total`.
    - `booked` is the cash the broker's own records moved on the account, by
      their kind and a debit below zero, without the owner's own deposits and
      withdrawals. Such a record names no order and no strategy, so it is part of
      no result. The results hold each `charge` term's estimate of a fee, so adding
      the booked fee as well counts that estimate twice. A fee above it or that no
      term covers, and all interest and dividends, are in no result, so a strategy
      that is short or borrows can lose more than `net` and `fall` show.
    """

    days: tuple[DayResult, ...]
    positions: tuple[PositionResult, ...]
    booked: Mapping[RecordKind, Decimal]


class Sharpe(NamedTuple):
    """A Sharpe ratio a year, with what a reader needs to quote it.

    `ratio` is the mean of the daily results less `interest_rate`, over their
    standard deviation with the n − 1 divisor, scaled by the square root of
    `sessions_a_year`. Each daily result is simple, over the strategy's stated
    `gross`. `standard_error` is on the same yearly scale, and allows for one
    day's result depending on the last. `sessions` is the count of results.
    """

    ratio: float
    standard_error: float
    sessions: int
    gross: Decimal
    sessions_a_year: int
    interest_rate: float


def strategy_result(
    fills: Iterable[Fill],
    marks: Mapping[date, Mapping[InstrumentId, Decimal]],
    schedule: CostSchedule,
    first: date,
    last: date,
    *,
    held: Mapping[InstrumentId, Decimal],
    records: Iterable[BrokerRecord],
    later: Mapping[date, CostSchedule] | None = None,
) -> StrategyResult:
    """One strategy's net result for each session from `first` to `last`, or a halt.

    The strategy is flat as `first` opens. `fills` are its own and nobody
    else's, each counted in the session `SessionTable.opened_by` puts it in, and
    fills at one time keep the order they come in. `marks` gives each session's
    price of each instrument held after that session's fills. `held` is the
    shares the strategy's book holds after the last fill, which shows a fill
    left out here. A round trip left out whole changes no shares, so nothing here
    shows that. `schedule` comes from the cost model, which refuses a negative term
    and one that covers sales alone. `records` are the broker's own over the same
    span, by the UTC day of each one's `at`.

    `later` names the sessions on which another schedule takes over, each until the
    next one named. The session it names charges its fills and the trade that
    would close the position on the new one, so the estimate made the night before on
    the old one is taken back whole.

    It halts, naming the input, on each of these.

    1. A held instrument with no mark in a session, or one not above zero.
    2. Fills that do not come to the shares in `held`.
    3. A trade in an instrument with no term of a kind it is charged.
    4. A span with no session, a fill outside it, one listed twice, one for zero shares, one
       priced at or below zero, one that names no order, and one that carries a correction's id.
    5. A record of the broker's from outside the span, or listed twice.
    6. A day in `later` that is no session of the span, whose schedule nothing would charge.
    """
    sessions = [s.day for s in load_sessions().between(first, last)]
    if not sessions:
        raise Halt(f"there is no session from {first.isoformat()} to {last.isoformat()}")
    changes = {} if later is None else later
    if apart := sorted(set(changes) - set(sessions)):
        raise Halt(
            f"another schedule takes over on {apart[0].isoformat()}, which is no session of the "
            f"span from {first.isoformat()} to {last.isoformat()}"
        )
    placed = _by_session(fills, first, last)
    _hold_to(placed, held)
    booked = _booked(records, first, last)
    still_to_come: dict[str, int] = defaultdict(int)
    for fill in (fill for day in placed.values() for fill in day):
        still_to_come[fill.broker_order_id] += 1

    after_first = _without_fixed(schedule)
    begun: set[str] = set()
    working: set[str] = set()
    shares: dict[InstrumentId, Decimal] = {}
    cash = cost = before = total = peak = _ZERO
    days: list[DayResult] = []
    closed: list[PositionResult] = []
    position: _Open | None = None
    for day in sessions:
        if day in changes:
            schedule, after_first = changes[day], _without_fixed(changes[day])
        for fill in placed.get(day, ()):
            name = fill.broker_order_id
            moved = exact_product(f"the cash of fill {fill.fill_id}", -fill.qty, fill.price)
            # A fixed cost is charged once a trade, and an order is one trade however it fills.
            terms = after_first if name in begun else schedule
            charged = terms.estimate(fill.instrument, fill.qty, fill.price, _KINDS[fill.basis])
            begun.add(name)
            still_to_come[name] -= 1
            # An order that has begun to fill and has a fill still to come is working.
            (working.add if still_to_come[name] else working.discard)(name)
            shares[fill.instrument] = exact_total(
                f"the shares of {fill.instrument}",
                (shares.get(fill.instrument, _ZERO), fill.qty),
            )
            cash = exact_total("the cash moved", (cash, moved))
            cost = exact_total("the cost", (cost, charged))
            position = position or _Open(day)
            position.cash = exact_total("the position's cash", (position.cash, moved))
            position.cost = exact_total("the position's cost", (position.cost, charged))
            if not any(shares.values()) and not working:
                closed.append(PositionResult(position.opened, day, position.cash, position.cost))
                position = None
        open_shares = {i: qty for i, qty in shares.items() if qty != 0}
        prices = {i: _mark(marks, day, i) for i in open_shares}
        # The trade that would close each leg here, charged both kinds.
        to_close = exact_total(
            "the cost to close",
            (schedule.estimate(i, -qty, prices[i]) for i, qty in open_shares.items()),
        )
        value = worth("the position's value", _ZERO, open_shares, prices)
        now_before = exact_total("the result before cost", (cash, value))
        now_total = exact_total("the result", (now_before, -cost, -to_close))
        peak = max(peak, now_total)
        days.append(
            DayResult(
                session=day,
                before_cost=exact_total("a day's result before cost", (now_before, -before)),
                net=exact_total("a day's result", (now_total, -total)),
                total=now_total,
                fall=exact_total("the fall", (peak, -now_total)),
            )
        )
        before, total = now_before, now_total
    if position is not None:
        marked = exact_total("the open position", (position.cash, value))
        charged = exact_total("the open position's cost", (position.cost, to_close))
        closed.append(PositionResult(position.opened, None, marked, charged))
    return StrategyResult(tuple(days), tuple(closed), booked)


def sharpe_ratio(results: Sequence[Decimal | float], gross: Decimal) -> Sharpe:
    """The Sharpe ratio a year of daily results over a strategy's stated gross, or a halt.

    `results` is one figure for each session, in order, such as every
    `DayResult.net`. A flat session's zero is one of them.

    The standard error is the delta method's: each day's pull on the ratio is
    z − r(z² − 1)/2, where z is the day's result in standard deviations from the
    mean and r the ratio a day, as Lo's "The Statistics of Sharpe Ratios" (2002)
    derives it. The variance of the mean of those pulls is scaled by
    (1 + ρ)/(1 − ρ), where ρ is how far each day's pull repeats the one before.
    Four things make a ratio read better than it is.

    1. A dependence that lasts longer than that rate of fading, which the error
       does not see.
    2. A strategy that holds a position in few of the sessions, whose error runs small.
    3. Good days that follow good days, because the yearly scale is right only for
       days that do not depend on each other.
    4. Costs no result holds, such as interest, borrow fees and the dividends a short
       owes, and the interest rate of zero for a strategy that holds a position with
       the account's own cash.

    So a claim of significance takes a null built in blocks. `gross` stands for every
    session, so a reader whose strategy's size changed scales each result first.

    It halts on fewer than two results, on one that is no finite number, on a
    gross not above zero, on results that are all equal, and where the pulls
    come to nothing, since an error of zero would read as certainty.
    """
    if finite("the stated gross", gross) <= 0:
        raise Halt(f"the stated gross is {gross}, not above zero")
    n = len(results)
    if n < 2:
        raise Halt(f"there are {n} daily results, and a Sharpe ratio needs two")
    daily = [float(result) / float(gross) - INTEREST_RATE / SESSIONS_A_YEAR for result in results]
    if bad := [k for k, result in enumerate(daily) if not math.isfinite(result)]:
        raise Halt(f"daily result {bad[0] + 1} of {n} is not a finite number")
    if min(daily) == max(daily):
        raise Halt(f"the {n} daily results are all equal, so they have no spread to divide by")
    mean = math.fsum(daily) / n
    squares = math.fsum((result - mean) ** 2 for result in daily)
    ratio = mean / math.sqrt(squares / (n - 1))

    spread = math.sqrt(squares / n)
    a_day = mean / spread
    scores = [(result - mean) / spread for result in daily]
    pulls = [z - a_day * (z * z - 1) / 2 for z in scores]
    size = math.fsum(pull * pull for pull in pulls)
    if size < 1e-12 * n:
        raise Halt(f"the {n} daily results give their Sharpe ratio no standard error")
    repeats = math.fsum(a * b for a, b in zip(pulls, pulls[1:], strict=False)) / size
    error = math.sqrt(size / n * (1 + repeats) / (1 - repeats) / n)
    a_year = math.sqrt(SESSIONS_A_YEAR)
    return Sharpe(ratio * a_year, error * a_year, n, gross, SESSIONS_A_YEAR, INTEREST_RATE)


@dataclass
class _Open:
    """The position being counted, and what its fills have moved and been charged."""

    opened: date
    cash: Decimal = _ZERO
    cost: Decimal = _ZERO


def _by_session(fills: Iterable[Fill], first: date, last: date) -> dict[date, list[Fill]]:
    """The fills of each session, in time order, each checked."""
    table = load_sessions()
    seen: set[str] = set()
    placed: dict[date, list[Fill]] = defaultdict(list)
    for fill in sorted(fills, key=lambda fill: fill.at):
        who = f"fill {fill.fill_id} of {fill.instrument}"
        if fill.fill_id in seen:
            raise Halt(f"{who} is listed twice")
        seen.add(fill.fill_id)
        if not fill.broker_order_id:
            raise Halt(f"{who} names no order, so its fixed cost cannot be charged once")
        if fill.correction_id is not None:
            raise Halt(f"{who} carries a correction's id, and no result reads a correction")
        if finite(f"the shares of {who}", fill.qty) == 0:
            raise Halt(f"{who} is for zero shares")
        if finite(f"the price of {who}", fill.price) <= 0:
            raise Halt(f"{who} is priced at {fill.price}, not above zero")
        day = table.opened_by(fill.at).day
        if not first <= day <= last:
            raise Halt(
                f"{who} is of {day.isoformat()}, outside {first.isoformat()} to {last.isoformat()}"
            )
        placed[day].append(fill)
    return placed


def _booked(records: Iterable[BrokerRecord], first: date, last: date) -> dict[RecordKind, Decimal]:
    """What the broker booked by itself, for each kind it booked, each record checked.

    A record's date is the UTC day of its `at`. A broker that gives a bare day is read as
    that day's midnight, which is no moment of a session.
    """
    seen: set[str] = set()
    amounts: dict[RecordKind, list[Decimal]] = defaultdict(list)
    for record in records:
        who = f"the broker's record {record.record_id}"
        if record.record_id in seen:
            raise Halt(f"{who} is listed twice")
        seen.add(record.record_id)
        if not first <= record.at.date() <= last:
            raise Halt(
                f"{who} is dated {record.at.date().isoformat()}, outside "
                f"{first.isoformat()} to {last.isoformat()}"
            )
        if record.kind not in _OWNERS:
            amounts[record.kind].append(record.amount)
    return {kind: exact_total(f"the {kind} booked", found) for kind, found in amounts.items()}


def _without_fixed(schedule: CostSchedule) -> CostSchedule:
    """The terms an order's later fills are charged, whose fixed cost its first already paid."""
    return CostSchedule(
        {i: tuple(replace(t, fixed=_ZERO) for t in terms) for i, terms in schedule.terms.items()}
    )


def _mark(
    marks: Mapping[date, Mapping[InstrumentId, Decimal]], day: date, instrument: InstrumentId
) -> Decimal:
    price = marks.get(day, {}).get(instrument)
    if price is None:
        raise Halt(f"{instrument} is held on {day.isoformat()} and has no mark for that session")
    if finite(f"{instrument}'s mark for {day.isoformat()}", price) <= 0:
        raise Halt(f"{instrument}'s mark for {day.isoformat()} is {price}, not above zero")
    return price


def _hold_to(placed: Mapping[date, Iterable[Fill]], held: Mapping[InstrumentId, Decimal]) -> None:
    """Halt unless the fills come to the shares the strategy's book holds."""
    counted: dict[InstrumentId, list[Decimal]] = defaultdict(list)
    for fill in (fill for day in placed.values() for fill in day):
        counted[fill.instrument].append(fill.qty)
    for instrument in sorted({*counted, *held}):
        what = f"the shares of {instrument}"
        total = exact_total(what, counted.get(instrument, ()))
        holds = finite(what, held.get(instrument, _ZERO))
        if total != holds:
            raise Halt(
                f"the fills of {instrument} come to {total} shares and the strategy's book "
                f"holds {holds}, so a fill is missing or is not the strategy's"
            )
