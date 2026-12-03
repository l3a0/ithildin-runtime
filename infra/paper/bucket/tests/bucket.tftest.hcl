# Plan-mode checks on paper's bucket, against literals. Every run plans, because test
# cleanup cannot destroy a prevent_destroy resource.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "000000000000"
    }
  }
}

run "the_bucket_policy_is_exactly_the_reviewed_document" {
  command = plan

  # tests/paper-bucket-policy.json is paper's whole policy, written out and reviewed
  # against 07-deployment.md's "What the bucket's policy refuses, and to whom".
  # tests/test_shadow_bootstrap.py holds it equal to shadow's with shadow's names made
  # paper's, apart from the roles it admits.
  assert {
    condition     = jsondecode(module.bucket.policy) == jsondecode(file("${path.module}/tests/paper-bucket-policy.json"))
    error_message = "Paper's bucket policy differs from tests/paper-bucket-policy.json. Read the change against 07-deployment.md's table of refusals before updating the file."
  }
}

run "the_bucket_keeps_its_records" {
  command = plan

  assert {
    condition = module.bucket.settings == {
      object_lock_enabled     = true
      versioning              = "Enabled"
      object_lock             = "Enabled"
      sse_algorithm           = "AES256"
      block_public_acls       = true
      block_public_policy     = true
      ignore_public_acls      = true
      restrict_public_buckets = true
      object_ownership        = "BucketOwnerEnforced"
      eventbridge             = true
    }
    error_message = "Paper's bucket is not versioned, locked, encrypted, private and sending its events to EventBridge."
  }

  assert {
    condition = jsonencode(module.bucket.lifecycle_rules) == jsonencode([
      { id = "expire-heartbeats", status = "Enabled", prefix = "heartbeats/", current = 7, marker = false, noncurrent = 1, uploads = null },
      { id = "expire-old-lease-versions", status = "Enabled", prefix = "leases/", current = null, marker = null, noncurrent = 1, uploads = null },
      { id = "abort-unfinished-uploads", status = "Enabled", prefix = "", current = null, marker = null, noncurrent = null, uploads = 1 },
    ])
    error_message = "Paper's lifecycle does more than expire heartbeats and old lease versions and abort unfinished uploads."
  }
}
