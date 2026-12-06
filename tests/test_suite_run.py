"""A contract-suite run the owner starts by hand on paper, on the simulated broker.

Each test's number is the item of #542's "Done when" it shows. A day here is
paper's first-order day: the session's real recover and send stages decide at
close−20 with the strategy switched off, and the run then sends, cancels or
sells through `OrderPath`.
"""

from __future__ import annotations

import io
import json
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from fnmatch import fnmatch

import pytest

from ithildinruntime.core import (
    CANCEL_LIMIT,
    SUITE,
    Halt,
    Mode,
    OrderIntent,
    OrderState,
    OrderType,
    TimeInForce,
    cancel_deadline,
    off_switch_key,
    order_id,
    parse_strategy,
    suite_record_key,
    to_utc,
)
from ithildinruntime.execution import switch
from ithildinruntime.execution.brokers.faults import (
    CancelFault,
    Faults,
    OrderFault,
    ReadFault,
)
from ithildinruntime.journal import Journal, SuiteEndEntry, record_of
from ithildinruntime.runtime import suite as command
from ithildinruntime.runtime.suite import CANCEL_AT, SEND_BY, Suite
from tests.support.send_world import CHAN, SendWorld
from tests.support.sim_world import (
    ACCOUNT,
    DEPLOYMENT,
    FULL,
    GLD,
    TABLE,
    USO,
    Plain,
    after,
    close_of,
)

# A session before the first-order day, so the day's snapshot holds a bar of each instrument.
DAYS = [TABLE.before(FULL).day, FULL, after(FULL), after(FULL, 2)]
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(DAYS)}, USO: {day: 20 for day in DAYS}}
DECIDED = close_of(FULL) - timedelta(minutes=20)
# The run starts a few seconds after the session's decision, as the owner's start would.
STARTED = DECIDED + timedelta(seconds=4)
ID = order_id(SUITE, STARTED, 1)
MOC = (OrderType.MARKET_ON_CLOSE, TimeInForce.CLS)
LOOKUP = ReadFault.FAILS


def world(faults: Faults | None = None) -> SendWorld:
    made = SendWorld(CLOSES, faults=faults or Faults(), mode=Mode.PAPER)
    made.store.put(off_switch_key(ACCOUNT, CHAN), b"off")
    return made


def decided(made: SendWorld, day=FULL) -> None:
    """The session's own decision at close−20, with every strategy off."""
    made.ready(close_of(day) - timedelta(minutes=20))
    result = made.send_stage()
    assert result.halt is None, result.halt.reason


def suite(made: SendWorld, mode: Mode = Mode.PAPER, out: io.StringIO | None = None) -> Suite:
    made.clock.moves = True
    return Suite(
        mode=mode,
        account=made.fresh_account(),
        brokers=lambda at: made.broker(),
        paged=lambda page: made.broker(),
        storage=made.storage(),
        clock=made.clock,  # type: ignore[arg-type]
        sleep=made.clock.wait,
        deployment=DEPLOYMENT,
        run=made.run,
        strategies=made.strategies,
        out=out or io.StringIO(),
    )


def bought(made: SendWorld) -> int:
    decided(made)
    made.clock.at = STARTED
    return suite(made).order("buy")


def entries(made: SendWorld) -> list[object]:
    return [record_of(entry) for entry in Journal(Plain(made.store.blobs), ACCOUNT).read()]


def records(made: SendWorld, started: datetime = STARTED) -> list[dict]:
    prefix = suite_record_key(DEPLOYMENT, made.run, started, 1, "x").rpartition("/")[0] + "/"
    return [
        json.loads(data)
        for key, data in sorted(made.store.blobs.items())
        if key.startswith(prefix) and not key.rpartition("/")[2].startswith("lookup-")
    ]


# 1. A run's order is journaled, approved by the gate, sent, cancelled and settled


def test_1_a_buy_goes_through_the_order_path_and_is_cancelled_at_close_13() -> None:
    made = world()
    assert bought(made) == 0
    view = made.view()
    ((run, entry),) = view.suites.items()
    assert entry.started_at == STARTED and entry.stress == CHAN
    assert view.orders[ID].state is OrderState.CANCELLED
    assert view.suite_ends == {run: max(view.suite_ends.values())}
    kinds = made.kinds(made.before)
    assert kinds[kinds.index("suite") :] == [
        "suite",
        "intent",
        "verdict",
        "sending",
        "ack",
        "cancel",
        "cancelled",
        "suite_end",
    ]
    steps = [r["step"] for r in records(made)]
    assert steps == ["start", "send", "listed", "lookup", "cancel", "settled", "lists", "end"]
    cancel = records(made)[4]
    assert datetime.fromisoformat(cancel["at"]) >= close_of(FULL) - timedelta(minutes=13)


def test_1_every_blob_the_run_writes_is_where_papers_execution_role_may_create_one() -> None:
    made = world()
    decided(made)
    made.clock.at = STARTED
    before = set(made.store.blobs)
    assert suite(made).order("buy") == 0
    written = sorted(set(made.store.blobs) - before)
    # Paper's execution role may create blobs under its stages' folders, the journal and the
    # account's lease, as its pinned policy in infra/modules/bootstrap/tests/policies/paper
    # says with paper's names. The simulated broker's log stands in for Alpaca's account.
    allowed = (
        f"runs/{DEPLOYMENT}/*/execution/*",
        f"journal/{ACCOUNT}/*",
        f"leases/accounts/{ACCOUNT}.json",
        f"sim/{ACCOUNT}/*",
    )
    assert written and all(any(fnmatch(key, rule) for rule in allowed) for key in written)
    assert any("/execution/suite/" in key for key in written)


# 2. Its fill lands in no strategy's book, and 7. the next session plans with no halt


def test_2_and_7_a_fill_stays_out_of_every_strategys_book_and_the_next_day_plans() -> None:
    # The broker refuses the cancel, so the order fills at the close, as paper's may on receipt.
    made = world(Faults(cancels={ID: CancelFault.REFUSE}))
    assert bought(made) == 0
    assert made.view().orders[ID].state is OrderState.ACKNOWLEDGED
    # The next session's real recover reads the fill, reconciles and plans, with no halt.
    decided(made, after(FULL))
    view = made.view()
    assert view.orders[ID].state is OrderState.FILLED
    book, whole = view.book, view.account_book
    assert SUITE not in book.positions_by_strategy
    assert not any(GLD in held for held in book.positions_by_strategy.values())
    assert whole.positions_by_strategy[SUITE] == {GLD: Decimal(1)}
    assert whole.cash == book.cash - Decimal(100 + 1)
    # A sale the session after sells it at the close, and the session after that agrees.
    made.clock.at = close_of(after(FULL)) - timedelta(minutes=20, seconds=-4)
    assert suite(made).order("sell") == 0
    (sold,) = [o for o in made.view().live.values() if o.intent.strategy == SUITE]
    assert sold.intent.qty == Decimal(-1)
    decided(made, after(FULL, 2))
    assert made.view().account_book.positions_by_strategy.get(SUITE, {}) == {}


def test_2_a_decision_entry_that_plans_a_suite_order_halts_the_fold() -> None:
    made = world()
    decided(made)
    ((_, entry),) = made.view().decisions.items()
    later = entry.decision_at + timedelta(seconds=1)
    planned = OrderIntent(order_id(SUITE, later, 1), SUITE, GLD, Decimal(1), *MOC)
    with pytest.raises(Halt, match="only a suite entry plans"):
        made._record(replace(entry, decision_at=later, orders=(planned,)))


# 3. A suite order in doubt halts the account


def test_3_a_suite_order_in_doubt_halts_the_next_decision_and_the_run_ends_with_no_end() -> None:
    made = world(Faults(orders={ID: OrderFault.LOSE_ANSWER}))
    assert bought(made) == 1
    view = made.view()
    assert view.orders[ID].state is OrderState.IN_DOUBT
    assert not view.suite_ends
    assert view.account_book.in_doubt == (GLD,) and view.book.in_doubt == ()
    made.prepare(close_of(after(FULL)) - timedelta(minutes=20))
    result = made.recover()
    # The broker's order and its fill are the run's, which the journal holds in doubt.
    assert result.halt is not None and f"while the order {ID} may be with the broker" in (
        result.halt.reason
    )


def test_3_a_suite_cancel_left_pending_reaches_the_kill_switchs_page_past_its_deadline() -> None:
    # The cancel lands and nothing confirms it, so the run waits out its limit and ends failed.
    made = world(Faults(cancels={ID: CancelFault.LOSE_CONFIRMATION}))
    assert bought(made) == 1
    view = made.view()
    held = view.orders[ID]
    assert held.state is OrderState.CANCEL_SENT and held.cancel_at is not None
    deadline = cancel_deadline(held.cancel_at, DECIDED)
    assert deadline == to_utc(FULL, CANCEL_AT) + CANCEL_LIMIT
    assert switch._late(view, deadline, str) == ()
    ((name, page),) = switch._late(view, deadline + timedelta(microseconds=1), str)
    assert name == ID and f"past its deadline of {deadline:%Y-%m-%d %H:%M:%S} UTC" in page


# 4. A second run refuses while the first has no clean-shutdown record


def test_4_a_second_run_refuses_until_the_first_is_released_and_a_release_journals_once() -> None:
    made = world(Faults(orders={ID: OrderFault.LOSE_ANSWER}))
    assert bought(made) == 1
    (run,) = made.view().suites
    made.clock.at = close_of(after(FULL)) - timedelta(minutes=19)
    out = io.StringIO()
    assert suite(made, out=out).order("buy") == 2
    assert f"run {run} has no record of its end" in out.getvalue()
    assert len(made.view().suites) == 1
    # The release looks the order up, which the broker holds working, and ends the run once.
    assert suite(made).release(run, "the run's order was looked up and is working") == 0
    assert suite(made).release(run, "again") == 0
    view = made.view()
    assert view.orders[ID].state is OrderState.ACKNOWLEDGED
    ends = [r for r in entries(made) if isinstance(r, SuiteEndEntry)]
    assert ends == [SuiteEndEntry(run, True, "the run's order was looked up and is working")]


def test_4_a_release_of_a_run_whose_order_stays_unsettled_journals_nothing() -> None:
    # Every read of the order list fails, so the order in doubt is never found.
    reads = {("orders", n): LOOKUP for n in range(1, 20)}
    made = world(Faults(orders={ID: OrderFault.LOSE_ANSWER}, reads=reads))
    assert bought(made) == 1
    (run,) = made.view().suites
    assert suite(made).release(run, "settled") == 1
    assert not made.view().suite_ends


# 5. The command refuses a non-paper account and a strategy switched on


@pytest.mark.parametrize("why", ["shadow", "on", "late", "none"])
def test_5_a_run_refuses_to_start_and_journals_nothing(why: str) -> None:
    made = world()
    decided(made)
    made.clock.at = STARTED
    mode = Mode.SHADOW if why == "shadow" else Mode.PAPER
    if why == "on":
        del made.store.blobs[off_switch_key(ACCOUNT, CHAN)]
    if why == "late":
        made.clock.at = to_utc(FULL, SEND_BY)
    before = made.kinds()
    out = io.StringIO()
    side = "sell" if why == "none" else "buy"
    assert suite(made, mode, out).order(side) == 2
    assert made.kinds() == before and made.submits() == []
    said = {
        "shadow": "the paper account's, not shadow's",
        "on": f"strategy {CHAN} is on",
        "late": "which has passed",
        "none": "no earlier run holds GLD",
    }[why]
    assert said in out.getvalue()


def test_5_a_strategy_switched_on_before_the_order_abandons_it_and_ends_the_run() -> None:
    made = world()
    decided(made)
    made.clock.at = STARTED
    key = off_switch_key(ACCOUNT, CHAN)

    def before(number: int, op: str, key_: str) -> None:
        # The switch goes on the moment the run is journaled.
        if "suite" in made.kinds()[-1:] and key in made.store.blobs:
            del made.store.blobs[key]

    made.store.before = before
    assert suite(made).order("buy") == 1
    made.store.before = None
    view = made.view()
    assert view.orders[ID].state is OrderState.ABANDONED and made.submits() == []
    assert len(view.suite_ends) == 1


def test_5_the_run_waits_for_the_sessions_decision_and_refuses_without_one() -> None:
    made = world()
    made.ready(DECIDED)
    made.clock.at = DECIDED - timedelta(minutes=30)
    out = io.StringIO()
    assert suite(made, out=out).order("buy") == 2
    assert "holds no decision of 2026-11-03" in out.getvalue()
    assert made.clock.at >= to_utc(FULL, SEND_BY)


# 6. A run whose worst loss cannot be computed sends nothing


def test_6_an_order_with_no_stress_record_behind_it_sends_nothing() -> None:
    made = world()
    decided(made)
    made.clock.at = STARTED
    other = parse_strategy("other", b'instruments = ["GLD"]\n')
    made.store.put(off_switch_key(ACCOUNT, "other"), b"off")
    run = suite(made)
    run._strategies = (other,)
    assert run.order("buy") == 1
    view = made.view()
    (entry,) = view.suites.values()
    assert entry.stress == "other"
    assert made.submits() == [] and view.orders[ID].state is not OrderState.ACKNOWLEDGED


# The command


class _Asked:
    """A run that records which step the command asked of it."""

    def __init__(self) -> None:
        self.asked: list[tuple[object, ...]] = []

    def order(self, side: str) -> int:
        self.asked.append(("order", side))
        return 0

    def pages(self, page: int) -> int:
        self.asked.append(("pages", page))
        return 0

    def release(self, run: int, reason: str) -> int:
        self.asked.append(("release", run, reason))
        return 0


def test_5_the_command_refuses_a_container_it_cannot_build_a_paper_run_in(monkeypatch) -> None:
    def built(out):
        raise ValueError("a contract-suite run is the paper account's, not shadow's")

    monkeypatch.setattr(command, "_built", built)
    out = io.StringIO()
    assert command.main(["buy"], out=out) == 2
    assert (
        out.getvalue()
        == "unrun: ValueError: a contract-suite run is the paper account's, not shadow's\n"
    )


def test_the_command_runs_the_step_it_names(monkeypatch) -> None:
    run = _Asked()
    monkeypatch.setattr(command, "_built", lambda out: (run, None))
    for argv in (["buy"], ["sell"], ["pages"], ["pages", "--page", "3"], ["release", "7", "done"]):
        assert command.main(argv) == 0
    # One row a page measures the paging once the account holds a bought and a sold order.
    assert run.asked == [
        ("order", "buy"),
        ("order", "sell"),
        ("pages", 1),
        ("pages", 3),
        ("release", 7, "done"),
    ]
