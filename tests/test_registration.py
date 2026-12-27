"""A registered sample's file, its end file and its decision path's version, for #910.

Tests 1 and 2 of the issue are named so below. `COMPLETE` is a registration of no real
sample, with every required key given, and each case changes it by one key.
"""

from __future__ import annotations

import copy
import os
import shutil
import subprocess
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.alpha.models import MODELS
from ithildinruntime.core import (
    NEVER_OPENED,
    REGISTRATIONS,
    STRATEGIES,
    Halt,
    decision_path,
    decision_path_files,
    decision_path_version,
    drifted,
    load_end,
    load_registration,
    load_strategies,
    parse_end,
    parse_registration,
    registration_names,
)

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "ithildinruntime"
NAME = "example-1"
COMMENT = "https://github.com/l3a0/ithildin-runtime/issues/910#issuecomment-1"

COMPLETE: dict = {
    "format": 1,
    "strategy": "chan_bollinger",
    "opens_on": date(2026, 12, 7),
    "decision_path": "a" * 64,
    "size": {
        "counted_in": "trades", "registered": 40, "least_trades": 30, "most_trades": 60,
        "least_sessions": 60, "longest_sessions": 250,
    },
    "measures": [{"name": "net dollars", "definition": "what every trade made, after costs"}],
    "holding_terms": {
        "counted": [{"term": "short borrow", "source": COMMENT}],
        "left_out": [{"term": "cash interest", "why": "the strategy holds little cash"}],
    },
    "passing": {
        "measure": "net dollars", "at_least": Decimal("0"), "smallest_effect": Decimal("12.5"),
        "level": Decimal("0.05"), "power": Decimal("0.8"),
        "independent_results": "one trade a result, since no two overlap",
    },
    "batch": {"control": "LORD++", "rate": Decimal("0.05")},
    "expected_losses": {
        "drawdown": Decimal("300"), "losing_streak": 5,
        "drawn_from": "the backtest's largest", "widened_by": "half again",
    },
    "retiring": {
        "fall": Decimal("450"), "checked": "after each session's close",
        "false_rate": Decimal("0.05"),
    },
    "stops": {"most_overrides": 2, "longest_pause_sessions": 10},
    "replay": {"largest_share": Decimal("0.1")},
    "specification": {
        "bets_on": "the spread returns to its mean", "why_it_holds": "one driver moves both",
        "loses_when": "the spread trends", "sign_then": "negative",
        "exits": "the spread crosses its mean", "trades_against": "hedgers",
        "break_reading": {
            "name": "half-life in sessions", "low": 2, "high": 30, "readings_tried": 3,
        },
        "longest_hold_sessions": 60,
    },
    "refused_decisions": {"counted_as": "a decision with no trade", "most": 5},
    "prices": {"on_change": "the sample ends", "frozen_quote": "the same quote twice"},
    "gaps_to_close": {
        "fill": {"level": Decimal("0.05"), "power": Decimal("0.8")},
        "midpoint": {"level": Decimal("0.05"), "power": Decimal("0.8")},
    },
    "accepted_gaps": [{"gap": "paper pays no borrow fee", "accepted": COMMENT}],
}  # fmt: skip


def _written(value: object) -> str:
    if isinstance(value, str):
        return f'"{value}"'
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k} = {_written(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(_written(v) for v in value) + "]"
    if isinstance(value, bool):
        return str(value).lower()
    return value.isoformat() if isinstance(value, date) else str(value)


def toml(document: dict) -> bytes:
    return "".join(f"{k} = {_written(v)}\n" for k, v in document.items()).encode()


def _at(document: dict, path: tuple) -> tuple:
    held: object = document
    for step in path[:-1]:
        held = held[step]  # type: ignore[index]
    return held, path[-1]


def changed(path: tuple, value: object) -> bytes:
    document = copy.deepcopy(COMPLETE)
    held, last = _at(document, path)
    held[last] = value
    return toml(document)


def without(path: tuple) -> bytes:
    document = copy.deepcopy(COMPLETE)
    held, last = _at(document, path)
    del held[last]
    return toml(document)


def _keys(value: object, at: tuple = ()) -> list[tuple]:
    if isinstance(value, dict):
        below = [key for k, v in value.items() for key in _keys(v, (*at, k))]
        return [*([at] if at else []), *below]
    if isinstance(value, list):
        return [at, *(key for n, v in enumerate(value) for key in _keys(v, (*at, n))[1:])]
    return [at]


def _said(path: tuple) -> str:
    """A key as a refusal names it, with a list's tables counted from 1."""
    words = ""
    for step in path:
        words += f"[{step + 1}]" if isinstance(step, int) else f".{step}"
    return words.removeprefix(".")


OPTIONAL = {("holding_terms", "counted", 0, "source"), ("specification", "longest_hold_sessions")}
REQUIRED = [path for path in _keys(COMPLETE) if path not in OPTIONAL]


def test_a_complete_registration_is_read_whole() -> None:
    data = toml(COMPLETE)
    read = parse_registration(NAME, data)
    assert (read.name, read.strategy, read.opens_on) == (NAME, "chan_bollinger", date(2026, 12, 7))
    assert read.passing.smallest_effect == Decimal("12.5")
    assert read.holding_terms.left_out[0].why == "the strategy holds little cash"
    assert read.holding_terms.left_out[0].source is None
    assert len(REQUIRED) == 72


@pytest.mark.parametrize("path", REQUIRED, ids=_said)
def test_1_a_registration_missing_any_one_required_item_is_refused_by_name(path: tuple) -> None:
    with pytest.raises(Halt) as halted:
        parse_registration(NAME, without(path))
    assert str(halted.value) == f"registration {NAME} holds no {_said(path)}"


@pytest.mark.parametrize("path", [p for p in REQUIRED if p != ("format",)], ids=_said)
def test_a_value_of_the_wrong_kind_is_refused_by_name(path: tuple) -> None:
    # Every key of the form refuses true, which is an integer to Python.
    with pytest.raises(Halt) as halted:
        parse_registration(NAME, changed(path, True))
    assert f"registration {NAME}'s {_said(path)} is True, not " in str(halted.value)


@pytest.mark.parametrize(
    ("path", "value", "said"),
    [
        (("size", "extra"), 1, "holds size.'extra'"),
        (("extra",), 1, "holds 'extra'"),
        (("format",), 2, "has format 2, and this release reads 1"),
        (("opens_on",), date(2026, 12, 6), "opens_on is"),
        (("size", "registered"), 0, "size.registered is 0"),
        (("passing", "level"), 1, "passing.level is 1"),
        (("replay", "largest_share"), 2, "replay.largest_share is 2"),
        (("size", "counted_in"), "days", "size.counted_in is 'days'"),
        (("accepted_gaps", 0, "accepted"), "said in chat", "accepted_gaps[1].accepted is"),
        (("size", "least_trades"), 61, "a size.least_trades above its size.most_trades"),
        (("size", "least_sessions"), 251, "a size.least_sessions above its size.longest"),
        (("size", "registered"), 61, "a size.registered outside its own bounds in trades"),
        (("size", "counted_in"), "sessions", "outside its own bounds in sessions"),
        (("measures",), [], "holds no measures"),
        (("measures",), COMPLETE["measures"] * 2, "names one of its measures twice"),
        (("passing", "measure"), "Sharpe ratio", "a passing.measure that is none of its measures"),
        (("holding_terms",), {"counted": [], "left_out": []}, "holds no holding_terms"),
        (("holding_terms", "left_out", 0, "term"), "short borrow", "holding_terms twice"),
        (("specification", "no_longest_hold"), "it sets none", "holds both specification.longest"),
        (("specification", "break_reading", "low"), 30, "low that is not below its high"),
    ],
)  # fmt: skip
def test_a_registration_that_says_too_much_or_contradicts_itself_is_refused(
    path: tuple, value: object, said: str
) -> None:
    with pytest.raises(Halt) as halted:
        parse_registration(NAME, changed(path, value))
    assert said in str(halted.value)


def test_a_registration_with_no_bound_on_a_hold_says_why() -> None:
    document = copy.deepcopy(COMPLETE)
    del document["specification"]["longest_hold_sessions"]
    with pytest.raises(Halt, match="and no specification.no_longest_hold that says why"):
        parse_registration(NAME, toml(document))
    document["specification"]["no_longest_hold"] = "the exit rule closes every position"
    assert parse_registration(NAME, toml(document)).specification.longest_hold_sessions is None


@pytest.mark.parametrize("data", [b"", b"format = ", b"\xff", b"x = " + b"[" * 5_000])
def test_a_file_that_is_no_registration_halts(data: bytes) -> None:
    with pytest.raises(Halt):
        parse_registration(NAME, data)


# The end file and the folder


def _end(read, **changes: object) -> bytes:
    end = {
        "format": 1, "registration": read.sha256, "cause": NEVER_OPENED,
        "reason": "the opening date passed", "declared_on": date(2026, 12, 8),
    }  # fmt: skip
    return toml({**end, **changes})


def _folder(tmp_path: Path, **changes: object) -> Path:
    folder = tmp_path / "registrations"
    folder.mkdir(exist_ok=True)
    (folder / f"{NAME}.toml").write_bytes(toml({**COMPLETE, **changes}))
    return folder


def test_an_end_closes_only_the_registration_whose_bytes_it_names(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    read = load_registration(folder, NAME)
    assert load_end(folder, read) is None
    (folder / f"{NAME}.end.toml").write_bytes(_end(read))
    assert load_end(folder, read).cause == NEVER_OPENED
    with pytest.raises(Halt, match="names the registration b{64}, and the file beside it is"):
        parse_end(read, _end(read, registration="b" * 64))


@pytest.mark.parametrize("key", ["format", "registration", "cause", "reason", "declared_on"])
def test_an_end_missing_any_one_key_is_refused_by_name(tmp_path: Path, key: str) -> None:
    read = load_registration(_folder(tmp_path), NAME)
    lines = _end(read).decode().splitlines(keepends=True)
    kept = "".join(line for line in lines if not line.startswith(f"{key} = "))
    with pytest.raises(Halt, match=f"the end of registration {NAME} holds no {key}"):
        parse_end(read, kept.encode())


def test_the_folder_holds_registrations_and_their_ends_alone(tmp_path: Path) -> None:
    assert registration_names(tmp_path / "absent") == ()
    folder = _folder(tmp_path)
    assert registration_names(folder) == (NAME,)
    for name in ("Example.toml", "notes.md", "example-2.end.toml"):
        (folder / name).write_bytes(b"")
        with pytest.raises(Halt):
            registration_names(folder)
        (folder / name).unlink()
    with pytest.raises(Halt, match="has no file registrations/example-3.toml"):
        load_registration(folder, "example-3")
    with pytest.raises(Halt, match="is no registration's name"):
        load_registration(folder, "../strategies/chan_bollinger")


# The tracked files


def test_every_tracked_registration_reads_and_names_its_strategy_s_decision_path() -> None:
    # A pull request that changes the path declares the sample's end or fails here.
    assert drifted() == []


def _git(*args: str) -> str:
    done = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def changed_after_merge(listed: str) -> list[str]:
    """The files `git diff --name-status` lists as anything but added."""
    return [line for line in listed.splitlines() if not line.startswith("A\t")]


def test_a_merged_registration_and_its_end_never_change() -> None:
    # CI builds a merge of the branch into main, whose first parent is main, and a push to
    # main has the commit before it there. ci.yml fetches that one parent for this.
    in_ci = os.environ.get("GITHUB_ACTIONS")
    base = "HEAD^1" if in_ci else _git("merge-base", "HEAD", "origin/main")
    folder = str(REGISTRATIONS.relative_to(ROOT))
    listed = _git("diff", "--name-status", "--no-renames", base, "--", folder)
    assert changed_after_merge(listed) == []


def test_a_changed_removed_or_renamed_registration_reads_as_changed(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        named = ("user.name=t", "user.email=t@example.com", "commit.gpgsign=false")
        given = [word for one in named for word in ("-c", one)]
        return subprocess.run(
            ["git", *given, *args], cwd=tmp_path, capture_output=True, text=True, check=True
        ).stdout

    git("init", "-q")
    for name in ("one", "two", "three"):
        (tmp_path / f"{name}.toml").write_text(f"{name}\n" * 9)
    git("add", ".")
    git("commit", "-qm", "merged")
    (tmp_path / "one.toml").write_text("changed\n")
    (tmp_path / "two.toml").unlink()
    (tmp_path / "three.toml").rename(tmp_path / "four.toml")
    (tmp_path / "one.end.toml").write_text("an end\n")
    git("add", "-A")
    listed = git("diff", "--name-status", "--no-renames", "HEAD")
    assert changed_after_merge(listed) == ["M\tone.toml", "D\tthree.toml", "D\ttwo.toml"]


# The decision path's version


@pytest.fixture
def package(tmp_path: Path) -> Path:
    """A copy of the package's Python and strategies, for a case to change."""
    copied = tmp_path / "ithildinruntime"
    shutil.copytree(PACKAGE, copied, ignore=shutil.ignore_patterns("__pycache__", "*.csv"))
    return copied


def version(package: Path) -> str:
    (strategy,) = load_strategies(package / "strategies", ["chan_bollinger"])
    return decision_path_version(strategy, package)


def _edit(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert old in text, (path, old)
    path.write_text(text.replace(old, new, 1))


def _leaves(value: object, at: tuple = ()) -> list[tuple]:
    if hasattr(value, "items"):
        return [leaf for k, v in value.items() for leaf in _leaves(v, (*at, k))]
    if isinstance(value, tuple):
        return [leaf for n, v in enumerate(value) for leaf in _leaves(v, (*at, n))]
    return [at]


def _set(value: object, at: tuple, new: object) -> object:
    """`value` with the setting at `at` read as `new`."""
    if not at:
        return new
    if isinstance(value, tuple):
        return tuple(_set(v, at[1:], new) if n == at[0] else v for n, v in enumerate(value))
    return {k: _set(v, at[1:], new) if k == at[0] else v for k, v in value.items()}


TRADED = load_strategies(STRATEGIES, ["chan_bollinger"])[0]
OTHER_MODEL = next(n for n in MODELS if n != TRADED.section("alpha")["model"])


def test_the_version_reads_the_model_the_cost_model_and_what_they_import() -> None:
    (strategy,) = load_strategies(STRATEGIES, ["chan_bollinger"])
    name, files = decision_path_files(strategy)
    assert name == MODELS[strategy.section("alpha")["model"]].__name__
    assert "cost/model.py" in files and any(f.startswith("alpha/") for f in files)
    assert not any(f.startswith("core/") for f in files)
    assert decision_path_version(strategy) == decision_path_version(strategy, PACKAGE)


def test_the_table_read_from_the_source_is_the_one_the_worker_runs() -> None:
    classes, imported = decision_path._models(PACKAGE)
    assert classes == {name: model.__name__ for name, model in MODELS.items()}
    for name, model in MODELS.items():
        module = model.__module__.removeprefix("ithildinruntime.").replace(".", "/")
        assert imported[classes[name]] == f"{module}.py"


@pytest.mark.parametrize("at", _leaves(TRADED.sections), ids=_said)
def test_2_each_setting_of_the_strategy_changed_alone_changes_the_version(at: tuple) -> None:
    new = OTHER_MODEL if at == ("alpha", "model") else "changed"
    moved = replace(TRADED, sections=_set(TRADED.sections, at, new))
    assert decision_path_version(moved) != decision_path_version(TRADED)


def test_2_the_instruments_and_a_setting_s_type_are_part_of_the_version() -> None:
    before = decision_path_version(TRADED)
    turned = replace(TRADED, instruments=TRADED.instruments[::-1])
    assert decision_path_version(turned) != before
    entry = TRADED.section("alpha")["entry"]
    as_text = replace(TRADED, sections=_set(TRADED.sections, ("alpha", "entry"), str(entry)))
    assert decision_path_version(as_text) != before


@pytest.mark.parametrize("part", decision_path_files(TRADED)[1])
def test_2_each_file_of_the_path_changed_alone_changes_the_version(
    package: Path, part: str
) -> None:
    before = version(package)
    with (package / part).open("a") as file:
        file.write("\nADDED = 1\n")
    assert version(package) != before


def test_2_a_change_outside_the_path_changes_nothing(package: Path) -> None:
    before = version(package)
    (strategy,) = load_strategies(package / "strategies", ["chan_bollinger"])
    _, files = decision_path_files(strategy, package)
    outside = [p for p in package.rglob("*.py") if str(p.relative_to(package)) not in files]
    assert len(outside) > 50
    for path in outside:
        if path != package / "alpha" / "models.py":
            path.write_text(path.read_text() + "\nADDED = 1\n")
    other = package / "strategies" / "drill_rest.toml"
    other.write_text(other.read_text() + "\n# a comment\n")
    assert version(package) == before


def test_2_a_comment_a_docstring_and_layout_change_nothing(package: Path) -> None:
    before = version(package)
    (strategy,) = load_strategies(package / "strategies", ["chan_bollinger"])
    for name in decision_path_files(strategy, package)[1]:
        path = package / name
        path.write_text("# a comment\n\n\n" + path.read_text() + '\n"""A note."""\n')
    file = package / "strategies" / "chan_bollinger.toml"
    file.write_text("# a comment\n\n" + file.read_text())
    assert version(package) == before


def test_a_registration_whose_path_moved_is_found_until_its_end_is_declared(
    package: Path, tmp_path: Path
) -> None:
    folder = _folder(tmp_path, decision_path=version(package))
    places = (folder, package / "strategies", package)
    assert drifted(*places) == []
    with (package / "cost" / "model.py").open("a") as file:
        file.write("\nADDED = 1\n")
    (found,) = drifted(*places)
    assert f"registration {NAME} names the decision path" in found
    assert f"registrations/{NAME}.end.toml" in found
    (folder / f"{NAME}.end.toml").write_bytes(_end(load_registration(folder, NAME)))
    assert drifted(*places) == []


def test_a_path_no_one_can_follow_halts(package: Path) -> None:
    cost = package / "cost" / "model.py"
    kept = cost.read_text()
    for line in ("import ithildinruntime.alpha", "from .nothing import x", "from .. import alpha"):
        cost.write_text(f"{kept}\n{line}\n")
        with pytest.raises(Halt):
            version(package)
    cost.write_text(kept)
    _edit(package / "alpha" / "models.py", "MODELS:", "TABLE:")
    with pytest.raises(Halt, match="holds no table of models"):
        version(package)
