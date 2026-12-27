"""Each route a page takes to the phone, and whether a drill's proof of one still stands.

docs/halts-and-drills.md's `### How a drill counts toward a gate` says one passing shadow
drill for each route is enough until that route changes. `ithildin sample open` asks here
whether it has changed, between the commit the drill's release was built from and the commit
of the release the sample opens on.

A route is three things, and only those three are compared.

1. **The code that pushes its page**, by the name of each class, function and constant, in
   files that hold much else. Code is compared as Python parses it, as
   `core.decision_path` does, so a comment changes nothing.
2. **The text of the unit that runs that code.** Shadow's committed unit stands for paper's,
   which `runtime/units.py` renders and `tests/test_host_units.py` holds to the same text.
3. **The permission statements** the page writes or posts under. Shadow's at the drill is
   compared with paper's at the opening, each with its environment's name taken out,
   because the drill used shadow's and the sample's pages use paper's.

`tests/test_page_routes.py` follows the code from where each route starts, so code that sends a
page and moves outside its route's list fails there. An alarm that needs a permission of its
own to read its data, or that pushes another way, is a route of its own and joins `PAGE_ROUTES`.
The comparison reads the repository, and not the files on a VM, which #505 records.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from .decision_path import _named
from .halt import Halt

__all__ = ["PAGE_ROUTES", "PageRoute", "page_route_changes"]

_PACKAGE = "src/ithildinruntime"
_UNITS = "host/shadow/systemd"
_POLICIES = "infra/modules/bootstrap/tests/policies"

# How each route's process builds its pager, titles the page and posts it.
_PAGER = (
    "DayCount",
    "Load",
    "PAGES_NEAR_LIMIT",
    "PAGE_BYTES",
    "Page",
    "Pager",
    "Post",
    "RUNBOOK",
    "Refusal",
    "Repeats",
    "Sent",
    "_Cause",
    "_NoRedirect",
    "_OPENER",
    "_cut",
    "anchor",
    "https_post",
    "page_of",
)
# How often a page repeats and how many go out in a day.
_LIMITS = (
    "CAUSE_ENDS_AFTER",
    "PAGES_A_DAY",
    "PAGES_WARN_AT",
    "PAGE_AGAIN_FIRST",
    "PAGE_AGAIN_FIRST_FOR",
    "PAGE_AGAIN_LATER",
)
_ALARM = ("ALARM_FORMAT", "Alarm", "Kind", "_PREFIX", "_one_line")


@dataclass(frozen=True)
class PageRoute:
    """One way a page reaches the phone, what it is made of, and the drills that show it."""

    says: str
    # Each file under the package, and the parts of it that push the page.
    code: Mapping[str, tuple[str, ...]]
    unit: str
    # Each policy file of a role, and the statement of it, by its `Sid`.
    statements: tuple[tuple[str, str], ...]
    # The short names, in `core.DRILLS`, of the drills whose push takes this route.
    drills: tuple[str, ...]


PAGE_ROUTES: Mapping[str, PageRoute] = MappingProxyType(
    {
        "monitoring": PageRoute(
            says="monitoring's own push, once its claim under the run is written",
            code=MappingProxyType(
                {
                    "adapters/ntfy.py": (
                        *_PAGER,
                        "NtfyAlerts",
                        "PushRefused",
                        "SummedDayCount",
                        "monitoring_line",
                    ),
                    "core/alarms.py": _ALARM,
                    "monitoring/pages.py": (
                        "CLAIM_LIMIT",
                        "NOT_KEPT",
                        "PAGE_FORMAT",
                        "PageClaim",
                        "PageSent",
                        "Paged",
                        "Pages",
                        "Pushes",
                        "_CLAIM",
                        "_SENT",
                        "_later",
                        "_sent_of",
                        "_unsent",
                    ),
                    "runtime/entry.py": ("_pager", "_record", "monitoring_alerts"),
                    "runtime/forwarder.py": (
                        "FileDayCount",
                        "ForwarderState",
                        "_GROUP_READS",
                        "_OWNER_ONLY",
                        "_read_count",
                        "_write",
                    ),
                    "runtime/supervisor/deadline.py": _LIMITS,
                }
            ),
            unit="ithildin-monitoring@.service",
            statements=(
                ("monitoring", "CreateItsStagesBlobsAndPages"),
                ("vm", "ReadThePingAndPushAddresses"),
            ),
            drills=("stored-halt", "claim-wait-long"),
        ),
        "forwarder": PageRoute(
            says="the host's forwarder, which pushes each `ALARM` line of the other processes",
            code=MappingProxyType(
                {
                    "adapters/alerts.py": ("LogAlerts", "_checked"),
                    "adapters/ntfy.py": _PAGER,
                    "core/alarms.py": (*_ALARM, "AlarmUnread"),
                    "runtime/alarms.py": ("FORWARDER_UNREAD",),
                    "runtime/entry.py": (
                        "_beat",
                        "_forwarder_line",
                        "_pager",
                        "_record",
                        "forwarder_for",
                    ),
                    "runtime/forwarder.py": (
                        "BEAT_EVERY",
                        "Entry",
                        "FileDayCount",
                        "Forwarder",
                        "ForwarderState",
                        "JournalEnded",
                        "Journalctl",
                        "RUNTIME_UNIT",
                        "STUCK_AFTER",
                        "_GROUP_READS",
                        "_OWNER_ONLY",
                        "_read_count",
                        "_write",
                        "entry_of",
                        "runtime_component",
                    ),
                    "runtime/supervisor/deadline.py": _LIMITS,
                }
            ),
            unit="ithildin-forwarder.service",
            statements=(("vm", "ReadThePingAndPushAddresses"),),
            drills=("switch-cancel-late", "claim-wait-long"),
        ),
    }
)


def page_route_changes(route: PageRoute, drilled: Path, opening: Path) -> tuple[str, ...]:
    """Each part of `route` that differs between two checkouts, by name, in the route's order.

    `drilled` is the repository at the commit of the drill's release, and `opening` at the
    commit of the release the sample opens on. A part either lacks, or that cannot be read,
    counts as changed, because nothing then shows it is the same.
    """
    before, after = _parts(route, drilled, "shadow"), _parts(route, opening, "paper")
    return tuple(name for name in before if before[name] is None or before[name] != after[name])


def _parts(route: PageRoute, root: Path, environment: str) -> dict[str, str | None]:
    parts: dict[str, str | None] = {}
    for file, names in route.code.items():
        for name in names:
            parts[f"{name} in {file}"] = _code(root / _PACKAGE, file, name)
    parts[route.unit] = _read(root / _UNITS / route.unit)
    for policy, sid in route.statements:
        parts[f"the permission {sid} of {policy}"] = _statement(root, policy, sid, environment)
    return parts


def _code(package: Path, file: str, name: str) -> str | None:
    try:
        return json.dumps(_named(package, file, (name,)), sort_keys=True)
    except Halt:
        return None


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _statement(root: Path, policy: str, sid: str, environment: str) -> str | None:
    """The one statement `sid` of a role's policy, with the environment's name taken out."""
    text = _read(root / _POLICIES / environment / f"{policy}.json")
    try:
        body = json.loads(text) if text is not None else None
    except ValueError:
        body = None
    statements = body.get("Statement") if isinstance(body, dict) else None
    if not isinstance(statements, list):
        return None
    found = [one for one in statements if isinstance(one, dict) and one.get("Sid") == sid]
    if len(found) != 1:
        return None
    return re.sub(rf"\b{environment}\b", "<environment>", json.dumps(found[0], sort_keys=True))
