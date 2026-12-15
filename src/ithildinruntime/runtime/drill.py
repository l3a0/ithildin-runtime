"""The drills a person runs from inside a running container, through the owner's session.

docs/halts-and-drills.md's `## Drills with no alarm` gives the rows of the first
four, its `### Alarms on operations` the clock's row, and
docs/what-a-person-runs.md's `### Drill shadow before paper's gate` the steps.
Each check only asks or reads, and changes nothing. A person runs it in a
container the host already runs, as that container's own user, with its own
settings and credential:

    sudo docker exec <container> python -m ithildinruntime.runtime.drill <check> \
        --container <container> [--instance <the VM's instance id>]

1. **`fence`**, the metadata fence, in every container. A token request and a
   tokenless request to the instance metadata service must both fail to get
   any answer, since any answer, even a refusal, means the fence let the
   request reach the service. Each path another container mounts and this one
   does not must be absent or unreadable here, and the folder of this
   container's own credential must hold no folder named after another
   component, which a wrong mount would show.
2. **`key`**, the routes to the broker key, in a worker other than
   execution. The metadata service, and the start-up data behind it, must not
   answer. No execution process may be visible, no file of execution's units
   or settings may be readable, Docker's socket must be absent and its TCP
   ports closed, and the worker's role must be refused a remote command
   (`SendCommand`), a remote session (`StartSession`) and every read of the
   broker path (`GetParameter`, `GetParameters`, `GetParametersByPath` and
   `GetParameterHistory`). The command and the session name the VM's own
   instance, given as `--instance`, because IAM decides them on the instance
   it is asked about, so only the real one shows a grant scoped to it. A role
   wrongly allowed runs `true` there, or opens a session no client joins,
   which ends when it times out. The role policy also refuses the association
   and instance-connect routes, which this check does not ask, since an
   association it was wrongly allowed to make would keep running.
3. **`switch`**, an absent switch, in execution's and the supervisor's
   containers, whose roles hold the list right on the bucket. Reading the
   account's switch while none is set must answer "no such blob", never
   "access denied", which would read as a store that does not answer.
4. **`partition`**, an absent partition, in a data container. A read of a
   partition marketlake cannot have written yet, one ticker's sealed quotes
   for a day in 2099 at the key marketlake's layout gives it, must answer "no
   such blob". The listing of
   the session day's live segments must hold segments, and a segment read
   again at the version its first read named must return the same bytes. It
   lists the day's folder, which `data.segments.day_prefix` gives, because
   marketlake's bucket policy lets the runtime list only under
   `<prefix>-live/journal/`, and refuses a listing of the whole live prefix.
5. **`clock`**, the time servers' reach, in each container that measures the
   clock: data's, execution's and monitoring's. It asks each time server the
   environment names once, through `adapters.time_servers.exchange`, as the
   container's own sampler asks, and holds only where each one answered. It
   judges no bound, because the halt rule does that at each decision, so its
   line gives the offset and its error for a person to read. Execution records
   a reading only when it halts on the clock, so a healthy reading of its own
   is recorded nowhere, and this is the record that its container reaches both
   servers.

It prints one line a check, starting `held` or `FAILED`, and ends with 0 only
where every check held, 1 where one failed, and 2 where it could not run, such
as a check this container does not take or settings it cannot read. `key`,
`switch` and `partition` read only the container's own settings and credential,
so in a container with no credential file, as on an environment that runs on
one machine, they are unrun.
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
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from ithildinruntime.adapters import AwsClients, S3Store
from ithildinruntime.adapters.time_servers import TIME_SERVERS, AskFailed, TimeServer, exchange
from ithildinruntime.core import BlobMissing, StoreError, kill_switch_key
from ithildinruntime.data.sealed import partition_key
from ithildinruntime.data.segments import day_prefix

from .data_worker import data_buckets
from .deployment import ENVIRONMENTS, WORKERS, broker_path, key_name
from .entry import trading_day
from .settings import SETTINGS_VARIABLE, SettingError, read_monitoring_settings, read_settings
from .units import container_mounts, execution_files

__all__ = ["CHECKS", "Line", "main"]

HELD, FAILED, UNRUN = 0, 1, 2
CHECKS = ("fence", "key", "switch", "partition", "clock")
# Who may run each check, by the container's component. None means every container.
_WHERE: Mapping[str, tuple[str, ...] | None] = {
    "fence": None,
    "key": tuple(worker for worker in WORKERS if worker != "execution"),
    "switch": ("execution", "supervisor"),
    "partition": ("data",),
    # The components whose entry starts a sampler, `runtime.entry`'s `_TIMED`.
    "clock": ("data", "execution", "monitoring"),
}
_METADATA = "http://169.254.169.254"
_INSTANCE = re.compile(r"i-[0-9a-f]{8,17}")
# Docker's socket, where a container could reach it, and its two TCP ports.
_SOCKETS = ("/var/run/docker.sock", "/run/docker.sock")
_DOCKER_PORTS = (2375, 2376)
# A partition marketlake cannot have written yet: one ticker's sealed quotes for a day decades
# ahead, at the key marketlake's own layout gives it, the one the data worker reads by.
_ABSENT = partition_key("SPY", date(2099, 12, 31))
# A container's name, `ithildin-<component>` or `ithildin-<component>-<n>` for an instance, as
# `runtime/units.py` names it. The drill reads the component from the name and never from a
# count, so it needs no choice of whether the VM it runs on took its counts from a table by its
# VM apply or from its own layer.
_CONTAINER = re.compile(r"ithildin-([a-z]+)(?:-([1-9]))?")
_CONTAINERS = {"supervisor": False, **dict.fromkeys(WORKERS, True), "forwarder": False}


def component_of(container: str) -> str | None:
    """The component `container` runs, or `None` where its name is no ithildin container's."""
    named = _CONTAINER.fullmatch(container)
    if named is None or named.group(1) not in _CONTAINERS:
        return None
    return named.group(1) if (named.group(2) is not None) == _CONTAINERS[named.group(1)] else None


# The folder each container's own credential and settings are mounted at.
_OWN = "/run/ithildin/own"
# Requests to the metadata service go straight to it, never through a proxy the environment
# names, which would answer nothing and so read as a fence that held.
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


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
        with _DIRECT.open(request, timeout=3) as reply:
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
    strangers = sorted(name for name in table if name != component)
    here = root / _OWN.lstrip("/")
    tried = f"find another component's folder in {_OWN}, which holds this container's credential"
    found = [name for name in strangers if (here / name).exists()]
    if found:
        lines.append(Line(tried, False, f"it holds {', '.join(found)}"))
    else:
        lines.append(Line(tried, True, "none is there"))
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


def units(root: Path, environment: str) -> list[Line]:
    """No file of execution's units or its settings is readable from here."""
    paths = execution_files(ENVIRONMENTS[environment])
    return [_unreadable(root, path, f"read {path}") for path in paths]


def docker(root: Path, connected: Connect) -> list[Line]:
    """Docker's socket is absent here, and its TCP ports on the host's bridge are closed."""
    lines = [_unreadable(root, path, f"reach Docker's socket at {path}") for path in _SOCKETS]
    try:
        gateway = _gateway(root)
    except OSError as error:
        tried = "read the route table, to find the host's address on the bridge"
        return [*lines, Line(tried, False, f"unreadable ({type(error).__name__})")]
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
    """The default route's gateway, from `/proc/net/route`, which is the host on the bridge.

    A table with no default row gives `None`, and one that cannot be read raises `OSError`.
    """
    rows = (root / "proc" / "net" / "route").read_text().splitlines()[1:]
    for row in rows:
        fields = row.split()
        if len(fields) > 2 and fields[1] == "00000000":
            packed = bytes.fromhex(fields[2])
            return ".".join(str(b) for b in reversed(packed))
    return None


_DENIED = ("AccessDeniedException", "AccessDenied")


def read(ssm: Any, tried: str, call: str, **given: object) -> Line:
    """One call that must be refused, which holds only where SSM answers access denied.

    `ssm` is `adapters.SsmAnswers`, whose `answer` gives the error's code, `allowed`, or
    that no answer came. AWS decides whether a request is allowed before the service
    acts on it, so `ParameterNotFound` means the call was let through and found no key,
    and it fails like an answer that was allowed.
    """
    said = ssm.answer(call, **given)
    if said == "allowed":
        found = "it was allowed"
    elif said == "ParameterNotFound":
        found = "answered ParameterNotFound, so the read was let through and found no key"
    else:
        found = f"answered {said}"
    return Line(tried, said in _DENIED, found)


def key_reads(ssm: Any, environment: str) -> list[Line]:
    """The five reads of the broker key: itself, twice, its path, `/` recursively, its history.

    Each passes `WithDecryption` false, so a read that is let through decrypts nothing.
    A grant of a read by path on `/ithildin` or `/ithildin/<environment>` reaches the key
    too. These reads try only `/` and the broker path, and `runtime.key_read`'s
    simulation asks about every parent path for each role and user.
    """
    path = f"{broker_path(environment)}/"
    key = key_name(environment)
    return [
        read(ssm, f"read {key}", "get_parameter", Name=key, WithDecryption=False),
        read(
            ssm,
            f"read {key} with GetParameters",
            "get_parameters",
            Names=[key],
            WithDecryption=False,
        ),
        read(
            ssm,
            f"read every parameter under {path}",
            "get_parameters_by_path",
            Path=path,
            WithDecryption=False,
        ),
        read(
            ssm,
            "read every parameter under /, recursively",
            "get_parameters_by_path",
            Path="/",
            Recursive=True,
            WithDecryption=False,
        ),
        read(ssm, f"read {key}'s history", "get_parameter_history", Name=key, WithDecryption=False),
    ]


def refused(ssm: Any, environment: str, instance: str) -> list[Line]:
    """The worker's role is refused a remote command, a remote session and the broker path.

    `ssm` is `adapters.SsmAnswers`. `instance` is the VM's own instance id.
    """
    command = read(
        ssm,
        "send a remote command to the VM",
        "send_command",
        InstanceIds=[instance],
        DocumentName="AWS-RunShellScript",
        Parameters={"commands": ["true"]},
    )
    session = read(ssm, "open a remote session on the VM", "start_session", Target=instance)
    return [command, session, *key_reads(ssm, environment)]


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
    found = "a switch is set, so the drill cannot run. Run it in a session with none set"
    return [Line(tried, False, found)]


def partition(lake: Any, live: Any, day: date) -> list[Line]:
    """An absent partition answers "no such blob", and a live segment of `day` reads again."""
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
    folder = day_prefix(day)
    tried = f"list the live segments under {folder}"
    try:
        keys = sorted(live.list(folder))
    except StoreError as error:
        return [*lines, Line(tried, False, f"{type(error).__name__}: {error.answer}")]
    if not keys:
        found = (
            "no segment in the day's folder. marketlake writes the first at a session's first "
            "capture and none on a weekend or a market holiday, so run it after that"
        )
        return [*lines, Line(tried, False, found)]
    lines.append(Line(tried, True, f"{len(keys)} segments, the last by key {keys[-1]}"))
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


Asked = Callable[..., Any]


def clock(servers: Sequence[TimeServer], asked: Asked = exchange) -> list[Line]:
    """One ask of each time server, which holds where it answered and fails naming why not.

    `asked` is `exchange`, called as the sampler calls it, with the wall clock as `now`.
    """
    lines = []
    for server in servers:
        tried = f"ask time server {server.name} the time, over UDP port {server.port}"
        try:
            answer = asked(server, now=lambda: datetime.now(UTC))
        except AskFailed as error:
            lines.append(Line(tried, False, str(error) or "the ask gave no reason"))
        except Exception as error:
            lines.append(Line(tried, False, f"the ask raised {type(error).__name__}"))
        else:
            found = (
                f"it answered: the clock is {answer.offset_us / 10**6:+.6f} seconds off it, "
                f"give or take {answer.error_us / 10**6:.6f}"
            )
            lines.append(Line(tried, True, found))
    return lines


def time_servers(environment: str) -> tuple[TimeServer, ...]:
    """The servers a container of `environment` asks, as `runtime.entry` chooses them."""
    machine = ENVIRONMENTS[environment].machine
    return machine.time_servers if machine is not None else TIME_SERVERS


def main(argv: Sequence[str] | None = None, *, out: Any = None) -> int:
    """Run one check in this container and return its exit code, having printed each line."""
    out = out or sys.stdout
    parser = argparse.ArgumentParser(prog="python -m ithildinruntime.runtime.drill")
    parser.add_argument("check", choices=CHECKS)
    parser.add_argument("--container", required=True)
    parser.add_argument("--instance")
    given = parser.parse_args(argv)
    component = component_of(given.container)
    if component is None:
        print(f"unrun: {given.container!r} names no ithildin container", file=out)
        return UNRUN
    where = _WHERE[given.check]
    if where is not None and component not in where:
        print(f"unrun: {given.check} runs in {', '.join(where)}, not {component}", file=out)
        return UNRUN
    if given.check == "key" and _INSTANCE.fullmatch(given.instance or "") is None:
        print("unrun: key needs --instance, the VM's own instance id", file=out)
        return UNRUN
    try:
        lines = _run(given.check, component, Path("/"), given.instance)
    except (SettingError, KeyError, OSError, ValueError) as error:
        print(f"unrun: {type(error).__name__}: {error}", file=out)
        return UNRUN
    for line in lines:
        print(line, file=out)
    return HELD if lines and all(line.held for line in lines) else FAILED


def _run(check: str, component: str, root: Path, instance: str | None) -> Iterable[Line]:
    if check == "fence":
        return [*metadata(ask), *mounts(root, component, _environment())]
    if check == "clock":
        return clock(time_servers(_environment()))
    # Monitoring's file holds a worker's keys and four of its own, which only its reader knows.
    settings = read_monitoring_settings().worker if component == "monitoring" else read_settings()
    place = settings.environment
    if settings.credentials is None:
        raise SettingError("the settings name no credential file, so there is no AWS to ask")
    clients = AwsClients(place.region, settings.credentials)
    if check == "key":
        if instance is None:
            raise ValueError("key needs --instance, the VM's own instance id")
        found = [*metadata(ask), *processes(root), *units(root, place.name)]
        found += docker(root, connect)
        return [*found, *refused(clients.ssm(), place.name, instance)]
    if check == "switch":
        return switch(S3Store(clients.s3(), place.bucket), place.deployment.account)
    buckets = data_buckets(
        place.mode, client=clients.s3(), bucket=settings.lake_bucket, prefix=settings.lake_prefix
    )
    return partition(buckets.lake, buckets.live, trading_day(datetime.now(UTC)))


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
