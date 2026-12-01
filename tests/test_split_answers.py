"""The listing of saved split answers, the record's check against it, and the save command.

#250 builds how two things hold for every answer a row of data/splits.csv is
read from: a saved answer and its entry are never replaced or deleted, and a
copy off the machine checked against its SHA-256 exists before any row cites
it. The command's tests run on Linux in CI, so the copy is a `FolderStore` and
the lock is a seam, apart from one test of `chflags` that runs on a Mac alone.
"""

from __future__ import annotations

import io
import os
import stat
import sys
from datetime import date
from pathlib import Path

import pytest

from ithildinruntime.adapters import FolderStore
from ithildinruntime.core import Halt, StoreUnavailable, load_sessions, sha256_of
from ithildinruntime.data import load_master
from ithildinruntime.data.split_answers import (
    ANSWERS,
    ANSWERS_HEADER,
    Answer,
    answer_lines,
    load_answers,
    parse_answers,
    secret_in,
)
from ithildinruntime.data.splits import HEADER, SPLITS, load_splits
from ithildinruntime.runtime import save_answer
from ithildinruntime.runtime.save_answer import COPY_PREFIX, Lock, main
from tests.support import splits as made

HEAD = ",".join(ANSWERS_HEADER)
SHA = made.SHA
GOOD = f"2026-11-27,a.json,a made-up call,2026-11-27T04:26Z,2026-11-27T04:28Z,{SHA}"


def listing(tmp_path: Path, *rows: str, head: str = HEAD) -> Path:
    path = tmp_path / "split_answers.csv"
    path.write_text("\n".join(["# a comment", head, *rows]) + "\n", encoding="utf-8")
    return path


# The listing


def test_the_tracked_listing_loads_and_lists_every_answer_a_row_cites() -> None:
    entries = load_answers().entries
    assert len(entries) == 10
    assert {e.date for e in entries} == {date(2026, 11, 27)}
    record = load_splits(master=load_master(), sessions=load_sessions())
    cited = {
        sha
        for row in record.rows
        for sha in row.read_from.split("sha256 ")[1:]
        for sha in [sha[:64]]
    }
    # The five rows cite 8 of the 10 files. The second 8-K's index and the hand-made
    # README.md are listed and cited by no row.
    assert len(cited) == 8
    assert cited <= load_answers().sha256s
    uncited = {e.name for e in entries if e.sha256 not in cited}
    assert uncited == {"0001171200-20-000310-index.htm", "README.md"}


def test_an_address_holding_a_comma_reads_back_whole(tmp_path: Path) -> None:
    (massive,) = [e for e in load_answers().entries if e.name.startswith("massive")]
    assert "ticker.any_of=GLD,USO,SPY,QQQ, limit 5000" in massive.address
    again = parse_answers(answer_lines(massive, header=True))
    assert again.entries == (massive,)


def test_a_fetch_time_to_the_minute_is_kept_as_written() -> None:
    (gld,) = [e for e in load_answers().entries if e.name == "alphavantage-splits-GLD.json"]
    assert (gld.fetched_from, gld.fetched_to) == ("2026-11-27T04:26Z", "2026-11-27T04:28Z")


@pytest.mark.parametrize(
    ("row", "said"),
    [
        (GOOD.replace("2026-11-27,a", "27/11/2026,a"), "which is no date"),
        (GOOD.replace("a.json", "a/b.json"), "not one part of a key"),
        (GOOD.replace("a.json", ".a.json"), "not one part of a key"),
        (GOOD.replace("a.json", "a.json.entry.csv"), "not one part of a key"),
        (GOOD.replace("a made-up call", ""), "address that is empty"),
        (GOOD.replace("a made-up call", "https://x.test/q?apikey=abc"), "'apikey'"),
        (GOOD.replace("a made-up call", "https://x.test/q?symbol=GLD&token=abc"), "'token'"),
        (GOOD.replace("a made-up call", "https://x.test/q?key=abc"), "'key'"),
        (GOOD.replace("a made-up call", "https://me:pw@x.test/q"), "a user and password"),
        (GOOD.replace("04:26Z", "04:26"), "no UTC instant"),
        (GOOD.replace("04:26Z", "04:26:00+00:00"), "no UTC instant"),
        (GOOD.replace("04:26Z", "04:26:00.5Z"), "no UTC instant"),
        (GOOD.replace("04:28Z", "04:25Z"), "before it starts"),
        (GOOD.replace("2026-11-27T04:26Z", "2026-11-26T23:59Z"), "not the UTC date"),
        (GOOD.replace(SHA, SHA.upper()), "not 64 lowercase hex digits"),
        (GOOD.replace(SHA, SHA[:63]), "not 64 lowercase hex digits"),
        (GOOD + ",more", "holds 7 fields, not 6"),
    ],
)
def test_each_check_refuses_an_entry_that_breaks_it_naming_the_line(
    tmp_path: Path, row: str, said: str
) -> None:
    with pytest.raises(Halt, match=r"split_answers\.csv line 4 ") as raised:
        load_answers(listing(tmp_path, GOOD.replace("a.json", "first.json"), row))
    assert said in raised.value.reason
    assert "every decision halts" in raised.value.reason


@pytest.mark.parametrize("second", ["a.json", "A.json"], ids=["same", "differs-in-case"])
def test_a_second_entry_of_one_key_is_refused(tmp_path: Path, second: str) -> None:
    with pytest.raises(Halt, match="line 4 is a second entry of 2026-11-27/"):
        load_answers(listing(tmp_path, GOOD, GOOD.replace("a.json", second)))


def test_one_answer_saved_under_two_names_is_two_entries(tmp_path: Path) -> None:
    assert len(load_answers(listing(tmp_path, GOOD, GOOD.replace("a.json", "b.json"))).entries) == 2


def test_a_listing_that_is_missing_empty_unreadable_or_misheaded_halts(tmp_path: Path) -> None:
    with pytest.raises(Halt, match="cannot be read"):
        load_answers(tmp_path / "gone.csv")
    path = tmp_path / "split_answers.csv"
    path.write_text("# only a comment\n")
    with pytest.raises(Halt, match="is empty"):
        load_answers(path)
    with pytest.raises(Halt, match="holds no entry"):
        load_answers(listing(tmp_path))
    with pytest.raises(Halt, match="has the header"):
        load_answers(listing(tmp_path, GOOD, head=HEAD.replace("fetched_to,", "")))
    path.write_bytes(b"\xff\xfe" + HEAD.encode())
    with pytest.raises(Halt, match="is not UTF-8"):
        load_answers(path)


@pytest.mark.parametrize(
    "address",
    [
        "Massive's GET /stocks/v1/splits with ticker.any_of=GLD,USO,SPY,QQQ",
        "https://www.sec.gov/Archives/edgar/data/1327068/000117120020000271/i20263_ex99-1.htm",
        "Alpha Vantage's SPLITS function for symbol GLD, read through the Alpha Vantage connector",
    ],
)
def test_an_address_with_no_secret_passes(address: str) -> None:
    assert secret_in(address) is None


def test_the_listing_is_beside_the_record_of_splits() -> None:
    assert ANSWERS.parent == SPLITS.parent and ANSWERS.name == "split_answers.csv"


# The record's check against the listing


def record_file(tmp_path: Path, *rows: str) -> Path:
    path = tmp_path / "splits.csv"
    path.write_text("\n".join([",".join(HEADER), *rows]) + "\n", encoding="utf-8")
    return path


COVERED = "2026-11-27,covered,GLD,2026-10-30,2026-11-19,,,,two lists {}"
SPLIT = "2026-11-27,split,USO,2020-04-29,,1,8,2020-04-22T13:30:00Z,a filing {}"
WITHDRAWN = "2026-11-28,withdrawn,USO,2020-04-29,,,,,the filing named another fund{}"
OTHER = sha256_of(b"an answer nobody copied")


def load(path: Path, answers: Path) -> None:
    load_splits(path, master=load_master(), sessions=load_sessions(), answers=answers)


def test_rows_citing_listed_answers_load(tmp_path: Path) -> None:
    answers = listing(tmp_path, GOOD)
    cite = f"at sha256 {SHA}"
    load(record_file(tmp_path, COVERED.format(cite), SPLIT.format(cite)), answers)
    # A withdrawn row may cite nothing, and may cite a listed answer.
    load(record_file(tmp_path, SPLIT.format(cite), WITHDRAWN.format("")), answers)
    load(record_file(tmp_path, SPLIT.format(cite), WITHDRAWN.format(f" {cite}")), answers)


@pytest.mark.parametrize(
    ("rows", "said"),
    [
        ((COVERED.format("seen"),), "is a covered row that cites no SHA-256"),
        ((SPLIT.format("filed"),), "is a split row that cites no SHA-256"),
        ((SPLIT.format(f"at sha256 {OTHER}"),), f"cites sha256 {OTHER}, which split_answers"),
        (
            (SPLIT.format(f"at sha256 {SHA}"), WITHDRAWN.format(f" at sha256 {OTHER}")),
            f"cites sha256 {OTHER}",
        ),
        ((SPLIT.format(f"at SHA-256 {SHA}"),), "not written `sha256 <64 lowercase hex digits>`"),
        ((SPLIT.format(f"at sha256 {SHA.upper()}"),), "not written `sha256"),
        ((SPLIT.format(f"at sha256 {SHA}0"),), "a run of 65 hex digits"),
        ((SPLIT.format(f"at sha256 {SHA} and {OTHER}"),), "not written `sha256"),
    ],
    ids=[
        "covered-citing-none",
        "split-citing-none",
        "split-citing-unlisted",
        "withdrawn-citing-unlisted",
        "another-spelling",
        "upper-case",
        "too-long",
        "a-second-hash-uncited",
    ],
)
def test_a_row_whose_citations_the_listing_cannot_hold_halts_naming_it(
    tmp_path: Path, rows: tuple[str, ...], said: str
) -> None:
    with pytest.raises(Halt) as raised:
        load(record_file(tmp_path, *rows), listing(tmp_path, GOOD))
    assert f"splits.csv line {len(rows) + 1} " in raised.value.reason
    assert said in raised.value.reason
    assert "every decision halts" in raised.value.reason


def test_a_fault_in_the_listing_halts_the_record(tmp_path: Path) -> None:
    rows = record_file(tmp_path, COVERED.format(f"at sha256 {SHA}"))
    with pytest.raises(Halt, match="gone.csv cannot be read"):
        load(rows, tmp_path / "gone.csv")
    with pytest.raises(Halt, match="split_answers.csv line 3 holds the SHA-256"):
        load(rows, listing(tmp_path, GOOD.replace(SHA, SHA.upper())))


# The command


class Locks(Lock):
    """A lock that only remembers, so the command's tests run on Linux."""

    def __init__(self) -> None:
        self.held: set[Path] = set()
        self.calls = 0
        super().__init__(self._lock, lambda path: path in self.held)

    def _lock(self, path: Path) -> None:
        self.calls += 1
        self.held.add(path)


class Flaky(FolderStore):
    """A copy that refuses its first `fails` creates as no answer, as a lost call would."""

    def __init__(self, root: Path, fails: int) -> None:
        super().__init__(root)
        self.fails = fails

    def create(self, key: str, data: bytes, sha256: str) -> str:
        if self.fails:
            self.fails -= 1
            raise StoreUnavailable(key, "no answer")
        return super().create(key, data, sha256)


class World:
    def __init__(self, tmp_path: Path) -> None:
        self.file = tmp_path / "fetched" / "answer.json"
        self.file.parent.mkdir()
        self.file.write_bytes(b'{"symbol":"GLD","data":[]}')
        self.folder = tmp_path / "splits"
        self.copy_root = tmp_path / "copy"
        self.listing = tmp_path / "split_answers.csv"
        self.listing.write_text(
            answer_lines(
                Answer(date(2026, 11, 27), "old.json", "x", *["2026-11-27T04:26Z"] * 2, SHA),
                header=True,
            ),
            encoding="utf-8",
        )
        self.locks = Locks()
        self.err = io.StringIO()
        self.out = io.StringIO()

    def args(self, **changes: str) -> list[str]:
        given = {
            "--file": str(self.file),
            "--address": "Alpha Vantage's SPLITS function for symbol GLD, via its connector",
            "--fetched-from": "2026-11-29T15:02:07Z",
            "--bucket": "made-up-bucket",
        } | changes
        return [part for pair in given.items() for part in pair]

    def run(self, copy: FolderStore | None = None, **changes: str) -> int:
        self.err, self.out = io.StringIO(), io.StringIO()
        return main(
            self.args(**changes),
            folder=self.folder,
            copy=copy if copy is not None else FolderStore(self.copy_root),
            listing=self.listing,
            lock=self.locks,
            out=self.out,
            err=self.err,
        )

    @property
    def data(self) -> bytes:
        return self.file.read_bytes()

    @property
    def key(self) -> str:
        return "2026-11-29/answer.json"

    def saved(self) -> Path:
        return self.folder / "2026-11-29" / "answer.json"

    def copied(self, suffix: str = "") -> Path:
        return self.copy_root.joinpath(*(COPY_PREFIX + self.key + suffix).split("/"))


def test_one_run_saves_locks_copies_and_lists_the_answer(tmp_path: Path) -> None:
    world = World(tmp_path)
    before = world.listing.read_text()
    assert world.run() == 0, world.err.getvalue()
    assert world.saved().read_bytes() == world.data
    assert world.locks.held == {world.saved()}
    assert world.copied().read_bytes() == world.data
    entry = Answer(
        date(2026, 11, 29),
        "answer.json",
        "Alpha Vantage's SPLITS function for symbol GLD, via its connector",
        "2026-11-29T15:02:07Z",
        "2026-11-29T15:02:07Z",
        sha256_of(world.data),
    )
    assert world.copied(".entry.csv").read_text() == answer_lines(entry, header=True)
    # The listing gains one line and keeps every byte it held.
    assert world.listing.read_text() == before + answer_lines(entry)
    assert load_answers(world.listing).entries[-1] == entry
    assert world.err.getvalue() == ""
    assert f"saved {world.key} at sha256 {entry.sha256}" in world.out.getvalue()


def test_a_second_run_with_the_same_file_finds_every_step_done(tmp_path: Path) -> None:
    world = World(tmp_path)
    assert world.run() == 0
    after = world.listing.read_bytes()
    assert world.run() == 0, world.err.getvalue()
    assert world.listing.read_bytes() == after
    said = world.out.getvalue()
    assert said.count("already held") == 3 and "already locked" in said
    assert "already listed" in said and world.locks.calls == 1


@pytest.mark.parametrize("fails", [1, 2], ids=["the-copy", "the-entrys-copy"])
def test_a_run_stopped_at_the_copy_is_finished_by_the_next(tmp_path: Path, fails: int) -> None:
    world = World(tmp_path)
    before = world.listing.read_bytes()
    flaky = Flaky(world.copy_root, fails)
    if fails == 2:
        # The copy lands and its answer is lost, so a rerun meets it as existing.
        flaky.fails = 0
        FolderStore(world.copy_root).create(
            COPY_PREFIX + world.key, world.data, sha256_of(world.data)
        )
        flaky.fails = 1
    assert world.run(copy=flaky) == 1
    assert (
        "StoreUnavailable" in world.err.getvalue()
        and "Run the command again" in world.err.getvalue()
    )
    # Nothing is listed before the copy and the entry's copy are read back.
    assert world.listing.read_bytes() == before
    assert world.saved().read_bytes() == world.data and world.locks.held == {world.saved()}
    assert world.run() == 0, world.err.getvalue()
    assert world.copied(".entry.csv").exists()
    assert load_answers(world.listing).entries[-1].name == "answer.json"


def test_a_saved_file_found_unlocked_is_locked(tmp_path: Path) -> None:
    world = World(tmp_path)
    FolderStore(world.folder).create(world.key, world.data, sha256_of(world.data))
    assert world.run() == 0
    assert "the saved file already held" in world.out.getvalue()
    assert world.locks.held == {world.saved()}


def test_a_deleted_copy_is_written_again(tmp_path: Path) -> None:
    world = World(tmp_path)
    assert world.run() == 0
    world.copied().unlink()
    assert world.run() == 0
    assert world.copied().read_bytes() == world.data
    assert "the copy written" in world.out.getvalue()


def test_a_lock_that_does_not_take_refuses_before_the_copy(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.locks = Locks()
    world.locks.lock = lambda path: None
    assert world.run() == 1
    assert "reads as unlocked after its lock" in world.err.getvalue()
    assert not world.copy_root.exists() or not world.copied().exists()


def _write_over(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


@pytest.mark.parametrize("where", ["saved", "copy", "entry"])
def test_a_key_holding_other_bytes_refuses_and_is_never_written_over(
    tmp_path: Path, where: str
) -> None:
    world = World(tmp_path)
    before = world.listing.read_bytes()
    other = b"another answer"
    target = {
        "saved": world.saved(),
        "copy": world.copied(),
        "entry": world.copied(".entry.csv"),
    }[where]
    FolderStore(world.copy_root)
    _write_over(target, other)
    assert world.run() == 1
    said = world.err.getvalue()
    assert "is never written over" in said and "2026-11-29/answer.json" in said
    assert target.read_bytes() == other
    assert world.listing.read_bytes() == before
    if where == "saved":
        assert not world.copied().exists() and world.locks.held == set()


def test_a_listed_key_with_other_values_refuses_before_any_write(tmp_path: Path) -> None:
    world = World(tmp_path)
    assert world.run() == 0
    world.file.write_bytes(b"a later answer under the same name")
    saved = world.saved().read_bytes()
    assert world.run(**{"--fetched-from": "2026-11-29T16:00:00Z"}) == 1
    assert "already lists 2026-11-29/answer.json with other values" in world.err.getvalue()
    assert world.saved().read_bytes() == saved


def test_a_name_differing_only_in_case_from_a_listed_one_refuses(tmp_path: Path) -> None:
    world = World(tmp_path)
    assert world.run() == 0
    assert world.run(**{"--name": "ANSWER.json"}) == 1
    assert "already lists 2026-11-29/answer.json" in world.err.getvalue()


@pytest.mark.parametrize(
    ("changes", "said"),
    [
        ({"--address": "https://www.alphavantage.co/query?function=SPLITS&apikey=K"}, "'apikey'"),
        ({"--name": "../escape.json"}, "not one part of a key"),
        ({"--fetched-from": "2026-11-29 15:02"}, "no UTC instant"),
        ({"--fetched-to": "2026-11-29T15:00:00Z"}, "before it starts"),
        ({"--file": "gone.json"}, "FileNotFoundError"),
    ],
)
def test_a_refused_entry_writes_nothing_anywhere(
    tmp_path: Path, changes: dict[str, str], said: str
) -> None:
    world = World(tmp_path)
    before = world.listing.read_bytes()
    assert world.run(**changes) == 1
    assert said in world.err.getvalue()
    assert world.err.getvalue().count("\n") == 1
    assert not world.saved().exists() and not world.copied().exists()
    assert world.listing.read_bytes() == before


def test_a_refusal_names_no_folder_of_the_machine(tmp_path: Path) -> None:
    world = World(tmp_path)
    _write_over(world.saved(), b"another answer")
    assert world.run() == 1
    assert str(tmp_path) not in world.err.getvalue()
    assert world.err.getvalue().startswith("save_answer: ")


def test_a_listing_with_no_last_new_line_refuses_the_entry(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.listing.write_text(world.listing.read_text().rstrip("\n"))
    assert world.run() == 1
    assert "does not end in a new line" in world.err.getvalue()


def test_a_bad_listing_refuses_before_any_write(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.listing.write_text(HEAD + "\nnot,an,entry\n")
    assert world.run() == 1
    assert "holds 3 fields, not 6" in world.err.getvalue()
    assert not world.saved().exists()


def test_without_chflags_the_lock_refuses(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delattr(os, "chflags", raising=False)
    path = tmp_path / "file"
    path.write_bytes(b"x")
    with pytest.raises(Halt, match="no chflags"):
        save_answer.chflags_lock.lock(path)


@pytest.mark.skipif(sys.platform != "darwin", reason="chflags uchg is macOS's alone")
def test_on_a_mac_the_lock_refuses_a_write_a_rename_over_and_a_delete(tmp_path: Path) -> None:
    path = tmp_path / "saved"
    path.write_bytes(b"an answer")
    lock = save_answer.chflags_lock
    assert not lock.locked(path)
    lock.lock(path)
    try:
        assert lock.locked(path)
        with pytest.raises(PermissionError):
            path.write_bytes(b"another")
        other = tmp_path / "other"
        other.write_bytes(b"another")
        with pytest.raises(PermissionError):
            os.replace(other, path)
        with pytest.raises(PermissionError):
            path.unlink()
        assert path.read_bytes() == b"an answer"
    finally:
        os.chflags(path, os.stat(path).st_flags & ~stat.UF_IMMUTABLE)
