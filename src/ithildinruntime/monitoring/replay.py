"""The comparison of each shadow session's orders with a replay of the same day.

07-deployment.md's rule that shadow is healthy on a digest only when every
decision's orders on it match what a replay of the same day emits needs a
result each session, which paper's promotion job reads. Monitoring's stage
pings the dead-man check at each decision, and a replay that runs a session's
stages again must not hold that ping back, so the comparison is a stage of its
own, `monitoring/replay`, in a row that reads the send stage. Its handler works
in this order.

1. A decision that is not its session's last in the plan stores an empty
   result, as the daily report does, so the supervisor's stop waits for the
   comparison as it waits for the report.
2. At the session's last decision it compares every decision of that session,
   from the results the run stored.
   - A decision where the send stage halted and an input of it stored a halt
     is a match. The send stage plans only once it has read every input, and
     reading a halted one halts it, so neither the run nor a replay of it holds
     an order, and that input's halt explains the decision.
   - Every other decision is not compared, and neither is one whose results it
     cannot read. The replay that runs a decision's stages again on its recorded
     inputs is #390's, so a decision whose send stage read every input may have
     planned orders, and nothing yet compares them. A decision not compared
     never reads as a match.
3. It writes the result, created once, so a redelivered event or a second
   attempt finds the first one's and writes nothing new.
4. It pages, once per session, each decision not compared and a comparison
   slower than its bound, and its own halt, since monitoring's stage never
   reads this row's result.

Only shadow compares. A backtest is its own replay, and paper's comparison,
whose found error switches a strategy off, is #57's, so in every other mode the
row stores an empty result at every decision and compares nothing.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Protocol

from ithildinruntime.core import (
    REPLAY_OUTPUT,
    BlobRef,
    DecisionResult,
    Halt,
    Progress,
    StageDecision,
    StageKind,
    StageRun,
    Storage,
    encode,
    load_sessions,
    page_claim_key,
    result_key,
    sha256_of,
)

from .alarms import REPLAY_HALT, REPLAY_SLOW, REPLAY_UNCOMPARED
from .pages import Pages
from .stage import halt_digest

__all__ = ["Compared", "DecisionCompared", "ReplayResult", "ReplayStage"]

_FORMAT = 1
# The issue that holds the replay which runs a decision's stages again.
_REPLAY = "#390"


class _Item(Protocol):
    decision_at: datetime


class Compared(StrEnum):
    """How one decision's orders compared with the replay's."""

    # Both sides hold the same orders, none included.
    MATCHED = "matched"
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
      promotion counts the result toward that digest alone.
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
        """Whether every decision of the session matched, which a session of none does not."""
        return bool(self.decisions) and all(d.end is Compared.MATCHED for d in self.decisions)


class ReplayStage:
    """The handler the receive loop calls for the comparison.

    `decisions` is every decision time of the plan, which tells a session's last
    decision from the others. An empty one makes every decision its session's
    last. `send` is the send stage's name and `send_inputs` the stages its row
    reads. `slow_after` is how long a comparison may take before it pages, `now`
    reads the wall clock and `monotonic` the clock its time is measured on.
    `compares` is true on shadow alone.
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
    ) -> None:
        self._storage = storage
        self._pages = pages
        self._decisions = tuple(decisions)
        self._send = send
        self._send_inputs = tuple(send_inputs)
        self._deployment = deployment
        self._plan_run = run
        self._release = release
        self._now = now
        self._monotonic = monotonic
        self._slow_after = slow_after
        self._compares = compares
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
            compared = tuple(self._compared(decision, d) for d in (mine or [at]))
            seconds = math.ceil(self._monotonic() - began)
            found = ReplayResult(
                session.day, self._release, started, self._now(), seconds, 0, compared
            )
            # A result an earlier attempt stored stands, and its findings are the ones paged.
            kept = decision.keep(REPLAY_OUTPUT, ReplayResult, found)
            written, ref = kept.entry, kept.ref
        except Halt as halt:
            # Monitoring's stage never reads this row's result, so its halt pages here.
            alarm = REPLAY_HALT(
                f"the comparison with the replay stored a halt at the decision of "
                f"{at:%Y-%m-%dT%H:%M}Z, so no comparison of that session is written and "
                f"paper's promotion counts none of it: {halt.reason}",
                scope=f"replay:{halt_digest(halt.reason)}",
            )
            name = f"replay-halt-{halt_digest(halt.reason)}"
            self._pages.page(alarm, page_claim_key(self._deployment, self._plan_run, name))
            return decision.halted(halt)
        self._page(written)
        return decision.done(ref)

    def _page(self, written: ReplayResult) -> None:
        day = written.session.isoformat()
        missed = [d for d in written.decisions if d.end is Compared.UNCOMPARED]
        if missed:
            first = missed[0]
            alarm = REPLAY_UNCOMPARED(
                f"the comparison with the replay of {day} did not compare {len(missed)} of "
                f"{len(written.decisions)} decisions, so paper's promotion counts none of that "
                f"session. The first, at {first.decision_at:%Y-%m-%dT%H:%M}Z: {first.why}",
                scope=f"replay:{day}",
            )
            claim = page_claim_key(self._deployment, self._plan_run, f"replay-uncompared-{day}")
            self._pages.page(alarm, claim)
        # A whole-second bound, so a time rounded up passes it exactly when the time does.
        if written.seconds > int(self._slow_after.total_seconds()):
            alarm = REPLAY_SLOW(
                f"the comparison with the replay of {day} took {written.seconds} "
                f"seconds over {written.replayed} decisions replayed, past its bound of "
                f"{self._slow_after.total_seconds():.0f}, half the time from the close to the "
                "supervisor's stall, so plan replaying each decision in a row of its own",
                scope=f"replay-slow:{day}",
            )
            claim = page_claim_key(self._deployment, self._plan_run, f"replay-slow-{day}")
            self._pages.page(alarm, claim)

    def _compared(self, decision: StageDecision, at: datetime) -> DecisionCompared:
        """One decision's comparison, from the send stage's result and its inputs'."""
        send = self._read(decision, at, self._send)
        if isinstance(send, DecisionCompared):
            return send
        if send.halt is not None:
            for stage in self._send_inputs:
                found = self._read(decision, at, stage)
                if isinstance(found, DecisionCompared):
                    return found
                if found.halt is not None:
                    why = (
                        f"no orders on either side, because {stage} stored a halt and "
                        f"{self._send} plans nothing past it: {found.halt.reason}"
                    )
                    return DecisionCompared(at, Compared.MATCHED, why)
        why = (
            f"{self._send} read every input, so it may have planned orders, and the replay "
            f"that compares them is {_REPLAY}'s and not built yet"
        )
        return DecisionCompared(at, Compared.UNCOMPARED, why)

    def _read(
        self, decision: StageDecision, at: datetime, stage: str
    ) -> DecisionResult | DecisionCompared:
        """`stage`'s result at `at`, or the comparison it ends where it cannot be read."""
        key = result_key(self._deployment, self._plan_run, at, stage)
        try:
            found = self._storage.read_result(key, at)
        except Halt as halt:
            return DecisionCompared(at, Compared.UNCOMPARED, halt.reason)
        if found is None:
            return DecisionCompared(at, Compared.UNCOMPARED, f"{key} is not stored")
        decision.names(BlobRef(key, sha256_of(encode(found))))
        return found
