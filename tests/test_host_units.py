"""The host's units, users and directories under host/, as runtime/units.py writes them, for #320.

CI's `units` job runs the `ci` set under the runner's systemd. These tests hold
what that job cannot reach on every pull request in a second: that each
committed file is what the release's table writes, the restart rules each unit
carries, the stop timer's bound against every day of the session table, the
fence on every container, and that `ci`'s units differ from `shadow`'s only in
the folders they mount, the registry they pull from and the provisioning step's
units, which CI's one machine stands in for and tests/test_provision.py checks.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import re
import shutil
import signal
import subprocess
import sys
import tomllib
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from ithildinruntime.core import check_times, load_sessions
from ithildinruntime.core.broker_step import CONSOLE_STEP, site_step
from ithildinruntime.monitoring.watch import SUPERVISOR_LIMIT, WATCH_EVERY
from ithildinruntime.runtime import settings, units
from ithildinruntime.runtime.deployment import (
    ENVIRONMENTS,
    SESSION_STOP,
    WORKERS,
    stop_calendar,
    timer_calendar,
)
from ithildinruntime.runtime.forwarder import ONCE_ENDS, ONCE_WITHIN, RUNTIME_UNIT
from ithildinruntime.runtime.settings import RUNNER_VARIABLES
from ithildinruntime.runtime.supervisor.deadline import PAGE_AGAIN_LATER, STALL_AFTER_CLOSE
from ithildinruntime.runtime.units import (
    BEATS,
    CONTAINER_PATHS,
    INSTANCES,
    RESTARTS,
    STALE_AFTER,
    STOP_TIMEOUTS,
    STOP_WAITS,
    USERS,
    _digest_check,
    host_files,
)

ROOT = Path(__file__).resolve().parent.parent
HOST = ROOT / "host"
NEW_YORK = ZoneInfo("America/New_York")
SHADOW = host_files(ENVIRONMENTS["shadow"])
CI = host_files(ENVIRONMENTS["ci"])
CONTAINERS = ("supervisor", *WORKERS, "forwarder")


def unit_file(component: str, files: dict[str, str] = SHADOW) -> str:
    templated = component in WORKERS
    return files[f"systemd/ithildin-{component}{'@' if templated else ''}.service"]


def setting(text: str, key: str) -> list[str]:
    return [line.split("=", 1)[1] for line in text.splitlines() if line.startswith(f"{key}=")]


@pytest.mark.parametrize("name", sorted(ENVIRONMENTS))
def test_every_committed_host_file_is_what_the_release_table_writes(name: str) -> None:
    written = host_files(ENVIRONMENTS[name])
    folder = HOST / name
    committed = {
        path.relative_to(folder).as_posix(): path.read_text()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }
    # `uv run python scripts/write_host_units.py` writes them again.
    assert committed == written


def test_every_container_unit_is_one_the_forwarder_reads_and_no_host_unit_is() -> None:
    for component in CONTAINERS:
        name = f"ithildin-{component}{'@1' if component in WORKERS else ''}.service"
        assert bool(RUNTIME_UNIT.fullmatch(name)) is (component != "forwarder"), name
    for name in ("ithildin-watchdog.service", "ithildin-alarm@x.service", "ithildin-start.service"):
        assert not RUNTIME_UNIT.fullmatch(name)
    # Shadow's evening step pages through the forwarder too, once the next run starts it.
    assert RUNTIME_UNIT.fullmatch("ithildin-after-sweep.service")
    # And so does paper's overnight replay.
    assert RUNTIME_UNIT.fullmatch("ithildin-release-replay.service")


def test_the_target_holds_every_unit_and_the_workers_start_on_the_release_file() -> None:
    wanted = setting(SHADOW["systemd/ithildin.target"], "Wants")[0].split()
    assert wanted == [
        "ithildin-supervisor.service",
        "ithildin-forwarder.service",
        "ithildin-watchdog.service",
        "ithildin-release.path",
    ]
    workers = setting(SHADOW["systemd/ithildin-workers.target"], "Wants")[0].split()
    assert workers == [f"ithildin-{c}@{n}.service" for c in WORKERS for n in INSTANCES]
    path = SHADOW["systemd/ithildin-release.path"]
    assert setting(path, "PathExists") == ["/run/ithildin/release/release"]
    assert setting(path, "Unit") == ["ithildin-workers.target"]
    for name, text in SHADOW.items():
        if name.startswith("systemd/ithildin-") and not name.endswith(
            ("alarm@.service", "start.service", "stop.service", "boot.service", ".timer")
        ):
            # The provisioning step runs once a boot, or on its own timer, outside the run, and
            # the log shipper and the reader of ended VMs from boot to shutdown.
            # Shadow's evening step runs after the run has stopped, so it is outside too.
            outside = (name.removeprefix("systemd/") in PROVISIONING and name != PIN) or name in (
                "systemd/ithildin-shipper.service",
                "systemd/ithildin-ended.service",
                "systemd/ithildin-after-sweep.service",
                "systemd/ithildin-last-pages.service",
            )
            assert setting(text, "PartOf") == ([] if outside else ["ithildin.target"]), name


@pytest.mark.parametrize("component", [*CONTAINERS, "watchdog"])
def test_each_unit_restarts_up_to_its_cap_and_pages_each_failure(component: str) -> None:
    text = SHADOW[f"systemd/ithildin-{component}.service"] if component == "watchdog" else None
    text = text or unit_file(component)
    assert setting(text, "OnFailure") == ["ithildin-alarm@%n.service"]
    if component == "execution":
        # No start limit, a restart on any exit, and a back-off to thirty seconds, so a crash
        # loop restarts at most 3600 / 30 = 120 times an hour once the delay reaches its top,
        # and a start past its count comes up halted rather than sending.
        assert setting(text, "StartLimitIntervalSec") == ["0"]
        assert setting(text, "StartLimitBurst") == []
        assert setting(text, "Restart") == ["always"]
        assert setting(text, "RestartSec") == ["5s"]
        assert setting(text, "RestartSteps") == ["6"]
        assert setting(text, "RestartMaxDelaySec") == ["30s"]
        assert setting(text, "RestartPreventExitStatus") == []
        return
    # The burst counts the first start, so a cap of N restarts is a burst of N + 1.
    assert setting(text, "StartLimitBurst") == [str(RESTARTS[component] + 1)]
    assert setting(text, "StartLimitIntervalSec") == ["1d"]
    # The forwarder restarts a SIGTERM systemd did not send, which its 143 makes a clean end.
    restart = "always" if component == "forwarder" else "on-failure"
    assert setting(text, "Restart") == [restart]
    assert setting(text, "RestartSec") == ["15s"]
    # Each capped container keeps 8, its restart switch's refusal, from a restart too.
    prevent = {"supervisor": ["2 3 4 5 6 8"], "forwarder": ["2 8"], "watchdog": []}
    assert setting(text, "RestartPreventExitStatus") == prevent.get(component, ["2 6 8"])


def test_every_unit_but_execution_has_a_cap_and_monitorings_keeps_its_pages_under_the_warning():
    assert set(RESTARTS) == {*CONTAINERS, "watchdog"} - {"execution"}
    # Each start of monitoring is an instance whose store outage pages up to 27 times a
    # session. Two instances of 1 + N starts each stay under 75% of about 250 a day.
    assert len(INSTANCES) * (1 + RESTARTS["monitoring"]) * 27 < 0.75 * 250


def test_the_docker_daemon_pages_through_the_same_handler() -> None:
    assert SHADOW["systemd/docker.service.d/ithildin.conf"] == (
        "[Unit]\nOnFailure=ithildin-alarm@%n.service\n"
    )
    alarm = SHADOW["systemd/ithildin-alarm@.service"]
    assert setting(alarm, "ExecStart") == [
        "/usr/bin/python3 /usr/lib/ithildin/ithildin_host.py alarm %i"
    ]
    assert setting(alarm, "OnFailure") == []


def test_the_supervisors_stop_outlasts_a_halt_for_every_strategy_with_the_store_down() -> None:
    most = max(len(place.deployment.strategies) for place in ENVIRONMENTS.values())
    text = unit_file("supervisor")
    (timeout,) = setting(text, "TimeoutStopSec")
    assert int(timeout.removesuffix("s")) > 24 * (1 + most)
    # Ten strategies, the most the design promises a deployment, fit too.
    assert int(timeout.removesuffix("s")) > 24 * (1 + 10)
    for component in CONTAINERS:
        text = unit_file(component)
        (timeout,) = setting(text, "TimeoutStopSec")
        (stop,) = setting(text, "ExecStop")
        waits = int(re.search(r"--timeout (\d+)", stop).group(1))  # type: ignore[union-attr]
        assert 0 < waits < int(timeout.removesuffix("s")), component
    assert STOP_TIMEOUTS["supervisor"] == 600


def test_executions_stop_outlasts_the_send_stages_lookups_and_moves_no_other_wait() -> None:
    """#580 item 7: execution's unit waits out the send stage's lookups before docker kills it.

    The chain: the stage's bound fits in the loop's stop timeout, which with the loop's last
    wait on its pages fits in docker's wait, which `_STOP_MARGIN` keeps inside systemd's. The
    entry stays at or under the supervisor's, so the stop timer's wait does not move.
    """
    from ithildinruntime.execution.retrying import BOUND, STOP_TIMEOUT
    from ithildinruntime.runtime.loop.receive import PAGES_WAIT
    from ithildinruntime.runtime.units import _STOP_MARGIN

    assert BOUND.total_seconds() < STOP_TIMEOUT
    execution = STOP_TIMEOUTS["execution"]
    assert STOP_TIMEOUT + PAGES_WAIT + _STOP_MARGIN <= execution <= STOP_TIMEOUTS["supervisor"]
    assert STOP_WAITS == 660
    for files in (SHADOW, RELEASE):
        text = unit_file("execution", files)
        (timeout,) = setting(text, "TimeoutStopSec")
        (stop,) = setting(text, "ExecStop")
        waits = int(re.search(r"--timeout (\d+)", stop).group(1))  # type: ignore[union-attr]
        assert int(timeout.removesuffix("s")) == execution
        assert STOP_TIMEOUT + PAGES_WAIT < waits == execution - _STOP_MARGIN
    # Every other worker keeps its own stop.
    (other,) = setting(unit_file("alpha"), "TimeoutStopSec")
    assert other == f"{STOP_TIMEOUTS['worker']}s"


def test_the_timers_read_the_release_tables_calendars() -> None:
    assert setting(SHADOW["systemd/ithildin-start.timer"], "OnCalendar") == [timer_calendar()]
    assert setting(SHADOW["systemd/ithildin-stop.timer"], "OnCalendar") == [stop_calendar()]
    assert stop_calendar() == "Mon..Fri *-*-* 17:30:00 America/New_York"
    start = SHADOW["systemd/ithildin-start.service"]
    assert setting(start, "ExecStart") == [
        "/usr/bin/python3 /usr/lib/ithildin/ithildin_host.py start"
    ]
    boot = SHADOW["systemd/ithildin-boot.service"]
    assert setting(boot, "ExecStart") == [
        "/usr/bin/python3 /usr/lib/ithildin/ithildin_host.py boot --start 09:00:00 "
        "--stop 17:30:00 --zone America/New_York"
    ]
    assert setting(boot, "WantedBy") == ["multi-user.target"]
    # Each timer starts its own service, to the second, and the stop removes the release file.
    for name in ("start", "stop"):
        timer = SHADOW[f"systemd/ithildin-{name}.timer"]
        assert setting(timer, "Unit") == [f"ithildin-{name}.service"]
        assert setting(timer, "AccuracySec") == ["1s"]
        assert setting(timer, "WantedBy") == ["timers.target"]
    assert setting(SHADOW["systemd/ithildin-stop.service"], "ExecStart") == [
        f"/usr/bin/python3 /usr/lib/ithildin/ithildin_host.py stop --within {STOP_WAITS}"
    ]
    # The stop waits for every unit, so it outlasts the longest stop of any.
    (waits,) = setting(SHADOW["systemd/ithildin-stop.service"], "TimeoutStartSec")
    # It waits past the longest stop of any unit, and systemd's timeout comes after that,
    # so the stop removes the release file before systemd would kill it.
    assert max(STOP_TIMEOUTS.values()) < STOP_WAITS < int(waits.removesuffix("s"))
    # The service's timeout leaves two minutes past the wait for the stop's own calls and
    # last look, and the wait a minute past the longest unit stop, for systemd to finish the
    # stop it kills, as units.py says.
    assert int(waits.removesuffix("s")) - STOP_WAITS == 120
    assert STOP_WAITS - max(STOP_TIMEOUTS.values()) == 60


def test_systemd_kills_and_restarts_a_watchdog_that_froze() -> None:
    watchdog = SHADOW["systemd/ithildin-watchdog.service"]
    assert setting(watchdog, "Type") == ["notify"]
    assert setting(watchdog, "NotifyAccess") == ["main"]
    assert setting(watchdog, "WatchdogSec") == [f"{STALE_AFTER}s"]
    assert setting(watchdog, "TimeoutAbortSec") == ["10s"]
    assert setting(watchdog, "ExecStart") == [
        f"/usr/bin/python3 /usr/lib/ithildin/ithildin_host.py watchdog --beats {BEATS} "
        f"--stale {STALE_AFTER}"
    ]
    assert STALE_AFTER == 30


def test_only_the_forwarder_and_execution_take_a_stops_signal_as_a_clean_end() -> None:
    """`--init` reports SIGTERM as 143 where the process has set no handler for it.

    The forwarder never sets one. Execution does, but its unit restarts it from the run's
    stop to the stop timer's, so that stop can land before a start has set it (#756).
    The forwarder's stop in `scripts/units_check.py` shows systemd take a 143 so listed as
    a success.
    """
    for component in CONTAINERS:
        wanted = ["143"] if component in ("forwarder", "execution") else []
        assert ("Restart=always" in unit_file(component)) is (
            component in ("forwarder", "execution")
        ), component
        assert setting(unit_file(component), "SuccessExitStatus") == wanted, component


def test_the_stop_timer_falls_after_every_runs_end_and_stall_in_the_session_table() -> None:
    """The run ends at the later of the close and its last ping, and stalls an hour after."""
    table = load_sessions()
    schedules = ENVIRONMENTS["shadow"].deployment.schedules
    pings = check_times(schedules, table)
    day = table.first
    while day <= table.last:
        if day.weekday() < 5:
            stop = datetime.combine(day, SESSION_STOP.local, NEW_YORK)
            ends = [datetime.combine(day, ping, NEW_YORK) for ping in pings]
            if day in table.sessions:
                ends.append(table.sessions[day].close.astimezone(NEW_YORK))
            for end in ends:
                assert end + STALL_AFTER_CLOSE < stop, day
        day += timedelta(days=1)


@pytest.mark.parametrize("component", CONTAINERS)
def test_each_container_is_fenced_and_mounts_only_its_own_but_executions_stop_records(
    component: str,
) -> None:
    text = unit_file(component)
    (start,) = setting(text, "ExecStart")
    uid = USERS[component]
    for flag in (
        "--rm",
        "--init",
        "--pull never",
        "--log-driver none",
        f"--user {uid}:{uid}",
        "--cap-drop ALL",
        "--security-opt no-new-privileges",
        "--read-only",
        "--network bridge",
        "--ipc private",
    ):
        assert f" {flag} " in start, flag
    for shared in (
        "--privileged",
        "--network host",
        "--pid",
        "--ipc host",
        "--cap-add",
        "docker.sock",
    ):
        assert shared not in start
    owns = re.findall(r"source=/run/ithildin/own/([a-z]+),target=/run/ithildin/own,readonly", start)
    assert owns == [component]
    assert start.count("source=/run/ithildin/own/") == 1
    # Execution alone reads stop records: every execution instance's, read-only, and no other's.
    stops = re.findall(r"source=/run/ithildin/stops/([^, ]+),target=([^, ]+)(,readonly)?", start)
    if component == "execution":
        expected = [f"ithildin-execution@{n}" for n in INSTANCES]
        assert stops == [(e, f"/run/ithildin/stops/{e}", ",readonly") for e in expected]
    else:
        assert stops == []
    instance = "ithildin-" + component + ("-%i" if component in WORKERS else "")
    assert f"--name {instance} " in start
    assert setting(text, "ExecStartPre")[0] == f"-/usr/bin/docker rm --force {instance}"
    assert setting(text, "ExecStop")[0].startswith("-/usr/bin/docker stop --timeout ")
    assert setting(text, "ExecStop")[0].endswith(f" {instance}")
    assert setting(text, "ExecStopPost") == [
        "-/usr/bin/python3 /usr/lib/ithildin/ithildin_host.py stopped %n"
    ]
    # Each worker runs the release file's digest, and the supervisor and forwarder the pin's,
    # each read and checked before `docker run`.
    source = "release/release" if component in WORKERS else "pin/pin"
    facts = (
        "v=$$(/usr/bin/cat /run/ithildin/host/instance 2>/dev/null); "
        'case "$$v" in i-*[!0-9a-f]*) v=;; i-[0-9a-f]*) ;; *) v=;; esac; '
        "n=$$(/usr/bin/systemctl show -P NRestarts %n 2>/dev/null); "
        'case "$$n" in *[!0-9]*|"") n=;; esac; '
        'case "$$INVOCATION_ID" in *[!0-9a-f]*|"") unset INVOCATION_ID;; esac; '
    )
    # Execution reads the time its start began first, so the digest's read counts in it.
    began = 't=$$(/usr/bin/date +%%s.%%N 2>/dev/null); case "$$t" in *[!0-9.]*|"") t=;; esac; '
    # Every container reads its restart switch after the digest, within 10 seconds. A capped
    # one's restart ends with 8 unless the switch reads on, and execution hands it in.
    switch = (
        "s=$$(/usr/bin/timeout 10 /usr/bin/python3 /usr/lib/ithildin/ithildin_host.py "
        "restart-switch %n 2>/dev/null); "
        'case "$$s" in on|off|absent|unread) ;; *) s=unread;; esac; '
    )
    if component != "execution":
        switch += (
            "c=$$(/usr/bin/systemctl show -P NRestarts %n 2>/dev/null); "
            'case "$$s:$$c" in on:*|*:0) ;; *) echo "ithildin: the restart switch of %n reads '
            "$$s, so it takes no restart. Turning the switch on restarts nothing: the unit "
            "waits for the start of the next session, or for the owner to restart it by hand on "
            'the VM" >&2; exit 8;; esac; '
        )
        # The command sits inside single quotes, so its words hold none.
        assert "'" not in start.removeprefix("/bin/sh -c '").removesuffix("'")
    else:
        assert '--env "ITHILDIN_RESTART_SWITCH=$$s"' in start
    assert start.startswith(
        f"/bin/sh -c '{began if component == 'execution' else ''}"
        "d=$$(/usr/bin/timeout 10 /usr/bin/python3 "
        "/usr/lib/ithildin/ithildin_host.py digest "
        f'/run/ithildin/{source}) || {{ echo "ithildin: no one sha256 digest was read '
        f'from /run/ithildin/{source} in time" >&2; exit 2; }}; '
        f"{switch}{facts if component == 'execution' else ''}exec /usr/bin/docker run "
    )
    assert ' "ghcr.io/l3a0/ithildin-runtime@$$d" ' in start
    assert "--tmpfs /tmp:rw,noexec,nosuid,nodev,size=16m" in start
    assert start.endswith(f" ithildin-{component}'")


@pytest.mark.parametrize("component", CONTAINERS)
def test_execution_alone_hands_its_container_its_runners_four_facts(component: str) -> None:
    (start,) = setting(unit_file(component), "ExecStart")
    handed = [
        '--env "ITHILDIN_VM=$$v"',
        '--env "ITHILDIN_CONTAINER=ithildin-execution-%i"',
        "--env INVOCATION_ID",
        '--env "ITHILDIN_RESTARTS=$$n"',
    ]
    for flag in handed:
        assert (f" {flag} " in start) is (component == "execution"), flag
    # Each is a variable runtime/settings.py reads, from the environment.
    named = [flag.split()[1].strip('"').split("=")[0] for flag in handed]
    assert named == list(RUNNER_VARIABLES.values())


@pytest.mark.parametrize("component", CONTAINERS)
def test_execution_alone_hands_its_container_the_time_its_start_began(component: str) -> None:
    (start,) = setting(unit_file(component), "ExecStart")
    flag = f'--env "{settings.STARTED_VARIABLE}=$$t"'
    assert (f" {flag} " in start) is (component == "execution")


@pytest.mark.parametrize(
    ("said", "handed"),
    [("1765370000.123456789", "1765370000.123456789"), ("17653x", ""), ("", "")],
    ids=["a-time", "not-a-time", "none"],
)
def test_executions_start_time_is_emptied_where_date_gives_no_time(
    tmp_path: Path, said: str, handed: str
) -> None:
    date = tmp_path / "date"
    date.write_text(f"#!/bin/sh\nprintf '%s' '{said}'\n")
    date.chmod(0o755)
    # systemd reads `%%` as one `%`, which the shell here is handed as systemd would.
    shell = " ".join(units._start_time()).replace("%%", "%").replace("/usr/bin/date", str(date))
    done = subprocess.run(
        ["/bin/sh", "-c", shell + ' echo "[$t]"'],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout == f"[{handed}]\n"


@pytest.mark.parametrize("name", ["shadow", "paper", "ci"])
def test_caps_toml_holds_executions_halted_count_and_the_step_at_the_broker(name: str) -> None:
    caps = tomllib.loads(host_files(ENVIRONMENTS[name])["caps.toml"])
    if ENVIRONMENTS[name].layered:
        # The step names the environment, so the VM keeps it, and the count travels with the
        # release.
        caps |= tomllib.loads(RELEASE["caps.toml"])
    assert caps["execution_halted_past"] == units.EXECUTION_HALTED_PAST == 3
    assert caps["console"] == site_step(ENVIRONMENTS[name].mode, CONSOLE_STEP)
    if name == "paper":
        assert caps["console"] == CONSOLE_STEP
    else:
        assert "broker's own site" not in caps["console"]


def _facts_shell(tmp_path: Path, instance: str | None, restarts: str) -> str:
    """Execution's shell that reads its runner's facts, over a stand-in file and `systemctl`."""
    file = tmp_path / "instance"
    if instance is not None:
        file.write_text(instance + "\n")
    told = tmp_path / "restarts"
    told.write_text(restarts + "\n")
    systemctl = tmp_path / "systemctl"
    systemctl.write_text(f"#!/bin/sh\nexec cat {told}\n")
    systemctl.chmod(0o755)
    shell = " ".join(units._runner_facts())
    shell = shell.replace(units.INSTANCE_FILE, str(file))
    shell = shell.replace("/usr/bin/systemctl", str(systemctl)).replace("%n", "unit")
    shell = shell.replace("/usr/bin/cat", shutil.which("cat") or "/bin/cat")
    return shell + ' echo "[$v][$n][${INVOCATION_ID-unset}]"'


WHOLE = "i-0123456789abcdef0"


@pytest.mark.parametrize(
    ("instance", "restarts", "invocation", "said"),
    [
        (WHOLE, "3", "a" * 32, f"[{WHOLE}][3][{'a' * 32}]"),
        ("i-0123; touch made", "3", "a" * 32, f"[][3][{'a' * 32}]"),
        ('i-0"$(touch made)"', "3", "a" * 32, f"[][3][{'a' * 32}]"),
        ("i-", "3", "a" * 32, f"[][3][{'a' * 32}]"),
        ("x-0123", "3", "a" * 32, f"[][3][{'a' * 32}]"),
        (None, "3", "a" * 32, f"[][3][{'a' * 32}]"),
        (WHOLE, "3x", "a" * 32, f"[{WHOLE}][][{'a' * 32}]"),
        (WHOLE, "", "a" * 32, f"[{WHOLE}][][{'a' * 32}]"),
        (WHOLE, "3", "A" * 32, f"[{WHOLE}][3][unset]"),
        (WHOLE, "3", "", f"[{WHOLE}][3][unset]"),
    ],
    ids=[
        "whole",
        "vm-with-a-command",
        "vm-with-a-substitution",
        "vm-prefix-alone",
        "vm-of-another-form",
        "no-instance-file",
        "count-not-digits",
        "no-count",
        "invocation-not-hex",
        "no-invocation",
    ],
)
def test_executions_shell_hands_in_empty_each_fact_that_fails_its_pattern(
    tmp_path: Path, instance: str | None, restarts: str, invocation: str, said: str
) -> None:
    shell = _facts_shell(tmp_path, instance, restarts)
    environ = {k: v for k, v in os.environ.items() if k != "INVOCATION_ID"}
    if invocation:
        environ["INVOCATION_ID"] = invocation
    done = subprocess.run(
        ["/bin/sh", "-c", shell],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=environ,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout == said + "\n"
    assert not (tmp_path / "made").exists()


def test_the_release_file_is_the_supervisors_to_write_and_every_workers_to_read() -> None:
    for component in CONTAINERS:
        start = setting(unit_file(component), "ExecStart")[0]
        mount = "source=/run/ithildin/release,target=/run/ithildin/release"
        if component == "supervisor":
            assert f"{mount} " in start
        elif component == "forwarder":
            assert mount not in start
        else:
            assert f"{mount},readonly " in start
    tmpfiles = SHADOW["tmpfiles.d/ithildin.conf"].splitlines()
    assert "d /run/ithildin/release 0755 ithildin-supervisor ithildin-supervisor -" in tmpfiles


def test_monitoring_reads_the_forwarders_state_through_its_group_alone() -> None:
    monitoring = setting(unit_file("monitoring"), "ExecStart")[0]
    assert f'--group-add "{USERS["forwarder"]}"' in monitoring
    assert "source=/run/ithildin/forwarder,target=/run/ithildin/forwarder,readonly" in monitoring
    assert (
        "source=/run/ithildin/state/ithildin-monitoring@%i,target=/run/ithildin/state "
        in monitoring
    )
    forwarder = setting(unit_file("forwarder"), "ExecStart")[0]
    assert "source=/run/ithildin/forwarder,target=/run/ithildin/forwarder " in forwarder
    assert "source=/var/log/journal,target=/run/ithildin/journal,readonly" in forwarder
    tmpfiles = SHADOW["tmpfiles.d/ithildin.conf"].splitlines()
    assert "d /run/ithildin/forwarder 0750 ithildin-forwarder ithildin-forwarder -" in tmpfiles
    users = SHADOW["sysusers.d/ithildin.conf"].splitlines()
    members = [line for line in users if line.startswith("m ")]
    assert members == ["m ithildin-monitoring ithildin-forwarder"]
    for n in INSTANCES:
        assert (
            f"d /run/ithildin/state/ithildin-monitoring@{n} 0700 "
            "ithildin-monitoring ithildin-monitoring -"
        ) in tmpfiles


def test_every_heartbeat_and_stop_record_directory_is_its_users_alone() -> None:
    tmpfiles = SHADOW["tmpfiles.d/ithildin.conf"].splitlines()
    for component in WORKERS:
        for n in INSTANCES:
            owner = f"ithildin-{component} ithildin-{component}"
            assert f"d /run/ithildin/beat/ithildin-{component}@{n} 0700 {owner} -" in tmpfiles
            # Root writes a stop record, and only the component's group reads it.
            group = f"ithildin-{component}"
            assert (
                f"d /run/ithildin/stops/ithildin-{component}@{n} 0750 root {group} 7d" in tmpfiles
            )
    for single in ("supervisor", "forwarder"):
        stops = f"d /run/ithildin/stops/ithildin-{single} 0750 root ithildin-{single} 7d"
        assert stops in tmpfiles
    assert len(set(USERS.values())) == len(USERS)
    assert all(60000 < uid < 61184 for uid in USERS.values())


# The provisioning step's units, which only an environment on AWS runs.
PROVISIONING = {
    "ithildin-settings.service",
    "ithildin-firewall.service",
    "ithildin-credentials.service",
    "ithildin-credentials.timer",
    "ithildin-pin.service",
    "ithildin-hook.service",
    "ithildin-clock.service",
}
PIN = "systemd/ithildin-pin.service"


RELEASE = units.release_files()


def _as_shadows(name: str, text: str) -> str:
    """A release unit with what the VM's layer supplies taken out, as shadow's own unit reads."""
    text = text.replace(f"EnvironmentFile={units.UNITS_ENV}\n", "")
    text = text.replace(
        f'[ -n "$$ITHILDIN_IMAGE" ] || {{ echo "ithildin: {units.UNITS_ENV} names no image '
        'repository" >&2; exit 2; }; ',
        "",
    )
    text = text.replace(units.RELEASE_SCRIPT, units.HOST_SCRIPT)
    text = text.replace(" $$ITHILDIN_LAKE", "").replace(" $$ITHILDIN_LOCAL", "")
    text = text.replace('"$$ITHILDIN_IMAGE@$$d"', f'"{ENVIRONMENTS["shadow"].image}@$$d"')
    whole = "--mount type=bind,source=/run/ithildin/stops,target=/run/ithildin/stops,readonly"
    each = " ".join(
        f"--mount type=bind,source=/run/ithildin/stops/ithildin-execution@{n},"
        f"target=/run/ithildin/stops/ithildin-execution@{n},readonly"
        for n in INSTANCES
    )
    return text.replace(whole, each) if name.endswith("execution@.service") else text


def test_the_release_units_are_shadows_with_the_vm_layers_values_read_from_it() -> None:
    """One set of container units runs every environment: the VM's layer names the registry
    and the folders only it mounts, and execution reads every instance's stop folder."""
    released = {name for name in RELEASE if name.startswith("systemd/")}
    assert released <= set(SHADOW)
    for name in sorted(released):
        assert _as_shadows(name, RELEASE[name]) == SHADOW[name], name
        if name.endswith(".service"):
            # The release's units run the release's own code, except the restart switch's
            # read, which needs the signer only the VM layer's host script holds. So a VM that
            # runs the release's layer applies a VM layer with `restart-switch` first.
            read = f"{units.HOST_SCRIPT} restart-switch %n"
            assert RELEASE[name].count(units.HOST_SCRIPT) == RELEASE[name].count(read) == 1
            assert '"$$ITHILDIN_IMAGE@$$d"' in RELEASE[name]


def test_cis_vm_layer_differs_from_shadow_only_in_its_folders_registry_and_provisioning() -> None:
    released = {name for name in RELEASE if name.startswith("systemd/")}
    provisioning = {f"systemd/{name}" for name in PROVISIONING}
    # AWS's alone: the reader of ended VMs, the log shipper and journald's bounds on its
    # buffer, CI's runner's journal being GitHub's.
    shipping = {
        "systemd/ithildin-ended.service",
        "systemd/ithildin-shipper.service",
        "systemd/ithildin-last-pages.service",
        "journald.conf.d/ithildin.conf",
    }
    # Shadow's alone: the evening step after marketlake's sweep, which CI's one machine has no
    # lake or session to run.
    evening = {"systemd/ithildin-after-sweep.timer", "systemd/ithildin-after-sweep.service"}
    assert set(SHADOW) - set(CI) == (
        released | (provisioning - {PIN}) | {"machine.toml"} | shipping | evening
    )
    # CI's stand-in for the pin step, and the file each release unit reads its values from.
    assert set(CI) - set(SHADOW) == {"units.env"}
    assert "layer --image localhost:5000/ithildin-runtime" in CI[PIN]
    for name, text in CI.items():
        if name in ("units.env", PIN):
            continue
        # The log shipper's user and folders are AWS's alone.
        shadows = [line for line in SHADOW[name].splitlines() if "shipper" not in line]
        if name == "sysusers.d/ithildin.conf":
            assert text.splitlines() == [line for line in shadows if "HOST_USERS" not in line]
            continue
        if name == "tmpfiles.d/ithildin.conf":
            kept = [line for line in text.splitlines() if "/srv/ithildin" not in line]
            assert [line for line in kept if not line.startswith("# The folders")] == shadows
            continue
        if name == "caps.toml":
            # The VM's part and the release's, read as one, are shadow's table, except that
            # CI keeps its store in a folder where AWS names its bucket, and holds no account.
            lines = (
                SHADOW[name]
                .replace('deployment = "shadow"', 'deployment = "ci"')
                .replace('accounts = ["shadow1"]', "accounts = []")
                .splitlines()
            )
            at = lines.index('bucket = "ithildin-runtime-shadow"')
            lines[at : at + 2] = [f'folder = "{CONTAINER_PATHS["store"]}"']
            assert units._caps(ENVIRONMENTS["ci"]).splitlines() == lines
            continue
        if name == "systemd/ithildin-stop.service":
            # CI's machine is not stopped with lines unread, so its stop sends none at its end.
            sends = ("TimeoutStopSec=", "ExecStopPost=")
            lines = [line for line in SHADOW[name].splitlines() if not line.startswith(sends)]
            assert text.splitlines() == lines
            continue
        assert text == SHADOW[name], name
    env = dict(
        line.split("=", 1) for line in CI["units.env"].splitlines() if not line.startswith("#")
    )
    assert env["ITHILDIN_IMAGE"] == "localhost:5000/ithildin-runtime"
    local = re.findall(r"source=/srv/ithildin/([a-z-]+)", env["ITHILDIN_LOCAL"])
    lake = re.findall(r"source=/srv/ithildin/([a-z-]+)", env["ITHILDIN_LAKE"])
    assert (local, lake) == (["store", "pipes"], ["lake", "lake-live"])
    assert ",readonly" not in env["ITHILDIN_LOCAL"]
    assert env["ITHILDIN_LAKE"].count(",readonly") == 2
    # Only data mounts the lake, and the forwarder neither folder.
    for component in CONTAINERS:
        text = unit_file(component, RELEASE)
        assert ("$$ITHILDIN_LAKE" in text) is (component == "data"), component
        assert ("$$ITHILDIN_LOCAL" in text) is (component != "forwarder"), component


@pytest.mark.parametrize("name", sorted(ENVIRONMENTS))
def test_every_tmpfiles_line_names_a_path_a_mode_and_an_owner(name: str) -> None:
    """systemd-tmpfiles refuses a whole file for one line out of its six fields' order."""
    for line in host_files(ENVIRONMENTS[name])["tmpfiles.d/ithildin.conf"].splitlines():
        if line.startswith("#"):
            continue
        kind, path, mode, user, group, age, *argument = line.split(" ")
        assert kind in ("d", "A+") and path.startswith("/") and " " not in path, line
        if kind == "d":
            assert re.fullmatch(r"0[0-7]{3}", mode) and not argument, line
            names = {"root", *(f"ithildin-{c}" for c in (*USERS, *units.HOST_USERS))}
            assert user in names and group in names, line
            assert user == group or (user == "root" and path.startswith("/run/ithildin/stops/"))
            assert age in ("-", "7d"), line
        else:
            assert (mode, user, group, age) == ("-", "-", "-", "-") and len(argument) == 1, line
    assert (
        "d /run/ithildin/host 0700 root root -"
        in host_files(ENVIRONMENTS[name])["tmpfiles.d/ithildin.conf"].splitlines()
    )


def test_ci_lets_every_container_user_but_the_forwarders_into_the_folder_and_the_pipes() -> None:
    lines = CI["tmpfiles.d/ithildin.conf"].splitlines()
    users = [uid for name, uid in USERS.items() if name != "forwarder"]
    entries = ",".join(f"u:{uid}:rwx" for uid in users)
    defaults = ",".join(f"d:u:{uid}:rwx" for uid in users)
    for folder in ("store", "pipes"):
        assert f"A+ /srv/ithildin/{folder} - - - - {entries},{defaults}" in lines
    assert str(USERS["forwarder"]) not in " ".join(line for line in lines if line.startswith("A+"))


@pytest.mark.parametrize(
    ("written", "runs"),
    [
        (f"sha256:{'a' * 64}\nrun\nboot\n", True),
        (f"sha256:{'a' * 64}", True),
        (f"sha256:{'A' * 64}\n", False),
        (f"sha256:{'a' * 63}\n", False),
        (f"sha256:{'a' * 65}\n", False),
        (f"sha512:{'a' * 64}\n", False),
        ('sha256:aaaa"; echo pwned; "\n', False),
        ("", False),
        (None, False),
        ("link", False),
        ("pipe", False),
        ("folder", False),
        ("a" * 71, False),
        ("a" * 64, False),
    ],
    ids=[
        "three lines",
        "no newline",
        "upper",
        "short",
        "long",
        "other",
        "quote",
        "empty",
        "missing",
        "a link",
        "a pipe",
        "a folder",
        "no prefix",
        "bare digits",
    ],
)
def test_a_unit_runs_only_a_digest_read_from_a_regular_file(
    tmp_path: Path, written: str | None, runs: bool
) -> None:
    """The supervisor's container writes the release file, which root's shell then reads.

    The shell runs the repository's own host script, as the unit runs the installed one.
    A pipe with no writer would hang a read that waits on it, so the run has a bound.
    """
    path = tmp_path / "release"
    if written == "link":
        target = tmp_path / "target"
        target.write_text(f"sha256:{'a' * 64}\n")
        path.symlink_to(target)
    elif written == "pipe":
        os.mkfifo(path)
    elif written == "folder":
        path.mkdir()
    elif written is not None:
        path.write_text(written)
    command = f"{sys.executable} {HOST / 'ithildin_host.py'}"
    # The units' own bound, where this machine has `timeout`, as CI's runner does.
    found = shutil.which("timeout")
    bound = f"{found} 10" if found else ""
    script = " ".join(_digest_check(str(path), command, bound)) + ' echo "ran $d"'
    # Its own session, so a bound that ends the shell ends whatever it started too.
    with subprocess.Popen(
        ["/bin/sh", "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as shell:
        try:
            out, err = shell.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            os.killpg(shell.pid, signal.SIGKILL)
            raise
    done = subprocess.CompletedProcess(shell.args, shell.returncode, out, err)
    assert (done.returncode == 0) is runs, done.stderr
    if runs:
        assert done.stdout == f"ran sha256:{'a' * 64}\n"
    else:
        assert done.returncode == 2 and done.stderr.startswith("ithildin: ")
        # The unit's own line says why it ends, on standard error, which reaches the journal.
        said = "ithildin: no one sha256 digest was read from"
        assert said in done.stderr and said not in done.stdout
        assert "pwned" not in done.stdout and "ran" not in done.stdout


def _load(path: Path):  # type: ignore[no-untyped-def]
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    made = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(made)
    return made


def test_the_host_script_reads_the_paths_and_names_the_units_write() -> None:
    host = _load(HOST / "ithildin_host.py")
    assert str(host.BEATS) == BEATS
    assert str(host.STOPS) == units._STOPS == CONTAINER_PATHS["stops"]
    assert settings.STOPS == Path(CONTAINER_PATHS["stops"])
    assert str(host.RELEASE_FILE) == CONTAINER_PATHS["release_file"]
    assert str(host.HOST_SETTINGS.parent) == units._HOST
    assert str(host.ALARMS) == f"{units._HOST}/alarms"
    assert host.REPEAT == PAGE_AGAIN_LATER.total_seconds()
    for box in units._containers(ENVIRONMENTS["shadow"]):
        unit = box.unit.replace("@", "@1") if box.templated else box.unit
        assert host.container_of(unit) == box.container.replace("%i", "1")


def test_the_units_check_reads_the_release_tables_names() -> None:
    check = _load(ROOT / "scripts" / "units_check.py")
    place = ENVIRONMENTS["ci"]
    assert place.machine is not None
    assert check.WORKERS == WORKERS and check.INSTANCES == INSTANCES
    assert check.USERS == dict(USERS)
    assert check.TIME_SERVERS == tuple(server.name for server in place.machine.time_servers)
    assert check.REPOSITORY == place.image
    assert check.RUN == Path(units.RUN)
    # The supervisor's cap check 7a kills up to, copied from runtime/units.py.
    assert check.SUPERVISOR_CAP == units.RESTARTS["supervisor"]
    # How long check 7b waits on monitoring's watch, copied from monitoring/watch.py.
    assert (check.STALE_AFTER, check.WATCH_EVERY) == (
        SUPERVISOR_LIMIT.total_seconds(),
        WATCH_EVERY,
    )
    # The restart numbers check 6 drills, copied from runtime/units.py.
    assert (check.HALTED_PAST, check.MAX_DELAY) == (
        units.EXECUTION_HALTED_PAST,
        units.EXECUTION_MAX_DELAY,
    )
    keys = ("mirror", "pin", "release_file", "store", "pipes", "lake")
    assert check.worker_settings() == {"environment": "ci", **{k: CONTAINER_PATHS[k] for k in keys}}


def test_the_runbooks_start_after_the_evening_stop_names_the_targets_own_units() -> None:
    """The units a person starts after 17:30, with the supervisor, are those the target wants."""
    runbook = (ROOT / "docs" / "what-a-person-runs.md").read_text()
    section = runbook.split("#### After the stop timer's 17:30", 1)[1].split("\n#### ", 1)[0]
    (line,) = [
        line for line in section.splitlines() if line.startswith("sudo systemctl start ithildin-f")
    ]
    started = set(line.removeprefix("sudo systemctl start ").split())
    wanted = set(setting(SHADOW["systemd/ithildin.target"], "Wants")[0].split())
    assert started | {"ithildin-supervisor.service"} == wanted


@pytest.mark.parametrize(
    ("printed", "count", "code"),
    [
        ("on", "0", 0),
        ("on", "3", 0),
        ("on", "", 0),
        # The morning's start, and a start by hand after a reset, run whatever the switch reads.
        ("off", "0", 0),
        ("absent", "0", 0),
        ("garbage", "0", 0),
        # A restart runs only where the switch reads on, a count systemd did not give included.
        ("off", "1", units.RESTART_REFUSED),
        ("off", "", units.RESTART_REFUSED),
        ("absent", "2", units.RESTART_REFUSED),
        ("unread", "1", units.RESTART_REFUSED),
        ("garbage", "1", units.RESTART_REFUSED),
        ("", "1", units.RESTART_REFUSED),
    ],
)
def test_a_capped_containers_start_runs_or_refuses_by_its_switch_and_its_count(
    printed: str, count: str, code: int
) -> None:
    """#651: the unit's shell itself, run with the host script and systemctl stubbed."""
    shell = " ".join(units._switch_read(command="SWITCH", bound="") + units._restart_check())
    shell = shell.replace("/usr/bin/systemctl show -P NRestarts %n", "COUNT")
    shell = shell.replace("SWITCH restart-switch %n", "SWITCH").replace("%n", "u")
    script = f'SWITCH(){{ printf "%s" "{printed}"; }}; COUNT(){{ printf "%s" "{count}"; }}; '
    ran = subprocess.run(["/bin/sh", "-c", script + shell + " echo RUN"], capture_output=True)
    assert ran.returncode == code
    assert (b"RUN" in ran.stdout) == (code == 0)
    if code:
        assert b"so it takes no restart" in ran.stderr


def test_executions_unit_restarts_on_the_refusal_code_since_it_never_ends_with_it() -> None:
    assert str(units.RESTART_REFUSED) not in units._PREVENT["execution"].split()


# Shadow's evening step after marketlake's sweep, for #811


def test_only_shadow_on_aws_holds_the_evening_step() -> None:
    for name, place in ENVIRONMENTS.items():
        held = "systemd/ithildin-after-sweep.timer" in host_files(place)
        assert held is (name == "shadow"), name
        assert ("systemd/ithildin-after-sweep.service" in host_files(place)) is held


def test_the_evening_timer_tries_every_ten_minutes_from_1840_to_2140_new_york() -> None:
    calendars = setting(SHADOW["systemd/ithildin-after-sweep.timer"], "OnCalendar")
    times = []
    for line in calendars:
        days, _, clock, zone = line.split(" ")
        assert (days, zone) == ("Mon..Fri", "America/New_York")
        hour, minutes, seconds = clock.split(":")
        assert seconds == "00"
        times += [f"{hour}:{m}" for m in minutes.split(",")]
    wanted = [
        f"{h}:{m}" for h in ("18", "19", "20", "21") for m in ("00", "10", "20", "30", "40", "50")
    ]
    assert times == wanted[4:-1]


def test_the_evening_step_runs_each_component_as_its_own_user_on_the_pin() -> None:
    text = SHADOW["systemd/ithildin-after-sweep.service"]
    assert setting(text, "Type") == ["oneshot"]
    assert setting(text, "OnFailure") == ["ithildin-alarm@%n.service"]
    starts = setting(text, "ExecStart")
    assert len(starts) == 3
    for step, line in zip(("data", "execution", "supervisor"), starts, strict=True):
        assert f"--user {USERS[step]}:{USERS[step]}" in line
        assert f"source=/run/ithildin/own/{step}," in line
        assert "/run/ithildin/pin/pin" in line and "/run/ithildin/release/release" not in line
        assert line.endswith(f"ithildin-after-sweep {step}'")
        # No beat, no release file and no restart switch: the step never restarts.
        assert BEATS not in line and "restart-switch" not in line
        assert "--read-only" in line and "--cap-drop ALL" in line


def test_the_evening_step_ends_inside_its_slot_and_leaves_no_container_behind() -> None:
    text = SHADOW["systemd/ithildin-after-sweep.service"]
    # A try ends before the next slot starts, so two never run at once.
    assert units.AFTER_SWEEP_TIMEOUT < units.AFTER_SWEEP_EVERY.total_seconds()
    assert setting(text, "TimeoutStartSec") == [f"{units.AFTER_SWEEP_TIMEOUT}s"]
    names = [f"ithildin-after-sweep-{step}" for step in ("data", "execution", "supervisor")]
    assert setting(text, "ExecStartPre") == [f"-/usr/bin/docker rm --force {n}" for n in names]
    # A container a timeout left running is removed, so it cannot write beside the next try.
    # Then the try's alarm lines are paged, by a unit the try does not wait for.
    assert setting(text, "ExecStopPost") == [
        *(f"-/usr/bin/docker rm --force {n}" for n in names),
        "-/usr/bin/systemctl start --no-block ithildin-last-pages.service",
    ]


LAST_PAGES = "systemd/ithildin-last-pages.service"


@pytest.mark.parametrize("name", ["shadow", "paper"])
def test_the_stop_ends_by_paging_the_lines_its_units_wrote_as_they_stopped(name: str) -> None:
    text = host_files(ENVIRONMENTS[name])["systemd/ithildin-stop.service"]
    # `ExecStopPost` runs whether the stop succeeded or not, and with no `--no-block` a start
    # that follows the stop finds the journal's one reader gone.
    assert setting(text, "ExecStopPost") == [
        "-/usr/bin/systemctl start ithildin-last-pages.service"
    ]
    (waits,) = setting(text, "TimeoutStopSec")
    assert int(waits.removesuffix("s")) > units.LAST_PAGES_TIMEOUT
    assert LAST_PAGES not in CI and "last-pages" not in CI["systemd/ithildin-stop.service"]


@pytest.mark.parametrize("name", ["shadow", "paper"])
def test_the_last_pages_run_the_forwarder_once_from_its_own_cursor(name: str) -> None:
    text = host_files(ENVIRONMENTS[name])[LAST_PAGES]
    assert setting(text, "Type") == ["oneshot"]
    assert setting(text, "OnFailure") == ["ithildin-alarm@%n.service"]
    # It skips a VM that ran nothing, and a start while the run's forwarder reads the journal.
    assert setting(text, "ExecCondition") == [
        "/usr/bin/test -s /run/ithildin/pin/pin",
        "/bin/sh -c '! /usr/bin/systemctl is-active --quiet ithildin-forwarder.service'",
    ]
    (line,) = setting(text, "ExecStart")
    (own,) = setting(unit_file("forwarder", RELEASE), "ExecStart")
    mounts = {m for m in re.findall(r"--mount (\S+)", own) if BEATS not in m}
    assert set(re.findall(r"--mount (\S+)", line)) == mounts
    assert f"--user {USERS['forwarder']}:{USERS['forwarder']}" in line
    assert "--read-only" in line and "--cap-drop ALL" in line
    # The program ends itself first, then `timeout` ends one that cannot, then systemd.
    assert line.endswith(f"timeout {units.LAST_PAGES_ENDS} ithildin-forwarder --once'")
    assert ONCE_WITHIN < ONCE_ENDS <= units.LAST_PAGES_ENDS - 30
    assert units.LAST_PAGES_ENDS < units.LAST_PAGES_TIMEOUT
    assert setting(text, "TimeoutStartSec") == [f"{units.LAST_PAGES_TIMEOUT}s"]
    # A release from before `--once` follows the journal until `timeout` ends it with 124.
    assert setting(text, "SuccessExitStatus") == ["124"]
    # A failure starts again each minute, with no limit, while the VM is up.
    assert setting(text, "Restart") == ["on-failure"] and setting(text, "RestartSec") == ["60"]
    assert setting(text, "StartLimitIntervalSec") == ["0"]
    # Its own lines page nothing, or a page about a page would follow each.
    assert not RUNTIME_UNIT.fullmatch("ithildin-last-pages.service")


def test_a_vm_with_no_pin_skips_the_evening_try_without_failing_it() -> None:
    text = SHADOW["systemd/ithildin-after-sweep.service"]
    # A VM booted after the morning's pin step holds no pin, and an `ExecCondition` that
    # fails skips the unit rather than failing it, so it pages nothing.
    assert setting(text, "ExecCondition") == ["/usr/bin/test -s /run/ithildin/pin/pin"]


# Paper's overnight replay of an open sample under its newest release, for #918

PAPER = host_files(ENVIRONMENTS["paper"])
REPLAY = "systemd/ithildin-release-replay"


def test_only_paper_holds_the_overnight_replay() -> None:
    for name, place in ENVIRONMENTS.items():
        files = host_files(place)
        assert {f"{REPLAY}.timer" in files, f"{REPLAY}.service" in files} == {name == "paper"}
    named = {name for name in PAPER if "release-replay" in name}
    assert named == {f"{REPLAY}.timer", f"{REPLAY}.service"}


def test_the_replays_timer_tries_every_fifteen_minutes_of_every_night() -> None:
    times = []
    for line in setting(PAPER[f"{REPLAY}.timer"], "OnCalendar"):
        days, clock, zone = line.split(" ")
        assert (days, zone) == ("*-*-*", "America/New_York")
        hour, minutes, seconds = clock.split(":")
        assert seconds == "00"
        times += [int(hour) * 60 + int(m) for m in minutes.split(",")]
    # From 18:00 to 07:45, by the minutes since noon.
    since_noon = sorted((m - 720) % 1440 for m in times)
    assert since_noon == list(range(360, 360 + 13 * 60 + 45 + 1, 15))


def test_the_replay_starts_no_container_without_a_pin_its_own_check_wrote() -> None:
    text = PAPER[f"{REPLAY}.service"]
    assert setting(text, "Type") == ["oneshot"]
    assert setting(text, "OnFailure") == ["ithildin-alarm@%n.service"]
    assert setting(text, "PartOf") == []
    check, line = setting(text, "ExecStart")
    limit = units.RELEASE_REPLAY_CHECK
    script = "/usr/bin/python3 /usr/lib/ithildin/ithildin_provision.py release-replay"
    assert check == f"/usr/bin/timeout {limit} {script}"
    assert line.startswith("/bin/sh -c '[ -s /run/ithildin/release-replay/pin ] || exit 0; ")
    # Never the run's own pin, whose release is the session's.
    assert "source=/run/ithildin/pin," not in line and "/run/ithildin/pin/pin" not in line
    assert "source=/run/ithildin/release-replay,target=/run/ithildin/pin,readonly" in line


def test_the_replay_runs_as_monitoring_with_its_own_state_folder_and_no_more() -> None:
    line = setting(PAPER[f"{REPLAY}.service"], "ExecStart")[1]
    monitoring = setting(RELEASE["systemd/ithildin-monitoring@.service"], "ExecStart")[0]
    user = f"--user {USERS['monitoring']}:{USERS['monitoring']}"
    assert user in line and user in monitoring
    assert line.endswith(" ithildin-release-replay'")
    for flag in ("--read-only", "--cap-drop ALL", "--security-opt no-new-privileges"):
        assert flag in line, flag
    mounts = re.findall(r"source=([^,]+),target=([^, ]+)(,readonly)?", line)
    assert [source for source, _, read in mounts if not read] == [
        "/run/ithildin/state/ithildin-release-replay"
    ]
    assert {source for source, _, _ in mounts} == {
        "/run/ithildin/own/monitoring",
        "/run/ithildin/forwarder",
        "/run/ithildin/release-replay",
        "/run/ithildin/state/ithildin-release-replay",
    }
    folders = PAPER["tmpfiles.d/ithildin.conf"].splitlines()
    assert "d /run/ithildin/release-replay 0755 root root -" in folders
    kept = "0700 ithildin-monitoring ithildin-monitoring -"
    assert f"d /run/ithildin/state/ithildin-release-replay {kept}" in folders


def test_a_replay_past_its_time_is_killed_and_leaves_no_container_behind() -> None:
    text = PAPER[f"{REPLAY}.service"]
    assert setting(text, "TimeoutStartSec") == [f"{units.RELEASE_REPLAY_TIMEOUT}s"]
    remove = ["-/usr/bin/docker rm --force ithildin-release-replay"]
    assert setting(text, "ExecStartPre") == remove == setting(text, "ExecStopPost")


def test_the_replays_program_is_one_the_image_installs() -> None:
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["scripts"]
    module, _, name = scripts["ithildin-release-replay"].partition(":")
    assert callable(getattr(importlib.import_module(module), name))
