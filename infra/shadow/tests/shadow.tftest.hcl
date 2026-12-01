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
  # The wildcard rule shadow's bus held before routes matched by suffix stays beside it.
  assert {
    condition = anytrue([for r in local.routes_file.rules :
      r.reader == "execution" && jsonencode(r.pattern.detail.object.key) == jsonencode([{ suffix = "/switch.json" }])
    ])
    error_message = "No shadow rule carries the kill switch's event to execution."
  }

  # EventBridge refuses a bus a 31st rule that matches by wildcard, so the routes file
  # holds the 30 the bus held before routes matched by suffix, and no more.
  assert {
    condition     = length([for r in local.routes_file.rules : r if can(r.pattern.detail.object.key[0].wildcard)]) == 30
    error_message = "Shadow's routes file holds other than the 30 wildcard rules its bus already holds."
  }
}
