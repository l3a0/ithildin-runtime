# The drift check's role, report and alarms, from infra/modules/drift, and the state bucket's
# policy, which admits only the principals that plan, apply or check the environment's roots.
#
# The check reads every root the environment's state bucket holds a key for: this one, the
# bucket's, the environment's own, and, where a VM change role applies the VM apart from the
# apply role, as on paper, the VM's. The owner applies the bootstrap and bucket roots from the
# laptop and no workflow plans them, so a change by hand there is the likeliest to go unseen.

locals {
  # Each root's key in the state bucket, which each root's backend block names.
  state_keys = concat(
    ["bootstrap/terraform.tfstate", "bucket/terraform.tfstate", "${local.environment}/terraform.tfstate"],
    var.apply_changes_vm ? [] : ["${local.environment}-vm/terraform.tfstate"],
  )

  owner_role = "${local.role_arn}/OrganizationAccountAccessRole"
  drift_role = "${local.role_arn}/ithildin-${local.environment}-drift"

  # Who may touch the state bucket at all: the owner, who applies the bootstrap and bucket
  # roots, the apply role and the VM change role, which apply the others, and the drift
  # check, which reads them. No operator other than the owner exists yet.
  state_principals = concat(
    [local.owner_role, "${local.role_arn}/ithildin-${local.environment}-apply"],
    var.apply_changes_vm ? [] : ["${local.role_arn}/ithildin-${local.environment}-vm-change"],
    [local.drift_role],
  )
}

module "drift" {
  source = "../drift"

  environment          = local.environment
  account_id           = local.account_id
  state_bucket         = var.state_bucket
  state_keys           = local.state_keys
  data_bucket          = local.bucket_name
  log_groups           = [local.host_log_group, local.image_log_group]
  alarm_topic_arn      = aws_sns_topic.alarms.arn
  push_destination_arn = var.push_destination_arn
  route_boundary_arn   = aws_iam_policy.route_boundary.arn

  # It changes no VM and passes no role, as every role here but the VM change credential.
  refusals = concat([local.refuse_passing, local.refuse_vm_changes], local.refusals)

  depends_on = [aws_iam_openid_connect_provider.github]
}

# Every principal the list above leaves out is refused every call on the bucket and its keys,
# its own reads and lists included. The bucket names no principal, so it needs none of them
# to exist when it is applied.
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
