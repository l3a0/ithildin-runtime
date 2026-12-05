# Paper's VM, from infra/modules/vm, which holds the network, the launch template, the group,
# its launch hook and the image build. That module's vm.tf says what each piece is for.

locals {
  # How many VMs the group keeps. 0 holds the group, its template and its image with no VM,
  # until #487 starts paper's VM after its first promotion. 0 is also the rollback the VM
  # change role can carry out, since it deletes nothing, as
  # docs/what-a-person-runs.md's "Roll back a bad apply on paper" says.
  vm_capacity = 0

  # The host's files, each with its SHA-256 from this checkout, which is main's head. The
  # commit that last changed these files holds the same files, and the VM fetches them from
  # there. Another environment's host files do not move that commit, so a change to them
  # leaves paper's start-up data and its VM as they are.
  host_root   = "${path.module}/../../../host"
  host_files  = concat(["ithildin_host.py", "ithildin_provision.py"], [for f in sort(fileset("${local.host_root}/paper", "**")) : "paper/${f}"])
  host_sha256 = { for f in local.host_files : f => filesha256("${local.host_root}/${f}") }
}

# infra/ci/vm_rollout.py reads the group and the template under this call's name, `vm`.
module "vm" {
  source = "../../modules/vm"

  # host/paper/machine.toml names the group and the hook this prefix makes, and
  # tests/test_vm_rollout.py holds the two equal.
  environment = "paper"
  name_prefix = "ithildin-paper"
  capacity    = local.vm_capacity
  host_files  = local.host_sha256
  host_commit = var.host_commit
  lake_bucket = var.lake_bucket
  lake_prefix = var.lake_prefix
}

output "vm" {
  description = "What the VM job's rollout steps read: the group, the launch template and its newest version."
  value       = module.vm.vm
}
