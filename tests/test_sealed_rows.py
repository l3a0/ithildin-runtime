"""The sealed rows each provisional snapshot is owed, read after the seal and stored beside it."""

from __future__ import annotations

import io
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

import pyarrow as pa
import pytest
from lake import journal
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
    BlobRef,
    ClockReading,
    DecisionResult,
    Halt,
    HaltRecord,
    InstrumentId,
    Mode,
    OutputFile,
    Plan,
    PlanDecision,
    Retry,
    SealedLeg,
    SealedRows,
    SessionTable,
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
from ithildinruntime.runtime.deployment import ENVIRONMENTS, FROM_IMAGE
from tests.support import lake as lakes
from tests.support.bundles import answer, made
from tests.support.quotes import NONE_READ, quote
from tests.support.sealed import part_key, partition, row
from tests.support.segments import AT, DAY, DAYS, MINUTE, SESSION, TABLE
from tests.support.splits import NO_SPLITS

GLD, USO = InstrumentId("GLD"), InstrumentId("USO")
BOTH = ("GLD", "USO")
DEPLOYMENT = "paper-one"
RUN = DAY.isoformat()
NOTHING_OWED = (
    f"{plan_key(DEPLOYMENT, RUN)}: holds no provisional snapshot, so the session is owed nothing"
)
HASHES = {"pair": "a" * 64}
# A machine of its own, as CI's units check runs one, on the image's strategies.
ON_IMAGE = replace(
    next(e for e in ENVIRONMENTS.values() if e.machine is not None), strategies_from=FROM_IMAGE
)
SECOND = timedelta(seconds=1)
CUT = AT - timedelta(seconds=15)
# The quote's own minute, and the instant its cycle landed.
USED_MINUTE = AT - MINUTE
USED_AT = USED_MINUTE + SECOND
SNAP = output_key(DEPLOYMENT, RUN, AT, DATA_STAGE, SNAPSHOT_OUTPUT)
FIRST = output_key(DEPLOYMENT, RUN, AT, DATA_STAGE, SEALED_OUTPUT)
SECOND_RECORD = attempt_key(DEPLOYMENT, RUN, AT, DATA_STAGE, SEALED_OUTPUT, 2)
GLD_KEY = part_key("GLD")
NOT_DOWNLOADED = "a listed partition could not be downloaded, so nothing is stored: "
# The first day after DAY that is no session, such as a Saturday.
NO_SESSION = next(
    DAY + timedelta(days=n) for n in range(1, 8) if DAY + timedelta(days=n) not in TABLE.sessions
)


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
    """A folder that refuses as S3 can.

    It refuses every create while `refuse` is set, refuses to read each key in
    `unreadable`, and lets another run store the bytes in `race` at their key
    just before this one's create.
    """

    refuse = False

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.unreadable: set[str] = set()
        self.race: dict[str, bytes] = {}

    def create(self, key: str, data: bytes, sha256: str) -> str:
        if self.refuse:
            raise StoreUnavailable(key, "planted refusal")
        if (first := self.race.pop(key, None)) is not None:
            super().create(key, first, sha256_of(first))
        return super().create(key, data, sha256)

    def get(self, key: str) -> bytes:
        if key in self.unreadable:
            raise StoreUnavailable(key, "planted refusal")
        return super().get(key)

    def head(self, key: str):  # noqa: ANN201
        if key in self.unreadable:
            raise StoreUnavailable(key, "planted refusal")
        return super().head(key)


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
        bundle: str | None = None,
    ) -> tuple[int, list[str]]:
        out = io.StringIO()
        code = command.store_sealed_rows(
            storage=self.storage,
            mirror=self.mirror,
            deployment=DEPLOYMENT,
            mode=Mode.PAPER,
            release=release,
            bundle=bundle,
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


@pytest.mark.parametrize("result", [None, "halted", "no output"])
def test_data_s_result_does_not_decide_which_snapshot_is_read(world: World, result) -> None:
    both(world.lake)
    world.plan()
    data = world.snapshot(provisional("GLD", "USO"))
    if result is not None:
        header = decode_output(data, Snapshot).header
        ref = BlobRef(SNAP, sha256_of(data))
        halt = HaltRecord("planted", ref, (), (), ()) if result == "halted" else None
        made = encode(DecisionResult(header, (), halt))
        world.store.create(result_key(DEPLOYMENT, RUN, AT, DATA_STAGE), made, sha256_of(made))
    assert world.run() == (0, [f"{SNAP}: stored {FIRST}"])


def test_a_session_that_ran_other_strategies_stays_owed_and_its_record_is_left_alone(
    world: World,
) -> None:
    """The step's security master is its own choice's, which may give a leg another contract."""
    both(world.lake)
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    assert world.run()[0] == command.OK
    kept, bundle = world.store.get(FIRST), "b" * 64
    code, lines = world.run(bundle=bundle)
    assert code == command.FAILED
    assert lines == [
        f"{plan_key(DEPLOYMENT, DAY.isoformat())}: stays owed until a step holds the strategies "
        f"it ran, because the plan of {DAY.isoformat()} names the image's strategies, and this "
        f"process holds bundle {bundle[:12]}"
    ]
    assert world.store.get(FIRST) == kept


def test_a_session_with_no_plan_and_a_decision_with_no_snapshot_are_owed_nothing(
    world: World,
) -> None:
    both(world.lake)
    key = plan_key(DEPLOYMENT, RUN)
    assert world.run() == (0, [f"{key}: holds no plan, so the session is owed nothing"])
    world.plan()
    assert world.run() == (0, [NOTHING_OWED])
    assert not world.held(FIRST)


def test_each_session_of_a_window_says_when_it_is_owed_nothing(world: World) -> None:
    """A session after one that printed a line still says it is owed nothing."""
    both(world.lake)
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    later = DAYS[DAYS.index(DAY) + 1]
    at = AT + (later - DAY)
    world.plan(later, at)
    key = output_key(DEPLOYMENT, later.isoformat(), at, DATA_STAGE, SNAPSHOT_OUTPUT)
    world.snapshot(provisional(at=at, provisional=False, quotes_read_at=None), key=key, day=later)
    assert world.run(days=(DAY, later)) == (
        0,
        [
            f"{SNAP}: stored {FIRST}",
            f"{plan_key(DEPLOYMENT, later.isoformat())}: holds no provisional snapshot, "
            "so the session is owed nothing",
        ],
    )


def test_a_snapshot_that_is_not_provisional_is_owed_nothing(world: World) -> None:
    both(world.lake)
    world.plan()
    world.snapshot(provisional(provisional=False, quotes_read_at=None))
    assert world.run() == (0, [NOTHING_OWED])


def test_a_later_capture_at_its_attempt_key_is_owed_nothing(world: World) -> None:
    """Every later stage reads the first capture, so a later one traded on nothing."""
    both(world.lake)
    world.plan()
    world.snapshot(provisional(provisional=False, quotes_read_at=None))
    later = attempt_key(DEPLOYMENT, RUN, AT, DATA_STAGE, SNAPSHOT_OUTPUT, 2)
    world.snapshot(provisional("GLD", "USO"), key=later)
    assert world.run() == (0, [NOTHING_OWED])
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
    assert lines[0].endswith("so it stays owed until a step runs the release that wrote it")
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
    assert [r["fetch_end_ts"] for r in legs[GLD].used] == [USED_AT.isoformat()]
    assert legs[gone].ticker is None and legs[gone].used is None
    assert legs[gone].reason is not None and "GONE" in legs[gone].reason


def test_a_quote_of_an_instrument_its_status_does_not_name_is_read(world: World) -> None:
    both(world.lake)
    world.plan()
    world.snapshot(provisional("GLD", "USO", status={GLD: BarStatus.FRESH}))
    assert world.run() == (0, [f"{SNAP}: stored {FIRST}"])
    legs = world.record().entries[0].legs
    assert set(legs) == {GLD, USO}
    assert [r["fetch_end_ts"] for r in legs[USO].used] == [USED_AT.isoformat()]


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
    batch = journal.gap_batch(
        journal.QUOTES_SURFACE, ticker="GLD", snap_ts=USED_MINUTE, error_class="daemon_dead"
    )
    gap = pa.Table.from_batches([batch]).to_pylist()[0]
    partition(world.lake, "GLD", row("GLD", AT - 3 * MINUTE), gap)
    sealed(world.lake, "USO")
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    world.run()
    leg = world.record().entries[0].legs[GLD]
    assert leg.used == () and leg.reason is None
    assert leg.absent is not None and leg.absent.endswith("1 gap rows record the attempt.")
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
    assert leg.used == () and leg.reason is None
    assert leg.absent is not None and leg.absent.endswith("no cycle recorded the attempt.")
    assert [r["snap_ts"] for r in leg.newest] == [(USED_MINUTE + MINUTE).isoformat()]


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


@pytest.mark.parametrize("landed", [CUT, CUT + SECOND])
def test_a_row_landing_at_the_cut_is_newest_and_one_after_it_is_late(
    world: World, landed: datetime
) -> None:
    sealed(world.lake, "GLD", row("GLD", USED_MINUTE, landed, bid=170.0))
    sealed(world.lake, "USO")
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    world.run()
    leg = world.record().entries[0].legs[GLD]
    newest, late = ([r["bid"] for r in rows] for rows in (leg.newest, leg.late))
    assert (newest, late) == ((["170.0"], []) if landed == CUT else (["160.0"], ["170.0"]))


def test_a_cycle_of_an_earlier_minute_that_landed_later_is_the_newest(world: World) -> None:
    """A cycle can land after a later minute's, so the walk reads on past the first row it finds."""
    slow = row("GLD", AT - 3 * MINUTE, CUT - SECOND, bid=150.0)
    partition(world.lake, "GLD", slow, row("GLD", USED_MINUTE, USED_AT))
    sealed(world.lake, "USO")
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    world.run()
    leg = world.record().entries[0].legs[GLD]
    assert [r["bid"] for r in leg.newest] == ["150.0"] and leg.late == ()


@pytest.mark.parametrize("stamp", ["not a time", "2012-04-10T15:30:00"])
@pytest.mark.parametrize("minute", [USED_MINUTE, AT - 2 * MINUTE])
def test_a_row_whose_fetch_end_names_no_instant_stores_why(
    world: World, stamp: str, minute: datetime
) -> None:
    """The decision's own read faults on such a row, so the record says so rather than drop it."""
    sealed(world.lake, "GLD", row("GLD", minute, fetch_end_ts=stamp))
    sealed(world.lake, "USO")
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    assert world.run() == (0, [f"{SNAP}: stored {FIRST}"])
    legs = world.record().entries[0].legs
    assert legs[GLD].used is None and legs[GLD].newest == () and legs[GLD].late == ()
    assert (
        legs[GLD].reason == f"{GLD_KEY} could not be read at {minute.isoformat()}: UnsealedRefused"
    )
    assert legs[USO].reason is None


def test_a_row_of_another_ticker_stores_why(world: World) -> None:
    sealed(world.lake, "GLD", row("USO", AT - 2 * MINUTE))
    sealed(world.lake, "USO")
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    world.run()
    reason = world.record().entries[0].legs[GLD].reason
    assert reason is not None and "holds a row of ticker 'USO'" in reason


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
    assert leg.used is None and leg.reason == f"{GLD_KEY} is quarantined in marketlake"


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
    assert code == 1 and line.startswith(
        f"{SNAP}: a listed partition could not be downloaded, so nothing is stored: {GLD_KEY}"
    )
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
    assert made.why == (
        f"the manifest does not list {part_key('USO')}, so none of GLD, USO is read",
    )
    assert made.manifest == sha256_of((world.lake / "manifest.jsonl").read_bytes())
    code, (line,) = world.run(end=DAY)
    assert code == 0 and line == f"{SNAP}: {FIRST} already holds a record, so nothing is added"


def test_a_download_that_fails_its_check_at_the_window_s_end_stores_nothing_and_exits_1(
    world: World,
) -> None:
    """The runtime's own access can fail a download, so nothing blames marketlake."""
    both(world.lake)
    lakes.rewrite(world.lake, part_key("GLD"), b"not the listed bytes")
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    code, (line,) = world.run(end=DAY)
    assert code == 1 and line.startswith(
        f"{SNAP}: a listed partition could not be downloaded, so nothing is stored: {GLD_KEY}"
    )
    assert not world.held(FIRST)


@pytest.mark.parametrize("end", [None, DAY])
def test_a_manifest_that_cannot_be_read_stores_nothing_and_exits_1(
    world: World, monkeypatch: pytest.MonkeyPatch, end: date | None
) -> None:
    """The runtime's own access can be at fault, so nothing blames marketlake."""
    both(world.lake)
    world.plan()
    world.snapshot(provisional("GLD", "USO"))

    def refused() -> None:
        raise Halt("manifest.jsonl could not be downloaded: AccessDenied")

    monkeypatch.setattr(world.mirror, "open", refused)
    assert world.run(end=end) == (
        1,
        [
            f"{SNAP}: marketlake could not be read, so nothing is stored: manifest.jsonl could "
            "not be downloaded: "
            "AccessDenied"
        ],
    )
    assert not world.held(FIRST)


def test_a_session_past_the_window_is_not_read(world: World) -> None:
    both(world.lake)
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    later = DAYS[DAYS.index(DAY) + 1 :][: command.WINDOW]
    assert command.window(TABLE, TABLE.session(later[-1]).close) == tuple(later)
    code, lines = world.run(days=tuple(later), end=later[0])
    assert code == 0 and all(
        line.endswith(": holds no plan, so the session is owed nothing") for line in lines
    )
    assert len(lines) == len(later)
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


def test_a_record_another_run_stored_first_stands(world: World) -> None:
    both(world.lake)
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    world.store.race[FIRST] = b"another run's record"
    line = f"{SNAP}: another run stored {FIRST} first, so the next run compares with it"
    assert world.run() == (0, [line])
    assert world.store.get(FIRST) == b"another run's record"


@pytest.mark.parametrize("what", ["plan", "snapshot"])
def test_a_plan_or_snapshot_s3_will_not_read_exits_1(world: World, what: str) -> None:
    both(world.lake)
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    key = plan_key(DEPLOYMENT, RUN) if what == "plan" else SNAP
    world.store.unreadable.add(key)
    code, (line,) = world.run()
    assert code == 1 and line.startswith(f"{key}: could not be read: ")
    assert not world.held(FIRST)


def test_a_plan_blob_that_holds_no_plan_exits_1(world: World) -> None:
    key = plan_key(DEPLOYMENT, RUN)
    world.store.create(key, b'{"format": 0}', sha256_of(b'{"format": 0}'))
    code, (line,) = world.run()
    assert code == 1 and line.startswith(f"{key}: holds no plan this release's codec reads, ")
    assert line.endswith("so the session stays owed until a step runs the release that wrote it")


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


def test_same_answer_ignores_the_manifest_and_the_reasons_and_nothing_else() -> None:
    made = SealedRows(AT, DAY, "b" * 64, {}, ("k",), ("why",), "c" * 64)
    assert made.same_answer(replace(made, manifest="d" * 64, why=("other",)))
    assert not made.same_answer(replace(made, quarantine="e" * 64))
    assert not made.same_answer(replace(made, never=("j",)))
    assert not made.same_answer(replace(made, decision_at=AT + SECOND))
    assert not made.same_answer(replace(made, day=DAY + timedelta(days=1)))
    leg = SealedLeg("GLD", None, None, None, (), (), "why")
    held = SealedRows(AT, DAY, None, {GLD: leg}, (), (), None)
    assert not held.same_answer(replace(held, legs={GLD: replace(leg, reason="other")}))


def test_a_record_of_partitions_that_never_arrived_holds_no_leg() -> None:
    leg = SealedLeg("GLD", None, None, None, (), (), "why")
    with pytest.raises(ValueError, match="holds no leg"):
        SealedRows(AT, DAY, None, {GLD: leg}, ("k",), ("why",), "c" * 64)
    with pytest.raises(ValueError, match="only with partitions that never arrived"):
        SealedRows(AT, DAY, None, {}, (), (), "c" * 64)
    with pytest.raises(ValueError, match="only with partitions that never arrived"):
        SealedRows(AT, DAY, None, {}, (), ("why",), None)
    with pytest.raises(ValueError, match="named with a manifest and a reason"):
        SealedRows(AT, DAY, None, {}, ("k",), (), "c" * 64)
    with pytest.raises(ValueError, match="named with a manifest and a reason"):
        SealedRows(AT, DAY, None, {}, ("k",), ("why",), None)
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


def test_a_run_by_date_reads_that_session_and_records_nothing_as_never_arrived() -> None:
    assert command.chosen(TABLE, DAY, AT) == ((DAY,), None)


def test_a_scheduled_run_ends_its_window_on_its_oldest_session_only_when_whole() -> None:
    now = TABLE.session(DAY).close
    days, end = command.chosen(TABLE, None, now)
    assert len(days) == command.WINDOW and days[-1] == DAY and end == days[0]
    short = SessionTable(days[1], TABLE.last, {d: TABLE.session(d) for d in days[1:]})
    assert command.chosen(short, None, now) == (days[1:], None)


def test_a_date_that_is_no_session_halts_the_choice() -> None:
    with pytest.raises(Halt, match="holds no session"):
        command.chosen(TABLE, NO_SESSION, AT)


def test_a_session_table_that_cannot_load_exits_2(monkeypatch: pytest.MonkeyPatch) -> None:
    class Settings:
        environment = ON_IMAGE

        def release(self) -> str:
            return "r1"

    def broken() -> SessionTable:
        raise Halt("the session table fails its check")

    monkeypatch.setattr(command, "read_settings", Settings)
    monkeypatch.setattr(command, "load_sessions", broken)
    out, err = io.StringIO(), io.StringIO()
    assert command.main([], out=out, err=err) == 2
    assert out.getvalue() == ""
    assert err.getvalue() == "the command cannot start: the session table fails its check\n"


def test_a_date_that_is_no_session_exits_2(monkeypatch: pytest.MonkeyPatch) -> None:
    class Settings:
        environment = ON_IMAGE

        def release(self) -> str:
            return "r1"

    monkeypatch.setattr(command, "read_settings", Settings)
    monkeypatch.setattr(command, "load_sessions", lambda: TABLE)
    out, err = io.StringIO(), io.StringIO()
    saturday = NO_SESSION.isoformat()
    assert command.main(["--date", saturday], out=out, err=err) == 2
    assert out.getvalue() == ""
    assert err.getvalue() == (
        f"the command cannot start: the session table holds no session on {saturday}\n"
    )


# 8. Mutants that survived round 1's tests.


def test_used_holds_only_rows_at_the_quote_s_own_instant(world: World) -> None:
    sealed(world.lake, "GLD", row("GLD", USED_MINUTE, USED_MINUTE, bid=150.0))
    sealed(world.lake, "USO")
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    world.run()
    used = world.record().entries[0].legs[GLD].used
    assert [r["fetch_end_ts"] for r in used] == [USED_AT.isoformat()]


def test_a_late_row_does_not_end_the_walk_for_newest(world: World) -> None:
    partition(
        world.lake,
        "GLD",
        row("GLD", AT - 10 * MINUTE),
        row("GLD", USED_MINUTE, CUT + 5 * SECOND, bid=170.0),
    )
    sealed(world.lake, "USO")
    world.plan()
    world.snapshot(provisional("USO"))
    world.run()
    leg = world.record().entries[0].legs[GLD]
    assert [r["snap_ts"] for r in leg.newest] == [(AT - 10 * MINUTE).isoformat()]
    assert [r["bid"] for r in leg.late] == ["170.0"]


def test_a_row_landing_at_the_decision_is_late(world: World) -> None:
    sealed(world.lake, "GLD", row("GLD", USED_MINUTE, AT, bid=172.0))
    sealed(world.lake, "USO")
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    world.run()
    assert [r["bid"] for r in world.record().entries[0].legs[GLD].late] == ["172.0"]


def test_every_partition_that_fails_its_check_is_named(world: World) -> None:
    both(world.lake)
    for t in BOTH:
        lakes.rewrite(world.lake, part_key(t), b"not the listed bytes")
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    code, (line,) = world.run(end=DAY)
    assert code == 1 and all(part_key(t) in line for t in BOTH)
    assert not world.held(FIRST)


def test_a_link_that_raises_waits_and_exits_1(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    both(world.lake)
    world.plan()
    world.snapshot(provisional("GLD", "USO"))

    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("planted")

    monkeypatch.setattr(world.mirror, "partitions", boom)
    code, (line,) = world.run()
    assert code == 1 and line.startswith(
        f"{SNAP}: a listed partition could not be downloaded, so nothing is stored: {GLD_KEY}"
    )
    assert "RuntimeError" in line and "planted" not in line


@pytest.mark.parametrize("raised", ["error", "unreadable"])
def test_a_minute_read_that_raises_is_the_leg_s_reason(
    world: World, monkeypatch: pytest.MonkeyPatch, raised: str
) -> None:
    from lake.loader import SnapAbsent

    from ithildinruntime.data import sealed as reader

    both(world.lake)
    world.plan()
    world.snapshot(provisional("GLD", "USO"))

    def boom(ticker: str, day: date, snap: str, **kwargs: object) -> None:
        if raised == "error":
            raise RuntimeError("planted")
        raise SnapAbsent(ticker, str(day), snap, 0, ("bad",))

    monkeypatch.setattr(reader, "load_quotes", boom)
    assert world.run() == (0, [f"{SNAP}: stored {FIRST}"])
    leg = world.record().entries[0].legs[GLD]
    said = "could not be read" if raised == "error" else "snap_ts values in it cannot be read"
    assert leg.used is None and leg.reason is not None and said in leg.reason


def test_a_stored_record_this_release_cannot_read_gets_a_new_one_beside_it(
    world: World,
) -> None:
    both(world.lake)
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    world.store.create(FIRST, b"{}", sha256_of(b"{}"))
    assert world.run() == (0, [f"{SNAP}: stored {SECOND_RECORD}"])


def test_a_snapshot_file_of_two_entries_exits_1(world: World) -> None:
    both(world.lake)
    world.plan()
    snap = provisional("GLD", "USO")
    header = BlobHeader(
        format=1,
        deployment=DEPLOYMENT,
        run=RUN,
        stage=DATA_STAGE,
        kind="capturing",
        decision_at=AT,
        inputs={},
        release="r1",
        config_hashes=HASHES,
    )
    data = encode_output(Snapshot, OutputFile(header, (snap, snap), False))
    world.store.create(SNAP, data, sha256_of(data))
    assert world.run() == (1, [f"{SNAP}: holds 2 snapshots, not one"])


def test_a_snapshot_file_of_no_entries_exits_1(world: World) -> None:
    both(world.lake)
    world.plan()
    header = BlobHeader(
        format=1,
        deployment=DEPLOYMENT,
        run=RUN,
        stage=DATA_STAGE,
        kind="capturing",
        decision_at=AT,
        inputs={},
        release="r1",
        config_hashes=HASHES,
    )
    data = encode_output(Snapshot, OutputFile(header, (), True))
    world.store.create(SNAP, data, sha256_of(data))
    assert world.run() == (1, [f"{SNAP}: holds 0 snapshots, not one"])


def test_a_leg_holds_no_absence_beside_rows_and_no_row_beside_a_reason() -> None:
    with pytest.raises(ValueError, match="is absent holds no used row"):
        SealedLeg("GLD", None, ({"a": "b"},), "said", (), (), None)
    with pytest.raises(ValueError, match="holds no row"):
        SealedLeg("GLD", None, None, None, ({"a": "b"},), (), "why")
    with pytest.raises(ValueError, match="holds no row"):
        SealedLeg("GLD", None, None, None, (), ({"a": "b"},), "why")


def test_the_read_reports_once_per_link(world: World) -> None:
    both(world.lake)
    lakes.rewrite(world.lake, part_key("GLD"), b"not the listed bytes")
    root = world.mirror.open()
    calls: list[int] = []
    try:
        found = read_sealed_rows(
            world.mirror, root, provisional(), SESSION, load_master(), lambda: calls.append(1)
        )
    finally:
        root.remove()
    assert isinstance(found, NotYet) and found.unread and len(calls) == 2


# 9. Round 2.


def test_the_walk_reads_a_cycle_landing_batch_minutes_past_the_first_row(world: World) -> None:
    """The first row by the cut is in the quote's minute, so the walk reads BATCH minutes more."""
    from ithildinruntime.data.cycles import BATCH

    last = USED_MINUTE - BATCH * MINUTE
    partition(
        world.lake,
        "GLD",
        row("GLD", last, CUT - SECOND, bid=150.0),
        row("GLD", USED_MINUTE, USED_AT),
    )
    sealed(world.lake, "USO")
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    world.run()
    leg = world.record().entries[0].legs[GLD]
    assert [r["bid"] for r in leg.newest] == ["150.0"]


def test_a_column_of_another_type_stores_why(world: World) -> None:
    from tests.support.sealed import SCHEMA

    place = SCHEMA.get_field_index("bid_size")
    schema = SCHEMA.set(place, pa.field("bid_size", pa.int32()))
    partition(
        world.lake,
        "GLD",
        row("GLD", AT - 3 * MINUTE),
        row("GLD", USED_MINUTE, USED_AT),
        schema=schema,
    )
    sealed(world.lake, "USO")
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    assert world.run() == (0, [f"{SNAP}: stored {FIRST}"])
    reason = world.record().entries[0].legs[GLD].reason
    assert (
        reason == f"GLD on {DAY.isoformat()} has bid_size as int32, and marketlake publishes int64"
    )


def test_a_minute_with_both_faults_names_the_column_first_as_the_decision_does(
    world: World,
) -> None:
    from tests.support.sealed import SCHEMA

    place = SCHEMA.get_field_index("bid_size")
    schema = SCHEMA.set(place, pa.field("bid_size", pa.int32()))
    partition(
        world.lake,
        "GLD",
        row("GLD", USED_MINUTE, USED_AT),
        row("USO", USED_MINUTE, USED_AT),
        schema=schema,
    )
    sealed(world.lake, "USO")
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    world.run()
    reason = world.record().entries[0].legs[GLD].reason
    assert (
        reason == f"GLD on {DAY.isoformat()} has bid_size as int32, and marketlake publishes int64"
    )


def test_a_stamp_marketlake_places_and_this_read_cannot_stores_why(world: World) -> None:
    sealed(world.lake, "GLD", row("GLD", AT - 2 * MINUTE, fetch_end_ts="0001-01-01T00:30:00+01:00"))
    sealed(world.lake, "USO")
    world.plan()
    world.snapshot(provisional("GLD", "USO"))
    world.run()
    reason = world.record().entries[0].legs[GLD].reason
    at = (AT - 2 * MINUTE).isoformat()
    assert reason == f"{GLD_KEY} holds a fetch_end_ts this read cannot place at {at}"


def test_on_one_machine_the_command_wires_folders(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from ithildinruntime.adapters import FolderBucket

    place = ON_IMAGE
    settings = SimpleNamespace(
        environment=place, store=str(tmp_path / "store"), lake=str(tmp_path / "lake")
    )
    store, lake = command.wire(settings)  # type: ignore[arg-type]
    assert isinstance(store, FolderStore) and isinstance(lake.lake, FolderBucket)
    assert isinstance(lake.live, FolderBucket)


def test_a_security_master_that_cannot_load_exits_2(monkeypatch: pytest.MonkeyPatch) -> None:
    class Settings:
        environment = ON_IMAGE

        def release(self) -> str:
            return "r1"

    def refused(reference: object, sessions: object) -> None:
        raise Halt("the security master holds a bad row")

    monkeypatch.setattr(command, "read_settings", Settings)
    monkeypatch.setattr(command, "load_reference", refused)
    out, err = io.StringIO(), io.StringIO()
    assert command.main([], out=out, err=err) == 2
    assert out.getvalue() == ""
    assert err.getvalue() == "the command cannot start: the security master holds a bad row\n"


def test_the_command_reads_by_the_bundle_its_environment_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from types import SimpleNamespace

    text = "added,id,ticker,first_session,last_session\n"
    runs = answer(made(tmp_path / "bundle", **{"reference/security_master.csv": text}))
    settings = SimpleNamespace(
        environment=replace(ON_IMAGE, strategies_from=runs),
        release=lambda: "r1",
        store=str(tmp_path / "store"),
        lake=str(tmp_path / "lake"),
        mirror=tmp_path / "mirror",
    )
    handed: dict = {}
    whole = command.load_reference

    def loaded(added: object, sessions: SessionTable) -> object:
        handed["added"] = dict(added)  # type: ignore[call-overload]
        handed["reference"] = whole(added, sessions)  # type: ignore[arg-type]
        return handed["reference"]

    monkeypatch.setattr(command, "load_reference", loaded)
    monkeypatch.setattr(command, "store_sealed_rows", lambda **named: handed.update(named) or 0)
    assert command.main([], settings=settings) == 0  # type: ignore[arg-type]
    assert handed["bundle"] == runs.sha256
    assert handed["added"] == {"reference/security_master.csv": text}
    assert handed["master"] is handed["reference"].master


def test_a_mirror_folder_that_cannot_be_made_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from types import SimpleNamespace

    place = ON_IMAGE
    blocked = tmp_path / "a file"
    blocked.write_text("")
    settings = SimpleNamespace(
        environment=place,
        store=str(tmp_path / "store"),
        lake=str(tmp_path / "lake"),
        mirror=blocked / "mirror",
        release=lambda: "r1",
    )
    monkeypatch.setattr(command, "load_sessions", lambda: TABLE)
    out, err = io.StringIO(), io.StringIO()
    code = command.main(["--date", DAY.isoformat()], settings=settings, out=out, err=err)  # type: ignore[arg-type]
    assert code == 2 and out.getvalue() == ""
    assert err.getvalue().startswith(f"the mirror's folder {blocked / 'mirror'} cannot be made: ")
