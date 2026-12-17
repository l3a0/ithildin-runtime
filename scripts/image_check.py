"""Check a runtime image from inside it, before anything saves or publishes it.

.github/workflows/image.yml runs this in the `runtime` image it just built, with no
network, as `python /check.py <python version> <ubuntu release> /expected`. The first
argument is what .python-version pins, the second is what .ubuntu-version names as the
VM's release, and /expected is the commit's `src/ithildinruntime`, mounted read only. It
prints every check that fails, and exits 1 when any does.

1. The interpreter is exactly the release .python-version pins, the release the runner
   jobs in ci.yml run the suite on, in the arm64 build the image's uv picks.
2. The container's default user is not root.
3. The runtime is installed in /opt/venv, the folder the image's PATH names.
4. The installed package holds exactly the commit's files under `src/ithildinruntime`,
   byte for byte, so a wheel that dropped a data file, such as `data/splits.csv`, fails.
5. Every command the project's wheel declares is on PATH from /opt/venv, and its entry
   point loads.
6. Nothing from the dev group, no installer or git, and no `pebble`, the service manager
   the Ubuntu base carries and the Dockerfile removes, reached the runtime image.
7. The image's /etc/os-release names the VM's release.
8. `journalctl` runs and is the systemd major that release ships, the one that writes
   the VM's journal, which the forwarder reads from a read-only mount. A newer major
   fails as an older one does, because only the VM's own major is to be tested against
   a real journal, by #320's units check on a runner of the VM's release.
9. The release's layer at /usr/lib/ithildin-release holds exactly the files the installed
   package's `runtime/units.py` writes for it, byte for byte, each a regular file or folder
   owned by root that no other user can write. The VM's pin step installs those files as
   root, so a layer the image's own code did not write must not reach a VM.

Standard library only, so it needs nothing the image does not already hold.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.util
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path

VENV = Path("/opt/venv")
OS_RELEASE = Path("/etc/os-release")
# The systemd major each Ubuntu release ships and keeps through its updates. A release
# .ubuntu-version may name is listed here, so moving the platform changes that one file.
# 26.04's is the 259.9 that the image Dependabot built on it in PR #339 printed, and
# 24.04's the 255.4 the image check printed on PR #349's first run, on 24.04.
SYSTEMD = {"24.04": 255, "26.04": 259}
# What only the dev group, the build or the Ubuntu base brings, which the runtime image
# must not hold.
DEV_MODULES = ("pytest", "moto", "ruff", "ithildincore")
TOOLS = ("uv", "pip", "git", "pebble")
# Where the image holds the release's layer, runtime/units.py's LAYER.
LAYER = Path("/usr/lib/ithildin-release")
# The user and group that must own every path in the layer: root's.
LAYER_OWNER = (0, 0)


def _version() -> str:
    return platform.python_version()


def _uid() -> int:
    return os.getuid()


def _runtime() -> importlib.metadata.Distribution:
    return importlib.metadata.distribution("ithildinruntime")


def _which(name: str) -> str | None:
    return shutil.which(name)


def _importable(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


def _os_release() -> str:
    # A missing file reads as one that names no release, so the check reports it beside
    # every other problem rather than ending in a traceback.
    try:
        return OS_RELEASE.read_text(encoding="utf-8")
    except OSError:
        return ""


def _journalctl() -> str:
    return subprocess.run(
        ["journalctl", "--version"], check=True, capture_output=True, text=True
    ).stdout


def _files(folder: Path) -> dict[str, str]:
    """Each file under `folder` but bytecode caches, with its SHA-256."""
    return {
        path.relative_to(folder).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(folder.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    }


def _layer_problems(layer: Path, wanted: dict[str, str]) -> list[str]:
    """What is wrong with the image's release layer against the files its package writes."""
    if not layer.is_dir() or layer.is_symlink():
        return [f"the image holds no release layer folder at {layer}"]
    found = []
    have: dict[str, bytes] = {}
    for path in sorted(layer.rglob("*")):
        name = path.relative_to(layer).as_posix()
        info = path.lstat()
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            found.append(f"the release layer's {name} is not a regular file or folder")
            continue
        if (info.st_uid, info.st_gid) != LAYER_OWNER or info.st_mode & 0o022:
            found.append(f"the release layer's {name} is not root's alone to write")
        if path.is_file():
            have[name] = path.read_bytes()
    want = {name: text.encode() for name, text in wanted.items()}
    if have != want:
        differ = sorted(n for n in have.keys() | want.keys() if have.get(n) != want.get(n))
        found.append(f"the release layer differs from what the package writes in {differ[:5]}")
    return found


def _release_files() -> dict[str, str]:
    from ithildinruntime.runtime.units import release_files

    return release_files()


def _release_id(text: str) -> str | None:
    """The VERSION_ID an os-release file names, without its quotes."""
    match = re.search(r'^VERSION_ID="?([^"\n]*)"?$', text, re.MULTILINE)
    return None if match is None else match[1]


def problems(wanted: str, release: str, expected: Path) -> list[str]:
    """Every check above that fails, each as one sentence."""
    found = []
    if _version() != wanted.strip():
        found.append(
            f"the image runs Python {_version()}, and .python-version pins {wanted.strip()}"
        )
    if _uid() == 0:
        found.append("the image's default user is root")
    runtime = _runtime()
    installed = Path(runtime.locate_file("")).resolve() / "ithildinruntime"
    if VENV.resolve() not in installed.parents:
        found.append(f"the runtime is installed at {installed}, outside {VENV}")
    have, want = _files(installed), _files(expected)
    if not want:
        found.append(f"{expected} holds no file to compare the runtime with")
    elif have != want:
        differ = sorted(n for n in have.keys() | want.keys() if have.get(n) != want.get(n))
        found.append(f"the installed runtime differs from the commit's in {differ[:5]}")
    commands = [e for e in runtime.entry_points if e.group == "console_scripts"]
    if not commands:
        found.append("the runtime's wheel declares no command")
    for entry in commands:
        path = _which(entry.name)
        if path is None or Path(path).parent != VENV / "bin":
            found.append(f"{entry.name} is not on PATH from {VENV / 'bin'}: {path}")
            continue
        try:
            entry.load()
        except Exception as error:  # noqa: BLE001 - any failure to load fails the image
            found.append(f"{entry.name}'s entry point does not load: {error!r}")
    found.extend(
        f"{name}, from the dev group, imports" for name in DEV_MODULES if _importable(name)
    )
    found.extend(f"{tool} is on PATH: {_which(tool)}" for tool in TOOLS if _which(tool))
    release = release.strip()
    named = _release_id(_os_release())
    if named is None:
        found.append(f"the image's {OS_RELEASE} names no VERSION_ID")
    elif named != release:
        found.append(f"the image is Ubuntu {named}, and .ubuntu-version names {release}")
    version = _journalctl()
    match = re.match(r"systemd (\d+)", version)
    major = SYSTEMD.get(release)
    if major is None:
        found.append(f"no systemd major is listed for Ubuntu {release} in SYSTEMD")
    elif match is None or int(match[1]) != major:
        found.append(
            f"journalctl is not systemd {major}, which Ubuntu {release} ships: {version!r}"
        )
    found.extend(_layer_problems(LAYER, _release_files()))
    return found


def main(argv: list[str]) -> int:
    wanted, release, expected = argv
    found = problems(wanted, release, Path(expected))
    print(f"The image is Ubuntu {_release_id(_os_release())}, with {_journalctl().strip()}")
    for problem in found:
        print(f"::error::{problem}")
    if found:
        return 1
    print(
        f"Python {_version()}, the commit's runtime files, its commands, journalctl and the"
        " release layer pass"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
