"""The AWS clients read the named credential file and nothing else, and read it again.

Every key here is made up, and no call leaves the machine: a credential is read
from botocore's session, which asks no service for it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import botocore.exceptions
import pytest

from ithildinruntime.adapters import AwsClients, CredentialFileError
from ithildinruntime.core import AT_ONCE

FILE_KEY, ENV_KEY, NEW_KEY = "AKIAFILEFAKE0000000", "AKIAENVFAKE00000000", "AKIANEWFAKE00000000"


def _file(path: Path, key: str, token: str = "") -> Path:
    more = f"aws_session_token = {token}\n" if token else ""
    path.write_text(f"[default]\naws_access_key_id = {key}\naws_secret_access_key = s\n{more}")
    return path


@pytest.fixture
def no_metadata(monkeypatch) -> None:
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


def test_the_named_file_wins_over_a_key_in_the_environment(
    tmp_path: Path, monkeypatch, no_metadata
) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", ENV_KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "e")
    clients = AwsClients("us-east-1", _file(tmp_path / "c", FILE_KEY, "t0k"))
    found = clients._session.get_credentials()
    assert clients.method() == "ithildin-credential-file"
    frozen = found.get_frozen_credentials()
    assert (frozen.access_key, frozen.token) == (FILE_KEY, "t0k")


def test_a_replaced_file_is_read_again(tmp_path: Path, no_metadata) -> None:
    path = _file(tmp_path / "c", FILE_KEY)
    found = AwsClients("us-east-1", path)._session.get_credentials()
    assert found.get_frozen_credentials().access_key == FILE_KEY
    _file(path, NEW_KEY)
    # Its expiry is what botocore reads to refresh, so it is brought to now.
    found._expiry_time = datetime.now(UTC)
    assert found.get_frozen_credentials().access_key == NEW_KEY


@pytest.mark.parametrize(
    "text", [None, "", "[other]\naws_access_key_id = k\n", "[default]\naws_access_key_id = k\n"]
)
def test_a_file_that_holds_no_credential_refuses_the_start(
    tmp_path: Path, monkeypatch, no_metadata, text: str | None
) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", ENV_KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "e")
    path = tmp_path / "c"
    if text is not None:
        path.write_text(text)
    with pytest.raises(CredentialFileError):
        AwsClients("us-east-1", path)


def test_no_file_reads_the_default_chain(monkeypatch, no_metadata) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", ENV_KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "e")
    assert AwsClients("us-east-1").method() == "env"


def test_the_credential_is_read_again_twenty_minutes_ahead(tmp_path: Path) -> None:
    from datetime import timedelta

    from ithildinruntime.adapters.clients import read_credential_file

    before = datetime.now(UTC)
    read = read_credential_file(_file(tmp_path / "c", FILE_KEY))
    expiry = datetime.fromisoformat(read["expiry_time"])
    # botocore refreshes fifteen minutes before an expiry, so five minutes after the read.
    assert before + timedelta(minutes=20) <= expiry <= datetime.now(UTC) + timedelta(minutes=20)


@pytest.mark.parametrize(
    "text",
    [
        "aws_secret_access_key = SECRETVALUE\n",
        "[default]\nSECRETVALUE\n",
    ],
)
def test_a_file_that_does_not_parse_names_none_of_its_text(
    tmp_path: Path, no_metadata, text: str
) -> None:
    path = tmp_path / "c"
    path.write_text(text)
    with pytest.raises(CredentialFileError) as refused:
        AwsClients("us-east-1", path)
    assert "SECRETVALUE" not in str(refused.value)


def test_a_bad_file_swapped_in_mid_run_raises_and_falls_back_to_nothing(
    tmp_path: Path, monkeypatch, no_metadata
) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", ENV_KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "e")
    path = _file(tmp_path / "c", FILE_KEY)
    found = AwsClients("us-east-1", path)._session.get_credentials()
    path.write_text("[default]\n")
    found._expiry_time = datetime.now(UTC)
    with pytest.raises(CredentialFileError):
        found.get_frozen_credentials()


def test_a_file_that_is_not_utf_8_refuses_the_start(tmp_path: Path, no_metadata) -> None:
    path = tmp_path / "c"
    path.write_bytes(b"[default]\naws_access_key_id = k\naws_secret_access_key = \xff\xfe\n")
    with pytest.raises(CredentialFileError, match="UnicodeDecodeError"):
        AwsClients("us-east-1", path)


def test_a_percent_sign_in_a_value_is_read_back_as_written(tmp_path: Path, no_metadata) -> None:
    path = tmp_path / "c"
    path.write_text("[default]\naws_access_key_id = %KEY\naws_secret_access_key = %(SECRET\n")
    frozen = AwsClients("us-east-1", path)._session.get_credentials().get_frozen_credentials()
    assert (frozen.access_key, frozen.secret_key) == ("%KEY", "%(SECRET")


def test_the_client_that_runs_a_script_on_the_vm_sends_once() -> None:
    groups, ssm = AwsClients("us-east-1").host()
    assert groups.meta.service_model.service_name == "autoscaling"
    # A script sent again after a lost answer would run twice.
    assert ssm.meta.service_model.service_name == "ssm"
    assert ssm.meta.config.retries["total_max_attempts"] == 1


def test_the_session_ready_report_waits_briefly_and_sends_once() -> None:
    from datetime import timedelta

    from ithildinruntime.adapters.clients import REPORT_CONNECT, REPORT_READ
    from ithildinruntime.runtime.supervisor import READY_EVERY
    from ithildinruntime.runtime.supervisor.deadline import CANCEL_LIMIT

    config = AwsClients("us-east-1").cloudwatch().meta.config
    assert (config.connect_timeout, config.read_timeout) == (REPORT_CONNECT, REPORT_READ) == (2, 5)
    assert config.retries["total_max_attempts"] == 1
    # A report that hangs to both limits still leaves the tick far inside an unsettled
    # cancel's two minutes, and inside the minute between reports.
    assert REPORT_CONNECT + REPORT_READ < READY_EVERY < CANCEL_LIMIT / timedelta(seconds=1)


class _Parameters:
    """An SSM client that answers `get_parameter` as it is told, and records each call."""

    def __init__(self, answer: object) -> None:
        self.answer = answer
        self.calls: list[dict] = []

    def get_parameter(self, **asked: object) -> object:
        self.calls.append(asked)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def test_a_secret_is_read_decrypted_at_each_call() -> None:
    from ithildinruntime.adapters import SecretParameter

    client = _Parameters({"Parameter": {"Value": "the-test-secret-value"}})
    reader = SecretParameter(client, "/ithildin/paper/broker/key")
    assert reader.read() == "the-test-secret-value" and reader.read() == "the-test-secret-value"
    assert client.calls == [{"Name": "/ithildin/paper/broker/key", "WithDecryption": True}] * 2


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        (
            botocore.exceptions.ClientError(
                {"Error": {"Code": "AccessDeniedException", "Message": "the-test-secret-value"}},
                "GetParameter",
            ),
            "AccessDeniedException",
        ),
        (
            botocore.exceptions.ClientError(
                {"Error": {"Code": "the-test-secret-value with spaces"}}, "GetParameter"
            ),
            "Unnamed",
        ),
        (botocore.exceptions.ClientError({}, "GetParameter"), "Unnamed"),
        (
            botocore.exceptions.EndpointConnectionError(endpoint_url="https://x"),
            "EndpointConnectionError",
        ),
        ({}, "NoValue"),
        ({"Parameter": None}, "NoValue"),
        ({"Parameter": {"Value": ""}}, "NoValue"),
        ({"Parameter": {"Value": 7}}, "NoValue"),
    ],
)
def test_a_secret_that_cannot_be_read_names_its_code_alone(answer: object, code: str) -> None:
    from ithildinruntime.adapters import KeyUnreadable, SecretParameter

    with pytest.raises(KeyUnreadable) as refused:
        SecretParameter(_Parameters(answer), "/ithildin/paper/broker/key").read()
    assert refused.value.code == code and str(refused.value).endswith(code)
    assert "the-test-secret-value" not in str(refused.value)
    assert refused.value.__cause__ is None
    assert refused.value.__context__ is None or refused.value.__suppress_context__


def test_the_drills_iam_client_retries_a_throttled_call_adaptively(no_metadata) -> None:
    from ithildinruntime.adapters.clients import IAM_ATTEMPTS

    retries = AwsClients("us-east-1").iam()._client.meta.config.retries
    assert (
        retries
        == {"mode": "adaptive", "total_max_attempts": IAM_ATTEMPTS}
        == {
            "mode": "adaptive",
            "total_max_attempts": 10,
        }
    )


class _Events:
    """A session whose events client answers `describe_api_destination` as it is told."""

    def __init__(self, answer: object) -> None:
        self.answer = answer
        self.names: list[str] = []

    def client(self, service: str, config=None):
        assert service == "events"
        return self

    def describe_api_destination(self, Name: str):
        self.names.append(Name)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def test_the_destination_is_named_by_its_arn() -> None:
    from ithildinruntime.adapters.clients import AwsClients as Clients

    arn = "arn:aws:events:us-east-1:111122223333:api-destination/ithildin-shadow-push/id"
    session = _Events({"ApiDestinationArn": arn})
    assert Clients._of(session).destination("ithildin-shadow-push") == arn
    assert session.names == ["ithildin-shadow-push"]


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        (
            botocore.exceptions.ClientError(
                {"Error": {"Code": "ResourceNotFoundException", "Message": "111122223333"}},
                "DescribeApiDestination",
            ),
            "ResourceNotFoundException",
        ),
        ({}, "KeyError"),
        (None, "TypeError"),
    ],
)
def test_a_destination_that_cannot_be_described_names_the_code_alone(answer, code) -> None:
    from ithildinruntime.adapters import DestinationUnread
    from ithildinruntime.adapters.clients import AwsClients as Clients

    with pytest.raises(DestinationUnread) as raised:
        Clients._of(_Events(answer)).destination("ithildin-shadow-push")
    assert str(raised.value) == code


def test_the_s3_client_sends_once_and_has_a_connection_for_each_read_under_way(no_metadata) -> None:
    config = AwsClients("us-east-1").s3().meta.config
    assert config.retries["total_max_attempts"] == 1
    # Two cold reads at once, the journal's and the simulated account's, beside botocore's ten.
    assert config.max_pool_connections == 10 + 2 * AT_ONCE
