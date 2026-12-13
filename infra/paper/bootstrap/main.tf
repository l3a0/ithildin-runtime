# What paper's account needs before anything can apply or run there, from
# infra/modules/bootstrap: the OpenTofu state bucket, GitHub's OIDC provider, every role paper
# runs, the VM change role, the image build's role, Auto Scaling's and EC2 Image Builder's
# service-linked roles, the two permissions boundaries the session-ready check's roles must
# take, a budget alarm with the account's alarm topic, the promotion job's role and check,
# and the drift check's role, report and alarms with the state bucket's policy.
# The owner applies this from the laptop, through OrganizationAccountAccessRole, as shadow's.
# Paper differs from shadow in what its inputs below turn off, and in the one read they turn on.
#
# 1. No deploy role. Paper's pin is written only by the promotion job, whose role and check
#    the module makes here, because promote_from names shadow.
# 2. The apply role is no VM change credential. It passes no VM role, holds no managed policy
#    of VM grants, and carries the refusal of VM changes that every other role here carries
#    but the VM change role and the promotion check's route role, which may only send its
#    page. The VM change role, ithildin-paper-vm-change, changes paper's VM, from a job in the paper-vm
#    GitHub environment behind the owner's approval. Paper's account bakes its own VM image
#    from the same inputs as shadow's, so no principal of shadow's account can change what
#    paper's VM boots.
# 3. Execution holds no grant on the simulated broker's log, since paper trades through a
#    broker's paper account rather than the simulated broker shadow builds.
# 4. Monitoring reads no caps or release blob, since only shadow compares its decisions with
#    a replay.
# 5. Execution reads paper's broker key, /ithildin/paper/broker/key, by GetParameter on that
#    one ARN, and every other role refuses every read of the broker path, as shadow's do.

terraform {
  required_version = "~> 1.13"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }

  # The bucket arrives through `tofu init -backend-config=<file>`, so no tracked file
  # names it. The apply role may write only infra/paper's key, and this one stays the
  # owner's, and so does infra/paper/bucket's.
  backend "s3" {
    key          = "bootstrap/terraform.tfstate"
    region       = "us-east-1"
    encrypt      = true
    use_lockfile = true
  }
}

provider "aws" {
  region = "us-east-1"
}

data "aws_caller_identity" "current" {}

module "bootstrap" {
  source = "../../modules/bootstrap"

  # The names paper's row in runtime/deployment.py takes once paper runs.
  environment = "paper"
  account     = "paper1"

  state_bucket     = var.state_bucket
  budget_limit     = var.budget_limit
  apply_changes_vm = false
  simulated_broker = false
  replay_reads     = false
  broker_key_read  = true
  lake_bucket      = var.lake_bucket
  lake_prefix      = var.lake_prefix

  # The promotion job promotes shadow's release into paper, waiting for shadow's health only
  # while paper has a registered sample open.
  promote_from         = "shadow"
  promotion_workflow   = "promote.yml"
  push_destination_arn = var.push_destination_arn
}

# OpenTofu refuses an import block inside a module, so the three adoptions sit here.

# The owner creates the state bucket with one `aws s3api create-bucket`, and this adopts it,
# because the backend that holds this configuration's state must exist before the first
# `tofu init`.
import {
  for_each = var.adopt_existing ? toset([var.state_bucket]) : toset([])
  to       = module.bootstrap.aws_s3_bucket.state
  id       = each.value
}

# An account that already holds Auto Scaling's service-linked role adopts it. A new account
# does not, so the owner checks before the first apply.
import {
  for_each = var.adopt_autoscaling_role ? toset(["arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/aws-service-role/autoscaling.amazonaws.com/AWSServiceRoleForAutoScaling"]) : toset([])
  to       = module.bootstrap.aws_iam_service_linked_role.autoscaling
  id       = each.value
}

# An account that already holds EC2 Image Builder's service-linked role, from an image built
# by hand, adopts it. A new account does not, so the owner checks before the apply that adds it.
import {
  for_each = var.adopt_imagebuilder_role ? toset(["arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/aws-service-role/imagebuilder.amazonaws.com/AWSServiceRoleForImageBuilder"]) : toset([])
  to       = module.bootstrap.aws_iam_service_linked_role.imagebuilder
  id       = each.value
}

output "alarm_topic_arn" {
  description = "The paper account's one alarm topic, which the budget alarm publishes to and the owner subscribes an address to by hand."
  value       = module.bootstrap.alarm_topic_arn
}

output "apply_role_arn" {
  description = "The apply role's ARN, for the paper environment's apply role secret."
  value       = module.bootstrap.apply_role_arn
}

output "vm_change_role_arn" {
  description = "The VM change role's ARN, for the paper-vm environment's VM change role secret."
  value       = module.bootstrap.vm_change_role_arn
}

output "data_role_arn" {
  description = "The data worker's role, which marketlake's RUNTIME_READERS secret names for paper."
  value       = module.bootstrap.data_role_arn
}

output "schedule_boundary_arn" {
  description = "The boundary the session-ready check's schedule role must take, which infra/paper/session_ready.tf hands infra/modules/session_ready."
  value       = module.bootstrap.schedule_boundary_arn
}

output "route_boundary_arn" {
  description = "The boundary the session-ready check's route role must take, which infra/paper/session_ready.tf hands infra/modules/session_ready."
  value       = module.bootstrap.route_boundary_arn
}

output "promotion_role_arn" {
  description = "The promotion role's ARN, for the paper-promotion environment's AWS_PAPER_PROMOTION_ROLE_ARN secret and shadow's bucket's promotion_principal_arns."
  value       = module.bootstrap.promotion_role_arn
}

output "drift_role_arn" {
  description = "The drift check's role, for the paper-drift environment's AWS_PAPER_DRIFT_ROLE_ARN secret. infra/paper/bucket names the role by itself, in configuration_reader_arns."
  value       = module.bootstrap.drift_role_arn
}
