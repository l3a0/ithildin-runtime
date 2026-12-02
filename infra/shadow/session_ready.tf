# Shadow's session-ready check, which pages a VM that is not ready by each weekday's due time.

data "aws_caller_identity" "current" {}

# The session-ready check, due each weekday at runtime/deployment.py's ready_schedule(), which
# tests/test_shadow_vm.py holds equal to these two values. Its two roles take the boundaries
# infra/shadow/bootstrap creates, and the supervisor's role there holds the grant the module's
# reporter_policy_json gives.
module "session_ready" {
  source = "../modules/session_ready"

  name_prefix          = "ithildin-shadow"
  environment          = "shadow"
  account              = "shadow1"
  deployment           = "shadow"
  due_expression       = "cron(30 9 ? * MON-FRI *)"
  due_timezone         = "America/New_York"
  push_destination_arn = var.push_destination_arn
  first_command        = "ithildin status"

  schedule_boundary_arn = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:policy/ithildin-shadow-session-ready-schedule-boundary"
  route_boundary_arn    = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:policy/ithildin-shadow-session-ready-route-boundary"
}
