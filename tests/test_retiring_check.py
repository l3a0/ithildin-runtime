"""The retiring check and the ways a registered sample ends, for #915.

Each test opens a sample of `chan_bollinger` on a journal in memory, plays its sessions one at
a time, and runs `Match`, whose pass holds the check. A played session stores what its run
would have: the plan, data's result and snapshot at the last decision, the journal's entries,
and the read after the close. Every price, quantity and id is made up, and trades cost nothing
unless a test says so, so a fall is a price's move times the shares.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.adapters.alerts import RecordedAlerts
from ithildinruntime.core import (
    BUNDLE_PLAN_FORMAT,
    CLOSE_STAGE,
    DATA_STAGE,
    PLAN_FORMAT,
    PORTFOLIO_STAGE,
    REGISTRATION_LOST,
    RETIRED,
    RETIRING_MISSES,
    SAMPLE_FORMAT,
    SNAPSHOT_OUTPUT,
    STRATEGIES,
    TARGET_OUTPUT,
    UNMEASURED,
    VERDICT_ENDS,
    Alarm,
    BlobHeader,
    BlobRef,
    BundlePlan,
    CostKind,
    CostSchedule,
    CostSide,
    CostTerm,
    DecisionResult,
    Halt,
    HaltRecord,
    MatchRecord,
    Mode,
    Outage,
    OutputFile,
    Plan,
    PlanDecision,
    ReleaseTest,
    Retry,
    SampleEnded,
    SampleOpened,
    SampleState,
    Snapshot,
    Storage,
    StoreUnavailable,
    StrategyHalt,
    TargetPortfolio,
    account_halt_key,
    caps_key,
    decision_path_version,
    decode,
    encode,
    encode_output,
    find_in,
    journal_entry_key,
    kill_switch_key,
    load_registration,
    load_sessions,
    load_strategies,
    open_samples,
    output_key,
    plan_key,
    read_retiring,
    release_differs_key,
    replay_settled_key,
    result_key,
    retiring_text,
    sample_ended_key,
    sample_opened_key,
    samples_prefix,
    session_replayed_key,
    sha256_of,
    strategy_halt_key,
    strategy_halts_prefix,
    what_ran,
)
from ithildinruntime.journal import (
    ClearEntry,
    Journal,
    Record,
    SampleEndedEntry,
    SampleOpenedEntry,
    SendingEntry,
    StopClearedEntry,
    StopFiredEntry,
    StopStoredEntry,
    StrategyOffEntry,
    StrategyOnEntry,
)
from ithildinruntime.runtime.supervisor.alarms import (
    REGISTRATION_MISSING,
    RELEASE_UNREPLAYED,
    RETIRE_MISSED,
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
    confirm,
    decision,
    disputed,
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
OTHER = "zz_other"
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
    # A prefix whose next list is dropped once, as S3 closing a connection does.
    dropped: str | None = None

    def list(self, prefix: str, after: str | None) -> Sequence[str]:
        if self.dropped == prefix:
            self.dropped = None
            raise StoreUnavailable(prefix, "no answer: ConnectionClosedError")
        return super().list(prefix, after)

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
        self.costs: Callable[[str], CostSchedule] | None = None
        self.strategies = (CONFIG,)
        self.place = 0
        self.release = "r"
        self.bundle: str | None = None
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
            PLAN_FORMAT,
            "paper",
            run,
            Mode.PAPER,
            self.release,
            (PlanDecision(self.decided(day), (CHAN,)),),
            (),
        )
        if self.bundle is not None:
            made = BundlePlan(**vars(made) | {"format": BUNDLE_PLAN_FORMAT, "bundle": self.bundle})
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
            costs=self.costs or (lambda strategy: self.schedule),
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


# What a start costs


@pytest.mark.parametrize(("opened", "times"), [(False, 2), (True, 3)])
def test_a_start_with_an_open_sample_reads_the_entries_since_its_opening_once_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, opened: bool, times: int
) -> None:
    # The match and the retiring check each read the journal once, and the check on the caps
    # each verdict names reads the entries past the opening. 08-crosscutting-concepts.md's
    # `How long a killed supervisor takes to its first heartbeat` counts that read's time.
    sample = Sample(tmp_path, open_it=opened)
    sample.start(FIRST)
    for _ in range(3):
        newest = add(sample.journal, read(sample.at), sample.at)
    seen: list[str] = []
    get = sample.store.get
    monkeypatch.setattr(sample.store, "get", lambda key: (seen.append(key), get(key))[1])
    sample.start(FIRST)
    assert seen.count(journal_entry_key(ACCOUNT, newest)) == times
    # An entry before the opening is read by the first two alone.
    assert seen.count(journal_entry_key(ACCOUNT, 1)) == 2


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
    assert "sends no new order but those of a close after a broker's own trade" in page
    assert CHAN in page and "`ithildin halt clear` refuses this halt" in page
    assert "only the first session of a newer registration's sample ends it" in page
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
    sample.schedule = _costs("0.00002")
    # The fall is 449.99996, which rounds to 450 at the four places the record keeps.
    sample.play(DAYS[1], 1000 - LIMIT + Decimal("0.00008"))
    assert sample.state.fall == Decimal("449.9999") and sample.halts() == []


def test_1_the_result_and_not_the_size_ends_a_sample_that_reaches_both(tmp_path: Path) -> None:
    made = Sample(tmp_path, least_sessions=1, longest_sessions=2, registered=60, most_trades=60)
    made.play(DAYS[0], 1000, 1)
    made.play(DAYS[1], 1000 - LIMIT)
    assert _cause(made) == RETIRED


def test_1_each_page_is_scoped_by_its_strategy(sample: Sample) -> None:
    """The pager holds a repeat of one cause, so two strategies' pages need two."""
    _no_mark_held(sample)
    sample.play(DAYS[2], 1000 - LIMIT, prior=1000)
    assert {one.cause.partition(":")[2] for one in sample.raised} == {f"paper:{CHAN}"}


# A missing input


def _no_mark(sample: Sample, day: date) -> None:
    sample.play(day, None)


def _no_mark_held(sample: Sample) -> None:
    sample.play(DAYS[0], 1000, 1)
    _no_mark(sample, DAYS[1])


def _halted_read(sample: Sample, day: date) -> None:
    sample.play(day, 1000, halt="the broker did not answer")


def _no_costs(sample: Sample, day: date) -> None:
    sample.schedule = CostSchedule({})
    sample.play(day, 1000)


def _unmatched(sample: Sample, day: date) -> None:
    add(sample.journal, unmatched_fill(fill(f"stray-{day}", "b-stray")), sample.at)
    sample.play(day, 1000)


def _in_dispute(sample: Sample, day: date) -> None:
    (kept, *_) = sample.journal.view().order_fills
    add(sample.journal, disputed(replace(kept, price=Decimal(900 + day.day))), sample.at)
    sample.play(day, 1000)


@pytest.mark.parametrize(
    ("missing", "why"),
    [
        (_no_mark, "GLD"),
        (_halted_read, "the broker did not answer"),
        (_no_costs, "GLD"),
        (_unmatched, "stray"),
        (_in_dispute, "dispute"),
    ],
)
def test_2_one_missing_input_pages_and_the_written_number_in_a_row_halts(
    sample: Sample, missing: object, why: str
) -> None:
    sample.play(DAYS[0], 1000, 1)
    missing(sample, DAYS[1])  # type: ignore[operator]
    assert sample.halts() == [] and sample.state.unmeasured == 1 and why in sample.state.why
    # Nothing is held, so the page is not the one that says how to clear a halt.
    (page,) = sample.paged(RETIRE_MISSED)
    assert DAYS[1].isoformat() in page and "alone halts nothing" in page
    # The session keeps its place, so neither a tick nor a restart judges it again.
    sample.tick(DAYS[1])
    sample.start(DAYS[1])
    assert len(sample.paged()) == 1 and RETIRING_MISSES == 2
    missing(sample, DAYS[2])  # type: ignore[operator]
    (halt,) = sample.halts()
    assert halt.cause == UNMEASURED and sample.state.unmeasured == RETIRING_MISSES
    (page,) = sample.paged(RETIRE_UNMEASURED)
    assert "A halt holds" in page and len(sample.paged()) == 2 and sample.ends() == []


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


def _clear(sample: Sample) -> None:
    """Clear the strategy's one halt, on caps that ask for no release blob of the owner's."""
    _asks_for_a_release(sample, False)
    (key,) = sample.store.list(strategy_halts_prefix(ACCOUNT, CHAN), None)
    firing = f"{CHAN}/{key.rsplit('/', 1)[1].removesuffix('.json')}"
    add(sample.journal, ClearEntry(firing, None, "looked at", BY), sample.at)


def test_2_a_halt_a_person_cleared_does_not_come_back_for_the_same_session(
    sample: Sample,
) -> None:
    sample.play(DAYS[0], 1000, 1)
    _no_mark(sample, DAYS[1])
    _no_mark(sample, DAYS[2])
    _clear(sample)
    sample.start(DAYS[2])
    sample.tick(DAYS[2])
    assert len(sample.halts()) == 1


@pytest.mark.parametrize("lost", ["gone", "changed"])
def test_2_a_lost_registration_halts_at_the_start_and_once_a_run(sample: Sample, lost: str) -> None:
    sample.play(DAYS[0], 1000, 1)
    file = sample.folder / f"{NAME}.toml"
    kept = file.read_bytes()
    if lost == "gone":
        file.unlink()
    else:
        file.write_bytes(kept + b"\n")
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


def test_2_a_registration_of_another_strategy_is_not_the_one_the_opening_names(
    tmp_path: Path,
) -> None:
    made = Sample(tmp_path, open_it=False)
    made.register(NAME)
    file = made.folder / f"{NAME}.toml"
    file.write_bytes(file.read_bytes().replace(f'"{CHAN}"'.encode(), b'"drill_rest"'))
    sha, caps = load_registration(made.folder, NAME).sha256, encode(made.caps)
    entry = SampleOpenedEntry(NAME, sha, CHAN, PATH, FIRST, caps, sha256_of(caps), BY)
    add(made.journal, entry, made.at)
    made.start(DAYS[0])
    (halt,) = made.halts()
    assert halt.cause == REGISTRATION_LOST


def test_2_a_lost_registration_of_a_strategy_with_nothing_left_to_judge_halts_nothing(
    sample: Sample,
) -> None:
    add(sample.journal, SampleEndedEntry(sample.opened, "declared", "the owner's"), sample.at)
    (sample.folder / f"{NAME}.toml").unlink()
    sample.strategies = ()
    sample.start(DAYS[0])
    assert sample.halts() == [] and sample.paged(REGISTRATION_MISSING) == []


def test_2_a_lost_registration_of_a_dropped_strategy_with_an_order_out_halts_it(
    sample: Sample,
) -> None:
    at = sample.decided(DAYS[0])
    order = planned(1, 1, at=at)
    sample.send(order, sample.decide(DAYS[0], order), at)
    add(sample.journal, SampleEndedEntry(sample.opened, "declared", "the owner's"), sample.at)
    (sample.folder / f"{NAME}.toml").unlink()
    sample.strategies = ()
    sample.start(DAYS[1])
    (halt,) = sample.halts()
    assert halt.cause == REGISTRATION_LOST


def test_2_a_registration_lost_after_the_sample_ended_halts_a_strategy_still_followed(
    sample: Sample,
) -> None:
    sample.play(DAYS[0], 1000, 1)
    add(sample.journal, SampleEndedEntry(sample.opened, "declared", "the owner's"), sample.at)
    (sample.folder / f"{NAME}.toml").unlink()
    sample.start(DAYS[1])
    (halt,) = sample.halts()
    assert halt.cause == REGISTRATION_LOST and len(sample.paged(REGISTRATION_MISSING)) == 1


def test_2_a_place_lost_to_a_rollback_counts_as_one_session(sample: Sample) -> None:
    sample.play(DAYS[0], 1000, 1)
    for key in [k for k in sample.store.blobs if "/match/" in k]:
        old = decode(sample.store.blobs[key], MatchRecord)
        sample.store.blobs[key] = encode(replace(old, retiring="nothing: an older release"))
    sample.start(DAYS[4])
    assert sample.state.unmeasured == 1 and sample.state.judged == DAYS[3]
    assert sample.halts() == []


def test_2_a_dropped_strategy_still_holding_reads_its_missing_costs_as_no_measure(
    sample: Sample,
) -> None:
    """The real `stated_costs`, over a table that no longer holds the strategy."""
    from ithildinruntime.runtime.cost_worker import stated_costs
    from ithildinruntime.runtime.loop import Table

    sample.play(DAYS[0], 1000, 1)
    sample.strategies, sample.costs = (), stated_costs(Table(()))
    made = len(sample.records())
    sample.play(DAYS[1], 1000)
    assert CHAN in sample.state.why and sample.state.unmeasured == 1
    assert _cause(sample) == "decision_path" and len(sample.records()) > made


def test_2_a_dropped_strategy_whose_book_cannot_be_read_is_still_judged(sample: Sample) -> None:
    sample.play(DAYS[0], 1000, 1)
    sample.strategies = ()
    sample.play(DAYS[1], 1000)
    assert _cause(sample) == "decision_path"
    _in_dispute(sample, DAYS[2])
    assert sample.state.judged == DAYS[2] and sample.state.unmeasured == 1


def test_2_an_order_still_out_needs_the_read_after_the_close(sample: Sample) -> None:
    day = DAYS[0]
    sample.start(day)
    sample.plan(day)
    sample.snapshot(day, 1000)
    order = planned(1, 1, at=sample.decided(day))
    sample.place += 1
    sample.send(order, sample.decide(day, order), sample.decided(day))
    sample.after_close(day, halt="the broker did not answer")
    sample.tick(day)
    assert sample.state.unmeasured == 1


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


def test_3_each_missed_session_is_judged_in_order_and_the_first_bound_reached_wins(
    sample: Sample,
) -> None:
    """The supervisor was down for two evenings, and the caps were raised after the loss."""
    sample.play(DAYS[0], 1000, 1)
    for day, price in ((DAYS[1], 1000 - LIMIT), (DAYS[2], 1000)):
        sample.plan(day)
        sample.snapshot(day, price)
        sample.trade(day, 0, price)
        sample.after_close(day)
    sample.write_caps(replace(sample.caps, max_gross=Decimal(1001)))
    sample.start(DAYS[3])
    (end,), (halt,) = sample.ends(), sample.halts()
    assert end.cause == halt.cause == RETIRED
    assert sample.state.judged == DAYS[2] and sample.state.fall == 0


def test_3_one_refused_quote_among_missed_sessions_halts_nothing(sample: Sample) -> None:
    sample.play(DAYS[0], 1000, 1)
    for day, price, prior in ((DAYS[1], None, None), (DAYS[2], 990, 1010)):
        sample.plan(day)
        sample.snapshot(day, price, prior)
        sample.trade(day, 0, 990)
        sample.after_close(day)
    sample.start(DAYS[3])
    assert (sample.state.unmeasured, sample.state.fall) == (0, 20) and sample.halts() == []
    # The later session's bars were stored already, so the refused one was measured at once.
    assert sample.paged() == []


def _missed(sample: Sample, day: date, price: object, qty: object = 0) -> None:
    """A session that ran whole while the supervisor was down, so nobody judged it."""
    sample.plan(day)
    sample.snapshot(day, price)
    sample.trade(day, qty, 1000 if price is None else price)
    sample.after_close(day)


def test_3_a_refused_quote_after_a_good_one_among_missed_sessions_counts_once(
    sample: Sample,
) -> None:
    sample.play(DAYS[0], 1000, 1)
    _missed(sample, DAYS[1], 1000)
    _missed(sample, DAYS[2], None)
    sample.start(DAYS[3])
    assert sample.state.unmeasured == 1 and sample.halts() == []


def test_3_a_trade_closed_in_a_later_missed_session_ends_no_earlier_one(tmp_path: Path) -> None:
    made = Sample(tmp_path, registered=1, least_trades=1, most_trades=3, least_sessions=1)
    made.play(DAYS[0], 1000, 1)
    _missed(made, DAYS[1], 1000)
    _missed(made, DAYS[2], 1000 - LIMIT)
    _missed(made, DAYS[3], 1000 - LIMIT, -1)
    made.start(DAYS[4])
    assert _cause(made) == RETIRED and made.state.trades == 1


def test_3_the_first_sessions_missed_count_each_where_a_record_names_the_sample(
    sample: Sample,
) -> None:
    day = DAYS[0]
    sample.start(day)
    sample.plan(day)
    sample.snapshot(day, 1000)
    sample.trade(day, 1, 1000)
    sample.start(DAYS[3])
    assert sample.state.unmeasured == 3 and len(sample.halts(UNMEASURED)) == 1


def test_3_a_row_of_missed_sessions_holds_one_halt_until_a_person_clears_it(
    sample: Sample,
) -> None:
    sample.play(DAYS[0], 1000, 1)
    sample.start(DAYS[7])
    assert sample.state.unmeasured == 6 and len(sample.halts(UNMEASURED)) == 1
    # The first alone, the one that reached the number and the last.
    assert len(sample.paged()) == 3
    _no_mark(sample, DAYS[7])
    assert len(sample.halts(UNMEASURED)) == 1 and len(sample.paged()) == 4
    _clear(sample)
    _no_mark(sample, DAYS[8])
    assert len(sample.halts(UNMEASURED)) == 2


def test_3_a_row_after_a_measured_session_holds_a_halt_of_its_own(sample: Sample) -> None:
    sample.play(DAYS[0], 1000, 1)
    stated = sample.schedule
    for count, day in ((1, 1), (2, 4)):
        _no_costs(sample, DAYS[day])
        _no_costs(sample, DAYS[day + 1])
        assert len(sample.halts(UNMEASURED)) == count
        sample.schedule = stated
        sample.play(DAYS[day + 2], 1000)
        assert sample.state.unmeasured == 0


def test_3_a_row_from_an_opening_on_a_day_with_no_session_halts_the_strategy(
    tmp_path: Path,
) -> None:
    made = Sample(tmp_path, open_it=False)
    sunday = DAYS[1] - timedelta(days=1)
    assert sunday not in SESSIONS.sessions
    made.open(session=sunday)
    made.start(DAYS[1])
    made.trade(DAYS[1], 1, 1000)
    made.start(DAYS[3])
    assert made.state.unmeasured == 2 and len(made.halts(UNMEASURED)) == 1


def _brokers(sample: Sample, day: date) -> None:
    made = fill(f"theirs-{day}", "b-theirs", 1, 1000, at=sample.at)
    bring_in(sample.journal, made, source="broker", at=sample.at)


def _raise_read(sample: Sample, day: date) -> None:
    _under(sample, day, replace(sample.caps, max_gross=Decimal(2000)))


@pytest.mark.parametrize("later", [_brokers, _raise_read])
@pytest.mark.parametrize("bound", [RETIRED, "registered_size"])
def test_3_what_a_later_session_journaled_takes_no_end_from_a_bound_reached_before_it(
    tmp_path: Path, later: Callable[[Sample, date], None], bound: str
) -> None:
    retires = bound == RETIRED
    made = Sample(tmp_path, registered=60 if retires else 1, least_trades=1, most_trades=60)
    made.play(DAYS[0], 1000, 1)
    # Nobody judged this evening, on which the sample came to its bound.
    _missed(made, DAYS[1], 1000 - LIMIT if retires else 1000, 0 if retires else -1)
    made.at = made.decided(DAYS[2])
    later(made, DAYS[2])
    made.start(DAYS[3])
    assert _cause(made) == bound


def test_3_an_entry_of_an_earlier_session_ends_the_sample_before_a_later_ones_size(
    tmp_path: Path,
) -> None:
    made = Sample(tmp_path, registered=1, least_trades=1, most_trades=60)
    made.play(DAYS[0], 1000, 1)
    _missed(made, DAYS[1], 1000)
    made.at = SESSIONS.session(DAYS[1]).close
    _brokers(made, DAYS[1])
    _missed(made, DAYS[2], 1000, -1)
    made.start(DAYS[3])
    assert _cause(made) == "broker_trade"


def test_3_the_first_entry_that_ends_a_sample_names_the_cause(tmp_path: Path) -> None:
    """The first missed evening reached the size too, and the second held more of each cause."""
    made = Sample(tmp_path, registered=1, least_trades=1, most_trades=60)
    made.play(DAYS[0], 1000, 1)
    # Each verdict from here on read a raised limit.
    made.caps = replace(made.caps, max_gross=Decimal(2000))
    _missed(made, DAYS[1], 1000, -1)
    made.at = made.decided(DAYS[2]) - timedelta(minutes=1)
    _brokers(made, DAYS[2])
    _missed(made, DAYS[2], 1000, 1)
    made.start(DAYS[3])
    assert _cause(made) == "raised_limit"


def test_3_a_session_that_held_nothing_needs_no_read_for_a_later_ones_shares(
    sample: Sample,
) -> None:
    sample.start(DAYS[0])
    for day in DAYS[:2]:
        sample.plan(day)
        sample.snapshot(day, 1000)
        sample.trade(day, 0, 1000)
    _missed(sample, DAYS[2], 1000, 1)
    sample.start(DAYS[3])
    assert sample.state.unmeasured == 0 and sample.paged() == []


def test_3_shares_sold_since_still_need_the_read_after_the_close_they_were_held_at(
    sample: Sample,
) -> None:
    sample.play(DAYS[0], 1000, 1)
    sample.plan(DAYS[1])
    sample.snapshot(DAYS[1], 1000)
    sample.trade(DAYS[1], 0, 1000)
    _missed(sample, DAYS[2], 1000, -1)
    sample.start(DAYS[3])
    (page,) = sample.paged(RETIRE_MISSED)
    assert DAYS[1].isoformat() in page and "stored no result" in page


@pytest.mark.parametrize("late", [False, True], ids=["on its evening", "missed"])
def test_3_an_order_of_a_later_session_asks_for_no_earlier_read(sample: Sample, late: bool) -> None:
    sample.play(DAYS[0], 1000)
    for day in DAYS[1:3]:
        if not late:
            sample.start(day)
        sample.plan(day)
        sample.snapshot(day, 1000)
        if day == DAYS[2]:
            order = planned(1, 1, at=sample.decided(day))
            sample.place += 1
            sample.send(order, sample.decide(day, order), sample.decided(day))
        else:
            sample.trade(day, 0, 1000)
        sample.after_close(day, halt="no answer")
        if not late:
            sample.tick(day)
    sample.start(DAYS[3])
    # Only the order's own session needed the read, so one session was not measured.
    assert sample.state.unmeasured == 1 and sample.halts() == []


def test_3_an_order_counts_from_the_session_that_made_it(sample: Sample) -> None:
    """Its acknowledgement came a session later, and its own session's read never came."""
    from ithildinruntime.journal import IntentEntry

    sample.play(DAYS[0], 1000)
    day = DAYS[1]
    sample.plan(day)
    sample.snapshot(day, 1000)
    at = sample.decided(day)
    order = planned(1, 1, at=at)
    name = order.client_order_id
    add(sample.journal, IntentEntry(sample.decide(day, order), order), at)
    kept = encode(sample.caps)
    add(sample.journal, replace(verdict(name), caps=kept, caps_sha256=sha256_of(kept)), at)
    add(sample.journal, SendingEntry(name), at)
    sample.after_close(day, halt="no answer")
    add(sample.journal, ack(name, "b-late"), sample.decided(DAYS[2]))
    sample.start(DAYS[2])
    assert sample.state.unmeasured == 1 and "read after the close" in str(sample.state.why)


def _loses_its_place(sample: Sample) -> None:
    """Each match record holds an older release's text, as after a rollback."""
    for key in [k for k in sample.store.blobs if "/match/" in k]:
        old = decode(sample.store.blobs[key], MatchRecord)
        sample.store.blobs[key] = encode(replace(old, retiring="nothing: an older release"))


def test_3_a_place_lost_stays_lost_until_a_session_is_judged(sample: Sample) -> None:
    sample.play(DAYS[0], 1000, 1)
    _loses_its_place(sample)
    live = sample.match(DAYS[4])
    sample.at = SESSIONS.session(DAYS[4]).close - timedelta(hours=6)
    judged, live._retiring._judge_one = live._retiring._judge_one, _unanswered
    with pytest.raises(StoreUnavailable):
        live.run(record=True)
    live._retiring._judge_one = judged
    live.run(record=True)
    assert sample.state.unmeasured == 1 and sample.halts() == []


def _unanswered(*given: object) -> None:
    raise StoreUnavailable("k", "the store did not answer")


def test_3_a_missed_session_is_judged_without_a_later_ones_fills(sample: Sample) -> None:
    sample.play(DAYS[0], 1000, 2)
    for day, price, qty in ((DAYS[1], 1000, 0), (DAYS[2], 999, -1)):
        sample.plan(day)
        sample.snapshot(day, price)
        sample.trade(day, qty, price)
        sample.after_close(day)
    sample.start(DAYS[3])
    assert (sample.state.unmeasured, sample.state.fall) == (0, 2) and sample.paged() == []


def test_3_an_end_a_killed_pass_never_paged_pages_once_a_newer_sample_starts(
    sample: Sample,
) -> None:
    sample.play(DAYS[0], 1000)
    add(sample.journal, SampleEndedEntry(sample.opened, "declared", "the owner's"), sample.at)
    sample.open("chan-2", DAYS[1])
    sample.start(DAYS[1])
    (page,) = sample.paged(SAMPLE_ENDED)
    assert f"the sample {NAME} of" in page


def test_3_an_earlier_sample_is_not_judged_on_the_newer_ones_sessions(sample: Sample) -> None:
    """Both of the newer sample's sessions were missed, and the position is the earlier one's."""
    sample.play(DAYS[0], 1000, 1)
    add(sample.journal, SampleEndedEntry(sample.opened, "declared", "the owner's"), sample.at)
    second = sample.open("chan-2", DAYS[2])
    for day, price in ((DAYS[1], 1000), (DAYS[2], 1000 - LIMIT)):
        sample.plan(day)
        sample.snapshot(day, price)
        sample.trade(day, 0, price)
        sample.after_close(day)
    sample.start(DAYS[3])
    assert sample.state.opened == second and sample.halts(RETIRED) == []


def test_3_an_earlier_samples_last_session_is_judged_before_the_newer_one_starts(
    sample: Sample,
) -> None:
    sample.play(DAYS[0], 1000, 1)
    day = DAYS[1]
    sample.plan(day)
    sample.snapshot(day, 1000 - LIMIT)
    sample.trade(day, 0, 1000)
    sample.after_close(day)
    sample.at = SESSIONS.session(day).close + timedelta(hours=1)
    add(sample.journal, SampleEndedEntry(sample.opened, "declared", "the owner's"), sample.at)
    sample.at += timedelta(hours=1)
    second = sample.open("chan-2", DAYS[2])
    sample.start(DAYS[2])
    (page,) = sample.paged(RETIRE_REACHED)
    assert len(sample.halts(RETIRED)) == 1 and "the supervisor clears this halt" in page
    assert sample.state.opened == second and sample.state.judged is None
    # That halt is the earlier sample's, so the newer one's first session releases it.
    assert len(sample.journal.view().clears) == 1


@pytest.mark.parametrize("approved", [False, True], ids=["intent", "verdict"])
def test_3_a_pass_waits_while_an_order_is_on_its_way_to_the_broker(
    sample: Sample, approved: bool
) -> None:
    """An entry between an order's `intent` and its `sending` would make the send give it up."""
    from ithildinruntime.journal import IntentEntry

    day = DAYS[0]
    sample.start(day)
    at = sample.at = sample.decided(day)
    order = planned(1, 1, at=at)
    seq = sample.decide(day, order)
    add(sample.journal, IntentEntry(seq, order), at)
    if approved:
        kept = encode(sample.caps)
        said = replace(verdict(order.client_order_id), caps=kept, caps_sha256=sha256_of(kept))
        add(sample.journal, said, at)
    sample.write_caps(replace(sample.caps, max_gross=Decimal(1001)))
    assert sample.live is not None
    sample.live.run()
    assert sample.ends() == [] and sample.live.owes
    # A halt takes no number in the journal, so a start in that time still writes it, once.
    file = sample.folder / f"{NAME}.toml"
    kept = file.read_bytes()
    file.unlink()
    sample.start(day)
    sample.live.run()
    assert len(sample.halts(REGISTRATION_LOST)) == 1
    assert len(sample.paged(REGISTRATION_MISSING)) == 1 and sample.ends() == []
    file.write_bytes(kept)
    # One left there by a process that died holds nothing back for long.
    sample.at = at + timedelta(minutes=5) - timedelta(microseconds=1)
    sample.live.run()
    assert sample.ends() == [] and sample.live.owes
    sample.at = at + timedelta(minutes=5)
    sample.live.run()
    assert _cause(sample) == "raised_limit"


# The size


def _round_trip(sample: Sample, first: int) -> None:
    sample.play(DAYS[first], 1000, 1)
    sample.play(DAYS[first + 1], 1000, -1)


def _on_its_way(sample: Sample, day: date) -> None:
    """An order between its `intent` and its `sending`, at the time the clock reads."""
    from ithildinruntime.journal import IntentEntry

    order = planned(1, 1, at=sample.decided(day))
    add(sample.journal, IntentEntry(sample.decide(day, order), order), sample.at)


def test_3_a_retired_halt_waits_for_no_entry_of_its_session(sample: Sample) -> None:
    """The caps a verdict read end the sample, so the fall's halt has another cause's entry."""
    sample.play(DAYS[0], 1000, 1)
    sample.plan(DAYS[1])
    sample.snapshot(DAYS[1], 1000 - LIMIT)
    sample.at = sample.decided(DAYS[1])
    _raise_read(sample, DAYS[1])
    sample.after_close(DAYS[1])
    sample.at = SESSIONS.session(DAYS[2]).close - timedelta(hours=7)
    _on_its_way(sample, DAYS[2])
    live = sample.match(DAYS[2])
    live.run(record=True)
    assert len(sample.halts(RETIRED)) == 1 and sample.ends() == [] and live.owes
    sample.at += timedelta(minutes=5)
    live.run()
    assert len(sample.halts(RETIRED)) == 1 and _cause(sample) == "raised_limit"


def test_3_a_missed_session_pages_once_though_a_later_ones_entry_waits(sample: Sample) -> None:
    sample.play(DAYS[0], 1000, 1)
    _missed(sample, DAYS[2], 1000 - LIMIT)
    sample.at = SESSIONS.session(DAYS[3]).close - timedelta(hours=7)
    _on_its_way(sample, DAYS[3])
    live = sample.match(DAYS[3])
    live.run(record=True)
    live.run()
    assert sample.ends() == [] and len(sample.halts(RETIRED)) == 1
    assert len(sample.paged(RETIRE_MISSED)) == 1


def test_3_another_strategys_newer_sample_does_not_say_this_one_trades_on(
    sample: Sample,
) -> None:
    sample.play(DAYS[0], 1000, 1)
    _hand_over(sample)
    sample.play(DAYS[1], 1000 - LIMIT)
    (page,) = sample.paged(RETIRE_REACHED)
    assert "`ithildin halt clear` refuses this halt" in page and "trades on" not in page


def _hand_over(sample: Sample) -> None:
    """The sample ends and another strategy's opens, since an account holds one open at a time.

    The other's registration is in no folder, so the check halts that strategy.
    """
    add(sample.journal, SampleEndedEntry(sample.opened, "declared", "the owner's"), sample.at)
    caps = encode(sample.caps)
    opened = SampleOpenedEntry("gone", "a" * 64, OTHER, PATH, FIRST, caps, sha256_of(caps), BY)
    add(sample.journal, opened, sample.at)


def test_3_one_strategys_wait_holds_back_no_other_strategys_halt(sample: Sample) -> None:
    sample.strategies = (CONFIG, replace(CONFIG, name=OTHER))
    _retired(sample)
    sample.at += timedelta(hours=1)
    sample.opened = sample.open("chan-2", DAYS[2])
    _hand_over(sample)
    sample.at = SESSIONS.session(DAYS[2]).close - timedelta(hours=6)
    _on_its_way(sample, DAYS[2])
    live = sample.match(DAYS[2])
    live.run(record=True)
    # The first strategy's `clear` waits for the order, and the other's halt is stored.
    assert sample.journal.view().clears == {} and live.owes
    assert sample.store.list(strategy_halts_prefix(ACCOUNT, OTHER), None)
    sample.at += timedelta(minutes=5, seconds=1)
    live.run(record=True)
    assert len(sample.journal.view().clears) == 1


@pytest.mark.parametrize("same", [False, True], ids=["another entry", "the same end"])
def test_9_an_entry_another_writer_beat_is_viewed_again_and_never_written_twice(
    sample: Sample, same: bool
) -> None:
    live = sample.match(DAYS[0])
    sample.at = SESSIONS.session(DAYS[0]).close - timedelta(hours=6)
    sample.write_caps(replace(sample.caps, max_gross=Decimal(1001)))
    ended = SampleEndedEntry(sample.opened, "raised_limit", "another process's")
    beat = _beaten(sample, ended if same else read(sample.at))
    live.run(record=True)
    assert beat and [one.cause for one in sample.ends()] == ["raised_limit"]


def test_9_an_earlier_samples_end_gets_its_record_from_a_check_that_lost_its_place(
    sample: Sample,
) -> None:
    _retired(sample)
    (key,) = [one for one in sample.store.blobs if one.endswith("/ended.json")]
    del sample.store.blobs[key]
    _loses_its_place(sample)
    sample.at += timedelta(hours=1)
    sample.open("chan-2", DAYS[2])
    sample.start(DAYS[2])
    assert key in sample.store.blobs


def test_9_a_clear_another_supervisor_wrote_first_is_not_written_twice(sample: Sample) -> None:
    firing = _retired(sample)
    sample.at += timedelta(hours=1)
    sample.open("chan-2", DAYS[2])
    live = sample.match(DAYS[2])
    sample.at = SESSIONS.session(DAYS[2]).close - timedelta(hours=6)
    beat = _beaten(sample, ClearEntry(firing, None, "another process's", BY))
    live.run(record=True)
    assert beat and _clears(sample) == [firing]


def _clears(sample: Sample) -> list[object]:
    entries = [one.body for one in sample.journal.read()]
    return [body["firing"] for body in entries if body["kind"] == "clear"]


def _beaten(sample: Sample, entry: Record) -> list[int]:
    """Another writer's `entry` takes the number of the next one the check writes."""
    beat: list[int] = []
    create = sample.store.create

    def create_after(key: str, data: bytes, sha256: str) -> str:
        if key.startswith("journal/") and not beat:
            beat.append(0)
            beat[0] = add(sample.journal, entry, sample.at)
        return create(key, data, sha256)

    sample.store.create = create_after  # type: ignore[method-assign]
    return beat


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


def test_4_the_sample_ends_at_its_size_in_sessions(tmp_path: Path) -> None:
    made = Sample(tmp_path, counted_in="sessions", registered=2, least_sessions=1, most_trades=60)
    made.play(DAYS[0], 1000)
    assert made.state.decided == 1 and made.ends() == []
    made.play(DAYS[1], 1000)
    (end,) = made.ends()
    assert end.cause == "registered_size"


def test_4_a_decision_from_before_the_opening_is_no_part_of_the_size(tmp_path: Path) -> None:
    made = Sample(tmp_path, open_it=False)
    made.play(DAYS[0], 1000)
    made.open()
    made.start(DAYS[1])
    assert (made.state.decided, made.state.sessions) == (0, 1)


def test_4_another_strategys_decision_is_no_session_of_this_ones(sample: Sample) -> None:
    sample.play(DAYS[0], 1000)
    sample.start(DAYS[1])
    sample.plan(DAYS[1])
    at = sample.decided(DAYS[1])
    entry = decision(at=at)
    others = tuple(replace(one, strategy="drill_rest") for one in entry.targets)
    add(sample.journal, replace(entry, targets=others), at)
    sample.snapshot(DAYS[1], 1000)
    sample.after_close(DAYS[1])
    sample.tick(DAYS[1])
    assert (sample.state.decided, sample.state.sessions) == (1, 2)


def _asks_for_a_release(sample: Sample, needs: bool) -> None:
    """The caps say whether a clear needs the owner's release blob beside it."""
    document = json.loads(sample.store.blobs[caps_key(ACCOUNT)])
    blob = json.dumps(document | {"release_needs_blob": needs}).encode()
    sample.store.blobs[caps_key(ACCOUNT)] = blob


def _firing(sample: Sample, day: date) -> str:
    """An account halt that stands from an hour before `day`'s decision, and its id."""
    at = sample.decided(day) - timedelta(hours=1)
    key = account_halt_key(ACCOUNT, "execution", "book_differs", at, 1)
    sample.store.create(key, b"{}", "")
    return key.rsplit("/", 1)[1].removesuffix(".json")


@pytest.mark.parametrize("needs", [False, True], ids=["released", "the owner's release missing"])
def test_4_a_session_the_accounts_halt_or_loss_stop_covers_is_no_part_of_the_size(
    sample: Sample, needs: bool
) -> None:
    _asks_for_a_release(sample, needs)
    sample.play(DAYS[0], 1000)
    firing = _firing(sample, DAYS[1])
    sample.play(DAYS[1], 1000)
    assert (sample.state.decided, sample.state.sessions) == (1, 2)
    add(sample.journal, ClearEntry(firing, None, "the book agrees", BY), sample.at)
    sample.play(DAYS[2], 1000)
    # A clear that releases the halt lets the later session count, and the covered one stays out.
    counted = 1 if needs else 2
    assert sample.state.decided == counted
    stop = StopFiredEntry("a" * 32, None, None, None, None, "the day's loss read past it")
    fired = add(sample.journal, stop, sample.at)
    add(sample.journal, StopStoredEntry(fired, '"tag"'), sample.at)
    sample.play(DAYS[3], 1000)
    assert sample.state.decided == counted
    add(sample.journal, StopClearedEntry(fired, "looked at", BY), sample.at)
    sample.play(DAYS[4], 1000)
    assert (sample.state.decided, sample.state.sessions) == (1 if needs else 3, 5)


def test_4_a_session_a_persons_kill_switch_covers_counts(sample: Sample) -> None:
    sample.play(DAYS[0], 1000)
    sample.store.create(kill_switch_key(ACCOUNT), b"{}", "")
    sample.play(DAYS[1], 1000)
    assert sample.state.decided == 2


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


def _under(sample: Sample, day: date, caps: object) -> None:
    """One order of `day`'s decision, whose verdict read `caps`."""
    at = sample.decided(day)
    order = planned(1, 1, at=at)
    sample.place += 1
    sample.send(order, sample.decide(day, order), at, caps=caps)


def test_6_a_raise_an_earlier_sample_traded_under_ends_a_newer_one_only_once_used_again(
    sample: Sample,
) -> None:
    raised_caps = replace(sample.caps, max_gross=Decimal(2000))
    sample.start(DAYS[0])
    _under(sample, DAYS[0], raised_caps)
    assert sample.live is not None
    sample.live.run()
    assert _cause(sample) == "raised_limit"
    sample.at += timedelta(hours=1)
    sample.open("chan-2", DAYS[1])
    sample.start(DAYS[1])
    assert len(sample.ends()) == 1
    _under(sample, DAYS[1], raised_caps)
    sample.live.run()
    assert [one.cause for one in sample.ends()] == ["raised_limit"] * 2


def test_6_a_raise_read_before_the_opening_dates_from_its_first_use_after_it(
    tmp_path: Path,
) -> None:
    made = Sample(tmp_path, registered=60, least_trades=1, most_trades=60)
    low, high = made.caps, replace(made.caps, max_gross=Decimal(2000))
    made.caps = high
    made.play(DAYS[0], 1000, 1)
    made.play(DAYS[1], 1000, -1)
    made.caps = low
    made.at += timedelta(hours=1)
    made.open("chan-2", DAYS[2], registered=1, least_trades=1, most_trades=60)
    made.play(DAYS[2], 1000, 1)
    _missed(made, DAYS[3], 1000, -1)
    made.caps = high
    _missed(made, DAYS[4], 1000, 1)
    made.start(DAYS[5])
    assert [one.cause for one in made.ends()] == ["raised_limit", "registered_size"]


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


RELEASES = [f"sha256:{one * 64}" for one in "ab"]


def _differs(sample: Sample, release: str, data: bytes = b"{}") -> str:
    """Overnight, the replay of the sample's sessions under `release` changed an order."""
    key = release_differs_key("paper", FIRST.isoformat(), NAME, release)
    sample.store.create(key, data, "")
    return key


def test_7_a_release_that_changes_an_order_ends_the_sample_once_it_ran_a_decision(
    sample: Sample,
) -> None:
    first, second = RELEASES
    sample.release = first
    sample.play(DAYS[0], 1000, 1)
    key = _differs(sample, second)
    sample.release = second
    # The run's start comes before the release has run a decision, so the sample is open yet. Its
    # plan already names the release, and a rollback would still keep the sample.
    sample.start(DAYS[1])
    sample.plan(DAYS[1])
    sample.start(DAYS[1])
    assert _cause(sample) is None
    sample.snapshot(DAYS[1], 1000)
    sample.trade(DAYS[1], 0, 1000)
    sample.after_close(DAYS[1])
    sample.tick(DAYS[1])
    (end,) = sample.ends()
    assert end.cause == "release_changed_orders"
    assert key in end.reason and DAYS[1].isoformat() in end.reason
    assert len(sample.paged(SAMPLE_ENDED)) == 1
    assert end.cause not in VERDICT_ENDS


def test_7_a_release_rolled_back_before_it_ran_a_decision_keeps_the_sample_open(
    sample: Sample,
) -> None:
    first, second = RELEASES
    sample.release = first
    sample.play(DAYS[0], 1000, 1)
    _differs(sample, second)
    for day in DAYS[1:3]:
        sample.play(day, 1000)
    assert _cause(sample) is None and sample.paged(SAMPLE_ENDED) == []


def test_7_a_release_paper_ran_before_its_replay_differed_ends_the_sample_at_the_next_start(
    sample: Sample,
) -> None:
    first, second = RELEASES
    sample.release = first
    sample.play(DAYS[0], 1000, 1)
    sample.release = second
    sample.play(DAYS[1], 1000)
    assert _cause(sample) is None
    _differs(sample, second)
    # Rolled back since, and a decision already ran on it.
    sample.release = first
    sample.start(DAYS[2])
    assert _cause(sample) == "release_changed_orders"


def test_7_a_bundle_that_changes_an_order_under_one_image_ends_the_sample(sample: Sample) -> None:
    """The replay names what ran by the image and its bundle, so either one's move is a change."""
    sample.release, (first, second) = RELEASES[0], ("b" * 64, "c" * 64)
    sample.bundle = first
    sample.play(DAYS[0], 1000, 1)
    # A change under the image alone, or under it with another bundle, is no change of this run's.
    _differs(sample, RELEASES[0])
    _differs(sample, what_ran(RELEASES[0], second))
    sample.play(DAYS[1], 1000)
    assert _cause(sample) is None
    sample.bundle = second
    sample.play(DAYS[2], 1000)
    (end,) = sample.ends()
    assert end.cause == "release_changed_orders"
    assert f"{RELEASES[0]} with bundle {second[:12]}" in end.reason


def test_7_a_newer_sample_answers_for_no_decision_before_it_opened(sample: Sample) -> None:
    first, second = RELEASES
    sample.release = second
    sample.play(DAYS[0], 1000, 1)
    view = sample.journal.view()
    ((seq, opened),) = view.samples.items()
    later = max(view.decisions)
    _differs(sample, second)
    retiring = sample.match(DAYS[1])._retiring
    assert retiring._orders_changed(view, seq, opened) is not None
    assert retiring._orders_changed(view, later, opened) is None


def test_7_an_earlier_plan_nobody_can_read_stops_no_match(sample: Sample) -> None:
    sample.release = RELEASES[0]
    sample.play(DAYS[0], 1000, 1)
    sample.store.blobs[plan_key("paper", DAYS[0].isoformat())] = b"{}"
    sample.release = RELEASES[1]
    sample.start(DAYS[1])
    sample.plan(DAYS[1])
    sample.tick(DAYS[1])
    # The match read the broken plan and went on, and the page names its session.
    (page,) = sample.paged(RELEASE_UNREPLAYED)
    assert f"{DAYS[0].isoformat()} ran on a release no plan can name" in page
    assert _cause(sample) is None and sample.halts() == []


def test_7_a_plan_the_store_does_not_answer_for_ends_no_walk_and_pages_no_missing_night(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store's own alarm says it. A later day still ends a sample a release changed."""
    first, second = RELEASES
    sample.release = first
    sample.play(DAYS[0], 1000)
    sample.release = second
    sample.play(DAYS[1], 1000)
    retiring = sample.match(DAYS[2])._retiring
    view = sample.journal.view()
    ((seq, opened),) = view.samples.items()
    plan = retiring._plan

    def silent(day: date) -> Plan | None:
        if day == DAYS[0]:
            raise Outage("the store did not answer")
        return plan(day)

    monkeypatch.setattr(retiring, "_plan", silent)
    sample.plan(DAYS[2])
    paged = sample.paged(RELEASE_UNREPLAYED)
    retiring._replay_ran(view, seq, opened)
    assert sample.paged(RELEASE_UNREPLAYED) == paged
    _differs(sample, second)
    retiring._replays.clear()
    assert retiring._orders_changed(view, seq, opened) is not None


def test_7_a_decided_session_with_no_plan_keeps_the_sample_open_and_halts_nothing(
    sample: Sample,
) -> None:
    sample.release = RELEASES[0]
    sample.play(DAYS[0], 1000, 1)
    _differs(sample, RELEASES[1])
    kept = plan_key("paper", DAYS[0].isoformat())
    sample.store.blobs = {k: v for k, v in sample.store.blobs.items() if k != kept}
    match = sample.match(DAYS[1])
    view = sample.journal.view()
    ((seq, opened),) = view.samples.items()
    assert match._retiring._orders_changed(view, seq, opened) is None


@pytest.mark.parametrize("stored", ["nothing", "a bundle's", "a result", "settled", "differs"])
def test_7_a_release_no_replay_ran_the_sample_on_pages_once_a_run(
    sample: Sample, stored: str
) -> None:
    """A timer that is off, or that no apply brought to the VM, fails nothing by itself."""
    first, second = RELEASES
    sample.release = first
    sample.play(DAYS[0], 1000, 1)
    assert sample.paged(RELEASE_UNREPLAYED) == [], "the release ran every session itself"
    home = FIRST.isoformat()
    if stored == "a result":
        key = session_replayed_key("paper", home, NAME, second, DAYS[0])
        sample.store.create(key, b"{}", "")
    elif stored == "a bundle's":
        # A bundle ran on the same image, whose name the bundle's begins with.
        ran = what_ran(second, "d" * 64)
        key = session_replayed_key("paper", home, NAME, ran, DAYS[0])
        sample.store.create(key, b"{}", "")
        sample.store.create(replay_settled_key("paper", home, NAME, DAYS[0], ran), b"{}", "")
    elif stored == "settled":
        sample.store.create(replay_settled_key("paper", home, NAME, DAYS[0], second), b"{}", "")
    elif stored == "differs":
        _differs(sample, second)
    sample.release = second
    sample.start(DAYS[1])
    sample.plan(DAYS[1])
    sample.tick(DAYS[1])
    sample.tick(DAYS[1])
    pages = sample.paged(RELEASE_UNREPLAYED)
    assert len(pages) == (stored in ("nothing", "a bundle's"))
    assert _cause(sample) is None
    if pages:
        assert second in pages[0] and DAYS[0].isoformat() in pages[0]


def test_7_another_samples_changed_order_ends_nothing(sample: Sample) -> None:
    sample.release = RELEASES[0]
    sample.play(DAYS[0], 1000, 1)
    key = release_differs_key("paper", FIRST.isoformat(), "another-1", RELEASES[0])
    sample.store.create(key, b"{}", "")
    sample.start(DAYS[1])
    assert _cause(sample) is None


def test_7_an_end_the_owner_declared_ends_the_sample_under_its_cause(sample: Sample) -> None:
    sha = sha256_of((sample.folder / f"{NAME}.toml").read_bytes())
    said = f'format = 1\nregistration = "{sha}"\ncause = "owner_early_end"\n'
    declared = said + 'reason = "the spread broke"\ndeclared_on = 2026-10-05\n'
    (sample.folder / f"{NAME}.end.toml").write_text(declared)
    sample.start(DAYS[0])
    (end,) = sample.ends()
    assert end.cause == "owner_early_end" and "the spread broke" in end.reason


@pytest.mark.parametrize(
    ("brokers", "cause"), [(False, RETIRED), (True, "broker_trade")], ids=["none", "a sale"]
)
def test_3_a_brokers_sale_after_a_missed_close_counts_in_the_fall_judged_late(
    sample: Sample, brokers: bool, cause: str
) -> None:
    sample.play(DAYS[0], 1000, 1)
    _missed(sample, DAYS[1], 1000 - LIMIT)
    sample.at = SESSIONS.session(DAYS[1]).close + timedelta(minutes=1)
    if brokers:
        sold = fill("theirs", "b-theirs", -1, 900, at=sample.at)
        bring_in(sample.journal, sold, source="broker")
    sample.start(DAYS[2])
    assert _cause(sample) == cause and len(sample.halts(RETIRED)) == (not brokers)


@pytest.mark.parametrize(("source", "cause"), [("broker", "broker_trade"), ("other", None)])
def test_7_a_trade_the_broker_made_itself_ends_the_sample(
    sample: Sample, source: str, cause: str | None
) -> None:
    sample.start(DAYS[0])
    bring_in(sample.journal, fill("theirs", "b-theirs", 1, 1000, at=sample.at), source=source)
    assert sample.live is not None
    sample.live.run()
    assert _cause(sample) == cause


def test_7_a_brokers_trade_counts_once_confirmed_and_only_since_the_opening(
    tmp_path: Path,
) -> None:
    made = Sample(tmp_path, open_it=False)
    bring_in(made.journal, fill("before", "b-before", 1, 1000, at=made.at))
    made.open()
    made.start(DAYS[0])
    assert _cause(made) is None
    after = fill("after", "b-after", 1, 1000, at=made.at)
    bring_in(made.journal, after, stored=False)
    assert made.live is not None
    made.live.run()
    # The owner has not confirmed it, so nobody has said yet that the broker made it.
    assert _cause(made) is None
    *_, brought = made.journal.view().outside_fills.values()
    confirm(made.journal, brought.entry.entries)
    made.live.run()
    assert _cause(made) == "broker_trade"


def test_7_a_trade_brought_in_before_the_opening_is_no_part_of_the_result(tmp_path: Path) -> None:
    made = Sample(tmp_path, open_it=False)
    bring_in(
        made.journal,
        fill("in", "b-in", 1, 1000, at=made.at),
        fill("out", "b-out", -1, 1000 - LIMIT, at=made.at),
    )
    made.open()
    made.play(DAYS[0], 1000)
    assert (made.state.unmeasured, made.state.fall, made.state.trades) == (0, 0, 0)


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
    # A halt of the strategy, and no person, kept it off here.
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
    # The halt comes first, so a sample is never ended as retired by a strategy that trades on.
    assert bool(sample.halts()) == (refused != "/halts/")
    assert bool(sample.ends()) == (refused in ("/ended.json", "/match/"))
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


@pytest.mark.parametrize("needs", [False, True], ids=["no release asked", "the owner's asked"])
def test_10_a_newer_samples_first_session_releases_the_retired_halt_once(
    sample: Sample, needs: bool
) -> None:
    firing = _retired(sample)
    # A person's clear is what ends a halt of any other cause, so this one stays.
    at = SESSIONS.session(DAYS[1]).close
    other = strategy_halt_key(ACCOUNT, CHAN, "supervisor", "unclean_shutdown", at, 1)
    sample.store.create(other, b"{}", "")
    _asks_for_a_release(sample, needs)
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
    test = ReleaseTest(find_in(sample.store.get), ACCOUNT, sample.journal.view().clears)
    assert test.released(firing) is not needs


def test_10_a_newer_samples_own_fall_is_halted_before_the_last_halt_is_cleared(
    sample: Sample,
) -> None:
    _retired(sample)
    sample.at += timedelta(hours=1)
    sample.open("chan-2", DAYS[2])
    _missed(sample, DAYS[2], 1000, 1)
    _missed(sample, DAYS[3], 1000 - LIMIT)
    live = sample.match(DAYS[4])
    sample.at = SESSIONS.session(DAYS[4]).close - timedelta(hours=6)
    sample.store.refused = "journal/"
    with pytest.raises(StoreUnavailable):
        live.run(record=True)
    assert len(sample.halts(RETIRED)) == 2 and _clears(sample) == []


@pytest.mark.parametrize("refused", ["/match/", "/ended.json"])
def test_10_a_kill_beside_the_clear_leaves_no_retired_halt_standing(
    sample: Sample, refused: str
) -> None:
    """The last session of the ended sample was missed and fell to the limit."""
    _asks_for_a_release(sample, False)
    sample.play(DAYS[0], 1000, 1)
    _missed(sample, DAYS[1], 1000 - LIMIT)
    sample.at += timedelta(hours=1)
    add(sample.journal, SampleEndedEntry(sample.opened, "declared", "the owner's"), sample.at)
    sample.open("chan-2", DAYS[2])
    live = sample.match(DAYS[2])
    sample.at = SESSIONS.session(DAYS[2]).close - timedelta(hours=6)
    sample.store.refused = refused
    with pytest.raises((Halt, StoreUnavailable)):
        live.run(record=True)
    # `ended.json` is stored before the newer sample's `clear`, and the record after it.
    assert len(_clears(sample)) == (refused == "/match/")
    sample.store.refused = None
    sample.start(DAYS[2])
    raised = {f"{CHAN}/{one}" for one in _retired_names(sample)}
    assert raised and raised == set(_clears(sample))
    assert len(raised) == (2 if refused == "/match/" else 1)


def _retired_names(sample: Sample) -> list[str]:
    keys = sample.store.list(strategy_halts_prefix(ACCOUNT, CHAN), None)
    names = [key.rsplit("/", 1)[1].removesuffix(".json") for key in keys]
    return [name for name in names if f"-{RETIRED}-" in name]


@pytest.mark.parametrize("opened", [False, True], ids=["no newer sample", "one not started"])
def test_10_a_clear_no_newer_sample_wrote_lets_no_strategy_past_its_limit_trade_on(
    sample: Sample, opened: bool
) -> None:
    """Such a `clear` comes from a tool of a release before the check."""
    firing = _retired(sample)
    _asks_for_a_release(sample, False)
    sample.at += timedelta(hours=1)
    if opened:
        sample.open("chan-2", DAYS[4])
    add(sample.journal, ClearEntry(firing, None, "an older tool's", BY), sample.at)
    pages = len(sample.raised)
    # It stands before the next session's decision, and after that session is judged.
    sample.start(DAYS[2])
    _one_retired_halt_stands(sample)
    # The sample's end was paged already, so the halt that comes back sends no page.
    assert len(sample.raised) == pages
    sample.play(DAYS[2], 1000 - LIMIT)
    _one_retired_halt_stands(sample)
    assert len(_retired_names(sample)) == 2


def test_10_a_fall_found_after_the_samples_end_holds_through_a_stray_clear_too(
    sample: Sample,
) -> None:
    """The sample's own end names another cause."""
    _asks_for_a_release(sample, False)
    sample.play(DAYS[0], 1000, 1)
    add(sample.journal, SampleEndedEntry(sample.opened, "declared", "the owner's"), sample.at)
    sample.play(DAYS[1], 1000 - LIMIT)
    (name,) = _retired_names(sample)
    sample.at += timedelta(hours=1)
    add(sample.journal, ClearEntry(f"{CHAN}/{name}", None, "an older tool's", BY), sample.at)
    sample.start(DAYS[2])
    _one_retired_halt_stands(sample)


def test_10_the_next_pass_of_the_same_run_halts_again_after_a_stray_clear(sample: Sample) -> None:
    _asks_for_a_release(sample, False)
    firing = _retired(sample)
    add(sample.journal, ClearEntry(firing, None, "an older tool's", BY), sample.at)
    sample.tick(DAYS[1])
    _one_retired_halt_stands(sample)
    sample.tick(DAYS[1])
    assert len(_retired_names(sample)) == 2


@pytest.mark.parametrize("ended", [False, True], ids=["retired", "declared before it"])
def test_10_the_stored_halt_alone_says_a_sample_retired_where_the_record_is_lost(
    sample: Sample, ended: bool
) -> None:
    """The last session cannot be measured either, so no fall raises the halt."""
    _asks_for_a_release(sample, False)
    sample.play(DAYS[0], 1000, 1)
    if ended:
        add(sample.journal, SampleEndedEntry(sample.opened, "declared", "the owner's"), sample.at)
    sample.play(DAYS[1], 1000 - LIMIT)
    (name,) = _retired_names(sample)
    sample.at += timedelta(hours=1)
    add(sample.journal, ClearEntry(f"{CHAN}/{name}", None, "an older tool's", BY), sample.at)
    _loses_its_place(sample)
    sample.start(DAYS[3])
    assert sample.state.unmeasured == 1
    _one_retired_halt_stands(sample)


def test_10_a_kill_after_the_clear_of_a_fall_already_judged_raises_no_second_halt(
    sample: Sample,
) -> None:
    _asks_for_a_release(sample, False)
    firing = _retired(sample)
    sample.at += timedelta(hours=1)
    sample.open("chan-2", DAYS[2])
    live = sample.match(DAYS[2])
    sample.at = SESSIONS.session(DAYS[2]).close - timedelta(hours=6)
    sample.store.refused = "/match/"
    with pytest.raises((Halt, StoreUnavailable)):
        live.run(record=True)
    sample.store.refused = None
    sample.start(DAYS[2])
    assert list(_clears(sample)) == [firing]
    assert [f"{CHAN}/{one}" for one in _retired_names(sample)] == [firing]


def test_10_another_halt_from_the_openings_second_retires_nothing(sample: Sample) -> None:
    opened = next(iter(sample.journal.read(after=sample.opened - 1))).built_at
    other = strategy_halt_key(ACCOUNT, CHAN, "supervisor", "unclean_shutdown", opened, 1)
    sample.store.create(other, b"{}", "")
    sample.play(DAYS[0], 1000, 1)
    assert _retired_names(sample) == []


def _one_retired_halt_stands(sample: Sample) -> None:
    test = ReleaseTest(find_in(sample.store.get), ACCOUNT, sample.journal.view().clears)
    names = _retired_names(sample)
    assert len([one for one in names if not test.released(f"{CHAN}/{one}")]) == 1


def test_10_the_new_sample_starts_from_nothing_and_can_retire_again(sample: Sample) -> None:
    _retired(sample)
    sample.at += timedelta(hours=1)
    sample.open("chan-2", DAYS[2])
    sample.play(DAYS[2], 1000, 1)
    assert sample.state.fall == 0 and sample.state.sessions == 1 and len(sample.halts()) == 1
    sample.play(DAYS[3], 1000 - LIMIT)
    assert len(sample.halts(RETIRED)) == 2 and len(sample.ends()) == 2
    # Its own halt outlives its own next start.
    sample.start(DAYS[4])
    assert len(sample.journal.view().clears) == 1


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


def test_one_dropped_list_of_the_records_pages_nothing(sample: Sample, capsys) -> None:
    """The comparison runs once a run, so a refusal it did not try again would stand."""
    sample.store.dropped = samples_prefix(ACCOUNT)
    sample.start(DAYS[0]).run()
    assert sample.store.dropped is None and sample.paged(SAMPLE_RECORDS) == []
    assert "ithildin-supervisor: S3 did not answer a read of" in capsys.readouterr().err


def test_an_opening_record_with_no_entry_pages_where_no_sample_was_ever_journaled(
    tmp_path: Path,
) -> None:
    made = Sample(tmp_path, open_it=False)
    record = SampleOpened(SAMPLE_FORMAT, ACCOUNT, NAME, made.register(NAME), made.at, BY)
    made.store.create(sample_opened_key(ACCOUNT, NAME), encode(record), "")
    made.start(DAYS[0]).run()
    (page,) = made.paged(SAMPLE_RECORDS)
    assert "no sample open" in page and NAME in page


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
    sample.play(DAYS[0], 1000, 7)
    _no_mark(sample, DAYS[1])
    sample.play(DAYS[2], 1000 - LIMIT, prior=1000)
    orders = [name for name in sample.journal.view().orders]
    assert len(sample.paged()) == 2
    for page in sample.paged():
        assert not any(name in page for name in orders)
        assert not re.search(r"(?<![\w.-])7(?![.-]?\w)", page) and "share" not in page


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
