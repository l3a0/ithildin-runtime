"""Paper's rules for the comparison of a session with its replay, and the pages it sends.

Paper's row of `monitoring/replay` runs the stage `monitoring/replay.py`
describes: the same row after the send stage, the same replay, the same
`replay.json` and the same time. What differs is the judgement. Shadow's says
whether a release may reach paper, so it compares plans, verdicts and halts.
Paper's asks whether the orders paper sent are the ones the strategies give, so
it compares orders, matched by `client_order_id`. A decision's orders are those
of its `decision` entry and of each `close` entry it journaled.

1. **An order paper sent** has a `sending` entry, and no `abandoned` entry by
   the end of the decision's send stage. That end is the time the store gives
   the send result, plus two seconds: one because the store gives whole
   seconds, and `CLOCK_BOUND`, by which the VM's clock may differ from the
   store's. The session's last decision also takes any order under a time the
   plan does not list, where that time or its `sending` is of that day.
2. **An order the replay emitted** is one it planned and its gate passed.
3. **A found error** is any of five things, and the decision then `differs`.
   1. Paper sent an order the replay did not emit, whatever record stands.
   2. Both hold an order, and it differs in a field, whatever record stands.
   3. Paper sent an order while a hold, a kill switch pull, a fired loss stop
      or its strategy's switch-off stood in the journal. The replay reads no
      blob of the first two, nor a switch-off the decision did not name, so it
      can repeat that fault and match. A loss stop fired after the decision's
      time is missing from its journal copy too. A `close` may go out past a
      switch-off or a fired loss stop, so neither counts against one.
   4. The replay emitted an order paper did not send, and no record below
      explains that order.
   5. A stage halted on the replay alone.
4. **A record explains a missing order** only where it stood at the end of the
   send stage. A later record does not count, and a later clear erases none.
   1. A `hold` or a kill switch pull explains every order of the decision. A
      fired loss stop explains each but those of a `close`, which goes out past
      it, so it is no reason to miss one.
   2. A `strategy_off` explains that strategy's orders, other than those of a
      `close`, which goes out only while the strategy is off.
   3. A takeover, an order, fill or record of the broker's the journal keeps
      unmatched, or an `outside_fill`, journaled from the decision on, explains
      every order of the decision.
   4. An `abandoned` entry explains its order, and a halt of paper's send stage
      explains every order, unless a `verdict` refused the order. A refusal
      leaves its partners an `abandoned` and the stage a halt, so without that
      exception a gate that wrongly refuses on paper would explain itself. A
      refusal by a gate handed a loss stop is right whatever the journal says,
      such as over one the store would not let it read, or one a clear journaled
      and could not delete, so the halt explains that one. For a `close` only a
      stop that could not be read makes it right. A halt the replay's send stage
      stored in the same words, an entry's number aside, explains no order of a
      `close`, because a fired stop halts both once the close has gone.
5. **A halt on paper with no order that differs is no error**, since a broker's
   fault can halt a send. The decision is `explained`, its reason names the
   halt, and the halt pages by itself. Where the replay halted in the same
   words, the decision matches.
6. **Where a stage before the send stage halted**, neither side should hold an
   order, so the decision is a match with no replay, as on shadow. The journal
   is read first all the same, and an order sent past that halt is a found
   error.

**What a later release is compared with.** Beside `replay.json` the stage stores
`emitted.json`, the orders each decision's replay emitted, the halts its stages
stored and the caps it read them under. A release paper takes while a sample is
open has to give those same orders, which `monitoring/release_replay.py`
checks overnight. It holds what this
session's release gives rather than what paper sent, because a hold or a halt can
stop an order, and a later release that changed it would then pass. A replay that a stage
halted where paper's own did not gives no orders to compare, so its decision is kept as unread.

A contract suite's orders carry the strategy `core.SUITE` and belong to no
decision, so they are left out. An input that cannot be read, the time of the
send result included, leaves the decision not compared.

**What a page says.** A reason here goes to the host's log, and it names no
order id, quantity or position. `replay.json` holds that detail. The found
error's page names each strategy with an order that differs, which it finds in
the order ids of the stored reasons, so a redelivered event pages the same
ones. Where only a halt differs it names every strategy the decision ran. A
found error switches nothing off by itself. A session holding the operator's
role does.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Any, override

from ithildinruntime.core import (
    CLOCK_BOUND,
    EMITTED_OUTPUT,
    SUITE,
    BlobRef,
    DecisionResult,
    JournalEntry,
    OrderIntent,
    Progress,
    StageDecision,
    StopState,
    Storage,
    StoreError,
    caps_key,
    read_order_id,
    result_key,
    sha256_of,
)
from ithildinruntime.journal import (
    ClearEntry,
    CloseEntry,
    HoldEntry,
    OutsideFillEntry,
    Record,
    SendingEntry,
    StopClearedEntry,
    StopFiredEntry,
    StrategyOffEntry,
    StrategyOnEntry,
    TakeoverEntry,
    abandonment,
    standing_pulls,
)

from .alarms import PAPER_DIFFERS, PAPER_UNCOMPARED
from .load import NEAR
from .replay import (
    _OUTSIDE,
    CLOCK_UNLISTED,
    FOLDER,
    NO_ANSWER,
    ORDER_FIELDS,
    UNNAMED,
    Compared,
    DecisionCompared,
    Replayed,
    ReplayResult,
    ReplayStage,
    ReplayUnreadable,
    _closes,
    _Comparing,
    _decided,
    _fuller,
    _of,
    _plain,
    _Reads,
    _Shadow,
    _through,
    _verdicts,
)

__all__ = [
    "DecisionEmitted",
    "Emitted",
    "EmittedOrders",
    "PaperReplayStage",
    "emitted_by",
    "halts_of",
]

type _Entries = Sequence[tuple[JournalEntry, Record]]

# The store gives a stored time in whole seconds, so a blob can be this much newer than it says.
_STORED_GRAIN = timedelta(seconds=1)

# How a reason opens where no order differs, and what stands before a halt named beside orders.
# The page reads both, to tell an order's strategy from an id a halt's words hold.
_HALT_ALONE = "no order differs, and "
_BESIDE = ". Beside that, "
_NAMED = re.compile(r"(?:^|; )order (ith-\S+) ")
# Each blob a reason names, whose key holds no quantity. A read of the clock's key names an order.
_BLOB = re.compile(r"\b(?:runs|journal|accounts)/[^\s:,]+")
# The number of a journal's entry, as a halt over the loss stop writes it.
_NUMBERED = re.compile(r"\b(entry|fired) \d+")
_ID = re.compile(r"ith-[A-Za-z0-9_.-]+-[0-9]{8}T[0-9]{6}Z-[0-9]+")


class Emitted(StrEnum):
    """Whether a decision's replay gave its orders."""

    # The replay ran, and `orders` holds what it emitted, which may be none.
    REPLAYED = "replayed"
    # A stage before the send stage halted, so no order could come of it and no replay ran.
    HALTED = "halted"
    # The replay could not read an input, so what it would emit is unknown.
    UNREAD = "unread"


@dataclass(frozen=True)
class DecisionEmitted:
    """One decision's orders as the session's own release gives them, and the caps it read.

    `caps_sha256` names one of `EmittedOrders.caps`, and is `None` where no replay ran. `halts`
    holds each stage the replay halted, with its reason, so a later release's replay can tell a
    halt of its own from one the session's release gives too.
    """

    decision_at: datetime
    end: Emitted
    orders: tuple[OrderIntent, ...]
    caps_sha256: str | None
    halts: tuple[str, ...]


@dataclass(frozen=True)
class EmittedOrders:
    """What the replay of one paper session emitted, for a later release to be compared with.

    `caps` holds the bytes of each caps blob a replay read, because the owner may rewrite
    the blob before the sample ends, and a later replay reads the session's own.
    """

    session: date
    release: str
    caps: tuple[bytes, ...]
    decisions: tuple[DecisionEmitted, ...]


@dataclass(frozen=True)
class _Controls:
    """The controls that stood after some of the journal's entries, each by its entry's number.

    `account` holds the holds and the kill switch's pulls, `stops` the fired
    loss stops and `off` the switch-off of each strategy.
    """

    account: Mapping[int, str]
    stops: Mapping[int, str]
    off: Mapping[str, int]


@dataclass(frozen=True)
class _Standing:
    """The records that stood when paper's send stage ended, by which orders each explains.

    `every` explains each order of the decision's own plan, and `close` each
    order of a `close`, which a fired loss stop does not hold.
    """

    every: str | None
    close: str | None
    off: Mapping[str, str]
    abandoned: frozenset[str]


class _PaperComparing(_Comparing):
    """One comparison of a paper session, judged by its orders."""

    run = "paper"

    def __init__(self, stage: _Reads, decision: StageDecision, report: Progress) -> None:
        super().__init__(stage, decision, report)
        self._emitted: dict[datetime, DecisionEmitted] = {}
        self._caps: dict[str, bytes] = {}

    def emitted(self, session: date, release: str, times: Iterable[datetime]) -> EmittedOrders:
        """What the replay of each decision in `times` emitted, once each was compared."""
        unread = Emitted.UNREAD
        found = [self._emitted.get(at) or DecisionEmitted(at, unread, (), None, ()) for at in times]
        return EmittedOrders(session, release, tuple(self._caps.values()), tuple(found))

    @override
    def _early(self, at: datetime, name: str, reason: str) -> DecisionCompared:
        """A match where paper sent nothing past the halt, which the journal says."""
        self._emitted[at] = DecisionEmitted(at, Emitted.HALTED, (), None, ())
        stage = self._stage
        if stage.store is None or stage.account is None:
            why = (
                f"{name} stored a halt, and this {UNNAMED}, so whether "
                "an order was sent past it cannot be read"
            )
            return DecisionCompared(at, Compared.UNCOMPARED, why)
        paper = self._journal()
        if isinstance(paper, str):
            return DecisionCompared(at, Compared.UNCOMPARED, paper)
        try:
            sent = self._sent(paper.entries, at, self._ended(at))
        except ReplayUnreadable as unread:
            return DecisionCompared(at, Compared.UNCOMPARED, unread.reason)
        if sent:
            why = "; ".join(f"order {one} was sent on paper past a stored halt" for one in sent)
            return DecisionCompared(at, Compared.DIFFERS, f"{why}{_BESIDE}{name} said: {reason}")
        return super()._early(at, name, reason)

    @override
    def _judged(self, at: datetime, shadow: _Shadow, made: Replayed) -> DecisionCompared:
        self.fullest = _fuller(self.fullest, made.used, made.limit)
        stored = self._stored(at, made)
        if isinstance(stored, DecisionCompared):
            return stored
        records = [record for _, record in shadow.entries]
        # A call with no stored answer ends the comparison here, unless it is the replay's send
        # stage asking what paper's halted send never did, whose halts then pair up below.
        self._unanswered(at, stored, records, made)
        ended, through = self._ended(at), _through(shadow, at)
        replayed = self._replayed(made, through)
        send = self._stage.send
        ours = {name: found.halt.reason for name, found in stored.items() if found.halt}
        theirs = {name: halt for name, halt in made.halts if halt is not None}
        emitted = emitted_by(replayed, at)
        if not _halted_alone(made, stored):
            self._keep(at, made, emitted)
        planned, sent = _orders(records, at), self._sent(shadow.entries, at, ended)
        standing = _standing(shadow.entries, at, ended, through)
        closing = {one.client_order_id for e in _closes(replayed, at).values() for one in e.orders}
        # A gate handed a stop refuses rightly, and the halt says which stop. Only the refusal of a
        # gate handed none can be the gate's own fault, or of a close by one handed a fired stop,
        # which lets a close past.
        refused = {
            v.client_order_id
            for v in _verdicts(records, at)
            if v.approved is False
            and (
                v.stop is StopState.ABSENT
                or (v.stop is StopState.FIRED and v.client_order_id in closing)
            )
        }
        passed_over = _past(shadow.entries, sent, _closes(records, at).values())
        errors = [
            said
            for one in sent
            if (said := passed_over.get(one) or _wrong(one, planned, emitted)) is not None
        ]
        # A fired stop halts both send stages once a close has gone, so that halt excuses no close.
        same = send in ours and send in theirs and _alike(ours[send], theirs[send])
        explained: list[str] = []
        for name, one in emitted.items():
            if name in sent:
                continue
            close = name in closing
            why = _why(one, standing, refused, close, send in ours and not (close and same))
            if why is None:
                errors.append(
                    f"order {name} was emitted by the replay and not sent on paper, and no "
                    "record explains it"
                )
            else:
                explained.append(f"order {name} was not sent on paper, which {why} explains")
        alone = [
            f"{name} stored a halt on the replay alone: {halt}"
            for name, halt in theirs.items()
            if name not in ours
        ]
        if errors:
            beside = f"{_BESIDE}{'; '.join(alone)}" if alone else ""
            return DecisionCompared(at, Compared.DIFFERS, f"{'; '.join(errors)}{beside}")
        if alone:
            return DecisionCompared(at, Compared.DIFFERS, f"{_HALT_ALONE}{'; '.join(alone)}")
        halted = [
            f"{name} stored a halt on paper: {halt}"
            for name, halt in ours.items()
            if name not in theirs or _plain(halt) != _plain(theirs[name])
        ]
        if explained:
            beside = f"{_BESIDE}{'; '.join(halted)}" if halted else ""
            return DecisionCompared(at, Compared.EXPLAINED, f"{'; '.join(explained)}{beside}")
        if halted:
            return DecisionCompared(at, Compared.EXPLAINED, f"{_HALT_ALONE}{'; '.join(halted)}")
        if not sent:
            return DecisionCompared(at, Compared.MATCHED, "paper and the replay sent no orders")
        count = f"{len(sent)} order{'' if len(sent) == 1 else 's'}"
        return DecisionCompared(at, Compared.MATCHED, f"paper sent the {count} the replay emitted")

    def _keep(self, at: datetime, made: Replayed, emitted: Mapping[str, OrderIntent]) -> None:
        """Keep what the replay emitted, and the caps blob its folder held."""
        try:
            caps = made.store.get(caps_key(self._stage.account or ""))
        except StoreError:
            # With no caps a later release cannot replay the decision, so it stays unread.
            return
        name = sha256_of(caps)
        self._caps[name] = caps
        orders = tuple(emitted.values())
        self._emitted[at] = DecisionEmitted(at, Emitted.REPLAYED, orders, name, halts_of(made))

    def _ended(self, at: datetime) -> datetime:
        """The last time a record may carry and still count at the decision at `at`."""
        stage = self._stage
        key = result_key(stage.deployment, stage.plan_run, at, stage.send)
        try:
            stored_at = stage.store.head(key).stored_at  # type: ignore[union-attr]
        except StoreError as error:
            why = f"the time {key} was stored could not be read: {type(error).__name__}"
            raise ReplayUnreadable(why) from None
        return stored_at + _STORED_GRAIN + CLOCK_BOUND

    def _sent(self, entries: _Entries, at: datetime, ended: datetime) -> tuple[str, ...]:
        """Each order paper sent at the decision at `at`, in the journal's order.

        A `sending` counts whenever it was journaled, so an order sent after its
        send stage ended is judged too. The session's last decision also takes
        each order under a time the plan does not list, where that time or the
        order's `sending` is of that day. No stage makes one, and no other
        decision would judge it.
        """
        listed = self._stage.decisions
        last = at == max(listed)
        gone = {
            done[0]
            for e, r in entries
            if e.built_at <= ended and (done := abandonment(r)) is not None
        }
        found = []
        for entry, record in entries:
            if not isinstance(record, SendingEntry) or record.client_order_id in gone:
                continue
            strategy, decided, _ = read_order_id(record.client_order_id)
            days = (decided.date(), entry.built_at.date())
            stray = last and at.date() in days and decided not in listed
            if strategy != SUITE and (decided == at or stray):
                found.append(record.client_order_id)
        return tuple(dict.fromkeys(found))


def _orders(records: Sequence[Record], at: datetime) -> dict[str, OrderIntent]:
    """Each order planned at `at`, by its id: the closes' first, then the decision's own."""
    plans = [*_closes(records, at).values(), _decided(records, at)]
    return {one.client_order_id: one for plan in plans if plan is not None for one in plan.orders}


def emitted_by(replayed: Sequence[Record], at: datetime) -> dict[str, OrderIntent]:
    """Each order a replay emitted at `at`, by its id: one it planned and its gate passed."""
    passed = {v.client_order_id for v in _verdicts(replayed, at) if v.approved}
    return {name: one for name, one in _orders(replayed, at).items() if name in passed}


def halts_of(made: Replayed) -> tuple[str, ...]:
    """Each stage a replay halted, with its reason, in the order they ran."""
    return tuple(f"{name}: {halt}" for name, halt in made.halts if halt is not None)


def _halted_alone(made: Replayed, stored: Mapping[str, DecisionResult]) -> bool:
    """Whether a stage halted in the replay and not in the session."""
    return any(
        halt is not None and (name not in stored or stored[name].halt is None)
        for name, halt in made.halts
    )


def _alike(ours: str, theirs: str) -> bool:
    """Whether two halts say the same, the number of an entry aside.

    A record one side alone journaled, such as a `close`, moves each number after it.
    """
    mine, other = (_NUMBERED.sub(r"\1", _plain(said)) for said in (ours, theirs))
    return mine == other


def _wrong(
    name: str, planned: Mapping[str, OrderIntent], emitted: Mapping[str, OrderIntent]
) -> str | None:
    """How an order paper sent differs from the replay's, or `None` where they agree."""
    theirs = emitted.get(name)
    if theirs is None:
        return f"order {name} was sent on paper and the replay did not emit it"
    ours = planned.get(name)
    for field in ORDER_FIELDS:
        mine, other = getattr(ours, field, None), getattr(theirs, field)
        if mine != other:
            return f"order {name} has another {field}: {mine} on paper and {other} on the replay"
    return None


def _controls(entries: Iterable[tuple[int, Record]], *, doubted: bool) -> _Controls:
    """The controls that stand once `entries` are journaled, each entry under its number.

    What ends one is judged by what it names, never by where its entry sits.
    The hold of a blob found with no entry is journaled after the `clear` that
    released it. A second switch-off writes over the first, so the switch-on
    names the second alone, and it ends each one stored no later. `doubted` says
    whether a pull the store's whole seconds leave in doubt reads as standing.
    Each caller takes the reading that pages, so a missing order is explained by
    none and a sent one is an error past it.
    """
    read = list(entries)
    cleared = {record.firing for _, record in read if isinstance(record, ClearEntry)}
    ended = {record.fired for _, record in read if isinstance(record, StopClearedEntry)}
    on: dict[str, datetime] = {}
    for _, record in read:
        if isinstance(record, StrategyOnEntry):
            on[record.strategy] = max(record.stored_at, on.get(record.strategy, record.stored_at))
    account: dict[int, str] = {}
    stops: dict[int, str] = {}
    off: dict[str, int] = {}
    for seq, record in read:
        match record:
            case HoldEntry() if record.firing not in cleared:
                account[seq] = "the hold"
            case StopFiredEntry() if seq not in ended:
                stops[seq] = "the loss stop fired"
            case StrategyOffEntry():
                if record.strategy not in on or record.stored_at > on[record.strategy]:
                    off[record.strategy] = seq
    for seqs in standing_pulls(read, stand_in_doubt=doubted).values():
        account |= dict.fromkeys(seqs, "the kill switch pulled")
    return _Controls(account, stops, off)


def _standing(entries: _Entries, at: datetime, ended: datetime, through: int) -> _Standing:
    """What stood at `ended`, the end of the send stage of the decision at `at`.

    `through` is the last entry the replay started from, so an entry after it
    was journaled from the decision on.
    """
    read = [(entry.seq, record) for entry, record in entries if entry.built_at <= ended]
    controls = _controls(read, doubted=False)
    held = dict(controls.account)
    gone: set[str] = set()
    for seq, record in read:
        if (done := abandonment(record)) is not None and _of(done[0], at):
            gone.add(done[0])
        if seq <= through:
            continue
        match record:
            case TakeoverEntry():
                held[seq] = "the takeover"
            case OutsideFillEntry():
                held[seq] = "the outside fill"
            case _ if isinstance(record, _OUTSIDE):
                held[seq] = "the broker's own record"
    return _Standing(
        every=_first({**held, **controls.stops}),
        close=_first(held),
        off={name: f"{name} switched off at entry {seq}" for name, seq in controls.off.items()},
        abandoned=frozenset(gone),
    )


def _first(held: Mapping[int, str]) -> str | None:
    """The first of `held` to be journaled, in words, or `None` where it holds none."""
    seq = min(held, default=None)
    return None if seq is None else f"{held[seq]} at entry {seq}"


def _past(entries: _Entries, sent: Iterable[str], closes: Iterable[CloseEntry]) -> dict[str, str]:
    """Each order of `sent` that paper sent while a control stood, with what stood.

    The replay can miss one. It reads no blob of a hold, a pull or a switch-off
    the decision did not name, so it emits the order as paper did. The order path
    reads each control before an order's `sending` entry and again after it, so a
    control journaled before that entry and still standing there should have
    stopped the order. A `close` entry's order goes out while its strategy is
    off, and past a fired stop, so neither counts against it.
    """
    closing = {one.client_order_id for close in closes for one in close.orders}
    sending = {r.client_order_id: entry.seq for entry, r in entries if isinstance(r, SendingEntry)}
    found = {}
    for name in sent:
        stood = _controls(((e.seq, r) for e, r in entries if e.seq < sending[name]), doubted=True)
        over = dict(stood.account)
        strategy = read_order_id(name)[0]
        if name not in closing:
            over |= stood.stops
            if strategy in stood.off:
                over[stood.off[strategy]] = f"{strategy} switched off"
        if over:
            first = min(over)
            found[name] = f"order {name} was sent on paper past {over[first]} at entry {first}"
    return found


def _why(
    order: OrderIntent, standing: _Standing, refused: Iterable[str], close: bool, halted: bool
) -> str | None:
    """The record that explains why paper did not send `order`, or `None` where none does."""
    held = standing.close if close else standing.every
    if held is not None:
        return held
    if not close and order.strategy in standing.off:
        return standing.off[order.strategy]
    if order.client_order_id in refused:
        return None
    if order.client_order_id in standing.abandoned:
        return "its abandoned entry"
    return "the halt paper's send stage stored" if halted else None


class PaperReplayStage(ReplayStage):
    """The comparison's stage on paper: paper's rules, and pages that say what to do on paper.

    `ran` gives the strategies each decision of the plan ran, which the found
    error's page names where only a halt differs.
    """

    def __init__(
        self, storage: Storage, *, ran: Mapping[datetime, tuple[str, ...]], **named: Any
    ) -> None:
        super().__init__(storage, **named)
        self._ran = dict(ran)

    @override
    def _comparing(self, decision: StageDecision, report: Progress) -> _Comparing:
        return _PaperComparing(self._reads, decision, report)

    @override
    def _beside(
        self, decision: StageDecision, comparing: _Comparing, session: date, times: list[datetime]
    ) -> tuple[BlobRef, ...]:
        """The orders each replay emitted, which a later release's replay is compared with."""
        assert isinstance(comparing, _PaperComparing)
        found = comparing.emitted(session, self._release, times)
        return (decision.keep(EMITTED_OUTPUT, EmittedOrders, found).ref,)

    @override
    def _halt_words(self, at: datetime, reason: str) -> str:
        key = result_key(self._deployment, self._plan_run, at, self._run.stage)
        return (
            f"the comparison of paper's session with its replay stored a halt at the decision of "
            f"{at:%Y-%m-%dT%H:%M}Z, so no comparison of that session is written and it reads as "
            f"no match. Read {key}"
        )

    @override
    def _full_words(self, session: date, used: int, limit: int) -> str:
        return (
            f"a replay of paper's session of {session.isoformat()} took {used} of its folder's "
            f"{limit} bytes, past {NEAR:.0%}, so plan the replay's folder on a disk-backed mount "
            "of its own before a replay passes the limit and is not compared"
        )

    @override
    def _judgement(self, written: ReplayResult, key: str) -> None:
        day, total = written.session.isoformat(), len(written.decisions)
        missed = [d for d in written.decisions if d.end is Compared.UNCOMPARED]
        if missed:
            first = missed[0]
            alarm = PAPER_UNCOMPARED(
                f"the comparison of paper's session of {day} with its replay did not compare "
                f"{len(missed)} of {total} decisions, so the session does not read as a match. "
                f"The first is the decision of {first.decision_at:%Y-%m-%dT%H:%M}Z, where the "
                f"comparison could not read {_unread(first.why)}. Read {key}",
                scope=f"replay:{day}",
            )
            self._send(alarm, f"replay-uncompared-{day}")
        wrong = [d for d in written.decisions if d.end is Compared.DIFFERS]
        if wrong:
            named = sorted({name for d in wrong for name in self._strategies(d)})
            account = self._reads.account
            alarm = PAPER_DIFFERS(
                f"paper's session of {day} differs from its replay at {len(wrong)} of {total} "
                f"decisions, in {', '.join(named)}. The first is the decision of "
                f"{wrong[0].decision_at:%Y-%m-%dT%H:%M}Z. A session holding the operator's role "
                "next switches off each one `ithildin status` shows on, with `ithildin strategy "
                f"off --account {account} --strategy <s>`, and pulls the kill switch for any "
                f"other. Read {key}",
                scope=f"replay-differs:{day}",
            )
            self._send(alarm, f"replay-differs-{day}")

    def _strategies(self, wrong: DecisionCompared) -> tuple[str, ...]:
        """The strategies whose orders differ, or every one the decision ran where none does."""
        if wrong.why.startswith(_HALT_ALONE):
            return self._ran.get(wrong.decision_at, ())
        orders = wrong.why.partition(_BESIDE)[0]
        return tuple(read_order_id(name)[0] for name in _NAMED.findall(orders))


def _unread(why: str) -> str:
    """What a decision could not read, in words that hold no order id and no quantity.

    A reason can quote a journal's halt, which may hold either, so nothing of it
    is repeated but the key of a blob, with any order id in that key taken out.
    """
    if (blob := _BLOB.search(why)) is not None:
        return _ID.sub("<order>", blob[0])
    if why.startswith("journal "):
        return "the account's journal"
    for words, said in (
        (CLOCK_UNLISTED, "the broker's clock as an order was judged on it"),
        (NO_ANSWER, "the broker's answer to a call the replay made"),
        (UNNAMED, "the replay's settings, since this monitoring worker names no account or folder"),
        (FOLDER, "or write the replay's own folder"),
    ):
        if words in why:
            return said
    return "an input that the file below names"
