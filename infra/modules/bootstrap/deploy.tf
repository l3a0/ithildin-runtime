# The deploy's floor check, where deploy_workflow is set, as on shadow. scripts/deploy_shadow.py's
# step 8 refuses a digest below the confinement floor, and a red run alone reaches nobody, so the
# refusal reports a count to the namespace below and this alarm pages it.
#
# 1. The deploy role may put one metric, to this namespace alone, as roles.tf's deploy policy
#    says.
# 2. One CloudWatch alarm fires on the first `Refused` count with the reason `below-floor` in any
#    of the latest ten hours. It emails through the account's alarm topic and pushes through
#    the API destination the owner creates, by one EventBridge rule, as promotion.tf does.

locals {
  deploys = var.deploy_workflow == null ? 0 : 1

  # scripts/deploy_shadow.py's NAMESPACE and FLOOR_REASON, which tests/test_deploy_shadow.py
  # holds equal.
  deploy_namespace = "Ithildin/Deploy"
  deploy_reason    = "below-floor"
  deploy_name      = "ithildin-${local.environment}-deploy-floor"
  deploy_lines = [
    "${local.environment}: the deploy refused to pin a release below the confinement floor. Its run's error line names the floor, the merge that raised it, and a release at or above it.",
    "Run first: gh run list --workflow ${coalesce(var.deploy_workflow, "none")} --limit 5, then read the newest failed run's log, whose error line says what to do",
    "Runbook: docs/halts-and-drills.md, Alarms on deployment and release",
  ]
  deploy_alarm_arn = "arn:aws:cloudwatch:us-east-1:${local.account_id}:alarm:${local.deploy_name}"
  deploy_rule_arn  = "arn:aws:events:us-east-1:${local.account_id}:rule/${local.deploy_name}"

  # The topic's statement admitting the deploy's alarm, which main.tf's topic policy adds
  # where the deploy role exists.
  deploy_topic_statements = [for s in [{
    Sid       = "AdmitTheDeploysFloorAlarm"
    Effect    = "Allow"
    Principal = { Service = "cloudwatch.amazonaws.com" }
    Action    = "SNS:Publish"
    Resource  = aws_sns_topic.alarms.arn
    Condition = {
      StringEquals = { "aws:SourceAccount" = local.account_id }
      ArnEquals    = { "aws:SourceArn" = [local.deploy_alarm_arn] }
    }
  }] : s if local.deploys == 1]
}

# A refusal in any of the latest ten hours fires the alarm, and ten quiet hours return it to OK.
# Each merge's deploy runs once, so a floor that refuses every merge pages again on the first
# merge after ten quiet hours.
resource "aws_cloudwatch_metric_alarm" "deploy_floor" {
  count = local.deploys

  alarm_name          = local.deploy_name
  alarm_description   = join("\n", local.deploy_lines)
  namespace           = local.deploy_namespace
  metric_name         = "Refused"
  dimensions          = { Reason = local.deploy_reason }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 10
  datapoints_to_alarm = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]

  lifecycle {
    precondition {
      condition     = var.push_destination_arn != null
      error_message = "deploy_workflow needs push_destination_arn beside it, which carries the floor's page."
    }
  }
}

resource "aws_cloudwatch_event_rule" "deploy_floor" {
  count = local.deploys

  name        = local.deploy_name
  description = "Carries ${local.deploy_name}'s change to ALARM to the push topic."
  event_pattern = jsonencode({
    source        = ["aws.cloudwatch"]
    "detail-type" = ["CloudWatch Alarm State Change"]
    resources     = [local.deploy_alarm_arn]
    detail        = { state = { value = ["ALARM"] } }
  })
}

# The route's role takes the session-ready route's boundary, which allows only the push
# destination.
resource "aws_iam_role" "deploy_floor_route" {
  count = local.deploys

  name                 = "${local.deploy_name}-route"
  permissions_boundary = aws_iam_policy.route_boundary.arn
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = local.account_id }
        ArnEquals    = { "aws:SourceArn" = [local.deploy_rule_arn] }
      }
    }]
  })
}

resource "aws_iam_role_policy" "deploy_floor_route" {
  count = local.deploys

  name = "invoke-push"
  role = aws_iam_role.deploy_floor_route[0].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "InvokeThePushDestination"
      Effect   = "Allow"
      Action   = ["events:InvokeApiDestination"]
      Resource = [var.push_destination_arn]
    }]
  })
}

# A push the topic refuses lands here.
resource "aws_sqs_queue" "deploy_floor_dead_letter" {
  count = local.deploys

  name                      = "${local.deploy_name}-dead"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue_policy" "deploy_floor_dead_letter" {
  count = local.deploys

  queue_url = aws_sqs_queue.deploy_floor_dead_letter[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sqs:SendMessage"
      Resource  = aws_sqs_queue.deploy_floor_dead_letter[0].arn
      Condition = { ArnEquals = { "aws:SourceArn" = [local.deploy_rule_arn] } }
    }]
  })
}

resource "aws_cloudwatch_event_target" "deploy_floor" {
  count = local.deploys

  rule     = aws_cloudwatch_event_rule.deploy_floor[0].name
  arn      = var.push_destination_arn
  role_arn = aws_iam_role.deploy_floor_route[0].arn

  input_transformer {
    input_paths = {
      time   = "$.time"
      reason = "$.detail.state.reason"
    }
    # EventBridge fills a placeholder only where <name> stands as written, and jsonencode
    # writes < and > as < and >, so those two are put back.
    input_template = replace(replace(jsonencode(join("\n", concat(local.deploy_lines, ["At <time>: <reason>"]))), "\\u003c", "<"), "\\u003e", ">")
  }

  http_target {
    header_parameters = {
      Title    = "${local.environment}: deploy refused below the confinement floor"
      Priority = "high"
    }
  }

  dead_letter_config {
    arn = aws_sqs_queue.deploy_floor_dead_letter[0].arn
  }

  retry_policy {
    maximum_event_age_in_seconds = 3600
    maximum_retry_attempts       = 10
  }
}
