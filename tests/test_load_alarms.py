"""The load alarms: near the 1x limit, and at the level where the rewrite's planning starts.

`docs/halts-and-drills.md`'s rows "Load nears the 1x limit" and "Load reaches the
level where the rewrite's planning starts" drill these in CI. They hold five things.

1. `release_load` judges the day's decisions for each session, their shortest
   gap, the portfolios in an environment and the deployments on a VM group,
   each at its boundary, a full session and a half day included.
2. The watch pages the release's findings once, at its first tick, a lasting one
   under `load/` once in an environment whatever run meets it, and a computation
   that raises pages rather than reading as no load.
3. The watch reads the VM's memory and CPU through a fake `Host`, never the
   runner's `/proc`, records each reading as a `LOAD` line, and pages a use past
   its limit or a reading that fails, once per measure, VM and hour.
4. Every prefix monitoring claims a page under is one the sweep reads, so a
   claim left unsent under `load/` is pushed again and holds the ping.
5. `parts_for` and `serve` hand monitoring the release's load and the `/proc`
   reader, and `MonitoringWorker` hands both to its watch.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from ithildinruntime.adapters import ProcHost
from ithildinruntime.core import (
    Mode,
    Plan,
    PlanDecision,
    flag_claim_key,
    load_claim_key,
    load_sent_key,
    load_sessions,
    page_claim_key,
    run_stop_key,
    sha256_of,
)
from ithildinruntime.monitoring import (
    CLAIM_LIMIT,
    CPU_LIMIT,
    LOAD_NEAR,
    LOAD_PLANNING,
    LoadFinding,
    Paged,
    Watch,
    cpu_times,
    memory_of,
)
from ithildinruntime.runtime.deployment import (
    ENVIRONMENTS,
    PLANNING_LEVEL,
    Deployment,
    release_load,
)
from ithildinruntime.runtime.monitoring_worker import MonitoringWorker
from tests.test_monitoring import DEPLOYMENT, RUN, TABLE, World

SHADOW = ENVIRONMENTS["shadow"]
SESSIONS = load_sessions()
FULL = date(2026, 11, 30)
HALF = date(2026, 11, 27)
BOOT = "0b5f6a9e-1c2d-4e3f-8a7b-9c0d1e2f3a4b"
MEMINFO = "MemTotal:        3903448 kB\nMemFree:          100000 kB\nMemAvailable:   {} kB\n"


def plan_of(times: list[datetime], run: str = RUN) -> Plan:
    decisions = tuple(PlanDecision(at=at, strategies=("chan_bollinger",)) for at in times)
    return Plan(
        format=1, deployment="shadow", run=run, mode=Mode.SHADOW, release="r1", decisions=decisions
    )


def spaced(day: date, count: int, seconds: float) -> list[datetime]:
    opened = SESSIONS.session(day).open
    return [opened + timedelta(seconds=seconds * n) for n in range(count)]


def deployments(count: int) -> tuple[Deployment, ...]:
    return tuple(
        Deployment(
            f"d{n}", f"a{n}", {"chan_bollinger": SHADOW.deployment.schedules["chan_bollinger"]}
        )
        for n in range(count)
    )


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def has(world: World, key: str) -> bool:
    return key in world.store.list(key.rsplit("/", 1)[0] + "/", None)


def named(found: tuple[LoadFinding, ...]) -> list[tuple[bool, str, str, bool]]:
    return [(f.planning, f.parameter, f.level, f.lasting) for f in found]


# 1. What the release fixes


def test_todays_shadow_release_and_plan_page_nothing() -> None:
    times = [SESSIONS.session(FULL).close - timedelta(minutes=20)]
    assert release_load(SHADOW, plan_of(times), sessions=SESSIONS) == ()


@pytest.mark.parametrize(("day", "under"), [(FULL, 292), (HALF, 157)])
def test_the_days_decisions_page_past_75_percent_of_the_session(day: date, under: int) -> None:
    # 80 seconds apart is a minute over 0.75, the gap at the limit, which does not page.
    assert release_load(SHADOW, plan_of(spaced(day, under, 80)), sessions=SESSIONS) == ()
    found = release_load(SHADOW, plan_of(spaced(day, under + 1, 79)), sessions=SESSIONS)
    stamp = f"{day:%Y%m%d}"
    assert named(found) == [(False, "decisions", stamp, False), (False, "gap", stamp, False)]
    minutes = 390 if day == FULL else 210
    assert f"holds {under + 1} decisions" in found[0].reason
    assert f"its limit of {minutes}" in found[0].reason


def test_two_decisions_closer_than_80_seconds_page_the_gap_alone() -> None:
    found = release_load(SHADOW, plan_of(spaced(FULL, 2, 79)), sessions=SESSIONS)
    assert named(found) == [(False, "gap", "20261130", False)]
    assert "79 seconds apart" in found[0].reason and "80 seconds" in found[0].reason


def test_decisions_are_counted_for_each_session_of_the_plan() -> None:
    times = spaced(HALF, 158, 79) + spaced(FULL, 2, 600)
    found = release_load(SHADOW, plan_of(times), sessions=SESSIONS)
    assert [(f.parameter, f.level) for f in found] == [
        ("decisions", "20261127"),
        ("gap", "20261127"),
    ]


def test_portfolios_page_at_the_level_and_a_second_deployment_pages_the_group() -> None:
    plan = plan_of([])
    assert release_load(SHADOW, plan, deployments(1), SESSIONS) == ()
    assert named(release_load(SHADOW, plan, deployments(2), SESSIONS)) == [
        (False, "vm_group_deployments", "2", True)
    ]
    assert named(release_load(SHADOW, plan, deployments(PLANNING_LEVEL - 1), SESSIONS)) == [
        (False, "vm_group_deployments", "2", True)
    ]
    for count in (PLANNING_LEVEL, PLANNING_LEVEL + 1):
        found = release_load(SHADOW, plan, deployments(count), SESSIONS)
        assert named(found) == [
            (True, "portfolios", "8", True),
            (False, "vm_group_deployments", "2", True),
        ]
        assert f"lists {count} portfolios in the shadow environment" in found[0].reason


# 2. The watch pages what the release fixes


def watch_of(world: World, run: str = RUN, **given: object) -> tuple[Watch, list[str]]:
    """A watch of `run`, whose stop is stored, so its supervisor check pages nothing."""
    data = b"{}"
    if not has(world, run_stop_key(DEPLOYMENT, run)):
        world.store.create(run_stop_key(DEPLOYMENT, run), data, sha256_of(data))
    lines: list[str] = []
    made = Watch(
        pages=world.pages,
        store=world.store,
        deployment=DEPLOYMENT,
        run=run,
        timer=world.timer,
        clock=None,
        record=lines.append,
        **given,  # type: ignore[arg-type]
    )
    return made, lines


def test_the_release_load_pages_once_at_the_first_tick(world: World) -> None:
    asked: list[int] = []

    def load() -> list[LoadFinding]:
        asked.append(1)
        return list(release_load(SHADOW, plan_of(spaced(FULL, 2, 30)), deployments(8), SESSIONS))

    made, _ = watch_of(world, load=load)
    assert made.tick() == [Paged.SENT] * 3
    world.timer.move(10)
    assert made.tick() == [] and asked == [1]
    assert [(a.cause, a.row) for a in world.channel.alarms] == [
        ("monitoring.load-near:gap", LOAD_NEAR.row),
        ("monitoring.load-planning:portfolios", LOAD_PLANNING.row),
        ("monitoring.load-near:vm_group_deployments", LOAD_NEAR.row),
    ]
    assert has(world, page_claim_key(DEPLOYMENT, RUN, "load-gap-20261130"))
    assert has(world, load_claim_key("portfolios", "8"))
    assert has(world, load_sent_key("vm_group_deployments", "2"))


def test_a_lasting_page_is_not_paged_again_by_a_later_run(world: World) -> None:
    def load() -> list[LoadFinding]:
        return list(release_load(SHADOW, plan_of([]), deployments(9), SESSIONS))

    first, _ = watch_of(world, load=load)
    first.tick()
    later, _ = watch_of(world, run="2026-12-01", load=load)
    assert later.tick() == [Paged.QUIET, Paged.QUIET]
    assert len(world.channel.alarms) == 2


def test_a_load_that_cannot_be_computed_pages_rather_than_reading_as_none(world: World) -> None:
    def load() -> list[LoadFinding]:
        raise KeyError("no such session")

    made, _ = watch_of(world, load=load)
    assert made.tick() == [Paged.SENT]
    assert made.tick() == []
    (alarm,) = world.channel.alarms
    assert alarm.cause == "monitoring.load-near:release" and "KeyError" in alarm.reason
    assert "Nothing reads it as no load" in alarm.reason


# 3. The VM's memory and CPU


class FakeHost:
    """A `Host` whose readings a test sets, and which raises where a reading is `None`."""

    def __init__(self, available_kb: int = 3_000_000) -> None:
        self.memory: str | None = MEMINFO.format(available_kb)
        self.busy = 0
        self.total = 0
        self.cpu_broken = False

    def meminfo(self) -> str:
        if self.memory is None:
            raise FileNotFoundError("/proc/meminfo")
        return self.memory

    def stat(self) -> str:
        if self.cpu_broken:
            return "intr 1 2 3\n"
        idle = self.total - self.busy
        return f"cpu  {self.busy} 0 0 {idle} 0 0 0 0 0 0\ncpu0 1 0 0 1 0 0 0 0 0 0\n"

    def run(self, seconds: float, share: float) -> None:
        """Count `seconds` of CPU time at `share` busy, in 100 ticks a second."""
        self.total += round(seconds * 100)
        self.busy += round(seconds * 100 * share)


def test_memory_past_75_percent_pages_once_an_hour_and_records_a_load_line(world: World) -> None:
    host = FakeHost(available_kb=3_000_000)
    made, lines = watch_of(world, host=host, boot=BOOT)
    host.run(10, 0.05)
    assert made.tick() == []
    (line,) = lines
    assert line.startswith("LOAD ")
    read = json.loads(line[5:])
    assert read["boot"] == BOOT and read["memory"]["total_kb"] == 3903448
    assert read["memory"]["used"] == round(1 - 3_000_000 / 3903448, 4)
    assert read["cpu"]["hour"] is None
    host.memory = MEMINFO.format(975_000)
    assert made.tick() == [Paged.SENT]
    world.timer.move(10)
    host.run(10, 0.05)
    assert made.tick() == [Paged.QUIET]
    world.timer.move(3600)
    host.run(3600, 0.05)
    assert made.tick() == [Paged.SENT]
    first, second = world.channel.alarms
    assert first.cause == f"monitoring.load-near:memory:{BOOT}"
    assert "past its limit of 75%" in first.reason and BOOT in first.reason
    assert first.reason == second.reason


def test_memory_just_under_75_percent_does_not_page(world: World) -> None:
    host = FakeHost(available_kb=3903448 // 4 + 1)
    made, _ = watch_of(world, host=host, boot=BOOT)
    assert made.tick() == []


def test_a_memory_reading_that_fails_pages_and_never_reads_as_zero(world: World) -> None:
    host = FakeHost()
    host.memory = None
    made, lines = watch_of(world, host=host, boot=BOOT)
    assert made.tick() == [Paged.SENT]
    (alarm,) = world.channel.alarms
    assert alarm.cause == f"monitoring.load-near:memory-unread:{BOOT}"
    assert "FileNotFoundError" in alarm.reason
    assert json.loads(lines[0][5:])["memory"] == {"failed": "FileNotFoundError"}


def test_cpu_pages_only_once_a_whole_hour_averages_past_15_percent(world: World) -> None:
    host = FakeHost()
    made, lines = watch_of(world, host=host, boot=BOOT)
    host.run(10, 0.5)
    made.tick()
    for _ in range(359):
        world.timer.move(10)
        host.run(10, 0.5)
        assert made.tick() == []
    world.timer.move(10)
    host.run(10, 0.5)
    assert made.tick() == [Paged.SENT]
    (alarm,) = world.channel.alarms
    assert alarm.cause == f"monitoring.load-near:cpu:{BOOT}"
    assert "averaged 50.0%" in alarm.reason and f"{CPU_LIMIT:.0%}" in alarm.reason
    assert json.loads(lines[-1][5:])["cpu"]["hour"] == 0.5


@pytest.mark.parametrize(("steady", "burst"), [(0.15, 0.15), (0.10, 1.0)])
def test_cpu_at_its_limit_or_a_minutes_burst_pages_nothing(
    world: World, steady: float, burst: float
) -> None:
    host = FakeHost()
    made, _ = watch_of(world, host=host, boot=BOOT)
    host.run(10, steady)
    made.tick()
    for n in range(400):
        world.timer.move(10)
        host.run(10, burst if 200 <= n < 206 else steady)
        assert made.tick() == []


def test_a_cpu_reading_that_fails_or_goes_back_pages(world: World) -> None:
    host = FakeHost()
    host.cpu_broken = True
    made, _ = watch_of(world, host=host, boot=BOOT)
    assert made.tick() == [Paged.SENT]
    host.cpu_broken = False
    world.timer.move(3600)
    host.run(10, 0.1)
    made.tick()
    host.total -= 100
    world.timer.move(10)
    assert made.tick() == [Paged.SENT]
    causes = [a.cause for a in world.channel.alarms]
    assert causes == [f"monitoring.load-near:cpu-unread:{BOOT}"] * 2


def test_a_cpu_counter_that_stands_still_for_an_hour_pages_as_unread(world: World) -> None:
    host = FakeHost()
    host.run(10, 0.1)
    made, _ = watch_of(world, host=host, boot=BOOT)
    assert made.tick() == []
    world.timer.move(1800)
    assert made.tick() == []
    world.timer.move(1800)
    assert made.tick() == [Paged.SENT]
    (alarm,) = world.channel.alarms
    assert alarm.cause == f"monitoring.load-near:cpu-unread:{BOOT}"
    assert "ValueError" in alarm.reason


def test_two_vms_page_apart(world: World) -> None:
    for boot in (BOOT, "other-boot"):
        made, _ = watch_of(world, host=FakeHost(available_kb=10), boot=boot)
        assert made.tick() == [Paged.SENT]
    assert len(world.channel.alarms) == 2


def test_a_watch_that_reads_the_host_needs_the_vms_boot(world: World) -> None:
    with pytest.raises(ValueError, match="boot id"):
        watch_of(world, host=FakeHost())


def test_the_readings_parse_proc_and_refuse_what_they_cannot_read(tmp_path: Path) -> None:
    assert memory_of(MEMINFO.format(1000)) == (3903448, 1000)
    for bad in ("MemTotal: 10 kB\n", "MemTotal: x kB\nMemAvailable: 1 kB\n", MEMINFO.format(10**9)):
        with pytest.raises(ValueError):
            memory_of(bad)
    assert cpu_times("cpu  10 1 2 100 3 4 5 6 7 8\n") == (22, 131)
    for bad in ("cpu0 1 2 3 4 5 6 7 8\n", "cpu 1 2 3\n"):
        with pytest.raises(ValueError):
            cpu_times(bad)
    (tmp_path / "meminfo").write_text("m")
    (tmp_path / "stat").write_text("s")
    assert (ProcHost(tmp_path).meminfo(), ProcHost(tmp_path).stat()) == ("m", "s")


# 4. The sweep reads every prefix monitoring claims under


def test_every_prefix_monitoring_claims_under_is_one_the_sweep_reads(world: World) -> None:
    source = Path(__file__).resolve().parents[1] / "src" / "ithildinruntime" / "monitoring"
    called = set()
    for path in source.glob("*.py"):
        called |= set(re.findall(r"\b(\w+_claim_key)\(", path.read_text()))
    assert called == {"page_claim_key", "flag_claim_key", "load_claim_key"}
    made, _ = watch_of(world)
    prefixes = made._prefixes()
    for key in (
        page_claim_key(DEPLOYMENT, RUN, "x"),
        flag_claim_key(DEPLOYMENT, "GLD", "x"),
        load_claim_key("portfolios", "8"),
    ):
        assert any(key.startswith(prefix) for prefix in prefixes), key


def test_a_load_claim_left_unsent_is_pushed_again_and_holds_the_ping(world: World) -> None:
    claim = load_claim_key("portfolios", "8")
    world.channel.refuse = True
    world.pages_of("monitoring@before").page(LOAD_PLANNING("eight portfolios"), claim)
    world.channel.refuse = False
    made, _ = watch_of(world)
    made.hold_unsent()
    assert world.pages.owed == (claim,)
    world.timer.move(CLAIM_LIMIT.total_seconds())
    assert made.tick() == [Paged.SENT]
    assert has(world, load_sent_key("portfolios", "8"))


# 5. The wiring


def test_monitorings_worker_hands_the_release_load_and_the_host_to_its_watch(
    world: World,
) -> None:
    plan = plan_of(spaced(FULL, 2, 30))
    made = MonitoringWorker(
        mode=Mode.SHADOW,
        storage=world.storage,
        store=world.store,
        alerts=world.channel,
        timer=world.timer,
        clock=None,
        plan=plan,
        deployment=DEPLOYMENT,
        table=TABLE,
        record=world.lines.append,
        load=lambda given: release_load(SHADOW, given, sessions=SESSIONS),
        host=FakeHost(available_kb=10),
        boot=BOOT,
    )
    assert made.watch is not None
    assert made.watch.tick() == [Paged.SENT, Paged.SENT]
    assert [a.cause for a in world.channel.alarms] == [
        "monitoring.load-near:gap",
        f"monitoring.load-near:memory:{BOOT}",
    ]


def test_a_backtests_monitoring_judges_no_load(world: World) -> None:
    def load(given: Plan) -> list[LoadFinding]:
        raise AssertionError("a backtest computes no load")

    made = MonitoringWorker(
        mode=Mode.BACKTEST,
        storage=world.storage,
        store=world.store,
        alerts=world.channel,
        timer=world.timer,
        clock=None,
        plan=plan_of([]),
        deployment=DEPLOYMENT,
        table=TABLE,
        record=world.lines.append,
        load=load,
        host=FakeHost(available_kb=10),
        boot=BOOT,
    )
    assert made.watch is None and world.channel.alarms == []


def test_the_shadow_release_passes_through_the_time_decided_at_close_minus_20() -> None:
    at = datetime(2026, 11, 30, 20, 40, tzinfo=UTC)
    assert SESSIONS.opened_by(at).day == FULL
    assert release_load(SHADOW, plan_of([at]), sessions=SESSIONS) == ()
