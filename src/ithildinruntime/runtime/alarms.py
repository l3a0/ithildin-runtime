"""Each kind of alarm the commands and the forwarder raise.

`core.alarms` says what a `Kind` carries. Each names the opening words of its
row in `docs/halts-and-drills.md`, which `tests/test_alarms.py` checks. The
receive loop's kinds are in `runtime/loop/alarms.py`, and the supervisor's in
`runtime/supervisor/alarms.py`, so neither package imports `runtime`.
"""

from __future__ import annotations

from ithildinruntime.core import Kind, pull_step
from ithildinruntime.core.broker_step import ON_SHADOW, READ_REASON, RESTS_ALONE

__all__ = [
    "EXECUTION_HALTED",
    "EXECUTION_SLOW_START",
    "FORWARDER_REFUSED",
    "FORWARDER_UNREAD",
    "PLAN_UNRUN",
    "SETTING",
    "SHIPPER_BEHIND",
    "SHIPPER_LOAD",
    "SHIPPER_SUPPRESSED",
    "STRATEGIES_UNKNOWN",
    "STRATEGY_UNLOADED",
]

_SUPERVISOR = "Alarms of the supervisor and the commands"
_CHANNEL = "Alarms of the alert channel"
_OPERATIONS = "Alarms on operations"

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

# A strategy bundle `core.read_bundle` refuses, or no answer on whether a deployment runs one,
# so no process knows what the account trades and none serves its kill switch.
STRATEGIES_UNKNOWN = Kind(
    "command.strategies-unknown",
    _SUPERVISOR,
    "No answer on what an account runs, or a strategy bundle that is refused",
    # `runtime.entry.STRATEGIES_UNKNOWN_ENTRY` names the entry, which a test holds equal.
    step=(
        f"{READ_REASON}. Then pull the kill switch at once with "
        f"{pull_step('<account>', 'strategies-unknown')}, because a process that started earlier "
        "may still send orders. The pull's output says whether anything served it. Where nothing "
        "did, check the account's orders and positions on the broker's own site, and cancel "
        f"there each order still open. {ON_SHADOW}"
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
        f"{pull_step('<account>', 'halted-start')} for each account `ithildin status` lists. "
        f"{RESTS_ALONE}. Then look each planned order up at the broker's site. {ON_SHADOW}"
    ),
)

# An execution start that took, or is still taking, so long to serve the kill switch that, after
# the longest restart delay, it passes 75% of a pull's deadline, which
# `runtime.restarts.slow_start` decides. It asks nothing at the phone, so its row holds the step.
EXECUTION_SLOW_START = Kind(
    "command.execution-slow-start",
    _SUPERVISOR,
    "An execution start that took too long to serve the kill switch",
)

# The forwarder's own. `adapters.ntfy` holds the alarm on the channel's load
FORWARDER_REFUSED = Kind(
    "forwarder.refused", _CHANNEL, "A page the push server refused during the run"
)
FORWARDER_UNREAD = Kind(
    "forwarder.unread", _CHANNEL, "A line of a runtime unit that the forwarder cannot read"
)

# The log shipper's, which host/ithildin_provision.py's `ship` writes as lines of this form,
# since the VM holds no copy of the package, and tests/test_shipper.py holds equal.
# Each names the shipper's own lines first, which say why it is behind and what it counted.
_SHIPPER_LINES = "journalctl -u ithildin-shipper.service"
SHIPPER_BEHIND = Kind(
    "shipper.behind",
    _OPERATIONS,
    "The log buffer's fill passes 75% of its bound, or a log line has waited an hour for the "
    "log store",
    first=_SHIPPER_LINES,
)
SHIPPER_LOAD = Kind(
    "shipper.load",
    _OPERATIONS,
    "The host's journal takes log lines at the rate where planning another log shipper starts",
    first=_SHIPPER_LINES,
)
SHIPPER_SUPPRESSED = Kind(
    "shipper.suppressed",
    _OPERATIONS,
    "The host's journal suppressed lines of a runtime unit",
    first=_SHIPPER_LINES,
)
