# What a merge to main applies in paper's account: the queues and rules that
# infra/paper/routes.json lists. .github/workflows/infra.yml applies this after each merge
# to main that changes infra/ or that workflow, and on a manual dispatch from main, in the
# `paper` GitHub environment, with the apply role infra/paper/bootstrap creates. It also
# holds paper's session-ready check, in session_ready.tf. Paper's VM is not here: it sits in
# infra/paper/vm, which a VM change role applies behind the owner's approval.
#
# Paper's bucket is not here. Its settings are the owner's alone, so it sits in
# infra/paper/bucket, which the owner applies from the laptop, as 07-deployment.md's
# "Environment rule 10: how an environment's infrastructure is applied" says. On shadow,
# paper and live no apply removes a rule, as design.md's "Rules only grow, and a release
# checks them" says, so the generator keeps every rule routes.json already holds when a
# release drops its route. infra.yml's paper apply job refuses a plan that removes or
# disables a queue, rule, target or queue policy at any address. The apply role is refused
# deleting a queue, a rule or a target, while only the guard stops a queue policy's removal
# or a disable through PutRule.
# docs/what-a-person-runs.md's "Set up the paper environment" carries the owner's steps.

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
    key          = "paper/terraform.tfstate"
    region       = "us-east-1"
    encrypt      = true
    use_lockfile = true
  }
}

provider "aws" {
  region = "us-east-1"
}

locals {
  # tests/support/environment_routes_file.py writes this file from the paper deployment's
  # stage table, and tests/test_environment_routes.py fails when the committed copy differs.
  routes_file = jsondecode(file("${path.module}/routes.json"))
}

module "routes" {
  source = "../modules/routes"

  # runtime/deployment.py's queue_prefix and bucket for paper, which
  # tests/test_environment_routes.py holds equal to these two lines.
  name_prefix = "ithildin-paper"
  bucket      = "ithildin-runtime-paper"

  queues = local.routes_file.queues
  rules  = local.routes_file.rules

  # Shadow's retention, for shadow's reasons: a hint left over a night is gone by the next
  # session, and a dead letter outlasts a weekend.
  message_retention_seconds     = 86400
  dead_letter_retention_seconds = 1209600
}

output "queues" {
  description = "Each reader's queue and dead-letter queue name, by reader."
  value       = module.routes.queues
}
