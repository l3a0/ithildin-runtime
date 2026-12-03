"""The listing of saved split answers, the record's check against it, and the save command.

#250 builds how two things hold for every answer a row of data/splits.csv is
read from: a saved answer and its entry are never replaced or deleted, and a
copy off the machine checked against its SHA-256 exists before any row cites
it as `sha256 <64 lowercase hex digits>`. The command's tests run on Linux in
CI, so the copy is a `FolderStore` and the lock is a seam, apart from one test
of `chflags` that runs on a Mac alone.
"""

from __future__ import annotations

import base64
import fcntl
import io
import os
import stat
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from ithildinruntime.adapters import FolderStore
from ithildinruntime.core import (
    BlobRef,
    Halt,
    StoredBlob,
    StoreUnavailable,
    load_sessions,
    sha256_of,
)
from ithildinruntime.data import load_master
from ithildinruntime.data.split_answers import (
    ANSWERS,
    ANSWERS_HEADER,
    Answer,
    answer_lines,
    load_answers,
    parse_answers,
    refuse_public,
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
    assert len(entries) == 15
    assert {e.date for e in entries} == {date(2026, 11, 27), date(2026, 12, 3)}
    record = load_splits(master=load_master(), sessions=load_sessions())
    cited = {
        sha
        for row in record.rows
        for sha in row.read_from.split("sha256 ")[1:]
        for sha in [sha[:64]]
    }
    # The nine rows cite 12 SHA-256s, which name 13 of the 15 files, because Massive's
    # answers of 2026-11-27 and 2026-12-03 hold the same bytes. The second 8-K's index and
    # the hand-made README.md are listed and cited by no row.
    assert len(cited) == 12
    assert cited <= load_answers().sha256s
    uncited = {e.name for e in entries if e.sha256 not in cited}
    assert uncited == {"0001171200-20-000310-index.htm", "README.md"}


def test_an_address_holding_a_comma_reads_back_whole(tmp_path: Path) -> None:
    found = [e for e in load_answers().entries if e.name.startswith("massive")]
    assert [e.date for e in found] == [date(2026, 11, 27), date(2026, 12, 3)]
    for massive in found:
        assert "ticker.any_of=GLD,USO,SPY,QQQ, limit 5000" in massive.address
        again = parse_answers(answer_lines(massive, header=True))
        assert again.entries == (massive,)


def test_a_fetch_time_to_the_minute_is_kept_as_written() -> None:
    (gld,) = [
        e
        for e in load_answers().entries
        if e.name == "alphavantage-splits-GLD.json" and e.date == date(2026, 11, 27)
    ]
    assert (gld.fetched_from, gld.fetched_to) == ("2026-11-27T04:26Z", "2026-11-27T04:28Z")


@pytest.mark.parametrize(
    ("row", "said"),
    [
        (GOOD.replace("2026-11-27,a", "27/11/2026,a"), "which is no date"),
        (GOOD.replace("a.json", "a/b.json"), "not one part of a key"),
        (GOOD.replace("a.json", ".a.json"), "not one part of a key"),
        (GOOD.replace("a.json", "a.json.entry.csv"), "not one part of a key"),
        (GOOD.replace("a made-up call", ""), "address that is empty"),
        (GOOD.replace("a made-up call", '"a\tcall"'), "does not print"),
        (GOOD.replace("04:26Z", "04:26"), "no UTC instant"),
        (GOOD.replace("04:26Z", "04:26:00+00:00"), "no UTC instant"),
        (GOOD.replace("04:26Z", "04:26:00.5Z"), "no UTC instant"),
        (GOOD.replace("04:28Z", "04:25Z"), "before it starts"),
        (GOOD.replace("2026-11-27T04:26Z", "2026-11-26T23:59Z"), "not the UTC date"),
        (GOOD.replace(SHA, SHA.upper()), "not 64 lowercase hex digits"),
        (GOOD.replace(SHA, SHA[:63]), "not 64 lowercase hex digits"),
        (GOOD + ",more", "holds 7 fields, not 6"),
        (GOOD.replace("a made-up call", '"' + "a" * 200_000 + '"'), "cannot be read as one row"),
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
    with pytest.raises(Halt, match="is empty.*every decision halts"):
        load_answers(path)
    with pytest.raises(Halt, match="holds no entry.*every decision halts"):
        load_answers(listing(tmp_path))
    with pytest.raises(Halt, match="has the header"):
        load_answers(listing(tmp_path, GOOD, head=HEAD.replace("fetched_to,", "")))
    with pytest.raises(Halt, match="line 2 cannot be read as one row"):
        load_answers(listing(tmp_path, GOOD, head='"' + "a" * 200_000 + '"'))
    path.write_bytes(b"\xff\xfe" + HEAD.encode())
    with pytest.raises(Halt, match="is not UTF-8"):
        load_answers(path)


# What a public listing never holds, which the command and a test of the tracked file check


@pytest.mark.parametrize(
    ("address", "said"),
    [
        ("https://www.alphavantage.co/query?function=SPLITS&apikey=K1", "'apikey'"),
        ("https://www.alphavantage.co/query?function=SPLITS&APIKEY=K1", "'APIKEY'"),
        ("https://api.massive.com/stocks/v1/splits?apiKey=K1", "'apiKey'"),
        ("Massive's GET /stocks/v1/splits with apiKey K1K1", "'apiKey'"),
        ("https://x.test/q?apikey%3DK1", "'apikey'"),
        ("https://x.test/q?symbol=GLD&token=abc", "'token'"),
        ("https://x.test/q?access_token=abc", "'access_token'"),
        ("https://x.test/q?key=abc", "'key'"),
        ("https://x.test/q?access_key=abc", "'access_key'"),
        ("https://x.test/q?client_secret=abc", "'client_secret'"),
        ("https://x.test/q?secret=abc", "'secret'"),
        ("https://x.test/q?password=abc", "'password'"),
        ("https://x.test/q?passwd=abc", "'passwd'"),
        ("https://x.test/q?credential=abc", "'credential'"),
        ("https://b.s3.amazonaws.com/k?X-Amz-Signature=abc", "'X-Amz-Signature'"),
        ("https://b.s3.amazonaws.com/k?AWSAccessKeyId=A&Signature=abc", "'AWSAccessKeyId'"),
        ("https://a.blob.core.windows.net/k?sig=abc&se=1", "'sig'"),
        ("curl -H 'Authorization: Bearer abc' https://x.test/q", "'Authorization'"),
        ("curl -H 'X-Auth-Token: abc' https://x.test/q", "'X-Auth-Token'"),
        ("Bearer abcdef", "'Bearer'"),
        ("https://me:pw@x.test/q", "a user or token before the host"),
        ("https://abcdef@x.test/q", "a user or token before the host"),
        ("curl -u me:pw https://x.test/q", "a user and password after -u"),
        ("AKIA" + "IOSFODNN7EXAMPLE", "shaped like an access key"),
        ("ASIA" + "IOSFODNN7EXAMPLE", "shaped like an access key"),
        ("github_pat_11ABCDEFG0_" + "a" * 40, "shaped like an access key"),
        ('{"apiKey": "K1K1K1"}', "'apiKey'"),
        ('{"key": "K1K1K1"}', "'key'"),
        ("https://x.test/q?Key=K1", "'Key'"),
        ('{"key-id": "K1K1K1"}', "'key-id'"),
        ('{"sig" : "K1K1K1"}', "'sig'"),
        ('{"sig"\t: "K1K1K1"}', "'sig'"),
        # The refusal names the field, whole or by its tail.
        ("https://x.test/q?private_key=K1", "key'"),
        ("https://x.test/q?subscription-key=K1", "key'"),
        ("curl -H 'Ocp-Apim-Subscription-Key: K1' https://x.test/q", "Key'"),
        ("{'sig': 'K1K1K1'}", "'sig'"),
        ("params={'token': 'K1K1K1'}", "'token'"),
        ('GET /v1/x {"api_key":"K1K1K1"}', "'api_key'"),
        ("https://x.test/q?passphrase=K1", "'passphrase'"),
        ("curl --user=db-K1K1: https://x.test/q", "after -u"),
        ("read from /opt/a.json", "a path on this machine"),
        ("read from /users/a/x.json", "a path on this machine"),
        ("FILE:a.json", "a path on this machine"),
        ("read from ${HOME}/x.json", "a path on this machine"),
        ("https://x.test/%2FUsers%2Fa%2Fx.json", "a path on this machine"),
        ("ghp_" + "a" * 36, "shaped like an access key"),
        ("gho_" + "a" * 36, "shaped like an access key"),
        ("https://x.test/q?apikey = K1", "'apikey'"),
        ("read from /Users/a/x.json", "a path on this machine"),
        ("see /home/a/x.json", "a path on this machine"),
        ("at /private/var/x.json", "a path on this machine"),
        ("at /tmp/x.json", "a path on this machine"),
        ("file:x.json", "a path on this machine"),
        ("C:\\x\\a.json", "a path on this machine"),
        ("curl -u db-K1K1: https://hist.databento.com/v0/timeseries.get_range", "after -u"),
        ("curl --user db-K1K1: https://hist.databento.com/v0/x", "after -u"),
        ("curl -uU:K1K1 https://x.test/q", "after -u"),
        ("https://x.test/q?vendorApiKey=K1", "'vendorApiKey'"),
        ("https://x.test/q?apikeyid=K1", "'apikeyid'"),
        ("https://x.test/q?api%5Fkey=K1", "'api_key'"),
        ("https://x.test/q?pwd=K1", "'pwd'"),
        ("https://x.test/q?key_id=K1", "'key_id'"),
        ("curl -H 'APCA-API-KEY-ID: K1' https://data.alpaca.markets/x", "'APCA-API-KEY-ID'"),
        ("/Users/someone/Downloads/a.json", "a path on this machine"),
        ("~/Downloads/a.json", "a path on this machine"),
        ("file:///tmp/a.json", "a path on this machine"),
        ("saved by hand from ~/Downloads/a.json", "a path on this machine"),
        ("copied from /Volumes/Backup/a.json", "a path on this machine"),
        ("read from $HOME/a.json", "a path on this machine"),
        ("read from /var/folders/xy/T/a.csv", "a path on this machine"),
        ("/stocks/v1/splits via the Massive connector", "a path on this machine"),
    ],
)
def test_an_address_holding_a_secret_or_a_local_path_is_refused(address: str, said: str) -> None:
    refused = refuse_public(address)
    assert refused is not None and said in refused
    # The refusal names the field, never its value.
    assert "K1" not in refused and "abc" not in refused


@pytest.mark.parametrize(
    "address",
    [
        "Massive's GET /stocks/v1/splits with ticker.any_of=GLD,USO,SPY,QQQ, limit 5000",
        "https://www.sec.gov/Archives/edgar/data/1327068/000117120020000271/i20263_ex99-1.htm",
        "Alpha Vantage's SPLITS function for symbol GLD, read through the Alpha Vantage connector",
        "https://x.test/q?monkey=1&sort=execution_date",
        "Massive company profile: GET /v3/reference/tickers/USO",
        "see the --user-agent x:y header",
        "a monkey 1234 field",
        "a detoken abcd note",
        "https://x.test/menu-ux:1",
        "https://x.test/a~/b",
        "https://efts.sec.gov/LATEST/search-index?q=%22authorization%20for%20a%20reverse"
        "%20stock%20split%22&forms=DEF%2014A",
        "EDGAR's index page of the 8-K accession 0001171200-20-000271",
    ],
)
def test_an_address_with_no_secret_passes(address: str) -> None:
    assert refuse_public(address) is None


def test_the_loader_does_not_judge_secrets_so_a_wider_check_never_halts_a_decision(
    tmp_path: Path,
) -> None:
    held = GOOD.replace("a made-up call", "https://x.test/q?next_page_token=abc")
    assert len(load_answers(listing(tmp_path, held)).entries) == 1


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
OTHER_BASE64 = base64.b64encode(bytes.fromhex(OTHER)).decode()


def load(path: Path, answers: Path) -> None:
    load_splits(path, master=load_master(), sessions=load_sessions(), answers=answers)


def test_rows_citing_listed_answers_load(tmp_path: Path) -> None:
    answers = listing(tmp_path, GOOD, GOOD.replace("a.json", "b.json").replace(SHA, OTHER))
    cite = f"at sha256 {SHA}"
    load(record_file(tmp_path, COVERED.format(cite), SPLIT.format(cite)), answers)
    # A row may cite several listed answers.
    load(record_file(tmp_path, SPLIT.format(f"{cite} and sha256 {OTHER}")), answers)
    # A withdrawn row may cite nothing, and may cite a listed answer.
    load(record_file(tmp_path, SPLIT.format(cite), WITHDRAWN.format("")), answers)
    load(record_file(tmp_path, SPLIT.format(cite), WITHDRAWN.format(f" {cite}")), answers)
    # An accession number is shorter than any digest the check reads, and so is 19 hex digits.
    load(record_file(tmp_path, SPLIT.format(f"{cite} of accession 000117120020000271")), answers)
    load(record_file(tmp_path, SPLIT.format(f"{cite} near {OTHER[:19]}")), answers)
    # Base64 with no padding, or longer than a digest, is left alone.
    load(record_file(tmp_path, SPLIT.format(f"{cite} near {OTHER_BASE64[:43]}")), answers)
    load(record_file(tmp_path, SPLIT.format(f"{cite} near {OTHER_BASE64[:43]}A=")), answers)


@pytest.mark.parametrize(
    ("rows", "said"),
    [
        ((COVERED.format("seen"),), "is a covered row that cites no SHA-256"),
        ((SPLIT.format("filed"),), "is a split row that cites no SHA-256"),
        ((SPLIT.format(f"at sha256 {OTHER}"),), f"cites sha256 {OTHER}, which split_answers"),
        ((SPLIT.format(f"at sha256 {SHA} and sha256 {OTHER}"),), f"cites sha256 {OTHER}"),
        (
            (SPLIT.format(f"at sha256 {SHA}"), WITHDRAWN.format(f" at sha256 {OTHER}")),
            f"cites sha256 {OTHER}",
        ),
        ((SPLIT.format(f"at SHA-256 {SHA}"),), "holds 'SHA-256'"),
        ((SPLIT.format(f"at sha_256 {SHA}"),), "holds 'sha_256'"),
        ((SPLIT.format(f"at sha 256 {SHA}"),), "holds 'sha 256'"),
        ((SPLIT.format(f"at sha256 {SHA} and {OTHER[:20]}"),), "a run of 20 hex digits"),
        ((SPLIT.format(f"at sha256 {SHA} and {OTHER[:20].upper()}"),), "a run of 20 hex digits"),
        ((SPLIT.format(f"at sha256 {SHA} and again {SHA}"),), "a run of 64 hex digits"),
        ((SPLIT.format(f"at sha256 {SHA} and SHA256 {OTHER}"),), "holds 'SHA256'"),
        ((SPLIT.format(f"at sha256 {SHA} and sha256 of the index unread"),), "holds 'sha256'"),
        ((SPLIT.format(f"at xsha256 {SHA}"),), "holds 'sha256'"),
        ((SPLIT.format(f"at sha256 {SHA}g"),), "holds 'sha256'"),
        ((SPLIT.format(f"at sha256 {SHA.upper()}"),), "holds 'sha256'"),
        ((SPLIT.format(f"at sha256 {SHA}0"),), "holds 'sha256'"),
        ((SPLIT.format(f"at sha256 {SHA} and {OTHER}"),), "a run of 64 hex digits"),
        ((SPLIT.format(f"at sha256 {SHA} and {OTHER[:63]}"),), "a run of 63 hex digits"),
        ((SPLIT.format(f"at sha256 {SHA} and {OTHER[:32]} {OTHER[32:]}"),), "a run of 32"),
        ((SPLIT.format(f"at sha256 {SHA} and {OTHER_BASE64}"),), "a SHA-256 in base64"),
    ],
    ids=[
        "covered-citing-none",
        "split-citing-none",
        "split-citing-unlisted",
        "second-citation-unlisted",
        "withdrawn-citing-unlisted",
        "another-spelling",
        "an-underscore",
        "a-space",
        "twenty-digits",
        "twenty-upper-case-digits",
        "a-cited-digest-again-bare",
        "a-second-in-another-case",
        "the-word-with-no-digest",
        "a-letter-before",
        "a-letter-after",
        "upper-case-digest",
        "too-long",
        "a-second-hash-uncited",
        "a-hash-cut-short",
        "a-hash-split-by-a-space",
        "base64-as-s3-shows-it",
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


def test_an_unlisted_citation_names_the_command_that_releases_it(tmp_path: Path) -> None:
    with pytest.raises(Halt, match="until a release lists it, which runtime.save_answer does"):
        load(record_file(tmp_path, SPLIT.format(f"at sha256 {OTHER}")), listing(tmp_path, GOOD))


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
    """A copy that refuses as no answer each create whose key ends in one of `fails`."""

    def __init__(self, root: Path, *fails: str) -> None:
        super().__init__(root)
        self.fails = fails

    def create(self, key: str, data: bytes, sha256: str) -> str:
        if key.endswith(self.fails):
            raise StoreUnavailable(key, "no answer")
        return super().create(key, data, sha256)


class Lying(FolderStore):
    """A copy whose read-back names other bytes for each key ending in `lies`, after a create."""

    def __init__(self, root: Path, lies: str) -> None:
        super().__init__(root)
        self.lies = lies

    def head(self, key: str) -> StoredBlob:
        held = super().head(key)
        if not key.endswith(self.lies):
            return held
        return StoredBlob(BlobRef(key, sha256_of(b"other bytes")), held.etag, held.stored_at)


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
    assert f"at s3://made-up-bucket/{COPY_PREFIX}{world.key}," in world.out.getvalue()


def test_a_second_run_with_the_same_file_finds_every_step_done(tmp_path: Path) -> None:
    world = World(tmp_path)
    assert world.run() == 0
    after = world.listing.read_bytes()
    assert world.run() == 0, world.err.getvalue()
    assert world.listing.read_bytes() == after
    said = world.out.getvalue()
    assert said.count("already held") == 3 and "already locked" in said
    assert "already listed" in said and world.locks.calls == 1


@pytest.mark.parametrize(
    ("fails", "landed"),
    [("answer.json", False), ("answer.json", True), (".entry.csv", False)],
    ids=["the-copy", "the-copy-landed-answer-lost", "the-entrys-copy"],
)
def test_a_run_stopped_at_a_copy_is_finished_by_the_next(
    tmp_path: Path, fails: str, landed: bool
) -> None:
    world = World(tmp_path)
    before = world.listing.read_bytes()
    if landed:
        # The copy lands and its answer is lost, so a rerun meets it as existing.
        FolderStore(world.copy_root).create(
            COPY_PREFIX + world.key, world.data, sha256_of(world.data)
        )
    assert world.run(copy=Flaky(world.copy_root, fails)) == 1
    said = world.err.getvalue()
    assert "StoreUnavailable" in said and "Run the command again" in said
    assert said.count("\n") == 1
    # Nothing is listed before the copy and the entry's copy are read back.
    assert world.listing.read_bytes() == before
    assert not world.copied(".entry.csv").exists()
    assert world.saved().read_bytes() == world.data and world.locks.held == {world.saved()}
    assert world.run() == 0, world.err.getvalue()
    assert world.copied(".entry.csv").exists()
    assert load_answers(world.listing).entries[-1].name == "answer.json"


@pytest.mark.parametrize("lies", ["answer.json", ".entry.csv"], ids=["copy", "entrys-copy"])
def test_a_copy_whose_read_back_differs_after_a_fresh_write_is_never_listed(
    tmp_path: Path, lies: str
) -> None:
    world = World(tmp_path)
    before = world.listing.read_bytes()
    assert world.run(copy=Lying(world.copy_root, lies)) == 1
    assert "is never written over" in world.err.getvalue()
    assert world.listing.read_bytes() == before


def test_a_second_save_while_one_runs_writes_nothing(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.folder.mkdir(parents=True)
    before = world.listing.read_bytes()
    with open(world.folder / ".save.lock", "a") as held:
        # A shared hold, so a save that took a shared lock too would wrongly run beside it.
        fcntl.flock(held.fileno(), fcntl.LOCK_SH)
        assert world.run() == 1
    assert "another save is running" in world.err.getvalue()
    assert not world.saved().exists() and not world.copied().exists()
    assert world.listing.read_bytes() == before
    assert world.run() == 0


def test_the_listing_is_read_under_the_folders_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path)
    read = save_answer._listing_text
    checked = []

    def held(listing: Path) -> str:
        with open(world.folder / ".save.lock", "a") as other:
            with pytest.raises(BlockingIOError):
                fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        checked.append(listing)
        return read(listing)

    monkeypatch.setattr(save_answer, "_listing_text", held)
    assert world.run() == 0, world.err.getvalue()
    assert checked


def test_two_saves_one_after_another_both_stay_listed(tmp_path: Path) -> None:
    world = World(tmp_path)
    assert world.run() == 0
    other = world.file.with_name("other.json")
    other.write_bytes(b"another answer")
    assert world.run(**{"--file": str(other)}) == 0
    names = [e.name for e in load_answers(world.listing).entries]
    assert names == ["old.json", "answer.json", "other.json"]


class Meddling(FolderStore):
    """A copy whose first create also adds a line to the listing, as a pull meanwhile would."""

    def __init__(self, root: Path, listing: Path, line: str) -> None:
        super().__init__(root)
        self.listing, self.line = listing, line

    def create(self, key: str, data: bytes, sha256: str) -> str:
        if self.line:
            with open(self.listing, "a", encoding="utf-8") as file:
                file.write(self.line)
            self.line = ""
        return super().create(key, data, sha256)


def test_a_listing_changed_during_a_run_is_never_replaced(tmp_path: Path) -> None:
    world = World(tmp_path)
    landed = answer_lines(
        Answer(date(2026, 11, 28), "landed.json", "y", *["2026-11-28T04:26Z"] * 2, SHA)
    )
    assert world.run(copy=Meddling(world.copy_root, world.listing, landed)) == 1
    assert "changed while this run copied the answer" in world.err.getvalue()
    assert sorted(p.name for p in tmp_path.iterdir()) == HELD
    names = [e.name for e in load_answers(world.listing).entries]
    assert names == ["old.json", "landed.json"]
    assert world.run() == 0, world.err.getvalue()
    names = [e.name for e in load_answers(world.listing).entries]
    assert names == ["old.json", "landed.json", "answer.json"]


def test_a_listing_write_that_fails_leaves_the_old_listing_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path)
    before = world.listing.read_bytes()

    def refuse(*_: object) -> None:
        raise OSError("the disk is full")

    monkeypatch.setattr(save_answer.os, "replace", refuse)
    assert world.run() == 1
    assert world.listing.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == HELD


# What the test folder holds after a run: no temporary listing is left behind.
HELD = ["copy", "fetched", "split_answers.csv", "splits"]


def test_a_temporary_listing_that_fails_partway_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path)
    before = world.listing.read_bytes()
    write = Path.write_text

    def partly(path: Path, text: str, *args: object, **kwargs: object) -> int:
        if path.name.startswith(f".{world.listing.name}."):
            write(path, text[:5], *args, **kwargs)
            raise OSError("the disk is full")
        return write(path, text, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", partly)
    assert world.run() == 1
    assert world.listing.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == HELD


def test_the_temporary_listing_is_one_git_ignores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A killed run leaves its temporary listing beside the listing, and git hides it."""
    world = World(tmp_path)
    named: list[Path] = []
    replace = save_answer.os.replace

    def recorded(source: Path, target: Path) -> None:
        if Path(target) == world.listing:
            named.append(Path(source))
        replace(source, target)

    monkeypatch.setattr(save_answer.os, "replace", recorded)
    assert world.run() == 0, world.err.getvalue()
    (source,) = named
    assert source.parent == world.listing.parent
    root = Path(__file__).parents[1]
    where = ANSWERS.parent.relative_to(root) / source.name
    ignored = subprocess.run(
        # Never the machine's global ignore file.
        ["git", "-C", str(root), "-c", "core.excludesFile=/dev/null"]
        + ["check-ignore", "--no-index", "-q", str(where)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert ignored.returncode != 128, f"this test needs a git checkout: {ignored.stderr}"
    assert ignored.returncode == 0, f"git does not ignore {where}"


@pytest.mark.parametrize("written", ["nothing", "other values"])
def test_a_listing_that_does_not_hold_the_entry_after_its_write_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: str
) -> None:
    world = World(tmp_path)

    def write(listing: Path, read: str, text: str) -> None:
        if written == "other values":
            head, _, tail = text.rpartition("15:02:07Z,")
            listing.write_text(f"{head}15:02:08Z,{tail}", encoding="utf-8")

    monkeypatch.setattr(save_answer, "_write", write)
    assert world.run() == 1
    assert "does not hold the entry after it was written" in world.err.getvalue()


class Clients:
    """A stand-in for `AwsClients` that names how it found a credential, or found none."""

    def __init__(self, method: str | None) -> None:
        self.found = method

    def __call__(self, region: str) -> Clients:
        return self

    def method(self) -> str | None:
        return self.found

    def s3(self) -> object:
        return object()


@pytest.mark.parametrize("method", [None, "login"])
def test_the_command_names_where_botocore_found_its_credential_or_refuses_without_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str | None
) -> None:
    world = World(tmp_path)
    monkeypatch.setattr(save_answer, "AwsClients", Clients(method))
    monkeypatch.setattr(save_answer, "S3Store", lambda client, bucket: FolderStore(world.copy_root))
    out, err = io.StringIO(), io.StringIO()
    code = main(
        world.args(),
        folder=world.folder,
        listing=world.listing,
        lock=world.locks,
        out=out,
        err=err,
    )
    if method is None:
        assert code == 1 and "no AWS login was found" in err.getvalue()
        assert not world.saved().exists()
    else:
        assert code == 0, err.getvalue()
        assert "the copy runs under botocore's login credential" in out.getvalue()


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
        ({"--address": "/Users/someone/Downloads/answer.json"}, "a path on this machine"),
        ({"--address": "a\tcall"}, "does not print"),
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
    assert world.run(**{"--file": str(tmp_path / "fetched" / "gone.json")}) == 1
    said = world.err.getvalue()
    assert str(tmp_path) not in said and "<file's folder>" in said
    assert said.startswith("save_answer: ") and said.count("\n") == 1


def test_a_reason_holding_a_new_line_is_printed_on_one(tmp_path: Path) -> None:
    world = World(tmp_path)
    assert world.run(**{"--address": "a\ncall"}) == 1
    assert world.err.getvalue().count("\n") == 1
    assert "does not print" in world.err.getvalue()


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
