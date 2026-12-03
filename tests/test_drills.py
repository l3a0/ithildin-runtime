"""`ithildin drill record`: a drill's record, its key, its format and the rows it may name.

Each command runs against a store in memory and a caller named by a fixed ARN,
so nothing here reaches AWS. docs/halts-and-drills.md is read for each row a
drill names, so a renamed row or a moved gate fails here before a record names
a row no gate reads.
"""

from __future__ import annotations

import io
import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ithildinruntime.core import (
    DRILL_RECORD_FORMAT,
    DRILLS,
    DrillRecord,
    decode,
    drill_record_key,
    encode,
    release_pin_key,
)
from ithildinruntime.runtime import ithildin
from ithildinruntime.runtime.ithildin.clears import Tools
from tests.support.journals import BY, Memory

DOC = Path(__file__).resolve().parents[1] / "docs" / "halts-and-drills.md"
NOW = datetime(2026, 12, 3, 22, 0, tzinfo=UTC)
DIGEST = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64


class Hub:
    def merge_commit(self, pull_request: int) -> str | None:
        raise AssertionError("a drill's record runs no release check")

    def contains(self, commit: str, reader: str) -> bool:
        raise AssertionError("a drill's record runs no release check")


def pinned(digest: object = DIGEST) -> Memory:
    store = Memory()
    store.blobs[release_pin_key()] = json.dumps({"digest": digest}).encode()
    store._keys = sorted(store.blobs)
    return store


def run(store: Memory, *argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    made = Tools(store, lambda: BY, Hub(), lambda: NOW)
    code = ithildin.main(list(argv), tools=lambda _: made, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def record(drill: str, *more: str) -> list[str]:
    return ["drill", "record", "--account", "shadow1", "--drill", drill, *more]


def stored(store: Memory, drill: str) -> DrillRecord:
    return decode(store.blobs[drill_record_key(drill, NOW)], DrillRecord)


def _rows() -> set[tuple[str, str]]:
    """Each row of the doc's tables, by its first cell and its last, the gate."""
    found = set()
    for line in DOC.read_text().splitlines():
        if line.startswith("| ") and not line.startswith("| ---"):
            cells = [cell.strip() for cell in line.strip().strip("|").split(" | ")]
            found.add((cells[0], cells[-1]))
    return found


@pytest.mark.parametrize("drill", sorted(DRILLS))
def test_each_drill_names_a_row_the_doc_holds_with_its_gate(drill: str) -> None:
    row = DRILLS[drill]
    assert (row.row, row.gate) in _rows(), f"{row.row!r} with gate {row.gate!r} is no row"
    assert re.fullmatch(r"[a-z]+(-[a-z]+)*", drill)


def test_a_drill_that_held_is_recorded_on_the_pins_digest() -> None:
    store = pinned()
    code, out, err = run(store, *record("absent-switch", "--outcome", "held", "--note", "no blob"))
    assert (code, err) == (0, "")
    made = stored(store, "absent-switch")
    assert made == DrillRecord(
        DRILL_RECORD_FORMAT,
        "absent-switch",
        "An absent switch",
        "paper",
        "shadow",
        DIGEST,
        NOW,
        True,
        None,
        None,
        BY,
        "no blob",
    )
    assert decode(encode(made), DrillRecord) == made
    assert f"drills/absent-switch/20261203T220000.000000Z.json: the outcome held, on {DIGEST}" in (
        out
    )


def test_a_drill_that_failed_and_a_push_that_never_came_are_recorded_so() -> None:
    store = pinned()
    argv = record("supervisor-restarted", "--outcome", "failed", "--push", "missing")
    code, out, _ = run(store, *argv, "--note", "no page")
    assert code == 0
    made = stored(store, "supervisor-restarted")
    assert (made.held, made.push, made.email) == (False, False, None)
    assert "the outcome did not hold, the push did not arrive" in out


def test_a_named_digest_stands_in_for_the_pin() -> None:
    store = pinned(digest=None)
    argv = record("push-topic", "--outcome", "held", "--push", "arrived", "--digest", OTHER)
    code, _, err = run(store, *argv, "--note", "arrived on shadow's topic")
    assert (code, err) == (0, "")
    assert stored(store, "push-topic").digest == OTHER


@pytest.mark.parametrize(
    ("argv", "said"),
    [
        (record("no-such", "--outcome", "held"), "names no drill this tool records"),
        (record("push-topic", "--outcome", "held"), "sends a page, so give --push"),
        (record("absent-switch", "--outcome", "held", "--push", "arrived"), "sends no page"),
        (
            record("push-topic", "--outcome", "held", "--push", "arrived", "--email", "arrived"),
            ("sends no page that --email"),
        ),
        (record("absent-switch", "--outcome", "held", "--digest", "sha256:AB"), "is no digest"),
    ],
)
def test_a_record_that_would_mislead_is_refused_and_nothing_is_written(
    argv: list[str], said: str
) -> None:
    store = pinned()
    code, out, err = run(store, *argv, "--note", "what it showed")
    assert code == ithildin.REFUSED and out == "" and said in err
    assert not any(key.startswith("drills/") for key in store.blobs)


def test_a_blank_note_and_a_pin_with_no_digest_are_refused() -> None:
    code, _, err = run(pinned(), *record("absent-switch", "--outcome", "held", "--note", "  "))
    assert code == ithildin.REFUSED and "--note says nothing" in err
    store = pinned(digest=None)
    code, _, err = run(store, *record("absent-switch", "--outcome", "held", "--note", "x"))
    assert code == ithildin.REFUSED and "names no digest" in err
    assert not any(key.startswith("drills/") for key in store.blobs)


def test_a_record_is_never_written_over() -> None:
    store = pinned()
    argv = record("absent-switch", "--outcome", "failed", "--note", "a blob came back")
    assert run(store, *argv)[0] == 0
    code, _, err = run(store, *record("absent-switch", "--outcome", "held", "--note", "x"))
    assert code == ithildin.REFUSED and "already holds a record" in err
    assert stored(store, "absent-switch").held is False


def test_an_outcome_other_than_held_or_failed_is_a_usage_error() -> None:
    code, _, err = run(pinned(), *record("absent-switch", "--outcome", "passed", "--note", "x"))
    assert code == ithildin.USAGE and "--outcome" in err
