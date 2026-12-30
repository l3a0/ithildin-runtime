"""#920: a lone leg pages a written time after its pair's first fill, whether or not a halt holds.

`execution/lone_leg.py`'s docstring says what one run of the check does. Its
last run's age is monitoring's to read, through `LoneLegJob`.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from ithildinruntime.adapters.alerts import RecordedAlerts
from ithildinruntime.adapters.ntfy import page_of
from ithildinruntime.core import (
    BOOK_DIFFERS,
    LONE_LEG_BOUND,
    LONE_LEG_EVERY,
    LONE_LEG_MOST,
    RUN_RECORD_FORMAT,
    Alarm,
    BlobMissing,
    Clears,
    Halt,
    Kind,
    LoneLegRun,
    Mode,
    OrderState,
    Plan,
    PlanDecision,
    StoreUnavailable,
    StrategyConfig,
    decode,
    encode,
    load_sessions,
    load_strategies,
    lone_leg_key,
    lone_leg_prefix,
    match_keys,
    parse_strategy,
    plan_key,
)
from ithildinruntime.core.strategy import STRATEGIES
from ithildinruntime.execution.alarms import LONE_LEG_STANDS, LONE_LEG_UNTIMED
from ithildinruntime.execution.brokers.faults import Faults, OrderFault
from ithildinruntime.execution.close import HANDOFF, READ_AFTER
from ithildinruntime.execution.lone_leg import INTERVAL, LoneLegCheck, page_after
from ithildinruntime.journal import LonePair, timed_pairs
from ithildinruntime.monitoring import JobAges, Late, LoneLegJob, Unread
from ithildinruntime.monitoring.alarms import LONE_LEG_CHECK_LATE
from ithildinruntime.runtime.supervisor.deadline import IN_FLIGHT_AFTER_CLOSE
from tests.support.journals import Memory
from tests.support.recover_world import RecoverWorld
from tests.support.send_world import CHAN
from tests.support.sim_world import DEPLOYMENT, GLD, USO, close_of
from tests.test_close import MARKET, MOC, closed, doctored, stage, traded
from tests.test_recover import DAYS
from tests.test_sync_thread import Unwritable

SECOND = timedelta(seconds=1)
AFTER = timedelta(minutes=15)
MOST_MINUTES = int(LONE_LEG_MOST.total_seconds() // 60)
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
    monkeypatch.setattr(world.account, "glance", lambda: seen)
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


@pytest.mark.parametrize(
    "state", [s for s in OrderState if s is not OrderState.FILLED], ids=lambda s: s.name
)
def test_a_leg_that_did_not_fill_leaves_its_pair_lone_in_every_state(
    monkeypatch: pytest.MonkeyPatch, state: OrderState
) -> None:
    """`Abandoned` among them, which a control that refuses the second leg leaves."""
    world = half_filled()
    view = world.view()
    orders = {
        name: replace(o, state=state) if o.intent.instrument == USO else o
        for name, o in view.orders.items()
    }
    monkeypatch.setattr(world.account, "glance", lambda: _Seen(view, orders))
    world.clock.at = first_fill(world) + AFTER
    check(world)()
    (alarm,) = paged(world)
    assert f"to sell 3 {USO} filled 0 of -3, {state.value}" in alarm.reason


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
    monkeypatch.setattr(world.account, "glance", lambda: seen)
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
    monkeypatch.setattr(world.account, "glance", lambda: seen)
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
    # Its lone leg still pages, at the longest time a file may write.
    (alarm,) = paged(world)
    assert f"{MOST_MINUTES} minutes after its first fill" in alarm.reason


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
    monkeypatch.setattr(world.account, "glance", _halts)
    with pytest.raises(Halt, match="no journal"):
        check(world, config(""))()
    assert len(paged(world, LONE_LEG_UNTIMED)) == 1
    assert records(world) == []


def _halts() -> object:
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
    # After the longest time a strategy may write, the run still has time for a record before its
    # stop can come, with one the store refused, so monitoring's reading of the last one holds.
    spare = LONE_LEG_EVERY + timedelta(seconds=2 * INTERVAL)
    assert LONE_LEG_MOST + spare < IN_FLIGHT_AFTER_CLOSE
    # Two records in a row the store refused page nothing.
    assert LONE_LEG_BOUND > 2 * LONE_LEG_EVERY
    assert (LONE_LEG_BOUND, LONE_LEG_EVERY) == (timedelta(minutes=15), timedelta(minutes=5))
    assert (LONE_LEG_MOST, INTERVAL) == (timedelta(minutes=20), 60.0)


# Its own thread, and the store


@pytest.mark.parametrize(
    ("error", "said"),
    [
        (Halt("no journal"), "did not finish: no journal"),
        (
            StoreUnavailable("a key", "403 AccessDenied: no"),
            "did not answer: StoreUnavailable 403 AccessDenied\n",
        ),
        (RuntimeError("odd"), "RuntimeError: odd"),
    ],
)
def test_no_error_of_a_run_ends_the_checks_thread(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
    said: str,
) -> None:
    world = half_filled()
    world.clock.at = first_fill(world) + AFTER
    made, waited = check(world), list[float]()
    glance = world.account.glance

    def fails() -> object:
        raise error

    def wait(seconds: float) -> bool:
        waited.append(seconds)
        # The journal answers from the second run on, and the process ends after it.
        monkeypatch.setattr(world.account, "glance", glance)
        return len(waited) == 2

    monkeypatch.setattr(world.account, "glance", fails)
    made.run(wait)
    assert waited == [INTERVAL, INTERVAL]
    assert len(paged(world)) == 1 and len(records(world)) == 1
    shown = capsys.readouterr().err
    assert said in shown and all(line.startswith("| ") for line in shown.splitlines())


def test_a_host_journal_that_cannot_be_written_costs_the_words_and_never_the_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for refusal in (OSError("the disk is full"), ValueError("the stream is closed")):
        world = half_filled()
        world.clock.at = first_fill(world) + AFTER
        made, glance, runs = check(world), world.account.glance, list[float]()

        def fails() -> object:
            raise RuntimeError("odd")

        def wait(seconds: float, world=world, glance=glance, runs=runs) -> bool:
            runs.append(seconds)
            monkeypatch.setattr(world.account, "glance", glance)
            return len(runs) == 2

        monkeypatch.setattr(world.account, "glance", fails)
        with monkeypatch.context() as patch:
            patch.setattr("sys.stderr", Unwritable(refusal))
            made.run(wait)
        assert len(paged(world)) == 1


def test_a_read_the_store_refuses_once_is_tried_again_in_the_same_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = half_filled()
    world.clock.at = first_fill(world) + AFTER
    listed, refused = world.store.list, list[object]()

    def once(*args: object, **kwargs: object) -> object:
        if not refused:
            refused.append(args)
            raise StoreUnavailable("a key", "503: slow down")
        return listed(*args, **kwargs)

    monkeypatch.setattr(world.store, "list", once)
    check(world)()
    assert refused and len(paged(world)) == 1


def test_a_store_that_refuses_the_check_opens_no_breaker_and_pages_no_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The store's breaker refuses new orders once it opens, and this check may stop none."""
    world = half_filled()
    world.clock.at = first_fill(world) + AFTER
    storage, counted = world.storage(), list[str | None]()
    storage.count_by(counted.append)
    monkeypatch.setattr(world.account._shared.patience, "_count", counted.append)
    made = check(world)
    made._storage = storage
    made()
    assert len(records(world)) == 1 and counted == []
    before = len(world.alarms.alarms)

    def refuses(*_: object) -> object:
        raise StoreUnavailable("a key", "503: slow down")

    world.clock.at += LONE_LEG_EVERY
    with monkeypatch.context() as patch:
        patch.setattr(world.store, "create", refuses)
        with pytest.raises(StoreUnavailable):
            made()
    with monkeypatch.context() as patch:
        patch.setattr(world.store, "get", refuses)
        patch.setattr(world.store, "list", refuses)
        with pytest.raises(StoreUnavailable):
            made()
    assert (counted, len(world.alarms.alarms)) == ([], before)
    # The run that follows stores the record the store refused, with no wait for the next one due.
    made()
    assert len(records(world)) == 2


# Monitoring's alarm on the check's age


RUN = date(2026, 10, 2).isoformat()
AT = datetime.fromisoformat("2026-10-02T19:40:00+00:00")


def stored(store: Memory, ran_at: datetime, run: str = RUN) -> None:
    made = LoneLegRun(RUN_RECORD_FORMAT, "paper", run, 7, 0, ran_at)
    store.create(lone_leg_key("paper", run, ran_at), encode(made), "")


def job(store: object) -> LoneLegJob:
    return LoneLegJob(store, deployment="paper", run=RUN)  # type: ignore[arg-type]


def owed(store: object, at: datetime) -> Late | None:
    """The one thing the job owes at `at`, with nothing it cannot tell of."""
    found = job(store).late(at)
    assert found.unread == () and len(found.late) <= 1
    return found.late[0] if found.late else None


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
    assert owed(store, AT) is None
    late = owed(store, AT + SECOND)
    assert late is not None and "last ran at 2026-10-02T19:25Z, 15 minutes before" in late.reason
    assert "judged through journal entry 7" in late.reason
    stored(store, AT)
    assert owed(store, AT + SECOND) is None


def test_monitoring_pages_a_check_that_never_ran_and_one_whose_record_is_no_record() -> None:
    store = Memory()
    late = owed(store, AT)
    assert late is not None and late.name == "none"
    # It says what the store holds, and not what paged, since a run can page and then store nothing.
    assert late.reason.endswith(
        f"has stored no record of {RUN} by the entry of {AT:%Y-%m-%dT%H:%M}Z"
    )
    store.create(lone_leg_key("paper", RUN, AT), b"not a record", "")
    late = owed(store, AT)
    assert late is not None and late.name == "unreadable"


@pytest.mark.parametrize("call", ["list", "get"])
@pytest.mark.parametrize(
    "error", [StoreUnavailable("a key", "403: denied"), BlobMissing("a key", "no blob")]
)
def test_a_last_run_nobody_can_read_is_past_its_bound(call: str, error: Exception) -> None:
    store = _Refuses(call, error)
    stored(store, AT)
    late = owed(store, AT)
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


def pairs(world: RecoverWorld, view: object, day: date = DAYS[1]) -> list[LonePair]:
    return timed_pairs(view, load_sessions().session(day))  # type: ignore[arg-type]


def test_the_first_fill_is_the_earliest_of_the_pairs_own() -> None:
    world = half_filled()
    view = world.view()
    (fill,) = view.order_fills
    seen = _Seen(view, dict(view.orders))
    seen.order_fills = (  # type: ignore[attr-defined]
        replace(fill, fill_id="other", broker_order_id="of-no-leg", at=fill.at - AFTER),
        replace(fill, fill_id="later", at=fill.at + AFTER, received_at=fill.received_at + AFTER),
        replace(fill, received_at=fill.received_at + SECOND),
    )
    (pair,) = pairs(world, seen)
    assert (pair.strategy, pair.decision_at) == (CHAN, world.at)
    assert pair.first_fill == fill.at
    assert pair.first_read == fill.received_at + SECOND


def test_a_fill_stamped_ahead_of_the_clock_holds_no_page_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = half_filled()
    view = world.view()
    (fill,) = view.order_fills
    seen = _Seen(view, dict(view.orders))
    seen.order_fills = (replace(fill, at=fill.at + timedelta(days=1)),)  # type: ignore[attr-defined]
    monkeypatch.setattr(world.account, "glance", lambda: seen)
    world.clock.at = fill.received_at + AFTER
    check(world)()
    assert len(paged(world)) == 1


@pytest.mark.parametrize("sooner", [False, True])
@pytest.mark.parametrize(("off", "pages"), [(-SECOND, 0), (timedelta(0), 1)])
def test_a_fill_read_once_its_sessions_check_may_have_ended_is_still_judged(
    monkeypatch: pytest.MonkeyPatch, off: timedelta, pages: int, sooner: bool
) -> None:
    """The read after the close failed, so a later read journals the fill, before the next open or
    after it. The session after that judges it no more. `sooner` adds a fill of the pair read on
    time, whose legs could have been even until the late one."""
    world = half_filled()
    view = world.view()
    (fill,) = view.order_fills
    read = close_of(DAYS[1]) + LONE_LEG_MOST + off
    seen = _Seen(view, dict(view.orders))
    late = replace(fill, received_at=read)
    seen.order_fills = (fill, late) if sooner else (late,)  # type: ignore[attr-defined]
    monkeypatch.setattr(world.account, "glance", lambda: seen)
    for day, wanted in ((DAYS[2], pages), (DAYS[3], pages)):
        world.clock.at = load_sessions().session(day).open + timedelta(minutes=1)
        check(world)()
        assert len(paged(world)) == wanted


def test_a_pair_read_past_its_time_waits_a_minute_for_its_other_legs_fill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The next session's recover journals the two fills one after the other."""
    world = half_filled()
    view = world.view()
    (fill,) = view.order_fills
    read = load_sessions().session(DAYS[2]).open + timedelta(minutes=10)
    seen = _Seen(view, dict(view.orders))
    seen.order_fills = (replace(fill, received_at=read),)  # type: ignore[attr-defined]
    monkeypatch.setattr(world.account, "glance", lambda: seen)
    made = check(world)
    for off, wanted in ((timedelta(minutes=1) - SECOND, 0), (timedelta(minutes=1), 1)):
        world.clock.at = read + off
        made()
        assert len(paged(world)) == wanted


# More than one pair, and the strategy's own case


def test_each_pair_past_its_own_time_pages_and_one_not_due_hides_no_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two decisions of one strategy come after one with no time and one not yet due."""
    world = half_filled()
    view = world.view()
    (entry,) = view.decisions.values()
    (fill,) = view.order_fills
    orders, fills, decisions = {}, [], {}
    named = [
        ("untimed", timedelta(0)),
        ("slow", timedelta(0)),
        (CHAN, timedelta(0)),
        (CHAN, timedelta(minutes=1)),
    ]
    for n, (name, off) in enumerate(named):
        intents = []
        for intent in entry.orders:
            old = view.orders[intent.client_order_id]
            mine = replace(intent, client_order_id=f"{intent.client_order_id}-{n}", strategy=name)
            broker_id = f"{old.broker_order_id}-{n}"
            orders[mine.client_order_id] = replace(old, intent=mine, broker_order_id=broker_id)
            intents.append(mine)
            if fill.broker_order_id == old.broker_order_id:
                fills.append(replace(fill, fill_id=f"f-{n}", broker_order_id=broker_id))
        decisions[n] = replace(entry, orders=tuple(intents), decision_at=entry.decision_at + off)
    seen = _Seen(view, orders)
    seen.order_fills, seen.decisions = tuple(fills), decisions  # type: ignore[attr-defined]
    monkeypatch.setattr(world.account, "glance", lambda: seen)
    slow = config(f"[lone_leg]\npage_after_minutes = {MOST_MINUTES}\n", name="slow")
    made = check(world, slow, config(), config("", name="untimed"))
    world.clock.at = fill.at + AFTER
    made()
    causes = {a.cause for a in paged(world)}
    assert len(causes) == 2 and not [a for a in paged(world) if "slow" in a.reason]
    world.clock.at = fill.at + LONE_LEG_MOST
    made()
    made()
    assert len(paged(world)) == 4
    assert [n for n in ("slow", "untimed") if [a for a in paged(world) if n in a.reason]] == [
        "slow",
        "untimed",
    ]
    assert [r.lone for r in records(world)] == [2, 4]


@pytest.mark.parametrize("listed", [config(name="another"), config("", instruments=(GLD,))])
def test_a_pair_of_a_strategy_the_run_no_longer_trades_as_one_pages_at_the_longest_time(
    listed: StrategyConfig,
) -> None:
    world = half_filled()
    made = check(world, listed)
    world.clock.at = first_fill(world) + LONE_LEG_MOST - SECOND
    made()
    assert paged(world) == []
    world.clock.at += SECOND
    made()
    (alarm,) = paged(world)
    assert f"{MOST_MINUTES} minutes after its first fill" in alarm.reason


def test_a_pair_on_the_close_with_one_leg_that_expired_pages_15_minutes_past_the_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """chan_bollinger sends both legs on the close, and an auction can leave one unfilled."""
    world, planned = traded((5, GLD, MOC), (-3, USO, MOC))
    world.faults = Faults(orders={planned[1].client_order_id: OrderFault.FILL_NONE})
    assert closed(world).halt is None
    # The simulated broker prices a close from the next session's bars. Paper's read after the
    # close journals the same fill 5 minutes past it.
    world.decide(close_of(DAYS[2]) - timedelta(minutes=20))
    view, close = world.view(), close_of(DAYS[1])
    (fill,) = view.order_fills
    assert fill.at == close
    seen = _Seen(view, dict(view.orders))
    seen.order_fills = (replace(fill, received_at=close + READ_AFTER),)  # type: ignore[attr-defined]
    monkeypatch.setattr(world.account, "glance", lambda: seen)
    made = check(world)
    world.clock.at = close + AFTER - SECOND
    made()
    assert paged(world) == []
    world.clock.at = close + AFTER
    made()
    (alarm,) = paged(world)
    assert f"to sell 3 {USO} filled 0 of -3, Expired" in alarm.reason


# What the phone shows


READ = (
    "Read its reason now. The `ALARM` line of the VM's journal keeps it for every alarm, and "
    "`ithildin halt explain` prints it only for a halt S3 stored. "
)
STANDS = (
    f"paper execution: A lone leg a written time after its pair's first fill. {READ}"
    "It names each leg. Trade neither leg by hand at the broker's console. The platform sends no "
    "order of its own for the leg until a later decision, which plans from what the account holds"
)
UNTIMED = (
    f"paper execution: A lone-leg time or bound is missing. {READ}"
    "It names the strategy and what is wrong. Until its file writes the time, a lone leg of "
    "it pages at the longest time a file may write"
)


@pytest.mark.parametrize(
    ("kind", "shown"), [(LONE_LEG_STANDS, STANDS), (LONE_LEG_UNTIMED, UNTIMED)]
)
def test_each_page_shows_its_own_words_and_no_position(kind: Kind, shown: str) -> None:
    world = half_filled()
    world.clock.at = first_fill(world) + AFTER
    check(world, config(), config("", name="pairs-two"))()
    (alarm,) = paged(world, kind)
    page = page_of("paper", "execution", alarm)
    assert page.body.partition("\n")[0] == shown
    for hidden in (GLD, USO, CHAN, "pairs-two", *world.view().orders):
        assert hidden not in page.body and hidden not in page.title


# Monitoring's reading of the session before


CLOSED = load_sessions().before(date.fromisoformat(RUN))
DUE = CLOSED.close + LONE_LEG_MOST


def planned(store: Memory, decisions: int = 1) -> None:
    day = CLOSED.day.isoformat()
    deciding = (PlanDecision(CLOSED.close - timedelta(minutes=20), (CHAN,)),) * decisions
    plan = Plan(2, "paper", day, Mode.PAPER, "r1", deciding, ())
    store.create(plan_key("paper", day), encode(plan), "")


def test_a_check_that_stopped_before_the_close_pages_at_the_next_sessions_first_entry() -> None:
    store = Memory()
    planned(store)
    stored(store, AT)
    stored(store, DUE - SECOND, CLOSED.day.isoformat())
    late = owed(store, AT)
    assert late is not None and late.name == f"{CLOSED.day}-close"
    assert "and that session holds no later record" in late.reason
    stored(store, DUE, CLOSED.day.isoformat())
    assert owed(store, AT) is None


def test_both_a_silent_check_and_the_session_befores_reach_the_phone() -> None:
    store = Memory()
    planned(store)
    stored(store, DUE - SECOND, CLOSED.day.isoformat())
    assert [late.name for late in job(store).late(AT).late] == ["none", f"{CLOSED.day}-close"]


@pytest.mark.parametrize("held", ["no record", "no decision", "no plan"])
def test_a_session_before_with_nothing_to_judge_pages_nothing(held: str) -> None:
    store = Memory()
    stored(store, AT)
    if held != "no record":
        stored(store, DUE - SECOND, CLOSED.day.isoformat())
    if held != "no plan":
        planned(store, decisions=int(held != "no decision"))
    assert owed(store, AT) is None


def test_a_session_before_nobody_can_read_is_late_or_unread_and_hides_no_other() -> None:
    store = Memory()
    planned(store)
    store.create(lone_leg_key("paper", CLOSED.day.isoformat(), DUE), b"no record", "")
    found = job(store).late(AT)
    assert [late.name for late in found.late] == ["none", f"{CLOSED.day}-unreadable"]

    def broken() -> object:
        raise Halt("no table")

    made = LoneLegJob(store, deployment="paper", run=RUN, sessions=broken)  # type: ignore[arg-type]
    found = made.late(AT)
    assert [late.name for late in found.late] == ["none"]
    assert [type(u) for u in found.unread] == [Unread]


def test_a_day_with_no_session_judges_the_last_one_closed() -> None:
    """Thanksgiving's ping-only entry reads Wednesday's, and Friday's reads it once more."""
    store, day = Memory(), date(2026, 11, 26)
    before = load_sessions().session(date(2026, 11, 25))
    at = before.close + timedelta(days=1) - timedelta(minutes=20)
    stored(store, at, day.isoformat())
    stored(store, before.close, before.day.isoformat())
    plan = Plan(2, "paper", "2026-11-25", Mode.PAPER, "r1", (PlanDecision(before.open, ()),), ())
    store.create(plan_key("paper", "2026-11-25"), encode(plan), "")
    made = LoneLegJob(store, deployment="paper", run=day.isoformat())  # type: ignore[arg-type]
    assert [late.name for late in made.late(at).late] == ["2026-11-25-close"]
