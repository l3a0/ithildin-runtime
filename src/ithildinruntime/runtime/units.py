"""The host's systemd units, its users and its directories, written from the release's table.

07-deployment.md's `### Rule 7: systemd keeps every process running, up to a
limit` says what the host runs. This module writes it as text, one set per
environment, and `scripts/write_host_units.py` commits each set under
`host/<environment>/`, where the VM's provisioning step installs it.
`tests/test_host_units.py` fails when a committed file differs from what this
writes, so the timers, the restart caps and the mounts have one source.

1. **One unit per container.** The supervisor runs from
   `ithildin-supervisor.service`, which is not templated, until #210 builds the
   plan's lease. Each worker runs from `ithildin-<component>@.service`, with
   the instances in `INSTANCES`. The forwarder runs from
   `ithildin-forwarder.service`. Every unit is part of `ithildin.target`, and
   the forwarder's `RUNTIME_UNIT` reads these names.
2. **Each container runs attached, in its unit's process.** So its standard
   error reaches the journal under its own unit. `--log-driver none` keeps a
   second copy out of Docker's own log. Each unit names its container,
   removes a leftover of that name before it starts, and stops it by name,
   because a killed `docker run` client leaves its container running.
3. **Each container is fenced.** It runs as its component's own user, by the
   fixed id `sysusers.d` gives it, with every capability dropped, a read-only
   root, no privilege gain, `--init` so a signal reaches its process, and no
   host network, process ids or IPC. It mounts its own directories and no
   other's, and `--pull never` runs only an image the pin check already pulled.
   The one exception is execution's, which mounts every execution instance's
   folder of stop records read-only, so its send stage can read whether the
   instance that claimed a decision has gone.
4. **Execution's runner.** Execution's start command hands its container four
   facts of the process, each checked against a pattern and double-quoted, so
   its send stage's claim names its runner: the VM's instance id, read from
   the file under `/run/ithildin/host` the provisioning step writes and only
   root reads, the container's name, systemd's `INVOCATION_ID` passed through
   by name, and the unit's count of restarts. A fact that fails its check is
   handed in empty, and the claim then names no runner. It also hands in the
   time the unit started it, after the restart's delay, which the start's
   record measures its time to serve the kill switch from.
5. **Which image.** The supervisor's and the forwarder's units run the digest
   in the pin file. Each worker's runs the digest on the first line of the local
   release file, which the supervisor writes once its hold check is done. Root
   reads each through the host script's `digest`, which ends the unit with 2 on
   anything but one `sha256:` digest in a regular file.
6. **Restarts.** Every unit with a cap restarts on failure, which includes an
   exit by a signal, since `docker run` then ends with 128 and the signal's
   number. `RESTARTS` holds each cap N, and `StartLimitBurst` is N + 1, because
   the burst counts the first start. Execution's units have no start limit,
   restart on any exit, and back off from 5 seconds to `EXECUTION_MAX_DELAY`,
   30 seconds, so a crash loop restarts at most about 120 times an hour, which
   the handler pages once an hour while each read of its state gets the same
   answer. Each instance counts its own restarts, and a start whose count
   passes `EXECUTION_HALTED_PAST` comes up halted, as `runtime/restarts.py`
   says, and still restarts.
7. **The handlers.** Every unit and `docker.service` start
   `ithildin-alarm@<unit>.service` on each failure, a restarted one included,
   and each container's unit records why it stopped through its
   `ExecStopPost`. Both run `HOST_SCRIPT`, which `host/ithildin_host.py` is.
   The failure handler also counts a capped component's restarts across its
   instances, from `caps.toml`, which this module writes beside the units:
   each capped component's N, its class in `CLASSES`, its units, the exit
   codes its unit does not restart, the environment's accounts, which a page
   names to pull, and where the run's halt is stored. It also holds execution's
   `EXECUTION_HALTED_PAST`, past which an execution instance's next start comes
   up halted, each instance counting its own, and the step at the broker's interface that an
   execution unit's page names where that instance serves nothing.
8. **The timers and the boot.** The start timer runs at `timer_calendar()`,
   the stop timer at `stop_calendar()`, and a boot inside that window on a
   weekday starts the run's units.
9. **The provisioning step, on AWS alone.** An environment on AWS gets seven
   more units, which run `PROVISION_SCRIPT`, `host/ithildin_provision.py`:
   the settings writer, the firewall rules, the credential writer and its
   timer every `CREDENTIAL_INTERVAL`, the pin check, the launch hook, and the
   clock's, which the hook requires, and `machine.toml`, the environment's
   values that step reads from this table.
   The pin check is part of `ithildin.target`, and the supervisor's and the
   forwarder's units require it, so a run starts on a checked pin and keeps it
   until the stop. CI's one machine has none of them, because its units check
   writes its own stand-ins.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ithildinruntime.core import ACCOUNTS
from ithildinruntime.core.broker_step import CONSOLE_STEP, site_step

from .deployment import (
    ENVIRONMENTS,
    SESSION_STOP,
    SESSION_TIMER,
    WORKERS,
    Environment,
    stop_calendar,
    timer_calendar,
)

__all__ = [
    "ALARM_TIMEOUT",
    "BEATS",
    "CLASSES",
    "CONTAINER_PATHS",
    "CREDENTIAL_INTERVAL",
    "EXECUTION_HALTED_PAST",
    "EXECUTION_MAX_DELAY",
    "HOST_SCRIPT",
    "INSTANCES",
    "INSTANCE_FILE",
    "PROVISION_SCRIPT",
    "PROVISION_TIMEOUTS",
    "RESTARTS",
    "STALE_AFTER",
    "STOP_TIMEOUTS",
    "STOP_WAITS",
    "USERS",
    "container_mounts",
    "container_names",
    "execution_files",
    "host_files",
    "main",
    "order_path",
]

# Two instances of each worker on slice 1's one VM, by the 2026-11-09 decisions. Each execution
# instance's share of the broker account's requests divides by this count (core.budget).
INSTANCES = (1, 2)

# Each component's user, by a fixed id, since `docker run --user` resolves a name inside the
# image. The range sits below systemd's dynamic users, which start at 61184.
USERS: Mapping[str, int] = {
    "supervisor": 60101,
    "data": 60102,
    "alpha": 60103,
    "cost": 60104,
    "risk": 60105,
    "portfolio": 60106,
    "execution": 60107,
    "monitoring": 60108,
    "forwarder": 60109,
}

# Each capped unit's N: restart N runs, and the crash after it fails the unit. Monitoring's
# is 2, because each start of it is a new instance whose store outage pages up to 27 times a
# session, and two instances over three starts each stay under the push server's 75% warning
# of about 187 pages a day, as halts-and-drills.md's row on the pages a day says. Execution
# has none, so it is not here.
RESTARTS: Mapping[str, int] = {
    "supervisor": 3,
    "data": 3,
    "alpha": 3,
    "cost": 3,
    "risk": 3,
    "portfolio": 3,
    "monitoring": 2,
    "forwarder": 3,
    "watchdog": 3,
}

# The restarts in a session past which an execution instance's next start comes up halted. Each
# instance counts its own: its first start and restarts 1 to 3 trade, and restart 4 comes up
# halted. So a crash loop restarts into trading at most three times a session in each instance,
# six across the two, where every other component's cap counts its instances together. It is a
# limit, and design.md's `## Decisions` records the owner's approval of 3.
EXECUTION_HALTED_PAST = 3
# The longest delay before execution restarts, in seconds. Monitoring's kill switch deadline is 2
# minutes from the pull, so a start has the other 90 seconds to serve a cancel.
EXECUTION_MAX_DELAY = 30

# Each capped component's class under design.md's `#### Automatic restarts: what reaching
# the cap does`. A component counts as one the order path depends on when trading reads its
# output or relies on a check it runs. The supervisor plans the run and judges each request's
# outcome, each stage's worker writes what the next reads, and monitoring runs the check that
# compares execution's book with the broker's and the pages that say trading went wrong. The
# forwarder only carries the journal's alarm lines to the push topic, which the host's own
# handler and monitoring page besides, and the watchdog only kills a frozen container, whose
# stage then stops answering, which halts its decision on the missing input. A component with
# no class here counts as one the order path depends on, as `order_path` reads it.
CLASSES: Mapping[str, str] = {
    "supervisor": "order path",
    "data": "order path",
    "alpha": "order path",
    "cost": "order path",
    "risk": "order path",
    "portfolio": "order path",
    "monitoring": "order path",
    "forwarder": "other",
    "watchdog": "other",
}


def order_path(component: str) -> bool:
    """Whether reaching `component`'s cap halts trading: every component but one written other."""
    return CLASSES.get(component) != "other"


# The exit codes `runtime/entry.py`'s docstring says a restart would only repeat.
_PREVENT = {"supervisor": "2 3 4 5 6", "worker": "2 6", "execution": "2 6", "forwarder": "2"}

# How long systemd waits for a unit to stop. The supervisor's halts at its stop can each take
# about 24 seconds with the store down, one per strategy and one for the run, so 10 minutes
# covers 24 strategies, past the ten the design promises a deployment.
# Execution's covers its receive loop's own stop timeout, `execution.retrying.STOP_TIMEOUT`,
# which waits out the send stage's lookups of its own unanswered order, then the loop's last
# wait on its pages and `_STOP_MARGIN`. It stays at or under the supervisor's, so `STOP_WAITS`
# does not move.
STOP_TIMEOUTS: Mapping[str, int] = {
    "supervisor": 600,
    "execution": 600,
    "worker": 300,
    "forwarder": 60,
}
# The seconds `docker stop` waits before it kills, short of systemd's own timeout.
_STOP_MARGIN = 30
# The seconds the stop timer's service waits for every unit of the run to stop: the longest
# unit's own stop, and a minute for systemd to finish the stop it kills.
STOP_WAITS = max(STOP_TIMEOUTS.values()) + 60
# What the stop service is given past that wait: its own `systemctl` calls and its last look,
# a few seconds, with room to spare, so the stop removes the release file before systemd
# would kill it.
_STOP_ALLOWANCE = 120

# How long systemd lets the failure handler run before it kills it.
ALARM_TIMEOUT = 600

# A worker's or the forwarder's heartbeat file older than this is killed by the watchdog.
STALE_AFTER = 30

# Where the host keeps each thing. Every directory under /run is memory-backed.
RUN = "/run/ithildin"
BEATS = f"{RUN}/beat"
_OWN = f"{RUN}/own"
_PIN = f"{RUN}/pin"
_RELEASE = f"{RUN}/release"
_STATE = f"{RUN}/state"
_FORWARDER = f"{RUN}/forwarder"
_STOPS = f"{RUN}/stops"
_HOST = f"{RUN}/host"
_MIRROR = "/var/lib/ithildin/mirror"
_JOURNAL = "/var/log/journal"
# The folders an environment on one machine keeps in place of AWS.
_LOCAL = "/srv/ithildin"

# The paths each container sees, which the provisioning step's settings files name.
CONTAINER_PATHS: Mapping[str, str] = {
    "settings": f"{_OWN}/settings.toml",
    "heartbeat": f"{BEATS}/heartbeat",
    "pin": f"{_PIN}/pin",
    "release_file": f"{_RELEASE}/release",
    "mirror": _MIRROR,
    "state": _STATE,
    "forwarder_state": _FORWARDER,
    "journal": f"{RUN}/journal",
    "store": f"{_LOCAL}/store",
    "pipes": f"{_LOCAL}/pipes",
    "lake": f"{_LOCAL}/lake",
    "stops": _STOPS,
}
# The file the provisioning step writes the VM's instance id to, which only root reads.
INSTANCE_FILE = f"{_HOST}/instance"

HOST_SCRIPT = "/usr/lib/ithildin/ithildin_host.py"
PROVISION_SCRIPT = "/usr/lib/ithildin/ithildin_provision.py"
_PYTHON = "/usr/bin/python3"
_DOCKER = "/usr/bin/docker"
_COMMAND = f"{_PYTHON} {HOST_SCRIPT}"
_PROVISION = f"{_PYTHON} {PROVISION_SCRIPT}"
# How often the credential writer runs, which host/ithildin_provision.py's INTERVAL names
# and tests/test_provision.py holds equal.
CREDENTIAL_INTERVAL = 15
_DOCS = "https://github.com/l3a0/ithildin-runtime/blob/main/docs/architecture/07-deployment.md"
_ALARM = "OnFailure=ithildin-alarm@%n.service"


@dataclass(frozen=True)
class _Mount:
    source: str
    target: str
    writes: bool = False

    def flag(self) -> str:
        made = f"--mount type=bind,source={self.source},target={self.target}"
        return made if self.writes else made + ",readonly"


@dataclass(frozen=True)
class _Container:
    """One container's unit: who it runs as, what it mounts, and which file names its image."""

    component: str
    templated: bool
    image_file: str
    mounts: tuple[_Mount, ...]
    groups: tuple[str, ...] = field(default=())
    beats: bool = True
    # Whether the start command hands the container its runner's facts, execution's alone.
    runner: bool = False

    @property
    def unit(self) -> str:
        return f"ithildin-{self.component}{'@' if self.templated else ''}.service"

    @property
    def instance(self) -> str:
        """The unit's name without `.service`, with `%i` for a template's instance."""
        return f"ithildin-{self.component}{'@%i' if self.templated else ''}"

    @property
    def container(self) -> str:
        return f"ithildin-{self.component}{'-%i' if self.templated else ''}"


def _containers(place: Environment) -> tuple[_Container, ...]:
    own = lambda component: _Mount(f"{_OWN}/{component}", f"{_OWN}")  # noqa: E731
    beat = lambda name: _Mount(f"{BEATS}/{name}", BEATS, writes=True)  # noqa: E731
    pin = _Mount(_PIN, _PIN)
    local: tuple[_Mount, ...] = ()
    if place.machine is not None:
        local = (
            _Mount(f"{_LOCAL}/store", CONTAINER_PATHS["store"], writes=True),
            _Mount(f"{_LOCAL}/pipes", CONTAINER_PATHS["pipes"], writes=True),
        )
    made = [
        _Container(
            "supervisor",
            False,
            f"{_PIN}/pin",
            (own("supervisor"), pin, _Mount(_RELEASE, _RELEASE, writes=True), *local),
            beats=False,
        )
    ]
    for component in WORKERS:
        mounts = [own(component), beat(f"ithildin-{component}@%i"), pin, _Mount(_RELEASE, _RELEASE)]
        groups: tuple[str, ...] = ()
        if component == "data":
            mounts.append(_Mount(_MIRROR, _MIRROR, writes=True))
            if place.machine is not None:
                # Data reads the lake's folder and its live sibling, as `data_buckets` names it.
                mounts.append(_Mount(f"{_LOCAL}/lake", CONTAINER_PATHS["lake"]))
                mounts.append(_Mount(f"{_LOCAL}/lake-live", CONTAINER_PATHS["lake"] + "-live"))
        if component == "monitoring":
            mounts.append(_Mount(f"{_STATE}/ithildin-monitoring@%i", _STATE, writes=True))
            mounts.append(_Mount(_FORWARDER, _FORWARDER))
            groups = (str(USERS["forwarder"]),)
        if component == "execution":
            # Every instance's stop records, which say a claim's runner was removed.
            for n in INSTANCES:
                folder = f"{_STOPS}/ithildin-execution@{n}"
                mounts.append(_Mount(folder, folder))
        made.append(
            _Container(
                component,
                True,
                f"{_RELEASE}/release",
                (*mounts, *local),
                groups,
                runner=component == "execution",
            )
        )
    made.append(
        _Container(
            "forwarder",
            False,
            f"{_PIN}/pin",
            (
                own("forwarder"),
                beat("ithildin-forwarder"),
                _Mount(_FORWARDER, _FORWARDER, writes=True),
                _Mount(_JOURNAL, CONTAINER_PATHS["journal"]),
            ),
            # The journal's files are its group's to read, and its id differs between hosts.
            ("$(getent group systemd-journal | cut -d: -f3)",),
        )
    )
    return tuple(made)


def container_mounts(place: Environment) -> Mapping[str, tuple[str, ...]]:
    """Each component's container, and the path of each mount as the container sees it.

    `runtime/drill.py`'s fence drill reads it, so a container can check that no
    path another container mounts is readable inside it.
    """
    return {box.component: tuple(m.target for m in box.mounts) for box in _containers(place)}


def execution_files(place: Environment) -> tuple[str, ...]:
    """Where the VM keeps execution's credential and unit, and the host's scripts.

    `runtime/drill.py`'s broker-key drill reads it, so a worker can check that it
    reads none of these paths. The provisioning step copies the unit files to
    `/etc/systemd/system`.
    """
    (box,) = (box for box in _containers(place) if box.component == "execution")
    return (f"{_OWN}/execution", f"/etc/systemd/system/{box.unit}", str(Path(HOST_SCRIPT).parent))


def container_names(place: Environment) -> Mapping[str, str]:
    """Each container the VM runs, by its name, and the component it runs."""
    return {
        box.container.replace("%i", str(n)): box.component
        for box in _containers(place)
        for n in (INSTANCES if box.templated else (0,))
    }


def _kind(component: str) -> str:
    return component if component in ("supervisor", "forwarder", "execution") else "worker"


def _digest_check(path: str, command: str = "", bound: str = "/usr/bin/timeout 10") -> list[str]:
    """Shell that reads one digest from `path` into `d`, or ends with 2, which no unit restarts.

    The supervisor's container writes the release file, and root reads it, so the read
    is the host script's `digest`, one open that refuses a link, never waits on a pipe
    and reads only a regular file, of at most 100 bytes, holding `sha256:` and 64
    lowercase hex digits. A check by name before a read by name would leave a moment to
    swap another file in. `command` names the host script, the installed one by default,
    and `bound` the command that limits it in time, which a test on a machine with no
    `timeout` leaves out.
    """
    # A bound in time too, so a read that ever waited ends the unit with a failure that pages.
    limit = f"{bound} " if bound else ""
    said = f"ithildin: no one sha256 digest was read from {path} in time"
    return [f'd=$({limit}{command or _COMMAND} digest {path}) || {{ echo "{said}" >&2; exit 2; }};']


def _start_time() -> list[str]:
    """Shell that reads `t`, the time the unit started this start, in seconds since the epoch.

    It comes first in the start's command, so execution's record of the start
    times it from before the digest's read. A value of other characters is
    emptied. systemd reads `%%` as one `%`, so `date` sees its own format.
    """
    return [
        "t=$(/usr/bin/date +%%s.%%N 2>/dev/null);",
        'case "$t" in *[!0-9.]*|"") t=;; esac;',
    ]


def _runner_facts() -> list[str]:
    """Shell that reads execution's runner facts, each emptied where it fails its pattern.

    `v` is the VM's instance id, `n` the unit's count of restarts, and a
    malformed `INVOCATION_ID` is unset, so `--env INVOCATION_ID` hands in none.
    The send stage checks each fact's whole pattern again, so this check keeps
    only a value of the right characters out of the container's environment.
    """
    return [
        f"v=$(/usr/bin/cat {INSTANCE_FILE} 2>/dev/null);",
        'case "$v" in i-*[!0-9a-f]*) v=;; i-[0-9a-f]*) ;; *) v=;; esac;',
        "n=$(/usr/bin/systemctl show -P NRestarts %n 2>/dev/null);",
        'case "$n" in *[!0-9]*|"") n=;; esac;',
        'case "$INVOCATION_ID" in *[!0-9a-f]*|"") unset INVOCATION_ID;; esac;',
    ]


def _docker_run(place: Environment, box: _Container) -> str:
    """The shell line that runs `box`'s container attached, by `exec`, as the unit's process."""
    uid = USERS[box.component]
    facts = (
        [
            '--env "ITHILDIN_VM=$v"',
            f'--env "ITHILDIN_CONTAINER={box.container}"',
            "--env INVOCATION_ID",
            '--env "ITHILDIN_RESTARTS=$n"',
            '--env "ITHILDIN_STARTED=$t"',
        ]
        if box.runner
        else []
    )
    words = [
        *(_start_time() if box.runner else []),
        *_digest_check(box.image_file),
        *(_runner_facts() if box.runner else []),
        "exec",
        _DOCKER,
        "run",
        f"--name {box.container}",
        "--rm",
        "--init",
        "--pull never",
        "--log-driver none",
        f"--user {uid}:{uid}",
        *(f'--group-add "{group}"' for group in box.groups),
        "--cap-drop ALL",
        "--security-opt no-new-privileges",
        "--read-only",
        "--network bridge",
        "--ipc private",
        "--tmpfs /tmp:rw,noexec,nosuid,nodev,size=16m",
        "--env HOME=/tmp",
        f"--env ITHILDIN_SETTINGS={CONTAINER_PATHS['settings']}",
        *facts,
        *(mount.flag() for mount in box.mounts),
        f'"{place.image}@$d"',
        f"ithildin-{box.component}",
    ]
    # systemd reads `$$` as one `$`, so the shell sees its own substitutions.
    return " ".join(words).replace("$", "$$")


def _restart(component: str) -> tuple[list[str], list[str]]:
    """The [Unit] and [Service] lines that say how `component`'s unit restarts."""
    if component == "execution":
        return (
            ["StartLimitIntervalSec=0"],
            [
                "Restart=always",
                "RestartSec=5s",
                "RestartSteps=6",
                f"RestartMaxDelaySec={EXECUTION_MAX_DELAY}s",
            ],
        )
    service = ["Restart=on-failure", "RestartSec=15s"]
    if component != "watchdog":
        service.append(f"RestartPreventExitStatus={_PREVENT[_kind(component)]}")
    return (
        ["StartLimitIntervalSec=1d", f"StartLimitBurst={RESTARTS[component] + 1}"],
        service,
    )


def _container_unit(place: Environment, box: _Container) -> str:
    what = "instance %i of the " if box.templated else "the "
    unit_lines, service_lines = _restart(box.component)
    if box.component == "forwarder":
        # The forwarder takes no SIGTERM of its own, so a stop ends it by the signal, which
        # `--init` reports as 143. A failure there would page at every evening's stop. A
        # SIGTERM systemd did not send, such as `docker stop`, still restarts it, since
        # `Restart=always` restarts a clean end too, and systemd restarts no unit it stopped.
        service_lines = [
            "Restart=always" if line == "Restart=on-failure" else line for line in service_lines
        ]
        service_lines.append("SuccessExitStatus=143")
    timeout = STOP_TIMEOUTS[_kind(box.component)]
    pre = [f"ExecStartPre=-{_DOCKER} rm --force {box.container}"]
    if box.beats:
        uid = USERS[box.component]
        # A fresh beat at each start, so the watchdog counts from the start.
        pre.append(
            f"ExecStartPre=/usr/bin/install -o {uid} -g {uid} -m 0600 /dev/null "
            f"{BEATS}/{box.instance}/heartbeat"
        )
    after = ["After=docker.service"]
    if place.machine is None and box.image_file == f"{_PIN}/pin":
        # On AWS the pin file exists only once the pin check passed, so no run starts on
        # an unchecked digest, and a restart mid-session keeps the run's pin.
        after = ["Requires=ithildin-pin.service", "After=docker.service ithildin-pin.service"]
    lines = [
        "[Unit]",
        f"Description=ithildin: {what}{box.component} container",
        f"Documentation={_DOCS}",
        "PartOf=ithildin.target",
        "Wants=docker.service",
        *after,
        _ALARM,
        *unit_lines,
        "",
        "[Service]",
        "Type=exec",
        *service_lines,
        f"TimeoutStopSec={timeout}s",
        *pre,
        f"ExecStart=/bin/sh -c '{_docker_run(place, box)}'",
        f"ExecStop=-{_DOCKER} stop --timeout {timeout - _STOP_MARGIN} {box.container}",
        f"ExecStopPost=-{_COMMAND} stopped %n",
    ]
    return "\n".join(lines) + "\n"


def _watchdog_unit() -> str:
    unit_lines, service_lines = _restart("watchdog")
    lines = [
        "[Unit]",
        "Description=ithildin: the host's watchdog of each container's heartbeat file",
        f"Documentation={_DOCS}",
        "PartOf=ithildin.target",
        "Wants=docker.service",
        "After=docker.service",
        _ALARM,
        *unit_lines,
        "",
        "[Service]",
        # It tells systemd it is alive on each tick, so systemd kills a watchdog that froze.
        "Type=notify",
        "NotifyAccess=main",
        f"WatchdogSec={STALE_AFTER}s",
        # systemd kills a watchdog that ignores the abort signal this long after sending it.
        "TimeoutAbortSec=10s",
        *service_lines,
        f"ExecStart={_COMMAND} watchdog --beats {BEATS} --stale {STALE_AFTER}",
    ]
    return "\n".join(lines) + "\n"


def _alarm_unit() -> str:
    lines = [
        "[Unit]",
        "Description=ithildin: page the push topic that %i failed",
        f"Documentation={_DOCS}",
        "",
        "[Service]",
        "Type=oneshot",
        # Room for the restart cap's check twice, each up to three minutes on AWS with the
        # metadata service, two creates and a page each tried three times, and the page's
        # own two pushes between.
        f"TimeoutStartSec={ALARM_TIMEOUT}s",
        f"ExecStart={_COMMAND} alarm %i",
    ]
    return "\n".join(lines) + "\n"


def _targets() -> dict[str, str]:
    workers = " ".join(
        f"ithildin-{component}@{n}.service" for component in WORKERS for n in INSTANCES
    )
    return {
        "ithildin.target": "\n".join(
            [
                "[Unit]",
                "Description=ithildin: every unit of the day's run",
                f"Documentation={_DOCS}",
                "Wants=ithildin-supervisor.service ithildin-forwarder.service "
                "ithildin-watchdog.service ithildin-release.path",
            ]
        )
        + "\n",
        "ithildin-workers.target": "\n".join(
            [
                "[Unit]",
                "Description=ithildin: the workers, once the supervisor writes the release file",
                f"Documentation={_DOCS}",
                "PartOf=ithildin.target",
                f"Wants={workers}",
            ]
        )
        + "\n",
        "ithildin-release.path": "\n".join(
            [
                "[Unit]",
                "Description=ithildin: start the workers once the local release file exists",
                f"Documentation={_DOCS}",
                "PartOf=ithildin.target",
                "",
                "[Path]",
                f"PathExists={CONTAINER_PATHS['release_file']}",
                "Unit=ithildin-workers.target",
            ]
        )
        + "\n",
    }


def _oneshot(
    description: str,
    command: str,
    extra: tuple[str, ...] = (),
    service: tuple[str, ...] = (),
) -> str:
    lines = [
        "[Unit]",
        f"Description=ithildin: {description}",
        f"Documentation={_DOCS}",
        *extra,
        _ALARM,
        "",
        "[Service]",
        "Type=oneshot",
        *service,
        f"ExecStart={command}",
    ]
    return "\n".join(lines) + "\n"


def _timer(description: str, calendar: str, unit: str) -> str:
    lines = [
        "[Unit]",
        f"Description=ithildin: {description}",
        f"Documentation={_DOCS}",
        "",
        "[Timer]",
        f"OnCalendar={calendar}",
        "AccuracySec=1s",
        f"Unit={unit}",
        "",
        "[Install]",
        "WantedBy=timers.target",
    ]
    return "\n".join(lines) + "\n"


def _schedule() -> dict[str, str]:
    start, stop = SESSION_TIMER.local, SESSION_STOP.local
    boot = _oneshot(
        "start the run's units at a boot inside a weekday's window",
        f"{_COMMAND} boot --start {start:%H:%M:%S} --stop {stop:%H:%M:%S} --zone America/New_York",
        ("Wants=network-online.target", "After=network-online.target docker.service"),
    )
    boot += "\n[Install]\nWantedBy=multi-user.target\n"
    return {
        "ithildin-start.timer": _timer(
            "start each weekday's run", timer_calendar(), "ithildin-start.service"
        ),
        "ithildin-start.service": _oneshot(
            "clear the last run's failures and start the run's units", f"{_COMMAND} start"
        ),
        "ithildin-stop.timer": _timer(
            "stop the run's units after the run's end", stop_calendar(), "ithildin-stop.service"
        ),
        "ithildin-stop.service": _oneshot(
            "stop the run's units and remove the run's release file",
            f"{_COMMAND} stop --within {STOP_WAITS}",
            # The stop waits on its units past the longest stop of any, and systemd's own
            # timeout falls after that, so the stop removes the release file before it.
            service=(f"TimeoutStartSec={STOP_WAITS + _STOP_ALLOWANCE}s",),
        ),
        "ithildin-boot.service": boot,
    }


# How long systemd lets each provisioning step run before it kills it, past the step's own
# worst case, which tests/test_provision.py works out from host/ithildin_provision.py's
# tries and timeouts.
PROVISION_TIMEOUTS: Mapping[str, int] = {
    "settings": 300,
    "firewall": 600,
    "credentials": 500,
    "pin": 1200,
    "hook": 1500,
    # Runs beside the firewall's, after the settings, and under its limit, so the hook's
    # wait on the two adds no more than the firewall's alone, as tests/test_shadow_vm.py says.
    "clock": 500,
}


def _machine(place: Environment) -> str:
    """The environment's values the provisioning step reads, from this table."""
    values = {
        "environment": place.name,
        "deployment": place.deployment.name,
        "bucket": place.bucket,
        # infra/modules/bootstrap/roles.tf names the group and grants the parameters' path,
        # and tests/test_provision.py holds them equal.
        "group": f"ithildin-{place.name}-vm",
        "hook": f"ithildin-{place.name}-launch",
        "parameters": f"/ithildin/{place.name}/heartbeat",
    }
    lines = [
        "# The environment's values host/ithildin_provision.py reads, from the release's table."
    ]
    lines += [f'{key} = "{value}"' for key, value in values.items()]
    return "\n".join(lines) + "\n"


def _provisioning() -> dict[str, str]:
    """The provisioning step's units, which only an environment on AWS runs."""
    limit = ("StartLimitIntervalSec=1d", "StartLimitBurst=4")
    timeout = {name: f"TimeoutStartSec={seconds}s" for name, seconds in PROVISION_TIMEOUTS.items()}
    stays = ("RemainAfterExit=yes",)
    online = "Wants=network-online.target"
    settings = _oneshot(
        "write each unit's settings and the host's from the machine's values",
        f"{_PROVISION} settings",
        (online, "After=network-online.target", *limit),
        (*stays, timeout["settings"]),
    )
    firewall = _oneshot(
        "let only root reach the instance metadata service, and no container",
        f"{_PROVISION} firewall",
        ("Requires=docker.service", "After=docker.service ithildin-settings.service", *limit),
        (*stays, timeout["firewall"]),
    )
    credentials = _oneshot(
        "write each process's credential file from its role",
        f"{_PROVISION} credentials",
        (
            "Requires=ithildin-settings.service ithildin-firewall.service",
            "After=ithildin-settings.service ithildin-firewall.service",
            # Four runs an hour from the timer, the morning start's and a person's.
            "StartLimitIntervalSec=1h",
            "StartLimitBurst=8",
        ),
        (
            timeout["credentials"],
            # A run that writes every file clears the record that holds a repeat page, so
            # the next failure pages at once rather than an hour after the last one.
            f"ExecStartPost=/bin/rm -f {_HOST}/alarms/ithildin-credentials.service.json",
        ),
    )
    pin = _oneshot(
        "check the run's release pin and pull its image",
        f"{_PROVISION} pin",
        (
            "PartOf=ithildin.target",
            "Requires=ithildin-settings.service ithildin-firewall.service docker.service",
            "Wants=ithildin-credentials.service",
            "After=ithildin-settings.service ithildin-firewall.service docker.service "
            "ithildin-credentials.service",
            *limit,
        ),
        (*stays, timeout["pin"]),
    )
    hook = _oneshot(
        "complete the group's launch hook once the release is verified and pulled and the "
        "clock is synchronised",
        f"{_PROVISION} hook",
        (
            "Requires=ithildin-settings.service ithildin-firewall.service "
            "ithildin-clock.service docker.service",
            "After=ithildin-settings.service ithildin-firewall.service "
            "ithildin-clock.service docker.service",
            *limit,
        ),
        (*stays, timeout["hook"]),
    )
    # Wants and not Requires, because the step restarts chrony, and a restart of a unit
    # this one required would restart this one too.
    clock = _oneshot(
        "make Amazon Time Sync chrony's one source and wait until the clock follows it",
        f"{_PROVISION} clock",
        ("Wants=chrony.service", "After=chrony.service ithildin-settings.service", *limit),
        (*stays, timeout["clock"]),
    )
    boot = "\n[Install]\nWantedBy=multi-user.target\n"
    timer = "\n".join(
        [
            "[Unit]",
            "Description=ithildin: write each process's credential file again before it expires",
            f"Documentation={_DOCS}",
            "",
            "[Timer]",
            "OnBootSec=1min",
            f"OnUnitActiveSec={CREDENTIAL_INTERVAL}min",
            "AccuracySec=1s",
            "Unit=ithildin-credentials.service",
            "",
            "[Install]",
            "WantedBy=timers.target",
        ]
    )
    return {
        "ithildin-settings.service": settings + boot,
        "ithildin-firewall.service": firewall + boot,
        "ithildin-credentials.service": credentials,
        "ithildin-credentials.timer": timer + "\n",
        "ithildin-pin.service": pin,
        "ithildin-hook.service": hook + boot,
        "ithildin-clock.service": clock,
    }


def _sysusers() -> str:
    lines = ["# Each component's user, by the fixed id runtime/units.py's USERS gives it."]
    for component, uid in USERS.items():
        lines.append(f"g ithildin-{component} {uid}")
        lines.append(f'u ithildin-{component} {uid}:{uid} "ithildin {component}" - -')
    lines.append(
        "# Monitoring reads the forwarder's marker and count through the forwarder's group."
    )
    lines.append("m ithildin-monitoring ithildin-forwarder")
    return "\n".join(lines) + "\n"


def _tmpfiles(place: Environment) -> str:
    user = lambda component: f"ithildin-{component} ithildin-{component}"  # noqa: E731
    lines = [
        "# Every directory the units mount. Those under /run are memory-backed, and a reboot",
        "# empties them. A stop record older than a week is cleaned away.",
        f"d {RUN} 0755 root root -",
        f"d {_HOST} 0700 root root -",
        f"d {_HOST}/alarms 0700 root root -",
        f"d {_OWN} 0755 root root -",
    ]
    lines += [f"d {_OWN}/{component} 0700 {user(component)} -" for component in USERS]
    lines += [
        f"d {_PIN} 0755 root root -",
        # Written by the supervisor's user alone, and read by every worker's.
        f"d {_RELEASE} 0755 {user('supervisor')} -",
        f"d {BEATS} 0755 root root -",
    ]
    for component in WORKERS:
        for n in INSTANCES:
            lines.append(f"d {BEATS}/ithildin-{component}@{n} 0700 {user(component)} -")
    lines.append(f"d {BEATS}/ithildin-forwarder 0700 {user('forwarder')} -")
    lines += [
        f"d {_STATE} 0755 root root -",
        *(f"d {_STATE}/ithildin-monitoring@{n} 0700 {user('monitoring')} -" for n in INSTANCES),
        # The forwarder's to write and its group's, which holds monitoring's user, to read.
        f"d {_FORWARDER} 0750 {user('forwarder')} -",
        f"d {_STOPS} 0755 root root -",
        # Root writes each stop record, and only the component's group reads it.
        f"d {_STOPS}/ithildin-supervisor 0750 root ithildin-supervisor 7d",
    ]
    for component in WORKERS:
        for n in INSTANCES:
            lines.append(f"d {_STOPS}/ithildin-{component}@{n} 0750 root ithildin-{component} 7d")
    lines += [
        f"d {_STOPS}/ithildin-forwarder 0750 root ithildin-forwarder 7d",
        "d /var/lib/ithildin 0755 root root -",
        f"d {_MIRROR} 0700 {user('data')} -",
    ]
    if place.machine is not None:
        # Every container's user writes the folder and the pipes, whichever user made a file.
        users = ",".join(f"u:{uid}:rwx" for name, uid in USERS.items() if name != "forwarder")
        both = f"{users},{','.join('d:' + entry for entry in users.split(','))}"
        lines += [
            "# The folders an environment on one machine keeps in place of AWS.",
            f"d {_LOCAL} 0755 root root -",
            f"d {_LOCAL}/store 0700 root root -",
            f"A+ {_LOCAL}/store - - - - {both}",
            f"d {_LOCAL}/pipes 0700 root root -",
            f"A+ {_LOCAL}/pipes - - - - {both}",
            f"d {_LOCAL}/lake 0755 root root -",
            f"d {_LOCAL}/lake-live 0755 root root -",
        ]
    return "\n".join(lines) + "\n"


def _caps(place: Environment) -> str:
    """What the failure handler reads to count each capped component's restarts.

    It names the deployment, the accounts a page tells a person to pull the kill
    switch on, and where the run's halt is stored: the bucket on AWS, or the
    folder an environment on one machine keeps in place of S3. Then, for each
    component with a cap, its N, its class, its units and the exit codes its unit
    does not restart, which keep the outcome docs/what-a-person-runs.md's table
    gives them and never count toward the cap. The cap and those codes are also
    in each unit, as its start limit and the codes it does not restart, from the
    same tables here, and the file states them again so the handler reads the
    class, the cap and the units together from one file.

    Execution has no cap, so no table of its own, which the handler would count.
    Two lines say what an execution unit's page adds where that instance serves
    nothing, as design.md's `#### Automatic restarts: which release a restart
    starts` asks: the restarts of one instance past which its start comes up
    halted, and the step at the broker's interface, which on shadow says no
    broker has one.
    """
    accounts = sorted(name for name, row in ACCOUNTS.items() if row.environment == place.name)
    console = site_step(place.mode, CONSOLE_STEP)
    lines = [
        "# Each capped component's restart cap, which host/ithildin_host.py's failure handler",
        "# reads, from runtime/units.py.",
        f'deployment = "{place.deployment.name}"',
        f"accounts = [{', '.join(f'"{name}"' for name in accounts)}]",
        "# Execution has no cap. Each instance counts its own restarts, and its start",
        "# past this many in a session comes up halted.",
        f"execution_halted_past = {EXECUTION_HALTED_PAST}",
        f'console = "{console}"',
    ]
    if place.machine is None:
        lines += [f'bucket = "{place.bucket}"', f'region = "{place.region}"']
    else:
        lines.append(f'folder = "{CONTAINER_PATHS["store"]}"')
    templated = {box.component for box in _containers(place) if box.templated}
    for component, cap in RESTARTS.items():
        if component in templated:
            units = [f"ithildin-{component}@{n}.service" for n in INSTANCES]
        else:
            units = [f"ithildin-{component}.service"]
        keeps = _PREVENT.get(_kind(component), "") if component != "watchdog" else ""
        lines += [
            "",
            f"[{component}]",
            f"cap = {cap}",
            f"order_path = {'true' if order_path(component) else 'false'}",
            f"units = [{', '.join(f'"{unit}"' for unit in units)}]",
            f"keeps = [{', '.join(keeps.split())}]",
        ]
    return "\n".join(lines) + "\n"


def host_files(place: Environment) -> dict[str, str]:
    """Every file the host installs for `place`, by its path under `host/<environment>/`."""
    files: dict[str, str] = {}
    for box in _containers(place):
        files[f"systemd/{box.unit}"] = _container_unit(place, box)
    files["systemd/ithildin-watchdog.service"] = _watchdog_unit()
    files["systemd/ithildin-alarm@.service"] = _alarm_unit()
    files.update({f"systemd/{name}": text for name, text in _targets().items()})
    files.update({f"systemd/{name}": text for name, text in _schedule().items()})
    if place.machine is None:
        files.update({f"systemd/{name}": text for name, text in _provisioning().items()})
        files["machine.toml"] = _machine(place)
    files["caps.toml"] = _caps(place)
    files["systemd/docker.service.d/ithildin.conf"] = f"[Unit]\n{_ALARM}\n"
    files["sysusers.d/ithildin.conf"] = _sysusers()
    files["tmpfiles.d/ithildin.conf"] = _tmpfiles(place)
    return dict(sorted(files.items()))


def main(argv: list[str] | None = None) -> None:
    """Write every environment's host files under the folder given, `host` by default."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", nargs="?", default="host", type=Path)
    folder = parser.parse_args(argv).folder
    for name, place in sorted(ENVIRONMENTS.items()):
        for relative, text in host_files(place).items():
            path = folder / name / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)


if __name__ == "__main__":
    main()
