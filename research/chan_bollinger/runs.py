"""`chan_bollinger` traded over its in-sample closes, and each variant rule 4 asks for.

No rule of the strategy is written here a second time. Each decision is the platform's own
`BollingerSpread` run on a snapshot of the closes, each target is portfolio construction's
`size` with every limit out of reach, and each result is `core.strategy_result`'s at the cost
model's schedule. This module fills each target at the close it was decided on, because a run
through the whole platform takes minutes. It also alters a run where a rule of the log asks
for one: `late` delays the shares, `dearer` raises the costs and `untimed` holds a constant share.
"""

from __future__ import annotations

import csv
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import numpy as np
from tests.support import gates
from tests.support.spreads import bar, snapshot

from ithildinruntime.alpha import BollingerSpread
from ithildinruntime.core import (
    STRATEGIES,
    CostSchedule,
    Fill,
    FillBasis,
    Forecast,
    Halt,
    InstrumentId,
    StrategyResult,
    load_sessions,
    load_strategies,
    strategy_result,
)
from ithildinruntime.cost import LinearCostModel
from ithildinruntime.portfolio import size
from ithildinruntime.portfolio.sizing import gross

GLD, USO = InstrumentId("GLD"), InstrumentId("USO")
LEGS = (GLD, USO)
FIRST, LAST = date(2006, 4, 26), date(2012, 4, 9)
FIRST_DECISION = date(2006, 6, 21)
(STRATEGY,) = load_strategies(STRATEGIES, ["chan_bollinger"])
G = gross(STRATEGY)
STEP = Decimal("0.000000001")
STRESS = 5
# The bars a decision reads, and more where a neighbour's take longer to settle the unit held.
LOOKBACKS = (STRATEGY.sections["data"]["lookback"], 250)

type Closes = dict[date, dict[InstrumentId, Decimal]]


@dataclass(frozen=True)
class Settings:
    """The four settings the band reads."""

    hedge: int = 20
    band: int = 20
    entry: Decimal = Decimal(1)
    exit_at: Decimal = Decimal(0)


NEIGHBOURS = {
    "windows of 15 sessions": Settings(15, 15),
    "windows of 25 sessions": Settings(25, 25),
    "entry at 0.75": Settings(entry=Decimal("0.75")),
    "entry at 1.25": Settings(entry=Decimal("1.25")),
    "exit at -0.25": Settings(exit_at=Decimal("-0.25")),
    "exit at 0.25": Settings(exit_at=Decimal("0.25")),
}


@dataclass(frozen=True)
class Decision:
    """One session's forecast, the z-score behind it and the most bars it was let read."""

    session: date
    forecast: Forecast
    z: Decimal
    lookback: int = LOOKBACKS[0]

    @property
    def unit(self) -> int:
        """1 to hold the spread long after the session's close, -1 short and 0 flat."""
        return self.forecast.direction


@dataclass(frozen=True)
class Run:
    """One way of trading the window, as the arrays the simulations read.

    Row t of `dollars` is what each leg was worth as session t opened, at the close before
    it, and row t of `changes` is each leg's move over session t. So `before` is their
    product, summed over the legs.
    """

    sessions: tuple[date, ...]
    dollars: np.ndarray
    changes: np.ndarray
    before: np.ndarray
    net: np.ndarray
    result: StrategyResult

    @property
    def cost(self) -> np.ndarray:
        return self.before - self.net


def read_closes(folder: Path) -> Closes:
    """GLD's and USO's closes from the two saved files, refusing any later than the window."""
    found: Closes = {}
    for leg in LEGS:
        with (folder / f"{leg.lower()}.csv").open(encoding="utf-8", newline="") as file:
            rows = csv.reader(file)
            # The file opens on three rows of names: the fields, the instrument and the date's.
            names, tickers, _ = (next(rows) for _ in range(3))
            if names[:2] != ["Price", "Close"] or tickers[1] != leg:
                raise ValueError(
                    f"{leg.lower()}.csv opens with {names[:2]} of {tickers[1]}, not a date and "
                    f"{leg}'s close"
                )
            for row in rows:
                day, close = date.fromisoformat(row[0]), Decimal(row[1])
                if not close.is_finite() or close <= 0:
                    raise ValueError(f"{leg} closed at {close} on {day}")
                if leg in found.setdefault(day, {}):
                    raise ValueError(f"{leg} has two closes on {day}")
                found[day][leg] = close
    days = sorted(found)
    window = {s.day for s in load_sessions().between(FIRST, LAST)}
    if apart := sorted(window.symmetric_difference(days)):
        what = "a session with no close" if apart[0] in window else "not in the in-sample window"
        raise ValueError(f"{apart[0]} is {what}")
    if short := [day for day in days if len(found[day]) != len(LEGS)]:
        raise ValueError(f"{short[0]} has no close of both legs")
    return {day: found[day] for day in days}


def model(settings: Settings) -> BollingerSpread:
    """The platform's alpha model, with the four settings in place of the tracked ones."""
    changed = {
        "hedge_sessions": settings.hedge,
        "band_sessions": settings.band,
        "entry": settings.entry,
        "exit": settings.exit_at,
    }
    alpha = {**STRATEGY.sections["alpha"], **changed}
    return BollingerSpread(replace(STRATEGY, sections={**STRATEGY.sections, "alpha": alpha}))


def decide(closes: Closes, settings: Settings = Settings()) -> list[Decision]:  # noqa: B008
    """Each decision from `FIRST_DECISION`, or from the first the settings can make."""
    alpha = model(settings)
    days = list(closes)
    gold, oil = ([bar(leg, day, closes[day][leg]) for day in days] for leg in LEGS)
    made: list[Decision] = []
    for n, day in enumerate(days):
        if day < FIRST_DECISION:
            continue
        for lookback in LOOKBACKS:
            window = slice(max(0, n + 1 - lookback), n + 1)
            try:
                found = alpha.forecast(snapshot(gold[window], oil[window]))
            except Halt:
                continue
            (forecast,) = found.forecasts
            (z,) = (signal.value for signal in found.signals if signal.name == "z_score")
            made.append(Decision(day, forecast, z, lookback))
            break
        else:
            # Early on, too few sessions have passed for the settings to decide.
            if made:
                raise ValueError(f"the strategy halts on {day}")
    return made


def targets(closes: Closes, decisions: Iterable[Decision]) -> dict[date, dict]:
    """The shares portfolio construction asks for at each decision, no limit near enough to cut."""
    asked, days = {}, list(closes)
    limits = gates.constraints(strategy=STRATEGY.name)
    for made in decisions:
        before = days[days.index(made.session) - 1]
        gold, oil = ([bar(i, day, closes[day][i]) for day in (before, made.session)] for i in LEGS)
        caps = gates.caps(share_step=STEP, stress_through=before)
        target, _ = size(
            STRATEGY,
            (STRATEGY.name,),
            made.forecast,
            snapshot(gold, oil),
            gates.book(),
            limits,
            caps,
            gates.valuation(session=before),
            gates.fitting(limits, caps),
        )
        asked[made.session] = dict(target.shares)
    return asked


def trade(
    closes: Closes, asked: Mapping[date, Mapping[InstrumentId, Decimal]], schedule: CostSchedule
) -> Run:
    """Fill each session's target at its close, and work out every session's result.

    A session with no target keeps what it held.
    """
    days = [day for day in closes if day >= FIRST_DECISION]
    table = {s.day: s for s in load_sessions().between(FIRST_DECISION, LAST)}
    held = dict.fromkeys(LEGS, Decimal(0))
    fills: list[Fill] = []
    dollars, changes = [], []
    before = closes[max(day for day in closes if day < FIRST_DECISION)]
    for day in days:
        dollars.append([float(held[i] * before[i]) for i in LEGS])
        changes.append([float(closes[day][i] / before[i] - 1) for i in LEGS])
        for i in LEGS:
            if qty := asked.get(day, held)[i] - held[i]:
                at = table[day].close
                name = f"{day.isoformat()}-{i}"
                fills.append(
                    Fill(
                        fill_id=name,
                        correction_id=None,
                        broker_order_id=name,
                        client_order_id=None,
                        instrument=i,
                        qty=qty,
                        price=closes[day][i],
                        at_text=at.isoformat(),
                        at=at,
                        received_at=at,
                        excess_places=(),
                        basis=FillBasis.SIGNAL_CLOSE,
                    )
                )
                held[i] += qty
        before = closes[day]
    result = strategy_result(fills, closes, schedule, days[0], LAST, held=held, records=())
    return Run(
        tuple(days),
        np.array(dollars),
        np.array(changes),
        np.array([float(d.before_cost) for d in result.days]),
        np.array([float(d.net) for d in result.days]),
        result,
    )


def late(asked: Mapping[date, Mapping], days: Sequence[date], sessions: int = 1) -> dict:
    """The same shares, each asked for so many sessions after its own decision."""
    places = {day: n for n, day in enumerate(days)}
    return {
        days[places[day] + sessions]: shares
        for day, shares in asked.items()
        if places[day] + sessions < len(days)
    }


def dearer(schedule: CostSchedule, times: int = STRESS) -> CostSchedule:
    """Every rate of every term, so many times over."""
    return CostSchedule(
        {
            i: tuple(
                replace(
                    t,
                    fixed=t.fixed * times,
                    per_share=t.per_share * times,
                    per_dollar=t.per_dollar * times,
                )
                for t in terms
            )
            for i, terms in schedule.terms.items()
        }
    )


def untimed(closes: Closes, asked: Mapping[date, Mapping]) -> tuple[dict, dict]:
    """The average signed share of G in each leg, and the shares that hold it every session."""
    days = [day for day in closes if day >= FIRST_DECISION]
    shares = {i: sum(asked[day][i] * closes[day][i] for day in days) / len(days) / G for i in LEGS}
    held = {day: {i: (shares[i] * G / closes[day][i]).quantize(STEP) for i in LEGS} for day in days}
    return shares, held


@dataclass(frozen=True)
class Runs:
    """The strategy as it is, and each run beside it."""

    closes: Closes
    decisions: list[Decision]
    asked: dict[date, dict]
    schedule: CostSchedule
    base: Run
    late: Run
    dearer: Run
    untimed: Run
    exposure: dict[InstrumentId, Decimal]
    neighbours: dict[str, Run]


def trade_all(closes: Closes) -> Runs:
    schedule = LinearCostModel(STRATEGY).stated()
    decisions = decide(closes)
    asked = targets(closes, decisions)
    days = [day for day in closes if day >= FIRST_DECISION]
    exposure, steady = untimed(closes, asked)
    return Runs(
        closes=closes,
        decisions=decisions,
        asked=asked,
        schedule=schedule,
        base=trade(closes, asked, schedule),
        late=trade(closes, late(asked, days), schedule),
        dearer=trade(closes, asked, dearer(schedule)),
        untimed=trade(closes, steady, schedule),
        exposure=exposure,
        neighbours={
            name: trade(closes, targets(closes, decide(closes, settings)), schedule)
            for name, settings in NEIGHBOURS.items()
        },
    )
