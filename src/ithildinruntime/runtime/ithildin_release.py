"""The code root runs for each container's unit, which the release's image carries.

The pin step installs it at /usr/local/lib/ithildin/ithildin_release.py from the release's
layer, as runtime/units.py's `RELEASE_SCRIPT` names, on a VM whose environment runs the
release's layer. Like host/ithildin_host.py it uses the system's Python and its standard
library alone, because the VM holds no copy of the runtime's package. Each function here is
host/ithildin_host.py's own, which tests/test_host_units.py holds equal, so a VM that still
installs every file from its VM apply runs the same code.

1. `stopped <unit>` is every container unit's `ExecStopPost`. It removes the heartbeat file,
   removes the container by name, and records why the container stopped, as
   host/ithildin_host.py's `stopped` says.
2. `digest <path>` prints the one release digest a pin or release file holds, or ends with 2.
   Each container's unit reads its image's digest through it.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

RUN = Path("/run/ithildin")
BEATS = RUN / "beat"
STOPS = RUN / "stops"
# The seconds `stopped` gives each of its two Docker calls, and the seconds `timeout` then
# waits before it kills a Docker client that ignored its first signal, as host/ithildin_host.py's.
DOCKER_WAIT = 20
DOCKER_KILL_AFTER = 5
# How many lines of a start's journal a stop record keeps.
TAIL = 40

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
        "StartLimitIntervalUSec",
    )
    shown = runner(["systemctl", "show", unit, *(f"--property={name}" for name in names)])
    if shown.returncode != 0:
        # A state that cannot be read is no state, so the page says so.
        return {}
    state = dict.fromkeys(names, "")
    for line in shown.stdout.splitlines():
        key, _, value = line.partition("=")
        if key in state:
            state[key] = value
    return state if state["ActiveState"] else {}


def bounded(argv: list[str]) -> list[str]:
    """`argv` run under coreutils' `timeout`, which ends it after `DOCKER_WAIT` seconds."""
    return ["timeout", f"--kill-after={DOCKER_KILL_AFTER}", str(DOCKER_WAIT), *argv]


def _none(answer: subprocess.CompletedProcess[str]) -> bool:
    """Whether Docker's answer says it holds no such container."""
    return "no such" in (answer.stderr or "").lower()


def removed(container: str, runner: Run = run) -> bool:
    """Remove `container` by name, and say whether Docker then holds none of that name.

    A removal that finds no such container succeeded, since `docker run --rm`
    removes a container that ended on its own. Docker's other answers, an
    inspect that finds the container, and one that fails for any other reason
    each read as not removed, and so does a call that `DOCKER_WAIT` ends.
    """
    removal = runner(bounded(["docker", "rm", "--force", container]))
    if removal.returncode != 0 and not _none(removal):
        return False
    inspected = runner(bounded(["docker", "inspect", "--type", "container", container]))
    return inspected.returncode != 0 and _none(inspected)


def write_private(path: Path, text: str, *, group: Path) -> None:
    """Write `path` whole, as root, readable by the group that owns `group` and nobody else.

    It refuses a link at either name and an existing file, and sets the owner and the
    mode on the open file rather than by name, so a link planted in the folder cannot
    turn root's write, owner or mode onto another file.
    """
    gid = os.lstat(group).st_gid
    part = path.with_suffix(".part")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(part, flags, 0o600)
    try:
        os.fchown(fd, 0 if os.geteuid() == 0 else -1, gid)
        os.fchmod(fd, 0o640)
        os.write(fd, text.encode())
    finally:
        os.close(fd)
    os.rename(part, path)


def stop_record(
    unit: str,
    environ: Mapping[str, str],
    restarts: str,
    tail: list[str],
    at: datetime,
    removed: bool,
) -> dict[str, object]:
    """What a stop record holds: why the container stopped, the restarts and the error's end.

    `removed` says the container is gone, as `removed` checks.
    """
    return {
        "unit": unit,
        "container": container_of(unit),
        "at": at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "invocation": environ.get("INVOCATION_ID", ""),
        "result": environ.get("SERVICE_RESULT", ""),
        "exit_code": environ.get("EXIT_CODE", ""),
        "exit_status": environ.get("EXIT_STATUS", ""),
        "restarts": int(restarts) if restarts.isdigit() else None,
        "removed": removed,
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
    """Forget `unit`'s heartbeat and remove its container, then record why it stopped."""
    name = instance_of(unit)
    (beats / name / "heartbeat").unlink(missing_ok=True)
    gone = removed(container_of(unit), runner)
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
    restarts = unit_state(unit, runner).get("NRestarts", "")
    at = now()
    record = stop_record(unit, environ, restarts, tail, at, gone)
    written: Path | None = None
    folder = stops / name
    try:
        written = folder / f"{at:%Y%m%dT%H%M%S%fZ}-{invocation[:8] or 'none'}.json"
        write_private(written, json.dumps(record, sort_keys=True) + "\n", group=folder)
    except OSError as error:
        say(f"{unit}: no stop record written in {folder}: {type(error).__name__}: {error}")
        written = None
    said = {k: record[k] for k in ("result", "exit_code", "exit_status", "restarts", "removed")}
    say(f"{unit} stopped: {json.dumps(said, sort_keys=True)}, recorded in {written}")
    return written


def digest(path: Path) -> str:
    """The one release digest in `path`, read in one open, or a `ValueError`.

    The supervisor's container writes the release file, and root reads it, so the open
    refuses a link and never waits on a pipe, and the opened file must be a regular one,
    which leaves no moment to swap another in between a check and the read.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY)
    except OSError as error:
        raise ValueError(f"{path} cannot be opened: {type(error).__name__}") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{path} is not a regular file")
        head = os.read(fd, 100)
    finally:
        os.close(fd)
    found = head.split(b"\n", 1)[0].decode("ascii", errors="replace")
    hexes = found.removeprefix("sha256:")
    if found == hexes or len(hexes) != 64 or any(c not in "0123456789abcdef" for c in hexes):
        raise ValueError(f"{path} holds no one sha256 digest")
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("stopped").add_argument("unit")
    commands.add_parser("digest").add_argument("path", type=Path)
    args = parser.parse_args(argv)
    if args.command == "stopped":
        stopped(args.unit)
        return 0
    try:
        print(digest(args.path))
    except ValueError as error:
        print(f"ithildin: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
