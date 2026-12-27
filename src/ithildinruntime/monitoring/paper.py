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
   the send result, plus `CLOCK_BOUND`, the second by which the VM's clock may
   differ from the store's.
2. **An order the replay emitted** is one it planned and its gate passed.
3. **A found error** is any of four things, and the decision then `differs`.
   1. Paper sent an order the replay did not emit, whatever record stands.
   2. Both hold an order, and it differs in a field, whatever record stands.
   3. The replay emitted an order paper did not send, and no record below
      explains that order.
   4. A stage halted on the replay alone.
4. **A record explains a missing order** only where it stood at the end of the
   send stage. A later record does not count, and a later clear erases none.
   1. A `hold`, a kill switch pull or a fired loss stop explains every order of
      the decision.
   2. A `strategy_off` explains that strategy's orders, other than those of a
      `close`, which goes out only while the strategy is off.
   3. A takeover, an order, fill or record of the broker's the journal keeps
      unmatched, or an `outside_fill`, journaled from the decision on, explains
      every order of the decision.
   4. An `abandoned` entry explains its order, and a halt of paper's send stage
      explains every order, unless a `verdict` refused the order. A refusal
      leaves its partners an `abandoned` and the stage a halt, so without that
      exception a gate that wrongly refuses on paper would explain itself.
5. **A halt on paper with no order that differs is no error**, since a broker's
   fault can halt a send. The decision is `explained`, its reason names the
   halt, and the halt pages by itself.
6. **Where a stage before the send stage halted**, neither side should hold an
   order, so the decision is a match with no replay, as on shadow. The journal
   is read first all the same, and an order sent past that halt is a found
   error.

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
from datetime import date, datetime
from typing import Any, override

from ithildinruntime.core import (
    CLOCK_BOUND,
    SUITE,
    JournalEntry,
    OrderIntent,
    Progress,
    StageDecision,
    Storage,
    StoreError,
    read_order_id,
    result_key,
)
from ithildinruntime.journal import (
    AbandonedEntry,
    ClearEntry,
    HoldEntry,
    OutsideFillEntry,
    Record,
    SendingEntry,
    StopClearedEntry,
    StopFiredEntry,
    StrategyOffEntry,
    StrategyOnEntry,
    TakeoverEntry,
    standing_pulls,
)

from .alarms import PAPER_DIFFERS, PAPER_UNCOMPARED
from .load import NEAR
from .replay import (
    _OUTSIDE,
    ORDER_FIELDS,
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
    _Shadow,
    _through,
    _verdicts,
)

__all__ = ["PaperReplayStage"]

type _Entries = Sequence[tuple[JournalEntry, Record]]

# How a reason opens where no order differs, and what stands before a halt named beside orders.
# The page reads both, to tell an order's strategy from an id a halt's words hold.
_HALT_ALONE = "no order differs, and "
_BESIDE = ". Beside that, "
_NAMED = re.compile(r"(?:^|; )order (ith-\S+) ")
# Each blob a reason names, whose key holds no quantity. A read of the clock's key names an order.
_BLOB = re.compile(r"\b(?:runs|journal|accounts)/[^\s:,]+")
_ID = re.compile(r"ith-[A-Za-z0-9_.-]+-[0-9]{8}T[0-9]{6}Z-[0-9]+")


@dataclass(frozen=True)
class _Standing:
    """The records that stood when paper's send stage ended, by which orders each explains."""

    every: str | None
    off: Mapping[str, str]
    abandoned: frozenset[str]


class _PaperComparing(_Comparing):
    """One comparison of a paper session, judged by its orders."""

    run = "paper"

    @override
    def _early(self, at: datetime, name: str, reason: str) -> DecisionCompared:
        """A match where paper sent nothing past the halt, which the journal says."""
        stage = self._stage
        if stage.store is None or stage.account is None:
            why = (
                f"{name} stored a halt, and this monitoring worker names no account, so whether "
                "an order was sent past it cannot be read"
            )
            return DecisionCompared(at, Compared.UNCOMPARED, why)
        paper = self._journal()
        if isinstance(paper, str):
            return DecisionCompared(at, Compared.UNCOMPARED, paper)
        try:
            sent = _sent(paper.entries, at, self._ended(at))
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
        passed = {v.client_order_id for v in _verdicts(replayed, at) if v.approved}
        emitted = {name: one for name, one in _orders(replayed, at).items() if name in passed}
        planned, sent = _orders(records, at), _sent(shadow.entries, at, ended)
        refused = {v.client_order_id for v in _verdicts(records, at) if v.approved is False}
        standing = _standing(shadow.entries, at, ended, through)
        closing = {one.client_order_id for e in _closes(replayed, at).values() for one in e.orders}
        errors = [said for one in sent if (said := _wrong(one, planned, emitted)) is not None]
        explained: list[str] = []
        for name, one in emitted.items():
            if name in sent:
                continue
            why = _why(one, standing, refused, name in closing, send in ours)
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

    def _ended(self, at: datetime) -> datetime:
        """The last time a record may carry and still count at the decision at `at`."""
        stage = self._stage
        key = result_key(stage.deployment, stage.plan_run, at, stage.send)
        try:
            return stage.store.head(key).stored_at + CLOCK_BOUND  # type: ignore[union-attr]
        except StoreError as error:
            why = f"the time {key} was stored could not be read: {type(error).__name__}"
            raise ReplayUnreadable(why) from None


def _orders(records: Sequence[Record], at: datetime) -> dict[str, OrderIntent]:
    """Each order planned at `at`, by its id: the closes' first, then the decision's own."""
    plans = [*_closes(records, at).values(), _decided(records, at)]
    return {one.client_order_id: one for plan in plans if plan is not None for one in plan.orders}


def _sent(entries: _Entries, at: datetime, ended: datetime) -> tuple[str, ...]:
    """Each order of the decision at `at` paper sent, in the journal's order.

    A `sending` counts whenever it was journaled, so an order sent after its
    send stage ended is judged too.
    """
    gone = {
        r.client_order_id
        for e, r in entries
        if isinstance(r, AbandonedEntry) and e.built_at <= ended
    }
    found = [r.client_order_id for _, r in entries if isinstance(r, SendingEntry)]
    return tuple(dict.fromkeys(one for one in found if _mine(one, at) and one not in gone))


def _mine(client_order_id: str, at: datetime) -> bool:
    """Whether an order is a strategy's at the decision at `at`, and no contract suite's."""
    return _of(client_order_id, at) and read_order_id(client_order_id)[0] != SUITE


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


def _standing(entries: _Entries, at: datetime, ended: datetime, through: int) -> _Standing:
    """What stood at `ended`, the end of the send stage of the decision at `at`.

    `through` is the last entry the replay started from, so an entry after it
    was journaled from the decision on.
    """
    read = [(entry.seq, record) for entry, record in entries if entry.built_at <= ended]
    held: dict[int, str] = {}
    firing: dict[str, int] = {}
    off: dict[tuple[str, str], int] = {}
    gone: set[str] = set()
    for seq, record in read:
        match record:
            case HoldEntry():
                firing.setdefault(record.firing, seq)
            case ClearEntry():
                firing.pop(record.firing, None)
            case StrategyOffEntry():
                off[(record.strategy, record.off)] = seq
            case StrategyOnEntry():
                off.pop((record.strategy, record.off), None)
            case StopFiredEntry():
                held[seq] = "the loss stop fired"
            case StopClearedEntry():
                held.pop(record.fired, None)
            case AbandonedEntry() if _of(record.client_order_id, at):
                gone.add(record.client_order_id)
            case TakeoverEntry() if seq > through:
                held[seq] = "the takeover"
            case OutsideFillEntry() if seq > through:
                held[seq] = "the outside fill"
            case _ if isinstance(record, _OUTSIDE) and seq > through:
                held[seq] = "the broker's own record"
    held |= dict.fromkeys(firing.values(), "the hold")
    pulls = standing_pulls(read, stand_in_doubt=False).values()
    held |= {seq: "the kill switch pulled" for seqs in pulls for seq in seqs}
    first = min(held, default=None)
    return _Standing(
        every=None if first is None else f"{held[first]} at entry {first}",
        off={name: f"{name} switched off at entry {seq}" for (name, _), seq in off.items()},
        abandoned=frozenset(gone),
    )


def _why(
    order: OrderIntent, standing: _Standing, refused: Iterable[str], close: bool, halted: bool
) -> str | None:
    """The record that explains why paper did not send `order`, or `None` where none does."""
    if standing.every is not None:
        return standing.every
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
                "switches each strategy off next, with `ithildin strategy off --account "
                f"{account} --strategy <s>`. Read {key}",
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
    if "broker's clock" in why:
        return "the broker's clock as an order was judged on it"
    if "stored no answer" in why:
        return "the broker's answer to a call the replay made"
    if "folder" in why:
        return "or write the replay's own folder"
    return "an input that the file below names"
