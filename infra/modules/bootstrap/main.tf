# What a runtime environment's account needs before a merge can apply or deploy to it: the
# OpenTofu state bucket, GitHub's OIDC provider, every role the environment runs, the VM
# change role where its apply role does not change the VM, the role its VM image's build runs
# under, Auto Scaling's and EC2 Image Builder's service-linked roles, the two permissions
# boundaries the session-ready check's roles must take, a budget alarm with the account's
# alarm topic, the drift check's role, report and alarms with the state bucket's policy, and,
# where another environment promotes into this one, the promotion job's role and the
# promotion check.
# infra/shadow/bootstrap and infra/paper/bootstrap each call this once, in that environment's
# own account. The owner applies each from the laptop, through OrganizationAccountAccessRole,
# because the roles it creates cannot apply it. So a change to any role's grant waits for that
# apply, on every environment. docs/what-a-person-runs.md's "Set up the shadow environment"
# carries shadow's steps, and roles.tf says where each grant comes from.
#
# OpenTofu refuses an import block inside a module, so those this configuration adopts, the
# state bucket and the service-linked roles, sit in each root that calls it.

terraform {
  required_version = "~> 1.13"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

data "aws_caller_identity" "current" {}

locals {
  account_id = data.aws_caller_identity.current.account_id

  # One provider per issuer in an account, so this ARN is fixed once the account is.
  github_oidc_provider_arn = "arn:aws:iam::${local.account_id}:oidc-provider/token.actions.githubusercontent.com"

  # runtime/deployment.py's row for the environment names these, and the environment's own
  # configuration and bucket use the same.
  environment  = var.environment
  deployment   = var.environment
  bucket_name  = "ithildin-runtime-${var.environment}"
  queue_prefix = "ithildin-${var.environment}"

  # The environment's name inside a statement's Sid, as in ManageTheShadowQueues.
  titled = title(var.environment)
}

# -- the state bucket ---------------------------------------------------------------

# The owner creates the bucket with one `aws s3api create-bucket`, and the root adopts it,
# because the backend that holds the root's state must exist before the first `tofu init`. A
# new bucket comes encrypted with S3's managed key and with public access blocked, but not
# versioned.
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
# account's one alarm topic, and the owner subscribes an address to the topic by hand and
# confirms it, as docs/what-a-person-runs.md's "Confirm an alarm email subscription" says.
# So the address enters no tracked file and no OpenTofu state.
resource "aws_sns_topic" "alarms" {
  name = "ithildin-${local.environment}-alarms"
}

resource "aws_sns_topic_policy" "alarms" {
  arn = aws_sns_topic.alarms.arn

  # The drift check's alarms are admitted in every environment, and where the environment
  # has the promotion check, promotion.tf adds a statement admitting its alarms alone, and where
  # it has the deploy role, deploy.tf adds one admitting the deploy's floor alarm.
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([{
      Sid       = "AdmitOnlyThisAccountsBudgets"
      Effect    = "Allow"
      Principal = { Service = "budgets.amazonaws.com" }
      Action    = "SNS:Publish"
      Resource  = aws_sns_topic.alarms.arn
      Condition = { StringEquals = { "aws:SourceAccount" = local.account_id } }
    }], [module.drift.topic_statement], local.promotion_topic_statements, local.deploy_topic_statements)
  })
}

resource "aws_budgets_budget" "monthly" {
  name         = "ithildin-${local.environment}-monthly"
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
