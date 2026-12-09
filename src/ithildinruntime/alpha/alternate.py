"""A drill's model: hold one share of one instrument after every second decision of a session.

A drill that needs an order resting at the broker after a decision cannot wait
for a strategy that sends one only when the market moves it. On 2026-12-07
chan_bollinger's z-score was 0.06 and the account was flat, so its decision
sent nothing and the late-cancel drill could not run. This model's target
changes at every decision, so each decision sends one order, through the one
order path, the risk gate and the journal like any other, and a fault in the
path shows within the hour it happens. A decision whose order was cancelled,
refused or never sent leaves the book unchanged, so the next decision finds
nothing to change and sends nothing.

The section looks like this.

    [alpha]
    model = "alternate"
    instrument = "GLD"
    after_open = 30
    every = 20

`instrument` is the leg the basket holds one share of per unit. Every other
instrument of the strategy is a leg of zero shares. `after_open` is how many
minutes after its session's open a session's first decision falls, and `every`
the minutes between two decisions. Both count from the open, because a
strategy's file holds no time on the exchange's clock, as `core/strategy.py`
says. A decision's index is its time less the open and `after_open`, divided by
`every`, so the first decision of a session has index 0. The target holds the
basket at an even index and none at an odd one. The deployment's schedule
states the same times on the exchange's clock, and a test holds the two equal,
because the strategy's hash covers this file and not the schedule. With the
open at 09:30 New York time, a full day's decisions fall at 10:00, 10:20 and so
on to 15:40, index 17, so the session ends flat. A half day's run to 12:40,
index 8, so that session ends holding the basket, and the next session's first
decision finds its target met.

A section halts the model, naming the strategy and the key, on each of these.

1. A key this form lacks, or one it has and the section does not.
2. An `instrument` that is no text, or one the strategy does not trade.
3. An `after_open` that is no whole number of minutes, or one below 0.
4. An `every` that is no whole number of minutes above 0.

A decision halts, naming the strategy, where the calendar holds no session that
opened by the decision, or where its time is before the first or off the grid
that `after_open` and `every` draw, because a schedule that names such a time is
not the one this model was written for.

The model reads no price and no bar, and no clock, mode or book. Data's stage
still runs first, and a halt there is passed on before the model runs. Sizing
marks every leg at the decision, so a missing price halts the decision there.
Its one signal, `held`, is 1 or 0 and names the decision's own session as the
sessions it read, because what it read is the decision's place in that session.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

from ithildinruntime.core import (
    Basket,
    Forecast,
    ForecastSet,
    Halt,
    InstrumentId,
    Signal,
    Snapshot,
    StrategyConfig,
    load_sessions,
)

from .bollinger import SECTION

__all__ = ["Alternate", "index"]

_KEYS = frozenset(("model", "instrument", "after_open", "every"))


def index(opened: datetime, after_open: int, every: int, at: datetime) -> int | None:
    """A decision's place in its session, from 0, or None where it is off the grid.

    `opened` is the open of the decision's session and `at` the decision, both
    UTC. It is on the grid where it is `after_open` minutes after the open, or a
    whole number of `every` minutes after that, to the microsecond.
    """
    since = at - opened - timedelta(minutes=after_open)
    step = timedelta(minutes=every)
    if since < timedelta(0) or since % step:
        return None
    return since // step


def _minutes(value: object) -> bool:
    """Whether a value is a whole number of minutes, which a bool is not, though it is an int."""
    return type(value) is int


class Alternate:
    """One drill strategy's alternating target, which implements `core.AlphaModel`."""

    def __init__(self, strategy: StrategyConfig) -> None:
        section = strategy.section(SECTION)

        def refuse(what: str) -> Halt:
            return Halt(
                f"strategy {strategy.name}'s configuration {strategy.source} has an "
                f"[{SECTION}] section that {what}"
            )

        if missing := sorted(_KEYS - set(section)):
            raise refuse(f"states no {', '.join(missing)}")
        if unknown := sorted(set(section) - _KEYS):
            raise refuse(f"holds {', '.join(unknown)}, which this model does not have")
        instrument = section["instrument"]
        if not isinstance(instrument, str) or instrument not in strategy.instruments:
            raise refuse(
                f"has instrument = {instrument!r}, which is not one of the strategy's "
                f"instruments, {', '.join(strategy.instruments)}"
            )
        after_open = section["after_open"]
        if not _minutes(after_open) or after_open < 0:
            raise refuse(
                f"has after_open = {after_open!r}, which is not a whole number of minutes from 0"
            )
        every = section["every"]
        if not _minutes(every) or every <= 0:
            raise refuse(f"has every = {every!r}, which is not a whole number of minutes above 0")
        self._strategy = strategy.name
        self._instrument = InstrumentId(instrument)
        self._instruments = tuple(InstrumentId(i) for i in strategy.instruments)
        self._after_open = after_open
        self._every = every

    def forecast(self, snapshot: Snapshot) -> ForecastSet:
        """One share of the instrument at an even index of the session, and none at an odd one."""
        at = snapshot.decision_at
        try:
            session = load_sessions().opened_by(at)
        except Halt as halt:
            raise Halt(
                f"strategy {self._strategy} cannot place its decision on a session: {halt.reason}"
            ) from None
        own = session.day
        place = index(session.open, self._after_open, self._every, at)
        if place is None:
            raise Halt(
                f"strategy {self._strategy} decides at {at.isoformat()}, which is not "
                f"{self._after_open} minutes after the open of its session of {own.isoformat()}, "
                f"{session.open.isoformat()}, or a whole number of {self._every} minutes after that"
            )
        holds = place % 2 == 0
        legs = {i: Decimal(1) if i == self._instrument else Decimal(0) for i in self._instruments}
        return ForecastSet(
            forecasts=(
                Forecast(
                    strategy=self._strategy,
                    basket=Basket(legs),
                    direction=1 if holds else 0,
                    horizon_sessions=1,
                    confidence=Decimal(1),
                ),
            ),
            signals=(Signal("held", Decimal(1 if holds else 0), own, own),),
        )
