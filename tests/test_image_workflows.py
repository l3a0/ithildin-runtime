"""What the image's build and publishing must keep, which no run can show for itself, for #319.

publish.yml and sign.yml run only on a push to `main`, so a pull request that widened a
trigger or a permission there, or unpinned an action, would pass every check it runs.
These read the workflows, the Dockerfile and `.dockerignore` as text, so they cannot see
whether a pinned commit honours an input or whether a registry accepts a push. The
build itself runs on every pull request, through ci.yml's `image` job.

The rules come from docs/architecture/07-deployment.md's "Which jobs build and publish
the image", "Which job holds which permission" and "What else the build pins and keeps
out". It also holds scripts/image_wheels.py's rewrite of the hashed lists, the one part
of the build that runs on no pull request in a form a test can break.

#322's workflow lint, which #32 asks for, will hold the rules every workflow shares, such
as triggers, action pins and `persist-credentials`. #322 decides whether the cases here
that repeat those rules stay once the lint exists.
"""

from __future__ import annotations

import importlib.util
import re
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
# The workflows whose jobs build, test, push or scan the image.
IMAGE_WORKFLOWS = ("image.yml", "publish.yml", "sign.yml", "rescan.yml")
SHA_PIN = re.compile(r"[\w.-]+/[\w.-]+(/[\w./-]+)?@[0-9a-f]{40}")
WRITES = {"packages", "attestations"}


def _load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _workflows() -> list[Path]:
    return sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])


def _wheels_module():
    spec = importlib.util.spec_from_file_location(
        "image_wheels", ROOT / "scripts" / "image_wheels.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_publishing_runs_on_a_push_to_main_alone() -> None:
    # PyYAML reads the key `on` as True.
    assert _load("publish.yml")[True] == {"push": {"branches": ["main"]}}
    for called in ("image.yml", "sign.yml"):
        # No inputs, so a caller cannot steer what is built or signed.
        assert _load(called)[True] == {"workflow_call": None}, called
    assert _load("sign.yml")["jobs"]["publish"]["if"] == (
        "github.event_name == 'push' && github.ref == 'refs/heads/main'"
    )


def test_only_the_sign_job_holds_a_write_to_packages_or_attestations() -> None:
    holders = set()
    for workflow in _workflows():
        loaded = yaml.safe_load(workflow.read_text(encoding="utf-8"))
        granted = loaded.get("permissions") or {}
        assert not WRITES & set(granted), f"{workflow.name} grants a write at its top"
        for name, job in loaded["jobs"].items():
            for scope, level in (job.get("permissions") or {}).items():
                if scope in WRITES and level == "write":
                    holders.add((workflow.name, name, scope))
    assert holders == {
        ("publish.yml", "publish", "packages"),
        ("publish.yml", "publish", "attestations"),
        ("sign.yml", "publish", "packages"),
        ("sign.yml", "publish", "attestations"),
    }
    assert _load("publish.yml")["jobs"]["publish"]["uses"] == "./.github/workflows/sign.yml"


def test_id_token_reaches_the_test_role_job_and_the_sign_job_alone() -> None:
    holders = {
        (name, job_name)
        for name in IMAGE_WORKFLOWS
        for job_name, job in _load(name)["jobs"].items()
        if (job.get("permissions") or {}).get("id-token") == "write"
    }
    assert holders == {("publish.yml", "aws"), ("publish.yml", "publish"), ("sign.yml", "publish")}
    # ci.yml's call of the build holds no token and no write.
    assert _load("ci.yml")["jobs"]["image"]["permissions"] == {"contents": "read"}
    assert _load("publish.yml")["jobs"]["image"]["permissions"] == {"contents": "read"}
    for job in _load("image.yml")["jobs"].values():
        assert job["permissions"] == {"contents": "read"}


@pytest.mark.parametrize("name", IMAGE_WORKFLOWS)
def test_every_action_is_pinned_and_no_checkout_keeps_its_token(name: str) -> None:
    for job_name, job in _load(name)["jobs"].items():
        if "uses" in job:
            assert job["uses"].startswith("./.github/workflows/"), f"{name}:{job_name}"
            continue
        for step in job["steps"]:
            uses = step.get("uses")
            if uses is None:
                continue
            assert SHA_PIN.fullmatch(uses), f"{name}:{job_name} uses {uses}"
            if uses.startswith("actions/checkout@"):
                assert step["with"]["persist-credentials"] is False, f"{name}:{job_name}"


def test_the_wheels_jobs_setup_uv_step_is_pinned_and_takes_only_these_inputs() -> None:
    """The wheels it builds go into the signed image, so uv comes from the pinned list.

    The job stays green with `require-checksums` removed or misspelled, since GitHub only
    warns about an input an action does not name, and setup-uv before 10.4.0 ignores
    `require-checksums`.
    """
    job = _load("image.yml")["jobs"]["wheels"]
    (step,) = [step for step in job["steps"] if "setup-uv" in step.get("uses", "")]
    # A name changes nothing. `if`, `env` or `continue-on-error` could skip the check.
    assert set(step) - {"name", "id"} == {"uses", "with"}
    assert re.fullmatch(r"astral-sh/setup-uv@[0-9a-f]{40}", step["uses"])
    # Every input is named, so none that supplies another checksum or list, such as
    # `checksum` or `manifest-file`, can join them here.
    assert step["with"] == {
        "version": "latest-known",
        "require-checksums": True,
        "enable-cache": False,
    }


def test_the_image_installs_from_wheels_alone_on_bases_pinned_by_digest() -> None:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    bases = re.findall(r"^FROM (\S+)", text, flags=re.MULTILINE)
    stages = re.findall(r"^FROM \S+ AS (\S+)", text, flags=re.MULTILINE)
    outside = [b for b in bases if b not in stages]
    assert outside and all(re.search(r"@sha256:[0-9a-f]{64}$", b) for b in outside), outside
    installs = re.findall(r"uv pip install\b(?:[^\n]*\\\n)*[^\n]*", text)
    assert len(installs) == 2
    for install in installs:
        for flag in ("--no-build", "--require-hashes", "--no-deps"):
            assert flag in install, install
    assert "COPY" not in text and "ADD" not in text
    ignored = (ROOT / ".dockerignore").read_text(encoding="utf-8").split("\n")
    assert [line for line in ignored if line and not line.startswith("#")] == ["*", "!dist/image/"]


def test_a_git_line_becomes_the_wheel_built_for_it() -> None:
    wheels = _wheels_module()
    export = "\n".join(
        [
            "boto3==1.0 \\",
            "    --hash=sha256:aa",
            "marketlake @ git+https://github.com/l3a0/marketlake@" + "1" * 40,
            "ithildincore[whiteboard] @ git+https://github.com/l3a0/ithildin-core@"
            + "2" * 40
            + " ; python_version >= '3.12'",
        ]
    )
    built = {
        "marketlake": ("marketlake-0.0.0-py3-none-any.whl", "b" * 64),
        "ithildincore": ("ithildincore-0.5.0-py3-none-any.whl", "c" * 64),
        "ithildinruntime": ("ithildinruntime-0.0.0-py3-none-any.whl", "d" * 64),
    }
    assert wheels.pinned(export, built, "ithildinruntime").splitlines() == [
        "boto3==1.0 \\",
        "    --hash=sha256:aa",
        "marketlake @ file:///wheels/marketlake-0.0.0-py3-none-any.whl --hash=sha256:" + "b" * 64,
        "ithildincore @ file:///wheels/ithildincore-0.5.0-py3-none-any.whl"
        " ; python_version >= '3.12' --hash=sha256:" + "c" * 64,
        "ithildinruntime @ file:///wheels/ithildinruntime-0.0.0-py3-none-any.whl"
        " --hash=sha256:" + "d" * 64,
    ]


def test_a_git_line_with_no_wheel_or_no_project_wheel_is_refused() -> None:
    wheels = _wheels_module()
    export = "marketlake @ git+https://github.com/l3a0/marketlake@" + "1" * 40
    project = {"ithildinruntime": ("ithildinruntime-0.0.0-py3-none-any.whl", "d" * 64)}
    with pytest.raises(ValueError, match="marketlake comes from git"):
        wheels.pinned(export, project, "ithildinruntime")
    with pytest.raises(ValueError, match="no wheel was built for the project"):
        wheels.pinned("boto3==1.0", {}, "ithildinruntime")
    # A form the line pattern misses still cannot leave git in the list.
    with pytest.raises(ValueError, match="still names git"):
        wheels.pinned("marketlake@ git+https://example/x", project, "ithildinruntime")


def test_the_lock_names_the_three_packages_with_no_wheel() -> None:
    wheels = _wheels_module()
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    project, git = wheels.sources(lock)
    assert project == "ithildinruntime"
    assert sorted(git) == ["ithildincore", "marketlake"]
    for url, commit in git.values():
        assert url.startswith("https://github.com/l3a0/") and re.fullmatch(r"[0-9a-f]{40}", commit)


def _steps(name: str, job: str) -> list[dict]:
    return _load(name)["jobs"][job]["steps"]


def _runs(name: str, job: str) -> str:
    return "\n".join(step.get("run", "") for step in _steps(name, job))


def test_the_image_is_pushed_only_after_the_aws_suite_and_this_commits_checks_pass() -> None:
    jobs = _load("publish.yml")["jobs"]
    # Exactly these keys, so an `if: always()` or a dropped need fails here.
    assert jobs["publish"] == {
        "needs": ["image", "aws", "checks"],
        "uses": "./.github/workflows/sign.yml",
        "permissions": {"packages": "write", "attestations": "write", "id-token": "write"},
    }
    assert jobs["aws"]["needs"] == "image"
    for name in ("aws", "checks"):
        assert "if" not in jobs[name] and "continue-on-error" not in jobs[name], name
    assert jobs["checks"]["permissions"] == {"contents": "read", "checks": "read"}


def test_the_checks_job_waits_for_every_ci_job_a_push_runs() -> None:
    on_push = [name for name, job in _load("ci.yml")["jobs"].items() if "if" not in job]
    (run,) = [
        step["run"]
        for step in _steps("publish.yml", "checks")
        if "wait_for_checks" in step.get("run", "")
    ]
    assert run.split()[:4] == ["python3", "scripts/wait_for_checks.py", '"$REPO"', '"$SHA"']
    assert run.split()[4:] == on_push
    assert sorted(on_push) == ["docs", "replication", "slow-data", "test"]


def test_sign_pushes_the_runtime_image_image_yml_saved_and_builds_nothing() -> None:
    (download,) = [
        s for s in _steps("sign.yml", "publish") if "download-artifact" in s.get("uses", "")
    ]
    assert download["with"] == {"name": "runtime-image"}
    runs = _runs("sign.yml", "publish")
    assert "docker load --input runtime.tar" in runs
    assert 'docker tag ithildin-runtime:build "$IMAGE:$SHA"' in runs
    assert '[[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]' in runs
    for word in ("docker build", "uv ", "pytest", "pip "):
        assert word not in runs, word
    assert not [s for s in _steps("sign.yml", "publish") if "checkout" in s.get("uses", "")]
    image = _steps("image.yml", "image")
    (upload,) = [s for s in image if s.get("with", {}).get("name") == "runtime-image"]
    assert upload["with"]["path"] == "runtime.tar"
    assert "docker save --output runtime.tar ithildin-runtime:build" in _runs("image.yml", "image")


def test_the_image_is_built_and_checked_for_arm64_on_the_exact_python() -> None:
    for name in IMAGE_WORKFLOWS:
        for job_name, job in _load(name)["jobs"].items():
            if "uses" not in job:
                assert job["runs-on"] == "ubuntu-24.04-arm", f"{name}:{job_name}"
    builds = [line for line in _runs("image.yml", "image").splitlines() if "docker build" in line]
    assert len(builds) == 2
    for line in builds:
        assert "--platform linux/arm64" in line and '--build-arg "PYTHON_VERSION=$python"' in line
    (check,) = [s["run"] for s in _steps("image.yml", "image") if "/check.py" in s.get("run", "")]
    assert check.split() == [
        "docker", "run", "--rm", "--network", "none",
        "--volume", '"$PWD/scripts/image_check.py:/check.py:ro"',
        "--volume", '"$PWD/src/ithildinruntime:/expected:ro"',
        "ithildin-runtime:build", "python", "/check.py", '"$(cat', '.python-version)"', "/expected",
    ]  # fmt: skip
    runs = _runs("image.yml", "image")
    assert "pytest -m aws --collect-only" in runs
    assert '"${runtime%]},"*' in runs
    assert _load("ci.yml")["jobs"]["image"] == {
        "if": "github.event_name != 'push'",
        "uses": "./.github/workflows/image.yml",
        "permissions": {"contents": "read"},
    }


def test_dependabot_proposes_the_bases_and_the_rescan_runs_on_a_schedule() -> None:
    updates = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    assert {"package-ecosystem": "docker", "directory": "/"}.items() <= next(
        u for u in updates["updates"] if u["package-ecosystem"] == "docker"
    ).items()
    rescan = _load("rescan.yml")
    assert rescan[True]["schedule"]
    (scan,) = [s for s in _steps("rescan.yml", "rescan") if "scan-action" in s.get("uses", "")]
    assert scan["with"]["fail-build"] is True and scan["with"]["severity-cutoff"] == "high"
    assert scan["with"]["image"].endswith("@${{ steps.image.outputs.digest }}")
    runs = _runs("rescan.yml", "rescan")
    assert (
        '--signer-workflow "$REPO/.github/workflows/sign.yml" --source-ref refs/heads/main' in runs
    )


def test_each_stage_checks_its_install_and_ends_on_a_user_other_than_root() -> None:
    lines = (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()
    text = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
    stages = re.split(r"^FROM ", text, flags=re.MULTILINE)[2:]
    assert len(stages) == 2
    for stage in stages:
        assert re.findall(r"^USER (\S+)", stage, flags=re.MULTILINE)[-1] == "65534:65534"
        assert stage.count("uv pip install") == stage.count("uv pip check") == 1
    assert 'test -n "$PYTHON_VERSION"' in stages[0]
    assert 'uv python install --no-cache "$PYTHON_VERSION"' in stages[0]
