"""Build the wheels PyPI has no copy of, and the hashed lists the image installs from.

The image installs every package from a wheel, with `uv`'s `--no-build`, so the job
that builds it runs no package's build code. Three packages have no wheel to download.

1. This project itself, which `uv.lock` names as its editable root.
2. `marketlake`, a git dependency at one commit, which the runtime image needs.
3. `ithildincore`, a git dependency at one commit in the dev group, which only the
   test image needs.

So this builds each of them into a wheel, and writes two lists of requirements from
`uv.lock`, each with every hash the lock pins.

1. `requirements.txt`, what the runtime image installs: the project and its runtime
   dependencies.
2. `requirements-test.txt`, what the test image installs on top: the dev group too.

`uv export` writes a git dependency as `name @ git+<url>@<commit>` with no hash. Each
such line becomes `name @ file:///wheels/<file>` with the SHA-256 of the wheel built
here, and the project's own wheel joins both lists the same way. So the image's one
install runs with `--require-hashes`, and installs exactly the files this wrote.

It runs in a job that holds no `id-token` and no write scope, because building a
package from source runs that package's build backend, which `uv build` fetches from
PyPI. Each build reads `scripts/image_build_constraints.txt` with `--require-hashes`, so
the backend and its dependencies are the files that list pins, and a new release of any
of them changes no wheel until a pull request moves it. Docker mounts the output folder
at `/wheels` for the install, so no wheel or list lands in a layer of the image.

Usage: `uv run --no-project python scripts/image_wheels.py <out>`, from the
repository root. It fetches each git dependency from GitHub with git's credential
helpers and prompts off, because both are public.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# The build backend every wheel here is built with, pinned by hash.
BUILD_CONSTRAINTS = ROOT / "scripts" / "image_build_constraints.txt"
# Where the Dockerfile mounts the output folder while it installs.
MOUNT = "/wheels"
# A git dependency's line in `uv export`, with any environment marker after it.
# An extra, such as `[whiteboard]`, is dropped, since `uv export` lists what it adds.
GIT_LINE = re.compile(r"^(?P<name>[A-Za-z0-9._-]+)(?:\[[^\]]*\])? @ git\+\S+(?P<rest>.*)$")


def sources(lock: Mapping) -> tuple[str, dict[str, tuple[str, str]]]:
    """The project's name, and each git dependency's name with its URL and commit."""
    (project,) = [p["name"] for p in lock["package"] if "editable" in p["source"]]
    git = {}
    for package in lock["package"]:
        url = package["source"].get("git")
        if url is None:
            continue
        # uv writes `<url>?rev=<rev>#<commit>`, and the commit is what it resolved.
        address, _, commit = url.partition("#")
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise ValueError(f"{package['name']}'s source names no commit: {url}")
        git[package["name"]] = (address.split("?", 1)[0], commit)
    return project, git


def pinned(export: str, wheels: Mapping[str, tuple[str, str]], project: str) -> str:
    """`export` with each git line, and the project, pinned to a wheel built here.

    `wheels` maps a package's name to its wheel's file name and SHA-256. A git line
    with no wheel is refused, because the install would build it.
    """
    out = []
    for line in export.splitlines():
        match = GIT_LINE.match(line)
        if match is None:
            out.append(line)
            continue
        name = match["name"]
        if name not in wheels:
            raise ValueError(f"{name} comes from git and no wheel was built for it")
        out.append(_wheel_line(name, *wheels[name], match["rest"]))
    if project not in wheels:
        raise ValueError(f"no wheel was built for the project {project}")
    out.append(_wheel_line(project, *wheels[project], ""))
    left = [line for line in out if "git+" in line.split("#", 1)[0]]
    if left:
        raise ValueError(f"a line still names git: {left[0]}")
    return "\n".join(out) + "\n"


def _wheel_line(name: str, file: str, sha256: str, rest: str) -> str:
    return f"{name} @ file://{MOUNT}/{file}{rest} --hash=sha256:{sha256}"


def _run(*command: str, cwd: Path | None = None) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"}
    done = subprocess.run(command, cwd=cwd, env=env, check=True, capture_output=True, text=True)
    return done.stdout


def build_command(source: Path, out: Path) -> list[str]:
    """The `uv build` command for one wheel, with its backend pinned by hash."""
    return [
        "uv", "build", "--wheel", "--out-dir", str(out),
        "--build-constraints", str(BUILD_CONSTRAINTS), "--require-hashes", str(source),
    ]  # fmt: skip


def _build(source: Path, out: Path) -> Path:
    before = set(out.glob("*.whl"))
    _run(*build_command(source, out))
    (made,) = set(out.glob("*.whl")) - before
    return made


def _fetch(url: str, commit: str, into: Path) -> Path:
    _run("git", "init", "--quiet", str(into))
    helper = ["-c", "credential.helper="]
    _run("git", *helper, "fetch", "--quiet", "--depth=1", url, commit, cwd=into)
    _run("git", "checkout", "--quiet", "--detach", commit, cwd=into)
    return into


def _export(*flags: str) -> str:
    return _run(
        "uv", "export", "--frozen", "--no-emit-project", "--no-header", "--no-annotate", *flags,
        cwd=ROOT,
    )  # fmt: skip


def main(argv: list[str]) -> int:
    (out,) = argv
    folder = Path(out).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    project, git = sources(tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8")))
    built = {project: _build(ROOT, folder)}
    with tempfile.TemporaryDirectory() as scratch:
        for name, (url, commit) in sorted(git.items()):
            built[name] = _build(_fetch(url, commit, Path(scratch) / name), folder)
    wheels = {
        name: (path.name, hashlib.sha256(path.read_bytes()).hexdigest())
        for name, path in built.items()
    }
    runtime = pinned(_export("--no-dev"), wheels, project)
    (folder / "requirements.txt").write_text(runtime, encoding="utf-8")
    test = pinned(_export(), wheels, project)
    (folder / "requirements-test.txt").write_text(test, encoding="utf-8")
    for name, (file, sha256) in sorted(wheels.items()):
        print(f"{name}: {file} sha256:{sha256}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
