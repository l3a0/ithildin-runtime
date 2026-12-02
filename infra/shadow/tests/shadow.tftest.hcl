# Plan-mode checks on what the merge's apply makes in shadow's account, against literals.
# The routes module's own tests check that each rule targets its reader's queue and that
# each queue admits only its reader's rules.

mock_provider "aws" {
  mock_resource "aws_sqs_queue" {
    defaults = {
      arn = "arn:aws:sqs:us-east-1:000000000000:mock"
      id  = "https://sqs.us-east-1.amazonaws.com/000000000000/mock"
    }
  }

  mock_resource "aws_cloudwatch_event_rule" {
    defaults = {
      arn = "arn:aws:events:us-east-1:000000000000:rule/mock"
    }
  }

  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "000000000000"
    }
  }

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

  # Canonical's image as AWS describes it.
  mock_data "aws_ami" {
    defaults = {
      owner_id     = "099720109477"
      architecture = "arm64"
      name         = "ubuntu/images/hvm-ssd-gp3/ubuntu-resolute-26.04-arm64-server-20261127"
    }
  }

  mock_resource "aws_scheduler_schedule_group" {
    defaults = {
      arn = "arn:aws:scheduler:us-east-1:000000000000:schedule-group/ithildin-shadow-session-ready-shadow"
    }
  }

  mock_resource "aws_iam_role" {
    defaults = {
      arn = "arn:aws:iam::000000000000:role/mock"
    }
  }

  mock_resource "aws_cloudwatch_metric_alarm" {
    defaults = {
      arn = "arn:aws:cloudwatch:us-east-1:000000000000:alarm:mock"
    }
  }

  mock_resource "aws_launch_template" {
    defaults = {
      id             = "lt-0123456789abcdef0"
      latest_version = 1
    }
  }
}

variables {
  push_destination_arn = "arn:aws:events:us-east-1:000000000000:api-destination/ithildin-shadow-push/0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"
  host_commit          = "0123456789abcdef0123456789abcdef01234567"
  lake_bucket          = "example-lake"
}

run "each_worker_has_its_queues_named_as_the_release_names_them" {
  command = plan

  # runtime/deployment.py's Environment.queue_name gives ithildin-shadow-<reader>, which
  # tests/test_shadow_routes.py holds from the Python side.
  assert {
    condition = module.routes.queues == {
      for reader in ["alpha", "cost", "data", "execution", "monitoring", "portfolio", "risk"] : reader => {
        queue       = "ithildin-shadow-${reader}"
        dead_letter = "ithildin-shadow-${reader}-dlq"
      }
    }
    error_message = "Shadow's queues are not ithildin-shadow-<reader> and its dead-letter queue, one pair for each of the seven workers."
  }
}

run "each_queue_hides_a_message_for_the_release_s_sixty_seconds_and_keeps_it_a_day" {
  command = plan

  assert {
    condition = alltrue([for k, v in module.routes.queue_settings :
      v.visibility_timeout == 60
      && v.max_receive_count == 1000
      && v.retention == 86400
      && v.dead_letter_retention == 1209600
      && v.sse && v.dead_letter_sse
    ])
    error_message = "A shadow queue does not hide a message for 60 seconds, move it after 1,000 receives, keep it a day and a dead letter 14 days, under SSE-SQS."
  }
}

run "each_rule_carries_its_entry_s_pattern_on_shadow_s_bucket" {
  command = plan

  assert {
    condition = alltrue([for r in local.routes_file.rules :
      module.routes.rules[r.name].name == "ithildin-shadow-${r.name}"
      && jsonencode(module.routes.rules[r.name].event_pattern) == jsonencode(r.pattern)
      && jsonencode(r.pattern.detail.bucket.name) == jsonencode(["ithildin-runtime-shadow"])
    ]) && length(module.routes.rules) == length(local.routes_file.rules)
    error_message = "A shadow rule is not named ithildin-shadow- and its entry's name, does not carry its entry's pattern, or matches another bucket."
  }

  # Execution hears every account's kill switch in shadow's bucket, by the end of its key.
  assert {
    condition = anytrue([for r in local.routes_file.rules :
      r.reader == "execution" && jsonencode(r.pattern.detail.object.key) == jsonencode([{ suffix = "/switch.json" }])
    ])
    error_message = "No shadow rule carries the kill switch's event to execution."
  }

  # EventBridge refuses a bus a 31st rule that matches by wildcard, and the 30 shadow's
  # bus held were deleted by hand under #362, so every rule matches by suffix.
  assert {
    condition     = alltrue([for r in local.routes_file.rules : can(r.pattern.detail.object.key[0].suffix)])
    error_message = "A shadow rule matches its key other than by suffix."
  }
}

# -- the VM ------------------------------------------------------------------------

run "the_group_is_one_vm_from_a_numbered_template_version_held_by_its_launch_hook" {
  command = plan

  assert {
    condition = (
      aws_autoscaling_group.vm.name == "ithildin-shadow-vm"
      && aws_autoscaling_group.vm.min_size == 0
      && aws_autoscaling_group.vm.desired_capacity == 0
      && aws_autoscaling_group.vm.max_size == 2
      && aws_autoscaling_group.vm.wait_for_capacity_timeout == "0"
    )
    error_message = "The group is not ithildin-shadow-vm, one VM with room for a refresh's second, with the provider's capacity wait off."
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

run "the_launch_template_is_the_owners_machine_on_canonicals_image_with_imdsv2_alone" {
  command = plan

  assert {
    condition = (
      aws_launch_template.vm.instance_type == "t4g.medium"
      && aws_launch_template.vm.credit_specification[0].cpu_credits == "unlimited"
      && aws_launch_template.vm.block_device_mappings[0].ebs[0].volume_size == 20
      && aws_launch_template.vm.block_device_mappings[0].ebs[0].volume_type == "gp3"
      && aws_launch_template.vm.block_device_mappings[0].ebs[0].encrypted == "true"
    )
    error_message = "The launch template is not a t4g.medium in unlimited mode with an encrypted 20 GB gp3 root volume."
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

  assert {
    condition = alltrue([for tags in [
      aws_vpc.vm.tags, aws_internet_gateway.vm.tags, aws_subnet.vm.tags, aws_route_table.vm.tags,
      aws_vpc_endpoint.s3.tags, aws_security_group.vm.tags, aws_launch_template.vm.tags,
    ] : tags["ithildin:environment"] == "shadow"])
    error_message = "An EC2 resource lacks the tag the apply role's grants require."
  }

  assert {
    condition     = alltrue([for s in aws_launch_template.vm.tag_specifications : s.tags["ithildin:environment"] == "shadow"])
    error_message = "A VM, volume or network interface the template launches lacks the environment's tag."
  }
}

run "an_image_of_another_ubuntu_release_is_refused" {
  command = plan

  override_data {
    target = data.aws_ami.vm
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
    target = data.aws_ami.vm
    values = {
      owner_id     = "111111111111"
      architecture = "arm64"
      name         = "ubuntu/images/hvm-ssd-gp3/ubuntu-resolute-26.04-arm64-server-20261127"
    }
  }

  expect_failures = [aws_launch_template.vm]
}

run "the_session_ready_check_is_due_on_the_releases_schedule_with_its_boundaries" {
  command = plan

  assert {
    condition = module.session_ready.check.boundaries == {
      scheduler = "arn:aws:iam::000000000000:policy/ithildin-shadow-session-ready-schedule-boundary"
      route     = "arn:aws:iam::000000000000:policy/ithildin-shadow-session-ready-route-boundary"
    }
    error_message = "A session-ready role is not created with the boundary infra/shadow/bootstrap holds."
  }
}

run "a_host_commit_that_is_no_full_sha_is_refused" {
  command = plan

  variables {
    host_commit = "main"
  }

  expect_failures = [var.host_commit]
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
