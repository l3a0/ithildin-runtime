"""The list of held-out windows, the command that shows it, and who may reach either.

The list the tests write is tests/support/held_out.py's, over made-up bars. The
tracked one is pinned row by row in tests/test_data_files.py and read here only
for what it says, since it holds no price.
"""

from __future__ import annotations

import ast
import io
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import boto3
import pytest
from botocore.config import Config

from ithildinruntime.adapters import FolderStore, S3Store
from ithildinruntime.core import BlobStore, Halt, InstrumentId, StoreUnavailable, load_strategies
from ithildinruntime.data.held_out import Window, load_held_out, overlap, parse_held_out
from ithildinruntime.data.reference import load_price_kinds
from ithildinruntime.runtime import held_out
from ithildinruntime.runtime import held_out_load as step
from tests.support import held_out as made
from tests.support.held_out import FIRST, GLD, LAST, USO, World
from tests.support.import_rule import PACKAGE, _Checker
from tests.support.stores import StoreSpec

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / PACKAGE


# The reader


def parsed(*entries: str):
    return parse_held_out("\n".join(entries).encode())


def test_the_list_reads_back_as_written() -> None:
    listed = parsed(
        made.window(),
        made.window("narrowed", FIRST, date(2010, 5, 14), ("GLD",), supersedes="made-up"),
        made.read("unknown", LAST, settings=("chan.data.lookback",)),
        '[[load]]\nnumber = 1\nsha256 = "' + "a" * 64 + '"\n'
        'stored_at = 2026-12-26T12:00:00Z\nwhere = "made up"\n',
    )
    first, second = listed.windows
    assert (first.name, first.instruments, first.first, first.last) == (
        "made-up",
        (GLD, USO),
        FIRST,
        LAST,
    )
    assert first.bars[USO].manifest_source == f"bar-import:sha256:{made.SHA['USO']}"
    assert (second.supersedes, listed.superseded()) == ("made-up", {"made-up"})
    (read,) = listed.reads
    assert (read.first, read.last, read.settings) == (None, LAST, ("chan.data.lookback",))
    assert read.describe() == (
        "GLD from an unknown date to 2010-06-30, made on 2026-11-24, with no strategy's return: "
        "a made-up figure (made up)"
    )
    (load,) = listed.loads
    assert load.stored_at == datetime(2026, 12, 26, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("", "holds no window"),
        (made.read(), "holds no window"),
        ("not toml", "cannot be read"),
        ("window = 1", "something other than a list"),
        (made.window() + "[[windows]]\n", "'windows', which is no kind of entry"),
        (made.window() + made.window(), "two windows named"),
        (made.window(supersedes="gone"), "supersedes 'gone', which is no window above it"),
        (made.window(supersedes="made-up"), "no window above it"),
        (made.window(FIRST.isoformat(), LAST, FIRST), "before"),
        (made.window(last=date(2010, 5, 1)), "a bound that is no session"),
        (made.window().replace(made.SHA["GLD"], "abc"), "no SHA-256"),
        (made.window().replace("USO = {", "SPY = {"), "states no USO"),
        (made.window() + 'SPY = { source = "x", sha256 = "' + "a" * 64 + '" }', "holds 'SPY'"),
        (made.window().replace('ruling = "made up"\n', ""), "states no ruling"),
        (made.window().replace('ruling = "made up"', 'ruling = " "'), "a ruling that is no text"),
        (made.window().replace("added = ", "aded = "), "states no added"),
        (made.window().replace("added = 2026-12-26", "added = 2026-12-26T00:00:00Z"), "no date"),
        (made.window() + made.read(first="unkown"), 'nor "unknown"'),
        (made.window() + made.read(LAST, FIRST), "before"),
        (made.window() + made.read(instruments=()), "no list of instruments"),
        (made.window() + made.read(instruments=("GLD", "GLD")), "no list of instruments"),
        (made.window() + made.read(settings=("lookback",)), "no list of settings"),
        (made.window() + made.read().replace("returns = false", 'returns = "no"'), "true or false"),
        (made.window() + made.read() + "note = 1\n", "holds 'note'"),
    ],
)
def test_a_fault_in_the_list_halts_and_says_where(text: str, why: str) -> None:
    with pytest.raises(Halt, match=why):
        parse_held_out(text.encode())


@pytest.mark.parametrize(
    ("changed", "why"),
    [
        ({"number": "0"}, "no whole number"),
        ({"number": "true"}, "no whole number"),
        ({"sha256": '"abc"'}, "no SHA-256"),
        ({"stored_at": "2026-12-26T12:00:00"}, "no UTC time"),
        ({"stored_at": "2026-12-26T12:00:00-05:00"}, "no UTC time"),
        ({"stored_at": "2026-12-26"}, "no UTC time"),
    ],
)
def test_a_fault_in_a_loads_row_halts(changed: dict[str, str], why: str) -> None:
    row = {
        "number": "1",
        "sha256": f'"{"a" * 64}"',
        "stored_at": "2026-12-26T12:00:00Z",
        "where": '"made up"',
    }
    text = "[[load]]\n" + "".join(f"{k} = {v}\n" for k, v in {**row, **changed}.items())
    with pytest.raises(Halt, match=why):
        parsed(made.window(), text)


def test_a_load_listed_twice_and_a_missing_file_halt(tmp_path: Path) -> None:
    row = f'[[load]]\nnumber = 1\nsha256 = "{"a" * 64}"\nstored_at = 2026-12-26T12:00:00Z\n'
    row += 'where = "made up"\n'
    with pytest.raises(Halt, match="load 1 twice"):
        parsed(made.window(), row, row)
    with pytest.raises(Halt, match="cannot be read"):
        load_held_out(tmp_path / "gone.toml")


def test_two_spans_overlap_on_one_instrument_and_one_session() -> None:
    a, b, c, d = (date(2010, 4, n) for n in (5, 6, 7, 8))
    assert overlap([GLD, USO], a, b, [USO], b, c)
    assert not overlap([GLD], a, b, [USO], a, b)
    assert not overlap([GLD], a, b, [GLD], c, d)
    assert not overlap([GLD], c, d, [GLD], a, b)
    assert overlap([GLD], a, b, [GLD], None, None)
    assert not overlap([GLD], c, d, [GLD], None, b)


# The tracked list


def the_first_window() -> Window:
    """The one #922 loads, whatever windows are added below it."""
    window = load_held_out().windows[0]
    assert window.name == "gld-uso-2012-2026"
    return window


def test_the_first_window_is_the_owners_and_names_the_two_yahoo_files() -> None:
    window = the_first_window()
    assert (window.instruments, window.first, window.last) == (
        (GLD, USO),
        date(2012, 4, 10),
        date(2026, 9, 3),
    )
    rows = {row.source: row for row in load_price_kinds().rows}
    for bars in window.bars.values():
        row = rows[bars.source]
        assert (row.first_session, row.last_session) == (window.first, window.last)
        assert bars.sha256 in row.read_from


def test_each_listed_read_overlaps_a_window_and_each_setting_is_one_a_strategy_writes() -> None:
    listed = load_held_out()
    names = sorted({s.partition(".")[0] for read in listed.reads for s in read.settings})
    strategies = {s.name: s for s in load_strategies(SRC / "strategies", names)}
    for read in listed.reads:
        assert any(
            overlap(w.instruments, w.first, w.last, read.instruments, read.first, read.last)
            for w in listed.windows
        ), read.describe()
        assert read.where.startswith("https://github.com/l3a0/")
        for setting in read.settings:
            strategy, *path = setting.split(".")
            value: object = strategies[strategy].sections
            for part in path:
                assert isinstance(value, dict) or hasattr(value, "keys"), setting
                value = value[part]  # type: ignore[index]


def test_a_label_of_the_window_names_the_settings_its_reads_chose() -> None:
    listed = load_held_out()
    window = the_first_window()
    label = step.label_of(
        window.instruments, window.first, window.last, listed, (), "chan_bollinger"
    )
    assert label.in_sample and label.reads
    assert {"chan_bollinger.data.lookback", "chan_bollinger.data.spike_multiple"} < set(
        label.settings
    )
    assert "chan_bollinger.portfolio.gross" in label.settings and label.others == ()


def test_a_label_says_another_strategys_settings_came_from_its_reads() -> None:
    """`drill_rest` holds the lookback and multiple `chan_bollinger`'s reads chose."""
    window = the_first_window()
    label = step.label_of(
        window.instruments, window.first, window.last, load_held_out(), (), "drill_rest"
    )
    assert label.settings == () and label.others == ("chan_bollinger",)
    assert "- settings of chan_bollinger were too, so a value copied from it counts" in str(label)


# The command


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return made.build(tmp_path_factory.mktemp("held-out") / "marketlake")


@pytest.fixture
def world(built: Path, tmp_path: Path, spec: StoreSpec) -> World:
    return World(tmp_path, made.copy(built, tmp_path / "the-lake"), spec.open())


class Refusing:
    """A store that lets nothing be created."""

    def __init__(self, inner: BlobStore) -> None:
        self.get, self.head, self.list = inner.get, inner.head, inner.list

    def create(self, key: str, data: bytes, sha256: str) -> None:
        raise AssertionError(f"the command wrote {key}")


def ran(
    world: World, *argv: str, store: object = None, bucket: str = "a-bucket"
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = held_out.main(
        ["--bucket", bucket, *argv],
        store=store or Refusing(world.store),  # type: ignore[arg-type]
        listing=world.checkout / made.LIST_PATH,
        answers=world.checkout / made.ANSWERS_PATH,
        strategies=world.checkout / step.STRATEGIES,
        out=out,
        err=err,
    )
    return code, out.getvalue(), err.getvalue()


SPAN = ("--instruments", "GLD,USO", "--first", FIRST.isoformat(), "--last", LAST.isoformat())


def test_the_command_prints_the_windows_the_reads_and_that_no_load_is_stored(
    world: World,
) -> None:
    middle = date(2010, 5, 14)
    world.listing(
        made.window(),
        made.window("narrowed", FIRST, middle, supersedes="made-up"),
        made.read(settings=("chan.data.lookback",)),
    )
    code, out, err = ran(world)
    assert (code, err) == (0, "")
    assert out == (
        f"The bucket holds the saved split answer {world.answer}, as listed.\n"
        "\n"
        "Windows held out: 2\n"
        "- made-up: GLD and USO from 2010-04-01 to 2010-06-30, added 2026-12-26, superseded\n"
        "- narrowed: GLD and USO from 2010-04-01 to 2010-05-14, added 2026-12-26\n"
        "\n"
        "Reads listed: 1. A read not listed is unknown, not absent.\n"
        "- GLD from 2010-04-01 to 2010-06-30, made on 2026-11-24, with no strategy's return: "
        "a made-up figure (made up)\n"
        "\n"
        "Loads stored: 0\n"
    )
    assert "a-bucket" not in out


def test_the_command_prints_each_load_and_the_label_a_span_would_get(world: World) -> None:
    world.listing(made.window(), made.read(settings=("chan.data.lookback", "other.data.lookback")))
    stored = world.load().stored
    code, out, err = ran(world, *SPAN, "--strategy", "chan")
    assert (code, err) == (0, "")
    assert (
        "Loads stored: 1\n"
        "- load 1 by chan, of GLD and USO from 2010-04-01 to 2010-06-30, stored at "
    ) in out
    assert (
        f"sha256 {stored.sha256}, on commit {stored.record.commit}, with the written test "
        f"{made.WRITTEN}, run by made-up-person\n"
    ) in out
    # The store's own time, which goes on the list, and not the run's word for it.
    stored_at = world.store.head(stored.key).stored_at
    assert f"stored at {stored_at.isoformat()}, sha256 " in out
    assert stored_at != stored.record.run_clock
    label = out.partition("A load of GLD and USO from 2010-04-01 to 2010-06-30: ")[2]
    assert label.startswith("in-sample\n- load 1 by chan")
    assert "- chan.data.lookback was chosen or checked" in label
    assert "other.data.lookback" not in label and "- settings of other were too" in label
    # With no strategy named, the label holds every strategy's settings.
    assert "- other.data.lookback was chosen or checked" in ran(world, *SPAN)[1]


@pytest.mark.parametrize(
    ("argv", "why"),
    [
        (("--first", "2010-04-01"), "--instruments, --first and --last together"),
        (("--strategy", "chan"), "it goes with a span"),
        (("--instruments", "GLD,", *SPAN[2:]), "each instrument once"),
        (("--instruments", "GLD,GLD", *SPAN[2:]), "each instrument once"),
        ((*SPAN[:3], "2010-13-01", *SPAN[4:]), "is no date"),
        ((*SPAN[:3], "20100401", *SPAN[4:]), "is no date"),
        ((*SPAN[:3], "2010-04-03", *SPAN[4:]), "no session"),
        ((*SPAN[:3], LAST.isoformat(), "--last", FIRST.isoformat()), "before"),
        (("--lake", "x"), "unrecognized"),
        (("--instruments", "gld,uso", *SPAN[2:]), "security master holds no 'gld'"),
        (("--instruments", "GLD ", *SPAN[2:]), "security master holds no 'GLD '"),
        (("--instruments", "GDL", *SPAN[2:]), "security master holds no 'GDL'"),
        ((*SPAN, "--strategy", "chann"), "no strategy 'chann' is tracked"),
        ((*SPAN, "--strategy", "CHAN"), "no strategy 'CHAN' is tracked"),
    ],
)
def test_a_wrong_argument_is_one_line_on_stderr(
    built: Path, tmp_path: Path, argv: tuple[str, ...], why: str
) -> None:
    store = FolderStore(tmp_path / "store")
    code, out, err = ran(World(tmp_path, built, store), *argv)
    assert code != 0 and out == ""
    assert why in err and err.startswith("held_out: ") and err.count("\n") == 1


def test_a_store_that_is_not_the_place_is_refused_and_never_reads_as_no_loads(
    world: World, tmp_path: Path
) -> None:
    code, out, err = ran(world, store=FolderStore(tmp_path / "another"))
    assert (code, out) == (1, "")
    assert "not the place the records of loads are kept" in err and err.count("\n") == 1


def test_a_store_that_does_not_answer_is_refused(world: World) -> None:
    class Down(Refusing):
        def __init__(self, inner: BlobStore) -> None:
            super().__init__(inner)

            def list_(prefix: str, after: str | None = None):
                raise StoreUnavailable(prefix, "403 AccessDenied")

            self.list = list_

    code, out, err = ran(world, store=Down(world.store))
    assert (code, out) == (1, "")
    assert "did not answer" in err and "403 AccessDenied" in err


def test_no_line_names_the_bucket(world: World) -> None:
    """The line is quoted on a public pull request, so S3's own words must not carry the name."""
    client = boto3.client(
        "s3",
        region_name="us-east-1",
        endpoint_url="http://127.0.0.1:1/a-bucket",
        aws_access_key_id="made-up",
        aws_secret_access_key="made-up",
        config=Config(retries={"total_max_attempts": 1}),
    )
    code, out, err = ran(world, store=S3Store(client, "a-bucket"))
    assert (code, out) == (1, "") and "no answer: EndpointConnectionError" in err
    assert "a-bucket" not in err
    # botocore refuses a malformed name before it sends, and quotes it.
    code, out, err = ran(world, store=S3Store(client, "a-bucket/x"), bucket="a-bucket/x")
    assert (code, out) == (1, "") and "<bucket>" in err and "a-bucket" not in err


def test_a_record_put_back_shows_the_time_the_list_kept(world: World) -> None:
    stored = world.load().stored
    world.listing(made.window(), made.listed_load(stored))
    code, out, _ = ran(world)
    assert code == 0
    assert ", where the list says 2026-12-26T12:00:00+00:00, sha256 " in out


def test_a_record_never_put_back_shows_one_time(world: World) -> None:
    stored = world.load().stored
    at = world.store.head(stored.key).stored_at.isoformat()
    world.listing(made.window(), made.listed_load(stored, at=at))
    code, out, _ = ran(world)
    assert code == 0 and f"at {at}, sha256" in out and "where the list says" not in out


def test_the_command_runs_as_the_module_and_refuses_with_no_login(tmp_path: Path) -> None:
    """The command as a person runs it, with no login to find and no bucket to reach."""
    done = subprocess.run(
        [sys.executable, "-m", "ithildinruntime.runtime.held_out", "--bucket", "a-bucket"],
        capture_output=True,
        text=True,
        env={
            "HOME": str(tmp_path),
            "PATH": "/usr/bin:/bin",
            "AWS_CONFIG_FILE": str(tmp_path / "none"),
            "AWS_SHARED_CREDENTIALS_FILE": str(tmp_path / "none"),
            "AWS_EC2_METADATA_DISABLED": "true",
        },
        check=False,
    )
    assert done.returncode == 1 and done.stdout == ""
    assert done.stderr.startswith("held_out: no AWS login was found")
    assert done.stderr.count("\n") == 1


# 10. Who may reach the step and the list


LIST_READER = f"{PACKAGE}.data.held_out"
STEP = f"{PACKAGE}.runtime.held_out_load"
COMMAND = f"{PACKAGE}.runtime.held_out"
# Who may import each in the package. #922's run is in research/, which this does not sweep.
IMPORTERS = {LIST_READER: {STEP, COMMAND}, STEP: {COMMAND}, COMMAND: set()}
# What a module would write to read the list or the records without an import.
NAMES = ("held_out", "held-out")


def _docstrings(tree: ast.Module) -> set[int]:
    """The id of each docstring, which may name the step without reaching it."""
    held = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    return {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, held) and node.body and isinstance(node.body[0], ast.Expr)
    }


def breaches(root: Path) -> Iterator[str]:
    """Each module that imports the step or the list, or names either in its text, and may not."""
    checker = _Checker(root)
    for module in checker.modules.values():
        skipped = _docstrings(module.tree)
        for node in ast.walk(module.tree):
            if isinstance(node, ast.Import | ast.ImportFrom):
                reached, _ = checker._targets(module, node)
                for target, allowed in IMPORTERS.items():
                    if target in reached and module.name not in allowed:
                        yield f"{module.name} imports {target}"
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in skipped
                and any(name in node.value for name in NAMES)
                and module.name not in IMPORTERS
            ):
                yield f"{module.name} names {node.value}"


def test_10_only_the_command_reaches_the_step_and_no_worker_waits_on_the_store() -> None:
    assert list(breaches(SRC)) == []


@pytest.mark.parametrize(
    ("planted", "caught"),
    [
        ("from .held_out_load import load\n", f"imports {STEP}"),
        ("from . import held_out_load\n", f"imports {STEP}"),
        ("from ithildinruntime.runtime import held_out_load as x\n", f"imports {STEP}"),
        ("import ithildinruntime.runtime.held_out_load\n", f"imports {STEP}"),
        ("def f():\n    from .held_out import main\n", f"imports {COMMAND}"),
        ("from ..data.held_out import load_held_out\n", f"imports {LIST_READER}"),
        ("from ithildinruntime.data import held_out\n", f"imports {LIST_READER}"),
        ('LIST = "held_out.toml"\n', "names held_out.toml"),
        ('KEY = f"ithildin-runtime/held-out/loads/{1}"\n', "names ithildin-runtime/held-out/"),
    ],
)
def test_10_a_planted_breach_of_each_kind_is_caught(
    tmp_path: Path, planted: str, caught: str
) -> None:
    root = tmp_path / PACKAGE
    for name in ("", "runtime", "data"):
        (root / name).mkdir(exist_ok=True)
        (root / name / "__init__.py").write_text("")
    for name in ("runtime/held_out", "runtime/held_out_load", "data/held_out"):
        (root / f"{name}.py").write_text("def main(): ...\ndef load(): ...\nload_held_out = 1\n")
    worker = root / "runtime" / "a_worker.py"
    worker.write_text('"""Beside held_out_load."""\n')
    assert list(breaches(root)) == []
    worker.write_text(planted)
    found = list(breaches(root))
    assert len(found) >= 1 and all(f.startswith(f"{PACKAGE}.runtime.a_worker") for f in found)
    assert any(caught in f for f in found)


def test_no_label_calls_a_result_out_of_sample() -> None:
    label = step.label_of([InstrumentId("SPY")], FIRST, LAST, load_held_out(), ())
    assert str(label) == (
        "no earlier read is recorded\n"
        "A read that is neither stored nor listed is unknown.\n"
        "A count of loads is not a count of runs, because one load can feed many."
    )
