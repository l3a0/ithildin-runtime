# The module refuses a read across accounts of the whole bucket, by any key made of wildcards
# and slashes alone, or of a key that starts with a slash, which no S3 key matches as written,
# so a grant names the keys a principal reads.

mock_provider "aws" {}

variables {
  name                        = "example-runtime"
  allowed_principal_arns      = ["arn:aws:iam::000000000000:role/runtime", "arn:aws:iam::111111111111:role/reader"]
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

run "a_read_of_named_keys_plans" {
  command = plan

  variables {
    cross_account_reads = [{ sid = "LetAReader", principal_arns = ["arn:aws:iam::111111111111:role/reader"], keys = ["runs/*/stop.json"] }]
  }
}

run "a_read_of_the_whole_bucket_is_refused" {
  command = plan

  variables {
    cross_account_reads = [{ sid = "LetAReader", principal_arns = ["arn:aws:iam::111111111111:role/reader"], keys = ["*"] }]
  }

  expect_failures = [var.cross_account_reads]
}

run "a_key_starting_with_a_slash_is_refused" {
  command = plan

  variables {
    cross_account_reads = [{ sid = "LetAReader", principal_arns = ["arn:aws:iam::111111111111:role/reader"], keys = ["/runs/*"] }]
  }

  expect_failures = [var.cross_account_reads]
}

run "a_key_of_wildcards_alone_is_refused" {
  command = plan

  variables {
    cross_account_reads = [{ sid = "LetAReader", principal_arns = ["arn:aws:iam::111111111111:role/reader"], keys = ["runs/x", "*/*"] }]
  }

  expect_failures = [var.cross_account_reads]
}

run "a_key_of_two_stars_is_refused" {
  command = plan

  variables {
    cross_account_reads = [{ sid = "LetAReader", principal_arns = ["arn:aws:iam::111111111111:role/reader"], keys = ["**"] }]
  }

  expect_failures = [var.cross_account_reads]
}
