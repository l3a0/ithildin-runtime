"""`ithildin status` and `ithildin halt explain`: what each shows, and that neither writes.

Each command runs against a store in memory whose writes raise, a caller and a
GitHub that raise, and a fixed clock, so a test fails where either command
writes a blob, appends an entry, or asks STS or GitHub. Blobs of execution and
monitoring are written here with their own types, because the tool reads them
as JSON and cannot import them.
"""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from ithildinruntime.core import (
    BlobHeader,
    BlobRef,
    DecisionResult,
    HaltRecord,
    Heartbeat,
    Lease,
    LossReading,
    RunHalt,
    StopBlob,
    StoreUnavailable,
    StrategyHalt,
    SupervisorStart,
    account,
    account_lease_key,
    caps_key,
    encode,
    heartbeat_key,
    journal_entry_key,
    kill_switch_key,
    load_claim_key,
    loss_stop_key,
    off_switch_key,
    release_key,
    release_pin_key,
    result_key,
    run_halt_key,
    sha256_of,
    supervisor_start_key,
)
from ithildinruntime.execution.holds import HoldBlob
from ithildinruntime.execution.lease import AbsentHalt
from ithildinruntime.journal import (
    ClearEntry,
    Journal,
    StopFiredEntry,
    StopStoredEntry,
    StrategyOffEntry,
)
from ithildinruntime.monitoring.ping import PingRecord
from ithildinruntime.runtime import ithildin
from ithildinruntime.runtime.ithildin import reads
from ithildinruntime.runtime.ithildin.clears import Tools
from tests.support.journals import (
    BY,
    Memory,
    add,
    broker_record,
    opening,
    read,
    unmatched_record,
)

NAME = "shadow1"
SHADOW = account(NAME)
NOW = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
# What `Memory.head` gives as every blob's stored time.
STORED = datetime(2026, 10, 1, 19, 40, tzinfo=UTC)
DIGEST = "sha256:" + "a" * 64
RUN = "2026-12-01"
DECISION = datetime(2026, 12, 1, 19, 40, tzinfo=UTC)
HALT = "execution-book_differs-20261201T194000Z-1"
STRATEGY_HALT = "chan_bollinger/supervisor-unclean_stop-20261201T194000Z-1"
WRITER = "f" * 32
WHO = "assumed-role/owner/session"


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


def base() -> tuple[Memory, Journal]:
    """An account with its pin, its caps and an opened journal, and nothing holding it."""
    store = Memory()
    put(store, release_pin_key(), json.dumps({"digest": DIGEST}).encode())
    caps = {"format": 1, "account": NAME, "limits": {}, "release_needs_blob": True}
    put(store, caps_key(NAME), json.dumps(caps).encode())
    journal = Journal(store, NAME, WRITER)
    journal.record(journal.view(), opening(account=NAME), NOW)
    return store, journal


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
        {"chan_bollinger": "c" * 64},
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
        "strategy chan_bollinger: on, since no off switch is stored",
        "loss stop: not fired. Its blob stored is none",
        "lease: none stored, so the first send takes it",
        "open halts: none",
        "clears that released nothing: none",
        f"pin: {DIGEST}, which the next session takes",
        "runs: none of deployment shadow since 2026-11-30",
        "supervisor's last heartbeat: none stored since 2026-11-30T20:00:00Z",
        "newest ping record: none stored since 2026-11-30T20:00:00Z",
        "load: no level claimed",
    ):
        assert f"{NAME} {said}" in out
    assert out[-1] == (
        f"{NAME} not recorded, since nothing stores it yet: a worker's heartbeat and restart "
        "count, the last sort's outcome, any pair leg left open, and the next gate's rows"
    )


def test_status_shows_what_holds_the_account_with_each_halts_reason_and_age() -> None:
    store, journal = base()
    put(store, kill_switch_key(NAME), b"")
    put(store, off_switch_key(NAME, "chan_bollinger"), b"")
    add(journal, StrategyOffEntry("chan_bollinger", '"o"', STORED, "a found error", BY))
    hold(store)
    stopped = StrategyHalt(
        1, NAME, "chan_bollinger", "unclean_stop", "the supervisor stopped uncleanly", RUN, NOW
    )
    put(
        store,
        f"accounts/{NAME}/strategies/{STRATEGY_HALT.replace('/', '/halts/')}.json",
        encode(stopped),
    )
    add(journal, read())
    seq = add(journal, unmatched_record(broker_record("r1", "5000"), read=3))
    code, out, _ = run(store, "status")
    assert code == ithildin.DONE
    assert f"{NAME} kill switch: pulled, stored 2026-10-01T19:40:00Z, 61 days 20 minutes ago" in out
    assert lines_of(out, "strategy chan_bollinger:") == [
        f"{NAME} strategy chan_bollinger: switched off, stored 2026-10-01T19:40:00Z, 61 days 20 "
        f"minutes ago. The newest strategy_off names it, by {WHO}: a found error"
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
        f"{NAME} loss stop: fired at entry {seq}, because the day's loss read past it, completed "
        "by its stop_stored. Its blob stored is 2026-10-01T19:40:00Z, 61 days 20 minutes ago. "
        f"Clear it with `ithildin stop clear --account {NAME} --fired {seq} --reason <why>`"
    ]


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


def test_status_shows_each_recent_run_its_digests_and_each_stages_latest_result() -> None:
    store, _ = base()
    start = SupervisorStart(1, "shadow", RUN, "boot1", 1, DIGEST, NOW)
    put(store, supervisor_start_key("shadow", RUN, "boot1", 1), encode(start))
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
        encode(Heartbeat(1, "sup-1", NOW - timedelta(minutes=2))),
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
        f"{NAME} run {RUN} stage data: decision 20261201T194000Z succeeded",
        f"{NAME} run {RUN} stage monitoring: decision 20261201T194000Z halted: the store did not "
        f"answer. Read it with `ithildin halt explain --account {NAME} "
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
    [("503 SlowDown", ithildin.UNREACHABLE), ("403 AccessDenied", ithildin.REFUSED)],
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
    put(store, journal_entry_key(NAME, 2), b"not json")
    code, out, _ = run(store, "status")
    assert code == ithildin.REFUSED
    assert lines_of(out, "journal could not be read:")
    assert (
        f"{NAME} open halts: the journal could not be read, so no clear is counted and every "
        "halt stored is listed as standing. Each unmatched entry is unknown"
    ) in out
    assert lines_of(out, f"open halt {HALT}:")[0].endswith(
        "It holds because the journal could not be read, so no clear of it is known. Read it "
        f"with `ithildin halt explain --account {NAME} {HALT}`"
    )


def test_status_of_an_account_the_table_does_not_name_is_refused() -> None:
    store, _ = base()
    code, out, err = run(store, "status", "--account", "live1")
    assert (code, out) == (ithildin.REFUSED, [])
    assert err == "ithildin: refused: the release knows no account 'live1', only shadow1\n"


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
    assert out[1] == (
        f"{NAME} a decision's own halt is not listed, because it ends with its decision. "
        "`ithildin status` names each stage's latest result"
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
        f"capture not stored: {capture.key}, SHA-256 {capture.sha256}, so a clear is refused "
        "until it is stored",
        "restart records: none, since no code writes a restart record yet",
        f"released: no, it holds because no clear names it. Clear it with `ithildin halt clear "
        f"--account {NAME} {HALT} --reason <why>`",
    ]


def test_halt_explain_reads_an_absent_leases_halt_and_a_strategy_halt() -> None:
    store, _ = base()
    absent = AbsentHalt(1, NAME, 3, DECISION, record("the lease is absent"))
    put(store, f"accounts/{NAME}/halts/{HALT}.json", encode(absent))
    stopped = StrategyHalt(1, NAME, "chan_bollinger", "unclean_stop", "unclean", RUN, NOW)
    key = f"accounts/{NAME}/strategies/chan_bollinger/halts/{STRATEGY_HALT.split('/')[1]}.json"
    put(store, key, encode(stopped))
    _, out, _ = run(store, "halt", "explain", "--account", NAME, HALT)
    assert "field through: 3" in out and "reason: the lease is absent" in out
    _, out, _ = run(store, "halt", "explain", "--account", NAME, STRATEGY_HALT)
    assert out[0].startswith(f"halt {STRATEGY_HALT}: stored at {key}")
    assert "field reason: unclean" in out and "field run: 2026-12-01" in out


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
        ("9", "entry 9 is no unmatched entry or fill in dispute"),
        (f"paper/{RUN}/20261201T194000Z/data", "names the deployment paper, not shadow"),
        (f"shadow/{RUN}/20261201T194000Z/data", "no result is stored at"),
    ],
)
def test_halt_explain_refuses_an_id_that_names_nothing_stored(given: str, said: str) -> None:
    store, _ = base()
    code, _, err = run(store, "halt", "explain", "--account", NAME, given)
    assert code == ithildin.REFUSED and said in err


def test_halt_explain_of_an_id_needs_the_account() -> None:
    store, _ = base()
    code, _, err = run(store, "halt", "explain", HALT)
    assert code == ithildin.USAGE and "a halt's id names no account, so give --account" in err


def test_the_reading_commands_exit_codes_are_the_tools() -> None:
    assert (reads._DONE, reads._REFUSED, reads._UNREACHABLE) == (
        ithildin.DONE,
        ithildin.REFUSED,
        ithildin.UNREACHABLE,
    )
