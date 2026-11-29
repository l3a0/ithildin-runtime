# One deployment's session-ready check: an alarm due each weekday morning that pages its
# environment's push topic when the supervisor has not reported, as 07-deployment.md's
# "What the session-ready check catches" says. #202's apply instantiates it in each
# environment's account, once for each deployment there.
#
# A metric alarm follows UTC and knows no weekday, so it cannot be due at a New York time on
# its own. Three pieces make it due:
#
# 1. An EventBridge Scheduler schedule, in New York time on every weekday at the session
#    timer plus its margin, writes a 0 to the deployment's `Ready` metric. The schedule's
#    expression and zone come from `ready_schedule` in runtime/deployment.py.
# 2. The supervisor writes a 1 to the same metric each minute, from the moment its plan is
#    stored or read until it ends, through adapters/ready.py.
# 3. The alarm reads each five minutes' largest value and fires below 1. A period with no
#    data counts as healthy, so it stays quiet at night and at weekends.
#
# So the due period holds the 0 and no 1 only when no supervisor is ready, and the alarm
# fires. The next period holds no data and the alarm returns to OK, so a second missed day
# changes its state again and pages again, with no second route.
#
# The route carries the alarm's change to ALARM to the push topic through an API
# destination. The topic's name is its only password, so the module creates the
# destination with a stand-in address and leaves the address out of what OpenTofu
# changes. The owner writes the real one by hand in each environment, as
# docs/what-a-person-runs.md says, so it enters no tracked file and no OpenTofu state.
# A push the topic refuses lands on the route's dead-letter queue.
#
# The price is three pieces besides the alarm: the schedule, its role, which the apply must
# be allowed to pass to Scheduler, and the API destination's connection, whose stand-in
# key EventBridge keeps in a Secrets Manager secret billed at about $0.40 a month.

terraform {
  required_version = "~> 1.13"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

variable "name_prefix" {
  description = "The prefix every name starts with, such as ithildin-shadow."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]{0,30}$", var.name_prefix))
    error_message = "The prefix is 1 to 31 lowercase letters, digits and hyphens."
  }
}

variable "environment" {
  description = "The environment's name, which the page's first line names."
  type        = string
  nullable    = false
}

variable "account" {
  description = "The deployment's account alias, which the page's first line names, never a broker's number."
  type        = string
  nullable    = false
}

variable "deployment" {
  description = "The deployment whose supervisor reports, the metric's one dimension."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]{0,20}$", var.deployment))
    error_message = "The deployment is 1 to 21 lowercase letters, digits and hyphens."
  }
}

variable "due_expression" {
  description = "When the check is due, as runtime/deployment.py's ready_schedule writes it, such as cron(30 9 ? * MON-FRI *)."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^cron\\([0-9]{1,2} [0-9]{1,2} \\? \\* MON-FRI \\*\\)$", var.due_expression))
    error_message = "The due time is one minute and hour on every weekday, as ready_schedule writes it."
  }
}

variable "due_timezone" {
  description = "The zone the due time is read in, the exchange's."
  type        = string
  nullable    = false

  validation {
    condition     = var.due_timezone == "America/New_York"
    error_message = "The check is due on the exchange's clock, America/New_York."
  }
}

variable "first_command" {
  description = "The command the page's second line names, the first to run."
  type        = string
  nullable    = false
}

locals {
  # adapters/ready.py writes these three names, and tests/test_ready.py holds them equal.
  namespace = "Ithildin/SessionReady"
  metric    = "Ready"
  dimension = "Deployment"

  name = "${var.name_prefix}-session-ready-${var.deployment}"
  row  = "A session-ready check's report is late"
  # The page's three lines: what happened, the command to run first, and the runbook's row.
  lines = [
    "${var.environment} ${var.account}: the supervisor of ${var.deployment} did not report ready by the session-ready check's due time, <time>. The VM may not have booted, or the supervisor has not stored or read today's plan. <reason>",
    "Run first: ${var.first_command}",
    "Runbook: docs/halts-and-drills.md, ${local.row}",
  ]
}

data "aws_caller_identity" "current" {}

# The schedule's role may write this namespace alone.
resource "aws_iam_role" "scheduler" {
  name = "${local.name}-due"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "scheduler.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id } }
    }]
  })
}

data "aws_iam_policy_document" "write_metric" {
  statement {
    actions   = ["cloudwatch:PutMetricData"]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "cloudwatch:namespace"
      values   = [local.namespace]
    }
  }
}

resource "aws_iam_role_policy" "scheduler" {
  name   = "write-session-ready"
  role   = aws_iam_role.scheduler.id
  policy = data.aws_iam_policy_document.write_metric.json
}

resource "aws_scheduler_schedule" "due" {
  name                         = "${local.name}-due"
  schedule_expression          = var.due_expression
  schedule_expression_timezone = var.due_timezone

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = "arn:aws:scheduler:::aws-sdk:cloudwatch:putMetricData"
    role_arn = aws_iam_role.scheduler.arn
    input = jsonencode({
      Namespace = local.namespace
      MetricData = [{
        MetricName = local.metric
        Dimensions = [{ Name = local.dimension, Value = var.deployment }]
        Value      = 0
        Unit       = "Count"
      }]
    })

    retry_policy {
      maximum_event_age_in_seconds = 240
      maximum_retry_attempts       = 3
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "ready" {
  alarm_name          = local.name
  alarm_description   = join("\n", local.lines)
  namespace           = local.namespace
  metric_name         = local.metric
  dimensions          = { (local.dimension) = var.deployment }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  datapoints_to_alarm = 1
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "notBreaching"
  # The route below reads the alarm's change of state, so the alarm takes no action of its own.
  actions_enabled = false
}

resource "aws_cloudwatch_event_rule" "ready" {
  name        = local.name
  description = "Carries ${local.name}'s change to ALARM to the push topic."
  event_pattern = jsonencode({
    source        = ["aws.cloudwatch"]
    "detail-type" = ["CloudWatch Alarm State Change"]
    resources     = [aws_cloudwatch_metric_alarm.ready.arn]
    detail        = { state = { value = ["ALARM"] } }
  })
}

# ntfy's public topic needs no key, and EventBridge's connection needs one, so this one names
# the route. It is no secret.
resource "aws_cloudwatch_event_connection" "push" {
  name               = local.name
  authorization_type = "API_KEY"

  auth_parameters {
    api_key {
      key   = "X-Ithildin-Route"
      value = local.name
    }
  }
}

resource "aws_cloudwatch_event_api_destination" "push" {
  name                             = local.name
  invocation_endpoint              = "https://ntfy.sh/stand-in-written-by-hand"
  http_method                      = "POST"
  invocation_rate_limit_per_second = 1
  connection_arn                   = aws_cloudwatch_event_connection.push.arn

  lifecycle {
    # The owner writes the topic's address by hand, and no apply puts the stand-in back.
    ignore_changes = [invocation_endpoint]
  }
}

resource "aws_iam_role" "route" {
  name = "${local.name}-route"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id } }
    }]
  })
}

resource "aws_iam_role_policy" "route" {
  name = "invoke-push"
  role = aws_iam_role.route.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "events:InvokeApiDestination"
      Resource = aws_cloudwatch_event_api_destination.push.arn
    }]
  })
}

resource "aws_sqs_queue" "dead_letter" {
  name                      = "${local.name}-dead"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue_policy" "dead_letter" {
  queue_url = aws_sqs_queue.dead_letter.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sqs:SendMessage"
      Resource  = aws_sqs_queue.dead_letter.arn
      Condition = { ArnEquals = { "aws:SourceArn" = aws_cloudwatch_event_rule.ready.arn } }
    }]
  })
}

resource "aws_cloudwatch_event_target" "push" {
  rule     = aws_cloudwatch_event_rule.ready.name
  arn      = aws_cloudwatch_event_api_destination.push.arn
  role_arn = aws_iam_role.route.arn

  input_transformer {
    input_paths = {
      time   = "$.time"
      reason = "$.detail.state.reason"
    }
    input_template = jsonencode(join("\n", local.lines))
  }

  http_target {
    header_parameters = {
      Title    = "${var.environment}: session-ready check missed"
      Priority = "high"
    }
  }

  dead_letter_config {
    arn = aws_sqs_queue.dead_letter.arn
  }

  retry_policy {
    maximum_event_age_in_seconds = 3600
    maximum_retry_attempts       = 10
  }
}

output "reporter_policy_json" {
  description = "The grant the supervisor's role takes to report: cloudwatch:PutMetricData on this namespace alone."
  value       = data.aws_iam_policy_document.write_metric.json
}

output "scheduler_role_arn" {
  description = "The schedule's role, which the apply's role must be allowed to pass to scheduler.amazonaws.com."
  value       = aws_iam_role.scheduler.arn
}

output "api_destination" {
  description = "The API destination whose address the owner writes by hand."
  value       = aws_cloudwatch_event_api_destination.push.name
}

output "check" {
  description = "What the check reads and writes, from the resources, which the tests read."
  value = {
    alarm      = aws_cloudwatch_metric_alarm.ready.alarm_name
    statistic  = aws_cloudwatch_metric_alarm.ready.statistic
    period     = aws_cloudwatch_metric_alarm.ready.period
    threshold  = aws_cloudwatch_metric_alarm.ready.threshold
    comparison = aws_cloudwatch_metric_alarm.ready.comparison_operator
    missing    = aws_cloudwatch_metric_alarm.ready.treat_missing_data
    dimensions = aws_cloudwatch_metric_alarm.ready.dimensions
    pattern    = jsondecode(aws_cloudwatch_event_rule.ready.event_pattern)
    pulse      = jsondecode(aws_scheduler_schedule.due.target[0].input)
    endpoint   = aws_cloudwatch_event_api_destination.push.invocation_endpoint
    dead       = jsondecode(aws_sqs_queue_policy.dead_letter.policy)
    template   = aws_cloudwatch_event_target.push.input_transformer[0].input_template
  }
}
