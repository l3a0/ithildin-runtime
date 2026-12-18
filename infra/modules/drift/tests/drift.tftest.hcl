# Plan-mode checks on the drift check's role, report and alarms, against literals. The callers'
# tests hold the role's whole policy, under infra/modules/bootstrap/tests/policies/ and
# infra/test/bootstrap/tests/policies/, and the state bucket's policy beside it.

mock_provider "aws" {}

override_resource {
  target = aws_iam_role.route[0]
  values = { arn = "arn:aws:iam::000000000000:role/ithildin-shadow-drift-route" }
}

override_resource {
  target = aws_sqs_queue.dead_letter[0]
  values = { arn = "arn:aws:sqs:us-east-1:000000000000:ithildin-shadow-drift-dead" }
}

# Shadow's inputs, with example buckets.
variables {
  environment          = "shadow"
  account_id           = "000000000000"
  state_bucket         = "example-state"
  state_keys           = ["bootstrap/terraform.tfstate", "bucket/terraform.tfstate", "shadow/terraform.tfstate"]
  data_bucket          = "ithildin-runtime-shadow"
  alarm_topic_arn      = "arn:aws:sns:us-east-1:000000000000:ithildin-shadow-alarms"
  push_destination_arn = "arn:aws:events:us-east-1:000000000000:api-destination/ithildin-shadow-push/11111111-2222-3333-4444-555555555555"
  route_boundary_arn   = "arn:aws:iam::000000000000:policy/ithildin-shadow-session-ready-route-boundary"
  refusals             = []
}

run "the_role_trusts_drift_yml_on_main_in_its_drift_environment_alone_and_holds_one_policy" {
  command = plan

  assert {
    condition = jsondecode(aws_iam_role.drift.assume_role_policy).Statement == [{
      Effect    = "Allow"
      Principal = { Federated = "arn:aws:iam::000000000000:oidc-provider/token.actions.githubusercontent.com" }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub" = "repo:l3a0@5200900/ithildin-runtime@1437672674:environment:shadow-drift:job_workflow_ref:l3a0/ithildin-runtime/.github/workflows/drift.yml@refs/heads/main"
        }
      }
    }] && aws_iam_role.drift.name == "ithildin-shadow-drift"
    error_message = "The drift role does not trust drift.yml on main in the shadow-drift environment alone."
  }

  assert {
    condition = (
      aws_iam_role_policies_exclusive.drift.policy_names == toset(["check-shadow-for-drift"])
      && length(aws_iam_role_policy_attachments_exclusive.drift.policy_arns) == 0
    )
    error_message = "The drift role holds more than its one inline policy."
  }
}

# A run that compared every root sends Ran. One that did not sends nothing, which the silent
# alarm reads as breaching once the bound passes, so a refused read pages the owner.
run "a_missing_result_pages_once_the_bound_infra_drift_json_sets_passes" {
  command = plan

  assert {
    condition = (
      aws_cloudwatch_metric_alarm.silent.alarm_name == "ithildin-shadow-drift-silent"
      && aws_cloudwatch_metric_alarm.silent.namespace == null
      && aws_cloudwatch_metric_alarm.silent.metric_name == null
      && aws_cloudwatch_metric_alarm.silent.statistic == null
      && aws_cloudwatch_metric_alarm.silent.period == null
      && aws_cloudwatch_metric_alarm.silent.evaluation_periods == jsondecode(file("${path.module}/../../drift.json")).bound_hours
      && aws_cloudwatch_metric_alarm.silent.datapoints_to_alarm == jsondecode(file("${path.module}/../../drift.json")).bound_hours
      && aws_cloudwatch_metric_alarm.silent.threshold == 1
      && aws_cloudwatch_metric_alarm.silent.comparison_operator == "LessThanThreshold"
      && aws_cloudwatch_metric_alarm.silent.treat_missing_data == "breaching"
      && aws_cloudwatch_metric_alarm.silent.actions_enabled == true
      && aws_cloudwatch_metric_alarm.silent.dimensions == null
      && aws_cloudwatch_metric_alarm.silent.unit == null
      && aws_cloudwatch_metric_alarm.silent.ok_actions == null
      && aws_cloudwatch_metric_alarm.silent.insufficient_data_actions == null
      && aws_cloudwatch_metric_alarm.silent.alarm_actions == toset(["arn:aws:sns:us-east-1:000000000000:ithildin-shadow-alarms"])
    )
    error_message = "The silence alarm does not page once no complete run has reported within the bound infra/drift.json sets. Once a change to it is applied, rerun the drift part of the missing-result drill in docs/halts-and-drills.md and post its times on #643."
  }

  # An hour with no Ran reads 0 through the fill, so CloudWatch judges the bound's own hours
  # and never older readings it fetches beyond them, as it did for 48 hours under one 24-hour
  # period (#807).
  assert {
    condition = (
      length(aws_cloudwatch_metric_alarm.silent.metric_query) == 2
      && one([for q in aws_cloudwatch_metric_alarm.silent.metric_query : q.expression if q.return_data == true]) == "FILL(m1, 0)"
      && one([for q in aws_cloudwatch_metric_alarm.silent.metric_query : q.id if length(q.metric) > 0]) == "m1"
      && one([for q in aws_cloudwatch_metric_alarm.silent.metric_query : q.metric[0] if length(q.metric) > 0]).namespace == "Ithildin/Drift"
      && one([for q in aws_cloudwatch_metric_alarm.silent.metric_query : q.metric[0] if length(q.metric) > 0]).metric_name == "Ran"
      && one([for q in aws_cloudwatch_metric_alarm.silent.metric_query : q.metric[0] if length(q.metric) > 0]).stat == "Sum"
      && one([for q in aws_cloudwatch_metric_alarm.silent.metric_query : q.metric[0] if length(q.metric) > 0]).period == 3600
      && one([for q in aws_cloudwatch_metric_alarm.silent.metric_query : q.metric[0] if length(q.metric) > 0]).dimensions == null
    )
    error_message = "The silence alarm does not read Ran in hourly periods with an empty hour filled with 0, so readings older than the bound can hold it OK."
  }

  assert {
    condition     = output.bound_seconds == jsondecode(file("${path.module}/../../drift.json")).bound_hours * 3600
    error_message = "The bound the module reports is not the one infra/drift.json sets."
  }
}

run "one_difference_found_outside_an_apply_of_its_root_pages" {
  command = plan

  assert {
    condition = (
      aws_cloudwatch_metric_alarm.found.alarm_name == "ithildin-shadow-drift-found"
      && aws_cloudwatch_metric_alarm.found.namespace == "Ithildin/Drift"
      && aws_cloudwatch_metric_alarm.found.metric_name == "Differences"
      && aws_cloudwatch_metric_alarm.found.statistic == "Sum"
      && aws_cloudwatch_metric_alarm.found.threshold == 1
      && aws_cloudwatch_metric_alarm.found.datapoints_to_alarm == 1
      && aws_cloudwatch_metric_alarm.found.period == 3600
      && aws_cloudwatch_metric_alarm.found.evaluation_periods == 6
      && aws_cloudwatch_metric_alarm.found.comparison_operator == "GreaterThanOrEqualToThreshold"
      && aws_cloudwatch_metric_alarm.found.treat_missing_data == "notBreaching"
      && aws_cloudwatch_metric_alarm.found.actions_enabled == true
      && aws_cloudwatch_metric_alarm.found.dimensions == null
      && aws_cloudwatch_metric_alarm.found.unit == null
      && aws_cloudwatch_metric_alarm.found.ok_actions == null
      && aws_cloudwatch_metric_alarm.found.insufficient_data_actions == null
      && aws_cloudwatch_metric_alarm.found.alarm_actions == toset(["arn:aws:sns:us-east-1:000000000000:ithildin-shadow-alarms"])
    )
    error_message = "The difference alarm does not page on one difference."
  }
}

# A page is fixed text that says where to read the difference, in the account, and carries no
# value from the plan.
run "each_page_names_the_report_and_its_runbook_row" {
  command = plan

  assert {
    condition = alltrue([for a in [aws_cloudwatch_metric_alarm.silent, aws_cloudwatch_metric_alarm.found] :
      strcontains(a.alarm_description, "the CloudWatch log group /ithildin/shadow/drift, in this account")
      && strcontains(a.alarm_description, "Runbook: docs/halts-and-drills.md, ")
      && strcontains(a.alarm_description, "any lock older than three hours")
      && length(a.alarm_description) <= 1024
    ])
    error_message = "A drift page does not name the log group its report is in and its runbook row, or passes CloudWatch's 1,024 characters."
  }

  assert {
    condition = (
      endswith(aws_cloudwatch_metric_alarm.found.alarm_description, "Runbook: docs/halts-and-drills.md, A drift check found a difference")
      && strcontains(aws_cloudwatch_metric_alarm.found.alarm_description, "outside an apply of the root it sits in")
      && strcontains(aws_cloudwatch_metric_alarm.found.alarm_description, "Read it from an hour before this page.")
      && !strcontains(aws_cloudwatch_metric_alarm.silent.alarm_description, "an hour before this page")
      && endswith(aws_cloudwatch_metric_alarm.silent.alarm_description, "Runbook: docs/halts-and-drills.md, A scheduled check's result is missing past its bound")
    )
    error_message = "A drift page names the wrong runbook row."
  }

  assert {
    condition     = aws_cloudwatch_log_group.report.name == "/ithildin/shadow/drift" && aws_cloudwatch_log_group.report.retention_in_days == 30
    error_message = "The report's log group is not /ithildin/shadow/drift, kept 30 days."
  }
}

# Each page's whole text is pinned, so a change to what a page tells the owner fails here
# and changes this test in the same commit.
run "each_page_says_what_to_read_and_run_in_full" {
  command = plan

  assert {
    condition = (
      aws_cloudwatch_metric_alarm.silent.alarm_description == join("\n", [
        "shadow: the drift check reported no complete run for ${jsondecode(file("${path.module}/../../drift.json")).bound_hours} hours. A failed shadow job reports none, and a schedule that is off or not running starts none.",
        "Run first: gh api repos/l3a0/ithildin-runtime/actions/workflows/drift.yml --jq .state, then gh run list --repo l3a0/ithildin-runtime --workflow drift.yml --limit 5. The runbook row's link says what each answer calls for. Read first: the CloudWatch log group /ithildin/shadow/drift, in this account, which holds a stream for each run naming each root the run read, each changed resource's address and the names of its changed attributes, any VM group or VM off the launch template version the code makes, any lock older than three hours, and any No result line with any lines under it.",
        "Runbook: docs/halts-and-drills.md, A scheduled check's result is missing past its bound",
      ])
      && aws_cloudwatch_metric_alarm.found.alarm_description == join("\n", [
        "shadow: the drift check found a difference between infra/ and what the account holds, outside an apply of the root it sits in.",
        "Read first: the CloudWatch log group /ithildin/shadow/drift, in this account, which holds a stream for each run naming each root the run read, each changed resource's address and the names of its changed attributes, any VM group or VM off the launch template version the code makes, any lock older than three hours, and any No result line with any lines under it. Read it from an hour before this page.",
        "Runbook: docs/halts-and-drills.md, A drift check found a difference",
      ])
    )
    error_message = "A drift page says something other than its pinned text."
  }
}

# The pages name the environment the module is planned for, never a fixed one.
run "each_page_names_the_environment_it_is_planned_for" {
  command = plan

  variables {
    environment = "paper"
  }

  assert {
    condition = alltrue([for a in [aws_cloudwatch_metric_alarm.silent, aws_cloudwatch_metric_alarm.found] :
      startswith(a.alarm_description, "paper: ")
      && strcontains(a.alarm_description, "the CloudWatch log group /ithildin/paper/drift, in this account")
      && !strcontains(a.alarm_description, "shadow")
    ])
    error_message = "A drift page names an environment other than the one the module is planned for."
  }
}

run "each_page_reaches_the_push_destination_through_the_route_role_under_its_boundary" {
  command = plan

  assert {
    condition = (
      keys(aws_cloudwatch_event_rule.page) == ["found", "silent"]
      && alltrue([for k, t in aws_cloudwatch_event_target.page :
        t.arn == var.push_destination_arn
        && t.role_arn == "arn:aws:iam::000000000000:role/ithildin-shadow-drift-route"
        && t.dead_letter_config[0].arn == "arn:aws:sqs:us-east-1:000000000000:ithildin-shadow-drift-dead"
      ])
      && aws_iam_role.route[0].permissions_boundary == var.route_boundary_arn
    )
    error_message = "A drift page does not reach the push destination through the route role under the route boundary."
  }

  assert {
    condition = alltrue([for k, r in aws_cloudwatch_event_rule.page :
      jsondecode(r.event_pattern) == {
        source        = ["aws.cloudwatch"]
        "detail-type" = ["CloudWatch Alarm State Change"]
        resources     = ["arn:aws:cloudwatch:us-east-1:000000000000:alarm:ithildin-shadow-drift-${k}"]
        detail        = { state = { value = ["ALARM"] } }
      }
      && (r.state == null || r.state == "ENABLED")
      && r.is_enabled != false
    ])
    error_message = "A drift rule is disabled, or carries a change other than its own alarm's move to ALARM from CloudWatch."
  }

  assert {
    condition = jsondecode(aws_iam_role.route[0].assume_role_policy).Statement[0].Condition.ArnEquals["aws:SourceArn"] == [
      for page in ["found", "silent"] : "arn:aws:events:us-east-1:000000000000:rule/ithildin-shadow-drift-${page}"
    ]
    error_message = "The drift route role trusts more than its own two rules."
  }
}

run "with_no_push_destination_the_pages_go_by_email_alone" {
  command = plan

  variables {
    push_destination_arn = null
    route_boundary_arn   = null
  }

  assert {
    condition     = length(aws_cloudwatch_event_rule.page) == 0 && length(aws_iam_role.route) == 0 && length(aws_sqs_queue.dead_letter) == 0
    error_message = "The drift check pushes with no push destination."
  }
}

run "a_push_destination_with_no_route_boundary_is_refused" {
  command = plan

  variables {
    route_boundary_arn = null
  }

  expect_failures = [aws_iam_role.route]
}

run "a_state_key_outside_a_roots_folder_is_refused" {
  command = plan

  variables {
    state_keys = ["bootstrap/terraform.tfstate", "*"]
  }

  expect_failures = [var.state_keys]
}

run "a_log_group_named_by_a_wildcard_is_refused" {
  command = plan

  variables {
    log_groups = ["/ithildin/shadow/*"]
  }

  expect_failures = [var.log_groups]
}

run "a_log_group_named_by_a_single_character_wildcard_is_refused" {
  command = plan

  variables {
    log_groups = ["/ithildin/shadow/hos?"]
  }

  expect_failures = [var.log_groups]
}

run "a_log_group_with_no_leading_slash_is_refused" {
  command = plan

  variables {
    log_groups = ["ithildin/shadow/host"]
  }

  expect_failures = [var.log_groups]
}

run "no_state_key_is_refused" {
  command = plan

  variables {
    state_keys = []
  }

  expect_failures = [var.state_keys]
}

run "a_report_kept_for_a_period_cloudwatch_does_not_offer_is_refused" {
  command = plan

  variables {
    report_days = 2
  }

  expect_failures = [var.report_days]
}
