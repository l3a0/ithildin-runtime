"""Paper's VM group and its session-ready check.

`infra/paper/vm/vm.tf` keeps no VM until the first promotion writes paper's pin, #574, and one
VM after it, and `infra/paper/session_ready.tf` pages where no VM is ready by the due time. The plan-mode tests under `infra/paper/` check each configuration's
resources. These hold what the configurations repeat from elsewhere to its source: the due
time from the release, the capacity from the module test's pin, and the workflow's secret.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from ithildinruntime.core import ACCOUNTS
from ithildinruntime.runtime.deployment import ENVIRONMENTS, ready_schedule

ROOT = Path(__file__).resolve().parents[1]
PAPER = ROOT / "infra" / "paper"
READY = (PAPER / "session_ready.tf").read_text()
VM = (PAPER / "vm" / "vm.tf").read_text()
VM_TEST = (PAPER / "vm" / "tests" / "paper_vm.tftest.hcl").read_text()
WORKFLOW = yaml.safe_load((ROOT / ".github" / "workflows" / "infra.yml").read_text())
JOB = WORKFLOW["jobs"]["apply-paper"]


def setting(name: str) -> str:
    """The value paper's call of the session-ready module gives one input."""
    found = re.findall(rf'^\s*{name}\s*=\s*"([^"\n]*)"\s*$', READY, re.MULTILINE)
    assert len(found) == 1, f"paper's session-ready call sets {name} {len(found)} times, not once"
    return found[0]


def step(name: str) -> dict:
    (found,) = [s for s in JOB["steps"] if s.get("name") == name]
    return found


def test_the_session_ready_check_is_due_when_the_release_says() -> None:
    expression, zone = ready_schedule()
    assert setting("due_expression") == expression
    assert setting("due_timezone") == zone
    assert setting("first_command") == "ithildin status"


def test_the_session_ready_check_reads_papers_own_supervisor() -> None:
    # The module names its alarm, its roles and its metric's one dimension from these, and
    # infra/modules/bootstrap/roles.tf grants paper's apply role exactly those names.
    paper = ENVIRONMENTS["paper"]
    account = ACCOUNTS["paper1"]
    assert setting("name_prefix") == paper.queue_prefix == "ithildin-paper"
    assert setting("environment") == paper.name == account.environment
    assert setting("account") == account.name
    assert setting("deployment") == paper.deployment.name == account.deployment
    for role in ("schedule", "route"):
        assert f":policy/ithildin-paper-session-ready-{role}-boundary" in READY


def test_papers_group_keeps_the_capacity_its_module_test_pins() -> None:
    # 0 until the first promotion writes paper's pin, #574, and 1 once it has.
    (capacity,) = re.findall(r"^\s*vm_capacity\s*=\s*(\d+)\s*$", VM, re.MULTILINE)
    assert capacity == "0"
    assert re.findall(r"^\s*capacity\s*=\s*(\S+)\s*$", VM, re.MULTILINE) == ["local.vm_capacity"]
    pinned = r"^\s*condition\s*=\s*output\.vm\.capacity\s*==\s*(\d+)\s*$"
    assert re.findall(pinned, VM_TEST, re.MULTILINE) == [capacity]


def test_the_paper_apply_refuses_an_empty_push_destination_and_passes_it() -> None:
    secret = "${{ secrets.PAPER_PUSH_DESTINATION_ARN }}"
    refuse = step("Refuse an empty secret")
    assert refuse["env"]["PAPER_PUSH_DESTINATION_ARN"] == secret
    assert re.search(r"for name in [^;]*\bPAPER_PUSH_DESTINATION_ARN\b[^;]*; do", refuse["run"])
    plan = step("Plan")
    assert plan["env"] == {"TF_VAR_push_destination_arn": secret}
