"""The retiring check, and each way a registered sample ends.

A strategy that is losing for good has to stop on a rule set in advance.
docs/design.md's `### A strategy is judged over a sample, and runs unchanged
through it` gives the rule, and docs/architecture/06-runtime.md's `#### The
retiring check` how it runs. The outcome match runs this in the same pass, and
keeps what it found in the same record, as `core/retiring.py` says.

**What it compares.** The fall of the strategy's net result from its peak since
the sample opened, against the fall its registration names. The result comes from
`core.strategy_result`, over the fills of every order sent since the opening and
every fill brought into the strategy since, marked at each session's last
decision. So a fill at a session's close is newer than the mark it is valued at.
A session whose marks were refused is marked at its official close once a later
session's stored bars hold it, so one refused quote leaves one session unmeasured
and not each one after it.

**One pass, in order**, for the sample each strategy is judged on: the newest one
whose first session has come, ended or not. A sample opened for a later session
leaves the one before it judged until then, and a session of the earlier one that
nobody judged is judged before the newer one starts.

1. A registration that is missing, or is not the one the opening names, halts the
   strategy, once in each run while that lasts.
   A strategy its sample has retired is halted again where a `clear` released it.
2. Each session not judged yet is judged, once and in order, as the next paragraph
   says. A fall at the limit halts the strategy. Then the first of these ends an
   open sample: an entry of that session or an earlier one, the fall, and the size.
   The entry is a trade the broker made itself, or a verdict that read a limit above
   its value at the opening.
3. A retired halt of an earlier sample is cleared. The `clear` names the person
   who opened the newer one.
4. An entry of a later session ends a sample still open.
5. While the sample is still open, what holds now ends it: a declared end, a
   changed decision path, a raised limit or lowered stress move in the caps, and a
   release that changes an order of an earlier session, once a decision ran on it.
   Where nothing ends it, a page says so where no overnight replay ran on the release
   paper runs.
6. An end the journal holds gets its `ended.json` where it has none, and its page.

**When a session is judged.** Today's is judged once the read after its close has
stored a result, so that day's fills are in, and the run does not stop before. An
earlier one nobody judged is judged at the next start, before any worker is
released unless a journal entry has to wait. A session is not measured where an input
is missing: a mark, the read after the close, the registration, a cost term, or a
journal that holds a fill unmatched or in dispute. It pages, and `RETIRING_MISSES` in
a row halt the strategy.
A session at whose close the strategy held nothing and had no order working needs no
read after it.

**Every write can be made twice.** The retired halt comes first, then the
`sample_ended` entry, then `ended.json`, then the page, and last the record that
says the session was judged. A pass that stops between two of them leaves the next
to do what is missing: that halt's key comes from the opening alone, an end the
journal holds is not written again, and only the record says what has paged. So a
pass that dies between a page and its record pages once more, and one that dies
before its record can raise once more a halt that was cleared meanwhile. A journal entry waits
while an order is on its way to the broker, since an entry then would stop that order.

No halt here cancels an order, since nothing on the platform cancels for a
strategy's halt until #306, and none closes a position until #738.
"""

from __future__ import annotations

import secrets
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

from ithildinruntime.core import (
    CLOSE_STAGE,
    DATA_STAGE,
    LONGEST_SPAN,
    MOST_TRADES,
    REGISTERED_SIZE,
    REGISTRATION_LOST,
    REGISTRATIONS,
    RETIRED,
    RETIRING_MISSES,
    SAMPLE_FORMAT,
    SNAPSHOT_OUTPUT,
    UNMEASURED,
    BlobStore,
    CodecError,
    CostSchedule,
    DecisionResult,
    Fill,
    Halt,
    HardCaps,
    InstrumentId,
    Kind,
    Mode,
    Outage,
    Plan,
    Registration,
    RegistrationFiles,
    ReleaseTest,
    SampleEnded,
    SampleState,
    SessionTable,
    Snapshot,
    Storage,
    StrategyConfig,
    StrategyResult,
    account_halts_prefix,
    caps_key,
    decision_path_version,
    decode,
    encode,
    exact_total,
    firing_of,
    is_retired_firing,
    load_end,
    load_registration,
    mark,
    open_samples,
    output_key,
    parse_caps,
    plan_key,
    read_plan,
    read_retiring,
    release_differs_prefix,
    release_replays_prefix,
    release_said,
    result_key,
    retiring_text,
    run_part,
    sample_ended_key,
    session_close,
    strategy_halts_prefix,
    strategy_result,
    what_ran,
)
from ithildinruntime.journal import (
    NOT_SENT,
    REASON_LIMIT,
    SOURCE_BROKER,
    ClearEntry,
    Journal,
    NumberTaken,
    Record,
    SampleEndedEntry,
    SampleOpenedEntry,
    StrategyOffEntry,
    StrategyOnEntry,
    View,
    decided_since,
)
from ithildinruntime.journal.caps import GateCaps
from ithildinruntime.journal.initial_risk import Position, positions
from ithildinruntime.journal.stop import stop_spans

from .alarms import (
    REGISTRATION_MISSING,
    RELEASE_UNREPLAYED,
    RETIRE_MISSED,
    RETIRE_REACHED,
    RETIRE_UNMEASURED,
    SAMPLE_ENDED,
    SAMPLE_RECORDS,
    say,
)
from .hold import book_steps, who, write_halts

__all__ = ["NOTHING", "Retiring"]

# What the check's part of a match record says while no strategy ever opened a sample.
NOTHING = "nothing: no sample was ever opened on this account, so it measures and halts nothing"
# How long after its `intent` an order may still be on its way to the broker. One left there longer
# belongs to a process that died, and the next recover settles it.
_SENDING_FOR = timedelta(minutes=5)
_TRIES = 5
_CENTS = Decimal("0.0001")
_ZERO = Decimal(0)

# The causes of an end the supervisor makes, beside `RETIRED` and the word a declared end gives.
DECISION_PATH = "decision_path"
RAISED_LIMIT = "raised_limit"
LOWERED_STRESS = "lowered_stress_move"
BROKER_TRADE = "broker_trade"
RELEASE_ORDERS = "release_changed_orders"

# The limits a larger value of which raises risk, by their field in `HardCaps`. `moc_cutoff` is
# the one a smaller value raises, since it lets an order out later. The rest of the fields bound
# the stress move or say where it came from, and `share_step` is the broker's rule.
_LARGER: Mapping[str, Callable[[HardCaps], Decimal | int]] = {
    "max_gross": lambda caps: caps.max_gross,
    "max_open_orders": lambda caps: caps.max_open_orders,
    "loss_stop": lambda caps: caps.loss_stop,
    "share": lambda caps: caps.share,
}
_LARGER_EACH: Mapping[str, Callable[[HardCaps], Mapping[InstrumentId, Decimal]]] = {
    "max_order_qty": lambda caps: caps.max_order_qty,
    "max_position": lambda caps: caps.max_position,
}


@dataclass(frozen=True)
class _Counts:
    """What the journal says a sample has come to, and the fills its result is worked out from."""

    trades: int
    decided: int
    fills: tuple[Fill, ...]


class _Marks(Mapping[date, Mapping[InstrumentId, Decimal]]):
    """Each session's marks, read only for a session the result asks for, which holds a position.

    `why` keeps the reason each mark was refused at the session's own last
    decision, for the halt that names the missing mark.
    """

    def __init__(
        self,
        days: Sequence[date],
        instruments: Iterable[InstrumentId],
        snapshot: Callable[[date], Snapshot | str],
        before: Callable[[date], date],
    ) -> None:
        self._days = tuple(days)
        self._instruments = tuple(sorted(set(instruments)))
        self._snapshot = snapshot
        self._before = before
        self.why: dict[tuple[date, InstrumentId], str] = {}

    def __getitem__(self, day: date) -> Mapping[InstrumentId, Decimal]:
        if day not in self._days:
            raise KeyError(day)
        found = {}
        for instrument in self._instruments:
            price = self._decided(day, instrument)
            price = self._closed(day, instrument) if price is None else price
            if price is not None:
                found[instrument] = price
        return found

    def __iter__(self) -> Iterator[date]:
        return iter(self._days)

    def __len__(self) -> int:
        return len(self._days)

    def _decided(self, day: date, instrument: InstrumentId) -> Decimal | None:
        """The mark at the session's own last decision, as that decision's stages worked it out."""
        snapshot = self._snapshot(day)
        if isinstance(snapshot, str):
            self.why[day, instrument] = snapshot
            return None
        try:
            return mark(snapshot, instrument, self._before(day), snapshot.decision_at)
        except Outage:
            raise
        except Halt as halt:
            self.why[day, instrument] = halt.reason
            return None

    def _closed(self, day: date, instrument: InstrumentId) -> Decimal | None:
        """The session's official close, from the first later session whose stored bars hold it."""
        for later in (one for one in self._days if one > day):
            snapshot = self._snapshot(later)
            if isinstance(snapshot, str):
                continue
            try:
                price = session_close(snapshot, instrument, day)
            except Outage:
                raise
            except Halt:
                continue
            if price is not None:
                return price
        return None


class _Waits(Exception):
    """An order is on its way to the broker, so a journal entry waits for the next pass."""


class Retiring:
    """The retiring check of one deployment's account, for one run.

    `strategies` are the deployment's, and `costs` gives a strategy's cost terms,
    which `runtime` reads because the supervisor may not import the cost model.
    `folder` holds the registrations the release carries.
    """

    def __init__(
        self,
        *,
        store: BlobStore,
        storage: Storage,
        mode: Mode,
        deployment: str,
        account: str,
        run: str,
        today: date,
        sessions: SessionTable,
        now: Callable[[], datetime],
        alarm: Callable[[Kind, str, str], None],
        strategies: Iterable[StrategyConfig],
        costs: Callable[[str], CostSchedule],
        folder: Path | RegistrationFiles = REGISTRATIONS,
    ) -> None:
        self._store = store
        self._storage = storage
        self._mode = Mode(mode)
        self._deployment = deployment
        self._account = account
        self._run = run
        self._today = today
        self._sessions = sessions
        self._now = now
        self._alarm = alarm
        self._strategies = {one.name: one for one in strategies}
        self._costs = costs
        self._folder = folder
        # A writer of its own, since each `Journal` that appends draws one.
        self._journal = Journal(store, account, secrets.token_hex(16))
        self._states: dict[str, SampleState] = {}
        # The strategies whose newest record named no sample. It lasts the run, whose first judged
        # session is the one that has others behind it.
        self._lost_place: set[str] = set()
        self._owes = False
        # What this process has read once and cannot change under it, or has done.
        self._snapshots: dict[date, Snapshot | str] = {}
        self._plans: dict[date, Plan | None] = {}
        self._built: dict[int, datetime] = {}
        self._paths: dict[str, str] = {}
        self._released: set[int] = set()
        # Whether the sample opened at each entry raised a retired halt.
        self._retired: dict[int, bool] = {}
        self._recorded: set[int] = set()
        # The keys the overnight replay stored for the sample opened at each entry.
        self._replays: dict[int, tuple[str, ...]] = {}
        # The samples whose missing replay this run paged.
        self._unreplayed: set[int] = set()
        self._compared = False
        # The caps the journal's verdicts kept, with the entries that kept each.
        self._caps: GateCaps | None = None

    @property
    def owes(self) -> bool:
        """Whether today's session is still to be judged for a strategy, which the stop waits on."""
        return self._owes

    @property
    def text(self) -> str:
        """What the check found, as the match's record keeps it."""
        return retiring_text(tuple(self._states.values())) if self._states else NOTHING

    def start(self, text: str) -> None:
        """Go on from the text of the newest match record."""
        self._states = {state.strategy: state for state in read_retiring(text)}

    def run(self) -> None:
        """One pass over the sample judged for each strategy that opened one."""
        view = self._journal.view()
        if not view.samples:
            self._states, self._owes = {}, False
            self._compare(view)
            return
        # Kept where the pass waits, so the run's stop waits with it.
        self._owes = True
        try:
            view = self._pass(view)
        except _Waits:
            return
        self._compare(view)

    def _pass(self, view: View) -> View:
        samples: dict[str, list[tuple[int, SampleOpenedEntry]]] = defaultdict(list)
        for seq, opened in view.samples.items():
            samples[opened.strategy].append((seq, opened))
        self._states = {name: one for name, one in self._states.items() if name in samples}
        owes = waits = False
        for strategy, opened_since in sorted(samples.items()):
            try:
                for (seq, opened), until in self._followed_now(strategy, opened_since):
                    view, state = self._sample(view, seq, opened, until)
                    self._states[strategy] = state
            except _Waits:
                # The next strategy's halt does not wait for this one's entry.
                waits = True
                continue
            owes = owes or self._due_today(view, state, opened)
        if waits:
            raise _Waits
        self._owes = owes
        return view

    def _sending(self, view: View) -> bool:
        """Whether an order is on its way from its `intent` to its `sending`.

        An entry of this check's between the two would take the number the order
        path is about to use, and it gives up the decision then, which can leave a
        pair with one leg. So an entry waits for the next pass, seconds later. The
        retired halt of a session takes no number and is written before any entry of
        its own, and one strategy's wait holds back no other's halt. An order left
        there longer than `_SENDING_FOR` belongs to a process that died.
        """
        return any(
            order.state in NOT_SENT
            and self._now() - self._built_at(order.entries[0].seq) < _SENDING_FOR
            for order in view.live.values()
        )

    def _followed_now(
        self, strategy: str, samples: Sequence[tuple[int, SampleOpenedEntry]]
    ) -> list[tuple[tuple[int, SampleOpenedEntry], date]]:
        """The samples of a strategy this pass goes over, with the last day each is judged to.

        That is the newest whose first session has come, or the first one while
        none has. Before it comes each one from where the last record stood, to the
        day before the next one's first session, so none of its sessions is lost.
        """
        come = [n for n, (_, opened) in enumerate(samples) if opened.session <= self._today]
        newest = come[-1] if come else 0
        state = self._states.get(strategy)
        place = [n for n, (seq, _) in enumerate(samples) if state and seq == state.opened]
        start = min(place[0], newest) if place else newest
        found = []
        for n in range(start, newest + 1):
            until = self._today
            if n < newest:
                until = samples[n + 1][1].session - timedelta(days=1)
            found.append((samples[n], until))
        return found

    def _sample(
        self, view: View, seq: int, opened: SampleOpenedEntry, until: date
    ) -> tuple[View, SampleState]:
        """One pass over one sample, judged through `until`.

        It keeps each step's state as it goes, so a pass that waits before a journal
        entry pages nothing twice.
        """
        strategy = opened.strategy
        state = self._states.get(strategy)
        if state is None:
            self._lost_place.add(strategy)
        if state is None or state.opened != seq:
            state = SampleState(strategy, opened.registration, seq)
        state, registration = self._registered(view, state, opened)
        self._states[strategy] = state
        if until == self._today:
            self._keep_retired(view, state)
        cause = self._journaled_cause(view, seq, opened) if self._open(view, seq) else None
        due = self._to_judge(view, state, opened, until)
        for day in due[-1:] if strategy in self._lost_place else due:
            view, state = self._judge_one(view, state, opened, registration, day, due[-1], cause)
            self._states[strategy] = state
        view = self._release(view, seq, opened)
        if self._open(view, seq):
            found = cause and cause[1:]
            view = self._ends(
                view, seq, found or self._standing_cause(view, seq, opened, registration)
            )
        if self._open(view, seq):
            self._replay_ran(view, seq, opened)
        return self._finish(view, state)

    # The registration

    def _registered(
        self, view: View, state: SampleState, opened: SampleOpenedEntry
    ) -> tuple[SampleState, Registration | None]:
        """The registration the opening names, or a halt of the strategy where it is lost."""
        try:
            found = load_registration(self._folder, opened.registration)
            why = None
            if found.sha256 != opened.registration_sha256 or found.strategy != opened.strategy:
                why = "its file is not the one the opening names"
        except Halt as halt:
            why = halt.reason
        if why is None:
            size = found.size
            return replace(
                state,
                lost=None,
                limit=found.retiring.fall,
                counted_in=size.counted_in,
                registered=size.registered,
                most_trades=size.most_trades,
                longest_sessions=size.longest_sessions,
            ), found
        if not self._open(view, state.opened) and not self._followed(view, opened):
            # Nothing is left for the limit to judge, so nothing is halted for its loss.
            return state, None
        if state.lost != self._run:
            strategy = opened.strategy
            said = (
                f"the registration {opened.registration}, whose sample of {strategy} opened at "
                f"entry {state.opened}, is lost: {why}"
            )
            self._halt(view, strategy, REGISTRATION_LOST, said, _midnight(self._today))
            self._page(
                REGISTRATION_MISSING,
                strategy,
                f"{said}. A halt holds {strategy}, so it sends no new order, and nothing was "
                "cancelled. Roll forward to a release whose registrations folder holds the file "
                f"the opening names. {who(self._mode)}, with `ithildin halt clear` once it does",
            )
            state = replace(state, lost=self._run)
        return state, None

    # What ends an open sample outside its own count

    def _ends(self, view: View, seq: int, found: tuple[str, str] | None) -> View:
        return view if found is None else self._end(view, seq, *found)

    def _journaled_cause(
        self, view: View, seq: int, opened: SampleOpenedEntry
    ) -> tuple[date, str, str] | None:
        """The first entry since the opening that ended the sample, by its session and cause.

        It ends the sample before what that session or a later one came to, and
        after what an earlier one did. An entry's session is the last one that had
        opened when it was made, so one made after a close counts in that session.
        """
        if self._caps is None:
            self._caps = GateCaps(self._journal, min(view.samples))
        found = list(self._broker_traded(view, seq, opened))
        for at, caps in self._caps.since(seq, view.through.seq):
            if (end := self._limit_raised(seq, opened, caps)) is not None:
                found.append((at, *end))
        if not found:
            return None
        at, end, reason = min(found)
        return self._sessions.opened_by(self._built_at(at)).day, end, reason

    def _standing_cause(
        self, view: View, seq: int, opened: SampleOpenedEntry, registration: Registration | None
    ) -> tuple[str, str] | None:
        """What this release and the account's caps say now, after each session was judged."""
        caps = self._caps_now()
        return (
            self._declared(registration)
            or self._path_changed(opened)
            or (None if caps is None else self._limit_raised(seq, opened, caps))
            or self._orders_changed(view, seq, opened)
        )

    def _caps_now(self) -> HardCaps | None:
        """The account's caps, or `None` where the blob is missing or cannot be read.

        Such a blob ends nothing, since the gate refuses every order on it.
        """
        data = self._storage.find_blob(caps_key(self._account))
        try:
            return None if data is None else parse_caps(data, self._account)
        except Halt:
            return None

    def _declared(self, registration: Registration | None) -> tuple[str, str] | None:
        end = None if registration is None else load_end(self._folder, registration)
        return None if end is None else (end.cause, f"declared beside its file: {end.reason}")

    def _path_changed(self, opened: SampleOpenedEntry) -> tuple[str, str] | None:
        strategy = opened.strategy
        config = self._strategies.get(strategy)
        if config is None:
            return DECISION_PATH, f"this release runs no {strategy}"
        if strategy not in self._paths:
            self._paths[strategy] = decision_path_version(config)
        if self._paths[strategy] == opened.decision_path:
            return None
        return DECISION_PATH, (
            f"this release's version of {strategy}'s decision path is not the one it opened on"
        )

    def _limit_raised(
        self, seq: int, opened: SampleOpenedEntry, caps: HardCaps
    ) -> tuple[str, str] | None:
        """A limit of `caps` above its value at the opening."""
        try:
            then = decode(opened.caps, HardCaps)
        except CodecError as error:
            raise Halt(f"the caps entry {seq} keeps are none this release reads: {error}") from None
        config = self._strategies.get(opened.strategy)
        traded = config.instruments if config is not None else ()
        if raised := _raised(then, caps, traded):
            return RAISED_LIMIT, f"{', '.join(raised)} went past its value at the opening"
        if caps.stress_move < then.stress_move:
            return LOWERED_STRESS, "the stress move fell below its value at the opening"
        return None

    def _orders_changed(
        self, view: View, seq: int, opened: SampleOpenedEntry
    ) -> tuple[str, str] | None:
        """A release whose replay changes an order of the sample, and that ran a decision of it.

        `monitoring/release_replay.py` stores one record for each such release overnight, whose
        key names the release, so a record of another format still ends the sample. A release
        paper was rolled back from before any decision ran on it traded nothing, so the sample
        goes on.
        """
        home = run_part(self._mode, opened.session, opened.session)
        folder = release_differs_prefix(self._deployment, home, opened.registration)
        differing = {
            key.removeprefix(folder).removesuffix(".json")
            for key in self._replayed(seq, opened)
            if key.startswith(folder)
        }
        if not differing:
            return None
        for day in sorted(decided_since(view, seq, opened.strategy, self._sessions)):
            try:
                release = self._ran_on(day)
            except Outage:
                # Its alarm has gone, and a later day can still name a release that differs.
                continue
            if release in differing:
                return RELEASE_ORDERS, (
                    f"the release {release_said(release)} ran a decision of {opened.strategy} on "
                    f"{day.isoformat()}, and its replay changes an order of an earlier session, "
                    f"as {folder}{release}.json says"
                )
        return None

    def _ran_on(self, day: date) -> str | None:
        """What the run of `day` ran, by `core.what_ran`, or `None` where no plan of it reads.

        A store that does not answer raises, so a caller can tell it from a lost plan.

        The overnight replay fails on such a plan each night and stores nothing, so `_replay_ran`
        pages it in the session and the sample gets no verdict. A halt here would stop every
        strategy's match besides.
        """
        try:
            plan = self._plan(day)
        except Outage:
            raise
        except Halt:
            return None
        return None if plan is None else what_ran(plan.release, plan.bundle)

    def _replayed(self, seq: int, opened: SampleOpenedEntry) -> tuple[str, ...]:
        """Each key the overnight replay stored for the sample, read once a run.

        The job writes only while no run is up, so one listing lasts this run.
        """
        if seq not in self._replays:
            home = run_part(self._mode, opened.session, opened.session)
            folder = release_replays_prefix(self._deployment, home, opened.registration)
            self._replays[seq] = tuple(self._store.list(folder, None))
        return self._replays[seq]

    def _replay_ran(self, view: View, seq: int, opened: SampleOpenedEntry) -> None:
        """Page once a run where paper's release owes the sample a replay and stored nothing of one.

        A timer that is off, or that no apply brought to this VM, fails nothing, so only the
        absence of its records shows it. It stops nothing, since the sample's verdict waits for
        the replay by itself.
        """
        if self._mode is not Mode.PAPER or seq in self._unreplayed:
            return
        try:
            release = self._ran_on(self._today)
            if release is None or any(
                release in key.removesuffix(".json").split("/")
                for key in self._replayed(seq, opened)
            ):
                return
            # The newest first, so a sample whose last session ran on another release costs one.
            days = sorted(decided_since(view, seq, opened.strategy, self._sessions), reverse=True)
            ran = ((day, self._ran_on(day)) for day in days)
            owed = next(((day, one) for day, one in ran if one != release), None)
        except Outage:
            return
        if owed is None:
            return
        self._unreplayed.add(seq)
        day, other = owed
        on = (
            "a release no plan can name, since its own is lost or unreadable"
            if other is None
            else release_said(other)
        )
        self._page(
            RELEASE_UNREPLAYED,
            opened.strategy,
            f"no overnight replay under {release_said(release)} is stored for the sample "
            f"{opened.registration}, "
            f"whose session of {day.isoformat()} ran on "
            f"{on}. Where "
            "paper's pin moved to it after 07:45 New York this morning, tonight's replay is the "
            "first. Otherwise the job may not have run",
        )

    def _broker_traded(
        self, view: View, seq: int, opened: SampleOpenedEntry
    ) -> Iterator[tuple[int, str, str]]:
        """Each entry since the opening that brought in the broker's own trade of the strategy."""
        for number, one in view.outside_fills.items():
            entry = one.entry
            if view.releases.get(number, "") is not None:
                # The owner has not confirmed it, so it is no trade yet and holds the account.
                continue
            if number > seq and entry.strategy == opened.strategy and entry.source == SOURCE_BROKER:
                said = f"the broker traded {opened.strategy} itself, which entry {number} brought"
                yield number, BROKER_TRADE, f"{said} in, so the sample has no verdict"

    # A session's judging

    def _due(self, state: SampleState, opened: SampleOpenedEntry, until: date) -> list[date]:
        """The sessions from the opening's to `until` that this check has not judged, in order."""
        days = self._span(opened, until)
        return [day for day in days if state.judged is None or day > state.judged]

    def _span(self, opened: SampleOpenedEntry, last: date) -> list[date]:
        """Each session from the opening's to `last`, which may be a day with none."""
        return sorted(day for day in self._sessions.sessions if opened.session <= day <= last)

    def _followed(self, view: View, opened: SampleOpenedEntry) -> bool:
        """Whether the strategy trades here, holds shares or has an order out, so it is judged."""
        strategy = opened.strategy
        if strategy in self._strategies:
            return True
        try:
            return self._exposed(view, strategy)
        except Outage:
            raise
        except Halt:
            # A book that cannot be read may hold the strategy's shares.
            return True

    def _due_today(self, view: View, state: SampleState, opened: SampleOpenedEntry) -> bool:
        return self._followed(view, opened) and self._today in self._due(state, opened, self._today)

    def _to_judge(
        self, view: View, state: SampleState, opened: SampleOpenedEntry, until: date
    ) -> list[date]:
        """Each session due up to `until`, in order, which are judged one at a time.

        Where the last record names no sample of the strategy's, its place was lost,
        such as by a rollback. Its last session alone is judged then, since how many
        went unjudged is unknown.
        """
        due = self._due(state, opened, until) if self._followed(view, opened) else []
        if due and due[-1] == self._today and not self._close_answered():
            due = due[:-1]
        return due

    def _judge_one(
        self,
        view: View,
        state: SampleState,
        opened: SampleOpenedEntry,
        registration: Registration | None,
        last: date,
        known: date,
        cause: tuple[date, str, str] | None,
    ) -> tuple[View, SampleState]:
        """Judge the session `last`, where stored bars through `known` may hold a missing mark.

        `cause` is what the journal shows ended the sample, with its session. A
        retired halt goes first, since it waits for no order and an entry may.
        """
        strategy = opened.strategy
        days = self._span(opened, last)
        # What `positions` reads may be newer than this view, never older.
        view = self._journal.view()
        counts = self._count(view, state.opened, strategy, days)
        found, retired = counts if isinstance(counts, str) else None, False
        state = replace(state, judged=last, sessions=len(days))
        if not isinstance(counts, str):
            state = replace(state, trades=counts.trades, decided=counts.decided)
            try:
                result = self._measure(
                    view, opened, registration, counts.fills, days, self._span(opened, known)
                )
            except Outage:
                raise
            except Halt as halt:
                found = halt.reason
        if found is None:
            state = replace(
                state,
                measured=last,
                unmeasured=0,
                why="",
                fall=_kept(result.days[-1].fall),
                booked={str(kind): _kept(cash) for kind, cash in result.booked.items()},
            )
            assert registration is not None
            limit = registration.retiring.fall
            retired = any(day.fall >= limit for day in result.days)
        else:
            state = replace(state, unmeasured=state.unmeasured + 1, why=found)
        if retired:
            self._halt_retired(view, state, _fell(state))
        if cause is not None and cause[0] <= last:
            view = self._end(view, state.opened, *cause[1:])
        if retired:
            view, state = self._retire(view, state, opened)
        if registration is not None and self._open(view, state.opened):
            if (end := _size_reached(registration, state)) is not None:
                view = self._end(view, state.opened, *end)
        # A lost registration has halted and paged already. Of several sessions missed in one
        # pass, each up to the number in a row pages and the last one does, and no other.
        if found is not None and registration is not None:
            if state.unmeasured <= RETIRING_MISSES or last == known:
                self._unmeasured(view, state, strategy)
        return view, state

    def _count(self, view: View, seq: int, strategy: str, days: Sequence[date]) -> _Counts | str:
        """The positions, sessions and fills since entry `seq`, or why none can be told.

        `ithildin sample open` opens a sample only once the session before its first has
        closed, so none of these comes before that first session.
        """
        try:
            _ = view.book
            found = [
                one
                for one in positions(self._journal)
                if one.strategy == strategy and one.opened > seq
            ]
        except Outage:
            raise
        except Halt as halt:
            return halt.reason
        sent = {one.client_order_id for position in found for one in position.counted}
        ids = {
            order.broker_order_id: name
            for name, order in view.orders.items()
            if name in sent and order.broker_order_id is not None
        }
        by_order = [fill for fill in view.order_fills if fill.broker_order_id in ids]
        brought = {
            number: one.fills
            for number, one in view.outside_fills.items()
            if number > seq and one.entry.strategy == strategy
        }
        filled = {ids[fill.broker_order_id] for fill in by_order}
        # One closed after the last of `days` belongs to a session still to be judged.
        trades = sum(
            _closed_trade(one, filled, brought)
            for one in found
            if one.closed is not None
            and self._sessions.opened_by(self._built_at(one.closed)).day <= days[-1]
        )
        fills = (*by_order, *(fill for fills in brought.values() for fill in fills))
        return _Counts(trades, self._decided(view, seq, strategy, days), fills)

    def _decided(self, view: View, seq: int, strategy: str, days: Sequence[date]) -> int:
        """How many sessions held a decision of the strategy's, one a halt stopped left out.

        A halt of the strategy's own shows in the entry's `off`. One of the account,
        and the loss stop, do not, since execution reads those only as it asks for
        an order, so `_pauses` reads them.
        A session a person's switch-off or kill switch covers counts, since those
        decisions are scored by a replay and stay in the sample.
        """
        paused = self._pauses(view)
        switches = [
            (number, entry)
            for number, entry in view.persons.items()
            if isinstance(entry, StrategyOffEntry | StrategyOnEntry) and entry.strategy == strategy
        ]
        found = set()
        for number, entry in view.decisions.items():
            if number <= seq or all(one.strategy != strategy for one in entry.targets):
                continue
            before = [one for at, one in switches if at < number]
            by_person = bool(before) and isinstance(before[-1], StrategyOffEntry)
            if paused(number, entry.decision_at):
                continue
            if strategy not in entry.off or by_person:
                found.add(self._sessions.opened_by(entry.decision_at).day)
        return len(found & set(days))

    def _pauses(self, view: View) -> Callable[[int, datetime], bool]:
        """Whether the account's loss stop or a halt of the account stood at a decision.

        It is asked by the decision's entry and time. A halt stood from the time its
        id carries, up to the first `clear` that releases it by the release test
        every reader asks. The stop stood from its firing's entry to its clear's.
        """
        spans = stop_spans(self._journal, view.stop)
        halts = []
        for key in self._store.list(account_halts_prefix(self._account), None):
            firing = firing_of(key, self._account)
            if firing is not None:
                halts.append((_raised_at(firing), self._released_at(view, firing)))

        def paused(number: int, decided_at: datetime) -> bool:
            return any(at < number and (end is None or number < end) for at, end in spans) or any(
                at < decided_at and (end is None or number < end) for at, end in halts
            )

        return paused

    def _released_at(self, view: View, firing: str) -> int | None:
        """The number of the first `clear` that releases `firing`, or `None` where none does."""
        named: tuple[str | None, ...] = ()
        for number, entry in view.persons.items():
            if isinstance(entry, ClearEntry) and entry.firing == firing:
                named += (entry.release,)
                test = ReleaseTest(self._storage.find_blob, self._account, {firing: named})
                if test.released(firing):
                    return number
        return None

    def _measure(
        self,
        view: View,
        opened: SampleOpenedEntry,
        registration: Registration | None,
        fills: Sequence[Fill],
        days: Sequence[date],
        known: Sequence[date],
    ) -> StrategyResult:
        """The strategy's result over `days`, or a halt naming the input that is missing.

        `known` goes on past `days` to each later session due, whose stored bars may
        hold the official close of a session whose own mark was refused.
        """
        strategy, first, last = opened.strategy, days[0], days[-1]
        if registration is None:
            raise Halt(f"the registration {opened.registration} is lost")
        # A fill after `last`, on a session still to be judged, is held out of both sides.
        inside = [fill for fill in fills if self._sessions.opened_by(fill.at).day <= last]
        later: dict[InstrumentId, list[Decimal]] = defaultdict(list)
        for fill in fills:
            if self._sessions.opened_by(fill.at).day > last:
                later[fill.instrument].append(-fill.qty)
        shares = view.book.positions_by_strategy.get(strategy, {})
        held = {
            one: exact_total(f"the shares of {one}", (shares.get(one, _ZERO), *later.get(one, ())))
            for one in {*shares, *later}
        }
        if any(held.values()) or self._working(view, strategy, last):
            self._read_after(last)
        marks = _Marks(
            known,
            (fill.instrument for fill in inside),
            self._snapshot,
            lambda day: self._sessions.before(day).day,
        )
        try:
            return strategy_result(
                inside,
                marks,
                self._costs(strategy),
                first,
                last,
                held=held,
                records=[one for one in view.records.values() if first <= one.at.date() <= last],
            )
        except Outage:
            raise
        except Halt as halt:
            why = [
                said
                for (day, instrument), said in marks.why.items()
                if instrument in halt.reason and day.isoformat() in halt.reason
            ]
            raise Halt("; ".join([halt.reason, *why])) from None

    def _exposed(self, view: View, strategy: str) -> bool:
        """Whether the strategy holds a share or has an order that has left."""
        shares = view.book.positions_by_strategy.get(strategy, {})
        return any(shares.values()) or self._working(view, strategy)

    def _working(self, view: View, strategy: str, last: date = date.max) -> bool:
        """Whether an order of the strategy's has left and not ended, of those up to `last`."""
        return any(
            order.intent.strategy == strategy
            and order.state not in NOT_SENT
            and self._sessions.opened_by(self._built_at(order.entries[0].seq)).day <= last
            for order in view.live.values()
        )

    def _unmeasured(self, view: View, state: SampleState, strategy: str) -> None:
        """Page a session with no result, and halt the strategy at the written number in a row."""
        assert state.judged is not None
        said = f"{state.judged.isoformat()}'s retiring check of {strategy} could not measure it"
        if state.unmeasured < RETIRING_MISSES:
            self._page(
                RETIRE_MISSED,
                strategy,
                f"{said}: {state.why}. This session alone halts nothing. {RETIRING_MISSES} in a "
                f"row halt {strategy}, and this is {state.unmeasured}",
            )
            return
        reason = f"{said}, for {state.unmeasured} sessions in a row: {state.why}"
        # The key comes from where the row of missed sessions starts, so one row holds one halt,
        # and a new one only after a clear.
        start = state.measured or self._span(view.samples[state.opened], state.judged)[0]
        self._halt(view, strategy, UNMEASURED, reason, self._sessions.session(start).close)
        self._page(
            RETIRE_UNMEASURED,
            strategy,
            f"{reason}. A halt holds {strategy}, so it sends no new order. {self._book(strategy)}. "
            f"{who(self._mode)}, with `ithildin halt clear` once that input is back",
        )

    def _halt_retired(self, view: View, state: SampleState, reason: str) -> None:
        """Halt the strategy as retired, unless a halt this sample raised still holds it.

        The key comes from the opening's own time, so each pass finds the one halt
        it raised. Once a `clear` released that one, this raises another.
        """
        self._halt(view, state.strategy, RETIRED, reason, self._built_at(state.opened))
        self._retired[state.opened] = True

    def _keep_retired(self, view: View, state: SampleState) -> None:
        """Hold a retired strategy on every pass until a newer sample's first session comes.

        `ithildin halt clear` refuses its halt, and a tool of a release before this
        check does not. Without this the strategy would send orders until the next
        session is measured. The stored halts say which sample retired, since a
        halt is stored first and never removed, and one read of them lasts the run.
        """
        seq = state.opened
        if seq not in self._retired:
            keys = self._store.list(strategy_halts_prefix(self._account, state.strategy), None)
            firings = (firing_of(key, self._account) for key in keys)
            self._retired[seq] = any(
                firing is not None and is_retired_firing(firing) and self._raised_by(firing, seq)
                for firing in firings
            )
        if self._retired[seq]:
            reason = (
                f"the sample of the registration {state.registration} retired {state.strategy}, "
                "and no sample of a newer registration has started"
            )
            self._halt_retired(view, state, reason)

    def _retire(
        self, view: View, state: SampleState, opened: SampleOpenedEntry
    ) -> tuple[View, SampleState]:
        """End a halted strategy's sample while it is open, or page once where it had ended."""
        strategy, seq = opened.strategy, state.opened
        if self._open(view, seq):
            return self._end(view, seq, RETIRED, _fell(state)), state
        if state.retired or self._ended(view, seq)[1].cause == RETIRED:
            return view, state
        self._page(
            RETIRE_REACHED, strategy, self._retired_words(view, seq, opened, "had ended before")
        )
        return view, replace(state, retired=True)

    # The end, and what follows it

    def _open(self, view: View, seq: int) -> bool:
        return all(end.opened != seq for end in view.sample_ends.values())

    def _ended(self, view: View, seq: int) -> tuple[int, SampleEndedEntry]:
        """The first end of the sample opened at entry `seq`, which the caller knows has one."""
        return next((n, end) for n, end in view.sample_ends.items() if end.opened == seq)

    def _end(self, view: View, seq: int, cause: str, reason: str) -> View:
        entry = SampleEndedEntry(seq, cause, reason[:REASON_LIMIT])
        return self._journaled(view, entry, lambda view: not self._open(view, seq))

    def _finish(self, view: View, state: SampleState) -> tuple[View, SampleState]:
        """Store `ended.json` for each end the journal holds, then page the newest sample's once."""
        for seq, opened in view.samples.items():
            if seq in self._recorded or self._open(view, seq):
                continue
            number, _ = self._ended(view, seq)
            record = SampleEnded(
                format=SAMPLE_FORMAT,
                account=self._account,
                registration=opened.registration,
                registration_sha256=opened.registration_sha256,
                opened=seq,
                entry=number,
                at=self._now(),
            )
            key = sample_ended_key(self._account, opened.registration)
            if not self._storage.exists(key):
                self._storage.keep(key, encode(record))
            self._recorded.add(seq)
        seq = state.opened
        if self._open(view, seq):
            return view, state
        number, end = self._ended(view, seq)
        if state.paged == number:
            return view, state
        opened = view.samples[seq]
        if end.cause == RETIRED:
            words = self._retired_words(view, seq, opened, "ended with it")
            self._page(RETIRE_REACHED, opened.strategy, words)
            return view, replace(state, paged=number, retired=True)
        self._page(
            SAMPLE_ENDED,
            opened.strategy,
            f"the sample {opened.registration} of {opened.strategy} ended, with the cause "
            f"{end.cause}: {end.reason}. This end halts nothing. The strategy's numbers from here "
            "are exploratory, and the retiring check stays on. Where no end file sits beside the "
            "registration's, a pull request adds one",
        )
        return view, replace(state, paged=number)

    def _retired_words(self, view: View, seq: int, opened: SampleOpenedEntry, ended: str) -> str:
        strategy = opened.strategy
        reached = (
            f"{strategy} reached the retiring result the registration {opened.registration} "
            f"names, and its sample {ended}"
        )
        for number, one in view.samples.items():
            if number > seq and one.strategy == strategy and one.session <= self._today:
                return (
                    f"{reached}. The sample of the newer registration {one.registration} has "
                    "started, so the supervisor clears this halt and the strategy trades on, "
                    "unless the account's caps ask for the owner's release"
                )
        return (
            f"{reached}. A halt holds {strategy}, so it sends no new order but those of a close "
            f"after a broker's own trade, and it keeps its position. {self._book(strategy)}. "
            "`ithildin halt clear` refuses this halt, and only the first session of a newer "
            "registration's sample ends it"
        )

    # A newer sample's release of an earlier one's retired halt

    def _release(self, view: View, seq: int, opened: SampleOpenedEntry) -> View:
        """Clear each retired halt an earlier sample left, once this one's first session has come.

        On an account whose caps ask for the owner's release blob, the `clear` alone
        releases nothing, and `ithildin halt clear` takes the firing from then on.
        """
        strategy = opened.strategy
        earlier = any(n < seq and one.strategy == strategy for n, one in view.samples.items())
        if seq in self._released or not earlier or self._today < opened.session:
            return view
        test = ReleaseTest(self._storage.find_blob, self._account, view.clears)
        for key in self._store.list(strategy_halts_prefix(self._account, strategy), None):
            firing = firing_of(key, self._account)
            if firing is None or not is_retired_firing(firing) or self._raised_by(firing, seq):
                continue
            if firing in view.clears or test.released(firing):
                continue
            reason = (
                f"the sample of the newer registration {opened.registration} opened at entry {seq}"
            )
            clear = ClearEntry(firing, None, reason, opened.by)
            view = self._journaled(view, clear, lambda view, firing=firing: firing in view.clears)
        self._released.add(seq)
        return view

    def _raised_by(self, firing: str, seq: int) -> bool:
        """Whether a retired halt was raised in the sample opened at entry `seq`, by its key."""
        return f"-{self._built_at(seq):%Y%m%dT%H%M%SZ}-" in firing

    def _built_at(self, seq: int) -> datetime:
        """When the entry `seq` was built, which the view does not keep."""
        if seq not in self._built:
            entry = next(iter(self._journal.read(after=seq - 1)))
            self._built[seq] = entry.built_at
        return self._built[seq]

    # The two records beside the journal

    def _compare(self, view: View) -> None:
        """Page once a run where the stored records and the journal name other open samples.

        The promotion job reads the records alone, so a lost `opened.json` would let
        a release through that owes the sample a replay, with nobody told.
        """
        if self._compared:
            return
        self._compared = True
        seq = view.open_sample
        journal = set() if seq is None else {view.samples[seq].registration}
        # It runs once a run, so one refusal must not decide it.
        found = open_samples(self._storage.patient(tell=say), self._account)
        if {one.registration for one in found} == journal and not any(o.unread for o in found):
            return
        stored = "; ".join(f"{one.registration or 'a folder'}: {one.why}" for one in found)
        self._alarm(
            SAMPLE_RECORDS,
            f"{self._deployment}: the journal shows {', '.join(journal) or 'no sample'} open, and "
            f"the records under the account's samples show {stored or 'none'}. The promotion job "
            "reads the records alone, so a release may owe the sample more or less than it says",
            "",
        )

    # What a run left behind

    def _plan(self, day: date) -> Plan | None:
        """The plan of the run of `day`, or `None` where it stored none."""
        if self._plans.get(day) is None:
            run = run_part(self._mode, day, day)
            data = self._storage.find_blob(plan_key(self._deployment, run))
            try:
                self._plans[day] = None if data is None else read_plan(data)
            except CodecError as error:
                raise Halt(f"the plan of {run} is none this release reads: {error}") from None
        return self._plans[day]

    def _close_answered(self) -> bool:
        """Whether today's read after the close has stored its result, halted or not."""
        plan = self._plan(self._today)
        if plan is None:
            return False
        if not plan.decisions:
            # No read will come, so the session is judged at its close.
            return self._now() >= self._sessions.session(self._today).close
        return self._read_result(self._today, plan.decisions[-1].at, CLOSE_STAGE) is not None

    def _read_after(self, day: date) -> None:
        """Halt unless the read after the close of `day` stored a result with no halt in it."""
        plan = self._plan(day)
        if plan is None or not plan.decisions:
            raise Halt(
                f"{day.isoformat()} stored no plan with a decision, so nothing read its fills"
            )
        result = self._read_result(day, plan.decisions[-1].at, CLOSE_STAGE)
        if result is None:
            raise Halt(f"the read after the close of {day.isoformat()} stored no result")
        if result.halt is not None:
            raise Halt(
                f"the read after the close of {day.isoformat()} halted: {result.halt.reason}"
            )

    def _read_result(self, day: date, at: datetime, stage: str) -> DecisionResult | None:
        run = run_part(self._mode, day, day)
        return self._storage.read_result(result_key(self._deployment, run, at, stage), at)

    def _snapshot(self, day: date) -> Snapshot | str:
        """The snapshot of the session's last decision, or why there is none to read."""
        if day not in self._snapshots:
            try:
                self._snapshots[day] = self._read_snapshot(day)
            except Outage:
                raise
            except Halt as halt:
                self._snapshots[day] = halt.reason
        return self._snapshots[day]

    def _read_snapshot(self, day: date) -> Snapshot | str:
        said = day.isoformat()
        plan = self._plan(day)
        if plan is None or not plan.decisions:
            return f"{said} stored no plan with a decision"
        at = plan.decisions[-1].at
        result = self._read_result(day, at, DATA_STAGE)
        if result is None:
            return f"{said}'s last decision stored no data result"
        run = run_part(self._mode, day, day)
        want = output_key(self._deployment, run, at, DATA_STAGE, SNAPSHOT_OUTPUT)
        listed = [ref for ref in result.outputs if ref.key == want]
        if len(listed) != 1:
            return f"{said}'s last decision stored no snapshot"
        key = result_key(self._deployment, run, at, DATA_STAGE)
        file = self._storage.read_output(key, result, listed[0], at, Snapshot, of_a_halt=True)
        if len(file.entries) != 1:
            return f"{said}'s last decision stored {len(file.entries)} snapshots, not one"
        return file.entries[0]

    # Writing

    def _journaled(self, view: View, record: Record, done: Callable[[View], bool]) -> View:
        """`record` in the journal once, viewing again where another writer took its number."""
        for _ in range(_TRIES):
            if done(view):
                return view
            if self._sending(view):
                raise _Waits
            try:
                return self._journal.record(view, record, self._now())[1]
            except NumberTaken:
                view = self._journal.view()
        raise Halt(f"the retiring check lost its journal entry's number {_TRIES} times")

    def _halt(self, view: View, strategy: str, cause: str, reason: str, at: datetime) -> None:
        write_halts(
            self._storage,
            self._account,
            [strategy],
            self._run,
            reason,
            at,
            self._now(),
            journal_clears=view.clears,
            cause=cause,
        )

    def _page(self, kind: Kind, strategy: str, words: str) -> None:
        # Scoped by strategy, so a pager holds no strategy's page as a repeat of another's.
        self._alarm(kind, f"{self._deployment}: {words}", strategy)

    def _book(self, strategy: str) -> str:
        return book_steps(self._mode, strategy, self._today, self._sessions, self._now())


def _closed_trade(
    position: Position, filled: set[str], brought: Mapping[int, tuple[Fill, ...]]
) -> bool:
    """Whether a position has closed and had a fill, so the sample counts it."""
    if position.closed is None:
        return False
    ours = any(one.client_order_id in filled for one in position.counted)
    return ours or any(position.opened <= seq <= position.closed for seq in brought)


def _raised_at(firing: str) -> datetime:
    """The UTC second a halt's id carries."""
    return datetime.strptime(firing.split("-")[-2], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


def _fell(state: SampleState) -> str:
    return (
        f"{state.strategy}'s net result fell from its peak by the limit of {state.limit} that the "
        f"registration {state.registration} names, or by more"
    )


def _size_reached(registration: Registration, state: SampleState) -> tuple[str, str] | None:
    """The bound of the registered size the sample has come to first, or `None` below each."""
    size = registration.size
    counted = state.trades if size.counted_in == "trades" else state.decided
    if counted is not None and counted >= size.registered:
        return REGISTERED_SIZE, f"it holds the {size.registered} {size.counted_in} it registered"
    if state.trades is not None and state.trades >= size.most_trades:
        return MOST_TRADES, f"it holds {size.most_trades} trades, its upper bound"
    if state.sessions >= size.longest_sessions:
        return LONGEST_SPAN, f"it has run {size.longest_sessions} sessions, its longest span"
    return None


def _raised(then: HardCaps, now: HardCaps, traded: Iterable[InstrumentId]) -> list[str]:
    """Each limit of the strategy's in `now` that lets it risk more than `then` did, by name."""
    raised = [name for name, value in _LARGER.items() if value(now) > value(then)]
    for name, each in _LARGER_EACH.items():
        before, after = each(then), each(now)
        raised += [f"{name} of {i}" for i in traded if after.get(i, _ZERO) > before.get(i, _ZERO)]
    if now.moc_cutoff < then.moc_cutoff:
        raised.append("moc_cutoff")
    return raised


def _kept(amount: Decimal) -> Decimal:
    """An amount at the places a record keeps, rounded toward zero, so it never reads as past a
    limit it is below."""
    return amount.quantize(_CENTS, ROUND_DOWN)


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time(0), UTC)
