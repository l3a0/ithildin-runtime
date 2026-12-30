"""The adapters behind `core`'s ports: stores, buckets, queues, clocks, time servers, alerts,
host and the session-ready report.

Only `runtime` imports this package, and it imports nothing from
`ithildinruntime` but `core`, so no module builds an adapter and picks its own
mode. botocore and boto3 are imported here and nowhere else, and `AwsClients` builds
the runtime's clients.
"""

from .alerts import LogAlerts
from .bucket import FolderBucket, S3Bucket
from .clients import (
    AwsClients,
    CallerUnknown,
    CannotNarrow,
    CredentialFileError,
    DestinationUnread,
    IamAnswers,
    IamUnanswered,
    KeyUnreadable,
    NoLogin,
    NoProfile,
    NoRole,
    RoleNotOpened,
    SecretParameter,
    SsmAnswers,
    error_code,
    of_profile,
    profile_source,
)
from .clocks import HistoryClock, SystemTimer, WallClock
from .folder import Faults, FolderStore
from .host import ProcHost
from .host_shell import HostShell, HostUnreached
from .logs import LogEvent, LogReader, LogsUnread
from .pipe import PipeQueue
from .ready import CloudWatchReady
from .s3 import S3Store
from .sqs import SqsQueue
from .time_servers import (
    TIME_SERVERS,
    AskFailed,
    Exchange,
    TimeServer,
    TimeServers,
    exchange,
)

__all__ = [
    "TIME_SERVERS",
    "AskFailed",
    "AwsClients",
    "CallerUnknown",
    "CannotNarrow",
    "CloudWatchReady",
    "CredentialFileError",
    "Exchange",
    "Faults",
    "FolderBucket",
    "FolderStore",
    "HistoryClock",
    "DestinationUnread",
    "IamAnswers",
    "LogEvent",
    "LogReader",
    "HostShell",
    "HostUnreached",
    "LogsUnread",
    "IamUnanswered",
    "KeyUnreadable",
    "LogAlerts",
    "NoLogin",
    "NoProfile",
    "NoRole",
    "PipeQueue",
    "ProcHost",
    "RoleNotOpened",
    "S3Bucket",
    "S3Store",
    "SecretParameter",
    "SsmAnswers",
    "SqsQueue",
    "SystemTimer",
    "TimeServer",
    "TimeServers",
    "WallClock",
    "error_code",
    "exchange",
    "of_profile",
    "profile_source",
]
