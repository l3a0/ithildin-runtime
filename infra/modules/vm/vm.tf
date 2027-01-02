# An environment's VM: an Auto Scaling group of one, its launch template, its launch hook and
# its network. infra/shadow/vm.tf calls this module for shadow, and infra/paper/vm/vm.tf for
# paper.
# docs/architecture/07-deployment.md's "Where it runs" and Rule 11's item 6 say why each
# piece is here. #323 holds the plan it was built from, and #484 the move into a module.
#
# 1. The network is a VPC of the VM's own with one public subnet, a route to the internet
#    and a gateway endpoint for S3. The VM has a public IPv4 address and no inbound rule.
#    It lets out HTTPS and the public time server alone. AWS's security groups filter
#    neither Amazon's DNS nor the link-local time server.
# 2. The launch template boots the VM's image, which vm_image.tf bakes from Canonical's
#    Ubuntu image with Docker and gh. Its start-up data, vm_start.sh.tftpl, fetches the
#    host's files from GitHub at one commit, checks each against its SHA-256 and starts the
#    units a boot starts.
# 3. The group names a numbered version of the template and never changes it here, because
#    a refresh rolls back only to the version the group named before it started. The
#    environment's apply job starts the refresh itself, with the version its own plan made,
#    as infra/ci/vm_rollout.py says.
# 4. The launch hook holds each new VM out of service until ithildin-hook.service completes
#    it. A start-up that fails once it has fetched the provisioning script abandons the VM
#    within minutes, and the hook's heartbeat abandons any other VM that never completes it.
#
# Every EC2 resource here carries the tag `ithildin:environment` from the call that creates
# it, because the VM change credential, shadow's apply role or paper's VM change role, may
# change only resources that carry it, as infra/modules/bootstrap/roles.tf says.
#
# The start-up data and the image's document are rendered from this module's templates. A
# change to the start-up data makes a new launch template version, and a change to either
# image script a new image key, and each rolls the VM. So tests/vm.tftest.hcl holds both
# texts to a rendered copy, which a change that means to roll the VM renders again.

terraform {
  required_version = "~> 1.13"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

locals {
  vm_name = "${var.name_prefix}-vm"
  # host/<environment>/machine.toml names the group and the hook, and
  # tests/test_shadow_vm.py holds the two equal for shadow, tests/test_vm_rollout.py for paper.
  vm_hook = "${var.name_prefix}-launch"
  vm_tags = { "ithildin:environment" = var.environment }

  # The machine, by the owner's ruling of 2026-12-03: 8 GiB on two arm64 vCPUs, in
  # unlimited CPU credit mode, so a new VM runs at full speed from its first minute. A
  # change of type moves CPU_BASELINE in src/ithildinruntime/monitoring/load.py with it.
  instance_type  = "t4g.large"
  root_volume_gb = 20

  # The longest the start-up data may run, which it enforces on itself.
  install_limit = 900
  # The units the hook waits on run one after another, settings, then firewall beside the
  # clock, then hook, up to their TimeoutStartSec in runtime/units.py's PROVISION_TIMEOUTS:
  # 300, the firewall's 600 over the clock's 500, and 1500 seconds, 2,400 in all. The heartbeat covers those and the install, with five minutes
  # to spare, so a slow VM that would pass is not abandoned. tests/test_shadow_vm.py holds
  # it above that sum.
  hook_timeout = 3600

  start_up = templatefile("${path.module}/vm_start.sh.tftpl", {
    install_limit = local.install_limit
    commit        = var.host_commit
    lake_bucket   = var.lake_bucket
    lake_prefix   = var.lake_prefix
    files         = var.host_files
    group         = local.vm_name
    hook          = local.vm_hook
    environment   = var.environment
  })
}

# -- the network --------------------------------------------------------------------

data "aws_region" "current" {}

# The zones that offer the machine, by zone id, which names one zone in every account.
data "aws_ec2_instance_type_offerings" "vm" {
  location_type = "availability-zone-id"

  filter {
    name   = "instance-type"
    values = [local.instance_type]
  }
}

resource "aws_vpc" "vm" {
  cidr_block = "10.42.0.0/24"
  tags       = merge(local.vm_tags, { Name = local.vm_name })
}

resource "aws_internet_gateway" "vm" {
  vpc_id = aws_vpc.vm.id
  tags   = merge(local.vm_tags, { Name = local.vm_name })
}

resource "aws_subnet" "vm" {
  vpc_id               = aws_vpc.vm.id
  cidr_block           = "10.42.0.0/26"
  availability_zone_id = sort(data.aws_ec2_instance_type_offerings.vm.locations)[0]
  # Image Builder's build instance takes its public address from the subnet, since its
  # infrastructure cannot ask for one, and it reaches the internet through it. The VM's
  # template asks for one itself.
  map_public_ip_on_launch = true
  tags                    = merge(local.vm_tags, { Name = local.vm_name })
}

resource "aws_route_table" "vm" {
  vpc_id = aws_vpc.vm.id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.vm.id
  }

  tags = merge(local.vm_tags, { Name = local.vm_name })
}

resource "aws_route_table_association" "vm" {
  subnet_id      = aws_subnet.vm.id
  route_table_id = aws_route_table.vm.id
}

# S3 is reached inside AWS's network, so the bucket, the lake and the pin never cross the
# internet.
resource "aws_vpc_endpoint" "s3" {
  vpc_id            = aws_vpc.vm.id
  service_name      = "com.amazonaws.${data.aws_region.current.region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [aws_route_table.vm.id]
  tags              = merge(local.vm_tags, { Name = local.vm_name })
}

resource "aws_security_group" "vm" {
  name = local.vm_name
  # EC2 refuses a security group whose description holds an apostrophe, or any character
  # outside letters, digits, spaces and ._-:/()#,@[]+=&;{}!$*, and tests/vm.tftest.hcl
  # checks it, because only an apply would find out. A new description replaces the group.
  description = "${title(var.environment)} VM: no inbound rule, and out only HTTPS and the public time server"
  vpc_id      = aws_vpc.vm.id

  # The VM's: GitHub's registry and file server, AWS's APIs and Session Manager. The image
  # build's, which runs here too: the archive's snapshot, GitHub's releases, Image Builder
  # and Systems Manager.
  egress {
    description = "HTTPS"
    protocol    = "tcp"
    from_port   = 443
    to_port     = 443
    cidr_blocks = ["0.0.0.0/0"]
  }

  # time.aws.com, whose addresses AWS moves, so no narrower range holds.
  egress {
    description = "NTP to the public time server"
    protocol    = "udp"
    from_port   = 123
    to_port     = 123
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = merge(local.vm_tags, { Name = local.vm_name })
}

# -- the launch template ------------------------------------------------------------

# The image the template names, read from this account's own images alone.
data "aws_ami" "vm" {
  owners = ["self"]

  filter {
    name   = "image-id"
    values = [local.vm_image]
  }
}

resource "aws_launch_template" "vm" {
  name          = local.vm_name
  image_id      = local.vm_image
  instance_type = local.instance_type
  user_data     = base64encode(local.start_up)

  # Each change makes a new numbered version and leaves the default where it is. The
  # group names the version it runs.
  update_default_version = false

  credit_specification {
    cpu_credits = "unlimited"
  }

  # The VM's role and profile, which the environment's bootstrap creates under this name.
  iam_instance_profile {
    name = "${var.name_prefix}-vm"
  }

  # IMDSv2 alone, one hop, so no container reaches the service through Docker's bridge.
  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
    instance_metadata_tags      = "disabled"
  }

  block_device_mappings {
    device_name = "/dev/sda1"

    ebs {
      volume_size           = local.root_volume_gb
      volume_type           = "gp3"
      encrypted             = true
      delete_on_termination = true
    }
  }

  network_interfaces {
    device_index                = 0
    associate_public_ip_address = true
    security_groups             = [aws_security_group.vm.id]
    delete_on_termination       = true
  }

  tag_specifications {
    resource_type = "instance"
    tags          = merge(local.vm_tags, { Name = local.vm_name })
  }

  tag_specifications {
    resource_type = "volume"
    tags          = local.vm_tags
  }

  tag_specifications {
    resource_type = "network-interface"
    tags          = local.vm_tags
  }

  tags = local.vm_tags

  lifecycle {
    # The image's parent is Canonical's, for arm64, of the release .ubuntu-version names,
    # because the forwarder reads the host's journal with the image's own journalctl.
    precondition {
      condition = (
        data.aws_ami.parent.owner_id == local.canonical
        && data.aws_ami.parent.architecture == "arm64"
        && strcontains(data.aws_ami.parent.name, "-${local.ubuntu_release}-arm64-server-")
      )
      error_message = "The VM image's parent is not Canonical's Ubuntu ${local.ubuntu_release} for arm64, the release .ubuntu-version names."
    }

    # The image is one this account baked for this environment from that parent, for
    # arm64. Its key needs no check here, since the image is either the build of this key or
    # the one the lookup found by it.
    precondition {
      condition = (
        data.aws_ami.vm.architecture == "arm64"
        && lookup(data.aws_ami.vm.tags, "ithildin:parent-image", "") == local.parent_image
        && lookup(data.aws_ami.vm.tags, "ithildin:environment", "") == var.environment
      )
      error_message = "The VM's image is not one this account baked for ${var.environment} from the parent vm_image.tf names."
    }

    # AWS takes at most 16 KB of start-up data, before its base64.
    precondition {
      condition     = length(local.start_up) <= 16384
      error_message = "The VM's start-up data is longer than AWS's 16 KB."
    }
  }
}

# -- the group ----------------------------------------------------------------------

resource "aws_autoscaling_group" "vm" {
  name                = local.vm_name
  vpc_zone_identifier = [aws_subnet.vm.id]
  # The group's size is not stated, because the hours below move it. An apply then leaves a
  # stopped VM stopped, and the drift check reads neither size as a difference. AWS raises
  # the size to a minimum above it and lowers it to a maximum below it. So a VM that runs all
  # day and night is a minimum of 1, and a capacity of 0 is a maximum of 0.
  min_size = var.hours == null ? var.capacity : 0
  # Room for a refresh's new VM beside the old one, at a maximum healthy percentage of 200.
  max_size          = var.capacity == 0 ? 0 : 2
  health_check_type = "EC2"

  # The provider would wait ten minutes for capacity, less than the hook's chain, and a
  # create that timed out would leave the group to be replaced at the next apply. The
  # apply job waits instead.
  wait_for_capacity_timeout = "0"

  launch_template {
    id      = aws_launch_template.vm.id
    version = tostring(aws_launch_template.vm.latest_version)
  }

  # Given at creation, so the first VM waits on it too. A hook added after the group
  # exists misses the VM the group launches when it is created.
  initial_lifecycle_hook {
    name                 = local.vm_hook
    lifecycle_transition = "autoscaling:EC2_INSTANCE_LAUNCHING"
    default_result       = "ABANDON"
    heartbeat_timeout    = local.hook_timeout
  }

  tag {
    key                 = "ithildin:environment"
    value               = var.environment
    propagate_at_launch = false
  }

  lifecycle {
    # The group names a new version only once a refresh with it succeeds, so the apply
    # never writes the template into the group. hashicorp/aws 6.73.0 would send it in
    # UpdateAutoScalingGroup before StartInstanceRefresh.
    ignore_changes = [launch_template]
  }
}

# -- the hours ----------------------------------------------------------------------

# Two of Auto Scaling's own timers on the group's size, in New York time through daylight
# saving. The start raises it to the capacity, and the stop lowers it to none.
#
# Both always exist, because the VM change credential may not delete one. With no hours set,
# each only writes the capacity again. Either way a capacity of 0 starts nothing.
#
# A timer whose hours change still runs next at its old time, since the provider sends that
# time back to AWS. So with no hours both times fall at night, where a stop set again ends no
# VM in a session.
#
# Protecting a VM from scale-in keeps it up past a stop, as docs/what-a-person-runs.md's
# "Run a VM outside its hours" says.
resource "aws_autoscaling_schedule" "start" {
  scheduled_action_name  = "${local.vm_name}-start"
  autoscaling_group_name = aws_autoscaling_group.vm.name
  time_zone              = "America/New_York"
  recurrence             = var.hours == null ? "30 22 * * *" : "${local.start_cron} * * 1-5"
  desired_capacity       = var.capacity
  # -1 leaves the group's own minimum and maximum as they are.
  min_size = -1
  max_size = -1
}

resource "aws_autoscaling_schedule" "stop" {
  scheduled_action_name  = "${local.vm_name}-stop"
  autoscaling_group_name = aws_autoscaling_group.vm.name
  time_zone              = "America/New_York"
  recurrence             = var.hours == null ? "0 23 * * *" : "${local.stop_cron} * * *"
  desired_capacity       = var.hours == null ? var.capacity : 0
  min_size               = -1
  max_size               = -1
}

locals {
  # "08:30" as cron's "30 8", its minute and then its hour.
  start_cron = try(join(" ", [for part in reverse(split(":", var.hours.start)) : tonumber(part)]), "")
  stop_cron  = try(join(" ", [for part in reverse(split(":", var.hours.stop)) : tonumber(part)]), "")
}

output "vm" {
  description = "What the apply job's refresh step reads, which is the group, the launch template, its newest version and the hook's timeout, and what a caller's tests read."
  value = {
    group           = aws_autoscaling_group.vm.name
    capacity        = var.capacity
    hours           = var.hours
    launch_template = aws_launch_template.vm.id
    latest_version  = aws_launch_template.vm.latest_version
    hook_timeout    = local.hook_timeout
    image           = local.vm_image
    image_key       = local.image_key
    start_up_bytes  = length(local.start_up)
    # A tuple, as the list the configuration gave before the move was, so the output's
    # type does not change. keys() lists the paths in lexical order, which is the order
    # shadow's list already has, and infra/shadow/tests/shadow.tftest.hcl holds it.
    host_files = [for f in keys(var.host_files) : f]
    # Each host file's SHA-256 and the commit the VM fetches them from, as the start-up data
    # carries them, so a test of the calling configuration can hold what it passes in.
    host_sha256      = var.host_files
    host_commit      = var.host_commit
    ubuntu_release   = local.ubuntu_release
    zone_id          = aws_subnet.vm.availability_zone_id
    group_hook       = one(aws_autoscaling_group.vm.initial_lifecycle_hook)
    template_version = aws_autoscaling_group.vm.launch_template[0].version
  }
}
