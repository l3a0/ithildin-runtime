"""The comparison of each shadow session's orders with a replay of the same day.

07-deployment.md's rule that a digest is held from paper while a decision's
orders on it differ from what a replay of the same day emits needs a result
each session, which paper's promotion job reads. Monitoring's stage
pings the dead-man check at each decision, and a replay that runs a session's
stages again must not hold that ping back, so the comparison is a stage of its
own, `monitoring/replay`, in a row that reads the send stage. Its handler works
in this order.

1. A decision that is not its session's last in the plan stores an empty
   result, as the daily report does, so the supervisor's stop waits for the
   comparison as it waits for the report.
2. At the session's last decision it compares every decision of that session,
   from the results the run stored and the account's journal, read once.
   - A decision where the send stage halted and an input of it stored a halt
     is a match. The send stage plans only once it has read every input, and
     reading a halted one halts it, so neither the run nor a replay of it holds
     an order, and that input's halt explains the decision.
   - Every other decision is replayed. `runtime/replay.py` runs its stages
     again on its recorded inputs, in a folder of its own, from shadow's
     journal as it stood at the decision, and hands the comparison what the
     replay left. The comparison then reads each side's planned orders on
     `OrderIntent`'s six fields, each order's verdict, passed or refused, and
     each replayed stage's halt. A decision with no difference is `matched`.
     A difference a record of shadow's explains is `explained`, and one
     nothing explains `differs`.
   - A decision where shadow's send stage stopped before the broker answered
     it is replayed and compared too. Three things mark it: shadow's send
     stage stored a halt and no input of it did, shadow holds no answer from
     the broker to its send stage at the decision, and every broker call the
     replay could not answer is its send stage's. A takeover of a gone
     runner's claim, a clock fault, a breaker's refusal and a sync whose
     broker read failed each stop it there. The replay's own send halt, on
     the call shadow never made, is set aside, and shadow's send halt is a
     difference on shadow's side, which only a record that stops shadow can
     explain.
   - A decision is not compared where the replay cannot run it: any other
     broker call with no stored answer, a caps blob rewritten since, a release
     blob that cannot be read, a folder past its size or at fault, or a stage
     the send stage reads that the replay has no handler for. So is one whose
     result or journal cannot be read. A decision not compared never reads as
     a match.
3. It writes the result, created once, so a redelivered event or a second
   attempt finds the first one's and writes nothing new.
4. It pages, once per session, each decision not compared, each that differs,
   a comparison slower than its bound, a replay that reached the comparison
   with its folder past `load.NEAR` of its limit, and its own halt, since
   monitoring's stage never reads this row's result.

A difference is explained, under the owner's ruling of 2026-12-02 on #372, by
a record of shadow's that stands at the decision and can cause that
difference. Standing means journaled no later than the earlier of the plan's
next decision and the decision's session close, and not cleared by then. Each
run of the comparison reads the journal once, right after the session's last
decision's send result is stored, so for that decision a record journaled or
cleared after the read and before the close goes unseen. Every difference the
decision shows needs one, or the decision `differs`, and each order and each
verdict that differs is a difference of its own. A difference has a side. A
side stopped where one of its stages halted alone, it planned fewer orders, or
its gate refused or never judged an order the other side's gate passed.
Otherwise both went on and planned differently, or a stage halted on both
sides for different reasons. Two halts agree where their words do once the
times they read, a quote's age and whether their alarm went out are set aside,
since shadow reads the wall clock and sends alarms, and the replay does
neither. Any other pair differs, so a form of words this misses pages rather
than reading as a match. A record of the journal reaches recover, risk,
portfolio and the send stage alone, since a model stage reads data alone.
"From the decision on" means after the last entry the replay's journal copy
holds, which the journal's order decides rather than the time an entry
carries. These explain one.

1. A halt shadow's send stage stored where the replay's send stage halted too
   explains a verdict one side never gave, where the replay did not stop.
   The send stage journals its plan before either halt and asks the gate
   after, so the halt can leave an order unjudged and changes nothing else.
2. A `hold` no clear names, a kill switch pull `journal.standing_pulls` holds
   standing, a loss stop fired and not cleared, or a strategy switched off from
   the decision on, explains a difference where shadow stopped. The loss stop
   explains none in the orders or verdicts of a `close`, which goes out past it.
   So a close pages where it was held because the stop could not be read,
   because the store refused a firing's writes, or because a halt of its
   strategy, other than the retiring check's at its limit, or an old match
   record stood, which the replay does not read. So does one a switch-on
   between the decision's time and its close ended.
3. A strategy switched off before the decision and not back on explains a
   difference where shadow stopped in that strategy's orders or verdicts
   alone, other than those of a `close`, which goes out only while it is off.
4. A takeover, a broker's own trade or order the journal keeps unmatched, or an
   `outside_fill` that brings one into a book, journaled from the decision on,
   explains a difference in the orders or
   the verdicts where the replay did not stop, and a halt shadow stored alone.
5. A quote's age explains the difference where shadow stopped in the order it
   abandoned for it, unsent, and shadow's send halt on it explains that halt.
   Shadow's gate read the wall clock after the decision's time, and the
   replay's reads that time.

A halt on the replay alone is never explained, nor is a stage that halted on
both sides for different reasons, with one exception: the replay's send halt
on a broker call shadow's send stage never made, which is set aside as above.
Shadow's records hold one cause of
a halt on the replay alone, a clear journaled between the decision's time and
shadow's send, and it reads as `differs` too. So does a clock fault or a late
order on shadow, which the replay, on the decision's own time, cannot raise,
unless a record that stops shadow explains it.
The comparison reads no drill's own record, the file `ithildin drill record`
writes outside the journal, so a drill explains a difference only through a
journaled record of the kinds listed above. This stage writes its result once a
session, right after the send stage of the session's last decision, and a
drill's own record is written after the drill, so even if this stage read it, a
drill that acts on that last decision would write its own record too late. A
session a drill halted is compared like any other.

Paper compares too, by the rules `monitoring/paper.py` gives, which judge its
orders rather than its halts. A backtest is its own replay, and the Live step
decides whether live compares, so in those modes the row stores an empty result
at every decision and compares nothing.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Protocol

from ithildinruntime.core import (
    AGED_WORDS,
    CLOCK_FORMAT,
    CLOCK_READ_FAILED,
    CLOCK_READ_UNSTORED,
    PORTFOLIO_STAGE,
    RECOVER_SETTINGS_FORMAT,
    RECOVER_STAGE,
    REPLAY_OUTPUT,
    RISK_STAGE,
    SETTINGS_OUTPUT,
    Alarm,
    BlobRef,
    BlobStore,
    DecisionResult,
    Halt,
    JournalEntry,
    OrderIntent,
    Progress,
    StageDecision,
    StageKind,
    StageRun,
    Storage,
    StoreError,
    encode,
    load_sessions,
    output_key,
    page_claim_key,
    read_order_id,
    result_key,
    sha256_of,
)
from ithildinruntime.journal import (
    AbandonedEntry,
    ClearEntry,
    CloseEntry,
    DecisionEntry,
    GateAnswer,
    HoldEntry,
    Journal,
    OutsideFillEntry,
    ReadEntry,
    Record,
    SendingEntry,
    StopClearedEntry,
    StopFiredEntry,
    StrategyOffEntry,
    StrategyOnEntry,
    TakeoverEntry,
    UnmatchedFillEntry,
    UnmatchedOrderEntry,
    UnmatchedRecordEntry,
    abandonment,
    doubted_reads,
    earlier_in_session,
    gate_answer,
    record_of,
    standing_pulls,
)

from .alarms import REPLAY_DIFFERS, REPLAY_FULL, REPLAY_HALT, REPLAY_SLOW, REPLAY_UNCOMPARED
from .load import NEAR
from .pages import Pages
from .stage import halt_digest

__all__ = [
    "ORDER_FIELDS",
    "Compared",
    "DecisionCompared",
    "ReplayInputs",
    "ReplayResult",
    "ReplayStage",
    "ReplayUnreadable",
    "Replayed",
    "Replayer",
]

_FORMAT = 1
# The fields of `OrderIntent` the comparison reads, which are all six.
ORDER_FIELDS = ("client_order_id", "strategy", "instrument", "qty", "type", "time_in_force")
# A stored lookup's file, which a `read` entry names beside the captures. A lookup of execution's
# start, of the kill switch's pass or of the sync thread's pass is left out on purpose: its file
# name begins with a time, and it answers about an earlier session's order, a pull or a fill
# between decisions rather than the decision's own.
_LOOKUP = re.compile(r"lookup-[0-9]+\.json")
# A read of the broker's clock the send stage stored before one of its new orders.
_CLOCK = re.compile(r"clock-(ith-.+)-([0-9]+)\.json")
# Each file of a send stage's result that holds an answer from the broker: its sync's capture,
# a lookup, or a read of the clock.
_ANSWER = re.compile(rf"broker-read-[0-9]+\.json|{_LOOKUP.pattern}|{_CLOCK.pattern}")
# What a reason says where a decision was not compared, which paper's page tells apart by them.
CLOCK_UNLISTED = "the send result lists no read of the broker's clock"
NO_ANSWER = "stored no answer at this decision to the broker's calls"
UNNAMED = "monitoring worker names no account"
FOLDER = "the replay's folder"
# The words a difference adds where shadow's send stage stopped before the broker answered it.
UNANSWERED = "and shadow's send stage stored no answer from the broker at this decision"
# What a halt's words hold that differs between shadow and its replay, which `_plain` sets
# aside: the alarm's fate, which only shadow sends, each time read, and a quote's age.
_NOISE = (
    # Each form a halt adds where its alarm could not be sent, and only that, so what follows
    # it in the halt's words is still compared.
    (
        re.compile(
            r"(\. The alarm|, and that alarm|\. An alarm about it) could not be sent"
            r"(: \w+|, and is tried again at the next stage's start)?"
        ),
        "",
    ),
    (re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})?"), "<time>"),
    (re.compile(rf"\d+(\.\d+)? {re.escape(AGED_WORDS)}"), f"<age> {AGED_WORDS}"),
)
# The kinds of entry a broker's own trade or order leaves, which the journal keeps unmatched.
_OUTSIDE = (UnmatchedRecordEntry, UnmatchedFillEntry, UnmatchedOrderEntry)


class _Side(StrEnum):
    """Which side of a comparison stopped where the other went on."""

    SHADOW = "shadow"
    REPLAY = "replay"
    NEITHER = "neither"


@dataclass(frozen=True)
class _Difference:
    """One difference between shadow and its replay, with what it touches.

    `stage` names a halt's stage, and is `None` for a difference in the orders
    or the verdicts. `unjudged` marks a verdict one side never gave. `orders` and
    `strategies` name the orders it touches, and `close` marks those of a `close`.
    """

    said: str
    side: _Side
    stage: str | None = None
    unjudged: bool = False
    orders: frozenset[str] = frozenset()
    strategies: frozenset[str] = frozenset()
    close: bool = False


@dataclass(frozen=True)
class _Explaining:
    """A record of shadow's standing at a decision, and the differences it can cause."""

    said: str
    explains: Callable[[_Difference], bool]


class _Item(Protocol):
    decision_at: datetime


class Compared(StrEnum):
    """How one decision's orders compared with the replay's."""

    # Both sides hold the same orders and verdicts, none included.
    MATCHED = "matched"
    # The two differ, and a record shadow journaled explains it, which counts as a match.
    EXPLAINED = "explained"
    # The two differ, and nothing shadow recorded explains it.
    DIFFERS = "differs"
    # The comparison could not be made, so it is no match.
    UNCOMPARED = "not compared"


@dataclass(frozen=True)
class DecisionCompared:
    """One decision's comparison, and why it ended as it did."""

    decision_at: datetime
    end: Compared
    why: str


@dataclass(frozen=True)
class ReplayResult:
    """One session's comparison.

    - `session` is the session it compares.
    - `release` is the release digest the run's plan names, so paper's
      promotion reads the result for that digest alone.
    - `started_at` and `ended_at` stamp the comparison on the wall clock, and
      `seconds` is how long it took, rounded up to a whole second on the
      monotonic clock, which a stepped wall clock cannot shorten. `replayed`
      counts the decisions the replay ran again, which are its load.
    - `decisions` holds each decision of the session in the plan's order.
    """

    session: date
    release: str
    started_at: datetime
    ended_at: datetime
    seconds: int
    replayed: int
    decisions: tuple[DecisionCompared, ...]

    @property
    def matched(self) -> bool:
        """Whether every decision of the session matched, an explained one included.

        A session of no decisions does not.
        """
        ends = (Compared.MATCHED, Compared.EXPLAINED)
        return bool(self.decisions) and all(d.end in ends for d in self.decisions)


class ReplayUnreadable(Exception):
    """An input the replay could not read, so its decision is not compared."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ReplayInputs:
    """What the replay of one decision reads from shadow's record.

    - `journal` holds every entry of shadow's journal up to the first one built
      at or after the decision's time, which the replay starts from.
    - `captures` names recover's `account.json` and then the send stage's
      `broker-read-<n>.json` its sync used, and `lookups` each stored lookup of
      the decision, as `read` entries and the two stages' results name them.
    - `clocks` names the read of the broker's clock each order of the send
      stage was judged on, in the order the orders were read. It is `None`
      where that result's format is before `core.CLOCK_FORMAT`, since that
      send stage compared no clock, and only there. A decision of a later
      format where an order shadow journaled as sending has no read listed,
      or was abandoned on a read that failed or was not stored, is not
      replayed, rather than passing.
    - `caps_sha256` holds the caps blob's SHA-256 each of the decision's
      `verdict` entries names, `releases` each blob under `releases/` a `clear`
      or an `outside_fill` in `journal` names, and `off` each strategy the `decision` entry names as
      off and each a `close` entry of the decision closes.
    - `snapshot` is the snapshot the `decision` entry names, or a `close` entry
      where a halt came before it, or `None` where shadow wrote neither.
    - `doubted` names each stored read of the broker that can show an order
      `journal` leaves sending or in doubt, which the replayed recover reads
      back before it gives the order up as lost.
    - `earlier` holds each earlier decision of the session whose recover reached
      its read in `journal`, oldest first, which the replayed recover reads on
      its way to the session's valuation.
    - `off_versions` holds the tag and the stored time of the newest switch-off
      `journal` holds of each strategy in `off`, which a close reads to tell a
      later switch-off from the one its trade names. The run's own `off.json`
      cannot be copied, since a store gives each blob it creates a new tag.
    - `settings` names recover's `settings.json` where its result lists one,
      and `predates` says recover's result is of a format before #659's account
      check, so its decision read no settings.
    """

    decision_at: datetime
    journal: tuple[JournalEntry, ...]
    captures: tuple[BlobRef, ...]
    lookups: tuple[BlobRef, ...]
    clocks: tuple[BlobRef, ...] | None
    caps_sha256: frozenset[str]
    releases: tuple[str, ...]
    off: tuple[str, ...]
    snapshot: BlobRef | None
    earlier: tuple[datetime, ...]
    settings: BlobRef | None = None
    predates: bool = False
    doubted: tuple[BlobRef, ...] = ()
    off_versions: Mapping[str, tuple[str, datetime]] = field(default_factory=dict)


@dataclass(frozen=True)
class Replayed:
    """What one replay left: its own store, and each stage it ran with the halt it stored.

    `used` is the bytes its folder took, in whole pages, and `limit` the most it may take.
    `unanswered` holds each broker call that no answer shadow stored met, as the stage that
    made it and the call, in the order they were made.
    """

    store: BlobStore
    halts: tuple[tuple[str, str | None], ...]
    used: int
    limit: int
    unanswered: tuple[tuple[str, str], ...]


class Replayer(Protocol):
    """Runs one decision's stages again, and hands `judge` what they left.

    It raises `ReplayUnreadable` for an input it cannot read, and removes its
    folder before it returns or raises. A broker call with no stored answer is
    no such input: it halts the stage that made it, and the replayer hands it
    to `judge` in `Replayed.unanswered`, which decides what it means.
    """

    def __call__(
        self,
        inputs: ReplayInputs,
        report: Progress,
        judge: Callable[[Replayed], DecisionCompared],
    ) -> DecisionCompared: ...


@dataclass(frozen=True)
class _Shadow:
    """Shadow's journal, each entry beside its record, read once for one comparison."""

    entries: tuple[tuple[JournalEntry, Record], ...]


@dataclass(frozen=True)
class _Reads:
    """What one comparison reads, which the stage hands each `_Comparing`."""

    storage: Storage
    decisions: tuple[datetime, ...]
    send: str
    send_inputs: tuple[str, ...]
    deployment: str
    plan_run: str
    store: BlobStore | None
    account: str | None
    replayer: Replayer | None


class ReplayStage:
    """The handler the receive loop calls for the comparison.

    `decisions` is every decision time of the plan, which tells a session's last
    decision from the others. An empty one makes every decision its session's
    last. `send` is the send stage's name and `send_inputs` the stages its row
    reads. `slow_after` is how long a comparison may take before it pages, `now`
    reads the wall clock and `monotonic` the clock its time is measured on.
    `compares` is true on shadow, and on paper, whose stage is `PaperReplayStage`.
    `store` and `account` give the account's journal, and `replayer` runs a
    decision again. Without all three, a decision whose send stage read every
    input is not compared.
    """

    def __init__(
        self,
        storage: Storage,
        *,
        pages: Pages,
        stage: str,
        kind: StageKind,
        decisions: Iterable[datetime],
        send: str,
        send_inputs: Iterable[str],
        deployment: str,
        run: str,
        release: str,
        config_hashes: Mapping[str, str],
        now: Callable[[], datetime],
        monotonic: Callable[[], float],
        slow_after: timedelta,
        compares: bool,
        store: BlobStore | None = None,
        account: str | None = None,
        replayer: Replayer | None = None,
    ) -> None:
        self._pages = pages
        self._decisions = tuple(decisions)
        self._deployment = deployment
        self._plan_run = run
        self._release = release
        self._now = now
        self._monotonic = monotonic
        self._slow_after = slow_after
        self._compares = compares
        self._reads = _Reads(
            storage,
            self._decisions,
            send,
            tuple(send_inputs),
            deployment,
            run,
            store,
            account,
            replayer,
        )
        self._run = StageRun(
            storage,
            format=_FORMAT,
            stage=stage,
            kind=kind,
            deployment=deployment,
            run=run,
            release=release,
            config_hashes=config_hashes,
        )

    @property
    def replays(self) -> bool:
        """Whether the stage replays a decision whose send stage read every input."""
        return self._reads.replayer is not None

    def __call__(self, item: _Item, report: Progress) -> DecisionResult:
        at = item.decision_at
        decision = self._run.decision(at, report)
        try:
            if not self._compares:
                return decision.done()
            sessions = load_sessions()
            session = sessions.opened_by(at)
            if any(d > at and sessions.opened_by(d) == session for d in self._decisions):
                # The session's last decision compares the session, so this one writes nothing.
                return decision.done()
            started, began = self._now(), self._monotonic()
            mine = [d for d in self._decisions if d <= at and sessions.opened_by(d) == session]
            comparing = self._comparing(decision, report)
            compared = tuple(comparing.compared(d) for d in (mine or [at]))
            seconds = math.ceil(self._monotonic() - began)
            found = ReplayResult(
                session.day,
                self._release,
                started,
                self._now(),
                seconds,
                comparing.replayed,
                compared,
            )
            # A result an earlier attempt stored stands, and its findings are the ones paged.
            kept = decision.keep(REPLAY_OUTPUT, ReplayResult, found)
            written, ref = kept.entry, kept.ref
        except Halt as halt:
            return self._halted(decision, at, halt)
        self._page(written, ref.key)
        self._full(written.session, comparing.fullest)
        try:
            # After the findings, so a store that will not take this file hides none of them.
            beside = self._beside(decision, comparing, session.day, mine or [at])
        except Halt as halt:
            return self._halted(decision, at, halt)
        return decision.done(ref, *beside)

    def _halted(self, decision: StageDecision, at: datetime, halt: Halt) -> DecisionResult:
        """The stage's halt, paged here, since monitoring's stage never reads this row's result."""
        digest = halt_digest(halt.reason)
        self._send(
            REPLAY_HALT(self._halt_words(at, halt.reason), scope=f"replay:{digest}"),
            f"replay-halt-{digest}",
        )
        return decision.halted(halt)

    def _beside(
        self, decision: StageDecision, comparing: _Comparing, session: date, times: list[datetime]
    ) -> tuple[BlobRef, ...]:
        """Any other file the stage stores of its comparison, which on shadow is none."""
        return ()

    def _comparing(self, decision: StageDecision, report: Progress) -> _Comparing:
        """One comparison of a session, by shadow's rules."""
        return _Comparing(self._reads, decision, report)

    def _halt_words(self, at: datetime, reason: str) -> str:
        return (
            f"the comparison with the replay stored a halt at the decision of "
            f"{at:%Y-%m-%dT%H:%M}Z, so no comparison of that session is written and "
            f"paper's promotion holds that session's digest once it stops: {reason}"
        )

    def _send(self, alarm: Alarm, page: str) -> None:
        """Page `alarm` once in the run, claimed under `page`."""
        self._pages.page(alarm, page_claim_key(self._deployment, self._plan_run, page))

    def _full(self, session: date, fullest: tuple[int, int] | None) -> None:
        """Page once per session where a replay's folder took more than `NEAR` of its limit,
        the share at which every written limit is near, which starts the plan for a mount of its
        own."""
        if fullest is None or fullest[0] <= NEAR * fullest[1]:
            return
        day = session.isoformat()
        alarm = REPLAY_FULL(self._full_words(session, *fullest), scope=f"replay-full:{day}")
        self._send(alarm, f"replay-full-{day}")

    def _full_words(self, session: date, used: int, limit: int) -> str:
        return (
            f"a replay of {session.isoformat()} took {used} of its folder's {limit} bytes, past "
            f"{NEAR:.0%}, so plan the replay's folder on a disk-backed mount of its own before "
            "a replay passes the limit and is not compared"
        )

    def _page(self, written: ReplayResult, key: str) -> None:
        self._judgement(written, key)
        self._slow(written)

    def _judgement(self, written: ReplayResult, key: str) -> None:
        """Page the decisions not compared, and those that differ."""
        day = written.session.isoformat()
        total = len(written.decisions)
        missed = [d for d in written.decisions if d.end is Compared.UNCOMPARED]
        if missed:
            first = missed[0]
            alarm = REPLAY_UNCOMPARED(
                f"the comparison with the replay of {day} did not compare {len(missed)} of "
                f"{total} decisions, so paper's promotion holds that session's "
                f"digest. The first, at {first.decision_at:%Y-%m-%dT%H:%M}Z: {first.why}",
                scope=f"replay:{day}",
            )
            self._send(alarm, f"replay-uncompared-{day}")
        differing = [d for d in written.decisions if d.end is Compared.DIFFERS]
        if differing:
            first = differing[0]
            alarm = REPLAY_DIFFERS(
                f"the replay of {day} differs from shadow at {len(differing)} of {total} "
                "decisions, and no record shadow journaled explains it, so paper's promotion "
                f"holds that session's digest. The first, at "
                f"{first.decision_at:%Y-%m-%dT%H:%M}Z: {first.why}. Read {key}",
                scope=f"replay-differs:{day}",
            )
            self._send(alarm, f"replay-differs-{day}")

    def _slow(self, written: ReplayResult) -> None:
        day = written.session.isoformat()
        # A whole-second bound, so a time rounded up passes it exactly when the time does.
        if written.seconds > int(self._slow_after.total_seconds()):
            alarm = REPLAY_SLOW(
                f"the comparison with the replay of {day} took {written.seconds} "
                f"seconds over {written.replayed} decisions replayed, past its bound of "
                f"{self._slow_after.total_seconds():.0f}, half the time from the close to the "
                "supervisor's stall, so plan replaying each decision in a row of its own",
                scope=f"replay-slow:{day}",
            )
            self._send(alarm, f"replay-slow-{day}")


class _Comparing:
    """One comparison of a session, which reads shadow's journal once for all its decisions.

    `monitoring/paper.py` judges paper by rules of its own over the same reads, so `run`
    names the run each reason speaks of, and `_early` and `_judged` hold shadow's rules.
    """

    run = "shadow"

    def __init__(self, stage: _Reads, decision: StageDecision, report: Progress) -> None:
        self._stage = stage
        self._decision = decision
        self._report = report
        self._shadow: _Shadow | str | None = None
        self.replayed = 0
        # The fullest replay folder of the session, as its bytes and its limit.
        self.fullest: tuple[int, int] | None = None

    def compared(self, at: datetime) -> DecisionCompared:
        """One decision's comparison, from the send stage's result and its inputs', or a replay."""
        stage = self._stage
        send = self._read(at, stage.send)
        if isinstance(send, DecisionCompared):
            return send
        if send.halt is not None:
            for name in stage.send_inputs:
                found = self._read(at, name)
                if isinstance(found, DecisionCompared):
                    return found
                if found.halt is not None:
                    return self._early(at, name, found.halt.reason)
        replayer, account = stage.replayer, stage.account
        if replayer is None or account is None or stage.store is None:
            why = (
                f"{stage.send} read every input, so it may have planned orders, and this "
                f"{UNNAMED} or no folder to replay the decision in"
            )
            return DecisionCompared(at, Compared.UNCOMPARED, why)
        shadow = self._journal()
        if isinstance(shadow, str):
            return DecisionCompared(at, Compared.UNCOMPARED, shadow)
        try:
            inputs = self._inputs(at, shadow)
            self.replayed += 1
            return replayer(inputs, self._report, lambda made: self._judged(at, shadow, made))
        except ReplayUnreadable as unread:
            return DecisionCompared(at, Compared.UNCOMPARED, unread.reason)
        except Halt:
            raise
        except Exception as error:
            # The replay's own fault, so the decision is not compared, and the others still are.
            why = f"the replay raised {type(error).__name__}, so the decision is not replayed"
            return DecisionCompared(at, Compared.UNCOMPARED, why)

    def _early(self, at: datetime, name: str, reason: str) -> DecisionCompared:
        """A decision whose send stage halted on its input `name`'s halt, a match."""
        why = (
            f"no orders on either side, because {name} stored a halt and "
            f"{self._stage.send} plans nothing past it: {reason}"
        )
        return DecisionCompared(at, Compared.MATCHED, why)

    def _journal(self) -> _Shadow | str:
        """Shadow's journal, read once, or why it could not be read."""
        if self._shadow is None:
            stage = self._stage
            account = stage.account
            try:
                read = Journal(stage.store, account).read()  # type: ignore[arg-type]
                found = []
                for entry in read:
                    found.append((entry, record_of(entry)))
                    self._report()
                self._shadow = _Shadow(tuple(found))
            except Halt as halt:
                self._shadow = f"journal {account} could not be read: {halt.reason}"
            except StoreError as error:
                self._shadow = f"journal {account} could not be read: {type(error).__name__}"
        return self._shadow

    def _inputs(self, at: datetime, shadow: _Shadow) -> ReplayInputs:
        """What the replay of the decision at `at` reads, from shadow's journal and results."""
        stage = self._stage
        # `_through` decides the cut, which `_explaining` reads too, so the two cannot drift.
        through = _through(shadow, at)
        prefix = [entry for entry, _ in shadow.entries if entry.seq <= through]
        records = [record for _, record in shadow.entries]
        reads = [r for r in records if isinstance(r, ReadEntry) and r.decision_at == at]
        recover = [r.ref for r in reads if r.stage == RECOVER_STAGE and not _is_lookup(r.ref)]
        sent = [r.ref for r in reads if r.stage == stage.send and not _is_lookup(r.ref)]
        lookups = [r.ref for r in reads if _is_lookup(r.ref)]
        settings: BlobRef | None = None
        predates = False
        clocks: tuple[BlobRef, ...] | None = ()
        for name in (RECOVER_STAGE, stage.send):
            found = self._read(at, name)
            if isinstance(found, DecisionResult):
                lookups += [ref for ref in found.outputs if _is_lookup(ref)]
                if name == RECOVER_STAGE:
                    predates = found.header.format < RECOVER_SETTINGS_FORMAT
                    key = output_key(
                        found.header.deployment, found.header.run, at, name, SETTINGS_OUTPUT
                    )
                    settings = next((ref for ref in found.outputs if ref.key == key), None)
                if name == stage.send:
                    clocks = _clocks(found, records, at, self.run)
        planned, closes = _decided(records, at), _closes(records, at)
        # A fired stop or a halt can end the stage after a close and before the decision's own
        # plan, and then the close alone names the snapshot and a strategy that was off.
        named = planned if planned is not None else next(iter(closes.values()), None)
        verdicts = _verdicts(records, at)
        before = records[: len(prefix)]
        # The owner's blobs: a clear's release, and the confirmation an `outside_fill` counts by.
        owners = [r.release for r in before if isinstance(r, ClearEntry)]
        owners += [r.record for r in before if isinstance(r, OutsideFillEntry)]
        off = tuple(dict.fromkeys((*(planned.off if planned is not None else ()), *closes)))
        # The newest write is the one that stands, and two can be journaled out of order.
        offs = sorted(
            (r for r in before if isinstance(r, StrategyOffEntry)), key=lambda r: r.stored_at
        )
        versions = {r.strategy: (r.off, r.stored_at) for r in offs}
        return ReplayInputs(
            decision_at=at,
            journal=tuple(prefix),
            captures=(*recover[-1:], *sent[-1:]),
            lookups=tuple(dict.fromkeys(lookups)),
            clocks=clocks,
            caps_sha256=frozenset(v.caps_sha256 for v in verdicts),
            releases=tuple(dict.fromkeys(sha for sha in owners if sha is not None)),
            off=off,
            snapshot=named.inputs.get("snapshot") if named is not None else None,
            earlier=earlier_in_session(before, RECOVER_STAGE, at),
            settings=settings,
            predates=predates,
            doubted=doubted_reads(stage.account or "", prefix),
            off_versions={name: versions[name] for name in off if name in versions},
        )

    def _judged(self, at: datetime, shadow: _Shadow, made: Replayed) -> DecisionCompared:
        """Compare what the replay left with what shadow stored, and explain what differs."""
        self.fullest = _fuller(self.fullest, made.used, made.limit)
        stage = self._stage
        stored = self._stored(at, made)
        if isinstance(stored, DecisionCompared):
            return stored
        records = [record for _, record in shadow.entries]
        # Shadow's send stage stopped before the broker answered it, so the replay's send halt
        # on the call shadow never made is set aside, and shadow's halt is its own stop.
        before = self._unanswered(at, stored, records, made)
        differences: list[_Difference] = []
        halts: dict[str, tuple[str | None, str | None]] = {}
        for name, theirs in made.halts:
            found = stored[name]
            ours = found.halt.reason if found.halt is not None else None
            if before and name == stage.send:
                halts[name] = ours, None
                said = f"{name} stored a halt on shadow alone, {UNANSWERED}: {ours}"
                differences.append(_Difference(said, _Side.SHADOW, stage=name))
                continue
            halts[name] = ours, theirs
            if (difference := _halts_differ(name, ours, theirs)) is not None:
                differences.append(difference)
        replayed = self._replayed(made, _through(shadow, at))
        plans = _plans(records, replayed, at)
        differences += _plan_differs(plans, _verdicts(records, at), _verdicts(replayed, at))
        if not differences:
            mine = [order for ours, _ in plans for order in ours]
            count = f"{len(mine)} order{'' if len(mine) == 1 else 's'}" if mine else "no orders"
            why = f"the replay planned the same {count}, with the same verdicts and halts"
            return DecisionCompared(at, Compared.MATCHED, why)
        bound = _bound(at, stage.decisions)
        standing = _explaining(shadow, at, bound, stage.send, halts)
        return _verdict(at, differences, standing)

    def _stored(self, at: datetime, made: Replayed) -> dict[str, DecisionResult] | DecisionCompared:
        """The result the run stored for each stage the replay ran, or the comparison one ends."""
        stored: dict[str, DecisionResult] = {}
        for name, _ in made.halts:
            found = self._read(at, name)
            if isinstance(found, DecisionCompared):
                return found
            stored[name] = found
        return stored

    def _unanswered(
        self,
        at: datetime,
        stored: Mapping[str, DecisionResult],
        records: Sequence[Record],
        made: Replayed,
    ) -> bool:
        """Whether the replay's send halted on a broker call the run's send never reached.

        Any other call with no stored answer is an input the replay could not read.
        """
        if not made.unanswered:
            return False
        stage = self._stage
        if _before_any_answer(at, stage.send, stage.send_inputs, stored, records, made.unanswered):
            return True
        calls = ", ".join(f"{call} by {name}" for name, call in made.unanswered)
        raise ReplayUnreadable(
            f"{self.run} {NO_ANSWER}: {calls}, so the replay could not read an input"
        )

    def _replayed(self, made: Replayed, through: int) -> list[Record]:
        """Each record the replay journaled, after the last entry its copy began with."""
        try:
            read = Journal(made.store, self._stage.account).read(through)  # type: ignore[arg-type]
            return [record_of(entry) for entry in read]
        except Halt as halt:
            why = f"the replay's journal could not be read: {halt.reason}"
            raise ReplayUnreadable(why) from None

    def _read(self, at: datetime, stage: str) -> DecisionResult | DecisionCompared:
        """`stage`'s result at `at`, or the comparison it ends where it cannot be read."""
        mine = self._stage
        key = result_key(mine.deployment, mine.plan_run, at, stage)
        try:
            found = mine.storage.read_result(key, at)
        except Halt as halt:
            return DecisionCompared(at, Compared.UNCOMPARED, halt.reason)
        if found is None:
            return DecisionCompared(at, Compared.UNCOMPARED, f"{key} is not stored")
        self._decision.names(BlobRef(key, sha256_of(encode(found))))
        return found


def _fuller(fullest: tuple[int, int] | None, used: int, limit: int) -> tuple[int, int]:
    """The fuller of the session's fullest folder so far and this one, by share of its limit."""
    if fullest is None or used * fullest[1] > fullest[0] * limit:
        return used, limit
    return fullest


def _before_any_answer(
    at: datetime,
    send: str,
    send_inputs: Iterable[str],
    stored: Mapping[str, DecisionResult],
    records: Sequence[Record],
    unanswered: Sequence[tuple[str, str]],
) -> bool:
    """Whether shadow's send stage stopped before the broker answered it at the decision at `at`.

    Three things must all hold.

    1. Shadow's send stage stored a halt, and no input of it that the replay ran did.
       `compared` already reads such an input's halt as a match before any replay, so
       this check only guards that order.
    2. Shadow holds no answer from the broker to its send stage at the decision:
       no `read` entry of it, and its result lists no capture, lookup or read of
       the clock. A call that failed, or a breaker's probe, stores no answer.
    3. Every call the replay could not answer is the send stage's.
    """
    sent = stored.get(send)
    if sent is None or sent.halt is None:
        return False
    if any((found := stored.get(name)) is not None and found.halt for name in send_inputs):
        return False
    if any(isinstance(r, ReadEntry) and r.stage == send and r.decision_at == at for r in records):
        return False
    if any(_ANSWER.fullmatch(ref.key.rpartition("/")[2]) for ref in sent.outputs):
        return False
    return all(name == send for name, _ in unanswered)


def _halts_differ(name: str, ours: str | None, theirs: str | None) -> _Difference | None:
    """The difference in `name`'s halt between shadow and the replay, or `None` where they agree."""
    if ours == theirs:
        return None
    if ours is not None and theirs is not None:
        # Two halts agree only where their words do, once the times they read, a quote's age and
        # whether their alarm went out are set aside. Any other pair differs, even one with a
        # single cause, so a form missed here pages.
        if _plain(ours) == _plain(theirs):
            return None
        said = f"{name} halted on both sides: {ours} on shadow, {theirs} on the replay"
        return _Difference(said, _Side.NEITHER, stage=name)
    who = "shadow" if ours is not None else "the replay"
    said = f"{name} stored a halt on {who} alone: {ours or theirs}"
    return _Difference(said, _Side.SHADOW if ours is not None else _Side.REPLAY, stage=name)


def _plain(reason: str) -> str:
    """A halt's words without what differs between shadow, on the wall clock, and its replay,
    on the decision's own time: each time, a quote's age, and whether the alarm went out."""
    for pattern, put in _NOISE:
        reason = pattern.sub(put, reason)
    return reason


def _through(shadow: _Shadow, at: datetime) -> int:
    """The number of the last entry of shadow's built before `at`, which the replay starts after."""
    through = 0
    for entry, _ in shadow.entries:
        if entry.built_at >= at:
            break
        through = entry.seq
    return through


def _clocks(
    sent: DecisionResult, records: Sequence[Record], at: datetime, run: str = "shadow"
) -> tuple[BlobRef, ...] | None:
    """The read of the broker's clock each order of the send result was judged on, in order.

    `None` where the result's format is before `core.CLOCK_FORMAT`, since that
    send stage compared no clock. An order is read more than once where a stage
    that crashed after storing its read ran again, or where a slow read made
    its pass of checks again, and keeps its last read, which is the one the
    order was sent or abandoned on. An order whose `abandoned` says its read
    failed or was not stored was judged on no stored read, though an earlier
    pass may have stored one, so it makes the decision one the replay cannot
    read too. Every order shadow journaled
    as `sending` at `at` reads the broker's clock before its broker call, so
    one with no read listed, whose read failed, was not stored or never came,
    makes the decision one the replay cannot read.
    """
    if sent.header.format < CLOCK_FORMAT:
        return None
    last: dict[str, BlobRef] = {}
    for ref in sent.outputs:
        if (named := _CLOCK.fullmatch(ref.key.rpartition("/")[2])) is not None:
            last[named[1]] = ref
    sending = {
        r.client_order_id
        for r in records
        if isinstance(r, SendingEntry) and _of(r.client_order_id, at)
    }
    stopped = {
        r.client_order_id
        for r in records
        if isinstance(r, AbandonedEntry)
        and _of(r.client_order_id, at)
        and any(
            r.reason.startswith(f"the order {r.client_order_id} is not sent: {why}")
            for why in (CLOCK_READ_FAILED, CLOCK_READ_UNSTORED)
        )
    }
    if unread := sorted((sending - last.keys()) | stopped):
        raise ReplayUnreadable(
            f"{run} journaled {', '.join(unread)} as sending and {CLOCK_UNLISTED} it was judged "
            "on, so the replay cannot judge the read as the run did"
        )
    return tuple(last.values())


def _is_lookup(ref: BlobRef) -> bool:
    return _LOOKUP.fullmatch(ref.key.rpartition("/")[2]) is not None


def _of(client_order_id: str, at: datetime) -> bool:
    """Whether an order id is one of the decision at `at`."""
    try:
        return read_order_id(client_order_id)[1] == at
    except Halt:
        return False


def _decided(records: Sequence[Record], at: datetime) -> DecisionEntry | None:
    """The newest `decision` entry of the decision at `at`, or `None` where none is journaled."""
    found = [r for r in records if isinstance(r, DecisionEntry) and r.decision_at == at]
    return found[-1] if found else None


def _closes(records: Sequence[Record], at: datetime) -> dict[str, CloseEntry]:
    """Each `close` entry of the decision at `at`, by the strategy it closes, in order."""
    return {r.strategy: r for r in records if isinstance(r, CloseEntry) and r.decision_at == at}


def _plans(
    ours: Sequence[Record], theirs: Sequence[Record], at: datetime
) -> list[tuple[tuple[OrderIntent, ...], tuple[OrderIntent, ...]]]:
    """The orders each side planned at `at`, in pairs: each strategy's close, the decision's last.

    Orders are compared by their place in one plan, so each plan is a pair of
    its own, and a close one side alone planned moves no other plan's places.
    """
    closed, other = _closes(ours, at), _closes(theirs, at)
    plans = [(closed.get(name), other.get(name)) for name in dict.fromkeys([*closed, *other])]
    return [
        (mine.orders if mine is not None else (), found.orders if found is not None else ())
        for mine, found in [*plans, (_decided(ours, at), _decided(theirs, at))]
    ]


def _verdicts(records: Sequence[Record], at: datetime) -> list[GateAnswer]:
    """The gate's answer on each order of the decision at `at`, in the journal's order."""
    answers = (gate_answer(r) for r in records)
    return [a for a in answers if a is not None and _of(a.client_order_id, at)]


def _bound(at: datetime, decisions: Sequence[datetime]) -> datetime:
    """Where a record stops counting as standing at `at`: the plan's next decision after it,
    or the session's close, whichever is earlier."""
    close = load_sessions().opened_by(at).close
    return min([close, *(d for d in decisions if d > at)])


def _explaining(
    shadow: _Shadow,
    at: datetime,
    bound: datetime,
    send_stage: str,
    halts: Mapping[str, tuple[str | None, str | None]],
) -> list[_Explaining]:
    """Each record of shadow's standing at the decision at `at`, with what it can explain.

    An entry after the last one the replay's copy of the journal holds is one journaled from
    the decision on, whatever time it carries. `_through` decides that cut here, as it does for
    the copy, so the two cannot drift.
    """
    through = _through(shadow, at)
    found: list[_Explaining] = []
    # Each replayed stage's halt on shadow and on the replay, of which the send stage's counts.
    ours, theirs = halts.get(send_stage, (None, None))
    # The stages that read the journal, where a hold, a pull, a stop or a takeover can reach.
    # A model stage reads data alone, so none of these causes its halt.
    journal = frozenset({RECOVER_STAGE, RISK_STAGE, PORTFOLIO_STAGE, send_stage})
    stopped, not_replay = _shadow_stopped(journal), _not_replay(journal)
    if ours is not None and theirs is not None:
        found.append(_Explaining("the halt shadow's send stage stored", _in_orders))
    held: dict[str, int] = {}
    # A hold found with no entry is journaled after the `clear` that released it, so what ends
    # one is judged by the firing the clear names, never by where its entry sits.
    cleared: set[str] = set()
    # Every entry under the bound, which the switch's fold reads for its four kinds.
    read: list[tuple[int, Record]] = []
    off: dict[tuple[str, str], tuple[int, bool, datetime]] = {}
    # Each strategy's newest switch-off a switch-on ended. A second switch-off writes over the
    # first, so it ended each one stored no later too, as `paper._controls` reads it.
    on: dict[str, datetime] = {}
    fired: dict[int, int] = {}
    for entry, record in shadow.entries:
        if entry.built_at > bound:
            break
        read.append((entry.seq, record))
        match record:
            case HoldEntry():
                held.setdefault(record.firing, entry.seq)
            case ClearEntry():
                cleared.add(record.firing)
            case StrategyOffEntry():
                off[record.strategy, record.off] = entry.seq, entry.seq > through, record.stored_at
            case StrategyOnEntry():
                on[record.strategy] = max(
                    record.stored_at, on.get(record.strategy, record.stored_at)
                )
            case StopFiredEntry():
                fired[entry.seq] = entry.seq
            case StopClearedEntry():
                fired.pop(record.fired, None)
            case TakeoverEntry() if entry.seq > through:
                found.append(_Explaining(f"the takeover at entry {entry.seq}", not_replay))
            case OutsideFillEntry() if entry.seq > through:
                found.append(_Explaining(f"the outside fill at entry {entry.seq}", not_replay))
            case _ if isinstance(record, _OUTSIDE) and entry.seq > through:
                said = f"the broker's own record at entry {entry.seq}"
                found.append(_Explaining(said, not_replay))
            case _ if (gone := abandonment(record)) is not None and _of(gone[0], at):
                if AGED_WORDS in gone[1]:
                    said = f"the quote's age that ended {gone[0]}"
                    found.append(_Explaining(said, _touches(gone[0])))
    found += [
        _Explaining(f"the hold at entry {seq}", stopped)
        for firing, seq in held.items()
        if firing not in cleared
    ]
    # The journal's one fold of the switch's kinds says which pulls stand, as the tool's clear
    # reads it. A clear journaled whose write never landed removes its pull here while the blob
    # still holds it, so the difference reads as unexplained, which pages. A pull stored in the
    # second of a clear's version that the clear does not name reads as removed here, though the
    # clear reads it as standing, so the replay pages rather than stays silent.
    found += [
        _Explaining(f"the kill switch pulled at entry {seq}", stopped)
        for seqs in standing_pulls(read, stand_in_doubt=False).values()
        for seq in seqs
    ]
    # The replay plans with the strategies the decision read as off, so one switched off from
    # the decision on stops shadow alone, as a hold does, even where its send halts mid-pair.
    found += [
        _Explaining(f"{name} switched off at entry {seq}", stopped if late else _of_strategy(name))
        for (name, _), (seq, late, stored) in off.items()
        if name not in on or stored > on[name]
    ]
    # A fired stop lets a close out, so it hides none that shadow did not send.
    found += [
        _Explaining(f"the loss stop fired at entry {seq}", lambda d: stopped(d) and not d.close)
        for seq in fired.values()
    ]
    if ours is not None and AGED_WORDS in ours:
        said = "the quote's age that halted shadow's send stage"
        found.append(_Explaining(said, lambda d: d.side is _Side.SHADOW and d.stage == send_stage))
    return found


def _verdict(
    at: datetime, differences: Sequence[_Difference], standing: Sequence[_Explaining]
) -> DecisionCompared:
    """`explained` where a standing record explains every difference, and else `differs`,
    naming the first difference nothing explains."""
    said: list[str] = []
    for difference in differences:
        why = next((one.said for one in standing if one.explains(difference)), None)
        if why is None:
            return DecisionCompared(at, Compared.DIFFERS, difference.said)
        said.append(f"{difference.said}, which {why} explains")
    return DecisionCompared(at, Compared.EXPLAINED, "; ".join(said))


def _in_orders(difference: _Difference) -> bool:
    """A verdict one side never gave, where the replay did not stop.

    The send stage journals its plan before either halt, so a halt changes no order either
    side planned. It can stop a send before the gate judges an order, and nothing more.
    """
    return difference.unjudged and difference.side is not _Side.REPLAY


def _shadow_stopped(journal: frozenset[str]) -> Callable[[_Difference], bool]:
    """Where shadow stopped, in its orders or in a stage that reads the journal."""

    def explains(difference: _Difference) -> bool:
        reached = difference.stage is None or difference.stage in journal
        return difference.side is _Side.SHADOW and reached

    return explains


def _not_replay(journal: frozenset[str]) -> Callable[[_Difference], bool]:
    """A difference in the orders or the verdicts where the replay did not stop, or a halt
    shadow stored alone in a stage that reads the journal."""

    def explains(difference: _Difference) -> bool:
        if difference.stage is None:
            return difference.side is not _Side.REPLAY
        return difference.side is _Side.SHADOW and difference.stage in journal

    return explains


def _of_strategy(strategy: str) -> Callable[[_Difference], bool]:
    """A difference in the orders a decision plans for `strategy`, where shadow stopped.

    A close is planned only while its strategy is off, so being off explains
    none of what differs in one.
    """

    def explains(difference: _Difference) -> bool:
        return (
            difference.side is _Side.SHADOW
            and difference.stage is None
            and not difference.close
            and difference.strategies == {strategy}
        )

    return explains


def _touches(client_order_id: str) -> Callable[[_Difference], bool]:
    def explains(difference: _Difference) -> bool:
        return (
            difference.side is _Side.SHADOW
            and difference.stage is None
            and difference.orders == {client_order_id}
        )

    return explains


def _plan_differs(
    plans: Sequence[tuple[Sequence[OrderIntent], Sequence[OrderIntent]]],
    ours: Sequence[GateAnswer],
    theirs: Sequence[GateAnswer],
) -> list[_Difference]:
    """Each difference in the two sides' orders, plan by plan, then each in the gate's verdicts.

    `plans` is what `_plans` gives, so every pair but the last is a close. A
    difference in a close says so, because a person who reads the page takes
    another step for one, which docs/halts-and-drills.md gives.
    """
    strategies = {o.client_order_id: o.strategy for both in plans for side in both for o in side}
    closing = {o.client_order_id for both in plans[:-1] for side in both for o in side}
    found = [one for mine, other in plans for one in _orders_differ(mine, other)]
    found += _verdicts_differ(ours, theirs, strategies)
    return [
        replace(one, close=True, said=f"{one.said}, in a close after a broker's trade")
        if one.orders <= closing
        else one
        for one in found
    ]


def _orders_differ(ours: Sequence[OrderIntent], theirs: Sequence[OrderIntent]) -> list[_Difference]:
    """Each order whose fields differ, and each order one side alone planned, in the plan's order.

    Every one is returned, so a record that explains one difference cannot cover another.
    """
    found: list[_Difference] = []
    for n, (mine, other) in enumerate(zip(ours, theirs, strict=False), 1):
        name = next((f for f in ORDER_FIELDS if getattr(mine, f) != getattr(other, f)), None)
        if name is not None:
            said = (
                f"the plan's order {n}, {mine.client_order_id} on shadow, differs from the "
                f"replay's in its {name}: {getattr(mine, name)} on shadow and "
                f"{getattr(other, name)} on the replay"
            )
            found.append(
                _Difference(
                    said,
                    _Side.NEITHER,
                    orders=frozenset({mine.client_order_id, other.client_order_id}),
                    strategies=frozenset({mine.strategy, other.strategy}),
                )
            )
    shorter = min(len(ours), len(theirs))
    for extra in (*ours[shorter:], *theirs[shorter:]):
        only = "shadow" if len(ours) > shorter else "the replay"
        said = (
            f"shadow planned {len(ours)} orders and the replay {len(theirs)}, and "
            f"{extra.client_order_id} is one only {only} planned"
        )
        # The side that planned fewer is the one that stopped.
        found.append(
            _Difference(
                said,
                _Side.REPLAY if len(ours) > shorter else _Side.SHADOW,
                orders=frozenset({extra.client_order_id}),
                strategies=frozenset({extra.strategy}),
            )
        )
    return found


def _verdicts_differ(
    ours: Sequence[GateAnswer], theirs: Sequence[GateAnswer], strategies: Mapping[str, str]
) -> list[_Difference]:
    """Each order the gate answered differently on the two sides, in the journal's order.

    `strategies` gives each order's strategy, from either side's plan.
    """
    mine = {v.client_order_id: v.approved for v in ours}
    other = {v.client_order_id: v.approved for v in theirs}
    said = {True: "passed", False: "refused", None: "gave no verdict on"}
    found: list[_Difference] = []
    for name in dict.fromkeys([*mine, *other]):
        if mine.get(name) != other.get(name):
            # The side whose gate did not pass the order is the one that stopped.
            side = (
                _Side.SHADOW
                if other.get(name) is True
                else _Side.REPLAY
                if mine.get(name) is True
                else _Side.NEITHER
            )
            found.append(
                _Difference(
                    f"the gate {said[mine.get(name)]} {name} on shadow and "
                    f"{said[other.get(name)]} it on the replay",
                    side,
                    unjudged=mine.get(name) is None or other.get(name) is None,
                    orders=frozenset({name}),
                    strategies=frozenset({strategies[name]} if name in strategies else ()),
                )
            )
    return found
