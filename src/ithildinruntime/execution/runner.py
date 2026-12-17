"""Who runs a send stage, and whether that runner is gone.

Shadow and paper each run two execution instances on one VM, and both can start
one decision's send. The send stage's claim names the runner that wrote it, so
the second instance can tell a runner still sending from one that died. A live
runner keeps its stage, and the second instance waits for its result. A runner
that is gone halts the decision, as docs/design.md's
`### Rule 9, fifth item: who takes over a dead send stage` says.

The runner is five facts the host hands each execution container, which
`runtime/settings.py` reads from the environment.

1. `vm`, the EC2 instance id, which the provisioning step writes to a file only
   root reads, and the unit's start command reads.
2. `boot`, the boot id Linux writes fresh at each boot.
3. `container`, the container's name, `ithildin-execution-<n>`.
4. `invocation`, the id systemd gives each start of the unit.
5. `restart_count`, the unit's count of restarts at that start.

Whether a claim's runner is gone is read from these facts, from the stop
record `host/ithildin_host.py stopped` writes once it has removed a container,
and from the list of ended VMs `host/ithildin_provision.py ended` keeps.

1. **Every fact must be there.** A fact counts only when it is set and well
   formed on the claim and on the reader, and the record's facts likewise.
   Otherwise the runner reads as alive. An empty value never matches another.
2. **A claim's runner is gone in four cases.**
   1. Its VM is this one and its boot is not, because a VM runs one boot at a time.
   2. Its VM, boot and container are this one's, and its invocation is not.
      Docker refuses a second container of one name, and the unit removes a
      leftover before it starts, so this needs no record.
   3. Its VM and boot are this one's, its container is another, and that
      unit's folder of stop records holds a record whose invocation is the
      claim's and which says the container is removed.
   4. Its VM is another, and the list of ended VMs names it. The host writes a
      VM there only once the Auto Scaling group's own record says its
      termination succeeded, and an instance id is never used again.
3. **Anything else reads as alive.** That includes a claim with no runner
   fields, such as one an older release wrote, a folder that cannot be read, a
   missing record, and a claim from another VM the list does not name. A VM
   that started beside it, or one that has gone quiet, is no proof.

The reader lists only the files whose names end in the claim's first 8
invocation characters, reads at most `RECORD_CAP` bytes of each, parses it as
JSON, and uses only the invocation, the container and whether it was removed. A file over the
cap reads as alive. No field of a record goes into a halt, an alarm, a log line
or the claim. The list of ended VMs is read the same way, through no link and
to at most `ENDED_CAP` bytes, and one that is missing, cannot be read, is over
the cap or holds any line that is no instance id names no VM at all.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from ithildinruntime.core import CodecError, decode, is_name

__all__ = [
    "CLAIM_FORMAT",
    "ENDED_CAP",
    "RECORD_CAP",
    "Claim",
    "Runner",
    "claim_of",
    "ended_vms",
    "gone",
    "read_claim",
]

# The format of the send stage's claim. A claim with no format is one an older release
# wrote, `{"token", "writer"}`, which names no runner.
CLAIM_FORMAT = 1
# The most bytes of one stop record the reader reads. A record holds the end of its start's
# journal, 40 lines with no cap on each, so a record past this reads as alive.
RECORD_CAP = 256 * 1024
# The most bytes of the list of ended VMs the reader reads. The host writes at most 100 ids of
# 20 bytes with their line ends, since it reads that many of the group's activities.
ENDED_CAP = 16 * 1024

# An EC2 instance id, as IMDS gives it.
_VM = re.compile(r"i-[0-9a-f]{8,17}")
_CONTAINER = re.compile(r"ithildin-execution-([1-9][0-9]{0,2})")
# systemd's invocation id: 128 bits as 32 lowercase hex digits.
_INVOCATION = re.compile(r"[0-9a-f]{32}")
# How many of an invocation's characters a stop record's file name carries.
_NAMED = 8


@dataclass(frozen=True)
class Runner:
    """The process that runs a send stage, as the host hands its container the facts.

    A fact the host did not hand in, or handed in malformed, is `None` or fails
    its pattern, and `whole` is then false. `restart_switch` is the position of
    execution's restart switch the unit read at this start, which no claim
    carries and `whole` does not judge: `runtime.restarts` reads it.
    """

    vm: str | None
    boot: str | None
    container: str | None
    invocation: str | None
    restart_count: int | None
    restart_switch: str | None = None

    @property
    def missing(self) -> tuple[str, ...]:
        """The name of each fact that is not set and well formed, never its value."""
        return _missing(self.vm, self.boot, self.container, self.invocation, self.restart_count)

    @property
    def whole(self) -> bool:
        return not self.missing


@dataclass(frozen=True)
class Claim:
    """The send stage's claim on a decision, which one call alone may hold.

    `token` is drawn for each call, so a second call in one process never reads
    the first one's claim as its own. `handler` is the process's writer, the one
    its account journals under. The runner's fields are all set where the
    process knew every fact of its runner, and all `None` otherwise.
    """

    format: int
    token: str
    handler: str
    vm: str | None
    boot: str | None
    container: str | None
    invocation: str | None
    restart_count: int | None

    @property
    def runner(self) -> Runner:
        return Runner(self.vm, self.boot, self.container, self.invocation, self.restart_count)


def claim_of(token: str, handler: str, runner: Runner | None) -> Claim:
    """The claim a call writes: its runner's fields where every one is known, and none otherwise."""
    if runner is None or not runner.whole:
        return Claim(CLAIM_FORMAT, token, handler, None, None, None, None, None)
    return Claim(
        CLAIM_FORMAT,
        token,
        handler,
        runner.vm,
        runner.boot,
        runner.container,
        runner.invocation,
        runner.restart_count,
    )


def read_claim(data: bytes) -> Claim | None:
    """The claim `data` holds, or `None` for one of an older release or any other form."""
    try:
        claim = decode(data, Claim)
    except (CodecError, ValueError, TypeError):
        return None
    return claim if claim.format == CLAIM_FORMAT else None


def gone(
    claim: Claim | None, here: Runner | None, stops: Path | None, ended: Path | None = None
) -> bool:
    """Whether `claim`'s runner is gone, as read from this runner, `here`, and the stop records.

    `stops` is the folder that holds each execution instance's folder of stop
    records, and `ended` the host's list of the VMs the group has ended.
    Anything this cannot prove gone reads as alive.
    """
    if claim is None or here is None or not here.whole:
        return False
    there = claim.runner
    if not there.whole:
        return False
    if there.vm != here.vm:
        return there.vm in (ended_vms(ended) or ())
    if there.boot != here.boot:
        return True
    if there.container == here.container:
        return there.invocation != here.invocation
    return stops is not None and _removed(there, stops)


def ended_vms(path: Path | None) -> frozenset[str] | None:
    """Each VM the host's list at `path` names, or `None` where no whole list can be read."""
    data = None if path is None else _bytes(path, ENDED_CAP)
    if data is None:
        return None
    try:
        *lines, rest = data.decode("ascii").split("\n")
    except UnicodeDecodeError:
        return None
    if rest or not all(_VM.fullmatch(line) for line in lines):
        return None
    return frozenset(lines)


def _removed(there: Runner, stops: Path) -> bool:
    """Whether `there`'s unit's folder holds a record that its container was removed."""
    assert there.container is not None and there.invocation is not None
    match = _CONTAINER.fullmatch(there.container)
    if match is None:
        return False
    folder = stops / f"ithildin-execution@{match.group(1)}"
    suffix = f"-{there.invocation[:_NAMED]}.json"
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return False
    for name in names:
        if not name.endswith(suffix):
            continue
        record = _record(folder / name)
        if (
            record is not None
            and record.get("invocation") == there.invocation
            and record.get("container") == there.container
            and record.get("removed") is True
        ):
            return True
    return False


def _bytes(path: Path, cap: int) -> bytes | None:
    """What `path` holds, read through no link and to at most `cap` bytes, or `None`."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as file:
            data = file.read(cap + 1)
    except OSError:
        return None
    return None if len(data) > cap else data


def _record(path: Path) -> dict[str, object] | None:
    """The record at `path`, read as `_bytes` reads it to `RECORD_CAP`, or `None`."""
    data = _bytes(path, RECORD_CAP)
    if data is None:
        return None
    try:
        record = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        return None
    return record if isinstance(record, dict) else None


def _missing(
    vm: object, boot: object, container: object, invocation: object, restart_count: object
) -> tuple[str, ...]:
    checks = (
        ("vm", isinstance(vm, str) and _VM.fullmatch(vm) is not None),
        ("boot", is_name(boot)),
        ("container", isinstance(container, str) and _CONTAINER.fullmatch(container) is not None),
        (
            "invocation",
            isinstance(invocation, str) and _INVOCATION.fullmatch(invocation) is not None,
        ),
        (
            "restart_count",
            isinstance(restart_count, int)
            and not isinstance(restart_count, bool)
            and restart_count >= 0,
        ),
    )
    return tuple(name for name, ok in checks if not ok)
