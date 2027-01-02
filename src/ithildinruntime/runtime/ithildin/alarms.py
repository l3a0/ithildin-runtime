"""`ithildin alarm explain`: an alarm's reason, read on the laptop from the host's log group.

A page carries no alarm's reason, because a reason can name orders and
positions, and a page leaves the platform for a third-party channel. A halt's
reason is stored, and `ithildin halt explain` prints it. Every other alarm's
reason is one `ALARM` line, or one `MONITORING` line of monitoring's, in the
VM's journal. An `ALARM` line too long for one journal entry has its reason cut
in the middle, and the `WHOLE ALARM` line after it holds the alarm whole. The
host's log shipper copies each of those lines to the environment's group,
`/ithildin/<environment>/host`, so this command reads them there without a
sign-in to the VM.

1. **One action on one group.** The account's role is assumed under `policy`,
   which allows `logs:FilterLogEvents` on the account's host group and denies
   every other action, that read on any other group included. No line names the
   account's id, because the policy writes `*` in its place.
2. **It reads from before the page.** A page carries no time, and the phone
   shows when it arrived, usually a second or a minute after the line. So the
   read starts `MARGIN` before `--since`, and the first line names that start
   in UTC, so a time given in the phone's own zone shows at once. A page can
   also arrive hours or days later, once the forwarder restarts or, where the VM
   was kept up, the next session starts, which `CLOSING` says.
3. **One line a journal line.** Each line names the account, the line's UTC time
   and the unit that wrote it. An `ALARM` line `core.Alarm.from_line` reads
   prints its component, its cause, its reason and its row. Any other line it
   prints as the group holds it, a line the shipper cut short included.
4. **Each journal line once.** The shipper writes each line at least once, with
   its journal cursor, so a cursor seen twice prints once.
5. **A bound.** A cause that repeats every few seconds for hours would hold the
   terminal, so it reads at most `LIMIT` events, the earliest, and then names a
   `--since`, to the second, whose read starts at the last event read. Where
   that is no later than this read's start, more than `LIMIT` events share one
   second, and the line sends the person to the VM's journal for that second
   and names the `--since` past it.
6. **What it cannot see.** A line reaches the group at the shipper's next pass,
   so a line a minute old may not be there yet, and the group keeps 30 days.
   A line the group refused waits in the environment's bucket until the group
   takes it, so the shipper's own alarm of a refusal arrives late. So each
   account's listing ends with `CLOSING`, whether it printed lines or none. It
   says to read further back for a page that arrived late, and names the VM's
   own journal, as docs/what-a-person-runs.md's `#### Where an alarm's reason
   is read` says, and the lines that wait in the bucket.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol

from ithildinruntime.adapters import LogEvent
from ithildinruntime.core import Account, Alarm, AlarmUnread

__all__ = [
    "LATEST",
    "LIMIT",
    "CLOSING",
    "EARLIEST",
    "FALLBACK",
    "LOOKBACK",
    "MARGIN",
    "PATTERN",
    "SINCE",
    "SINCE_SECONDS",
    "Lines",
    "alarm_explain",
    "group",
    "policy",
    "since_of",
    "unread",
]

# The forms of `--since`, in UTC: to the minute, as a person types it, or to the second, as the
# cut line names it.
SINCE = "%Y-%m-%d %H:%M"
SINCE_SECONDS = "%Y-%m-%d %H:%M:%S"
# How far back the command reads when no `--since` is given.
LOOKBACK = timedelta(hours=24)
# How far before `--since` the read starts, so a line just before the phone's time still prints.
MARGIN = timedelta(minutes=5)
# The most events one account reads before it stops and names where to go on from.
LIMIT = 500
# The shipper's events are JSON objects, whose `message` is the journal line. CloudWatch matches
# these three prefixes, and the command checks each line's prefix again with its space.
PATTERN = (
    '{ ($.message = "ALARM*") || ($.message = "WHOLE ALARM*") || ($.message = "MONITORING*") }'
)
_PREFIXES = ("ALARM ", "WHOLE ALARM ", "MONITORING ")
_ACTION = "logs:FilterLogEvents"
# Where a person reads a line the group does not hold.
FALLBACK = "docs/what-a-person-runs.md's `#### Where an alarm's reason is read`"
# The line that ends each account's listing. A page can reach the phone hours or days after
# its line, since the forwarder pages a backlog once it restarts, and a line written outside a
# session once the next one starts where the VM is still up. Its line is then no earlier than
# 00:00 UTC on the weekday before the page, which is before that weekday's 09:00 New York
# start, unless the forwarder was down longer. The newest line may not be shipped yet.
CLOSING = (
    "listing ends. A page can arrive hours or days after its line, so where its reason is "
    'missing, run it again with --since "<YYYY-MM-DD of the weekday before the page in UTC, '
    'Friday for a Monday> 00:00", or earlier '
    "where the forwarder was down longer. Lines not copied yet, the shipper's own alarms and "
    f"withheld runs are read in the VM's journal, as {FALLBACK} says. Lines the group refused "
    "wait in the environment's bucket and are listed once it takes them"
)
# How far past now a `--since` may fall: a cut's `--since` is up to `MARGIN` and a second on.
LATEST = MARGIN + timedelta(minutes=1)
# The earliest `--since`, so a read never starts before the epoch.
EARLIEST = datetime(2000, 1, 1, tzinfo=UTC)


class Lines(Protocol):
    """What the command reads an account's alarms with: `adapters.LogReader`."""

    group: str

    def events(self, start: int, pattern: str, limit: int) -> tuple[list[LogEvent], bool]: ...


def group(place: Account) -> str:
    """The account's host log group, which the bootstrap makes for its environment."""
    return f"/ithildin/{place.environment}/host"


def policy(place: Account) -> str:
    """The session policy: `FilterLogEvents` on the account's host group, and nothing else.

    The group's ARN has `*` for the account, since the session reaches only its
    own. AWS checks this read against the group's ARN, written with or without
    its closing `:*`, so both are named. The deny of every other action is
    explicit, so no resource's policy can grant the session more, and the deny of
    the read on any other group keeps it to this one.
    """
    arn = f"arn:aws:logs:{place.region}:*:log-group:{group(place)}"
    named = [arn, f"{arn}:*"]
    allow = {"Effect": "Allow", "Action": [_ACTION], "Resource": named}
    others = {"Effect": "Deny", "NotAction": [_ACTION], "Resource": "*"}
    elsewhere = {"Effect": "Deny", "Action": [_ACTION], "NotResource": named}
    return json.dumps({"Version": "2012-10-17", "Statement": [allow, others, elsewhere]})


def _at(milliseconds: int) -> str:
    return datetime.fromtimestamp(milliseconds / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _line(place: Account, event: LogEvent) -> tuple[str | None, str | None]:
    """The event's journal cursor and the line it prints, or `None` for an event of no alarm."""
    try:
        body = json.loads(event.message)
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("message"), str):
        return None, f"{place.name} {_at(event.timestamp)} an event not in the shipper's form"
    text = body["message"]
    if not text.startswith(_PREFIXES):
        return None, None
    cursor = body.get("cursor") if isinstance(body.get("cursor"), str) else None
    unit = body.get("unit") if isinstance(body.get("unit"), str) else "no unit"
    head = f"{place.name} {_at(event.timestamp)} {unit}"
    try:
        component, alarm = Alarm.from_line(text)
    except AlarmUnread:
        return cursor, f"{head} {text}"
    return cursor, (f"{head} ALARM {component} {alarm.cause}: {alarm.reason} (row: {alarm.row})")


def alarm_explain(lines: Lines, place: Account, since: datetime, say: Callable[[str], None]) -> int:
    """Print each line of `place`'s host group from `since` that `PATTERN` matches. Returns 0.

    The read starts `MARGIN` before `since`. `LogsUnread` from the reader passes
    to the caller, which says it in a line.
    """
    start = since - MARGIN
    start_ms = int(start.timestamp() * 1000)
    say(
        f"{place.name} reading {lines.group} from {_at(start_ms)}, "
        f"{_minutes(MARGIN)} before {since.strftime(SINCE_SECONDS)} UTC"
    )
    found, cut = lines.events(start_ms, PATTERN, LIMIT)
    seen: set[str] = set()
    shown: list[tuple[int, str, str]] = []
    for event in found:
        cursor, text = _line(place, event)
        if text is None:
            continue
        if cursor is not None:
            if cursor in seen:
                continue
            seen.add(cursor)
        shown.append((event.timestamp, cursor or "", text))
    shown.sort(key=lambda each: (each[0], each[1]))
    if not shown and not cut:
        say(f"{place.name} no alarm or monitoring line in {lines.group} from {_at(start_ms)}")
    for _, _, text in shown:
        say(text)
    if cut:
        last = max(event.timestamp for event in found)
        second = datetime.fromtimestamp(last // 1000, UTC)
        if second <= start:
            past = (second + timedelta(seconds=1) + MARGIN).strftime(SINCE_SECONDS)
            say(
                f"{place.name} stopped after {LIMIT} events of {lines.group}, all in the second "
                f"from {_at(start_ms)}. Read that second in the VM's journal, as {FALLBACK} says, "
                f'and run it again with --since "{past}" for the rest'
            )
        else:
            go_on = (second + MARGIN).strftime(SINCE_SECONDS)
            say(
                f"{place.name} stopped after {LIMIT} events of {lines.group}, the last at "
                f'{_at(last)}. Run it again with --since "{go_on}" for the rest'
            )
    say(f"{place.name} {CLOSING}")
    return 0


# The codes of a login AWS no longer takes, which a sign-in cures.
_SIGN_IN = frozenset(
    {
        "ExpiredToken",
        "ExpiredTokenException",
        "InvalidClientTokenId",
        "InvalidToken",
        "UnrecognizedClientException",
    }
)


def unread(name: str, code: str, refused: bool, signed: str) -> str:
    """The line for a read of the group `name` that gave no lines, naming its cure.

    `code` is the error's code or type, `refused` whether a rerun gets the same
    answer, and `signed` the profile a person signs in to.
    """
    said = f"{name} gave no lines ({code})"
    journal = f"read the VM's journal, as {FALLBACK} says"
    if code in _SIGN_IN:
        return f"{said}. Sign in again with aws login --profile {signed} and run it again"
    if code == "ResourceNotFoundException":
        return f"{said}. The account has no host log group yet, so {journal}, and tell the owner"
    if refused:
        return f"{said}. The role may not read the group, so {journal}, and tell the owner"
    return f"{said}. Run it again, or {journal}"


def _minutes(span: timedelta) -> str:
    """A span of whole minutes in words, as `MARGIN`'s 5 reads."""
    return f"{int(span.total_seconds() // 60)} minutes"


def since_of(text: str | None, now: datetime) -> datetime:
    """`--since` as a UTC time, or `LOOKBACK` before `now` with none. Raises `ValueError`."""
    if text is None:
        return now - LOOKBACK
    given = None
    for form in (SINCE, SINCE_SECONDS):
        try:
            given = datetime.strptime(text.strip(), form).replace(tzinfo=UTC)
            break
        except ValueError:
            continue
    if given is None:
        raise ValueError(
            f"--since {text!r} is not a UTC time as YYYY-MM-DD HH:MM or YYYY-MM-DD HH:MM:SS. "
            "A page holds no time, so give the time the phone shows, in UTC"
        )
    # A cut line names a --since up to `MARGIN` and a second past its last event, which can
    # be after now, so the bound allows `MARGIN` and a minute.
    if given > now + LATEST:
        raise ValueError(
            f"--since {text!r} is more than {_minutes(LATEST)} after now, "
            f"{now.strftime(SINCE_SECONDS)} UTC"
        )
    if given < EARLIEST:
        raise ValueError(f"--since {text!r} is before {EARLIEST.year}")
    return given
