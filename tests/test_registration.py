"""A registered sample's file, its end file and its decision path's version, for #910.

Tests 1 and 2 of the issue are named so below. `COMPLETE` is a registration of no real
sample, with every required key given, and each case changes it by one key.
"""

from __future__ import annotations

import ast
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
    LIVE_GAPS,
    NEVER_OPENED,
    PAPER_GAPS,
    REGISTRATIONS,
    REPOSITORY,
    STRATEGIES,
    Halt,
    RegistrationFiles,
    SessionTable,
    comment_repository,
    decision_path,
    decision_path_files,
    decision_path_version,
    drifted,
    load_end,
    load_registration,
    load_registrations,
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
        "counted": [
            {"term": "borrow fee", "source": COMMENT},
            {"term": "borrow availability", "source": COMMENT},
            {"term": "distributions", "source": COMMENT},
        ],
        "left_out": [
            {"term": "debit balance", "why": "the strategy holds little cash",
             "no_source": "the broker publishes no rate"},
            {"term": "short proceeds", "why": "the broker pays none", "source": COMMENT},
        ],
    },
    "passing": {
        "measure": "net dollars", "at_least": Decimal("20"), "smallest_effect": Decimal("12.5"),
        "null": "the same positions on scrambled prices", "test": "one side, 1000 runs, seed 7",
        "level": Decimal("0.05"), "level_from": "the first sample gets half the rate",
        "power": Decimal("0.8"),
        "independent_results": "one trade a result, since no two overlap",
    },
    "batch": {"control": "LORD++, first wealth 0.05", "rate": Decimal("0.1")},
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
        "exits": "the spread crosses its mean",
        "trades_against": "hedgers, who pay to shed risk", "skips": "none",
        "break_reading": {
            "name": "half-life in sessions", "definition": "a fit over 250 sessions",
            "range_from": "2006 to 2012, without the fall of 2008",
            "low": 2, "high": 30, "readings_tried": 3,
        },
        "longest_hold_sessions": 60, "variants_tried": 12,
        "reversion": {
            "null": "the spread wanders", "vintage": "the committed closes",
            "written_first": COMMENT, "tests_run": 2,
            "test": "augmented Dickey-Fuller", "library": "statsmodels 0.14", "settings": "one lag",
            "level": Decimal("0.05"), "window": "2006 to 2012", "result": "it did not reject",
            "half_life_sessions": Decimal("7.8"), "half_life_window": "2006 to 2012",
        },
    },
    "refused_decisions": {"counted_as": "a decision with no trade", "most": 5},
    "prices": {
        "read": [{
            "price": "the decision's quote", "used_for": "decides on", "kind": "a midpoint",
            "coverage": "every exchange", "delay": "none",
        }],
        "mix": "it was fitted on closes and decides on midpoints",
        "on_change": "the sample ends", "frozen_quote": "the same quote twice",
    },
    "gaps_to_close": {
        "fill": {
            "null": "no gap", "test": "two sides, by t", "level": Decimal("0.05"),
            "power": Decimal("0.8"),
        },
        "midpoint": {
            "null": "no gap", "test": "two sides, by t", "level": Decimal("0.05"),
            "power": Decimal("0.8"),
        },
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


# Each is one of two keys of which the file gives exactly one.
OPTIONAL = {
    ("holding_terms", "left_out", 0, "no_source"), ("holding_terms", "left_out", 1, "source"),
    ("specification", "longest_hold_sessions"), ("specification", "reversion"),
    ("specification", "variants_tried"), ("specification", "reversion", "half_life_sessions"),
    ("specification", "reversion", "tests_run"),
}  # fmt: skip
REQUIRED = [path for path in _keys(COMPLETE) if path not in OPTIONAL]


def test_a_complete_registration_is_read_whole() -> None:
    data = toml(COMPLETE)
    read = parse_registration(NAME, data)
    assert (read.name, read.strategy, read.opens_on) == (NAME, "chan_bollinger", date(2026, 12, 7))
    assert read.passing.smallest_effect == Decimal("12.5")
    assert read.holding_terms.left_out[0].why == "the strategy holds little cash"
    assert read.holding_terms.left_out[0].source is None
    assert len(REQUIRED) == 106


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
        (("stops", "most_overrides"), -1, "stops.most_overrides is -1"),
        (("passing", "level"), 1, "passing.level is 1"),
        (("passing", "level"), 0, "passing.level is 0"),
        (("passing", "level"), Decimal("0.11"), "a passing.level above its batch.rate"),
        (("passing", "null"), "  ", "passing.null is '  '"),
        (("replay", "largest_share"), 1, "replay.largest_share is 1"),
        (("replay", "largest_share"), Decimal("-0.1"), "replay.largest_share is"),
        (("stops", "longest_pause_sessions"), 250, "a stops.longest_pause_sessions that is not"),
        (("prices", "read"), [], "holds no prices.read"),
        (("size", "counted_in"), "days", "size.counted_in is 'days'"),
        (("accepted_gaps", 0, "accepted"), "said in chat", "accepted_gaps[1].accepted is"),
        (
            ("accepted_gaps", 0, "accepted"), COMMENT.replace("github.com", "example.com"),
            "accepted_gaps[1].accepted is",
        ),
        (("size", "least_trades"), 61, "a size.least_trades above its size.most_trades"),
        (("size", "least_sessions"), 251, "a size.least_sessions above its size.longest"),
        (("size", "registered"), 61, "a size.registered outside its own bounds in trades"),
        (("size", "registered"), 29, "a size.registered outside its own bounds in trades"),
        (("size", "counted_in"), "sessions", "outside its own bounds in sessions"),
        (("measures",), [], "holds no measures"),
        (("measures",), COMPLETE["measures"] * 2, "names one of its measures twice"),
        (("passing", "measure"), "Sharpe ratio", "a passing.measure that is none of its measures"),
        (("holding_terms",), {"counted": [], "left_out": []}, "holds no holding_terms"),
        (("holding_terms", "left_out", 0, "term"), "borrow fee", "holding_terms twice"),
        (("specification", "reversion", "level"), 0, "specification.reversion.level is 0"),
        (("specification", "reversion", "level"), 1, "specification.reversion.level is 1"),
        (("specification", "reversion", "half_life_sessions"), 0, "half_life_sessions is 0"),
        (("specification", "reversion", "tests_run"), 0, "reversion.tests_run is 0"),
        (("specification", "no_count"), "nobody kept one", "both specification.variants_tried"),
        (
            ("specification", "reversion", "no_half_life"), "it drifts",
            "holds both specification.reversion.half_life_sessions",
        ),
        (("specification", "no_longest_hold"), "it sets none", "holds both specification.longest"),
        (("specification", "no_spread"), "it bets on one", "holds both specification.reversion"),
        (
            ("holding_terms", "left_out", 1, "no_source"), "none",
            "holds both the holding term 'short proceeds''s source",
        ),
        (("specification", "break_reading", "low"), 30, "low that is not below its high"),
    ],
)  # fmt: skip
def test_a_registration_that_says_too_much_or_contradicts_itself_is_refused(
    path: tuple, value: object, said: str
) -> None:
    with pytest.raises(Halt) as halted:
        parse_registration(NAME, changed(path, value))
    assert said in str(halted.value)


@pytest.mark.parametrize(
    "term",
    ["borrow availability", "borrow fee", "short proceeds", "debit balance", "distributions"],
)
def test_a_registration_that_names_no_word_of_a_holding_cost_is_refused(term: str) -> None:
    document = copy.deepcopy(COMPLETE)
    for listed in document["holding_terms"].values():
        for one in listed:
            if one["term"] == term:
                one["term"] = "another cost"
    with pytest.raises(Halt, match=f"names no holding term '{term}', counted or left out"):
        parse_registration(NAME, toml(document))


@pytest.mark.parametrize(
    ("given", "instead"),
    [
        (("specification", "longest_hold_sessions"), "no_longest_hold"),
        (("specification", "reversion"), "no_spread"),
        (("specification", "reversion", "tests_run"), "no_tests_count"),
        (("holding_terms", "left_out", 1, "source"), "no_source"),
        (("specification", "variants_tried"), "no_count"),
        (("specification", "reversion", "half_life_sessions"), "no_half_life"),
    ],
    ids=["hold", "spread", "tests-count", "left-out-source", "count", "half-life"],
)
def test_a_registration_that_leaves_out_a_term_it_may_says_why(given: tuple, instead: str) -> None:
    document = copy.deepcopy(COMPLETE)
    held, last = _at(document, given)
    del held[last]
    with pytest.raises(Halt, match=f"{last}, and no {instead} that says why"):
        parse_registration(NAME, toml(document))
    held[instead] = "a reason"
    assert parse_registration(NAME, toml(document)).name == NAME


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("size", "registered"), 30),
        (("size", "registered"), 60),
        (("size", "least_trades"), 40),
        (("passing", "level"), Decimal("0.1")),
        (("replay", "largest_share"), 0),
        (("stops", "most_overrides"), 0),
        (("stops", "longest_pause_sessions"), 249),
    ],
)
def test_a_figure_at_its_bound_is_read(path: tuple, value: object) -> None:
    held, last = _at(COMPLETE, path)
    assert parse_registration(NAME, changed(path, value)) != parse_registration(
        NAME, toml(COMPLETE)
    )
    assert held[last] != value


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


def test_every_sample_is_judged_under_the_batch_the_first_declared(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    assert load_registrations(tmp_path / "absent") == ()
    looser = {"control": COMPLETE["batch"]["control"], "rate": Decimal("0.5")}
    (folder / "example-2.toml").write_bytes(toml({**COMPLETE, "opens_on": date(2026, 12, 8)}))
    assert [one.name for one in load_registrations(folder)] == [NAME, "example-2"]
    (folder / "example-2.toml").write_bytes(toml({**COMPLETE, "batch": looser}))
    with pytest.raises(Halt, match=f"{NAME} and example-2 declare different batches"):
        load_registrations(folder)
    # An end alone leaves the sample in the batch. One that never opened joined none.
    read = load_registration(folder, NAME)
    (folder / f"{NAME}.end.toml").write_bytes(_end(read, cause="declared"))
    with pytest.raises(Halt, match="declare different batches"):
        drifted(folder)
    (folder / f"{NAME}.end.toml").write_bytes(_end(read))
    assert [one.name for one in load_registrations(folder)] == [NAME, "example-2"]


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
    # main has the commit before it there. ci.yml fetches that one parent for this. A run
    # dispatched on a branch compares its last commit alone.
    in_ci = os.environ.get("GITHUB_ACTIONS")
    base = "HEAD^1" if in_ci else _git("merge-base", "HEAD", "origin/main")
    # Written out, so a folder that moves cannot leave this comparing one that never existed.
    folder = "src/ithildinruntime/registrations"
    assert ROOT / folder == REGISTRATIONS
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


def version(package: Path, named: str = "chan_bollinger") -> str:
    (strategy,) = load_strategies(package / "strategies", [named])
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


def test_the_version_reads_the_model_the_cost_model_and_how_a_result_is_worked_out() -> None:
    (strategy,) = load_strategies(STRATEGIES, ["chan_bollinger"])
    name, files = decision_path_files(strategy)
    assert name == MODELS[strategy.section("alpha")["model"]].__name__
    assert "cost/model.py" in files and any(f.startswith("alpha/") for f in files)
    # Of `core`, how a daily result is worked out is the one file read whole.
    assert [f for f in files if f.startswith("core/")] == ["core/results.py"]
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


@pytest.mark.parametrize(
    ("file", "old", "new"),
    [
        ("alpha/bollinger.py", 'leg("dependent"), leg(', 'leg("independent"), leg('),
        ("alpha/bollinger.py", 'count("hedge_sessions", 3)', 'count("hedge_sessions", 4)'),
        ("alpha/bollinger.py", "< self._exit < self._entry", "< self._exit <= self._entry"),
        ("alpha/bollinger.py", "(spreads - 1) * bottom", "(spreads + 1) * bottom"),
        ("cost/model.py", "t.side == CostSide.BOTH", "t.side != CostSide.BOTH"),
        ("cost/model.py", "start=1", "start=2"),
        ("core/records.py", 'CHARGE = "charge"', 'CHARGE = "fee"'),
        ("core/records.py", 'SELL = "sell"', 'SELL = "sold"'),
        (
            "core/records.py",
            "    per_dollar: Rate\n    source: str",
            "    per_dollar: Money\n    source: str",
        ),
        ("core/records.py", "side == CostSide.BOTH or qty < 0", "side == CostSide.BOTH or qty > 0"),
        ("core/results.py", "SESSIONS_A_YEAR = 252", "SESSIONS_A_YEAR = 365"),
        ("core/results.py", "FillBasis.QUOTE: CostKind.CHARGE", "FillBasis.QUOTE: None"),
        ("core/exact.py", "context.add(result", "context.subtract(result"),
    ],
)
def test_2_a_constant_or_an_operator_changed_alone_changes_the_version(
    package: Path, file: str, old: str, new: str
) -> None:
    before = version(package)
    _edit(package / file, old, new)
    assert version(package) != before


def test_2_the_files_of_each_tracked_strategy_s_path() -> None:
    # Written out, so a file the version stops reading fails here.
    bollinger = "alpha/bollinger.py"
    shared = ["core/results.py", "cost/model.py"]
    assert decision_path_files(TRADED) == ("BollingerSpread", [bollinger, *shared])
    (rest,) = load_strategies(STRATEGIES, ["drill_rest"])
    # Its model's file imports the other's.
    assert decision_path_files(rest)[1] == ["alpha/alternate.py", bollinger, *shared]


def test_the_parts_of_core_a_daily_result_is_worked_out_from() -> None:
    # A new import here has to go in the version, or be named outside it where the module's
    # docstring says what the path leaves out.
    tree = ast.parse((PACKAGE / "core" / "results.py").read_text())
    read = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.level}
    assert read == {"exact", "halt", "records", "sessions"}
    # And what it takes from the two files it works with is in the version by name.
    named = decision_path._NAMED
    taken = {
        n.module: {a.name for a in n.names} for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
    }
    assert taken["exact"] <= set(named["core/exact.py"])
    # The shapes it reads, which do no arithmetic.
    shapes = {"BrokerRecord", "Fill", "FillBasis", "InstrumentId", "RecordKind"}
    assert taken["records"] - set(named["core/records.py"]) == shapes
    assert taken["sessions"] <= set(named["core/sessions.py"])
    used = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    called = {name for name in vars(SessionTable) if not name.startswith("_")} & used
    assert called == {"between", "opened_by"}
    assert {f"SessionTable.{name}" for name in called} < set(named["core/sessions.py"])


@pytest.mark.parametrize(
    ("file", "outside"),
    [
        ("core/exact.py", {"Halt", "MAX_DIGITS"}),
        # The names of the types its fields are written in.
        ("core/records.py", {"Halt", "InstrumentId", "Money", "Rate"}),
        # The calendar's own file, its hash, and two shapes that do no arithmetic.
        ("core/sessions.py", {"Halt", "Session", "SessionTable", "TABLE", "TABLE_SHA256"}),
    ],
)
def test_all_a_covered_function_uses_in_its_file_is_covered_or_named_here(
    file: str, outside: set[str]
) -> None:
    named = decision_path._NAMED[file]
    body = ast.parse((PACKAGE / file).read_text()).body
    top = {n.name: n for n in body if isinstance(n, ast.ClassDef | ast.FunctionDef)}
    top |= {t.id: n for n in body if isinstance(n, ast.Assign) for t in n.targets}
    top |= {n.target.id: n for n in body if isinstance(n, ast.AnnAssign)}
    # What it imports from the package counts as its own.
    top |= {a.name: n for n in body if isinstance(n, ast.ImportFrom) and n.level for a in n.names}
    used, methods = set(), set()
    for name in named:
        of, _, method = name.partition(".")
        node = top[of]
        if method:
            node = next(n for n in node.body if getattr(n, "name", "") == method)
            methods |= {
                n.attr
                for n in ast.walk(node)
                if isinstance(n, ast.Attribute)
                and isinstance(n.value, ast.Name)
                and n.value.id == "self"
                and hasattr(SessionTable, n.attr)
            }
        used |= {n.id for n in ast.walk(node) if isinstance(n, ast.Name)} & set(top)
    assert used - set(named) == outside
    assert {f"SessionTable.{name}" for name in methods} <= set(named)


@pytest.mark.parametrize(
    ("file", "name", "bases"),
    [
        ("sessions.py", "Session", []),
        ("records.py", "Fill", ["_Record"]),
        ("records.py", "BrokerRecord", ["_Record"]),
    ],
)
def test_a_shape_outside_the_version_does_no_arithmetic(
    file: str, name: str, bases: list[str]
) -> None:
    # A method or a base there could change a price or a session with the version unchanged.
    body = ast.parse((PACKAGE / "core" / file).read_text()).body
    (shape,) = [n for n in body if isinstance(n, ast.ClassDef) and n.name == name]
    fields = shape.body[1:] if ast.get_docstring(shape) else shape.body
    assert {type(n) for n in fields} == {ast.AnnAssign}
    assert [ast.unparse(base) for base in shape.bases] == bases


def test_the_calendars_table_is_built_by_no_code_outside_the_version() -> None:
    body = ast.parse((PACKAGE / "core" / "sessions.py").read_text()).body
    (table,) = [n for n in body if isinstance(n, ast.ClassDef) and n.name == "SessionTable"]
    methods = [n.name for n in table.body if isinstance(n, ast.FunctionDef)]
    assert table.bases == []
    assert [name for name in methods if name.startswith("__")] == []


def test_2_an_annotated_constant_can_be_covered_by_name(
    package: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exact = package / "core" / "exact.py"
    exact.write_text(exact.read_text() + "\nSTART: int = 0\n")
    monkeypatch.setattr(decision_path, "_NAMED", {"core/exact.py": ("START",)})
    before = version(package)
    _edit(exact, "START: int = 0", "START: int = 5")
    assert version(package) != before


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("found.open <= at", "found.close <= at"),
        ("if first <= d <= last)", "if first <= d < last)"),
        ("if not self.first <= day <= self.last:", "if not self.first < day <= self.last:"),
        ("open=datetime.combine(day, ", "open=timedelta(minutes=9) + datetime.combine(day, "),
        ("(-?[0-9]+)", "([0-9]+)"),
    ],
)
def test_2_which_session_a_fill_counts_in_is_in_the_version(
    package: Path, old: str, new: str
) -> None:
    before = version(package)
    _edit(package / "core" / "sessions.py", old, new)
    assert version(package) != before


def test_2_rounding_that_only_a_limit_uses_is_outside_the_version(package: Path) -> None:
    before = version(package)
    exact = package / "core" / "exact.py"
    _edit(exact, "return from_received(result)", "return result")
    _edit(exact, "context.divide(dividend, divisor)", "context.divide(divisor, dividend)")
    assert version(package) == before


def test_2_the_rest_of_the_calendar_is_outside_the_version(package: Path) -> None:
    sessions = package / "core" / "sessions.py"
    before = version(package)
    _edit(sessions, "earlier = [d for d in self.sessions if d < day]", "earlier = []")
    _edit(sessions, 'TABLE_SHA256 = "', 'TABLE_SHA256 = "0')
    assert version(package) == before
    _edit(sessions, "def opened_by(", "def opened_at(")
    with pytest.raises(Halt, match="core/sessions.py holds no SessionTable.opened_by"):
        version(package)


def test_2_a_file_a_tracked_model_imports_changes_its_version(package: Path) -> None:
    before = version(package, "drill_rest")
    _edit(
        package / "alpha" / "bollinger.py", 'count("band_sessions", 2)', 'count("band_sessions", 3)'
    )
    assert version(package, "drill_rest") != before


@pytest.mark.parametrize("file", ["first.py", "second.py"])
def test_2_a_file_the_model_reaches_through_another_is_in_the_path(
    package: Path, file: str
) -> None:
    model = next(f for f in decision_path_files(TRADED)[1] if f.startswith("alpha/"))
    (package / "alpha" / "second.py").write_text("LIMIT = 2\n")
    (package / "alpha" / "first.py").write_text("from .second import LIMIT\n")
    with (package / model).open("a") as held:
        held.write("\nfrom .first import LIMIT\n")
    assert {"alpha/first.py", "alpha/second.py"} <= set(decision_path_files(TRADED, package)[1])
    before = version(package)
    _edit(package / "alpha" / file, "LIMIT", "OTHER")
    assert version(package) != before


def test_2_a_default_argument_and_the_model_s_class_are_in_the_version(package: Path) -> None:
    cost = package / "cost" / "model.py"
    cost.write_text(cost.read_text() + "\ndef rounded(places=2):\n    return places\n")
    before = version(package)
    _edit(cost, "places=2", "places=3")
    assert version(package) != before
    # Two classes of one file, so only the name tells which one the strategy runs.
    name, _ = decision_path_files(TRADED)
    models = package / "alpha" / "models.py"
    model = package / next(f for f in decision_path_files(TRADED)[1] if f.startswith("alpha/"))
    model.write_text(model.read_text() + f"\nclass Another({name}):\n    pass\n")
    before = version(package)
    models.write_text(models.read_text().replace(name, "Another"))
    assert version(package) != before


def test_2_how_a_cost_is_worked_out_is_in_the_version(package: Path) -> None:
    records = package / "core" / "records.py"
    before = version(package)
    _edit(records, "t.fixed + t.per_share", "t.fixed / 2 + t.per_share")
    assert version(package) != before
    _edit(records, "class CostSchedule(", "class Costs(")
    with pytest.raises(Halt, match="core/records.py holds no CostSchedule"):
        version(package)


def test_2_a_change_outside_the_path_changes_nothing(package: Path) -> None:
    before = version(package)
    (strategy,) = load_strategies(package / "strategies", ["chan_bollinger"])
    _, files = decision_path_files(strategy, package)
    outside = [p for p in package.rglob("*.py") if str(p.relative_to(package)) not in files]
    assert len(outside) > 50
    for path in outside:
        path.write_text(path.read_text() + "\nADDED = 1\n")
    _edit(package / "strategies" / "drill_rest.toml", "gross = 2000", "gross = 1999")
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


def test_the_gaps_an_opening_reads_are_the_ones_the_design_lists() -> None:
    """Rule 2's one gap for every paper sample, and #46's list for a pass the Live step may cite.

    The rules are of design.md's `### A backtest names what it could not have traded, and each
    model states how it fails`. #46 lists rule 4's three gaps first and rule 6's three after them,
    and its first ruling is on a reading outside its range.
    """
    assert set(PAPER_GAPS) == {"frozen quote"}
    assert set(LIVE_GAPS) == {
        "wrong price sells a held leg",
        "wrong price silences the loss stop",
        "low price buys more",
        "split error reads as a move",
        "false split hides a move",
        "wrong split ratio in history",
        "small reverse split",
        "split in a covered span",
        "reading outside its range",
    }
    assert not set(PAPER_GAPS) & set(LIVE_GAPS)


def test_a_comment_in_another_repository_is_a_bundles_alone_to_link(tmp_path: Path) -> None:
    """The image's files are public, so none may name a repository that may be private."""
    theirs = COMMENT.replace("l3a0/ithildin-runtime", "Someone/Elsewhere.kept")
    assert comment_repository(COMMENT) == REPOSITORY
    assert comment_repository(theirs) == "someone/elsewhere.kept"
    document = copy.deepcopy(COMPLETE)
    document["accepted_gaps"][0]["accepted"] = theirs
    data = toml(document)
    found = load_registration(RegistrationFiles(tmp_path, {f"{NAME}.toml": data}), NAME)
    assert found.accepted_gaps[0].accepted == theirs
    (tmp_path / f"{NAME}.toml").write_bytes(data)
    with pytest.raises(Halt) as halted:
        load_registration(tmp_path, NAME)
    said = halted.value.reason
    assert said == f"registration {NAME} links a comment on another repository's issues"


@pytest.mark.parametrize("address", ["", "https://github.com/a/b/issues/1", COMMENT + "/"])
def test_only_a_comments_address_gives_a_repository(address: str) -> None:
    with pytest.raises(ValueError, match="no comment's address"):
        comment_repository(address)
