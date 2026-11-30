"""The replication's cache misses on a change to what builds it, and trusts no bad file, for #289.

A key that leaves out an input lets a stale result hide a bug, so each case here
changes one input in a copy of the checkout and asks for a new key. A module the
fixtures never import is the one change that keeps the key, which is what lets a
change to execution reuse the cached run.
"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import pytest

from tests.core_samples import sample
from tests.support import replication_cache as cache


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A copy of the files the key reads, at the paths it reads them from, and one it does not."""
    made = tmp_path / "checkout"
    empty = tmp_path / "no-vintages"
    empty.mkdir()
    unused = Path("src/ithildinruntime/execution/order_path.py")
    for path in [*cache.inputs(cache.CHECKOUT, empty), cache.CHECKOUT / unused]:
        to = made / path.relative_to(cache.CHECKOUT)
        to.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(path, to)
    return made


@pytest.fixture
def vintages(tmp_path: Path) -> Path:
    made = tmp_path / "vintages"
    made.mkdir()
    (made / "gld.csv").write_bytes(b"date,close\n2006-05-24,65.0\n")
    (made / "uso.csv").write_bytes(b"date,close\n2006-05-24,75.0\n")
    return made


def flip(path: Path, at: int = 0) -> None:
    data = bytearray(path.read_bytes())
    data[at] ^= 1
    path.write_bytes(bytes(data))


def add_line(path: Path) -> None:
    path.write_text(path.read_text(encoding="utf-8") + "\nCHANGED = 1\n", encoding="utf-8")


def test_the_copy_keys_as_the_checkout_does(checkout: Path, vintages: Path) -> None:
    """Every input lives under the copy, so the cases below change only what they name."""
    assert cache.key(checkout, vintages) == cache.key(cache.CHECKOUT, vintages)


@pytest.mark.parametrize(
    "where",
    [
        # The building code itself, and the model it runs.
        "tests/support/replication.py",
        "src/ithildinruntime/alpha/__init__.py",
        # Reached only through an import inside a package's `__init__.py`.
        "src/ithildinruntime/core/codec.py",
        # The fixtures that build the lake, and a helper they import.
        "tests/conftest.py",
        "tests/support/lake.py",
        # Imported for its clock alone, by tests/support/replication.py.
        "tests/test_data_source.py",
        # The cache's own code.
        "tests/support/replication_cache.py",
    ],
)
def test_a_line_of_building_code_misses(checkout: Path, vintages: Path, where: str) -> None:
    before = cache.key(checkout, vintages)
    add_line(checkout / where)
    assert cache.key(checkout, vintages) != before


@pytest.mark.parametrize(
    "where",
    [
        "src/ithildinruntime/core/sessions-xnys.csv",
        "src/ithildinruntime/strategies/chan_bollinger.toml",
        "src/ithildinruntime/data/splits.csv",
        cache.LOCK,
    ],
)
def test_one_byte_of_an_input_file_misses(checkout: Path, vintages: Path, where: str) -> None:
    before = cache.key(checkout, vintages)
    flip(checkout / where)
    assert cache.key(checkout, vintages) != before


@pytest.mark.parametrize("name", ["gld.csv", "uso.csv"])
def test_one_byte_of_a_vintage_misses(checkout: Path, vintages: Path, name: str) -> None:
    before = cache.key(checkout, vintages)
    flip(vintages / name, at=20)
    assert cache.key(checkout, vintages) != before


def test_a_new_file_in_the_package_misses(checkout: Path, vintages: Path) -> None:
    before = cache.key(checkout, vintages)
    (checkout / "src/ithildinruntime/data/added.csv").write_bytes(b"x\n")
    assert cache.key(checkout, vintages) != before


def test_a_module_the_fixtures_never_import_keeps_the_key(checkout: Path, vintages: Path) -> None:
    files = cache.imported(checkout)
    unused = checkout / "src/ithildinruntime/execution/order_path.py"
    assert unused not in files
    before = cache.key(checkout, vintages)
    add_line(unused)
    assert cache.key(checkout, vintages) == before


def test_the_import_walk_follows_every_form_of_import(checkout: Path) -> None:
    """Absolute, relative, `from a import b` naming a module, and an import inside a function.

    Importing `a.b.c` runs `a/__init__.py` and `a/b/__init__.py` first, so those count too.
    """
    support = checkout / "tests/support"
    (support / "walk_a.py").write_text(
        "from . import walk_b\nfrom .walk_c import name\n"
        "def later():\n    import tests.support.walk_d\n"
        "import tests.support.walk_pkg.inner\n",
        encoding="utf-8",
    )
    for name in "bcd":
        (support / f"walk_{name}.py").write_text("name = 1\n", encoding="utf-8")
    (support / "walk_pkg").mkdir()
    for name in ("__init__", "inner"):
        (support / "walk_pkg" / f"{name}.py").write_text("", encoding="utf-8")
    found = cache.imported(checkout, ("tests/support/walk_a.py",))
    assert {p.relative_to(checkout).as_posix() for p in found} == {
        "tests/__init__.py",
        "tests/support/__init__.py",
        "tests/support/walk_a.py",
        "tests/support/walk_b.py",
        "tests/support/walk_c.py",
        "tests/support/walk_d.py",
        "tests/support/walk_pkg/__init__.py",
        "tests/support/walk_pkg/inner.py",
    }


def test_another_python_misses(
    checkout: Path, vintages: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = cache.key(checkout, vintages)
    monkeypatch.setattr(cache.sys, "version", "3.99.0 (another build)")
    assert cache.key(checkout, vintages) != before


@pytest.fixture
def run() -> cache.Run:
    made = sample(cache.Run)
    return cache.Run("k" * 64, made.decisions)


def test_a_stored_run_reads_back_whole(tmp_path: Path, run: cache.Run) -> None:
    cache.store(tmp_path, run)
    assert cache.load(tmp_path, run.key) == run


def test_storing_removes_every_other_keys_file(tmp_path: Path, run: cache.Run) -> None:
    cache.store(tmp_path, cache.Run("a" * 64, run.decisions))
    cache.store(tmp_path, run)
    assert [p.name for p in tmp_path.iterdir()] == [f"{run.key}.json"]


def test_a_missing_file_reads_as_none(tmp_path: Path) -> None:
    assert cache.load(tmp_path, "k" * 64) is None
    assert cache.load(tmp_path / "absent", "k" * 64) is None


@pytest.mark.parametrize(
    "spoil",
    [
        pytest.param(lambda b: b[: len(b) // 2], id="cut short"),
        pytest.param(lambda b: b[:-2] + bytes([b[-2] ^ 1]) + b[-1:], id="a byte flipped"),
        pytest.param(lambda b: b"", id="empty"),
        pytest.param(lambda b: b"\xff\xfe" + b, id="no text"),
        pytest.param(lambda b: b.partition(b"\n")[2], id="no digest line"),
    ],
)
def test_a_spoiled_file_reads_as_none(tmp_path: Path, run: cache.Run, spoil) -> None:
    cache.store(tmp_path, run)
    path = tmp_path / f"{run.key}.json"
    path.write_bytes(spoil(path.read_bytes()))
    assert cache.load(tmp_path, run.key) is None


def test_a_file_written_for_another_key_reads_as_none(tmp_path: Path, run: cache.Run) -> None:
    """Its digest is whole, so only the key it holds tells it apart."""
    cache.store(tmp_path, run)
    (tmp_path / f"{run.key}.json").rename(tmp_path / f"{'b' * 64}.json")
    assert cache.load(tmp_path, "b" * 64) is None


def test_a_body_the_codec_refuses_reads_as_none(tmp_path: Path) -> None:
    body = b'{"decisions":[],"key":1}'
    (tmp_path / "k.json").write_bytes(hashlib.sha256(body).hexdigest().encode() + b"\n" + body)
    assert cache.load(tmp_path, "k") is None


def test_a_digit_changed_inside_a_decision_reads_as_none(tmp_path: Path, run: cache.Run) -> None:
    """The bytes still decode, under the same key, so only the digest line tells them apart."""
    cache.store(tmp_path, run)
    path = tmp_path / f"{run.key}.json"
    data = path.read_bytes()
    assert data.count(b'"direction":-1') >= 1
    path.write_bytes(data.replace(b'"direction":-1', b'"direction":1', 1))
    head, _, body = path.read_bytes().partition(b"\n")
    assert cache.decode(body, cache.Run).key == run.key
    assert cache.load(tmp_path, run.key) is None


def test_another_machine_misses(
    checkout: Path, vintages: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = cache.key(checkout, vintages)
    monkeypatch.setattr(cache.platform, "machine", lambda: "another")
    assert cache.key(checkout, vintages) != before


def test_another_operating_system_misses(
    checkout: Path, vintages: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = cache.key(checkout, vintages)
    monkeypatch.setattr(cache.sys, "platform", "another")
    assert cache.key(checkout, vintages) != before


class Provider:
    """pytest's `config.cache`, as far as `read_or_build` uses it."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def mkdir(self, name: str) -> Path:
        made = self.root / name
        made.mkdir(parents=True, exist_ok=True)
        return made


@pytest.fixture
def decisions(run: cache.Run) -> list[tuple]:
    return [(d.day, d.forecast, d.signals) for d in run.decisions]


def test_a_run_is_built_once_and_read_after(
    tmp_path: Path, vintages: Path, decisions: list[tuple]
) -> None:
    built = []

    def decide() -> list[tuple]:
        built.append(1)
        return decisions

    provider = Provider(tmp_path)
    first = cache.read_or_build(provider, vintages, decide)
    second = cache.read_or_build(provider, vintages, decide)
    assert len(built) == 1
    assert first == second
    assert first.key == cache.key(cache.CHECKOUT, vintages)
    assert [p.name for p in (tmp_path / "replication").iterdir()] == [f"{first.key}.json"]


def test_a_changed_input_builds_again(
    tmp_path: Path, vintages: Path, decisions: list[tuple]
) -> None:
    built = []

    def decide() -> list[tuple]:
        built.append(1)
        return decisions

    provider = Provider(tmp_path)
    cache.read_or_build(provider, vintages, decide)
    flip(vintages / "gld.csv", at=20)
    cache.read_or_build(provider, vintages, decide)
    assert len(built) == 2


def test_no_cache_provider_builds_every_time(vintages: Path, decisions: list[tuple]) -> None:
    built = []

    def decide() -> list[tuple]:
        built.append(1)
        return decisions

    cache.read_or_build(None, vintages, decide)
    cache.read_or_build(None, vintages, decide)
    assert len(built) == 2


def test_a_store_that_fails_warns_and_returns_the_run(
    tmp_path: Path, run: cache.Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(folder: Path, made: cache.Run) -> None:
        raise PermissionError("read-only")

    monkeypatch.setattr(cache, "store", refuse)
    with pytest.warns(UserWarning, match="was not stored"):
        assert cache.cached(tmp_path, run.key, lambda: run) == run


def test_a_build_under_another_key_is_refused(tmp_path: Path, run: cache.Run) -> None:
    with pytest.raises(ValueError, match="built a run for key"):
        cache.cached(tmp_path, "b" * 64, lambda: run)


def test_a_cache_folder_that_cannot_be_made_warns_and_builds(
    vintages: Path, decisions: list[tuple]
) -> None:
    class Refusing:
        def mkdir(self, name: str) -> Path:
            raise PermissionError("read-only")

    with pytest.warns(UserWarning, match="no folder"):
        run = cache.read_or_build(Refusing(), vintages, lambda: decisions)
    assert [(d.day, d.forecast, d.signals) for d in run.decisions] == decisions
