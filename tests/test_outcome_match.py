"""The outcome match and the retiring check, which the supervisor runs at its start and each tick.

#373's plan names these tests. Each journals one decision at close−20 of
2026-10-01, the moment tests/support/journals.py journals at, writes portfolio's
target file for it where the case needs one, and runs `Match` on a clock the
test moves. Every id, price and quantity is made up.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from ithildinruntime.adapters.alerts import RecordedAlerts
from ithildinruntime.core import (
    MATCH_BOUND,
    MATCH_EVERY,
    MATCH_LOOK_BACK,
    PORTFOLIO_STAGE,
    RUN_RECORD_FORMAT,
    SEND_STAGE,
    TARGET_OUTPUT,
    Alarm,
    BlobHeader,
    BlobMissing,
    BlobRef,
    MatchRecord,
    Mode,
    OrderType,
    OutputFile,
    Retry,
    Storage,
    StoredBlob,
    StoreUnavailable,
    StrategyHalt,
    TargetPortfolio,
    TimeInForce,
    decode,
    encode,
    encode_output,
    load_sessions,
    match_key,
    match_prefix,
    newest_match,
    output_key,
    result_key,
    sha256_of,
    strategy_halts_prefix,
)
from ithildinruntime.core.broker_step import NO_SITE
from ithildinruntime.journal import AckEntry, DecisionEntry, Journal
from ithildinruntime.monitoring import MATCH_LATE, JobAges, MatchJob, Unread
from ithildinruntime.runtime.supervisor.alarms import OUTCOME_MISMATCH, raised
from ithildinruntime.runtime.supervisor.deadline import (
    DAY_ORDER_WINDOW,
    IN_DOUBT_LIMIT,
    IN_FLIGHT_AFTER_CLOSE,
)
from ithildinruntime.runtime.supervisor.hold import COMPARE_STEP
from ithildinruntime.runtime.supervisor.match import (
    MATCH_CAUSE,
    Match,
    in_flight_until,
    window_start,
)
from ithildinruntime.runtime.supervisor.retiring import NOTHING
from tests.support.journals import (
    ACCOUNT,
    AT,
    CHAN,
    GLD,
    OTHER,
    USO,
    WRITER,
    Memory,
    add,
    expired,
    lost,
    opening,
    planned,
    read,
    rejected,
    route,
)
from tests.support.send_world import no_costs, strategy

SESSIONS = load_sessions()
CLOSE = SESSIONS.opened_by(AT).close
RUN = AT.date().isoformat()
TODAY = date(2026, 10, 2)
KEY = output_key("paper", RUN, AT, PORTFOLIO_STAGE, TARGET_OUTPUT)
# The decision entry's number: an opening and a read come first.
DECIDED = 3
# The send stage's result of the decision, whose stored time a day order's window reads.
SENT = result_key("paper", RUN, AT, SEND_STAGE)
# When an order's acknowledgement is journaled, later than its decision, so a window counted from
# the decision runs out first.
ACKED = AT + timedelta(minutes=2)


def _target(strategy: str = CHAN, **shares: object) -> TargetPortfolio:
    held = {GLD: Decimal(1)} if not shares else {k: Decimal(str(v)) for k, v in shares.items()}
    return TargetPortfolio(AT, strategy, held)


def _moc(place: int, qty: object, strategy: str = CHAN) -> object:
    return replace(
        planned(place, qty, strategy=strategy),
        type=OrderType.MARKET_ON_CLOSE,
        time_in_force=TimeInForce.CLS,
    )


class _Refusing(Memory):
    """A store that refuses to create any key holding `refused`, as an outage would.

    `stored` names a time for a key, which `head` gives as when the store stored
    it, since `Memory` stamps every blob at the decision's time.
    """

    def __init__(self) -> None:
        super().__init__()
        self.refused: str | None = None
        self.stored: dict[str, datetime] = {}

    def create(self, key: str, data: bytes, sha256: str) -> str:
        if self.refused is not None and self.refused in key:
            raise StoreUnavailable(key, "the store did not answer")
        return super().create(key, data, sha256)

    def head(self, key: str) -> StoredBlob:
        found = super().head(key)
        return replace(found, stored_at=self.stored.get(key, found.stored_at))


class Case:
    def __init__(self) -> None:
        self.store = _Refusing()
        self.at = AT + timedelta(hours=1)
        self.mono = 0.0
        self.alerts = RecordedAlerts()
        self.storage = Storage(
            self.store,
            timer=self,
            pause=lambda seconds: None,
            retry=Retry(timedelta(seconds=1), 0.01, 0.01),
            alerts=self.alerts,
            owner_step="nothing to do: a test",
        )
        self.journal = Journal(self.store, ACCOUNT, WRITER)
        self.raised: list[Alarm] = []
        add(self.journal, opening())
        add(self.journal, read())

    def now(self) -> datetime:
        return self.at

    def monotonic(self) -> float:
        # Each read moves it, so a store's retries run out rather than spin.
        self.mono += 0.5
        return self.mono

    def match(
        self, run: str = TODAY.isoformat(), today: date = TODAY, mode: Mode = Mode.PAPER
    ) -> Match:
        return Match(
            store=self.store,
            storage=self.storage,
            mode=mode,
            deployment="paper",
            account=ACCOUNT,
            run=run,
            today=today,
            sessions=SESSIONS,
            now=self.now,
            alarm=lambda kind, reason, scope="": self.raised.append(
                raised(kind, reason, deployment="paper", live=False, within=scope)
            ),
            strategies=(strategy(CHAN), strategy(OTHER)),
            costs=no_costs,
        )

    def started_at(self, through: int, run: str = RUN) -> None:
        """An earlier run's record, so a match judges what follows `through`."""
        made = MatchRecord(RUN_RECORD_FORMAT, "paper", run, through, 0, 0, NOTHING, AT)
        self.store.create(match_key("paper", run, AT), encode(made), "")

    def publish(self, *targets: TargetPortfolio) -> BlobRef:
        """Portfolio's target file at its key, holding `targets`."""
        header = BlobHeader(
            1, "paper", RUN, PORTFOLIO_STAGE, "decision", AT, {}, "r", {CHAN: "d" * 64}
        )
        data = encode_output(TargetPortfolio, OutputFile(header, targets or (_target(),), False))
        self.store.create(KEY, data, sha256_of(data))
        return BlobRef(KEY, sha256_of(data))

    def decide(
        self,
        *orders: object,
        targets: tuple[TargetPortfolio, ...] | None = None,
        ref: BlobRef | None = None,
    ) -> int:
        """A decision entry planning `orders`, whose targets name `ref`."""
        inputs = {"snapshot": BlobRef("runs/paper/x/y.json", "a" * 64)}
        if ref is not None:
            inputs["targets"] = ref
        entry = DecisionEntry(
            deployment="paper",
            run=RUN,
            decision_at=AT,
            targets=targets if targets is not None else (_target(),),
            orders=orders,
            off=(),
            inputs=inputs,
            read=2,
            synced=2,
        )
        return add(self.journal, entry)

    def route(self, state: str, order: object, acked: datetime = AT, broker: str = "b1") -> None:
        """The entries that bring `order` to `state`, its ack and each after it built at `acked`."""
        at = AT
        for record in route(state, order, decided=DECIDED, broker=broker):
            if isinstance(record, AckEntry):
                at = acked
            add(self.journal, record, at)

    def sent(self, at: datetime = AT) -> None:
        """The decision's send result, stored at `at`. The match reads only when it was stored."""
        self.store.create(SENT, b"{}", sha256_of(b"{}"))
        self.store.stored[SENT] = at

    def halts(self, strategy: str = CHAN) -> list[StrategyHalt]:
        keys = self.store.list(strategy_halts_prefix(ACCOUNT, strategy), None)
        return [decode(self.store.get(key), StrategyHalt) for key in keys]

    def records(self, run: str = TODAY.isoformat()) -> list[MatchRecord]:
        keys = self.store.list(match_prefix("paper", run), None)
        return [decode(self.store.get(key), MatchRecord) for key in keys]


@pytest.fixture
def case() -> Case:
    made = Case()
    made.started_at(2)
    return made


# When a request leaves flight


def test_a_market_order_is_in_flight_for_its_window_and_one_on_close_to_close_plus_thirty() -> None:
    # A day order of a decision with no acknowledged order keeps its decision plus the limit.
    assert in_flight_until(TimeInForce.DAY, AT, SESSIONS) == AT + IN_DOUBT_LIMIT
    # One whose window has started runs 5 minutes from that start, as #578's and #581's rulings say.
    assert DAY_ORDER_WINDOW == timedelta(minutes=5)
    assert in_flight_until(TimeInForce.DAY, AT, SESSIONS, started=ACKED) == (
        ACKED + DAY_ORDER_WINDOW
    )
    assert in_flight_until(TimeInForce.CLS, AT, SESSIONS) == CLOSE + IN_FLIGHT_AFTER_CLOSE
    assert IN_FLIGHT_AFTER_CLOSE == timedelta(minutes=30)
    # One the broker holds working on the close waits for the next session's close, whatever the
    # day order's window.
    following = SESSIONS.after(AT.date()).close
    assert in_flight_until(TimeInForce.CLS, AT, SESSIONS, working=True, started=ACKED) == (
        following + IN_FLIGHT_AFTER_CLOSE
    )
    assert in_flight_until(TimeInForce.DAY, AT, SESSIONS, working=True) == AT + IN_DOUBT_LIMIT


@pytest.mark.parametrize(
    ("after", "halted"),
    [(timedelta(seconds=-1), False), (timedelta(0), True), (timedelta(seconds=1), True)],
)
def test_a_request_counts_as_unmatched_from_exactly_its_written_time(
    case: Case, after: timedelta, halted: bool
) -> None:
    order = planned(1, 5)
    case.decide(order, ref=case.publish())
    case.route("Acknowledged", order, acked=ACKED)
    case.sent()
    case.at = ACKED + DAY_ORDER_WINDOW + after
    match = case.match()
    match.run()
    assert bool(case.halts()) is halted
    # A request still in flight holds the position below its own entry.
    assert match.through == (case.journal.head().seq if halted else DECIDED - 1)


@pytest.mark.parametrize(
    ("after", "halted"),
    [(timedelta(seconds=-1), False), (timedelta(0), True), (timedelta(seconds=1), True)],
)
def test_a_day_order_no_broker_acknowledged_leaves_flight_at_its_decision_plus_the_limit(
    case: Case, after: timedelta, halted: bool
) -> None:
    # No order of the decision was acknowledged, so the send result is not read at all.
    order = planned(1, 5)
    case.decide(order, ref=case.publish())
    case.route("Approved", order)
    case.at = AT + IN_DOUBT_LIMIT + after
    match = case.match()
    match.run()
    assert bool(case.halts()) is halted
    assert match.through == (case.journal.head().seq if halted else DECIDED - 1)


# A day order's window


@pytest.mark.parametrize(("fill", "matched"), [(timedelta(minutes=4), True), (None, False)])
def test_a_fill_4_minutes_into_the_window_matches_and_one_after_it_does_not(
    case: Case, fill: timedelta | None, matched: bool
) -> None:
    order = planned(1, 5)
    case.decide(order, ref=case.publish())
    case.sent(ACKED)
    if fill is None:
        # No fill is journaled when the match runs at 5 minutes.
        case.route("Acknowledged", order, acked=ACKED)
    else:
        case.route("Acknowledged", order, acked=ACKED)
        for record in route("Filled", order, decided=DECIDED)[len(route("Acknowledged", order)) :]:
            add(case.journal, record, ACKED + fill)
    case.at = ACKED + DAY_ORDER_WINDOW
    case.match().run()
    assert (case.halts() == []) is matched
    assert (case.raised == []) is matched


def test_a_second_orders_later_acknowledgement_moves_the_window(case: Case) -> None:
    first, second = planned(1, 5), planned(2, -3, instrument=USO)
    case.decide(first, second, ref=case.publish())
    case.sent(AT)
    case.route("Acknowledged", first, acked=ACKED)
    later = ACKED + timedelta(minutes=2)
    case.route("Acknowledged", second, acked=later, broker="b2")
    # The first order's own window has run out, and the decision's has not.
    case.at = ACKED + DAY_ORDER_WINDOW + timedelta(seconds=1)
    match = case.match()
    match.run()
    assert case.halts() == [] and match.through == DECIDED - 1
    case.at = later + DAY_ORDER_WINDOW
    case.match().run()
    assert len(case.halts()) == 1


def test_an_ended_orders_later_acknowledgement_still_moves_the_window(case: Case) -> None:
    working, done = planned(1, 5), planned(2, -3, instrument=USO)
    case.decide(working, done, ref=case.publish())
    case.sent(AT)
    case.route("Acknowledged", working, acked=ACKED)
    later = ACKED + timedelta(minutes=2)
    case.route("Filled", done, acked=later, broker="b2")
    case.at = ACKED + DAY_ORDER_WINDOW + timedelta(seconds=1)
    match = case.match()
    match.run()
    assert case.halts() == [] and match.through == DECIDED - 1
    case.at = later + DAY_ORDER_WINDOW
    case.match().run()
    (alarm,) = case.raised
    start, end = later, later + DAY_ORDER_WINDOW
    window = f"window from {start:%Y-%m-%dT%H:%M:%S}Z to {end:%Y-%m-%dT%H:%M:%S}Z"
    assert window in alarm.reason


def test_a_send_result_stored_after_the_last_acknowledgement_moves_the_window(case: Case) -> None:
    order = planned(1, 5)
    case.decide(order, ref=case.publish())
    case.route("Acknowledged", order, acked=ACKED)
    stored = ACKED + timedelta(minutes=3)
    case.sent(stored)
    case.at = ACKED + DAY_ORDER_WINDOW + timedelta(seconds=1)
    match = case.match()
    match.run()
    assert case.halts() == [] and match.through == DECIDED - 1
    case.at = stored + DAY_ORDER_WINDOW
    case.match().run()
    assert len(case.halts()) == 1


def test_a_decision_whose_send_result_is_not_stored_stays_in_flight_until_one_is(
    case: Case,
) -> None:
    order = planned(1, 5)
    case.decide(order, ref=case.publish())
    case.route("Acknowledged", order, acked=ACKED)
    case.at = AT + timedelta(days=1)
    match = case.match()
    match.run()
    assert case.halts() == [] and case.raised == []
    assert match.through == DECIDED - 1
    # A takeover of the send stage, or the supervisor's halt of the run, stores one late.
    halted = case.at
    case.sent(halted)
    case.at = halted + DAY_ORDER_WINDOW - timedelta(seconds=1)
    case.match().run()
    assert case.halts() == []
    case.at = halted + DAY_ORDER_WINDOW
    case.match().run()
    assert len(case.halts()) == 1


def test_a_decision_whose_send_result_is_never_stored_is_judged_once_its_orders_end(
    case: Case,
) -> None:
    order = planned(1, 5)
    case.decide(order, ref=case.publish())
    case.route("Acknowledged", order, acked=ACKED)
    # The supervisor's stall stores no result, and the next session's recover journals the end.
    case.at = AT + timedelta(days=1)
    add(case.journal, expired(order.client_order_id, 0), case.at)
    match = case.match()
    match.run()
    assert case.halts() == [] and case.raised == []
    assert match.through == case.journal.head().seq


def test_a_strategy_whose_orders_are_all_on_the_close_names_no_window(case: Case) -> None:
    day, close = planned(1, 5), _moc(2, 3, strategy=OTHER)
    case.decide(day, close, ref=case.publish())
    case.sent(ACKED)
    case.route("Acknowledged", day, acked=ACKED)
    case.at = CLOSE + IN_FLIGHT_AFTER_CLOSE
    case.match().run()
    reasons = {alarm.reason for alarm in case.raised}
    (on_close,) = (reason for reason in reasons if f"for {OTHER}'s request" in reason)
    (daily,) = (reason for reason in reasons if f"for {CHAN}'s request" in reason)
    assert "day order's window" in daily and "day order's window" not in on_close


def test_a_store_that_cannot_say_when_it_stored_the_result_stops_the_match(case: Case) -> None:
    order = planned(1, 5)
    case.decide(order, ref=case.publish())
    case.route("Acknowledged", order, acked=ACKED)
    case.sent()

    def unanswered(key: str) -> StoredBlob:
        raise StoreUnavailable(key, "the store did not answer")

    case.store.head = unanswered  # type: ignore[method-assign]
    case.at = AT + timedelta(days=1)
    with pytest.raises(StoreUnavailable):
        case.match().run()
    assert case.halts() == []


def test_a_decision_that_ended_every_order_reads_no_send_result(case: Case) -> None:
    order = planned(1, 5)
    case.decide(order, ref=case.publish())
    case.route("Filled", order, acked=ACKED)
    case.at = ACKED
    match = case.match()
    match.run()
    assert case.halts() == [] and match.through == case.journal.head().seq


def test_the_window_starts_at_the_later_of_the_last_acknowledgement_and_the_stored_result(
    case: Case,
) -> None:
    first, second = planned(1, 5), planned(2, -3, instrument=USO)
    case.decide(first, second, ref=case.publish())
    entry = case.journal.view().decisions[DECIDED]
    # Nothing acknowledged reads no result, so a result not stored raises nothing.
    case.route("Approved", first)
    assert window_start(entry, case.journal.view(), case.store.head) is None
    case.route("Acknowledged", second, acked=ACKED)
    with pytest.raises(BlobMissing):
        window_start(entry, case.journal.view(), case.store.head)
    case.sent(ACKED - timedelta(seconds=1))
    assert window_start(entry, case.journal.view(), case.store.head) == ACKED
    case.store.stored[SENT] = ACKED + timedelta(seconds=1)
    assert window_start(entry, case.journal.view(), case.store.head) == (
        ACKED + timedelta(seconds=1)
    )


def test_an_order_on_close_keeps_its_window_beside_a_day_order_of_its_decision(
    case: Case,
) -> None:
    day, close = planned(1, 5), _moc(2, 3)
    case.decide(day, close, ref=case.publish())
    case.sent(AT)
    case.route("Acknowledged", day, acked=ACKED)
    case.route("Acknowledged", close, acked=ACKED, broker="b2")
    case.at = ACKED + DAY_ORDER_WINDOW + timedelta(seconds=1)
    match = case.match()
    match.run()
    assert case.halts() == [] and match.through == DECIDED - 1
    case.at = SESSIONS.after(AT.date()).close + IN_FLIGHT_AFTER_CLOSE
    case.match().run()
    assert len(case.halts()) == 1


@pytest.mark.parametrize("state", ["none", "Intended", "Approved"])
def test_an_order_on_close_the_broker_never_took_leaves_flight_thirty_minutes_past_the_close(
    case: Case, state: str
) -> None:
    order = _moc(1, 5)
    case.decide(order, ref=case.publish())
    case.route(state, order)
    case.at = CLOSE + IN_FLIGHT_AFTER_CLOSE - timedelta(seconds=1)
    case.match().run()
    assert case.halts() == []
    case.at += timedelta(seconds=1)
    case.match().run()
    assert len(case.halts()) == 1


@pytest.mark.parametrize("state", ["Acknowledged", "PartlyFilled"])
def test_an_order_on_close_the_broker_holds_working_stays_in_flight_to_the_next_close(
    case: Case, state: str
) -> None:
    order = _moc(1, 5)
    case.decide(order, ref=case.publish())
    case.route(state, order)
    following = SESSIONS.after(AT.date()).close
    case.at = following + IN_FLIGHT_AFTER_CLOSE - timedelta(seconds=1)
    match = case.match()
    match.run()
    assert case.halts() == [] and case.raised == []
    assert match.through == DECIDED - 1
    case.at += timedelta(seconds=1)
    case.match().run()
    assert len(case.halts()) == 1


def test_an_order_on_close_the_broker_ends_the_next_session_is_matched_at_once(
    case: Case,
) -> None:
    order = _moc(1, 5)
    case.decide(order, ref=case.publish())
    case.route("Filled", order)
    case.at = CLOSE + IN_FLIGHT_AFTER_CLOSE + timedelta(hours=20)
    match = case.match()
    match.run()
    assert case.halts() == [] and case.raised == []
    assert match.through == case.journal.head().seq


def test_an_order_in_doubt_stays_pending_under_its_own_deadline(case: Case) -> None:
    order = planned(1, 5)
    case.decide(order, ref=case.publish())
    case.route("InDoubt", order)
    case.at = AT + timedelta(days=1)
    match = case.match()
    match.run()
    assert case.halts() == [] and case.raised == []
    assert match.through == DECIDED - 1


def test_a_day_order_in_doubt_holds_its_decision_until_a_lost_ends_it(case: Case) -> None:
    """The match passes the decision with no halt, so a person's clear of the run is not refused."""
    order = planned(1, 5)
    case.decide(order, ref=case.publish())
    case.route("InDoubt", order)
    asked = AT + timedelta(days=1)
    case.at = asked
    match = case.match()
    match.run()
    assert match.through == DECIDED - 1
    seq = add(case.journal, read(asked), asked)
    add(case.journal, lost(order.client_order_id, seq), asked)
    match.run()
    assert match.through == case.journal.head().seq
    assert case.halts() == [] and case.raised == []


# What matches


def test_an_order_that_ended_and_a_change_with_no_order_each_match(case: Case) -> None:
    order = planned(1, 5)
    ref = case.publish(_target(), _target(OTHER))
    case.decide(order, targets=(_target(), _target(OTHER)), ref=ref)
    case.route("Filled", order)
    # Judged at once, since its one order has ended inside its time in flight.
    case.at = AT + timedelta(minutes=1)
    match = case.match()
    match.run()
    assert case.halts() == [] and case.halts(OTHER) == [] and case.raised == []
    [record] = case.records()
    assert (record.through, record.checked, record.unmatched) == (
        case.journal.head().seq,
        2,
        0,
    )
    # The retiring check measured nothing, since no sample was ever opened.
    assert record.retiring == NOTHING and NOTHING.startswith("nothing: no sample")


def _cancel_step(strategy: str) -> str:
    """The page's step to cancel `strategy`'s adding orders by today's cancel cutoff, 19:50 UTC."""
    return (
        f"Before 19:50 UTC today, the cancel cutoff, cancel at the broker's site each working "
        f"order of {strategy} that adds to a position, since nothing on the platform cancels it. "
        "`ithildin halt explain` lists them with their broker ids"
    )


def _passed_step(strategy: str) -> str:
    """The page's step once today's cancel cutoff, 19:50 UTC, has passed."""
    return (
        f"Today's cancel cutoff passed at 19:50 UTC. Confirm at the broker's site that no "
        f"working order of {strategy} rests into the next session, and cancel any that does, "
        "other than an order of a close after a broker's own trade. "
        "`ithildin halt explain` lists them with their broker ids"
    )


# The cutoff of the decision's own day, so the match's time falls on either side of it.
CUTOFF = SESSIONS.session(AT.date()).close - timedelta(minutes=10)


@pytest.mark.parametrize(
    ("at", "before"),
    [(CUTOFF - timedelta(minutes=1), True), (CUTOFF, False)],
    ids=["before the cutoff", "at the cutoff"],
)
def test_a_mismatchs_page_gives_the_cutoff_only_while_it_is_ahead(
    case: Case, at: datetime, before: bool
) -> None:
    """A day order's window runs out at 19:47, so the match judges it on either side of 19:50."""
    order = planned(1, 5)
    case.decide(order, ref=case.publish())
    case.route("Acknowledged", order, acked=ACKED)
    case.sent(ACKED)
    case.at = at
    case.match(today=AT.date()).run()
    [page] = case.raised
    if before:
        assert _cancel_step(CHAN) in page.reason and "cutoff passed" not in page.reason
    else:
        assert _passed_step(CHAN) in page.reason and "Before 19:50" not in page.reason


def test_a_mismatch_on_the_close_pages_that_the_cutoff_passed(case: Case) -> None:
    """A match run 30 minutes after the close, 40 past the cutoff, pages that it passed."""
    order = _moc(1, 5)
    case.decide(order, ref=case.publish())
    case.sent(ACKED)
    case.at = CLOSE + IN_FLIGHT_AFTER_CLOSE
    case.match(today=AT.date()).run()
    [page] = case.raised
    assert COMPARE_STEP in page.reason and _passed_step(CHAN) in page.reason
    assert "Before 19:50" not in page.reason


# What does not match, each halting that strategy and paging


def test_a_dropped_outcome_halts_that_strategy_alone_and_pages(case: Case) -> None:
    dropped, ended = planned(1, 5), planned(2, 3, instrument=USO, strategy=OTHER)
    ref = case.publish(_target(), _target(OTHER))
    case.decide(dropped, ended, targets=(_target(), _target(OTHER)), ref=ref)
    case.route("Acknowledged", dropped)
    case.sent()
    for record in route("Rejected", ended, decided=DECIDED)[:-1]:
        add(case.journal, record)
    add(case.journal, rejected(ended.client_order_id))
    case.at = AT + timedelta(hours=1)
    case.match().run()
    [halt] = case.halts()
    assert halt.cause == MATCH_CAUSE and halt.run == RUN and halt.strategy == CHAN
    assert case.halts(OTHER) == []
    [page] = case.raised
    assert page.row == OUTCOME_MISMATCH.row and page.section == OUTCOME_MISMATCH.section
    for said in (CHAN, AT.isoformat(), f"entry {DECIDED}"):
        assert said in page.reason
    # The page names no order, and the halt that `ithildin halt explain` shows names each.
    assert dropped.client_order_id not in page.reason and dropped.client_order_id in halt.reason
    assert (
        f"an order of {CHAN} the decision entry planned has no entry that ends it past its time "
        "in flight, and is Acknowledged"
    ) in page.reason
    assert "each strategy no mismatch halts trades on" in page.reason
    assert _cancel_step(CHAN) in page.reason
    assert "the broker's b1" not in page.reason
    assert "The operator clears it" in page.reason
    [record] = case.records()
    assert record.unmatched == 1


@pytest.mark.parametrize("mode", [Mode.PAPER, Mode.SHADOW])
def test_a_mismatchs_page_names_no_site_on_shadow_for_the_working_orders(
    case: Case, mode: Mode
) -> None:
    """Shadow's simulated broker has no site, so the step for its working orders is `NO_SITE`."""
    dropped = planned(1, 5)
    ref = case.publish(_target(), _target(OTHER))
    case.decide(dropped, targets=(_target(), _target(OTHER)), ref=ref)
    case.route("Acknowledged", dropped)
    case.sent()
    case.at = AT + timedelta(hours=1)
    case.match(mode=mode).run()
    [page] = case.raised
    assert "the broker's b1" not in page.reason
    if mode is Mode.SHADOW:
        assert NO_SITE[0].upper() + NO_SITE[1:] in page.reason
        assert COMPARE_STEP not in page.reason
        # No site to cancel at, so no time to cancel by.
        assert "cancel cutoff" not in page.reason
    else:
        assert COMPARE_STEP in page.reason and _cancel_step(CHAN) in page.reason
        assert NO_SITE[1:] not in page.reason


@pytest.mark.parametrize(
    ("why", "said"),
    [
        ("no ref", "names no targets file"),
        ("other key", "not portfolio's"),
        ("missing", "is not stored"),
        ("other bytes", "holds other bytes"),
    ],
)
def test_a_target_execution_did_not_read_from_portfolio_halts_every_strategy_of_it(
    case: Case, why: str, said: str
) -> None:
    targets = (_target(), _target(OTHER))
    ref = None if why in ("no ref", "missing") else case.publish(*targets)
    if why == "other key":
        ref = BlobRef("runs/paper/elsewhere.json", ref.sha256)
    if why == "other bytes":
        ref = BlobRef(KEY, "b" * 64)
    if why == "missing":
        ref = BlobRef(KEY, "c" * 64)
    case.decide(targets=targets, ref=ref)
    case.match().run()
    assert len(case.halts()) == 1 and len(case.halts(OTHER)) == 1
    assert all(said in page.reason for page in case.raised)


def test_an_entry_that_names_no_file_halts_every_strategy_of_the_table_it_left_out(
    case: Case,
) -> None:
    # Portfolio wrote a target of chan_bollinger, and execution's entry names no file, copies
    # no target and plans no order, so only the deployment's table names what was asked.
    case.publish(_target())
    case.decide(targets=(), ref=None)
    case.match().run()
    assert len(case.halts()) == 1 and len(case.halts(OTHER)) == 1
    assert case.records()[0].unmatched == 2


def test_an_entry_naming_another_file_halts_a_strategy_it_did_not_copy(case: Case) -> None:
    ref = case.publish(_target(), _target(OTHER))
    case.decide(targets=(_target(OTHER),), ref=BlobRef("runs/paper/elsewhere.json", ref.sha256))
    case.match().run()
    assert len(case.halts()) == 1 and len(case.halts(OTHER)) == 1


def test_each_strategys_page_has_a_cause_of_its_own_so_no_pager_holds_it(case: Case) -> None:
    targets = (_target(), _target(OTHER))
    case.decide(targets=targets, ref=None)
    case.match().run()
    causes = [page.cause for page in case.raised]
    assert len(causes) == 2 and len(set(causes)) == 2
    assert all(cause.startswith("supervisor.outcome-mismatch:paper:") for cause in causes)


def test_one_strategys_mismatches_at_two_decisions_share_one_page_cause(case: Case) -> None:
    # Both decisions name no file, so the pager repeats the strategy's cause at its interval
    # rather than paging once a decision, and each decision still writes a halt of its own.
    case.decide(targets=(_target(),), ref=None)
    later = AT + timedelta(minutes=5)
    add(
        case.journal,
        DecisionEntry(
            "paper", RUN, later, (replace(_target(), decision_at=later),), (), (), {}, 2, 2
        ),
    )
    case.match().run()
    chan = [page.cause for page in case.raised if "chan_bollinger's request" in page.reason]
    assert len(chan) == 2 and len(set(chan)) == 1
    assert len(case.halts()) == 2


def test_a_target_file_of_another_decision_is_unmatched(case: Case) -> None:
    header = BlobHeader(
        1,
        "paper",
        RUN,
        PORTFOLIO_STAGE,
        "decision",
        AT - timedelta(days=1),
        {},
        "r",
        {CHAN: "d" * 64},
    )
    data = encode_output(TargetPortfolio, OutputFile(header, (_target(),), False))
    case.store.create(KEY, data, sha256_of(data))
    case.decide(ref=BlobRef(KEY, sha256_of(data)))
    case.match().run()
    assert len(case.halts()) == 1
    assert "is of the decision at" in case.raised[0].reason


def test_a_copy_that_differs_from_portfolio_halts_that_strategy_alone(case: Case) -> None:
    ref = case.publish(_target(), _target(OTHER))
    case.decide(targets=(_target(GLD=2), _target(OTHER)), ref=ref)
    case.match().run()
    assert len(case.halts()) == 1 and case.halts(OTHER) == []
    assert "copies another target" in case.raised[0].reason


def test_an_order_whose_strategy_portfolio_names_no_target_halts_it(case: Case) -> None:
    untraced = planned(1, 5, strategy=OTHER)
    case.decide(untraced, ref=case.publish(_target()))
    case.route("Filled", untraced)
    case.match().run()
    [halt] = case.halts(OTHER)
    assert case.halts() == []
    [page] = case.raised
    assert "holds no request of other-one.2" in page.reason
    # #745: the page counts the orders, and the halt names each.
    assert f"the decision entry planned 1 order(s) of {OTHER}" in page.reason
    assert untraced.client_order_id not in page.reason
    assert f"the decision entry planned {untraced.client_order_id}" in halt.reason


def test_an_order_with_no_intent_journaled_is_unmatched(case: Case) -> None:
    order = planned(1, 5)
    case.decide(order, ref=case.publish())
    case.match().run()
    [halt] = case.halts()
    [page] = case.raised
    assert "no intent of it is journaled" in page.reason
    # #745: the page names no order, and the halt names it.
    assert f"the decision entry planned an order of {CHAN}, and no intent" in page.reason
    assert order.client_order_id not in page.reason
    assert f"the decision entry planned {order.client_order_id}, and no intent" in halt.reason


def test_a_second_end_entry_never_reaches_the_match_since_the_fold_refuses_it(case: Case) -> None:
    order = planned(1, 5)
    case.decide(order, ref=case.publish())
    case.route("Rejected", order)
    add(case.journal, rejected(order.client_order_id))
    with pytest.raises(Exception, match="which is Rejected"):
        case.match().run()
    assert case.halts() == [] and case.records() == []


def test_a_strategy_portfolio_named_and_execution_left_out_is_unmatched(case: Case) -> None:
    case.decide(targets=(_target(),), ref=case.publish(_target(), _target(OTHER)))
    case.match().run()
    assert len(case.halts(OTHER)) == 1 and case.halts() == []


def test_a_cancel_sent_and_not_settled_stays_pending(case: Case) -> None:
    order = planned(1, 5)
    case.decide(order, ref=case.publish())
    case.route("CancelSent", order)
    case.at = AT + timedelta(days=1)
    match = case.match()
    match.run()
    assert case.halts() == [] and match.through == DECIDED - 1


def test_a_file_that_hashes_right_and_does_not_decode_is_unmatched(case: Case) -> None:
    data = b"not a target file"
    case.store.create(KEY, data, sha256_of(data))
    case.decide(ref=BlobRef(KEY, sha256_of(data)))
    case.match().run()
    assert len(case.halts()) == 1 and "is no target file" in case.raised[0].reason


def test_the_page_names_no_position_quantity_or_order() -> None:
    """#745: a page leaves the platform, so the mismatch's page sends the reader to the broker.

    An earlier decision left a position, a working order that adds to it, a cancel sent and
    not settled, and an order in doubt. Today's decision names a targets file portfolio did
    not store, so its reason names no order either.
    """
    case = Case()
    earlier = AT - timedelta(days=1)
    held, working, cancelling, doubtful = (planned(n, n + 3, at=earlier) for n in (1, 2, 3, 4))
    add(
        case.journal,
        DecisionEntry(
            "paper",
            earlier.date().isoformat(),
            earlier,
            (),
            (held, working, cancelling, doubtful),
            (),
            {},
            2,
            2,
        ),
    )
    for state, order, broker in (
        ("Filled", held, "bk-41"),
        ("Acknowledged", working, "bk-42"),
        ("CancelSent", cancelling, "bk-43"),
        ("InDoubt", doubtful, "bk-44"),
    ):
        for record in route(state, order, decided=3, broker=broker):
            add(case.journal, record)
    seq = case.decide(targets=(_target(),), ref=BlobRef(KEY, "c" * 64))
    case.started_at(seq - 1)
    case.match().run()
    # The file is not stored, so every strategy of the table is unmatched and paged.
    [page] = [one for one in case.raised if f"for {CHAN}'s request" in one.reason]
    assert "is not stored" in page.reason
    assert "GLD" not in page.reason and "bk-4" not in page.reason, page.reason
    for order in (held, working, cancelling, doubtful):
        assert order.client_order_id not in page.reason, page.reason
    for old in ("Open positions", "Working orders", "+4", "+5"):
        assert old not in page.reason, old
    assert COMPARE_STEP in page.reason and _cancel_step(CHAN) in page.reason


def test_a_run_adds_up_what_it_judged_across_decisions(case: Case) -> None:
    case.decide(ref=case.publish())
    later = AT + timedelta(minutes=5)
    add(
        case.journal,
        DecisionEntry(
            "paper", RUN, later, (replace(_target(), decision_at=later),), (), (), {}, 2, 2
        ),
    )
    case.match().run()
    [record] = case.records()
    # One target at the first decision, and both of the table's at the second.
    assert record.checked == 1 + 2 and record.unmatched == 2


# Each request is judged once


def test_a_request_is_judged_once_by_this_process_and_by_the_next(case: Case) -> None:
    case.decide(planned(1, 5), ref=case.publish())
    match = case.match()
    match.run()
    case.at += timedelta(minutes=10)
    match.run()
    # A new process reads the newest record and goes on from it.
    case.at += timedelta(minutes=1)
    case.match().run()
    assert len(case.halts()) == 1 and len(case.raised) == 1


def test_a_later_entry_waits_behind_one_still_in_flight(case: Case) -> None:
    first = planned(1, 5)
    case.decide(first, ref=case.publish())
    case.route("InDoubt", first)
    later = AT + timedelta(minutes=5)
    # It names no targets file, so judged alone it would halt every strategy.
    add(
        case.journal,
        DecisionEntry(
            "paper", RUN, later, (replace(_target(), decision_at=later),), (), (), {}, 2, 2
        ),
    )
    case.at = AT + timedelta(hours=2)
    match = case.match()
    match.run()
    assert case.halts() == [] and match.through == DECIDED - 1


def test_a_record_is_written_as_soon_as_the_position_moves(case: Case) -> None:
    match = case.match()
    match.run()
    case.decide(planned(1, 5), ref=case.publish())
    case.at += timedelta(minutes=1)
    match.run()
    assert len(case.records()) == 2 and case.records()[-1].through == case.journal.head().seq


def test_a_new_process_reads_the_newest_record_not_the_oldest(case: Case) -> None:
    match = case.match()
    match.run()
    case.decide(planned(1, 5), ref=case.publish())
    case.at += timedelta(minutes=1)
    match.run(record=True)
    case.at += timedelta(minutes=1)
    case.match().run()
    assert len(case.raised) == 1


def test_a_crash_before_the_record_reuses_the_halt_rather_than_firing_again(case: Case) -> None:
    case.decide(planned(1, 5), ref=case.publish())
    case.store.refused = "/match/"
    with pytest.raises(Exception, match="match"):
        case.match().run()
    case.store.refused = None
    case.at += timedelta(minutes=1)
    case.match().run()
    # Judged again from the last record, and the unreleased firing's key is reused.
    assert len(case.halts()) == 1 and len(case.raised) == 2


# Where a run starts, and what it records


def test_a_first_start_with_no_earlier_record_starts_at_the_head() -> None:
    case = Case()
    case.decide(planned(1, 5), ref=case.publish())
    match = case.match()
    match.run()
    assert case.halts() == [] and match.through == case.journal.head().seq
    assert case.records()[0].checked == 0


def test_a_start_reads_the_newest_record_of_a_run_in_its_look_back() -> None:
    case = Case()
    case.decide(planned(1, 5), ref=case.publish())
    earlier = TODAY - MATCH_LOOK_BACK
    case.started_at(2, run=earlier.isoformat())
    case.match().run()
    assert len(case.halts()) == 1
    # One day further back is out of reach, so that start begins at the head.
    other = Case()
    other.decide(planned(1, 5), ref=other.publish())
    other.started_at(2, run=(earlier - timedelta(days=1)).isoformat())
    other.match().run()
    assert other.halts() == []


def test_a_record_is_written_when_the_position_moves_and_every_five_minutes(case: Case) -> None:
    match = case.match()
    match.run()
    for _ in range(4):
        case.at += timedelta(minutes=1)
        match.run()
    assert len(case.records()) == 1
    case.at += timedelta(minutes=1)
    match.run()
    assert len(case.records()) == 2
    case.at += timedelta(seconds=10)
    match.run(record=True)
    assert len(case.records()) == 3


# Monitoring's alarm when the match stops


class _Unlisted(Memory):
    """A store whose listing of the match's records does not answer."""

    def list(self, prefix: str, after: str | None) -> list[str]:
        if "/match/" in prefix:
            raise StoreUnavailable(prefix, "503: no answer")
        return super().list(prefix, after)


def _recorded(store: Memory, ran_at: datetime, run: str = TODAY.isoformat()) -> None:
    made = MatchRecord(RUN_RECORD_FORMAT, "paper", run, 7, 1, 0, NOTHING, ran_at)
    store.create(match_key("paper", run, ran_at), encode(made), "")


def test_monitoring_pages_a_match_record_past_its_bound_and_none_inside_it() -> None:
    store = Memory()
    job = MatchJob(store, deployment="paper", run=TODAY.isoformat())
    at = datetime(2026, 10, 2, 19, 40, tzinfo=UTC)
    _recorded(store, at - MATCH_BOUND)
    assert job.late(at) is None
    late = job.late(at + timedelta(seconds=1))
    assert late is not None and late.name == "20261002T191000Z"
    assert "last ran at 2026-10-02T19:10Z" in late.reason and "journal entry 7" in late.reason
    # A newer record inside the bound clears it.
    _recorded(store, at)
    assert job.late(at + timedelta(minutes=1)) is None
    # A decision that took five minutes is judged after a record stamped past its own time.
    _recorded(store, at + timedelta(minutes=5))
    assert job.late(at) is None
    assert MATCH_BOUND == timedelta(minutes=30) and MATCH_EVERY == timedelta(minutes=5)


def test_monitoring_pages_no_record_and_one_it_cannot_read_and_says_when_it_cannot_list() -> None:
    store = Memory()
    job = MatchJob(store, deployment="paper", run=TODAY.isoformat())
    at = datetime(2026, 10, 2, 19, 40, tzinfo=UTC)
    none = job.late(at)
    assert none is not None and none.name == "none" and "stored no record" in none.reason
    store.create(match_key("paper", TODAY.isoformat(), at), b"not a record", "")
    unreadable = job.late(at)
    assert unreadable is not None and unreadable.name == "unreadable"
    with pytest.raises(Unread, match="could not be listed"):
        MatchJob(_Unlisted(), deployment="paper", run=TODAY.isoformat()).late(at)

    class _Gone(Memory):
        def get(self, key: str) -> bytes:
            if "/match/" in key:
                raise BlobMissing(key, "no blob at the key")
            return super().get(key)

    gone = _Gone()
    gone.create(match_key("paper", TODAY.isoformat(), at), b"{}", "")
    with pytest.raises(Unread, match="was listed"):
        MatchJob(gone, deployment="paper", run=TODAY.isoformat()).late(at)


def test_monitoring_pages_a_stopped_match_once_in_a_run_and_still_pings() -> None:
    store = Memory()
    alerts = RecordedAlerts()
    claims: list[str] = []

    class _Pages:
        def page(self, alarm: Alarm, claim: str) -> None:
            if claim not in claims:
                claims.append(claim)
                alerts.alarm(alarm)

    checks = JobAges(
        [MatchJob(store, deployment="paper", run=TODAY.isoformat())],
        pages=_Pages(),
        deployment="paper",
        run=TODAY.isoformat(),
    )
    at = datetime(2026, 10, 2, 19, 40, tzinfo=UTC)
    checks.check(at)
    checks.check(at + timedelta(minutes=5))
    assert [a.row for a in alerts.alarms] == [MATCH_LATE.row]


def test_a_key_deeper_under_match_is_no_record_the_start_or_monitoring_reads() -> None:
    # Execution's grant on runs/*/execution/* reaches match/<x>/execution/<y>, so a key of
    # any other form under the folder is read by nobody.
    case = Case()
    case.decide(planned(1, 5), ref=case.publish())
    case.started_at(2)
    forged = MatchRecord(RUN_RECORD_FORMAT, "paper", RUN, 10**9, 0, 0, NOTHING, AT)
    deep = f"{match_prefix('paper', RUN)}zz/execution/x.json"
    case.store.create(deep, encode(forged), "")
    # Two more that a looser match of the name would take: one ending in a record's name, and
    # one starting with it.
    for other in ("x/execution/29991231T000000.000000Z.json", "20261201T000000.000000Z.json/x"):
        case.store.create(f"{match_prefix('paper', RUN)}{other}", encode(forged), "")
    assert newest_match(case.store, "paper", Mode.PAPER, TODAY).through == 2
    case.match().run()
    assert len(case.halts()) == 1
    # Monitoring reads the forged key as no record at all.
    alone = Memory()
    alone.create(deep, encode(forged), "")
    late = MatchJob(alone, deployment="paper", run=RUN).late(AT)
    assert late is not None and late.name == "none"
