"""What each route to the phone is made of, which decides when a drill of it has to run again.

`core.PAGE_ROUTES` lists the code, the host's files and the permissions of each route, and
`ithildin sample open` compares those parts between the drill's release and the opening's. A
part left off the list would change with nobody drilling it, so these follow the code from
where each route starts and hold the list to what they reach.
"""

from __future__ import annotations

import ast
import json
import shutil
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import replace
from functools import cache
from pathlib import Path

import pytest

from ithildinruntime.core import DRILLS, PAGE_ROUTES, page_route_changes, page_routes
from ithildinruntime.runtime import units

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "ithildinruntime"

# Where each route's process builds its pager, and the class whose method sends the page.
STARTS = {
    "monitoring": (("runtime/entry.py", "monitoring_alerts"), ("monitoring/pages.py", "Pages")),
    "forwarder": (("runtime/entry.py", "forwarder_for"), ("adapters/alerts.py", "LogAlerts")),
}
# What the starts reach that is no part of the route, whole files first. Each is a type, a table
# of settings or the store's own format, which every process shares and its own tests hold.
SHARED = {
    "adapters/time_servers.py",
    "core/accounts.py",
    "core/broker_step.py",
    "core/codec.py",
    "core/halt.py",
    "core/names.py",
    "core/ports.py",
    "core/records.py",
    "core/runs.py",
    "core/sessions.py",
    "core/storage.py",
    "core/switch.py",
    "runtime/deployment.py",
    "runtime/settings.py",
}
# And by name, in files that hold parts of a route. The ping is another wire with a drill of its
# own, the run's record and the reasons a page gives are words, and `Clears` is a status line's.
APART = {
    "adapters/ntfy.py": {
        "PING_ANSWER_BYTES", "PingPost", "_NOT_RECORDED", "dead_man_ping", "https_ping",
    },
    "core/alarms.py": {"AlarmUnread", "Clears", "EXPLAIN", "STATUS"},
    "execution/runner.py": {"Runner", "_CONTAINER", "_INVOCATION", "_VM", "_missing"},
    "monitoring/alarms.py": {
        "CHECKPOINT_WRONG", "CLAIM_UNREAD", "DIFFERS_ENTRY", "JOURNAL_MOVED",
        "JOURNAL_MOVED_ENTRY", "PAPER_DIFFERS", "RELEASE_DIFFERS", "STEPS", "SWITCH_LATE",
        "SWITCH_UNREAD", "_CHECKPOINT_ROW", "_MONITORING", "_ORDERS", "_SAMPLES", "_STORAGE",
    },
    "monitoring/ping.py": {"unreadable"},
    "runtime/alarms.py": {"_CHANNEL"},
}  # fmt: skip


# What writes a process the address it pushes to, on the host, that is no part of the route.
HOST_APART = {
    "Aws", "INSTANCE", "Failed", "LAUNCH", "Machine", "NO_SETTINGS", "executions", "launch_word",
    "say",
}  # fmt: skip


@cache
def _module(file: str) -> tuple[Mapping[str, ast.AST], Mapping[str, tuple[str, str]]]:
    """What a file defines by name, and where each name it imports from the package lives."""
    defined: dict[str, ast.AST] = {}
    imported: dict[str, tuple[str, str]] = {}
    tree = ast.parse((PACKAGE / file).read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ClassDef | ast.FunctionDef):
            defined[node.name] = node
        elif isinstance(node, ast.TypeAlias):
            defined[node.name.id] = node
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            defined |= {one.id: node for one in targets if isinstance(one, ast.Name)}
        elif isinstance(node, ast.ImportFrom):
            parts = (node.module or "").split(".") if node.module else []
            if node.level:
                folder = file.split("/")[:-1]
                parts = [*folder[: len(folder) - node.level + 1], *parts]
            elif parts[0] == "ithildinruntime":
                parts = parts[1:]
            else:
                continue
            imported |= {a.asname or a.name: ("/".join(parts), a.name) for a in node.names}
    return defined, imported


def _found(module: str, name: str) -> tuple[str, str] | None:
    """The file that defines `name`, through each package that only passes it on."""
    for file in (f"{module}.py", f"{module}/__init__.py"):
        if not (PACKAGE / file).is_file():
            continue
        defined, imported = _module(file)
        if name in defined:
            return file, name
        if name in imported:
            return _found(*imported[name])
        if file.endswith("__init__.py") and module == "core":
            # `core` exports each of its modules' names by a star.
            for path in sorted((PACKAGE / module).glob("*.py")):
                if name in _module(f"{module}/{path.name}")[0]:
                    return f"{module}/{path.name}", name
    return None


def _reached(starts: Iterable[tuple[str, str]]) -> Iterator[tuple[str, str]]:
    seen: set[tuple[str, str]] = set()
    todo = list(starts)
    while todo:
        file, name = todo.pop()
        if (file, name) in seen:
            continue
        seen.add((file, name))
        yield file, name
        defined, imported = _module(file)
        for node in ast.walk(defined[name]):
            # An import inside a function would name code this walk does not follow.
            assert not isinstance(node, ast.Import | ast.ImportFrom), (file, name)
            if not isinstance(node, ast.Name):
                continue
            if node.id in defined:
                todo.append((file, node.id))
            elif node.id in imported:
                at = _found(*imported[node.id])
                assert at is not None, f"{file} imports {node.id}, and no file defines it"
                todo.append(at)


@pytest.mark.parametrize("route", PAGE_ROUTES)
def test_a_route_lists_the_code_its_page_passes_through_and_no_more(route: str) -> None:
    reached = {one for one in _reached(STARTS[route]) if one[0] not in SHARED}
    listed = {(file, name) for file, names in PAGE_ROUTES[route].code.items() for name in names}
    apart = {(file, name) for file, names in APART.items() for name in names}
    assert listed <= reached, f"the {route} route no longer runs {sorted(listed - reached)}"
    missed = reached - listed - apart
    assert not missed, f"the {route} route also runs {sorted(missed)}, which PAGE_ROUTES leaves out"


def test_every_name_kept_apart_is_still_reached() -> None:
    reached = {one for starts in STARTS.values() for one in _reached(starts)}
    assert {(f, n) for f, names in APART.items() for n in names} <= reached
    assert SHARED <= {file for file, _ in reached}
    # No file is both: a part of a route in a shared file would never be missed.
    assert not SHARED & {file for route in PAGE_ROUTES.values() for file in route.code}


@pytest.mark.parametrize("route", PAGE_ROUTES)
def test_a_route_names_drills_that_push_and_a_unit_of_the_release(route: str) -> None:
    made = PAGE_ROUTES[route]
    for drill in made.drills:
        assert DRILLS[drill].push
    # Paper runs the release's unit, which tests/test_host_units.py holds to shadow's text.
    assert made.files[0] in units.release_files()


def test_each_route_lists_its_files_and_permissions() -> None:
    settings = "systemd/ithildin-settings.service"
    assert {name: (one.files, one.statements) for name, one in PAGE_ROUTES.items()} == {
        "monitoring": (
            ("systemd/ithildin-monitoring@.service", settings),
            (("monitoring", "CreateItsStagesBlobsAndPages"), ("vm", "ReadThePingAndPushAddresses")),
        ),
        "forwarder": (
            (
                "systemd/ithildin-forwarder.service",
                settings,
                "journald.conf.d/ithildin.conf",
            ),
            (("vm", "ReadThePingAndPushAddresses"),),
        ),
    }
    # The files a release does not carry are the same for both environments.
    for file in {file for one in PAGE_ROUTES.values() for file in one.files}:
        if file not in units.release_files():
            shadow, paper = (ROOT / "host" / one / file for one in ("shadow", "paper"))
            assert shadow.read_bytes() == paper.read_bytes(), file


def test_the_code_that_writes_the_address_is_listed() -> None:
    held: dict[str, ast.AST] = {}
    for node in ast.parse((ROOT / page_routes._PROVISION).read_text(encoding="utf-8")).body:
        if isinstance(node, ast.ClassDef | ast.FunctionDef):
            held[node.name] = node
        elif isinstance(node, ast.Assign):
            held |= {one.id: node for one in node.targets if isinstance(one, ast.Name)}
    reached, todo = set(), ["write_settings"]
    while todo:
        name = todo.pop()
        if name in reached or name in HOST_APART:
            continue
        reached.add(name)
        for node in ast.walk(held[name]):
            if isinstance(node, ast.Name) and node.id in held:
                todo.append(node.id)
            # The one call it makes through `aws` is the read of the address.
            if isinstance(node, ast.Attribute) and ast.unparse(node.value) == "aws":
                reached.add(f"Aws.{node.attr}")
    assert reached == set(page_routes._ADDRESS)


def test_no_part_of_a_route_differs_from_paper_to_shadow_today() -> None:
    for route in PAGE_ROUTES.values():
        assert page_route_changes(route, ROOT, ROOT) == ()


def test_a_part_that_cannot_be_read_counts_as_changed(tmp_path: Path) -> None:
    route = replace(PAGE_ROUTES["forwarder"], code={"adapters/alerts.py": ("LogAlerts", "gone")})
    assert page_route_changes(route, ROOT, ROOT) == ("gone in adapters/alerts.py",)
    changed = page_route_changes(route, tmp_path, ROOT)
    # Two names, three files, the permission and what its policy refuses, and the host's code.
    assert len(changed) == 7 + len(page_routes._ADDRESS)
    assert page_route_changes(route, tmp_path, tmp_path) == changed


@pytest.mark.parametrize(
    "body",
    [b"{", b"[]", b'{"Statement": {}}', b'{"Statement": []}', "twice"],
)
def test_a_policy_that_holds_no_one_statement_counts_as_changed(body, tmp_path: Path) -> None:
    route = replace(PAGE_ROUTES["forwarder"], code={})
    for folder in ("host/shadow", "infra/modules/bootstrap/tests/policies"):
        shutil.copytree(ROOT / folder, tmp_path / folder)
    shutil.copy(ROOT / "host/ithildin_provision.py", tmp_path / "host")
    path = tmp_path / "infra/modules/bootstrap/tests/policies/paper/vm.json"
    if body == "twice":
        policy = json.loads(path.read_text(encoding="utf-8"))
        policy["Statement"] *= 2
        body = json.dumps(policy).encode()
    path.write_bytes(body)
    assert page_route_changes(route, ROOT, tmp_path) == (
        "the permission ReadThePingAndPushAddresses of vm",
        "what vm is refused",
    )
