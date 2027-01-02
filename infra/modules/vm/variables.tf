variable "environment" {
  description = "The environment the VM runs, as runtime/deployment.py's ENVIRONMENTS names it. It tags every EC2 resource and the image, and the start-up data installs the host files of host/<environment>."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[a-z]+$", var.environment))
    error_message = "environment is one lowercase word, such as shadow."
  }
}

variable "name_prefix" {
  description = "The prefix of every name here: <prefix>-vm names the group, the template, the network and the VM's instance profile, <prefix>-launch the launch hook, and <prefix>-image the image build's instance profile. The environment's bootstrap creates both profiles, and host/<environment>/machine.toml names the group and the hook."
  type        = string
  nullable    = false

  # The environment's bootstrap grants every name from ithildin-<environment>, so a prefix
  # of another environment plans names its VM change credential is refused.
  validation {
    condition     = var.name_prefix == "ithildin-${var.environment}"
    error_message = "name_prefix is ithildin-<environment>, the prefix the environment's bootstrap grants."
  }
}

variable "capacity" {
  description = "How many VMs the group keeps in the hours it runs. 1 runs the environment. 0 takes the VM down without removing the group, whatever the hours say, which is the rollback the VM change credential can carry out, since it deletes nothing."
  type        = number
  nullable    = false

  validation {
    condition     = contains([0, 1], var.capacity)
    error_message = "capacity is 0 or 1. The group's maximum of 2 leaves room for a refresh's new VM beside the old one, and nothing here scales it."
  }
}

variable "hours" {
  description = "When the group's timers start and stop the VM, in New York time: start, on weekdays, and stop, every day, each as HH:MM. null runs it all day and night. The stop runs at weekends too, so a VM a person or an apply started outside the hours also ends. A stop before the start is the latest a VM that ends itself may run into the next morning, as on paper."
  type = object({
    start = string
    stop  = string
  })
  default = null

  validation {
    condition     = var.hours == null ? true : alltrue([for at in [var.hours.start, var.hours.stop] : can(regex("^([01][0-9]|2[0-3]):[0-5][0-9]$", at))])
    error_message = "hours gives start and stop as HH:MM on a 24-hour clock, such as 08:30."
  }

  # Two actions of one group may not share a time.
  validation {
    condition     = var.hours == null ? true : var.hours.start != var.hours.stop
    error_message = "hours starts and stops at two different times."
  }
}

variable "host_files" {
  description = "Each host file the VM fetches, by its path under host/, with its SHA-256 from the caller's checkout. The start-up data fetches each from GitHub at host_commit and checks it before anything installs."
  type        = map(string)
  nullable    = false

  validation {
    condition     = length(var.host_files) > 0 && alltrue([for sha in values(var.host_files) : can(regex("^[0-9a-f]{64}$", sha))])
    error_message = "host_files names at least one file, each with its SHA-256 as 64 lowercase hex digits."
  }
}

variable "host_commit" {
  description = "The commit that last changed the host files the VM fetches, from which it fetches them."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[0-9a-f]{40}$", var.host_commit))
    error_message = "host_commit is one full commit SHA."
  }
}

variable "lake_bucket" {
  description = "marketlake's bucket, which the VM's /etc/ithildin/provision.toml names for the data worker."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.lake_bucket))
    error_message = "lake_bucket must be an S3 bucket name."
  }
}

variable "lake_prefix" {
  description = "The lake's root in that bucket, as the environment's bootstrap grants it."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]*$", var.lake_prefix))
    error_message = "lake_prefix is one folder name of lowercase letters, digits and hyphens."
  }
}
