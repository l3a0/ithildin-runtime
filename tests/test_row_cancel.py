"""#305: the kill switch's cancel by the broker's id of a row no other cancel reaches.

`execution/switch.py`'s module docstring gives the pass's steps, and step 5 is
this one. The rows are planted on the simulated broker where it can: an
unstamped row and a stamped row with a `ForeignOrder` event, and an order in
doubt with a submit whose answer is lost and a lookup that fails. A row of an
order the journal holds ended is a cancelled order's row listed again, and a row
under an id the journal refuses is a read rewritten, since the simulated broker
gives every order an id the journal takes.
"""

from __future__ import annotations

import ast
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.core import (
    CANCEL_LIMIT,
    BrokerUnavailable,
    Halt,
    OrderState,
    Overdue,
    load_sessions,
    order_id,
)
from ithildinruntime.core.broker_step import pulled_step
from ithildinruntime.execution.brokers.faults import CancelFault, Faults, ForeignOrder, OrderFault
from ithildinruntime.execution.brokers.simulated import SimulatedBroker
from ithildinruntime.journal import (
    RowCancelAnswerEntry,
    RowCancelEntry,
    UnmatchedOrderEntry,
)
from ithildinruntime.runtime.supervisor.deadline import rows_past_deadline
from tests.support.journals import AT, add
from tests.support.send_world import CHAN, SendWorld
from tests.support.sim_world import USO
from tests.support.watched_broker import watch_cancels
from tests.test_journal_book import accepts, at, refuses
from tests.test_kill_switch import (
    CLOSES,
    DECIDED,
    FIRST,
    PAIR,
    SECOND,
    done_entries,
    entries,
    pull,
    resting,
    switch,
)

REPO = Path(__file__).resolve().parents[1]
# A stamp of the platform's that no decision of this account planned.
STRANGER = order_id(CHAN, DECIDED, 9)


def planted(made: SendWorld, *foreign: ForeignOrder, cancels=None) -> list[str]:
    """Place each order by hand at the broker's next call, and give each one's broker id."""
    calls = made.log.calls
    made.faults = Faults(
        events={calls + 1 + n: one for n, one in enumerate(foreign)}, cancels=cancels or {}
    )
    rows = made.broker().open_orders().orders
    ids = [row.broker_order_id for row in rows if row.client_order_id not in (FIRST, SECOND)]
    assert len(ids) == len(foreign), rows
    return ids


def rows_of(made: SendWorld) -> list[RowCancelEntry]:
    return [entry for entry in entries(made) if isinstance(entry, RowCancelEntry)]


def answers_of(made: SendWorld) -> list[RowCancelAnswerEntry]:
    return [entry for entry in entries(made) if isinstance(entry, RowCancelAnswerEntry)]


def journaled_first(made: SendWorld, monkeypatch) -> list[str]:
    """List each cancel's broker id, checking that a cancel by its id is journaled before it."""

    def before(broker: str) -> None:
        held = made.view().acknowledged(broker)
        if held is not None:
            assert held.entries[-1].kind == "cancel", held
            return
        mine = [
            row for row in made.view().row_cancels.values() if row.entry.broker_order_id == broker
        ]
        assert mine and mine[-1].seq not in made.view().rows_settled, broker

    return watch_cancels(monkeypatch, before)


# Case 1: a row the journal does not hold, stamped or not


@pytest.mark.parametrize("client", [None, STRANGER], ids=["unstamped", "stamped"])
def test_a_row_the_journal_does_not_hold_is_cancelled_by_its_id_journaled_first(
    monkeypatch, client
) -> None:
    made = resting()
    (foreign,) = planted(made, ForeignOrder(USO, Decimal(3), client))
    pull(made)
    calls = journaled_first(made, monkeypatch)
    assert switch(made)(lambda: None) is True
    assert sorted(calls) == sorted(["sim-o-1", "sim-o-2", foreign])
    (row,) = rows_of(made)
    assert (row.broker_order_id, row.client_order_id, row.attempt) == (foreign, None, 1)
    # Its cause and its read are the pass's own read, which listed the row.
    assert row.read == row.cause and made.view().reads[row.read].ref.key.endswith(".json")
    (answer,) = answers_of(made)
    assert answer.settled and answer.answers in made.view().row_cancels
    assert made.view().unsettled_rows == ()
    assert len(done_entries(made)) == 1
    assert made.broker().open_orders().orders == ()


def test_a_cancel_by_the_brokers_id_moves_no_order_and_ends_no_hold() -> None:
    """Item 5: the cancel names the row the sync keeps as unmatched, and the hold stands."""
    made = resting()
    (foreign,) = planted(made, ForeignOrder(USO, Decimal(3)))
    row = next(r for r in made.broker().open_orders().orders if r.broker_order_id == foreign)
    journal = made.account._held().journal
    view = journal.view()
    read = max(view.reads)
    journal.record(view, UnmatchedOrderEntry(row, read, "no ack mapped it"), made.clock.at)
    pull(made)
    with pytest.raises(Halt):
        # The account's own settle reads the book, which the unmatched entry holds.
        made.view().book  # noqa: B018
    switch(made)(lambda: None)
    assert [r.broker_order_id for r in rows_of(made)] == [foreign]
    assert made.view().unsettled_rows == ()
    with pytest.raises(Halt, match="keeps an unmatched order, which holds the account"):
        made.view().book  # noqa: B018


# A row under an id the journal refuses


def test_a_row_under_an_id_the_journal_refuses_is_left_for_the_brokers_site(monkeypatch) -> None:
    made = resting()
    pull(made)
    real = SimulatedBroker.open_orders

    def refused_id(self):
        listed = real(self)
        (one, *_) = listed.orders or [made_row]
        bad = replace(one, broker_order_id="not an id!", client_order_id=None)
        return replace(listed, orders=(*listed.orders, bad))

    made_row = real(made.broker()).orders[0]
    monkeypatch.setattr(SimulatedBroker, "open_orders", refused_id)
    calls = watch_cancels(monkeypatch)
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    said = halted.value.reason
    assert "under an id the journal refuses, so the platform cannot cancel it" in said
    assert "not an id!" not in said
    assert "at the broker's own site" in said
    assert "not an id!" not in calls
    assert rows_of(made) == [] and done_entries(made) == []


# Case 3: a row of an order the journal holds ended


def test_a_row_of_an_order_the_journal_holds_ended_is_cancelled_by_its_id(monkeypatch) -> None:
    made = resting()
    pull(made)
    real = SimulatedBroker.open_orders
    rows = real(made.broker()).orders
    stage = switch(made)
    assert stage(lambda: None) is True
    # The broker lists both legs again, though each was cancelled before this read.
    monkeypatch.setattr(
        SimulatedBroker, "open_orders", lambda self: replace(real(self), orders=rows)
    )
    calls = watch_cancels(monkeypatch)
    with pytest.raises(Halt) as halted:
        stage(lambda: None)
    assert sorted(calls) == ["sim-o-1", "sim-o-2"]
    assert {r.broker_order_id for r in rows_of(made)} == {"sim-o-1", "sim-o-2"}
    assert all(r.client_order_id is None for r in rows_of(made))
    # The broker's copy shows each cancelled, so each cancel is settled, and the row a read
    # still lists is named until the broker stops listing it.
    assert made.view().unsettled_rows == ()
    said = halted.value.reason
    assert f"the broker still lists the order {FIRST}, the broker's sim-o-1" in said
    assert "which the journal holds Cancelled" in said and "is settled" in said
    # No order moved.
    assert made.states() == {FIRST: "Cancelled", SECOND: "Cancelled"}


def test_a_row_of_an_order_this_pass_cancelled_gets_no_second_cancel(monkeypatch) -> None:
    """The read that listed it came before the order ended, so only the next read decides."""
    made = resting()
    pull(made)
    calls = watch_cancels(monkeypatch)
    assert switch(made)(lambda: None) is True
    assert sorted(calls) == ["sim-o-1", "sim-o-2"]
    assert rows_of(made) == []


# Case 2: a row of an order the journal holds in doubt


def in_doubt(monkeypatch) -> SendWorld:
    """A pair whose first leg's answer was lost and whose lookup by the broker's id fails."""
    made = SendWorld(CLOSES, faults=Faults(orders={FIRST: OrderFault.LOSE_ANSWER}))
    made.ready(DECIDED, PAIR)

    def failed(self, broker_order_id):
        raise BrokerUnavailable("lookup", TimeoutError)

    monkeypatch.setattr(SimulatedBroker, "lookup", failed)
    made.send_attempt()
    assert made.states()[FIRST] == "InDoubt", made.states()
    return made


def test_an_order_in_doubt_is_looked_up_first_and_cancelled_by_client_order_id(
    monkeypatch,
) -> None:
    """Item 2: a lookup that settles the order leaves the cancel by client order id to it."""
    made = in_doubt(monkeypatch)
    monkeypatch.undo()
    pull(made)
    calls = journaled_first(made, monkeypatch)
    assert switch(made)(lambda: None) is True
    assert rows_of(made) == []
    # The send stage halted on the first leg in doubt, so the second never went out.
    assert calls == ["sim-o-1"]
    assert made.states()[FIRST] == "Cancelled"
    kinds = [e.kind for e in made.view().orders[FIRST].entries]
    assert kinds[-3:] == ["ack", "cancel", "cancelled"]


def test_a_row_of_an_order_a_lookup_leaves_in_doubt_is_cancelled_by_its_id(monkeypatch) -> None:
    made = in_doubt(monkeypatch)
    pull(made)
    calls = journaled_first(made, monkeypatch)
    stage = switch(made)
    with pytest.raises(Halt) as halted:
        stage(lambda: None)
    assert f"the lookup of {FIRST} by the broker's sim-o-1 failed" in halted.value.reason
    (row,) = rows_of(made)
    assert (row.broker_order_id, row.client_order_id) == ("sim-o-1", FIRST)
    assert "sim-o-1" in calls
    # The row is not the order's acknowledgment, so it stays in doubt, blocked and counted.
    order = made.view().orders[FIRST]
    assert order.state is OrderState.IN_DOUBT and order.broker_order_id is None
    assert [e.kind for e in order.entries][-1] == "row_cancel"
    assert made.view().unsettled_rows == ()
    assert done_entries(made) == []
    # Once the lookup answers, the order is acknowledged, its cancel settles it, and the pull
    # is done. The cancel by its id is not sent again.
    monkeypatch.undo()
    calls = watch_cancels(monkeypatch)
    assert stage(lambda: None) is True
    assert made.states()[FIRST] == "Cancelled"
    assert calls == ["sim-o-1"] and len(rows_of(made)) == 1
    assert len(done_entries(made)) == 1


# One cancel of a row per pull, and its answers


def test_a_refused_cancel_by_the_brokers_id_goes_out_once_a_pull(monkeypatch) -> None:
    made = resting()
    # A cancel fault keyed by the empty client order id meets every unstamped row's cancel.
    (foreign,) = planted(made, ForeignOrder(USO, Decimal(3)), cancels={"": CancelFault.REFUSE})
    pull(made, b'{"pulled": "first"}')
    calls = watch_cancels(monkeypatch)
    stage = switch(made)
    for _ in range(2):
        with pytest.raises(Halt) as halted:
            stage(lambda: None)
    assert calls.count(foreign) == 1
    assert f"the cancel of the broker's {foreign} by its id was refused" not in halted.value.reason
    assert f"the broker still lists its order {foreign}" in halted.value.reason
    assert "is unsettled" in halted.value.reason
    (answer,) = answers_of(made)
    assert not answer.settled and "refused" in answer.reason
    # A new pull sends it once more, as attempt 2.
    made.faults = Faults()
    pull(made, b'{"pulled": "second"}')
    assert switch(made)(lambda: None) is True
    assert calls.count(foreign) == 2
    assert [r.attempt for r in rows_of(made)] == [1, 2]


def test_a_lost_answer_is_looked_up_and_settles_the_cancel(monkeypatch) -> None:
    made = resting()
    (foreign,) = planted(made, ForeignOrder(USO, Decimal(3)), cancels={"": CancelFault.LOSE_ANSWER})
    pull(made)
    assert switch(made)(lambda: None) is True
    lost, settled = answers_of(made)
    assert not lost.settled and lost.raw is None
    assert settled.settled and settled.answers == lost.answers


def test_an_unsettled_cancel_the_broker_no_longer_lists_is_looked_up(monkeypatch) -> None:
    made = resting()
    (foreign,) = planted(
        made, ForeignOrder(USO, Decimal(3)), cancels={"": CancelFault.LOSE_REQUEST}
    )
    pull(made)
    stage = switch(made)
    # The cancel never landed, and its lookup shows the order working.
    with pytest.raises(Halt):
        stage(lambda: None)
    assert len(made.view().unsettled_rows) == 1
    # A person cancels it at the broker's site, so the next read no longer lists it.
    made.faults = Faults()
    sim = made.broker()
    sim.cancel(foreign)
    calls = watch_cancels(monkeypatch)
    assert stage(lambda: None) is True
    assert calls == []
    assert made.view().unsettled_rows == ()
    assert answers_of(made)[-1].settled


# The late page, in the pass and in the supervisor


@pytest.mark.parametrize("step", [0, 1])
def test_a_cancel_by_the_brokers_id_left_pending_pages_only_past_its_deadline(
    monkeypatch, step
) -> None:
    made = resting()
    (foreign,) = planted(
        made, ForeignOrder(USO, Decimal(3)), cancels={"": CancelFault.LOSE_REQUEST}
    )
    pull(made)
    stage = switch(made)
    sent = made.clock.at
    with pytest.raises(Halt):
        stage(lambda: None)
    (row,) = made.view().unsettled_rows
    assert row.at == sent
    made.clock.at = sent + CANCEL_LIMIT + timedelta(microseconds=step)
    if not step:
        with pytest.raises(Halt):
            stage(lambda: None)
        return
    with pytest.raises(Overdue) as late:
        stage(lambda: None)
    ((scope, reason),) = late.value.late
    assert scope == f"row-{foreign}"
    assert reason.startswith(f"the cancel by its id of the broker's {foreign}, an order the")
    assert f"deadline of {sent + CANCEL_LIMIT:%Y-%m-%d %H:%M:%S} UTC" in reason
    assert pulled_step(foreign) in reason
    assert late.value.fault is not None


@pytest.mark.parametrize(
    ("switched", "words"),
    [
        ("pulled", "The account's kill switch is pulled"),
        (None, "is no longer pulled"),
        ("kill switch unreadable: TimeoutError", "could not be read (kill switch unreadable"),
    ],
)
def test_the_supervisor_halts_on_a_cancel_by_the_brokers_id_past_its_deadline(
    monkeypatch, switched, words
) -> None:
    made = resting()
    planted(made, ForeignOrder(USO, Decimal(3)), cancels={"": CancelFault.LOSE_REQUEST})
    pull(made)
    with pytest.raises(Halt):
        switch(made)(lambda: None)
    (row,) = made.view().unsettled_rows
    table = load_sessions()
    assert rows_past_deadline([row], row.at + CANCEL_LIMIT, table, lambda: switched) == []
    read: list[int] = []

    def once():
        read.append(1)
        return switched

    (said,) = rows_past_deadline(
        [row, row], row.at + CANCEL_LIMIT + timedelta(seconds=1), table, once
    )[:1]
    assert said.startswith("the cancel ")
    assert words in said
    assert "clearing the hold alone does not end this halt" in said
    assert read == [1]


# Item 4: only the kill switch cancels a row


def test_only_the_kill_switchs_pass_cancels_a_row() -> None:
    callers = []
    for path in (REPO / "src").rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "cancel_row":
                callers.append(path.relative_to(REPO).as_posix())
    assert sorted(set(callers)) == ["src/ithildinruntime/execution/switch.py"]


# The fold of the two kinds


def _folded(state: str = "InDoubt"):
    """A journal holding one order brought to `state`, after an opening, a read and a decision."""
    return at(state)


@pytest.mark.parametrize(
    ("record", "match"),
    [
        (RowCancelEntry("x1", None, 3, 1, 2), "names entry 3, which is no read before it"),
        (RowCancelEntry("x1", None, 2, 1, 99), "names entry 99 as its cause, no entry before it"),
        (RowCancelEntry("x1", None, 2, 2, 2), "is attempt 2 to cancel the broker's x1"),
        (RowCancelEntry("b1", None, 2, 1, 2), "cancels by the broker's id .*Acknowledged"),
    ],
)
def test_the_fold_refuses_a_row_cancel_it_cannot_place(record, match) -> None:
    journal, _ = _folded("Acknowledged")
    refuses(journal, record, match)


def test_the_fold_keeps_an_order_in_doubt_in_doubt_and_refuses_one_that_is_not() -> None:
    journal, name = _folded("InDoubt")
    view = accepts(journal, RowCancelEntry("x1", name, 2, 1, 2))
    assert view.orders[name].state is OrderState.IN_DOUBT
    (row,) = view.row_cancels.values()
    assert row.decision_at == view.reads[2].decision_at
    # A second cancel of the same id counts as attempt 2.
    refuses(journal, RowCancelEntry("x1", name, 2, 1, 2), "is attempt 1 to cancel")
    journal, name = _folded("Sending")
    refuses(journal, RowCancelEntry("x1", name, 2, 1, 2), f"is a row_cancel of the order {name}")


def test_the_fold_keeps_the_first_answer_that_settles_a_row_cancel() -> None:
    journal, _ = _folded("Acknowledged")
    view = accepts(journal, RowCancelEntry("x1", None, 2, 1, 2))
    seq = view.through.seq
    view = accepts(journal, RowCancelAnswerEntry(seq, False, "pending", None, False, AT))
    assert [row.seq for row in view.unsettled_rows] == [seq]
    view = accepts(journal, RowCancelAnswerEntry(seq, True, "cancelled", b"{}", False, AT))
    first = view.through.seq
    view = accepts(journal, RowCancelAnswerEntry(seq, True, "again", b"{}", False, AT))
    assert view.rows_settled == {seq: first} and view.unsettled_rows == ()
    journal, _ = _folded("Acknowledged")
    refuses(journal, RowCancelAnswerEntry(2, True, "r", None, False, AT), "no row_cancel")


def test_the_initial_risk_reads_the_new_kinds() -> None:
    """Item 6: `journal/initial_risk.py` folds a journal holding both kinds."""
    from ithildinruntime.journal.initial_risk import positions

    journal, _ = _folded("Acknowledged")
    before = positions(journal)
    seq = add(journal, RowCancelEntry("x1", None, 2, 1, 2))
    add(journal, RowCancelAnswerEntry(seq, True, "cancelled", b"{}", False, AT))
    assert positions(journal) == before and len(before) == 1
