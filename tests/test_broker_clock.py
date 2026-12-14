"""The broker's clock, read before each new order, for #658.

Every figure is made up. A new order goes out only on a clock the broker has
vouched for just before it. These tests hold six things.

1. The rule's edges. The broker's time passes inside the platform's send and
   receive times widened by 2 seconds on each side, and a step past either
   edge halts. A slow round trip widens the window with it.
2. The read itself, which measures its offset from the middle of its round
   trip, refuses figures that disagree, and round-trips through the codec.
3. The order path. A broker clock 3 minutes off journals the order
   `abandoned`, sends nothing, and raises a `ClockFault`. The read is stored
   under the order's own key before it is judged. A read that fails, a store
   that refuses it, and a path with nothing to store it each abandon the
   order too, as halts that are not clock faults.
4. The send stage, which stores each read under its decision, lists it in its
   result, and writes no `quote_aged` hold on a clock fault. Row 259's drill
   of a pair: a clock skewed past the cutoff on the second leg still sends
   the cancel that keeps the pair whole and journals the broker's refusal.
   The kill switch's pass never reads the broker's clock.
5. The breaker, which counts a read that failed and not one the broker
   answered, however far its time.
6. The replay, which judges each stored read as the run did, answers a read
   past the last one stored with its own clock, and does not replay a decision
   where an order shadow journaled as sending has no read listed.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from ithildinruntime.core import (
    BROKER_TOLERANCE,
    CLOCK_FORMAT,
    CLOCK_READ_FAILED,
    CLOCK_READ_UNSTORED,
    SEND_STAGE,
    BlobHeader,
    BlobRef,
    BrokerUnavailable,
    ClockRead,
    CodecError,
    DecisionResult,
    Halt,
    OrderIntent,
    OrderState,
    Outage,
    ReceivedPage,
    Snapshot,
    StageKind,
    account_lease_key,
    broker_clock_fault,
    clock_key,
    decode,
    decode_output,
    encode,
    encode_output,
    kill_switch_key,
    order_id,
    output_key,
    result_key,
    sha256_of,
)
from ithildinruntime.execution.brokers.faults import CancelFault, Faults
from ithildinruntime.execution.brokers.simulated import SimulatedBroker
from ithildinruntime.execution.order_path import ClockFault
from ithildinruntime.execution.sync import clock_keeper
from ithildinruntime.journal import AbandonedEntry, CancelRefusedEntry, SendingEntry, record_of
from ithildinruntime.monitoring import Compared
from ithildinruntime.monitoring.replay import ReplayUnreadable, _clocks
from ithildinruntime.runtime.execution_worker import StoredAnswers, StoredBrokers
from tests.support.fake_broker import accepted
from tests.support.order_world import ACCOUNT as WORLD_ACCOUNT
from tests.support.order_world import AT, NOW, World, order
from tests.support.replaying import Replaying
from tests.support.send_world import CHAN, SendWorld
from tests.support.sim_world import ACCOUNT, FULL, GLD, USO, after, close_of
from tests.support.sim_world import DEPLOYMENT as SIM_DEPLOYMENT
from tests.support.trading import DEPLOYMENT, RUN

US = timedelta(microseconds=1)
# The owner's tolerance in microseconds, written out so a change to it fails here.
EDGE = 2_000_000
DAYS = [FULL, after(FULL), after(FULL, 2)]
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(DAYS)}, USO: {day: 20 for day in DAYS}}
DECIDED = close_of(after(FULL)) - timedelta(minutes=20)
FIRST, SECOND = order_id(CHAN, DECIDED, 1), order_id(CHAN, DECIDED, 2)
SINGLE = {CHAN: {GLD: 3}}
PAIR = {CHAN: {GLD: 3, USO: -5}}
THREE_MINUTES = timedelta(minutes=3)
FAULT = "the broker's clock read"


def read(since: int, round_trip: int = 0, asked: datetime = AT) -> ClockRead:
    """A read whose broker's time is `since` microseconds after the platform asked."""
    return ClockRead.measured(asked + since * US, asked, round_trip, (ReceivedPage(b"{}", asked),))


# 1. The rule's edges


def test_the_tolerance_is_the_owners_two_seconds() -> None:
    assert BROKER_TOLERANCE == timedelta(seconds=2) == EDGE * US


@pytest.mark.parametrize("since", [-EDGE, 0, EDGE], ids=["behind", "even", "ahead"])
def test_a_brokers_time_at_the_tolerances_edge_passes(since: int) -> None:
    assert broker_clock_fault(read(since)) is None


@pytest.mark.parametrize(
    ("since", "side"), [(-EDGE - 1, "behind"), (EDGE + 1, "ahead of")], ids=["behind", "ahead"]
)
def test_a_brokers_time_a_step_past_either_edge_halts(since: int, side: str) -> None:
    fault = broker_clock_fault(read(since))
    assert fault is not None
    assert f"2.000001 seconds {side} the platform's" in fault
    assert "past the tolerance of 2.000000 seconds on each side" in fault


def test_a_slow_round_trip_whose_widened_window_holds_the_brokers_time_passes() -> None:
    """A 5-second answer leaves the broker's time anywhere in those 5 seconds, plus 2 each side."""
    slow = 5_000_000
    passed = read(slow + EDGE, slow)
    # Its offset from the middle of the round trip is past the tolerance, and still it passes.
    assert passed.offset_us == EDGE + slow // 2
    assert broker_clock_fault(passed) is None
    assert broker_clock_fault(read(slow + EDGE + 1, slow)) is not None
    assert broker_clock_fault(read(-EDGE, slow)) is None
    assert broker_clock_fault(read(-EDGE - 1, slow)) is not None


# 2. The read


def test_a_read_measures_its_offset_from_the_middle_of_its_round_trip() -> None:
    made = read(1_000_000, 400_000)
    assert (made.asked_at, made.round_trip_us, made.offset_us) == (AT, 400_000, 800_000)
    assert decode(encode(made), ClockRead) == made


@pytest.mark.parametrize(
    "changes",
    [
        {"offset_us": 1},
        # The offset these times give for a trip of -1, so only the trip's own check refuses it.
        {"round_trip_us": -1, "offset_us": 1},
        {"round_trip_us": 1.0},
        {"offset_us": True},
        {"at": AT.replace(tzinfo=None)},
        {"received": ()},
    ],
    ids=["offset", "negative-trip", "float-trip", "bool-offset", "naive-time", "no-page"],
)
def test_a_read_whose_figures_disagree_is_refused(changes: dict) -> None:
    fields = {
        "at": AT,
        "asked_at": AT,
        "round_trip_us": 0,
        "offset_us": 0,
        "received": (ReceivedPage(b"{}", AT),),
        "whole": True,
    }
    with pytest.raises((ValueError, TypeError)):
        ClockRead(**{**fields, **changes})


def test_each_read_has_a_key_of_its_own_order_and_attempt() -> None:
    key = clock_key(DEPLOYMENT, RUN, DECIDED, SEND_STAGE, FIRST, 2)
    assert key.endswith(f"/execution/send/clock-{FIRST}-2.json")
    with pytest.raises(ValueError, match="cannot be part of a key"):
        clock_key(DEPLOYMENT, RUN, DECIDED, SEND_STAGE, "../escape", 1)


def test_a_read_no_record_can_hold_halts_without_quoting_the_brokers_field() -> None:
    """A field the codec refuses came from the broker, so the halt names the order and no more."""
    planted = "<the broker's planted field>"

    class _Refusing:
        def fresh(self, *_: object) -> object:
            raise CodecError(f"a read holds {planted}")

    stored = clock_keeper(_Refusing(), DEPLOYMENT, RUN, "execution/send", DECIDED)  # type: ignore[arg-type]
    read = ClockRead.measured(AT, AT, 0, (ReceivedPage(b"{}", AT),))
    with pytest.raises(Halt) as raised:
        stored(FIRST, read)
    assert (
        raised.value.reason
        == f"what the broker answered of its clock before {FIRST} is no stored read"
    )
    assert raised.value.__cause__ is None and raised.value.__suppress_context__


# 3. The order path


@pytest.mark.parametrize("skew", [THREE_MINUTES, -THREE_MINUTES], ids=["ahead", "behind"])
def test_a_broker_clock_three_minutes_off_abandons_the_order_and_sends_nothing(
    skew: timedelta,
) -> None:
    world = World()
    world.broker.skew = skew
    with pytest.raises(ClockFault) as fault:
        world.send()
    assert world.submits == 0
    assert world.state() is OrderState.ABANDONED
    assert world.kinds() == ["intent", "verdict", "sending", "abandoned"]
    # The read was stored under the order's own name before it was judged.
    ((name, kept),) = world.clocks.reads
    assert name == world.orders[0].client_order_id
    assert kept.offset_us == skew // US
    assert fault.value.reason.startswith(f"the order {name} is not sent: {FAULT}")
    assert fault.value.reason.endswith(f"The read is stored at clocks/{name}-1.json")
    (abandoned,) = [e for e in world.entries() if isinstance(e, AbandonedEntry)]
    assert FAULT in abandoned.reason


def test_a_broker_clock_at_the_edge_sends_with_the_read_kept() -> None:
    world = World()
    world.broker.skew = BROKER_TOLERANCE
    assert world.send() is OrderState.ACKNOWLEDGED
    ((_, kept),) = world.clocks.reads
    assert kept.offset_us == EDGE
    # The read comes after the `sending` entry and before the submit.
    assert world.broker.calls.index("clock") < world.broker.calls.index("submit")


def test_the_read_follows_the_leases_renewal_so_only_its_own_storing_comes_before_the_call() -> (
    None
):
    world = World()
    lease = account_lease_key(WORLD_ACCOUNT)
    seen: list[str] = []
    world.store.before = lambda n, op, key: seen.append("store" if key != lease else "lease")
    real_clock, real_keep = world.broker.clock, world.clocks

    def clock() -> ClockRead:
        seen.append("clock")
        return real_clock()

    def answer(intent: OrderIntent, n: int) -> object:
        seen.append("submit")
        return accepted(intent, n, world.broker.at)

    def keep(name: str, read: ClockRead) -> BlobRef:
        seen.append("keep")
        return real_keep(name, read)

    world.broker.clock = clock  # type: ignore[method-assign]
    world.clocks = keep  # type: ignore[assignment]
    world.broker.answer = answer
    assert world.send() is OrderState.ACKNOWLEDGED
    after = seen[seen.index("clock") :]
    # The renewal is a write to the lease just before the read, and nothing but the read's own
    # storing comes between the read and the broker's call.
    assert seen[: seen.index("clock")][-1] == "lease"
    assert after[:3] == ["clock", "keep", "submit"]


def test_each_new_order_reads_the_clock_once_after_its_sending_entry() -> None:
    world = World(orders=(order(1, 2), order(2, -3, "USO")))
    kinds: list[list[str]] = []
    real = world.broker.clock

    def read() -> ClockRead:
        kinds.append(world.kinds())
        return real()

    world.broker.clock = read  # type: ignore[method-assign]
    assert world.send(1) is OrderState.ACKNOWLEDGED
    assert world.send(2) is OrderState.ACKNOWLEDGED
    assert [name for name, _ in world.clocks.reads] == [o.client_order_id for o in world.orders]
    assert world.broker.calls.count("clock") == 2
    # Each read comes after its order's `sending` entry, so no check of the pass follows it.
    assert [k[-1] for k in kinds] == ["sending", "sending"]


def test_a_slow_read_with_the_kill_switch_pulled_during_it_sends_nothing() -> None:
    """The read took 8 seconds, past the 5 a pass may take, so the pass is made again whole."""
    world = World()
    real = world.broker.clock

    def slow() -> ClockRead:
        world.clock.elapsed += 8
        world.store.put(kill_switch_key(WORLD_ACCOUNT), b"{}")
        world.broker.reads.pop("clock")
        return real()

    world.broker.reads["clock"] = slow
    with pytest.raises(Halt, match="kill switch"):
        world.send()
    assert world.submits == 0


def test_a_read_that_fails_abandons_the_order_and_halts_as_no_clock_fault() -> None:
    world = World()

    def failed() -> object:
        raise BrokerUnavailable("clock", TimeoutError)

    world.broker.reads["clock"] = failed
    with pytest.raises(Halt) as halted:
        world.send()
    assert not isinstance(halted.value, ClockFault)
    assert "the read of the broker's clock failed" in halted.value.reason
    assert world.submits == 0 and world.clocks.reads == []
    assert world.state() is OrderState.ABANDONED
    # The replay finds an order stopped this way by the start of its `abandoned` reason.
    (abandoned,) = [e for e in world.entries() if isinstance(e, AbandonedEntry)]
    name = world.orders[0].client_order_id
    assert abandoned.reason.startswith(f"the order {name} is not sent: {CLOCK_READ_FAILED}: ")


@pytest.mark.parametrize(
    ("refusal", "said"),
    [
        (Halt("the store is down"), "the store is down"),
        (Outage("the store stopped answering"), "the store stopped answering"),
        (ValueError("bad"), "ValueError"),
    ],
    ids=["halt", "outage", "error"],
)
def test_a_read_the_store_refuses_is_never_judged_and_sends_nothing(
    refusal: BaseException, said: str
) -> None:
    """The clock is skewed too, so a judgement made before the store would say so."""
    world = World()
    world.broker.skew = THREE_MINUTES
    world.clocks.refuse = refusal
    with pytest.raises(Halt) as halted:
        world.send()
    # A store that stopped answering still leaves the order `abandoned`, which a pair needs.
    assert type(halted.value) is Halt
    assert f"the read of the broker's clock was not stored: {said}" in halted.value.reason
    # Only an outage takes the path that tries the `abandoned` once with no page, which says
    # what the journal shows. A refusal or an error is journaled and paged as any halt is.
    shows = "The journal shows"
    assert (shows in halted.value.reason) is isinstance(refusal, Outage)
    assert world.submits == 0
    assert world.state() is OrderState.ABANDONED
    # The replay finds an order stopped this way by the start of its `abandoned` reason.
    (abandoned,) = [e for e in world.entries() if isinstance(e, AbandonedEntry)]
    name = world.orders[0].client_order_id
    assert abandoned.reason.startswith(f"the order {name} is not sent: {CLOCK_READ_UNSTORED}: ")


def test_a_path_with_nothing_to_store_the_read_sends_nothing() -> None:
    world = World()
    path = world.account().path(world.broker, world.report)
    with pytest.raises(Halt, match="nothing stores a read of the broker's clock here"):
        path.send(world.orders[0].client_order_id)
    assert world.submits == 0 and "clock" not in world.broker.calls
    # It stops the order before its `sending` entry, so nothing is left for recover to look up.
    assert "sending" not in world.kinds()


# 4. The send stage


@dataclass
class Skew:
    """A broker clock `skew` from the platform's from its `first`th read on, over any broker."""

    skew: timedelta
    first: int = 1
    reads: int = 0

    def over(self, made: SendWorld):
        return lambda at: _Skewed(made.broker(), self)


class _Skewed:
    def __init__(self, inner: SimulatedBroker, skew: Skew) -> None:
        self._inner, self._skew = inner, skew

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)

    def clock(self) -> ClockRead:
        made = self._inner.clock()
        self._skew.reads += 1
        if self._skew.reads < self._skew.first:
            return made
        at = made.at + self._skew.skew
        return ClockRead.measured(at, made.asked_at, made.round_trip_us, made.received)


class _NoClock(_Skewed):
    def clock(self) -> ClockRead:
        raise AssertionError("the kill switch read the broker's clock")


def world(targets=SINGLE, faults: Faults | None = None) -> SendWorld:
    made = SendWorld(CLOSES, faults=faults or Faults())
    made.ready(DECIDED, targets)
    return made


def reads(made: SendWorld, result: DecisionResult) -> list[tuple[str, ClockRead]]:
    """Each read of the broker's clock the result lists, by its file's name."""
    return [
        (ref.key.rpartition("/")[2], _stored(made.store.blobs[ref.key]))
        for ref in result.outputs
        if "/clock-" in ref.key
    ]


def _stored(data: bytes) -> ClockRead:
    """The one read a stage's file holds."""
    (one,) = decode_output(data, ClockRead).entries
    return one


def test_each_comparison_on_a_good_clock_records_its_offset_in_the_result() -> None:
    made = world(PAIR)
    result = made.send_stage()
    assert result.halt is None, result.halt.reason
    assert result.header.format == CLOCK_FORMAT == 3
    assert [(name, r.offset_us) for name, r in reads(made, result)] == [
        (f"clock-{FIRST}-1.json", 0),
        (f"clock-{SECOND}-1.json", 0),
    ]
    assert made.submits() == [FIRST, SECOND]


def test_row_259_a_broker_clock_three_minutes_ahead_halts_the_decision() -> None:
    made = world()
    result = made.send_attempt(made.sender(brokers=Skew(THREE_MINUTES).over(made)))
    assert result.halt is not None and FAULT in result.halt.reason
    assert (
        f"the broker's clock read {(DECIDED + THREE_MINUTES).isoformat()}, 180.000000 seconds "
        f"ahead of the platform's, which asked at {DECIDED.isoformat()} and had its answer "
        "0.000000 seconds later, past the tolerance of 2.000000 seconds on each side"
    ) in result.halt.reason
    assert made.submits() == []
    assert made.states() == {FIRST: "Abandoned"}
    # A clock fault holds nothing, whatever a quote's age would say.
    assert made.store.list(f"accounts/{ACCOUNT}/halts/", None) == []
    ((name, kept),) = reads(made, result)
    assert (name, kept.offset_us) == (f"clock-{FIRST}-1.json", 180_000_000)


def test_row_259_a_clock_skewed_past_the_cutoff_on_a_pairs_second_leg_still_cancels_the_first() -> (
    None
):
    """The broker's clock reads 11 minutes ahead, past the assumed close−10 cancel cutoff.

    The first leg went out on a good read. The second's read halts it, so the cancel that keeps
    the pair whole goes to the first leg, which no clock reading stops, and the broker, past its
    cutoff, refuses it, which the journal records. The simulated broker has no cancel cutoff, so
    the injected refusal stands in for the one a broker past its cutoff gives.
    """
    made = world(PAIR, Faults(cancels={FIRST: CancelFault.REFUSE}))
    skew = Skew(timedelta(minutes=11), first=2)
    result = made.send_attempt(made.sender(brokers=skew.over(made)))
    assert result.halt is not None and FAULT in result.halt.reason
    assert made.submits() == [FIRST]
    records = [record_of(entry) for entry in made.account._held().journal.read()]
    assert [r.client_order_id for r in records if isinstance(r, SendingEntry)] == [FIRST, SECOND]
    assert any(type(r).__name__ == "CancelEntry" and r.client_order_id == FIRST for r in records)
    assert any(isinstance(r, CancelRefusedEntry) for r in records)
    assert made.states()[SECOND] == "Abandoned"


class _Failing(_Skewed):
    def clock(self) -> ClockRead:
        self._skew.reads += 1
        if self._skew.reads >= self._skew.first:
            raise BrokerUnavailable("clock", TimeoutError)
        return self._inner.clock()


def test_a_failed_read_on_a_pairs_second_leg_cancels_the_first() -> None:
    made = world(PAIR)
    fails = Skew(timedelta(0), first=2)
    result = made.send_attempt(made.sender(brokers=lambda at: _Failing(made.broker(), fails)))
    assert result.halt is not None
    assert "the read of the broker's clock failed" in result.halt.reason
    assert made.submits() == [FIRST]
    assert made.states() == {FIRST: "Cancelled", SECOND: "Abandoned"}


def test_a_read_a_store_outage_kept_from_storing_on_a_pairs_second_leg_cancels_the_first() -> None:
    """The store refuses the second leg's read alone, and the journal still answers."""
    made = world(PAIR)
    read = clock_key(SIM_DEPLOYMENT, made.run, DECIDED, SEND_STAGE, SECOND, 1)
    made.store.refuse(("*", read.removesuffix("1.json")))
    result = made.send_attempt()
    assert result.halt is not None
    assert "the read of the broker's clock was not stored" in result.halt.reason
    assert made.submits() == [FIRST]
    assert made.states() == {FIRST: "Cancelled", SECOND: "Abandoned"}


class _DownAt(_Skewed):
    """The whole store, the journal's included, stops answering during the second read."""

    def __init__(self, inner: SimulatedBroker, skew: Skew, made: SendWorld) -> None:
        super().__init__(inner, skew)
        self._made = made

    def clock(self) -> ClockRead:
        made = self._inner.clock()
        self._skew.reads += 1
        if self._skew.reads >= 2:
            self._made.store.refuse(("*", ""))
        return made


def test_a_store_down_for_the_read_and_the_journal_pages_once_more_and_writes_nothing() -> None:
    """The store's own page names the step at the broker, and the stage's halt is the second."""
    made = world(PAIR)
    down = Skew(timedelta(0))
    result = made.send_attempt(made.sender(brokers=lambda at: _DownAt(made.broker(), down, made)))
    made.store.before = lambda *_: None
    assert result.halt is not None
    assert made.submits() == [FIRST]
    assert made.states() == {FIRST: "Acknowledged", SECOND: "Sending"}
    assert len(made.alarms.sent) == 2


@pytest.mark.parametrize(
    ("broker", "store"),
    [
        ((6, 8), (0, 0)),
        ((8, 6), (0, 0)),
        ((0, 0), (6, 8)),
        ((0, 0), (8, 6)),
    ],
    ids=["broker slower later", "broker slower first", "store slower later", "store slower first"],
)
def test_a_slow_read_of_the_brokers_clock_is_named_in_the_halt_on_slow_passes(
    broker: tuple[int, ...], store: tuple[int, ...]
) -> None:
    """The halt names the longest broker's and storing's times apart, on any pass that read it.

    Each store call on the lease and each list of the journal takes half a second. Every pass lists
    the journal and then renews the lease before it reads the clock, and neither figure counts them.
    """
    world = World()
    lease = account_lease_key(WORLD_ACCOUNT)
    real_clock, real_keep = world.broker.clock, world.clocks
    passes = {"clock": 0, "keep": 0}

    def took(seconds: tuple[int, ...], what: str) -> None:
        world.clock.elapsed += seconds[min(passes[what], len(seconds) - 1)]
        passes[what] += 1

    def clock() -> ClockRead:
        took(broker, "clock")
        return real_clock()

    def keep(name: str, read: ClockRead) -> BlobRef:
        took(store, "keep")
        return real_keep(name, read)

    world.broker.clock = clock  # type: ignore[method-assign]
    world.clocks = keep  # type: ignore[assignment]

    def renewing(n: int, op: str, key: str) -> None:
        if key == lease or (op == "list" and key.startswith("journal/")):
            world.clock.elapsed += 0.5

    world.store.before = renewing
    with pytest.raises(Halt, match="were not all read in one pass") as halted:
        world.send()
    # Each case's longest time falls on the first pass or the second, so both must run.
    assert passes["clock"] >= 2
    assert (
        f"The broker's clock took up to {max(broker):.1f} seconds to read, any wait for a token "
        f"of the request budget included, and its read took up to {max(store):.1f} seconds to store"
    ) in halted.value.reason
    assert world.kinds() == ["intent", "verdict", "sending", "abandoned"]
    assert world.submits == 0


def test_the_kill_switchs_pass_never_reads_the_brokers_clock() -> None:
    from tests.test_kill_switch import pull, switch

    made = world(PAIR)
    assert made.send_stage().halt is None
    pull(made)
    stage = switch(made, brokers=lambda at: _NoClock(made.broker(), Skew(THREE_MINUTES)))
    assert stage(lambda: None) is True
    assert made.states() == {FIRST: "Cancelled", SECOND: "Cancelled"}


# 6. The replay


def answers(*clocks: ClockRead) -> StoredBrokers:
    return StoredBrokers(StoredAnswers(ACCOUNT, (), (), clocks=clocks), _Fixed(NOW))


class _Fixed:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def now(self) -> datetime:
        return self.at


def test_the_replays_broker_answers_each_stored_read_then_its_own_clock() -> None:
    one, two = read(5), read(-7)
    brokers = answers(one, two)
    assert [brokers.clock(), brokers.clock()] == [one, two]
    past = brokers.clock()
    assert (past.at, past.asked_at, past.offset_us) == (NOW, NOW, 0)
    assert brokers.missing == []


def _sent(outputs: tuple[BlobRef, ...], format: int = CLOCK_FORMAT) -> DecisionResult:
    header = BlobHeader(
        format=format,
        deployment=DEPLOYMENT,
        run=RUN,
        stage=SEND_STAGE,
        kind=str(StageKind.CAPTURING),
        decision_at=DECIDED,
        inputs={},
        release="r1",
        config_hashes={CHAN: "c" * 64},
    )
    return DecisionResult(header, outputs, None)


def _ref(order: str, attempt: int) -> BlobRef:
    return BlobRef(clock_key(DEPLOYMENT, RUN, DECIDED, SEND_STAGE, order, attempt), "0" * 64)


def test_a_replay_reads_the_last_read_of_each_order_in_the_order_they_were_read() -> None:
    first, again, second = _ref(FIRST, 1), _ref(FIRST, 2), _ref(SECOND, 1)
    sending = [SendingEntry(FIRST), SendingEntry(SECOND)]
    # The stage crashed after the first read, and its next attempt read the first order again.
    assert _clocks(_sent((first, again, second)), sending, DECIDED) == (again, second)


def test_a_decision_before_the_reads_began_compares_no_clock() -> None:
    assert _clocks(_sent((), CLOCK_FORMAT - 1), [SendingEntry(FIRST)], DECIDED) is None


@pytest.mark.parametrize("why", [CLOCK_READ_FAILED, CLOCK_READ_UNSTORED])
def test_an_order_whose_last_read_failed_after_a_stored_one_is_not_replayed(why: str) -> None:
    """A slow first read made the pass again and the second failed, so the first stopped nothing."""
    records = [
        SendingEntry(FIRST),
        AbandonedEntry(FIRST, f"the order {FIRST} is not sent: {why}: x"),
    ]
    with pytest.raises(ReplayUnreadable, match=f"shadow journaled {FIRST} as sending"):
        _clocks(_sent((_ref(FIRST, 1),)), records, DECIDED)
    # An order abandoned for another reason replays on its stored read, and so does one whose
    # reason only quotes the words, or one of another decision whose read failed.
    earlier = order_id(CHAN, DECIDED - timedelta(days=1), 1)
    for kept in (
        AbandonedEntry(FIRST, f"the order {FIRST} is not sent: {FAULT}"),
        AbandonedEntry(FIRST, f"the order {FIRST} is not sent: {FAULT}, not {why}"),
        AbandonedEntry(earlier, f"the order {earlier} is not sent: {why}: x"),
    ):
        records = [SendingEntry(FIRST), kept]
        assert _clocks(_sent((_ref(FIRST, 1),)), records, DECIDED) == (_ref(FIRST, 1),)


def test_a_replay_reads_a_dotted_strategys_reads_and_no_other_output_named_clock() -> None:
    dotted = order_id("pairs.v2", DECIDED, 1)
    first, again = _ref(dotted, 1), _ref(dotted, 2)
    near = BlobRef(output_key(DEPLOYMENT, RUN, DECIDED, SEND_STAGE, "clock-near-1"), "0" * 64)
    assert _clocks(_sent((first, near, again)), [SendingEntry(dotted)], DECIDED) == (again,)


def test_an_order_shadow_sent_with_no_read_listed_is_not_replayed() -> None:
    with pytest.raises(
        ReplayUnreadable, match=f"shadow journaled {SECOND} as sending and the send result lists no"
    ):
        _clocks(_sent((_ref(FIRST, 1),)), [SendingEntry(FIRST), SendingEntry(SECOND)], DECIDED)
    # An order of another decision needs no read of this one.
    other = order_id(CHAN, DECIDED - timedelta(days=1), 1)
    assert _clocks(_sent(()), [SendingEntry(other)], DECIDED) == ()


def _rewritten(made: Replaying, at: datetime, change) -> None:
    store, key = made.made.store, result_key(DEPLOYMENT, RUN, at, SEND_STAGE)
    data = encode(change(decode(store.get(key), DecisionResult)))
    store.replace_if_match(key, data, sha256_of(data), store.head(key).etag)


def _skewed_simulator(monkeypatch: pytest.MonkeyPatch, skew: timedelta) -> None:
    real = SimulatedBroker.clock

    def clock(self) -> ClockRead:
        made = real(self)
        return ClockRead.measured(made.at + skew, made.asked_at, 0, made.received)

    monkeypatch.setattr(SimulatedBroker, "clock", clock)


def test_a_decision_that_halted_on_the_brokers_clock_halts_again_in_its_replay(
    every_session: Snapshot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = Replaying(every_session, tmp_path)
    _skewed_simulator(monkeypatch, THREE_MINUTES)
    at = made.decide(0)
    monkeypatch.undo()
    sent = made.made.storage.read_result(result_key(DEPLOYMENT, RUN, at, SEND_STAGE), at)
    assert sent is not None and sent.halt is not None and FAULT in sent.halt.reason
    (one,) = made.compare(at).decisions
    assert one.end is Compared.MATCHED, one.why


def test_a_replay_with_a_good_read_where_shadow_halted_on_a_skewed_one_differs(
    every_session: Snapshot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shadow's stored read is swapped for a good one, so a replay that ignored it would match."""
    made = Replaying(every_session, tmp_path)
    _skewed_simulator(monkeypatch, THREE_MINUTES)
    at = made.decide(0)
    monkeypatch.undo()
    store = made.made.store
    sent = made.made.storage.read_result(result_key(DEPLOYMENT, RUN, at, SEND_STAGE), at)
    (ref,) = [r for r in sent.outputs if "/clock-" in r.key]
    file = decode_output(store.get(ref.key), ClockRead)
    (kept,) = file.entries
    good = encode_output(
        ClockRead, replace(file, entries=(replace(kept, at=kept.asked_at, offset_us=0),))
    )
    store.replace_if_match(ref.key, good, sha256_of(good), store.head(ref.key).etag)
    swapped = replace(ref, sha256=sha256_of(good))
    _rewritten(
        made, at, lambda r: replace(r, outputs=tuple(swapped if o == ref else o for o in r.outputs))
    )
    (one,) = made.compare(at).decisions
    assert one.end is Compared.DIFFERS, one.why


def _unread(made: Replaying, at: datetime) -> tuple[BlobRef, ...]:
    """Shadow's send result at `at`, which sent orders on good reads, less its reads."""
    sent = made.made.storage.read_result(result_key(DEPLOYMENT, RUN, at, SEND_STAGE), at)
    assert sent is not None and sent.halt is None
    assert any("/clock-" in r.key for r in sent.outputs)
    return tuple(r for r in sent.outputs if "/clock-" not in r.key)


def test_a_later_decision_with_no_read_listed_is_not_replayed(
    every_session: Snapshot, tmp_path: Path
) -> None:
    made = Replaying(every_session, tmp_path)
    at = made.decide(0)
    unread = _unread(made, at)
    _rewritten(made, at, lambda r: replace(r, outputs=unread))
    (one,) = made.compare(at).decisions
    assert one.end is Compared.UNCOMPARED, one.why
    assert "lists no read of the broker's clock it was judged on" in one.why


def test_a_decision_before_the_reads_began_replays_on_its_own_clock(
    every_session: Snapshot, tmp_path: Path
) -> None:
    made = Replaying(every_session, tmp_path)
    at = made.decide(0)
    unread = _unread(made, at)
    earlier = lambda r: replace(  # noqa: E731
        r, outputs=unread, header=replace(r.header, format=CLOCK_FORMAT - 1)
    )
    _rewritten(made, at, earlier)
    (one,) = made.compare(at).decisions
    assert one.end is Compared.MATCHED, one.why
