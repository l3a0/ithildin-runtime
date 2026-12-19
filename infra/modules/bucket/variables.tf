variable "name" {
  description = "The bucket's name."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.name))
    error_message = "name must be an S3 bucket name."
  }
}

variable "allowed_principal_arns" {
  description = "Every principal the policy lets touch the bucket at all, matched on aws:PrincipalArn. Every other principal is refused every S3 action."
  type        = list(string)
  nullable    = false

  validation {
    condition     = length(var.allowed_principal_arns) > 0
    error_message = "allowed_principal_arns must name at least one principal, or nobody can reach the bucket."
  }
}

variable "configuration_reader_arns" {
  description = "The principals admitted to read the bucket's settings and list its keys, and refused every other call, every object read included. On a runtime bucket that is the drift check's role alone."
  type        = list(string)
  default     = []
  nullable    = false

  validation {
    condition     = alltrue([for a in var.configuration_reader_arns : can(regex("^arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+$", a))])
    error_message = "Each configuration reader is an IAM role's ARN."
  }
}

variable "runtime_principal_arns" {
  description = "The runtime's principals, which the policy refuses any delete and any write that carries neither conditional header."
  type        = list(string)
  nullable    = false
}

variable "settings_principal_arns" {
  description = "The principals that may change the bucket's policy, versioning, Object Lock, lifecycle and notifications. On a runtime bucket that is the owner's alone."
  type        = list(string)
  nullable    = false

  validation {
    condition     = length(var.settings_principal_arns) > 0
    error_message = "settings_principal_arns must name at least one principal, or the policy can never change again."
  }
}

variable "owner_principal_arns" {
  description = "The owner's principals, refused a write under leases/accounts/ that lacks If-Match, and the only ones allowed a plain delete under runs/."
  type        = list(string)
  nullable    = false
}

variable "operator_principal_arns" {
  description = "The operator's principals, refused a write under leases/accounts/ that lacks If-Match, and any version delete."
  type        = list(string)
  default     = []
  nullable    = false
}

variable "switch_clearer_arns" {
  description = "The principals that may delete an account's switch, accounts/<account>/switch.json, a version delete included. Live's approved drill role, which may not delete a version, needs a statement this module does not carry yet."
  type        = list(string)
  nullable    = false
}

variable "stop_clearer_arns" {
  description = "The principals that may delete an account's fired loss stop, accounts/<account>/stop.json."
  type        = list(string)
  nullable    = false
}

variable "off_switch_clearer_arns" {
  description = "The principals that may delete a strategy's off switch, accounts/<account>/strategies/<strategy>/off.json."
  type        = list(string)
  nullable    = false
}

variable "caps_writer_arns" {
  description = "The principals that may write or delete an account's hard caps, accounts/<account>/caps.json, and write or plainly delete its releases, accounts/<account>/releases/, since no principal deletes a release's version. The owner's alone, by 07-deployment.md's Rule 4. An empty list refuses everyone."
  type        = list(string)
  nullable    = false
}

variable "promotion_pause_writer_arns" {
  description = "The principals that may write or delete the pause on promotion, release/promotion-pause.json, which refuses every promotion to paper while it stands. The owner's alone until #647 adds the operator. An empty list refuses everyone."
  type        = list(string)
  nullable    = false
}

variable "floor_writer_arns" {
  description = "The principals that may write or delete the confinement floor, release/floor.json, which every pin writer and the VM read. The owner's and the environment's apply role, which writes it on a merge to main and writes no pin. An empty list refuses everyone."
  type        = list(string)
  nullable    = false
}

variable "max_retention_days" {
  description = "When set, the policy refuses any write that sets an Object Lock retention date further out than this many days. Null sets no cap."
  type        = number
  default     = null
}

variable "regenerable_only" {
  description = "True only for a bucket whose every blob can be made again, such as test's. It lifts the check that the lifecycle does only what a runtime bucket's may, and requires max_retention_days of 1 or less."
  type        = bool
  default     = false
  nullable    = false
}

variable "lifecycle_rules" {
  description = "The bucket's lifecycle rules. An empty prefix covers the whole bucket, and a null day count leaves that expiry out."
  type = list(object({
    id                       = string
    prefix                   = string
    expire_current_days      = optional(number)
    expire_noncurrent_days   = optional(number)
    abort_incomplete_upload  = optional(number)
    expire_old_delete_marker = optional(bool, false)
  }))
  nullable = false

  # S3 refuses an expiration that sets both a day count and the delete-marker cleanup.
  validation {
    condition     = alltrue([for r in var.lifecycle_rules : !(r.expire_old_delete_marker && r.expire_current_days != null)])
    error_message = "A lifecycle rule cannot both expire current versions by age and remove old delete markers. Give each its own rule."
  }
}

variable "cross_account_reads" {
  description = "Reads the policy allows principals of another account, whose own role policy must allow the same, since such a read needs both. Each lists its principals and the object keys they may read, with IAM's wildcards, and lets them list the bucket, because a missing key answers 404 only to a principal that may list it. A grant with no principals adds nothing. Each principal must also be in allowed_principal_arns, and must exist when the policy is applied, since S3 refuses a policy naming a role that does not."
  type = list(object({
    sid            = string
    principal_arns = list(string)
    keys           = list(string)
  }))
  default  = []
  nullable = false

  validation {
    condition     = alltrue([for g in var.cross_account_reads : can(regex("^[A-Za-z0-9]+$", g.sid)) && length(g.keys) > 0 && alltrue([for k in g.keys : !startswith(k, "/") && !can(regex("^[*?/]+$", k))])])
    error_message = "A cross-account read has a Sid of letters and digits and at least one key, none of which is the whole bucket or starts with a slash."
  }
}
