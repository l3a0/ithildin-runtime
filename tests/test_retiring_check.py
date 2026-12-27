"""The retiring check and the ways a registered sample ends, for #915.

Each test opens a sample of `chan_bollinger` on a journal in memory, plays its sessions one at
a time, and runs `Match`, whose pass holds the check. A played session stores what its run
would have: the plan, data's result and snapshot at the last decision, the journal's entries,
and the read after the close. Every price, quantity and id is made up, and trades cost nothing
unless a test says so, so a fall is a price's move times the shares.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.adapters.alerts import RecordedAlerts
from ithildinruntime.core import (
    CLOSE_STAGE,
    DATA_STAGE,
    PORTFOLIO_STAGE,
    REGISTRATION_LOST,
    RETIRED,
    RETIRING_MISSES,
    RUN_RECORD_FORMAT,
    SAMPLE_FORMAT,
    SNAPSHOT_OUTPUT,
    STRATEGIES,
    TARGET_OUTPUT,
    UNMEASURED,
    Alarm,
    BlobHeader,
    BlobRef,
    CostKind,
    CostSchedule,
    CostSide,
    CostTerm,
    DecisionResult,
    Halt,
    HaltRecord,
    MatchRecord,
    Mode,
    OutputFile,
    Plan,
    PlanDecision,
    Retry,
    SampleEnded,
    SampleOpened,
    SampleState,
    Snapshot,
    Storage,
    StoreUnavailable,
    StrategyHalt,
    TargetPortfolio,
    caps_key,
    decision_path_version,
    decode,
    encode,
    encode_output,
    load_registration,
    load_sessions,
    load_strategies,
    open_samples,
    output_key,
    plan_key,
    read_retiring,
    result_key,
    retiring_text,
    sample_ended_key,
    sample_opened_key,
    sha256_of,
    strategy_halts_prefix,
)
from ithildinruntime.journal import (
    ClearEntry,
    Journal,
    SampleEndedEntry,
    SampleOpenedEntry,
    SendingEntry,
    StrategyOffEntry,
    StrategyOnEntry,
)
from ithildinruntime.runtime.supervisor.alarms import (
    REGISTRATION_MISSING,
    RETIRE_REACHED,
    RETIRE_UNMEASURED,
    SAMPLE_ENDED,
    SAMPLE_RECORDS,
    raised,
)
from ithildinruntime.runtime.supervisor.match import Match
from ithildinruntime.runtime.supervisor.retiring import NOTHING
from tests.support import gates
from tests.support.journals import (
    ACCOUNT,
    BY,
    CHAN,
    GLD,
    USO,
    WRITER,
    Memory,
    ack,
    add,
    bring_in,
    broker_record,
    decision,
    fill,
    filled,
    opening,
    outside,
    planned,
    read,
    unmatched_fill,
    verdict,
)
from tests.support.order_world import caps_blob
from tests.test_registration import COMPLETE, toml

SESSIONS = load_sessions()
FIRST = date(2026, 10, 2)
DAYS = [one.day for one in SESSIONS.between(FIRST, date(2026, 12, 31))]
NAME = "chan-1"
(CONFIG,) = load_strategies(STRATEGIES, [CHAN])
PATH = decision_path_version(CONFIG)
LIMIT = Decimal(450)
CENT = Decimal("0.01")


def _term(kind: CostKind, per_share: object = 0) -> CostTerm:
    zero = Decimal(0)
    return CostTerm(kind, CostSide.BOTH, zero, Decimal(str(per_share)), zero, "made up")


def _costs(per_share: object = 0) -> CostSchedule:
    terms = (_term(CostKind.CHARGE, per_share), _term(CostKind.GAP))
    return CostSchedule(dict.fromkeys(CONFIG.instruments, terms))


class _Refusing(Memory):
    """A store that refuses to create the next key holding `refused`, as a kill there would."""

    refused: str | None = None

    def create(self, key: str, data: bytes, sha256: str) -> str:
        if self.refused is not None and self.refused in key:
            raise StoreUnavailable(key, "the store did not answer")
        return super().create(key, data, sha256)


class Sample:
    """One account whose journal holds a sample, and each run that played on it."""

    def __init__(self, folder: Path, *, open_it: bool = True, **terms: object) -> None:
        self.store = _Refusing()
        self.folder = folder
        self.at = SESSIONS.before(FIRST).close
        self.mono = 0.0
        self.raised: list[Alarm] = []
        self.schedule = _costs()
        self.strategies = (CONFIG,)
        self.place = 0
        self.storage = Storage(
            self.store,
            timer=self,
            pause=lambda seconds: None,
            retry=Retry(timedelta(seconds=1), 0.01, 0.01),
            alerts=RecordedAlerts(),
            owner_step="nothing to do: a test",
        )
        self.caps = gates.caps(
            max_gross=Decimal(1000),
            loss_stop=Decimal(100),
            max_open_orders=4,
            moc_cutoff=15,
            # Below the order limit, which no position limit may pass.
            max_position={GLD: Decimal(900), USO: Decimal(900)},
        )
        self.write_caps(self.caps)
        add(self.journal, opening(), self.at)
        add(self.journal, read(self.at), self.at)
        self.opened = self.open(**terms) if open_it else 0
        self.live: Match | None = None

    @property
    def journal(self) -> Journal:
        """A reader and writer of its own each time, since the check writes entries too."""
        return Journal(self.store, ACCOUNT, WRITER)

    # The clock the storage and the match read

    def now(self) -> datetime:
        return self.at

    def monotonic(self) -> float:
        self.mono += 0.5
        return self.mono

    # What a person writes

    def write_caps(self, caps: object) -> None:
        data = caps_blob(caps, ACCOUNT)  # type: ignore[arg-type]
        if caps_key(ACCOUNT) not in self.store.blobs:
            self.store.create(caps_key(ACCOUNT), data, "")
        self.store.blobs[caps_key(ACCOUNT)] = data

    def register(self, name: str, **terms: object) -> str:
        """A registration's file, with `size` and `retiring` changed key by key."""
        document = copy.deepcopy(COMPLETE)
        document |= {"strategy": CHAN, "opens_on": FIRST, "decision_path": PATH}
        # Short enough for a test's span, since a pause must be shorter than the longest one.
        document["stops"]["longest_pause_sessions"] = 1
        for key, value in terms.items():
            table = "retiring" if key == "fall" else "size"
            document[table][key] = value
        (self.folder / f"{name}.toml").write_bytes(toml(document))
        return load_registration(self.folder, name).sha256

    def open(
        self, name: str = NAME, session: date = FIRST, record: bool = True, **terms: object
    ) -> int:
        sha = self.register(name, **terms)
        if record:
            made = SampleOpened(SAMPLE_FORMAT, ACCOUNT, name, sha, self.at, BY)
            self.store.create(sample_opened_key(ACCOUNT, name), encode(made), "")
        caps = encode(self.caps)
        entry = SampleOpenedEntry(name, sha, CHAN, PATH, session, caps, sha256_of(caps), BY)
        return add(self.journal, entry, self.at)

    # What a run writes

    def decided(self, day: date) -> datetime:
        return SESSIONS.session(day).close - timedelta(minutes=20)

    def _header(self, day: date, stage: str) -> BlobHeader:
        at = self.decided(day)
        return BlobHeader(
            1, "paper", day.isoformat(), stage, "decision", at, {}, "r", {CHAN: "d" * 64}
        )

    def plan(self, day: date) -> None:
        run = day.isoformat()
        made = Plan(
            RUN_RECORD_FORMAT,
            "paper",
            run,
            Mode.PAPER,
            "r",
            (PlanDecision(self.decided(day), (CHAN,)),),
            (),
        )
        self.store.create(plan_key("paper", run), encode(made), "")

    def snapshot(self, day: date, price: object, prior: object = None) -> None:
        """Data's result at `day`'s last decision, whose quote's midpoint is `price`, or none
        where `price` is `None`. `prior` is the official close of the session before."""
        at, run = self.decided(day), day.isoformat()
        if price is None:
            made = gates.snapshot({GLD: 1}, at=at, day=day, prior={GLD: prior or 1})
            made = replace(made, bars={GLD: {"1d": made.bars[GLD]["1d"][:1]}})
        else:
            made = gates.quoted({GLD: (Decimal(str(price)), Decimal(str(price)))}, at=at)
            bars = gates.snapshot({GLD: 1}, at=at, day=day, prior={GLD: prior or 1}).bars
            made = replace(made, bars={GLD: {"1d": bars[GLD]["1d"][:1]}})
        header = self._header(day, DATA_STAGE)
        data = encode_output(Snapshot, OutputFile(header, (made,), False))
        key = output_key("paper", run, at, DATA_STAGE, SNAPSHOT_OUTPUT)
        self.store.create(key, data, "")
        result = DecisionResult(header, (BlobRef(key, sha256_of(data)),), None)
        self.store.create(result_key("paper", run, at, DATA_STAGE), encode(result), "")

    def after_close(self, day: date, halt: str | None = None) -> None:
        """The result of the read after the close, whose fills the journal already holds."""
        header = self._header(day, CLOSE_STAGE)
        why = None if halt is None else HaltRecord(halt, None, (), (), ())
        key = result_key("paper", day.isoformat(), self.decided(day), CLOSE_STAGE)
        self.store.create(key, encode(DecisionResult(header, (), why)), "")

    def trade(self, day: date, qty: object, price: object, **decided: object) -> str:
        """A decision of `day` whose one order fills whole at `price`, or has no order at 0."""
        at = self.decided(day)
        self.place += 1
        orders = (planned(1, qty, at=at),) if qty else ()
        seq = self.decide(day, *orders, **decided)
        if not orders:
            return ""
        name = orders[0].client_order_id
        self.send(orders[0], seq, at)
        made = fill(
            f"f-{self.place}",
            f"b-{self.place}",
            qty,
            price,
            at=SESSIONS.session(day).close,
            at_text=SESSIONS.session(day).close.isoformat(),
            received_at=SESSIONS.session(day).close,
        )
        add(self.journal, filled(made), SESSIONS.session(day).close)
        return name

    def decide(self, day: date, *orders: object, off: tuple[str, ...] = ()) -> int:
        """The decision's entry, over portfolio's target file, so the outcome match is content."""
        at = self.decided(day)
        header = self._header(day, PORTFOLIO_STAGE)
        made = decision(*orders, at=at, off=off)  # type: ignore[arg-type]
        data = encode_output(TargetPortfolio, OutputFile(header, made.targets, False))
        key = output_key("paper", day.isoformat(), at, PORTFOLIO_STAGE, TARGET_OUTPUT)
        self.store.create(key, data, "")
        inputs = {**made.inputs, "targets": BlobRef(key, sha256_of(data))}
        return add(self.journal, replace(made, inputs=inputs), at)

    def send(self, order: object, seq: int, at: datetime, caps: object = None) -> None:
        """One order from its intent to its acknowledgement, under the caps its verdict read."""
        from ithildinruntime.journal import IntentEntry

        name = order.client_order_id  # type: ignore[attr-defined]
        kept = encode(caps or self.caps)
        add(self.journal, IntentEntry(seq, order), at)  # type: ignore[arg-type]
        add(self.journal, replace(verdict(name), caps=kept, caps_sha256=sha256_of(kept)), at)
        add(self.journal, SendingEntry(name), at)
        add(self.journal, ack(name, f"b-{self.place}"), at)

    def play(
        self, day: date, price: object, qty: object = 0, prior: object = None, **halt: str
    ) -> None:
        """One whole session: its plan, its snapshot, its decision and the read after its close."""
        self.start(day)
        self.plan(day)
        self.snapshot(day, price, prior)
        self.trade(day, qty, price)
        self.after_close(day, **halt)
        self.tick(day)

    def start(self, day: date) -> Match:
        """A run's start on `day`, before any worker is released, or a restart later that day."""
        opens = SESSIONS.session(day).close - timedelta(hours=6)
        self.at = max(opens, self.at + timedelta(seconds=10))
        self.live = self.match(day)
        self.live.run(record=True)
        return self.live

    def tick(self, day: date) -> Match:
        """One pass well after `day`'s close, each ten seconds past the last."""
        self.at = max(
            SESSIONS.session(day).close + timedelta(minutes=30), self.at + timedelta(seconds=10)
        )
        assert self.live is not None
        self.live.run()
        return self.live

    def match(self, day: date) -> Match:
        return Match(
            store=self.store,
            storage=self.storage,
            mode=Mode.PAPER,
            deployment="paper",
            account=ACCOUNT,
            run=day.isoformat(),
            today=day,
            sessions=SESSIONS,
            now=self.now,
            alarm=lambda kind, reason, scope="": self.raised.append(
                raised(kind, reason, deployment="paper", live=False, within=scope)
            ),
            strategies=self.strategies,
            costs=lambda strategy: self.schedule,
            registrations=self.folder,
        )

    # What a test reads back

    def records(self) -> list[MatchRecord]:
        keys = [k for k in self.store.list("runs/", None) if "/match/" in k]
        return [decode(self.store.blobs[key], MatchRecord) for key in keys]

    @property
    def state(self) -> SampleState:
        (state,) = read_retiring(self.records()[-1].retiring)
        return state

    def halts(self, cause: str | None = None) -> list[StrategyHalt]:
        keys = self.store.list(strategy_halts_prefix(ACCOUNT, CHAN), None)
        found = [decode(self.store.blobs[key], StrategyHalt) for key in keys]
        return [one for one in found if cause in (None, one.cause)]

    def ends(self) -> list[SampleEndedEntry]:
        return list(self.journal.view().sample_ends.values())

    def paged(self, kind: object = None) -> list[str]:
        cause = getattr(kind, "cause", None)
        return [
            one.reason for one in self.raised if kind is None or one.cause.split(":")[0] == cause
        ]


@pytest.fixture
def sample(tmp_path: Path) -> Sample:
    return Sample(tmp_path)


# The fall against its limit


@pytest.mark.parametrize(
    ("drop", "retired"), [(LIMIT - CENT, False), (LIMIT, True), (LIMIT + CENT, True)]
)
def test_1_the_fall_a_cent_below_its_limit_trades_on_and_at_or_past_it_retires(
    sample: Sample, drop: Decimal, retired: bool
) -> None:
    sample.play(DAYS[0], 1000, 1)
    assert sample.state.fall == 0 and sample.paged() == []
    sample.play(DAYS[1], 1000 - drop)
    assert (sample.state.fall, sample.state.limit) == (drop, LIMIT)
    assert bool(sample.halts()) == retired and bool(sample.ends()) == retired
    assert len(sample.paged()) == int(retired)
    if not retired:
        assert sample.journal.view().open_sample == sample.opened
        return
    (halt,), (end,) = sample.halts(), sample.ends()
    assert halt.cause == RETIRED and end.cause == RETIRED and end.opened == sample.opened
    (page,) = sample.paged(RETIRE_REACHED)
    assert CHAN in page and "`ithildin halt clear` refuses this halt" in page
    record = decode(sample.store.blobs[sample_ended_key(ACCOUNT, NAME)], SampleEnded)
    assert sample.journal.view().sample_ends[record.entry] == end
    assert open_samples(sample.store, ACCOUNT) == ()


def test_1_the_fall_counts_what_closing_the_position_would_cost(sample: Sample) -> None:
    sample.play(DAYS[0], 1000, 1)
    # A cent a share on the way in, and one on the way out that no order has paid yet.
    sample.schedule = _costs(CENT)
    sample.play(DAYS[1], 1000 - LIMIT + CENT * 2)
    assert sample.state.fall == LIMIT and sample.halts(RETIRED)


def test_1_the_fall_is_from_the_peak_and_not_from_the_opening(sample: Sample) -> None:
    sample.play(DAYS[0], 1000, 1)
    sample.play(DAYS[1], 1300)
    sample.play(DAYS[2], 1300 - LIMIT)
    assert sample.halts(RETIRED) and sample.state.fall == LIMIT


def test_1_a_record_keeps_no_fall_rounded_up_to_the_limit(sample: Sample) -> None:
    sample.play(DAYS[0], 1000, 1)
    sample.schedule = _costs("0.00000001")
    sample.play(DAYS[1], 1000 - LIMIT + CENT)
    assert sample.state.fall is not None and sample.state.fall < LIMIT


# A missing input


def _no_mark(sample: Sample, day: date) -> None:
    sample.play(day, None)


def _halted_read(sample: Sample, day: date) -> None:
    sample.play(day, 1000, halt="the broker did not answer")


def _no_costs(sample: Sample, day: date) -> None:
    sample.schedule = CostSchedule({})
    sample.play(day, 1000)


def _unmatched(sample: Sample, day: date) -> None:
    add(sample.journal, unmatched_fill(fill(f"stray-{day}", "b-stray")), sample.at)
    sample.play(day, 1000)


@pytest.mark.parametrize(
    ("missing", "why"),
    [
        (_no_mark, "GLD"),
        (_halted_read, "the broker did not answer"),
        (_no_costs, "GLD"),
        (_unmatched, "stray"),
    ],
)
def test_2_one_missing_input_pages_and_the_written_number_in_a_row_halts(
    sample: Sample, missing: object, why: str
) -> None:
    sample.play(DAYS[0], 1000, 1)
    missing(sample, DAYS[1])  # type: ignore[operator]
    assert sample.halts() == [] and sample.state.unmeasured == 1 and why in sample.state.why
    (page,) = sample.paged(RETIRE_UNMEASURED)
    assert DAYS[1].isoformat() in page and "trades on" in page
    # The session keeps its place, so neither a tick nor a restart judges it again.
    sample.tick(DAYS[1])
    sample.start(DAYS[1])
    assert len(sample.paged()) == 1 and RETIRING_MISSES == 2
    missing(sample, DAYS[2])  # type: ignore[operator]
    (halt,) = sample.halts()
    assert halt.cause == UNMEASURED and sample.state.unmeasured == RETIRING_MISSES
    assert len(sample.paged(RETIRE_UNMEASURED)) == 2 and sample.ends() == []


def test_2_a_measured_session_starts_the_row_again(sample: Sample) -> None:
    sample.play(DAYS[0], 1000, 1)
    _no_mark(sample, DAYS[1])
    sample.play(DAYS[2], 990, prior=1010)
    assert sample.state.unmeasured == 0 and sample.state.measured == DAYS[2]
    # The missed session was marked at its official close, which set the peak.
    assert sample.state.fall == 20
    _no_mark(sample, DAYS[3])
    assert sample.state.unmeasured == 1 and sample.halts() == []


def test_2_a_missed_session_past_its_limit_retires_once_its_close_is_read(sample: Sample) -> None:
    sample.play(DAYS[0], 1000, 1)
    _no_mark(sample, DAYS[1])
    sample.play(DAYS[2], 1000, prior=1000 - LIMIT)
    assert sample.halts(RETIRED) and sample.state.fall == 0


def test_2_a_halt_a_person_cleared_does_not_come_back_for_the_same_session(
    sample: Sample,
) -> None:
    sample.play(DAYS[0], 1000, 1)
    _no_mark(sample, DAYS[1])
    _no_mark(sample, DAYS[2])
    (key,) = sample.store.list(strategy_halts_prefix(ACCOUNT, CHAN), None)
    firing = f"{CHAN}/{key.rsplit('/', 1)[1].removesuffix('.json')}"
    add(sample.journal, ClearEntry(firing, None, "the quote is back", BY), sample.at)
    sample.start(DAYS[2])
    sample.tick(DAYS[2])
    assert len(sample.halts()) == 1


@pytest.mark.parametrize("lost", ["gone", "changed", "another strategy's"])
def test_2_a_lost_registration_halts_at_the_start_and_once_a_run(sample: Sample, lost: str) -> None:
    sample.play(DAYS[0], 1000, 1)
    file = sample.folder / f"{NAME}.toml"
    kept = file.read_bytes()
    if lost == "gone":
        file.unlink()
    elif lost == "changed":
        file.write_bytes(kept + b"\n")
    else:
        file.write_bytes(kept.replace(f'"{CHAN}"'.encode(), b'"drill_rest"'))
    match = sample.start(DAYS[1])
    (halt,) = sample.halts()
    assert halt.cause == REGISTRATION_LOST and NAME in halt.reason
    (page,) = sample.paged(REGISTRATION_MISSING)
    assert "nothing was cancelled" in page
    match.run()
    assert len(sample.halts()) == 1 and len(sample.raised) == 1
    # It still fails to measure the session, without a second page.
    sample.plan(DAYS[1])
    sample.snapshot(DAYS[1], 1000)
    sample.after_close(DAYS[1])
    sample.tick(DAYS[1])
    assert sample.state.unmeasured == 1 and len(sample.raised) == 1
    sample.start(DAYS[2])
    assert len(sample.halts()) == 2 and len(sample.raised) == 2
    file.write_bytes(kept)
    sample.start(DAYS[2])
    assert len(sample.halts()) == 2 and sample.state.lost is None


def test_2_a_flat_strategy_needs_no_read_after_the_close(sample: Sample) -> None:
    """A platform switched off for a week leaves nothing to measure where nothing was held."""
    sample.play(DAYS[0], 1000)
    sample.start(DAYS[6])
    assert sample.state.judged == DAYS[5] and sample.state.fall == 0
    assert sample.halts() == [] and sample.paged() == []


def test_2_each_session_missed_while_a_position_was_held_counts(sample: Sample) -> None:
    sample.play(DAYS[0], 1000, 1)
    sample.start(DAYS[3])
    assert sample.state.judged == DAYS[2] and sample.state.unmeasured == 2
    assert sample.halts(UNMEASURED)


# When a session is judged


def test_3_a_fill_that_arrives_only_in_the_read_after_the_close_counts(sample: Sample) -> None:
    sample.play(DAYS[0], 1000, 1)
    day = DAYS[1]
    match = sample.start(day)
    assert match.owes
    sample.plan(day)
    sample.snapshot(day, 1000)
    at, close = sample.decided(day), SESSIONS.session(day).close
    order = planned(1, -1, at=at)
    sample.place += 1
    seq = sample.decide(day, order)
    sample.send(order, seq, at)
    sample.tick(day)
    # The order's fill is not in, so nothing is judged and the run does not stop.
    assert match.owes and sample.state.judged == DAYS[0]
    sold = fill("late", f"b-{sample.place}", -1, 1000 - LIMIT, at=close, at_text="x")
    add(sample.journal, filled(sold), close)
    sample.after_close(day)
    sample.tick(day)
    assert not match.owes and sample.state.judged == day
    assert sample.state.fall == LIMIT and sample.halts(RETIRED) and sample.state.trades == 1


def test_3_a_strategy_with_no_sample_measures_nothing_and_holds_no_stop(tmp_path: Path) -> None:
    made = Sample(tmp_path, open_it=False)
    match = made.start(DAYS[0])
    made.trade(DAYS[0], 1, 1000)
    made.tick(DAYS[0])
    assert not match.owes and made.records()[-1].retiring == NOTHING
    assert made.raised == [] and made.halts() == []


def test_3_an_opening_for_a_later_session_owes_nothing_yet(tmp_path: Path) -> None:
    made = Sample(tmp_path, open_it=False)
    made.open(session=DAYS[1])
    assert not made.start(DAYS[0]).owes
    assert made.start(DAYS[1]).owes


def test_3_the_check_runs_on_after_the_sample_ends(sample: Sample) -> None:
    sample.play(DAYS[0], 1000, 1)
    add(sample.journal, SampleEndedEntry(sample.opened, "declared", "the owner's"), sample.at)
    sample.play(DAYS[1], 1000 - LIMIT)
    assert sample.halts(RETIRED) and [one.cause for one in sample.ends()] == ["declared"]
    assert len(sample.paged(SAMPLE_ENDED)) == 1 and len(sample.paged(RETIRE_REACHED)) == 1
    sample.play(DAYS[2], 1000 - LIMIT * 2)
    assert len(sample.halts()) == 1 and len(sample.raised) == 2


# The size


def _round_trip(sample: Sample, first: int) -> None:
    sample.play(DAYS[first], 1000, 1)
    sample.play(DAYS[first + 1], 1000, -1)


@pytest.mark.parametrize("bound", ["registered", "most_trades"])
def test_4_the_sample_ends_at_a_bound_on_its_trades_and_not_one_below(
    tmp_path: Path, bound: str
) -> None:
    size = {"counted_in": "trades", "registered": 2, "least_trades": 1, "most_trades": 3}
    if bound == "most_trades":
        size |= {"counted_in": "sessions", "registered": 40, "most_trades": 2}
    made = Sample(tmp_path, least_sessions=1, longest_sessions=60, **size)
    _round_trip(made, 0)
    made.play(DAYS[2], 1000, 1)
    assert made.state.trades == 1 and made.ends() == []
    made.play(DAYS[3], 1000, -1)
    (end,) = made.ends()
    assert end.cause == ("registered_size" if bound == "registered" else "most_trades")
    (page,) = made.paged(SAMPLE_ENDED)
    assert end.cause in page and "exploratory" in page
    _round_trip(made, 4)
    assert made.state.trades == 3 and len(made.ends()) == 1 and len(made.raised) == 1


def test_4_a_position_none_of_whose_orders_filled_is_no_trade(tmp_path: Path) -> None:
    from tests.support.journals import expired

    made = Sample(tmp_path, counted_in="trades", registered=1, least_trades=1, most_trades=1)
    day = DAYS[0]
    made.start(day)
    made.plan(day)
    made.snapshot(day, 1000)
    at = made.decided(day)
    order = planned(1, 1, at=at)
    made.place += 1
    made.send(order, made.decide(day, order), at)
    add(made.journal, expired(order.client_order_id, 0), at)
    made.after_close(day)
    made.tick(day)
    assert made.state.trades == 0 and made.ends() == []


def test_4_the_sample_ends_at_its_longest_span(tmp_path: Path) -> None:
    made = Sample(tmp_path, least_sessions=1, longest_sessions=3, registered=60, most_trades=60)
    made.play(DAYS[0], 1000)
    made.play(DAYS[1], 1000)
    assert made.state.sessions == 2 and made.ends() == []
    made.play(DAYS[2], 1000)
    (end,) = made.ends()
    assert end.cause == "longest_span"


# What else ends a sample


def _cause(sample: Sample) -> str | None:
    ends = sample.ends()
    return ends[0].cause if ends else None


@pytest.mark.parametrize(
    ("move", "cause"), [("0.21", None), ("0.2", None), ("0.19", "lowered_stress_move")]
)
def test_5_only_a_stress_move_below_its_opening_value_ends_the_sample(
    sample: Sample, move: str, cause: str | None
) -> None:
    sample.write_caps(replace(sample.caps, stress_move=Decimal(move)))
    sample.start(DAYS[0])
    assert _cause(sample) == cause


@pytest.mark.parametrize(
    ("change", "ended"),
    [
        ({"max_gross": Decimal(1001)}, True),
        ({"max_gross": Decimal(999)}, False),
        ({"max_open_orders": 5}, True),
        ({"loss_stop": Decimal("100.01")}, True),
        ({"share": Decimal("0.51")}, True),
        # An order may go out later in the day.
        ({"moc_cutoff": 14}, True),
        ({"moc_cutoff": 16}, False),
        ({"max_position": {GLD: Decimal(901), USO: Decimal(900)}}, True),
        ({"max_position": {GLD: Decimal(899), USO: Decimal(900)}}, False),
        ({"max_order_qty": {GLD: gates.LOOSE, USO: gates.LOOSE + 1}}, True),
    ],
)
def test_6_a_raised_limit_ends_the_sample_and_a_cut_does_not(
    sample: Sample, change: Mapping[str, object], ended: bool
) -> None:
    sample.write_caps(replace(sample.caps, **change))  # type: ignore[arg-type]
    sample.start(DAYS[0])
    assert _cause(sample) == ("raised_limit" if ended else None)


def test_6_a_tightened_limit_returned_to_its_opening_value_keeps_the_sample(
    sample: Sample,
) -> None:
    for gross in (900, 1000):
        sample.write_caps(replace(sample.caps, max_gross=Decimal(gross)))
        sample.start(DAYS[0])
    assert _cause(sample) is None


def test_6_the_net_cap_that_moves_with_the_account_keeps_the_sample(sample: Sample) -> None:
    """Its rule is a share of V over the stress move, so V alone moves it and no cap changes."""
    sample.play(DAYS[0], 1000, 1)
    sample.play(DAYS[1], 5000)
    assert _cause(sample) is None and sample.state.fall == 0


def test_6_a_raise_undone_within_a_session_is_seen_in_the_verdict_it_let_through(
    sample: Sample,
) -> None:
    sample.start(DAYS[0])
    at = sample.decided(DAYS[0])
    order = planned(1, 1, at=at)
    seq = sample.decide(DAYS[0], order)
    sample.send(order, seq, at, caps=replace(sample.caps, max_gross=Decimal(2000)))
    assert sample.live is not None
    sample.live.run()
    assert _cause(sample) == "raised_limit"


def test_6_a_caps_blob_that_cannot_be_read_ends_nothing(sample: Sample) -> None:
    sample.store.blobs[caps_key(ACCOUNT)] = b"{"
    sample.start(DAYS[0])
    assert _cause(sample) is None and sample.raised == []


def test_7_a_change_to_the_decision_path_ends_the_sample_before_a_worker_runs(
    sample: Sample,
) -> None:
    sample.play(DAYS[0], 1000, 1)
    alpha = {**CONFIG.section("alpha"), "lookback": 21}
    sample.strategies = (replace(CONFIG, sections={**CONFIG.sections, "alpha": alpha}),)
    sample.start(DAYS[1])
    assert _cause(sample) == "decision_path" and len(sample.paged(SAMPLE_ENDED)) == 1


def test_7_a_change_outside_the_decision_path_does_not(sample: Sample) -> None:
    sample.strategies = (replace(CONFIG, config_hash="e" * 64, source="elsewhere"),)
    sample.start(DAYS[0])
    assert _cause(sample) is None


def test_7_a_release_that_no_longer_runs_the_strategy_ends_its_sample(sample: Sample) -> None:
    sample.strategies = ()
    sample.start(DAYS[0])
    assert _cause(sample) == "decision_path"


def test_7_an_end_the_owner_declared_ends_the_sample_under_its_cause(sample: Sample) -> None:
    sha = sha256_of((sample.folder / f"{NAME}.toml").read_bytes())
    said = f'format = 1\nregistration = "{sha}"\ncause = "owner_early_end"\n'
    declared = said + 'reason = "the spread broke"\ndeclared_on = 2026-10-05\n'
    (sample.folder / f"{NAME}.end.toml").write_text(declared)
    sample.start(DAYS[0])
    (end,) = sample.ends()
    assert end.cause == "owner_early_end" and "the spread broke" in end.reason


@pytest.mark.parametrize(("source", "cause"), [("broker", "broker_trade"), ("other", None)])
def test_7_a_trade_the_broker_made_itself_ends_the_sample(
    sample: Sample, source: str, cause: str | None
) -> None:
    sample.start(DAYS[0])
    bring_in(sample.journal, fill("theirs", "b-theirs", 1, 1000, at=sample.at), source=source)
    assert sample.live is not None
    sample.live.run()
    assert _cause(sample) == cause


# A switch-off


def test_8_a_switch_off_keeps_the_sample_its_count_and_a_held_positions_result(
    tmp_path: Path,
) -> None:
    made = Sample(tmp_path, counted_in="sessions", registered=4, least_sessions=1, most_trades=60)
    made.play(DAYS[0], 1000, 1)
    add(made.journal, StrategyOffEntry(CHAN, '"tag"', made.at, "a drill", BY), made.at)
    day = DAYS[1]
    made.start(day)
    made.plan(day)
    made.snapshot(day, 900)
    made.trade(day, 0, 900, off=(CHAN,))
    made.after_close(day)
    made.tick(day)
    # The decision the switch skipped counts, and so does the held position's loss.
    assert (made.state.decided, made.state.fall, _cause(made)) == (2, 100, None)
    add(made.journal, StrategyOnEntry(CHAN, '"tag"', made.at, "back on", BY), made.at)
    day = DAYS[2]
    made.start(day)
    made.plan(day)
    made.snapshot(day, 900)
    # A halt, not a person, switched the strategy off here, such as the loss stop.
    made.trade(day, 0, 900, off=(CHAN,))
    made.after_close(day)
    made.tick(day)
    assert (made.state.decided, made.state.sessions, _cause(made)) == (2, 3, None)


# A kill between two writes


@pytest.mark.parametrize("refused", ["/ended.json", "/match/", "journal/", "/halts/"])
def test_9_a_kill_between_two_writes_is_finished_by_the_next_pass(
    sample: Sample, refused: str
) -> None:
    sample.play(DAYS[0], 1000, 1)
    day = DAYS[1]
    sample.start(day)
    sample.plan(day)
    sample.snapshot(day, 1000 - LIMIT)
    sample.trade(day, 0, 1000)
    sample.after_close(day)
    sample.store.refused = refused
    with pytest.raises((Halt, StoreUnavailable)):
        sample.tick(day)
    before = len(sample.raised)
    sample.store.refused = None
    # A new process, which holds nothing the last one knew.
    sample.live = sample.match(day)
    sample.tick(day)
    sample.tick(day)
    assert len(sample.halts()) == 1 and len(sample.ends()) == 1
    assert open_samples(sample.store, ACCOUNT) == () and sample.state.paged is not None
    # Only a kill between the page and the record pages again.
    assert before == int(refused == "/match/") and len(sample.raised) == before + 1


# What a newer sample does to the last one's halt


def _retired(sample: Sample) -> str:
    sample.play(DAYS[0], 1000, 1)
    sample.play(DAYS[1], 1000 - LIMIT, -1)
    (key,) = sample.store.list(strategy_halts_prefix(ACCOUNT, CHAN), None)
    return f"{CHAN}/{key.rsplit('/', 1)[1].removesuffix('.json')}"


def test_10_a_newer_registrations_opening_releases_the_retired_halt_once(sample: Sample) -> None:
    firing = _retired(sample)
    sample.start(DAYS[2])
    assert firing not in sample.journal.view().clears
    second = sample.open("chan-2", DAYS[3])
    # Opened in the session before its first, so nothing is released yet.
    assert sample.live is not None
    sample.live.run()
    assert firing not in sample.journal.view().clears
    sample.start(DAYS[3])
    sample.start(DAYS[3])
    clears = [
        entry.body for entry in sample.journal.read(after=second) if entry.body["kind"] == "clear"
    ]
    assert len(clears) == 1 and clears[0]["firing"] == firing
    assert "chan-2" in str(clears[0]["reason"]) and clears[0]["by"] == BY
    assert sample.state.registration == "chan-2" and sample.state.fall is None


def test_10_the_new_sample_starts_from_nothing_and_can_retire_again(sample: Sample) -> None:
    _retired(sample)
    sample.at += timedelta(hours=1)
    sample.open("chan-2", DAYS[2])
    sample.play(DAYS[2], 1000, 1)
    assert sample.state.fall == 0 and sample.state.sessions == 1 and len(sample.halts()) == 1
    sample.play(DAYS[3], 1000 - LIMIT)
    assert len(sample.halts(RETIRED)) == 2 and len(sample.ends()) == 2


# The records beside the journal


def test_a_lost_opening_record_pages_once_a_run(tmp_path: Path) -> None:
    made = Sample(tmp_path, open_it=False)
    made.open(record=False)
    match = made.start(DAYS[0])
    match.run()
    (page,) = made.paged(SAMPLE_RECORDS)
    assert NAME in page
    made.start(DAYS[1])
    assert len(made.paged(SAMPLE_RECORDS)) == 2


def test_the_brokers_own_records_are_kept_beside_the_fall(sample: Sample) -> None:
    sample.play(DAYS[0], 1000, 1)
    fee = broker_record(amount="-3.5", at=SESSIONS.session(DAYS[1]).close)
    add(sample.journal, outside(fee), sample.at)
    sample.play(DAYS[1], 1000)
    assert sample.state.fall == 0
    assert dict(sample.state.booked or {}) == {"fee": Decimal("-3.5")}


def test_the_check_goes_on_from_its_text_and_an_older_releases_text_is_no_place() -> None:
    state = SampleState(CHAN, NAME, 3, judged=DAYS[0], fall=Decimal("1.5"), unmeasured=1)
    assert read_retiring(retiring_text((state,))) == (state,)
    older = "nothing: no strategy has a registration, and #915 builds the check"
    assert read_retiring(older) == read_retiring("") == read_retiring(NOTHING) == ()


def test_a_page_names_no_position_quantity_or_order(sample: Sample) -> None:
    _retired(sample)
    orders = [name for name in sample.journal.view().orders]
    for page in sample.paged():
        assert not any(name in page for name in orders)


def test_every_pass_that_cannot_finish_leaves_no_fresh_record(sample: Sample) -> None:
    """So execution refuses the strategy's orders once the last record is past its bound."""
    sample.start(DAYS[0])
    made = len(sample.records())
    sample.store.blobs[plan_key("paper", DAYS[0].isoformat())] = b"no plan"
    sample.at += timedelta(hours=1)
    assert sample.live is not None
    with pytest.raises(Halt, match="none this release reads"):
        sample.live.run()
    assert len(sample.records()) == made
