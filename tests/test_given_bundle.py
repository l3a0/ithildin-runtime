"""The research commands on a strategy a folder outside this repository holds, for #959.

`ZZZ` is made up, and so are its prices and its ticker, `ZED`. No tracked file names it. The
strategy beside it is `chan_bollinger`'s own settings with `ZZZ` in the place of USO.

1. Each command on such a folder, whose instruments, price kinds and splits stand beside the
   tracked ones.
2. What a command prints goes with the folder, and it writes no file.
3. Each folder that is refused, on one line that names neither the folder nor its text.
4. With no folder, each command knows none of it and prints what it did.
"""

from __future__ import annotations

import hashlib
import io
import shutil
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.core import (
    BUNDLE_STRATEGIES,
    STRESS_MOVES,
    InstrumentId,
    KnownSplit,
    StressRecord,
    build_bundle,
    load_records,
)
from ithildinruntime.data import load_master
from ithildinruntime.data.reference import SCHWAB_IMPORT
from ithildinruntime.runtime import given_bundle, quote_refusals, quoted_spread, stress_move
from tests.support import made_lake as made
from tests.support.bundles import files_of, folder_of
from tests.support.lake import copy_lake
from tests.support.sealed import close_row, partition
from tests.test_data_source import Clock
from tests.test_quote_refusals import LAST, PLAIN
from tests.test_quote_refusals import lake as refusals_lake  # noqa: F401
from tests.test_quoted_spread import KINDS, NARROW, PRINTED, UNSHARED
from tests.test_quoted_spread import lake as spread_lake  # noqa: F401

ZZZ, ZED = InstrumentId("ZZZ"), "ZED"
SOURCE = "made-up:zed.csv"
SHA = "ab" * 32
SECRET = "zebra_7731"
# The folder's own name, which no line a command prints may hold.
PLACE = "a private place"
SEAM, END = date(2026, 11, 2), date(2026, 11, 25)
SESSIONS = made.days(date(2026, 9, 4), END)
EVE = date(2026, 10, 14)


def kept(folder: Path) -> str:
    """What stands above the output, with the bundle's hash worked out here."""
    return (
        "This is of the folder --bundle names, whose bundle is "
        f"{hashlib.sha256(build_bundle(folder)).hexdigest()}. Keep it with that folder, and out "
        "of every public repository, issue, pull request and post."
    )


MASTER = f"added,id,ticker,first_session,last_session\n2026-12-01,{ZZZ},{ZED},2006-04-10,\n"
PRICE_KINDS = (
    "added,source,first_session,last_session,price_kind,venues,delay,volume_counted,read_from\n"
    f"2026-12-01,{SOURCE},2026-09-04,2026-10-30,official close,consolidated,none,shares,a page\n"
)
ANSWERS = (
    "date,name,address,fetched_from,fetched_to,sha256\n"
    f"2026-12-03,zed.json,a page,2026-12-03T10:00Z,2026-12-03T10:00Z,{SHA}\n"
)
SPLITS = (
    "added,kind,instrument,first_session,last_session,new_shares,old_shares,known_at,read_from\n"
    f"2026-12-03,split,{ZZZ},2020-04-29,,1,8,2020-04-01T00:00Z,made up at sha256 {SHA}\n"
    f"2026-12-03,covered,{ZZZ},2026-10-30,{END},,,,made up at sha256 {SHA}\n"
)


def files() -> dict[str, str]:
    """The folder's files. Its model is a stub, since nothing a command measures reads one."""
    held = files_of("chan_bollinger")
    del held["reference/stress_moves.toml"]
    settings = held["strategies/s01.toml"].replace("USO", ZZZ)
    return held | {
        "strategies/s01.toml": settings.replace("= 2006-04-26", f"= {SESSIONS[0]}"),
        "models/bollinger.py": "class BollingerSpread:\n    pass\n",
        "reference/security_master.csv": MASTER,
        "reference/price_kinds.csv": PRICE_KINDS,
        "reference/split_answers.csv": ANSWERS,
        "reference/splits.csv": SPLITS,
    }


@pytest.fixture
def bundle(tmp_path: Path) -> Path:
    """A sound folder beside another project's `src`, with a link under a dot name, both allowed."""
    (tmp_path / "src").mkdir()
    folder = folder_of(tmp_path / PLACE, files())
    (folder / ".notes").symlink_to(tmp_path / "src")
    return folder


def ran(command, *args: object, **given: object) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = command.main([str(a) for a in args], clock=Clock(), out=out, err=err, **given)
    return code, out.getvalue(), err.getvalue()


# 1. Each command on the folder


@pytest.fixture(scope="module")
def bars(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """GLD from Schwab's import and ZED from another source, each then captured to `END`."""
    gld = made.walk(SESSIONS, 1, 300.0, 0.002)
    # 40 each day, 40.4 on `EVE`, then 30, so the largest move is 10.4 ÷ 40.4.
    zed = {d: Decimal(30) if d > EVE else Decimal(40) for d in SESSIONS} | {EVE: Decimal("40.4")}
    series = [
        made.Made(t, source, SEAM, {d: c for d, c in walk.items() if d < SEAM})
        for t, source, walk in (("GLD", SCHWAB_IMPORT, gld), (ZED, SOURCE, zed))
    ]
    captured = {
        t: {d: c for d, c in walk.items() if d >= SEAM} for t, walk in (("GLD", gld), (ZED, zed))
    }
    return made.build(tmp_path_factory.mktemp("bars") / "the-lake", series, captured)


def stress(bars: Path, *args: object) -> tuple[int, str, str]:
    """The command on the tracked files as they are, with nothing handed in but the clock."""
    return ran(
        stress_move,
        *("--lake", bars, "--strategy", "s01", "--through", END, "--seam", SEAM),
        *args,
    )


def filled(text: str) -> str:
    return text.replace('what = ""', 'what = "made up"')


def record(text: str, tmp_path: Path) -> StressRecord:
    path = tmp_path / "printed.toml"
    path.write_text(filled(text), encoding="utf-8")
    (read,) = load_records(path)
    return read


def test_the_stress_move_of_an_instrument_only_the_folder_names(
    bars: Path, bundle: Path, tmp_path: Path
) -> None:
    code, out, err = stress(bars, "--bundle", bundle)
    assert (code, err) == (0, "")
    assert out.startswith(f"# {kept(bundle)}\n[[record]]\n")
    found = record(out, tmp_path)
    assert (found.strategy, found.instruments, found.leg) == ("s01", ("GLD", ZZZ), ZZZ)
    assert (found.moved_from, found.stress_move) == (EVE, Decimal("0.25742575"))
    assert {s.series.source for s in found.series if s.instrument == ZZZ} == {SOURCE, None}
    # The hash of the record of splits covers the tracked file and the folder's.
    ours = hashlib.sha256((given_bundle.CHECKOUT / TRACKED_SPLITS).read_bytes()).hexdigest()
    theirs = hashlib.sha256(SPLITS.encode()).hexdigest()
    assert found.splits == hashlib.sha256(f"{ours} {theirs}".encode()).hexdigest()
    assert found.split_rows == (KnownSplit(ZZZ, date(2020, 4, 29), 1, 8),)


TRACKED_SPLITS = "src/ithildinruntime/data/splits.csv"


def test_the_record_it_prints_reads_back_from_the_folder(bars: Path, bundle: Path) -> None:
    """A second run holds the first's record beside its own, as a tracked one is held."""
    _, out, _ = stress(bars, "--bundle", bundle)
    records, printed = bundle / "reference/stress_moves.toml", out.split("\n", 1)[1]
    records.write_text(filled(out), encoding="utf-8")
    assert stress(bars, "--bundle", bundle) == (0, f"# {kept(bundle)}\n{printed}", "")
    records.write_text(filled(out).replace('"0.25742575"', '"0.25742576"'), encoding="utf-8")
    code, again, _ = stress(bars, "--bundle", bundle)
    assert code == 0 and "with a stress_move of 0.25742576, is larger\n" in again


def test_a_pair_no_covered_row_holds_is_not_sent_to_the_tracked_file_alone(
    bars: Path, bundle: Path, tmp_path: Path
) -> None:
    """Where a sealed day's quote covers the pair, so the command is what refuses it."""
    lake = copy_lake(bars, tmp_path / "quoted", ((SESSIONS[0], END),))
    for day in [d for d in SESSIONS if d > date(2026, 11, 19)]:
        row = close_row(ZED, made.TABLE.session(day).close) | {"close_price": 30.0}
        partition(lake, ZED, row, day=day)
    short = SPLITS.replace(str(END), "2026-11-19")
    (bundle / "reference/splits.csv").write_text(short, encoding="utf-8")
    code, out, err = stress(lake, "--bundle", bundle)
    assert (code, out) == (1, "")
    assert (
        "ZZZ's sessions 2026-11-19 and 2026-11-20 read a raw series that no covered row of "
        "data/splits.csv, or of the bundle's own reference/splits.csv where only a bundle names "
        "the instrument, holds"
    ) in err


def as_zed(lake: Path) -> None:
    """USO's sealed quotes as ZED's, and none of USO's own."""
    for path in sorted((lake / "quotes/ticker=USO").glob("*.parquet")):
        table = made.pq.read_table(path)
        rows = [r | {"ticker": ZED} for r in table.to_pylist()]
        day = date.fromisoformat(path.stem.removeprefix("date="))
        partition(lake, ZED, *rows, day=day)
    shutil.rmtree(lake / "quotes/ticker=USO")


SPREAD = ("--from", NARROW, "--through", UNSHARED)


def test_the_gap_terms_of_an_instrument_only_the_folder_names(
    spread_lake: Path,  # noqa: F811
    bundle: Path,
) -> None:
    """The hand calculation `chan_bollinger`'s figures come from, under the folder's names."""
    as_zed(spread_lake)
    code, out, err = ran(
        quoted_spread,
        *("--lake", spread_lake, "--strategy", "s01", *SPREAD, "--bundle", bundle),
        kinds=KINDS,
    )
    manifest = hashlib.sha256((spread_lake / "manifest.jsonl").read_bytes()).hexdigest()
    said = PRINTED.format(first=NARROW, last=UNSHARED, manifest=manifest)
    said = said.replace("chan_bollinger", "s01").replace("USO", ZZZ)
    assert (code, out, err) == (0, f"{kept(bundle)}\n\n{said}", "")


def refusals(lake: Path, second: str, *args: object) -> tuple[int, str, str]:
    return ran(
        quote_refusals,
        *("--lake", lake, "--instruments", "GLD", second, "--from", PLAIN, "--through", LAST),
        *("--normal-status", "Normal", *args),
    )


def test_the_refusals_of_an_instrument_only_the_folder_names(
    refusals_lake: Path,  # noqa: F811
    bundle: Path,
) -> None:
    """The counts are the ones USO's same quotes give, under the folder's name for them."""
    code, ours, _ = refusals(refusals_lake, "USO")
    before = hashlib.sha256((refusals_lake / "manifest.jsonl").read_bytes()).hexdigest()
    assert code == 0 and "--bundle" not in ours
    as_zed(refusals_lake)
    after = hashlib.sha256((refusals_lake / "manifest.jsonl").read_bytes()).hexdigest()
    code, theirs, err = refusals(refusals_lake, ZZZ, "--bundle", bundle)
    said = ours.replace(before, after).replace("USO", ZZZ)
    assert (code, theirs, err) == (0, f"{kept(bundle)}\n\n{said}", "")
    # A ticker is no id, and would count every session as refused.
    said = f"quote_refusals: no security master row has the id {ZED}, and --instruments takes "
    code, out, err = refusals(refusals_lake, ZED, "--bundle", bundle)
    assert (code, out) == (1, "") and err.startswith(said)


# 2. Where what it prints goes


def tree(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts
    }


def test_a_run_changes_no_file_of_the_package_or_the_folder(
    bars: Path,
    spread_lake: Path,  # noqa: F811
    bundle: Path,
) -> None:
    package = Path(given_bundle.__file__).parents[1]
    as_zed(spread_lake)
    before = tree(package), tree(bundle)
    given = ("--bundle", bundle)
    assert stress(bars, *given)[0] == 0
    lake = ("--lake", spread_lake, *SPREAD)
    assert ran(quoted_spread, *lake, "--strategy", "s01", *given, kinds=KINDS)[0] == 0
    assert ran(quote_refusals, *lake, "--instruments", "GLD", ZZZ, *given, kinds=KINDS)[0] == 0
    assert (tree(package), tree(bundle)) == before


def test_no_tracked_record_is_of_a_listed_id() -> None:
    assert not {r.strategy for r in load_records(STRESS_MOVES)} & set(BUNDLE_STRATEGIES)


# 3. Each folder that is refused

COMMANDS = {
    "stress_move": (stress_move, ("--strategy", "s01", "--through", END)),
    "quoted_spread": (quoted_spread, ("--strategy", "s01", *SPREAD)),
    "quote_refusals": (quote_refusals, ("--instruments", ZZZ, *SPREAD)),
}


def write(path: str, text: str) -> Callable[[Path], None]:
    return lambda folder: folder_of(folder, {path: text}) and None


def linked(folder: Path) -> None:
    away = folder.parent / "elsewhere"
    (folder / "reference").rename(away)
    (folder / "reference").symlink_to(away)


REFUSED: dict[str, tuple[Callable[[Path], object], str]] = {
    "no folder": (shutil.rmtree, "the folder holds no table.toml, which says"),
    "no table": (lambda f: (f / "table.toml").unlink(), "the folder holds no table.toml, which"),
    "no table, beside a file that is no text": (
        lambda f: (f / "table.toml").rename(f / f"{SECRET}.bin").write_bytes(b"\xff"),
        "the folder holds no table.toml, which",
    ),
    "a link to a folder": (linked, "the folder holds a link to another folder, which no bundle"),
    "a bad row of a file it may not read": (
        write("reference/splits.csv", SECRET),
        "reference/splits.csv is refused",
    ),
    "another file": (write(f"{SECRET}.md", ""), "has a path in none of the places"),
    "a bad setting": (
        write("strategies/s01.toml", SECRET),
        "strategies/s01.toml is refused by core.parse_strategy",
    ),
    "a bad row": (
        write("reference/security_master.csv", MASTER.replace("2006-04-10", SECRET)),
        "reference/security_master.csv is refused at row 1 by data.reference.parse_master",
    ),
    "a row on a tracked instrument": (
        write("reference/security_master.csv", MASTER.replace(ZZZ, "GLD")),
        "on an instrument the image's own file holds",
    ),
}


@pytest.mark.parametrize("name", REFUSED)
@pytest.mark.parametrize("command", COMMANDS)
def test_a_folder_that_makes_no_bundle_is_refused_on_one_line(
    tmp_path: Path, bundle: Path, command: str, name: str
) -> None:
    spoil, why = REFUSED[name]
    spoil(bundle)
    module, args = COMMANDS[command]
    code, out, err = ran(module, "--lake", tmp_path / "lake", *args, "--bundle", bundle)
    assert (code, out) == (1, "") and err.startswith(f"{command}: ") and err.count("\n") == 1
    assert why in err
    for kept in (PLACE, str(tmp_path), SECRET):
        assert kept not in err


@pytest.mark.parametrize("command", COMMANDS)
def test_a_folder_inside_any_checkout_of_this_repository_is_refused(
    tmp_path: Path, command: str
) -> None:
    """The main checkout or another session's as much as this one, named outright or by a link."""
    (tmp_path / "clone/src/ithildinruntime").mkdir(parents=True)
    inside = folder_of(tmp_path / "clone/notes/more" / PLACE, files())
    link = tmp_path / "link"
    link.symlink_to(inside)
    module, args = COMMANDS[command]
    said = (
        f"{command}: --bundle names a folder inside a checkout of this repository, whose files "
        "are one commit away from public, so move it out\n"
    )
    for named in (inside, link, given_bundle.CHECKOUT, given_bundle.CHECKOUT / "docs"):
        given = ("--lake", tmp_path / "lake", *args, "--bundle", named)
        assert ran(module, *given) == (1, "", said)


@pytest.mark.parametrize("command", COMMANDS)
def test_an_error_that_names_the_folder_prints_a_word_for_it(
    tmp_path: Path, bundle: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """Whether the error holds the path as it was named, through a link, or the real one."""
    link = bundle.parent / "another private place"
    link.symlink_to(bundle)
    module, args = COMMANDS[command]

    def broken(folder: Path) -> bytes:
        raise OSError(f"{folder}/table.toml went missing, and so did {link}")

    monkeypatch.setattr(given_bundle, "build_bundle", broken)
    said = f"{command}: OSError: <bundle>/table.toml went missing, and so did <bundle>\n"
    assert ran(module, "--lake", tmp_path / "lake", *args, "--bundle", link) == (1, "", said)


def test_a_link_that_leads_to_itself_prints_no_part_of_where_it_is(
    tmp_path: Path, bundle: Path
) -> None:
    loop = bundle / "loop"
    loop.symlink_to(loop)
    code, out, err = stress(tmp_path, "--bundle", loop)
    assert (code, out) == (1, "") and "<bundle>" in err and "private" not in err


# 4. With no folder


def test_with_no_folder_no_command_knows_the_folder_s_strategy_or_instrument(
    bars: Path,
    refusals_lake: Path,  # noqa: F811
) -> None:
    assert not [row for row in load_master().rows if row.id == ZZZ]
    said = "strategy s01 has no configuration file at"
    code, out, err = stress(bars)
    assert (code, out) == (1, "") and said in err
    code, out, err = ran(quoted_spread, "--lake", bars, "--strategy", "s01", *SPREAD)
    assert (code, out) == (1, "") and said in err
    as_zed(refusals_lake)
    code, out, err = refusals(refusals_lake, ZZZ)
    # A leg no security master row names is a fault of the read, on each of the five sessions.
    assert code == 0 and "| no one ticker for an instrument | 5 |" in out


def test_a_tracked_strategy_is_not_found_in_a_folder(bars: Path, bundle: Path) -> None:
    """The folder gives the strategy, so a name it lacks never falls back to a tracked file."""
    code, out, err = stress(bars, "--bundle", bundle, "--strategy", "chan_bollinger")
    assert (code, out) == (1, "") and "holds no strategy chan_bollinger" in err


def test_with_no_folder_the_quote_commands_read_the_security_master_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(given_bundle, "load_reference", lambda *a: pytest.fail("read more"))
    assert given_bundle.master_of(given_bundle.source_given(None, {})) == load_master()
