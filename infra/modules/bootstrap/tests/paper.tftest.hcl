# Plan-mode checks on the module as infra/paper/bootstrap calls it, against literals. Every
# run plans, because test cleanup cannot destroy a prevent_destroy resource.
#
# Each paper role's policy is written out whole under tests/policies/paper/.
# tests/test_shadow_bootstrap.py holds each of those files equal to shadow's with shadow's
# names made paper's, apart from the differences the module's inputs make: no deploy role, an
# apply role that holds no managed policy of VM grants, passes no VM role and carries the
# refusal of VM changes, a VM change role that holds those grants instead, less the launch of
# Canonical's images, and an execution role with no grant on the simulated broker's log. The
# checks shadow.tftest.hcl makes of the inputs' validation hold here too, since both run one
# module.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "000000000000"
    }
  }

  mock_resource "aws_sns_topic" {
    defaults = {
      arn = "arn:aws:sns:us-east-1:000000000000:ithildin-paper-alarms"
    }
  }

  mock_resource "aws_iam_policy" {
    defaults = {
      arn = "arn:aws:iam::000000000000:policy/mock"
    }
  }
}

override_resource {
  target = aws_iam_policy.schedule_boundary
  values = { arn = "arn:aws:iam::000000000000:policy/ithildin-paper-session-ready-schedule-boundary" }
}

override_resource {
  target = aws_iam_policy.route_boundary
  values = { arn = "arn:aws:iam::000000000000:policy/ithildin-paper-session-ready-route-boundary" }
}

override_resource {
  target = aws_iam_policy.vm_change[0]
  values = { arn = "arn:aws:iam::000000000000:policy/ithildin-paper-vm-change-vm" }
}

override_resource {
  target = aws_iam_role.vm_change[0]
  values = { arn = "arn:aws:iam::000000000000:role/ithildin-paper-vm-change" }
}

override_resource {
  target = aws_iam_role.vm
  values = { arn = "arn:aws:iam::000000000000:role/ithildin-paper-vm" }
}

override_resource {
  target = aws_iam_role.promotion_route[0]
  values = { arn = "arn:aws:iam::000000000000:role/ithildin-paper-promotion-route" }
}

override_resource {
  target = aws_sqs_queue.promotion_dead_letter[0]
  values = { arn = "arn:aws:sqs:us-east-1:000000000000:ithildin-paper-promotion-dead" }
}

override_resource {
  target = module.drift.aws_iam_role.route[0]
  values = { arn = "arn:aws:iam::000000000000:role/ithildin-paper-drift-route" }
}

override_resource {
  target = module.drift.aws_sqs_queue.dead_letter[0]
  values = { arn = "arn:aws:sqs:us-east-1:000000000000:ithildin-paper-drift-dead" }
}

# infra/paper/bootstrap's inputs, with example buckets.
variables {
  environment      = "paper"
  account          = "paper1"
  state_bucket     = "example-state"
  budget_limit     = "75"
  apply_changes_vm = false
  simulated_broker = false
  replay_reads     = false
  broker_key_read  = true
  lake_bucket      = "example-lake"

  promote_from         = "shadow"
  promotion_workflow   = "promote.yml"
  push_destination_arn = "arn:aws:events:us-east-1:000000000000:api-destination/ithildin-paper-push/11111111-2222-3333-4444-555555555555"
}

run "the_apply_role_trusts_infra_yml_in_the_paper_environment_on_main_and_paper_has_no_deploy_role" {
  command = plan

  assert {
    condition = jsondecode(aws_iam_role.apply.assume_role_policy).Statement == [{
      Effect    = "Allow"
      Principal = { Federated = "arn:aws:iam::000000000000:oidc-provider/token.actions.githubusercontent.com" }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub" = "repo:l3a0@5200900/ithildin-runtime@1437672674:environment:paper:job_workflow_ref:l3a0/ithildin-runtime/.github/workflows/infra.yml@refs/heads/main"
        }
      }
    }]
    error_message = "Paper's apply role's trust is not exactly infra.yml in the paper environment on main."
  }

  assert {
    condition     = aws_iam_role.apply.name == "ithildin-paper-apply"
    error_message = "Paper's apply role is not named ithildin-paper-apply."
  }

  # Paper's pin is written only by the promotion job, whose role promotion.tf makes here.
  assert {
    condition     = length(aws_iam_role.deploy) == 0 && length(aws_iam_role_policy.deploy) == 0
    error_message = "Paper has a deploy role."
  }
}

# Reach to paper's VM is reach to paper's broker key, so the one role that changes it trusts
# only infra.yml on main in the paper-vm GitHub environment.
run "the_vm_change_role_trusts_infra_yml_in_the_paper_vm_environment_on_main_alone" {
  command = plan

  assert {
    condition = jsondecode(aws_iam_role.vm_change[0].assume_role_policy).Statement == [{
      Effect    = "Allow"
      Principal = { Federated = "arn:aws:iam::000000000000:oidc-provider/token.actions.githubusercontent.com" }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub" = "repo:l3a0@5200900/ithildin-runtime@1437672674:environment:paper-vm:job_workflow_ref:l3a0/ithildin-runtime/.github/workflows/infra.yml@refs/heads/main"
        }
      }
    }]
    error_message = "Paper's VM change role's trust is not exactly infra.yml in the paper-vm environment on main."
  }

  # Pinned apart from the whole statement, so an edit that widens the subject and the
  # statement above together still fails: one condition operator, no wildcard, the paper-vm
  # environment and infra.yml on main.
  assert {
    condition = alltrue([for s in jsondecode(aws_iam_role.vm_change[0].assume_role_policy).Statement :
      keys(s.Condition) == ["StringEquals"]
      && length(regexall("[*?]", s.Condition.StringEquals["token.actions.githubusercontent.com:sub"])) == 0
      && strcontains(s.Condition.StringEquals["token.actions.githubusercontent.com:sub"], ":environment:paper-vm:")
      && endswith(s.Condition.StringEquals["token.actions.githubusercontent.com:sub"], "/infra.yml@refs/heads/main")
    ])
    error_message = "Paper's VM change role's trust reaches past infra.yml on main in the paper-vm environment."
  }

  assert {
    condition     = aws_iam_role.vm_change[0].name == "ithildin-paper-vm-change"
    error_message = "Paper's VM change role is not named ithildin-paper-vm-change, which paper's bucket policy admits."
  }

  # The owner copies this output into the paper-vm environment's secret.
  assert {
    condition     = output.vm_change_role_arn == "arn:aws:iam::000000000000:role/ithildin-paper-vm-change"
    error_message = "The module's vm_change_role_arn output is not paper's VM change role's ARN."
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
    error_message = "Paper's VM role is not trusted by EC2 in this account alone."
  }

  assert {
    condition     = aws_iam_instance_profile.vm.role == "ithildin-paper-vm" && aws_iam_instance_profile.vm.name == "ithildin-paper-vm"
    error_message = "Paper's VM instance profile does not carry the VM's role."
  }

  # Paper's account bakes its own VM image, so its build instance holds paper's own role.
  assert {
    condition = jsondecode(aws_iam_role.image.assume_role_policy).Statement == [{
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:SourceAccount" = "000000000000" } }
    }]
    error_message = "Paper's image build's role is not trusted by EC2 in this account alone."
  }

  assert {
    condition     = aws_iam_instance_profile.image.role == "ithildin-paper-image" && aws_iam_instance_profile.image.name == "ithildin-paper-image"
    error_message = "Paper's image build's instance profile does not carry the image build's role."
  }

  assert {
    condition = alltrue([for k, r in aws_iam_role.process :
      r.name == "ithildin-paper-${k}"
      && r.max_session_duration == 3600
      && jsondecode(r.assume_role_policy).Statement == [{
        Effect    = "Allow"
        Principal = { AWS = "arn:aws:iam::000000000000:role/ithildin-paper-vm" }
        Action    = "sts:AssumeRole"
      }]
    ]) && length(aws_iam_role.process) == 9
    error_message = "A paper process's role is not trusted by the VM's role alone, by its exact ARN, for sessions of an hour."
  }
}

run "each_role_holds_exactly_its_reviewed_policy" {
  command = plan

  assert {
    condition     = jsondecode(module.drift.policy) == jsondecode(file("${path.module}/tests/policies/paper/drift.json"))
    error_message = "Paper's drift role's policy differs from tests/policies/paper/drift.json."
  }

  assert {
    condition     = jsondecode(aws_iam_role_policy.apply.policy) == jsondecode(file("${path.module}/tests/policies/paper/apply.json"))
    error_message = "Paper's apply role's policy differs from tests/policies/paper/apply.json."
  }

  assert {
    condition     = jsondecode(aws_iam_role_policy.vm.policy) == jsondecode(file("${path.module}/tests/policies/paper/vm.json"))
    error_message = "Paper's VM role's policy differs from tests/policies/paper/vm.json."
  }

  assert {
    condition = alltrue([for k, p in aws_iam_role_policy.process :
      jsondecode(p.policy) == jsondecode(file("${path.module}/tests/policies/paper/${k}.json"))
    ])
    error_message = "A paper process's policy differs from its file under tests/policies/paper/."
  }

  assert {
    condition     = jsondecode(aws_iam_role_policy.image.policy) == jsondecode(file("${path.module}/tests/policies/paper/image.json"))
    error_message = "Paper's image build's role's policy differs from tests/policies/paper/image.json."
  }

  assert {
    condition     = jsondecode(aws_iam_role_policy.vm_change[0].policy) == jsondecode(file("${path.module}/tests/policies/paper/vm-change.json"))
    error_message = "Paper's VM change role's policy differs from tests/policies/paper/vm-change.json."
  }

  assert {
    condition     = jsondecode(aws_iam_policy.vm_change[0].policy) == jsondecode(file("${path.module}/tests/policies/paper/vm-change-vm.json"))
    error_message = "Paper's VM change role's managed policy differs from tests/policies/paper/vm-change-vm.json."
  }

  assert {
    condition     = aws_iam_policy.vm_change[0].name == "ithildin-paper-vm-change-vm"
    error_message = "Paper's VM change role's managed policy is not named ithildin-paper-vm-change-vm."
  }

  assert {
    condition     = jsondecode(aws_iam_role_policy.promotion[0].policy) == jsondecode(file("${path.module}/tests/policies/paper/promotion.json"))
    error_message = "Paper's promotion role's policy differs from tests/policies/paper/promotion.json."
  }

  assert {
    condition     = jsondecode(aws_iam_role_policy.promotion_route[0].policy) == jsondecode(file("${path.module}/tests/policies/paper/promotion-route.json"))
    error_message = "The promotion check's route role's policy differs from tests/policies/paper/promotion-route.json."
  }
}

run "the_promotion_role_trusts_promote_yml_in_the_paper_promotion_environment_on_main" {
  command = plan

  assert {
    condition = jsondecode(aws_iam_role.promotion[0].assume_role_policy).Statement == [{
      Effect    = "Allow"
      Principal = { Federated = "arn:aws:iam::000000000000:oidc-provider/token.actions.githubusercontent.com" }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub" = "repo:l3a0@5200900/ithildin-runtime@1437672674:environment:paper-promotion:job_workflow_ref:l3a0/ithildin-runtime/.github/workflows/promote.yml@refs/heads/main"
        }
      }
    }]
    error_message = "Paper's promotion role's trust is not exactly promote.yml in the paper-promotion environment on main."
  }

  assert {
    condition     = aws_iam_role.promotion[0].name == "ithildin-paper-promotion"
    error_message = "Paper's promotion role is not named ithildin-paper-promotion, the name paper's bucket admits."
  }
}

run "the_promotion_check_pages_a_silent_night_and_each_reason_by_email_and_push" {
  command = plan

  assert {
    condition = (
      aws_cloudwatch_metric_alarm.promotion_silent[0].alarm_name == "ithildin-paper-promotion-silent"
      && aws_cloudwatch_metric_alarm.promotion_silent[0].namespace == null
      && aws_cloudwatch_metric_alarm.promotion_silent[0].metric_name == null
      && aws_cloudwatch_metric_alarm.promotion_silent[0].period == null
      && aws_cloudwatch_metric_alarm.promotion_silent[0].evaluation_periods == 38
      && aws_cloudwatch_metric_alarm.promotion_silent[0].datapoints_to_alarm == 38
      && length(aws_cloudwatch_metric_alarm.promotion_silent[0].metric_query) == 2
      && one([for q in aws_cloudwatch_metric_alarm.promotion_silent[0].metric_query : q.expression if q.return_data == true]) == "FILL(m1, 0)"
      && one([for q in aws_cloudwatch_metric_alarm.promotion_silent[0].metric_query : q.id if length(q.metric) > 0]) == "m1"
      && one([for q in aws_cloudwatch_metric_alarm.promotion_silent[0].metric_query : q.metric[0] if length(q.metric) > 0]).namespace == "Ithildin/Promotion"
      && one([for q in aws_cloudwatch_metric_alarm.promotion_silent[0].metric_query : q.metric[0] if length(q.metric) > 0]).metric_name == "Ran"
      && one([for q in aws_cloudwatch_metric_alarm.promotion_silent[0].metric_query : q.metric[0] if length(q.metric) > 0]).stat == "Sum"
      && one([for q in aws_cloudwatch_metric_alarm.promotion_silent[0].metric_query : q.metric[0] if length(q.metric) > 0]).period == 3600
      && aws_cloudwatch_metric_alarm.promotion_silent[0].threshold == 1
      && aws_cloudwatch_metric_alarm.promotion_silent[0].comparison_operator == "LessThanThreshold"
      && aws_cloudwatch_metric_alarm.promotion_silent[0].treat_missing_data == "breaching"
      && one([for q in aws_cloudwatch_metric_alarm.promotion_silent[0].metric_query : q.metric[0] if length(q.metric) > 0]).dimensions == null
      && aws_cloudwatch_metric_alarm.promotion_silent[0].alarm_actions == toset(["arn:aws:sns:us-east-1:000000000000:ithildin-paper-alarms"])
      && aws_cloudwatch_metric_alarm.promotion_silent[0].actions_enabled != false
      && aws_cloudwatch_metric_alarm.promotion_silent[0].ok_actions == null
      && aws_cloudwatch_metric_alarm.promotion_silent[0].insufficient_data_actions == null
    )
    error_message = "The promotion check's silence alarm does not fire once 38 hourly periods, each with an empty hour filled with 0, hold no report, or does not email, or emails on recovery or on missing data."
  }

  assert {
    condition     = startswith(aws_cloudwatch_metric_alarm.promotion_silent[0].alarm_description, "paper: the promotion job sent no report for 38 hours, ")
    error_message = "The promotion check's silence page does not say it waited 38 hours."
  }

  assert {
    condition = alltrue([for reason in ["paper-not-clear", "blocked", "promotion-paused", "read-failed", "check-failed", "below-floor"] :
      aws_cloudwatch_metric_alarm.promotion_refused[reason].alarm_name == "ithildin-paper-promotion-${reason}"
      && aws_cloudwatch_metric_alarm.promotion_refused[reason].metric_name == "Refused"
      && aws_cloudwatch_metric_alarm.promotion_refused[reason].dimensions["Reason"] == reason
      && length(aws_cloudwatch_metric_alarm.promotion_refused[reason].dimensions) == 1
      && aws_cloudwatch_metric_alarm.promotion_refused[reason].threshold == 1
      && aws_cloudwatch_metric_alarm.promotion_refused[reason].period == 3600
      && aws_cloudwatch_metric_alarm.promotion_refused[reason].evaluation_periods == 10
      && aws_cloudwatch_metric_alarm.promotion_refused[reason].datapoints_to_alarm == 1
      && aws_cloudwatch_metric_alarm.promotion_refused[reason].comparison_operator == "GreaterThanOrEqualToThreshold"
      && aws_cloudwatch_metric_alarm.promotion_refused[reason].treat_missing_data == "notBreaching"
      && aws_cloudwatch_metric_alarm.promotion_refused[reason].alarm_actions == toset(["arn:aws:sns:us-east-1:000000000000:ithildin-paper-alarms"])
      && startswith(aws_cloudwatch_metric_alarm.promotion_refused[reason].alarm_description, "paper: the promotion job refused to promote, for ${reason}: ")
    ]) && length(aws_cloudwatch_metric_alarm.promotion_refused) == 6
    error_message = "A reason the job reports has no alarm of its own that fires on one refusal and emails."
  }

  assert {
    condition = alltrue([for page in ["silent", "paper-not-clear", "blocked", "promotion-paused", "read-failed", "check-failed", "below-floor"] :
      jsondecode(aws_cloudwatch_event_rule.promotion[page].event_pattern).resources == ["arn:aws:cloudwatch:us-east-1:000000000000:alarm:ithildin-paper-promotion-${page}"]
      && jsondecode(aws_cloudwatch_event_rule.promotion[page].event_pattern).detail == { state = { value = ["ALARM"] } }
      && aws_cloudwatch_event_target.promotion[page].arn == "arn:aws:events:us-east-1:000000000000:api-destination/ithildin-paper-push/11111111-2222-3333-4444-555555555555"
      && aws_cloudwatch_event_target.promotion[page].dead_letter_config[0].arn == "arn:aws:sqs:us-east-1:000000000000:ithildin-paper-promotion-dead"
      && startswith(jsondecode(aws_cloudwatch_event_target.promotion[page].input_transformer[0].input_template), "paper: the promotion job ")
      && endswith(jsondecode(aws_cloudwatch_event_target.promotion[page].input_transformer[0].input_template), "\nAt <time>: <reason>")
    ]) && length(aws_cloudwatch_event_target.promotion) == 7
    error_message = "An alarm of the promotion check does not push its own first line through paper's push destination."
  }

  assert {
    condition     = aws_iam_role.promotion_route[0].permissions_boundary == "arn:aws:iam::000000000000:policy/ithildin-paper-session-ready-route-boundary"
    error_message = "The promotion check's route role does not take the route boundary."
  }

  # Only the promotion check's own seven rules may take the route role or fill its queue.
  assert {
    condition = jsondecode(aws_iam_role.promotion_route[0].assume_role_policy).Statement == [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = "000000000000" }
        ArnEquals    = { "aws:SourceArn" = [for page in ["below-floor", "blocked", "check-failed", "paper-not-clear", "promotion-paused", "read-failed", "silent"] : "arn:aws:events:us-east-1:000000000000:rule/ithildin-paper-promotion-${page}"] }
      }
    }]
    error_message = "The promotion check's route role trusts more than its own seven rules."
  }

  assert {
    condition = jsondecode(aws_sqs_queue_policy.promotion_dead_letter[0].policy).Statement == [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sqs:SendMessage"
      Resource  = "arn:aws:sqs:us-east-1:000000000000:ithildin-paper-promotion-dead"
      Condition = { ArnEquals = { "aws:SourceArn" = [for page in ["below-floor", "blocked", "check-failed", "paper-not-clear", "promotion-paused", "read-failed", "silent"] : "arn:aws:events:us-east-1:000000000000:rule/ithildin-paper-promotion-${page}"] } }
    }]
    error_message = "The promotion check's dead-letter queue admits more than its own seven rules."
  }

  # The topic admits this account's budgets, the drift check's two alarms, and the promotion
  # check's seven alarms by name.
  assert {
    condition = jsondecode(aws_sns_topic_policy.alarms.policy).Statement[2] == {
      Sid       = "AdmitThePromotionChecksAlarms"
      Effect    = "Allow"
      Principal = { Service = "cloudwatch.amazonaws.com" }
      Action    = "SNS:Publish"
      Resource  = "arn:aws:sns:us-east-1:000000000000:ithildin-paper-alarms"
      Condition = {
        StringEquals = { "aws:SourceAccount" = "000000000000" }
        ArnEquals = { "aws:SourceArn" = [for page in ["below-floor", "blocked", "check-failed", "paper-not-clear", "promotion-paused", "read-failed", "silent"] :
          "arn:aws:cloudwatch:us-east-1:000000000000:alarm:ithildin-paper-promotion-${page}"
        ] }
      }
    } && length(jsondecode(aws_sns_topic_policy.alarms.policy).Statement) == 3
    error_message = "Paper's alarm topic admits more than its budgets, the drift check's two alarms and the promotion check's seven alarms."
  }
}

run "every_role_refuses_the_broker_key_remote_sessions_parameter_writes_and_vm_changes" {
  command = plan

  # Pinned apart from the whole files, so an edit that drops a refusal from one file and the
  # policy together still fails. On paper the apply role is no VM change credential, so it
  # carries RefuseChangingTheVM like every role but the VM change role and the promotion
  # check's route role, which may only send its page. Execution reads paper's broker key, so
  # its refusal of the key is the narrower pair the next assertion pins.
  assert {
    condition = alltrue([for p in concat(
      [aws_iam_role_policy.apply.policy, aws_iam_role_policy.vm.policy, aws_iam_role_policy.image.policy, aws_iam_role_policy.promotion[0].policy, module.drift.policy],
      [for k, v in aws_iam_role_policy.process : v.policy if k != "execution"],
      ) : length(setsubtract([
        "RefuseTheBrokerKey",
        "RefuseRecursiveParameterReads",
        "RefuseParameterWrites",
        "RefuseRemoteSessionsAndCommands",
        "RefuseChangingTheEnvironmentTag",
        "RefuseRemovingTags",
        "RefuseOtherAccountsRoles",
        "RefuseChangingTheVM",
    ], [for s in jsondecode(p).Statement : s.Sid if s.Effect == "Deny"])) == 0])
    error_message = "A paper role lacks one of the refusals every paper role carries."
  }

  # Execution alone may read paper's key, by GetParameter on its one ARN. It carries every
  # other refusal, refuses the other two reads of the broker path, and refuses GetParameter on
  # every parameter but the key, so neither another environment's key nor any other value
  # under /ithildin is open to it.
  assert {
    condition = length(setsubtract([
      "RefuseTheBrokerKeysOtherReads",
      "RefuseEveryParameterButTheBrokerKey",
      "RefuseRecursiveParameterReads",
      "RefuseParameterWrites",
      "RefuseRemoteSessionsAndCommands",
      "RefuseChangingTheEnvironmentTag",
      "RefuseRemovingTags",
      "RefuseOtherAccountsRoles",
      "RefuseChangingTheVM",
      ], [for s in jsondecode(aws_iam_role_policy.process["execution"].policy).Statement : s.Sid if s.Effect == "Deny"])) == 0 && [
      for s in jsondecode(aws_iam_role_policy.process["execution"].policy).Statement : s
      if s.Effect == "Allow" && anytrue([for a in s.Action : startswith(a, "ssm:")])
      ] == [{
        Sid      = "ReadTheBrokerKey"
        Effect   = "Allow"
        Action   = ["ssm:GetParameter"]
        Resource = ["arn:aws:ssm:us-east-1:000000000000:parameter/ithildin/paper/broker/key"]
    }]
    error_message = "Paper's execution role reads more than its broker key, or lacks a refusal."
  }

  # The VM change role carries every refusal the others carry but the refusal of VM changes,
  # which would refuse the changes it exists to make.
  assert {
    condition = length(setsubtract([
      "RefuseTheBrokerKey",
      "RefuseRecursiveParameterReads",
      "RefuseParameterWrites",
      "RefuseRemoteSessionsAndCommands",
      "RefuseChangingTheEnvironmentTag",
      "RefuseRemovingTags",
      "RefuseOtherAccountsRoles",
      "RefusePassingAnyOtherRole",
    ], [for s in jsondecode(aws_iam_role_policy.vm_change[0].policy).Statement : s.Sid if s.Effect == "Deny"])) == 0
    error_message = "Paper's VM change role lacks one of the refusals every paper role carries."
  }

  assert {
    condition = alltrue([for p in [aws_iam_role_policy.vm_change[0].policy, aws_iam_policy.vm_change[0].policy] :
      alltrue([for s in jsondecode(p).Statement : s.Sid != "RefuseChangingTheVM" && s.Sid != "LaunchOnlyImagesAWSOrCanonicalPublish"])
    ])
    error_message = "Paper's VM change role carries the refusal of VM changes, or may launch Canonical's images."
  }

  assert {
    condition = alltrue([for p in concat(
      [aws_iam_role_policy.apply.policy, aws_iam_role_policy.vm.policy, aws_iam_role_policy.image.policy, aws_iam_role_policy.promotion[0].policy],
      [aws_iam_role_policy.vm_change[0].policy, aws_iam_policy.vm_change[0].policy],
      [for v in values(aws_iam_role_policy.process) : v.policy],
      ) : alltrue([for s in jsondecode(p).Statement :
        alltrue([for a in s.Action : a != "*" && a != "ssm:StartSession" && a != "ssm:SendCommand" && a != "ssm:GetParametersByPath" && !startswith(a, "iam:Attach")]) if s.Effect == "Allow"
    ])])
    error_message = "A paper role allows every action, a remote session or command, a recursive parameter read, or attaching a managed policy."
  }

  # The apply role may pass only the session-ready check's two roles, and never the VM's.
  assert {
    condition = alltrue([for s in jsondecode(aws_iam_role_policy.apply.policy).Statement :
      alltrue([for r in s.Resource : !endswith(r, ":role/ithildin-paper-vm")]) if s.Effect == "Allow" && contains(s.Action, "iam:PassRole")
    ])
    error_message = "Paper's apply role may pass the VM's role."
  }
}

run "only_the_vm_change_role_holds_a_managed_policy" {
  command = plan

  assert {
    condition     = length(aws_iam_policy.apply_vm) == 0
    error_message = "Paper's apply role has a managed policy of VM grants."
  }

  # Paper's account bakes its own image, so its bootstrap makes Image Builder's service-linked
  # role, which neither the apply role nor the VM change role may create.
  assert {
    condition     = aws_iam_service_linked_role.imagebuilder.aws_service_name == "imagebuilder.amazonaws.com"
    error_message = "Paper's bootstrap does not create Image Builder's service-linked role, which paper's first image build needs."
  }

  assert {
    condition = alltrue([for p in [aws_iam_role_policy.vm_change[0].policy, aws_iam_policy.vm_change[0].policy] :
      alltrue([for s in jsondecode(p).Statement :
        alltrue([for a in s.Action : a != "iam:CreateServiceLinkedRole"]) if s.Effect == "Allow"
    ])])
    error_message = "Paper's VM change role may create a service-linked role."
  }

  assert {
    condition     = jsonencode(sort(keys(aws_iam_role_policies_exclusive.each))) == jsonencode(sort(["apply", "vm", "image", "vm-change", "alpha", "cost", "data", "execution", "monitoring", "portfolio", "risk", "shipper", "supervisor", "promotion", "promotion-route"]))
    error_message = "A paper role is missing from the exclusive list of inline policies, or a deploy role is on it."
  }

  assert {
    condition = alltrue([for k, v in aws_iam_role_policies_exclusive.each :
      v.role_name == "ithildin-paper-${k}" && length(v.policy_names) == 1
    ])
    error_message = "A paper role's exclusive list names another role, or more or fewer than its one inline policy."
  }

  assert {
    condition = alltrue([for k, v in aws_iam_role_policy_attachments_exclusive.each :
      v.role_name == "ithildin-paper-${k}" && length(v.policy_arns) == (k == "vm-change" ? 1 : 0)
    ]) && length(aws_iam_role_policy_attachments_exclusive.each) == 15
    error_message = "A paper role other than the VM change role may hold an attached managed policy, or the VM change role holds more or fewer than one."
  }

  assert {
    condition     = jsonencode(aws_iam_role_policy_attachments_exclusive.each["vm-change"].policy_arns) == jsonencode(["arn:aws:iam::000000000000:policy/ithildin-paper-vm-change-vm"])
    error_message = "Paper's VM change role's one attached policy is not its VM grants."
  }
}

run "the_session_ready_boundaries_name_papers_push_destination" {
  command = plan

  assert {
    condition = jsondecode(aws_iam_policy.route_boundary.policy).Statement == [{
      Sid      = "InvokeThePushDestination"
      Effect   = "Allow"
      Action   = ["events:InvokeApiDestination"]
      Resource = ["arn:aws:events:us-east-1:000000000000:api-destination/ithildin-paper-push/*"]
    }]
    error_message = "Paper's route boundary allows more than invoking paper's push destination."
  }

  assert {
    condition     = aws_iam_policy.schedule_boundary.name == "ithildin-paper-session-ready-schedule-boundary" && aws_iam_policy.route_boundary.name == "ithildin-paper-session-ready-route-boundary"
    error_message = "Paper's boundaries are not named for paper."
  }
}

run "the_budget_alarm_is_seventy_five_dollars_a_month_to_papers_topic" {
  command = plan

  assert {
    condition     = aws_budgets_budget.monthly.name == "ithildin-paper-monthly" && aws_budgets_budget.monthly.limit_amount == "75" && aws_budgets_budget.monthly.time_unit == "MONTHLY" && aws_budgets_budget.monthly.cost_types[0].include_credit == false
    error_message = "Paper's budget alarm is not 75 US dollars of cost a month, before credits."
  }

  assert {
    condition     = aws_sns_topic.alarms.name == "ithildin-paper-alarms"
    error_message = "Paper's alarm topic is not named ithildin-paper-alarms."
  }

  assert {
    condition     = aws_s3_bucket.state.bucket == "example-state" && aws_s3_bucket_versioning.state.versioning_configuration[0].status == "Enabled"
    error_message = "Paper's state bucket is not versioned."
  }
}

run "auto_scaling_gets_its_service_linked_role_on_paper_too" {
  command = plan

  assert {
    condition     = aws_iam_service_linked_role.autoscaling.aws_service_name == "autoscaling.amazonaws.com"
    error_message = "Paper's bootstrap does not create Auto Scaling's service-linked role, which paper's VM group's first create needs."
  }
}

run "an_environment_that_is_not_one_lowercase_word_is_refused" {
  command = plan

  variables {
    environment = "paper/*"
  }

  expect_failures = [var.environment]
}

run "an_account_that_is_not_letters_then_digits_is_refused" {
  command = plan

  variables {
    account = "*"
  }

  expect_failures = [var.account]
}

# Values just outside each name's pattern, since the name enters every role, queue and ARN.
run "an_environment_with_a_digit_is_refused" {
  command = plan

  variables {
    environment = "paper1"
  }

  expect_failures = [var.environment]
}

run "an_environment_with_a_hyphen_is_refused" {
  command = plan

  variables {
    environment = "paper-x"
  }

  expect_failures = [var.environment]
}

run "an_environment_with_a_capital_is_refused" {
  command = plan

  variables {
    environment = "Paper"
  }

  expect_failures = [var.environment]
}

run "an_account_with_no_digits_is_refused" {
  command = plan

  variables {
    account = "paper"
  }

  expect_failures = [var.account]
}

run "an_account_that_starts_with_a_digit_is_refused" {
  command = plan

  variables {
    account = "1paper1"
  }

  expect_failures = [var.account]
}

run "an_account_with_a_letter_after_its_digits_is_refused" {
  command = plan

  variables {
    account = "paper1x"
  }

  expect_failures = [var.account]
}

run "an_account_of_digits_alone_is_refused" {
  command = plan

  variables {
    account = "1"
  }

  expect_failures = [var.account]
}

run "an_account_with_a_capital_is_refused" {
  command = plan

  variables {
    account = "Paper1"
  }

  expect_failures = [var.account]
}

run "an_account_with_a_hyphen_is_refused" {
  command = plan

  variables {
    account = "pa-per1"
  }

  expect_failures = [var.account]
}

run "an_account_with_an_underscore_is_refused" {
  command = plan

  variables {
    account = "pa_per1"
  }

  expect_failures = [var.account]
}

run "an_environment_with_an_underscore_is_refused" {
  command = plan

  variables {
    environment = "pa_per"
  }

  expect_failures = [var.environment]
}

run "an_environment_with_a_dot_is_refused" {
  command = plan

  variables {
    environment = "pa.per"
  }

  expect_failures = [var.environment]
}

run "a_budget_with_no_whole_dollars_is_refused" {
  command = plan

  variables {
    budget_limit = ".5"
  }

  expect_failures = [var.budget_limit]
}

run "a_budget_of_zero_dollars_is_refused" {
  command = plan

  variables {
    budget_limit = "0"
  }

  expect_failures = [var.budget_limit]
}

run "a_budget_that_is_not_a_number_is_refused" {
  command = plan

  variables {
    budget_limit = "fifty"
  }

  expect_failures = [var.budget_limit]
}

run "a_budget_in_exponent_form_is_refused" {
  command = plan

  variables {
    budget_limit = "5e1"
  }

  expect_failures = [var.budget_limit]
}

run "a_budget_finer_than_a_cent_is_refused" {
  command = plan

  variables {
    budget_limit = "0.001"
  }

  expect_failures = [var.budget_limit]
}

run "a_budget_with_a_dot_and_no_cents_is_refused" {
  command = plan

  variables {
    budget_limit = "50."
  }

  expect_failures = [var.budget_limit]
}

run "a_budget_of_dollars_and_dimes_is_accepted" {
  command = plan

  variables {
    budget_limit = "12.5"
  }

  assert {
    condition     = aws_budgets_budget.monthly.limit_amount == "12.5"
    error_message = "The budget check refuses 12.5 US dollars, which it says it admits."
  }
}

# The budget alarm's drill lowers the limit to 0.01 for a month, so the check admits it.
run "the_drills_budget_of_one_cent_is_accepted" {
  command = plan

  variables {
    budget_limit = "0.01"
  }

  assert {
    condition     = aws_budgets_budget.monthly.limit_amount == "0.01"
    error_message = "The budget alarm's drill cannot set a limit of 0.01 US dollars."
  }
}

# The drift check reads every root the state bucket holds a key for, as the one role that may
# read state without applying it. infra/modules/drift/tests holds its trust, its alarms and
# its pages.
run "the_drift_check_reads_every_paper_root_and_alone_beside_the_owner_and_appliers_touches_state" {
  command = plan

  assert {
    condition = jsondecode(module.drift.policy).Statement[0].Resource == flatten([for k in ["bootstrap", "bucket", "paper", "paper-vm"] : [
      "arn:aws:s3:::example-state/${k}/terraform.tfstate",
      "arn:aws:s3:::example-state/${k}/terraform.tfstate.tflock",
    ]])
    error_message = "The drift role does not read exactly each paper root's state and lock file."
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
        "arn:aws:iam::000000000000:role/ithildin-paper-apply",
        "arn:aws:iam::000000000000:role/ithildin-paper-vm-change",
        "arn:aws:iam::000000000000:role/ithildin-paper-drift",
      ] } }
    }]
    error_message = "Paper's state bucket admits someone other than the owner, the roles that apply its roots and the drift role."
  }

  assert {
    condition = jsondecode(aws_sns_topic_policy.alarms.policy).Statement[1] == {
      Sid       = "AdmitTheDriftChecksAlarms"
      Effect    = "Allow"
      Principal = { Service = "cloudwatch.amazonaws.com" }
      Action    = "SNS:Publish"
      Resource  = "arn:aws:sns:us-east-1:000000000000:ithildin-paper-alarms"
      Condition = {
        StringEquals = { "aws:SourceAccount" = "000000000000" }
        ArnEquals    = { "aws:SourceArn" = [for page in ["found", "silent"] : "arn:aws:cloudwatch:us-east-1:000000000000:alarm:ithildin-paper-drift-${page}"] }
      }
    }
    error_message = "Paper's alarm topic does not admit the drift check's two alarms by name, second after the budgets."
  }
}

run "every_policy_fits_iams_size_limits_with_the_longest_bucket_names" {
  command = plan

  variables {
    state_bucket = "s123456789012345678901234567890123456789012345678901234567890ab"
    lake_bucket  = "l123456789012345678901234567890123456789012345678901234567890ab"
  }

  assert {
    condition = alltrue([for p in concat(
      [aws_iam_role_policy.apply.policy, aws_iam_role_policy.vm.policy, aws_iam_role_policy.image.policy, aws_iam_role_policy.vm_change[0].policy, aws_iam_role_policy.promotion[0].policy, module.drift.policy],
      [for v in values(aws_iam_role_policy.process) : v.policy],
    ) : length(replace(p, "/\\s/", "")) <= 10240])
    error_message = "A paper role's inline policy passes IAM's 10,240 characters."
  }

  assert {
    condition     = length(replace(aws_iam_policy.vm_change[0].policy, "/\\s/", "")) <= 6144
    error_message = "Paper's VM change role's managed policy passes IAM's 6,144 characters."
  }
}

run "each_container_has_a_restart_switch_written_on" {
  command = plan

  assert {
    condition = { for k, p in aws_ssm_parameter.restart : k => [p.name, p.type, p.value] } == {
      for c in ["supervisor", "data", "alpha", "cost", "risk", "portfolio", "execution", "monitoring", "forwarder"] :
      c => ["/ithildin/paper/restart/${c}", "String", "on"]
    }
    error_message = "A container's restart switch is missing, named elsewhere, or not written on."
  }
}
