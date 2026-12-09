"""The drill strategy: one share of GLD after every second decision, so each decision trades.

A decision after one whose order was cancelled, refused or never sent finds nothing to change.

`alpha/alternate.py` holds the model, `strategies/drill_rest.toml` the tracked
file, and `core/accounts.py` the rule that no live account lists it.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_DOWN, Decimal

import pytest

from ithildinruntime.alpha import MODELS, Alternate, build_model
from ithildinruntime.alpha.alternate import index
from ithildinruntime.core import (
    ACCOUNTS,
    DRILL_STRATEGIES,
    STRATEGIES,
    STRESS_MOVES,
    Account,
    BeforeClose,
    ExchangeTime,
    Halt,
    InstrumentId,
    Mode,
    OrderType,
    TargetPortfolio,
    TimeInForce,
    build_plan,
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
# A full day, 2026-12-08, and a half day, 2026-11-27, the day after Thanksgiving.
DAY, HALF = date(2026, 12, 8), date(2026, 11, 27)
(DRILL,) = load_strategies(STRATEGIES, ["drill_rest"])
RECORDS = load_records(STRESS_MOVES)
(RECORD,) = (r for r in RECORDS if r.strategy == "drill_rest")


def section(alpha: str, instruments: str = '["GLD", "USO"]') -> str:
    return f"instruments = {instruments}\n[alpha]\n{alpha}\n"


def model(alpha: str, **kw: str) -> Alternate:
    return Alternate(parse_strategy("drill", section(alpha, **kw).encode()))


WRITTEN = 'model = "alternate"\ninstrument = "GLD"\nafter_open = 30\nevery = 20'
# The decision that holds the share, the session's first, and the one after it, which holds none.
HOLDS, FLAT = time(10, 0), time(10, 20)


def decision(day: date, at: time = HOLDS) -> datetime:
    return to_utc(day, ExchangeTime(at), TABLE)


def directions(day: date) -> list[int]:
    """The tracked file's direction at each decision shadow's plan holds on `day`."""
    plan = build_plan(
        deployment="shadow",
        mode=Mode.SHADOW,
        release="r",
        schedules=ENVIRONMENTS["shadow"].deployment.schedules,
        first=day,
        last=day,
    ).plan
    drill = build_model(DRILL)
    return [
        drill.forecast(snapshot({GLD: 400, USO: 75}, at=d.at, day=day)).forecasts[0].direction
        for d in plan.decisions
    ]


# The parity


def test_a_full_session_alternates_from_a_buy_at_10_00_and_ends_flat_at_15_40() -> None:
    """18 decisions, holding after the 1st, 3rd and so on, and none after the 18th."""
    assert directions(DAY) == [1, 0] * 9


def test_a_half_session_keeps_9_decisions_and_ends_holding_the_share() -> None:
    """The decisions at and after the 13:00 close drop, so 12:40, the 9th, holds."""
    assert directions(HALF) == [1, 0] * 4 + [1]
    # The next session's first decision holds too, so it finds its target met and sends nothing.
    assert directions(TABLE.after(HALF).day)[0] == 1


@pytest.mark.parametrize(
    ("at", "place"),
    [
        (time(10, 0), 0),
        (time(10, 20), 1),
        (time(15, 40), 17),
        (time(9, 40), None),
        (time(10, 10), None),
        (time(10, 20, 0, 1), None),
        (time(10, 19, 59, 999999), None),
    ],
    ids=["first", "second", "close-20", "before-first", "between", "a-microsecond-late", "early"],
)
def test_a_decisions_index_counts_every_minutes_from_the_first_and_off_the_grid_is_none(
    at: time, place: int | None
) -> None:
    opened = TABLE.session(DAY).open
    assert opened == datetime(2026, 12, 8, 14, 30, tzinfo=UTC)
    assert index(opened, 30, 20, decision(DAY, at)) == place


@pytest.mark.parametrize("at", [time(9, 40), time(10, 10), time(10, 0, 30)], ids=str)
def test_a_decision_off_the_grid_halts_naming_the_strategy(at: time) -> None:
    off = snapshot({GLD: 400, USO: 75}, at=decision(DAY, at), day=DAY)
    with pytest.raises(Halt, match="strategy drill decides at .* which is not 30 minutes after"):
        model(WRITTEN).forecast(off)


def test_the_forecast_follows_the_decisions_place_in_its_session() -> None:
    drill = model(WRITTEN)
    holding = drill.forecast(snapshot({GLD: 400, USO: 75}, at=decision(DAY), day=DAY))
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
        DAY,
        DAY,
    )
    flat = drill.forecast(snapshot({GLD: 400, USO: 75}, at=decision(DAY, FLAT), day=DAY))
    assert flat.forecasts[0].direction == 0 and flat.signals[0].value == 0
    # A flat forecast still names both legs, so a target writes each as zero.
    assert set(flat.forecasts[0].basket.legs) == {GLD, USO}


# The section

GRID = "after_open = 30\nevery = 20"


def written(**keys: str) -> str:
    """The written section with each key in `keys` set to its text, or left out where empty."""
    lines = {"model": '"alternate"', "instrument": '"GLD"', "after_open": "30", "every": "20"}
    lines.update(keys)
    return "\n".join(f"{k} = {v}" for k, v in lines.items() if v)


REFUSED = {
    "no-after-open": (written(after_open=""), "states no after_open"),
    "no-every": (written(every=""), "states no every"),
    "the-old-held-on": (
        written(after_open="", every="") + "\nheld_on = 2026-12-08",
        "states no after_open, every",
    ),
    "an-unknown-key": (WRITTEN + "\nentry = 1", "holds entry, which this model does not have"),
    "an-untraded-instrument": (
        written(instrument='"SPY"'),
        "has instrument = 'SPY', which is not one of the strategy's instruments, GLD, USO",
    ),
    "an-instrument-of-no-text": (written(instrument="1"), "has instrument = 1, which is not one"),
    "an-after-open-of-text": (
        written(after_open='"30"'),
        "has after_open = '30', which is not a whole number of minutes from 0",
    ),
    "an-after-open-below-zero": (written(after_open="-1"), "has after_open = -1, which is not"),
    "an-after-open-of-a-fraction": (written(after_open="30.0"), "= Decimal('30.0'), which is not"),
    "an-after-open-of-a-bool": (written(after_open="false"), "has after_open = False, which"),
    "an-after-open-of-a-clock-time": (written(after_open="10:00:00"), "a local time"),
    "an-every-of-zero": (written(every="0"), "has every = 0, which is not a whole number"),
    "an-every-below-zero": (written(every="-20"), "has every = -20, which is not a whole"),
    "an-every-of-a-fraction": (written(every="20.5"), "has every = Decimal('20.5'), which is not"),
    "an-every-of-a-bool": (written(every="true"), "has every = True, which is not a whole"),
    "an-every-of-text": (written(every='"20"'), "has every = '20', which is not a whole"),
}


def test_the_written_section_builds() -> None:
    assert written() == WRITTEN and WRITTEN.endswith(GRID)
    model(WRITTEN)


@pytest.mark.parametrize("keys", [{"after_open": "0"}, {"every": "1"}], ids=str)
def test_the_least_minutes_each_key_takes_build(keys: dict[str, str]) -> None:
    model(written(**keys))


@pytest.mark.parametrize(("minutes", "place"), [(0, 0), (45, 3), (50, None), (-15, None)], ids=str)
def test_a_decisions_index_reads_the_grid_it_is_given(minutes: int, place: int | None) -> None:
    # A grid from the open, 15 minutes apart, worked by hand: 45 minutes is the 4th time.
    opened = TABLE.session(DAY).open
    assert index(opened, 0, 15, opened + timedelta(minutes=minutes)) == place


@pytest.mark.parametrize(("alpha", "why"), REFUSED.values(), ids=REFUSED.keys())
def test_a_section_the_model_refuses_halts_naming_the_key(alpha, why) -> None:
    with pytest.raises(Halt) as raised:
        model(alpha)
    assert raised.value.reason.startswith("strategy drill's configuration drill.toml ")
    assert why in raised.value.reason


def test_a_decision_the_calendar_cannot_place_halts() -> None:
    late = snapshot({GLD: 400, USO: 75}, at=decision(DAY).replace(year=2030), day=DAY)
    with pytest.raises(Halt, match="strategy drill cannot place its decision on a session"):
        model(WRITTEN).forecast(late)


# The tracked file, end to end through sizing and the plan of orders


def test_the_tracked_file_builds_this_model_and_its_record_shares_chans_vintage() -> None:
    assert type(build_model(DRILL)) is MODELS["alternate"] is Alternate
    (chan,) = (r for r in RECORDS if r.strategy == "chan_bollinger")
    assert replace(RECORD, strategy="chan_bollinger") == chan


def test_the_files_grid_is_shadows_and_papers_schedule() -> None:
    """The strategy's hash covers its file and not the schedule, so the two are held equal here.

    Every scheduled time is on the file's grid, the times are its indexes 0 to 17 in order, and
    the last is close−20 on a full day, the market-on-close decision.
    """
    alpha = DRILL.section("alpha")
    after_open, every = alpha["after_open"], alpha["every"]
    opened = TABLE.session(DAY).open
    for name in ("shadow", "paper"):
        (times,) = ENVIRONMENTS[name].deployment.schedules.values()
        assert all(isinstance(t, ExchangeTime) for t in times)
        places = [index(opened, after_open, every, decision(DAY, t.local)) for t in times]
        assert places == list(range(18)), name
    assert decision(DAY, times[-1].local) == to_utc(DAY, BeforeClose(20), TABLE)
    assert decision(DAY, times[0].local) == datetime(2026, 12, 8, 15, 0, tzinfo=UTC)


def target(
    at: datetime, holds: dict[InstrumentId, object] | None = None
) -> dict[InstrumentId, str]:
    """The tracked file's target at the decision `at`, sized under caps that name its record."""
    owners = caps(
        stress_vintage=RECORD.vintage,
        stress_through=RECORD.through,
        stress_move=RECORD.stress_move,
    )
    day = TABLE.opened_by(at).day
    marked = snapshot({GLD: 400, USO: 75}, at=at, day=day)
    v = valuation(session=TABLE.before(day).day)
    owned = book({"drill_rest": holds} if holds else None)
    limits = LimitRisk(DRILL, RECORDS).constraints(owned, marked, owners, v)
    (forecast,) = build_model(DRILL).forecast(marked).forecasts
    made, _ = size(DRILL, ("drill_rest",), forecast, marked, owned, limits, owners, v, RECORDS)
    return {i: str(q) for i, q in made.shares.items()}


def test_a_decision_that_holds_sizes_to_one_share_and_the_next_to_none() -> None:
    assert target(decision(DAY)) == {GLD: "1", USO: "0"}
    assert target(decision(DAY, FLAT), {GLD: 1}) == {GLD: "0", USO: "0"}


def sized_at(price: Decimal) -> TargetPortfolio:
    owners = caps(
        stress_vintage=RECORD.vintage, stress_through=RECORD.through, stress_move=RECORD.stress_move
    )
    marked = snapshot({GLD: price, USO: 75}, at=decision(DAY), day=DAY)
    v = valuation(session=TABLE.before(DAY).day)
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
    marked = snapshot({GLD: 400, USO: 75}, at=decision(DAY), day=DAY)
    v = valuation(session=TABLE.before(DAY).day)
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
    """A buy at one decision and a sale at the next, a market order for the day before close−20.

    The last two decisions of a full day, 15:20 and 15:40: the buy is a market order, and the
    sale at close−20 the market-on-close order shadow's simulator rests until the close.
    """
    close_20 = to_utc(DAY, BeforeClose(20), TABLE)
    assert order_type(DRILL, close_20 - timedelta(microseconds=1), TABLE) == (
        OrderType.MARKET,
        TimeInForce.DAY,
    )
    plans = []
    for at, holds in ((decision(DAY, time(15, 20)), None), (close_20, {GLD: 1})):
        owned = book({"drill_rest": holds} if holds else None)
        made = {"drill_rest": {i: Decimal(q) for i, q in target(at, holds).items()}}
        targets = [TargetPortfolio(at, s, t) for s, t in made.items()]
        types = {"drill_rest": order_type(DRILL, at, TABLE)}
        plans.append(
            plan_orders(targets, owned, types=types, share_step=Decimal(1), decision_at=at)
        )
    (buy,), (sell,) = (plan.orders for plan in plans)
    assert (buy.instrument, buy.qty, sell.instrument, sell.qty) == (GLD, 1, GLD, -1)
    assert buy.client_order_id == "ith-drill_rest-20261208T202000Z-01"
    assert (buy.type, buy.time_in_force) == (OrderType.MARKET, TimeInForce.DAY)
    assert sell.client_order_id == "ith-drill_rest-20261208T204000Z-01"
    assert (sell.type, sell.time_in_force) == (OrderType.MARKET_ON_CLOSE, TimeInForce.CLS)


# The accounts


def test_shadow_and_paper_run_the_drill_alone_on_one_schedule() -> None:
    """Paper runs shadow's strategies on shadow's schedules, and both the drill strategy alone."""
    assert ACCOUNTS["shadow1"].strategies == ACCOUNTS["paper1"].strategies == ("drill_rest",)
    shadow, paper = (ENVIRONMENTS[n].deployment.schedules for n in ("shadow", "paper"))
    grid = tuple(ExchangeTime(time(h, m)) for h in range(10, 16) for m in (0, 20, 40))
    assert dict(shadow) == dict(paper) == {"drill_rest": grid}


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
