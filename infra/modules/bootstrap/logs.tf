# The environment's two log groups, each made here with its end date, so no writer makes one
# and none outlives its use. The owner applies them with the rest of the bootstrap, as the drift
# check's group is applied, so the apply role holds no log grant.
#
# 1. /ithildin/<environment>/host holds each line a platform unit writes to the host's journal,
#    which the log shipper, host/ithildin_provision.py's `ship`, writes under its own role, in
#    a stream per unit and boot. In the group the shipper can only create streams and write, so
#    no writer can change or delete a line or the group's retention. It is to save the lines the
#    group refuses in the environment's bucket, under its own prefix, until the group takes
#    them, as #972 builds. Only the owner reads the group until an operator principal exists.
# 2. /aws/imagebuilder/ithildin-<environment>-vm holds each image build's log, which
#    infra/modules/vm's image names, so a new image key makes no new group.
#
# Each line is diagnostic data, whose owner is the owner, and which ends after
# `log_retention_days`, as design.md's rule that every class of derived data has an owner and
# an end date asks.

locals {
  host_log_group  = "/ithildin/${local.environment}/host"
  image_log_group = "/aws/imagebuilder/ithildin-${local.environment}-vm"
  log_tags        = { "ithildin:owner" = "owner", "ithildin:data" = "diagnostic" }
}

resource "aws_cloudwatch_log_group" "host" {
  name              = local.host_log_group
  retention_in_days = var.log_retention_days
  tags              = local.log_tags
}

resource "aws_cloudwatch_log_group" "image" {
  name              = local.image_log_group
  retention_in_days = var.log_retention_days
  tags              = local.log_tags
}
