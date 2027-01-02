# Plan-mode checks on paper's VM, against literals, under a mock provider.
# infra/modules/vm/tests/vm.tftest.hcl checks each resource of the module, with paper's inputs
# among others, and holds the image's distribution to the account it was built in. These
# read paper's VM through its output and the module's call.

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

  # The VM's image as AWS describes one paper's account baked, with the tags Image Builder's
  # distribution gives it. The parent's own description is overridden below.
  mock_data "aws_ami" {
    defaults = {
      owner_id     = "000000000000"
      architecture = "arm64"
      name         = "ithildin-paper-vm-0123456789abcdef-2026-12-05T00-00-00.000Z"
      tags = {
        "ithildin:environment"  = "paper"
        "ithildin:parent-image" = "ami-031e7294c1e3c8a56"
      }
    }
  }

  # An image of these inputs is already built, so a plan builds none. The run
  # "a_first_plan_bakes_papers_image" finds none.
  mock_data "aws_ami_ids" {
    defaults = {
      ids = ["ami-0b4ed0000000000c3"]
    }
  }

  mock_resource "aws_launch_template" {
    defaults = {
      id             = "lt-0123456789abcdef0"
      latest_version = 1
    }
  }

  # Image Builder's records, whose ARNs the next record checks.
  mock_resource "aws_imagebuilder_component" {
    defaults = {
      arn = "arn:aws:imagebuilder:us-east-1:000000000000:component/ithildin-paper-vm-0123456789abcdef/1.0.0/1"
    }
  }

  mock_resource "aws_imagebuilder_image_recipe" {
    defaults = {
      arn = "arn:aws:imagebuilder:us-east-1:000000000000:image-recipe/ithildin-paper-vm-0123456789abcdef/1.0.0"
    }
  }

  mock_resource "aws_imagebuilder_distribution_configuration" {
    defaults = {
      arn = "arn:aws:imagebuilder:us-east-1:000000000000:distribution-configuration/ithildin-paper-vm-0123456789abcdef"
    }
  }

  mock_resource "aws_imagebuilder_infrastructure_configuration" {
    defaults = {
      arn = "arn:aws:imagebuilder:us-east-1:000000000000:infrastructure-configuration/ithildin-paper-vm"
    }
  }

  # A build's output, the image it made.
  mock_resource "aws_imagebuilder_image" {
    defaults = {
      output_resources = [{
        amis       = [{ account_id = "000000000000", description = "", image = "ami-0b4ed0000000000d4", name = "ithildin-paper-vm", region = "us-east-1" }]
        containers = []
      }]
    }
  }
}

# Canonical's image as AWS describes it.
override_data {
  target = module.vm.data.aws_ami.parent
  values = {
    owner_id     = "099720109477"
    architecture = "arm64"
    name         = "ubuntu/images/hvm-ssd-gp3/ubuntu-resolute-26.04-arm64-server-20261127"
  }
}

variables {
  host_commit = "0123456789abcdef0123456789abcdef01234567"
  lake_bucket = "example-lake"
}

run "papers_vm_is_a_group_named_for_paper" {
  command = plan

  assert {
    condition = (
      output.vm.group == "ithildin-paper-vm"
      && output.vm.template_version == "1"
      && module.vm.vm.group_hook.name == "ithildin-paper-launch"
      && output.vm.group_hook.default_result == "ABANDON"
      && output.vm.hook_timeout == 3600
    )
    error_message = "Paper's group is not ithildin-paper-vm with the hook ithildin-paper-launch, on a numbered template version."
  }

  # One VM, since the first promotion has written paper's pin, #574. 0 is the rollback.
  assert {
    condition     = output.vm.capacity == 1
    error_message = "Paper's group does not keep one VM, though the first promotion has written its pin."
  }

  assert {
    condition     = output.vm.hours.start == "08:30" && output.vm.hours.stop == "08:00"
    error_message = "Paper's VM does not start at 08:30 on weekdays and stop by 08:00 each day, New York time."
  }

  assert {
    condition     = output.vm.image == "ami-0b4ed0000000000c3" && output.vm.image_key == "ba0b3eef8660769e"
    error_message = "Paper's VM does not boot the image its lookup found by the key shadow's image has for the same inputs."
  }

  assert {
    condition     = output.vm.start_up_bytes <= 16384 && output.vm.ubuntu_release == "26.04"
    error_message = "Paper's start-up data is longer than AWS's 16 KB, or its image is not of 26.04."
  }
}

# Paper's VM fetches its own host files and the two every environment shares, and no other
# environment's, each checked against its SHA-256 from this checkout.
run "papers_vm_fetches_papers_host_files" {
  command = plan

  assert {
    condition = output.vm.host_files == concat(
      ["ithildin_host.py", "ithildin_provision.py"],
      [for f in sort(fileset("${path.module}/../../../host/paper", "**")) : "paper/${f}"],
    ) && contains(output.vm.host_files, "paper/machine.toml")
    error_message = "Paper's VM does not fetch exactly host/ithildin_host.py, host/ithildin_provision.py and host/paper/."
  }

  assert {
    condition = output.vm.host_sha256 == tomap({
      for f in output.vm.host_files : f => filesha256("${path.module}/../../../host/${f}")
    })
    error_message = "Paper's VM does not check each of paper's host files against its SHA-256 from this checkout."
  }

  assert {
    condition     = output.vm.host_commit == "0123456789abcdef0123456789abcdef01234567"
    error_message = "Paper's VM does not fetch its host files from the commit the job passes."
  }
}

# infra/modules/vm/tests/vm.tftest.hcl's "an_image_baked_for_the_environment_is_refused_on_another"
# holds the launch template to an image baked for paper, with paper's inputs, since a test
# here cannot expect a failure inside the module.
# With no image of the key in paper's account, the plan bakes one, and the launch template
# names the build's image. infra/modules/vm/tests/vm.tftest.hcl's
# "another_environment_builds_its_image_under_its_own_names_and_profile" holds that build to
# paper's names and profile, and the distribution to paper's own account.
run "a_first_plan_bakes_papers_image" {
  command = plan

  override_data {
    target = module.vm.data.aws_ami_ids.built
    values = {
      ids = []
    }
  }

  assert {
    condition     = output.vm.image == "ami-0b4ed0000000000d4" && output.vm.image_key == "ba0b3eef8660769e"
    error_message = "Paper's first plan does not bake its image under the key of the inputs shadow ran."
  }
}

run "a_host_commit_that_is_no_full_sha_is_refused" {
  command = plan

  variables {
    host_commit = "main"
  }

  expect_failures = [var.host_commit]
}
