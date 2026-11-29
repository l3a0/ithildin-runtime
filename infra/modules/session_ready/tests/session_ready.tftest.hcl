# What the session-ready module builds, and what it refuses. The alarm fires only on a period
# that holds the schedule's 0 and no report of 1, counts a period with no data as healthy, and
# its route carries only its own change to ALARM, to a stand-in address, with a dead-letter
# queue only that route may write. Each run that expects a refusal breaks one check alone.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "000000000000"
    }
  }

  mock_data "aws_iam_policy_document" {
    defaults = {
      json = "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Action\":\"cloudwatch:PutMetricData\",\"Resource\":\"*\",\"Condition\":{\"StringEquals\":{\"cloudwatch:namespace\":\"Ithildin/SessionReady\"}}}]}"
    }
  }

  mock_resource "aws_cloudwatch_metric_alarm" {
    defaults = {
      arn = "arn:aws:cloudwatch:us-east-1:000000000000:alarm:example-session-ready-shadow"
    }
  }

  mock_resource "aws_cloudwatch_event_rule" {
    defaults = {
      arn = "arn:aws:events:us-east-1:000000000000:rule/example-session-ready-shadow"
    }
  }

  mock_resource "aws_sqs_queue" {
    defaults = {
      arn = "arn:aws:sqs:us-east-1:000000000000:example-session-ready-shadow-dead"
      id  = "https://sqs.us-east-1.amazonaws.com/000000000000/example-session-ready-shadow-dead"
    }
  }

  mock_resource "aws_iam_role" {
    defaults = {
      arn = "arn:aws:iam::000000000000:role/mock"
    }
  }

  mock_resource "aws_cloudwatch_event_connection" {
    defaults = {
      arn = "arn:aws:events:us-east-1:000000000000:connection/mock"
    }
  }

  mock_resource "aws_cloudwatch_event_api_destination" {
    defaults = {
      arn = "arn:aws:events:us-east-1:000000000000:api-destination/mock"
    }
  }
}

variables {
  name_prefix    = "example"
  environment    = "shadow"
  account        = "shadow1"
  deployment     = "shadow"
  due_expression = "cron(30 9 ? * MON-FRI *)"
  due_timezone   = "America/New_York"
  first_command  = "ithildin status shadow1"
}

run "the_alarm_fires_on_a_due_period_with_no_report_and_rests_on_no_data" {
  command = apply

  assert {
    condition     = output.check.statistic == "Maximum" && output.check.comparison == "LessThanThreshold" && output.check.threshold == 1
    error_message = "The alarm fires when the period's largest value is below 1."
  }

  assert {
    condition     = output.check.missing == "notBreaching" && output.check.period == 300
    error_message = "A five-minute period with no data counts as healthy."
  }

  assert {
    condition     = output.check.dimensions["Deployment"] == "shadow" && length(output.check.dimensions) == 1
    error_message = "The alarm reads its own deployment's metric."
  }
}

run "the_schedule_writes_a_0_to_the_same_metric_on_weekdays_in_new_york" {
  command = apply

  assert {
    condition     = aws_scheduler_schedule.due.schedule_expression == "cron(30 9 ? * MON-FRI *)" && aws_scheduler_schedule.due.schedule_expression_timezone == "America/New_York"
    error_message = "The schedule is due at the timer plus its margin, in New York time."
  }

  assert {
    condition     = output.check.pulse.Namespace == "Ithildin/SessionReady" && output.check.pulse.MetricData[0].MetricName == "Ready" && output.check.pulse.MetricData[0].Value == 0
    error_message = "The schedule writes a 0 to the metric the supervisor reports to."
  }

  assert {
    condition     = output.check.pulse.MetricData[0].Dimensions == [{ Name = "Deployment", Value = "shadow" }]
    error_message = "The schedule's 0 carries the alarm's dimension."
  }
}

run "the_route_carries_only_this_alarms_change_to_alarm_to_a_stand_in" {
  command = apply

  assert {
    condition     = output.check.pattern.resources == [aws_cloudwatch_metric_alarm.ready.arn] && output.check.pattern.detail.state.value == ["ALARM"]
    error_message = "The rule hears only this alarm, and only its change to ALARM."
  }

  assert {
    condition     = output.check.endpoint == "https://ntfy.sh/stand-in-written-by-hand"
    error_message = "The module writes a stand-in address, never the topic's."
  }

  assert {
    condition     = output.check.dead.Statement[0].Condition.ArnEquals["aws:SourceArn"] == aws_cloudwatch_event_rule.ready.arn
    error_message = "Only the route's own rule may write its dead-letter queue."
  }

  assert {
    condition     = strcontains(output.check.template, "Run first: ithildin status shadow1") && strcontains(output.check.template, "Runbook: docs/halts-and-drills.md, A session-ready check's report is late")
    error_message = "The page carries the command to run first and the runbook's row."
  }
}

run "a_due_time_on_every_day_is_refused" {
  command = plan

  variables {
    due_expression = "cron(30 9 * * ? *)"
  }

  expect_failures = [var.due_expression]
}

run "a_due_time_in_another_zone_is_refused" {
  command = plan

  variables {
    due_timezone = "UTC"
  }

  expect_failures = [var.due_timezone]
}
