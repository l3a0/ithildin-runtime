"""The load alarms: near the 1x limit, and at the level where the rewrite's planning starts.

`docs/halts-and-drills.md`'s rows "Load nears the 1x limit" and "Load reaches the
level where the rewrite's planning starts" drill these in CI. They hold six things.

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
6. The CPU baseline the watch judges against is AWS's baseline for every machine
   named under `infra/`, so a change of machine moves it too.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest

from ithildinruntime import core
from ithildinruntime.adapters import ProcHost
from ithildinruntime.core import (
    Halt,
    Mode,
    Plan,
    PlanDecision,
    flag_claim_key,
    journal_page_claim_key,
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
from ithildinruntime.monitoring.load import CPU_BASELINE
from ithildinruntime.runtime.deployment import (
    ENVIRONMENTS,
    PLANNING_LEVEL,
    Deployment,
    release_load,
)
from ithildinruntime.runtime.monitoring_worker import MonitoringWorker
from tests.test_monitoring import DEPLOYMENT, FIRST, RUN, TABLE, World

SHADOW = ENVIRONMENTS["shadow"]
SESSIONS = load_sessions()
FULL = date(2026, 11, 30)
HALF = date(2026, 11, 27)
BOOT = "0b5f6a9e-1c2d-4e3f-8a7b-9c0d1e2f3a4b"
MEMINFO = "MemTotal:        3903448 kB\nMemFree:          100000 kB\nMemAvailable:   {} kB\n"


def plan_of(times: list[datetime], run: str = RUN) -> Plan:
    decisions = tuple(PlanDecision(at=at, strategies=("chan_bollinger",)) for at in times)
    return Plan(
        format=1,
        deployment="shadow",
        run=run,
        mode=Mode.SHADOW,
        release="r1",
        decisions=decisions,
        pings=(),
    )


def spaced(day: date, count: int, seconds: float) -> list[datetime]:
    opened = SESSIONS.session(day).open
    return [opened + timedelta(seconds=seconds * n) for n in range(count)]


def deployments(count: int) -> tuple[Deployment, ...]:
    return tuple(
        Deployment(f"d{n}", f"a{n}", dict(SHADOW.deployment.schedules)) for n in range(count)
    )


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def has(world: World, key: str) -> bool:
    return key in world.store.list(key.rsplit("/", 1)[0] + "/", None)


def named(found: tuple[LoadFinding, ...]) -> list[tuple[bool, str, str, bool]]:
    return [(f.planning, f.parameter, f.level, f.lasting) for f in found]


# 1. What the release fixes


@pytest.mark.parametrize(("day", "count"), [(FULL, 18), (HALF, 9)])
def test_todays_shadow_release_and_plan_page_nothing(day: date, count: int) -> None:
    assert SHADOW.deployments == (SHADOW.deployment,)
    # Shadow's one strategy decides every 20 minutes from 10:00 to close-20, 15:00 UTC to
    # 20:40 UTC on a full day in November and 17:40 UTC on the half day.
    plan = core.build_plan(
        deployment=SHADOW.deployment.name,
        mode=Mode.SHADOW,
        release="r1",
        schedules=SHADOW.deployment.schedules,
        first=day,
        last=day,
    ).plan
    times = [d.at for d in plan.decisions]
    assert len(times) == count and times[0] == datetime.combine(day, time(15), UTC)
    assert times[-1] == SESSIONS.session(day).close - timedelta(minutes=20)
    assert release_load(SHADOW, plan, sessions=SESSIONS) == ()


def test_the_count_follows_every_deployment_the_environment_lists() -> None:
    listed = deployments(PLANNING_LEVEL)

    class Listing:
        name = "shadow"
        deployments = listed

    found = release_load(Listing(), plan_of([]), sessions=SESSIONS)  # type: ignore[arg-type]
    assert [f.parameter for f in found] == ["portfolios", "vm_group_deployments"]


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


def test_the_count_past_the_limit_pages_alone_where_every_gap_is_80_seconds() -> None:
    found = release_load(SHADOW, plan_of(spaced(FULL, 293, 80)), sessions=SESSIONS)
    assert named(found) == [(False, "decisions", "20261130", False)]


def test_a_close_pair_late_in_the_session_pages_the_gap() -> None:
    times = spaced(FULL, 3, 600)
    times.append(times[-1] + timedelta(seconds=79))
    found = release_load(SHADOW, plan_of(times), sessions=SESSIONS)
    assert named(found) == [(False, "gap", "20261130", False)]


def test_two_full_sessions_of_200_decisions_each_page_nothing() -> None:
    times = spaced(date(2026, 11, 25), 200, 100) + spaced(FULL, 200, 100)
    assert release_load(SHADOW, plan_of(times), sessions=SESSIONS) == ()


def test_a_decision_the_session_table_cannot_place_raises_rather_than_counting_less() -> None:
    times = spaced(FULL, 2, 600) + [datetime(2200, 1, 2, 15, 0, tzinfo=UTC)]
    with pytest.raises(Halt):
        release_load(SHADOW, plan_of(times), sessions=SESSIONS)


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
    assert f"read at {FIRST:%Y-%m-%dT%H:%M}Z" in first.reason
    assert first.reason.split(", read at")[0] == second.reason.split(", read at")[0]
    assert first.reason != second.reason


@pytest.mark.parametrize("available_kb", [3903448 // 4, 3903448 // 4 + 1])
def test_memory_at_or_just_under_75_percent_does_not_page(world: World, available_kb: int) -> None:
    assert 1 - (3903448 // 4) / 3903448 == 0.75
    host = FakeHost(available_kb=available_kb)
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
    assert f"read at {FIRST:%Y-%m-%dT%H:%M}Z" in alarm.reason
    assert json.loads(lines[0][5:])["memory"] == {"failed": "FileNotFoundError"}


def test_cpu_pages_only_once_a_whole_hour_averages_past_its_limit(world: World) -> None:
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
    assert "averaged 50.0%" in alarm.reason and "past its limit of 22.5%" in alarm.reason
    assert "baseline of 30%" in alarm.reason
    assert f"read at {FIRST + timedelta(hours=1):%Y-%m-%dT%H:%M}Z" in alarm.reason
    assert json.loads(lines[-1][5:])["cpu"]["hour"] == 0.5


def test_cpu_one_tick_in_a_thousand_past_its_limit_pages(world: World) -> None:
    host = FakeHost()
    made, _ = watch_of(world, host=host, boot=BOOT)
    host.run(10, 0.226)
    made.tick()
    for _ in range(360):
        world.timer.move(10)
        host.run(10, 0.226)
        found = made.tick()
    assert found == [Paged.SENT] and "averaged 22.6%" in world.channel.alarms[0].reason


def test_the_cpu_window_moves_so_a_busy_hour_stops_paging_once_it_has_passed(
    world: World,
) -> None:
    host = FakeHost()
    made, _ = watch_of(world, host=host, boot=BOOT)
    host.run(10, 0.5)
    made.tick()
    for _ in range(360):
        world.timer.move(10)
        host.run(10, 0.5)
        made.tick()
    assert len(world.channel.alarms) == 1
    for _ in range(360):
        world.timer.move(10)
        host.run(10, 0.05)
        made.tick()
    paged = len(world.channel.alarms)
    for _ in range(400):
        world.timer.move(10)
        host.run(10, 0.05)
        assert made.tick() == []
    assert len(world.channel.alarms) == paged


@pytest.mark.parametrize(("steady", "burst"), [(0.225, 0.225), (0.15, 1.0)])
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


def test_a_busy_counter_that_goes_back_while_the_total_grows_pages(world: World) -> None:
    host = FakeHost()
    host.run(10, 0.5)
    made, _ = watch_of(world, host=host, boot=BOOT)
    assert made.tick() == []
    host.total += 1000
    host.busy -= 10
    world.timer.move(10)
    assert made.tick() == [Paged.SENT]
    assert world.channel.alarms[0].cause == f"monitoring.load-near:cpu-unread:{BOOT}"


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


def test_the_watch_reads_the_vm_through_proc_host(world: World, tmp_path: Path) -> None:
    (tmp_path / "meminfo").write_text(MEMINFO.format(100))
    (tmp_path / "stat").write_text("cpu  10 0 0 90 0 0 0 0 0 0\n")
    made, lines = watch_of(world, host=ProcHost(tmp_path), boot=BOOT)
    assert made.tick() == [Paged.SENT]
    read = json.loads(lines[0][5:])
    assert read["memory"]["available_kb"] == 100 and read["cpu"]["total"] == 100
    assert world.channel.alarms[0].cause == f"monitoring.load-near:memory:{BOOT}"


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
    for bad in (
        "MemTotal: 10 kB\n",
        "MemTotal: x kB\nMemAvailable: 1 kB\n",
        "MemTotal: 0 kB\nMemAvailable: 0 kB\n",
        "MemTotal: 10 MB\nMemAvailable: 1 MB\n",
        MEMINFO.format(10**9),
    ):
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
    assert called == {
        "page_claim_key",
        "flag_claim_key",
        "load_claim_key",
        "journal_page_claim_key",
    }
    made, _ = watch_of(world)
    prefixes = made._prefixes()
    for key in (
        page_claim_key(DEPLOYMENT, RUN, "x"),
        flag_claim_key(DEPLOYMENT, "GLD", "x"),
        load_claim_key("portfolios", "8"),
        journal_page_claim_key(DEPLOYMENT, "paper-1", "entry-7"),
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


@pytest.mark.parametrize(
    ("release", "available_kb", "owed_part"),
    [
        (True, None, "load/"),  # the release's load alone
        (False, 10, "/load-memory-"),  # the VM's memory alone
    ],
)
def test_a_refused_load_page_on_the_tick_withholds_a_ping_only_entry_due_on_it(
    tmp_path: Path, release: bool, available_kb: int | None, owed_part: str
) -> None:
    """The watch reads each kind of load before it takes an entry, so a page of either that
    it could not push keeps the holiday's one ping back and the dead-man check goes down,
    rather than the run's stop landing over a page nobody saw."""
    from ithildinruntime.core import (
        RUN_RECORD_FORMAT,
        LoneLegRun,
        MatchRecord,
        PingEntry,
        decode,
        encode,
        lone_leg_key,
        match_key,
        ping_entry_key,
        sha256_of,
    )

    ping = datetime(2026, 12, 25, 20, 40, tzinfo=UTC)
    world = World(tmp_path)
    world.timer.at = ping
    # The supervisor's outcome match and execution's lone-leg check ran a minute before, so
    # neither job owes a page.
    ran = ping - timedelta(minutes=1)
    made_record = MatchRecord(RUN_RECORD_FORMAT, DEPLOYMENT, "2026-12-25", 0, 0, 0, "nothing", ran)
    data = encode(made_record)
    world.store.create(match_key(DEPLOYMENT, "2026-12-25", ran), data, sha256_of(data))
    data = encode(LoneLegRun(RUN_RECORD_FORMAT, DEPLOYMENT, "2026-12-25", 0, 0, ran))
    world.store.create(lone_leg_key(DEPLOYMENT, "2026-12-25", ran), data, sha256_of(data))
    world.channel.refuse = True
    plan = Plan(
        format=1,
        deployment=DEPLOYMENT,
        run="2026-12-25",
        mode=Mode.SHADOW,
        release="r1",
        decisions=(),
        pings=(ping,),
    )
    finding = LoadFinding(False, "decisions", "near", "a finding the release fixes", True)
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
        load=lambda given: (finding,) if release else (),
        host=FakeHost() if available_kb is None else FakeHost(available_kb=available_kb),
        boot=BOOT,
    )
    assert made.watch is not None
    made.watch.tick()
    entry = decode(world.store.get(ping_entry_key(DEPLOYMENT, "2026-12-25", ping)), PingEntry)
    assert world.channel.pings == 0
    assert entry.sent is False
    owed = made.pages.owed
    assert len(owed) == 1 and owed_part in owed[0], owed


# AWS's baseline for each burstable machine shadow could run, as a share of each vCPU, from
# https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/burstable-credits-baseline-concepts.html,
# read 2026-12-03. A machine missing here fails the test below until its row is added.
BASELINES = {"t4g.small": 0.20, "t4g.medium": 0.20, "t4g.large": 0.30, "t4g.xlarge": 0.40}


# A quoted EC2 machine type: a family, which may hold a hyphen as `m7i-flex` does, then a size,
# which may be a metal size such as `metal-24xl`. The whole quoted string must be the type, so a
# sentence that names one is not read, and neither is an RDS or cache type such as `db.t4g.large`.
MACHINE_TYPE = re.compile(
    r'"([a-z][a-z0-9-]*\.(?:nano|micro|small|medium|large|[0-9]*xlarge|metal(?:-[0-9]+xl)?))"'
)

# Every file OpenTofu reads configuration or inputs from. A `.tftest.hcl` file is left out,
# because `tofu test` launches no VM that monitoring watches.
TOFU_FILES = ("*.tf", "*.tofu", "*.tfvars", "*.tf.json", "*.tofu.json", "*.tfvars.json")


def machines_named_under(folder: Path) -> dict[str, list[str]]:
    """Every quoted machine type in every OpenTofu file under `folder`, by file.

    It reads a type wherever it sits: a resource, a module input, a variable's default, a value,
    a list of allowed types or a comment, so each counts as a machine. It skips `.terraform/`,
    which holds modules and providers that `tofu init` downloaded rather than this repository's own.
    """
    named = {}
    for path in sorted(path for form in TOFU_FILES for path in folder.rglob(form)):
        if ".terraform" in path.relative_to(folder).parts:
            continue
        found = MACHINE_TYPE.findall(path.read_text(encoding="utf-8"))
        if found:
            named[path.relative_to(folder).as_posix()] = found
    return named


def test_the_machine_scan_reads_every_place_a_type_can_be_named(tmp_path: Path) -> None:
    files = {
        "env/vm.tf": 'resource "x" "y" {\n  instance_type = "t4g.large"\n}\n',
        "env/main.tf": 'module "m" {\n  machine = "m7i-flex.large"\n}\n',
        "mod/variables.tf": 'variable "v" {\n  default = "c7i.metal-24xl"\n}\n',
        "env/live.tfvars": 'machine = "t4g.2xlarge"\n',
        "env/main.tofu": 'locals {\n  m = "c7g.xlarge"\n}\n',
        "env/vars.tfvars.json": '{"machine": "t4g.small"}\n',
        "env/main.tf.json": '{"locals": {"m": "t4g.medium"}}\n',
        "env/.terraform/modules/x/main.tf": 'default = "m7g.large"\n',
        "env/notes.tf": 'variable "n" {\n  description = "Was a t4g.medium, now a t4g.large."\n}\n',
        "env/db.tf": 'resource "x" "db" {\n  instance_class = "db.t4g.large"\n}\n',
        "env/README.md": '"t4g.nano"\n',
        "env/allowed.tf": (
            'variable "a" {\n'
            "  validation {\n"
            '    condition = contains(["t4g.large", "t4g.small"], var.a)\n'
            "  }\n"
            "}\n"
            '# was "t4g.medium"\n'
        ),
        "env/main.tofu.json": '{"locals": {"m": "t4g.micro"}}\n',
        "env/sizes.tf": 'locals {\n  a = "t4g.nano"\n  b = "c7i.metal"\n}\n',
        "env/big.tfvars": 'machine = "c7g.12xlarge"\n',
        "env/says.tf": 'variable "s" {\n  description = "t4g.large is the machine"\n}\n',
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    assert machines_named_under(tmp_path) == {
        "env/allowed.tf": ["t4g.large", "t4g.small", "t4g.medium"],
        "env/big.tfvars": ["c7g.12xlarge"],
        "env/live.tfvars": ["t4g.2xlarge"],
        "env/main.tf": ["m7i-flex.large"],
        "env/main.tf.json": ["t4g.medium"],
        "env/main.tofu": ["c7g.xlarge"],
        "env/main.tofu.json": ["t4g.micro"],
        "env/sizes.tf": ["t4g.nano", "c7i.metal"],
        "env/vars.tfvars.json": ["t4g.small"],
        "env/vm.tf": ["t4g.large"],
        "mod/variables.tf": ["c7i.metal-24xl"],
    }


def test_the_cpu_baseline_is_the_baseline_of_every_machine_named_under_infra() -> None:
    """One `CPU_BASELINE` serves every environment's monitoring, so every machine must match it.

    `machines_named_under` reads every machine type named under `infra/`. A change of machine
    type that leaves `CPU_BASELINE` behind fails here, and so does a second environment's VM on
    a machine with another baseline.
    """
    root = Path(__file__).resolve().parents[1]
    named = machines_named_under(root / "infra")
    # infra/modules/vm holds shadow's VM, which infra/shadow/vm.tf calls.
    assert named.get("modules/vm/vm.tf") == ["t4g.large"], named
    for where, machines in named.items():
        for machine in machines:
            assert machine in BASELINES, f"add {machine}'s baseline from AWS's table to BASELINES"
            assert CPU_BASELINE == BASELINES[machine], (where, machine)
    assert CPU_LIMIT == round(0.75 * CPU_BASELINE, 9) == 0.225
    # The runbook's load row, the page on where each VM runs and load.py's own account of the
    # limit quote the limit and the baseline, so they move with them.
    shadow = named["modules/vm/vm.tf"][0]
    quoted = {
        "docs/halts-and-drills.md": [
            f"passes {CPU_LIMIT:.1%}, which is 75% of the baseline of {CPU_BASELINE:.0%} "
            f"a `{shadow}` earns credits at",
        ],
        "docs/architecture/07-deployment.md": [
            f"which is the `{shadow}`'s {CPU_BASELINE:.0%}.",
            f"CPU above the {CPU_BASELINE * 100:.0f} percent baseline",
            f"puts at {BASELINES[shadow]:.0%} of each vCPU for `{shadow}` and "
            f"{BASELINES['t4g.small']:.0%} for `t4g.small`",
        ],
        "src/ithildinruntime/monitoring/load.py": [
            f"names `{shadow}`, whose baseline is {CPU_BASELINE:.0%} of each vCPU",
            f"the baseline, {CPU_LIMIT:.1%} of the VM.",
        ],
    }
    for page, sentences in quoted.items():
        text = (root / page).read_text(encoding="utf-8")
        for words in sentences:
            assert words in text, (page, words)
