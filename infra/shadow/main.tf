# What a merge to main applies in shadow's account: the queues and rules that
# infra/shadow/routes.json lists. .github/workflows/infra.yml applies this after each merge
# to main that changes infra/ or that workflow, and on a manual dispatch from main, in the
# `shadow` GitHub environment, with the apply role infra/shadow/bootstrap creates. It also
# holds shadow's VM, in vm.tf, and the session-ready check, below.
#
# Shadow's bucket is not here. Its settings are the owner's alone, so it sits in
# infra/shadow/bucket, which the owner applies from the laptop, as 07-deployment.md's
# "Environment rule 10: how an environment's infrastructure is applied" says. On shadow,
# paper and live no apply removes a rule, as design.md's "Rules only grow, and a release
# checks them" says, so the generator keeps every rule routes.json already holds when a
# release drops its route. infra.yml's shadow apply job refuses a plan that removes or
# disables a queue, rule, target or queue policy at any address. The apply role is refused
# deleting a queue, a rule or a target, while only the guard stops a queue policy's removal
# or a disable through PutRule.
# docs/what-a-person-runs.md's "Set up the shadow environment" carries the owner's steps.

terraform {
  required_version = "~> 1.13"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }

  # The bucket arrives through `tofu init -backend-config=<file>`, so no tracked file
  # names it. The apply role may write only this key and its lock file.
  backend "s3" {
    key          = "shadow/terraform.tfstate"
    region       = "us-east-1"
    encrypt      = true
    use_lockfile = true
  }
}

provider "aws" {
  region = "us-east-1"
}

locals {
  # tests/support/shadow_routes_file.py writes this file from the shadow deployment's stage
  # table, and tests/test_shadow_routes.py fails when the committed copy differs.
  routes_file = jsondecode(file("${path.module}/routes.json"))
}

module "routes" {
  source = "../modules/routes"

  # runtime/deployment.py's queue_prefix and bucket for shadow, which
  # tests/test_shadow_routes.py holds equal to these two lines.
  name_prefix = "ithildin-shadow"
  bucket      = "ithildin-runtime-shadow"

  queues = local.routes_file.queues
  rules  = local.routes_file.rules

  # A message keeps for a day, so a hint left over a night is gone by the next session
  # and none from Friday reaches Monday's. A dead-letter queue keeps one for SQS's
  # longest, 14 days, so a dead letter outlasts a weekend and the alarm on its depth that
  # #11 holds.
  message_retention_seconds     = 86400
  dead_letter_retention_seconds = 1209600
}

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

output "queues" {
  description = "Each reader's queue and dead-letter queue name, by reader."
  value       = module.routes.queues
}
