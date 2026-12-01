"""The host's own commands, which the units under host/<environment>/systemd run as root.

The VM has no copy of the runtime's package, only Docker and the system's
Python, so this file uses the standard library alone. The provisioning step
installs it at /usr/lib/ithildin/ithildin_host.py, which runtime/units.py's
`HOST_SCRIPT` names. Nothing it prints starts with `ALARM `, so the forwarder
pages none of it.

1. `stopped <unit>` is every container unit's `ExecStopPost`. It records why
   the container stopped, the unit's count of restarts and the end of that
   start's journal, in a file only the component's user reads, removes the
   heartbeat file, so the watchdog stops watching, and removes the container
   by name, which a killed `docker run` client leaves running.
2. `alarm <unit>` is every unit's `OnFailure` handler, and `docker.service`'s.
   It pages the environment's push topic with the unit, whether it is
   restarting or has failed, its result and its count of restarts. It reads
   the topic's address from the file the host's settings name.
3. `watchdog` watches each heartbeat file with the kernel's file change events,
   and kills the container of an active unit whose file is `--stale` seconds old.
   It tells systemd it is alive on each tick, so a frozen watchdog is killed too.
4. `boot` starts the run's units at a boot that falls on a weekday between the
   start and the stop timers, and does nothing outside that window.
5. `start` is the start timer's service. It clears every `ithildin-*` unit's
   failures and start counts, so a cap reached late never refuses the next
   morning, removes the last run's local release file, and starts
   `ithildin.target`.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import select
import socket
import struct
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from datetime import time as clock_time
from pathlib import Path
from zoneinfo import ZoneInfo

RUN = Path("/run/ithildin")
BEATS = RUN / "beat"
STOPS = RUN / "stops"
RELEASE_FILE = RUN / "release" / "release"
HOST_SETTINGS = RUN / "host" / "settings.toml"
# How many lines of a start's journal a stop record keeps.
TAIL = 40
# How many times the alarm handler tries its push, and how long it waits between.
TRIES = 3
PAUSE = 5.0

Run = Callable[[list[str]], subprocess.CompletedProcess[str]]


def run(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, check=False)


def say(line: str) -> None:
    print(f"ithildin-host: {line}", flush=True)


def instance_of(unit: str) -> str:
    """`ithildin-data@1` for `ithildin-data@1.service`."""
    return unit.removesuffix(".service")


def container_of(unit: str) -> str:
    """The container a unit names: `ithildin-data-1` for `ithildin-data@1.service`."""
    return instance_of(unit).replace("@", "-")


def unit_state(unit: str, runner: Run = run) -> dict[str, str]:
    """The unit's state as `systemctl show` gives it, for the properties the handlers read."""
    names = (
        "ActiveState",
        "SubState",
        "Result",
        "NRestarts",
        "ExecMainCode",
        "ExecMainStatus",
        "StartLimitBurst",
    )
    shown = runner(["systemctl", "show", unit, *(f"--property={name}" for name in names)])
    state = dict.fromkeys(names, "")
    for line in shown.stdout.splitlines():
        key, _, value = line.partition("=")
        if key in state:
            state[key] = value
    return state


# 1. The stop handler


def stop_record(
    unit: str, environ: Mapping[str, str], restarts: str, tail: list[str], at: datetime
) -> dict[str, object]:
    """What a stop record holds: why the container stopped, the restarts and the error's end."""
    return {
        "unit": unit,
        "container": container_of(unit),
        "at": at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "invocation": environ.get("INVOCATION_ID", ""),
        "result": environ.get("SERVICE_RESULT", ""),
        "exit_code": environ.get("EXIT_CODE", ""),
        "exit_status": environ.get("EXIT_STATUS", ""),
        "restarts": int(restarts) if restarts.isdigit() else None,
        "error_tail": tail,
    }


def stopped(
    unit: str,
    *,
    environ: Mapping[str, str] = os.environ,
    runner: Run = run,
    stops: Path = STOPS,
    beats: Path = BEATS,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Path | None:
    """Record why `unit`'s container stopped, then forget its heartbeat and remove its container."""
    name = instance_of(unit)
    invocation = environ.get("INVOCATION_ID", "")
    tail: list[str] = []
    if invocation:
        read = runner(
            [
                "journalctl",
                f"_SYSTEMD_INVOCATION_ID={invocation}",
                "--output=cat",
                f"--lines={TAIL}",
                "--no-pager",
            ]
        )
        tail = read.stdout.splitlines()[-TAIL:]
    restarts = unit_state(unit, runner)["NRestarts"]
    at = now()
    record = stop_record(unit, environ, restarts, tail, at)
    written: Path | None = None
    folder = stops / name
    try:
        owner = folder.stat()
        written = folder / f"{at:%Y%m%dT%H%M%S%fZ}-{invocation[:8] or 'none'}.json"
        part = written.with_suffix(".part")
        part.write_text(json.dumps(record, sort_keys=True) + "\n")
        os.chown(part, owner.st_uid, owner.st_gid)
        part.chmod(0o600)
        part.rename(written)
    except OSError as error:
        say(f"{unit}: no stop record written in {folder}: {type(error).__name__}: {error}")
        written = None
    (beats / name / "heartbeat").unlink(missing_ok=True)
    runner(["docker", "rm", "--force", container_of(unit)])
    said = {k: record[k] for k in ("result", "exit_code", "exit_status", "restarts")}
    say(f"{unit} stopped: {json.dumps(said, sort_keys=True)}, recorded in {written}")
    return written


# 2. The OnFailure handler


def at_start_limit(state: Mapping[str, str]) -> bool:
    """Whether a failed unit's restarts used its start limit.

    systemd 259 leaves the last exit's result, such as `exit-code`, on a unit
    whose restart the limit refused, and keeps `start-limit-hit` for a start by
    hand, so the count of restarts against the burst tells the two apart. The
    burst counts the first start, so a cap of N restarts is a burst of N + 1,
    and systemd 259 counts the refused restart too, so the count then reads
    N + 1. A unit that ended on an exit its unit does not restart, after N
    restarts or fewer, reads N or fewer.
    """
    if state.get("Result") == "start-limit-hit":
        return True
    burst, restarts = state.get("StartLimitBurst", ""), state.get("NRestarts", "")
    return burst.isdigit() and restarts.isdigit() and 0 < int(burst) <= int(restarts)


def alarm_text(unit: str, environment: str, state: Mapping[str, str]) -> tuple[str, str]:
    """The page's title and body for a unit that failed, saying whether it restarts."""
    result = state.get("Result") or "unknown"
    if state.get("ActiveState") == "failed" and at_start_limit(state):
        what = "reached its start limit, so systemd restarts it no more"
    elif state.get("ActiveState") == "failed":
        what = "failed, and systemd does not restart it"
    else:
        what = "failed, and systemd restarts it"
    restarts = state.get("NRestarts") or "0"
    status = state.get("ExecMainStatus") or "unknown"
    title = f"ithildin {environment}: {unit} {what.split(',')[0]}"
    body = (
        f"{unit} {what}. Its result is {result}, its main process last ended with status "
        f"{status}, and it has restarted {restarts} times since its last start. Read "
        f"`journalctl -u {unit}` and the stop records under {STOPS}, fix the cause, then "
        f"run `systemctl reset-failed {unit}` and start it again."
    )
    return title, body


def host_settings(path: Path = HOST_SETTINGS) -> tuple[str, str]:
    """The environment's name and its push topic's address, from the host's settings file."""
    values = tomllib.loads(path.read_text())
    environment, topic = values.get("environment"), values.get("push_topic")
    if not isinstance(environment, str) or not isinstance(topic, str):
        raise ValueError(f"{path} names no environment or no push_topic")
    address = Path(topic).read_text().strip()
    if not address.startswith("https://") or any(c.isspace() for c in address):
        raise ValueError(f"the file {path}'s push_topic names holds no one https address")
    return environment, address


def post(address: str, title: str, body: str, timeout: float = 10.0) -> int:
    headers = {"Title": title, "Priority": "high", "Tags": "rotating_light"}
    request = urllib.request.Request(address, data=body.encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            return int(answer.status)
    except urllib.error.HTTPError as error:
        return int(error.code)


def alarm(
    unit: str,
    *,
    runner: Run = run,
    settings: Path = HOST_SETTINGS,
    send: Callable[[str, str, str], int] = post,
    pause: Callable[[float], None] = time.sleep,
) -> int:
    """Page that `unit` failed, and return 0 once the push topic took it, or 1."""
    try:
        environment, address = host_settings(settings)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as error:
        say(f"no page for {unit}: the host's settings cannot be read: {type(error).__name__}")
        return 1
    title, body = alarm_text(unit, environment, unit_state(unit, runner))
    for attempt in range(1, TRIES + 1):
        try:
            status = send(address, title, body)
        except Exception as error:
            said = f"{type(error).__name__}"
        else:
            if 200 <= status < 300:
                say(f"paged that {unit} failed: {title}")
                return 0
            said = f"HTTP {status}"
        say(f"the page for {unit} was refused on try {attempt} of {TRIES}: {said}")
        if attempt < TRIES:
            pause(PAUSE)
    return 1


# 3. The watchdog


def stale_units(seen: Mapping[str, float], now: float, stale: float) -> list[str]:
    """Each watched directory whose last beat is `stale` seconds old or older, in order."""
    return sorted(name for name, at in seen.items() if now - at >= stale)


def notify(state: bytes, environ: Mapping[str, str] = os.environ) -> None:
    """Tell systemd `state` through `$NOTIFY_SOCKET`, where the unit gave one."""
    where = environ.get("NOTIFY_SOCKET", "")
    if not where:
        return
    if where.startswith("@"):
        where = "\0" + where[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.connect(where)
        sock.sendall(state)


_IN_ATTRIB = 0x4
_IN_CLOSE_WRITE = 0x8
_IN_MOVED_TO = 0x80
_IN_CREATE = 0x100
_IN_DELETE = 0x200
_IN_ISDIR = 0x40000000
_EVENT = struct.Struct("iIII")
_BEAT_EVENTS = _IN_ATTRIB | _IN_CLOSE_WRITE | _IN_MOVED_TO | _IN_CREATE | _IN_DELETE


class Inotify:
    """The kernel's file change events, through libc, since the standard library has none."""

    def __init__(self) -> None:
        self._libc = ctypes.CDLL("libc.so.6", use_errno=True)
        self.fd = self._libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1 failed")
        self._paths: dict[int, str] = {}

    def watch(self, path: Path, mask: int) -> None:
        wd = self._libc.inotify_add_watch(self.fd, os.fsencode(path), mask)
        if wd < 0:
            raise OSError(ctypes.get_errno(), f"inotify_add_watch failed on {path}")
        self._paths[wd] = path.name

    def read(self) -> Iterable[tuple[str, int, str]]:
        """Each event as the watched directory's name, its mask and the file's name."""
        try:
            data = os.read(self.fd, 64 * 1024)
        except BlockingIOError:
            return
        offset = 0
        while offset < len(data):
            wd, mask, _, length = _EVENT.unpack_from(data, offset)
            offset += _EVENT.size
            name = data[offset : offset + length].rstrip(b"\0").decode(errors="replace")
            offset += length
            yield self._paths.get(wd, ""), mask, name


def watchdog(
    beats: Path,
    stale: float,
    *,
    runner: Run = run,
    clock: Callable[[], float] = time.monotonic,
    ticks: int | None = None,
) -> None:
    """Kill each active unit's container whose heartbeat file is `stale` seconds old.

    Each directory under `beats` is one unit's, named as the unit is without
    `.service`. A unit is watched while its heartbeat file exists, which its
    start creates and its stop handler removes. A kill counts as a beat, so the
    next kill waits for the file to go stale again.
    """
    events = Inotify()
    events.watch(beats, _IN_CREATE | _IN_ISDIR)
    seen: dict[str, float] = {}
    watched: set[str] = set()

    def look() -> None:
        for folder in sorted(beats.iterdir()):
            if folder.is_dir() and folder.name not in watched:
                events.watch(folder, _BEAT_EVENTS)
                watched.add(folder.name)
                if (folder / "heartbeat").exists():
                    # Counted from now rather than the file's time, a grace of one period.
                    seen[folder.name] = clock()

    look()
    notify(b"READY=1")
    say(f"watching the heartbeat files under {beats}, killing at {stale:g} seconds")
    count = 0
    while ticks is None or count < ticks:
        count += 1
        ready, _, _ = select.select([events.fd], [], [], 1.0)
        if ready:
            for folder, mask, name in events.read():
                if folder == beats.name and mask & _IN_CREATE:
                    look()
                elif name == "heartbeat" and mask & _IN_DELETE:
                    seen.pop(folder, None)
                elif name == "heartbeat":
                    seen[folder] = clock()
        notify(b"WATCHDOG=1")
        for folder in stale_units(seen, clock(), stale):
            unit = f"{folder}.service"
            seen[folder] = clock()
            if runner(["systemctl", "is-active", "--quiet", unit]).returncode != 0:
                continue
            killed = runner(["docker", "kill", "--signal", "KILL", container_of(unit)])
            outcome = "killed" if killed.returncode == 0 else "could not kill"
            say(
                f"{outcome} {container_of(unit)}, whose heartbeat file is {stale:g} seconds "
                f"old: {killed.stderr.strip() or 'ok'}"
            )


# 4. The boot, and 5. the start timer


def in_window(at: datetime, start: clock_time, stop: clock_time, zone: ZoneInfo) -> bool:
    """Whether `at` falls on a weekday between `start` and `stop`, in `zone`."""
    local = at.astimezone(zone)
    return local.weekday() < 5 and start <= local.time().replace(tzinfo=None) < stop


def boot(
    start: clock_time,
    stop: clock_time,
    zone: ZoneInfo,
    *,
    runner: Run = run,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> bool:
    """Start the run's units where the boot falls in the window, and say whether it did."""
    at = now()
    if not in_window(at, start, stop, zone):
        say(f"a boot at {at:%Y-%m-%dT%H:%M:%SZ} is outside the weekday window, so nothing starts")
        return False
    runner(["systemctl", "start", "--no-block", "ithildin-start.service"])
    say(f"a boot at {at:%Y-%m-%dT%H:%M:%SZ} is inside the weekday window, so the run starts")
    return True


def start(*, runner: Run = run, release_file: Path = RELEASE_FILE) -> None:
    """Clear the last run's failures, remove its release file, and start the run's units."""
    runner(["systemctl", "reset-failed", "ithildin-*"])
    if runner(["systemctl", "is-active", "--quiet", "ithildin.target"]).returncode == 0:
        say("ithildin.target is already active, so its release file stays")
        return
    # The workers start once the supervisor writes today's file, never on the last run's.
    release_file.unlink(missing_ok=True)
    started = runner(["systemctl", "start", "--no-block", "ithildin.target"])
    if started.returncode != 0:
        raise SystemExit(f"ithildin.target did not start: {started.stderr.strip()}")
    say("cleared every ithildin unit's failures and started ithildin.target")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("stopped").add_argument("unit")
    commands.add_parser("alarm").add_argument("unit")
    watch = commands.add_parser("watchdog")
    watch.add_argument("--beats", type=Path, default=BEATS)
    watch.add_argument("--stale", type=float, required=True)
    window = commands.add_parser("boot")
    window.add_argument("--start", type=clock_time.fromisoformat, required=True)
    window.add_argument("--stop", type=clock_time.fromisoformat, required=True)
    window.add_argument("--zone", type=ZoneInfo, required=True)
    commands.add_parser("start")
    args = parser.parse_args(argv)
    if args.command == "stopped":
        stopped(args.unit)
    elif args.command == "alarm":
        return alarm(args.unit)
    elif args.command == "watchdog":
        watchdog(args.beats, args.stale)
    elif args.command == "boot":
        boot(args.start, args.stop, args.zone)
    else:
        start()
    return 0


if __name__ == "__main__":
    sys.exit(main())
