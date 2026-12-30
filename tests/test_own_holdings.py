"""A strategy's model reading its own holdings (#993).

docs/architecture/05-building-blocks.md's `#### A model may read its own strategy's holdings` gives
the rules. Every price, fill and strategy here is made up.
"""

from __future__ import annotations

import ast
import functools
import shutil
from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path

import pytest

from ithildinruntime.alpha import AlphaStage, build_model, models
from ithildinruntime.core import (
    BOOK_OUTPUT,
    FORECAST_OUTPUT,
    HOLDINGS_OUTPUT,
    RECOVER_STAGE,
    REPLAY_STAGE,
    SEND_STAGE,
    STRATEGIES,
    VALUATION_OUTPUT,
    Basket,
    BeforeClose,
    DecisionResult,
    Fill,
    Forecast,
    ForecastSet,
    Halt,
    HaltRecord,
    HeldLeg,
    Holdings,
    HoldingsRead,
    InstrumentId,
    Mode,
    OutputFile,
    Signal,
    Snapshot,
    StageKind,
    StrategyConfig,
    WorkingOrder,
    decision_path,
    decision_path_version,
    decode_output,
    encode,
    encode_output,
    held_legs,
    order_id,
    output_key,
    parse_strategy,
    result_key,
)
from ithildinruntime.core.comparison import Compared
from ithildinruntime.core.decision_path import decision_path_files
from ithildinruntime.execution.brokers.faults import Faults, FillPart
from ithildinruntime.journal import (
    DecisionEntry,
    HoldEntry,
    Journal,
    StrategyOffEntry,
    View,
    record_of,
)
from ithildinruntime.monitoring.replay import Replayed, ReplayInputs
from ithildinruntime.runtime.alpha_worker import alpha_rows
from ithildinruntime.runtime.deployment import stage_table
from ithildinruntime.runtime.loop import Item, Table, routes
from tests.support import gates
from tests.support.journals import AT, BY, GLD, USO, fill
from tests.support.recover_world import RecoverWorld, Waits
from tests.support.replaying import Replaying
from tests.support.replication import FIRST_DECISION
from tests.support.send_world import SendWorld, strategy
from tests.support.sim_world import FULL, after, close_of
from tests.support.spreads import DAYS as SESSIONS
from tests.support.spreads import made as series
from tests.support.spreads import snapshot
from tests.support.trading import ACCOUNT, DEPLOYMENT, RUN, STRATEGY, free_of_cost, table_of
from tests.test_alpha import (
    CLOSE,
    HAND_SNAPSHOT,
    data_header,
    handler,
    run,
    store,
    write_data,
)
from tests.test_outside_fill import _sold, confirmed
from tests.test_recover import DAYS, flat_prices
from tests.test_replay import Changed, journaled

D = Decimal
HOUR = timedelta(hours=1)


# 1. The entry price and the opening time, worked out from fills


def fills(*made: tuple[object, object], instrument: InstrumentId = GLD) -> list[Fill]:
    """Fills of these shares and prices, an hour apart from `AT`."""
    return [
        fill(f"f{n}", f"b{n}", qty, price, instrument, at=AT + n * HOUR)
        for n, (qty, price) in enumerate(made)
    ]


@pytest.mark.parametrize(
    ("made", "qty", "price", "opened"),
    [
        ([(10, 50)], 10, "50", 0),
        # 10 × 50 and 30 × 54 are 2,120 over 40 shares.
        ([(10, 50), (30, 54)], 40, "53", 0),
        # A part sold leaves the price of what is still held.
        ([(10, 50), (30, 54), (-25, 99)], 15, "53", 0),
        # And the next buy averages with that: 15 × 53 and 5 × 73 are 1,160 over 20.
        ([(10, 50), (30, 54), (-25, 99), (5, 73)], 20, "58", 0),
        # Sold to zero and bought again: the first holding leaves nothing behind.
        ([(10, 50), (-10, 60), (4, 70)], 4, "70", 2),
        # Through zero in one fill: the 5 left short opened at that fill, at its price.
        ([(10, 50), (-15, 60)], -5, "60", 1),
        # A short averages, and a part bought back leaves its price.
        ([(-10, 50), (-10, 40), (5, 10)], -15, "45", 0),
        ([(-10, 50), (12, 40)], 2, "40", 1),
        # 100 and 2 × 101 are 302 over 3, which is 100.6666…
        ([(1, 100), (2, 101)], 3, "100.6667", 0),
        # A tie rounds to the even digit: 1.00005 to 1.0000, and 1.00015 to 1.0002.
        ([(1, "1.0000"), (1, "1.0001")], 2, "1.0000", 0),
        ([(1, "1.0001"), (1, "1.0002")], 2, "1.0002", 0),
    ],
)
def test_1_the_leg_a_list_of_fills_leaves(made, qty, price, opened) -> None:
    assert held_legs(fills(*made)) == {GLD: HeldLeg(D(qty), D(price), AT + opened * HOUR)}


def test_1_fills_that_end_at_zero_leave_no_leg() -> None:
    assert held_legs([]) == {}
    assert held_legs(fills((10, 50), (-4, 60), (-6, 70))) == {}


def test_1_each_instrument_is_its_own_leg() -> None:
    made = [*fills((10, 50)), *fills((-3, 20), (-1, 24), instrument=USO)]
    assert held_legs(made) == {
        GLD: HeldLeg(D(10), D(50), AT),
        USO: HeldLeg(D(-4), D(21), AT),
    }


def test_1_the_average_is_rounded_once_at_the_end() -> None:
    # Thirds round at each step to 100.6667, then to 100.7501. The exact average is 100.75.
    assert held_legs(fills((1, 100), (2, 101), (1, 101)))[GLD].entry_price == D("100.75")


def test_1_fills_count_in_the_order_given_and_not_by_their_times() -> None:
    """A broker's own sale is confirmed after a newer fill of the platform's, and moves the book
    then."""
    first, late, newer = fills((10, 50), (-10, 60), (6, 80))
    # By their times the sale empties the leg and the 6 open a new one.
    assert held_legs([first, late, newer]) == {GLD: HeldLeg(D(6), D(80), AT + 2 * HOUR)}
    # As the book moved, the 6 average in, and the sale leaves the price: 980 over 16.
    assert held_legs([first, newer, late]) == {GLD: HeldLeg(D(6), D("61.25"), AT)}


def test_1_a_fill_of_zero_shares_halts() -> None:
    with pytest.raises(Halt, match="zero shares"):
        held_legs(fills((0, 50)))


def test_1_the_callers_decimal_context_changes_nothing() -> None:
    made = fills((1, "1234567.1234"), (2, "7654321.4321"))
    plain = held_legs(made)
    with localcontext() as context:
        context.prec = 3
        assert held_legs(made) == plain


# 2. The setting


def asking(name: str = "chan", more: str = "reads_holdings = true") -> StrategyConfig:
    return parse_strategy(name, f'instruments = ["GLD", "USO"]\n[alpha]\n{more}\n'.encode())


def test_2_the_key_is_the_platforms_and_the_model_never_sees_it() -> None:
    asks = asking(more='model = "m"\nreads_holdings = true')
    assert asks.reads_holdings and dict(asks.section("alpha")) == {"model": "m"}
    for more in ('model = "m"', 'model = "m"\nreads_holdings = false'):
        assert not asking(more=more).reads_holdings
        assert dict(asking(more=more).section("alpha")) == {"model": "m"}


def test_2_a_file_with_no_alpha_section_asks_for_nothing() -> None:
    assert not parse_strategy("chan", b'instruments = ["GLD"]\n').reads_holdings


@pytest.mark.parametrize("value", ['"true"', "1", "0", "[]", "{}", "2026-11-02"])
def test_2_a_value_that_is_not_true_or_false_is_refused(value: str) -> None:
    with pytest.raises(Halt, match="reads_holdings = .*not true or false"):
        asking(more=f"reads_holdings = {value}")


class Takes:
    """A model of each signature a file and its model can disagree in."""

    class Snapshot:
        def forecast(self, snapshot): ...

    class Both:
        def forecast(self, snapshot, holdings): ...

    class Optional:
        def forecast(self, snapshot, holdings=None): ...

    class Rest:
        def forecast(self, snapshot, *rest): ...

    class Keywords:
        def forecast(self, snapshot, **rest): ...

    class Named:
        def forecast(self, snapshot, *, holdings): ...

    class Three:
        def forecast(self, snapshot, holdings, more): ...

    class NoneAtAll:
        def forecast(self): ...

    class Wrapped:
        """Its wrapper gives the holdings a default that the function it names does not show."""

        def forecast(self, snapshot, holdings=None): ...

        def _plain(self, snapshot): ...

        functools.update_wrapper(forecast, _plain)


@pytest.mark.parametrize("reads", [True, False])
@pytest.mark.parametrize("kind", [k for k in vars(Takes).values() if isinstance(k, type)])
def test_2_a_model_takes_exactly_what_its_file_has_it_handed(monkeypatch, kind, reads) -> None:
    monkeypatch.setattr(models, "MODELS", {"m": lambda strategy: kind()})
    config = asking(more=f'model = "m"\nreads_holdings = {str(reads).lower()}')
    if kind is (Takes.Both if reads else Takes.Snapshot):
        assert isinstance(build_model(config), kind)
        return
    with pytest.raises(Halt, match="takes other arguments than the snapshot") as halted:
        build_model(config)
    assert ("its holdings" in halted.value.reason) is reads


def test_2_the_row_of_a_strategy_that_asks_reads_recover_and_no_other_does() -> None:
    asks, other = asking(), asking("other", 'model = "m"')
    rows = {row.name: row.inputs for row in alpha_rows([asks, other])}
    assert rows == {"alpha/chan": ("data", RECOVER_STAGE), "alpha/other": ("data",)}

    def heard(*strategies: StrategyConfig) -> set[str]:
        made = routes(stage_table(strategies), DEPLOYMENT)
        return {r.key for r in made if r.reader == "alpha" and r.key.endswith("/result.json")}

    assert heard(other) == {"/data/result.json"}
    assert heard(asks, other) == {"/data/result.json", f"/{RECOVER_STAGE}/result.json"}


def test_2_recovers_row_comes_before_every_models_whoever_asks() -> None:
    for strategies in ([asking()], [asking(more='model = "m"')]):
        names = [row.name for row in stage_table(strategies).stages]
        assert names.index(RECOVER_STAGE) < names.index("alpha/chan")


# 3. What recover stores


def stored(world: RecoverWorld) -> dict[str, Holdings]:
    return dict(world.entry(HOLDINGS_OUTPUT).by_strategy)


def recovered(world: RecoverWorld, *readers: str) -> dict[str, Holdings]:
    result = world.recover(world.stage(readers=readers))
    assert result.halt is None, result.halt.reason
    # The result lists the file last, after the book it was worked out from.
    assert [ref.key for ref in result.outputs][-1] == world.key(HOLDINGS_OUTPUT)
    return stored(world)


def test_3_recover_stores_what_a_strategy_holds_paid_and_still_works() -> None:
    world = RecoverWorld(flat_prices() | {GLD: {day: 100 + n for n, day in enumerate(DAYS)}})
    world.day(DAYS[1], [(10, GLD), (-20, USO)])
    world.day(DAYS[2], [(10, GLD)])
    world.prepare(close_of(DAYS[3]))
    found = recovered(world, gates.CHAN)
    # 10 at 101 and 10 at 102.
    legs = {
        GLD: HeldLeg(D(20), D("101.5"), close_of(DAYS[1])),
        USO: HeldLeg(D(-20), D(50), close_of(DAYS[1])),
    }
    assert found == {gates.CHAN: Holdings(gates.CHAN, legs, ())}


def test_3_a_working_order_is_there_with_its_unfilled_shares() -> None:
    from tests.test_recover import ready

    world = ready()
    found = recovered(world, gates.CHAN)[gates.CHAN]
    assert found.working == (WorkingOrder(GLD, D(5)),)
    working = world.entry(BOOK_OUTPUT).open_orders_by_strategy[gates.CHAN]
    assert [(o.instrument, o.qty) for o in working] == [(GLD, D(5))]


def test_3_each_strategy_gets_its_own_fills_and_working_orders_alone() -> None:
    """`two` buys GLD at 110 and sells it at 120 while `chan` holds 3 bought at 100.

    That round trip leaves no shares, so counting it as `chan`'s changes only the price.
    """
    days = [FULL, *(after(FULL, n) for n in range(1, 4))]
    closes = {GLD: {d: 100 + 10 * n for n, d in enumerate(days)}, USO: dict.fromkeys(days, 20)}
    world = SendWorld(
        closes,
        strategies=(strategy(), strategy("two")),
        others=(gates.constraints(strategy="two"),),
    )
    targets = [((3, 0), (0, 0)), ((3, 0), (3, -2)), ((3, 0), (0, -2)), ((1, 0), (1, -2))]
    for day, wanted in zip(days, targets, strict=True):
        # The last day's orders still work at a second decision before the same close.
        at = close_of(day) - timedelta(minutes=40 if day == days[-1] else 0)
        named = zip((gates.CHAN, "two"), wanted, strict=True)
        world.ready(at, {name: {GLD: gld, USO: uso} for name, (gld, uso) in named})
        sent = world.send_stage()
        assert sent.halt is None, sent.halt.reason
    world.prepare(close_of(days[-1]) - timedelta(minutes=20))
    assert recovered(world, gates.CHAN, "two") == {
        gates.CHAN: Holdings(
            gates.CHAN,
            {GLD: HeldLeg(D(3), D(100), close_of(days[0]))},
            # Two of the three on their way out.
            (WorkingOrder(GLD, D(-2)),),
        ),
        "two": Holdings(
            "two",
            {USO: HeldLeg(D(-2), D(20), close_of(days[1]))},
            (WorkingOrder(GLD, D(1)),),
        ),
    }


def test_3_a_flat_strategy_is_in_the_file_with_no_leg() -> None:
    world = RecoverWorld(flat_prices())
    world.prepare(close_of(DAYS[1]))
    # Each asking strategy is there, in order of name, whether or not it ever traded.
    found = recovered(world, "other", gates.CHAN)
    assert found == {name: Holdings(name, {}, ()) for name in (gates.CHAN, "other")}


def test_3_with_no_strategy_asking_no_file_is_stored_and_no_other_byte_moves() -> None:
    def files(*readers: str) -> dict[str, bytes]:
        world = RecoverWorld(flat_prices())
        world.day(DAYS[1], [(10, GLD)])
        world.prepare(close_of(DAYS[2]))
        world.recover(world.stage(readers=readers))
        return dict(world.stored())

    plain, asked = files(), files(gates.CHAN)
    assert "holdings.json" not in plain
    assert asked.keys() - plain.keys() == {"holdings.json"}
    assert {name: data for name, data in asked.items() if name != "holdings.json"} == plain


@pytest.mark.parametrize("found", [0, 3, 5])
def test_3_shares_the_fills_do_not_give_halt_with_no_book_stored(monkeypatch, found) -> None:
    world = RecoverWorld(flat_prices())
    world.day(DAYS[1], [(10, GLD), (4, USO)])
    world.prepare(close_of(DAYS[2]))
    whole = held_legs

    def short(made: Iterable[Fill]) -> dict:
        legs = whole(made)
        uso = legs.pop(USO)
        return legs | ({USO: replace(uso, qty=D(found))} if found else {})

    monkeypatch.setattr("ithildinruntime.execution.recover.held_legs", short)
    result = world.recover(world.stage(readers=[gates.CHAN]))
    assert result.halt is not None
    assert f"USO is {found} by its fills and 4 in the book" in result.halt.reason
    assert "GLD is" not in result.halt.reason
    assert not {"book.json", "valuation.json", "holdings.json"} & set(world.stored())
    # The same journal recovers where no strategy asks.
    world.store.drop(result_key("d-7", world.run, world.at, RECOVER_STAGE))
    assert world.recover().halt is None


def test_3_a_brokers_own_sale_is_the_strategys_that_its_confirmation_names() -> None:
    world, sale, _ = _sold(close_of(DAYS[2]) + timedelta(hours=16), sold=D(60))
    held = recovered(world, gates.CHAN)[gates.CHAN]
    # 60 of the 100 bought at 50 went at 45, and the rest keep their price.
    assert held.legs == {USO: HeldLeg(D(40), D(50), close_of(DAYS[1]))}


def test_3_a_sale_confirmed_after_a_newer_fill_counts_where_the_journal_moved_the_book() -> None:
    """The broker's sale of 4 is dated between the two buys, and confirmed after both.

    10 at 50 and 10 at 80 average 65, which the sale leaves. In the order of the broker's own
    times it would be 6 at 50 and 10 at 80, which is 68.75 over the same 16 shares.
    """
    world = RecoverWorld(flat_prices() | {GLD: {d: 80 if d >= DAYS[2] else 50 for d in DAYS}})
    world.day(DAYS[1], [(10, GLD)])
    world.day(DAYS[2], [(10, GLD)])
    world.day(DAYS[3], [])
    world.prepare(close_of(DAYS[4]))
    confirmed(world, -4, 45, GLD, close_of(DAYS[1]) + timedelta(hours=16))
    held = recovered(world, gates.CHAN)[gates.CHAN]
    assert held.legs == {GLD: HeldLeg(D(16), D(65), close_of(DAYS[1]))}


def test_3_a_second_attempt_stores_the_same_bytes_and_takes_the_first_books_fills() -> None:
    world = RecoverWorld(flat_prices())
    world.day(DAYS[1], [(10, GLD)])
    world.prepare(close_of(DAYS[2]))
    stage = world.stage(readers=[gates.CHAN])
    first = world.attempt(stage)
    kept = dict(world.stored())
    again = world.attempt(world.stage(readers=[gates.CHAN]))
    assert first.halt is None and again.halt is None
    assert again.outputs == first.outputs and dict(world.stored()) == kept


def test_3_a_second_attempt_takes_the_fills_of_the_book_the_first_stored(monkeypatch) -> None:
    """The first attempt stored its book and died, and the journal grew before the second."""
    world = RecoverWorld(flat_prices())
    world.day(DAYS[1], [(10, GLD)])
    world.prepare(close_of(DAYS[2]))
    whole = dict(recovered(world, gates.CHAN))
    for name in (VALUATION_OUTPUT, HOLDINGS_OUTPUT):
        world.store.drop(world.key(name))
    through = world.entry(BOOK_OUTPUT).replayed_through
    world._record(StrategyOffEntry(gates.CHAN, '"off-1"', AT, "a drill", BY))
    read, fills_of = [], View.fills_by_strategy

    def noted(view: View, upto: int):
        read.append(upto)
        return fills_of(view, upto)

    monkeypatch.setattr(View, "fills_by_strategy", noted)
    assert recovered(world, gates.CHAN) == whole
    # It works them out from its own newer book first, and stores those of the stored one.
    assert read[-1] == through < read[0]
    assert world.entry(BOOK_OUTPUT).replayed_through == through


def test_3_stored_holdings_other_than_its_books_halt() -> None:
    world = RecoverWorld(flat_prices())
    world.day(DAYS[1], [(10, GLD)])
    world.prepare(close_of(DAYS[2]))
    world.attempt(world.stage(readers=[gates.CHAN]))
    held = world.file(HOLDINGS_OUTPUT)
    other = HoldingsRead({gates.CHAN: holdings_of(gates.CHAN, 10)})
    assert other != held.entries[0]
    file = encode_output(HoldingsRead, OutputFile(held.header, (other,), False))
    world.store.put(world.key(HOLDINGS_OUTPUT), file)
    result = world.attempt(world.stage(readers=[gates.CHAN]))
    assert result.halt is not None and "holds other holdings than" in result.halt.reason


def test_3_the_journal_gives_each_strategys_fills_up_to_an_entry() -> None:
    world = RecoverWorld(flat_prices())
    world.day(DAYS[1], [(10, GLD)])
    world.day(DAYS[2], [(3, GLD)])
    world.decide(close_of(DAYS[3]))
    view = world.view()
    at = [seq for seq in range(1, view.through.seq + 1)]
    counts = [len(view.fills_by_strategy(seq).get(gates.CHAN, ())) for seq in at]
    assert counts[0] == 0 and counts[-1] == 2 and counts == sorted(counts)
    assert [f.qty for f in view.fills_by_strategy(view.through.seq)[gates.CHAN]] == [10, 3]


# 4. What the alpha stage reads


SEEN: list[Holdings] = []


class Records:
    """A test model that keeps what it was handed and forecasts one share of GLD."""

    def __init__(self, strategy: StrategyConfig) -> None:
        self._name = strategy.name

    def forecast(self, snapshot: Snapshot, holdings: Holdings) -> ForecastSet:
        SEEN.append(holdings)
        return forecast_of(self._name, 1, holdings)


def forecast_of(name: str, direction: int, holdings: Holdings) -> ForecastSet:
    day = AT.date()
    held = holdings.legs.get(GLD)
    return ForecastSet(
        forecasts=(Forecast(name, Basket({GLD: D(1), USO: D(0)}), direction, 1, D(1)),),
        signals=(Signal("entry", D(0) if held is None else held.entry_price, day, day),),
    )


def holdings_of(name: str, qty: int) -> Holdings:
    return Holdings(name, {GLD: HeldLeg(D(qty), D(50), AT)}, ())


@pytest.fixture
def world(tmp_path: Path, monkeypatch):
    """An alpha stage per asking strategy, with data's snapshot stored and recover's result not."""
    monkeypatch.setattr(models, "MODELS", {"records": Records})
    SEEN.clear()
    configs = [asking(name, 'model = "records"\nreads_holdings = true') for name in ("chan", "b")]
    table = stage_table(configs)
    storage = store(tmp_path)
    write_data(storage, HAND_SNAPSHOT, table)
    return storage, table


def write_holdings(storage, table, *held: Holdings, halt=None, keyed: str | None = None) -> None:
    header = replace(data_header(CLOSE, table), stage=RECOVER_STAGE)
    outputs = ()
    if halt is None:
        read = HoldingsRead({keyed or one.strategy: one for one in held})
        file = encode_output(HoldingsRead, OutputFile(header, (read,), False))
        key = output_key(DEPLOYMENT, header.run, CLOSE, RECOVER_STAGE, HOLDINGS_OUTPUT)
        outputs = (storage.put(StageKind.CAPTURING, key, file).ref,)
    key = result_key(DEPLOYMENT, header.run, CLOSE, RECOVER_STAGE)
    storage.put_result(key, DecisionResult(header, outputs, halt))


def test_4_each_asking_strategy_is_handed_its_own_holdings_and_no_other(world) -> None:
    storage, table = world
    write_holdings(storage, table, holdings_of("chan", 7), holdings_of("b", 9))
    for name, qty in (("chan", 7), ("b", 9)):
        result = run(handler(storage, table, name), CLOSE, name)
        assert result.halt is None, result.halt.reason
        assert SEEN.pop() == holdings_of(name, qty) and SEEN == []
        # The result names the file, so a rewrite of it shows.
        named = [key for key in result.header.inputs if key.endswith("/holdings.json")]
        assert len(named) == 1


@pytest.mark.parametrize("case", ["no result", "left out", "another's", "halted", "no file"])
def test_4_holdings_that_cannot_be_read_halt_and_never_read_as_flat(world, case) -> None:
    storage, table = world
    if case == "left out":
        write_holdings(storage, table, holdings_of("b", 9))
    elif case == "another's":
        write_holdings(storage, table, holdings_of("b", 9), keyed="chan")
    elif case == "halted":
        halt = HaltRecord("the book differs", None, (), (), ())
        write_holdings(storage, table, halt=halt)
    elif case == "no file":
        header = replace(data_header(CLOSE, table), stage=RECOVER_STAGE)
        key = result_key(DEPLOYMENT, header.run, CLOSE, RECOVER_STAGE)
        storage.put_result(key, DecisionResult(header, (), None))
    result = run(handler(storage, table), CLOSE)
    assert result.halt is not None and result.outputs == () and SEEN == []
    said = {
        "no result": "is not stored",
        "left out": "no holdings of strategy chan",
        "another's": "no holdings of strategy chan",
        "halted": "the book differs",
        "no file": "holdings",
    }
    assert said[case] in result.halt.reason
    assert (result.halt.cause is not None) is (case == "halted")


def test_4_a_strategy_that_does_not_ask_reads_nothing_of_recovers(tmp_path) -> None:
    from tests.test_alpha import SMALL

    table, storage = stage_table([SMALL]), store(tmp_path)
    write_data(storage, HAND_SNAPSHOT, table)
    result = run(handler(storage, table), CLOSE)
    assert result.halt is None
    assert not [key for key in result.header.inputs if RECOVER_STAGE in key]


@pytest.mark.parametrize("asks", [True, False])
def test_4_a_stage_built_against_its_strategys_file_is_refused(tmp_path, asks) -> None:
    with pytest.raises(ValueError, match="reads recover's result only where"):
        AlphaStage(
            replace(asking(), reads_holdings=asks),
            store(tmp_path),
            stage="alpha/chan",
            kind=StageKind.DETERMINISTIC,
            data_stage="data",
            recover_stage=None if asks else RECOVER_STAGE,
            deployment=DEPLOYMENT,
            run=RUN,
            release="r1",
            config_hashes={},
        )


# 5. A run through every stage, and its replay


class AboveEntry:
    """A test model that holds GLD until its close is 3 above its own entry price, then sells."""

    def __init__(self, strategy: StrategyConfig) -> None:
        self._name = strategy.name

    def forecast(self, snapshot: Snapshot, holdings: Holdings) -> ForecastSet:
        leg = holdings.legs.get(GLD)
        close = snapshot.bars[GLD]["1d"][-1].close
        sells = leg is not None and close >= leg.entry_price + 3
        return forecast_of(self._name, 0 if sells else 1, holdings)


def _asking_file(reads: str = "true") -> bytes:
    """The tracked file with its costs at zero and its alpha section the test model's."""
    text = free_of_cost((STRATEGIES / "chan_bollinger.toml").read_bytes()).decode()
    head, _, rest = text.partition("[alpha]\n")
    _, mark, tail = rest.partition("\n[")
    return f'{head}[alpha]\nmodel = "above_entry"\nreads_holdings = {reads}\n{mark}{tail}'.encode()


FIRST = SESSIONS.index(FIRST_DECISION)
# GLD's close at each decision. Bought at 100, 104 is the first close 3 above it.
CLOSES = [100, 102, 104, 101, 103]


def _bars(closes: list[int]) -> Snapshot:
    """GLD at `closes` from the first decision's session on, and at 100 before it."""
    before = 40
    days = SESSIONS[FIRST - before : FIRST + len(closes)]
    made = series(days, [100] * before + closes, [50] * len(days))
    return snapshot(made.gld, made.uso)


def _trading(root: Path, table: Table, closes: list[int], **changes: object) -> Replaying:
    """A run whose first decision reads the first of `closes`."""
    return Replaying(_bars(closes), root, table=table, **changes)


@pytest.fixture
def asks_table(monkeypatch) -> Table:
    monkeypatch.setattr(models, "MODELS", {**models.MODELS, "above_entry": AboveEntry})
    return table_of(parse_strategy("chan_bollinger", _asking_file()))


@pytest.fixture
def trading(tmp_path: Path, asks_table: Table) -> Replaying:
    return _trading(tmp_path, asks_table, CLOSES)


def _outputs(trading: Replaying, at: datetime, stage: str, name: str, kind: type):
    key = output_key(DEPLOYMENT, RUN, at, stage, name)
    return decode_output((trading.store_root / key).read_bytes(), kind).entries


def _direction(trading: Replaying, at: datetime) -> int:
    (made,) = _outputs(trading, at, "alpha/chan_bollinger", FORECAST_OUTPUT, Forecast)
    return made.direction


def _leg(trading: Replaying, at: datetime) -> HeldLeg | None:
    (read,) = _outputs(trading, at, RECOVER_STAGE, HOLDINGS_OUTPUT, HoldingsRead)
    return read.by_strategy["chan_bollinger"].legs.get(GLD)


def _matched(trading: Replaying, at: datetime, replayer: Changed | None = None) -> None:
    (one,) = trading.compare(at, replayer).decisions
    assert one.end is Compared.MATCHED, one.why


def _planned(trading: Replaying, at: datetime) -> list[Decimal]:
    """The shares of GLD each order the decision journaled is for."""
    records = [record_of(entry) for entry in Journal(trading.made.store, ACCOUNT).read()]
    (made,) = [r for r in records if isinstance(r, DecisionEntry) and r.decision_at == at]
    return [o.qty for o in made.orders if o.instrument == GLD]


def test_5_a_forecast_follows_the_entry_price_and_a_replay_gives_the_same(trading) -> None:
    held, directions, replayed = [], [], []

    def look(inputs: ReplayInputs, made: Replayed) -> None:
        key = output_key(DEPLOYMENT, RUN, inputs.decision_at, RECOVER_STAGE, HOLDINGS_OUTPUT)
        (read,) = decode_output(made.store.get(key), HoldingsRead).entries
        replayed.append(read.by_strategy["chan_bollinger"].legs.get(GLD))

    for n in range(len(CLOSES)):
        at = trading.decide(n)
        held.append(_leg(trading, at))
        directions.append(_direction(trading, at))
        _matched(trading, at, Changed(trading.replayer, look=look))
    assert replayed == held
    # Bought at 100, held at 102, sold at 104, and bought again at 101.
    assert directions == [1, 1, 0, 1, 1]
    assert [leg is None for leg in held] == [True, False, False, True, False]
    assert held[1].entry_price == 100 and held[4].entry_price == 101
    days = [close_of(SESSIONS[FIRST + n]) for n in range(len(CLOSES))]
    assert [leg.opened_at for leg in held if leg] == [days[0], days[0], days[3]]


def test_5_a_second_run_of_the_two_stages_gives_the_same_bytes(tmp_path, asks_table) -> None:
    name = "alpha/chan_bollinger"
    stored = []
    for root in (tmp_path / "one", tmp_path / "two"):
        root.mkdir()
        trading = _trading(root, asks_table, CLOSES)
        trading.decide(0)
        at = trading.decide(1)
        first = trading.made.storage.read_result(result_key(DEPLOYMENT, RUN, at, name), at)
        # The alpha stage again in one store, as a redelivered event runs it.
        assert trading.handlers[name](Item(at, name), Waits()) == first
        files = [(RECOVER_STAGE, HOLDINGS_OUTPUT), (name, FORECAST_OUTPUT)]
        keys = [output_key(DEPLOYMENT, RUN, at, stage, file) for stage, file in files]
        stored.append([(trading.store_root / key).read_bytes() for key in keys])
    assert stored[0] == stored[1]


def test_5_a_run_with_no_strategy_asking_stores_no_holdings(tmp_path) -> None:
    trading = _trading(tmp_path, table_of(STRATEGY), [100])
    at = trading.decide(0)
    made = trading.store_root / output_key(DEPLOYMENT, RUN, at, RECOVER_STAGE, BOOK_OUTPUT)
    assert made.exists() and not (made.parent / "holdings.json").exists()


def test_5_an_entry_partly_filled_exits_only_what_it_holds(tmp_path, asks_table) -> None:
    opens = close_of(SESSIONS[FIRST])
    part = Faults({order_id("chan_bollinger", opens, 1): FillPart(D(3))})
    trading = _trading(tmp_path, asks_table, [100, 104], faults=part)
    first = trading.decide(0)
    (wanted,) = _planned(trading, first)
    assert wanted > 3
    # The rest of the order expired, so 3 shares bought at 100 are all there is to sell.
    second = trading.decide(1)
    assert _leg(trading, second) == HeldLeg(D(3), D(100), opens)
    assert _direction(trading, second) == 0 and _planned(trading, second) == [-3]


def test_5_an_entry_still_working_halts_a_decision_that_needs_another_order(
    tmp_path, asks_table
) -> None:
    """Two decisions before one close. The second sees the first's order working, and wants more
    shares at the lower price."""
    trading = _trading(tmp_path, asks_table, [100])
    (wanted,) = _planned(trading, trading.decide(0, before=timedelta(minutes=40)))
    trading.every_session = _bars([90])
    at = trading.decide(0, before=timedelta(minutes=20))
    (read,) = _outputs(trading, at, RECOVER_STAGE, HOLDINGS_OUTPUT, HoldingsRead)
    held = read.by_strategy["chan_bollinger"]
    assert held == Holdings("chan_bollinger", {}, (WorkingOrder(GLD, wanted),))
    sent = trading.made.storage.read_result(result_key(DEPLOYMENT, RUN, at, SEND_STAGE), at)
    assert sent is not None and sent.halt is not None
    assert "has an open order in GLD" in sent.halt.reason and "#272" in sent.halt.reason


# 6. What a comparison and the decision path make of it


def test_6_the_comparison_is_told_which_model_stages_read_holdings(tmp_path, asks_table) -> None:
    from ithildinruntime.runtime.monitoring_worker import MonitoringWorker
    from tests.test_monitoring import World as Monitored
    from tests.test_replay_comparison import Day

    world = Monitored(tmp_path)
    for strategies, holders in (
        ([asking(), asking("b", 'model = "m"')], ("alpha/chan",)),
        ([asking("b", 'model = "m"')], ()),
    ):
        made = MonitoringWorker(
            mode=Mode.SHADOW,
            storage=world.storage,
            store=world.store,
            alerts=world.channel,
            timer=world.timer,
            clock=None,
            plan=Day(world, times=(BeforeClose(25), BeforeClose(20))).plan,
            deployment=DEPLOYMENT,
            table=stage_table(strategies),
            record=world.lines.append,
            account="an-account",
        )
        assert made.handlers[REPLAY_STAGE]._reads.holders == holders


@pytest.mark.parametrize("held", [True, False])
def test_6_a_hold_explains_an_asking_models_halt_on_shadow_alone(
    trading: Replaying, held: bool
) -> None:
    """Shadow's model halted and the rest of its decision went on, as where a missing forecast
    reads as no change."""
    at = trading.decide(0)
    key = result_key(DEPLOYMENT, RUN, at, "alpha/chan_bollinger")
    stored = trading.made.storage.read_result(key, at)
    halted = replace(stored, outputs=(), halt=HaltRecord("recover halted", None, (), (), ()))
    (trading.store_root / key).write_bytes(encode(halted))
    if held:
        firing = f"execution-book_differs-{at:%Y%m%dT%H%M%SZ}-1"
        journaled(trading, HoldEntry(firing, "the book differs"), at)
    (one,) = trading.compare(at).decisions
    assert one.end is (Compared.EXPLAINED if held else Compared.DIFFERS), one.why
    assert "alpha/chan_bollinger stored a halt on shadow alone" in one.why


PACKAGE = Path(decision_path.__file__).parents[1]
TRADED = parse_strategy("chan_bollinger", (STRATEGIES / "chan_bollinger.toml").read_bytes())
ASKS = replace(TRADED, reads_holdings=True)


@pytest.fixture
def package(tmp_path: Path) -> Path:
    copied = tmp_path / "package"
    shutil.copytree(PACKAGE, copied, ignore=shutil.ignore_patterns("__pycache__"))
    return copied


@pytest.mark.parametrize(
    ("file", "old", "new"),
    [
        # An add that leaves the average, which changes what a model is told it paid.
        ("core/own_holdings.py", "paid / Fraction(left)", "was.average"),
        ("core/own_holdings.py", "entry_price: Price", "entry_price: Quantity"),
        ("core/exact.py", "round(value * 10**n)", "int(value * 10**n)"),
        ("core/exact.py", "def _rounding(", "def _rounding(more=0, *, "),
        ("core/exact.py", "def rounded(", "def rounded(more=0, *, "),
        (
            "core/records.py",
            "Price = Annotated[Decimal, Places(4)]",
            "Price = Annotated[Decimal, Places(2)]",
        ),
    ],
)
def test_6_how_holdings_are_worked_out_is_in_an_asking_strategys_version_alone(
    package: Path, file: str, old: str, new: str
) -> None:
    asks, other = decision_path_version(ASKS, package), decision_path_version(TRADED, package)
    text = (package / file).read_text()
    assert text.count(old) == 1
    (package / file).write_text(text.replace(old, new))
    assert decision_path_version(ASKS, package) != asks
    assert decision_path_version(TRADED, package) == other


def test_6_asking_is_itself_part_of_the_version() -> None:
    assert decision_path_version(ASKS) != decision_path_version(TRADED)
    own = "core/own_holdings.py"
    assert own in decision_path_files(ASKS)[1] and own not in decision_path_files(TRADED)[1]


def test_6_all_the_function_uses_of_core_is_covered_or_named_here() -> None:
    """A new import in the file has to go in the version, or be a name with no arithmetic."""
    tree = ast.parse((PACKAGE / "core" / "own_holdings.py").read_text())
    taken = {
        (n.module, a.name)
        for n in ast.walk(tree)
        if isinstance(n, ast.ImportFrom) and n.level
        for a in n.names
    }
    named = {
        (Path(file).stem, name)
        for held in (decision_path._NAMED, decision_path._HOLDINGS_NAMED)
        for file, names in held.items()
        for name in names
    }
    shapes = {("codec", "places"), ("halt", "Halt")}
    shapes |= {("records", name) for name in ("Fill", "InstrumentId")}
    assert taken - named == shapes
