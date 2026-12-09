"""Who may wait on the clock, so a stop never ends a handler that has written anything.

`Clock.wait_until` raises `Stopped` on a stop, and the loop then stores nothing
for the decision, as docs/design.md's `### How a component learns of a change`
says in item 7. A handler that had already written, such as a send stage
between two orders, would be cut off there. So a stage may wait on the clock
only before it writes, with two exceptions in the send stage: its wait on a
live runner's claim, and a takeover's wait on the account's lease another
handler holds. Each sends nothing and has written only what a rerun repeats
safely. Each module that waits is listed here, where a change that adds one
meets the rule in review. The list names modules and not
the order of their calls, so each listed stage's own tests hold that it waits
first.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parent.parent / "src" / "ithildinruntime"

# Each name, and the modules under `src/ithildinruntime` that may use it.
MAY_USE = {
    # Data, recover and send each wait for the decision time before they read or write anything,
    # and the read after the close waits for the session's close the same way. A standby in
    # `core.stand_by`, which data and the read after the close call, waits while another call's
    # claim stands, having written nothing, and a test below holds that no other code there waits.
    "wait_until": {
        "core/stages.py",
        "data/stage.py",
        "execution/close.py",
        "execution/recover.py",
        "execution/send.py",
    },
    # The wall clock waits on it, and so do the send stage's wait on a live runner's claim and a
    # takeover's wait on the account's lease. Neither wait sends anything, and before it each has
    # written only the answers the journal was owed and a loss stop's firing, which a rerun finds
    # stored and does not repeat. The loop's `_Progress` defines it.
    "wait_for_stop": {"adapters/clocks.py", "execution/send.py"},
    # `core` exports it, the wall clock and the send stage's two waits raise it, and the loop
    # catches it, as does execution's start, which runs a takeover in its own thread and stops
    # its pass on it.
    "Stopped": {
        "adapters/clocks.py",
        "core/__init__.py",
        "core/halt.py",
        "execution/send.py",
        "execution/start.py",
        "runtime/loop/receive.py",
    },
    # #237 item 4: only the kill switch's pass ends with a wait, and only at a take that found
    # the account's lease held. `core` exports it and the loop catches it.
    "Waiting": {
        "core/__init__.py",
        "core/halt.py",
        "execution/switch.py",
        "runtime/loop/receive.py",
    },
}


def uses(tree: ast.AST) -> set[str]:
    """The names in `MAY_USE` a module reads, as a name, an attribute or a string.

    An import is not a use, and neither is a string that only mentions a name,
    such as a docstring. A string that is exactly a name is one, as `getattr`
    takes it.
    """
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.add(node.value)
        elif isinstance(node, ast.alias) and node.asname:
            found.add(node.name)
    return found & set(MAY_USE)


def test_only_the_listed_modules_wait_on_the_clock_or_end_on_a_stop() -> None:
    found: dict[str, set[str]] = {name: set() for name in MAY_USE}
    for path in sorted(SOURCE.rglob("*.py")):
        module = path.relative_to(SOURCE).as_posix()
        for name in uses(ast.parse(path.read_text(encoding="utf-8"))):
            found[name].add(module)
    assert found == MAY_USE


@pytest.mark.parametrize(
    "source",
    [
        "clock.wait_until(at, report)",
        "wait = self._clock.wait_until",
        "getattr(clock, 'wait_until')(at, report)",
        "report.wait_for_stop(1.0)",
        "raise Stopped('now')",
        "from ithildinruntime.core import Stopped as Ended",
        "raise Waiting('held', key='leases/accounts/a.json')",
    ],
)
def test_each_way_to_use_a_name_is_found(source: str) -> None:
    assert uses(ast.parse(source))


def test_a_mention_is_not_a_use() -> None:
    assert not uses(ast.parse('"""It calls `wait_until`."""\nfrom core import Stopped\n'))


def _counted(tree: ast.AST, names: set[str], module: ast.AST | None = None) -> int:
    """How many times `tree` reads any of `names`, or a name `module` imports one of them as."""
    renamed = {
        node.asname
        for node in ast.walk(module or tree)
        if isinstance(node, ast.alias) and node.name in names and node.asname
    }
    names = names | renamed
    count = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in names:
            count += 1
        elif isinstance(node, ast.Attribute) and node.attr in names:
            count += 1
        elif isinstance(node, ast.Constant) and node.value in names:
            count += 1
    return count


def test_a_count_takes_in_a_name_imported_under_another_name() -> None:
    module = ast.parse(
        "from core import Stopped as Ended\nfrom x import wait_until as w\n\n"
        "def f():\n    w()\n    raise Ended('now')\n"
    )
    body = next(node for node in ast.walk(module) if isinstance(node, ast.FunctionDef))
    assert _counted(body, {"Stopped"}, module) == 1
    assert _counted(body, {"Stopped"}) == 0


@pytest.mark.parametrize("wait", ["_wait_on", "take_over"])
def test_the_send_stage_ends_on_a_stop_only_inside_its_two_waits(wait: str) -> None:
    """The exceptions are the two waits alone, so a stop never falls between two orders.

    `_wait_on` waits on a live runner's claim, and `take_over` on the account's
    lease before its takeover acts.
    """
    tree = ast.parse((SOURCE / "execution" / "send.py").read_text())
    names = {"wait_for_stop", "Stopped"}
    waits = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name in ("_wait_on", "take_over")
    }
    assert _counted(waits[wait], names, tree) >= 2
    assert _counted(tree, names) == sum(_counted(node, names, tree) for node in waits.values())


def test_core_stages_waits_on_the_clock_only_inside_stand_by() -> None:
    """`core/stages.py` also holds `StageDecision`, which writes, so it waits in `stand_by` alone.

    A standby waits while another call's claim stands, having written nothing.
    The holder of a later claim waits only until `start`, which has passed.
    """
    tree = ast.parse((SOURCE / "core" / "stages.py").read_text())
    names = {"wait_until"}
    (standby,) = (
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "stand_by"
    )
    assert _counted(standby, names, tree) >= 1
    assert _counted(tree, names) == _counted(standby, names, tree)
