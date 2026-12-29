# Shadow's bucket, from infra/modules/bucket. Its settings are the owner's alone, so the
# owner applies this from the laptop and no workflow does, as 07-deployment.md's
# "Environment rule 10: how an environment's infrastructure is applied" says. Every role it
# names is created by infra/shadow/bootstrap, which the owner applies first.
# docs/what-a-person-runs.md's "Set up the shadow environment" carries the steps.

terraform {
  required_version = "~> 1.13"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }

  # The bucket arrives through `tofu init -backend-config=<file>`, so no tracked file names
  # it. Only the owner's role writes this key.
  backend "s3" {
    key          = "bucket/terraform.tfstate"
    region       = "us-east-1"
    encrypt      = true
    use_lockfile = true
  }
}

provider "aws" {
  region = "us-east-1"
}

data "aws_caller_identity" "current" {}

variable "promotion_principal_arns" {
  description = "Paper's promotion role, ithildin-paper-promotion, which reads shadow's records from paper's account. It is admitted, and allowed to list the bucket and read the keys promotion_reads names. Empty until the owner applies paper's bootstrap, which creates the role, because S3 refuses a policy naming a role that does not exist."
  type        = list(string)
  default     = []
  nullable    = false

  validation {
    condition     = alltrue([for a in var.promotion_principal_arns : can(regex("^arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+$", a))])
    error_message = "Each promotion principal is an IAM role's ARN."
  }
}

locals {
  account_id = data.aws_caller_identity.current.account_id
  role       = "arn:aws:iam::${local.account_id}:role"

  # infra/shadow/bootstrap creates these with fixed names, and AWS Organizations creates the
  # owner's role in every account it creates. No operator other than the owner exists yet,
  # so shadow has no operator's role.
  owner_role = "${local.role}/OrganizationAccountAccessRole"
  runtime_roles = [for c in ["supervisor", "data", "alpha", "cost", "risk", "portfolio", "execution", "monitoring"] :
    "${local.role}/ithildin-shadow-${c}"
  ]
  # The log shipper is to save the log lines its log store refuses under its own prefix, as
  # #972 builds. It is no runtime principal below, whose writes must carry If-None-Match,
  # because it writes an empty object over a batch it has sent. Its own grant reaches that
  # prefix alone, and no delete.
  shipper_role = "${local.role}/ithildin-shadow-shipper"
  vm_role      = "${local.role}/ithildin-shadow-vm"

  # What paper's promotion role reads here, the same keys its own policy names in
  # infra/modules/bootstrap/promotion.tf, which tests/test_shadow_bootstrap.py holds equal:
  # each session's stop record and plan, its comparison with a replay and that comparison's
  # result, the pin, and the deploy and block records.
  promotion_reads = [
    "runs/shadow/*/stop.json",
    "runs/shadow/*/plan.json",
    "runs/shadow/*/monitoring/replay/result.json",
    "runs/shadow/*/monitoring/replay/replay.json",
    "release/pin.json",
    "release/deploys/*",
    "release/blocked/*",
  ]
  deploy_role = "${local.role}/ithildin-shadow-deploy"
  apply_role  = "${local.role}/ithildin-shadow-apply"
}

module "bucket" {
  source = "../../modules/bucket"

  # runtime/deployment.py's bucket for shadow.
  name = "ithildin-runtime-shadow"

  # Environment rule 5: that environment's own runtime, log shipper, deploy, promotion and
  # apply roles, and the owner's. The apply role holds no grant on the bucket.
  allowed_principal_arns = concat(
    local.runtime_roles,
    [local.shipper_role, local.vm_role, local.deploy_role, local.apply_role, local.owner_role],
    var.promotion_principal_arns,
  )
  runtime_principal_arns      = local.runtime_roles
  settings_principal_arns     = [local.owner_role]
  owner_principal_arns        = [local.owner_role]
  switch_clearer_arns         = [local.owner_role]
  stop_clearer_arns           = [local.owner_role]
  off_switch_clearer_arns     = [local.owner_role]
  caps_writer_arns            = [local.owner_role]
  promotion_pause_writer_arns = [local.owner_role]

  # The drift check reads the bucket's settings and no object. infra/shadow/bootstrap creates
  # its role.
  configuration_reader_arns = ["${local.role}/ithildin-shadow-drift"]
  cross_account_reads = [{
    sid            = "LetPapersPromotion"
    principal_arns = var.promotion_principal_arns
    keys           = local.promotion_reads
  }]

  # A runtime bucket's lifecycle may do only these three, as design.md's "Rule 1: Object
  # Lock and the lifecycle rules" says: expire heartbeats, expire the noncurrent versions
  # of leases, and abort an unfinished upload. The 7 days also hold the log lines the shipper
  # saves under heartbeats/, so they never drop below the days the host's journal keeps a line.
  lifecycle_rules = [
    {
      id                     = "expire-heartbeats"
      prefix                 = "heartbeats/"
      expire_current_days    = 7
      expire_noncurrent_days = 1
    },
    {
      id                     = "expire-old-lease-versions"
      prefix                 = "leases/"
      expire_noncurrent_days = 1
    },
    {
      id                      = "abort-unfinished-uploads"
      prefix                  = ""
      abort_incomplete_upload = 1
    },
  ]
}

output "bucket" {
  description = "Shadow's bucket's name."
  value       = module.bucket.name
}
