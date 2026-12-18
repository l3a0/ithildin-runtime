# What the session-ready module builds, and what it refuses. The first alarm fires only on a
# period that holds the schedule's 0 and no report of 1, and counts a period with no data as
# healthy. The second fires on 96 hours in a row with no pulse from the schedule, and fills an
# hour with no data with 0, so it counts as a failure. Each alarm's route carries only its own
# change to ALARM, to the destination the owner made, with a dead-letter queue only those rules
# may write. Each role's one inline policy and its trust are read from the configured policy, so
# widening either fails here. A policy resource or attachment added to the module, or one attached
# from outside it, is not read here, and #202 is asked to refuse it on shadow. Each run that
# expects a refusal breaks one check alone.

mock_provider "aws" {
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

  mock_resource "aws_sqs_queue" {
    defaults = {
      arn = "arn:aws:sqs:us-east-1:000000000000:example-session-ready-shadow-dead"
      id  = "https://sqs.us-east-1.amazonaws.com/000000000000/example-session-ready-shadow-dead"
    }
  }

  mock_resource "aws_scheduler_schedule_group" {
    defaults = {
      arn = "arn:aws:scheduler:us-east-1:000000000000:schedule-group/example-session-ready-shadow"
    }
  }

  mock_resource "aws_iam_role" {
    defaults = {
      arn = "arn:aws:iam::000000000000:role/mock"
    }
  }
}

override_resource {
  target = aws_iam_role.scheduler
  values = {
    arn = "arn:aws:iam::000000000000:role/example-session-ready-shadow-due"
  }
}

override_resource {
  target = aws_iam_role.route
  values = {
    arn = "arn:aws:iam::000000000000:role/example-session-ready-shadow-route"
  }
}

override_resource {
  target = aws_cloudwatch_metric_alarm.ready
  values = {
    arn = "arn:aws:cloudwatch:us-east-1:000000000000:alarm:example-session-ready-shadow"
  }
}

override_resource {
  target = aws_cloudwatch_metric_alarm.pulse
  values = {
    arn = "arn:aws:cloudwatch:us-east-1:000000000000:alarm:example-session-ready-shadow-schedule"
  }
}

override_resource {
  target = aws_cloudwatch_event_rule.page["ready"]
  values = {
    arn = "arn:aws:events:us-east-1:000000000000:rule/example-session-ready-shadow"
  }
}

override_resource {
  target = aws_cloudwatch_event_rule.page["schedule"]
  values = {
    arn = "arn:aws:events:us-east-1:000000000000:rule/example-session-ready-shadow-schedule"
  }
}

variables {
  name_prefix          = "example"
  environment          = "shadow"
  account              = "shadow1"
  deployment           = "shadow"
  due_expression       = "cron(30 9 ? * MON-FRI *)"
  due_timezone         = "America/New_York"
  push_destination_arn = "arn:aws:events:us-east-1:000000000000:api-destination/example-push/0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"
  first_command        = "ithildin status --account shadow1"

  schedule_boundary_arn = "arn:aws:iam::000000000000:policy/example-session-ready-schedule-boundary"
  route_boundary_arn    = "arn:aws:iam::000000000000:policy/example-session-ready-route-boundary"
}

run "each_role_is_created_with_its_boundary" {
  command = plan

  assert {
    condition = output.check.boundaries == {
      scheduler = "arn:aws:iam::000000000000:policy/example-session-ready-schedule-boundary"
      route     = "arn:aws:iam::000000000000:policy/example-session-ready-route-boundary"
    }
    error_message = "A session-ready role is created without the boundary its environment's bootstrap holds."
  }
}

run "a_boundary_that_is_no_policy_is_refused" {
  command = plan

  variables {
    route_boundary_arn = ""
  }

  expect_failures = [var.route_boundary_arn]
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

  assert {
    condition     = aws_cloudwatch_metric_alarm.ready.alarm_name == "example-session-ready-shadow" && aws_cloudwatch_metric_alarm.pulse.alarm_name == "example-session-ready-shadow-schedule"
    error_message = "The bootstrap's apply grant, ManageTheSessionReadyAlarms, names both alarms exactly, so a renamed alarm is refused at apply."
  }

  assert {
    condition     = aws_iam_role.route.name == "example-session-ready-shadow-route" && aws_iam_role.scheduler.name == "example-session-ready-shadow-due"
    error_message = "The bootstrap's apply grant names both of the check's roles exactly, so a renamed role is refused at apply."
  }
}

run "a_schedule_that_stops_writing_pages_after_about_four_days" {
  command = apply

  assert {
    condition     = output.check.schedule_alarm.metric == "Pulse" && output.check.schedule_alarm.statistic == "SampleCount" && output.check.schedule_alarm.dimensions["Deployment"] == "shadow" && length(output.check.schedule_alarm.dimensions) == 1
    error_message = "The second alarm counts its own deployment's pulses from the schedule."
  }

  assert {
    condition     = output.check.schedule_alarm.period == 3600 && output.check.schedule_alarm.evaluation == 96 && output.check.schedule_alarm.datapoints == 96
    error_message = "Four days of hours in a row, longer than a weekend across a clock change, fire it."
  }

  # An hour with no pulse reads 0 through the fill, so CloudWatch judges the four days' own hours
  # and never older readings it fetches beyond them (#807).
  assert {
    condition     = output.check.schedule_alarm.expression == "FILL(m1, 0)"
    error_message = "The second alarm does not fill an hour with no pulse with 0, so readings older than four days can hold it OK."
  }

  assert {
    condition     = output.check.schedule_alarm.threshold == 1 && output.check.schedule_alarm.comparison == "LessThanThreshold"
    error_message = "An hour fires it when it holds no pulse."
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.pulse.actions_enabled == false && length(coalesce(aws_cloudwatch_metric_alarm.pulse.alarm_actions, toset([]))) == 0
    error_message = "The schedule's alarm pages only through its route, with no action of its own."
  }

  assert {
    condition     = output.check.schedule_alarm.missing == "breaching"
    error_message = "An hour with no pulse counts as a failure."
  }
}

run "the_schedule_writes_a_0_and_a_pulse_on_weekdays_in_new_york" {
  command = apply

  assert {
    condition     = aws_scheduler_schedule.due.target[0].arn == "arn:aws:scheduler:::aws-sdk:cloudwatch:putMetricData"
    error_message = "The schedule calls CloudWatch's PutMetricData and nothing else."
  }

  assert {
    condition     = aws_scheduler_schedule.due.schedule_expression == "cron(30 9 ? * MON-FRI *)" && aws_scheduler_schedule.due.schedule_expression_timezone == "America/New_York"
    error_message = "The schedule is due at the timer plus its margin, in New York time."
  }

  assert {
    condition     = output.check.pulse.Namespace == "Ithildin/SessionReady" && output.check.pulse.MetricData[0].MetricName == "Ready" && output.check.pulse.MetricData[0].Value == 0
    error_message = "The schedule writes a 0 to the metric the supervisor reports to."
  }

  assert {
    condition     = output.check.pulse.MetricData[1].MetricName == "Pulse" && output.check.pulse.MetricData[1].Value == 1
    error_message = "The schedule writes the pulse the second alarm counts."
  }

  assert {
    condition     = alltrue([for m in output.check.pulse.MetricData : m.Dimensions == [{ Name = "Deployment", Value = "shadow" }]])
    error_message = "Both values carry the alarms' dimension."
  }
}

run "each_grant_writes_this_namespace_alone_and_each_role_trusts_its_own_source" {
  command = apply

  assert {
    condition     = length(output.check.grant.Statement) == 1 && output.check.grant.Statement[0].Action == "cloudwatch:PutMetricData" && output.check.grant.Statement[0].Resource == "*"
    error_message = "The schedule's role may only put metric data."
  }

  assert {
    condition     = output.check.grant.Statement[0].Condition.StringEquals["cloudwatch:namespace"] == "Ithildin/SessionReady" && output.check.reporter == output.check.grant
    error_message = "Both writers' grant names the namespace, and the supervisor's is the same."
  }

  assert {
    condition     = alltrue([for role, service in { scheduler = "scheduler.amazonaws.com", route = "events.amazonaws.com" } : length(output.check.trusts[role].Statement) == 1 && output.check.trusts[role].Statement[0].Effect == "Allow" && output.check.trusts[role].Statement[0].Action == "sts:AssumeRole" && output.check.trusts[role].Statement[0].Principal == { Service = service } && output.check.trusts[role].Statement[0].Condition.StringEquals["aws:SourceAccount"] == "000000000000"])
    error_message = "Each role has one trust, for its own AWS service, from this account alone."
  }

  assert {
    condition     = output.check.trusts.scheduler.Statement[0].Condition.ArnEquals["aws:SourceArn"] == "arn:aws:scheduler:us-east-1:000000000000:schedule-group/example-session-ready-shadow" && aws_scheduler_schedule.due.group_name == "example-session-ready-shadow"
    error_message = "The schedule sits in a group of its own, and its role trusts only that group, which is what Scheduler names."
  }

  assert {
    condition     = toset(output.check.trusts.route.Statement[0].Condition.ArnEquals["aws:SourceArn"]) == toset([aws_cloudwatch_event_rule.page["ready"].arn, aws_cloudwatch_event_rule.page["schedule"].arn])
    error_message = "The route's role trusts only the two rules."
  }

  assert {
    condition     = length(output.check.invoke.Statement) == 1 && output.check.invoke.Statement[0].Action == "events:InvokeApiDestination" && output.check.invoke.Statement[0].Resource == var.push_destination_arn
    error_message = "The route's role invokes the owner's destination alone."
  }
}

run "each_target_assumes_the_role_whose_trust_names_its_service" {
  command = apply

  assert {
    condition     = aws_scheduler_schedule.due.target[0].role_arn == "arn:aws:iam::000000000000:role/example-session-ready-shadow-due" && output.scheduler_role_arn == aws_scheduler_schedule.due.target[0].role_arn
    error_message = "The schedule assumes the role that trusts Scheduler, and the output names that role."
  }

  assert {
    condition     = alltrue([for target in aws_cloudwatch_event_target.page : target.role_arn == "arn:aws:iam::000000000000:role/example-session-ready-shadow-route"]) && output.route_role_arn == "arn:aws:iam::000000000000:role/example-session-ready-shadow-route"
    error_message = "Each route assumes the role that trusts EventBridge, and the output names that role."
  }
}

run "each_route_carries_only_its_alarms_change_to_alarm_to_the_owners_destination" {
  command = apply

  assert {
    condition     = output.check.patterns["ready"].resources == [aws_cloudwatch_metric_alarm.ready.arn] && output.check.patterns["schedule"].resources == [aws_cloudwatch_metric_alarm.pulse.arn]
    error_message = "Each rule hears only its own alarm."
  }

  assert {
    condition     = alltrue([for p in values(output.check.patterns) : p.detail.state.value == ["ALARM"]])
    error_message = "Each rule hears only a change to ALARM."
  }

  assert {
    condition     = alltrue([for t in values(output.check.targets) : t == var.push_destination_arn])
    error_message = "Each target is the destination the owner made, which the module never manages."
  }

  assert {
    condition     = length(output.check.dead.Statement) == 1 && output.check.dead.Statement[0].Effect == "Allow" && output.check.dead.Statement[0].Action == "sqs:SendMessage" && output.check.dead.Statement[0].Principal == { Service = "events.amazonaws.com" } && toset(output.check.dead.Statement[0].Condition.ArnEquals["aws:SourceArn"]) == toset([for r in aws_cloudwatch_event_rule.page : r.arn])
    error_message = "Only the two rules may write the dead-letter queue."
  }

  assert {
    condition     = alltrue([for arn in values(output.check.dead_letters) : arn == aws_sqs_queue.dead_letter.arn]) && length(output.check.dead_letters) == 2 && output.dead_letter_queue_arn == aws_sqs_queue.dead_letter.arn
    error_message = "Each route sends what the topic refuses to the dead-letter queue."
  }

  assert {
    condition     = strcontains(output.check.templates["ready"], "Run first: ithildin status --account shadow1") && strcontains(output.check.templates["ready"], "Runbook: docs/halts-and-drills.md, A session-ready check's report is late")
    error_message = "The missed morning's page carries its command and its runbook row."
  }

  assert {
    condition     = strcontains(output.check.templates["schedule"], "Run first: aws scheduler get-schedule --region us-east-1 --group-name example-session-ready-shadow --name example-session-ready-shadow-due") && strcontains(output.check.templates["schedule"], "Runbook: docs/halts-and-drills.md, The session-ready check's schedule stopped writing")
    error_message = "The schedule's page names the schedule in its own group, and carries its own runbook row."
  }

  assert {
    condition     = startswith(jsondecode(output.check.templates["ready"]), "shadow shadow1: the supervisor of shadow did not report ready by the session-ready check's due time.") && startswith(jsondecode(output.check.templates["schedule"]), "shadow shadow1: the session-ready check's schedule for shadow has written nothing for four days")
    error_message = "Each page opens on what happened."
  }

  assert {
    condition     = alltrue([for t in values(output.check.templates) : endswith(jsondecode(t), "\nAt <time>: <reason>")])
    error_message = "Each page ends with the alarm's time and CloudWatch's reason."
  }

  # EventBridge reads the template as written, so its placeholders must stand as <time>
  # and <reason> there, not only once the JSON is decoded.
  assert {
    condition     = alltrue([for t in values(output.check.templates) : endswith(t, "At <time>: <reason>\"") && !strcontains(t, "\\u003c") && !strcontains(t, "\\u003e")])
    error_message = "A page's template escapes its placeholders, so EventBridge would not fill them."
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

run "a_destination_that_is_no_api_destination_is_refused" {
  command = plan

  variables {
    push_destination_arn = "https://ntfy.sh/a-topic"
  }

  expect_failures = [var.push_destination_arn]
}

run "a_prefix_that_would_make_a_name_too_long_is_refused" {
  command = plan

  variables {
    name_prefix = "a-prefix-of-21-chars-"
  }

  expect_failures = [var.name_prefix]
}

run "a_deployment_that_would_make_a_name_too_long_is_refused" {
  command = plan

  variables {
    deployment = "a-deployment-21-chars"
  }

  expect_failures = [var.deployment]
}

# The provider refuses an over-long schedule, group, role, rule or alarm name at plan, so for
# those this run fails on the provider's own error. Its assertion matters for the queue's 80.
run "a_prefix_and_a_deployment_of_20_characters_each_are_accepted" {
  command = plan

  variables {
    name_prefix = "a-prefix-of-20-chars"
    deployment  = "a-deployment-20-char"
  }

  assert {
    condition     = alltrue([for n in [aws_scheduler_schedule_group.due.name, aws_scheduler_schedule.due.name, aws_iam_role.scheduler.name, aws_iam_role.route.name, aws_cloudwatch_event_rule.page["ready"].name, aws_cloudwatch_event_rule.page["schedule"].name] : length(n) <= 64])
    error_message = "At 20 characters each, every schedule, group, role and rule name fits AWS's 64-character limit."
  }

  assert {
    condition     = length(aws_sqs_queue.dead_letter.name) <= 80 && alltrue([for n in [aws_cloudwatch_metric_alarm.ready.alarm_name, aws_cloudwatch_metric_alarm.pulse.alarm_name] : length(n) <= 255])
    error_message = "The queue's name fits SQS's 80 characters and each alarm's fits CloudWatch's 255."
  }

  assert {
    condition     = output.check.schedule_alarm.dimensions["Deployment"] == "a-deployment-20-char"
    error_message = "The schedule's alarm reads the pulses of the deployment it was given, not a fixed one."
  }

  assert {
    condition     = alltrue([for m in output.check.pulse.MetricData : m.Dimensions == [{ Name = "Deployment", Value = "a-deployment-20-char" }]])
    error_message = "The schedule writes its pulses under the deployment it was given, not a fixed one."
  }
}
