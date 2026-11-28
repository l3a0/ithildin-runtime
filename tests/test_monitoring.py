"""Monitoring's stage, its claims, its dead-man ping and its watch, over a folder store.

`monitoring/stage.py` says what the stage does, `monitoring/pages.py` how a
claim keeps a page to one push, `monitoring/ping.py` when the ping is withheld
and `monitoring/watch.py` what the watch judges between decisions. Each test
here writes the results a decision's stages would store, runs monitoring on
them, and reads what it pushed and pinged.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.adapters import FolderStore
from ithildinruntime.core import (
    DATA_STAGE,
    MONITORING_STAGE,
    SEND_STAGE,
    SNAPSHOT_OUTPUT,
    STRATEGIES,
    Alarm,
    BlobHeader,
    BlobRef,
    ClockReading,
    DecisionResult,
    HaltRecord,
    Heartbeat,
    Retry,
    Snapshot,
    SpikeFlag,
    Storage,
    StoreUnavailable,
    TimeAnswer,
    encode,
    encode_output,
    flag_claim_key,
    heartbeat_key,
    load_strategies,
    output_key,
    page_claim_key,
    page_sent_key,
    result_key,
    run_stop_key,
    sha256_of,
)
from ithildinruntime.core import OutputFile as File
from ithildinruntime.monitoring import (
    CLAIM_LIMIT,
    CLOCK_FAULT,
    CLOCK_NEAR,
    HALT_STORED,
    MOVE_FLAG,
    STATUS_OUTPUT,
    SUPERVISOR_STALE,
    WATCH_SILENT,
    DeadMan,
    MonitoringStage,
    Paged,
    Pages,
    Watch,
    clock_alarms,
    halt_digest,
    passed_on,
)
from ithildinruntime.runtime.deployment import stage_table
from tests.core_samples import sample

DEPLOYMENT = "shadow"
RUN = "2026-11-30"
RELEASE = "r1"
FIRST = datetime(2026, 11, 30, 20, 40, tzinfo=UTC)
SECOND = FIRST + timedelta(minutes=5)
THIRD = SECOND + timedelta(minutes=5)
FOURTH = THIRD + timedelta(minutes=5)
DECISIONS = (FIRST, SECOND, THIRD, FOURTH)
TABLE = stage_table(load_strategies(STRATEGIES, ["chan_bollinger"]))
READS = TABLE.stage(MONITORING_STAGE).inputs


class Timer:
    def __init__(self, at: datetime = FIRST) -> None:
        self.at = at
        self.elapsed = 0.0

    def now(self) -> datetime:
        return self.at

    def monotonic(self) -> float:
        return self.elapsed

    def after(self, seconds: float) -> object:
        return self.elapsed + seconds

    def move(self, seconds: float) -> None:
        self.at += timedelta(seconds=seconds)
        self.elapsed += seconds


class Channel:
    """The push topic and the dead-man check: each page kept, each ping counted."""

    def __init__(self) -> None:
        self.alarms: list[Alarm] = []
        self.pings = 0
        self.refuse = False

    def alarm(self, alarm: Alarm) -> None:
        if self.refuse:
            raise RuntimeError("the push server refused it")
        self.alarms.append(alarm)

    def heartbeat(self) -> None:
        self.pings += 1

    def causes(self) -> list[str]:
        return [a.cause for a in self.alarms]


class Refusing(FolderStore):
    """A folder store whose creates under one prefix get no answer."""

    refused: str | None = None

    def create(self, key: str, data: bytes, sha256: str) -> str:
        if self.refused is not None and key.startswith(self.refused):
            raise StoreUnavailable("no answer")
        return super().create(key, data, sha256)


class World:
    def __init__(self, root: Path) -> None:
        self.timer = Timer()
        self.store = Refusing(root)
        self.logged = Channel()
        self.storage = Storage(
            self.store,
            timer=self.timer,
            pause=self.timer.move,
            retry=Retry(timedelta(seconds=2), 0.5, 1.0),
            alerts=self.logged,
            owner_step="check the account at the broker's own site",
        )
        self.channel = Channel()
        self.refused_at: datetime | None = None
        self.silent: float | None = None
        self.pages = self.pages_of("monitoring@a")
        self.dead_man = DeadMan(
            store=self.store,
            alerts=self.channel,
            deployment=DEPLOYMENT,
            instance="monitoring@a",
            now=self.timer.now,
            refused_at=lambda: self.refused_at,
        )

    def pages_of(self, instance: str) -> Pages:
        return Pages(
            storage=self.storage,
            store=self.store,
            alerts=self.channel,
            instance=instance,
            now=self.timer.now,
        )

    def stage(self, pages: Pages | None = None, live: bool = False) -> MonitoringStage:
        row = TABLE.stage(MONITORING_STAGE)
        return MonitoringStage(
            self.storage,
            pages=pages or self.pages,
            stage=row.name,
            kind=row.kind,
            reads=row.inputs,
            decisions=DECISIONS,
            deployment=DEPLOYMENT,
            run=RUN,
            release=RELEASE,
            config_hashes=TABLE.hashes_for(row.name),
            live=live,
            dead_man=self.dead_man,
            watch_silent_for=lambda: self.silent,
        )

    def header(self, stage: str, at: datetime) -> BlobHeader:
        return BlobHeader(
            format=1,
            deployment=DEPLOYMENT,
            run=RUN,
            stage=stage,
            kind=str(TABLE.stage(stage).kind),
            decision_at=at,
            inputs={},
            release=RELEASE,
            config_hashes=TABLE.hashes_for(stage),
        )

    def snapshot(self, at: datetime, flags: dict | None = None) -> BlobRef:
        made = replace(sample(Snapshot), decision_at=at, flags=flags or {})
        key = output_key(DEPLOYMENT, RUN, at, DATA_STAGE, SNAPSHOT_OUTPUT)
        data = encode_output(Snapshot, File(self.header(DATA_STAGE, at), (made,), False))
        return self.storage.put(TABLE.stage(DATA_STAGE).kind, key, data).ref

    def decide(
        self,
        at: datetime,
        halts: dict[str, tuple[str, BlobRef | None]] | None = None,
        flags: dict | None = None,
    ) -> DecisionResult:
        """Store every stage's result for `at`, with `halts` by stage, and run monitoring."""
        halts = halts or {}
        snapshot = self.snapshot(at, flags)
        for stage in READS:
            halt = None
            if stage in halts:
                reason, cause = halts[stage]
                halt = HaltRecord(reason, cause, (), (), ())
            outputs = (snapshot,) if stage == DATA_STAGE else ()
            result = DecisionResult(self.header(stage, at), outputs, halt)
            self.storage.put_result(result_key(DEPLOYMENT, RUN, at, stage), result)
        return self.run(at)

    def run(self, at: datetime, stage: MonitoringStage | None = None) -> DecisionResult:
        result = (stage or self.stage())(_Item(at), lambda: None)
        self.storage.put_result(result_key(DEPLOYMENT, RUN, at, MONITORING_STAGE), result)
        return result


class _Item:
    def __init__(self, at: datetime) -> None:
        self.decision_at = at
        self.stage = MONITORING_STAGE


def missing_bar(at: datetime) -> str:
    return f"GLD has no bar for the session of {at.date().isoformat()}, decided at {at:%H:%M}Z"


def data_halt(world: World, at: datetime) -> dict[str, tuple[str, BlobRef | None]]:
    """Data's own halt, which names its snapshot, and every downstream stage passing it on."""
    snapshot = output_key(DEPLOYMENT, RUN, at, DATA_STAGE, SNAPSHOT_OUTPUT)
    data = result_key(DEPLOYMENT, RUN, at, DATA_STAGE)
    halts: dict[str, tuple[str, BlobRef | None]] = {
        DATA_STAGE: (missing_bar(at), BlobRef(snapshot, "a" * 64))
    }
    for stage in READS:
        if stage != DATA_STAGE and DATA_STAGE in TABLE.stage(stage).inputs:
            halts[stage] = (f"{data} holds a halt: {missing_bar(at)}", BlobRef(data, "b" * 64))
    return halts


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


# The stage


def test_monitoring_reads_every_other_stage_and_keeps_the_plans_order() -> None:
    row = TABLE.stage(MONITORING_STAGE)
    others = {s.name for s in TABLE.stages} - {MONITORING_STAGE}
    assert set(row.inputs) == others and row.keeps_order
    assert TABLE.stages[-1] is row


def test_a_missing_bar_pages_once_and_the_halts_passed_on_from_it_do_not(world: World) -> None:
    result = world.decide(FIRST, data_halt(world, FIRST))
    assert result.halt is None
    assert len(world.channel.alarms) == 1
    alarm = world.channel.alarms[0]
    assert alarm.cause == f"{HALT_STORED.cause}:{halt_digest(missing_bar(FIRST))}"
    assert alarm.reason.startswith("data stored a halt at the decision of 2026-11-30T20:40Z: ")
    assert alarm.row == HALT_STORED.row
    assert world.channel.pings == 1


def test_a_halt_of_the_same_reason_pages_again_only_after_a_decision_succeeds(
    world: World,
) -> None:
    world.decide(FIRST, data_halt(world, FIRST))
    # The same fault at the next decision names another time, and pages nothing.
    world.decide(SECOND, data_halt(world, SECOND))
    assert len(world.channel.alarms) == 1
    world.decide(THIRD)
    assert len(world.channel.alarms) == 1
    status = world.storage.read_blob(
        output_key(DEPLOYMENT, RUN, THIRD, MONITORING_STAGE, STATUS_OUTPUT)
    )
    assert b'"last_success":"2026-11-30T20:50:00.000000Z"' in status
    assert b'"succeeded":true' in status
    # The same fault after that success pages again, under a claim naming the success.
    world.decide(FOURTH, data_halt(world, FOURTH))
    assert len(world.channel.alarms) == 2
    digest = halt_digest(missing_bar(FIRST))
    assert world.store.get(page_claim_key(DEPLOYMENT, RUN, f"halt-{digest}-20261130T205000Z"))


def test_a_joined_halt_of_the_send_stage_is_passed_on(world: World) -> None:
    risk = result_key(DEPLOYMENT, RUN, FIRST, "risk")
    reason = f"{risk} holds a halt: no constraints. The day's loss reads inside its stop"
    assert passed_on(BlobRef(risk, "c" * 64), SEND_STAGE, READS)
    world.decide(
        FIRST, {"risk": ("no constraints", None), SEND_STAGE: (reason, BlobRef(risk, "c" * 64))}
    )
    assert [a.reason.split(" stored")[0] for a in world.channel.alarms] == ["risk"]


def test_two_stages_with_one_reason_page_once_naming_both(world: World) -> None:
    world.decide(
        FIRST,
        {
            "risk": ("the store did not answer", None),
            "portfolio": ("the store did not answer", None),
        },
    )
    assert len(world.channel.alarms) == 1
    assert world.channel.alarms[0].reason.startswith("portfolio, risk stored a halt")


def test_a_halt_on_live_is_cleared_by_the_owner_alone(world: World) -> None:
    for stage in READS:
        world.storage.put_result(
            result_key(DEPLOYMENT, RUN, FIRST, stage),
            DecisionResult(
                world.header(stage, FIRST),
                (world.snapshot(FIRST),) if stage == DATA_STAGE else (),
                HaltRecord("halted", None, (), (), ()) if stage == "risk" else None,
            ),
        )
    world.run(FIRST, world.stage(live=True))
    assert world.channel.alarms[0].clears.value == "the owner alone"


def test_a_second_instance_finds_the_claim_and_stays_quiet(world: World) -> None:
    world.decide(FIRST, data_halt(world, FIRST))
    other = world.stage(world.pages_of("monitoring@b"))
    world.run(FIRST, other)
    assert len(world.channel.alarms) == 1


def test_a_claim_the_store_will_not_take_still_pushes_naming_the_console(world: World) -> None:
    world.store.refused = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/"
    world.decide(FIRST, data_halt(world, FIRST))
    (alarm,) = world.channel.alarms
    assert "could not store its claim on this page" in alarm.reason
    assert alarm.reason.endswith("check the account at the broker's own site")


def test_a_refused_push_is_owed_withholds_the_ping_and_is_pushed_again(world: World) -> None:
    world.channel.refuse = True
    world.decide(FIRST, data_halt(world, FIRST))
    assert world.channel.alarms == [] and world.channel.pings == 0
    assert len(world.pages.owed) == 1
    world.channel.refuse = False
    prefix = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/"
    assert world.pages.resend(prefix) == []  # younger than the claim's limit
    world.timer.move(CLAIM_LIMIT.total_seconds())
    ((key, paged),) = world.pages.resend(prefix)
    assert paged is Paged.SENT and world.pages.owed == ()
    assert world.channel.alarms[0].reason.endswith("and recorded no push")
    assert world.store.get(key.replace("claim.json", "sent.json"))
    world.decide(SECOND)
    assert world.channel.pings == 1


def test_a_claim_left_unsent_by_a_dead_instance_is_pushed_again(world: World) -> None:
    claim = page_claim_key(DEPLOYMENT, RUN, "halt-abc-none")
    world.channel.refuse = True
    world.pages_of("monitoring@dead").page(HALT_STORED("a halt"), claim)
    world.channel.refuse = False
    world.timer.move(CLAIM_LIMIT.total_seconds())
    pages = world.pages_of("monitoring@b")
    assert [p for _, p in pages.resend(f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/")] == [
        Paged.SENT
    ]
    assert "monitoring@dead claimed this page" in world.channel.alarms[0].reason
    # Its sent record ends the repeats.
    world.timer.move(CLAIM_LIMIT.total_seconds())
    assert pages.resend(f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/") == []
    assert world.store.get(page_sent_key(DEPLOYMENT, RUN, "halt-abc-none"))


# Flags


def flag(rule: str, field: str = "close", session: date = date(2026, 11, 27)) -> SpikeFlag:
    return SpikeFlag(session, field, Decimal("6.5"), Decimal("65"), rule, "no volume weighed")


def test_a_move_flag_pages_once_however_many_decisions_read_it(world: World) -> None:
    flags = {"GLD": (flag("close-to-close move past the written multiple"),)}
    world.decide(FIRST, flags=flags)
    world.decide(SECOND, flags=flags)
    (alarm,) = world.channel.alarms
    assert alarm.cause.startswith(MOVE_FLAG.cause)
    assert alarm.reason.startswith("GLD's close of 2026-11-27 is 6.5 against 65")
    assert world.store.get(flag_claim_key(DEPLOYMENT, "GLD", "2026-11-27-close-move"))


def test_a_flag_on_a_quotes_midpoint_and_a_close_below_the_low_page_apart(world: World) -> None:
    flags = {
        "GLD": (
            flag("close-to-close move past the written multiple", "midpoint", date(2026, 11, 30)),
            flag("close below the bar's low"),
        ),
        "USO": (flag("prices contradict each other"),),
    }
    world.decide(FIRST, flags=flags)
    assert sorted(a.row for a in world.channel.alarms) == [
        "A close below its bar's low",
        "A close, or a quote's midpoint, past the written multiple",
    ]


# The dead-man ping


def test_a_refusal_the_forwarder_marked_withholds_one_ping(world: World) -> None:
    world.decide(FIRST)
    assert world.channel.pings == 1
    world.refused_at = world.timer.now() + timedelta(seconds=30)
    world.timer.move(60)
    world.decide(SECOND)
    assert world.channel.pings == 1
    world.timer.move(60)
    world.decide(THIRD)
    assert world.channel.pings == 2


def test_the_ping_and_its_withhold_are_recorded_for_the_next_decision(world: World) -> None:
    world.refused_at = FIRST - timedelta(days=1)
    world.decide(FIRST)
    # No record of an earlier ping, so the old refusal withholds this one.
    assert world.channel.pings == 0
    assert world.dead_man.last(world.timer.now()) == FIRST
    world.timer.move(60)
    world.decide(SECOND)
    assert world.channel.pings == 1


def test_a_monitoring_that_cannot_read_a_result_halts_and_sends_no_ping(world: World) -> None:
    result = world.run(FIRST)
    assert (
        result.halt is not None and "is not stored, and monitoring reads it" in result.halt.reason
    )
    assert world.channel.pings == 0


def test_a_silent_watch_pages_before_the_ping(world: World) -> None:
    world.silent = 61.0
    world.decide(FIRST)
    assert [a.row for a in world.channel.alarms] == [WATCH_SILENT.row]
    assert world.channel.pings == 1


# The watch


def answer(
    server: str, offset_us: int = 0, age_us: int = 10**6, error_us: int = 1000
) -> TimeAnswer:
    return TimeAnswer(server, offset_us, error_us, age_us, "00" * 48, None)


class Clocked:
    def __init__(self, timer: Timer, answers: tuple[TimeAnswer, ...] | None) -> None:
        self.timer = timer
        self.answers = answers

    def now(self) -> datetime:
        return self.timer.now()

    def monotonic(self) -> float:
        return self.timer.monotonic()

    def reading(self) -> ClockReading:
        return ClockReading(self.timer.now(), self.answers)

    def wait_until(self, at: datetime, report: object) -> None:
        raise AssertionError("the watch never waits on the clock")


def watch(world: World, answers: tuple[TimeAnswer, ...] | None = ()) -> tuple[Watch, list[str]]:
    lines: list[str] = []
    clock = None if answers == () else Clocked(world.timer, answers)
    made = Watch(
        pages=world.pages,
        store=world.store,
        deployment=DEPLOYMENT,
        run=RUN,
        timer=world.timer,
        clock=clock,
        record=lines.append,
        counts=lambda: {"a": (7, 2)},
    )
    return made, lines


def beat(world: World, at: datetime) -> None:
    data = encode(Heartbeat(format=1, writer="supervisor@boot", at=at))
    world.store.create(heartbeat_key(DEPLOYMENT, "supervisor", at), data, sha256_of(data))


def test_a_stale_supervisor_heartbeat_pages_once_for_its_newest_beat(world: World) -> None:
    made, _ = watch(world)
    beat(world, FIRST)
    assert made.tick() == []
    world.timer.move(50)
    beat(world, world.timer.now())
    world.timer.move(50)
    assert made.tick() == []
    world.timer.move(61)
    assert made.tick() == [Paged.SENT]
    world.timer.move(10)
    assert made.tick() == [Paged.QUIET]
    (alarm,) = world.channel.alarms
    assert alarm.row == SUPERVISOR_STALE.row and "supervisor@boot" in alarm.reason


def test_no_supervisor_heartbeat_pages_once_and_none_after_the_runs_stop(world: World) -> None:
    made, _ = watch(world)
    made.tick()
    world.timer.move(61)
    assert made.tick() == [Paged.SENT]
    world.timer.move(60)
    assert made.tick() == [Paged.QUIET]
    data = b"{}"
    world.store.create(run_stop_key(DEPLOYMENT, RUN), data, sha256_of(data))
    other, _ = watch(world)
    other.tick()
    world.timer.move(120)
    assert other.tick() == []
    assert len(world.channel.alarms) == 1


def test_a_clock_past_its_bound_pages_a_fault_and_a_quarter_of_it_a_warning(world: World) -> None:
    beat(world, FIRST)
    made, lines = watch(world, (answer("a", offset_us=1_200_000), answer("b", offset_us=300_000)))
    assert made.tick() == [Paged.SENT, Paged.SENT]
    rows = sorted(a.row for a in world.channel.alarms)
    assert rows == sorted([CLOCK_FAULT.row, CLOCK_NEAR.row])
    # Each reading is recorded, with each server's asks and failures.
    line = json.loads(lines[0].removeprefix("CLOCK "))
    assert line["answers"][0]["asks"] == 7 and line["answers"][0]["failures"] == 2
    # Within the hour the same faults page nothing more.
    world.timer.move(10)
    beat(world, world.timer.now())
    assert made.tick() == [Paged.QUIET, Paged.QUIET]


def test_each_fault_and_warning_of_a_reading() -> None:
    at = FIRST
    assert clock_alarms(ClockReading(at, None)) == [("asked", "no time server was asked", True)]
    found = clock_alarms(
        ClockReading(
            at,
            (
                TimeAnswer("a", None, None, None, None, "timed out"),
                answer("b", age_us=301 * 10**6),
                answer("c", age_us=151 * 10**6),
                answer("d", offset_us=200_000, error_us=60_000),
                answer("e", offset_us=200_000, error_us=40_000),
            ),
        )
    )
    assert [(scope, fault) for scope, _, fault in found] == [
        ("a:answer", True),
        ("b:age", True),
        ("c:age", False),
        ("d:offset", False),
    ]


def test_a_tick_that_raises_is_recorded_and_the_next_tick_runs(world: World) -> None:
    class Broken(Clocked):
        def reading(self) -> ClockReading:
            raise RuntimeError("no reading")

    lines: list[str] = []
    made = Watch(
        pages=world.pages,
        store=world.store,
        deployment=DEPLOYMENT,
        run=RUN,
        timer=world.timer,
        clock=Broken(world.timer, None),
        record=lines.append,
    )
    made.tick()
    made.tick()
    assert lines == ['MONITORING {"error": "RuntimeError", "watch": "watch_clock"}'] * 2
    assert made.silent_for() == 0.0


def test_the_watch_pushes_again_a_page_left_unsent(world: World) -> None:
    claim = page_claim_key(DEPLOYMENT, RUN, "halt-abc-none")
    world.channel.refuse = True
    world.pages.page(HALT_STORED("a halt"), claim)
    world.channel.refuse = False
    beat(world, FIRST)
    made, _ = watch(world)
    world.timer.move(CLAIM_LIMIT.total_seconds())
    beat(world, world.timer.now())
    assert made.tick() == [Paged.SENT]


def test_the_claim_keys_name_the_run_or_the_deployment() -> None:
    assert page_claim_key(DEPLOYMENT, RUN, "halt-ab-none") == (
        "runs/shadow/2026-11-30/monitoring/pages/halt-ab-none/claim.json"
    )
    assert flag_claim_key(DEPLOYMENT, "GLD", "2026-11-27-close-move") == (
        "flags/shadow/GLD/2026-11-27-close-move/claim.json"
    )


def test_a_halts_reason_is_named_with_its_times_taken_out() -> None:
    one = "runs/shadow/2026-11-30/20261130T204000Z/data/result.json at 2026-11-30T20:40:00Z"
    two = "runs/shadow/2026-12-01/20261201T204000Z/data/result.json at 2026-12-01T20:40:00Z"
    assert halt_digest(one) == halt_digest(two)
    assert halt_digest("GLD is stale") != halt_digest("USO is stale")


def test_the_dead_man_checks_grace_covers_the_longest_wait_before_a_ping() -> None:
    from ithildinruntime.monitoring import WATCH_SILENT_AFTER
    from ithildinruntime.runtime.supervisor.deadline import HEARTBEAT_GRACE, IN_DOUBT_LIMIT

    # A decision's send stage can wait out an order in doubt before monitoring runs, and a
    # page refused then is pushed again past the claim's limit, so the grace covers both and
    # the watch's silence. The stage deadlines #11 builds join this sum when they land.
    longest = IN_DOUBT_LIMIT + CLAIM_LIMIT + timedelta(seconds=WATCH_SILENT_AFTER)
    assert longest < HEARTBEAT_GRACE
