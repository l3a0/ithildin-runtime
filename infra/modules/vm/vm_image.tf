# The VM's image: Canonical's Ubuntu image with Docker and gh baked in, so a VM's start-up
# reaches neither Ubuntu's snapshot archive nor GitHub's releases. EC2 Image Builder bakes it,
# and only when no image of the same inputs exists. docs/architecture/07-deployment.md's
# "Where the VM's image comes from" says why it is built this way.
#
# 1. The inputs are Canonical's image, the archive's snapshot, gh's release and its SHA-256,
#    the build and check scripts, and the template of the document that runs them. Their
#    hash is the image's key, which names no environment, so shadow and paper bake one set
#    of inputs under one key.
# 2. The plan looks for an available image this account owns that carries the key as a tag.
#    Where one exists, the launch template names it and nothing is built.
# 3. Where none exists, the apply makes Image Builder's component, recipe, distribution and
#    infrastructure configuration under the key's name, and builds the image. The build
#    launches Canonical's image in the VM's subnet, runs vm_image.sh.tftpl, then
#    vm_image_check.sh.tftpl, makes the image with the key and the environment's tag, and
#    terminates the build instance.
# 4. The next plan finds the image by its key, so those records leave the state without
#    being deleted. The VM change credential, shadow's apply role or paper's VM change
#    role, deletes nothing, and every image it made stays until the owner deregisters it,
#    so a rollout can roll back to a launch template version that
#    names an earlier image while that image is still registered.
#
# A change to host/ alone changes none of the inputs, so it builds no image.

locals {
  # Canonical's Ubuntu 26.04 LTS for arm64, gp3, serial 20261127, from Canonical's image
  # locator. The launch template's precondition holds its name to .ubuntu-version, the
  # release the runtime's image and every CI runner use.
  parent_image   = "ami-031e7294c1e3c8a56"
  canonical      = "099720109477"
  ubuntu_release = trimspace(file("${path.module}/../../../.ubuntu-version"))

  # Docker comes from Ubuntu's archive at a fixed snapshot, over HTTPS, so each build from one
  # snapshot installs the same version. gh comes from GitHub's release, because the archive's
  # 2.46.0 has no `gh attestation`. Moving either builds a new image, which rolls out by
  # refresh.
  apt_snapshot = "20261130T000000Z"
  gh_version   = "2.106.0"
  gh_sha256    = "8951c515bd53f48b5b98803441d88673651beac96cebbc07a04c3311867148e5"

  image_build = templatefile("${path.module}/vm_image.sh.tftpl", {
    apt_snapshot = local.apt_snapshot
    gh_version   = local.gh_version
    gh_sha256    = local.gh_sha256
  })
  image_check = templatefile("${path.module}/vm_image_check.sh.tftpl", {
    gh_version = local.gh_version
  })
  image_document = templatefile("${path.module}/vm_image.yml.tftpl", {
    name  = local.vm_name
    build = local.image_build
    check = local.image_check
  })

  # The key names every record of one build. The two scripts carry the snapshot and gh, so
  # they, the parent image and the component's document are every input. The document is
  # hashed as its template, before it is rendered, because the rendered text opens with the
  # environment's name, and the key would then differ between shadow and paper for one
  # build. So paper bakes under the key of the inputs shadow ran, and a change to the
  # document's steps still makes a new key.
  image_key = substr(sha256(jsonencode([
    local.parent_image, file("${path.module}/vm_image.yml.tftpl"), local.image_build, local.image_check,
  ])), 0, 16)
  image_name = "${local.vm_name}-${local.image_key}"

  # The image already built from these inputs, newest first, if there is one.
  image_built = length(data.aws_ami_ids.built.ids) > 0
  vm_image = (
    local.image_built
    ? data.aws_ami_ids.built.ids[0]
    : one(one(aws_imagebuilder_image.vm[0].output_resources).amis).image
  )
}

data "aws_ami_ids" "built" {
  owners = ["self"]

  filter {
    name   = "tag:ithildin:image-key"
    values = [local.image_key]
  }

  filter {
    name   = "tag:ithildin:environment"
    values = [var.environment]
  }

  filter {
    name   = "state"
    values = ["available"]
  }
}

# The parent, read to hold it to Canonical, arm64 and the release .ubuntu-version names.
data "aws_ami" "parent" {
  owners = [local.canonical]

  filter {
    name   = "image-id"
    values = [local.parent_image]
  }
}

# Where the build runs: the VM's own machine type, subnet and security group, which lets out
# HTTPS and the time server alone. The build instance holds the image build's role from the
# environment's bootstrap, requires IMDSv2, and is terminated when its build fails. Like every
# record of a build, it is named by the key and forgotten rather than deleted, so a revert of
# this file, or an apply that finds the image, deletes nothing the VM change credential may
# not delete.
resource "aws_imagebuilder_infrastructure_configuration" "vm" {
  count = local.image_built ? 0 : 1

  name                          = local.image_name
  description                   = "Where ${var.environment}'s VM image is built."
  instance_profile_name         = "${var.name_prefix}-image"
  instance_types                = [local.instance_type]
  subnet_id                     = aws_subnet.vm.id
  security_group_ids            = [aws_security_group.vm.id]
  terminate_instance_on_failure = true

  instance_metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  # Image Builder refuses the keys Name, CreatedBy, Ec2ImageBuilderArn and Tags here, and any
  # key that starts with aws:, as reserved. CreateInfrastructureConfiguration's API reference
  # lists them under resourceTags.
  resource_tags = local.vm_tags
  tags          = local.vm_tags

  lifecycle {
    destroy = false
  }
}

resource "aws_imagebuilder_component" "vm" {
  count = local.image_built ? 0 : 1

  name     = local.image_name
  version  = "1.0.0"
  platform = "Linux"
  data     = local.image_document
  tags     = local.vm_tags

  lifecycle {
    destroy = false
  }
}

resource "aws_imagebuilder_image_recipe" "vm" {
  count = local.image_built ? 0 : 1

  name         = local.image_name
  version      = "1.0.0"
  parent_image = local.parent_image

  component {
    component_arn = aws_imagebuilder_component.vm[0].arn
  }

  # The VM's owner opens Session Manager sessions on it through Canonical's agent.
  systems_manager_agent {
    uninstall_after_build = false
  }

  tags = local.vm_tags

  lifecycle {
    destroy = false

    precondition {
      condition = (
        data.aws_ami.parent.owner_id == local.canonical
        && data.aws_ami.parent.architecture == "arm64"
        && strcontains(data.aws_ami.parent.name, "-${local.ubuntu_release}-arm64-server-")
      )
      error_message = "The VM image's parent is not Canonical's Ubuntu ${local.ubuntu_release} for arm64, the release .ubuntu-version names."
    }
  }
}

# The image carries its key, its parent and its two pins as tags, beside the environment's
# tag, which is what lets the VM change credential launch it.
resource "aws_imagebuilder_distribution_configuration" "vm" {
  count = local.image_built ? 0 : 1

  name = local.image_name

  distribution {
    region = data.aws_region.current.region

    ami_distribution_configuration {
      name = "${local.image_name}-{{ imagebuilder:buildDate }}"
      ami_tags = merge(local.vm_tags, {
        Name                    = local.vm_name
        "ithildin:image-key"    = local.image_key
        "ithildin:parent-image" = local.parent_image
        "ithildin:apt-snapshot" = local.apt_snapshot
        "ithildin:gh-version"   = local.gh_version
      })
    }
  }

  tags = local.vm_tags

  lifecycle {
    destroy = false
  }
}

# The build. Image Builder's own test phase is off, because a refresh proves the image on the
# VM itself, whose launch hook is completed only once the host's checks pass. The wait stops
# at 45 minutes, inside the apply job's one-hour credentials, and a build that finishes after
# that is found by its key at the next plan.
resource "aws_imagebuilder_image" "vm" {
  count = local.image_built ? 0 : 1

  image_recipe_arn                 = aws_imagebuilder_image_recipe.vm[0].arn
  infrastructure_configuration_arn = aws_imagebuilder_infrastructure_configuration.vm[0].arn
  distribution_configuration_arn   = aws_imagebuilder_distribution_configuration.vm[0].arn
  enhanced_image_metadata_enabled  = false

  image_tests_configuration {
    image_tests_enabled = false
  }

  # The one group the environment's bootstrap makes with its retention, since Image Builder
  # would otherwise make a group named for each image, whose name carries its key.
  logging_configuration {
    log_group_name = "/aws/imagebuilder/${local.vm_name}"
  }

  tags = local.vm_tags

  timeouts {
    create = "45m"
  }

  lifecycle {
    destroy = false
  }
}
