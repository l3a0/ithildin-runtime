# The promotion job's role and the promotion check, where promote_from is set, as on paper.
# docs/architecture/07-deployment.md's environment rules 1, 2, 5 and 6 say what the job does,
# and scripts/promote_paper.py's docstring lists its thirteen steps, which the comments below
# name. The owner applies this with the rest of the environment's bootstrap, so the role and
# the check exist before the merge that turns the job's schedule on.
#
# 1. The role, ithildin-<environment>-promotion, trusts the promotion workflow on main, in
#    the GitHub environment <environment>-promotion alone. It reads the source environment's
#    records and its own environment's, and writes only this environment's pin and promotion
#    records.
# 2. The check is seven CloudWatch alarms on the namespace the job reports to: one that fires
#    once no report lands for 38 hours, and one for each reason a refusal names. Each emails through
#    the account's alarm topic and pushes through the API destination the owner creates, by
#    one EventBridge rule each, as infra/modules/session_ready does.

locals {
  promotes = var.promote_from == null ? 0 : 1

  promotion_role    = "ithildin-${local.environment}-promotion"
  promotion_subject = "${local.github_subject_prefix}:environment:${local.environment}-promotion:job_workflow_ref:${local.workflows}/${coalesce(var.promotion_workflow, "none")}@refs/heads/main"

  # The source environment's bucket and its deployment's runs, by the names
  # runtime/deployment.py's table gives it.
  source_bucket = "arn:aws:s3:::ithildin-runtime-${coalesce(var.promote_from, "none")}"
  source_runs   = "${local.source_bucket}/runs/${coalesce(var.promote_from, "none")}"

  # scripts/promote_paper.py's NAMESPACE and its two metrics, and the reasons
  # runtime/promotion.py's Reason names, which tests/test_promote_paper.py holds equal.
  promotion_namespace = "Ithildin/Promotion"
  promotion_name      = "ithildin-${local.environment}-promotion"
  promotion_runbook   = "Runbook: docs/halts-and-drills.md, Alarms on deployment and release"
  # The silence alarm's bound, in hours. promote.yml's slots run every 15 minutes from 23:00 to
  # 12:45 UTC, so two nights that each report can sit apart from the first slot of one, 23:00,
  # to the last slot of the next, 12:45 two days later, 37 hours 45 minutes. The bound is the
  # first whole hour past that gap, and tests/test_promote_paper.py derives it from the crons.
  # It assumes runs start at their slot times. A last slot GitHub starts late outside paper's
  # session hours still reports, so a night reporting only that late beside one reporting only
  # at 23:00 can page.
  promotion_bound_hours = 38
  # No angle brackets, which the route's template would read as placeholders.
  promotion_first = "Run first: gh run list --workflow ${coalesce(var.promotion_workflow, "none")} --limit 5, then read the newest failed run's log, whose error line names the step that refused and why"
  promotion_reasons = {
    "paper-not-clear"  = "${local.environment} holds an open halt, a set kill switch, a fired loss stop, a pending override or a lease held by a lost VM"
    "blocked"          = "a rollback blocked the release in one of the two buckets"
    "promotion-paused" = "a person paused promotion to ${local.environment}, and the pause stands until ithildin promotion resume lifts it"
    "read-failed"      = "a read of a bucket, GitHub or healthchecks.io failed"
    "check-failed"     = "the release's attestation, its deploy record or its apply failed a check, paper's pin naming no digest, shadow's pin missing or naming no digest, paper's promotion record of the digest naming another digest, or shadow's deploy record of the digest or of the pinned one missing, naming another digest or naming no time, the promotion record or pin could not be written, or the job's own code raised"
    "below-floor"      = "the release is below the confinement floor of ${local.environment} or of its source, and the floor rose more than 96 hours ago, so no release at or above it reached the source in that time"
  }
  promotion_pages = merge(
    {
      silent = {
        lines = [
          "${local.environment}: the promotion job sent no report for ${local.promotion_bound_hours} hours, so a whole night of slots reported nothing. GitHub may have dropped every scheduled run, turned the repository's schedules off after 60 days with no activity, or the job failed before it reported.",
          local.promotion_first,
          local.promotion_runbook,
        ]
      }
    },
    {
      for reason, what in local.promotion_reasons : reason => {
        lines = [
          "${local.environment}: the promotion job refused to promote, for ${reason}: ${what}.",
          local.promotion_first,
          local.promotion_runbook,
        ]
      }
    },
  )
  promotion_alarm_arns = [for page in keys(local.promotion_pages) : "arn:aws:cloudwatch:us-east-1:${local.account_id}:alarm:${local.promotion_name}-${page}"]
  promotion_rule_arns  = [for page in keys(local.promotion_pages) : "arn:aws:events:us-east-1:${local.account_id}:rule/${local.promotion_name}-${page}"]

  # The topic's statement admitting the promotion check's alarms, which main.tf's topic
  # policy adds where the check exists.
  promotion_topic_statements = [for s in [{
    Sid       = "AdmitThePromotionChecksAlarms"
    Effect    = "Allow"
    Principal = { Service = "cloudwatch.amazonaws.com" }
    Action    = "SNS:Publish"
    Resource  = aws_sns_topic.alarms.arn
    Condition = {
      StringEquals = { "aws:SourceAccount" = local.account_id }
      ArnEquals    = { "aws:SourceArn" = local.promotion_alarm_arns }
    }
  }] : s if local.promotes == 1]
}

resource "aws_iam_role" "promotion" {
  count = local.promotes

  name = local.promotion_role

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = local.github_oidc_provider_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub" = local.promotion_subject
        }
      }
    }]
  })

  depends_on = [aws_iam_openid_connect_provider.github]

  lifecycle {
    precondition {
      condition     = var.promotion_workflow != null && var.push_destination_arn != null
      error_message = "promote_from needs promotion_workflow and push_destination_arn beside it."
    }
  }
}

# Environment rule 5, narrowed to what each step reads, which tests/test_shadow_bootstrap.py
# holds against the step that uses it. Neither bucket is listed under a prefix condition, because a missing key then
# answers 403 rather than 404, and the block read would fail on every digest no rollback
# blocked, as list_the_bucket in roles.tf says. The price is that the role can list the name
# of every key in both buckets.
resource "aws_iam_role_policy" "promotion" {
  count = local.promotes

  name = "promote-to-${local.environment}"
  role = aws_iam_role.promotion[0].name

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      local.list_the_bucket,
      {
        Sid      = "ListTheSourceBucket"
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = [local.source_bucket]
      },
      {
        # Steps 1 and 3: the source's finished sessions, the release each ran, its plan, its
        # halts, every decision's results and the comparison with a replay. The broker's
        # pages under runs/ match none of these.
        Sid    = "ReadTheSourcesSessions"
        Effect = "Allow"
        Action = ["s3:GetObject"]
        Resource = [
          "${local.source_runs}/*/stop.json",
          "${local.source_runs}/*/halt.json",
          "${local.source_runs}/*/plan.json",
          "${local.source_runs}/*/result.json",
          "${local.source_runs}/*/monitoring/replay/replay.json",
        ]
      },
      {
        # Step 1: the source's pin, which names the digest the job judges while no registered
        # sample is open. Step 11: the source's confinement floor. Steps 2, 4, 8 and 10: the
        # source's deploy record, which names the
        # commit the attestation is checked against, and its block records.
        Sid    = "ReadTheSourcesPinAndDeployAndBlockRecords"
        Effect = "Allow"
        Action = ["s3:GetObject"]
        Resource = [
          "${local.source_bucket}/release/pin.json",
          "${local.source_bucket}/release/floor.json",
          "${local.source_bucket}/release/deploys/*",
          "${local.source_bucket}/release/blocked/*",
        ]
      },
      {
        # Steps 2, 8, 10 and 12: whether the release was promoted already, its block
        # records, and the promotion record a re-run reads back. Step 11: the confinement
        # floor.
        Sid    = "ReadThePinAndThePromotionAndBlockRecords"
        Effect = "Allow"
        Action = ["s3:GetObject"]
        Resource = [
          "${local.bucket}/release/pin.json",
          "${local.bucket}/release/floor.json",
          "${local.bucket}/release/promotions/*",
          "${local.bucket}/release/blocked/*",
        ]
      },
      {
        # Step 9: whether the environment is clear. The journal's clears, the caps and the
        # release blobs the release test reads where a clear names a halt, the loss stop,
        # the kill switch and the account's lease. The halts and the overrides are only
        # listed, so no read of either is granted.
        Sid    = "ReadWhetherTheAccountIsClear"
        Effect = "Allow"
        Action = ["s3:GetObject"]
        Resource = [
          "${local.bucket}/journal/${local.account}/*",
          "${local.bucket}/accounts/${local.account}/caps.json",
          "${local.bucket}/accounts/${local.account}/releases/*",
          "${local.bucket}/accounts/${local.account}/stop.json",
          "${local.bucket}/accounts/${local.account}/switch.json",
          "${local.bucket}/leases/accounts/${local.account}.json",
        ]
      },
      {
        # Steps 12 and 13: create the promotion record, then write the pin.
        Sid    = "CreateAPromotionRecordAndPutThePin"
        Effect = "Allow"
        Action = ["s3:PutObject"]
        Resource = [
          "${local.bucket}/release/promotions/*",
          "${local.bucket}/release/pin.json",
        ]
      },
      {
        # A promotion record is created once and never written over.
        Sid       = "RefuseRewritingAPromotionRecord"
        Effect    = "Deny"
        Action    = ["s3:PutObject"]
        Resource  = ["${local.bucket}/release/promotions/*"]
        Condition = { Null = { "s3:if-none-match" = "true" } }
      },
      {
        # Every run reports to the promotion check.
        Sid       = "ReportToThePromotionCheck"
        Effect    = "Allow"
        Action    = ["cloudwatch:PutMetricData"]
        Resource  = ["*"]
        Condition = { StringEquals = { "cloudwatch:namespace" = local.promotion_namespace } }
      },
      local.refuse_passing,
      local.refuse_vm_changes,
    ], local.refusals)
  })
}

# -- the promotion check ------------------------------------------------------------

# It fires once no report lands for the bound, the longest gap two reporting nights allow between
# slot times, so no night that reported pages. The job has slots every night from 23:00 to 12:45
# UTC, and each run that fires outside paper's session hours reports. So only a night whose every
# slot sent none can leave the gap, and one does only where its neighbours' reports sit far enough
# from it: a dropped night between a last slot at 12:45 and a first at 23:00 the next day leaves
# 34 hours 15 minutes, and pages nothing. The alarm reads Ran in hourly periods, fills an hour
# with no reading with 0, and fires once every hour of the bound reads 0. Without the fill,
# CloudWatch judges by the newest real readings it fetches beyond the bound and ignores the
# missing-data setting, which held a single 24-hour period OK through two days with no report
# (#807).
resource "aws_cloudwatch_metric_alarm" "promotion_silent" {
  count = local.promotes

  alarm_name          = "${local.promotion_name}-silent"
  alarm_description   = join("\n", local.promotion_pages.silent.lines)
  evaluation_periods  = local.promotion_bound_hours
  datapoints_to_alarm = local.promotion_bound_hours
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]

  metric_query {
    id          = "ran"
    expression  = "FILL(m1, 0)"
    label       = "Runs that reported in the hour, 0 where none did"
    return_data = true
  }

  metric_query {
    id = "m1"
    metric {
      namespace   = local.promotion_namespace
      metric_name = "Ran"
      stat        = "Sum"
      period      = 3600
    }
  }
}

# A refusal in any of the latest ten hours fires its reason's alarm, and ten quiet hours
# return it to OK. So a refusal that repeats all night pages once that night. The day
# between nights is only a little over ten hours, and a late last run can fill it, so a
# refusal that repeats the next night may not page again. The runbook says so.
resource "aws_cloudwatch_metric_alarm" "promotion_refused" {
  for_each = local.promotes == 1 ? local.promotion_reasons : {}

  alarm_name          = "${local.promotion_name}-${each.key}"
  alarm_description   = join("\n", local.promotion_pages[each.key].lines)
  namespace           = local.promotion_namespace
  metric_name         = "Refused"
  dimensions          = { Reason = each.key }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 10
  datapoints_to_alarm = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
}

resource "aws_cloudwatch_event_rule" "promotion" {
  for_each = local.promotes == 1 ? local.promotion_pages : {}

  name        = "${local.promotion_name}-${each.key}"
  description = "Carries ${local.promotion_name}-${each.key}'s change to ALARM to the push topic."
  event_pattern = jsonencode({
    source        = ["aws.cloudwatch"]
    "detail-type" = ["CloudWatch Alarm State Change"]
    resources     = ["arn:aws:cloudwatch:us-east-1:${local.account_id}:alarm:${local.promotion_name}-${each.key}"]
    detail        = { state = { value = ["ALARM"] } }
  })
}

# The route's role takes the session-ready route's boundary, which allows only the push
# destination.
resource "aws_iam_role" "promotion_route" {
  count = local.promotes

  name                 = "${local.promotion_name}-route"
  permissions_boundary = aws_iam_policy.route_boundary.arn
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = local.account_id }
        ArnEquals    = { "aws:SourceArn" = local.promotion_rule_arns }
      }
    }]
  })
}

resource "aws_iam_role_policy" "promotion_route" {
  count = local.promotes

  name = "invoke-push"
  role = aws_iam_role.promotion_route[0].name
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
resource "aws_sqs_queue" "promotion_dead_letter" {
  count = local.promotes

  name                      = "${local.promotion_name}-dead"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue_policy" "promotion_dead_letter" {
  count = local.promotes

  queue_url = aws_sqs_queue.promotion_dead_letter[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sqs:SendMessage"
      Resource  = aws_sqs_queue.promotion_dead_letter[0].arn
      Condition = { ArnEquals = { "aws:SourceArn" = local.promotion_rule_arns } }
    }]
  })
}

resource "aws_cloudwatch_event_target" "promotion" {
  for_each = local.promotes == 1 ? local.promotion_pages : {}

  rule     = aws_cloudwatch_event_rule.promotion[each.key].name
  arn      = var.push_destination_arn
  role_arn = aws_iam_role.promotion_route[0].arn

  input_transformer {
    input_paths = {
      time   = "$.time"
      reason = "$.detail.state.reason"
    }
    # EventBridge fills a placeholder only where <name> stands as written, and jsonencode
    # writes < and > as < and >, so those two are put back.
    input_template = replace(replace(jsonencode(join("\n", concat(each.value.lines, ["At <time>: <reason>"]))), "\\u003c", "<"), "\\u003e", ">")
  }

  http_target {
    header_parameters = {
      Title    = "${local.environment}: promotion check"
      Priority = "high"
    }
  }

  dead_letter_config {
    arn = aws_sqs_queue.promotion_dead_letter[0].arn
  }

  retry_policy {
    maximum_event_age_in_seconds = 3600
    maximum_retry_attempts       = 10
  }
}
