"""The supervisor's read of every restart switch, runtime/restart_switches.py, for #651."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from ithildinruntime.runtime import restart_switches
from ithildinruntime.runtime.restart_switches import (
    COMPONENTS,
    folder_switches,
    parameter_switches,
    switch_name,
)
from ithildinruntime.runtime.units import MOST

ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("ithildin_host", ROOT / "host" / "ithildin_host.py")
assert _SPEC is not None and _SPEC.loader is not None
host = importlib.util.module_from_spec(_SPEC)
sys.modules["ithildin_host"] = host
_SPEC.loader.exec_module(host)


def test_every_container_has_a_switch_and_one_call_reads_them_all() -> None:
    assert list(COMPONENTS) == list(MOST)
    # GetParameters takes at most ten names, and the supervisor makes one call.
    assert len(COMPONENTS) <= 10


def test_the_supervisor_and_the_host_name_and_read_each_switch_alike() -> None:
    for component in COMPONENTS:
        assert switch_name("paper", component) == host.switch_name("paper", component)
    for value in ("on", "off", " on\n", "On", "", "of"):
        assert restart_switches.position(value) == host.switch_position(value)


def test_one_machine_reads_each_switch_from_its_file(tmp_path: Path) -> None:
    folder = tmp_path / "restart"
    folder.mkdir()
    (folder / "execution").write_text("off\n")
    (folder / "data").write_text("maybe")
    (folder / "risk").write_bytes(b"\xff")
    for component in ("supervisor", "alpha", "cost", "portfolio", "monitoring"):
        (folder / component).write_text("on")
    assert folder_switches(tmp_path)() == {
        "supervisor": "on",
        "data": "unread",
        "alpha": "on",
        "cost": "on",
        "risk": "unread",
        "portfolio": "on",
        "execution": "off",
        "monitoring": "on",
        "forwarder": "absent",
    }


class Ssm:
    def __init__(self, answer: dict) -> None:
        self.answer = answer
        self.calls: list[dict] = []

    def get_parameters(self, **given):
        self.calls.append(given)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def test_aws_reads_every_switch_by_name_in_one_call() -> None:
    names = [f"/ithildin/paper/restart/{c}" for c in COMPONENTS]
    ssm = Ssm(
        {
            "Parameters": [
                {"Name": names[0], "Value": "on"},
                {"Name": names[6], "Value": "off"},
                {"Name": names[1], "Value": "sideways"},
                {"Name": "/ithildin/paper/restart/other", "Value": "on"},
            ],
            "InvalidParameters": [names[2]],
        }
    )
    found = parameter_switches(ssm, "paper")()
    assert ssm.calls == [{"Names": names}]
    assert found["supervisor"] == "on"
    assert found["execution"] == "off"
    assert found["data"] == "unread"
    assert found["alpha"] == "absent"
    # A name the answer leaves out entirely reads as unread, never as on.
    assert found["forwarder"] == "unread"
    assert list(found) == list(COMPONENTS)


def test_a_read_that_fails_as_a_whole_raises() -> None:
    with pytest.raises(restart_switches.SwitchReadError, match="^RuntimeError$"):
        parameter_switches(Ssm(RuntimeError("refused")), "paper")()


def test_a_refused_read_names_its_code_and_never_the_account_or_role() -> None:
    """A refusal's message names the caller's ARN, so only the code leaves the read."""
    from botocore.exceptions import ClientError

    class Refusing:
        def get_parameters(self, Names: list[str]) -> dict:  # noqa: N803 - boto3's keyword
            raise ClientError(
                {
                    "Error": {
                        "Code": "AccessDeniedException",
                        "Message": "User: arn:aws:sts::918273645501:assumed-role/zqxRole/i-0abc "
                        "is not authorized",
                    }
                },
                "GetParameters",
            )

    with pytest.raises(restart_switches.SwitchReadError) as raised:
        parameter_switches(Refusing(), "paper")()
    assert str(raised.value) == "AccessDeniedException"


def test_a_switch_file_that_cannot_be_read_reads_unread_and_the_others_still_read(
    tmp_path: Path,
) -> None:
    (tmp_path / "restart").mkdir()
    (tmp_path / "restart" / "execution").mkdir()
    (tmp_path / "restart" / "data").write_text("on\n")
    read = folder_switches(tmp_path)()
    assert (read["execution"], read["data"], read["alpha"]) == ("unread", "on", "absent")
