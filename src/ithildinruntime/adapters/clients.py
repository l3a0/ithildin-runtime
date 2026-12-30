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
import json
import re
import urllib.parse
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import boto3
import botocore.session
from botocore.config import Config
from botocore.credentials import CredentialProvider, CredentialResolver, RefreshableCredentials
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    HTTPClientError,
    NoCredentialsError,
    ProfileNotFound,
)
from botocore.exceptions import ConnectionError as StsConnectionError

from ithildinruntime.core import AT_ONCE

from .logs import LogReader
from .sqs import LONGEST_WAIT, READ_MARGIN

__all__ = [
    "REPORT_CONNECT",
    "REPORT_READ",
    "REREAD",
    "AwsClients",
    "CallerUnknown",
    "CannotNarrow",
    "CredentialFileError",
    "IamAnswers",
    "IamUnanswered",
    "KeyUnreadable",
    "NoLogin",
    "NoProfile",
    "NoRole",
    "RoleNotOpened",
    "SecretParameter",
    "SsmAnswers",
    "error_code",
    "of_profile",
    "profile_source",
]

# How often the credential file is read again. botocore refreshes a credential
# fifteen minutes before the expiry it is given, so the expiry sits this much past that.
REREAD = timedelta(minutes=5)
_ADVISORY = timedelta(minutes=15)
# The session-ready report's waits for a connection and for an answer, in seconds.
REPORT_CONNECT = 2
REPORT_READ = 5
# The broker key's read: its wait for a connection and for an answer, in seconds.
SECRET_TIMEOUT = 2
_METHOD = "ithildin-credential-file"


class CredentialFileError(Exception):
    """The named credential file cannot be read, or holds no credential."""


class CallerUnknown(Exception):
    """STS did not say who the clients' credential belongs to, with why in words of its own."""


# How many times the drills' IAM client tries one call before it gives up as throttled.
IAM_ATTEMPTS = 10


class IamUnanswered(Exception):
    """IAM gave no complete answer, named by its error's code alone, which names no account."""


class DestinationUnread(Exception):
    """EventBridge did not describe an API destination, named by its error's code alone."""


class NoProfile(Exception):
    """The AWS config on the laptop holds no profile `profile`."""

    def __init__(self, profile: str) -> None:
        super().__init__(f"the AWS config holds no profile {profile}")
        self.profile = profile


class NoLogin(Exception):
    """The profile a role is assumed from holds no login, so STS was asked nothing."""

    def __init__(self, profile: str) -> None:
        super().__init__(f"no AWS login was found for profile {profile}")
        self.profile = profile


class RoleNotOpened(Exception):
    """The role was not assumed, named by its error's code or type alone.

    STS refused `AssumeRole`, or no answer came from it. botocore refreshes the
    login while it signs the request, and where the sign-in service is down or
    throttles that refresh, it signs with the login it already holds. So an
    expired login then shows here as STS's `ExpiredToken`. The code alone is kept,
    because STS's message names the role's ARN, and so the account.
    """

    def __init__(self, code: str) -> None:
        super().__init__(f"the role was not opened ({code})")
        self.code = code


class NoRole(Exception):
    """A profile that must be narrowed names no role, so it cannot be narrowed."""


class CannotNarrow(Exception):
    """A profile names a role, but no profile to assume it from, so it cannot be narrowed.

    botocore would assume such a role itself, from an environment's or an instance's
    credential, with nothing narrowing it, so the caller is told rather than handed it.
    """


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

    @classmethod
    def _of(cls, session: Any) -> AwsClients:
        made = cls.__new__(cls)
        made._session = session
        return made

    def method(self) -> str | None:
        """Where the clients' credential comes from, as botocore names it."""
        found = self._session.get_credentials()
        return None if found is None else found.method

    def s3(self) -> Any:
        """An S3 client that sends each call once, with a connection for each read under way.

        botocore keeps ten connections by default, and drops any past them with a
        warning on the host's journal. `core.read_ahead` has `AT_ONCE` reads under
        way, and execution on shadow can read the journal and the simulated
        account's log at once, so each has its own beside the ten.
        """
        config = Config(retries={"total_max_attempts": 1}, max_pool_connections=10 + 2 * AT_ONCE)
        return self._session.client("s3", config=config)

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
        """What SSM answers each call of the drills on the broker key, which send each call once."""
        client = self._session.client("ssm", config=Config(retries={"total_max_attempts": 1}))
        return SsmAnswers(client)

    def parameters(self, tries: int = 1) -> Any:
        """A Parameter Store client of at most `tries` tries, each waiting `SECRET_TIMEOUT` a part.

        The supervisor reads every restart switch through a client of two tries once a
        minute, so one dropped connection pages nobody. Its heartbeat waits on the
        read, so a store that takes the connection and sends nothing costs a beat about
        four seconds, and one where connecting stalls too about eight, rather than the
        full default timeouts.
        `ithildin restart` writes a switch through a client of one try, because Parameter
        Store keeps each write as a version of its own, and a write sent again after
        a lost answer would record one flip twice.
        """
        config = Config(
            retries={"total_max_attempts": tries},
            connect_timeout=SECRET_TIMEOUT,
            read_timeout=SECRET_TIMEOUT,
        )
        return self._session.client("ssm", config=config)

    def secret(self, name: str) -> SecretParameter:
        """One `SecureString` the process reads decrypted, such as paper's broker key.

        Paper's execution reads its key at each build of the broker, the kill
        switch's passes included. Each read makes at most two tries, each
        waiting at most `SECRET_TIMEOUT` to connect and as long for each next
        part of the answer, so a key store that sends nothing gives up in about
        two `SECRET_TIMEOUT`s, one that answers slowly can hold a build longer,
        and the next build tries again.
        """
        config = Config(
            retries={"total_max_attempts": 2},
            connect_timeout=SECRET_TIMEOUT,
            read_timeout=SECRET_TIMEOUT,
        )
        return SecretParameter(self._session.client("ssm", config=config), name)

    def iam(self) -> IamAnswers:
        """What IAM answers the drills on the broker key and the push topic: roles, users, policies.

        IAM's policy simulator throttles a run of a few hundred calls, which the two
        drills make, and a throttled call prints a line that checked nothing. So the
        client waits and retries in botocore's adaptive mode, which slows its own rate
        once a call is throttled.
        """
        config = Config(retries={"mode": "adaptive", "total_max_attempts": IAM_ATTEMPTS})
        return IamAnswers(self._session.client("iam", config=config))

    def destination(self, name: str) -> str:
        """The ARN of EventBridge's API destination `name`, which the push topic's drill asks about.

        A call that fails raises `DestinationUnread` naming the error's code alone,
        because the message can name the account.
        """
        client = self._session.client("events", config=Config(retries={"total_max_attempts": 3}))
        try:
            return str(client.describe_api_destination(Name=name)["ApiDestinationArn"])
        except (BotoCoreError, ClientError, KeyError, TypeError) as error:
            raise DestinationUnread(_code(error)) from None

    def logs(self, group: str) -> LogReader:
        """A reader of the log group `group`, which `ithildin alarm explain` reads alarms from.

        CloudWatch Logs allows a few `FilterLogEvents` calls a second in a region,
        so the client retries a throttled call in botocore's standard mode.
        """
        config = Config(retries={"mode": "standard", "total_max_attempts": 4})
        return LogReader(self._session.client("logs", config=config), group)

    def host(self) -> tuple[Any, Any]:
        """The clients `HostShell` runs a script with: Auto Scaling's and Systems Manager's.

        Systems Manager's sends each call once, because a script sent again after a lost
        answer would run twice.
        """
        groups = self._session.client(
            "autoscaling", config=Config(retries={"total_max_attempts": 3})
        )
        ssm = self._session.client("ssm", config=Config(retries={"total_max_attempts": 1}))
        return groups, ssm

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


def of_profile(profile: str, region: str, policy: str, name: str) -> AwsClients:
    """The clients of one AWS CLI profile on a laptop, narrowed to `policy`.

    The profile must name a role and the profile it is assumed from. The role is
    assumed afresh from that profile with `policy` as the session's policy, once,
    here, and never again while the clients last. A session
    policy narrows only what the role's own policies grant. A resource's policy
    that grants every principal can still reach the session, so a caller that
    must keep the session from an action, such as `sts:` or `kms:`, puts an
    explicit deny of it in `policy`, as `runtime.key_read` does. `name` is the
    session's name, which CloudTrail records.

    It raises one error of its own for each way the session can fail to open,
    and lets any other error loading the login pass as botocore raised it.

    1. `NoProfile` where the AWS config holds no profile `profile`, or none of
       its source's name.
    2. `NoRole` where the profile names no role.
    3. `CannotNarrow` where it names a role and no profile to assume it from.
    4. `NoLogin` where the source profile holds no login, so STS was asked nothing.
    5. `RoleNotOpened` where STS refused `AssumeRole`, or no answer came, by its
       code or its type alone, because STS's message names the account.
    """
    try:
        scoped = botocore.session.Session(profile=profile).get_scoped_config()
    except ProfileNotFound:
        raise NoProfile(profile) from None
    role, source = scoped.get("role_arn"), scoped.get("source_profile")
    if not role:
        raise NoRole(f"the profile {profile} names no role")
    if not source:
        raise CannotNarrow(f"the profile {profile} names a role and no profile to assume it from")
    try:
        sts = boto3.Session(profile_name=source, region_name=region).client("sts")
    except ProfileNotFound:
        raise NoProfile(source) from None
    try:
        given = sts.assume_role(RoleArn=role, RoleSessionName=name, Policy=policy)["Credentials"]
    except NoCredentialsError:
        raise NoLogin(source) from None
    except ClientError as error:
        # The login's own refresh can raise one too, which is an error loading the login.
        if error.operation_name != "AssumeRole":
            raise
        raise RoleNotOpened(_code(error)) from None
    except (StsConnectionError, HTTPClientError) as error:
        raise RoleNotOpened(type(error).__name__) from None
    session = boto3.Session(
        aws_access_key_id=given["AccessKeyId"],
        aws_secret_access_key=given["SecretAccessKey"],
        aws_session_token=given["SessionToken"],
        region_name=region,
    )
    return AwsClients._of(session)


def profile_source(profile: str) -> str | None:
    """The profile that `profile` assumes its role from, or None where it names none.

    A role's profile is reached through its `source_profile`, which is the one a
    person signs in to with `aws login`. Raises `NoProfile` where the AWS config
    holds no profile `profile`.
    """
    try:
        found = botocore.session.Session(profile=profile).get_scoped_config().get("source_profile")
    except ProfileNotFound:
        raise NoProfile(profile) from None
    return str(found) if found else None


class SsmAnswers:
    """What SSM answers a call, for the drills that try to reach the broker key.

    `runtime/drill.py` makes its calls on the VM, and `runtime/key_read.py` from a laptop.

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


class KeyUnreadable(Exception):
    """A secret that could not be read, named by its error's code alone.

    SSM's message names the parameter's ARN, and so the account, so `code` holds
    only the error's code or the type of the error, as a word.
    """

    def __init__(self, code: str) -> None:
        self.code = code if _CODE.fullmatch(code) else "Unnamed"
        super().__init__(f"the secret could not be read: {self.code}")


_CODE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,79}")


class SecretParameter:
    """One `SecureString` in SSM, read decrypted at each call, as a process reads its key.

    A read that fails raises `KeyUnreadable` with the error's code alone. A
    parameter that holds no text value raises it too, so the value never
    reaches an error.
    """

    def __init__(self, client: Any, name: str) -> None:
        self._client = client
        self._name = name

    def read(self) -> str:
        try:
            answer = self._client.get_parameter(Name=self._name, WithDecryption=True)
        except ClientError as error:
            raise KeyUnreadable(str(error.response.get("Error", {}).get("Code", ""))) from None
        except BotoCoreError as error:
            raise KeyUnreadable(type(error).__name__) from None
        try:
            value = answer["Parameter"]["Value"]
        except (KeyError, TypeError):
            raise KeyUnreadable("NoValue") from None
        if not isinstance(value, str) or not value:
            raise KeyUnreadable("NoValue")
        return value


class IamAnswers:
    """What IAM answers the drills on the broker key and the push topic, `runtime/key_read.py`
    and `runtime/address_read.py`: roles, users, policies and simulations.

    Each answer is complete or raises `IamUnanswered`, because a role or a user
    left out of the listing, a policy left out of one's, or an action left out of
    a simulation, would read as one refused.
    """

    def __init__(self, client: Any) -> None:
        self._client = client

    def roles(self) -> list[tuple[str, str]]:
        """Every role's name and ARN, from every page of `ListRoles`."""
        try:
            pages = self._client.get_paginator("list_roles").paginate()
            return [(role["RoleName"], role["Arn"]) for page in pages for role in page["Roles"]]
        except (BotoCoreError, ClientError, KeyError, TypeError) as error:
            raise IamUnanswered(_code(error)) from None

    def users(self) -> list[tuple[str, str]]:
        """Every IAM user's name and ARN, from every page of `ListUsers`."""
        try:
            pages = self._client.get_paginator("list_users").paginate()
            return [(user["UserName"], user["Arn"]) for page in pages for user in page["Users"]]
        except (BotoCoreError, ClientError, KeyError, TypeError) as error:
            raise IamUnanswered(_code(error)) from None

    def decisions(
        self, role: str, actions: list[str], resources: list[str]
    ) -> list[tuple[str, str, str, tuple[str, ...]]]:
        """IAM's policy simulator's decision on each action and resource for `role`.

        `role` is the ARN of a role or of a user. Each answer is `(action,
        resource, decision, lacked)`, where the decision is `allowed`,
        `explicitDeny` or `implicitDeny`, and `lacked` names each context key the
        simulator was not given and needed, whether a policy's condition reads it
        or a policy variable in a resource names it. The simulator evaluates the
        principal's own policies, a user's groups' policies, and any service
        control policy on its account, a service-linked role's included, and
        assumes no role. A result's overall decision and each of its per-resource
        decisions are all returned, so an allow in either shows.
        """
        found = []
        try:
            pages = self._client.get_paginator("simulate_principal_policy").paginate(
                PolicySourceArn=role, ActionNames=actions, ResourceArns=resources
            )
            for page in pages:
                for result in page["EvaluationResults"]:
                    action = result["EvalActionName"]
                    found.append(
                        (
                            action,
                            result.get("EvalResourceName", "*"),
                            result["EvalDecision"],
                            tuple(result.get("MissingContextValues") or ()),
                        )
                    )
                    found += [
                        (
                            action,
                            each["EvalResourceName"],
                            each["EvalResourceDecision"],
                            tuple(each.get("MissingContextValues") or ()),
                        )
                        for each in result.get("ResourceSpecificResults") or ()
                    ]
        except (BotoCoreError, ClientError, KeyError, TypeError) as error:
            raise IamUnanswered(_code(error)) from None
        return found

    def policies(self, name: str, kind: str = "role") -> list[Any]:
        """Every policy document, inline and attached, of the role or user named `name`.

        `kind` is `role` or `user`. A user's include every policy of each group it
        is in, because the simulator counts a group's policies as its members'.
        """
        try:
            found = self._own_policies(kind, name)
            if kind == "user":
                groups = self._client.get_paginator("list_groups_for_user")
                for page in groups.paginate(UserName=name):
                    for group in page["Groups"]:
                        found += self._own_policies("group", group["GroupName"])
        except (BotoCoreError, ClientError, KeyError, TypeError, ValueError) as error:
            raise IamUnanswered(_code(error)) from None
        return found

    def _own_policies(self, kind: str, name: str) -> list[Any]:
        """The inline and attached policy documents of one role, user or group."""
        given = {f"{kind.capitalize()}Name": name}
        found: list[Any] = []
        inline = self._client.get_paginator(f"list_{kind}_policies").paginate(**given)
        for page in inline:
            for each in page["PolicyNames"]:
                got = getattr(self._client, f"get_{kind}_policy")(**given, PolicyName=each)
                found.append(_document(got["PolicyDocument"]))
        attached = self._client.get_paginator(f"list_attached_{kind}_policies")
        for page in attached.paginate(**given):
            for each in page["AttachedPolicies"]:
                arn = each["PolicyArn"]
                version = self._client.get_policy(PolicyArn=arn)["Policy"]["DefaultVersionId"]
                got = self._client.get_policy_version(PolicyArn=arn, VersionId=version)
                found.append(_document(got["PolicyVersion"]["Document"]))
        return found

    def custom_decisions(
        self, policies: list[str], actions: list[str], resources: list[str]
    ) -> list[tuple[str, str, str, tuple[str, ...]]]:
        """IAM's simulator's decision on each action and resource under `policies` alone.

        Each is `(action, resource, decision, missing)`, from a result's overall
        decision and from each of its per-resource decisions, so an allow in either
        shows. `missing` names the context keys the decision lacked, as `decisions`
        does, such as one a policy variable in a resource names.
        """
        found = []
        try:
            pages = self._client.get_paginator("simulate_custom_policy").paginate(
                PolicyInputList=policies, ActionNames=actions, ResourceArns=resources
            )
            for page in pages:
                for result in page["EvaluationResults"]:
                    action = result["EvalActionName"]
                    resource = result.get("EvalResourceName", "*")
                    lacked = tuple(result.get("MissingContextValues") or ())
                    found.append((action, resource, result["EvalDecision"], lacked))
                    found += [
                        (
                            action,
                            each["EvalResourceName"],
                            each["EvalResourceDecision"],
                            tuple(each.get("MissingContextValues") or ()),
                        )
                        for each in result.get("ResourceSpecificResults") or ()
                    ]
        except (BotoCoreError, ClientError, KeyError, TypeError) as error:
            raise IamUnanswered(_code(error)) from None
        return found

    def organization_decisions(
        self, principal: str, actions: list[str], resource: str
    ) -> dict[str, bool]:
        """Whether the account's service control policies let `principal` do each action.

        For `runtime/store_write.py`. It asks IAM's simulator about one resource
        alone, because the simulator gives the organization's decision once for
        each action, over every resource the call names, not once for each
        resource. `aws:PrincipalArn` is given as `principal`, since the protected
        stores' policy reads it. Each answer is `True` where
        `OrganizationsDecisionDetail` says `AllowedByOrganizations`. An action with
        no answer, a result with no organization's decision, and one that says it
        lacked `aws:PrincipalArn` raise `IamUnanswered`, because reading any of them
        either way could hide a refusal or a grant.
        """
        found: dict[str, bool] = {}
        try:
            pages = self._client.get_paginator("simulate_principal_policy").paginate(
                PolicySourceArn=principal,
                ActionNames=actions,
                ResourceArns=[resource],
                ContextEntries=_principal_context(principal),
            )
            for page in pages:
                for result in page["EvaluationResults"]:
                    if _PRINCIPAL_ARN in (result.get("MissingContextValues") or ()):
                        raise IamUnanswered(f"no value of {_PRINCIPAL_ARN}")
                    detail = result.get("OrganizationsDecisionDetail")
                    if not isinstance(detail, dict) or not isinstance(
                        detail.get("AllowedByOrganizations"), bool
                    ):
                        raise IamUnanswered("no organizations decision")
                    found[result["EvalActionName"]] = detail["AllowedByOrganizations"]
        except (BotoCoreError, ClientError, KeyError, TypeError) as error:
            raise IamUnanswered(_code(error)) from None
        if set(found) != set(actions):
            raise IamUnanswered("an action with no decision")
        return found

    def policy_decisions(
        self, policies: list[str], principal: str, actions: list[str], resource: str
    ) -> dict[str, str]:
        """IAM's simulator's decision on each action for `principal` under `policies` alone.

        For `runtime/store_write.py` before a policy is attached: it judges the
        file, with `aws:PrincipalArn` given as `principal` and one resource. Each
        answer is `allowed`, `explicitDeny` or `implicitDeny`, read from the
        resource's own decision where the result gives one. Missing answers raise
        `IamUnanswered`, as `organization_decisions` says.
        """
        found: dict[str, str] = {}
        try:
            pages = self._client.get_paginator("simulate_custom_policy").paginate(
                PolicyInputList=policies,
                ActionNames=actions,
                ResourceArns=[resource],
                ContextEntries=_principal_context(principal),
            )
            for page in pages:
                for result in page["EvaluationResults"]:
                    if _PRINCIPAL_ARN in (result.get("MissingContextValues") or ()):
                        raise IamUnanswered(f"no value of {_PRINCIPAL_ARN}")
                    decision = result["EvalDecision"]
                    for each in result.get("ResourceSpecificResults") or ():
                        if each["EvalResourceName"] == resource:
                            decision = each["EvalResourceDecision"]
                    found[result["EvalActionName"]] = decision
        except (BotoCoreError, ClientError, KeyError, TypeError) as error:
            raise IamUnanswered(_code(error)) from None
        if set(found) != set(actions):
            raise IamUnanswered("an action with no decision")
        return found


_PRINCIPAL_ARN = "aws:PrincipalArn"


def _principal_context(principal: str) -> list[dict[str, Any]]:
    """The simulator's context entry that names the principal a request comes from."""
    return [
        {
            "ContextKeyName": _PRINCIPAL_ARN,
            "ContextKeyValues": [principal],
            "ContextKeyType": "string",
        }
    ]


def _document(given: Any) -> Any:
    """A policy document as IAM's answer gives it, decoded where it came as text."""
    if isinstance(given, str):
        return json.loads(urllib.parse.unquote(given))
    return given


def _code(error: Exception) -> str:
    """An AWS error's code, or another error's type, never a message, which can name an account."""
    if isinstance(error, ClientError):
        return str(error.response.get("Error", {}).get("Code", "")) or "an error with no code"
    return type(error).__name__


def error_code(error: BaseException) -> str:
    """An AWS error's code, or its type's name for any other error.

    Never its message, which for a refusal names the caller's ARN, and so the account.
    """
    if isinstance(error, ClientError):
        code = error.response.get("Error", {}).get("Code")
        if code:
            return str(code)
    return type(error).__name__
