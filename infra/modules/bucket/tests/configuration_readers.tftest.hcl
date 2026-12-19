# A configuration reader, the drift check's role, is admitted to the bucket and refused every
# call but the reads of its settings and the list of its keys, so it reads no stored object.

mock_provider "aws" {}

variables {
  name                        = "example-runtime"
  allowed_principal_arns      = ["arn:aws:iam::000000000000:role/runtime"]
  runtime_principal_arns      = ["arn:aws:iam::000000000000:role/runtime"]
  settings_principal_arns     = ["arn:aws:iam::000000000000:role/owner"]
  owner_principal_arns        = ["arn:aws:iam::000000000000:role/owner"]
  switch_clearer_arns         = ["arn:aws:iam::000000000000:role/owner"]
  stop_clearer_arns           = ["arn:aws:iam::000000000000:role/owner"]
  off_switch_clearer_arns     = ["arn:aws:iam::000000000000:role/owner"]
  caps_writer_arns            = ["arn:aws:iam::000000000000:role/owner"]
  promotion_pause_writer_arns = ["arn:aws:iam::000000000000:role/owner"]
  floor_writer_arns           = ["arn:aws:iam::000000000000:role/owner"]
  lifecycle_rules             = []
}

run "a_reader_is_admitted_and_refused_every_call_but_the_settings_reads" {
  command = plan

  variables {
    configuration_reader_arns = ["arn:aws:iam::000000000000:role/example-drift"]
  }

  assert {
    condition = contains(
      jsondecode(aws_s3_bucket_policy.this.policy).Statement[0].Condition.StringNotLike["aws:PrincipalArn"],
      "arn:aws:iam::000000000000:role/example-drift",
    )
    error_message = "The configuration reader is not admitted to the bucket."
  }

  assert {
    condition = [for s in jsondecode(aws_s3_bucket_policy.this.policy).Statement : s if s.Sid == "RefuseConfigurationReadersAllButTheSettingsReads"] == [{
      Sid       = "RefuseConfigurationReadersAllButTheSettingsReads"
      Effect    = "Deny"
      Principal = "*"
      NotAction = [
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
      Resource  = ["arn:aws:s3:::example-runtime", "arn:aws:s3:::example-runtime/*"]
      Condition = { ArnLike = { "aws:PrincipalArn" = ["arn:aws:iam::000000000000:role/example-drift"] } }
    }]
    error_message = "The configuration reader may make a call other than the reads of the bucket's settings."
  }
}

run "with_no_reader_the_policy_names_none" {
  command = plan

  assert {
    condition = (
      jsondecode(aws_s3_bucket_policy.this.policy).Statement[0].Condition.StringNotLike["aws:PrincipalArn"] == ["arn:aws:iam::000000000000:role/runtime"]
      && length([for s in jsondecode(aws_s3_bucket_policy.this.policy).Statement : s if s.Sid == "RefuseConfigurationReadersAllButTheSettingsReads"]) == 0
    )
    error_message = "With no configuration reader, the policy changes."
  }
}

# A reader whose name holds a wildcard would refuse every role but the settings reads,
# the journal's and the capture's writes among them.
run "a_reader_whose_name_holds_a_wildcard_is_refused" {
  command = plan

  variables {
    configuration_reader_arns = ["arn:aws:iam::000000000000:role/*"]
  }

  expect_failures = [var.configuration_reader_arns]
}

run "a_reader_that_is_not_a_role_is_refused" {
  command = plan

  variables {
    configuration_reader_arns = ["*"]
  }

  expect_failures = [var.configuration_reader_arns]
}
