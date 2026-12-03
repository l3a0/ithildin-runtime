"""The AWS clients the entry points hand the S3 store, marketlake's bucket, SQS and CloudWatch.

boto3 is imported here and nowhere else, as the import rule says. Each client is
built the way the adapter that takes it refuses otherwise.

1. **S3 sends each call once.** `S3Store` refuses a client that retries on its
   own, because `core.Storage` retries every read and write under its own
   deadline.
2. **SQS reads a little past its long poll.** `SqsQueue` refuses a client whose
   read timeout is not a little over the twenty-second wait.
3. **The credential comes from the named file and nowhere else.** The VM's
   provisioning step writes a short-lived credential to a file in
   memory-backed storage that only the worker's user can read, as
   07-deployment.md's `### Rule 3: the broker key lives in a secret store`
   says, and replaces it before it expires. So the file is the one source the
   clients read: an access key in the process's environment, a profile on disk
   or the machine's own role can never stand in for it. It is read again every
   `REREAD` so a replaced credential is used, and a file that cannot be read
   refuses the start with `CredentialFileError`.
4. **No file named reads the default chain.** Every command a VM runs names
   one, because `runtime/settings.py` requires it, so the default chain serves
   only tests and what a person runs on a laptop, such as
   `runtime.save_answer`, which copies a saved answer under the owner's own
   login.

The file holds AWS's shared-credentials form under `[default]`:
`aws_access_key_id`, `aws_secret_access_key` and, for a short-lived role,
`aws_session_token`.
"""

from __future__ import annotations

import configparser
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import boto3
import botocore.session
from botocore.config import Config
from botocore.credentials import CredentialProvider, CredentialResolver, RefreshableCredentials
from botocore.exceptions import BotoCoreError, ClientError

from .sqs import LONGEST_WAIT, READ_MARGIN

__all__ = [
    "REPORT_CONNECT",
    "REPORT_READ",
    "REREAD",
    "AwsClients",
    "CallerUnknown",
    "CredentialFileError",
    "SsmAnswers",
]

# How often the credential file is read again. botocore refreshes a credential
# fifteen minutes before the expiry it is given, so the expiry sits this much past that.
REREAD = timedelta(minutes=5)
_ADVISORY = timedelta(minutes=15)
# The session-ready report's waits for a connection and for an answer, in seconds.
REPORT_CONNECT = 2
REPORT_READ = 5
_METHOD = "ithildin-credential-file"


class CredentialFileError(Exception):
    """The named credential file cannot be read, or holds no credential."""


class CallerUnknown(Exception):
    """STS did not say who the clients' credential belongs to, with why in words of its own."""


def read_credential_file(path: Path) -> dict[str, str]:
    """The credential in `path`, in botocore's metadata form, with an expiry `REREAD` ahead."""
    # No interpolation, so a `%` in a value is a character, and no error quotes a value.
    parser = configparser.ConfigParser(interpolation=None)
    try:
        with path.open() as file:
            parser.read_file(file)
        if not parser.has_section("default"):
            raise CredentialFileError(f"the credential file {path} has no [default] section")
        section = parser["default"]
        found = {
            key: section.get(key, "").strip()
            for key in ("aws_access_key_id", "aws_secret_access_key", "aws_session_token")
        }
    except (OSError, UnicodeDecodeError, configparser.Error) as error:
        raise CredentialFileError(
            f"the credential file {path} cannot be read: {type(error).__name__}"
        ) from None
    if not found["aws_access_key_id"] or not found["aws_secret_access_key"]:
        raise CredentialFileError(f"the credential file {path} holds no key and secret")
    expiry = datetime.now(UTC) + _ADVISORY + REREAD
    return {
        "access_key": found["aws_access_key_id"],
        "secret_key": found["aws_secret_access_key"],
        "token": found["aws_session_token"] or None,
        "expiry_time": expiry.isoformat(),
    }


class _FileProvider(CredentialProvider):
    METHOD = _METHOD

    def __init__(self, path: Path) -> None:
        super().__init__()
        self._path = path

    def load(self) -> RefreshableCredentials:
        return RefreshableCredentials.create_from_metadata(
            metadata=read_credential_file(self._path),
            refresh_using=lambda: read_credential_file(self._path),
            method=_METHOD,
        )


class AwsClients:
    """The clients of one region, under one credential file or the default chain."""

    def __init__(self, region: str, credentials: Path | None = None) -> None:
        core = botocore.session.Session()
        if credentials is not None:
            # Read now, so a missing file refuses the start rather than the first call.
            read_credential_file(credentials)
            core.register_component(
                "credential_provider", CredentialResolver(providers=[_FileProvider(credentials)])
            )
        self._session = boto3.Session(botocore_session=core, region_name=region)

    def method(self) -> str | None:
        """Where the clients' credential comes from, as botocore names it."""
        found = self._session.get_credentials()
        return None if found is None else found.method

    def s3(self) -> Any:
        return self._session.client("s3", config=Config(retries={"total_max_attempts": 1}))

    def caller(self) -> str:
        """The ARN STS gives the clients' credential, which a person's journal entry names.

        `GetCallerIdentity` needs no IAM permission, so any login names itself.
        A call that fails raises `CallerUnknown` naming the error's type alone,
        because STS's message can name the account.
        """
        client = self._session.client("sts", config=Config(retries={"total_max_attempts": 2}))
        try:
            return str(client.get_caller_identity()["Arn"])
        except (BotoCoreError, ClientError, KeyError) as error:
            raise CallerUnknown(f"STS did not name the caller ({type(error).__name__})") from None

    def ssm(self) -> SsmAnswers:
        """What SSM answers each call of the broker key's drill, which sends each call once."""
        client = self._session.client("ssm", config=Config(retries={"total_max_attempts": 1}))
        return SsmAnswers(client)

    def sqs(self) -> Any:
        return self._session.client(
            "sqs", config=Config(read_timeout=LONGEST_WAIT + READ_MARGIN // 2)
        )

    def cloudwatch(self) -> Any:
        """The client of the supervisor's session-ready report, which sends each report once.

        The report runs on the supervisor's tick, before the next check of orders in
        doubt, so its waits are short: `REPORT_CONNECT` and `REPORT_READ` seconds,
        well below the two minutes an unsettled cancel is given. A report dropped on
        a timeout costs nothing, since the next one follows a minute later.
        """
        config = Config(
            connect_timeout=REPORT_CONNECT,
            read_timeout=REPORT_READ,
            retries={"total_max_attempts": 1},
        )
        return self._session.client("cloudwatch", config=config)

    def queue_url(self, sqs: Any, name: str) -> str:
        """The URL of the queue `name`, which carries the account's id and so is never tracked."""
        return sqs.get_queue_url(QueueName=name)["QueueUrl"]


class SsmAnswers:
    """What SSM answers a call, for `runtime/drill.py`'s drill on the routes to the broker key.

    The drill asks for what a role must be refused, so the answer it needs is the
    error's code, `allowed` where SSM answered with no error, or that no answer came.
    """

    def __init__(self, client: Any) -> None:
        self._client = client

    def answer(self, call: str, **given: Any) -> str:
        try:
            getattr(self._client, call)(**given)
        except ClientError as error:
            code = str(error.response.get("Error", {}).get("Code", ""))
            return code or "an error with no code"
        except BotoCoreError as error:
            return f"no answer ({type(error).__name__})"
        return "allowed"
