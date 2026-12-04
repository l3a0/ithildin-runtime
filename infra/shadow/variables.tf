variable "push_destination_arn" {
  description = "The API destination to shadow's push topic, which the owner creates by hand. The shadow apply job passes the shadow environment's SHADOW_PUSH_DESTINATION_ARN and refuses it empty."
  type        = string
  nullable    = false
}

variable "host_commit" {
  description = "The commit that last changed the host files shadow's VM fetches, host/ithildin_host.py, host/ithildin_provision.py and host/shadow/, from which the VM fetches them. The shadow apply job passes it from its checkout of main."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[0-9a-f]{40}$", var.host_commit))
    error_message = "host_commit is one full commit SHA."
  }
}

variable "lake_bucket" {
  description = "marketlake's bucket, which the VM's /etc/ithildin/provision.toml names for the data worker. The shadow apply job passes the shadow environment's SHADOW_LAKE_BUCKET."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.lake_bucket))
    error_message = "lake_bucket must be an S3 bucket name."
  }
}

variable "lake_prefix" {
  description = "The lake's root in that bucket, as infra/shadow/bootstrap's lake_prefix grants it."
  type        = string
  default     = "lake"
  nullable    = false

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]*$", var.lake_prefix))
    error_message = "lake_prefix is one folder name of lowercase letters, digits and hyphens."
  }
}
