# infra/modules/bootstrap validates each value it is handed, so these carry none of their own.

variable "state_bucket" {
  description = "The S3 bucket in paper's account that holds the state of infra/paper, infra/paper/bucket and this configuration."
  type        = string
  nullable    = false
}

variable "budget_limit" {
  description = "The monthly budget in US dollars. 75, by the owner's ruling of 2026-12-03, the same level as shadow's."
  type        = string
  default     = "75"
  nullable    = false
}

variable "adopt_existing" {
  description = "Import the existing state bucket, which the owner creates by hand before the first `tofu init`."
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

variable "adopt_imagebuilder_role" {
  description = "Import EC2 Image Builder's service-linked role, AWSServiceRoleForImageBuilder, where the account already holds it. A new account does not, so it defaults to false."
  type        = bool
  default     = false
  nullable    = false
}

variable "lake_bucket" {
  description = "marketlake's bucket the data worker reads, the machine value runtime/settings.py's lake_bucket names. It has no default, so an apply without it fails rather than grant a read of another bucket."
  type        = string
  nullable    = false
}

variable "lake_prefix" {
  description = "The lake's root in that bucket, runtime/settings.py's lake_prefix. The data worker reads <prefix>/ and the live segments under <prefix>-live/journal/."
  type        = string
  default     = "lake"
  nullable    = false
}

variable "push_destination_arn" {
  description = "The ARN of ithildin-paper-push, the API destination to paper's push topic, which the owner creates in step 5 of docs/what-a-person-runs.md's paper setup. The promotion check pages through it. It has no default, so an apply without it fails."
  type        = string
  nullable    = false
}
