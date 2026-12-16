"""`ithildin restart off` and `ithildin restart on`, runtime/ithildin/restarts.py, for #651."""

from __future__ import annotations

import io
import json

import pytest
from botocore.exceptions import ClientError

from ithildinruntime.core import account
from ithildinruntime.runtime import ithildin
from ithildinruntime.runtime.ithildin import restarts
from ithildinruntime.runtime.units import MOST

PAPER = account("paper1")
NAME = "/ithildin/paper/restart/risk"


def Error(code: str) -> ClientError:  # noqa: N802 - it stands in for an error class
    """botocore's own error, whose message names the account."""
    return ClientError({"Error": {"Code": code, "Message": "names 123456789012"}}, "PutParameter")


class Ssm:
    """Parameter Store's answers, recording each call."""

    def __init__(self, held: bool = True, put_error: str | None = None) -> None:
        self.held = held
        self.put_error = put_error
        self.calls: list[tuple[str, dict]] = []

    def get_parameter(self, **given):
        self.calls.append(("get", given))
        if not self.held:
            raise Error("ParameterNotFound")
        return {"Parameter": {"Name": given["Name"], "Value": "on"}}

    def put_parameter(self, **given):
        self.calls.append(("put", given))
        if self.put_error:
            raise Error(self.put_error)
        return {"Version": 2}


def run(argv: list[str], ssm: Ssm) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = ithildin.main(argv, parameters=lambda place: ssm, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_the_tool_names_every_container_with_a_switch() -> None:
    assert restarts.COMPONENTS == tuple(MOST)


def test_its_session_reads_and_writes_only_the_environments_switches() -> None:
    statements = json.loads(restarts.policy(PAPER))["Statement"]
    named = ["arn:aws:ssm:us-east-1:*:parameter/ithildin/paper/restart/*"]
    actions = ["ssm:GetParameter", "ssm:PutParameter"]
    assert statements == [
        {"Effect": "Allow", "Action": actions, "Resource": named},
        {"Effect": "Deny", "NotAction": actions, "Resource": "*"},
        {"Effect": "Deny", "Action": actions, "NotResource": named},
    ]


def test_off_writes_off_with_its_reason_and_says_what_a_crash_does() -> None:
    ssm = Ssm()
    code, out, err = run(
        ["restart", "off", "--account", "paper1", "--component", "risk", "--reason", "incident"],
        ssm,
    )
    assert (code, err) == (ithildin.DONE, "")
    assert ssm.calls == [
        ("get", {"Name": NAME}),
        (
            "put",
            {
                "Name": NAME,
                "Value": "off",
                "Type": "String",
                "Overwrite": True,
                "Description": "off: incident",
            },
        ),
    ]
    assert "the restart switch of risk is off. A crash of it now takes no restart" in out


def test_off_takes_a_default_reason_so_a_stop_never_waits_on_one() -> None:
    ssm = Ssm()
    code, _, _ = run(["restart", "off", "--account", "paper1", "--component", "execution"], ssm)
    assert code == ithildin.DONE
    assert ssm.calls[-1][1]["Description"].startswith("off: ")


def test_on_needs_a_reason_and_its_record_says_it_restarts_nothing_naming_the_component() -> None:
    ssm = Ssm()
    code, _, err = run(["restart", "on", "--account", "paper1", "--component", "risk"], ssm)
    assert code == ithildin.USAGE and ssm.calls == []
    code, out, _ = run(
        ["restart", "on", "--account", "paper1", "--component", "risk", "--reason", "fixed"], ssm
    )
    assert code == ithildin.DONE
    put = ssm.calls[-1][1]
    assert put["Value"] == "on"
    waits = (
        "Turning it on restarts nothing: a unit of risk that stayed down while it was off waits "
        "for the next session's start or the owner's restart by hand on the VM"
    )
    assert put["Description"] == f"on: fixed. {waits}"
    assert waits in out


def test_an_absent_switch_is_refused_and_never_created() -> None:
    ssm = Ssm(held=False)
    code, _, err = run(["restart", "off", "--account", "paper1", "--component", "risk"], ssm)
    assert code == ithildin.REFUSED
    assert [call for call, _ in ssm.calls] == ["get"]
    assert "is absent" in err and "apply" in err


@pytest.mark.parametrize(
    ("error", "expected", "said"),
    [
        ("AccessDeniedException", ithildin.REFUSED, "AccessDeniedException"),
        ("ParameterMaxVersionLimitExceeded", ithildin.REFUSED, "move the label to a newer version"),
        ("ThrottlingException", ithildin.UNREACHABLE, "ThrottlingException"),
    ],
)
def test_a_write_the_store_refuses_says_its_code_and_never_the_account(error, expected, said):
    code, _, err = run(
        ["restart", "off", "--account", "paper1", "--component", "risk"], Ssm(put_error=error)
    )
    assert code == expected
    assert said in err
    assert "123456789012" not in err


def test_a_component_with_no_switch_is_refused_by_the_parser() -> None:
    code, _, _ = run(["restart", "off", "--account", "paper1", "--component", "capture"], Ssm())
    assert code == ithildin.USAGE


def test_no_account_the_tool_names_is_live() -> None:
    """The tool reaches no live account, so the live switch stays the owner's own call."""
    from ithildinruntime.core import ACCOUNTS, Mode

    assert all(place.mode is not Mode.LIVE for place in ACCOUNTS.values())


@pytest.mark.parametrize("extra", [0, 1, 2, 400])
def test_a_description_past_parameter_stores_limit_is_cut_to_it(extra: int) -> None:
    """Parameter Store refuses a description past 1,024 characters, so the write cuts to it."""
    reason = "x" * (1024 - len("off: ") + extra)
    ssm = Ssm()
    code, _, _ = run(
        ["restart", "off", "--account", "paper1", "--component", "monitoring", "--reason", reason],
        ssm,
    )
    assert code == ithildin.DONE
    said = ssm.calls[-1][1]["Description"]
    assert len(said) <= 1024
    assert said == f"off: {reason}" if extra == 0 else said.endswith("…") and len(said) == 1024
