"""The environment's push topic on ntfy, which pages once per cause and repeats while it lasts.

Every environment posts to ntfy's free public server, and a topic's name is its
only password. So the topic's address is a secret that enters no tracked file,
no page and no error text here. The host's provisioning step writes it to
memory-backed storage, and only the forwarder on the host and monitoring read
it, as `adapters/alerts.py` says.

**One page per cause.** A `Pager` keys each alarm by its `cause`, and holds,
in memory, when that cause began, when it was last seen and when it last paged.
One forwarder serves every container of a host, so one fault that every
component meets, such as a store that does not answer, pages once. A kind whose
faults in two components must page apart scopes its cause by the component, as
the receive loop's kinds do.

1. An alarm of a cause not seen for `Repeats.ends_after` pages at once.
2. One of a cause still going pages again once `Repeats.first` has passed
   since its last page, for the first `Repeats.first_for` of the cause, and
   once `Repeats.later` has passed after that. A cause that lasts a whole day
   then pages 27 times, 4 in its first hour and then once an hour.
3. Any other alarm is held. A held alarm counts as sent, so an `Alerts` that
   wraps the pager raises only on a push the server refused.

A repeat names how many alarms of the cause arrived since it began. When a
cause ends with alarms held, its own next alarm names how many were held and
never paged, if it comes within two hours of the cause's last alarm, after
which the count is forgotten. A second cause pages at once under its own key.
The keys live in memory, because a
machine holds no state and the store may be what is down. The price is that a
restart pages each cause again at once, which is the cheaper failure than a
dropped page.

**What a page says.** A push leaves the platform for a third-party channel,
so a page carries no order, position, quantity, price or account figure. Its
title names the environment and the alarm's kind, without the scope a cause
adds, since a scope can name an order or an instrument. Its body has the three
lines `docs/what-a-person-runs.md`'s `#### What an alarm says` asks for.

1. What happened, as the kind's row title, then the kind's fixed step where it
   has one. The alarm's reason, which names what this one call saw, never goes
   into the page. The host's journal holds it, on each `ALARM` line of a
   process the forwarder pages for and on a `MONITORING` line of monitoring's
   own, and a stored halt holds a halt's, which `ithildin halt explain` reads
   on the laptop.
2. The command to run first, with who may clear.
3. The alarm's row in `docs/halts-and-drills.md`.

A body longer than ntfy's 4,096 bytes is not shown as text, so the first line
is cut to fit and the second and third stay whole.

**The measure of load.** The public server takes about 250 messages a day from
one address, and answers 429 past it. The pager counts the pages it sends each
UTC day, and the page that brings the count to `Load.warn_at`, 75% of the
limit, is followed by one more that says the next cause may go unheard by name.

**A refused push.** A post the server answers with anything but 200, or does
not answer, is refused. The pager hands a `Refusal` to whoever built it, which
names the cause, the time and the answer, never the address, and counts the
cause as paged, so the next try waits for the cause's interval. The forwarder
writes it as a marker, timed by the forwarder's own clock as it learns of the
refusal, that monitoring reads before each dead-man ping.

**Monitoring's own channel.** `NtfyAlerts` is monitoring's `Alerts`, and its
`heartbeat` sends the dead-man ping `dead_man_ping` makes. Monitoring posts
from the forwarder's address, so its count is a `SummedDayCount`, which adds the
forwarder's pages, and the warning goes out once as the sum crosses
`Load.warn_at`.

**A ping that did not land.** healthchecks.io answers a ping it recorded with
200 and the body `OK`. It answers 200 with `OK (not found)` for an address that
names no check, and with `OK (rate limited)` for a check pinged more than 5
times a minute, and records neither. So `https_ping` returns the body's first
`PING_ANSWER_BYTES` beside the status, and `dead_man_ping` raises `PingRefused`
on any answer but 200 with `OK`. Its words name either of those two bodies, and
any other body by its length alone, since a server that is not healthchecks.io
could answer with anything, the address included.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum

from ithildinruntime.core import Alarm, Kind, PingRefused

__all__ = [
    "PAGE_BYTES",
    "PAGES_NEAR_LIMIT",
    "PING_ANSWER_BYTES",
    "RUNBOOK",
    "DayCount",
    "Load",
    "NtfyAlerts",
    "Page",
    "Pager",
    "PingPost",
    "PingRefused",
    "Post",
    "PushRefused",
    "Refusal",
    "Repeats",
    "Sent",
    "SummedDayCount",
    "dead_man_ping",
    "https_ping",
    "https_post",
    "monitoring_line",
    "page_of",
]

# ntfy's largest message shown as text, from its publishing docs' limits.
PAGE_BYTES = 4096
RUNBOOK = "https://github.com/l3a0/ithildin-runtime/blob/main/docs/halts-and-drills.md"
PAGES_NEAR_LIMIT = Kind(
    "channel.pages-near-limit",
    "Alarms of the alert channel",
    "Pages a day reach 75% of the push server's daily limit",
    step=(
        "Past the limit the server refuses each page, so the next cause may go unheard by name. "
        "Each refusal is recorded by the marker of a refused push, a claim with no sent record "
        "or a MONITORING line of the host's journal"
    ),
)

# Who posts and how: the address, the body, the headers, and the status the server answered.
# An error raised means no answer.
Post = Callable[[str, bytes, Mapping[str, str]], int]

# How the dead-man ping posts: the address, then the status and the body's first bytes.
# An error raised means no answer.
PingPost = Callable[[str], tuple[int, bytes]]

# The most of a ping's answer read. healthchecks.io's longest, `OK (rate limited)`, is 17 bytes.
PING_ANSWER_BYTES = 64
# The answers healthchecks.io's Pinging API gives with status 200 for a ping it did not record.
_NOT_RECORDED = (b"OK (not found)", b"OK (rate limited)")


@dataclass(frozen=True)
class Repeats:
    """When a cause that lasts pages again, and how long a silent cause lasts."""

    first: timedelta
    first_for: timedelta
    later: timedelta
    ends_after: timedelta


@dataclass(frozen=True)
class Load:
    """The server's daily limit from one address, and the count that pages that it nears."""

    limit: int
    warn_at: int


@dataclass(frozen=True)
class Page:
    title: str
    body: str


@dataclass(frozen=True)
class Refusal:
    """A push the server would not take: its cause, when, and the answer, with no address."""

    cause: str
    at: datetime
    answer: str


class PushRefused(Exception):
    """A page the push server would not take."""


class Sent(StrEnum):
    SENT = "sent"
    HELD = "held"
    REFUSED = "refused"


class DayCount:
    """The pages sent each UTC day, kept in memory. The forwarder keeps its own in a file."""

    def __init__(self, day: date | None = None, pages: int = 0) -> None:
        self._day = day
        self._pages = pages

    def add(self, day: date) -> int:
        """Count one page on `day`, and return the day's count so far."""
        if day != self._day:
            self._day, self._pages = day, 0
        self._pages += 1
        return self._pages


class SummedDayCount(DayCount):
    """A count of this process's pages that answers with another writer's pages added.

    Monitoring posts from the same address as the forwarder on its host, so both
    count against one daily limit. `others` gives the other writer's count for a
    day, and reads 0 where it cannot say.
    """

    def __init__(self, own: DayCount, others: Callable[[date], int]) -> None:
        super().__init__()
        self._own = own
        self._others = others

    def add(self, day: date) -> int:
        pages = self._own.add(day)
        try:
            more = int(self._others(day))
        except Exception:
            more = 0
        return pages + max(more, 0)


@dataclass
class _Cause:
    began: datetime
    seen: datetime
    paged: datetime
    since_page: int = 0
    alarms: int = 1


def anchor(heading: str) -> str:
    """A heading's anchor as GitHub forms it: lower case, punctuation dropped, spaces as hyphens."""
    return re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")


def _cut(text: str, room: int) -> str:
    """`text` cut to `room` bytes of UTF-8 with an ellipsis, on a character's edge."""
    data = text.encode()
    if len(data) <= room:
        return text
    return data[: max(room - 3, 0)].decode(errors="ignore") + "…"


def page_of(environment: str, component: str, alarm: Alarm, again: str = "") -> Page:
    """The page for one alarm, cut to `PAGE_BYTES` with its second and third lines whole.

    It reads the alarm's row title and fixed step, and never its reason or its
    cause's scope, so no order or position a reason names leaves the platform.
    """
    second = f"Run first: {alarm.first}. Who clears: {alarm.clears.value}."
    third = f'Row: "{alarm.row}" in {RUNBOOK}#{anchor(alarm.section)}'
    tail = f"\n{second}\n{third}"
    said = f"{alarm.row}. {alarm.step}" if alarm.step else alarm.row
    first = _cut(f"{environment} {component}: {said}{again}", PAGE_BYTES - len(tail.encode()))
    kind = alarm.cause.partition(":")[0]
    title = f"ithildin {environment}: {kind}".encode("ascii", "replace").decode()
    return Page(title[:200], f"{first}{tail}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Follows no redirect, which would turn the post into a GET and read as sent."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def https_post(address: str, body: bytes, headers: Mapping[str, str], timeout: float = 10.0) -> int:
    """Post `body` to `address`, and return the status the server answered, a redirect's too."""
    request = urllib.request.Request(address, data=body, headers=dict(headers), method="POST")
    try:
        with _OPENER.open(request, timeout=timeout) as answer:
            return int(answer.status)
    except urllib.error.HTTPError as error:
        return int(error.code)


def https_ping(address: str, timeout: float = 10.0) -> tuple[int, bytes]:
    """Post an empty body to `address`, and return the status and the answer's first bytes.

    It reads at most `PING_ANSWER_BYTES` of the answer, and follows no redirect,
    so a redirect reads as its own status, as `https_post`'s does.
    """
    request = urllib.request.Request(address, data=b"", method="POST")
    try:
        with _OPENER.open(request, timeout=timeout) as answer:
            return int(answer.status), answer.read(PING_ANSWER_BYTES)
    except urllib.error.HTTPError as error:
        return int(error.code), b""


class Pager:
    """Pages each alarm's cause once and again at its interval, through `post` to `address`."""

    def __init__(
        self,
        *,
        environment: str,
        address: str,
        post: Post,
        repeats: Repeats,
        load: Load,
        count: DayCount | None = None,
        refused: Callable[[Refusal], None] = lambda refusal: None,
        record: Callable[[Alarm], None] = lambda alarm: None,
    ) -> None:
        self._environment = environment
        self._record = record
        self._address = address
        self._post = post
        self._repeats = repeats
        self._load = load
        self._count = count if count is not None else DayCount()
        self._refused = refused
        self._causes: dict[str, _Cause] = {}
        # The page the push server last refused, for `again`, or None once one has gone.
        self._last: tuple[str, Alarm, datetime, str] | None = None
        # The count the last page brought the day to, so a count that jumps past the warning,
        # as a sum with another writer's can, still warns once.
        self._counted: tuple[date, int] | None = None

    def __repr__(self) -> str:
        # The address is the topic's only password, so no repr or log line shows it.
        return f"Pager({self._environment!r})"

    def offer(self, component: str, alarm: Alarm, at: datetime, hold: bool = True) -> Sent:
        """Page `alarm` now, or hold it as a repeat of a cause that paged within its interval.

        With `hold` false it pages whatever the interval, for a caller whose own
        record already decides that this page is due, as monitoring's claims do.
        """
        key = alarm.cause
        cause = self._causes.get(key)
        if cause is not None and at - cause.seen >= 2 * self._repeats.ends_after:
            # Past two hours a cause's held count is forgotten, whether or not `_forget` ran.
            cause = None
        if cause is None or at - cause.seen >= self._repeats.ends_after:
            self._forget(at)
            self._causes[key] = _Cause(began=at, seen=at, paged=at)
            held = (
                f". Before this, {cause.since_page} alarms of this cause from "
                f"{cause.paged:%Y-%m-%dT%H:%M}Z to {cause.seen:%Y-%m-%dT%H:%M}Z were held and "
                "not paged"
                if cause is not None and cause.since_page
                else ""
            )
            return self._send(component, alarm, at, held)
        cause.seen, cause.alarms = at, cause.alarms + 1
        young = at - cause.began < self._repeats.first_for
        interval = self._repeats.first if young else self._repeats.later
        if hold and at - cause.paged < interval:
            cause.since_page += 1
            return Sent.HELD
        again = (
            f". Repeated: {cause.alarms} alarms of this cause since "
            f"{cause.began:%Y-%m-%dT%H:%M}Z, {cause.since_page} of them held"
        )
        cause.paged, cause.since_page = at, 0
        return self._send(component, alarm, at, again)

    def again(self) -> Sent:
        """Post the last page once more, word for word, where the push server refused it."""
        if self._last is None:
            raise ValueError("no page was refused, so there is none to post again")
        return self._send(*self._last)

    def _forget(self, at: datetime) -> None:
        """Drop each cause that has ended, so a fault that keeps naming new causes holds no memory.

        A cause that ended with alarms held keeps its count until its own next alarm, which
        names them, or until twice `Repeats.ends_after` has passed.
        """
        ended = 2 * self._repeats.ends_after
        for key in [k for k, c in self._causes.items() if at - c.seen >= ended]:
            del self._causes[key]

    def _send(self, component: str, alarm: Alarm, at: datetime, again: str) -> Sent:
        sent = self._push(alarm.cause, page_of(self._environment, component, alarm, again), at)
        self._last = None if sent is Sent.SENT else (component, alarm, at, again)
        if sent is not Sent.SENT:
            return sent
        try:
            count = self._count.add(at.date())
        except Exception:
            # The page went, and a count that cannot be written changes that for no caller.
            return Sent.SENT
        if self._crossed(at.date(), count):
            near = PAGES_NEAR_LIMIT(
                f"{self._load.warn_at} pages went out today, of the push server's limit of about "
                f"{self._load.limit} a day from one address. Past the limit the server refuses "
                "each page, and each refusal is recorded by the marker of a refused push, a claim "
                "with no sent record or a MONITORING line of the host's journal"
            )
            try:
                # The page leaves the count out, so the alarm is written whole where its owner
                # reads it first.
                self._record(near)
            except Exception:
                pass
            try:
                near_sent = self._push(near.cause, page_of(self._environment, "channel", near), at)
            except Exception:
                # The page went. Only the forwarder's marker can raise here, since monitoring's
                # callback swallows its own fault. That one warning's refusal goes unmarked, the
                # price of not posting the page again, and a page refused past the limit marks
                # the refusal that withholds the ping.
                return Sent.SENT
            if near_sent is Sent.SENT:
                try:
                    self._count.add(at.date())
                except Exception:
                    pass
        return Sent.SENT

    def _crossed(self, day: date, count: int) -> bool:
        """Whether `count` is the first of `day` to reach the warning's count."""
        counted = self._counted
        before = counted[1] if counted is not None and counted[0] == day else count - 1
        self._counted = (day, count)
        return before < self._load.warn_at <= count

    def _push(self, cause: str, page: Page, at: datetime) -> Sent:
        headers = {"Title": page.title, "Priority": "high", "Tags": "warning"}
        try:
            status = self._post(self._address, page.body.encode(), headers)
        except Exception as error:
            # The type alone, since an error's words can carry the address.
            answer = f"no answer: {type(error).__name__}"
        else:
            if status == 200:
                return Sent.SENT
            answer = f"HTTP {status}"
        self._refused(Refusal(cause, at, answer))
        return Sent.REFUSED


def dead_man_ping(address: str, post: PingPost = https_ping) -> Callable[[], None]:
    """The ping of one healthchecks.io check, raising `PingRefused` on any answer but 200 `OK`.

    The address is the check's only password, so no error here shows it. A body
    is named only when it is one of the two healthchecks.io gives for a ping it
    did not record, and any other by its length as read, whitespace included.
    """

    def ping() -> None:
        try:
            status, body = post(address)
        except Exception as error:
            raise PingRefused(
                f"the heartbeat service gave no answer: {type(error).__name__}"
            ) from None
        if status != 200:
            raise PingRefused(f"the heartbeat service answered HTTP {status}")
        said = body.strip()
        if said == b"OK":
            return
        if said in _NOT_RECORDED:
            raise PingRefused(f"the heartbeat service answered HTTP 200 {said.decode()}")
        more = " or more" if len(body) >= PING_ANSWER_BYTES else ""
        raise PingRefused(
            f"the heartbeat service answered HTTP 200 with {len(body)} bytes{more} that are not OK"
        )

    return ping


def monitoring_line(alarm: Alarm) -> str:
    """The `MONITORING` line that keeps one of monitoring's alarms whole in the host's journal.

    It starts `MONITORING` rather than `ALARM`, since the forwarder pages each `ALARM` line of
    monitoring's unit and a page carries no reason.
    """
    said = {"alarm": alarm.cause, "reason": alarm.reason, "row": alarm.row}
    return "MONITORING " + json.dumps(said, ensure_ascii=False, sort_keys=True)


class NtfyAlerts:
    """Monitoring's `Alerts`: each alarm offered to a `Pager`, raising on a push refused.

    `heartbeat` sends the dead-man ping it is handed, and nothing where it is handed none.
    A page carries no alarm's reason, so `record` writes each alarm whole as one
    `MONITORING` line of the host's journal first, which is where a person reads the
    reason of monitoring's own alarms. The forwarder pages `ALARM` lines of monitoring's
    unit too, so the line starts `MONITORING`, which nothing pages.
    """

    def __init__(
        self,
        pager: Pager,
        now: Callable[[], datetime],
        component: str = "monitoring",
        ping: Callable[[], None] | None = None,
        *,
        record: Callable[[str], None],
    ):
        self._pager = pager
        self._now = now
        self._component = component
        self._ping = ping
        self._record = record

    def __repr__(self) -> str:
        return f"NtfyAlerts({self._pager!r})"

    def alarm(self, alarm: Alarm) -> None:
        self._offer(alarm, hold=True)

    def push(self, alarm: Alarm) -> None:
        """Page `alarm` now, never held as a repeat, raising `PushRefused` on a refused push.

        Monitoring's claims decide that a page is due, so a page they let through
        must be posted, or the claim's sent record would name a post that never
        happened.
        """
        self._offer(alarm, hold=False)

    def _offer(self, alarm: Alarm, hold: bool) -> None:
        if not isinstance(alarm, Alarm):
            raise TypeError(f"an alarm is a core.Alarm, not {type(alarm).__name__}")
        try:
            self._record(monitoring_line(alarm))
        except Exception:
            # A journal that cannot take the line changes no page.
            pass
        if self._pager.offer(self._component, alarm, self._now(), hold) is Sent.REFUSED:
            raise PushRefused(f"the push server refused the page of {alarm.cause}")

    def heartbeat(self) -> None:
        if self._ping is not None:
            self._ping()
