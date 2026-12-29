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

The rules every workflow shares, such as triggers, action pins and
`persist-credentials`, are tests/test_workflow_rules.py's, the workflow lint #322 added
for #32. The cases here hold what is particular to the image's workflows.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
# The workflows whose jobs build, test, push or scan the image.
IMAGE_WORKFLOWS = ("image.yml", "publish.yml", "sign.yml", "rescan.yml")
WRITES = {"packages", "attestations"}


def _release() -> str:
    return (ROOT / ".ubuntu-version").read_text(encoding="utf-8").strip()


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
    # No inputs and no secrets, so a caller cannot steer what is built or signed.
    assert _load("image.yml")[True] == {"workflow_call": None}
    (called,) = _load("sign.yml")[True].values()
    assert set(called) == {"outputs"}
    # Its one output is the digest its own push step returned, which the deploy pins.
    assert called["outputs"] == {
        "digest": {
            "description": "The digest of the runtime image this run pushed and attested.",
            "value": "${{ jobs.publish.outputs.digest }}",
        }
    }
    assert _load("sign.yml")["jobs"]["publish"]["outputs"] == {
        "digest": "${{ steps.push.outputs.digest }}"
    }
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
    assert holders == {
        ("publish.yml", "aws"),
        ("publish.yml", "publish"),
        ("publish.yml", "deploy"),
        ("sign.yml", "publish"),
    }
    # ci.yml's call of the build holds no token and no write.
    assert _load("ci.yml")["jobs"]["image"]["permissions"] == {"contents": "read"}
    assert _load("publish.yml")["jobs"]["image"]["permissions"] == {"contents": "read"}
    for job in _load("image.yml")["jobs"].values():
        assert job["permissions"] == {"contents": "read"}


# The install step, apart from its name, which changes nothing.
INSTALL_UV = {"run": 'scripts/install_uv.sh "$RUNNER_TEMP/uv"'}
# A command that starts uv or uvx, at the start of a line or after a shell separator.
RUNS_UV = re.compile(r"(?:^|[\s;&|(])uvx?\s", flags=re.MULTILINE)


def _is_install_uv(step: dict) -> bool:
    return {k: v for k, v in step.items() if k not in {"name", "id"}} == INSTALL_UV


def _jobs_that_run_uv() -> dict[tuple[str, str], list[dict]]:
    jobs = {}
    for path in _workflows():
        for name, job in (yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]).items():
            steps = job.get("steps") or []
            if any("setup-uv" in step.get("uses", "") for step in steps) or any(
                RUNS_UV.search(step.get("run", "")) for step in steps
            ):
                jobs[(path.name, name)] = steps
    return jobs


def test_every_job_that_runs_uv_installs_the_dockerfiles_uv_first() -> None:
    """Every job runs the uv the image is built with, for #777.

    On 2026-12-16 the jobs that build or test one commit ran three uv versions, and so the
    suite and the image could run different interpreter builds. scripts/install_uv.sh copies
    uv out of the Dockerfile's digest-pinned uv image, so Dependabot's one pull request for
    that line moves every job. A job that skips the install, or runs a uv command in a `run`
    step before it, fails here.
    """
    jobs = _jobs_that_run_uv()
    # The set is named, so a job that stops matching does not drop out of the check unseen.
    assert set(jobs) == {
        ("ci.yml", "test"),
        ("ci.yml", "replication"),
        ("ci.yml", "slow-data"),
        ("image.yml", "wheels"),
        ("promote.yml", "promote"),
    }
    for (workflow, name), steps in jobs.items():
        where = f"{workflow}:{name}"
        assert not [s for s in steps if "setup-uv" in s.get("uses", "")], where
        # No `if`, `env` or `continue-on-error` can skip the install or its checks.
        installs = [i for i, s in enumerate(steps) if _is_install_uv(s)]
        assert len(installs) == 1, where
        first_uv = min(i for i, s in enumerate(steps) if RUNS_UV.search(s.get("run", "")))
        assert installs[0] < first_uv, where
        checkout = [i for i, s in enumerate(steps) if "actions/checkout@" in s.get("uses", "")]
        assert checkout and checkout[0] < installs[0], where


def test_no_action_named_for_uv_runs_in_any_workflow() -> None:
    """An action named for uv, such as astral-sh/setup-uv by a tag or a commit, brings its own."""
    found = [
        f"{path.name}:{name}: {step['uses']}"
        for path in _workflows()
        for name, job in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].items()
        for step in job.get("steps") or []
        if "uv" in step.get("uses", "").split("@")[0].lower()
    ]
    assert found == []


def test_nothing_but_the_install_adds_to_path_in_a_job_that_runs_uv() -> None:
    """A folder added to PATH after the install goes ahead of it, so CI stays green on its uv.

    So in a job that runs uv, no step but the install writes `$GITHUB_PATH` in its own
    `run` text, the job runs in no container, and no step calls a local action, whose own
    steps these tests do not read. These tests read only the workflow text, so any other
    route, such as a remote action like setup-python that adds a folder to PATH, rests on
    review.
    """
    workflows = {
        path.name: yaml.safe_load(path.read_text(encoding="utf-8")) for path in _workflows()
    }
    for (workflow, name), steps in _jobs_that_run_uv().items():
        where = f"{workflow}:{name}"
        job = workflows[workflow]["jobs"][name]
        assert "container" not in job, where
        for step in steps:
            if _is_install_uv(step):
                continue
            assert "GITHUB_PATH" not in step.get("run", ""), f"{where}: {step}"
            assert not step.get("uses", "").startswith("./"), f"{where}: {step}"


def _fake_docker(tmp_path: Path, arch: str, printed: str) -> tuple[Path, Path]:
    """A `docker` on PATH that logs its calls and hands out a uv printing `printed`."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "docker.log"
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "$*" >> "{log}"\n'
        'case "$1" in\n'
        "  pull) ;;\n"
        f"  image) echo {arch} ;;\n"
        "  create) echo cid ;;\n"
        f'  cp) printf \'#!/bin/sh\\necho "{printed}"\\n\' > "$3"; chmod +x "$3" ;;\n'
        "  rm) ;;\n"
        "  *) exit 9 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    return bin_dir, log


def _runner_platform() -> str:
    return {"x86_64": "linux/amd64", "aarch64": "linux/arm64", "arm64": "linux/arm64"}[
        os.uname().machine
    ]


def _install_uv(tmp_path: Path, bin_dir: Path, dockerfile: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    env["GITHUB_PATH"] = str(tmp_path / "github_path")
    return subprocess.run(
        ["bash", str(ROOT / "scripts" / "install_uv.sh"), str(tmp_path / "uv"), str(dockerfile)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _dockerfile_uv() -> tuple[str, str]:
    (line,) = re.findall(
        r"^FROM (ghcr\.io/astral-sh/uv:(\S+)@sha256:[0-9a-f]{64}) AS uv$",
        (ROOT / "Dockerfile").read_text(encoding="utf-8"),
        flags=re.MULTILINE,
    )
    return line


def test_install_uv_copies_the_dockerfiles_uv_by_its_digest(tmp_path: Path) -> None:
    ref, version = _dockerfile_uv()
    bin_dir, log = _fake_docker(tmp_path, _runner_platform(), f"uv {version} (abc 2026-12-11)")
    result = _install_uv(tmp_path, bin_dir, ROOT / "Dockerfile")
    assert result.returncode == 0, result.stderr
    calls = log.read_text(encoding="utf-8").splitlines()
    assert calls == [
        f"pull --quiet {ref}",
        f"image inspect --format {{{{.Os}}}}/{{{{.Architecture}}}} {ref}",
        f"create {ref} /uv",
        f"cp cid:/uv {tmp_path / 'uv' / 'uv'}",
        f"cp cid:/uvx {tmp_path / 'uv' / 'uvx'}",
        "rm cid",
    ]
    assert (tmp_path / "github_path").read_text(encoding="utf-8") == f"{tmp_path / 'uv'}\n"


def test_install_uv_refuses_an_image_for_another_architecture(tmp_path: Path) -> None:
    other = {"linux/amd64": "linux/arm64", "linux/arm64": "linux/amd64"}[_runner_platform()]
    _, version = _dockerfile_uv()
    bin_dir, log = _fake_docker(tmp_path, other, f"uv {version}")
    result = _install_uv(tmp_path, bin_dir, ROOT / "Dockerfile")
    assert result.returncode != 0
    assert f"resolved to {other}" in result.stderr
    assert "create" not in log.read_text(encoding="utf-8")
    assert not (tmp_path / "github_path").exists()


def test_install_uv_refuses_a_uv_that_prints_another_version(tmp_path: Path) -> None:
    _, version = _dockerfile_uv()
    bin_dir, _ = _fake_docker(tmp_path, _runner_platform(), f"uv {version}1 (abc 2026-12-11)")
    result = _install_uv(tmp_path, bin_dir, ROOT / "Dockerfile")
    assert result.returncode != 0
    assert f"names uv {version}" in result.stderr
    assert not (tmp_path / "github_path").exists()


@pytest.mark.parametrize("copies", [0, 2])
def test_install_uv_needs_exactly_one_uv_line(tmp_path: Path, copies: int) -> None:
    ref, version = _dockerfile_uv()
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(f"FROM {ref} AS uv\n" * copies + "FROM ubuntu AS installed\n")
    bin_dir, log = _fake_docker(tmp_path, _runner_platform(), f"uv {version}")
    result = _install_uv(tmp_path, bin_dir, dockerfile)
    assert result.returncode != 0
    assert "exactly one line" in result.stderr
    assert not log.exists()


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
    # The one copy is the release's layer, from a stage of the build, never the context.
    copies = re.findall(r"^(?:COPY|ADD)\b.*$", text, flags=re.MULTILINE)
    assert copies == ["COPY --from=layer --chown=0:0 /layer /usr/lib/ithildin-release"]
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
    assert jobs["checks"]["permissions"] == {"contents": "read", "actions": "read"}


def test_the_checks_job_waits_for_every_required_ci_job_past_its_ceiling() -> None:
    """The names are the ruleset's required checks that ci.yml's jobs report.

    A job ci.yml adds that no ruleset requires, such as an informational one, holds back
    no publish. The time limit sits above every named job's own, so a slow suite is waited
    for rather than read as a failure.
    """
    ci = _load("ci.yml")["jobs"]
    ruleset = json.loads((ROOT / ".github" / "rulesets" / "default.json").read_text("utf-8"))
    (rule,) = [r for r in ruleset["rules"] if r["type"] == "required_status_checks"]
    required = [c["context"] for c in rule["parameters"]["required_status_checks"]]
    named = [name for name in required if name in ci and "if" not in ci[name]]
    (run,) = [
        step["run"]
        for step in _steps("publish.yml", "checks")
        if "wait_for_checks" in step.get("run", "")
    ]
    assert run.split()[:4] == ["python3", "scripts/wait_for_checks.py", '"$REPO"', '"$SHA"']
    assert sorted(run.split()[4:]) == sorted(named) == ["docs", "replication", "slow-data", "test"]
    ceiling = max(ci[name]["timeout-minutes"] for name in named)
    assert _load("publish.yml")["jobs"]["checks"]["timeout-minutes"] >= ceiling + 10


def test_sign_pushes_the_runtime_image_image_yml_saved_and_builds_nothing() -> None:
    (download,) = [
        s for s in _steps("sign.yml", "publish") if "download-artifact" in s.get("uses", "")
    ]
    assert download["with"] == {"name": "runtime-image"}
    runs = _runs("sign.yml", "publish")
    assert "docker load --input runtime.tar" in runs
    (tag,) = [line.split() for line in runs.splitlines() if line.strip().startswith("docker tag")]
    assert tag[2] == "ithildin-runtime:build", tag
    assert re.search(r'\[\[ "\$\{?digest\}?" =~ \^sha256:\[0-9a-f\]\{64\}\$ \]\]', runs)
    for word in ("docker build", "uv ", "pytest", "pip "):
        assert word not in runs, word
    assert not [s for s in _steps("sign.yml", "publish") if "checkout" in s.get("uses", "")]
    image = _steps("image.yml", "image")
    (upload,) = [s for s in image if s.get("with", {}).get("name") == "runtime-image"]
    assert upload["with"]["path"] == "runtime.tar"
    assert "docker save --output runtime.tar ithildin-runtime:build" in _runs("image.yml", "image")


def test_the_image_is_built_and_checked_for_arm64_on_the_exact_python() -> None:
    # The jobs that build, test or push the image, so they run the VM's architecture.
    for name, job_name in [
        ("image.yml", "wheels"),
        ("image.yml", "image"),
        ("publish.yml", "aws"),
        ("sign.yml", "publish"),
    ]:
        assert _load(name)["jobs"][job_name]["runs-on"] == f"ubuntu-{_release()}-arm", job_name
    builds = [line for line in _runs("image.yml", "image").splitlines() if "docker build" in line]
    assert len(builds) == 2
    for line in builds:
        assert "--platform linux/arm64" in line and '--build-arg "PYTHON_VERSION=$python"' in line
    (check,) = [s["run"] for s in _steps("image.yml", "image") if "/check.py" in s.get("run", "")]
    words = check.split()
    # The words that carry the rule, so a hardening flag added beside them passes.
    assert words[:2] == ["docker", "run"] and "--network" in words
    assert words[words.index("--network") + 1] == "none"
    for mount in (
        '"$PWD/scripts/image_check.py:/check.py:ro"',
        '"$PWD/src/ithildinruntime:/expected:ro"',
    ):
        assert words[words.index(mount) - 1] == "--volume", mount
    at = words.index("ithildin-runtime:build")
    assert words[at + 1 :] == [
        "python",
        "/check.py",
        '"$(cat',
        '.python-version)"',
        '"$(cat',
        '.ubuntu-version)"',
        "/expected",
    ]
    runs = _runs("image.yml", "image")
    assert "pytest -m aws --collect-only" in runs
    assert '"${runtime%]},"*' in runs
    assert _load("ci.yml")["jobs"]["image"] == {
        "if": "github.event_name != 'push'",
        "uses": "./.github/workflows/image.yml",
        "permissions": {"contents": "read"},
    }


def test_the_suite_runs_on_the_vms_architecture_and_restores_only_its_own_run() -> None:
    jobs = _load("ci.yml")["jobs"]
    for name in ("test", "replication", "slow-data"):
        assert jobs[name]["runs-on"] == f"ubuntu-{_release()}-arm", name
    # The cached run's own key holds the machine, so a copy from the other architecture is
    # never used, and one restored in place of this one's own builds the run again.
    for name in ("test", "replication"):
        caches = [s for s in jobs[name]["steps"] if "actions/cache@" in s.get("uses", "")]
        (cache,) = [s for s in caches if s["with"]["path"] == ".pytest_cache/d/replication"]
        prefix = "replication-${{ runner.arch }}-"
        assert cache["with"]["key"].startswith(prefix), name
        assert cache["with"]["restore-keys"] == prefix, name


def test_dependabot_proposes_the_bases_and_the_rescan_runs_on_a_schedule() -> None:
    updates = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    docker = next(u for u in updates["updates"] if u["package-ecosystem"] == "docker")
    assert {"package-ecosystem": "docker", "directory": "/"}.items() <= docker.items()
    # The base follows the VM's release, so Dependabot proposes digests and no new release.
    # It names an image by its path without the registry, so the entry must be the base's own.
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    (base,) = re.findall(r"^FROM [^/\s]+\.[^/\s]+/(\S*ubuntu):", dockerfile, re.MULTILINE)
    assert {
        "dependency-name": base,
        "update-types": ["version-update:semver-major", "version-update:semver-minor"],
    } in docker["ignore"]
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
    parts = re.split(r"^FROM ", text, flags=re.MULTILINE)[1:]
    stages = {re.match(r"\S+ AS (\S+)", part)[1]: part for part in parts}
    assert list(stages) == ["uv", "installed", "layer", "runtime", "test"]
    for name in ("installed", "test"):
        assert stages[name].count("uv pip install") == stages[name].count("uv pip check") == 1
    # The layer stage installs nothing, and the runtime adds only the layer to what it installed.
    for name in ("layer", "runtime"):
        assert "uv " not in stages[name] and "apt-get" not in stages[name]
    for name in ("runtime", "test"):
        assert re.findall(r"^USER (\S+)", stages[name], flags=re.MULTILINE)[-1] == "65534:65534"
    assert stages["runtime"].startswith("installed AS runtime")
    assert stages["test"].startswith("runtime AS test")
    assert 'test -n "$PYTHON_VERSION"' in stages["installed"]
    assert 'uv python install --no-cache "$PYTHON_VERSION"' in stages["installed"]
    # One layer upgrades the base's packages, from archive lists that all arrived.
    (system,) = re.findall(r"^RUN apt-get(?:[^\n]*\\\n)*[^\n]*", stages["installed"], re.MULTILINE)
    steps = [" ".join(step.split()) for step in system.replace("\\\n", " ").split("&&")]
    assert steps[:2] == ["RUN apt-get update --error-on=any", "apt-get upgrade --yes"]


# -- the steps' own shell, run under bash with stand-in commands ---------------------

STAND_IN_DOCKER = """#!/bin/bash
echo "docker $*" >> "$CALLS"
case "$1 $2" in
  "image inspect") last="${@: -1}"
    if [[ "$last" == *:test ]]; then echo "$FAKE_TEST"; else echo "$FAKE_RUNTIME"; fi ;;
  "run "*) echo "$FAKE_OUT" ;;
  "login "*) cat >/dev/null ;;
  "pull "*) exit "${FAKE_PULL:-0}" ;;
esac
"""
STAND_IN_GH = """#!/bin/bash
echo "gh $*" >> "$CALLS"
exit "${FAKE_VERIFY:-0}"
"""


def _step(name: str, job: str, title: str) -> dict:
    (step,) = [s for s in _steps(name, job) if s.get("name") == title]
    return step


def _bash(body: str, tmp_path: Path, **env: str) -> int:
    """Run a step's `run:` text as GitHub does for bash, with docker and gh stood in."""
    import subprocess

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, text in (("docker", STAND_IN_DOCKER), ("gh", STAND_IN_GH)):
        (bin_dir / name).write_text(text, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    output, calls = tmp_path / "output", tmp_path / "calls"
    output.write_text("", encoding="utf-8")
    calls.write_text("", encoding="utf-8")
    environment = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    environment.update(GITHUB_OUTPUT=str(output), CALLS=str(calls), **env)
    done = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", body],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode


def test_no_step_of_the_image_workflows_may_fail_or_be_skipped() -> None:
    for name in IMAGE_WORKFLOWS:
        for job_name, job in _load(name)["jobs"].items():
            assert "continue-on-error" not in job, f"{name}:{job_name}"
            for step in job.get("steps", []):
                assert "continue-on-error" not in step, f"{name}:{job_name}:{step}"
    for title in (
        "Check the runtime image from inside it",
        "Check the test image extends the runtime image",
        "Collect the aws suite in the test image",
    ):
        assert "if" not in _step("image.yml", "image", title), title
    (wait,) = [s for s in _steps("publish.yml", "checks") if "wait_for_checks" in s.get("run", "")]
    assert "if" not in wait
    assert wait["env"]["SHA"] == "${{ github.sha }}"
    assert wait["env"]["REPO"] == "${{ github.repository }}"
    # GitHub names a check by a job's `name` where one is set, and the gate reads names.
    ci = _load("ci.yml")["jobs"]
    assert not [n for n in ("test", "replication", "slow-data", "docs") if "name" in ci[n]]


def test_only_a_push_saves_the_test_image_and_every_run_saves_the_runtime_image() -> None:
    image = _steps("image.yml", "image")
    test_steps = [
        s
        for s in image
        if "test.tar" in s.get("run", "") or s.get("with", {}).get("name") == "test-image"
    ]
    assert len(test_steps) == 2
    assert all(s["if"] == "github.event_name == 'push'" for s in test_steps)
    (runtime,) = [s for s in image if s.get("with", {}).get("name") == "runtime-image"]
    assert "if" not in runtime


@pytest.mark.parametrize(
    ("test_layers", "passes"),
    [
        ('["sha256:a","sha256:b","sha256:c"]', True),
        ('["sha256:a","sha256:b"]', False),
        ('["sha256:a","sha256:x","sha256:c"]', False),
        ('["sha256:ab","sha256:b","sha256:c"]', False),
    ],
)
def test_the_layer_check_passes_only_a_test_image_that_extends_the_runtime(
    tmp_path: Path, test_layers: str, passes: bool
) -> None:
    body = _step("image.yml", "image", "Check the test image extends the runtime image")["run"]
    code = _bash(body, tmp_path, FAKE_RUNTIME='["sha256:a","sha256:b"]', FAKE_TEST=test_layers)
    assert (code == 0) is passes


@pytest.mark.parametrize(
    ("collected", "passes"),
    [
        ("45/12874 tests collected (12829 deselected) in 9.01s", True),
        ("no tests collected (12874 deselected) in 9.00s", False),
        ("12874 tests collected in 9.00s", False),
        ("", False),
    ],
)
def test_the_collect_step_passes_only_a_selection_of_the_aws_suite(
    tmp_path: Path, collected: str, passes: bool
) -> None:
    body = _step("image.yml", "image", "Collect the aws suite in the test image")["run"]
    assert (_bash(body, tmp_path, FAKE_OUT=collected) == 0) is passes
    # The same options as the aws job, less its credentials, and with no network.
    (call,) = (tmp_path / "calls").read_text().splitlines()
    for option in (
        "--network none",
        f"--user {os.getuid()}:{os.getgid()}",
        "--env PYTHONPATH=/src/src",
        "--env HOME=/tmp",
        "--workdir /src",
        "ithildin-runtime:test pytest -m aws --collect-only",
    ):
        assert option in call, option
    assert "AWS_" not in call


@pytest.mark.parametrize(
    ("fakes", "passes"),
    [
        ({"FAKE_RUNTIME": "ghcr.io/x@sha256:" + "a" * 64}, True),
        ({"FAKE_RUNTIME": "ghcr.io/x@sha256:" + "a" * 64, "FAKE_VERIFY": "1"}, False),
        ({"FAKE_RUNTIME": ""}, False),
        ({"FAKE_RUNTIME": "ghcr.io/x@sha256:" + "a" * 64, "FAKE_PULL": "1"}, False),
        ({"FAKE_RUNTIME": "ghcr.io/x@sha256:" + "a" * 63}, False),
    ],
)
def test_the_rescan_scans_only_an_attested_digest(
    tmp_path: Path, fakes: dict, passes: bool
) -> None:
    step = _step(
        "rescan.yml",
        "rescan",
        "Pull the image this ref's head published, and check its attestation",
    )
    env = {"REPOSITORY": "ghcr.io/x", "SHA": "b" * 40, "REF": "refs/heads/main"}
    env.update(GH_TOKEN="t", ACTOR="a", REPO="l3a0/ithildin-runtime", **fakes)
    assert (_bash(step["run"], tmp_path, **env) == 0) is passes
    if passes:
        assert (tmp_path / "output").read_text().strip() == "digest=sha256:" + "a" * 64
        calls = (tmp_path / "calls").read_text().splitlines()
        image = "ghcr.io/x:" + "b" * 40
        assert any(c.startswith("docker pull") and c.endswith(image) for c in calls)
        assert any(c.startswith("docker image inspect") and c.endswith(image) for c in calls)
        # Logged in until gh has read the registry: no logout in this step at all.
        assert not [c for c in calls if "logout" in c]
        (verify,) = [c.split() for c in calls if c.startswith("gh attestation verify")]
        assert verify[3] == "oci://ghcr.io/x@sha256:" + "a" * 64
        for flag, value in (
            ("--repo", "l3a0/ithildin-runtime"),
            ("--signer-workflow", "l3a0/ithildin-runtime/.github/workflows/sign.yml"),
            ("--source-ref", "refs/heads/main"),
        ):
            assert verify[verify.index(flag) + 1] == value, flag


def test_the_rescan_logs_out_after_the_attestation_and_before_the_scan() -> None:
    steps = _steps("rescan.yml", "rescan")
    login = next(i for i, s in enumerate(steps) if "docker login" in s.get("run", ""))
    verify = next(i for i, s in enumerate(steps) if "gh attestation verify" in s.get("run", ""))
    logout = [i for i, s in enumerate(steps) if "docker logout" in s.get("run", "")]
    scan = next(i for i, s in enumerate(steps) if "scan-action" in s.get("uses", ""))
    assert login == verify and logout == [verify + 1] and scan == verify + 2
    (scan_step,) = [s for s in steps if "scan-action" in s.get("uses", "")]
    assert scan_step["with"]["only-fixed"] is True


def test_the_test_image_sets_no_pytest_variable() -> None:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert not re.search(r"^\s*(ENV|ARG)\b[^\n]*PYTEST", text, flags=re.MULTILINE)
