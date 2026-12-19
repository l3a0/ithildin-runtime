# Plan-mode checks on shadow's bucket, against literals. Every run plans, because test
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

  # tests/shadow-bucket-policy.json is shadow's whole policy, written out and reviewed
  # against 07-deployment.md's "What the bucket's policy refuses, and to whom".
  assert {
    condition     = jsondecode(module.bucket.policy) == jsondecode(file("${path.module}/tests/shadow-bucket-policy.json"))
    error_message = "Shadow's bucket policy differs from tests/shadow-bucket-policy.json. Read the change against 07-deployment.md's table of refusals before updating the file."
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
    error_message = "Shadow's bucket is not versioned, locked, encrypted, private and sending its events to EventBridge."
  }

  assert {
    condition = jsonencode(module.bucket.lifecycle_rules) == jsonencode([
      { id = "expire-heartbeats", status = "Enabled", prefix = "heartbeats/", current = 7, marker = false, noncurrent = 1, uploads = null },
      { id = "expire-old-lease-versions", status = "Enabled", prefix = "leases/", current = null, marker = null, noncurrent = 1, uploads = null },
      { id = "abort-unfinished-uploads", status = "Enabled", prefix = "", current = null, marker = null, noncurrent = null, uploads = 1 },
    ])
    error_message = "Shadow's lifecycle does more than expire heartbeats and old lease versions and abort unfinished uploads."
  }
}

run "paper_s_promotion_role_is_admitted_once_given" {
  command = plan

  variables {
    promotion_principal_arns = ["arn:aws:iam::111111111111:role/ithildin-paper-promotion"]
  }

  assert {
    condition = contains(
      one([for s in jsondecode(module.bucket.policy).Statement : s if s.Sid == "RefuseUnlistedPrincipals"]).Condition.StringNotLike["aws:PrincipalArn"],
      "arn:aws:iam::111111111111:role/ithildin-paper-promotion"
    )
    error_message = "A promotion principal passed in is not admitted to the bucket."
  }

  # A read from paper's account needs an Allow here too, for the keys the role reads alone.
  assert {
    condition = [for s in jsondecode(module.bucket.policy).Statement : s if s.Effect == "Allow"] == [
      {
        Sid       = "LetPapersPromotionList"
        Effect    = "Allow"
        Principal = { AWS = ["arn:aws:iam::111111111111:role/ithildin-paper-promotion"] }
        Action    = "s3:ListBucket"
        Resource  = ["arn:aws:s3:::ithildin-runtime-shadow"]
      },
      {
        Sid       = "LetPapersPromotionRead"
        Effect    = "Allow"
        Principal = { AWS = ["arn:aws:iam::111111111111:role/ithildin-paper-promotion"] }
        Action    = "s3:GetObject"
        Resource = [
          "arn:aws:s3:::ithildin-runtime-shadow/runs/shadow/*/stop.json",
          "arn:aws:s3:::ithildin-runtime-shadow/runs/shadow/*/halt.json",
          "arn:aws:s3:::ithildin-runtime-shadow/runs/shadow/*/plan.json",
          "arn:aws:s3:::ithildin-runtime-shadow/runs/shadow/*/result.json",
          "arn:aws:s3:::ithildin-runtime-shadow/runs/shadow/*/monitoring/replay/replay.json",
          "arn:aws:s3:::ithildin-runtime-shadow/release/pin.json",
          "arn:aws:s3:::ithildin-runtime-shadow/release/floor.json",
          "arn:aws:s3:::ithildin-runtime-shadow/release/deploys/*",
          "arn:aws:s3:::ithildin-runtime-shadow/release/blocked/*",
        ]
      },
    ]
    error_message = "Shadow's bucket allows paper's promotion role more or less than listing it and reading the keys the role's own policy names."
  }
}

run "a_promotion_principal_that_is_no_role_is_refused" {
  command = plan

  variables {
    promotion_principal_arns = ["*"]
  }

  expect_failures = [var.promotion_principal_arns]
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
      && contains(try(s.Condition.ArnLike["aws:PrincipalArn"], []), "arn:aws:iam::000000000000:role/ithildin-shadow-execution")
      && can(s.NotResource)
      && !anytrue([
        for r in try(s.NotResource, []) :
        # Each pattern read as S3 reads one, where `*` matches any characters and `?` one. A policy
        # variable, which IAM fills in at request time, counts as matching the switch.
        can(regex("\\$\\{", r)) || can(regex("^${replace(replace(replace(r, ".", "\\."), "*", ".*"), "?", ".")}$", "arn:aws:s3:::ithildin-runtime-shadow/accounts/shadow1/switch.json"))
      ])
    ]) == 1
    error_message = "No refusal of execution's write over the kill switch without If-None-Match stands, so a write with If-Match could drop a person's pull."
  }
}
