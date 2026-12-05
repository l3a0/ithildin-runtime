"""Opening an account, and the claim the send stage takes, for #146's acceptance 2 and item 12.

Every figure is made up. Each case reads back what the journal and the
simulated broker's log hold, so a half-made opening shows as one.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from ithildinruntime.adapters import FolderStore
from ithildinruntime.core import (
    Halt,
    Mode,
    Retry,
    Storage,
    decode,
    encode,
    journal_entry_key,
    sha256_of,
    sim_account_key,
)
from ithildinruntime.execution.brokers.log import SimCall
from ithildinruntime.execution.brokers.simulated import SimulatedBroker
from ithildinruntime.execution.opening import open_account
from ithildinruntime.journal import HoldEntry, Journal, OpeningEntry, record_of
from ithildinruntime.runtime.opening import open_paper, open_simulated
from tests.support.journals import add
from tests.support.order_world import Alarms, Clock, Wired

AT = datetime(2026, 11, 2, 21, tzinfo=UTC)
ACCOUNT, CASH, WRITER = "bt-1", Decimal(1_000_000), "a" * 32


def opened(store) -> tuple[list[object], bool]:
    """The journal's entries, and whether the simulator's call 1 is stored."""
    entries = [record_of(e) for e in Journal(store, ACCOUNT).read()]
    return entries, sim_account_key(ACCOUNT, 1) in _keys(store)


def _keys(store) -> set[str]:
    return set(store.blobs) if hasattr(store, "blobs") else set(store.list("", None))


def test_an_opening_writes_both_halves_with_one_cash() -> None:
    store = Wired()
    open_account(store, SimulatedBroker, ACCOUNT, CASH, AT, WRITER)
    assert opened(store) == ([OpeningEntry(ACCOUNT, CASH)], True)


def test_the_same_opening_again_is_done_and_writes_nothing() -> None:
    store = Wired()
    open_account(store, SimulatedBroker, ACCOUNT, CASH, AT, WRITER)
    before = dict(store.blobs)
    open_account(store, SimulatedBroker, ACCOUNT, CASH, AT, "b" * 32)
    assert store.blobs == before


def test_another_cash_is_refused_and_appends_nothing() -> None:
    store = Wired()
    open_account(store, SimulatedBroker, ACCOUNT, CASH, AT, WRITER)
    before = dict(store.blobs)
    with pytest.raises(Halt, match="entry 1 opens it with 1000000 of cash"):
        open_account(store, SimulatedBroker, ACCOUNT, CASH + 1, AT, WRITER)
    assert store.blobs == before


def test_it_says_whether_the_account_was_already_open_in_both_halves() -> None:
    store = Wired()
    assert open_account(store, SimulatedBroker, ACCOUNT, CASH, AT, WRITER) is False
    assert open_account(store, SimulatedBroker, ACCOUNT, CASH, AT, "b" * 32) is True


def test_a_journal_whose_brokers_half_is_lost_has_it_written_and_says_so() -> None:
    store = Wired()
    journal = Journal(store, ACCOUNT, WRITER)
    journal.record(journal.view(), OpeningEntry(ACCOUNT, CASH), AT)
    assert open_account(store, SimulatedBroker, ACCOUNT, CASH, AT, "b" * 32) is False
    assert opened(store) == ([OpeningEntry(ACCOUNT, CASH)], True)


@pytest.mark.parametrize("written", [Decimal("1000000.00"), Decimal("1000000.0")])
def test_the_same_cash_written_another_way_is_the_same_opening(written: Decimal) -> None:
    store = Wired()
    open_account(store, SimulatedBroker, ACCOUNT, CASH, AT, WRITER)
    before = dict(store.blobs)
    assert open_account(store, SimulatedBroker, ACCOUNT, written, AT, "b" * 32) is True
    assert store.blobs == before


def test_a_journal_whose_entry_1_is_no_opening_is_refused_and_appends_nothing() -> None:
    store = Wired()
    # Planted around the fold's checks, as only a fault or another writer could leave it.
    add(Journal(store, ACCOUNT, WRITER), HoldEntry("risk-loss-20261102T210000Z-1", "a test"))
    before = dict(store.blobs)
    with pytest.raises(Halt, match="entry 1 is of the kind hold, and an account's entry 1 is"):
        open_account(store, SimulatedBroker, ACCOUNT, CASH, AT, "b" * 32)
    assert store.blobs == before


def test_a_call_1_with_the_same_cash_and_a_position_is_refused_and_appends_nothing() -> None:
    store = Wired()
    SimulatedBroker.open(store, ACCOUNT, CASH)
    held = decode(store.blobs[sim_account_key(ACCOUNT, 1)], SimCall)
    moved = replace(held, after=replace(held.after, positions={"SPY": Decimal(1)}))
    store.put(sim_account_key(ACCOUNT, 1), encode(moved))
    before = dict(store.blobs)
    with pytest.raises(Halt, match="holds another opening of the account"):
        open_account(store, SimulatedBroker, ACCOUNT, CASH, AT, WRITER)
    assert store.blobs == before


def test_a_call_1_that_is_no_canonical_call_is_refused_and_appends_nothing() -> None:
    store = Wired()
    store.put(sim_account_key(ACCOUNT, 1), b"{}")
    before = dict(store.blobs)
    with pytest.raises(Halt, match="holds no canonical opening of the account"):
        open_account(store, SimulatedBroker, ACCOUNT, CASH, AT, WRITER)
    assert store.blobs == before


class _Killed(BaseException):
    pass


@pytest.mark.parametrize("first", ["sim", "journal"])
def test_a_kill_between_the_two_writes_is_finished_by_a_rerun(first) -> None:
    store = Wired()

    if first == "sim":
        # The simulator's half lands and the process dies before the journal's.
        def after(number: int, op: str, key: str) -> None:
            if op == "create" and key == sim_account_key(ACCOUNT, 1):
                raise _Killed

        store.after = after
        with pytest.raises(_Killed):
            open_account(store, SimulatedBroker, ACCOUNT, CASH, AT, WRITER)
        assert opened(store) == ([], True)
    else:
        # The journal's half stands alone, as an older order of the two writes left it.
        journal = Journal(store, ACCOUNT, WRITER)
        journal.record(journal.view(), OpeningEntry(ACCOUNT, CASH), AT)
        assert opened(store) == ([OpeningEntry(ACCOUNT, CASH)], False)
    store.after = lambda number, op, key: None
    open_account(store, SimulatedBroker, ACCOUNT, CASH, AT, "b" * 32)
    assert opened(store) == ([OpeningEntry(ACCOUNT, CASH)], True)


@pytest.mark.parametrize("first", ["sim", "journal"])
def test_a_half_with_another_cash_refuses_and_leaves_the_other_untouched(first) -> None:
    store = Wired()
    if first == "sim":
        SimulatedBroker.open(store, ACCOUNT, CASH + 1)
    else:
        journal = Journal(store, ACCOUNT, WRITER)
        journal.record(journal.view(), OpeningEntry(ACCOUNT, CASH + 1), AT)
    before = dict(store.blobs)
    with pytest.raises(Halt):
        open_account(store, SimulatedBroker, ACCOUNT, CASH, AT, "b" * 32)
    assert store.blobs == before


@pytest.mark.parametrize("mode", [Mode.PAPER, Mode.LIVE, "nonsense"])
def test_every_mode_but_a_backtest_and_shadow_opens_nothing(mode, tmp_path) -> None:
    store = FolderStore(tmp_path / "store")
    with pytest.raises(Halt, match="only for a backtest or shadow"):
        open_simulated(mode, store, ACCOUNT, CASH, AT)
    assert store.list("", None) == []


def test_shadow_opens_both_halves_over_a_store_that_is_not_a_folder() -> None:
    store = Wired()
    open_simulated(Mode.SHADOW, store, ACCOUNT, CASH, AT)
    assert opened(store) == ([OpeningEntry(ACCOUNT, CASH)], True)


def test_a_backtest_over_another_store_than_a_folder_opens_nothing() -> None:
    store = Wired()
    with pytest.raises(Halt, match="only over a folder"):
        open_simulated(Mode.BACKTEST, store, ACCOUNT, CASH, AT)
    assert store.blobs == {}


def test_a_backtest_over_a_folder_opens_both_halves(tmp_path) -> None:
    store = FolderStore(tmp_path / "store")
    open_simulated(Mode.BACKTEST, store, ACCOUNT, CASH, AT)
    keys = set(store.list("", None))
    assert {journal_entry_key(ACCOUNT, 1), sim_account_key(ACCOUNT, 1)} <= keys


# The claim


def storage(store: Wired) -> Storage:
    clock = Clock(AT)
    return Storage(
        store,  # type: ignore[arg-type]
        timer=clock,  # type: ignore[arg-type]
        pause=clock.wait,
        retry=Retry(timedelta(seconds=10), 1.0, 4.0),
        alerts=Alarms(),
        owner_step="the broker's site",
    )


def test_a_claim_is_taken_once_and_its_own_bytes_read_as_its_own() -> None:
    store = Wired()
    made = storage(store)
    assert made.claim("runs/claim.json", b"mine")
    assert made.claim("runs/claim.json", b"mine")
    assert not made.claim("runs/claim.json", b"theirs")
    assert store.blobs["runs/claim.json"] == b"mine"
    assert made.unstored() == ()


def test_a_claim_the_store_will_not_take_halts_and_holds_nothing() -> None:
    store = Wired()
    store.refuse(("create", "runs/"))
    made = storage(store)
    with pytest.raises(Halt, match="did not store runs/claim.json"):
        made.claim("runs/claim.json", b"mine")
    assert made.unstored() == ()


def test_an_empty_journal_beside_a_log_with_a_gap_after_call_1_opens_nothing() -> None:
    """A lost call 2 does not hide a call 3, which says the log went past its opening."""
    store = Wired()
    SimulatedBroker.open(store, ACCOUNT, CASH)
    store.put(sim_account_key(ACCOUNT, 3), b"planted")
    before = dict(store.blobs)
    with pytest.raises(Halt, match="the simulated broker of bt-1 has gone past its opening"):
        open_simulated(Mode.SHADOW, store, ACCOUNT, CASH, AT)
    assert store.blobs == before


def test_another_accounts_log_past_its_opening_does_not_block_this_opening() -> None:
    """The log's listing stays inside its own account's folder.

    One account's name is the other's with a digit added, so a listing that
    dropped the folder's closing slash would reach the other account's log.
    """
    store = Wired()
    for other in ("bt-2", f"{ACCOUNT}0"):
        SimulatedBroker.open(store, other, CASH)
        store.put(sim_account_key(other, 2), b"planted")
    assert open_simulated(Mode.SHADOW, store, ACCOUNT, CASH, AT) is False
    assert opened(store) == ([OpeningEntry(ACCOUNT, CASH)], True)


@pytest.mark.parametrize("calls", [1, 2])
def test_a_journal_past_its_opening_beside_its_log_is_already_open(calls: int) -> None:
    """The journal's check asks for call 1 itself, and the log's only of an empty journal."""
    store = Wired()
    open_simulated(Mode.SHADOW, store, ACCOUNT, CASH, AT)
    add(Journal(store, ACCOUNT, WRITER), HoldEntry("risk-loss-20261102T210000Z-1", "a test"))
    if calls == 2:
        store.put(sim_account_key(ACCOUNT, 2), b"planted")
    before = dict(store.blobs)
    assert open_simulated(Mode.SHADOW, store, ACCOUNT, CASH, AT) is True
    assert store.blobs == before


@pytest.mark.parametrize("mode", [Mode.SHADOW, Mode.BACKTEST])
@pytest.mark.parametrize("moved", ["journal", "simulated broker"])
def test_a_half_past_its_opening_beside_an_empty_half_opens_nothing(mode, moved, tmp_path):
    """One half went on while the other holds nothing, so the other's record was lost."""
    store = FolderStore(tmp_path / "store") if mode is Mode.BACKTEST else Wired()
    if moved == "journal":
        journal = Journal(store, ACCOUNT, WRITER)
        journal.record(journal.view(), OpeningEntry(ACCOUNT, CASH), AT)
        journal.record(journal.view(), HoldEntry("risk-loss-20261102T210000Z-1", "a test"), AT)
        others = "simulated broker"
    else:
        SimulatedBroker.open(store, ACCOUNT, CASH)
        store.create(sim_account_key(ACCOUNT, 2), b"planted", sha256_of(b"planted"))
        others = "journal"
    before = set(store.list("", None))
    lost = f"the {moved} of bt-1 has gone past its opening while its {others} holds nothing"
    with pytest.raises(Halt, match=lost) as refused:
        open_simulated(mode, store, ACCOUNT, CASH, AT)
    assert "flat account. Nothing was written. Tell the owner. On shadow" in refused.value.reason
    assert "the way out is another account, as docs/what-a-person-runs.md's" in (
        refused.value.reason
    )
    assert refused.value.reason.endswith("a backtest starts again from an empty folder")
    assert set(store.list("", None)) == before


@pytest.mark.parametrize("mode", [Mode.SHADOW, Mode.BACKTEST, Mode.LIVE, "nonsense"])
def test_only_paper_opens_from_a_typed_cash(mode, tmp_path) -> None:
    store = FolderStore(tmp_path / "store")
    with pytest.raises(Halt, match="from a typed cash only on paper"):
        open_paper(mode, store, ACCOUNT, CASH, AT)
    assert store.list("", None) == []


def test_paper_writes_the_journals_opening_alone_and_is_safe_to_repeat() -> None:
    store = Wired()
    assert open_paper(Mode.PAPER, store, ACCOUNT, CASH, AT) is False
    assert opened(store) == ([OpeningEntry(ACCOUNT, CASH)], False)
    before = dict(store.blobs)
    assert open_paper("paper", store, ACCOUNT, CASH, AT) is True
    assert store.blobs == before
    with pytest.raises(Halt, match=f"not {CASH + 1}"):
        open_paper(Mode.PAPER, store, ACCOUNT, CASH + 1, AT)
    assert store.blobs == before


def test_a_journal_opening_raced_by_another_with_the_same_cash_is_done(monkeypatch) -> None:
    """Another call appends entry 1 between this call's view and its append."""
    from ithildinruntime.execution import opening

    store = Wired()
    real = opening.Journal.record

    def raced(self, view, entry, at):  # type: ignore[no-untyped-def]
        other = opening.Journal(store, ACCOUNT, "c" * 32)
        real(other, other.view(), OpeningEntry(ACCOUNT, CASH), at)
        return real(self, view, entry, at)

    monkeypatch.setattr(opening.Journal, "record", raced)
    assert opening.open_journal(store, ACCOUNT, CASH, AT, "b" * 32) is True
    monkeypatch.undo()
    assert opened(store) == ([OpeningEntry(ACCOUNT, CASH)], False)


def test_a_journal_opening_raced_by_another_with_other_cash_is_refused(monkeypatch) -> None:
    """The other call's entry 1 holds other cash, so this one halts rather than reading it open."""
    from ithildinruntime.execution import opening

    store = Wired()
    real = opening.Journal.record

    def raced(self, view, entry, at):  # type: ignore[no-untyped-def]
        other = opening.Journal(store, ACCOUNT, "c" * 32)
        real(other, other.view(), OpeningEntry(ACCOUNT, CASH + 1), at)
        return real(self, view, entry, at)

    monkeypatch.setattr(opening.Journal, "record", raced)
    with pytest.raises(Halt, match=f"not {CASH}"):
        opening.open_journal(store, ACCOUNT, CASH, AT, "b" * 32)
    monkeypatch.undo()
    assert opened(store) == ([OpeningEntry(ACCOUNT, CASH + 1)], False)
