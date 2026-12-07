"""A drill's model: hold one share of one instrument on every second session, and none between.

A drill that needs an order resting at the broker after a decision cannot wait
for a strategy that sends one only when the market moves it. On 2026-12-07
chan_bollinger's z-score was 0.06 and the account was flat, so its decision
sent nothing and the late-cancel drill could not run. This model's target
changes at every session, so each decision sends one order, through the one
order path, the risk gate and the journal like any other. A session whose order
was cancelled, refused or never sent leaves the book unchanged, so the next
decision finds nothing to change and sends nothing.

The section looks like this.

    [alpha]
    model = "alternate"
    instrument = "GLD"
    held_on = 2026-12-08

`instrument` is the leg the basket holds one share of per unit. Every other
instrument of the strategy is a leg of zero shares. `held_on` is a session on
which the target holds the basket. The target then holds none on the session
after it, holds the basket again on the one after that, and so on, before and
after `held_on` alike. The model counts sessions in the exchange's calendar,
so a weekend or a holiday between two sessions changes nothing: each decision
sends one order whatever the days between.

A section halts the model, naming the strategy and the key, on each of these.

1. A key this form lacks, or one it has and the section does not.
2. An `instrument` that is no text, or one the strategy does not trade.
3. A `held_on` that is no date, or a date the session table holds no session on.

A decision halts, naming the strategy, where the calendar holds no session that
opened by the decision.

The model reads no price and no bar, and no clock, mode or book. Data's stage
still runs first, and a halt there is passed on before the model runs. Sizing
marks every leg at the decision, so a missing price halts the decision there.
Its one signal, `held`, is 1 or 0 and names the decision's own session as the
sessions it read, because what it read is that session's place in the calendar.
"""

from __future__ import annotations

from datetime import date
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

__all__ = ["Alternate", "held"]

_KEYS = frozenset(("model", "instrument", "held_on"))


def held(held_on: date, day: date) -> bool:
    """Whether the target holds the basket on the session `day`.

    It does where an even number of sessions lie between `held_on` and `day`,
    counting from the earlier to the later, so `held_on` itself holds. Both
    must be sessions.
    """
    first, last = sorted((held_on, day))
    return len(load_sessions().between(first, last)) % 2 == 1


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
        held_on = section["held_on"]
        # A datetime is a date to Python, and no session.
        if type(held_on) is not date:
            raise refuse(f"has held_on = {held_on!r}, which is not a date")
        try:
            load_sessions().session(held_on)
        except Halt as halt:
            raise refuse(f"has held_on = {held_on.isoformat()}: {halt.reason}") from None
        self._strategy = strategy.name
        self._instrument = InstrumentId(instrument)
        self._instruments = tuple(InstrumentId(i) for i in strategy.instruments)
        self._held_on = held_on

    def forecast(self, snapshot: Snapshot) -> ForecastSet:
        """One share of the instrument on a session that holds, and none on the next."""
        try:
            own = load_sessions().opened_by(snapshot.decision_at).day
        except Halt as halt:
            raise Halt(
                f"strategy {self._strategy} cannot place its decision on a session: {halt.reason}"
            ) from None
        holds = held(self._held_on, own)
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
