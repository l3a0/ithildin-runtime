"""A reader of one CloudWatch Logs group, for `ithildin alarm explain` on a laptop.

The host's log shipper, `ship` in host/ithildin_provision.py, writes each line a
platform unit writes to the journal into the environment's group,
`/ithildin/<environment>/host`. This reader asks `FilterLogEvents` for the events
that match a pattern from a start time, page by page, and stops at a bound.

1. **It reads, and nothing more.** `FilterLogEvents` is its one call, so the
   session it runs under needs one action on one group.
2. **It never says an error's message.** AWS's message can name the account, so
   `LogsUnread` carries the error's code or type alone, as
   `AwsClients.destination` does.
3. **It tells a refusal from silence.** An answer a rerun will not change, such as
   a group that does not exist or a read the role may not make, is `refused`.
   A throttled read, a 5xx answer or no answer at all is not, so the caller can
   say to run it again.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

__all__ = ["LogEvent", "LogReader", "LogsUnread"]

# The codes of an answer that a rerun of the same read gets again.
_REFUSALS = frozenset(
    {
        "AccessDenied",
        "AccessDeniedException",
        "ExpiredToken",
        "ExpiredTokenException",
        "InvalidClientTokenId",
        "InvalidParameterException",
        "InvalidToken",
        "ResourceNotFoundException",
        "UnrecognizedClientException",
    }
)


class LogsUnread(Exception):
    """CloudWatch Logs gave no events, named by its error's code or type alone."""

    def __init__(self, code: str, refused: bool) -> None:
        super().__init__(code)
        self.code = code
        self.refused = refused


@dataclass(frozen=True)
class LogEvent:
    """One event of the group: its time in milliseconds since the epoch, and its message."""

    timestamp: int
    message: str


class LogReader:
    """The events of one log group, read with `FilterLogEvents`."""

    def __init__(self, client: Any, group: str) -> None:
        self._client = client
        self.group = group

    def events(self, start: int, pattern: str, limit: int) -> tuple[list[LogEvent], bool]:
        """The events matching `pattern` from `start`, in milliseconds, up to `limit` of them.

        It returns the events in the order CloudWatch gives them, which AWS's
        FilterLogEvents reference documents as sorted by event timestamp, and whether
        it stopped at `limit` with more to read. A page can come back
        empty with a token for the next, so it reads until no token comes.
        """
        found: list[LogEvent] = []
        asked: dict[str, Any] = {
            "logGroupName": self.group,
            "startTime": start,
            "filterPattern": pattern,
        }
        while True:
            try:
                answer = self._client.filter_log_events(**asked)
            except ClientError as error:
                code = str(error.response.get("Error", {}).get("Code", "")) or "no code"
                status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
                refused = code in _REFUSALS or (400 <= int(status or 0) < 500 and status != 429)
                if "Throttl" in code:
                    refused = False
                raise LogsUnread(code, refused) from None
            except BotoCoreError as error:
                raise LogsUnread(type(error).__name__, False) from None
            for each in answer.get("events", []):
                if len(found) == limit:
                    return found, True
                found.append(LogEvent(int(each["timestamp"]), str(each.get("message", ""))))
            token = answer.get("nextToken")
            if not token:
                return found, False
            asked["nextToken"] = token
