"""The reader of the VM's own load, behind monitoring's `Host` port.

Linux writes `/proc/meminfo` and `/proc/stat` for the whole machine, and neither
is namespaced, so a container reads the VM's figures. Tests hand monitoring's
watch a reader of their own, never the runner's `/proc`, which a parallel suite
keeps busy.
"""

from __future__ import annotations

from pathlib import Path

__all__ = ["ProcHost"]

PROC = Path("/proc")


class ProcHost:
    """Reads `meminfo` and `stat` under `root`, `/proc` on a VM."""

    def __init__(self, root: Path = PROC) -> None:
        self._root = root

    def meminfo(self) -> str:
        return (self._root / "meminfo").read_text()

    def stat(self) -> str:
        return (self._root / "stat").read_text()
