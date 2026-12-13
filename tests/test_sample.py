"""Whether a registered sample is open, which keeps or drops the promotion's wait, for #693.

The promotion to paper waits for shadow to be healthy on a digest only while paper has a
registered sample open. No registration exists until #41 builds one, so `sample_open` answers
false today. These hold that answer, and fail once Python code outside the tests and the docs,
or the path of any tracked file outside them, names a registration or a sample that opened while
`sample_open` still answers without reading one, so #41 cannot land with the wait left off.
"""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path
from types import ModuleType

from ithildinruntime.adapters import FolderStore
from ithildinruntime.core import sha256_of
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


def test_no_sample_is_open_while_no_registration_exists(tmp_path: Path) -> None:
    store = FolderStore(tmp_path)
    # Whatever the account's folder holds, nothing reads it yet.
    store.create("accounts/paper1/registrations/one.json", b"{}", sha256_of(b"{}"))
    assert sample.sample_open(store, "paper1") is False
    assert sample.NO_REGISTRATION.startswith("no sample can be open")


def test_a_registration_in_code_needs_sample_open_to_read_it() -> None:
    """Fails once a registration exists in code while `sample_open` still answers false.

    #41's build makes `sample_open` read the account's registrations, counting one it cannot
    read as open, and deletes `NO_REGISTRATION`. Until then no code may name a registration.
    """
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


def test_the_constant_answer_is_seen(tmp_path: Path) -> None:
    """The check sees `sample_open` answer a constant, and sees one that reads."""
    assert answers_without_reading(SAMPLE)
    reads = tmp_path / "sample.py"
    reads.write_text(
        "def sample_open(store, account):\n"
        "    if store is None:\n        return True\n"
        "    return bool(store.list(account, None))\n",
        encoding="utf-8",
    )
    assert not answers_without_reading(reads)
