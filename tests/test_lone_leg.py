"""#920: a lone leg pages a written time after its pair's first fill, whether or not a halt holds.

`execution/lone_leg.py`'s docstring says what one run of the check does. Its
last run's age is monitoring's to read, through `LoneLegJob`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from ithildinruntime.adapters.alerts import RecordedAlerts
from ithildinruntime.core import (
    BOOK_DIFFERS,
    LONE_LEG_BOUND,
    LONE_LEG_EVERY,
    RUN_RECORD_FORMAT,
    Alarm,
    BlobMissing,
    Clears,
    Halt,
    LoneLegRun,
    StoreUnavailable,
    StrategyConfig,
    decode,
    encode,
    load_strategies,
    lone_leg_key,
    lone_leg_prefix,
    match_keys,
    parse_strategy,
)
from ithildinruntime.core.strategy import STRATEGIES
from ithildinruntime.execution.alarms import LONE_LEG_STANDS, LONE_LEG_UNTIMED
from ithildinruntime.execution.close import HANDOFF, READ_AFTER
from ithildinruntime.execution.lone_leg import MOST_MINUTES, LoneLegCheck, page_after
from ithildinruntime.execution.sync_thread import ALARM_AFTER, INTERVAL, SyncThread, SyncWatch
from ithildinruntime.journal import lone_pairs, planned_orders
from ithildinruntime.monitoring import JobAges, LoneLegJob
from ithildinruntime.monitoring.alarms import LONE_LEG_CHECK_LATE
from ithildinruntime.runtime.supervisor.deadline import IN_FLIGHT_AFTER_CLOSE
from tests.support.journals import Memory
from tests.support.recover_world import RecoverWorld
from tests.support.send_world import CHAN
from tests.support.sim_world import DEPLOYMENT, GLD, USO, close_of
from tests.test_close import MARKET, MOC, closed, doctored, stage, traded
from tests.test_recover import DAYS

SECOND = timedelta(seconds=1)
AFTER = timedelta(minutes=15)
LONE = ((5, GLD, MARKET), (-3, USO, MOC))
TIMED = "[lone_leg]\npage_after_minutes = 15\n"


def config(
    settings: str = TIMED, instruments: tuple[str, ...] = (GLD, USO), name: str = CHAN
) -> StrategyConfig:
    listed = ", ".join(f'"{i}"' for i in instruments)
    return parse_strategy(name, f"instruments = [{listed}]\n{settings}".encode())


def check(
    world: RecoverWorld,
    *strategies: StrategyConfig,
    decisions: tuple[datetime, ...] | None = None,
) -> LoneLegCheck:
    return LoneLegCheck(
        world.account,
        world.storage(),
        world.clock,  # type: ignore[arg-type]
        strategies=strategies or (config(),),
        decisions=(world.at,) if decisions is None else decisions,
        deployment=DEPLOYMENT,
        run=world.run,
    )


def paged(world: RecoverWorld, kind: object = LONE_LEG_STANDS) -> list[Alarm]:
    return [a for a in world.alarms.alarms if a.cause.startswith(f"{kind.cause}:")]  # type: ignore[attr-defined]


def records(world: RecoverWorld) -> list[LoneLegRun]:
    prefix = lone_leg_prefix(DEPLOYMENT, world.run)
    keys = match_keys(sorted(world.store.blobs), prefix)
    return [decode(world.store.blobs[key], LoneLegRun) for key in keys]


def half_filled() -> RecoverWorld:
    """A pair whose GLD leg filled at once, journaled, and whose USO leg still works."""
    world, _ = traded(*LONE)
    # The read after the close journals the fill, and a case then sets its own time.
    assert closed(world).halt is None
    return world


def first_fill(world: RecoverWorld) -> datetime:
    return min(f.at for f in world.view().order_fills)


# The written time


@pytest.mark.parametrize(("off", "pages"), [(-SECOND, 0), (timedelta(0), 1), (SECOND, 1)])
def test_a_pair_with_one_leg_filled_pages_from_its_written_time(off: timedelta, pages: int) -> None:
    world = half_filled()
    world.clock.at = first_fill(world) + AFTER + off
    check(world)()
    found = paged(world)
    assert len(found) == pages
    if pages:
        (fill,) = world.view().order_fills
        (alarm,) = found
        assert "still has a lone leg 15 minutes after its first fill" in alarm.reason
        assert fill.at.isoformat() in alarm.reason
        assert f"to buy 5 {GLD} filled 5 of 5" in alarm.reason
        assert f"to sell 3 {USO} filled 0 of -3, Acknowledged" in alarm.reason
        assert f"a net exposure of {5 * fill.price} at its fill prices" in alarm.reason
        assert alarm.clears is Clears.NOBODY
    assert [r.lone for r in records(world)] == [pages]


SHARES = [
    # Both legs whole, then both at half, are the pair's own ratio.
    (Decimal(5), Decimal(-3), False),
    (Decimal("2.5"), Decimal("-1.5"), False),
    # Different shares, with each leg filled in part.
    (Decimal(5), Decimal(-1), True),
    (Decimal(1), Decimal(-3), True),
]


@pytest.mark.parametrize(("off", "due"), [(-SECOND, False), (timedelta(0), True), (SECOND, True)])
@pytest.mark.parametrize(("gld", "uso", "lone"), SHARES)
def test_only_legs_filled_in_different_shares_page_and_only_from_the_written_time(
    monkeypatch: pytest.MonkeyPatch,
    gld: Decimal,
    uso: Decimal,
    lone: bool,
    off: timedelta,
    due: bool,
) -> None:
    world = half_filled()
    view = world.view()
    orders = {
        name: replace(o, filled=gld if o.intent.instrument == GLD else uso)
        for name, o in view.orders.items()
    }
    seen = _Seen(view, orders)
    monkeypatch.setattr(world.account, "view", lambda report: seen)
    world.clock.at = first_fill(world) + AFTER + off
    check(world)()
    assert len(paged(world)) == int(lone and due)


class _Seen:
    """A view of the journal whose orders are a test's own."""

    def __init__(self, view: object, orders: dict[str, object]) -> None:
        self._view = view
        self.orders = orders

    def __getattr__(self, name: str) -> object:
        return getattr(self._view, name)


def test_a_pair_with_no_leg_filled_never_pages() -> None:
    world, _ = traded((5, GLD, MOC), (-3, USO, MOC))
    world.clock.at = close_of(DAYS[1]) + timedelta(hours=1)
    check(world)()
    assert paged(world) == []


def test_neither_a_later_fill_nor_a_restart_starts_the_time_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = half_filled()
    view = world.view()
    (fill,) = view.order_fills
    uso = next(o for o in view.orders.values() if o.intent.instrument == USO)
    later = replace(
        fill,
        fill_id="later-1",
        broker_order_id=uso.broker_order_id,
        instrument=USO,
        qty=Decimal(-1),
        at=fill.at + timedelta(minutes=14),
    )
    seen = _Seen(view, {**view.orders, uso.intent.client_order_id: replace(uso, filled=later.qty)})
    seen.order_fills = (later, fill)  # type: ignore[attr-defined]
    monkeypatch.setattr(world.account, "view", lambda report: seen)
    world.clock.at = fill.at + AFTER - SECOND
    check(world)()
    assert paged(world) == []
    # Another process, started a second later, counts from the same first fill.
    world.clock.at = fill.at + AFTER
    check(world)()
    assert len(paged(world)) == 1


def test_a_leg_filled_with_no_dated_fill_is_past_any_time(monkeypatch: pytest.MonkeyPatch) -> None:
    world = half_filled()
    view = world.view()
    seen = _Seen(view, dict(view.orders))
    seen.order_fills = ()  # type: ignore[attr-defined]
    monkeypatch.setattr(world.account, "view", lambda report: seen)
    check(world)()
    (alarm,) = paged(world)
    assert "with no time the journal holds" in alarm.reason


def test_a_lone_leg_pages_once_in_a_process_and_is_counted_at_each_record() -> None:
    world = half_filled()
    world.clock.at = first_fill(world) + AFTER
    made = check(world)
    for _ in range(3):
        made()
        world.clock.at += LONE_LEG_EVERY
    assert len(paged(world)) == 1
    assert [r.lone for r in records(world)] == [1, 1, 1]


def test_a_pair_of_the_session_before_is_judged_before_the_open_and_not_after_it() -> None:
    """Shadow's evening step fills an order on the close once its run has stopped."""
    world = half_filled()
    world.clock.at = close_of(DAYS[2]) - timedelta(hours=8)
    check(world)()
    assert len(paged(world)) == 1
    world = half_filled()
    world.clock.at = close_of(DAYS[2]) - timedelta(hours=1)
    check(world)()
    assert paged(world) == []


# A halt, the close and the broker


def test_a_standing_halt_does_not_stop_the_check() -> None:
    """The read after the close halts, so its own alarm judges nothing, and the check still pages
    while the account is held."""
    world, _ = traded(*LONE)
    off = doctored(world, account=lambda: replace(world.broker().account(), cash=Decimal(1)))
    result = closed(world, stage(world, brokers=off))
    assert result.halt is not None and "No lone leg was judged" in result.halt.reason
    world.account.hold(BOOK_DIFFERS, world.at, "a test holds the account", lambda: None)
    assert world.view().holds
    assert not [a for a in world.alarms.alarms if a.cause.startswith("execution.lone-leg:")]
    world.clock.at = first_fill(world) + AFTER
    calls, rows = world.log.calls, len(world.rows())
    check(world)()
    assert len(paged(world)) == 1
    # It asked the broker nothing and journaled nothing.
    assert (world.log.calls, len(world.rows())) == (calls, rows)


def test_the_page_names_no_leg_no_quantity_and_no_order() -> None:
    world = half_filled()
    world.clock.at = first_fill(world) + AFTER
    check(world)()
    (alarm,) = paged(world)
    shown = " ".join((alarm.cause, alarm.section, alarm.row, alarm.step, alarm.first))
    assert GLD not in shown and USO not in shown
    for order in world.view().orders.values():
        assert order.intent.client_order_id not in shown
        assert str(order.broker_order_id) not in shown


# The setting


@pytest.mark.parametrize(
    ("settings", "wrong"),
    [
        ("", "no [lone_leg] section"),
        ("[lone_leg]\npage_after_seconds = 900\n", "holds page_after_seconds"),
        ("[lone_leg]\npage_after_minutes = 15\nother = 1\n", "holds other"),
        ("[lone_leg]\npage_after_minutes = 0\n", "is 0"),
        ("[lone_leg]\npage_after_minutes = -1\n", "is -1"),
        ("[lone_leg]\npage_after_minutes = 21\n", "is 21"),
        ("[lone_leg]\npage_after_minutes = 15.0\n", "is Decimal('15.0')"),
        ("[lone_leg]\npage_after_minutes = true\n", "is True"),
        ('[lone_leg]\npage_after_minutes = "15"\n', "is '15'"),
    ],
)
def test_a_time_missing_or_out_of_range_reads_as_none(settings: str, wrong: str) -> None:
    found = page_after(config(settings))
    assert isinstance(found, str) and wrong in found
    world = half_filled()
    world.clock.at = first_fill(world) + timedelta(minutes=MOST_MINUTES)
    check(world, config(settings))()
    (alarm,) = paged(world, LONE_LEG_UNTIMED)
    assert CHAN in alarm.reason and wrong in alarm.reason
    assert paged(world) == []


@pytest.mark.parametrize("minutes", [1, MOST_MINUTES])
def test_a_time_at_either_end_of_the_range_is_read(minutes: int) -> None:
    made = config(f"[lone_leg]\npage_after_minutes = {minutes}\n")
    assert page_after(made) == timedelta(minutes=minutes)


def test_a_missing_time_pages_once_at_each_decision() -> None:
    world, _ = traded((5, GLD, MOC))
    first = world.at
    second = first + timedelta(minutes=20) - SECOND
    made = check(world, config(""), decisions=(second, first))
    world.clock.at = first - SECOND
    made()
    assert paged(world, LONE_LEG_UNTIMED) == []
    causes = []
    for at in (first, first + SECOND, second - SECOND, second, second + SECOND):
        world.clock.at = at
        made()
        causes.append([a.cause for a in paged(world, LONE_LEG_UNTIMED)])
    assert [len(c) for c in causes] == [1, 1, 1, 2, 2]
    assert len(set(causes[-1])) == 2


def test_a_strategy_of_one_instrument_needs_no_time() -> None:
    world, _ = traded((5, GLD, MARKET))
    check(world, config("", instruments=(GLD,)))()
    assert paged(world, LONE_LEG_UNTIMED) == []


def test_a_missing_time_pages_where_the_journal_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world, _ = traded((5, GLD, MOC))
    monkeypatch.setattr(world.account, "view", _halts)
    with pytest.raises(Halt, match="no journal"):
        check(world, config(""))()
    assert len(paged(world, LONE_LEG_UNTIMED)) == 1
    assert records(world) == []


def _halts(report: Callable[[], None]) -> object:
    raise Halt("no journal")


def test_every_tracked_strategy_of_two_instruments_writes_a_time() -> None:
    tracked = load_strategies(STRATEGIES, [path.stem for path in STRATEGIES.glob("*.toml")])
    found = {s.name: page_after(s) for s in tracked if len(s.instruments) > 1}
    assert "chan_bollinger" in found
    assert found == dict.fromkeys(found, AFTER)


# The record, and the bounds


def test_a_record_is_stored_at_the_first_run_and_then_every_five_minutes() -> None:
    world = half_filled()
    began = world.clock.at
    made = check(world)
    for minute in range(11):
        world.clock.at = began + timedelta(minutes=minute)
        made()
    through = world.view().through.seq
    assert [(r.ran_at, r.through) for r in records(world)] == [
        (began + timedelta(minutes=m), through) for m in (0, 5, 10)
    ]
    made_at = records(world)[0]
    assert (made_at.deployment, made_at.run) == (DEPLOYMENT, world.run)
    assert made_at.format == RUN_RECORD_FORMAT


def test_the_bounds_fit_one_another() -> None:
    # Where the standby reads after the close, a fill at the close is journaled a little past this.
    assert READ_AFTER + HANDOFF < AFTER
    # The longest time a strategy may write comes due, with a run of the check to spare, before
    # the run's stop can come.
    longest = timedelta(minutes=MOST_MINUTES) + timedelta(seconds=2 * INTERVAL)
    assert longest < IN_FLIGHT_AFTER_CLOSE
    # Monitoring's bound outlasts the sync thread's own late alarm and a refused record's retry.
    assert LONE_LEG_BOUND > timedelta(seconds=ALARM_AFTER) + LONE_LEG_EVERY
    assert (LONE_LEG_BOUND, LONE_LEG_EVERY) == (timedelta(minutes=15), timedelta(minutes=5))


# The sync thread


def run_once(check: Callable[[], object], one: Callable[[], object], watch: SyncWatch) -> None:
    SyncThread(
        lambda ending: one() and "" or "",
        watch,
        wait=lambda s: True,
        ending=lambda: False,
        check=check,
    ).run()


def test_the_thread_runs_the_check_beside_a_pass_that_skips_or_halts() -> None:
    order: list[str] = []

    def halted() -> object:
        order.append("pass")
        raise Halt("the pass halted")

    watch = SyncWatch(lambda alarm: None, "one", "step")
    run_once(lambda: order.append("check"), lambda: order.append("pass"), watch)
    run_once(lambda: order.append("check"), halted, watch)
    assert order == ["check", "pass", "check", "pass"]


@pytest.mark.parametrize("error", [Halt("no journal"), RuntimeError("odd")])
def test_an_error_of_the_check_stops_no_pass_and_reaches_the_hosts_journal(
    error: Exception, capsys: pytest.CaptureFixture[str]
) -> None:
    def fails() -> None:
        raise error

    ran: list[int] = []
    watch = SyncWatch(lambda alarm: None, "one", "step")
    run_once(fails, lambda: ran.append(1), watch)
    assert ran == [1] and watch._finished == 1 and watch._halt is None
    assert str(error) in capsys.readouterr().err


# Monitoring's alarm on the check's age


RUN = date(2026, 10, 2).isoformat()
AT = datetime.fromisoformat("2026-10-02T19:40:00+00:00")


def stored(store: Memory, ran_at: datetime) -> None:
    made = LoneLegRun(RUN_RECORD_FORMAT, "paper", RUN, 7, 0, ran_at)
    store.create(lone_leg_key("paper", RUN, ran_at), encode(made), "")


def job(store: object) -> LoneLegJob:
    return LoneLegJob(store, deployment="paper", run=RUN)  # type: ignore[arg-type]


class _Refuses(Memory):
    """A store that answers one call with an error, as a denied or timed-out read does."""

    def __init__(self, call: str, error: Exception) -> None:
        super().__init__()
        self._call, self._error = call, error

    def list(self, prefix: str, after: str | None) -> list[str]:
        if self._call == "list":
            raise self._error
        return super().list(prefix, after)

    def get(self, key: str) -> bytes:
        if self._call == "get":
            raise self._error
        return super().get(key)


def test_monitoring_pages_a_last_run_past_its_bound_and_none_inside_it() -> None:
    store = Memory()
    stored(store, AT - LONE_LEG_BOUND)
    assert job(store).late(AT) is None
    late = job(store).late(AT + SECOND)
    assert late is not None and "last ran at 2026-10-02T19:25Z, 15 minutes before" in late.reason
    stored(store, AT)
    assert job(store).late(AT + SECOND) is None


def test_monitoring_pages_a_check_that_never_ran_and_one_whose_record_is_no_record() -> None:
    store = Memory()
    late = job(store).late(AT)
    assert late is not None and late.name == "none" and "stored no record" in late.reason
    store.create(lone_leg_key("paper", RUN, AT), b"not a record", "")
    late = job(store).late(AT)
    assert late is not None and late.name == "unreadable"


@pytest.mark.parametrize("call", ["list", "get"])
@pytest.mark.parametrize(
    "error", [StoreUnavailable("a key", "403: denied"), BlobMissing("a key", "no blob")]
)
def test_a_last_run_nobody_can_read_is_past_its_bound(call: str, error: Exception) -> None:
    store = _Refuses(call, error)
    stored(store, AT)
    late = job(store).late(AT)
    assert late is not None and "reads as past its bound" in late.reason


def test_a_silent_check_pages_once_in_a_run_under_its_own_row() -> None:
    alerts, claims = RecordedAlerts(), set[str]()

    class _Pages:
        def page(self, alarm: Alarm, claim: str) -> None:
            if claim not in claims:
                claims.add(claim)
                alerts.alarm(alarm)

    ages = JobAges([job(Memory())], pages=_Pages(), deployment="paper", run=RUN)  # type: ignore[arg-type]
    ages.check(AT)
    ages.check(AT + timedelta(minutes=20))
    assert [a.row for a in alerts.alarms] == [LONE_LEG_CHECK_LATE.row]


# The shared finding


def test_the_first_fill_is_the_earliest_of_the_pairs_own() -> None:
    world = half_filled()
    view = world.view()
    (pair,) = lone_pairs(view, planned_orders(view, DAYS[1]))
    assert (pair.strategy, pair.decision_at) == (CHAN, world.at)
    assert pair.first_fill == first_fill(world)
