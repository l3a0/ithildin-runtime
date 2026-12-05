"""`ithildin account open`: shadow's account in both halves, and paper's journal alone.

#207's test 1.3 names these cases. Each runs against a store in memory, as
tests/test_ithildin.py's do, and reads back what the journal and the simulated
broker's log hold, so a half-made opening shows as one. Every figure is made up.
"""

from __future__ import annotations

import io
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from ithildinruntime.core import Mode, account, sim_account_key
from ithildinruntime.execution.brokers.simulated import SimulatedBroker
from ithildinruntime.journal import HoldEntry, Journal, OpeningEntry, record_of
from ithildinruntime.runtime import ithildin
from ithildinruntime.runtime.ithildin.clears import Tools
from tests.support.journals import BY, Memory

NAME = "shadow1"
NOW = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
CASH = Decimal(100_000)


def run(store: Memory, *argv: str):
    out, err = io.StringIO(), io.StringIO()
    made = Tools(store, lambda: BY, None, lambda: NOW)  # type: ignore[arg-type]
    code = ithildin.main(list(argv), tools=lambda _: made, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def opened(store: Memory) -> tuple[list[object], bool]:
    """The journal's entries, and whether the simulator's call 1 is stored."""
    entries = [record_of(e) for e in Journal(store, NAME).read()]
    return entries, sim_account_key(NAME, 1) in store.blobs


def test_it_opens_both_halves_at_its_own_time_in_one_line() -> None:
    store = Memory()
    code, out, err = run(store, "account", "open", "--account", NAME, "--cash", "100000")
    assert (code, err) == (ithildin.DONE, "")
    assert out == (
        "shadow1 is open with 100000 of cash, in its journal's entry 1 and its simulated "
        "broker's call 1\n"
    )
    assert opened(store) == ([OpeningEntry(NAME, CASH)], True)
    assert Journal(store, NAME).view().opened_at == NOW


def test_the_same_cash_again_is_done_and_writes_nothing() -> None:
    store = Memory()
    run(store, "account", "open", "--account", NAME, "--cash", "100000")
    before = dict(store.blobs)
    code, out, err = run(store, "account", "open", "--account", NAME, "--cash", "100000")
    assert (code, err) == (ithildin.DONE, "")
    assert "already open with 100000 of cash" in out and "nothing was written" in out
    assert store.blobs == before


def test_other_cash_is_refused_in_one_line_naming_entry_ones_cash() -> None:
    store = Memory()
    run(store, "account", "open", "--account", NAME, "--cash", "100000")
    before = dict(store.blobs)
    code, out, err = run(store, "account", "open", "--account", NAME, "--cash", "250000")
    assert (code, out) == (ithildin.REFUSED, "")
    assert err == (
        "ithildin: refused: the journal of shadow1's entry 1 opens it with 100000 of cash, not "
        "250000, so it is not opened again\n"
    )
    assert store.blobs == before


def test_a_run_cut_after_the_brokers_half_is_finished_by_a_rerun() -> None:
    store = Memory()
    SimulatedBroker.open(store, NAME, CASH)
    assert opened(store) == ([], True)
    code, out, _ = run(store, "account", "open", "--account", NAME, "--cash", "100000")
    assert code == ithildin.DONE and "already" not in out
    assert opened(store) == ([OpeningEntry(NAME, CASH)], True)


def test_the_same_cash_written_another_way_is_done_and_writes_nothing() -> None:
    store = Memory()
    run(store, "account", "open", "--account", NAME, "--cash", "100000")
    before = dict(store.blobs)
    code, out, err = run(store, "account", "open", "--account", NAME, "--cash", "100000.00")
    assert (code, err) == (ithildin.DONE, "")
    assert "already open" in out and "nothing was written" in out
    assert store.blobs == before


def test_a_journal_whose_brokers_half_is_lost_has_it_written_and_says_it_is_open() -> None:
    store = Memory()
    journal = Journal(store, NAME, "a" * 32)
    journal.record(journal.view(), OpeningEntry(NAME, CASH), NOW)
    assert opened(store) == ([OpeningEntry(NAME, CASH)], False)
    code, out, err = run(store, "account", "open", "--account", NAME, "--cash", "100000")
    assert (code, err) == (ithildin.DONE, "")
    assert out.startswith("shadow1 is open with 100000 of cash") and "already" not in out
    assert opened(store) == ([OpeningEntry(NAME, CASH)], True)


def test_a_journal_past_its_opening_with_no_brokers_call_is_refused() -> None:
    store = Memory()
    run(store, "account", "open", "--account", NAME, "--cash", "100000")
    journal = Journal(store, NAME, "a" * 32)
    journal.record(journal.view(), HoldEntry("risk-loss-20261203T150000Z-1", "a test"), NOW)
    del store.blobs[sim_account_key(NAME, 1)]
    before = dict(store.blobs)
    code, out, err = run(store, "account", "open", "--account", NAME, "--cash", "100000")
    assert (code, out) == (ithildin.REFUSED, "")
    assert "the journal of shadow1 has gone past its opening while its simulated broker" in err
    assert store.blobs == before


def test_a_brokers_log_past_its_opening_with_an_empty_journal_is_refused() -> None:
    store = Memory()
    SimulatedBroker.open(store, NAME, CASH)
    store.create(sim_account_key(NAME, 2), b"planted", "")
    before = dict(store.blobs)
    code, out, err = run(store, "account", "open", "--account", NAME, "--cash", "100000")
    assert (code, out) == (ithildin.REFUSED, "")
    assert "the simulated broker of shadow1 has gone past its opening while its journal" in err
    assert store.blobs == before


def test_a_brokers_half_with_other_cash_is_refused_and_the_journal_stays_empty() -> None:
    store = Memory()
    SimulatedBroker.open(store, NAME, CASH + 1)
    before = dict(store.blobs)
    code, _, err = run(store, "account", "open", "--account", NAME, "--cash", "100000")
    assert code == ithildin.REFUSED and "holds another opening of the account, with 100001" in err
    assert store.blobs == before


PAPER = "paper1"


def test_paper_opens_its_journal_alone_since_its_first_recover_reads_alpaca() -> None:
    # The table's own row, so a paper1 row that read as shadow, and would write a simulated
    # broker's half into paper's bucket, fails here.
    store = Memory()
    assert account(PAPER).mode is Mode.PAPER
    code, out, err = run(store, "account", "open", "--account", PAPER, "--cash", "100000")
    assert (code, err) == (ithildin.DONE, "")
    assert out.startswith("paper1 is open with 100000 of cash in its journal's entry 1. ")
    assert "recover reads Alpaca's account and holds it" in out
    assert [record_of(e) for e in Journal(store, PAPER).read()] == [OpeningEntry(PAPER, CASH)]
    assert Journal(store, PAPER).view().opened_at == NOW
    # No simulated broker's half is written on paper.
    assert not [k for k in store.blobs if k.startswith(sim_account_key(PAPER, 1).rsplit("/", 1)[0])]


def test_paper_opened_again_with_the_same_cash_writes_nothing() -> None:
    store = Memory()
    run(store, "account", "open", "--account", PAPER, "--cash", "100000")
    before = dict(store.blobs)
    code, out, err = run(store, "account", "open", "--account", PAPER, "--cash", "100000.00")
    assert (code, err) == (ithildin.DONE, "")
    assert (
        out == "paper1 is already open with 100000.00 of cash in its journal's entry 1, so nothing "
        "was written\n"
    )
    assert store.blobs == before


def test_paper_opened_again_with_other_cash_is_refused_and_writes_nothing() -> None:
    store = Memory()
    run(store, "account", "open", "--account", PAPER, "--cash", "100000")
    before = dict(store.blobs)
    code, out, err = run(store, "account", "open", "--account", PAPER, "--cash", "100001")
    assert (code, out) == (ithildin.REFUSED, "")
    assert "opens it with 100000 of cash, not 100001" in err
    assert store.blobs == before


def test_an_account_the_table_does_not_name_is_refused() -> None:
    store = Memory()
    code, out, err = run(store, "account", "open", "--account", "live1", "--cash", "100000")
    assert (code, out) == (ithildin.REFUSED, "")
    assert "knows no account 'live1'" in err
    assert store.blobs == {}


@pytest.mark.parametrize("cash", ["0", "-5", "NaN", "Infinity", "lots"])
def test_cash_that_is_not_above_zero_is_a_usage_error(cash: str) -> None:
    store = Memory()
    code, out, err = run(store, "account", "open", "--account", NAME, "--cash", cash)
    assert (code, out) == (ithildin.USAGE, "")
    assert err.count("\n") == 1
    assert store.blobs == {}
