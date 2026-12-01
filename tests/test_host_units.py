"""The host's units, users and directories under host/, as runtime/units.py writes them, for #320.

CI's `units` job runs the `ci` set under the runner's systemd. These tests hold
what that job cannot reach on every pull request in a second: that each
committed file is what the release's table writes, the restart rules each unit
carries, the stop timer's bound against every day of the session table, the
fence on every container, and that `ci`'s units differ from `shadow`'s only in
the folders they mount and the registry they pull from.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from ithildinruntime.core import check_times, load_sessions
from ithildinruntime.runtime.deployment import (
    ENVIRONMENTS,
    SESSION_STOP,
    WORKERS,
    stop_calendar,
    timer_calendar,
)
from ithildinruntime.runtime.forwarder import RUNTIME_UNIT
from ithildinruntime.runtime.supervisor.deadline import STALL_AFTER_CLOSE
from ithildinruntime.runtime.units import (
    INSTANCES,
    RESTARTS,
    STOP_TIMEOUTS,
    USERS,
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
            assert setting(text, "PartOf") == ["ithildin.target"], name


@pytest.mark.parametrize("component", [*CONTAINERS, "watchdog"])
def test_each_unit_restarts_up_to_its_cap_and_pages_each_failure(component: str) -> None:
    text = SHADOW[f"systemd/ithildin-{component}.service"] if component == "watchdog" else None
    text = text or unit_file(component)
    assert setting(text, "OnFailure") == ["ithildin-alarm@%n.service"]
    if component == "execution":
        # No start limit, a restart on any exit, and a back-off to five minutes, so a crash
        # loop pages 3600 / 300 = 12 times an hour at most.
        assert setting(text, "StartLimitIntervalSec") == ["0"]
        assert setting(text, "StartLimitBurst") == []
        assert setting(text, "Restart") == ["always"]
        assert setting(text, "RestartSec") == ["5s"]
        assert setting(text, "RestartSteps") == ["6"]
        assert setting(text, "RestartMaxDelaySec") == ["5min"]
        assert setting(text, "RestartPreventExitStatus") == []
        return
    # The burst counts the first start, so a cap of N restarts is a burst of N + 1.
    assert setting(text, "StartLimitBurst") == [str(RESTARTS[component] + 1)]
    assert setting(text, "StartLimitIntervalSec") == ["1d"]
    assert setting(text, "Restart") == ["on-failure"]
    assert setting(text, "RestartSec") == ["15s"]
    prevent = {"supervisor": ["2 3 4 5 6"], "forwarder": ["2"], "watchdog": []}
    assert setting(text, "RestartPreventExitStatus") == prevent.get(component, ["2 6"])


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
def test_each_container_is_fenced_and_mounts_only_its_own(component: str) -> None:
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
    instance = "ithildin-" + component + ("-%i" if component in WORKERS else "")
    assert f"--name {instance} " in start
    assert setting(text, "ExecStartPre")[0] == f"-/usr/bin/docker rm --force {instance}"
    assert setting(text, "ExecStop")[0].startswith("-/usr/bin/docker stop --timeout ")
    assert setting(text, "ExecStop")[0].endswith(f" {instance}")
    assert setting(text, "ExecStopPost") == [
        "-/usr/bin/python3 /usr/lib/ithildin/ithildin_host.py stopped %n"
    ]
    # Each worker runs the release file's first line, and the supervisor and forwarder the pin.
    source = "release/release" if component in WORKERS else "pin/pin"
    assert f'"ghcr.io/l3a0/ithildin-runtime@$$(/usr/bin/head -n1 /run/ithildin/{source})"' in start
    assert start.endswith(f" ithildin-{component}'")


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
            assert f"d /run/ithildin/stops/ithildin-{component}@{n} 0700 {owner} 7d" in tmpfiles
    assert len(set(USERS.values())) == len(USERS)
    assert all(60000 < uid < 61184 for uid in USERS.values())


def test_ci_differs_from_shadow_only_in_its_folders_and_registry() -> None:
    assert set(CI) == set(SHADOW)
    for name, text in CI.items():
        if name == "tmpfiles.d/ithildin.conf":
            kept = [line for line in text.splitlines() if "/srv/ithildin" not in line]
            assert [line for line in kept if not line.startswith("# The folders")] == (
                SHADOW[name].splitlines()
            )
            continue
        plain = re.sub(r" --mount type=bind,source=/srv/ithildin/[a-z-]+,target=[^ ]+", "", text)
        plain = plain.replace("localhost:5000/ithildin-runtime@", "ghcr.io/l3a0/ithildin-runtime@")
        assert plain == SHADOW[name], name
    folders = {
        component: re.findall(r"source=/srv/ithildin/([a-z-]+)", unit_file(component, CI))
        for component in CONTAINERS
    }
    assert folders["data"] == ["lake", "lake-live", "store", "pipes"]
    assert folders["forwarder"] == []
    assert all(
        folders[c] == ["store", "pipes"] for c in CONTAINERS if c not in ("data", "forwarder")
    )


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
            assert user == group and (user == "root" or user in {f"ithildin-{c}" for c in USERS})
            assert age in ("-", "7d"), line
        else:
            assert (mode, user, group, age) == ("-", "-", "-", "-") and len(argument) == 1, line
    assert (
        "d /run/ithildin/host 0700 root root -"
        in host_files(ENVIRONMENTS[name])["tmpfiles.d/ithildin.conf"].splitlines()
    )
