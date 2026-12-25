"""The restart cap in host/ithildin_host.py's failure handler, for #648.

A component the order path depends on that crash-loops across its instances halts
trading for the session, by storing the run's halt and a record of the cap. These
tests drive the handler with a fake systemd and the folder store CI keeps in place
of S3. scripts/units_check.py drives the same handler under real systemd.
"""

from __future__ import annotations

import importlib.util
import inspect
import io
import json
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ithildinruntime.adapters import LogAlerts
from ithildinruntime.core.codec import decode, encode
from ithildinruntime.core.keys import run_cap_key, run_halt_key
from ithildinruntime.core.runs import CapReached, RunHalt
from ithildinruntime.execution.alarms import SWITCH_NOT_DONE
from ithildinruntime.runtime import entry, units
from ithildinruntime.runtime.deployment import ENVIRONMENTS
from ithildinruntime.runtime.forwarder import Entry
from ithildinruntime.runtime.settings import read_forwarder_settings

ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("ithildin_host", ROOT / "host" / "ithildin_host.py")
assert _SPEC is not None and _SPEC.loader is not None
host = sys.modules.get("ithildin_host") or importlib.util.module_from_spec(_SPEC)
if "ithildin_host" not in sys.modules:
    sys.modules["ithildin_host"] = host
    _SPEC.loader.exec_module(host)

RUN = "2026-12-09"
BOOT = "6f1c2d3e-4a5b-4c6d-8e9f-0a1b2c3d4e5f"
AT = datetime(2026, 12, 9, 15, 4, 5, 123456, tzinfo=UTC)

RUNS = "ActiveState=active\nSubState=running\nNRestarts={n}\nStartLimitBurst=4\n"
WAITS = "ActiveState=activating\nSubState=auto-restart\nNRestarts={n}\nStartLimitBurst=4\n"
CRASHED = (
    "ActiveState=failed\nResult=exit-code\nNRestarts={n}\nExecMainCode=1\n"
    "ExecMainStatus=1\nStartLimitBurst=4\n"
)
KILLED = (
    "ActiveState=failed\nResult=signal\nNRestarts={n}\nExecMainCode=2\n"
    "ExecMainStatus=9\nStartLimitBurst=4\n"
)
KEPT = (
    "ActiveState=failed\nResult=exit-code\nNRestarts=0\nExecMainCode=1\n"
    "ExecMainStatus={n}\nStartLimitBurst=4\n"
)
ENDED = "ActiveState=inactive\nSubState=dead\nResult=success\nNRestarts={n}\nStartLimitBurst=4\n"


class Systemd:
    """Answers `systemctl show` from each unit's state, and the target's `is-active`."""

    def __init__(self, states: dict[str, str], target: bool = True) -> None:
        self.states, self.target = states, target
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        if argv[:2] == ["systemctl", "is-active"]:
            assert argv[-1] == "ithildin.target"
            return subprocess.CompletedProcess(argv, 0 if self.target else 3, "", "")
        assert argv[:2] == ["systemctl", "show"], argv
        state = self.states.get(argv[2])
        if state is None:
            return subprocess.CompletedProcess(argv, 1, "", "no such unit")
        return subprocess.CompletedProcess(argv, 0, state, "")


class Host:
    """The files the handler reads and writes, in one temporary folder."""

    def __init__(self, tmp_path: Path, environment: str = "ci") -> None:
        self.tmp = tmp_path
        self.caps = tmp_path / "caps.toml"
        self.store = tmp_path / "store"
        caps = units.host_files(ENVIRONMENTS[environment])["caps.toml"]
        self.caps.write_text(caps.replace(units.CONTAINER_PATHS["store"], str(self.store)))
        # Where the environment runs the release's layer, its part of the table sits beside it.
        self.release_caps = tmp_path / "release-caps.toml"
        self.release_caps.write_text(units.release_files()["caps.toml"])
        self.deployment = ENVIRONMENTS[environment].deployment.name
        topic = tmp_path / "push_topic"
        topic.write_text("https://ntfy.example/topic\n")
        self.settings = tmp_path / "settings.toml"
        self.settings.write_text(f'environment = "{environment}"\npush_topic = "{topic}"\n')
        self.alarms = tmp_path / "alarms"
        self.release = tmp_path / "release"
        self.release.write_text(f"sha256:{'a' * 64}\n{RUN}\n{BOOT}\n")
        self.boot = tmp_path / "boot_id"
        self.boot.write_text(BOOT + "\n")
        self.pages: list[tuple[str, str]] = []

    def send(self, address: str, title: str, body: str) -> int:
        self.pages.append((title, body))
        return 200

    def check(self, unit: str, systemd: Systemd, **given: object) -> int:
        kwargs: dict[str, object] = {
            "runner": systemd,
            "caps": self.caps,
            "release_caps": self.release_caps,
            "settings": self.settings,
            "alarms": self.alarms,
            "release_file": self.release,
            "boot_id": self.boot,
            "send": self.send,
            "pause": lambda seconds: None,
            "now": lambda: AT,
        }
        kwargs.update(given)
        return host.restart_cap(unit, **kwargs)

    def blob(self, key: str) -> Path:
        return self.store.joinpath(*key.split("/"))

    def halt(self) -> Path:
        return self.blob(run_halt_key(self.deployment, RUN))

    def record(self, component: str) -> Path:
        return self.blob(run_cap_key(self.deployment, RUN, component))


def alpha(first: str, second: str) -> Systemd:
    return Systemd({"ithildin-alpha@1.service": first, "ithildin-alpha@2.service": second})


# -- the count across a component's instances ----------------------------------------------


@pytest.mark.parametrize(
    ("state", "ran"),
    [
        (RUNS.format(n=2), 2),
        # A restart systemd waits `RestartSec` to run counts already.
        (WAITS.format(n=2), 3),
        # systemd 259 counts the start its limit refused, so the count stops at burst less one.
        (CRASHED.format(n=4), 3),
        (WAITS.format(n=3), 3),
        # systemd 259 adds a restart to NRestarts as it queues it, so a queued one adds nothing.
        (WAITS.replace("auto-restart", "auto-restart-queued").format(n=2), 2),
        ("ActiveState=active\nNRestarts=\n", 0),
        # A unit with no start limit still shows a burst, which caps nothing.
        (RUNS.format(n=102) + "StartLimitIntervalUSec=0\n", 102),
        (WAITS.format(n=102) + "StartLimitIntervalUSec=0\n", 103),
        (CRASHED.format(n=4) + "StartLimitIntervalUSec=1d\n", 3),
    ],
)
def test_a_units_restarts_count_the_one_it_waits_on_and_stop_at_its_own_limit(
    state: str, ran: int
) -> None:
    assert host.restarts_ran(host.unit_state("u", Systemd({"u": state}))) == ran


@pytest.mark.parametrize(
    ("state", "is_down"),
    [
        (CRASHED.format(n=4), True),
        # A signal is an exit the host would restart, whatever its number.
        (KILLED.format(n=4), True),
        # A signal whose number is a code the unit keeps is still a signal, so it is down.
        (KILLED.replace("ExecMainStatus=9", "ExecMainStatus=6").format(n=0), True),
        # An exit on a code the unit does not restart keeps its own outcome.
        (KEPT.format(n=6), False),
        (KEPT.format(n=2), False),
        # A clean end, or a stop by the timer or a person, leaves the unit inactive, except the
        # supervisor's: a person's stop of it mid-session ends on 7, which its unit restarts after
        # a SIGTERM from outside systemd.
        (ENDED.format(n=1), False),
        (KEPT.format(n=7), True),
        (RUNS.format(n=1), False),
        (WAITS.format(n=1), False),
        # A state systemd would not give shows nothing running.
        ("", True),
    ],
)
def test_an_instance_is_down_only_when_it_failed_on_an_exit_its_unit_would_restart(
    state: str, is_down: bool
) -> None:
    read = host.unit_state("u", Systemd({"u": state} if state else {}))
    assert host.down(read, [2, 6]) is is_down


@pytest.mark.parametrize(
    ("first", "second", "hit", "count"),
    [
        # One restart below the cap of 3, at it, and one above.
        (RUNS.format(n=1), RUNS.format(n=1), False, 2),
        (RUNS.format(n=2), RUNS.format(n=1), False, 3),
        (RUNS.format(n=2), WAITS.format(n=1), True, 4),
        # One instance past its own limit stays down while the other runs, and halts nothing.
        (CRASHED.format(n=4), RUNS.format(n=0), False, 3),
        # Every instance down halts, whatever the count.
        (CRASHED.format(n=0), KILLED.format(n=0), True, 0),
        # An instance that ended cleanly mid-session, as SIGTERM leaves a worker, does not run,
        # so the other one down leaves none running.
        (CRASHED.format(n=0), ENDED.format(n=0), True, 0),
        # Every instance ended cleanly, as at the end of a session, halts nothing.
        (ENDED.format(n=0), ENDED.format(n=1), False, 1),
        # An instance on a code its unit does not restart is neither down nor running, so the
        # other one down leaves none running and halts.
        (CRASHED.format(n=3), KEPT.format(n=2), True, 3),
        # Both on such codes keep their own outcome, and halt nothing.
        (KEPT.format(n=2), KEPT.format(n=6), False, 0),
    ],
)
def test_the_cap_is_reached_past_its_count_across_the_instances_or_with_none_running(
    first: str, second: str, hit: bool, count: int
) -> None:
    systemd = alpha(first, second)
    states = {u: host.unit_state(u, systemd) for u in systemd.states}
    reached, counted, _ = host.reached(states, 3, [2, 6])
    assert (reached, counted) == (hit, count)


# -- what reaching it stores and pages -----------------------------------------------------


def test_below_the_cap_and_at_it_nothing_is_stored_and_nothing_pages(tmp_path: Path) -> None:
    files = Host(tmp_path)
    for n in (1, 2):
        assert (
            files.check("ithildin-alpha@1.service", alpha(RUNS.format(n=n), RUNS.format(n=1))) == 0
        )
    assert files.pages == []
    assert not files.store.exists()


def test_past_the_cap_the_runs_halt_and_the_caps_record_are_stored_and_the_owner_paged(
    tmp_path: Path,
) -> None:
    files = Host(tmp_path)
    systemd = alpha(WAITS.format(n=2), CRASHED.format(n=1))
    assert files.check("ithildin-alpha@2.service", systemd) == 0
    halt = decode(files.halt().read_bytes(), RunHalt)
    assert (halt.deployment, halt.run, halt.halted_at) == ("ci", RUN, AT)
    assert halt.reason.startswith("alpha reached its restart cap: its 2 instances ran 4 restarts")
    record = decode(files.record("alpha").read_bytes(), CapReached)
    assert record == CapReached(
        format=1,
        deployment="ci",
        run=RUN,
        component="alpha",
        count=4,
        cap=3,
        running=1,
        instances=2,
        last_exit="ithildin-alpha@2.service ended with result exit-code and status 1",
        reached_at=AT,
    )
    # The bytes are the codec's own, so a reader's check of them passes.
    assert files.record("alpha").read_bytes() == encode(record)
    assert files.halt().read_bytes() == encode(halt)
    ((title, body),) = files.pages
    assert title == "ithildin ci: alpha reached its restart cap, and trading halts"
    assert "1 of its 2 instances still run" in body
    assert "`ithildin halt clear`" in body


def test_a_second_failure_in_the_session_stores_and_pages_nothing_more(tmp_path: Path) -> None:
    files = Host(tmp_path)
    systemd = alpha(WAITS.format(n=2), WAITS.format(n=2))
    assert files.check("ithildin-alpha@1.service", systemd) == 0
    assert files.check("ithildin-alpha@2.service", systemd) == 0
    assert len(files.pages) == 1
    # A record left from another run holds nothing back.
    (files.alarms / "cap-alpha.json").write_text(json.dumps({"run": "x", "count": 4}))
    assert files.check("ithildin-alpha@2.service", systemd) == 0
    assert len(files.pages) == 2


def test_a_halt_the_run_already_holds_stands_and_the_record_still_names_the_cap(
    tmp_path: Path,
) -> None:
    files = Host(tmp_path)
    files.halt().parent.mkdir(parents=True)
    files.halt().write_bytes(b"an earlier halt")
    assert (
        files.check("ithildin-alpha@1.service", alpha(WAITS.format(n=3), KILLED.format(n=1))) == 0
    )
    assert files.halt().read_bytes() == b"an earlier halt"
    assert decode(files.record("alpha").read_bytes(), CapReached).count == 4
    ((title, body),) = files.pages
    assert "The run already held a halt, which stands" in body


def test_every_instance_of_the_supervisor_down_halts_trading(tmp_path: Path) -> None:
    files = Host(tmp_path)
    systemd = Systemd({"ithildin-supervisor.service": CRASHED.format(n=0)})
    assert files.check("ithildin-supervisor.service", systemd) == 0
    assert decode(files.record("supervisor").read_bytes(), CapReached).running == 0
    assert files.halt().exists()
    assert "No instance of it runs" in files.pages[0][1]


@pytest.mark.parametrize("environment", ["ci", "shadow", "paper"])
@pytest.mark.parametrize("component", ["supervisor", "alpha", "risk", "monitoring"])
def test_every_instance_refused_by_its_restart_switch_halts_trading(
    tmp_path: Path, component: str, environment: str
) -> None:
    """#651: a restart the switch refused ends on 8, which reads as down, never as kept.

    Shadow reads these components from its own table, and ci and paper from the release's.
    Shadow's and paper's bucket is swapped for the test's folder.
    """
    refused = KEPT.replace("NRestarts=0", "NRestarts=1").format(n=units.RESTART_REFUSED)
    files = Host(tmp_path, environment)
    if environment != "ci":
        table = re.sub(
            r"^bucket = .*\nregion = .*$",
            f'folder = "{files.store}"',
            files.caps.read_text(),
            count=1,
            flags=re.M,
        )
        assert f'folder = "{files.store}"' in table
        files.caps.write_text(table)
    # The supervisor runs one unit with no instance number, and every other two.
    names = (
        ["ithildin-supervisor.service"]
        if component == "supervisor"
        else [f"ithildin-{component}@{n}.service" for n in (1, 2)]
    )
    systemd = Systemd(dict.fromkeys(names, refused))
    assert files.check(names[0], systemd) == 0
    assert decode(files.record(component).read_bytes(), CapReached).running == 0
    assert files.halt().exists()
    assert "No instance of it runs" in files.pages[0][1]


def test_one_instance_refused_by_its_switch_halts_nothing_while_its_twin_runs(
    tmp_path: Path,
) -> None:
    """#651: a refusal is one instance down, which halts only once no instance runs."""
    refused = KEPT.replace("NRestarts=0", "NRestarts=1").format(n=units.RESTART_REFUSED)
    files = Host(tmp_path)
    systemd = alpha(refused, RUNS.format(n=0))
    assert files.check("ithildin-alpha@1.service", systemd) == 0
    assert not files.halt().exists()


def test_a_persons_stop_of_the_supervisor_halts_trading(tmp_path: Path) -> None:
    # A `systemctl stop` before the run's stop is stored ends the supervisor on 7, which its
    # unit restarts after a SIGTERM from outside systemd, so it reads as down.
    files = Host(tmp_path)
    systemd = Systemd({"ithildin-supervisor.service": KEPT.format(n=7)})
    assert files.check("ithildin-supervisor.service", systemd) == 0
    record = decode(files.record("supervisor").read_bytes(), CapReached)
    assert record.running == 0
    assert record.last_exit.endswith("status 7")
    assert files.halt().exists()
    assert "No instance of it runs" in files.pages[0][1]


@pytest.mark.parametrize("code", [2, 3, 4, 5, 6])
def test_the_supervisors_exit_on_a_code_it_does_not_restart_adds_no_halt(
    tmp_path: Path, code: int
) -> None:
    files = Host(tmp_path)
    systemd = Systemd({"ithildin-supervisor.service": KEPT.format(n=code)})
    assert files.check("ithildin-supervisor.service", systemd) == 0
    assert files.pages == [] and not files.store.exists()


def test_a_failure_while_the_runs_target_is_not_active_counts_nothing(tmp_path: Path) -> None:
    files = Host(tmp_path)
    systemd = alpha(CRASHED.format(n=3), CRASHED.format(n=3))
    systemd.target = False
    assert files.check("ithildin-alpha@1.service", systemd) == 0
    assert files.pages == [] and not files.store.exists()
    assert [c for c in systemd.calls if c[:2] == ["systemctl", "show"]] == []


@pytest.mark.parametrize("component", ["forwarder", "watchdog"])
def test_a_component_of_another_class_halts_nothing(tmp_path: Path, component: str) -> None:
    files = Host(tmp_path)
    unit = f"ithildin-{component}.service"
    assert files.check(unit, Systemd({unit: CRASHED.format(n=3)})) == 0
    assert files.pages == [] and not files.store.exists()


def test_a_unit_with_no_cap_is_left_to_its_own_handler(tmp_path: Path) -> None:
    files = Host(tmp_path)
    systemd = Systemd({})
    assert files.check("ithildin-execution@1.service", systemd) == 0
    assert files.pages == []
    assert [c for c in systemd.calls if c[:2] == ["systemctl", "show"]] == []


def test_a_component_with_no_written_class_counts_as_one_the_order_path_depends_on(
    tmp_path: Path,
) -> None:
    files = Host(tmp_path)
    # The one-file table a VM with its switch off holds, since the release's part of a
    # split table must name every key, and the pin step refuses a layer whose part does not.
    whole = units._caps(ENVIRONMENTS["ci"])
    text = whole.replace(units.CONTAINER_PATHS["store"], str(files.store)).replace(
        "[alpha]\ncap = 3\norder_path = true\n", "[alpha]\ncap = 3\n"
    )
    assert "order_path" not in text.split("[alpha]")[1].split("[")[0]
    files.caps.write_text(text)
    assert (
        files.check("ithildin-alpha@1.service", alpha(CRASHED.format(n=3), CRASHED.format(n=3)))
        == 0
    )
    assert files.halt().exists()
    assert units.order_path("a component nobody wrote down")


# -- each fault pages and leaves the next failure to try again -----------------------------


class Refusing:
    def __init__(self) -> None:
        self.tries = 0

    def create(self, key: str, data: bytes) -> bool:
        self.tries += 1
        raise host.StoreFailed(f"{key}: S3 answered 403: AccessDenied")


def test_a_halt_the_store_refuses_pages_the_kill_switch_and_is_tried_at_the_next_failure(
    tmp_path: Path,
) -> None:
    files = Host(tmp_path)
    systemd = alpha(CRASHED.format(n=3), CRASHED.format(n=3))
    assert files.check("ithildin-alpha@1.service", systemd, store=lambda table: Refusing()) == 1
    ((title, body),) = files.pages
    assert title.endswith("the run's halt could not be stored")
    assert "`ithildin switch pull --account <account>`" in body and "AccessDenied" in body
    assert not (files.alarms / "cap-alpha.json").exists()
    assert files.check("ithildin-alpha@1.service", systemd) == 0
    assert files.halt().exists()


class TakesOne:
    """A store that takes its first create and refuses every later one."""

    def __init__(self, files: Host) -> None:
        self.inner, self.taken = host.Folder(files.store), 0

    def create(self, key: str, data: bytes) -> bool:
        if self.taken:
            raise host.StoreFailed(f"{key}: S3 answered 503 SlowDown")
        self.taken += 1
        return self.inner.create(key, data)


def test_the_caps_record_is_stored_before_the_runs_halt(tmp_path: Path) -> None:
    files = Host(tmp_path)
    systemd = alpha(CRASHED.format(n=3), CRASHED.format(n=3))
    assert (
        files.check("ithildin-alpha@1.service", systemd, store=lambda table: TakesOne(files)) == 1
    )
    assert files.record("alpha").exists() and not files.halt().exists()
    ((title, body),) = files.pages
    assert title.endswith("the run's halt could not be stored") and "kill switch" in body


def test_the_second_check_tries_the_store_again_and_repeats_no_page(tmp_path: Path) -> None:
    files = Host(tmp_path)
    systemd = alpha(CRASHED.format(n=3), CRASHED.format(n=3))
    refusing = Refusing()
    sent: set[str] = set()
    for _ in range(2):
        assert (
            files.check(
                "ithildin-alpha@1.service", systemd, store=lambda table: refusing, sent=sent
            )
            == 1
        )
    assert refusing.tries == 2
    assert len(files.pages) == 1


def test_a_page_that_failed_is_sent_by_the_second_check(tmp_path: Path) -> None:
    files = Host(tmp_path)
    systemd = alpha(CRASHED.format(n=3), CRASHED.format(n=3))
    down = [True]

    def send(address: str, title: str, body: str) -> int:
        if down[0]:
            return 503
        return files.send(address, title, body)

    sent: set[str] = set()
    store = lambda table: Refusing()  # noqa: E731
    assert files.check("ithildin-alpha@1.service", systemd, store=store, send=send, sent=sent) == 1
    assert files.pages == []
    down[0] = False
    assert files.check("ithildin-alpha@1.service", systemd, store=store, send=send, sent=sent) == 1
    ((title, _),) = files.pages
    assert title.endswith("the run's halt could not be stored")


def test_unreadable_caps_outside_the_session_page_nothing(tmp_path: Path) -> None:
    files = Host(tmp_path)
    files.caps.write_text("deployment = \n")
    systemd = Systemd({}, target=False)
    assert files.check("ithildin-alpha@1.service", systemd) == 0
    assert files.pages == []


@pytest.mark.parametrize(
    ("spoil", "raised"),
    [
        pytest.param(
            lambda files: files.settings.write_text("environment = \n"),
            "TOMLDecodeError",
            id="not-toml",
        ),
        pytest.param(lambda files: files.settings.unlink(), "FileNotFoundError", id="no-file"),
        pytest.param(
            lambda files: (files.settings.parent / "push_topic").unlink(),
            "FileNotFoundError",
            id="no-topic-file",
        ),
        pytest.param(
            lambda files: files.settings.write_text(
                f'push_topic = "{files.settings.parent / "push_topic"}"\n'
            ),
            "ValueError",
            id="no-environment-key",
        ),
        pytest.param(
            lambda files: files.settings.write_text('environment = "shadow"\n'),
            "ValueError",
            id="no-topic-key",
        ),
        pytest.param(
            lambda files: (files.settings.parent / "push_topic").write_text(
                "http://ntfy.example/t\n"
            ),
            "ValueError",
            id="not-https",
        ),
    ],
)
def test_host_settings_that_cannot_be_read_still_store_the_halt(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], spoil: Callable[[Host], object], raised: str
) -> None:
    files = Host(tmp_path)
    spoil(files)
    systemd = alpha(CRASHED.format(n=3), CRASHED.format(n=3))
    # No address is left to page, so the check fails its unit, yet the halt is stored,
    # and its journal is the one record of why nothing paged.
    assert files.check("ithildin-alpha@1.service", systemd) == 1
    assert files.halt().exists() and files.record("alpha").exists()
    assert files.pages == []
    said = [line for line in capsys.readouterr().out.splitlines() if "not paged" in line]
    assert said and all(line.endswith(f"cannot be read: {raised}") for line in said)


def test_an_instance_ended_mid_session_and_the_other_at_its_limit_halts(tmp_path: Path) -> None:
    files = Host(tmp_path)
    systemd = alpha(ENDED.format(n=0), CRASHED.format(n=3))
    assert files.check("ithildin-alpha@2.service", systemd) == 0
    assert files.halt().exists()


def test_a_supervisor_running_after_a_clean_exit_still_lets_a_cap_halt(tmp_path: Path) -> None:
    files = Host(tmp_path)
    systemd = alpha(CRASHED.format(n=3), CRASHED.format(n=3))
    # Restarted by hand after it ended the session, so it runs again.
    systemd.states["ithildin-supervisor.service"] = (
        "ActiveState=active\nSubState=running\nResult=success\nExecMainCode=1\n"
        "ExecMainStatus=0\nNRestarts=0\nStartLimitBurst=4\n"
    )
    assert files.check("ithildin-alpha@1.service", systemd) == 0
    assert files.halt().exists()


@pytest.mark.parametrize(
    ("raised", "said"),
    [
        # http.client quotes a header value it refuses, the session's token included.
        (ValueError("Invalid header value b'T0K3N\\nX: 1'"), "runs/shadow/r/halt.json: ValueError"),
        (
            "failed",
            "runs/shadow/r/halt.json: Failed: the instance metadata service answered 404",
        ),
    ],
)
def test_a_fault_reaching_the_bucket_names_its_type_and_only_the_scripts_own_words(
    monkeypatch: pytest.MonkeyPatch, raised: object, said: str
) -> None:
    real = host._provision()
    error = (
        real.Failed("the instance metadata service answered 404") if raised == "failed" else raised
    )

    class Provision:
        Failed = real.Failed
        _code = staticmethod(real._code)

        @staticmethod
        def metadata() -> tuple[object, object]:
            raise error  # type: ignore[misc]

    monkeypatch.setattr(host, "_provision", lambda: Provision)
    with pytest.raises(host.StoreFailed) as refused:
        host.Bucket("ithildin-runtime-shadow", "us-east-1").create("runs/shadow/r/halt.json", b"{}")
    assert str(refused.value) == said


def test_a_provisioning_script_that_cannot_load_is_a_store_that_did_not_take_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = tmp_path / "ithildin_provision.py"
    broken.write_text("raise RuntimeError\n")
    monkeypatch.setattr(host, "__file__", str(tmp_path / "ithildin_host.py"))
    with pytest.raises(host.StoreFailed, match="cannot be loaded: RuntimeError"):
        host._provision()


def test_the_page_names_each_account_of_its_environment_to_pull(tmp_path: Path) -> None:
    files = Host(tmp_path, "shadow")
    systemd = alpha(CRASHED.format(n=3), CRASHED.format(n=3))
    assert files.check("ithildin-alpha@1.service", systemd, store=lambda table: Refusing()) == 1
    ((title, body),) = files.pages
    assert "`ithildin switch pull --account shadow1`" in body


def test_a_cap_reached_after_the_supervisor_ended_the_session_halts_nothing(
    tmp_path: Path,
) -> None:
    files = Host(tmp_path)
    systemd = alpha(CRASHED.format(n=3), CRASHED.format(n=3))
    systemd.states["ithildin-supervisor.service"] = (
        "ActiveState=inactive\nSubState=dead\nResult=success\nExecMainCode=1\n"
        "ExecMainStatus=0\nNRestarts=0\nStartLimitBurst=4\n"
    )
    assert files.check("ithildin-alpha@1.service", systemd) == 0
    assert files.pages == [] and not files.store.exists()
    # While the supervisor still runs, the same failure halts.
    systemd.states["ithildin-supervisor.service"] = RUNS.format(n=0)
    assert files.check("ithildin-alpha@1.service", systemd) == 0
    assert files.halt().exists()


@pytest.mark.parametrize(
    "supervisor",
    [
        # Stopped while it waited to restart, so its unit keeps the failing result.
        "ActiveState=inactive\nSubState=dead\nResult=exit-code\nExecMainCode=1\n"
        "ExecMainStatus=5\nNRestarts=1\nStartLimitBurst=4\n",
        # Ended on 5, then `systemctl reset-failed`, which sets the result to success.
        "ActiveState=inactive\nSubState=dead\nResult=success\nExecMainCode=1\n"
        "ExecMainStatus=5\nNRestarts=0\nStartLimitBurst=4\n",
        # Never started this session.
        "ActiveState=inactive\nSubState=dead\nResult=success\nExecMainCode=0\n"
        "ExecMainStatus=0\nNRestarts=0\nStartLimitBurst=4\n",
    ],
)
def test_a_supervisor_that_did_not_end_the_session_cleanly_still_lets_a_cap_halt(
    tmp_path: Path, supervisor: str
) -> None:
    files = Host(tmp_path)
    systemd = alpha(CRASHED.format(n=3), CRASHED.format(n=3))
    systemd.states["ithildin-supervisor.service"] = supervisor
    assert files.check("ithildin-alpha@1.service", systemd) == 0
    assert files.halt().exists()


def test_the_handler_loads_the_provisioning_script_beside_it() -> None:
    provision = host._provision()
    assert callable(provision.metadata) and callable(provision._code)


def test_caps_that_cannot_be_read_page_and_fail(tmp_path: Path) -> None:
    files = Host(tmp_path)
    files.caps.write_text("deployment = \n")
    assert files.check("ithildin-alpha@1.service", alpha(RUNS.format(n=0), RUNS.format(n=0))) == 1
    ((title, body),) = files.pages
    assert title == "ithildin ci: ithildin-alpha@1.service's restart cap could not be checked"
    assert "`ithildin switch pull --account <account>`" in body


def test_a_release_part_that_is_gone_still_names_the_vms_accounts(tmp_path: Path) -> None:
    """A refused layer removes the release's part, and the VM's part still names its accounts."""
    files = Host(tmp_path)
    vm = files.caps.read_text()
    assert "\naccounts = []\n" in vm
    files.caps.write_text(vm.replace("\naccounts = []\n", '\naccounts = ["ci1"]\n'))
    files.release_caps.unlink()
    assert files.check("ithildin-alpha@1.service", alpha(RUNS.format(n=0), RUNS.format(n=0))) == 1
    ((title, body),) = files.pages
    assert title == "ithildin ci: ithildin-alpha@1.service's restart cap could not be checked"
    accounts = tomllib.loads(files.caps.read_text())["accounts"]
    assert accounts and all(f"--account {a}" in body for a in accounts)
    assert "<account>" not in body


@pytest.mark.parametrize(
    "release",
    [
        None,
        f"sha256:{'a' * 64}\n{RUN}\nanother-boot\n",
        f"sha256:{'a' * 64}\n../{RUN}\n{BOOT}\n",
        f"sha256:{'a' * 64}\n{RUN}\n{BOOT}",
    ],
)
def test_no_release_file_of_this_boot_names_no_run_and_pages_the_kill_switch(
    tmp_path: Path, release: str | None
) -> None:
    files = Host(tmp_path)
    if release is None:
        files.release.unlink()
    else:
        files.release.write_text(release)
    assert (
        files.check("ithildin-alpha@1.service", alpha(CRASHED.format(n=3), CRASHED.format(n=3)))
        == 1
    )
    ((title, body),) = files.pages
    assert title.endswith("and no run is named to halt")
    assert "`ithildin switch pull --account <account>`" in body
    assert not files.store.exists()


def test_a_page_the_push_server_refuses_leaves_no_record_so_the_next_failure_pages(
    tmp_path: Path,
) -> None:
    files = Host(tmp_path)
    systemd = alpha(CRASHED.format(n=3), CRASHED.format(n=3))
    assert files.check("ithildin-alpha@1.service", systemd, send=lambda *a: 503) == 1
    assert files.halt().exists()
    assert files.check("ithildin-alpha@1.service", systemd) == 0
    assert len(files.pages) == 1


# -- the store and the release file ----------------------------------------------------------


def test_the_folder_store_creates_a_key_once_and_never_writes_over_it(tmp_path: Path) -> None:
    store = host.Folder(tmp_path / "store")
    assert store.create("runs/ci/r/halt.json", b"first") is True
    assert store.create("runs/ci/r/halt.json", b"second") is False
    assert (tmp_path / "store/runs/ci/r/halt.json").read_bytes() == b"first"
    assert list((tmp_path / "store/.incoming").iterdir()) == []


def test_the_bucket_store_creates_only_where_absent_and_reads_a_refusal_as_a_fault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = host._provision()
    sent: list[tuple[str, dict[str, object]]] = []
    message = (
        b"<Code>AccessDenied</Code><Message>User: arn:aws:sts::918273645501:assumed-role/"
        b"ithildin-shadow-vm/i-0abc is not authorized</Message><RequestId>R3QU35T</RequestId>"
        b"<HostId>H0ST1D</HostId>"
    )
    answers = iter([(200, b""), (412, b""), (403, message)])

    class Aws:
        def __init__(self, region: str, credential: object) -> None:
            pass

        def call(self, service: str, url: str, **given: object) -> tuple[int, bytes]:
            sent.append((url, given))
            return next(answers)

    class Provision:
        _code = staticmethod(real._code)
        Failed = real.Failed

        @staticmethod
        def metadata() -> tuple[object, object]:
            return type("Identity", (), {"region": "us-east-1"})(), object()

    Provision.Aws = Aws  # type: ignore[attr-defined]
    monkeypatch.setattr(host, "_provision", lambda: Provision)
    bucket = host.Bucket("ithildin-runtime-shadow", "us-east-1")
    assert bucket.create("runs/shadow/r/halt.json", b"{}") is True
    assert bucket.create("runs/shadow/r/halt.json", b"{}") is False
    with pytest.raises(host.StoreFailed) as refused:
        bucket.create("runs/shadow/r/halt.json", b"{}")
    assert str(refused.value) == "runs/shadow/r/halt.json: S3 answered 403 AccessDenied"
    url, given = sent[0]
    assert (
        url == "https://ithildin-runtime-shadow.s3.us-east-1.amazonaws.com/runs/shadow/r/halt.json"
    )
    assert given["method"] == "PUT" and given["If-None-Match"] == "*"


# -- the alarm command checks the cap around its page --------------------------------------


def test_the_alarm_command_checks_the_cap_before_its_page_and_again_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    sents: list[object] = []

    def check(unit: str, *, sent: set[str]) -> int:
        order.append("cap")
        sents.append(sent)
        return 0

    monkeypatch.setattr(host, "restart_cap", check)
    monkeypatch.setattr(host, "alarm", lambda unit: order.append("page") or 0)
    assert host.main(["alarm", "ithildin-alpha@1.service"]) == 0
    assert order == ["cap", "page", "cap"]
    # Both checks share the titles paged, so the second repeats none.
    assert sents[0] is sents[1]
    monkeypatch.setattr(host, "restart_cap", lambda unit, sent: 1)
    assert host.main(["alarm", "ithildin-alpha@1.service"]) == 1
    # A page the handler could not send fails its unit too.
    monkeypatch.setattr(host, "restart_cap", lambda unit, sent: 0)
    monkeypatch.setattr(host, "alarm", lambda unit: 1)
    assert host.main(["alarm", "ithildin-alpha@1.service"]) == 1


def test_a_cap_check_that_breaks_still_lets_the_handlers_page_go_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paged: list[str] = []

    def broken(unit: str, *, sent: set[str]) -> int:
        raise ValueError("a cap that is no number")

    monkeypatch.setattr(host, "restart_cap", broken)
    monkeypatch.setattr(host, "alarm", lambda unit: paged.append(unit) or 0)
    assert host.main(["alarm", "ithildin-alpha@1.service"]) == 1
    assert paged == ["ithildin-alpha@1.service"]


def test_a_fault_the_check_did_not_foresee_pages_the_kill_switch(tmp_path: Path) -> None:
    files = Host(tmp_path, "shadow")
    text = files.caps.read_text()
    files.caps.write_text(text.replace("[supervisor]\ncap = 3", '[supervisor]\ncap = "three"'))
    systemd = Systemd({"ithildin-supervisor.service": CRASHED.format(n=3)})
    assert files.check("ithildin-supervisor.service", systemd) == 1
    ((title, body),) = files.pages
    assert title == (
        "ithildin shadow: ithildin-supervisor.service's restart cap could not be checked"
    )
    assert "broke on ValueError" in body
    assert "`ithildin switch pull --account shadow1`" in body


def test_the_alarm_unit_leaves_room_for_two_checks_of_the_cap_and_the_page() -> None:
    unit = units.host_files(ENVIRONMENTS["shadow"])["systemd/ithildin-alarm@.service"]
    assert f"TimeoutStartSec={units.ALARM_TIMEOUT}s" in unit.splitlines()
    # Each check on AWS makes two creates, each reading the metadata service four times and
    # trying the bucket with pauses between, and a page tried with pauses between. The page
    # between the checks pushes twice at most.
    provision = host._provision()
    push = inspect.signature(host.post).parameters["timeout"].default
    create = (
        4 * provision.TIMEOUT
        + provision.TRIES * provision.TIMEOUT
        + (provision.TRIES - 1) * provision.PAUSE
    )
    page = host.TRIES * push + (host.TRIES - 1) * host.PAUSE
    assert 2 * (2 * create + page) + 2 * page < units.ALARM_TIMEOUT


# -- the caps file the host reads ------------------------------------------------------------


def test_every_capped_component_has_a_written_class_and_its_units() -> None:
    assert set(units.CLASSES) == set(units.RESTARTS)
    assert set(units.CLASSES.values()) <= {"order path", "other"}
    for name in sorted(ENVIRONMENTS):
        files = units.host_files(ENVIRONMENTS[name])
        read = tomllib.loads(files["caps.toml"])
        if ENVIRONMENTS[name].layered:
            # The handler reads the VM's part and the release's as one table.
            read = host.merged(read, tomllib.loads(units.release_files()["caps.toml"]))
            files = files | units.release_files()
        tops = {"deployment", "accounts", "bucket", "region", "folder"}
        # The restarts of one execution instance past which its start comes up halted,
        # and the step at the broker.
        tops |= {"execution_halted_past", "console"}
        assert set(read) - tops == set(units.RESTARTS)
        for component, cap in units.RESTARTS.items():
            entry = read[component]
            assert entry["cap"] == cap
            assert entry["order_path"] is units.order_path(component)
            for unit in entry["units"]:
                assert f"systemd/{re.sub(r'@[0-9]+', '@', unit)}" in files


# -- a held page holds back no other page ----------------------------------------------------


def test_many_restarts_of_one_unit_page_once_and_other_pages_still_arrive(tmp_path: Path) -> None:
    """Rule 7 of #648: the handler's hold is the one unit's, and the forwarder's own."""
    files = Host(tmp_path, "shadow")
    clock = [1000.0]
    restarting = "ActiveState=activating\nSubState=auto-restart\nNRestarts=1\nStartLimitBurst=4\n"
    systemd = Systemd(
        {"ithildin-alpha@1.service": restarting, "ithildin-risk@1.service": restarting}
    )

    def handler(unit: str) -> int:
        return host.alarm(
            unit,
            runner=systemd,
            settings=files.settings,
            send=files.send,
            alarms=files.alarms,
            clock=lambda: clock[0],
        )

    for _ in range(30):
        assert handler("ithildin-alpha@1.service") == 0
        clock[0] += 60
    assert [t for t, _ in files.pages] == [
        "ithildin shadow: ithildin-alpha@1.service failed and restarts"
    ]
    # While alpha@1's page is held, another unit's page arrives.
    assert handler("ithildin-risk@1.service") == 0
    assert files.pages[-1][0] == "ithildin shadow: ithildin-risk@1.service failed and restarts"
    # And so does a kill switch alarm, which the forwarder pages from execution's journal line.
    topic = tmp_path / "topic"
    topic.write_text("https://ntfy.example/topic\n")
    state = tmp_path / "state"
    state.mkdir()
    named = tmp_path / "forwarder.toml"
    named.write_text(f'environment = "shadow"\npush_topic = "{topic}"\nstate = "{state}"\n')
    sent: list[str] = []
    made = entry.forwarder_for(
        read_forwarder_settings({"ITHILDIN_SETTINGS": str(named)}),
        post=lambda address, body, headers: sent.append(body.decode()) or 200,
    )
    stream = io.StringIO()
    LogAlerts("execution", stream).alarm(SWITCH_NOT_DONE("the kill switch is not done"))
    at = datetime(2026, 12, 9, 15, tzinfo=UTC)
    alarm_line = stream.getvalue().rstrip("\n")
    made._journal = lambda after: iter(
        [Entry("c0", "ithildin-execution@1.service", alarm_line, at)] if after is None else []
    )
    made.run()
    (body,) = sent
    assert body.startswith("shadow execution: The kill switch's pass met a fault. Cancel each")
