"""No Dockerfile and no workflow pulls an image from Docker Hub, for #792.

On 2026-12-16 Docker Hub refused GitHub's runners, so no image could be built, no pull
request went green and no merge deployed. Docker reads an image named with no registry,
such as `ubuntu:26.04`, as Docker Hub's, so a pull from there needs no mention of it.

These cases read every Dockerfile git tracks and every workflow file as text.

1. In a Dockerfile, each `FROM`, each `--from=` of a `COPY` or a mount, and a `# syntax=`
   line, whose image the build would pull to read the rest of the file.
2. In a workflow, each job's `container`, each service's image, each `docker://` step, and
   each `docker pull`, `docker run` and `docker create` in a `run` step. An image a
   `docker build --tag` in a workflow builds is local, so it passes.

A name held in a variable is read through the `env` the workflow, the job or the step sets,
and one that stays unknown fails, so nothing passes for being unreadable. What these cannot
see is a pull inside a script a step runs, an action or a workflow of another repository.
scripts/install_uv.sh is the one script that pulls, and its own pattern takes only the
`ghcr.io/astral-sh/uv` line.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from string import Template

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
HUB_HOSTS = ("docker.io", "docker.com")
# The flags of `docker pull`, `run` and `create` that take no value. Any other flag with no
# `=` takes the next word, so one missing here makes a later word read as the image, which
# fails rather than passes.
BARE_FLAGS = {"--rm", "--quiet", "-q", "--init", "--read-only", "--detach", "-d", "-i", "-t", "-it"}
# One word of a shell command, with its quoted parts whole.
WORD = re.compile(r"""(?:"[^"]*"|'[^']*'|[^\s"'])+""")


def from_hub(image: str) -> bool:
    """Whether Docker pulls `image` from Docker Hub, or the name does not say where from.

    Docker reads the part before the first slash as a registry only when it holds a dot or
    a colon or is `localhost`, and takes everything else from Docker Hub.
    """
    host, slash, _ = image.partition("/")
    if not slash or "$" in host or not ("." in host or ":" in host or host == "localhost"):
        return True
    return any(host == h or host.endswith(f".{h}") for h in HUB_HOSTS)


def dockerfile_pulls(text: str) -> list[str]:
    """Each Docker Hub image a Dockerfile names, leaving out its own stages and `scratch`."""
    images = re.findall(r"^#\s*syntax\s*=\s*(\S+)", text, re.MULTILINE | re.IGNORECASE)
    body = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    stages = {"scratch"}
    for image, stage in re.findall(
        r"^\s*FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?", body, re.MULTILINE | re.IGNORECASE
    ):
        if image not in stages:
            images.append(image)
        stages.add(stage)
    copied = re.findall(r"(?:--from=|--mount=\S*\bfrom=)([^\s,]+)", body)
    images.extend(c for c in copied if c not in stages and not c.isdigit())
    return [i for i in images if from_hub(i)]


def _commands(script: str) -> str:
    lines = [line for line in script.splitlines() if not line.lstrip().startswith("#")]
    return re.sub(r"\\\n\s*", " ", "\n".join(lines))


def _image_word(arguments: str) -> str:
    """The image a `docker pull`, `run` or `create` names: the first word no flag takes."""
    words = iter(WORD.findall(arguments))
    for word in words:
        if not word.startswith("-"):
            return word.strip("\"';)")
        if "=" not in word and word not in BARE_FLAGS:
            next(words, None)
    return ""


def workflow_pulls(workflows: dict[str, dict]) -> list[str]:
    """Each Docker Hub image a workflow names, as `<file>:<job> <image>`."""
    jobs = [
        (f"{name}:{job_name}", loaded.get("env") or {}, job)
        for name, loaded in workflows.items()
        for job_name, job in loaded["jobs"].items()
    ]
    built = {
        tag.strip("\"'")
        for _, _, job in jobs
        for step in job.get("steps", [])
        for command in re.findall(r"docker build\b.*", _commands(step.get("run", "")))
        for tag in re.findall(r"(?:--tag|-t)[ =](\S+)", command)
    }
    found = []
    for where, top, job in jobs:
        boxes = [job.get("container"), *(job.get("services") or {}).values()]
        images = [b["image"] if isinstance(b, dict) else b for b in boxes if b]
        for step in job.get("steps", []):
            uses = step.get("uses", "")
            if uses.startswith("docker://"):
                images.append(uses.removeprefix("docker://"))
            env = {**top, **(job.get("env") or {}), **(step.get("env") or {})}
            for arguments in re.findall(
                r"\bdocker (?:image |container )?(?:pull|run|create)\b(.*)",
                _commands(step.get("run", "")),
            ):
                image = _image_word(arguments)
                image = Template(image).safe_substitute(env)
                if image not in built:
                    images.append(image)
        found.extend(f"{where} {image}" for image in images if from_hub(image))
    return found


def _tracked_dockerfiles() -> list[Path]:
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.split("\0")
    return [ROOT / f for f in listed if "dockerfile" in Path(f).name.lower()]


def test_no_dockerfile_pulls_from_docker_hub() -> None:
    files = _tracked_dockerfiles()
    assert ROOT / "Dockerfile" in files
    assert {str(f.relative_to(ROOT)): dockerfile_pulls(f.read_text("utf-8")) for f in files} == {
        str(f.relative_to(ROOT)): [] for f in files
    }


def test_no_workflow_pulls_from_docker_hub() -> None:
    files = sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])
    assert files
    assert workflow_pulls({f.name: yaml.safe_load(f.read_text("utf-8")) for f in files}) == []


@pytest.mark.parametrize(
    ("line", "image"),
    [
        # The base the image had when Docker Hub refused the runners.
        ("FROM ubuntu:26.04@sha256:" + "a" * 64 + " AS b", "ubuntu:26.04@sha256:" + "a" * 64),
        ("FROM --platform=linux/arm64 ubuntu AS b", "ubuntu"),
        ("from docker.io/library/ubuntu:26.04", "docker.io/library/ubuntu:26.04"),
        ("FROM registry-1.docker.io/library/ubuntu", "registry-1.docker.io/library/ubuntu"),
        ("FROM grafana/grafana:1", "grafana/grafana:1"),
        ("FROM $BASE", "$BASE"),
        ("# syntax=docker/dockerfile:1", "docker/dockerfile:1"),
        ("COPY --from=busybox:1 /bin/sh /sh", "busybox:1"),
        ("RUN --mount=type=bind,from=busybox,target=/b true", "busybox"),
    ],
)
def test_a_dockerfile_s_docker_hub_image_is_found(line: str, image: str) -> None:
    assert dockerfile_pulls(f"{line}\nFROM ghcr.io/a/b:1 AS c\n") == [image]


def test_a_dockerfile_s_other_registries_and_own_stages_pass() -> None:
    assert (
        dockerfile_pulls(
            "# FROM ubuntu\n"
            "FROM public.ecr.aws/docker/library/ubuntu:26.04 AS one\n"
            "FROM localhost:5000/ubuntu AS two\n"
            "FROM one AS three\n"
            "FROM scratch\n"
            "COPY --from=two --chown=0:0 /a /a\n"
            "COPY --from=0 /a /a\n"
            "RUN --mount=from=three,source=/a,target=/b true\n"
        )
        == []
    )


def _job(**job: object) -> dict[str, dict]:
    return {"a.yml": {"env": {"HOST": "ghcr.io/a/b"}, "jobs": {"j": job}}}


@pytest.mark.parametrize(
    ("job", "image"),
    [
        ({"container": "ubuntu:26.04"}, "ubuntu:26.04"),
        ({"container": {"image": "node:24"}}, "node:24"),
        ({"services": {"db": {"image": "postgres"}}}, "postgres"),
        ({"steps": [{"uses": "docker://alpine:3"}]}, "alpine:3"),
        ({"steps": [{"run": "docker pull --quiet ubuntu"}]}, "ubuntu"),
        ({"steps": [{"run": "x=1\ndocker run --rm \\\n  --user 0 alpine:3 sh"}]}, "alpine:3"),
        ({"steps": [{"run": "out=\"$(docker create 'busybox')\""}]}, "busybox"),
        ({"steps": [{"run": 'docker pull "$UNKNOWN:1"'}]}, "$UNKNOWN:1"),
        ({"steps": [{"run": "docker pull $I", "env": {"I": "redis:8"}}]}, "redis:8"),
    ],
)
def test_a_workflow_s_docker_hub_image_is_found(job: dict, image: str) -> None:
    assert workflow_pulls(_job(**job)) == [f"a.yml:j {image}"]


def test_a_workflow_s_other_registries_and_own_builds_pass() -> None:
    steps = [
        {"run": "# docker pull ubuntu\ndocker build --platform linux/arm64 --tag own:build ."},
        {"run": 'docker run --rm --user "$(id -u):$(id -g)" --env A own:build ubuntu'},
        {"run": 'docker pull "${HOST}:$SHA"'},
        {"uses": "docker://ghcr.io/a/b:1"},
        {"uses": "actions/checkout@v7"},
    ]
    services = {"db": {"image": "public.ecr.aws/docker/library/postgres:18"}}
    assert workflow_pulls(_job(container="quay.io/a/b", services=services, steps=steps)) == []
