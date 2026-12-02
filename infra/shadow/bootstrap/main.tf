# What shadow's account needs before a merge can apply or deploy to it: the OpenTofu state
# bucket, GitHub's OIDC provider, every role shadow runs, Auto Scaling's service-linked role,
# the two permissions boundaries the session-ready check's roles must take, and a budget
# alarm with the account's alarm topic.
# The owner applies this from the laptop, through OrganizationAccountAccessRole, because the
# roles it creates cannot apply it. Every role but the session-ready check's two lives here,
# so a change to any role's grant waits for that apply. docs/what-a-person-runs.md's "Set up
# the shadow environment" carries the steps, and roles.tf says where each grant comes from.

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

locals {
  account_id = data.aws_caller_identity.current.account_id

  # One provider per issuer in an account, so this ARN is fixed once the account is.
  github_oidc_provider_arn = "arn:aws:iam::${local.account_id}:oidc-provider/token.actions.githubusercontent.com"

  # runtime/deployment.py's row for shadow names these, and infra/shadow and
  # infra/shadow/bucket use the same.
  environment  = "shadow"
  deployment   = "shadow"
  bucket_name  = "ithildin-runtime-shadow"
  queue_prefix = "ithildin-shadow"
}

# -- the state bucket ---------------------------------------------------------------

# The owner creates the bucket with one `aws s3api create-bucket`, and this adopts it,
# because the backend that holds this configuration's state must exist before the first
# `tofu init`. A new bucket comes encrypted with S3's managed key and with public access
# blocked, but not versioned.
import {
  for_each = var.adopt_existing ? toset([var.state_bucket]) : toset([])
  to       = aws_s3_bucket.state
  id       = each.value
}

resource "aws_s3_bucket" "state" {
  bucket = var.state_bucket

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_versioning" "state" {
  bucket = aws_s3_bucket.state.id

  versioning_configuration {
    status = "Enabled"
  }
}

# -- GitHub's OIDC provider ---------------------------------------------------------

resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

# -- the budget alarm ---------------------------------------------------------------

# AWS Budgets charges nothing for an account's first two budgets. It publishes to the
# shadow account's one alarm topic, and the owner subscribes an address to the topic by
# hand and confirms it, as docs/what-a-person-runs.md's "Confirm an alarm email
# subscription" says. So the address enters no tracked file and no OpenTofu state.
resource "aws_sns_topic" "alarms" {
  name = "ithildin-shadow-alarms"
}

resource "aws_sns_topic_policy" "alarms" {
  arn = aws_sns_topic.alarms.arn

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "AdmitOnlyThisAccountsBudgets"
      Effect    = "Allow"
      Principal = { Service = "budgets.amazonaws.com" }
      Action    = "SNS:Publish"
      Resource  = aws_sns_topic.alarms.arn
      Condition = { StringEquals = { "aws:SourceAccount" = local.account_id } }
    }]
  })
}

resource "aws_budgets_budget" "monthly" {
  name         = "ithildin-shadow-monthly"
  budget_type  = "COST"
  limit_amount = var.budget_limit
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  # The budget counts usage before AWS credits. By default AWS Budgets subtracts credits,
  # so an account holding credits would read a spend of zero until they ran out, and the
  # alarm could not fire.
  cost_types {
    include_credit = false
  }

  notification {
    comparison_operator       = "GREATER_THAN"
    threshold                 = 100
    threshold_type            = "PERCENTAGE"
    notification_type         = "ACTUAL"
    subscriber_sns_topic_arns = [aws_sns_topic.alarms.arn]
  }

  depends_on = [aws_sns_topic_policy.alarms]
}

output "alarm_topic_arn" {
  description = "The shadow account's one alarm topic, which the budget alarm publishes to and the owner subscribes an address to by hand."
  value       = aws_sns_topic.alarms.arn
}
