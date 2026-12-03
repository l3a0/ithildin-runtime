# Every role shadow runs, the two permissions boundaries the session-ready check's roles
# take, and the apply role's managed policy of VM grants. Each process role's grant comes
# from 07-deployment.md's "Rule 5: the runtime's credential does only what the rules
# need", narrowed to the calls its code makes at the commit that last changed it. A row of
# that table no code calls yet is left out, so a component that starts a new read or write
# halts on shadow until the owner applies the grant here. The deploy role and the VM's
# role hold what the steps #322 and #323 plan need, by #321's plan, before any code calls
# them. Every policy is a jsonencode() literal rather than an aws_iam_policy_document,
# because under tofu test's mock provider that data source returns a random string and no
# test could read the document. tests/bootstrap.tftest.hcl holds each policy whole.
#
# 1. The apply role, for .github/workflows/infra.yml's shadow apply job, in the `shadow`
#    GitHub environment. It plans and applies infra/shadow. Its IAM writes reach only the
#    session-ready check's two roles, each created only with its boundary attached.
# 2. The deploy role, for the deploy job #322 adds beside #319's publish job, in the
#    `shadow` GitHub environment.
# 3. The VM's role, which shadow's VM holds through its instance profile.
# 4. One role per process that calls AWS, each trusting only the VM's role by its exact
#    ARN: the supervisor and the seven workers. The forwarder calls no AWS service, so it
#    has none.

locals {
  # The repository's subject template includes repo, context and job_workflow_ref, as
  # infra/test/bootstrap/roles.tf records from a printed token.
  github_subject_prefix = "repo:l3a0@5200900/ithildin-runtime@1437672674"
  workflows             = "l3a0/ithildin-runtime/.github/workflows"

  apply_subject  = "${local.github_subject_prefix}:environment:shadow:job_workflow_ref:${local.workflows}/infra.yml@refs/heads/main"
  deploy_subject = "${local.github_subject_prefix}:environment:shadow:job_workflow_ref:${local.workflows}/${var.deploy_workflow}@refs/heads/main"

  # The one account alias runtime/deployment.py's shadow deployment names.
  account = "shadow1"

  bucket = "arn:aws:s3:::${local.bucket_name}"
  runs   = "${local.bucket}/runs/${local.deployment}"

  queues = "arn:aws:sqs:us-east-1:${local.account_id}:${local.queue_prefix}-*"
  rules  = "arn:aws:events:us-east-1:${local.account_id}:rule/${local.queue_prefix}-*"

  role_arn = "arn:aws:iam::${local.account_id}:role"

  # infra/modules/session_ready names its two roles from its prefix and its deployment.
  session_ready_roles = {
    schedule = "${local.role_arn}/${local.queue_prefix}-session-ready-${local.deployment}-due"
    route    = "${local.role_arn}/${local.queue_prefix}-session-ready-${local.deployment}-route"
  }
  vm_role = "${local.role_arn}/ithildin-shadow-vm"
  # The Auto Scaling group #323 creates, whose launch hook the VM completes.
  vm_group     = "ithildin-shadow-vm"
  vm_group_arn = "arn:aws:autoscaling:us-east-1:${local.account_id}:autoScalingGroup:*:autoScalingGroupName/${local.vm_group}"

  # infra/shadow tags every EC2 resource it creates for the VM with this tag, at creation. The
  # apply role may tag a resource only while creating it, so it can change no resource that
  # infra/shadow did not create.
  vm_tag_key   = "ithildin:environment"
  vm_tag_value = local.environment

  # The EC2 resources infra/shadow creates for the VM: its network and its launch template.
  ec2           = "arn:aws:ec2:us-east-1:${local.account_id}"
  vm_network    = [for t in ["vpc", "internet-gateway", "subnet", "route-table", "security-group", "vpc-endpoint"] : "${local.ec2}:${t}/*"]
  vm_template   = "${local.ec2}:launch-template/*"
  vm_tagged     = concat(local.vm_network, [local.vm_template])
  vm_launched   = [for t in ["instance", "volume", "network-interface"] : "${local.ec2}:${t}/*"]
  vm_ec2_create = ["CreateVpc", "CreateInternetGateway", "CreateSubnet", "CreateRouteTable", "CreateSecurityGroup", "CreateVpcEndpoint", "CreateLaunchTemplate", "RunInstances"]

  # Canonical's account, which publishes the Ubuntu images the VM boots from. An image whose
  # owner has an alias, as Canonical's do, gives ec2:Owner that alias, "amazon", which AWS
  # and every publisher it verifies share, rather than the account. So the grant takes
  # both, and infra/shadow/vm.tf pins the image and refuses it unless Canonical owns it.
  canonical    = "099720109477"
  image_owners = [local.canonical, "amazon"]

  # The session-ready check's schedule group and alarms, infra/modules/session_ready's names.
  session_ready = "${local.queue_prefix}-session-ready-${local.deployment}"

  # The processes that call AWS. runtime/deployment.py's WORKERS, and the supervisor.
  components = ["supervisor", "data", "alpha", "cost", "risk", "portfolio", "execution", "monitoring"]

  # Every role here carries these, by 07-deployment.md's "What guards the key inside each
  # environment's account" and environment rule 5. Shadow holds no broker key, and the
  # refusal stands for the day a key path is written by mistake.
  refusals = [
    {
      Sid      = "RefuseTheBrokerKey"
      Effect   = "Deny"
      Action   = ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParameterHistory"]
      Resource = ["arn:aws:ssm:us-east-1:${local.account_id}:parameter/ithildin/*/broker/*"]
    },
    {
      # A recursive read of a parent path returns every parameter below it.
      Sid      = "RefuseRecursiveParameterReads"
      Effect   = "Deny"
      Action   = ["ssm:GetParametersByPath"]
      Resource = ["*"]
    },
    {
      # A rewritten ping address silences a dead-man check.
      Sid    = "RefuseParameterWrites"
      Effect = "Deny"
      Action = [
        "ssm:PutParameter",
        "ssm:DeleteParameter",
        "ssm:DeleteParameters",
        "ssm:LabelParameterVersion",
        "ssm:UnlabelParameterVersion",
        "ssm:AddTagsToResource",
        "ssm:RemoveTagsFromResource",
      ]
      Resource = ["arn:aws:ssm:us-east-1:${local.account_id}:parameter/ithildin/*"]
    },
    {
      # The owner's role alone opens a session on shadow's VM. A command, an association and
      # an Instance Connect key are refused too. A change to the VM's user data, its launch
      # template or its group also runs code on it, which refuse_vm_changes below refuses to
      # every role but the apply role.
      Sid    = "RefuseRemoteSessionsAndCommands"
      Effect = "Deny"
      Action = [
        "ssm:StartSession",
        "ssm:ResumeSession",
        "ssm:SendCommand",
        "ssm:CreateAssociation",
        "ssm:UpdateAssociation",
        "ssm:StartAssociationsOnce",
        "ec2-instance-connect:SendSSHPublicKey",
        "ec2-instance-connect:SendSerialConsoleSSHPublicKey",
        "ec2-instance-connect:OpenTunnel",
      ]
      Resource = ["*"]
    },
    {
      # The tag naming the environment goes on an EC2 resource only in the call that creates
      # it. Once made, no role adds it or changes it, in any case of its key, because IAM
      # matches a ResourceTag key without regard to case. So no resource can be tagged
      # into the apply role's grants.
      Sid      = "RefuseChangingTheEnvironmentTag"
      Effect   = "Deny"
      Action   = ["ec2:CreateTags"]
      Resource = ["*"]
      Condition = {
        Null                                 = { "ec2:CreateAction" = "true" }
        "ForAnyValue:StringEqualsIgnoreCase" = { "aws:TagKeys" = [local.vm_tag_key] }
      }
    },
    {
      # No role removes a tag, which a call naming no keys does to every tag at once.
      Sid      = "RefuseRemovingTags"
      Effect   = "Deny"
      Action   = ["ec2:DeleteTags"]
      Resource = ["*"]
    },
    {
      Sid         = "RefuseOtherAccountsRoles"
      Effect      = "Deny"
      Action      = ["sts:AssumeRole"]
      NotResource = ["arn:aws:iam::${local.account_id}:role/*"]
    },
  ]

  # Every role but the apply role passes no role at all.
  refuse_passing = {
    Sid      = "RefusePassingRoles"
    Effect   = "Deny"
    Action   = ["iam:PassRole"]
    Resource = ["*"]
  }

  # Every role but the apply role is refused each change that runs code on the VM, or that
  # opens its metadata service to its containers: a launch template or a version of one, an
  # instance's user data or metadata options, a new root volume, a group, its refresh, and
  # a VM launched outside the group. On shadow the apply role is the VM change credential.
  refuse_vm_changes = {
    Sid    = "RefuseChangingTheVM"
    Effect = "Deny"
    Action = [
      "ec2:CreateLaunchTemplate",
      "ec2:CreateLaunchTemplateVersion",
      "ec2:ModifyLaunchTemplate",
      "ec2:ModifyInstanceAttribute",
      "ec2:ModifyInstanceMetadataOptions",
      "ec2:CreateReplaceRootVolumeTask",
      "ec2:RunInstances",
      "autoscaling:CreateAutoScalingGroup",
      "autoscaling:UpdateAutoScalingGroup",
      "autoscaling:CreateLaunchConfiguration",
      "autoscaling:StartInstanceRefresh",
      "autoscaling:RollbackInstanceRefresh",
    ]
    Resource = ["*"]
  }

  # A missing key answers 404 only to a principal that may list the bucket, and 403
  # otherwise, which adapters/s3.py reads as a store that does not answer. A prefix
  # condition would turn every 404 into a 403, because a request for one object carries no
  # s3:prefix.
  list_the_bucket = {
    Sid      = "ListTheBucket"
    Effect   = "Allow"
    Action   = ["s3:ListBucket"]
    Resource = [local.bucket]
  }

  # Rule 5 gives execution's and monitoring's roles alone the broker's pages under runs/,
  # and monitoring's alone the claims and sent records of its pages.
  refuse_broker_pages = {
    Sid    = "RefuseTheBrokersPages"
    Effect = "Deny"
    Action = ["s3:GetObject"]
    Resource = [
      "${local.runs}/*/execution/recover/account.json",
      "${local.runs}/*/execution/recover/account.attempt-*.json",
      "${local.runs}/*/execution/send/broker-read-*.json",
      "${local.runs}/*/execution/close/account.json",
      "${local.runs}/*/execution/close/account.attempt-*.json",
    ]
  }
  refuse_monitoring_pages = {
    Sid      = "RefuseMonitoringsPages"
    Effect   = "Deny"
    Action   = ["s3:GetObject"]
    Resource = ["${local.runs}/*/monitoring/pages/*"]
  }

  # Each worker reads the run's plan, its stop and the results and outputs of the stages it
  # reads, which runs/ holds. Every create is a PutObject the bucket refuses without
  # If-None-Match, and the store reads the key back after a refused create, so a writer
  # reads what it writes.
  reads_runs = {
    Sid      = "ReadTheRuns"
    Effect   = "Allow"
    Action   = ["s3:GetObject"]
    Resource = ["${local.runs}/*"]
  }
  receives = {
    Sid      = "ReceiveFromItsQueue"
    Effect   = "Allow"
    Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueUrl"]
    Resource = ["arn:aws:sqs:us-east-1:${local.account_id}:${local.queue_prefix}-COMPONENT"]
  }

  # One stage's worker creates only under its own stage's folder of each decision.
  stage_worker = {
    for c in ["alpha", "cost", "risk", "portfolio"] : c => [
      local.list_the_bucket,
      local.reads_runs,
      local.refuse_broker_pages,
      local.refuse_monitoring_pages,
      { Sid = "CreateItsStagesBlobs", Effect = "Allow", Action = ["s3:PutObject"], Resource = ["${local.runs}/*/${c}/*"] },
      merge(local.receives, { Resource = ["arn:aws:sqs:us-east-1:${local.account_id}:${local.queue_prefix}-${c}"] }),
    ]
  }

  grants = merge(local.stage_worker, {
    supervisor = [
      local.list_the_bucket,
      local.reads_runs,
      local.refuse_broker_pages,
      local.refuse_monitoring_pages,
      {
        # A run's start records, plan, halt and stop, the halt it writes at every result
        # key a halted run leaves, and the records of its outcome match.
        Sid    = "CreateARunsOwnBlobs"
        Effect = "Allow"
        Action = ["s3:PutObject"]
        Resource = [
          "${local.runs}/*/starts/*",
          "${local.runs}/*/plan.json",
          "${local.runs}/*/halt.json",
          "${local.runs}/*/stop.json",
          "${local.runs}/*/result.json",
          "${local.runs}/*/match/*",
        ]
      },
      {
        Sid    = "CreateHeartbeatsHaltsAndJournalEntries"
        Effect = "Allow"
        Action = ["s3:PutObject", "s3:GetObject"]
        Resource = [
          "${local.bucket}/heartbeats/${local.deployment}/supervisor/*",
          "${local.bucket}/accounts/${local.account}/strategies/*/halts/*",
          "${local.bucket}/journal/${local.account}/*",
        ]
      },
      {
        # The switch, read only while an order is in doubt, and the hard caps and the
        # releases, which the release test reads before a halt ends.
        Sid    = "ReadTheKillSwitchCapsAndReleases"
        Effect = "Allow"
        Action = ["s3:GetObject"]
        Resource = [
          "${local.bucket}/accounts/${local.account}/switch.json",
          "${local.bucket}/accounts/${local.account}/caps.json",
          "${local.bucket}/accounts/${local.account}/releases/*",
        ]
      },
      {
        # The session-ready check's report, infra/modules/session_ready's
        # reporter_policy_json.
        Sid       = "ReportSessionReady"
        Effect    = "Allow"
        Action    = ["cloudwatch:PutMetricData"]
        Resource  = ["*"]
        Condition = { StringEquals = { "cloudwatch:namespace" = "Ithildin/SessionReady" } }
      },
    ]
    data = [
      local.list_the_bucket,
      local.reads_runs,
      local.refuse_broker_pages,
      local.refuse_monitoring_pages,
      { Sid = "CreateItsStagesBlobs", Effect = "Allow", Action = ["s3:PutObject"], Resource = ["${local.runs}/*/data/*"] },
      merge(local.receives, { Resource = ["arn:aws:sqs:us-east-1:${local.account_id}:${local.queue_prefix}-data"] }),
      {
        # 07-deployment.md's "Who can read marketlake's bucket": the sealed lake and the
        # live segments, each read by its S3 version. marketlake's bucket policy narrows
        # this to the keys it lists, under l3a0/marketlake#1051.
        Sid    = "ReadTheLake"
        Effect = "Allow"
        Action = ["s3:GetObject", "s3:GetObjectVersion"]
        Resource = [
          "arn:aws:s3:::${var.lake_bucket}/${var.lake_prefix}/*",
          "arn:aws:s3:::${var.lake_bucket}/${var.lake_prefix}-live/*",
        ]
      },
      {
        Sid       = "ListTheLake"
        Effect    = "Allow"
        Action    = ["s3:ListBucket"]
        Resource  = ["arn:aws:s3:::${var.lake_bucket}"]
        Condition = { StringLike = { "s3:prefix" = ["${var.lake_prefix}/*", "${var.lake_prefix}-live/*"] } }
      },
    ]
    execution = [
      local.list_the_bucket,
      local.reads_runs,
      local.refuse_monitoring_pages,
      {
        # Its stages' blobs, the broker's pages included, and a run's takeovers and switch
        # captures.
        Sid      = "CreateItsStagesBlobs"
        Effect   = "Allow"
        Action   = ["s3:PutObject"]
        Resource = ["${local.runs}/*/execution/*"]
      },
      merge(local.receives, { Resource = ["arn:aws:sqs:us-east-1:${local.account_id}:${local.queue_prefix}-execution"] }),
      {
        # The journal, the account's halts and a fired loss stop. Rule 5 lets it create the
        # stop and never delete it, and the bucket refuses every runtime delete.
        Sid    = "CreateJournalEntriesHaltsAndTheLossStop"
        Effect = "Allow"
        Action = ["s3:PutObject", "s3:GetObject"]
        Resource = [
          "${local.bucket}/journal/${local.account}/*",
          "${local.bucket}/accounts/${local.account}/halts/*",
          "${local.bucket}/accounts/${local.account}/stop.json",
        ]
      },
      {
        # The simulated broker's log, one blob per call to it. The bucket refuses every
        # write under sim/ without If-None-Match, so a call is created once and never
        # changed, and the role reads each call back to rebuild the broker's book.
        Sid      = "CreateAndReadTheSimulatedBrokersCalls"
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:GetObject"]
        Resource = ["${local.bucket}/sim/${local.account}/*"]
      },
      {
        # Taken, renewed and released with If-Match, and created with If-None-Match only
        # where none exists. The bucket refuses a lease write with neither.
        Sid      = "HoldTheAccountsLease"
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:GetObject"]
        Resource = ["${local.bucket}/leases/accounts/${local.account}.json"]
      },
      {
        Sid    = "ReadTheAccountsControls"
        Effect = "Allow"
        Action = ["s3:GetObject"]
        Resource = [
          "${local.bucket}/accounts/${local.account}/caps.json",
          "${local.bucket}/accounts/${local.account}/releases/*",
          "${local.bucket}/accounts/${local.account}/switch.json",
          "${local.bucket}/accounts/${local.account}/strategies/*",
        ]
      },
    ]
    monitoring = [
      local.list_the_bucket,
      local.reads_runs,
      {
        # Its stage's blobs, its pings, and the claim and sent record of each page it
        # claims in a run.
        Sid      = "CreateItsStagesBlobsAndPages"
        Effect   = "Allow"
        Action   = ["s3:PutObject"]
        Resource = ["${local.runs}/*/monitoring/*"]
      },
      merge(local.receives, { Resource = ["arn:aws:sqs:us-east-1:${local.account_id}:${local.queue_prefix}-monitoring"] }),
      {
        # Its own heartbeats, and the claim and sent record of each flag's and each load
        # page, which outlive every run.
        Sid    = "CreateHeartbeatsAndPagesThatOutliveARun"
        Effect = "Allow"
        Action = ["s3:PutObject", "s3:GetObject"]
        Resource = [
          "${local.bucket}/heartbeats/${local.deployment}/monitoring/*",
          "${local.bucket}/flags/${local.deployment}/*",
          "${local.bucket}/load/*",
        ]
      },
      {
        Sid      = "ReadTheSupervisorsHeartbeats"
        Effect   = "Allow"
        Action   = ["s3:GetObject"]
        Resource = ["${local.bucket}/heartbeats/${local.deployment}/supervisor/*"]
      },
      {
        # The account's journal, which the daily report's figures read and never write.
        Sid      = "ReadTheJournal"
        Effect   = "Allow"
        Action   = ["s3:GetObject"]
        Resource = ["${local.bucket}/journal/${local.account}/*"]
      },
      {
        # The owner's caps and the release blobs a clear names, which the replay of each
        # decision copies into its own folder and never writes back.
        Sid    = "ReadTheCapsAndReleases"
        Effect = "Allow"
        Action = ["s3:GetObject"]
        Resource = [
          "${local.bucket}/accounts/${local.account}/caps.json",
          "${local.bucket}/accounts/${local.account}/releases/*",
        ]
      },
    ]
  })
}

# -- the permissions boundaries -----------------------------------------------------

# By the owner's ruling of 2026-12-01, each of the session-ready check's two roles takes a
# boundary the apply must attach and can never remove, so a merged commit that writes a
# wider inline policy gains nothing.
resource "aws_iam_policy" "schedule_boundary" {
  name        = "ithildin-shadow-session-ready-schedule-boundary"
  description = "The most the session-ready check's schedule role may ever do: write the Ithildin/SessionReady namespace."

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "WriteTheSessionReadyNamespace"
      Effect    = "Allow"
      Action    = ["cloudwatch:PutMetricData"]
      Resource  = ["*"]
      Condition = { StringEquals = { "cloudwatch:namespace" = "Ithildin/SessionReady" } }
    }]
  })
}

resource "aws_iam_policy" "route_boundary" {
  name        = "ithildin-shadow-session-ready-route-boundary"
  description = "The most the session-ready check's route role may ever do: invoke the push topic's API destination."

  # docs/what-a-person-runs.md's "Write the session-ready route's address" names the
  # destination ithildin-<e>-push, and EventBridge adds an id after the name.
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "InvokeThePushDestination"
      Effect   = "Allow"
      Action   = ["events:InvokeApiDestination"]
      Resource = ["arn:aws:events:us-east-1:${local.account_id}:api-destination/ithildin-shadow-push/*"]
    }]
  })
}

# -- the apply role -----------------------------------------------------------------

resource "aws_iam_role" "apply" {
  name = "ithildin-shadow-apply"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = local.github_oidc_provider_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub" = local.apply_subject
        }
      }
    }]
  })

  depends_on = [aws_iam_openid_connect_provider.github]
}

# It carries the plan credential's limits, as test's does: no ReadOnlyAccess and no
# ssm:Get*, with every read listed. It holds no grant on shadow's bucket, whose settings and
# objects are the owner's and the runtime's. It creates, reads and changes the VM's group,
# its network, its launch template and its refresh, through aws_iam_policy.apply_vm below,
# and the session-ready check, each named by shadow's own names, or tagged at creation with
# shadow's tag where EC2 gives the name only after the create, and it deletes none of them. The calls are those hashicorp/aws
# 6.73.0, which infra/shadow/.terraform.lock.hcl pins, makes for each resource #323 adds, read
# from the provider's source at that tag, and those the shadow apply job makes to start and
# watch a refresh. On shadow it is the VM change credential: every other role carries
# refuse_vm_changes.
resource "aws_iam_role_policy" "apply" {
  name = "apply-infra-shadow"
  role = aws_iam_role.apply.name

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Sid      = "ListTheStateBucket"
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = ["arn:aws:s3:::${var.state_bucket}"]
      },
      {
        Sid    = "ReadAndWriteInfraShadowsStateAndLock"
        Effect = "Allow"
        Action = ["s3:GetObject", "s3:PutObject"]
        Resource = [
          "arn:aws:s3:::${var.state_bucket}/shadow/terraform.tfstate",
          "arn:aws:s3:::${var.state_bucket}/shadow/terraform.tfstate.tflock",
        ]
      },
      {
        Sid      = "ReleaseTheLock"
        Effect   = "Allow"
        Action   = ["s3:DeleteObject"]
        Resource = ["arn:aws:s3:::${var.state_bucket}/shadow/terraform.tfstate.tflock"]
      },
      {
        Sid    = "ManageTheShadowQueues"
        Effect = "Allow"
        Action = [
          "sqs:CreateQueue",
          "sqs:SetQueueAttributes",
          "sqs:GetQueueAttributes",
          "sqs:GetQueueUrl",
          "sqs:ListQueueTags",
          "sqs:ListDeadLetterSourceQueues",
        ]
        Resource = [local.queues]
      },
      {
        Sid    = "ManageTheShadowRules"
        Effect = "Allow"
        Action = [
          "events:PutRule",
          "events:DescribeRule",
          "events:PutTargets",
          "events:ListTargetsByRule",
          "events:ListTagsForResource",
        ]
        Resource = [local.rules]
      },
      {
        Sid       = "CreateTheScheduleRoleOnlyWithItsBoundary"
        Effect    = "Allow"
        Action    = ["iam:CreateRole", "iam:PutRolePolicy"]
        Resource  = [local.session_ready_roles.schedule]
        Condition = { StringEquals = { "iam:PermissionsBoundary" = aws_iam_policy.schedule_boundary.arn } }
      },
      {
        Sid       = "CreateTheRouteRoleOnlyWithItsBoundary"
        Effect    = "Allow"
        Action    = ["iam:CreateRole", "iam:PutRolePolicy"]
        Resource  = [local.session_ready_roles.route]
        Condition = { StringEquals = { "iam:PermissionsBoundary" = aws_iam_policy.route_boundary.arn } }
      },
      {
        Sid    = "TrustAndReadTheSessionReadyRoles"
        Effect = "Allow"
        Action = [
          "iam:UpdateAssumeRolePolicy",
          "iam:GetRole",
          "iam:GetRolePolicy",
          "iam:ListRolePolicies",
          "iam:ListAttachedRolePolicies",
        ]
        Resource = values(local.session_ready_roles)
      },
      {
        Sid       = "PassTheScheduleRoleToScheduler"
        Effect    = "Allow"
        Action    = ["iam:PassRole"]
        Resource  = [local.session_ready_roles.schedule]
        Condition = { StringEquals = { "iam:PassedToService" = "scheduler.amazonaws.com" } }
      },
      {
        Sid       = "PassTheRouteRoleToEventBridge"
        Effect    = "Allow"
        Action    = ["iam:PassRole"]
        Resource  = [local.session_ready_roles.route]
        Condition = { StringEquals = { "iam:PassedToService" = "events.amazonaws.com" } }
      },
      {
        Sid    = "ManageTheSessionReadySchedulesGroup"
        Effect = "Allow"
        Action = [
          "scheduler:CreateScheduleGroup",
          "scheduler:GetScheduleGroup",
          "scheduler:ListTagsForResource",
        ]
        Resource = ["arn:aws:scheduler:us-east-1:${local.account_id}:schedule-group/${local.session_ready}"]
      },
      {
        Sid      = "ManageTheSessionReadySchedule"
        Effect   = "Allow"
        Action   = ["scheduler:CreateSchedule", "scheduler:GetSchedule", "scheduler:UpdateSchedule"]
        Resource = ["arn:aws:scheduler:us-east-1:${local.account_id}:schedule/${local.session_ready}/*"]
      },
      {
        Sid      = "ManageTheSessionReadyAlarms"
        Effect   = "Allow"
        Action   = ["cloudwatch:PutMetricAlarm", "cloudwatch:ListTagsForResource"]
        Resource = ["arn:aws:cloudwatch:us-east-1:${local.account_id}:alarm:${local.session_ready}*"]
      },
      {
        # No write or removal of a boundary, no managed policy attached, and no edit of the
        # two boundaries themselves.
        Sid    = "RefuseBoundaryAndManagedPolicyChanges"
        Effect = "Deny"
        Action = [
          "iam:PutRolePermissionsBoundary",
          "iam:DeleteRolePermissionsBoundary",
          "iam:AttachRolePolicy",
          "iam:DetachRolePolicy",
          "iam:CreatePolicy",
          "iam:CreatePolicyVersion",
          "iam:DeletePolicy",
          "iam:DeletePolicyVersion",
          "iam:SetDefaultPolicyVersion",
        ]
        Resource = ["*"]
      },
      {
        # Rules only grow on shadow. infra.yml's shadow apply job refuses a plan that
        # removes or disables one before it applies, and this refusal backs that step. A
        # disable through PutRule carries no condition key IAM can refuse, so only the
        # job's step stops that one. The session-ready check's own rules and dead-letter
        # queue are no release's routes, so this refusal leaves their names out. No Allow
        # grants their removal either, and the job's step refuses it, so #323 adds both
        # where it needs to remove them.
        Sid    = "RefuseRemovingAQueueRuleOrTarget"
        Effect = "Deny"
        Action = ["sqs:DeleteQueue", "events:DeleteRule", "events:RemoveTargets", "events:DisableRule"]
        NotResource = [
          "arn:aws:sqs:us-east-1:${local.account_id}:${local.queue_prefix}-session-ready-${local.deployment}*",
          "arn:aws:events:us-east-1:${local.account_id}:rule/${local.queue_prefix}-session-ready-${local.deployment}*",
        ]
      },
      {
        Sid    = "RefusePassingAnyOtherRole"
        Effect = "Deny"
        Action = ["iam:PassRole"]
        NotResource = [
          local.session_ready_roles.schedule,
          local.session_ready_roles.route,
          local.vm_role,
        ]
      },
    ], local.refusals)
  })
}

# The apply role's grants on the VM's network, launch template, group and refresh. IAM caps
# the inline policies of one role at 10,240 characters, white space aside, and the apply
# role's grants passed that once #323 added the VM group. So these sit in a managed policy
# of the apply role's alone, which IAM caps at 6,144. The refusals every shadow role carries
# stay in the inline policy above, and a Deny there refuses across both.
# tests/policies/apply-vm.json pins this policy as apply.json pins the inline one.
resource "aws_iam_policy" "apply_vm" {
  name        = "ithildin-shadow-apply-vm"
  description = "The shadow apply role's grants on the VM's network, launch template, group and refresh."

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "PassTheVMsRoleToEC2"
        Effect    = "Allow"
        Action    = ["iam:PassRole"]
        Resource  = [local.vm_role]
        Condition = { StringEquals = { "iam:PassedToService" = "ec2.amazonaws.com" } }
      },
      {
        # Reads EC2 and Auto Scaling give no narrower resource for, and the alarms' state.
        Sid    = "ReadTheVMsNetworkTemplateImagesAndGroup"
        Effect = "Allow"
        Action = [
          "ec2:DescribeVpcs",
          "ec2:DescribeVpcAttribute",
          "ec2:DescribeSubnets",
          "ec2:DescribeInternetGateways",
          "ec2:DescribeRouteTables",
          "ec2:DescribeNetworkAcls",
          "ec2:DescribeNetworkInterfaces",
          "ec2:DescribeSecurityGroups",
          "ec2:DescribeSecurityGroupRules",
          "ec2:DescribeVpcEndpoints",
          "ec2:DescribePrefixLists",
          "ec2:DescribeLaunchTemplates",
          "ec2:DescribeLaunchTemplateVersions",
          "ec2:DescribeImages",
          "ec2:DescribeInstanceTypes",
          "ec2:DescribeInstanceTypeOfferings",
          "ec2:DescribeTags",
          "autoscaling:DescribeAutoScalingGroups",
          "autoscaling:DescribeLifecycleHooks",
          "autoscaling:DescribeInstanceRefreshes",
          "autoscaling:DescribeScalingActivities",
          "autoscaling:DescribeTags",
          "cloudwatch:DescribeAlarms",
        ]
        Resource = ["*"]
      },
      {
        # Each resource a create makes must carry shadow's tag from the start. The VPC has a
        # statement of its own, so a create inside a VPC that carries no tag, which names
        # that VPC too, finds no grant here.
        Sid       = "CreateTheVMsVPCWithShadowsTag"
        Effect    = "Allow"
        Action    = ["ec2:CreateVpc"]
        Resource  = ["${local.ec2}:vpc/*"]
        Condition = { StringEquals = { "aws:RequestTag/${local.vm_tag_key}" = local.vm_tag_value } }
      },
      {
        Sid    = "CreateTheVMsNetworkAndTemplateWithShadowsTag"
        Effect = "Allow"
        Action = [
          "ec2:CreateInternetGateway",
          "ec2:CreateSubnet",
          "ec2:CreateRouteTable",
          "ec2:CreateSecurityGroup",
          "ec2:CreateVpcEndpoint",
          "ec2:CreateLaunchTemplate",
        ]
        Resource = [
          "${local.ec2}:internet-gateway/*",
          "${local.ec2}:subnet/*",
          "${local.ec2}:route-table/*",
          "${local.ec2}:security-group/*",
          "${local.ec2}:vpc-endpoint/*",
          local.vm_template,
        ]
        Condition = { StringEquals = { "aws:RequestTag/${local.vm_tag_key}" = local.vm_tag_value } }
      },
      {
        # Each change to a resource already made, and each create inside one, names
        # resources that carry shadow's tag. A launch from the template names the template,
        # the subnet and the security group here.
        Sid    = "ChangeTheVMsNetworkAndTemplateWhereTagged"
        Effect = "Allow"
        Action = [
          "ec2:AttachInternetGateway",
          "ec2:CreateSubnet",
          "ec2:CreateRouteTable",
          "ec2:CreateSecurityGroup",
          "ec2:CreateVpcEndpoint",
          "ec2:ModifyVpcAttribute",
          "ec2:ModifySubnetAttribute",
          "ec2:CreateRoute",
          "ec2:ReplaceRoute",
          "ec2:AssociateRouteTable",
          "ec2:AuthorizeSecurityGroupEgress",
          "ec2:RevokeSecurityGroupEgress",
          "ec2:ModifyVpcEndpoint",
          "ec2:CreateLaunchTemplateVersion",
          "ec2:RunInstances",
        ]
        Resource  = local.vm_tagged
        Condition = { StringEquals = { "aws:ResourceTag/${local.vm_tag_key}" = local.vm_tag_value } }
      },
      {
        # The tag goes on only in the call that creates the resource, so no other resource
        # in the account can be tagged into the statements above.
        Sid       = "TagOnlyWhileCreating"
        Effect    = "Allow"
        Action    = ["ec2:CreateTags"]
        Resource  = concat(local.vm_tagged, local.vm_launched)
        Condition = { StringEquals = { "ec2:CreateAction" = local.vm_ec2_create } }
      },
      {
        # Auto Scaling checks that whoever creates the group, changes it or starts its
        # refresh may launch from its template. The instance, its volume and its network
        # interface come from a launch template in this account.
        Sid       = "LaunchFromALaunchTemplate"
        Effect    = "Allow"
        Action    = ["ec2:RunInstances"]
        Resource  = local.vm_launched
        Condition = { ArnLike = { "ec2:LaunchTemplate" = "${local.ec2}:launch-template/*" } }
      },
      {
        Sid       = "LaunchOnlyImagesAWSOrCanonicalPublish"
        Effect    = "Allow"
        Action    = ["ec2:RunInstances"]
        Resource  = ["arn:aws:ec2:us-east-1::image/*"]
        Condition = { StringEquals = { "ec2:Owner" = local.image_owners } }
      },
      {
        # The group, its launch hook and its tags, by its name. A group created with a hook
        # puts the hook in a second call and sets the group's size in a third, an update.
        Sid    = "ManageTheVMsGroupAndRefresh"
        Effect = "Allow"
        Action = [
          "autoscaling:CreateAutoScalingGroup",
          "autoscaling:UpdateAutoScalingGroup",
          "autoscaling:PutLifecycleHook",
          "autoscaling:CreateOrUpdateTags",
          "autoscaling:StartInstanceRefresh",
        ]
        Resource = [local.vm_group_arn]
      },
      {
        # The group names a numbered version of its launch template, never $Latest or
        # $Default, because AWS rolls a refresh back only to a numbered version. The refusal
        # covers the create alone. The provider's create ends with an update that names no
        # template, and AWS does not document what this key holds then, so refusing updates
        # could leave the group half made. No apply updates the group's template, which the
        # group ignores, and infra/ci/vm_rollout.py's check fails any group off a numbered one.
        Sid       = "RefuseAGroupOnTheLatestOrDefaultTemplate"
        Effect    = "Deny"
        Action    = ["autoscaling:CreateAutoScalingGroup"]
        Resource  = ["*"]
        Condition = { Bool = { "autoscaling:LaunchTemplateVersionSpecified" = "false" } }
      },
    ]
  })
}

# -- the deploy role ----------------------------------------------------------------

resource "aws_iam_role" "deploy" {
  name = "ithildin-shadow-deploy"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = local.github_oidc_provider_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub" = local.deploy_subject
        }
      }
    }]
  })

  depends_on = [aws_iam_openid_connect_provider.github]
}

# Environment rule 5: put the pin, create a deploy record, read its own deploy records, which
# a re-run reads back, and read the block records.
resource "aws_iam_role_policy" "deploy" {
  name = "deploy-to-shadow"
  role = aws_iam_role.deploy.name

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      local.list_the_bucket,
      {
        Sid    = "PutThePinAndCreateADeployRecord"
        Effect = "Allow"
        Action = ["s3:PutObject"]
        Resource = [
          "${local.bucket}/release/pin.json",
          "${local.bucket}/release/deploys/*",
        ]
      },
      {
        Sid    = "ReadDeployAndBlockRecords"
        Effect = "Allow"
        Action = ["s3:GetObject"]
        Resource = [
          "${local.bucket}/release/deploys/*",
          "${local.bucket}/release/blocked/*",
        ]
      },
      local.refuse_passing,
      local.refuse_vm_changes,
    ], local.refusals)
  })
}

# -- the VM's role ------------------------------------------------------------------

resource "aws_iam_role" "vm" {
  name = "ithildin-shadow-vm"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:SourceAccount" = local.account_id } }
    }]
  })
}

resource "aws_iam_instance_profile" "vm" {
  name = "ithildin-shadow-vm"
  role = aws_iam_role.vm.name
}

# What #323's host steps need, each on shadow's own resources, and nothing else. The
# Session Manager agent's own calls are written out rather than taken from AWS's
# AmazonSSMManagedInstanceCore, which also grants reading every parameter and receiving
# remote commands.
resource "aws_iam_role_policy" "vm" {
  name = "run-shadows-host"
  role = aws_iam_role.vm.name

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      local.list_the_bucket,
      {
        # The pin check: the pin, the records that admit a digest, the block records that
        # refuse one, and the day's plan, whose release a VM that boots mid-session runs.
        Sid    = "ReadThePinItsRecordsAndEachRunsPlan"
        Effect = "Allow"
        Action = ["s3:GetObject"]
        Resource = [
          "${local.bucket}/release/pin.json",
          "${local.bucket}/release/deploys/*",
          "${local.bucket}/release/promotions/*",
          "${local.bucket}/release/blocked/*",
          "${local.runs}/*/plan.json",
        ]
      },
      {
        Sid      = "ReadThePingAndPushAddresses"
        Effect   = "Allow"
        Action   = ["ssm:GetParameter", "ssm:GetParameters"]
        Resource = ["arn:aws:ssm:us-east-1:${local.account_id}:parameter/ithildin/shadow/heartbeat/*"]
      },
      {
        Sid      = "AssumeEachProcesssRole"
        Effect   = "Allow"
        Action   = ["sts:AssumeRole"]
        Resource = [for c in local.components : "${local.role_arn}/ithildin-shadow-${c}"]
      },
      {
        Sid      = "CompleteItsGroupsLaunchHook"
        Effect   = "Allow"
        Action   = ["autoscaling:CompleteLifecycleAction"]
        Resource = ["arn:aws:autoscaling:us-east-1:${local.account_id}:autoScalingGroup:*:autoScalingGroupName/${local.vm_group}"]
      },
      {
        Sid      = "RegisterWithSessionManager"
        Effect   = "Allow"
        Action   = ["ssm:UpdateInstanceInformation"]
        Resource = ["arn:aws:ec2:us-east-1:${local.account_id}:instance/*"]
      },
      {
        Sid    = "OpenSessionManagersChannels"
        Effect = "Allow"
        Action = [
          "ssmmessages:CreateControlChannel",
          "ssmmessages:CreateDataChannel",
          "ssmmessages:OpenControlChannel",
          "ssmmessages:OpenDataChannel",
        ]
        Resource = ["*"]
      },
      local.refuse_passing,
      local.refuse_vm_changes,
    ], local.refusals)
  })
}

# -- Auto Scaling's service-linked role ---------------------------------------------

# Auto Scaling launches and replaces the VM under its service-linked role, which AWS makes on
# an account's first group only for a caller that may create it. The apply role may not, so it
# is made here. An account that already holds it, from a group made by hand, adopts it with
# adopt_autoscaling_role. AWS writes its one managed policy, so it takes no grant from here.
import {
  for_each = var.adopt_autoscaling_role ? toset(["arn:aws:iam::${local.account_id}:role/aws-service-role/autoscaling.amazonaws.com/AWSServiceRoleForAutoScaling"]) : toset([])
  to       = aws_iam_service_linked_role.autoscaling
  id       = each.value
}

resource "aws_iam_service_linked_role" "autoscaling" {
  aws_service_name = "autoscaling.amazonaws.com"
}

# -- each process's role ------------------------------------------------------------

resource "aws_iam_role" "process" {
  for_each = toset(local.components)

  name = "ithildin-shadow-${each.key}"

  # The VM's credential writer replaces each file at half of a one-hour session, as #323
  # says.
  max_session_duration = 3600

  # Trusted by the VM's role's exact ARN, so no other principal in the account can act as a
  # worker. AWS stores the role's unique id once the VM's role exists, so the VM's role is
  # created first.
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { AWS = aws_iam_role.vm.arn }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "process" {
  for_each = toset(local.components)

  name = "run-${each.key}"
  role = aws_iam_role.process[each.key].name

  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = concat(local.grants[each.key], [local.refuse_passing, local.refuse_vm_changes], local.refusals)
  })
}

# -- each role holds its one inline policy, and the apply role one managed policy ----

# A policy added outside OpenTofu, inline or attached, is removed at the owner's next apply.
# tests/test_shadow_bootstrap.py refuses any other policy resource in this configuration.
locals {
  inline_policies = merge(
    {
      apply  = { role = aws_iam_role.apply.name, policy = aws_iam_role_policy.apply.name }
      deploy = { role = aws_iam_role.deploy.name, policy = aws_iam_role_policy.deploy.name }
      vm     = { role = aws_iam_role.vm.name, policy = aws_iam_role_policy.vm.name }
    },
    { for c in local.components : c => { role = aws_iam_role.process[c].name, policy = aws_iam_role_policy.process[c].name } },
  )
}

resource "aws_iam_role_policies_exclusive" "each" {
  for_each = local.inline_policies

  role_name    = each.value.role
  policy_names = [each.value.policy]
}

resource "aws_iam_role_policy_attachments_exclusive" "each" {
  for_each = local.inline_policies

  role_name   = each.value.role
  policy_arns = each.key == "apply" ? [aws_iam_policy.apply_vm.arn] : []
}

# -- outputs ------------------------------------------------------------------------

output "apply_role_arn" {
  description = "The apply role's ARN, for the shadow environment's AWS_SHADOW_APPLY_ROLE_ARN secret."
  value       = aws_iam_role.apply.arn
}

output "deploy_role_arn" {
  description = "The deploy role's ARN, for the shadow environment's AWS_SHADOW_DEPLOY_ROLE_ARN secret."
  value       = aws_iam_role.deploy.arn
}

output "data_role_arn" {
  description = "The data worker's role, which marketlake's RUNTIME_READERS secret and live.tfvars name for shadow."
  value       = aws_iam_role.process["data"].arn
}

output "schedule_boundary_arn" {
  description = "The boundary the session-ready check's schedule role must take, which #323 hands infra/modules/session_ready."
  value       = aws_iam_policy.schedule_boundary.arn
}

output "route_boundary_arn" {
  description = "The boundary the session-ready check's route role must take, which #323 hands infra/modules/session_ready."
  value       = aws_iam_policy.route_boundary.arn
}
