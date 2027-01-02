# Every role an environment runs, the two permissions boundaries the session-ready check's
# roles take, and the managed policy of VM grants its VM change credential holds. Each
# process role's grant comes from 07-deployment.md's "Rule 5: the runtime's credential does
# only what the rules need", narrowed to the calls its code makes at the commit that last
# changed it. A row of that table no code calls yet is left out, so a component that starts a
# new read or write halts until the owner applies the grant here, on every environment that
# calls this module. The deploy role and the VM's role hold what the steps #322 and #323 plan
# need, by #321's plan, before any code calls them. Every policy is a jsonencode() literal
# rather than an aws_iam_policy_document, because under tofu test's mock provider that data
# source returns a random string and no test could read the document. tests/shadow.tftest.hcl
# and tests/paper.tftest.hcl hold each environment's policies whole.
#
# 1. The apply role, for .github/workflows/infra.yml's apply job in the environment's GitHub
#    environment. It plans and applies infra/<environment>. Its IAM writes reach only the
#    session-ready check's two roles, each created only with its boundary attached.
# 2. The deploy role, for the deploy job #322 adds beside #319's publish job, in the
#    environment's GitHub environment. Only an environment with a deploy_workflow has one.
# 3. The VM change role, where apply_changes_vm is false, as on paper, for the job of
#    .github/workflows/infra.yml that changes the VM in the <environment>-vm GitHub
#    environment, after the owner's merge. Where apply_changes_vm is set, as on shadow,
#    the apply role changes the VM and there is no VM change role.
# 4. The VM's role, which the environment's VM holds through its instance profile, and the
#    image build's role, which EC2 Image Builder's build instance holds through its own
#    instance profile while it bakes the VM's image. Each account bakes the image it launches.
# 5. One role per process that calls AWS, each trusting only the VM's role by its exact
#    ARN: the supervisor, the seven workers and the log shipper. The forwarder calls no AWS
#    service, so it has none.
# 6. Where another environment promotes into this one, the promotion job's role and the
#    route of the promotion check, which promotion.tf holds.
#
# Three inputs set how an environment differs. apply_changes_vm makes the apply role the VM
# change credential, as on shadow, rather than a role of its own, and simulated_broker grants
# execution the simulated broker's log, as shadow builds it. Paper sets neither of those two.
# broker_key_read grants execution alone the read of the environment's broker key, which paper
# sets and shadow does not.

locals {
  # The repository's subject template includes repo, context and job_workflow_ref, as
  # infra/test/bootstrap/roles.tf records from a printed token.
  github_subject_prefix = "repo:l3a0@5200900/ithildin-runtime@1437672674"
  workflows             = "l3a0/ithildin-runtime/.github/workflows"

  apply_subject  = "${local.github_subject_prefix}:environment:${local.environment}:job_workflow_ref:${local.workflows}/infra.yml@refs/heads/main"
  deploy_subject = "${local.github_subject_prefix}:environment:${local.environment}:job_workflow_ref:${local.workflows}/${coalesce(var.deploy_workflow, "none")}@refs/heads/main"

  # The VM change role's GitHub environment is the environment's name and -vm, which admits
  # only main, as scripts/setup-repo.sh sets it. Live's names the owner as its reviewer.
  vm_change_subject = "${local.github_subject_prefix}:environment:${local.environment}-vm:job_workflow_ref:${local.workflows}/infra.yml@refs/heads/main"

  # The one account alias runtime/deployment.py's deployment for the environment names.
  account = var.account

  bucket = "arn:aws:s3:::${local.bucket_name}"
  runs   = "${local.bucket}/runs/${local.deployment}"

  # Where the log shipper saves the lines the log group refuses, the whole prefix it lists by.
  saved_log_lines = "heartbeats/${local.deployment}/shipper/"

  queues = "arn:aws:sqs:us-east-1:${local.account_id}:${local.queue_prefix}-*"
  rules  = "arn:aws:events:us-east-1:${local.account_id}:rule/${local.queue_prefix}-*"

  role_arn = "arn:aws:iam::${local.account_id}:role"

  # infra/modules/session_ready names its two roles from its prefix and its deployment.
  session_ready_roles = {
    schedule = "${local.role_arn}/${local.queue_prefix}-session-ready-${local.deployment}-due"
    route    = "${local.role_arn}/${local.queue_prefix}-session-ready-${local.deployment}-route"
  }
  vm_role = "${local.role_arn}/ithildin-${local.environment}-vm"
  # The role EC2 Image Builder's build instance holds.
  image_role = "${local.role_arn}/ithildin-${local.environment}-image"
  # The Auto Scaling group #323 creates, whose launch hook the VM completes.
  vm_group     = "ithildin-${local.environment}-vm"
  vm_group_arn = "arn:aws:autoscaling:us-east-1:${local.account_id}:autoScalingGroup:*:autoScalingGroupName/${local.vm_group}"

  # The configuration that changes the VM, infra/<environment> on shadow, tags every EC2
  # resource it creates for the VM with this tag, at creation. The VM change credential may
  # tag a resource only while creating it, so it can change no resource that its
  # environment's configuration did not create.
  vm_tag_key   = "ithildin:environment"
  vm_tag_value = local.environment

  # The EC2 resources infra/<environment> creates for the VM: its network and its launch template.
  ec2           = "arn:aws:ec2:us-east-1:${local.account_id}"
  vm_network    = [for t in ["vpc", "internet-gateway", "subnet", "route-table", "security-group", "vpc-endpoint"] : "${local.ec2}:${t}/*"]
  vm_template   = "${local.ec2}:launch-template/*"
  vm_tagged     = concat(local.vm_network, [local.vm_template])
  vm_launched   = [for t in ["instance", "volume", "network-interface"] : "${local.ec2}:${t}/*"]
  vm_ec2_create = ["CreateVpc", "CreateInternetGateway", "CreateSubnet", "CreateRouteTable", "CreateSecurityGroup", "CreateVpcEndpoint", "CreateLaunchTemplate", "RunInstances"]

  # Canonical's account, which publishes the Ubuntu image the VM's image is baked from. An
  # image whose owner has an alias, as Canonical's do, gives ec2:Owner that alias, "amazon",
  # which AWS and every publisher it verifies share, rather than the account. So the grant
  # takes both. It stays only until a VM has run on the baked image, so a rollout can still
  # go back to a launch template version made before the image was baked, and #457 removes
  # it then. Image Builder launches the parent image under its own service-linked role, and
  # no grant can name the parent a recipe takes, so the preconditions in
  # infra/modules/vm/vm_image.tf and vm.tf, which refuse any parent Canonical does not own, are
  # the only limit on what the VM's image is baked from.
  canonical    = "099720109477"
  image_owners = [local.canonical, "amazon"]

  # EC2 Image Builder's records of the VM's image: its build settings, component, recipe,
  # distribution and build, each named ithildin-<environment>-vm-<key>, as
  # infra/modules/vm/vm_image.tf names them. Image Builder distributes the image under its own
  # service-linked role, which may share an image, write a launch template or encrypt under
  # another account's key, and no grant can name what a distribution holds. So
  # infra/modules/vm/tests/vm.tftest.hcl, which refuses a distribution that shares, copies,
  # exports, writes anything or names a key, is the only limit on a share with a named
  # account and on the rest, as the preconditions are on the parent. The account's block on
  # public sharing of images, which docs/what-a-person-runs.md's setup checks, also stops a
  # public share. Paper's VM change role holds these grants too, and the test refuses such a
  # distribution with paper's inputs as well as shadow's, for paper's bake, which
  # infra/paper/vm builds by calling the module.
  imagebuilder = "arn:aws:imagebuilder:us-east-1:${local.account_id}"
  vm_image     = "ithildin-${local.environment}-vm"

  # The session-ready check's schedule group and alarms, infra/modules/session_ready's names.
  session_ready = "${local.queue_prefix}-session-ready-${local.deployment}"

  # The processes that call AWS. runtime/deployment.py's WORKERS, the supervisor, and the log
  # shipper, which runs on the host from runtime/units.py's HOST_USERS.
  components = ["supervisor", "data", "alpha", "cost", "risk", "portfolio", "execution", "monitoring", "shipper"]

  # The one parameter execution reads where broker_key_read is set, a SecureString under
  # the account's AWS managed aws/ssm key, whose key policy lets any principal of the
  # account decrypt through SSM, so no kms: grant goes with it.
  broker_key = "arn:aws:ssm:us-east-1:${local.account_id}:parameter/ithildin/${local.environment}/broker/key"

  # Every role here carries these, by 07-deployment.md's "What guards the key inside each
  # environment's account" and environment rule 5. Where broker_key_read is set, execution's
  # role carries key_reader_refusals in place of RefuseTheBrokerKey, and every other role
  # carries all of them.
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
      # The owner's role alone opens a session on the environment's VM. A command, an
      # association and an Instance Connect key are refused too. A change to the VM's user
      # data, its launch template or its group also runs code on it, which refuse_vm_changes
      # below refuses to every role here but the one that changes the VM: the apply role
      # where apply_changes_vm is set, and the VM change role where it is not. The promotion
      # check's route role carries none of these, because it may only send its page.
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
      # into the VM change credential's grants.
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

  # Execution's refusals in place of RefuseTheBrokerKey, where broker_key_read is set. It
  # reads the key by GetParameter alone, and no other parameter.
  key_reader_refusals = [
    {
      Sid      = "RefuseTheBrokerKeysOtherReads"
      Effect   = "Deny"
      Action   = ["ssm:GetParameters", "ssm:GetParameterHistory"]
      Resource = ["arn:aws:ssm:us-east-1:${local.account_id}:parameter/ithildin/*/broker/*"]
    },
    {
      Sid         = "RefuseEveryParameterButTheBrokerKey"
      Effect      = "Deny"
      Action      = ["ssm:GetParameter"]
      NotResource = [local.broker_key]
    },
  ]

  # Every role but the apply role and the VM change role passes no role at all.
  refuse_passing = {
    Sid      = "RefusePassingRoles"
    Effect   = "Deny"
    Action   = ["iam:PassRole"]
    Resource = ["*"]
  }

  # Every role here but the VM change credential is refused each change that runs code on
  # the VM, or that opens its metadata service to its containers: a launch template or a
  # version of one, an instance's user data or metadata options, a new root volume, a group,
  # its refresh, a VM launched outside the group, and a machine image made, copied,
  # restored, enabled or undeprecated in the account, by EC2 or by EC2 Image Builder, since
  # the apply picks the VM's image from this account's images by its tags. Where
  # apply_changes_vm is set, as on shadow, the apply role is the VM change credential.
  # Elsewhere the apply role carries this refusal too, and two roles are spared it: the VM
  # change role, and the promotion check's route role, which carries none of these because
  # it may only send its page.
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
      "ec2:CreateImage",
      "ec2:RegisterImage",
      "ec2:CopyImage",
      "ec2:ImportImage",
      "ec2:CreateRestoreImageTask",
      "ec2:RestoreImageFromRecycleBin",
      "ec2:EnableImage",
      "ec2:DisableImageDeprecation",
      "imagebuilder:Create*",
      "imagebuilder:Update*",
      "imagebuilder:Import*",
      "imagebuilder:StartImagePipelineExecution",
      "imagebuilder:DistributeImage",
      "imagebuilder:RetryImage",
      "imagebuilder:StartResourceStateUpdate",
      "imagebuilder:SendWorkflowStepAction",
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

  # Rule 5 gives execution's and monitoring's roles alone the broker's pages under runs/, the
  # account's settings among them, and monitoring's alone the claims and sent records of its
  # pages.
  refuse_broker_pages = {
    Sid    = "RefuseTheBrokersPages"
    Effect = "Deny"
    Action = ["s3:GetObject"]
    Resource = [
      "${local.runs}/*/execution/recover/account.json",
      "${local.runs}/*/execution/recover/account.attempt-*.json",
      "${local.runs}/*/execution/recover/settings.json",
      "${local.runs}/*/execution/recover/settings.attempt-*.json",
      "${local.runs}/*/execution/send/broker-read-*.json",
      "${local.runs}/*/execution/close/account.json",
      "${local.runs}/*/execution/close/account.attempt-*.json",
      "${local.runs}/*/execution/close/settings.json",
      "${local.runs}/*/execution/close/settings.attempt-*.json",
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
    # The log shipper creates streams in the environment's host log group and writes to
    # them, so it cannot read a line there, delete one or change a retention. It saves the
    # lines that group refuses under one prefix of the bucket, reads them back once the
    # group takes lines again, and writes an empty object over each saved batch it has sent.
    # The bucket's own lifecycle expires every key under heartbeats/, so no delete is
    # granted. The bucket's policy admits the role too, in infra/<environment>/bucket, on
    # shadow and paper. Live's admits it only once the owner rules so.
    shipper = [
      {
        Sid      = "WriteTheHostsLogLines"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = ["arn:aws:logs:us-east-1:${local.account_id}:log-group:${local.host_log_group}:log-stream:*"]
      },
      {
        Sid    = "SaveTheLinesTheLogGroupRefuses"
        Effect = "Allow"
        Action = ["s3:PutObject", "s3:GetObject"]
        # Every event rule in infra/<environment>/routes.json matches the end of a key, and
        # none ends in .jsonl, so no key the shipper writes puts an event on a queue, such as
        # execution's, which a kill switch pull arrives on.
        Resource = ["${local.bucket}/${local.saved_log_lines}*.jsonl"]
      },
      {
        # A write creates a batch only where the key holds none, or lands over one only while
        # it still has the tag the shipper names, so no write lands on a batch blindly. That a
        # batch was sent before the shipper empties it rests on the shipper's own code.
        Sid       = "RefuseSavedLinesWithNeitherCondition"
        Effect    = "Deny"
        Action    = ["s3:PutObject"]
        Resource  = ["${local.bucket}/${local.saved_log_lines}*"]
        Condition = { Null = { "s3:if-none-match" = "true", "s3:if-match" = "true" } }
      },
      {
        # The condition makes a read of a batch that has gone answer 403, not 404.
        Sid       = "ListTheSavedLines"
        Effect    = "Allow"
        Action    = ["s3:ListBucket"]
        Resource  = [local.bucket]
        Condition = { StringEquals = { "s3:prefix" = local.saved_log_lines } }
      },
    ]
    supervisor = concat([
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
      # Every container's restart switch, whose positions each heartbeat carries.
      local.read_restart_switches,
      ], [for s in [
        {
          # The records of each registered sample on the account, which the supervisor ends.
          Sid    = "ReadTheSamplesRecords"
          Effect = "Allow"
          Action = ["s3:GetObject"]
          Resource = [
            "${local.bucket}/accounts/${local.account}/samples/*/ended.json",
            "${local.bucket}/accounts/${local.account}/samples/*/opened.json",
          ]
        },
        {
          # A sample's end. The opening's record is a person's to write.
          Sid      = "CreateASamplesEnd"
          Effect   = "Allow"
          Action   = ["s3:PutObject"]
          Resource = ["${local.bucket}/accounts/${local.account}/samples/*/ended.json"]
        },
        # Only the environment a promotion reaches holds a registered sample.
    ] : s if local.promotes == 1])
    data = [
      local.list_the_bucket,
      local.reads_runs,
      local.refuse_broker_pages,
      local.refuse_monitoring_pages,
      { Sid = "CreateItsStagesBlobs", Effect = "Allow", Action = ["s3:PutObject"], Resource = ["${local.runs}/*/data/*"] },
      merge(local.receives, { Resource = ["arn:aws:sqs:us-east-1:${local.account_id}:${local.queue_prefix}-data"] }),
      {
        # 07-deployment.md's "Who can read marketlake's bucket": the sealed lake and the
        # live segments, each read by its S3 version. The live segments are only those under
        # journal/, the key marketlake's README publishes for them, so this role holds no
        # more of the live prefix than marketlake grants. marketlake's bucket policy narrows
        # the sealed lake further, to the keys it lists, under l3a0/marketlake#1051.
        Sid    = "ReadTheLake"
        Effect = "Allow"
        Action = ["s3:GetObject", "s3:GetObjectVersion"]
        Resource = [
          "arn:aws:s3:::${var.lake_bucket}/${var.lake_prefix}/*",
          "arn:aws:s3:::${var.lake_bucket}/${var.lake_prefix}-live/journal/*",
        ]
      },
      {
        Sid       = "ListTheLake"
        Effect    = "Allow"
        Action    = ["s3:ListBucket"]
        Resource  = ["arn:aws:s3:::${var.lake_bucket}"]
        Condition = { StringLike = { "s3:prefix" = ["${var.lake_prefix}/*", "${var.lake_prefix}-live/journal/*"] } }
      },
    ]
    execution = concat([
      local.list_the_bucket,
      local.reads_runs,
      local.refuse_monitoring_pages,
      {
        # Its stages' blobs, the broker's pages included, a run's takeovers and switch
        # captures, and each instance's boot and start records.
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
        # The kill switch, which a pull for an order or fill the platform did not send
        # creates, as execution/outside_pull.py says. The bucket refuses every runtime write
        # without If-None-Match, so execution creates the switch where none stands and never
        # writes over one, a person's pull included.
        Sid      = "CreateTheKillSwitch"
        Effect   = "Allow"
        Action   = ["s3:PutObject"]
        Resource = ["${local.bucket}/accounts/${local.account}/switch.json"]
      },
      ], var.simulated_broker ? [
      {
        # The simulated broker's log, one blob per call to it. The bucket refuses every
        # write under sim/ without If-None-Match, so a call is created once and never
        # changed, and the role reads each call back to rebuild the broker's book.
        Sid      = "CreateAndReadTheSimulatedBrokersCalls"
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:GetObject"]
        Resource = ["${local.bucket}/sim/${local.account}/*"]
      },
      ] : [], var.broker_key_read ? [
      {
        # The broker key, read decrypted into execution's memory at each build of the
        # broker. key_reader_refusals narrows RefuseTheBrokerKey to every other read.
        Sid      = "ReadTheBrokerKey"
        Effect   = "Allow"
        Action   = ["ssm:GetParameter"]
        Resource = [local.broker_key]
      },
      ] : [], [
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
    ])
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
        # The owner's caps, and the owner's blobs under releases/: what a clear names, and what
        # confirms an outside fill. Reading the journal's book needs them wherever one stands,
        # so without them the daily report's figures go missing. The replay of each decision
        # copies them into its own folder too. Monitoring writes none of them.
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
  name        = "ithildin-${local.environment}-session-ready-schedule-boundary"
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
  name        = "ithildin-${local.environment}-session-ready-route-boundary"
  description = "The most the session-ready check's route role may ever do: invoke the push topic's API destination."

  # docs/what-a-person-runs.md's "Write the session-ready route's address" names the
  # destination ithildin-<e>-push, and EventBridge adds an id after the name.
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "InvokeThePushDestination"
      Effect   = "Allow"
      Action   = ["events:InvokeApiDestination"]
      Resource = ["arn:aws:events:us-east-1:${local.account_id}:api-destination/ithildin-${local.environment}-push/*"]
    }]
  })
}

# -- the apply role -----------------------------------------------------------------

resource "aws_iam_role" "apply" {
  name = "ithildin-${local.environment}-apply"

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
# ssm:Get*, with every read listed. On the environment's bucket, whose settings and objects
# are the owner's and the runtime's, it holds no grant. It creates, reads and changes the
# session-ready check, and, where apply_changes_vm is set, the VM's group, its network, its
# launch template and its refresh, through aws_iam_policy.apply_vm below, each named by the
# environment's own names, or tagged at creation with its tag where EC2 gives the name only
# after the create, and it deletes none of them. The calls are those hashicorp/aws 6.73.0,
# which infra/shadow/.terraform.lock.hcl pins, makes for each resource #323 adds, read from
# the provider's source at that tag, and those the shadow apply job makes to start and watch
# a refresh. Where apply_changes_vm is set it is the VM change credential, and every other
# role carries refuse_vm_changes. Elsewhere it carries refuse_vm_changes too.
resource "aws_iam_role_policy" "apply" {
  name = "apply-infra-${local.environment}"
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
        Sid    = "ReadAndWriteInfra${local.titled}sStateAndLock"
        Effect = "Allow"
        Action = ["s3:GetObject", "s3:PutObject"]
        Resource = [
          "arn:aws:s3:::${var.state_bucket}/${local.environment}/terraform.tfstate",
          "arn:aws:s3:::${var.state_bucket}/${local.environment}/terraform.tfstate.tflock",
        ]
      },
      {
        Sid      = "ReleaseTheLock"
        Effect   = "Allow"
        Action   = ["s3:DeleteObject"]
        Resource = ["arn:aws:s3:::${var.state_bucket}/${local.environment}/terraform.tfstate.tflock"]
      },
      {
        Sid    = "ManageThe${local.titled}Queues"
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
        Sid    = "ManageThe${local.titled}Rules"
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
        # OpenTofu reads each alarm back after it writes it. Shadow's apply role also reads
        # every alarm through the VM's managed grants, which paper's apply role lacks.
        Sid    = "ManageTheSessionReadyAlarms"
        Effect = "Allow"
        Action = [
          "cloudwatch:PutMetricAlarm",
          "cloudwatch:DescribeAlarms",
          "cloudwatch:ListTagsForResource",
        ]
        Resource = [
          "arn:aws:cloudwatch:us-east-1:${local.account_id}:alarm:${local.session_ready}",
          "arn:aws:cloudwatch:us-east-1:${local.account_id}:alarm:${local.session_ready}-schedule",
        ]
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
        # Rules only grow. infra.yml's apply job for the environment refuses a plan that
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
        NotResource = concat(
          [local.session_ready_roles.schedule, local.session_ready_roles.route],
          var.apply_changes_vm ? [local.vm_role, local.image_role] : [],
        )
      },
    ], var.apply_changes_vm ? [] : [local.refuse_vm_changes], local.refusals)
  })
}

# The grants on the VM's network, image, launch template, group and refresh, which the VM
# change credential holds: the apply role's managed policy where apply_changes_vm is set, and
# the VM change role's elsewhere. IAM caps the inline policies of one role at 10,240
# characters, white space aside, and the apply role's grants passed that once #323 added the
# VM group. So these sit in a managed policy of the one role alone, which IAM caps at 6,144.
# The refusals every role here carries stay in the role's inline policy, and a Deny there
# refuses across both. tests/policies/shadow/apply-vm.json and
# tests/policies/paper/vm-change-vm.json pin each environment's. Shadow's is the larger and
# sits near the 6,144-character cap, so a grant that no longer fits goes in a second managed
# policy, attached through the same lookup in aws_iam_role_policy_attachments_exclusive.each.
locals {
  vm_grants = [
    {
      # The VM's role to its launch template, and the image build's role to Image
      # Builder's infrastructure, which hands it to the build instance.
      Sid       = "PassTheVMsAndTheImageBuildsRolesToEC2"
      Effect    = "Allow"
      Action    = ["iam:PassRole"]
      Resource  = [local.vm_role, local.image_role]
      Condition = { StringEquals = { "iam:PassedToService" = "ec2.amazonaws.com" } }
    },
    {
      # Image Builder's records of the VM's image, of every kind, under the VM's name
      # alone, made, read and changed but never deleted. A failed build leaves its records
      # in OpenTofu's state, so a later apply that moves a setting outside the image's key,
      # such as the machine type or a tag, changes them in place.
      Sid    = "BuildTheVMsImage"
      Effect = "Allow"
      Action = [
        "imagebuilder:CreateComponent",
        "imagebuilder:CreateImageRecipe",
        "imagebuilder:CreateDistributionConfiguration",
        "imagebuilder:CreateInfrastructureConfiguration",
        "imagebuilder:UpdateInfrastructureConfiguration",
        "imagebuilder:UpdateDistributionConfiguration",
        "imagebuilder:CreateImage",
        "imagebuilder:GetComponent",
        "imagebuilder:GetImageRecipe",
        "imagebuilder:GetDistributionConfiguration",
        "imagebuilder:GetInfrastructureConfiguration",
        "imagebuilder:GetImage",
        "imagebuilder:TagResource",
        "imagebuilder:UntagResource",
        "imagebuilder:ListTagsForResource",
      ]
      Resource = ["${local.imagebuilder}:*/${local.vm_image}*"]
    },
    {
      # The build's default workflow is AWS's, and Image Builder checks the build
      # instance's profile.
      Sid    = "ReadImageBuildersWorkflowAndTheBuildsProfile"
      Effect = "Allow"
      Action = ["imagebuilder:GetWorkflow", "iam:GetInstanceProfile"]
      Resource = [
        "arn:aws:imagebuilder:us-east-1:aws:workflow/*",
        "arn:aws:iam::${local.account_id}:instance-profile/ithildin-${local.environment}-image",
      ]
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
        "autoscaling:DescribeScheduledActions",
        "autoscaling:DescribeTags",
        "cloudwatch:DescribeAlarms",
      ]
      Resource = ["*"]
    },
    {
      # Each resource a create makes must carry the environment's tag from the start. The VPC has a
      # statement of its own, so a create inside a VPC that carries no tag, which names
      # that VPC too, finds no grant here.
      Sid       = "CreateTheVMsVPCWith${local.titled}sTag"
      Effect    = "Allow"
      Action    = ["ec2:CreateVpc"]
      Resource  = ["${local.ec2}:vpc/*"]
      Condition = { StringEquals = { "aws:RequestTag/${local.vm_tag_key}" = local.vm_tag_value } }
    },
    {
      Sid    = "CreateTheVMsNetworkAndTemplateWith${local.titled}sTag"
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
      # resources that carry the environment's tag. A launch from the template names the template,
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
      # The VM's image this account's build made, which carries the environment's tag from
      # Image Builder's distribution. No role here may make an image or add that tag later.
      Sid      = "LaunchTheImagesThisAccountBakesForTheVM"
      Effect   = "Allow"
      Action   = ["ec2:RunInstances"]
      Resource = ["arn:aws:ec2:us-east-1::image/*"]
      Condition = { StringEquals = {
        "ec2:Owner"                           = local.account_id
        "aws:ResourceTag/${local.vm_tag_key}" = local.vm_tag_value
      } }
    },
    {
      # The group, its launch hook and its tags, by its name. A group created with a hook
      # puts the hook in a second call and sets the group's size in a third, an update. It
      # may write the group's scheduled actions, which are to hold its hours, and delete none.
      Sid    = "ManageTheVMsGroupAndRefresh"
      Effect = "Allow"
      Action = [
        "autoscaling:CreateAutoScalingGroup",
        "autoscaling:UpdateAutoScalingGroup",
        "autoscaling:PutLifecycleHook",
        "autoscaling:PutScheduledUpdateGroupAction",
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

  # Shadow keeps the grant to launch Canonical's images only until a VM has run on its baked
  # image, as #457 says. The VM change role never holds it, because a template made under it
  # names a baked image from its first version.
  vm_change_grants = [for s in local.vm_grants : s if s.Sid != "LaunchOnlyImagesAWSOrCanonicalPublish"]
}

# The apply role's managed policy of VM grants, where apply_changes_vm is set. The
# description names no image, because a change to a managed policy's description replaces
# the policy, which IAM refuses while a role holds it, so tests/shadow.tftest.hcl pins it to
# the text shadow has applied.
resource "aws_iam_policy" "apply_vm" {
  count = var.apply_changes_vm ? 1 : 0

  name        = "ithildin-${local.environment}-apply-vm"
  description = "The ${local.environment} apply role's grants on the VM's network, launch template, group and refresh."

  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = local.vm_grants
  })
}

# -- the VM change role ---------------------------------------------------------------

# Where the apply role is no VM change credential, as on paper, this role changes the VM. Reach
# to the VM is reach to the environment's broker key, so it trusts only infra.yml on main in
# the <environment>-vm GitHub environment, which admits only main, as
# 07-deployment.md's "Which credentials each runtime account holds" says. It plans and applies
# infra/<environment>/vm alone, whose state sits under its own key.
resource "aws_iam_role" "vm_change" {
  count = var.apply_changes_vm ? 0 : 1

  name = "ithildin-${local.environment}-vm-change"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = local.github_oidc_provider_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub" = local.vm_change_subject
        }
      }
    }]
  })

  depends_on = [aws_iam_openid_connect_provider.github]
}

# Its own state and lock, which the managed policy below leaves out, since that policy sits
# near IAM's 6,144 characters, and every refusal the other roles carry but the refusal of VM
# changes. It passes the VM's role and the image build's role and no other, and the managed
# policy passes those two to EC2 alone.
resource "aws_iam_role_policy" "vm_change" {
  count = var.apply_changes_vm ? 0 : 1

  name = "change-${local.environment}s-vm"
  role = aws_iam_role.vm_change[0].name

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
        Sid    = "ReadAndWriteInfra${local.titled}VMsStateAndLock"
        Effect = "Allow"
        Action = ["s3:GetObject", "s3:PutObject"]
        Resource = [
          "arn:aws:s3:::${var.state_bucket}/${local.environment}-vm/terraform.tfstate",
          "arn:aws:s3:::${var.state_bucket}/${local.environment}-vm/terraform.tfstate.tflock",
        ]
      },
      {
        Sid      = "ReleaseTheLock"
        Effect   = "Allow"
        Action   = ["s3:DeleteObject"]
        Resource = ["arn:aws:s3:::${var.state_bucket}/${local.environment}-vm/terraform.tfstate.tflock"]
      },
      {
        Sid         = "RefusePassingAnyOtherRole"
        Effect      = "Deny"
        Action      = ["iam:PassRole"]
        NotResource = [local.vm_role, local.image_role]
      },
    ], local.refusals)
  })
}

resource "aws_iam_policy" "vm_change" {
  count = var.apply_changes_vm ? 0 : 1

  name        = "ithildin-${local.environment}-vm-change-vm"
  description = "The ${local.environment} VM change role's grants on the VM's network, image, launch template, group and refresh."

  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = local.vm_change_grants
  })
}

# -- the deploy role ----------------------------------------------------------------

resource "aws_iam_role" "deploy" {
  count = var.deploy_workflow == null ? 0 : 1

  name = "ithildin-${local.environment}-deploy"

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
  count = var.deploy_workflow == null ? 0 : 1

  name = "deploy-to-${local.environment}"
  role = aws_iam_role.deploy[0].name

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
  name = "ithildin-${local.environment}-vm"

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
  name = "ithildin-${local.environment}-vm"
  role = aws_iam_role.vm.name
}

# What #323's host steps need, each on the environment's own resources, and nothing else. The
# Session Manager agent's own calls are written out rather than taken from AWS's
# AmazonSSMManagedInstanceCore, which also grants reading every parameter and receiving
# remote commands.
resource "aws_iam_role_policy" "vm" {
  name = "run-${local.environment}s-host"
  role = aws_iam_role.vm.name

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      local.list_the_bucket,
      {
        # The pin check: the pin, the records that admit a digest, the block records that
        # refuse one, the strategies' pin and the bundles it can name, and the day's plan, whose
        # release and strategies a VM that boots mid-session runs. No worker's role reads a
        # bundle, since the host hands each worker the bytes.
        Sid    = "ReadThePinItsRecordsAndEachRunsPlan"
        Effect = "Allow"
        Action = ["s3:GetObject"]
        Resource = [
          "${local.bucket}/release/pin.json",
          "${local.bucket}/release/deploys/*",
          "${local.bucket}/release/promotions/*",
          "${local.bucket}/release/blocked/*",
          "${local.bucket}/release/bundle.json",
          "${local.bucket}/release/bundles/*",
          "${local.runs}/*/plan.json",
        ]
      },
      {
        # The host's failure handler, as root, halts a run when a component the order path
        # needs reaches its restart cap: it creates the component's cap record, then the
        # run's halt, each only where absent, as 07-deployment.md's "What reaching a
        # component's restart cap does" says. It can add a halt and never clear one.
        Sid    = "CreateARunsHaltAndItsCapRecords"
        Effect = "Allow"
        Action = ["s3:PutObject"]
        Resource = [
          "${local.runs}/????-??-??/halt.json",
          "${local.runs}/????-??-??/caps/*.json",
        ]
      },
      {
        Sid      = "ReadThePingAndPushAddresses"
        Effect   = "Allow"
        Action   = ["ssm:GetParameter", "ssm:GetParameters"]
        Resource = ["arn:aws:ssm:us-east-1:${local.account_id}:parameter/ithildin/${local.environment}/heartbeat/*"]
      },
      # The host reads a container's restart switch at each of its starts, restart.tf's.
      local.read_restart_switches,
      {
        Sid      = "AssumeEachProcesssRole"
        Effect   = "Allow"
        Action   = ["sts:AssumeRole"]
        Resource = [for c in local.components : "${local.role_arn}/ithildin-${local.environment}-${c}"]
      },
      {
        Sid      = "CompleteItsGroupsLaunchHook"
        Effect   = "Allow"
        Action   = ["autoscaling:CompleteLifecycleAction"]
        Resource = ["arn:aws:autoscaling:us-east-1:${local.account_id}:autoScalingGroup:*:autoScalingGroupName/${local.vm_group}"]
      },
      {
        # The settings step reads why the group launched this VM, so the supervisor can tell
        # a deploy from an unplanned replacement, as #744 asks. The host's `ended` step reads
        # which VMs the group has ended, so execution can take over a send stage one of them
        # claimed, as #788 asks. The service authorization
        # reference lists no resource type and no condition key of its own for this action,
        # so it takes no resource but "*", and the global key aws:RequestedRegion holds it
        # to the region the group runs in. It only reads, and the answer names no secret.
        Sid       = "ReadWhyItsGroupLaunchedIt"
        Effect    = "Allow"
        Action    = ["autoscaling:DescribeScalingActivities"]
        Resource  = ["*"]
        Condition = { StringEquals = { "aws:RequestedRegion" = "us-east-1" } }
      },
      ], [for s in [
        {
          # Paper's VM stays up while the overnight replay works and ends itself once the
          # night's work is done, as #1008 asks, by lowering its own group's size to 0. IAM
          # has no condition on the size asked for, so the group's maximum is the bound.
          Sid      = "SetItsOwnGroupsSize"
          Effect   = "Allow"
          Action   = ["autoscaling:SetDesiredCapacity"]
          Resource = [local.vm_group_arn]
        },
        {
          # It never ends itself while the group replaces VMs. This read takes no resource but
          # "*" either, and names no secret.
          Sid       = "ReadItsGroupsRefreshes"
          Effect    = "Allow"
          Action    = ["autoscaling:DescribeInstanceRefreshes"]
          Resource  = ["*"]
          Condition = { StringEquals = { "aws:RequestedRegion" = "us-east-1" } }
        },
        # Only the environment a promotion reaches replays a sample overnight.
      ] : s if local.promotes == 1], [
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

# -- the image build's role ---------------------------------------------------------

# EC2 Image Builder bakes the VM's image, from infra/modules/vm/vm_image.tf, on a build
# instance that holds this role, in every environment, because each account bakes the image
# it launches rather than copy another account's, as 07-deployment.md's "Where the VM's
# image comes from" says. The build reaches the internet for its packages and needs no AWS
# resource of the environment's.
resource "aws_iam_role" "image" {
  name = "ithildin-${local.environment}-image"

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

resource "aws_iam_instance_profile" "image" {
  name = "ithildin-${local.environment}-image"
  role = aws_iam_role.image.name
}

# Image Builder runs the build's steps through the Systems Manager agent, so the build
# instance takes the agent's own calls, written out as the VM's are, and the calls AWS's
# EC2InstanceProfileForImageBuilder grants, narrowed to the VM's image: its component, the
# key Image Builder encrypts a component with, its agent's download and its log group.
resource "aws_iam_role_policy" "image" {
  name = "build-${local.environment}s-image"
  role = aws_iam_role.image.name

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Sid      = "ReadTheVMsImageComponent"
        Effect   = "Allow"
        Action   = ["imagebuilder:GetComponent"]
        Resource = ["${local.imagebuilder}:component/${local.vm_image}-*"]
      },
      {
        Sid      = "DecryptTheComponentThroughImageBuilder"
        Effect   = "Allow"
        Action   = ["kms:Decrypt"]
        Resource = ["*"]
        Condition = {
          "ForAnyValue:StringEquals" = { "kms:EncryptionContextKeys" = "aws:imagebuilder:arn" }
          StringEquals               = { "kms:ViaService" = "imagebuilder.us-east-1.amazonaws.com" }
        }
      },
      {
        Sid      = "DownloadImageBuildersAgent"
        Effect   = "Allow"
        Action   = ["s3:GetObject"]
        Resource = ["arn:aws:s3:::ec2imagebuilder*"]
      },
      {
        # Into the one group logs.tf makes with its retention, which the image names, so the
        # build makes no group of its own.
        Sid      = "WriteTheBuildsLog"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = ["arn:aws:logs:us-east-1:${local.account_id}:log-group:${local.image_log_group}:log-stream:*"]
      },
      {
        Sid      = "RegisterWithSystemsManager"
        Effect   = "Allow"
        Action   = ["ssm:UpdateInstanceInformation"]
        Resource = ["arn:aws:ec2:us-east-1:${local.account_id}:instance/*"]
      },
      {
        Sid    = "TakeImageBuildersSteps"
        Effect = "Allow"
        Action = [
          "ec2messages:AcknowledgeMessage",
          "ec2messages:DeleteMessage",
          "ec2messages:FailMessage",
          "ec2messages:GetEndpoint",
          "ec2messages:GetMessages",
          "ec2messages:SendReply",
          "ssmmessages:CreateControlChannel",
          "ssmmessages:OpenControlChannel",
        ]
        Resource = ["*"]
      },
      local.refuse_passing,
      local.refuse_vm_changes,
    ], local.refusals)
  })
}

# Image Builder launches the build instance and makes the image under its service-linked
# role, which AWS makes on first use only for a caller that may create it. Neither the apply
# role nor the VM change role may, so it is made here. An account that already holds it
# adopts it, with the root's adopt_imagebuilder_role, as docs/what-a-person-runs.md's step 3
# of "Set it up" says.
resource "aws_iam_service_linked_role" "imagebuilder" {
  aws_service_name = "imagebuilder.amazonaws.com"
}

# The image build's role and Image Builder's service-linked role were made only where
# apply_changes_vm was set, as one of a count, until every environment baked its own image.
# These carry shadow's into the addresses they hold now, so shadow's next apply moves them and
# changes nothing.
moved {
  from = aws_iam_role.image[0]
  to   = aws_iam_role.image
}

moved {
  from = aws_iam_instance_profile.image[0]
  to   = aws_iam_instance_profile.image
}

moved {
  from = aws_iam_role_policy.image[0]
  to   = aws_iam_role_policy.image
}

moved {
  from = aws_iam_service_linked_role.imagebuilder[0]
  to   = aws_iam_service_linked_role.imagebuilder
}

# -- Auto Scaling's service-linked role ---------------------------------------------

# Auto Scaling launches and replaces the VM under its service-linked role, which AWS makes on
# an account's first group only for a caller that may create it. The apply role may not, so it
# is made here, on every environment, so the VM group's first create finds it whichever role
# makes the group. An account that already holds it, from a group made by hand, adopts it
# with the root's adopt_autoscaling_role. AWS writes its one managed policy, so it takes no
# grant from here.
resource "aws_iam_service_linked_role" "autoscaling" {
  aws_service_name = "autoscaling.amazonaws.com"
}

# -- each process's role ------------------------------------------------------------

resource "aws_iam_role" "process" {
  for_each = toset(local.components)

  name = "ithildin-${local.environment}-${each.key}"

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
    Version = "2012-10-17"
    Statement = concat(
      local.grants[each.key],
      [local.refuse_passing, local.refuse_vm_changes],
      [for r in local.key_reader_refusals : r if local.reads_the_key[each.key]],
      [for r in local.refusals : r if !(local.reads_the_key[each.key] && r.Sid == "RefuseTheBrokerKey")],
    )
  })
}

locals {
  # Only execution reads the broker key, and only where broker_key_read is set.
  reads_the_key = { for c in local.components : c => var.broker_key_read && c == "execution" }
}

# -- each role holds its one inline policy, and the VM change credential one managed one --

# A policy added outside OpenTofu, inline or attached, is removed at the owner's next apply.
# tests/test_shadow_bootstrap.py refuses any other policy resource in this configuration.
locals {
  inline_policies = merge(
    {
      apply = { role = aws_iam_role.apply.name, policy = aws_iam_role_policy.apply.name }
      vm    = { role = aws_iam_role.vm.name, policy = aws_iam_role_policy.vm.name }
      image = { role = aws_iam_role.image.name, policy = aws_iam_role_policy.image.name }
    },
    { for r in aws_iam_role.vm_change : "vm-change" => { role = r.name, policy = aws_iam_role_policy.vm_change[0].name } },
    { for d in aws_iam_role.deploy : "deploy" => { role = d.name, policy = aws_iam_role_policy.deploy[0].name } },
    { for r in aws_iam_role.promotion : "promotion" => { role = r.name, policy = aws_iam_role_policy.promotion[0].name } },
    { for r in aws_iam_role.promotion_route : "promotion-route" => { role = r.name, policy = aws_iam_role_policy.promotion_route[0].name } },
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
  policy_arns = lookup({ "apply" = aws_iam_policy.apply_vm[*].arn, "vm-change" = aws_iam_policy.vm_change[*].arn }, each.key, [])
}
