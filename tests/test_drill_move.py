"""#489: the move flag a drill plants in shadow's data, through the run's move drill blob.

Shadow's data worker reads `runs/<deployment>/<run>/drills/move.json` at each
decision. At the decision the blob names, it judges one instrument's quote
midpoint by the move rule at the blob's multiple, and the flag that rule finds
joins the stored snapshot with a note naming the blob, so monitoring pages it as
a drill. These tests run the drill's steps over a folder store first: the blob,
the shadow reader, the stored snapshot holding the flag with every price
unchanged, and monitoring's page carrying the note.
"""

from __future__ import annotations

import ast
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.adapters import FolderStore
from ithildinruntime.core import (
    DAILY,
    Bar,
    BlobRef,
    Halt,
    InstrumentId,
    Mode,
    MoveDrill,
    Quote,
    Retry,
    Snapshot,
    SpikeFlag,
    Storage,
    attempt_key,
    decode_output,
    drill_move_key,
    output_key,
    parse_strategy,
    read_move_drill,
    sha256_of,
)
from ithildinruntime.data import DataStage, LakeSource
from ithildinruntime.data.source import Reading
from ithildinruntime.data.spikes import MOVE, quote_flags
from ithildinruntime.runtime.data_worker import DATA_ROW, ShadowMoveDrill, data_handler
from ithildinruntime.runtime.loop import Item, Table
from tests.core_samples import sample
from tests.test_storage_contract import Alarms

GLD, USO = InstrumentId("GLD"), InstrumentId("USO")
DEPLOYMENT, RUN = "shadow", "2026-12-03"
KEY = drill_move_key(DEPLOYMENT, RUN)
# The real lake's fixture day, 2012-04-10, which `tests/support/segments.py` makes up.
LAKE_DEPLOYMENT, LAKE_RUN = "test", "2012-04-10"
# Shadow decides 20 minutes before the close, at 21:00 UTC on this December day.
AT = datetime(2026, 12, 3, 20, 40, tzinfo=UTC)
LATER = AT + timedelta(days=1)
SESSION = date(2026, 12, 3)
# The written multiple, which flags none of these prices, as chan_bollinger.toml's does not.
WRITTEN = Decimal(10)
# Closes whose daily returns vary by about 1.09 percent, so the midpoint's 4.03 percent move
# is 3.70 standard deviations of them.
CLOSES = ("100", "101", "100", "101", "100", "101", "100")
MIDPOINT = Decimal("104.03")


def bars(instrument: InstrumentId = GLD) -> tuple[Bar, ...]:
    out = []
    for n, close in enumerate(CLOSES):
        day = SESSION - timedelta(days=len(CLOSES) - n)
        out.append(
            replace(
                sample(Bar),
                instrument=instrument,
                session=day,
                open=Decimal(close),
                high=Decimal(close),
                low=Decimal(close),
                close=Decimal(close),
                interval=DAILY,
            )
        )
    return tuple(out)


def quote(instrument: InstrumentId = GLD, mid: Decimal = MIDPOINT) -> Quote:
    half = Decimal("0.01")
    return replace(sample(Quote), instrument=instrument, bid=mid - half, ask=mid + half)


def snapshot(at: datetime = AT, mid: Decimal = MIDPOINT, flags: dict | None = None) -> Snapshot:
    made = sample(Snapshot)
    stamp = made.quotes_read_at
    return replace(
        made,
        decision_at=at,
        bars={GLD: {DAILY: bars(GLD)}, USO: {DAILY: bars(USO)}},
        quotes={
            GLD: replace(quote(GLD, mid), captured_at=stamp),
            USO: replace(quote(USO, Decimal(100)), captured_at=stamp),
        },
        flags=flags or {},
    )


class Source:
    """The lake's read as a stub: one canned snapshot per decision, with no halt."""

    instruments = (GLD, USO)
    measured = False

    def __init__(
        self,
        mid: Decimal = MIDPOINT,
        flags: dict | None = None,
        *,
        crossed: bool = False,
        quoted: bool = True,
    ) -> None:
        self.mid = mid
        self.flags = flags
        self.crossed = crossed
        self.quoted = quoted
        self.reads = 0

    def read(self, decision_at: datetime, report=lambda: None) -> Reading:
        self.reads += 1
        made = snapshot(decision_at, self.mid, self.flags)
        if self.crossed:
            # A bid above the ask, which the first rule flags, around the same midpoint.
            gld = made.quotes[GLD]
            crossed = replace(gld, bid=gld.ask, ask=gld.bid)
            made = replace(made, quotes={**made.quotes, GLD: crossed})
        if not self.quoted:
            made = replace(made, quotes={USO: made.quotes[USO]})
        return Reading(
            made,
            (),
            0,
            0.0,
            segments_listed=0,
            segments_opened=0,
            sealed=None,
            quote_calls=0,
            quote_seconds=None,
            cycle_age=None,
        )


def blob(**changed: object) -> bytes:
    """A blob planting GLD's flag at `AT` at the multiple 0.5, with any member changed."""
    made: dict[str, object] = {
        "format": 1,
        "decision_at": "2026-12-03T20:40:00Z",
        "instrument": "GLD",
        "multiple": "0.5",
    }
    return json.dumps({**made, **changed}).encode()


def storage(root: Path, alarms: Alarms | None = None) -> Storage:
    return Storage(
        FolderStore(root),
        timer=_Timer(),
        pause=lambda s: None,
        retry=Retry(deadline=timedelta(seconds=1), pause=0.1, longest_pause=0.1),
        alerts=alarms or Alarms(),
        owner_step="none",
    )


class _Timer:
    def now(self) -> datetime:
        return AT

    def monotonic(self) -> float:
        return 0.0

    def after(self, seconds: float) -> object:
        return seconds


def written(root: Path, data: bytes) -> None:
    path = root / KEY
    path.parent.mkdir(parents=True)
    path.write_bytes(data)


def reader(root: Path, source: Source | None = None) -> ShadowMoveDrill:
    return ShadowMoveDrill(source or Source(), storage(root), KEY)  # type: ignore[arg-type]


def planted_at(multiple: Decimal) -> tuple[SpikeFlag, ...]:
    """The move flags the midpoint rule finds on GLD's quote at `multiple`."""
    found = quote_flags(quote(), SESSION, bars(), multiple)
    return tuple(f for f in found if f.rule == MOVE)


def planted(flags: dict) -> SpikeFlag:
    (flag,) = [f for f in flags[GLD] if f.rule == MOVE and f.field == "midpoint"]
    return flag


# The blob's reader


def test_a_move_drill_blob_names_its_decision_its_instrument_and_its_multiple() -> None:
    assert read_move_drill(blob(), (GLD, USO)) == MoveDrill(AT, GLD, Decimal("0.5"))
    # The codec's form of a time, with six fractional digits, is read too.
    codec = blob(decision_at="2026-12-03T20:40:00.000000Z", multiple="2")
    assert read_move_drill(codec, (GLD,)) == MoveDrill(AT, GLD, Decimal(2))


MEMBERS = 'it is not an object of exactly "format", "decision_at", "instrument" and "multiple"'
REFUSED = {
    "not JSON": (b"{", "it is not JSON"),
    "not UTF-8": (b"\xff", "it is not JSON"),
    "a list": (b"[]", MEMBERS),
    "another member": (blob(by="owner"), MEMBERS),
    "no multiple": (blob(multiple=None).replace(b', "multiple": null', b""), MEMBERS),
    "format 2": (blob(format=2), "its format is 2, not 1"),
    "format true": (blob(format=True), "its format is True, not 1"),
    "format 1.0": (blob(format=1.0), "its format is 1.0, not 1"),
    "a time with no Z": (blob(decision_at="2026-12-03T20:40:00"), "its decision_at is"),
    "a time in New York": (blob(decision_at="2026-12-03T15:40:00-05:00"), "not a UTC time"),
    "a time as a number": (blob(decision_at=1764794400), "its decision_at is 1764794400"),
    "an instrument the run does not read": (
        blob(instrument="SPY"),
        "its instrument is 'SPY', not one the run reads, GLD, USO",
    ),
    "an instrument as a number": (blob(instrument=1), "its instrument is 1"),
    "a multiple as a number": (blob(multiple=0.5), "its multiple is 0.5, not a string of digits"),
    "a multiple of 0": (blob(multiple="0"), "its multiple is 0, not above 0"),
    "a multiple of 0.0": (blob(multiple="0.00"), "its multiple is 0.00, not above 0"),
    "a negative multiple": (blob(multiple="-1"), "not a string of digits"),
    "an exponent": (blob(multiple="1e2"), "not a string of digits"),
    "a space": (blob(multiple=" 1"), "not a string of digits"),
    "not a number": (blob(multiple="NaN"), "not a string of digits"),
    "a bare dot": (blob(multiple="."), "not a string of digits"),
    "a leading dot": (blob(multiple=".5"), "not a string of digits"),
    "a trailing dot": (blob(multiple="1."), "not a string of digits"),
    "two dots": (blob(multiple="1.2.3"), "not a string of digits"),
    "nested too deeply": (b"[" * 100000, "nests too deeply"),
    "a list of the member names": (
        json.dumps(["decision_at", "format", "instrument", "multiple"]).encode(),
        MEMBERS,
    ),
}


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_a_move_drill_blob_in_any_other_form_is_refused_saying_why(name: str) -> None:
    data, said = REFUSED[name]
    with pytest.raises(ValueError, match="^.*$") as raised:
        read_move_drill(data, (GLD, USO))
    assert said in str(raised.value)


# Shadow's read


def test_an_absent_blob_plants_nothing_and_names_nothing(tmp_path: Path) -> None:
    reading = reader(tmp_path).read(AT)
    assert reading.snapshot == snapshot()
    assert reading.inputs == () and reading.input_halts == () and reading.halts == ()


def test_a_blob_for_another_decision_plants_nothing_and_names_nothing(tmp_path: Path) -> None:
    written(tmp_path, blob(decision_at="2026-12-04T20:40:00Z"))
    reading = reader(tmp_path).read(AT)
    assert reading.snapshot == snapshot()
    assert reading.inputs == () and reading.input_halts == ()


def test_the_blob_plants_one_move_flag_on_the_midpoint_and_changes_no_price(
    tmp_path: Path,
) -> None:
    written(tmp_path, blob())
    reading = reader(tmp_path).read(AT)
    flag = planted(reading.snapshot.flags)
    assert flag.session == SESSION
    assert flag.price == MIDPOINT and flag.against == Decimal(100)
    assert flag.note.startswith(
        f"a drill planted this flag through {KEY}, judging the midpoint at the multiple 0.5 "
        "the blob names rather than the written one. a move of the midpoint by "
    )
    # Every price, bar, quote and other field is as read, and only GLD gains a flag.
    assert reading.snapshot.flags.keys() == {GLD}
    assert replace(reading.snapshot, flags={}) == snapshot()
    assert reading.inputs == (BlobRef(KEY, sha256_of(blob())),)
    assert reading.halts == () and reading.input_halts == ()
    # The written multiple flags nothing on these prices, so only the drill's multiple does.
    assert Source().read(AT).snapshot.flags == {}
    assert planted_at(WRITTEN) == ()


# The midpoint moves 3.70 standard deviations, so a multiple just under plants and one over
# does not, which holds the blob's multiple rather than any multiple near it.
@pytest.mark.parametrize(("multiple", "plants"), [("3.6", True), ("3.8", False), ("2", True)])
def test_the_blobs_multiple_decides_whether_a_flag_is_planted(
    tmp_path: Path, multiple: str, plants: bool
) -> None:
    written(tmp_path, blob(multiple=multiple))
    flags = reader(tmp_path).read(AT).snapshot.flags
    assert bool(flags) is plants
    if plants:
        assert f"past the drill's {multiple}." in planted(flags).note
        assert "past the written" not in planted(flags).note


def test_a_decision_minutes_after_the_one_the_blob_names_plants_nothing(tmp_path: Path) -> None:
    written(tmp_path, blob())
    reading = reader(tmp_path).read(AT + timedelta(minutes=5))
    assert reading.snapshot.flags == {} and reading.inputs == ()


def test_an_instrument_with_no_quote_plants_nothing(tmp_path: Path) -> None:
    written(tmp_path, blob())
    reading = reader(tmp_path, Source(quoted=False)).read(AT)
    assert reading.snapshot.flags == {}
    assert reading.inputs == (BlobRef(KEY, sha256_of(blob())),)


@pytest.mark.parametrize("mid", [MIDPOINT, Decimal(100)])
def test_a_crossed_quote_gains_no_flag_of_the_first_rule_from_the_drill(
    tmp_path: Path, mid: Decimal
) -> None:
    """The drill plants a move flag only, and a contradiction stays the lake read's to flag."""
    written(tmp_path, blob(multiple="0.000001"))
    flags = reader(tmp_path, Source(mid=mid, crossed=True)).read(AT).snapshot.flags
    if mid == MIDPOINT:
        assert [f.rule for f in flags[GLD]] == [MOVE]
    else:
        assert flags == {}


@pytest.mark.parametrize("measured", [True, False])
def test_the_reader_hands_on_the_lakes_instruments_and_measured(
    tmp_path: Path, measured: bool
) -> None:
    source = Source()
    source.instruments = (USO,)  # type: ignore[misc]
    source.measured = measured  # type: ignore[misc]
    made = reader(tmp_path, source)
    assert made.instruments == (USO,) and made.measured is measured


def test_a_midpoint_the_written_multiple_flagged_keeps_its_one_flag(tmp_path: Path) -> None:
    real = SpikeFlag(SESSION, "midpoint", MIDPOINT, Decimal(100), MOVE, "the written one")
    written(tmp_path, blob())
    reading = reader(tmp_path, Source(flags={GLD: (real,)})).read(AT)
    assert reading.snapshot.flags == {GLD: (real,)}
    # The blob was read for this decision, so the header names it.
    assert reading.inputs == (BlobRef(KEY, sha256_of(blob())),)


def test_a_midpoint_equal_to_the_last_close_plants_nothing_at_a_tiny_multiple(
    tmp_path: Path,
) -> None:
    written(tmp_path, blob(multiple="0.000001"))
    reading = reader(tmp_path, Source(mid=Decimal(100))).read(AT)
    assert reading.snapshot.flags == {}


def test_a_close_flag_on_the_instrument_stays_beside_the_planted_one(tmp_path: Path) -> None:
    close = SpikeFlag(SESSION - timedelta(days=1), "close", Decimal(1), Decimal(2), MOVE, "x")
    written(tmp_path, blob())
    flags = reader(tmp_path, Source(flags={GLD: (close,)})).read(AT).snapshot.flags
    assert flags[GLD][0] == close and planted(flags).field == "midpoint"


@pytest.mark.parametrize("name", ["not JSON", "an instrument the run does not read", "format 2"])
def test_a_bad_blob_keeps_the_snapshot_as_read_and_halts_naming_the_key(
    tmp_path: Path, name: str
) -> None:
    data, said = REFUSED[name]
    written(tmp_path, data)
    reading = reader(tmp_path).read(AT)
    assert reading.snapshot == snapshot()
    assert reading.halts == ()
    (reason,) = reading.input_halts
    assert reason.startswith(f"{KEY} holds no move drill shadow's data can take, since ")
    assert said in reason
    assert reason.endswith(
        "A blob under runs/ cannot be rewritten, so each later decision of this run halts on "
        "it, and the next run reads a blob of its own"
    )
    assert reading.inputs == (BlobRef(KEY, sha256_of(data)),)
    # Each later decision of the run halts on the same blob.
    assert reader(tmp_path).read(LATER).input_halts == (reason,)


def test_a_store_that_does_not_answer_the_blobs_read_halts_before_anything_is_stored(
    tmp_path: Path,
) -> None:
    class Silent:
        def find_blob(self, key: str) -> bytes | None:
            raise Halt(f"S3 did not answer a read of {key}")

    source = Source()
    made = DataStage(
        ShadowMoveDrill(source, Silent(), KEY),  # type: ignore[arg-type]
        storage(tmp_path),
        _Clock(),
        deployment=DEPLOYMENT,
        run=RUN,
        release="r1",
        config_hashes={"chan": "0" * 64},
    )
    with pytest.raises(Halt, match=f"S3 did not answer a read of {KEY}"):
        made(Item(AT, "data"), _Reports())
    assert not (tmp_path / output_key(DEPLOYMENT, RUN, AT, "data", "snapshot")).exists()
    # The blob is read before the lake, so an unanswered read costs no read of the lake.
    assert source.reads == 0


# Data's stage


def stage(root: Path, source: Source, alarms: Alarms | None = None) -> DataStage:
    return DataStage(
        ShadowMoveDrill(source, storage(root), KEY),  # type: ignore[arg-type]
        storage(root, alarms),
        _Clock(),
        deployment=DEPLOYMENT,
        run=RUN,
        release="r1",
        config_hashes={"chan": "0" * 64},
    )


class _Clock:
    def wait_until(self, at: datetime, report: object) -> None:
        return None


class _Reports:
    def __call__(self) -> None:
        return None


def stored(root: Path, at: datetime = AT) -> tuple[Snapshot, dict]:
    key = output_key(DEPLOYMENT, RUN, at, "data", "snapshot")
    output = decode_output((root / key).read_bytes(), Snapshot)
    (entry,) = output.entries
    return entry, dict(output.header.inputs)


def test_data_stores_the_planted_flag_and_names_the_blob_in_its_header(tmp_path: Path) -> None:
    written(tmp_path, blob())
    result = stage(tmp_path, Source())(Item(AT, "data"), _Reports())
    assert result.halt is None
    snap, inputs = stored(tmp_path)
    assert planted(snap.flags).price == MIDPOINT
    assert replace(snap, flags={}) == snapshot()
    assert inputs == {KEY: sha256_of(blob())} == dict(result.header.inputs)


def test_a_decision_the_blob_does_not_name_has_no_input(tmp_path: Path) -> None:
    written(tmp_path, blob())
    result = stage(tmp_path, Source())(Item(LATER, "data"), _Reports())
    snap, inputs = stored(tmp_path, LATER)
    assert result.halt is None and snap.flags == {} and inputs == {}


def test_a_redelivery_reads_the_same_blob_so_its_header_and_snapshot_match(
    tmp_path: Path,
) -> None:
    written(tmp_path, blob())
    first = stage(tmp_path, Source())(Item(AT, "data"), _Reports())
    again = stage(tmp_path, Source())(Item(AT, "data"), _Reports())
    assert again == first
    # The second read matched the first capture, so no later attempt was stored.
    assert not (tmp_path / attempt_key(DEPLOYMENT, RUN, AT, "data", "snapshot", 2)).exists()


def test_a_bad_blob_stores_the_unplanted_snapshot_and_then_halts(tmp_path: Path) -> None:
    written(tmp_path, blob(instrument="SPY"))
    result = stage(tmp_path, Source())(Item(AT, "data"), _Reports())
    snap, inputs = stored(tmp_path)
    assert snap == snapshot()
    assert inputs == {KEY: sha256_of(blob(instrument="SPY"))}
    assert result.halt is not None
    assert result.halt.reason.startswith(f"{KEY} holds no move drill shadow's data can take")
    assert result.halt.cause == BlobRef(
        output_key(DEPLOYMENT, RUN, AT, "data", "snapshot"), sha256_of(_bytes(tmp_path))
    )


def _bytes(root: Path) -> bytes:
    return (root / output_key(DEPLOYMENT, RUN, AT, "data", "snapshot")).read_bytes()


def test_a_redelivery_that_finds_the_first_capture_halts_on_a_bad_blob_too(
    tmp_path: Path,
) -> None:
    """The later read differs, so the first capture counts, and the blob still halts it."""
    written(tmp_path, blob(instrument="SPY"))
    stage(tmp_path, Source())(Item(AT, "data"), _Reports())
    again = stage(tmp_path, Source(mid=Decimal(101)))(Item(AT, "data"), _Reports())
    assert len(again.outputs) == 2
    assert again.halt is not None
    assert again.halt.reason.endswith(
        f"{KEY} holds no move drill shadow's data can take, since its instrument is 'SPY', not "
        "one the run reads, GLD, USO. A blob under runs/ cannot be rewritten, so each later "
        "decision of this run halts on it, and the next run reads a blob of its own"
    )


def test_a_redelivery_after_the_blob_was_written_names_the_counted_captures_inputs(
    tmp_path: Path,
) -> None:
    """The first capture read no blob, so it counts unplanted, and the result says so."""
    alarms = Alarms()
    stage(tmp_path, Source())(Item(AT, "data"), _Reports())
    written(tmp_path, blob())
    again = stage(tmp_path, Source(), alarms)(Item(AT, "data"), _Reports())
    assert len(again.outputs) == 2
    assert dict(again.header.inputs) == {}
    (reason,) = alarms.reasons
    assert "These differ: the blobs besides the lake it read, flags" in reason
    # The attempt the later read stored names the blob it read.
    attempt = attempt_key(DEPLOYMENT, RUN, AT, "data", "snapshot", 2)
    held = decode_output((tmp_path / attempt).read_bytes(), Snapshot)
    assert dict(held.header.inputs) == {KEY: sha256_of(blob())}


def test_a_redelivery_whose_first_capture_read_the_blob_names_it_in_its_result(
    tmp_path: Path,
) -> None:
    written(tmp_path, blob())
    stage(tmp_path, Source())(Item(AT, "data"), _Reports())
    again = stage(tmp_path, Source(mid=Decimal(105)))(Item(AT, "data"), _Reports())
    assert len(again.outputs) == 2
    assert dict(again.header.inputs) == {KEY: sha256_of(blob())}


def test_a_counted_capture_read_back_unlike_its_stored_hash_lends_the_result_no_inputs(
    tmp_path: Path,
) -> None:
    """`_counted` halts on such a capture, so its header is never taken on trust."""
    from ithildinruntime.data.stage import _counted_inputs

    written(tmp_path, blob())
    stage(tmp_path, Source())(Item(AT, "data"), _Reports())
    held = _bytes(tmp_path)
    reading = Source().read(AT)
    key = output_key(DEPLOYMENT, RUN, AT, "data", "snapshot")
    assert _counted_inputs(BlobRef(key, sha256_of(held)), [held], reading) == {
        KEY: sha256_of(blob())
    }
    assert _counted_inputs(BlobRef(key, "0" * 64), [held], reading) == {}


def test_a_redelivery_that_halts_on_a_bad_blob_names_that_blob_in_its_result(
    tmp_path: Path,
) -> None:
    stage(tmp_path, Source())(Item(AT, "data"), _Reports())
    written(tmp_path, blob(instrument="SPY"))
    again = stage(tmp_path, Source())(Item(AT, "data"), _Reports())
    assert again.halt is not None
    assert dict(again.header.inputs) == {KEY: sha256_of(blob(instrument="SPY"))}


# Only shadow

CHAN = (
    'instruments = ["GLD", "USO"]\n[data]\nlookback = 40\nstale_lag = 0\n'
    "spike_multiple = 10\n[data.quotes]\nmax_age_seconds = 90\nmax_spread_share = 0.02\n"
    "[data.first_sessions]\nGLD = 2006-04-26\nUSO = 2006-04-26\n"
)
TABLE = Table(stages=(DATA_ROW,), strategies=(parse_strategy("chan", CHAN.encode()),))


@pytest.mark.parametrize("mode", [Mode.BACKTEST, Mode.PAPER, Mode.LIVE])
def test_only_shadow_builds_the_reader(tmp_path: Path, mode: Mode) -> None:
    def handler(mode: Mode) -> DataStage:
        from ithildinruntime.adapters import FolderBucket, HistoryClock

        return data_handler(
            mode=mode,
            bucket=FolderBucket(tmp_path / "lake"),
            live=FolderBucket(tmp_path / "lake-live"),
            mirror=tmp_path / "mirror",
            storage=storage(tmp_path / "store"),
            clock=HistoryClock(readings=None),
            timer=_Timer(),  # type: ignore[arg-type]
            measured=False,
            deployment=DEPLOYMENT,
            run=RUN,
            release="r1",
            table=TABLE,
        )

    assert isinstance(handler(Mode.SHADOW)._source, ShadowMoveDrill)  # noqa: SLF001
    assert type(handler(mode)._source) is LakeSource  # noqa: SLF001


@pytest.mark.parametrize("mode", list(Mode))
def test_the_data_worker_hands_its_mode_to_the_handler_it_builds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: Mode
) -> None:
    """`run_data` builds the reader on a shadow worker and on no other."""
    import threading
    from types import SimpleNamespace

    from ithildinruntime.adapters import FolderBucket, HistoryClock
    from ithildinruntime.runtime import entry
    from ithildinruntime.runtime.data_worker import DataBuckets

    built: list[DataStage] = []

    def serve(worker: entry.Worker, component: str, handlers_for) -> int:
        plan = SimpleNamespace(run=RUN, release="r1")
        built.append(handlers_for(plan)["data"])
        return 0

    monkeypatch.setattr(entry, "_serve", serve)
    worker = entry.Worker(
        mode=mode,
        deployment=DEPLOYMENT,
        account="a",
        run=RUN,
        store=None,  # type: ignore[arg-type]
        storage=storage(tmp_path / "store"),
        queue=None,  # type: ignore[arg-type]
        bucket="b",
        table=TABLE,
        timer=_Timer(),  # type: ignore[arg-type]
        alerts=Alarms(),  # type: ignore[arg-type]
        beat=lambda: None,
        stop=threading.Event(),
    )
    lake = DataBuckets(FolderBucket(tmp_path / "lake"), FolderBucket(tmp_path / "lake-live"))
    entry.run_data(
        worker,
        clock=HistoryClock(readings=None),
        measured=False,
        lake=lake,
        mirror=tmp_path / "mirror",
        servers=None,
    )
    (handler,) = built
    wanted = ShadowMoveDrill if mode is Mode.SHADOW else LakeSource
    assert type(handler._source) is wanted  # noqa: SLF001


def _mode_reads(source: str) -> list[str]:
    """Each place a module's source names the mode, reads the environment, or
    spells a mode's value or a run's key."""
    names = {"Mode", "mode", "ACCOUNTS", "environ", "environb", "getenv", "*"}
    values = {m.value for m in Mode}
    found = []
    for node in ast.walk(ast.parse(source)):
        name = node.id if isinstance(node, ast.Name) else getattr(node, "attr", None)
        if isinstance(node, ast.alias):
            name = node.name
        if isinstance(node, ast.arg | ast.keyword):
            name = node.arg
        if name in names:
            found.append(f"{name} on line {node.lineno}")
        text = node.value if isinstance(node, ast.Constant) else None
        if isinstance(text, str) and (text in values or text.startswith("runs/")):
            found.append(f"{text!r} on line {node.lineno}")
    return found


def test_no_module_of_the_data_package_names_the_mode_or_reads_the_environment() -> None:
    """No module under `data` names the mode, reads the environment, or spells a
    mode's value.

    The drill is built in `runtime`, so `data` holds no branch on the mode.
    Every package may import `core`, where `Mode` lives, so the import rule
    does not hold this. The check reads names and text alone, so a module that
    reaches the environment through `getattr` with a string name passes it. A
    planted module shows the check fails each form it reads, every mode's value
    included.
    """
    planted = (
        "from ithildinruntime.core import Mode\n"
        "import os\n"
        "x = os.environ.get('A') or os.getenv('B') or core.Mode\n"
        "def f(mode):\n"
        "    return mode == 'shadow' or g(key='runs/shadow/x')\n"
        "from os import *\n"
        "y = os.environb or ACCOUNTS or g(mode=1)\n"
        "z = ('backtest', 'paper', 'live', 'runs/paper/y')\n"
    )
    assert sorted(_mode_reads(planted)) == sorted(
        [
            "Mode on line 1",
            "mode on line 4",
            "environ on line 3",
            "getenv on line 3",
            "Mode on line 3",
            "mode on line 5",
            "'shadow' on line 5",
            "'runs/shadow/x' on line 5",
            "* on line 6",
            "environb on line 7",
            "ACCOUNTS on line 7",
            "mode on line 7",
            "'backtest' on line 8",
            "'paper' on line 8",
            "'live' on line 8",
            "'runs/paper/y' on line 8",
        ]
    )
    package = Path(__file__).resolve().parent.parent / "src" / "ithildinruntime" / "data"
    modules = sorted(package.rglob("*.py"))
    assert modules
    found = {
        m.relative_to(package).as_posix(): _mode_reads(m.read_text(encoding="utf-8"))
        for m in modules
    }
    assert {name: reads for name, reads in found.items() if reads} == {}


# Monitoring's page


def test_monitoring_pages_the_planted_flag_with_the_drills_note(tmp_path: Path) -> None:
    from tests.test_monitoring import FIRST, World

    written(tmp_path, blob())
    stage(tmp_path, Source())(Item(AT, "data"), _Reports())
    flags = stored(tmp_path)[0].flags
    world = World(tmp_path / "world")
    world.decide(FIRST, flags=flags)
    (alarm,) = world.channel.alarms
    assert alarm.cause == "monitoring.move:GLD:2026-12-03-midpoint-move"
    assert alarm.reason.startswith(
        "GLD's midpoint of 2026-12-03 is 104.030 against 100: close-to-close move past the "
        f"written multiple. a drill planted this flag through {KEY}, judging the midpoint at "
        "the multiple 0.5 the blob names rather than the written one. a move of the midpoint "
        "by 3.70 standard deviations, past the drill's 0.5. "
    )
    # Its claim stands for the session's midpoint, so a second read pages nothing more.
    world.decide(FIRST + timedelta(minutes=5), flags=flags)
    assert len(world.channel.alarms) == 1


# Through the real lake


@pytest.fixture
def quoted(lake: Path) -> Path:
    """The test's lake with the quotes of the fixture day, as `tests/test_data_quotes.py` has it.

    It lists the sealed quotes of the session before, and the folder beside it
    holds two capture cycles of both instruments.
    """
    from tests.support.sealed import close_row, partition, row
    from tests.support.segments import DAY, DAYS, MINUTE, TABLE, capture

    last = DAYS[DAYS.index(DAY) - 1]
    before = TABLE.session(last)
    root = lake.with_name(lake.name + "-live")
    for ticker in ("GLD", "USO"):
        minute = before.close - 20 * MINUTE
        partition(lake, ticker, row(ticker, minute), close_row(ticker, before.close), day=last)
        for back in (1, 2):
            capture(root, ticker, back)
    return lake


@pytest.mark.slow_data
@pytest.mark.parametrize("mode", [Mode.SHADOW, Mode.PAPER])
def test_a_shadow_handler_plants_through_the_real_lake_and_a_paper_one_does_not(
    quoted: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: Mode
) -> None:
    """Each handler finds the same blob at the key form in its own store."""
    from ithildinruntime.adapters import HistoryClock
    from ithildinruntime.data import source as source_module
    from ithildinruntime.runtime.data_worker import data_buckets
    from tests.support.segments import AT as LAKE_AT
    from tests.support.segments import KINDS

    monkeypatch.setattr(source_module, "load_quote_kinds", lambda: KINDS)
    key = drill_move_key(LAKE_DEPLOYMENT, LAKE_RUN)
    data = json.dumps(
        {
            "format": 1,
            "decision_at": LAKE_AT.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "instrument": "GLD",
            "multiple": "0.000001",
        }
    ).encode()
    (tmp_path / "store" / key).parent.mkdir(parents=True)
    (tmp_path / "store" / key).write_bytes(data)
    text = (
        'instruments = ["GLD", "USO"]\n[data]\nlookback = 40\nstale_lag = 0\nspike_multiple = 100\n'
        "[data.quotes]\nmax_age_seconds = 90\nmax_spread_share = 0.02\n"
        "[data.first_sessions]\nGLD = 2006-04-26\nUSO = 2006-04-26\n"
    )
    buckets = data_buckets(Mode.BACKTEST, folder=quoted)
    handler = data_handler(
        mode=mode,
        bucket=buckets.lake,
        live=buckets.live,
        mirror=tmp_path / "mirror",
        storage=storage(tmp_path / "store"),
        clock=HistoryClock(readings=None),
        timer=_Timer(),  # type: ignore[arg-type]
        measured=False,
        deployment=LAKE_DEPLOYMENT,
        run=LAKE_RUN,
        release="r1",
        table=Table(stages=(DATA_ROW,), strategies=(parse_strategy("chan", text.encode()),)),
    )
    result = handler(Item(LAKE_AT, "data"), _Reports())
    assert result.halt is None
    snapped = output_key(LAKE_DEPLOYMENT, LAKE_RUN, LAKE_AT, "data", "snapshot")
    output = decode_output((tmp_path / "store" / snapped).read_bytes(), Snapshot)
    (snap,) = output.entries
    if mode is Mode.PAPER:
        assert snap.flags == {} and dict(output.header.inputs) == {}
        return
    (flag,) = snap.flags[GLD]
    assert flag.field == "midpoint" and flag.rule == MOVE
    assert flag.note.startswith(f"a drill planted this flag through {key}")
    assert dict(output.header.inputs) == {key: sha256_of(data)}
    assert USO not in snap.flags
