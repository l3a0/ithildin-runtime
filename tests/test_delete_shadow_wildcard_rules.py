"""The owner's deletion of shadow's wildcard rules, for #362, against moto's EventBridge.

scripts/delete_shadow_wildcard_rules.py runs once, by hand, as the shadow account's admin
role. These build a bus the way shadow's looked after #357: wildcard rules each beside a
suffix twin of the same source, event type, bucket and target. Moto cannot show that the
owner's role grants each call.
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from ithildinruntime.runtime.deployment import ENVIRONMENTS

ROOT = Path(__file__).resolve().parents[1]
ACCOUNT = "123456789012"


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "delete_shadow_wildcard_rules", ROOT / "scripts" / "delete_shadow_wildcard_rules.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


script = _script()


def _queue(reader: str) -> str:
    return f"arn:aws:sqs:us-east-1:{ACCOUNT}:ithildin-shadow-{reader}"


def _pattern(
    form: str,
    key: str,
    bucket: str = script.BUCKET,
    kind: str = "Object Created",
    more: list[dict[str, str]] | None = None,
    **detail: Any,
) -> str:
    return json.dumps(
        {
            "source": ["aws.s3"],
            "detail-type": [kind],
            "detail": {
                "bucket": {"name": [bucket]},
                "object": {"key": [{form: key}, *(more or [])]},
                **detail,
            },
        }
    )


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    with mock_aws():
        yield boto3.client("events", region_name="us-east-1")


def _rule(
    events: Any, name: str, pattern: str, reader: str, enabled: bool = True, **target: str
) -> None:
    events.put_rule(Name=name, EventPattern=pattern, State="ENABLED" if enabled else "DISABLED")
    events.put_targets(Rule=name, Targets=[{"Id": "reader", "Arn": _queue(reader), **target}])


def _pair(events: Any, reader: str, wildcard: str, ending: str, n: int) -> None:
    _rule(events, f"ithildin-shadow-{reader}-w{n:02d}", _pattern("wildcard", wildcard), reader)
    _rule(events, f"ithildin-shadow-{reader}-s{n:02d}", _pattern("suffix", ending), reader)


def _shadow(events: Any) -> None:
    """Three readers' pairs, as shadow's bus held them, and one of test's rules."""
    _pair(events, "alpha", "runs/shadow/*/data/result.json", "/data/result.json", 1)
    _pair(events, "data", "runs/shadow/*/stop.json", "/stop.json", 2)
    _pair(events, "execution", "accounts/*/switch.json", "/switch.json", 3)
    _rule(events, "ithildin-test-alpha-w99", _pattern("wildcard", "x/*/y.json", "other"), "alpha")


def _drop(events: Any, name: str) -> None:
    events.remove_targets(Rule=name, Ids=["reader"])
    events.delete_rule(Name=name)


def _names(events: Any) -> list[str]:
    pages = events.get_paginator("list_rules").paginate()
    return sorted(r["Name"] for page in pages for r in page["Rules"])


def _run(events: Any, *args: str) -> tuple[int, str]:
    out = io.StringIO()
    return script.main(list(args), client=events, out=out), out.getvalue()


def test_the_prefix_and_bucket_are_shadows() -> None:
    shadow = ENVIRONMENTS["shadow"]
    assert script.PREFIX == f"{shadow.queue_prefix}-"
    assert script.BUCKET == shadow.bucket
    assert script.REGION == shadow.region


def test_without_delete_it_pairs_each_rule_and_deletes_nothing(events: Any) -> None:
    _shadow(events)
    before = _names(events)
    code, out = _run(events)
    assert code == 0
    assert _names(events) == before
    assert "ithildin-shadow-alpha-w01 -> ithildin-shadow-alpha-s01" in out
    assert "ithildin-shadow-execution-w03 -> ithildin-shadow-execution-s03" in out
    assert "3 wildcard rules, each with a twin" in out
    assert "nothing deleted" in out
    # A rule outside shadow's prefix is never read.
    assert "ithildin-test" not in out
    # An ARN names the account, so none is printed.
    assert ACCOUNT not in out


def test_delete_removes_each_wildcard_rule_and_keeps_every_twin(events: Any) -> None:
    _shadow(events)
    code, out = _run(events, "--delete")
    assert code == 0, out
    assert "deleted 3 rules" in out
    assert "check passed" in out
    assert _names(events) == [
        "ithildin-shadow-alpha-s01",
        "ithildin-shadow-data-s02",
        "ithildin-shadow-execution-s03",
        "ithildin-test-alpha-w99",
    ]
    twin = events.list_targets_by_rule(Rule="ithildin-shadow-execution-s03")["Targets"]
    assert [t["Arn"] for t in twin] == [_queue("execution")]
    # A second run finds nothing to delete.
    assert _run(events, "--delete") == (0, "no wildcard rule is left on shadow's bus\n")


def test_delete_removes_the_targets_before_the_rule(events: Any) -> None:
    _shadow(events)
    calls: list[tuple[str, str]] = []

    class Spy:
        def __getattr__(self, name: str) -> Any:
            real = getattr(events, name)
            if name in ("remove_targets", "delete_rule"):

                def call(**kwargs: Any) -> Any:
                    calls.append((name, kwargs.get("Rule") or kwargs.get("Name")))
                    return real(**kwargs)

                return call
            return real

    assert script.main(["--delete"], client=Spy(), out=io.StringIO()) == 0
    assert calls[:2] == [
        ("remove_targets", "ithildin-shadow-alpha-w01"),
        ("delete_rule", "ithildin-shadow-alpha-w01"),
    ]
    assert len(calls) == 6


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (lambda e: _drop(e, "ithildin-shadow-data-s02"), "no enabled twin"),
        (
            lambda e: e.put_targets(
                Rule="ithildin-shadow-data-s02", Targets=[{"Id": "reader", "Arn": _queue("risk")}]
            ),
            "no enabled twin",
        ),
        (
            lambda e: _rule(
                e, "ithildin-shadow-data-s02", _pattern("suffix", "/stop.json"), "data", False
            ),
            "no enabled twin",
        ),
        (
            lambda e: _rule(
                e, "ithildin-shadow-risk-x", _pattern("suffix", "/a.json", "other"), "risk"
            ),
            "another bucket",
        ),
        (
            lambda e: _rule(e, "ithildin-shadow-risk-x", _pattern("wildcard", "a/b.json"), "risk"),
            "no ending after its last *",
        ),
        (
            lambda e: _rule(
                e,
                "ithildin-shadow-data-s02",
                _pattern("suffix", "/stop.json", kind="Object Deleted"),
                "data",
            ),
            "no enabled twin",
        ),
        (
            lambda e: _rule(
                e,
                "ithildin-shadow-execution-s03",
                _pattern("suffix", "/switch.json", object={"size": [{"numeric": [">", 1e9]}]}),
                "execution",
            ),
            "no enabled twin",
        ),
        (
            lambda e: _rule(
                e,
                "ithildin-shadow-execution-s03",
                _pattern("suffix", "/switch.json", reason=["PutObject"]),
                "execution",
            ),
            "no enabled twin",
        ),
        (
            lambda e: _rule(
                e,
                "ithildin-shadow-execution-w03",
                _pattern(
                    "wildcard", "accounts/*/switch.json", more=[{"wildcard": "runs/*/x.json"}]
                ),
                "execution",
            ),
            "other than one key entry",
        ),
        (
            lambda e: _rule(
                e,
                "ithildin-shadow-execution-s03",
                _pattern("suffix", "/switch.json"),
                "execution",
                Input="{}",
            ),
            "no enabled twin",
        ),
    ],
    ids=[
        "no-twin",
        "twin-to-another-queue",
        "twin-disabled",
        "another-bucket",
        "no-star",
        "twin-of-another-event-type",
        "twin-filtering-the-key-further",
        "twin-filtering-another-field",
        "two-key-entries",
        "twin-sending-another-body",
    ],
)
def test_it_refuses_and_deletes_nothing(events: Any, change: Any, why: str) -> None:
    _shadow(events)
    change(events)
    before = _names(events)
    code, out = _run(events, "--delete")
    assert code == 1
    assert out.startswith("refused, nothing deleted:")
    assert why in out
    assert _names(events) == before


def test_it_refuses_more_wildcard_rules_than_shadows_bus_held(events: Any) -> None:
    for n in range(script.MOST + 1):
        _pair(events, "alpha", f"runs/shadow/*/k{n}.json", f"/k{n}.json", n)
    code, out = _run(events, "--delete")
    assert (code, out) == (
        1,
        "refused, nothing deleted: the bus holds 31 wildcard rules, more than 30\n",
    )
    assert len(_names(events)) == 2 * (script.MOST + 1)


def test_it_pairs_as_many_wildcard_rules_as_shadows_bus_held(events: Any) -> None:
    for n in range(script.MOST):
        _pair(events, "alpha", f"runs/shadow/*/k{n}.json", f"/k{n}.json", n)
    code, out = _run(events)
    assert code == 0
    assert "30 wildcard rules, each with a twin" in out


def test_a_run_stopped_after_removing_a_target_is_run_again(events: Any) -> None:
    _shadow(events)
    events.remove_targets(Rule="ithildin-shadow-alpha-w01", Ids=["reader"])
    code, out = _run(events, "--delete")
    assert code == 0, out
    assert "ithildin-shadow-alpha-w01 -> ithildin-shadow-alpha-s01 (to no target)" in out
    assert "deleted 3 rules" in out


def test_a_target_less_rule_still_needs_a_twin_of_its_own_reader(events: Any) -> None:
    _shadow(events)
    events.remove_targets(Rule="ithildin-shadow-alpha-w01", Ids=["reader"])
    _drop(events, "ithildin-shadow-alpha-s01")
    code, out = _run(events, "--delete")
    assert code == 1
    assert "ithildin-shadow-alpha-w01 has no enabled twin" in out


def test_a_rule_that_matches_no_key_is_left_alone(events: Any) -> None:
    _shadow(events)
    alarm = {"source": ["aws.cloudwatch"], "detail-type": ["CloudWatch Alarm State Change"]}
    events.put_rule(Name="ithildin-shadow-session-ready-shadow", EventPattern=json.dumps(alarm))
    code, out = _run(events, "--delete")
    assert code == 0, out
    assert "ithildin-shadow-session-ready-shadow" in _names(events)


def test_a_refused_call_prints_its_code_and_no_account(events: Any) -> None:
    _shadow(events)

    class Refusing:
        def __getattr__(self, name: str) -> Any:
            if name == "remove_targets":

                def call(**kwargs: Any) -> Any:
                    error = {
                        "Code": "AccessDeniedException",
                        "Message": f"arn:aws:sts::{ACCOUNT}:assumed-role/x is not allowed",
                    }
                    raise ClientError({"Error": error}, "RemoveTargets")

                return call
            return getattr(events, name)

    out = io.StringIO()
    assert script.main(["--delete"], client=Refusing(), out=out) == 1
    assert "stopped: AWS answered RemoveTargets with AccessDeniedException" in out.getvalue()
    assert ACCOUNT not in out.getvalue()


@pytest.mark.parametrize("fault", ["skip-a-delete", "retarget-a-twin"])
def test_the_check_after_deleting_fails_when_the_bus_is_not_as_it_should_be(
    events: Any, fault: str
) -> None:
    _shadow(events)

    class Faulty:
        def __getattr__(self, name: str) -> Any:
            real = getattr(events, name)
            if name != "delete_rule":
                return real

            def call(**kwargs: Any) -> Any:
                if fault == "skip-a-delete" and kwargs["Name"].endswith("w02"):
                    return {}
                if fault == "retarget-a-twin":
                    events.put_targets(
                        Rule="ithildin-shadow-data-s02",
                        Targets=[{"Id": "reader", "Arn": _queue("risk")}],
                    )
                return real(**kwargs)

            return call

    out = io.StringIO()
    assert script.main(["--delete"], client=Faulty(), out=out) == 1
    assert "check failed" in out.getvalue()
