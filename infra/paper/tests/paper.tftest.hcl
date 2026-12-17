# Plan-mode checks on what the merge's apply makes in paper's account, against literals.
# The routes module's own tests check that each rule targets its reader's queue and that
# each queue admits only its reader's rules. infra/modules/session_ready's own tests check
# the session-ready check's resources, and these read paper's call of it.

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

  mock_resource "aws_scheduler_schedule_group" {
    defaults = {
      arn = "arn:aws:scheduler:us-east-1:000000000000:schedule-group/ithildin-paper-session-ready-paper"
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
}

variables {
  push_destination_arn = "arn:aws:events:us-east-1:000000000000:api-destination/ithildin-paper-push/11111111-2222-3333-4444-555555555555"
}

run "each_worker_has_its_queues_named_as_the_release_names_them" {
  command = plan

  # runtime/deployment.py's Environment.queue_name gives ithildin-paper-<reader>, which
  # tests/test_environment_routes.py holds from the Python side.
  assert {
    condition = module.routes.queues == {
      for reader in ["alpha", "cost", "data", "execution", "monitoring", "portfolio", "risk"] : reader => {
        queue       = "ithildin-paper-${reader}"
        dead_letter = "ithildin-paper-${reader}-dlq"
      }
    }
    error_message = "Paper's queues are not ithildin-paper-<reader> and its dead-letter queue, one pair for each of the seven workers."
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
    error_message = "A paper queue does not hide a message for 60 seconds, move it after 1,000 receives, keep it a day and a dead letter 14 days, under SSE-SQS."
  }
}

run "each_rule_carries_its_entry_s_pattern_on_paper_s_bucket" {
  command = plan

  assert {
    condition = alltrue([for r in local.routes_file.rules :
      module.routes.rules[r.name].name == "ithildin-paper-${r.name}"
      && jsonencode(module.routes.rules[r.name].event_pattern) == jsonencode(r.pattern)
      && jsonencode(r.pattern.detail.bucket.name) == jsonencode(["ithildin-runtime-paper"])
    ]) && length(module.routes.rules) == length(local.routes_file.rules)
    error_message = "A paper rule is not named ithildin-paper-<entry>, does not carry its entry's pattern, or does not match paper's bucket."
  }

  # Execution hears every account's kill switch in paper's bucket, by the end of its key.
  assert {
    condition = anytrue([for r in local.routes_file.rules :
      r.reader == "execution" && jsonencode(r.pattern.detail.object.key) == jsonencode([{ suffix = "/switch.json" }])
    ])
    error_message = "No paper rule carries the kill switch's event to execution."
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
    error_message = "A paper queue's policy does not admit each of its reader's rules, or says anything more."
  }

  # EventBridge refuses a bus a 31st rule that matches by wildcard, so every rule matches by
  # suffix, as shadow's do.
  assert {
    condition     = alltrue([for r in local.routes_file.rules : can(r.pattern.detail.object.key[0].suffix)])
    error_message = "A paper rule matches its key other than by suffix."
  }
}

run "the_session_ready_check_is_papers_with_papers_boundaries" {
  command = plan

  assert {
    condition = module.session_ready.check.boundaries == {
      scheduler = "arn:aws:iam::000000000000:policy/ithildin-paper-session-ready-schedule-boundary"
      route     = "arn:aws:iam::000000000000:policy/ithildin-paper-session-ready-route-boundary"
    }
    error_message = "A session-ready role is not created with the boundary infra/paper/bootstrap holds."
  }

  # The names infra/modules/bootstrap/roles.tf grants paper's apply role, and the one
  # dimension paper's supervisor reports under.
  assert {
    condition = (
      module.session_ready.check.alarm == "ithildin-paper-session-ready-paper"
      && module.session_ready.check.dimensions == tomap({ Deployment = "paper" })
      && length(module.session_ready.check.targets) > 0
      && alltrue([for arn in values(module.session_ready.check.targets) : arn == var.push_destination_arn])
    )
    error_message = "Paper's session-ready check is not named for paper, does not read paper's supervisor, or does not page paper's push destination."
  }
}

run "another_environments_push_destination_is_refused" {
  command = plan

  variables {
    push_destination_arn = "arn:aws:events:us-east-1:000000000000:api-destination/ithildin-shadow-push/0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"
  }

  expect_failures = [var.push_destination_arn]
}

run "a_push_destination_in_another_region_is_refused" {
  command = plan

  variables {
    push_destination_arn = "arn:aws:events:us-west-2:000000000000:api-destination/ithildin-paper-push/11111111-2222-3333-4444-555555555555"
  }

  expect_failures = [var.push_destination_arn]
}

run "a_push_destination_with_text_before_it_is_refused" {
  command = plan

  variables {
    push_destination_arn = "x arn:aws:events:us-east-1:000000000000:api-destination/ithildin-paper-push/11111111-2222-3333-4444-555555555555"
  }

  expect_failures = [var.push_destination_arn]
}

run "a_push_destination_with_text_after_it_is_refused" {
  command = plan

  variables {
    push_destination_arn = "arn:aws:events:us-east-1:000000000000:api-destination/ithildin-paper-push/11111111-2222-3333-4444-555555555555/x"
  }

  expect_failures = [var.push_destination_arn]
}
