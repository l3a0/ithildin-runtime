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
   says, and still restarts. Each container's start also reads its restart
   switch through the host script's `restart-switch`. A capped container's
   restart whose switch does not read `on` ends with `RESTART_REFUSED`, which its
   unit does not restart, and execution's start hands the position in as
   `ITHILDIN_RESTART_SWITCH`, so it comes up halted instead, as
   docs/architecture/07-deployment.md's `#### What a container's restart switch
   refuses` says.
7. **The handlers.** Every unit and `docker.service` start
   `ithildin-alarm@<unit>.service` on each failure, a restarted one included,
   and each container's unit records why it stopped through its
   `ExecStopPost`. Both run `HOST_SCRIPT`, which `host/ithildin_host.py` is.
   The failure handler also counts a capped component's restarts across its
   instances, from `caps.toml`, which this module writes beside the units:
   each capped component's N, its class in `CLASSES`, its units, the exit
   codes its unit does not restart other than 8, a restart its switch refused,
   which reads as down, the environment's accounts, which a page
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
   values that step reads from this table. It also gets the log shipper's
   unit, which runs that script's `ship` as `HOST_USERS`' own user from boot to
   shutdown, and journald's settings, `JOURNAL_SETTINGS`, which bound the
   host's journal as the shipper's buffer and keep every line in one file. And
   it gets the reader of the VMs the Auto Scaling group has ended, which runs
   that script's `ended` as root from boot to shutdown and keeps execution's
   list of them. On paper alone, the overnight replay's unit runs that script's
   `release-replay` before its container. And it gets `LAST_PAGES_UNIT`, which
   pages the lines still waiting once the run's forwarder has stopped.
   The pin check is part of `ithildin.target`, and the supervisor's and the
   forwarder's units require it, so a run starts on a checked pin and keeps it
   until the stop. CI's one machine has none of them, because its units check
   writes its own stand-ins, and its VM's layer holds a stand-in pin unit that
   installs the release's layer.
10. **Two layers, behind a switch per environment.** Where the environment's
   row sets `layered`, the release's layer, `release_files`, is each container's
   unit, `ithildin-release.path`, the release's part of `caps.toml` and the code
   root runs for a container's unit, `ithildin_release.py` beside this module.
   It is one set for every environment, and the image carries it at `LAYER`,
   written by its own installed code, so the pin step installs it from the
   verified image under `RELEASE_UNITS` and `RELEASE_CODE`. `host_files` then
   writes the VM's layer alone: the units that are no container's, the
   environment's part of `caps.toml` with how many of each container run,
   `units.env`, which names the registry and the folders only one environment
   mounts, the users and the directories. Where the row does not set it, the VM
   apply installs every file, as it did before #726. `LAYERS` lists each
   version's files, and `LAYER_SHARES` what the two layers share in a version.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

from ithildinruntime.core import ACCOUNTS, Mode
from ithildinruntime.core.broker_step import CONSOLE_STEP, site_step
from ithildinruntime.core.keys import heartbeats_prefix

from .deployment import (
    AFTER_SWEEP_EVERY,
    AFTER_SWEEP_FIRST,
    AFTER_SWEEP_LAST,
    ENVIRONMENTS,
    RELEASE_REPLAY_EVERY,
    RELEASE_REPLAY_FIRST,
    RELEASE_REPLAY_GRACE,
    RELEASE_REPLAY_LAST,
    RELEASE_REPLAY_SLICE,
    SESSION_STOP,
    SESSION_TIMER,
    WORKERS,
    Environment,
    stop_calendar,
    timer_calendar,
)
from .forwarder import ONCE_ENDS

__all__ = [
    "ALARM_TIMEOUT",
    "LAYER",
    "LAYERS",
    "LAYER_SHARES",
    "LAYER_VERSION",
    "MOST",
    "RELEASE_CODE",
    "RELEASE_SCRIPT",
    "RELEASE_UNITS",
    "UNITS_ENV",
    "BEATS",
    "CLASSES",
    "CONTAINER_PATHS",
    "CREDENTIAL_INTERVAL",
    "EXECUTION_HALTED_PAST",
    "EXECUTION_MAX_DELAY",
    "ENDED_WATCHDOG",
    "HOST_SCRIPT",
    "HOST_USERS",
    "JOURNAL_SETTINGS",
    "SHIPPER_STOP",
    "SHIPPER_STOPPED",
    "SHIPPER_WATCHDOG",
    "INSTANCES",
    "INSTANCE_FILE",
    "PROVISION_SCRIPT",
    "PROVISION_TIMEOUTS",
    "RESTARTS",
    "RESTART_REFUSED",
    "STALE_AFTER",
    "STOP_TIMEOUTS",
    "STOP_WAITS",
    "SWITCH_POSITIONS",
    "USERS",
    "container_mounts",
    "container_names",
    "counts",
    "execution_files",
    "host_files",
    "main",
    "order_path",
    "release_files",
]

# Two instances of each worker on slice 1's one VM, by the 2026-11-09 decisions. Each execution
# instance's share of the broker account's requests divides by this count (core.budget), on a
# VM whose settings do not name the count, as `runtime/settings.py` says.
INSTANCES = (1, 2)

# The most of each container a deployment may run, which the release's code allows and its
# layer carries, so the VM's reader refuses a count above it. One supervisor until #210 builds
# the plan's lease, and one forwarder, which reads the whole journal. Three execution instances,
# past which the request budget's shares pass 75% of the broker's limit. Two monitoring
# instances while its cap is 2, because two instances of three starts each at up to 27 pages a
# session make 162 pages, under the push server's warning at about 187 a day, and three would
# make 243. Every other worker takes execution's three, a working bound no measure has set.
# Every container needs at least one, since execution serves cancels and the kill switch and
# each stage's missing output halts its decision.
MOST: Mapping[str, int] = {
    "supervisor": 1,
    "data": 3,
    "alpha": 3,
    "cost": 3,
    "risk": 3,
    "portfolio": 3,
    "execution": 3,
    "monitoring": 2,
    "forwarder": 1,
}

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

# The users of the VM's own processes that run no container, by a fixed id beside `USERS`. The
# release's layer pins `USERS`, so a user no release unit names sits here. Only an environment
# on AWS makes them.
HOST_USERS: Mapping[str, int] = {"shipper": 60110}

# The bounds of the host's journal, the buffer between each unit and the log store, which
# journald's settings take from here and host/ithildin_provision.py's `JOURNAL_MAX_USE` and
# `JOURNAL_RETENTION` give the shipper, as tests/test_shipper.py holds. Each journal file
# holds an hour, so a line leaves within an hour of passing the day's bound. The limit on
# lines a unit writes is journald's own default, written so it cannot move unseen. The disk
# keeps 2 GiB free for the rest of the 20 GiB root volume, which infra/modules/vm names.
# Every line goes to one file. By default journald gives each regular user, such as the
# shipper's, a file of its own, and a `journalctl --follow` over several files can skip a line
# written to one it has just checked, which #979 reproduced. The shipper and the forwarder
# both follow the journal, so a skipped line could be an alarm that never pages. docs/design.md's
# rule on log lines says why the hourly change of file skips none.
JOURNAL_SETTINGS: Mapping[str, str] = {
    "Storage": "persistent",
    "SplitMode": "none",
    "SystemMaxUse": "2G",
    "SystemKeepFree": "2G",
    "SystemMaxFileSize": "128M",
    "MaxRetentionSec": "7d",
    "MaxFileSec": "1h",
    "RateLimitIntervalSec": "30s",
    "RateLimitBurst": "10000",
}
# How long the shipper may go without telling systemd it is alive before systemd kills it.
# It says so after writing, after saving in the bucket, after sending what was saved, and
# after its report. The longest stretch is the first: five seconds of reading, 30 of writing,
# and the call under way then, which for a stream made again is four calls, each tried three
# times with its pauses, 200 seconds. Both counts take one address a try. Python waits out the
# time limit at each address a name gives, and AWS gives eight, so a store whose packets are
# dropped takes longer: 260 seconds a call, after which the pass writes no more.
SHIPPER_WATCHDOG = 300
# How long its stop may take before systemd kills it: that stretch and the report's read of
# the journal's newest line, 10 seconds, since a shipper told to stop starts no save and no
# send, then 20 seconds of draining, one write bounded as a pass's is, 230, and one save, 30
# and a call under way of 50. That is 575 seconds. Where packets to both stores are dropped, the
# stop is killed first, which loses no line that either store would have taken.
SHIPPER_STOP = 600
# How long the reader of ended VMs may go without telling systemd it is alive: past its 20-second
# wait and one pass's longest, four reads of the metadata service and one call to AWS tried three
# times with its pauses, 90 seconds.
ENDED_WATCHDOG = 180
# The file that keeps the shipper from starting, on the VM's disk beside its saved place, so a
# reboot keeps it as it keeps the journal, and the shipper itself cannot write or remove it.
SHIPPER_STOPPED = "/var/lib/ithildin/shipper.stop"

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

# The restarts on one boot in a session past which an execution instance's next start comes up
# halted. Each instance counts its own: its first start and restarts 1 to 3 trade, and restart 4
# comes up halted. So a crash loop restarts into trading at most three times on one boot in each
# instance, six across the two, where every other component's cap counts its instances together.
# The price: a loop that also replaces or reboots the VM gets a fresh count on each boot, bounded
# only by how fast the group replaces VMs. #744 tracks a limit that knows the cause. It is a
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


# The exit with which a capped container's restart ends where its restart switch does not read
# on, so systemd restarts it no further and the failure handler reads the unit as down.
RESTART_REFUSED = 8

# The exit codes `runtime/entry.py`'s docstring says a restart would only repeat, and the
# restart switch's refusal for every capped container. Execution's unit restarts on any exit.
_PREVENT = {
    "supervisor": f"2 3 4 5 6 {RESTART_REFUSED}",
    "worker": f"2 6 {RESTART_REFUSED}",
    "execution": "2 6",
    "forwarder": f"2 {RESTART_REFUSED}",
}

# The positions the host script's `restart-switch` prints. Any other output, or none in time,
# reads as `unread`.
SWITCH_POSITIONS = ("on", "off", "absent", "unread")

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
_SHIPPER = "/var/lib/ithildin/shipper"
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
# Where the image carries the release's layer, which the pin step copies out of a container it
# creates and never starts.
LAYER = "/usr/lib/ithildin-release"
# Where the pin step installs the release's layer: its units where systemd reads them and no
# unit of the VM's layer lives, and its code and caps beside them. Debian's policy lets no
# package install a file under /usr/local, so the install owns both folders whole and removes
# every file in them the new layer does not list.
RELEASE_UNITS = "/usr/local/lib/systemd/system"
RELEASE_CODE = "/usr/local/lib/ithildin"
RELEASE_SCRIPT = f"{RELEASE_CODE}/ithildin_release.py"
# The VM layer's file each release unit reads the registry and the folders only one
# environment mounts from.
UNITS_ENV = "/usr/lib/ithildin/units.env"
_PYTHON = "/usr/bin/python3"
_DOCKER = "/usr/bin/docker"
_COMMAND = f"{_PYTHON} {HOST_SCRIPT}"
_RELEASE_COMMAND = f"{_PYTHON} {RELEASE_SCRIPT}"

# The format of the release's layer, and each version's files by their path in the layer. The
# VM's layer reads every version from option 2's first release on, so a change to the list,
# such as adding or retiring a container, is a new version a VM apply brings first.
# `host/ithildin_provision.py` holds the same lists, which tests/test_release_layer.py holds
# equal, and that file pins each shipped version, so only a new version can change one.
LAYER_VERSION = 1
LAYERS: Mapping[int, tuple[str, ...]] = {
    1: (
        "caps.toml",
        "ithildin_release.py",
        "layer.toml",
        "systemd/ithildin-alpha@.service",
        "systemd/ithildin-cost@.service",
        "systemd/ithildin-data@.service",
        "systemd/ithildin-execution@.service",
        "systemd/ithildin-forwarder.service",
        "systemd/ithildin-monitoring@.service",
        "systemd/ithildin-portfolio@.service",
        "systemd/ithildin-release.path",
        "systemd/ithildin-risk@.service",
        "systemd/ithildin-supervisor.service",
    ),
}
# What the two layers share in each version: each user's fixed id, which a release unit's
# `--user` names and the VM's `sysusers.d` creates, and each folder a release unit mounts,
# which the VM's `tmpfiles.d` makes, with each component's name as `<component>`.
# tests/test_release_layer.py pins each shipped version, so a change needs a new version.
LAYER_SHARES: Mapping[int, Mapping[str, object]] = {
    1: {
        "users": {
            "supervisor": 60101,
            "data": 60102,
            "alpha": 60103,
            "cost": 60104,
            "risk": 60105,
            "portfolio": 60106,
            "execution": 60107,
            "monitoring": 60108,
            "forwarder": 60109,
        },
        "folders": (
            "/run/ithildin/beat/ithildin-<component>",
            "/run/ithildin/beat/ithildin-<component>@%i",
            "/run/ithildin/forwarder",
            "/run/ithildin/own/<component>",
            "/run/ithildin/pin",
            "/run/ithildin/release",
            "/run/ithildin/state/ithildin-monitoring@%i",
            "/run/ithildin/stops",
            "/var/lib/ithildin/mirror",
            "/var/log/journal",
        ),
    },
}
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
    # The program the container runs, `ithildin-<component>` where empty, and its name, the
    # unit's own where empty. The evening step after marketlake's sweep sets both.
    program: str = ""
    name: str = ""
    # Whether the start reads the component's restart switch, which a step that never
    # restarts has no use for.
    switch: bool = True

    @property
    def unit(self) -> str:
        return f"ithildin-{self.component}{'@' if self.templated else ''}.service"

    @property
    def instance(self) -> str:
        """The unit's name without `.service`, with `%i` for a template's instance."""
        return f"ithildin-{self.component}{'@%i' if self.templated else ''}"

    @property
    def container(self) -> str:
        return self.name or f"ithildin-{self.component}{'-%i' if self.templated else ''}"


def _containers(place: Environment | None) -> tuple[_Container, ...]:
    """Each container's unit for `place`, or the release's own set where `place` is `None`.

    The release's set names no environment. Its units read the registry and the folders
    only one environment mounts from `UNITS_ENV`, and execution's mounts the whole folder of
    stop records read-only, so no unit text carries a count.
    """
    own = lambda component: _Mount(f"{_OWN}/{component}", f"{_OWN}")  # noqa: E731
    beat = lambda name: _Mount(f"{BEATS}/{name}", BEATS, writes=True)  # noqa: E731
    pin = _Mount(_PIN, _PIN)
    local: tuple[_Mount, ...] = ()
    if place is not None and place.machine is not None:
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
            if place is not None and place.machine is not None:
                # Data reads the lake's folder and its live sibling, as `data_buckets` names it.
                mounts.append(_Mount(f"{_LOCAL}/lake", CONTAINER_PATHS["lake"]))
                mounts.append(_Mount(f"{_LOCAL}/lake-live", CONTAINER_PATHS["lake"] + "-live"))
        if component == "monitoring":
            mounts.append(_Mount(f"{_STATE}/ithildin-monitoring@%i", _STATE, writes=True))
            mounts.append(_Mount(_FORWARDER, _FORWARDER))
            groups = (str(USERS["forwarder"]),)
        if component == "execution" and place is None:
            # Every instance's stop records, which say a claim's runner was removed. Each other
            # component's folder there is 0750 to root and that component's group, which
            # execution's user is not in, so it reads nothing more than its own instances'.
            mounts.append(_Mount(_STOPS, _STOPS))
        elif component == "execution":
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
    path another container mounts is readable inside it. It holds both sources of
    units: those `place`'s VM apply writes where its switch is off, and the
    release's, with the folders `place` alone mounts. A path is unreadable in a
    container that mounts it under neither, so the drill needs no choice of which
    source the VM it runs on installed.
    """
    made: dict[str, list[str]] = {}
    for box in (*_containers(place), *_containers(None)):
        paths = made.setdefault(box.component, [])
        for mount in box.mounts:
            if mount.target not in paths:
                paths.append(mount.target)
    for component, mount in _local_mounts(place):
        if mount.target not in made[component]:
            made[component].append(mount.target)
    return {component: tuple(paths) for component, paths in made.items()}


def execution_files(place: Environment) -> tuple[str, ...]:
    """Where the VM keeps execution's credential and unit, and the code root runs for it.

    `runtime/drill.py`'s broker-key drill reads it, so a worker can check that it
    reads none of these paths. A VM apply installs execution's unit in
    `/etc/systemd/system` and the host's scripts in `/usr/lib/ithildin`, and the
    pin step installs the release's in `RELEASE_UNITS` and `RELEASE_CODE`. Every
    environment names all four, so the drill needs no choice of which source the
    VM it runs on installed, and each is unreadable either way.
    """
    (box,) = (box for box in _containers(place) if box.component == "execution")
    return (
        f"{_OWN}/execution",
        f"/etc/systemd/system/{box.unit}",
        str(Path(HOST_SCRIPT).parent),
        f"{RELEASE_UNITS}/{box.unit}",
        RELEASE_CODE,
    )


def counts(place: Environment) -> Mapping[str, int]:
    """How many of each container run on `place`'s one VM, and so across its deployment.

    The VM's layer carries these, never the release's. A deployment runs on one VM in
    slice 1, so the VM's count is the deployment's.
    """
    return {
        "supervisor": 1,
        **{component: len(INSTANCES) for component in WORKERS},
        "forwarder": 1,
    }


def _local_mounts(place: Environment) -> tuple[tuple[str, _Mount], ...]:
    """The folders only an environment on one machine mounts, by the component mounting each.

    A release unit names none of them. It reads them from `UNITS_ENV`, which the VM's
    layer writes from this list.
    """
    if place.machine is None:
        return ()
    shared = (
        _Mount(f"{_LOCAL}/store", CONTAINER_PATHS["store"], writes=True),
        _Mount(f"{_LOCAL}/pipes", CONTAINER_PATHS["pipes"], writes=True),
    )
    lake = (
        _Mount(f"{_LOCAL}/lake", CONTAINER_PATHS["lake"]),
        _Mount(f"{_LOCAL}/lake-live", CONTAINER_PATHS["lake"] + "-live"),
    )
    made: list[tuple[str, _Mount]] = []
    for component in ("supervisor", *WORKERS):
        if component == "data":
            made += [(component, mount) for mount in lake]
        made += [(component, mount) for mount in shared]
    return tuple(made)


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


def _switch_read(command: str = "", bound: str = "/usr/bin/timeout 10") -> list[str]:
    """Shell that reads `s`, the position of this container's restart switch.

    `command` is the host script, the installed one by default, whichever layer the
    unit is. The host script's `restart-switch` prints `on`, `off`, `absent` or `unread`, and
    anything else, or nothing within `bound`, reads as `unread`. docs/design.md's
    `#### Automatic restarts: the switch that turns healing off` says where the
    switch lives and what each position does. Ten seconds keeps execution's read
    inside its 90-second bound to serve the kill switch, with its 30-second delay.
    """
    limit = f"{bound} " if bound else ""
    return [
        f"s=$({limit}{command or _COMMAND} restart-switch %n 2>/dev/null);",
        f'case "$s" in {"|".join(SWITCH_POSITIONS)}) ;; *) s=unread;; esac;',
    ]


def _restart_check() -> list[str]:
    """Shell that ends a capped container's restart with 8 unless its restart switch reads on.

    A start whose unit counts no restart is the morning's start or the owner's by
    hand, and runs whatever the switch reads. Any other start, a count systemd
    does not give included, runs only where the switch reads `on`. The line it
    writes names the unit and the position, and the failure handler pages it. The
    line holds no apostrophe, since the whole command sits inside single quotes.
    """
    said = (
        "ithildin: the restart switch of %n reads $s, so it takes no restart. Turning the "
        "switch on restarts nothing: the unit waits for the start of the next session, or for "
        "the owner to restart it by hand on the VM"
    )
    return [
        "c=$(/usr/bin/systemctl show -P NRestarts %n 2>/dev/null);",
        f'case "$s:$c" in on:*|*:0) ;; *) echo "{said}" >&2; exit {RESTART_REFUSED};; esac;',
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


# The release's units read these from `UNITS_ENV`: the repository the image is pulled from, the
# folders every container but the forwarder mounts only on one machine, and data's lake folders.
_IMAGE_VARIABLE = "ITHILDIN_IMAGE"
_LOCAL_VARIABLE = "ITHILDIN_LOCAL"
_LAKE_VARIABLE = "ITHILDIN_LAKE"


def _docker_run(place: Environment | None, box: _Container) -> str:
    """The shell line that runs `box`'s container attached, by `exec`, as the unit's process.

    Where `place` is `None` the line is the release's, which reads the image's repository
    and the folders only one environment mounts from `UNITS_ENV`, and ends with 2, which no
    unit restarts, where the file names no repository.
    """
    uid = USERS[box.component]
    release = place is None
    named: list[str] = []
    image = f'"{place.image}@$d"' if place is not None else f'"${_IMAGE_VARIABLE}@$d"'
    if release:
        said = f"ithildin: {UNITS_ENV} names no image repository"
        named = [f'[ -n "${_IMAGE_VARIABLE}" ] || {{ echo "{said}" >&2; exit 2; }};']
    local: list[str] = []
    if release and box.component == "data":
        local.append(f"${_LAKE_VARIABLE}")
    if release and box.component != "forwarder":
        local.append(f"${_LOCAL_VARIABLE}")
    facts = (
        [
            '--env "ITHILDIN_VM=$v"',
            f'--env "ITHILDIN_CONTAINER={box.container}"',
            "--env INVOCATION_ID",
            '--env "ITHILDIN_RESTARTS=$n"',
            '--env "ITHILDIN_STARTED=$t"',
            '--env "ITHILDIN_RESTART_SWITCH=$s"',
        ]
        if box.runner
        else []
    )
    command = _RELEASE_COMMAND if release else ""
    # The VM layer's host script reads the switch in either layer, because it holds the signer
    # the read needs on AWS, which the release's script, inside the package, may not load.
    switch = (_switch_read() + ([] if box.runner else _restart_check())) if box.switch else []
    words = [
        *(_start_time() if box.runner else []),
        *named,
        *_digest_check(box.image_file, command),
        *switch,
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
        *local,
        image,
        box.program or f"ithildin-{box.component}",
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


def _container_unit(place: Environment | None, box: _Container) -> str:
    """`box`'s unit for `place`, or the release's own where `place` is `None`."""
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
    if box.component == "execution":
        # Execution takes SIGTERM and ends with 0, but only once its process has set its
        # handler. After the run's stop its unit restarts it about every 36 seconds, so the
        # evening's stop can land in a start's first seconds, and `--init` then reports 143. A
        # SIGTERM systemd did not send still restarts it, as any other exit does.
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
    if (place is None or place.machine is None) and box.image_file == f"{_PIN}/pin":
        # On AWS the pin file exists only once the pin check passed, so no run starts on
        # an unchecked digest, and a restart mid-session keeps the run's pin. The release's
        # units wait for the pin step in every environment, CI's stand-in for it included.
        after = ["Requires=ithildin-pin.service", "After=docker.service ithildin-pin.service"]
    command = _COMMAND if place is not None else _RELEASE_COMMAND
    environment = [f"EnvironmentFile={UNITS_ENV}"] if place is None else []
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
        *environment,
        *pre,
        f"ExecStart=/bin/sh -c '{_docker_run(place, box)}'",
        f"ExecStop=-{_DOCKER} stop --timeout {timeout - _STOP_MARGIN} {box.container}",
        f"ExecStopPost=-{command} stopped %n",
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


def _shipper_unit(place: Environment) -> str:
    """The log shipper's unit, which runs on the host as its own user and no container.

    It runs from boot to shutdown, outside the run's target, so the lines of a boot, a
    provisioning step and a night are shipped too. It reads the journal through the
    `systemd-journal` group, and writes only its own folder.
    """
    lines = [
        "[Unit]",
        "Description=ithildin: ship the platform's journal lines to the environment's log group",
        f"Documentation={_DOCS}",
        "Wants=network-online.target",
        "After=network-online.target systemd-journald.service ithildin-credentials.service",
        _ALARM,
        # Each failure pages through `OnFailure`, a repeat held for an hour, and the fourth
        # start in a day leaves it down, as the forwarder's does.
        "StartLimitIntervalSec=1d",
        "StartLimitBurst=4",
        # A person stops it at once by writing this file, for which systemd skips every
        # start, with no failure and no page, until a person removes it, the morning start's
        # and the boot's included. systemd's own restart may skip the check, so the runbook's
        # `systemctl stop` cancels that restart.
        f"ConditionPathExists=!{SHIPPER_STOPPED}",
        "",
        "[Service]",
        # It tells systemd it is alive on each pass, so systemd kills a shipper that stopped.
        "Type=notify",
        "NotifyAccess=main",
        f"WatchdogSec={SHIPPER_WATCHDOG}s",
        "TimeoutAbortSec=10s",
        f"TimeoutStopSec={SHIPPER_STOP}s",
        # Only the shipper is told to stop, so its journal reader runs on while it drains.
        "KillMode=mixed",
        "Restart=always",
        "RestartSec=30s",
        "User=ithildin-shipper",
        "Group=ithildin-shipper",
        "SupplementaryGroups=systemd-journal",
        "NoNewPrivileges=yes",
        "CapabilityBoundingSet=",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "PrivateTmp=yes",
        f"ReadWritePaths={_SHIPPER}",
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
        # Under load the shipper gives way to the run's units, and past its memory it is
        # killed and restarts, rather than take what execution needs.
        "CPUWeight=20",
        "MemoryMax=1G",
        f"ExecStart={_PROVISION} ship --log-group /ithildin/{place.name}/host "
        f"--region {place.region} --bucket {place.bucket} "
        f"--saved {heartbeats_prefix(place.deployment.name, 'shipper')}",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
    ]
    return "\n".join(lines) + "\n"


def _ended_unit() -> str:
    """The reader of the VMs the group has ended, which the provisioning script runs as root.

    Only root reaches the metadata service, and the VM's role alone reads the group's
    activities. It runs from boot to shutdown, outside the run's target, as the shipper does.
    """
    lines = [
        "[Unit]",
        "Description=ithildin: keep execution's list of the VMs the group has ended",
        f"Documentation={_DOCS}",
        "Wants=network-online.target",
        "After=network-online.target systemd-tmpfiles-setup.service",
        _ALARM,
        # It never stays down, because without it a send stage an ended VM claimed waits for a
        # person. Each failure pages, a repeat held for an hour.
        "StartLimitIntervalSec=0",
        "",
        "[Service]",
        "Type=notify",
        "NotifyAccess=main",
        f"WatchdogSec={ENDED_WATCHDOG}s",
        "TimeoutAbortSec=10s",
        "Restart=always",
        "RestartSec=30s",
        "NoNewPrivileges=yes",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "PrivateTmp=yes",
        f"ReadWritePaths={_OWN}/execution",
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
        f"ExecStart={_PROVISION} ended",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
    ]
    return "\n".join(lines) + "\n"


def _journald() -> str:
    """journald's settings, which bound the log store's buffer and keep it in one file."""
    lines = [
        "# Written by runtime/units.py. The host's journal is the buffer between each unit and",
        "# the log store. These are its bounds, and SplitMode keeps every line in one file, as",
        "# JOURNAL_SETTINGS says.",
        "[Journal]",
        *(f"{key}={value}" for key, value in JOURNAL_SETTINGS.items()),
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


def _targets(place: Environment) -> dict[str, str]:
    """The run's target and the workers' target, which the VM's layer holds, and the path unit.

    The workers' target names each worker instance, so it carries the counts, and the VM's
    layer writes it from `counts`. The path unit names none, so the release carries it.
    """
    many = counts(place)
    workers = " ".join(
        f"ithildin-{component}@{n}.service"
        for component in WORKERS
        for n in range(1, many[component] + 1)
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
    }


def _release_path() -> str:
    """The path unit that starts the workers' target once the supervisor writes its file."""
    lines = [
        "[Unit]",
        "Description=ithildin: start the workers once the local release file exists",
        f"Documentation={_DOCS}",
        "PartOf=ithildin.target",
        "",
        "[Path]",
        f"PathExists={CONTAINER_PATHS['release_file']}",
        "Unit=ithildin-workers.target",
    ]
    return "\n".join(lines) + "\n"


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


def _timer(description: str, calendar: str | tuple[str, ...], unit: str) -> str:
    calendars = (calendar,) if isinstance(calendar, str) else calendar
    lines = [
        "[Unit]",
        f"Description=ithildin: {description}",
        f"Documentation={_DOCS}",
        "",
        "[Timer]",
        *(f"OnCalendar={each}" for each in calendars),
        "AccuracySec=1s",
        f"Unit={unit}",
        "",
        "[Install]",
        "WantedBy=timers.target",
    ]
    return "\n".join(lines) + "\n"


def _schedule(place: Environment) -> dict[str, str]:
    start, stop = SESSION_TIMER.local, SESSION_STOP.local
    # On AWS the stop ends by paging the lines its own units wrote as they stopped, whether it
    # succeeded or not. It waits for that, so a start after it finds one reader of the journal.
    sends = (
        (
            f"TimeoutStopSec={LAST_PAGES_TIMEOUT + 10}s",
            f"ExecStopPost=-/usr/bin/systemctl start {LAST_PAGES_UNIT}",
        )
        if place.machine is None
        else ()
    )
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
            "clear the last run's failures and start the run's units",
            f"{_COMMAND} start",
            # The start runs the pin step as a transaction of its own before the run's target,
            # and that waits for each unit the pin step waits on: a credentials run and, at a
            # boot, the settings and the firewall. Docker carries no limit of its own, so the
            # start's limit is the sum of theirs and the pin step's, plus its own calls', and a
            # start that hangs fails and pages.
            service=(f"TimeoutStartSec={START_TIMEOUT}s",),
        ),
        "ithildin-stop.timer": _timer(
            "stop the run's units after the run's end", stop_calendar(), "ithildin-stop.service"
        ),
        "ithildin-stop.service": _oneshot(
            "stop the run's units and remove the run's release file",
            f"{_COMMAND} stop --within {STOP_WAITS}",
            # The stop waits on its units past the longest stop of any, and systemd's own
            # timeout falls after that, so the stop removes the release file before it.
            service=(f"TimeoutStartSec={STOP_WAITS + _STOP_ALLOWANCE}s", *sends),
        ),
        "ithildin-boot.service": boot,
    }


# The unit that sends the alarm lines still waiting once the run's forwarder has stopped. Its
# name is none the forwarder reads, so its own lines page nothing.
LAST_PAGES_UNIT = "ithildin-last-pages.service"
# How long its program may run inside the container, and how long systemd lets the unit run,
# which leaves Docker time to start and remove the container. The first counts from the
# program's start and the program's own limit only from the end of its imports, so the 30
# seconds between them leave room for a slow start.
LAST_PAGES_ENDS = round(ONCE_ENDS) + 30
LAST_PAGES_TIMEOUT = LAST_PAGES_ENDS + 50


def _last_pages(place: Environment) -> str:
    """The forwarder run once, for the lines written after the run's forwarder stopped.

    The stop's service starts it as it ends, and so does each evening try, because a VM that
    stops at the end of its hours takes the lines nobody read with it. It reads on from the
    forwarder's own cursor, so it skips a start while the forwarder runs, and where this VM
    has no pin and so has run nothing. One that fails starts again each minute for as long as
    the VM is up, from the first line that has not gone.
    """
    (own,) = (box for box in _containers(place) if box.component == "forwarder")
    box = replace(
        own,
        mounts=tuple(mount for mount in own.mounts if not mount.target.startswith(BEATS)),
        beats=False,
        # A release from before `--once` follows the journal and never ends, having sent the
        # lines that waited, so the limit ends it with 124 and the unit reads that as done.
        # A release with it ends itself sooner, so 124 never hides a run of its own that hung.
        program=f"timeout {LAST_PAGES_ENDS} ithildin-forwarder --once",
        name="ithildin-last-pages",
        switch=False,
    )
    lines = [
        "[Unit]",
        "Description=ithildin: page the alarm lines still waiting once the forwarder has stopped",
        f"Documentation={_DOCS}",
        "Wants=docker.service",
        "After=docker.service",
        "StartLimitIntervalSec=0",
        _ALARM,
        "",
        "[Service]",
        "Type=oneshot",
        "Restart=on-failure",
        "RestartSec=60",
        f"TimeoutStartSec={LAST_PAGES_TIMEOUT}s",
        "SuccessExitStatus=124",
        f"ExecCondition=/usr/bin/test -s {_PIN}/pin",
        "ExecCondition=/bin/sh -c '! /usr/bin/systemctl is-active --quiet "
        "ithildin-forwarder.service'",
        f"ExecStartPre=-{_DOCKER} rm --force {box.container}",
        f"ExecStart=/bin/sh -c '{_docker_run(place, box)}'",
        f"ExecStopPost=-{_DOCKER} rm --force {box.container}",
    ]
    return "\n".join(lines) + "\n"


# The evening step's units, on shadow alone. runtime/after_sweep.py says what each step does.
AFTER_SWEEP_STEPS = ("data", "execution", "supervisor")
# How long systemd lets one evening try run, inside its 10-minute slot, so a try that hangs
# fails and pages before the next one starts.
AFTER_SWEEP_TIMEOUT = 540


def after_sweep_calendar() -> tuple[str, ...]:
    """The timer's calendar: every 10 minutes of a weekday evening, 18:40 to 21:40 New York.

    The step reads the session table itself, so a holiday's try ends having read nothing.
    """
    first, last, every = AFTER_SWEEP_FIRST.local, AFTER_SWEEP_LAST.local, AFTER_SWEEP_EVERY
    minutes = range(
        first.hour * 60 + first.minute, last.hour * 60 + last.minute + 1, every.seconds // 60
    )
    hours: dict[int, list[int]] = {}
    for minute in minutes:
        hours.setdefault(minute // 60, []).append(minute % 60)
    return tuple(
        f"Mon..Fri *-*-* {hour:02d}:{','.join(f'{m:02d}' for m in held)}:00 America/New_York"
        for hour, held in sorted(hours.items())
    )


def _after_sweep(place: Environment) -> dict[str, str]:
    """The evening step's timer and service: one container per step, in order, as a oneshot.

    Each container runs as its component's own user, with its own credential folder, and reads
    the run's pin, which the 17:30 stop leaves in place. A VM that booted after the morning's
    pin step holds no pin, so `ExecCondition` skips the try without failing it, since no
    run of that VM has a plan to fill. A step that fails stops the rest and pages through the
    unit's `OnFailure` handler, and `ExecStopPost` removes every step's container, so one a
    timeout left running cannot write the journal beside the next try. Then it starts
    `LAST_PAGES_UNIT`, which pages the try's alarm lines, and does not wait for it.
    """
    boxes = {box.component: box for box in _containers(place)}
    lines: list[str] = []
    pre: list[str] = []
    post: list[str] = []
    for step in AFTER_SWEEP_STEPS:
        own = boxes[step]
        mounts = tuple(
            mount for mount in own.mounts if not mount.target.startswith((BEATS, _RELEASE, _STOPS))
        )
        box = replace(
            own,
            templated=False,
            image_file=f"{_PIN}/pin",
            mounts=mounts,
            beats=False,
            runner=False,
            program=f"ithildin-after-sweep {step}",
            name=f"ithildin-after-sweep-{step}",
            switch=False,
        )
        pre.append(f"ExecStartPre=-{_DOCKER} rm --force {box.container}")
        post.append(f"ExecStopPost=-{_DOCKER} rm --force {box.container}")
        lines.append(f"ExecStart=/bin/sh -c '{_docker_run(place, box)}'")
    service = "\n".join(
        [
            "[Unit]",
            "Description=ithildin: fill shadow's orders on the close after marketlake's sweep",
            f"Documentation={_DOCS}",
            "Wants=docker.service",
            "After=docker.service",
            _ALARM,
            "",
            "[Service]",
            "Type=oneshot",
            f"TimeoutStartSec={AFTER_SWEEP_TIMEOUT}s",
            f"ExecCondition=/usr/bin/test -s {_PIN}/pin",
            *pre,
            *lines,
            *post,
            f"ExecStopPost=-/usr/bin/systemctl start --no-block {LAST_PAGES_UNIT}",
        ]
    )
    return {
        "ithildin-after-sweep.timer": _timer(
            "try shadow's evening read after marketlake's sweep",
            after_sweep_calendar(),
            "ithildin-after-sweep.service",
        ),
        "ithildin-after-sweep.service": service + "\n",
    }


# The folder of the pin the overnight replay runs on, apart from `_PIN`, which the run's stop
# leaves naming the session's release. Root writes it, and host/ithildin_provision.py says when.
_REPLAY_PIN = f"{RUN}/release-replay"
# The replay's own folder, monitoring's to write: its page count, its replay folder and `done`.
_REPLAY_STATE = f"{_STATE}/ithildin-release-replay"
# How long the replay's pin check may take before its try ends for the next one, and how long
# systemd lets each command of a try run. The program ends itself by the clock 1 minute sooner, so
# the second ends only what it cannot, such as a call to Docker that never returns.
RELEASE_REPLAY_CHECK = 600
RELEASE_REPLAY_TIMEOUT = round((RELEASE_REPLAY_SLICE + RELEASE_REPLAY_GRACE).total_seconds() + 60)


def release_replay_calendar() -> tuple[str, ...]:
    """The timer's calendar: every 15 minutes of each night, 18:00 to 07:00 New York.

    Every night counts, a weekend's included, since a release can reach paper on any of them.
    """
    first, last = RELEASE_REPLAY_FIRST.local, RELEASE_REPLAY_LAST.local
    every = RELEASE_REPLAY_EVERY.seconds // 60
    start, end = first.hour * 60 + first.minute, last.hour * 60 + last.minute + 24 * 60
    hours: dict[int, list[int]] = {}
    for minute in range(start, end + 1, every):
        hours.setdefault(minute // 60 % 24, []).append(minute % 60)
    return tuple(
        f"*-*-* {hour:02d}:{','.join(f'{m:02d}' for m in held)}:00 America/New_York"
        for hour, held in sorted(hours.items())
    )


def _release_replay(place: Environment) -> dict[str, str]:
    """The overnight replay's timer and service: the pin's check, then one container, a oneshot.

    The check runs as root and writes the replay's own pin file, or removes it where the night's
    work under that release is done, and the container starts only while that file stands. The
    container is monitoring's: its user, its credential, its settings and its groups. systemd
    never starts a oneshot whose last start still runs, so no two tries overlap.
    """
    own = next(box for box in _containers(place) if box.component == "monitoring")
    kept = tuple(
        mount
        for mount in own.mounts
        if not mount.target.startswith((BEATS, _RELEASE, _STOPS, _STATE, _PIN))
    )
    box = replace(
        own,
        templated=False,
        image_file=f"{_REPLAY_PIN}/pin",
        mounts=(
            *kept,
            _Mount(_REPLAY_PIN, _PIN),
            _Mount(_REPLAY_STATE, _STATE, writes=True),
        ),
        beats=False,
        program="ithildin-release-replay",
        name="ithildin-release-replay",
        switch=False,
    )
    ordered = "ithildin-settings.service ithildin-firewall.service docker.service"
    service = "\n".join(
        [
            "[Unit]",
            "Description=ithildin: replay an open sample's sessions under paper's newest release",
            f"Documentation={_DOCS}",
            f"Requires={ordered}",
            "Wants=ithildin-credentials.service",
            f"After={ordered} ithildin-credentials.service",
            _ALARM,
            "",
            "[Service]",
            "Type=oneshot",
            f"TimeoutStartSec={RELEASE_REPLAY_TIMEOUT}s",
            f"ExecStartPre=-{_DOCKER} rm --force {box.container}",
            f"ExecStart=/usr/bin/timeout {RELEASE_REPLAY_CHECK} {_PROVISION} release-replay",
            f"ExecStart=/bin/sh -c '[ -s {_REPLAY_PIN}/pin ] || exit 0; {_docker_run(place, box)}'",
            f"ExecStopPost=-{_DOCKER} rm --force {box.container}",
        ]
    )
    return {
        "ithildin-release-replay.timer": _timer(
            "replay an open sample's sessions under paper's newest release, overnight",
            release_replay_calendar(),
            "ithildin-release-replay.service",
        ),
        "ithildin-release-replay.service": service + "\n",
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
# The start's limit: the settings, the firewall, a credentials run and the pin step, one
# after another, plus 120 seconds for its own calls.
START_TIMEOUT = (
    sum(PROVISION_TIMEOUTS[name] for name in ("settings", "firewall", "credentials", "pin"))
    + _STOP_ALLOWANCE
)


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


def _pin_stand_in(place: Environment) -> str:
    """CI's stand-in for the pin step, which installs the release's layer from the pinned image.

    CI's units check writes the pin itself, as the VM's pin step would once it checked the
    digest, so the stand-in only reads that digest's layer and installs it, through the VM
    layer's own reader and install.
    """
    return _oneshot(
        "install the release's layer from the pinned image, CI's stand-in for the pin check",
        f"{_PROVISION} layer --image {place.image}",
        (
            "PartOf=ithildin.target",
            "Requires=docker.service",
            "After=docker.service",
            "StartLimitIntervalSec=1d",
            "StartLimitBurst=4",
        ),
        ("RemainAfterExit=yes", f"TimeoutStartSec={PROVISION_TIMEOUTS['pin']}s"),
    )


def _sysusers(place: Environment) -> str:
    lines = ["# Each component's user, by the fixed id runtime/units.py's USERS gives it."]
    for component, uid in USERS.items():
        lines.append(f"g ithildin-{component} {uid}")
        lines.append(f'u ithildin-{component} {uid}:{uid} "ithildin {component}" - -')
    if place.machine is None:
        lines.append("# The VM's own processes that run no container, from HOST_USERS.")
        for name, uid in HOST_USERS.items():
            lines.append(f"g ithildin-{name} {uid}")
            lines.append(f'u ithildin-{name} {uid}:{uid} "ithildin {name}" - -')
    lines.append(
        "# Monitoring reads the forwarder's marker and count through the forwarder's group."
    )
    lines.append("m ithildin-monitoring ithildin-forwarder")
    return "\n".join(lines) + "\n"


def _tmpfiles(place: Environment) -> str:
    user = lambda component: f"ithildin-{component} ithildin-{component}"  # noqa: E731
    many = counts(place)
    instances = lambda component: range(1, many[component] + 1)  # noqa: E731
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
        for n in instances(component):
            lines.append(f"d {BEATS}/ithildin-{component}@{n} 0700 {user(component)} -")
    lines.append(f"d {BEATS}/ithildin-forwarder 0700 {user('forwarder')} -")
    lines += [
        f"d {_STATE} 0755 root root -",
        *(
            f"d {_STATE}/ithildin-monitoring@{n} 0700 {user('monitoring')} -"
            for n in instances("monitoring")
        ),
        # The forwarder's to write and its group's, which holds monitoring's user, to read.
        f"d {_FORWARDER} 0750 {user('forwarder')} -",
        f"d {_STOPS} 0755 root root -",
        # Root writes each stop record, and only the component's group reads it.
        f"d {_STOPS}/ithildin-supervisor 0750 root ithildin-supervisor 7d",
    ]
    for component in WORKERS:
        for n in instances(component):
            lines.append(f"d {_STOPS}/ithildin-{component}@{n} 0750 root ithildin-{component} 7d")
    lines += [
        f"d {_STOPS}/ithildin-forwarder 0750 root ithildin-forwarder 7d",
        "d /var/lib/ithildin 0755 root root -",
        f"d {_MIRROR} 0700 {user('data')} -",
    ]
    if place.machine is None:
        lines += [
            # The credential writer puts the shipper's file here, and its cursor outlives a
            # reboot.
            f"d {_OWN}/shipper 0700 {user('shipper')} -",
            f"d {_SHIPPER} 0700 {user('shipper')} -",
        ]
        if place.mode is Mode.PAPER:
            lines += [
                # The overnight replay's own pin, root's to write, and its own state folder.
                f"d {_REPLAY_PIN} 0755 root root -",
                f"d {_REPLAY_STATE} 0700 {user('monitoring')} -",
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
    does not restart, other than 8, which keep the outcome docs/what-a-person-runs.md's table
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
        "# past this many on one boot in a session comes up halted.",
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
        keeps = _keeps(component) if component != "watchdog" else ""
        lines += [
            "",
            f"[{component}]",
            f"cap = {cap}",
            f"order_path = {'true' if order_path(component) else 'false'}",
            f"units = [{', '.join(f'"{unit}"' for unit in units)}]",
            f"keeps = [{', '.join(keeps.split())}]",
        ]
    return "\n".join(lines) + "\n"


def _release_tables(templated: set[str]) -> list[str]:
    """Each capped container's table, naming its unit with no instance number."""
    lines: list[str] = []
    for component, cap in RESTARTS.items():
        if component == "watchdog":
            # The watchdog is no container's unit, so the VM's layer holds its table.
            continue
        unit = f"ithildin-{component}{'@' if component in templated else ''}.service"
        lines += [
            "",
            f"[{component}]",
            f"cap = {cap}",
            f"order_path = {'true' if order_path(component) else 'false'}",
            f'unit = "{unit}"',
            f"keeps = [{', '.join(_keeps(component).split())}]",
        ]
    return lines


def _keeps(component: str) -> str:
    """The exits after which the failure handler reads `component`'s unit as neither down nor up.

    These are the exits its unit does not restart, apart from the restart switch's
    refusal: a refused unit is down, so a component the order path depends on that
    no instance runs reaches its cap and halts the run.
    """
    codes = _PREVENT.get(_kind(component), "").split()
    return " ".join(code for code in codes if code != str(RESTART_REFUSED))


def _place_lines(place: Environment) -> list[str]:
    """The environment's own lines of `caps.toml`: its deployment, accounts, step and store."""
    accounts = sorted(name for name, row in ACCOUNTS.items() if row.environment == place.name)
    lines = [
        f'deployment = "{place.deployment.name}"',
        f"accounts = [{', '.join(f'"{name}"' for name in accounts)}]",
        f'console = "{site_step(place.mode, CONSOLE_STEP)}"',
    ]
    if place.machine is None:
        lines += [f'bucket = "{place.bucket}"', f'region = "{place.region}"']
    else:
        lines.append(f'folder = "{CONTAINER_PATHS["store"]}"')
    return lines


def _vm_caps(place: Environment) -> str:
    """The VM layer's part of what the failure handler reads, beside the release's part.

    It names what is the environment's or the VM's: the deployment, the accounts a page
    names, the step at the broker, where the run's halt is stored, how many of each
    container run on this VM, and the watchdog's table, which is no container's. The
    failure handler expands each of the release's units into its instances from `counts`.
    """
    many = counts(place)
    lines = [
        "# The VM layer's part of what host/ithildin_host.py's failure handler reads, from",
        "# runtime/units.py. The release's part sits beside the release's units.",
        *_place_lines(place),
        "",
        "# How many of each container run on this VM. A deployment runs on one VM, so",
        "# each count is the deployment's, and a layer naming more VMs is refused.",
        "[counts]",
        "vms = 1",
        *(f"{component} = {n}" for component, n in many.items()),
        "",
        "[watchdog]",
        f"cap = {RESTARTS['watchdog']}",
        f"order_path = {'true' if order_path('watchdog') else 'false'}",
        'units = ["ithildin-watchdog.service"]',
        "keeps = []",
    ]
    return "\n".join(lines) + "\n"


def _release_caps() -> str:
    """The release layer's part of what the failure handler reads.

    For each capped container: its cap, its class, the exit codes its unit does not
    restart, and its unit's name with no instance number, which the failure handler
    expands from the VM's counts. It also holds execution's `EXECUTION_HALTED_PAST` and
    `MOST`, the most of each container the release's code allows, which the VM's reader
    checks each count against.
    """
    templated = {box.component for box in _containers(None) if box.templated}
    lines = [
        "# The release's part of what host/ithildin_host.py's failure handler reads, from",
        "# runtime/units.py. The VM's part names the environment and how many of each run.",
        "# Execution has no cap. Each instance counts its own restarts, and its start",
        "# past this many on one boot in a session comes up halted.",
        f"execution_halted_past = {EXECUTION_HALTED_PAST}",
        "",
        "# The most of each container a deployment may run.",
        "[most]",
        *(f"{component} = {n}" for component, n in MOST.items()),
        *_release_tables(templated),
    ]
    return "\n".join(lines) + "\n"


def _units_env(place: Environment) -> str:
    """What each release unit reads from the VM's layer: the registry and the local folders."""
    shared = " ".join(m.flag() for c, m in _local_mounts(place) if c == "supervisor")
    lake = " ".join(m.flag() for c, m in _local_mounts(place) if c == "data" and "lake" in m.source)
    lines = [
        "# The registry each release unit pulls from, and the folders only this environment",
        "# mounts, from runtime/units.py. systemd reads it for each unit as its environment.",
        f"{_IMAGE_VARIABLE}={place.image}",
        f'{_LOCAL_VARIABLE}="{shared}"',
        f'{_LAKE_VARIABLE}="{lake}"',
    ]
    return "\n".join(lines) + "\n"


def release_files() -> dict[str, str]:
    """The release's layer, one set for every environment, by its path in the layer."""
    files: dict[str, str] = {
        "layer.toml": (
            "# The format of this release's layer, which the VM's reader checks first.\n"
            f"version = {LAYER_VERSION}\n"
        ),
        "caps.toml": _release_caps(),
        "ithildin_release.py": Path(__file__).with_name("ithildin_release.py").read_text(),
    }
    for box in _containers(None):
        files[f"systemd/{box.unit}"] = _container_unit(None, box)
    files["systemd/ithildin-release.path"] = _release_path()
    return dict(sorted(files.items()))


def host_files(place: Environment) -> dict[str, str]:
    """Every file the VM apply installs for `place`, by its path under `host/<environment>/`.

    Where `place` runs the release's layer, that is the VM's layer alone, and the pin
    step installs the rest from the image. Otherwise it is every file.
    """
    files: dict[str, str] = {}
    if not place.layered:
        for box in _containers(place):
            files[f"systemd/{box.unit}"] = _container_unit(place, box)
        files["systemd/ithildin-release.path"] = _release_path()
    files["systemd/ithildin-watchdog.service"] = _watchdog_unit()
    files["systemd/ithildin-alarm@.service"] = _alarm_unit()
    files.update({f"systemd/{name}": text for name, text in _targets(place).items()})
    files.update({f"systemd/{name}": text for name, text in _schedule(place).items()})
    if place.machine is None:
        files.update({f"systemd/{name}": text for name, text in _provisioning().items()})
        files["systemd/ithildin-shipper.service"] = _shipper_unit(place)
        files["systemd/ithildin-ended.service"] = _ended_unit()
        files[f"systemd/{LAST_PAGES_UNIT}"] = _last_pages(place)
        files["journald.conf.d/ithildin.conf"] = _journald()
        files["machine.toml"] = _machine(place)
        if place.mode is Mode.SHADOW:
            files.update({f"systemd/{name}": text for name, text in _after_sweep(place).items()})
        if place.mode is Mode.PAPER:
            files.update({f"systemd/{name}": text for name, text in _release_replay(place).items()})
    elif place.layered:
        files["systemd/ithildin-pin.service"] = _pin_stand_in(place)
    if place.layered:
        files["caps.toml"] = _vm_caps(place)
        files["units.env"] = _units_env(place)
    else:
        files["caps.toml"] = _caps(place)
    files["systemd/docker.service.d/ithildin.conf"] = f"[Unit]\n{_ALARM}\n"
    files["sysusers.d/ithildin.conf"] = _sysusers(place)
    files["tmpfiles.d/ithildin.conf"] = _tmpfiles(place)
    return dict(sorted(files.items()))


def main(argv: list[str] | None = None) -> None:
    """Write every environment's host files under the folder given, `host` by default.

    With `--release`, write the release's layer alone into the folder given, as the
    image's build does.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", nargs="?", default="host", type=Path)
    parser.add_argument("--release", action="store_true", help="write the release's layer")
    args = parser.parse_args(argv)
    folder = args.folder
    if args.release:
        for relative, text in release_files().items():
            path = folder / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return
    for name, place in sorted(ENVIRONMENTS.items()):
        written = host_files(place)
        # A file the table no longer writes goes, such as each container's unit once an
        # environment's switch turns on.
        for path in sorted((folder / name).rglob("*")) if (folder / name).is_dir() else ():
            if path.is_file() and path.relative_to(folder / name).as_posix() not in written:
                path.unlink()
        for relative, text in written.items():
            path = folder / name / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)


if __name__ == "__main__":
    main()
