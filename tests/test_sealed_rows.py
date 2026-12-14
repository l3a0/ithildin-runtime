"""The sealed rows each provisional snapshot is owed, read after the seal and stored beside it."""

from __future__ import annotations

import io
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from lake.battery import build_entry
from lake.manifest import append_quarantine

from ithildinruntime.adapters import FolderBucket, FolderStore
from ithildinruntime.core import (
    DATA_STAGE,
    PLAN_FORMAT,
    SEALED_OUTPUT,
    SNAPSHOT_OUTPUT,
    BarStatus,
    BlobHeader,
    ClockReading,
    InstrumentId,
    Mode,
    OutputFile,
    Plan,
    PlanDecision,
    Retry,
    SealedRows,
    Snapshot,
    Storage,
    StoreUnavailable,
    attempt_key,
    decode_output,
    encode,
    encode_output,
    output_key,
    plan_key,
    result_key,
    sha256_of,
)
from ithildinruntime.data import Mirror, load_master
from ithildinruntime.data.sealed_rows import NotYet, read_sealed_rows
from ithildinruntime.runtime import sealed_rows as command
from tests.support import lake as lakes
from tests.support.quotes import NONE_READ, quote
from tests.support.sealed import part_key, partition, row
from tests.support.segments import AT, DAY, DAYS, MINUTE, SESSION, TABLE
from tests.support.splits import NO_SPLITS

GLD, USO = InstrumentId("GLD"), InstrumentId("USO")
BOTH = ("GLD", "USO")
DEPLOYMENT = "paper-one"
RUN = DAY.isoformat()
HASHES = {"pair": "a" * 64}
SECOND = timedelta(seconds=1)
CUT = AT - timedelta(seconds=15)
# The quote's own minute, and the instant its cycle landed.
USED_MINUTE = AT - MINUTE
USED_AT = USED_MINUTE + SECOND
SNAP = output_key(DEPLOYMENT, RUN, AT, DATA_STAGE, SNAPSHOT_OUTPUT)
FIRST = output_key(DEPLOYMENT, RUN, AT, DATA_STAGE, SEALED_OUTPUT)
SECOND_RECORD = attempt_key(DEPLOYMENT, RUN, AT, DATA_STAGE, SEALED_OUTPUT, 2)


class Alarms:
    def __init__(self) -> None:
        self.reasons: list[str] = []

    def alarm(self, alarm) -> None:  # noqa: ANN001
        self.reasons.append(alarm.reason)

    def heartbeat(self) -> None:
        pass


class _Timer:
    """A clock whose monotonic reading moves a second at each read, so a retry reaches its end."""

    def __init__(self) -> None:
        self._ticks = 0.0

    def now(self) -> datetime:
        return SESSION.close + timedelta(hours=1)

    def monotonic(self) -> float:
        self._ticks += 1.0
        return self._ticks


class Refusing(FolderStore):
    """A folder that refuses every create while `refuse` is set, as S3 refusing a write."""

    refuse = False

    def create(self, key: str, data: bytes, sha256: str) -> str:
        if self.refuse:
            raise StoreUnavailable(key, "planted refusal")
        return super().create(key, data, sha256)


@pytest.fixture
def lake(built_lake: Path, tmp_path: Path) -> Path:
    """A lake with no bars, whose manifest lists both ledgers."""
    return lakes.copy_lake(built_lake, tmp_path / "lake", kept=())


class World:
    def __init__(self, lake: Path, tmp_path: Path) -> None:
        self.lake = lake
        self.store = Refusing(tmp_path / "store")
        self.alarms = Alarms()
        self.storage = Storage(
            self.store,
            timer=_Timer(),
            pause=lambda s: None,
            retry=Retry(deadline=timedelta(seconds=1), pause=0.1, longest_pause=0.1),
            alerts=self.alarms,
            owner_step="none",
        )
        self.mirror = Mirror(FolderBucket(lake), tmp_path / "mirror")

    def plan(self, day: date = DAY, *times: datetime) -> None:
        run = day.isoformat()
        made = Plan(
            format=PLAN_FORMAT,
            deployment=DEPLOYMENT,
            run=run,
            mode=Mode.PAPER,
            release="r1",
            decisions=tuple(PlanDecision(t, ("pair",)) for t in times or (AT,)),
            pings=(),
        )
        self.store.create(plan_key(DEPLOYMENT, run), encode(made), sha256_of(encode(made)))

    def snapshot(self, snap: Snapshot, key: str = SNAP, day: date = DAY) -> bytes:
        header = BlobHeader(
            format=1,
            deployment=DEPLOYMENT,
            run=day.isoformat(),
            stage=DATA_STAGE,
            kind="capturing",
            decision_at=snap.decision_at,
            inputs={},
            release="r1",
            config_hashes=HASHES,
        )
        data = encode_output(Snapshot, OutputFile(header, (snap,), False))
        self.store.create(key, data, sha256_of(data))
        return data

    def run(
        self,
        days: tuple[date, ...] = (DAY,),
        end: date | None = None,
        release: str = "r2",
    ) -> tuple[int, list[str]]:
        out = io.StringIO()
        code = command.store_sealed_rows(
            storage=self.storage,
            mirror=self.mirror,
            deployment=DEPLOYMENT,
            mode=Mode.PAPER,
            release=release,
            sessions=TABLE,
            master=load_master(),
            days=days,
            window_end=end,
            out=out,
        )
        return code, out.getvalue().splitlines()

    def record(self, key: str = FIRST) -> OutputFile[SealedRows]:
        return decode_output(self.store.get(key), SealedRows)

    def held(self, key: str) -> bool:
        return self.storage.find_blob(key) is not None


@pytest.fixture
def world(lake: Path, tmp_path: Path) -> World:
    return World(lake, tmp_path)


def used_quote(instrument: str, minute: datetime = USED_MINUTE, landed: datetime = USED_AT):
    return quote(
        instrument,
        1,
        2,
        AT,
        captured_at=landed,
        received={"snap_ts": minute.isoformat(), "fetch_end_ts": landed.isoformat()},
    )


def provisional(*quoted: str, at: datetime = AT, **changes: object) -> Snapshot:
    fields: dict[str, object] = {
        "decision_at": at,
        "bars": {},
        "quotes": {InstrumentId(t): used_quote(t) for t in quoted},
        "status": {InstrumentId(t): BarStatus.FRESH for t in BOTH},
        "provisional": True,
        "flags": {},
        "segments": (),
        "ledgers": {},
        **NONE_READ,
        "quotes_read_at": at,
        "clock": ClockReading(at, None),
        "splits": NO_SPLITS,
    }
    return Snapshot(**fields | changes)  # type: ignore[arg-type]


def sealed(lake: Path, t: str, *extra: dict, day: date = DAY) -> str:
    """Seal one ticker's day: its used row, an older one and any `extra`."""
    return partition(
        lake, t, row(t, AT - 3 * MINUTE), row(t, USED_MINUTE, USED_AT), *extra, day=day
    )


def both(lake: Path) -> None:
    for t in BOTH:
        sealed(lake, t)


def withhold(lake: Path, t: str) -> None:
    entry = build_entry(
        partition=part_key(t), verdict="quarantined", check="planted", observed_at=AT
    )
    append_quarantine(lake, entry)
    lakes.record(lake, "quarantine.jsonl")


# 1. Which snapshots are owed a record.


def test_a_snapshot_with_a_quote_gets_its_used_rows_stored_beside_it(world: World) -> None:
    both(world.lake)
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    code, lines = world.run()
    assert (code, lines) == (0, [f"{SNAP}: stored {FIRST}"])
    file = world.record()
    assert file.header.inputs == {SNAP: sha256_of(world.store.get(SNAP))}
    assert file.header.config_hashes == HASHES
    assert file.header.release == "r2"
    (made,) = file.entries
    assert made.decision_at == AT and made.day == DAY and made.never == ()
    assert made.quarantine == sha256_of((world.lake / "quarantine.jsonl").read_bytes())
    for t in BOTH:
        leg = made.legs[InstrumentId(t)]
        assert leg.ticker == t and leg.reason is None and leg.absent is None
        assert leg.partition is not None and leg.partition.startswith(part_key(t) + "#sha256=")
        assert [r["fetch_end_ts"] for r in leg.used] == [USED_AT.isoformat()]
        assert [r["fetch_end_ts"] for r in leg.newest] == [USED_AT.isoformat()]
        assert leg.late == ()
    assert world.alarms.reasons == []


def test_a_provisional_snapshot_with_no_quote_is_owed_a_record(world: World) -> None:
    both(world.lake)
    world.plan()
    world.snapshot(provisional())
    assert world.run() == (0, [f"{SNAP}: stored {FIRST}"])
    for leg in world.record().entries[0].legs.values():
        assert leg.used is None and leg.absent is None
        assert [r["fetch_end_ts"] for r in leg.newest] == [USED_AT.isoformat()]


@pytest.mark.parametrize("result", [None, b"a halt", b"a result with no output"])
def test_data_s_result_does_not_decide_which_snapshot_is_read(world: World, result) -> None:
    both(world.lake)
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    if result is not None:
        key = result_key(DEPLOYMENT, RUN, AT, DATA_STAGE)
        world.store.create(key, result, sha256_of(result))
    assert world.run() == (0, [f"{SNAP}: stored {FIRST}"])


def test_a_session_with_no_plan_and_a_decision_with_no_snapshot_are_owed_nothing(
    world: World,
) -> None:
    both(world.lake)
    assert world.run() == (0, [])
    world.plan()
    assert world.run() == (0, [])
    assert not world.held(FIRST)


def test_a_snapshot_that_is_not_provisional_is_owed_nothing(world: World) -> None:
    both(world.lake)
    world.plan()
    world.snapshot(provisional(provisional=False, quotes_read_at=None))
    assert world.run() == (0, [])


def test_a_later_capture_at_its_attempt_key_is_owed_nothing(world: World) -> None:
    """Every later stage reads the first capture, so a later one traded on nothing."""
    both(world.lake)
    world.plan()
    world.snapshot(provisional(provisional=False, quotes_read_at=None))
    later = attempt_key(DEPLOYMENT, RUN, AT, DATA_STAGE, SNAPSHOT_OUTPUT, 2)
    world.snapshot(provisional("GLD", "USO"), key=later)
    assert world.run() == (0, [])
    assert not world.held(FIRST)


def test_a_snapshot_of_an_earlier_format_stays_owed_beside_a_good_one(world: World) -> None:
    both(world.lake)
    other = AT - 30 * MINUTE
    world.plan(DAY, other, AT)
    bad = output_key(DEPLOYMENT, RUN, other, DATA_STAGE, SNAPSHOT_OUTPUT)
    world.store.create(bad, b'{"format": 0}', sha256_of(b'{"format": 0}'))
    world.snapshot(provisional("GLD", "USO"))
    code, lines = world.run()
    assert code == 1
    assert lines[0].startswith(f"{bad}: is of a format this release's codec refuses")
    assert f"--date {DAY.isoformat()} under the release that wrote it" in lines[0]
    assert lines[1:] == [f"{SNAP}: stored {FIRST}"]


def test_the_instruments_are_the_snapshot_s_own_whatever_the_table_holds(world: World) -> None:
    """A snapshot of one instrument reads one, and one the master lacks names why."""
    both(world.lake)
    world.plan()
    gone = InstrumentId("GONE")
    world.snapshot(provisional("GLD", status={GLD: BarStatus.FRESH, gone: BarStatus.FRESH}))
    assert world.run() == (0, [f"{SNAP}: stored {FIRST}"])
    legs = world.record().entries[0].legs
    assert set(legs) == {GLD, gone}
    assert legs[gone].ticker is None and legs[gone].used is None
    assert legs[gone].reason is not None and "GONE" in legs[gone].reason


# 2. What is read of each instrument.


def test_two_rows_at_the_quote_s_instant_are_both_stored(world: World) -> None:
    twin = row("GLD", USED_MINUTE, USED_AT, bid=161.0)
    sealed(world.lake, "GLD", twin)
    sealed(world.lake, "USO")
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    world.run()
    used = world.record().entries[0].legs[GLD].used
    assert sorted(r["bid"] for r in used) == ["160.0", "161.0"]


def test_a_minute_with_no_row_of_the_quote_s_capture_stores_none_found(world: World) -> None:
    partition(world.lake, "GLD", row("GLD", USED_MINUTE, USED_AT + 2 * SECOND))
    sealed(world.lake, "USO")
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    world.run()
    leg = world.record().entries[0].legs[GLD]
    assert leg.used == () and leg.absent is None


def test_a_gap_minute_stores_what_marketlake_said_of_it(world: World) -> None:
    partition(world.lake, "GLD", row("GLD", AT - 3 * MINUTE))
    sealed(world.lake, "USO")
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    world.run()
    leg = world.record().entries[0].legs[GLD]
    assert leg.used == ()
    assert leg.absent is not None and "has no data row at" in leg.absent
    assert [r["snap_ts"] for r in leg.newest] == [(AT - 3 * MINUTE).isoformat()]


def test_a_row_stamped_off_its_minute_is_not_found_at_the_quote_s_minute(world: World) -> None:
    """The sealed row sits a minute later, so the quote's own minute holds none of its capture."""
    partition(
        world.lake, "GLD", row("GLD", AT - 3 * MINUTE), row("GLD", USED_MINUTE + MINUTE, USED_AT)
    )
    sealed(world.lake, "USO")
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    world.run()
    leg = world.record().entries[0].legs[GLD]
    assert leg.used == ()
    assert leg.reason is None


def test_an_unreadable_stamp_stores_why_nothing_was_read(world: World) -> None:
    both(world.lake)
    world.plan()
    broken = replace(used_quote("GLD"), received={"snap_ts": "not a time"})
    world.snapshot(provisional("USO", quotes={GLD: broken, USO: used_quote("USO")}))
    world.run()
    legs = world.record().entries[0].legs
    assert legs[GLD].used is None and "'not a time' is no time" in legs[GLD].reason
    assert legs[USO].reason is None


def test_newest_is_by_the_cut_and_late_rows_land_between_it_and_the_decision(
    world: World,
) -> None:
    late = row("GLD", USED_MINUTE, CUT + 5 * SECOND, bid=170.0)
    after = row("GLD", AT, AT + SECOND, bid=180.0)
    sealed(world.lake, "GLD", late, after)
    sealed(world.lake, "USO")
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    world.run()
    leg = world.record().entries[0].legs[GLD]
    assert [r["fetch_end_ts"] for r in leg.newest] == [USED_AT.isoformat()]
    assert [r["bid"] for r in leg.late] == ["170.0"]


def test_a_day_with_no_equity_close_is_read_all_the_same(world: World) -> None:
    """`both` seals no close row, which a decision's own sealed read would refuse."""
    both(world.lake)
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    assert world.run() == (0, [f"{SNAP}: stored {FIRST}"])
    assert all(leg.reason is None for leg in world.record().entries[0].legs.values())


def test_a_withheld_day_is_marketlake_s_answer_and_is_stored(world: World) -> None:
    both(world.lake)
    withhold(world.lake, "GLD")
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    assert world.run() == (0, [f"{SNAP}: stored {FIRST}"])
    leg = world.record().entries[0].legs[GLD]
    assert leg.used is None and "is quarantined in marketlake by" in leg.reason


# 3. A day with no answer yet.


@pytest.mark.parametrize("listed", [(), ("GLD",)])
def test_an_unlisted_day_stores_nothing_and_a_later_run_stores_it(world: World, listed) -> None:
    for t in listed:
        sealed(world.lake, t)
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    code, lines = world.run()
    assert code == 0
    (line,) = lines
    assert line.startswith(f"{SNAP}: waits on marketlake, since the manifest does not list")
    assert part_key("USO") in line
    assert not world.held(FIRST)
    both(world.lake)
    assert world.run() == (0, [f"{SNAP}: stored {FIRST}"])


def test_bytes_that_differ_from_the_manifest_store_nothing_until_they_match(
    world: World,
) -> None:
    both(world.lake)
    lakes.rewrite(world.lake, part_key("GLD"), b"not the listed bytes")
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    code, (line,) = world.run()
    assert code == 0 and line.startswith(f"{SNAP}: waits on marketlake, since ")
    assert not world.held(FIRST)
    sealed(world.lake, "GLD")
    world.mirror = Mirror(FolderBucket(world.lake), world.lake.parent / "mirror-2")
    assert world.run() == (0, [f"{SNAP}: stored {FIRST}"])


def test_the_window_s_last_session_records_what_never_arrived(world: World) -> None:
    sealed(world.lake, "GLD")
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    assert world.run(end=DAY) == (0, [f"{SNAP}: never arrived, so stored {FIRST}"])
    (made,) = world.record().entries
    assert made.never == (part_key("USO"),) and made.legs == {}
    assert made.manifest == sha256_of((world.lake / "manifest.jsonl").read_bytes())
    code, (line,) = world.run(end=DAY)
    assert code == 0 and line == f"{SNAP}: never arrived, and {FIRST} already holds a record"


def test_a_session_past_the_window_is_not_read(world: World) -> None:
    both(world.lake)
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    later = DAYS[DAYS.index(DAY) + 1 :][: command.WINDOW]
    assert command.window(TABLE, TABLE.session(later[-1]).close) == tuple(later)
    assert world.run(days=tuple(later), end=later[0]) == (0, [])
    assert not world.held(FIRST)


def test_the_window_holds_only_sessions_whose_close_has_passed() -> None:
    before = TABLE.session(DAY).close - SECOND
    assert command.window(TABLE, before)[-1] == DAYS[DAYS.index(DAY) - 1]
    assert command.window(TABLE, before + SECOND)[-1] == DAY
    assert len(command.window(TABLE, before)) == command.WINDOW


# 4. No stored answer is final.


def test_a_second_run_and_a_run_under_a_later_release_write_nothing(world: World) -> None:
    both(world.lake)
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    world.run()
    assert world.run() == (0, [f"{SNAP}: {FIRST} already holds this answer"])
    assert world.run(release="r3") == (0, [f"{SNAP}: {FIRST} already holds this answer"])
    assert not world.held(SECOND_RECORD)


def test_a_verdict_written_between_two_runs_lands_beside_the_first(world: World) -> None:
    both(world.lake)
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    world.run()
    first = world.store.get(FIRST)
    withhold(world.lake, "GLD")
    world.mirror = Mirror(FolderBucket(world.lake), world.lake.parent / "mirror-2")
    assert world.run() == (0, [f"{SNAP}: stored {SECOND_RECORD}"])
    assert world.store.get(FIRST) == first
    assert "quarantined" in world.record(SECOND_RECORD).entries[0].legs[GLD].reason
    assert world.alarms.reasons == []
    assert world.run() == (0, [f"{SNAP}: {SECOND_RECORD} already holds this answer"])


def test_a_partition_restated_between_two_runs_lands_beside_the_first(world: World) -> None:
    both(world.lake)
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    world.run()
    sealed(world.lake, "GLD", row("GLD", AT - 5 * MINUTE))
    world.mirror = Mirror(FolderBucket(world.lake), world.lake.parent / "mirror-2")
    assert world.run() == (0, [f"{SNAP}: stored {SECOND_RECORD}"])
    one, two = (world.record(k).entries[0].legs[GLD].partition for k in (FIRST, SECOND_RECORD))
    assert one != two


def test_a_record_s3_refuses_exits_nonzero_and_the_next_run_stores_it(world: World) -> None:
    both(world.lake)
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    world.store.refuse = True
    code, (line,) = world.run()
    assert code == 1 and line.startswith(f"{SNAP}: its record could not be stored: ")
    world.store.refuse = False
    assert world.run() == (0, [f"{SNAP}: stored {FIRST}"])


# 5. The read on its own.


def test_the_read_gives_not_yet_naming_each_unlisted_partition(world: World) -> None:
    root = world.mirror.open()
    try:
        found = read_sealed_rows(world.mirror, root, provisional("GLD"), SESSION, load_master())
    finally:
        root.remove()
    assert isinstance(found, NotYet)
    assert found.never == tuple(sorted(part_key(t) for t in BOTH))


# 6. The record.


def test_same_answer_ignores_the_manifest_and_nothing_else() -> None:
    made = SealedRows(AT, DAY, "b" * 64, {}, ("k",), "c" * 64)
    assert made.same_answer(replace(made, manifest="d" * 64))
    assert not made.same_answer(replace(made, quarantine="e" * 64))
    assert not made.same_answer(replace(made, never=("j",)))


def test_a_record_of_partitions_that_never_arrived_holds_no_leg() -> None:
    from ithildinruntime.core import SealedLeg

    leg = SealedLeg("GLD", None, None, None, (), (), "why")
    with pytest.raises(ValueError, match="holds no leg"):
        SealedRows(AT, DAY, None, {GLD: leg}, ("k",), None)
    with pytest.raises(ValueError, match="only where partitions never arrived"):
        SealedRows(AT, DAY, None, {}, (), "c" * 64)
    with pytest.raises(ValueError, match="holds no row"):
        SealedLeg("GLD", None, (), None, (), (), "why")
    with pytest.raises(ValueError, match="is absent holds no used row"):
        SealedLeg("GLD", None, None, "said", (), (), None)


# 7. The command's entry.


def test_a_setting_it_cannot_read_exits_2_and_says_which(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(*args: object, **kwargs: object):  # noqa: ANN202
        raise command.SettingError("the settings name no environment")

    monkeypatch.setattr(command, "read_settings", missing)
    out, err = io.StringIO(), io.StringIO()
    assert command.main(["--date", DAY.isoformat()], out=out, err=err) == 2
    assert out.getvalue() == ""
    assert err.getvalue() == "a setting stops the command: the settings name no environment\n"
