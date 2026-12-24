"""#580: the send stage looks up its own unanswered order for 2 minutes, and never sends it again.

An order whose answer never came, `Sending` or `InDoubt` in the journal, is
looked up through `OrderPath.settle` about every 30 seconds, inside one window
a stage that `execution/retrying.py` sets, with the account's lease free
between tries. These cases run the real send stage over the simulated broker,
whose `Late(calls=n)` fault gives no answer and lists the order only at the
`n`th call after its own. The fake clock's `wait` is the account's pause, and
`moves` makes it move the time too. Every figure is made up.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from ithildinruntime.adapters.clocks import HistoryClock
from ithildinruntime.core import (
    Ack,
    BlobRef,
    BrokerState,
    BrokerUnavailable,
    FoundOrder,
    Halt,
    OrderIntent,
    OrderLookup,
    OrderState,
    Outage,
    Outcome,
    Stopped,
    StoreUnavailable,
    account_halt_key,
    account_halts_prefix,
    cancel_cutoff,
    encode,
    kill_switch_key,
    load_sessions,
    order_id,
    sha256_of,
)
from ithildinruntime.execution import order_path, retrying
from ithildinruntime.execution.account import Account
from ithildinruntime.execution.alarms import CLAIM_WAIT_LONG
from ithildinruntime.execution.brokers.faults import CancelFault, Faults, Late, OrderFault
from ithildinruntime.execution.brokers.simulated import SimulatedBroker
from ithildinruntime.execution.latch import Latch
from ithildinruntime.execution.order_path import (
    LookupUnstored,
    OrderPath,
    Settled,
    StillInDoubt,
    Unstored,
)
from ithildinruntime.execution.retrying import (
    BOUND,
    CANCEL,
    CANCEL_BEFORE_CALL,
    FAILED,
    INTERVAL,
    MARGIN,
    PAUSE,
    SETTLE,
    STEP,
    TRIES,
    WINDOW,
    window_end,
)
from ithildinruntime.execution.send import POLL, WAITED_LONG, SendStage
from ithildinruntime.execution.switch import KillSwitch
from ithildinruntime.execution.sync import Keep
from ithildinruntime.journal import View
from tests.support import gates
from tests.support.fake_broker import accepted, copy, raising
from tests.support.order_world import NOW, World
from tests.support.recover_world import Polls, Waits
from tests.support.send_world import CHAN, ONE, TWO, SendWorld, strategy
from tests.support.sim_world import ACCOUNT, DEPLOYMENT, FULL, GLD, USO, after, close_of
from tests.support.stop_records import stops_of
from tests.support.watched_broker import watch_cancels, watch_submits

DAYS = [FULL, after(FULL)]
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(DAYS)}, USO: {day: 20 for day in DAYS}}
DECIDED = close_of(after(FULL)) - timedelta(minutes=20)
FIRST, SECOND = order_id(CHAN, DECIDED, 1), order_id(CHAN, DECIDED, 2)
SINGLE = {CHAN: {GLD: 3}}
PAIR = {CHAN: {GLD: 3, USO: -5}}


def world(
    faults: Faults,
    targets=SINGLE,
    *,
    at: datetime = DECIDED,
    moves: bool = False,
    other: str | None = None,
) -> SendWorld:
    """The send stage's world, with a second strategy named `other` beside Chan's where given."""
    more = (
        {}
        if other is None
        else {
            "strategies": (strategy(), strategy(other)),
            "others": (gates.constraints(strategy=other),),
        }
    )
    made = SendWorld(CLOSES, faults=faults, **more)
    made.ready(at, targets)
    made.clock.moves = moves
    return made


def us(n: int) -> timedelta:
    return timedelta(microseconds=n)


def lookups(made: SendWorld) -> int:
    """How many times the send stage listed the broker's orders, one per try."""
    return made.log.reads.get("orders", 0)


# A pair's in-doubt page: the rule that holds whatever cancel it cannot see, and what replaces it.
SAFE_RULE = (
    "Where the site shows any leg of the pair fully filled, leave the rest to fill and take no "
    "step there. Otherwise cancel each one still open at once"
)
# The page on a leg whose partner comes after it, which is never sent.
FIRST_LEG = "cancel it at once if it is open, a leg partly filled included"
REPLACED = "A later page that names the plan's orders replaces this step"


def in_doubt_pages(made: SendWorld) -> list[str]:
    return [a.reason for a in made.alarms.alarms if a.cause.startswith("execution.in-doubt:")]


# The figures, pinned by hand from the ruling on #578 and the call sequence #580 counts


def test_the_window_the_tries_and_the_bound_are_the_figures_the_issue_wrote() -> None:
    assert WINDOW == timedelta(minutes=2)
    assert (INTERVAL, PAUSE, TRIES) == (30.0, 10.0, 5)
    assert STEP == timedelta(seconds=20)
    assert (SETTLE, FAILED, CANCEL) == tuple(timedelta(seconds=s) for s in (160, 100, 140))
    assert MARGIN == timedelta(seconds=360)
    assert BOUND == timedelta(seconds=520)
    assert retrying.STOP_TIMEOUT == 530.0


def test_the_stages_bound_is_built_from_the_window_and_each_calls_deadline() -> None:
    """The figures the bound adds up, each tied to the constant it counts, so any that moves fails.

    One settle is two broker calls and six stored writes, as the supervisor's start counts
    it. The send stage's own failure is five steps and the cancel seven, five of them before
    its broker call. The bound sits past the run's halt on an order in doubt, inside the stop
    timeout of execution's loop and inside the supervisor's heartbeat grace.
    `test_each_route_of_a_pair_takes_the_steps_the_bound_counts_after_the_last_lookup`
    counts each route's calls after the last lookup by these estimates, which #620 states as
    lower bounds.
    """
    from ithildinruntime.core import IN_DOUBT_LIMIT
    from ithildinruntime.execution.brokers.alpaca import CALL_DEADLINE
    from ithildinruntime.runtime.entry import RETRY
    from ithildinruntime.runtime.supervisor.deadline import HEARTBEAT_GRACE

    call = timedelta(seconds=CALL_DEADLINE)
    assert STEP == call == RETRY.deadline
    assert SETTLE == 2 * call + 6 * RETRY.deadline
    assert (FAILED, CANCEL_BEFORE_CALL, CANCEL) == (5 * STEP, 5 * STEP, 7 * STEP)
    assert MARGIN == SETTLE + FAILED + CANCEL_BEFORE_CALL
    assert BOUND == WINDOW + SETTLE + FAILED + CANCEL == timedelta(seconds=520)
    assert IN_DOUBT_LIMIT == timedelta(minutes=5) < BOUND
    assert BOUND.total_seconds() < retrying.STOP_TIMEOUT
    assert BOUND < HEARTBEAT_GRACE


# The steps each call is counted as, `retrying`'s own estimates where it gives one. A settle is
# `SETTLE` and a cancel `CANCEL`. An abandon is two journal reads and two entries, and a hold one
# deadline over its reads and entry, then its blob and its page. A send's own steps are not
# counted. These are estimates, and #620 says what they leave out, such as storage's own retries.
_STEPS = {
    "read": 1,
    "page": 1,
    "settle": SETTLE // STEP,
    "abandon": 4,
    "cancel": CANCEL // STEP,
    "hold": 3,
    "send": 0,
}


class Log(list):
    """The calls' names in order, with `steps` each one's count from `_STEPS`."""

    def __init__(self) -> None:
        super().__init__()
        self.steps: list[int] = []


def logged_calls(monkeypatch) -> Log:
    """Each journal read, page, settle, abandon, cancel, send and hold the stage makes, in order.

    A call made inside another is not logged, so a read, page, settle, abandon, cancel or hold
    added after a route's last lookup moves the route test's count. A send, which counts none,
    a step added inside a call and a call added before the last lookup do not.
    """
    calls = Log()
    depth = {"in": 0}

    def log(real, name: str):
        def logged(self, *args, **kwargs):
            if depth["in"]:
                return real(self, *args, **kwargs)
            calls.append(name)
            calls.steps.append(_STEPS[name])
            depth["in"] += 1
            try:
                return real(self, *args, **kwargs)
            finally:
                depth["in"] -= 1

        return logged

    for owner, method, name in (
        (Account, "view", "read"),
        (Account, "alarm", "page"),
        (OrderPath, "settle", "settle"),
        (OrderPath, "abandon", "abandon"),
        (OrderPath, "cancel", "cancel"),
        (OrderPath, "send", "send"),
        (Account, "hold", "hold"),
    ):
        monkeypatch.setattr(owner, method, log(getattr(owner, method), name))
    return calls


def unread_after_last_try(monkeypatch, made_by: int = TRIES) -> None:
    """The journal's first read after try `made_by` fails, the stage's last by default.

    Every later read answers.
    """
    settle, view = OrderPath.settle, Account.view
    made = {"tries": 0, "failed": False}

    def counted(self, *args, **kwargs):
        made["tries"] += 1
        return settle(self, *args, **kwargs)

    def read(self, report, **asked):
        if made["tries"] == made_by and not made["failed"]:
            made["failed"] = True
            raise Halt("the journal could not be read")
        return view(self, report, **asked)

    monkeypatch.setattr(OrderPath, "settle", counted)
    monkeypatch.setattr(Account, "view", read)


def halted_on_last_try(monkeypatch) -> None:
    """The stage's last try of its lookups halts, after any earlier ones leave it in doubt."""
    real = OrderPath.settle
    made = {"tries": 0}

    def settle(self, name, *args, **kwargs):
        made["tries"] += 1
        if made["tries"] == TRIES:
            raise Halt("the lookup halted")
        return real(self, name, *args, **kwargs)

    monkeypatch.setattr(OrderPath, "settle", settle)


LATER = {**PAIR, gates.OTHER: {GLD: 2}}
CAN, IND, ACK, ABA = "Cancelled", "InDoubt", "Acknowledged", "Abandoned"


@dataclass(frozen=True)
class Route:
    """One route of a pair, the steps it takes after the last lookup and where it ends.

    `how` is `True` for a stop asked, `"halts"` for a last try that halts, `"unread"` for a
    read after try `unread` that fails, and `"moves"` for a clock the calls move. `before` is
    the steps before the cancel that keeps the pair whole, `states` each order's state in plan
    order, and `said` words the halt names.
    """

    faults: dict
    steps: int
    before: int
    states: tuple[str, ...]
    said: str
    targets: dict = field(default_factory=lambda: PAIR)
    shown: BrokerState | None = None
    how: object = False
    unread: int = TRIES


# The counts are as `logged_calls` gives them. Those at 12 are `FAILED`'s five steps and
# `CANCEL`'s seven, and each over 12 is #620's. So is the gate's refusal, whose send is not counted.
NO_LOOKUP = "No lookup settled it by"
ROUTES = {
    "the second leg never answers": Route({SECOND: Late(99)}, 12, 3, (CAN, IND), NO_LOOKUP),
    "the same, with a stop asked": Route(
        {SECOND: Late(99)}, 11, 2, (CAN, IND), NO_LOOKUP, how=True
    ),
    "the last try halts": Route(
        {SECOND: Late(99)}, 12, 3, (CAN, IND), "the lookup halted", how="halts"
    ),
    "a copy shows it cancelled": Route(
        {SECOND: Late(TRIES)},
        10,
        1,
        (CAN, ACK),
        "copy shows it cancelled",
        shown=BrokerState.CANCELLED,
    ),
    "the first leg settles, a stop asked": Route(
        {FIRST: Late(TRIES)}, 15, 6, (CAN, ABA), "sends no later order of its plan", how=True
    ),
    "a read after the last try fails": Route(
        {SECOND: Late(99)}, 12, 3, (CAN, IND), "the journal could not be read", how="unread"
    ),
    "a read fails once the first leg settled": Route(
        {FIRST: Late(2)}, 16, 7, (CAN, ABA), "the journal could not be read", how="unread", unread=2
    ),
    "an unmapped copy": Route(
        {SECOND: Late(TRIES)}, 17, 1, (CAN, CAN), "sim-o-2, is confirmed", shown=BrokerState.UNKNOWN
    ),
    "a later strategy's order": Route(
        {SECOND: Late(99)}, 17, 8, (CAN, IND, ABA), NO_LOOKUP, targets=LATER
    ),
    "both": Route(
        {SECOND: Late(TRIES)},
        22,
        6,
        (CAN, CAN, ABA),
        "sim-o-2, is confirmed",
        targets=LATER,
        shown=BrokerState.UNKNOWN,
    ),
    "the gate refuses the second leg": Route(
        {FIRST: Late(TRIES)}, 12, 3, (CAN, ABA), "quote cannot be read", how="moves"
    ),
    "a quote the lookups aged": Route(
        {FIRST: Late(2)}, 19, 10, (CAN, ABA), "a quote would not last its plan", how="moves"
    ),
}


@pytest.mark.parametrize("route", ROUTES.values(), ids=list(ROUTES))
def test_each_route_of_a_pair_takes_the_steps_the_bound_counts_after_the_last_lookup(
    monkeypatch, route: Route
) -> None:
    """Each call after the last `OrderPath.settle`, so a counted call added after it fails here.

    `_failed` reads again only after an abandon and `_kept_whole` only after a settle, so a
    pair's route takes `FAILED`'s five steps and `CANCEL`'s seven. The steps before the cancel
    are pinned too, so a step moved ahead of it fails. The gate's refusal sends no second
    `sending`, so its route leaves the refused send's own steps out, and #620 holds it.
    """
    if route.shown is not None:
        copied(monkeypatch, {SECOND: (route.shown, Decimal(0))})
    if route.how == "halts":
        halted_on_last_try(monkeypatch)
    if route.how == "unread":
        unread_after_last_try(monkeypatch, made_by=route.unread)
    calls = logged_calls(monkeypatch)
    other = None if route.targets is PAIR else gates.OTHER
    made = world(
        Faults(orders=route.faults), route.targets, moves=route.how == "moves", other=other
    )
    report = Waits()
    report.stopped = route.how is True
    result = made.send_stage(report=report)
    assert result.halt is not None and route.said in result.halt.reason
    assert tuple(made.states()[name] for name in sorted(made.states())) == route.states
    # No route looks its legs up more than `TRIES` times in all.
    assert calls.count("settle") <= TRIES
    last = len(calls) - 1 - calls[::-1].index("settle")
    after, steps = calls[last + 1 :], calls.steps[last + 1 :]
    assert sum(steps) == route.steps, list(zip(after, steps, strict=True))
    before = sum(steps[: after.index("cancel")])
    assert before == route.before, list(zip(after, steps, strict=True))
    # Where the route fits the bound, the cancel that keeps the pair whole reaches the broker
    # inside `MARGIN` of a window that ended at the cutoff less `MARGIN`.
    if route.steps * STEP <= FAILED + CANCEL and "send" not in after:
        assert SETTLE + before * STEP + CANCEL_BEFORE_CALL <= MARGIN


def test_a_read_that_fails_after_an_early_try_still_settles_and_keeps_the_pair_whole(
    monkeypatch,
) -> None:
    """With the window still open, the leg the failed read left in doubt is settled once more.

    The broker lists the second leg on the stage's second call, so that settle finds it working
    and the plan goes on with both legs, where skipping it would cancel the first leg.
    """
    unread_after_last_try(monkeypatch, made_by=1)
    made = world(Faults(orders={SECOND: Late(2)}), PAIR)
    made.send_stage()
    assert made.states() == {FIRST: ACK, SECOND: ACK}


@pytest.mark.parametrize("seconds", [30.5, 45, 60])
def test_a_read_that_fails_once_slow_lookups_left_no_room_for_a_try_settles_no_more(
    monkeypatch, seconds: float
) -> None:
    """Lookups of `seconds` each leave the window no room for a third try, and a read then fails.

    No further try could start, so `_kept_whole` does not settle the leg again and cancels the
    first leg. At 30.5 seconds the read fails 29 seconds before the window's end, so the next try
    would start one second past it. At 45 it fails at the window's end and at 60 past it.
    """
    made: dict = {}
    real = OrderPath.settle

    def slow(self, *args, **kwargs):
        try:
            return real(self, *args, **kwargs)
        finally:
            made["world"].clock.at += timedelta(seconds=seconds)

    monkeypatch.setattr(OrderPath, "settle", slow)
    unread_after_last_try(monkeypatch, made_by=2)
    calls = logged_calls(monkeypatch)
    made["world"] = world(Faults(orders={SECOND: Late(99)}), PAIR, moves=True)
    made["world"].send_stage()
    assert calls.count("settle") == 2
    assert made["world"].states() == {FIRST: CAN, SECOND: IND}


def test_a_read_that_fails_where_the_next_try_would_start_at_the_windows_end_settles_once_more(
    monkeypatch,
) -> None:
    """A try that starts exactly at the window's end is still allowed, so the leg is settled again.

    The broker lists the second leg on that settle, so the pair stays whole.
    """
    unread_after_last_try(monkeypatch, made_by=4)
    made = world(Faults(orders={SECOND: Late(5)}), PAIR, moves=True)
    made.send_stage()
    assert made.states() == {FIRST: ACK, SECOND: ACK}


def test_a_read_that_fails_before_a_leg_was_tried_leaves_it_its_one_settle(monkeypatch) -> None:
    """The first leg's lookups closed the window, and the read after the second send fails.

    No try of the second leg was made, so `_kept_whole` settles it once, finds it working and
    cancels nothing, where skipping that settle would cancel the first leg and leave it alone.
    """
    send, view = OrderPath.send, Account.view
    made_sends = {"sends": 0, "reads": 0, "failed": False}

    def counted(self, *args, **kwargs):
        made_sends["sends"] += 1
        return send(self, *args, **kwargs)

    def read(self, report, **asked):
        # The second read after the second send is the stage's first read of its lookups.
        made_sends["reads"] += made_sends["sends"] == 2
        if made_sends["reads"] == 2 and not made_sends["failed"]:
            made_sends["failed"] = True
            raise Halt("the journal could not be read")
        return view(self, report, **asked)

    monkeypatch.setattr(OrderPath, "send", counted)
    monkeypatch.setattr(Account, "view", read)
    calls = logged_calls(monkeypatch)
    made = world(Faults(orders={FIRST: Late(TRIES), SECOND: Late(1)}), PAIR)
    result = made.send_stage()
    assert made_sends["failed"]
    assert result.halt is not None and "the journal could not be read" in result.halt.reason
    assert made.states() == {FIRST: ACK, SECOND: ACK}
    assert "cancel" not in calls


def test_a_second_leg_sent_once_the_window_closed_takes_one_settle_and_fits_the_bound(
    monkeypatch,
) -> None:
    """The first leg's lookups end the window, so the second leg in doubt is settled once.

    Its own `sending` is the newest, and the log does not count its send's three steps after the
    `sending`: the broker's call, the answer's entry and the lease's release.
    """
    calls = logged_calls(monkeypatch)
    made = world(Faults(orders={FIRST: Late(TRIES), SECOND: Late(99)}), PAIR)
    made.send_stage()
    assert made.states() == {FIRST: "Cancelled", SECOND: "InDoubt"}
    sent = len(calls) - calls[::-1].index("send")
    after, steps = calls[sent:], calls.steps[sent:]
    assert after.count("settle") == 1
    counted = sum(steps)
    assert counted == 22, list(zip(after, steps, strict=True))
    assert (counted + 3) * STEP <= BOUND
    # Its cancel's broker call comes 21 steps after the `sending`, past `MARGIN`, as #620 holds.
    cancel = after.index("cancel")
    to_call = 3 + sum(steps[:cancel])
    assert to_call * STEP + CANCEL_BEFORE_CALL == timedelta(seconds=420) > MARGIN


@pytest.mark.parametrize("calls", [1, 2, TRIES])
def test_an_order_with_no_answer_is_found_on_a_later_try_and_never_sent_again(
    monkeypatch, calls: int
) -> None:
    asked = submitted(monkeypatch)
    made = world(Faults(orders={FIRST: Late(calls)}))
    result = made.send_stage()
    assert result.halt is None, result.halt.reason
    assert made.states() == {FIRST: "Acknowledged"}
    assert asked == [FIRST]
    # The fault lists the order at the `calls`th call after its own, one list read a try.
    assert lookups(made) == calls
    # Each pause is one of the account's, in steps under the 30 second heartbeat.
    assert all(0 < wait <= PAUSE for wait in made.clock.waits)
    assert sum(made.clock.waits) == INTERVAL * (calls - 1)
    # A retry that settles sends no page of the order in doubt.
    assert in_doubt_pages(made) == []


# What the tests below share


def submitted(monkeypatch) -> list[str]:
    """Each order id the simulated broker was asked to take, in the order it came."""
    asked: list[str] = []
    watch_submits(monkeypatch, before=lambda intent: asked.append(intent.client_order_id))
    return asked


def copied(monkeypatch, states: dict[str, tuple[BrokerState, Decimal]]) -> None:
    """The simulated broker's lookup of each named order, with its copy's state and fill moved."""
    real = SimulatedBroker.lookup

    def lookup(self: SimulatedBroker, broker_order_id: str) -> Ack:
        ack = real(self, broker_order_id)
        copy = ack.order
        if copy is None or copy.client_order_id not in states:
            return ack
        state, filled = states[copy.client_order_id]
        return replace(ack, order=replace(copy, state=state, filled=filled))

    monkeypatch.setattr(SimulatedBroker, "lookup", lookup)


def ids_at(at: datetime) -> tuple[str, str]:
    return order_id(CHAN, at, 1), order_id(CHAN, at, 2)


# The tries, their window and their cap


def test_the_cap_ends_the_tries_where_the_clock_stands_still_and_pages_once(monkeypatch) -> None:
    asked = submitted(monkeypatch)
    made = world(Faults(orders={FIRST: Late(TRIES + 1)}))
    result = made.send_stage()
    assert result.halt is not None
    assert made.states() == {FIRST: "InDoubt"}
    assert asked == [FIRST]
    assert lookups(made) == TRIES
    (page,) = in_doubt_pages(made)
    assert page.startswith(f"account sim-1: On the broker's site, look up {FIRST} to buy 3 GLD")
    assert "No lookup settled it by" in result.halt.reason


@pytest.mark.parametrize(("moved", "tries"), [(-1, TRIES), (0, TRIES), (1, TRIES - 1)])
def test_no_try_starts_after_two_minutes_from_the_send(monkeypatch, moved: int, tries: int) -> None:
    """The send takes `moved` microseconds, so the fifth try falls below, at or past the end."""
    made = world(Faults(orders={FIRST: Late(99)}), moves=True)
    # The submit, which `Late` answers with nothing, starts `moved` after the `sending`.
    watch_submits(
        monkeypatch, before=lambda intent: setattr(made.clock, "at", made.clock.at + us(moved))
    )
    made.send_stage()
    assert lookups(made) == tries
    (sent,) = [o.sent_at for o in made.view().orders.values()]
    assert sent == DECIDED


@pytest.mark.parametrize(("moved", "tries"), [(-1, 3), (0, 3), (1, 2)])
def test_no_try_starts_after_the_cancel_cutoff_less_the_margin(
    monkeypatch, moved: int, tries: int
) -> None:
    """A decision at close−17 sends at close−17, so the window ends at close−16, a minute later."""
    at = close_of(after(FULL)) - timedelta(minutes=17)
    first, _ = ids_at(at)
    made = world(Faults(orders={first: Late(99)}), at=at, moves=True)
    assert window_end(at, at, load_sessions()) == at + timedelta(minutes=1)
    # The submit, which `Late` answers with nothing, starts `moved` after the `sending`.
    watch_submits(
        monkeypatch, before=lambda intent: setattr(made.clock, "at", made.clock.at + us(moved))
    )
    made.send_stage()
    assert lookups(made) == tries


def test_a_send_after_close_less_15_pages_the_halt_at_the_cancel_cutoff() -> None:
    """Sent at close−14, five minutes would reach close−9, so the cutoff at close−10 comes first."""
    at = close_of(after(FULL)) - timedelta(minutes=14)
    first, _ = ids_at(at)
    made = world(Faults(orders={first: Late(99)}), at=at)
    made.send_stage()
    (page,) = in_doubt_pages(made)
    cutoff = cancel_cutoff(at, load_sessions())
    assert cutoff < at + timedelta(minutes=5)
    assert f"The run halts at {cutoff:%Y-%m-%d %H:%M:%S} UTC" in page


def test_the_in_doubt_pages_first_command_shows_the_stages_result() -> None:
    """No halt stands while the lookups run, so `ithildin halt explain` would list nothing."""
    from ithildinruntime.execution.alarms import IN_DOUBT

    assert IN_DOUBT.first == "ithildin status"


def test_an_order_in_doubt_past_the_windows_end_gets_no_try_and_pages_once() -> None:
    at = close_of(after(FULL)) - timedelta(minutes=15)
    first, _ = ids_at(at)
    made = world(Faults(orders={first: Late(99)}), at=at)
    result = made.send_stage()
    assert result.halt is not None and made.states() == {first: "InDoubt"}
    assert lookups(made) == 0
    assert len(in_doubt_pages(made)) == 1


@pytest.mark.parametrize(
    ("day", "cutoff"),
    [
        (datetime(2026, 11, 25, 20, 40, tzinfo=UTC), datetime(2026, 11, 25, 20, 50, tzinfo=UTC)),
        # The day after Thanksgiving closes at 13:00 New York, 18:00 UTC.
        (datetime(2026, 11, 27, 17, 40, tzinfo=UTC), datetime(2026, 11, 27, 17, 50, tzinfo=UTC)),
    ],
)
def test_the_window_ends_by_the_decisions_own_cancel_cutoff_less_the_margin(
    day: datetime, cutoff: datetime
) -> None:
    sessions = load_sessions()
    assert cancel_cutoff(day, sessions) == cutoff
    assert window_end(day, day, sessions) == day + WINDOW
    late = cutoff - MARGIN - timedelta(seconds=30)
    assert window_end(late, day, sessions) == cutoff - MARGIN


def test_no_pause_carries_a_try_past_the_windows_end() -> None:
    """The window ends 50 s after the sending, so the try at 30 s is the last.

    No pause follows it, since the next try would come past the window's end.
    """
    at = close_of(after(FULL)) - timedelta(minutes=17) + timedelta(seconds=10)
    end = cancel_cutoff(at, load_sessions()) - MARGIN
    assert end - at == timedelta(seconds=50)
    made = world(Faults(orders={ids_at(at)[0]: Late(99)}), at=at, moves=True)
    assert made.send_stage().halt is not None
    assert lookups(made) == 2
    assert made.clock.at <= end


def test_a_pause_that_runs_long_ends_the_tries_once_it_passes_the_windows_end(
    monkeypatch,
) -> None:
    """Each 10 s step of the pause takes 15 s, so tries come at 0, 45 and 90 s, and the next pause
    ends at 135 s, past the window's end at 120 s."""
    made = world(Faults(orders={FIRST: Late(99)}), moves=True)

    def long(seconds: float) -> None:
        made.clock.wait(seconds * 1.5)

    monkeypatch.setattr(made.account, "_pause", long)
    assert made.send_stage().halt is not None
    assert lookups(made) == 3
    assert made.clock.at == DECIDED + timedelta(seconds=135)


def test_a_second_leg_in_doubt_after_the_window_goes_to_failed_with_no_try(monkeypatch) -> None:
    """The first leg settles at its first try, and the second's submit starts past the window."""
    asked = submitted(monkeypatch)
    made = world(Faults(orders={FIRST: Late(1), SECOND: Late(99)}), PAIR, moves=True)
    late = WINDOW + us(1)

    def slow(intent) -> None:
        if intent.client_order_id == SECOND:
            made.clock.at += late

    watch_submits(monkeypatch, before=slow)
    result = made.send_stage()
    assert result.halt is not None
    assert asked == [FIRST, SECOND]
    # The first leg's one try, and the second's one look in `_kept_whole`'s own settle.
    assert lookups(made) == 2
    assert made.states() == {FIRST: "Cancelled", SECOND: "InDoubt"}
    (page,) = in_doubt_pages(made)
    assert SECOND in page


def test_the_cap_ends_the_tries_across_every_leg_and_the_in_doubt_page_goes_before_the_legs_page(
    monkeypatch,
) -> None:
    asked = submitted(monkeypatch)
    made = world(Faults(orders={FIRST: Late(1), SECOND: Late(99)}), PAIR)
    made.send_stage()
    assert asked == [FIRST, SECOND]
    assert lookups(made) == TRIES
    assert made.states() == {FIRST: "Cancelled", SECOND: "InDoubt"}
    causes = [a.cause.split(":")[0] for a in made.alarms.alarms]
    assert causes == ["execution.in-doubt", "execution.legs-stand"]


# What each copy a lookup reads comes to


def test_a_rejected_copy_with_nothing_filled_ends_the_plan_and_sends_no_second_leg(
    monkeypatch,
) -> None:
    asked = submitted(monkeypatch)
    copied(monkeypatch, {FIRST: (BrokerState.REJECTED, Decimal(0))})
    made = world(Faults(orders={FIRST: Late(1)}), PAIR)
    result = made.send_stage()
    assert result.halt is not None
    assert asked == [FIRST]
    assert made.states() == {FIRST: "Rejected", SECOND: "Abandoned"}
    assert in_doubt_pages(made) == []


def test_a_rejected_copy_with_a_fill_stays_in_doubt_and_is_tried_again(monkeypatch) -> None:
    asked = submitted(monkeypatch)
    copied(monkeypatch, {FIRST: (BrokerState.REJECTED, Decimal(1))})
    made = world(Faults(orders={FIRST: Late(1)}), PAIR)
    result = made.send_stage()
    assert result.halt is not None
    assert asked == [FIRST]
    assert lookups(made) == TRIES
    assert made.states() == {FIRST: "InDoubt", SECOND: "Abandoned"}
    assert len(in_doubt_pages(made)) == 1


@pytest.mark.parametrize("state", [BrokerState.CANCELLED, BrokerState.PENDING_CANCEL])
def test_a_second_leg_whose_copy_shows_it_cancelled_ends_the_plan_and_cancels_the_first(
    monkeypatch, state: BrokerState
) -> None:
    cancels = watch_cancels(monkeypatch)
    copied(monkeypatch, {SECOND: (state, Decimal(0))})
    made = world(Faults(orders={SECOND: Late(1)}), PAIR)
    result = made.send_stage()
    assert result.halt is not None
    assert made.states()[FIRST] == "Cancelled"
    assert cancels == ["sim-o-1"]


@pytest.mark.parametrize("pair", [False, True])
def test_a_copy_in_a_state_the_platform_does_not_map_is_cancelled(monkeypatch, pair) -> None:
    cancels = watch_cancels(monkeypatch)
    copied(monkeypatch, {FIRST: (BrokerState.UNKNOWN, Decimal(0))})
    made = world(Faults(orders={FIRST: Late(1)}), PAIR if pair else SINGLE)
    result = made.send_stage()
    assert result.halt is not None
    assert made.states()[FIRST] == "Cancelled"
    assert cancels == ["sim-o-1"]
    if pair:
        assert made.states()[SECOND] == "Abandoned"


def test_an_unknown_second_leg_is_cancelled_beside_its_accepted_first(monkeypatch) -> None:
    cancels = watch_cancels(monkeypatch)
    copied(monkeypatch, {SECOND: (BrokerState.UNKNOWN, Decimal(0))})
    made = world(Faults(orders={SECOND: Late(1)}), PAIR)
    result = made.send_stage()
    assert result.halt is not None
    assert sorted(cancels) == ["sim-o-1", "sim-o-2"]
    assert made.states()[FIRST] == "Cancelled"
    assert made.states()[SECOND] in ("Cancelled", "CancelSent")


# Which outcomes of one settle a later try may change, and which end the tries


CAME = NOW - timedelta(seconds=30)


def doubted_at_path() -> tuple[World, str]:
    """An order sent with its answer lost, so the journal holds it in doubt."""
    world = World()
    world.broker.answer = raising(TimeoutError("the broker's own words"))
    assert world.send() is OrderState.IN_DOUBT
    world.clock.at = NOW + timedelta(minutes=1)
    return world, world.orders[0].client_order_id


def settle_at_path(
    world: World, name: str, find=None, look=None, keep=None, account: Account | None = None
) -> object:
    """What `OrderPath.settle` returns or raises, where the list answers `find` and the lookup
    answers `look`, each a working copy of the order by default, and `keep` stores the answers."""
    row = copy(world.orders[0])
    working = Ack(Outcome.ACCEPTED, "b-1", copy(world.orders[0]), b'{"id": "b-1"}', CAME)
    world.broker.reads["find_order"] = find or (
        lambda: FoundOrder(Outcome.ACCEPTED, (row,), True, b"[]")
    )
    world.broker.reads["lookup"] = look or (lambda: working)
    keys: list[str] = []

    def stored(asked: OrderLookup) -> BlobRef:
        data = encode(asked)
        key = f"runs/lookup-{len(keys) + 1}.json"
        keys.append(key)
        world.store.put(key, data)
        return BlobRef(key, sha256_of(data))

    try:
        return world.path(account).settle(name, keep or stored, "execution/send", NOW)
    except Halt as halt:
        return halt


def _fails(call: str):
    def failing():
        raise BrokerUnavailable(call, TimeoutError)

    return failing


def _accepted(changes: dict, broker: str = "b-1"):
    return lambda world: (
        lambda: Ack(
            Outcome.ACCEPTED,
            broker,
            copy(world.orders[0], **changes) if changes is not None else None,
            b'{"id": "b-1"}',
            CAME,
        )
    )


NO_ROW = FoundOrder(Outcome.NOT_FOUND, (), True, b"[]")

# The seven outcomes a later lookup may settle, each by its words in the reason.
STILL = {
    "the list fails": (None, lambda w: _fails("orders"), None, "could not be read"),
    "the list is not whole": (
        None,
        lambda w: lambda: FoundOrder(Outcome.ACCEPTED, (copy(w.orders[0]),), False, b"[]"),
        None,
        "did not come whole",
    ),
    "a day order is in no row": ("day", lambda w: lambda: NO_ROW, None, "only a closing"),
    "a closing order is in no row yet": (None, lambda w: lambda: NO_ROW, None, "may still arrive"),
    "the lookup fails": (None, None, lambda w: _fails("lookup"), "failed"),
    "the lookup finds nothing": (
        None,
        None,
        lambda w: lambda: Ack(Outcome.NOT_FOUND, None, None, b"", CAME),
        "stays in doubt",
    ),
    "the lookup has no copy": (None, None, lambda w: _accepted(None)(w), "no copy"),
    "the lookup names another id": (
        None,
        None,
        lambda w: _accepted({}, "b-2")(w),
        "answers accepted, as",
    ),
    "a rejected copy shows a fill": (
        None,
        None,
        lambda w: _accepted({"state": BrokerState.REJECTED, "filled": Decimal(1)})(w),
        "rejected with 1 filled",
    ),
}


@pytest.mark.parametrize("case", sorted(STILL))
def test_each_outcome_a_later_lookup_may_settle_is_still_in_doubt(monkeypatch, case: str) -> None:
    kind, find, look, words = STILL[case]
    world, name = doubted_at_path()
    if kind == "day":
        # The path reads an order it may not give up as lost as a day order, which a broker may
        # hold for the next open.
        monkeypatch.setattr(order_path, "may_be_lost", lambda intent: False)
    halt = settle_at_path(world, name, find and find(world), look and look(world))
    assert isinstance(halt, StillInDoubt), halt
    assert words in halt.reason
    assert world.state() is OrderState.IN_DOUBT


def _keep_halts(asked: OrderLookup) -> BlobRef:
    raise Halt("the keeper halts")


def _keep_fails(asked: OrderLookup) -> BlobRef:
    raise Outage("the store did not take the lookup")


# The outcomes no later lookup changes, each by its words in the reason.
STOPS = {
    "the list's row differs": (
        lambda w: (
            lambda: FoundOrder(Outcome.ACCEPTED, (copy(w.orders[0], qty=Decimal(9)),), True, b"[]")
        ),
        None,
        None,
        "differs in qty",
    ),
    "the list holds two rows": (
        lambda w: (
            lambda: FoundOrder(
                Outcome.ACCEPTED, (copy(w.orders[0]), copy(w.orders[0])), True, b"[]"
            )
        ),
        None,
        None,
        "with 2 rows",
    ),
    "the lookup's copy differs": (
        None,
        lambda w: _accepted({"qty": Decimal(9)})(w),
        None,
        "differs in qty",
    ),
    "a rejected copy beside a row with a fill": (
        lambda w: (
            lambda: FoundOrder(
                Outcome.ACCEPTED, (copy(w.orders[0], filled=Decimal(1)),), True, b"[]"
            )
        ),
        lambda w: _accepted({"state": BrokerState.REJECTED})(w),
        None,
        "with 1 filled",
    ),
    "the keeper halts": (None, None, _keep_halts, "the keeper halts"),
}


@pytest.mark.parametrize("case", sorted(STOPS))
def test_each_outcome_no_later_lookup_changes_ends_the_tries(case: str) -> None:
    find, look, keep, words = STOPS[case]
    world, name = doubted_at_path()
    halt = settle_at_path(world, name, find and find(world), look and look(world), keep)
    assert isinstance(halt, Halt) and not isinstance(halt, StillInDoubt), halt
    assert words in halt.reason


def test_a_lookup_the_store_does_not_take_is_its_own_outage() -> None:
    world, name = doubted_at_path()
    halt = settle_at_path(world, name, keep=_keep_fails)
    assert isinstance(halt, LookupUnstored) and isinstance(halt, Outage)
    assert "the store did not take the lookup" in halt.reason


# The send stage's own ends of its tries


def once(monkeypatch, call: str, answer, *, wraps: bool = False) -> None:
    """The simulated broker's `call` answers `answer()` the first time, and as itself after.

    With `wraps`, `answer` is handed the real call after the broker, to change its answer.
    """
    real = getattr(SimulatedBroker, call)
    used: list[bool] = []

    def first(self: SimulatedBroker, *args):
        if not used:
            used.append(True)
            return answer(self, real, *args) if wraps else answer(self, *args)
        return real(self, *args)

    monkeypatch.setattr(SimulatedBroker, call, first)


def test_a_list_that_fails_at_one_try_is_read_again_at_the_next(monkeypatch) -> None:
    def fails(self, *args):
        raise BrokerUnavailable("orders", TimeoutError)

    once(monkeypatch, "find_order", fails)
    made = world(Faults(orders={FIRST: OrderFault.LOSE_ANSWER}), PAIR)
    result = made.send_stage()
    assert result.halt is None, result.halt.reason
    assert made.states() == {FIRST: "Acknowledged", SECOND: "Acknowledged"}
    assert sum(made.clock.waits) == INTERVAL


def test_a_row_that_differs_ends_the_tries_at_once(monkeypatch) -> None:
    asked = submitted(monkeypatch)

    def differs(self, real, intent, since, mapped):
        found = real(self, intent, since, mapped)
        return replace(found, rows=tuple(replace(r, qty=r.qty * 2) for r in found.rows))

    once(monkeypatch, "find_order", differs, wraps=True)
    made = world(Faults(orders={FIRST: OrderFault.LOSE_ANSWER}), PAIR)
    result = made.send_stage()
    assert result.halt is not None and "differs in qty" in result.halt.reason
    assert asked == [FIRST]
    assert made.clock.waits == []
    assert len(in_doubt_pages(made)) == 1


def _refusing_lookups(made: SendWorld) -> None:
    def before(number: int, op: str, key: str) -> None:
        if op == "create" and "/lookup-" in key:
            raise StoreUnavailable(key, "AccessDenied: the store's own text")

    made.store.before = before


def test_a_lookup_the_store_does_not_take_ends_the_tries_and_cancels_the_accepted_leg(
    monkeypatch,
) -> None:
    cancels = watch_cancels(monkeypatch)
    made = world(Faults(orders={SECOND: OrderFault.LOSE_ANSWER}), PAIR)
    _refusing_lookups(made)
    result = made.send_stage()
    assert result.halt is not None
    assert made.states() == {FIRST: "Cancelled", SECOND: "InDoubt"}
    assert cancels == ["sim-o-1"]
    causes = [a.cause.split(":")[0] for a in made.alarms.alarms]
    assert causes == ["storage.outage", "execution.in-doubt", "execution.legs-stand"]
    # The order whose lookup was lost may be at the broker, and the page says to look it up.
    (page,) = in_doubt_pages(made)
    assert f"On the broker's site, look up {SECOND} to sell 5 USO by its client order id" in page
    assert "never sent" not in page


def test_a_journal_write_that_fails_mid_try_ends_it_with_no_further_write(monkeypatch) -> None:
    cancels = watch_cancels(monkeypatch)
    made = world(Faults(orders={SECOND: OrderFault.LOSE_ANSWER}), PAIR)
    down: list[str] = []

    def before(number: int, op: str, key: str) -> None:
        if down and key.startswith("journal/") and op in ("create", "replace"):
            down.append(key)
            raise StoreUnavailable(key, "AccessDenied: the store's own text")

    def after(number: int, op: str, key: str) -> None:
        if op == "create" and key.endswith("/lookup-1.json"):
            down.append(key)

    made.store.before, made.store.after = before, after
    result = made.send_stage()
    assert result.halt is not None
    # The one write the store refused, tried until its deadline, and no other after it: every
    # new journal write tries the same next free key, so the attempts are counted too.
    assert len(set(down[1:])) == 1
    assert len(down[1:]) == one_writes_attempts(made)
    assert cancels == []
    assert made.states() == {FIRST: "Acknowledged", SECOND: "InDoubt"}
    (page,) = in_doubt_pages(made)
    assert f"On the broker's site, look up {SECOND} to sell 5 USO by its client order id" in page


def one_writes_attempts(made: SendWorld) -> int:
    """The attempts one write makes against a store that refuses it, from the world's retry.

    The deadline is checked after each try, and the pause doubles up to its longest.
    """
    retry = made.retry
    elapsed, pause, tries = 0.0, retry.pause, 0
    while True:
        tries += 1
        if elapsed >= retry.deadline.total_seconds():
            return tries
        elapsed += pause
        pause = min(2 * pause, retry.longest_pause)


def test_a_journal_write_that_fails_mid_try_of_the_first_leg_never_names_it_unsent() -> None:
    """The first leg's answer is lost and its first lookup stored, then the journal refuses."""
    made = world(Faults(orders={FIRST: OrderFault.LOSE_ANSWER}), PAIR)
    down: list[str] = []

    def before(number: int, op: str, key: str) -> None:
        if down and key.startswith("journal/") and op in ("create", "replace"):
            raise StoreUnavailable(key, "AccessDenied: the store's own text")

    def after(number: int, op: str, key: str) -> None:
        if op == "create" and key.endswith("/lookup-1.json"):
            down.append(key)

    made.store.before, made.store.after = before, after
    result = made.send_stage()
    assert result.halt is not None
    assert made.states() == {FIRST: "InDoubt"}
    (legs,) = [a.reason for a in made.alarms.alarms if a.cause.startswith("execution.legs-stand")]
    # The first leg may be working at the broker, so the page opens with the pair's step there,
    # names it in doubt, and counts only the second leg among the orders never sent.
    assert legs.startswith(f"account {ACCOUNT}: On the broker's site, {FIRST} to buy 3 GLD")
    assert f"{FIRST} InDoubt, {SECOND} not sent" in legs
    assert f"{SECOND} was not journaled abandoned by this stage" in legs
    assert "were not journaled abandoned" not in legs


@pytest.mark.parametrize("targets", [SINGLE, PAIR], ids=["one order", "a pair"])
def test_an_order_left_unanswered_where_the_journal_cannot_be_read_after_its_send_pages(
    monkeypatch, targets
) -> None:
    """The submit sends no page of its own, so the stage pages before the legs' page."""
    made = world(Faults(orders={FIRST: OrderFault.LOSE_ANSWER}), targets)
    refused: list[str] = []
    sent = order_path.OrderPath.send

    def send(self, name, *args, **kwargs):
        answer = sent(self, name, *args, **kwargs)
        refused.append(name)
        return answer

    def before(number: int, op: str, key: str) -> None:
        if refused and key.startswith("journal/"):
            raise StoreUnavailable(key, "AccessDenied: the store's own text")

    monkeypatch.setattr(order_path.OrderPath, "send", send)
    made.store.before = before
    result = made.send_stage()
    assert result.halt is not None
    causes = [a.cause.split(":")[0] for a in made.alarms.alarms]
    assert causes.count("execution.in-doubt") == 1
    assert causes.index("execution.in-doubt") < causes.index("execution.legs-stand")
    (page,) = in_doubt_pages(made)
    step = page.split(". ")[0]
    assert "the broker's site" in step and FIRST in step


def refuse_journal_after(monkeypatch, made: SendWorld, cls, call: str) -> list[str]:
    """Refuse every journal call once `cls.call` has run for the first time, and name it then."""
    real = getattr(cls, call)
    refused: list[str] = []

    def wrapped(self, *args, **kwargs):
        try:
            return real(self, *args, **kwargs)
        finally:
            refused.append(call)

    def before(number: int, op: str, key: str) -> None:
        if refused and key.startswith("journal/"):
            raise StoreUnavailable(key, "AccessDenied: the store's own text")

    monkeypatch.setattr(cls, call, wrapped)
    made.store.before = before
    return refused


def test_a_halt_after_the_brokers_call_with_the_journal_unread_pages_that_no_lookup_ran(
    monkeypatch,
) -> None:
    """The send raises once the broker has the order, so only the stage's page names the step."""
    made = world(Faults(), PAIR)

    def answered(self, name, answer, paged):
        raise Halt(f"the answer to {name} could not be read")

    monkeypatch.setattr(OrderPath, "_journal_answer", answered)
    refuse_journal_after(monkeypatch, made, OrderPath, "_journal_answer")
    result = made.send_stage()
    assert result.halt is not None
    causes = [a.cause.split(":")[0] for a in made.alarms.alarms]
    assert causes.count("execution.in-doubt") == 1
    assert causes.index("execution.in-doubt") < causes.index("execution.legs-stand")
    (page,) = in_doubt_pages(made)
    assert FIRST in page.split(". ")[0]
    assert f"The order {FIRST} may be at the broker, and the send stage made no lookup" in page
    assert "the journal could not be read after its send" in page
    assert "The run halts at most 5 minutes after the send" in page
    assert "lookups did not settle it" not in page


def test_a_halt_before_the_brokers_call_with_the_journal_unread_pages_no_order_in_doubt(
    monkeypatch,
) -> None:
    """No broker call went out, so nothing is at the broker for a person to look up."""
    asked = submitted(monkeypatch)
    made = world(Faults(), PAIR)

    def approve(self, name):
        raise Halt(f"the order {name} is Approved, so it is not sent")

    monkeypatch.setattr(OrderPath, "_approve", approve)
    refuse_journal_after(monkeypatch, made, OrderPath, "_approve")
    result = made.send_stage()
    assert result.halt is not None
    assert asked == []
    assert in_doubt_pages(made) == []


def test_an_order_the_send_left_abandoned_with_the_journal_unread_pages_no_order_in_doubt(
    monkeypatch,
) -> None:
    """The second leg was not sent, so the stage halts on it with no page on an order in doubt."""
    made = world(Faults(), PAIR)
    real = OrderPath.send
    refused: list[str] = []

    def send(self, name, *args, **kwargs):
        if name == SECOND:
            refused.append(name)
            return OrderState.ABANDONED
        return real(self, name, *args, **kwargs)

    monkeypatch.setattr(OrderPath, "send", send)
    made.store.before = lambda number, op, key: _refuse(key) if refused else None
    result = made.send_stage()
    assert result.halt is not None
    assert in_doubt_pages(made) == []
    causes = [a.cause.split(":")[0] for a in made.alarms.alarms]
    assert "execution.legs-stand" in causes


@pytest.mark.parametrize("targets", [SINGLE, PAIR], ids=["one order", "a pair"])
def test_a_lookup_that_halts_with_the_journal_unread_pages_the_order_as_unanswered(
    monkeypatch, targets
) -> None:
    """The last read showed the order in doubt, so its page goes out before the legs' page."""
    made = world(Faults(orders={FIRST: OrderFault.LOSE_ANSWER}), targets)

    def settle(self, name, *args, **kwargs):
        made.store.before = lambda number, op, key: _refuse(key)
        raise Halt(f"the lookup of {name} halted")

    monkeypatch.setattr(OrderPath, "settle", settle)
    result = made.send_stage()
    assert result.halt is not None
    causes = [a.cause.split(":")[0] for a in made.alarms.alarms]
    assert causes.count("execution.in-doubt") == 1
    assert causes.index("execution.in-doubt") < causes.index("execution.legs-stand")
    (page,) = in_doubt_pages(made)
    assert "the broker's site" in page.split(". ")[0] and FIRST in page.split(". ")[0]
    # The last read named the `sending`, so the page counts the halt from it.
    assert "its sending stored at" in page
    assert "The run halts at 2026-11-04 20:45:00 UTC" in page
    if targets is PAIR:
        # The first leg's partner is never sent, so its page gives the one-order step.
        assert FIRST_LEG in page and f"Its partner {SECOND}" in page and REPLACED in page
        assert "leave the rest to fill" not in page


@pytest.mark.parametrize("targets", [SINGLE, PAIR], ids=["one order", "a pair"])
def test_a_lookup_left_in_doubt_with_the_journal_then_unread_pages_the_order_once(
    monkeypatch, targets
) -> None:
    """The next try's read fails, so the order's page goes out once, before the legs' page."""
    made = world(Faults(orders={FIRST: OrderFault.LOSE_ANSWER}), targets)

    def settle(self, name, *args, **kwargs):
        made.store.before = lambda number, op, key: _refuse(key)
        raise StillInDoubt(f"the lookup of {name} found no row")

    monkeypatch.setattr(OrderPath, "settle", settle)
    result = made.send_stage()
    assert result.halt is not None
    causes = [a.cause.split(":")[0] for a in made.alarms.alarms]
    assert causes.count("execution.in-doubt") == 1
    assert causes.index("execution.in-doubt") < causes.index("execution.legs-stand")
    (page,) = in_doubt_pages(made)
    assert FIRST in page.split(". ")[0] and "its sending stored at" in page


def test_a_pairs_in_doubt_page_claims_nothing_the_cancel_after_it_makes_stale() -> None:
    """The first leg's cancel goes after the in-doubt page, and the legs' page that names it."""
    made = world(
        Faults(orders={SECOND: Late(TRIES + 1)}, cancels={FIRST: CancelFault.LOSE_CONFIRMATION}),
        PAIR,
    )
    made.send_stage()
    assert made.states() == {FIRST: "CancelSent", SECOND: "InDoubt"}
    (page,) = in_doubt_pages(made)
    (legs,) = [a.reason for a in made.alarms.alarms if a.cause.startswith("execution.legs")]
    assert SAFE_RULE in page and REPLACED in page
    assert "the pair is whole" not in page
    assert "The platform sent or tried to send a cancel of sim-o-1" in legs


@pytest.mark.parametrize("stopped", [False, True], ids=["no stop", "a stop"])
def test_a_first_legs_in_doubt_page_names_its_partner_as_not_sent(stopped: bool) -> None:
    """The second leg goes only once the first settles accepted, so a filled first leg is alone."""
    made = world(Faults(orders={FIRST: Late(99)}), PAIR)
    report = Waits()
    report.stopped = stopped
    made.send_stage(report=report)
    assert made.states()[SECOND] == "Abandoned"
    (page,) = in_doubt_pages(made)
    assert FIRST_LEG in page and f"Its partner {SECOND}" in page
    assert "leave the rest to fill" not in page


def test_a_lookup_that_settles_the_order_and_then_halts_pages_no_order_in_doubt(
    monkeypatch,
) -> None:
    """The journal shows the order settled, so the plan ends on the halt with no in-doubt page."""
    made = world(Faults(orders={FIRST: OrderFault.LOSE_ANSWER}), PAIR)
    real = OrderPath.settle

    def settle(self, name, *args, **kwargs):
        real(self, name, *args, **kwargs)
        raise Halt(f"the lookup of {name} halted once it was stored")

    monkeypatch.setattr(OrderPath, "settle", settle)
    result = made.send_stage()
    assert result.halt is not None
    assert "halted once it was stored" in result.halt.reason
    assert in_doubt_pages(made) == []


# What happens around the tries: the quotes, a stop and the kill switch


@pytest.mark.parametrize(("calls", "lasts"), [(1, True), (2, False)])
def test_a_quote_the_tries_aged_ends_the_plan_with_the_pair_kept_whole(
    monkeypatch, calls: int, lasts: bool
) -> None:
    """The quotes are read until 30 seconds past the decision, and a second try comes at 30."""
    asked = submitted(monkeypatch)
    made = world(Faults(orders={FIRST: Late(calls)}), PAIR, moves=True)
    result = made.send_stage()
    if lasts:
        assert result.halt is None, result.halt.reason
        assert asked == [FIRST, SECOND]
        return
    assert result.halt is not None
    assert "a quote would not last its plan" in result.halt.reason
    assert asked == [FIRST]
    assert made.states() == {FIRST: "Cancelled", SECOND: "Abandoned"}
    # The world's caps hold the account on every cause, as live's do, so the plan's end holds it.
    key = account_halt_key(ACCOUNT, "execution", "quote_aged", DECIDED, 1)
    assert made.store.list(account_halts_prefix(ACCOUNT), None) == [key]
    assert f"The account is held at {key} until the owner alone clears it" in result.halt.reason


def test_each_step_of_a_pause_reports_so_the_heartbeat_never_lapses() -> None:
    """The receive loop's heartbeat limit is 30 seconds, and a pause lasts 30 in 10 second steps."""
    made = world(Faults(orders={FIRST: Late(3)}))
    report = Waits()
    waited = made.clock.wait
    seen: list[int] = []

    def pause(seconds: float) -> None:
        seen.append(report.reports)
        waited(seconds)

    made.clock.wait = pause  # type: ignore[method-assign]
    made.account = made.fresh_account()
    result = made.send_stage(report=report)
    assert result.halt is None, result.halt.reason
    assert len(seen) == 2 * round(INTERVAL / PAUSE)
    assert all(later > earlier for earlier, later in zip(seen, seen[1:], strict=False))


@pytest.mark.parametrize("calls", [3, 99])
def test_a_stop_during_the_tries_pages_at_once_and_lets_them_finish(calls: int) -> None:
    made = world(Faults(orders={FIRST: Late(calls)}))
    report = Waits()
    # A stop asked before the first try, which `stopping` reads and no wait does: the test's
    # `wait_for_stop` fails if the tries ever wait through it.
    report.stopped = True
    result = made.send_stage(report=report)
    (page,) = in_doubt_pages(made)
    assert "The stage was asked to stop, so its lookups may be cut before they end" in page
    assert "The platform sends no other order of the plan" in page
    assert all(0 < wait <= PAUSE for wait in made.clock.waits)
    if calls == 3:
        assert result.halt is None, result.halt.reason
        assert made.states() == {FIRST: "Acknowledged"}
        assert sum(made.clock.waits) == 2 * INTERVAL
        return
    assert result.halt is not None and made.states() == {FIRST: "InDoubt"}
    assert lookups(made) == TRIES


def test_a_stop_page_for_a_pair_carries_its_rule_where_no_later_page_comes() -> None:
    """The last leg settles accepted, so no page naming the plan's orders follows this one."""
    made = world(Faults(orders={SECOND: Late(2)}), PAIR)
    report = Waits()
    report.stopped = True
    result = made.send_stage(report=report)
    assert result.halt is None, result.halt.reason
    assert made.states() == {FIRST: "Acknowledged", SECOND: "Acknowledged"}
    (page,) = in_doubt_pages(made)
    assert not [a for a in made.alarms.alarms if a.cause.startswith("execution.legs")]
    # No later page comes, and the page's own rule keeps the pair from standing on one leg.
    assert SAFE_RULE in page and REPLACED in page


def test_a_stop_asked_between_two_tries_pages_before_the_next_and_lets_them_finish() -> None:
    """The stop comes inside the pause after the first try, as a deploy in the window would."""
    made = world(Faults(orders={FIRST: Late(3)}))
    report = Waits()
    waited = made.clock.wait
    before: list[int] = []

    def pause(seconds: float) -> None:
        waited(seconds)
        if not report.stopped:
            before.append(lookups(made))
            report.stopped = True

    made.clock.wait = pause  # type: ignore[method-assign]
    made.account = made.fresh_account()
    result = made.send_stage(report=report)
    assert before == [1]
    (page,) = in_doubt_pages(made)
    assert "The stage was asked to stop, so its lookups may be cut before they end" in page
    assert result.halt is None, result.halt.reason
    assert made.states() == {FIRST: "Acknowledged"}


def test_a_stop_sends_no_later_leg_once_the_lookups_settle_and_cancels_the_first(
    monkeypatch,
) -> None:
    """A later leg's send and its cancel would run past the stop timeout, so none goes."""
    cancels = watch_cancels(monkeypatch)
    asked = submitted(monkeypatch)
    made = world(Faults(orders={FIRST: Late(2)}), PAIR)
    report = Waits()
    report.stopped = True
    result = made.send_stage(report=report)
    assert asked == [FIRST]
    assert cancels == ["sim-o-1"]
    assert made.states() == {FIRST: "Cancelled", SECOND: "Abandoned"}
    assert result.halt is not None
    assert f"the stage was asked to stop while it looked up {FIRST}" in result.halt.reason
    (page,) = in_doubt_pages(made)
    assert (
        f"The platform sends no other order of the plan, and cancels {FIRST} where a lookup "
        f"finds it working, since {SECOND} is not sent"
    ) in page
    assert "where the supervisor is stopping too the run halts at its next start" in page


def test_a_stop_after_one_strategys_single_order_names_no_partner_and_sends_no_other(
    monkeypatch,
) -> None:
    """The second strategy's order is abandoned, and the page names no partner of Chan's order."""
    cancels = watch_cancels(monkeypatch)
    asked = submitted(monkeypatch)
    made = world(Faults(orders={FIRST: Late(2)}), {**SINGLE, "two": {GLD: 2}}, other="two")
    theirs = order_id("two", DECIDED, 2)
    report = Waits()
    report.stopped = True
    result = made.send_stage(report=report)
    assert asked == [FIRST]
    assert cancels == []
    assert made.states() == {FIRST: "Acknowledged", theirs: "Abandoned"}
    assert result.halt is not None
    (page,) = in_doubt_pages(made)
    assert page.endswith("The platform sends no other order of the plan")
    assert theirs not in page


@pytest.mark.parametrize("ends", ["a stop", "an unread quote check", "an aged quote"])
def test_a_plan_ended_after_a_lookup_with_the_journal_unread_names_the_later_leg_not_sent(
    monkeypatch, ends: str
) -> None:
    """The stage never handed the second leg to the path, so the page says so, not "not known"."""
    made = world(Faults(orders={FIRST: Late(2)}), PAIR)

    def refuse() -> None:
        made.store.before = lambda number, op, key: _refuse(key)

    if ends == "a stop":
        real = SendStage._failed

        def failed(self, *args, **kwargs):
            refuse()
            return real(self, *args, **kwargs)

        monkeypatch.setattr(SendStage, "_failed", failed)
    elif ends == "an unread quote check":
        lasting = SendStage._still_lasting

        def still_lasting(self, *args, **kwargs):
            refuse()
            return lasting(self, *args, **kwargs)

        monkeypatch.setattr(SendStage, "_still_lasting", still_lasting)
    else:
        real_aged, after = SendStage._aged, SendStage._still_lasting
        inside: list[bool] = []

        def aged(self, snapshot, view, rest):
            if not inside:
                return real_aged(self, snapshot, view, rest)
            refuse()
            return "a quote would not last its plan", False

        def checked(self, *args, **kwargs):
            inside.append(True)
            return after(self, *args, **kwargs)

        monkeypatch.setattr(SendStage, "_aged", aged)
        monkeypatch.setattr(SendStage, "_still_lasting", checked)
    report = Waits()
    report.stopped = ends == "a stop"
    result = made.send_stage(report=report)
    assert result.halt is not None
    assert f"{FIRST} acknowledged" in result.halt.reason
    assert f"{SECOND} not sent" in result.halt.reason
    assert f"{SECOND} not known" not in result.halt.reason


def _refuse(key: str) -> None:
    if key.startswith("journal/"):
        raise StoreUnavailable(key, "AccessDenied: the store's own text")


def test_the_kill_switch_takes_the_lease_between_tries_and_the_tries_read_its_cancel(
    monkeypatch,
) -> None:
    """The kill switch's pass runs in the first pause, as its own thread would, with no wait."""
    cancels = watch_cancels(monkeypatch)
    asked = submitted(monkeypatch)

    def fails(self, *args):
        raise BrokerUnavailable("orders", TimeoutError)

    once(monkeypatch, "find_order", fails)
    made = world(Faults(orders={FIRST: OrderFault.LOSE_ANSWER}), PAIR)
    passes: list[bool] = []
    waited = made.clock.wait

    def pause(seconds: float) -> None:
        waited(seconds)
        if not passes:
            made.store.put(kill_switch_key(ACCOUNT), b'{"pulled": "drill"}')
            switch = KillSwitch(
                made.fresh_account(),
                lambda at: made.broker(),
                made.store,  # type: ignore[arg-type]
                made.storage(),
                made.clock,  # type: ignore[arg-type]
                decisions=(DECIDED,),
                deployment=DEPLOYMENT,
                run=made.run,
                release=made.release,
                config_hashes=dict(made.hashes),
            )
            passes.append(switch(lambda: None))

    made.clock.wait = pause  # type: ignore[method-assign]
    made.account = made.fresh_account()
    result = made.send_stage()
    # The pass found the lease free, settled the order and cancelled it.
    assert passes == [True]
    assert cancels == ["sim-o-1"]
    # The next try reads the order the switch settled, sends no later leg and halts on its state.
    assert asked == [FIRST]
    assert result.halt is not None
    assert made.states() == {FIRST: "Cancelled", SECOND: "Abandoned"}
    assert "fold" not in result.halt.reason


def test_the_kill_switch_that_wins_inside_a_lookup_is_read_from_its_own_entries(
    monkeypatch,
) -> None:
    """The switch's pass runs inside the lookup by the broker's id, before its answer returns."""
    cancels = watch_cancels(monkeypatch)
    asked = submitted(monkeypatch)

    def fails(self, *args):
        raise BrokerUnavailable("orders", TimeoutError)

    once(monkeypatch, "find_order", fails)
    made = world(Faults(orders={FIRST: OrderFault.LOSE_ANSWER}), PAIR)
    passes: list[bool] = []

    def switched(self, real, *args):
        passes.append(False)
        made.store.put(kill_switch_key(ACCOUNT), b'{"pulled": "drill"}')
        switch = KillSwitch(
            made.fresh_account(),
            lambda at: made.broker(),
            made.store,  # type: ignore[arg-type]
            made.storage(),
            made.clock,  # type: ignore[arg-type]
            decisions=(DECIDED,),
            deployment=DEPLOYMENT,
            run=made.run,
            release=made.release,
            config_hashes=dict(made.hashes),
        )
        passes[-1] = switch(lambda: None)
        return real(self, *args)

    once(monkeypatch, "lookup", switched, wraps=True)
    made.account = made.fresh_account()
    result = made.send_stage()
    # The pass settled the order and cancelled it while the stage's lookup was out.
    assert passes == [True]
    assert cancels == ["sim-o-1"]
    assert asked == [FIRST]
    assert result.halt is not None
    assert "fold" not in result.halt.reason
    assert made.states() == {FIRST: "Cancelled", SECOND: "Abandoned"}


# An answer of the broker's the journal has not taken comes before any lookup


@pytest.mark.parametrize("back", [True, False], ids=["the store is back", "it still refuses"])
def test_a_kept_answer_lands_before_any_lookup_and_no_stand_in_replaces_it(back: bool) -> None:
    world = World()
    account = world.account()
    name = world.orders[0].client_order_id

    def answer(intent: OrderIntent, number: int) -> Ack:
        # The broker takes the order, and the journal stops taking entries before its `ack`.
        world.store.refuse(("create", "journal/"))
        return accepted(intent, number, world.clock.at)

    world.broker.answer = answer
    with pytest.raises(Halt, match="It is kept and tried again"):
        world.path(account).send(name)
    assert world.state() is OrderState.SENDING
    if back:
        world.store.before = lambda number, op, key: None
    asked = len(world.broker.calls)
    settled = settle_at_path(world, name, account=account)
    # No list read and no lookup, so nothing a lookup finds can stand in for the answer.
    assert not {"find_order", "lookup"} & set(world.broker.calls[asked:])
    if back:
        assert isinstance(settled, Settled) and settled.state is OrderState.ACKNOWLEDGED
        kinds = [
            type(r).__name__ for r in world.entries() if getattr(r, "client_order_id", "") == name
        ]
        assert "InDoubtEntry" not in kinds and kinds[-1] == "AckEntry"
        return
    assert isinstance(settled, Halt) and not isinstance(settled, Outage)
    assert "is held only in memory and nothing looks it up" in settled.reason
    assert world.state() is OrderState.SENDING


@pytest.mark.parametrize("blocker", ["another order's kept entry", "the loss stop's latch"])
def test_what_blocks_the_accounts_settle_alone_leaves_a_lookup_to_go_ahead(
    monkeypatch, blocker: str
) -> None:
    world, name = doubted_at_path()
    account = world.account()
    if blocker == "the loss stop's latch":
        monkeypatch.setattr(Latch, "complete", lambda self, report: _halts(blocker))
    else:
        monkeypatch.setattr(Unstored, "settle", lambda self, report: _halts(blocker))
        assert not account.path(world.broker, world.report)._shared.unstored.holds(name)
    settled = settle_at_path(world, name, account=account)
    assert isinstance(settled, Settled) and settled.state is OrderState.ACKNOWLEDGED
    assert "find_order" in world.broker.calls


def _halts(why: str):
    raise Halt(why)


def test_a_kept_answer_lands_at_the_send_stages_first_try_with_no_lookup(monkeypatch) -> None:
    """The journal refuses the first leg's `ack`, and takes entries again before the first try."""
    made = world(Faults(), PAIR)
    down: list[str] = []

    def answered(intent) -> None:
        if intent.client_order_id == FIRST:
            down.append(intent.client_order_id)

    def before(number: int, op: str, key: str) -> None:
        if down and op == "create" and key.startswith("journal/"):
            raise StoreUnavailable(key, "AccessDenied: the store's own text")

    real = OrderPath.settle

    def settle(self, name, keep, stage, at):
        down.clear()
        return real(self, name, keep, stage, at)

    watch_submits(monkeypatch, after=answered)
    monkeypatch.setattr(OrderPath, "settle", settle)
    made.store.before = before
    result = made.send_stage()
    assert result.halt is None, result.halt.reason
    assert made.states() == {FIRST: "Acknowledged", SECOND: "Acknowledged"}
    assert lookups(made) == 0
    kinds = [r["body"]["kind"] for r in made.rows() if r["body"].get("client_order_id") == FIRST]
    assert "in_doubt" not in kinds


# The keys the lookups are stored at


def test_each_late_lookup_reads_only_the_key_of_the_last_one_and_its_own() -> None:
    made = world(Faults(orders={FIRST: Late(TRIES)}))
    asked = len(made.store.calls)
    made.send_stage()
    lookup_ops = [
        (op, key.rpartition("/lookup-")[2].removesuffix(".json"))
        for op, key in made.store.calls[asked:]
        if "/lookup-" in key
    ]
    made_at = [int(n) for op, n in lookup_ops if op == "create"]
    # Five list reads and the one lookup by the broker's id that found the order.
    assert made_at == list(range(1, TRIES + 2))
    # Each store reads the number the last one stored at, then its own, and no number below.
    read = [int(n) for op, n in lookup_ops if op == "get"]
    assert read == [1] + [k for n in range(2, TRIES + 2) for k in (n - 1, n)]


class _Decision:
    """A stage's decision that stores each capture at the first free key from `start`."""

    def __init__(self) -> None:
        self.taken: set[str] = set()
        self.read: list[str] = []

    def fresh(self, key_of, kind, entry, *, named: bool, start: int):
        n = start
        while (key := key_of(n)) in self.taken:
            self.read.append(key)
            n += 1
        self.read.append(key)
        self.taken.add(key)
        return SimpleNamespace(ref=BlobRef(key, "0" * 64))


@pytest.mark.parametrize("quietly", [False, True], ids=["the send stage's", "the sync thread's"])
def test_keep_starts_each_store_at_the_last_number_it_stored_at(quietly: bool) -> None:
    decision = _Decision()
    folder = "runs/d/sync/20261104T204000Z" if quietly else "runs/d/execution/send"
    keep = Keep(decision, lambda n: f"{folder}/lookup-{n}.json")  # type: ignore[arg-type]
    store = keep.quietly if quietly else keep
    for _ in range(4):
        store(None)  # type: ignore[arg-type]
    numbers = [int(k.rpartition("-")[2].removesuffix(".json")) for k in decision.read]
    assert numbers == [1, 1, 2, 2, 3, 3, 4]


# The instance waiting on the claim holds its page while the other one's lookups may run

# A decision early enough that the bound from its sending ends before its cutoff less the margin.
EARLY = close_of(after(FULL)) - timedelta(minutes=60)
# Under the 25 seconds the decision's quotes last a second order, so the second leg still goes.
GAP = timedelta(seconds=20)


def journal_after(
    at: datetime,
    faults: dict[int, Late],
    gap: timedelta | None = None,
    late: timedelta = timedelta(0),
) -> View:
    """The journal as the instance holding the claim leaves it, run in a world of its own.

    `faults` gives each leg's fault by its place, `gap` is how long after the
    first leg's submit the second leg's `sending` comes, and `late` is how long
    after the decision the first `sending` comes.
    """
    names = ids_at(at)
    made = world(Faults(orders={names[n - 1]: f for n, f in faults.items()}), PAIR, at=at)
    made.clock.at += late
    if gap is not None:
        mp = pytest.MonkeyPatch()

        def later(intent) -> None:
            if intent.client_order_id == names[0]:
                made.clock.at += gap

        watch_submits(mp, before=later)
        try:
            made.send_attempt()
        finally:
            mp.undo()
    else:
        made.send_attempt()
    return made.view()


def claim_wait(tmp_path, at: datetime, views, start: datetime, polled: int) -> SendWorld:
    """Execution@1 waiting on execution@2's claim from `start`, stopped at poll `polled`.

    The stage waits for the decision's time first, so `start` is never before `at`.

    Each read of the journal the wait makes for its hold gives the next of `views`, the
    last one again once they run out, or halts where it is a `Halt`.
    """
    made = SendWorld(CLOSES)
    made.ready(at, PAIR)
    made.claimed_by(TWO)
    stage = made.sender(runner=ONE, stops=stops_of(tmp_path))
    given = list(views)
    real = made.account.view

    def view(report, **asked):
        # Only the hold reads the journal once the wait has begun.
        if made.clock.elapsed == 0:
            return real(report, **asked)
        found = given.pop(0) if len(given) > 1 else given[0]
        if isinstance(found, Halt):
            raise found
        return found

    made.account.view = view  # type: ignore[method-assign]
    made.clock.at = start

    def step(number: int) -> bool:
        made.clock.at += timedelta(seconds=POLL)
        return number == polled

    with pytest.raises(Stopped):
        made.send_attempt(stage, Polls(made.clock, step, limit=polled))
    return made


def waits_paged(made: SendWorld) -> int:
    return len([a for a in made.alarms.alarms if a.cause.startswith(CLAIM_WAIT_LONG.cause)])


def first_page(hold: timedelta) -> int:
    """The poll whose check, made before it, first reads a time past `hold` from the start."""
    return int(hold.total_seconds() // POLL) + 2


def test_the_hold_runs_from_the_newest_sending_by_the_bound(tmp_path) -> None:
    after_both = journal_after(EARLY, {1: Late(1), 2: Late(99)}, GAP)
    newest = after_both.orders[ids_at(EARLY)[1]].sent_at
    assert newest == EARLY + GAP
    page = first_page(BOUND)
    for polled, paged in ((page - 2, 0), (page - 1, 0), (page, 1)):
        made = claim_wait(tmp_path / str(polled), EARLY, [after_both], newest, polled)
        assert waits_paged(made) == paged, polled


def test_a_wait_begun_before_the_first_sending_holds_from_that_sending(tmp_path) -> None:
    """Both instances start at the decision, and the other one's first `sending` comes 20 s on."""
    late = timedelta(seconds=20)
    first_in_doubt = journal_after(EARLY, {1: Late(99)}, late=late)
    assert first_in_doubt.orders[ids_at(EARLY)[0]].sent_at == EARLY + late
    page = first_page(BOUND + late)
    for polled, paged in ((page - 1, 0), (page, 1)):
        made = claim_wait(tmp_path / str(polled), EARLY, [first_in_doubt], EARLY, polled)
        assert waits_paged(made) == paged, polled


def test_a_hold_that_ends_reads_again_and_holds_for_a_newer_sending(tmp_path) -> None:
    """The first read shows the first leg in doubt, and the read when that hold ends the second."""
    first_in_doubt = journal_after(EARLY, {1: Late(99)})
    then = journal_after(EARLY, {1: Late(1), 2: Late(99)}, GAP)
    page = first_page(BOUND + GAP)
    for polled, paged in ((first_page(BOUND), 0), (page - 1, 0), (page, 1)):
        made = claim_wait(tmp_path / str(polled), EARLY, [first_in_doubt, then], EARLY, polled)
        assert waits_paged(made) == paged, polled


def test_the_hold_ends_by_the_cancel_cutoff_less_the_margin(tmp_path) -> None:
    in_doubt = journal_after(DECIDED, {1: Late(99)})
    held = cancel_cutoff(DECIDED, load_sessions()) - MARGIN
    assert held - DECIDED == timedelta(minutes=4) < BOUND
    page = first_page(held - DECIDED)
    for polled, paged in ((page - 1, 0), (page, 1)):
        made = claim_wait(tmp_path / str(polled), DECIDED, [in_doubt], DECIDED, polled)
        assert waits_paged(made) == paged, polled


@pytest.mark.parametrize("read", ["nothing in doubt", "a read that fails"])
def test_with_nothing_in_doubt_or_no_journal_the_wait_pages_at_70_seconds(
    tmp_path, read: str
) -> None:
    views = [journal_after(EARLY, {})] if read == "nothing in doubt" else [Halt("the store")]
    page = first_page(timedelta(seconds=WAITED_LONG))
    for polled, paged in ((page - 1, 0), (page, 1)):
        made = claim_wait(tmp_path / str(polled), EARLY, views, EARLY, polled)
        assert waits_paged(made) == paged, polled


# The backtest's and the replay's clock, which stands still


def test_under_a_clock_that_stands_still_only_the_cap_ends_the_tries(monkeypatch) -> None:
    """The replay's clock reads the decision and its pause does nothing, so tries run back to back.

    The window never closes on such a clock, so the cap ends the tries. A list read past the
    cap fails the test, which the order path cannot catch, so a missing cap fails, not hangs.
    """
    made = world(Faults(orders={FIRST: Late(99)}))
    history = HistoryClock(readings=None)
    history.wait_until(DECIDED, lambda: None)
    paused: list[float] = []
    account = Account(
        store=made.store,  # type: ignore[arg-type]
        storage=made.storage(),
        account=ACCOUNT,
        writer="d" * 32,
        gate=made.keeper,  # type: ignore[arg-type]
        clock=history,
        alerts=made.alarms,
        retry=made.retry,
        pause=paused.append,
        measured=False,
        mode=made.mode,
    )
    real = SimulatedBroker.orders

    def orders(self: SimulatedBroker, since: datetime):
        if lookups(made) >= TRIES:
            pytest.fail("the send stage listed the broker's orders past its cap on tries")
        return real(self, since)

    monkeypatch.setattr(SimulatedBroker, "orders", orders)
    result = made.send_stage(made.sender(account))
    assert result.halt is not None and "No lookup settled it by" in result.halt.reason
    assert lookups(made) == TRIES
    # Each pause between two tries runs in steps, and none moves the clock.
    assert sum(paused) == (TRIES - 1) * INTERVAL
    assert history.now() == DECIDED
