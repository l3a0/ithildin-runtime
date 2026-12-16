"""`ithildin restart off` and `ithildin restart on`: flip a container's restart switch.

docs/design.md's `#### Automatic restarts: the switch that turns healing off`
says what the switch does, and docs/what-a-person-runs.md's `#### Turn a
container's restarts off` when to flip it.

1. **Where it writes.** The switch is the parameter
   `/ithildin/<environment>/restart/<component>`, which the bootstrap declares
   and writes on. The command writes `on` or `off` over it, with a description
   that names the reason, and refuses where the parameter is absent, because the
   bootstrap's apply writes it, and a switch the command created would stop that
   apply. So the command never creates one.
2. **What records the flip.** Parameter Store keeps each version with the time
   and the ARN of who wrote it, and its description, which `aws ssm
   get-parameter-history` lists. CloudTrail's event history records the call too.
   The store keeps the newest 100 versions and drops the oldest on the next
   write, and CloudTrail's event history keeps 90 days, so a flip older than
   both is gone, as docs/design.md names.
3. **What turning it on says.** It restarts nothing. A unit that stayed down
   while the switch was off waits for the next session's start or the owner's
   restart by hand on the VM, and the description says so, naming the component.
4. **Its session.** The account's role is assumed under `policy`, which allows
   only reading and writing the environment's restart switches, so a fault in
   the tool cannot reach the broker key or any other parameter. Only the owner's
   role writes one today, since every runtime role refuses it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from ithildinruntime.adapters import error_code
from ithildinruntime.core import Account

from .release_check import Refused, Unreachable

__all__ = ["COMPONENTS", "policy", "restart_off", "restart_on", "switch_name"]

# The containers whose restarts a switch governs, runtime/units.py's MOST, which
# tests/test_ithildin_restarts.py holds equal, since this package may not import it.
COMPONENTS = (
    "supervisor",
    "data",
    "alpha",
    "cost",
    "risk",
    "portfolio",
    "execution",
    "monitoring",
    "forwarder",
)
_READ, _WRITE = "ssm:GetParameter", "ssm:PutParameter"
# Parameter Store's longest description.
_LONGEST = 1024


def switch_name(place: Account, component: str) -> str:
    return f"/ithildin/{place.environment}/restart/{component}"


def policy(place: Account) -> str:
    """The session policy: read and write the environment's restart switches, and nothing else."""
    named = [f"arn:aws:ssm:{place.region}:*:parameter/ithildin/{place.environment}/restart/*"]
    allow = {"Effect": "Allow", "Action": [_READ, _WRITE], "Resource": named}
    others = {"Effect": "Deny", "NotAction": [_READ, _WRITE], "Resource": "*"}
    elsewhere = {"Effect": "Deny", "Action": [_READ, _WRITE], "NotResource": named}
    return json.dumps({"Version": "2012-10-17", "Statement": [allow, others, elsewhere]})


def restart_off(
    ssm: Any, place: Account, component: str, reason: str, say: Callable[[str], None]
) -> None:
    _flip(ssm, place, component, "off", f"off: {reason}", say)
    say(
        f"{place.environment}: the restart switch of {component} is off. A crash of it now takes "
        "no restart, which for a component the order path depends on halts trading once no "
        "instance of it runs, and "
        "execution restarts halted. The next session's start still starts it"
    )


def restart_on(
    ssm: Any, place: Account, component: str, reason: str, say: Callable[[str], None]
) -> None:
    waits = (
        f"Turning it on restarts nothing: a unit of {component} that stayed down while it was "
        "off waits for the next session's start or the owner's restart by hand on the VM. "
        "Execution never stays down: it restarts halted until the owner runs `systemctl "
        "reset-failed` and then `systemctl restart` on its unit"
    )
    _flip(ssm, place, component, "on", f"on: {reason}. {waits}", say)
    say(f"{place.environment}: the restart switch of {component} is on. {waits}")


def _flip(
    ssm: Any,
    place: Account,
    component: str,
    position: str,
    description: str,
    say: Callable[[str], None],
) -> None:
    if component not in COMPONENTS:
        raise Refused(
            f"{component} is no container with a restart switch. Name one of "
            f"{', '.join(COMPONENTS)}"
        )
    name = switch_name(place, component)
    code = _call(ssm.get_parameter, name, Name=name)
    if code == "ParameterNotFound":
        raise Refused(
            f"{name} is absent, so {component} takes no restart and execution comes up halted. "
            "The environment's bootstrap writes it on, so ask the owner to apply it, as "
            "docs/what-a-person-runs.md's `#### Turn a container's restarts off` says"
        )
    said = description if len(description) <= _LONGEST else description[: _LONGEST - 1] + "…"
    _call(
        ssm.put_parameter,
        name,
        Name=name,
        Value=position,
        Type="String",
        Overwrite=True,
        Description=said,
    )


def _call(method: Callable[..., object], name: str, **given: object) -> str | None:
    """Make one call, and return `ParameterNotFound` where that is its answer, or raise.

    A refusal is `Refused`, and any other fault `Unreachable`, each naming the error's
    code alone, never its message, which can name the account.
    """
    try:
        method(**given)
    except Exception as error:  # noqa: BLE001 - botocore's errors carry their code here
        code = error_code(error)
        if code == "ParameterNotFound":
            return code
        if code in ("AccessDeniedException", "AccessDenied", "ParameterMaxVersionLimitExceeded"):
            limit = (
                (
                    " The oldest of its 100 versions carries a label, which Parameter Store"
                    " will not drop, so move the label to a newer version first"
                )
                if code == "ParameterMaxVersionLimitExceeded"
                else ""
            )
            raise Refused(f"{name}: {code}.{limit}") from None
        raise Unreachable(f"{name}: {code}") from None
    return None
