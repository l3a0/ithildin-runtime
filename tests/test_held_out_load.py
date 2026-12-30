"""The step that loads a held-out window, on made-up bars of 2010, over both stores.

Each test's docstring names the item of #171's `## Tests` it holds. No price of
the tracked window is read: tests/support/held_out.py draws every bar.
"""

from __future__ import annotations

import json
import subprocess
import threading
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from ithildinruntime.adapters import FolderBucket, FolderStore, PipeQueue
from ithildinruntime.core import (
    BlobStore,
    Conflict,
    Halt,
    InstrumentId,
    Mode,
    Plan,
    PlanDecision,
    Retry,
    Snapshot,
    Storage,
    StoreUnavailable,
    encode,
    load_strategies,
    result_key,
    run_part,
    sha256_of,
)
from ithildinruntime.data import DataStage
from ithildinruntime.data.held_out import load_held_out, parse_held_out
from ithildinruntime.data.mirror import MANIFEST
from ithildinruntime.runtime import held_out_load as step
from ithildinruntime.runtime.data_worker import DATA_ROW
from ithildinruntime.runtime.loop import ReceiveLoop, Table
from tests import test_splits_read as splits_read
from tests.support import held_out as made
from tests.support import lake as lakes
from tests.support import queues
from tests.support.held_out import DAYS, FIRST, GLD, LAST, LOOKBACK, USO, WINDOW, World
from tests.support.stores import StoreSpec
from tests.test_data_source import Clock, Counting, close, unlist
from tests.test_splits_read import lake as raw_lake  # noqa: F401


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return made.build(tmp_path_factory.mktemp("held-out") / "marketlake")


@pytest.fixture
def world(built: Path, tmp_path: Path, spec: StoreSpec) -> World:
    return World(tmp_path, made.copy(built, tmp_path / "the-lake"), spec.open())


@pytest.fixture
def folder(built: Path, tmp_path: Path) -> World:
    """The same over a folder alone, where the store is not what a test is about."""
    store = FolderStore(tmp_path / "store")
    return World(tmp_path, made.copy(built, tmp_path / "the-lake"), store)


class Wrapped:
    """A store whose creates of a load's record go through `create` instead."""

    def __init__(
        self, inner: BlobStore, create: Callable[[BlobStore, str, bytes, str], None]
    ) -> None:
        self._inner = inner
        self._create = create
        self.creates: list[str] = []

    def create(self, key: str, data: bytes, sha256: str) -> None:
        self.creates.append(key)
        self._create(self._inner, key, data, sha256)

    def get(self, key: str) -> bytes:
        return self._inner.get(key)

    def head(self, key: str):
        return self._inner.head(key)

    def list(self, prefix: str, after: str | None = None):
        return self._inner.list(prefix, after)


def day_after(day: date) -> date:
    return DAYS[DAYS.index(day) + 1]


def day_before(day: date) -> date:
    return DAYS[DAYS.index(day) - 1]


# A load, and its record


def test_a_load_stores_its_record_and_reads_each_decision_from_the_first_that_fits(
    world: World,
) -> None:
    loaded = world.load()
    record = loaded.stored.record
    assert loaded.stored.key == "ithildin-runtime/held-out/loads/000001.json"
    assert world.store.get(loaded.stored.key) == encode(record)
    assert loaded.stored.sha256 == sha256_of(encode(record))
    assert world.stored() == (loaded.stored,)
    (chan,) = load_strategies(world.checkout / "src/ithildinruntime/strategies", ["chan"])
    manifest = (world.lake / MANIFEST).read_bytes()
    entries = {json.loads(line)["partition"]: json.loads(line) for line in manifest.splitlines()}
    lines = [
        f"{leg}\t{day}\t{key}\t{entries[key]['sha256']}\n"
        for leg in ("GLD", "USO")
        for day in WINDOW
        for key in (lakes.partition_key(leg, day),)
    ]
    assert replace(record, id="") == step.LoadRecord(
        format=1,
        number=1,
        id="",
        instruments=(GLD, USO),
        first=FIRST,
        last=LAST,
        windows=("made-up",),
        main=world.github.head,
        manifest=sha256_of(manifest),
        sources={
            "GLD": (f"bar-import:sha256:{made.SHA['GLD']}",),
            "USO": (f"bar-import:sha256:{made.SHA['USO']}",),
        },
        bars=sha256_of("".join(lines).encode()),
        strategy="chan",
        config_hash=chan.config_hash,
        commit=made.git(world.checkout, "rev-parse", "HEAD"),
        by="made-up-person",
        test=made.WRITTEN,
        test_sha256=sha256_of(b"# A written test\n"),
        repeats=None,
        reason=None,
        run_clock=datetime(2026, 12, 26, 12, 0, tzinfo=UTC),
    )
    assert len(record.id) == 32
    assert world.prices_read == []

    assert loaded.first_decision == WINDOW[LOOKBACK - 1]
    for day in (loaded.first_decision, LAST):
        snapshot = loaded.snapshot(close(day))
        assert isinstance(snapshot, Snapshot)
        for name in (GLD, USO):
            bars = snapshot.bars[name]["1d"]
            assert len(bars) == LOOKBACK
            assert bars[-1].close == made.WALKS[name][day]
        assert loaded.read(close(day)).halts == ()
    read = {key.rpartition("date=")[2].removesuffix(".parquet") for key in world.prices_read}
    assert min(read) == FIRST.isoformat() and max(read) == LAST.isoformat()
    assert loaded.refused == ()
    assert (loaded.instruments, loaded.measured) == ((GLD, USO), False)


# The bytes of a record of format 1, written out rather than built.
FORMAT_1 = (
    b'{"bars":"%s","by":"made-up-person","commit":"%s","config_hash":"%s","first":"2010-04-01",'
    b'"format":1,"id":"%s","instruments":["GLD","USO"],"last":"2010-06-30","main":"%s",'
    b'"manifest":"%s","number":1,"reason":null,"repeats":null,'
    b'"run_clock":"2026-12-26T12:00:00.000000Z","sources":{"GLD":["bar-import:sha256:%s"],'
    b'"USO":["bar-import:sha256:%s"]},"strategy":"chan","test":"docs/written-test.md",'
    b'"test_sha256":"%s","windows":["made-up"]}'
) % (
    *(b"a" * 64, b"b" * 40, b"c" * 64, b"d" * 32, b"e" * 40),
    *(b"f" * 64, b"0" * 64, b"1" * 64, b"2" * 64),
)


def test_a_record_of_format_1_reads_back_as_it_was_stored(folder: World) -> None:
    """A stored record is never rewritten, so a field added to format 1 would stop its read."""
    _record(folder, 1, FORMAT_1)
    (stored,) = folder.stored()
    assert stored.record.by == "made-up-person" and encode(stored.record) == FORMAT_1


def _another_hash(lake: Path) -> None:
    """List one loaded partition under another SHA-256, as a corrected bar would be."""
    manifest = lake / MANIFEST
    key = f'"{lakes.partition_key("GLD", LAST)}"'
    lines = manifest.read_text().splitlines(keepends=True)
    (line,) = [line for line in lines if key in line]
    held = json.loads(line)
    changed = line.replace(held["sha256"], "0" * 64)
    manifest.write_text("".join(changed if other == line else other for other in lines))


def test_the_hash_over_the_bars_says_which_they_were(built: Path, tmp_path: Path) -> None:
    """The manifest's hash covers the whole lake, and the bars' hash the loaded ones alone."""

    def world(name: str, change: Callable[[Path], None]) -> step.LoadRecord:
        root = tmp_path / name
        root.mkdir()
        lake = made.copy(built, root / "the-lake")
        change(lake)
        return World(root, lake, FolderStore(root / "store")).load().stored.record

    whole = world("whole", lambda lake: None)
    outside = world(
        "outside", lambda lake: unlist(lake, lakes.partition_key("GLD", day_after(LAST)))
    )
    assert outside.manifest != whole.manifest and outside.bars == whole.bars
    inside = world("inside", _another_hash)
    assert inside.bars != whole.bars


# 1 and 2. Nothing is handed over before the store says it holds the record.


def test_1_no_row_is_handed_over_until_the_store_answers(folder: World) -> None:
    """Item 1: the run waits for as long as the store holds its answer back."""
    asked, answer = threading.Event(), threading.Event()

    def held_back(inner: BlobStore, key: str, data: bytes, sha256: str) -> None:
        inner.create(key, data, sha256)
        asked.set()
        assert answer.wait(30)

    given: list[step.Loaded] = []
    store = Wrapped(folder.store, held_back)
    thread = threading.Thread(target=lambda: given.append(folder.load(store=store)))
    thread.start()
    try:
        assert asked.wait(30)
        thread.join(0.3)
        assert thread.is_alive() and given == [] and folder.prices_read == []
    finally:
        answer.set()
        thread.join(30)
    assert len(given) == 1
    given[0].read(close(LAST))
    assert folder.prices_read


def test_2_a_failed_write_raises_and_hands_nothing_over(world: World) -> None:
    """Item 2: no answer, and no record at the number, is an error and never an empty result."""

    def refused(inner: BlobStore, key: str, data: bytes, sha256: str) -> None:
        raise StoreUnavailable(key, "403 AccessDenied")

    store = Wrapped(world.store, refused)
    with pytest.raises(Halt, match="gave no answer.*403 AccessDenied.*nothing was handed over"):
        world.load(store=store)
    assert len(store.creates) == 1
    assert world.keys() == [] and world.prices_read == []


def test_2_a_failed_write_beside_another_loads_record_is_not_taken_for_its_own(
    world: World,
) -> None:
    """Item 2: the number read back holds a record, and it is another run's."""

    def lost_to_another(inner: BlobStore, key: str, data: bytes, sha256: str) -> None:
        world.load(strategy="other")
        raise StoreUnavailable(key, "no answer")

    with pytest.raises(Halt, match="nothing was handed over"):
        world.load(store=Wrapped(world.store, lost_to_another))
    assert [s.record.strategy for s in world.stored()] == ["other"]


def test_2_a_write_that_landed_with_its_answer_lost_is_found_and_used(world: World) -> None:
    """Item 2: it makes no second record."""

    def answer_lost(inner: BlobStore, key: str, data: bytes, sha256: str) -> None:
        inner.create(key, data, sha256)
        raise StoreUnavailable(key, "no answer")

    store = Wrapped(world.store, answer_lost)
    loaded = world.load(store=store)
    assert len(store.creates) == 1
    assert world.stored() == (loaded.stored,)
    assert loaded.read(close(LAST)).halts == ()


def test_2_a_write_that_lost_its_answer_and_cannot_be_read_back_hands_nothing_over(
    folder: World,
) -> None:
    """Item 2: a store that then stops answering says nothing of whether the write landed."""

    class Down(Wrapped):
        def get(self, key: str) -> bytes:
            if self.creates:
                raise StoreUnavailable(key, "no answer")
            return super().get(key)

    def answer_lost(inner: BlobStore, key: str, data: bytes, sha256: str) -> None:
        inner.create(key, data, sha256)
        raise StoreUnavailable(key, "no answer")

    with pytest.raises(Halt, match="It may still land there"):
        folder.load(store=Down(folder.store, answer_lost))
    assert folder.prices_read == []


def test_2_a_create_answered_409_is_tried_again(world: World) -> None:
    """Item 2: S3 answers so where two writes raced and this one did not land."""
    answers = [Conflict("k", "409 ConditionalRequestConflict")] * 2

    def raced(inner: BlobStore, key: str, data: bytes, sha256: str) -> None:
        if answers:
            raise answers.pop()
        inner.create(key, data, sha256)

    store = Wrapped(world.store, raced)
    loaded = world.load(store=store)
    assert len(store.creates) == 3 and loaded.stored.record.number == 1
    assert world.stored() == (loaded.stored,)


def test_2_a_store_that_always_answers_409_is_given_up_on(folder: World) -> None:
    def raced(inner: BlobStore, key: str, data: bytes, sha256: str) -> None:
        raise Conflict(key, "409 ConditionalRequestConflict")

    with pytest.raises(Halt, match="found no free number"):
        folder.load(store=Wrapped(folder.store, raced))


# 3 and 4. The record stays, and the numbers give the order.


def test_3_a_run_that_fails_leaves_its_record_and_a_repeat_writes_a_second(world: World) -> None:
    """Item 3: a failure after the hand-over still counts, and a repeat rewrites nothing."""
    first = world.load()
    before = world.store.get(first.stored.key)
    with pytest.raises(Halt):
        first.read(close(day_after(LAST)))
    del first
    with pytest.raises(Halt, match="load 1 is of the same strategy and written test"):
        world.load()
    second = world.load(repeats=1, reason="the first run crashed")
    assert (second.stored.record.repeats, second.stored.record.reason) == (
        1,
        "the first run crashed",
    )
    assert [s.record.number for s in world.stored()] == [1, 2]
    assert world.store.get(step.load_key(1)) == before
    assert "- load 1 by chan" in str(second.label)


def test_3_a_lake_that_changes_between_the_record_and_the_prices_leaves_the_record(
    folder: World,
) -> None:
    """Item 3: a crash after the record and before the hand-over leaves it readable."""

    def then_changed(inner: BlobStore, key: str, data: bytes, sha256: str) -> None:
        inner.create(key, data, sha256)
        with (folder.lake / MANIFEST).open("a") as manifest:
            manifest.write("\n")

    with pytest.raises(Halt, match="changed since the load was recorded"):
        folder.load(store=Wrapped(folder.store, then_changed))
    assert folder.prices_read == []
    assert [s.record.number for s in folder.stored()] == [1]


def test_3_a_repeat_names_a_load_of_the_same_run(folder: World) -> None:
    folder.load(strategy="other")
    with pytest.raises(Halt, match="no load 1 of the same strategy"):
        folder.load(repeats=1, reason="a fault")
    for repeats, reason in ((1, None), (None, "a fault"), (1, " ")):
        with pytest.raises(Halt, match="both the earlier one and why"):
            folder.load(repeats=repeats, reason=reason)
    # Another written test is another run.
    folder.load()
    folder.load(test=made.OTHER_WRITTEN)
    assert [s.record.repeats for s in folder.stored()] == [None] * 3


def test_3_a_repeat_names_the_newest_load_even_as_another_lands_first(folder: World) -> None:
    """An older load says nothing of whether the newest one left a result."""
    folder.load()
    folder.load(strategy="other")
    # Another strategy's load is no load of this test, however new it is.
    folder.load(repeats=1, reason="a fault")
    with pytest.raises(Halt, match="load 3 is the newest"):
        folder.load(repeats=1, reason="a fault")
    raced: list[step.Loaded] = []

    def another_first(inner: BlobStore, key: str, data: bytes, sha256: str) -> None:
        if not raced:
            raced.append(folder.load(repeats=3, reason="a fault"))
        inner.create(key, data, sha256)

    with pytest.raises(Halt, match="load 4 is the newest"):
        folder.load(repeats=3, reason="a fault", store=Wrapped(folder.store, another_first))
    assert [s.record.repeats for s in folder.stored()] == [None, None, 1, 3]


@pytest.mark.parametrize("changed", ["the written test", "its name", "the configuration"])
def test_3_a_repeat_after_a_mend_names_the_earlier_load(folder: World, changed: str) -> None:
    """A mend adds a line to the written test, which must not make the repeat look like a first."""
    given: dict[str, str] = {}
    folder.load()
    if changed == "the written test":
        folder.write(made.WRITTEN, "# A written test\n\n2027-01-05: the code was mended.\n")
    elif changed == "its name":
        folder.write("docs/renamed.md", (folder.checkout / made.WRITTEN).read_text())
        given["test"] = "docs/renamed.md"
    else:
        folder.write("src/ithildinruntime/strategies/chan.toml", made.STRATEGY, spike=12)
    folder.merge()
    with pytest.raises(Halt, match="load 1 is of the same strategy and written test"):
        folder.load(**given)
    folder.load(repeats=1, reason="the code was mended", **given)
    assert [s.record.repeats for s in folder.stored()] == [None, 1]


def test_4_two_loads_that_both_list_first_each_get_a_number(world: World) -> None:
    """Item 4: only the one that lands second names the other."""
    raced: list[step.Loaded] = []

    def another_first(inner: BlobStore, key: str, data: bytes, sha256: str) -> None:
        if not raced:
            raced.append(world.load(strategy="other"))
        inner.create(key, data, sha256)

    store = Wrapped(world.store, another_first)
    second = world.load(store=store)
    (first,) = raced
    assert store.creates == [step.load_key(1), step.load_key(2)]
    assert (first.stored.record.number, second.stored.record.number) == (1, 2)
    assert not first.label.in_sample
    assert second.label.loads == (first.stored,)
    assert world.stored() == (first.stored, second.stored)


def test_4_two_identical_loads_that_race_do_not_both_pass(folder: World) -> None:
    """The one that lands second finds it repeats the first, and says nothing of it."""
    raced: list[step.Loaded] = []

    def itself_first(inner: BlobStore, key: str, data: bytes, sha256: str) -> None:
        if not raced:
            raced.append(folder.load())
        inner.create(key, data, sha256)

    with pytest.raises(Halt, match="load 1 is of the same strategy"):
        folder.load(store=Wrapped(folder.store, itself_first))
    assert len(folder.stored()) == 1


def test_4_the_order_holds_past_nine_records(world: World) -> None:
    """Item 4: both stores list keys as text, which a bare number would put out of order."""
    first = world.load()
    for n in range(2, 12):
        record = replace(first.stored.record, number=n, id=str(n))
        data = encode(record)
        world.store.create(step.load_key(n), data, sha256_of(data))
    assert [s.record.number for s in world.stored()] == list(range(1, 12))
    assert world.load(strategy="other").stored.record.number == 12


# 5, 6 and 7. The label


def test_5_a_second_strategy_on_an_overlapping_span_is_in_sample(world: World) -> None:
    """Item 5: whoever made the first load, one shared instrument and session are enough."""
    middle = WINDOW[30]
    first = world.load(FIRST, middle, (GLD,), by="somebody-else")
    assert not first.label.in_sample
    assert str(first.label).startswith("no earlier read is recorded\n")

    second = world.load(middle, LAST, (GLD, USO), strategy="other")
    assert second.label.loads == (first.stored,)
    said = str(second.label)
    assert said.startswith("in-sample\n- load 1 by chan, of GLD from ")
    for label in (str(first.label), said):
        assert "A read that is neither stored nor listed is unknown." in label
        assert "A count of loads is not a count of runs" in label
        assert "out-of-sample" not in label


@pytest.mark.parametrize(
    ("first", "last", "instruments"),
    [(WINDOW[31], LAST, (GLD,)), (FIRST, WINDOW[30], (USO,))],
    ids=["the spans only touch", "no shared instrument"],
)
def test_5_what_does_not_overlap_is_not_named(
    folder: World, first: date, last: date, instruments: tuple[InstrumentId, ...]
) -> None:
    """Item 5: a span that starts the session after the other ends, or shares no fund."""
    folder.load(FIRST, WINDOW[30], (GLD,))
    assert not folder.load(first, last, instruments, strategy="other").label.in_sample


@pytest.mark.parametrize(
    ("first", "last", "named"),
    [
        (LAST, date(2010, 12, 1), True),
        (date(2009, 1, 2), FIRST, True),
        ("unknown", FIRST, True),
        (LAST, "unknown", True),
        ("unknown", "unknown", True),
        (date(2010, 7, 1), "unknown", False),
        ("unknown", date(2010, 3, 31), False),
    ],
)
def test_6_a_listed_read_alone_makes_a_label_in_sample(
    folder: World, first: object, last: object, named: bool
) -> None:
    """Item 6: an unknown bound counts as overlapping."""
    folder.listing(
        made.window(),
        made.read(first, last, settings=("chan.data.lookback", "other.data.lookback")),
    )
    label = folder.load().label
    assert label.in_sample is named and label.loads == ()
    assert label.settings == (("chan.data.lookback",) if named else ())
    assert ("chan.data.lookback was chosen or checked on" in str(label)) is named
    assert "other.data.lookback" not in str(label)


def test_7_a_date_only_a_superseded_window_covers_is_still_recorded(folder: World) -> None:
    """Item 7: the earlier entry reads back unchanged, and holds what it held."""
    middle = WINDOW[30]
    narrowed = made.window("narrowed", FIRST, middle, supersedes="made-up")
    before = parse_held_out(folder.list_bytes()).windows[0]
    folder.listing(made.window(), narrowed)
    listed = parse_held_out(folder.list_bytes())
    assert listed.windows[0] == before and listed.superseded() == {"made-up"}

    late = folder.load(WINDOW[31], LAST)
    assert late.stored.record.windows == ("made-up",)
    both = folder.load(strategy="other")
    assert both.stored.record.windows == ("made-up", "narrowed")
    assert both.label.loads == (late.stored,)


# 8. What is handed over reads nothing past the record.


def refused_reads(loaded: step.Loaded) -> list[Callable[[datetime], object]]:
    return [loaded.read, loaded.snapshot]


def test_8_a_read_past_the_record_raises_by_each_public_read(folder: World) -> None:
    """Item 8: a session either side, or a lookback that starts before the span."""
    first, last = WINDOW[10], WINDOW[30]
    loaded = folder.load(first, last)
    assert loaded.first_decision == WINDOW[14]
    outside = [close(day_before(first)), close(WINDOW[13]), close(WINDOW[31])]
    for read in refused_reads(loaded):
        for at in outside:
            with pytest.raises(Halt, match="outside the recorded span"):
                read(at)
        # A decision inside its session would read quotes, which the record does not name.
        with pytest.raises(Halt, match="inside its session"):
            read(close(WINDOW[20]) - timedelta(minutes=20))
        opened = made.made.TABLE.session(WINDOW[20]).open
        for inside in (opened, opened + timedelta(microseconds=1)):
            with pytest.raises(Halt, match="inside its session"):
                read(inside)
        with pytest.raises(ValueError, match="UTC"):
            read(close(WINDOW[20]).replace(tzinfo=None))
    assert folder.prices_read == []
    assert len(loaded.refused) == 2 * (len(outside) + 4)
    assert loaded.refused[0][0] == outside[0] and "outside" in loaded.refused[0][1]
    assert loaded.read(opened - timedelta(microseconds=1)).halts == ()
    # Each decision between them is read, and none of its bars is from outside.
    for day in WINDOW[14:31]:
        assert loaded.read(close(day)).halts == ()
    days = {key.rpartition("date=")[2].removesuffix(".parquet") for key in folder.prices_read}
    assert days == {day.isoformat() for day in WINDOW[10:31]}


def test_8_another_instrument_is_never_read(folder: World) -> None:
    """Item 8: a load of one of the strategy's instruments gives that one alone."""
    loaded = folder.load(instruments=(USO,))
    assert loaded.instruments == (USO,)
    assert set(loaded.snapshot(close(LAST)).bars) == {USO}
    assert all("ticker=USO/" in key for key in folder.prices_read)
    public = {name for name in dir(loaded) if not name.startswith("_")}
    assert public == {
        *("first_decision", "instruments", "label", "measured"),
        *("read", "refused", "snapshot", "stored"),
    }


def test_8_a_changed_manifest_refuses_every_later_read(folder: World) -> None:
    """Item 8: no price leaves under a manifest the record does not name."""
    loaded = folder.load()
    loaded.read(close(WINDOW[20]))
    with (folder.lake / MANIFEST).open("a") as manifest:
        manifest.write("\n")
    before = len(folder.prices_read)
    for read in refused_reads(loaded):
        with pytest.raises(Halt, match="changed since the load was recorded"):
            read(close(WINDOW[40]))
    assert len(folder.prices_read) == before
    assert [at for at, _ in loaded.refused] == [close(WINDOW[40])] * 2


def test_8_a_decision_on_raw_bars_opens_no_sealed_day(
    raw_lake: Path,  # noqa: F811
    folder: World,
    tmp_path: Path,
) -> None:
    """Data checks a raw pair no covered row holds against a sealed day's quotes.

    It keeps a failed read there as a fault, so the read would otherwise return.
    """
    counting = Counting(FolderBucket(raw_lake))
    pinned = step._Pinned(counting, sha256_of((raw_lake / MANIFEST).read_bytes()))
    raw = splits_read.source(raw_lake, tmp_path / "raw", bucket=pinned)
    days = list(splits_read.WINDOW)
    given = folder.load()
    loaded = step.Loaded(raw, pinned, given.stored, given.label, days, len(days))
    at = close(days[-1])
    with pytest.raises(Halt, match="would read quotes/ticker=.*names no quotes"):
        loaded.read(at)
    assert [when for when, _ in loaded.refused] == [at]
    assert [key for key in counting.reads if key.startswith("quotes/")] == []


def test_8_a_read_the_loop_swallowed_still_shows(folder: World, tmp_path: Path) -> None:
    """Item 8: the loop stores a refused read as one halted decision, and goes on."""
    loaded = folder.load(WINDOW[0], WINDOW[20])
    inside, outside = close(WINDOW[20]), close(WINDOW[21])
    strategies = load_strategies(folder.checkout / "src/ithildinruntime/strategies", ["chan"])
    table = Table(stages=(DATA_ROW,), strategies=strategies)
    results = FolderStore(tmp_path / "results")
    alarms = queues.Alarms()
    storage = Storage(
        results,
        timer=queues.SystemTimer(),
        pause=lambda s: None,
        retry=Retry(timedelta(seconds=1), 0.1, 0.1),
        alerts=alarms,
        owner_step="none",
    )
    names = tuple(s.name for s in strategies)
    run = run_part(Mode.BACKTEST, WINDOW[0], WINDOW[20])
    plan = Plan(
        2,
        "ci",
        run,
        Mode.BACKTEST,
        "r1",
        tuple(PlanDecision(at, names) for at in (inside, outside)),
        (),
    )
    stage = DataStage(
        loaded,  # type: ignore[arg-type]
        storage,
        Clock(),
        deployment="ci",
        run=run,
        release="r1",
        config_hashes=table.hashes_for("data"),
    )
    loop = ReceiveLoop(
        worker="data-1",
        component="data",
        table=table,
        plan=plan,
        queue=PipeQueue(tmp_path / "pipes", "data", wait_seconds=0.2),
        storage=storage,
        bucket="folder",
        handlers={"data": stage},
        alerts=alarms,
        timer=queues.SystemTimer(),
        beat=lambda: None,
        tick=0.05,
        stop_timeout=5.0,
    )
    keys = [result_key("ci", run, at, "data") for at in (inside, outside)]
    running = queues.start({"data": loop})
    try:
        assert running.wait_for(lambda: all((tmp_path / "results" / k).exists() for k in keys))
    finally:
        running.stop()
    read = [storage.read_result(key, at) for key, at in zip(keys, (inside, outside), strict=True)]
    assert read[0] is not None and read[1] is not None
    halts = [result.halt for result in read]
    assert halts[0] is None
    assert halts[1] is not None and "outside the recorded span" in halts[1].reason
    assert loaded.refused and {at for at, _ in loaded.refused} == {outside}


# 9. Each refusal comes before a price is read.


def _dirty(world: World) -> None:
    world.write(made.WRITTEN, "# Changed\n")


def _untracked(world: World) -> None:
    world.write("src/ithildinruntime/new.py", "")


def _unpushed(world: World) -> None:
    made.git(world.checkout, "commit", "--quiet", "--allow-empty", "--message", "local")


def _other_list(world: World) -> None:
    held = made.window() + made.read()
    world.write(made.LIST_PATH, held)
    made.git(world.checkout, "commit", "--quiet", "--all", "--message", "a branch")
    world.github.commits.add(made.git(world.checkout, "rev-parse", "HEAD"))


def _other_test(world: World) -> None:
    world.github.files[made.WRITTEN] = b"# Another\n"


def _no_test(world: World) -> None:
    del world.github.files[made.WRITTEN]


def _moved_main(world: World) -> None:
    """`main` gains a read after the checkout's last fetch, which only GitHub knows."""
    world.github.head = "1" * 40
    world.github.files[made.LIST_PATH] += made.read().encode()


def _no_answer(world: World) -> None:
    world.github.down = Halt("GitHub did not answer through gh")


def _no_git(world: World) -> None:
    (world.checkout / ".git").rename(world.root / "gone")


def _empty_store(world: World) -> None:
    world.store = FolderStore(world.root / "another-store")


def _wrong_store(world: World) -> None:
    world.store = FolderStore(world.root / "another-store")
    world.store.create(world.answer, b"other", sha256_of(b"other"))


def _listed_and_missing(world: World) -> None:
    stored = world.load(strategy="other").stored
    world.listing(made.window(), made.listed_load(stored))
    (world.root / "store" / stored.key).unlink()


def _listed_and_rewritten(world: World) -> None:
    stored = world.load(strategy="other").stored
    world.listing(made.window(), made.listed_load(stored))
    held = world.root / "store" / stored.key
    held.chmod(0o644)
    held.write_bytes(encode(replace(stored.record, by="somebody-else")))


def _record(world: World, number: int, data: bytes) -> None:
    world.store.create(step.load_key(number), data, sha256_of(data))


def _gap(world: World) -> None:
    record = world.load(strategy="other").stored.record
    _record(world, 3, encode(replace(record, number=3)))


def _first_missing(world: World) -> None:
    record = world.load(strategy="other").stored.record
    _record(world, 2, encode(replace(record, number=2)))
    (world.root / "store" / step.load_key(1)).unlink()


def _not_json(world: World) -> None:
    _record(world, 1, b"not json")


def _unknown_format(world: World) -> None:
    record = json.loads(encode(world.load(strategy="other").stored.record))
    _record(world, 2, json.dumps({**record, "format": 2, "number": 2}).encode())


def _short_record(world: World) -> None:
    record = json.loads(encode(world.load(strategy="other").stored.record))
    del record["by"]
    _record(world, 2, json.dumps({**record, "number": 2}).encode())


def _misnumbered(world: World) -> None:
    record = world.load(strategy="other").stored.record
    _record(world, 2, encode(record))


def _too_long(world: World) -> None:
    record = world.load(strategy="other").stored.record
    _record(world, 2, encode(replace(record, number=2, repeats=1, reason="a" * 65_536)))


def _no_source(world: World) -> None:
    manifest = world.lake / MANIFEST
    key = f'"{lakes.partition_key("USO", WINDOW[20])}"'
    lines = manifest.read_text().splitlines(keepends=True)
    (line,) = [line for line in lines if key in line]
    entry = json.loads(line)
    del entry["source"]
    manifest.write_text("".join(json.dumps(entry) + "\n" if o == line else o for o in lines))


def _identical(world: World) -> None:
    world.load()


def _lacks_a_session(world: World) -> None:
    unlist(world.lake, lakes.partition_key("USO", WINDOW[20]))


def _lacks_a_file(world: World) -> None:
    (world.lake / lakes.partition_key("USO", WINDOW[20])).unlink()


def _other_source(world: World) -> None:
    world.listing(made.window(sha={**made.SHA, "USO": "0" * 64}))


def _no_lake(world: World) -> None:
    (world.lake / MANIFEST).unlink()


REFUSALS = [
    (_dirty, "holds uncommitted changes"),
    (_untracked, "holds uncommitted changes"),
    (_unpushed, "GitHub does not hold the commit that would run"),
    (_other_list, "held_out.toml differs from the one GitHub's main holds"),
    (_other_test, "written-test.md differs from the one GitHub's main holds"),
    (_no_test, "written-test.md differs from the one GitHub's main holds"),
    (_moved_main, "held_out.toml differs from the one GitHub's main holds"),
    (_no_answer, "GitHub did not answer"),
    (_no_git, "git status refused"),
    (_empty_store, "not the place the records of loads are kept"),
    (_wrong_store, "holds other bytes at"),
    (_listed_and_missing, "names load 1, and the store holds no such record"),
    (_listed_and_rewritten, "000001.json holds other bytes than the list names"),
    (_gap, "000003.json where .*000002.json should be"),
    (_first_missing, "000002.json where .*000001.json should be"),
    (_not_json, "is no record of a load"),
    (_unknown_format, "is of format 2, and this checkout reads 1 alone"),
    (_short_record, "is no record of a load"),
    (_misnumbered, "holds the record of load 1"),
    (_too_long, "000002.json is no record of a load: it holds 6"),
    (_identical, "names that load and why it is loaded again"),
    (_lacks_a_session, "manifest lists no bars/ticker=USO"),
    (_lacks_a_file, "the lake does not hold it"),
    (_no_source, "source"),
    (_other_source, "was written against bar-import:sha256:0000"),
    (_no_lake, MANIFEST),
]


@pytest.mark.parametrize(("change", "why"), REFUSALS, ids=[c.__name__[1:] for c, _ in REFUSALS])
def test_9_each_refusal_comes_before_any_price_and_any_record(
    folder: World, change: Callable[[World], None], why: str
) -> None:
    """Item 9."""
    change(folder)
    before = folder.keys()
    with pytest.raises(Halt, match=why):
        folder.load()
    assert folder.prices_read == [] and folder.keys() == before


@pytest.mark.parametrize(
    ("asked", "why"),
    [
        (dict(first=DAYS[0], last=day_before(FIRST)), "no window on the list overlaps"),
        (dict(first=day_after(LAST), last=DAYS[-1]), "no window on the list overlaps"),
        (dict(first=LAST, last=FIRST), "before"),
        (dict(first=FIRST, last=date(2010, 5, 1)), "no session"),
        (dict(first=FIRST, last=WINDOW[LOOKBACK - 2]), "no decision fits it"),
        (dict(instruments=()), "names its instruments"),
        (dict(instruments=(GLD, GLD)), "names its instruments"),
        (dict(instruments=(GLD, InstrumentId("SPY"))), "chan does not trade SPY"),
        (dict(strategy="nobody"), "nobody"),
        # A disk that ignores case, as a Mac's does, would open chan's file for it.
        (dict(strategy="CHAN"), "no strategy 'CHAN' is tracked"),
        (dict(test="docs/nothing.md"), "docs/nothing.md cannot be read"),
        (dict(test="../outside.md"), "not a file of the repository"),
        (dict(by=" "), "names who runs it"),
        (dict(by="A Person <a@example.com>"), "names who runs it"),
        (dict(by="somebody\n"), "names who runs it"),
        (dict(by="a" * 40), "names who runs it"),
        (dict(repeats=1, reason="a fault\n- load 2"), "one line of at most 500"),
        (dict(repeats=1, reason="a" * 501), "one line of at most 500"),
    ],
)
def test_9_a_span_or_a_name_that_is_wrong_is_refused(
    folder: World, asked: dict[str, object], why: str
) -> None:
    """Item 9: a span that overlaps no window, and what else a caller can get wrong."""
    with pytest.raises((Halt, ValueError), match=why):
        folder.load(**asked)  # type: ignore[arg-type]
    assert folder.prices_read == [] and folder.keys() == []


@pytest.mark.parametrize(
    ("changed", "why"),
    [
        (dict(instruments=()), "each once"),
        (dict(instruments=(GLD, GLD)), "each once"),
        (dict(instruments=(InstrumentId("gld"),)), "holds no 'gld'"),
        (dict(first=LAST, last=FIRST), "ends before it starts"),
        (dict(repeats=-7, reason="x"), "repeats a load that is not an earlier one"),
        (dict(repeats=2, reason="x"), "repeats a load that is not an earlier one"),
        (dict(by="x\n- load 2 by chan"), "cannot be printed"),
        (dict(windows=("a\x1b[2J",)), "cannot be printed"),
    ],
)
def test_9_a_record_no_load_could_make_is_refused(
    folder: World, changed: dict[str, object], why: str
) -> None:
    """Another writer's record that matches no span would make a spent window read as unread."""
    record = folder.load(strategy="other").stored.record
    _record(folder, 2, encode(replace(record, number=2, **changed)))  # type: ignore[arg-type]
    with pytest.raises(Halt, match=f"000002.json is no record of a load: .*{why}"):
        folder.stored()


def test_the_newest_window_over_a_session_names_the_file_its_bars_come_from(
    folder: World,
) -> None:
    """A window written again on a corrected file takes that file's bars, and not the old one's."""
    old = {ticker: "0" * 64 for ticker in made.SHA}
    folder.listing(made.window(sha=old), made.window("again", supersedes="made-up"))
    assert folder.load().stored.record.windows == ("made-up", "again")
    folder.listing(made.window(), made.window("again", supersedes="made-up", sha=old))
    with pytest.raises(Halt, match="was written against bar-import:sha256:0000"):
        folder.load(strategy="other")


def test_the_newest_saved_answer_is_the_one_that_proves_the_place(folder: World) -> None:
    folder.answered(sha256_of(made.ANSWER), sha256_of(b"newer"))
    with pytest.raises(Halt, match="not the place the records of loads are kept"):
        folder.load()


def test_a_span_that_starts_before_the_window_is_loaded_with_a_record(folder: World) -> None:
    """The span need not be the window, and a session no window covers may be of any source."""
    outside = f'"{lakes.partition_key("GLD", day_before(FIRST))}"'
    manifest = folder.lake / MANIFEST
    lines = manifest.read_text().splitlines(keepends=True)
    changed = [
        line.replace(made.SHA["GLD"], "1" * 64) if outside in line else line for line in lines
    ]
    assert changed != lines
    manifest.write_text("".join(changed))
    record = folder.load(day_before(FIRST), LAST).stored.record
    assert record.first == day_before(FIRST) and len(record.sources["GLD"]) == 2


def test_a_load_whose_record_would_not_read_back_stores_none(folder: World) -> None:
    """Such a record would refuse every later load, and nobody could correct it."""
    name = "docs/a\u00a0test.md"
    folder.write(name, "# A written test\n")
    made.git(folder.checkout, "config", "core.quotePath", "false")
    folder.merge()
    with pytest.raises(Halt, match="so none was stored: .*cannot be printed"):
        folder.load(test=name)
    assert folder.keys() == [] and folder.prices_read == []


def test_the_longest_login_and_reason_are_taken(world: World) -> None:
    world.load()
    record = world.load(by="a_b-" + "c" * 35, repeats=1, reason="r" * 500).stored.record
    assert (len(record.by), len(record.reason or "")) == (39, 500)


def test_the_order_instruments_are_named_in_moves_no_hash(world: World) -> None:
    first = world.load(instruments=(USO, GLD)).stored.record
    again = world.load(instruments=(GLD, USO), repeats=1, reason="made up").stored.record
    assert first.bars == again.bars


def test_a_file_an_earlier_read_was_refused_does_not_refuse_the_next(folder: World) -> None:
    loaded = folder.load()
    loaded._pinned.asked.append("quotes/earlier.parquet")
    assert loaded.read(close(WINDOW[20])).halts == ()


def test_a_folder_that_already_holds_files_is_refused(folder: World, tmp_path: Path) -> None:
    """A sealed day copied there earlier would be read with nothing asked of the lake."""
    (tmp_path / "used" / "quotes").mkdir(parents=True)
    with pytest.raises(Halt, match="copies files into is not empty"):
        folder.load(mirror=tmp_path / "used")
    assert folder.keys() == []


def test_the_steps_own_clock_and_github_are_asked_where_a_run_passes_none(
    folder: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = datetime.now(UTC)
    record = folder.load(wall=None, timer=queues.SystemTimer()).stored.record
    assert before <= record.run_clock <= datetime.now(UTC)
    asked: list[bool] = []

    class Silent(step.GhMain):
        def __init__(self) -> None:
            def no_gh(*argv: object, **options: object) -> subprocess.CompletedProcess:
                asked.append(True)
                raise FileNotFoundError

            super().__init__(run=no_gh)

    monkeypatch.setattr(step, "GhMain", Silent)
    with pytest.raises(Halt, match="gh"):
        folder.load(github=None, strategy="other")
    assert asked and len(folder.keys()) == 1


# What the step asks GitHub


class Gh:
    """`gh`'s answers, by the end of the path asked for."""

    def __init__(self, code: int, said: str) -> None:
        self.code, self.said = code, said
        self.asked: list[list[str]] = []

    def __call__(self, argv: list[str], **options: object) -> subprocess.CompletedProcess:
        self.asked.append(argv)
        return subprocess.CompletedProcess(argv, self.code, self.said, "")


SHA = "a" * 40


def test_gh_gives_the_head_of_main_as_github_holds_it() -> None:
    gh = Gh(0, json.dumps({"object": {"sha": SHA}}))
    assert step.GhMain("o/r", gh).main_head() == SHA
    assert gh.asked[0][-1] == "repos/o/r/git/ref/heads/main"
    for said in ({}, {"object": None}, {"object": {"sha": "short"}}):
        with pytest.raises(Halt):
            step.GhMain("o/r", Gh(0, json.dumps(said))).main_head()


def test_gh_tells_an_absent_commit_or_file_from_no_answer() -> None:
    absent = {"holds": "422", "file": "404"}
    held = Gh(0, json.dumps({"sha": SHA}))
    assert step.GhMain("o/r", held).holds(SHA)
    assert held.asked[0][-1] == f"repos/o/r/commits/{SHA}"
    assert held.asked[0][:4] == ["gh", "api", "--hostname", "github.com"]
    assert not step.GhMain("o/r", held).holds("b" * 40)
    assert not step.GhMain("o/r", Gh(1, json.dumps({"status": absent["holds"]}))).holds(SHA)
    content = {"encoding": "base64", "content": "aGVs\nbG8=\n"}
    file = Gh(0, json.dumps(content))
    assert step.GhMain("o/r", file).file("docs/a b.md", SHA) == b"hello"
    assert file.asked[0][-1] == f"repos/o/r/contents/docs/a%20b.md?ref={SHA}"
    assert step.GhMain("o/r", Gh(1, json.dumps({"status": absent["file"]}))).file("x", SHA) is None
    for other in ({"encoding": "none", "content": ""}, {"encoding": "base64", "content": "a"}):
        with pytest.raises(Halt, match="a form the step does not read"):
            step.GhMain("o/r", Gh(0, json.dumps(other))).file("x", SHA)

    def no_gh(*argv: object, **options: object) -> subprocess.CompletedProcess:
        raise FileNotFoundError

    for failed in (Gh(1, json.dumps({"status": "401"})), Gh(1, ""), Gh(0, "[]"), no_gh):
        with pytest.raises(Halt):
            step.GhMain("o/r", failed).file("x", SHA)
        with pytest.raises(Halt):
            step.GhMain("o/r", failed).holds(SHA)
        with pytest.raises(Halt):
            step.GhMain("o/r", failed).main_head()


def test_gh_names_the_newest_commit_of_main_that_changed_a_file() -> None:
    changed = Gh(0, json.dumps([{"sha": SHA}]))
    assert step.GhMain("o/r", changed).last_change("docs/a b.md") == SHA
    asked = "repos/o/r/commits?path=docs%2Fa%20b.md&sha=main&per_page=1"
    assert changed.asked[0][-1] == asked
    assert step.GhMain("o/r", Gh(0, "[]")).last_change("x") is None
    for said in ([{}], [{"sha": "short"}], ["x"], {"sha": SHA}):
        with pytest.raises(Halt, match="named no commit"):
            step.GhMain("o/r", Gh(0, json.dumps(said))).last_change("x")
    with pytest.raises(Halt):
        step.GhMain("o/r", Gh(1, json.dumps({"status": "401"}))).last_change("x")


# The tracked list, against the checkout the step reads


def test_the_step_reads_the_files_this_checkout_tracks() -> None:
    assert (step.CHECKOUT / made.LIST_PATH).exists()
    assert (step.CHECKOUT / made.ANSWERS_PATH).exists()
    assert parse_held_out((step.CHECKOUT / made.LIST_PATH).read_bytes()) == load_held_out()
