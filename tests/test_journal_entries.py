"""What a journal entry holds: each kind there and back, every field it refuses and every bound."""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import shutil
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, get_args, get_origin, get_type_hints

import pytest

from ithildinruntime.adapters import FolderStore
from ithildinruntime.core import (
    READERS,
    SUITE,
    BlobRef,
    BrokerState,
    FillBasis,
    Halt,
    InstrumentId,
    JournalEntry,
    Limit,
    LossReading,
    OrderType,
    PastLimit,
    RecordKind,
    StopState,
    TargetPortfolio,
    TimeInForce,
    Verdict,
    encode,
    sha256_of,
)
from ithildinruntime.journal import (
    KINDS,
    PERSON_KINDS,
    RAW_LIMIT,
    REASON_LIMIT,
    AbandonedEntry,
    AckEntry,
    BreakerReleaseEntry,
    CancelAnswerEntry,
    CancelEntry,
    CancelledEntry,
    CancelRefusedEntry,
    ClearEntry,
    CloseEntry,
    DecisionEntry,
    DisputedFillEntry,
    ExpiredEntry,
    FillEntry,
    HoldEntry,
    InDoubtEntry,
    IntentEntry,
    Journal,
    LostEntry,
    OpeningEntry,
    OutsideFillEntry,
    OutsideRecordEntry,
    PauseEntry,
    ReadEntry,
    Record,
    RejectedEntry,
    RowCancelAnswerEntry,
    RowCancelEntry,
    SampleEndedEntry,
    SampleOpenedEntry,
    SendingEntry,
    StopClearedEntry,
    StopFiredEntry,
    StopStoredEntry,
    StrategyOffEntry,
    StrategyOnEntry,
    SuiteEndEntry,
    SuiteEntry,
    SwitchClearEntry,
    SwitchClearNamedEntry,
    SwitchDoneEntry,
    SwitchPullEntry,
    SwitchPullNamedEntry,
    TakeoverEntry,
    UnmatchedFillEntry,
    UnmatchedOrderEntry,
    UnmatchedRecordEntry,
    VerdictEntry,
    body_of,
    is_writer,
    kind_of,
    record_of,
    standing_pulls,
)
from tests.support.journals import (
    ACCOUNT,
    AT,
    BY,
    CHAN,
    GLD,
    OTHER,
    REF,
    USO,
    WRITER,
    Memory,
    abandoned,
    ack,
    add,
    broker_record,
    cancel,
    cancel_answer,
    cancel_refused,
    cancelled,
    decision,
    disputed,
    expired,
    fill,
    filled,
    foreign,
    in_doubt,
    lost,
    opening,
    outside,
    planned,
    read,
    rejected,
    route,
    started,
    unmatched_fill,
    unmatched_order,
    unmatched_record,
    verdict,
)

ONE = planned(1, 4)
PAST = LossReading(Decimal("100.0001"), Decimal("100.0000"), True, date(2026, 9, 30))
NAME = ONE.client_order_id
FULL = fill(
    "f::1",
    "b-1",
    "0.123456789",
    "10.250000",
    client_order_id=NAME,
    excess_places=("price",),
    basis=FillBasis.QUOTE,
)
# Two of each kind where a field may hold nothing: one with it and one without.
SAMPLES: tuple[Record, ...] = (
    opening("100000.0100"),
    read(),
    decision(ONE, planned(2, -3, USO, OTHER)),
    decision(),
    route("Intended", ONE)[0],
    verdict(NAME, book=3),
    dataclasses.replace(verdict(NAME, approved=False, book=4), close_entry=2, caps=b"\xff\x00"),
    CloseEntry(
        "paper",
        "2026-10-01",
        AT,
        CHAN,
        9,
        (planned(1, -4), planned(2, 3, USO)),
        {"snapshot": REF, "constraints": REF, "valuation": REF},
        2,
        9,
    ),
    abandoned(NAME),
    SendingEntry(NAME),
    ack(NAME, "a:1_-Z", b"\xff", cut=True),
    rejected(NAME),
    in_doubt(NAME),
    in_doubt(NAME, b"{}", cut=True),
    filled(FULL),
    filled(fill("f")),
    disputed(FULL),
    expired(NAME, "1.5"),
    outside(broker_record(instrument=GLD, excess_places=("amount",))),
    outside(broker_record("r::2", "3.5", RecordKind.DIVIDEND)),
    unmatched_record(broker_record("r::3", "100", RecordKind.DEPOSIT)),
    unmatched_fill(FULL),
    unmatched_order(foreign()),
    unmatched_order(foreign("x2", -3, client_order_id=NAME, type=None, time_in_force=None)),
    lost(NAME),
    cancel(NAME, "b-1", 2, 7),
    cancelled(NAME, 9, "1.5"),
    cancel_refused(NAME, 9),
    cancel_answer(NAME, 9),
    dataclasses.replace(cancel_answer(NAME, 9, b"{}"), cut=True),
    RowCancelEntry("x-1", None, 2, 1, 2),
    RowCancelEntry("x-2", NAME, 2, 2, 3),
    RowCancelAnswerEntry(9, "settled", "found it cancelled", b"{}", False, AT),
    RowCancelAnswerEntry(9, "refused", "refused", None, True, AT),
    StopFiredEntry("a" * 32, "d-1", "r-1", AT, PAST, "the day's loss read past its stop"),
    StopFiredEntry(
        "b" * 32, None, None, None, None, "stop.json holds no firing this release reads"
    ),
    StopStoredEntry(2, '"9b2cf535f27731c974343645a3985328"'),
    StopClearedEntry(2, "a person looked at the stop", BY),
    PauseEntry("paper", "2026-11-02", AT, (CHAN, OTHER), "the run's stop is missing", (), True),
    PauseEntry("paper", "2026-11-02", None, (), "a machine was lost", ("b-1", "b-2"), False),
    TakeoverEntry(
        '"9b2cf535f27731c974343645a3985328"',
        3,
        "c" * 32 + "-0123456789abcdef",
        AT,
        AT - timedelta(seconds=60),
        BlobRef("runs/d-1/r-1/execution/takeovers/20261001T194000.000000Z.json", "a" * 64),
        (NAME,),
    ),
    TakeoverEntry('"e1"', 9, None, None, AT, BlobRef("t.json", "b" * 64), ()),
    SwitchDoneEntry('"switch-1"', AT, 2),
    ClearEntry("51", None, "the deposit was the owner's own, read at the broker", BY),
    ClearEntry(
        "chan_bollinger/supervisor-unclean_stop-20261001T194000Z-1",
        "c" * 64,
        "positions confirmed",
        BY,
    ),
    HoldEntry("execution-book_differs-20261001T194000Z-1", "the book and the broker differ"),
    SwitchPullEntry('"switch-2"', AT, "a drill", BY),
    SwitchClearEntry('"switch-2"', AT, "the drill is done", BY),
    StrategyOffEntry(CHAN, '"off-1"', AT, "a fault in its data", BY),
    StrategyOnEntry(CHAN, '"off-1"', AT, "its data is mended", BY),
    SwitchPullNamedEntry('"switch-3"', AT, "drill-a", "0f" * 16, True, "a drill", BY),
    SwitchClearNamedEntry('"switch-3"', AT, "drill-a", "0f" * 16, "the drill is done", BY),
    BreakerReleaseEntry("broker", "paper", "2026-10-01", 1, AT, None, "three lists timed out"),
    BreakerReleaseEntry("store", "paper", "2026-10-01", 3, AT, 9, "a person cleared the hold"),
    OutsideFillEntry((3, 5), CHAN, "broker", 6, "0f" * 32, "a trade at the broker", BY),
    SuiteEntry("paper", "2026-10-01", AT, 3, (planned(1, 1, GLD, SUITE, at=AT),), CHAN),
    SuiteEndEntry(4, True, "every order of the run ended, read at the broker"),
    SampleOpenedEntry("chan-1", "a" * 64, CHAN, "b" * 64, date(2027, 1, 4), b"{}", "c" * 64, BY),
    SampleEndedEntry(4, "longest_span", "the sample reached its longest span"),
)

TAKEOVER = next(record for record in SAMPLES if isinstance(record, TakeoverEntry))
SUITE_RUN = next(record for record in SAMPLES if isinstance(record, SuiteEntry))
SUITE_END = next(record for record in SAMPLES if isinstance(record, SuiteEndEntry))
OUTSIDE_FILL = next(record for record in SAMPLES if isinstance(record, OutsideFillEntry))


def test_every_kind_has_a_sample() -> None:
    assert {kind_of(record) for record in SAMPLES} == set(KINDS)
    assert len(KINDS) == 45


# Acceptance 1: each kind there and back.


@pytest.mark.parametrize("record", SAMPLES, ids=kind_of)
def test_1_each_kind_there_and_back(record: Record) -> None:
    name = kind_of(record)
    journal = Journal(Memory(), ACCOUNT)
    add(journal, record)
    (entry,) = Journal(journal._store, ACCOUNT).read()
    assert (entry.body["kind"], entry.body["writer"]) == (name, WRITER)
    again = record_of(entry)
    assert again == record and type(again) is KINDS[name]
    assert encode(again) == encode(record)
    fields = {f.name for f in dataclasses.fields(record)}
    assert set(entry.body) == fields | {"kind", "writer"}


def test_1_each_kind_goes_in_through_record_and_comes_back() -> None:
    # The second is a closing-auction order, which the `lost` entry below names.
    on_close = {"type": OrderType.MARKET_ON_CLOSE, "time_in_force": TimeInForce.CLS}
    one, three, four = planned(1, 4), planned(3, 1), planned(4, 2, USO)
    two = dataclasses.replace(planned(2, -3, USO, OTHER), **on_close)
    journal = Journal(Memory(), ACCOUNT, WRITER)
    names = [order.client_order_id for order in (one, two, three, four)]
    part = fill("f1", "b1", 1)
    given: list[Record] = [opening(), read(), decision(one, two, three, four)]
    given += [
        *route("Acknowledged", one),
        filled(part),
        disputed(dataclasses.replace(part, qty=Decimal(2))),
    ]
    given += [expired(names[0], 1), *route("InDoubt", two)]
    # A list asked for an hour after the close, which the `lost` names by its number.
    given += [read(AT + timedelta(hours=1)), lost(names[1], len(given) + 1)]
    given += [*route("Rejected", three)]
    # A cancel whose answer settles nothing, then is refused, and a second that is confirmed.
    given += route("Acknowledged", four, broker="b4")
    asked = len(given) + 1
    given += [cancel(names[3], "b4", 1), cancel_answer(names[3], asked)]
    given += [cancel_refused(names[3], asked)]
    again = len(given) + 1
    given += [cancel(names[3], "b4", 2), cancelled(names[3], again)]
    given += [
        outside(broker_record()),
        unmatched_record(broker_record("r::2", 9, RecordKind.WITHDRAWAL)),
        unmatched_fill(fill("f9", "x1")),
        unmatched_order(foreign()),
    ]
    given += [read(AT + timedelta(days=1)), decision(at=AT + timedelta(days=1))]
    # A suite run on that decision, which sends nothing, and its end.
    started, plan = AT + timedelta(days=1, minutes=4), len(given)
    suite = planned(1, 1, GLD, SUITE, at=started)
    given += [SuiteEntry("paper", "2026-10-02", started, plan, (suite,), CHAN)]
    given += [SuiteEndEntry(len(given), False, "the run sent nothing")]
    fired = len(given) + 1
    given += [
        StopFiredEntry("c" * 32, "d-1", "r-1", AT, PAST, "the day's loss read past its stop"),
        StopStoredEntry(fired, "tag-1"),
        StopClearedEntry(fired, "a person looked at the stop", BY),
        TakeoverEntry('"tag-2"', 2, None, None, AT, BlobRef("t.json", "c" * 64), ()),
    ]
    given += [PauseEntry("paper", "2026-11-02", AT, (CHAN,), "no stop", (), True)]
    given += [SwitchDoneEntry('"switch-1"', AT, 2), ClearEntry("1", None, "confirmed", BY)]
    given += [HoldEntry("execution-quote_fault-20261001T194000Z-1", "a quote fault")]
    given += [
        SwitchPullEntry('"switch-2"', AT, "a drill", BY),
        SwitchClearEntry('"switch-2"', AT, "the drill is done", BY),
        StrategyOffEntry(CHAN, '"off-1"', AT, "a fault in its data", BY),
        StrategyOnEntry(CHAN, '"off-1"', AT, "its data is mended", BY),
        SwitchPullNamedEntry('"switch-3"', AT, "drill-a", "0f" * 16, True, "a drill", BY),
        SwitchClearNamedEntry('"switch-3"', AT, "drill-a", "0f" * 16, "the drill is done", BY),
        BreakerReleaseEntry("store", "paper", "2026-10-02", 1, AT, None, "a read answered"),
    ]
    # A cancel by the broker's id of the unmatched order "x1", and the answer that settles it.
    row = len(given) + 1
    given += [
        RowCancelEntry("x1", None, 2, 1, 2),
        RowCancelAnswerEntry(row, "settled", "found it cancelled", b"{}", False, AT),
    ]
    # The unmatched fill "f9", brought into a strategy's book after a switch-off that stands.
    (kept_at,) = (n for n, one in enumerate(given, 1) if isinstance(one, UnmatchedFillEntry))
    given += [StrategyOffEntry(CHAN, '"off-2"', AT, "a trade at the broker", BY)]
    off_at = len(given)
    given += [OutsideFillEntry((kept_at,), CHAN, "other", off_at, "0f" * 32, "a trade", BY)]
    # A registered sample's opening and its end.
    given += [SampleOpenedEntry("a-1", "a" * 64, CHAN, "b" * 64, AT.date(), b"{}", "c" * 64, BY)]
    given += [SampleEndedEntry(len(given), "declared", "the owner declared its end")]
    view = journal.view()
    kept = []
    for record in given:
        if getattr(record, "book", 0) is None:
            record = dataclasses.replace(record, book=view.through.seq)
        kept.append(record)
        ack_, view = journal.record(view, record, AT)
        assert (ack_.seq, ack_.entry_hash) == (view.through.seq, view.through.entry_hash)
    assert [record_of(entry) for entry in Journal(journal._store, ACCOUNT).read()] == kept
    # The other end state, `abandoned`, and a `close`, which needs a trade of the broker's own,
    # are the two kinds not yet here. tests/test_close_entry.py records a close.
    assert {kind_of(record) for record in kept} == set(KINDS) - {"abandoned", "close"}


def _strip(hint: Any) -> Any:
    while True:
        if get_origin(hint) is Annotated:
            hint = get_args(hint)[0]
        elif hasattr(hint, "__supertype__"):
            hint = hint.__supertype__
        else:
            return hint


def _places(value: object, hint: Any) -> Iterator[tuple[list, Any]]:
    """The path to each field inside a body, with its type."""
    hint = _strip(hint)
    arms = (
        [a for a in get_args(hint) if a is not type(None)] if type(None) in get_args(hint) else []
    )
    if arms:
        hint = _strip(arms[0])
    if dataclasses.is_dataclass(hint) and value is not None:
        for name, inner in get_type_hints(hint, include_extras=True).items():
            yield [name], inner
            for path, found in _places(value[name], inner):
                yield [name, *path], found
    elif get_origin(hint) is tuple and value:
        for path, found in _places(value[0], get_args(hint)[0]):
            yield [0, *path], found
    elif isinstance(value, dict) and get_args(hint) and hint is not bytes:
        key = next(iter(value), None)
        if key is not None:
            yield [key], get_args(hint)[1]
            for path, found in _places(value[key], get_args(hint)[1]):
                yield [key, *path], found


def _set(body: dict, path: list, value: object) -> dict:
    made = copy.deepcopy(body)
    at = made
    for part in path[:-1]:
        at = at[part]
    if value is _ABSENT:
        del at[path[-1]]
    else:
        at[path[-1]] = value
    return made


_ABSENT = object()
_OTHER_TYPE = {str: 7, int: "7", bool: "true", dict: [1], list: {}, type(None): [1]}


def _faults() -> Iterator[tuple[str, dict]]:
    for n, record in enumerate(SAMPLES):
        body, kind = body_of(record, WRITER), type(record)
        name = f"{kind_of(record)}-{n}"
        yield f"{name} extra", {**body, "more": 1}
        for path, hint in _places(body, kind):
            at = body
            for part in path:
                at = at[part]
            where = f"{name} {'.'.join(map(str, path))}"
            # A mapping's own key may be absent.
            if len(path) < 2 or path[-2] not in ("inputs", "shares"):
                yield f"{where} absent", _set(body, path, _ABSENT)
            if isinstance(at, dict) and "data" not in at and path[-1] not in ("inputs", "shares"):
                yield f"{where} extra", _set(body, [*path, "more"], "x")
            yield f"{where} another type", _set(body, path, _OTHER_TYPE[type(at)])
            if type(None) not in get_args(hint):
                yield f"{where} null", _set(body, path, None)
            if _strip(hint) is Decimal or Decimal in map(_strip, get_args(hint)):
                for bad in ("NaN", "Infinity", "-Infinity", "1E+5", "+1", "", 1, 1.5):
                    if not isinstance(bad, float):
                        yield f"{where} {bad!r}", _set(body, path, bad)


FAULTS = dict(_faults())


def test_1_the_faults_reach_every_field() -> None:
    assert len(FAULTS) > 400
    for needed in (
        "fill-14 fill.price 'NaN'",
        "verdict-5 verdict.loss.loss null",
        "read-1 at null",
    ):
        assert needed in FAULTS
    assert {name.partition("-")[0] for name in FAULTS} == set(KINDS)


@pytest.mark.parametrize("name", sorted(FAULTS))
def test_1_a_body_whose_fields_are_not_its_kinds_halts_naming_the_entry(name: str) -> None:
    body = FAULTS[name]
    entry = JournalEntry(7, 1, AT, body, "0" * 64)
    with pytest.raises(Halt, match=f"^entry 7 is not of its kind {body['kind']}: "):
        record_of(entry)


@pytest.mark.parametrize("record", SAMPLES, ids=kind_of)
def test_1_a_record_whose_field_is_of_another_type_is_stored_by_no_writer(record: Record) -> None:
    for field in dataclasses.fields(record):
        journal = Journal(store := Memory(), ACCOUNT, WRITER)
        bad = dataclasses.replace(record)
        object.__setattr__(bad, field.name, object())
        with pytest.raises(Halt, match="entry 1 cannot be written"):
            journal.record(journal.view(), bad, AT)
        assert store.blobs == {} and store.creates == 0
        assert journal.view().through.seq == 0


def test_1_a_decimal_that_is_not_finite_and_a_time_that_is_not_utc_are_stored_by_no_writer() -> (
    None
):
    for bad, at in (
        (opening("NaN"), AT),
        (opening("Infinity"), AT),
        (opening("1" * 39), AT),
        (opening(), AT.replace(tzinfo=None)),
        (opening(), AT.astimezone(timezone(timedelta(hours=1)))),
    ):
        journal = Journal(store := Memory(), ACCOUNT, WRITER)
        with pytest.raises(Halt, match="entry 1 cannot be written"):
            journal.record(journal.view(), bad, at)
        assert store.blobs == {}


@pytest.mark.parametrize(
    "record",
    [
        dataclasses.replace(opening(), account="paper-\ud800"),
        dataclasses.replace(rejected(NAME), reason="no \udfff"),
        filled(fill("f", at_text="\udcff")),
        dataclasses.replace(decision(), inputs={"forecast/\ud800": REF}),
        dataclasses.replace(
            decision(), targets=(TargetPortfolio(AT, CHAN, {"\ud800": Decimal(1)}),)
        ),
    ],
)
def test_1_text_that_is_no_unicode_is_stored_by_no_writer(record: Record) -> None:
    journal = Journal(store := Memory(), ACCOUNT, WRITER)
    with pytest.raises(Halt, match="entry 1 cannot be written: .* holds text that is no Unicode"):
        journal.record(journal.view(), record, AT)
    assert store.blobs == {}


def test_1_a_planted_entry_whose_text_is_no_unicode_halts() -> None:
    for old, new in ((b'"paper-1"', b'"\\ud800"'), (b'"account"', b'"\\ud800"')):
        journal = Journal(store := Memory(), ACCOUNT)
        add(journal, opening())
        (key,) = store.blobs
        assert old in store.blobs[key]
        store.blobs[key] = store.blobs[key].replace(old, new)
        with pytest.raises(Halt, match="entry 1 is not a canonical journal entry"):
            Journal(store, ACCOUNT).view()


def test_1_a_value_that_is_no_record_is_refused() -> None:
    journal = Journal(store := Memory(), ACCOUNT, WRITER)
    for bad in (None, {"kind": "opening"}, ONE):
        with pytest.raises(TypeError, match="no journal entry's record"):
            journal.record(journal.view(), bad, AT)
    assert store.blobs == {}


@pytest.mark.parametrize("kind", ["fixture", "Opening", "", None, 3, ["opening"], {"a": 1}, True])
def test_1_an_unknown_kind_halts_with_the_entrys_number(kind: object) -> None:
    journal = started()
    journal._append(journal._build({**body_of(read(), WRITER), "kind": kind}, AT))
    for reader in (journal, Journal(journal._store, ACCOUNT)):
        for _ in range(2):
            with pytest.raises(Halt, match="entry 4 is of the kind .* does not read"):
                reader.view()


def test_1_a_missing_kind_halts_with_the_entrys_number() -> None:
    journal = started()
    body = body_of(read(), WRITER)
    del body["kind"]
    journal._append(journal._build(body, AT))
    with pytest.raises(Halt, match="entry 4 is of the kind None"):
        journal.view()


BAD_WRITERS = [None, "", "a", "A" * 32, "g" * 32, "0" * 31, "0" * 33, "0" * 32 + "\n", 7]


@pytest.mark.parametrize("writer", [*BAD_WRITERS, "absent"])
def test_1_a_missing_or_malformed_writer_halts_with_the_entrys_number(writer: object) -> None:
    journal = started()
    body = {**body_of(read(), WRITER), "writer": writer}
    if writer == "absent":
        del body["writer"]
    journal._append(journal._build(body, AT))
    with pytest.raises(Halt, match="entry 4, of the kind read, has the writer"):
        journal.view()


@pytest.mark.parametrize("writer", BAD_WRITERS)
def test_1_a_journal_with_no_writer_records_nothing(writer: object) -> None:
    journal = Journal(store := Memory(), ACCOUNT, writer)  # type: ignore[arg-type]
    assert not is_writer(writer)
    view = journal.view()
    with pytest.raises(Halt, match="its writer is .*, no writer"):
        journal.record(view, opening(), AT)
    assert store.creates == 0


# Each bound of item 5, one step inside and one step outside.

BIG = b"x" * RAW_LIMIT


@pytest.mark.parametrize(
    ("record", "past"),
    [
        (ack(NAME, raw=BIG), None),
        (ack(NAME, raw=BIG, cut=True), None),
        (ack(NAME, raw=b""), None),
        (ack(NAME, raw=BIG + b"x", cut=True), "raw has 65537 bytes, more than 65536"),
        (rejected(NAME, BIG, cut=True), None),
        (rejected(NAME, BIG + b"x", cut=True), "raw has 65537 bytes"),
        (in_doubt(NAME, BIG, cut=True), None),
        (in_doubt(NAME, BIG + b"x", cut=True), "raw has 65537 bytes"),
        (expired(NAME, 0, BIG, cut=True), None),
        (expired(NAME, 0, BIG + b"x", cut=True), "raw has 65537 bytes"),
        (ack(NAME, "a"), None),
        (ack(NAME, "a" * 128), None),
        (ack(NAME, "a" * 129), "the broker's order id is not a broker's id"),
        (ack(NAME, ""), "the broker's order id is not a broker's id"),
        (ack(NAME, "20261103::a_B-9"), None),
        (ack(NAME, "a.b"), "the broker's order id is not a broker's id"),
        (ack(NAME, "a b"), "the broker's order id is not a broker's id"),
        (ack(NAME, "a\n"), "the broker's order id is not a broker's id"),
        (ack(NAME, "é"), "the broker's order id is not a broker's id"),
        *(
            case
            for make in (filled, disputed)
            for case in (
                (make(fill("f" * 128)), None),
                (make(fill("f" * 129)), "the fill's id is not a broker's id"),
                (make(fill("")), "the fill's id is not a broker's id"),
                (make(fill("f/1")), "the fill's id is not a broker's id"),
                (make(fill("f", "b" * 128)), None),
                (make(fill("f", "b" * 129)), "the broker's order id is not a broker's id"),
                (make(fill("f", "")), "the broker's order id is not a broker's id"),
                (make(fill("f", price="0.0001")), None),
                (make(fill("f", qty="0.000000001")), None),
                (make(fill("f", qty="-0.000000001")), None),
            )
        ),
        (filled(fill("f", price="0")), "has a price of 0, not above zero"),
        (filled(fill("f", price="-0.0001")), "has a price of -0.0001, not above zero"),
        (filled(fill("f", qty="0")), "is for zero shares"),
        (filled(fill("f", qty="-0.000")), "is for zero shares"),
        # A dispute moves nothing, so it keeps what came.
        (disputed(fill("f", price="0")), None),
        (disputed(fill("f", qty="0")), None),
        (filled(fill("f", correction_id="c")), "the fill f carries a correction's id"),
        (filled(fill("f", correction_id="")), "the fill f carries a correction's id"),
        # No rule reads a correction yet, so a disputed one is kept as it came.
        (disputed(fill("f", correction_id="c")), None),
        (outside(broker_record("r" * 128)), None),
        (outside(broker_record("r" * 129)), "the record's id is not a broker's id"),
        (outside(broker_record("")), "the record's id is not a broker's id"),
        (outside(broker_record(amount="0.0001")), None),
        (outside(broker_record(amount="-0.0001")), None),
        (outside(broker_record(amount="0")), "the record r::1 moves no cash"),
        (outside(broker_record(amount="-0.00")), "the record r::1 moves no cash"),
        *(
            (
                outside(broker_record(kind=kind)),
                f"the record r::1 is a {kind}, which no rule lets move",
            )
            for kind in (RecordKind.DEPOSIT, RecordKind.WITHDRAWAL, RecordKind.OTHER)
        ),
        (
            outside(broker_record(instrument=InstrumentId("a b"))),
            "names an instrument whose name is",
        ),
        # What is kept as unmatched moves nothing, so it keeps what came but for its id.
        (unmatched_record(broker_record(amount="0", kind=RecordKind.OTHER)), None),
        (unmatched_record(broker_record("r/1")), "the record's id is not a broker's id"),
        (unmatched_fill(fill("f", qty="0", price="0", correction_id="c")), None),
        (unmatched_fill(fill("f/1")), "the fill's id is not a broker's id"),
        (unmatched_fill(fill("f", "")), "the broker's order id is not a broker's id"),
        (unmatched_order(foreign(qty=0)), None),
        (unmatched_order(foreign("x" * 129)), "the broker's order id is not a broker's id"),
        *(
            (dataclasses.replace(record, **{field: bad}), f"{shown}.* name no blob")
            for record, field in (
                (read(), "ref"),
                *((verdict(NAME, book=3), f) for f in ("snapshot", "constraints", "valuation")),
            )
            for bad, shown in (
                (BlobRef("", "a" * 64), "the key '' and"),
                (BlobRef("k", ""), "the key 'k' and SHA-256 ''"),
                (BlobRef("k", "a" * 63), "the key 'k' and"),
                (BlobRef("k", "a" * 65), "the key 'k' and"),
                (BlobRef("k", "A" * 64), "the key 'k' and"),
            )
        ),
        (
            dataclasses.replace(decision(), inputs={"snapshot": BlobRef("k", "x")}),
            "the key 'k' and SHA-256 'x' name no blob",
        ),
        (dataclasses.replace(verdict(NAME, book=3), caps=b""), "the caps are empty"),
        (dataclasses.replace(verdict(NAME, book=3), caps_sha256="b" * 63), "their SHA-256 is none"),
        (decision(planned(1, "0.000000001")), None),
        (decision(planned(1, "-0.000000001")), None),
        (decision(ONE, planned(2, 0)), "is for zero shares"),
        (decision(planned(1, "-0.0")), "is for zero shares"),
        (dataclasses.replace(SAMPLES[4], order=planned(1, 0)), "is for zero shares"),
        (cancel(NAME, "b-1", 1, 1), None),
        (cancel(NAME, "b-1", 0, 1), "it names the attempt 0, which no cancel is"),
        (cancel(NAME, "b-1", 1, 0), "it names entry 0 as its cause, which no journal holds"),
        (cancel(NAME, "b 1", 1, 1), "the broker's order id is not a broker's id"),
        (SwitchDoneEntry('"t"', AT, 1), None),
        (SwitchDoneEntry("", AT, 1), "it names no tag"),
        (SwitchDoneEntry('"t"', AT, 0), "it names entry 0, which no journal holds"),
        (ClearEntry("1", None, "r", BY), None),
        (ClearEntry("a-b-20261001T194000Z-1", "a" * 64, "r", BY), None),
        (ClearEntry("0", None, "r", BY), "it names no firing's id"),
        (ClearEntry("01", None, "r", BY), "it names no firing's id"),
        (ClearEntry("a-b-1-1", None, "r", BY), "it names no firing's id"),
        (ClearEntry("a..b-c-20261001T194000Z-1", None, "r", BY), "it names no firing's id"),
        (ClearEntry("a-b-20261001T194000Z-0", None, "r", BY), "it names no firing's id"),
        (ClearEntry("1", "a" * 63, "r", BY), "its release blob's SHA-256 is none"),
        (ClearEntry("1", "A" * 64, "r", BY), "its release blob's SHA-256 is none"),
        (ClearEntry("1", None, "", BY), "it gives no reason"),
        *(
            (dataclasses.replace(named, **changes), past)
            for named in (
                SwitchPullNamedEntry('"t"', AT, "a", "0", False, "r", BY),
                SwitchClearNamedEntry('"t"', AT, "a", "0", "r", BY),
            )
            for changes, past in (
                ({"name": "a" * 64}, None),
                ({"name": "drill-a-2"}, None),
                ({"name": "0-a"}, None),
                ({"nonce": "0123456789abcdef" * 4}, None),
                ({"name": "a" * 65}, "its name is not 1 to 64 lowercase letters"),
                ({"name": ""}, "its name is not 1 to 64 lowercase letters"),
                ({"name": "Drill"}, "its name is not 1 to 64 lowercase letters"),
                ({"name": "a\nb"}, "its name is not 1 to 64 lowercase letters"),
                ({"name": "a;b"}, "its name is not 1 to 64 lowercase letters"),
                ({"name": "a b"}, "its name is not 1 to 64 lowercase letters"),
                ({"name": "a_b"}, "its name is not 1 to 64 lowercase letters"),
                ({"name": "a\n"}, "its name is not 1 to 64 lowercase letters"),
                ({"name": "-a"}, "its name is not 1 to 64 lowercase letters"),
                ({"nonce": "0" * 65}, "its nonce is not 1 to 64 lower case hex digits"),
                ({"nonce": "0F"}, "its nonce is not 1 to 64 lower case hex digits"),
                ({"nonce": "0g"}, "its nonce is not 1 to 64 lower case hex digits"),
                ({"nonce": "00\n"}, "its nonce is not 1 to 64 lower case hex digits"),
                ({"switch": ""}, "it names no tag"),
                ({"pulled_at": AT.replace(microsecond=1)}, "its stored time is not a whole second"),
                ({"reason": ""}, "it gives no reason"),
                ({"by": "me"}, "it names no caller's ARN"),
            )
        ),
        # A person clears the pulls from before named entries by `unnamed`, which no pull takes.
        (SwitchClearNamedEntry('"t"', AT, "unnamed", "0", "r", BY), None),
        # A clear of an entry that held no random value journals none, and a pull always has one.
        (SwitchClearNamedEntry('"t"', AT, "unnamed", "", "r", BY), None),
        (
            SwitchPullNamedEntry('"t"', AT, "a", "", False, "r", BY),
            "its nonce is not 1 to 64 lower case hex digits",
        ),
        (
            SwitchPullNamedEntry('"t"', AT, "unnamed", "0", False, "r", BY),
            "its name is the one the pulls from before named entries stand under",
        ),
        (HoldEntry("execution-book_differs-20261001T194000Z-1", "r"), None),
        (HoldEntry("1", "r"), "it names no account halt's firing"),
        (HoldEntry("chan/a-b-20261001T194000Z-1", "r"), "it names no account halt's firing"),
        (HoldEntry("a-b-1-1", "r"), "it names no account halt's firing"),
        (HoldEntry("execution-book_differs-20261001T194000Z-1", ""), "it gives no reason"),
        *(
            (dataclasses.replace(release, **changes), past)
            for release in (BreakerReleaseEntry("broker", "p", "2026-10-01", 1, AT, None, "r"),)
            for changes, past in (
                ({"breaker": "store"}, None),
                ({"count": 2, "clear": 1}, None),
                ({"reason": "r" * 1_000}, None),
                ({"breaker": "feed"}, "it names no breaker of the order path's"),
                ({"breaker": ""}, "it names no breaker of the order path's"),
                ({"breaker": "Broker"}, "it names no breaker of the order path's"),
                ({"deployment": ""}, "it names no session's deployment and run"),
                ({"deployment": "a/b"}, "it names no session's deployment and run"),
                ({"run": ""}, "it names no session's deployment and run"),
                ({"run": ".."}, "it names no session's deployment and run"),
                ({"count": 0}, "it names the count 0, which no release is"),
                ({"count": -1}, "it names the count -1, which no release is"),
                ({"clear": 0}, "it names entry 0, which no journal holds"),
                ({"reason": ""}, "it gives no reason"),
                ({"reason": "r" * 1_001}, "its reason has 1001 characters, more than 1000"),
            )
        ),
        *(
            (dataclasses.replace(answer, answers=number), past)
            for answer in (cancelled(NAME, 1), cancel_refused(NAME, 1), cancel_answer(NAME, 1))
            for number, past in ((1, None), (0, "it answers entry 0, which no journal holds"))
        ),
        # A pause covers either the run's end or the boots it names, each named once.
        (PauseEntry("p", "2026-11-02", AT, (CHAN,), "r", (), True), None),
        (PauseEntry("p", "2026-11-02", None, (CHAN,), "r", ("b-1", "b-2"), False), None),
        (PauseEntry("p", "2026-11-02", AT, (CHAN,), "r", ("b-2", "b-1"), False), "boots covered"),
        (PauseEntry("p", "2026-11-02", AT, (CHAN,), "r", ("b-1", "b-1"), False), "boots covered"),
        (PauseEntry("p", "2026-11-02", AT, (CHAN,), "r", ("b-1",), True), "either the run's end"),
        (PauseEntry("p", "2026-11-02", AT, (CHAN,), "r", (), False), "either the run's end"),
        (PauseEntry("p", "2026-11-02", AT, (OTHER, CHAN), "r", (), True), "strategies held"),
        (PauseEntry("p", "2026-11-02", AT, (CHAN, CHAN), "r", (), True), "strategies held"),
        *(
            (dataclasses.replace(TAKEOVER, **changes), past)
            for changes, past in (
                ({"count": 1}, None),
                ({"count": 0}, "it names the count 0, which no rewrite writes"),
                ({"tag": ""}, "it names no tag"),
                ({"late": ("a", "b")}, None),
                ({"late": ("b", "a")}, "the late orders are not sorted"),
                ({"late": ("a", "a")}, "the late orders are not sorted, or one is named twice"),
                ({"expired": None}, "it names a holder and no expiry"),
                ({"holder": None}, "it names a holder and no expiry, or an expiry and no holder"),
                ({"holder": None, "expired": None}, None),
                ({"orders": BlobRef("k", "a" * 63)}, "the key 'k' and SHA-256 .* name no blob"),
            )
        ),
        # A suite run's bounds, each one step inside where it has one: a run with no orders, a
        # stress strategy that is no strategy's name or is the suite's own, a start with a
        # fraction of a second no order id holds, a decision no journal holds, and an order for
        # zero shares.
        *(
            (dataclasses.replace(SUITE_RUN, **changes), past)
            for changes, past in (
                ({"orders": ()}, "it plans no order"),
                ({"stress": SUITE}, "it names no strategy whose stress record stands behind"),
                ({"stress": "a b"}, "it names no strategy whose stress record stands behind"),
                ({"stress": OTHER}, None),
                (
                    {"started_at": AT + timedelta(microseconds=1)},
                    "its start carries a fraction of a second, which no order id holds",
                ),
                ({"decision": 1}, None),
                ({"decision": 0}, "it names entry 0, which no journal holds"),
                ({"orders": (planned(1, 0, GLD, SUITE, at=AT),)}, "is for zero shares"),
                ({"orders": (planned(1, "-0.0", GLD, SUITE, at=AT),)}, "is for zero shares"),
            )
        ),
        # A person's confirmation of outside fills: the entries sorted and each named once, a
        # strategy's own name, one of two sources, the switch-off's number and the blob's SHA-256.
        *(
            (dataclasses.replace(OUTSIDE_FILL, **changes), past)
            for changes, past in (
                ({"entries": (1,)}, None),
                ({"entries": ()}, "it brings in no fill"),
                ({"entries": (0, 1)}, "are not sorted numbers of entries, each named once"),
                ({"entries": (5, 3)}, "are not sorted numbers of entries, each named once"),
                ({"entries": (3, 3)}, "are not sorted numbers of entries, each named once"),
                ({"strategy": OTHER}, None),
                ({"strategy": SUITE}, "it names no strategy whose book takes the fills"),
                ({"strategy": "a b"}, "it names no strategy whose book takes the fills"),
                ({"source": "other"}, None),
                ({"source": "owner"}, "its source is neither broker nor other"),
                ({"off": 1}, None),
                ({"off": 0}, "it names entry 0, which no journal holds"),
                ({"record": "0" * 63}, "it names no SHA-256 of the owner's record"),
                ({"record": "A" * 64}, "it names no SHA-256 of the owner's record"),
                ({"reason": ""}, "it gives no reason"),
                ({"by": "me"}, "it names no caller's ARN"),
            )
        ),
        # A suite run's end: a run no journal holds, no reason, and a reason one character past
        # the limit, each beside the value one step inside.
        *(
            (dataclasses.replace(SUITE_END, **changes), past)
            for changes, past in (
                ({"run": 1}, None),
                ({"run": 0}, "it names entry 0, which no journal holds"),
                ({"reason": ""}, "it gives no reason"),
                ({"reason": "r" * REASON_LIMIT}, None),
                (
                    {"reason": "r" * (REASON_LIMIT + 1)},
                    f"its reason has {REASON_LIMIT + 1} characters, more than {REASON_LIMIT}",
                ),
            )
        ),
    ],
)
def test_1_each_bound_is_held_one_step_inside_and_outside(record: Record, past: str | None) -> None:
    entry = JournalEntry(7, 1, AT, body_of(record, WRITER), "0" * 64)
    if past is None:
        assert record_of(entry) == record
        return
    with pytest.raises(Halt, match=f"^entry 7 is past a bound of its kind .*{past}"):
        record_of(entry)


def test_1_a_record_past_a_bound_is_stored_by_no_writer_and_halts_a_replay_the_same_way() -> None:
    journal = started(ONE)
    for record in route("Sending", ONE):
        add(journal, record)
    past = ack(NAME, "a" * 129)
    view, count = journal.view(), len(journal._store.blobs)
    with pytest.raises(Halt) as at_record:
        journal.record(view, past, AT)
    assert len(journal._store.blobs) == count
    add(journal, past)
    with pytest.raises(Halt) as at_replay:
        journal.view()
    assert at_record.value.reason == at_replay.value.reason


def test_1_a_long_id_is_not_shown_whole_in_a_halt() -> None:
    entry = JournalEntry(7, 1, AT, body_of(ack(NAME, "x" * 10_000), WRITER), "0" * 64)
    with pytest.raises(Halt) as halted:
        record_of(entry)
    assert len(halted.value.reason) < 200


# Acceptance 2: the committed journal of every kind.

ORDERS = Path(__file__).parent / "fixtures" / "orders"
FIXED = "fixture-1"


def _committed() -> list[tuple[Record, datetime]]:
    """What the committed journal was written from, every value made up.

    Entry n is built n seconds after the decision. Each of the first eleven
    orders ends in a state of its own, and the last two are refused, so that
    each optional part of a verdict is filled once. The verdicts fill fields and
    are not answers the gate would give.
    """
    at = datetime(2026, 10, 1, 19, 40, tzinfo=UTC)
    spy = InstrumentId("SPY")
    on_close = {"type": OrderType.MARKET_ON_CLOSE, "time_in_force": TimeInForce.CLS}
    orders = (
        planned(1, 10, at=at),
        planned(2, -4, USO, at=at),
        planned(3, "2.5", GLD, OTHER, at=at),
        planned(4, 7, spy, at=at),
        planned(5, 1, spy, OTHER, at=at),
        planned(6, -3, GLD, OTHER, at=at),
        planned(7, 5, USO, OTHER, at=at),
        planned(8, 6, spy, at=at),
        planned(9, "8.000000001", USO, at=at),
        planned(10, -2, spy, OTHER, at=at),
        dataclasses.replace(planned(11, 9, GLD, at=at), **on_close),
        dataclasses.replace(planned(12, 3, GLD, at=at), **on_close),
        planned(13, -1, spy, OTHER, at=at),
    )
    names = [order.client_order_id for order in orders]
    targets = (
        TargetPortfolio(at, CHAN, {GLD: Decimal(19), USO: Decimal("4.000000001")}),
        TargetPortfolio(at, OTHER, {GLD: Decimal("-0.5"), spy: Decimal(0)}),
    )

    def t(seconds: int) -> datetime:
        return at + timedelta(seconds=seconds)

    next_day = at + timedelta(days=1)
    day_after = at + timedelta(days=2)
    suite_at = next_day + timedelta(minutes=4)
    late = dataclasses.replace(planned(1, 2, GLD, at=next_day), **on_close)
    close_at = at + timedelta(days=4)
    closing = (
        planned(1, -10, GLD, at=close_at),
        planned(2, "-6.5", USO, at=close_at),
        planned(3, -3, spy, at=close_at),
    )
    sending_ended = "its send stage ended with no answer journaled"

    def blob(name: str) -> BlobRef:
        return BlobRef(f"runs/fixture/2026-10-01/{name}.json", sha256_of(name.encode()))

    plan = DecisionEntry(
        deployment="fixture",
        run="2026-10-01",
        decision_at=at,
        targets=targets,
        orders=orders,
        off=("idle",),
        inputs={
            name: blob(name.replace("/", "-"))
            for name in (
                *("snapshot", "constraints", "valuation", "targets"),
                *(f"{kind}/{name}" for kind in ("forecast", "schedule") for name in (CHAN, OTHER)),
            )
        },
        read=2,
        synced=2,
    )
    approved = Verdict(
        approved=True,
        limit=None,
        value=None,
        bound=None,
        missing_term=None,
        adding=True,
        worst_loss=Decimal("41.0000"),
        stress_move=Decimal("0.20500000"),
        loss=LossReading(Decimal("12.5000"), Decimal("50.0000"), False, date(2026, 9, 30)),
        past=(),
    )
    too_large = dataclasses.replace(
        approved,
        approved=False,
        limit=Limit.MAX_ORDER_QTY,
        value=Decimal("2.500000000"),
        bound=Decimal("2.000000000"),
    )
    stopped = dataclasses.replace(
        approved,
        approved=False,
        limit=Limit.STOP,
        adding=False,
        loss=LossReading(Decimal("50.0001"), Decimal("50.0000"), True, date(2026, 9, 30)),
        past=(
            PastLimit(Limit.MAX_POSITION, Decimal("12.000000000"), Decimal("10.000000000")),
            PastLimit(Limit.MAX_NET, Decimal("900.6"), Decimal("900.5")),
        ),
    )
    no_position = dataclasses.replace(
        approved, approved=False, limit=Limit.POSITION, missing_term="position", worst_loss=None
    )

    in_close = dataclasses.replace(
        approved, approved=False, limit=Limit.CLOSE_ENTRY, adding=False, worst_loss=None
    )

    def says(n: int, place: int, verdict: Verdict = approved, **changes: object) -> VerdictEntry:
        made = VerdictEntry(
            client_order_id=names[place - 1],
            verdict=verdict,
            now=t(n),
            stop=StopState.ABSENT,
            close_entry=None,
            book=n - 1,
            caps=b'{"max_gross":"1000"}',
            caps_sha256=sha256_of(b"caps"),
            snapshot=blob("snapshot"),
            constraints=blob("constraints"),
            valuation=blob("valuation"),
        )
        return dataclasses.replace(made, **changes)  # type: ignore[arg-type]

    def sent(n: int, place: int) -> list[Record]:
        """The intent, verdict and sending of an order, the intent at entry `n`."""
        return [
            IntentEntry(3, orders[place - 1]),
            says(n + 1, place),
            SendingEntry(names[place - 1]),
        ]

    def filled_at(n: int, fill_id: str, broker: str, qty: object, price: str, instrument, **more):
        """A fill made the second before entry `n` and received as it was built."""
        told = {
            "at": t(n - 1),
            "received_at": t(n),
            "at_text": f"2026-10-01T15:40:{n - 1:02d}-04:00",
        }
        return fill(fill_id, broker, qty, price, instrument, **{**told, **more})

    b1 = filled_at(8, "sim-f-1", "sim-o-1", 6, "210.5000", GLD, basis=FillBasis.SIGNAL_CLOSE)
    b2 = filled_at(9, "sim-f-2", "sim-o-1", 4, "210.5000", GLD, basis=FillBasis.OFFICIAL_CLOSE)
    b3 = filled_at(15, "f::2", "o-2", "-1.5", "71.25", USO, client_order_id=names[1])
    b4 = filled_at(
        35,
        "f9",
        "o-9",
        "8",
        "70.123456",
        USO,
        basis=FillBasis.QUOTE,
        excess_places=("price",),
        at_text="20261001 15:40:34",
    )
    again = dataclasses.replace(
        b4, price=Decimal("70.124"), excess_places=(), correction_id="c-1", received_at=t(49)
    )
    records: list[Record] = [
        OpeningEntry(FIXED, Decimal("100000.00")),
        ReadEntry("execution/send", at, blob("broker-read-1"), t(1)),
        plan,
        *sent(4, 1),
        AckEntry(names[0], "sim-o-1", b'{"id":"sim-o-1"}', False, t(7)),
        FillEntry(b1, 2),
        FillEntry(b2, 2),
        *sent(10, 2),
        InDoubtEntry(names[1], "the broker did not answer", None, False, t(13)),
        AckEntry(names[1], "o-2", b"\xff\xfe", True, t(14)),
        FillEntry(b3, 2),
        ExpiredEntry(names[1], Decimal("-1.5"), b"{}", False, t(16)),
        IntentEntry(3, orders[2]),
        says(18, 3, too_large),
        IntentEntry(3, orders[3]),
        AbandonedEntry(names[3], "the kill switch is on"),
        *sent(21, 5),
        RejectedEntry(names[4], "no shares to borrow", b"", False, t(24)),
        *sent(25, 6),
        IntentEntry(3, orders[6]),
        says(29, 7),
        IntentEntry(3, orders[7]),
        *sent(31, 9),
        AckEntry(names[8], "o-9", b"{}", False, t(34)),
        FillEntry(b4, 2),
        *sent(36, 10),
        InDoubtEntry(names[9], "an answer this release does not read", b"?", False, t(39)),
        *sent(40, 11),
        AckEntry(names[10], "o-11", b"{}", False, t(43)),
        IntentEntry(3, orders[11]),
        says(45, 12, stopped, stop=StopState.FIRED),
        IntentEntry(3, orders[12]),
        says(47, 13, no_position, stop=StopState.UNREADABLE),
        ReadEntry("execution/send", at, blob("broker-read-2"), t(47)),
        DisputedFillEntry(again, 48),
        OutsideRecordEntry(
            broker_record("20261001::f1e2", "-0.0278", at=t(49), received_at=t(50)), 48
        ),
        UnmatchedRecordEntry(
            broker_record(
                "20261001::d3c4", "5000", RecordKind.DEPOSIT, at=t(50), received_at=t(51)
            ),
            48,
            "the record 20261001::d3c4, 5000 as a deposit, is no fee, debit interest or dividend",
        ),
        UnmatchedFillEntry(
            filled_at(52, "f::x", "x-1", 3, "20.5", spy),
            48,
            "the fill f::x is of the broker's order x-1, which no order was acknowledged under",
        ),
        UnmatchedOrderEntry(
            foreign("x-1", 3, instrument=spy, submitted_at=t(51)),
            48,
            "the broker lists its order x-1 open, 3 of SPY under no client order id, which no ack "
            "mapped",
        ),
        # Entry 45's verdict read the day's loss past its stop, and belongs to this firing.
        StopFiredEntry(
            "0f" * 16,
            "fixture",
            "2026-10-01",
            at,
            stopped.loss,
            "the day's loss read past its stop",
        ),
        StopStoredEntry(54, '"5d41402abc4b2a76b9719d911017c592"'),
        StopClearedEntry(54, "a person looked at the stop", BY),
        # A plan of the next day, whose closing-auction order a crash leaves sending, and which
        # the recover after it gives up when a whole list omits it.
        dataclasses.replace(
            plan,
            decision_at=next_day,
            targets=(TargetPortfolio(next_day, CHAN, {GLD: Decimal(21)}),),
            orders=(late,),
            off=(),
            read=48,
            synced=53,
        ),
        IntentEntry(57, late),
        dataclasses.replace(says(59, 1), client_order_id=late.client_order_id),
        SendingEntry(late.client_order_id),
        InDoubtEntry(late.client_order_id, sending_ended, None, False, t(61)),
        ReadEntry("execution/recover", day_after, blob("lookup-1"), day_after),
        LostEntry(late.client_order_id, 62, "the broker's whole order list omits it"),
        # A pause and then a take of the lease come next, so no entry before them is written again.
        PauseEntry(
            "fixture",
            "2026-09-30",
            datetime(2026, 9, 30, 19, 40, tzinfo=UTC),
            (CHAN, OTHER),
            "the run's stop is missing",
            (),
            True,
        ),
        # A take of the lease the crash left held, once it expired. The lost order has ended,
        # so no order is late.
        TakeoverEntry(
            '"7d793037a0760186574b0282f2f435e7"',
            4,
            "1" * 32 + "-0a1b2c3d4e5f6a7b",
            t(62),
            t(63) - timedelta(seconds=60),
            BlobRef(
                "runs/fixture/2026-10-01/execution/takeovers/20261001T194103.000000Z.json",
                sha256_of(b"takeover"),
            ),
            (),
        ),
        # Order 11's cancel, appended after entry 65 so no earlier entry is written again. Its
        # first answer is lost, the broker then refuses it, and a second cancel is confirmed.
        CancelEntry(names[10], "o-11", 1, 43),
        CancelAnswerEntry(names[10], 66, "the broker did not answer", None, False, t(67)),
        CancelRefusedEntry(
            names[10], 66, "the broker refused the cancel", b'{"status":"new"}', False, t(68)
        ),
        CancelEntry(names[10], "o-11", 2, 43),
        CancelledEntry(names[10], 69, Decimal(0), b'{"status":"canceled"}', False, t(70)),
        # A kill switch's cancels journaled done, appended after entry 70 so no earlier entry
        # is written again. It names the read of entry 62.
        SwitchDoneEntry('"5f1c0e9a2b7d4c3e8a6f0b1d2c3e4f5a"', t(71) - timedelta(seconds=30), 62),
        # Two clears, appended after entry 71 so no earlier entry is written again: one of the
        # unmatched record at entry 51 naming no release blob, and one of a strategy halt's
        # firing naming one. Neither moves the book.
        ClearEntry("51", None, "the deposit was the owner's own, read at the broker", BY),
        ClearEntry(
            "chan_bollinger/supervisor-unclean_stop-20261001T194000Z-1",
            "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
            "each position confirmed at the broker",
            BY,
        ),
        # A hold, appended after entry 73 so no earlier entry is written again. It names the halt
        # a book that differs from the broker wrote in the account's halts folder, and moves
        # nothing.
        HoldEntry(
            "execution-book_differs-20261001T194000Z-1",
            "the book and the broker differ, as the broker's read holds it: GLD is 0 at the broker",
        ),
        # A kill switch's cancel by the broker's id of the row entry 53 keeps as unmatched, and
        # the answer that settles it, appended after entry 74 so no earlier entry is written
        # again. It names the read of entry 62, and moves no order and no hold.
        RowCancelEntry("x-1", None, 62, 1, 62),
        RowCancelAnswerEntry(
            75, "settled", "found it cancelled", b'{"id":"x-1","status":"canceled"}', False, t(76)
        ),
        # A person's pull of the kill switch and its clear, then a strategy switched off and back
        # on, appended after entry 76 so no earlier entry is written again. #352 writes these, and
        # this release reads them first. None moves an order or the book.
        SwitchPullEntry(
            '"6a1d0b9c3e2f4a5b8c7d6e5f4a3b2c1d"', t(77) - timedelta(seconds=1), "a drill", BY
        ),
        SwitchClearEntry(
            '"6a1d0b9c3e2f4a5b8c7d6e5f4a3b2c1d"',
            t(77) - timedelta(seconds=1),
            "the drill is done, and no order rests",
            BY,
        ),
        StrategyOffEntry(
            CHAN,
            '"0e1f2a3b4c5d6e7f8a9b0c1d2e3f4a5b"',
            t(79) - timedelta(seconds=1),
            "a fault in its data",
            BY,
        ),
        StrategyOnEntry(
            CHAN,
            '"0e1f2a3b4c5d6e7f8a9b0c1d2e3f4a5b"',
            t(79) - timedelta(seconds=1),
            "its data is mended",
            BY,
        ),
        # A person's pull of the kill switch under a name, on a blob it created, and the clear of
        # that name, appended after entry 80 so no earlier entry is written again. #533 writes
        # these, and this release reads them first. Neither moves an order or the book.
        SwitchPullNamedEntry(
            '"7b2e0c9d4f3a5b6c8d7e6f5a4b3c2d1e"',
            t(81) - timedelta(seconds=1),
            "drill-a",
            "3c9a5e7f1b2d4c6e8a0b2c4d6e8f0a1b",
            True,
            "a drill",
            BY,
        ),
        SwitchClearNamedEntry(
            '"7b2e0c9d4f3a5b6c8d7e6f5a4b3c2d1e"',
            t(81) - timedelta(seconds=1),
            "drill-a",
            "3c9a5e7f1b2d4c6e8a0b2c4d6e8f0a1b",
            "the drill is done, and no order rests",
            BY,
        ),
        # A contract-suite run on the next day's decision at entry 57, which plans one
        # closing-auction order and sends none, and its end, appended after entry 82 so no
        # earlier entry is written again. Neither moves an order or the book.
        SuiteEntry(
            "fixture",
            "2026-10-02",
            suite_at,
            57,
            (dataclasses.replace(planned(1, 1, GLD, SUITE, at=suite_at), **on_close),),
            CHAN,
        ),
        SuiteEndEntry(83, False, "the run sent nothing"),
        # A breaker on the store released the halt it stored, the session's first release,
        # appended after entry 84 so no earlier entry is written again. `execution/breaker.py`
        # writes it. It moves no order or the book.
        BreakerReleaseEntry(
            "store",
            "fixture",
            "2026-10-02",
            1,
            t(85) - timedelta(seconds=90),
            None,
            "3 calls in a row failed, the last a lease read past its deadline; a journal read "
            "answered",
        ),
        # A person's confirmation of the fill entry 52 keeps as unmatched, after the switch-off
        # of the strategy whose book takes it, appended after entry 85 so no earlier entry is
        # written again. `ithildin fill confirm` writes it. It is the one
        # entry after the dispute but the fee that moves the book.
        StrategyOffEntry(
            CHAN,
            '"1f2a3b4c5d6e7f8a9b0c1d2e3f4a5b6c"',
            t(86) - timedelta(seconds=1),
            "a trade at the broker, confirmed at the next entry",
            BY,
        ),
        OutsideFillEntry(
            (52,),
            CHAN,
            "broker",
            86,
            sha256_of(b"the owner's confirmation"),
            "read at the broker as its own trade",
            BY,
        ),
        # What a later decision closes of the strategy that entry brings the fill into, one order
        # for each leg it holds, on that decision's own read of the broker, and the first of the
        # orders, which the gate refused as each release before #117 refused every such order.
        # Appended after entry 87 so no earlier entry is written again. #152's second pull
        # request writes the kind, and this release reads it first. None moves the book.
        ReadEntry("execution/send", close_at, blob("close-broker-read"), t(88)),
        CloseEntry(
            deployment="fixture",
            run="2026-10-05",
            decision_at=close_at,
            strategy=CHAN,
            fill=87,
            orders=closing,
            inputs={
                name: blob(f"close-{name}") for name in ("snapshot", "constraints", "valuation")
            },
            read=88,
            synced=88,
        ),
        IntentEntry(89, closing[0]),
        dataclasses.replace(
            says(91, 1, in_close, close_entry=89), client_order_id=closing[0].client_order_id
        ),
        # A registered sample's opening and its end, appended after entry 91 so no earlier entry
        # is written again. #914's command is to write the first, and the supervisor's
        # retiring check writes the second. Neither moves an order or the book.
        SampleOpenedEntry(
            "fixture-1",
            sha256_of(b"the registration"),
            CHAN,
            sha256_of(b"the decision path"),
            date(2026, 10, 6),
            b'{"max_gross":"1000"}',
            sha256_of(b"caps"),
            BY,
        ),
        SampleEndedEntry(92, "declared", "the owner declared its end"),
    ]
    return [(record, t(n)) for n, record in enumerate(records, start=1)]


# What an entry's body may hold of each enumeration, which #142's item 3 says
# never changes once a journal outside a test is opened: one renamed would make
# every old entry that holds it undecodable. A new member is added here.
FROZEN = {
    BrokerState: "working pending_cancel filled cancelled expired rejected unknown",
    FillBasis: "signal_close official_close quote",
    Limit: (
        "max_order_qty max_position max_gross max_open_orders max_net loss_stop moc_cutoff stop "
        "close_entry in_doubt position split"
    ),
    OrderType: "market market_on_close",
    RecordKind: "fee interest dividend deposit withdrawal other",
    StopState: "absent fired unreadable",
    TimeInForce: "day cls",
}


@pytest.mark.parametrize("kind", FROZEN, ids=lambda kind: kind.__name__)
def test_3_no_member_of_an_enumeration_an_entry_holds_is_renamed(kind: type) -> None:
    assert {member.value for member in kind} == set(FROZEN[kind].split()), (
        "none may be renamed or removed, and a new one is added above"
    )


def test_3_every_enumeration_an_entry_can_hold_is_frozen_above() -> None:
    found: set[type] = set()

    def look(hint: Any) -> None:
        hint = _strip(hint)
        for arg in get_args(hint):
            look(arg)
        if isinstance(hint, type) and issubclass(hint, Enum):
            found.add(hint)
        elif dataclasses.is_dataclass(hint):
            for inner in get_type_hints(hint, include_extras=True).values():
                look(inner)

    for kind in KINDS.values():
        look(kind)
    assert found == set(FROZEN)


def write_committed(into: Path) -> Journal:
    """Record `_committed()` into an empty folder, under the writer the committed bytes hold.

    The bytes test below and scripts/regenerate_journal_fixture.py both write through this
    one function, so the script writes what the test checks.
    """
    journal = Journal(FolderStore(into), FIXED, "0123456789abcdef" * 2)
    view = journal.view()
    for record, at in _committed():
        _, view = journal.record(view, record, at)
    return journal


def test_2_this_release_writes_the_committed_bytes_of_every_kind(tmp_path: Path) -> None:
    """After a merge appends an entry on both sides, scripts/regenerate_journal_fixture.py
    writes the committed folder again and checks that no entry `main` holds moves."""
    journal = write_committed(tmp_path)
    committed = sorted((ORDERS / "journal" / FIXED).iterdir())
    written = sorted((tmp_path / "journal" / FIXED).iterdir())
    assert [p.name for p in written] == [p.name for p in committed]
    for one, other in zip(written, committed, strict=True):
        assert one.read_bytes() == other.read_bytes(), other.name
    kinds = {record_of(entry).__class__ for entry in journal.read()}
    assert kinds == set(KINDS.values())


def test_2_the_committed_journal_replays_to_what_was_written_out_by_hand(tmp_path: Path) -> None:
    """`replay.json` was worked out by hand from the entries, and no test writes it."""
    expected = json.loads((ORDERS / "replay.json").read_text())
    afterwards = expected.pop("afterwards")
    shutil.copytree(ORDERS / "journal", tmp_path / "journal")
    journal = Journal(FolderStore(tmp_path), FIXED)
    whole = journal.view()
    # After the dispute come a fee that moves the cash, three entries that move nothing, a stop's
    # firing stored and cleared, and a plan of the next day whose one closing-auction order a
    # crash leaves sending and the recover after it gives up as lost. A pause moves nothing,
    # and a take of the lease that crash left held finds no order late. Order 11's cancel comes
    # next: an answer that settles nothing, a refusal, and a second cancel the broker confirms.
    # A kill switch's cancels journaled done come next, and move nothing. Two clears come next
    # and move nothing either, a hold comes next and moves nothing, and a cancel by the
    # broker's id of the unmatched order at entry 53 comes next, settled by its answer, and
    # ends no hold. A person's pull and clear of the kill switch, a strategy switched off and on,
    # a person's pull and clear of the switch by name, a suite run that sends nothing and its
    # end, and the store's breaker's first release of the session come next, and leave no pull
    # standing and move nothing. A second switch-off and a person's confirmation of the unmatched
    # fill at entry 52 come next, which moves the cash and one position. The fixture holds no
    # blob of the owner's, so the book halts on that entry in place of entry 52. The close of
    # what that strategy still holds comes next, with its first order, which the gate refuses,
    # and moves nothing. A registered sample's opening and its end come last and move nothing.
    # The clear of the unmatched record at entry 51 releases nothing, because the fixture holds
    # no hard caps, so the book still halts on it and says why.
    late, stood = afterwards["lost"]["order"], afterwards["cancelled"]["order"]
    assert {
        "through": whole.through.seq,
        "switched": [[tag, at.isoformat(), seq] for (tag, at), seq in whole.switched.items()],
        "clears": {firing: list(shas) for firing, shas in whole.clears.items()},
        "rows": [
            [seq, row.entry.broker_order_id, whole.rows_settled.get(seq)]
            for seq, row in whole.row_cancels.items()
        ],
        "holds": dict(whole.holds),
        "pulls": {name: list(seqs) for name, seqs in standing_pulls(whole.persons.items()).items()},
        "breaker_releases": [
            [seq, one.breaker, one.count] for seq, one in whole.breaker_releases.items()
        ],
        "outside_fills": [
            [seq, one.entry.strategy, [fill.fill_id for fill in one.fills]]
            for seq, one in whole.outside_fills.items()
        ],
        "closes": [
            [seq, one.strategy, one.fill, whole.orders[one.orders[0].client_order_id].state.value]
            for seq, one in whole.closes.items()
        ],
        "samples": [[seq, one.registration] for seq, one in whole.samples.items()],
        "sample_ends": [[seq, one.opened, one.cause] for seq, one in whole.sample_ends.items()],
        "open_sample": whole.open_sample,
        "positions": {
            strategy: {i: format(qty, "f") for i, qty in sorted(held.items())}
            for strategy, held in sorted(whole._positions.items())
        },
        "cash": format(whole._cash, "f"),
        "records": list(whole.records),
        "unmatched": [[one.seq, one.kind, one.name] for one in whole.unmatched],
        "lost": {
            "order": late,
            "state": whole.orders[late].state.value,
            "entries": " ".join(f"{e.seq}:{e.kind}" for e in whole.orders[late].entries),
        },
        "cancelled": {
            "order": stood,
            "state": whole.orders[stood].state.value,
            "entries": " ".join(f"{e.seq}:{e.kind}" for e in whole.orders[stood].entries),
        },
        "stop": {
            "standing": whole.stop.standing,
            "alone": [seq for seq, _ in whole.stop.alone],
            "covered": sorted(whole.stop.covered),
        },
    } == afterwards
    with pytest.raises(Halt) as halted:
        journal.replay()
    assert halted.value.reason == expected["dispute"]
    view = journal.view(through=expected["through"])
    book = view.book
    assert {
        "through": book.replayed_through,
        "dispute": halted.value.reason,
        "cash": format(book.cash, "f"),
        "positions": {
            strategy: {i: format(qty, "f") for i, qty in sorted(held.items())}
            for strategy, held in sorted(book.positions_by_strategy.items())
        },
        "open": {
            order.client_order_id: format(order.qty, "f")
            for _, orders in sorted(book.open_orders_by_strategy.items())
            for order in orders
        },
        "in_doubt": list(book.in_doubt),
        "orders": {
            name: {
                "state": order.state.value,
                "filled": format(order.filled, "f"),
                "broker": order.broker_order_id,
                "entries": " ".join(f"{e.seq}:{e.kind}" for e in order.entries),
            }
            for name, order in sorted(view.orders.items())
        },
        "fills": list(view.fills),
        "newest_sent_at": view.sent_at.isoformat(),
        "stop_alone": [seq for seq, _ in view.stop.alone],
    } == expected


# The SHA-256 of entries 1 to 65, each file's name and bytes in order. The script that writes
# the folder again refuses to move an entry the ref holds, and this pins them in CI as well,
# so a copy by hand that rewrites an old entry fails here. #351 moved it once, when
# `stop_cleared` at entry 56 gained `reason` and `by`, which the rules on kinds allowed
# because no journal outside a test held a `stop_cleared`. #152 moved it once more, when the
# verdict at entry 47 stopped naming entry 1 as the close that planned its order. A verdict now
# names a `close` or none, and no writer had ever named one.
FIRST_65 = "b694dd89a39a02447e0d734026f9ec954c056079a698f2429a67b24ed8ffddce"


def test_2_the_first_65_committed_entries_never_change() -> None:
    files = sorted((ORDERS / "journal" / FIXED).iterdir())[:65]
    assert files[-1].name == "000000000065.json"
    digest = hashlib.sha256()
    for one in files:
        digest.update(one.name.encode() + b"\0" + one.read_bytes() + b"\0")
    assert digest.hexdigest() == FIRST_65


def test_2_only_a_persons_kinds_are_kept_as_a_persons(tmp_path: Path) -> None:
    """The send's check for another writer lets through exactly what `View.persons` holds.

    `outside_fill` is a person's too, and moves the book, so that check halts on it.
    """
    shutil.copytree(ORDERS / "journal", tmp_path / "journal")
    journal = Journal(FolderStore(tmp_path), FIXED)
    expected = [e.seq for e in journal.read() if isinstance(record_of(e), PERSON_KINDS)]
    assert list(journal.view().persons) == expected
    assert OutsideFillEntry not in PERSON_KINDS
    assert {kind_of(record) for record in SAMPLES if isinstance(record, PERSON_KINDS)} == {
        "clear",
        "stop_cleared",
        "switch_pull",
        "switch_clear",
        "strategy_off",
        "strategy_on",
        "switch_pull_named",
        "switch_clear_named",
        "sample_opened",
    }
    # PR #538 is the pull request whose merge first reads both named kinds, so #533's writer
    # waits until every running release and the pin hold it.
    assert READERS["switch_pull_named"] == READERS["switch_clear_named"] == 538


def test_2_a_reading_taken_before_a_release_holds_no_release(tmp_path: Path) -> None:
    """A view the journal read before entry 85 keeps holding none, after the journal reads it.

    One `Journal` folds into state its views share, so a count of a session's releases from an
    earlier reading counts only what that reading saw.
    """
    shutil.copytree(ORDERS / "journal", tmp_path / "journal")
    folder = tmp_path / "journal" / FIXED
    for later in range(86, 94):
        (folder / f"{later:012d}.json").unlink()
    last = folder / "000000000085.json"
    body = last.read_bytes()
    last.unlink()
    journal = Journal(FolderStore(tmp_path), FIXED)
    before = journal.view()
    last.write_bytes(body)
    after = journal.view()
    assert (before.through.seq, after.through.seq) == (84, 85)
    assert list(after.breaker_releases) == [85]
    assert dict(before.breaker_releases) == {}


def test_2_the_committed_folder_holds_nothing_else() -> None:
    assert sorted(p.name for p in ORDERS.iterdir()) == ["journal", "replay.json"]
    assert [p.name for p in (ORDERS / "journal").iterdir()] == [FIXED]


def test_2_the_old_fixture_still_reads_and_its_replay_halts_on_its_kind(tmp_path: Path) -> None:
    shutil.copytree(
        Path(__file__).parent / "fixtures" / "journal" / "format-1", tmp_path, dirs_exist_ok=True
    )
    journal = Journal(FolderStore(tmp_path), "fixture")
    assert len(list(journal.read())) == 3
    with pytest.raises(Halt, match="entry 1 is of the kind 'fixture'"):
        journal.view()


def test_a_done_entry_that_names_no_read_halts_the_fold() -> None:
    """A `switch_done` stands on a read of the broker, so one naming any other entry halts."""
    journal = Journal(Memory(), ACCOUNT, WRITER)
    view = journal.view()
    _, view = journal.record(view, opening(), AT)
    with pytest.raises(Halt) as halted:
        journal.record(view, SwitchDoneEntry('"t"', AT, 1), AT)
    assert "names entry 1, which is no read before it" in halted.value.reason
