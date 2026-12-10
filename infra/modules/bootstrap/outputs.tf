output "alarm_topic_arn" {
  description = "The account's one alarm topic, which the budget alarm publishes to and the owner subscribes an address to by hand."
  value       = aws_sns_topic.alarms.arn
}

output "apply_role_arn" {
  description = "The apply role's ARN, for the GitHub environment's apply role secret."
  value       = aws_iam_role.apply.arn
}

output "vm_change_role_arn" {
  description = "The VM change role's ARN, for the <environment>-vm GitHub environment's VM change role secret, or null where the apply role changes the VM, as on shadow."
  value       = one(aws_iam_role.vm_change[*].arn)
}

output "deploy_role_arn" {
  description = "The deploy role's ARN, for the GitHub environment's deploy role secret, or null where the environment has no deploy role."
  value       = one(aws_iam_role.deploy[*].arn)
}

output "data_role_arn" {
  description = "The data worker's role, which marketlake's RUNTIME_READERS secret and live.tfvars name for the environment."
  value       = aws_iam_role.process["data"].arn
}

output "schedule_boundary_arn" {
  description = "The boundary the session-ready check's schedule role must take, which the environment hands infra/modules/session_ready."
  value       = aws_iam_policy.schedule_boundary.arn
}

output "route_boundary_arn" {
  description = "The boundary the session-ready check's route role must take, which the environment hands infra/modules/session_ready."
  value       = aws_iam_policy.route_boundary.arn
}

output "promotion_role_arn" {
  description = "The promotion role's ARN, for the promotion GitHub environment's AWS_<ENVIRONMENT>_PROMOTION_ROLE_ARN secret and the source environment's bucket, or null where no environment promotes into this one."
  value       = one(aws_iam_role.promotion[*].arn)
}

output "drift_role_arn" {
  description = "The drift check's role, for the <environment>-drift GitHub environment's AWS_<ENVIRONMENT>_DRIFT_ROLE_ARN secret and the bucket root's configuration readers."
  value       = module.drift.role_arn
}
