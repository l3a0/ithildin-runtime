"""Shadow's bootstrap agrees with the release's table, and each role does what Rule 5 asks.

`infra/shadow/bootstrap/tests/bootstrap.tftest.hcl` pins each role's whole policy to a file
under `tests/policies/`, which were rendered from the code, so a policy and its file agree
by construction. These tests judge the files from the other side: a small evaluator of
IAM's allow and deny reads each file and answers whether a role may make one call on one
key, which `core/keys.py` builds, so a grant too narrow for a call the code makes, or wide
enough for one Rule 5 refuses, fails here. The evaluator shares nothing with `roles.tf`.

It reads only what these policies use: an action or resource with `*` and `?`, a
`NotResource`, and Allow and Deny. IAM decides a condition on the request, so a statement
with one is read the way that is safe for each row: a conditional Deny refuses nothing,
since a refusal a row relies on must hold whatever the request carries, and a
conditional Allow grants the call when a row asks whether it is refused, since some
request may meet it, and does not when a row asks whether it is allowed. Square brackets
are plain text in IAM, so they are matched as written.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from ithildinruntime.adapters.ready import NAMESPACE
from ithildinruntime.core import Mode, keys
from ithildinruntime.runtime.deployment import ENVIRONMENTS, WORKERS

SHADOW = ENVIRONMENTS["shadow"]
ACCOUNT = SHADOW.deployment.account
DEPLOYMENT = SHADOW.deployment.name
INFRA = Path(__file__).parents[1] / "infra" / "shadow"
POLICIES = INFRA / "bootstrap" / "tests" / "policies"
BUCKET = f"arn:aws:s3:::{SHADOW.bucket}"
REGION_ACCOUNT = "us-east-1:000000000000"

RUN = keys.run_part(Mode.SHADOW, date(2026, 12, 2), date(2026, 12, 2))
AT = datetime(2026, 12, 2, 20, 40, tzinfo=UTC)
SHA = "a" * 64
INSTANCE = f"arn:aws:ec2:{REGION_ACCOUNT}:instance/i-1"


def _policy(role: str) -> list[dict]:
    return json.loads((POLICIES / f"{role}.json").read_text())["Statement"]


def _listed(value: str | list[str]) -> list[str]:
    return [value] if isinstance(value, str) else value


def _pattern(pattern: str, *, ignore_case: bool) -> re.Pattern[str]:
    # IAM's wildcards are `*` and `?` alone, so every other character is matched as written.
    text = "".join({"*": ".*", "?": "."}.get(c, re.escape(c)) for c in pattern)
    return re.compile(text, re.IGNORECASE | re.DOTALL if ignore_case else re.DOTALL)


def _matches(patterns: list[str], value: str, *, ignore_case: bool = False) -> bool:
    return any(_pattern(p, ignore_case=ignore_case).fullmatch(value) for p in patterns)


def _covers(statement: dict, action: str, resource: str) -> bool:
    if not _matches(_listed(statement["Action"]), action, ignore_case=True):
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


def allowed(role: str, action: str, resource: str, *, even_if_conditional: bool = False) -> bool:
    """IAM's answer for `role`'s own policy alone: an explicit deny wins, then any allow.

    `even_if_conditional` counts an Allow that carries a condition, which a row expecting
    a refusal asks for, since some request may meet the condition.
    """
    statements = _policy(role)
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


def stage(stage_name: str, name: str = "result") -> str:
    if name == "result":
        return obj(keys.result_key(DEPLOYMENT, RUN, AT, stage_name))
    return obj(keys.output_key(DEPLOYMENT, RUN, AT, stage_name, name))


PROCESSES = ("supervisor", *WORKERS)
EVERY_ROLE = ("apply", "deploy", "vm", *PROCESSES)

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
        for key in (
            stage(captured, "account"),
            obj(keys.attempt_key(DEPLOYMENT, RUN, AT, captured, "account", 2)),
        )
    ],
    # Monitoring's pages are its own.
    ("monitoring", "s3:PutObject", obj(keys.page_claim_key(DEPLOYMENT, RUN, "late")), True),
    ("supervisor", "s3:GetObject", obj(keys.page_claim_key(DEPLOYMENT, RUN, "late")), False),
    ("monitoring", "s3:PutObject", obj(keys.load_claim_key("decisions", "near")), True),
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
    ("monitoring", "s3:GetObject", obj(keys.journal_entry_key("paper1", 7)), False),
    *[
        (role, "s3:GetObject", obj(keys.journal_entry_key(ACCOUNT, 7)), False)
        for role in ("data", "alpha", "cost", "risk", "portfolio")
    ],
    # The account's lease is execution's, and the plans' leases nobody's here.
    ("execution", "s3:PutObject", obj(keys.account_lease_key(ACCOUNT)), True),
    ("execution", "s3:PutObject", obj(keys.plan_lease_key(DEPLOYMENT, RUN)), False),
    # Controls: execution creates a fired loss stop, and no runtime role pulls the switch.
    ("execution", "s3:PutObject", obj(keys.loss_stop_key(ACCOUNT)), True),
    *[(role, "s3:PutObject", obj(keys.kill_switch_key(ACCOUNT)), False) for role in PROCESSES],
    ("execution", "s3:GetObject", obj(keys.kill_switch_key(ACCOUNT)), True),
    ("execution", "s3:GetObject", obj(keys.off_switch_key(ACCOUNT, "chan_bollinger")), True),
    # The hard caps and the releases: read by every reader of the release test, written by none.
    *[
        (role, "s3:GetObject", obj(key), True)
        for role in ("execution", "supervisor")
        for key in (keys.caps_key(ACCOUNT), keys.release_key(ACCOUNT, SHA))
    ],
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
    ("vm", "s3:GetObject", obj(keys.release_pin_key()), True),
    ("vm", "s3:GetObject", obj(keys.plan_key(DEPLOYMENT, RUN)), True),
    ("vm", "s3:GetObject", obj(keys.journal_entry_key(ACCOUNT, 7)), False),
    # Nothing deletes a blob in shadow's bucket.
    *[
        (role, "s3:DeleteObject", obj(keys.journal_entry_key(ACCOUNT, 7)), False)
        for role in EVERY_ROLE
    ],
    # Each worker receives from its own queue alone.
    *[(w, "sqs:ReceiveMessage", queue(w), True) for w in WORKERS],
    (
        "alpha",
        "sqs:ReceiveMessage",
        queue("risk"),
        False,
    ),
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
    monkeypatch.setattr(sys.modules[__name__], "_policy", lambda role: statements)
    # A conditional Allow grants the call only to a row that asks whether it is refused.
    assert not allowed("r", "s3:GetObject", "a[b]x")
    assert allowed("r", "s3:GetObject", "a[b]x", even_if_conditional=True)
    # A conditional Deny refuses nothing, and brackets are plain text.
    assert allowed("r", "s3:PutObject", "a[b]x")
    assert not allowed("r", "s3:PutObject", "ab", even_if_conditional=True)


@pytest.mark.parametrize(("role", "action", "resource", "expected"), ROWS)
def test_each_role_may_make_only_the_calls_rule_5_gives_it(role, action, resource, expected):
    if expected:
        assert allowed(role, action, resource)
    else:
        assert not allowed(role, action, resource, even_if_conditional=True)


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


@pytest.mark.parametrize("role", EVERY_ROLE)
@pytest.mark.parametrize("action", REMOTE)
def test_every_role_refuses_every_way_into_the_vm(role, action):
    refused = [
        s
        for s in _policy(role)
        if _refuses(s, action, f"arn:aws:ec2:{REGION_ACCOUNT}:instance/i-1")
    ]
    assert refused, f"{role} carries no refusal of {action}"


def test_the_policy_files_are_every_role_the_bootstrap_makes() -> None:
    assert sorted(p.stem for p in POLICIES.glob("*.json")) == sorted(EVERY_ROLE)


# The names the bootstrap and the bucket repeat from the release's table.


def _local(path: Path, name: str) -> str:
    found = re.findall(rf'^\s*{name}\s*=\s*"([^"]*)"\s*$', path.read_text(), re.MULTILINE)
    assert len(found) == 1, f"{path.name} sets {name} {len(found)} times, not once"
    return found[0]


def _list(path: Path, name: str) -> list[str]:
    found = re.findall(rf"^\s*{name}\s*=\s*\[([^\]]*)\]", path.read_text(), re.MULTILINE)
    assert len(found) == 1, f"{path.name} sets {name} {len(found)} times, not once"
    return re.findall(r'"([^"]+)"', found[0])


def test_the_bootstrap_names_what_the_release_names() -> None:
    main = INFRA / "bootstrap" / "main.tf"
    roles = INFRA / "bootstrap" / "roles.tf"
    assert _local(main, "bucket_name") == SHADOW.bucket
    assert _local(main, "deployment") == SHADOW.deployment.name
    assert _local(main, "queue_prefix") == SHADOW.queue_prefix
    assert _local(roles, "account") == SHADOW.deployment.account
    assert sorted(_list(roles, "components")) == sorted(PROCESSES)


def test_the_bucket_names_what_the_release_names() -> None:
    main = INFRA / "bucket" / "main.tf"
    assert _local(main, "name") == SHADOW.bucket
    found = re.findall(r"for c in \[([^\]]*)\]", main.read_text())
    assert len(found) == 1
    assert sorted(re.findall(r'"([^"]+)"', found[0])) == sorted(PROCESSES)


def test_the_session_ready_grants_name_the_namespace_the_supervisor_writes() -> None:
    supervisor = [s for s in _policy("supervisor") if s["Sid"] == "ReportSessionReady"]
    assert [s["Condition"]["StringEquals"]["cloudwatch:namespace"] for s in supervisor] == [
        NAMESPACE
    ]
    roles = (INFRA / "bootstrap" / "roles.tf").read_text()
    assert roles.count(f'"cloudwatch:namespace" = "{NAMESPACE}"') == 2


def test_each_role_holds_one_inline_policy_and_no_attached_one() -> None:
    # The plan-mode pins compare each named policy with its file, and cannot see a policy
    # resource they do not name, so a second inline policy or an attached managed policy
    # is refused here, where the configuration is read as text.
    text = "\n".join(p.read_text() for p in sorted((INFRA / "bootstrap").glob("*.tf")))
    resources = re.findall(r'^resource\s+"(aws_iam_[a-z_]+)"\s+"([a-z_]+)"', text, re.MULTILINE)
    policies = sorted(name for kind, name in resources if kind == "aws_iam_role_policy")
    assert policies == ["apply", "deploy", "process", "vm"]
    attached = {"aws_iam_role_policy_attachment", "aws_iam_policy_attachment"}
    assert not [r for r in resources if r[0] in attached]
    assert ("aws_iam_role_policies_exclusive", "each") in resources
    assert ("aws_iam_role_policy_attachments_exclusive", "each") in resources
