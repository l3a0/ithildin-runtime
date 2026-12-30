"""The strategy bundle's form and its reader, `core/bundle.py`, for #953.

Each refusal has its own case, and each case checks that the one line it gives quotes none of
the bundle's text. `tests/support/bundles.py` holds the examples.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from datetime import time
from pathlib import Path

import pytest
import rfc8785

from ithildinruntime.core import (
    BUNDLE_FORMAT,
    BUNDLE_STRATEGIES,
    MOST_BUNDLE_BYTES,
    MOST_FILE_BYTES,
    REFERENCE,
    REGISTRATIONS,
    STRATEGIES,
    STRESS_MOVES,
    BeforeClose,
    ExchangeTime,
    Halt,
    StrategySource,
    build_bundle,
    decision_path_version,
    load_end,
    load_records,
    load_registrations,
    load_strategies,
    read_bundle,
    read_records,
)
from ithildinruntime.core.decision_path import decision_path_files
from tests.support import bundles
from tests.support.bundles import EXAMPLES, changed, files_of, folder_of, made, read
from tests.test_registration import COMPLETE, NEVER_OPENED, _end, toml

# Text no refusal may repeat, which cases put where a loader would quote it.
SECRET = "zebra_7731"


def refused(data: bytes, sha256: str | None = None) -> str:
    with pytest.raises(Halt) as halted:
        read_bundle(data, sha256 or hashlib.sha256(data).hexdigest())
    reason = halted.value.reason
    assert SECRET not in reason and "\n" not in reason
    return reason


# The form


@pytest.mark.parametrize("public", sorted(EXAMPLES))
def test_an_example_reads_whole(tmp_path: Path, public: str) -> None:
    name, model, made_by, times = EXAMPLES[public]
    data = made(tmp_path, public)
    bundle = read(data)
    assert bundle.sha256 == hashlib.sha256(data).hexdigest()
    (strategy,) = bundle.strategies
    (ours,) = load_strategies(STRATEGIES, [public])
    assert strategy.name == name and strategy.instruments == ours.instruments
    assert strategy.section("alpha") == {**ours.section("alpha"), "model": model}
    assert strategy.code is not None and strategy.code.name == made_by
    assert ours.code is None
    assert set(bundle.accounts) == {"shadow1", "paper1", "ci1"}
    assert len(bundle.schedules("shadow1")[name]) == len(times)
    (record,) = bundle.records
    assert record.strategy == name


def test_the_table_s_times_are_the_schedule_s_own(tmp_path: Path) -> None:
    runs = read(made(tmp_path)).schedules("paper1")
    assert dict(runs) == {
        "s00": (ExchangeTime(time(10)), ExchangeTime(time(10, 20)), BeforeClose(20))
    }


def test_an_account_the_table_does_not_list_halts(tmp_path: Path) -> None:
    with pytest.raises(Halt, match="lists nothing for account live1"):
        read(made(tmp_path)).schedules("live1")


def test_one_folder_gives_the_same_bytes_whatever_its_order_and_a_desktops_files(
    tmp_path: Path,
) -> None:
    files = files_of("drill_rest")
    one = folder_of(tmp_path / "one", files)
    two = folder_of(tmp_path / "two", dict(reversed(files.items())))
    (two / ".DS_Store").write_bytes(b"\xff")
    (two / "models" / "__pycache__").mkdir()
    (two / "models" / "__pycache__" / "alternate.pyc").write_bytes(b"\xff")
    assert build_bundle(one) == build_bundle(two)
    held = json.loads(build_bundle(one))
    assert held["format"] == BUNDLE_FORMAT == 1
    assert set(held["files"]) == set(files) - {"table.toml"}


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"table.toml": None}, "holds no table.toml"),
        ({"table.toml": b"["}, "table.toml is not TOML"),
        ({"table.toml": b"x = 2026-12-29"}, "table.toml holds a value no bundle writes"),
        ({"models/bollinger.py": b"\xff"}, "models/bollinger.py cannot be read as UTF-8"),
    ],
    ids=["no-table", "bad-table", "a-date", "not-text"],
)
def test_a_folder_that_makes_no_bundle_is_refused(tmp_path: Path, change: dict, said: str) -> None:
    folder = folder_of(tmp_path, files_of("drill_rest"))
    for path, data in change.items():
        (folder / path).unlink()
        if data is not None:
            (folder / path).write_bytes(data)
    with pytest.raises(Halt, match=said):
        build_bundle(folder)


# The refusals, one case each


def _file(path: str, text: object):
    return lambda held: held["files"].update({path: text})


def _table(**parts: object):
    return lambda held: held["table"].update(parts)


def _runs(times: object, strategy: str = "s00"):
    return _table(accounts={"shadow1": {strategy: times}})


def _model(**parts: object):
    return lambda held: held["table"]["models"].update(
        every_other={"file": "models/alternate.py", "class": "Alternate"} | parts
    )


def _drop(path: str):
    return lambda held: held["files"].pop(path)


SETTINGS = files_of("drill_rest")["strategies/s00.toml"]
STRESS = files_of("drill_rest")["reference/stress_moves.toml"]


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (lambda h: h.update(format=2), "of no format this release reads, which is 1"),
        (lambda h: h.update(format=True), "of no format this release reads"),
        (lambda h: h.update(format=2, held=1), "of no format this release reads"),
        (lambda h: h.pop("format"), "of no format this release reads"),
        (lambda h: h.update({SECRET: 1}), "other keys than format, table and files"),
        (lambda h: h.update(files=[]), "is no JSON object"),
        (lambda h: h.update(table=[]), "is no JSON object"),
        # The paths
        (_file(f"{SECRET}.txt", ""), "a path in none of the places"),
        (_file("strategies/chan_bollinger.toml", ""), "a path in none of the places"),
        (_file("strategies/s99.toml", ""), "a path in none of the places"),
        (_file("models/../strategies/s00.toml", ""), "a path in none of the places"),
        (_file("../models/alternate.py", ""), "a path in none of the places"),
        (_file("/models/alternate.py", ""), "a path in none of the places"),
        (_file("models/deep/alternate.py", ""), "a path in none of the places"),
        (_file("models/alternate.py\n", ""), "a path in none of the places"),
        (_file("registrations/../s00.toml", ""), "a path in none of the places"),
        (_file("reference/quote_kinds.csv", ""), "a path in none of the places"),
        (_file("reference/held_out.toml", ""), "a path in none of the places"),
        # The files
        (_file("models/more.py", 1), "models/more.py holds no text"),
        (_file("models/more.py", "#" * (MOST_FILE_BYTES + 1)), "models/more.py holds more than"),
        # The table
        (_table(more={}), "other keys than accounts and models"),
        (_table(accounts={}), "lists no accounts or no models"),
        (_table(models={}), "lists no accounts or no models"),
        (_table(accounts={f"{SECRET} !": {"s00": ["10:00"]}}), "names account 1 with no name"),
        (
            _table(accounts={"shadow1": {"s00": ["10:00"], "s01": ["10:00"]}}),
            "gives account 1 no one strategy",
        ),
        (_table(accounts={"shadow1": {}}), "gives account 1 no one strategy"),
        (_runs(["10:00"], SECRET), "gives account 1 a strategy no listed id names"),
        (_runs(["10:00"], "drill_rest"), "gives account 1 a strategy no listed id names"),
        (_runs(["10:00"], "s01"), "runs s01, and it holds no settings of that id"),
        (_runs([]), "no decision times"),
        (_runs("10:00"), "no decision times"),
        (_runs([SECRET]), "neither HH:MM nor close-N"),
        (_runs(["10:0"]), "neither HH:MM nor close-N"),
        (_runs(["close-020"]), "neither HH:MM nor close-N"),
        (_runs([20]), "neither HH:MM nor close-N"),
        (_runs(["10:00", "10:00"]), "one time twice"),
        (_runs(["09:29"]), "a time outside a session"),
        # Before the open of a half day alone, whose session is 210 minutes long.
        (_runs(["close-211"]), "a time outside a session"),
        # The models
        (
            _table(models={"alternate": {"file": "models/alternate.py", "class": "Alternate"}}),
            "gives model 1 the name of one of the image's",
        ),
        (_model(more=1), "gives model 1 other keys than file and class"),
        (_model(file=f"models/{SECRET}.py"), "gives model 1 a file the bundle does not hold"),
        (_model(**{"class": SECRET}), "holds no class of the name the table gives model 1"),
        (_model(**{"class": [SECRET]}), "holds no class of the name the table gives model 1"),
        (_model(**{"class": {SECRET: 1}}), "holds no class of the name the table gives model 1"),
        (_file(f"models/{'a' * 65}.py", ""), "a path in none of the places"),
        (_file("models/more.py", f"import {SECRET}"), "models/more.py imports a whole module"),
        # The settings
        (_file("strategies/s00.toml", f"{SECRET} ="), "strategies/s00.toml is refused"),
        (
            _file("strategies/s00.toml", SETTINGS.replace("every_other", SECRET)),
            "strategies/s00.toml names no model the bundle's table holds",
        ),
        (
            # The image's own model, which a bundle's table never names.
            _file("strategies/s00.toml", SETTINGS.replace("every_other", "alternate")),
            "strategies/s00.toml names no model the bundle's table holds",
        ),
        # The stress records
        (_file("reference/stress_moves.toml", f"{SECRET} ="), "stress_moves.toml is refused"),
        (
            _file("reference/stress_moves.toml", STRESS.replace('"s00"', '"drill_rest"')),
            "holds a record of a strategy no listed id names",
        ),
    ],
)
def test_each_fault_refuses_the_bundle_whole(tmp_path: Path, change, said: str) -> None:
    assert said in refused(changed(tmp_path, change))


def test_bytes_that_are_not_the_ones_named_are_refused(tmp_path: Path) -> None:
    data = made(tmp_path)
    assert "are not the ones" in refused(data, "0" * 64)
    assert "named by no SHA-256" in refused(data, SECRET)


def test_a_bundle_past_the_written_size_is_refused_before_it_is_read() -> None:
    assert f"more than {MOST_BUNDLE_BYTES} bytes" in refused(b"[" * (MOST_BUNDLE_BYTES + 1))


@pytest.mark.parametrize(
    ("data", "said"),
    [
        (SECRET.encode(), "is not JSON"),
        (b"\xff", "is not JSON"),
        (b"[" * 200_000, "is not JSON"),
        (b"[]", "is no JSON object"),
        (b'{"format": 1, "format": 1}', "names one key twice"),
        (b'{"format": 1, "table": {}, "files": {"a": "", "a": ""}}', "names one key twice"),
        (b'{"format": 1, "table": {}, "files": {"models/a.py": "\\ud800"}}', "no UTF-8 file can"),
    ],
    ids=["text", "bytes", "deep", "list", "format-twice", "path-twice", "surrogate"],
)
def test_bytes_that_are_no_bundle_are_refused(data: bytes, said: str) -> None:
    assert said in refused(data)


def test_a_bundle_at_the_written_size_is_read() -> None:
    assert "is not JSON" in refused(b"[" * MOST_BUNDLE_BYTES)


def test_a_bundle_s_repr_shows_none_of_its_files(tmp_path: Path) -> None:
    """An assertion or a traceback prints a value's `repr`, and either can reach a log."""
    shown = repr(read(_registered(tmp_path, mine=toml(MINE))))
    assert "s00" in shown and len(shown) < 1000
    for text in ("GLD", "class Alternate", "every", "mine", "vintage"):
        assert text not in shown


def test_a_file_at_the_written_size_reads(tmp_path: Path) -> None:
    text = "#" * MOST_FILE_BYTES
    read(changed(tmp_path, _file("models/more.py", text)))


def test_a_model_s_name_takes_64_characters_and_no_more(tmp_path: Path) -> None:
    read(changed(tmp_path, _file(f"models/{'m' * 64}.py", "")))
    assert "a path in none of the places" in refused(
        changed(tmp_path, _file(f"models/{'m' * 65}.py", ""))
    )


# The registrations


def _registered(tmp_path: Path, **files: bytes) -> bytes:
    """The drill's example with each file of `registrations/` given by its name."""
    held = bundles.document(tmp_path)
    for name, data in files.items():
        held["files"][f"registrations/{name}.toml"] = data.decode("utf-8")
    return rfc8785.dumps(held)


# The image's batch, since every sample is judged under one.
BATCH = {"batch": dict(COMPLETE["batch"])}
OURS = load_registrations(REGISTRATIONS)
if OURS:
    BATCH = {"batch": {"control": OURS[0].batch.control, "rate": OURS[0].batch.rate}}
MINE = COMPLETE | BATCH | {"strategy": "s00"}


def test_a_registration_and_its_end_read_beside_the_image_s(tmp_path: Path) -> None:
    source = StrategySource(read(_registered(tmp_path, mine=toml(MINE))))
    found = load_registrations(source.registrations)
    assert len(found) == len(OURS) + 1
    (mine,) = (r for r in found if r.strategy == "s00")
    assert load_end(source.registrations, mine) is None
    files = {"mine": toml(MINE), "mine.end": _end(mine)}
    ended = StrategySource(read(_registered(tmp_path, **files)))
    end = load_end(ended.registrations, mine)
    assert end is not None and end.cause == NEVER_OPENED


@pytest.mark.parametrize(
    ("files", "said"),
    [
        ({"mine": f"{SECRET} =".encode()}, "registrations/mine.toml is refused"),
        ({"mine": toml(MINE | {"strategy": "chan_bollinger"})}, "a strategy no listed id names"),
        ({"mine.end": b""}, "the end of a registration it does not hold"),
        ({"mine": toml(MINE), "mine.end": f"{SECRET} =".encode()}, "mine.end.toml is refused"),
        (
            {
                "mine": toml(MINE | {"batch": {"control": SECRET, "rate": BATCH["batch"]["rate"]}}),
                "other": toml(MINE),
            },
            "declare another batch than the image's or one another",
        ),
    ],
    ids=["bad", "the-image's-strategy", "end-alone", "bad-end", "two-batches"],
)
def test_a_registration_s_fault_refuses_the_bundle(tmp_path: Path, files: dict, said: str) -> None:
    assert said in refused(_registered(tmp_path, **files))


def test_a_registration_named_as_one_of_the_image_s_is_refused(tmp_path, monkeypatch) -> None:
    from ithildinruntime.core import bundle

    folder = tmp_path / "registrations"
    folder.mkdir()
    (folder / "mine.toml").write_bytes(toml(MINE))
    monkeypatch.setattr(bundle, "REGISTRATIONS", folder)
    said = refused(_registered(tmp_path / "bundle", mine=toml(MINE)))
    assert "registrations/mine.toml has the name of one of the image's" in said


# What a source gives


def test_a_bundle_s_stress_records_follow_the_image_s_and_change_none(tmp_path: Path) -> None:
    source = StrategySource(read(made(tmp_path)))
    ours = load_records(STRESS_MOVES)
    assert source.stress_moves[: len(ours)] == tuple(ours)
    assert [r.strategy for r in source.stress_moves[len(ours) :]] == ["s00"]
    assert read_records(source.stress_moves) == source.stress_moves


def test_an_unreadable_stress_file_of_the_image_s_halts_beside_a_bundle(
    tmp_path: Path, monkeypatch
) -> None:
    from ithildinruntime.core import strategy_source

    broken = tmp_path / "stress_moves.toml"
    broken.write_bytes(b"=")
    monkeypatch.setattr(strategy_source, "STRESS_MOVES", broken)
    # A stage halts on the value, as it does on the image's file with no bundle.
    found = StrategySource(read(made(tmp_path / "bundle"))).stress_moves
    assert isinstance(found, Halt) and isinstance(read_records(found), Halt)


def test_with_no_bundle_a_source_gives_the_image_s_own_files() -> None:
    source = StrategySource()
    assert source.stress_moves == STRESS_MOVES and dict(source.reference) == {}
    assert load_registrations(source.registrations) == OURS
    assert source.strategies(["drill_rest"]) == load_strategies(STRATEGIES, ["drill_rest"])


def test_a_bundle_holds_no_strategy_of_the_image(tmp_path: Path) -> None:
    source = StrategySource(read(made(tmp_path)))
    for ask in (source.strategies, source.hashes):
        with pytest.raises(Halt, match="holds no strategy drill_rest"):
            ask(["drill_rest"])
    with pytest.raises(Halt, match="no strategy is named"):
        source.strategies([])


def test_no_listed_id_or_reference_path_is_the_image_s_own() -> None:
    assert not {p.stem for p in STRATEGIES.glob("*.toml")} & set(BUNDLE_STRATEGIES)
    assert "reference/quote_kinds.csv" not in REFERENCE


# The decision path


@pytest.mark.parametrize(
    ("public", "version"),
    [
        ("chan_bollinger", "c3297be983c6647ac8645a4ffcd728f92d1fdc52bafffc622f615ac6b6b33970"),
        ("drill_rest", "3e886e9a52a5c7e66ddd356c7de78524ba0733a88208ff6b67da877aa93f2de6"),
    ],
)
def test_the_image_s_strategies_keep_the_versions_they_had_before_bundles(
    public: str, version: str
) -> None:
    """Measured at 1500601e, the commit before a strategy could come from a bundle.

    A change to a model, its settings or the shared cost and result code moves one, and then
    this pin moves with it.
    """
    (strategy,) = load_strategies(STRATEGIES, [public])
    assert decision_path_version(strategy) == version


def test_a_bundle_s_version_reads_the_image_s_cost_model_and_result(tmp_path: Path) -> None:
    (strategy,) = read(made(tmp_path)).strategies
    name, files = decision_path_files(strategy)
    assert name == "Alternate"
    assert {"models/alternate.py", "models/bollinger.py"} < set(files)
    assert {"cost/model.py", "core/results.py"} < set(files)
    # And how its holdings are worked out, only where its file asks for them.
    own = "core/own_holdings.py"
    assert own not in files
    assert own in decision_path_files(dataclasses.replace(strategy, reads_holdings=True))[1]


def test_a_bundle_s_version_covers_its_settings_and_each_model_file_its_model_imports(
    tmp_path: Path,
) -> None:
    def version(change=lambda held: None) -> str:
        (strategy,) = read(changed(tmp_path, change)).strategies
        return decision_path_version(strategy)

    held = files_of("drill_rest")
    first = version()
    assert version() == first
    # `alternate.py` imports `bollinger.py` for the section's name, so both are covered.
    for path in ("models/alternate.py", "models/bollinger.py", "strategies/s00.toml"):
        old, new = ("every = 20", "every = 10") if path.endswith(".toml") else ("return", "return ")
        edited = held[path].replace(old, new)
        if path.endswith(".py"):
            edited = held[path] + "\nEXTRA = 1\n"
        assert version(_file(path, edited)) != first, path
    assert version(_file("models/unused.py", "X = 1\n")) == first
