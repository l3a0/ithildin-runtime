"""The host's own commands, which the units under host/<environment>/systemd run as root.

The VM has no copy of the runtime's package, only Docker and the system's
Python, so this file uses the standard library alone. The provisioning step
installs it at /usr/lib/ithildin/ithildin_host.py, which runtime/units.py's
`HOST_SCRIPT` names. Nothing it prints starts with `ALARM `, so the forwarder
pages none of it.

1. `stopped <unit>` is every container unit's `ExecStopPost`. It removes the
   heartbeat file, so the watchdog stops watching, and removes the container by
   name, which a killed `docker run` client leaves running. Only then does it
   record why the container stopped, the unit's count of restarts and the end
   of that start's journal, in a file root writes and only the component's
   group reads, through no link, since it runs as root. The record says whether
   the container is removed: true only where `docker rm --force` succeeded, or
   found no such container, and `docker inspect` then finds none. Execution's
   send stage reads that field, with the record's invocation and container, to
   learn that the instance which claimed a decision has gone. Each of the two
   Docker calls is given `DOCKER_WAIT` seconds, so both fit inside the shortest
   stop timeout of any unit, the forwarder's 60 seconds, and a hung Docker
   still leaves a record, which says the container is not removed and so reads
   as a runner still alive.
2. `alarm <unit>` is every unit's `OnFailure` handler, and `docker.service`'s.
   It pages the environment's push topic with the unit, whether it restarts,
   stays down, reached its start limit or could not be read, its result and its
   count of restarts. A unit whose start a unit it requires held back pages that
   it did not start, names that unit, and quotes nothing of its earlier run.
   Every page of the pin step ends with the step at the broker, because no unit of
   the run started on that VM to serve a cancel.
   A unit that restarts, or whose state could not be read, pages once and again
   each `REPEAT` while it goes on, and any change of outcome pages at once. A
   provisioning step's page carries the last line host/ithildin_provision.py
   wrote after its prefix, which says why and is never an alarm line, and the
   credential writer, shadow's evening step and paper's overnight replay, whose
   timers run them again, are held as a restart is, and so is the last send of the
   waiting pages. So a
   crash loop cannot spend the push server's daily limit while each read of its
   state gets the same answer, and pages on each switch where systemd answers only
   some reads. Any other unit that stays down or reached its limit pages each time. It
   reads the topic's address from the file the host's settings name.
   Before its page and whatever the page does, it checks the unit's component
   against its restart cap, from `CAPS`, which runtime/units.py writes, as `restart_cap` says.
   A component the order path depends on that reached its cap stores a record of
   the cap and the run's halt, under the VM's own role on AWS, and pages once a
   session that trading halts.
3. `watchdog` watches each heartbeat file with the kernel's file change events,
   and kills the container of an active unit whose file is `--stale` seconds old.
   It tells systemd it is alive on each tick, so a frozen watchdog is killed too.
4. `boot` starts the run's units at a boot that falls on a weekday between the
   start and the stop timers, and does nothing outside that window.
5. `start` is the start timer's service. It clears every `ithildin-*` unit's
   failures and start counts, so a cap reached late never refuses the next
   morning, clears the records that hold back a repeat page and a second halt,
   removes the last run's local release file, runs the pin step as a
   transaction of its own, and only once it passed starts `ithildin.target`.
   Where the VM runs the release's layer, the pin step installs its units, so
   they exist before systemd works out what the target's start runs. A pin step
   that fails, or never ran because a unit it requires is not running, pages through
   its own handler, and one whose job the 17:30 stop cancelled is the stop's
   doing, so the start starts nothing more and pages nothing more. A pin step
   that did not pass in any other way, such as a bus systemctl cannot reach,
   fails the start, which pages. Its own limit covers the settings, the
   firewall, a credentials run and the pin step, one after another, plus 120
   seconds for its own calls, and it writes what it waits on first, so a start
   that runs it out, as while Docker hangs, says so. A target
   or any unit of the run already running, or a list of the run's units systemd
   cannot give, fails it, which pages, because it may run on the last run's
   release.
6. `stop` is the stop timer's service. It stops `ithildin.target`, waits until
   each of its units has stopped, and removes the run's local release file, so no
   worker started by hand before the next run starts on the last run's release.
   Where a unit still runs past its bound it fails, which pages, and still removes
   the file. Where systemd cannot say which units run, it fails and keeps the file.
7. `digest <path>` prints the one release digest a pin or release file holds,
   read in one open that refuses a link, a pipe or anything but a regular file,
   or ends with 2. Each container's unit reads its image's digest through it.
8. `restart-switch <unit>` prints the position of the unit's component's restart
   switch: `on`, `off`, `absent` where the store holds none, or `unread` on any
   fault. On AWS it reads the parameter `/ithildin/<environment>/restart/<component>`
   under the VM's own role, and on one machine the file `restart/<component>` under
   the caps table's folder. Each container's unit reads it at every start. A capped
   container's restart then ends with 8, which its unit does not restart, unless the
   switch reads on, and execution hands the position to its container, as
   runtime/restarts.py says.
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import hashlib
import importlib.util
import json
import os
import re
import select
import socket
import stat
import struct
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from datetime import time as clock_time
from pathlib import Path
from zoneinfo import ZoneInfo

RUN = Path("/run/ithildin")
BEATS = RUN / "beat"
STOPS = RUN / "stops"
RELEASE_FILE = RUN / "release" / "release"
# The seconds `stopped` gives each of its two Docker calls, and the seconds `timeout` then
# waits before it kills a Docker client that ignored its first signal. Two calls take at most
# 50 seconds, inside the shortest stop timeout of a unit that runs `stopped`, the forwarder's
# 60 seconds, so the record is still written. A test holds every unit to that.
DOCKER_WAIT = 20
DOCKER_KILL_AFTER = 5
HOST_SETTINGS = RUN / "host" / "settings.toml"
# What the alarm handler last paged for each unit, so a restarting or unread unit pages
# again only after `REPEAT`.
ALARMS = RUN / "host" / "alarms"
# How long a restarting or unread unit goes on before it pages again, as the forwarder's.
REPEAT = 3600.0
# The seconds between the stop's looks at its units.
STOP_PAUSE = 2.0
# How many lines of a start's journal a stop record keeps.
TAIL = 40
# How many times the alarm handler tries its push, and how long it waits between.
TRIES = 3
PAUSE = 5.0
# Each capped component's cap, class, units and the exit codes its unit does not restart,
# and where the run's halt is stored, which runtime/units.py writes and the install copies.
CAPS = Path("/usr/lib/ithildin/caps.toml")
# The release's part of that table, which the pin step installs from the release's layer on a VM
# whose part names `[counts]`, as runtime/units.py writes them. The VM's part names the
# environment and how many of each container run, and the release's each capped container's
# cap, class, exit codes and unit with no instance number, which `read_caps` expands.
RELEASE_CAPS = Path("/usr/local/lib/ithildin/caps.toml")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
# The format core/runs.py's `RunHalt` and `CapReached` are at.
RECORD_FORMAT = 1
# A run of shadow, paper or live, as core/keys.py's `run_part` writes it, and a deployment.
_RUN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_DEPLOYMENT = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")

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


# 1. The stop handler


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


def bounded(argv: list[str]) -> list[str]:
    """`argv` run under coreutils' `timeout`, which ends it after `DOCKER_WAIT` seconds."""
    return ["timeout", f"--kill-after={DOCKER_KILL_AFTER}", str(DOCKER_WAIT), *argv]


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


# 2. The OnFailure handler


def start_limit(state: Mapping[str, str]) -> int | None:
    """The unit's burst, or `None` for a unit with no start limit.

    `StartLimitIntervalSec=0` turns a unit's limit off, as execution's units do, yet
    `systemctl show` still gives such a unit systemd's default burst of 5. So the burst
    counts only beside an interval that is not 0. An interval systemd did not give reads
    as a limit, so a read that lost it still pages one that was reached.
    """
    burst = state.get("StartLimitBurst", "")
    if state.get("StartLimitIntervalUSec") == "0" or not burst.isdigit() or int(burst) == 0:
        return None
    return int(burst)


def at_start_limit(state: Mapping[str, str]) -> bool:
    """Whether a failed unit's restarts used its start limit.

    systemd 259 leaves the last exit's result, such as `exit-code`, on a unit
    whose restart the limit refused, and keeps `start-limit-hit` for a start by
    hand, so the count of restarts against the burst tells the two apart. The
    burst counts the first start, so a cap of N restarts is a burst of N + 1,
    and systemd 259 counts the refused restart too, so the count then reads
    N + 1. A unit that ended on an exit its unit does not restart, after N
    restarts or fewer, reads N or fewer. A unit with no start limit is never at
    one, however often it restarted.
    """
    if state.get("Result") == "start-limit-hit":
        return True
    burst, restarts = start_limit(state), state.get("NRestarts", "")
    return burst is not None and restarts.isdigit() and burst <= int(restarts)


def outcome(state: Mapping[str, str]) -> str:
    """What became of a failed unit: `limit`, `down`, `restarts`, or `unread` where systemd
    would not say."""
    if not state:
        return "unread"
    if state.get("ActiveState") == "failed" and at_start_limit(state):
        return "limit"
    return "down" if state.get("ActiveState") == "failed" else "restarts"


# The provisioning step's units, and the log shipper and the reader of ended VMs, which run the
# same script. It writes one line saying why it failed, which names no secret and no account, so
# the page carries that line.
PROVISIONING = frozenset(
    f"ithildin-{name}.service"
    for name in ("settings", "firewall", "credentials", "pin", "hook", "clock", "shipper", "ended")
)
PROVISION_SAYS = "ithildin-provision: "
# How the overnight replay's own provisioning step begins its last line where it succeeded, so a
# failure after it is its container's, whose lines go to the host's journal alone.
REPLAY_PICKED = "the overnight replay runs on "
# The pin check and the two units that require it. Starting one alone starts no run, so a
# page of one that did not start gives the run's stop and start.
RUN_ENTRY = frozenset(
    {"ithildin-pin.service", "ithildin-supervisor.service", "ithildin-forwarder.service"}
)
# The pin step, which the morning start runs before the run's target, on AWS and as CI's
# stand-in, which installs the release's layer.
PIN_UNIT = "ithildin-pin.service"
HOOK_UNIT = "ithildin-hook.service"
STOP_UNIT = "ithildin-stop.service"
# A unit its own timer starts again, whose failure repeats each run while its cause lasts.
TIMED = frozenset({"ithildin-credentials.service"})
# Shadow's evening step, whose timer tries again every 10 minutes until 21:40 New York, so a
# failure repeats each try while its cause lasts, up to 19 times an evening.
EVENING = frozenset({"ithildin-after-sweep.service"})
# Paper's overnight replay, whose timer tries again every 15 minutes until 07:00 New York.
NIGHT = frozenset({"ithildin-release-replay.service"})

# The send of the alarm lines still waiting once the run's forwarder has stopped, which the
# run's stop and each of shadow's evening tries starts, and systemd starts again each minute
# after a failure.
LAST_PAGES = frozenset({"ithildin-last-pages.service"})


def outcome_of(unit: str, state: Mapping[str, str], blocked: Sequence[str] = ()) -> str:
    """`outcome`, with a timer-run unit that stays down read as one its timer runs again,
    and an inactive unit that a unit it requires holds back read as `unstarted`.

    A start job that fails because a unit it requires failed runs nothing of the unit, so
    systemd leaves it `inactive` rather than `failed`, with its last run's result, and still
    triggers its `OnFailure`. `blocked` is `blocked_by`'s list of the units it requires that
    are not running. Only that evidence makes an inactive read `unstarted`, since a unit
    stopped after its own failure reads `inactive` too, with that failure's own state.
    """
    if state.get("ActiveState") == "inactive" and blocked:
        if unit in NIGHT:
            return "night unstarted"
        return "timer unstarted" if unit in TIMED else "unstarted"
    happened = outcome(state)
    if happened == "down" and unit in EVENING:
        return "evening"
    if happened == "down" and unit in NIGHT:
        return "night"
    if happened in ("down", "restarts") and unit in LAST_PAGES:
        return "last pages"
    return "timer" if happened == "down" and unit in TIMED else happened


_OUTCOMES = {
    "limit": ("reached its start limit", "so systemd restarts it no more today"),
    "timer": ("failed", "and its timer runs it again within 15 minutes"),
    "evening": (
        "failed",
        "and its timer tries again every 10 minutes from 18:40"
        " until its last try at 21:40 New York",
    ),
    "night": (
        "failed",
        "and its timer tries again every 15 minutes from 18:00"
        " until its last try at 07:00 New York",
    ),
    "night unstarted": (
        "did not start",
        "and its timer tries again every 15 minutes from 18:00"
        " until its last try at 07:00 New York",
    ),
    "last pages": (
        "failed",
        "so an alarm line may have paged nobody. It tries again each minute while the VM is up."
        " Read the lines with `ithildin alarm explain` on the laptop",
    ),
    "down": ("failed and stays down", "and systemd does not restart it"),
    "restarts": ("failed and restarts", "and systemd restarts it"),
    "unstarted": ("did not start and stays down", "and systemd does not restart it"),
    "timer unstarted": ("did not start", "and its timer runs it again within 15 minutes"),
    "unread": ("failed, and its state could not be read", "so whether it restarts is unknown"),
}


# Execution's units, whose pages give the step at the broker where a start served nothing.
EXECUTION_UNIT = re.compile(r"ithildin-execution@[1-9][0-9]{0,2}\.service")
# The step at the broker where caps.toml cannot say this environment's own. It is
# core.broker_step's CONSOLE_STEP, which tests/test_host_script.py pins it to.
CONSOLE = (
    "Cancel each order still open in the account at the broker's own site, and leave the "
    "kill switch pulled"
)
# The exit with which an execution start that could not confirm its image's digest ends.
NO_DIGEST = "2"
# The exit with which one ends that found no plan or strategies it can run, runtime/entry.py's
# EXIT_PLAN, which tests/test_host_script.py pins it to.
NO_PLAN = "6"
# The exit with which a capped container's restart ends where its restart switch does not read
# on, runtime/units.py's RESTART_REFUSED, which tests/test_host_script.py pins it to.
REFUSED = "8"


def failed_count(state: Mapping[str, str]) -> int | None:
    """The count of restarts the start that failed was handed, or `None` where unread.

    A unit waiting in `auto-restart` has not yet counted the restart it waits
    on, so its `NRestarts` is the failed start's own count. Past that, systemd
    has counted the next start, so the failed one's is one fewer.
    """
    count = state.get("NRestarts", "")
    if not count.isdigit():
        return None
    if state.get("SubState", "") == "auto-restart":
        return int(count)
    return max(int(count) - 1, 0)


def execution_step(
    unit: str,
    state: Mapping[str, str],
    caps: Mapping[str, object] | None,
    *,
    after_stop: bool = False,
) -> str:
    """The broker step an execution unit's page adds, or "" where its start served cancels.

    A start that ends with 2 could not confirm its image's digest, so it ran
    nothing and served neither a cancel nor the kill switch. One that ends with 6 has no plan or
    strategies it can run, and served neither as well. A start past
    `execution_halted_past` restarts of its own instance had come up halted, sending no new order,
    and fails too. Each leaves no instance's cancel to count on, so the page
    gives the step at the broker, which caps.toml words for this environment.
    Where caps.toml cannot be read, the count is not judged, and the step is
    the VM's own where its part reads on a VM that runs the release's layer,
    and the general one otherwise. After the supervisor ended the session, `after_stop`, a
    start's restarts neither count nor halt, so its count is not judged.
    """
    if not EXECUTION_UNIT.fullmatch(unit):
        return ""
    console = caps.get("console") if caps is not None else None
    limit = caps.get("execution_halted_past") if caps is not None else None
    step = console if isinstance(console, str) and console else CONSOLE
    if state.get("ExecMainStatus") == NO_DIGEST:
        return (
            " This start could not confirm its image's digest, so it ran nothing and served "
            f"neither a cancel nor the kill switch. {step}."
        )
    if state.get("ExecMainStatus") == NO_PLAN:
        return (
            " This start found no plan or strategies it can run, so it ran nothing and served "
            f"neither a cancel nor the kill switch. {step}."
        )
    count = failed_count(state)
    if isinstance(limit, int) and not isinstance(limit, bool) and count is not None:
        if count > limit and not after_stop:
            return (
                f" This start was past its limit of {limit} restarts in the session, so it had "
                "come up halted and sent no new order, and it failed too. "
                f"{step}."
            )
    return ""


# How host/ithildin_provision.py's pin step starts a line that refuses a release's layer.
LAYER_REFUSED = "release layer refused: "
# How the launch hook's own line ends where it gave the launch up.
LAUNCH_GIVEN_UP = "the launch hook was abandoned"


def abandoned(unit: str, said: str) -> bool:
    """Whether the launch hook's step gave the launch up, so its VM never enters service."""
    return unit == HOOK_UNIT and said.endswith(LAUNCH_GIVEN_UP)


def pin_step(unit: str, said: str, caps: Mapping[str, object] | None) -> str:
    """The broker step every page of the pin step's unit adds, or "" for another unit.

    The launch hook's page adds it too where that step gave the launch up, because the VM never
    enters service, and where it was replacing one that was lost, nothing else serves either.

    A pin step that did not pass starts no unit of the run on its VM, so nothing the start
    would have run serves a cancel or a pull of the kill switch. A VM started beside the one it
    replaces can fail here too, while execution on the old one still serves both, so the
    sentence speaks for its own VM. A refused layer installs no unit either, so its words name
    the layer. The step is caps.toml's, which on shadow says no step waits at a broker. It
    stands on every page, one of a pin step a person restarted beside a running instance
    included, because it asks only for cancels and a pull that stands.
    """
    gave_up = abandoned(unit, said)
    if unit != PIN_UNIT and not gave_up:
        return ""
    console = caps.get("console") if caps is not None else None
    step = console if isinstance(console, str) and console else CONSOLE
    if gave_up:
        return (
            " This VM never enters service. Where it is replacing a VM whose execution still runs, "
            "that VM serves a cancel and a pull of the kill switch. Where that VM is gone, nothing "
            f"serves either until a new VM enters service. {step}."
        )
    if said.startswith(LAYER_REFUSED):
        return (
            " No container runs to act on a cancel or a pull of the kill switch until a "
            f"release's layer installs. {step}."
        )
    return (
        " No unit of the run started on this VM, so until execution runs here, this VM serves no "
        "cancel and no pull of the kill switch. Where it is replacing a VM whose execution still "
        "runs, that VM serves both. "
        f"{step}."
    )


def alarm_text(
    unit: str,
    environment: str,
    state: Mapping[str, str],
    said: str = "",
    step: str = "",
    blocked: Sequence[str] = (),
) -> tuple[str, str]:
    """The page's title and body for a unit that failed, saying whether it restarts.

    `said` is a provisioning step's own last line in the run that failed, which the body
    quotes. `step` is `execution_step`'s or `pin_step`'s, which the body ends with. `blocked` is
    `blocked_by`'s, which names what held back a unit that did not start.
    """
    result = state.get("Result") or "unknown"
    happened = outcome_of(unit, state, blocked)
    headline, then = _OUTCOMES[happened]
    restarts = state.get("NRestarts") or "0"
    if happened == "limit" and restarts.isdigit() and result != "start-limit-hit":
        # systemd 259 counts the restart the limit refused, so the restarts that ran are one fewer.
        restarts = str(int(restarts) - 1)
    status = state.get("ExecMainStatus") or "unknown"
    if happened == "unread":
        restarts = "an unknown number of"
    title = f"ithildin {environment}: {unit} {headline}"
    killed = (
        " A status of 137 is a kill, such as the host's watchdog's, whose own journal "
        "`journalctl -u ithildin-watchdog` names each container it killed."
        if status == "137"
        else ""
    )
    first = (
        f" Read `systemctl status {unit}` and `systemctl is-system-running` first, to learn "
        "whether it runs and whether systemd answers."
        if happened == "unread"
        else ""
    )
    if status == REFUSED and happened == "down":
        # The switch refused a restart, so the owner's restart by hand is what brings it back.
        killed += (
            f" A status of {REFUSED} is its restart switch refusing a restart, because the "
            "switch did not read on. Turning the switch on restarts nothing, so the unit waits "
            "for the next morning's start or the owner's restart by hand on the VM. While the "
            "switch is off, the next crash takes no restart either, so turn it back on once "
            "the evidence is read, as `Turn a container's restarts off` in "
            "docs/what-a-person-runs.md says."
        )
    why = f" It said: {said}" if said else ""
    again = f"run `systemctl reset-failed {unit}` and start it again."
    if unit in RUN_ENTRY and (unit == PIN_UNIT or happened == "unstarted"):
        # The run's units require the pin check, and starting it alone starts none of them.
        again = (
            "run `systemctl start ithildin-stop.service`, then `systemctl start "
            "ithildin-start.service`, which checks the pin again and starts the run."
        )
    elif happened == "unstarted":
        again = f"run `systemctl start {unit}`."
    elif happened in ("timer unstarted", "night unstarted"):
        again = "let its timer run it again."
    elif status == NO_PLAN and happened in ("down", "restarts"):
        # Its causes ask for different steps, and only the process knows which it met.
        again = (
            "take the step the unit's own `ALARM` or `MONITORING` line in that journal names, "
            "since a start of this unit alone may read the same answer again."
        )
    elif abandoned(unit, said):
        again = (
            "start nothing on this VM, which its group ends. The group's next VM runs the same "
            "checks again."
        )
    elif unit == "ithildin-clock.service":
        # The launch hook requires the clock step, and starting the step alone starts no hook.
        again = (
            "run `systemctl reset-failed ithildin-clock.service`, then `systemctl restart "
            "ithildin-hook.service`, which runs the clock step again before the hook. At a "
            "launch, the group replaces the VM if the hook's heartbeat runs out first."
        )
    if happened in ("unstarted", "timer unstarted", "night unstarted"):
        # No run of it started, so its result, status and count are its last run's, and no
        # line of that run is quoted.
        body = (
            f"{unit} {headline}, {then}. No run of it started, because "
            f"{', '.join(blocked)}. Its result, status and restart count are left from its "
            f"last run, so they say nothing of this start. Read `journalctl -u {unit}`, fix "
            f"each unit named here as its own page says, then {again}{step}"
        )
        return title, body
    body = (
        f"{unit} {headline}, {then}.{why}{first} Its result is {result}, its main process last "
        f"ended with status {status}, and it has restarted {restarts} times since its last "
        f"start.{killed} Read `journalctl -u {unit}` and the stop records under {STOPS}, "
        f"fix the cause, then {again}{step}"
    )
    return title, body


def blocked_by(unit: str, runner: Run = run) -> list[str]:
    """Each unit `unit` requires that is not running, as a clause naming it, or none.

    A unit it requires that failed held back its start. So does one that failed and is
    restarting, such as Docker, and one that itself did not start, such as the pin check
    the supervisor requires when the firewall step failed. Every unit a unit here requires
    is a step that stays active once it ran, or Docker, so a healthy one reads `active`.
    Where either read fails, nothing is named, since nothing then shows that a unit it
    requires held its start back.
    """
    shown = runner(["systemctl", "show", unit, "--property=Requires", "--value"])
    needs = shown.stdout.split() if shown.returncode == 0 else []
    if not needs:
        return []
    states = runner(
        [
            "systemctl",
            "show",
            "--property=Id",
            "--property=ActiveState",
            "--property=SubState",
            *needs,
        ]
    )
    if states.returncode != 0:
        return []
    named: list[str] = []
    for block in states.stdout.split("\n\n"):
        fields = dict(line.partition("=")[::2] for line in block.splitlines())
        name, active, sub = fields.get("Id"), fields.get("ActiveState"), fields.get("SubState")
        if name and active == "failed":
            named.append(f"{name}, which it requires, failed")
        elif name and active == "inactive":
            named.append(f"{name}, which it requires, did not start")
        elif name and sub in ("auto-restart", "auto-restart-queued"):
            # Docker's own unit restarts 2 seconds after a failed start, so it waits there
            # while this handler looks. A unit in its first start reads activating too, and
            # held nothing back, so only the wait for a restart names it.
            named.append(f"{name}, which it requires, failed and is restarting")
    return named


def provision_said(unit: str, runner: Run = run) -> str:
    """A provisioning step's last line of its own in the run that failed, or what stands in.

    It reads only that run's lines, by systemd's id for the run, so a run killed before it
    wrote a line never quotes an earlier run's. Another unit gets nothing, and neither does
    the overnight replay's where its provisioning step succeeded and its container failed.
    """
    if unit not in PROVISIONING | NIGHT:
        return ""
    shown = runner(["systemctl", "show", unit, "--property=InvocationID", "--value"])
    invocation = shown.stdout.strip()
    if shown.returncode != 0 or not invocation.isalnum():
        return "nothing could be read of its run's own lines"
    read = runner(
        ["journalctl", f"_SYSTEMD_INVOCATION_ID={invocation}", "--output=cat", "--no-pager"]
    )
    mine = [line for line in read.stdout.splitlines() if line.startswith(PROVISION_SAYS)]
    if read.returncode != 0 or not mine:
        # journald can file a run's last line after systemd has forgotten the run's id, so
        # this says only what was found.
        return "no line of its own was found for its last run"
    if unit in NIGHT and mine[-1].startswith(PROVISION_SAYS + REPLAY_PICKED):
        return ""
    last = mine[-1].removeprefix(PROVISION_SAYS)
    # A long line keeps its end, which says what the step did about the cause.
    return last if len(last) <= 300 else f"{last[:250]} ... {last[-45:]}"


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


def due(record: Mapping[str, object] | None, happened: str, now: float) -> bool:
    """Whether an outcome pages: any but a repeat of a held outcome, or one an hour on.

    Only an exact repeat of the last page is held, so any change of outcome pages and a
    failure always reaches the owner. A unit that restarts can fail again on its own, and
    so can one whose state could not be read, since nothing shows it does not restart, and
    so can the credential writer, shadow's evening step and paper's overnight replay, whose own
    timers run them again, and the last send of waiting pages, which systemd starts again each
    minute, so a repeat of any of these is held for `REPEAT`, which bounds a crash loop. Another
    unit that stays down or reached its limit fails again only after a person or a timer starts
    it, and each such failure is news. This is the host's own rule, beside `adapters/ntfy.Pager`,
    because the handler must page when the image or the forwarder is what failed, so it
    runs without the package. It times on the monotonic clock, which a reboot restarts
    along with `/run`, so a step of the wall clock holds no page. An execution page that
    gives the step at the broker, `alarm`'s outcome ending " at the broker", is held as
    its outcome is, and pages at once where the last page gave no such step.
    """
    held = (
        "restarts",
        "unread",
        "timer",
        "timer unstarted",
        "evening",
        "night",
        "last pages",
        "night unstarted",
    )
    base = happened.removesuffix(" at the broker")
    if base not in held or record is None or record.get("outcome") != happened:
        return True
    at = record.get("at")
    return not isinstance(at, (int, float)) or now - at >= REPEAT


def _last(alarms: Path, unit: str) -> dict[str, object] | None:
    try:
        found = json.loads((alarms / f"{unit}.json").read_text())
    except (OSError, ValueError):
        return None
    return found if isinstance(found, dict) else None


def _push(
    unit: str,
    address: str,
    title: str,
    body: str,
    send: Callable[[str, str, str], int],
    pause: Callable[[float], None],
) -> bool:
    for attempt in range(1, TRIES + 1):
        try:
            status = send(address, title, body)
        except Exception as error:
            said = f"{type(error).__name__}"
        else:
            if 200 <= status < 300:
                say(f"paged: {title}")
                return True
            said = f"HTTP {status}"
        say(f"the page for {unit} was refused on try {attempt} of {TRIES}: {said}")
        if attempt < TRIES:
            pause(PAUSE)
    return False


def alarm(
    unit: str,
    *,
    runner: Run = run,
    settings: Path = HOST_SETTINGS,
    send: Callable[[str, str, str], int] = post,
    pause: Callable[[float], None] = time.sleep,
    alarms: Path = ALARMS,
    clock: Callable[[], float] = time.monotonic,
    caps_path: Path = CAPS,
    release_caps: Path = RELEASE_CAPS,
) -> int:
    """Page that `unit` failed, where its outcome is due, and return 0, or 1 on a refused page.

    It reads the unit's state again after a page, and pages once more where the outcome
    changed meanwhile, because systemd merges a failure that comes while this handler
    still runs into the run already going, such as the crash that reaches the limit.
    """
    try:
        environment, address = host_settings(settings)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as error:
        say(f"no page for {unit}: the host's settings cannot be read: {type(error).__name__}")
        return 1
    try:
        caps: dict[str, object] | None = read_caps(caps_path, release_caps)
    except CapUnread:
        # The page goes on and judges no count. Its step at the broker is still the VM's
        # own where the VM's part reads, as on a VM whose release's part a refused layer
        # removed, and the general step otherwise.
        caps = None
    wording = caps if caps is not None else vm_words(caps_path)
    paged: str | None = None
    # What held the start back, as the first look found it. The second look keeps it while
    # the unit still reads inactive, since a unit it requires that recovered meanwhile
    # starts no run of this one.
    held_back: list[str] = []
    # Once the supervisor ended the session, execution's restarts neither count nor halt.
    after_stop = (
        caps is not None and EXECUTION_UNIT.fullmatch(unit) is not None and ended(caps, runner)
    )
    for _ in range(2):
        state = unit_state(unit, runner)
        # Only an inactive unit can be one whose start a unit it requires held back.
        inactive = state.get("ActiveState") == "inactive"
        blocked = (held_back or blocked_by(unit, runner)) if inactive else []
        held_back = blocked
        step = execution_step(unit, state, wording, after_stop=after_stop)
        # A page that gives the step at the broker is an outcome of its own, so an earlier
        # page of a start that served cancels does not hold it back for an hour.
        happened = outcome_of(unit, state, blocked) + (" at the broker" if step else "")
        if happened == paged:
            break
        if not due(_last(alarms, unit), happened, clock()):
            say(f"held the page for {unit}, whose outcome is {happened} as when it last paged")
            break
        # A start the limit refused gets no run of its own, so the last run's line would be
        # an earlier, passing run's.
        said = (
            "systemd refused the start at its limit, so no run wrote a line"
            if unit in PROVISIONING and state.get("Result") == "start-limit-hit"
            else provision_said(unit, runner)
        )
        # A held-back start ran nothing, so its last run's line does not say what stopped it.
        step += pin_step(unit, "" if blocked else said, wording)
        title, body = alarm_text(unit, environment, state, said, step, blocked)
        if not _push(unit, address, title, body, send, pause):
            return 1
        try:
            alarms.mkdir(mode=0o700, parents=True, exist_ok=True)
            (alarms / f"{unit}.json").write_text(json.dumps({"outcome": happened, "at": clock()}))
        except OSError as error:
            # The record only holds back a repeat, so a missing one means a later page.
            say(f"no record of the page for {unit}: {type(error).__name__}")
        paged = happened
    return 0


# 2. The OnFailure handler: the restart cap


class CapUnread(Exception):
    """`CAPS` could not be read, or holds no table the handler can count from."""


def _load(path: Path) -> dict[str, object]:
    try:
        return tomllib.loads(path.read_text())
    except (OSError, ValueError, tomllib.TOMLDecodeError) as error:
        raise CapUnread(f"{path} cannot be read: {type(error).__name__}") from None


def vm_words(path: Path = CAPS) -> dict[str, object] | None:
    """The VM's own step at the broker and its accounts, where the VM runs the release's layer.

    A page reads them from the VM's part of the table when the merged table cannot be read,
    as when a refused layer removed the release's part. A VM that installs every host file
    has one file, so a page there gives the general words, as before.
    """
    try:
        table = _load(path)
    except CapUnread:
        return None
    if "counts" not in table:
        return None
    console, accounts = table.get("console"), table.get("accounts")
    words: dict[str, object] = {}
    if isinstance(console, str) and console:
        words["console"] = console
    if isinstance(accounts, list):
        words["accounts"] = accounts
    return words or None


def read_caps(path: Path = CAPS, release: Path = RELEASE_CAPS) -> dict[str, object]:
    """The failure handler's table, as one file before #726 wrote it.

    Where the VM's part names `[counts]`, the VM runs the release's layer, so the release's
    part is read beside it, each of its values checked against a range, and each unit
    named with no instance number expanded into one per instance the VM's counts name.
    Either file that does not parse, or holds a value out of its range, raises `CapUnread`,
    and the handler's page goes on and says the cap could not be checked.
    """
    table = _load(path)
    if not isinstance(table.get("deployment"), str) or not _DEPLOYMENT.fullmatch(
        table["deployment"]
    ):
        raise CapUnread(f"{path} names no deployment")
    if not isinstance(table.get("folder"), str) and not isinstance(table.get("bucket"), str):
        raise CapUnread(f"{path} names no folder and no bucket")
    if "counts" not in table:
        return table
    theirs = _load(release)
    problems = release_problems(theirs) + count_problems(table.get("counts"), theirs.get("most"))
    if problems:
        raise CapUnread(f"{release} or {path} holds {problems[0]}")
    return merged(table, theirs)


# The ranges a value of the release's part of the table must fall in, which the pin step's
# reader of a release's layer checks too, through this file.
_COMPONENT = re.compile(r"[a-z]{1,20}")
_UNIT = re.compile(r"ithildin-([a-z]{1,20})(@?)\.service")
_MOST_CAP = 20
_MOST_INSTANCES = 9
_MOST_HALTED_PAST = 100
_EXIT_CODES = range(1, 256)


def _whole(value: object, low: int, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def release_problems(table: Mapping[str, object]) -> list[str]:
    """What is wrong with the release's part of the table, each named, or nothing.

    Every key is one the reader knows: `execution_halted_past`, `most`, and a table for
    each capped container, with its cap, class, unit and the exit codes its unit does not
    restart, each in its range. `most` names each container the release runs, the
    supervisor and the forwarder among them, each at least one.
    """
    problems: list[str] = []
    if not _whole(table.get("execution_halted_past"), 0, _MOST_HALTED_PAST):
        problems.append("no execution_halted_past from 0 to 100")
    most = table.get("most")
    if not isinstance(most, dict) or not most:
        problems.append("no table most")
        most = {}
    for name, value in most.items():
        if not _COMPONENT.fullmatch(name) or not _whole(value, 1, _MOST_INSTANCES):
            problems.append(f"most of {name!r} out of its range from 1 to 9")
    for name in ("supervisor", "forwarder"):
        if name not in most:
            problems.append(f"no most of {name}")
    for name, entry in table.items():
        if name in ("execution_halted_past", "most"):
            continue
        if not isinstance(entry, dict) or not _COMPONENT.fullmatch(name):
            problems.append(f"a key {name!r} no reader knows")
            continue
        if sorted(entry) != ["cap", "keeps", "order_path", "unit"]:
            problems.append(f"{name}'s table with keys {sorted(entry)}")
            continue
        unit = entry["unit"]
        matched = _UNIT.fullmatch(unit) if isinstance(unit, str) else None
        if matched is None or matched.group(1) != name or name not in most:
            problems.append(f"{name}'s unit {unit!r}, which is not its own")
        if not _whole(entry["cap"], 0, _MOST_CAP):
            problems.append(f"{name}'s cap out of its range from 0 to 20")
        if not isinstance(entry["order_path"], bool):
            problems.append(f"{name}'s order_path, which is no true or false")
        keeps = entry["keeps"]
        if not isinstance(keeps, list) or not all(_whole(k, 1, 255) for k in keeps):
            problems.append(f"{name}'s keeps, which are not exit codes from 1 to 255")
    return problems


def count_problems(counts: object, most: object) -> list[str]:
    """What is wrong with the VM's counts against the most the release allows, or nothing.

    The VM's counts name exactly the containers the release's `most` names, each from one
    to its most, and one VM, because no read across a deployment's VMs is built, and a
    count that cannot be checked against the others refuses rather than reading as one.
    """
    if not isinstance(counts, dict):
        return ["no table counts"]
    if not isinstance(most, dict):
        return ["no table most"]
    problems: list[str] = []
    if counts.get("vms") != 1:
        problems.append(
            f"vms = {counts.get('vms')!r}, and a deployment across more than one VM has no "
            "read of the other VMs' counts, so its counts cannot be checked"
        )
    named = sorted(set(counts) - {"vms"})
    if named != sorted(most):
        problems.append(f"counts of {named}, where the release runs {sorted(most)}")
    for name, limit in most.items():
        value = counts.get(name)
        if name in counts and not _whole(value, 1, limit if isinstance(limit, int) else 0):
            problems.append(f"a count of {value!r} {name}, where the release allows 1 to {limit}")
    return problems


def merged(vm: Mapping[str, object], release: Mapping[str, object]) -> dict[str, object]:
    """The table as one file before #726 wrote it, from the VM's part and the release's.

    Each templated unit, `ithildin-data@.service`, becomes one unit per instance the VM's
    counts name. Both parts are checked first, by `release_problems` and `count_problems`.
    """
    counts = vm["counts"]
    assert isinstance(counts, dict)
    table: dict[str, object] = {k: v for k, v in vm.items() if k != "counts"}
    table["execution_halted_past"] = release["execution_halted_past"]
    for name, entry in release.items():
        if not isinstance(entry, dict) or name == "most":
            continue
        unit = str(entry["unit"])
        units = (
            [unit.replace("@.", f"@{n}.") for n in range(1, int(counts[name]) + 1)]
            if "@." in unit
            else [unit]
        )
        table[name] = {
            "cap": entry["cap"],
            "order_path": entry["order_path"],
            "units": units,
            "keeps": entry["keeps"],
        }
    return table


def component_of(unit: str, table: Mapping[str, object]) -> tuple[str, Mapping[str, object]] | None:
    """The capped component whose units include `unit`, with its entry, or `None`."""
    for name, entry in table.items():
        if isinstance(entry, dict) and unit in entry.get("units", ()):
            return name, entry
    return None


def restarts_ran(state: Mapping[str, str]) -> int:
    """The restarts systemd ran of one unit, or is about to, this session.

    A restart waits `RestartSec` after a crash, so a unit the handler reads in
    `auto-restart` counts the restart it waits on. systemd 259 adds that restart
    to `NRestarts` as it queues it, so `auto-restart-queued` adds nothing more.
    systemd 259 also counts the restart its start limit refused, so the count
    never passes the unit's own limit, its burst less the first start. A unit
    with no start limit has its whole count.
    """
    count = state.get("NRestarts", "")
    ran = int(count) if count.isdigit() else 0
    if state.get("SubState", "") == "auto-restart":
        ran += 1
    burst = start_limit(state)
    return ran if burst is None else min(ran, burst - 1)


def kept(state: Mapping[str, str], keeps: Iterable[int]) -> bool:
    """Whether a unit failed on an exit its unit does not restart, which keeps its own outcome."""
    status = state.get("ExecMainStatus", "")
    return (
        state.get("ActiveState") == "failed"
        and state.get("ExecMainCode") == "1"
        and status.isdigit()
        and int(status) in set(keeps)
    )


def down(state: Mapping[str, str], keeps: Iterable[int]) -> bool:
    """Whether a unit is down for the cap: failed on an exit `keeps` does not list.

    An exit on a code the caps table lists in `keeps` keeps the outcome
    docs/what-a-person-runs.md's table gives it. The table leaves out 8, a restart
    the unit's switch refused, so that unit is down though systemd restarts it no
    further. A clean end, or a stop by
    the stop timer or a person, leaves the unit inactive rather than failed, so
    neither is down. The supervisor is the one exception: a person's stop of it
    mid-session ends it on exit 7, which its unit restarts after a SIGTERM from
    outside systemd, so that stop reads as down and reaches the cap, as any other
    down instance does, which fails safe. A unit whose state systemd would not give
    is down, because nothing shows it runs.
    """
    if not state:
        return True
    return state.get("ActiveState") == "failed" and not kept(state, keeps)


def running(state: Mapping[str, str]) -> bool:
    return state.get("ActiveState") in ("active", "activating", "reloading")


def reached(
    states: Mapping[str, Mapping[str, str]], cap: int, keeps: Iterable[int]
) -> tuple[bool, int, int]:
    """Whether the cap is reached, the restarts across the instances, and how many run.

    The cap of N is reached when the instances' restarts together pass N, or
    when no instance runs and one is down. An instance that ended cleanly, or on
    an exit `keeps` lists, is neither down nor running, so instances
    that all ended that way reach nothing. One instance at its own limit, N
    restarts, reaches nothing while another runs.
    """
    count = sum(restarts_ran(state) for state in states.values())
    live = sum(running(state) for state in states.values())
    every = live == 0 and any(down(state, keeps) for state in states.values())
    return count > cap or every, count, live


def canonical(record: Mapping[str, object]) -> bytes:
    """A record's bytes as core/codec.py writes them: keys sorted, no spaces, text as UTF-8.

    Every value here is text or a whole number, where RFC 8785 and Python's own
    JSON agree, and tests/test_restart_cap.py decodes the bytes with the codec.
    """
    return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class StoreFailed(Exception):
    """The store did not take a create, or did not answer."""


class Folder:
    """Creates a blob in the folder an environment on one machine keeps in place of S3.

    As adapters/folder.py's create does: the bytes go to a temporary file under
    `.incoming/`, which is linked to the key, so a key that exists is never
    written over and a reader sees no blob or the whole blob.
    """

    def __init__(self, root: Path) -> None:
        self.root = root

    def create(self, key: str, data: bytes) -> bool:
        """Create `key` and return true, or return false where it already holds a blob."""
        path = self.root.joinpath(*key.split("/"))
        incoming = self.root / ".incoming" / uuid.uuid4().hex
        try:
            # The store's default access list reaches a folder made here, as one the
            # adapter makes, so the containers still read and write under it.
            incoming.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(incoming, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
            try:
                os.write(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            path.parent.mkdir(parents=True, exist_ok=True)
            os.link(incoming, path)
        except FileExistsError:
            return False
        except OSError as error:
            raise StoreFailed(f"{key}: {type(error).__name__}: {error}") from None
        finally:
            incoming.unlink(missing_ok=True)
        return True


def _provision() -> object:
    """The provisioning script beside this one, for its signer and the VM's own credential."""
    spec = importlib.util.spec_from_file_location(
        "ithildin_provision", Path(__file__).with_name("ithildin_provision.py")
    )
    if spec is None or spec.loader is None:
        raise StoreFailed("the provisioning script beside this one cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    # dataclasses looks a class's module up by name, so the module is registered first.
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as error:  # noqa: BLE001 - a script that cannot load stores nothing
        sys.modules.pop(spec.name, None)
        raise StoreFailed(
            f"the provisioning script beside this one cannot be loaded: {type(error).__name__}"
        ) from None
    return module


class Bucket:
    """Creates a blob in the environment's bucket, under the VM's own role.

    Only root reaches the instance metadata service. The VM's own grant creates a
    run's halt and its cap records and nothing a clear writes, by the bootstrap's
    `CreateARunsHaltAndItsCapRecords`, so until the owner applies that the bucket
    refuses the create and the handler pages to pull the kill switch. The roles it
    assumes for the containers write more, as 07-deployment.md's "What reaching a
    component's restart cap does" says, and this class assumes none. Each create
    carries `If-None-Match`, which the bucket requires, so a key that exists is kept.
    """

    def __init__(self, bucket: str, region: str) -> None:
        self.bucket, self.region = bucket, region

    def create(self, key: str, data: bytes) -> bool:
        provision: object = _provision()
        try:
            code = provision._code  # type: ignore[attr-defined]
            identity, credential = provision.metadata()  # type: ignore[attr-defined]
            aws = provision.Aws(identity.region, credential)  # type: ignore[attr-defined]
            path = urllib.parse.quote(key, safe="/-_.~")
            url = f"https://{self.bucket}.s3.{self.region}.amazonaws.com/{path}"
            checksum = base64.b64encode(hashlib.sha256(data).digest()).decode()
            status, body = aws.call(
                "s3",
                url,
                method="PUT",
                body=data,
                **{"If-None-Match": "*", "x-amz-checksum-sha256": checksum},
            )
        except Exception as error:  # noqa: BLE001 - any fault is a store that did not take it
            # Only the provisioning script's own failures are written to name no secret. Any
            # other error's text can quote what it was given, a header holding the session's
            # token included, so it is named by its type alone.
            failed = getattr(provision, "Failed", ())
            said = f": {error}" if isinstance(error, failed) else ""
            raise StoreFailed(f"{key}: {type(error).__name__}{said}") from None
        if status == 200:
            return True
        if status == 412:
            return False
        # The code alone, never the message, which names the account and the role.
        raise StoreFailed(f"{key}: S3 answered {status} {code(body)}")


def store_of(table: Mapping[str, object]) -> Folder | Bucket:
    folder = table.get("folder")
    if isinstance(folder, str):
        return Folder(Path(folder))
    return Bucket(str(table["bucket"]), str(table.get("region") or "us-east-1"))


def run_of(release_file: Path, boot_id: Path) -> str | None:
    """The run the local release file names, where the supervisor wrote it on this boot.

    The supervisor writes the release, the run and the boot, one a line, and the
    morning start removes the file, so a file left from another run or before a
    reboot names no run.
    """
    try:
        lines = release_file.read_text().split("\n")
        boot = boot_id.read_text().strip()
    except (OSError, UnicodeDecodeError):
        return None
    if len(lines) != 4 or lines[3] or lines[2] != boot or not _RUN.fullmatch(lines[1]):
        return None
    return lines[1]


def _key(deployment: str, run: str, name: str) -> str:
    return f"runs/{deployment}/{run}/{name}"


def restarts(n: int) -> str:
    return f"{n} restart" if n == 1 else f"{n} restarts"


def cap_words(
    component: str, count: int, cap: int, live: int, instances: int, last: str
) -> tuple[str, str]:
    """Why the cap is reached, and what then happens to its instances, as two sentences."""
    them = "its instance" if instances == 1 else f"its {instances} instances"
    if count > cap:
        why = f"{them} ran {restarts(count)} in this session, past its cap of {cap}"
    else:
        why = (
            f"no instance of it runs, after {restarts(count)} this session, under its cap of {cap}"
        )
    if live:
        then = (
            f"{live} of {them} still run and restart under their own limits, and the halt "
            "stands for the session all the same."
        )
    else:
        then = (
            "No instance of it runs, and none does until the next morning's start clears its "
            "count, or until the owner restarts it by hand on the VM, which the operator cannot "
            "reach."
        )
    return f"{component} reached its restart cap: {why}. Its last exit: {last}", then


def _marked(mark: Path) -> object:
    """The run a record of a stored cap names, or `None`."""
    try:
        found = json.loads(mark.read_text())
    except (OSError, ValueError):
        return None
    return found.get("run") if isinstance(found, dict) else None


def pull_words(table: Mapping[str, object] | None) -> str:
    """The command that stops trading on each account of this environment, as a page gives it."""
    accounts = table.get("accounts") if table is not None else None
    names = [a for a in accounts if isinstance(a, str)] if isinstance(accounts, list) else []
    if not names:
        return "`ithildin switch pull --account <account>` for each account `ithildin status` lists"
    return " and ".join(f"`ithildin switch pull --account {name}`" for name in names)


def ended(table: Mapping[str, object], runner: Run) -> bool:
    """Whether the supervisor ended the session: its run's stop is stored, or no session is due.

    The supervisor exits 0 once its run's stop is stored, or on a day with no
    ping due, when it writes no release file and leaves no run to halt, as
    docs/what-a-person-runs.md's table of exit codes says, and its unit then stays
    inactive until the stop timer stops `ithildin.target`. So a worker that
    fails in that gap fails after the session's end, and halts nothing. It reads the
    main process's exit rather than the unit's `Result`, because `systemctl
    reset-failed` sets that to success on a supervisor that ended on another code.
    """
    entry = table.get("supervisor")
    if not isinstance(entry, dict):
        return False
    units = [str(u) for u in entry.get("units", ())]
    states = [unit_state(u, runner) for u in units]
    return bool(states) and all(
        state.get("ActiveState") == "inactive"
        and state.get("ExecMainCode") == "1"
        and state.get("ExecMainStatus") == "0"
        for state in states
    )


def restart_cap(
    unit: str,
    *,
    runner: Run = run,
    caps: Path = CAPS,
    release_caps: Path = RELEASE_CAPS,
    settings: Path = HOST_SETTINGS,
    alarms: Path = ALARMS,
    release_file: Path = RELEASE_FILE,
    boot_id: Path = BOOT_ID,
    store: Callable[[Mapping[str, object]], Folder | Bucket] = store_of,
    send: Callable[[str, str, str], int] = post,
    pause: Callable[[float], None] = time.sleep,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    sent: set[str] | None = None,
) -> int:
    """Halt trading where `unit`'s component, one the order path depends on, reached its cap.

    It counts only while `ithildin.target` is active and the supervisor has not
    ended the session, so the stop timer's stop, a unit a person runs outside the
    session and a worker that fails once the supervisor has exited 0, which it
    does after the run's stop is stored or on a day with no ping due, reach
    nothing.
    A component of any other class pages through the handler and stays down, as
    before. Where the cap is reached it stores the cap's record, then the run's
    halt, each created only where absent, so an earlier halt is kept and the
    record still names the cap. It pages once, and a record under `alarms`, which
    the morning start clears, holds back a second halt and page in the session.
    A fault in any step, one this code did not foresee included, pages and
    returns 1, writing no such record, so the next failure tries again. Host
    settings it cannot read leave it no address to page, so it stores the halt
    all the same, says so in its journal, and returns 1. `sent`
    holds the titles this handler's run has paged, so its second check tries the
    store again and repeats no page.
    """
    unread = ""
    try:
        environment, address = host_settings(settings)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as error:
        # The push address is in this file, so nothing can page, and the halt is all that is
        # left. Storing it needs only the caps file and the release file.
        unread = type(error).__name__
        environment, address = "", ""
    paged: set[str] = set() if sent is None else sent

    def page(title: str, body: str) -> bool:
        if unread:
            say(f"{title}: not paged, since the host's settings cannot be read: {unread}")
            return False
        if title in paged:
            say(f"{title}: paged already by this run of the handler")
            return True
        if _push(unit, address, f"ithildin {environment}: {title}", body, send, pause):
            paged.add(title)
            return True
        return False

    table: Mapping[str, object] | None = None
    try:
        if runner(["systemctl", "is-active", "--quiet", "ithildin.target"]).returncode != 0:
            say(f"{unit} failed while ithildin.target is not active, so its cap counts nothing")
            return 0
        try:
            table = read_caps(caps, release_caps)
        except CapUnread as error:
            page(
                f"{unit}'s restart cap could not be checked",
                f"{unit} failed, and its restart cap could not be checked, because {error}, so "
                "no halt was stored for it. A component with no written class counts as one the "
                f"order path depends on: if it does not run again, pull the kill switch with "
                f"{pull_words(vm_words(caps))}, then read `journalctl -u ithildin-alarm@*`.",
            )
            return 1
        return _capped(unit, table, runner, alarms, release_file, boot_id, store, page, now)
    except Exception as error:  # noqa: BLE001 - a check that breaks must still say so
        page(
            f"{unit}'s restart cap could not be checked",
            f"{unit} failed, and its restart cap could not be checked, because the check "
            f"broke on {type(error).__name__}, so no halt was stored for it. If its component "
            f"does not run again, pull the kill switch with {pull_words(table)}, then read "
            "`journalctl -u ithildin-alarm@*`.",
        )
        return 1


def _capped(
    unit: str,
    table: Mapping[str, object],
    runner: Run,
    alarms: Path,
    release_file: Path,
    boot_id: Path,
    store: Callable[[Mapping[str, object]], Folder | Bucket],
    page: Callable[[str, str], bool],
    now: Callable[[], datetime],
) -> int:
    found = component_of(unit, table)
    if found is None:
        return 0
    component, entry = found
    units = [str(u) for u in entry.get("units", ())]  # type: ignore[union-attr]
    cap = int(entry.get("cap", 0))  # type: ignore[union-attr, call-overload]
    keeps = [int(k) for k in entry.get("keeps", ())]  # type: ignore[union-attr]
    states = {u: unit_state(u, runner) for u in units}
    hit, count, live = reached(states, cap, keeps)
    if not hit:
        say(f"{component}'s instances ran {restarts(count)}, within its cap of {cap}")
        return 0
    if entry.get("order_path", True) is False:  # type: ignore[union-attr]
        say(f"{component} reached its cap, and is no component the order path depends on")
        return 0
    if ended(table, runner):
        say(f"{component} reached its cap after the supervisor ended the session, so no halt")
        return 0
    run_ = run_of(release_file, boot_id)
    mark = alarms / f"cap-{component}.json"
    if run_ is not None and _marked(mark) == run_:
        say(f"{component} reached its cap, and its halt is already stored this session")
        return 0
    state = states.get(unit) or {}
    last = (
        f"{unit} ended with result {state.get('Result') or 'unknown'} and status "
        f"{state.get('ExecMainStatus') or 'unknown'}"
    )
    why, then = cap_words(component, count, cap, live, len(units), last)
    pull = pull_words(table)
    remedy = (
        f"Read `ithildin halt explain` and `journalctl -u {unit}`. The run's halt stops every "
        "new order for the rest of the session, and its cancels still go out. The supervisor "
        "stores no stop after it, so the next session's start holds every strategy until the "
        f"owner runs `ithildin halt clear`, which refuses while the newest run holds the cap's "
        f"record of {component}."
    )
    if run_ is None:
        page(
            f"{component} reached its restart cap, and no run is named to halt",
            f"{why}. {then} No release file of this boot names today's run, so no halt was "
            "stored, and no worker starts without one. If any still runs, pull the kill switch "
            f"with {pull}. {remedy}",
        )
        return 1
    deployment = str(table["deployment"])
    at = _stamp(now())
    record = {
        "format": RECORD_FORMAT,
        "deployment": deployment,
        "run": run_,
        "component": component,
        "count": count,
        "cap": cap,
        "running": live,
        "instances": len(units),
        "last_exit": last,
        "reached_at": at,
    }
    halt = {
        "format": RECORD_FORMAT,
        "deployment": deployment,
        "run": run_,
        "reason": f"{why}. Trading halts for the rest of the session",
        "halted_at": at,
    }
    try:
        where = store(table)
        where.create(_key(deployment, run_, f"caps/{component}.json"), canonical(record))
        ours = where.create(_key(deployment, run_, "halt.json"), canonical(halt))
    except StoreFailed as error:
        page(
            f"{component} reached its restart cap, and the run's halt could not be stored",
            f"{why}. {then} The run's halt could not be stored, so trading may go on: pull the "
            f"kill switch with {pull}. The store said: {error}. {remedy}",
        )
        return 1
    earlier = (
        ""
        if ours
        else " The run already held a halt, which stands, and `ithildin halt explain` names "
        "this cap beside it."
    )
    if not page(
        f"{component} reached its restart cap, and trading halts",
        f"{why}. {then} The run's halt of {run_} is stored.{earlier} {remedy}",
    ):
        return 1
    try:
        alarms.mkdir(mode=0o700, parents=True, exist_ok=True)
        mark.write_text(json.dumps({"run": run_, "count": count}))
    except OSError as error:
        # The record only holds back a second page, and the halt is stored either way.
        say(f"no record of {component}'s cap: {type(error).__name__}")
    return 0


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


def note(seen: dict[str, float], beats: str, folder: str, mask: int, name: str, now: float) -> bool:
    """Apply one event to `seen`, and say whether a unit's folder appeared under `beats`.

    A heartbeat file written or touched is a beat at `now`, and one removed is a unit
    stopped, which is watched no more.
    """
    if folder == beats and mask & _IN_CREATE:
        return True
    if name == "heartbeat" and mask & _IN_DELETE:
        seen.pop(folder, None)
    elif name == "heartbeat":
        seen[folder] = now
    return False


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
                if note(seen, beats.name, folder, mask, name, clock()):
                    look()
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
    """Start the run's units where the boot falls in the window, and say whether it did.

    A target the start timer already started on this boot is left alone, since a
    second start would find it running and fail.
    """
    at = now()
    if not in_window(at, start, stop, zone):
        say(f"a boot at {at:%Y-%m-%dT%H:%M:%SZ} is outside the weekday window, so nothing starts")
        return False
    if runner(["systemctl", "is-active", "--quiet", "ithildin.target"]).returncode == 0:
        say("ithildin.target already runs on this boot, so the boot starts nothing")
        return False
    runner(["systemctl", "start", "--no-block", "ithildin-start.service"])
    say(f"a boot at {at:%Y-%m-%dT%H:%M:%SZ} is inside the weekday window, so the run starts")
    return True


def pin_paged(why: str, since: int, runner: Run = run) -> str:
    """Where a page already says why the pin step did not pass, what says it, or "".

    The pin step that ran and failed pages through its own handler. One a unit it requires
    held back pages through its own handler too, which names that unit. A job the 17:30
    stop cancelled while it waited is the stop's doing, which pages nothing. That is a stop
    that began at or after `since`, the start's wait, in systemd's monotonic microseconds.
    """
    shown = runner(["systemctl", "show", PIN_UNIT, "--property=ActiveState", "--value"])
    state = shown.stdout.strip() if shown.returncode == 0 else ""
    if state == "failed":
        return "Its own page says why"
    # A job cancelled by a person's stop of a unit it requires has no page, though that unit
    # then reads as one that held it back, so a cancel counts only as the 17:30 stop's.
    if state == "inactive" and "canceled" not in why and blocked_by(PIN_UNIT, runner):
        return "Its own page names the unit it requires that held it back"
    if "canceled" in why:
        began = runner(
            ["systemctl", "show", STOP_UNIT, "--property=InactiveExitTimestampMonotonic", "--value"]
        )
        stamp = began.stdout.strip() if began.returncode == 0 else ""
        if stamp.isdigit() and int(stamp) >= since:
            return "The stop cancelled it, and pages nothing"
    return ""


# The log shipper's unit, which only a VM on AWS has, as runtime/units.py writes it.
SHIPPER_UNIT = Path("/etc/systemd/system/ithildin-shipper.service")


def start(
    *,
    runner: Run = run,
    release_file: Path = RELEASE_FILE,
    alarms: Path = ALARMS,
    shipper: Path = SHIPPER_UNIT,
) -> int:
    """Clear the last run's failures, remove its release file, and start the run's units.

    A target or any unit of it that already runs, which a person started by hand or the
    stop timer did not stop, is left alone and fails this start, which pages, since it
    may run on the last run's release. Where the VM ships its logs, it also starts the log
    shipper, which runs outside the run and stays down once it passes its start limit,
    so a shipper that failed yesterday ships again from today's start.
    """
    runner(["systemctl", "reset-failed", "ithildin-*"])
    if shipper.is_file():
        # Its own page says why it failed. Starting a running unit does nothing.
        runner(["systemctl", "start", "--no-block", shipper.name])
    # A new run's first failure of each unit pages again. A record left only holds back
    # one repeat, so a failure to remove it never stops the run.
    try:
        for record in alarms.glob("*.json") if alarms.is_dir() else ():
            record.unlink(missing_ok=True)
    except OSError as error:
        say(f"the last run's page records were not all cleared: {type(error).__name__}")
    target = runner(["systemctl", "is-active", "--quiet", "ithildin.target"]).returncode == 0
    try:
        left = running_units(runner)
    except UnitsUnread as error:
        # What cannot be read may run on the last run's release, so the start waits for a person.
        say(f"the morning start could not tell what runs, so it starts nothing: {error}")
        return 1
    if target or left:
        # A unit a person started by hand after the last stop leaves the target inactive.
        said = "ithildin.target" if target else ", ".join(left)
        say(
            f"{said} was already running at the morning start, so it is left alone. It may "
            "run on the last run's release: run `systemctl start ithildin-stop.service`, then "
            "`systemctl start ithildin-start.service`"
        )
        return 1
    # The workers start once the supervisor writes today's file, never on the last run's.
    release_file.unlink(missing_ok=True)
    # The pin step runs as a transaction of its own, and to its end, before the target's.
    # Where the VM runs the release's layer it installs that layer's units, which must exist
    # before systemd works out what the target's start runs. Its failure pages through its
    # own handler, with its reason. One a unit it requires held back pages through its own
    # handler too, naming that unit, and a job the 17:30 stop cancelled is the stop's doing.
    # In those three the start pages nothing more. Anything else, such as a bus systemctl
    # cannot reach or a pin unit it cannot find, pages through the start's own handler.
    # The start says what the pin step waits on first, so a start that runs out its own
    # limit, as while Docker hangs, leaves that in its journal.
    say(
        f"starting {PIN_UNIT}, which waits on the settings, the firewall, Docker "
        "and a credentials run. If this start runs out its limit, `systemctl list-jobs` "
        "names the unit it still waits on"
    )
    since = time.monotonic_ns() // 1000
    pinned = runner(["systemctl", "start", PIN_UNIT])
    if pinned.returncode != 0:
        why = pinned.stderr.strip() or "systemctl gave no reason"
        paged = pin_paged(why, since, runner)
        if paged:
            say(f"{PIN_UNIT} did not pass, so no unit of the run starts. {paged}: {why}")
            return 0
        raise SystemExit(f"{PIN_UNIT} did not run, so no unit of the run starts: {why}")
    started = runner(["systemctl", "start", "--no-block", "ithildin.target"])
    if started.returncode != 0:
        raise SystemExit(f"ithildin.target did not start: {started.stderr.strip()}")
    say("cleared every ithildin unit's failures, ran the pin step and started ithildin.target")
    return 0


class UnitsUnread(Exception):
    """systemd did not say which units of the run run, which reads as nothing known."""


def running_units(runner: Run = run) -> list[str]:
    """Every service part of `ithildin.target` still running, starting or stopping.

    systemd lists the target's members, each unit that names `PartOf=ithildin.target`,
    as the target's `ConsistsOf`, so the generated units are the one source and a host
    unit outside the run, such as the provisioning step's settings and credential
    writers, is never waited on. Its pin check is part of the run.
    """
    shown = runner(["systemctl", "show", "--property=ConsistsOf", "--value", "ithildin.target"])
    if shown.returncode != 0:
        raise UnitsUnread(f"the run's units could not be listed: {shown.stderr.strip()}")
    members = sorted(name for name in shown.stdout.split() if name.endswith(".service"))
    if not members:
        # The target always names the supervisor, the forwarder and the watchdog.
        raise UnitsUnread("systemd names no service as part of ithildin.target")
    states = runner(["systemctl", "show", "--property=Id", "--property=ActiveState", *members])
    if states.returncode != 0:
        raise UnitsUnread(f"the run's units' states could not be read: {states.stderr.strip()}")
    # `show` prints a block for each unit asked, with a blank line between, and loads a
    # unit to answer, so an instance never started reads as inactive. `list-units` leaves
    # out a unit systemd has not loaded, which is every instance of a stopped run.
    read: dict[str, str] = {}
    for block in states.stdout.split("\n\n"):
        fields: dict[str, str] = {}
        for line in block.splitlines():
            key, _, value = line.partition("=")
            fields[key] = value
        if "Id" in fields:
            read[fields["Id"]] = fields.get("ActiveState", "")
    # Every member asked gets a block, so one with none is a read that failed.
    missing = sorted(set(members) - read.keys())
    if missing:
        raise UnitsUnread(f"systemd gave no state for {', '.join(missing)}")
    # Any active state but a stopped one counts, so a state systemd adds later, or an
    # empty one, reads as running.
    return [member for member in members if read[member] not in ("inactive", "failed")]


def stop(
    *,
    runner: Run = run,
    release_file: Path = RELEASE_FILE,
    pause: Callable[[float], None] = time.sleep,
    within: float,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Stop the run's units, wait until each has stopped, then remove the run's release file.

    The target's stop returns once its own job ends, while each unit part of it goes
    on stopping, so this waits on the units for up to `within` seconds, which the unit
    passes from runtime/units.py, past the longest stop of any unit and short of the
    service's own timeout.
    """
    stopped_ = runner(["systemctl", "stop", "ithildin.target"])
    ends = clock() + within
    try:
        left = running_units(runner)
        while left and clock() < ends:
            pause(STOP_PAUSE)
            left = running_units(runner)
    except UnitsUnread as error:
        # A stop that cannot tell what still runs keeps the release file and pages.
        say(f"ithildin.target's stop could not be checked: {error}")
        return 1
    release_file.unlink(missing_ok=True)
    if stopped_.returncode != 0 or left:
        said = stopped_.stderr.strip() or f"still running: {', '.join(left)}"
        say(f"ithildin.target did not stop: {said}")
        return 1
    say("stopped every ithildin unit and removed the run's release file")
    return 0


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


# -- The restart switch
# The VM layer's part of the caps table, whose `folder` names an environment on one machine
# that keeps its switches as files, and AWS's environment values, which name the environment
# whose Parameter Store holds them. The provisioning script signs the read under the VM's role.
VM_CAPS = Path("/usr/lib/ithildin/caps.toml")
MACHINE_VALUES = Path("/usr/lib/ithildin/machine.toml")
PROVISION = Path("/usr/lib/ithildin/ithildin_provision.py")
# A container's unit: `ithildin-<component>.service` or `ithildin-<component>@<n>.service`.
SWITCHED_UNIT = re.compile(r"ithildin-([a-z]+)(?:@[1-9][0-9]{0,2})?\.service")


def switch_position(text: str) -> str:
    """`on` or `off` for a switch's stored value, and `unread` for any other value."""
    value = text.strip()
    return value if value in ("on", "off") else "unread"


def switch_name(environment: str, component: str) -> str:
    """The Parameter Store name of `component`'s restart switch in `environment`."""
    return f"/ithildin/{environment}/restart/{component}"


def load_provision(path: Path) -> object:
    """The provisioning script at `path`, for its signer and the VM's own credential."""
    spec = importlib.util.spec_from_file_location("ithildin_provision", path)
    if spec is None or spec.loader is None:
        raise OSError(f"{path} cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    # dataclasses looks a class's module up by name, so the module is registered first.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def restart_switch(
    unit: str,
    caps: Path = VM_CAPS,
    machine: Path = MACHINE_VALUES,
    provision: Path = PROVISION,
) -> str:
    """The position of `unit`'s component's restart switch: `on`, `off`, `absent` or `unread`.

    On one machine it is the file `restart/<component>` under the caps table's folder.
    On AWS it is the parameter `switch_name` names, read under the VM's own role. A
    switch the store does not hold is `absent`. Any fault, a value other than `on`
    or `off` and a unit that names no component read as `unread`, so the caller
    refuses a restart and execution comes up halted.
    """
    found = SWITCHED_UNIT.fullmatch(unit)
    if found is None:
        return "unread"
    component = found.group(1)
    try:
        table = tomllib.loads(caps.read_text())
        folder = table.get("folder")
        if isinstance(folder, str):
            try:
                return switch_position((Path(folder) / "restart" / component).read_text())
            except FileNotFoundError:
                return "absent"
        environment = tomllib.loads(machine.read_text())["environment"]
        name = switch_name(str(environment), component)
        module = load_provision(provision)
        identity, credential = module.metadata()  # type: ignore[attr-defined]
        aws = module.Aws(identity.region, credential)  # type: ignore[attr-defined]
        status, body = aws.call(
            "ssm",
            f"https://ssm.{identity.region}.amazonaws.com/",
            method="POST",
            body=json.dumps({"Names": [name]}).encode(),
            **{
                "Content-Type": "application/x-amz-json-1.1",
                "X-Amz-Target": "AmazonSSM.GetParameters",
            },
        )
        if status != 200:
            return "unread"
        answer = json.loads(body)
        if name in answer.get("InvalidParameters", []):
            return "absent"
        values = [p["Value"] for p in answer.get("Parameters", []) if p.get("Name") == name]
        return switch_position(values[0]) if len(values) == 1 else "unread"
    except Exception:  # noqa: BLE001 - any fault reads as a switch that cannot be read
        return "unread"


def _guarded(unit: str, sent: set[str]) -> int:
    """The cap check, where whatever it raises still lets the handler's own page go out."""
    try:
        return restart_cap(unit, sent=sent)
    except Exception as error:  # noqa: BLE001 - the page after it must still run
        say(f"the cap check of {unit} broke on {type(error).__name__}")
        return 1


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
    commands.add_parser("stop").add_argument("--within", type=float, required=True)
    commands.add_parser("digest").add_argument("path", type=Path)
    commands.add_parser("restart-switch").add_argument("unit")
    args = parser.parse_args(argv)
    if args.command == "stopped":
        stopped(args.unit)
    elif args.command == "alarm":
        # The cap is checked before the page, so a slow push delays no halt, and whatever
        # became of the page, so a held page holds back none. It is checked again after the
        # page, because systemd merges a failure that comes while this runs, such as the
        # crash that passes the cap, into this run. A halt already stored makes the second
        # check end at its marker, and a store that failed is tried again.
        # A page this run sent once is not sent again by the second check.
        sent: set[str] = set()
        capped = _guarded(args.unit, sent)
        paged = alarm(args.unit)
        return max(capped, paged, _guarded(args.unit, sent))
    elif args.command == "watchdog":
        watchdog(args.beats, args.stale)
    elif args.command == "boot":
        boot(args.start, args.stop, args.zone)
    elif args.command == "start":
        return start()
    elif args.command == "restart-switch":
        print(restart_switch(args.unit))
    elif args.command == "digest":
        try:
            print(digest(args.path))
        except ValueError as error:
            print(f"ithildin: {error}", file=sys.stderr)
            return 2
    else:
        return stop(within=args.within)
    return 0


if __name__ == "__main__":
    sys.exit(main())
