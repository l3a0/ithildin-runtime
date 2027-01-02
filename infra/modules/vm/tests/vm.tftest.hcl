# Plan-mode checks on the VM the module makes, against literals, under a mock provider. The
# file's variables are the inputs infra/shadow/vm.tf's call gives, with stand-ins for the
# host's files, its commit and the lake, and tests/test_shadow_vm.py holds the two equal. So
# every run that keeps them pins shadow's VM as the configuration made it before it moved
# here. The runs that set paper's inputs check that nothing here is shadow's alone.
# infra/shadow/tests/shadow.tftest.hcl checks what shadow's own outputs show.

mock_provider "aws" {
  mock_data "aws_region" {
    defaults = {
      region = "us-east-1"
    }
  }

  mock_data "aws_ec2_instance_type_offerings" {
    defaults = {
      locations = ["use1-az4", "use1-az1", "use1-az2"]
    }
  }

  # The VM's image as AWS describes one this account baked, with the tags Image Builder's
  # distribution gives it. The parent's own description is overridden below.
  mock_data "aws_ami" {
    defaults = {
      owner_id     = "000000000000"
      architecture = "arm64"
      name         = "ithildin-shadow-vm-0123456789abcdef-2026-12-03T00-00-00.000Z"
      tags = {
        "ithildin:environment"  = "shadow"
        "ithildin:parent-image" = "ami-031e7294c1e3c8a56"
      }
    }
  }

  # An image of these inputs is already built, so a plan builds none. The run
  # "an_image_is_built_only_where_none_of_its_inputs_exists" finds none.
  mock_data "aws_ami_ids" {
    defaults = {
      ids = ["ami-0b4ed0000000000a1"]
    }
  }

  # Image Builder's records, whose ARNs the next record checks.
  mock_resource "aws_imagebuilder_component" {
    defaults = {
      arn = "arn:aws:imagebuilder:us-east-1:000000000000:component/ithildin-shadow-vm-0123456789abcdef/1.0.0/1"
    }
  }

  mock_resource "aws_imagebuilder_image_recipe" {
    defaults = {
      arn = "arn:aws:imagebuilder:us-east-1:000000000000:image-recipe/ithildin-shadow-vm-0123456789abcdef/1.0.0"
    }
  }

  mock_resource "aws_imagebuilder_distribution_configuration" {
    defaults = {
      arn = "arn:aws:imagebuilder:us-east-1:000000000000:distribution-configuration/ithildin-shadow-vm-0123456789abcdef"
    }
  }

  mock_resource "aws_imagebuilder_infrastructure_configuration" {
    defaults = {
      arn = "arn:aws:imagebuilder:us-east-1:000000000000:infrastructure-configuration/ithildin-shadow-vm"
    }
  }

  # A build's output, the image it made.
  mock_resource "aws_imagebuilder_image" {
    defaults = {
      output_resources = [{
        amis       = [{ account_id = "000000000000", description = "", image = "ami-0b4ed0000000000b2", name = "ithildin-shadow-vm", region = "us-east-1" }]
        containers = []
      }]
    }
  }

  mock_resource "aws_launch_template" {
    defaults = {
      id             = "lt-0123456789abcdef0"
      latest_version = 1
    }
  }
}


# Canonical's image as AWS describes it.
override_data {
  target = data.aws_ami.parent
  values = {
    owner_id     = "099720109477"
    architecture = "arm64"
    name         = "ubuntu/images/hvm-ssd-gp3/ubuntu-resolute-26.04-arm64-server-20261127"
  }
}

variables {
  environment = "shadow"
  name_prefix = "ithildin-shadow"
  capacity    = 1
  hours       = { start = "08:30", stop = "22:00" }
  host_files = {
    "ithildin_host.py"                     = "d329be9e3aea365ba02a318d9392e22abd64076bb7e33eaaacd8b3f29b7f6de8"
    "ithildin_provision.py"                = "9afbc07eff35a28137e045624516e27201e86b89d3727b6ebecf0e6b49f65b0e"
    "shadow/machine.toml"                  = "8a12478d3f3301f03d819ec3afabb98bc4584f540d92753b8589a74338e8e7e4"
    "shadow/systemd/ithildin-hook.service" = "8864b17444ee3d899a854dc9b28317e33e241780fcc642313ab21e4d1882ddfe"
  }
  host_commit = "0123456789abcdef0123456789abcdef01234567"
  lake_bucket = "example-lake"
  lake_prefix = "lake"
}

# -- the VM ------------------------------------------------------------------------

run "the_group_is_one_vm_from_a_numbered_template_version_held_by_its_launch_hook" {
  command = plan

  assert {
    condition = (
      aws_autoscaling_group.vm.name == "ithildin-shadow-vm"
      && aws_autoscaling_group.vm.min_size == 0
      && aws_autoscaling_group.vm.max_size == 2
      && aws_autoscaling_group.vm.wait_for_capacity_timeout == "0"
    )
    error_message = "The group is not ithildin-shadow-vm, able to hold no VM outside its hours and a refresh's second VM inside them, with the provider's capacity wait off."
  }

  assert {
    condition     = output.vm.template_version == "1"
    error_message = "The group names its template by $Latest, $Default or no number, which a refresh cannot roll back to."
  }

  assert {
    condition = (
      output.vm.group_hook.name == "ithildin-shadow-launch"
      && output.vm.group_hook.lifecycle_transition == "autoscaling:EC2_INSTANCE_LAUNCHING"
      && output.vm.group_hook.default_result == "ABANDON"
    )
    error_message = "The group's launch hook is not ithildin-shadow-launch, given at creation, abandoning a VM that never completes it."
  }
}

run "the_launch_template_is_the_owners_machine_on_the_baked_image_with_imdsv2_alone" {
  command = plan

  assert {
    condition     = aws_launch_template.vm.image_id == "ami-0b4ed0000000000a1" && output.vm.image == "ami-0b4ed0000000000a1"
    error_message = "The launch template does not name the image the lookup found by the inputs' key."
  }

  assert {
    condition = (
      aws_launch_template.vm.instance_type == "t4g.large"
      && aws_launch_template.vm.credit_specification[0].cpu_credits == "unlimited"
      && aws_launch_template.vm.block_device_mappings[0].ebs[0].volume_size == 20
      && aws_launch_template.vm.block_device_mappings[0].ebs[0].volume_type == "gp3"
      && aws_launch_template.vm.block_device_mappings[0].ebs[0].encrypted == "true"
    )
    error_message = "The launch template is not a t4g.large in unlimited mode with an encrypted 20 GB gp3 root volume."
  }

  assert {
    condition = (
      aws_launch_template.vm.metadata_options[0].http_tokens == "required"
      && aws_launch_template.vm.metadata_options[0].http_put_response_hop_limit == 1
      && aws_launch_template.vm.metadata_options[0].http_endpoint == "enabled"
    )
    error_message = "The VM's metadata service does not require IMDSv2 with a hop limit of 1."
  }

  assert {
    condition     = aws_launch_template.vm.iam_instance_profile[0].name == "ithildin-shadow-vm" && aws_launch_template.vm.update_default_version == false
    error_message = "The template does not carry the VM's instance profile, or moves its default version."
  }

  assert {
    condition     = output.vm.start_up_bytes <= 16384
    error_message = "The start-up data is longer than AWS's 16 KB."
  }

  assert {
    condition     = output.vm.zone_id == "use1-az1"
    error_message = "The subnet is not in the first zone, by id, that offers the machine."
  }
}

run "the_security_group_lets_in_nothing_and_out_https_and_ntp_alone" {
  command = plan

  assert {
    condition     = length(aws_security_group.vm.ingress) == 0
    error_message = "The VM's security group lets something in."
  }

  assert {
    condition = toset([for e in aws_security_group.vm.egress : "${e.protocol}/${e.from_port}-${e.to_port}/${join(",", e.cidr_blocks)}"]) == toset([
      "tcp/443-443/0.0.0.0/0",
      "udp/123-123/0.0.0.0/0",
    ])
    error_message = "The VM's security group lets out more than HTTPS and NTP."
  }

  # EC2 refuses a description of 256 characters or more, or one holding a character outside
  # this set, such as an apostrophe, and refuses it only at the apply.
  assert {
    condition = alltrue([for d in concat([aws_security_group.vm.description], [for e in aws_security_group.vm.egress : e.description]) :
      can(regex("^[a-zA-Z0-9. _:/()#,@\\[\\]+=&;{}!$*-]{0,255}$", d))
    ])
    error_message = "A description on the VM's security group holds a character EC2 refuses."
  }

  assert {
    condition     = aws_vpc_endpoint.s3.vpc_endpoint_type == "Gateway" && aws_vpc_endpoint.s3.service_name == "com.amazonaws.us-east-1.s3"
    error_message = "S3 is not reached through a gateway endpoint."
  }
}

run "every_ec2_resource_and_the_group_carry_the_environment_tag" {
  command = plan

  # With no image of its inputs, the plan also makes the build's infrastructure configuration.
  override_data {
    target = data.aws_ami_ids.built
    values = {
      ids = []
    }
  }

  assert {
    condition = alltrue([for tags in [
      aws_vpc.vm.tags, aws_internet_gateway.vm.tags, aws_subnet.vm.tags, aws_route_table.vm.tags,
      aws_vpc_endpoint.s3.tags, aws_security_group.vm.tags, aws_launch_template.vm.tags,
      aws_imagebuilder_infrastructure_configuration.vm[0].tags,
    ] : tags["ithildin:environment"] == "shadow"])
    error_message = "An EC2 resource lacks the tag the VM change credential's grants require."
  }

  assert {
    condition     = alltrue([for s in aws_launch_template.vm.tag_specifications : s.tags["ithildin:environment"] == "shadow"])
    error_message = "A VM, volume or network interface the template launches lacks the environment's tag."
  }
}

run "an_image_of_another_ubuntu_release_is_refused" {
  command = plan

  override_data {
    target = data.aws_ami.parent
    values = {
      owner_id     = "099720109477"
      architecture = "arm64"
      name         = "ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-arm64-server-20261127"
    }
  }

  expect_failures = [aws_launch_template.vm]
}

run "an_image_of_another_owner_is_refused" {
  command = plan

  override_data {
    target = data.aws_ami.parent
    values = {
      owner_id     = "111111111111"
      architecture = "arm64"
      name         = "ubuntu/images/hvm-ssd-gp3/ubuntu-resolute-26.04-arm64-server-20261127"
    }
  }

  expect_failures = [aws_launch_template.vm]
}

run "an_image_baked_from_another_parent_is_refused" {
  command = plan

  override_data {
    target = data.aws_ami.vm
    values = {
      architecture = "arm64"
      tags = {
        "ithildin:environment"  = "shadow"
        "ithildin:parent-image" = "ami-0000000000000000f"
      }
    }
  }

  expect_failures = [aws_launch_template.vm]
}

run "an_image_baked_for_another_environment_is_refused" {
  command = plan

  override_data {
    target = data.aws_ami.vm
    values = {
      architecture = "arm64"
      tags = {
        "ithildin:environment"  = "paper"
        "ithildin:parent-image" = "ami-031e7294c1e3c8a56"
      }
    }
  }

  expect_failures = [aws_launch_template.vm]
}

run "an_image_for_another_architecture_is_refused" {
  command = plan

  override_data {
    target = data.aws_ami.vm
    values = {
      architecture = "x86_64"
      tags = {
        "ithildin:environment"  = "shadow"
        "ithildin:parent-image" = "ami-031e7294c1e3c8a56"
      }
    }
  }

  expect_failures = [aws_launch_template.vm]
}

run "a_found_image_builds_nothing" {
  command = plan

  assert {
    condition = (
      length(aws_imagebuilder_component.vm) == 0
      && length(aws_imagebuilder_image_recipe.vm) == 0
      && length(aws_imagebuilder_distribution_configuration.vm) == 0
      && length(aws_imagebuilder_image.vm) == 0
      && length(aws_imagebuilder_infrastructure_configuration.vm) == 0
    )
    error_message = "A plan builds an image although one of the same inputs exists."
  }

  # The lookup reads only this account's available images that carry the key and shadow's tag.
  assert {
    condition = (
      data.aws_ami_ids.built.owners == tolist(["self"])
      && { for f in data.aws_ami_ids.built.filter : f.name => toset(f.values) } == {
        "tag:ithildin:image-key"   = toset([output.vm.image_key])
        "tag:ithildin:environment" = toset(["shadow"])
        "state"                    = toset(["available"])
      }
      && data.aws_ami.vm.owners == tolist(["self"])
    )
    error_message = "The image lookup reads images other than this account's, of these inputs, for shadow."
  }
}

run "an_image_is_built_only_where_none_of_its_inputs_exists" {
  command = plan

  override_data {
    target = data.aws_ami_ids.built
    values = {
      ids = []
    }
  }

  assert {
    condition = (
      length(aws_imagebuilder_component.vm) == 1
      && length(aws_imagebuilder_image_recipe.vm) == 1
      && length(aws_imagebuilder_distribution_configuration.vm) == 1
      && length(aws_imagebuilder_image.vm) == 1
      && length(aws_imagebuilder_infrastructure_configuration.vm) == 1
    )
    error_message = "A plan with no image of its inputs builds none."
  }

  # Every record of one build is named by the key, so a build of other inputs never meets it.
  assert {
    condition = (
      aws_imagebuilder_component.vm[0].name == "ithildin-shadow-vm-${output.vm.image_key}"
      && aws_imagebuilder_image_recipe.vm[0].name == aws_imagebuilder_component.vm[0].name
      && aws_imagebuilder_distribution_configuration.vm[0].name == aws_imagebuilder_component.vm[0].name
      && aws_imagebuilder_infrastructure_configuration.vm[0].name == aws_imagebuilder_component.vm[0].name
      && can(regex("^[0-9a-f]{16}$", output.vm.image_key))
    )
    error_message = "A build's records are not named ithildin-shadow-vm-<key>."
  }

  # The component builds, then checks, with the two scripts.
  assert {
    condition = (
      [for p in yamldecode(aws_imagebuilder_component.vm[0].data).phases : p.name] == ["build", "validate"]
      && strcontains(yamldecode(aws_imagebuilder_component.vm[0].data).phases[0].steps[0].inputs.commands[0], "URIs: https://snapshot.ubuntu.com/ubuntu/20261130T000000Z\n")
      && strcontains(yamldecode(aws_imagebuilder_component.vm[0].data).phases[0].steps[0].inputs.commands[0], "\nTypes: deb\n")
      && strcontains(yamldecode(aws_imagebuilder_component.vm[0].data).phases[0].steps[0].inputs.commands[0], "echo \"8951c515bd53f48b5b98803441d88673651beac96cebbc07a04c3311867148e5  $gh_deb\" | sha256sum -c --quiet\ndpkg -i")
      && strcontains(yamldecode(aws_imagebuilder_component.vm[0].data).phases[1].steps[0].inputs.commands[0], "= \"2.106.0\"")
      && aws_imagebuilder_component.vm[0].platform == "Linux"
    )
    error_message = "The component does not install Docker from the snapshot and gh by its SHA-256, then check the image."
  }

  assert {
    condition = (
      aws_imagebuilder_image_recipe.vm[0].parent_image == "ami-031e7294c1e3c8a56"
      && aws_imagebuilder_image_recipe.vm[0].systems_manager_agent[0].uninstall_after_build == false
      && length(aws_imagebuilder_image_recipe.vm[0].component) == 1
    )
    error_message = "The recipe does not bake the one component into Canonical's pinned image."
  }

  assert {
    condition = (
      [for d in aws_imagebuilder_distribution_configuration.vm[0].distribution : one(d.ami_distribution_configuration).ami_tags] == [tomap({
        Name                    = "ithildin-shadow-vm"
        "ithildin:environment"  = "shadow"
        "ithildin:image-key"    = output.vm.image_key
        "ithildin:parent-image" = "ami-031e7294c1e3c8a56"
        "ithildin:apt-snapshot" = "20261130T000000Z"
        "ithildin:gh-version"   = "2.106.0"
      })]
      && [for d in aws_imagebuilder_distribution_configuration.vm[0].distribution : d.region] == ["us-east-1"]
    )
    error_message = "The image does not carry its key, its parent, its pins and shadow's tag, in shadow's region."
  }

  # Image Builder distributes under its own service-linked role, which may share an image,
  # write a launch template or encrypt under another account's key, and no grant can name
  # what a distribution holds. So this is the one limit on a share with a named account, a
  # copy, an export, a write and a key: the distribution makes the image in shadow's account,
  # names no key, and does nothing else. The account's block on public sharing of images
  # also stops a public share.
  assert {
    condition = alltrue([
      for d in aws_imagebuilder_distribution_configuration.vm[0].distribution : (
        length(d.launch_template_configuration) == 0
        && length(d.container_distribution_configuration) == 0
        && length(d.fast_launch_configuration) == 0
        && length(d.s3_export_configuration) == 0
        && length(d.ssm_parameter_configuration) == 0
        && length(coalesce(d.license_configuration_arns, [])) == 0
        && alltrue([
          for a in d.ami_distribution_configuration : (
            length(a.launch_permission) == 0
            && length(coalesce(a.target_account_ids, [])) == 0
            && a.kms_key_id == null
          )
        ])
      )
    ])
    error_message = "The distribution shares, copies, exports, writes or encrypts under a named key, beyond the image in shadow's account."
  }

  assert {
    condition = (
      aws_imagebuilder_image.vm[0].image_tests_configuration[0].image_tests_enabled == false
      && aws_imagebuilder_image.vm[0].enhanced_image_metadata_enabled == false
    )
    error_message = "The build runs Image Builder's test phase or its inventory, which the VM's own launch hook stands in for."
  }

  assert {
    condition     = aws_launch_template.vm.image_id == "ami-0b4ed0000000000b2"
    error_message = "The launch template does not name the image the build made."
  }
}

run "an_image_is_built_only_from_canonicals_image_of_the_release" {
  command = plan

  override_data {
    target = data.aws_ami_ids.built
    values = {
      ids = []
    }
  }

  override_data {
    target = data.aws_ami.parent
    values = {
      owner_id     = "099720109477"
      architecture = "arm64"
      name         = "ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-arm64-server-20261127"
    }
  }

  expect_failures = [aws_imagebuilder_image_recipe.vm]
}

run "an_image_is_built_only_from_a_parent_canonical_owns" {
  command = plan

  override_data {
    target = data.aws_ami_ids.built
    values = {
      ids = []
    }
  }

  override_data {
    target = data.aws_ami.parent
    values = {
      owner_id     = "111111111111"
      architecture = "arm64"
      name         = "ubuntu/images/hvm-ssd-gp3/ubuntu-resolute-26.04-arm64-server-20261127"
    }
  }

  expect_failures = [aws_imagebuilder_image_recipe.vm]
}

run "the_image_build_runs_in_the_vms_network_on_its_machine_with_imdsv2_alone" {
  command = plan

  override_data {
    target = data.aws_ami_ids.built
    values = {
      ids = []
    }
  }

  assert {
    condition = (
      aws_imagebuilder_infrastructure_configuration.vm[0].instance_profile_name == "ithildin-shadow-image"
      && aws_imagebuilder_infrastructure_configuration.vm[0].instance_types == toset(["t4g.large"])
      && aws_imagebuilder_infrastructure_configuration.vm[0].terminate_instance_on_failure == true
      && aws_imagebuilder_infrastructure_configuration.vm[0].instance_metadata_options[0].http_tokens == "required"
      && aws_imagebuilder_infrastructure_configuration.vm[0].instance_metadata_options[0].http_put_response_hop_limit == 1
      && aws_imagebuilder_infrastructure_configuration.vm[0].resource_tags["ithildin:environment"] == "shadow"
      && aws_imagebuilder_infrastructure_configuration.vm[0].subnet_id == aws_subnet.vm.id
      && aws_imagebuilder_infrastructure_configuration.vm[0].security_group_ids == toset([aws_security_group.vm.id])
      && aws_imagebuilder_infrastructure_configuration.vm[0].name == "ithildin-shadow-vm-${output.vm.image_key}"
    )
    error_message = "The image build does not run on the VM's machine type, under the image build's role, with IMDSv2 alone, terminated on failure."
  }

  # Image Builder refuses a build's settings whose instance tags hold a reserved key, which the
  # mock provider here does not. CreateInfrastructureConfiguration's API reference reserves
  # Name, CreatedBy, Ec2ImageBuilderArn, Tags and any key that starts with aws:. On 2026-12-04
  # the refusal of Name failed shadow's apply.
  assert {
    condition = (
      length(setintersection(
        toset(keys(aws_imagebuilder_infrastructure_configuration.vm[0].resource_tags)),
        toset(["Name", "CreatedBy", "Ec2ImageBuilderArn", "Tags"]),
      )) == 0
      && alltrue([for k in keys(aws_imagebuilder_infrastructure_configuration.vm[0].resource_tags) : !startswith(k, "aws:")])
    )
    error_message = "The image build's instance tags hold a key Image Builder reserves: Name, CreatedBy, Ec2ImageBuilderArn, Tags, or one that starts with aws:."
  }

  # The build reaches the internet through a public address, which the subnet gives it.
  assert {
    condition     = aws_subnet.vm.map_public_ip_on_launch == true
    error_message = "The subnet gives the image build no public address, so it cannot reach its packages."
  }
}

run "the_template_carries_the_start_up_data_and_every_launched_resource_is_tagged" {
  command = plan

  assert {
    condition = (
      strcontains(base64decode(aws_launch_template.vm.user_data), "0123456789abcdef0123456789abcdef01234567")
      && strcontains(base64decode(aws_launch_template.vm.user_data), "lake_bucket = \"example-lake\"")
      && length(base64decode(aws_launch_template.vm.user_data)) <= 16384
    )
    error_message = "The launch template's user data is not the start-up data, with the host commit and the lake, under 16 KB."
  }

  assert {
    condition     = toset([for s in aws_launch_template.vm.tag_specifications : s.resource_type]) == toset(["instance", "volume", "network-interface"])
    error_message = "The template does not tag every instance, volume and network interface it launches."
  }

  assert {
    condition     = [for t in aws_autoscaling_group.vm.tag : "${t.key}=${t.value}"] == ["ithildin:environment=shadow"]
    error_message = "The group does not carry the environment's tag."
  }

  assert {
    condition = (
      aws_launch_template.vm.network_interfaces[0].associate_public_ip_address == "true"
      && [for r in aws_route_table.vm.route : r.cidr_block] == ["0.0.0.0/0"]
    )
    error_message = "The VM gets no public address, or its subnet's table has no route to the internet."
  }
}

run "the_subnet_and_the_s3_endpoint_use_the_vms_route_table" {
  command = apply

  assert {
    condition = (
      aws_route_table_association.vm.route_table_id == aws_route_table.vm.id
      && aws_route_table_association.vm.subnet_id == aws_subnet.vm.id
      && aws_vpc_endpoint.s3.route_table_ids == toset([aws_route_table.vm.id])
      && one(aws_route_table.vm.route).gateway_id == aws_internet_gateway.vm.id
    )
    error_message = "The subnet, its route to the internet or the S3 endpoint does not use the VM's route table."
  }
}

# -- the text that rolls shadow's VM -----------------------------------------------------

# The start-up data and the image's scripts are what a launch template version and an image
# key are made from, so a byte of either that moves rolls shadow's VM. These hold the start-up
# data to the text the module rendered at #811, which starts shadow's evening step, and the image's
# document to the text it rendered at #486, the last change meant to bake an image, from the
# same stand-in host files, commit and lake. A change meant to roll the VM writes the new text
# here, in the change that names the roll.
run "the_start_up_data_and_the_images_document_are_the_text_last_rendered_to_roll_the_vm" {
  command = plan

  variables {
    lake_bucket = "lake-bucket"
  }

  assert {
    condition     = local.start_up == file("${path.module}/tests/rendered/start_up.txt")
    error_message = "The start-up data differs from the text rendered for #811, so shadow's VM would roll."
  }

  assert {
    condition     = local.image_document == file("${path.module}/tests/rendered/image_document.txt")
    error_message = "The image's document differs from the text rendered for #486, so shadow would bake a new image."
  }

  assert {
    condition     = output.vm.image_key == "ba0b3eef8660769e" && base64decode(aws_launch_template.vm.user_data) == local.start_up
    error_message = "The image key is not the one rendered for #486, ba0b3eef8660769e, or the template does not carry the start-up data."
  }
}

# -- another environment -----------------------------------------------------------------

# AWS lowers a group's size to its maximum, so 0 ends the VM at the apply, and no start
# brings one back.
run "a_group_at_capacity_0_keeps_no_vm" {
  command = plan

  variables {
    capacity = 0
  }

  assert {
    condition     = aws_autoscaling_group.vm.min_size == 0 && aws_autoscaling_group.vm.max_size == 0
    error_message = "A capacity of 0 does not take the group to no VM."
  }

  assert {
    condition     = aws_autoscaling_schedule.start.desired_capacity == 0 && aws_autoscaling_schedule.stop.desired_capacity == 0
    error_message = "A group taken down has a start that asks for a VM."
  }
}

run "the_hours_start_the_vm_on_weekdays_and_stop_it_every_day_in_new_york_time" {
  command = plan

  assert {
    condition = (
      aws_autoscaling_schedule.start.scheduled_action_name == "ithildin-shadow-vm-start"
      && aws_autoscaling_schedule.start.recurrence == "30 8 * * 1-5"
      && aws_autoscaling_schedule.start.desired_capacity == 1
      && aws_autoscaling_schedule.start.time_zone == "America/New_York"
    )
    error_message = "The start does not raise the group to one VM at 08:30 New York time on weekdays."
  }

  assert {
    condition = (
      aws_autoscaling_schedule.stop.scheduled_action_name == "ithildin-shadow-vm-stop"
      && aws_autoscaling_schedule.stop.recurrence == "0 22 * * *"
      && aws_autoscaling_schedule.stop.desired_capacity == 0
      && aws_autoscaling_schedule.stop.time_zone == "America/New_York"
    )
    error_message = "The stop does not lower the group to no VM at 22:00 New York time every day."
  }

  # A bound a timer wrote would differ from the code's until the next apply, and page as drift.
  assert {
    condition = alltrue([
      for timer in [aws_autoscaling_schedule.start, aws_autoscaling_schedule.stop] :
      timer.min_size == -1 && timer.max_size == -1 && timer.autoscaling_group_name == "ithildin-shadow-vm"
    ])
    error_message = "A timer changes the group's minimum or maximum, or is not the VM's group's."
  }
}

# The one setting turns the hours off. The timers stay, since the apply may delete neither.
run "no_hours_run_the_vm_all_day_and_night" {
  command = plan

  variables {
    hours = null
  }

  assert {
    condition     = aws_autoscaling_group.vm.min_size == 1 && aws_autoscaling_group.vm.max_size == 2
    error_message = "With no hours the group may hold no VM."
  }

  assert {
    condition     = aws_autoscaling_schedule.start.desired_capacity == 1 && aws_autoscaling_schedule.stop.desired_capacity == 1
    error_message = "With no hours a timer still stops the VM."
  }

  assert {
    condition     = aws_autoscaling_schedule.start.recurrence == "30 22 * * *" && aws_autoscaling_schedule.stop.recurrence == "0 23 * * *"
    error_message = "With no hours a timer runs at another time. AWS refuses two at one time, and the stop's old time is its next run once the hours are set again, so it must fall outside every session."
  }
}

run "no_hours_at_capacity_0_keep_no_vm" {
  command = plan

  variables {
    hours    = null
    capacity = 0
  }

  assert {
    condition     = aws_autoscaling_group.vm.min_size == 0 && aws_autoscaling_group.vm.max_size == 0 && aws_autoscaling_schedule.start.desired_capacity == 0 && aws_autoscaling_schedule.stop.desired_capacity == 0
    error_message = "With no hours a capacity of 0 still asks for a VM."
  }
}

run "an_hour_that_is_no_time_of_day_is_refused" {
  command = plan

  variables {
    hours = { start = "8:30", stop = "24:00" }
  }

  expect_failures = [var.hours]
}

# As on paper, whose VM ends itself and whose stop is the latest a night may run.
run "a_stop_may_fall_before_the_start" {
  command = plan

  variables {
    hours = { start = "08:30", stop = "08:00" }
  }

  assert {
    condition     = aws_autoscaling_schedule.start.recurrence == "30 8 * * 1-5" && aws_autoscaling_schedule.stop.recurrence == "0 8 * * *"
    error_message = "The stop does not fall each morning before the start."
  }
}

run "hours_that_start_and_stop_at_once_are_refused" {
  command = plan

  variables {
    hours = { start = "08:30", stop = "08:30" }
  }

  expect_failures = [var.hours]
}

run "a_capacity_above_1_is_refused" {
  command = plan

  variables {
    capacity = 2
  }

  expect_failures = [var.capacity]
}

# Paper's names, tags and image lookup, from the same module. The image is one paper's
# account baked for paper.
run "another_environment_names_and_tags_everything_by_its_own_prefix_and_name" {
  command = plan

  variables {
    environment = "paper"
    name_prefix = "ithildin-paper"
  }

  override_data {
    target = data.aws_ami.vm
    values = {
      architecture = "arm64"
      tags = {
        "ithildin:environment"  = "paper"
        "ithildin:parent-image" = "ami-031e7294c1e3c8a56"
      }
    }
  }

  assert {
    condition = (
      aws_autoscaling_group.vm.name == "ithildin-paper-vm"
      && output.vm.group_hook.name == "ithildin-paper-launch"
      && aws_launch_template.vm.name == "ithildin-paper-vm"
      && aws_launch_template.vm.iam_instance_profile[0].name == "ithildin-paper-vm"
      && aws_security_group.vm.name == "ithildin-paper-vm"
      && aws_security_group.vm.description == "Paper VM: no inbound rule, and out only HTTPS and the public time server"
    )
    error_message = "A name does not follow the environment's prefix."
  }

  assert {
    condition = (
      [for t in aws_autoscaling_group.vm.tag : "${t.key}=${t.value}"] == ["ithildin:environment=paper"]
      && aws_vpc.vm.tags["ithildin:environment"] == "paper"
      && { for f in data.aws_ami_ids.built.filter : f.name => toset(f.values) }["tag:ithildin:environment"] == toset(["paper"])
      && strcontains(local.start_up, "install \"$fetched\" paper\n")
      && strcontains(local.start_up, "--group ithildin-paper-vm --hook ithildin-paper-launch")
    )
    error_message = "The group, the network, the image lookup or the start-up data does not name the environment."
  }

  # The key takes the parent, the two scripts and the document's template before its
  # environment's name is filled in, so paper's image carries the key of the inputs shadow
  # ran, though the rendered document names each environment's VM.
  assert {
    condition     = output.vm.image_key == "ba0b3eef8660769e" && strcontains(local.image_document, "name: ithildin-paper-vm\n")
    error_message = "Paper's image key differs from shadow's for the same build, so paper's image would not carry the key of the inputs shadow ran."
  }
}

run "an_image_baked_for_the_environment_is_refused_on_another" {
  command = plan

  variables {
    environment = "paper"
    name_prefix = "ithildin-paper"
  }

  expect_failures = [aws_launch_template.vm]
}

# Paper's image build, under paper's names and the profile paper's bootstrap creates.
run "another_environment_builds_its_image_under_its_own_names_and_profile" {
  command = plan

  variables {
    environment = "paper"
    name_prefix = "ithildin-paper"
  }

  override_data {
    target = data.aws_ami_ids.built
    values = {
      ids = []
    }
  }

  override_data {
    target = data.aws_ami.vm
    values = {
      architecture = "arm64"
      tags = {
        "ithildin:environment"  = "paper"
        "ithildin:parent-image" = "ami-031e7294c1e3c8a56"
      }
    }
  }

  assert {
    condition = (
      aws_imagebuilder_infrastructure_configuration.vm[0].instance_profile_name == "ithildin-paper-image"
      && aws_imagebuilder_infrastructure_configuration.vm[0].description == "Where paper's VM image is built."
      && aws_imagebuilder_infrastructure_configuration.vm[0].resource_tags["ithildin:environment"] == "paper"
      && aws_imagebuilder_component.vm[0].name == "ithildin-paper-vm-${output.vm.image_key}"
      && aws_imagebuilder_image_recipe.vm[0].name == aws_imagebuilder_component.vm[0].name
      && aws_imagebuilder_distribution_configuration.vm[0].name == aws_imagebuilder_component.vm[0].name
      && aws_imagebuilder_infrastructure_configuration.vm[0].name == aws_imagebuilder_component.vm[0].name
    )
    error_message = "Paper's image build does not run under ithildin-paper-image, or its records are not named ithildin-paper-vm-<key>."
  }

  assert {
    condition = alltrue([
      for d in aws_imagebuilder_distribution_configuration.vm[0].distribution : (
        one(d.ami_distribution_configuration).name == "ithildin-paper-vm-${output.vm.image_key}-{{ imagebuilder:buildDate }}"
        && one(d.ami_distribution_configuration).ami_tags["Name"] == "ithildin-paper-vm"
        && one(d.ami_distribution_configuration).ami_tags["ithildin:environment"] == "paper"
      )
    ])
    error_message = "Paper's image is not named for paper or does not carry paper's tag."
  }

  # The same refusal as shadow's run, with paper's inputs, so no branch on the environment can
  # share, copy, export, write or name a key for paper's image alone. The region check is the
  # one shadow's run makes in its own assert, which refuses a copy to another region.
  assert {
    condition = alltrue([
      for d in aws_imagebuilder_distribution_configuration.vm[0].distribution : (
        d.region == "us-east-1"
        && length(d.launch_template_configuration) == 0
        && length(d.container_distribution_configuration) == 0
        && length(d.fast_launch_configuration) == 0
        && length(d.s3_export_configuration) == 0
        && length(d.ssm_parameter_configuration) == 0
        && length(coalesce(d.license_configuration_arns, [])) == 0
        && alltrue([
          for a in d.ami_distribution_configuration : (
            length(a.launch_permission) == 0
            && length(coalesce(a.target_account_ids, [])) == 0
            && a.kms_key_id == null
          )
        ])
      )
    ])
    error_message = "Paper's distribution shares, copies, exports, writes or encrypts under a named key, beyond the image in paper's account and region."
  }
}

run "a_name_prefix_of_another_environment_is_refused" {
  command = plan

  variables {
    environment = "paper"
    name_prefix = "ithildin-shadow"
  }

  expect_failures = [var.name_prefix]
}

# Each run below shows that one input's check refuses a value. What each check lets through
# is held by tests/test_shadow_vm.py, which pins every check's whole condition.
run "an_environment_that_is_not_one_lowercase_word_is_refused" {
  command = plan

  # The prefix matches, so only the environment's own check refuses this.
  variables {
    environment = "paper-2"
    name_prefix = "ithildin-paper-2"
  }

  expect_failures = [var.environment]
}

run "a_host_file_without_its_sha256_is_refused" {
  command = plan

  variables {
    host_files = {
      "ithildin_host.py" = "not-a-sha256"
    }
  }

  expect_failures = [var.host_files]
}

run "no_host_file_is_refused" {
  command = plan

  variables {
    host_files = {}
  }

  expect_failures = [var.host_files]
}

run "a_host_commit_that_is_no_full_sha_is_refused" {
  command = plan

  variables {
    host_commit = "main"
  }

  expect_failures = [var.host_commit]
}

run "a_lake_bucket_that_is_no_s3_bucket_name_is_refused" {
  command = plan

  # 64 characters, one past S3's limit.
  variables {
    lake_bucket = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  }

  expect_failures = [var.lake_bucket]
}

run "a_lake_prefix_of_more_than_one_folder_is_refused" {
  command = plan

  variables {
    lake_prefix = "lake/raw"
  }

  expect_failures = [var.lake_prefix]
}
