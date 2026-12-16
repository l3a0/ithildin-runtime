"""The supervisor's read of every container's restart switch, which its heartbeat carries.

docs/design.md's `#### Automatic restarts: the switch that turns healing off`
says what a switch does. The host reads one container's switch at each of its
starts, through host/ithildin_host.py's `restart-switch`, and this module reads
them all, by the same names, for the supervisor's heartbeat and its alarm.

1. **On AWS** each switch is the parameter `/ithildin/<environment>/restart/<component>`,
   read by name in one `GetParameters` call under the supervisor's own role,
   since `RefuseRecursiveParameterReads` refuses a read by path.
2. **On one machine** each is the file `restart/<component>` under the store's
   folder, which the host reads too.

Each switch reads `on`, `off`, `absent` where the store holds none, or `unread`
where its value is neither. A read that fails as a whole raises, and the
supervisor then carries no positions in its beat and alarms.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .units import MOST

__all__ = ["COMPONENTS", "folder_switches", "parameter_switches", "position", "switch_name"]

# The containers whose restarts a switch governs, in the order a beat lists them.
COMPONENTS: tuple[str, ...] = tuple(MOST)

Read = Callable[[], Mapping[str, str]]


def switch_name(environment: str, component: str) -> str:
    """The parameter that holds `component`'s restart switch in `environment`."""
    return f"/ithildin/{environment}/restart/{component}"


def position(value: str) -> str:
    """`on` or `off` for a stored value, and `unread` for any other."""
    stripped = value.strip()
    return stripped if stripped in ("on", "off") else "unread"


def folder_switches(folder: Path) -> Read:
    """A read of every switch from the files under `folder`'s `restart/`."""

    def read() -> dict[str, str]:
        found: dict[str, str] = {}
        for component in COMPONENTS:
            try:
                found[component] = position((folder / "restart" / component).read_text())
            except FileNotFoundError:
                found[component] = "absent"
            except UnicodeDecodeError:
                found[component] = "unread"
        return found

    return read


def parameter_switches(ssm: Any, environment: str) -> Read:
    """A read of every switch from Parameter Store, in one call of `ssm`, a boto3 client."""
    names = {switch_name(environment, c): c for c in COMPONENTS}

    def read() -> dict[str, str]:
        answer = ssm.get_parameters(Names=list(names))
        found = dict.fromkeys(COMPONENTS, "unread")
        for name in answer.get("InvalidParameters", []):
            if name in names:
                found[names[name]] = "absent"
        for parameter in answer.get("Parameters", []):
            name = parameter.get("Name")
            if name in names:
                found[names[name]] = position(str(parameter.get("Value", "")))
        return found

    return read
