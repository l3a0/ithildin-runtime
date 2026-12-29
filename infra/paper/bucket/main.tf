# Paper's bucket, from infra/modules/bucket. Its settings are the owner's alone, so the
# owner applies this from the laptop and no workflow does, as 07-deployment.md's
# "Environment rule 10: how an environment's infrastructure is applied" says. Every role it
# names but the owner's is created by infra/paper/bootstrap, which the owner applies
# first. The bucket's policy matches each principal by a condition on aws:PrincipalArn, so
# naming a role before it exists is safe, and the bucket needs no second apply when a role
# arrives.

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

locals {
  account_id = data.aws_caller_identity.current.account_id
  role       = "arn:aws:iam::${local.account_id}:role"

  # infra/paper/bootstrap creates these with fixed names, and AWS Organizations creates the
  # owner's role in every account it creates. No operator other than the owner exists yet,
  # so paper has no operator's role.
  owner_role = "${local.role}/OrganizationAccountAccessRole"
  runtime_roles = [for c in ["supervisor", "data", "alpha", "cost", "risk", "portfolio", "execution", "monitoring"] :
    "${local.role}/ithildin-paper-${c}"
  ]
  # The log shipper is to save the log lines its log store refuses under its own prefix, as
  # #972 builds. It is no runtime principal below, whose writes must carry If-None-Match,
  # because it writes an empty object over a batch it has sent. Its own grant reaches that
  # prefix alone, and no delete.
  shipper_role = "${local.role}/ithildin-paper-shipper"
  vm_role      = "${local.role}/ithildin-paper-vm"
  apply_role   = "${local.role}/ithildin-paper-apply"
  # infra/paper/bootstrap creates the VM change role and the promotion role.
  vm_change_role = "${local.role}/ithildin-paper-vm-change"
  promotion_role = "${local.role}/ithildin-paper-promotion"
}

module "bucket" {
  source = "../../modules/bucket"

  # The bucket runtime/deployment.py's row for paper names once paper runs.
  name = "ithildin-runtime-paper"

  # Environment rule 5: that environment's own runtime, log shipper, VM change, promotion and
  # apply roles, and the owner's. Paper has no deploy role, since only the promotion job writes
  # its pin. The apply and VM change roles hold no grant on the bucket.
  allowed_principal_arns = concat(
    local.runtime_roles,
    [
      local.shipper_role, local.vm_role, local.apply_role, local.vm_change_role,
      local.promotion_role, local.owner_role,
    ],
  )
  runtime_principal_arns      = local.runtime_roles
  settings_principal_arns     = [local.owner_role]
  owner_principal_arns        = [local.owner_role]
  switch_clearer_arns         = [local.owner_role]
  stop_clearer_arns           = [local.owner_role]
  off_switch_clearer_arns     = [local.owner_role]
  caps_writer_arns            = [local.owner_role]
  promotion_pause_writer_arns = [local.owner_role]

  # The drift check reads the bucket's settings and no object. infra/paper/bootstrap creates
  # its role.
  configuration_reader_arns = ["${local.role}/ithildin-paper-drift"]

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
  description = "Paper's bucket's name."
  value       = module.bucket.name
}
