"""Where an alarm goes from a process that is not monitoring: one line in the host's journal.

Only monitoring and the host hold the address of the environment's push topic,
as `docs/halts-and-drills.md`'s `### What each environment drills as it
arrives` says. ntfy.sh takes a post to any topic name, so a container that can
reach it can post anywhere, and execution holds the broker key on paper and
live. So every other process writes its alarm to standard error, which the
host's journal keeps under its unit, and `runtime.forwarder` on the host reads
those lines and pages each.

1. **An alarm is one `ALARM` line.** `core.Alarm.line` writes it: `ALARM`, the
   component, and the alarm as one JSON object, with each line break in it
   turned into a space.
2. **A reason too long for one journal line is cut on it.** journald splits a
   line longer than its `LineMax` into several entries, and none of them reads
   as an alarm. So where the line would pass `LINE_BYTES`, the middle of its
   reason is cut out, with the number of characters cut said in its place. The
   cut takes the letters, digits and key characters at each of its edges too, up
   to 40, so it leaves no part of a credential that the log shipper, which
   withholds by shape, would not know. The
   end stays, because a reason names the step a person takes last. The cause,
   the row and the first command stay whole, so the page is the one the whole
   reason would have sent. The line after it starts `WHOLE ALARM` and holds
   the alarm whole, in as many entries as journald splits it into, so no text
   is lost. None of them pages, unless the split falls right before an
   `ALARM ` within the reason, which pages as a line the forwarder cannot
   read. A line that no cut of its reason brings under `LINE_BYTES` is written
   as it is, and where journald splits it, the forwarder pages it as one it
   cannot read.
3. **A line that cannot be written raises.** The caller then knows the alarm
   went nowhere, as it would from a channel that refused it.
4. **`heartbeat` sends nothing.** Only monitoring pings the dead-man check,
   through `adapters.ntfy.NtfyAlerts`.

`RecordedAlerts` is the backtest's channel, which keeps each alarm and sends
nothing, as the `Alerts` column of 05-building-blocks.md's table of modes says.
"""

from __future__ import annotations

import re
import sys
from bisect import bisect_right
from dataclasses import replace
from typing import TextIO

from ithildinruntime.core import Alarm

__all__ = ["LINE_BYTES", "REASON_END", "LogAlerts", "RecordedAlerts"]

# The longest alarm line, in bytes, kept short of journald's default `LineMax` of 48 KiB, which
# the host's journal settings leave as it is.
LINE_BYTES = 40_000

# The characters kept from the end of a reason that is cut.
REASON_END = 2_000

# What a cut takes at each edge: `SPLIT_EDGE` characters of `SECRET_SHAPED`'s alphabet in
# host/ithildin_provision.py, which tests/test_shipper.py holds equal.
_EDGE = 40
_KEY = r"[A-Za-z0-9+/=_%\\-]*"


def _checked(alarm: object) -> Alarm:
    if not isinstance(alarm, Alarm):
        raise TypeError(f"an alarm is a core.Alarm, not {type(alarm).__name__}")
    return alarm


def _size(line: str) -> int:
    """The bytes `line` takes on standard error, which escapes what UTF-8 cannot encode."""
    return len(line.encode(errors="backslashreplace"))


def _fitted(alarm: Alarm, component: str) -> str:
    """The alarm's line, and where its reason had to be cut to fit, the whole alarm after it."""
    line = alarm.line(component)
    if _size(line) <= LINE_BYTES:
        return line
    start, end = alarm.reason[:-REASON_END], alarm.reason[-REASON_END:]
    end = re.sub(rf"\A{_KEY}", "", end[:_EDGE]) + end[_EDGE:]

    def cut(kept: int) -> str:
        edge = max(kept - _EDGE, 0)
        head = start[:edge] + re.sub(rf"{_KEY}\Z", "", start[edge:kept])
        gone = len(alarm.reason) - len(head) - len(end)
        said = f"{gone} characters cut here to fit one journal line"
        said = f"{head} [{said}, and the next line holds the whole alarm] {end}"
        return replace(alarm, reason=said).line(component)

    # The most characters of the start that fit, found by trying, since JSON writes some as
    # several bytes. No more than `LINE_BYTES` are tried, so a huge reason is cut as fast.
    tries = range(min(len(start), LINE_BYTES))
    fits = bisect_right(tries, LINE_BYTES, key=lambda kept: _size(cut(kept)))
    return f"{cut(fits - 1)}\nWHOLE {line}" if fits else line


class LogAlerts:
    """An `Alerts` that writes each alarm to the journal, through standard error by default."""

    def __init__(self, component: str, stream: TextIO | None = None) -> None:
        self._component = component
        self._stream = stream

    def alarm(self, alarm: Alarm) -> None:
        stream = self._stream if self._stream is not None else sys.stderr
        stream.write(f"{_fitted(_checked(alarm), self._component)}\n")
        stream.flush()

    def push(self, alarm: Alarm) -> None:
        """The same as `alarm`, since a journal line is never held as a repeat."""
        self.alarm(alarm)

    def heartbeat(self) -> None:
        pass


class RecordedAlerts:
    """An `Alerts` that keeps each alarm in `alarms` and sends nothing."""

    def __init__(self) -> None:
        self.alarms: list[Alarm] = []

    def alarm(self, alarm: Alarm) -> None:
        self.alarms.append(_checked(alarm))

    def push(self, alarm: Alarm) -> None:
        """The same as `alarm`, since this channel holds no repeat."""
        self.alarm(alarm)

    def heartbeat(self) -> None:
        pass
