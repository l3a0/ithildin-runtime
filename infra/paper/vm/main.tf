# Paper's VM and the VM's image, which vm.tf makes from infra/modules/vm. .github/workflows/
# infra.yml's `tofu apply (paper VM)` job applies this, in the `paper-vm` GitHub environment,
# which admits only main and names no reviewer, with the VM change role
# ithildin-paper-vm-change, which infra/paper/bootstrap creates. It runs after a merge to
# main that changes a file paper's VM reads, and on a manual dispatch from main, and applies
# nothing unless its commit is main's head.
#
# The VM sits apart from infra/paper, because paper's apply role plans infra/paper after
# every merge with no second approval, and is refused every change to the VM, which can
# reach paper's broker key. 07-deployment.md's "Which credentials each runtime account
# holds" says why. docs/what-a-person-runs.md's "Set paper's VM up, before the merge that
# adds its job" carries the owner's steps.

terraform {
  required_version = "~> 1.13"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }

  # The bucket arrives through `tofu init -backend-config=<file>`, so no tracked file
  # names it. The VM change role may write only this key and its lock file.
  backend "s3" {
    key          = "paper-vm/terraform.tfstate"
    region       = "us-east-1"
    encrypt      = true
    use_lockfile = true
  }
}

provider "aws" {
  region = "us-east-1"
}
