"""One Ubuntu release for the VM, the image and every runner, named in .ubuntu-version, for #348.

The forwarder reads the VM's journal with the image's own `journalctl`, so the image is
built on the VM's release, and CI tests it on a runner of that release. Before this file,
nothing tied the three together: Dependabot's PR #339 moved the image's base to Ubuntu
26.04, whose systemd is 259, and every check passed, while `ubuntu-latest` had already
moved three workflows to 26.04 with no change here.

So .ubuntu-version names the release once, and these cases hold the rest to it.

1. The file names one release that `scripts/image_check.py` knows the systemd major of.
   The image check itself reads the file in `.github/workflows/image.yml`.
2. The `runtime` stage's base in `Dockerfile` is that release, pinned by digest.
3. Every job of every workflow runs on that release's runner, x86 or arm64, so a move
   of a runner is a change a pull request shows, never GitHub's choice.

Moving the platform to another release starts with .ubuntu-version, and these cases fail
on each place that still names the old one.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def _release() -> str:
    return (ROOT / ".ubuntu-version").read_text(encoding="utf-8").strip()


def _systemd() -> dict[str, int]:
    spec = importlib.util.spec_from_file_location(
        "image_check", ROOT / "scripts" / "image_check.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.SYSTEMD


def base_problems(dockerfile: str, release: str) -> list[str]:
    """Each way the `runtime` stage's base differs from `ubuntu:<release>@sha256:<digest>`."""
    stages = re.findall(r"^FROM\s+(\S+)\s+AS\s+runtime\s*$", dockerfile, re.MULTILINE)
    if len(stages) != 1:
        return [f"Dockerfile has {len(stages)} `runtime` stages"]
    if not re.fullmatch(rf"ubuntu:{re.escape(release)}@sha256:[0-9a-f]{{64}}", stages[0]):
        return [f"the runtime stage's base is {stages[0]}, not ubuntu:{release} by digest"]
    return []


def runner_problems(workflows: dict[str, dict], release: str) -> list[str]:
    """Each job whose runner is not `ubuntu-<release>` or `ubuntu-<release>-arm`."""
    allowed = {f"ubuntu-{release}", f"ubuntu-{release}-arm"}
    found = []
    for name, loaded in workflows.items():
        for job_name, job in loaded["jobs"].items():
            # A job that calls a reusable workflow has no runner of its own. Its jobs are
            # read in their own file, or, for another repository's, pinned by commit.
            if "uses" in job:
                continue
            runner = job.get("runs-on")
            if runner not in allowed:
                found.append(f"{name}:{job_name} runs on {runner!r}, not {sorted(allowed)}")
    return found


def _workflows() -> dict[str, dict]:
    files = sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])
    return {f.name: yaml.safe_load(f.read_text(encoding="utf-8")) for f in files}


def test_the_release_file_names_one_release_the_image_check_knows() -> None:
    text = (ROOT / ".ubuntu-version").read_text(encoding="utf-8")
    assert re.fullmatch(r"\d{2}\.\d{2}\n", text), repr(text)
    assert _release() in _systemd()


def test_the_runtime_base_is_the_named_release() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert base_problems(dockerfile, _release()) == []


def test_every_job_runs_on_the_named_release() -> None:
    workflows = _workflows()
    assert workflows
    assert runner_problems(workflows, _release()) == []


@pytest.mark.parametrize(
    ("line", "said"),
    [
        # PR #339's base.
        ("FROM ubuntu:26.04@sha256:" + "a" * 64 + " AS runtime", "not ubuntu:24.04"),
        ("FROM ubuntu:24.04 AS runtime", "not ubuntu:24.04 by digest"),
        ("FROM ubuntu:24.04@sha256:" + "a" * 63 + " AS runtime", "by digest"),
        ("FROM ubuntu:24.04.1@sha256:" + "a" * 64 + " AS runtime", "not ubuntu:24.04"),
        ("FROM ubuntu:24.04@sha256:" + "a" * 64 + " AS base", "0 `runtime` stages"),
    ],
)
def test_a_base_of_another_release_or_without_a_digest_fails(line, said) -> None:
    (found,) = base_problems(f"FROM uv AS uv\n{line}\nUSER 65534\n", "24.04")
    assert said in found, found


def test_a_base_of_the_release_by_digest_passes() -> None:
    line = "FROM ubuntu:24.04@sha256:" + "0" * 64 + " AS runtime"
    assert base_problems(f"{line}\nFROM runtime AS test\n", "24.04") == []


@pytest.mark.parametrize(
    "runner",
    ["ubuntu-latest", "ubuntu-26.04", "ubuntu-26.04-arm", "ubuntu-24.04-arm64", None],
)
def test_a_runner_of_another_or_no_release_fails(runner) -> None:
    job = {"steps": []} if runner is None else {"runs-on": runner, "steps": []}
    workflows = {"a.yml": {"jobs": {"good": {"runs-on": "ubuntu-24.04"}, "bad": job}}}
    assert runner_problems(workflows, "24.04") == [
        f"a.yml:bad runs on {runner!r}, not ['ubuntu-24.04', 'ubuntu-24.04-arm']"
    ]


def test_the_release_s_runners_and_a_called_workflow_pass() -> None:
    workflows = {
        "a.yml": {
            "jobs": {
                "x86": {"runs-on": "ubuntu-24.04"},
                "arm": {"runs-on": "ubuntu-24.04-arm"},
                "called": {"uses": "./.github/workflows/image.yml"},
            }
        }
    }
    assert runner_problems(workflows, "24.04") == []
