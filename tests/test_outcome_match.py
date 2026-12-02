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
    TARGET_OUTPUT,
    Alarm,
    BlobHeader,
    BlobRef,
    MatchRecord,
    Mode,
    OrderType,
    OutputFile,
    Retry,
    Storage,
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
    output_key,
    sha256_of,
    strategy_halts_prefix,
)
from ithildinruntime.journal import DecisionEntry, Journal
from ithildinruntime.monitoring import MATCH_LATE, JobAges, MatchJob, Unread
from ithildinruntime.runtime.supervisor.alarms import OUTCOME_MISMATCH, raised
from ithildinruntime.runtime.supervisor.deadline import IN_DOUBT_LIMIT, IN_FLIGHT_AFTER_CLOSE
from ithildinruntime.runtime.supervisor.match import (
    MATCH_CAUSE,
    RETIRING,
    Match,
    in_flight_until,
)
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
    opening,
    planned,
    read,
    rejected,
    route,
)

SESSIONS = load_sessions()
CLOSE = SESSIONS.opened_by(AT).close
RUN = AT.date().isoformat()
TODAY = date(2026, 10, 2)
KEY = output_key("paper", RUN, AT, PORTFOLIO_STAGE, TARGET_OUTPUT)
# The decision entry's number: an opening and a read come first.
DECIDED = 3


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
    """A store that refuses to create any key holding `refused`, as an outage would."""

    def __init__(self) -> None:
        super().__init__()
        self.refused: str | None = None

    def create(self, key: str, data: bytes, sha256: str) -> str:
        if self.refused is not None and self.refused in key:
            raise StoreUnavailable(key, "the store did not answer")
        return super().create(key, data, sha256)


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

    def match(self, run: str = TODAY.isoformat(), today: date = TODAY) -> Match:
        return Match(
            store=self.store,
            storage=self.storage,
            mode=Mode.PAPER,
            deployment="paper",
            account=ACCOUNT,
            run=run,
            today=today,
            sessions=SESSIONS,
            now=self.now,
            alarm=lambda kind, reason: self.raised.append(
                raised(kind, reason, deployment="paper", live=False)
            ),
        )

    def started_at(self, through: int, run: str = RUN) -> None:
        """An earlier run's record, so a match judges what follows `through`."""
        made = MatchRecord(RUN_RECORD_FORMAT, "paper", run, through, 0, 0, RETIRING, AT)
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

    def route(self, state: str, order: object) -> None:
        for record in route(state, order, decided=DECIDED):
            add(self.journal, record)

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


def test_a_market_order_is_in_flight_for_its_limit_and_one_on_close_to_close_plus_thirty() -> None:
    assert in_flight_until(TimeInForce.DAY, AT, SESSIONS) == AT + IN_DOUBT_LIMIT
    assert in_flight_until(TimeInForce.CLS, AT, SESSIONS) == CLOSE + IN_FLIGHT_AFTER_CLOSE
    assert IN_FLIGHT_AFTER_CLOSE == timedelta(minutes=30)


@pytest.mark.parametrize(
    ("after", "halted"),
    [(timedelta(seconds=-1), False), (timedelta(0), True), (timedelta(seconds=1), True)],
)
def test_a_request_counts_as_unmatched_from_exactly_its_written_time(
    case: Case, after: timedelta, halted: bool
) -> None:
    order = planned(1, 5)
    case.decide(order, ref=case.publish())
    case.route("Acknowledged", order)
    case.at = AT + IN_DOUBT_LIMIT + after
    match = case.match()
    match.run()
    assert bool(case.halts()) is halted
    # A request still in flight holds the position below its own entry.
    assert match.through == (case.journal.head().seq if halted else DECIDED - 1)


def test_an_order_on_close_stays_in_flight_to_thirty_minutes_past_the_close(case: Case) -> None:
    order = _moc(1, 5)
    case.decide(order, ref=case.publish())
    case.route("Acknowledged", order)
    case.at = CLOSE + IN_FLIGHT_AFTER_CLOSE - timedelta(seconds=1)
    case.match().run()
    assert case.halts() == []
    case.at += timedelta(seconds=1)
    case.match().run()
    assert len(case.halts()) == 1


def test_an_order_in_doubt_stays_pending_under_its_own_deadline(case: Case) -> None:
    order = planned(1, 5)
    case.decide(order, ref=case.publish())
    case.route("InDoubt", order)
    case.at = AT + timedelta(days=1)
    match = case.match()
    match.run()
    assert case.halts() == [] and case.raised == []
    assert match.through == DECIDED - 1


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
    # The retiring check measured nothing, since no registration exists.
    assert record.retiring == RETIRING and RETIRING.startswith("nothing: no strategy")


# What does not match, each halting that strategy and paging


def test_a_dropped_outcome_halts_that_strategy_alone_and_pages(case: Case) -> None:
    dropped, ended = planned(1, 5), planned(2, 3, instrument=USO, strategy=OTHER)
    ref = case.publish(_target(), _target(OTHER))
    case.decide(dropped, ended, targets=(_target(), _target(OTHER)), ref=ref)
    case.route("Acknowledged", dropped)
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
    for said in (CHAN, AT.isoformat(), f"entry {DECIDED}", dropped.client_order_id):
        assert said in page.reason
    assert "every other strategy trades on" in page.reason
    assert "Working orders that add to a position" in page.reason
    assert f"{dropped.client_order_id} (the broker's b1)" in page.reason
    assert "The operator clears it" in page.reason
    [record] = case.records()
    assert record.unmatched == 1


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
    assert len(case.halts(OTHER)) == 1 and case.halts() == []
    assert "holds no request of other-one.2" in case.raised[0].reason


def test_an_order_with_no_intent_journaled_is_unmatched(case: Case) -> None:
    case.decide(planned(1, 5), ref=case.publish())
    case.match().run()
    assert len(case.halts()) == 1
    assert "no intent of it is journaled" in case.raised[0].reason


def test_a_second_end_entry_never_reaches_the_match_since_the_fold_refuses_it(case: Case) -> None:
    order = planned(1, 5)
    case.decide(order, ref=case.publish())
    case.route("Rejected", order)
    add(case.journal, rejected(order.client_order_id))
    with pytest.raises(Exception, match="which is Rejected"):
        case.match().run()
    assert case.halts() == [] and case.records() == []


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
    made = MatchRecord(RUN_RECORD_FORMAT, "paper", run, 7, 1, 0, RETIRING, ran_at)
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
