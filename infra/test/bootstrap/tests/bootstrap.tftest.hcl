# Plan-mode checks on the bootstrap's roles, against literals. Every run plans, because
# test cleanup cannot destroy a prevent_destroy resource.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "000000000000"
    }
  }

  # The topic policy's ARN must look like an ARN, and the mock's random string does not.
  mock_resource "aws_sns_topic" {
    defaults = {
      arn = "arn:aws:sns:us-east-1:000000000000:ithildin-test-alarms"
    }
  }
}

variables {
  state_bucket   = "example-state"
  adopt_existing = false
}

run "each_trust_names_one_workflow_file_on_main" {
  command = plan

  assert {
    condition = jsondecode(aws_iam_role.test.assume_role_policy).Statement == [{
      Effect    = "Allow"
      Principal = { Federated = "arn:aws:iam::000000000000:oidc-provider/token.actions.githubusercontent.com" }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub" = "repo:l3a0@5200900/ithildin-runtime@1437672674:ref:refs/heads/main:job_workflow_ref:l3a0/ithildin-runtime/.github/workflows/publish.yml@refs/heads/main"
        }
      }
    }]
    error_message = "The test role's trust is not exactly publish.yml on main."
  }

  assert {
    condition = jsondecode(aws_iam_role.apply.assume_role_policy).Statement == [{
      Effect    = "Allow"
      Principal = { Federated = "arn:aws:iam::000000000000:oidc-provider/token.actions.githubusercontent.com" }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub" = "repo:l3a0@5200900/ithildin-runtime@1437672674:environment:test:job_workflow_ref:l3a0/ithildin-runtime/.github/workflows/infra.yml@refs/heads/main"
        }
      }
    }]
    error_message = "The apply role's trust is not exactly infra.yml in the test environment on main."
  }

  assert {
    condition     = aws_iam_role.test.max_session_duration == 3600
    error_message = "The test role's sessions do not last one hour."
  }

  assert {
    condition     = aws_iam_openid_connect_provider.github.url == "https://token.actions.githubusercontent.com" && aws_iam_openid_connect_provider.github.client_id_list == toset(["sts.amazonaws.com"])
    error_message = "The OIDC provider is not GitHub's, with the sts audience alone."
  }
}

run "the_state_bucket_keeps_every_version" {
  command = plan

  assert {
    condition     = aws_s3_bucket.state.bucket == "example-state" && aws_s3_bucket_versioning.state.versioning_configuration[0].status == "Enabled"
    error_message = "The state bucket is not versioned."
  }
}

run "the_test_role_holds_exactly_the_tables_grants" {
  command = plan

  assert {
    condition = jsondecode(aws_iam_role_policy.test.policy).Statement == [
      {
        Sid      = "CreateAndReadARunsKeys"
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:PutObjectRetention", "s3:GetObject"]
        Resource = ["arn:aws:s3:::ithildin-runtime-test/runs/ci/*", "arn:aws:s3:::ithildin-runtime-test/leases/plans/ci/*"]
      },
      {
        Sid      = "ListTheTestBucket"
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = ["arn:aws:s3:::ithildin-runtime-test"]
      },
      {
        Sid      = "ReadTheTestQueues"
        Effect   = "Allow"
        Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueUrl", "sqs:GetQueueAttributes", "sqs:PurgeQueue"]
        Resource = ["arn:aws:sqs:us-east-1:000000000000:ithildin-test-*"]
      },
      {
        Sid      = "RefuseTheBrokerKey"
        Effect   = "Deny"
        Action   = ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParameterHistory"]
        Resource = ["arn:aws:ssm:us-east-1:000000000000:parameter/ithildin/*/broker/*"]
      },
      {
        Sid      = "RefuseEveryOtherService"
        Effect   = "Deny"
        Action   = ["ssm:*", "ec2:*", "iam:*", "events:*", "kms:*", "sts:AssumeRole"]
        Resource = ["*"]
      },
      {
        Sid      = "RefuseDeletesAndBucketSettings"
        Effect   = "Deny"
        Action   = ["s3:DeleteObject", "s3:DeleteObjectVersion", "s3:BypassGovernanceRetention", "s3:PutBucket*", "s3:PutLifecycleConfiguration"]
        Resource = ["*"]
      },
    ]
    error_message = "The test role's policy is not exactly the grants and refusals #78's table gives."
  }
}

run "the_apply_role_holds_exactly_its_listed_grants" {
  command = plan

  # Written out in full, so a widened action, a wider resource, a dropped refusal of the
  # broker key or a new statement fails here.
  assert {
    condition = jsondecode(aws_iam_role_policy.apply.policy).Statement == [
      {
        Sid      = "ListTheStateBucket"
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = ["arn:aws:s3:::example-state"]
      },
      {
        Sid    = "ReadAndWriteInfraTestsStateAndLock"
        Effect = "Allow"
        Action = ["s3:GetObject", "s3:PutObject"]
        Resource = [
          "arn:aws:s3:::example-state/test/terraform.tfstate",
          "arn:aws:s3:::example-state/test/terraform.tfstate.tflock",
        ]
      },
      {
        Sid      = "ReleaseTheLock"
        Effect   = "Allow"
        Action   = ["s3:DeleteObject"]
        Resource = ["arn:aws:s3:::example-state/test/terraform.tfstate.tflock"]
      },
      {
        Sid    = "ManageTheTestBucket"
        Effect = "Allow"
        Action = [
          "s3:CreateBucket",
          "s3:Get*",
          "s3:List*",
          "s3:PutBucketPolicy",
          "s3:DeleteBucketPolicy",
          "s3:PutBucketVersioning",
          "s3:PutBucketObjectLockConfiguration",
          "s3:PutEncryptionConfiguration",
          "s3:PutBucketPublicAccessBlock",
          "s3:PutBucketOwnershipControls",
          "s3:PutBucketNotification",
          "s3:PutLifecycleConfiguration",
        ]
        Resource = ["arn:aws:s3:::ithildin-runtime-test"]
      },
      {
        Sid    = "ManageTheTestQueues"
        Effect = "Allow"
        Action = [
          "sqs:CreateQueue",
          "sqs:DeleteQueue",
          "sqs:SetQueueAttributes",
          "sqs:GetQueueAttributes",
          "sqs:GetQueueUrl",
          "sqs:ListQueueTags",
          "sqs:ListDeadLetterSourceQueues",
        ]
        Resource = ["arn:aws:sqs:us-east-1:000000000000:ithildin-test-*"]
      },
      {
        Sid    = "ManageTheTestRules"
        Effect = "Allow"
        Action = [
          "events:PutRule",
          "events:DeleteRule",
          "events:DescribeRule",
          "events:EnableRule",
          "events:DisableRule",
          "events:PutTargets",
          "events:RemoveTargets",
          "events:ListTargetsByRule",
          "events:ListTagsForResource",
        ]
        Resource = ["arn:aws:events:us-east-1:000000000000:rule/ithildin-test-*"]
      },
      {
        Sid      = "RefuseTheBrokerKey"
        Effect   = "Deny"
        Action   = ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParameterHistory"]
        Resource = ["arn:aws:ssm:us-east-1:000000000000:parameter/ithildin/*/broker/*"]
      },
    ]
    error_message = "The apply role's policy is not exactly its listed reads and writes on the state key, the test bucket's settings, the test queues and rules, and the refusal of the broker key."
  }

  assert {
    condition = alltrue([
      for s in jsondecode(aws_iam_role_policy.apply.policy).Statement :
      alltrue([for a in s.Action : !startswith(a, "iam:") && !startswith(a, "ssm:") && a != "*"]) if s.Effect == "Allow"
    ])
    error_message = "The apply role allows an IAM action, an SSM action or every action."
  }
}

run "the_budget_alarm_is_five_dollars_a_month_to_its_topic" {
  command = plan

  assert {
    condition     = aws_budgets_budget.monthly.limit_amount == "5" && aws_budgets_budget.monthly.limit_unit == "USD" && aws_budgets_budget.monthly.time_unit == "MONTHLY" && aws_budgets_budget.monthly.budget_type == "COST"
    error_message = "The budget alarm is not 5 US dollars of cost a month."
  }

  assert {
    condition     = aws_budgets_budget.monthly.cost_types[0].include_credit == false
    error_message = "The budget subtracts AWS credits, so credits can hold its spend at zero and the alarm never fires."
  }

  assert {
    condition = jsonencode([for n in aws_budgets_budget.monthly.notification : {
      comparison_operator = n.comparison_operator
      threshold           = n.threshold
      threshold_type      = n.threshold_type
      notification_type   = n.notification_type
      topics              = n.subscriber_sns_topic_arns
      emails              = n.subscriber_email_addresses
      }]) == jsonencode([{
      comparison_operator = "GREATER_THAN"
      threshold           = 100
      threshold_type      = "PERCENTAGE"
      notification_type   = "ACTUAL"
      topics              = ["arn:aws:sns:us-east-1:000000000000:ithildin-test-alarms"]
      emails              = null
    }])
    error_message = "The budget alarm does not notify its topic, and only its topic, when actual spend passes the whole budget."
  }

  assert {
    condition = jsondecode(aws_sns_topic_policy.alarms.policy).Statement == [{
      Sid       = "AdmitOnlyThisAccountsBudgets"
      Effect    = "Allow"
      Principal = { Service = "budgets.amazonaws.com" }
      Action    = "SNS:Publish"
      Resource  = aws_sns_topic.alarms.arn
      Condition = { StringEquals = { "aws:SourceAccount" = "000000000000" } }
      }, {
      Sid       = "AdmitTheDriftChecksAlarms"
      Effect    = "Allow"
      Principal = { Service = "cloudwatch.amazonaws.com" }
      Action    = "SNS:Publish"
      Resource  = aws_sns_topic.alarms.arn
      Condition = {
        StringEquals = { "aws:SourceAccount" = "000000000000" }
        ArnEquals    = { "aws:SourceArn" = [for page in ["found", "silent"] : "arn:aws:cloudwatch:us-east-1:000000000000:alarm:ithildin-test-drift-${page}"] }
      }
    }]
    error_message = "The alarm topic admits more than this account's budgets and the drift check's two alarms publishing to it."
  }

  assert {
    condition     = aws_sns_topic.alarms.name == "ithildin-test-alarms"
    error_message = "The test account's alarm topic is not named ithildin-test-alarms, the name the docs give."
  }

  assert {
    condition     = aws_sns_topic_policy.alarms.arn == "arn:aws:sns:us-east-1:000000000000:ithildin-test-alarms"
    error_message = "The alarm topic's policy is attached to another topic."
  }
}

# The drift check is test's read-only plan credential, and reads both of test's roots.
# infra/modules/drift/tests holds its trust, its alarms and its pages.
run "the_drift_check_reads_both_test_roots_and_alone_beside_the_owner_and_apply_role_touches_state" {
  command = plan

  assert {
    condition     = jsondecode(module.drift.policy) == jsondecode(file("${path.module}/tests/policies/drift.json"))
    error_message = "Test's drift role's policy differs from tests/policies/drift.json."
  }

  assert {
    condition = jsondecode(module.drift.policy).Statement[0].Resource == [
      "arn:aws:s3:::example-state/bootstrap/terraform.tfstate",
      "arn:aws:s3:::example-state/bootstrap/terraform.tfstate.tflock",
      "arn:aws:s3:::example-state/test/terraform.tfstate",
      "arn:aws:s3:::example-state/test/terraform.tfstate.tflock",
    ]
    error_message = "The drift role does not read exactly each test root's state and lock file."
  }

  assert {
    condition = jsondecode(aws_s3_bucket_policy.state.policy).Statement == [{
      Sid       = "RefuseEveryoneButThoseWhoPlanApplyOrCheck"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = ["arn:aws:s3:::example-state", "arn:aws:s3:::example-state/*"]
      Condition = { StringNotLike = { "aws:PrincipalArn" = [
        "arn:aws:iam::000000000000:role/OrganizationAccountAccessRole",
        "arn:aws:iam::000000000000:role/ithildin-test-apply",
        "arn:aws:iam::000000000000:role/ithildin-test-drift",
      ] } }
    }]
    error_message = "Test's state bucket admits someone other than the owner, the apply role and the drift role."
  }
}

# IAM refuses a role whose inline policies pass 10,240 characters, white space aside, and
# refuses it only at the owner's apply. So each policy is measured here with the longest
# bucket name S3 allows, 63 characters, since the state bucket's name is the variable whose
# length the owner chooses at the apply.
# https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_iam-quotas.html gives the
# limit and the rule on white space.
run "every_policy_fits_iams_size_limit_with_the_longest_bucket_name" {
  command = plan

  variables {
    state_bucket = "s123456789012345678901234567890123456789012345678901234567890ab"
  }

  assert {
    condition = alltrue([for p in [aws_iam_role_policy.apply.policy, aws_iam_role_policy.test.policy, module.drift.policy] :
      length(replace(p, "/\\s/", "")) <= 10240
    ])
    error_message = "A role's inline policy passes IAM's 10,240 characters."
  }
}
