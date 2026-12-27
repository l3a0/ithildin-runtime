"""A second gate, which lists every case of which open orders fill.

It shares no helper with `core` or `risk`. It reads a check's inputs as plain
figures, as fractions rather than decimals, enumerates each subset of the open
orders and the order itself, and gives the verdict those cases imply. It
assumes inputs that halt nothing, which its caller builds.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from fractions import Fraction
from itertools import chain, combinations
from zoneinfo import ZoneInfo

from ithildinruntime.core import GateInputs, OrderIntent, Snapshot, StressRecord

Cases = list[dict[str, Fraction]]


def _f(value: object) -> Fraction:
    return Fraction(str(value))


def _subsets(orders: list) -> list:
    return list(chain.from_iterable(combinations(orders, n) for n in range(len(orders) + 1)))


def _half_even(value: Fraction, places: int) -> Fraction:
    return Fraction(round(value * 10**places), 10**places)


@dataclass(frozen=True)
class Answer:
    approved: bool
    limit: str | None
    value: Fraction | None
    bound: Fraction | None
    missing_term: str | None
    adding: bool
    worst_loss: Fraction | None
    stress_move: Fraction
    loss: Fraction
    loss_bound: Fraction
    loss_past: bool
    past: tuple[tuple[str, Fraction, Fraction], ...]
    # Each instrument's least and most shares over every case, the order included.
    account: Mapping[str, tuple[Fraction, Fraction]]
    strategy: Mapping[str, tuple[Fraction, Fraction]]
    # The same with no order counted but the open ones.
    account_resting: Mapping[str, tuple[Fraction, Fraction]]
    strategy_resting: Mapping[str, tuple[Fraction, Fraction]]


def _split_ahead(snapshot: Snapshot, instrument: str, close: datetime) -> bool:
    """A split row whose first session is the session the close ends or later, on a bar it misses.

    A bar accounts for a split where its basis is `adjusted` and its source
    adjusted it on or after the split's first session, or where it is raw, on
    or after the split, and the split falls before the instrument's first
    covered session.
    """
    today = close.astimezone(ZoneInfo("America/New_York")).date()
    bars = snapshot.bars.get(instrument, {}).get("1d", ())
    covered = snapshot.splits.covered_from.get(instrument)

    def accounts(bar: object, first: date) -> bool:
        as_of = getattr(bar, "source_as_of", None)
        basis = getattr(bar, "basis", None)
        if basis == "adjusted" and as_of is not None and as_of >= first:
            return True
        session = getattr(bar, "session", None)
        return basis == "raw" and session >= first and covered is not None and first < covered

    return any(
        row.first_session >= today and not all(accounts(b, row.first_session) for b in bars)
        for row in snapshot.splits.rows.get(instrument, ())
    )


def answer(
    intent: OrderIntent,
    positions: Mapping[str, Mapping[str, object]],
    opens: list[OrderIntent],
    cash: object,
    in_doubt: tuple,
    snapshot: Snapshot,
    constraints: object,
    inputs: GateInputs,
    now: datetime,
    close: datetime,
    records: tuple[StressRecord, ...],
) -> Answer:
    caps, v = inputs.caps, _f(inputs.valuation.value)
    prices = {
        i: (_f(quote.bid) + _f(quote.ask)) / 2
        if (quote := snapshot.quotes.get(i)) is not None
        else _f(max(by["1d"], key=lambda b: b.session).close)
        for i, by in snapshot.bars.items()
    }

    # The largest of the caps' own move and of every record of the strategy whose leg it limits.
    move = _f(caps.stress_move)
    for r in records:
        same = r.strategy == constraints.strategy and r.leg in constraints.max_position
        if same and not r.withdrawn and _f(r.stress_move) > move:
            move = _f(r.stress_move)

    def start(strategy: str | None) -> dict[str, Fraction]:
        found = dict.fromkeys(prices, Fraction(0))
        for name, held in positions.items():
            for i, q in held.items():
                if strategy is None or name == strategy:
                    found[i] += _f(q)
        return found

    def cases(strategy: str | None, orders: list[OrderIntent], must: list[OrderIntent]) -> Cases:
        made = []
        for filled in _subsets(orders):
            here = start(strategy)
            for o in (*filled, *must):
                here[o.instrument] += _f(o.qty)
            made.append(here)
        return made

    mine = [o for o in opens if o.strategy == intent.strategy]
    q, i = _f(intent.qty), intent.instrument

    # Adding or reducing, case by case over which of the other orders fill.
    reduces = True
    for strategy, orders in ((intent.strategy, mine), (None, opens)):
        for case in cases(strategy, orders, []):
            was, now_is = case[i], case[i] + q
            shrinks = abs(now_is) < abs(was) and was * now_is >= 0
            reduces = reduces and shrinks
    adding = not reduces

    def position(case: dict[str, Fraction]) -> Fraction:
        return abs(case[i])

    def gross(case: dict[str, Fraction]) -> Fraction:
        return sum((abs(case[k]) * prices[k] for k in prices), Fraction(0))

    def net(case: dict[str, Fraction]) -> Fraction:
        return abs(sum((case[k] * prices[k] for k in prices), Fraction(0)))

    bounds = {
        "max_position": min(_f(constraints.max_position[i]), _f(caps.max_position[i])),
        "max_gross": min(_f(constraints.max_gross), _f(caps.max_gross)),
        "max_net": min(
            _f(constraints.max_net),
            Fraction(math.floor(_f(caps.share) * v / move * 10**4), 10**4),
        ),
    }
    every = cases(None, [*opens, intent], [])
    before = cases(None, opens, [])
    further, refusing = {}, {}
    for name, figure in (("max_position", position), ("max_gross", gross), ("max_net", net)):
        bound = bounds[name]
        further[name] = max(figure(case) for case in every)
        if adding:
            if further[name] > bound:
                refusing[name] = further[name]
        else:
            # Each case of the other orders, with the order filled and without it.
            grown = []
            for case in before:
                after = dict(case)
                after[i] += q
                if figure(after) > bound and figure(after) > figure(case):
                    grown.append(figure(after))
            if grown:
                refusing[name] = max(grown)

    worst = None
    if intent.strategy:
        worst = sum(
            (
                max(abs(c[k]) for c in cases(intent.strategy, [*mine, intent], []))
                * prices[k]
                * move
                for k in prices
            ),
            Fraction(0),
        )
        worst = Fraction(math.ceil(worst * 10**4), 10**4)

    def ends(all_cases: Cases) -> dict[str, tuple[Fraction, Fraction]]:
        return {k: (min(c[k] for c in all_cases), max(c[k] for c in all_cases)) for k in prices}

    held = start(None)
    loss = v - _f(cash) - sum((held[k] * prices[k] for k in prices), Fraction(0))
    stop = min(_f(constraints.loss_stop), _f(caps.loss_stop))
    cutoff = max(constraints.moc_cutoff, caps.moc_cutoff)
    left = Fraction((close - now).days * 86400 + (close - now).seconds) + Fraction(
        (close - now).microseconds, 10**6
    )
    most = min(_f(constraints.max_order_qty[i]), _f(caps.max_order_qty[i]))
    count = min(constraints.max_open_orders, caps.max_open_orders)
    minutes = left / 60

    # A close lets out one of its own orders, field by field, that shrinks both books in every case.
    close_ = inputs.close_entry
    fields = ("client_order_id", "strategy", "instrument", "qty", "type", "time_in_force")
    closes = (
        close_ is not None
        and reduces
        and close_.strategy == intent.strategy
        and any(all(getattr(o, f) == getattr(intent, f) for f in fields) for o in close_.orders)
    )

    stopped = {"absent": False, "fired": not closes, "unreadable": True}[str(inputs.stop)]
    ladder = [
        ("close_entry", close_ is not None and not closes, None, None),
        ("stop", stopped, None, None),
        ("in_doubt", i in in_doubt, None, None),
        ("position", intent.strategy == "", None, None),
        ("max_order_qty", abs(q) > most, abs(q), most),
        *((n, n in refusing, refusing.get(n), bounds[n]) for n in ("max_position", "max_gross")),
        ("max_open_orders", len(opens) + 1 > count, Fraction(len(opens) + 1), Fraction(count)),
        ("max_net", "max_net" in refusing, refusing.get("max_net"), bounds["max_net"]),
        ("loss_stop", loss > stop and not closes, loss, stop),
        ("split", adding and _split_ahead(snapshot, i, close), None, None),
        (
            "moc_cutoff",
            str(intent.type) == "market_on_close" and minutes < cutoff,
            minutes,
            Fraction(cutoff),
        ),
    ]
    named = next((row for row in ladder if row[1]), None)
    return Answer(
        approved=named is None,
        limit=named[0] if named else None,
        value=_half_even(named[2], 9) if named and named[2] is not None else None,
        bound=_half_even(named[3], 9) if named and named[3] is not None else None,
        missing_term="position" if named and named[0] == "position" else None,
        adding=adding,
        worst_loss=worst,
        stress_move=move,
        loss=_half_even(loss, 4),
        loss_bound=_half_even(stop, 4),
        loss_past=loss > stop,
        past=tuple(
            (n, _half_even(further[n], 9), _half_even(bounds[n], 9))
            for n in ("max_position", "max_gross", "max_net")
            if further[n] > bounds[n]
        ),
        account=ends(every),
        strategy=ends(cases(intent.strategy, [*mine, intent], [])),
        account_resting=ends(before),
        strategy_resting=ends(cases(intent.strategy, mine, [])),
    )
