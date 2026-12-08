"""Stop records written through `host/ithildin_host.py`'s own `stopped`.

The send stage reads these to tell whether another execution instance's runner
is gone, so a test writes them the way the host does, and the host's format
and the reader cannot drift apart.
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
_SPEC = importlib.util.spec_from_file_location(
    "stop_records_host", ROOT / "host" / "ithildin_host.py"
)
assert _SPEC is not None and _SPEC.loader is not None
host = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(host)


def docker(removed: bool):
    """A runner of the host's commands whose Docker removed the container, or did not."""

    def run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        # The host bounds each Docker call with `timeout`, whose three words come first.
        if argv[:1] == ["timeout"]:
            argv = argv[3:]
        if argv[:2] == ["docker", "inspect"]:
            if removed:
                return subprocess.CompletedProcess(argv, 1, "", "Error: No such container: x\n")
            return subprocess.CompletedProcess(argv, 0, "[{}]", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    return run


def stops_of(tmp_path: Path) -> Path:
    """A folder of stop records for execution@1 and execution@2, as the host makes it."""
    stops = tmp_path / "stops"
    for n in (1, 2):
        (stops / f"ithildin-execution@{n}").mkdir(parents=True)
    (tmp_path / "beat").mkdir()
    return stops


def stopped(stops: Path, n: int, invocation: str, removed: bool = True) -> Path:
    """The record the host writes as execution@`n`'s start `invocation` stops."""
    written = host.stopped(
        f"ithildin-execution@{n}.service",
        environ={"INVOCATION_ID": invocation},
        runner=docker(removed),
        stops=stops,
        beats=stops.parent / "beat",
    )
    assert written is not None
    return written


__all__ = ["docker", "host", "stopped", "stops_of"]
