"""One fixed script at a time on an environment's VM, through AWS Systems Manager.

`ithildin run unhalt` starts the supervisor and restarts the workers with it, since a unit is
started on the VM and nowhere else. The VM is the one its Auto Scaling group holds in service.

1. **Each script is sent once.** A send whose answer is lost may have run, so it is never sent
   again here, and the caller's scripts are safe to run twice.
2. **A script's output comes back whole**, so a caller's script prints only what a person may read.
3. **An error is named by its code alone**, never its message, which can name the AWS account.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from .clients import error_code

__all__ = ["HostShell", "HostUnreached"]

_DOCUMENT = "AWS-RunShellScript"
# How often an answer is asked for, in seconds, and how long past a script's own limit.
_EVERY, _PAST = 2, 30
# How long a script waits for a VM whose agent does not answer, in seconds. It is the least AWS
# takes, where AWS's own is an hour, since one that starts late would run with nobody watching.
_KEPT = 30
_WAITING = frozenset({"Pending", "InProgress", "Delayed", "Cancelling", "InvocationDoesNotExist"})


class HostUnreached(Exception):
    """The VM could not be named, or its answer to a script is not known."""


class HostShell:
    def __init__(
        self, groups: Any, ssm: Any, group: str, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        self._groups = groups
        self._ssm = ssm
        self._group = group
        self._sleep = sleep

    def run(self, script: str, limit: int) -> tuple[bool, str]:
        """Whether `script`, run as root for up to `limit` seconds, ended with 0, and its output."""
        vm = self._vm()
        sent = self._call(
            self._ssm.send_command,
            InstanceIds=[vm],
            DocumentName=_DOCUMENT,
            TimeoutSeconds=_KEPT,
            Parameters={"commands": [script], "executionTimeout": [str(limit)]},
        )
        command = sent["Command"]["CommandId"]
        status = "Pending"
        for _ in range((limit + _PAST) // _EVERY):
            self._sleep(_EVERY)
            try:
                answer = self._ssm.get_command_invocation(CommandId=command, InstanceId=vm)
            except Exception as error:  # noqa: BLE001 - a read is asked again until the limit
                status = error_code(error)
                continue
            status = str(answer["Status"])
            if status not in _WAITING:
                if status in ("Success", "Failed"):
                    return status == "Success", str(answer.get("StandardOutputContent", ""))
                raise HostUnreached(f"the script on the VM ended {status}")
        raise HostUnreached(f"the script on the VM gave no answer in time ({status})")

    def _vm(self) -> str:
        found = self._call(
            self._groups.describe_auto_scaling_groups, AutoScalingGroupNames=[self._group]
        )
        vms = [
            str(one["InstanceId"])
            for group in found["AutoScalingGroups"]
            for one in group["Instances"]
            if one["LifecycleState"] == "InService"
        ]
        if len(vms) != 1:
            raise HostUnreached(
                f"the group {self._group} holds {len(vms)} VMs in service, not one, as while a "
                "deploy replaces the VM"
            )
        return vms[0]

    def _call(self, method: Callable[..., Any], **given: Any) -> Any:
        try:
            return method(**given)
        except Exception as error:  # noqa: BLE001 - botocore's errors carry their code here
            raise HostUnreached(f"AWS answered {error_code(error)}") from None
