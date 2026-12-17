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
import os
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
    monkeypatch.setattr(check, "_os_release", lambda: _os_release("26.04"))
    monkeypatch.setattr(check, "_journalctl", lambda: "systemd 259 (259.9-0ubuntu0.1)\n")
    layer = tmp_path / "layer"
    (layer / "systemd").mkdir(parents=True)
    layer.chmod(0o755)
    (layer / "systemd").chmod(0o755)
    for name, text in _LAYER.items():
        (layer / name).write_text(text, encoding="utf-8")
        (layer / name).chmod(0o644)
    monkeypatch.setattr(check, "LAYER", layer)
    monkeypatch.setattr(check, "LAYER_OWNER", (os.getuid(), os.getgid()))
    monkeypatch.setattr(check, "_release_files", lambda: dict(_LAYER))
    return check, site, expected, entries


# A stand-in for what the package writes as the release's layer.
_LAYER = {"layer.toml": "version = 1\n", "systemd/ithildin-supervisor.service": "[Unit]\n"}


def test_the_image_check_compares_the_layer_with_what_the_package_writes() -> None:
    """The real comparison reads runtime/units.py's own release_files, not a copy of them."""
    from ithildinruntime.runtime import units

    check = _script("image_check")
    assert check._release_files() == units.release_files()
    assert str(check.LAYER) == units.LAYER
    assert check.LAYER_OWNER == (0, 0)


def _linked_layer(check, layer: Path) -> None:
    """The layer's folder is a link to a good copy, which the check refuses."""
    real = layer.parent / "real-layer"
    layer.rename(real)
    layer.symlink_to(real)


@pytest.mark.parametrize(
    ("defect", "said"),
    [
        (lambda c, layer: (layer / "layer.toml").write_text("version = 2\n"), "differs"),
        (lambda c, layer: (layer / "layer.toml").unlink(), "differs"),
        (lambda c, layer: (layer / "extra").write_text(""), "differs"),
        (lambda c, layer: (layer / "layer.toml").chmod(0o666), "not root's alone"),
        (lambda c, layer: (layer / "systemd").chmod(0o777), "not root's alone"),
        (
            lambda c, layer: (layer / "systemd" / "x.service").symlink_to("/etc/passwd"),
            "not a regular file",
        ),
        (lambda c, layer: setattr(c, "LAYER_OWNER", (0, 0)), "not root's alone"),
        (lambda c, layer: (layer / "layer.toml").chmod(0o664), "not root's alone"),
        (
            lambda c, layer: setattr(c, "LAYER_OWNER", (os.getuid(), os.getgid() + 1)),
            "not root's alone",
        ),
        (_linked_layer, "no release layer"),
        (lambda c, layer: setattr(c, "LAYER", layer / "missing"), "no release layer"),
    ],
)
def test_a_release_layer_the_package_did_not_write_fails_the_image(image, defect, said) -> None:
    check, _, expected, _ = image
    defect(check, check.LAYER)
    found = check.problems("3.12.16", "26.04", expected)
    assert found and all(said in line or "differs" in line for line in found)
    assert any(said in line for line in found)


def _os_release(version: str) -> str:
    """An /etc/os-release of Ubuntu's form, naming `version`."""
    return (
        'PRETTY_NAME="Ubuntu"\nNAME="Ubuntu"\n'
        f'VERSION_ID="{version}"\nVERSION="{version} LTS"\nID=ubuntu\n'
    )


def test_a_good_image_passes_and_loads_every_command(image) -> None:
    check, _, expected, entries = image
    assert check.problems("3.12.16\n", "26.04\n", expected) == []
    assert all(e.loaded for e in entries)
    assert check.main(["3.12.16", "26.04", str(expected)]) == 0


@pytest.mark.parametrize(
    ("defect", "said"),
    [
        (lambda c, s, e, m: m.setattr(c, "_version", lambda: "3.12.15"), "Python 3.12.15"),
        (lambda c, s, e, m: m.setattr(c, "_uid", lambda: 0), "is root"),
        (lambda c, s, e, m: m.setattr(c, "VENV", s.parent / "elsewhere"), "outside"),
        (lambda c, s, e, m: (s / "ithildinruntime" / "data" / "splits.csv").unlink(), "differs"),
        (
            lambda c, s, e, m: (e / "data" / "splits.csv").write_text("symbol,ratiX\n", "utf-8"),
            "differs",
        ),
        (
            lambda c, s, e, m: (s / "ithildinruntime" / "extra.py").write_text("", "utf-8"),
            "differs",
        ),
        (lambda c, s, e, m: m.setattr(c, "_which", lambda name: None), "not on PATH"),
        (
            lambda c, s, e, m: m.setattr(c, "_which", lambda name: f"/usr/local/bin/{name}"),
            "not on PATH",
        ),
        (lambda c, s, e, m: m.setattr(c, "_journalctl", lambda: "systemd 254 (254)\n"), "systemd"),
        (lambda c, s, e, m: m.setattr(c, "_journalctl", lambda: "journalctl 255\n"), "systemd"),
        # An image left on 24.04's systemd fails, and so does a newer major.
        (
            lambda c, s, e, m: m.setattr(
                c, "_journalctl", lambda: "systemd 255 (255.4-1ubuntu8.12)\n"
            ),
            "not systemd 259, which Ubuntu 26.04 ships: 'systemd 255 (255.4-1ubuntu8.12)",
        ),
        (
            lambda c, s, e, m: m.setattr(c, "_journalctl", lambda: "systemd 260 (260.1)\n"),
            "not systemd 259, which Ubuntu 26.04 ships: 'systemd 260 (260.1)",
        ),
        (
            lambda c, s, e, m: m.setattr(c, "_os_release", lambda: _os_release("24.04")),
            "the image is Ubuntu 24.04, and .ubuntu-version names 26.04",
        ),
        (lambda c, s, e, m: m.setattr(c, "_os_release", lambda: "ID=ubuntu\n"), "no VERSION_ID"),
    ],
)
def test_each_defect_fails_the_image(image, monkeypatch, defect, said) -> None:
    check, site, expected, _ = image
    defect(check, site, expected, monkeypatch)
    found = check.problems("3.12.16", "26.04", expected)
    assert any(said in problem for problem in found), found
    assert check.main(["3.12.16", "26.04", str(expected)]) == 1


@pytest.mark.parametrize("module", ["pytest", "moto", "ruff", "ithildincore"])
def test_a_dev_package_in_the_runtime_image_fails_it(image, monkeypatch, module) -> None:
    check, _, expected, _ = image
    monkeypatch.setattr(check, "_importable", lambda name: name == module)
    assert check.problems("3.12.16", "26.04", expected) == [
        f"{module}, from the dev group, imports"
    ]


@pytest.mark.parametrize("tool", ["uv", "pip", "git", "pebble"])
def test_a_tool_on_path_fails_the_image(image, monkeypatch, tool) -> None:
    check, _, expected, _ = image
    which = check._which
    monkeypatch.setattr(check, "_which", lambda n: f"/usr/bin/{n}" if n == tool else which(n))
    assert check.problems("3.12.16", "26.04", expected) == [f"{tool} is on PATH: /usr/bin/{tool}"]


def test_an_empty_comparison_or_a_command_that_does_not_load_fails_the_image(
    image, monkeypatch
) -> None:
    check, site, expected, entries = image
    assert "holds no file" in check.problems("3.12.16", "26.04", site / "nothing")[0]

    def broken() -> None:
        raise ImportError("no module named ithildinruntime.runtime")

    monkeypatch.setattr(entries[0], "load", broken)
    (found,) = check.problems("3.12.16", "26.04", expected)
    assert (
        found.startswith(f"{entries[0].name}'s entry point does not load")
        and "ImportError" in found
    )
    assert check.main(["3.12.16", "26.04", str(expected)]) == 1


def test_the_release_names_the_systemd_the_image_must_hold(image, monkeypatch, capsys) -> None:
    check, _, expected, _ = image
    # A release the table does not list fails, rather than taking any systemd.
    found = check.problems("3.12.16", "25.10", expected)
    assert "no systemd major is listed for Ubuntu 25.10 in SYSTEMD" in found
    # Another listed release passes against an image of it, so a move is one value.
    monkeypatch.setattr(check, "_os_release", lambda: _os_release("24.04"))
    monkeypatch.setattr(check, "_journalctl", lambda: "systemd 255 (255.4-1ubuntu8.12)\n")
    assert check.problems("3.12.16", "24.04", expected) == []
    assert check.problems("3.12.16", "26.04", expected) == [
        "the image is Ubuntu 24.04, and .ubuntu-version names 26.04",
        "journalctl is not systemd 259, which Ubuntu 26.04 ships: "
        "'systemd 255 (255.4-1ubuntu8.12)\\n'",
    ]
    # The run prints the release and the systemd it read, whether it passes or fails.
    capsys.readouterr()
    assert check.main(["3.12.16", "24.04", str(expected)]) == 0
    assert (
        "The image is Ubuntu 24.04, with systemd 255 (255.4-1ubuntu8.12)" in capsys.readouterr().out
    )
    assert check.main(["3.12.16", "26.04", str(expected)]) == 1
    assert "The image is Ubuntu 24.04, with systemd 255" in capsys.readouterr().out


def test_an_unquoted_version_id_names_its_release(image, monkeypatch) -> None:
    check, _, expected, _ = image
    monkeypatch.setattr(check, "_os_release", lambda: "ID=ubuntu\nVERSION_ID=26.04\n")
    assert check.problems("3.12.16", "26.04", expected) == []


def test_a_missing_os_release_reads_as_naming_no_release(tmp_path, monkeypatch) -> None:
    check = _script("image_check")
    monkeypatch.setattr(check, "OS_RELEASE", tmp_path / "missing")
    assert check._os_release() == ""
    (tmp_path / "missing").write_text(_os_release("26.04"), encoding="utf-8")
    assert check._release_id(check._os_release()) == "26.04"


def test_a_wheel_with_no_command_fails_the_image(image, monkeypatch) -> None:
    check, site, expected, _ = image
    monkeypatch.setattr(check, "_runtime", lambda: _Runtime(site, []))
    assert check.problems("3.12.16", "26.04", expected) == [
        "the runtime's wheel declares no command"
    ]


# -- wait_for_checks ------------------------------------------------------------------


def _job(name: str, status: str = "completed", conclusion: str | None = "success"):
    return {"name": name, "status": status, "conclusion": conclusion}


def test_the_jobs_pass_only_once_every_named_job_succeeded() -> None:
    wait = _script("wait_for_checks")
    named = ["test", "docs"]
    others = [_job("aws", conclusion="failure"), _job("image", conclusion="skipped")]
    assert wait.verdict([_job("test"), _job("docs"), *others], named) == ("pass", [])
    assert wait.verdict([_job("test")], named) == ("wait", ["docs"])
    assert wait.verdict([_job("test"), _job("docs", "in_progress", None)], named) == (
        "wait",
        ["docs"],
    )
    for conclusion in ("failure", "skipped", "cancelled", "timed_out", "neutral"):
        state, lines = wait.verdict([_job("test", conclusion=conclusion), _job("docs")], named)
        assert state == "fail" and lines[0].startswith(f"test concluded {conclusion}")
    # A failure decides at once, while another job still runs.
    assert wait.verdict([_job("test", conclusion="failure")], named)[0] == "fail"
    assert wait.verdict([_job("test"), _job("test"), _job("docs")], named)[0] == "fail"
    # Two jobs the gate does not wait on may share a name.
    lint = [_job("lint"), _job("lint", conclusion="failure")]
    assert wait.verdict([_job("test"), _job("docs"), *lint], named) == ("pass", [])


def _drive(answers, sleeps: list | None = None):
    """main against a stand-in read that gives each answer in turn, recording each sleep.

    `answers` is a list, or a function from the loaded module to one, so a case can raise
    that module's own `Unreadable`.
    """
    wait = _script("wait_for_checks")
    left = iter(answers(wait) if callable(answers) else answers)
    slept = [] if sleeps is None else sleeps

    def read(repo: str, commit: str):
        answer = next(left)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return wait, wait.main(["l3a0/ithildin-runtime", "0" * 40, "test"], read, slept.append)


def test_the_gate_waits_for_ci_yml_s_run_and_its_jobs() -> None:
    sleeps: list = []
    wait, code = _drive([None, [_job("test", "queued", None)], [_job("test")]], sleeps)
    assert code == 0
    # It pauses between reads, so it spends GitHub's request budget slowly.
    assert sleeps == [wait.POLL_SECONDS] * 2 and wait.POLL_SECONDS >= 30
    _, code = _drive([None, [_job("test", conclusion="failure")]])
    assert code == 1


def test_a_failed_read_is_tried_again_and_five_in_a_row_fail() -> None:
    def flaky(times: int, then: list):
        return lambda wait: [wait.Unreadable("HTTP 502: Bad Gateway")] * times + then

    sleeps: list = []
    wait, code = _drive(flaky(1, [[_job("test")]]), sleeps)
    assert code == 0 and sleeps == [wait.POLL_SECONDS]
    assert _drive(flaky(4, [[_job("test")]]))[1] == 0
    assert _drive(flaky(5, []))[1] == 1

    # Five in a row, not five in all: a good read starts the count again.
    def scattered(wait):
        failed = [wait.Unreadable("HTTP 502: Bad Gateway")] * 4
        return [*failed, [_job("test", "in_progress", None)], *failed, [_job("test")]]

    assert _drive(scattered)[1] == 0
    assert _drive([ValueError("2 ci.yml runs for one push")])[1] == 1


def test_every_page_of_a_list_is_read(monkeypatch) -> None:
    wait = _script("wait_for_checks")
    asked = []

    class Done:
        returncode, stderr = 0, ""
        stdout = '{"jobs": [{"name": "test"}]}\n{"jobs": [{"name": "docs"}]}\n'

    def run(command, **_):
        asked.append(command)
        return Done()

    monkeypatch.setattr(wait.subprocess, "run", run)
    assert [page["jobs"][0]["name"] for page in wait._api("repos/x")] == ["test", "docs"]
    assert asked == [["gh", "api", "--paginate", "repos/x"]]
    Done.stdout = '{"jobs": []}\n<html>'
    with pytest.raises(wait.Unreadable, match="not JSON"):
        wait._api("repos/x")
    Done.returncode, Done.stderr = 1, "HTTP 502: Bad Gateway"
    with pytest.raises(wait.Unreadable, match="502"):
        wait._api("repos/x")


def _run(**changes):
    run = {"id": 7, "head_sha": "c" * 40, "event": "push", "path": ".github/workflows/ci.yml"}
    return {**run, **changes}


@pytest.mark.parametrize(
    ("runs", "outcome"),
    [
        ([], None),
        ([_run()], "jobs"),
        ([_run(), _run(id=8)], "2 ci.yml runs for one push"),
        ([_run(head_sha="d" * 40)], "returned a run"),
        ([_run(event="pull_request")], "returned a run"),
        ([_run(path=".github/workflows/board.yml")], "returned a run"),
    ],
)
def test_the_gate_reads_only_ci_yml_s_push_run_of_this_commit(monkeypatch, runs, outcome) -> None:
    wait = _script("wait_for_checks")
    asked = []
    jobs = [_job("test")]

    def api(path: str):
        asked.append(path)
        if "/actions/workflows/" in path:
            # Split over two pages, as gh --paginate prints them.
            return [{"workflow_runs": runs[:1]}, {"workflow_runs": runs[1:]}]
        return [{"jobs": jobs[:1]}, {"jobs": jobs[1:]}]

    monkeypatch.setattr(wait, "_api", api)
    runs_path = "repos/o/r/actions/workflows/ci.yml/runs?head_sha=" + "c" * 40 + "&event=push"
    if outcome is None:
        assert wait.ci_jobs("o/r", "c" * 40) is None
    elif outcome == "jobs":
        assert wait.ci_jobs("o/r", "c" * 40) == jobs
        assert asked == [runs_path, "repos/o/r/actions/runs/7/jobs?per_page=100"]
    else:
        with pytest.raises(ValueError, match=outcome):
            wait.ci_jobs("o/r", "c" * 40)
    assert asked[0] == runs_path


def test_naming_no_job_fails() -> None:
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
    for url in ("?rev=main", "?rev=main#abc1234", "?rev=main#" + "A" * 40):
        bad = {"name": "marketlake", "source": {"git": "https://github.com/l3a0/marketlake" + url}}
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
        dev = "" if flags == ("--no-dev",) else "pytest==9.0 \\\n    --hash=sha256:bb\n"
        return "boto3==1.0 \\\n    --hash=sha256:aa\n" + dev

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
    assert "pytest" not in runtime
    assert "pytest==9.0" in (tmp_path / "requirements-test.txt").read_text(encoding="utf-8")
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    assert len(list(tmp_path.glob("*.whl"))) == 1 + len(wheels.sources(lock)[1])


def test_the_gate_reads_another_workflow_s_push_run_by_its_name(monkeypatch, capsys) -> None:
    """The deploy waits for infra.yml's apply with the same rules, for #322."""
    wait = _script("wait_for_checks")
    asked = []
    run = _run(path=".github/workflows/infra.yml")

    def api(path: str):
        asked.append(path)
        if "/actions/workflows/" in path:
            return [{"workflow_runs": [run]}]
        return [{"jobs": [_job("tofu apply (shadow)")]}]

    monkeypatch.setattr(wait, "_api", api)
    assert wait.ci_jobs("o/r", "c" * 40, "infra.yml") == [_job("tofu apply (shadow)")]
    assert asked[0].startswith("repos/o/r/actions/workflows/infra.yml/runs?")
    # ci.yml's run under infra.yml's name is refused, as any other file's is.
    run["path"] = ".github/workflows/ci.yml"
    with pytest.raises(ValueError, match="for infra.yml's push"):
        wait.ci_jobs("o/r", "c" * 40, "infra.yml")
    code = wait.wait(
        "o/r",
        "c" * 40,
        ["tofu apply (shadow)"],
        lambda r, c: [_job("tofu apply (shadow)", conclusion="failure")],
        lambda s: None,
        workflow="infra.yml",
        refused="Shadow keeps its earlier pin.",
    )
    assert code == 1
    out = capsys.readouterr().out
    assert "::error::infra.yml: tofu apply (shadow) concluded failure" in out
    assert "Shadow keeps its earlier pin." in out
