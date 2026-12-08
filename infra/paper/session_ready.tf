# Paper's session-ready check, which pages a VM that is not ready by each weekday's due time.
# It pages each weekday while paper's VM group keeps no VM, as it does until the first
# promotion writes paper's pin, #574.

data "aws_caller_identity" "current" {}

# The session-ready check, due each weekday at runtime/deployment.py's ready_schedule(), which
# takes no environment, so paper's check is due when shadow's is. tests/test_paper_start.py
# holds these two values equal to it. Its two roles take the boundaries infra/paper/bootstrap
# creates, and the supervisor's role there holds the grant the module's reporter_policy_json
# gives.
module "session_ready" {
  source = "../modules/session_ready"

  name_prefix          = "ithildin-paper"
  environment          = "paper"
  account              = "paper1"
  deployment           = "paper"
  due_expression       = "cron(30 9 ? * MON-FRI *)"
  due_timezone         = "America/New_York"
  push_destination_arn = var.push_destination_arn
  first_command        = "ithildin status"

  schedule_boundary_arn = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:policy/ithildin-paper-session-ready-schedule-boundary"
  route_boundary_arn    = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:policy/ithildin-paper-session-ready-route-boundary"
}
