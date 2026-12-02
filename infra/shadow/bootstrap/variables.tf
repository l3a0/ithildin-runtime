variable "state_bucket" {
  description = "The S3 bucket that holds the state of infra/shadow, infra/shadow/bucket and this configuration."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.state_bucket))
    error_message = "state_bucket must be an S3 bucket name."
  }
}

variable "budget_limit" {
  description = "The monthly budget in US dollars. 50, by the owner's ruling of 2026-12-01, against an estimate of about 30 a month for shadow's VM and services."
  type        = string
  default     = "50"
  nullable    = false
}

variable "deploy_workflow" {
  description = "The one workflow file whose job in the `shadow` GitHub environment deploys to shadow, which #322 adds beside #319's publish job. A rename moves this input in the same pull request, and the owner applies it."
  type        = string
  default     = "publish.yml"
  nullable    = false

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9_-]*\\.yml$", var.deploy_workflow))
    error_message = "deploy_workflow is a workflow file's name under .github/workflows, such as publish.yml."
  }
}

variable "adopt_existing" {
  description = "Import the existing state bucket. The tests set it to false, because an import crashes tofu test."
  type        = bool
  default     = true
  nullable    = false
}

variable "adopt_autoscaling_role" {
  description = "Import Auto Scaling's service-linked role, AWSServiceRoleForAutoScaling, where the account already holds it. A new account does not, so it defaults to false."
  type        = bool
  default     = false
  nullable    = false
}

variable "lake_bucket" {
  description = "marketlake's bucket the data worker reads, the machine value runtime/settings.py's lake_bucket names. It has no default, so an apply without it fails rather than grant a read of another bucket."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.lake_bucket))
    error_message = "lake_bucket must be an S3 bucket name."
  }
}

variable "lake_prefix" {
  description = "The lake's root in that bucket, runtime/settings.py's lake_prefix. The data worker reads <prefix>/ and the live segments under <prefix>-live/."
  type        = string
  default     = "lake"
  nullable    = false

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]*$", var.lake_prefix))
    error_message = "lake_prefix is one folder name of lowercase letters, digits and hyphens."
  }
}
