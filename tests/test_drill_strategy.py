"""The drill strategy: one share of GLD on every second session, so each decision sends one order.

A session after one whose order was cancelled, refused or never sent finds nothing to change.

`alpha/alternate.py` holds the model, `strategies/drill_rest.toml` the tracked
file, and `core/accounts.py` the rule that no live account lists it.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from decimal import ROUND_DOWN, Decimal

import pytest

from ithildinruntime.alpha import MODELS, Alternate, build_model
from ithildinruntime.alpha.alternate import held
from ithildinruntime.core import (
    ACCOUNTS,
    DRILL_STRATEGIES,
    STRATEGIES,
    STRESS_MOVES,
    Account,
    BeforeClose,
    Halt,
    InstrumentId,
    Mode,
    OrderType,
    TargetPortfolio,
    TimeInForce,
    load_records,
    load_sessions,
    load_strategies,
    parse_strategy,
    to_utc,
)
from ithildinruntime.execution.orders import order_type, plan_orders
from ithildinruntime.portfolio.sizing import size
from ithildinruntime.risk.model import LimitRisk
from ithildinruntime.runtime.deployment import ENVIRONMENTS, Deployment, Environment
from tests.support.gates import book, caps, d, snapshot, valuation

GLD, USO = InstrumentId("GLD"), InstrumentId("USO")
TABLE = load_sessions()
HELD_ON = date(2026, 12, 8)
(DRILL,) = load_strategies(STRATEGIES, ["drill_rest"])
RECORDS = load_records(STRESS_MOVES)
(RECORD,) = (r for r in RECORDS if r.strategy == "drill_rest")


def section(alpha: str, instruments: str = '["GLD", "USO"]') -> str:
    return f"instruments = {instruments}\n[alpha]\n{alpha}\n"


def model(alpha: str, **kw: str) -> Alternate:
    return Alternate(parse_strategy("drill", section(alpha, **kw).encode()))


WRITTEN = 'model = "alternate"\ninstrument = "GLD"\nheld_on = 2026-12-08'


def decision(day: date) -> object:
    return to_utc(day, BeforeClose(20), TABLE)


# The parity


def test_consecutive_sessions_alternate_across_weekends_and_holidays() -> None:
    """Every pair of neighbouring sessions differs, across weekends, Christmas and New Year."""
    days = [s.day for s in TABLE.between(date(2026, 11, 2), date(2027, 1, 29))]
    holds = [held(HELD_ON, day) for day in days]
    assert date(2026, 12, 25) not in days and date(2027, 1, 1) not in days
    assert all(a != b for a, b in zip(holds, holds[1:], strict=False))
    assert held(HELD_ON, HELD_ON)
    assert not held(HELD_ON, date(2026, 12, 9)) and not held(HELD_ON, date(2026, 12, 7))
    # Friday 2026-12-11 holds none, and Monday 2026-12-14, the next session, holds.
    assert not held(HELD_ON, date(2026, 12, 11)) and held(HELD_ON, date(2026, 12, 14))


def test_the_forecast_follows_the_decisions_session() -> None:
    drill = model(WRITTEN)
    holding = drill.forecast(snapshot({GLD: 400, USO: 75}, at=decision(HELD_ON), day=HELD_ON))
    (made,) = holding.forecasts
    assert (made.strategy, made.direction, dict(made.basket.legs)) == (
        "drill",
        1,
        {GLD: Decimal(1), USO: Decimal(0)},
    )
    (signal,) = holding.signals
    assert (signal.name, signal.value, signal.first_session, signal.last_session) == (
        "held",
        Decimal(1),
        HELD_ON,
        HELD_ON,
    )
    after = TABLE.after(HELD_ON).day
    flat = drill.forecast(snapshot({GLD: 400, USO: 75}, at=decision(after), day=after))
    assert flat.forecasts[0].direction == 0 and flat.signals[0].value == 0
    # A flat forecast still names both legs, so a target writes each as zero.
    assert set(flat.forecasts[0].basket.legs) == {GLD, USO}


# The section

REFUSED = {
    "no-held-on": ('model = "alternate"\ninstrument = "GLD"', "states no held_on"),
    "an-unknown-key": (WRITTEN + "\nentry = 1", "holds entry, which this model does not have"),
    "an-untraded-instrument": (
        'model = "alternate"\ninstrument = "SPY"\nheld_on = 2026-12-08',
        "has instrument = 'SPY', which is not one of the strategy's instruments, GLD, USO",
    ),
    "an-instrument-of-no-text": (
        'model = "alternate"\ninstrument = 1\nheld_on = 2026-12-08',
        "has instrument = 1, which is not one of",
    ),
    "a-held-on-of-no-date": (
        'model = "alternate"\ninstrument = "GLD"\nheld_on = "2026-12-08"',
        "has held_on = '2026-12-08', which is not a date",
    ),
    "a-held-on-with-a-time": (
        'model = "alternate"\ninstrument = "GLD"\nheld_on = 2026-12-08T15:40:00',
        "a local datetime with no offset",
    ),
    "a-held-on-with-an-offset": (
        'model = "alternate"\ninstrument = "GLD"\nheld_on = 2026-12-08T15:40:00Z',
        "which is not a date",
    ),
    "a-held-on-of-a-weekend": (
        'model = "alternate"\ninstrument = "GLD"\nheld_on = 2026-12-06',
        "has held_on = 2026-12-06: the session table holds no session on 2026-12-06",
    ),
}


@pytest.mark.parametrize(("alpha", "why"), REFUSED.values(), ids=REFUSED.keys())
def test_a_section_the_model_refuses_halts_naming_the_key(alpha, why) -> None:
    with pytest.raises(Halt) as raised:
        model(alpha)
    assert raised.value.reason.startswith("strategy drill's configuration drill.toml ")
    assert why in raised.value.reason


def test_a_decision_the_calendar_cannot_place_halts() -> None:
    late = snapshot({GLD: 400, USO: 75}, at=decision(HELD_ON).replace(year=2030), day=HELD_ON)
    with pytest.raises(Halt, match="strategy drill cannot place its decision on a session"):
        model(WRITTEN).forecast(late)


# The tracked file, end to end through sizing and the plan of orders


def test_the_tracked_file_builds_this_model_and_its_record_shares_chans_vintage() -> None:
    assert type(build_model(DRILL)) is MODELS["alternate"] is Alternate
    (chan,) = (r for r in RECORDS if r.strategy == "chan_bollinger")
    assert replace(RECORD, strategy="chan_bollinger") == chan


def target(day: date, holds: dict[InstrumentId, object] | None = None) -> dict[InstrumentId, str]:
    """The tracked file's target on `day`, sized under caps that name its record."""
    owners = caps(
        stress_vintage=RECORD.vintage,
        stress_through=RECORD.through,
        stress_move=RECORD.stress_move,
    )
    marked = snapshot({GLD: 400, USO: 75}, at=decision(day), day=day)
    v = valuation(session=TABLE.before(day).day)
    owned = book({"drill_rest": holds} if holds else None)
    limits = LimitRisk(DRILL, RECORDS).constraints(owned, marked, owners, v)
    (forecast,) = build_model(DRILL).forecast(marked).forecasts
    made, _ = size(DRILL, ("drill_rest",), forecast, marked, owned, limits, owners, v, RECORDS)
    return {i: str(q) for i, q in made.shares.items()}


def test_a_session_that_holds_sizes_to_one_share_and_the_next_to_none() -> None:
    assert target(HELD_ON) == {GLD: "1", USO: "0"}
    assert target(TABLE.after(HELD_ON).day, {GLD: 1}) == {GLD: "0", USO: "0"}


def sized_at(price: Decimal) -> TargetPortfolio:
    owners = caps(
        stress_vintage=RECORD.vintage, stress_through=RECORD.through, stress_move=RECORD.stress_move
    )
    marked = snapshot({GLD: price, USO: 75}, at=decision(HELD_ON), day=HELD_ON)
    v = valuation(session=TABLE.before(HELD_ON).day)
    limits = LimitRisk(DRILL, RECORDS).constraints(book(), marked, owners, v)
    (forecast,) = build_model(DRILL).forecast(marked).forecasts
    made, _ = size(DRILL, ("drill_rest",), forecast, marked, book(), limits, owners, v, RECORDS)
    return made


# The highest price, to the cent, at which one share of GLD and one stress move fit in G.
EDGE = (Decimal(DRILL.section("risk")["max_gross"]) / (1 + RECORD.stress_move)).quantize(
    Decimal("0.01"), rounding=ROUND_DOWN
)


@pytest.mark.parametrize("price", [d(100), d(400), d(1400), EDGE])
def test_one_share_fits_while_gld_is_below_g_over_one_plus_the_stress_move(price) -> None:
    """The file's comment says one share fits while GLD is below about 1,484 dollars."""
    assert EDGE == Decimal("1484.74")
    assert sized_at(price).shares[GLD] == 1


def test_a_cent_above_the_edge_halts_rather_than_trading_nothing() -> None:
    with pytest.raises(Halt, match="its target is zero shares in every leg"):
        sized_at(EDGE + Decimal("0.01"))


def test_the_risk_model_reads_the_files_limits_of_one_share_two_orders_and_200_dollars() -> None:
    """Each limit the file's comment names, as the risk model reads it under loose caps."""
    owners = caps(
        stress_vintage=RECORD.vintage, stress_through=RECORD.through, stress_move=RECORD.stress_move
    )
    marked = snapshot({GLD: 400, USO: 75}, at=decision(HELD_ON), day=HELD_ON)
    v = valuation(session=TABLE.before(HELD_ON).day)
    read = LimitRisk(DRILL, RECORDS).constraints(book(), marked, owners, v)
    assert (dict(read.max_order_qty), dict(read.max_position)) == ({GLD: 1, USO: 0},) * 2
    # G, the gross the target is sized to, is max_gross and max_net, as the comment says.
    assert Decimal(DRILL.section("portfolio")["gross"]) == read.max_gross == read.max_net
    assert (read.max_gross, read.max_net, read.max_open_orders, read.loss_stop) == (
        2000,
        2000,
        2,
        200,
    )


def test_every_decision_plans_exactly_one_order_of_one_share() -> None:
    """Held on one session, flat on the next: a buy, then a sell, each one share at the close."""
    # The file's own types: a market order for the day a microsecond before close−20, and from
    # close−20 on the market-on-close order shadow's simulator rests until the close.
    early = decision(HELD_ON) - timedelta(microseconds=1)
    assert order_type(DRILL, early, TABLE) == (OrderType.MARKET, TimeInForce.DAY)
    assert order_type(DRILL, decision(HELD_ON), TABLE) == (
        OrderType.MARKET_ON_CLOSE,
        TimeInForce.CLS,
    )
    types = {"drill_rest": order_type(DRILL, decision(HELD_ON), TABLE)}
    day, flat_day = HELD_ON, TABLE.after(HELD_ON).day
    plans = []
    for on, holds in ((day, None), (flat_day, {GLD: 1})):
        owned = book({"drill_rest": holds} if holds else None)
        made = {"drill_rest": {i: Decimal(q) for i, q in target(on, holds).items()}}
        targets = [TargetPortfolio(decision(on), s, t) for s, t in made.items()]
        plans.append(
            plan_orders(
                targets, owned, types=types, share_step=Decimal(1), decision_at=decision(on)
            )
        )
    (buy,), (sell,) = (plan.orders for plan in plans)
    assert (buy.instrument, buy.qty, sell.instrument, sell.qty) == (GLD, 1, GLD, -1)
    assert buy.client_order_id == "ith-drill_rest-20261208T204000Z-01"
    assert buy.type == OrderType.MARKET_ON_CLOSE


# The accounts


def test_shadow_and_paper_run_the_drill_alone_on_one_schedule() -> None:
    """Paper runs shadow's strategies on shadow's schedules, and both the drill strategy alone."""
    assert ACCOUNTS["shadow1"].strategies == ACCOUNTS["paper1"].strategies == ("drill_rest",)
    shadow, paper = (ENVIRONMENTS[n].deployment.schedules for n in ("shadow", "paper"))
    assert dict(shadow) == dict(paper) == {"drill_rest": (BeforeClose(20),)}


@pytest.mark.parametrize("listed", [("drill_rest",), ("chan_bollinger", "drill_rest")])
def test_a_live_account_that_lists_a_drill_strategy_is_refused_by_name(listed) -> None:
    assert "drill_rest" in DRILL_STRATEGIES
    with pytest.raises(ValueError, match="is live and lists the drill strategy drill_rest"):
        Account("live1", "live", Mode.LIVE, "live", "us-east-1", "bucket", listed)


@pytest.mark.parametrize("live", [True, False])
def test_a_live_environment_that_runs_a_drill_strategy_is_refused_by_name(live) -> None:
    """A live run takes its strategies from its environment, which needs no account row."""
    ran = Deployment("live", "live1", {"drill_rest": (BeforeClose(20),)})
    mode = Mode.LIVE if live else Mode.PAPER
    if not live:
        Environment("e", mode, "us-east-1", "b", "q", ran)
        return
    with pytest.raises(ValueError, match="is live and runs the drill strategy drill_rest"):
        Environment("e", mode, "us-east-1", "b", "q", ran)


def test_a_paper_or_shadow_account_may_list_it_and_a_live_one_of_others_is_refused_as_live() -> (
    None
):
    for mode in (Mode.PAPER, Mode.SHADOW):
        Account("a1", "env", mode, "dep", "us-east-1", "bucket", ("drill_rest",))
    with pytest.raises(ValueError, match="names no live account"):
        Account("live1", "live", Mode.LIVE, "live", "us-east-1", "bucket", ("chan_bollinger",))
