"""Each kind of alarm the commands and the forwarder raise.

`core.alarms` says what a `Kind` carries. Each names the opening words of its
row in `docs/halts-and-drills.md`, which `tests/test_alarms.py` checks. The
receive loop's kinds are in `runtime/loop/alarms.py`, and the supervisor's in
`runtime/supervisor/alarms.py`, so neither package imports `runtime`.
"""

from __future__ import annotations

from ithildinruntime.core import Kind, pull_step
from ithildinruntime.core.broker_step import ON_SHADOW, READ_REASON

__all__ = [
    "EXECUTION_HALTED",
    "FORWARDER_UNREAD",
    "PLAN_UNRUN",
    "SETTING",
    "STRATEGY_UNLOADED",
]

_SUPERVISOR = "Alarms of the supervisor and the commands"
_CHANNEL = "Alarms of the alert channel"

# The commands'
PLAN_UNRUN = Kind("command.plan-unrun", _SUPERVISOR, "A worker's plan it cannot run")
SETTING = Kind(
    "command.setting",
    _SUPERVISOR,
    "A setting, a credential file or a pin file a command cannot use",
)
# A deployment's strategy file that `core.load_strategies` refuses, so no stage table builds.
STRATEGY_UNLOADED = Kind(
    "command.strategy-unloaded",
    _SUPERVISOR,
    "A strategy file that does not load",
    # `runtime.entry.STRATEGY_UNLOADED_ENTRY` names the entry, which a test holds equal.
    step=(
        f"{READ_REASON}. Where it says workers run on with no supervisor, pull the kill switch "
        f"at once with {pull_step('<account>', 'strategy-unloaded')}"
    ),
)

# An execution instance that comes up halted past its restarts in a session, which
# `runtime.restarts.start_halt` decides.
EXECUTION_HALTED = Kind(
    "command.execution-halted",
    _SUPERVISOR,
    "An execution instance that came up halted past its restarts",
    # `runtime.restarts.HALTED_ENTRY` names the entry, which a test holds equal.
    step=(
        "Where no instance trades and a leg may rest unhedged, first pull the kill switch at "
        "once with "
        f"{pull_step('<account>', 'halted-start')} for each account `ithildin status` lists, "
        f"then look each planned order up at the broker's site. {ON_SHADOW}"
    ),
)

# The forwarder's own. `adapters.ntfy` holds the alarm on the channel's load
FORWARDER_UNREAD = Kind(
    "forwarder.unread", _CHANNEL, "A line of a runtime unit that starts `ALARM` and is not an alarm"
)
