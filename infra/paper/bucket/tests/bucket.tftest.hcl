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

# Execution's role may create the account's kill switch, which its pull for an order or fill
# the platform did not send makes (#659), and may never write over one. This bucket refuses
# every runtime write that carries no If-None-Match, wherever it lands but under leases/, so
# a write over the switch with If-Match on the tag it read, as the ithildin tool's own
# rewrite carries, is refused to execution, and a person's pull stands.
run "execution_may_create_the_switch_and_is_refused_a_write_over_it" {
  command = plan

  assert {
    condition = length([
      for s in jsondecode(module.bucket.policy).Statement : s
      if s.Effect == "Deny"
      && s.Action == "s3:PutObject"
      && try(s.Condition.Null["s3:if-none-match"], "") == "true"
      && !can(s.Condition.Null["s3:if-match"])
      && contains(try(s.Condition.ArnLike["aws:PrincipalArn"], []), "arn:aws:iam::000000000000:role/ithildin-paper-execution")
      && can(s.NotResource)
      && !anytrue([
        for r in try(s.NotResource, []) :
        # Each pattern read as S3 reads one, where `*` matches any characters and `?` one. A policy
        # variable, which IAM fills in at request time, counts as matching the switch.
        can(regex("\\$\\{", r)) || can(regex("^${replace(replace(replace(r, ".", "\\."), "*", ".*"), "?", ".")}$", "arn:aws:s3:::ithildin-runtime-paper/accounts/paper1/switch.json"))
      ])
    ]) == 1
    error_message = "No refusal of execution's write over the kill switch without If-None-Match stands, so a write with If-Match could drop a person's pull."
  }
}
