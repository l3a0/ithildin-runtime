# Each container's restart switch, docs/design.md's "Automatic restarts: the switch that turns
# healing off". The code declares each switch and writes it on once, and never its position:
# the owner, and the operator outside live once #481 gives it a principal, flips it in
# Parameter Store, so a flip is no drift and no apply changes it back. Every runtime role
# refuses a write under /ithildin/, by RefuseParameterWrites in roles.tf. The parameter's own
# history keeps each flip, naming who wrote it and when, and CloudTrail's event history
# records the call, as it records a Session Manager session on the VM.
locals {
  # The containers runtime/units.py's MOST names, which tests/test_shadow_bootstrap.py holds
  # equal. A capped container takes no restart unless its switch reads on, and execution
  # comes up halted on a restart with its switch off and on any start that cannot read it.
  restart_switches = ["supervisor", "data", "alpha", "cost", "risk", "portfolio", "execution", "monitoring", "forwarder"]

  # The host reads one container's switch at each of its starts, and the supervisor reads them
  # all for its heartbeat, each by name. Neither reads by path, which RefuseRecursiveParameterReads
  # refuses every role.
  read_restart_switches = {
    Sid      = "ReadTheRestartSwitches"
    Effect   = "Allow"
    Action   = ["ssm:GetParameters"]
    Resource = ["arn:aws:ssm:us-east-1:${local.account_id}:parameter/ithildin/${local.environment}/restart/*"]
  }
}

resource "aws_ssm_parameter" "restart" {
  for_each = toset(local.restart_switches)

  name        = "/ithildin/${local.environment}/restart/${each.key}"
  type        = "String"
  value       = "on"
  description = "Restart switch of ${each.key}: on lets systemd restart it, off refuses a restart. Flip with ithildin restart."

  lifecycle {
    # A flip is the owner's or the operator's, made outside the code, so no plan reads it.
    ignore_changes = [value, insecure_value, description]
  }
}
