# Plan-mode checks on the module as infra/shadow/bootstrap calls it, against literals. Every
# run plans, because test cleanup cannot destroy a prevent_destroy resource. paper.tftest.hcl
# checks the module as infra/paper/bootstrap calls it.
#
# Each role's policy is written out whole under tests/policies/shadow/, so a widened action, a
# wider resource, a dropped refusal or a new statement fails here. Read a change to one of
# those files against 07-deployment.md's "Rule 5: the runtime's credential does only what
# the rules need" and the code that calls the grant before updating it.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "000000000000"
    }
  }

  # The topic policy's ARN must look like an ARN, and the mock's random string does not.
  mock_resource "aws_sns_topic" {
    defaults = {
      arn = "arn:aws:sns:us-east-1:000000000000:ithildin-shadow-alarms"
    }
  }

  mock_resource "aws_iam_policy" {
    defaults = {
      arn = "arn:aws:iam::000000000000:policy/mock"
    }
  }
}

# Each ARN another resource names gets the value AWS would give it, so a condition naming the
# wrong boundary or a trust naming the wrong role fails the checks below.
override_resource {
  target = aws_iam_policy.schedule_boundary
  values = { arn = "arn:aws:iam::000000000000:policy/ithildin-shadow-session-ready-schedule-boundary" }
}

override_resource {
  target = aws_iam_policy.route_boundary
  values = { arn = "arn:aws:iam::000000000000:policy/ithildin-shadow-session-ready-route-boundary" }
}

override_resource {
  target = aws_iam_policy.apply_vm[0]
  values = { arn = "arn:aws:iam::000000000000:policy/ithildin-shadow-apply-vm" }
}

override_resource {
  target = aws_iam_role.vm
  values = { arn = "arn:aws:iam::000000000000:role/ithildin-shadow-vm" }
}

override_resource {
  target = module.drift.aws_iam_role.route[0]
  values = { arn = "arn:aws:iam::000000000000:role/ithildin-shadow-drift-route" }
}

override_resource {
  target = aws_iam_role.deploy_floor_route[0]
  values = { arn = "arn:aws:iam::000000000000:role/ithildin-shadow-deploy-floor-route" }
}

override_resource {
  target = aws_sqs_queue.deploy_floor_dead_letter[0]
  values = { arn = "arn:aws:sqs:us-east-1:000000000000:ithildin-shadow-deploy-floor-dead" }
}

override_resource {
  target = module.drift.aws_sqs_queue.dead_letter[0]
  values = { arn = "arn:aws:sqs:us-east-1:000000000000:ithildin-shadow-drift-dead" }
}

# infra/shadow/bootstrap's inputs, with example buckets.
variables {
  environment      = "shadow"
  account          = "shadow1"
  state_bucket     = "example-state"
  budget_limit     = "75"
  deploy_workflow  = "publish.yml"
  apply_changes_vm = true
  simulated_broker = true
  replay_reads     = true
  broker_key_read  = false
  lake_bucket      = "example-lake"

  push_destination_arn = "arn:aws:events:us-east-1:000000000000:api-destination/ithildin-shadow-push/11111111-2222-3333-4444-555555555555"
}

run "each_github_trust_names_the_shadow_environment_and_one_workflow_file_on_main" {
  command = plan

  assert {
    condition = jsondecode(aws_iam_role.apply.assume_role_policy).Statement == [{
      Effect    = "Allow"
      Principal = { Federated = "arn:aws:iam::000000000000:oidc-provider/token.actions.githubusercontent.com" }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub" = "repo:l3a0@5200900/ithildin-runtime@1437672674:environment:shadow:job_workflow_ref:l3a0/ithildin-runtime/.github/workflows/infra.yml@refs/heads/main"
        }
      }
    }]
    error_message = "The apply role's trust is not exactly infra.yml in the shadow environment on main."
  }

  assert {
    condition = jsondecode(aws_iam_role.deploy[0].assume_role_policy).Statement == [{
      Effect    = "Allow"
      Principal = { Federated = "arn:aws:iam::000000000000:oidc-provider/token.actions.githubusercontent.com" }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub" = "repo:l3a0@5200900/ithildin-runtime@1437672674:environment:shadow:job_workflow_ref:l3a0/ithildin-runtime/.github/workflows/publish.yml@refs/heads/main"
        }
      }
    }]
    error_message = "The deploy role's trust is not exactly publish.yml in the shadow environment on main."
  }

  assert {
    condition     = aws_iam_openid_connect_provider.github.url == "https://token.actions.githubusercontent.com" && aws_iam_openid_connect_provider.github.client_id_list == toset(["sts.amazonaws.com"])
    error_message = "The OIDC provider is not GitHub's, with the sts audience alone."
  }

  # Shadow's pin is the deploy job's alone, so nothing promotes into shadow.
  assert {
    condition = (
      length(aws_iam_role.promotion) == 0 && length(aws_iam_role_policy.promotion) == 0
      && length(aws_iam_role.promotion_route) == 0 && length(aws_cloudwatch_metric_alarm.promotion_silent) == 0
      && length(aws_cloudwatch_metric_alarm.promotion_refused) == 0 && length(aws_cloudwatch_event_rule.promotion) == 0
      && length(aws_sqs_queue.promotion_dead_letter) == 0
    )
    error_message = "Shadow has a promotion role or a promotion check."
  }
}

run "the_vm_role_is_ec2s_and_each_process_trusts_only_the_vm_role" {
  command = plan

  assert {
    condition = jsondecode(aws_iam_role.vm.assume_role_policy).Statement == [{
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:SourceAccount" = "000000000000" } }
    }]
    error_message = "The VM's role is not trusted by EC2 in this account alone."
  }

  assert {
    condition     = aws_iam_instance_profile.vm.role == "ithildin-shadow-vm" && aws_iam_instance_profile.vm.name == "ithildin-shadow-vm"
    error_message = "The VM's instance profile does not carry the VM's role."
  }

  # The image build's instance holds its own role, which EC2 in this account alone assumes.
  assert {
    condition = jsondecode(aws_iam_role.image.assume_role_policy).Statement == [{
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:SourceAccount" = "000000000000" } }
    }]
    error_message = "The image build's role is not trusted by EC2 in this account alone."
  }

  assert {
    condition     = aws_iam_instance_profile.image.role == "ithildin-shadow-image" && aws_iam_instance_profile.image.name == "ithildin-shadow-image"
    error_message = "The image build's instance profile does not carry the image build's role."
  }

  assert {
    condition     = jsonencode(sort(keys(aws_iam_role.process))) == jsonencode(["alpha", "cost", "data", "execution", "monitoring", "portfolio", "risk", "shipper", "supervisor"])
    error_message = "The processes with a role are not the supervisor, the seven workers and the log shipper."
  }

  assert {
    condition = alltrue([for k, r in aws_iam_role.process :
      r.name == "ithildin-shadow-${k}"
      && r.max_session_duration == 3600
      && jsondecode(r.assume_role_policy).Statement == [{
        Effect    = "Allow"
        Principal = { AWS = "arn:aws:iam::000000000000:role/ithildin-shadow-vm" }
        Action    = "sts:AssumeRole"
      }]
    ])
    error_message = "A process's role is not trusted by the VM's role alone, by its exact ARN, for sessions of an hour."
  }
}

run "each_role_holds_exactly_its_reviewed_policy" {
  command = plan

  assert {
    condition     = jsondecode(module.drift.policy) == jsondecode(file("${path.module}/tests/policies/shadow/drift.json"))
    error_message = "Shadow's drift role's policy differs from tests/policies/shadow/drift.json."
  }

  assert {
    condition     = jsondecode(aws_iam_role_policy.apply.policy) == jsondecode(file("${path.module}/tests/policies/shadow/apply.json"))
    error_message = "The apply role's policy differs from tests/policies/shadow/apply.json."
  }

  assert {
    condition     = jsondecode(aws_iam_policy.apply_vm[0].policy) == jsondecode(file("${path.module}/tests/policies/shadow/apply-vm.json"))
    error_message = "The apply role's managed policy differs from tests/policies/shadow/apply-vm.json."
  }

  # A managed policy's description cannot change in place, so a new one replaces the policy,
  # and IAM refuses to delete a policy a role still holds. Each stays the text shadow applied,
  # as it stood at 1d552736.
  assert {
    condition = [
      aws_iam_policy.apply_vm[0].description,
      aws_iam_policy.schedule_boundary.description,
      aws_iam_policy.route_boundary.description,
      ] == [
      "The shadow apply role's grants on the VM's network, launch template, group and refresh.",
      "The most the session-ready check's schedule role may ever do: write the Ithildin/SessionReady namespace.",
      "The most the session-ready check's route role may ever do: invoke the push topic's API destination.",
    ]
    error_message = "A managed policy's description differs from the text shadow applied, which would replace the policy."
  }

  assert {
    condition     = jsondecode(aws_iam_role_policy.deploy[0].policy) == jsondecode(file("${path.module}/tests/policies/shadow/deploy.json"))
    error_message = "The deploy role's policy differs from tests/policies/shadow/deploy.json."
  }

  assert {
    condition     = jsondecode(aws_iam_role_policy.vm.policy) == jsondecode(file("${path.module}/tests/policies/shadow/vm.json"))
    error_message = "The VM's role's policy differs from tests/policies/shadow/vm.json."
  }

  assert {
    condition     = jsondecode(aws_iam_role_policy.image.policy) == jsondecode(file("${path.module}/tests/policies/shadow/image.json"))
    error_message = "The image build's role's policy differs from tests/policies/shadow/image.json."
  }

  assert {
    condition = alltrue([for k, p in aws_iam_role_policy.process :
      jsondecode(p.policy) == jsondecode(file("${path.module}/tests/policies/shadow/${k}.json"))
    ])
    error_message = "A process's policy differs from its file under tests/policies/shadow/."
  }
}

run "every_role_refuses_the_broker_key_remote_sessions_and_parameter_writes" {
  command = plan

  # Pinned apart from the whole files, so an edit that drops a refusal from one file and the
  # policy together still fails.
  assert {
    condition = alltrue([for p in concat(
      [aws_iam_role_policy.apply.policy, aws_iam_role_policy.deploy[0].policy, aws_iam_role_policy.vm.policy, aws_iam_role_policy.image.policy, module.drift.policy],
      [for v in values(aws_iam_role_policy.process) : v.policy],
      ) : length(setsubtract([
        "RefuseTheBrokerKey",
        "RefuseRecursiveParameterReads",
        "RefuseParameterWrites",
        "RefuseRemoteSessionsAndCommands",
        "RefuseChangingTheEnvironmentTag",
        "RefuseRemovingTags",
        "RefuseOtherAccountsRoles",
    ], [for s in jsondecode(p).Statement : s.Sid if s.Effect == "Deny"])) == 0])
    error_message = "A role lacks one of the refusals every shadow role carries."
  }

  assert {
    condition = alltrue([for p in concat(
      [aws_iam_role_policy.apply.policy, aws_iam_policy.apply_vm[0].policy, aws_iam_role_policy.deploy[0].policy, aws_iam_role_policy.vm.policy, aws_iam_role_policy.image.policy],
      [for v in values(aws_iam_role_policy.process) : v.policy],
      ) : alltrue([for s in jsondecode(p).Statement :
        alltrue([for a in s.Action : a != "*" && a != "ssm:StartSession" && a != "ssm:SendCommand" && a != "ssm:GetParametersByPath" && !startswith(a, "iam:Attach")]) if s.Effect == "Allow"
    ])])
    error_message = "A role allows every action, a remote session or command, a recursive parameter read, or attaching a managed policy."
  }

  assert {
    condition = alltrue([for p in concat(
      [aws_iam_role_policy.deploy[0].policy, aws_iam_role_policy.vm.policy, aws_iam_role_policy.image.policy],
      [for v in values(aws_iam_role_policy.process) : v.policy],
      ) : alltrue([for s in jsondecode(p).Statement :
        alltrue([for a in s.Action : !startswith(a, "iam:")]) if s.Effect == "Allow"
    ])])
    error_message = "A role other than the apply role allows an IAM action."
  }
}

run "the_session_ready_boundaries_allow_only_the_checks_own_two_calls" {
  command = plan

  assert {
    condition = jsondecode(aws_iam_policy.schedule_boundary.policy).Statement == [{
      Sid       = "WriteTheSessionReadyNamespace"
      Effect    = "Allow"
      Action    = ["cloudwatch:PutMetricData"]
      Resource  = ["*"]
      Condition = { StringEquals = { "cloudwatch:namespace" = "Ithildin/SessionReady" } }
    }]
    error_message = "The schedule role's boundary allows more than writing the Ithildin/SessionReady namespace."
  }

  assert {
    condition = jsondecode(aws_iam_policy.route_boundary.policy).Statement == [{
      Sid      = "InvokeThePushDestination"
      Effect   = "Allow"
      Action   = ["events:InvokeApiDestination"]
      Resource = ["arn:aws:events:us-east-1:000000000000:api-destination/ithildin-shadow-push/*"]
    }]
    error_message = "The route role's boundary allows more than invoking the push topic's destination."
  }
}

run "the_state_bucket_keeps_every_version" {
  command = plan

  assert {
    condition     = aws_s3_bucket.state.bucket == "example-state" && aws_s3_bucket_versioning.state.versioning_configuration[0].status == "Enabled"
    error_message = "The state bucket is not versioned."
  }
}

run "the_budget_alarm_is_seventy_five_dollars_a_month_to_its_topic" {
  command = plan

  assert {
    condition     = aws_budgets_budget.monthly.limit_amount == "75" && aws_budgets_budget.monthly.limit_unit == "USD" && aws_budgets_budget.monthly.time_unit == "MONTHLY" && aws_budgets_budget.monthly.budget_type == "COST"
    error_message = "The budget alarm is not 75 US dollars of cost a month."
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
      topics              = ["arn:aws:sns:us-east-1:000000000000:ithildin-shadow-alarms"]
      emails              = null
    }])
    error_message = "The budget alarm does not notify its topic, and only its topic, when actual spend passes the whole budget."
  }

  assert {
    condition = slice(jsondecode(aws_sns_topic_policy.alarms.policy).Statement, 0, 1) == [{
      Sid       = "AdmitOnlyThisAccountsBudgets"
      Effect    = "Allow"
      Principal = { Service = "budgets.amazonaws.com" }
      Action    = "SNS:Publish"
      Resource  = "arn:aws:sns:us-east-1:000000000000:ithildin-shadow-alarms"
      Condition = { StringEquals = { "aws:SourceAccount" = "000000000000" } }
    }] && length(jsondecode(aws_sns_topic_policy.alarms.policy).Statement) == 3
    error_message = "The alarm topic admits more than this account's budgets, the drift check's alarms and the deploy's floor alarm publishing to it."
  }

  assert {
    condition     = aws_sns_topic.alarms.name == "ithildin-shadow-alarms"
    error_message = "The shadow account's alarm topic is not named ithildin-shadow-alarms, the name the docs give."
  }
}

# Each input that names a grant's resource refuses a value that would widen it.

run "a_lake_prefix_with_a_wildcard_is_refused" {
  command = plan

  variables {
    lake_prefix = "*"
  }

  expect_failures = [var.lake_prefix]
}

run "a_lake_prefix_with_a_slash_is_refused" {
  command = plan

  variables {
    lake_prefix = "lake/x"
  }

  expect_failures = [var.lake_prefix]
}

run "an_empty_lake_prefix_is_refused" {
  command = plan

  variables {
    lake_prefix = ""
  }

  expect_failures = [var.lake_prefix]
}

run "a_lake_bucket_that_is_no_bucket_name_is_refused" {
  command = plan

  variables {
    lake_bucket = "*"
  }

  expect_failures = [var.lake_bucket]
}

run "a_state_bucket_that_is_no_bucket_name_is_refused" {
  command = plan

  variables {
    state_bucket = "a/b"
  }

  expect_failures = [var.state_bucket]
}

run "a_deploy_workflow_outside_the_workflows_folder_is_refused" {
  command = plan

  variables {
    deploy_workflow = "../ci.yml"
  }

  expect_failures = [var.deploy_workflow]
}

run "a_deploy_workflow_with_a_wildcard_is_refused" {
  command = plan

  variables {
    deploy_workflow = "*.yml"
  }

  expect_failures = [var.deploy_workflow]
}

run "each_role_holds_its_one_inline_policy_and_only_the_apply_role_a_managed_one" {
  command = plan

  assert {
    condition     = jsonencode(sort(keys(aws_iam_role_policies_exclusive.each))) == jsonencode(sort(["apply", "deploy", "deploy-floor-route", "vm", "image", "alpha", "cost", "data", "execution", "monitoring", "portfolio", "risk", "shipper", "supervisor"]))
    error_message = "A role is missing from the exclusive list of inline policies."
  }

  assert {
    condition = alltrue([for k, v in aws_iam_role_policies_exclusive.each :
      v.role_name == "ithildin-shadow-${k}"
      && length(v.policy_names) == 1
    ])
    error_message = "A role's exclusive list names another role, or more or fewer than its one inline policy."
  }

  assert {
    condition = alltrue([for k, v in aws_iam_role_policy_attachments_exclusive.each :
      v.role_name == "ithildin-shadow-${k}" && length(v.policy_arns) == (k == "apply" ? 1 : 0)
    ]) && length(aws_iam_role_policy_attachments_exclusive.each) == 14
    error_message = "A role other than the apply role may hold an attached managed policy, or the apply role holds more or fewer than one."
  }

  assert {
    condition     = jsonencode(aws_iam_role_policy_attachments_exclusive.each["apply"].policy_arns) == jsonencode(["arn:aws:iam::000000000000:policy/ithildin-shadow-apply-vm"])
    error_message = "The apply role's one attached policy is not its VM grants."
  }

  # Shadow's apply role changes the VM, so shadow has no VM change role of its own.
  assert {
    condition     = length(aws_iam_role.vm_change) == 0 && length(aws_iam_role_policy.vm_change) == 0 && length(aws_iam_policy.vm_change) == 0
    error_message = "Shadow has a VM change role, though its apply role changes the VM."
  }

  assert {
    condition     = output.vm_change_role_arn == null
    error_message = "Shadow's vm_change_role_arn output names a role, though shadow has no VM change role."
  }
}

run "auto_scaling_and_image_builder_get_their_service_linked_roles_here_since_the_apply_role_may_not_create_them" {
  command = plan

  assert {
    condition     = aws_iam_service_linked_role.autoscaling.aws_service_name == "autoscaling.amazonaws.com"
    error_message = "The bootstrap does not create Auto Scaling's service-linked role, which the VM group's first create needs and the apply role may not make."
  }

  assert {
    condition     = aws_iam_service_linked_role.imagebuilder.aws_service_name == "imagebuilder.amazonaws.com"
    error_message = "The bootstrap does not create Image Builder's service-linked role, which the VM image's first build needs and the apply role may not make."
  }

  assert {
    condition = alltrue([for p in [aws_iam_role_policy.apply.policy, aws_iam_policy.apply_vm[0].policy] :
      alltrue([for s in jsondecode(p).Statement :
        alltrue([for a in s.Action : a != "iam:CreateServiceLinkedRole"]) if s.Effect == "Allow"
    ])])
    error_message = "The apply role may create a service-linked role."
  }
}

# The drift check reads every root the state bucket holds a key for, as the one role that may
# read state without applying it. infra/modules/drift/tests holds its trust, its alarms and
# its pages.
run "the_drift_check_reads_every_shadow_root_and_alone_beside_the_owner_and_appliers_touches_state" {
  command = plan

  assert {
    condition = jsondecode(module.drift.policy).Statement[0].Resource == flatten([for k in ["bootstrap", "bucket", "shadow"] : [
      "arn:aws:s3:::example-state/${k}/terraform.tfstate",
      "arn:aws:s3:::example-state/${k}/terraform.tfstate.tflock",
    ]])
    error_message = "The drift role does not read exactly each shadow root's state and lock file."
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
        "arn:aws:iam::000000000000:role/ithildin-shadow-apply",
        "arn:aws:iam::000000000000:role/ithildin-shadow-drift",
      ] } }
    }]
    error_message = "Shadow's state bucket admits someone other than the owner, the roles that apply its roots and the drift role."
  }

  assert {
    condition = jsondecode(aws_sns_topic_policy.alarms.policy).Statement[1] == {
      Sid       = "AdmitTheDriftChecksAlarms"
      Effect    = "Allow"
      Principal = { Service = "cloudwatch.amazonaws.com" }
      Action    = "SNS:Publish"
      Resource  = "arn:aws:sns:us-east-1:000000000000:ithildin-shadow-alarms"
      Condition = {
        StringEquals = { "aws:SourceAccount" = "000000000000" }
        ArnEquals    = { "aws:SourceArn" = [for page in ["found", "silent"] : "arn:aws:cloudwatch:us-east-1:000000000000:alarm:ithildin-shadow-drift-${page}"] }
      }
    }
    error_message = "Shadow's alarm topic does not admit the drift check's two alarms by name, second after the budgets."
  }
}

# IAM refuses a role whose inline policies pass 10,240 characters and a managed policy past
# 6,144, white space aside, and refuses it only at the owner's apply. So every policy is
# measured here with the longest bucket names S3 allows, 63 characters, since the two bucket
# names are the variables whose length the owner chooses at the apply. lake_prefix keeps the
# default the apply uses.
# https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_iam-quotas.html gives both
# limits and the rule on white space.
run "every_policy_fits_iams_size_limits_with_the_longest_bucket_names" {
  command = plan

  variables {
    state_bucket = "s123456789012345678901234567890123456789012345678901234567890ab"
    lake_bucket  = "l123456789012345678901234567890123456789012345678901234567890ab"
  }

  assert {
    condition = alltrue([for p in concat(
      [aws_iam_role_policy.apply.policy, aws_iam_role_policy.deploy[0].policy, aws_iam_role_policy.vm.policy, aws_iam_role_policy.image.policy, module.drift.policy],
      [for v in values(aws_iam_role_policy.process) : v.policy],
    ) : length(replace(p, "/\\s/", "")) <= 10240])
    error_message = "A role's inline policy passes IAM's 10,240 characters."
  }

  assert {
    condition = alltrue([for p in [aws_iam_policy.apply_vm[0].policy, aws_iam_policy.schedule_boundary.policy, aws_iam_policy.route_boundary.policy] :
      length(replace(p, "/\\s/", "")) <= 6144
    ])
    error_message = "A managed policy passes IAM's 6,144 characters."
  }
}

run "each_container_has_a_restart_switch_written_on" {
  command = plan

  assert {
    condition = { for k, p in aws_ssm_parameter.restart : k => [p.name, p.type, p.value] } == {
      for c in ["supervisor", "data", "alpha", "cost", "risk", "portfolio", "execution", "monitoring", "forwarder"] :
      c => ["/ithildin/shadow/restart/${c}", "String", "on"]
    }
    error_message = "A container's restart switch is missing, named elsewhere, or not written on."
  }
}

# A deploy the confinement floor refuses reports one count, and one alarm pages it by email and
# push, the way the promotion check pages each of its reasons.
run "the_deploys_floor_refusal_pages_by_email_and_push" {
  command = plan

  assert {
    condition = (
      aws_cloudwatch_metric_alarm.deploy_floor[0].alarm_name == "ithildin-shadow-deploy-floor"
      && aws_cloudwatch_metric_alarm.deploy_floor[0].namespace == "Ithildin/Deploy"
      && aws_cloudwatch_metric_alarm.deploy_floor[0].metric_name == "Refused"
      && aws_cloudwatch_metric_alarm.deploy_floor[0].dimensions["Reason"] == "below-floor"
      && length(aws_cloudwatch_metric_alarm.deploy_floor[0].dimensions) == 1
      && aws_cloudwatch_metric_alarm.deploy_floor[0].threshold == 1
      && aws_cloudwatch_metric_alarm.deploy_floor[0].datapoints_to_alarm == 1
      && aws_cloudwatch_metric_alarm.deploy_floor[0].comparison_operator == "GreaterThanOrEqualToThreshold"
      && aws_cloudwatch_metric_alarm.deploy_floor[0].treat_missing_data == "notBreaching"
      && aws_cloudwatch_metric_alarm.deploy_floor[0].alarm_actions == toset(["arn:aws:sns:us-east-1:000000000000:ithildin-shadow-alarms"])
    )
    error_message = "The deploy's floor alarm does not fire on one refusal and email."
  }

  assert {
    condition = (
      jsondecode(aws_cloudwatch_event_rule.deploy_floor[0].event_pattern).resources == ["arn:aws:cloudwatch:us-east-1:000000000000:alarm:ithildin-shadow-deploy-floor"]
      && aws_cloudwatch_event_target.deploy_floor[0].arn == "arn:aws:events:us-east-1:000000000000:api-destination/ithildin-shadow-push/11111111-2222-3333-4444-555555555555"
      && aws_iam_role.deploy_floor_route[0].permissions_boundary == "arn:aws:iam::000000000000:policy/ithildin-shadow-session-ready-route-boundary"
      && startswith(jsondecode(aws_cloudwatch_event_target.deploy_floor[0].input_transformer[0].input_template), "shadow: the deploy refused to pin a release below the confinement floor.")
    )
    error_message = "The deploy's floor alarm does not push its page through shadow's push destination."
  }

  assert {
    condition = jsondecode(aws_sns_topic_policy.alarms.policy).Statement[2] == {
      Sid       = "AdmitTheDeploysFloorAlarm"
      Effect    = "Allow"
      Principal = { Service = "cloudwatch.amazonaws.com" }
      Action    = "SNS:Publish"
      Resource  = "arn:aws:sns:us-east-1:000000000000:ithildin-shadow-alarms"
      Condition = {
        StringEquals = { "aws:SourceAccount" = "000000000000" }
        ArnEquals    = { "aws:SourceArn" = ["arn:aws:cloudwatch:us-east-1:000000000000:alarm:ithildin-shadow-deploy-floor"] }
      }
    }
    error_message = "Shadow's alarm topic does not admit the deploy's floor alarm by name."
  }
}
