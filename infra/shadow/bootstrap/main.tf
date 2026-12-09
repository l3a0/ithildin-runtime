# What shadow's account needs before a merge can apply or deploy to it, from
# infra/modules/bootstrap: the OpenTofu state bucket, GitHub's OIDC provider, every role shadow
# runs, the role its VM image's build runs under, Auto Scaling's and EC2 Image Builder's
# service-linked roles, the two permissions boundaries the session-ready check's roles must
# take, a budget alarm with the account's alarm topic, and the drift check's role, report and
# alarms with the state bucket's policy.
# The owner applies this from the laptop, through OrganizationAccountAccessRole, because the
# roles it creates cannot apply it. docs/what-a-person-runs.md's "Set up the shadow
# environment" carries the steps, and infra/modules/bootstrap/roles.tf says where each grant
# comes from. moved.tf carries each resource this configuration once held to its address in
# the module.

terraform {
  required_version = "~> 1.13"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }

  # The bucket arrives through `tofu init -backend-config=<file>`, so no tracked file
  # names it. The apply role may write only infra/shadow's key, and this one stays the
  # owner's, and so does infra/shadow/bucket's.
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

  # runtime/deployment.py's row for shadow names these.
  environment = "shadow"
  account     = "shadow1"

  state_bucket     = var.state_bucket
  budget_limit     = var.budget_limit
  deploy_workflow  = var.deploy_workflow
  apply_changes_vm = true
  simulated_broker = true
  replay_reads     = true
  broker_key_read  = false
  lake_bucket      = var.lake_bucket
  lake_prefix      = var.lake_prefix

  # The drift check pages through shadow's push topic.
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

# An account that already holds Auto Scaling's service-linked role, from a group made by
# hand, adopts it.
import {
  for_each = var.adopt_autoscaling_role ? toset(["arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/aws-service-role/autoscaling.amazonaws.com/AWSServiceRoleForAutoScaling"]) : toset([])
  to       = module.bootstrap.aws_iam_service_linked_role.autoscaling
  id       = each.value
}

# An account that already holds EC2 Image Builder's service-linked role, from an image built
# by hand, adopts it.
import {
  for_each = var.adopt_imagebuilder_role ? toset(["arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/aws-service-role/imagebuilder.amazonaws.com/AWSServiceRoleForImageBuilder"]) : toset([])
  to       = module.bootstrap.aws_iam_service_linked_role.imagebuilder
  id       = each.value
}

output "alarm_topic_arn" {
  description = "The shadow account's one alarm topic, which the budget alarm publishes to and the owner subscribes an address to by hand."
  value       = module.bootstrap.alarm_topic_arn
}

output "apply_role_arn" {
  description = "The apply role's ARN, for the shadow environment's AWS_SHADOW_APPLY_ROLE_ARN secret."
  value       = module.bootstrap.apply_role_arn
}

output "deploy_role_arn" {
  description = "The deploy role's ARN, for the shadow environment's AWS_SHADOW_DEPLOY_ROLE_ARN secret."
  value       = module.bootstrap.deploy_role_arn
}

output "data_role_arn" {
  description = "The data worker's role, which marketlake's RUNTIME_READERS secret and live.tfvars name for shadow."
  value       = module.bootstrap.data_role_arn
}

output "schedule_boundary_arn" {
  description = "The boundary the session-ready check's schedule role must take, which #323 hands infra/modules/session_ready."
  value       = module.bootstrap.schedule_boundary_arn
}

output "route_boundary_arn" {
  description = "The boundary the session-ready check's route role must take, which #323 hands infra/modules/session_ready."
  value       = module.bootstrap.route_boundary_arn
}

output "drift_role_arn" {
  description = "The drift check's role, for the shadow-drift environment's AWS_SHADOW_DRIFT_ROLE_ARN secret. infra/shadow/bucket names the role by itself, in configuration_reader_arns."
  value       = module.bootstrap.drift_role_arn
}
