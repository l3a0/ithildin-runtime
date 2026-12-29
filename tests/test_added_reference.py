"""The reference rows a strategy bundle adds, `data/added.py`, for #953.

Every row here is made up. `ZZZ` is an instrument the image's files do not name.
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import date

import pytest

from ithildinruntime.core import (
    DAILY,
    Halt,
    InstrumentId,
    SplitsRead,
    load_sessions,
)
from ithildinruntime.data import load_master, load_price_kinds
from ithildinruntime.data.added import load_reference
from ithildinruntime.data.split_answers import load_answers
from ithildinruntime.data.splits import SPLITS, load_splits, split_halts
from tests.support.gates import snapshot

SESSIONS = load_sessions()
ZZZ = InstrumentId("ZZZ")
SHA = "ab" * 32
SECRET = "zebra_7731"
MASTER = f"added,id,ticker,first_session,last_session\n2026-12-01,{ZZZ},ZED,2020-01-02,\n"
KINDS = (
    "added,source,first_session,last_session,price_kind,venues,delay,volume_counted,read_from\n"
    "2026-12-01,made-up:zed,2020-01-02,2026-11-30,official close,consolidated,none,shares,a page\n"
)
ANSWER = (
    "date,name,address,fetched_from,fetched_to,sha256\n"
    f"2026-12-01,zed.json,a page,2026-12-01T10:00Z,2026-12-01T10:00Z,{SHA}\n"
)
RECORD = (
    "added,kind,instrument,first_session,last_session,new_shares,old_shares,known_at,read_from\n"
    f"2026-12-01,covered,{ZZZ},2026-01-02,2026-11-20,,,,made up at sha256 {SHA}\n"
    f"2026-12-01,split,{ZZZ},2026-06-01,,2,1,2026-05-01T12:00:00+00:00,made up at sha256 {SHA}\n"
)
WHOLE = {
    "reference/security_master.csv": MASTER,
    "reference/price_kinds.csv": KINDS,
    "reference/split_answers.csv": ANSWER,
    "reference/splits.csv": RECORD,
}


def test_each_file_s_rows_follow_the_image_s_and_change_none() -> None:
    ours = load_master(), load_price_kinds()
    record = load_splits(master=ours[0], sessions=SESSIONS)
    found = load_reference(WHOLE, SESSIONS)
    assert found.master.rows[: len(ours[0].rows)] == ours[0].rows
    assert found.kinds.rows[: len(ours[1].rows)] == ours[1].rows
    assert found.splits.rows[: len(record.rows)] == record.rows
    assert found.master.ticker(ZZZ, date(2026, 12, 1)) == "ZED"
    assert found.kinds.kind("made-up:zed", date(2026, 1, 5)).price_kind == "official close"
    assert found.splits.covered_from(ZZZ) == date(2026, 1, 2)
    for one in {row.id for row in ours[0].rows}:
        assert found.splits.covered_from(one) == record.covered_from(one)


def test_with_no_rows_added_every_table_and_the_record_s_hash_is_the_image_s() -> None:
    found = load_reference({}, SESSIONS)
    assert found.master == load_master() and found.kinds == load_price_kinds()
    assert found.splits == load_splits(master=load_master(), sessions=SESSIONS)
    assert found.splits.sha256 == hashlib.sha256(SPLITS.read_bytes()).hexdigest()


def test_the_record_s_hash_covers_both_files_in_a_fixed_order() -> None:
    ours = hashlib.sha256(SPLITS.read_bytes()).hexdigest()
    theirs = hashlib.sha256(RECORD.encode()).hexdigest()
    found = load_reference(WHOLE, SESSIONS).splits.sha256
    assert found == hashlib.sha256(f"{ours} {theirs}".encode()).hexdigest()
    edited = WHOLE | {"reference/splits.csv": "# a note\n" + RECORD}
    assert load_reference(edited, SESSIONS).splits.sha256 not in (found, ours)


def test_a_row_may_cite_an_answer_the_image_s_listing_holds() -> None:
    listed = load_answers().entries[0].sha256
    added = {k: v for k, v in WHOLE.items() if k != "reference/split_answers.csv"}
    added["reference/splits.csv"] = RECORD.replace(SHA, listed)
    load_reference(added, SESSIONS)


HELD = load_answers().entries[0]
# One whose name in the image's listing holds a capital, which a bundle's may write without.
CAPITAL = next(e for e in load_answers().entries if e.name != e.name.lower())
THEIRS = load_splits(master=load_master(), sessions=SESSIONS).rows[0].instrument


@pytest.mark.parametrize(
    ("path", "text", "said"),
    [
        # A key the image's own file holds
        (
            "reference/security_master.csv",
            MASTER + MASTER.splitlines()[1].replace("ZZZ", "GLD"),
            "has its entry 2 on an instrument the image's own file holds",
        ),
        (
            "reference/price_kinds.csv",
            KINDS.replace("made-up:zed", load_price_kinds().rows[0].source),
            "has its entry 1 on a source the image's own file holds",
        ),
        (
            "reference/split_answers.csv",
            ANSWER.replace("2026-12-01", HELD.date.isoformat()).replace(
                "zed.json", HELD.name.upper()
            ),
            "has its entry 1 on a date and name the image's own file holds",
        ),
        (
            "reference/split_answers.csv",
            ANSWER.replace("2026-12-01", CAPITAL.date.isoformat()).replace(
                "zed.json", CAPITAL.name.lower()
            ),
            "has its entry 1 on a date and name the image's own file holds",
        ),
        (
            "reference/splits.csv",
            RECORD.replace(ZZZ, THEIRS),
            "has its entry 1 on an instrument the image's own file holds",
        ),
        # A fault its loader finds, whose words stay out
        (
            "reference/security_master.csv",
            MASTER.replace("2020-01-02", SECRET),
            "security_master.csv is refused at row 1 by data.reference.parse_master",
        ),
        (
            "reference/price_kinds.csv",
            KINDS.replace("2020-01-02", SECRET),
            "price_kinds.csv is refused at row 1 by data.reference.parse_price_kinds",
        ),
        (
            "reference/split_answers.csv",
            ANSWER.replace(SHA, SECRET),
            "split_answers.csv is refused at line 2 by data.split_answers.parse_answers",
        ),
        (
            "reference/splits.csv",
            RECORD.replace("covered", SECRET),
            "splits.csv is refused at line 2 by data.splits.parse_splits",
        ),
        ("reference/splits.csv", RECORD.replace(SHA, "cd" * 32), "splits.csv is refused"),
        ("reference/splits.csv", "", "splits.csv is refused"),
        ("reference/other.csv", SECRET, "reference files nowhere"),
    ],
)
def test_each_fault_in_an_added_file_halts_and_quotes_none_of_it(path, text, said) -> None:
    with pytest.raises(Halt) as halted:
        load_reference(WHOLE | {path: text}, SESSIONS)
    reason = halted.value.reason
    assert said in reason and SECRET not in reason and "\n" not in reason


def test_a_halt_on_a_recorded_split_names_the_file_its_line_is_in() -> None:
    day = date(2026, 6, 2)
    held = snapshot({ZZZ: 10}, at=SESSIONS.session(day).close, day=day)
    known = load_reference(WHOLE, SESSIONS).splits.known(ZZZ, held.decision_at)

    def reasons(rows) -> list[str]:
        read = SplitsRead(sha256=SHA, rows={ZZZ: rows}, covered_from={}, pairs=())
        return split_halts(replace(held, splits=read), day)

    assert held.bars[ZZZ][DAILY], "the decision reads a bar the split does not reach"
    (theirs,) = reasons(known)
    assert "at the bundle's reference/splits.csv line 3, and" in theirs
    (ours,) = reasons(tuple(replace(r, read_from="made up") for r in known))
    assert "at data/splits.csv line 3, and" in ours
