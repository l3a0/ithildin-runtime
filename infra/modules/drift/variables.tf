variable "environment" {
  description = "The environment's name, such as shadow, which the role, the GitHub environment <environment>-drift, the log group, the alarms and the names the role may read are made from."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[a-z]+$", var.environment))
    error_message = "environment is one word of lowercase letters, such as shadow or paper."
  }
}

variable "account_id" {
  description = "The account this is applied in, which every ARN the role's grant names holds."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id is twelve digits."
  }
}

variable "state_bucket" {
  description = "The S3 bucket that holds the state of each of the environment's roots."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.state_bucket))
    error_message = "state_bucket must be an S3 bucket name."
  }
}

variable "state_keys" {
  description = "The key of every root's state in the state bucket, one per root, such as bootstrap/terraform.tfstate. The role reads each and the lock file beside it, and infra/ci/drift.py's ROOTS names the same keys, which tests/test_drift.py holds equal."
  type        = list(string)
  nullable    = false

  validation {
    condition     = length(var.state_keys) > 0 && alltrue([for k in var.state_keys : can(regex("^[a-z][a-z-]*/terraform\\.tfstate$", k))])
    error_message = "Each state key is one folder of lowercase letters and hyphens, then /terraform.tfstate."
  }
}

variable "data_bucket" {
  description = "The environment's runtime bucket, whose settings the bucket root's plan reads and whose objects the role never reads."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.data_bucket))
    error_message = "data_bucket must be an S3 bucket name."
  }
}

variable "log_groups" {
  description = "The name of each log group the calling bootstrap makes, whose tags a plan of it reads. The module adds its own report's group. Empty on test, whose bootstrap makes no other."
  type        = list(string)
  default     = []
  nullable    = false

  validation {
    condition     = alltrue([for g in var.log_groups : can(regex("^/[A-Za-z0-9/_-]+$", g))])
    error_message = "Each log group is one whole name that starts with a slash, with no wildcard."
  }
}

variable "alarm_topic_arn" {
  description = "The account's alarm topic, which both alarms email through. The caller's topic policy admits them with this module's topic_statement."
  type        = string
  nullable    = false
}

variable "push_destination_arn" {
  description = "The API destination to the environment's push topic, which both alarms also push through. Null leaves them to the alarm topic's email alone, as on test, which has no push topic."
  type        = string
  default     = null

  validation {
    condition     = var.push_destination_arn == null || can(regex("^arn:aws:events:us-east-1:[0-9]{12}:api-destination/ithildin-[a-z]+-push/[A-Za-z0-9-]+$", var.push_destination_arn))
    error_message = "The push destination is an EventBridge API destination's ARN, named ithildin-<environment>-push, in us-east-1."
  }
}

variable "route_boundary_arn" {
  description = "The boundary the session-ready check's route role takes, which allows only the push destination. The drift check's route role takes it too. Set where push_destination_arn is."
  type        = string
  default     = null
}

variable "refusals" {
  description = "The Deny statements every role of the environment carries, such as the refusal of the broker key, which the role's policy ends with."
  type        = any
  nullable    = false
}

variable "report_days" {
  description = "How many days each run's report stays in the log group, its end date as diagnostic output. Any later run rebuilds it."
  type        = number
  default     = 30
  nullable    = false

  validation {
    condition     = contains([1, 3, 5, 7, 14, 30], var.report_days)
    error_message = "report_days is a retention CloudWatch Logs offers, of a month or less: 1, 3, 5, 7, 14 or 30."
  }
}
