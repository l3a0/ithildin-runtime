variable "environment" {
  description = "The environment's name, which runtime/deployment.py's table and the GitHub environment share, such as shadow. Every name here is made from it: the roles, the bucket, the queues' prefix, the deployment and the alarm topic."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[a-z]+$", var.environment))
    error_message = "environment is one word of lowercase letters, such as shadow or paper."
  }
}

variable "account" {
  description = "The one account alias runtime/deployment.py's deployment for this environment names, such as shadow1. Its journal, its controls and its lease live under this name in the bucket. The module serves one deployment per environment, named after the environment, so a second deployment in one environment changes this interface and every policy file the tests pin."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[a-z]+[0-9]+$", var.account))
    error_message = "account is lowercase letters then digits, such as shadow1."
  }
}

variable "state_bucket" {
  description = "The S3 bucket that holds the state of the environment's configurations under infra/, the root that calls this one included."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.state_bucket))
    error_message = "state_bucket must be an S3 bucket name."
  }
}

variable "budget_limit" {
  description = "The monthly budget in US dollars, which each root sets from its owner's ruling."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[0-9]+(\\.[0-9]{1,2})?$", var.budget_limit)) && try(tonumber(var.budget_limit) > 0, false)
    error_message = "budget_limit is US dollars above zero, in whole dollars or cents, such as 50, or 0.01 for the budget alarm's drill."
  }
}

variable "deploy_workflow" {
  description = "The one workflow file whose job in the environment's GitHub environment deploys to it. Null makes no deploy role, as on paper, whose pin only the promotion job writes."
  type        = string
  default     = null

  validation {
    condition     = var.deploy_workflow == null || can(regex("^[a-z0-9][a-z0-9_-]*\\.yml$", var.deploy_workflow))
    error_message = "deploy_workflow is a workflow file's name under .github/workflows, such as publish.yml."
  }
}

variable "apply_changes_vm" {
  description = "Whether the apply role is the environment's VM change credential, as on shadow: it then passes the VM's role and the image build's role to EC2, builds the VM's image, holds the managed policy of VM grants, and is the one role spared refuse_vm_changes. Where false, as on paper, the apply role carries that refusal, as every other role here does but the VM change role and the promotion check's route role, which may only send its page, and a VM change role of its own, ithildin-<environment>-vm-change, holds those grants behind the owner's approval."
  type        = bool
  nullable    = false
}

variable "simulated_broker" {
  description = "Whether execution builds the simulated broker over the bucket's sim/ prefix, as shadow does. Where false, execution's role holds no grant on sim/."
  type        = bool
  nullable    = false
}

variable "broker_key_read" {
  description = "Whether execution's role reads the environment's broker key, the SecureString /ithildin/<environment>/broker/key, as paper's does. Where true, execution's role alone carries a narrower refusal that leaves that one GetParameter open. Where false, as on shadow, every role refuses every read of the broker path."
  type        = bool
  nullable    = false
}

variable "replay_reads" {
  description = "Whether monitoring's role reads the account's caps.json and releases/*, which the replay of each decision copies into its own folder, as on shadow, the one environment whose monitoring compares with a replay. Where false, monitoring's role reads nothing under accounts/."
  type        = bool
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
  description = "The lake's root in that bucket, runtime/settings.py's lake_prefix. The data worker reads <prefix>/ and the live segments under <prefix>-live/journal/."
  type        = string
  default     = "lake"
  nullable    = false

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]*$", var.lake_prefix))
    error_message = "lake_prefix is one folder name of lowercase letters, digits and hyphens."
  }
}

variable "promote_from" {
  description = "The environment whose release the promotion job promotes into this one, shadow on paper. It names that environment's bucket and deployment, which the promotion role reads. Null makes no promotion role and no promotion check, as on shadow, whose pin only the deploy job writes."
  type        = string
  default     = null

  validation {
    condition     = var.promote_from == null || can(regex("^[a-z]+$", var.promote_from))
    error_message = "promote_from is one word of lowercase letters, such as shadow."
  }
}

variable "promotion_workflow" {
  description = "The one workflow file whose job, in the environment's promotion GitHub environment, the promotion role trusts. Set exactly when promote_from is."
  type        = string
  default     = null

  validation {
    condition     = var.promotion_workflow == null || can(regex("^[a-z0-9][a-z0-9_-]*\\.yml$", var.promotion_workflow))
    error_message = "promotion_workflow is a workflow file's name under .github/workflows, such as promote.yml."
  }
}

variable "push_destination_arn" {
  description = "The ARN of the API destination to the environment's push topic, ithildin-<environment>-push, which the owner creates by hand. The drift check pages through it, and so does the promotion check, which needs it where promote_from is set."
  type        = string
  default     = null

  validation {
    condition     = var.push_destination_arn == null || can(regex("^arn:aws:events:us-east-1:[0-9]{12}:api-destination/ithildin-[a-z]+-push/[A-Za-z0-9-]+$", var.push_destination_arn))
    error_message = "The push destination is an EventBridge API destination's ARN, named ithildin-<environment>-push, in us-east-1."
  }
}

variable "log_retention_days" {
  description = "How many days each line of the host's log group and the image build's log group is kept."
  type        = number
  default     = 30

  validation {
    condition     = contains([1, 3, 5, 7, 14, 30], var.log_retention_days)
    error_message = "log_retention_days is a retention CloudWatch Logs offers, of a month or less: 1, 3, 5, 7, 14 or 30."
  }
}
