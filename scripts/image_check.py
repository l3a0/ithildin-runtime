"""Check a runtime image from inside it, before anything saves or publishes it.

.github/workflows/image.yml runs this in the `runtime` image it just built, with no
network, as `python /check.py <python version>`. It fails on the first of these that
does not hold.

1. The interpreter is the version .python-version pins, which the workflow passes in.
2. The container runs as a user other than root.
3. The runtime is installed from its wheel in /opt/venv, the folder the image's PATH
   names.
4. Every command the project's wheel declares is on PATH, and its entry point loads.
5. `journalctl` runs and is systemd 255 or later, which the host's journal reads need.

Standard library only, so it needs nothing the image does not already hold.
"""

from __future__ import annotations

import importlib.metadata
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

VENV = Path("/opt/venv")
LEAST_SYSTEMD = 255


def main(argv: list[str]) -> int:
    (wanted,) = argv
    found = f"{sys.version_info.major}.{sys.version_info.minor}"
    if found != wanted.strip():
        return _fail(f"the image runs Python {found}, and .python-version pins {wanted.strip()}")
    if os.getuid() == 0:
        return _fail("the image's default user is root")
    runtime = importlib.metadata.distribution("ithildinruntime")
    where = Path(runtime.locate_file("")).resolve()
    if VENV.resolve() not in where.parents:
        return _fail(f"the runtime is installed at {where}, outside {VENV}")
    commands = [e for e in runtime.entry_points if e.group == "console_scripts"]
    if not commands:
        return _fail("the runtime's wheel declares no command")
    for entry in commands:
        path = shutil.which(entry.name)
        if path is None or Path(path).parent != VENV / "bin":
            return _fail(f"{entry.name} is not on PATH from {VENV / 'bin'}: {path}")
        entry.load()
    version = subprocess.run(
        ["journalctl", "--version"], check=True, capture_output=True, text=True
    ).stdout
    match = re.match(r"systemd (\d+)", version)
    if match is None or int(match[1]) < LEAST_SYSTEMD:
        return _fail(f"journalctl is not systemd {LEAST_SYSTEMD} or later: {version!r}")
    names = ", ".join(sorted(e.name for e in commands))
    print(f"Python {found}, {len(commands)} commands ({names}), journalctl systemd {match[1]}")
    return 0


def _fail(message: str) -> int:
    print(f"::error::{message}")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
