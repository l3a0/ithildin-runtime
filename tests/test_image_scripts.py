"""The scripts the image's build runs, each shown to fail where it should, for #319.

`scripts/image_check.py` runs inside the runtime image and `scripts/wait_for_checks.py`
on a push to main, so neither runs on a developer's machine. Each case here replaces what
the script reads from the image or from GitHub with a stand-in, so a check that stopped
refusing would fail a case with no image and no network. `scripts/image_wheels.py`'s
reading of `uv.lock` and the commands it runs get the same treatment.
"""

from __future__ import annotations

import hashlib
import importlib.util
import re
import tomllib
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# -- image_check ----------------------------------------------------------------------


class _Entry:
    def __init__(self, name: str) -> None:
        self.name, self.group, self.loaded = name, "console_scripts", False

    def load(self) -> None:
        self.loaded = True


class _Runtime:
    def __init__(self, site: Path, entries: list[_Entry]) -> None:
        self.site, self.entry_points = site, entries

    def locate_file(self, path: str) -> Path:
        return self.site / path


@pytest.fixture
def image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A stand-in image that passes every check, and the module to break it with."""
    check = _script("image_check")
    venv = tmp_path / "venv"
    site = venv / "lib" / "site-packages"
    expected = tmp_path / "expected"
    for root in (site / "ithildinruntime", expected):
        (root / "data").mkdir(parents=True)
        (root / "__init__.py").write_text("", encoding="utf-8")
        (root / "data" / "splits.csv").write_text("symbol,ratio\n", encoding="utf-8")
    (site / "ithildinruntime" / "__pycache__").mkdir()
    (site / "ithildinruntime" / "__pycache__" / "x.pyc").write_bytes(b"\0")
    entries = [_Entry("ithildin-data"), _Entry("ithildin-supervisor")]
    monkeypatch.setattr(check, "VENV", venv)
    monkeypatch.setattr(check, "_version", lambda: "3.12.16")
    monkeypatch.setattr(check, "_uid", lambda: 65534)
    monkeypatch.setattr(check, "_runtime", lambda: _Runtime(site, entries))
    commands = {e.name for e in entries}
    monkeypatch.setattr(
        check, "_which", lambda name: str(venv / "bin" / name) if name in commands else None
    )
    monkeypatch.setattr(check, "_importable", lambda name: False)
    monkeypatch.setattr(check, "_journalctl", lambda: "systemd 255 (255.4-1ubuntu8.12)\n")
    return check, site, expected, entries


def test_a_good_image_passes_and_loads_every_command(image) -> None:
    check, _, expected, entries = image
    assert check.problems("3.12.16\n", expected) == []
    assert all(e.loaded for e in entries)
    assert check.main(["3.12.16", str(expected)]) == 0


@pytest.mark.parametrize(
    ("defect", "said"),
    [
        (lambda c, s, e, m: m.setattr(c, "_version", lambda: "3.12.15"), "Python 3.12.15"),
        (lambda c, s, e, m: m.setattr(c, "_uid", lambda: 0), "is root"),
        (lambda c, s, e, m: m.setattr(c, "VENV", s.parent / "elsewhere"), "outside"),
        (lambda c, s, e, m: (s / "ithildinruntime" / "data" / "splits.csv").unlink(), "differs"),
        (lambda c, s, e, m: (e / "data" / "splits.csv").write_text("x", "utf-8"), "differs"),
        (
            lambda c, s, e, m: (s / "ithildinruntime" / "extra.py").write_text("", "utf-8"),
            "differs",
        ),
        (lambda c, s, e, m: m.setattr(c, "_which", lambda name: None), "not on PATH"),
        (lambda c, s, e, m: m.setattr(c, "_importable", lambda name: name == "pytest"), "pytest"),
        (lambda c, s, e, m: m.setattr(c, "_journalctl", lambda: "systemd 254 (254)\n"), "systemd"),
        (lambda c, s, e, m: m.setattr(c, "_journalctl", lambda: "journalctl 255\n"), "systemd"),
    ],
)
def test_each_defect_fails_the_image(image, monkeypatch, defect, said) -> None:
    check, site, expected, _ = image
    defect(check, site, expected, monkeypatch)
    found = check.problems("3.12.16", expected)
    assert any(said in problem for problem in found), found
    assert check.main(["3.12.16", str(expected)]) == 1


def test_a_tool_on_path_or_an_empty_comparison_fails_the_image(image, monkeypatch) -> None:
    check, site, expected, _ = image
    which = check._which
    monkeypatch.setattr(
        check, "_which", lambda name: "/usr/bin/git" if name == "git" else which(name)
    )
    assert check.problems("3.12.16", expected) == ["git is on PATH: /usr/bin/git"]
    monkeypatch.setattr(check, "_which", which)
    assert "holds no file" in check.problems("3.12.16", site / "nothing")[0]


def test_a_wheel_with_no_command_fails_the_image(image, monkeypatch) -> None:
    check, site, expected, _ = image
    monkeypatch.setattr(check, "_runtime", lambda: _Runtime(site, []))
    assert check.problems("3.12.16", expected) == ["the runtime's wheel declares no command"]


# -- wait_for_checks ------------------------------------------------------------------


def _run(name: str, status: str = "completed", conclusion: str | None = "success", at="1"):
    return {"name": name, "status": status, "conclusion": conclusion, "started_at": at}


def test_the_checks_pass_only_once_every_named_check_succeeded() -> None:
    wait = _script("wait_for_checks")
    named = ["test", "docs"]
    assert wait.verdict(
        [_run("test"), _run("docs"), _run("other", conclusion="failure")], named
    ) == (
        "pass",
        [],
    )
    assert wait.verdict([_run("test")], named) == ("wait", ["docs"])
    assert wait.verdict([_run("test"), _run("docs", "in_progress", None, None)], named) == (
        "wait",
        ["docs"],
    )
    state, lines = wait.verdict([_run("test", conclusion="skipped"), _run("docs")], named)
    assert state == "fail" and lines[0].startswith("test concluded skipped")
    # A failure decides at once, while another check still runs.
    state, _ = wait.verdict([_run("test", conclusion="failure")], named)
    assert state == "fail"


def test_a_rerun_that_passed_replaces_the_run_that_failed() -> None:
    wait = _script("wait_for_checks")
    runs = [_run("test", conclusion="failure", at="1"), _run("test", at="2"), _run("docs")]
    assert wait.verdict(runs, ["test", "docs"]) == ("pass", [])
    runs = [_run("test", at="2"), _run("test", conclusion="failure", at="3"), _run("docs")]
    assert wait.verdict(runs, ["test", "docs"])[0] == "fail"


def test_naming_no_check_fails() -> None:
    assert _script("wait_for_checks").main(["l3a0/ithildin-runtime", "0" * 40]) == 1


# -- image_wheels ---------------------------------------------------------------------


def test_a_git_source_must_name_its_commit_and_keeps_no_query() -> None:
    wheels = _script("image_wheels")
    editable = {"name": "ithildinruntime", "source": {"editable": "."}}
    good = {
        "name": "marketlake",
        "source": {"git": "https://github.com/l3a0/marketlake?rev=main#" + "a" * 40},
    }
    assert wheels.sources({"package": [editable, good]}) == (
        "ithildinruntime",
        {"marketlake": ("https://github.com/l3a0/marketlake", "a" * 40)},
    )
    bad = {"name": "marketlake", "source": {"git": "https://github.com/l3a0/marketlake?rev=main"}}
    with pytest.raises(ValueError, match="names no commit"):
        wheels.sources({"package": [editable, bad]})


def test_every_wheel_is_built_with_the_backend_pinned_by_hash(tmp_path: Path) -> None:
    wheels = _script("image_wheels")
    command = wheels.build_command(tmp_path / "src", tmp_path / "out")
    at = command.index("--build-constraints")
    assert Path(command[at + 1]) == ROOT / "scripts" / "image_build_constraints.txt"
    assert "--require-hashes" in command and command[:3] == ["uv", "build", "--wheel"]
    text = (ROOT / "scripts" / "image_build_constraints.txt").read_text(encoding="utf-8")
    pins = re.findall(r"^([a-z0-9-]+)==\S+ \\$", text, flags=re.MULTILINE)
    assert "hatchling" in pins
    blocks = [b for b in re.split(r"\n(?=[a-z])", text) if not b.startswith("#")]
    assert len(blocks) == len(pins)
    assert all("--hash=sha256:" in block for block in blocks)


def test_the_runtime_list_leaves_the_dev_group_out(tmp_path: Path, monkeypatch) -> None:
    wheels = _script("image_wheels")
    exports = []

    def export(*flags: str) -> str:
        exports.append(flags)
        return "boto3==1.0 \\\n    --hash=sha256:aa\n"

    def build(source: Path, out: Path) -> Path:
        made = out / f"{source.name}-0.0.0-py3-none-any.whl"
        made.write_bytes(source.name.encode())
        return made

    monkeypatch.setattr(wheels, "_export", export)
    monkeypatch.setattr(wheels, "_build", build)
    monkeypatch.setattr(wheels, "_fetch", lambda url, commit, into: into)
    assert wheels.main([str(tmp_path)]) == 0
    assert exports == [("--no-dev",), ()]
    runtime = (tmp_path / "requirements.txt").read_text(encoding="utf-8")
    digest = hashlib.sha256(ROOT.name.encode()).hexdigest()
    assert runtime.endswith(f"--hash=sha256:{digest}\n")
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    assert len(list(tmp_path.glob("*.whl"))) == 1 + len(wheels.sources(lock)[1])
