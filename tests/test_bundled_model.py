"""A model that comes from a strategy bundle, loaded by `alpha/bundled.py`, for #953.

1. Two example bundles give the image's orders but for the strategy's name.
2. Any fault in loading a model is a halt that names its file.
3. A load leaves nothing another module can import, and a name the syntax tree hid still
   reaches no withheld builtin.
4. Execution's process compiles no file of a bundle.
"""

from __future__ import annotations

import gc
import re
import subprocess
import sys
import textwrap
from dataclasses import replace
from datetime import date, time
from decimal import Decimal, getcontext, localcontext
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

import pytest

from ithildinruntime.alpha import AlphaStage, build_model
from ithildinruntime.core import (
    STRATEGIES,
    ExchangeTime,
    Halt,
    InstrumentId,
    ModelCode,
    StrategyConfig,
    StrategySource,
    TargetPortfolio,
    load_sessions,
    load_strategies,
    read_records,
    to_utc,
    why_refused,
)
from ithildinruntime.execution.orders import order_type, plan_orders
from ithildinruntime.portfolio.sizing import size
from ithildinruntime.risk.model import LimitRisk
from tests.support import trading
from tests.support.bundles import files_of, made, read
from tests.support.gates import book, caps, snapshot, valuation

GLD, USO = InstrumentId("GLD"), InstrumentId("USO")
SESSIONS = load_sessions()
DAY = date(2026, 12, 8)


def source_of(tmp_path: Path, public: str, **files: str) -> StrategySource:
    return StrategySource(read(made(tmp_path / "bundle", public, **files)))


# 1. The image's orders but for the strategy's name


def test_the_replication_s_first_trades_are_the_image_s(
    every_session, tmp_path, monkeypatch
) -> None:
    """Every stage, the gate, the journal and the simulated broker, over the first decisions."""
    decisions = 40
    ours = trading.trade(every_session, tmp_path / "ours", stop=lambda n: n >= decisions)
    settings = trading.free_of_cost(files_of("chan_bollinger")["strategies/s01.toml"].encode())
    source = source_of(tmp_path, "chan_bollinger", **{"strategies/s01.toml": settings.decode()})
    # The harness writes its own stress records and reads outputs by its strategy's name.
    monkeypatch.setattr(trading, "RECORDS", trading.RECORDS.replace(trading.NAME, "s01"))
    monkeypatch.setattr(trading, "NAME", "s01")
    (strategy,) = source.strategies(["s01"])
    theirs = trading.trade(
        every_session,
        tmp_path / "theirs",
        stop=lambda n: n >= decisions,
        table=trading.table_of(strategy),
    )

    def renamed(value: object) -> str:
        # The strategy's hash names its own file, whose name of the model differs.
        return re.sub(r"[0-9a-f]{64}", "HASH", repr(value)).replace("chan_bollinger", "s01")

    assert len(ours.decided) == len(theirs.decided) == decisions
    for one, two in zip(ours.decided, theirs.decided, strict=True):
        assert renamed(one) == renamed(two)
    assert renamed(ours.books) == renamed(theirs.books)
    # The run traded, so the comparison is of orders and not of nothing.
    assert any(d.outcome.orders for d in theirs.decided)
    assert "s01" in repr(theirs.decided) and "chan_bollinger" not in repr(theirs.decided)


def _orders(strategy: StrategyConfig, records: tuple, at, holds: dict | None) -> list:
    """The orders one decision plans, from the model through the size and the risk limits."""
    name = strategy.name
    (record,) = (r for r in records if r.strategy == name)
    owners = caps(
        stress_vintage=record.vintage, stress_through=record.through, stress_move=record.stress_move
    )
    day = SESSIONS.opened_by(at).day
    marked = snapshot({GLD: 400, USO: 75}, at=at, day=day)
    v = valuation(session=SESSIONS.before(day).day)
    owned = book({name: holds} if holds else None)
    limits = LimitRisk(strategy, records).constraints(owned, marked, owners, v)
    (forecast,) = build_model(strategy).forecast(marked).forecasts
    target, _ = size(strategy, (name,), forecast, marked, owned, limits, owners, v, records)
    shares = {i: Decimal(q) for i, q in target.shares.items()}
    planned = plan_orders(
        [TargetPortfolio(at, name, shares)],
        owned,
        types={name: order_type(strategy, at, SESSIONS)},
        share_step=Decimal(1),
        decision_at=at,
    )
    return list(planned.orders)


def test_the_drill_s_orders_through_a_session_are_the_image_s(tmp_path) -> None:
    source = source_of(tmp_path, "drill_rest")
    (theirs,) = source.strategies(["s00"])
    (ours,) = load_strategies(STRATEGIES, ["drill_rest"])
    records = read_records(source.stress_moves)
    holds, sent = None, 0
    for minutes in range(18):
        at = to_utc(DAY, ExchangeTime(time(10 + minutes // 3, 20 * (minutes % 3))), SESSIONS)
        one = _orders(ours, records, at, holds)
        two = _orders(theirs, records, at, holds)
        assert repr(one).replace("drill_rest", "s00") == repr(two)
        sent += len(two)
        holds = None if holds else {GLD: 1}
    assert sent == 18


# 2. A fault in loading a model

PLAIN = """
from ithildinruntime.core import Halt
from .beside import NAME
class Made:
    def __init__(self, strategy) -> None:
        self.name = NAME
    def forecast(self, snapshot):
        return self.name
"""


def strategy_with(made_by: str = "Made", **files: str) -> StrategyConfig:
    """A strategy whose model's code no reader judged, so the loader's own checks run."""
    held = {"models/a.py": PLAIN, "models/beside.py": "NAME = 'zebra'\n"} | {
        f"models/{name}.py": text for name, text in files.items()
    }
    code = ModelCode("models/a.py", made_by, MappingProxyType(held))
    return replace(load_strategies(STRATEGIES, ["drill_rest"])[0], name="s00", code=code)


def test_a_model_loads_with_the_file_beside_it() -> None:
    assert build_model(strategy_with()).forecast(None) == "zebra"


def test_a_model_may_write_and_read_a_date_by_a_pattern() -> None:
    """`datetime` imports `time` and `_strptime` for itself, under the model's own builtins."""
    text = (
        "from datetime import date, datetime\n"
        "class Made:\n    def __init__(self, s) -> None: pass\n"
        "    def forecast(self, snapshot):\n"
        "        read = datetime.strptime('2026-12-29', '%Y-%m-%d')\n"
        "        return date(2026, 12, 29).strftime('%Y%m%d'), f'{read:%d}'\n"
    )
    assert build_model(strategy_with(a=text)).forecast(None) == ("20261229", "29")


@pytest.mark.parametrize(
    ("files", "said"),
    [
        ({"a": "def"}, "did not load: SyntaxError"),
        ({"a": "raise ValueError('zebra')"}, "did not load: ValueError"),
        ({"a": "raise SystemExit"}, "did not load: SystemExit"),
        ({"a": "zebra"}, "did not load: NameError"),
        ({"a": "from .lost import x"}, "did not load: KeyError"),
        ({"a": "x = 1"}, "did not load: KeyError"),
        ({"beside": "raise KeyError('zebra')"}, "did not load: KeyError"),
        # Two files that import each other end in an error rather than a loop.
        ({"beside": "from .a import Made\nNAME = 1"}, "did not load: ImportError"),
        ({"a": "import os"}, "did not load: ImportError"),
        ({"a": "from ithildinruntime.data import load_master"}, "did not load: ImportError"),
        ({"a": "x = open"}, "did not load: NameError"),
        ({"a": "x = eval('1')"}, "did not load: NameError"),
        (
            {"a": "class Made:\n    def __init__(self, s):\n        raise ValueError('zebra')"},
            "did not build: ValueError",
        ),
        (
            {"a": "class Made:\n    def __init__(self, s):\n        raise SystemExit"},
            "did not build: SystemExit",
        ),
        ({"a": "class Made:\n    def __init__(self, s): pass"}, "did not build: TypeError"),
        ({"a": "Made = 3"}, "did not build: TypeError"),
    ],
)
def test_any_error_in_loading_a_model_halts_and_names_its_file(files: dict, said: str) -> None:
    with pytest.raises(Halt) as halted:
        build_model(strategy_with(**files))
    reason = halted.value.reason
    assert reason == f"strategy s00's model in the bundle's models/a.py {said}"


def test_a_model_s_own_halt_on_its_settings_keeps_its_words() -> None:
    text = (
        "from ithildinruntime.core import Halt\n"
        "class Made:\n    def __init__(self, s):\n        raise Halt('no such band')\n"
    )
    with pytest.raises(Halt, match="^no such band$"):
        build_model(strategy_with(a=text))


LEAKS = {
    "as it is built": ("sum(a * b for a, b in zip(some(4, 3), some(4, 5)))", "pass"),
    "as it forecasts": ("pass", "sum(a * b for a, b in zip(some(4, 3), some(4, 5)))"),
    # Closed by the garbage collector, after the decision has ended.
    "after it ends": (
        "self.me, self.a, self.b = self, some(4, 3), some(4, 5); next(self.a); next(self.b)",
        "pass",
    ),
}


@pytest.mark.parametrize(("built", "forecasts"), list(LEAKS.values()), ids=list(LEAKS))
def test_a_model_that_leaves_a_decimal_context_changed_changes_no_later_decision(
    built: str, forecasts: str
) -> None:
    """Two generators that close out of order leave the inner one's precision behind."""
    text = (
        "from decimal import Decimal, localcontext\n"
        "def some(n, digits):\n"
        "    with localcontext() as c:\n"
        "        c.prec = digits\n"
        "        for i in range(n):\n"
        "            yield Decimal(i) / 7\n"
        "class Made:\n"
        "    def __init__(self, s) -> None:\n"
        f"        {built}\n"
        "    def forecast(self, snapshot):\n"
        "        snapshot.seen.append(Decimal(1) / 7)\n"
        f"        {forecasts}\n"
        "        return snapshot\n"
    )
    assert why_refused(text, set()) is None
    stage = AlphaStage.__new__(AlphaStage)
    stage._strategy = strategy_with(a=text)
    leaky = SimpleNamespace(forecasts=(), seen=[])
    with localcontext():
        build_model(stage._strategy).forecast(leaky)
        gc.collect()
        assert getcontext().prec != 28, "the model does leave it changed"
    with localcontext():
        stage._made(leaky)
        gc.collect()
        after = SimpleNamespace(forecasts=(), seen=[])
        stage._strategy = strategy_with(a=text.replace(built, "pass"))
        stage._made(after)
    assert after.seen == [Decimal("0.1428571428571428571428571429")]


# 3. What a load leaves


def test_a_load_leaves_no_module_and_each_load_is_its_own(tmp_path) -> None:
    before = set(sys.modules)
    (strategy,) = source_of(tmp_path, "drill_rest").strategies(["s00"])
    one, two = build_model(strategy), build_model(strategy)
    assert set(sys.modules) == before
    # A model is built at each decision, so nothing one load kept reaches the next.
    assert type(one) is not type(two)
    assert type(one).__module__ == "models.alternate"


# 4. Which process compiles a bundle's code

PROCESS = """
import hashlib, sys
from dataclasses import replace
from pathlib import Path

compiled = []
def hook(event, args):
    if event == "exec":
        compiled.append(args[0].co_filename)
sys.addaudithook(hook)

from ithildinruntime.core import read_records
from ithildinruntime.runtime import entry
from ithildinruntime.runtime.deployment import ENVIRONMENTS, FromBundle, what_runs

data = Path(sys.argv[1]).read_bytes()
place = replace(
    ENVIRONMENTS["shadow"], strategies_from=FromBundle(hashlib.sha256(data).hexdigest(), data)
)
runs = what_runs(place)
table = runs.table()
assert [s.name for s in table.strategies] == ["s00"]
read_records(runs.source.stress_moves)
if sys.argv[2] == "alpha":
    from ithildinruntime.alpha import AlphaStage, build_model
    build_model(table.strategies[0])
print(sorted({name for name in compiled if "models/" in name}))
print(sorted(m for m in sys.modules if "every_other" in m or m.startswith("models")))
"""


@pytest.mark.parametrize(
    ("component", "ran"),
    [
        ("execution", []),
        # The control: the same process that builds the model does compile both files.
        ("alpha", ["<bundle models/alternate.py>", "<bundle models/bollinger.py>"]),
    ],
)
def test_only_the_process_that_builds_a_model_compiles_a_bundle_s_file(
    tmp_path, component: str, ran: list
) -> None:
    bundle = tmp_path / "bundle.json"
    bundle.write_bytes(made(tmp_path / "folder"))
    found = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(PROCESS), str(bundle), component],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert found.stdout.splitlines() == [repr(ran), "[]"]
