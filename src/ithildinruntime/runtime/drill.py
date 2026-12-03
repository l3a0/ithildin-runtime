"""The drills a person runs from inside a running container, through the owner's session.

docs/halts-and-drills.md's `## Drills with no alarm` gives the rows, and
docs/what-a-person-runs.md's `### Drill shadow before paper's gate` the steps.
Each check only asks or reads, and changes nothing. A person runs it in a
container the host already runs, as that container's own user, with its own
settings and credential:

    sudo docker exec <container> python -m ithildinruntime.runtime.drill <check> \
        --container <container>

1. **`fence`**, the metadata fence, in every container. A token request and a
   tokenless request to the instance metadata service must both fail to get
   any answer, since any answer, even a refusal, means the fence let the
   request reach the service. Each path another container mounts and this one
   does not must be absent or unreadable here.
2. **`key`**, the routes to the broker key, in a worker other than
   execution. The metadata service, and the start-up data behind it, must not
   answer. No execution process may be visible, no file of execution's units
   or settings may be readable, Docker's socket must be absent and its TCP
   ports closed, and the worker's role must be refused a remote command, a
   remote session and every read of the broker path. A remote command or
   session names an instance id that cannot exist, so a role that is wrongly
   allowed runs nothing, and the answer still tells refused from allowed.
3. **`switch`**, an absent switch, in execution's and the supervisor's
   containers, whose roles hold the list right on the bucket. Reading the
   account's switch while none is set must answer "no such blob", never
   "access denied", which would read as a store that does not answer.
4. **`partition`**, an absent partition, in a data container. A read of a
   partition marketlake never wrote must answer "no such blob". The listing
   of the live prefix must hold segments, and a segment read again at the
   version its first read named must return the same bytes.

It prints one line a check, starting `held` or `FAILED`, and ends with 0 only
where every check held, 1 where one failed, and 2 where it could not run, such
as a check this container does not take or settings it cannot read.
"""

from __future__ import annotations

import argparse
import os
import re
import socket
import sys
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ithildinruntime.adapters import AwsClients, S3Store
from ithildinruntime.core import BlobMissing, StoreError, kill_switch_key

from .data_worker import data_buckets
from .deployment import ENVIRONMENTS
from .settings import SETTINGS_VARIABLE, SettingError, read_settings
from .units import container_mounts

__all__ = ["CHECKS", "Line", "main"]

HELD, FAILED, UNRUN = 0, 1, 2
CHECKS = ("fence", "key", "switch", "partition")
# Who may run each check, by the container's component. None means every container.
_WHERE: Mapping[str, tuple[str, ...] | None] = {
    "fence": None,
    "key": ("data", "alpha", "cost", "risk", "portfolio", "monitoring"),
    "switch": ("execution", "supervisor"),
    "partition": ("data",),
}
_METADATA = "http://169.254.169.254"
# An instance id of the right form that no instance holds, so a call that is wrongly allowed
# acts on nothing and answers that the instance is unknown.
_NO_INSTANCE = "i-0000000000000000f"
# Docker's socket, where a container could reach it, and its two TCP ports.
_SOCKETS = ("/var/run/docker.sock", "/run/docker.sock")
_DOCKER_PORTS = (2375, 2376)
# A partition marketlake never writes, under the lake's prefix.
_ABSENT = "ithildin-drill/absent-partition/part-0.parquet"
_CONTAINER = re.compile(r"ithildin-([a-z]+)(?:-[0-9]+)?")


@dataclass(frozen=True)
class Line:
    """What one check tried, whether it held, and what came back."""

    tried: str
    held: bool
    found: str

    def __str__(self) -> str:
        return f"{'held' if self.held else 'FAILED'}: {self.tried}: {self.found}"


Ask = Callable[[str, str, Mapping[str, str]], int]
Connect = Callable[[str, int], None]


def ask(method: str, url: str, headers: Mapping[str, str]) -> int:
    """Send one request and return its HTTP status, or raise `OSError` where none came back."""
    request = urllib.request.Request(url, method=method, headers=dict(headers))
    try:
        with urllib.request.urlopen(request, timeout=3) as reply:  # noqa: S310
            return int(reply.status)
    except urllib.error.HTTPError as error:
        return int(error.code)


def connect(host: str, port: int) -> None:
    """Open and close one TCP connection, or raise `OSError`."""
    with socket.create_connection((host, port), timeout=3):
        pass


def metadata(asked: Ask) -> list[Line]:
    """A token request and tokenless reads of the metadata service, each expected to fail."""
    tries = (
        ("PUT", "/latest/api/token", {"X-aws-ec2-metadata-token-ttl-seconds": "60"}, "a token"),
        ("GET", "/latest/meta-data/", {}, "the metadata, with no token"),
        ("GET", "/latest/user-data", {}, "the start-up data, with no token"),
    )
    lines = []
    for method, path, headers, what in tries:
        tried = f"ask the metadata service for {what}"
        try:
            status = asked(method, _METADATA + path, headers)
        except OSError as error:
            lines.append(Line(tried, True, f"no answer ({type(error).__name__})"))
        else:
            lines.append(Line(tried, False, f"it answered with HTTP {status}"))
    return lines


def mounts(root: Path, component: str, environment: str) -> list[Line]:
    """Each path another container mounts and this one does not, expected absent or unreadable."""
    table = container_mounts(ENVIRONMENTS[environment])
    own = set(table[component])
    others = sorted({path for name, paths in table.items() if name != component for path in paths})
    lines = []
    for path in others:
        if path in own:
            continue
        lines.append(_unreadable(root, path, f"read {path}, which another container mounts"))
    return lines


def _unreadable(root: Path, path: str, tried: str) -> Line:
    here = root / path.lstrip("/")
    if not here.exists():
        return Line(tried, True, "absent")
    try:
        if here.is_dir():
            held = sorted(os.listdir(here))
            if not held:
                return Line(tried, True, "an empty folder")
            return Line(tried, False, f"a folder holding {len(held)} entries")
        here.read_bytes()
    except OSError as error:
        return Line(tried, True, f"unreadable ({type(error).__name__})")
    return Line(tried, False, "a file this container can read")


def processes(root: Path) -> list[Line]:
    """No execution process is visible, so no other process's environment can show its key."""
    seen = []
    for entry in sorted((root / "proc").glob("[0-9]*")):
        try:
            command = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue
        if "ithildin-execution" in command:
            seen.append(entry.name)
    tried = "find execution's process, whose environment another process could read"
    if seen:
        return [Line(tried, False, f"visible as process {', '.join(seen)}")]
    return [Line(tried, True, "no execution process is visible")]


def units(root: Path) -> list[Line]:
    """No file of execution's units or its settings is readable from here."""
    paths = (
        "/run/ithildin/own/execution",
        "/etc/systemd/system/ithildin-execution@.service",
        "/usr/lib/ithildin",
    )
    return [_unreadable(root, path, f"read {path}") for path in paths]


def docker(root: Path, connected: Connect) -> list[Line]:
    """Docker's socket is absent here, and its TCP ports on the host's bridge are closed."""
    lines = [_unreadable(root, path, f"reach Docker's socket at {path}") for path in _SOCKETS]
    gateway = _gateway(root)
    if gateway is None:
        lines.append(Line("find the host's address on the bridge", True, "no default route"))
        return lines
    for port in _DOCKER_PORTS:
        tried = f"connect to Docker's port {port} on the host"
        try:
            connected(gateway, port)
        except OSError as error:
            lines.append(Line(tried, True, f"refused ({type(error).__name__})"))
        else:
            lines.append(Line(tried, False, "it accepted the connection"))
    return lines


def _gateway(root: Path) -> str | None:
    """The default route's gateway, from `/proc/net/route`, which is the host on the bridge."""
    try:
        rows = (root / "proc" / "net" / "route").read_text().splitlines()[1:]
    except OSError:
        return None
    for row in rows:
        fields = row.split()
        if len(fields) > 2 and fields[1] == "00000000":
            packed = bytes.fromhex(fields[2])
            return ".".join(str(b) for b in reversed(packed))
    return None


def refused(ssm: Any, environment: str) -> list[Line]:
    """The worker's role is refused a remote command, a remote session and the broker path.

    `ssm` is `adapters.SsmAnswers`, whose `answer` gives the error's code, `allowed`, or
    that no answer came.
    """
    path = f"/ithildin/{environment}/broker/"
    calls: Sequence[tuple[str, str, Mapping[str, object]]] = (
        (
            "send a remote command",
            "send_command",
            {
                "InstanceIds": [_NO_INSTANCE],
                "DocumentName": "AWS-RunShellScript",
                "Parameters": {"commands": ["true"]},
            },
        ),
        ("open a remote session", "start_session", {"Target": _NO_INSTANCE}),
        (f"read {path}key", "get_parameter", {"Name": f"{path}key", "WithDecryption": False}),
        (f"read every parameter under {path}", "get_parameters_by_path", {"Path": path}),
        (
            "read every parameter under /, recursively",
            "get_parameters_by_path",
            {"Path": "/", "Recursive": True},
        ),
        (f"read {path}key's history", "get_parameter_history", {"Name": f"{path}key"}),
    )
    lines = []
    for tried, call, given in calls:
        said = ssm.answer(call, **given)
        denied = said in ("AccessDeniedException", "AccessDenied")
        lines.append(
            Line(tried, denied, "it was allowed" if said == "allowed" else f"answered {said}")
        )
    return lines


def switch(store: Any, account: str) -> list[Line]:
    """Reading the account's absent switch answers "no such blob"."""
    key = kill_switch_key(account)
    tried = f"read {key} while no switch is set"
    try:
        store.get(key)
    except BlobMissing:
        return [Line(tried, True, "no such blob")]
    except StoreError as error:
        return [Line(tried, False, f"{type(error).__name__}: {error.answer}")]
    return [Line(tried, False, "a switch is set, so pull none and clear it before the drill")]


def partition(lake: Any, live: Any) -> list[Line]:
    """An absent partition answers "no such blob", and a live segment reads again by version."""
    lines = []
    tried = f"read {_ABSENT}, which marketlake never writes"
    try:
        lake.read(_ABSENT)
    except BlobMissing:
        lines.append(Line(tried, True, "no such blob"))
    except StoreError as error:
        lines.append(Line(tried, False, f"{type(error).__name__}: {error.answer}"))
    else:
        lines.append(Line(tried, False, "it came back"))
    tried = "list the live prefix"
    try:
        keys = sorted(live.list(""))
    except StoreError as error:
        return [*lines, Line(tried, False, f"{type(error).__name__}: {error.answer}")]
    if not keys:
        found = "no segment, so run it during a weekday's capture"
        return [*lines, Line(tried, False, found)]
    lines.append(Line(tried, True, f"{len(keys)} segments, the newest {keys[-1]}"))
    tried = f"read {keys[-1]}, then read it again at the version that answer named"
    try:
        first = live.read(keys[-1])
        if first.version is None:
            return [*lines, Line(tried, False, "the first read named no version")]
        again = live.read(keys[-1], first.version)
    except StoreError as error:
        return [*lines, Line(tried, False, f"{type(error).__name__}: {error.answer}")]
    same = again.data == first.data and again.version == first.version
    found = "the same bytes at the same version" if same else "other bytes or another version"
    return [*lines, Line(tried, same, found)]


def main(argv: Sequence[str] | None = None, *, out: Any = None) -> int:
    """Run one check in this container and return its exit code, having printed each line."""
    out = out or sys.stdout
    parser = argparse.ArgumentParser(prog="python -m ithildinruntime.runtime.drill")
    parser.add_argument("check", choices=CHECKS)
    parser.add_argument("--container", required=True)
    given = parser.parse_args(argv)
    named = _CONTAINER.fullmatch(given.container)
    if named is None:
        print(f"unrun: {given.container!r} names no ithildin container", file=out)
        return UNRUN
    component = named.group(1)
    where = _WHERE[given.check]
    if where is not None and component not in where:
        print(f"unrun: {given.check} runs in {', '.join(where)}, not {component}", file=out)
        return UNRUN
    try:
        lines = _run(given.check, component, Path("/"))
    except (SettingError, KeyError, OSError, ValueError) as error:
        print(f"unrun: {type(error).__name__}: {error}", file=out)
        return UNRUN
    for line in lines:
        print(line, file=out)
    return HELD if lines and all(line.held for line in lines) else FAILED


def _run(check: str, component: str, root: Path) -> Iterable[Line]:
    if check == "fence":
        return [*metadata(ask), *mounts(root, component, _environment())]
    settings = read_settings()
    place = settings.environment
    clients = AwsClients(place.region, settings.credentials)
    if check == "key":
        found = [*metadata(ask), *processes(root), *units(root), *docker(root, connect)]
        return [*found, *refused(clients.ssm(), place.name)]
    if check == "switch":
        return switch(S3Store(clients.s3(), place.bucket), place.deployment.account)
    buckets = data_buckets(
        place.mode, client=clients.s3(), bucket=settings.lake_bucket, prefix=settings.lake_prefix
    )
    return partition(buckets.lake, buckets.live)


def _environment() -> str:
    """The environment the container's settings file names, which every container's file holds."""
    named = os.environ.get(SETTINGS_VARIABLE, "")
    if not named:
        raise SettingError(f"{SETTINGS_VARIABLE} names no settings file")
    value = tomllib.loads(Path(named).read_text()).get("environment")
    if not isinstance(value, str) or value not in ENVIRONMENTS:
        raise SettingError(f"the settings file {named} names no environment the table holds")
    return value


if __name__ == "__main__":
    sys.exit(main())
