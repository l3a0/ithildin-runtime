"""Shadow's bootstrap agrees with the release's table, and each role does what Rule 5 asks.

Shadow's and paper's bootstraps both call `infra/modules/bootstrap`, whose
`tests/shadow.tftest.hcl` pins each shadow role's whole policy to a file under
`tests/policies/shadow/`, which were rendered from the code, so a policy and its file agree
by construction. Paper's files under `tests/policies/paper/` are held here equal to shadow's
with shadow's names made paper's, apart from the differences the module's inputs make. The
evaluator below reads shadow's files, and paper's again with each row's names made paper's,
which paper's row in the release's table gives. The
apply role's grants pass IAM's limit on one role's inline policies, so its VM grants sit in a
managed policy, `apply-vm.json`, and the apply role is read here as both files together. On
paper the VM change role holds those grants instead, in `vm-change-vm.json`, and is read as
that file and `vm-change.json` together.
These tests judge the files from the other side: a small evaluator of IAM's allow and deny
reads each file and answers whether a role may make one call on one key, which
`core/keys.py` builds, so a grant too narrow for a call the code makes, or wide enough for
one Rule 5 refuses, fails here. The evaluator shares nothing with `roles.tf`.

It reads only what these policies use: an action or resource with `*` and `?`, a
`NotResource`, and Allow and Deny. IAM decides a condition on the request, so a statement
with one is read the way that is safe for each row: a conditional Deny refuses nothing,
since a refusal a row relies on must hold whatever the request carries, and a
conditional Allow grants the call when a row asks whether it is refused, since some
request may meet it, and does not when a row asks whether it is allowed. Square brackets
are plain text in IAM, so they are matched as written.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from ithildinruntime.adapters.ready import NAMESPACE
from ithildinruntime.core import REPLAY_OUTPUT, REPLAY_STAGE, Mode, keys
from ithildinruntime.runtime.deployment import ENVIRONMENTS, WORKERS

SHADOW = ENVIRONMENTS["shadow"]
PAPER = ENVIRONMENTS["paper"]
ACCOUNT = SHADOW.deployment.account
DEPLOYMENT = SHADOW.deployment.name
ROOT = Path(__file__).parents[1]
INFRA = ROOT / "infra" / "shadow"
MODULE = ROOT / "infra" / "modules" / "bootstrap"
# The drift check's role, report and alarms, which the module calls, and test's bootstrap too.
DRIFT = ROOT / "infra" / "modules" / "drift"
POLICIES = MODULE / "tests" / "policies" / "shadow"
PAPER_POLICIES = MODULE / "tests" / "policies" / PAPER.name
# Another environment's account and VM group, which no shadow role may reach.
OTHER_ACCOUNT = PAPER.deployment.account
OTHER_VM = f"{PAPER.queue_prefix}-vm"
BUCKET = f"arn:aws:s3:::{SHADOW.bucket}"
REGION_ACCOUNT = "us-east-1:000000000000"

RUN = keys.run_part(Mode.SHADOW, date(2026, 12, 2), date(2026, 12, 2))
AT = datetime(2026, 12, 2, 20, 40, tzinfo=UTC)
SHA = "a" * 64
INSTANCE = f"arn:aws:ec2:{REGION_ACCOUNT}:instance/i-1"
# Where the log shipper saves the lines its log group refuses.
SAVED = keys.heartbeats_prefix(DEPLOYMENT, "shipper")


# The managed policy each role holds beside its inline one, by its file's name, in each
# environment's folder.
ATTACHED = {"apply": "apply-vm"}
PAPER_ATTACHED = {"vm-change": "vm-change-vm"}


def _policy(role: str, folder: Path = POLICIES) -> list[dict]:
    attached = (ATTACHED if folder == POLICIES else PAPER_ATTACHED).get(role)
    files = [role, *([attached] if attached else [])]
    return [s for f in files for s in json.loads((folder / f"{f}.json").read_text())["Statement"]]


def _listed(value: str | list[str]) -> list[str]:
    return [value] if isinstance(value, str) else value


def _pattern(pattern: str, *, ignore_case: bool) -> re.Pattern[str]:
    # IAM's wildcards are `*` and `?` alone, so every other character is matched as written.
    text = "".join({"*": ".*", "?": "."}.get(c, re.escape(c)) for c in pattern)
    return re.compile(text, re.IGNORECASE | re.DOTALL if ignore_case else re.DOTALL)


def _matches(patterns: list[str], value: str, *, ignore_case: bool = False) -> bool:
    return any(_pattern(p, ignore_case=ignore_case).fullmatch(value) for p in patterns)


def _covers(statement: dict, action: str, resource: str) -> bool:
    if "NotAction" in statement:
        if _matches(_listed(statement["NotAction"]), action, ignore_case=True):
            return False
    elif not _matches(_listed(statement["Action"]), action, ignore_case=True):
        return False
    if "NotResource" in statement:
        return not _matches(_listed(statement["NotResource"]), resource)
    return _matches(_listed(statement["Resource"]), resource)


def _refuses(statement: dict, action: str, resource: str) -> bool:
    return (
        statement["Effect"] == "Deny"
        and "Condition" not in statement
        and _covers(statement, action, resource)
    )


def allowed(
    role: str,
    action: str,
    resource: str,
    *,
    even_if_conditional: bool = False,
    folder: Path = POLICIES,
) -> bool:
    """IAM's answer for `role`'s own policy alone: an explicit deny wins, then any allow.

    `even_if_conditional` counts an Allow that carries a condition, which a row expecting
    a refusal asks for, since some request may meet the condition. `folder` holds the
    environment's policy files, shadow's by default.
    """
    statements = _policy(role, folder)
    if any(_refuses(s, action, resource) for s in statements):
        return False
    return any(
        s["Effect"] == "Allow"
        and (even_if_conditional or "Condition" not in s)
        and _covers(s, action, resource)
        for s in statements
    )


def obj(key: str) -> str:
    return f"{BUCKET}/{key}"


def queue(component: str) -> str:
    return f"arn:aws:sqs:{REGION_ACCOUNT}:{SHADOW.queue_name(component)}"


def rule(name: str) -> str:
    return f"arn:aws:events:{REGION_ACCOUNT}:rule/{name}"


def parameter(path: str) -> str:
    return f"arn:aws:ssm:{REGION_ACCOUNT}:parameter{path}"


def ec2(resource: str) -> str:
    return f"arn:aws:ec2:{REGION_ACCOUNT}:{resource}"


def group(name: str) -> str:
    return f"arn:aws:autoscaling:{REGION_ACCOUNT}:autoScalingGroup:u-1:autoScalingGroupName/{name}"


def schedule(name: str) -> str:
    return f"arn:aws:scheduler:{REGION_ACCOUNT}:{name}"


def alarm(name: str) -> str:
    return f"arn:aws:cloudwatch:{REGION_ACCOUNT}:alarm:{name}"


VM_GROUP = group("ithildin-shadow-vm")
READY = f"{SHADOW.queue_prefix}-session-ready-{DEPLOYMENT}"


def stage(stage_name: str, name: str = "result") -> str:
    if name == "result":
        return obj(keys.result_key(DEPLOYMENT, RUN, AT, stage_name))
    return obj(keys.output_key(DEPLOYMENT, RUN, AT, stage_name, name))


PROCESSES = ("supervisor", *WORKERS, "shipper")
EVERY_ROLE = ("apply", "deploy", "vm", "image", "drift", *PROCESSES)


def imagebuilder(resource: str) -> str:
    return f"arn:aws:imagebuilder:{REGION_ACCOUNT}:{resource}"


# A name of the VM's image's Image Builder records, which carry the image's key.
KEYED = "ithildin-shadow-vm-0123456789abcdef"


def log_group(name: str) -> str:
    return f"arn:aws:logs:{REGION_ACCOUNT}:log-group:{name}:*"


def stream(group: str, name: str = "ithildin-data@1.service/0a") -> str:
    return f"arn:aws:logs:{REGION_ACCOUNT}:log-group:{group}:log-stream:{name}"


def image(name: str = "ami-1") -> str:
    return f"arn:aws:ec2:us-east-1::image/{name}"


# (role, action, resource, allowed). Each allowed row is a call the code makes at the
# commit that wrote it, and each refused row is one Rule 5 refuses.
ROWS = [
    # Each stage creates its own blobs, and no other stage's.
    ("data", "s3:PutObject", stage("data", "snapshot"), True),
    ("data", "s3:PutObject", stage("alpha/chan_bollinger"), False),
    ("alpha", "s3:PutObject", stage("alpha/chan_bollinger", "forecast"), True),
    ("alpha", "s3:PutObject", stage("data"), False),
    ("cost", "s3:PutObject", stage("cost/chan_bollinger", "schedule"), True),
    ("risk", "s3:PutObject", stage("risk", "constraints"), True),
    ("portfolio", "s3:PutObject", stage("portfolio", "target"), True),
    ("portfolio", "s3:PutObject", stage("execution/send"), False),
    ("risk", "s3:GetObject", stage("execution/recover", "caps"), True),
    # The broker's pages are execution's and monitoring's alone.
    ("execution", "s3:PutObject", obj(keys.broker_read_key(DEPLOYMENT, RUN, AT, 1)), True),
    ("monitoring", "s3:GetObject", obj(keys.broker_read_key(DEPLOYMENT, RUN, AT, 1)), True),
    *[
        (role, "s3:GetObject", obj(keys.broker_read_key(DEPLOYMENT, RUN, AT, 1)), False)
        for role in ("supervisor", "data", "alpha", "cost", "risk", "portfolio")
    ],
    *[
        (role, "s3:GetObject", stage("execution/recover", "account"), False)
        for role in ("supervisor", "data", "alpha", "cost", "risk", "portfolio")
    ],
    # The read after the close stores the same pages, and its attempts beside them.
    ("monitoring", "s3:GetObject", stage("execution/close", "account"), True),
    *[
        (role, "s3:GetObject", key, False)
        for role in ("supervisor", "data", "alpha", "cost", "risk", "portfolio")
        for captured in ("execution/recover", "execution/close")
        for name in ("account", "settings")
        for key in (
            stage(captured, name),
            obj(keys.attempt_key(DEPLOYMENT, RUN, AT, captured, name, 2)),
        )
    ],
    # The account's settings, which the account check reads (#659), are kept the same way.
    *[
        (role, action, stage(captured, "settings"), True)
        for role, action in (("execution", "s3:PutObject"), ("monitoring", "s3:GetObject"))
        for captured in ("execution/recover", "execution/close")
    ],
    # Monitoring's pages are its own.
    ("monitoring", "s3:PutObject", obj(keys.page_claim_key(DEPLOYMENT, RUN, "late")), True),
    ("supervisor", "s3:GetObject", obj(keys.page_claim_key(DEPLOYMENT, RUN, "late")), False),
    ("monitoring", "s3:PutObject", obj(keys.load_claim_key("decisions", "near")), True),
    # The apply role reads nothing a run holds.
    ("apply", "s3:GetObject", obj(keys.plan_key(DEPLOYMENT, RUN)), False),
    ("apply", "s3:GetObject", obj(keys.run_stop_key(DEPLOYMENT, RUN)), False),
    ("apply", "s3:GetObject", stage("execution/recover", "account"), False),
    ("apply", "s3:GetObject", obj(keys.journal_entry_key(ACCOUNT, 1)), False),
    ("apply", "s3:PutObject", obj(keys.plan_key(DEPLOYMENT, RUN)), False),
    # Only the owner lifts a block on a digest.
    *[
        (role, "s3:DeleteObject", obj(keys.blocked_record_key(f"sha256:{SHA}")), False)
        for role in EVERY_ROLE
    ],
    # A run's own blobs are the supervisor's.
    ("supervisor", "s3:PutObject", obj(keys.plan_key(DEPLOYMENT, RUN)), True),
    ("supervisor", "s3:PutObject", obj(keys.run_stop_key(DEPLOYMENT, RUN)), True),
    ("execution", "s3:PutObject", obj(keys.plan_key(DEPLOYMENT, RUN)), False),
    # Heartbeats: each writer its own prefix, monitoring reads both.
    ("supervisor", "s3:PutObject", obj(keys.heartbeat_key(DEPLOYMENT, "supervisor", AT)), True),
    ("monitoring", "s3:PutObject", obj(keys.heartbeat_key(DEPLOYMENT, "supervisor", AT)), False),
    ("monitoring", "s3:GetObject", obj(keys.heartbeat_key(DEPLOYMENT, "supervisor", AT)), True),
    # The journal: execution and the supervisor alone.
    ("execution", "s3:PutObject", obj(keys.journal_entry_key(ACCOUNT, 7)), True),
    ("supervisor", "s3:PutObject", obj(keys.journal_entry_key(ACCOUNT, 7)), True),
    *[
        (role, "s3:PutObject", obj(keys.journal_entry_key(ACCOUNT, 7)), False)
        for role in ("data", "alpha", "cost", "risk", "portfolio", "monitoring")
    ],
    # The daily report reads the account's journal, and no other account's.
    ("monitoring", "s3:GetObject", obj(keys.journal_entry_key(ACCOUNT, 7)), True),
    ("monitoring", "s3:GetObject", obj(keys.journal_entry_key(OTHER_ACCOUNT, 7)), False),
    *[
        (role, "s3:GetObject", obj(keys.journal_entry_key(ACCOUNT, 7)), False)
        for role in ("data", "alpha", "cost", "risk", "portfolio")
    ],
    # The simulated broker's log is execution's alone: it creates each call and reads them back,
    # and deletes none. Another account's log is nobody's here (#207).
    ("execution", "s3:PutObject", obj(keys.sim_account_key(ACCOUNT, 1)), True),
    ("execution", "s3:GetObject", obj(keys.sim_account_key(ACCOUNT, 1)), True),
    ("execution", "s3:DeleteObject", obj(keys.sim_account_key(ACCOUNT, 1)), False),
    ("execution", "s3:PutObject", obj(keys.sim_account_key(OTHER_ACCOUNT, 1)), False),
    ("execution", "s3:GetObject", obj(keys.sim_account_key(OTHER_ACCOUNT, 1)), False),
    *[
        (role, action, obj(keys.sim_account_key(ACCOUNT, 1)), False)
        for role in ("data", "alpha", "cost", "risk", "portfolio", "monitoring", "supervisor")
        for action in ("s3:PutObject", "s3:GetObject")
    ],
    # The reads, the list and the queue's calls a cancel needs: the pass reads the journal, the
    # run's plan, the lease, the loss stop and the halts, and hands its event back or ends it.
    ("execution", "s3:ListBucket", BUCKET, True),
    ("execution", "s3:GetObject", obj(keys.plan_key(DEPLOYMENT, RUN)), True),
    ("execution", "s3:GetObject", obj(keys.journal_entry_key(ACCOUNT, 7)), True),
    ("execution", "s3:GetObject", obj(keys.account_lease_key(ACCOUNT)), True),
    ("execution", "s3:GetObject", obj(keys.loss_stop_key(ACCOUNT)), True),
    *[
        ("execution", action, obj(keys.account_halt_key(ACCOUNT, "execution", "loss", AT, 1)), True)
        for action in ("s3:PutObject", "s3:GetObject")
    ],
    *[
        ("execution", action, queue("execution"), True)
        for action in ("sqs:DeleteMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueUrl")
    ],
    # Another account's records are not its own, so a grant widened past its account fails here.
    *[
        ("execution", action, obj(key), False)
        for action in ("s3:PutObject", "s3:GetObject")
        for key in (
            keys.journal_entry_key(OTHER_ACCOUNT, 7),
            keys.account_lease_key(OTHER_ACCOUNT),
            keys.loss_stop_key(OTHER_ACCOUNT),
            keys.account_halt_key(OTHER_ACCOUNT, "execution", "loss", AT, 1),
        )
    ],
    # The account's lease is execution's, and the plans' leases nobody's here.
    ("execution", "s3:PutObject", obj(keys.account_lease_key(ACCOUNT)), True),
    ("execution", "s3:PutObject", obj(keys.plan_lease_key(DEPLOYMENT, RUN)), False),
    # Controls: execution creates a fired loss stop, and the kill switch for an order or fill
    # the platform did not send (#659), which the bucket lets it only create. No other runtime
    # role pulls the switch, and execution pulls no other account's.
    ("execution", "s3:PutObject", obj(keys.loss_stop_key(ACCOUNT)), True),
    ("execution", "s3:PutObject", obj(keys.kill_switch_key(ACCOUNT)), True),
    ("execution", "s3:PutObject", obj(keys.kill_switch_key(OTHER_ACCOUNT)), False),
    ("execution", "s3:DeleteObject", obj(keys.kill_switch_key(ACCOUNT)), False),
    *[
        (role, "s3:PutObject", obj(keys.kill_switch_key(ACCOUNT)), False)
        for role in PROCESSES
        if role != "execution"
    ],
    ("execution", "s3:GetObject", obj(keys.kill_switch_key(ACCOUNT)), True),
    ("execution", "s3:GetObject", obj(keys.off_switch_key(ACCOUNT, "chan_bollinger")), True),
    # The hard caps and the releases: read by every reader of the release test, written by none.
    *[
        (role, "s3:GetObject", obj(key), True)
        for role in ("execution", "supervisor", "monitoring")
        for key in (keys.caps_key(ACCOUNT), keys.release_key(ACCOUNT, SHA))
    ],
    # Monitoring reads this account's caps and releases, for the book and shadow's replay, and no
    # other account's (#390, #874).
    ("monitoring", "s3:GetObject", obj(keys.caps_key(OTHER_ACCOUNT)), False),
    ("monitoring", "s3:GetObject", obj(keys.release_key(OTHER_ACCOUNT, SHA)), False),
    ("monitoring", "s3:GetObject", obj(keys.kill_switch_key(ACCOUNT)), False),
    *[
        (role, action, obj(key), False)
        for role in EVERY_ROLE
        for action in ("s3:PutObject", "s3:DeleteObject")
        for key in (keys.caps_key(ACCOUNT), keys.release_key(ACCOUNT, SHA))
    ],
    # The release records: the deploy role puts the pin and creates a deploy record.
    ("deploy", "s3:PutObject", obj(keys.release_pin_key()), True),
    ("deploy", "s3:PutObject", obj(keys.deploy_record_key("sha256:" + SHA)), True),
    ("deploy", "s3:GetObject", obj(keys.blocked_record_key("sha256:" + SHA)), True),
    ("deploy", "s3:PutObject", obj(keys.blocked_record_key("sha256:" + SHA)), False),
    ("deploy", "s3:PutObject", obj(keys.journal_entry_key(ACCOUNT, 7)), False),
    *[
        (role, "s3:PutObject", obj(keys.release_pin_key()), False)
        for role in ("apply", "vm", *PROCESSES)
    ],
    # #744: only the VM's role reads why the group launched a VM, under the region condition
    # that `test_the_environments_values_come_from_the_releases_table` in
    # tests/test_provision.py pins. No process's role or the deploy role reads it.
    *[
        (role, "autoscaling:DescribeScalingActivities", "*", False)
        for role in ("deploy", "image", *PROCESSES)
    ],
    # The strategies' pin and the bundles it names (#954): the host alone reads them, and only
    # the owner writes them.
    *[
        (role, action, obj(key), (role, action) == ("vm", "s3:GetObject"))
        for role in EVERY_ROLE
        for action in ("s3:GetObject", "s3:PutObject", "s3:DeleteObject")
        for key in (keys.bundle_pin_key(), keys.bundle_key(SHA))
    ],
    ("vm", "s3:GetObject", obj(keys.release_pin_key()), True),
    ("vm", "s3:GetObject", obj(keys.blocked_record_key("sha256:" + SHA)), True),
    ("vm", "s3:PutObject", obj(keys.blocked_record_key("sha256:" + SHA)), False),
    ("vm", "s3:GetObject", obj(keys.plan_key(DEPLOYMENT, RUN)), True),
    ("vm", "s3:GetObject", obj(keys.journal_entry_key(ACCOUNT, 7)), False),
    # The host's failure handler creates a run's halt and its restart cap records, as
    # host/ithildin_host.py's restart_cap does, and puts nothing else.
    ("vm", "s3:PutObject", obj(keys.run_halt_key(DEPLOYMENT, RUN)), True),
    ("vm", "s3:PutObject", obj(keys.run_cap_key(DEPLOYMENT, RUN, "alpha")), True),
    ("vm", "s3:PutObject", obj(keys.run_cap_key(DEPLOYMENT, RUN, "supervisor")), True),
    ("vm", "s3:PutObject", obj(keys.run_halt_key(PAPER.deployment.name, RUN)), False),
    ("vm", "s3:PutObject", obj(keys.run_cap_key(PAPER.deployment.name, RUN, "alpha")), False),
    ("vm", "s3:PutObject", obj(keys.wait_halt_key(DEPLOYMENT, RUN, AT)), False),
    ("vm", "s3:PutObject", obj(keys.plan_key(DEPLOYMENT, RUN)), False),
    ("vm", "s3:PutObject", obj(keys.run_stop_key(DEPLOYMENT, RUN)), False),
    ("vm", "s3:PutObject", stage("data"), False),
    ("vm", "s3:PutObject", obj(keys.journal_entry_key(ACCOUNT, 7)), False),
    ("vm", "s3:DeleteObject", obj(keys.run_halt_key(DEPLOYMENT, RUN)), False),
    ("vm", "s3:DeleteObject", obj(keys.run_cap_key(DEPLOYMENT, RUN, "alpha")), False),
    # A halt deeper under the run, and a cap record that is not JSON, stay out of reach.
    (
        "vm",
        "s3:PutObject",
        obj(keys.run_halt_key(DEPLOYMENT, RUN).replace("/halt.json", "/data/halt.json")),
        False,
    ),
    (
        "vm",
        "s3:PutObject",
        obj(keys.run_cap_key(DEPLOYMENT, RUN, "alpha").removesuffix(".json")),
        False,
    ),
    *[
        ("vm", "s3:PutObject", obj(key), False)
        for key in (
            keys.supervisor_start_key(DEPLOYMENT, RUN, "boot1", 1),
            keys.comparison_key(DEPLOYMENT, RUN),
            keys.drill_faults_key(DEPLOYMENT, RUN),
            keys.drill_move_key(DEPLOYMENT, RUN),
        )
    ],
    ("vm", "s3:PutObjectAcl", obj(keys.run_halt_key(DEPLOYMENT, RUN)), False),
    ("vm", "s3:PutObjectRetention", obj(keys.run_halt_key(DEPLOYMENT, RUN)), False),
    ("vm", "s3:DeleteObjectVersion", obj(keys.run_halt_key(DEPLOYMENT, RUN)), False),
    # Nor may it write or delete the kill switch, a fired loss stop or a strategy's off switch.
    *[
        ("vm", action, obj(key), False)
        for action in ("s3:PutObject", "s3:DeleteObject")
        for key in (
            keys.kill_switch_key(ACCOUNT),
            keys.loss_stop_key(ACCOUNT),
            keys.off_switch_key(ACCOUNT, "chan_bollinger"),
        )
    ],
    # Nothing deletes a blob in shadow's bucket.
    *[
        (role, "s3:DeleteObject", obj(keys.journal_entry_key(ACCOUNT, 7)), False)
        for role in EVERY_ROLE
    ],
    # Each worker receives from its own queue alone.
    *[(w, "sqs:ReceiveMessage", queue(w), True) for w in WORKERS],
    *[
        (role, action, queue(other), False)
        for role in EVERY_ROLE
        for other in WORKERS
        if other != role
        for action in ("sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility")
    ],
    # One purge would drop a kill switch's event before execution reads it, so no role may purge.
    *[(role, "sqs:PurgeQueue", queue(w), False) for role in EVERY_ROLE for w in WORKERS],
    *[
        (
            role,
            "sqs:SendMessage",
            queue("execution"),
            False,
        )
        for role in EVERY_ROLE
    ],
    # The VM reads the ping and push addresses, and nobody reads a broker key.
    (
        "vm",
        "ssm:GetParameter",
        parameter("/ithildin/shadow/heartbeat/push_topic"),
        True,
    ),
    *[
        (
            role,
            "ssm:GetParameter",
            parameter("/ithildin/shadow/broker/key"),
            False,
        )
        for role in EVERY_ROLE
    ],
    # The apply role never deletes a rule, a target or a queue, so rules only grow.
    (
        "apply",
        "events:PutRule",
        rule("ithildin-shadow-data-x"),
        True,
    ),
    (
        "apply",
        "events:DeleteRule",
        rule("ithildin-shadow-data-x"),
        False,
    ),
    (
        "apply",
        "events:RemoveTargets",
        rule("ithildin-shadow-data-x"),
        False,
    ),
    (
        "apply",
        "sqs:DeleteQueue",
        queue("data"),
        False,
    ),
    # The apply role starts the VM group's refresh, on that group alone, and deletes
    # nothing it creates for the VM or the session-ready check.
    ("apply", "autoscaling:StartInstanceRefresh", VM_GROUP, True),
    ("apply", "autoscaling:PutLifecycleHook", VM_GROUP, True),
    # It writes the group's hours and reads them back, and deletes none of them.
    ("apply", "autoscaling:PutScheduledUpdateGroupAction", VM_GROUP, True),
    ("apply", "autoscaling:PutScheduledUpdateGroupAction", group(OTHER_VM), False),
    ("apply", "autoscaling:DescribeScheduledActions", "*", True),
    ("drift", "autoscaling:DescribeScheduledActions", "*", True),
    ("drift", "autoscaling:PutScheduledUpdateGroupAction", VM_GROUP, False),
    ("apply", "autoscaling:StartInstanceRefresh", group(OTHER_VM), False),
    ("apply", "autoscaling:CompleteLifecycleAction", VM_GROUP, False),
    *[
        ("apply", action, resource, False)
        for action, resource in (
            ("autoscaling:DeleteAutoScalingGroup", VM_GROUP),
            ("autoscaling:DeleteLifecycleHook", VM_GROUP),
            ("autoscaling:DeleteScheduledAction", VM_GROUP),
            ("autoscaling:BatchDeleteScheduledAction", VM_GROUP),
            ("autoscaling:CancelInstanceRefresh", VM_GROUP),
            ("ec2:TerminateInstances", ec2("instance/i-1")),
            ("ec2:DeleteLaunchTemplate", ec2("launch-template/lt-1")),
            ("ec2:ModifyLaunchTemplate", ec2("launch-template/lt-1")),
            ("ec2:DeleteVpc", ec2("vpc/vpc-1")),
            ("ec2:DeleteSecurityGroup", ec2("security-group/sg-1")),
            ("ec2:AuthorizeSecurityGroupIngress", ec2("security-group/sg-1")),
            ("ec2:DeleteRoute", ec2("route-table/rtb-1")),
            ("ec2:DeleteVpcEndpoints", ec2("vpc-endpoint/vpce-1")),
            ("ec2:ModifyInstanceAttribute", ec2("instance/i-1")),
            ("iam:CreateServiceLinkedRole", "*"),
            ("scheduler:DeleteSchedule", schedule(f"schedule/{READY}/{READY}-due")),
            ("scheduler:DeleteScheduleGroup", schedule(f"schedule-group/{READY}")),
            ("cloudwatch:DeleteAlarms", alarm(READY)),
            ("cloudwatch:PutMetricAlarm", alarm("ithildin-shadow-other")),
        )
    ],
    ("apply", "cloudwatch:PutMetricAlarm", alarm(READY), True),
    ("apply", "cloudwatch:PutMetricAlarm", alarm(f"{READY}-schedule"), True),
    ("apply", "scheduler:CreateSchedule", schedule(f"schedule/{READY}/{READY}-due"), True),
    ("apply", "scheduler:CreateScheduleGroup", schedule(f"schedule-group/{READY}"), True),
    ("apply", "scheduler:CreateScheduleGroup", schedule("schedule-group/other"), False),
    ("apply", "scheduler:CreateSchedule", schedule("schedule/other/x"), False),
    ("apply", "scheduler:UpdateSchedule", schedule("schedule/other/x"), False),
    # The apply role builds the VM's image under the VM's name in Image Builder, changes a
    # failed build's records in place, and deletes none of Image Builder's records.
    *[
        ("apply", action, imagebuilder(resource), True)
        for action, resource in (
            ("imagebuilder:CreateComponent", f"component/{KEYED}/1.0.0/1"),
            ("imagebuilder:CreateImageRecipe", f"image-recipe/{KEYED}/1.0.0"),
            ("imagebuilder:CreateImage", f"image/{KEYED}/1.0.0/1"),
            ("imagebuilder:GetImage", f"image/{KEYED}/1.0.0/1"),
            ("imagebuilder:CreateDistributionConfiguration", f"distribution-configuration/{KEYED}"),
            ("imagebuilder:UpdateDistributionConfiguration", f"distribution-configuration/{KEYED}"),
            (
                "imagebuilder:UpdateInfrastructureConfiguration",
                f"infrastructure-configuration/{KEYED}",
            ),
            ("imagebuilder:UntagResource", f"component/{KEYED}/1.0.0/1"),
            (
                "imagebuilder:CreateInfrastructureConfiguration",
                f"infrastructure-configuration/{KEYED}",
            ),
        )
    ],
    *[
        ("apply", action, imagebuilder(resource), False)
        for action, resource in (
            ("imagebuilder:CreateComponent", "component/other/1.0.0/1"),
            ("imagebuilder:CreateImage", f"image/{OTHER_VM}-0a/1.0.0/1"),
            ("imagebuilder:DeleteImage", f"image/{KEYED}/1.0.0/1"),
            ("imagebuilder:DeleteComponent", f"component/{KEYED}/1.0.0/1"),
            ("imagebuilder:CreateImagePipeline", "image-pipeline/ithildin-shadow-vm"),
            ("imagebuilder:UpdateComponent", f"component/{KEYED}/1.0.0/1"),
            (
                "imagebuilder:UpdateInfrastructureConfiguration",
                "infrastructure-configuration/other",
            ),
            (
                "imagebuilder:DeleteInfrastructureConfiguration",
                f"infrastructure-configuration/{KEYED}",
            ),
        )
    ],
    *[
        ("apply", action, image(), False)
        for action in ("ec2:CreateImage", "ec2:DeregisterImage", "ec2:ModifyImageAttribute")
    ],
    # Image Builder reads AWS's own build workflow and checks the build instance's profile, and
    # the apply role reads no other account's workflow and no other profile.
    (
        "apply",
        "imagebuilder:GetWorkflow",
        "arn:aws:imagebuilder:us-east-1:aws:workflow/build/build-image/1.0.0/1",
        True,
    ),
    (
        "apply",
        "imagebuilder:GetWorkflow",
        f"arn:aws:imagebuilder:{REGION_ACCOUNT}:workflow/build/build-image/1.0.0/1",
        False,
    ),
    (
        "apply",
        "iam:GetInstanceProfile",
        "arn:aws:iam::000000000000:instance-profile/ithildin-shadow-image",
        True,
    ),
    (
        "apply",
        "iam:GetInstanceProfile",
        "arn:aws:iam::000000000000:instance-profile/ithildin-shadow-vm",
        False,
    ),
    # The image build's instance reads the VM's image component and takes Image Builder's
    # steps, and reaches nothing of the environment's.
    ("image", "imagebuilder:GetComponent", imagebuilder(f"component/{KEYED}/1.0.0/1"), True),
    ("image", "imagebuilder:GetComponent", imagebuilder("component/other/1.0.0/1"), False),
    ("image", "ec2messages:GetMessages", "*", True),
    # It writes the build's log into the one group the bootstrap makes, and makes no group.
    ("image", "logs:PutLogEvents", stream("/aws/imagebuilder/ithildin-shadow-vm"), True),
    ("image", "logs:CreateLogStream", stream("/aws/imagebuilder/ithildin-shadow-vm"), True),
    ("image", "logs:PutLogEvents", stream("/aws/imagebuilder/ithildin-shadow-vm-0a"), False),
    ("image", "logs:CreateLogGroup", log_group("/aws/imagebuilder/ithildin-shadow-vm-0a"), False),
    # The log shipper writes the host's lines into the host's group: it reads no line there,
    # removes none and changes no retention, and makes no group. In the bucket it writes and
    # reads the lines that group refused, under its own prefix alone, and deletes nothing.
    ("shipper", "s3:PutObject", obj(f"{SAVED}20261102T204001123456Z-0a1b2c3d.jsonl"), True),
    ("shipper", "s3:GetObject", obj(f"{SAVED}20261102T204001123456Z-0a1b2c3d.jsonl"), True),
    *[
        ("shipper", action, obj(key), False)
        for action, key in (
            ("s3:DeleteObject", f"{SAVED}a.jsonl"),
            ("s3:DeleteObjectVersion", f"{SAVED}a.jsonl"),
            ("s3:GetObjectVersion", f"{SAVED}a.jsonl"),
            # A key an event rule matches would put a message on that component's queue.
            ("s3:PutObject", f"{SAVED}x/switch.json"),
            ("s3:PutObject", f"{SAVED}x/stop.json"),
            ("s3:PutObject", f"{SAVED}x/result.json"),
            ("s3:PutObject", keys.heartbeat_key(DEPLOYMENT, "monitoring", AT)),
            ("s3:PutObject", keys.heartbeat_key(DEPLOYMENT, "supervisor", AT)),
            ("s3:GetObject", keys.heartbeat_key(DEPLOYMENT, "supervisor", AT)),
            ("s3:PutObject", f"journal/{ACCOUNT}/000000000002.json"),
            ("s3:GetObject", f"journal/{ACCOUNT}/000000000002.json"),
            # A folder whose name only starts as the shipper's does.
            ("s3:PutObject", f"{SAVED.removesuffix('/')}-other/a.jsonl"),
        )
    ],
    ("shipper", "logs:CreateLogStream", stream("/ithildin/shadow/host"), True),
    ("shipper", "logs:PutLogEvents", stream("/ithildin/shadow/host"), True),
    ("shipper", "logs:PutLogEvents", stream("/ithildin/shadow/drift"), False),
    ("shipper", "logs:PutLogEvents", stream("/ithildin/paper/host"), False),
    *[
        ("shipper", action, resource, False)
        for action, resource in (
            ("logs:GetLogEvents", stream("/ithildin/shadow/host")),
            ("logs:FilterLogEvents", log_group("/ithildin/shadow/host")),
            ("logs:StartQuery", log_group("/ithildin/shadow/host")),
            ("logs:DeleteLogStream", stream("/ithildin/shadow/host")),
            ("logs:DeleteLogGroup", log_group("/ithildin/shadow/host")),
            ("logs:PutRetentionPolicy", log_group("/ithildin/shadow/host")),
            ("logs:CreateLogGroup", log_group("/ithildin/shadow/other")),
            ("s3:GetObject", obj(keys.release_pin_key())),
            ("sqs:ReceiveMessage", queue("data")),
        )
    ],
    *[
        ("image", action, resource, False)
        for action, resource in (
            ("s3:GetObject", obj(keys.release_pin_key())),
            ("s3:ListBucket", BUCKET),
            ("ssm:GetParameter", parameter("/ithildin/shadow/heartbeat/push_topic")),
            ("sts:AssumeRole", "arn:aws:iam::000000000000:role/ithildin-shadow-data"),
            ("autoscaling:CompleteLifecycleAction", VM_GROUP),
            ("imagebuilder:CreateImage", imagebuilder("image/ithildin-shadow-vm-0a/1.0.0/1")),
        )
    ],
    # The VM's role and the processes' change nothing of the VM's network or group.
    *[
        (role, action, resource, False)
        for role in ("deploy", "vm", "image", *PROCESSES)
        for action, resource in (
            ("ec2:CreateVpc", ec2("vpc/vpc-1")),
            ("ec2:AuthorizeSecurityGroupEgress", ec2("security-group/sg-1")),
            ("autoscaling:PutLifecycleHook", VM_GROUP),
            ("autoscaling:PutScheduledUpdateGroupAction", VM_GROUP),
            ("autoscaling:BatchPutScheduledUpdateGroupAction", VM_GROUP),
            ("autoscaling:DeleteScheduledAction", VM_GROUP),
            ("autoscaling:BatchDeleteScheduledAction", VM_GROUP),
        )
    ],
]

# Every way into the VM that every role refuses, whatever a later grant says.
REMOTE = (
    "ssm:StartSession",
    "ssm:ResumeSession",
    "ssm:SendCommand",
    "ssm:CreateAssociation",
    "ssm:UpdateAssociation",
    "ssm:StartAssociationsOnce",
    "ec2-instance-connect:SendSSHPublicKey",
    "ec2-instance-connect:SendSerialConsoleSSHPublicKey",
    "ec2-instance-connect:OpenTunnel",
)


def test_the_evaluator_reads_conditions_and_brackets_the_safe_way(monkeypatch) -> None:
    statements = [
        {"Effect": "Allow", "Action": "s3:GetObject", "Resource": "a[b]*", "Condition": {"x": 1}},
        {"Effect": "Allow", "Action": "s3:PutObject", "Resource": "a[b]*"},
        {"Effect": "Deny", "Action": "s3:PutObject", "Resource": "*", "Condition": {"x": 1}},
    ]
    monkeypatch.setattr(sys.modules[__name__], "_policy", lambda role, folder=None: statements)
    # A conditional Allow grants the call only to a row that asks whether it is refused.
    assert not allowed("r", "s3:GetObject", "a[b]x")
    assert allowed("r", "s3:GetObject", "a[b]x", even_if_conditional=True)
    # A conditional Deny refuses nothing, and brackets are plain text.
    assert allowed("r", "s3:PutObject", "a[b]x")
    assert not allowed("r", "s3:PutObject", "ab", even_if_conditional=True)


STATE = "arn:aws:s3:::example-state"


@pytest.mark.parametrize(
    ("action", "resource", "expected"),
    [
        ("s3:GetObject", f"{STATE}/shadow/terraform.tfstate", True),
        ("s3:ListBucket", STATE, True),
        ("s3:PutObject", f"{STATE}/shadow/terraform.tfstate", False),
        ("s3:PutObject", f"{STATE}/shadow/terraform.tfstate.tflock", False),
        ("s3:DeleteObjectVersion", f"{STATE}/shadow/terraform.tfstate", False),
        ("s3:PutBucketPolicy", STATE, False),
        ("s3:PutLifecycleConfiguration", STATE, False),
    ],
)
def test_the_drift_role_reads_state_and_is_refused_every_write_on_it(action, resource, expected):
    # The role's own Allow grants no write here, so the refusal is asked about on its own too:
    # its deny statements alone refuse every write and no read.
    assert allowed("drift", action, resource, even_if_conditional=not expected) is expected
    denies = [s for s in _policy("drift") if s["Effect"] == "Deny"]
    assert any(_refuses(s, action, resource) for s in denies) is not expected


def test_the_evaluator_reads_a_notaction_refusal_as_covering_every_other_action(monkeypatch):
    statements = [
        {"Effect": "Allow", "Action": "s3:*", "Resource": "*"},
        {"Effect": "Deny", "NotAction": ["s3:GetObject"], "Resource": "*"},
    ]
    monkeypatch.setattr(sys.modules[__name__], "_policy", lambda role, folder=None: statements)
    assert allowed("r", "s3:GetObject", "a")
    assert allowed("r", "s3:getobject", "a")
    assert not allowed("r", "s3:PutObject", "a")
    assert not allowed("r", "s3:putbucketpolicy", "a")


@pytest.mark.parametrize(("role", "action", "resource", "expected"), ROWS)
def test_each_role_may_make_only_the_calls_rule_5_gives_it(role, action, resource, expected):
    if expected:
        assert allowed(role, action, resource)
    else:
        assert not allowed(role, action, resource, even_if_conditional=True)


def as_paper(text: str) -> str:
    """`text` with shadow's names made paper's, and paper's shadow's, as each row gives them."""
    swapped = {SHADOW.name: PAPER.name, PAPER.name: SHADOW.name}
    return re.sub(f"{SHADOW.name}|{PAPER.name}", lambda found: swapped[found[0]], text)


def test_paper_takes_each_name_from_shadows_by_its_environments_name() -> None:
    """What makes `as_paper` sound: every name paper's row gives is shadow's, swapped."""
    for place, other in ((SHADOW, PAPER), (PAPER, SHADOW)):
        for name in (
            place.bucket,
            place.queue_prefix,
            place.deployment.name,
            place.deployment.account,
            *(place.queue_name(worker) for worker in WORKERS),
        ):
            assert other.name not in name
            assert re.sub(place.name, other.name, name) in (
                other.bucket,
                other.queue_prefix,
                other.deployment.name,
                other.deployment.account,
                *(other.queue_name(worker) for worker in WORKERS),
            )


# Paper holds every role shadow does but the deploy role, and the VM change role, the
# promotion role and the promotion check's route role besides.
PAPER_ROLES = sorted(
    p.stem for p in PAPER_POLICIES.glob("*.json") if p.stem not in PAPER_ATTACHED.values()
)
# The route role is EventBridge's, which only events.amazonaws.com assumes, and its one grant
# sends the promotion check's page to the push destination. It carries none of the refusals
# the other roles carry, because it may make no other call, which
# test_the_promotion_checks_route_role_may_only_send_its_page holds.
PAPER_REFUSING_ROLES = [r for r in PAPER_ROLES if r != "promotion-route"]


# The VM's role alone reads the push and ping addresses, at boot. It writes the push address
# into the host's own file and the forwarder's, and both into monitoring's, which the
# tests in test_provision.py on each file's owner and each folder's files hold. The push address
# also sits in EventBridge's API destination, and CloudTrail records the call that set it.
# So no other role the bootstrap writes holds a read of either parameter, of a folder above
# them, of the destination or of CloudTrail's events, and the push topic's shadow drill asks
# IAM the same of every role and user in the account, apart from the owner's role and the
# roles AWS keeps for its own services. The session-ready module's two roles
# sit outside this folder, and their grants put a metric and invoke the destination alone.
# This covers direct reads only: a role that chooses what the VM runs reaches what it reads,
# by design, as apply and the VM change role do by launching an instance with the VM's role,
# and deploy and promotion by writing the pin.
DESTINATION_ID = "11111111-2222-3333-4444-555555555555"
ADDRESS_READS = (
    "ssm:GetParameter",
    "ssm:GetParameters",
    "ssm:GetParameterHistory",
    "ssm:GetParametersByPath",
    "events:DescribeApiDestination",
    "events:ListApiDestinations",
    "cloudtrail:LookupEvents",
)


@pytest.mark.parametrize(
    ("environment", "folder", "roles"),
    [
        (SHADOW.name, POLICIES, sorted(p.stem for p in POLICIES.glob("*.json"))),
        (PAPER.name, PAPER_POLICIES, PAPER_ROLES),
    ],
)
def test_no_role_but_the_vms_reads_the_push_or_ping_address(environment, folder, roles) -> None:
    roles = [r for r in roles if r not in {*ATTACHED.values(), *PAPER_ATTACHED.values()}]
    assert "vm" in roles
    names = [f"/ithildin/{environment}/heartbeat/{n}" for n in ("dead_man", "push_topic")]
    folders = [f"/ithildin/{environment}/heartbeat", f"/ithildin/{environment}", "/ithildin", "/"]
    resources = [
        *(f"arn:aws:ssm:{REGION_ACCOUNT}:parameter{n}" for n in (*names, *folders)),
        # The destination's ARN as paper's fixture writes it, and without its id, the form
        # AWS's list of resource types gives the read.
        f"arn:aws:events:{REGION_ACCOUNT}:api-destination/ithildin-{environment}-push/{DESTINATION_ID}",
        f"arn:aws:events:{REGION_ACCOUNT}:api-destination/ithildin-{environment}-push",
        "*",
    ]
    readers = {
        (role, resource, action)
        for role in roles
        for action in ADDRESS_READS
        for resource in resources
        if allowed(role, action, resource, even_if_conditional=True, folder=folder)
    }
    assert readers == {
        ("vm", f"arn:aws:ssm:{REGION_ACCOUNT}:parameter{name}", action)
        for name in names
        for action in ("ssm:GetParameter", "ssm:GetParameters")
    }


def test_the_promotion_checks_route_role_may_only_send_its_page() -> None:
    statements = _policy("promotion-route", PAPER_POLICIES)
    destination = (
        "arn:aws:events:us-east-1:000000000000:api-destination/ithildin-paper-push/"
        "11111111-2222-3333-4444-555555555555"
    )
    assert [(s["Effect"], s["Action"], s["Resource"]) for s in statements] == [
        ("Allow", ["events:InvokeApiDestination"], [destination])
    ]
    assert all(set(s) <= {"Sid", "Effect", "Action", "Resource"} for s in statements)


def _inline_alone(role: str, action: str, resource: str) -> bool:
    """Shadow's answer from `role`'s inline policy alone, without its managed policy."""
    statements = json.loads((POLICIES / f"{role}.json").read_text())["Statement"]
    if any(_refuses(s, action, resource) for s in statements):
        return False
    return any(
        s["Effect"] == "Allow" and "Condition" not in s and _covers(s, action, resource)
        for s in statements
    )


def _on_paper(role: str, action: str, resource: str) -> str | None:
    """Which of the module's inputs refuses paper a call shadow's row allows, or None.

    Paper's root sets `apply_changes_vm` and `simulated_broker` false, as `BOOTSTRAPS`
    holds, so its apply role holds none of the VM's managed grants, which its VM change role
    holds instead, and its execution role keeps no simulated broker's log.
    `_paper_grants` names the one call paper allows that shadow refuses.
    """
    if role == "apply" and not _inline_alone(role, action, resource):
        return "apply_changes_vm"
    if role == "execution" and "/sim/" in resource:
        return "simulated_broker"
    return None


def _paper_grants(role: str, action: str, resource: str) -> bool:
    """Whether paper allows a call shadow's row refuses: execution's read of its broker key.

    Paper's root sets `broker_key_read` true, as `BOOTSTRAPS` holds, so its execution role
    alone reads `/ithildin/paper/broker/key` by `GetParameter`, and nothing more.
    """
    return (role, action, resource) == (
        "execution",
        "ssm:GetParameter",
        parameter("/ithildin/shadow/broker/key"),
    )


def _paper_rows() -> list[tuple[str, str, str, bool]]:
    return [
        (
            role,
            action,
            as_paper(resource),
            (expected and _on_paper(role, action, resource) is None)
            or _paper_grants(role, action, resource),
        )
        for role, action, resource, expected in ROWS
        if role in PAPER_ROLES
    ]


@pytest.mark.parametrize("environment", ["shadow", "paper"])
def test_a_row_holds_each_call_executions_role_is_granted(environment: str) -> None:
    """So no grant a cancel needs can go with every test green, whatever the pinned files say."""
    folder = POLICIES if environment == "shadow" else PAPER_POLICIES
    rows = ROWS if environment == "shadow" else _paper_rows()
    held = [(action, resource) for role, action, resource, ok in rows if role == "execution" and ok]
    if environment == "paper":
        # `test_papers_execution_reads_its_broker_key_and_nothing_else` holds this one.
        held.append(("ssm:GetParameter", parameter("/ithildin/paper/broker/key")))
    unheld = [
        (statement["Sid"], action, pattern)
        for statement in _policy("execution", folder)
        if statement["Effect"] == "Allow"
        for action in _listed(statement["Action"])
        for pattern in _listed(statement["Resource"])
        if not any(a == action and _matches([pattern], resource) for a, resource in held)
    ]
    assert unheld == []


def test_paper_grants_one_call_shadow_refuses_and_a_row_names_it() -> None:
    granted = [r for r in ROWS if _paper_grants(*r[:3])]
    assert [expected for *_, expected in granted] == [False]


# Paper's execution reads its own key alone: no other read of the broker path, no other
# environment's key, and no other parameter.
@pytest.mark.parametrize(
    ("action", "name", "expected"),
    [
        ("ssm:GetParameter", "/ithildin/paper/broker/key", True),
        ("ssm:GetParameters", "/ithildin/paper/broker/key", False),
        ("ssm:GetParameterHistory", "/ithildin/paper/broker/key", False),
        ("ssm:GetParametersByPath", "/ithildin/paper/broker/key", False),
        ("ssm:PutParameter", "/ithildin/paper/broker/key", False),
        ("ssm:GetParameter", "/ithildin/paper/broker/other", False),
        ("ssm:GetParameter", "/ithildin/live/broker/key", False),
        ("ssm:GetParameter", "/ithildin/paper/heartbeat/push_topic", False),
    ],
)
def test_papers_execution_reads_its_broker_key_and_nothing_else(action, name, expected) -> None:
    resource = parameter(name).replace("ithildin/shadow", "ithildin/paper")
    if expected:
        assert allowed("execution", action, resource, folder=PAPER_POLICIES)
    else:
        assert not allowed(
            "execution", action, resource, even_if_conditional=True, folder=PAPER_POLICIES
        )
    # No other role reads anything under the broker path.
    for role in PAPER_ROLES:
        if role != "execution" and "/broker/" in name:
            assert not allowed(
                role, action, resource, even_if_conditional=True, folder=PAPER_POLICIES
            )


def test_each_input_that_refuses_paper_a_call_refuses_one_a_row_names() -> None:
    """Each of the two is held by a row, so none of the exceptions above is idle."""
    found = {
        _on_paper(role, action, resource)
        for role, action, resource, expected in ROWS
        if expected and role in PAPER_ROLES
    }
    assert found == {None, "apply_changes_vm", "simulated_broker"}


@pytest.mark.parametrize(("role", "action", "resource", "expected"), _paper_rows())
def test_each_paper_role_may_make_only_the_calls_rule_5_gives_it(role, action, resource, expected):
    if expected:
        assert allowed(role, action, resource, folder=PAPER_POLICIES)
    else:
        assert not allowed(role, action, resource, even_if_conditional=True, folder=PAPER_POLICIES)


# OpenTofu reads back each resource the apply role writes, and a refused read fails the apply
# after the write has landed. Shadow's apply role reads every alarm through the VM's managed
# grants, which paper's apply role lacks, and the rows paper takes from shadow's hold no read,
# so they cannot ask this. Each read below is one hashicorp/aws 6.73.0, the version the lock
# files pin, makes after it writes that kind of resource, read from its internal/service
# sources for cloudwatch, events, iam, scheduler and sqs. A provider upgrade re-checks the list.
def _role(name: str) -> str:
    return f"arn:aws:iam::000000000000:role/{name}"


_RULE_READS = ("events:DescribeRule", "events:ListTargetsByRule", "events:ListTagsForResource")
_ROUTES = json.loads((INFRA / "routes.json").read_text())
_QUEUES_WRITTEN_BY_ROUTES = [
    name
    for reader in (q["reader"] for q in _ROUTES["queues"])
    for name in (SHADOW.queue_name(reader), f"{SHADOW.queue_name(reader)}-dlq")
]
_SQS_READS = ("sqs:GetQueueAttributes", "sqs:ListQueueTags")
_READ_BACK = [
    # The session-ready module's two alarms, its schedule and group, its two page rules, its
    # two roles and its dead-letter queue.
    *(
        (action, alarm(name), True)
        for name in (READY, f"{READY}-schedule")
        for action in ("cloudwatch:DescribeAlarms", "cloudwatch:ListTagsForResource")
    ),
    ("scheduler:GetScheduleGroup", schedule(f"schedule-group/{READY}"), True),
    ("scheduler:ListTagsForResource", schedule(f"schedule-group/{READY}"), True),
    ("scheduler:GetSchedule", schedule(f"schedule/{READY}/{READY}-due"), True),
    *(
        (action, rule(name), True)
        for name in (READY, f"{READY}-schedule")
        for action in _RULE_READS
    ),
    *(
        (action, _role(name), True)
        for name in (f"{READY}-route", f"{READY}-due")
        for action in (
            "iam:GetRole",
            "iam:GetRolePolicy",
            "iam:ListRolePolicies",
            "iam:ListAttachedRolePolicies",
        )
    ),
    *((action, queue(f"session-ready-{DEPLOYMENT}-dead"), True) for action in _SQS_READS),
    # The routes module's queues, dead-letter queues and rules, each by the name routes.json gives.
    *(
        (action, f"arn:aws:sqs:{REGION_ACCOUNT}:{name}", True)
        for name in _QUEUES_WRITTEN_BY_ROUTES
        for action in _SQS_READS
    ),
    *(
        (action, rule(f"{SHADOW.queue_prefix}-{r['name']}"), True)
        for r in _ROUTES["rules"]
        for action in _RULE_READS
    ),
    # No other alarm, including one whose name starts with the session-ready check's.
    ("cloudwatch:DescribeAlarms", alarm("ithildin-shadow-other"), False),
    ("cloudwatch:DescribeAlarms", alarm(f"{READY}-other"), False),
    ("cloudwatch:PutMetricAlarm", alarm(f"{READY}-other"), False),
]


@pytest.mark.parametrize(
    ("action", "resource", "expected"),
    [(action, as_paper(resource), expected) for action, resource, expected in _READ_BACK],
)
def test_papers_apply_role_reads_back_each_resource_it_writes(action, resource, expected) -> None:
    if expected:
        assert allowed("apply", action, resource, folder=PAPER_POLICIES)
    else:
        assert not allowed(
            "apply", action, resource, even_if_conditional=True, folder=PAPER_POLICIES
        )


def _managed_alone(role: str, action: str, resource: str) -> bool:
    """Shadow's answer from `role`'s managed policy alone, without its inline one."""
    statements = json.loads((POLICIES / f"{ATTACHED[role]}.json").read_text())["Statement"]
    return any(
        s["Effect"] == "Allow" and "Condition" not in s and _covers(s, action, resource)
        for s in statements
    )


def _vm_change_rows() -> list[tuple[str, str, str, bool]]:
    """Shadow's apply rows, asked of paper's VM change role under paper's names.

    The VM change role holds the VM grants shadow's apply role holds in its managed policy,
    and none of its inline ones, so a call shadow's apply role makes through the managed
    policy alone is one the VM change role makes, and every other call is refused.
    """
    return [
        (
            "vm-change",
            action,
            as_paper(resource),
            expected and _managed_alone("apply", action, resource),
        )
        for role, action, resource, expected in ROWS
        if role == "apply"
    ]


def test_the_vm_change_role_is_asked_both_what_it_may_and_may_not_do() -> None:
    answers = {expected for _, _, _, expected in _vm_change_rows()}
    assert answers == {True, False}


@pytest.mark.parametrize(("role", "action", "resource", "expected"), _vm_change_rows())
def test_papers_vm_change_role_makes_only_the_vm_calls_shadows_apply_role_makes(
    role, action, resource, expected
):
    if expected:
        assert allowed(role, action, resource, folder=PAPER_POLICIES)
    else:
        assert not allowed(role, action, resource, even_if_conditional=True, folder=PAPER_POLICIES)


@pytest.mark.parametrize(
    "action", ["sqs:DeleteQueue", "events:DeleteRule", "events:RemoveTargets", "events:DisableRule"]
)
def test_the_apply_role_refuses_removing_a_routes_queue_rule_or_target_whatever_it_is_granted(
    action,
) -> None:
    # The refusal backs the plan guard, so it must stand on its own, as a Deny, and not
    # only through a grant left out.
    for resource in (queue("data"), rule("ithildin-shadow-data-x")):
        assert [s for s in _policy("apply") if _refuses(s, action, resource)]
    # The refusal leaves out the session-ready check's own rule and dead-letter queue, which
    # are no release's routes. No Allow grants their removal, and the job's guard refuses it.
    for resource in (
        f"arn:aws:sqs:{REGION_ACCOUNT}:ithildin-shadow-session-ready-shadow-dead",
        rule("ithildin-shadow-session-ready-shadow"),
    ):
        assert not [s for s in _policy("apply") if _refuses(s, action, resource)]


@pytest.mark.parametrize(
    ("role", "folder"),
    [*((r, POLICIES) for r in EVERY_ROLE), *((r, PAPER_POLICIES) for r in PAPER_REFUSING_ROLES)],
)
@pytest.mark.parametrize("action", REMOTE)
def test_every_role_refuses_every_way_into_the_vm(role, folder, action):
    refused = [
        s
        for s in _policy(role, folder)
        if _refuses(s, action, f"arn:aws:ec2:{REGION_ACCOUNT}:instance/i-1")
    ]
    assert refused, f"{role} carries no refusal of {action}"


def _changes_iam(action: str) -> bool:
    """Whether an Allow's action can reach an IAM call that is no read, a wildcard's included."""
    service, _, verb = action.lower().partition(":")
    if not _matches([service], "iam"):
        return False
    return not re.match(r"(get|list)", verb)


@pytest.mark.parametrize(
    ("environment", "role", "folder"),
    [("shadow", "apply", POLICIES), ("paper", "apply", PAPER_POLICIES)]
    + [("paper", "vm-change", PAPER_POLICIES)],
)
def test_an_apply_jobs_role_changes_no_role_but_the_session_ready_checks_two(
    environment, role, folder
) -> None:
    """No merge drops a grant a cancel needs, or hands one out: every IAM write is listed here."""
    iam = "arn:aws:iam::000000000000"
    name = f"{iam}:role/ithildin-{environment}"
    due, route = (f"{name}-session-ready-{environment}-{part}" for part in ("due", "route"))

    def bound(part: str) -> dict:
        policy = f"{iam}:policy/ithildin-{environment}-session-ready-{part}-boundary"
        return {"StringEquals": {"iam:PermissionsBoundary": policy}}

    def passed(service: str) -> dict:
        return {"StringEquals": {"iam:PassedToService": f"{service}.amazonaws.com"}}

    session_ready = [
        (["iam:CreateRole", "iam:PutRolePolicy"], [due], bound("schedule")),
        (["iam:CreateRole", "iam:PutRolePolicy"], [route], bound("route")),
        (["iam:UpdateAssumeRolePolicy"], [due, route], None),
        (["iam:PassRole"], [due], passed("scheduler")),
        (["iam:PassRole"], [route], passed("events")),
    ]
    vm = [(["iam:PassRole"], [f"{name}-image", f"{name}-vm"], passed("ec2"))]
    expected = {
        ("shadow", "apply"): [*session_ready, *vm],
        ("paper", "apply"): session_ready,
        ("paper", "vm-change"): vm,
    }[environment, role]

    allows = [s for s in _policy(role, folder) if s["Effect"] == "Allow"]
    # An Allow of every action or resource but some would grant what no list here shows.
    assert not [s for s in allows if "NotAction" in s or "NotResource" in s]
    found = [
        (writes, sorted(_listed(s["Resource"])), s.get("Condition"))
        for s in allows
        if (writes := sorted(a for a in _listed(s["Action"]) if _changes_iam(a)))
    ]
    assert sorted(found, key=repr) == sorted(expected, key=repr)


def test_the_policy_files_are_every_role_the_bootstrap_makes() -> None:
    expected = [*EVERY_ROLE, *ATTACHED.values()]
    assert sorted(p.stem for p in POLICIES.glob("*.json")) == sorted(expected)
    # Paper has no deploy role, its VM change role holds the VM's grants, and only paper has
    # the promotion role and its check's route role.
    paper = [
        *(r for r in EVERY_ROLE if r != "deploy"),
        "vm-change",
        "promotion",
        "promotion-route",
        *PAPER_ATTACHED.values(),
    ]
    assert sorted(p.stem for p in PAPER_POLICIES.glob("*.json")) == sorted(paper)


# The names the bootstrap and the bucket repeat from the release's table.


def _local(path: Path, name: str) -> str:
    found = re.findall(rf'^\s*{name}\s*=\s*"([^"]*)"\s*$', path.read_text(), re.MULTILINE)
    assert len(found) == 1, f"{path.name} sets {name} {len(found)} times, not once"
    return found[0]


def _list(path: Path, name: str) -> list[str]:
    found = re.findall(rf"^\s*{name}\s*=\s*\[([^\]]*)\]", path.read_text(), re.MULTILINE)
    assert len(found) == 1, f"{path.name} sets {name} {len(found)} times, not once"
    return re.findall(r'"([^"]+)"', found[0])


def _module_call(root: Path) -> str:
    """The one module block a bootstrap root holds, as text."""
    text = (root / "main.tf").read_text()
    blocks = re.findall(r'^module\s+"bootstrap"\s+\{\n(.*?)^\}', text, re.MULTILINE | re.DOTALL)
    assert len(blocks) == 1, f"{root} calls the bootstrap module {len(blocks)} times, not once"
    return blocks[0]


def _argument(block: str, name: str) -> str:
    found = re.findall(rf"^\s*{name}\s*=\s*(\S+)\s*$", block, re.MULTILINE)
    assert len(found) == 1, f"the module call sets {name} {len(found)} times, not once"
    return found[0].strip('"')


def test_the_bootstrap_names_what_the_release_names() -> None:
    call = _module_call(INFRA / "bootstrap")
    assert _argument(call, "environment") == SHADOW.name
    assert _argument(call, "account") == SHADOW.deployment.account
    # The module makes the other names from the environment's.
    main = MODULE / "main.tf"
    made = {
        name: _local(main, name).replace("${var.environment}", SHADOW.name)
        for name in ("bucket_name", "queue_prefix")
    }
    assert made == {"bucket_name": SHADOW.bucket, "queue_prefix": SHADOW.queue_prefix}
    assert re.search(r"^\s*deployment\s*=\s*var\.environment\s*$", main.read_text(), re.MULTILINE)
    assert SHADOW.deployment.name == SHADOW.name
    roles = MODULE / "roles.tf"
    assert re.search(r"^\s*account\s*=\s*var\.account\s*$", roles.read_text(), re.MULTILINE)
    assert sorted(_list(roles, "components")) == sorted(PROCESSES)


@pytest.mark.parametrize(
    ("environment", "folder"), [("shadow", POLICIES), ("paper", PAPER_POLICIES)]
)
def test_the_shipper_lists_its_own_prefix_and_no_other(environment, folder) -> None:
    # `allowed` reads no condition's value, so the one conditional grant is held whole here.
    bucket = f"arn:aws:s3:::ithildin-runtime-{environment}"
    listing = [
        s
        for s in _policy("shipper", folder)
        if s["Effect"] == "Allow"
        and any(_covers(s, call, bucket) for call in ("s3:ListBucket", "s3:ListBucketVersions"))
    ]
    assert listing == [
        {
            "Sid": "ListTheSavedLines",
            "Effect": "Allow",
            "Action": ["s3:ListBucket"],
            "Resource": [f"arn:aws:s3:::ithildin-runtime-{environment}"],
            "Condition": {"StringEquals": {"s3:prefix": f"heartbeats/{environment}/shipper/"}},
        }
    ]


@pytest.mark.parametrize(
    ("environment", "folder"), [("shadow", POLICIES), ("paper", PAPER_POLICIES)]
)
def test_no_key_the_shipper_may_write_matches_an_event_rule(environment, folder) -> None:
    (saves,) = [s for s in _policy("shipper", folder) if s["Sid"].startswith("SaveTheLines")]
    (resource,) = saves["Resource"]
    assert resource.endswith(f"/heartbeats/{environment}/shipper/*.jsonl")
    routes = json.loads((ROOT / "infra" / environment / "routes.json").read_text())
    endings = re.findall(r'"suffix": "([^"]+)"', json.dumps(routes))
    assert endings and not [e for e in endings if e.endswith(".jsonl") or ".jsonl".endswith(e)]


@pytest.mark.parametrize(
    ("environment", "folder"), [("shadow", POLICIES), ("paper", PAPER_POLICIES)]
)
def test_the_shipper_writes_a_batch_only_under_a_condition(environment, folder) -> None:
    # Every refusal that reaches a list, a read or a write of a saved batch, so no other one can
    # stop the write over a sent one.
    bucket = f"arn:aws:s3:::ithildin-runtime-{environment}"
    saved = f"{bucket}/heartbeats/{environment}/shipper/20261102T204001123456Z-0a1b2c3d.jsonl"
    held = [
        s
        for s in _policy("shipper", folder)
        if s["Effect"] == "Deny"
        and (
            _covers(s, "s3:PutObject", saved)
            or _covers(s, "s3:GetObject", saved)
            or _covers(s, "s3:ListBucket", bucket)
        )
    ]
    assert held == [
        {
            "Sid": "RefuseSavedLinesWithNeitherCondition",
            "Effect": "Deny",
            "Action": ["s3:PutObject"],
            "Resource": [
                f"arn:aws:s3:::ithildin-runtime-{environment}/heartbeats/{environment}/shipper/*"
            ],
            "Condition": {"Null": {"s3:if-none-match": "true", "s3:if-match": "true"}},
        }
    ]


@pytest.mark.parametrize("environment", ["shadow", "paper"])
def test_the_bucket_admits_the_shipper_and_lets_it_write_over_a_sent_batch(environment) -> None:
    folder = ROOT / "infra" / environment / "bucket" / "tests"
    policy = json.loads((folder / f"{environment}-bucket-policy.json").read_text())["Statement"]
    role = f"arn:aws:iam::000000000000:role/ithildin-{environment}-shipper"
    (unlisted,) = [s for s in policy if s["Sid"] == "RefuseUnlistedPrincipals"]
    assert role in unlisted["Condition"]["StringNotLike"]["aws:PrincipalArn"]
    # Named by no other statement, so no refusal of a write without If-None-Match covers it.
    assert [s["Sid"] for s in policy if role in json.dumps(s)] == ["RefuseUnlistedPrincipals"]
    bucket = f"arn:aws:s3:::ithildin-runtime-{environment}"
    saved = f"{bucket}/heartbeats/{environment}/shipper/20261102T204001123456Z-0a1b2c3d.jsonl"
    # A refusal that spares the roles it names binds the shipper, which it does not name, so
    # only one that binds the roles it names, the shipper not among them, is left out.
    binding = [
        s
        for s in policy
        if s["Effect"] == "Deny"
        and s["Sid"] != "RefuseUnlistedPrincipals"
        and (
            "aws:PrincipalArn" not in (bound := s.get("Condition", {}).get("ArnLike", {}))
            or _matches(_listed(bound["aws:PrincipalArn"]), role)
        )
    ]
    calls = [("s3:PutObject", saved), ("s3:GetObject", saved), ("s3:ListBucket", bucket)]
    assert [s["Sid"] for s in binding for call in calls if _covers(s, *call)] == []


def test_the_bucket_names_what_the_release_names() -> None:
    main = INFRA / "bucket" / "main.tf"
    assert _local(main, "name") == SHADOW.bucket
    found = re.findall(r"for c in \[([^\]]*)\]", main.read_text())
    assert len(found) == 1
    # The log shipper is admitted apart from these, because it writes over its own batches.
    assert sorted(re.findall(r'"([^"]+)"', found[0])) == sorted(
        p for p in PROCESSES if p != "shipper"
    )


def test_the_session_ready_grants_name_the_namespace_the_supervisor_writes() -> None:
    supervisor = [s for s in _policy("supervisor") if s["Sid"] == "ReportSessionReady"]
    assert [s["Condition"]["StringEquals"]["cloudwatch:namespace"] for s in supervisor] == [
        NAMESPACE
    ]
    roles = (MODULE / "roles.tf").read_text()
    assert roles.count(f'"cloudwatch:namespace" = "{NAMESPACE}"') == 2


def _configuration(folder: Path) -> tuple[list[str], str]:
    """The files OpenTofu reads in a folder, and the text of its .tf files."""
    # OpenTofu also reads .tofu and .json files, and a root's own .tfvars files set its
    # inputs, so each must be one the test reads.
    suffixes = (".tf", ".tofu", ".tf.json", ".tofu.json", ".tfvars", ".tfvars.json")
    read = sorted(p.name for p in folder.iterdir() if p.name.endswith(suffixes))
    return read, "\n".join(p.read_text() for p in sorted(folder.glob("*.tf")))


def _resources(text: str) -> list[tuple[str, str]]:
    return re.findall(r'^resource\s+"([a-z0-9_]+)"\s+"([A-Za-z0-9_-]+)"', text, re.MULTILINE)


def test_each_role_holds_one_inline_policy_and_only_the_vm_change_credential_a_managed_one() -> (
    None
):
    # The plan-mode pins compare each named policy with its file, and cannot see a policy
    # resource they do not name, so a second inline policy, or a managed policy other than
    # the apply role's VM grants and the two boundaries, is refused here, where the
    # configuration is read as text. The module calls one module, the drift check's, whose
    # configuration is read beside it, so a role made there is held here too.
    read, own = _configuration(MODULE)
    assert read == [
        "drift.tf",
        "logs.tf",
        "main.tf",
        "outputs.tf",
        "promotion.tf",
        "restart.tf",
        "roles.tf",
        "variables.tf",
    ]
    assert re.findall(r'^module\s+"([^"]+)"\s+\{\n\s*source\s*=\s*"([^"]+)"', own, re.M) == [
        ("drift", "../drift")
    ]
    assert len(re.findall(r"^\s*module\s", own, re.MULTILINE)) == 1
    read, drift = _configuration(DRIFT)
    assert read == ["main.tf", "outputs.tf", "variables.tf"]
    assert not re.search(r"^\s*module\s", drift, re.MULTILINE)
    text = own + "\n" + drift
    resources = [r for r in _resources(text) if r[0].startswith("aws_iam_")]
    policies = sorted(name for kind, name in resources if kind == "aws_iam_role_policy")
    assert policies == [
        "apply",
        "deploy",
        "drift",
        "image",
        "process",
        "promotion",
        "promotion_route",
        "route",
        "vm",
        "vm_change",
    ]
    managed = sorted(name for kind, name in resources if kind == "aws_iam_policy")
    assert managed == ["apply_vm", "route_boundary", "schedule_boundary", "vm_change"]
    # Every attachment of a managed policy, to a role, a user or a group, goes through the
    # one per-role exclusive list, which names each set of VM grants once, by reference or by
    # name, so they reach no other principal.
    exclusive = "aws_iam_role_policy_attachments_exclusive"
    attachments = [r for r in resources if "attachment" in r[0]]
    assert attachments == [(exclusive, "each"), (exclusive, "drift")]
    assert ("aws_iam_role_policies_exclusive", "each") in resources
    # The drift role's own list names no managed policy at all.
    none = rf'^resource "{exclusive}" "drift" \{{\n[^}}]*^\s*policy_arns\s*=\s*\[\]\n'
    assert re.search(none, drift, re.M)
    assert ("aws_iam_role_policies_exclusive", "drift") in resources
    assert len(re.findall(r"aws_iam_policy\.apply_vm\[", text)) == 1
    assert len(re.findall(r"aws_iam_policy\.vm_change\[", text)) == 1
    assert text.count("-apply-vm") == 1
    assert text.count("-vm-change-vm") == 1
    assert "managed_policy_arns" not in text


# Each root that calls the module: the files it holds, every argument it hands the module,
# and the defaults of the variables it passes on. The module's own tests pass their inputs
# as literals, so only this table holds what each root hands it. A dropped deploy_workflow
# would make shadow's next apply destroy its deploy role, and a budget is an owner's ruling.
_PASSED_ON = {
    name: f"var.{name}" for name in ("state_bucket", "budget_limit", "lake_bucket", "lake_prefix")
}
# Each root adopts the state bucket the owner creates by hand, and adopts Auto Scaling's and
# Image Builder's roles only where the owner finds the account already holds them.
_ADOPTS = {
    "adopt_existing": "true",
    "adopt_autoscaling_role": "false",
    "adopt_imagebuilder_role": "false",
}
BOOTSTRAPS = {
    "shadow": (
        ["main.tf", "moved.tf", "variables.tf"],
        {
            "source": "../../modules/bootstrap",
            "environment": SHADOW.name,
            "account": SHADOW.deployment.account,
            "deploy_workflow": "var.deploy_workflow",
            "push_destination_arn": "var.push_destination_arn",
            "apply_changes_vm": "true",
            "simulated_broker": "true",
            "broker_key_read": "false",
            **_PASSED_ON,
        },
        {
            "budget_limit": "75",
            "deploy_workflow": "publish.yml",
            "lake_prefix": "lake",
            **_ADOPTS,
        },
    ),
    "paper": (
        ["main.tf", "variables.tf"],
        {
            "source": "../../modules/bootstrap",
            "environment": PAPER.name,
            "account": PAPER.deployment.account,
            "apply_changes_vm": "false",
            "simulated_broker": "false",
            "broker_key_read": "true",
            "promote_from": SHADOW.name,
            "promotion_workflow": "promote.yml",
            "push_destination_arn": "var.push_destination_arn",
            **_PASSED_ON,
        },
        {"budget_limit": "75", "lake_prefix": "lake", **_ADOPTS},
    ),
}


def test_every_root_that_calls_the_bootstrap_module_is_checked() -> None:
    # A third caller, such as live, is held by the check below only once it has a row.
    callers = {
        p.parent.relative_to(ROOT).as_posix()
        for p in (ROOT / "infra").rglob("*")
        if p.name.endswith((".tf", ".tofu", ".tf.json", ".tofu.json"))
        and ".terraform" not in p.parts
        and any(
            (p.parent / source).resolve() == MODULE.resolve()
            for source in re.findall(
                r'\bsource"?\s*[:=]\s*"([^"]+)"',
                re.sub(r"^\s*(#|//).*$", "", p.read_text(), flags=re.M),
            )
        )
    }
    assert callers == {f"infra/{e}/bootstrap" for e in BOOTSTRAPS}


def _defaults(root: Path, *, every: bool = True) -> dict[str, str]:
    text = (root / "variables.tf").read_text()
    found = dict(
        re.findall(
            r'^variable\s+"([a-z_]+)"\s+\{[^}]*?'
            r'^\s*default\s*=\s*"?([^"\s#]*)"?[ \t]*(?:#[^\n]*)?$',
            text,
            re.MULTILINE | re.DOTALL,
        )
    )
    if not every:
        return found
    # A default the pattern cannot read, such as one after a brace, fails here by name.
    declared = {
        name
        for name, block in re.findall(r'^variable\s+"([a-z_]+)"\s+\{\n(.*?)^\}', text, re.M | re.S)
        if re.search(r"^\s*default\s*=", block, re.MULTILINE)
    }
    assert set(found) == declared, declared - set(found)
    return found


@pytest.mark.parametrize("environment", BOOTSTRAPS)
def test_each_bootstrap_roots_output_passes_the_modules_output_of_its_own_name(
    environment: str,
) -> None:
    # The owner copies these outputs into GitHub environments' secrets, so an output that
    # read another of the module's would hand a job the wrong role. Paper's VM change
    # role's ARN, which the paper-vm environment's secret takes, is among them.
    _, text = _configuration(ROOT / "infra" / environment / "bootstrap")
    outputs = re.findall(r'^output\s+"([a-z_]+)"\s+\{\n(.*?)^\}', text, re.MULTILINE | re.DOTALL)
    assert outputs
    for name, body in outputs:
        assert re.findall(r"^\s*value\s*=\s*(\S+)\s*$", body, re.MULTILINE) == [
            f"module.bootstrap.{name}"
        ], name
    if environment == "paper":
        assert "vm_change_role_arn" in dict(outputs)


@pytest.mark.parametrize("environment", BOOTSTRAPS)
def test_each_bootstrap_root_only_calls_the_module(environment: str) -> None:
    # A role or a policy made in the root would escape every check above, so a root makes
    # no resource of its own and calls the module once, with exactly the listed arguments.
    files, arguments, defaults = BOOTSTRAPS[environment]
    root = ROOT / "infra" / environment / "bootstrap"
    read, text = _configuration(root)
    assert read == files
    assert _resources(text) == []
    assert re.findall(r'^module\s+"([^"]+)"', text, re.MULTILINE) == ["bootstrap"]
    call = _module_call(root)
    passed = dict(re.findall(r"^\s*([a-z_]+)\s*=\s*(\S+)\s*$", call, re.MULTILINE))
    assert len(re.findall(r"^\s*[a-z_]+\s*=", call, re.MULTILINE)) == len(passed)
    assert {k: v.strip('"') for k, v in passed.items()} == arguments
    assert _defaults(root) == defaults
    # OpenTofu refuses an import inside a module, so each root adopts the state bucket the
    # owner creates by hand, and Auto Scaling's and Image Builder's roles where the account
    # holds them, into the module, each only behind its own switch.
    blocks = re.findall(r"^import\s+\{\n(.*?)^\}", text, re.MULTILINE | re.DOTALL)
    assert len(blocks) == len(re.findall(r"^import\b", text, re.MULTILINE))
    imports = set()
    for block in blocks:
        switch = re.search(r"^\s*for_each\s*=\s*(.+?)\s*$", block, re.MULTILINE)
        target = re.search(r"^\s*to\s*=\s*(\S+)\s*$", block, re.MULTILINE)
        key = re.search(r"^\s*id\s*=\s*(\S+)\s*$", block, re.MULTILINE)
        assert switch is not None and target is not None and key is not None
        imports.add((switch.group(1), target.group(1), key.group(1)))
    assert len(imports) == len(blocks)
    service_roles = (
        "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/aws-service-role/"
    )
    role = f"{service_roles}autoscaling.amazonaws.com/AWSServiceRoleForAutoScaling"
    builds = f"{service_roles}imagebuilder.amazonaws.com/AWSServiceRoleForImageBuilder"
    assert imports == {
        (
            "var.adopt_existing ? toset([var.state_bucket]) : toset([])",
            "module.bootstrap.aws_s3_bucket.state",
            "each.value",
        ),
        (
            f'var.adopt_autoscaling_role ? toset(["{role}"]) : toset([])',
            "module.bootstrap.aws_iam_service_linked_role.autoscaling",
            "each.value",
        ),
        # Every account bakes the VM image it launches, so every root adopts Image
        # Builder's role where the account already holds it.
        (
            f'var.adopt_imagebuilder_role ? toset(["{builds}"]) : toset([])',
            "module.bootstrap.aws_iam_service_linked_role.imagebuilder",
            "each.value",
        ),
    }


@pytest.mark.parametrize("environment", BOOTSTRAPS)
def test_the_modules_tests_plan_with_the_roots_own_defaults(environment: str) -> None:
    # The module's tests set their inputs themselves, so a budget they pin at 75 holds the
    # root's budget only while the root's default is the value the test passes.
    test = (MODULE / "tests" / f"{environment}.tftest.hcl").read_text()
    block = re.search(r"^variables \{\n(.*?)^\}", test, re.MULTILINE | re.DOTALL)
    assert block is not None
    given = dict(re.findall(r'^\s*([a-z_]+)\s*=\s*"([^"]*)"', block.group(1), re.MULTILINE))
    defaults = _defaults(ROOT / "infra" / environment / "bootstrap")
    # The module's tests leave lake_prefix to the module's own default, so that default is
    # held equal to the root's.
    assert _defaults(MODULE, every=False)["lake_prefix"] == defaults["lake_prefix"]
    pinned = {"budget_limit", "deploy_workflow"} & set(defaults)
    assert {k: given.get(k) for k in pinned} == {k: defaults[k] for k in pinned}


def test_shadows_moved_blocks_carry_every_resource_it_held_into_the_module() -> None:
    # The owner's first apply after the move must plan no change. A resource whose moved
    # block is missing or wrong would be destroyed and made again, and a role made again
    # breaks the trust each worker role holds in the VM's role. A resource added to the
    # module later needs no moved block, and goes in added_after_the_move.
    added_after_the_move = {
        "aws_iam_role.image",
        "aws_iam_instance_profile.image",
        "aws_iam_role_policy.image",
        "aws_iam_service_linked_role.imagebuilder",
        "aws_iam_role.vm_change",
        "aws_iam_role_policy.vm_change",
        "aws_iam_policy.vm_change",
        # Paper's promotion role and check, which shadow never makes.
        *(f"{kind}.{name}" for kind, name in _resources((MODULE / "promotion.tf").read_text())),
        # The state bucket's policy, which came with the drift check.
        *(f"{kind}.{name}" for kind, name in _resources((MODULE / "drift.tf").read_text())),
        # The host's log group and the image build's, which came with the log store.
        *(f"{kind}.{name}" for kind, name in _resources((MODULE / "logs.tf").read_text())),
        # Each container's restart switch, which came with #651.
        *(f"{kind}.{name}" for kind, name in _resources((MODULE / "restart.tf").read_text())),
    }
    counted = {"aws_iam_policy.apply_vm", "aws_iam_role.deploy", "aws_iam_role_policy.deploy"}
    _, module = _configuration(MODULE)
    declared = {f"{kind}.{name}" for kind, name in _resources(module)}
    text = (INFRA / "bootstrap" / "moved.tf").read_text()
    moved = re.findall(
        r"^moved\s+\{\n\s*from\s*=\s*(\S+)\n\s*to\s*=\s*(\S+)\n\}", text, re.MULTILINE
    )
    assert len(moved) == text.count("moved {")
    assert {f for f, _ in moved} == declared - added_after_the_move
    for source, target in moved:
        assert target == f"module.bootstrap.{source}" + ("[0]" if source in counted else "")


def test_the_modules_moved_blocks_uncount_shadows_image_roles_alone() -> None:
    # Shadow made the image build's role and Image Builder's role as one of a count while
    # only it baked an image. The module's moved blocks carry each to its address now, so
    # shadow's next apply moves them rather than destroy and make them again, which would
    # break the trust Image Builder's build instance profile holds in the role.
    _, module = _configuration(MODULE)
    moved = re.findall(
        r"^moved\s+\{\n\s*from\s*=\s*(\S+)\n\s*to\s*=\s*(\S+)\n\}", module, re.MULTILINE
    )
    assert len(moved) == module.count("moved {")
    uncounted = [
        "aws_iam_role.image",
        "aws_iam_instance_profile.image",
        "aws_iam_role_policy.image",
        "aws_iam_service_linked_role.imagebuilder",
    ]
    assert moved == [(f"{address}[0]", address) for address in uncounted]
    declared = {f"{kind}.{name}" for kind, name in _resources(module)}
    assert set(uncounted) <= declared
    for address in uncounted:
        kind, name = address.split(".")
        block = re.search(rf'^resource "{kind}" "{name}" \{{\n(.*?)^\}}', module, re.M | re.S)
        assert block is not None, address
        assert not re.search(r"^\s*count\s*=", block.group(1), re.MULTILINE), address


def _papers(doc: dict) -> dict:
    text = json.dumps(doc).replace(SHADOW.name, PAPER.name)
    return json.loads(text.replace(SHADOW.name.capitalize(), PAPER.name.capitalize()))


def _size_grants() -> list[dict]:
    """The two statements paper's VM role holds and shadow's does not, written out whole."""
    return [
        {
            "Sid": "SetItsOwnGroupsSize",
            "Effect": "Allow",
            "Action": ["autoscaling:SetDesiredCapacity"],
            "Resource": [as_paper(VM_GROUP).replace(":u-1:", ":*:")],
        },
        {
            "Sid": "ReadItsGroupsRefreshes",
            "Effect": "Allow",
            "Action": ["autoscaling:DescribeInstanceRefreshes"],
            "Resource": ["*"],
            "Condition": {"StringEquals": {"aws:RequestedRegion": "us-east-1"}},
        },
    ]


@pytest.mark.parametrize("role", sorted(p.stem for p in PAPER_POLICIES.glob("*.json")))
def test_only_papers_vm_and_promotion_roles_set_the_groups_size(role) -> None:
    """Neither may set another group's size, and no role of shadow's may set one."""
    sets = ("autoscaling:SetDesiredCapacity", "autoscaling:TerminateInstanceInAutoScalingGroup")
    own, other = as_paper(VM_GROUP), as_paper(group(OTHER_VM))
    assert allowed(role, sets[0], own, folder=PAPER_POLICIES) is (role in ("vm", "promotion"))
    for action, resource in ((sets[0], other), (sets[0], VM_GROUP), (sets[1], own)):
        assert not allowed(role, action, resource, even_if_conditional=True, folder=PAPER_POLICIES)
    if (POLICIES / f"{role}.json").exists():
        assert not allowed(role, sets[0], VM_GROUP, even_if_conditional=True)


def _samples_grants() -> list[dict]:
    """The two statements paper's supervisor holds and shadow's does not, written out whole."""
    samples = "arn:aws:s3:::ithildin-runtime-paper/accounts/paper1/samples/*"
    return [
        {
            "Sid": "ReadTheSamplesRecords",
            "Effect": "Allow",
            "Action": ["s3:GetObject"],
            "Resource": [f"{samples}/ended.json", f"{samples}/opened.json"],
        },
        {
            "Sid": "CreateASamplesEnd",
            "Effect": "Allow",
            "Action": ["s3:PutObject"],
            "Resource": [f"{samples}/ended.json"],
        },
    ]


@pytest.mark.parametrize("role", sorted(p.stem for p in PAPER_POLICIES.glob("*.json")))
def test_only_the_supervisor_ends_a_sample_and_no_role_opens_one(role) -> None:
    opened = paper(keys.sample_opened_key(PAPER_ACCOUNT, "chan-1"))
    ended = paper(keys.sample_ended_key(PAPER_ACCOUNT, "chan-1"))
    reads = role in ("supervisor", "promotion")
    for key in (opened, ended):
        assert allowed(role, "s3:GetObject", key, folder=PAPER_POLICIES) is reads
        assert not allowed(role, "s3:DeleteObject", key, folder=PAPER_POLICIES)
    assert not allowed(role, "s3:PutObject", opened, folder=PAPER_POLICIES)
    assert allowed(role, "s3:PutObject", ended, folder=PAPER_POLICIES) is (role == "supervisor")


def test_paper_differs_from_shadow_only_where_the_modules_inputs_say() -> None:
    # Both files sets come from one module, so any other difference is a grant one
    # environment holds and the other does not, which no input explains.
    shadow = {p.stem: json.loads(p.read_text()) for p in POLICIES.glob("*.json")}
    paper = {p.stem: json.loads(p.read_text()) for p in PAPER_POLICIES.glob("*.json")}
    # Paper has no deploy role, and its apply role holds no managed policy of VM grants,
    # which its VM change role holds instead. Only paper has the promotion role and its
    # check's route.
    assert sorted(paper) == sorted(
        (set(shadow) - {"deploy", "apply-vm"})
        | {"vm-change", "vm-change-vm", "promotion", "promotion-route"}
    )
    del paper["promotion"], paper["promotion-route"]
    expected = {name: _papers(doc) for name, doc in shadow.items() if name in paper}
    # Paper's drift role reads the VM's root's state as well, since the VM change role applies
    # that root apart from the apply role.
    drift_state = expected["drift"]["Statement"][0]["Resource"]
    vm_state = "arn:aws:s3:::example-state/paper-vm/terraform.tfstate"
    drift_state += [vm_state, f"{vm_state}.tflock"]
    # Only paper holds a registered sample, so only its supervisor reads one's records and
    # writes one's end.
    supervisor = expected["supervisor"]["Statement"]
    at = [s["Sid"] for s in supervisor].index("ReadTheRestartSwitches") + 1
    supervisor[at:at] = _samples_grants()
    # Only paper replays a sample overnight, so only its VM ends itself once that is done.
    vm = expected["vm"]["Statement"]
    at = [s["Sid"] for s in vm].index("ReadWhyItsGroupLaunchedIt") + 1
    vm[at:at] = _size_grants()
    # Paper's VM change role holds shadow's apply role's VM grants, less the launch of
    # Canonical's images, which shadow keeps only until a VM has run on its baked image.
    vm_grants = _papers(shadow["apply-vm"])
    canonical = [
        s for s in vm_grants["Statement"] if s["Sid"] == "LaunchOnlyImagesAWSOrCanonicalPublish"
    ]
    assert len(canonical) == 1
    vm_grants["Statement"].remove(canonical[0])
    expected["vm-change-vm"] = vm_grants
    # Its inline policy holds the apply role's state grants on its own key, passes the VM's
    # and the image build's roles and no other, and carries every refusal every other role
    # carries but the refusal of VM changes.
    state = _papers(shadow["apply"])["Statement"][:3]
    assert [s["Sid"] for s in state] == [
        "ListTheStateBucket",
        "ReadAndWriteInfraPapersStateAndLock",
        "ReleaseTheLock",
    ]
    state = json.loads(
        json.dumps(state)
        .replace("/paper/terraform", "/paper-vm/terraform")
        .replace("InfraPapersState", "InfraPaperVMsState")
    )
    roles = [f"arn:aws:iam::000000000000:role/{PAPER.queue_prefix}-{n}" for n in ("vm", "image")]
    passing = {
        "Sid": "RefusePassingAnyOtherRole",
        "Effect": "Deny",
        "Action": ["iam:PassRole"],
        "NotResource": roles,
    }
    common = [
        s
        for s in expected["vm"]["Statement"]
        if s["Effect"] == "Deny" and s["Sid"] not in ("RefusePassingRoles", "RefuseChangingTheVM")
    ]
    expected["vm-change"] = {
        "Version": "2012-10-17",
        "Statement": [*state, passing, *common],
    }
    # Paper's apply role passes neither the VM's role nor the image build's, and carries
    # the refusal of VM changes.
    apply = expected["apply"]["Statement"]
    passing = [s for s in apply if s["Sid"] == "RefusePassingAnyOtherRole"][0]
    for name in ("vm", "image"):
        role_arn = f"arn:aws:iam::000000000000:role/{PAPER.queue_prefix}-{name}"
        assert role_arn in passing["NotResource"]
        passing["NotResource"].remove(role_arn)
    vm_changes = [s for s in expected["vm"]["Statement"] if s["Sid"] == "RefuseChangingTheVM"]
    apply.insert(apply.index(passing) + 1, *vm_changes)
    # Paper's execution role holds no grant on the simulated broker's log.
    execution = expected["execution"]["Statement"]
    sim = [s for s in execution if s["Sid"] == "CreateAndReadTheSimulatedBrokersCalls"]
    assert len(sim) == 1
    execution.remove(sim[0])
    # Paper's execution role reads paper's broker key, and its refusal of the broker path is
    # the narrower pair in place of RefuseTheBrokerKey.
    key = "arn:aws:ssm:us-east-1:000000000000:parameter/ithildin/paper/broker/key"
    # Its grant follows the last of the grants both environments hold, the switch's create.
    switch = [s["Sid"] for s in execution].index("CreateTheKillSwitch")
    execution.insert(
        switch + 1,
        {
            "Sid": "ReadTheBrokerKey",
            "Effect": "Allow",
            "Action": ["ssm:GetParameter"],
            "Resource": [key],
        },
    )
    (refusal,) = [s for s in execution if s["Sid"] == "RefuseTheBrokerKey"]
    at = execution.index(refusal)
    execution[at : at + 1] = [
        {
            "Sid": "RefuseTheBrokerKeysOtherReads",
            "Effect": "Deny",
            "Action": ["ssm:GetParameters", "ssm:GetParameterHistory"],
            "Resource": refusal["Resource"],
        },
        {
            "Sid": "RefuseEveryParameterButTheBrokerKey",
            "Effect": "Deny",
            "Action": ["ssm:GetParameter"],
            "NotResource": [key],
        },
    ]
    assert paper == expected


def test_papers_bucket_differs_from_shadows_only_in_the_roles_it_admits() -> None:
    folder = ROOT / "infra"
    shadow = json.loads((folder / "shadow/bucket/tests/shadow-bucket-policy.json").read_text())
    paper = json.loads((folder / "paper/bucket/tests/paper-bucket-policy.json").read_text())
    expected = _papers(shadow)
    unlisted = [s for s in expected["Statement"] if s["Sid"] == "RefuseUnlistedPrincipals"][0]
    roles = unlisted["Condition"]["StringNotLike"]["aws:PrincipalArn"]
    role = f"arn:aws:iam::000000000000:role/{PAPER.queue_prefix}-"
    # Paper has no deploy role, and admits its VM change role, which its bootstrap makes, and
    # #398's promotion role, by name before that one exists.
    at = roles.index(f"{role}deploy")
    roles[at : at + 2] = [f"{role}apply", f"{role}vm-change", f"{role}promotion"]
    assert paper == expected


# The VM's own changes: what runs code on it is the VM change credential's alone, which is
# shadow's apply role and paper's VM change role.

VM_CHANGES = (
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
    # The apply picks the VM's image from this account's images by their tags, so making an
    # image, by EC2 or by Image Builder, changes what the VM runs too.
    "ec2:CreateImage",
    "ec2:RegisterImage",
    "ec2:CopyImage",
    "ec2:ImportImage",
    # Copying, retrying, restoring, enabling or undeprecating an image puts one among them too.
    "ec2:CreateRestoreImageTask",
    "ec2:RestoreImageFromRecycleBin",
    "ec2:EnableImage",
    "ec2:DisableImageDeprecation",
    "imagebuilder:CreateImage",
    "imagebuilder:CreateComponent",
    "imagebuilder:CreateImageRecipe",
    "imagebuilder:CreateDistributionConfiguration",
    "imagebuilder:UpdateDistributionConfiguration",
    "imagebuilder:CreateInfrastructureConfiguration",
    "imagebuilder:UpdateInfrastructureConfiguration",
    "imagebuilder:CreateImagePipeline",
    "imagebuilder:StartImagePipelineExecution",
    "imagebuilder:ImportVmImage",
    "imagebuilder:DistributeImage",
    "imagebuilder:RetryImage",
    "imagebuilder:StartResourceStateUpdate",
    "imagebuilder:SendWorkflowStepAction",
)


@pytest.mark.parametrize("role", ("deploy", "vm", "image", *PROCESSES))
@pytest.mark.parametrize("action", VM_CHANGES)
def test_every_role_but_the_apply_role_refuses_each_change_that_runs_code_on_the_vm(role, action):
    for resource in (VM_GROUP, ec2("launch-template/lt-1"), ec2("instance/i-1")):
        assert [s for s in _policy(role) if _refuses(s, action, resource)], (role, action)


@pytest.mark.parametrize("action", VM_CHANGES)
def test_the_apply_role_refuses_no_change_to_the_vm(action) -> None:
    for resource in (VM_GROUP, ec2("launch-template/lt-1"), ec2("instance/i-1")):
        assert not [s for s in _policy("apply") if _refuses(s, action, resource)]


PAPER_VM_GROUP = group(OTHER_VM)


@pytest.mark.parametrize("role", [r for r in PAPER_REFUSING_ROLES if r != "vm-change"])
@pytest.mark.parametrize("action", VM_CHANGES)
def test_every_paper_role_but_the_vm_change_role_refuses_each_change_that_runs_code_on_the_vm(
    role, action
):
    # Paper's apply role is no VM change credential, so it is refused these too.
    for resource in (PAPER_VM_GROUP, ec2("launch-template/lt-1"), ec2("instance/i-1")):
        assert [s for s in _policy(role, PAPER_POLICIES) if _refuses(s, action, resource)], (
            role,
            action,
        )


@pytest.mark.parametrize("action", VM_CHANGES)
def test_papers_vm_change_role_refuses_no_change_to_the_vm(action) -> None:
    for resource in (PAPER_VM_GROUP, ec2("launch-template/lt-1"), ec2("instance/i-1")):
        assert not [
            s for s in _policy("vm-change", PAPER_POLICIES) if _refuses(s, action, resource)
        ]


def test_papers_vm_change_role_passes_the_vms_and_the_image_builds_roles_to_ec2_alone() -> None:
    statements = _policy("vm-change", PAPER_POLICIES)
    roles = [f"arn:aws:iam::000000000000:role/{PAPER.queue_prefix}-{n}" for n in ("vm", "image")]
    passing = [s for s in statements if s["Effect"] == "Allow" and "iam:PassRole" in s["Action"]]
    assert passing == [
        {
            "Sid": "PassTheVMsAndTheImageBuildsRolesToEC2",
            "Effect": "Allow",
            "Action": ["iam:PassRole"],
            "Resource": roles,
            "Condition": {"StringEquals": {"iam:PassedToService": "ec2.amazonaws.com"}},
        }
    ]
    # Any other role, such as a process's, is refused outright, whatever a grant says.
    other = f"arn:aws:iam::000000000000:role/{PAPER.queue_prefix}-execution"
    assert [s for s in statements if _refuses(s, "iam:PassRole", other)]
    assert not [s for r in roles for s in statements if _refuses(s, "iam:PassRole", r)]


def test_papers_vm_change_role_launches_only_images_paper_bakes() -> None:
    # A template made under the VM change role names a baked image from its first version,
    # so it holds no grant to launch Canonical's images, which shadow keeps only until a VM
    # has run on its baked image.
    launches = [
        s
        for s in _policy("vm-change", PAPER_POLICIES)
        if s["Effect"] == "Allow" and _covers(s, "ec2:RunInstances", image())
    ]
    assert launches == [
        {
            "Sid": "LaunchTheImagesThisAccountBakesForTheVM",
            "Effect": "Allow",
            "Action": ["ec2:RunInstances"],
            "Resource": [image("*")],
            "Condition": {
                "StringEquals": {
                    "ec2:Owner": "000000000000",
                    "aws:ResourceTag/ithildin:environment": PAPER.name,
                }
            },
        }
    ]


def _statement(role: str, sid: str) -> dict:
    found = [s for s in _policy(role) if s.get("Sid") == sid]
    assert len(found) == 1, f"{role} holds {len(found)} statements named {sid}"
    return found[0]


def test_the_apply_role_passes_the_vms_and_the_image_builds_roles_to_ec2_alone() -> None:
    # Image Builder starts the build's instance with the image build's role, so the apply
    # role passes it, and the VM's role, to EC2 and to no other service.
    passing = _statement("apply", "PassTheVMsAndTheImageBuildsRolesToEC2")
    assert passing["Action"] == ["iam:PassRole"]
    assert passing["Resource"] == [
        "arn:aws:iam::000000000000:role/ithildin-shadow-vm",
        "arn:aws:iam::000000000000:role/ithildin-shadow-image",
    ]
    assert passing["Condition"] == {"StringEquals": {"iam:PassedToService": "ec2.amazonaws.com"}}
    # No other statement passes either role, to EC2 or to anything else.
    for role in passing["Resource"]:
        assert [
            s
            for s in _policy("apply")
            if s["Effect"] == "Allow" and _covers(s, "iam:PassRole", role)
        ] == [passing], role


def test_the_image_builds_role_decrypts_only_through_image_builder() -> None:
    # The build's instance decrypts the component Image Builder hands it, and no other key
    # use reaches it, such as a SecureString read through Systems Manager.
    decrypt = _statement("image", "DecryptTheComponentThroughImageBuilder")
    assert decrypt["Action"] == ["kms:Decrypt"]
    assert decrypt["Condition"] == {
        "StringEquals": {"kms:ViaService": "imagebuilder.us-east-1.amazonaws.com"},
        "ForAnyValue:StringEquals": {"kms:EncryptionContextKeys": "aws:imagebuilder:arn"},
    }

    # Every KMS action counts, not Decrypt alone, because kms:CreateGrant or
    # kms:ReEncryptFrom reaches decryption another way. A pattern counts when the text
    # before its first wildcard could begin a KMS action, as `*`, `k*` and `KMS:Create*` do,
    # and an Allow of NotAction counts whatever it names.
    def reaches_kms(statement: dict) -> bool:
        if "NotAction" in statement:
            return True
        for pattern in _listed(statement["Action"]):
            prefix = re.split(r"[*?]", pattern, maxsplit=1)[0].lower()
            if "kms:".startswith(prefix) or prefix.startswith("kms:"):
                return True
        return False

    kms = [s for s in _policy("image") if s["Effect"] == "Allow" and reaches_kms(s)]
    assert kms == [decrypt]


def test_each_ec2_resource_the_apply_role_creates_carries_shadows_tag_from_its_create() -> None:
    # Every create of a resource that may carry a tag asks for shadow's tag in the request,
    # and the tag may go on only in that create, so nothing made by hand can be tagged into
    # the grants that change tagged resources.
    tag = "aws:RequestTag/ithildin:environment"
    creates = [
        s
        for s in _policy("apply")
        if s["Effect"] == "Allow" and s.get("Condition", {}).get("StringEquals", {}).get(tag)
    ]
    assert {s["Condition"]["StringEquals"][tag] for s in creates} == {SHADOW.name}
    created = {a.removeprefix("ec2:") for s in creates for a in _listed(s["Action"])}
    tagging = _statement("apply", "TagOnlyWhileCreating")
    assert tagging["Action"] == ["ec2:CreateTags"]
    assert set(tagging["Condition"]["StringEquals"]["ec2:CreateAction"]) == created | {
        "RunInstances"
    }
    changed = _statement("apply", "ChangeTheVMsNetworkAndTemplateWhereTagged")
    assert changed["Condition"] == {
        "StringEquals": {"aws:ResourceTag/ithildin:environment": SHADOW.name}
    }
    # A create inside a VPC names that VPC too, and only the tagged grant lets it.
    vpc = ec2("vpc/vpc-1")
    for s in creates:
        if "ec2:CreateVpc" not in s["Action"]:
            assert not _covers(s, "ec2:CreateSubnet", vpc)
    assert _covers(changed, "ec2:CreateSubnet", vpc)


def test_the_apply_role_launches_only_published_images_from_a_launch_template() -> None:
    # Canonical's images carry the owner alias "amazon", and an aliased image gives
    # ec2:Owner its alias, so a grant on Canonical's account alone launched nothing.
    published = _statement("apply", "LaunchOnlyImagesAWSOrCanonicalPublish")
    assert published["Condition"] == {"StringEquals": {"ec2:Owner": ["099720109477", "amazon"]}}
    # The image this account bakes for the VM carries shadow's tag, which no role adds later.
    baked = _statement("apply", "LaunchTheImagesThisAccountBakesForTheVM")
    assert baked["Resource"] == [image("*")]
    assert baked["Condition"] == {
        "StringEquals": {
            "ec2:Owner": "000000000000",
            "aws:ResourceTag/ithildin:environment": SHADOW.name,
        }
    }
    launched = _statement("apply", "LaunchFromALaunchTemplate")
    assert launched["Condition"] == {
        "ArnLike": {"ec2:LaunchTemplate": f"arn:aws:ec2:{REGION_ACCOUNT}:launch-template/*"}
    }
    # No statement lets RunInstances without one of those conditions or a tagged template.
    for s in _policy("apply"):
        if s["Effect"] == "Allow" and "ec2:RunInstances" in s["Action"]:
            assert "Condition" in s, s["Sid"]


def test_the_apply_role_refuses_a_group_on_the_latest_or_default_template() -> None:
    refusal = _statement("apply", "RefuseAGroupOnTheLatestOrDefaultTemplate")
    assert refusal["Effect"] == "Deny"
    assert refusal["Condition"] == {"Bool": {"autoscaling:LaunchTemplateVersionSpecified": "false"}}
    # The create alone, because the provider's create ends with an update that names no
    # template, and AWS does not document what the key holds then.
    assert refusal["Action"] == ["autoscaling:CreateAutoScalingGroup"]


def test_every_key_the_pin_check_reads_falls_under_the_vm_roles_read(tmp_path: Path) -> None:
    # The pin check reads the day's plan, then the pin when there is none, then the block
    # record, the deploy record and the promotion record of the digest it found. A read the
    # VM's role lacks answers 403, which the check reads as a store that does not answer, so
    # every pin check and every launch hook would refuse.
    spec = importlib.util.spec_from_file_location(
        "ithildin_provision_keys", Path(__file__).parents[1] / "host" / "ithildin_provision.py"
    )
    provision = importlib.util.module_from_spec(spec)
    # A dataclass looks its module up by name while the module runs.
    sys.modules[spec.name] = provision
    spec.loader.exec_module(provision)
    config = tmp_path / "provision.toml"
    config.write_text('lake_bucket = "lake"\nlake_prefix = "lake"\n')
    machine = provision.read_machine(
        Path(__file__).parents[1] / "host" / "shadow" / "machine.toml", config
    )
    digest = "sha256:" + SHA
    body = json.dumps({"digest": digest, "release": digest}).encode()

    class Recorder:
        def __init__(self, held: set[str]) -> None:
            self.held = held
            self.read: list[tuple[str, str]] = []

        def clock(self) -> datetime:
            return AT

        def get_object(self, bucket: str, key: str, *, most: int = 0) -> bytes | None:
            self.read.append((bucket, key))
            return body if any(key.startswith(h) for h in self.held) else None

    read = []
    for held in ({"release/pin.json", "release/promotions/"}, {"runs/", "release/deploys/"}):
        aws = Recorder(held)
        found, _ = provision.resolve(machine, aws)
        provision.recorded(machine, aws, found)
        read += aws.read
    keys_read = {key for _, key in read}
    assert {b for b, _ in read} == {SHADOW.bucket}
    assert {k.split("/")[1] for k in keys_read if k.startswith("release/")} == {
        "pin.json",
        "blocked",
        "deploys",
        "promotions",
    }
    assert any(k.endswith("/plan.json") for k in keys_read)
    statement = _statement("vm", "ReadThePinItsRecordsAndEachRunsPlan")
    for key in keys_read:
        assert _covers(statement, "s3:GetObject", obj(key)), key
        assert allowed("vm", "s3:GetObject", obj(key)), key


@pytest.mark.parametrize("role", EVERY_ROLE)
def test_no_role_changes_the_environment_tag_once_a_resource_exists(role) -> None:
    refusal = _statement(role, "RefuseChangingTheEnvironmentTag")
    assert refusal["Effect"] == "Deny"
    assert refusal["Action"] == ["ec2:CreateTags"]
    assert refusal["Resource"] == ["*"]
    # IAM reads a ResourceTag key without regard to case, so the refusal does too.
    assert refusal["Condition"] == {
        "Null": {"ec2:CreateAction": "true"},
        "ForAnyValue:StringEqualsIgnoreCase": {"aws:TagKeys": ["ithildin:environment"]},
    }
    # A removal names no key, or every key, so it is refused whole.
    for resource in (ec2("vpc/vpc-1"), ec2("launch-template/lt-1"), ec2("instance/i-1")):
        assert [s for s in _policy(role) if _refuses(s, "ec2:DeleteTags", resource)]


# Paper's promotion role, by the step of scripts/promote_paper.py that makes each call.
# tests/test_promote_paper.py runs a promotion and holds every call it records to this file
# too, so a step that starts a new read fails there, and a grant no step uses fails here.

PAPER_BUCKET = f"arn:aws:s3:::{PAPER.bucket}"
PAPER_ACCOUNT = PAPER.deployment.account
SHADOW_RUN = keys.run_part(Mode.SHADOW, date(2026, 12, 2), date(2026, 12, 2))
DIGEST = "sha256:" + SHA


def paper(key: str) -> str:
    return f"{PAPER_BUCKET}/{key}"


PROMOTION_ROWS = [
    # Step 9: whether a registered sample is open on paper, which is owed a replay.
    ("9", "s3:ListBucket", PAPER_BUCKET, True),
    ("9", "s3:GetObject", paper(keys.sample_opened_key(PAPER_ACCOUNT, "chan-1")), True),
    ("9", "s3:GetObject", paper(keys.sample_ended_key(PAPER_ACCOUNT, "chan-1")), True),
    ("none", "s3:GetObject", paper(f"accounts/{PAPER_ACCOUNT}/samples/chan-1/other.json"), False),
    # Step 3: shadow's sessions and each one's comparison with a replay.
    ("3", "s3:ListBucket", BUCKET, True),
    ("3", "s3:GetObject", obj(keys.run_stop_key(DEPLOYMENT, SHADOW_RUN)), True),
    ("3", "s3:GetObject", obj(keys.plan_key(DEPLOYMENT, SHADOW_RUN)), True),
    ("3", "s3:GetObject", obj(keys.result_key(DEPLOYMENT, SHADOW_RUN, AT, REPLAY_STAGE)), True),
    (
        "3",
        "s3:GetObject",
        obj(keys.output_key(DEPLOYMENT, SHADOW_RUN, AT, REPLAY_STAGE, REPLAY_OUTPUT)),
        True,
    ),
    # Step 1: shadow's pin.
    ("1", "s3:GetObject", obj(keys.release_pin_key()), True),
    # Steps 2, 4 and 8: shadow's deploy records and block records.
    ("2, 4", "s3:GetObject", obj(keys.deploy_record_key(DIGEST)), True),
    ("8", "s3:GetObject", obj(keys.blocked_record_key(DIGEST)), True),
    # Steps 2, 8 and 9: paper's pin, its promotion and block records.
    ("2", "s3:GetObject", paper(keys.release_pin_key()), True),
    ("2, 9", "s3:GetObject", paper(keys.promotion_record_key(DIGEST)), True),
    ("8", "s3:GetObject", paper(keys.blocked_record_key(DIGEST)), True),
    # Step 8: whether a pause on promotion stands, read by listing its one key.
    ("8", "s3:ListBucket", PAPER_BUCKET, True),
    # Steps 9 and 10: the promotion record, then the pin.
    ("9", "s3:PutObject", paper(keys.promotion_record_key(DIGEST)), True),
    ("10", "s3:PutObject", paper(keys.release_pin_key()), True),
    # After step 10: a VM for the night's replay, and nothing else of its group.
    ("after 10", "autoscaling:SetDesiredCapacity", as_paper(VM_GROUP), True),
    ("none", "autoscaling:UpdateAutoScalingGroup", as_paper(VM_GROUP), False),
    ("none", "autoscaling:PutScheduledUpdateGroupAction", as_paper(VM_GROUP), False),
    ("none", "autoscaling:StartInstanceRefresh", as_paper(VM_GROUP), False),
    ("none", "autoscaling:SetInstanceProtection", as_paper(VM_GROUP), False),
    # No step reads these, so none is granted. The first eight are what stops paper, which holds
    # no release back.
    ("none", "s3:GetObject", paper(keys.account_halts_prefix(PAPER_ACCOUNT) + "x.json"), False),
    ("none", "s3:GetObject", paper(f"accounts/{PAPER_ACCOUNT}/overrides/{SHA}.json"), False),
    ("none", "s3:GetObject", paper(keys.journal_entry_key(PAPER_ACCOUNT, 1)), False),
    ("none", "s3:GetObject", paper(keys.caps_key(PAPER_ACCOUNT)), False),
    ("none", "s3:GetObject", paper(keys.release_key(PAPER_ACCOUNT, SHA)), False),
    ("none", "s3:GetObject", paper(keys.loss_stop_key(PAPER_ACCOUNT)), False),
    ("none", "s3:GetObject", paper(keys.kill_switch_key(PAPER_ACCOUNT)), False),
    ("none", "s3:GetObject", paper(keys.account_lease_key(PAPER_ACCOUNT)), False),
    ("none", "s3:GetObject", paper(f"runs/{PAPER.deployment.name}/{SHADOW_RUN}/plan.json"), False),
    # The job reads neither a halt nor a drill record of shadow's.
    ("none", "s3:GetObject", obj(keys.run_halt_key(DEPLOYMENT, SHADOW_RUN)), False),
    ("none", "s3:GetObject", obj(keys.result_key(DEPLOYMENT, SHADOW_RUN, AT, "data")), False),
    ("none", "s3:GetObject", obj(keys.drill_record_key("stored-halt", AT)), False),
    ("none", "s3:GetObject", obj(f"heartbeats/{DEPLOYMENT}/x.json"), False),
    ("none", "s3:GetObject", obj(f"journal/{ACCOUNT}/1.json"), False),
    (
        "none",
        "s3:GetObject",
        obj(f"runs/{DEPLOYMENT}/{SHADOW_RUN}/x/execution/send/broker-read-1.json"),
        False,
    ),
    (
        "none",
        "s3:GetObject",
        obj(f"runs/{DEPLOYMENT}/{SHADOW_RUN}/execution/recover/account.json"),
        False,
    ),
    # It writes nothing in shadow, nothing else in paper, and deletes nothing.
    ("none", "s3:PutObject", obj(keys.release_pin_key()), False),
    ("none", "s3:PutObject", paper(keys.blocked_record_key(DIGEST)), False),
    ("none", "s3:PutObject", paper(keys.deploy_record_key(DIGEST)), False),
    ("none", "s3:PutObject", paper(keys.sample_opened_key(PAPER_ACCOUNT, "chan-1")), False),
    ("none", "s3:PutObject", paper(keys.sample_ended_key(PAPER_ACCOUNT, "chan-1")), False),
    ("none", "s3:PutObject", paper(keys.kill_switch_key(PAPER_ACCOUNT)), False),
    ("none", "s3:DeleteObject", paper(keys.release_pin_key()), False),
    ("none", "s3:DeleteObject", paper(keys.promotion_record_key(DIGEST)), False),
    ("none", "iam:PassRole", "arn:aws:iam::000000000000:role/ithildin-paper-vm", False),
    ("none", "ssm:GetParameter", parameter("/ithildin/paper/broker/key"), False),
]


@pytest.mark.parametrize(("step", "action", "resource", "expected"), PROMOTION_ROWS)
def test_the_promotion_role_holds_each_read_and_write_beside_the_step_that_makes_it(
    step, action, resource, expected
) -> None:
    if expected:
        assert allowed("promotion", action, resource, folder=PAPER_POLICIES), step
    else:
        assert not allowed(
            "promotion", action, resource, even_if_conditional=True, folder=PAPER_POLICIES
        )


def test_every_grant_of_the_promotion_role_is_some_steps() -> None:
    # A resource no row's step reaches is a grant no step uses.
    granted = [
        (action, resource)
        for s in _policy("promotion", PAPER_POLICIES)
        if s["Effect"] == "Allow" and s["Sid"] != "ReportToThePromotionCheck"
        for action in _listed(s["Action"])
        for resource in _listed(s["Resource"])
    ]
    used = [(a, r) for step, a, r, expected in PROMOTION_ROWS if expected]
    for action, resource in granted:
        assert any(a == action and _matches([resource], r) for a, r in used), resource


def test_a_promotion_record_is_created_once_and_never_written_over() -> None:
    (refusal,) = [
        s
        for s in _policy("promotion", PAPER_POLICIES)
        if s["Sid"] == "RefuseRewritingAPromotionRecord"
    ]
    assert refusal == {
        "Sid": "RefuseRewritingAPromotionRecord",
        "Effect": "Deny",
        "Action": ["s3:PutObject"],
        "Resource": [paper("release/promotions/*")],
        "Condition": {"Null": {"s3:if-none-match": "true"}},
    }


def test_shadows_bucket_lets_the_promotion_role_read_exactly_what_its_policy_reads() -> None:
    # A read across accounts needs both grants, so the two lists are one.
    role = sorted(
        resource.removeprefix(f"{BUCKET}/")
        for s in _policy("promotion", PAPER_POLICIES)
        if s["Effect"] == "Allow" and "s3:GetObject" in _listed(s["Action"])
        for resource in _listed(s["Resource"])
        if resource.startswith(f"{BUCKET}/")
    )
    assert sorted(_list(INFRA / "bucket" / "main.tf", "promotion_reads")) == role


def test_the_apply_and_vm_change_roles_hold_no_grant_on_the_environments_bucket() -> None:
    for role, folder, name in (
        ("apply", POLICIES, SHADOW.name),
        ("apply", PAPER_POLICIES, PAPER.name),
        ("vm-change", PAPER_POLICIES, PAPER.name),
    ):
        bucket = f"arn:aws:s3:::ithildin-runtime-{name}"
        plan = f"{bucket}/{keys.plan_key(name, RUN)}"
        for action, resource in (("s3:ListBucket", bucket), ("s3:GetObject", plan)):
            assert not allowed(role, action, resource, even_if_conditional=True, folder=folder)


# -- The restart switch, #651


def _switch(environment: str, component: str) -> str:
    return f"arn:aws:ssm:{REGION_ACCOUNT}:parameter/ithildin/{environment}/restart/{component}"


def test_the_bootstrap_declares_a_restart_switch_for_each_container_the_release_runs() -> None:
    from ithildinruntime.runtime.units import MOST

    text = (MODULE / "restart.tf").read_text()
    found = re.search(r"restart_switches = \[([^\]]*)\]", text)
    assert found is not None
    assert re.findall(r'"([a-z]+)"', found[1]) == list(MOST)


def test_a_flip_changes_nothing_a_plan_reads() -> None:
    """The code declares each switch and never its position, so a flip is no drift.

    The parameter ignores its value and description, and nothing under infra/ reads
    either, through the resource or a data source, so no plan's result follows a flip.
    """
    text = (MODULE / "restart.tf").read_text()
    assert "ignore_changes = [value, insecure_value, description]" in text
    for path in (ROOT / "infra").rglob("*.tf"):
        if ".terraform" in path.parts or path == MODULE / "restart.tf":
            continue
        other = path.read_text()
        assert "aws_ssm_parameter.restart" not in other, path
        assert not re.search(r'data\s+"aws_ssm_parameter', other), path
        assert "/restart/" not in other or "read_restart_switches" not in other, path


@pytest.mark.parametrize(
    ("role", "folder", "environment"),
    [
        *((r, POLICIES, SHADOW.name) for r in EVERY_ROLE),
        *((r, PAPER_POLICIES, PAPER.name) for r in PAPER_REFUSING_ROLES),
    ],
)
@pytest.mark.parametrize("component", ["supervisor", "execution", "forwarder"])
def test_no_role_the_bootstrap_makes_flips_a_switch_and_two_read_them(
    role, folder, environment, component
) -> None:
    """Only the owner, and the operator outside live once #481 gives it a principal, flip one."""
    switch = _switch(environment, component)
    for action in (
        "ssm:PutParameter",
        "ssm:DeleteParameter",
        "ssm:DeleteParameters",
        "ssm:LabelParameterVersion",
        "ssm:UnlabelParameterVersion",
        "ssm:AddTagsToResource",
        "ssm:RemoveTagsFromResource",
        "ssm:GetParameterHistory",
    ):
        assert not allowed(role, action, switch, even_if_conditional=True, folder=folder), action
    # The host reads a container's switch at each start under the VM's role, and the
    # supervisor reads every one for its heartbeat. No other role reads one.
    reads = allowed(role, "ssm:GetParameters", switch, folder=folder)
    assert reads is (role in ("vm", "supervisor"))
    # The drift check compares each switch with the code that made it.
    one = allowed(role, "ssm:GetParameter", switch, folder=folder)
    assert one is (role == "drift")
    # Neither reads another environment's switch, nor any other parameter by this grant.
    other = PAPER.name if environment == SHADOW.name else SHADOW.name
    assert not allowed(role, "ssm:GetParameters", _switch(other, component), folder=folder)
