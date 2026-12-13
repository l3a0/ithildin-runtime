"""Whether a registered sample is open, which keeps or drops the promotion's wait, for #693.

The promotion to paper waits for shadow to be healthy on a digest only while paper has a
registered sample open. No registration exists until #41 builds one, so `sample_open` answers
false today. These hold that answer, and fail once code under `src/` names a registration while
`sample_open` still answers without reading one, so #41 cannot land with the wait left off.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from ithildinruntime.adapters import FolderStore
from ithildinruntime.core import sha256_of
from ithildinruntime.runtime import sample

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "ithildinruntime"
SAMPLE = PACKAGE / "runtime" / "sample.py"
# A name that speaks of a registration or a registered sample, in any case.
NAMED = re.compile(r"regist", re.IGNORECASE)
# A string that reads as a key or a folder named after registrations, such as
# "accounts/paper1/registrations/" or "registration.json".
KEYED = re.compile(r"(^|/)[A-Za-z_]*regist[A-Za-z_]*(/|\.json)", re.IGNORECASE)


def _names(tree: ast.AST) -> list[tuple[int, str]]:
    """Every class, function, argument and assigned name in a module, with its line."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            found.append((node.lineno, node.name))
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            found.append((node.lineno, node.id))
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            found.append((node.lineno, node.attr))
        elif isinstance(node, ast.arg):
            found.append((node.lineno, node.arg))
        elif isinstance(node, ast.alias):
            found.append((node.lineno, node.asname or node.name))
    return found


def registration_code(package: Path, skip: Path) -> list[str]:
    """Each place under `package`, but `skip`, whose code names a registration."""
    places = []
    for path in sorted(package.rglob("*.py")):
        if path == skip:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        where = path.relative_to(package.parent)
        places += [f"{where}:{line}: {name}" for line, name in _names(tree) if NAMED.search(name)]
        places += [
            f"{where}:{node.lineno}: {node.value!r}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and KEYED.search(node.value)
        ]
    return places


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
    found = registration_code(PACKAGE, SAMPLE)
    if hasattr(sample, "NO_REGISTRATION") or answers_without_reading(SAMPLE):
        assert found == [], (
            "code names a registration while runtime/sample.py's sample_open still answers "
            "that no sample can be open, so the promotion to paper would not wait for a "
            "healthy shadow during a sample. Make sample_open read the registrations, count "
            "one it cannot read as open, and delete NO_REGISTRATION:\n" + "\n".join(found)
        )


def test_the_scan_finds_a_registration_in_code(tmp_path: Path) -> None:
    """The scan above sees each way #41's code could first name a registration."""
    package = tmp_path / "ithildinruntime"
    package.mkdir()
    skip = package / "sample.py"
    skip.write_text("NO_REGISTRATION = 'x'\n", encoding="utf-8")
    assert registration_code(package, skip) == []
    for source in (
        "class Registration:\n    pass\n",
        "class RegisteredSample:\n    pass\n",
        "def registration_key(account):\n    return account\n",
        "def read(registration):\n    return registration\n",
        "KEY = 'accounts/{}/registrations/'\n",
        "KEY = 'registration.json'\n",
        "from x import Registration\n",
    ):
        (package / "core.py").write_text(source, encoding="utf-8")
        assert registration_code(package, skip), source
    # Prose about a registration, in a docstring or a sentence, is not code that names one.
    (package / "core.py").write_text(
        '"""No registration exists yet."""\nWHY = "no strategy has a registration"\n',
        encoding="utf-8",
    )
    assert registration_code(package, skip) == []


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
