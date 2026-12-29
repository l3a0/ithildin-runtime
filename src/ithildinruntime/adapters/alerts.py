"""Where an alarm goes from a process that is not monitoring: one line in the host's journal.

Only monitoring and the host hold the address of the environment's push topic,
as `docs/halts-and-drills.md`'s `### What each environment drills as it
arrives` says. ntfy.sh takes a post to any topic name, so a container that can
reach it can post anywhere, and execution holds the broker key on paper and
live. So every other process writes its alarm to standard error, which the
host's journal keeps under its unit, and `runtime.forwarder` on the host reads
those lines and pages each.

1. **An alarm is one line.** `core.Alarm.line` writes it: `ALARM`, the
   component, and the alarm as one JSON object, with each line break in it
   turned into a space.
2. **A line is at most `LINE_BYTES` long.** journald splits a longer one than
   its `LineMax` into several entries, and none of them reads as an alarm. So a
   reason too long for the line is cut, and its last words say how many
   characters were left out. The cause, the row and the first command stay
   whole, so the page is the one the whole reason would have sent.
3. **A line that cannot be written raises.** The caller then knows the alarm
   went nowhere, as it would from a channel that refused it.
4. **`heartbeat` sends nothing.** Only monitoring pings the dead-man check,
   through `adapters.ntfy.NtfyAlerts`.

`RecordedAlerts` is the backtest's channel, which keeps each alarm and sends
nothing, as the `Alerts` column of 05-building-blocks.md's table of modes says.
"""

from __future__ import annotations

import sys
from bisect import bisect_right
from dataclasses import replace
from typing import TextIO

from ithildinruntime.core import Alarm

__all__ = ["LINE_BYTES", "LogAlerts", "RecordedAlerts"]

# The longest alarm line, in bytes, kept short of journald's default `LineMax` of 48 KiB, which
# the host's journal settings leave as it is.
LINE_BYTES = 40_000


def _checked(alarm: object) -> Alarm:
    if not isinstance(alarm, Alarm):
        raise TypeError(f"an alarm is a core.Alarm, not {type(alarm).__name__}")
    return alarm


def _size(line: str) -> int:
    """The bytes `line` takes on standard error, which escapes what UTF-8 cannot encode."""
    return len(line.encode(errors="backslashreplace"))


def _fitted(alarm: Alarm, component: str) -> str:
    """The alarm's line, with its reason cut where the line would pass `LINE_BYTES`."""
    line = alarm.line(component)
    if _size(line) <= LINE_BYTES:
        return line

    def cut(kept: int) -> str:
        left = len(alarm.reason) - kept
        said = f"{alarm.reason[:kept]} [cut to fit one journal line, {left} characters left out]"
        return replace(alarm, reason=said).line(component)

    # The most characters that fit, found by trying, since JSON writes some as several bytes.
    # Each takes at least one byte, so no more than `LINE_BYTES` of them can.
    tries = range(min(len(alarm.reason), LINE_BYTES))
    return cut(max(bisect_right(tries, LINE_BYTES, key=lambda kept: _size(cut(kept))) - 1, 0))


class LogAlerts:
    """An `Alerts` that writes each alarm as one journal line, to standard error by default."""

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
