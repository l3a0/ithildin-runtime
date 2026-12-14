# infra/modules/bootstrap validates each value it is handed, so these carry none of their own.

variable "state_bucket" {
  description = "The S3 bucket that holds the state of infra/shadow, infra/shadow/bucket and this configuration."
  type        = string
  nullable    = false
}

variable "budget_limit" {
  description = "The monthly budget in US dollars. 75, by the owner's ruling of 2026-12-03, against about 54.31 a month for shadow's t4g.large VM with its root volume and public address, before shadow's other services."
  type        = string
  default     = "75"
  nullable    = false
}

variable "deploy_workflow" {
  description = "The one workflow file whose job in the `shadow` GitHub environment deploys to shadow, which #322 adds beside #319's publish job. A rename moves this input in the same pull request, and the owner applies it."
  type        = string
  default     = "publish.yml"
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
  description = "The ARN of ithildin-shadow-push, the API destination to shadow's push topic, which the owner creates by hand and the shadow environment's SHADOW_PUSH_DESTINATION_ARN holds. The drift check pages through it. It has no default, so an apply without it fails."
  type        = string
  nullable    = false
}
