"""One Ubuntu release for the VM, the image and the runners, named in .ubuntu-version, for #348.

The forwarder reads the VM's journal with the image's own `journalctl`, so the image is
built on the VM's release, and CI tests it on a runner of that release. Before this file,
nothing tied the three together: Dependabot's PR #339 moved the image's base to Ubuntu
26.04, whose systemd is 259, and every check passed, while `ubuntu-latest` had already
moved three workflows to 26.04 with no change here.

So .ubuntu-version names the release once, and these cases hold the rest to it.

1. The file names one release that `scripts/image_check.py` knows the systemd major of.
   The image check itself reads the file in `.github/workflows/image.yml`.
2. The `runtime` stage's base in `Dockerfile` is that release, from Amazon's public copy,
   pinned by digest.
3. Every job this repository's workflow files define runs on that release's runner, x86
   or arm64, and in no container, so a move of a runner is a change a pull request
   shows, never GitHub's choice. A workflow called from another repository picks its own
   runner, so `OUTSIDE_CALLS` names each such call, and a new one fails until it is read.
4. The prose that names the release, in `Dockerfile`'s header, `image.yml`'s header and
   07-deployment.md, names no other.

5. The VM's image is baked from Canonical's image for arm64 of the release the file
   names, and both the image's recipe and the VM's launch template refuse, at plan, a
   parent that is anything else. The parent is pinned by id, so only AWS can say its
   name, and `infra/modules/vm/tests/vm.tftest.hcl` refuses a parent of 24.04 under the
   mock. Here the precondition is held to read the file and nothing else.

Moving the platform to another release starts with .ubuntu-version, and these cases fail
on each place that still names the old one. A move also changes the VM image's pinned
parent, which the plan then refuses until it is Canonical's image of the new release.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
# Each job that calls a workflow of another repository, which picks its own runner. The
# build board's runs on `ubuntu-latest`, builds a page from GitHub's API and reads no
# image and no journal.
OUTSIDE_CALLS = {("board.yml", "board")}
# Amazon's public copy of Docker's official Ubuntu image, which asks for no login (#792).
BASE = "public.ecr.aws/docker/library/ubuntu"
# The prose that names the release or its runner, which a move changes by hand.
PROSE = ("Dockerfile", ".github/workflows/image.yml", "docs/architecture/07-deployment.md")
# A release named after `ubuntu-`, `ubuntu:` or "Ubuntu ", as `ubuntu-26.04-arm`,
# `ubuntu:26.04` or "Ubuntu 26.04", which is how the prose names one, including "Ubuntu"
# at the end of a comment or Markdown line and the release at the start of the next. A
# bare number such as "26.04" or "12.10" is not read, so a figure or an example passes,
# and a release written bare is not checked.
NAMED = re.compile(r"(?:ubuntu[-:]|Ubuntu\s+(?:#\s*)?)(\d{2}\.\d{2})")
# The systemd the prose says writes the host's journal, in the one phrase "the same systemd
# N that writes", which SYSTEMD lists for the release. Another wording is not read.
SYSTEMD_NAMED = re.compile(r"same systemd (\d+)")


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
    """Each way the `runtime` stage's base differs from `<BASE>:<release>@sha256:<digest>`."""
    stages = re.findall(r"^FROM\s+(\S+)\s+AS\s+runtime\s*$", dockerfile, re.MULTILINE)
    if len(stages) != 1:
        return [f"Dockerfile has {len(stages)} `runtime` stages"]
    # A stage built on an earlier stage, such as `installed`, has that stage's base.
    named = dict(
        (name, base)
        for base, name in re.findall(r"^FROM\s+(\S+)\s+AS\s+(\S+)\s*$", dockerfile, re.MULTILINE)
    )
    seen = {"runtime"}
    while stages[0] in named and stages[0] not in seen:
        seen.add(stages[0])
        stages[0] = named[stages[0]]
    if not re.fullmatch(
        rf"{re.escape(BASE)}:{re.escape(release)}@sha256:[0-9a-f]{{64}}", stages[0]
    ):
        return [f"the runtime stage's base is {stages[0]}, not {BASE}:{release} by digest"]
    return []


def runner_problems(workflows: dict[str, dict], release: str) -> list[str]:
    """Each job whose runner is not `ubuntu-<release>` or `ubuntu-<release>-arm`."""
    allowed = {f"ubuntu-{release}", f"ubuntu-{release}-arm"}
    found = []
    for name, loaded in workflows.items():
        for job_name, job in loaded["jobs"].items():
            where = f"{name}:{job_name}"
            # A job that calls a workflow of this repository has no runner of its own,
            # and its jobs are read in their own file.
            called = job.get("uses")
            if called is not None:
                if not called.startswith("./") and (name, job_name) not in OUTSIDE_CALLS:
                    found.append(f"{where} calls {called}, which picks its own runner")
                continue
            runner = job.get("runs-on")
            if not isinstance(runner, str) or runner not in allowed:
                found.append(f"{where} runs on {runner!r}, not {sorted(allowed)}")
            if "container" in job:
                found.append(f"{where} runs in a container, {job['container']!r}")
    return found


def prose_problems(texts: dict[str, str], release: str, systemd: int) -> list[str]:
    """Each release a file names other than `release`, and each other systemd it says writes
    the host's journal."""
    found = [
        f"{name} names Ubuntu {named}, not {release}"
        for name, text in texts.items()
        for named in sorted(set(NAMED.findall(text)) - {release})
    ]
    found.extend(
        f"{name} names systemd {named}, not {systemd}"
        for name, text in texts.items()
        for named in sorted(set(SYSTEMD_NAMED.findall(text)) - {str(systemd)})
    )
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


def test_the_prose_names_the_release_and_no_other() -> None:
    texts = {name: (ROOT / name).read_text(encoding="utf-8") for name in PROSE}
    assert all(NAMED.search(text) for text in texts.values())
    assert SYSTEMD_NAMED.search(texts["Dockerfile"])
    assert SYSTEMD_NAMED.search(texts["docs/architecture/07-deployment.md"])
    assert prose_problems(texts, _release(), _systemd()[_release()]) == []


def test_prose_naming_another_release_or_systemd_fails() -> None:
    texts = {
        "a": "Its base is Ubuntu 26.04, on ubuntu-26.04-arm, at about 12.10 a month, not 26.10.",
        "b": "`ubuntu:24.04`",
        "e": "runs on `ubuntu-24.04-arm`",
        "c": "The Ubuntu 24.04 base holds the same systemd 255 that writes it.",
        "d": "# Its base is Ubuntu\n# 24.04.",
        "f": "Its docs say Ubuntu\n  24.04 too.",
    }
    assert prose_problems(texts, "26.04", 259) == [
        "b names Ubuntu 24.04, not 26.04",
        "e names Ubuntu 24.04, not 26.04",
        "c names Ubuntu 24.04, not 26.04",
        "d names Ubuntu 24.04, not 26.04",
        "f names Ubuntu 24.04, not 26.04",
        "c names systemd 255, not 259",
    ]
    # The systemd compared is the one given, not a fixed number.
    assert prose_problems(
        {"d": "Ubuntu 26.10, the same systemd 259 that writes"}, "26.10", 260
    ) == ["d names systemd 259, not 260"]


@pytest.mark.parametrize(
    ("line", "said"),
    [
        # PR #339's base.
        (f"FROM {BASE}:26.04@sha256:" + "a" * 64 + " AS runtime", f"not {BASE}:24.04"),
        # The release and a digest, from another registry.
        ("FROM ubuntu:24.04@sha256:" + "a" * 64 + " AS runtime", f"not {BASE}:24.04"),
        ("FROM ghcr.io/x/ubuntu:24.04@sha256:" + "a" * 64 + " AS runtime", f"not {BASE}:24.04"),
        (f"FROM {BASE}:24.04 AS runtime", f"not {BASE}:24.04 by digest"),
        (f"FROM {BASE}:24.04@sha256:" + "a" * 63 + " AS runtime", "by digest"),
        (f"FROM {BASE}:24.04.1@sha256:" + "a" * 64 + " AS runtime", f"not {BASE}:24.04"),
        (f"FROM {BASE}:24.04@sha256:" + "a" * 64 + " AS base", "0 `runtime` stages"),
        (
            f"FROM {BASE}:24.04@sha256:" + "a" * 64 + " AS runtime\n"
            f"FROM {BASE}:26.04@sha256:" + "a" * 64 + " AS runtime",
            "2 `runtime` stages",
        ),
        (f"FROM {BASE}:24x04@sha256:" + "a" * 64 + " AS runtime", f"not {BASE}:24.04"),
        (f"FROM {BASE}:24.04@sha256:" + "a" * 65 + " AS runtime", "by digest"),
    ],
)
def test_a_base_of_another_release_or_without_a_digest_fails(line, said) -> None:
    (found,) = base_problems(f"FROM uv AS uv\n{line}\nUSER 65534\n", "24.04")
    assert said in found, found


def test_a_base_of_the_release_by_digest_passes() -> None:
    line = f"FROM {BASE}:24.04@sha256:" + "0" * 64 + " AS runtime"
    assert base_problems(f"{line}\nFROM runtime AS test\n", "24.04") == []


def test_a_runtime_built_on_an_earlier_stage_takes_that_stages_base() -> None:
    line = f"FROM {BASE}:{{}}@sha256:" + "0" * 64 + " AS installed\nFROM installed AS layer\n"
    tail = "FROM installed AS runtime\nFROM runtime AS test\n"
    assert base_problems(line.format("24.04") + tail, "24.04") == []
    (found,) = base_problems(line.format("26.04") + tail, "24.04")
    assert f"not {BASE}:24.04" in found


@pytest.mark.parametrize(
    "runner",
    [
        "ubuntu-latest",
        "ubuntu-26.04",
        "ubuntu-26.04-arm",
        "ubuntu-24.04-arm64",
        None,
        ["ubuntu-24.04"],
        {"group": "large", "labels": ["ubuntu-24.04"]},
    ],
)
def test_a_runner_of_another_or_no_release_fails(runner) -> None:
    job = {"steps": []} if runner is None else {"runs-on": runner, "steps": []}
    workflows = {"a.yml": {"jobs": {"good": {"runs-on": "ubuntu-24.04"}, "bad": job}}}
    assert runner_problems(workflows, "24.04") == [
        f"a.yml:bad runs on {runner!r}, not ['ubuntu-24.04', 'ubuntu-24.04-arm']"
    ]


def test_a_container_or_a_new_outside_call_fails() -> None:
    workflows = {
        "a.yml": {
            "jobs": {
                "boxed": {"runs-on": "ubuntu-24.04", "container": "ubuntu:22.04"},
                "outside": {"uses": "someone/else/.github/workflows/x.yml@" + "0" * 40},
            }
        }
    }
    assert runner_problems(workflows, "24.04") == [
        "a.yml:boxed runs in a container, 'ubuntu:22.04'",
        "a.yml:outside calls someone/else/.github/workflows/x.yml@"
        + "0" * 40
        + ", which picks its own runner",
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


def test_the_vm_image_is_held_to_the_named_release() -> None:
    module = ROOT / "infra" / "modules" / "vm"
    image = (module / "vm_image.tf").read_text()
    vm = (module / "vm.tf").read_text()
    reads = re.findall(r'ubuntu_release\s*=\s*trimspace\(file\("([^"]+)"\)\)', image + vm)
    assert reads == ["${path.module}/../../../.ubuntu-version"]
    assert (module / reads[0].removeprefix("${path.module}/")).resolve() == ROOT / ".ubuntu-version"
    # The recipe and the launch template each hold the parent to the release.
    for text in (image, vm):
        held = 'strcontains(data.aws_ami.parent.name, "-${local.ubuntu_release}-arm64-server-")'
        assert held in text
        assert 'data.aws_ami.parent.architecture == "arm64"' in text
        assert "data.aws_ami.parent.owner_id == local.canonical" in text
    # The parent the recipe builds from is the one the lookup reads.
    assert re.search(r"^\s*parent_image\s*=\s*local\.parent_image$", image, re.MULTILINE)
    assert re.search(r"values\s*=\s*\[local\.parent_image\]", image)
    # The image the template boots was baked from that parent.
    assert re.search(r"^\s*image_id\s*=\s*local\.vm_image$", vm, re.MULTILINE)
    assert '"ithildin:parent-image", "") == local.parent_image' in vm
