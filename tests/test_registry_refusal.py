"""What CI does when Amazon's public registry refuses a runner, for #946.

Amazon counts the data it serves to pulls with no login by address, so a runner whose
address has used its month is refused. `scripts/base_fallback.sh` and
`scripts/units_check.py` then take the same digest from Google's copy. Each case here puts
a stand-in `docker` first on PATH, which logs its calls and answers as told. The build's
429 on a manifest and the daemon's "Data limit exceeded" are shortened from what the
refused jobs of 2026-12-27 and 2026-12-28 printed. The refusal of a token, "Rate exceeded"
from the daemon and the daemon's "429 Too Many Requests" are wordings no refused job has
printed. So these show what each script does with an answer, and not that Docker words one
this way.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
AMAZON = "public.ecr.aws/docker/library/"
GOOGLE = "mirror.gcr.io/library/"
MANIFEST = "unexpected status from GET request to https://public.ecr.aws/v2/docker/library/ubuntu/"
REFUSED = f"#3 ERROR: failed to copy: {MANIFEST}manifests/sha256:a8: 429 Too Many Requests"
REFUSED_TOKEN = (
    "#3 ERROR: failed to fetch oauth token: unexpected status from POST request to "
    "https://public.ecr.aws/token/: 429 Too Many Requests"
)
DAEMON = "Error response from daemon: error from registry: "


def _base() -> str:
    (base,) = re.findall(
        rf"^FROM ({re.escape(AMAZON)}\S+) AS ", (ROOT / "Dockerfile").read_text("utf-8"), re.M
    )
    return base


def _docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answers: list[str]) -> Path:
    """A `docker` whose Nth call prints the Nth answer and fails, or passes on an empty one."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "docker.log"
    log.touch()
    for at, answer in enumerate(answers, start=1):
        (tmp_path / f"answer{at}").write_text(answer, encoding="utf-8")
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/usr/bin/env bash\n"
        f"printf '<%s>' \"$@\" >> '{log}'; echo >> '{log}'\n"
        f'at=$(($(wc -l < "{log}")))\n'
        f'answer="$(cat "{tmp_path}/answer$at")" || exit 9\n'
        '[ -z "$answer" ] && exit 0\n'
        'echo "$answer" >&2\n'
        "exit 1\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return log


# -- the image's build ------------------------------------------------------------------


ARGS = ["--platform", "linux/arm64", "--build-arg", "A=b c", "--tag", "own:build", "."]


def _call(*argv: str) -> str:
    """A call as the stand-in logs it, each argument apart, so a split one shows."""
    return "".join(f"<{word}>" for word in argv)


GIVEN = _call("build", *ARGS)


def _build(tmp_path: Path, *command: str, dockerfile: str | None = None):
    here = tmp_path / "checkout"
    here.mkdir()
    text = (ROOT / "Dockerfile").read_text("utf-8") if dockerfile is None else dockerfile
    (here / "Dockerfile").write_text(text, encoding="utf-8")
    return subprocess.run(
        [str(ROOT / "scripts" / "base_fallback.sh"), *(command or ("docker", "build"))] + ARGS,
        cwd=here,
        capture_output=True,
        text=True,
        check=False,
    )


def _from_google() -> str:
    copy = GOOGLE + _base().removeprefix(AMAZON)
    return _call("build", "--build-context", f"{_base()}=docker-image://{copy}", *ARGS)


def test_a_build_nobody_refuses_runs_once_as_given(tmp_path: Path, monkeypatch) -> None:
    log = _docker(tmp_path, monkeypatch, [""])
    done = _build(tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr
    assert log.read_text("utf-8").splitlines() == [GIVEN]
    assert "::warning::" not in done.stdout


@pytest.mark.parametrize("refusal", [REFUSED, REFUSED_TOKEN])
def test_a_refused_build_runs_again_from_the_other_copy(
    tmp_path: Path, monkeypatch, refusal: str
) -> None:
    log = _docker(tmp_path, monkeypatch, [refusal, ""])
    done = _build(tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr
    assert log.read_text("utf-8").splitlines() == [GIVEN, _from_google()]
    assert refusal in done.stdout
    assert "::warning::Amazon's public registry refused this runner" in done.stdout


@pytest.mark.parametrize(
    "error",
    [
        "ERROR: process '/bin/sh -c apt-get update' did not complete successfully: exit code: 100",
        f"#3 ERROR: failed to copy: {MANIFEST}manifests/sha256:a8: 500 Internal Server Error",
        f"#3 ERROR: failed to copy: {MANIFEST}manifests/sha256:a8: 404 Not Found",
        # The digest holds the digits, and the status is another.
        f"#3 ERROR: failed to copy: {MANIFEST}manifests/sha256:a429: 500 Internal Server Error",
        "#9 ERROR: https://pypi.org/simple/numpy/: 429 Too Many Requests",
        "#2 ERROR: GET request to https://ghcr.io/v2/astral-sh/uv/: 429 Too Many Requests",
        "#2 ERROR: https://public.ecr.aws/v2/ was read, https://ghcr.io/v2/: 429 Too Many Requests",
    ],
)
def test_any_other_build_error_fails_at_once(tmp_path: Path, monkeypatch, error: str) -> None:
    log = _docker(tmp_path, monkeypatch, [error, ""])
    done = _build(tmp_path)
    assert done.returncode == 1
    assert error in done.stdout
    assert log.read_text("utf-8").splitlines() == [GIVEN]


def test_a_build_the_other_copy_fails_is_not_tried_again(tmp_path: Path, monkeypatch) -> None:
    own = "#3 ERROR: mirror.gcr.io/library/ubuntu: not found"
    log = _docker(tmp_path, monkeypatch, [REFUSED, own, ""])
    done = _build(tmp_path)
    assert done.returncode == 1
    assert own in done.stdout + done.stderr
    assert "::error::Amazon's public registry refused this runner, and the second" in done.stdout
    assert log.read_text("utf-8").splitlines() == [GIVEN, _from_google()]


@pytest.mark.parametrize(
    "lines",
    [
        "FROM scratch AS other\n",
        f"FROM {_base()} AS one\nFROM {_base()} AS two\n",
        f"FROM {_base().split('@')[0]} AS installed\n",
    ],
    ids=["none", "two", "no digest"],
)
def test_a_second_build_needs_exactly_one_base_of_amazons(
    tmp_path: Path, monkeypatch, lines
) -> None:
    log = _docker(tmp_path, monkeypatch, [REFUSED, ""])
    done = _build(tmp_path, dockerfile=lines)
    assert done.returncode == 1
    assert "exactly one FROM line" in done.stderr
    assert log.read_text("utf-8").splitlines() == [GIVEN]


def test_the_script_runs_a_docker_build_alone(tmp_path: Path, monkeypatch) -> None:
    log = _docker(tmp_path, monkeypatch, [""])
    assert _build(tmp_path, "docker", "push").returncode == 2
    assert log.read_text("utf-8") == ""


def test_every_build_in_a_workflow_goes_through_the_script() -> None:
    builds = [
        line.strip()
        for path in sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
        for line in path.read_text("utf-8").splitlines()
        if re.search(r"\bdocker\s+(?:(?:buildx|image)\s+)?build\b", line)
        and not line.strip().startswith("#")
    ]
    assert builds
    for line in builds:
        assert line.startswith("scripts/base_fallback.sh docker build "), line


def test_no_other_workflow_or_script_names_amazons_registry() -> None:
    """A pull added elsewhere would have no second copy to take when Amazon refuses it."""
    files = [
        path
        for folder in (".github/workflows", "scripts")
        for path in sorted((ROOT / folder).iterdir())
        if path.suffix in {".yml", ".yaml", ".sh", ".py"}
    ]
    named = {
        path.name
        for path in files
        for line in path.read_text("utf-8").splitlines()
        if "public.ecr.aws/" in line and not line.lstrip().startswith("#")
    }
    assert named == {"base_fallback.sh", "units_check.py"}


# -- the units job's registry ------------------------------------------------------------


@pytest.fixture
def check() -> ModuleType:
    spec = importlib.util.spec_from_file_location("units_check", ROOT / "scripts/units_check.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_units_job_pulls_its_registry_from_amazon(tmp_path, monkeypatch, check) -> None:
    log = _docker(tmp_path, monkeypatch, [""])
    assert check.pull_registry() == check.REGISTRY
    assert log.read_text("utf-8").splitlines() == [_call("pull", "--quiet", check.REGISTRY)]


@pytest.mark.parametrize("words", ["Data limit exceeded", "Rate exceeded", "429 Too Many Requests"])
def test_a_refused_registry_comes_from_the_other_copy(
    tmp_path, monkeypatch, capsys, check, words: str
) -> None:
    log = _docker(tmp_path, monkeypatch, [DAEMON + words, ""])
    copy = GOOGLE + check.REGISTRY.removeprefix(AMAZON)
    assert check.pull_registry() == copy
    assert log.read_text("utf-8").splitlines() == [
        _call("pull", "--quiet", check.REGISTRY),
        _call("pull", "--quiet", copy),
    ]
    out = capsys.readouterr().out
    assert words in out
    assert "::warning::Amazon's public registry refused this runner" in out


def test_any_other_pull_error_fails_at_once(tmp_path, monkeypatch, check) -> None:
    log = _docker(tmp_path, monkeypatch, [DAEMON + "manifest unknown", ""])
    with pytest.raises(check.CheckFailed, match="manifest unknown"):
        check.pull_registry()
    assert len(log.read_text("utf-8").splitlines()) == 1


def test_a_registry_the_other_copy_lacks_fails(tmp_path, monkeypatch, capsys, check) -> None:
    _docker(tmp_path, monkeypatch, [DAEMON + "Data limit exceeded", DAEMON + "not found"])
    with pytest.raises(check.CheckFailed, match="mirror.gcr.io.* not found"):
        check.pull_registry()
    assert "::error::Amazon's public registry refused this runner, and" in capsys.readouterr().out


def test_the_registry_runs_by_the_name_it_was_pulled_by(monkeypatch, check) -> None:
    """A run by Amazon's name after a refusal would ask Amazon again."""
    calls = []

    def sh(*argv: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, '["localhost:5000/ithildin-runtime@sha256:a"]')

    monkeypatch.setattr(check, "sh", sh)
    monkeypatch.setattr(check, "pull_registry", lambda: "pulled/by:this")
    assert check.registry_release() == "sha256:a"
    assert calls[0][:2] == ("docker", "run")
    assert calls[0][-1] == "pulled/by:this"
