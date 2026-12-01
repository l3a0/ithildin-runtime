"""The load alarms: near the 1x limit, and at the level where the rewrite's planning starts.

design.md's `## Design for 10x, plan the rewrite before 100x, build at 1x` asks
for the measure of load, and an alarm before it reaches the limit the first
build carries, from the first build. Monitoring's watch pages each of two kinds
of finding, and a measure that cannot be read pages too, never reading as zero.

1. **What the release fixes.** The day's decisions, the portfolios in an
   environment and the deployments on a VM group come from the plan and the
   release's table. `runtime/deployment.py`'s `release_load` turns them into
   `LoadFinding`s, and the watch pages them once, at its first tick.
2. **What the VM measures.** The watch reads `/proc/meminfo` and `/proc/stat`
   through a `Host`, on each tick, and judges them here.
   - Memory use is 1 less `MemAvailable` over `MemTotal`, because `MemFree`
     counts the page cache as used. It pages past `MEMORY_LIMIT`.
   - CPU is judged against the machine's baseline, not its whole. 07-deployment.md
     names `t4g.medium`, whose baseline is 20% of each vCPU, and a T4g runs in
     unlimited mode by default, so a VM held above its baseline spends its credits
     and then bills for more. So CPU averaged over `CPU_WINDOW` pages past 75% of
     the baseline, 15% of the VM. The hour is the window credits are earned in,
     and it keeps a short burst from paging.

Neither file is namespaced, so inside monitoring's container both give the whole
VM's figures.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

__all__ = [
    "CPU_BASELINE",
    "CPU_LIMIT",
    "CPU_WINDOW",
    "MEMORY_LIMIT",
    "NEAR",
    "Host",
    "LoadFinding",
    "cpu_times",
    "memory_of",
]

# The share of a limit at which load "nears" it, as design.md's 1x alarm says.
NEAR = 0.75
MEMORY_LIMIT = NEAR
# The baseline of `t4g.medium`, the machine 07-deployment.md names, as a share of each vCPU
# (https://aws.amazon.com/ec2/instance-types/t4/, read 2026-11-30). A change of machine type
# changes it in the same pull request.
CPU_BASELINE = 0.20
CPU_LIMIT = NEAR * CPU_BASELINE
CPU_WINDOW = timedelta(hours=1)


class Host(Protocol):
    """The port that reads the VM's own load, `/proc/meminfo` and `/proc/stat` on Linux."""

    def meminfo(self) -> str: ...

    def stat(self) -> str: ...


@dataclass(frozen=True)
class LoadFinding:
    """One measure of load the release fixes, past its limit, which the watch pages once.

    `planning` says it is at the rewrite's planning level rather than near the 1x
    limit. `parameter` and `level` name its claim. A `lasting` one is claimed under
    `load/`, where its claim outlives every run and release, and any other under
    the run's pages. `reason` names the measure, its value and its limit.
    """

    planning: bool
    parameter: str
    level: str
    reason: str
    lasting: bool


def memory_of(meminfo: str) -> tuple[int, int]:
    """`MemTotal` and `MemAvailable` in kB, or a `ValueError` where either is missing or bad."""
    found: dict[str, int] = {}
    for line in meminfo.splitlines():
        name, _, rest = line.partition(":")
        if name in ("MemTotal", "MemAvailable"):
            parts = rest.split()
            if len(parts) != 2 or parts[1] != "kB" or not parts[0].isdigit():
                raise ValueError(f"/proc/meminfo's {name} line is {line!r}")
            found[name] = int(parts[0])
    if set(found) != {"MemTotal", "MemAvailable"}:
        raise ValueError(f"/proc/meminfo holds {sorted(found)} of MemTotal and MemAvailable")
    total, available = found["MemTotal"], found["MemAvailable"]
    if total <= 0 or available > total:
        raise ValueError(f"/proc/meminfo says {available} kB of {total} kB are available")
    return total, available


def cpu_times(stat: str) -> tuple[int, int]:
    """The VM's busy and total CPU time since boot, in clock ticks, from `/proc/stat`'s `cpu` line.

    Busy is user, nice, system, irq and softirq. Total adds idle, iowait and steal.
    guest and guest_nice are already inside user and nice, so neither counts again.
    """
    for line in stat.splitlines():
        parts = line.split()
        if parts and parts[0] == "cpu":
            fields = parts[1:9]
            if len(fields) < 8 or not all(f.isdigit() for f in fields):
                raise ValueError(f"/proc/stat's cpu line is {line!r}")
            user, nice, system, idle, iowait, irq, softirq, steal = map(int, fields)
            busy = user + nice + system + irq + softirq
            return busy, busy + idle + iowait + steal
    raise ValueError("/proc/stat holds no cpu line")
