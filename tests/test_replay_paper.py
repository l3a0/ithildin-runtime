"""Paper's rules for the comparison of a session with its replay, and the pages it sends (#908).

`monitoring/paper.py` gives the rules. `Paper` plants both sides of one decision: paper's
journal and stored results in a folder store, and the journal its replay would leave in memory.
The stage under test is the real one, handed a replayer that gives that journal back, so each
rule is held on records a test writes and no run is needed. The last tests run every handler and
the real `Replayer` in paper's mode, over `tests/support/replaying.py`'s run.

`tests/test_replay_comparison.py` and `tests/test_replay.py` hold what paper shares with shadow.
"""

from __future__ import annotations

import os
import re
import threading
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.core import (
    CLOCK_BOUND,
    EMITTED_OUTPUT,
    RECOVER_STAGE,
    REPLAY_STAGE,
    RISK_STAGE,
    SEND_STAGE,
    SUITE,
    Halt,
    Limit,
    Mode,
    OrderIntent,
    OrderType,
    StopState,
    StoreUnavailable,
    TimeInForce,
    caps_key,
    decode_output,
    order_id,
    output_key,
    result_key,
    sha256_of,
)
from ithildinruntime.core.runs import CANCEL_CUTOFF
from ithildinruntime.execution.brokers.faults import Faults, OrderFault
from ithildinruntime.journal import (
    AbandonedEntry,
    ClearEntry,
    HoldEntry,
    Journal,
    Record,
    SendingEntry,
    StopClearedEntry,
    StopFiredEntry,
    StrategyOffEntry,
    StrategyOnEntry,
    SwitchClearEntry,
    SwitchClearNamedEntry,
    SwitchPullEntry,
    SwitchPullNamedEntry,
    TakeoverEntry,
    record_of,
)
from ithildinruntime.monitoring import (
    PAPER_DIFFERS,
    PAPER_UNCOMPARED,
    REPLAY_FULL,
    REPLAY_HALT,
    REPLAY_SLOW,
    Compared,
    DecisionCompared,
    Emitted,
    EmittedOrders,
    PaperReplayStage,
    Replayed,
    ReplayResult,
    ReplayUnreadable,
)
from ithildinruntime.monitoring.paper import _unread
from tests.support.journals import (
    ACCOUNT,
    BY,
    CHAN,
    OTHER,
    REF,
    USO,
    WRITER,
    Memory,
    add,
    broker_record,
    close,
    decision,
    fill,
    foreign,
    opening,
    outside_fill,
    planned,
    read,
    unmatched_fill,
    unmatched_order,
    unmatched_record,
    verdict,
)
from tests.test_account_check import PINS
from tests.test_account_check import read as settings
from tests.test_monitoring import DEPLOYMENT, World, _Item
from tests.test_replay import Changed, _send_halted, off_in_the_replay, only
from tests.test_replay_comparison import INPUTS, TABLE, Day

FIRING = "execution-book_differs-20261130T190000Z-1"
# Where the planted send stage's result was stored, after its decision.
STORED = timedelta(minutes=1)
# The last moment a record stands at the end of that send stage: the store gives whole seconds, and
# the VM's clock may differ from its own by `CLOCK_BOUND`.
ENDED = STORED + timedelta(seconds=1) + CLOCK_BOUND
SAID = "an input the test names halted it"


class Paper:
    """One decision of a paper session, planted beside what its replay left.

    `orders` are planned on both sides. Paper sends each one, and the replay's gate passes each.
    """

    def __init__(self, world: World, *orders: OrderIntent) -> None:
        self.world = world
        self.day = Day(world)
        self.at = self.day.last
        self.paper = Journal(world.store, ACCOUNT, WRITER)
        self.replay = Journal(Memory(), ACCOUNT, WRITER)
        self.before = self.at - timedelta(minutes=30)
        self.on_both(opening())
        self.on_both(read())
        self.replay_halts: dict[str, str] = {}
        self.unanswered: tuple[tuple[str, str], ...] = ()
        self.used = 1
        self.fault: Exception | None = None
        self.asked = 0
        self.took = timedelta(seconds=3)
        self.decisions = (self.at,)
        self.account: str | None = ACCOUNT

    def on_both(self, record: Record) -> int:
        """Journal a record from before the decision, which the replay's copy holds too."""
        add(self.replay, record, self.before)
        return add(self.paper, record, self.before)

    def order(self, place: int, qty: object = 10, strategy: str = CHAN, **changes: object):  # noqa: ANN201
        return replace(planned(place, qty, strategy=strategy, at=self.at), **changes)

    def plans(self, *orders: OrderIntent, off: tuple[str, ...] = ()) -> None:
        """Paper plans `orders`, with none past its gate yet."""
        add(self.paper, decision(*orders, at=self.at, off=off), self.at)

    def sends(self, *orders: OrderIntent) -> None:
        """Paper's gate passes each order, and paper journals it as sending."""
        for one in orders:
            add(self.paper, verdict(one.client_order_id), self.at)
            add(self.paper, SendingEntry(one.client_order_id), self.at)

    def emits(self, *orders: OrderIntent, refused: Sequence[OrderIntent] = ()) -> None:
        """The replay plans each order, and its gate passes all but `refused`."""
        add(self.replay, decision(*orders, at=self.at), self.at)
        for one in orders:
            add(self.replay, verdict(one.client_order_id, one not in refused), self.at)

    def journals(self, record: Record, after: timedelta = timedelta(0)) -> int:
        return add(self.paper, record, self.at + after)

    def replayer(
        self, inputs: object, report: object, judge: Callable[[Replayed], DecisionCompared]
    ) -> DecisionCompared:
        self.asked += 1
        if self.fault is not None:
            raise self.fault
        halts = tuple((name, self.replay_halts.get(name)) for name in (*INPUTS, SEND_STAGE))
        return judge(Replayed(self.replay._store, halts, self.used, 100, self.unanswered))

    def stage(self) -> PaperReplayStage:
        clock = iter((100.0, 100.0 + self.took.total_seconds()))
        return PaperReplayStage(
            self.world.storage,
            ran=dict.fromkeys(self.decisions, (CHAN, OTHER)),
            pages=self.world.pages,
            stage=REPLAY_STAGE,
            kind=TABLE.stage(REPLAY_STAGE).kind,
            decisions=self.decisions,
            send=SEND_STAGE,
            send_inputs=INPUTS,
            holders=(),
            deployment=DEPLOYMENT,
            run=self.day.run,
            release="r1",
            config_hashes=TABLE.hashes_for(REPLAY_STAGE),
            now=self.world.timer.now,
            monotonic=lambda: next(clock),
            slow_after=timedelta(minutes=30),
            compares=True,
            account=self.account,
            replayer=self.replayer,
        )

    def stored(self, halt: str | None = None, early: str | None = None) -> None:
        """Paper's stage results: the send stage's, `STORED` after the decision, and its inputs'."""
        for name in INPUTS:
            self.day.store(name, self.at, SAID if name == early else None)
        self.day.store(SEND_STAGE, self.at, halt)
        self.world.store_time(SEND_STAGE, self.at, self.at + STORED)

    def compare(self, halt: str | None = None, early: str | None = None) -> DecisionCompared:
        self.stored(halt, early)
        return self.judge()

    def judge(self) -> DecisionCompared:
        return only(self.session())

    def session(self) -> ReplayResult:
        """The comparison of every decision of the session."""
        result = self.stage()(_Item(self.at), lambda: None)
        assert result.halt is None, result.halt.reason
        return self.day.written(self.at)

    @property
    def alarms(self) -> list:
        return self.world.channel.alarms


class _PaperWorld(World):
    """The monitoring world, whose folder store's times a test sets."""

    def store_time(self, stage: str, at: datetime, when: datetime) -> None:
        key = result_key(DEPLOYMENT, at.date().isoformat(), at, stage)
        os.utime(self.root / key, (when.timestamp(), when.timestamp()))


@pytest.fixture
def paper(tmp_path: Path) -> Paper:
    return Paper(_PaperWorld(tmp_path))


def pages(paper: Paper) -> list[str]:
    """The rows paged, each page read for an order id or a quantity it must not hold (test 10)."""
    quantity = r"\bqty\b|quantity|\b(?:10|7)(?:\.0+)?\b(?! decisions| minutes before the close)"
    for alarm in paper.alarms:
        for said in (alarm.reason, alarm.row, alarm.step or ""):
            assert not re.search(r"ith-\S+-\d{8}T\d{6}Z-\d+", said), said
            assert not re.search(quantity, said), said
    return [a.row for a in paper.alarms]


# A read S3 drops


@pytest.mark.parametrize("read", ["journal", "send"])
def test_a_dropped_read_leaves_the_comparison_as_it_is_with_none_dropped(
    tmp_path: Path, read: str
) -> None:
    """#988: a comparison is stored for good, so one closed connection may not end it unread.

    Each read is dropped in turn, one a session, until a session makes fewer.
    `send` is the read of when paper's send stage stored its result.
    """
    counting = threading.Lock()

    def compared(drop: int) -> tuple[DecisionCompared, int, list[str]]:
        paper = Paper(_PaperWorld(tmp_path / f"{read}-{drop}"))
        one = paper.order(1)
        paper.plans(one)
        paper.emits(one)
        paper.sends(one)
        paper.stored()
        store, reads, tells = paper.world.store, 0, False
        wanted = {
            "journal": f"journal/{ACCOUNT}/",
            "send": result_key(DEPLOYMENT, paper.day.run, paper.at, SEND_STAGE),
        }[read]

        def dropping(name: str) -> Callable:
            call = getattr(store, name)

            def made(key: str, *rest: object) -> object:
                nonlocal reads, tells
                if key.startswith(wanted):
                    # A longer journal is read side by side, in threads.
                    with counting:
                        reads += 1
                        dropped = reads == drop
                    if dropped:
                        # `Storage` tries its own reads again and prints nothing.
                        tells = read == "journal" or name == "head"
                        raise StoreUnavailable(key, "no answer: ConnectionClosedError")
                return call(key, *rest)

            return made

        for call in ("get", "head", "list"):
            setattr(store, call, dropping(call))
        said: list[str] = []
        stage = paper.stage()
        stage._reads = replace(stage._reads, tell=said.append)  # noqa: SLF001
        paper.stage = lambda: stage  # type: ignore[method-assign]
        one = paper.judge()
        assert len(said) == tells, said
        return one, reads, pages(paper)

    want, made, paged = compared(0)
    assert want.end is Compared.MATCHED and made > 0
    drop = 0
    while True:
        drop += 1
        found, reads, said = compared(drop)
        assert (found, said) == (want, paged), drop
        if reads < drop:
            break
    assert drop > made


# A session that matches


def test_the_orders_paper_sent_match_the_ones_the_replay_emitted(paper: Paper) -> None:
    one, two = paper.order(1), paper.order(2, -10, instrument=USO)
    paper.plans(one, two)
    paper.sends(one, two)
    paper.emits(one, two)
    found = paper.compare()
    assert found.end is Compared.MATCHED
    assert found.why == "paper sent the 2 orders the replay emitted"
    assert pages(paper) == []


def emitted(paper: Paper) -> EmittedOrders:
    """What the comparison stored for a later release's replay to compare with."""
    key = output_key(DEPLOYMENT, paper.day.run, paper.at, REPLAY_STAGE, EMITTED_OUTPUT)
    (found,) = decode_output(paper.world.store.get(key), EmittedOrders).entries
    return found


def test_the_orders_the_replay_emitted_are_stored_with_the_caps_it_read(paper: Paper) -> None:
    one, two = paper.order(1), paper.order(2, -10, instrument=USO)
    paper.plans(one, two)
    paper.sends(one, two)
    paper.emits(one, two, refused=(two,))
    paper.replay._store.create(caps_key(ACCOUNT), b"the caps then", "")
    paper.compare()
    found = emitted(paper)
    (kept,) = found.decisions
    # The replay's own orders past its gate, whatever paper sent.
    assert (kept.end, kept.orders) == (Emitted.REPLAYED, (one,))
    assert (found.release, found.caps) == ("r1", (b"the caps then",))
    assert kept.caps_sha256 == sha256_of(b"the caps then")
    assert found.session == paper.at.date()


def test_a_decision_the_replay_could_not_read_stores_no_orders_as_unread(paper: Paper) -> None:
    paper.fault = ReplayUnreadable("a file is gone")
    paper.compare()
    (kept,) = emitted(paper).decisions
    assert (kept.end, kept.orders, kept.caps_sha256) == (Emitted.UNREAD, (), None)


def test_a_replay_that_halted_where_the_session_did_not_stores_no_baseline(paper: Paper) -> None:
    """A later release that does not halt there would else be compared with no orders at all."""
    paper.replay._store.create(caps_key(ACCOUNT), b"the caps then", "")
    paper.replay_halts = {SEND_STAGE: "no such file"}
    paper.compare()
    (kept,) = emitted(paper).decisions
    assert (kept.end, kept.orders) == (Emitted.UNREAD, ())


def test_a_halt_both_replays_stored_is_kept_beside_the_orders(paper: Paper) -> None:
    paper.replay._store.create(caps_key(ACCOUNT), b"the caps then", "")
    paper.replay_halts = {SEND_STAGE: "the caps refuse it"}
    paper.compare(halt="the caps refuse it")
    (kept,) = emitted(paper).decisions
    assert (kept.end, kept.halts) == (Emitted.REPLAYED, (f"{SEND_STAGE}: the caps refuse it",))


def test_a_replay_whose_folder_held_no_caps_stores_its_decision_as_unread(paper: Paper) -> None:
    paper.plans(paper.order(1))
    paper.sends(paper.order(1))
    paper.emits(paper.order(1))
    assert paper.compare().end is Compared.MATCHED
    (kept,) = emitted(paper).decisions
    assert (kept.end, kept.orders) == (Emitted.UNREAD, ())


def test_a_decision_halted_before_its_send_stage_stores_no_orders_as_halted(paper: Paper) -> None:
    paper.compare(halt=SAID, early=INPUTS[0])
    (kept,) = emitted(paper).decisions
    assert (kept.end, kept.orders) == (Emitted.HALTED, ())


def test_a_decision_with_no_order_on_either_side_matches(paper: Paper) -> None:
    paper.plans(off=(CHAN,))
    paper.emits()
    found = paper.compare()
    assert found.end is Compared.MATCHED
    assert found.why == "paper and the replay sent no orders"


def test_orders_match_by_id_whatever_place_each_side_lists_them_in(paper: Paper) -> None:
    one, two = paper.order(1), paper.order(2, -10, instrument=USO)
    paper.plans(two, one)
    paper.sends(two, one)
    paper.emits(one, two)
    assert paper.compare().end is Compared.MATCHED


def test_an_order_neither_gate_passed_matches(paper: Paper) -> None:
    one = paper.order(1)
    paper.plans(one)
    add(paper.paper, verdict(one.client_order_id, approved=False), paper.at)
    paper.emits(one, refused=(one,))
    assert paper.compare().end is Compared.MATCHED


# 1. An order paper sent that the replay did not emit


NONCE = "ab" * 16
# What a decision says where a broker's fault halted the send and every order was sent.
HALTED = f"no order differs, and {SEND_STAGE} stored a halt on paper"


def standing(kind: str, paper: Paper) -> Record:
    """A record that stops every strategy, of `kind`."""
    return {
        "hold": HoldEntry(FIRING, "the book differs"),
        "pull": SwitchPullEntry('"p"', paper.before, "a drill", BY),
        # What `ithildin switch pull` journals, and the one kind this release writes.
        "named": SwitchPullNamedEntry('"n"', paper.before, "drill", NONCE, True, "a drill", BY),
        "stop": StopFiredEntry("a" * 32, None, None, None, None, "the loss passed its limit"),
    }[kind]


def test_1_an_extra_order_is_a_found_error(paper: Paper) -> None:
    one = paper.order(1)
    paper.plans(one)
    paper.sends(one)
    paper.emits()
    found = paper.compare()
    assert found.end is Compared.DIFFERS
    name = one.client_order_id
    assert found.why == f"order {name} was sent on paper and the replay did not emit it"
    assert pages(paper) == [PAPER_DIFFERS.row]


@pytest.mark.parametrize("emitted", [False, True])
@pytest.mark.parametrize(
    ("kind", "said"),
    [
        ("hold", "the hold"),
        ("pull", "the kill switch pulled"),
        ("named", "the kill switch pulled"),
        ("stop", "the loss stop fired"),
        ("off", f"{CHAN} switched off"),
    ],
)
def test_1_an_order_sent_while_a_control_stood_is_a_found_error_whatever_the_replay_did(
    paper: Paper, kind: str, said: str, emitted: bool
) -> None:
    """The replay reads no blob of these, so it repeats the fault and its orders agree."""
    seq = paper.on_both(off_entry(paper) if kind == "off" else standing(kind, paper))
    one = paper.order(1)
    paper.plans(one)
    paper.sends(one)
    paper.emits(*([one] if emitted else []))
    found = paper.compare()
    assert found.end is Compared.DIFFERS
    name = one.client_order_id
    assert found.why == f"order {name} was sent on paper past {said} at entry {seq}"
    assert pages(paper) == [PAPER_DIFFERS.row]
    assert f"in {CHAN}." in paper.alarms[0].reason


@pytest.mark.parametrize("kind", ["hold", "pull", "named", "stop", "off"])
def test_1_a_control_that_ended_before_the_order_or_began_after_it_is_no_error(
    paper: Paper, kind: str
) -> None:
    def began() -> Record:
        return off_entry(paper) if kind == "off" else standing(kind, paper)

    seq = paper.on_both(began())
    paper.on_both(on_entry(paper) if kind == "off" else clears(kind, paper, seq))
    one = paper.order(1)
    paper.plans(one)
    paper.sends(one)
    paper.journals(began() if kind != "off" else off_entry(paper, later=1))
    paper.emits(one)
    found = paper.compare()
    assert found.end is Compared.MATCHED, found.why


def test_1_another_strategys_switch_off_is_no_error(paper: Paper) -> None:
    paper.on_both(off_entry(paper, OTHER))
    one = paper.order(1)
    paper.plans(one)
    paper.sends(one)
    paper.emits(one)
    assert paper.compare().end is Compared.MATCHED


@pytest.mark.parametrize("back", [timedelta(minutes=10), timedelta(days=1)])
def test_1_an_order_at_a_time_the_plan_does_not_list_is_the_last_decisions_error(
    paper: Paper, back: timedelta
) -> None:
    paper.decisions = (paper.day.early, paper.at)
    paper.stored()
    paper.day.store(RISK_STAGE, paper.day.early, SAID)
    for name in (*INPUTS, SEND_STAGE):
        if name != RISK_STAGE:
            paper.day.store(name, paper.day.early, SAID if name == SEND_STAGE else None)
    stray = planned(1, 10, strategy=OTHER, at=paper.at - back)
    paper.plans()
    paper.sends(stray)
    paper.emits()
    early, last = paper.session().decisions
    assert early.end is Compared.MATCHED, early.why
    assert last.end is Compared.DIFFERS
    assert f"order {stray.client_order_id} was sent on paper" in last.why
    assert f"in {OTHER}." in paper.alarms[0].reason


def test_1_an_order_of_this_session_journaled_the_evening_before_is_an_error(paper: Paper) -> None:
    paper.plans()
    paper.emits()
    stray = planned(1, 10, at=paper.at - timedelta(minutes=10))
    add(paper.paper, SendingEntry(stray.client_order_id), paper.at - timedelta(days=1))
    assert paper.compare().end is Compared.DIFFERS


def test_1_an_earlier_sessions_order_is_not_this_sessions(paper: Paper) -> None:
    paper.plans()
    paper.emits()
    before = paper.at - timedelta(days=1)
    add(paper.paper, SendingEntry(planned(1, 10, at=before).client_order_id), before)
    found = paper.compare()
    assert found.end is Compared.MATCHED, found.why


def test_1_an_order_sent_past_a_pull_that_may_have_ended_is_a_found_error(paper: Paper) -> None:
    # The store cannot say whether the second pull still stood. Read as ended, it would hide the
    # order, and read as standing it pages, which costs a look.
    for tag in ('"p"', '"q"'):
        paper.on_both(SwitchPullEntry(tag, paper.before, "a drill", BY))
    paper.on_both(SwitchClearEntry('"p"', paper.before, "done", BY))
    one = paper.order(1)
    paper.plans(one)
    paper.sends(one)
    paper.emits(one)
    assert paper.compare().end is Compared.DIFFERS


def test_1_a_listed_decisions_order_is_judged_at_its_own_decision_alone(paper: Paper) -> None:
    """The early decision halted before its send stage, so its order is that decision's error."""
    sent_early(paper)
    paper.plans()
    paper.emits()
    early, last = paper.session().decisions
    assert early.end is Compared.DIFFERS and last.end is Compared.MATCHED, last.why


def sent_early(paper: Paper) -> OrderIntent:
    """An order of `OTHER` sent at an earlier decision whose risk stage had halted."""
    early = paper.day.early
    paper.decisions = (early, paper.at)
    paper.stored()
    for name in (*INPUTS, SEND_STAGE):
        paper.day.store(name, early, SAID if name in (RISK_STAGE, SEND_STAGE) else None)
    one = planned(1, 10, strategy=OTHER, at=early)
    for journal in (paper.paper, paper.replay):
        add(journal, SendingEntry(one.client_order_id), early)
    return one


def test_1_an_order_the_replays_gate_refused_is_not_one_it_emitted(paper: Paper) -> None:
    one = paper.order(1)
    paper.plans(one)
    paper.sends(one)
    paper.emits(one, refused=(one,))
    found = paper.compare()
    assert found.end is Compared.DIFFERS and "did not emit it" in found.why


# 2 and 3. Which record explains an order paper did not send, and when it must stand


def missing(paper: Paper, *orders: OrderIntent, off: tuple[str, ...] = ()) -> None:
    """The replay emits `orders`, and paper plans none of them."""
    paper.plans(off=off)
    paper.emits(*orders)


def every(kind: str, paper: Paper) -> Record:
    """A record that explains every order of its decision, of `kind`."""
    at = paper.at
    return {
        "takeover": lambda: TakeoverEntry("t", 2, None, None, at, REF, ()),
        "unmatched order": lambda: unmatched_order(foreign()),
        "unmatched fill": lambda: unmatched_fill(fill("x-1", "x-1", at=at)),
        "unmatched record": lambda: unmatched_record(broker_record()),
        "outside fill": lambda: outside_fill(2, off=2),
    }.get(kind, lambda: standing(kind, paper))()


KINDS = (
    ("hold", "the hold"),
    ("pull", "the kill switch pulled"),
    ("stop", "the loss stop fired"),
    ("takeover", "the takeover"),
    ("unmatched order", "the broker's own record"),
    ("unmatched fill", "the broker's own record"),
    ("unmatched record", "the broker's own record"),
    ("outside fill", "the outside fill"),
)


@pytest.mark.parametrize(("kind", "said"), KINDS)
def test_3_each_record_that_stops_the_account_explains_every_order(
    paper: Paper, kind: str, said: str
) -> None:
    one, two = paper.order(1), paper.order(2, strategy=OTHER)
    missing(paper, one, two)
    seq = paper.journals(every(kind, paper))
    found = paper.compare()
    assert found.end is Compared.EXPLAINED, found.why
    assert found.why == "; ".join(
        f"order {o.client_order_id} was not sent on paper, which {said} at entry {seq} explains"
        for o in (one, two)
    )
    assert pages(paper) == []


@pytest.mark.parametrize("kind", [kind for kind, _ in KINDS])
def test_2_a_record_counts_up_to_the_end_of_the_send_stage_and_no_later(
    paper: Paper, kind: str
) -> None:
    missing(paper, paper.order(1))
    paper.journals(every(kind, paper), ENDED + timedelta(microseconds=1))
    late = paper.compare()
    assert late.end is Compared.DIFFERS, late.why
    assert late.why.endswith(
        "was emitted by the replay and not sent on paper, and no record explains it"
    )
    assert pages(paper) == [PAPER_DIFFERS.row]


@pytest.mark.parametrize("kind", [kind for kind, _ in KINDS])
def test_2_a_record_at_the_very_end_of_the_send_stage_counts(paper: Paper, kind: str) -> None:
    missing(paper, paper.order(1))
    paper.journals(every(kind, paper), ENDED)
    assert paper.compare().end is Compared.EXPLAINED


@pytest.mark.parametrize("kind", ["takeover", "unmatched order", "unmatched fill", "outside fill"])
def test_3_a_brokers_record_from_before_the_decision_explains_nothing(
    paper: Paper, kind: str
) -> None:
    """The replay's copy of the journal holds it too, so it stopped neither side."""
    paper.on_both(every(kind, paper))
    missing(paper, paper.order(1))
    assert paper.compare().end is Compared.DIFFERS


def clears(kind: str, paper: Paper, seq: int) -> Record:
    return {
        "hold": lambda: ClearEntry(FIRING, None, "put right", BY),
        "pull": lambda: SwitchClearEntry('"p"', paper.before, "done", BY),
        "named": lambda: SwitchClearNamedEntry('"n"', paper.before, "drill", NONCE, "done", BY),
        "stop": lambda: StopClearedEntry(seq, "looked at", BY),
    }[kind]()


@pytest.mark.parametrize("kind", ["hold", "pull", "named", "stop"])
def test_3_a_clear_before_the_end_ends_a_record_and_a_later_one_erases_none(
    paper: Paper, tmp_path: Path, kind: str
) -> None:
    missing(paper, paper.order(1))
    seq = paper.journals(standing(kind, paper))
    paper.journals(clears(kind, paper, seq), timedelta(seconds=5))
    assert paper.compare().end is Compared.DIFFERS
    other = Paper(_PaperWorld(tmp_path / "later"))
    missing(other, other.order(1))
    seq = other.journals(standing(kind, other))
    other.journals(clears(kind, other, seq), ENDED + timedelta(seconds=1))
    assert other.compare().end is Compared.EXPLAINED


def test_3_a_pull_that_may_have_ended_explains_nothing(paper: Paper) -> None:
    # Two pulls and a clear share one stored second, so the store cannot say whether the second
    # pull still stood. Read as standing, it would explain every order until a later clear.
    missing(paper, paper.order(1))
    for tag in ('"p"', '"q"'):
        paper.journals(SwitchPullEntry(tag, paper.before, "a drill", BY))
    paper.journals(SwitchClearEntry('"p"', paper.before, "done", BY))
    assert paper.compare().end is Compared.DIFFERS


def test_3_a_hold_journaled_after_the_clear_that_released_it_explains_nothing(
    paper: Paper,
) -> None:
    """Recover journals a blob it found with no entry, which a clear may have released first."""
    paper.on_both(clears("hold", paper, 0))
    missing(paper, paper.order(1))
    paper.journals(standing("hold", paper))
    assert paper.compare().end is Compared.DIFFERS


@pytest.mark.parametrize("kind", ["hold", "pull", "stop"])
def test_3_one_of_two_records_cleared_leaves_the_other_standing(paper: Paper, kind: str) -> None:
    missing(paper, paper.order(1))
    first = paper.journals(standing(kind, paper))
    second = paper.journals(
        {
            "hold": HoldEntry(FIRING.replace("book_differs", "quote_aged"), "a quote aged"),
            "pull": SwitchPullEntry('"q"', paper.at, "a second drill", BY),
            "stop": StopFiredEntry("b" * 32, None, None, None, None, "the loss passed its limit"),
        }[kind]
    )
    paper.journals(clears(kind, paper, first))
    found = paper.compare()
    assert found.end is Compared.EXPLAINED, found.why
    assert f"at entry {second} explains" in found.why


def off_entry(paper: Paper, strategy: str = CHAN, later: int = 0) -> StrategyOffEntry:
    """A switch-off, or the one `later` minutes after it, whose blob has a tag of its own."""
    stored_at = paper.before + timedelta(minutes=later)
    return StrategyOffEntry(strategy, f'"off-{later}"', stored_at, "a drill", BY)


def on_entry(paper: Paper, later: int = 0, strategy: str = CHAN) -> StrategyOnEntry:
    """The switch-on of the switch-off `off_entry` gives."""
    off = off_entry(paper, strategy, later=later)
    return StrategyOnEntry(strategy, off.off, off.stored_at, "done", BY)


def test_3_a_strategy_off_explains_its_own_orders_alone(paper: Paper) -> None:
    mine, others = paper.order(1), paper.order(2, strategy=OTHER)
    seq = paper.on_both(off_entry(paper))
    missing(paper, mine, others)
    found = paper.compare()
    assert found.end is Compared.DIFFERS
    assert others.client_order_id in found.why and mine.client_order_id not in found.why
    # Its page names the strategy with the order nothing explains, and never the one held back.
    assert pages(paper) == [PAPER_DIFFERS.row]
    assert f"in {OTHER}." in paper.alarms[0].reason and CHAN not in paper.alarms[0].reason
    assert seq


def test_3_with_one_strategy_held_back_and_another_trading_only_the_firsts_order_is_missing(
    paper: Paper,
) -> None:
    mine, others = paper.order(1), paper.order(2, strategy=OTHER)
    seq = paper.on_both(off_entry(paper))
    paper.plans(others, off=(CHAN,))
    paper.sends(others)
    paper.emits(mine, others)
    found = paper.compare()
    assert found.end is Compared.EXPLAINED
    assert found.why == (
        f"order {mine.client_order_id} was not sent on paper, which {CHAN} switched off at entry "
        f"{seq} explains"
    )


@pytest.mark.parametrize(
    ("switched", "off"),
    [
        ("off0 on0", False),
        # The second switch-off wrote over the first, so the switch-on names the second alone.
        ("off0 off1 on1", False),
        ("off0 off1 on1 off2", True),
        ("off0 on0 off1", True),
        ("off0 on0 off1 on1", False),
        # A switch-on journaled first ends the switch-off it names, and no later one.
        ("on0 off0", False),
        ("off1 on0", True),
    ],
)
def test_3_a_switch_on_ends_every_switch_off_up_to_the_one_it_names(
    paper: Paper, switched: str, off: bool
) -> None:
    for step in switched.split():
        paper.on_both((off_entry if "off" in step else on_entry)(paper, later=int(step[-1])))
    missing(paper, paper.order(1))
    assert paper.compare().end is (Compared.EXPLAINED if off else Compared.DIFFERS)


def test_3_another_strategys_switch_on_ends_no_switch_off(paper: Paper) -> None:
    paper.on_both(off_entry(paper))
    paper.on_both(on_entry(paper, later=1, strategy=OTHER))
    missing(paper, paper.order(1))
    assert paper.compare().end is Compared.EXPLAINED


def test_3_an_order_paper_abandoned_is_explained_and_no_other(paper: Paper) -> None:
    one, two = paper.order(1), paper.order(2, -10, instrument=USO)
    paper.plans(one, two)
    paper.journals(AbandonedEntry(one.client_order_id, "a quote is 9 seconds old"))
    paper.emits(one, two)
    found = paper.compare()
    assert found.end is Compared.DIFFERS
    assert two.client_order_id in found.why and one.client_order_id not in found.why


@pytest.mark.parametrize(
    "why", ["a quote is 9 seconds old at its check", "the market-on-close cutoff has passed"]
)
def test_3_an_aged_quote_and_a_passed_cutoff_are_explained(paper: Paper, why: str) -> None:
    """Each ends an order `abandoned` with no refusing verdict, and halts the send stage."""
    one = paper.order(1)
    paper.plans(one)
    paper.journals(AbandonedEntry(one.client_order_id, why))
    paper.emits(one)
    found = paper.compare(halt=why)
    assert found.end is Compared.EXPLAINED
    assert "which its abandoned entry explains" in found.why
    assert f"Beside that, {SEND_STAGE} stored a halt on paper: {why}" in found.why
    assert pages(paper) == []


def test_3_an_order_paper_alone_refused_is_a_found_error_and_its_partner_is_not(
    paper: Paper,
) -> None:
    refused, partner = paper.order(1), paper.order(2, -10, instrument=USO)
    paper.plans(refused, partner)
    paper.journals(verdict(refused.client_order_id, approved=False))
    paper.journals(AbandonedEntry(refused.client_order_id, "refused"))
    paper.journals(AbandonedEntry(partner.client_order_id, "its partner was refused"))
    paper.emits(refused, partner)
    found = paper.compare(halt="the gate refused an order")
    assert found.end is Compared.DIFFERS
    assert refused.client_order_id in found.why and partner.client_order_id not in found.why
    assert pages(paper) == [PAPER_DIFFERS.row]


@pytest.mark.parametrize("stop", [StopState.UNREADABLE, StopState.FIRED])
def test_3_an_order_refused_over_a_stop_the_journal_does_not_hold_is_explained_by_the_halt(
    paper: Paper, stop: StopState
) -> None:
    one = paper.order(1)
    paper.plans(one)
    refusal = verdict(one.client_order_id, approved=False)
    paper.journals(replace(refusal, stop=stop))
    paper.emits(one)
    found = paper.compare(halt="the gate refused the order over the loss stop")
    assert found.end is Compared.EXPLAINED, found.why
    assert pages(paper) == []


@pytest.mark.parametrize("kind", ["hold", "pull", "named", "stop", "off"])
def test_3_a_refused_order_is_explained_by_a_control_that_stood(paper: Paper, kind: str) -> None:
    one = paper.order(1)
    paper.plans(one)
    paper.journals(verdict(one.client_order_id, approved=False))
    paper.journals(off_entry(paper) if kind == "off" else standing(kind, paper))
    paper.emits(one)
    assert paper.compare(halt="the gate refused an order").end is Compared.EXPLAINED


def test_3_a_send_halt_with_no_other_record_explains_every_order(paper: Paper) -> None:
    """A send stage that takes over from a lost runner halts, and can leave no `takeover`."""
    missing(paper, paper.order(1), paper.order(2, strategy=OTHER))
    found = paper.compare(halt="taken over from a runner that is gone")
    assert found.end is Compared.EXPLAINED
    assert found.why.count("which the halt paper's send stage stored explains") == 2


# 4. An order paper's gate passed that never reached `sending`


def test_4_a_passed_order_that_was_never_sent_needs_a_record(paper: Paper) -> None:
    one = paper.order(1)
    paper.plans(one)
    paper.journals(verdict(one.client_order_id))
    paper.emits(one)
    assert paper.compare().end is Compared.DIFFERS


def test_4_a_passed_order_that_was_abandoned_is_explained(paper: Paper) -> None:
    one = paper.order(1)
    paper.plans(one)
    paper.journals(verdict(one.client_order_id))
    paper.journals(AbandonedEntry(one.client_order_id, "the cutoff passed"))
    paper.emits(one)
    assert paper.compare().end is Compared.EXPLAINED


@pytest.mark.parametrize(
    ("after", "end"),
    [
        (ENDED, Compared.EXPLAINED),
        (ENDED + timedelta(microseconds=1), Compared.MATCHED),
    ],
)
def test_4_an_order_sent_then_abandoned_counts_as_sent_unless_the_stage_abandoned_it(
    paper: Paper, after: timedelta, end: Compared
) -> None:
    one = paper.order(1)
    paper.plans(one)
    paper.sends(one)
    paper.journals(AbandonedEntry(one.client_order_id, "given up"), after)
    paper.emits(one)
    assert paper.compare().end is end


# 5. An order both sides hold that differs in a field


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("instrument", USO),
        ("qty", Decimal(7)),
        ("type", OrderType.MARKET_ON_CLOSE),
        ("time_in_force", TimeInForce.CLS),
    ],
)
def test_5_an_order_that_differs_in_a_field_is_a_found_error_beside_a_takeover(
    paper: Paper, field: str, value: object
) -> None:
    one = paper.order(1)
    changed = replace(one, **{field: value})
    paper.plans(changed)
    paper.sends(changed)
    paper.journals(every("takeover", paper))
    paper.emits(one)
    found = paper.compare()
    assert found.end is Compared.DIFFERS
    assert found.why.startswith(f"order {one.client_order_id} has another {field}: ")
    assert pages(paper) == [PAPER_DIFFERS.row]
    assert CHAN in paper.alarms[0].reason


# A close of what a broker's trade left


def test_a_close_both_sides_sent_matches_and_one_paper_alone_sent_differs(
    paper: Paper, tmp_path: Path
) -> None:
    for sent_by_replay in (True, False):
        one = Paper(_PaperWorld(tmp_path / str(sent_by_replay)))
        leg = one.order(1, -10)
        planted = close(leg, fill=2, at=one.at)
        one.on_both(off_entry(one))
        one.journals(planted)
        one.sends(leg)
        if sent_by_replay:
            add(one.replay, planted, one.at)
            add(one.replay, verdict(leg.client_order_id), one.at)
        found = one.compare()
        assert found.end is (Compared.MATCHED if sent_by_replay else Compared.DIFFERS), found.why


@pytest.mark.parametrize("kind", ["hold", "pull", "named"])
def test_a_close_sent_past_a_hold_or_a_pull_is_a_found_error(paper: Paper, kind: str) -> None:
    leg = paper.order(1, -10)
    paper.on_both(off_entry(paper))
    seq = paper.on_both(standing(kind, paper))
    paper.journals(close(leg, fill=2, at=paper.at))
    paper.sends(leg)
    add(paper.replay, close(leg, fill=2, at=paper.at), paper.at)
    add(paper.replay, verdict(leg.client_order_id), paper.at)
    found = paper.compare()
    assert found.end is Compared.DIFFERS and f"at entry {seq}" in found.why


def test_a_close_both_sides_sent_past_a_fired_loss_stop_matches(paper: Paper) -> None:
    """The gate lets a close past a fired loss stop, so one counts against no close."""
    leg = paper.order(1, -10)
    paper.on_both(off_entry(paper))
    paper.on_both(standing("stop", paper))
    paper.journals(close(leg, fill=2, at=paper.at))
    paper.sends(leg)
    add(paper.replay, close(leg, fill=2, at=paper.at), paper.at)
    add(paper.replay, verdict(leg.client_order_id), paper.at)
    found = paper.compare()
    assert found.end is Compared.MATCHED, found.why


def test_a_close_paper_abandoned_is_explained(paper: Paper) -> None:
    leg = paper.order(1, -10)
    paper.on_both(off_entry(paper))
    paper.journals(close(leg, fill=2, at=paper.at))
    paper.journals(AbandonedEntry(leg.client_order_id, "the cutoff passed"))
    add(paper.replay, close(leg, fill=2, at=paper.at), paper.at)
    add(paper.replay, verdict(leg.client_order_id), paper.at)
    found = paper.compare()
    assert found.end is Compared.EXPLAINED and "its abandoned entry" in found.why


def test_a_strategy_off_never_explains_a_missing_order_of_a_close(paper: Paper) -> None:
    """A close goes out only while its strategy is off, so the switch is no reason to miss it."""
    leg = paper.order(1, -10)
    paper.on_both(off_entry(paper))
    paper.plans(off=(CHAN,))
    add(paper.replay, close(leg, fill=2, at=paper.at), paper.at)
    add(paper.replay, verdict(leg.client_order_id), paper.at)
    found = paper.compare()
    assert found.end is Compared.DIFFERS and leg.client_order_id in found.why


@pytest.mark.parametrize(
    ("kind", "end"),
    [("stop", Compared.DIFFERS), ("hold", Compared.EXPLAINED), ("named", Compared.EXPLAINED)],
)
def test_a_fired_loss_stop_never_explains_a_missing_order_of_a_close(
    paper: Paper, kind: str, end: Compared
) -> None:
    """A close goes out past a fired stop, so only a hold or a pull is a reason to miss it."""
    leg, own = paper.order(1, -10), paper.order(1, strategy=OTHER)
    paper.on_both(off_entry(paper))
    seq = paper.on_both(standing(kind, paper))
    paper.plans(own, off=(CHAN,))
    paper.emits(own)
    add(paper.replay, close(leg, fill=2, at=paper.at), paper.at)
    add(paper.replay, verdict(leg.client_order_id), paper.at)
    found = paper.compare()
    assert found.end is end, found.why
    assert leg.client_order_id in found.why
    if end is Compared.DIFFERS:
        # The stop still explains the decision's own order, so only the close is at fault.
        assert own.client_order_id not in found.why
    else:
        assert found.why.count(f"at entry {seq} explains") == 2


@pytest.mark.parametrize(("kind", "said"), [one for one in KINDS if one[0] != "stop"])
def test_every_record_but_a_fired_stop_explains_a_missing_order_of_a_close(
    paper: Paper, kind: str, said: str
) -> None:
    leg = paper.order(1, -10)
    paper.on_both(off_entry(paper))
    seq = paper.journals(every(kind, paper))
    # A second record that stands too is not the one named.
    paper.journals(HoldEntry(FIRING.replace("book_differs", "quote_aged"), "a quote aged"))
    add(paper.replay, close(leg, fill=2, at=paper.at), paper.at)
    add(paper.replay, verdict(leg.client_order_id), paper.at)
    found = paper.compare()
    assert found.end is Compared.EXPLAINED, found.why
    assert f"which {said} at entry {seq} explains" in found.why


@pytest.mark.parametrize(
    ("stop", "end"),
    [
        (StopState.ABSENT, Compared.DIFFERS),
        (StopState.FIRED, Compared.DIFFERS),
        (StopState.UNREADABLE, Compared.EXPLAINED),
    ],
)
def test_a_close_paper_alone_refused_is_explained_only_by_a_stop_it_could_not_read(
    paper: Paper, stop: StopState, end: Compared
) -> None:
    leg = paper.order(1, -10)
    paper.on_both(off_entry(paper))
    paper.journals(close(leg, fill=2, at=paper.at))
    refusal = verdict(leg.client_order_id, approved=False)
    if stop is StopState.UNREADABLE:
        refusal = replace(refusal, verdict=replace(refusal.verdict, limit=Limit.STOP))
    paper.journals(replace(refusal, stop=stop))
    add(paper.replay, close(leg, fill=2, at=paper.at), paper.at)
    add(paper.replay, verdict(leg.client_order_id), paper.at)
    found = paper.compare(halt="the gate refused the close")
    assert found.end is end, found.why


@pytest.mark.parametrize(
    ("ours", "end"),
    [
        ("loss stop stands: entry 5 fired it on 950. `--fired 5` clears it", Compared.DIFFERS),
        # An entry only one side journaled moves the firing's number, and paper's alarm can fail.
        ("loss stop stands: entry 4 fired it on 950. `--fired 4` clears it", Compared.DIFFERS),
        (
            "loss stop stands: entry 5 fired it on 950. `--fired 5` clears it. The alarm could not "
            "be sent: TimeoutError",
            Compared.DIFFERS,
        ),
        ("loss stop unreadable: 503", Compared.EXPLAINED),
        # Only an entry's number is left out, so another number still tells two halts apart.
        ("loss stop stands: entry 5 fired it on 990. `--fired 5` clears it", Compared.EXPLAINED),
    ],
)
def test_a_halt_both_send_stages_stored_explains_no_missing_close(
    paper: Paper, ours: str, end: Compared
) -> None:
    """A fired stop halts both sides once the close has gone, so it is no reason to miss one."""
    leg = paper.order(1, -10)
    paper.on_both(off_entry(paper))
    paper.on_both(standing("stop", paper))
    paper.journals(close(leg, fill=2, at=paper.at))
    add(paper.replay, close(leg, fill=2, at=paper.at), paper.at)
    add(paper.replay, verdict(leg.client_order_id), paper.at)
    paper.replay_halts[SEND_STAGE] = (
        "loss stop stands: entry 5 fired it on 950. `--fired 5` clears it"
    )
    found = paper.compare(halt=ours)
    assert found.end is end, found.why
    assert pages(paper) == ([PAPER_DIFFERS.row] if end is Compared.DIFFERS else [])


def test_two_halts_naming_other_entries_are_no_match_where_no_order_is_missing(
    paper: Paper,
) -> None:
    paper.plans()
    paper.emits()
    paper.replay_halts[SEND_STAGE] = "loss stop stands: entry 5 fired it"
    found = paper.compare(halt="loss stop stands: entry 4 fired it")
    assert found.end is Compared.EXPLAINED, found.why


def test_a_halt_both_send_stages_stored_still_explains_a_decisions_own_order(paper: Paper) -> None:
    missing(paper, paper.order(1))
    paper.replay_halts[SEND_STAGE] = "the broker refused the read"
    found = paper.compare(halt="the broker refused the read")
    assert found.end is Compared.EXPLAINED, found.why


def test_a_halt_explains_a_close_held_while_a_firing_was_not_stored(paper: Paper) -> None:
    """The store refused a firing's writes, so the send stage halted with no verdict."""
    leg = paper.order(1, -10)
    paper.on_both(off_entry(paper))
    paper.on_both(standing("stop", paper))
    paper.journals(close(leg, fill=2, at=paper.at))
    add(paper.replay, close(leg, fill=2, at=paper.at), paper.at)
    add(paper.replay, verdict(leg.client_order_id), paper.at)
    found = paper.compare(halt="the loss stop's firing could not be stored")
    assert found.end is Compared.EXPLAINED, found.why
    assert "the halt paper's send stage stored explains" in found.why


# 6. A contract suite's orders, and a decision halted before the send stage


def test_6_a_contract_suites_order_changes_nothing(paper: Paper) -> None:
    one, suite = paper.order(1), paper.order(9, strategy=SUITE)
    paper.plans(one)
    paper.sends(one, suite)
    paper.emits(one)
    # A real one carries the suite's own start, a time no plan lists.
    late = planned(8, 10, strategy=SUITE, at=paper.at + timedelta(minutes=3))
    paper.sends(late)
    assert paper.compare().end is Compared.MATCHED
    assert pages(paper) == []


def test_6_a_decision_halted_before_the_send_stage_matches_with_no_replay(paper: Paper) -> None:
    paper.sends(paper.order(9, strategy=SUITE))
    found = paper.compare(halt=SAID, early=RISK_STAGE)
    assert found.end is Compared.MATCHED and f"{RISK_STAGE} stored a halt" in found.why
    assert paper.asked == 0 and pages(paper) == []


def test_6_an_order_sent_past_a_halt_before_the_send_stage_is_a_found_error(paper: Paper) -> None:
    one = paper.order(1)
    paper.plans(one)
    paper.sends(one)
    found = paper.compare(halt=SAID, early=RISK_STAGE)
    assert found.end is Compared.DIFFERS and paper.asked == 0
    assert found.why == (
        f"order {one.client_order_id} was sent on paper past a stored halt. Beside that, "
        f"{RISK_STAGE} said: {SAID}"
    )
    assert pages(paper) == [PAPER_DIFFERS.row]
    assert f"in {CHAN}." in paper.alarms[0].reason


def test_6_an_unlisted_order_of_a_last_decision_halted_early_is_a_found_error(
    paper: Paper,
) -> None:
    paper.sends(planned(1, 10, at=paper.at - timedelta(minutes=10)))
    found = paper.compare(halt=SAID, early=RISK_STAGE)
    assert found.end is Compared.DIFFERS and paper.asked == 0


def test_6_an_order_abandoned_past_a_halt_before_the_send_stage_was_never_sent(
    paper: Paper,
) -> None:
    one = paper.order(1)
    paper.plans(one)
    paper.sends(one)
    paper.journals(AbandonedEntry(one.client_order_id, "a stop was pulled before its call"))
    assert paper.compare(halt=SAID, early=RISK_STAGE).end is Compared.MATCHED


# 7. What cannot be read, and what halts paper's send stage


def test_7_an_unreadable_journal_is_not_compared_even_past_an_early_halt(
    paper: Paper, tmp_path: Path
) -> None:
    for early in (None, RISK_STAGE):
        one = Paper(_PaperWorld(tmp_path / str(early)))
        one.plans()
        one.emits()
        entry = next((one.world.root / "journal" / ACCOUNT).glob("*2.json"))
        entry.write_bytes(b"not an entry")
        found = one.compare(halt=None if early is None else SAID, early=early)
        assert found.end is Compared.UNCOMPARED
        assert found.why.startswith(f"journal {ACCOUNT} could not be read")
        assert pages(one) == [PAPER_UNCOMPARED.row]
        assert "could not read the account's journal" in one.alarms[0].reason


@pytest.mark.parametrize("early", [None, RISK_STAGE])
def test_7_a_worker_that_names_no_account_compares_nothing(paper: Paper, early: str | None) -> None:
    paper.account = None
    paper.plans()
    paper.emits()
    found = paper.compare(halt=None if early is None else SAID, early=early)
    assert found.end is Compared.UNCOMPARED and "names no account" in found.why
    assert pages(paper) == [PAPER_UNCOMPARED.row]
    assert "this monitoring worker names no account or folder" in paper.alarms[0].reason


def test_7_a_missing_send_result_is_not_compared(paper: Paper) -> None:
    paper.plans()
    paper.emits()
    paper.stored()
    key = result_key(DEPLOYMENT, paper.day.run, paper.at, SEND_STAGE)
    (paper.world.root / key).unlink()
    found = paper.judge()
    assert found.end is Compared.UNCOMPARED and key in found.why
    assert pages(paper) == [PAPER_UNCOMPARED.row]
    assert f"could not read {key}" in paper.alarms[0].reason


def test_7_a_send_result_whose_time_cannot_be_read_is_not_compared(
    paper: Paper, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ithildinruntime.core import StoreUnavailable

    paper.plans()
    paper.emits()
    paper.stored()

    def down(key: str) -> object:
        raise StoreUnavailable(key, "no answer")

    monkeypatch.setattr(paper.world.store, "head", down)
    found = paper.judge()
    assert found.end is Compared.UNCOMPARED
    assert "the time" in found.why and "StoreUnavailable" in found.why


def test_7_an_answer_paper_never_stored_is_not_compared(paper: Paper) -> None:
    paper.plans()
    paper.emits()
    paper.unanswered = ((RECOVER_STAGE, "a read of fills"),)
    found = paper.compare()
    assert found.end is Compared.UNCOMPARED
    assert found.why.startswith("paper stored no answer at this decision")
    assert pages(paper) == [PAPER_UNCOMPARED.row]
    assert "the broker's answer to a call the replay made" in paper.alarms[0].reason


@pytest.mark.parametrize(
    "why",
    [
        "the broker refused the call",
        "a read of positions failed",
        "the clock is 9 seconds from the time servers, past its bound",
        "the broker rejected the last order",
    ],
)
def test_7_a_brokers_fault_that_halts_paper_with_no_order_that_differs_is_no_error(
    paper: Paper, why: str
) -> None:
    one = paper.order(1)
    paper.plans(one)
    paper.sends(one)
    paper.emits(one)
    found = paper.compare(halt=why)
    assert found.end is Compared.EXPLAINED
    assert found.why == f"no order differs, and {SEND_STAGE} stored a halt on paper: {why}"
    # The halt pages by itself, from monitoring's own stage, and the comparison adds none.
    assert pages(paper) == []


def test_7_a_replayed_send_that_halts_on_a_call_paper_never_made_is_set_aside(
    paper: Paper,
) -> None:
    missing(paper)
    paper.unanswered = ((SEND_STAGE, "a read of positions"),)
    paper.replay_halts = {SEND_STAGE: "no stored answer"}
    found = paper.compare(halt="the runner is gone")
    assert found.end is Compared.EXPLAINED, found.why


# A halt on the replay alone


def test_a_halt_on_the_replay_alone_is_a_found_error_that_names_every_strategy(
    paper: Paper,
) -> None:
    paper.plans()
    # The halt's own words hold an order's id, which must not narrow what the page names.
    paper.replay_halts = {RISK_STAGE: f"x; order {paper.order(1).client_order_id} is wrong"}
    paper.emits()
    found = paper.compare()
    assert found.end is Compared.DIFFERS
    assert found.why.startswith(f"no order differs, and {RISK_STAGE} stored a halt on the replay")
    assert pages(paper) == [PAPER_DIFFERS.row]
    assert f"in {CHAN}, {OTHER}." in paper.alarms[0].reason


def test_an_order_id_in_a_halt_beside_a_found_error_names_no_strategy(paper: Paper) -> None:
    one = paper.order(1)
    paper.plans(one)
    paper.sends(one)
    paper.emits()
    named = paper.order(2, strategy=OTHER).client_order_id
    paper.replay_halts = {RISK_STAGE: f"x; order {named} is wrong"}
    assert paper.compare().end is Compared.DIFFERS
    assert pages(paper) == [PAPER_DIFFERS.row]
    assert f"in {CHAN}." in paper.alarms[0].reason and OTHER not in paper.alarms[0].reason


def test_a_halt_both_sides_stored_in_the_same_words_matches(paper: Paper) -> None:
    paper.plans()
    paper.emits()
    paper.replay_halts = {SEND_STAGE: "the caps refuse it"}
    assert paper.compare(halt="the caps refuse it").end is Compared.MATCHED


# 10. What each page says


def test_10_the_found_errors_page_says_what_to_do(paper: Paper) -> None:
    one = paper.order(1)
    paper.plans(one)
    paper.sends(one)
    paper.emits()
    paper.compare()
    (alarm,) = paper.alarms
    key = f"runs/{DEPLOYMENT}/{paper.day.run}/{paper.at:%Y%m%dT%H%M%SZ}/{REPLAY_STAGE}/replay.json"
    assert alarm.reason == (
        f"paper's session of 2026-11-30 differs from its replay at 1 of 1 decisions, in {CHAN}. "
        f"The first is the decision of {paper.at:%Y-%m-%dT%H:%M}Z. A session holding the "
        "operator's role next switches off each one `ithildin status` shows on, with `ithildin "
        f"strategy off --account {ACCOUNT} --strategy <s>`, and pulls the kill switch for any "
        f"other. Read {key}"
    )
    pull = "ithildin switch pull --account <account> --name replay-differs"
    assert alarm.step == (
        "Read this alarm's reason now, and run `ithildin status`. Switch off each strategy the "
        "reason names that it shows on, with `ithildin strategy off`. For any other one, pull the "
        "kill switch at once, because a switch-off can end its close after a broker's trade. An "
        "order the switch-off lists as open can still fill at the close. Where one should "
        "not, or where the comparison cannot be read in time, "
        f"pull the kill switch with `{pull}`, which cancels every open order in the account, "
        f"before the cancel cutoff {CANCEL_CUTOFF} minutes before the close. Past the cutoff, "
        "pull at once all the same. Where the comparison says an order went out past a stop or a "
        "stored halt, tell the owner and pull at once, whether or not an order is open"
    )
    # The runbook's step pulls under the same name, which its clear then names.
    runbook = (Path(__file__).parents[1] / "docs/what-a-person-runs.md").read_text(encoding="utf-8")
    assert "ithildin switch pull --account paper1 --name replay-differs --reason" in runbook
    assert (paper.world.root / key).is_file()
    # A redelivered event reads the stored result and pages nothing more.
    paper.judge()
    assert pages(paper) == [PAPER_DIFFERS.row]


def test_10_the_uncompared_page_names_the_session_and_what_could_not_be_read(paper: Paper) -> None:
    paper.plans()
    # The whole page is compared, so none of the reason's own words can reach it.
    name = paper.order(1).client_order_id
    paper.fault = ReplayUnreadable(f"runs/a/b/account.json holds 7 of {name}: BlobMissing")
    paper.compare()
    (alarm,) = paper.alarms
    assert alarm.row == PAPER_UNCOMPARED.row
    key = f"runs/{DEPLOYMENT}/{paper.day.run}/{paper.at:%Y%m%dT%H%M%SZ}/{REPLAY_STAGE}/replay.json"
    assert alarm.reason == (
        "the comparison of paper's session of 2026-11-30 with its replay did not compare 1 of 1 "
        "decisions, so the session does not read as a match. The first is the decision of "
        f"{paper.at:%Y-%m-%dT%H:%M}Z, where the comparison could not read runs/a/b/account.json. "
        f"Read {key}"
    )


def test_10_the_uncompared_page_names_the_first_decision_not_compared(paper: Paper) -> None:
    paper.decisions = (paper.day.early, paper.at)
    paper.stored()
    for name in (*INPUTS, SEND_STAGE):
        paper.day.store(name, paper.day.early)
    paper.fault = ReplayUnreadable("a thing could not be read")
    assert [d.end for d in paper.session().decisions] == [Compared.UNCOMPARED] * 2
    (alarm,) = paper.alarms
    assert "did not compare 2 of 2" in alarm.reason
    assert f"The first is the decision of {paper.day.early:%Y-%m-%dT%H:%M}Z," in alarm.reason


def test_10_a_session_with_both_faults_pages_each(paper: Paper) -> None:
    sent_early(paper)
    paper.fault = ReplayUnreadable("a thing could not be read")
    early, last = paper.session().decisions
    assert (early.end, last.end) == (Compared.DIFFERS, Compared.UNCOMPARED)
    assert pages(paper) == [PAPER_UNCOMPARED.row, PAPER_DIFFERS.row]
    assert "did not compare 1 of 2" in paper.alarms[0].reason
    assert f"at 1 of 2 decisions, in {OTHER}. " in paper.alarms[1].reason


def test_10_the_found_errors_page_names_the_strategies_of_every_decision(paper: Paper) -> None:
    sent_early(paper)
    one = paper.order(1)
    paper.plans(one)
    paper.sends(one)
    paper.emits()
    assert [d.end for d in paper.session().decisions] == [Compared.DIFFERS] * 2
    assert pages(paper) == [PAPER_DIFFERS.row]
    assert f"at 2 of 2 decisions, in {CHAN}, {OTHER}. " in paper.alarms[0].reason
    assert f"{paper.day.early:%Y-%m-%dT%H:%M}Z" in paper.alarms[0].reason


@pytest.mark.parametrize(
    ("why", "said"),
    [
        ("journal paper1 could not be read: it holds 10 of ith-a", "the account's journal"),
        (
            "runs/p/r/x/execution/send/clock-ith-chan-20261130T204000Z-01-1.json could not be read",
            "runs/p/r/x/execution/send/clock-<order>-1.json",
        ),
        (
            "paper journaled ith-chan-20261130T204000Z-01 as sending and the send result lists no "
            "read of the broker's clock it was judged on",
            "the broker's clock as an order was judged on it",
        ),
        (
            "paper stored no answer at this decision to the broker's calls: a read of fills",
            "the broker's answer to a call the replay made",
        ),
        ("the replay's folder is full at 10 bytes", "or write the replay's own folder"),
        ("anything with 10 in it", "an input that the file below names"),
    ],
)
def test_10_what_could_not_be_read_is_named_with_no_order_id_or_quantity(
    why: str, said: str
) -> None:
    assert _unread(why) == said


def test_10_the_other_pages_go_out_on_paper_with_no_words_on_promotion(paper: Paper) -> None:
    paper.plans()
    paper.emits()
    paper.used, paper.took = 80, timedelta(minutes=30, seconds=1)
    assert paper.compare().end is Compared.MATCHED
    assert pages(paper) == [REPLAY_SLOW.row, REPLAY_FULL.row]
    assert all("promotion" not in a.reason and "digest" not in a.reason for a in paper.alarms)
    assert "paper's session of 2026-11-30" in paper.alarms[1].reason


def test_10_a_halt_of_the_comparison_pages_without_the_halts_own_words(
    paper: Paper, monkeypatch: pytest.MonkeyPatch
) -> None:
    paper.plans()
    paper.stored()
    stage = paper.stage()
    secret = f"order {paper.order(1).client_order_id} holds 10"

    def halts(decision: object, report: object) -> object:
        raise Halt(secret)

    monkeypatch.setattr(stage, "_comparing", halts)
    result = stage(_Item(paper.at), lambda: None)
    assert result.halt is not None and result.halt.reason == secret
    assert pages(paper) == [REPLAY_HALT.row]
    reason = paper.alarms[0].reason
    assert "promotion" not in reason
    key = result_key(DEPLOYMENT, paper.day.run, paper.at, REPLAY_STAGE)
    assert reason.endswith(f"Read {key}")


# A run of every handler, and the real replayer in paper's mode


@pytest.fixture
def papers(every_session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN001, ANN201
    """Test 1's run on an account whose broker holds a configuration, as paper's does.

    Each is made in a folder of its own, with the broker's faults it is given.
    """
    from tests.support.replaying import Replaying
    from tests.test_replay import _caps_of

    _caps_of(monkeypatch, {"broker_account": PINS})
    monkeypatch.setattr(
        "ithildinruntime.execution.brokers.simulated.SimulatedBroker.settings",
        lambda self, cash, whitelist=True: settings(),
    )
    return lambda name, faults=None: Replaying(
        every_session, tmp_path / name, mode=Mode.PAPER, faults=faults
    )


@pytest.fixture
def run(papers):  # noqa: ANN001, ANN201
    return papers("run")


def test_paper_matches_its_replay_from_recorded_fills_and_settings(run) -> None:  # noqa: ANN001
    first = run.decide(0)
    sent = only(run.compare(first))
    # The next decision's recover reads the first one's fills from its stored capture.
    second = run.decide(1)
    filled = only(run.compare(second))
    for one in (sent, filled):
        assert one.end is Compared.MATCHED, one.why
    assert sent.why == "paper sent the 2 orders the replay emitted"
    assert run.channel.alarms == []


@pytest.mark.parametrize(
    ("place", "fault", "said"),
    [
        (1, OrderFault.REJECT, "which its abandoned entry explains"),
        (2, OrderFault.REJECT, HALTED),
        (2, OrderFault.LOSE_REQUEST, HALTED),
        (2, OrderFault.LOSE_ANSWER, HALTED),
    ],
)
def test_7_a_brokers_real_fault_on_an_order_is_no_found_error(
    papers,  # noqa: ANN001
    every_session,  # noqa: ANN001
    place: int,
    fault: OrderFault,
    said: str,
) -> None:
    """The run's own send stage meets the fault, which its replay never sees."""
    from tests.support.replication import LOOKBACK, cut
    from tests.test_replay import NAME

    first = papers("plain").made.first
    at = cut(every_session, first, LOOKBACK).decision_at
    run = papers("faulted", Faults(orders={order_id(NAME, at, place): fault}))
    assert run.decide(0) == at
    one = only(run.compare(at))
    assert one.end is Compared.EXPLAINED and said in one.why, one.why
    assert run.channel.alarms == []


def test_paper_replayed_in_shadows_mode_reads_its_settings_wrongly(run) -> None:  # noqa: ANN001
    """Why the replay's worker takes the run's own mode: shadow's broker holds no settings."""
    from tests.test_replay import _replayer

    at = run.decide(0)
    one = only(run.compare(at, _replayer(run)))
    assert one.end is Compared.DIFFERS and f"{RECOVER_STAGE} stored a halt on the replay" in one.why


@pytest.mark.parametrize("kind", ["hold", "pull", "off"])
def test_a_real_replay_repeats_an_order_sent_past_a_control_and_the_journal_shows_it(
    run,  # noqa: ANN001
    kind: str,
) -> None:
    """The entry stands with no blob behind it, as where paper's own read of the blob failed it."""
    from tests.test_replay import NAME, journaled

    when = run.made.days[run.made.first - 1]
    before = datetime(when.year, when.month, when.day, 21, tzinfo=UTC)
    record = {
        "hold": HoldEntry(FIRING, "the book differs"),
        "pull": SwitchPullEntry('"p"', before, "a drill", BY),
        "off": StrategyOffEntry(NAME, '"off"', before, "a drill", BY),
    }[kind]
    seq = journaled(run, record, before)
    one = only(run.compare(run.decide(0)))
    assert one.end is Compared.DIFFERS, one.why
    assert one.why.count("was sent on paper past ") == 2 and f"at entry {seq}" in one.why
    assert [a.row for a in run.channel.alarms] == [PAPER_DIFFERS.row]


def test_a_real_replay_that_plans_nothing_makes_each_order_paper_sent_a_found_error(
    run,  # noqa: ANN001
) -> None:
    at = run.decide(0)
    one = only(run.compare(at, Changed(run.replayer, off_in_the_replay)))
    assert one.end is Compared.DIFFERS and one.why.count("did not emit it") == 2
    assert [a.row for a in run.channel.alarms] == [PAPER_DIFFERS.row]


def test_7_a_missing_broker_file_is_not_compared(run) -> None:  # noqa: ANN001
    from ithildinruntime.journal import ReadEntry

    at = run.decide(0)
    records = [record_of(e) for e in Journal(run.made.store, run.account).read()]
    ref = next(r.ref for r in records if isinstance(r, ReadEntry) and r.stage == SEND_STAGE)
    (run.store_root / ref.key).unlink()
    one = only(run.compare(at))
    assert one.end is Compared.UNCOMPARED and ref.key in one.why
    assert [a.row for a in run.channel.alarms] == [PAPER_UNCOMPARED.row]
    assert ref.key in run.channel.alarms[0].reason


def test_a_real_send_halt_with_every_order_sent_is_no_error(run) -> None:  # noqa: ANN001
    at = run.decide(0)
    _send_halted(run, at, "a read after the last order failed")
    one = only(run.compare(at))
    assert one.end is Compared.EXPLAINED and one.why.startswith("no order differs, and ")
    assert run.channel.alarms == []


@pytest.mark.parametrize(
    ("halted", "end", "said", "rows"),
    [
        (None, Compared.MATCHED, "paper sent the 2 orders the replay emitted", []),
        # The halt keeps the close from being planned, and no entry of the journal says so.
        ("before the plan", Compared.DIFFERS, "no record explains it", [PAPER_DIFFERS.row]),
        ("before the send", Compared.EXPLAINED, "which its abandoned entry explains", []),
        # A fired loss stop halts both sides, but only once the close has gone.
        ("by the loss stop", Compared.MATCHED, "paper sent the 2 orders the replay emitted", []),
    ],
)
def test_a_real_close_after_a_brokers_trade_is_judged_by_what_the_journal_holds(
    run,  # noqa: ANN001
    halted: str | None,
    end: Compared,
    said: str,
    rows: list[str],
) -> None:
    from ithildinruntime.core import (
        DecisionResult,
        decode,
        encode,
        sha256_of,
        strategy_halts_prefix,
    )
    from tests.support.trading import DEPLOYMENT as TRADED
    from tests.support.trading import RUN
    from tests.test_replay import NAME, _brokers_trade, journaled

    run.decide(0)
    _brokers_trade(run, day=1, stands=True)
    store, create = run.made.store, run.made.store.create
    data = encode({"why": "a check"})
    halt = f"{strategy_halts_prefix(run.account, NAME)}a-check.json", data, sha256_of(data)
    if halted == "before the plan":
        create(*halt)
    if halted == "by the loss stop":
        when = datetime.combine(run.made.days[run.made.first + 1], time(9), tzinfo=UTC)
        fired = StopFiredEntry("a" * 32, None, None, None, None, "the loss passed its limit")
        journaled(run, fired, when)

    def halting(key: str, body: bytes, sha256: str) -> object:
        made = create(key, body, sha256)
        if halted == "before the send" and b'"kind":"close"' in body:
            create(*halt)
        return made

    store.create = halting
    at = run.decide(1)
    assert len(Journal(store, run.account).view().closes) == (halted != "before the plan")
    sent = decode(store.get(result_key(TRADED, RUN, at, SEND_STAGE)), DecisionResult)
    stops = None if sent.halt is None else sent.halt.reason
    assert ("loss stop stands" in (stops or "")) is (halted == "by the loss stop"), stops
    one = only(run.compare(at))
    assert one.end is end and said in one.why, one.why
    assert [a.row for a in run.channel.alarms] == rows
