output "role_arn" {
  description = "The drift role's ARN, for the <environment>-drift GitHub environment's AWS_<ENVIRONMENT>_DRIFT_ROLE_ARN secret, the state bucket's policy and the data bucket's configuration readers."
  value       = aws_iam_role.drift.arn
}

output "policy" {
  description = "The drift role's inline policy, which the callers' tests hold whole."
  value       = aws_iam_role_policy.drift.policy
}

output "log_group" {
  description = "The log group each run's report goes to."
  value       = aws_cloudwatch_log_group.report.name
}

output "bound_seconds" {
  description = "The missing-result bound, from infra/drift.json, which the silent alarm's hourly periods span."
  value       = local.bound_second
}

output "pages" {
  description = "Each alarm's page, by its key, as the lines its description and its push carry."
  value       = local.pages
}

output "topic_statement" {
  description = "The statement the caller's alarm topic policy adds, admitting the drift check's two alarms alone."
  value = {
    Sid       = "AdmitTheDriftChecksAlarms"
    Effect    = "Allow"
    Principal = { Service = "cloudwatch.amazonaws.com" }
    Action    = "SNS:Publish"
    Resource  = var.alarm_topic_arn
    Condition = {
      StringEquals = { "aws:SourceAccount" = var.account_id }
      ArnEquals    = { "aws:SourceArn" = local.alarm_arns }
    }
  }
}
