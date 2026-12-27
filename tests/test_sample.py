"""Whether a registered sample is open, which keeps or drops the promotion's wait, for #693.

The promotion to paper waits for shadow to be healthy on a digest only while paper has a
registered sample open, and holds each new release while it does. These hold when a sample counts
as open, for #910. They also fail where code, or the path of a tracked file outside the tests and
the docs, names a registration while `sample_open` answers without reading a store, so the hold
cannot be left off.
"""

from __future__ import annotations

import ast
import re
import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest

from ithildinruntime.adapters import FolderStore
from ithildinruntime.core import (
    SAMPLE_FORMAT,
    SampleEnded,
    SampleOpened,
    StoreError,
    encode,
    sample_ended_key,
    sample_opened_key,
    sha256_of,
)
from ithildinruntime.runtime import sample

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "ithildinruntime"
SAMPLE = PACKAGE / "runtime" / "sample.py"
# Every folder of Python code but the tests and the docs' figures: the package, the scripts
# that drive it, the host's own code and the checks CI runs on a plan.
CODE = (PACKAGE, ROOT / "scripts", ROOT / "host", ROOT / "infra" / "ci")
# A name that speaks of a registration, a registered sample or a sample that opened, in any
# case, such as `Registration`, `register_sample` or `SAMPLE_OPENED`. `sample_open` itself,
# the one place that asks, does not match, and neither does a container registry.
NAMED = re.compile(
    r"registration|registered|registers\b|register_?sample|sample[_-]?opened"
    r"|samples[_-]?open|sample[_-]?is[_-]?open|sample[_-]?open(s|ing)|open(ed)?[_-]?sample",
    re.IGNORECASE,
)
# Tracked files that may speak of registrations in prose or in tests.
PROSE = ("docs/", "tests/")


def _names(tree: ast.AST) -> list[tuple[int, str]]:
    """Every class, function, argument, keyword, attribute and assigned name, with its line."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            found.append((node.lineno, node.name))
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            found.append((node.lineno, node.id))
        elif isinstance(node, ast.Attribute):
            found.append((node.lineno, node.attr))
        elif isinstance(node, ast.arg):
            found.append((node.lineno, node.arg))
        elif isinstance(node, ast.keyword) and node.arg is not None:
            found.append((node.lineno, node.arg))
        elif isinstance(node, ast.alias):
            found.append((node.lineno, node.asname or node.name))
    return found


def _keys(tree: ast.AST) -> list[tuple[int, str]]:
    """Every string with no space in it, such as a key, a folder or an entry's name.

    A sentence or a docstring holds spaces, so prose about a registration is left out.
    """
    return [
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and not re.search(r"\s", node.value)
    ]


def registration_code(roots: tuple[Path, ...], skip: Path) -> list[str]:
    """Each module under `roots`, but `skip`, whose name, names or keys speak of a registration."""
    places = []
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            if path == skip:
                continue
            where = path.relative_to(root.parent)
            if NAMED.search(path.stem):
                places.append(f"{where}: the module's name")
            tree = ast.parse(path.read_text(encoding="utf-8"))
            found = [*_names(tree), *_keys(tree)]
            places += [f"{where}:{line}: {name!r}" for line, name in found if NAMED.search(name)]
    return places


def registration_files(tracked: list[str]) -> list[str]:
    """Each tracked path outside docs and tests that speaks of a registration."""
    return [path for path in tracked if not path.startswith(PROSE) and NAMED.search(path)]


def wait_left_off(found: list[str], module: ModuleType, path: Path) -> list[str]:
    """What `found` shows while `sample_open` still answers that no sample can be open.

    `sample_open` still answers so while the module keeps `NO_REGISTRATION`, or while the
    function answers a constant on every path. Once neither holds, it reads registrations,
    and nothing found matters here.
    """
    if hasattr(module, "NO_REGISTRATION") or answers_without_reading(path):
        return found
    return []


def answers_without_reading(path: Path) -> bool:
    """Whether `sample_open` in `path` answers a constant on every path, reading nothing."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    (function,) = [
        n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "sample_open"
    ]
    returns = [n for n in ast.walk(function) if isinstance(n, ast.Return)]
    return all(isinstance(r.value, ast.Constant) for r in returns)


ACCOUNT = "paper1"
NAME = "chan-1"
AT = datetime(2027, 1, 4, 13, 0, tzinfo=UTC)
SHA = "a" * 64
OPENED = SampleOpened(SAMPLE_FORMAT, ACCOUNT, NAME, SHA, AT, "arn:aws:sts::1:assumed-role/a/b")
ENDED = SampleEnded(SAMPLE_FORMAT, ACCOUNT, NAME, SHA, 40, 90, AT)
OPENED_KEY, ENDED_KEY = sample_opened_key(ACCOUNT, NAME), sample_ended_key(ACCOUNT, NAME)


def _put(store: FolderStore, key: str, record: object) -> None:
    data = record if isinstance(record, bytes) else encode(record)
    store.create(key, data, sha256_of(data))


def test_an_account_with_no_sample_has_none_open(tmp_path: Path) -> None:
    store = FolderStore(tmp_path)
    _put(store, "accounts/paper1/caps.json", b"{}")
    # Another account's sample is not this one's.
    _put(store, sample_opened_key("paper2", NAME), OPENED)
    assert sample.open_samples(store, ACCOUNT) == ()
    assert sample.sample_open(store, ACCOUNT) is False


def test_3_an_opening_alone_is_open_and_one_with_its_end_is_closed(tmp_path: Path) -> None:
    store = FolderStore(tmp_path)
    _put(store, OPENED_KEY, OPENED)
    assert sample.sample_open(store, ACCOUNT)
    (one,) = sample.open_samples(store, ACCOUNT)
    assert one == sample.OpenSample(NAME, "it has opened and has not ended")
    _put(store, ENDED_KEY, ENDED)
    assert sample.open_samples(store, ACCOUNT) == ()
    # The next registration's opening is read on its own.
    _put(store, sample_opened_key(ACCOUNT, "chan-2"), replace(OPENED, registration="chan-2"))
    assert [one.registration for one in sample.open_samples(store, ACCOUNT)] == ["chan-2"]


@pytest.mark.parametrize(
    ("opened", "ended", "why", "unread"),
    [
        # The opening is stored first and no role may delete it, so its record was lost.
        (None, ENDED, "its end is stored and its opening is not", True),
        (b"{", None, "its opening could not be read: it is not one this release reads", True),
        (b"{", ENDED, "its opening could not be read: it is not one this release reads", True),
        (replace(OPENED, format=2), ENDED, "its opening is another sample's", True),
        (replace(OPENED, account="paper2"), ENDED, "its opening is another sample's", True),
        (replace(OPENED, registration="chan-2"), ENDED, "its opening is another sample's", True),
        (OPENED, b"", "its end could not be read: it is not one this release reads", True),
        (OPENED, replace(ENDED, format=2), "its end is another sample's", True),
        (OPENED, replace(ENDED, account="paper2"), "its end is another sample's", True),
        (OPENED, replace(ENDED, registration="chan-2"), "its end is another sample's", True),
        (OPENED, replace(ENDED, registration_sha256="b" * 64), "its end is another", True),
        (OPENED, replace(ENDED, opened=0), "its end names no journal entry", True),
        (OPENED, replace(ENDED, entry=40), "its end names no journal entry", True),
    ],
)
def test_3_each_half_written_or_unreadable_state_is_open(
    tmp_path: Path, opened: object, ended: object, why: str, unread: bool
) -> None:
    store = FolderStore(tmp_path)
    if opened is not None:
        _put(store, OPENED_KEY, opened)
    if ended is not None:
        _put(store, ENDED_KEY, ended)
    (one,) = sample.open_samples(store, ACCOUNT)
    assert one.registration == NAME and one.unread is unread
    assert one.why.startswith(why), one.why
    # The promotion job prints this in a public log.
    assert "assumed-role" not in str(one) and len(one.why) < 90
    assert sample.sample_open(store, ACCOUNT)


@pytest.mark.parametrize("key", ["chan-1/notes.json", "chan-1/opened.json/x", "Chan/opened.json"])
def test_3_a_key_this_release_does_not_know_is_open(tmp_path: Path, key: str) -> None:
    store = FolderStore(tmp_path)
    _put(store, f"accounts/paper1/samples/{key}", OPENED)
    (one,) = sample.open_samples(store, ACCOUNT)
    # A folder that is no registration's could hold any text, so its name is never kept.
    assert one.unread and one.registration == ("chan-1" if key.startswith("chan-1/") else "")
    assert "Chan" not in str(one)


@pytest.mark.parametrize("fails", ["list", OPENED_KEY, ENDED_KEY])
def test_3_a_read_the_store_refuses_is_open(tmp_path: Path, fails: str) -> None:
    class Refusing(FolderStore):
        def list(self, prefix: str, after: str | None):
            if fails == "list":
                raise StoreError(prefix, "403 AccessDenied")
            return super().list(prefix, after)

        def get(self, key: str) -> bytes:
            if key == fails:
                raise StoreError(key, "403 AccessDenied")
            return super().get(key)

    _put(FolderStore(tmp_path), OPENED_KEY, OPENED)
    _put(FolderStore(tmp_path), ENDED_KEY, ENDED)
    (one,) = sample.open_samples(Refusing(tmp_path), ACCOUNT)
    assert one.unread and "403 AccessDenied" in one.why
    assert one.registration == ("" if fails == "list" else NAME)


def test_a_registration_in_code_needs_sample_open_to_read_it() -> None:
    """Fails where a registration exists in code while `sample_open` answers a constant."""
    tracked = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout.splitlines()
    found = registration_code(CODE, SAMPLE) + registration_files(tracked)
    assert wait_left_off(found, sample, SAMPLE) == [], (
        "code names a registration while runtime/sample.py's sample_open still answers "
        "that no sample can be open, so the promotion to paper would not wait for a "
        "healthy shadow during a sample. Make sample_open read the registrations, count "
        "one it cannot read as open, and delete NO_REGISTRATION:\n" + "\n".join(found)
    )


def test_the_scan_finds_a_registration_in_code(tmp_path: Path) -> None:
    """The scan above sees each way #41's code could first name a registration."""
    # The real scan reads every folder of code, the scripts included, where a command could
    # open a sample.
    assert CODE == (PACKAGE, ROOT / "scripts", ROOT / "host", ROOT / "infra" / "ci")
    package = tmp_path / "ithildinruntime"
    scripts = tmp_path / "scripts"
    host = tmp_path / "host"
    for root in (package, scripts, host):
        root.mkdir()
    roots = (package, scripts, host)
    skip = package / "sample.py"
    skip.write_text("NO_REGISTRATION = 'x'\n", encoding="utf-8")
    (scripts / "promote.py").write_text(
        "def run(sample_open):\n    print('no registered sample is open')\n", encoding="utf-8"
    )
    (package / "clients.py").write_text(
        "REGISTRY = 'registry:3'\ndef register_component(name):\n    return name\n"
        "atexit.register(print)\n",
        encoding="utf-8",
    )
    assert registration_code(roots, skip) == []
    for source in (
        "class Registration:\n    pass\n",
        "class RegisteredSample:\n    pass\n",
        "def registration_key(account):\n    return account\n",
        "def read(registration):\n    return registration\n",
        "KEY = 'accounts/{}/registrations/'\n",
        "KEY = 'registration.json'\n",
        "from x import Registration\n",
        "SAMPLE_OPENED = 'sample-opened'\n",
        "ENTRY = {'kind': 'sample-opened'}\n",
        "read(store, registered=True)\n",
        "journal.registrations.read()\n",
        "def open_sample(account):\n    return account\n",
        "def samples_open(account):\n    return account\n",
        "def sample_is_open(account):\n    return account\n",
        "SAMPLE_OPENS = 'opens'\n",
        "def sample_opening(account):\n    return account\n",
        "def registers(account):\n    return account\n",
    ):
        for root in roots:
            (root / "core.py").write_text(source, encoding="utf-8")
            assert registration_code(roots, skip), (root.name, source)
            (root / "core.py").unlink()
    (scripts / "register_sample.py").write_text("print('done')\n", encoding="utf-8")
    assert registration_code(roots, skip) == ["scripts/register_sample.py: the module's name"]
    (scripts / "register_sample.py").unlink()
    # Prose about a registration, in a docstring or a sentence, is not code that names one.
    (package / "core.py").write_text(
        '"""No registration exists yet."""\nWHY = "no strategy has a registration"\n',
        encoding="utf-8",
    )
    assert registration_code(roots, skip) == []


def test_the_files_scan_finds_a_registration_outside_prose() -> None:
    assert registration_files(["registrations/paper1.json", "infra/registration.tf"]) == [
        "registrations/paper1.json", "infra/registration.tf",
    ]  # fmt: skip
    assert registration_files(["docs/registration.md", "tests/test_registration.py"]) == []


def test_what_is_found_matters_only_while_sample_open_answers_a_constant(
    tmp_path: Path,
) -> None:
    found = ["core.py:1: 'Registration'"]
    constant = tmp_path / "constant.py"
    constant.write_text("def sample_open(store, account):\n    return False\n", encoding="utf-8")
    reads = tmp_path / "reads.py"
    reads.write_text(
        "def sample_open(store, account):\n    return bool(store.list(account))\n",
        encoding="utf-8",
    )
    kept, gone = ModuleType("kept"), ModuleType("gone")
    kept.NO_REGISTRATION = "x"  # type: ignore[attr-defined]
    assert wait_left_off(found, kept, reads) == found
    assert wait_left_off(found, gone, constant) == found
    assert wait_left_off(found, kept, constant) == found
    assert wait_left_off(found, gone, reads) == []


def test_the_job_asks_the_function_sample_open_answers_from(monkeypatch) -> None:
    # The promotion job calls `open_samples`, so a hold left off there would leave this off too.
    for found in ((), (sample.OpenSample(NAME, "it has opened"),)):
        monkeypatch.setattr(sample, "open_samples", lambda store, account, found=found: found)
        assert sample.sample_open(FolderStore(ROOT), ACCOUNT) is bool(found)


def test_the_constant_answer_is_seen(tmp_path: Path) -> None:
    """The check sees `sample_open` answer a constant, and sees one that reads."""
    assert not answers_without_reading(SAMPLE)
    constant = tmp_path / "constant.py"
    constant.write_text("def sample_open(store, account):\n    return False\n", encoding="utf-8")
    assert answers_without_reading(constant)
    reads = tmp_path / "sample.py"
    reads.write_text(
        "def sample_open(store, account):\n"
        "    if store is None:\n        return True\n"
        "    return bool(store.list(account, None))\n",
        encoding="utf-8",
    )
    assert not answers_without_reading(reads)
