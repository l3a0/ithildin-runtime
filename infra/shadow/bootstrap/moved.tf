# Each resource this configuration held before infra/modules/bootstrap existed, carried to
# its address in the module, so the owner's first apply after the move plans no change. The
# deploy role, its policy and the apply role's managed policy are counted in the module,
# because paper has none, so shadow's take index 0. These stay for as long as any state that
# predates the move can be read: a moved block removed before then makes that state's next
# apply destroy and recreate every role.

moved {
  from = aws_s3_bucket.state
  to   = module.bootstrap.aws_s3_bucket.state
}

moved {
  from = aws_s3_bucket_versioning.state
  to   = module.bootstrap.aws_s3_bucket_versioning.state
}

moved {
  from = aws_iam_openid_connect_provider.github
  to   = module.bootstrap.aws_iam_openid_connect_provider.github
}

moved {
  from = aws_sns_topic.alarms
  to   = module.bootstrap.aws_sns_topic.alarms
}

moved {
  from = aws_sns_topic_policy.alarms
  to   = module.bootstrap.aws_sns_topic_policy.alarms
}

moved {
  from = aws_budgets_budget.monthly
  to   = module.bootstrap.aws_budgets_budget.monthly
}

moved {
  from = aws_iam_policy.schedule_boundary
  to   = module.bootstrap.aws_iam_policy.schedule_boundary
}

moved {
  from = aws_iam_policy.route_boundary
  to   = module.bootstrap.aws_iam_policy.route_boundary
}

moved {
  from = aws_iam_role.apply
  to   = module.bootstrap.aws_iam_role.apply
}

moved {
  from = aws_iam_role_policy.apply
  to   = module.bootstrap.aws_iam_role_policy.apply
}

moved {
  from = aws_iam_policy.apply_vm
  to   = module.bootstrap.aws_iam_policy.apply_vm[0]
}

moved {
  from = aws_iam_role.deploy
  to   = module.bootstrap.aws_iam_role.deploy[0]
}

moved {
  from = aws_iam_role_policy.deploy
  to   = module.bootstrap.aws_iam_role_policy.deploy[0]
}

moved {
  from = aws_iam_role.vm
  to   = module.bootstrap.aws_iam_role.vm
}

moved {
  from = aws_iam_instance_profile.vm
  to   = module.bootstrap.aws_iam_instance_profile.vm
}

moved {
  from = aws_iam_role_policy.vm
  to   = module.bootstrap.aws_iam_role_policy.vm
}

moved {
  from = aws_iam_service_linked_role.autoscaling
  to   = module.bootstrap.aws_iam_service_linked_role.autoscaling
}

moved {
  from = aws_iam_role.process
  to   = module.bootstrap.aws_iam_role.process
}

moved {
  from = aws_iam_role_policy.process
  to   = module.bootstrap.aws_iam_role_policy.process
}

moved {
  from = aws_iam_role_policies_exclusive.each
  to   = module.bootstrap.aws_iam_role_policies_exclusive.each
}

moved {
  from = aws_iam_role_policy_attachments_exclusive.each
  to   = module.bootstrap.aws_iam_role_policy_attachments_exclusive.each
}
