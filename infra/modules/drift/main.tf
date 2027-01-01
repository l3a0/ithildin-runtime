# The drift check's part of an environment's account: the plan credential it runs as, the log
# group its report goes to, and the two alarms that page the owner. infra/modules/bootstrap
# calls this for shadow and paper, and infra/test/bootstrap for test, so the owner applies it
# with the rest of each bootstrap, from the laptop. .github/workflows/drift.yml runs the
# check, and infra/ci/drift.py does its steps. docs/architecture/07-deployment.md's
# "Which credentials each runtime account holds" and "How the drift check runs" say why.
#
# 1. The role, ithildin-<environment>-drift, trusts drift.yml on main in the GitHub
#    environment <environment>-drift alone. It is the account's plan credential: it reads
#    what a plan of each of the environment's roots compares, listed one by one, and holds
#    neither ReadOnlyAccess nor any ssm:Get* but the restart switches', because either would
#    let it read the environment's secrets. A restart switch is a String of on or off. It reads every state key the environment's state bucket holds,
#    and whether a lock file sits beside one, and writes neither. It reads the data bucket's
#    settings and no object in it. Its two writes are its own report and the metrics its
#    alarms read.
# 2. The log group, /ithildin/<environment>/drift, holds one stream per run, and each stream
#    ends after report_days, so the report is diagnostic output with an end date. A later
#    run rebuilds it.
# 3. The alarms. One fires when no run reported that it compared every root within the
#    bound infra/drift.json names, and a missing report counts as none. The other fires
#    when a run found a difference outside an apply. Each emails through the account's alarm
#    topic, and, where the environment has a push destination, pushes through it by one
#    EventBridge rule each, as infra/modules/bootstrap/promotion.tf does.

terraform {
  required_version = "~> 1.13"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

locals {
  environment = var.environment
  account_id  = var.account_id

  # The schedule and the bound are written once, in infra/drift.json. The drift workflow's cron
  # and tests/test_drift.py read the same file, so the alarm and the schedule cannot disagree.
  # tests/drift.tftest.hcl holds the silent alarm's count of hourly periods to the bound and pins
  # the settings it names, and tests/test_drift.py pins the bound itself. Only the drill for a
  # missing result shows when CloudWatch really pages, so after a change to the bound or to the
  # silent alarm is applied to each account, run its drift part again and post the times on #643,
  # as docs/halts-and-drills.md's row "A scheduled check's result is missing past its bound" says.
  timing       = jsondecode(file("${path.module}/../../drift.json"))
  bound_second = local.timing.bound_hours * 3600

  # The repository's subject template, as infra/modules/bootstrap/roles.tf and
  # infra/test/bootstrap/roles.tf write it. tests/test_drift.py holds the three equal.
  github_subject_prefix = "repo:l3a0@5200900/ithildin-runtime@1437672674"
  workflows             = "l3a0/ithildin-runtime/.github/workflows"
  subject               = "${local.github_subject_prefix}:environment:${local.environment}-drift:job_workflow_ref:${local.workflows}/drift.yml@refs/heads/main"
  oidc_provider_arn     = "arn:aws:iam::${local.account_id}:oidc-provider/token.actions.githubusercontent.com"

  name      = "ithildin-${local.environment}-drift"
  log_group = "/ithildin/${local.environment}/drift"
  namespace = "Ithildin/Drift"

  state_bucket = "arn:aws:s3:::${var.state_bucket}"
  data_bucket  = "arn:aws:s3:::${var.data_bucket}"

  # Every name the environment's own resources start with, as the bootstrap module, the
  # routes and the session-ready check name them.
  prefix = "ithildin-${local.environment}"
  region = "arn:aws:%s:us-east-1:${local.account_id}"

  # Each log group the bootstrap holds: the report's own, and those its caller makes.
  log_groups = concat([local.log_group], var.log_groups)

  # The one parameter path whose values the check reads: each container's restart switch.
  restart_switches = "${format(local.region, "ssm")}:parameter/ithildin/${local.environment}/restart/*"

  first   = "Read first: the CloudWatch log group ${local.log_group}, in this account, which holds a stream for each run naming each root the run read, each changed resource's address and the names of its changed attributes, any VM group or VM off the launch template version the code makes, any lock older than three hours, and any No result line with any lines under it"
  runbook = "Runbook: docs/halts-and-drills.md, A drift check found a difference"
  pages = {
    silent = {
      lines = [
        "${local.environment}: the drift check reported no complete run for ${local.timing.bound_hours} hours. A failed ${local.environment} job reports none, and a schedule that is off or not running starts none.",
        "Run first: gh api repos/l3a0/ithildin-runtime/actions/workflows/drift.yml --jq .state, then gh run list --repo l3a0/ithildin-runtime --workflow drift.yml --limit 5. The runbook row's link says what each answer calls for. ${local.first}.",
        "Runbook: docs/halts-and-drills.md, A scheduled check's result is missing past its bound",
      ]
    }
    found = {
      lines = [
        "${local.environment}: the drift check found a difference between infra/ and what the account holds, outside an apply of the root it sits in.",
        "${local.first}. Read it from an hour before this page.",
        local.runbook,
      ]
    }
  }
  alarm_arns = [for page in keys(local.pages) : "arn:aws:cloudwatch:us-east-1:${local.account_id}:alarm:${local.name}-${page}"]
  rule_arns  = [for page in keys(local.pages) : "arn:aws:events:us-east-1:${local.account_id}:rule/${local.name}-${page}"]
  pushes     = var.push_destination_arn == null ? {} : local.pages

  # The S3 reads a plan of a bucket and its settings makes, which the state bucket's and
  # the data bucket's resources need. Each names a bucket, never an object.
  bucket_reads = [
    "s3:ListBucket",
    "s3:GetBucketLocation",
    "s3:GetBucketAcl",
    "s3:GetBucketCORS",
    "s3:GetBucketWebsite",
    "s3:GetBucketVersioning",
    "s3:GetAccelerateConfiguration",
    "s3:GetBucketRequestPayment",
    "s3:GetBucketLogging",
    "s3:GetLifecycleConfiguration",
    "s3:GetReplicationConfiguration",
    "s3:GetEncryptionConfiguration",
    "s3:GetBucketObjectLockConfiguration",
    "s3:GetBucketTagging",
    "s3:GetBucketPolicy",
    "s3:GetBucketOwnershipControls",
    "s3:GetBucketPublicAccessBlock",
    "s3:GetBucketNotification",
  ]

  policy = {
    Version = "2012-10-17"
    Statement = concat([
      {
        # Every root's state, and whether an apply holds its lock. A missing lock file
        # answers 404 only to a principal that may list the bucket.
        Sid      = "ReadEveryRootsStateAndWhetherItIsLocked"
        Effect   = "Allow"
        Action   = ["s3:GetObject"]
        Resource = flatten([for k in var.state_keys : ["${local.state_bucket}/${k}", "${local.state_bucket}/${k}.tflock"]])
      },
      {
        Sid      = "ReadTheStateAndDataBucketsSettings"
        Effect   = "Allow"
        Action   = local.bucket_reads
        Resource = [local.state_bucket, local.data_bucket]
      },
      {
        # The environment's roles, their inline and managed policies, its instance profiles,
        # the service-linked roles and GitHub's OIDC provider, which every bootstrap holds.
        # Every role, policy and profile infra/ declares is named ithildin-<environment>-…,
        # so a role made by hand, OrganizationAccountAccessRole among them, stays unread.
        Sid    = "ReadTheAccountsRolesAndPolicies"
        Effect = "Allow"
        Action = [
          "iam:GetRole",
          "iam:GetRolePolicy",
          "iam:ListRolePolicies",
          "iam:ListAttachedRolePolicies",
          "iam:ListRoleTags",
          "iam:ListInstanceProfilesForRole",
          "iam:GetPolicy",
          "iam:GetPolicyVersion",
          "iam:ListPolicyVersions",
          "iam:ListPolicyTags",
          "iam:GetInstanceProfile",
          "iam:ListInstanceProfileTags",
          "iam:GetOpenIDConnectProvider",
          "iam:ListOpenIDConnectProviderTags",
        ]
        Resource = [
          "arn:aws:iam::${local.account_id}:role/${local.prefix}-*",
          "arn:aws:iam::${local.account_id}:role/aws-service-role/*",
          "arn:aws:iam::${local.account_id}:policy/${local.prefix}-*",
          "arn:aws:iam::${local.account_id}:instance-profile/${local.prefix}-*",
          local.oidc_provider_arn,
        ]
      },
      {
        Sid      = "ReadTheAlarmTopic"
        Effect   = "Allow"
        Action   = ["sns:GetTopicAttributes", "sns:ListTagsForResource", "sns:GetDataProtectionPolicy"]
        Resource = ["${format(local.region, "sns")}:${local.prefix}-*"]
      },
      {
        Sid      = "ReadTheBudget"
        Effect   = "Allow"
        Action   = ["budgets:ViewBudget", "budgets:ListTagsForResource"]
        Resource = ["arn:aws:budgets::${local.account_id}:budget/${local.prefix}-*"]
      },
      {
        Sid      = "ReadTheAlarms"
        Effect   = "Allow"
        Action   = ["cloudwatch:DescribeAlarms", "cloudwatch:ListTagsForResource"]
        Resource = ["${format(local.region, "cloudwatch")}:alarm:${local.prefix}-*"]
      },
      {
        Sid      = "ReadTheRules"
        Effect   = "Allow"
        Action   = ["events:DescribeRule", "events:ListTargetsByRule", "events:ListTagsForResource"]
        Resource = ["${format(local.region, "events")}:rule/${local.prefix}-*"]
      },
      {
        Sid      = "ReadTheQueues"
        Effect   = "Allow"
        Action   = ["sqs:GetQueueAttributes", "sqs:GetQueueUrl", "sqs:ListQueueTags", "sqs:ListDeadLetterSourceQueues"]
        Resource = ["${format(local.region, "sqs")}:${local.prefix}-*"]
      },
      {
        Sid    = "ReadTheSessionReadySchedule"
        Effect = "Allow"
        Action = ["scheduler:GetScheduleGroup", "scheduler:GetSchedule", "scheduler:ListTagsForResource"]
        Resource = [
          "${format(local.region, "scheduler")}:schedule-group/${local.prefix}-*",
          "${format(local.region, "scheduler")}:schedule/${local.prefix}-*/*",
        ]
      },
      {
        # Listing log groups takes every group, and reading tags takes the bootstrap's alone.
        Sid      = "ListTheLogGroups"
        Effect   = "Allow"
        Action   = ["logs:DescribeLogGroups"]
        Resource = ["${format(local.region, "logs")}:log-group:*"]
      },
      {
        # The Sid predates the caller's groups. Renaming it would change test's policy too,
        # which holds the report's group alone, and leave test to apply for no new grant.
        Sid      = "ReadItsLogGroup"
        Effect   = "Allow"
        Action   = ["logs:ListTagsForResource"]
        Resource = flatten([for g in local.log_groups : ["${format(local.region, "logs")}:log-group:${g}", "${format(local.region, "logs")}:log-group:${g}:*"]])
      },
      {
        # Reads EC2 and Auto Scaling give no narrower resource for: the VM's network, its
        # launch template and its versions, the images it may boot, the instance types and
        # the group with its instances, hook, scheduled actions and refreshes.
        Sid    = "ReadTheVMsNetworkTemplateImagesAndGroup"
        Effect = "Allow"
        Action = [
          "ec2:DescribeVpcs",
          "ec2:DescribeVpcAttribute",
          "ec2:DescribeSubnets",
          "ec2:DescribeInternetGateways",
          "ec2:DescribeRouteTables",
          "ec2:DescribeNetworkAcls",
          "ec2:DescribeNetworkInterfaces",
          "ec2:DescribeSecurityGroups",
          "ec2:DescribeSecurityGroupRules",
          "ec2:DescribeVpcEndpoints",
          "ec2:DescribePrefixLists",
          "ec2:DescribeLaunchTemplates",
          "ec2:DescribeLaunchTemplateVersions",
          "ec2:DescribeImages",
          "ec2:DescribeInstanceTypes",
          "ec2:DescribeInstanceTypeOfferings",
          "ec2:DescribeTags",
          "autoscaling:DescribeAutoScalingGroups",
          "autoscaling:DescribeLifecycleHooks",
          "autoscaling:DescribeInstanceRefreshes",
          "autoscaling:DescribeScalingActivities",
          "autoscaling:DescribeScheduledActions",
          "autoscaling:DescribeTags",
          "autoscaling:DescribeWarmPool",
          "autoscaling:DescribeTrafficSources",
          "autoscaling:DescribeLoadBalancers",
          "autoscaling:DescribeLoadBalancerTargetGroups",
        ]
        Resource = ["*"]
      },
      {
        # EC2 Image Builder's records of the VM's image, under the VM's name alone, and the
        # AWS workflow its build names.
        Sid    = "ReadTheVMsImageRecords"
        Effect = "Allow"
        Action = [
          "imagebuilder:GetComponent",
          "imagebuilder:GetImageRecipe",
          "imagebuilder:GetDistributionConfiguration",
          "imagebuilder:GetInfrastructureConfiguration",
          "imagebuilder:GetImage",
          "imagebuilder:GetWorkflow",
          "imagebuilder:ListTagsForResource",
        ]
        Resource = [
          "${format(local.region, "imagebuilder")}:*/${local.prefix}-vm*",
          "arn:aws:imagebuilder:us-east-1:aws:workflow/*",
        ]
      },
      {
        # The restart switches infra/modules/bootstrap/restart.tf declares. DescribeParameters
        # takes no resource, so it names every parameter's name and description in the
        # account, and never a value.
        Sid      = "ReadTheRestartSwitches"
        Effect   = "Allow"
        Action   = ["ssm:GetParameter", "ssm:ListTagsForResource"]
        Resource = [local.restart_switches]
      },
      {
        Sid      = "ListTheParameters"
        Effect   = "Allow"
        Action   = ["ssm:DescribeParameters"]
        Resource = ["*"]
      },
      {
        # Its report: one new stream a run, appended to and never read back.
        Sid      = "WriteItsOwnReport"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = ["${format(local.region, "logs")}:log-group:${local.log_group}:log-stream:*"]
      },
      {
        Sid       = "ReportToTheDriftCheck"
        Effect    = "Allow"
        Action    = ["cloudwatch:PutMetricData"]
        Resource  = ["*"]
        Condition = { StringEquals = { "cloudwatch:namespace" = local.namespace } }
      },
      {
        # A plan that takes a lock writes a lock file beside the state, and an apply waiting
        # on it fails. So the check plans with -lock=false, and this refuses it everything
        # on the state bucket and its objects but the reads above, whatever a later grant
        # says: no write of state, a lock, a version, a lifecycle rule or the policy.
        Sid       = "RefuseWritingStateOrALock"
        Effect    = "Deny"
        NotAction = concat(["s3:GetObject"], local.bucket_reads)
        Resource  = [local.state_bucket, "${local.state_bucket}/*"]
      },
      {
        # The data bucket's settings are read above. Its objects, the journal and every
        # run's records among them, are never read or written.
        Sid      = "RefuseTheDataBucketsObjects"
        Effect   = "Deny"
        Action   = ["s3:*"]
        Resource = ["${local.data_bucket}/*"]
      },
      {
        # No parameter value, the broker key's or a ping address's, reaches the check. The one
        # exception is each container's restart switch, a String of on or off that the
        # bootstrap declares, so a plan of the bootstrap can read what it compares.
        Sid         = "RefuseEveryParameterRead"
        Effect      = "Deny"
        Action      = ["ssm:Get*"]
        NotResource = [local.restart_switches]
      },
    ], var.refusals)
  }
}

resource "aws_iam_role" "drift" {
  name = local.name

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = local.oidc_provider_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub" = local.subject
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "drift" {
  name   = "check-${local.environment}-for-drift"
  role   = aws_iam_role.drift.name
  policy = jsonencode(local.policy)
}

# Its one inline policy, and no managed policy, so ReadOnlyAccess attached by hand is undone
# by the next apply and found by the check itself until then.
resource "aws_iam_role_policies_exclusive" "drift" {
  role_name    = aws_iam_role.drift.name
  policy_names = [aws_iam_role_policy.drift.name]
}

resource "aws_iam_role_policy_attachments_exclusive" "drift" {
  role_name   = aws_iam_role.drift.name
  policy_arns = []
}

# -- the report -----------------------------------------------------------------------

resource "aws_cloudwatch_log_group" "report" {
  name              = local.log_group
  retention_in_days = var.report_days
}

# -- the alarms -----------------------------------------------------------------------

# No complete run within the bound fires it, so a run that stops before it compared every root
# pages here. The alarm reads Ran in hourly periods, fills an hour with no reading with 0, and
# fires once every hour of the bound reads 0. CloudWatch fetches more periods than an alarm
# asks for and, where enough of them hold real readings, judges by those and ignores the
# missing-data setting, which held a single 24-hour period OK through 48 hours with no run
# (#807). With the fill no hour is missing, so it judges exactly the bound ending now, and the
# last Ran leaves that window one bound after it lands. Once a change to this alarm or the
# bound is applied to each account, run the drift part of docs/halts-and-drills.md's row "A
# scheduled check's result is missing past its bound" again and post its times on #643.
resource "aws_cloudwatch_metric_alarm" "silent" {
  alarm_name          = "${local.name}-silent"
  alarm_description   = join("\n", local.pages.silent.lines)
  evaluation_periods  = local.timing.bound_hours
  datapoints_to_alarm = local.timing.bound_hours
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  actions_enabled     = true
  alarm_actions       = [var.alarm_topic_arn]

  metric_query {
    id          = "ran"
    expression  = "FILL(m1, 0)"
    label       = "Complete runs in the hour, 0 where none reported"
    return_data = true
  }

  metric_query {
    id = "m1"
    metric {
      namespace   = local.namespace
      metric_name = "Ran"
      stat        = "Sum"
      period      = 3600
    }
  }
}

# A difference in any of the latest six hours fires it, and it returns to OK up to seven hours
# after the last report that names one,
# so a difference every run sees pages once rather than every fifteen minutes.
resource "aws_cloudwatch_metric_alarm" "found" {
  alarm_name          = "${local.name}-found"
  alarm_description   = join("\n", local.pages.found.lines)
  namespace           = local.namespace
  metric_name         = "Differences"
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 6
  datapoints_to_alarm = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  actions_enabled     = true
  alarm_actions       = [var.alarm_topic_arn]
}

resource "aws_cloudwatch_event_rule" "page" {
  for_each = local.pushes

  name        = "${local.name}-${each.key}"
  description = "Carries ${local.name}-${each.key}'s change to ALARM to the push topic."
  event_pattern = jsonencode({
    source        = ["aws.cloudwatch"]
    "detail-type" = ["CloudWatch Alarm State Change"]
    resources     = ["arn:aws:cloudwatch:us-east-1:${local.account_id}:alarm:${local.name}-${each.key}"]
    detail        = { state = { value = ["ALARM"] } }
  })
}

# The route's role takes the session-ready route's boundary, which allows only the push
# destination.
resource "aws_iam_role" "route" {
  count = var.push_destination_arn == null ? 0 : 1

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

  lifecycle {
    precondition {
      condition     = var.route_boundary_arn != null
      error_message = "push_destination_arn needs route_boundary_arn beside it."
    }
  }
}

resource "aws_iam_role_policy" "route" {
  count = var.push_destination_arn == null ? 0 : 1

  name = "invoke-push"
  role = aws_iam_role.route[0].name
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

# A push the destination refuses lands here.
resource "aws_sqs_queue" "dead_letter" {
  count = var.push_destination_arn == null ? 0 : 1

  name                      = "${local.name}-dead"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue_policy" "dead_letter" {
  count = var.push_destination_arn == null ? 0 : 1

  queue_url = aws_sqs_queue.dead_letter[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sqs:SendMessage"
      Resource  = aws_sqs_queue.dead_letter[0].arn
      Condition = { ArnEquals = { "aws:SourceArn" = local.rule_arns } }
    }]
  })
}

resource "aws_cloudwatch_event_target" "page" {
  for_each = local.pushes

  rule     = aws_cloudwatch_event_rule.page[each.key].name
  arn      = var.push_destination_arn
  role_arn = aws_iam_role.route[0].arn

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
      Title    = "${local.environment}: drift check"
      Priority = "high"
    }
  }

  dead_letter_config {
    arn = aws_sqs_queue.dead_letter[0].arn
  }

  retry_policy {
    maximum_event_age_in_seconds = 3600
    maximum_retry_attempts       = 10
  }
}
