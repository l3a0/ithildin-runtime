# The drift check's role, report and alarms, from infra/modules/drift, and the state bucket's
# policy, which admits only the principals that plan, apply or check test's roots. The role is
# test's read-only plan credential, which the owner's ruling of 2026-11-11 ties to the drift
# check. Test has no push topic, so its two alarms email through the alarm topic alone.

locals {
  owner_role = "arn:aws:iam::${local.account_id}:role/OrganizationAccountAccessRole"
  drift_role = "arn:aws:iam::${local.account_id}:role/ithildin-test-drift"

  # Who may touch the state bucket at all: the owner, who applies this root, the apply role,
  # which applies infra/test, and the drift check, which reads both.
  state_principals = [local.owner_role, "arn:aws:iam::${local.account_id}:role/ithildin-test-apply", local.drift_role]
}

module "drift" {
  source = "../../modules/drift"

  environment     = "test"
  account_id      = local.account_id
  state_bucket    = var.state_bucket
  state_keys      = ["bootstrap/terraform.tfstate", "test/terraform.tfstate"]
  data_bucket     = local.test_bucket
  alarm_topic_arn = aws_sns_topic.alarms.arn

  # Test holds no broker key, and its account refuses every role the key all the same, by
  # 07-deployment.md's "What guards the key inside each environment's account".
  refusals = [
    {
      Sid      = "RefuseTheBrokerKey"
      Effect   = "Deny"
      Action   = ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParameterHistory"]
      Resource = [local.broker_key]
    },
    {
      Sid      = "RefusePassingRoles"
      Effect   = "Deny"
      Action   = ["iam:PassRole"]
      Resource = ["*"]
    },
    {
      Sid         = "RefuseOtherAccountsRoles"
      Effect      = "Deny"
      Action      = ["sts:AssumeRole"]
      NotResource = ["arn:aws:iam::${local.account_id}:role/*"]
    },
  ]

  depends_on = [aws_iam_openid_connect_provider.github]
}

resource "aws_s3_bucket_policy" "state" {
  bucket = aws_s3_bucket.state.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "RefuseEveryoneButThoseWhoPlanApplyOrCheck"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = ["arn:aws:s3:::${var.state_bucket}", "arn:aws:s3:::${var.state_bucket}/*"]
      Condition = { StringNotLike = { "aws:PrincipalArn" = local.state_principals } }
    }]
  })
}

output "drift_role_arn" {
  description = "The drift check's role, for the test-drift environment's AWS_TEST_DRIFT_ROLE_ARN secret and infra/test's admission of it to the test bucket's settings."
  value       = module.drift.role_arn
}
