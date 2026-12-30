"""`ithildin status` and `ithildin halt explain`: what each shows, and that neither writes.

Each command runs against a store in memory whose writes raise, a caller and a
GitHub that raise, and a fixed clock, so a test fails where either command
writes a blob, appends an entry, or asks STS or GitHub. Blobs of execution and
monitoring are written here with their own types, because the tool reads them
as JSON and cannot import them.
"""

from __future__ import annotations

import dataclasses
import io
import json
import re
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.core import (
    BlobHeader,
    BlobMissing,
    BlobRef,
    CapReached,
    DecisionResult,
    HaltRecord,
    Heartbeat,
    Lease,
    LossReading,
    MatchRecord,
    OrderType,
    RunHalt,
    SampleState,
    StopBlob,
    StoredBlob,
    StoreUnavailable,
    StrategyHalt,
    SupervisorStart,
    SwitchPosition,
    TimeInForce,
    account,
    account_lease_key,
    bundle_pin_key,
    caps_key,
    encode,
    explain_command,
    heartbeat_key,
    journal_entry_key,
    kill_switch_key,
    load_claim_key,
    loss_stop_key,
    match_key,
    off_switch_key,
    order_id,
    release_key,
    release_pin_key,
    result_key,
    retiring_text,
    run_cap_key,
    run_halt_key,
    run_part,
    sha256_of,
    strategy_halt_key,
    supervisor_start_key,
    wait_halt_key,
)
from ithildinruntime.execution.holds import HoldBlob
from ithildinruntime.execution.lease import AbsentHalt
from ithildinruntime.journal import (
    ClearEntry,
    IntentEntry,
    Journal,
    RowCancelEntry,
    SampleEndedEntry,
    SampleOpenedEntry,
    StopClearedEntry,
    StopFiredEntry,
    StopStoredEntry,
    StrategyOffEntry,
)
from ithildinruntime.monitoring.ping import PingRecord
from ithildinruntime.runtime import ithildin
from ithildinruntime.runtime.ithildin import reads
from ithildinruntime.runtime.ithildin.clears import KEEPS_FIRST, Tools
from tests.support.journals import (
    AT,
    BY,
    CHAN,
    Memory,
    add,
    bring_in,
    broker_record,
    close,
    confirm,
    decision,
    disputed,
    fill,
    filled,
    foreign,
    opening,
    outside_fill,
    planned,
    read,
    route,
    switch_off,
    unmatched_fill,
    unmatched_order,
    unmatched_record,
    verdict,
)
from tests.support.starts import format_one

NAME = "shadow1"
SHADOW = account(NAME)
NOW = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
# What `Memory.head` gives as every blob's stored time, and how `status` says it at `NOW`.
STORED = datetime(2026, 10, 1, 19, 40, tzinfo=UTC)
AGO = "2026-10-01T19:40:00Z, 61 days 20 minutes ago"
DIGEST = "sha256:" + "a" * 64
RUN = "2026-12-01"
DECISION = datetime(2026, 12, 1, 19, 40, tzinfo=UTC)
HALT = "execution-book_differs-20261201T194000Z-1"
STRATEGY_HALT = "drill_rest/supervisor-unclean_stop-20261201T194000Z-1"
WRITER = "f" * 32
WHO = "assumed-role/owner/session"


@pytest.fixture(autouse=True)
def _one_account(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bare commands read `NAME` alone, since each test here holds one account's store.

    `test_bare_commands_reach_every_account_through_its_own_profile` reads them all.
    """
    monkeypatch.setattr(ithildin, "ACCOUNTS", {NAME: SHADOW})


class ReadOnly(Memory):
    """A store in memory that refuses every write, so a command that writes fails its test."""

    def create(self, key: str, data: bytes, sha256: str) -> str:
        raise AssertionError(f"a reading command created {key}")

    def replace_if_match(self, key: str, data: bytes, sha256: str, etag: str) -> str:
        raise AssertionError(f"a reading command rewrote {key}")

    def delete_if_match(self, key: str, etag: str) -> None:
        raise AssertionError(f"a reading command deleted {key}")

    def announce(self, key: str) -> None:
        raise AssertionError(f"a reading command announced {key}")


class NoGitHub:
    def merge_commit(self, pull_request: int) -> str | None:
        raise AssertionError("a reading command asked GitHub")

    def contains(self, commit: str, reader: str) -> bool:
        raise AssertionError("a reading command asked GitHub")


def no_caller() -> str:
    raise AssertionError("a reading command asked STS who is running it")


def run(store: Memory, *argv: str) -> tuple[int, list[str], str]:
    """Run one command on a copy of `store` that refuses writes, and give its lines."""
    frozen = ReadOnly(store.blobs)
    out, err = io.StringIO(), io.StringIO()
    made = Tools(frozen, no_caller, NoGitHub(), lambda: NOW, writer=WRITER)
    code = ithildin.main(list(argv), tools=lambda _: made, out=out, err=err)
    return code, out.getvalue().splitlines(), err.getvalue()


def put(store: Memory, key: str, data: bytes) -> None:
    store.blobs[key] = data
    store._keys = sorted(store.blobs)


DRILL = "drill_rest"


def base() -> tuple[Memory, Journal]:
    """An account with its pin, its caps and an opened journal, and nothing holding it."""
    store = Memory()
    put(store, release_pin_key(), json.dumps({"digest": DIGEST}).encode())
    put(store, bundle_pin_key(), b'{"strategies": "image"}\n')
    caps = {"format": 1, "account": NAME, "limits": {}, "release_needs_blob": True}
    put(store, caps_key(NAME), json.dumps(caps).encode())
    journal = Journal(store, NAME, WRITER)
    journal.record(journal.view(), opening(account=NAME), NOW)
    return store, journal


def no_blob_needed() -> bytes:
    """Caps under which a clear counts with no blob of the owner's."""
    caps = {"format": 1, "account": NAME, "limits": {}, "release_needs_blob": False}
    return json.dumps(caps).encode()


def record(reason: str, cause: BlobRef | None = None, unstored: tuple = ()) -> HaltRecord:
    return HaltRecord(reason, cause, (), (), unstored)


def hold(store: Memory, reason: str = "the book and the broker differ") -> None:
    made = HoldBlob(1, NAME, "book_differs", DECISION, record(reason))
    put(store, f"accounts/{NAME}/halts/{HALT}.json", encode(made))


def result(stage: str, halt: HaltRecord | None) -> bytes:
    header = BlobHeader(
        1,
        "shadow",
        RUN,
        stage,
        "result",
        DECISION,
        {"runs/shadow/2026-12-01/20261201T194000Z/data/bars.json": "2" * 64},
        DIGEST,
        {"drill_rest": "c" * 64},
    )
    return encode(DecisionResult(header, (), halt))


def lines_of(out: list[str], start: str) -> list[str]:
    return [line for line in out if line.startswith(f"{NAME} {start}")]


# ithildin status


def test_status_on_a_quiet_account_says_each_item_in_a_line_naming_the_account() -> None:
    store, _ = base()
    code, out, err = run(store, "status")
    assert (code, err) == (ithildin.DONE, "")
    assert all(line.startswith(f"{NAME} ") for line in out)
    assert out[0] == (
        f"{NAME} is a shadow account of deployment shadow, in bucket ithildin-runtime-shadow, "
        "read at 2026-12-01T20:00:00Z"
    )
    for said in (
        "kill switch: not pulled",
        "strategy drill_rest: on, since no off switch is stored",
        "samples: none was ever opened",
        "loss stop: not fired, and no blob is stored",
        "lease: none stored, so the first send takes it",
        "open halts: none",
        "clears that released nothing: none",
        "orders in doubt: none",
        f"pin: {DIGEST}, which the next session takes",
        "runs: none of deployment shadow since 2026-11-30",
        "supervisor's last heartbeat: none stored since 2026-11-30T20:00:00Z",
        "newest ping record: none stored since 2026-11-30T20:00:00Z",
        "load: no level claimed",
        "newest clear: none, since the journal holds no clear or stop_cleared",
    ):
        assert f"{NAME} {said}" in out
    assert out[-1] == (
        f"{NAME} not recorded, since nothing stores it yet: a worker's heartbeat and restart "
        "count, the last sort's outcome, any pair leg left open, and the next gate's rows. Not "
        "shown: when the last store outage page went, which the page itself gives, because the "
        "host's forwarder sends it past the store and monitoring's claim of it lands only where "
        "the store takes it, and whether the store takes a key written only on an event, under an "
        "account's or a strategy's halts folder, since that write is tried again only at its next "
        "event"
    )


def test_status_shows_what_holds_the_account_with_each_halts_reason_and_age() -> None:
    store, journal = base()
    put(store, kill_switch_key(NAME), b"")
    put(store, off_switch_key(NAME, "drill_rest"), b"")
    off = store.head(off_switch_key(NAME, "drill_rest"))
    off_at = add(
        journal, StrategyOffEntry("drill_rest", off.etag, off.stored_at, "a found error", BY)
    )
    # Two switch-offs at once can be journaled in the other order from their writes.
    earlier = off.stored_at - timedelta(seconds=1)
    add(journal, StrategyOffEntry("drill_rest", off.etag, earlier, "an older one", BY))
    add(journal, StrategyOffEntry(CHAN, off.etag, off.stored_at, "another strategy's", BY))
    hold(store)
    stopped = StrategyHalt(
        1, NAME, "drill_rest", "unclean_stop", "the supervisor stopped uncleanly", RUN, NOW
    )
    put(
        store,
        f"accounts/{NAME}/strategies/{STRATEGY_HALT.replace('/', '/halts/')}.json",
        encode(stopped),
    )
    seq = add(journal, unmatched_record(broker_record("r1", "5000"), read=add(journal, read())))
    code, out, _ = run(store, "status")
    assert code == ithildin.DONE
    assert f"{NAME} kill switch: pulled, stored 2026-10-01T19:40:00Z, 61 days 20 minutes ago" in out
    assert lines_of(out, "strategy drill_rest:") == [
        f"{NAME} strategy drill_rest: switched off, stored 2026-10-01T19:40:00Z, 61 days 20 "
        f"minutes ago. Entry {off_at} journals it, by {WHO}: a found error"
    ]
    halts = lines_of(out, "open halt ")
    assert halts[0] == (
        f"{NAME} open halt {HALT}: the book and the broker differ. Stored 2026-10-01T19:40:00Z, "
        "61 days 20 minutes ago. It holds because no clear names it. Read it with "
        f"`ithildin halt explain --account {NAME} {HALT}`"
    )
    assert halts[1].startswith(
        f"{NAME} open halt {STRATEGY_HALT}: the supervisor stopped uncleanly. Stored"
    )
    assert halts[2].startswith(f"{NAME} open halt {seq}: an unmatched record r1: ")
    assert "Journaled 2026-10-01T19:40:00Z, 61 days 20 minutes ago" in halts[2]
    assert len(halts) == 3


def test_status_shows_a_fired_stop_with_the_command_that_clears_it() -> None:
    store, journal = base()
    reading = LossReading(Decimal("101"), Decimal("100"), True, NOW.date())
    entry = StopFiredEntry("a" * 32, None, None, None, reading, "the day's loss read past it")
    seq = add(journal, entry)
    data = encode(StopBlob(entry.firing, NAME, None, None, None, reading, entry.reason, seq))
    tag = store.create(loss_stop_key(NAME), data, sha256_of(data))
    add(journal, StopStoredEntry(seq, tag))
    _, out, _ = run(store, "status")
    assert lines_of(out, "loss stop:") == [
        f"{NAME} loss stop: fired: entry {seq} fired it, because the day's loss read past it, "
        "completed by its stop_stored. Its blob was stored 2026-10-01T19:40:00Z, 61 days 20 "
        f"minutes ago. Clear it with `ithildin stop clear --account {NAME} --fired {seq} --reason "
        "<why>`"
    ]


def _sampled(state: SampleState | None = None, ended: bool = False) -> Memory:
    store, journal = base()
    opened = SampleOpenedEntry(
        "chan-1", "a" * 64, "drill_rest", "b" * 64, date(2026, 11, 2), b"{}", "c" * 64, BY
    )
    journal.record(journal.view(), opened, NOW)
    if ended:
        end = SampleEndedEntry(2, "registered_size", "it holds the 40 trades it registered")
        journal.record(journal.view(), end, NOW)
    if state is not None:
        run_ = run_part(SHADOW.mode, NOW.date(), NOW.date())
        text = retiring_text((state,))
        made = MatchRecord(1, SHADOW.deployment, run_, 2, 0, 0, text, NOW)
        put(store, match_key(SHADOW.deployment, run_, NOW), encode(made))
    return store


CHECKED = SampleState(
    "drill_rest",
    "chan-1",
    2,
    judged=date(2026, 11, 30),
    measured=date(2026, 11, 27),
    unmeasured=1,
    why="no quote of GLD",
    fall=Decimal("12.5000"),
    limit=Decimal(500),
    trades=12,
    decided=19,
    sessions=20,
    counted_in="trades",
    registered=40,
    most_trades=60,
    longest_sessions=250,
)


def test_status_shows_an_open_sample_against_its_bounds_as_interim() -> None:
    code, out, _ = run(_sampled(CHECKED), "status")
    assert code == ithildin.DONE
    assert lines_of(out, "sample ") == [
        f"{NAME} sample chan-1 of drill_rest: open since session 2026-11-02, by entry 2, interim. "
        "Judged through 2026-11-30: 12 of at most 60 trades and 20 of at most 250 sessions, with "
        "12 of the 40 trades it registered. At 2026-11-27 its net result stood 12.5000 below its "
        "peak, and 500 retires it. Sessions in a row not measured: 1, where 2 halt it. "
        "The last was not because no quote of GLD"
    ]


def test_status_counts_a_sample_registered_in_sessions_by_the_ones_it_decided_in() -> None:
    state = replace(CHECKED, counted_in="sessions", unmeasured=0, why="")
    (line,) = lines_of(run(_sampled(state), "status")[1], "sample ")
    assert "with 19 of the 40 sessions it registered" in line and "in a row" not in line


def test_status_shows_the_earlier_sample_the_check_still_judges() -> None:
    store = _sampled(CHECKED, ended=True)
    newer = SampleOpenedEntry(
        "chan-2", "a" * 64, "drill_rest", "b" * 64, date(2026, 12, 7), b"{}", "c" * 64, BY
    )
    add(Journal(store, NAME, WRITER), newer)
    first, second = lines_of(run(store, "status")[1], "sample ")
    assert "sample chan-1 of drill_rest: ended" in first and "12.5000 below its peak" in first
    assert "sample chan-2 of drill_rest: open since session 2026-12-07" in second


def test_status_says_an_open_sample_nothing_has_checked() -> None:
    (line,) = lines_of(run(_sampled(), "status")[1], "sample ")
    assert line.endswith("interim. No check of it is recorded")


def test_status_shows_an_ended_sample_with_its_cause_and_never_as_interim() -> None:
    (line,) = lines_of(run(_sampled(CHECKED, ended=True), "status")[1], "sample ")
    assert "ended at entry 3, cause registered_size: it holds the 40 trades" in line
    assert "interim" not in line


def test_status_says_a_retired_halt_holds_no_close_and_says_it_of_no_other() -> None:
    store, _ = base()
    for cause in ("retired", "retiring_unmeasured"):
        key = strategy_halt_key(NAME, "drill_rest", "supervisor", cause, STORED, 1)
        halt = StrategyHalt(1, NAME, "drill_rest", cause, "lost", "2026-09-30", STORED)
        put(store, key, encode(halt))
    lines = lines_of(run(store, "status")[1], "open halt ")
    (retired,) = [line for line in lines if "supervisor-retired-" in line]
    (other,) = [line for line in lines if "supervisor-retiring_unmeasured-" in line]
    assert "This halt holds no order of a close after a broker's own trade. Read it with" in retired
    assert "of a close" not in other


def test_explain_of_a_retired_halt_names_the_clear_only_after_the_supervisors() -> None:
    store, journal = base()
    key = strategy_halt_key(NAME, "drill_rest", "supervisor", "retired", STORED, 1)
    halt = StrategyHalt(1, NAME, "drill_rest", "retired", "lost", "2026-09-30", STORED)
    put(store, key, encode(halt))
    firing = "drill_rest/supervisor-retired-20261001T194000Z-1"
    _, out, _ = run(store, "halt", "explain", "--account", NAME, firing)
    (said,) = [line for line in out if "released: " in line]
    assert "newer registration" in said and firing not in said
    # The caps ask for the owner's release, which the supervisor's clear does not name.
    add(journal, ClearEntry(firing, None, "a newer sample opened", BY))
    _, out, _ = run(store, "halt", "explain", "--account", NAME, firing)
    (said,) = [line for line in out if "released: " in line]
    assert f"ithildin halt clear --account {NAME} {firing}" in said and "retired:" not in said


def test_status_names_the_leases_holder_and_when_it_expires() -> None:
    store, _ = base()
    expires = NOW + timedelta(seconds=30)
    held = Lease(
        1, "vm1", "boot1", "execution", 2, "h1", DIGEST, RUN, NOW, expires, None, 4, True, "h0", NOW
    )
    put(store, account_lease_key(NAME), encode(held))
    _, out, _ = run(store, "status")
    assert lines_of(out, "lease:") == [
        f"{NAME} lease: held by handler h1, of run {RUN}, release {DIGEST}, container execution, "
        "boot boot1, restart count 2. It expires 2026-12-01T20:00:30Z, in under a minute. A "
        "takeover from h0 is owed, so its next taker journals it"
    ]


def test_status_names_each_clear_that_released_nothing_and_why() -> None:
    store, journal = base()
    hold(store)
    other = json.dumps(
        {"account": NAME, "firing": "another"}, sort_keys=True, separators=(",", ":")
    ).encode()
    sha = sha256_of(other)
    put(store, release_key(NAME, sha), other)
    seq = add(journal, ClearEntry(HALT, sha, "wrong blob", BY))
    _, out, _ = run(store, "status")
    assert lines_of(out, "clear at entry") == [
        f"{NAME} clear at entry {seq} of {HALT}, by {WHO}, released nothing: its release blob "
        f"{release_key(NAME, sha)} names another firing. Today it still holds"
    ]
    assert lines_of(out, "open halt ")[0].endswith(
        f"It holds because its release blob {release_key(NAME, sha)} names another firing. Read "
        f"it with `ithildin halt explain --account {NAME} {HALT}`"
    )


def test_a_clear_journaled_before_the_entry_it_names_released_nothing() -> None:
    store, journal = base()
    store.blobs[caps_key(NAME)] = json.dumps(
        {"format": 1, "account": NAME, "limits": {}, "release_needs_blob": False}
    ).encode()
    early = add(journal, ClearEntry("4", None, "too early", BY))
    add(journal, read())
    seq = add(journal, unmatched_record(broker_record("r1", "5000"), read=3))
    assert seq == 4
    _, out, _ = run(store, "status")
    assert lines_of(out, "clear at entry") == [
        f"{NAME} clear at entry {early} of 4, by {WHO}, released nothing: it was journaled "
        "before entry 4, so it counts for nothing. Today it still holds"
    ]
    assert lines_of(out, "open halt 4: ")
    _, out, _ = run(store, "halt", "explain", "--account", NAME, "4")
    assert out[-1].startswith("released: no, it holds because no clear names it")


def test_explain_names_the_confirmation_of_an_unmatched_fill_and_the_clear_of_any_other() -> None:
    """A clear of a fill moves no book, so recover would halt at the next decision."""
    store, journal = base()
    add(journal, read())
    kept = add(journal, unmatched_fill(fill("x::1", "x-1", 1)))
    order = add(journal, unmatched_order(foreign("x-1")))
    cash = add(journal, unmatched_record(broker_record("r1", "5000")))
    _, out, _ = run(store, "halt", "explain", "--account", NAME, str(kept))
    assert out[-1] == (
        "released: no, it holds because no clear names it. Bring it into a book with `ithildin "
        f"fill confirm --account {NAME} --entries {kept} --strategy <strategy> --source <broker "
        "or other> --reason <why>`, which only the owner runs. A clear moves no book, so the next "
        "decision would halt on the difference from the broker"
    )
    for other, when in ((order, ", once the broker no longer lists it as open"), (cash, "")):
        _, out, _ = run(store, "halt", "explain", "--account", NAME, str(other))
        assert out[-1].endswith(
            f"Clear it with `ithildin halt clear --account {NAME} {other} --reason <why>`{when}"
        )


def test_explain_still_names_the_confirmation_of_a_fill_someone_cleared_first() -> None:
    """The clear ends its hold and moves no book, so recover halts on the broker's side of it."""
    store, journal = base()
    add(journal, read())
    put(store, caps_key(NAME), no_blob_needed())
    kept = add(journal, unmatched_fill(fill("x::1", "x-1", 1)))
    add(journal, ClearEntry(str(kept), None, "looked at", BY))
    _, out, _ = run(store, "halt", "explain", "--account", NAME, str(kept))
    assert out[-2].startswith("released: yes, by the clear at entry")
    assert out[-1].startswith("a clear moves no book. Where recover then halts on a difference")
    assert f"`ithildin fill confirm --account {NAME} --entries {kept} " in out[-1]


def test_explain_names_the_clear_of_a_fill_for_zero_shares() -> None:
    """It moves neither shares nor cash, so no book takes it and a clear ends all it holds."""
    store, journal = base()
    add(journal, read())
    put(store, caps_key(NAME), no_blob_needed())
    kept = add(journal, unmatched_fill(fill("x::1", "x-1", 0)))
    command = ("halt", "explain", "--account", NAME, str(kept))
    _, out, _ = run(store, *command)
    assert out[-1].endswith(
        f"Clear it with `ithildin halt clear --account {NAME} {kept} --reason <why>`"
    )
    add(journal, ClearEntry(str(kept), None, "looked at", BY))
    _, out, _ = run(store, *command)
    assert out[-1].startswith("released: yes, by the clear at entry")


def test_a_clear_of_a_fill_brought_in_since_names_the_entry_that_stands_in_its_place() -> None:
    store, journal = base()
    add(journal, read())
    kept = add(journal, unmatched_fill(fill("x::1", "x-1", 1)))
    cleared = add(journal, ClearEntry(str(kept), None, "looked at", BY))
    off = add(journal, StrategyOffEntry(CHAN, '"off-1"', STORED, "a trade", BY))
    confirm(journal, (kept,), account=NAME)
    seq = add(journal, outside_fill(kept, off=off, account=NAME))
    _, out, _ = run(store, "status")
    (said,) = lines_of(out, f"clear at entry {cleared}")
    assert said.endswith(f"Today the outside_fill at entry {seq} stands in its place")
    assert lines_of(out, "open halts: ") == [f"{NAME} open halts: none"]


def test_status_and_explain_show_an_outside_fill_whose_confirmation_is_not_read() -> None:
    store, journal = base()
    add(journal, read())
    seq = bring_in(journal, fill("x::1", "x-1", 1), account=NAME, stored=False)
    kept, key = seq - 2, release_key(NAME, journal.view().outside_fills[seq].entry.record)
    why = f"the owner's confirmation {key} is not stored"
    code, out, _ = run(store, "status")
    assert code == ithildin.DONE
    # One halt, the entry's own, and none for the fill it brought in.
    (halt,) = lines_of(out, "open halt ")
    assert halt.startswith(
        f"{NAME} open halt {seq}: an outside_fill that brings the fills at {kept} into {CHAN}'s "
        f"book as the broker's own trade. Journaled {AGO}. It holds because {why}."
    )
    _, out, _ = run(store, "halt", "explain", "--account", NAME, str(seq))
    assert out[0] == f"entry {seq}: journaled {AGO}"
    assert out[1].endswith(
        f"as the broker's own trade, by {WHO}: read at the broker as its own trade"
    )
    assert out[2] == f"its strategy was switched off by the strategy_off at entry {seq - 1}"
    assert out[-1] == f"confirmed: no, it holds the account because {why}. No clear ends that"
    _, out, _ = run(store, "halt", "explain", "--account", NAME, str(kept))
    assert out[-1] == (
        f"released: no, the outside_fill at entry {seq} brings it into the book, and holds the "
        f"account because {why}"
    )


def test_status_and_explain_show_a_confirmed_fill_in_the_book() -> None:
    store, journal = base()
    add(journal, read())
    seq = bring_in(journal, fill("x::1", "x-1", 1), source="other", account=NAME)
    code, out, _ = run(store, "status")
    assert code == ithildin.DONE and lines_of(out, "open halt ") == []
    _, out, _ = run(store, "halt", "explain", "--account", NAME, str(seq))
    assert "as a trade not the broker's own, by" in out[1]
    assert out[-1] == "confirmed: yes, the owner's blob names what the entry does"
    _, out, _ = run(store, "halt", "explain", "--account", NAME, str(seq - 2))
    assert out[-1] == (
        f"released: yes, by the outside_fill at entry {seq}, which brought it into {CHAN}'s book"
    )


CLOSES = "held", "working", "done", "flat, working", "declined", "no book", "switch gone"
CLOSES += "switch rewritten", "switch unread", "later trade", "none"
CLOSES += ("declined, no book",)
# An order of the close may still fill whatever ended it, and the pages count on its line.
STILL = "declined", "no book", "declined, no book", "switch gone", "switch unread"
CLOSES += tuple(f"{one}, still working" for one in STILL)


@pytest.mark.parametrize("case", CLOSES)
def test_status_says_how_far_a_close_after_a_brokers_trade_is(case: str) -> None:
    still = case.endswith(", still working")
    case = case.removesuffix(", still working")
    store, journal = base()
    seen = add(journal, read())
    given = {"strategy": DRILL, "account": NAME, "read": seen, "switch": True}
    flat = "done", "flat, working"
    if case != "none":
        fills = [fill("x::1", "x-1", 1), *([fill("x::2", "x-2", -1)] if case in flat else [])]
        traded = bring_in(journal, *fills, **given)
    if still or case in ("working", "flat, working", "later trade"):
        order = planned(1, -1, strategy=DRILL)
        entry = close(order, strategy=DRILL, fill=traded, read=add(journal, read()))
        add(journal, IntentEntry(add(journal, entry), order))
    if case.startswith("declined"):
        version = switch_off(store, DRILL, NAME, "for good")
        add(journal, StrategyOffEntry(DRILL, *version, "for good", BY))
    if case == "later trade":
        bring_in(journal, fill("x::7", "x-7", 1), source="other", **{**given, "switch": False})
    if case == "switch gone":
        del store.blobs[off_switch_key(NAME, DRILL)]
    if case == "switch rewritten":
        switch_off(store, DRILL, NAME, "a switch-off that was never journaled")
    if case.endswith("no book"):
        add(journal, unmatched_fill(fill("x::9", "x-9", 1)))
    heads = (off_switch_key(NAME, DRILL),) if case == "switch unread" else ()
    lines = run_on(Failing(store.blobs, "no answer", heads=heads), "status")[1]
    said = [line for line in lines if f" close of {DRILL} " in line]
    (switch,) = [line for line in lines if f"strategy {DRILL}: " in line]
    another = case == "switch rewritten"
    assert ("No entry of the journal says who stored it" in switch) == another, switch
    assert (" journals it, by " in switch) == (
        not another and case not in ("none", "switch gone", "switch unread")
    ), switch
    if case == "none":
        assert said == []
        return
    (line,) = said
    none = "No order of it may still fill"
    may = f"The broker may still fill {DRILL} {order_id(DRILL, AT, 1)} (no broker id journaled)"
    none = may if still else none
    if case == "later trade":
        assert line == (
            f"{NAME} close of {DRILL} after a broker's own trade: ended by a later trade that is "
            f"not the broker's own. {may}"
        )
        return
    changed = (
        "no decision closes GLD, which it still holds, since the switch-off that entry names no "
        f"longer stands and no entry says who changed it. Tell the owner. {none}"
    )
    ends = {
        "held": f"not done, since it still holds GLD. {none}. Leave the strategy off until this "
        "line says done",
        "working": f"not done, since it still holds GLD. {may}. Leave the strategy off until "
        "this line says done",
        "flat, working": f"the strategy holds nothing. {may}",
        "switch unread": "not done, since it still holds GLD, and whether a decision closes that "
        f"is not known, since the off switch could not be read. {none}",
        "switch gone": changed,
        "switch rewritten": changed,
        "done": f"done, since the strategy holds nothing. {none}",
        "declined": "ended by a later switch-off, so no decision closes GLD, which it still "
        f"holds. {none}",
        "declined, no book": "ended by a later switch-off, and what the strategy still holds "
        f"cannot be told, since the journal gives no book. {none}",
        "no book": "not known to be done, and what the strategy still holds cannot be told, since "
        f"the journal gives no book. {none}",
    }
    assert line == (
        f"{NAME} close of {DRILL} after the broker's own trade at entry {traded}: {ends[case]}"
    )


def test_status_shows_each_recent_run_its_digests_and_each_stages_latest_result() -> None:
    store, _ = base()
    start = SupervisorStart(1, "shadow", RUN, "boot1", 1, DIGEST, NOW)
    put(store, supervisor_start_key("shadow", RUN, "boot1", 1), format_one(start))
    earlier = DECISION - timedelta(hours=1)
    put(store, result_key("shadow", RUN, earlier, "data"), result("data", record("old")))
    put(store, result_key("shadow", RUN, DECISION, "data"), result("data", None))
    put(
        store,
        result_key("shadow", RUN, DECISION, "monitoring"),
        result("monitoring", record("the store did not answer")),
    )
    put(store, run_halt_key("shadow", RUN), encode(RunHalt(1, "shadow", RUN, "a fault", NOW)))
    put(
        store,
        heartbeat_key("shadow", "supervisor", NOW - timedelta(minutes=2)),
        encode(Heartbeat(1, "sup-1", NOW - timedelta(minutes=2), None)),
    )
    put(
        store,
        heartbeat_key("shadow", "monitoring", NOW - timedelta(minutes=1)),
        encode(PingRecord(1, "mon-1", NOW - timedelta(minutes=1), True)),
    )
    put(store, load_claim_key("decisions", "near"), b"{}")
    code, out, _ = run(store, "status")
    assert code == ithildin.DONE
    assert lines_of(out, f"run {RUN}") == [
        f"{NAME} run {RUN}: halted: a fault. Its supervisor's starts used {DIGEST}",
        f"{NAME} run {RUN} stage data: decision 20261201T194000Z, stored {AGO}, succeeded",
        f"{NAME} run {RUN} stage monitoring: decision 20261201T194000Z, stored {AGO}, which "
        f"halted: the store did not answer. Read it with `ithildin halt explain --account {NAME} "
        f"shadow/{RUN}/20261201T194000Z/monitoring`",
    ]
    assert (
        f"{NAME} supervisor's last heartbeat: 2026-12-01T19:58:00Z, 2 minutes ago, from sup-1"
        in out
    )
    assert (
        f"{NAME} newest ping record: 2026-12-01T19:59:00Z, 1 minute ago, from mon-1, the ping was "
        "withheld" in out
    )
    assert f"{NAME} load: decisions reached its near level on 2026-10-01, no issue filed" in out


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        ("503 SlowDown", ithildin.UNREACHABLE),
        ("no answer: ReadTimeoutError", ithildin.UNREACHABLE),
        ("403 AccessDenied", ithildin.REFUSED),
        ("400 ExpiredToken", ithildin.REFUSED),
    ],
)
def test_a_read_that_fails_is_said_and_the_rest_still_prints(answer: str, code: int) -> None:
    store, _ = base()
    hold(store)
    frozen = ReadOnly(store.blobs)
    head = frozen.head

    def failing(key: str):
        if key == kill_switch_key(NAME):
            raise StoreUnavailable(key, answer)
        return head(key)

    frozen.head = failing  # type: ignore[method-assign]
    out, err = io.StringIO(), io.StringIO()
    made = Tools(frozen, no_caller, NoGitHub(), lambda: NOW, writer=WRITER)
    got = ithildin.main(["status"], tools=lambda _: made, out=out, err=err)
    lines = out.getvalue().splitlines()
    assert got == code and err.getvalue() == ""
    assert (
        f"{NAME} kill switch, which execution then reads as pulled, could not be read: "
        f"{kill_switch_key(NAME)}: {answer}"
    ) in lines
    assert lines_of(lines, f"open halt {HALT}:")
    assert lines[-1].startswith(f"{NAME} not recorded")


def test_a_journal_that_cannot_be_read_lists_every_halt_as_standing() -> None:
    store, _ = base()
    hold(store)
    put(store, off_switch_key(NAME, "drill_rest"), b"")
    put(store, journal_entry_key(NAME, 2), b"not json")
    code, out, _ = run(store, "status")
    assert code == ithildin.REFUSED
    assert lines_of(out, "journal could not be read:")
    assert "switched off" in lines_of(out, "strategy drill_rest:")[0]
    # An entry nobody could read may name the switch-off, so the line claims nothing of one.
    assert not [line for line in out if "No entry of the journal says" in line]
    assert (
        f"{NAME} open halts: the journal could not be read, so no clear is counted and every "
        "halt stored is listed as standing. Each unmatched entry, fill in dispute and "
        "outside_fill is unknown"
    ) in out
    assert lines_of(out, f"open halt {HALT}:")[0].endswith(
        "It holds because the journal could not be read, so no clear of it is known. Read it "
        f"with `ithildin halt explain --account {NAME} {HALT}`"
    )


def test_status_of_an_account_the_table_does_not_name_is_refused() -> None:
    store, _ = base()
    code, out, err = run(store, "status", "--account", "live1")
    assert (code, out) == (ithildin.REFUSED, [])
    assert err == "ithildin: refused: the release knows no account 'live1', only paper1, shadow1\n"


# ithildin halt explain


@pytest.mark.parametrize("argv", [[], ["--account", NAME]])
def test_halt_explain_with_no_id_lists_every_open_halt(argv: list[str]) -> None:
    """The bare command is an alarm's second line, so it answers with no account given."""
    store, _ = base()
    hold(store)
    code, out, _ = run(store, "halt", "explain", *argv)
    assert code == ithildin.DONE
    assert len(out) == 2
    assert out[0].startswith(f"{NAME} open halt {HALT}: the book and the broker differ")
    assert out[1] == END


END = (
    f"{NAME} a decision's own halt is not listed, because it ends with its decision. `ithildin "
    f"status --account {NAME}` names each stage's latest result in each run and each halt stored "
    "after the newest clear within the runs it reads, from yesterday on in UTC, with the command "
    "that shows a halt"
)


def test_halt_explain_shows_a_holds_fields_and_its_halts_record() -> None:
    store, _ = base()
    capture = BlobRef("runs/shadow/2026-12-01/20261201T194000Z/data/snapshot.json", "1" * 64)
    cause = BlobRef("runs/shadow/2026-12-01/20261201T194000Z/data/result.json", "3" * 64)
    made = HoldBlob(
        1, NAME, "book_differs", DECISION, record("the book differs", cause, (capture,))
    )
    put(store, f"accounts/{NAME}/halts/{HALT}.json", encode(made))
    code, out, _ = run(store, "halt", "explain", "--account", NAME, HALT)
    assert code == ithildin.DONE
    assert out == [
        f"halt {HALT}: stored at accounts/{NAME}/halts/{HALT}.json, 2026-10-01T19:40:00Z, 61 "
        "days 20 minutes ago",
        f"field account: {NAME}",
        "field cause: book_differs",
        "field decision_at: 2026-12-01T19:40:00.000000Z",
        "field format: 1",
        "reason: the book differs",
        f"the halt it passed on: {cause.key}, SHA-256 {cause.sha256}",
        f"capture not stored: {capture.key}, SHA-256 {capture.sha256}, so `ithildin halt clear` "
        "refuses until it is stored at that key",
        "restart records: none, since no code writes a restart record yet",
        f"released: no, it holds because no clear names it. Clear it with `ithildin halt clear "
        f"--account {NAME} {HALT} --reason <why>`",
    ]


def test_halt_explain_reads_an_absent_leases_halt_and_a_strategy_halt() -> None:
    store, _ = base()
    absent = AbsentHalt(1, NAME, 3, DECISION, record("the lease is absent"))
    put(store, f"accounts/{NAME}/halts/{HALT}.json", encode(absent))
    stopped = StrategyHalt(1, NAME, "drill_rest", "unclean_stop", "unclean", RUN, NOW)
    key = f"accounts/{NAME}/strategies/drill_rest/halts/{STRATEGY_HALT.split('/')[1]}.json"
    put(store, key, encode(stopped))
    _, out, _ = run(store, "halt", "explain", "--account", NAME, HALT)
    assert "field through: 3" in out and "reason: the lease is absent" in out
    _, out, _ = run(store, "halt", "explain", "--account", NAME, STRATEGY_HALT)
    assert out[0].startswith(f"halt {STRATEGY_HALT}: stored at {key}")
    assert "field reason: unclean" in out and "field run: 2026-12-01" in out


def _strategy_halt(store: Memory) -> None:
    """A strategy halt of the hold after a run with no stop, which `halt explain` shows."""
    stopped = StrategyHalt(1, NAME, "drill_rest", "unclean_stop", "unclean", RUN, NOW)
    put(
        store,
        f"accounts/{NAME}/strategies/{STRATEGY_HALT.replace('/', '/halts/')}.json",
        encode(stopped),
    )


def _whole_book(journal: Journal) -> list:
    """A position, a working order, a cancel not settled, an order in doubt and a row's cancel."""
    held, working, cancelling, doubtful = (planned(n, n + 3) for n in (1, 2, 3, 4))
    for made in (read(), decision(held, working, cancelling, doubtful)):
        add(journal, made)
    for state, order, broker in (
        ("Filled", held, "bk-41"),
        ("Acknowledged", working, "bk-42"),
        ("CancelSent", cancelling, "bk-43"),
        ("InDoubt", doubtful, "bk-44"),
    ):
        for made in route(state, order, broker=broker):
            add(journal, made)
    add(journal, RowCancelEntry("x9", None, 2, 1, 2))
    return [held, working, cancelling, doubtful]


def _book_lines(prefix: str, orders: list) -> list[str]:
    """What `halt explain` says of `_whole_book`'s book, each line after `prefix`."""
    held, working, cancelling, doubtful = orders
    return [
        f"{prefix}book: open positions: {held.strategy} GLD +4",
        f"{prefix}book: working orders: {working.strategy} {working.client_order_id} (the "
        "broker's bk-42)",
        f"{prefix}book: orders with a cancel sent and not settled: {cancelling.strategy} "
        f"{cancelling.client_order_id} (the broker's bk-43); the broker's x9, cancelled by its id",
        f"{prefix}book: orders in doubt: {doubtful.strategy} {doubtful.client_order_id} (no "
        "broker id journaled)",
        f"{prefix}book: the journal's, so compare each position and order at the broker's site "
        "with it",
    ]


def test_status_lists_each_order_in_doubt_and_how_long_it_stands() -> None:
    """A person reads it before a pin back to a release that could give the order up."""
    store, journal = base()
    day, working, cancelling = planned(1, 4), planned(3, 5), planned(4, 6)
    close = replace(planned(2, 4), type=OrderType.MARKET_ON_CLOSE, time_in_force=TimeInForce.CLS)
    for made in (
        read(),
        decision(day, close, working, cancelling),
        *route("InDoubt", day),
        *route("Sending", close),
        *route("Acknowledged", working, broker="bk-1"),
        *route("CancelSent", cancelling, broker="bk-2"),
    ):
        add(journal, made)
    code, out, _ = run(store, "status")
    assert code == ithildin.DONE
    assert lines_of(out, "orders in doubt: ") == [
        f"{NAME} orders in doubt: {day.strategy} {day.client_order_id} (no broker id journaled), "
        f"for the day; {close.strategy} {close.client_order_id} (no broker id journaled), for "
        "the closing auction"
    ]


def test_bare_halt_explain_prints_the_book_where_a_strategy_halt_stands() -> None:
    """#745: a page names no book, so the command a person runs on the laptop lists it."""
    store, journal = base()
    orders = _whole_book(journal)
    _strategy_halt(store)
    code, out, _ = run(store, "halt", "explain")
    assert code == ithildin.DONE
    assert lines_of(out, "book: ") == _book_lines(f"{NAME} ", orders)
    # The book follows the halts, and the closing line stays last.
    assert out.index(lines_of(out, "open halt ")[-1]) < out.index(lines_of(out, "book: ")[0])
    assert out[-1] == END


def test_halt_explain_of_a_strategy_halt_prints_the_book() -> None:
    store, journal = base()
    orders = _whole_book(journal)
    _strategy_halt(store)
    code, out, _ = run(store, "halt", "explain", "--account", NAME, STRATEGY_HALT)
    assert code == ithildin.DONE
    assert out[-5:] == _book_lines("", orders)


@pytest.mark.parametrize("state", ["Intended", "Approved"])
def test_halt_explain_lists_no_order_that_was_never_sent(state: str) -> None:
    """An order never sent rests nowhere at the broker, so no list of the book names it."""
    store, journal = base()
    unsent = planned(1, 4)
    for made in (read(), decision(unsent), *route(state, unsent)):
        add(journal, made)
    _strategy_halt(store)
    _, out, _ = run(store, "halt", "explain", "--account", NAME, STRATEGY_HALT)
    book = [line for line in out if line.startswith("book: ")]
    assert "book: working orders: none" in book, out
    assert not any(unsent.client_order_id in line for line in book), book


def test_halt_explain_of_a_strategy_halt_on_an_empty_journal_says_none_of_each() -> None:
    store, _ = base()
    _strategy_halt(store)
    _, out, _ = run(store, "halt", "explain", "--account", NAME, STRATEGY_HALT)
    for what in (
        "open positions",
        "working orders",
        "orders with a cancel sent and not settled",
        "orders in doubt",
    ):
        assert f"book: {what}: none" in out, what


def test_halt_explain_lists_no_position_a_later_fill_closed() -> None:
    store, journal = base()
    bought, sold = planned(1, 4), planned(2, -4)
    for made in (read(), decision(bought, sold)):
        add(journal, made)
    for order, broker in ((bought, "bk-1"), (sold, "bk-2")):
        for made in route("Filled", order, broker=broker):
            add(journal, made)
    _strategy_halt(store)
    _, out, _ = run(store, "halt", "explain", "--account", NAME, STRATEGY_HALT)
    assert "book: open positions: none" in out


def test_halt_explain_on_a_journal_with_no_entry_says_the_account_holds_nothing() -> None:
    store = Memory()
    put(store, release_pin_key(), json.dumps({"digest": DIGEST}).encode())
    _strategy_halt(store)
    _, out, _ = run(store, "halt", "explain")
    assert lines_of(out, "book: ") == [
        f"{NAME} book: none, since the journal holds no entry, so the account never traded"
    ]


def test_halt_explain_says_a_book_an_unmatched_entry_stops_and_lists_that_entry() -> None:
    store, journal = base()
    _strategy_halt(store)
    add(journal, read())
    seq = add(journal, unmatched_record(broker_record("r1", "5000"), read=2))
    code, out, _ = run(store, "halt", "explain")
    assert code == ithildin.DONE
    assert lines_of(out, f"open halt {seq}: an unmatched record r1")
    (said,) = lines_of(out, "book: ")
    assert said.startswith(f"{NAME} book: cannot be built from the journal: journal {NAME}: ")
    assert said.endswith("Confirm each position and order at the broker's site")


def test_halt_explain_prints_no_book_for_an_account_halt_alone() -> None:
    store, journal = base()
    _whole_book(journal)
    hold(store)
    _, out, _ = run(store, "halt", "explain")
    assert lines_of(out, "book: ") == []
    _, out, _ = run(store, "halt", "explain", "--account", NAME, HALT)
    assert not [line for line in out if line.startswith("book: ")]


def test_halt_explain_with_the_journal_unread_says_the_book_is_not_known() -> None:
    store, _ = base()
    _strategy_halt(store)
    put(store, journal_entry_key(NAME, 2), b"not json")
    _, out, _ = run(store, "halt", "explain")
    assert lines_of(out, "book: ") == [
        f"{NAME} book: not known, since the journal could not be read. Confirm each position and "
        "order at the broker's site"
    ]


def test_halt_explain_names_the_clear_that_released_a_halt() -> None:
    store, journal = base()
    store.blobs[caps_key(NAME)] = json.dumps(
        {"format": 1, "account": NAME, "limits": {}, "release_needs_blob": False}
    ).encode()
    hold(store)
    seq = add(journal, ClearEntry(HALT, None, "confirmed", BY))
    _, out, _ = run(store, "halt", "explain", "--account", NAME, HALT)
    assert out[-1] == f"released: yes, by the clear at entry {seq}, by {WHO}"


def test_halt_explain_shows_a_results_halt_its_inputs_and_the_hold_its_fault_wrote() -> None:
    store, _ = base()
    cause = BlobRef("runs/shadow/2026-12-01/20261201T194000Z/data/result.json", "3" * 64)
    put(
        store,
        result_key("shadow", RUN, DECISION, "execution/recover"),
        result("execution/recover", record("the book differs", cause)),
    )
    hold(store)
    given = f"shadow/{RUN}/20261201T194000Z/execution/recover"
    code, out, _ = run(store, "halt", "explain", "--account", NAME, given)
    assert code == ithildin.DONE
    assert out == [
        f"result {given}: stage execution/recover, release {DIGEST}, decision 2026-12-01T19:40:00Z",
        "reason: the book differs",
        f"the halt it passed on: {cause.key}, SHA-256 {cause.sha256}",
        "restart records: none, since no code writes a restart record yet",
        "a decision's halt ends with its decision, and holds nothing after it",
        f"input: runs/shadow/2026-12-01/20261201T194000Z/data/bars.json, SHA-256 {'2' * 64}",
        f"hold: its fault wrote {HALT}, which holds the account. Read it with "
        f"`ithildin halt explain --account {NAME} {HALT}`",
    ]


def test_halt_explain_shows_a_waiting_instances_halt_by_the_id_the_stall_gives() -> None:
    """#638: the stall alarm prints this id for a halt stored at `core.wait_halt_key`."""
    store, _ = base()
    mark = BlobRef(loss_stop_key(NAME), "4" * 64)
    halt = dataclasses.replace(record("the day's loss could not be read"), unstored=(mark,))
    put(store, wait_halt_key("shadow", RUN, DECISION), result("execution/send", halt))
    given = f"shadow/{RUN}/20261201T194000Z/execution/send/wait-halt"
    code, out, _ = run(store, "halt", "explain", "--account", NAME, given)
    assert code == ithildin.DONE
    assert out[0] == (
        f"result {given}: stage execution/send, release {DIGEST}, decision 2026-12-01T19:40:00Z"
    )
    assert "reason: the day's loss could not be read" in out
    assert any(mark.key in line and mark.sha256 in line for line in out)


def test_the_command_the_stall_prints_runs_as_pasted() -> None:
    """#638: `core.explain_command`'s line, split as a shell splits it, shows the halt."""
    import shlex

    store, _ = base()
    mark = BlobRef(loss_stop_key(NAME), "4" * 64)
    halt = record("the day's loss could not be read", unstored=(mark,))
    put(store, wait_halt_key("shadow", RUN, DECISION), result("execution/send", halt))
    put(store, result_key("shadow", RUN, DECISION, "data"), result("data", halt))
    for stage in ("data", "execution/send/wait-halt"):
        line = explain_command(NAME, "shadow", RUN, "20261201T194000Z", stage)
        argv = shlex.split(line)
        assert argv[:2] == ["ithildin", "halt"]
        code, out, _ = run(store, *argv[1:])
        assert code == ithildin.DONE, out
        assert any(mark.key in one and mark.sha256 in one for one in out)


def test_halt_explain_shows_an_unmatched_entrys_content() -> None:
    store, journal = base()
    add(journal, read())
    seq = add(journal, unmatched_record(broker_record("r1", "5000"), read=2))
    code, out, _ = run(store, "halt", "explain", "--account", NAME, str(seq))
    assert code == ithildin.DONE
    assert out[0] == f"entry {seq}: journaled 2026-10-01T19:40:00Z, 61 days 20 minutes ago"
    assert out[1].startswith("unmatched record r1: ")
    assert any(line.startswith("field ") and "r1" in line for line in out)
    assert out[-1].startswith("released: no, it holds because no clear names it")


@pytest.mark.parametrize(
    ("given", "said"),
    [
        ("not an id", "'not an id' is no halt's id"),
        (HALT.replace("-1", "-2"), "no halt is stored at"),
        ("9", "entry 9 is no unmatched entry, fill in dispute or outside_fill"),
        (f"paper/{RUN}/20261201T194000Z/data", "names the deployment paper, not shadow"),
        (f"shadow/{RUN}/20261201T194000Z/data", "no result is stored at"),
        (
            f"shadow/{RUN}/20261201T194000Z/execution/send/wait-halt",
            "/execution/send/wait-halt.json",
        ),
    ],
)
def test_halt_explain_refuses_an_id_that_names_nothing_stored(given: str, said: str) -> None:
    store, _ = base()
    code, _, err = run(store, "halt", "explain", "--account", NAME, given)
    assert code == ithildin.REFUSED and said in err
    assert err.startswith(f"ithildin: {NAME}: refused: ")


def test_halt_explain_of_an_id_needs_the_account() -> None:
    store, _ = base()
    code, _, err = run(store, "halt", "explain", HALT)
    assert code == ithildin.USAGE
    assert err == (
        "ithildin: a halt's id names no account, so give --account with it. With no id, "
        "`ithildin halt explain` lists every account's open halts and each recent run's halt\n"
    )


def test_the_reading_commands_exit_codes_are_the_tools() -> None:
    assert (reads._DONE, reads._REFUSED, reads._UNREACHABLE) == (
        ithildin.DONE,
        ithildin.REFUSED,
        ithildin.UNREACHABLE,
    )


# What round 1 of the review found: the stop as execution reads it, the run's halt, the release
# test's reads, one failed listing, and each branch and fault no test held.


class Failing(ReadOnly):
    """A store that refuses writes, and fails each read its tables name with one answer."""

    def __init__(self, blobs, answer: str, gets=(), lists=(), heads=()) -> None:
        super().__init__(blobs)
        self.answer = answer
        self.bad_gets, self.bad_lists, self.bad_heads = set(gets), set(lists), set(heads)

    def get(self, key: str) -> bytes:
        if key in self.bad_gets:
            raise StoreUnavailable(key, self.answer)
        return super().get(key)

    def list(self, prefix: str, after: str | None) -> list[str]:
        if prefix in self.bad_lists:
            raise StoreUnavailable(prefix, self.answer)
        return super().list(prefix, after)

    def head(self, key: str):
        if key in self.bad_heads:
            raise StoreUnavailable(key, self.answer)
        return super().head(key)


def run_on(store: Memory, *argv: str, accounts=None) -> tuple[int, list[str], str]:
    """Run one command on `store` itself, such as a `Failing` one, and give its lines."""
    out, err = io.StringIO(), io.StringIO()
    made = Tools(store, no_caller, NoGitHub(), lambda: NOW, writer=WRITER)
    code = ithildin.main(list(argv), tools=accounts or (lambda _: made), out=out, err=err)
    return code, out.getvalue().splitlines(), err.getvalue()


def test_a_stop_blob_with_no_firing_in_the_journal_reads_as_fired_and_says_how_to_clear_it() -> (
    None
):
    from ithildinruntime.core import StopState
    from ithildinruntime.journal import read_stop

    store, _ = base()
    put(store, loss_stop_key(NAME), b"{}")
    view = Journal(store, NAME).view()
    # Execution holds a close after a broker's trade on it too, as on a blob it cannot read.
    state, _ = read_stop(view.stop, lambda: store.get(loss_stop_key(NAME)), NAME)
    assert state is StopState.UNREADABLE
    _, out, _ = run(store, "status")
    assert lines_of(out, "loss stop:") == [
        f"{NAME} loss stop: fired: {loss_stop_key(NAME)} stands, and the journal holds no firing "
        "of it. Its blob was stored 2026-10-01T19:40:00Z, 61 days 20 minutes ago. Its blob holds "
        "no firing this release reads: CodecError, which stops a close after a broker's trade too. "
        f"Clear it with `ithildin stop clear --account {NAME} --fired <entry> --reason <why>`"
    ]


# The bytes a stop's blob can hold that name no firing of `NAME`, which hold a close too.
NO_FIRING = {
    "empty": b"",
    "no firing": b"{}",
    "other bytes": b"\xff\x00",
    "another account's": encode(
        StopBlob("b" * 32, "another", None, None, None, None, "a firing", None)
    ),
}


HOLDS = dict.fromkeys(NO_FIRING, "Its blob holds no firing this release reads: CodecError")
HOLDS["another account's"] = "Its blob holds a firing of another account"


def a_firing_under(held: str) -> tuple[Memory, int]:
    """A journal whose firing stands, and a stop's blob that holds none of the account's."""
    store, journal = base()
    reading = LossReading(Decimal("101"), Decimal("100"), True, NOW.date())
    entry = StopFiredEntry("a" * 32, None, None, None, reading, "the day's loss read past it")
    seq = add(journal, entry)
    put(store, loss_stop_key(NAME), NO_FIRING[held])
    return store, seq


@pytest.mark.parametrize("held", NO_FIRING)
def test_status_names_the_entry_to_clear_where_the_stops_blob_holds_no_firing(held: str) -> None:
    store, seq = a_firing_under(held)
    code, out, _ = run(store, "status")
    (line,) = lines_of(out, "loss stop")
    assert code == ithildin.DONE
    assert f"entry {seq} fired it, because the day's loss read past it" in line
    assert f"`ithildin stop clear --account {NAME} --fired {seq} --reason <why>`" in line
    # Execution holds a close on this blob too, so the line says what the blob holds.
    assert f". {HOLDS[held]}, which stops a close after a broker's trade too. Clear it" in line


def test_a_stop_blob_that_cannot_be_read_is_said_as_execution_reads_it() -> None:
    store, _ = base()
    failing = Failing(store.blobs, "503 SlowDown", gets={loss_stop_key(NAME)})
    code, out, _ = run_on(failing, "status")
    assert code == ithildin.UNREACHABLE
    assert lines_of(out, "loss stop's blob") == [
        f"{NAME} loss stop's blob, without which execution sends no order, could not be read: "
        f"{loss_stop_key(NAME)}: 503 SlowDown"
    ]


def test_bare_halt_explain_lists_a_runs_halt_which_stops_each_new_order_of_the_run() -> None:
    store, _ = base()
    put(store, run_halt_key("shadow", RUN), encode(RunHalt(1, "shadow", RUN, "a fault", NOW)))
    code, out, _ = run(store, "halt", "explain")
    assert code == ithildin.DONE
    assert out == [
        f"{NAME} open halts: none",
        f"{NAME} run {RUN} halt: a fault. Stored 2026-12-01T20:00:00Z, under a minute ago, at "
        f"{run_halt_key('shadow', RUN)}. It stops every new order of the run, and its cancels "
        "still go out",
        END,
    ]


def test_bare_halt_explain_names_each_restart_cap_beside_the_runs_halt() -> None:
    store, _ = base()
    put(store, run_halt_key("shadow", RUN), encode(RunHalt(1, "shadow", RUN, "a fault", NOW)))
    record = CapReached(1, "shadow", RUN, "alpha", 4, 3, 0, 2, "it ended with status 1", NOW)
    put(store, run_cap_key("shadow", RUN, "alpha"), encode(record))
    put(store, run_cap_key("shadow", RUN, "risk"), b"not a record")
    code, out, _ = run(store, "halt", "explain")
    # A record this checkout cannot read is said, and refuses as any such blob does.
    assert code == ithildin.REFUSED
    assert out[2] == (
        f"{NAME} run {RUN} restart cap: alpha ran 4 restarts under its cap of 3, and none of its "
        "2 instances ran. Its last exit: it ended with status 1. Stored 2026-12-01T20:00:00Z, "
        f"under a minute ago, at {run_cap_key('shadow', RUN, 'alpha')}. It halted the run, and "
        "`ithildin halt clear` refuses until the next session's start has run"
    )
    assert out[3].startswith(f"{NAME} run {RUN}'s restart cap record risk.json is not one")


def test_the_hung_supervisor_runbook_names_the_cap_line_halt_explain_prints() -> None:
    """#825: step 4 of the runbook's hung supervisor section reads the cap from this line."""
    doc = (Path(__file__).resolve().parent.parent / "docs" / "what-a-person-runs.md").read_text()
    section = doc.split("#### Bring back a supervisor whose heartbeat stopped\n", 1)[1]
    section = section.split("\n#### ", 1)[0]
    (quoted,) = re.findall(r"prints a `(restart cap: supervisor)` line", section)
    (unread,) = re.findall(r"says its `(restart cap record supervisor\.json [^`]+)`", section)
    store, _ = base()
    put(store, run_halt_key("shadow", RUN), encode(RunHalt(1, "shadow", RUN, "a fault", NOW)))
    record = CapReached(1, "shadow", RUN, "supervisor", 4, 3, 0, 1, "it ended with 137", NOW)
    put(store, run_cap_key("shadow", RUN, "supervisor"), encode(record))
    _, out, _ = run(store, "halt", "explain")
    assert any(f"{NAME} run {RUN} {quoted} ran 4 restarts" in line for line in out), out
    # A record this checkout cannot decode prints the other line the section names.
    put(store, run_cap_key("shadow", RUN, "supervisor"), b"not a record")
    _, out, _ = run(store, "halt", "explain")
    assert any(f"{NAME} run {RUN}'s {unread}: " in line for line in out), out
    # The cap's own section names the same line for any component, as the reader meets it there.
    capped = doc.split("#### Read a component that reached its restart cap\n", 1)[1]
    capped = capped.split("\n#### ", 1)[0]
    (named,) = re.findall(
        r"prints that a `(restart cap record <component>\.json [^`]+)`, "
        r"update the checkout and run it again\.",
        capped,
    )
    assert named.replace("<component>", "supervisor") == unread


def test_the_restart_cap_drill_names_both_cap_lines_halt_explain_prints() -> None:
    """#731: step 4 of the restart cap's drill reads the cap, or an unread record, from these."""
    doc = (Path(__file__).resolve().parent.parent / "docs" / "what-a-person-runs.md").read_text()
    drill = doc.split("#### Drill a restart cap on shadow\n", 1)[1].split("\n#### ", 1)[0]
    (unread,) = re.findall(
        r"prints that its `(restart cap record supervisor\.json [^`]+)`, "
        r"update the checkout and run it again\. The step holds only once the cap's line prints, "
        r"so a record the handler wrote badly still fails it\. "
        r"The update can wait until after step 5",
        drill,
    )
    store, _ = base()
    put(store, run_halt_key("shadow", RUN), encode(RunHalt(1, "shadow", RUN, "a fault", NOW)))
    record = CapReached(1, "shadow", RUN, "supervisor", 1, 3, 0, 1, "it ended with status 7", NOW)
    put(store, run_cap_key("shadow", RUN, "supervisor"), encode(record))
    _, out, _ = run(store, "halt", "explain", "--account", NAME)
    halt = next(i for i, line in enumerate(out) if run_halt_key("shadow", RUN) in line)
    # The cap's line comes right after the run's halt, as the step says.
    assert "prints the run's halt and, on the line after it, the supervisor's restart cap" in drill
    assert out[halt + 1].startswith(f"{NAME} run {RUN} restart cap: supervisor ran 1 restarts")
    put(store, run_cap_key("shadow", RUN, "supervisor"), b"not a record")
    _, out, _ = run(store, "halt", "explain", "--account", NAME)
    assert any(f"{NAME} run {RUN}'s {unread}: " in line for line in out), out
    # A record that cannot be read prints no cap's line, so the step does not hold.
    assert not any("restart cap: supervisor" in line for line in out), out


@pytest.mark.parametrize("key", [release_key, caps_key])
def test_a_release_test_read_the_store_does_not_answer_ends_with_3(key) -> None:
    store, journal = base()
    hold(store)
    data = json.dumps({"account": NAME, "firing": HALT}, sort_keys=True, separators=(",", ":"))
    sha = sha256_of(data.encode())
    put(store, release_key(NAME, sha), data.encode())
    seq = add(journal, ClearEntry(HALT, sha, "confirmed", BY))
    failed = key(NAME, sha) if key is release_key else caps_key(NAME)
    for argv in (["status"], ["halt", "explain"], ["halt", "explain", "--account", NAME, HALT]):
        code, out, _ = run_on(Failing(store.blobs, "503 SlowDown", gets={failed}), *argv)
        assert code == ithildin.UNREACHABLE, argv
    _, out, _ = run_on(Failing(store.blobs, "503 SlowDown", gets={failed}), "status")
    assert lines_of(out, "clear at entry")[0].startswith(
        f"{NAME} clear at entry {seq} of {HALT}, by {WHO}, could not be checked: "
    )


def test_one_folder_that_cannot_be_listed_hides_no_halt_already_listed() -> None:
    store, _ = base()
    hold(store)
    prefix = f"accounts/{NAME}/strategies/"
    code, out, _ = run_on(Failing(store.blobs, "503 SlowDown", lists={prefix}), "status")
    assert code == ithildin.UNREACHABLE
    assert f"{NAME} halts under {prefix} could not be read: {prefix}: 503 SlowDown" in out
    assert lines_of(out, f"open halt {HALT}:")


def test_a_journal_the_store_does_not_answer_ends_with_3_and_the_rest_prints() -> None:
    store, _ = base()
    code, out, _ = run_on(
        Failing(store.blobs, "503 SlowDown", lists={f"journal/{NAME}/"}), "status"
    )
    assert code == ithildin.UNREACHABLE
    assert lines_of(out, "journal")
    assert out[-1].startswith(f"{NAME} not recorded")


@pytest.mark.parametrize(
    ("key", "data", "said"),
    [
        (f"accounts/{NAME}/halts/{HALT}.json", b"not json", f"halt accounts/{NAME}/halts/"),
        (f"accounts/{NAME}/halts/{HALT}.json", b"[]", f"halt accounts/{NAME}/halts/"),
        (account_lease_key(NAME), b"{}", "account's lease is not one this checkout reads"),
        (heartbeat_key("shadow", "monitoring", NOW), b"[]", "newest ping record is not one"),
    ],
)
def test_a_blob_this_checkout_cannot_read_is_said_and_ends_with_1(
    key: str, data: bytes, said: str
) -> None:
    store, _ = base()
    put(store, key, data)
    code, out, _ = run(store, "status")
    assert code == ithildin.REFUSED
    assert any(said in line for line in out), out
    assert out[-1].startswith(f"{NAME} not recorded")


def test_status_says_how_each_recent_run_ended_and_reads_no_older_run() -> None:
    store, _ = base()
    put(store, "runs/shadow/2026-11-30/stop.json", b"{}")
    put(store, "runs/shadow/2026-11-29/stop.json", b"{}")
    _, out, _ = run(store, "status")
    assert lines_of(out, "run ") == [
        f"{NAME} run 2026-11-30: stopped cleanly. Its supervisor's starts used none, since no "
        "supervisor start is stored",
        f"{NAME} run 2026-11-30: no stage has stored a result yet",
    ]


def test_status_reads_the_newest_heartbeat_and_none_older_than_a_day() -> None:
    store, _ = base()
    for minutes in (5, 2):
        at = NOW - timedelta(minutes=minutes)
        put(
            store,
            heartbeat_key("shadow", "supervisor", at),
            encode(Heartbeat(1, f"s{minutes}", at, None)),
        )
    old = NOW - timedelta(days=2)
    put(store, heartbeat_key("shadow", "monitoring", old), encode(PingRecord(1, "m", old, False)))
    _, out, _ = run(store, "status")
    assert lines_of(out, "supervisor's") == [
        f"{NAME} supervisor's last heartbeat: 2026-12-01T19:58:00Z, 2 minutes ago, from s2",
        f"{NAME} supervisor's last heartbeat: restart switches not read in this beat",
    ]
    assert lines_of(out, "newest ping record") == [
        f"{NAME} newest ping record: none stored since 2026-11-30T20:00:00Z"
    ]


@pytest.mark.parametrize(
    ("positions", "said"),
    [
        ((("supervisor", "on"), ("execution", "on")), "all on (2)"),
        (
            (("supervisor", "on"), ("execution", "off"), ("risk", "absent")),
            "on but for execution off, risk absent",
        ),
    ],
)
def test_status_names_each_restart_switch_the_beat_carries_that_is_not_on(positions, said):
    """#651: the switch's position travels in every heartbeat, which status prints."""
    store, _ = base()
    at = NOW - timedelta(minutes=1)
    restarts = tuple(SwitchPosition(c, p) for c, p in positions)
    put(
        store,
        heartbeat_key("shadow", "supervisor", at),
        encode(Heartbeat(2, "s1", at, restarts)),
    )
    _, out, _ = run(store, "status")
    assert f"{NAME} supervisor's last heartbeat: restart switches {said}" in out


def test_a_ping_record_whose_time_has_no_zone_is_shown_as_stored() -> None:
    store, _ = base()
    body = json.dumps({"at": "2026-12-01T19:55:00", "writer": "m", "withheld": False})
    put(store, heartbeat_key("shadow", "monitoring", NOW), body.encode())
    code, out, _ = run(store, "status")
    assert code == ithildin.DONE
    assert f"{NAME} newest ping record: at 2026-12-01T19:55:00, from m, not withheld" in out


def test_stored_text_prints_its_control_characters_as_escapes() -> None:
    store, _ = base()
    hold(store, "ok\x1b[2K\x1b[1A")
    _, out, _ = run(store, "status")
    halt = lines_of(out, f"open halt {HALT}:")[0]
    assert "\x1b" not in halt and "ok\\x1b[2K\\x1b[1A" in halt


def test_one_accounts_fault_hides_no_other_account() -> None:
    store, _ = base()
    other = dataclasses.replace(SHADOW, name="shadow2")

    def tools(place):
        if place.name == NAME:
            raise RuntimeError("no store")
        return Tools(ReadOnly(store.blobs), no_caller, NoGitHub(), lambda: NOW, writer=WRITER)

    import ithildinruntime.runtime.ithildin as tool

    saved = tool.ACCOUNTS
    tool.ACCOUNTS = {NAME: SHADOW, "shadow2": other}
    try:
        code, out, err = run_on(store, "status", accounts=tools)
    finally:
        tool.ACCOUNTS = saved
    assert code == ithildin.REFUSED
    assert err == f"ithildin: {NAME}: failed: RuntimeError: no store\n"
    assert out and all(line.startswith("shadow2 ") for line in out)


def test_halt_explain_shows_a_fill_in_dispute() -> None:
    store, journal = base()
    one = planned(1, 4)
    for made in (read(), decision(one), *route("Acknowledged", one)):
        add(journal, made)
    part = fill("f1", "b1", 1)
    add(journal, filled(part))
    seq = add(journal, disputed(dataclasses.replace(part, qty=Decimal(2))))
    code, out, _ = run(store, "halt", "explain", "--account", NAME, str(seq))
    assert code == ithildin.DONE
    assert out[1] == "a fill in dispute: a repeat of a fill whose content differs from the first"
    assert "field qty: 2" in out
    assert out[-1].startswith("released: no, it holds because no clear names it")
    # Both contents, by the entry that holds each, and what a clear leaves the book holding.
    assert out[2].startswith(f"both contents of the fill f1: entry {seq - 1} holds 1 of 'GLD' at ")
    assert f", and entry {seq} holds 2 of 'GLD' at " in out[2]
    assert KEEPS_FIRST in out
    assert out[-1].endswith(
        f"`ithildin halt clear --account {NAME} {seq} --reason <why>`, once the broker's own "
        "record of the fill shows the first content"
    )
    # Only an unmatched fill can be confirmed, so the line names no confirmation.
    assert "fill confirm" not in out[-1]


def test_halt_explain_of_a_disputed_fill_a_person_brought_in_names_the_entry_that_keeps_it() -> (
    None
):
    """The `outside_fill` moved the book and holds no content, so its number is no use here."""
    store, journal = base()
    add(journal, read())
    one, two = fill("x::1", "x-1", 1), fill("x::2", "x-2", 1)
    outside = bring_in(journal, one, two, account=NAME)
    _, kept = journal.view().outside_fills[outside].entry.entries
    seq = add(journal, disputed(dataclasses.replace(two, qty=Decimal(2))))
    _, out, _ = run(store, "halt", "explain", "--account", NAME, str(seq))
    assert out[2].startswith(f"both contents of the fill x::2: entry {kept} holds 1 of 'GLD' at ")
    assert f", and entry {seq} holds 2 of 'GLD' at " in out[2]


def test_a_fill_in_dispute_is_an_open_halt_until_a_clear_releases_it() -> None:
    store, journal = base()
    put(store, caps_key(NAME), no_blob_needed())
    one = planned(1, 4)
    for made in (read(), decision(one), *route("Acknowledged", one)):
        add(journal, made)
    part = fill("f1", "b1", 1)
    add(journal, filled(part))
    seq = add(journal, disputed(dataclasses.replace(part, qty=Decimal(2))))
    said = "the fill f1 in dispute, a repeat whose content differs from the first"
    _, out, _ = run(store, "status")
    (line,) = [line for line in out if said in line]
    assert str(seq) in line
    _, out, _ = run(store, "halt", "explain", "--account", NAME)
    assert any(said in line for line in out)
    add(journal, ClearEntry(str(seq), None, "looked at", BY))
    _, out, _ = run(store, "status")
    assert not any(said in line for line in out)
    _, out, _ = run(store, "halt", "explain", "--account", NAME, str(seq))
    assert out[-1].startswith("released: yes"), out[-1]


def test_halt_explain_of_a_result_that_succeeded_and_of_a_halt_with_the_journal_unread() -> None:
    store, _ = base()
    put(store, result_key("shadow", RUN, DECISION, "data"), result("data", None))
    _, out, _ = run(
        store, "halt", "explain", "--account", NAME, f"shadow/{RUN}/20261201T194000Z/data"
    )
    assert out[1] == "halt: none, the decision succeeded at this stage"
    hold(store)
    put(store, journal_entry_key(NAME, 2), b"not json")
    code, out, _ = run(store, "halt", "explain", "--account", NAME, HALT)
    assert code == ithildin.REFUSED
    assert out[-1] == "released: unknown, since the journal could not be read"


def test_halt_explain_shows_found_outputs_restarts_and_a_capture_stored_since() -> None:
    from ithildinruntime.core import RestartRecord

    store, _ = base()
    output = BlobRef("runs/shadow/2026-12-01/20261201T194000Z/data/bars.json", "4" * 64)
    put(store, "runs/shadow/2026-12-01/20261201T194000Z/data/snap.json", b"snap")
    capture = BlobRef("runs/shadow/2026-12-01/20261201T194000Z/data/snap.json", sha256_of(b"snap"))
    restart = RestartRecord(1, "data", 2, 1, None, "Traceback: boom")
    made = HoldBlob(
        1, NAME, "book_differs", DECISION, HaltRecord("r", None, (restart,), (output,), (capture,))
    )
    put(store, f"accounts/{NAME}/halts/{HALT}.json", encode(made))
    _, out, _ = run(store, "halt", "explain", "--account", NAME, HALT)
    assert f"output it found: {output.key}, SHA-256 {output.sha256}" in out
    assert f"capture stored since the halt: {capture.key}, SHA-256 {capture.sha256}" in out
    assert (
        "restart record: data, restart 2, exit status 1, signal None, error output ending "
        "'Traceback: boom'"
    ) in out


def test_halt_explain_of_a_result_names_only_the_hold_its_own_decision_wrote() -> None:
    store, _ = base()
    put(store, result_key("shadow", RUN, DECISION, "data"), result("data", record("r")))
    other = "execution-book_differs-20261201T184000Z-1"
    put(store, f"accounts/{NAME}/halts/{other}.json", b"{}")
    _, out, _ = run(
        store, "halt", "explain", "--account", NAME, f"shadow/{RUN}/20261201T194000Z/data"
    )
    assert not [line for line in out if line.startswith("hold:")]


def test_halt_explain_names_the_newest_clear_that_released_a_halt() -> None:
    store, journal = base()
    store.blobs[caps_key(NAME)] = json.dumps(
        {"format": 1, "account": NAME, "limits": {}, "release_needs_blob": False}
    ).encode()
    hold(store)
    add(journal, ClearEntry(HALT, None, "first", BY))
    seq = add(journal, ClearEntry(HALT, None, "second", BY))
    _, out, _ = run(store, "halt", "explain", "--account", NAME, HALT)
    assert out[-1] == f"released: yes, by the clear at entry {seq}, by {WHO}"


def test_an_off_switch_the_store_does_not_answer_is_said_as_execution_reads_it() -> None:
    store, _ = base()
    key = off_switch_key(NAME, "drill_rest")
    code, out, _ = run_on(Failing(store.blobs, "503 SlowDown", gets={key}), "status")
    assert code == ithildin.UNREACHABLE
    assert lines_of(out, "strategy drill_rest") == [
        f"{NAME} strategy drill_rest's off switch, which execution then reads as halting, "
        f"could not be read: {key}: 503 SlowDown"
    ]


# What round 2 of the review found: each wording case of the loss stop, the run's halt and each
# stage's newest halt on their fault paths, and each round 1 fix no test failed on.


def _past_verdict(name: str):
    made = verdict(name)
    loss = LossReading(Decimal("101"), Decimal("100"), True, NOW.date())
    return dataclasses.replace(made, verdict=dataclasses.replace(made.verdict, loss=loss))


def _stop_case(case: str) -> tuple[Memory, str]:
    """A store in one of the loss stop's states, and the whole line status must print for it."""
    store, journal = base()
    key = loss_stop_key(NAME)
    clear = f"Clear it with `ithildin stop clear --account {NAME} --fired"
    stored = "Its blob was stored 2026-10-01T19:40:00Z, 61 days 20 minutes ago."
    reading = LossReading(Decimal("101"), Decimal("100"), True, NOW.date())
    if case == "unread journal, no blob":
        put(store, journal_entry_key(NAME, 2), b"not json")
        return store, (
            f"{NAME} loss stop: no blob is stored, and whether a firing stands is not known, "
            "since the journal could not be read"
        )
    if case == "unread journal, a blob":
        put(store, journal_entry_key(NAME, 2), b"not json")
        put(store, key, encode(StopBlob("b" * 32, NAME, None, None, None, None, "a firing", None)))
        return store, (
            f"{NAME} loss stop: fired: {key} stands, and the journal could not be read to say "
            f"which firing. {stored} Run the command again once the journal can be read, which "
            "names the entry to clear"
        )
    if case == "unread journal, a blob with no firing":
        put(store, journal_entry_key(NAME, 2), b"not json")
        put(store, key, b"{}")
        return store, (
            f"{NAME} loss stop: fired: {key} stands, and the journal could not be read to say "
            f"which firing. {stored} {HOLDS['no firing']}, which stops a close after a broker's "
            "trade too. Run the command again once the journal can be read, which names the entry "
            "to clear"
        )
    if case == "a verdict alone":
        one, two = planned(1, 4), planned(2, 3)
        add(journal, read())
        add(journal, decision(one, two))
        add(journal, IntentEntry(3, one))
        add(journal, _past_verdict(one.client_order_id))
        add(journal, IntentEntry(3, two))
        newest = add(journal, _past_verdict(two.client_order_id))
        return store, (
            f"{NAME} loss stop: fired: the verdict at entry {newest} read the loss past it. No "
            f"blob is stored. {clear} <entry> --reason <why>`"
        )
    entry = StopFiredEntry("a" * 32, None, None, None, reading, "the day's loss read past it")
    seq = add(journal, entry)
    if case == "a firing with no blob":
        return store, (
            f"{NAME} loss stop: fired: entry {seq} fired it, because the day's loss read past "
            f"it. No blob is stored. {clear} {seq} --reason <why>`"
        )
    # A cleared firing whose blob a delete did not remove.
    data = encode(StopBlob(entry.firing, NAME, None, None, None, reading, entry.reason, seq))
    tag = store.create(key, data, sha256_of(data))
    add(journal, StopStoredEntry(seq, tag))
    add(journal, StopClearedEntry(seq, "confirmed", BY))
    return store, (
        f"{NAME} loss stop: fired: {key} stands, and the journal holds no firing of it. It may "
        f"be a cleared firing's blob a clear's delete did not remove. {stored} {clear} <entry> "
        "--reason <why>`"
    )


@pytest.mark.parametrize(
    "case",
    [
        "unread journal, no blob",
        "unread journal, a blob",
        "unread journal, a blob with no firing",
        "a verdict alone",
        "a firing with no blob",
        "a covered blob",
    ],
)
def test_each_case_of_the_loss_stop_is_said_in_the_latchs_words(case: str) -> None:
    store, said = _stop_case(case)
    _, out, _ = run(store, "status")
    assert lines_of(out, "loss stop:") == [said]


def test_a_stage_shows_only_its_latest_result() -> None:
    store, _ = base()
    for hours, halt in ((3, "older"), (1, None)):
        at = DECISION - timedelta(hours=hours)
        put(store, result_key("shadow", RUN, at, "data"), result("data", halt and record(halt)))
    _, out, _ = run(store, "status")
    assert lines_of(out, f"run {RUN} stage data") == [
        f"{NAME} run {RUN} stage data: decision 20261201T184000Z, stored {AGO}, succeeded"
    ]


@pytest.mark.parametrize(
    ("failing", "data", "code", "said"),
    [
        (True, None, ithildin.UNREACHABLE, f"run {RUN}'s halt could not be read"),
        (False, b"{}", ithildin.REFUSED, f"run {RUN}'s halt is not one this checkout reads"),
    ],
)
@pytest.mark.parametrize("argv", [["status"], ["halt", "explain"]])
def test_a_runs_halt_that_cannot_be_read_is_said_and_the_run_reads_halted(
    failing: bool, data: bytes | None, code: int, said: str, argv: list[str]
) -> None:
    store, _ = base()
    key = run_halt_key("shadow", RUN)
    put(store, key, data or encode(RunHalt(1, "shadow", RUN, "a fault", NOW)))
    gets = {key} if failing else set()
    got, out, _ = run_on(Failing(store.blobs, "503 SlowDown", gets=gets), *argv)
    assert got == code
    assert any(line.startswith(f"{NAME} {said}") for line in out), out
    if argv == ["status"]:
        assert lines_of(out, f"run {RUN}:")[0].startswith(f"{NAME} run {RUN}: halted. ")


def test_a_result_or_a_start_this_checkout_cannot_read_is_said_and_ends_with_1() -> None:
    store, _ = base()
    put(store, result_key("shadow", RUN, DECISION, "data"), b"{}")
    put(store, supervisor_start_key("shadow", RUN, "boot1", 1), b"{}")
    code, out, _ = run(store, "status")
    assert code == ithildin.REFUSED
    assert lines_of(out, "result runs/shadow/2026-12-01/20261201T194000Z/data/result.json is not")
    assert lines_of(out, f"supervisor start {supervisor_start_key('shadow', RUN, 'boot1', 1)}")


def test_no_halt_found_where_a_folder_failed_says_so() -> None:
    store, _ = base()
    prefix = f"accounts/{NAME}/strategies/"
    _, out, _ = run_on(Failing(store.blobs, "503 SlowDown", lists={prefix}), "status")
    assert f"{NAME} open halts: none in the folders listed" in out


def test_with_no_aws_login_a_reading_command_ends_unreached_naming_the_account() -> None:
    from ithildinruntime.runtime.ithildin.release_check import Unreachable

    def tools(place):
        raise Unreachable("no AWS login was found. Sign in with aws login and run it again")

    store, _ = base()
    for argv in (["status"], ["halt", "explain"]):
        code, out, err = run_on(store, *argv, accounts=tools)
        assert (code, out) == (ithildin.UNREACHABLE, [])
        assert err == (
            f"ithildin: {NAME}: not reached: no AWS login was found. Sign in with aws login and "
            "run it again\n"
        )


def test_a_release_blob_the_store_does_not_answer_is_said_with_its_key_and_answer() -> None:
    store, journal = base()
    hold(store)
    data = json.dumps({"account": NAME, "firing": HALT}, sort_keys=True, separators=(",", ":"))
    sha = sha256_of(data.encode())
    put(store, release_key(NAME, sha), data.encode())
    add(journal, ClearEntry(HALT, sha, "confirmed", BY))
    failing = Failing(store.blobs, "403 AccessDenied", gets={release_key(NAME, sha)})
    code, out, _ = run_on(failing, "halt", "explain", "--account", NAME, HALT)
    assert code == ithildin.REFUSED
    assert (
        f"a blob the release test reads could not be read: {release_key(NAME, sha)}: "
        "403 AccessDenied"
    ) in out
    assert out[-1].startswith("released: no, it holds because its release blob ")
    assert "could not be read" in out[-1]


def test_a_clear_whose_release_blob_is_not_stored_released_nothing() -> None:
    store, journal = base()
    hold(store)
    seq = add(journal, ClearEntry(HALT, "9" * 64, "no blob", BY))
    _, out, _ = run(store, "status")
    assert lines_of(out, "clear at entry") == [
        f"{NAME} clear at entry {seq} of {HALT}, by {WHO}, released nothing: its release blob "
        f"{release_key(NAME, '9' * 64)} is not stored. Today it still holds"
    ]


def test_a_capture_with_other_bytes_is_not_stored_and_one_unread_is_not_called_so() -> None:
    store, _ = base()
    key = "runs/shadow/2026-12-01/20261201T194000Z/data/snap.json"
    put(store, key, b"other bytes")
    capture = BlobRef(key, sha256_of(b"snap"))
    made = HoldBlob(1, NAME, "book_differs", DECISION, record("r", None, (capture,)))
    put(store, f"accounts/{NAME}/halts/{HALT}.json", encode(made))
    _, out, _ = run(store, "halt", "explain", "--account", NAME, HALT)
    assert any(line.startswith(f"capture not stored: {key}") for line in out)
    failing = Failing(store.blobs, "503 SlowDown", heads={key})
    code, out, _ = run_on(failing, "halt", "explain", "--account", NAME, HALT)
    assert code == ithildin.UNREACHABLE
    assert f"capture {key} could not be read: {key}: 503 SlowDown" in out
    assert not [line for line in out if line.startswith("capture not stored")]


def test_the_exit_code_is_the_worst_of_every_failed_read() -> None:
    store, _ = base()
    # The kill switch is read first, so the worst answer comes before the last one.
    off = off_switch_key(NAME, "drill_rest")
    failing = Failing(store.blobs, "403 AccessDenied", gets={off})
    head = failing.head

    def refused(key: str):
        if key == kill_switch_key(NAME):
            raise StoreUnavailable(key, "503 SlowDown")
        return head(key)

    failing.head = refused  # type: ignore[method-assign]
    code, _, _ = run_on(failing, "status")
    assert code == ithildin.UNREACHABLE


def test_stored_text_cannot_forge_a_line_or_hide_behind_c1_or_bidi_controls() -> None:
    store, _ = base()
    hold(store, "ok\nshadow1 open halts: none \x9b2K ‮")
    _, out, _ = run(store, "status")
    halt = lines_of(out, f"open halt {HALT}:")
    assert len(halt) == 1 and "\x9b" not in halt[0] and "‮" not in halt[0]
    assert "ok shadow1 open halts: none \\x9b2K \\u202e" in halt[0]
    assert f"{NAME} open halts: none" not in out


def test_one_accounts_fault_prints_its_line_with_controls_escaped() -> None:
    store, _ = base()

    def tools(place):
        raise RuntimeError("bad\x1b[2K")

    _, _, err = run_on(store, "status", accounts=tools)
    assert err == f"ithildin: {NAME}: failed: RuntimeError: bad\\x1b[2K\n"


def test_a_ping_time_that_cannot_be_read_is_shown_as_stored() -> None:
    store, _ = base()
    body = json.dumps({"at": "garbage", "writer": "m", "withheld": False})
    put(store, heartbeat_key("shadow", "monitoring", NOW), body.encode())
    code, out, _ = run(store, "status")
    assert code == ithildin.DONE
    assert f"{NAME} newest ping record: at garbage, from m, not withheld" in out


def test_a_folder_under_runs_that_is_no_run_is_not_listed() -> None:
    store, _ = base()
    put(store, "runs/shadow/notes/x", b"")
    put(store, "runs/shadow/2026-11-30_2026-12-01/stop.json", b"")
    _, out, _ = run(store, "status")
    assert lines_of(out, "run") == [f"{NAME} runs: none of deployment shadow since 2026-11-30"]


def test_halt_explain_of_an_entry_with_the_journal_unread_says_so() -> None:
    store, _ = base()
    put(store, journal_entry_key(NAME, 2), b"not json")
    code, out, err = run(store, "halt", "explain", "--account", NAME, "2")
    assert (code, err) == (ithildin.REFUSED, "")
    assert len(out) == 1 and out[0].startswith("journal could not be read:")


# What round 3 of the review found: the reads round 2 added on their fault paths, and the
# assertions that let a mutant through.


def test_an_id_that_is_none_is_refused_with_a_whole_example() -> None:
    store, _ = base()
    _, _, err = run(store, "halt", "explain", "--account", NAME, "not an id")
    assert err == (
        f"ithildin: {NAME}: refused: 'not an id' is no halt's id: a decision's result key, such "
        "as shadow/2026-12-01/20261201T194000Z/data, an account halt's name, <strategy>/<name> "
        "for a strategy halt, or the number of an unmatched entry, a fill in dispute or an "
        "outside_fill\n"
    )


def test_a_failed_release_test_read_is_said_once_however_often_it_is_read() -> None:
    store, journal = base()
    hold(store)
    data = json.dumps({"account": NAME, "firing": HALT}, sort_keys=True, separators=(",", ":"))
    sha = sha256_of(data.encode())
    put(store, release_key(NAME, sha), data.encode())
    add(journal, ClearEntry(HALT, sha, "confirmed", BY))
    failing = Failing(store.blobs, "503 SlowDown", gets={release_key(NAME, sha)})
    _, out, _ = run_on(failing, "status")
    assert len([line for line in out if "a blob the release test reads could not be" in line]) == 1


def test_no_halts_folder_listed_says_open_halts_are_not_known() -> None:
    store, _ = base()
    folders = {f"accounts/{NAME}/halts/", f"accounts/{NAME}/strategies/"}
    _, out, _ = run_on(Failing(store.blobs, "503 SlowDown", lists=folders), "status")
    assert f"{NAME} open halts: not known, since no halts folder could be listed" in out


@pytest.mark.parametrize(
    ("answer", "code"), [("503 SlowDown", ithildin.UNREACHABLE), (None, ithildin.REFUSED)]
)
def test_an_unmatched_entrys_time_that_cannot_be_read_is_said(answer, code) -> None:
    store, journal = base()
    add(journal, read())
    seq = add(journal, unmatched_record(broker_record("r1", "5000"), read=2))
    key = journal_entry_key(NAME, seq)
    lines: list[str] = []
    if answer is None:
        # An entry before it whose bytes changed no longer chains, which halts the journal's walk.
        before = journal_entry_key(NAME, seq - 1)
        put(store, before, store.blobs[before].replace(b"2026-10-01", b"2026-10-02", 1))
        reader = reads._Reader(store, lines.append)
    else:
        reader = reads._Reader(Failing(store.blobs, answer, gets={key}), lines.append)
    assert reads._entry_time(reader, SHADOW, seq, NOW) == "at an unknown time"
    assert reader.code == code
    assert len(lines) == 1 and lines[0].startswith(f"entry {seq} could not be read: ")


def test_a_login_botocore_cannot_load_ends_unreached_and_asks_to_sign_in(monkeypatch) -> None:
    import ithildinruntime.runtime.ithildin as tool

    def expired(*given):
        raise RuntimeError("Unable to load a existing login session")

    monkeypatch.setattr(tool, "profile_source", lambda profile: "ithildin-owner")
    monkeypatch.setattr(tool, "of_profile", expired)
    out, err = io.StringIO(), io.StringIO()
    assert ithildin.main(["status"], out=out, err=err) == ithildin.UNREACHABLE
    assert err.getvalue() == (
        f"ithildin: {NAME}: not reached: the AWS login of profile ithildin-shadow could not be "
        "loaded (RuntimeError). Sign in with aws login --profile ithildin-owner and run it again\n"
    )


def test_a_ping_time_with_an_offset_prints_in_utc() -> None:
    store, _ = base()
    body = json.dumps({"at": "2026-12-01T20:00:00+01:00", "writer": "m", "withheld": False})
    put(store, heartbeat_key("shadow", "monitoring", NOW), body.encode())
    _, out, _ = run(store, "status")
    said = f"{NAME} newest ping record: 2026-12-01T19:00:00Z, 1 hour ago, from m, not withheld"
    assert said in out


def test_running_counts_only_a_folder_that_is_a_run() -> None:
    from ithildinruntime.runtime.ithildin.release_check import running

    store, _ = base()
    put(store, "runs/shadow/notes/starts/x", b"not a start")
    put(store, "runs/shadow/2026-11-30_2026-12-01/starts/b/000001.json", b"not a start")
    assert running(ReadOnly(store.blobs), SHADOW, NOW) == {DIGEST: "the pin"}


# What round 4 of the review found: a stage whose latest result cannot be read hides no later
# stage, and a login that needs an extra installed says so.


@pytest.mark.parametrize(
    ("failing", "code"), [(True, ithildin.UNREACHABLE), (False, ithildin.REFUSED)]
)
def test_a_stage_whose_result_cannot_be_read_hides_no_later_stage(failing: bool, code: int) -> None:
    store, _ = base()
    data = result_key("shadow", RUN, DECISION, "data")
    put(store, data, result("data", None) if failing else b"{}")
    put(store, result_key("shadow", RUN, DECISION, "monitoring"), result("monitoring", None))
    gets = {data} if failing else set()
    got, out, _ = run_on(Failing(store.blobs, "503 SlowDown", gets=gets), "status")
    assert got == code
    said = (
        f"{NAME} run {RUN}'s result of data could not be read: {data}: 503 SlowDown"
        if failing
        else f"{NAME} result {data} is not one this checkout reads"
    )
    assert any(line.startswith(said) for line in out), out
    assert lines_of(out, f"run {RUN} stage monitoring") == [
        f"{NAME} run {RUN} stage monitoring: decision 20261201T194000Z, stored {AGO}, succeeded"
    ]


def test_a_login_that_needs_the_extra_installed_says_to_run_with_it(monkeypatch) -> None:
    import ithildinruntime.runtime.ithildin as tool

    class MissingDependencyException(Exception):
        pass

    def bare(*given):
        raise MissingDependencyException("botocore[crt] is needed")

    monkeypatch.setattr(tool, "profile_source", lambda profile: "ithildin-owner")
    monkeypatch.setattr(tool, "of_profile", bare)
    out, err = io.StringIO(), io.StringIO()
    assert ithildin.main(["status"], out=out, err=err) == ithildin.UNREACHABLE
    assert err.getvalue() == (
        f"ithildin: {NAME}: not reached: the AWS login of profile ithildin-shadow could not be "
        "loaded (MissingDependencyException). Run the tool with uv run --locked --extra "
        "ithildin, which installs what an aws login needs\n"
    )


# What #368 adds: when each stage's latest result was stored, and each stage's results after the
# account's newest clear, which tell a person a store outage is over.


class Stamped(ReadOnly):
    """A store that refuses writes and gives each key its own stored time, to the microsecond.

    `Memory.head` gives every blob `STORED`, so a test that compares stored times on it would
    compare equal times and pass or fail by accident. `refused` names keys whose `head` gets no
    answer, `gone` keys whose `head` finds no blob, and `unread` keys whose `get` gets no answer.
    """

    def __init__(self, blobs, stamps: dict[str, datetime], refused=(), gone=(), unread=()) -> None:
        super().__init__(blobs)
        self.stamps, self.refused, self.heads = stamps, set(refused), []
        self.gone, self.unread = set(gone), set(unread)

    def get(self, key: str) -> bytes:
        if key in self.unread:
            raise StoreUnavailable(key, "503 SlowDown")
        return super().get(key)

    def head(self, key: str) -> StoredBlob:
        self.heads.append(key)
        if key in self.refused:
            raise StoreUnavailable(key, "503 SlowDown")
        if key in self.gone:
            raise BlobMissing(key, "404 NoSuchKey")
        blob = super().head(key)
        return StoredBlob(blob.ref, blob.etag, self.stamps.get(key, STORED))


def at(hour: int, minute: int, second: int = 0, micro: int = 0) -> datetime:
    return datetime(2026, 12, 1, hour, minute, second, micro, tzinfo=UTC)


def decided(hour: int, minute: int) -> datetime:
    return datetime(2026, 12, 1, hour, minute, tzinfo=UTC)


def results_of(store: Memory, stage: str, *made: tuple[datetime, str | None, datetime]) -> dict:
    """Store `stage`'s results, each (decision, its halt or None, stored at), and stamp each."""
    stamps = {}
    for when, halt, stored in made:
        key = result_key("shadow", RUN, when, stage)
        put(store, key, result(stage, halt and record(halt)))
        stamps[key] = stored
    return stamps


def explain(decision: str, stage: str) -> str:
    return f"`ithildin halt explain --account {NAME} shadow/{RUN}/{decision}/{stage}`"


def test_each_stages_latest_result_says_when_the_store_stored_it() -> None:
    store, _ = base()
    stamps = results_of(store, "data", (decided(19, 40), None, at(19, 41, 2, 999999)))
    stamps |= results_of(store, "monitoring", (decided(19, 40), "late", at(19, 44, 59)))
    code, out, _ = run_on(Stamped(store.blobs, stamps), "status")
    assert code == ithildin.DONE
    assert lines_of(out, f"run {RUN} stage") == [
        f"{NAME} run {RUN} stage data: decision 20261201T194000Z, stored 2026-12-01T19:41:02Z, "
        "18 minutes ago, succeeded",
        f"{NAME} run {RUN} stage monitoring: decision 20261201T194000Z, stored "
        f"2026-12-01T19:44:59Z, 15 minutes ago, which halted: late. Read it with "
        f"{explain('20261201T194000Z', 'monitoring')}",
    ]


def test_a_stage_whose_stored_time_cannot_be_read_says_one_line_and_hides_no_later_stage() -> None:
    store, journal = base()
    hold(store)
    clear = add(journal, ClearEntry(HALT, None, "the store answers again", BY))
    stamps = {journal_entry_key(NAME, clear): at(18, 50)}
    stamps |= results_of(store, "data", (decided(19, 40), None, at(19, 41)))
    stamps |= results_of(store, "monitoring", (decided(19, 40), None, at(19, 45)))
    data = result_key("shadow", RUN, decided(19, 40), "data")
    frozen = Stamped(store.blobs, stamps, refused={data})
    code, out, _ = run_on(frozen, "status")
    assert code == ithildin.UNREACHABLE
    assert [line for line in out if data in line] == [
        f"{NAME} the stored time of run {RUN}'s result of data could not be read: {data}: "
        "503 SlowDown"
    ]
    assert frozen.heads.count(data) == 1
    assert lines_of(out, f"run {RUN} stage") == [
        f"{NAME} run {RUN} stage data: decision 20261201T194000Z, stored at a time unread, "
        "succeeded",
        f"{NAME} run {RUN} stage monitoring: decision 20261201T194000Z, stored "
        "2026-12-01T19:45:00Z, 15 minutes ago, succeeded",
    ]
    assert lines_of(out, "after the clear") == [
        f"{NAME} after the clear, stage data: decision 20261201T194000Z of run {RUN} cannot be "
        "placed before or after it, since its stored time was not read",
        f"{NAME} after the clear, stage monitoring: its first result stored after it is its "
        f"latest, decision 20261201T194000Z of run {RUN}",
    ]
    assert out[-1].startswith(f"{NAME} not recorded")


def test_a_first_result_after_the_clear_that_halted_is_named_behind_a_later_success() -> None:
    store, journal = base()
    hold(store)
    clear = add(journal, ClearEntry(HALT, None, "the store answers again", BY))
    stamps = {journal_entry_key(NAME, clear): at(18, 50, 30)}
    stamps |= results_of(
        store,
        "data",
        (decided(18, 20), None, at(18, 21)),
        (decided(18, 40), "the store did not answer", at(18, 41)),
        (decided(19, 0), "the store did not answer", at(19, 1, 7)),
        (decided(19, 40), None, at(19, 41)),
    )
    stamps |= results_of(store, "monitoring", (decided(18, 40), "late", at(18, 45)))
    _, out, _ = run_on(Stamped(store.blobs, stamps), "status")
    assert lines_of(out, "newest clear") == [
        f"{NAME} newest clear: entry {clear}, a clear of {HALT}, by {WHO}, stored "
        "2026-12-01T18:50:30Z, 1 hour 9 minutes ago"
    ]
    assert lines_of(out, "after the clear") == [
        f"{NAME} after the clear, stage data: its first result stored after it is decision "
        f"20261201T190000Z of run {RUN}, stored 2026-12-01T19:01:07Z, 58 minutes ago, which "
        f"halted: the store did not answer. Read it with {explain('20261201T190000Z', 'data')}",
        f"{NAME} after the clear, stage monitoring: no result stored after it",
    ]


def test_a_stop_cleared_newer_than_a_clear_is_the_newest_clear() -> None:
    store, journal = base()
    hold(store)
    clear = add(journal, ClearEntry(HALT, None, "the store answers again", BY))
    reading = LossReading(Decimal("101"), Decimal("100"), True, NOW.date())
    fired = add(journal, StopFiredEntry("a" * 32, None, None, None, reading, "past it"))
    add(journal, StopStoredEntry(fired, '"tag"'))
    cleared = add(journal, StopClearedEntry(fired, "confirmed", BY))
    stamps = {
        journal_entry_key(NAME, clear): at(18, 50),
        journal_entry_key(NAME, cleared): at(19, 20),
    }
    stamps |= results_of(
        store, "data", (decided(19, 0), None, at(19, 1)), (decided(19, 40), None, at(19, 41))
    )
    _, out, _ = run_on(Stamped(store.blobs, stamps), "status")
    assert lines_of(out, "newest clear") == [
        f"{NAME} newest clear: entry {cleared}, a stop_cleared of the firing at entry {fired}, "
        f"by {WHO}, stored 2026-12-01T19:20:00Z, 40 minutes ago"
    ]
    assert lines_of(out, "after the clear") == [
        f"{NAME} after the clear, stage data: its first result stored after it is its latest, "
        f"decision 20261201T194000Z of run {RUN}"
    ]


def test_a_persons_entry_that_is_no_clear_is_not_the_newest_clear() -> None:
    store, journal = base()
    hold(store)
    clear = add(journal, ClearEntry(HALT, None, "the store answers again", BY))
    add(journal, StrategyOffEntry("drill_rest", '"o"', STORED, "a found error", BY))
    stamps = {journal_entry_key(NAME, clear): at(18, 50)}
    _, out, _ = run_on(Stamped(store.blobs, stamps), "status")
    assert lines_of(out, "newest clear") == [
        f"{NAME} newest clear: entry {clear}, a clear of {HALT}, by {WHO}, stored "
        "2026-12-01T18:50:00Z, 1 hour 10 minutes ago"
    ]


def test_a_result_stored_in_the_clears_second_counts_neither_before_nor_after_it() -> None:
    store, journal = base()
    hold(store)
    clear = add(journal, ClearEntry(HALT, None, "the store answers again", BY))
    stamps = {journal_entry_key(NAME, clear): at(19, 0, 0, 900000)}
    stamps |= results_of(
        store,
        "data",
        (decided(18, 40), None, at(18, 59, 59, 999999)),
        (decided(18, 45), None, at(19, 0, 0, 200000)),
        (decided(18, 50), "in its second", at(19, 0, 0, 100000)),
        (decided(19, 0), None, at(19, 0, 1)),
        (decided(19, 40), None, at(19, 41)),
    )
    stamps |= results_of(store, "monitoring", (decided(18, 50), None, at(19, 0, 0, 950000)))
    _, out, _ = run_on(Stamped(store.blobs, stamps), "status")
    assert lines_of(out, "after the clear") == [
        f"{NAME} after the clear, stage data: decision 20261201T185000Z of run {RUN}, stored in "
        "the same second as the clear and so counted neither before nor after it, which halted: "
        f"in its second. Read it with {explain('20261201T185000Z', 'data')}",
        f"{NAME} after the clear, stage data: decision 20261201T184500Z of run {RUN}, stored in "
        "the same second as the clear and so counted neither before nor after it, succeeded",
        f"{NAME} after the clear, stage data: its first result stored after it is decision "
        f"20261201T190000Z of run {RUN}, stored 2026-12-01T19:00:01Z, 59 minutes ago, succeeded",
        f"{NAME} after the clear, stage monitoring: decision 20261201T185000Z of run {RUN}, "
        "stored in the same second as the clear and so counted neither before nor after it, "
        "succeeded",
        f"{NAME} after the clear, stage monitoring: no result stored after it",
    ]


def test_a_clear_older_than_the_runs_read_or_unread_names_no_result_after_it() -> None:
    store, journal = base()
    hold(store)
    clear = add(journal, ClearEntry(HALT, None, "the store answers again", BY))
    key = journal_entry_key(NAME, clear)
    stamps = results_of(store, "data", (decided(19, 40), None, at(19, 41)))
    old = stamps | {key: datetime(2026, 11, 29, 23, 59, 59, tzinfo=UTC)}
    _, out, _ = run_on(Stamped(store.blobs, old), "status")
    assert lines_of(out, "newest clear") == [
        f"{NAME} newest clear: entry {clear}, a clear of {HALT}, by {WHO}, stored "
        "2026-11-29T23:59:59Z, 1 day 20 hours ago, before the runs read here, which start "
        "2026-11-30, so no result after it is named"
    ]
    assert not lines_of(out, "after the clear")
    code, out, _ = run_on(Stamped(store.blobs, stamps, refused={key}), "status")
    assert code == ithildin.UNREACHABLE
    assert lines_of(out, "newest clear") == [
        f"{NAME} newest clear: entry {clear}, a clear of {HALT}, by {WHO}, stored at a time "
        "unread, so no result after it is named"
    ]
    assert lines_of(out, f"the stored time of entry {clear} could not be read")


def test_with_the_journal_or_the_runs_unread_no_result_after_a_clear_is_named() -> None:
    store, journal = base()
    clear = add(journal, ClearEntry(HALT, None, "the store answers again", BY))
    put(store, journal_entry_key(NAME, clear + 1), b"not json")
    _, out, _ = run_on(Stamped(store.blobs, {}), "status")
    assert lines_of(out, "newest clear") == [
        f"{NAME} newest clear: not known, since the journal could not be read"
    ]
    assert f"{NAME} orders in doubt: not known, since the journal could not be read" in out
    store, journal = base()
    clear = add(journal, ClearEntry(HALT, None, "the store answers again", BY))
    frozen = Failing(store.blobs, "503 SlowDown", lists={"runs/shadow/"})
    frozen.head = Stamped(store.blobs, {journal_entry_key(NAME, clear): at(19, 0)}).head
    _, out, _ = run_on(frozen, "status")
    assert lines_of(out, "after the clear") == [
        f"{NAME} after the clear: not known, since the runs could not be listed"
    ]


# What round 1 of the review found: results that land out of their decisions' order, each later
# halt after the clear, a result that cannot be read, a walk across two runs, and a blob gone.


def test_a_result_stored_after_the_clear_out_of_its_decisions_order_is_found() -> None:
    store, journal = base()
    hold(store)
    clear = add(journal, ClearEntry(HALT, None, "the store answers again", BY))
    stamps = {journal_entry_key(NAME, clear): at(19, 0)}
    # Data runs decisions side by side, so in a backlog the 18:40 result lands after the 18:50 one.
    stamps |= results_of(
        store,
        "data",
        (decided(18, 30), None, at(19, 10)),
        (decided(18, 40), "the store did not answer", at(19, 5)),
        (decided(18, 50), None, at(18, 55)),
        (decided(19, 40), None, at(19, 41)),
    )
    _, out, _ = run_on(Stamped(store.blobs, stamps), "status")
    assert lines_of(out, "after the clear") == [
        f"{NAME} after the clear, stage data: its first result stored after it is decision "
        f"20261201T184000Z of run {RUN}, stored 2026-12-01T19:05:00Z, 55 minutes ago, which "
        f"halted: the store did not answer. Read it with {explain('20261201T184000Z', 'data')}"
    ]


def test_each_later_halt_after_the_clear_is_named_and_an_unread_result_is_said() -> None:
    store, journal = base()
    hold(store)
    clear = add(journal, ClearEntry(HALT, None, "the store answers again", BY))
    stamps = {journal_entry_key(NAME, clear): at(18, 50)}
    stamps |= results_of(
        store,
        "data",
        (decided(19, 0), None, at(19, 1)),
        (decided(19, 10), "the store did not answer", at(19, 11)),
        (decided(19, 20), None, at(19, 21)),
        (decided(19, 30), "the store did not answer", at(19, 31)),
        (decided(19, 40), None, at(19, 41)),
    )
    first = result_key("shadow", RUN, decided(19, 0), "data")
    frozen = Stamped(store.blobs, stamps, unread={first})
    code, out, _ = run_on(frozen, "status")
    assert code == ithildin.UNREACHABLE
    assert lines_of(out, "after the clear") == [
        f"{NAME} after the clear, stage data: its first result stored after it is decision "
        f"20261201T190000Z of run {RUN}, stored 2026-12-01T19:01:00Z, 59 minutes ago, its result "
        "could not be read",
        f"{NAME} after the clear, stage data: decision 20261201T191000Z of run {RUN}, stored "
        "2026-12-01T19:11:00Z, 49 minutes ago, which halted: the store did not answer. Read it "
        f"with {explain('20261201T191000Z', 'data')}",
        f"{NAME} after the clear, stage data: decision 20261201T193000Z of run {RUN}, stored "
        "2026-12-01T19:31:00Z, 29 minutes ago, which halted: the store did not answer. Read it "
        f"with {explain('20261201T193000Z', 'data')}",
    ]
    assert f"{NAME} run {RUN}'s result of data could not be read: {first}: 503 SlowDown" in out


def test_the_first_result_after_a_clear_of_yesterday_is_found_across_two_runs() -> None:
    store, journal = base()
    hold(store)
    clear = add(journal, ClearEntry(HALT, None, "the store answers again", BY))
    yesterday = datetime(2026, 11, 30, 19, 40, tzinfo=UTC)
    stamps = {journal_entry_key(NAME, clear): datetime(2026, 11, 30, 19, 0, tzinfo=UTC)}
    for run_of, when, stored in (
        ("2026-11-30", yesterday, yesterday + timedelta(minutes=1)),
        (RUN, decided(19, 40), at(19, 41)),
    ):
        key = result_key("shadow", run_of, when, "data")
        put(store, key, result("data", None))
        stamps[key] = stored
    _, out, _ = run_on(Stamped(store.blobs, stamps), "status")
    assert lines_of(out, "after the clear") == [
        f"{NAME} after the clear, stage data: its first result stored after it is decision "
        "20261130T194000Z of run 2026-11-30, that run's latest"
    ]


def test_a_listed_or_journaled_blob_the_store_no_longer_finds_is_said_and_ends_with_1() -> None:
    store, journal = base()
    hold(store)
    clear = add(journal, ClearEntry(HALT, None, "the store answers again", BY))
    entry = journal_entry_key(NAME, clear)
    stamps = results_of(store, "data", (decided(19, 40), None, at(19, 41)))
    code, out, _ = run_on(Stamped(store.blobs, stamps, gone={entry}), "status")
    assert code == ithildin.REFUSED
    assert f"{NAME} entry {clear} is missing: the store now finds no blob at {entry}" in out
    assert lines_of(out, "newest clear") == [
        f"{NAME} newest clear: entry {clear}, a clear of {HALT}, by {WHO}, stored at a time "
        "unread, so no result after it is named"
    ]


def test_a_clear_stored_at_the_first_second_of_the_runs_read_names_what_came_after_it() -> None:
    store, journal = base()
    hold(store)
    clear = add(journal, ClearEntry(HALT, None, "the store answers again", BY))
    stamps = results_of(store, "data", (decided(19, 40), None, at(19, 41)))
    stamps[journal_entry_key(NAME, clear)] = datetime(2026, 11, 30, tzinfo=UTC)
    _, out, _ = run_on(Stamped(store.blobs, stamps), "status")
    assert lines_of(out, "newest clear") == [
        f"{NAME} newest clear: entry {clear}, a clear of {HALT}, by {WHO}, stored "
        "2026-11-30T00:00:00Z, 1 day 20 hours ago"
    ]
    assert lines_of(out, "after the clear") == [
        f"{NAME} after the clear, stage data: its first result stored after it is its latest, "
        f"decision 20261201T194000Z of run {RUN}"
    ]


# What round 2 of the review found: a result gone missing on its `get`, an exit code a missing
# blob must not lower, a result whose stored time is unread hiding no later halt, a halted latest
# result named once, and a later result that cannot be read.


def test_a_listed_result_the_store_no_longer_finds_is_said_and_ends_with_1() -> None:
    store, _ = base()
    stamps = results_of(store, "data", (decided(19, 40), None, at(19, 41)))
    stamps |= results_of(store, "monitoring", (decided(19, 40), None, at(19, 45)))
    data = result_key("shadow", RUN, decided(19, 40), "data")
    frozen = Stamped(store.blobs, stamps)
    get = frozen.get

    def missing(key: str) -> bytes:
        if key == data:
            raise BlobMissing(key, "404 NoSuchKey")
        return get(key)

    frozen.get = missing  # type: ignore[method-assign]
    code, out, _ = run_on(frozen, "status")
    assert code == ithildin.REFUSED
    assert (
        f"{NAME} run {RUN}'s result of data is missing: the store now finds no blob at {data}"
        in (out)
    )
    assert lines_of(out, f"run {RUN} stage monitoring")


def test_a_missing_blob_does_not_lower_an_exit_code_a_rerun_may_cure() -> None:
    store, journal = base()
    hold(store)
    clear = add(journal, ClearEntry(HALT, None, "the store answers again", BY))
    stamps = results_of(store, "data", (decided(19, 40), None, at(19, 41)))
    data = result_key("shadow", RUN, decided(19, 40), "data")
    frozen = Stamped(store.blobs, stamps, gone={journal_entry_key(NAME, clear)}, unread={data})
    code, out, _ = run_on(frozen, "status")
    assert code == ithildin.UNREACHABLE
    assert lines_of(out, f"entry {clear} is missing")


def test_a_result_whose_stored_time_is_unread_still_names_its_halt_and_hides_no_later_one() -> None:
    store, journal = base()
    hold(store)
    clear = add(journal, ClearEntry(HALT, None, "the store answers again", BY))
    stamps = {journal_entry_key(NAME, clear): at(18, 50)}
    stamps |= results_of(
        store,
        "data",
        (decided(9, 0), "a bar was missing", at(9, 1)),
        (decided(9, 10), None, at(9, 11)),
        (decided(9, 20), None, at(9, 21)),
        (decided(19, 10), "the store did not answer", at(19, 11)),
        (decided(19, 40), None, at(19, 41)),
    )
    old, done, unread = (result_key("shadow", RUN, decided(9, m), "data") for m in (0, 10, 20))
    frozen = Stamped(store.blobs, stamps, refused={old, done, unread}, unread={unread})
    _, out, _ = run_on(frozen, "status")
    placed = f"of run {RUN} cannot be placed before or after it, since its stored time was not read"
    assert lines_of(out, "after the clear") == [
        f"{NAME} after the clear, stage data: decision 20261201T090000Z {placed}, and its result "
        f"halted: a bar was missing. Read it with {explain('20261201T090000Z', 'data')}",
        f"{NAME} after the clear, stage data: decision 20261201T091000Z {placed}, and its result "
        "succeeded",
        f"{NAME} after the clear, stage data: decision 20261201T092000Z {placed}, and its result "
        "could not be read",
        f"{NAME} after the clear, stage data: decision 20261201T191000Z of run {RUN}, stored "
        "2026-12-01T19:11:00Z, 49 minutes ago, which halted: the store did not answer. Read it "
        f"with {explain('20261201T191000Z', 'data')}",
    ]


def test_a_halted_latest_result_and_a_later_unread_one_are_each_said_once() -> None:
    store, journal = base()
    hold(store)
    clear = add(journal, ClearEntry(HALT, None, "the store answers again", BY))
    stamps = {journal_entry_key(NAME, clear): at(18, 50)}
    stamps |= results_of(
        store,
        "data",
        (decided(19, 0), None, at(19, 1)),
        (decided(19, 10), None, at(19, 11)),
        (decided(19, 40), "the store did not answer", at(19, 41)),
    )
    later = result_key("shadow", RUN, decided(19, 10), "data")
    _, out, _ = run_on(Stamped(store.blobs, stamps, unread={later}), "status")
    assert lines_of(out, "after the clear") == [
        f"{NAME} after the clear, stage data: its first result stored after it is decision "
        f"20261201T190000Z of run {RUN}, stored 2026-12-01T19:01:00Z, 59 minutes ago, succeeded",
        f"{NAME} after the clear, stage data: decision 20261201T191000Z of run {RUN}, stored "
        "2026-12-01T19:11:00Z, 49 minutes ago, its result could not be read",
    ]
    assert lines_of(out, f"run {RUN} stage data") == [
        f"{NAME} run {RUN} stage data: decision 20261201T194000Z, stored 2026-12-01T19:41:00Z, "
        "19 minutes ago, which halted: the store did not answer. Read it with "
        f"{explain('20261201T194000Z', 'data')}"
    ]
    assert len(lines_of(out, f"run {RUN}'s result of data could not be read")) == 1


def test_a_result_gone_missing_after_an_unanswered_read_keeps_the_exit_a_rerun_may_cure() -> None:
    store, _ = base()
    stamps = results_of(store, "data", (decided(19, 40), None, at(19, 41)))
    stamps |= results_of(store, "monitoring", (decided(19, 40), None, at(19, 45)))
    data = result_key("shadow", RUN, decided(19, 40), "data")
    monitoring = result_key("shadow", RUN, decided(19, 40), "monitoring")
    for unread, missing in ((data, monitoring), (monitoring, data)):
        frozen = Stamped(store.blobs, stamps, unread={unread})
        get = frozen.get

        def gone(key: str, get=get, missing=missing) -> bytes:
            if key == missing:
                raise BlobMissing(key, "404 NoSuchKey")
            return get(key)

        frozen.get = gone  # type: ignore[method-assign]
        code, out, _ = run_on(frozen, "status")
        assert code == ithildin.UNREACHABLE
        assert [said for said in out if said.endswith(f"the store now finds no blob at {missing}")]
        assert not [said for said in out if said.endswith(f"no blob at {unread}")]


# What round 3 of the review found: a result missing on both reads said twice, and a latest
# result after the clear that could not be read given no outcome.


def test_a_result_the_store_no_longer_finds_on_either_read_is_said_once() -> None:
    store, journal = base()
    hold(store)
    clear = add(journal, ClearEntry(HALT, None, "the store answers again", BY))
    stamps = {journal_entry_key(NAME, clear): at(18, 50)}
    stamps |= results_of(store, "data", (decided(19, 40), None, at(19, 41)))
    data = result_key("shadow", RUN, decided(19, 40), "data")
    frozen = Stamped(store.blobs, stamps, gone={data})
    get = frozen.get

    def missing(key: str) -> bytes:
        if key == data:
            raise BlobMissing(key, "404 NoSuchKey")
        return get(key)

    frozen.get = missing  # type: ignore[method-assign]
    code, out, _ = run_on(frozen, "status")
    assert code == ithildin.REFUSED
    assert [line for line in out if "is missing" in line] == [
        f"{NAME} run {RUN}'s result of data is missing: the store now finds no blob at {data}"
    ]
    assert lines_of(out, "after the clear") == [
        f"{NAME} after the clear, stage data: decision 20261201T194000Z of run {RUN} cannot be "
        "placed before or after it, since the store no longer finds it"
    ]


def test_a_latest_result_after_the_clear_that_cannot_be_read_is_said_after_it() -> None:
    store, journal = base()
    hold(store)
    clear = add(journal, ClearEntry(HALT, None, "the store answers again", BY))
    stamps = {journal_entry_key(NAME, clear): at(18, 50)}
    stamps |= results_of(
        store, "data", (decided(18, 40), None, at(18, 41)), (decided(19, 40), None, at(19, 41))
    )
    stamps |= results_of(
        store,
        "monitoring",
        (decided(18, 40), None, at(18, 45)),
        (decided(19, 0), None, at(19, 5)),
        (decided(19, 40), None, at(19, 45)),
    )
    unread = {
        result_key("shadow", RUN, decided(19, 40), "data"),
        result_key("shadow", RUN, decided(19, 40), "monitoring"),
    }
    _, out, _ = run_on(Stamped(store.blobs, stamps, unread=unread), "status")
    assert not lines_of(out, f"run {RUN} stage")
    assert lines_of(out, "after the clear") == [
        f"{NAME} after the clear, stage data: its first result stored after it is its latest, "
        f"decision 20261201T194000Z of run {RUN}, and its result could not be read",
        f"{NAME} after the clear, stage monitoring: its first result stored after it is decision "
        f"20261201T190000Z of run {RUN}, stored 2026-12-01T19:05:00Z, 55 minutes ago, succeeded",
        f"{NAME} after the clear, stage monitoring: decision 20261201T194000Z of run {RUN}, stored "
        "2026-12-01T19:45:00Z, 15 minutes ago, its result could not be read",
    ]
    assert len([line for line in out if "could not be read: " in line]) == 2


def test_a_latest_result_neither_placed_nor_read_says_its_result_could_not_be_read() -> None:
    store, journal = base()
    hold(store)
    clear = add(journal, ClearEntry(HALT, None, "the store answers again", BY))
    stamps = {journal_entry_key(NAME, clear): at(18, 50)}
    stamps |= results_of(
        store,
        "data",
        (decided(19, 0), None, at(19, 1)),
        (decided(19, 40), "the store did not answer", at(19, 41)),
    )
    latest = result_key("shadow", RUN, decided(19, 40), "data")
    frozen = Stamped(store.blobs, stamps, refused={latest}, unread={latest})
    code, out, _ = run_on(frozen, "status")
    assert code == ithildin.UNREACHABLE
    assert not lines_of(out, f"run {RUN} stage data")
    assert lines_of(out, "after the clear") == [
        f"{NAME} after the clear, stage data: decision 20261201T194000Z of run {RUN} cannot be "
        "placed before or after it, since its stored time was not read, and its result could not "
        "be read"
    ]


def test_each_runs_latest_result_after_the_clear_is_said_once_across_two_runs() -> None:
    old = "2026-11-30"
    for refused in (False, True):
        store, journal = base()
        hold(store)
        clear = add(journal, ClearEntry(HALT, None, "the store answers again", BY))
        stamps = {journal_entry_key(NAME, clear): datetime(2026, 11, 30, 19, 0, tzinfo=UTC)}
        for run_of, minute, halt in (
            (old, 20, None),
            (old, 40, "a bar was missing"),
            (RUN, 40, None),
        ):
            when = datetime(
                int(run_of[:4]), int(run_of[5:7]), int(run_of[8:]), 19, minute, tzinfo=UTC
            )
            key = result_key("shadow", run_of, when, "data")
            put(store, key, result("data", halt and record(halt)))
            stamps[key] = when + timedelta(minutes=1)
        halted = result_key("shadow", old, datetime(2026, 11, 30, 19, 40, tzinfo=UTC), "data")
        frozen = Stamped(store.blobs, stamps, refused={halted} if refused else set())
        _, out, _ = run_on(frozen, "status")
        assert len([line for line in out if "a bar was missing" in line]) == 1
        assert lines_of(out, f"run {old} stage data")[0].endswith(
            f"which halted: a bar was missing. Read it with `ithildin halt explain --account "
            f"{NAME} shadow/{old}/20261130T194000Z/data`"
        )
        if refused:
            assert lines_of(out, "after the clear") == [
                f"{NAME} after the clear, stage data: decision 20261130T194000Z of run {old} "
                "cannot be placed before or after it, since its stored time was not read"
            ]
        else:
            assert lines_of(out, "after the clear") == [
                f"{NAME} after the clear, stage data: its first result stored after it is decision "
                f"20261130T192000Z of run {old}, stored 2026-11-30T19:21:00Z, 1 day 39 minutes "
                "ago, succeeded"
            ]


def test_an_older_runs_latest_first_after_the_clear_is_named_without_its_halt_again() -> None:
    old = "2026-11-30"
    store, journal = base()
    hold(store)
    clear = add(journal, ClearEntry(HALT, None, "the store answers again", BY))
    stamps = {journal_entry_key(NAME, clear): datetime(2026, 11, 30, 19, 30, tzinfo=UTC)}
    for run_of, when, halt in (
        (old, datetime(2026, 11, 30, 19, 20, tzinfo=UTC), None),
        (old, datetime(2026, 11, 30, 19, 40, tzinfo=UTC), "a bar was missing"),
        (RUN, decided(19, 40), None),
    ):
        key = result_key("shadow", run_of, when, "data")
        put(store, key, result("data", halt and record(halt)))
        stamps[key] = when + timedelta(minutes=1)
    _, out, _ = run_on(Stamped(store.blobs, stamps), "status")
    assert len([line for line in out if "a bar was missing" in line]) == 1
    first = (
        f"{NAME} after the clear, stage data: its first result stored after it is decision "
        f"20261130T194000Z of run {old}, that run's latest"
    )
    assert lines_of(out, "after the clear") == [first]
    # Where that result cannot be read, its run's line names only the failed read, so this one
    # says it could not be read.
    unread = result_key("shadow", old, datetime(2026, 11, 30, 19, 40, tzinfo=UTC), "data")
    _, out, _ = run_on(Stamped(store.blobs, stamps, unread={unread}), "status")
    assert not lines_of(out, f"run {old} stage data")
    failed = f"run {old}'s result of data could not be read"
    assert len([line for line in out if failed in line]) == 1
    assert lines_of(out, "after the clear") == [f"{first}, and its result could not be read"]
