"""A person's confirmation of a fill the platform did not send, and the book it moves (#874).

The broker can trade in the account on its own, and the journal keeps the fill as unmatched. An
`outside_fill` entry then brings it into one strategy's book. docs/design.md's `### Orders the
platform did not send` gives the rules. `ithildin fill confirm` writes the kind, which
tests/test_ithildin_fills.py holds, and each entry here is built by hand. Every figure is made up.
"""

from __future__ import annotations

import io
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from ithildinruntime.core import (
    BOOK_OUTPUT,
    LOSS_UNREAD,
    SUITE,
    VALUATION_OUTPUT,
    Fill,
    Halt,
    InstrumentId,
    OrderIntent,
    OrderState,
    StopState,
    StoreError,
    StoreUnavailable,
    account_halt_key,
    caps_key,
    encode,
    journal_entry_key,
    kill_switch_key,
    open_firings,
    order_id,
    release_key,
    sha256_of,
)
from ithildinruntime.core.keys import checkpoint_key
from ithildinruntime.execution.breaker import Breaker
from ithildinruntime.execution.brokers.faults import EditCash, EditPosition, Faults, OrderFault
from ithildinruntime.execution.patience import Patience
from ithildinruntime.execution.recover import _at_close
from ithildinruntime.execution.send import SendStage
from ithildinruntime.execution.suite import UNRUN
from ithildinruntime.journal import (
    CHECKPOINT,
    ClearEntry,
    Journal,
    OutsideFillEntry,
    Repeat,
    StrategyOffEntry,
    StrategyOnEntry,
    SuiteEntry,
    View,
)
from ithildinruntime.journal.initial_risk import positions, result_before_cost
from ithildinruntime.journal.lone_legs import _exposure, _leg_fills
from ithildinruntime.risk import Gate
from tests import test_suite_run as suites
from tests import test_sync_thread as syncs
from tests.support import gates
from tests.support.journals import (
    ACCOUNT,
    AT,
    BY,
    CHAN,
    GLD,
    LATE,
    OTHER,
    USO,
    WRITER,
    Memory,
    add,
    bring_in,
    confirm,
    confirmation,
    fill,
    filled,
    opening,
    outside_fill,
    planned,
    read,
    route,
    shown,
    started,
    unmatched_fill,
    unmatched_order,
    unmatched_record,
)
from tests.support.journals import broker_record as record
from tests.support.journals import foreign as order
from tests.support.order_world import SHADOW_TOP, Clock
from tests.support.recover_world import RecoverWorld
from tests.support.send_world import SendWorld
from tests.support.sim_world import ACCOUNT as SIM_ACCOUNT
from tests.support.sim_world import CASH as SIM_CASH
from tests.support.sim_world import after, close_of
from tests.support.watched_broker import watch_cancels
from tests.test_broker_records import _fills
from tests.test_journal_book import accepts, refuses
from tests.test_kill_switch import pull, resting, switch
from tests.test_patience import RETRY
from tests.test_recover import DAYS, doctored, flat_prices
from tests.test_report_figures import MON, TUE, Account, broker
from tests.test_send import CLOSES, FULL, PAIR
from tests.test_send_retry import Late
from tests.test_sync_thread import NEAR, PASS_LIMIT, TICK

D = Decimal
CASH = D(100_000)
ONE = planned(1, 4)
# The broker's own sale of a holding of 100 GLD at 45, under an order the platform never sent.
SOLD = fill("x::1", "x-1", -100, "45", GLD)


def holding(qty: int = 100, price: str = "50", strategy: str = CHAN) -> Journal:
    """A journal whose strategy bought `qty` GLD at `price` under an order that filled."""
    bought = planned(1, qty, GLD, strategy)
    journal = started(bought)
    for made in route("Acknowledged", bought):
        add(journal, made)
    add(journal, filled(fill("f1", "b1", qty, price)))
    return journal


def caps(needs_blob: bool) -> bytes:
    """A hard caps blob the release test can read, which says whether a clear needs a blob."""
    top = {"format": 1, "account": ACCOUNT, "limits": {}, "release_needs_blob": needs_blob}
    return encode(top)


def off(journal: Journal, strategy: str = CHAN) -> int:
    return add(journal, StrategyOffEntry(strategy, '"off-1"', AT, "a trade at the broker", BY))


def _copy(journal: Journal) -> Journal:
    """The same entries on a store of their own, for an entry that is to be refused."""
    return Journal(Memory(journal._store.blobs), ACCOUNT, WRITER)  # type: ignore[attr-defined]


def stopped(journal: Journal, record: OutsideFillEntry, match: str) -> None:
    """`record` stores nothing and halts, and a reader halts the same way on one written past it.

    It is `refuses` for a journal that already holds an `outside_fill`, whose blob each view
    reads again.
    """
    journal = Journal(Memory(journal._store.blobs), ACCOUNT, WRITER)  # type: ignore[attr-defined]
    before = dict(journal._store.blobs)  # type: ignore[attr-defined]
    with pytest.raises(Halt, match=match) as at_record:
        journal.record(journal.view(), record, AT)
    assert journal._store.blobs == before  # type: ignore[attr-defined]
    add(journal, record)
    with pytest.raises(Halt) as at_replay:
        Journal(journal._store, ACCOUNT).view()
    assert at_replay.value.reason == at_record.value.reason


# Rule 1: it moves the strategy's positions and cash by each fill, at the broker's own figures.


def test_1_a_fill_moves_the_strategys_position_and_the_cash_at_the_brokers_price() -> None:
    journal = holding()
    kept = add(journal, unmatched_fill(SOLD))
    switched = off(journal)
    confirm(journal, (kept,))
    before = journal.view()
    view = accepts(journal, outside_fill(kept, off=switched))
    # 100,000 less 100 at 50, and then 100 at 45 back.
    assert before._cash == CASH - 5_000
    book = journal.view().book
    assert book.cash == CASH - 5_000 + 4_500
    # A strategy that holds no share any more is out of the book, as after its own sale.
    assert book.positions_by_strategy == {}
    assert view.outside_fills[view.through.seq].fills == (SOLD,)
    # It is no correction, and no order of the platform's moved.
    assert book.corrections == ()
    assert dict(view.orders) == dict(before.orders)


def test_1_every_fill_of_one_entry_moves_the_one_strategy_it_names() -> None:
    journal = holding()
    part = replace(SOLD, qty=D(-60))
    bought = fill("x::2", "x-2", 7, "20.5", USO)
    seq = bring_in(journal, part, bought, strategy=OTHER, source="other")
    book = journal.view().book
    assert book.cash == CASH - 5_000 + 60 * 45 - 7 * D("20.5")
    # The broker's sale is the strategy's the person named, whoever holds the shares.
    assert book.positions_by_strategy == {
        CHAN: {GLD: D(100)},
        OTHER: {GLD: D(-60), USO: D(7)},
    }
    assert book.replayed_through == seq
    entry = journal.view().outside_fills[seq].entry
    assert (entry.strategy, entry.source, entry.off) == (OTHER, "other", seq - 1)


def test_1_an_earlier_view_shows_no_fill_brought_in_after_it() -> None:
    journal = holding()
    before = journal.view()
    seq = bring_in(journal, SOLD)
    after = journal.view()
    assert (dict(before.outside_fills), dict(before.brought_in)) == ({}, {})
    assert "x::1" not in before.fills and before.book.cash == CASH - 5_000
    assert dict(after.brought_in) == {seq - 2: seq} and "x::1" in after.fills


def test_1_an_entry_names_an_unmatched_fill_and_a_switch_off_before_it() -> None:
    journal = holding()
    kept_record = add(journal, unmatched_record(record()))
    kept_order = add(journal, unmatched_order(order("x-1")))
    kept = add(journal, unmatched_fill(SOLD))
    theirs = off(journal, OTHER)
    on = add(journal, StrategyOnEntry(CHAN, '"off-1"', AT, "back on", BY))
    switched = off(journal)
    for number in (kept_record, kept_order, switched, 1, 99):
        refuses(
            Journal(Memory(journal._store.blobs), ACCOUNT, WRITER),
            outside_fill(*sorted({kept, number}), off=switched),
            f"brings in entry {number}, which keeps no unmatched fill before it",
        )
    for number in (theirs, on, kept, 99):
        refuses(
            Journal(Memory(journal._store.blobs), ACCOUNT, WRITER),
            outside_fill(kept, off=number),
            f"names entry {number} as the switch-off of {CHAN}, which is no strategy_off",
        )


@pytest.mark.parametrize(
    ("made", "said"),
    [
        (replace(SOLD, qty=D(0)), "is for zero shares"),
        (replace(SOLD, price=D(0)), "has a price of 0, not above zero"),
        (replace(SOLD, correction_id="c-1"), "carries a correction's id"),
        (replace(SOLD, instrument=InstrumentId("a b")), "in "),
    ],
    ids=["no-shares", "no-price", "correction", "no-instrument"],
)
def test_1_a_fill_no_book_can_take_is_refused(made: object, said: str) -> None:
    """An unmatched entry keeps what came, so the entry that moves a book holds it to a fill's
    bounds."""
    journal = holding()
    kept = add(journal, unmatched_fill(made))  # type: ignore[arg-type]
    refuses(journal, outside_fill(kept, off=off(journal)), f"brings in entry {kept}, .*{said}")


def test_1_a_switch_off_a_later_switch_on_ended_is_refused() -> None:
    """The strategy would trade again on a book a person is still changing."""
    journal = holding()
    kept = add(journal, unmatched_fill(SOLD))
    ended = off(journal)
    on = add(journal, StrategyOnEntry(CHAN, '"off-1"', AT, "back on", BY))
    said = f"names the switch-off of {CHAN} at entry {ended}, which entry {on} ended"
    refuses(_copy(journal), outside_fill(kept, off=ended), said)
    # The switch-off after it stands, though its blob carries the same tag.
    again = off(journal)
    confirm(journal, (kept,))
    # A switch-on of another strategy, or of another switch-off, ends nothing of this one.
    add(journal, StrategyOnEntry(OTHER, '"off-1"', AT, "back on", BY))
    add(journal, StrategyOnEntry(CHAN, '"off-9"', AT, "back on", BY))
    add(journal, StrategyOnEntry(CHAN, '"off-1"', AT + timedelta(seconds=1), "back on", BY))
    add(journal, outside_fill(kept, off=again))
    assert journal.view().book.cash == CASH - 500


def test_1_a_fill_of_an_order_that_has_not_ended_is_refused() -> None:
    """The order would stay open for good, because no `fill` entry would end it."""
    one = planned(1, 4)
    journal = started(one)
    for made in route("Acknowledged", one):
        add(journal, made)
    kept = add(journal, unmatched_fill(fill("x::1", "b1", 4, "11")))
    record = outside_fill(kept, off=off(journal))
    said = f"a fill of the order {one.client_order_id}, which has not ended"
    refuses(_copy(journal), record, said)
    # One with no broker id of the order's, which names it by the platform's own, is refused too.
    named = replace(fill("x::2", "x-2", 4, "11"), client_order_id=one.client_order_id)
    kept = add(journal, unmatched_fill(named))
    record = outside_fill(kept, off=off(journal))
    refuses(_copy(journal), record, said)


def test_1_a_fill_of_an_order_filled_in_part_is_refused() -> None:
    one = planned(1, 4)
    journal = started(one)
    for made in route("PartlyFilled", one):
        add(journal, made)
    assert journal.view().orders[one.client_order_id].filled
    kept = add(journal, unmatched_fill(fill("x::1", "b1", 1, "11")))
    refuses(journal, outside_fill(kept, off=off(journal)), "which has not ended")


def test_1_a_contract_suites_fill_is_refused() -> None:
    journal = started()
    at = AT + timedelta(seconds=4)
    order = planned(1, 2, GLD, SUITE, at=at)
    run = add(journal, SuiteEntry("paper", "2026-10-01", at, 3, (order,), CHAN))
    for made in route("Expired", order, decided=run, broker="b9"):
        add(journal, made)
    said = "a fill of a contract-suite order, whose shares are no strategy's"
    named = replace(fill("x::2", "b9", 1, "11"), client_order_id=order.client_order_id)
    kept = add(journal, unmatched_fill(named))
    record = outside_fill(kept, off=off(journal))
    refuses(_copy(journal), record, said)
    kept = add(journal, unmatched_fill(fill("x::1", "b9", 1, "11")))
    refuses(journal, outside_fill(kept, off=off(journal)), said)


# Rule 2: one broker fill enters a book once, by its id.


def test_2_a_fill_already_brought_in_is_refused_and_a_copied_entry_halts() -> None:
    journal = holding()
    seq = bring_in(journal, SOLD)
    kept, switched = seq - 2, seq - 1
    for source in ("broker", "other"):
        stopped(
            journal,
            outside_fill(kept, off=switched, source=source),
            f"brings in the fill x::1 at entry {kept}, which a book already holds",
        )


def test_2_one_fill_kept_twice_under_one_id_enters_once() -> None:
    """The broker listed the fill again with another price, so the journal keeps both."""
    journal = holding()
    first = add(journal, unmatched_fill(SOLD))
    again = add(journal, unmatched_fill(replace(SOLD, price=D(46))))
    switched = off(journal)
    said = f"brings in the fill x::1 at entry {again}, which a book already holds"
    both = Journal(Memory(journal._store.blobs), ACCOUNT, WRITER)
    refuses(both, outside_fill(first, again, off=switched), said)
    confirm(journal, (first,))
    add(journal, outside_fill(first, off=switched))
    stopped(journal, outside_fill(again, off=switched), said)


def test_2_a_repeat_of_a_fill_brought_in_is_read_as_one_held() -> None:
    journal = holding()
    bring_in(journal, SOLD)
    view = journal.view()
    assert view.repeats(replace(SOLD, received_at=AT + timedelta(days=1))) is (Repeat.HELD)
    assert view.repeats(replace(SOLD, price=D(46))) is Repeat.DIFFERS
    # A second copy of it under any kind moves nothing.
    add(journal, filled(SOLD))
    assert journal.view().book.cash == view.book.cash == CASH - 500


def test_2_the_unmatched_entry_stays_for_the_kill_switchs_pull_it_owes() -> None:
    journal = holding()
    seq = bring_in(journal, SOLD)
    view = journal.view()
    assert [(one.seq, one.kind) for one in view.unmatched] == [(seq - 2, "fill")]
    assert view.owed_pulls == ((seq - 2, f"outside-{seq - 2}"),)
    # A cash record holds the account and owes no pull of the kill switch.
    add(journal, unmatched_record(record("r1", "5000")))
    assert journal.view().owed_pulls == view.owed_pulls


# Rule 3: it counts only while the owner's blob reads back and names the same values.


def test_3_a_blob_that_is_not_stored_holds_the_book_and_is_named() -> None:
    journal = holding()
    seq = bring_in(journal, SOLD, stored=False)
    entry = journal.view().outside_fills[seq].entry
    with pytest.raises(Halt) as halted:
        _ = journal.view().book
    assert (
        f"entry {seq} brings the fills at {seq - 2} into {CHAN}'s book, and holds the account "
        "until the owner's confirmation of it is read: the owner's confirmation "
        f"{release_key(ACCOUNT, entry.record)} is not stored"
    ) in halted.value.reason
    # The fill's own entry holds nothing any more, so the owner is told of one thing.
    assert "keeps an unmatched fill" not in halted.value.reason
    confirm(journal, entry.entries)
    assert journal.view().book.positions_by_strategy == {}


def test_3_a_blob_the_store_cannot_read_holds_the_book_and_says_the_read_failed() -> None:
    """An outage of the confirmation alone halts the whole book, and the next view reads again."""
    journal = holding()
    bring_in(journal, SOLD)
    store = journal._store
    real, down = store.get, [True]

    def get(key: str) -> bytes:
        if down[0] and "/releases/" in key:
            raise TimeoutError("words of the store's own")
        return real(key)

    store.get = get  # type: ignore[method-assign]
    with pytest.raises(Halt) as halted:
        _ = journal.view().book
    assert "could not be read (TimeoutError)" in halted.value.reason
    assert "the store's own" not in halted.value.reason
    down[0] = False
    assert journal.view().book.cash == CASH - 500


@pytest.mark.parametrize(
    ("changes", "said"),
    [
        ({"account": "paper-2"}, "does not name the account paper-1"),
        ({"entries": [6]}, "names other entries"),
        ({"entries": []}, "names other entries"),
        ({"entries": "8"}, "names other entries"),
        ({"entries": [True]}, "names other entries"),
        ({"strategy": OTHER}, "names another strategy"),
        ({"source": "other"}, "names another source"),
        ({"source": None}, "names another source"),
    ],
)
def test_3_a_blob_that_names_other_values_confirms_nothing(
    changes: Mapping[str, object], said: str
) -> None:
    journal = holding()
    kept = add(journal, unmatched_fill(SOLD))
    body = confirmation((kept,), changes=changes)
    record = sha256_of(body)
    journal._store.blobs[release_key(ACCOUNT, record)] = body  # type: ignore[attr-defined]
    add(journal, outside_fill(kept, off=off(journal), record=record))
    with pytest.raises(Halt, match=said):
        _ = journal.view().book


@pytest.mark.parametrize("named", [(0,), (1,), (0, 2), (0, 1, 2)])
def test_3_a_blob_that_names_some_of_the_fills_or_more_confirms_none(
    named: tuple[int, ...],
) -> None:
    journal = holding()
    kept = [add(journal, unmatched_fill(fill(f"x::{n}", f"x-{n}", -1, "45"))) for n in range(3)]
    body = confirmation(tuple(kept[n] for n in named))
    record = sha256_of(body)
    journal._store.blobs[release_key(ACCOUNT, record)] = body  # type: ignore[attr-defined]
    add(journal, outside_fill(kept[0], kept[1], off=off(journal), record=record))
    with pytest.raises(Halt, match="names other entries"):
        _ = journal.view().book


def test_3_an_entrys_number_written_as_another_json_type_confirms_nothing() -> None:
    """`true` and `1.0` both equal 1 in Python, and neither is an entry's number."""
    journal = Journal(Memory(), ACCOUNT, WRITER)
    add(journal, opening())
    add(journal, read())
    kept = add(journal, unmatched_fill(fill("x::1", "x-1", 1, "45")))
    switched = off(journal)
    for written, passes in ((b"3", True), (b"3.0", False), (b'"3"', False), (b"4", False)):
        body = (
            b'{"account":"paper-1","entries":[' + written + b'],"source":"broker",'
            b'"strategy":"chan_bollinger"}'
        )
        made = Journal(Memory(journal._store.blobs), ACCOUNT, WRITER)
        made._store.blobs[release_key(ACCOUNT, sha256_of(body))] = body  # type: ignore[attr-defined]
        add(made, outside_fill(kept, off=switched, record=sha256_of(body)))
        answers = list(made.view().releases.values())
        assert (answers == [None]) is passes, written


@pytest.mark.parametrize(
    ("body", "said"),
    [
        (b"[]", "is not a JSON object"),
        (b"{", "is not JSON"),
        (b"\xff", "is not JSON"),
        (b"{" + b" " * 4096 + b"}", "does not hold the bytes of its SHA-256"),
    ],
)
def test_3_a_blob_that_is_no_record_confirms_nothing(body: bytes, said: str) -> None:
    journal = holding()
    kept = add(journal, unmatched_fill(SOLD))
    record = sha256_of(body)
    journal._store.blobs[release_key(ACCOUNT, record)] = body  # type: ignore[attr-defined]
    add(journal, outside_fill(kept, off=off(journal), record=record))
    with pytest.raises(Halt, match=said):
        _ = journal.view().book


def test_3_a_blob_whose_bytes_changed_confirms_nothing() -> None:
    journal = holding()
    seq = bring_in(journal, SOLD)
    key = release_key(ACCOUNT, journal.view().outside_fills[seq].entry.record)
    journal._store.blobs[key] += b" "  # type: ignore[attr-defined]
    with pytest.raises(Halt, match="does not hold the bytes of its SHA-256"):
        _ = journal.view().book


def test_3_caps_that_need_no_blob_relax_nothing() -> None:
    """Shadow and paper can let a `clear` count with no blob, which reaches no `outside_fill`."""
    journal = holding()
    store = journal._store
    store.blobs[caps_key(ACCOUNT)] = caps(False)  # type: ignore[attr-defined]
    # These caps let a clear alone release an unmatched entry that no `outside_fill` names.
    other = add(journal, unmatched_fill(fill("x::9", "x-9", 1)))
    add(journal, ClearEntry(str(other), None, "looked at", BY))
    assert journal.view().book.cash == CASH - 5_000
    seq = bring_in(journal, SOLD, stored=False)
    for named in (seq, seq - 2):
        add(journal, ClearEntry(str(named), None, "a clear of it", BY))
    with pytest.raises(Halt, match=f"entry {seq} brings .* is not stored"):
        _ = journal.view().book


def test_3_a_view_record_gives_holds_until_the_blob_is_read() -> None:
    journal = holding()
    kept = add(journal, unmatched_fill(SOLD))
    switched = off(journal)
    confirm(journal, (kept,))
    _, view = journal.record(journal.view(), outside_fill(kept, off=switched), AT)
    with pytest.raises(Halt, match="it has not been read since the entry was stored"):
        _ = view.book
    assert journal.view().book.cash == CASH - 500


def test_3_a_clears_blob_confirms_no_fill_and_a_confirmation_releases_no_halt() -> None:
    journal = holding()
    kept = add(journal, unmatched_fill(SOLD))
    release = encode({"account": ACCOUNT, "firing": str(kept)})
    store = journal._store
    store.blobs[release_key(ACCOUNT, sha256_of(release))] = release  # type: ignore[attr-defined]
    confirmed = confirm(journal, (kept,))
    store.blobs[caps_key(ACCOUNT)] = caps(True)  # type: ignore[attr-defined]
    record = sha256_of(store.blobs[confirmed])  # type: ignore[attr-defined]
    add(journal, ClearEntry(str(kept), record, "a clear", BY))
    with pytest.raises(Halt, match="its clear released nothing: .* names another firing"):
        _ = journal.view().book
    add(journal, outside_fill(kept, off=off(journal), record=sha256_of(release)))
    with pytest.raises(Halt, match="names other entries"):
        _ = journal.view().book


def _failing(journal: Journal, times: int) -> tuple[Journal, list[str]]:
    """The journal on a store whose next `times` reads of an owner's blob give no answer."""
    store = Memory(journal._store.blobs)  # type: ignore[attr-defined]
    real, asked = store.get, []

    def get(key: str) -> bytes:
        if "/releases/" in key:
            asked.append(key)
            if len(asked) <= times:
                raise StoreUnavailable(key, "503 SlowDown: the store's own words")
        return real(key)

    store.get = get  # type: ignore[method-assign]
    return Journal(store, ACCOUNT), asked


def test_3_a_blob_the_store_does_not_give_at_once_is_asked_for_again() -> None:
    journal = holding()
    bring_in(journal, SOLD)
    # An entry a clear released beside it holds nothing, and hides nothing.
    journal._store.blobs[caps_key(ACCOUNT)] = caps(False)  # type: ignore[attr-defined]
    kept = add(journal, unmatched_fill(fill("x::9", "x-9", 1, "45")))
    add(journal, ClearEntry(str(kept), None, "looked at", BY))
    clock, counted = Clock(AT), []
    tries = Patience(clock, RETRY, clock.wait, counted.append).tries(lambda: None)
    again, asked = _failing(journal, 2)
    assert tries.view(again.view).book.cash == CASH - 500
    assert len(asked) == 3 and clock.waits == [1.0, 2.0]
    # The call was answered in the end, so the breaker hears of no failure.
    assert counted == [None]


def test_3_a_blob_that_stays_unread_counts_on_the_breaker_and_still_gives_a_view() -> None:
    journal = holding()
    bring_in(journal, SOLD)
    clock, opened = Clock(AT), []
    breaker = Breaker("store", clock, opened.append)
    patience = Patience(clock, RETRY, clock.wait, breaker.record)
    down, _ = _failing(journal, 10_000)
    for _ in range(3):
        assert not breaker.open
        view = patience.tries(lambda: None).view(down.view)
        with pytest.raises(Halt, match=r"could not be read \(StoreUnavailable 503 SlowDown\)"):
            _ = view.book
        assert view.orders
    assert breaker.open and len(opened) == 1


def test_3_a_journal_that_stops_answering_between_two_tries_gives_no_older_view() -> None:
    journal = holding()
    bring_in(journal, SOLD)
    down, _ = _failing(journal, 10_000)
    seen: list[View] = []

    def read() -> View:
        if seen:
            raise StoreUnavailable("journal/", "503 SlowDown")
        seen.append(down.view())
        return seen[0]

    clock = Clock(AT)
    with pytest.raises(StoreUnavailable, match="journal/"):
        Patience(clock, RETRY, clock.wait).tries(lambda: None).view(read)


def test_3_a_clears_blob_the_store_does_not_give_at_once_is_asked_for_again() -> None:
    """The caps blob, or the owner's blob a `clear` names, holds the book the same way."""
    journal = holding()
    kept = add(journal, unmatched_fill(SOLD))
    blob = encode({"account": ACCOUNT, "firing": str(kept)})
    journal._store.blobs[caps_key(ACCOUNT)] = caps(True)  # type: ignore[attr-defined]
    journal._store.blobs[release_key(ACCOUNT, sha256_of(blob))] = blob  # type: ignore[attr-defined]
    add(journal, ClearEntry(str(kept), sha256_of(blob), "looked at", BY))
    clock = Clock(AT)
    again, _ = _failing(journal, 1)
    tries = Patience(clock, RETRY, clock.wait).tries(lambda: None)
    assert tries.view(again.view).book.cash == CASH - 5000
    assert clock.waits == [1.0]


def test_3_a_blob_that_holds_nothing_is_not_asked_for_again() -> None:
    """One clear's blob releases the entry, so the book reads whatever the other's says."""
    journal = holding()
    kept = add(journal, unmatched_fill(SOLD))
    store = journal._store.blobs  # type: ignore[attr-defined]
    store[caps_key(ACCOUNT)] = caps(True)
    keys = []
    for reason in ("first", "second"):
        blob = encode({"account": ACCOUNT, "firing": str(kept), "reason": reason})
        keys.append(release_key(ACCOUNT, sha256_of(blob)))
        store[keys[-1]] = blob
        add(journal, ClearEntry(str(kept), sha256_of(blob), reason, BY))
    for down in keys:
        clock, counted = Clock(AT), []
        real = journal._store.get

        def get(key: str, down=down, real=real) -> bytes:
            if key == down:
                raise StoreUnavailable(key, "503 SlowDown")
            return real(key)

        one = Memory(store)
        one.get = get  # type: ignore[method-assign]
        tries = Patience(clock, RETRY, clock.wait, counted.append).tries(lambda: None)
        assert tries.view(Journal(one, ACCOUNT).view).book.cash == CASH - 5000
        assert clock.waits == [] and counted == [None]


# Rule 4: it ends the own halt of each entry it brings in.


def test_4_it_ends_the_halt_of_each_entry_it_brings_in_and_of_no_other() -> None:
    journal = holding()
    left = add(journal, unmatched_fill(fill("x::9", "x-9", 1, "45")))
    bring_in(journal, SOLD)
    view = journal.view()
    with pytest.raises(Halt) as halted:
        _ = view.book
    assert halted.value.reason.count("entry ") == 1
    assert f"entry {left} keeps an unmatched fill" in halted.value.reason
    assert list(view.entry_clears) == [left]


@pytest.mark.parametrize("stored", [True, False])
def test_4_the_open_firings_list_the_entry_only_while_its_blob_is_not_read(stored: bool) -> None:
    journal = holding()
    seq = bring_in(journal, SOLD, stored=stored)
    view = journal.view()
    found = open_firings(
        lambda prefix: [],
        journal._store.blobs.get,  # type: ignore[attr-defined]
        ACCOUNT,
        view.clears,
        view.entry_clears,
        view.confirmations,
    )
    assert [(one.firing, one.key, one.confirms) for one in found] == (
        [] if stored else [(str(seq), None, True)]
    )


# What reads an order's own fills leaves it out.


def test_a_late_fill_of_the_platforms_own_order_counts_in_no_orders_fills() -> None:
    """A fill that came after its order ended is unmatched, and names that order at the broker."""
    journal = started(ONE)
    for made in route("Expired", ONE):
        add(journal, made)
    late = fill("late", "b1", 1, "11")
    bring_in(journal, late)
    view = journal.view()
    ended = view.orders[ONE.client_order_id]
    assert (ended.state, ended.filled) == (OrderState.EXPIRED, D(2))
    assert [one.fill_id for one in view.order_fills] == ["b1-f1"]
    assert set(view.fills) == {"b1-f1", "late"}
    assert view.book.positions_by_strategy == {CHAN: {GLD: D(3)}}


# A checkpoint folds it as its entries do.


def _padded(entries: int, checkpoints: bool) -> Journal:
    """A journal whose `outside_fill` sits deep inside its first checkpoint, then reads."""
    journal = holding()
    seq = bring_in(journal, SOLD)
    assert seq < CHECKPOINT
    while journal.head().seq < entries:  # type: ignore[union-attr]
        add(journal, read())
    store = Memory(journal._store.blobs)  # type: ignore[attr-defined]
    if checkpoints:
        Journal(store, ACCOUNT).write_checkpoints()
    return Journal(store, ACCOUNT)


def test_a_checkpoint_that_holds_the_entry_folds_to_the_view_its_entries_give() -> None:
    """A start reads 500 entries as one blob, and the book it reaches is the same."""
    entries = CHECKPOINT + 3
    plain, packed = _padded(entries, False), _padded(entries, True)
    store = packed._store
    assert checkpoint_key(ACCOUNT, CHECKPOINT) in store.blobs  # type: ignore[attr-defined]
    keys: list[str] = []
    real: Callable[[str], bytes] = store.get
    store.get = lambda key: keys.append(key) or real(key)  # type: ignore[method-assign]
    view = packed.view()
    # The entry came from the checkpoint and not from its own key.
    (seq,) = view.outside_fills
    assert checkpoint_key(ACCOUNT, CHECKPOINT) in keys
    assert journal_entry_key(ACCOUNT, seq) not in keys
    one = plain.view()
    assert shown(view) == shown(one)
    for name in ("outside_fills", "brought_in", "releases", "confirmations", "persons"):
        assert dict(getattr(view, name)) == dict(getattr(one, name)), name
    assert view.book.cash == CASH - 500 and view.book.positions_by_strategy == {}


def test_the_entry_carries_what_the_close_reads() -> None:
    """#152 reads a close from the strategy, the source and the switch-off's number."""
    journal = holding()
    seq = bring_in(journal, SOLD)
    entry = journal.view().outside_fills[seq].entry
    assert isinstance(entry, OutsideFillEntry)
    assert (entry.strategy, entry.source) == (CHAN, "broker")
    assert isinstance(journal.view().persons[entry.off], StrategyOffEntry)
    # It moves the book, so it is not among the person's entries a send lets through.
    assert seq not in journal.view().persons


# Rule 5: V leaves out a fill the broker dates after V's session closed.

HELD, SOLD_AT = D(100), D(45)


def _sold(
    when: datetime, sold: Decimal = HELD, late: bool = False
) -> tuple[RecoverWorld, Fill, int]:
    """100 USO bought and held at 50, sold by the broker at 45 at `when`, and confirmed.

    The next decision is made ready and not run, with the sale at the broker too.
    """
    world = RecoverWorld(flat_prices())
    world.day(DAYS[1], [(HELD, USO)])
    world.day(DAYS[2], [])
    world.prepare(close_of(DAYS[3]))
    return world, *confirmed(world, -sold, SOLD_AT, USO, when)


def confirmed(
    world: RecoverWorld, qty: object, price: object, instrument: str, when: datetime
) -> tuple[Fill, int]:
    """A broker's own trade at `when`, confirmed as `CHAN`'s, and the entry that brought it in.

    The broker's reads at the next recover hold it too.
    """
    qty, price = Decimal(qty), Decimal(price)
    made = fill("x::1", "x-1", qty, price, instrument, at=when, received_at=when)
    kept = world._record(unmatched_fill(made))
    switched = world._record(StrategyOffEntry(gates.CHAN, '"off-1"', AT, "a trade", BY))
    body = confirmation((kept,), gates.CHAN, account=SIM_ACCOUNT)
    world.store.put(release_key(SIM_ACCOUNT, sha256_of(body)), body)
    seq = world._record(
        outside_fill(kept, off=switched, strategy=gates.CHAN, record=sha256_of(body))
    )
    calls = world.log.calls
    edits = {calls + 1: EditPosition(instrument, qty), calls + 2: EditCash(-qty * price)}
    world.faults = replace(world.faults, events=edits)
    return made, seq


def _the_days_loss(world: RecoverWorld) -> Decimal:
    book, value = world.entry(BOOK_OUTPUT), world.entry(VALUATION_OUTPUT)
    snapshot = world.snapshot(world.at)
    reading = Gate({}).loss_against(book, snapshot, D(1), value, StopState.ABSENT, world.at)
    return reading.loss


def test_5_v_leaves_out_a_fill_dated_after_its_close_and_the_loss_is_in_the_day() -> None:
    world, _, _ = _sold(close_of(DAYS[2]) + timedelta(hours=16))
    result = world.recover()
    assert result.halt is None, result.halt.reason
    book, value = world.entry(BOOK_OUTPUT), world.entry(VALUATION_OUTPUT)
    # The book is flat, 5,000 paid and 4,500 taken.
    assert book.positions_by_strategy == {} and book.cash == SIM_CASH - 500
    # V holds the shares at 50 and the cash before the sale.
    assert (value.positions, value.cash, value.value) == ({USO: HELD}, SIM_CASH - 5_000, SIM_CASH)
    assert value.session == DAYS[2]
    # With the sale in V, V would read 500 lower and the loss 0.
    assert _the_days_loss(world) == 500


@pytest.mark.parametrize(
    ("after", "left_out"), [(timedelta(0), False), (timedelta(microseconds=1), True)]
)
def test_5_a_fill_dated_at_the_close_belongs_to_the_session_that_closed(
    after: timedelta, left_out: bool
) -> None:
    world, _, _ = _sold(close_of(DAYS[2]) + after)
    assert world.recover().halt is None
    assert world.entry(VALUATION_OUTPUT).value == SIM_CASH - (0 if left_out else 500)
    assert _the_days_loss(world) == (500 if left_out else 0)


def test_5_a_part_of_a_holding_sold_leaves_the_rest_in_v() -> None:
    world, _, _ = _sold(close_of(DAYS[2]) + timedelta(hours=16), D(40))
    assert world.recover().halt is None
    assert world.entry(BOOK_OUTPUT).positions_by_strategy == {gates.CHAN: {USO: D(60)}}
    value = world.entry(VALUATION_OUTPUT)
    assert (value.positions, value.value) == ({USO: HELD}, SIM_CASH)
    assert _the_days_loss(world) == 40 * 5


def test_5_a_second_attempt_that_values_the_stored_book_gives_the_same_v() -> None:
    world, _, _ = _sold(close_of(DAYS[2]) + timedelta(hours=16))
    first = world.attempt()
    assert first.halt is None, first.halt.reason
    # The journal grows past the stored book, so the second attempt values the stored one.
    world.restart()
    world._record(ClearEntry("99", None, "a firing nothing raised", BY))
    second = world.attempt()
    assert second.halt is None, second.halt.reason
    assert second.outputs == first.outputs
    assert world.entry(BOOK_OUTPUT).replayed_through < world.view().through.seq


def test_5_a_stored_book_undoes_only_the_fills_it_was_built_through() -> None:
    journal = holding()
    bring_in(journal, fill("x::1", "x-1", -100, "45", GLD, at=LATE))
    book = journal.view().book
    seq = bring_in(journal, fill("x::2", "x-2", 3, "20", USO, at=LATE))
    view = journal.view()
    back = _at_close(book, view, AT)
    assert (back.positions_by_strategy[CHAN], back.cash) == ({GLD: D(100)}, CASH - 5_000)
    whole = _at_close(view.book, view, AT)
    assert (whole.replayed_through, whole.cash) == (seq, CASH - 5_000)
    # The purchase of USO is left out as the sale of GLD is.
    assert view.book.positions_by_strategy[CHAN] == {USO: D(3)}
    assert whole.positions_by_strategy[CHAN] == {GLD: D(100)}
    # A fill dated at or before the close is in the book it closed on.
    book = view.book
    assert _at_close(book, view, LATE) is book


@pytest.mark.parametrize("source", ["broker", "other"])
def test_5_v_leaves_out_every_late_fill_of_an_entry_whoever_made_it(source: str) -> None:
    journal = holding()
    halves = (fill(f"x::{n}", f"x-{n}", -50, "45", GLD, at=LATE) for n in (1, 2))
    bring_in(journal, *halves, source=source)
    # One more, which opened a position for a strategy that held nothing at the close.
    bring_in(journal, fill("x::3", "x-3", 4, "20", USO, at=LATE), strategy=OTHER, source=source)
    back = _at_close(journal.view().book, journal.view(), AT)
    assert (back.positions_by_strategy, back.cash) == ({CHAN: {GLD: D(100)}}, CASH - 5_000)


def test_2_a_broker_that_still_lists_the_fill_adds_nothing_and_a_changed_one_halts() -> None:
    for price, halts in ((D(0), False), (D(1), True)):
        world, sold, seq = _sold(close_of(DAYS[2]) + timedelta(hours=16))
        listed = replace(sold, price=sold.price + price)
        brokers = doctored(world, fills=lambda _, listed=listed: _fills(listed))
        result = world.attempt(world.stage(brokers=brokers))
        kinds = world.kinds(seq)
        assert ("disputed_fill" in kinds) is halts and "unmatched_fill" not in kinds
        assert (result.halt is not None) is halts, result.halt


# Rule 6: one that lands between recover's book and the send's read halts that decision.


def test_6_an_entry_that_lands_after_recovers_book_halts_the_send_and_holds_the_account() -> None:
    # The first day's orders are sent and filled, so the account has something to lose.
    made = SendWorld(CLOSES, caps_top=SHADOW_TOP)
    made.ready(close_of(FULL), PAIR)
    first = made.send_stage()
    assert first.halt is None, first.halt.reason
    writer = Journal(made.store, SIM_ACCOUNT, "c" * 32)

    def put(entry: object) -> int:
        ack, _ = writer.record(writer.view(), entry, made.clock.now())  # type: ignore[arg-type]
        return ack.seq

    # A person released the fill's own hold, so recover's book is built, and then confirms it.
    reading = max(writer.view().reads)
    kept = put(unmatched_fill(fill("x::1", "x-1", 1, "45", GLD), reading))
    put(ClearEntry(str(kept), None, "looked at", BY))
    switched = put(StrategyOffEntry("idle", '"off-1"', AT, "a trade", BY))
    made.ready(close_of(after(FULL)), PAIR)
    sent = made.submits()
    body = confirmation((kept,), "idle", account=SIM_ACCOUNT)
    made.store.put(release_key(SIM_ACCOUNT, sha256_of(body)), body)
    seq = put(outside_fill(kept, off=switched, strategy="idle", record=sha256_of(body)))
    result = made.send_stage()
    assert result.halt is not None and "another writer moved the book" in result.halt.reason
    assert f"entries {seq} came after the book recover stored" in result.halt.reason
    assert made.submits() == sent
    held = [key for key in made.store.blobs if "/halts/" in key]
    assert held == [account_halt_key(SIM_ACCOUNT, "execution", LOSS_UNREAD, made.at, 1)]


def _netting(made: SendWorld) -> tuple[Callable[[object], int], OutsideFillEntry]:
    """What writes an entry as a person does, and an `outside_fill` whose two fills net to nothing.

    So the book and the broker agree whenever it lands. Each fill's own hold is cleared first.
    """
    writer = Journal(made.store, SIM_ACCOUNT, "c" * 32)

    def put(entry: object) -> int:
        ack, _ = writer.record(writer.view(), entry, made.clock.now())  # type: ignore[arg-type]
        return ack.seq

    reading = max(writer.view().reads)
    kept = [put(unmatched_fill(fill(f"x::{n}", f"x-{n}", n, "20", USO), reading)) for n in (1, -1)]
    for number in kept:
        put(ClearEntry(str(number), None, "looked at", BY))
    switched = put(StrategyOffEntry("idle", '"off-1"', AT, "a trade", BY))
    body = confirmation(tuple(kept), "idle", account=SIM_ACCOUNT)
    made.store.put(release_key(SIM_ACCOUNT, sha256_of(body)), body)
    return put, outside_fill(*kept, off=switched, strategy="idle", record=sha256_of(body))


def _traded_once(faults: Faults | None = None) -> SendWorld:
    """A first day whose pair was sent and filled."""
    made = SendWorld(CLOSES, caps_top=SHADOW_TOP, **({} if faults is None else {"faults": faults}))
    made.ready(close_of(FULL), PAIR)
    first = made.send_stage()
    assert first.halt is None, first.halt.reason
    return made


@pytest.mark.parametrize("after_kind", ["read", "decision", "intent", "sending", "ack"])
def test_6_one_that_lands_later_stops_every_order_not_yet_sent(after_kind: str) -> None:
    """The plan was made on the book before it, so the gate would judge a book no plan saw.

    `after_kind` is the entry of the send stage it lands behind. The last check before the broker's
    call is what meets one behind an `intent` or a `sending`. The order already at the broker behind
    an `ack` stays there.
    """
    made = _traded_once()
    put, record = _netting(made)
    made.ready(close_of(after(FULL)), {gates.CHAN: {GLD: 5, USO: 7}})
    real, landed, before = made.store.create, [], made.submits()

    def create(key: str, data: bytes, *rest: object) -> object:
        stored = real(key, data, *rest)
        if not landed and "/journal/" in f"/{key}" and f'"kind":"{after_kind}"'.encode() in data:
            landed.append(0)
            landed[0] = put(record)
        return stored

    made.store.create = create  # type: ignore[method-assign]
    result = made.send_stage()
    assert result.halt is not None and landed and landed[0]
    assert f"entry {landed[0]}, an outside_fill, moved the book after" in result.halt.reason
    assert len(made.submits()) - len(before) == (1 if after_kind == "ack" else 0)


@pytest.mark.parametrize("takes", ["decision", "a number after it", "suite"])
def test_6_a_suite_run_does_not_start_on_a_decision_whose_book_it_moved(takes: str) -> None:
    """Its one order would be halted, and the run left open until the owner released it.

    `takes` is the entry whose number the `outside_fill` takes: the decision's own, which comes
    after its read, or the run's own, which it took after the run's checks.
    """
    made, later = suites.world(caps_top=SHADOW_TOP), after(FULL)
    suites.decided(made)
    put, record = _netting(made)
    real, landed = made.store.create, []

    def create(key: str, data: bytes, *rest: object) -> object:
        if not landed and f'"kind":"{takes}"'.encode() in data:
            landed.append(0)
            landed[0] = put(record)
        return real(key, data, *rest)

    made.store.create = create  # type: ignore[method-assign]
    suites.decided(made, later)
    if takes == "a number after it":
        landed.append(put(record))
        # A read since then is not the decision's.
        latest = made.view().reads
        put(latest[max(latest)])
    made.store.blobs.pop(kill_switch_key(SIM_ACCOUNT), None)
    made.clock.at = close_of(later) - timedelta(minutes=20, seconds=4)
    before, out = len(made.submits()), io.StringIO()
    assert suites.suite(made, out=out).order("buy") == UNRUN
    assert f"entry {landed[0]}, an outside_fill, moved the book after" in out.getvalue()
    assert "so run it again in the next session" in out.getvalue()
    assert not made.view().suites and len(made.submits()) == before


def test_3_one_read_the_store_does_not_answer_refuses_no_suite_run() -> None:
    made, later = suites.world(), after(FULL)
    suites.decided(made)
    put, record = _netting(made)
    put(record)
    suites.decided(made, later)
    made.store.blobs.pop(kill_switch_key(SIM_ACCOUNT), None)
    made.clock.at = close_of(later) - timedelta(minutes=20, seconds=4)
    asked = _miss(made.store, "/releases/")
    suites.suite(made).order("buy")
    assert len(asked) > 1 and len(made.view().suites) == 1


def test_3_one_read_of_the_caps_a_clear_waits_on_is_tried_again() -> None:
    """A later read that the store answers does not hide the one it did not."""
    journal = holding()
    kept = add(journal, unmatched_fill(fill("x::9", "x-9", 1)))
    add(journal, ClearEntry(str(kept), None, "looked at", BY))
    journal._store.blobs[caps_key(ACCOUNT)] = caps(False)  # type: ignore[attr-defined]
    bring_in(journal, SOLD)
    store, clock = Memory(journal._store.blobs), Clock(AT)  # type: ignore[attr-defined]
    asked = _miss(store, caps_key(ACCOUNT))
    tries = Patience(clock, RETRY, clock.wait).tries(lambda: None)
    assert tries.view(Journal(store, ACCOUNT).view).book.cash == CASH - 500
    assert len(asked) == 2


def _miss(store: Memory, named: str) -> list[str]:
    """Fail the first read of a key that holds `named`, and return the keys asked for."""
    real, asked = store.get, []

    def get(key: str) -> bytes:
        if named in key:
            asked.append(key)
            if len(asked) == 1:
                raise StoreUnavailable(key, "503 SlowDown")
        return real(key)

    store.get = get  # type: ignore[method-assign]
    return asked


@pytest.mark.parametrize("fails", [False, True], ids=["written", "a write fails"])
def test_3_the_sync_threads_pull_waits_on_no_blob(fails: bool) -> None:
    """A stranger's fill pulls the kill switch at once, and only then is the blob waited for."""
    made = syncs.world()
    put, record = _netting(made)
    put(record)
    base = syncs.strangers(made, 2)
    switch_key = kill_switch_key(SIM_ACCOUNT)
    made.store.blobs.pop(switch_key)
    _unanswered(made)
    made.clock.at += timedelta(seconds=60)
    create, pulled, kept, start = made.store.create, [], [], made.clock.elapsed

    def created(key: str, data: bytes, *rest: object) -> object:
        if key == switch_key:
            pulled.append(made.clock.elapsed)
        if b'"kind":"unmatched_fill"' in data:
            kept.append(key)
            if fails and len(kept) == 2:
                raise StoreError(key, "400 Bad")
        return create(key, data, *rest)

    made.store.create = created  # type: ignore[method-assign]
    if fails:
        with pytest.raises(Halt):
            syncs.sync(made, brokers=base)()
    else:
        assert "could not be read (StoreUnavailable" in syncs.sync(made, brokers=base)()
    assert pulled == [start] and len(kept) == 2


@pytest.mark.parametrize("left", [NEAR - TICK, NEAR + TICK], ids=["late", "in time"])
def test_3_the_sync_thread_waits_on_a_blob_only_where_the_wait_ends_before_the_decision(
    left: timedelta,
) -> None:
    made = syncs.world()
    put, record = _netting(made)
    put(record)
    made.caller = lambda: syncs.PULLER
    made.restart()
    # The pulls the fills owe are made first, so the wait on the blob is what is timed.
    for _ in range(2):
        made.account.pull_owed(made.view(), lambda: None)
        made.store.blobs.pop(kill_switch_key(SIM_ACCOUNT))
    assert not made.view().owed_pulls
    late = syncs.DECIDED + timedelta(minutes=6)
    made.clock.at = late - PASS_LIMIT
    seen = []

    def landed(number: int, op: str, key: str) -> None:
        if op == "create" and b'"kind":"fill"' in made.store.blobs.get(key, b""):
            seen.append(key)
            if len(seen) == 2:
                made.clock.at = late - left

    made.store.after = landed
    _unanswered(made)
    start = made.clock.elapsed
    told = syncs.sync(made, (syncs.DECIDED, late))()
    assert len(seen) == 2
    assert told.startswith("stopped: ") == (left < NEAR)
    assert ("could not be read (StoreUnavailable" in told) == (left > NEAR)
    assert (made.clock.elapsed > start) == (left > NEAR)


def test_5_a_short_bought_back_after_the_close_is_short_in_v() -> None:
    short = planned(1, -5, GLD)
    journal = started(short)
    for move in route("Acknowledged", short):
        add(journal, move)
    add(journal, filled(fill("f1", "b1", -5, "50")))
    bring_in(journal, fill("x::1", "x-1", 5, "60", GLD, at=LATE))
    view = journal.view()
    held = _at_close(view.book, view, AT)
    assert (held.positions_by_strategy, held.cash) == ({CHAN: {GLD: D(-5)}}, CASH + 250)


@pytest.mark.parametrize("meets", ["nothing else", "a first leg looked up", "a taken number"])
def test_3_one_read_the_store_does_not_answer_halts_no_decision(meets: str) -> None:
    """Whichever read of the owner's blob it is, from recover's first to the last order's."""
    # Twenty minutes before the close, so each read has time to be tried again.
    at = close_of(after(FULL)) - timedelta(minutes=20)
    nth = 0
    while True:
        nth += 1
        late = {order_id(gates.CHAN, at, 1): Late(1)} if meets == "a first leg looked up" else {}
        made = _traded_once(Faults(orders=late))
        put, record = _netting(made)
        put(record)
        real, asked, create, taken = made.store.get, [], made.store.create, []

        def created(key: str, data: bytes, *rest: object, create=create, put=put, taken=taken):
            # A person's entry takes the number of the plan's own.
            if meets == "a taken number" and not taken and b'"kind":"decision"' in data:
                taken.append(0)
                put(StrategyOffEntry("other", '"off-2"', AT, "a trade", BY))
            return create(key, data, *rest)

        made.store.create = created  # type: ignore[method-assign]

        def get(key: str, real=real, asked=asked, nth=nth) -> bytes:
            asked.extend([key] if "/releases/" in key else [])
            if "/releases/" in key and len(asked) == nth:
                raise StoreUnavailable(key, "503 SlowDown")
            return real(key)

        made.store.get = get  # type: ignore[method-assign]
        made.ready(at, {gates.CHAN: {GLD: 5, USO: -7}})
        before = len(made.submits())
        taken.clear()
        result = made.send_stage()
        assert result.halt is None, (nth, result.halt.reason)
        assert bool(taken) == (meets == "a taken number")
        assert len(made.submits()) == before + 2
        if len(asked) < nth:
            break
    assert nth > 5


def test_3_a_first_leg_looked_up_under_an_outage_of_the_blob_is_cancelled_and_paged() -> None:
    """The leg is at the broker and its partner cannot go, so neither is left alone unsaid."""
    at = close_of(after(FULL)) - timedelta(minutes=20)
    first, second = order_id(gates.CHAN, at, 1), order_id(gates.CHAN, at, 2)
    made = _traded_once(Faults(orders={first: Late(1)}))
    put, record = _netting(made)
    put(record)
    made.ready(at, {gates.CHAN: {GLD: 5, USO: -7}})
    create = made.store.create

    def created(key: str, data: bytes, *rest: object) -> object:
        stored = create(key, data, *rest)
        if b'"kind":"in_doubt"' in data:
            _unanswered(made)
        return stored

    made.store.create = created  # type: ignore[method-assign]
    result = made.send_stage()
    assert result.halt is not None
    assert "could not be read (StoreUnavailable 503 SlowDown)" in result.halt.reason
    orders = made.view().orders
    assert [orders[name].state for name in (first, second)] == [
        OrderState.CANCELLED,
        OrderState.ABANDONED,
    ]
    pages = [alarm.cause for alarm in made.alarms.alarms]
    assert [page.split(":")[:2] for page in pages] == [["execution.legs-stand", first]]


@pytest.mark.parametrize("lasts", [10.5, 1e9], ids=["back", "for good"])
def test_3_a_first_leg_is_told_of_where_the_whole_store_goes_down_at_the_blob(
    monkeypatch: pytest.MonkeyPatch, lasts: float
) -> None:
    """Back just after the read gives up, the leg is cancelled. For good, the page names it."""
    at = close_of(after(FULL)) - timedelta(minutes=20)
    first, second = order_id(gates.CHAN, at, 1), order_id(gates.CHAN, at, 2)
    made = _traded_once(Faults(orders={first: Late(1)}))
    put, record = _netting(made)
    put(record)
    made.ready(at, {gates.CHAN: {GLD: 5, USO: -7}})
    checks, down = SendStage._still_lasting, []

    def checked(self: SendStage, *args: object) -> None:
        for name in ("get", "head", "list", "create"):
            monkeypatch.setattr(made.store, name, failing(getattr(made.store, name)))
        checks(self, *args)  # type: ignore[arg-type]

    def failing(real: Callable[..., object]) -> Callable[..., object]:
        def called(key: str, *rest: object, **named: object) -> object:
            if not down and "/releases/" in key:
                down.append(made.clock.elapsed)
            if "/releases/" in key or (down and made.clock.elapsed - down[0] < lasts):
                raise StoreUnavailable(key, "503 SlowDown")
            return real(key, *rest, **named)

        return called

    monkeypatch.setattr(SendStage, "_still_lasting", checked)
    halt = made.send_stage().halt
    assert halt is not None and down
    monkeypatch.undo()
    assert ["execution.legs-stand", first] in [
        alarm.cause.split(":")[:2] for alarm in made.alarms.alarms
    ]
    orders = made.view().orders
    if lasts > 100:
        assert orders[first].state is OrderState.ACKNOWLEDGED and second not in orders
        assert f"{first} acknowledged" in halt.reason
        return
    assert [orders[name].state for name in (first, second)] == [
        OrderState.CANCELLED,
        OrderState.ABANDONED,
    ]


def test_3_a_view_whose_blobs_were_all_read_is_not_taken_again() -> None:
    made = _traded_once()
    put, record = _netting(made)
    put(record)
    view = made.account.view(lambda: None)
    assert view.unread is None and made.account.booked(view, lambda: None) is view


def test_3_a_cancel_waits_on_no_blob(monkeypatch: pytest.MonkeyPatch) -> None:
    """A leg left alone is cancelled at once, though the store gives no owner's blob."""
    second = order_id(gates.CHAN, close_of(after(FULL)), 2)
    made = _traded_once(Faults(orders={second: OrderFault.REJECT}))
    put, record = _netting(made)
    put(record)
    made.ready(close_of(after(FULL)), {gates.CHAN: {GLD: 5, USO: -7}})
    create, get, down = made.store.create, made.store.get, []

    def created(key: str, data: bytes, *rest: object) -> object:
        stored = create(key, data, *rest)
        if b'"kind":"rejected"' in data:
            down.append(made.clock.elapsed)
        return stored

    def got(key: str) -> bytes:
        if down and "/releases/" in key:
            raise StoreUnavailable(key, "503 SlowDown")
        return get(key)

    made.store.create, made.store.get = created, got  # type: ignore[method-assign]
    asked: list[float] = []
    calls = watch_cancels(monkeypatch, lambda _: asked.append(made.clock.elapsed))
    result = made.send_attempt()
    assert result.halt is not None and len(calls) == 1
    assert asked == down


def _unanswered(made: SendWorld) -> None:
    """The store gives no owner's blob from here on."""
    get = made.store.get

    def got(key: str) -> bytes:
        if "/releases/" in key:
            raise StoreUnavailable(key, "503 SlowDown")
        return get(key)

    made.store.get = got  # type: ignore[method-assign]


def test_3_the_kill_switchs_pass_waits_on_no_blob(monkeypatch: pytest.MonkeyPatch) -> None:
    made = resting()
    put, record = _netting(made)
    put(record)
    pull(made)
    _unanswered(made)
    started, asked = made.clock.elapsed, []
    watch_cancels(monkeypatch, lambda _: asked.append(made.clock.elapsed))
    assert switch(made)(lambda: None) is True
    assert asked == [started, started] and made.clock.elapsed == started


def test_3_a_pull_recover_owes_waits_on_no_blob() -> None:
    """An unmatched entry a crash left owes a pull, which recover makes first."""
    made = _traded_once()
    put, record = _netting(made)
    put(record)
    reading = max(made.view().reads)
    kept = put(unmatched_fill(fill("y::1", "y-1", 1, "20", USO), reading))
    # The pull names the role it is made under, which only a real store's login gives.
    made.caller = lambda: "arn:aws:sts::000000000000:assumed-role/runner/i-0"
    made.account = made.fresh_account()
    made.prepare(close_of(after(FULL)))
    _unanswered(made)
    create, pulled = made.store.create, []

    def created(key: str, data: bytes, *rest: object) -> object:
        pulled.extend([made.clock.elapsed] if key == kill_switch_key(SIM_ACCOUNT) else [])
        return create(key, data, *rest)

    made.store.create = created  # type: ignore[method-assign]
    started = made.clock.elapsed
    result = made.recover()
    assert result.halt is not None and f"entry {kept} keeps" in result.halt.reason
    assert pulled == [started]


# Rule 7: initial risk and results count it.


def _traded(sold: Fill | None = None) -> tuple[Account, OrderIntent]:
    """10 GLD bought at 200 on a worst loss of 400."""
    account = Account.in_memory()
    (buy,) = account.decide(MON, (GLD, 10))
    account.send(MON, buy)
    account.fill(MON, buy, 10, "200")
    return account, buy


def test_7_a_fill_that_closes_a_position_is_in_its_result_against_its_risk() -> None:
    account, _ = _traded()
    seq = bring_in(account.journal, fill("x::1", "x-1", -10, "150", GLD))
    (closed,) = positions(account.journal)
    assert closed.closed == seq and closed.initial_risk == D(400)
    # Bought 10 at 200 and the broker sold them at 150.
    assert result_before_cost(account.journal.view(), closed) == -500


def test_7_a_fill_on_a_flat_strategy_opens_a_position_with_no_initial_risk() -> None:
    account = Account.in_memory()
    add(account.journal, read())
    seq = bring_in(account.journal, fill("x::1", "x-1", 10, "200", GLD))
    (opened,) = positions(account.journal)
    assert (opened.opened, opened.closed, opened.counted) == (seq, None, ())
    assert opened.opened_outside and opened.initial_risk is None
    # An order that then closes it has a verdict, and the opening still has none.
    (sale,) = account.decide(TUE, (GLD, -10), adding=False)
    account.send(TUE, sale)
    account.fill(TUE, sale, -10, "190")
    (closed,) = positions(account.journal)
    assert closed.closed is not None and len(closed.counted) == 1
    assert closed.initial_risk is None
    assert result_before_cost(account.journal.view(), closed) == -100


def test_7_fills_that_net_to_flat_open_and_close_a_position_whose_result_counts() -> None:
    account = Account.in_memory()
    add(account.journal, read())
    seq = bring_in(
        account.journal,
        fill("x::1", "x-1", 10, "200", GLD),
        fill("x::2", "x-2", -10, "190", GLD),
    )
    (closed,) = positions(account.journal)
    assert (closed.opened, closed.closed) == (seq, seq)
    assert result_before_cost(account.journal.view(), closed) == -100


def test_7_a_result_counts_only_its_own_strategys_fills_inside_its_own_span() -> None:
    account, buy = _traded()
    bring_in(account.journal, fill("x::1", "x-1", 5, "10", USO), strategy=OTHER)
    bring_in(account.journal, fill("x::2", "x-2", -10, "150", GLD))
    # A later position of the same strategy, and a late fill that names the first one's order.
    bring_in(account.journal, fill("x::3", broker(buy), 3, "7", GLD))
    first, theirs, second = sorted(positions(account.journal), key=lambda p: p.opened)
    view = account.journal.view()
    assert (first.strategy, theirs.strategy, second.strategy) == (CHAN, OTHER, CHAN)
    assert result_before_cost(view, first) == -500
    assert result_before_cost(view, theirs) == -50
    assert result_before_cost(view, second) == -21


def test_7_the_read_halts_where_the_blob_does_not_confirm_the_fill() -> None:
    """An unmatched entry stops halting the views before its `outside_fill` only for good."""
    account, _ = _traded()
    seq = bring_in(account.journal, fill("x::1", "x-1", -10, "150", GLD), stored=False)
    with pytest.raises(Halt, match=f"entry {seq} brings .* is not stored"):
        positions(account.journal)


def test_7_the_read_halts_between_the_fill_and_an_entry_past_a_shared_read() -> None:
    """The report shares one read of the entries, and the confirmation can land after it."""
    account, _ = _traded()
    seq = bring_in(account.journal, fill("x::1", "x-1", -10, "150", GLD))
    shared = tuple(account.journal.read_hashed())
    (closed,) = positions(account.journal, shared)
    assert closed.closed == seq
    with pytest.raises(Halt, match=f"entry {seq - 2} keeps an unmatched fill"):
        positions(account.journal, shared[:-1])


def test_7_a_lone_leg_reads_its_orders_own_fills() -> None:
    """A late fill the broker sent under a decision's own order is not in that decision's net."""
    account, buy = _traded()
    bring_in(account.journal, fill("late", broker(buy), 5, "200", GLD))
    view = account.journal.view()
    assert _exposure(_leg_fills(view, [view.orders[buy.client_order_id]])) == 2_000
