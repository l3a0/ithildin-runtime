"""The forwarder on the host: each alarm line a runtime unit writes, paged to the push topic.

Every process but monitoring writes its alarm to the host's journal, as
`adapters/alerts.py` says, and holds no address of the push topic. The
forwarder runs once per host, beside the `OnFailure` handler, as an entry point
of the same image the workers run, so the line a release writes and the
forwarder that reads it ship together. #202 builds its unit.

1. **It reads the host's journal from where it left off.** It keeps the cursor
   of the last entry it handled in a file in memory-backed storage, which
   outlives a restart of its unit, so lines written while it was down are read
   when it starts. A reboot empties that storage, and it then reads from the
   start of the boot.
2. **It trusts the unit the journal records, not the line.** It forwards only
   entries whose `_SYSTEMD_UNIT`, which journald sets from the writer's cgroup
   and no process can choose, is one of the runtime's units, so a line another
   process writes cannot page. Its own unit is not among them, so its own
   output never feeds back into it. The page names the component by its unit.
3. **It pages each alarm through `adapters.ntfy.Pager`**, which pages a cause
   once and again at its interval. One forwarder serves every container of a
   host, so its collapse spans all of them.
4. **A line that starts `ALARM` and is not an alarm** pages as
   `FORWARDER_UNREAD`, naming the unit and none of the line, since the line
   is not of this release's form and could hold anything. So does a runtime
   unit's entry that reaches the forwarder with no text, since it could have
   been an alarm.
5. **A push the server refuses** writes `refused.json` beside the cursor,
   naming the cause, when the forwarder learned of the refusal by its own
   clock, the refused line's time and the answer, which monitoring reads before
   each dead-man ping, as `monitoring/ping.py` says. The line counts as
   handled, and the cause's next alarm tries again at its interval.
6. **Its count of pages a day** is kept beside the cursor too, so a restart of
   its unit does not start the day's count again.
7. **It beats while it makes progress.** It beats as it starts and then every
   `BEAT_EVERY` seconds, and skips the beat once one entry has been in hand for
   `STUCK_AFTER` seconds, as a worker's loop does with a hung handler. So a
   forwarder stuck in a push, or one that ended, stops beating, and the host's
   watchdog, which #202 points at it, kills it, its unit restarts it from its
   cursor, and its `OnFailure` handler pages where the restarts run out. A crash
   loop is caught by the unit's restart limit, not by the beat. Two cases the
   beat does not catch: a forwarder whose journal read stalls without ending
   reads as one waiting on a quiet host, and a push slower than its timeout per
   socket operation can hold a line past `STUCK_AFTER` and page it twice after
   the restart. #260's drills fire a line through it, and a line sent through it
   on a schedule is proposed on #268.

8. **It can send what waits and end.** Once the day's stop has ended the forwarder, a line
   the stop or shadow's evening step writes has no reader, and a VM that stops at the end of
   its hours takes its journal with it. So `ithildin-last-pages.service` runs
   `ithildin-forwarder --once` after each, which pages every line past the cursor and ends.
   It offers a refused page again until its time runs out, and fails where a line is left. Its
   unit's `OnFailure` handler pages the failure from the host, and systemd starts the unit
   again a minute later. Where the run's forwarder had a push refused, that page is not sent
   again and its marker ends with the VM, so this pages a `FORWARDER_REFUSED` of its own,
   offered again in the same way until the push server takes it.

The marker of a refused push holds the latest refusal and is never removed:
monitoring withholds its ping from that refusal until it has recorded a
withhold after it, and for an hour from that withhold, as `monitoring/ping.py`
says. Every file the
forwarder writes replaces the old one whole, and is never written through a
link planted in the state directory.

The forwarder needs four things of #202, which `07-deployment.md`'s
`## Where it runs` states.

1. Each runtime unit is named `ithildin-<component>[@<instance>].service`,
   which `RUNTIME_UNIT` reads.
2. Each container's standard error reaches the journal under its own unit,
   through the unit's own standard output or error.
3. A journal it reads from a mounted directory is mounted read-only, and its
   state directory is written by its own user alone. Its marker and its count
   are readable by its group, which holds monitoring's user and no other,
   because monitoring reads both through a read-only mount, and its cursor by
   its own user alone.
4. The host's watchdog reads its heartbeat file as it reads each worker's.

A journal that ends, or an entry with no cursor, with no time or not in JSON,
ends the process with an error. Its unit restarts it from the last cursor, and its own `OnFailure`
handler, which #202 builds, pages where the restarts run out.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from ithildinruntime.adapters.ntfy import DayCount, Pager, Refusal, Sent
from ithildinruntime.core import Alarm, AlarmUnread

from .alarms import FORWARDER_REFUSED, FORWARDER_UNREAD

__all__ = [
    "BEAT_EVERY",
    "ONCE_ENDS",
    "ONCE_WITHIN",
    "STUCK_AFTER",
    "RUNTIME_UNIT",
    "Entry",
    "FileDayCount",
    "Forwarder",
    "ForwarderState",
    "Journalctl",
    "JournalEnded",
    "NotSent",
    "entry_of",
    "runtime_component",
]

# Seconds between the forwarder's touches of its heartbeat file, and how long one entry may
# be in hand before it stops beating: past two pushes' 10-second timeouts, which urllib
# applies to each socket operation rather than to the whole call.
BEAT_EVERY = 10.0
STUCK_AFTER = 30.0
# The seconds `--once` may take before it ends with an error, short of the limit the unit that
# runs it sets on the container, in runtime/units.py.
ONCE_WITHIN = 90.0
# How long such a run may go on at all, where a push or the journal's reader hangs. It ends
# before the unit's own limit, whose code the unit reads as done for an older release.
ONCE_ENDS = ONCE_WITHIN + 5
# How long it waits before it offers the push server a refused page again.
ONCE_AGAIN = 5.0

# The runtime's units, one per component and an instance after an `@`, the log shipper's,
# which runs on the host and pages through this forwarder too, shadow's evening step after
# marketlake's sweep, and paper's overnight replay. The evening step's lines are paged by
# `--once` as each try ends. The replay's are read by a forwarder that later runs on the same VM,
# and a VM that ends first takes them with it, so the host's handler pages each failed try itself.
# The forwarder's own, `ithildin-forwarder.service`, is left out.
RUNTIME_UNIT = re.compile(
    r"ithildin-(supervisor|data|alpha|cost|risk|portfolio|execution|monitoring|shipper"
    r"|after-sweep|release-replay)"
    r"(?:@[A-Za-z0-9_.:-]+)?\.service"
)


class JournalEnded(Exception):
    """The journal reader stopped, or gave an entry that is not one."""


class NotSent(Exception):
    """A line that waited in the journal may have reached nobody."""


@dataclass(frozen=True)
class Entry:
    """One entry of the host's journal, as much of it as the forwarder reads."""

    cursor: str
    unit: str | None
    message: str | None
    at: datetime


def entry_of(record: object) -> Entry:
    """An entry from one object of `journalctl --output=json`, or `JournalEnded`."""
    if not isinstance(record, dict) or not isinstance(record.get("__CURSOR"), str):
        raise JournalEnded("the journal gave an entry with no cursor")
    unit = record.get("_SYSTEMD_UNIT")
    message = record.get("MESSAGE")
    if isinstance(message, list):
        # journalctl gives a message with a control character, or not in UTF-8, as its bytes.
        try:
            message = bytes(message).decode(errors="replace")
        except (TypeError, ValueError):
            message = None
    stamp = record.get("__REALTIME_TIMESTAMP")
    try:
        at = datetime.fromtimestamp(int(stamp) / 1_000_000, UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        raise JournalEnded("the journal gave an entry with no time") from None
    return Entry(
        record["__CURSOR"],
        unit if isinstance(unit, str) else None,
        message if isinstance(message, str) else None,
        at,
    )


def runtime_component(unit: str | None) -> str | None:
    """The component a runtime unit runs, or `None` for any other unit."""
    found = RUNTIME_UNIT.fullmatch(unit) if unit is not None else None
    return found.group(1) if found else None


class Journalctl:
    """The host's journal, read through `journalctl` after a cursor, and followed by default."""

    def __init__(
        self,
        command: Sequence[str] = ("journalctl",),
        directory: Path | None = None,
        follow: bool = True,
    ):
        self._command = tuple(command)
        self._directory = directory
        self._follow = follow

    def arguments(self, after: str | None) -> list[str]:
        args = [
            *self._command,
            "--output=json",
            # Without `--all`, journalctl writes `null` for a field of 4,096 bytes or more, its
            # name counted, so a long alarm would read as an entry with no text. Naming the two
            # fields `entry_of` reads keeps every other long field out. The cursor and the time
            # are always written.
            "--all",
            "--output-fields=MESSAGE,_SYSTEMD_UNIT",
            *(("--follow", "--no-tail") if self._follow else ()),
            "--no-pager",
            "--boot",
            # Only what a process wrote to its standard output or error, which is how every
            # runtime unit's line comes, in entries journald keeps under its `LineMax`. An entry
            # sent to journald's own socket can be hundreds of megabytes, and with `--all` the
            # forwarder would load it whole.
            "_TRANSPORT=stdout",
        ]
        # No `--unit=ithildin-*`: journalctl matches a pattern once, as it starts, against
        # the units the journal already names, so a worker whose first line comes after the
        # forwarder starts would never be read. CI's units check found it on a runner, where
        # the forwarder starts before the workers, as it does on the VM. `handle` keeps only
        # a runtime unit's lines, by the `_SYSTEMD_UNIT` journald sets.
        if self._directory is not None:
            args.append(f"--directory={self._directory}")
        if after is not None:
            args.append(f"--after-cursor={after}")
        return args

    def entries(self, after: str | None) -> Iterator[Entry]:
        with subprocess.Popen(self.arguments(after), stdout=subprocess.PIPE) as reader:
            assert reader.stdout is not None
            for raw in reader.stdout:
                try:
                    record = json.loads(raw)
                except ValueError:
                    raise JournalEnded("journalctl gave a line that is not JSON") from None
                yield entry_of(record)
            code = reader.wait()
        if not self._follow and code == 0:
            return
        raise JournalEnded(f"journalctl ended with exit code {code}")


# The cursor is the forwarder's alone. The marker and the count are readable by its group
# too, which holds monitoring's user and no other, since monitoring reads both and neither
# holds an address.
_OWNER_ONLY = 0o600
_GROUP_READS = 0o640


def _write(path: Path, text: str, mode: int = _OWNER_ONLY) -> None:
    """Replace `path` with `text` whole, so a crash leaves the old file or the new one.

    The part file is made afresh with `mode`, and never through a link planted in its place.
    """
    part = path.with_name(f".{path.name}.part")
    part.unlink(missing_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with open(part, "w", opener=lambda p, _: os.open(p, flags, mode)) as file:
        # The process's umask can take bits off `mode`, so the mode is set again whole.
        os.fchmod(file.fileno(), mode)
        file.write(text)
    os.replace(part, path)


class ForwarderState:
    """The forwarder's files in memory-backed storage: its cursor, its count and its marker."""

    def __init__(
        self, directory: Path, now: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        self.directory = directory
        self._now = now
        self._cursor = directory / "cursor"
        self.refused_file = directory / "refused.json"
        self.count_file = directory / "pages.json"
        self._told = directory / "told.json"

    def cursor(self) -> str | None:
        try:
            text = self._cursor.read_text().strip()
        except FileNotFoundError:
            return None
        return text or None

    def save_cursor(self, cursor: str) -> None:
        _write(self._cursor, cursor)

    def mark_refused(self, refusal: Refusal) -> None:
        """Write the latest refusal, timed by the forwarder's clock as it learned of it.

        `at` is when the push was refused, not the refused line's own time, which can
        be long before it while the forwarder catches up. So no withhold monitoring
        recorded before the refusal can read as one after it. `line_at` keeps the
        line's time for a person reading the journal.
        """
        body = {
            "cause": refusal.cause,
            "at": self._now().isoformat(),
            "line_at": refusal.at.isoformat(),
            "answer": refusal.answer,
        }
        _write(self.refused_file, json.dumps(body, sort_keys=True), _GROUP_READS)

    def refused_at(self) -> datetime | None:
        """When the latest refused push was, or `None` where no marker has been written.

        A marker that cannot be read or parsed raises, so its reader cannot take
        it for no refusal.
        """
        try:
            text = self.refused_file.read_text()
        except FileNotFoundError:
            return None
        at = datetime.fromisoformat(json.loads(text)["at"])
        if at.utcoffset() is None:
            raise ValueError("the marker of a refused push holds a time with no offset")
        return at

    def untold(self) -> bool:
        """Whether the marker holds a refusal `tell` has not copied."""
        return self._held(self.refused_file) != self._held(self._told)

    def tell(self) -> None:
        """Copy the marker, so the refusal it holds reads as told."""
        held = self._held(self.refused_file)
        if held is not None:
            _write(self._told, held)

    @staticmethod
    def _held(path: Path) -> str | None:
        try:
            return path.read_text(errors="replace")
        except FileNotFoundError:
            return None

    def count(self) -> FileDayCount:
        """The forwarder's count of pages a day, which monitoring reads through its group."""
        return FileDayCount(self.count_file, _GROUP_READS)

    def pages_on(self, day: date) -> int:
        """The pages the forwarder's count file says it sent on `day`, 0 where it holds none.

        A count file that cannot be read raises, through the one reader `FileDayCount` uses.
        """
        try:
            held, pages = _read_count(self.count_file)
        except FileNotFoundError:
            return 0
        return pages if held == day else 0


def _read_count(path: Path) -> tuple[date, int]:
    """The day and the pages a count file holds, raising on one that is absent or unreadable."""
    held = json.loads(path.read_text())
    return date.fromisoformat(held["day"]), int(held["pages"])


class FileDayCount(DayCount):
    """A `DayCount` kept in a file, so a restart keeps the day's count.

    The forwarder's count is written with `mode` 0o640, for monitoring to read,
    as `ForwarderState.count` builds it, and any other with the owner's alone.
    """

    def __init__(self, path: Path, mode: int = _OWNER_ONLY) -> None:
        self._path = path
        self._mode = mode
        try:
            super().__init__(*_read_count(path))
        except (OSError, ValueError, KeyError, TypeError):
            # A count that is absent or cannot be read starts at zero, which undercounts rather
            # than stops the forwarder.
            super().__init__()

    def add(self, day: date) -> int:
        pages = super().add(day)
        try:
            _write(self._path, json.dumps({"day": day.isoformat(), "pages": pages}), self._mode)
        except OSError:
            # The count kept in memory still crosses the warning's count, so the warning goes,
            # and only a restart undercounts.
            pass
        return pages


class Forwarder:
    """Reads the runtime's alarm lines from the journal and offers each to the pager."""

    def __init__(
        self,
        *,
        journal: Callable[[str | None], Iterable[Entry]],
        pager: Pager,
        state: ForwarderState,
        beat: Callable[[], None] = lambda: None,
        beat_every: float = BEAT_EVERY,
        stuck_after: float = STUCK_AFTER,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        record: Callable[[Alarm], None] = lambda alarm: None,
    ) -> None:
        self._journal = journal
        self._record = record
        self._pager = pager
        self._state = state
        self._beat = beat
        self._beat_every = beat_every
        self._stuck_after = stuck_after
        self._clock = clock
        self._sleep = sleep
        # When the entry in hand was taken, or None between entries.
        self._since: float | None = None

    def run(self) -> None:
        """Handle each entry after the saved cursor, saving the cursor after each one.

        It beats as it starts and every `beat_every` seconds until the journal ends,
        skipping each beat while one entry has been in hand for `stuck_after` seconds.
        """
        stop = threading.Event()

        def beat() -> None:
            since = self._since
            if since is not None and self._clock() - since >= self._stuck_after:
                return
            try:
                self._beat()
            except OSError:
                # A heartbeat file that cannot be touched reads as stopped, which pages.
                pass

        def beating() -> None:
            while not stop.wait(self._beat_every):
                beat()

        beat()

        beater = threading.Thread(target=beating, name="forwarder-beat", daemon=True)
        beater.start()
        try:
            for entry in self._journal(self._state.cursor()):
                self._since = self._clock()
                self.handle(entry)
                self._state.save_cursor(entry.cursor)
                self._since = None
        finally:
            stop.set()

    def once(self, within: float = ONCE_WITHIN) -> None:
        """Handle each entry that waits after the saved cursor, then end.

        A page the push server refuses is offered again every `ONCE_AGAIN` seconds. It raises
        `NotSent` where `within` seconds pass with a page or an entry left, so its unit fails
        and the host pages instead. The cursor then stays before what is left, for the next run.
        `run` goes on past a page the server refused, so where it left one this pages that too,
        and counts it as told only once the server took that page.
        """
        began = self._clock()
        untold = self._state.untold()
        try:
            self._send_waiting(began, within)
        finally:
            # A refusal of this run's own is offered again, here or by the next run, so it is
            # told of already.
            if not untold:
                self._state.tell()
        if untold:
            alarm = FORWARDER_REFUSED(
                "the push server refused a page during the run, and that page is not sent again"
            )
            try:
                self._record(alarm)
            except Exception:
                # The page below matters more than the line `ithildin alarm explain` reads.
                pass
            sent = self._pager.offer("forwarder", alarm, datetime.now(UTC))
            self._until_sent(sent, began, within)
            self._state.tell()

    def _send_waiting(self, began: float, within: float) -> None:
        # A line written while a refused page waits is past the end of the read in hand, so the
        # journal is read again until a read finds nothing.
        while self._send_read(began, within):
            pass

    def _send_read(self, began: float, within: float) -> bool:
        """Handle each entry of one read of the journal, and say whether it held any."""
        found = False
        for entry in self._journal(self._state.cursor()):
            found = True
            if self._clock() - began >= within:
                raise NotSent(f"lines still waited after {within:.0f} seconds")
            self._until_sent(self.handle(entry), began, within)
            self._state.save_cursor(entry.cursor)
        return found

    def _until_sent(self, sent: Sent | None, began: float, within: float) -> None:
        """Offer the last page again while the push server refuses it, for what time is left."""
        while sent is Sent.REFUSED:
            if self._clock() - began + ONCE_AGAIN >= within:
                raise NotSent(f"the push server still refused a page after {within:.0f} seconds")
            self._sleep(ONCE_AGAIN)
            sent = self._pager.again()

    def handle(self, entry: Entry) -> Sent | None:
        """Page one entry where it is a runtime unit's alarm, and say what became of it."""
        component = runtime_component(entry.unit)
        if component is None:
            return None
        if entry.message is None:
            alarm = self._unread(
                entry,
                f"an entry of {entry.unit} reached the forwarder with no text, so it may have "
                "been an alarm",
            )
        elif not entry.message.startswith("ALARM "):
            return None
        else:
            try:
                _, alarm = Alarm.from_line(entry.message)
                # The page's own text, which the push sends as UTF-8.
                f"{alarm.row}{alarm.step}{alarm.first}".encode()
            except (AlarmUnread, RecursionError, UnicodeEncodeError):
                # JSON nested thousands deep raises the second, and half of a character's
                # escape the third. Either, let out, would end the forwarder at this line
                # again after each restart.
                alarm = self._unread(
                    entry,
                    f"a line of {entry.unit} starts ALARM and is not an alarm of this release's "
                    "form, so the page shows none of it",
                )
        return self._pager.offer(component, alarm, entry.at)

    def _unread(self, entry: Entry, said: str) -> Alarm:
        """The forwarder's own alarm on an entry it cannot read, written to its own unit first.

        The page leaves the reason out, so the alarm is written whole as its own unit's `ALARM`
        line, which no forwarder pages.
        """
        alarm = FORWARDER_UNREAD(
            f"{said}. Read that unit's journal at {entry.at:%Y-%m-%dT%H:%M:%S}Z",
            scope=str(entry.unit),
        )
        try:
            self._record(alarm)
        except Exception:
            pass
        return alarm
