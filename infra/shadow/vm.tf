# Shadow's VM, from infra/modules/vm, which holds the network, the launch template, the group,
# its launch hook and the image build. That module's vm.tf says what each piece is for.

locals {
  # How many VMs the group keeps. 1 runs shadow. 0 takes the VM down without removing the
  # group, which is the rollback the apply role can carry out, since it deletes nothing.
  # docs/what-a-person-runs.md's "Roll back a bad apply on shadow" says when to set it.
  vm_capacity = 1

  # When shadow's VM runs, in New York time, from Monday to Friday, or null for all day and
  # night. The run starts at 09:00. The evening step's last try starts at 21:40, and systemd
  # ends it and sends its alarms before 21:55, as tests/test_vm_hours.py works out.
  vm_hours = { start = "08:30", stop = "22:00" }

  # The host's files, each with its SHA-256 from this checkout, which is main's head. The
  # commit that last changed these files holds the same files, and the VM fetches them from
  # there. Another environment's host files do not move that commit, so a change to them
  # leaves shadow's start-up data and its VM as they are.
  host_root   = "${path.module}/../../host"
  host_files  = concat(["ithildin_host.py", "ithildin_provision.py"], [for f in sort(fileset("${local.host_root}/shadow", "**")) : "shadow/${f}"])
  host_sha256 = { for f in local.host_files : f => filesha256("${local.host_root}/${f}") }
}

module "vm" {
  source = "../modules/vm"

  # host/shadow/machine.toml names the group and the hook this prefix makes, and
  # tests/test_shadow_vm.py holds the two equal.
  environment = "shadow"
  name_prefix = "ithildin-shadow"
  capacity    = local.vm_capacity
  hours       = local.vm_hours
  host_files  = local.host_sha256
  host_commit = var.host_commit
  lake_bucket = var.lake_bucket
  lake_prefix = var.lake_prefix
}

output "vm" {
  description = "What the apply job's refresh step reads: the group, the launch template and its newest version."
  value       = module.vm.vm
}

# Shadow's VM was written here until #484 moved it into the module. These keep each resource
# in shadow's state where it is, so the move plans no change. The image build's records are
# moved too, though the state holds none while an image of the current key exists.
moved {
  from = aws_vpc.vm
  to   = module.vm.aws_vpc.vm
}

moved {
  from = aws_internet_gateway.vm
  to   = module.vm.aws_internet_gateway.vm
}

moved {
  from = aws_subnet.vm
  to   = module.vm.aws_subnet.vm
}

moved {
  from = aws_route_table.vm
  to   = module.vm.aws_route_table.vm
}

moved {
  from = aws_route_table_association.vm
  to   = module.vm.aws_route_table_association.vm
}

moved {
  from = aws_vpc_endpoint.s3
  to   = module.vm.aws_vpc_endpoint.s3
}

moved {
  from = aws_security_group.vm
  to   = module.vm.aws_security_group.vm
}

moved {
  from = aws_launch_template.vm
  to   = module.vm.aws_launch_template.vm
}

moved {
  from = aws_autoscaling_group.vm
  to   = module.vm.aws_autoscaling_group.vm
}

moved {
  from = aws_imagebuilder_infrastructure_configuration.vm
  to   = module.vm.aws_imagebuilder_infrastructure_configuration.vm
}

moved {
  from = aws_imagebuilder_component.vm
  to   = module.vm.aws_imagebuilder_component.vm
}

moved {
  from = aws_imagebuilder_image_recipe.vm
  to   = module.vm.aws_imagebuilder_image_recipe.vm
}

moved {
  from = aws_imagebuilder_distribution_configuration.vm
  to   = module.vm.aws_imagebuilder_distribution_configuration.vm
}

moved {
  from = aws_imagebuilder_image.vm
  to   = module.vm.aws_imagebuilder_image.vm
}
