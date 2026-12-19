# One deployment's session-ready check: an alarm due each weekday morning that pages its
# environment's push topic when the supervisor has not reported, as 07-deployment.md's
# "What the session-ready check catches" says. Each environment's apply instantiates it in that
# account, once for each deployment there, as infra/shadow/session_ready.tf does on shadow.
#
# A metric alarm follows UTC and knows no weekday, so it cannot be due at a New York time on
# its own. Three pieces make it due:
#
# 1. An EventBridge Scheduler schedule, in New York time on every weekday at the session
#    timer plus its margin, writes a 0 to the deployment's `Ready` metric, and a 1 to its
#    `Pulse` metric. The schedule's expression and zone come from `ready_schedule` in
#    runtime/deployment.py.
# 2. The supervisor writes a 1 to the same metric each minute, from the moment its plan is
#    stored or read until it ends, through adapters/ready.py.
# 3. The alarm reads each five minutes' largest value and fires below 1. A period with no
#    data counts as healthy, so it stays quiet at night and at weekends.
#
# So the due period holds the 0 and no 1 only when no supervisor is ready, and the alarm
# fires. The next period holds no data and the alarm returns to OK, so a second missed day
# changes its state again and pages again, with no second route.
#
# A schedule that stops writing would leave every period empty, so the first alarm would
# never fire. A second alarm watches the schedule: it counts the `Pulse` values in each hour
# of the latest four days, fills an hour with none with 0, and fires once all 96 hours read 0.
# Friday's pulse to Monday's is 72 hours, and 73 across November's clock change, which three
# days would not cover, so four do. A schedule that stops writing pages within an hour after
# four days have passed since its last pulse, because CloudWatch evaluates an alarm that spans
# more than a day once an hour. The dead-man check still pages a dead VM at its own time.
# Without the fill, CloudWatch judges by the newest real readings it fetches beyond the four
# days and ignores the missing-data setting, so four daily spans could hold the alarm OK past
# its bound (#807).
#
# The route carries either alarm's change to ALARM to the push topic, through an API
# destination the owner creates by hand in each environment and the module names by its
# ARN, as docs/what-a-person-runs.md says. The topic's name is its only password, and
# OpenTofu reads every attribute of a resource it manages into its state, so the module
# manages neither the destination nor its connection. The address then enters no tracked
# file and no OpenTofu state. A push the topic refuses lands on the route's dead-letter
# queue.
#
# Besides the first alarm, five pieces carry a cost or a step for the owner: the schedule, its
# role, which the apply must be allowed to pass to Scheduler, the route's role, which it must be
# allowed to pass to EventBridge, the schedule's own alarm, and the destination's connection, whose key EventBridge keeps in a Secrets Manager secret billed at about $0.40
# a month and which the owner creates once per environment.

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

  # Every name here is the prefix, "-session-ready-", the deployment and a suffix of up to
  # nine characters. 64 is the tightest limit among them, the one schedules, groups, roles
  # and rules carry.
  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]{0,19}$", var.name_prefix))
    error_message = "The prefix is 1 to 20 lowercase letters, digits and hyphens."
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
    condition     = can(regex("^[a-z0-9][a-z0-9-]{0,19}$", var.deployment))
    error_message = "The deployment is 1 to 20 lowercase letters, digits and hyphens."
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

variable "push_destination_arn" {
  description = "The ARN of the API destination to the environment's push topic, which the owner creates by hand."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^arn:aws:events:[a-z0-9-]+:[0-9]{12}:api-destination/[A-Za-z0-9._-]+/[A-Za-z0-9-]+$", var.push_destination_arn))
    error_message = "The push destination is an EventBridge API destination's ARN."
  }
}

variable "schedule_boundary_arn" {
  description = "The permissions boundary the schedule's role is created with, which the environment's bootstrap creates and the apply may never write or remove."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^arn:aws:iam::[0-9]{12}:policy/[A-Za-z0-9+=,.@_-]+$", var.schedule_boundary_arn))
    error_message = "The schedule's boundary is an IAM policy's ARN."
  }
}

variable "route_boundary_arn" {
  description = "The permissions boundary the routes' role is created with, which the environment's bootstrap creates and the apply may never write or remove."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^arn:aws:iam::[0-9]{12}:policy/[A-Za-z0-9+=,.@_-]+$", var.route_boundary_arn))
    error_message = "The routes' boundary is an IAM policy's ARN."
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
  # The schedule's own count, which the second alarm reads.
  pulse = "Pulse"

  name       = "${var.name_prefix}-session-ready-${var.deployment}"
  account_id = data.aws_caller_identity.current.account_id
  region     = data.aws_region.current.region
  # Each page is three lines, what happened, the command to run first and the runbook's row, and
  # then the alarm's time and CloudWatch's reason.
  # The route sends the alarm's description, so each alarm carries its own.
  ready_lines = [
    "${var.environment} ${var.account}: the supervisor of ${var.deployment} did not report ready by the session-ready check's due time. The VM may not have booted, the supervisor may not have stored or read today's plan, or it halted the run before its first tick.",
    "Run first: ${var.first_command}",
    "Runbook: docs/halts-and-drills.md, A session-ready check's report is late",
  ]
  pulse_lines = [
    "${var.environment} ${var.account}: the session-ready check's schedule for ${var.deployment} has written nothing for four days, so the check cannot page a missed morning.",
    "Run first: aws scheduler get-schedule --region ${local.region} --group-name ${local.name} --name ${local.name}-due",
    "Runbook: docs/halts-and-drills.md, The session-ready check's schedule stopped writing",
  ]
  # The one grant both writers of the namespace take: the schedule's role here, and the
  # supervisor's role, which each environment's apply gives it from the
  # reporter_policy_json output, #202 on shadow.
  write_metric = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "cloudwatch:PutMetricData"
      Resource  = "*"
      Condition = { StringEquals = { "cloudwatch:namespace" = local.namespace } }
    }]
  })
}

data "aws_caller_identity" "current" {}

data "aws_region" "current" {}

# The schedule's group of its own, because Scheduler names the group, never the schedule,
# when it assumes the role, so the trust below can name no narrower source.
resource "aws_scheduler_schedule_group" "due" {
  name = local.name
}

# The schedule's role may write this namespace alone. Each role is created with the boundary
# its environment's bootstrap holds, so a wider inline policy written later gains nothing.
resource "aws_iam_role" "scheduler" {
  name                 = "${local.name}-due"
  permissions_boundary = var.schedule_boundary_arn
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "scheduler.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = local.account_id }
        ArnEquals    = { "aws:SourceArn" = aws_scheduler_schedule_group.due.arn }
      }
    }]
  })
}

resource "aws_iam_role_policy" "scheduler" {
  name   = "write-session-ready"
  role   = aws_iam_role.scheduler.id
  policy = local.write_metric
}

resource "aws_scheduler_schedule" "due" {
  name                         = "${local.name}-due"
  group_name                   = aws_scheduler_schedule_group.due.name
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
      MetricData = [
        {
          MetricName = local.metric
          Dimensions = [{ Name = local.dimension, Value = var.deployment }]
          Value      = 0
          Unit       = "Count"
        },
        {
          MetricName = local.pulse
          Dimensions = [{ Name = local.dimension, Value = var.deployment }]
          Value      = 1
          Unit       = "Count"
        },
      ]
    })

    retry_policy {
      maximum_event_age_in_seconds = 240
      maximum_retry_attempts       = 3
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "ready" {
  alarm_name          = local.name
  alarm_description   = join("\n", local.ready_lines)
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

# The schedule's own alarm: four days of hours in a row with no pulse fire it, and an hour
# with no data reads 0 through the fill.
resource "aws_cloudwatch_metric_alarm" "pulse" {
  alarm_name          = "${local.name}-schedule"
  alarm_description   = join("\n", local.pulse_lines)
  evaluation_periods  = 96
  datapoints_to_alarm = 96
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  actions_enabled     = false

  metric_query {
    id          = "pulses"
    expression  = "FILL(m1, 0)"
    label       = "Pulses in the hour, 0 where none was written"
    return_data = true
  }

  metric_query {
    id = "m1"
    metric {
      namespace   = local.namespace
      metric_name = local.pulse
      dimensions  = { (local.dimension) = var.deployment }
      stat        = "SampleCount"
      period      = 3600
    }
  }
}

# One rule and one target for each alarm, so each page's three lines are fixed text in its
# own template, with only the time and CloudWatch's reason filled in.
locals {
  pages = {
    ready    = { alarm = aws_cloudwatch_metric_alarm.ready.arn, rule = local.name, lines = local.ready_lines }
    schedule = { alarm = aws_cloudwatch_metric_alarm.pulse.arn, rule = "${local.name}-schedule", lines = local.pulse_lines }
  }
  rule_arns = [for page in local.pages : "arn:aws:events:${local.region}:${local.account_id}:rule/${page.rule}"]
}

resource "aws_cloudwatch_event_rule" "page" {
  for_each    = local.pages
  name        = each.value.rule
  description = "Carries ${each.value.rule}'s change to ALARM to the push topic."
  event_pattern = jsonencode({
    source        = ["aws.cloudwatch"]
    "detail-type" = ["CloudWatch Alarm State Change"]
    resources     = [each.value.alarm]
    detail        = { state = { value = ["ALARM"] } }
  })
}

resource "aws_iam_role" "route" {
  name                 = "${local.name}-route"
  permissions_boundary = var.route_boundary_arn
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = local.account_id }
        ArnEquals    = { "aws:SourceArn" = local.rule_arns }
      }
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
      Resource = var.push_destination_arn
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
      Condition = { ArnEquals = { "aws:SourceArn" = [for rule in aws_cloudwatch_event_rule.page : rule.arn] } }
    }]
  })
}

resource "aws_cloudwatch_event_target" "page" {
  for_each = local.pages
  rule     = aws_cloudwatch_event_rule.page[each.key].name
  arn      = var.push_destination_arn
  role_arn = aws_iam_role.route.arn

  input_transformer {
    input_paths = {
      time   = "$.time"
      reason = "$.detail.state.reason"
    }
    # EventBridge fills a placeholder only where <name> stands as written, and jsonencode
    # writes < and > as \u003c and \u003e, so those two are put back.
    input_template = replace(replace(jsonencode(join("\n", concat(each.value.lines, ["At <time>: <reason>"]))), "\\u003c", "<"), "\\u003e", ">")
  }

  http_target {
    header_parameters = {
      Title    = "${var.environment}: session-ready check"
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
  value       = local.write_metric
}

output "scheduler_role_arn" {
  description = "The schedule's role, which the apply's role must be allowed to pass to scheduler.amazonaws.com."
  value       = aws_iam_role.scheduler.arn
}

output "route_role_arn" {
  description = "The routes' role, which the apply's role must be allowed to pass to events.amazonaws.com."
  value       = aws_iam_role.route.arn
}

output "dead_letter_queue_arn" {
  description = "The route's dead-letter queue, which the alarm on dead-letter depth that #11 builds will read."
  value       = aws_sqs_queue.dead_letter.arn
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
    patterns   = { for key, rule in aws_cloudwatch_event_rule.page : key => jsondecode(rule.event_pattern) }
    pulse      = jsondecode(aws_scheduler_schedule.due.target[0].input)
    dead       = jsondecode(aws_sqs_queue_policy.dead_letter.policy)
    grant      = jsondecode(aws_iam_role_policy.scheduler.policy)
    reporter   = jsondecode(local.write_metric)
    targets    = { for key, target in aws_cloudwatch_event_target.page : key => target.arn }
    invoke     = jsondecode(aws_iam_role_policy.route.policy)
    boundaries = {
      scheduler = aws_iam_role.scheduler.permissions_boundary
      route     = aws_iam_role.route.permissions_boundary
    }
    trusts = {
      scheduler = jsondecode(aws_iam_role.scheduler.assume_role_policy)
      route     = jsondecode(aws_iam_role.route.assume_role_policy)
    }
    dead_letters = { for key, target in aws_cloudwatch_event_target.page : key => target.dead_letter_config[0].arn }
    schedule_alarm = {
      threshold  = aws_cloudwatch_metric_alarm.pulse.threshold
      comparison = aws_cloudwatch_metric_alarm.pulse.comparison_operator
      expression = one([for q in aws_cloudwatch_metric_alarm.pulse.metric_query : q.expression if q.return_data == true])
      metric     = one([for q in aws_cloudwatch_metric_alarm.pulse.metric_query : q.metric[0].metric_name if length(q.metric) > 0])
      statistic  = one([for q in aws_cloudwatch_metric_alarm.pulse.metric_query : q.metric[0].stat if length(q.metric) > 0])
      period     = one([for q in aws_cloudwatch_metric_alarm.pulse.metric_query : q.metric[0].period if length(q.metric) > 0])
      dimensions = one([for q in aws_cloudwatch_metric_alarm.pulse.metric_query : q.metric[0].dimensions if length(q.metric) > 0])
      evaluation = aws_cloudwatch_metric_alarm.pulse.evaluation_periods
      datapoints = aws_cloudwatch_metric_alarm.pulse.datapoints_to_alarm
      missing    = aws_cloudwatch_metric_alarm.pulse.treat_missing_data
    }
    templates = { for key, target in aws_cloudwatch_event_target.page : key => target.input_transformer[0].input_template }
  }
}
