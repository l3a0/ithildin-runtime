"""Monitoring's stage, its claims, its dead-man ping and its watch, over a folder store.

`monitoring/stage.py` says what the stage does, `monitoring/pages.py` how a
claim keeps a page to one push, `monitoring/ping.py` when the ping is withheld
and `monitoring/watch.py` what the watch judges between decisions. Each test
here writes the results a decision's stages would store, runs monitoring on
them, and reads what it pushed and pinged.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.adapters import FolderStore
from ithildinruntime.core import (
    BOOK_OUTPUT,
    CAPS_OUTPUT,
    CLOSE_STAGE,
    DATA_STAGE,
    MONITORING_STAGE,
    PORTFOLIO_STAGE,
    RECOVER_STAGE,
    REPLAY_STAGE,
    REPORT_STAGE,
    SEND_STAGE,
    SIZING_OUTPUT,
    SNAPSHOT_OUTPUT,
    STRATEGIES,
    TARGET_OUTPUT,
    Alarm,
    BlobHeader,
    BlobRef,
    Book,
    Clears,
    ClockReading,
    DecisionResult,
    HaltRecord,
    HardCaps,
    Heartbeat,
    Limit,
    PingRefused,
    Retry,
    Sizing,
    Snapshot,
    SpikeFlag,
    Storage,
    StoreUnavailable,
    TargetPortfolio,
    TimeAnswer,
    decode,
    encode,
    encode_output,
    flag_claim_key,
    heartbeat_key,
    load_strategies,
    output_key,
    page_claim_key,
    page_sent_key,
    result_key,
    run_halt_key,
    run_stop_key,
    sha256_of,
)
from ithildinruntime.core import OutputFile as File
from ithildinruntime.monitoring import (
    CLAIM_LIMIT,
    CLOCK_FAULT,
    CLOCK_NEAR,
    CUT_TARGET,
    HALT_STORED,
    MOVE_FLAG,
    NOT_KEPT,
    STATUS_OUTPUT,
    SUPERVISOR_STALE,
    WATCH_SILENT,
    WITHHOLD_FOR,
    DeadMan,
    MonitoringStage,
    Paged,
    Pages,
    PingRecord,
    Watch,
    clock_alarms,
    halt_digest,
    passed_on,
    uncut,
)
from ithildinruntime.runtime.deployment import stage_table
from ithildinruntime.runtime.units import RESTARTS, STOP_TIMEOUTS, release_files
from tests.core_samples import sample
from tests.support.gates import CHAN, GLD, USO, book, caps, valuation
from tests.test_portfolio import CAPS as PORTFOLIO_CAPS
from tests.test_portfolio import held_to, sized, strategy, text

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
        raise AssertionError("monitoring's pages post through push, which never holds a repeat")

    def push(self, alarm: Alarm) -> None:
        if self.refuse:
            raise RuntimeError("the push server refused it")
        self.alarms.append(alarm)

    def heartbeat(self) -> None:
        self.pings += 1

    def causes(self) -> list[str]:
        return [a.cause for a in self.alarms]


class Refusing(FolderStore):
    """A folder store whose creates under one prefix get no answer, and reads of one key."""

    refused: str | None = None
    unread: str | None = None
    unread_answer = "no answer"

    def get(self, key: str) -> bytes:
        if self.unread is not None and key == self.unread:
            raise StoreUnavailable(key, self.unread_answer)
        return super().get(key)

    def create(self, key: str, data: bytes, sha256: str) -> str:
        if self.refused is not None and key.startswith(self.refused):
            raise StoreUnavailable(key, "no answer")
        return super().create(key, data, sha256)


class World:
    def __init__(self, root: Path) -> None:
        self.root = root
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
        self.lines: list[str] = []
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
            watch_silence=lambda: None if self.silent is None else (self.silent, FIRST),
            record=self.lines.append,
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

    def output(self, stage: str, name: str, entry: type, entries: tuple, at: datetime) -> BlobRef:
        key = output_key(DEPLOYMENT, RUN, at, stage, name)
        data = encode_output(entry, File(self.header(stage, at), entries, False))
        return self.storage.put(TABLE.stage(stage).kind, key, data).ref

    def decide(
        self,
        at: datetime,
        halts: dict[str, tuple[str, BlobRef | None]] | None = None,
        flags: dict | None = None,
        sized: tuple[tuple[TargetPortfolio, ...], tuple[Sizing, ...]] | None = None,
        holds: Book | None = None,
    ) -> DecisionResult:
        """Store every stage's result for `at`, as `stored` does, and run monitoring."""
        self.stored(at, halts, flags, sized, holds)
        return self.run(at)

    def stored(
        self,
        at: datetime,
        halts: dict[str, tuple[str, BlobRef | None]] | None = None,
        flags: dict | None = None,
        sized: tuple[tuple[TargetPortfolio, ...], tuple[Sizing, ...]] | None = None,
        holds: Book | None = None,
        step: Decimal = Decimal(1),
    ) -> None:
        """Store every stage's result for `at`, with `halts` by stage.

        Portfolio's result lists its targets and sizings, `sized` or one flat
        strategy's, and recover's its book, `holds` or one that holds nothing,
        and caps whose share step is `step`, unless the stage halted.
        """
        halts = halts or {}
        targets, sizings = sized or flat(at)
        files = {
            DATA_STAGE: lambda: (self.snapshot(at, flags),),
            PORTFOLIO_STAGE: lambda: (
                self.output(PORTFOLIO_STAGE, TARGET_OUTPUT, TargetPortfolio, targets, at),
                self.output(PORTFOLIO_STAGE, SIZING_OUTPUT, Sizing, sizings, at),
            ),
            RECOVER_STAGE: lambda: (
                self.output(RECOVER_STAGE, BOOK_OUTPUT, Book, (holds or book(),), at),
                self.output(RECOVER_STAGE, CAPS_OUTPUT, HardCaps, (caps(share_step=step),), at),
            ),
        }
        for stage in READS:
            halt = None
            if stage in halts:
                reason, cause = halts[stage]
                halt = HaltRecord(reason, cause, (), (), ())
            # Data lists its snapshot even when halted, and the others list nothing then.
            listed = stage in files and (halt is None or stage == DATA_STAGE)
            outputs = files[stage]() if listed else ()
            result = DecisionResult(self.header(stage, at), outputs, halt)
            self.storage.put_result(result_key(DEPLOYMENT, RUN, at, stage), result)

    def run(self, at: datetime, stage: MonitoringStage | None = None) -> DecisionResult:
        result = (stage or self.stage())(_Item(at), lambda: None)
        self.storage.put_result(result_key(DEPLOYMENT, RUN, at, MONITORING_STAGE), result)
        return result


class _Item:
    def __init__(self, at: datetime) -> None:
        self.decision_at = at
        self.stage = MONITORING_STAGE


def flat(at: datetime) -> tuple[tuple[TargetPortfolio, ...], tuple[Sizing, ...]]:
    """A flat strategy's target and sizing, which nothing cut."""
    zero = {GLD: Decimal(0), USO: Decimal(0)}
    return (TargetPortfolio(at, CHAN, zero),), (Sizing(CHAN, zero, ()),)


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


def test_monitoring_reads_every_other_stage_but_the_close_and_keeps_the_plans_order() -> None:
    row = TABLE.stage(MONITORING_STAGE)
    # The read after the close, the daily report and the comparison with the replay page their
    # own halts, and run after it.
    after = {CLOSE_STAGE, REPORT_STAGE, REPLAY_STAGE}
    others = {s.name for s in TABLE.stages} - {MONITORING_STAGE, *after}
    assert set(row.inputs) == others and row.keeps_order
    assert TABLE.stages[-4] is row
    assert [s.name for s in TABLE.stages[-3:]] == [CLOSE_STAGE, REPORT_STAGE, REPLAY_STAGE]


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
    world.stored(FIRST, {"risk": ("halted", None)})
    world.run(FIRST, world.stage(live=True))
    assert world.channel.alarms[0].clears.value == "the owner alone"


def test_monitorings_own_halt_on_live_is_cleared_by_the_owner_alone(world: World) -> None:
    world.run(FIRST, world.stage(live=True))
    (alarm,) = world.channel.alarms
    assert alarm.reason.startswith("monitoring stored a halt")
    assert "no ping is sent" in alarm.reason
    assert alarm.clears.value == "the owner alone"


def test_monitorings_own_halt_on_shadow_is_cleared_by_the_owner_or_the_operator(
    world: World,
) -> None:
    world.run(FIRST)
    (alarm,) = world.channel.alarms
    assert alarm.clears.value == "the operator or the owner"


def test_monitorings_own_halt_pages_once_across_the_decisions_of_a_run(world: World) -> None:
    world.run(FIRST)
    world.run(SECOND)
    (alarm,) = world.channel.alarms
    assert alarm.reason.startswith("monitoring stored a halt at the decision of 2026-11-30T20:40Z")


def _own_halts(world: World) -> list:
    return [a for a in world.channel.alarms if a.reason.startswith("monitoring stored a halt")]


def test_a_halt_after_the_last_success_is_read_pages_again_after_a_success(world: World) -> None:
    flags = {"AAA/B": (flag("close-to-close move past the written multiple"),)}
    world.decide(FIRST, flags=flags)
    world.decide(SECOND)
    world.decide(THIRD, flags=flags)
    assert len(_own_halts(world)) == 2


def test_an_unreadable_last_success_keys_monitorings_own_halt_as_none(world: World) -> None:
    key = result_key(DEPLOYMENT, RUN, FIRST, MONITORING_STAGE)
    world.store.create(key, b"not a result", sha256_of(b"not a result"))
    assert world.run(SECOND).halt is not None
    assert len(_own_halts(world)) == 1
    # A later halt of the same reason still cannot read a success, so it pages no more.
    world.run(THIRD)
    assert len(_own_halts(world)) == 1


def test_two_reasons_of_monitorings_own_halt_page_apart(world: World) -> None:
    world.run(FIRST)
    world.decide(SECOND, flags={"AAA/B": (flag("close-to-close move past the written multiple"),)})
    assert len(_own_halts(world)) == 2


def test_reads_the_store_does_not_answer_page_monitorings_halt_once_a_window(
    world: World,
) -> None:
    outages: list[Alarm] = []

    class Recorder:
        def alarm(self, alarm: Alarm) -> None:
            outages.append(alarm)

    world.storage._alerts = Recorder()  # type: ignore[assignment]
    get = world.store.get
    down: list[str] = []

    def refused(key: str) -> bytes:
        # Every result but the decision's own does not answer, the last success's included.
        if down and key.endswith("/result.json") and key != down[0]:
            raise StoreUnavailable(key, "no answer")
        return get(key)

    world.store.get = refused  # type: ignore[method-assign]
    held = world.stage()
    down.append(result_key(DEPLOYMENT, RUN, FIRST, MONITORING_STAGE))
    assert world.run(FIRST, held).halt is not None
    # The outage alarmed once, and monitoring did not read the store again for its claim.
    assert len(outages) == 1
    assert len(_own_halts(world)) == 1
    # The same decision on another instance pages no more, and the next decision's does.
    assert world.run(FIRST, world.stage(world.pages_of("monitoring@b"))).halt is not None
    assert len(_own_halts(world)) == 1
    down[0] = result_key(DEPLOYMENT, RUN, SECOND, MONITORING_STAGE)
    assert world.run(SECOND, held).halt is not None
    assert len(_own_halts(world)) == 2
    # One outage alarm each for FIRST twice and SECOND, so no decision read the store again.
    assert len(outages) == 3
    # A success, then the outage again in SECOND's 15-minute window: that window has paged.
    # Only the success pinged.
    down.clear()
    world.stored(THIRD)
    assert world.run(THIRD, held).halt is None
    down.append(result_key(DEPLOYMENT, RUN, FOURTH, MONITORING_STAGE))
    assert world.run(FOURTH, held).halt is not None
    assert len(_own_halts(world)) == 2
    assert world.channel.pings == 1


def test_a_status_write_the_store_does_not_answer_pages_once_a_window(world: World) -> None:
    # FIRST succeeds in the window from 20:30. The outages come after the last success was
    # read, on the status write, at SECOND and THIRD in the window from 20:45.
    assert world.decide(FIRST).halt is None
    for at in (SECOND, THIRD):
        world.store.refused = output_key(DEPLOYMENT, RUN, at, MONITORING_STAGE, STATUS_OUTPUT)
        assert world.decide(at).halt is not None
    assert len(_own_halts(world)) == 1
    # An outage met at another point in the same window, a read, pages no more.
    world.store.refused = None
    world.stored(FOURTH)
    get = world.store.get

    def refused(key: str) -> bytes:
        if key == result_key(DEPLOYMENT, RUN, FOURTH, DATA_STAGE):
            raise StoreUnavailable(key, "no answer")
        return get(key)

    world.store.get = refused  # type: ignore[method-assign]
    # This outage comes before the last success is read, and still shares the window's page.
    assert world.run(FOURTH).halt is not None
    assert len(_own_halts(world)) == 1


def test_a_claim_that_lands_with_its_answer_lost_pages_once_an_instance(world: World) -> None:
    claim = page_claim_key(DEPLOYMENT, RUN, "halt-lost-none")
    create = world.store.create

    def lands_then_loses(key: str, data: bytes, sha256: str) -> str:
        if key != claim:
            return create(key, data, sha256)
        try:
            create(key, data, sha256)
        except Exception:  # noqa: BLE001, S110 - a retry meets the claim it stored
            pass
        raise StoreUnavailable(key, "the answer was lost")

    lines: list[str] = []
    pages = Pages(
        storage=world.storage,
        store=world.store,
        alerts=world.channel,
        instance="monitoring@a",
        now=world.timer.now,
        record=lines.append,
    )
    world.store.create = lands_then_loses  # type: ignore[method-assign]
    assert pages.page(HALT_STORED("a halt"), claim) is Paged.SENT
    world.store.create = create  # type: ignore[method-assign]
    # The journal names the push, which a repeat page from a restart points to.
    said = {
        "page": claim,
        "claim": "not confirmed",
        "sent_record": "not confirmed",
        "error": "Outage",
    }
    assert lines == ["MONITORING " + json.dumps(said, sort_keys=True)]
    # The sweep lists the claim that landed, with no sent record, and pushes nothing again.
    world.timer.move(CLAIM_LIMIT.total_seconds() + 1)
    assert pages.resend(f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/") == []
    assert len(world.channel.alarms) == 1


def test_a_refused_push_whose_claim_landed_is_pushed_by_the_sweep(world: World) -> None:
    claim = page_claim_key(DEPLOYMENT, RUN, "halt-refused-none")
    create = world.store.create

    def lands_then_loses(key: str, data: bytes, sha256: str) -> str:
        if key != claim:
            return create(key, data, sha256)
        try:
            create(key, data, sha256)
        except Exception:  # noqa: BLE001, S110 - a retry meets the claim it stored
            pass
        raise StoreUnavailable(key, "the answer was lost")

    lines: list[str] = []
    pages = Pages(
        storage=world.storage,
        store=world.store,
        alerts=world.channel,
        instance="monitoring@a",
        now=world.timer.now,
        record=lines.append,
    )
    world.store.create = lands_then_loses  # type: ignore[method-assign]
    world.channel.refuse = True
    assert pages.page(HALT_STORED("a halt"), claim) is Paged.REFUSED
    # No line says a refused push went.
    assert lines == []
    world.channel.refuse = False
    world.store.create = create  # type: ignore[method-assign]
    # A push that went nowhere is not one this instance saw go, so the sweep sends it.
    world.timer.move(CLAIM_LIMIT.total_seconds() + 1)
    assert pages.resend(f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/") == [(claim, Paged.SENT)]
    assert len(world.channel.alarms) == 1


def test_a_store_that_takes_no_writes_pages_an_outage_window_once_an_instance(
    world: World,
) -> None:
    for at in (SECOND, THIRD, FOURTH):
        world.stored(at)
    # Every write gets no answer from here, the claims' included. SECOND to FOURTH share
    # the window from 20:45.
    world.store.refused = ""
    stage = world.stage()
    # The stage is called directly, since the loop's own store of its result would fail too.
    # A push the channel refuses is not settled, so the next try in the window pushes it.
    world.channel.refuse = True
    assert stage(_Item(SECOND), lambda: None).halt is not None
    assert _own_halts(world) == []
    world.channel.refuse = False
    for at in (SECOND, THIRD):
        assert stage(_Item(at), lambda: None).halt is not None
    assert len(_own_halts(world)) == 1
    assert "could not store its claim" in _own_halts(world)[0].reason
    assert "another instance, or this one after a restart, may page it too" in (
        _own_halts(world)[0].reason
    )
    # Another instance, with no claim to find, pages the window once more.
    other = world.stage(world.pages_of("monitoring@b"))
    assert other(_Item(FOURTH), lambda: None).halt is not None
    assert len(_own_halts(world)) == 2


def test_an_outage_window_is_the_forwarders_first_repeat_and_a_session_spans_27() -> None:
    from ithildinruntime.monitoring import OUTAGE_PAGE_EVERY, outage_window
    from ithildinruntime.runtime.supervisor.deadline import PAGE_AGAIN_FIRST

    assert OUTAGE_PAGE_EVERY == PAGE_AGAIN_FIRST
    # A session of 390 decisions a minute apart, starting off a window's edge.
    start = datetime(2026, 11, 30, 14, 31, tzinfo=UTC)
    windows = sorted({outage_window(start + timedelta(minutes=m)) for m in range(390)})
    assert len(windows) == 27
    assert all(b - a == OUTAGE_PAGE_EVERY for a, b in zip(windows, windows[1:], strict=False))
    assert outage_window(FIRST) == datetime(2026, 11, 30, 20, 30, tzinfo=UTC)


def test_a_halt_after_the_last_success_is_read_pages_once_until_a_success(world: World) -> None:
    flags = {"AAA/B": (flag("close-to-close move past the written multiple"),)}
    # FIRST and SECOND fall in two 15-minute windows, so a key by window would page twice.
    world.decide(FIRST, flags=flags)
    world.decide(SECOND, flags=flags)
    assert len(_own_halts(world)) == 1
    world.decide(THIRD)
    world.decide(FOURTH, flags=flags)
    assert len(_own_halts(world)) == 2


def test_monitorings_own_halt_pages_again_after_a_decision_succeeds(world: World) -> None:
    world.run(FIRST)
    world.decide(SECOND)
    world.run(THIRD)
    assert len(_own_halts(world)) == 2
    # The halt that lasts on to the next decision, with no success between, pages no more.
    world.run(THIRD + timedelta(minutes=5))
    assert len(_own_halts(world)) == 2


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
    assert world.channel.alarms[0].reason.endswith(
        f"and recorded no push. A MONITORING line naming {key} with a sent record not "
        "confirmed means the first push went"
    )
    assert world.store.get(key.replace("claim.json", "sent.json"))
    world.decide(SECOND)
    assert world.channel.pings == 1


def test_a_restart_holds_a_refused_page_owed_before_the_first_decision(world: World) -> None:
    world.channel.refuse = True
    world.decide(FIRST, data_halt(world, FIRST))
    assert len(world.pages.owed) == 1 and world.channel.pings == 0
    # A restart builds its pages afresh, and the channel still refuses.
    world.pages = world.pages_of("monitoring@b")
    watch(world)[0].hold_unsent()
    world.timer.move(60)
    world.decide(SECOND, data_halt(world, SECOND))
    assert len(world.pages.owed) == 1 and world.channel.pings == 0
    # Once the sweep sends it, the next decision pings.
    world.channel.refuse = False
    world.timer.move(CLAIM_LIMIT.total_seconds())
    world.pages.resend(f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/")
    world.decide(THIRD)
    assert world.pages.owed == () and world.channel.pings == 1


def test_a_listing_the_store_will_not_give_at_start_holds_the_ping_until_a_sweep(
    world: World,
) -> None:
    prefix = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/"

    def refused(*args: object) -> list[str]:
        raise StoreUnavailable(prefix, "no answer")

    listing = world.store.list
    world.store.list = refused  # type: ignore[method-assign]
    world.pages.hold_unsent(prefix)
    assert world.pages.unlisted == (prefix,) and world.pages.owed == ()
    world.decide(FIRST)
    assert world.channel.pings == 0
    said = json.loads(world.lines[-1].removeprefix("MONITORING "))["why"]
    assert said == (
        f"monitoring's claims under {prefix} could not be listed as it started, so a page "
        "refused before then cannot be ruled out"
    )
    world.store.list = listing  # type: ignore[method-assign]
    world.pages.resend(prefix)
    world.decide(SECOND)
    assert world.pages.unlisted == () and world.channel.pings == 1


def test_a_sweep_after_a_listing_that_failed_at_start_holds_each_unsent_claim(
    world: World,
) -> None:
    world.channel.refuse = True
    world.decide(FIRST, data_halt(world, FIRST))
    prefix = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/"
    world.pages = world.pages_of("monitoring@b")

    def refused(*args: object) -> list[str]:
        raise StoreUnavailable(prefix, "no answer")

    listing = world.store.list
    world.store.list = refused  # type: ignore[method-assign]
    world.pages.hold_unsent(prefix)
    world.store.list = listing  # type: ignore[method-assign]
    # The claim is younger than the limit, so the sweep pushes nothing, and still holds it.
    world.timer.move(30)
    assert world.pages.resend(prefix) == []
    assert world.pages.unlisted == () and len(world.pages.owed) == 1
    world.decide(SECOND)
    assert world.channel.pings == 0


def test_a_restart_holds_a_refused_flag_owed_and_not_a_sent_page(world: World) -> None:
    flag = flag_claim_key(DEPLOYMENT, "GLD", "2026-11-27-close-move")
    page = page_claim_key(DEPLOYMENT, RUN, "halt-abc-none")
    world.pages_of("monitoring@before").page(HALT_STORED("a halt"), page)
    world.channel.refuse = True
    world.pages_of("monitoring@before").page(MOVE_FLAG("a move"), flag)
    world.pages = world.pages_of("monitoring@b")
    watch(world)[0].hold_unsent()
    # The flag the channel refused is owed, and the page that went is not.
    assert world.pages.owed == (flag,)
    world.decide(FIRST)
    assert world.channel.pings == 0


def unlisted_start(world: World, prefix: str) -> None:
    """Build pages afresh, as a restart does, with the start's listing of `prefix` refused."""

    def refused(*args: object) -> list[str]:
        raise StoreUnavailable(prefix, "no answer")

    world.pages = world.pages_of("monitoring@b")
    listing = world.store.list
    world.store.list = refused  # type: ignore[method-assign]
    world.pages.hold_unsent(prefix)
    world.store.list = listing  # type: ignore[method-assign]


def test_a_sweep_after_an_unlisted_start_holds_a_page_met_again_but_not_one_it_sent(
    world: World,
) -> None:
    prefix = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/"
    world.channel.refuse = True
    world.decide(FIRST, data_halt(world, FIRST))
    (before,) = world.pages.owed
    unlisted_start(world, prefix)
    # A decision meets the refused page's claim again, which this instance did not make.
    world.timer.move(1)
    world.decide(SECOND, data_halt(world, SECOND))
    # A page this instance pushes goes, and its sent record is not written.
    world.channel.refuse = False
    claim = world.storage.claim

    def no_sent_record(key: str, data: bytes) -> bool:
        if key.endswith("/sent.json"):
            raise StoreUnavailable(key, "no answer")
        return claim(key, data)

    world.storage.claim = no_sent_record  # type: ignore[method-assign]
    page = page_claim_key(DEPLOYMENT, RUN, "watch-silent-x")
    assert world.pages.page(HALT_STORED("another"), page) is Paged.SENT
    world.storage.claim = claim  # type: ignore[method-assign]
    world.pages.resend(prefix)
    # The page met again stays owed, and the page that went is not held.
    assert world.pages.owed == (before,)


class Racing(Pages):
    """Pages whose every read of owed pages and unlisted prefixes lets a sweep run first."""

    sweep: Callable[[], object] = staticmethod(lambda: None)
    swept = 0

    def _race(self) -> None:
        self.swept += 1
        self.sweep()

    @property
    def owed(self) -> tuple[str, ...]:
        owed = super().owed
        self._race()
        return owed

    @property
    def unlisted(self) -> tuple[str, ...]:
        unlisted = super().unlisted
        self._race()
        return unlisted

    @property
    def owed_with_unlisted(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        both = super().owed_with_unlisted
        self._race()
        return both


def test_a_sweep_between_the_stages_reads_cannot_let_the_ping_out(world: World) -> None:
    prefix = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/"
    world.channel.refuse = True
    world.decide(FIRST, data_halt(world, FIRST))
    racing = Racing(
        storage=world.storage,
        store=world.store,
        alerts=world.channel,
        instance="monitoring@b",
        now=world.timer.now,
    )

    def refused(*args: object) -> list[str]:
        raise StoreUnavailable(prefix, "no answer")

    listing = world.store.list
    world.store.list = refused  # type: ignore[method-assign]
    racing.hold_unsent(prefix)
    world.store.list = listing  # type: ignore[method-assign]
    # The sweep moves the prefix from unlisted to owed while the stage reads.
    racing.sweep = lambda: racing.resend(prefix)
    world.pages = racing
    world.timer.move(1)
    world.decide(SECOND)
    assert racing.swept > 0 and world.channel.pings == 0


def test_a_sweep_does_not_push_again_a_page_this_instance_saw_go(world: World) -> None:
    claim = world.storage.claim

    def no_sent_record(key: str, data: bytes) -> bool:
        if key.endswith("/sent.json"):
            raise StoreUnavailable(key, "no answer")
        return claim(key, data)

    world.storage.claim = no_sent_record  # type: ignore[method-assign]
    world.pages = Pages(
        storage=world.storage,
        store=world.store,
        alerts=world.channel,
        instance="monitoring@a",
        now=world.timer.now,
        record=world.lines.append,
    )
    page = page_claim_key(DEPLOYMENT, RUN, "halt-abc-none")
    assert world.pages.page(HALT_STORED("a halt"), page) is Paged.SENT
    said = json.loads(world.lines[-1].removeprefix("MONITORING "))
    assert said == {"page": page, "sent_record": "not confirmed", "error": "StoreUnavailable"}
    world.timer.move(CLAIM_LIMIT.total_seconds() + 1)
    assert world.pages.resend(f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/") == []
    assert len(world.channel.alarms) == 1 and world.pages.owed == ()


def test_an_owed_page_another_instance_sends_is_owed_no_more(world: World) -> None:
    prefix = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/"
    world.channel.refuse = True
    world.decide(FIRST, data_halt(world, FIRST))
    assert len(world.pages.owed) == 1
    world.channel.refuse = False
    world.timer.move(CLAIM_LIMIT.total_seconds() + 1)
    world.pages_of("monitoring@b").resend(prefix)
    # This instance's sweep finds the sent record and pushes nothing more.
    assert world.pages.resend(prefix) == []
    assert world.pages.owed == () and len(world.channel.alarms) == 1
    world.decide(SECOND)
    assert world.channel.pings == 1


def test_a_claim_the_store_will_not_give_in_a_sweep_is_owed_and_named(world: World) -> None:
    prefix = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/"
    claim = page_claim_key(DEPLOYMENT, RUN, "halt-abc-none")
    world.channel.refuse = True
    world.pages_of("monitoring@dead").page(HALT_STORED("a halt"), claim)
    world.channel.refuse = False
    world.pages = Pages(
        storage=world.storage,
        store=world.store,
        alerts=world.channel,
        instance="monitoring@a",
        now=world.timer.now,
        record=world.lines.append,
    )
    get = world.store.get

    def refused(key: str) -> bytes:
        if key == claim:
            raise StoreUnavailable(key, "no answer")
        return get(key)

    world.store.get = refused  # type: ignore[method-assign]
    world.timer.move(CLAIM_LIMIT.total_seconds() + 1)
    world.pages.resend(prefix)
    assert world.pages.owed == (claim,)
    said = json.loads(world.lines[-1].removeprefix("MONITORING "))
    assert said == {"page": claim, "claim": "not read", "error": "StoreUnavailable"}
    # Once the store gives it, the sweep pushes it and it is owed no more.
    world.store.get = get  # type: ignore[method-assign]
    world.pages.resend(prefix)
    assert world.pages.owed == () and len(world.channel.alarms) == 1


def test_a_journal_that_cannot_be_written_undoes_no_page_that_went(world: World) -> None:
    def broken(line: str) -> None:
        raise BrokenPipeError("stderr")

    claim = world.storage.claim

    def no_sent_record(key: str, data: bytes) -> bool:
        if key.endswith("/sent.json"):
            raise StoreUnavailable(key, "no answer")
        return claim(key, data)

    world.storage.claim = no_sent_record  # type: ignore[method-assign]
    pages = Pages(
        storage=world.storage,
        store=world.store,
        alerts=world.channel,
        instance="monitoring@a",
        now=world.timer.now,
        record=broken,
    )
    page = page_claim_key(DEPLOYMENT, RUN, "halt-abc-none")
    assert pages.page(HALT_STORED("a halt"), page) is Paged.SENT
    assert pages.owed == ()


def test_a_read_during_the_sweep_after_an_unlisted_start_sees_no_sent_page_owed(
    world: World,
) -> None:
    prefix = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/"
    world.channel.refuse = True
    world.decide(FIRST, data_halt(world, FIRST))
    unlisted_start(world, prefix)
    world.channel.refuse = False
    claim = world.storage.claim

    def no_sent_record(key: str, data: bytes) -> bool:
        if key.endswith("/sent.json"):
            raise StoreUnavailable(key, "no answer")
        return claim(key, data)

    world.storage.claim = no_sent_record  # type: ignore[method-assign]
    sent = page_claim_key(DEPLOYMENT, RUN, "watch-silent-x")
    assert world.pages.page(HALT_STORED("another"), sent) is Paged.SENT
    world.storage.claim = claim  # type: ignore[method-assign]
    seen: list[tuple[str, ...]] = []
    get = world.store.get

    def reading(key: str) -> bytes:
        seen.append(world.pages.owed_with_unlisted[0])
        return get(key)

    world.store.get = reading  # type: ignore[method-assign]
    world.pages.resend(prefix)
    world.store.get = get  # type: ignore[method-assign]
    assert seen and all(sent not in owed for owed in seen)


def test_a_failed_read_of_a_page_this_instance_just_sent_holds_it_owed_no_more(
    world: World,
) -> None:
    prefix = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/"
    claim = page_claim_key(DEPLOYMENT, RUN, "halt-abc-none")
    world.channel.refuse = True
    world.pages_of("monitoring@dead").page(HALT_STORED("a halt"), claim)
    world.channel.refuse = False
    get = world.store.get

    def pushed_then_refused(key: str) -> bytes:
        if key == claim:
            # This instance's own push of the page lands while the sweep reads it.
            world.pages._push(HALT_STORED("a halt"), claim)
            raise StoreUnavailable(key, "no answer")
        return get(key)

    world.store.get = pushed_then_refused  # type: ignore[method-assign]
    world.timer.move(CLAIM_LIMIT.total_seconds() + 1)
    world.pages.resend(prefix)
    world.store.get = get  # type: ignore[method-assign]
    assert world.pages.owed == ()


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


def test_a_flag_page_with_no_claim_pages_once_an_instance(world: World) -> None:
    world.store.refused = f"flags/{DEPLOYMENT}/"
    flags = {"GLD": (flag("close-to-close move past the written multiple"),)}
    # A push the channel refuses is not settled, so a later decision pushes it.
    world.channel.refuse = True
    world.decide(FIRST, flags=flags)
    assert world.channel.alarms == []
    world.channel.refuse = False
    world.decide(SECOND, flags=flags)
    world.decide(THIRD, flags=flags)
    (alarm,) = world.channel.alarms
    assert "could not store its claim" in alarm.reason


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
    # Each flag's own page, since paper's gate counts this test as the rows' record of it.
    below = [a for a in world.channel.alarms if a.row == "A close below its bar's low"]
    assert [(a.cause, a.reason) for a in below] == [
        (
            "monitoring.below-low:GLD:2026-11-27-close-below-low",
            "GLD's close of 2026-11-27 is 6.5 against 65: close below the bar's low. no volume "
            "weighed. Nothing halts on it, and the decision trades on the price as it arrived",
        )
    ]


def test_a_flag_whose_instrument_no_key_can_name_halts_after_every_other_page(
    world: World,
) -> None:
    move = flag("close-to-close move past the written multiple")
    # "AAA/B" sorts before "GLD", so the halt cannot come before GLD's page.
    flags = {"AAA/B": (move,), "GLD": (move,)}
    result = world.decide(FIRST, {"risk": ("risk refused a thing", None)}, flags=flags)
    assert result.halt is not None
    assert result.halt.reason.startswith("1 flag(s) name an instrument or a field that")
    reasons = sorted(a.reason for a in world.channel.alarms)
    assert len(reasons) == 3
    assert reasons[0].startswith("GLD's close of 2026-11-27 is 6.5 against 65")
    assert reasons[1].startswith("monitoring stored a halt at the decision of")
    assert "what it had not paged of that decision before the halt" in reasons[1]
    assert result.halt.reason in reasons[1]
    assert reasons[2].startswith("risk stored a halt")
    assert world.channel.pings == 0


def test_a_flag_after_an_unkeyed_one_of_the_same_instrument_still_pages(world: World) -> None:
    rule = "close-to-close move past the written multiple"
    # GLD's first flag has no key by its field, and its second pages all the same.
    result = world.decide(FIRST, flags={"GLD": (flag(rule, "close price"), flag(rule))})
    assert result.halt is not None
    assert result.halt.reason.startswith("1 flag(s)")
    reasons = sorted(a.reason for a in world.channel.alarms)
    assert len(reasons) == 2
    assert reasons[0].startswith("GLD's close of 2026-11-27 is 6.5 against 65")


def test_a_paged_flag_whose_field_no_key_can_name_halts(world: World) -> None:
    rule = "close-to-close move past the written multiple"
    # One flag has no key by its instrument and one by its field, so the halt counts two.
    flags = {"AAA/B": (flag(rule),), "GLD": (flag(rule, "close price"),)}
    result = world.decide(FIRST, flags=flags)
    assert result.halt is not None
    assert result.halt.reason.startswith(
        "2 flag(s) name an instrument or a field that cannot form a storage key"
    )
    (alarm,) = world.channel.alarms
    assert alarm.reason.startswith("monitoring stored a halt at the decision of")
    assert world.channel.pings == 0


# The alert on a cut target, #395


def cut(
    at: datetime,
    held: dict,
    wanted: dict,
    targeted: dict,
    limits: tuple[Limit, ...] = (Limit.MAX_NET,),
) -> tuple[tuple[TargetPortfolio, ...], tuple[Sizing, ...], Book]:
    """One strategy's target and sizing, and the book it held, for `World.decide`."""
    target = TargetPortfolio(at, CHAN, {i: Decimal(q) for i, q in targeted.items()})
    sizing = Sizing(CHAN, {i: Decimal(q) for i, q in wanted.items()}, limits)
    return (target,), (sizing,), book({CHAN: held})


def cut_claim(strategy: str, limits_and_depth: str) -> str:
    """The page name a cut is claimed under: the strategy, then a digest of limits and depth."""
    return f"cut-{strategy}-{hashlib.sha256(limits_and_depth.encode()).hexdigest()[:16]}"


def cuts(world: World) -> list[Alarm]:
    return [a for a in world.channel.alarms if a.cause.startswith(CUT_TARGET.cause)]


@pytest.mark.parametrize("side", [1, -1])
def test_a_target_cut_below_what_is_held_pages_once_naming_the_limits_and_both_counts(
    world: World, side: int
) -> None:
    targets, sizings, holds = cut(
        FIRST,
        held={GLD: 4 * side, USO: 10 * side},
        wanted={GLD: 4 * side, USO: 10 * side},
        targeted={GLD: 0, USO: side},
        limits=(Limit.MAX_GROSS, Limit.MAX_NET),
    )
    result = world.decide(FIRST, sized=(targets, sizings), holds=holds)
    # An alert and no halt, so the decision succeeds and the ping goes.
    assert result.halt is None and world.channel.pings == 1
    (alarm,) = world.channel.alarms
    assert alarm.cause == f"{CUT_TARGET.cause}:{CHAN}:max_gross-max_net:deep"
    assert (alarm.section, alarm.row) == ("Alarms on the order path", CUT_TARGET.row)
    assert alarm.reason == (
        "max_gross, max_net cut chan's target at the decision of 2026-11-30T20:40Z to less than "
        "it holds, so the decision asks to trade away part of a position its forecast holds: "
        f"GLD held {4 * side}, {4 * side} with no limit and targeted 0; "
        f"USO held {10 * side}, {10 * side} with no limit and targeted {side}. "
        "It is an alert and no halt, and the gate decides each order"
    )
    assert world.store.get(
        page_claim_key(DEPLOYMENT, RUN, cut_claim(CHAN, "max_gross-max_net:deep"))
    )
    # The same cut at the next decision of the run pages nothing more.
    again = cut(SECOND, *_legs(side), limits=(Limit.MAX_GROSS, Limit.MAX_NET))
    world.decide(SECOND, sized=again[:2], holds=holds)
    assert len(cuts(world)) == 1


def _legs(side: int) -> tuple[dict, dict, dict]:
    return (
        {GLD: 4 * side, USO: 10 * side},
        {GLD: 4 * side, USO: 10 * side},
        {GLD: 0, USO: side},
    )


def test_another_set_of_limits_cutting_the_same_strategy_pages_again(world: World) -> None:
    held, wanted, targeted = _legs(1)
    targets, sizings, holds = cut(FIRST, held, wanted, targeted)
    world.decide(FIRST, sized=(targets, sizings), holds=holds)
    targets, sizings, holds = cut(SECOND, held, wanted, targeted, (Limit.MAX_POSITION,))
    world.decide(SECOND, sized=(targets, sizings), holds=holds)
    assert [a.cause for a in cuts(world)] == [
        f"{CUT_TARGET.cause}:chan:max_net:deep",
        f"{CUT_TARGET.cause}:chan:max_position:deep",
    ]


def test_a_deeper_cut_by_the_same_limits_pages_again_and_once(world: World) -> None:
    """A cap trims USO by one share, then a V read low cuts it to one: two pages, not three."""
    holds = book({CHAN: {USO: 10}})
    for at, left in ((FIRST, 9), (SECOND, 1), (THIRD, 2)):
        targets, sizings, _ = cut(at, {USO: 10}, {USO: 10}, {USO: left})
        world.decide(at, sized=(targets, sizings), holds=holds)
    assert [a.cause for a in cuts(world)] == [
        f"{CUT_TARGET.cause}:chan:max_net:light",
        f"{CUT_TARGET.cause}:chan:max_net:deep",
    ]


def test_strategies_whose_names_meet_a_limits_name_page_apart(world: World) -> None:
    """`a` cut by max_position and max_gross, and `a-max_position` by max_gross alone."""
    held, wanted, targeted = _legs(1)
    first, first_sizing, _ = cut(
        FIRST, held, wanted, targeted, (Limit.MAX_POSITION, Limit.MAX_GROSS)
    )
    second, second_sizing, _ = cut(FIRST, held, wanted, targeted, (Limit.MAX_GROSS,))
    named = (
        (replace(first[0], strategy="a"), replace(second[0], strategy="a-max_position")),
        (
            replace(first_sizing[0], strategy="a"),
            replace(second_sizing[0], strategy="a-max_position"),
        ),
    )
    world.decide(FIRST, sized=named, holds=book({"a": held, "a-max_position": held}))
    assert [a.cause for a in cuts(world)] == [
        f"{CUT_TARGET.cause}:a:max_position-max_gross:deep",
        f"{CUT_TARGET.cause}:a-max_position:max_gross:deep",
    ]
    for name, limits in (("a", "max_position-max_gross"), ("a-max_position", "max_gross")):
        claim = cut_claim(name, f"{limits}:deep")
        assert world.store.get(page_claim_key(DEPLOYMENT, RUN, claim))


DEPTHS = {
    # Under half of 10 is deep, and 4 is one share under it.
    "under-half": ({USO: 10}, {USO: 10}, {USO: 4}, "deep"),
    # Half of the smaller count: 4 of 6 with no limit is light, though under half of 10 held.
    "against-the-count-with-no-limit": ({USO: 10}, {USO: 6}, {USO: 4}, "light"),
    "against-what-is-held": ({USO: 6}, {USO: 10}, {USO: 4}, "light"),
    # One deep leg makes the cut deep.
    "one-leg-deep": ({GLD: 4, USO: 10}, {GLD: 4, USO: 10}, {GLD: 3, USO: 1}, "deep"),
}


@pytest.mark.parametrize("case", DEPTHS)
def test_a_cut_is_deep_where_a_leg_is_under_half_of_the_smaller_count(world: World, case) -> None:
    held, wanted, targeted, depth = DEPTHS[case]
    targets, sizings, holds = cut(FIRST, held, wanted, targeted)
    world.decide(FIRST, sized=(targets, sizings), holds=holds)
    (alarm,) = cuts(world)
    assert alarm.cause == f"{CUT_TARGET.cause}:chan:max_net:{depth}"


def test_a_page_names_only_the_legs_cut_below_what_is_held(world: World) -> None:
    # GLD is held at what it is targeted, and USO below.
    targets, sizings, holds = cut(
        FIRST, held={GLD: 1, USO: 10}, wanted={GLD: 4, USO: 10}, targeted={GLD: 1, USO: 2}
    )
    world.decide(FIRST, sized=(targets, sizings), holds=holds)
    (alarm,) = cuts(world)
    assert (
        "GLD" not in alarm.reason and "USO held 10, 10 with no limit and targeted 2" in alarm.reason
    )


NO_CUT = {
    # A target the limit cut to what is held sells nothing.
    "at-what-is-held": ({USO: 5}, {USO: 10}, {USO: 5}, (Limit.MAX_NET,)),
    "above-what-is-held": ({USO: 3}, {USO: 10}, {USO: 5}, (Limit.MAX_NET,)),
    # A cut beside a leg of zero, from flat, sells nothing.
    "a-leg-of-zero-from-flat": ({}, {GLD: 4, USO: 10}, {GLD: 0, USO: 1}, (Limit.MAX_POSITION,)),
    # A price shrank the target and no limit did, which data's move flag reports.
    "no-limit-cut": ({USO: 10}, {USO: 1}, {USO: 1}, ()),
    # Rounding alone, with no limit, leaves a target below both, and is no cut.
    "rounding-alone": ({USO: 11}, {USO: "10.4"}, {USO: 10}, ()),
    # The forecast turned, so it sells the position, and no limit made that sale.
    "the-forecast-turned": ({USO: -10}, {USO: 10}, {USO: 1}, (Limit.MAX_NET,)),
    "the-forecast-wants-none": ({GLD: 4}, {GLD: 0, USO: 10}, {GLD: 0, USO: 1}, (Limit.MAX_NET,)),
    # The forecast wants less than is held, and the limit cut no further than it wanted.
    "cut-to-what-is-wanted": ({USO: 10}, {USO: 5}, {USO: 5}, (Limit.MAX_NET,)),
    # A limit bound before rounding, and the rounded target is what no limit gives.
    "a-limit-that-moved-no-share": ({USO: 12}, {USO: "11.25"}, {USO: 11}, (Limit.MAX_POSITION,)),
    # A held position of zero is no holding.
    "held-at-zero": ({USO: 0}, {USO: 10}, {USO: 1}, (Limit.MAX_NET,)),
    # A book can keep a position of zero in an instrument the forecast no longer names.
    "a-zero-outside-the-legs": ({"SPY": 0}, {USO: 10}, {USO: 1}, (Limit.MAX_NET,)),
}


@pytest.mark.parametrize("case", NO_CUT)
def test_a_cut_that_sells_nothing_the_forecast_holds_pages_nothing(world: World, case) -> None:
    held, wanted, targeted, limits = NO_CUT[case]
    targets, sizings, holds = cut(FIRST, held, wanted, targeted, limits)
    result = world.decide(FIRST, sized=(targets, sizings), holds=holds)
    assert result.halt is None and world.channel.alarms == [] and world.channel.pings == 1


def test_a_target_cut_below_wanted_and_held_pages_for_the_shares_the_limit_sells(
    world: World,
) -> None:
    # The forecast wants 5 of the 10 held, and the limit cuts that to 2.
    targets, sizings, holds = cut(FIRST, {USO: 10}, {USO: 5}, {USO: 2})
    world.decide(FIRST, sized=(targets, sizings), holds=holds)
    (alarm,) = cuts(world)
    assert "USO held 10, 5 with no limit and targeted 2" in alarm.reason


def test_a_halted_portfolio_pages_its_halt_and_reads_no_target(world: World) -> None:
    # Portfolio's halted result lists no file, and its halt is what pages.
    result = world.decide(FIRST, {"portfolio": ("no forecast", None)})
    assert result.halt is None
    assert [a.cause for a in world.channel.alarms] == [
        f"{HALT_STORED.cause}:{halt_digest('no forecast')}"
    ]


def _unlisted(world: World, at: datetime, stage: str, name: str) -> None:
    key = result_key(DEPLOYMENT, RUN, at, stage)
    found = world.storage.read_result(key, at)
    assert found is not None
    want = output_key(DEPLOYMENT, RUN, at, stage, name)
    outputs = tuple(ref for ref in found.outputs if ref.key != want)
    _rewrite(world, key, encode(replace(found, outputs=outputs)))


def _relist(world: World, at: datetime, stage: str, key: str, data: bytes) -> None:
    """Point a stage's result at a rewritten output, as a writer of that file would."""
    result_at = result_key(DEPLOYMENT, RUN, at, stage)
    found = world.storage.read_result(result_at, at)
    assert found is not None
    outputs = tuple(BlobRef(key, sha256_of(data)) if r.key == key else r for r in found.outputs)
    _rewrite(world, result_at, encode(replace(found, outputs=outputs)))


def _twice(world: World, at: datetime, stage: str, name: str) -> None:
    key = result_key(DEPLOYMENT, RUN, at, stage)
    found = world.storage.read_result(key, at)
    assert found is not None
    want = output_key(DEPLOYMENT, RUN, at, stage, name)
    (ref,) = [r for r in found.outputs if r.key == want]
    _rewrite(world, key, encode(replace(found, outputs=(*found.outputs, ref))))


def _rewrite(world: World, key: str, data: bytes | None) -> None:
    """Replace or remove a blob behind the store's back, as a fault would."""
    path = world.root / key
    path.unlink()
    if data is not None:
        path.write_bytes(data)


UNREAD = {
    "no-target": lambda w: _unlisted(w, FIRST, PORTFOLIO_STAGE, TARGET_OUTPUT),
    "no-sizing": lambda w: _unlisted(w, FIRST, PORTFOLIO_STAGE, SIZING_OUTPUT),
    "no-book": lambda w: _unlisted(w, FIRST, RECOVER_STAGE, BOOK_OUTPUT),
    "no-caps": lambda w: _unlisted(w, FIRST, RECOVER_STAGE, CAPS_OUTPUT),
    "a-target-listed-twice": lambda w: _twice(w, FIRST, PORTFOLIO_STAGE, TARGET_OUTPUT),
    "a-target-that-is-not-one": lambda w: _rewrite(
        w, output_key(DEPLOYMENT, RUN, FIRST, PORTFOLIO_STAGE, TARGET_OUTPUT), b"not a target"
    ),
    "a-sizing-that-is-not-one": lambda w: _rewrite(
        w, output_key(DEPLOYMENT, RUN, FIRST, PORTFOLIO_STAGE, SIZING_OUTPUT), b"not a sizing"
    ),
    "a-book-gone": lambda w: _rewrite(
        w, output_key(DEPLOYMENT, RUN, FIRST, RECOVER_STAGE, BOOK_OUTPUT), None
    ),
}


@pytest.mark.parametrize("case", UNREAD)
def test_a_target_sizing_book_or_caps_monitoring_cannot_read_halts_it(world: World, case) -> None:
    """Never a silent pass: monitoring's own halt pages, and no ping goes."""
    held, wanted, targeted = _legs(1)
    targets, sizings, holds = cut(FIRST, held, wanted, targeted)
    world.stored(FIRST, sized=(targets, sizings), holds=holds)
    UNREAD[case](world)
    result = world.run(FIRST)
    assert result.halt is not None
    assert cuts(world) == [] and len(_own_halts(world)) == 1
    assert world.channel.pings == 0


def test_targets_and_sizings_of_other_strategies_halt_monitoring(world: World) -> None:
    held, wanted, targeted = _legs(1)
    targets, sizings, holds = cut(FIRST, held, wanted, targeted)
    other = (replace(sizings[0], strategy="other"),)
    world.stored(FIRST, sized=(targets, other), holds=holds)
    result = world.run(FIRST)
    assert result.halt is not None
    assert "portfolio's targets are of chan and its sizings of other" in result.halt.reason
    assert world.channel.pings == 0


def test_a_strategy_named_twice_halts_rather_than_reading_one(world: World) -> None:
    held, wanted, targeted = _legs(1)
    targets, sizings, holds = cut(FIRST, held, wanted, targeted)
    world.stored(FIRST, sized=(targets * 2, sizings * 2), holds=holds)
    result = world.run(FIRST)
    assert result.halt is not None
    assert "names a strategy more than once" in result.halt.reason


def test_a_count_with_no_limit_rounds_half_a_step_toward_zero() -> None:
    assert uncut(Decimal("2.5"), Decimal(1)) == 2
    assert uncut(Decimal("-2.5"), Decimal(1)) == -2
    assert uncut(Decimal("2.500000001"), Decimal(1)) == 3
    assert uncut(Decimal("-9.666666667"), Decimal(1)) == -10
    assert uncut(Decimal("0.25"), Decimal("0.1")) == Decimal("0.2")
    # An odd count, which half to even would send away from zero.
    assert uncut(Decimal("3.5"), Decimal(1)) == 3


@pytest.mark.parametrize("g", [945, 900, 903, 999, 1035])
def test_a_count_with_no_limit_is_portfolios_own_target_with_no_limit(g: int) -> None:
    """At G of 945 the basket count is 10.5, so USO sits exactly on half a share."""
    config = strategy(f'instruments = ["GLD", "USO"]\n[portfolio]\ngross = {g}\n')
    for direction in (1, -1):
        target, sizing = sized(direction, config=config)
        assert sizing.cut == ()
        assert {i: uncut(q, Decimal(1)) for i, q in sizing.wanted.items()} == target.shares


def test_a_count_with_no_limit_is_read_at_recovers_share_step(world: World) -> None:
    """At a step of 0.1, 9.94 wanted is 9.9 with no limit, so a target of 9.9 cut nothing."""
    targets, sizings, holds = cut(FIRST, {USO: 10}, {USO: "9.94"}, {USO: "9.9"})
    world.stored(FIRST, sized=(targets, sizings), holds=holds, step=Decimal("0.1"))
    assert world.run(FIRST).halt is None and cuts(world) == []
    targets, sizings, holds = cut(SECOND, {USO: 10}, {USO: "9.96"}, {USO: "9.9"})
    world.stored(SECOND, sized=(targets, sizings), holds=holds, step=Decimal("0.1"))
    world.run(SECOND)
    (alarm,) = cuts(world)
    assert "USO held 10, 10 with no limit and targeted 9.9" in alarm.reason


def test_a_limit_that_refused_the_rounded_target_pages_with_no_limit_named(world: World) -> None:
    """Portfolio's own sizing: a limit just under the rounded target sends it toward zero.

    G of 870 asks for 9.67 baskets, which round to 10 USO and 4 GLD, what is held. A limit
    0.0001 under that refuses the rounded target, and every leg goes toward zero, to 9 and 3.
    `cut` names nothing, because the unrounded target fit the limit.
    """
    holds = book({CHAN: {USO: 10, GLD: -4}})
    target, sizing = sized(1, config=strategy(text(870)), limits=held_to(max_gross="1124.9999"))
    assert (sizing.cut, target.shares) == ((), {GLD: Decimal(-3), USO: Decimal(9)})
    world.decide(FIRST, sized=((replace(target, decision_at=FIRST),), (sizing,)), holds=holds)
    (alarm,) = cuts(world)
    assert alarm.cause == f"{CUT_TARGET.cause}:chan:after-rounding:light"
    assert alarm.reason.startswith(
        "a limit that refused the rounded target, which sent every leg toward zero, cut chan's "
    )
    assert "GLD held -4, -4 with no limit and targeted -3" in alarm.reason
    assert "USO held 10, 10 with no limit and targeted 9" in alarm.reason


def test_a_limit_portfolio_names_that_moved_no_share_pages_nothing(world: World) -> None:
    """Portfolio's own sizing: max_position binds at 11.2, and 11.25 rounds to 11 anyway."""
    config = strategy('instruments = ["GLD", "USO"]\n[portfolio]\ngross = 900\n')
    legs = {USO: 1, GLD: "-0.3"}
    free, _ = sized(1, legs, config=config)
    target, sizing = sized(1, legs, config=config, limits=held_to(max_position={USO: "11.2"}))
    assert sizing.cut == (Limit.MAX_POSITION,) and target.shares == free.shares
    holds = book({CHAN: {USO: 12, GLD: -4}})
    world.decide(FIRST, sized=((replace(target, decision_at=FIRST),), (sizing,)), holds=holds)
    assert world.channel.alarms == [] and world.channel.pings == 1


def test_each_strategy_a_limit_cut_pages_on_its_own(world: World) -> None:
    """Each strategy's own target is read: chan is cut by max_net, other by max_gross."""
    held, wanted, targeted = _legs(1)
    one, one_sizing, _ = cut(FIRST, held, wanted, targeted)
    two, two_sizing, _ = cut(FIRST, held, wanted, {GLD: 2, USO: 5}, (Limit.MAX_GROSS,))
    other = (replace(two[0], strategy="other"), replace(two_sizing[0], strategy="other"))
    flat_target, flat_sizing = flat(FIRST)
    third = (replace(flat_target[0], strategy="third"), replace(flat_sizing[0], strategy="third"))
    holds = book({CHAN: held, "other": held, "third": held})
    # Stored out of name order, and paged in it.
    targets = (third[0], other[0], one[0])
    sizings = (other[1], third[1], one_sizing[0])
    world.decide(FIRST, sized=(targets, sizings), holds=holds)
    pages = cuts(world)
    assert [a.cause for a in pages] == [
        f"{CUT_TARGET.cause}:chan:max_net:deep",
        f"{CUT_TARGET.cause}:other:max_gross:light",
    ]
    assert "GLD held 4, 4 with no limit and targeted 0" in pages[0].reason
    assert "GLD held 4, 4 with no limit and targeted 2" in pages[1].reason
    assert "USO held 10, 10 with no limit and targeted 5" in pages[1].reason


def test_a_page_writes_a_count_without_its_trailing_zeros(world: World) -> None:
    targets, sizings, holds = cut(FIRST, {USO: "10.000000000"}, {USO: 10}, {USO: 1})
    world.decide(FIRST, sized=(targets, sizings), holds=holds)
    (alarm,) = cuts(world)
    assert "USO held 10, 10 with no limit and targeted 1." in alarm.reason


def test_a_page_writes_a_fraction_as_held_and_a_negative_zero_as_zero(world: World) -> None:
    targets, sizings, holds = cut(
        FIRST, {USO: "-10.5"}, {USO: "-10.5"}, {USO: "-0"}, (Limit.MAX_POSITION,)
    )
    world.decide(FIRST, sized=(targets, sizings), holds=holds)
    (alarm,) = cuts(world)
    assert "USO held -10.5, -10 with no limit and targeted 0." in alarm.reason


def test_monitorings_result_names_each_file_it_read_for_the_cut(world: World) -> None:
    result = world.decide(FIRST)
    named = set(result.header.inputs)
    for stage, name in (
        (PORTFOLIO_STAGE, TARGET_OUTPUT),
        (PORTFOLIO_STAGE, SIZING_OUTPUT),
        (RECOVER_STAGE, BOOK_OUTPUT),
        (RECOVER_STAGE, CAPS_OUTPUT),
    ):
        assert output_key(DEPLOYMENT, RUN, FIRST, stage, name) in named


def test_a_strategy_whose_name_cannot_form_a_key_halts_monitoring(world: World) -> None:
    held, wanted, targeted = _legs(1)
    targets, sizings, _ = cut(FIRST, held, wanted, targeted)
    bad = "a/b"
    named = (replace(targets[0], strategy=bad),), (replace(sizings[0], strategy=bad),)
    world.stored(FIRST, sized=named, holds=book({bad: held}))
    result = world.run(FIRST)
    assert result.halt is not None and "cannot form a storage key" in result.halt.reason
    assert cuts(world) == []


@pytest.mark.parametrize(
    "legs",
    [{USO: Decimal(10)}, {USO: Decimal(10), GLD: Decimal(4), "SPY": Decimal(1)}],
    ids=["fewer", "more"],
)
def test_targets_and_sizings_with_other_legs_halt_monitoring(world: World, legs: dict) -> None:
    held, wanted, targeted = _legs(1)
    targets, sizings, holds = cut(FIRST, held, wanted, targeted)
    other = (replace(sizings[0], wanted=legs),)
    world.stored(FIRST, sized=(targets, other), holds=holds)
    result = world.run(FIRST)
    assert result.halt is not None and "name other legs" in result.halt.reason
    assert cuts(world) == [] and world.channel.pings == 0


def test_a_held_leg_portfolio_did_not_size_halts_monitoring(world: World) -> None:
    targets, sizings, holds = cut(FIRST, {USO: 10, "SPY": 5}, {USO: 10}, {USO: 1})
    world.stored(FIRST, sized=(targets, sizings), holds=holds)
    result = world.run(FIRST)
    assert result.halt is not None
    assert "chan holds SPY, and portfolio's target names no such leg" in result.halt.reason


def test_a_book_file_of_two_books_halts_monitoring(world: World) -> None:
    held, wanted, targeted = _legs(1)
    targets, sizings, holds = cut(FIRST, held, wanted, targeted)
    world.stored(FIRST, sized=(targets, sizings), holds=holds)
    key = output_key(DEPLOYMENT, RUN, FIRST, RECOVER_STAGE, BOOK_OUTPUT)
    two = encode_output(Book, File(world.header(RECOVER_STAGE, FIRST), (holds, holds), False))
    _rewrite(world, key, two)
    _relist(world, FIRST, RECOVER_STAGE, key, two)
    result = world.run(FIRST)
    assert result.halt is not None and "hold 2 and 1 entries, not one each" in result.halt.reason


@pytest.mark.parametrize("left_out", [RECOVER_STAGE, PORTFOLIO_STAGE])
def test_a_stage_that_does_not_read_both_portfolio_and_recover_halts(
    world: World, left_out: str
) -> None:
    held, wanted, targeted = _legs(1)
    targets, sizings, holds = cut(FIRST, held, wanted, targeted)
    world.stored(FIRST, sized=(targets, sizings), holds=holds)
    row = TABLE.stage(MONITORING_STAGE)
    stage = MonitoringStage(
        world.storage,
        pages=world.pages,
        stage=row.name,
        kind=row.kind,
        reads=tuple(r for r in row.inputs if r != left_out),
        decisions=DECISIONS,
        deployment=DEPLOYMENT,
        run=RUN,
        release=RELEASE,
        config_hashes=TABLE.hashes_for(row.name),
        live=False,
        dead_man=world.dead_man,
    )
    result = world.run(FIRST, stage)
    assert result.halt is not None
    assert "cannot tell whether a limit cut a target" in result.halt.reason


def test_a_caps_file_of_two_entries_halts_monitoring(world: World) -> None:
    held, wanted, targeted = _legs(1)
    targets, sizings, holds = cut(FIRST, held, wanted, targeted)
    world.stored(FIRST, sized=(targets, sizings), holds=holds)
    key = output_key(DEPLOYMENT, RUN, FIRST, RECOVER_STAGE, CAPS_OUTPUT)
    header = world.header(RECOVER_STAGE, FIRST)
    two = encode_output(HardCaps, File(header, (caps(), caps(share_step=Decimal("0.1"))), False))
    _rewrite(world, key, two)
    _relist(world, FIRST, RECOVER_STAGE, key, two)
    result = world.run(FIRST)
    assert result.halt is not None and "hold 1 and 2 entries, not one each" in result.halt.reason


def test_the_drill_a_v_read_100_times_low_against_a_held_position_pages_the_cut(
    world: World,
) -> None:
    """halts-and-drills.md's row for a cut target: a V read 100 times low, held, alerts.

    Portfolio's own sizing makes the target, as `test_5_a_v_read_low_that_leaves_one_share_is_
    sized_to_it` does: a true V of 250,000 read as 2,500 caps net at 200, which leaves one
    share of USO and none of GLD against 10 and 4 held.
    """
    owners = replace(PORTFOLIO_CAPS, share=Decimal("0.02"))
    holds = book({CHAN: {USO: 10, GLD: 4}}, cash=249_100)
    target, sizing = sized(1, {USO: 1, GLD: "0.4"}, owners=owners, v=valuation(2500), holds=holds)
    assert sizing.cut == (Limit.MAX_NET,)
    world.decide(FIRST, sized=((replace(target, decision_at=FIRST),), (sizing,)), holds=holds)
    (alarm,) = world.channel.alarms
    assert alarm.cause == f"{CUT_TARGET.cause}:chan:max_net:deep"
    assert alarm.reason.startswith("max_net cut chan's target")
    assert (
        "GLD held 4, 4 with no limit and targeted 0; USO held 10, 10 with no limit and targeted 1"
        in alarm.reason
    )
    assert world.channel.pings == 1


# The dead-man ping


def test_a_refusal_the_forwarder_marked_withholds_every_ping_for_an_hour(world: World) -> None:
    world.decide(FIRST)
    assert world.channel.pings == 1
    world.refused_at = world.timer.now() + timedelta(seconds=30)
    world.timer.move(60)
    world.decide(SECOND)
    assert world.channel.pings == 1
    # Decisions a few minutes apart are still withheld, so the check goes down past its grace.
    world.timer.move(30 * 60)
    world.decide(THIRD)
    assert world.channel.pings == 1
    assert json.loads(world.lines[-1].removeprefix("MONITORING "))["ping"] == "withheld"
    world.timer.move(WITHHOLD_FOR.total_seconds())
    world.decide(FOURTH)
    assert world.channel.pings == 2


def test_the_withhold_outlasts_the_dead_man_checks_grace() -> None:
    from ithildinruntime.runtime.supervisor.deadline import HEARTBEAT_GRACE

    assert WITHHOLD_FOR > HEARTBEAT_GRACE


UNREADABLE_FILES = [
    (ValueError("not JSON"), "it is corrupt: ValueError"),
    (PermissionError("denied"), "monitoring cannot open it: PermissionError"),
]


@pytest.mark.parametrize(("error", "said"), UNREADABLE_FILES, ids=["corrupt", "unopened"])
def test_a_marker_that_cannot_be_read_withholds_the_ping(
    world: World, error: Exception, said: str
) -> None:
    def unreadable() -> datetime:
        raise error

    world.dead_man._refused_at = unreadable
    world.decide(FIRST)
    assert world.channel.pings == 0
    assert f"marker of a refused push cannot be read, {said}" in world.lines[-1]


def test_a_record_that_names_a_time_to_come_hides_no_refusal(world: World) -> None:
    future = FIRST + timedelta(days=3)
    data = encode(Heartbeat(format=1, writer="forged", at=future, restarts=None))
    world.store.create(heartbeat_key(DEPLOYMENT, "monitoring", future), data, sha256_of(data))
    world.refused_at = FIRST - timedelta(days=2)
    world.decide(FIRST)
    assert world.channel.pings == 0


def test_the_ping_and_its_withhold_are_recorded_for_the_next_decision(world: World) -> None:
    world.refused_at = FIRST - timedelta(days=1)
    world.decide(FIRST)
    # No withhold is recorded after the refusal yet, so this decision withholds and records it.
    assert world.channel.pings == 0
    record = decode(world.store.get(heartbeat_key(DEPLOYMENT, "monitoring", FIRST)), PingRecord)
    assert (record.at, record.withheld) == (FIRST, True)
    world.timer.move(WITHHOLD_FOR.total_seconds())
    world.decide(SECOND)
    assert world.channel.pings == 1


def test_a_ping_that_raced_the_forwarders_marker_starts_no_hour(world: World) -> None:
    # The forwarder marks a refusal with its journal line's time, seconds after which a ping
    # can go. That ping is no withhold, so the next decision still withholds.
    world.dead_man.finish([])
    world.refused_at = world.timer.now() - timedelta(seconds=5)
    world.timer.move(24 * 3600)
    assert world.dead_man.finish([]).sent is False


def test_a_refusal_older_than_the_records_are_kept_withholds_nothing(world: World) -> None:
    from ithildinruntime.monitoring import SETTLED_AFTER

    world.refused_at = world.timer.now() - SETTLED_AFTER - timedelta(seconds=1)
    assert world.dead_man.finish([]).sent is True
    world.refused_at = world.timer.now() - SETTLED_AFTER
    assert world.dead_man.finish([]).sent is False


def test_a_list_of_the_ping_records_the_store_will_not_give_withholds(world: World) -> None:
    world.refused_at = world.timer.now() - timedelta(days=1)

    def refuse(prefix: str, after: str | None) -> list[str]:
        raise StoreUnavailable(prefix, "no answer")

    world.store.list = refuse  # type: ignore[method-assign]
    pinged = world.dead_man.finish([])
    assert pinged.sent is False and "could not be listed" in pinged.why


def test_a_monitoring_that_cannot_read_a_result_halts_and_sends_no_ping(world: World) -> None:
    result = world.run(FIRST)
    assert (
        result.halt is not None and "is not stored, and monitoring reads it" in result.halt.reason
    )
    assert world.channel.pings == 0
    # Its own halt pages, once in the run, so the owner learns why no ping came.
    (alarm,) = world.channel.alarms
    assert alarm.reason.startswith("monitoring stored a halt at the decision of 2026-11-30T20:40Z")
    world.run(FIRST)
    assert len(world.channel.alarms) == 1


def test_a_silent_watch_pages_before_the_ping(world: World) -> None:
    world.silent = 61.0
    world.decide(FIRST)
    assert [a.row for a in world.channel.alarms] == [WATCH_SILENT.row]
    # The page holds back a restart where a withheld ping's line says a restart drops it.
    assert f"unless a withheld ping's line says {NOT_KEPT}" in world.channel.alarms[0].reason
    # The page says who may restart, as the duty table does.
    assert (
        "on shadow and paper by the owner or the operator and on live by the owner"
        in world.channel.alarms[0].reason
    )
    assert world.channel.pings == 1
    # One silence pages once, whichever decisions meet it.
    world.decide(SECOND)
    assert len(world.channel.alarms) == 1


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
    data = encode(Heartbeat(format=1, writer="supervisor@boot", at=at, restarts=None))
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


def test_a_fresh_supervisor_heartbeat_after_a_stale_one_pages_nothing_more(world: World) -> None:
    # A supervisor that hung and beats again on its own leaves the one page it raised. Going
    # quiet again is a new silence, named by its own newest beat, so it pages once of its own.
    made, _ = watch(world)
    beat(world, FIRST)
    assert made.tick() == []
    world.timer.move(61)
    assert made.tick() == [Paged.SENT]
    for _ in range(6):
        world.timer.move(10)
        beat(world, world.timer.now())
        assert made.tick() == []
    assert len(world.channel.alarms) == 1
    world.timer.move(61)
    assert made.tick() == [Paged.SENT]
    assert len(world.channel.alarms) == 2


def test_a_beat_caught_half_stored_by_a_freeze_pages_once_more_when_it_lands(
    world: World,
) -> None:
    from ithildinruntime.core.keys import utc_time_part

    # The runbook's drill tells this second page by its folder, which names the freeze's time.
    made, _ = watch(world)
    beat(world, FIRST)
    assert made.tick() == []
    world.timer.move(1)
    caught = world.timer.now()
    world.timer.move(60)
    assert made.tick() == [Paged.SENT]
    world.timer.move(60)
    beat(world, caught)
    assert made.tick() == [Paged.SENT]
    names = {key.split("/")[-2] for key in world.store.list("", "") if key.endswith("claim.json")}
    assert names == {f"supervisor-stale-{utc_time_part(at)}" for at in (FIRST, caught)}


def test_a_supervisor_quiet_past_the_watchs_window_pages_once_more(world: World) -> None:
    # The watch lists 5 minutes of heartbeats, so the last one leaves its list and the page is
    # claimed again under no heartbeat's name. The runbook's drill unfreezes before then.
    made, _ = watch(world)
    beat(world, FIRST)
    assert made.tick() == []
    world.timer.move(61)
    assert made.tick() == [Paged.SENT]
    world.timer.move(238)
    assert made.tick() == [Paged.QUIET]
    world.timer.move(2)
    assert made.tick() == [Paged.SENT]
    world.timer.move(600)
    assert made.tick() == [Paged.QUIET]
    names = [key.split("/")[-2] for key in world.store.list("", "") if key.endswith("claim.json")]
    assert "supervisor-stale-none" in names and len(world.channel.alarms) == 2


def test_a_stale_supervisor_reason_says_what_to_run_for_a_hung_unit_and_a_stopped_one(
    world: World,
) -> None:
    """#825: a start of an active unit does nothing, so the reason names the kill for a hung one.

    The reason reaches the journal and `ithildin alarm explain`, not the phone."""
    made, _ = watch(world)
    made.tick()
    world.timer.move(61)
    assert made.tick() == [Paged.SENT]
    (alarm,) = world.channel.alarms
    reason = " ".join(alarm.reason.split())
    said = (
        "Where nobody can reach the VM now, pull the kill switch under `supervisor-stale`. "
        "Read the supervisor's unit and this run of its journal. Where the journal says the "
        "run's halt could not be stored, kill nothing and follow that alarm. Otherwise, where "
        "the unit shows active, a start of it does nothing, so kill its container with `sudo "
        "docker kill --signal KILL ithildin-supervisor`, which its unit restarts, pulling the "
        "kill switch first where the journal says a heartbeat was not written. Where its newest "
        "line says a read or a write is tried again, or that the supervisor halts the run, "
        "wait until 90 seconds after that line before the kill. Pull the switch where "
        "`ithildin status` shows no heartbeat newer than the kill within 2 minutes, since this "
        "page may not come again. Where the unit shows failed, inactive or still stopping, pull "
        "the kill switch, and start it again only "
        "where the last step of `Bring back a supervisor whose heartbeat stopped` in "
        "docs/what-a-person-runs.md allows, which reads its restart cap and its exit's "
        "row. That section gives the steps"
    )
    # The whole reason, so an instruction added before or after the steps fails too.
    head = (
        f"no supervisor instance of {DEPLOYMENT} has beaten in the last 60 seconds of {RUN}: "
        r"no heartbeat of it is stored since \d{4}-\d\d-\d\dT\d\d:\d\dZ\. So nothing watches "
        "orders in doubt or writes the run's stop. "
    )
    assert re.fullmatch(head + re.escape(said), reason), reason


def test_the_hung_supervisor_section_puts_each_command_under_its_own_state() -> None:
    # The whole section, so an instruction cannot change its order, lose its condition or
    # gain a step unseen. Numbers a table holds come from it: the cap, the unit's start limit
    # and step 7a's kills from RESTARTS, the delay from the unit's RestartSec, and the stop's
    # longest wait from STOP_TIMEOUTS. The exit codes are the exit-code table's, ExecMainCode's
    # 2 and 3 are systemd's codes for a process a signal killed or dumped, and the minute and
    # the 2 minutes are the runbook's own waits.
    doc = (Path(__file__).resolve().parent.parent / "docs" / "what-a-person-runs.md").read_text()
    section = doc.split("#### Bring back a supervisor whose heartbeat stopped\n", 1)[1]
    section = section.split("\n#### ", 1)[0]
    text = release_files()["systemd/ithildin-supervisor.service"]
    (delay,) = re.findall(r"^RestartSec=(\d+)s$", text, re.MULTILINE)
    cap = RESTARTS["supervisor"]
    # A kill halts nothing while NRestarts is below the cap, and the limit counts the first
    # start.
    below, starts = cap - 1, cap + 1
    # A stop that stores its halts may outlast the supervisor's stop timeout.
    assert STOP_TIMEOUTS["supervisor"] % 60 == 0, "the section states the stop in minutes"
    stopping = STOP_TIMEOUTS["supervisor"] // 60
    # Step 7a kills at each count from the one restart step 7 leaves up to one below the cap.
    kills = " and at ".join(str(n) for n in range(1, cap))
    said = (
        "A page titled `No supervisor instance's heartbeat is fresh` says no supervisor "
        "has stored a heartbeat for over a minute of the run. Slice 1 runs one "
        "supervisor, so until it is back nothing watches orders in doubt or writes the "
        "run's stop. The host's watchdog does not watch the supervisor, because the "
        "supervisor writes no heartbeat file under `/run/ithildin/beat/`. So a supervisor"
        " that hangs while its unit stays active is caught only by this page, and a start"
        " of an active unit does nothing. The steps on the VM are the owner's, because "
        "shadow and paper refuse a session to every other role. Wherever a step below "
        "pulls the kill switch under `supervisor-stale`, and wherever the owner cannot "
        "reach the VM, the pull is `ithildin switch pull --account <account> --name "
        'supervisor-stale --reason "no supervisor heartbeat is fresh, ends once ithildin '
        'status shows one, the cancels of this pull are done and no send still runs"`, '
        "which the operator may run too, as [Which duty each "
        "credential holds](#which-duty-each-credential-holds) says. It stops every new "
        "order while nothing may be watching the run. Clear it, as [Resume "
        "trading](#resume-trading) says, once `ithildin status --account <account>` shows"
        " a fresh `supervisor's last heartbeat`, execution's cancels for the pull are done, "
        "and the send of each decision already due has ended. The second rule of [Every kill "
        "switch pull in these steps](#every-kill-switch-pull-in-these-steps) says how to tell "
        "the last two. Where the supervisor stays down for the rest of the session, a fresh "
        "heartbeat comes only after the next morning's start, so read it then. "
        "The page is no sign of recovery, because once no heartbeat is left in its window"
        " it pages only once in the run. 1. **Read its unit and this run of its "
        "journal,** on the VM. The second command reads only the unit's current run, so a"
        " fault an earlier run met does not show. Run `ithildin status --account "
        "<account>` again too. Where its `supervisor's last heartbeat` is now under a "
        "minute old, the supervisor is back, so kill nothing. Where the first command "
        "prints `ActiveState=activating`, the unit is restarting the supervisor, so read "
        f"it again after {delay} seconds. Where it prints `ActiveState=deactivating`, a "
        f"stop is storing its halts, which can outlast the unit's {stopping}-minute stop "
        "timeout, so pull the kill switch under `supervisor-stale`, kill nothing and read"
        " it again. ```bash sudo systemctl show ithildin-supervisor.service -p "
        "ActiveState -p NRestarts -p Result -p ExecMainCode -p ExecMainStatus sudo "
        "journalctl _SYSTEMD_INVOCATION_ID=$(systemctl show -p InvocationID --value "
        "ithildin-supervisor.service) --output short-iso ``` 2. **Where this run's "
        "journal says the run's halt could not be stored, kill nothing.** The supervisor "
        "tries the halt again on each tick and writes no heartbeat meanwhile, and a "
        "restart would know nothing of the halt. Follow that alarm: it names its own kill"
        " switch entry, `run-halt-unstored`, and says when to clear it. 3. **Otherwise, "
        "where it prints `ActiveState=active`, kill its container,** because a start of "
        "an active unit does nothing. Where this run's journal says a heartbeat was not "
        "written, pull the kill switch under `supervisor-stale` first, because the "
        "restart may meet the same fault and end on an exit that stores no halt. The "
        "supervisor may still be at work where the journal's newest line says that S3 did not "
        "answer a read or a write, `so it is tried again`, or is the alarm that the supervisor "
        "halts the run, which comes before the halt is stored. Then wait once, until 90 seconds "
        "after that line, and read steps 1 and 2 again before the kill. The "
        f"unit's process ends on the kill, and the unit restarts the supervisor {delay} "
        "seconds later. ```bash sudo docker kill --signal KILL ithildin-supervisor ``` "
        f"The restart spends one of the supervisor's {cap} restarts. The restart cap "
        f"stores no halt for it while `NRestarts` printed {below} or less, its restart "
        "switch reads `on`, which `sudo python3 /usr/lib/ithildin/ithildin_host.py "
        "restart-switch ithildin-supervisor.service` prints, the same read its unit's "
        "start makes, and nobody has started the unit by hand without `systemctl "
        f"reset-failed` since the session's start. The unit's limit allows {starts} "
        "starts, its first included, and `reset-failed` clears it. Otherwise the restart "
        "is refused, and the host's handler stores the run's halt, or pages to pull the "
        "kill switch where it cannot, as [Read a component that reached its restart "
        "cap](#read-a-component-that-reached-its-restart-cap) says. Step 7a of "
        "`scripts/units_check.py` shows the case with no halt under real systemd in CI. "
        "It freezes the supervisor with `docker pause`, starts its unit to no effect, and"
        f" kills it at {kills} restarts, expecting a restart, a new start record and no "
        "halt each time. Expect `ActiveState=active` with `NRestarts` one higher within a"
        " minute, and, within 2 minutes of the kill, `ithildin status --account "
        "<account>` to show a `supervisor's last heartbeat` newer than the kill. Where it"
        " does not, or as soon as the unit reads `failed` or `inactive`, pull the kill switch "
        "under `supervisor-stale`, then read the unit again from step 1. Otherwise wait the full "
        "2 minutes, because the time it needs grows with the journal, as "
        "[How long a killed supervisor takes to its first heartbeat]"
        "(architecture/08-crosscutting-concepts.md"
        "#how-long-a-killed-supervisor-takes-to-its-first-heartbeat) says. "
        "4. **Where it prints `ActiveState=failed` or "
        "`ActiveState=inactive`, the supervisor stopped, so pull the kill switch under "
        "`supervisor-stale` first,** because nothing watches the run while it is down, "
        "whatever stopped it. Then run `ithildin halt explain --account <account>; echo "
        '"exit $?"` from the laptop, which prints its exit code last. A start waits until'
        " all three of these allow it, and any one of them holds it. 1. **The restart "
        "cap.** Where it prints a `restart cap: supervisor` line for today's run, or says"
        " its `restart cap record supervisor.json is not one this checkout reads`, or any"
        " page about the supervisor's restart cap came, such as one saying it could not "
        "be checked, follow [Read a component that reached its restart "
        "cap](#read-a-component-that-reached-its-restart-cap), through every read and "
        "every pull it asks for, before any start. Its clear waits for the next session, "
        "and does not hold the start. 2. **The store.** Where `halt explain` exits with "
        "any code other than 0, start nothing until a run of it exits 0, because only "
        "then has it read the store and every cap record. 3. **The exit.** Read the row "
        "of its exit, the `ExecMainStatus` step 1 printed, in [What each exit code "
        "means](#what-each-exit-code-means) before starting it, because some exits keep "
        "it stopped. Where `ExecMainCode` printed 2 or 3, a signal ended the process and "
        "`ExecMainStatus` names the signal, so its row is the one for any other exit. - A"
        " supervisor that ended with 3, whose alarm says nothing records the halt, stays "
        "stopped for the rest of the session, because a start in this session judges the "
        "run afresh and stores the run's stop. - One that ended with 2, 4, 5 or 6 stores "
        "no halt through its cap, and after 2, 5 or 6 the workers may trade on with "
        "nothing watching them, so fix what its row names. Once all three allow it, clear"
        " the unit and start it. The start brings the watch back and clears no halt. "
        "```bash sudo systemctl reset-failed ithildin-supervisor.service sudo systemctl "
        "start ithildin-supervisor.service ```"
        " Where the supervisor ended because it halted the run, and that halt's cause "
        "was false, lift the halt in place of that start. Clear `supervisor-stale` "
        "first, because [`ithildin run unhalt`](#ithildin-run-unhalt---account-a---"
        "reason-why---check) refuses while the switch is pulled. This clear waits for "
        "the cancels and the sends named above, but not for a fresh heartbeat. The "
        "run's halt still stops every new order, and the command lifts it only once the "
        "supervisor has stored two heartbeats."
    )
    assert " ".join(section.split()) == said
    # The joined text drops indentation, so pin the exit notes inside the list's third item.
    assert "\n      - A supervisor that ended with 3," in section
    assert "\n      - One that ended with 2, 4, 5 or 6" in section


@pytest.mark.parametrize("ended", [run_stop_key, run_halt_key])
def test_no_supervisor_heartbeat_pages_once_and_none_after_the_runs_stop(
    world: World, ended: Callable[[str, str], str]
) -> None:
    made, _ = watch(world)
    made.tick()
    world.timer.move(61)
    assert made.tick() == [Paged.SENT]
    world.timer.move(60)
    assert made.tick() == [Paged.QUIET]
    data = b"{}"
    world.store.create(ended(DEPLOYMENT, RUN), data, sha256_of(data))
    other, _ = watch(world)
    other.tick()
    world.timer.move(120)
    assert other.tick() == []
    assert len(world.channel.alarms) == 1


def test_a_halt_a_person_lifted_leaves_the_supervisor_watched(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ithildin run unhalt` removes `halt.json`, and a watch that saw it goes on watching."""
    halt = run_halt_key(DEPLOYMENT, RUN)
    world.store.create(halt, b"{}", sha256_of(b"{}"))
    made, _ = watch(world)
    made.tick()
    world.timer.move(120)
    assert made.tick() == []
    # One dropped read of a halt that stands says nothing of it, so it pages nothing.
    real = world.store.head
    with monkeypatch.context() as patch:

        def head(key: str):
            if key == halt:
                raise StoreUnavailable(key, "no answer")
            return real(key)

        patch.setattr(world.store, "head", head)
        assert made.tick() == []
    world.store.delete_if_match(halt, world.store.head(halt).etag)
    assert made.tick() == [Paged.SENT]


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
    from ithildinruntime.execution.retrying import BOUND
    from ithildinruntime.monitoring import WATCH_SILENT_AFTER
    from ithildinruntime.runtime.supervisor.deadline import HEARTBEAT_GRACE, IN_DOUBT_LIMIT

    # A decision's send stage can wait out an order in doubt before monitoring runs, either to
    # the run's halt or, as #580 lets it, through its own lookups to its bound, whichever is
    # later. A page refused then is pushed again past the claim's limit, so the grace covers
    # both and the watch's silence. The stage deadlines #11 builds join this sum when they land.
    longest = max(IN_DOUBT_LIMIT, BOUND) + CLAIM_LIMIT + timedelta(seconds=WATCH_SILENT_AFTER)
    assert longest < HEARTBEAT_GRACE


# The real channel under the claims


class Topic:
    """A stand-in push server answering each post with the next status it is given."""

    def __init__(self, *answers: int) -> None:
        self.answers = list(answers)
        self.posts: list[str] = []

    def __call__(self, address: str, body: bytes, headers: object) -> int:
        self.posts.append(body.decode())
        return self.answers.pop(0) if self.answers else 200


def real_channel(world: World, topic: Topic) -> None:
    from ithildinruntime.adapters.ntfy import Load, NtfyAlerts, Pager, Repeats
    from ithildinruntime.runtime.supervisor.deadline import (
        CAUSE_ENDS_AFTER,
        PAGE_AGAIN_FIRST,
        PAGE_AGAIN_FIRST_FOR,
        PAGE_AGAIN_LATER,
    )

    pager = Pager(
        environment="shadow",
        address="https://ntfy.example/secret",
        post=topic,
        repeats=Repeats(PAGE_AGAIN_FIRST, PAGE_AGAIN_FIRST_FOR, PAGE_AGAIN_LATER, CAUSE_ENDS_AFTER),
        load=Load(250, 188),
    )
    world.pinged = False
    alerts = NtfyAlerts(
        pager,
        world.timer.now,
        ping=lambda: setattr(world, "pinged", True),
        record=lambda line: None,
    )
    world.pages = Pages(
        storage=world.storage,
        store=world.store,
        alerts=alerts,
        instance="monitoring@a",
        now=world.timer.now,
    )
    world.dead_man._alerts = alerts


def test_a_refused_page_is_posted_again_through_the_real_pager_before_any_ping(
    world: World,
) -> None:
    topic = Topic(503)
    real_channel(world, topic)
    world.decide(FIRST, data_halt(world, FIRST))
    assert len(topic.posts) == 1 and world.pages.owed and not world.pinged
    world.timer.move(CLAIM_LIMIT.total_seconds())
    # Inside the pager's own 15 minutes, which would have held the repeat and read as sent.
    ((key, paged),) = world.pages.resend(f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/")
    assert paged is Paged.SENT and len(topic.posts) == 2
    assert world.store.get(key.replace("claim.json", "sent.json"))
    world.decide(SECOND)
    assert world.pinged


def test_a_halt_that_returns_after_a_success_is_posted_however_soon(world: World) -> None:
    topic = Topic()
    real_channel(world, topic)
    world.decide(FIRST, data_halt(world, FIRST))
    world.decide(SECOND)
    world.decide(THIRD, data_halt(world, THIRD))
    assert len(topic.posts) == 2


def test_a_claim_that_cannot_be_read_pages_once_and_withholds_the_ping(world: World) -> None:
    key = page_claim_key(DEPLOYMENT, RUN, "halt-abc-none")
    world.store.create(key, b"not a claim", sha256_of(b"not a claim"))
    prefix = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/"
    assert [p for _, p in world.pages.resend(prefix)] == [Paged.SENT]
    assert [p for _, p in world.pages.resend(prefix)] == [Paged.QUIET]
    (alarm,) = world.channel.alarms
    assert alarm.row == "A claim on a page that monitoring cannot read" and key in alarm.reason
    # It tells the owner to write a sent record, since the bucket refuses a delete there.
    assert "the owner writes an empty sent record beside it" in alarm.reason
    assert alarm.clears is Clears.OWNER
    world.decide(FIRST)
    assert world.channel.pings == 0


def test_a_watch_whose_first_tick_hangs_reads_as_silent_from_its_start(world: World) -> None:
    made, _ = watch(world)
    assert made.silence() is None
    made._started, made._started_moment = world.timer.now(), world.timer.monotonic()
    world.timer.move(61)
    assert made.silence() == (61.0, FIRST)
    made.tick()
    assert made.silence() == (0.0, FIRST + timedelta(seconds=61))


def test_a_supervisor_beat_that_names_a_time_to_come_is_skipped(world: World) -> None:
    made, _ = watch(world)
    made.tick()
    beat(world, FIRST + timedelta(hours=1))
    world.timer.move(61)
    assert made.tick() == [Paged.SENT]


# Edges the claims and the limits turn on


def test_a_refused_push_with_no_claim_behind_it_withholds_the_ping(world: World) -> None:
    world.store.refused = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/"
    world.channel.refuse = True
    world.decide(FIRST, data_halt(world, FIRST))
    assert world.pages.owed == () and world.channel.pings == 0
    assert "a push of monitoring's own was refused" in world.lines[-1]
    # It holds the ping back for the hour, as a refusal the forwarder marked does.
    world.store.refused = None
    world.timer.move(5 * 60)
    world.decide(SECOND)
    assert world.channel.pings == 0
    world.timer.move(WITHHOLD_FOR.total_seconds())
    world.decide(THIRD)
    assert world.channel.pings == 1


def test_a_cause_naming_its_own_stage_or_a_stage_not_read_is_no_halt_passed_on(
    world: World,
) -> None:
    own = result_key(DEPLOYMENT, RUN, FIRST, "risk")
    stranger = result_key(DEPLOYMENT, RUN, FIRST, "nowhere")
    assert not passed_on(BlobRef(own, "c" * 64), "risk", READS)
    assert not passed_on(BlobRef(stranger, "c" * 64), "risk", READS)
    assert passed_on(BlobRef(own, "c" * 64), "portfolio", READS)
    world.decide(
        FIRST,
        {
            "risk": ("its own result", BlobRef(own, "c" * 64)),
            "portfolio": ("a stage nothing reads", BlobRef(stranger, "c" * 64)),
        },
    )
    assert sorted(a.reason.split(" stored")[0] for a in world.channel.alarms) == [
        "portfolio",
        "risk",
    ]


def test_a_watch_silent_exactly_at_its_limit_pages_nothing(world: World) -> None:
    from ithildinruntime.monitoring import WATCH_SILENT_AFTER

    world.silent = WATCH_SILENT_AFTER
    world.decide(FIRST)
    assert world.channel.alarms == []
    world.silent = WATCH_SILENT_AFTER + 0.001
    world.decide(SECOND)
    assert [a.row for a in world.channel.alarms] == [WATCH_SILENT.row]


def test_a_supervisor_beat_exactly_at_its_limit_is_fresh(world: World) -> None:
    from ithildinruntime.monitoring import SUPERVISOR_LIMIT

    made, _ = watch(world)
    made.tick()
    world.timer.move(SUPERVISOR_LIMIT.total_seconds())
    beat(world, FIRST)
    assert made.tick() == []
    world.timer.at += timedelta(microseconds=1)
    assert made.tick() == [Paged.SENT]


@pytest.mark.parametrize(
    ("after", "pinged"), [(-1, True), (0, False)], ids=["just-before", "same-moment"]
)
def test_a_refusal_before_the_first_withhold_is_settled_by_it_and_one_at_it_is_not(
    world: World, after: int, pinged: bool
) -> None:
    world.refused_at = world.timer.now() - timedelta(days=1)
    assert world.dead_man.finish([]).sent is False
    withheld = world.timer.now()
    # Past the hour, so only whether the withhold came after the refusal decides.
    world.timer.move(WITHHOLD_FOR.total_seconds() + 1)
    world.refused_at = withheld + timedelta(microseconds=after)
    assert world.dead_man.finish([]).sent is pinged


def test_a_withhold_record_dated_in_the_future_cannot_end_a_withhold_early(world: World) -> None:
    from ithildinruntime.monitoring import FUTURE_ALLOWANCE

    world.refused_at = world.timer.now() - timedelta(minutes=1)
    later = world.timer.now() + FUTURE_ALLOWANCE + timedelta(seconds=1)
    data = encode(PingRecord(format=1, writer="forged", at=later, withheld=True))
    world.store.create(heartbeat_key(DEPLOYMENT, "monitoring", later), data, sha256_of(data))
    assert world.dead_man.finish([]).sent is False
    real = world.timer.now()
    world.timer.at = real + WITHHOLD_FOR
    assert world.dead_man.finish([]).sent is True


def test_a_heartbeat_dated_exactly_at_the_allowance_still_counts(world: World) -> None:
    from ithildinruntime.monitoring import FUTURE_ALLOWANCE

    made, _ = watch(world)
    made.tick()
    world.timer.move(61)
    beat(world, world.timer.now() + FUTURE_ALLOWANCE)
    assert made.tick() == []


def test_a_claim_gone_from_the_listing_is_owed_no_more_and_the_ping_comes_back(
    world: World,
) -> None:
    key = page_claim_key(DEPLOYMENT, RUN, "halt-abc-none")
    world.store.create(key, b"not a claim", sha256_of(b"not a claim"))
    prefix = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/"
    world.pages.resend(prefix)
    assert world.pages.owed == (key,)
    # A claim gone from the listing, however it went, is owed no more.
    (world.root / key).unlink()
    world.pages.resend(prefix)
    assert world.pages.owed == ()
    world.decide(FIRST)
    assert world.channel.pings == 1


def test_a_sent_record_the_owner_writes_frees_an_unreadable_claim(world: World) -> None:
    key = page_claim_key(DEPLOYMENT, RUN, "halt-abc-none")
    world.store.create(key, b"not a claim", sha256_of(b"not a claim"))
    prefix = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/"
    world.pages.resend(prefix)
    assert world.pages.owed == (key,)
    # As the runbook's row says, since the bucket refuses a delete under runs/ to all but
    # the owner's role: a person reads it and pages what it held, and the owner writes an
    # empty sent record at the claim's key with its last claim.json replaced by sent.json.
    sent = key[: -len("claim.json")] + "sent.json"
    assert sent == page_sent_key(DEPLOYMENT, RUN, "halt-abc-none")
    world.store.create(sent, b"", sha256_of(b""))
    world.pages.resend(prefix)
    assert world.pages.owed == ()
    world.decide(FIRST)
    assert world.channel.pings == 1


def test_a_refused_page_about_an_unreadable_claim_goes_at_the_next_sweep(world: World) -> None:
    key = page_claim_key(DEPLOYMENT, RUN, "halt-abc-none")
    world.store.create(key, b"not a claim", sha256_of(b"not a claim"))
    prefix = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/"
    world.channel.refuse = True
    assert [p for _, p in world.pages.resend(prefix)] == [Paged.REFUSED]
    world.channel.refuse = False
    assert [p for _, p in world.pages.resend(prefix)] == [Paged.SENT]
    assert [p for _, p in world.pages.resend(prefix)] == [Paged.QUIET]


def test_a_flag_on_a_halted_decisions_snapshot_still_pages(world: World) -> None:
    flags = {"GLD": (flag("close-to-close move past the written multiple"),)}
    world.decide(FIRST, data_halt(world, FIRST), flags=flags)
    rows = sorted(a.row for a in world.channel.alarms)
    assert rows == sorted([HALT_STORED.row, MOVE_FLAG.row])


def test_decisions_twenty_minutes_apart_still_take_the_check_down_after_a_refusal(
    world: World,
) -> None:
    from ithildinruntime.runtime.supervisor.deadline import HEARTBEAT_GRACE

    sent = [world.dead_man.finish([]).sent]
    world.refused_at = world.timer.now() + timedelta(minutes=1)
    for _ in range(5):
        world.timer.move(20 * 60)
        sent.append(world.dead_man.finish([]).sent)
    # Minutes 0, 20, 40, 60, 80 and 100, as the drill decides. The withhold runs an hour from
    # the first one withheld, at minute 20, so no ping lands within the check's grace of that
    # slot, and the check goes down.
    assert sent == [True, False, False, False, True, True]
    missed, next_sent = timedelta(minutes=20), timedelta(minutes=80)
    assert next_sent - missed > HEARTBEAT_GRACE
    # The grace also ends before the next decision's slot, so one missed ping pages by itself.
    assert HEARTBEAT_GRACE < timedelta(minutes=20)


def test_the_withhold_ends_exactly_an_hour_after_the_first_one_withheld(world: World) -> None:
    world.dead_man.finish([])
    world.refused_at = world.timer.now() + timedelta(seconds=1)
    world.timer.move(60)
    assert world.dead_man.finish([]).sent is False
    first = world.timer.now()
    world.timer.at = first + WITHHOLD_FOR - timedelta(microseconds=1)
    assert world.dead_man.finish([]).sent is False
    world.timer.at = first + WITHHOLD_FOR
    assert world.dead_man.finish([]).sent is True


def test_a_channel_with_no_push_is_refused_at_the_start(world: World) -> None:
    class Plain:
        def alarm(self, alarm: Alarm) -> None:
            pass

        def heartbeat(self) -> None:
            pass

    with pytest.raises(TypeError, match="need a channel with push"):
        Pages(
            storage=world.storage,
            store=world.store,
            alerts=Plain(),  # type: ignore[arg-type]
            instance="monitoring@a",
            now=world.timer.now,
        )


def test_a_page_owed_while_the_sweep_lists_is_still_owed_after_it(world: World) -> None:
    prefix = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/"
    listed = world.store.list
    claim = page_claim_key(DEPLOYMENT, RUN, "halt-race-none")

    def list_then_refuse(prefix_: str, after: str | None) -> list[str]:
        keys = listed(prefix_, after)
        # A decision's page is refused on the stage's thread while the watch's sweep lists.
        world.channel.refuse = True
        world.pages.page(HALT_STORED("a halt"), claim)
        world.channel.refuse = False
        return keys

    world.store.list = list_then_refuse  # type: ignore[method-assign]
    world.pages.resend(prefix)
    assert world.pages.owed == (claim,)


def test_a_withhold_whose_record_the_store_refuses_says_so(world: World) -> None:
    world.refused_at = world.timer.now() - timedelta(minutes=1)
    world.store.refused = f"heartbeats/{DEPLOYMENT}/monitoring/"
    pinged = world.dead_man.finish([])
    assert pinged.sent is False
    assert pinged.why.endswith("and its record could not be written: StoreUnavailable")


def test_a_withhold_whose_record_is_never_written_keeps_the_check_down(world: World) -> None:
    world.refused_at = world.timer.now() - timedelta(minutes=1)
    world.store.refused = f"heartbeats/{DEPLOYMENT}/monitoring/"
    assert world.dead_man.finish([]).sent is False
    world.timer.move(2 * WITHHOLD_FOR.total_seconds())
    # No withhold was recorded after the refusal, so the hour has not started.
    assert world.dead_man.finish([]).sent is False
    world.store.refused = None
    assert world.dead_man.finish([]).sent is False
    world.timer.move(WITHHOLD_FOR.total_seconds() + 1)
    assert world.dead_man.finish([]).sent is True


def test_a_ping_the_heartbeat_service_refuses_is_named_and_withholds_nothing(
    world: World,
) -> None:
    def refused() -> None:
        raise RuntimeError("no answer")

    world.channel.heartbeat = refused  # type: ignore[method-assign]
    pinged = world.dead_man.finish([])
    assert (pinged.sent, pinged.why, pinged.failed) == (
        False,
        "the ping failed: RuntimeError",
        True,
    )
    # The stage's line says the ping failed rather than that it was withheld.
    world.decide(FIRST)
    said = json.loads(world.lines[-1].removeprefix("MONITORING "))
    assert (said["ping"], said["why"]) == ("failed", "the ping failed: RuntimeError")
    del world.channel.heartbeat
    assert world.dead_man.finish([]).sent is True and world.channel.pings == 1


def test_a_ping_the_heartbeat_service_did_not_record_names_its_answer(world: World) -> None:
    def not_found() -> None:
        raise PingRefused("the heartbeat service answered HTTP 200 OK (not found)")

    world.channel.heartbeat = not_found  # type: ignore[method-assign]
    world.decide(FIRST)
    said = json.loads(world.lines[-1].removeprefix("MONITORING "))
    assert (said["ping"], said["why"]) == (
        "failed",
        "the ping failed: the heartbeat service answered HTTP 200 OK (not found)",
    )


def test_a_restart_within_the_hour_still_withholds_for_a_refused_unclaimed_push(
    world: World, tmp_path: Path
) -> None:
    from ithildinruntime.runtime.entry import _own_refusals

    own = tmp_path / "own"
    own.mkdir()
    kept = _own_refusals(own)
    world.pages = Pages(
        storage=world.storage,
        store=world.store,
        alerts=world.channel,
        instance="monitoring@a",
        now=world.timer.now,
        **kept,
    )
    world.store.refused = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/"
    world.channel.refuse = True
    world.decide(FIRST, data_halt(world, FIRST))
    world.store.refused, world.channel.refuse = None, False
    refused = world.pages.refused_unclaimed
    assert refused is not None
    # A restart of monitoring's unit builds its pages afresh from the same state directory.
    world.pages = Pages(
        storage=world.storage,
        store=world.store,
        alerts=world.channel,
        instance="monitoring@b",
        now=world.timer.now,
        **_own_refusals(own),
    )
    # The time kept is the refusal's own, read back as it was handed over.
    assert world.pages.refused_unclaimed == refused
    world.timer.move(5 * 60)
    world.decide(SECOND)
    assert world.channel.pings == 0
    world.timer.move(WITHHOLD_FOR.total_seconds())
    world.decide(THIRD)
    assert world.channel.pings == 1


@pytest.mark.parametrize(("error", "said"), UNREADABLE_FILES, ids=["corrupt", "unopened"])
def test_a_kept_refusal_that_cannot_be_read_back_reads_as_now(
    world: World, error: Exception, said: str
) -> None:
    def unreadable() -> datetime:
        raise error

    pages = Pages(
        storage=world.storage,
        store=world.store,
        alerts=world.channel,
        instance="monitoring@a",
        now=world.timer.now,
        recall=unreadable,
    )
    assert pages.refused_unclaimed == world.timer.now()
    # The reason names the kept file, not a refusal that never happened.
    pinged = world.dead_man.finish([], pages.refused_unclaimed, pages.refused_unclaimed_why)
    assert pinged.why == (
        f"monitoring's kept time of a refused push could not be read at its start, {said}"
    )

    # The first decision after the start is withheld, and so is every ping for an hour after it.
    def finish() -> bool:
        return world.dead_man.finish([], pages.refused_unclaimed, pages.refused_unclaimed_why).sent

    world.timer.move(1)
    assert finish() is False
    world.timer.move(WITHHOLD_FOR.total_seconds() - 1)
    assert finish() is False
    world.timer.move(1)
    assert finish() is True


def test_an_unreadable_claims_refused_page_starts_no_hour(world: World) -> None:
    key = page_claim_key(DEPLOYMENT, RUN, "halt-abc-none")
    world.store.create(key, b"not a claim", sha256_of(b"not a claim"))
    world.channel.refuse = True
    world.pages.resend(f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/")
    # Its claim is owed, and the next sweep pushes the page again, so no hour is started.
    assert world.pages.refused_unclaimed is None and world.pages.owed == (key,)


def test_two_causes_that_hold_the_ping_back_are_both_named(world: World) -> None:
    def unreadable() -> datetime:
        raise ValueError("not JSON")

    world.dead_man._refused_at = unreadable
    pinged = world.dead_man.finish([], world.timer.now() - timedelta(seconds=5))
    assert "it is corrupt: ValueError, and a push of monitoring's own was refused" in pinged.why


def test_the_later_of_the_markers_refusal_and_monitorings_own_holds_the_ping(
    world: World,
) -> None:
    # An old refusal of the forwarder's, whose hour has passed, hides no newer one of
    # monitoring's own.
    world.refused_at = world.timer.now() - timedelta(days=1)
    world.dead_man.finish([])
    world.timer.move(WITHHOLD_FOR.total_seconds() + 1)
    assert world.dead_man.finish([]).sent is True
    own = world.timer.now() - timedelta(minutes=1)
    pinged = world.dead_man.finish([], own)
    assert pinged.sent is False and f"{own:%Y-%m-%dT%H:%M:%S}Z" in pinged.why


def test_a_ping_whose_record_the_store_refuses_still_goes(world: World) -> None:
    world.store.refused = f"heartbeats/{DEPLOYMENT}/monitoring/"
    assert world.dead_man.finish([]).sent is True
    assert world.channel.pings == 1


def test_a_kept_time_that_cannot_be_written_says_a_restart_would_drop_it(world: World) -> None:
    def unwritable(at: datetime) -> None:
        raise OSError("read-only")

    world.pages = Pages(
        storage=world.storage,
        store=world.store,
        alerts=world.channel,
        instance="monitoring@a",
        now=world.timer.now,
        remember=unwritable,
    )
    world.store.refused = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/"
    world.channel.refuse = True
    world.decide(FIRST, data_halt(world, FIRST))
    assert world.channel.pings == 0
    assert f"{NOT_KEPT}: OSError" in world.lines[-1]
    # The runbook's table finds the line by these words.
    runbook = (Path(__file__).parents[1] / "docs" / "halts-and-drills.md").read_text()
    assert f"\n| {NOT_KEPT} |" in runbook


def test_an_owed_page_and_an_unreadable_marker_are_both_named(world: World) -> None:
    def unreadable() -> datetime:
        raise ValueError("not JSON")

    world.dead_man._refused_at = unreadable
    pinged = world.dead_man.finish(["a claim"])
    assert "1 page(s) are still owed" in pinged.why
    assert "marker of a refused push cannot be read, it is corrupt: ValueError" in pinged.why


def test_the_reason_names_a_push_the_forwarder_sent(world: World) -> None:
    world.refused_at = world.timer.now() - timedelta(minutes=1)
    assert world.dead_man.finish([]).why.startswith("a push the forwarder sent was refused at")


def test_monitorings_worker_hands_its_pages_the_kept_time(world: World) -> None:
    from types import SimpleNamespace

    from ithildinruntime.core import Mode
    from ithildinruntime.runtime.monitoring_worker import MonitoringWorker

    kept = FIRST - timedelta(minutes=3)
    plan = SimpleNamespace(
        run=RUN,
        release=RELEASE,
        decisions=[SimpleNamespace(at=at, strategies=("chan_bollinger",)) for at in DECISIONS],
        pings=(),
    )
    made = MonitoringWorker(
        mode=Mode.SHADOW,
        storage=world.storage,
        store=world.store,
        alerts=world.channel,
        timer=world.timer,
        clock=None,
        plan=plan,  # type: ignore[arg-type]
        deployment=DEPLOYMENT,
        table=TABLE,
        record=world.lines.append,
        recall=lambda: kept,
    )
    assert made.pages.refused_unclaimed == kept


def test_monitorings_worker_holds_an_unsent_claim_owed_as_it_starts(world: World) -> None:
    from types import SimpleNamespace

    from ithildinruntime.core import Mode
    from ithildinruntime.runtime.monitoring_worker import MonitoringWorker

    claim = page_claim_key(DEPLOYMENT, RUN, "halt-abc-none")
    world.channel.refuse = True
    world.pages_of("monitoring@before").page(HALT_STORED("a halt"), claim)
    plan = SimpleNamespace(
        run=RUN,
        release=RELEASE,
        decisions=[SimpleNamespace(at=at, strategies=("chan_bollinger",)) for at in DECISIONS],
        pings=(),
    )
    made = MonitoringWorker(
        mode=Mode.SHADOW,
        storage=world.storage,
        store=world.store,
        alerts=world.channel,
        timer=world.timer,
        clock=None,
        plan=plan,  # type: ignore[arg-type]
        deployment=DEPLOYMENT,
        table=TABLE,
        record=world.lines.append,
    )
    assert made.pages.owed == (claim,)
    # Its pages write to the journal the worker was handed.
    world.channel.refuse = False
    stored = world.storage.claim

    def no_sent_record(key: str, data: bytes) -> bool:
        if key.endswith("/sent.json"):
            raise StoreUnavailable(key, "no answer")
        return stored(key, data)

    world.storage.claim = no_sent_record  # type: ignore[method-assign]
    other = page_claim_key(DEPLOYMENT, RUN, "watch-silent-x")
    assert made.pages.page(HALT_STORED("another"), other) is Paged.SENT
    assert '"sent_record": "not confirmed"' in world.lines[-1]


def test_monitorings_worker_hands_out_a_journal_whose_failure_stops_nothing(
    world: World,
) -> None:
    from types import SimpleNamespace

    from ithildinruntime.core import Mode
    from ithildinruntime.runtime.monitoring_worker import MonitoringWorker

    def broken(line: str) -> None:
        raise BrokenPipeError("stderr")

    plan = SimpleNamespace(
        run=RUN,
        release=RELEASE,
        decisions=[SimpleNamespace(at=at, strategies=("chan_bollinger",)) for at in DECISIONS],
        pings=(),
    )
    made = MonitoringWorker(
        mode=Mode.SHADOW,
        storage=world.storage,
        store=world.store,
        alerts=world.channel,
        timer=world.timer,
        clock=None,
        plan=plan,  # type: ignore[arg-type]
        deployment=DEPLOYMENT,
        table=TABLE,
        record=broken,
    )

    def refused(*args: object) -> list[str]:
        raise StoreUnavailable("runs/", "no answer")

    world.store.list = refused  # type: ignore[method-assign]
    # The sweep's error is journaled, and a journal that cannot take it stops no tick.
    assert made.watch is not None
    made.watch.tick()
    # Pages, the watch and the stage all write through that one guarded writer.
    stage = made.handlers[MONITORING_STAGE]
    assert made.pages._record is made.watch._record is stage._record  # type: ignore[attr-defined]


def test_a_new_refusal_clears_an_earlier_faults_reason(world: World) -> None:
    def unreadable() -> datetime:
        raise ValueError("not JSON")

    world.pages = Pages(
        storage=world.storage,
        store=world.store,
        alerts=world.channel,
        instance="monitoring@a",
        now=world.timer.now,
        recall=unreadable,
        remember=lambda at: None,
    )
    assert world.pages.refused_unclaimed_why is not None
    world.timer.move(60)
    world.store.refused = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pages/"
    world.channel.refuse = True
    world.decide(FIRST, data_halt(world, FIRST))
    assert world.pages.refused_unclaimed_why is None
    assert "a push of monitoring's own was refused at" in world.lines[-1]
    assert "could not be read" not in world.lines[-1]


def test_an_older_refusal_that_lands_last_keeps_the_later_time(world: World) -> None:
    kept: list[datetime] = []
    world.pages = Pages(
        storage=world.storage,
        store=world.store,
        alerts=world.channel,
        instance="monitoring@a",
        now=world.timer.now,
        remember=kept.append,
    )
    later = world.timer.now()
    with world.pages._lock:
        world.pages._keep_refused(later)
        world.pages._keep_refused(later - timedelta(seconds=5))
    assert world.pages.refused_unclaimed == later and kept == [later]


def test_a_refusal_at_the_instant_held_is_kept_again_and_clears_the_reason(world: World) -> None:
    def unreadable() -> datetime:
        raise ValueError("not JSON")

    kept: list[datetime] = []
    world.pages = Pages(
        storage=world.storage,
        store=world.store,
        alerts=world.channel,
        instance="monitoring@a",
        now=world.timer.now,
        recall=unreadable,
        remember=kept.append,
    )
    held = world.pages.refused_unclaimed
    assert held is not None and world.pages.refused_unclaimed_why is not None
    with world.pages._lock:
        world.pages._keep_refused(held)
    assert kept == [held] and world.pages.refused_unclaimed_why is None


@pytest.mark.parametrize(
    ("error", "said"),
    [
        (ValueError("bad time"), "it is corrupt: ValueError"),
        (TypeError("a list, not a mapping"), "it is corrupt: TypeError"),
        (
            UnicodeDecodeError("utf-8", b"\\xff", 0, 1, "bad byte"),
            "it is corrupt: UnicodeDecodeError",
        ),
        (PermissionError("denied"), "monitoring cannot open it: PermissionError"),
        (IsADirectoryError("a directory"), "monitoring cannot open it: IsADirectoryError"),
    ],
)
def test_an_unreadable_file_is_named_corrupt_or_unopened_by_its_error(
    error: Exception, said: str
) -> None:
    from ithildinruntime.monitoring import unreadable

    assert unreadable(error) == said


# Each ping-only entry, #259


def _ping_only(world: World, pings=(FIRST,), decisions=()):
    from ithildinruntime.monitoring import PingOnly

    return PingOnly(
        store=world.store,
        storage=world.storage,
        pages=world.pages,
        dead_man=world.dead_man,
        deployment=DEPLOYMENT,
        run=RUN,
        pings=pings,
        decisions=decisions,
        instance="monitoring@a",
        now=world.timer.now,
        record=world.lines.append,
    )


def _entry(world: World, at: datetime):
    from ithildinruntime.core import PingEntry, decode, ping_entry_key

    return decode(world.store.get(ping_entry_key(DEPLOYMENT, RUN, at)), PingEntry)


def test_a_ping_only_entry_pings_once_its_time_has_come_and_records_it(world: World) -> None:
    entries = _ping_only(world)
    world.timer.at = FIRST - timedelta(seconds=1)
    assert entries.take(world.timer.now()) == [] and world.channel.pings == 0
    world.timer.at = FIRST
    assert entries.take(world.timer.now()) == [FIRST] and world.channel.pings == 1
    entry = _entry(world, FIRST)
    assert (entry.at, entry.sent, entry.why, entry.writer) == (FIRST, True, "", "monitoring@a")
    # Taken once: a later tick pings nothing more.
    assert entries.take(world.timer.now()) == [] and world.channel.pings == 1


def test_a_page_owed_withholds_the_entrys_ping_as_a_decisions(world: World) -> None:
    world.channel.refuse = True
    world.decide(FIRST, data_halt(world, FIRST))
    pings = world.channel.pings
    world.timer.at = SECOND
    assert _ping_only(world, (SECOND,)).take(SECOND) == [SECOND]
    assert world.channel.pings == pings
    entry = _entry(world, SECOND)
    assert not entry.sent and "page(s) are still owed" in entry.why
    (line,) = [line for line in world.lines if '"ping_only"' in line]
    assert json.loads(line.removeprefix("MONITORING "))["ping"] == "withheld"


def test_an_entry_already_recorded_is_not_pinged_again_after_a_restart(world: World) -> None:
    world.timer.at = FIRST
    assert _ping_only(world).take(FIRST) == [FIRST]
    restarted = _ping_only(world)
    assert restarted.take(FIRST) == [] and world.channel.pings == 1


def test_a_record_the_store_will_not_take_is_written_again_and_not_pinged_again(
    world: World,
) -> None:
    entries = _ping_only(world)
    world.timer.at = FIRST
    world.store.refused = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pings/"
    assert entries.take(FIRST) == [] and world.channel.pings == 1
    world.store.refused = None
    assert entries.take(FIRST) == [FIRST] and world.channel.pings == 1
    assert _entry(world, FIRST).sent


def test_the_watch_takes_each_ping_only_entry_on_its_tick(world: World) -> None:
    watch = Watch(
        pages=world.pages,
        store=world.store,
        deployment=DEPLOYMENT,
        run=RUN,
        timer=world.timer,
        clock=None,
        record=world.lines.append,
        ping_only=_ping_only(world),
    )
    world.timer.at = FIRST
    watch.tick()
    assert world.channel.pings == 1 and _entry(world, FIRST).sent


def test_monitorings_worker_hands_its_watch_the_plans_ping_only_entries(world: World) -> None:
    from types import SimpleNamespace

    from ithildinruntime.core import Mode
    from ithildinruntime.runtime.monitoring_worker import MonitoringWorker

    plan = SimpleNamespace(run=RUN, release=RELEASE, decisions=[], pings=(FIRST,))
    made = MonitoringWorker(
        mode=Mode.SHADOW,
        storage=world.storage,
        store=world.store,
        alerts=world.channel,
        timer=world.timer,
        clock=None,
        plan=plan,  # type: ignore[arg-type]
        deployment=DEPLOYMENT,
        table=TABLE,
        record=world.lines.append,
    )
    world.timer.at = FIRST
    made.watch.tick()
    assert world.channel.pings == 1 and _entry(world, FIRST).sent


def test_the_watch_sweeps_before_it_takes_an_entry_so_a_page_pushed_again_frees_its_ping(
    world: World,
) -> None:
    world.channel.refuse = True
    world.decide(FIRST, data_halt(world, FIRST))
    assert len(world.pages.owed) == 1
    world.channel.refuse = False
    world.timer.move(CLAIM_LIMIT.total_seconds())
    due = world.timer.now()
    watch = Watch(
        pages=world.pages,
        store=world.store,
        deployment=DEPLOYMENT,
        run=RUN,
        timer=world.timer,
        clock=None,
        record=world.lines.append,
        ping_only=_ping_only(world, (due,)),
    )
    pings = world.channel.pings
    watch.tick()
    # The sweep pushed the owed page again on this tick, so the entry's ping was not held back.
    assert world.pages.owed == () and world.channel.pings == pings + 1
    assert _entry(world, due).sent


class _Unanswering(Refusing):
    """A folder store whose reads under one prefix get no answer."""

    unread: str | None = None

    def get(self, key: str) -> bytes:
        if self.unread is not None and key.startswith(self.unread):
            raise StoreUnavailable(key, "no answer")
        return super().get(key)


def test_a_store_that_does_not_answer_the_entrys_read_writes_one_line_and_waits_a_tick(
    tmp_path,
) -> None:
    world = World(tmp_path)
    world.store.__class__ = _Unanswering
    world.store.unread = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pings/"
    entries = _ping_only(world)
    world.timer.at = FIRST
    assert entries.take(FIRST) == [] and world.channel.pings == 0
    assert entries.take(FIRST) == []
    (line,) = world.lines
    assert line.startswith("MONITORING ") and '"record": "not read"' in line
    world.store.unread = None
    assert entries.take(FIRST) == [FIRST] and world.channel.pings == 1


def _record_lines(world: World) -> list[dict]:
    return [
        json.loads(line.removeprefix("MONITORING "))
        for line in world.lines
        if '"ping_only"' in line and '"record"' in line
    ]


def test_a_read_then_a_record_the_store_refuses_each_write_their_own_line(tmp_path) -> None:
    world = World(tmp_path)
    world.store.__class__ = _Unanswering
    world.store.unread = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pings/"
    entries = _ping_only(world)
    world.timer.at = FIRST
    assert entries.take(FIRST) == []
    world.store.unread = None
    world.store.refused = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pings/"
    assert entries.take(FIRST) == []
    said = _record_lines(world)
    assert [line["record"] for line in said] == ["not read", "not record"], world.lines
    assert {line["ping_only"] for line in said} == {FIRST.isoformat()}


def test_two_entries_whose_records_the_store_refuses_are_each_named(tmp_path) -> None:
    world = World(tmp_path)
    world.store.refused = f"runs/{DEPLOYMENT}/{RUN}/monitoring/pings/"
    entries = _ping_only(world, (FIRST, SECOND))
    world.timer.at = SECOND
    assert entries.take(SECOND) == []
    said = [line["ping_only"] for line in _record_lines(world)]
    assert said == [FIRST.isoformat(), SECOND.isoformat()], world.lines


def test_a_read_the_store_will_not_answer_for_one_entry_leaves_a_later_entry_to_be_taken(
    tmp_path,
) -> None:
    from ithildinruntime.core import ping_entry_key

    world = World(tmp_path)
    world.store.__class__ = _Unanswering
    world.store.unread = ping_entry_key(DEPLOYMENT, RUN, FIRST)
    entries = _ping_only(world, (FIRST, SECOND))
    world.timer.at = SECOND
    assert entries.take(SECOND) == [SECOND] and world.channel.pings == 1
    said = _record_lines(world)
    assert [(line["ping_only"], line["record"]) for line in said] == [
        (FIRST.isoformat(), "not read")
    ], world.lines


def test_a_record_refused_by_two_kinds_of_error_writes_a_line_for_each(world: World) -> None:
    from ithildinruntime.core import ChecksumMismatch, StoreUnavailable

    entries = _ping_only(world)
    world.timer.at = FIRST
    created = world.store.create
    errors = [StoreUnavailable("k", "no answer"), ChecksumMismatch("k", "bad")]

    def refused(key: str, data: bytes, sha256: str) -> str:
        if errors and "/monitoring/pings/" in key:
            raise errors.pop(0)
        return created(key, data, sha256)

    world.store.create = refused  # type: ignore[method-assign]
    assert entries.take(FIRST) == [] and entries.take(FIRST) == []
    whys = [line["why"] for line in _record_lines(world)]
    assert whys == ["StoreUnavailable", "ChecksumMismatch"], world.lines
    assert entries.take(FIRST) == [FIRST] and world.channel.pings == 1


def test_a_record_the_store_will_not_take_writes_one_line_and_is_written_again(
    world: World,
) -> None:
    from ithildinruntime.core import StoreUnavailable

    entries = _ping_only(world)
    world.timer.at = FIRST
    created = world.store.create
    refusing = True

    def refused(key: str, data: bytes, sha256: str) -> str:
        if refusing and "/monitoring/pings/" in key:
            raise StoreUnavailable(key, "AccessDenied")
        return created(key, data, sha256)

    world.store.create = refused  # type: ignore[method-assign]
    assert entries.take(FIRST) == [] and entries.take(FIRST) == []
    said = [line for line in world.lines if '"record": "not record"' in line]
    assert len(said) == 1 and '"why": "StoreUnavailable"' in said[0], world.lines
    # It pinged once, and writes the record again on a later tick without a second ping.
    refusing = False
    assert entries.take(FIRST) == [FIRST] and world.channel.pings == 1


def test_a_record_another_instance_wrote_first_counts_as_recorded(world: World) -> None:
    from ithildinruntime.core import KeyExists

    entries = _ping_only(world)
    world.timer.at = FIRST
    created = world.store.create

    def raced(key: str, data: bytes, sha256: str) -> str:
        if "/monitoring/pings/" in key:
            created(key, data, sha256)
            raise KeyExists(key, "it exists")
        return created(key, data, sha256)

    world.store.create = raced  # type: ignore[method-assign]
    assert entries.take(FIRST) == [FIRST] and world.channel.pings == 1
    assert entries.take(FIRST) == []


def test_an_entry_waits_while_an_earlier_decision_has_no_monitoring_result(world: World) -> None:
    # An early close's decision at FIRST, and the full day's ping-only entry three hours on.
    entry = FIRST + timedelta(hours=3)
    entries = _ping_only(world, (entry,), decisions=(FIRST,))
    world.timer.at = entry
    # The decision hangs: no ping and no record, so the dead-man check still pages it.
    assert entries.take(entry) == [] and world.channel.pings == 0
    from ithildinruntime.core import ping_entry_key

    assert world.store.list(ping_entry_key(DEPLOYMENT, RUN, entry), None) == []
    # It writes no line either, which the runbook's list of causes relies on.
    assert not [line for line in world.lines if '"ping_only"' in line]
    # Once the decision's result lands, the entry pings late, once.
    world.decide(FIRST)
    pings = world.channel.pings
    assert entries.take(entry) == [entry] and world.channel.pings == pings + 1


def test_a_store_that_does_not_answer_for_an_earlier_decision_holds_the_entry(
    world: World, monkeypatch
) -> None:
    from ithildinruntime.core import Halt

    entry = FIRST + timedelta(hours=3)
    world.decide(FIRST)
    entries = _ping_only(world, (entry,), decisions=(FIRST,))
    world.timer.at = entry
    exists = world.storage.exists
    silent = {"on": True}

    def flaky(key: str) -> bool:
        if silent["on"] and "/monitoring/result.json" in key:
            raise Halt("the store did not answer")
        return exists(key)

    monkeypatch.setattr(world.storage, "exists", flaky)
    pings = world.channel.pings
    # The decision's result is stored, but the store does not say so: no ping, no record.
    assert entries.take(entry) == [] and world.channel.pings == pings
    assert not [line for line in world.lines if '"ping_only"' in line]
    silent["on"] = False
    assert entries.take(entry) == [entry] and world.channel.pings == pings + 1


def test_a_decision_after_the_entry_does_not_hold_it(world: World) -> None:
    later = FIRST + timedelta(hours=1)
    entries = _ping_only(world, (FIRST,), decisions=(later,))
    world.timer.at = FIRST
    assert entries.take(FIRST) == [FIRST] and world.channel.pings == 1


def test_a_ping_that_raises_is_recorded_as_failed_not_as_withheld(world: World) -> None:
    def refused() -> None:
        raise TimeoutError("healthchecks.io did not answer")

    world.channel.heartbeat = refused  # type: ignore[method-assign]
    world.timer.at = FIRST
    assert _ping_only(world).take(FIRST) == [FIRST]
    entry = _entry(world, FIRST)
    assert (entry.sent, entry.failed) == (False, True) and "TimeoutError" in entry.why
    (line,) = [line for line in world.lines if '"ping_only"' in line]
    assert json.loads(line.removeprefix("MONITORING "))["ping"] == "failed"
