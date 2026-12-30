"""`ithildin fill confirm`, against a store in memory and the simulated broker (#874).

The command's order is the point of most tests: it reads the journal, refuses, and only then
switches the strategy off, stores the owner's record and journals the entry. Every figure is made
up. tests/test_outside_fill.py holds what the entry does once it is journaled.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path

import pytest

from ithildinruntime.core import (
    BOOK_DIFFERS,
    LOSS_UNREAD,
    SUITE,
    BlobRef,
    Conflict,
    Halt,
    Mode,
    OrdersRead,
    OrderType,
    OutputFile,
    ReceivedPage,
    StoreUnavailable,
    StrategySource,
    SwitchEntry,
    SwitchPull,
    TimeInForce,
    account_halt_key,
    body_bytes,
    clear_step,
    encode_output,
    kill_switch_key,
    off_switch_key,
    release_key,
    sha256_of,
    strategy_halt_key,
    unconfirmed,
)
from ithildinruntime.core.accounts import Account
from ithildinruntime.execution.brokers.faults import (
    EditCash,
    EditPosition,
    ForeignOrder,
)
from ithildinruntime.journal import (
    ClearEntry,
    IntentEntry,
    Journal,
    OutsideFillEntry,
    ReadEntry,
    RowCancelAnswerEntry,
    RowCancelEntry,
    StrategyOffEntry,
    StrategyOnEntry,
    SuiteEntry,
)
from ithildinruntime.runtime import ithildin
from ithildinruntime.runtime.ithildin import fills, running
from ithildinruntime.runtime.ithildin.clears import Tools
from tests.support import gates
from tests.support.journals import (
    AT,
    BY,
    CHAN,
    GLD,
    OTHER,
    USO,
    Memory,
    ack,
    add,
    bring_in,
    broker_record,
    close,
    confirmation,
    decision,
    disputed,
    expired,
    fill,
    filled,
    foreign,
    opening,
    planned,
    read,
    route,
    unmatched_fill,
    unmatched_order,
    unmatched_record,
)
from tests.support.queues import header
from tests.support.recover_world import RecoverWorld
from tests.support.sim_world import ACCOUNT as SIM_ACCOUNT
from tests.support.sim_world import CASH as SIM_CASH
from tests.support.sim_world import close_of
from tests.test_broker_records import _fills
from tests.test_ithildin import NAME, NOW, WHO, WRITER, Hub, caps, put, released, run
from tests.test_kill_switch import pull, resting, switch
from tests.test_recover import DAYS, doctored, flat_prices
from tests.test_row_cancel import planted, rows_of

D = Decimal
DRILL = "drill_rest"
OFF = off_switch_key(NAME, DRILL)
SWITCH = kill_switch_key(NAME)
ONE = planned(1, 4, GLD, DRILL)
BOUGHT = fill("x::1", "x-1", 1, "45", GLD)


def world(*orders, store: Memory | None = None) -> tuple[Memory, Journal]:
    """Shadow1's store, whose releases read every kind, and its journal with one decision."""
    store = store or Memory()
    released(store)
    put(store, f"accounts/{NAME}/caps.json", caps())
    journal = Journal(store, NAME, WRITER)
    add(journal, opening(account=NAME))
    add(journal, read())
    add(journal, decision(*orders))
    return store, journal


def kept(journal: Journal, made=BOUGHT) -> int:
    return add(journal, unmatched_fill(made))


def confirm(
    store: Memory,
    *entries: int,
    strategy: str = DRILL,
    source: str = "other",
    reason: str = "bought by hand",
    **given,
):
    return run(
        store,
        *("fill", "confirm", "--account", NAME, "--entries", ",".join(map(str, entries))),
        *("--strategy", strategy, "--source", source, "--reason", reason),
        **given,
    )


def outside(store: Memory) -> dict[int, OutsideFillEntry]:
    return {seq: one.entry for seq, one in Journal(store, NAME).view().outside_fills.items()}


def offs(store: Memory) -> list[int]:
    persons = Journal(store, NAME).view().persons
    return [seq for seq, one in persons.items() if isinstance(one, StrategyOffEntry)]


def refused(store: Memory, said: str, *entries: int, code: int = ithildin.REFUSED, **given) -> str:
    """The command ends with `said` and leaves the store as it was."""
    before = dict(store.blobs)
    ended, _, err = confirm(store, *entries, **given)
    assert ended == code and said in err, err
    assert store.blobs == before
    return err


def steps(out: str) -> list[str]:
    """The numbered lines of what still stops the account, without their numbers."""
    found = [line.split(". ", 1) for line in out.splitlines() if line[:1].isdigit()]
    assert [n for n, _ in found] == [str(n) for n in range(1, len(found) + 1)]
    return [step for _, step in found]


def halt(store: Memory, cause: str, seconds: int = 0) -> str:
    """An account halt of `cause` as execution's hold names one, and its firing's id."""
    key = account_halt_key(NAME, "execution", cause, NOW + timedelta(seconds=seconds), 1)
    put(store, key, b'{"halt":{"unstored":[]}}')
    return key.rsplit("/", 1)[1].removesuffix(".json")


def pulled(store: Memory, *names: str) -> None:
    pull = SwitchPull("r", NOW, "ab" * 16)
    put(store, SWITCH, body_bytes(NAME, {name: SwitchEntry((pull,)) for name in names}))


def waits(store: Memory, seq: int) -> str:
    """The step between the holds and the kill switch, once entry `seq` is journaled."""
    at = next(Journal(store, NAME).read(seq - 1)).built_at
    return (
        "before any clear of the kill switch, see that the `stage execution/recover` line of "
        f"`ithildin status --account {NAME}` names a decision later than {at:%Y%m%dT%H%M%SZ}, "
        f"when entry {seq} was journaled, and says `succeeded`"
    )


def owes(seq: int) -> str:
    name = f"outside-{seq}"
    return (
        f"the kill switch's entry {name}, which execution still owes for entry {seq} and pulls "
        f"once no switch stands. Then {clear_step(NAME, name)}"
    )


# What it writes


def test_it_switches_the_strategy_off_stores_the_record_and_moves_the_book() -> None:
    store, journal = world()
    seq = kept(journal)
    code, out, err = confirm(store, seq)
    assert (code, err) == (ithildin.DONE, "")
    ((made, entry),) = outside(store).items()
    (off,) = offs(store)
    assert off == seq + 1 and made == seq + 2
    assert (entry.entries, entry.strategy, entry.source) == ((seq,), DRILL, "other")
    assert (entry.off, entry.reason, entry.by) == (off, "bought by hand", BY)
    # The switch-off the entry names is the version that stands.
    named = journal.view().persons[off]
    assert isinstance(named, StrategyOffEntry)
    assert named.off == store.head(OFF).etag
    # The record reads back as the owner's word for this entry, so the book takes the fill.
    view = Journal(store, NAME).view()
    assert unconfirmed(store.blobs.get, NAME, view.confirmations[made]) is None
    assert view.book.positions_by_strategy == {DRILL: {GLD: D(1)}}
    assert view.book.cash == D(100_000) - 45
    assert (
        f"entry {made} brings the fill at entry {seq} into {DRILL}'s book as a trade not the "
        f"broker's own, by {WHO}"
    ) in out.splitlines()
    assert (
        f"{DRILL} is off, by entry {off}, for the reason 'bought by hand'. Switch it on last "
        f"with `ithildin strategy on --account {NAME} --strategy {DRILL} --reason <why>`, once "
        "nothing else stops the account, and where it was off for another cause before this "
        "confirmation, once that cause has ended too"
    ) in out.splitlines()
    assert steps(out) == [waits(store, max(outside(store))), owes(seq)]
    assert "again after the next decision" in out.splitlines()[-1]


@pytest.mark.parametrize("first", [False, True])
def test_a_trade_of_the_brokers_own_says_the_next_decision_closes_what_is_left(first: bool) -> None:
    store, journal = world()
    if first:
        # A close a person declined with a later switch-off starts again at the next trade.
        assert confirm(store, kept(journal, fill("x::0", "x-0", 1)), source="broker")[0] == 0
        put(store, OFF, b'{"off":true,"why":"declined"}')
        journal.view()
    code, out, err = confirm(store, kept(journal), source="broker")
    assert (code, err) == (ithildin.DONE, "")
    (line,) = [one for one in out.splitlines() if one.startswith(f"{DRILL} is off, by entry")]
    assert (
        f"the next decision that runs {DRILL} closes what it still holds, even where an earlier "
        "close was declined, and each later one closes what is left"
    ) in line
    assert f"Leave {DRILL} off until it holds nothing" in line
    assert "Close nothing by hand at the broker's console" in line
    assert "strategy on" not in line
    assert Journal(store, NAME).view().closing(DRILL) == max(outside(store))


def test_the_strategy_is_off_before_the_record_and_the_record_before_the_entry() -> None:
    """A crash between two leaves a strategy that is off, and no entry without its record."""

    class Ordered(Memory):
        made: list[str] = []

        def create(self, key: str, data: bytes, sha256: str) -> str:
            self.made.append(key)
            return super().create(key, data, sha256)

    store, journal = world(store=Ordered())
    seq = kept(journal)
    store.made.clear()  # type: ignore[attr-defined]
    assert confirm(store, seq)[0] == ithildin.DONE
    folders = [key.split("/")[-2] for key in store.made]  # type: ignore[attr-defined]
    assert folders == [DRILL, NAME, "releases", NAME]


def test_every_fill_of_a_list_enters_by_one_entry_whatever_order_it_names_them_in() -> None:
    store, journal = world()
    first = kept(journal)
    second = kept(journal, fill("x::2", "x-1", 2, "46", GLD))
    code, _, err = confirm(store, second, first, source="broker")
    assert code == ithildin.DONE, err
    ((_, entry),) = outside(store).items()
    assert (entry.entries, entry.source) == ((first, second), "broker")
    assert Journal(store, NAME).view().book.positions_by_strategy == {DRILL: {GLD: D(3)}}


def test_a_switch_off_that_stands_and_is_journaled_is_named_and_none_is_added() -> None:
    store, journal = world()
    seq = kept(journal)
    command = ("strategy", "off", "--account", NAME, "--strategy", DRILL)
    assert run(store, *command, "--reason", "looked at first")[0] == ithildin.DONE
    before, (off,) = store.blobs[OFF], offs(store)
    assert confirm(store, seq)[0] == ithildin.DONE
    ((_, entry),) = outside(store).items()
    assert entry.off == off and offs(store) == [off] and store.blobs[OFF] == before


@pytest.mark.parametrize("named", ["by none", "by one ended", "at another time", "of another"])
def test_a_switch_off_no_standing_entry_names_is_replaced_by_a_new_one(named: str) -> None:
    store, journal = world()
    seq = kept(journal)
    put(store, OFF, b'{"reason":"a run that died"}')
    stands = store.head(OFF)
    if named == "at another time":
        # The same bytes were stored before, since a tag is only a hash of them.
        before = stands.stored_at - timedelta(days=1)
        add(journal, StrategyOffEntry(DRILL, stands.etag, before, "first", BY))
    elif named == "of another":
        add(journal, StrategyOffEntry(CHAN, stands.etag, stands.stored_at, "first", BY))
    elif named == "by one ended":
        # Its delete never landed, so the blob still stands under an entry a switch-on ended.
        version = (DRILL, stands.etag, stands.stored_at)
        add(journal, StrategyOffEntry(*version, "first", BY))
        add(journal, StrategyOnEntry(*version, "mended", BY))
    code, _, err = confirm(store, seq)
    assert code == ithildin.DONE, err
    assert store.head(OFF).etag != stands.etag
    ((_, entry),) = outside(store).items()
    assert entry.off == offs(store)[-1]
    switched = Journal(store, NAME).view().persons[entry.off]
    assert isinstance(switched, StrategyOffEntry) and switched.off == store.head(OFF).etag


# A second run


def test_a_second_run_writes_nothing_and_names_the_entry_its_strategy_and_its_source() -> None:
    store, journal = world()
    seq = kept(journal)
    assert confirm(store, seq)[0] == ithildin.DONE
    (made,) = outside(store)
    before = dict(store.blobs)
    # It asks no release check, since it writes nothing.
    hub = Hub(merged=False)
    code, out, err = confirm(store, seq, reason="again", hub=hub)
    assert (code, err, hub.asked) == (ithildin.DONE, "", [])
    assert store.blobs == before
    assert out.startswith(
        f"nothing to do: entry {made} brought the fill at entry {seq} into {DRILL}'s book as a "
        f"trade not the broker's own, by {WHO}\n"
    )


def test_a_second_run_checks_the_source_of_every_entry_that_brought_a_fill_in() -> None:
    store, journal = world()
    first, second = kept(journal), kept(journal, fill("x::2", "x-2", 1, "45", GLD))
    assert confirm(store, first)[0] == ithildin.DONE
    code, out, _ = confirm(store, second, source="broker")
    assert code == ithildin.DONE and f"into {DRILL}'s book as the broker's own trade, by" in out
    refused(store, f"entry {max(outside(store))} does not say", first, second)


def test_a_second_run_for_one_fill_names_every_fill_its_entry_brought_in() -> None:
    store, journal = world()
    first, second = kept(journal), kept(journal, fill("x::2", "x-2", 1, "45", GLD))
    assert confirm(store, first, second)[0] == ithildin.DONE
    (made,) = outside(store)
    said = f"nothing to do: entry {made} brought the fills at entries {first}, {second} into"
    assert said in confirm(store, second)[1]


def test_a_confirmation_the_journal_refuses_is_said_with_what_the_run_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, journal = world()
    seq = kept(journal)
    real = Journal.record

    def refuses(self: Journal, view, entry, now):
        if isinstance(entry, OutsideFillEntry):
            raise Halt("a rule of the fold")
        return real(self, view, entry, now)

    monkeypatch.setattr(Journal, "record", refuses)
    code, _, err = confirm(store, seq)
    assert code == ithildin.REFUSED and not outside(store)
    said = "the journal refuses the confirmation: a rule of the fold. This run moved no book. It "
    assert said in err


def test_a_second_run_after_a_switch_on_leaves_the_strategy_on() -> None:
    store, journal = world()
    seq = kept(journal)
    assert confirm(store, seq)[0] == ithildin.DONE
    command = ("strategy", "on", "--account", NAME, "--strategy", DRILL)
    assert run(store, *command, "--reason", "done")[0] == ithildin.DONE
    code, out, _ = confirm(store, seq)
    assert code == ithildin.DONE and OFF not in store.blobs
    (made,) = outside(store)
    said = f"{DRILL} is not off: the switch-off entry {made} names no longer stands"
    # The trade is not the broker's own, so the line says nothing of a close.
    assert said in out.splitlines()


@pytest.mark.parametrize(
    "asked", [{"source": "broker"}, {"strategy": CHAN}], ids=["source", "strategy"]
)
def test_a_second_run_that_asks_for_another_book_or_source_is_refused(
    asked: dict[str, str],
) -> None:
    store, journal = world()
    seq = kept(journal)
    assert confirm(store, seq)[0] == ithildin.DONE
    (made,) = outside(store)
    err = refused(store, f"which entry {made} does not say", seq, **asked)
    assert "A confirmed fill cannot be moved" in err and "This run wrote nothing" in err


def test_a_list_that_mixes_fills_already_in_with_new_ones_is_refused_naming_those_in() -> None:
    store, journal = world()
    first, second = kept(journal), kept(journal, fill("x::2", "x-2", 1, "46", GLD))
    assert confirm(store, first)[0] == ithildin.DONE
    (made,) = outside(store)
    said = f"the fill at entry {first} already entered a book, by entry {made}"
    assert "This run wrote nothing" in refused(store, said, first, second)


# What it refuses, before it writes anything


@pytest.mark.parametrize(
    ("made", "said"),
    [
        (replace(BOUGHT, qty=D(0)), "is for zero shares"),
        (replace(BOUGHT, price=D(0)), "not above zero"),
        (replace(BOUGHT, correction_id="c-1"), "carries a correction's id"),
    ],
    ids=["no shares", "no price", "a correction"],
)
def test_a_fill_a_fill_entrys_bounds_refuse_is_refused(made, said: str) -> None:
    store, journal = world()
    refused(store, said, kept(journal, made))


@pytest.mark.parametrize("by", ["the broker's id", "the client order id"])
def test_a_fill_of_an_order_another_strategy_sent_is_refused(by: str) -> None:
    """The journal says whose it is, even where that strategy holds nothing any more."""
    order = planned(1, 4, GLD, CHAN)
    store, journal = world(order)
    named = by == "the broker's id"
    for made in route("Cancelled" if named else "Rejected", order):
        add(journal, made)
    assert Journal(store, NAME).view().holders(GLD) == ()
    late = fill("x::1", "b1" if named else "x-1", 1, "45", GLD)
    seq = kept(journal, late if named else replace(late, client_order_id=order.client_order_id))
    said = f"a fill of the order {order.client_order_id}, which {CHAN} sent, so it is not {DRILL}'s"
    refused(store, said, seq)


def test_a_late_fill_of_the_strategys_own_ended_order_is_taken() -> None:
    store, journal = world(ONE)
    for made in route("Cancelled", ONE):
        add(journal, made)
    seq = kept(journal, fill("x::1", "b1", 1, "45", GLD))
    code, _, err = confirm(store, seq)
    assert code == ithildin.DONE, err


def test_a_fill_whose_order_the_journal_holds_open_is_refused() -> None:
    store, journal = world(ONE)
    for made in route("Acknowledged", ONE):
        add(journal, made)
    seq = kept(journal, fill("x::1", "b1", 1, "45", GLD))
    refused(store, f"a fill of the order {ONE.client_order_id}, which has not ended", seq)


def test_a_fill_id_two_entries_carry_is_refused_wherever_it_stands_in_the_list() -> None:
    store, journal = world()
    alone = kept(journal, fill("x::0", "x-0", 1, "44", GLD))
    first, second = kept(journal), kept(journal, replace(BOUGHT, price=D(46)))
    said = f"entry {first} and entry {second} carry one fill id with different content"
    refused(store, said, alone, first)


@pytest.mark.parametrize("asked", ["first", "second", "both"])
def test_two_entries_that_carry_one_fill_id_with_other_content_are_each_refused(asked: str) -> None:
    store, journal = world()
    first, second = kept(journal), kept(journal, replace(BOUGHT, price=D(46)))
    entries = {"first": (first,), "second": (second,), "both": (first, second)}[asked]
    one, other = (second, first) if asked == "second" else (first, second)
    said = f"entry {one} and entry {other} carry one fill id with different content"
    refused(store, said, *entries)


def test_a_fill_in_an_instrument_the_strategy_does_not_trade_is_refused() -> None:
    store, journal = world()
    seq = kept(journal, replace(BOUGHT, instrument=OTHER))
    refused(store, f"a fill in {OTHER}, which {DRILL} does not trade", seq)


def _holding(journal: Journal, strategy: str, qty: int = 4) -> None:
    """`strategy` bought `qty` GLD under an order that filled."""
    order = planned(1, qty, GLD, strategy)
    for made in route("Acknowledged", order):
        add(journal, made)
    add(journal, filled(fill("f1", "b1", qty, "50", GLD)))


def test_a_fill_in_an_instrument_another_strategy_holds_is_refused() -> None:
    store, journal = world(planned(1, 4, GLD, CHAN))
    _holding(journal, CHAN)
    seq = kept(journal, replace(BOUGHT, at=AT + timedelta(hours=20)))
    refused(store, f"a fill in GLD, which {CHAN} holds, so {DRILL}'s book may not be", seq)
    # One in the instrument it does not hold is taken.
    other = kept(journal, fill("x::2", "x-2", 1, "70", USO))
    assert confirm(store, other)[0] == ithildin.DONE


def test_each_fill_of_a_list_is_checked_and_not_the_first_alone() -> None:
    store, journal = world()
    first = kept(journal)
    second = kept(journal, fill("x::2", "x-2", 1, "45", OTHER))
    said = f"entry {second} is a fill in {OTHER}, which {DRILL} does not trade"
    refused(store, said, first, second)


def test_an_sts_that_does_not_answer_stops_the_run_before_it_writes() -> None:
    store, journal = world()
    seq = kept(journal)

    def silent() -> str:
        raise OSError("no answer")

    refused(store, "no answer", seq, code=ithildin.UNREACHABLE, caller=silent)


def _sent(journal: Journal, state: str, strategy: str = CHAN) -> str:
    """An order for 4 GLD at the closing auction, brought to `state` with no broker's id."""
    order = closing(strategy)
    for made in route(state, order):
        add(journal, made)
    return order.client_order_id


def closing(strategy: str, place: int = 1):
    return replace(
        planned(place, 4, GLD, strategy),
        type=OrderType.MARKET_ON_CLOSE,
        time_in_force=TimeInForce.CLS,
    )


@pytest.mark.parametrize("state", ["Lost", "Rejected", "Abandoned late", "Filled"])
def test_a_fill_no_record_ties_to_an_order_is_refused_beside_another_strategys(state: str) -> None:
    """Whatever became of the other order, nothing says the fill is not one of its own."""
    order = closing(CHAN)
    store, journal = world(order)
    for made in route(state, order):
        add(journal, made)
    seq = kept(journal)
    said = f"entry {seq} may be a fill of the order {order.client_order_id}, which {CHAN} sent in"
    refused(store, f"{said} GLD on 2026-10-01, since no record says", seq)


@pytest.mark.parametrize(
    ("state", "taken"),
    [
        ("Acknowledged", False),
        ("PartlyFilled", False),
        ("CancelSent", False),
        ("Lost", False),
        ("Cancelled", True),
    ],
)
def test_another_strategys_earlier_order_holds_a_fill_back_until_it_ends(
    state: str, taken: bool
) -> None:
    """The states an order can stand in while execution keeps a fill as unmatched.

    A broker may hold an order for the day for the next open, so one given up as
    lost may still have made the fill.
    """
    store, journal = world(order := planned(1, 4, GLD, CHAN))
    for made in route(state, order, broker="b9"):
        add(journal, made)
    seq = kept(journal, replace(BOUGHT, at=AT + timedelta(hours=20)))
    if taken:
        assert confirm(store, seq)[0] == ithildin.DONE
    else:
        refused(store, f"entry {seq} may be a fill of the order {order.client_order_id}", seq)


def test_an_order_in_another_instrument_does_not_hide_one_in_the_fills() -> None:
    first, second = planned(1, 4, USO, CHAN), closing(CHAN, 2)
    store, journal = world(first, second)
    for made in (*route("Rejected", first), *route("Rejected", second)):
        add(journal, made)
    refused(store, f"may be a fill of the order {second.client_order_id}", kept(journal))


def test_the_strategys_own_order_does_not_hide_another_senders() -> None:
    mine, other = closing(DRILL), closing(CHAN, 2)
    store, journal = world(mine, other)
    for made in (*route("Rejected", mine), *route("Rejected", other)):
        add(journal, made)
    refused(store, f"may be a fill of the order {other.client_order_id}", kept(journal))


@pytest.mark.parametrize("name", [None, "by-hand"])
def test_a_stored_read_that_names_no_sender_settles_nothing(name: str | None) -> None:
    store, journal = world(closing(CHAN))
    order = _sent(journal, "Lost")
    passed(store, journal, name)
    refused(store, f"may be a fill of the order {order}", kept(journal))


def test_every_fill_of_a_list_is_checked_against_another_strategys_order() -> None:
    store, journal = world(closing(CHAN))
    _sent(journal, "Lost")
    apart = kept(journal, fill("x::2", "x-2", 1, "70", USO))
    seq = kept(journal)
    refused(store, f"entry {seq} may be a fill of the order", apart, seq)


@pytest.mark.parametrize(
    "changes", [{"qty": D(-1)}, {"qty": D(5)}, {"at": AT - timedelta(hours=3)}]
)
def test_what_another_strategys_order_asked_for_settles_nothing(changes: dict) -> None:
    """The other side, more shares and an earlier hour are still a fill nobody can place."""
    store, journal = world(closing(CHAN))
    _sent(journal, "Lost")
    refused(store, "may be a fill of the order", kept(journal, replace(BOUGHT, **changes)))


def test_a_fill_that_may_be_of_a_suites_order_names_the_suite() -> None:
    store, journal = world()
    at = AT + timedelta(seconds=4)
    order = replace(
        planned(1, 2, GLD, SUITE, at=at),
        type=OrderType.MARKET_ON_CLOSE,
        time_in_force=TimeInForce.CLS,
    )
    suite = add(journal, SuiteEntry("paper", "2026-10-01", at, 3, (order,), DRILL))
    for made in route("Lost", order, decided=suite):
        add(journal, made)
    said = f"may be a fill of the order {order.client_order_id}, which a contract-suite run sent in"
    refused(store, said, kept(journal, replace(BOUGHT, at=at)))


def test_an_order_a_clear_released_still_says_whose_its_fill_is() -> None:
    order = closing(CHAN)
    store, journal = world()
    listed = foreign("x-1", 4, client_order_id=order.client_order_id)
    number = add(journal, unmatched_order(listed))
    add(journal, ClearEntry(str(number), None, "no longer open", BY))
    said = f"a fill of the order {order.client_order_id}, which {CHAN} sent, so"
    refused(store, said, kept(journal))


@pytest.mark.parametrize("own", [True, False], ids=["with its own id", "with none"])
def test_every_id_the_journal_holds_for_an_order_has_to_be_the_strategys(own: bool) -> None:
    """A fill that carries the strategy's id is refused too, where another says otherwise."""
    store, journal = world()
    mine, others = (closing(name).client_order_id for name in (DRILL, CHAN))
    kept(journal, replace(BOUGHT, fill_id="x::9", client_order_id=others))
    seq = kept(journal, replace(BOUGHT, client_order_id=mine if own else None))
    refused(store, f"a fill of the order {others}, which {CHAN} sent, so", seq)


def passed(store: Memory, journal: Journal, name: str | None, attempt: int = 1) -> None:
    """The kill switch's pass cancelled the row `x-1`, listed under `name`, its entry silent."""
    rows = (foreign("x-7", 4, client_order_id=closing(CHAN).client_order_id),)
    listed = OrdersRead(
        (*rows, foreign("x-1", 4, client_order_id=name)), (ReceivedPage(b"[]", AT),), True
    )
    top = header("execution/switch", AT, {})
    data = encode_output(OrdersRead, OutputFile(top, (listed,), False))
    ref = BlobRef(f"runs/switch-read{'-2' * (attempt - 1)}.json", sha256_of(data))
    store.create(ref.key, data, ref.sha256)
    seq = add(journal, ReadEntry("execution/switch", AT, ref, AT))
    add(journal, RowCancelEntry("x-1", None, seq, attempt, seq))


@pytest.mark.parametrize("state", ["Rejected", "Abandoned late"])
def test_a_fill_of_an_order_the_switch_cancelled_after_it_ended_is_its_senders(state: str) -> None:
    order = closing(CHAN)
    store, journal = world(order)
    _sent(journal, state)
    passed(store, journal, order.client_order_id)
    said = f"a fill of the order {order.client_order_id}, which {CHAN} sent, so it is not {DRILL}'s"
    refused(store, said, kept(journal))


@pytest.mark.parametrize(
    ("name", "taken"),
    [
        (None, True),
        ("by-hand", True),
        (closing(gates.CHAN, 9).client_order_id, True),
        (closing(DRILL, 9).client_order_id, False),
    ],
    ids=["by hand", "a person's id", "its own", "another's"],
)
def test_the_read_the_real_kill_switch_stores_says_whose_the_fill_is(
    name: str | None, taken: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass itself stores the read here, so the command reads the format it writes."""
    # The world's strategy has no tracked file, so it gets one that trades what the world does.
    (tmp_path / f"{gates.CHAN}.toml").write_text('instruments = ["GLD", "USO"]\n')
    monkeypatch.setattr(running, "StrategySource", partial(StrategySource, folder=tmp_path))
    # So the release has no such file to compare either.
    monkeypatch.setattr(running, "same_table", lambda tools, strategy=None: None)
    made = resting()
    (order,) = planted(made, ForeignOrder(USO, D(3), name))
    pull(made)
    switch(made)(lambda: None)
    assert [(row.broker_order_id, row.client_order_id) for row in rows_of(made)] == [(order, None)]
    journal, at = Journal(made.store, SIM_ACCOUNT), made.clock.at
    bought = fill("x::1", order, 1, "20", USO, at=at)
    seq = add(journal, unmatched_fill(bought, max(made.view().reads)))
    released(made.store)
    place = Account(SIM_ACCOUNT, "paper", Mode.PAPER, "paper", "us-east-1", "b", (gates.CHAN,))
    given = Tools(made.store, lambda: BY, Hub(), lambda: made.clock.at, writer="d" * 32)

    def confirmed() -> None:
        fills.fill_confirm(given, place, (seq,), gates.CHAN, "other", "by hand", lambda _: None)

    if taken:
        confirmed()
        assert list(made.view().brought_in) == [seq]
        return
    with pytest.raises(fills.Refused, match=f"a fill of the order {name}, which {DRILL} sent"):
        confirmed()
    assert not made.view().outside_fills


def test_a_fill_of_a_suites_order_the_switch_cancelled_names_the_suite() -> None:
    store, journal = world()
    passed(store, journal, closing(SUITE).client_order_id)
    refused(
        store, "a fill of a contract-suite order, whose shares are no strategy's", kept(journal)
    )


@pytest.mark.parametrize("name", [None, "by-hand", closing(DRILL).client_order_id])
def test_a_fill_of_an_order_the_switch_cancelled_that_no_other_sent_is_taken(name: str) -> None:
    store, journal = world()
    passed(store, journal, name)
    code, _, err = confirm(store, kept(journal))
    assert code == ithildin.DONE, err


def test_what_the_journal_alone_refuses_is_said_before_a_stored_read_is_asked_for() -> None:
    store, journal = world()
    passed(store, journal, None)
    del store.blobs["runs/switch-read.json"]
    refused(store, "is for zero shares", kept(journal, replace(BOUGHT, qty=D(0))))


def test_every_fill_of_a_list_is_checked_against_a_stored_read() -> None:
    store, journal = world()
    passed(store, journal, closing(CHAN).client_order_id)
    apart = kept(journal, fill("x::2", "x-2", 1, "70", USO))
    seq = kept(journal)
    refused(store, f"entry {seq}, a fill of the order", apart, seq)


@pytest.mark.parametrize("names", [(None, CHAN), (CHAN, None)], ids=["second", "first"])
def test_each_read_behind_a_row_the_switch_cancelled_twice_is_asked(
    names: tuple[str | None, str | None],
) -> None:
    store, journal = world()
    for attempt, name in enumerate(names, 1):
        if attempt == 2:
            last = journal.view().through.seq
            add(journal, RowCancelAnswerEntry(last, "settled", "done", b"{}", False, AT))
        listed = None if name is None else closing(name).client_order_id
        passed(store, journal, listed, attempt)
    refused(store, f"which {CHAN} sent, so it is not {DRILL}'s", kept(journal))


def test_a_stored_read_that_names_the_strategy_settles_a_lost_order_beside_it() -> None:
    store, journal = world(closing(CHAN))
    _sent(journal, "Lost")
    passed(store, journal, closing(DRILL).client_order_id)
    code, _, err = confirm(store, kept(journal))
    assert code == ithildin.DONE, err


def test_a_fill_already_brought_in_settles_a_lost_order_beside_the_next() -> None:
    """Two fills of one order placed by hand under the strategy's own id, the second naming none."""
    store, journal = world(closing(CHAN))
    _sent(journal, "Lost")
    first = kept(journal, replace(BOUGHT, client_order_id=closing(DRILL).client_order_id))
    code, _, err = confirm(store, first)
    assert code == ithildin.DONE, err
    later = Journal(store, NAME, WRITER)
    code, _, err = confirm(store, kept(later, replace(BOUGHT, fill_id="x::9")))
    assert code == ithildin.DONE, err


def test_a_stored_read_that_names_an_order_still_working_is_refused() -> None:
    order = closing(DRILL)
    store, journal = world(order)
    for made in route("Acknowledged", order, broker="b9"):
        add(journal, made)
    passed(store, journal, order.client_order_id)
    refused(
        store, f"a fill of the order {order.client_order_id}, which has not ended", kept(journal)
    )


def test_a_fill_in_dispute_says_whose_its_order_is() -> None:
    """The broker repeats a booked fill under another order, then sends that order's next fill."""
    order = planned(1, 4, USO, CHAN)
    store, journal = world(order)
    for made in route("Filled", order, broker="b9"):
        add(journal, made)
    first = next(iter(journal.view().fills.values()))
    moved = replace(first, broker_order_id="x-1", client_order_id=order.client_order_id)
    add(journal, disputed(moved))
    said = f"a fill of the order {order.client_order_id}, which {CHAN} sent, so it is not {DRILL}'s"
    refused(store, said, kept(journal))


@pytest.mark.parametrize("fault", ["gone", "other bytes", "no read", "not listed", "no answer"])
def test_a_fill_whose_order_the_stored_read_cannot_say_is_refused(fault: str) -> None:
    store, journal = world()
    passed(store, journal, None)
    key, other = "runs/switch-read.json", b"{}"
    if fault == "gone":
        del store.blobs[key]
    elif fault == "other bytes":
        store.blobs[key] = store.blobs[key].replace(b"x-7", b"x-8")
    elif fault == "no read":
        store.create("runs/not-a-read.json", other, sha256_of(other))
        ref = BlobRef("runs/not-a-read.json", sha256_of(other))
        seq = add(journal, ReadEntry("execution/switch", AT, ref, AT))
        add(journal, RowCancelEntry("x-2", None, seq, 1, seq))
    elif fault == "not listed":
        listing = max(journal.view().reads)
        add(journal, RowCancelEntry("x-2", None, listing, 1, listing))
    apart = fault in ("no read", "not listed")
    seq = kept(journal, replace(BOUGHT, broker_order_id="x-2") if apart else BOUGHT)
    if fault == "no answer":
        real = store.get

        def get(at: str) -> bytes:
            if at == key:
                raise StoreUnavailable(at, "no answer")
            return real(at)

        store.get = get
    code, _, err = confirm(store, seq)
    assert code == (ithildin.UNREACHABLE if fault == "no answer" else ithildin.REFUSED), err
    assert ("once the store answers" in err) is (fault == "no answer")
    assert "could not be read" in err and "This run wrote nothing" in err
    assert not outside(store) and not offs(store)


def test_the_read_behind_another_orders_cancel_does_not_hold_a_fill_back() -> None:
    store, journal = world()
    passed(store, journal, None)
    del store.blobs["runs/switch-read.json"]
    code, _, err = confirm(store, kept(journal, replace(BOUGHT, broker_order_id="x-2")))
    assert code == ithildin.DONE, err


@pytest.mark.parametrize("state", ["Lost", "Rejected", "Abandoned late"])
@pytest.mark.parametrize("day", [0, 1], ids=["the same day", "the next day"])
@pytest.mark.parametrize("journaled", [True, False], ids=["journaled", "not journaled"])
def test_a_fill_of_an_order_the_broker_listed_under_another_strategys_id_is_refused(
    state: str, day: int, journaled: bool
) -> None:
    """The fill names no client order id, and the entry that keeps the broker's order does."""
    order = closing(CHAN)
    store, journal = world(*[order] * journaled)
    if journaled:
        _sent(journal, state)
    late = AT + timedelta(days=day)
    listed = foreign("x-1", 4, client_order_id=order.client_order_id)
    add(journal, unmatched_order(listed))
    seq = kept(journal, replace(BOUGHT, at=late))
    refused(store, f"a fill of the order {order.client_order_id}, which {CHAN} sent, so", seq)


def test_a_fill_of_a_row_cancelled_under_another_strategys_id_is_refused() -> None:
    """The broker's lookup then acknowledged the order under another id than the row's."""
    order = closing(CHAN)
    store, journal = world(order)
    name = order.client_order_id
    cancelled = RowCancelEntry("x-1", name, 2, 1, 2)
    for made in (*route("InDoubt", order), cancelled, ack(name, "b9"), expired(name, 0)):
        add(journal, made)
    seq = kept(journal, replace(BOUGHT, at=AT + timedelta(days=1)))
    refused(store, f"a fill of the order {name}, which {CHAN} sent, so", seq)
    # It says nothing of another row's order.
    other = kept(journal, fill("x::9", "x-9", 1, "45", GLD, at=AT + timedelta(days=1)))
    assert confirm(store, other)[0] == ithildin.DONE


def test_a_fill_of_the_strategys_own_order_the_broker_listed_is_taken() -> None:
    """Another strategy's `Lost` order the same day says nothing of a fill that names its own."""
    mine, lost = closing(DRILL), closing(CHAN, 2)
    store, journal = world(mine, lost)
    for made in route("Lost", lost):
        add(journal, made)
    add(journal, unmatched_order(foreign("x-2", 4, client_order_id=lost.client_order_id)))
    add(journal, unmatched_order(foreign("x-1", 4, client_order_id=mine.client_order_id)))
    seq = kept(journal)
    code, _, err = confirm(store, seq)
    assert code == ithildin.DONE, err


def test_an_order_that_never_left_the_platform_holds_no_fill_back() -> None:
    store, journal = world(closing(CHAN))
    code, _, err = confirm(store, kept(journal))
    assert code == ithildin.DONE, err


@pytest.mark.parametrize(
    ("sender", "changes"),
    [
        (DRILL, {}),
        (CHAN, {"instrument": USO}),
        (CHAN, {"at": AT + timedelta(hours=20)}),
    ],
    ids=["its own", "other instrument", "other day"],
)
def test_a_fill_no_other_strategys_order_can_have_made_is_taken(sender: str, changes: dict) -> None:
    store, journal = world(closing(sender))
    _sent(journal, "Lost", sender)
    seq = kept(journal, replace(BOUGHT, **changes))
    code, _, err = confirm(store, seq)
    assert code == ithildin.DONE, err


def test_a_fill_of_an_order_a_brokers_id_names_is_no_other_orders() -> None:
    """Another strategy's lost order says nothing of a fill whose own order the journal knows."""
    lost, mine = closing(CHAN), planned(2, 4, GLD, DRILL)
    store, journal = world(lost, mine)
    for made in (*route("Lost", lost), *route("Expired unfilled", mine)):
        add(journal, made)
    seq = kept(journal, fill("x::1", "b1", 1, "45", GLD))
    code, _, err = confirm(store, seq)
    assert code == ithildin.DONE, err


def test_a_fill_in_an_instrument_the_strategy_itself_holds_is_taken() -> None:
    store, journal = world(ONE)
    _holding(journal, DRILL)
    seq = kept(journal, fill("x::1", "x-1", -4, "45", GLD))
    assert confirm(store, seq, source="broker")[0] == ithildin.DONE
    assert Journal(store, NAME).view().book.positions_by_strategy == {}


def test_a_fill_in_an_instrument_a_contract_suite_run_holds_is_refused() -> None:
    store, journal = world()
    at = AT + timedelta(seconds=4)
    order = planned(1, 2, GLD, SUITE, at=at)
    suite = add(journal, SuiteEntry("paper", "2026-10-01", at, 3, (order,), DRILL))
    for made in route("Filled", order, decided=suite, broker="b9"):
        add(journal, made)
    seq = kept(journal, replace(BOUGHT, at=AT + timedelta(hours=20)))
    refused(store, "a fill in GLD, which a contract-suite run holds", seq)


def test_an_entry_that_keeps_no_unmatched_fill_is_refused() -> None:
    store, journal = world()
    record = add(journal, unmatched_record(broker_record("r1", "5000")))
    for seq in (record, 2, 99):
        refused(store, f"brings in entry {seq}, which keeps no unmatched fill", seq)


def test_a_strategy_the_account_does_not_run_is_refused() -> None:
    store, journal = world()
    refused(store, f"nothing {NAME} runs is named '{CHAN}'", kept(journal), strategy=CHAN)


def test_a_release_that_does_not_read_the_kind_is_refused_before_the_strategy_is_off() -> None:
    store, journal = world()
    seq = kept(journal)
    said = "pull request #876, which first reads outside_fill, has not merged"

    class Unread(Hub):
        def merge_commit(self, pull_request: int) -> str | None:
            return None if pull_request == 876 else super().merge_commit(pull_request)

    refused(store, said, seq, hub=Unread())


def test_a_reason_past_the_entrys_bound_is_refused_before_the_strategy_is_off() -> None:
    store, journal = world()
    refused(store, "more than 1000", kept(journal), reason="x" * 1_001)


def test_a_list_whose_record_no_reader_would_take_is_refused() -> None:
    """The record holds each number, and a reader refuses one past 4,096 bytes, so the book would
    halt for good on an entry it confirms."""
    store, journal = world()
    seqs = [kept(journal, fill(f"x::{n}", "x-1", 1, "45", GLD)) for n in range(1_100)]
    said = "no reader would take the record this run would store"
    assert "Name fewer entries" in refused(store, said, *seqs)


@pytest.mark.parametrize("given", ["", "x", "0", "4,4", "4,,5", "-1"])
def test_a_list_that_is_no_list_of_entries_is_wrong_usage(given: str) -> None:
    store, _ = world()
    before = dict(store.blobs)
    code, _, err = run(
        store,
        *("fill", "confirm", "--account", NAME, f"--entries={given}", "--strategy", DRILL),
        *("--source", "other", "--reason", "r"),
    )
    assert code == ithildin.USAGE and err and store.blobs == before


@pytest.mark.parametrize("left", ["--source", "--reason", "--strategy", "--entries"])
def test_each_argument_is_needed_and_a_source_is_one_of_two(left: str) -> None:
    store, journal = world()
    given = {"--entries": str(kept(journal)), "--strategy": DRILL, "--source": "other"}
    given["--reason"] = "r"
    del given[left]
    before = dict(store.blobs)
    argv = [word for pair in given.items() for word in pair]
    assert run(store, "fill", "confirm", "--account", NAME, *argv)[0] == ithildin.USAGE
    given[left] = "someone" if left == "--source" else " "
    argv = [word for pair in given.items() for word in pair]
    code = run(store, "fill", "confirm", "--account", NAME, *argv)[0]
    assert code == (ithildin.REFUSED if left == "--strategy" else ithildin.USAGE)
    assert store.blobs == before


# A rerun after a run that died, or whose store did not answer


class Dies(Memory):
    """A store whose `create` of a key holding `named` answers `answer`, once it is armed."""

    named, answer, lands = "", "", False

    def create(self, key: str, data: bytes, sha256: str) -> str:
        if self.named and self.named in key and (not self.lands or key not in self.blobs):
            if self.lands:
                super().create(key, data, sha256)
            self.named, answer = "", self.answer
            raise StoreUnavailable(key, answer)
        return super().create(key, data, sha256)


@pytest.mark.parametrize("lands", [False, True], ids=["lost", "landed"])
@pytest.mark.parametrize("at", ["releases/", "journal/"])
def test_a_rerun_after_a_store_that_did_not_answer_finishes_the_rest(at: str, lands: bool) -> None:
    dies = Dies()
    store, journal = world(store=dies)
    seq = kept(journal)
    # The switch-off is journaled already, so the next entry the run writes is its own.
    command = ("strategy", "off", "--account", NAME, "--strategy", DRILL)
    assert run(store, *command, "--reason", "r")[0] == ithildin.DONE
    dies.named, dies.answer, dies.lands = at, "no answer", lands
    code, _, err = confirm(store, seq)
    assert code == ithildin.UNREACHABLE and "may not have been" in err, err
    assert "switched off" not in err
    code, out, err = confirm(store, seq)
    assert code == ithildin.DONE, err
    assert len(outside(store)) == 1 and len(offs(store)) == 1
    assert (f"nothing to do: entry {seq + 2}" in out) is (at == "journal/" and lands)
    assert Journal(store, NAME).view().book.positions_by_strategy == {DRILL: {GLD: D(1)}}


@pytest.mark.parametrize("at", ["releases/", "journal/"])
def test_a_store_that_refuses_the_login_says_so_and_leaves_the_strategy_off(at: str) -> None:
    """Only the owner's role can store the record, so a login of any other role stops there."""
    dies = Dies()
    store, journal = world(store=dies)
    seq = kept(journal)
    command = ("strategy", "off", "--account", NAME, "--strategy", DRILL)
    assert run(store, *command, "--reason", "r")[0] == ithildin.DONE
    dies.named, dies.answer = at, "403 AccessDenied"
    code, _, err = confirm(store, seq)
    assert code == ithildin.REFUSED and "the store refused this login (403 AccessDenied)" in err
    assert ("was not stored" if at == "releases/" else "was not journaled") in err
    assert OFF in store.blobs and not outside(store)
    after = "The strategy stays off, and the confirmation was not journaled"
    assert (after in err) is (at == "releases/")


def test_a_store_that_does_not_answer_the_entry_says_the_strategy_was_switched_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, journal = world()
    seq = kept(journal)
    real = Journal.record

    def silent(self: Journal, view, entry, now):
        if isinstance(entry, OutsideFillEntry):
            raise StoreUnavailable("k", "no answer")
        return real(self, view, entry, now)

    monkeypatch.setattr(Journal, "record", silent)
    code, _, err = confirm(store, seq)
    assert code == ithildin.UNREACHABLE and "may not have been journaled, after its record" in err
    assert f"was stored and {DRILL} was switched off" in err


def test_a_fill_of_the_same_trade_a_clear_released_is_still_listed() -> None:
    """The clear moved no book, so the decision the list waits for would halt on that fill."""
    store, journal = world()
    first, second = kept(journal), kept(journal, fill("x::2", "x-1", 1, "45", GLD))
    apart = kept(journal, fill("x::3", "x-3", 1, "45", GLD))
    none = kept(journal, fill("x::4", "x-1", 0, "45", GLD))
    for cleared in (second, apart, none):
        add(journal, ClearEntry(str(cleared), None, "looked at", BY))
    halt(store, BOOK_DIFFERS)
    listed = steps(confirm(store, first)[1])
    assert listed[0].startswith(
        f"the fill at entry {second} of the same trade, which a clear released and no book "
        "holds. Where the broker's position counts it, bring it into a book with "
        f"`ithildin fill confirm --account {NAME} --entries {second} "
    )
    # One of another trade may be settled for good, so nobody is sent back to it.
    assert not any(f"fill at entry {n}" in step for step in listed for n in (apart, none))
    assert confirm(store, second)[0] == ithildin.DONE
    assert not any("which a clear released" in step for step in steps(confirm(store, first)[1]))


@pytest.mark.parametrize(
    ("raised", "code"),
    [(Halt("a gap"), ithildin.REFUSED), (StoreUnavailable("k", "slow"), ithildin.UNREACHABLE)],
)
def test_a_time_the_list_cannot_read_says_the_entry_is_journaled(
    raised: Exception, code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, journal = world()
    seq = kept(journal)

    def cannot(self: Journal, after: int = 0):
        raise raised

    monkeypatch.setattr(Journal, "read", cannot)
    ended, _, err = confirm(store, seq)
    (made,) = outside_numbers(store, monkeypatch)
    assert ended == code and f"entry {made} is journaled, but what still stops the account" in err


def outside_numbers(store: Memory, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    monkeypatch.undo()
    return list(outside(store))


def test_the_wait_names_the_time_of_the_confirmation_itself() -> None:
    """The entry before it is the fill's own, which the broker made two months earlier."""
    store, _ = world()
    _off_first(store)
    (wait, *_) = steps(confirm(store, kept(Journal(store, NAME)))[1])
    assert f"names a decision later than {NOW:%Y%m%dT%H%M%SZ}, when entry" in wait


def test_the_wait_counts_from_the_newest_confirmation_of_the_list() -> None:
    store, journal = world()
    first, second = kept(journal), kept(journal, fill("x::2", "x-2", 1, "45", GLD))
    assert confirm(store, first)[0] == confirm(store, second)[0] == ithildin.DONE
    assert waits(store, max(outside(store))) in steps(confirm(store, first, second)[1])


def test_a_strategy_off_for_a_reason_of_its_own_is_not_to_be_switched_on_for_this_fill() -> None:
    store, journal = world()
    seq = kept(journal)
    command = ("strategy", "off", "--account", NAME, "--strategy", DRILL)
    assert run(store, *command, "--reason", "its alpha is broken")[0] == ithildin.DONE
    out = confirm(store, seq)[1]
    assert "for the reason 'its alpha is broken'. Switch it on last" in out
    assert "where it was off for another cause before this confirmation, once that cause" in out


@pytest.mark.parametrize("at", ["journal", "off.json"])
@pytest.mark.parametrize("record", [False, True], ids=["before the record", "after the record"])
@pytest.mark.parametrize("error", ["Refused", "Unreachable"])
def test_a_read_that_ends_a_later_pass_says_what_the_run_left(
    at: str, record: bool, error: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, journal = world()
    seq = kept(journal)
    name = "_view" if at == "journal" else "_standing_off"
    real, off = getattr(fills, name), fills.strategy_off
    dead = []

    def read_once_more(*given):
        if dead:
            raise getattr(fills, error)("no answer")
        return real(*given)

    def switches(*given) -> None:
        off(*given)
        if not record:
            dead.append(1)

    def taken(self: Journal, *given):
        dead.append(1)
        raise Conflict("k", "409 ConditionalRequestConflict")

    monkeypatch.setattr(fills, name, read_once_more)
    monkeypatch.setattr(fills, "strategy_off", switches)
    if record:
        real_record = Journal.record

        def record_(self: Journal, view, entry, now):
            if isinstance(entry, OutsideFillEntry):
                return taken(self)
            return real_record(self, view, entry, now)

        monkeypatch.setattr(Journal, "record", record_)
    code, _, err = confirm(store, seq)
    assert code == getattr(ithildin, error.upper())
    assert f"no answer. This run moved no book. It switched {DRILL} off, which stays" in err
    assert ("The owner's record" in err) is record


def test_a_trade_in_two_fills_names_the_order_and_the_pulls_of_both() -> None:
    store, journal = world()
    first, second = kept(journal), kept(journal, fill("x::2", "x-2", 1, "45", GLD))
    order = add(journal, unmatched_order(foreign("x-2", 1)))
    pulled(store, "a-person", f"outside-{first}", f"outside-{second}")
    found = steps(confirm(store, first, second)[1])
    assert found[0].startswith(f"the unmatched order at entry {order} of the same trade")
    names = [f"outside-{first}", f"outside-{second}", "a-person", f"outside-{order}"]
    assert [step.split()[4].rstrip(":,") for step in found[2:]] == names


# Two people at once


class Meanwhile(Memory):
    """A store on which `act` runs once, just before the create of a key holding `named`."""

    named = ""
    act = staticmethod(lambda: None)

    def create(self, key: str, data: bytes, sha256: str) -> str:
        if self.named and self.named in key:
            self.named = ""
            self.act()
        return super().create(key, data, sha256)


def _off_first(store: Memory) -> None:
    command = ("strategy", "off", "--account", NAME, "--strategy", DRILL)
    assert run(store, *command, "--reason", "r")[0] == ithildin.DONE


def test_an_entry_whose_number_another_writer_took_is_journaled_at_the_next() -> None:
    racing = Meanwhile()
    store, journal = world(store=racing)
    seq = kept(journal)
    _off_first(store)
    racing.act = lambda: add(Journal(store, NAME), read())
    racing.named = "journal/"
    assert confirm(store, seq)[0] == ithildin.DONE
    assert list(outside(store)) == [seq + 3]


@pytest.mark.parametrize("at", ["releases/", "journal/"])
def test_a_write_that_met_another_of_its_key_is_made_again(at: str) -> None:
    """S3's 409 says nothing landed, so the write is made again rather than reported lost."""

    class Conflicts(Dies):
        def create(self, key: str, data: bytes, sha256: str) -> str:
            if self.named and self.named in key:
                self.named = ""
                raise Conflict(key, "409 ConditionalRequestConflict")
            return super().create(key, data, sha256)

    store = Conflicts()
    _, journal = world(store=store)
    seq = kept(journal)
    _off_first(store)
    store.named = at
    code, _, err = confirm(store, seq)
    assert code == ithildin.DONE, err
    ((made, _),) = outside(store).items()
    # No entry is journaled ahead of its record, so the book takes the fill.
    view = Journal(store, NAME).view()
    assert unconfirmed(store.blobs.get, NAME, view.confirmations[made]) is None
    assert view.book.positions_by_strategy == {DRILL: {GLD: D(1)}}


def test_a_switch_off_another_run_replaced_is_written_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The entry names the switch-off that stands, so one no entry names is replaced."""
    store, journal = world()
    seq = kept(journal)
    real = fills.strategy_off
    others = [b'{"reason":"the other run"}']

    def replaced(*given) -> None:
        real(*given)
        if others:
            put(store, OFF, others.pop())

    monkeypatch.setattr(fills, "strategy_off", replaced)
    code, out, err = confirm(store, seq)
    assert code == ithildin.DONE, err
    ((_, entry),) = outside(store).items()
    assert len(offs(store)) == 2 and entry.off == offs(store)[-1]
    assert f"{DRILL} is off, by entry {entry.off}, for the reason 'bought by hand'." in out


def test_a_confirmation_another_run_journaled_first_is_found_and_none_is_added() -> None:
    racing = Meanwhile()
    store, journal = world(store=racing)
    seq = kept(journal)
    _off_first(store)
    racing.act = lambda: confirm(store, seq, reason="the other person")
    racing.named = "journal/"
    code, out, _ = confirm(store, seq)
    assert code == ithildin.DONE and "nothing to do: entry" in out
    ((_, entry),) = outside(store).items()
    assert entry.reason == "the other person"


def test_another_source_journaled_first_is_refused_and_says_the_run_moved_no_book() -> None:
    racing = Meanwhile()
    store, journal = world(store=racing)
    seq = kept(journal)
    racing.act = lambda: confirm(store, seq, source="broker")
    racing.named = "releases/"
    code, _, err = confirm(store, seq)
    assert code == ithildin.REFUSED
    said = f"This run moved no book. It switched {DRILL} off, which stays. The owner's record "
    assert said in err and err.rstrip().endswith(".json stays stored")
    ((_, entry),) = outside(store).items()
    assert entry.source == "broker"


def test_a_twin_that_lands_while_it_runs_is_refused_and_the_record_it_left_is_named() -> None:
    """Every pass refuses, since the fold takes a fill whose id a second entry disputes."""
    racing = Meanwhile()
    store, journal = world(store=racing)
    seq = kept(journal)
    _off_first(store)
    racing.act = lambda: kept(Journal(store, NAME), replace(BOUGHT, price=D(46)))
    racing.named = "journal/"
    code, _, err = confirm(store, seq)
    assert code == ithildin.REFUSED and "carry one fill id with different content" in err
    (record,) = [key for key in store.blobs if f"{NAME}/releases/" in key]
    assert f"This run moved no book. The owner's record {record} stays stored" in err
    assert not outside(store)


def test_a_run_other_writers_always_beat_ends_in_a_rerun_and_says_what_it_left() -> None:
    class Busy(Memory):
        armed = False

        def create(self, key: str, data: bytes, sha256: str) -> str:
            if self.armed and "journal/" in key:
                self.armed = False
                add(Journal(self, NAME), read())
                self.armed = True
            return super().create(key, data, sha256)

    store = Busy()
    _, journal = world(store=store)
    seq = kept(journal)
    _off_first(store)
    store.armed = True
    code, _, err = confirm(store, seq)
    store.armed = False
    assert code == ithildin.UNREACHABLE and not outside(store)
    assert "because other writers came first. This run moved no book. The owner's record" in err


@pytest.mark.parametrize(
    ("answer", "code"), [("no answer", ithildin.UNREACHABLE), ("403 Denied", ithildin.REFUSED)]
)
def test_a_switch_off_that_failed_says_no_fill_was_confirmed(answer: str, code: int) -> None:
    dies = Dies()
    store, journal = world(store=dies)
    seq = kept(journal)
    dies.named, dies.answer = "journal/", answer
    ended, _, err = confirm(store, seq)
    assert ended == code and not outside(store)
    assert answer in err and f"{DRILL} is off and stays off" in err
    assert "No fill was confirmed and no book moved" in err
    assert confirm(store, seq)[0] == ithildin.DONE and len(outside(store)) == 1


@pytest.mark.parametrize("source", ["broker", "other"])
def test_a_newer_switch_off_than_the_one_the_entry_names_is_said(source: str) -> None:
    """Two confirmations at once can leave one, and a close then reads the entry as declined."""
    racing = Meanwhile()
    store, journal = world(store=racing)
    seq = kept(journal)
    _off_first(store)
    # The other run has written its switch-off and not journaled it yet.
    racing.act = lambda: put(store, OFF, b'{"reason":"the other run"}')
    racing.named = "releases/"
    code, out, err = confirm(store, seq, source=source)
    assert code == ithildin.DONE, err
    ((made, entry),) = outside(store).items()
    (first,) = offs(store)
    assert entry.off == first
    said = f"{DRILL} is off by another switch-off than the one entry {made} names, entry {first}"
    (line,) = [line for line in out.splitlines() if line.startswith(said)]
    assert ("reads that as declined" in line) is (source == "broker")


def test_a_strategy_switched_on_while_it_runs_is_switched_off_again() -> None:
    racing = Meanwhile()
    store, journal = world(store=racing)
    seq = kept(journal)
    _off_first(store)
    command = ("strategy", "on", "--account", NAME, "--strategy", DRILL, "--reason", "r")
    racing.act = lambda: run(store, *command)
    racing.named = "releases/"
    code, _, err = confirm(store, seq)
    # The switch-on took the entry's number, so the next pass switches it off again and goes on.
    assert code == ithildin.DONE, err
    ((_, entry),) = outside(store).items()
    assert entry.off == offs(store)[-1] and len(offs(store)) == 2 and OFF in store.blobs


def test_a_switch_on_journaled_before_the_switch_off_it_ends_is_switched_off_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The switch-on read the version before this run journaled it, so its number is lower."""
    store, journal = world()
    seq = kept(journal)
    real = fills.strategy_off
    first = [1]

    def raced(tools: Tools, *given) -> None:
        if not first:
            real(tools, *given)
            return
        first.clear()
        put(store, OFF, b'{"reason":"r"}')
        stands = store.head(OFF)
        version = (DRILL, stands.etag, stands.stored_at)
        add(Journal(store, NAME), StrategyOnEntry(*version, "r", BY))
        add(Journal(store, NAME), StrategyOffEntry(*version, "r", BY))

    monkeypatch.setattr(fills, "strategy_off", raced)
    code, _, err = confirm(store, seq)
    assert code == ithildin.DONE, err
    ((_, entry),) = outside(store).items()
    assert len(offs(store)) == 2 and entry.off == offs(store)[-1]


def test_switch_offs_another_run_keeps_replacing_end_in_a_rerun(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, journal = world()
    seq = kept(journal)
    made: list[int] = []

    def replaced(*_args) -> None:
        made.append(1)
        put(store, OFF, f'{{"n":{len(made)}}}'.encode())

    monkeypatch.setattr(fills, "strategy_off", replaced)
    code, _, err = confirm(store, seq)
    assert code == ithildin.UNREACHABLE and len(made) == 8 and not outside(store)
    assert f"This run moved no book. It switched {DRILL} off, which stays. Run the same" in err


# What still stops the account, in the order to clear it


def test_it_lists_what_still_stops_the_account_in_the_order_to_clear_it() -> None:
    store, journal = world()
    # A record's id is no order's, so one that reads the same names no trade.
    record = add(journal, unmatched_record(broker_record("x-1", "5000")))
    stray = add(journal, unmatched_order(foreign("x-9")))
    late = kept(journal, fill("x::3", "x-3", 1, "45", GLD))
    seq = kept(journal)
    mine = add(journal, unmatched_order(foreign("x-1", 1)))
    part = kept(journal, fill("x::2", "x-1", 1, "45", GLD))
    lost = [halt(store, LOSS_UNREAD, n) for n in range(18)]
    differs = halt(store, BOOK_DIFFERS)
    other = halt(store, "bars_aged")
    strategy = strategy_halt_key(NAME, DRILL, "alpha", LOSS_UNREAD, NOW, 1)
    put(store, strategy, b"{}")
    pulled(store, "a-person", *(f"outside-{n}" for n in (seq, mine, stray, record)))
    code, out, err = confirm(store, seq)
    assert (code, err) == (ithildin.DONE, "")
    clear = f"ithildin halt clear --account {NAME}"
    fill_step = (
        f"`ithildin fill confirm --account {NAME} --entries {{}} --strategy <strategy> --source "
        "<broker or other> --reason <why>`, which only the owner runs"
    )
    judged = "once the owner judges that day's loss inside its stop"
    done = "once the broker no longer lists it as open"
    firing = f"{DRILL}/alpha-{LOSS_UNREAD}-{lost[0].split('-')[-2]}-1"
    assert steps(out) == [
        f"the unmatched order at entry {mine} of the same trade, {done}: "
        f"`{clear} {mine} --reason <why>`",
        f"the unmatched fill at entry {part} of the same trade: " + fill_step.format(part),
        f"the halt {differs}: `{clear} {differs} --reason <why>`",
        *(f"the halt {name}, {judged}: `{clear} {name} --reason <why>`" for name in lost),
        f"the halt {other}: `{clear} {other} --reason <why>`",
        f"the halt {firing}: `{clear} {firing} --reason <why>`",
        f"the unmatched record at entry {record}: `{clear} {record} --reason <why>`",
        f"the unmatched order at entry {stray}, {done}: `{clear} {stray} --reason <why>`",
        f"the unmatched fill at entry {late}: " + fill_step.format(late),
        waits(store, max(outside(store))),
        *(
            f"the kill switch's entry {name}: {clear_step(NAME, name)}"
            for name in (
                f"outside-{seq}",
                f"outside-{mine}",
                "a-person",
                f"outside-{record}",
                f"outside-{stray}",
            )
        ),
        *(owes(seq) for seq in (late, part)),
    ]
    assert f"what still stops {NAME}, to clear in this order" in out
    assert f"why each entry of the kill switch does with `ithildin status --account {NAME}`" in out
    assert "Clear one this trade did not cause only once its own cause has ended" in out
    heading = "#### When an order or fill the platform did not send pulls the switch"
    assert f"clear the kill switch only as docs/what-a-person-runs.md's `{heading}` says" in out
    page = Path(__file__).parents[1] / "docs/what-a-person-runs.md"
    assert f"\n{heading}\n" in page.read_text(encoding="utf-8")
    # A second run lists the same, since each still stands.
    assert steps(confirm(store, seq)[1]) == steps(out)


@pytest.mark.parametrize("same", [True, False], ids=["same trade", "another trade"])
def test_it_lists_a_fill_in_dispute_with_its_clear(same: bool) -> None:
    """A dispute of the same trade comes before the hold of the book that differs."""
    one = planned(1, 4, strategy=DRILL)
    store, journal = world(one)
    for made in route("Filled", one):
        add(journal, made)
    seq = add(journal, disputed(fill("b1-f1", "b1", 3)))
    mine = kept(journal, fill("x::1", "b1" if same else "x-1", 1, "45", GLD))
    differs = halt(store, BOOK_DIFFERS)
    code, out, err = confirm(store, mine)
    assert (code, err) == (ithildin.DONE, "")
    clear = f"ithildin halt clear --account {NAME}"
    listed = [
        f"the fill in dispute at entry {seq}{' of the same trade' if same else ''}, whose two "
        f"contents `ithildin halt explain --account {NAME} {seq}` shows, once the broker's own "
        "record of the fill shows the first content: "
        f"`{clear} {seq} --reason <why>`",
        f"the halt {differs}: `{clear} {differs} --reason <why>`",
    ]
    assert steps(out)[:2] == (listed if same else listed[::-1])


def test_what_a_person_cleared_is_listed_no_more() -> None:
    store, journal = world()
    seq = kept(journal)
    differs = halt(store, BOOK_DIFFERS)
    assert steps(confirm(store, seq)[1])[1:] == [waits(store, max(outside(store))), owes(seq)]
    command = ("halt", "clear", "--account", NAME, differs, "--reason", "the book took the fill")
    assert run(store, *command)[0] == ithildin.DONE
    assert steps(confirm(store, seq)[1]) == [waits(store, max(outside(store))), owes(seq)]
    # Once a person has pulled and cleared the fill's own name, execution owes none.
    name = f"outside-{seq}"
    pull = ("switch", "pull", "--account", NAME, "--name", name, "--reason", "r")
    run(store, *pull)
    assert steps(confirm(store, seq)[1]) == [
        waits(store, max(outside(store))),
        f"the kill switch's entry {name}: {clear_step(NAME, name)}",
    ]
    clear = ("switch", "clear", "--account", NAME, "--name", name, "--reason", "r")
    assert run(store, *clear)[0] == ithildin.DONE
    code, out, _ = confirm(store, seq)
    assert steps(out) == []
    assert f"no hold and no entry of the kill switch still stops {NAME}" in out


def test_a_hold_with_no_pull_left_asks_for_no_wait() -> None:
    """The wait keeps the kill switch until the book agrees, and no entry of it stands here."""
    store, journal = world()
    seq = kept(journal)
    halt(store, BOOK_DIFFERS)
    for act in ("pull", "clear"):
        run(store, "switch", act, "--account", NAME, "--name", f"outside-{seq}", "--reason", "r")
    (step,) = steps(confirm(store, seq)[1])
    assert "`ithildin halt clear " in step


def test_a_run_that_switches_off_twice_names_the_record_it_stored() -> None:
    racing = Meanwhile()
    store, journal = world(store=racing)
    seq = kept(journal)
    other = Journal(store, NAME)

    def twin_lands() -> None:
        add(other, unmatched_fill(replace(BOUGHT, price=D(46))))

    def someone_switches_on() -> None:
        command = ("strategy", "on", "--account", NAME, "--strategy", DRILL, "--reason", "r")
        assert run(store, *command)[0] == ithildin.DONE
        racing.act, racing.named = twin_lands, OFF

    racing.act, racing.named = someone_switches_on, "releases/"
    code, _, err = confirm(store, seq)
    assert code == ithildin.REFUSED and not outside(store) and len(offs(store)) == 2, err
    assert f"It switched {DRILL} off, which stays. The owner's record" in err


@pytest.mark.parametrize("source", ["other", "broker"])
def test_a_trade_not_the_brokers_own_says_it_ends_the_close_an_earlier_one_started(
    source: str,
) -> None:
    store, journal = world()
    assert confirm(store, kept(journal, fill("x::0", "x-0", 1)), source="broker")[0] == 0
    journal.view()
    code, out, err = confirm(store, kept(journal), source=source)
    assert (code, err) == (ithildin.DONE, "")
    assert (journal.view().closing(DRILL) is None) == (source == "other")
    said = f"the close of what the broker's own trade left {DRILL} is over"
    assert (said in out) == (source == "other")
    # No order of the close was ever sent, so none is named as able to fill.
    assert "already took may still fill" not in out


def test_a_trade_that_ends_a_close_says_an_order_it_already_sent_may_still_fill() -> None:
    store, journal = world()
    assert confirm(store, kept(journal, fill("x::0", "x-0", 1)), source="broker")[0] == 0
    (traded,) = journal.view().outside_fills
    order = planned(1, -1, strategy=DRILL)
    entry = close(order, strategy=DRILL, fill=traded, read=add(journal, read()))
    add(journal, IntentEntry(add(journal, entry), order))
    code, out, _ = confirm(store, kept(journal), source="other")
    assert code == ithildin.DONE
    may = "already took may still fill, and `ithildin strategy on` refuses until it ends"
    assert may in out


@pytest.mark.parametrize("newest", ["broker", "other"])
def test_a_rerun_on_an_older_trade_says_what_the_newest_one_left(newest: str) -> None:
    """A strategy is closing on its newest trade alone, as `ithildin status` says."""
    store, journal = world()
    older = {"broker": "other", "other": "broker"}[newest]
    first = kept(journal, fill("x::0", "x-0", 1))
    assert confirm(store, first, source=older)[0] == ithildin.DONE
    journal.view()
    assert confirm(store, kept(journal), source=newest)[0] == ithildin.DONE
    code, out, err = confirm(store, first, source=older)
    assert (code, err) == (ithildin.DONE, "")
    assert ("the next decision that runs" in out) is (newest == "broker")
    assert ("Switch it on last with" in out) is (newest == "other")


@pytest.mark.parametrize("flat", [False, True])
@pytest.mark.parametrize("gone", [False, True])
def test_a_rerun_with_the_switch_changed_says_whether_anything_is_left_to_close(
    flat: bool, gone: bool
) -> None:
    store, journal = world()
    first = kept(journal, fill("x::0", "x-0", 1))
    assert confirm(store, first, source="other")[0] == ithildin.DONE
    journal.view()
    newest = kept(journal, fill("x::1", "x-1", -1 if flat else 1))
    assert confirm(store, newest, source="broker")[0] == ithildin.DONE
    if gone:
        del store.blobs[off_switch_key(NAME, DRILL)]
    else:
        put(store, off_switch_key(NAME, DRILL), b'{"reason":"by hand"}')
    code, out, _ = confirm(store, first, source="other")
    assert code == ithildin.DONE
    assert (f"{DRILL} is not off" if gone else "is off by another switch-off") in out
    left = ["so no decision closes it until another"]
    if gone:
        left = [
            "no decision closes what is left",
            "once nothing else stops the account the next one that runs it trades to its full "
            f"target, which `ithildin strategy off --account {NAME} --strategy {DRILL} "
            "--reason <why>` stops",
        ]
    assert [words in out for words in left] == [not flat] * len(left)


def test_a_rerun_says_a_close_under_another_switch_off_goes_out() -> None:
    """The first trade's close was declined, and the second trade started one of its own."""
    store, journal = world()
    first = kept(journal, fill("x::0", "x-0", 1))
    assert confirm(store, first, source="broker")[0] == ithildin.DONE
    argv = ("strategy", "off", "--account", NAME, "--strategy", DRILL, "--reason", "for good")
    assert run(store, *argv)[0] == ithildin.DONE
    del store.blobs[off_switch_key(NAME, DRILL)]
    journal.view()
    assert confirm(store, kept(journal), source="broker")[0] == ithildin.DONE
    code, out, _ = confirm(store, first, source="broker")
    assert code == ithildin.DONE and "the next decision that runs" in out
    assert "reads that as declined" not in out and "another switch-off" not in out
    newest = list(journal.view().outside_fills.values())[-1].entry
    assert f"{DRILL} is off, by entry {newest.off}, for the reason" in out
    # An unmatched fill leaves the journal with no book, and the close still goes out after it.
    kept(journal, fill("x::9", "x-9", 1))
    assert "the next decision that runs" in confirm(store, first, source="broker")[1]


def test_a_rerun_of_a_flat_strategy_says_how_to_switch_it_on() -> None:
    store, journal = world()
    first = kept(journal, fill("x::0", "x-0", 1))
    assert confirm(store, first, source="other")[0] == ithildin.DONE
    journal.view()
    assert confirm(store, kept(journal, fill("x::1", "x-1", -1)), source="broker")[0] == 0
    assert not journal.view().book.positions_by_strategy.get(DRILL)
    code, out, _ = confirm(store, first, source="other")
    assert code == ithildin.DONE and "Switch it on last with" in out
    assert "the next decision that runs" not in out


def test_a_trade_not_the_brokers_own_says_nothing_of_a_close_already_declined() -> None:
    store, journal = world()
    assert confirm(store, kept(journal, fill("x::0", "x-0", 1)), source="broker")[0] == 0
    argv = ("strategy", "off", "--account", NAME, "--strategy", DRILL, "--reason", "for good")
    assert run(store, *argv)[0] == ithildin.DONE
    journal.view()
    code, out, _ = confirm(store, kept(journal), source="other")
    assert code == ithildin.DONE and "the close of what the broker's own trade left" not in out


def test_a_fill_for_zero_shares_is_listed_with_its_clear() -> None:
    store, journal = world()
    nothing = kept(journal, fill("x::2", "x-1", 0, "45", GLD))
    halt(store, BOOK_DIFFERS)
    first, *_ = steps(confirm(store, kept(journal))[1])
    assert first == (
        f"the unmatched fill at entry {nothing} of the same trade: `ithildin halt clear "
        f"--account {NAME} {nothing} --reason <why>`"
    )


def test_a_fill_for_zero_shares_of_another_trade_is_not_called_the_same_trade() -> None:
    store, journal = world()
    nothing = kept(journal, fill("x::2", "x-2", 0, "45", GLD))
    (listed, *_) = steps(confirm(store, kept(journal))[1])
    assert listed.startswith(f"the unmatched fill at entry {nothing}: `ithildin halt clear")


def test_an_entry_whose_record_is_gone_comes_first_and_no_clear_is_offered() -> None:
    store, journal = world()
    first = fill("x::0", "x-0", 1, "45", GLD)
    other = bring_in(journal, first, strategy=DRILL, account=NAME, stored=False)
    seq = kept(journal)
    differs = halt(store, BOOK_DIFFERS)
    assert confirm(store, seq)[0] == ithildin.DONE
    made = max(outside(store))
    body = confirmation((seq,), DRILL, "other", NAME)
    assert store.blobs.pop(release_key(NAME, sha256_of(body)), None) is not None
    store._keys = sorted(store.blobs)
    # The broker sent the confirmed fill again with other content, which comes second.
    brought = journal.view().outside_fills[made].fills[0]
    again = add(journal, disputed(replace(brought, qty=brought.qty * 2)))
    code, out, _ = confirm(store, seq)
    first, second, third, fourth, *_ = steps(out)
    assert code == ithildin.DONE
    for step, number in ((first, made), (fourth, other)):
        assert step.startswith(f"entry {number}, because the owner's confirmation")
        assert step.endswith("is not stored. No clear ends that")
    assert second.startswith(f"the fill in dispute at entry {again} of the same trade")
    assert differs in third


def test_a_blob_no_clear_can_name_is_the_owners_to_read() -> None:
    store, journal = world()
    seq = kept(journal)
    key = f"accounts/{NAME}/halts/by-hand.json"
    put(store, key, b"{}")
    step, *_ = steps(confirm(store, seq)[1])
    assert step == f"{key}, a blob no clear can name, which the owner reads"


def test_a_switch_whose_entries_cannot_be_read_is_said_and_names_no_clear() -> None:
    store, journal = world()
    seq = kept(journal)
    put(store, SWITCH, b'{"entries":3}')
    code, out, _ = confirm(store, seq)
    wait, step = steps(out)
    assert (code, wait) == (ithildin.DONE, waits(store, max(outside(store))))
    assert step.startswith("the kill switch, whose entries cannot be read (")
    assert "ithildin switch clear" not in step and "Tell the owner" in step


@pytest.mark.parametrize(
    ("answer", "code"), [("no answer", ithildin.UNREACHABLE), ("403 Denied", ithildin.REFUSED)]
)
def test_a_list_that_cannot_be_read_says_the_entry_stands(answer: str, code: int) -> None:
    class Unlisted(Memory):
        def head(self, key: str):
            if key == SWITCH:
                raise StoreUnavailable(key, answer)
            return super().head(key)

    store, journal = world(store=Unlisted())
    seq = kept(journal)
    ended, _, err = confirm(store, seq)
    (made,) = outside(store)
    assert ended == code
    assert f"entry {made} is journaled, but what still stops the account could not be read" in err
    assert "Run the same command again" in err


# Against the simulated broker


@pytest.mark.parametrize("way", ["confirm", "clear"])
def test_only_a_confirmation_makes_an_account_the_broker_traded_in_agree_with_it_again(
    way: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """100 USO held at 50, sold by the broker at 45. A `clear` alone leaves recover halting."""
    # The world's strategy has no tracked file, so it gets one that trades what the world does.
    (tmp_path / f"{gates.CHAN}.toml").write_text('instruments = ["GLD", "USO"]\n')
    monkeypatch.setattr(running, "StrategySource", partial(StrategySource, folder=tmp_path))
    # So the release has no such file to compare either.
    monkeypatch.setattr(running, "same_table", lambda tools, strategy=None: None)
    made = RecoverWorld(flat_prices())
    made.day(DAYS[1], [(D(100), USO)])
    made.day(DAYS[2], [])
    at = close_of(DAYS[2]) + timedelta(hours=16)
    sold = fill("x::1", "x-1", -100, "45", USO, at=at, received_at=at)
    made.prepare(close_of(DAYS[3]))
    calls = made.log.calls
    edits = {calls + 1: EditPosition(USO, D(-100)), calls + 2: EditCash(D(4_500))}
    made.faults = replace(made.faults, events=edits)
    listed = made.stage(brokers=doctored(made, fills=lambda _: _fills(sold)))
    result = made.attempt(listed)
    assert result.halt is not None and "keeps an unmatched fill" in result.halt.reason
    (seq,) = [one.seq for one in made.view().unmatched]

    place = Account(SIM_ACCOUNT, "paper", Mode.PAPER, "paper", "us-east-1", "b", (gates.CHAN,))
    released(made.store)
    given = Tools(made.store, lambda: BY, Hub(), lambda: made.clock.at, writer="d" * 32)
    said: list[str] = []
    if way == "clear":
        body = json.dumps({"account": SIM_ACCOUNT, "firing": str(seq)}).encode()
        made.store.create(release_key(SIM_ACCOUNT, sha256_of(body)), body, sha256_of(body))
        add(
            Journal(made.store, SIM_ACCOUNT),
            ClearEntry(str(seq), sha256_of(body), "looked at", BY),
        )
    else:
        reason = "a forced close"
        fills.fill_confirm(given, place, (seq,), gates.CHAN, "broker", reason, said.append)
        (entry,) = made.view().outside_fills
        start = f"entry {entry} brings the fill at entry {seq}"
        assert any(line.startswith(start) for line in said)

    made.prepare(close_of(DAYS[4]))
    after = made.attempt(made.stage(brokers=doctored(made, fills=lambda _: _fills(sold))))
    if way == "clear":
        assert after.halt is not None
        assert "USO is 100 in the book and none at the broker" in after.halt.reason
        return
    assert after.halt is None, after.halt.reason
    book = made.view().book
    assert book.positions_by_strategy == {} and book.cash == SIM_CASH - 500
