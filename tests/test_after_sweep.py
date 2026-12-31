"""The read after marketlake's sweep, on shadow, #811.

A market-on-close order on shadow fills at the official close the evening of its
session, once marketlake's 18:30 sweep has stored that close, rather than at the
next session's first decision. The fill comes from the same simulator a backtest
runs, so it equals the fill the next decision's recover gives. Every figure is
made up.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from ithildinruntime.core import (
    BUNDLE_PLAN_FORMAT,
    CLOSE_STAGE,
    DATA_STAGE,
    SNAPSHOT_OUTPUT,
    BlobHeader,
    BundlePlan,
    DecisionResult,
    Fill,
    Halt,
    Mode,
    OrderState,
    OrderType,
    Plan,
    Snapshot,
    StageKind,
    TimeInForce,
    decode,
    encode,
    match_key,
    result_key,
)
from ithildinruntime.execution.brokers.prices import StoredPrices
from ithildinruntime.execution.brokers.simulated import SimulatedBroker
from ithildinruntime.execution.close import on_the_close_working
from ithildinruntime.runtime.after_sweep import (
    EVERY,
    Skipped,
    Try,
    fill_close,
    halted_by,
    read_close,
    try_at,
    wants_match,
)
from ithildinruntime.runtime.loop import Item
from tests.support.recover_world import HASHES, RecoverWorld, Waits
from tests.support.sim_world import DEPLOYMENT, GLD, close_of
from tests.test_close import MARKET, MOC, closed, stage, traded
from tests.test_recover import DAYS


class _Table:
    """The run's stage table as the step reads it: each stage's hashes, and its kind."""

    def __init__(self, hashes: dict | None = None) -> None:
        self.hashes = HASHES if hashes is None else hashes

    def hashes_for(self, stage_name: str) -> dict:
        return self.hashes

    def stage(self, stage_name: str):
        from types import SimpleNamespace

        return SimpleNamespace(kind=StageKind.CAPTURING)


def checked(world: RecoverWorld, table: _Table | None = None) -> dict:
    """The `halted` and `table` the unit's step passes, built over `world`'s run."""
    table = table or _Table()
    halted = halted_by(
        world.storage(),
        table,
        deployment=DEPLOYMENT,
        run=world.run,
        release=world.release,  # type: ignore[arg-type]
    )
    return {"halted": halted, "table": table}


# 18:40 New York on DAYS[1], a Tuesday in November, is 23:40 UTC.
FIRST = datetime(2026, 11, 3, 23, 40, tzinfo=UTC)
LAST = datetime(2026, 11, 4, 2, 40, tzinfo=UTC)


# Which try the clock falls in


def test_the_first_try_is_1840_new_york_on_the_session_day() -> None:
    assert DAYS[1] == date(2026, 11, 3)
    assert try_at(FIRST, Mode.SHADOW) == Try(DAYS[1], "2026-11-03", FIRST, False)


def test_a_time_inside_a_slot_names_the_slots_start() -> None:
    found = try_at(FIRST + timedelta(minutes=17, seconds=31), Mode.SHADOW)
    assert found is not None and found.at == FIRST + EVERY


def test_the_last_try_is_2140_and_its_slot_ends_ten_minutes_later() -> None:
    assert try_at(LAST, Mode.SHADOW) == Try(DAYS[1], "2026-11-03", LAST, True)
    assert try_at(LAST + EVERY - timedelta(seconds=1), Mode.SHADOW) == Try(
        DAYS[1], "2026-11-03", LAST, True
    )
    assert try_at(LAST + EVERY, Mode.SHADOW) is None


def test_no_try_before_1840() -> None:
    assert try_at(FIRST - timedelta(seconds=1), Mode.SHADOW) is None


@pytest.mark.parametrize(
    "now",
    [
        # Thanksgiving, a weekday market holiday, holds no session.
        datetime(2026, 11, 26, 23, 40, tzinfo=UTC),
        # A Saturday.
        datetime(2026, 11, 7, 23, 40, tzinfo=UTC),
    ],
)
def test_a_day_with_no_session_has_no_try(now: datetime) -> None:
    assert try_at(now, Mode.SHADOW) is None


def test_a_summer_try_is_1840_new_york_too() -> None:
    found = try_at(datetime(2026, 7, 1, 22, 40, tzinfo=UTC), Mode.SHADOW)
    assert found is not None and found.at == datetime(2026, 7, 1, 22, 40, tzinfo=UTC)


# Data's read at the try


class _Handler:
    def __init__(self, result: DecisionResult) -> None:
        self.result, self.calls = result, 0

    def __call__(self, item: Item, report: object) -> DecisionResult:
        assert item == Item(FIRST, DATA_STAGE)
        self.calls += 1
        return self.result


def _header(world: RecoverWorld, at: datetime, stage_name: str) -> BlobHeader:
    return BlobHeader(
        format=1,
        deployment=DEPLOYMENT,
        run=world.run,
        stage=stage_name,
        kind=str(StageKind.CAPTURING),
        decision_at=at,
        inputs={},
        release=world.release,
        config_hashes=HASHES,
    )


def test_data_stores_its_read_once_and_a_repeat_reads_the_stored_one() -> None:
    world, _ = traded((5, GLD, MOC))
    made = DecisionResult(_header(world, FIRST, DATA_STAGE), (), None)
    handler = _Handler(made)
    first = read_close(
        handler, world.storage(), deployment=DEPLOYMENT, run=world.run, at=FIRST, **checked(world)
    )
    again = read_close(
        handler, world.storage(), deployment=DEPLOYMENT, run=world.run, at=FIRST, **checked(world)
    )
    assert first == again == made and handler.calls == 1
    assert result_key(DEPLOYMENT, world.run, FIRST, DATA_STAGE) in world.store.blobs


# The read at the try


def evening(world: RecoverWorld, at: datetime = FIRST, snapshot: bool = True) -> None:
    """Data's read at `at`, whose snapshot holds the session's official close."""
    if snapshot:
        world._file(at, DATA_STAGE, SNAPSHOT_OUTPUT, Snapshot, world.snapshot(at))


def halted_data(world: RecoverWorld, at: datetime = FIRST) -> None:
    halt = world.storage().halt_record(Halt("GLD is stale: no bar of 2026-11-03 by the read"))
    result = DecisionResult(_header(world, at, DATA_STAGE), (), halt)
    world.store.put(result_key(DEPLOYMENT, world.run, at, DATA_STAGE), encode(result))


def brokers(world: RecoverWorld):
    """Shadow's broker at a decision time, with its prices read from that decision's snapshot."""
    return lambda at: SimulatedBroker(
        world.log,
        world.clock,  # type: ignore[arg-type]
        StoredPrices(world.storage(), DEPLOYMENT, world.run, at),
        world.faults,
    )


def fill(world: RecoverWorld, decided: datetime, at: datetime = FIRST, last: bool = False):
    world.clock.at = max(world.clock.at, at + timedelta(seconds=30))
    made = stage(world, brokers=brokers(world), decisions=(decided,))
    return fill_close(
        lambda item, report: made(item, Waits()),
        lambda: on_the_close_working(world.view()),
        world.storage(),
        deployment=DEPLOYMENT,
        run=world.run,
        decisions=(decided,),
        at=at,
        last=last,
        **checked(world),
    )


def the_fill(world: RecoverWorld, name: str) -> Fill:
    (found,) = [f for f in world.view().fills.values() if f.client_order_id == name]
    return found


def test_the_evening_read_fills_an_order_on_the_close_at_the_official_close() -> None:
    world, planned = traded((5, GLD, MOC))
    decided = world.at
    assert closed(world).halt is None
    name = planned[0].client_order_id
    assert world.view().orders[name].state is OrderState.ACKNOWLEDGED
    evening(world)
    done = fill(world, decided)
    assert isinstance(done, DecisionResult) and done.halt is None, done
    assert world.view().orders[name].state is OrderState.FILLED
    found = the_fill(world, name)
    # At the official close, stamped at the close, as the simulator fills every order on it.
    assert (found.price, found.at) == (
        world.snapshot(FIRST).bars[GLD]["1d"][-1].close,
        close_of(DAYS[1]),
    )
    assert result_key(DEPLOYMENT, world.run, FIRST, CLOSE_STAGE) in world.store.blobs


def test_the_evening_fill_equals_the_one_the_next_decisions_recover_gives() -> None:
    tonight, planned = traded((5, GLD, MOC))
    decided = tonight.at
    assert closed(tonight).halt is None
    evening(tonight)
    assert isinstance(fill(tonight, decided), DecisionResult)
    morning, _ = traded((5, GLD, MOC))
    assert closed(morning).halt is None
    morning.decide(close_of(DAYS[2]) - timedelta(minutes=20))
    name = planned[0].client_order_id
    a, b = the_fill(tonight, name), the_fill(morning, name)
    assert (a.qty, a.price, a.at, a.basis) == (b.qty, b.price, b.at, b.basis)


def test_a_repeat_of_the_try_reads_nothing_and_journals_nothing() -> None:
    world, _ = traded((5, GLD, MOC))
    decided = world.at
    assert closed(world).halt is None
    evening(world)
    assert isinstance(fill(world, decided), DecisionResult)
    rows, calls = len(world.rows()), world.log.calls
    again = fill(world, decided)
    assert isinstance(again, Skipped) and "already stored" in again.why
    assert (len(world.rows()), world.log.calls) == (rows, calls)


def test_a_later_try_finds_nothing_working_and_reads_nothing() -> None:
    world, _ = traded((5, GLD, MOC))
    decided = world.at
    assert closed(world).halt is None
    evening(world)
    assert isinstance(fill(world, decided), DecisionResult)
    rows, calls = len(world.rows()), world.log.calls
    evening(world, FIRST + EVERY)
    later = fill(world, decided, FIRST + EVERY)
    assert isinstance(later, Skipped) and "no order on the close" in later.why
    assert (len(world.rows()), world.log.calls) == (rows, calls)


def test_a_day_with_no_order_on_the_close_reads_nothing() -> None:
    world, _ = traded((5, GLD, MARKET))
    decided = world.at
    assert closed(world).halt is None
    evening(world)
    rows = len(world.rows())
    done = fill(world, decided)
    assert isinstance(done, Skipped) and "no order on the close" in done.why
    assert len(world.rows()) == rows


def test_nothing_reads_before_the_runs_own_read_after_the_close_has_its_result() -> None:
    world, planned = traded((5, GLD, MOC))
    decided = world.at
    evening(world)
    rows = len(world.rows())
    done = fill(world, decided)
    assert isinstance(done, Skipped) and "has stored no result" in done.why
    assert len(world.rows()) == rows
    assert world.view().orders[planned[0].client_order_id].state is OrderState.ACKNOWLEDGED


# An absent close stops the work, under hard limit 3


def test_a_close_not_yet_stored_reads_nothing_and_the_next_try_reads_again() -> None:
    world, planned = traded((5, GLD, MOC))
    decided = world.at
    assert closed(world).halt is None
    halted_data(world)
    rows, calls = len(world.rows()), world.log.calls
    done = fill(world, decided)
    assert isinstance(done, Skipped) and "halted" in done.why
    assert (len(world.rows()), world.log.calls) == (rows, calls)
    assert not [a for a in world.alarms.alarms if a.cause.startswith("execution.close-read")]
    # The next try's read holds the close, and fills it.
    evening(world, FIRST + EVERY)
    assert isinstance(fill(world, decided, FIRST + EVERY), DecisionResult)
    assert world.view().orders[planned[0].client_order_id].state is OrderState.FILLED


def test_a_try_whose_data_stored_nothing_reads_nothing() -> None:
    world, _ = traded((5, GLD, MOC))
    decided = world.at
    assert closed(world).halt is None
    done = fill(world, decided)
    assert isinstance(done, Skipped) and "stored no snapshot" in done.why


def test_the_last_try_with_no_close_halts_pages_and_fills_nothing() -> None:
    world, planned = traded((5, GLD, MOC))
    decided = world.at
    assert closed(world).halt is None
    halted_data(world, LAST)
    done = fill(world, decided, LAST, last=True)
    assert isinstance(done, DecisionResult) and done.halt is not None
    assert "has no price" in done.halt.reason and "stale" in done.halt.reason
    (paged,) = [a for a in world.alarms.alarms if a.cause.startswith("execution.close-read")]
    assert "stale" in paged.reason
    # No fill: the order stays working for the next session's first recover.
    assert world.view().orders[planned[0].client_order_id].state is OrderState.ACKNOWLEDGED
    assert not world.view().fills


# The supervisor's match, once an evening read has filled


def wanted(world: RecoverWorld, at: datetime) -> datetime | None:
    return wants_match(
        world.store, world.storage(), deployment=DEPLOYMENT, run=world.run, day=DAYS[1], at=at
    )


def test_the_match_waits_for_an_evening_read_and_runs_once_after_it() -> None:
    world, _ = traded((5, GLD, MOC))
    decided = world.at
    assert closed(world).halt is None
    assert wanted(world, FIRST) is None
    halted_data(world)
    assert isinstance(fill(world, decided), Skipped)
    assert wanted(world, FIRST) is None
    evening(world, FIRST + EVERY)
    assert isinstance(fill(world, decided, FIRST + EVERY), DecisionResult)
    assert wanted(world, FIRST + EVERY) == FIRST + EVERY
    # A match record from the day, older than the evening read, does not count.
    world.store.put(match_key(DEPLOYMENT, world.run, FIRST - timedelta(hours=2)), b"{}")
    assert wanted(world, FIRST + 2 * EVERY) == FIRST + EVERY
    # One stored after it does, so a later try runs no second match.
    world.store.put(match_key(DEPLOYMENT, world.run, FIRST + EVERY + timedelta(seconds=40)), b"{}")
    assert wanted(world, FIRST + 2 * EVERY) is None


def test_the_kind_test_reads_only_orders_on_the_close() -> None:
    assert (MOC, MARKET) == (
        (OrderType.MARKET_ON_CLOSE, TimeInForce.CLS),
        (OrderType.MARKET, TimeInForce.DAY),
    )


# The step as the unit runs it, on CI's one machine, which runs shadow on folders


def _machine(tmp_path, release: str = "sha256:pinned", bundle: str | None = None):
    from ithildinruntime.adapters import FolderStore
    from ithildinruntime.core import PlanDecision, plan_key, sha256_of
    from ithildinruntime.runtime.settings import read_settings
    from tests.test_commands import ON_ONE_MACHINE, _write

    boot = tmp_path / "boot_id"
    boot.write_text("0f3c9b8e-1d2a-4c5b-9e6f-7a8b9c0d1e2f\n")
    pin = tmp_path / "pin"
    pin.write_text("sha256:pinned\n")
    pin.with_name("strategies").write_text("image\n")
    values = ON_ONE_MACHINE | {
        "pin": str(pin),
        "store": str(tmp_path / "store"),
        "pipes": str(tmp_path / "pipes"),
        "lake": str(tmp_path / "lake"),
        "mirror": str(tmp_path / "mirror"),
    }
    settings = read_settings(_write(tmp_path, values), boot)
    decided = close_of(DAYS[1]) - timedelta(minutes=20)
    plan = Plan(
        format=2,
        deployment="ci",
        run=DAYS[1].isoformat(),
        mode=Mode.SHADOW,
        release=release,
        decisions=(PlanDecision(decided, ("chan_bollinger",)),),
        pings=(),
    )
    if bundle is not None:
        plan = BundlePlan(**{**vars(plan), "format": BUNDLE_PLAN_FORMAT, "bundle": bundle})
    store = FolderStore(tmp_path / "store", bucket="ithildin-runtime-ci")
    blob = encode(plan)
    store.create(plan_key("ci", plan.run), blob, sha256_of(blob))
    return settings, store


class _At:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def now(self) -> datetime:
        return self.at

    def monotonic(self) -> float:
        return 0.0

    def after(self, seconds: float) -> object:
        raise NotImplementedError


def _run(settings, component: str, at: datetime) -> int:
    import threading

    from ithildinruntime.runtime import after_sweep

    return after_sweep.run(settings, component, threading.Event(), timer=_At(at))


def test_on_one_machine_data_reads_the_try_and_stores_its_halt_where_the_lake_holds_nothing(
    tmp_path, capsys
) -> None:
    settings, store = _machine(tmp_path)
    assert _run(settings, "data", FIRST) == 0
    stored = decode(store.get(result_key("ci", "2026-11-03", FIRST, DATA_STAGE)), DecisionResult)
    # A lake that holds nothing raises a halt in data's handler, and the step stores it as the
    # receive loop does, so the last try reads it and pages rather than the unit failing.
    assert stored.halt is not None and "manifest.jsonl" in stored.halt.reason
    assert "halted" in capsys.readouterr().err
    # A repeat reads the stored result and stores nothing new.
    assert _run(settings, "data", FIRST + timedelta(minutes=3)) == 0


def test_on_one_machine_execution_builds_its_worker_and_waits_for_the_runs_own_read(
    tmp_path, capsys
) -> None:
    settings, store = _machine(tmp_path)
    assert _run(settings, "execution", FIRST) == 0
    assert "has stored no result" in capsys.readouterr().err
    assert not (tmp_path / "store" / result_key("ci", "2026-11-03", FIRST, CLOSE_STAGE)).exists()


def test_on_one_machine_the_supervisor_runs_no_match_before_an_evening_read(
    tmp_path, capsys
) -> None:
    settings, _ = _machine(tmp_path)
    assert _run(settings, "supervisor", FIRST) == 0
    assert "no evening read waits on the match" in capsys.readouterr().err


@pytest.mark.parametrize("component", ["data", "execution", "supervisor"])
def test_a_pin_on_another_release_than_the_runs_reads_nothing(tmp_path, capsys, component) -> None:
    settings, store = _machine(tmp_path, release="sha256:earlier")
    before = sorted(p for p in (tmp_path / "store").rglob("*") if p.is_file())
    assert _run(settings, component, FIRST) == 0
    assert "the pin names sha256:pinned" in capsys.readouterr().err
    assert sorted(p for p in (tmp_path / "store").rglob("*") if p.is_file()) == before


@pytest.mark.parametrize("component", ["data", "execution", "supervisor"])
def test_a_run_on_other_strategies_than_the_step_holds_reads_nothing(
    tmp_path, capsys, component
) -> None:
    settings, _ = _machine(tmp_path, bundle="b" * 64)
    before = _files(tmp_path)
    assert _run(settings, component, FIRST) == 6
    said = "names bundle bbbbbbbbbbbb, and this process holds the image's strategies"
    then = "so nothing runs and the next session's first recover reads the fills"
    assert f"{said}, {then}" in capsys.readouterr().err
    assert _files(tmp_path) == before


@pytest.mark.parametrize("component", ["data", "execution", "supervisor"])
def test_a_time_outside_the_tries_reads_nothing(tmp_path, capsys, component) -> None:
    settings, _ = _machine(tmp_path)
    assert _run(settings, component, FIRST - timedelta(minutes=1)) == 0
    assert "falls in no try" in capsys.readouterr().err


def test_the_command_takes_one_step_by_name() -> None:
    from ithildinruntime.runtime.after_sweep import main

    for argv in ([], ["alpha"], ["data", "execution"]):
        with pytest.raises(SystemExit) as ended:
            main(argv)
        assert ended.value.code == 2


def _files(tmp_path) -> list:
    return sorted(p for p in (tmp_path / "store").rglob("*") if p.is_file())


@pytest.mark.parametrize("mode", [Mode.PAPER, Mode.LIVE])
@pytest.mark.parametrize("component", ["data", "execution", "supervisor"])
def test_paper_and_live_run_none_of_the_step(tmp_path, capsys, component, mode) -> None:
    from dataclasses import replace

    settings, _ = _machine(tmp_path)
    settings = replace(settings, environment=replace(settings.environment, mode=mode))
    before = _files(tmp_path)
    assert _run(settings, component, FIRST) == 0
    assert capsys.readouterr().err == (
        f"ithildin-after-sweep {component}: {mode.value}'s broker ends orders on the close itself, "
        "so nothing runs\n"
    )
    assert _files(tmp_path) == before


@pytest.mark.parametrize("component", ["data", "execution", "supervisor"])
def test_a_run_that_stored_no_plan_reads_nothing(tmp_path, capsys, component) -> None:
    from ithildinruntime.core import plan_key

    settings, _ = _machine(tmp_path)
    (tmp_path / "store" / plan_key("ci", DAYS[1].isoformat())).unlink()
    before = _files(tmp_path)
    assert _run(settings, component, FIRST) == 0
    assert "stored no plan" in capsys.readouterr().err
    assert _files(tmp_path) == before


@pytest.mark.parametrize("component", ["data", "execution", "supervisor"])
def test_a_try_not_after_the_runs_last_decision_reads_nothing(tmp_path, capsys, component) -> None:
    from ithildinruntime.core import PlanDecision, plan_key, sha256_of

    settings, store = _machine(tmp_path)
    key = plan_key("ci", DAYS[1].isoformat())
    plan = decode(store.get(key), Plan)
    later = Plan(
        format=plan.format,
        deployment=plan.deployment,
        run=plan.run,
        mode=plan.mode,
        release=plan.release,
        decisions=(*plan.decisions, PlanDecision(FIRST, ("chan_bollinger",))),
        pings=plan.pings,
    )
    (tmp_path / "store" / key).unlink()
    blob = encode(later)
    store.create(key, blob, sha256_of(blob))
    before = _files(tmp_path)
    assert _run(settings, component, FIRST) == 0
    assert "is not after the run's last decision" in capsys.readouterr().err
    assert _files(tmp_path) == before


def _stored_close(store, at: datetime, halted: bool) -> None:
    from ithildinruntime.core import sha256_of

    header = BlobHeader(
        format=1,
        deployment="ci",
        run=DAYS[1].isoformat(),
        stage=CLOSE_STAGE,
        kind="execution",
        decision_at=at,
        inputs={},
        release="sha256:pinned",
        config_hashes=HASHES,
    )
    halt = None
    if halted:
        halt = traded((5, GLD, MOC))[0].storage().halt_record(Halt("the store did not answer"))
    blob = encode(DecisionResult(header, (), halt))
    store.create(result_key("ci", DAYS[1].isoformat(), at, CLOSE_STAGE), blob, sha256_of(blob))


def test_data_reads_no_more_once_an_earlier_try_filled(tmp_path, capsys) -> None:
    settings, store = _machine(tmp_path)
    _stored_close(store, FIRST, halted=False)
    before = _files(tmp_path)
    assert _run(settings, "data", FIRST + EVERY) == 0
    assert "already filled, so nothing runs" in capsys.readouterr().err
    assert _files(tmp_path) == before


def test_data_reads_again_after_an_earlier_try_halted(tmp_path, capsys) -> None:
    settings, store = _machine(tmp_path)
    _stored_close(store, FIRST, halted=True)
    assert _run(settings, "data", FIRST + EVERY) == 0
    assert "already filled" not in capsys.readouterr().err
    assert (tmp_path / "store" / result_key("ci", "2026-11-03", FIRST + EVERY, DATA_STAGE)).exists()


def test_a_plan_with_no_decision_reads_nothing() -> None:
    world, _ = traded((5, GLD, MOC))
    done = fill_close(
        lambda item, report: pytest.fail("the read ran"),
        lambda: True,
        world.storage(),
        deployment=DEPLOYMENT,
        run=world.run,
        decisions=(),
        at=FIRST,
        last=True,
        **checked(world),
    )
    assert isinstance(done, Skipped) and "holds no decision" in done.why


def test_a_match_record_at_the_evening_reads_own_time_counts_as_judged() -> None:
    world, _ = traded((5, GLD, MOC))
    decided = world.at
    closed(world)
    evening(world)
    assert isinstance(fill(world, decided), DecisionResult)
    world.store.put(match_key(DEPLOYMENT, world.run, FIRST), b"{}")
    assert wanted(world, FIRST + EVERY) is None


@pytest.mark.parametrize("fault", ["another-time", "other-hashes", "not-a-result"])
def test_a_result_that_is_not_the_tries_own_is_refused_and_nothing_is_stored(fault) -> None:
    world, _ = traded((5, GLD, MOC))
    decided = world.at
    closed(world)
    evening(world)
    made = stage(world, brokers=brokers(world), decisions=(decided,))
    table = _Table({"other": "d" * 64} if fault == "other-hashes" else None)

    def handed(item, report):
        if fault == "another-time":
            return made(Item(decided, item.stage), Waits())
        if fault == "not-a-result":
            return "a fill"
        return made(item, Waits())

    words = {
        "another-time": "the handler returned the result of stage",
        "other-hashes": "naming the configuration hashes",
        "not-a-result": "not a DecisionResult",
    }[fault]
    with pytest.raises((ValueError, TypeError), match=words):
        fill_close(
            handed,
            lambda: True,
            world.storage(),
            deployment=DEPLOYMENT,
            run=world.run,
            decisions=(decided,),
            at=FIRST,
            last=False,
            **checked(world, table),
        )
    key = result_key(DEPLOYMENT, world.run, FIRST, CLOSE_STAGE)
    assert world.storage().read_result(key, FIRST) is None


def test_the_match_judges_a_fill_made_after_an_earlier_try_halted() -> None:
    world, _ = traded((5, GLD, MOC))
    decided = world.at
    closed(world)
    # The first try's read halts on its missing close, and a match runs after it.
    halted_data(world, FIRST)
    assert fill(world, decided, FIRST, last=True).halt is not None
    world.store.put(match_key(DEPLOYMENT, world.run, FIRST + timedelta(seconds=40)), b"{}")
    # The next try fills, and the match judges that fill, since the halted read filled nothing.
    evening(world, FIRST + EVERY)
    done = fill(world, decided, FIRST + EVERY)
    assert isinstance(done, DecisionResult) and done.halt is None and world.view().fills
    assert wanted(world, FIRST + 2 * EVERY) == FIRST + EVERY


def test_the_evening_match_raises_its_alarms_as_the_supervisor_does(tmp_path, monkeypatch) -> None:
    from ithildinruntime.core import Clears
    from ithildinruntime.runtime import after_sweep
    from ithildinruntime.runtime.supervisor.alarms import OUTCOME_MISMATCH, raised

    settings, store = _machine(tmp_path)
    _stored_close(store, FIRST, halted=False)
    sent: list = []

    class _Match:
        through = 0

        def __init__(self, **parts) -> None:
            self.alarm = parts["alarm"]

        def run(self, record: bool) -> datetime:
            self.alarm(OUTCOME_MISMATCH, "an order filled at another price", "s1")
            return FIRST + EVERY

    monkeypatch.setattr(after_sweep, "Match", _Match)
    monkeypatch.setattr(after_sweep.LogAlerts, "alarm", lambda self, alarm: sent.append(alarm))
    assert _run(settings, "supervisor", FIRST + EVERY) == 0
    # The same alarm the supervisor raises for the same mismatch: its deployment in the cause,
    # and on shadow the operator as its clearer.
    (alarm,) = sent
    expected = raised(
        OUTCOME_MISMATCH,
        "an order filled at another price",
        deployment="ci",
        live=False,
        within="s1",
    )
    assert (alarm.cause, alarm.clears) == (expected.cause, expected.clears)
    assert alarm.cause.endswith(":ci:s1") and alarm.clears is Clears.OPERATOR
