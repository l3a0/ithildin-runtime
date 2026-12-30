"""The decision path of one fixed example strategy, pinned so a merge that moves it says so.

A strategy kept outside this repository brings its settings and its model, and shares this
repository's cost model and the arithmetic of a cost and of a daily result. A change to any of
those moves its decision path, which ends its open sample for good, and no test here can name
that sample. This one moves with it. A strategy that reads its own holdings shares the code that
works them out too, so a second pin covers the same example where its file asks for them. Its
settings and model are files of its own under `fixtures/decision_path/`, so an edit to a
strategy of this repository moves nothing here.

It knows nothing of whether a sample is open. `ithildin sample verify` answers that, on the
owner's laptop.
"""

from __future__ import annotations

import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from ithildinruntime.core import ModelCode, StrategyConfig, decision_path_version, parse_strategy

FIXTURES = Path(__file__).parent / "fixtures" / "decision_path"
PACKAGE = Path(__file__).resolve().parents[1] / "src" / "ithildinruntime"
PINNED = "25941a8dfe36de363a7f29554222392e9c898f1f3d2636054b1323f0ed927a57"
# The same strategy where its file asks for its own holdings, whose version covers more code.
ASKS_PINNED = "657834dc26e6eaa711939216e87314349c8a5cd89b448c2edfac578d385c9671"
MOVED = (
    "This change moves the decision path of a strategy that shares this repository's code, so it "
    "ends any open sample of one, for good. Putting new code in a file of its own avoids that, "
    "where the change adds code rather than corrects it. Otherwise set the pin to the version "
    "below, and say in the pull request that the change ends any open sample."
)

ALONE = " Only a strategy that reads its own holdings is moved, since PINNED still holds."


def example() -> StrategyConfig:
    model = "models/held.py"
    text = (FIXTURES / "held.py").read_text(encoding="utf-8")
    found = parse_strategy("example", (FIXTURES / "example.toml").read_bytes())
    return replace(found, code=ModelCode(model, "Held", {model: text}))


def asking() -> StrategyConfig:
    return replace(example(), reads_holdings=True)


def test_no_change_here_moves_the_decision_path_of_a_strategy_kept_elsewhere() -> None:
    found = decision_path_version(example())
    assert found == PINNED, f"{MOVED}\nPINNED = {found}"
    found = decision_path_version(asking())
    # Where this pin moves alone, only the sample of a strategy that reads its holdings ends.
    assert found == ASKS_PINNED, f"{MOVED}{ALONE}\nASKS_PINNED = {found}"


@pytest.mark.parametrize(
    ("file", "moves", "moves_asking"),
    [
        ("cost/model.py", True, True),
        ("core/results.py", True, True),
        ("core/own_holdings.py", False, True),
        ("core/plan.py", False, False),
        ("alpha/bollinger.py", False, False),
        ("alpha/models.py", False, False),
        ("strategies/chan_bollinger.toml", False, False),
    ],
)
def test_the_pin_moves_with_the_shared_code_and_with_no_strategy_of_the_image(
    file: str, moves: bool, moves_asking: bool, tmp_path: Path
) -> None:
    package = tmp_path / "ithildinruntime"
    shutil.copytree(PACKAGE, package, ignore=shutil.ignore_patterns("__pycache__", "data"))
    path = package / file
    path.write_bytes(path.read_bytes() + b"\nMORE = 1\n")
    assert (decision_path_version(example(), package) != PINNED) == moves
    assert (decision_path_version(asking(), package) != ASKS_PINNED) == moves_asking
