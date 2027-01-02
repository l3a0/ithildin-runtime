"""The forwarder on the host: which journal lines page, where it resumes, and what it keeps.

`runtime/forwarder.py` says what holds. A stand-in journal hands entries after
a cursor, as `journalctl --after-cursor` does, and a stand-in post records each
page, so no test reaches ntfy. One test reads the real journal, where the machine has one,
because what `journalctl` does with a long line is systemd's to say.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ithildinruntime.adapters import LogAlerts
from ithildinruntime.adapters.alerts import LINE_BYTES
from ithildinruntime.adapters.ntfy import Refusal, Sent
from ithildinruntime.core import Alarm, Kind
from ithildinruntime.runtime import entry
from ithildinruntime.runtime.alarms import FORWARDER_REFUSED
from ithildinruntime.runtime.forwarder import (
    ONCE_AGAIN,
    ONCE_WITHIN,
    Entry,
    FileDayCount,
    Forwarder,
    ForwarderState,
    Journalctl,
    JournalEnded,
    NotSent,
    entry_of,
    runtime_component,
)
from ithildinruntime.runtime.settings import SettingError, read_forwarder_settings

ADDRESS = "https://ntfy.example/secret-topic-name"
START = datetime(2026, 11, 27, 14, 0, tzinfo=UTC)
STALL = Kind("test.stall", "Alarms of the supervisor and the commands", "A stall")


def written(component: str, reason: str, kind: Kind = STALL) -> list[str]:
    """The lines `LogAlerts` writes for one alarm: one, and a second where its reason is cut."""
    stream = io.StringIO()
    LogAlerts(component, stream).alarm(kind(reason))
    return stream.getvalue().removesuffix("\n").split("\n")


def line(component: str, reason: str, kind: Kind = STALL) -> str:
    """The `ALARM` line `LogAlerts` writes for one alarm, as a worker would write it."""
    return written(component, reason, kind)[0]


class Journal:
    """A stand-in host journal: entries in order, each read after a cursor."""

    def __init__(self) -> None:
        self.entries: list[Entry] = []
        self.asked: list[str | None] = []

    def add(self, unit: str | None, message: str | None, seconds: int = 0) -> Entry:
        made = Entry(f"c{len(self.entries)}", unit, message, START + timedelta(seconds=seconds))
        self.entries.append(made)
        return made

    def __call__(self, after: str | None):
        self.asked.append(after)
        start = 0 if after is None else [e.cursor for e in self.entries].index(after) + 1
        yield from self.entries[start:]


class Topic:
    def __init__(self) -> None:
        self.bodies: list[str] = []
        self.status = 200

    def __call__(self, address, body, headers) -> int:
        assert address == ADDRESS
        self.bodies.append(body.decode())
        return self.status


@pytest.fixture
def settings_file(tmp_path: Path):
    topic = tmp_path / "topic"
    topic.write_text(f"{ADDRESS}\n")
    state = tmp_path / "state"
    state.mkdir()
    named = tmp_path / "forwarder.toml"
    named.write_text(f'environment = "shadow"\npush_topic = "{topic}"\nstate = "{state}"\n')
    return named


def forwarder(settings_file: Path, journal: Journal, topic: Topic) -> Forwarder:
    settings = read_forwarder_settings({"ITHILDIN_SETTINGS": str(settings_file)})
    made = entry.forwarder_for(settings, post=topic)
    made._journal = journal  # the stand-in journal in place of journalctl
    return made


@pytest.mark.parametrize(
    ("unit", "component"),
    [
        ("ithildin-supervisor.service", "supervisor"),
        ("ithildin-execution@shadow1-a.service", "execution"),
        ("ithildin-data.service", "data"),
        ("ithildin-monitoring@2.service", "monitoring"),
        ("ithildin-forwarder.service", None),
        ("ithildin-supervisor.service.d", None),
        ("xithildin-data.service", None),
        ("docker.service", None),
        ("init.scope", None),
        (None, None),
    ],
)
def test_only_the_runtimes_units_are_its_own(unit, component) -> None:
    assert runtime_component(unit) == component


def test_a_runtime_units_alarm_line_pages_naming_its_component_by_its_unit(settings_file) -> None:
    journal, topic = Journal(), Topic()
    journal.add("ithildin-execution@shadow1.service", line("supervisor", "a stall"))
    forwarder(settings_file, journal, topic).run()
    (body,) = topic.bodies
    assert body.startswith("shadow execution: A stall\n")
    assert 'Row: "A stall"' in body


@pytest.mark.parametrize(
    "unit", ["sshd.service", "ithildin-forwarder.service", "docker.service", "init.scope", None]
)
def test_an_alarm_line_from_any_other_unit_pages_nothing(settings_file, unit) -> None:
    journal, topic = Journal(), Topic()
    journal.add(unit, line("supervisor", "forged"))
    forwarder(settings_file, journal, topic).run()
    assert topic.bodies == []


def test_a_runtime_units_other_lines_page_nothing(settings_file) -> None:
    journal, topic = Journal(), Topic()
    journal.add("ithildin-data.service", "a traceback line")
    journal.add("ithildin-data.service", "")
    journal.add("ithildin-data.service", " ALARM data {}")
    forwarder(settings_file, journal, topic).run()
    assert topic.bodies == []


def test_a_line_that_starts_alarm_and_is_not_one_pages_naming_the_unit_alone(settings_file) -> None:
    journal, topic = Journal(), Topic()
    journal.add("ithildin-alpha.service", "ALARM alpha: the account arn:aws:iam::1:role/x said no")
    forwarder(settings_file, journal, topic).run()
    (body,) = topic.bodies
    # The unit and the time stay in the reason, which the page never carries.
    assert body.startswith(
        "shadow alpha: A line of a runtime unit that the forwarder cannot read\n"
    )
    assert "arn:aws" not in body and "said no" not in body


def test_one_cause_from_two_instances_of_a_host_pages_once(settings_file) -> None:
    journal, topic = Journal(), Topic()
    journal.add("ithildin-data@a.service", line("data", "S3 down at k1"))
    journal.add("ithildin-data@b.service", line("data", "S3 down at k2"), seconds=5)
    forwarder(settings_file, journal, topic).run()
    assert len(topic.bodies) == 1


def test_the_cursor_is_saved_after_each_entry(settings_file, tmp_path) -> None:
    journal, topic = Journal(), Topic()
    journal.add("sshd.service", "noise")
    journal.add("ithildin-data.service", line("data", "a stall"))
    forwarder(settings_file, journal, topic).run()
    assert (tmp_path / "state" / "cursor").read_text() == "c1"


def test_a_forwarder_started_again_reads_on_from_its_cursor(settings_file) -> None:
    journal, topic = Journal(), Topic()
    journal.add(
        "ithildin-data.service", line("data", "first", Kind("t.a", STALL.section, "A stall"))
    )
    forwarder(settings_file, journal, topic).run()
    # Written while the forwarder was down, and read once it starts again.
    journal.add(
        "ithildin-risk.service", line("risk", "second", Kind("t.b", STALL.section, "A stall"))
    )
    forwarder(settings_file, journal, topic).run()
    assert journal.asked == [None, "c0"]
    assert [b.split("\n")[0] for b in topic.bodies] == [
        "shadow data: A stall",
        "shadow risk: A stall",
    ]


def test_a_refused_push_writes_its_marker_with_no_address(settings_file, tmp_path) -> None:
    journal, topic = Journal(), Topic()
    topic.status = 429
    journal.add("ithildin-data.service", line("data", "a stall"))
    forwarder(settings_file, journal, topic).run()
    marker = (tmp_path / "state" / "refused.json").read_text()
    held = json.loads(marker)
    # `at` is the forwarder's own clock as it learned of the refusal, and `line_at` the line's.
    assert set(held) == {"cause", "at", "line_at", "answer"}
    assert (held["cause"], held["line_at"], held["answer"]) == (
        "test.stall",
        "2026-11-27T14:00:00+00:00",
        "HTTP 429",
    )
    assert datetime.fromisoformat(held["at"]) > datetime.fromisoformat(held["line_at"])
    assert "secret-topic-name" not in marker
    assert (tmp_path / "state" / "cursor").read_text() == "c0", "the line counts as handled"


def test_the_days_count_of_pages_outlives_a_restart(tmp_path) -> None:
    path = tmp_path / "pages.json"
    count = FileDayCount(path)
    day = START.date()
    assert [count.add(day), count.add(day)] == [1, 2]
    assert FileDayCount(path).add(day) == 3
    assert FileDayCount(path).add(day + timedelta(days=1)) == 1


def test_a_count_file_that_cannot_be_written_still_counts_in_memory(tmp_path) -> None:
    path = tmp_path / "pages.json"
    path.mkdir()
    count = FileDayCount(path)
    day = START.date()
    # The warning's count is still crossed, and only a restart undercounts.
    assert [count.add(day), count.add(day), count.add(day)] == [1, 2, 3]


@pytest.mark.parametrize("held", ["not json", '{"day": "x", "pages": 3}', "[]"])
def test_a_count_that_cannot_be_read_starts_at_zero(tmp_path, held) -> None:
    path = tmp_path / "pages.json"
    path.write_text(held)
    assert FileDayCount(path).add(START.date()) == 1


def test_the_cursor_is_the_owners_alone_and_monitoring_reads_the_rest(tmp_path) -> None:
    # A unit's umask of 077 would strip the group's read from a mode passed to open alone.
    old = os.umask(0o077)
    try:
        _the_state_files(tmp_path)
    finally:
        os.umask(old)


def _the_state_files(tmp_path) -> None:
    state = ForwarderState(tmp_path)
    state.save_cursor("c9")
    state.mark_refused(Refusal("x", START, "HTTP 429"))
    state.count().add(START.date())
    assert (tmp_path / "cursor").stat().st_mode & 0o077 == 0
    # Monitoring's user reads the marker and the count through the forwarder's group.
    for name in ("refused.json", "pages.json"):
        assert (tmp_path / name).stat().st_mode & 0o777 == 0o640
    assert ForwarderState(tmp_path).cursor() == "c9"
    (tmp_path / "none").mkdir()
    assert ForwarderState(tmp_path / "none").cursor() is None


def test_an_entry_reads_its_cursor_unit_message_and_time() -> None:
    made = entry_of(
        {
            "__CURSOR": "s=1;i=2",
            "_SYSTEMD_UNIT": "ithildin-data.service",
            "MESSAGE": [65, 76, 65, 82, 77, 32, 255],
            "__REALTIME_TIMESTAMP": "1764252000000000",
        }
    )
    assert made == Entry(
        "s=1;i=2", "ithildin-data.service", "ALARM �", datetime(2025, 11, 27, 14, 0, tzinfo=UTC)
    )


@pytest.mark.parametrize(
    "record",
    [{}, [], {"__CURSOR": 3}, {"__CURSOR": "c"}, {"__CURSOR": "c", "__REALTIME_TIMESTAMP": "x"}],
)
def test_an_entry_with_no_cursor_or_time_ends_the_reading(record) -> None:
    with pytest.raises(JournalEnded):
        entry_of(record)


def test_journalctl_is_asked_to_follow_this_boot_from_the_cursor() -> None:
    reader = Journalctl(directory=Path("/var/log/journal"))
    assert reader.arguments("s=1") == [
        "journalctl",
        "--output=json",
        "--all",
        "--output-fields=MESSAGE,_SYSTEMD_UNIT",
        "--follow",
        "--no-tail",
        "--no-pager",
        "--boot",
        "_TRANSPORT=stdout",
        "--directory=/var/log/journal",
        "--after-cursor=s=1",
    ]
    assert "--after-cursor" not in " ".join(Journalctl().arguments(None))
    # A unit pattern is matched once, at the start, so a worker that first writes after the
    # forwarder starts would never be read. `handle` filters by the unit journald records.
    assert not any(a.startswith(("--unit", "-u", "_SYSTEMD_UNIT")) for a in reader.arguments(None))


def test_a_journal_that_ends_ends_the_forwarder(tmp_path) -> None:
    script = tmp_path / "journal.py"
    record = {
        "__CURSOR": "c0",
        "_SYSTEMD_UNIT": "ithildin-data.service",
        "MESSAGE": "hello",
        "__REALTIME_TIMESTAMP": "1764252000000000",
    }
    script.write_text(f"import sys\nprint({json.dumps(json.dumps(record))})\nsys.exit(3)\n")
    reader = Journalctl(command=(sys.executable, str(script)))
    entries = reader.entries(None)
    assert next(entries).message == "hello"
    with pytest.raises(JournalEnded, match="exit code 3"):
        next(entries)


def test_a_journal_line_that_is_not_json_ends_the_reading(tmp_path) -> None:
    script = tmp_path / "journal.py"
    script.write_text("print('not json')\n")
    with pytest.raises(JournalEnded, match="not JSON"):
        next(Journalctl(command=(sys.executable, str(script))).entries(None))


def test_the_settings_read_the_address_and_never_show_it(tmp_path, settings_file) -> None:
    settings = read_forwarder_settings({"ITHILDIN_SETTINGS": str(settings_file)})
    assert settings.address == ADDRESS and settings.environment.name == "shadow"
    assert "secret-topic-name" not in repr(settings)
    (tmp_path / "topic").write_text("http://ntfy.example/secret-topic-name")
    with pytest.raises(SettingError) as refused:
        read_forwarder_settings({"ITHILDIN_SETTINGS": str(settings_file)})
    assert "no one https address" in str(refused.value)
    assert "secret-topic-name" not in str(refused.value)


def test_settings_with_no_state_directory_are_refused(tmp_path, settings_file) -> None:
    (tmp_path / "state").rmdir()
    with pytest.raises(SettingError, match="is not a directory"):
        read_forwarder_settings({"ITHILDIN_SETTINGS": str(settings_file)})


def test_settings_with_a_workers_key_are_refused(tmp_path, settings_file) -> None:
    settings_file.write_text(settings_file.read_text() + 'mirror = "/m"\n')
    with pytest.raises(SettingError, match="keys no reader knows"):
        read_forwarder_settings({"ITHILDIN_SETTINGS": str(settings_file)})


def test_the_forwarder_is_a_command_of_the_image() -> None:
    text = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
    assert 'ithildin-forwarder = "ithildinruntime.runtime.entry:forwarder_main"' in text


def test_a_held_repeat_from_the_journal_is_not_paged(settings_file) -> None:
    journal, topic = Journal(), Topic()
    for second in range(0, 600, 5):
        journal.add("ithildin-supervisor.service", line("supervisor", "a stall"), second)
    made = forwarder(settings_file, journal, topic)
    made.run()
    assert len(topic.bodies) == 1
    repeat = journal.add("ithildin-supervisor.service", line("supervisor", "x"), 601)
    assert made.handle(repeat) is Sent.HELD


# Round 1 of the review


def test_an_address_written_where_its_file_belongs_is_never_printed(
    tmp_path, settings_file, monkeypatch, capsys
) -> None:
    text = settings_file.read_text().replace(str(tmp_path / "topic"), ADDRESS)
    settings_file.write_text(text)
    monkeypatch.setenv("ITHILDIN_SETTINGS", str(settings_file))
    with pytest.raises(SystemExit) as ended:
        entry.forwarder_main()
    assert ended.value.code == entry.EXIT_SETTING
    err = capsys.readouterr().err
    assert "the file the key push_topic names cannot be read" in err
    assert "secret-topic-name" not in err and "ntfy.example" not in err


@pytest.mark.parametrize("held", [f"{ADDRESS}\nhttps://other/x", f"{ADDRESS} x", "ftp://a/b"])
def test_a_topic_file_that_holds_no_one_https_address_is_refused(
    tmp_path, settings_file, held
) -> None:
    (tmp_path / "topic").write_text(held)
    with pytest.raises(SettingError, match="holds no one https address") as refused:
        read_forwarder_settings({"ITHILDIN_SETTINGS": str(settings_file)})
    assert "secret-topic-name" not in str(refused.value)


def test_the_journal_and_heartbeat_keys_reach_the_forwarder(tmp_path, settings_file) -> None:
    beat = tmp_path / "beat"
    settings_file.write_text(
        settings_file.read_text() + f'journal = "/var/log/journal"\nheartbeat = "{beat}"\n'
    )
    settings = read_forwarder_settings({"ITHILDIN_SETTINGS": str(settings_file)})
    assert (settings.journal, settings.heartbeat) == (Path("/var/log/journal"), beat)
    made = entry.forwarder_for(settings, post=Topic())
    assert "--directory=/var/log/journal" in made._journal.__self__.arguments(None)
    made._journal = Journal()
    made.run()
    assert beat.exists(), "the forwarder beat as it started"


def test_the_forwarder_beats_while_it_runs(settings_file) -> None:
    import time

    beats: list[float] = []

    def slow(after):
        for n in range(5):
            time.sleep(0.05)
            yield Entry(f"c{n}", "sshd.service", "noise", START)

    settings = read_forwarder_settings({"ITHILDIN_SETTINGS": str(settings_file)})
    made = entry.forwarder_for(settings, post=Topic())
    made = Forwarder(
        journal=slow,
        pager=made._pager,
        state=made._state,
        beat=lambda: beats.append(time.monotonic()),
        beat_every=0.02,
    )
    made.run()
    assert len(beats) >= 3, beats


def test_a_state_write_that_fails_leaves_the_cursor_before_the_line(
    tmp_path, settings_file
) -> None:
    journal, topic = Journal(), Topic()
    journal.add("sshd.service", "noise")
    journal.add("ithildin-data.service", line("data", "a stall"), seconds=1)
    topic.status = 429
    made = forwarder(settings_file, journal, topic)

    def broken(refusal) -> None:
        raise OSError("the state directory is full")

    made._pager._refused = broken
    with pytest.raises(OSError):
        made.run()
    assert (tmp_path / "state" / "cursor").read_text() == "c0", "a restart reads the line again"


def test_the_forwarders_own_alarm_is_written_whole_to_its_own_unit_before_its_page(
    settings_file, capsys
) -> None:
    journal, topic = Journal(), Topic()
    journal.add("ithildin-alpha@b.service", "ALARM alpha: old form")
    forwarder(settings_file, journal, topic).run()
    written = capsys.readouterr().err.strip()
    component, alarm = Alarm.from_line(written)
    assert component == "forwarder" and alarm.cause == "forwarder.unread:ithildin-alpha@b.service"
    assert "ithildin-alpha@b.service" in alarm.reason and "2026-" in alarm.reason
    (body,) = topic.bodies
    assert "ithildin-alpha@b.service" not in body
    # The forwarder's own unit is not a runtime unit, so its line pages nothing.
    again, quiet = Journal(), Topic()
    again.add("ithildin-forwarder.service", written)
    forwarder(settings_file, again, quiet).run()
    assert quiet.bodies == []


def test_the_forwarders_warning_on_the_days_count_is_an_alarm_line_of_its_own_unit(
    settings_file, capsys, monkeypatch
) -> None:
    monkeypatch.setattr(entry, "PAGES_WARN_AT", 2)
    journal, topic = Journal(), Topic()
    # Two causes, so neither page is held as a repeat of the other.
    journal.add("ithildin-data.service", "ALARM data: old form")
    journal.add("ithildin-risk.service", "ALARM risk: old form", seconds=1)
    forwarder(settings_file, journal, topic).run()
    written = [Alarm.from_line(said) for said in capsys.readouterr().err.splitlines()]
    near = [alarm for component, alarm in written if alarm.cause == "channel.pages-near-limit"]
    assert all(component == "forwarder" for component, _ in written)
    assert len(near) == 1 and "2 pages went out today" in near[0].reason
    assert "2 pages went out today" not in topic.bodies[-1]


def test_two_units_unreadable_lines_page_apart(settings_file) -> None:
    journal, topic = Journal(), Topic()
    journal.add("ithildin-alpha.service", "ALARM alpha: old form")
    journal.add("ithildin-alpha@b.service", "ALARM alpha: old form", seconds=1)
    journal.add("ithildin-risk.service", "ALARM risk: old form", seconds=2)
    forwarder(settings_file, journal, topic).run()
    assert len(topic.bodies) == 3, "each unit's unreadable line is its own cause"


def test_a_link_planted_at_a_part_file_is_not_followed(tmp_path) -> None:
    target = tmp_path / "elsewhere"
    target.write_text("keep")
    (tmp_path / ".cursor.part").symlink_to(target)
    ForwarderState(tmp_path).save_cursor("c1")
    assert target.read_text() == "keep"
    assert (tmp_path / "cursor").read_text() == "c1"


def test_a_forwarder_stuck_in_a_push_stops_beating(settings_file) -> None:
    import threading
    import time

    beats: list[float] = []
    release = threading.Event()

    def hangs(address, body, headers) -> int:
        release.wait(5)
        return 200

    journal = Journal()
    journal.add("ithildin-data.service", line("data", "a stall"))
    settings = read_forwarder_settings({"ITHILDIN_SETTINGS": str(settings_file)})
    made = entry.forwarder_for(settings, post=hangs)
    made = Forwarder(
        journal=journal,
        pager=made._pager,
        state=made._state,
        beat=lambda: beats.append(time.monotonic()),
        beat_every=0.02,
        stuck_after=0.1,
    )
    runner = threading.Thread(target=made.run)
    runner.start()
    time.sleep(0.6)
    stuck = len(beats)
    time.sleep(0.3)
    # At most stuck_after / beat_every = 5 beats while the line is young, and the one at start.
    assert len(beats) == stuck and stuck <= 6, "no beat while one line has been in hand too long"
    release.set()
    runner.join(5)


def test_a_link_planted_between_the_unlink_and_the_open_is_refused(tmp_path, monkeypatch) -> None:
    target = tmp_path / "elsewhere"
    target.write_text("keep")
    real = Path.unlink

    def plant(self, missing_ok=False):
        real(self, missing_ok=missing_ok)
        self.symlink_to(target)

    monkeypatch.setattr(Path, "unlink", plant)
    with pytest.raises(OSError):
        ForwarderState(tmp_path).save_cursor("c1")
    assert target.read_text() == "keep"


@pytest.mark.parametrize("key", ["state", "environment"])
def test_a_key_holding_the_address_is_named_and_not_printed(tmp_path, settings_file, key) -> None:
    lines = [
        f'{key} = "{ADDRESS}"' if line.startswith(f"{key} =") else line
        for line in settings_file.read_text().splitlines()
    ]
    settings_file.write_text("\n".join(lines) + "\n")
    with pytest.raises(SettingError, match=f"the key {key}|the directory the key {key}") as refused:
        read_forwarder_settings({"ITHILDIN_SETTINGS": str(settings_file)})
    assert "secret-topic-name" not in str(refused.value)


def test_the_forwarder_beats_again_once_a_line_is_done(settings_file) -> None:
    import time

    beats: list[float] = []

    def quiet_after_one(after):
        yield Entry("c0", "ithildin-data.service", line("data", "a stall"), START)
        time.sleep(0.5)

    settings = read_forwarder_settings({"ITHILDIN_SETTINGS": str(settings_file)})
    made = entry.forwarder_for(settings, post=Topic())
    made = Forwarder(
        journal=quiet_after_one,
        pager=made._pager,
        state=made._state,
        beat=lambda: beats.append(time.monotonic()),
        beat_every=0.02,
        stuck_after=0.1,
    )
    started = time.monotonic()
    made.run()
    late = [b for b in beats if b - started > 0.3]
    assert len(late) >= 3, "a forwarder waiting on a quiet journal after a line still beats"


@pytest.mark.parametrize(
    "held",
    ['{"at": "2026-11-27T14:00:00"}', '{"cause": "c"}', "{not json", "[]", '{"at": 5}'],
    ids=["no offset", "no time", "not JSON", "a list", "a number for a time"],
)
def test_a_marker_monitoring_cannot_trust_raises_rather_than_reading_as_none(
    tmp_path, held
) -> None:
    state = ForwarderState(tmp_path)
    assert state.refused_at() is None
    state.refused_file.write_text(held)
    with pytest.raises((ValueError, KeyError, TypeError)):
        state.refused_at()


def test_a_refusal_is_marked_with_the_forwarders_clock_not_the_lines(tmp_path) -> None:
    # A forwarder catching up from its cursor refuses a line written long before, and the
    # marker must not read as older than a withhold monitoring recorded meanwhile.
    marked = START + timedelta(hours=2)
    state = ForwarderState(tmp_path, now=lambda: marked)
    state.mark_refused(Refusal("x", START, "HTTP 429"))
    assert state.refused_at() == marked
    held = json.loads(state.refused_file.read_text())
    assert held["line_at"] == START.isoformat()


def test_a_count_file_monitoring_cannot_read_raises_rather_than_reading_as_none(tmp_path) -> None:
    state = ForwarderState(tmp_path)
    assert state.pages_on(START.date()) == 0
    state.count_file.write_text("{not json")
    with pytest.raises(ValueError):
        state.pages_on(START.date())


# #977: a long alarm line, and an entry with no text

# journald's default `LineMax`, the length at which it splits a line into several entries.
LINE_MAX = 48 * 1024


def record(**fields: object) -> dict[str, object]:
    """One object of `journalctl --output=json`, as it writes an entry of data's unit."""
    return {
        "__CURSOR": "s=1;i=2",
        "__REALTIME_TIMESTAMP": "1764252000000000",
        "_SYSTEMD_UNIT": "ithildin-data.service",
        **fields,
    }


@pytest.mark.parametrize(
    "fields",
    [
        # What journalctl writes for a message of 4,088 bytes or more without `--all`.
        {"MESSAGE": None},
        {},
        # What it writes for an entry that holds the field twice.
        {"MESSAGE": ["ALARM data {}", "again"]},
    ],
)
def test_a_runtime_units_entry_with_no_text_pages(settings_file, capsys, fields) -> None:
    journal, topic = Journal(), Topic()
    journal.entries.append(entry_of(record(**fields)))
    forwarder(settings_file, journal, topic).run()
    (body,) = topic.bodies
    assert body.startswith("shadow data: A line of a runtime unit that the forwarder cannot read\n")
    # The unit and the time are on the forwarder's own line, which a person reads next.
    _, alarm = Alarm.from_line(capsys.readouterr().err.strip())
    assert alarm.cause == "forwarder.unread:ithildin-data.service"
    assert "with no text" in alarm.reason and "2025-11-27T14:00:00Z" in alarm.reason


@pytest.mark.parametrize("unit", ["sshd.service", "ithildin-forwarder.service", None])
def test_any_other_units_entry_with_no_text_pages_nothing(settings_file, unit) -> None:
    journal, topic = Journal(), Topic()
    journal.add(unit, None)
    forwarder(settings_file, journal, topic).run()
    assert topic.bodies == []


def test_a_reason_of_any_length_sends_the_page_a_short_one_does(settings_file) -> None:
    journal, topic = Journal(), Topic()
    counts = []
    for number, reason in enumerate(("x", "x" * 4_096, "é" * 100_000)):
        # Each of a cause of its own, so no page is held as a repeat.
        kind = Kind(f"test.long{number}", STALL.section, "A stall", step="Pull the kill switch")
        lines = written("execution", reason, kind)
        assert len(lines[0].encode()) < LINE_MAX, "journald keeps the line whole"
        counts.append(len(lines))
        for one in lines:
            journal.add("ithildin-execution@1.service", one)
    forwarder(settings_file, journal, topic).run()
    # The whole alarm that follows a cut one pages nothing of its own.
    assert counts == [1, 1, 2]
    assert len(topic.bodies) == 3 and len(set(topic.bodies)) == 1
    assert topic.bodies[0].startswith("shadow execution: A stall. Pull the kill switch\n")


def test_a_line_journald_split_still_pages(settings_file) -> None:
    # Only a cause this long is written past the bound, since the reason alone is cut.
    whole = line("data", "a stall", Kind("t." + "x" * 60_000, STALL.section, "A stall"))
    assert len(whole) > LINE_MAX
    journal, topic = Journal(), Topic()
    for at in range(0, len(whole), LINE_MAX):
        journal.add("ithildin-data.service", whole[at : at + LINE_MAX])
    forwarder(settings_file, journal, topic).run()
    (body,) = topic.bodies
    assert body.startswith("shadow data: A line of a runtime unit that the forwarder cannot read\n")


@pytest.mark.parametrize(
    "poison",
    [
        "ALARM data " + "[" * 47_000,
        *(
            Kind("t.x", STALL.section, **{"row": "A stall", "first": "true", field: "\udc80"})(
                "a stall"
            ).line("data")
            for field in ("row", "first", "step")
        ),
    ],
)
def test_a_line_that_would_end_the_forwarder_pages(settings_file, poison) -> None:
    journal, topic = Journal(), Topic()
    journal.add("ithildin-data.service", poison)
    journal.add("ithildin-alpha.service", line("alpha", "a stall"))
    forwarder(settings_file, journal, topic).run()
    assert [body.split("\n")[0] for body in topic.bodies] == [
        "shadow data: A line of a runtime unit that the forwarder cannot read",
        "shadow alpha: A stall",
    ]


def test_a_forwarder_that_cannot_write_its_own_line_still_pages(settings_file) -> None:
    def refuses(alarm: Alarm) -> None:
        raise OSError("standard error is closed")

    journal, topic = Journal(), Topic()
    journal.add("ithildin-data.service", None)
    made = forwarder(settings_file, journal, topic)
    made._record = refuses
    made.run()
    assert len(topic.bodies) == 1


def test_the_forwarders_own_line_is_bounded_as_any_other(capsys) -> None:
    entry._forwarder_line(STALL("x" * 100_000))
    assert capsys.readouterr().err.split("\n")[:2] == written("forwarder", "x" * 100_000)


def test_the_hosts_journal_keeps_the_longest_alarm_line_whole() -> None:
    assert LINE_BYTES < LINE_MAX
    for place in ("shadow", "paper"):
        folder = Path(__file__).resolve().parents[1] / "host" / place / "journald.conf.d"
        held = "".join(file.read_text() for file in folder.iterdir())
        assert "[Journal]" in held and "LineMax" not in held, "the default is what LINE_MAX says"


# CI's runners run the VM's own Ubuntu release, so its systemd. A machine with no journal skips.
_JOURNAL = Path("/run/systemd/journal/stdout").exists() and shutil.which("systemd-cat") is not None


@pytest.mark.skipif(
    not _JOURNAL and "GITHUB_ACTIONS" not in os.environ, reason="this machine runs no journald"
)
def test_the_real_journal_hands_over_a_long_alarm_whole(settings_file) -> None:
    mark = f"ithildin-test-{uuid.uuid4().hex}"

    def read(until: str, *drop: str) -> list[str | None]:
        # The forwarder's own arguments, on this test's entries alone.
        reader = Journalctl()
        args = [one for one in reader.arguments(None) if one not in drop]
        reader.arguments = lambda after: ["timeout", "60", *args, f"SYSLOG_IDENTIFIER={mark}"]
        found: list[str | None] = []
        for one in reader.entries(None):
            found.append(one.message)
            if one.message == until:
                break
        return found

    # An entry sent to journald's own socket, which bounds no field at `LineMax`. It is in the
    # journal before the lines below, and the forwarder's own read leaves it out.
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as journald:
        native = f"SYSLOG_IDENTIFIER={mark}\nMESSAGE=sent to the socket\n"
        journald.sendto(native.encode(), "/run/systemd/journal/socket")
    assert read("sent to the socket", "_TRANSPORT=stdout") == ["sent to the socket"]
    # The longest line the platform writes, one with a control character, which journalctl gives
    # as its bytes, and one no bound held, which journald splits.
    sent = [
        line("data", "é" * 100_000),
        line("data", f"a stall \x7f {'x' * 5_000}"),
        f"ALARM data {'x' * LINE_MAX}",
        "the last line",
    ]
    assert len(sent[0].encode()) > LINE_BYTES - 2 and "\x7f" in sent[1]
    subprocess.run(
        ["systemd-cat", f"--identifier={mark}"],
        input="".join(f"{one}\n" for one in sent).encode(),
        check=True,
        timeout=30,
    )

    got = read(sent[-1])
    assert got[:2] == sent[:2]
    assert got[2] == sent[2][:LINE_MAX] and got[3] == sent[2][LINE_MAX:]
    # Without `--all` the same entries come with no text, which is the fault #977 names.
    assert read(sent[-1], "--all")[:3] == [None, None, None]
    journal, topic = Journal(), Topic()
    journal.add("ithildin-data.service", got[0])
    forwarder(settings_file, journal, topic).run()
    assert [body.split("\n")[0] for body in topic.bodies] == ["shadow data: A stall"]


# The lines that wait once the run's forwarder has stopped, for #1008


def test_once_pages_every_waiting_line_from_the_cursor_and_ends(settings_file, tmp_path) -> None:
    journal, topic = Journal(), Topic()
    journal.add("ithildin-data.service", line("data", "paged before the stop"))
    forwarder(settings_file, journal, topic).run()
    journal.add("sshd.service", "noise")
    journal.add(
        "ithildin-after-sweep.service",
        line("execution", "a try halted", Kind("test.halt", "Alarms of execution", "A halt")),
    )
    forwarder(settings_file, journal, topic).once()
    assert len(topic.bodies) == 2
    assert topic.bodies[1].startswith("shadow after-sweep: A halt\n")
    # The morning's forwarder, or the next try's, reads on from there and pages nothing twice.
    assert (tmp_path / "state" / "cursor").read_text() == "c2"


class Waits:
    """A clock that only a wait moves, and that runs `then` as its `at`th wait ends."""

    def __init__(self, at: int = 0, then=lambda: None) -> None:
        self.now, self.waits, self.at, self.then = 0.0, 0, at, then

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.waits += 1
        if self.waits == self.at:
            self.then()


def two_waiting(settings_file, clock: Waits) -> tuple[Forwarder, Topic, Journal]:
    journal, topic = Journal(), Topic()
    for n in range(2):
        journal.add(
            "ithildin-data.service",
            line("data", "x", Kind(f"test.k{n}", "Alarms of data", f"X{n}")),
        )
    made = forwarder(settings_file, journal, topic)
    made._clock, made._sleep = clock, clock.sleep
    topic.status = 429
    return made, topic, journal


def test_once_offers_a_refused_page_again_until_it_goes(settings_file, tmp_path) -> None:
    clock = Waits(at=3, then=lambda: setattr(topic, "status", 200))
    made, topic, journal = two_waiting(settings_file, clock)
    made.once()
    # Refused three times and sent on the fourth.
    assert [body.split("\n")[0] for body in topic.bodies] == ["shadow data: X0"] * 4 + [
        "shadow data: X1"
    ]
    assert clock.now == 3 * ONCE_AGAIN
    assert (tmp_path / "state" / "cursor").read_text() == "c1"
    # Both pages count, the one that went on a later offer included.
    assert ForwarderState(tmp_path / "state").pages_on(START.date()) == 2


def test_a_forwarder_waits_by_the_clock_between_offers(settings_file) -> None:
    made = forwarder(settings_file, Journal(), Topic())
    assert made._sleep is time.sleep and made._clock is time.monotonic


def test_once_keeps_to_its_time_over_every_page(settings_file) -> None:
    clock = Waits(at=10, then=lambda: setattr(topic, "status", 200))
    made, topic, _ = two_waiting(settings_file, clock)
    sent = topic.__class__.__call__

    def first_only(address, body, headers) -> int:
        answer = sent(topic, address, body, headers)
        if answer == 200:
            topic.status = 429
        return answer

    made._pager._post = first_only
    with pytest.raises(NotSent, match="after 90 seconds"):
        made.once()
    assert 10 * ONCE_AGAIN < clock.now < ONCE_WITHIN


def test_once_offers_a_refused_repeat_word_for_word(settings_file) -> None:
    journal, topic = Journal(), Topic()
    for minute in (0, 1, 61):
        journal.add(
            "ithildin-data.service",
            line("data", "x", Kind("test.early", "A", "Early")),
            seconds=60 * minute,
        )
    clock = Waits(at=1, then=lambda: setattr(topic, "status", 200))
    made = forwarder(settings_file, journal, topic)
    made._clock, made._sleep = clock, clock.sleep
    sent, seen = topic.__class__.__call__, []

    def second_refused(address, body, headers) -> int:
        seen.append(body)
        topic.status = 429 if len(seen) == 2 else 200
        return sent(topic, address, body, headers)

    made._pager._post = second_refused
    made.once()
    assert len(seen) == 3 and "Before this, 1 alarms" in topic.bodies[1]
    assert topic.bodies[1] == topic.bodies[2]


def test_once_reads_on_to_a_line_written_while_a_page_waited(settings_file, tmp_path) -> None:
    def mend() -> None:
        topic.status = 200
        journal.add("ithildin-data.service", line("data", "x", Kind("test.late", "A", "Late")))

    made, topic, journal = two_waiting(settings_file, Waits(at=1, then=mend))
    read = made._journal
    # journalctl without `--follow` ends at the last line there was as it started.
    made._journal = lambda after: iter(list(read(after)))
    made.once()
    assert topic.bodies[-1].startswith("shadow data: Late")
    assert (tmp_path / "state" / "cursor").read_text() == "c2"


def test_once_pages_that_the_run_had_a_page_refused(settings_file) -> None:
    journal, topic = Journal(), Topic()
    journal.add("ithildin-data.service", line("data", "x", Kind("test.early", "A", "Early")))
    topic.status = 429
    forwarder(settings_file, journal, topic).run()
    topic.status, topic.bodies = 200, []
    journal.add("ithildin-data.service", line("data", "x", Kind("test.late", "A", "Late")))
    sending, written = forwarder(settings_file, journal, topic), []
    sending._record = written.append
    sending.once()
    # `ithildin alarm explain` reads the reason from this line.
    assert [(alarm.cause, alarm.reason) for alarm in written] == [
        (
            "forwarder.refused",
            "the push server refused a page during the run, and that page is not sent again",
        )
    ]
    # It sent what waited first, and the next run has nothing to tell.
    told = ["shadow data: Late", f"shadow forwarder: {FORWARDER_REFUSED.row}"]
    assert [body.split("\n")[0] for body in topic.bodies] == told
    forwarder(settings_file, journal, topic).once()
    assert len(topic.bodies) == 2
    # A later refusal is told of in its turn.
    journal.add("ithildin-data.service", line("data", "x", Kind("test.later", "A", "Later")))
    topic.status = 429
    forwarder(settings_file, journal, topic).run()
    topic.status, topic.bodies = 200, []
    forwarder(settings_file, journal, topic).once()
    assert [FORWARDER_REFUSED.row in body for body in topic.bodies] == [True]


def test_a_send_that_dies_on_the_page_of_a_refusal_leaves_it_to_the_next_run(settings_file) -> None:
    made, topic, journal = two_waiting(settings_file, Waits())
    made.run()

    answers = iter([429])

    def dies(address, body, headers) -> int:
        """Refuses the page, then dies as it is offered again."""
        for answer in answers:
            return answer
        raise SystemExit("killed")

    dying = forwarder(settings_file, journal, topic)
    dying._sleep = lambda seconds: None
    dying._pager._post = dies
    with pytest.raises(SystemExit):
        dying.once()
    topic.status, topic.bodies = 200, []
    forwarder(settings_file, journal, topic).once()
    assert [FORWARDER_REFUSED.row in body for body in topic.bodies] == [True]


def test_once_keeps_to_its_time_over_every_read(settings_file) -> None:
    """A unit that writes a line for as long as the send reads does not hold it past its time."""
    journal, topic, clock = Journal(), Topic(), Waits()

    def another(after) -> object:
        clock.sleep(ONCE_AGAIN)
        journal.add("ithildin-data.service", "noise")
        return iter(list(read(after)))

    made = forwarder(settings_file, journal, topic)
    read, made._journal, made._clock = made._journal, another, clock
    with pytest.raises(NotSent, match="still waited after 90 seconds"):
        made.once()
    assert clock.now == ONCE_WITHIN


def test_a_refusal_of_its_own_is_no_earlier_one(settings_file) -> None:
    made, topic, journal = two_waiting(settings_file, Waits())
    with pytest.raises(NotSent, match="still refused"):
        made.once()
    topic.status, topic.bodies = 200, []
    forwarder(settings_file, journal, topic).once()
    assert not [body for body in topic.bodies if FORWARDER_REFUSED.row in body]


def test_a_run_that_cannot_send_leaves_the_earlier_refusal_to_the_next(settings_file) -> None:
    made, topic, journal = two_waiting(settings_file, Waits())
    made.run()
    journal.add("ithildin-data.service", line("data", "x", Kind("test.late", "A", "Late")))
    with pytest.raises(NotSent, match="still refused"):
        made.once()
    topic.status, topic.bodies = 200, []
    forwarder(settings_file, journal, topic).once()
    assert FORWARDER_REFUSED.row in topic.bodies[-1]


def test_a_refusal_is_told_of_only_once_the_server_takes_that_page(settings_file) -> None:
    """A push server down from the run's refusal until after the last send of it all."""
    made, topic, journal = two_waiting(settings_file, Waits())
    made.run()
    for _ in range(2):
        waits = forwarder(settings_file, journal, topic)
        clock = Waits()
        waits._clock, waits._sleep = clock, clock.sleep
        with pytest.raises(NotSent, match="still refused"):
            waits.once()
        assert ONCE_WITHIN - 2 * ONCE_AGAIN <= clock.now < ONCE_WITHIN
    topic.status, topic.bodies = 200, []
    forwarder(settings_file, journal, topic).once()
    assert [FORWARDER_REFUSED.row in body for body in topic.bodies] == [True]


def test_each_refusal_of_a_page_offered_again_moves_the_marker(settings_file, tmp_path) -> None:
    made, topic, _ = two_waiting(settings_file, Waits())
    times = []
    marked = made._pager._refused
    made._pager._refused = lambda refusal: (times.append(refusal), marked(refusal))[1]
    with pytest.raises(NotSent):
        made.once()
    assert len(times) == len(topic.bodies) > 2


def test_once_fails_where_a_page_is_still_refused_and_leaves_it_for_the_next_run(
    settings_file, tmp_path
) -> None:
    clock = Waits()
    made, topic, journal = two_waiting(settings_file, clock)
    with pytest.raises(NotSent, match="still refused a page after 90 seconds"):
        made.once()
    assert ONCE_WITHIN - 2 * ONCE_AGAIN <= clock.now < ONCE_WITHIN
    # The cursor stays before the refused line, so the next run starts at it.
    assert not (tmp_path / "state" / "cursor").exists()
    topic.status, topic.bodies = 200, []
    forwarder(settings_file, journal, topic).once()
    assert len(topic.bodies) == 2


def test_once_fails_where_its_time_runs_out_and_keeps_its_place(settings_file, tmp_path) -> None:
    journal, topic = Journal(), Topic()
    for _ in range(3):
        journal.add("sshd.service", "noise")
    made = forwarder(settings_file, journal, topic)
    ticks = iter([0.0, 1.0, 90.0])
    made._clock = lambda: next(ticks)
    with pytest.raises(NotSent, match="still waited after 90 seconds"):
        made.once()
    assert (tmp_path / "state" / "cursor").read_text() == "c0"


@pytest.mark.parametrize("code", [0, 3])
def test_a_journal_read_once_ends_cleanly_only_where_journalctl_did(tmp_path, code) -> None:
    script = tmp_path / "journal.py"
    script.write_text(f"import sys\nsys.exit({code})\n")
    reader = Journalctl(command=(sys.executable, str(script)), follow=False)
    assert "--follow" not in reader.arguments(None) and "--boot" in reader.arguments(None)
    if code == 0:
        assert list(reader.entries(None)) == []
    else:
        with pytest.raises(JournalEnded, match="exit code 3"):
            list(reader.entries(None))


def test_the_command_reads_once_only_when_told(settings_file, monkeypatch) -> None:
    seen: list[str] = []

    class Stub:
        def __init__(self, follow: bool) -> None:
            self.follow = follow

        def run(self) -> None:
            seen.append(f"run {self.follow}")

        def once(self) -> None:
            seen.append(f"once {self.follow}")
            raise NotSent("the push server still refused a page after 90 seconds")

    monkeypatch.setenv("ITHILDIN_SETTINGS", str(settings_file))
    monkeypatch.setattr(entry, "forwarder_for", lambda settings, follow=True: Stub(follow))
    monkeypatch.setattr(sys, "argv", ["ithildin-forwarder"])
    entry.forwarder_main()
    monkeypatch.setattr(sys, "argv", ["ithildin-forwarder", "--once"])
    # An end that is no success fails the unit, whose `OnFailure` handler pages.
    with pytest.raises(SystemExit, match="still refused a page") as ended:
        entry.forwarder_main()
    assert ended.value.code not in (0, None)
    assert seen == ["run True", "once False"]


def test_once_ends_with_an_error_where_a_push_hangs_past_every_limit(settings_file) -> None:
    # The unit's own limit ends it with 124, which the unit reads as done, so the run has to
    # end itself first and with another code.
    program = (
        "import sys, time\n"
        "from ithildinruntime.runtime import entry\n"
        "class Hung:\n"
        "    def once(self):\n"
        "        try:\n"
        "            time.sleep(60)\n"
        "        except BaseException:\n"
        "            time.sleep(60)\n"
        "entry.forwarder_for = lambda settings, follow=True: Hung()\n"
        "entry.ONCE_ENDS = 0.5\n"
        "sys.argv = ['ithildin-forwarder', '--once']\n"
        "entry.forwarder_main()\n"
    )
    ended = subprocess.run(
        [sys.executable, "-c", program],
        env={**os.environ, "ITHILDIN_SETTINGS": str(settings_file)},
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert ended.returncode == 1
    assert "a line may have paged nobody" in ended.stderr
