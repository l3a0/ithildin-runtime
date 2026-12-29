# The module refuses every lifecycle rule but the three a runtime bucket may carry,
# unless the caller says every blob in the bucket is regenerable. A bucket policy cannot stop a
# lifecycle rule, so this check is what keeps a later environment's journal safe from
# one. Every run plans, because test cleanup cannot destroy a prevent_destroy resource.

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
}

run "a_runtime_buckets_own_rules_plan" {
  command = plan

  variables {
    lifecycle_rules = [
      { id = "heartbeats", prefix = "heartbeats/", expire_current_days = 7 },
      { id = "old-leases", prefix = "leases/", expire_noncurrent_days = 7 },
    ]
  }

  # The resource carries each rule's own prefix and expiry kind, so a rule the guard
  # accepted is the rule the bucket gets.
  assert {
    condition = jsonencode(output.lifecycle_rules) == jsonencode([
      { id = "heartbeats", status = "Enabled", prefix = "heartbeats/", current = 7, marker = false, noncurrent = null, uploads = null },
      { id = "old-leases", status = "Enabled", prefix = "leases/", current = null, marker = null, noncurrent = 7, uploads = null },
    ])
    error_message = "The lifecycle the bucket gets is not the two rules the guard accepted, with their own prefixes and expiry kinds."
  }
}

run "a_rule_over_the_whole_bucket_is_refused" {
  command = plan

  variables {
    lifecycle_rules = [{ id = "everything", prefix = "", expire_current_days = 30 }]
  }

  expect_failures = [aws_s3_bucket_lifecycle_configuration.this]
}

run "a_rule_reaching_the_journal_is_refused" {
  command = plan

  variables {
    lifecycle_rules = [{ id = "journal", prefix = "journal/", expire_noncurrent_days = 1 }]
  }

  expect_failures = [aws_s3_bucket_lifecycle_configuration.this]
}

run "a_rule_above_a_recorded_prefix_is_refused" {
  command = plan

  variables {
    lifecycle_rules = [{ id = "r", prefix = "r", expire_current_days = 1 }]
  }

  expect_failures = [aws_s3_bucket_lifecycle_configuration.this]
}

run "a_rule_inside_a_runs_prefix_is_refused" {
  command = plan

  variables {
    lifecycle_rules = [{ id = "ci-runs", prefix = "runs/ci/", expire_current_days = 1 }]
  }

  expect_failures = [aws_s3_bucket_lifecycle_configuration.this]
}

# After the owner's plain delete under runs/, the record is a noncurrent version, so a rule
# that expires noncurrent versions there would destroy what the delete kept.
run "expiring_noncurrent_versions_under_runs_is_refused" {
  command = plan

  variables {
    lifecycle_rules = [{ id = "runs", prefix = "runs/", expire_noncurrent_days = 1 }]
  }

  expect_failures = [aws_s3_bucket_lifecycle_configuration.this]
}

run "expiring_a_current_lease_is_refused" {
  command = plan

  variables {
    lifecycle_rules = [{ id = "leases", prefix = "leases/", expire_current_days = 1 }]
  }

  expect_failures = [aws_s3_bucket_lifecycle_configuration.this]
}

run "a_regenerable_bucket_may_expire_everything" {
  command = plan

  variables {
    regenerable_only   = true
    max_retention_days = 1
    lifecycle_rules    = [{ id = "everything", prefix = "", expire_current_days = 1 }]
  }
}

run "a_bucket_marked_regenerable_without_the_one_day_cap_is_refused" {
  command = plan

  variables {
    regenerable_only   = true
    max_retention_days = 2
    lifecycle_rules    = [{ id = "everything", prefix = "", expire_current_days = 1 }]
  }

  expect_failures = [aws_s3_bucket.this]
}

run "a_bucket_marked_regenerable_with_no_cap_is_refused" {
  command = plan

  variables {
    regenerable_only = true
    lifecycle_rules  = []
  }

  expect_failures = [aws_s3_bucket.this]
}

run "aborting_unfinished_uploads_plans" {
  command = plan

  variables {
    lifecycle_rules = [{ id = "uploads", prefix = "", abort_incomplete_upload = 1 }]
  }
}

run "an_empty_list_of_clearers_refuses_everyone" {
  command = plan

  variables {
    lifecycle_rules     = []
    switch_clearer_arns = []
  }

  assert {
    condition = [for s in jsondecode(aws_s3_bucket_policy.this.policy).Statement : s if s.Sid == "RefuseSwitchDeletes"] == [{
      Sid       = "RefuseSwitchDeletes"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["s3:DeleteObject", "s3:DeleteObjectVersion"]
      Resource  = ["arn:aws:s3:::example-runtime/accounts/*/switch.json"]
    }]
    error_message = "An empty list of those who may clear the switch does not refuse every principal."
  }
}

run "a_rule_reaching_the_simulated_broker_is_refused" {
  command = plan

  variables {
    lifecycle_rules = [{ id = "r", prefix = "sim/", expire_current_days = 1 }]
  }

  expect_failures = [aws_s3_bucket_lifecycle_configuration.this]
}

run "a_rule_reaching_the_account_controls_is_refused" {
  command = plan

  variables {
    lifecycle_rules = [{ id = "r", prefix = "accounts/", expire_current_days = 1 }]
  }

  expect_failures = [aws_s3_bucket_lifecycle_configuration.this]
}

run "a_rule_reaching_the_release_records_is_refused" {
  command = plan

  variables {
    lifecycle_rules = [{ id = "r", prefix = "release/", expire_noncurrent_days = 1 }]
  }

  expect_failures = [aws_s3_bucket_lifecycle_configuration.this]
}

run "a_short_prefix_over_the_leases_is_refused" {
  command = plan

  # A noncurrent expiry, which the leases/ clause would accept, so only the prefix
  # decides.
  variables {
    lifecycle_rules = [{ id = "r", prefix = "leases", expire_noncurrent_days = 1 }]
  }

  expect_failures = [aws_s3_bucket_lifecycle_configuration.this]
}

run "a_one_letter_prefix_is_refused" {
  command = plan

  variables {
    lifecycle_rules = [{ id = "r", prefix = "a", expire_noncurrent_days = 1 }]
  }

  expect_failures = [aws_s3_bucket_lifecycle_configuration.this]
}

run "removing_old_delete_markers_under_leases_is_refused" {
  command = plan

  variables {
    lifecycle_rules = [{ id = "r", prefix = "leases/", expire_old_delete_marker = true }]
  }

  expect_failures = [aws_s3_bucket_lifecycle_configuration.this]
}

run "an_operator_is_refused_version_deletes_and_unconditional_account_lease_writes" {
  command = plan

  variables {
    lifecycle_rules         = []
    operator_principal_arns = ["arn:aws:iam::000000000000:role/operator"]
  }

  assert {
    condition = [for s in jsondecode(aws_s3_bucket_policy.this.policy).Statement : s if s.Sid == "RefuseOperatorVersionDeletes"] == [{
      Sid       = "RefuseOperatorVersionDeletes"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:DeleteObjectVersion"
      Resource  = ["arn:aws:s3:::example-runtime/*"]
      Condition = { ArnLike = { "aws:PrincipalArn" = ["arn:aws:iam::000000000000:role/operator"] } }
    }]
    error_message = "The operator is not refused every version delete."
  }

  assert {
    condition = [for s in jsondecode(aws_s3_bucket_policy.this.policy).Statement : s.Condition if s.Sid == "RefusePeoplesAccountLeaseWritesWithoutIfMatch"] == [{
      Null    = { "s3:if-match" = "true" }
      ArnLike = { "aws:PrincipalArn" = ["arn:aws:iam::000000000000:role/owner", "arn:aws:iam::000000000000:role/operator"] }
    }]
    error_message = "The owner and the operator are not both refused a write under leases/accounts/ without If-Match."
  }
}

run "a_rule_expiring_old_versions_across_the_whole_bucket_is_refused" {
  command = plan

  variables {
    lifecycle_rules = [{ id = "r", prefix = "", expire_noncurrent_days = 1 }]
  }

  expect_failures = [aws_s3_bucket_lifecycle_configuration.this]
}

run "a_prefix_short_of_the_heartbeats_folder_is_refused" {
  command = plan

  # A current expiry, which the heartbeats/ clause would accept, so only the prefix
  # decides.
  variables {
    lifecycle_rules = [{ id = "r", prefix = "heartbeats", expire_current_days = 1 }]
  }

  expect_failures = [aws_s3_bucket_lifecycle_configuration.this]
}

run "an_allowed_rule_beside_a_refused_one_does_not_pass_it" {
  command = plan

  # Every rule is checked, so one allowed rule cannot carry a refused one.
  variables {
    lifecycle_rules = [
      { id = "heartbeats", prefix = "heartbeats/", expire_current_days = 7 },
      { id = "everything", prefix = "", expire_current_days = 30 },
    ]
  }

  expect_failures = [aws_s3_bucket_lifecycle_configuration.this]
}

run "a_rule_on_the_release_blobs_is_refused" {
  command = plan

  # The key holds leases/ inside it, so only a check on the start of the prefix refuses it.
  variables {
    lifecycle_rules = [{ id = "r", prefix = "accounts/a/releases/", expire_noncurrent_days = 1 }]
  }

  expect_failures = [aws_s3_bucket_lifecycle_configuration.this]
}

run "a_rule_with_heartbeats_inside_its_prefix_is_refused" {
  command = plan

  # The key holds heartbeats/ inside it, so only a check on the start of the prefix refuses it.
  variables {
    lifecycle_rules = [{ id = "r", prefix = "journal/heartbeats/", expire_current_days = 1 }]
  }

  expect_failures = [aws_s3_bucket_lifecycle_configuration.this]
}

run "a_refused_rule_before_an_allowed_one_is_refused" {
  command = plan

  # The same pair as the run above it in reverse order, so a guard that reads only
  # the last rule fails here.
  variables {
    lifecycle_rules = [
      { id = "everything", prefix = "", expire_current_days = 30 },
      { id = "heartbeats", prefix = "heartbeats/", expire_current_days = 7 },
    ]
  }

  expect_failures = [aws_s3_bucket_lifecycle_configuration.this]
}

run "a_one_day_cap_does_not_mark_a_bucket_regenerable" {
  command = plan

  # Only regenerable_only lifts the guard. A retention cap alone does not.
  variables {
    max_retention_days = 1
    lifecycle_rules    = [{ id = "everything", prefix = "", expire_current_days = 1 }]
  }

  expect_failures = [aws_s3_bucket_lifecycle_configuration.this]
}

run "only_the_listed_writers_may_write_or_delete_the_caps_and_the_releases" {
  command = plan

  variables {
    lifecycle_rules = []
  }

  # 07-deployment.md's Rule 4: the hard caps and the releases are the owner's alone, and
  # copying an older version back is a write.
  assert {
    condition = [for s in jsondecode(aws_s3_bucket_policy.this.policy).Statement : s if s.Sid == "RefuseCapsAndReleaseWrites"] == [{
      Sid       = "RefuseCapsAndReleaseWrites"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion"]
      Resource = [
        "arn:aws:s3:::example-runtime/accounts/*/caps.json",
        "arn:aws:s3:::example-runtime/accounts/*/releases/*",
      ]
      Condition = { StringNotLike = { "aws:PrincipalArn" = ["arn:aws:iam::000000000000:role/owner"] } }
    }]
    error_message = "The policy does not refuse every principal but the listed writers a write or delete of the caps and the releases."
  }
}

run "an_empty_list_of_caps_writers_refuses_everyone" {
  command = plan

  variables {
    lifecycle_rules  = []
    caps_writer_arns = []
  }

  assert {
    condition = [for s in jsondecode(aws_s3_bucket_policy.this.policy).Statement : s if s.Sid == "RefuseCapsAndReleaseWrites"] == [{
      Sid       = "RefuseCapsAndReleaseWrites"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion"]
      Resource = [
        "arn:aws:s3:::example-runtime/accounts/*/caps.json",
        "arn:aws:s3:::example-runtime/accounts/*/releases/*",
      ]
    }]
    error_message = "An empty list of caps writers does not refuse every principal."
  }

  assert {
    condition = [for s in jsondecode(aws_s3_bucket_policy.this.policy).Statement : s if s.Sid == "RefuseStrategyPinAndBundleWrites"] == [{
      Sid       = "RefuseStrategyPinAndBundleWrites"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion"]
      Resource = [
        "arn:aws:s3:::example-runtime/release/bundle.json",
        "arn:aws:s3:::example-runtime/release/bundles/*",
      ]
    }]
    error_message = "An empty list of caps writers does not refuse every principal the strategies' pin and the bundles."
  }
}

run "only_the_listed_writers_may_write_or_delete_the_strategies_pin_and_the_bundles" {
  command = plan

  variables {
    lifecycle_rules = []
  }

  # The pin that names the image is not here: the deploy and promotion jobs write it.
  assert {
    condition = [for s in jsondecode(aws_s3_bucket_policy.this.policy).Statement : s if s.Sid == "RefuseStrategyPinAndBundleWrites"] == [{
      Sid       = "RefuseStrategyPinAndBundleWrites"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion"]
      Resource = [
        "arn:aws:s3:::example-runtime/release/bundle.json",
        "arn:aws:s3:::example-runtime/release/bundles/*",
      ]
      Condition = { StringNotLike = { "aws:PrincipalArn" = ["arn:aws:iam::000000000000:role/owner"] } }
    }]
    error_message = "The policy does not refuse every principal but the listed writers a write or delete of the strategies' pin and the bundles."
  }
}

run "the_create_only_prefixes_are_runs_journal_sim_deploy_records_halts_samples_and_drills" {
  command = plan

  variables {
    lifecycle_rules = []
  }

  # Every principal, the owner's included, is refused a rewrite there, so a deploy record,
  # a halt, a sample's opening or end, or a drill's record, once written, stays as written.
  assert {
    condition = one([for s in jsondecode(aws_s3_bucket_policy.this.policy).Statement : s.Resource if s.Sid == "RefuseCreateOnlyWritesWithoutIfNoneMatch"]) == [
      "arn:aws:s3:::example-runtime/runs/*",
      "arn:aws:s3:::example-runtime/journal/*",
      "arn:aws:s3:::example-runtime/sim/*",
      "arn:aws:s3:::example-runtime/release/deploys/*",
      "arn:aws:s3:::example-runtime/accounts/*/halts/*",
      "arn:aws:s3:::example-runtime/accounts/*/samples/*",
      "arn:aws:s3:::example-runtime/drills/*",
      "arn:aws:s3:::example-runtime/release/bundles/*",
    ]
    error_message = "The create-only write refusal does not cover exactly runs/, journal/, sim/, release/deploys/, every halts folder, every samples folder, drills/ and release/bundles/."
  }

  # Every principal is refused any delete on every create-only prefix but runs/.
  assert {
    condition = [for s in jsondecode(aws_s3_bucket_policy.this.policy).Statement : s if s.Sid == "RefuseCreateOnlyDeletes"] == [{
      Sid       = "RefuseCreateOnlyDeletes"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["s3:DeleteObject", "s3:DeleteObjectVersion"]
      Resource = [
        "arn:aws:s3:::example-runtime/journal/*",
        "arn:aws:s3:::example-runtime/sim/*",
        "arn:aws:s3:::example-runtime/release/deploys/*",
        "arn:aws:s3:::example-runtime/accounts/*/halts/*",
        "arn:aws:s3:::example-runtime/accounts/*/samples/*",
        "arn:aws:s3:::example-runtime/drills/*",
      ]
    }]
    error_message = "The create-only delete refusal does not refuse every principal any delete under journal/, sim/, release/deploys/, every halts folder, every samples folder and drills/."
  }

  # Under runs/ a version delete stays refused to every principal, the owner's included,
  # so a plain delete there leaves the record's version for good.
  assert {
    condition = [for s in jsondecode(aws_s3_bucket_policy.this.policy).Statement : s if s.Sid == "RefuseRunVersionDeletes"] == [{
      Sid       = "RefuseRunVersionDeletes"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:DeleteObjectVersion"
      Resource  = ["arn:aws:s3:::example-runtime/runs/*"]
    }]
    error_message = "Every principal is not refused a version delete under runs/."
  }
}

run "every_principal_but_the_owner_is_refused_a_plain_delete_under_runs" {
  command = plan

  variables {
    lifecycle_rules         = []
    operator_principal_arns = ["arn:aws:iam::000000000000:role/operator"]
  }

  # A record a compromised VM wrote ahead for a later session is removed by the owner's
  # plain delete. The operator is refused it, as every other principal is.
  assert {
    condition = [for s in jsondecode(aws_s3_bucket_policy.this.policy).Statement : s if s.Sid == "RefuseRunDeletesButTheOwners"] == [{
      Sid       = "RefuseRunDeletesButTheOwners"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:DeleteObject"
      Resource  = ["arn:aws:s3:::example-runtime/runs/*"]
      Condition = { StringNotLike = { "aws:PrincipalArn" = ["arn:aws:iam::000000000000:role/owner"] } }
    }]
    error_message = "The policy does not refuse every principal but the owner a plain delete under runs/."
  }
}

run "an_empty_list_of_owners_refuses_everyone_a_delete_under_runs" {
  command = plan

  variables {
    lifecycle_rules      = []
    owner_principal_arns = []
  }

  assert {
    condition = [for s in jsondecode(aws_s3_bucket_policy.this.policy).Statement : s if s.Sid == "RefuseRunDeletesButTheOwners"] == [{
      Sid       = "RefuseRunDeletesButTheOwners"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:DeleteObject"
      Resource  = ["arn:aws:s3:::example-runtime/runs/*"]
    }]
    error_message = "An empty list of owners does not refuse every principal a plain delete under runs/."
  }
}

run "no_principal_destroys_a_version_of_a_release_blob" {
  command = plan

  variables {
    lifecycle_rules = []
  }

  # The owner's role, which may write a release, is refused a version delete there too.
  assert {
    condition = [for s in jsondecode(aws_s3_bucket_policy.this.policy).Statement : s if s.Sid == "RefuseReleaseVersionDeletes"] == [{
      Sid       = "RefuseReleaseVersionDeletes"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:DeleteObjectVersion"
      Resource  = ["arn:aws:s3:::example-runtime/accounts/*/releases/*"]
    }]
    error_message = "The policy does not refuse every principal a version delete of a release blob."
  }
}
