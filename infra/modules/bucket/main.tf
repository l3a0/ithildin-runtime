# A runtime bucket: versioned, Object Lock enabled at creation, encrypted with S3's
# managed key, sending its events to EventBridge, and carrying the policy statements of
# docs/architecture/07-deployment.md's "What the bucket's policy refuses, and to whom".
# Every environment's bucket is meant to come from this module, so the suites that run
# against the test bucket meet the statements production uses. Who the statements name,
# the retention cap and the lifecycle are inputs.
#
# Rule 4's refusal of every principal but the owner on accounts/<account>/caps.json and
# accounts/<account>/releases/ is here, with who it exempts as caps_writer_arns, so the
# test bucket runs it too. The same principals alone may write the strategies' pin and the
# bundles it names. One refusal the docs promise is not carried here yet: live's
# limit on the approved drill role, which may delete the switch only with If-Match and
# never a version. switch_clearer_arns exempts a principal from both. This module gains
# it, with who it names as an input, before live's bucket stores anything.
# #11 also weighs a refusal of a create-only write that carries no retention date, the
# one control that holds against a lifecycle rule.
#
# A multipart upload under a create-only prefix, runs/, journal/, sim/, release/deploys/,
# each halts folder, each samples folder, drills/ and release/bundles/, is refused at its
# start, because its first requests cannot carry If-None-Match.
#
# A read from another account, such as paper's promotion role reading shadow's records,
# needs an Allow here as well as in the reader's own policy, so cross_account_reads adds one
# for the keys it names and nothing else.
#
# A configuration reader, the drift check's role, is admitted to the bucket and refused every
# call but the reads of the bucket's own settings and the list of its keys, which S3 asks of a
# read of whether the bucket exists. So it reads no stored object and changes nothing.
#
# The policy is a jsonencode() literal rather than an aws_iam_policy_document, because
# under tofu test's mock provider that data source returns a random string and no test
# could read the statements.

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
  bucket_arn = "arn:aws:s3:::${var.name}"
  objects    = "${local.bucket_arn}/*"

  # The prefixes nobody may rewrite or delete, but for the owner's plain delete under
  # runs/ below: a run's records, the journal, the simulated broker's accounts, the deploy
  # records, every halt, an account's and a strategy's, since `*` in an ARN also matches
  # `/`, each registered sample's opening and its end, which say whether a sample is open,
  # and each drill's record, which a gate reads.
  create_only = [
    for prefix in [
      "runs", "journal", "sim", "release/deploys", "accounts/*/halts", "accounts/*/samples", "drills",
    ] : "${local.bucket_arn}/${prefix}/*"
  ]

  # A strategy bundle, which its own SHA-256 names, so nobody writes over one either. It is not
  # in the list above, whose deletes are refused to everyone, because the owner may delete one.
  bundles = "${local.bucket_arn}/release/bundles/*"

  # One exception to the refused delete: the owner may make a plain delete under runs/,
  # so a record that a compromised VM wrote ahead for a later session can be kept from
  # being read as that session's own, and so `ithildin run unhalt` can remove what a run's
  # false halt caused. The delete leaves a delete marker and keeps the
  # version: no principal may delete a version, and on a bucket not marked regenerable the
  # lifecycle precondition below refuses any rule that would expire one under runs/. No write there sets a retention date yet,
  # as #11 weighs, so these two are what keep it.
  runs = "${local.bucket_arn}/runs/*"

  people = concat(var.owner_principal_arns, var.operator_principal_arns)

  # The only calls a configuration reader may make: the bucket's settings, each of which a
  # plan of this module reads, and the list of its keys. No action here reads or writes an
  # object, and each names the bucket alone as its resource.
  configuration_reads = [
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

  # A statement refused to every principal but those named. An empty list refuses
  # everyone, since IAM refuses a condition with no values.
  all_but = {
    switch   = var.switch_clearer_arns
    stop     = var.stop_clearer_arns
    off      = var.off_switch_clearer_arns
    caps     = var.caps_writer_arns
    pause    = var.promotion_pause_writer_arns
    settings = var.settings_principal_arns
    runs     = var.owner_principal_arns
  }
  all_but_condition = {
    for name, arns in local.all_but :
    name => length(arns) > 0 ? { Condition = { StringNotLike = { "aws:PrincipalArn" = arns } } } : {}
  }

  statements = concat(
    [
      {
        Sid       = "RefuseUnlistedPrincipals"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [local.bucket_arn, local.objects]
        Condition = {
          StringNotLike = { "aws:PrincipalArn" = concat(var.allowed_principal_arns, var.configuration_reader_arns) }
        }
      },
      {
        Sid       = "RefuseCreateOnlyWritesWithoutIfNoneMatch"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = concat(local.create_only, [local.bundles])
        Condition = { Null = { "s3:if-none-match" = "true" } }
      },
      {
        Sid       = "RefuseCreateOnlyDeletes"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:DeleteObject", "s3:DeleteObjectVersion"]
        Resource  = [for r in local.create_only : r if r != local.runs]
      },
      {
        Sid       = "RefuseRunVersionDeletes"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:DeleteObjectVersion"
        Resource  = [local.runs]
      },
      merge({
        Sid       = "RefuseRunDeletesButTheOwners"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:DeleteObject"
        Resource  = [local.runs]
      }, local.all_but_condition.runs),
      {
        Sid       = "RefuseLeaseDeletes"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:DeleteObject", "s3:DeleteObjectVersion"]
        Resource  = ["${local.bucket_arn}/leases/*"]
      },
    ],
    [for s in [
      {
        Sid       = "RefuseRuntimeLeaseWritesWithNeitherCondition"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = ["${local.bucket_arn}/leases/*"]
        Condition = {
          Null    = { "s3:if-none-match" = "true", "s3:if-match" = "true" }
          ArnLike = { "aws:PrincipalArn" = var.runtime_principal_arns }
        }
      },
      {
        Sid         = "RefuseRuntimeWritesWithoutIfNoneMatch"
        Effect      = "Deny"
        Principal   = "*"
        Action      = "s3:PutObject"
        NotResource = ["${local.bucket_arn}/leases/*"]
        Condition = {
          Null    = { "s3:if-none-match" = "true" }
          ArnLike = { "aws:PrincipalArn" = var.runtime_principal_arns }
        }
      },
      {
        Sid       = "RefuseRuntimeDeletes"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:DeleteObject", "s3:DeleteObjectVersion"]
        Resource  = [local.objects]
        Condition = { ArnLike = { "aws:PrincipalArn" = var.runtime_principal_arns } }
      },
    ] : s if length(var.runtime_principal_arns) > 0],
    [for s in [
      {
        Sid       = "RefusePeoplesAccountLeaseWritesWithoutIfMatch"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = ["${local.bucket_arn}/leases/accounts/*"]
        Condition = {
          Null    = { "s3:if-match" = "true" }
          ArnLike = { "aws:PrincipalArn" = local.people }
        }
      },
    ] : s if length(local.people) > 0],
    [for s in [
      {
        Sid       = "RefuseOperatorVersionDeletes"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:DeleteObjectVersion"
        Resource  = [local.objects]
        Condition = { ArnLike = { "aws:PrincipalArn" = var.operator_principal_arns } }
      },
    ] : s if length(var.operator_principal_arns) > 0],
    [
      merge({
        Sid       = "RefuseSwitchDeletes"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:DeleteObject", "s3:DeleteObjectVersion"]
        Resource  = ["${local.bucket_arn}/accounts/*/switch.json"]
      }, local.all_but_condition.switch),
      merge({
        Sid       = "RefuseLossStopDeletes"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:DeleteObject", "s3:DeleteObjectVersion"]
        Resource  = ["${local.bucket_arn}/accounts/*/stop.json"]
      }, local.all_but_condition.stop),
      merge({
        Sid       = "RefuseOffSwitchDeletes"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:DeleteObject", "s3:DeleteObjectVersion"]
        Resource  = ["${local.bucket_arn}/accounts/*/strategies/*/off.json"]
      }, local.all_but_condition.off),
      {
        # A release blob is named by its own SHA-256 and a journaled clear reads it again at
        # every view, so no principal destroys a version of one. The owner revokes a release
        # with a plain delete, which leaves the version to copy back.
        Sid       = "RefuseReleaseVersionDeletes"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:DeleteObjectVersion"
        Resource  = ["${local.bucket_arn}/accounts/*/releases/*"]
      },
      merge({
        # Raising a cap raises a capital limit, which hard limit 1 keeps for the owner, and
        # copying an older version back is a PutObject too.
        Sid       = "RefuseCapsAndReleaseWrites"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion"]
        Resource = [
          "${local.bucket_arn}/accounts/*/caps.json",
          "${local.bucket_arn}/accounts/*/releases/*",
        ]
      }, local.all_but_condition.caps),
      merge({
        # A bundle's strategies are code an environment runs, and no attestation covers one, so
        # the pin alone says which runs. No role writes either key. The pin that names the
        # image, release/pin.json, is the deploy and promotion roles' and is not here.
        Sid       = "RefuseStrategyPinAndBundleWrites"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion"]
        Resource  = ["${local.bucket_arn}/release/bundle.json", local.bundles]
      }, local.all_but_condition.caps),
      merge({
        # A pause on promotion refuses every promotion while it stands, so whoever may
        # write or delete it decides when paper takes a new release. It sits outside the
        # create-only prefixes so that it can be lifted. Only paper's promotion job reads it,
        # and the statement stands in every bucket, which keeps the policies alike.
        Sid       = "RefusePromotionPauseWrites"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion"]
        Resource  = ["${local.bucket_arn}/release/promotion-pause.json"]
      }, local.all_but_condition.pause),
      merge({
        Sid       = "RefuseSettingsChanges"
        Effect    = "Deny"
        Principal = "*"
        # The four settings 07-deployment.md names, and the four more this module sets
        # itself: encryption, replication, ownership and the public access block.
        Action = [
          "s3:PutBucketPolicy",
          "s3:DeleteBucketPolicy",
          "s3:PutBucketVersioning",
          "s3:PutBucketObjectLockConfiguration",
          "s3:PutLifecycleConfiguration",
          "s3:PutBucketNotification",
          "s3:PutEncryptionConfiguration",
          "s3:PutReplicationConfiguration",
          "s3:PutBucketOwnershipControls",
          "s3:PutBucketPublicAccessBlock",
        ]
        Resource = [local.bucket_arn]
      }, local.all_but_condition.settings),
    ],
    [for s in [
      {
        Sid       = "RefuseRetentionPastTheCap"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:PutObject", "s3:PutObjectRetention"]
        Resource  = [local.objects]
        Condition = {
          NumericGreaterThan = { "s3:object-lock-remaining-retention-days" = tostring(var.max_retention_days) }
        }
      },
    ] : s if var.max_retention_days != null],
    flatten([for g in var.cross_account_reads : [
      {
        Sid       = "${g.sid}List"
        Effect    = "Allow"
        Principal = { AWS = g.principal_arns }
        Action    = "s3:ListBucket"
        Resource  = [local.bucket_arn]
      },
      {
        Sid       = "${g.sid}Read"
        Effect    = "Allow"
        Principal = { AWS = g.principal_arns }
        Action    = "s3:GetObject"
        Resource  = [for k in g.keys : "${local.bucket_arn}/${k}"]
      },
    ] if length(g.principal_arns) > 0]),
    [for s in [
      {
        Sid       = "RefuseConfigurationReadersAllButTheSettingsReads"
        Effect    = "Deny"
        Principal = "*"
        NotAction = local.configuration_reads
        Resource  = [local.bucket_arn, local.objects]
        Condition = { ArnLike = { "aws:PrincipalArn" = var.configuration_reader_arns } }
      },
    ] : s if length(var.configuration_reader_arns) > 0],
  )
}

resource "aws_s3_bucket" "this" {
  bucket              = var.name
  object_lock_enabled = true


  # A plan that destroys the bucket fails while this stays in the code. A commit that
  # drops the module call drops this too, so #32's plan check, which fails such a plan
  # whether or not the block is still there, is what guards a runtime bucket. Retiring
  # test removes the bucket from state instead, as docs/what-a-person-runs.md says.
  lifecycle {
    prevent_destroy = true

    # A bucket marked regenerable must be one its lifecycle can empty, so no write may
    # lock a version there for more than a day.
    precondition {
      condition     = !var.regenerable_only || (var.max_retention_days != null && try(var.max_retention_days <= 1, false))
      error_message = "A bucket marked regenerable must cap retention at one day or less, so its lifecycle can always empty it."
    }
  }
}

resource "aws_s3_bucket_versioning" "this" {
  bucket = aws_s3_bucket.this.id

  versioning_configuration {
    status = "Enabled"
  }
}

# Object Lock with no default retention: each write that needs a retention date sets
# its own mode and date. Live's writes use compliance mode, under design.md's
# "Rule 1: Object Lock and the lifecycle rules", and the test bucket's use governance
# mode.
resource "aws_s3_bucket_object_lock_configuration" "this" {
  bucket              = aws_s3_bucket.this.id
  object_lock_enabled = "Enabled"

  depends_on = [aws_s3_bucket_versioning.this]
}

resource "aws_s3_bucket_server_side_encryption_configuration" "this" {
  bucket = aws_s3_bucket.this.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "this" {
  bucket                  = aws_s3_bucket.this.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "this" {
  bucket = aws_s3_bucket.this.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_notification" "this" {
  bucket      = aws_s3_bucket.this.id
  eventbridge = true
}

resource "aws_s3_bucket_lifecycle_configuration" "this" {
  count  = length(var.lifecycle_rules) > 0 ? 1 : 0
  bucket = aws_s3_bucket.this.id

  # A bucket policy cannot stop a lifecycle rule, and a version nobody locked has no
  # other protection. So on a bucket that holds recorded data the lifecycle may do only
  # what design.md's "Rule 1: Object Lock and the lifecycle rules" lists: expire
  # heartbeats, expire the noncurrent versions under leases/, and abort unfinished
  # uploads. Every other rule is refused. Only a bucket whose every blob is regenerable,
  # such as test's, skips this.
  lifecycle {
    precondition {
      condition = var.regenerable_only || alltrue([
        for r in var.lifecycle_rules :
        startswith(r.prefix, "heartbeats/") ||
        (startswith(r.prefix, "leases/") && r.expire_current_days == null && !r.expire_old_delete_marker) ||
        (r.expire_current_days == null && r.expire_noncurrent_days == null && !r.expire_old_delete_marker)
      ])
      error_message = "A lifecycle rule would expire recorded data. On a bucket not marked regenerable, a rule may only expire heartbeats under heartbeats/, expire noncurrent versions under leases/, or abort unfinished uploads."
    }
  }

  dynamic "rule" {
    for_each = var.lifecycle_rules
    content {
      id     = rule.value.id
      status = "Enabled"

      filter {
        prefix = rule.value.prefix
      }

      dynamic "expiration" {
        for_each = rule.value.expire_current_days != null ? [rule.value.expire_current_days] : []
        content {
          days = expiration.value
        }
      }

      dynamic "expiration" {
        for_each = rule.value.expire_old_delete_marker ? [true] : []
        content {
          expired_object_delete_marker = true
        }
      }

      dynamic "noncurrent_version_expiration" {
        for_each = rule.value.expire_noncurrent_days != null ? [rule.value.expire_noncurrent_days] : []
        content {
          noncurrent_days = noncurrent_version_expiration.value
        }
      }

      dynamic "abort_incomplete_multipart_upload" {
        for_each = rule.value.abort_incomplete_upload != null ? [rule.value.abort_incomplete_upload] : []
        content {
          days_after_initiation = abort_incomplete_multipart_upload.value
        }
      }
    }
  }

  depends_on = [aws_s3_bucket_versioning.this]
}

resource "aws_s3_bucket_policy" "this" {
  bucket = aws_s3_bucket.this.id
  policy = jsonencode({ Version = "2012-10-17", Statement = local.statements })

  depends_on = [aws_s3_bucket_public_access_block.this]
}
