# Plan-mode checks on what the merge's apply makes in shadow's account, against literals.
# The routes module's own tests check that each rule targets its reader's queue and that
# each queue admits only its reader's rules. infra/modules/vm/tests/vm.tftest.hcl checks
# each resource of shadow's VM, with the inputs shadow's call gives, since a test here
# reads only the module's outputs. These read shadow's VM through its output.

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
  push_destination_arn = "arn:aws:events:us-east-1:000000000000:api-destination/ithildin-shadow-push/0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"
  host_commit          = "0123456789abcdef0123456789abcdef01234567"
  lake_bucket          = "example-lake"
}

run "each_worker_has_its_queues_named_as_the_release_names_them" {
  command = plan

  # runtime/deployment.py's Environment.queue_name gives ithildin-shadow-<reader>, which
  # tests/test_environment_routes.py holds from the Python side.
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

  # Each queue admits each of its own reader's rules and says nothing more, whichever the
  # reader. Every rule's ARN here is the mock's, so the list's length says how many it admits.
  # infra/modules/routes/tests/routes.tftest.hcl holds the resource and the ARNs themselves.
  assert {
    condition = alltrue([for reader, q in module.routes.queue_settings :
      jsonencode(q.queue_policy.Statement) == jsonencode([{
        Sid       = "AdmitOnlyThisReadersRules"
        Effect    = "Allow"
        Principal = { Service = "events.amazonaws.com" }
        Action    = "sqs:SendMessage"
        Resource  = "arn:aws:sqs:us-east-1:000000000000:mock"
        Condition = { ArnEquals = { "aws:SourceArn" = [
          for r in local.routes_file.rules : "arn:aws:events:us-east-1:000000000000:rule/mock" if r.reader == reader
        ] } }
      }])
    ])
    error_message = "A shadow queue's policy does not admit each of its reader's rules, or says anything more."
  }

  # EventBridge refuses a bus a 31st rule that matches by wildcard, and the 30 shadow's
  # bus held were deleted by hand under #362, so every rule matches by suffix.
  assert {
    condition     = alltrue([for r in local.routes_file.rules : can(r.pattern.detail.object.key[0].suffix)])
    error_message = "A shadow rule matches its key other than by suffix."
  }
}

# -- the VM ------------------------------------------------------------------------

run "shadows_vm_is_one_vm_named_for_shadow_from_a_numbered_template_version" {
  command = plan

  assert {
    condition     = output.vm.group == "ithildin-shadow-vm" && output.vm.template_version == "1"
    error_message = "Shadow's group is not ithildin-shadow-vm, or names its template by $Latest, $Default or no number, which a refresh cannot roll back to."
  }

  assert {
    condition = (
      output.vm.group_hook.name == "ithildin-shadow-launch"
      && output.vm.group_hook.lifecycle_transition == "autoscaling:EC2_INSTANCE_LAUNCHING"
      && output.vm.group_hook.default_result == "ABANDON"
      && output.vm.hook_timeout == 3600
    )
    error_message = "Shadow's group's launch hook is not ithildin-shadow-launch, given at creation, abandoning a VM that never completes it within an hour."
  }

  assert {
    condition     = output.vm.capacity == 1 && output.vm.hours.start == "08:30" && output.vm.hours.stop == "22:00"
    error_message = "Shadow's VM is not one VM that runs from 08:30 to 22:00 New York time."
  }

  assert {
    condition     = output.vm.image == "ami-0b4ed0000000000a1" && output.vm.image_key == "ba0b3eef8660769e"
    error_message = "Shadow's VM does not boot the image the lookup found by the key rendered for #486."
  }

  assert {
    condition     = output.vm.start_up_bytes <= 16384 && output.vm.zone_id == "use1-az1" && output.vm.ubuntu_release == "26.04"
    error_message = "Shadow's start-up data is longer than AWS's 16 KB, its subnet is not in the first zone that offers the machine, or its image is not of 26.04."
  }
}

# Shadow's VM fetches its own host files and the two every environment shares, in that
# order, and no other environment's.
run "shadows_vm_fetches_shadows_host_files" {
  command = plan

  assert {
    condition = output.vm.host_files == concat(
      ["ithildin_host.py", "ithildin_provision.py"],
      [for f in sort(fileset("${path.module}/../../host/shadow", "**")) : "shadow/${f}"],
    ) && contains(output.vm.host_files, "shadow/machine.toml")
    error_message = "Shadow's VM does not fetch exactly host/ithildin_host.py, host/ithildin_provision.py and host/shadow/."
  }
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
