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
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.core import (
    CANCEL_LIMIT,
    KILL_SWITCH_CANCELS,
    Ack,
    BrokerOrder,
    BrokerState,
    BrokerUnavailable,
    Halt,
    Mode,
    OrderState,
    Outcome,
    Overdue,
    StoreUnavailable,
    account_lease_key,
    kill_switch_key,
    load_sessions,
    order_id,
)
from ithildinruntime.core.broker_step import NO_SITE, pulled_step
from ithildinruntime.execution.brokers.faults import CancelFault, Faults, ForeignOrder, OrderFault
from ithildinruntime.execution.brokers.simulated import SimulatedBroker
from ithildinruntime.execution.lease import Holder
from ithildinruntime.execution.order_path import row_answer
from ithildinruntime.journal import (
    RAW_LIMIT,
    AckEntry,
    CancelEntry,
    RowCancelAnswerEntry,
    RowCancelEntry,
    TakeoverEntry,
    UnmatchedOrderEntry,
    past_bounds,
)
from ithildinruntime.runtime.supervisor.deadline import rows_past_deadline
from tests.support.journals import AT, add
from tests.support.send_world import CHAN, SendWorld
from tests.support.sim_world import ACCOUNT, DEPLOYMENT, USO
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


def passed(stage) -> bool | Halt:
    """One pass's result, or the halt it raised, for a pass that may end either way."""
    try:
        return stage(lambda: None)
    except Halt as halt:
        return halt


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
        assert mine and mine[-1].seq in [r.seq for r in made.view().pending_rows], broker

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
    assert answer.outcome == "settled" and answer.answers in made.view().row_cancels
    assert made.view().pending_rows == ()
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
    assert made.view().pending_rows == ()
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
    assert made.view().pending_rows == ()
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
    assert made.view().pending_rows == ()
    assert done_entries(made) == []
    # Once the lookup answers, the order is acknowledged. The cancel by its id was settled, so
    # the cancel by its client order id meets the order ended and journals it Cancelled, and the
    # pull is done. The cancel by its id is not sent again.
    monkeypatch.undo()
    calls = watch_cancels(monkeypatch)
    assert stage(lambda: None) is True
    assert made.states()[FIRST] == "Cancelled"
    assert calls == ["sim-o-1"] and len(rows_of(made)) == 1
    assert len(done_entries(made)) == 1


# A row's cancels up to the pull's limit, and their answers


def test_a_refused_cancel_by_the_brokers_id_goes_out_up_to_the_limit_a_pull(monkeypatch) -> None:
    """#310 item 7: a refused cancel by the broker's id goes again on each pass, up to the limit."""
    made = resting()
    # A cancel fault keyed by the empty client order id meets every unstamped row's cancel.
    (foreign,) = planted(made, ForeignOrder(USO, Decimal(3)), cancels={"": CancelFault.REFUSE})
    pull(made, b'{"pulled": "first"}')
    calls = watch_cancels(monkeypatch)
    stage = switch(made)
    # Below the limit a refusal is no fault, so nothing pages while the next pass sends it again.
    for sent in range(1, KILL_SWITCH_CANCELS):
        assert stage(lambda: None) is False
        assert calls.count(foreign) == sent
    with pytest.raises(Halt) as halted:
        stage(lambda: None)
    assert f"the cancel of the broker's {foreign} by its id was refused" in halted.value.reason
    assert f"the kill switch has sent {KILL_SWITCH_CANCELS} cancels of the broker's {foreign}" in (
        halted.value.reason
    )
    with pytest.raises(Halt) as halted:
        stage(lambda: None)
    assert calls.count(foreign) == KILL_SWITCH_CANCELS
    assert f"the cancel of the broker's {foreign} by its id was refused" not in halted.value.reason
    assert f"the broker still lists its order {foreign}" in halted.value.reason
    assert (
        f"refused by the broker, and the pull has sent the {KILL_SWITCH_CANCELS} cancels it sends "
        "one order"
    ) in halted.value.reason
    answers = answers_of(made)
    assert [a.outcome for a in answers] == ["refused"] * KILL_SWITCH_CANCELS
    assert all("refused" in a.reason for a in answers)
    # A refused cancel is not pending, so it neither pages nor halts the run.
    assert made.view().pending_rows == ()
    # A new pull sends it once more.
    made.faults = Faults()
    pull(made, b'{"pulled": "second"}')
    assert switch(made)(lambda: None) is True
    assert calls.count(foreign) == KILL_SWITCH_CANCELS + 1
    assert [r.attempt for r in rows_of(made)] == list(range(1, KILL_SWITCH_CANCELS + 2))


def test_a_lost_answer_is_looked_up_and_settles_the_cancel(monkeypatch) -> None:
    made = resting()
    (foreign,) = planted(made, ForeignOrder(USO, Decimal(3)), cancels={"": CancelFault.LOSE_ANSWER})
    pull(made)
    assert switch(made)(lambda: None) is True
    lost, settled = answers_of(made)
    assert lost.outcome == "open" and lost.raw is None
    assert settled.outcome == "settled" and settled.answers == lost.answers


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
    assert len(made.view().pending_rows) == 1
    # A person cancels it at the broker's site, so the next read no longer lists it.
    made.faults = Faults()
    sim = made.broker()
    sim.cancel(foreign)
    calls = watch_cancels(monkeypatch)
    assert stage(lambda: None) is True
    assert calls == []
    assert made.view().pending_rows == ()
    assert answers_of(made)[-1].outcome == "settled"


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
    (row,) = made.view().pending_rows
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


@pytest.mark.parametrize("mode", [Mode.PAPER, Mode.SHADOW])
def test_a_late_page_of_a_cancel_by_the_brokers_id_names_no_site_on_shadow(mode: Mode) -> None:
    """Shadow's simulated broker has no site, so the step under the pulled switch is `NO_SITE`."""
    made = resting(mode)
    (foreign,) = planted(
        made, ForeignOrder(USO, Decimal(3)), cancels={"": CancelFault.LOSE_REQUEST}
    )
    pull(made)
    stage = switch(made)
    sent = made.clock.at
    with pytest.raises(Halt):
        stage(lambda: None)
    made.clock.at = sent + CANCEL_LIMIT + timedelta(seconds=1)
    with pytest.raises(Overdue) as late:
        stage(lambda: None)
    ((scope, reason),) = late.value.late
    assert scope == f"row-{foreign}"
    if mode is Mode.SHADOW:
        assert f"The account's kill switch is pulled, so {NO_SITE}, and leave" in reason
        assert pulled_step(foreign) not in reason
    else:
        assert f"so {pulled_step(foreign)}, and leave" in reason
        assert NO_SITE[1:] not in reason


@pytest.mark.parametrize("mode", [Mode.PAPER, Mode.SHADOW])
def test_a_late_cancel_by_the_brokers_id_pages_while_the_pass_waits_on_a_held_lease(
    mode: Mode,
) -> None:
    """#327 item 2: a cancel by the broker's id past its deadline pages beside the wait when
    the pass then finds the account's lease held, judged on the journal read after the wait."""
    made = resting(mode)
    (foreign,) = planted(
        made, ForeignOrder(USO, Decimal(3)), cancels={"": CancelFault.LOSE_REQUEST}
    )
    pull(made)
    stage = switch(made)
    sent = made.clock.at
    with pytest.raises(Halt):
        stage(lambda: None)
    made.clock.at = sent + CANCEL_LIMIT + timedelta(seconds=1)
    shared = made.account._held()
    other = Holder("f" * 32 + "-other")
    shared.lease.take(other, shared.patience.tries(lambda: None), True, lambda: Halt("x"))
    with pytest.raises(Overdue) as late:
        stage(lambda: None)
    ((scope, reason),) = late.value.late
    assert scope == f"row-{foreign}"
    assert reason.startswith(f"the cancel by its id of the broker's {foreign}, an order the")
    assert late.value.fault is None
    assert late.value.waiting is not None
    assert late.value.waiting.key == account_lease_key(ACCOUNT)
    if mode is Mode.SHADOW:
        assert NO_SITE in reason
    else:
        assert pulled_step(foreign) in reason


@pytest.mark.parametrize("mode", [Mode.PAPER, Mode.SHADOW])
def test_a_late_cancel_by_the_brokers_id_the_holder_settled_before_the_wait_pages_nothing(
    monkeypatch, mode: Mode
) -> None:
    """#327 item 2: the lease's holder settles a late cancel by the broker's id between the
    pass's first read and its take, so the journal read after the wait finds nothing late and
    the wait is all the pass raises."""
    from ithildinruntime.core import Waiting
    from ithildinruntime.execution.order_path import OrderPath

    made = resting(mode)
    planted(made, ForeignOrder(USO, Decimal(3)), cancels={"": CancelFault.LOSE_REQUEST})
    pull(made)
    stage = switch(made)
    sent = made.clock.at
    with pytest.raises(Halt):
        stage(lambda: None)
    made.clock.at = sent + CANCEL_LIMIT + timedelta(seconds=1)
    shared = made.account._held()
    other = Holder("f" * 32 + "-other")
    shared.lease.take(other, shared.patience.tries(lambda: None), True, lambda: Halt("x"))
    real = OrderPath.cancel_row

    def settled_first(path, *args, **kwargs):
        # The holder's answer lands after the pass read the journal and before its take.
        (pending,) = made.view().pending_rows
        add(
            shared.journal,
            RowCancelAnswerEntry(pending.seq, "settled", "cancelled", b"{}", False, AT),
        )
        return real(path, *args, **kwargs)

    monkeypatch.setattr(OrderPath, "cancel_row", settled_first)
    with pytest.raises(Waiting) as waited:
        stage(lambda: None)
    assert waited.value.key == account_lease_key(ACCOUNT)
    assert not made.view().pending_rows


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
    (row,) = made.view().pending_rows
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
    assert pulled_step(row.entry.broker_order_id) in said
    # Past its deadline no sync runs, so the page promises none.
    assert "sync" not in said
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
    view = accepts(journal, RowCancelAnswerEntry(seq, "open", "pending", None, False, AT))
    assert [row.seq for row in view.pending_rows] == [seq]
    view = accepts(journal, RowCancelAnswerEntry(seq, "settled", "cancelled", b"{}", False, AT))
    first = view.through.seq
    view = accepts(journal, RowCancelAnswerEntry(seq, "settled", "again", b"{}", False, AT))
    assert view.rows_settled == {seq: first} and view.pending_rows == ()
    journal, _ = _folded("Acknowledged")
    refuses(journal, RowCancelAnswerEntry(2, "settled", "r", None, False, AT), "no row_cancel")


def test_the_initial_risk_reads_the_new_kinds() -> None:
    """Item 6: `journal/initial_risk.py` folds a journal holding both kinds."""
    from ithildinruntime.journal.initial_risk import positions

    journal, _ = _folded("Acknowledged")
    before = positions(journal)
    seq = add(journal, RowCancelEntry("x1", None, 2, 1, 2))
    add(journal, RowCancelAnswerEntry(seq, "settled", "cancelled", b"{}", False, AT))
    assert positions(journal) == before and len(before) == 1


# Round 1 of PR #336's review


def watch_lookups(monkeypatch) -> list[str]:
    """List each broker id the simulated broker is asked to look up."""
    real = SimulatedBroker.lookup
    asked: list[str] = []

    def lookup(self, broker_order_id):
        asked.append(broker_order_id)
        return real(self, broker_order_id)

    monkeypatch.setattr(SimulatedBroker, "lookup", lookup)
    return asked


def lost_request(made: SendWorld) -> str:
    """A row the journal does not hold whose cancel by its id never lands, and its id."""
    (foreign,) = planted(
        made, ForeignOrder(USO, Decimal(3)), cancels={"": CancelFault.LOSE_REQUEST}
    )
    return foreign


def lookups_fail(monkeypatch) -> None:
    def failed(self, broker_order_id):
        raise BrokerUnavailable("lookup", TimeoutError)

    monkeypatch.setattr(SimulatedBroker, "lookup", failed)


def test_a_row_a_read_that_did_not_come_whole_lists_is_cancelled(monkeypatch) -> None:
    """A missing page leaves rows out and changes none it lists, so each listed row is served."""
    made = resting()
    (foreign,) = planted(made, ForeignOrder(USO, Decimal(3)))
    pull(made)
    real = SimulatedBroker.open_orders
    monkeypatch.setattr(
        SimulatedBroker, "open_orders", lambda self: replace(real(self), whole=False)
    )
    calls = watch_cancels(monkeypatch)
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    assert foreign in calls
    assert [row.broker_order_id for row in rows_of(made)] == [foreign]
    assert "did not come whole" in halted.value.reason
    # Only a whole read says nothing rests, so the pull is not done.
    assert done_entries(made) == []


def test_a_new_pull_sends_no_cancel_while_one_by_the_brokers_id_is_pending(monkeypatch) -> None:
    made = resting()
    foreign = lost_request(made)
    lookups_fail(monkeypatch)
    pull(made, b'{"pulled": "first"}')
    with pytest.raises(Halt):
        switch(made)(lambda: None)
    (row,) = made.view().pending_rows
    calls = watch_cancels(monkeypatch)
    pull(made, b'{"pulled": "second"}')
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    assert foreign not in calls and len(rows_of(made)) == 1
    assert f"the kill switch's cancel of it by its id at entry {row.seq} is pending" in (
        halted.value.reason
    )
    # The order path rules it out under the lease, before the journal's fold would refuse it.
    assert "the journal refused" not in halted.value.reason


def test_a_cancel_by_client_order_id_waits_while_one_by_its_brokers_id_is_pending(
    monkeypatch,
) -> None:
    """An order in doubt whose row's cancel never landed, then acknowledged, gets no second one."""
    made = in_doubt(monkeypatch)
    made.faults = Faults(cancels={FIRST: CancelFault.LOSE_REQUEST})
    pull(made)
    stage = switch(made)
    with pytest.raises(Halt):
        stage(lambda: None)
    (row,) = made.view().pending_rows
    monkeypatch.undo()
    calls = watch_cancels(monkeypatch)
    with pytest.raises(Halt) as halted:
        stage(lambda: None)
    assert calls == []
    assert made.states()[FIRST] == "Acknowledged"
    assert f"at entry {row.seq} is pending, so no other cancel of it goes out" in (
        halted.value.reason
    )
    assert "the journal refused" not in halted.value.reason


def test_a_refused_cancel_by_its_id_counts_toward_the_orders_limit(monkeypatch) -> None:
    """#310 item 1: one count serves both kinds of cancel of one order in one pull."""
    made = in_doubt(monkeypatch)
    made.faults = Faults(cancels={FIRST: CancelFault.REFUSE})
    pull(made)
    stage = switch(made)
    with pytest.raises(Halt):
        stage(lambda: None)
    assert len(rows_of(made)) == 1
    monkeypatch.undo()
    calls = watch_cancels(monkeypatch)
    # The lookup now acknowledges the order, so its cancels go by client order id, until the
    # pull has sent it the limit, the cancel by its id among them.
    for _ in range(KILL_SWITCH_CANCELS):
        halted = passed(stage)
    assert calls == ["sim-o-1"] * (KILL_SWITCH_CANCELS - 1)
    assert isinstance(halted, Halt)
    assert f"the kill switch has sent {KILL_SWITCH_CANCELS} cancels of {FIRST}" in halted.reason
    # A new pull starts a count of its own, so the cancel by client order id goes out again.
    made.faults = Faults()
    pull(made, b'{"pulled": "again"}')
    assert switch(made)(lambda: None) is True
    assert calls == ["sim-o-1"] * KILL_SWITCH_CANCELS
    assert made.states()[FIRST] == "Cancelled"


def test_a_row_cancel_the_store_refuses_to_journal_is_never_sent(monkeypatch) -> None:
    made = resting()
    (foreign,) = planted(made, ForeignOrder(USO, Decimal(3)))
    pull(made)
    calls = watch_cancels(monkeypatch)
    failed = []

    def before(number: int, op: str, key: str) -> None:
        # Every journal write fails once both legs are cancelled, so the row's entry never lands.
        if op == "create" and key.startswith("journal/") and made.kinds().count("cancelled") == 2:
            failed.append(key)
            raise StoreUnavailable(key, "the store's own text")

    made.store.before = before
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    assert failed and foreign not in calls
    assert rows_of(made) == []
    assert "was not stored in the journal" in halted.value.reason


def test_a_row_cancel_whose_lease_is_lost_before_the_brokers_call_is_never_sent(
    monkeypatch,
) -> None:
    made = resting()
    (foreign,) = planted(made, ForeignOrder(USO, Decimal(3)))
    pull(made)
    calls = watch_cancels(monkeypatch)
    lease = account_lease_key(ACCOUNT)
    taken = []

    def after(number: int, op: str, key: str) -> None:
        # Another handler rewrites the lease once the row's cancel is journaled.
        if not taken and op == "create" and made.kinds()[-1:] == ["row_cancel"]:
            taken.append(key)
            held = json.loads(made.store.blobs[lease])
            made.store.put(lease, json.dumps({**held, "handler": "another-handler"}).encode())

    made.store.after = after
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    assert taken and foreign not in calls
    (answer,) = answers_of(made)
    assert answer.outcome == "open" and answer.reason.startswith("it was not sent")
    assert f"the cancel of the broker's {foreign} by its id was not sent" in halted.value.reason


def test_an_answer_the_journal_does_not_take_is_kept_and_lands_later(monkeypatch) -> None:
    made = resting()
    (foreign,) = planted(made, ForeignOrder(USO, Decimal(3)))
    pull(made)
    calls = watch_cancels(monkeypatch)
    armed = [True]

    def before(number: int, op: str, key: str) -> None:
        # The journal stops taking writes once the row's cancel is journaled, before its answer.
        if armed[0] and op == "create" and key.startswith("journal/"):
            if made.kinds()[-1:] == ["row_cancel"]:
                raise StoreUnavailable(key, "the store's own text")

    made.store.before = before
    stage = switch(made)
    with pytest.raises(Halt):
        stage(lambda: None)
    assert calls.count(foreign) == 1
    assert answers_of(made) == []
    kept = made.account._held().unstored.names()
    assert any(f"the answer to the cancel of the broker's {foreign}" in one for one in kept), kept
    armed[0] = False
    lookups = watch_lookups(monkeypatch)
    assert stage(lambda: None) is True
    (answer,) = answers_of(made)
    assert answer.outcome == "settled" and calls.count(foreign) == 1
    # The kept answer landed, and no lookup stood in for it.
    assert foreign not in lookups
    assert made.account._held().unstored.names() == ()


def test_a_row_cancel_lost_after_a_refused_one_is_named_by_its_own_words(monkeypatch) -> None:
    """Round 2 of PR #366's review: only the newest cancel of an id decides it is no fault.

    The first pass's cancel by the broker's id is refused, which is no fault below the limit.
    The second is lost and its lookup shows the order working, so that cancel is pending, and
    its own words page beside the row the pass names.
    """
    made = resting()
    (foreign,) = planted(made, ForeignOrder(USO, Decimal(3)), cancels={"": CancelFault.REFUSE})
    pull(made)
    assert switch(made)(lambda: None) is False
    made.faults = Faults(cancels={"": CancelFault.LOSE_REQUEST})
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    assert f"the cancel of the broker's {foreign} by its id has no answer" in halted.value.reason


def test_a_journal_read_that_fails_after_a_row_refusal_leaves_the_next_row_going(
    monkeypatch,
) -> None:
    """Round 3 of PR #366's review: the read after a refused cancel by the broker's id joins the
    pass's faults, so the next row is still cancelled in the same pass."""
    made = resting()
    calls_before = made.log.calls
    made.faults = Faults(
        events={
            calls_before + 1: ForeignOrder(USO, Decimal(3)),
            calls_before + 2: ForeignOrder(USO, Decimal(4)),
        },
        cancels={"": CancelFault.REFUSE},
    )
    made.broker().open_orders()
    listed = made.broker().open_orders().orders
    rows = [row.broker_order_id for row in listed if row.client_order_id not in (FIRST, SECOND)]
    assert len(rows) == 2
    pull(made)
    real = made.account.view
    failed: list[bool] = []

    def view(report):
        if not failed and made.kinds()[-1:] == ["row_cancel_answer"]:
            failed.append(True)
            raise Halt("the journal could not be read: a probe")
        return real(report)

    monkeypatch.setattr(made.account, "view", view)
    calls = watch_cancels(monkeypatch)
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    assert failed
    assert all(calls.count(row) == 1 for row in rows)
    assert "the journal could not be read: a probe" in halted.value.reason
    assert "by its id was refused" in halted.value.reason
    assert "raised" not in halted.value.reason


def test_a_row_refusal_below_the_limit_still_names_what_its_call_joined(monkeypatch) -> None:
    """Round 3 of PR #366's review: a settle that fails inside the refused row cancel's call
    pages, though the refusal itself waits for the next pass."""
    from ithildinruntime.execution.order_path import OrderPath, Shared

    made = resting()
    planted(made, ForeignOrder(USO, Decimal(3)), cancels={"": CancelFault.REFUSE})
    pull(made)
    real_cancel, real_settle = OrderPath.cancel_row, Shared.settle
    armed: list[bool] = []

    def cancel_row(path, *args, **kwargs):
        armed.append(True)
        return real_cancel(path, *args, **kwargs)

    def settle(shared, report):
        if armed and armed.pop():
            raise Halt("the journal still does not take a probe's entry")
        return real_settle(shared, report)

    monkeypatch.setattr(OrderPath, "cancel_row", cancel_row)
    monkeypatch.setattr(Shared, "settle", settle)
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    assert "the journal still does not take a probe's entry" in halted.value.reason
    assert "by its id was refused" not in halted.value.reason


def test_a_kept_refusal_lands_though_no_lookup_can_stand_in_for_it(monkeypatch) -> None:
    """The broker still lists the row, so only the kept answer can say the broker refused."""
    made = resting()
    (foreign,) = planted(made, ForeignOrder(USO, Decimal(3)), cancels={"": CancelFault.REFUSE})
    pull(made)
    armed = [True]

    def before(number: int, op: str, key: str) -> None:
        if armed[0] and op == "create" and key.startswith("journal/"):
            if made.kinds()[-1:] == ["row_cancel"]:
                raise StoreUnavailable(key, "the store's own text")

    made.store.before = before
    stage = switch(made)
    with pytest.raises(Halt):
        stage(lambda: None)
    assert answers_of(made) == []
    armed[0] = False
    assert stage(lambda: None) is False
    # The kept refusal landed first, so the row's cancel was no longer pending and went again.
    answers = answers_of(made)
    assert [a.outcome for a in answers] == ["refused", "refused"]
    assert answers[0].answers == min(made.view().row_cancels)
    assert made.account._held().unstored.names() == ()


def test_one_answer_whose_append_lands_but_reads_as_failed_is_journaled_once(monkeypatch) -> None:
    made = resting()
    (foreign,) = planted(made, ForeignOrder(USO, Decimal(3)), cancels={"": CancelFault.REFUSE})
    pull(made)
    lost = []

    def after(number: int, op: str, key: str) -> None:
        # The answer lands, and its reply is lost once.
        if not lost and op == "create" and made.kinds()[-1:] == ["row_cancel_answer"]:
            lost.append(key)
            raise StoreUnavailable(key, "the store's own text")

    made.store.after = after
    calls = watch_cancels(monkeypatch)
    assert switch(made)(lambda: None) is False
    assert lost and calls.count(foreign) == 1
    assert [a.outcome for a in answers_of(made)] == ["refused"]
    # It is kept no more, so nothing names it as an answer the journal did not take.
    assert made.account._held().unstored.names() == ()


def test_no_done_is_journaled_while_a_cancel_by_the_brokers_id_is_pending(monkeypatch) -> None:
    """The broker no longer lists the row, and its lookup fails, so the cancel stays pending."""
    made = resting()
    foreign = lost_request(made)
    pull(made)
    stage = switch(made)
    with pytest.raises(Halt):
        stage(lambda: None)
    made.faults = Faults()
    sim = made.broker()
    sim.cancel(foreign)
    lookups_fail(monkeypatch)
    with pytest.raises(Halt) as halted:
        stage(lambda: None)
    assert done_entries(made) == []
    assert len(made.view().pending_rows) == 1
    assert f"the lookup of the broker's {foreign} failed" in halted.value.reason
    assert "is unsettled though the broker no longer lists it" in halted.value.reason


def test_a_row_under_a_platform_orders_client_id_and_another_broker_id_is_cancelled(
    monkeypatch,
) -> None:
    """A second order at the broker under a leg's own client order id is no leg of the journal."""
    made = resting()
    calls_before = made.log.calls
    made.faults = Faults(events={calls_before + 1: ForeignOrder(USO, Decimal(3), FIRST)})
    (foreign,) = [
        row.broker_order_id
        for row in made.broker().open_orders().orders
        if row.broker_order_id not in ("sim-o-1", "sim-o-2")
    ]
    pull(made)
    calls = watch_cancels(monkeypatch)
    assert switch(made)(lambda: None) is True
    assert foreign in calls
    assert [row.broker_order_id for row in rows_of(made)] == [foreign]


def test_the_sync_settles_a_pending_cancel_by_the_brokers_id_once_the_switch_is_released(
    monkeypatch,
) -> None:
    made = resting()
    foreign = lost_request(made)
    pull(made)
    with pytest.raises(Halt):
        switch(made)(lambda: None)
    made.faults = Faults()
    sim = made.broker()
    sim.cancel(foreign)
    made.store.blobs.pop(kill_switch_key(ACCOUNT))
    assert switch(made)(lambda: None) is True
    assert len(made.view().pending_rows) == 1
    made.recover()
    assert made.view().pending_rows == ()
    assert answers_of(made)[-1].outcome == "settled"


def test_a_late_page_of_a_row_of_an_order_in_doubt_says_so(monkeypatch) -> None:
    made = in_doubt(monkeypatch)
    made.faults = Faults(cancels={FIRST: CancelFault.LOSE_REQUEST})
    pull(made)
    stage = switch(made)
    with pytest.raises(Halt):
        stage(lambda: None)
    (row,) = made.view().pending_rows
    made.clock.at = row.at + CANCEL_LIMIT + timedelta(seconds=1)
    with pytest.raises(Overdue) as late:
        stage(lambda: None)
    ((_, reason),) = late.value.late
    assert f"the order {FIRST}, which the journal holds in doubt" in reason


@pytest.mark.parametrize("step", [0, 1])
def test_a_cancel_by_the_brokers_id_pages_from_its_own_entry(monkeypatch, step) -> None:
    """Sent 90 seconds after the decision, so a deadline counted from the decision fails."""
    made = resting()
    foreign = lost_request(made)
    pull(made)
    made.clock.at = made.clock.at + timedelta(seconds=90)
    sent = made.clock.at
    stage = switch(made)
    with pytest.raises(Halt):
        stage(lambda: None)
    (row,) = made.view().pending_rows
    assert row.at == sent and row.decision_at == DECIDED
    made.clock.at = sent + CANCEL_LIMIT + timedelta(microseconds=step)
    if not step:
        with pytest.raises(Halt):
            stage(lambda: None)
        return
    with pytest.raises(Overdue) as late:
        stage(lambda: None)
    ((scope, reason),) = late.value.late
    assert scope == f"row-{foreign}"
    assert f"deadline of {sent + CANCEL_LIMIT:%Y-%m-%d %H:%M:%S} UTC" in reason


@pytest.mark.parametrize("step", [0, 1])
def test_a_cancel_by_the_brokers_id_sent_near_the_cutoff_pages_at_the_cutoff(
    monkeypatch, step
) -> None:
    made = resting()
    lost_request(made)
    cutoff = DECIDED + timedelta(minutes=10)
    made.clock.at = cutoff - timedelta(minutes=1)
    pull(made)
    stage = switch(made)
    with pytest.raises(Halt):
        stage(lambda: None)
    made.clock.at = cutoff + timedelta(microseconds=step)
    if not step:
        with pytest.raises(Halt):
            stage(lambda: None)
        return
    with pytest.raises(Overdue) as late:
        stage(lambda: None)
    ((_, reason),) = late.value.late
    assert f"deadline of {cutoff:%Y-%m-%d %H:%M:%S} UTC" in reason


# The rule for an answer to a cancel by the broker's id


WHEN = datetime(2026, 11, 4, 20, 40, tzinfo=UTC)


def _copy(state: BrokerState, broker: str = "x1") -> BrokerOrder:
    return BrokerOrder(broker, None, USO, Decimal(3), Decimal(0), None, None, state, WHEN)


@pytest.mark.parametrize(
    ("answer", "error", "lookup", "outcome", "lost", "words"),
    [
        (
            Ack(Outcome.ACCEPTED, "x1", _copy(BrokerState.CANCELLED), b"{}", WHEN),
            None,
            False,
            "settled",
            False,
            "found it cancelled",
        ),
        (
            Ack(Outcome.REJECTED, "x1", _copy(BrokerState.EXPIRED), b"{}", WHEN),
            None,
            False,
            "settled",
            False,
            "found it expired",
        ),
        (
            Ack(Outcome.ACCEPTED, "x1", _copy(BrokerState.FILLED), b"{}", WHEN),
            None,
            False,
            "settled",
            False,
            "found it filled",
        ),
        (
            Ack(Outcome.ACCEPTED, "x1", _copy(BrokerState.REJECTED), b"{}", WHEN),
            None,
            True,
            "settled",
            False,
            "found it rejected",
        ),
        (
            Ack(Outcome.REJECTED, "x1", _copy(BrokerState.WORKING), b"{}", WHEN),
            None,
            False,
            "refused",
            False,
            "was refused",
        ),
        (
            Ack(Outcome.REJECTED, "x1", _copy(BrokerState.WORKING), b"{}", WHEN),
            None,
            True,
            "open",
            False,
            "found it working",
        ),
        (
            Ack(Outcome.ACCEPTED, "x1", _copy(BrokerState.WORKING), b"{}", WHEN),
            None,
            False,
            "open",
            False,
            "so the cancel is pending",
        ),
        (
            Ack(Outcome.ACCEPTED, "x1", _copy(BrokerState.PENDING_CANCEL), b"{}", WHEN),
            None,
            False,
            "open",
            False,
            "found it pending_cancel",
        ),
        (
            Ack(Outcome.ACCEPTED, "x1", None, b"{}", WHEN),
            None,
            False,
            "open",
            False,
            "taken with no copy",
        ),
        (
            Ack(Outcome.REJECTED, None, None, b"{}", WHEN),
            None,
            False,
            "open",
            False,
            "refused with no copy",
        ),
        (
            Ack(Outcome.NOT_FOUND, None, None, b"{}", WHEN),
            None,
            False,
            "open",
            False,
            "no such order",
        ),
        (
            Ack(Outcome.ACCEPTED, "x1", _copy(BrokerState.CANCELLED, "x2"), b"{}", WHEN),
            None,
            False,
            "open",
            False,
            "a copy of another order",
        ),
        (
            Ack(Outcome.ACCEPTED, "x1", _copy(BrokerState.UNKNOWN), b"{}", WHEN),
            None,
            False,
            "open",
            False,
            "a copy that says unknown",
        ),
        (None, "TimeoutError", False, "open", True, "has no answer"),
        ("not an ack", None, False, "open", True, "the broker gave a str"),
        (
            Ack(Outcome.ACCEPTED, "x1", _copy(BrokerState.CANCELLED), b"x" * RAW_LIMIT, WHEN),
            None,
            False,
            "settled",
            False,
            "found it cancelled",
        ),
        (
            Ack(Outcome.ACCEPTED, "x1", _copy(BrokerState.CANCELLED), b"x" * (RAW_LIMIT + 1), WHEN),
            None,
            False,
            "open",
            True,
            f"longer than {RAW_LIMIT} bytes",
        ),
    ],
)
def test_each_answer_to_a_cancel_by_the_brokers_id_comes_to_its_outcome(
    answer, error, lookup, outcome, lost, words
) -> None:
    record, said, was_lost = row_answer("x1", 9, answer, error, WHEN, lookup=lookup)
    assert (record.outcome, was_lost) == (outcome, lost)
    assert words in said and record.answers == 9


def test_an_answer_whose_outcome_settles_nothing_is_lost() -> None:
    odd = [o for o in Outcome if o not in (Outcome.ACCEPTED, Outcome.REJECTED, Outcome.NOT_FOUND)]
    for one in odd:
        record, _, lost = row_answer("x1", 9, Ack(one, "x1", None, b"{}", WHEN), None, WHEN)
        assert (record.outcome, lost) == ("open", True), one


# The fold's bounds


@pytest.mark.parametrize(
    ("record", "words"),
    [
        (RowCancelEntry("x1", None, 0, 1, 2), "names entry 0, which no journal holds"),
        (RowCancelEntry("x1", None, 2, 0, 2), "names the attempt 0"),
        (RowCancelEntry("x1", None, 2, 1, 0), "names entry 0 as its cause"),
        (RowCancelEntry("not an id!", None, 2, 1, 2), "the broker's order id is not a broker's id"),
        (RowCancelAnswerEntry(0, "open", "r", None, False, AT), "answers entry 0"),
        (RowCancelAnswerEntry(9, "maybe", "r", None, False, AT), "its outcome is none of"),
    ],
)
def test_each_bound_of_the_two_kinds_is_refused(record, words) -> None:
    assert any(words in one for one in past_bounds(record)), past_bounds(record)


def test_the_fold_refuses_a_cause_that_is_the_entry_itself() -> None:
    journal, _ = _folded("Acknowledged")
    seq = journal.view().through.seq + 1
    refuses(journal, RowCancelEntry("x1", None, 2, 1, seq), f"names entry {seq} as its cause")


def test_the_fold_refuses_a_second_cancel_of_an_id_whose_cancel_is_pending() -> None:
    journal, _ = _folded("Acknowledged")
    seq = accepts(journal, RowCancelEntry("x1", None, 2, 1, 2)).through.seq
    refuses(journal, RowCancelEntry("x1", None, 2, 2, 2), f"while its cancel at entry {seq}")


def test_the_fold_lets_a_refused_cancel_by_the_brokers_id_be_sent_again() -> None:
    journal, _ = _folded("Acknowledged")
    seq = accepts(journal, RowCancelEntry("x1", None, 2, 1, 2)).through.seq
    view = accepts(journal, RowCancelAnswerEntry(seq, "refused", "no", b"{}", False, AT))
    assert view.pending_rows == () and view.rows_refused == {seq: seq + 1}
    accepts(journal, RowCancelEntry("x1", None, 2, 2, 2))


def test_the_fold_refuses_a_cancel_by_client_order_id_while_its_brokers_id_is_pending() -> None:
    """An order in doubt whose row was cancelled by its id, then acknowledged under that id."""
    journal, name = _folded("InDoubt")
    seq = accepts(journal, RowCancelEntry("b1", name, 2, 1, 2)).through.seq
    accepts(journal, AckEntry(name, "b1", b"{}", False, AT))
    refuses(
        journal,
        CancelEntry(name, "b1", 1, 2),
        f"while the cancel by its broker's id at entry {seq}",
    )


def test_a_row_whose_cancel_never_reached_its_entry_is_named(monkeypatch) -> None:
    from ithildinruntime.execution.order_path import OrderPath

    made = resting()
    (foreign,) = planted(made, ForeignOrder(USO, Decimal(3)))
    pull(made)

    def broken(self, *args, **kwargs):
        raise RuntimeError("before its entry")

    monkeypatch.setattr(OrderPath, "cancel_row", broken)
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    said = halted.value.reason
    assert f"the cancel of the broker's {foreign} raised RuntimeError" in said
    assert f"its order {foreign}, which the journal does not hold, and no cancel of it" in said


def test_a_row_cancel_that_is_the_first_take_of_a_dead_holders_lease_journals_the_takeover(
    monkeypatch,
) -> None:
    made = resting()
    pull(made, b'{"pulled": "first"}')
    assert switch(made)(lambda: None) is True
    (foreign,) = planted(made, ForeignOrder(USO, Decimal(3)))
    shared = made.account._held()
    other = Holder("f" * 32 + "-dead")
    now = made.clock.at
    made.clock.at = now - timedelta(seconds=40)
    shared.lease.take(other, shared.patience.tries(lambda: None), True, lambda: Halt("x"))
    made.clock.at = now
    pull(made, b'{"pulled": "second"}')
    calls = watch_cancels(monkeypatch)
    assert switch(made)(lambda: None) is True
    assert calls == [foreign]
    kinds = made.kinds()
    assert "takeover" in kinds and kinds.index("takeover") < kinds.index("row_cancel")
    # Its list, which the broker cannot give again, is filed under the pass's own run.
    (took,) = [e for e in entries(made) if isinstance(e, TakeoverEntry)][-1:]
    assert took.orders.key.startswith(f"runs/{DEPLOYMENT}/{made.run}/execution/takeovers/")


@pytest.mark.parametrize("fault", [False, True], ids=["no fault", "a failed settle"])
def test_a_row_cancel_that_finds_the_lease_held_waits_and_pages_a_fault_met_before(
    monkeypatch, fault
) -> None:
    """#327 item 1: a take for a cancel by the broker's id that finds the lease held ends the
    pass with the wait, and a fault the pass met before it pages beside the wait."""
    from ithildinruntime.core import Waiting
    from ithildinruntime.execution.account import Account

    made = resting()
    pull(made, b'{"pulled": "first"}')
    assert switch(made)(lambda: None) is True
    planted(made, ForeignOrder(USO, Decimal(3)))
    shared = made.account._held()
    other = Holder("f" * 32 + "-other")
    taken = shared.lease.take(other, shared.patience.tries(lambda: None), True, lambda: Halt("x"))
    pull(made, b'{"pulled": "second"}')
    if fault:

        def owed(self, report, *, stop=False):
            raise Halt("an answer the journal owes was not stored")

        monkeypatch.setattr(Account, "settle", owed)
    calls = watch_cancels(monkeypatch)
    if not fault:
        with pytest.raises(Waiting) as waits:
            switch(made)(lambda: None)
        waited = waits.value
    else:
        with pytest.raises(Overdue) as overdue:
            switch(made)(lambda: None)
        assert overdue.value.late == ()
        said = overdue.value.fault
        assert said is not None
        assert said.startswith("the kill switch's cancels are not done: ")
        assert "an answer the journal owes was not stored" in said
        assert said.endswith("leave the kill switch pulled")
        waited = overdue.value.waiting
        assert waited is not None
    assert waited.key == account_lease_key(ACCOUNT)
    assert waited.taken == taken.held.lease.taken
    assert calls == [] and rows_of(made) == []


def test_an_answer_the_store_refuses_once_lands_on_the_retry_and_pages_once(monkeypatch) -> None:
    made = resting()
    (foreign,) = planted(made, ForeignOrder(USO, Decimal(3)))
    pull(made)
    refused = []

    def before(number: int, op: str, key: str) -> None:
        # The first write of the answer fails, and the retry lands.
        if not refused and op == "create" and key.startswith("journal/"):
            if made.kinds()[-1:] != ["row_cancel"]:
                return
            refused.append(key)
            raise StoreUnavailable(key, "the store's own text")

    made.store.before = before
    assert switch(made)(lambda: None) is True
    seq = next(iter(made.view().row_cancels))
    assert refused and [a.outcome for a in answers_of(made)] == ["settled"]
    scoped = [a for a in made.alarms.alarms if f":row-cancel-{seq}:" in a.cause]
    assert len(scoped) == 1
    assert scoped[0].reason.startswith(
        f"account {ACCOUNT}: the journal did not take it (StoreUnavailable): the answer to the "
        f"cancel of the broker's {foreign} by its id at entry {seq}, which says: found it cancelled"
    ), scoped[0].reason
    # It names the broker's id and what the answer says, since the journal may not be readable.
    assert f"the cancel of the broker's {foreign} by its id at entry {seq}" in scoped[0].reason
    assert "found it cancelled" in scoped[0].reason


def test_a_read_that_did_not_come_whole_looks_up_no_pending_row_it_leaves_out(
    monkeypatch,
) -> None:
    """A row missing from a partial read may sit on a page the broker did not send."""
    made = resting()
    foreign = lost_request(made)
    pull(made)
    stage = switch(made)
    with pytest.raises(Halt):
        stage(lambda: None)
    real = SimulatedBroker.open_orders
    monkeypatch.setattr(
        SimulatedBroker, "open_orders", lambda self: replace(real(self), orders=(), whole=False)
    )
    lookups = watch_lookups(monkeypatch)
    with pytest.raises(Halt) as halted:
        stage(lambda: None)
    assert foreign not in lookups
    assert "no longer lists" not in halted.value.reason
    assert len(made.view().pending_rows) == 1


@pytest.mark.parametrize("case", ["absent", "takeover fails"])
def test_a_row_cancel_goes_out_on_an_absent_lease_and_under_a_failed_takeover(
    monkeypatch, case
) -> None:
    """As a cancel by client order id does, so no lease fault stops the kill switch's cancel."""
    made = resting()
    pull(made, b'{"pulled": "first"}')
    assert switch(made)(lambda: None) is True
    (foreign,) = planted(made, ForeignOrder(USO, Decimal(3)))
    made.store.drop(account_lease_key(ACCOUNT))
    if case == "takeover fails":

        def orders(self, since):
            raise BrokerUnavailable("orders", TimeoutError)

        monkeypatch.setattr(SimulatedBroker, "orders", orders)
    pull(made, b'{"pulled": "second"}')
    calls = watch_cancels(monkeypatch)
    # The lease's own alarm pages its fault, and the cancel goes out and settles.
    assert switch(made)(lambda: None) is True
    assert calls == [foreign]
    assert [row.broker_order_id for row in rows_of(made)] == [foreign]
    kinds = made.kinds()
    if case == "absent":
        assert kinds.index("takeover") < kinds.index("row_cancel")
    else:
        assert "takeover" not in kinds[kinds.index("switch_done") :]


def test_pulling_the_switch_again_settles_a_cancel_by_the_brokers_id_past_its_deadline(
    monkeypatch,
) -> None:
    """The route the unsettled-cancel page gives once the switch was released, past the deadline."""
    made = resting()
    foreign = lost_request(made)
    pull(made, b'{"pulled": "first"}')
    with pytest.raises(Halt):
        switch(made)(lambda: None)
    (row,) = made.view().pending_rows
    made.store.blobs.pop(kill_switch_key(ACCOUNT))
    assert switch(made)(lambda: None) is True
    made.clock.at = row.at + CANCEL_LIMIT + timedelta(seconds=30)
    made.faults = Faults()
    sim = made.broker()
    sim.cancel(foreign)
    pull(made, b'{"pulled": "second"}')
    calls = watch_cancels(monkeypatch)
    assert switch(made)(lambda: None) is True
    assert calls == [] and made.view().pending_rows == ()
    assert answers_of(made)[-1].outcome == "settled"


def test_a_kept_reply_lands_beside_a_lookups_answer_that_settled_the_cancel_first(
    monkeypatch,
) -> None:
    """Each is a message of the broker's, so neither stands in for the other."""
    made = resting()
    (foreign,) = planted(made, ForeignOrder(USO, Decimal(3)))
    pull(made)
    armed = [True]

    def before(number: int, op: str, key: str) -> None:
        if armed[0] and op == "create" and key.startswith("journal/"):
            if made.kinds()[-1:] == ["row_cancel"]:
                raise StoreUnavailable(key, "the store's own text")

    made.store.before = before
    with pytest.raises(Halt):
        switch(made)(lambda: None)
    shared = made.account._held()
    # What is kept names the broker's id, which the page for it gives.
    assert any(f"the broker's {foreign}" in one for one in shared.unstored.names())
    (kept,) = [record for record, _ in shared.unstored._rows]
    armed[0] = False
    # A lookup's settled answer lands first, as another instance's pass would journal it.
    other = replace(
        kept, raw=b'{"lookup": true}', received_at=kept.received_at + timedelta(seconds=5)
    )
    journal = shared.unstored._journal
    journal.record(journal.view(), other, other.received_at)
    shared.unstored.settle(lambda: None)
    assert answers_of(made) == [other, kept]
    assert shared.unstored.names() == ()


def test_a_kept_answer_the_journal_still_refuses_halts_the_next_settle(monkeypatch) -> None:
    """While the broker's answer is held only in memory, each settle halts, as every send's does."""
    made = resting()
    (foreign,) = planted(made, ForeignOrder(USO, Decimal(3)))
    pull(made)

    def before(number: int, op: str, key: str) -> None:
        if op == "create" and key.startswith("journal/") and made.kinds()[-1:] == ["row_cancel"]:
            raise StoreUnavailable(key, "the store's own text")

    made.store.before = before
    with pytest.raises(Halt):
        switch(made)(lambda: None)
    with pytest.raises(Halt) as halted:
        made.account._held().settle(lambda: None)
    said = halted.value.reason
    assert said.startswith("the journal still does not take it (StoreUnavailable): the answer")
    assert f"the cancel of the broker's {foreign} by its id" in said


def test_a_kept_answer_another_thread_lands_first_is_journaled_once(monkeypatch) -> None:
    """A decision thread's settle runs between the answer's keeping and its first try."""
    from ithildinruntime.execution.order_path import Unstored

    made = resting()
    planted(made, ForeignOrder(USO, Decimal(3)))
    pull(made)
    real = Unstored._store_row

    def store_row(self, record, report, once=False):
        if once:
            self.settle(lambda: None)
        return real(self, record, report, once)

    monkeypatch.setattr(Unstored, "_store_row", store_row)
    assert switch(made)(lambda: None) is True
    assert len(answers_of(made)) == 1


def test_an_answer_the_journal_refuses_on_every_try_halts_the_pass_naming_it(monkeypatch) -> None:
    """Only the answer's appends fail, so the pass goes on and reports the halt in its words."""
    from ithildinruntime.journal import Journal

    made = resting()
    (foreign,) = planted(made, ForeignOrder(USO, Decimal(3)))
    pull(made)
    real = Journal.record

    def record(self, view, entry, at):
        if isinstance(entry, RowCancelAnswerEntry):
            raise StoreUnavailable("journal/answer", "the store's own text")
        return real(self, view, entry, at)

    monkeypatch.setattr(Journal, "record", record)
    with pytest.raises(Halt) as halted:
        switch(made)(lambda: None)
    said = halted.value.reason
    assert (
        "the journal did not take it (StoreUnavailable): the answer to the cancel of the broker's "
        f"{foreign} by its id at entry" in said
    )
    assert "It is kept and tried again before the next send" in said
