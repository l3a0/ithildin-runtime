"""`ithildin alarm explain`: an alarm's reason, read on the laptop from the host's log group.

A page carries no alarm's reason, because a reason can name orders and
positions, and a page leaves the platform for a third-party channel. A halt's
reason is stored, and `ithildin halt explain` prints it. Every other alarm's
reason is one `ALARM` line, or one `MONITORING` line of monitoring's, in the
VM's journal. The host's log shipper copies each of those lines to the
environment's group, `/ithildin/<environment>/host`, so this command reads them
there without a sign-in to the VM.

1. **One action on one group.** The account's role is assumed under `policy`,
   which allows `logs:FilterLogEvents` on the account's host group and denies
   every other action, that read on any other group included. No line names the
   account's id, because the policy writes `*` in its place.
2. **One line a journal line.** Each line names the account, the line's UTC time
   and the unit that wrote it. An `ALARM` line `core.Alarm.from_line` reads
   prints its component, its cause, its reason and its row. Any other line it
   prints as the journal holds it, a line the shipper cut short included.
3. **Each journal line once.** The shipper writes each line at least once, with
   its journal cursor, so a cursor seen twice prints once.
4. **A bound.** A cause that repeats every few seconds for hours would hold the
   terminal, so it prints at most `LIMIT` events, the earliest, and then a line
   naming the time of the last one printed, to give as the next `--since`.
5. **What it cannot see.** A line reaches the group at the shipper's next pass,
   so a line a minute old may not be there yet, and the group keeps 30 days.
   The VM's own journal, as docs/what-a-person-runs.md's
   `#### Where an alarm's reason is read` says, is the fallback.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol

from ithildinruntime.adapters import LogEvent
from ithildinruntime.core import Account, Alarm, AlarmUnread

__all__ = [
    "LIMIT",
    "LOOKBACK",
    "PATTERN",
    "SINCE",
    "Lines",
    "alarm_explain",
    "group",
    "policy",
    "since_of",
]

# The form of `--since`, in UTC, as a page's time reads to the minute.
SINCE = "%Y-%m-%d %H:%M"
# How far back the command reads when no `--since` is given.
LOOKBACK = timedelta(hours=24)
# The most events one account prints before it stops and names where to go on from.
LIMIT = 500
# The shipper's events are JSON objects, whose `message` is the journal line. CloudWatch matches
# these two prefixes, and the command checks each line's prefix again with its space.
PATTERN = '{ ($.message = "ALARM*") || ($.message = "MONITORING*") }'
_PREFIXES = ("ALARM ", "MONITORING ")
_ACTION = "logs:FilterLogEvents"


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
    """Print each `ALARM` and `MONITORING` line of `place`'s host group from `since`. Returns 0.

    `LogsUnread` from the reader passes to the caller, which says it in a line.
    """
    start = int(since.timestamp() * 1000)
    found, cut = lines.events(start, PATTERN, LIMIT)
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
    since_text = since.strftime(SINCE)
    if not shown and not cut:
        say(f"{place.name} no alarm or monitoring line in {lines.group} since {since_text} UTC")
    for _, _, text in shown:
        say(text)
    if cut:
        last = max(event.timestamp for event in found)
        go_on = datetime.fromtimestamp(last / 1000, UTC).strftime(SINCE)
        say(
            f"{place.name} stopped after {LIMIT} events of {lines.group}, the last at "
            f'{_at(last)}. Run it again with --since "{go_on}" for the rest'
        )
    return 0


def since_of(text: str | None, now: datetime) -> datetime:
    """`--since` as a UTC time, or `LOOKBACK` before `now` with none. Raises `ValueError`."""
    if text is None:
        return now - LOOKBACK
    try:
        given = datetime.strptime(text.strip(), SINCE).replace(tzinfo=UTC)
    except ValueError:
        raise ValueError(
            f"--since {text!r} is not a UTC time as YYYY-MM-DD HH:MM, such as the page's"
        ) from None
    if given > now:
        raise ValueError(f"--since {text!r} is later than now, {now.strftime(SINCE)} UTC")
    return given
