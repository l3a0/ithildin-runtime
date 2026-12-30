"""What an entry point reads from the machine, once, before it builds anything.

07-deployment.md's rule that the environment is read once, at the edge, says the
provisioning step writes the environment's name and its credentials to the
VM's memory-backed storage, and that none of it goes into a unit's settings,
which any user can read. So a unit's settings name one path, in
`ITHILDIN_SETTINGS`, and the file there holds the rest. Everything else about
the environment comes from the release's table in `runtime/deployment.py`.

The file is TOML with these keys, each a machine value no tracked file holds.

1. `environment`, the name the release's table knows it by.
2. `mirror`, the directory that caches marketlake's bucket.
3. `lake_bucket` and `lake_prefix`, where marketlake's lake is.
4. `pin`, the file the VM resolved the session's release pin into, as
   07-deployment.md's `### Rule 5` says. It holds the release's digest.
5. `release_file`, the local release file the supervisor writes, which starts
   the workers through the host's path unit.
6. `credentials`, the AWS credential file of this unit's user, which is the one
   credential the unit's clients read, as `adapters/clients.py` says. Every
   environment on AWS runs on a VM, so it is required there, and a row on one
   machine holds none, as below.
7. `heartbeat`, the local file a worker touches while it is healthy, which the
   host's watchdog reads. Optional, and nothing is touched without it.
8. `layer` and `executions`, which only a VM that runs the release's layer
   writes, as `runtime/units.py` says, and always together. `layer` is
   `release`, and `executions` is how many execution instances run across the
   deployment, from the VM's own counts, which execution divides the broker's
   rate limit by. A file that names one without the other, or a count that is
   no whole number from 1 to 9, is refused, so on such a VM a missing count
   halts the reader and never reads as one. A file that names neither comes
   from a VM whose units came from a table by its VM apply, so the reader keeps
   its own table's count, and such a VM writes neither, since a release from
   before #726 refuses a key it does not know.

An environment whose row names `OnOneMachine`, which only CI's units check runs,
has no AWS. Its file holds none of `credentials`, `lake_bucket` and
`lake_prefix`, and holds these three instead, each a directory.

1. `store`, the folder that plays the environment's bucket.
2. `pipes`, the folder of each reader's named pipe.
3. `lake`, the folder that plays marketlake's bucket.

The environment's row decides which set a file must hold, so a file of one
set naming an environment of the other is refused as a key no reader knows.

The forwarder on the host reads a file of its own, through
`read_forwarder_settings`, whose keys that function lists. It needs none of a
worker's keys, and it holds the push topic's address, which no other worker's does.
Monitoring reads a worker's keys and four of its own, through
`read_monitoring_settings`, since it alone of the workers holds that address
and the dead-man check's.

Which strategies the process runs is no key. The provisioning step writes that answer beside
the pin, in the pin's own folder, as `STRATEGIES_ANSWER` says, because an older release refuses
a key it does not know. `Settings.environment` is the release's row with that answer in it. An
answer that is missing, malformed or names a bundle that cannot be read leaves the row saying
neither the image nor a bundle, and `runtime.deployment.what_runs` halts on that row.

The boot id is read from `/proc/sys/kernel/random/boot_id`, which Linux writes
fresh at each boot. A key that is missing, empty or of the wrong type, or a
file that cannot be read, raises `SettingError`, which each command turns into
one line and the exit code 2.

Four more facts of the process's runner, which `execution.runner.Runner` holds,
come from the environment rather than the file, so an older release, which
refuses a key it does not know, still starts on a host that hands them in.
Execution's unit hands in each one it checked against its pattern, and none of
them is required to start, since a fact missing reads as a runner that is alive.
During a session, a missing container name or count brings execution up halted,
as `runtime.restarts` says.

1. `ITHILDIN_VM`, the VM's instance id, which the provisioning step writes to a
   file only root reads.
2. `ITHILDIN_CONTAINER`, the container's name.
3. `INVOCATION_ID`, systemd's id of this start of the unit.
4. `ITHILDIN_RESTARTS`, the unit's count of restarts at this start.

One more, `ITHILDIN_STARTED`, is the time the unit started this start, in
seconds since the epoch, which execution's record of the start measures its
time to serve the kill switch from. `Settings.unit_started` reads it, and a
value that is absent or no such time reads as `None`.

The last, `ITHILDIN_RESTART_SWITCH`, is the position of execution's restart switch
the unit read at this start: `on`, `off`, `absent` or `unread`. A unit that hands
none in at all is one written before the switch, which `Settings.runner` passes
on as `None`, and `runtime.restarts` reads that as a host with no switch yet.
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

from ithildinruntime.core import is_name, is_sha256
from ithildinruntime.execution.runner import Runner

from .deployment import ENVIRONMENTS, FROM_IMAGE, Environment, FromBundle, environment

__all__ = [
    "BOOT_ID",
    "ENDED",
    "LAUNCH",
    "LAYERED",
    "RUNNER_VARIABLES",
    "SWITCH_VARIABLE",
    "STRATEGIES_ANSWER",
    "STOPS",
    "SETTINGS_VARIABLE",
    "STARTED_VARIABLE",
    "ForwarderSettings",
    "SettingError",
    "Settings",
    "MonitoringSettings",
    "read_forwarder_settings",
    "read_monitoring_settings",
    "read_settings",
]

SETTINGS_VARIABLE = "ITHILDIN_SETTINGS"
# Seconds since the epoch, as `date +%s.%N` writes them.
_STARTED = re.compile(r"[0-9]{1,12}(\.[0-9]{1,9})?")
# The environment's variables that name the process's runner, by the field each fills.
RUNNER_VARIABLES: Mapping[str, str] = {
    "vm": "ITHILDIN_VM",
    "container": "ITHILDIN_CONTAINER",
    "invocation": "INVOCATION_ID",
    "restart_count": "ITHILDIN_RESTARTS",
}
# The time execution's unit started this start, in seconds since the epoch.
STARTED_VARIABLE = "ITHILDIN_STARTED"
# The position of execution's restart switch its unit read at this start.
SWITCH_VARIABLE = "ITHILDIN_RESTART_SWITCH"
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
# Where execution's container sees each execution instance's folder of stop records, which
# `runtime/units.py`'s `CONTAINER_PATHS` names too and a test holds equal.
STOPS = Path("/run/ithildin/stops")
# Where the supervisor's container sees the launch file the provisioning step writes into its own
# folder at boot: the VM's instance id and why Auto Scaling launched it, which
# host/ithildin_provision.py's `LAUNCH` names too and a test holds equal.
LAUNCH = Path("/run/ithildin/own/launch")
# Where execution's container sees the list of VMs the Auto Scaling group has ended, one instance id
# a line, which host/ithildin_provision.py's `ended` writes into execution's own folder and names
# as `ENDED` too. A test holds the two equal.
ENDED = Path("/run/ithildin/own/ended")
# The file beside the pin that says whose strategies the session runs: `image`, or a bundle's
# SHA-256, whose bytes are in a file of that name in the same folder. The provisioning step writes
# it last, once the bundle is there, and removes an earlier one first, so a process reads this
# session's whole answer or none. host/ithildin_provision.py names it too, and a test holds the
# two equal.
STRATEGIES_ANSWER = "strategies"
_REQUIRED = (
    "environment",
    "mirror",
    "pin",
    "release_file",
)
# The keys only an environment on AWS reads, and the ones only an environment on one machine does.
_ON_AWS = ("lake_bucket", "lake_prefix", "credentials")
_ON_ONE_MACHINE = ("store", "pipes", "lake")
_OPTIONAL = ("heartbeat", "layer", "executions")
# What `layer` holds on a VM that runs the release's layer.
LAYERED = "release"
_EXECUTIONS = re.compile(r"[1-9]")


class SettingError(Exception):
    """A setting that is missing or malformed, named in one line."""


@dataclass(frozen=True)
class Settings:
    environment: Environment
    mirror: Path
    lake_bucket: str | None
    lake_prefix: str | None
    pin: Path
    release_file: Path
    boot: str
    credentials: Path | None
    heartbeat: Path | None = None
    # Set only for an environment on one machine, and then all three.
    store: Path | None = None
    pipes: Path | None = None
    lake: Path | None = None
    # The runner's facts the environment handed in, each as given, or `None` where absent.
    vm: str | None = None
    container: str | None = None
    invocation: str | None = None
    restarts: str | None = None
    # The time the unit started this start, as the environment handed it, or `None`.
    started: str | None = None
    # The restart switch's position the unit handed in, as given, or `None` where it handed
    # none, even an empty one.
    switch: str | None = None
    # How many execution instances run across the deployment, where the VM runs the release's
    # layer and so names them, or `None` where the reader keeps its own table's count.
    executions: int | None = None

    @property
    def unit_started(self) -> datetime | None:
        """The time the unit started this start, in UTC, or `None` where none was handed in."""
        text = self.started
        if text is None or not _STARTED.fullmatch(text):
            return None
        try:
            return datetime.fromtimestamp(float(text), UTC)
        except (OverflowError, OSError, ValueError):
            return None

    @property
    def runner(self) -> Runner:
        """The process's runner, whose facts `Runner.whole` checks against their patterns."""
        count = self.restarts
        return Runner(
            vm=self.vm,
            boot=self.boot,
            container=self.container,
            invocation=self.invocation,
            restart_count=int(count)
            if count is not None and count.isascii() and count.isdigit()
            else None,
            restart_switch=self.switch,
        )

    def release(self) -> str:
        """The session's release, as the VM resolved its pin. Read when it is needed."""
        try:
            text = self.pin.read_text().strip()
        except (OSError, UnicodeDecodeError) as error:
            raise SettingError(f"the release pin file {self.pin} cannot be read: {error}") from None
        if not text or any(c.isspace() for c in text):
            raise SettingError(f"the release pin file {self.pin} holds no one release")
        return text


def _values(
    variables: Mapping[str, str] | None,
    required: tuple[str, ...],
    optional: tuple[str, ...],
    by_place: bool = False,
) -> dict[str, str]:
    """The keys of the settings file `ITHILDIN_SETTINGS` names, each checked to hold text.

    With `by_place`, the environment the file names adds the keys its row needs, as
    the module's docstring says, which the file is checked for too.
    """
    variables = os.environ if variables is None else variables
    named = variables.get(SETTINGS_VARIABLE, "")
    if not named:
        raise SettingError(f"{SETTINGS_VARIABLE} names no settings file")
    try:
        values = tomllib.loads(Path(named).read_text())
    except (OSError, UnicodeDecodeError) as error:
        raise SettingError(f"the settings file {named} cannot be read: {error}") from None
    except tomllib.TOMLDecodeError as error:
        raise SettingError(f"the settings file {named} is not TOML: {error}") from None
    if by_place:
        name = values.get("environment")
        row = ENVIRONMENTS.get(name) if isinstance(name, str) else None
        if row is None:
            # The environment's own error names what is wrong, so neither set is refused here.
            optional = (*optional, *_ON_AWS, *_ON_ONE_MACHINE)
        else:
            required = (*required, *_place_keys(row))
    extra = sorted(set(values) - set(required) - set(optional))
    if extra:
        raise SettingError(f"the settings file {named} holds keys no reader knows: {extra}")
    for key in required:
        if key not in values:
            raise SettingError(f"the settings file {named} has no {key}")
    for key in (*required, *optional):
        if key in values and (not isinstance(values[key], str) or not values[key].strip()):
            raise SettingError(f"the settings file {named} gives {key} no text")
    return values


def _place_keys(row: Environment) -> tuple[str, ...]:
    """The keys an environment's row adds: AWS's three, or one machine's."""
    return _ON_ONE_MACHINE if row.machine is not None else _ON_AWS


def _environment(name: str) -> Environment:
    try:
        return environment(name)
    except KeyError as error:
        raise SettingError(str(error.args[0])) from None


def _strategies_from(pin: Path) -> str | FromBundle | None:
    """The answer the provisioning step left beside `pin`, or `None` where there is none to read.

    The bundle's bytes are judged later, by `core.read_bundle`, so only a missing file is `None`.
    """
    try:
        said = pin.with_name(STRATEGIES_ANSWER).read_text(encoding="utf-8").strip()
        if said == FROM_IMAGE:
            return FROM_IMAGE
        return FromBundle(said, pin.with_name(said).read_bytes()) if is_sha256(said) else None
    except (OSError, UnicodeDecodeError):
        return None


def read_settings(variables: Mapping[str, str] | None = None, boot_id: Path = BOOT_ID) -> Settings:
    """The settings the file `ITHILDIN_SETTINGS` names, or a `SettingError` saying what is wrong."""
    values = _values(variables, _REQUIRED, _OPTIONAL, by_place=True)
    return _settings(values, boot_id, os.environ if variables is None else variables)


def _executions(values: Mapping[str, str]) -> int | None:
    """The deployment's execution count where the file says the VM runs the release's layer.

    A file that names `layer` and no count, or a count and no `layer`, is refused, so a
    missing count never reads as one.
    """
    layer, count = values.get("layer"), values.get("executions")
    if layer is None and count is None:
        return None
    if layer != LAYERED:
        raise SettingError(f"the settings file names executions without layer = {LAYERED!r}")
    if count is None or not _EXECUTIONS.fullmatch(count):
        raise SettingError(
            "the settings file says the VM runs the release's layer and names no execution "
            "count from 1 to 9, so execution's share of the broker's limit is unknown"
        )
    return int(count)


def _runner_facts(variables: Mapping[str, str]) -> dict[str, str | None]:
    """Each runner fact the environment holds, by its field, or `None` where absent or empty."""
    named = {field: variables.get(variable) for field, variable in RUNNER_VARIABLES.items()}
    facts = {field: value or None for field, value in named.items()}
    facts["restarts"] = facts.pop("restart_count")
    facts["started"] = variables.get(STARTED_VARIABLE) or None
    # An empty position is still one the unit handed in, which reads as unread.
    facts["switch"] = variables.get(SWITCH_VARIABLE)
    return facts


def _settings(
    values: Mapping[str, str], boot_id: Path, variables: Mapping[str, str] | None = None
) -> Settings:
    place = _environment(values["environment"])
    try:
        boot = boot_id.read_text().strip()
    except (OSError, UnicodeDecodeError) as error:
        raise SettingError(f"the boot id at {boot_id} cannot be read: {error}") from None
    if not is_name(boot):
        raise SettingError(f"the boot id at {boot_id} cannot name a key: {boot!r}")
    keys = ("heartbeat", *_ON_ONE_MACHINE)
    paths = {key: Path(values[key]) for key in keys if key in values}
    return Settings(
        environment=replace(place, strategies_from=_strategies_from(Path(values["pin"]))),
        mirror=Path(values["mirror"]),
        lake_bucket=values.get("lake_bucket"),
        lake_prefix=values.get("lake_prefix"),
        pin=Path(values["pin"]),
        release_file=Path(values["release_file"]),
        boot=boot,
        credentials=Path(values["credentials"]) if "credentials" in values else None,
        executions=_executions(values),
        **paths,
        **_runner_facts(variables or {}),
    )


@dataclass(frozen=True)
class ForwarderSettings:
    """What the forwarder on the host reads: the environment, its topic's address and its files."""

    environment: Environment
    address: str = field(repr=False)
    state: Path
    journal: Path | None = None
    heartbeat: Path | None = None


_FORWARDER_REQUIRED = ("environment", "push_topic", "state")
_FORWARDER_OPTIONAL = ("journal", "heartbeat")


def read_forwarder_settings(variables: Mapping[str, str] | None = None) -> ForwarderSettings:
    """The forwarder's settings, from the file `ITHILDIN_SETTINGS` names.

    The forwarder's file holds its own keys, and none of a worker's.

    1. `environment`, the name the release's table knows it by, which each page names.
    2. `push_topic`, the file the provisioning step writes the environment's push topic's
       address to. The address is the topic's only password, so no error here shows it.
    3. `state`, the memory-backed directory that holds the forwarder's cursor, its count of
       pages a day and its marker of a refused push.
    4. `journal`, the directory of the host's journal, where the forwarder runs in a
       container that mounts it. Optional, and `journalctl` reads the default without it.
    5. `heartbeat`, the file the forwarder touches while it makes progress, which the host's
       watchdog reads. Optional, and nothing is touched without it.

    An error about a key's value names the key, never what it holds, since a person may
    write the address itself where a path belongs. A key no reader knows is named, so the
    address written as a key's name is named too, in the forwarder's own journal alone.
    """
    values = _values(variables, _FORWARDER_REQUIRED, _FORWARDER_OPTIONAL)
    try:
        place = environment(values["environment"])
    except KeyError:
        raise SettingError(
            f"the key environment names no environment the release knows, only "
            f"{', '.join(sorted(ENVIRONMENTS))}"
        ) from None
    try:
        address = Path(values["push_topic"]).read_text().strip()
    except (OSError, UnicodeDecodeError) as error:
        raise SettingError(
            f"the file the key push_topic names cannot be read: {type(error).__name__}"
        ) from None
    if not address.startswith("https://") or any(c.isspace() for c in address):
        raise SettingError("the file the key push_topic names holds no one https address")
    state = Path(values["state"])
    if not state.is_dir():
        raise SettingError("the directory the key state names is not a directory")
    journal = Path(values["journal"]) if "journal" in values else None
    heartbeat = Path(values["heartbeat"]) if "heartbeat" in values else None
    return ForwarderSettings(place, address, state, journal, heartbeat)


@dataclass(frozen=True)
class MonitoringSettings:
    """What monitoring reads: a worker's settings, its two addresses and its two directories."""

    worker: Settings
    push_address: str = field(repr=False)
    dead_man_address: str = field(repr=False)
    state: Path
    forwarder_state: Path


_MONITORING_REQUIRED = ("push_topic", "dead_man", "state", "forwarder_state")
_MONITORING_OPTIONAL: tuple[str, ...] = ()


def _address(values: Mapping[str, str], key: str) -> str:
    """The one https address in the file `key` names, with no error that shows it."""
    try:
        address = Path(values[key]).read_text().strip()
    except (OSError, UnicodeDecodeError) as error:
        raise SettingError(
            f"the file the key {key} names cannot be read: {type(error).__name__}"
        ) from None
    if not address.startswith("https://") or any(c.isspace() for c in address):
        raise SettingError(f"the file the key {key} names holds no one https address")
    return address


def read_monitoring_settings(
    variables: Mapping[str, str] | None = None, boot_id: Path = BOOT_ID
) -> MonitoringSettings:
    """Monitoring's settings: every key a worker's file holds, and four of its own.

    1. `push_topic`, the file the provisioning step writes the environment's push
       topic's address to, as the forwarder's key of that name is.
    2. `dead_man`, the file that holds the deployment's dead-man check's ping
       address, which is that check's only password.
    3. `state`, monitoring's own memory-backed directory, which holds its count of
       pages a day and, in `refused.json`, the time of its last push refused with
       no claim behind it, so a restart of its unit still holds the ping back.
       #202 mounts it read-write, so it outlives a restart of the container.
    4. `forwarder_state`, the forwarder's state directory, mounted read-only,
       whose marker of a refused push and count of pages a day monitoring reads.
       #202 mounts it. It is required, and one monitoring cannot read is refused,
       because without it a push the forwarder refused would read as none, and
       the dead-man check would stay up.

    An error about an address names the key, never what the file holds.
    """
    values = _values(
        variables,
        (*_REQUIRED, *_MONITORING_REQUIRED),
        (*_OPTIONAL, *_MONITORING_OPTIONAL),
        by_place=True,
    )
    worker = _settings(
        {k: v for k, v in values.items() if k not in _MONITORING_REQUIRED + _MONITORING_OPTIONAL},
        boot_id,
        os.environ if variables is None else variables,
    )
    state = Path(values["state"])
    if not state.is_dir():
        raise SettingError("the directory the key state names is not a directory")
    forwarder = Path(values["forwarder_state"])
    if not forwarder.is_dir() or not os.access(forwarder, os.R_OK | os.X_OK):
        raise SettingError(
            "the directory the key forwarder_state names is not a directory monitoring can read"
        )
    return MonitoringSettings(
        worker=worker,
        push_address=_address(values, "push_topic"),
        dead_man_address=_address(values, "dead_man"),
        state=state,
        forwarder_state=forwarder,
    )
