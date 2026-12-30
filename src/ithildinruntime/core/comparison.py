"""A finished session's comparison with its replay: what monitoring stores, and how it is read.

`monitoring.replay` makes one. Two readers outside a run ask whether it matched: the promotion
job, of an image before paper takes it, and `ithildin bundle set`, of a strategy bundle. Both read
it here, so neither can call another end a match. The tool may not import monitoring, which is why
the record's types sit here too.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum

from .codec import CodecError, decode
from .keys import output_key, result_key
from .names import REPLAY_OUTPUT, REPLAY_STAGE
from .records import DecisionResult, Plan
from .storage import decode_output, sha256_of

__all__ = [
    "Compared",
    "DecisionCompared",
    "NoComparison",
    "ReplayResult",
    "comparison_ends",
    "matched",
    "stored_comparison",
]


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


_MATCHES = frozenset({Compared.MATCHED, Compared.EXPLAINED})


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
        return bool(self.decisions) and all(d.end in _MATCHES for d in self.decisions)


class NoComparison(Exception):
    """A session that stored no comparison a reader can take, with why."""


def stored_comparison(
    read: Callable[[str, str], bytes | None], deployment: str, plan: Plan
) -> ReplayResult:
    """The session's comparison, found through the result of its plan's last decision.

    `read` gives the bytes at a key, or `None`, and raises as its caller wants where the store
    does not answer. It takes the key and what the key holds, for the caller's words. A result of
    another format raises `CodecError`.
    """
    run, where = plan.run, f"{deployment}'s session {plan.run}"
    last = max(d.at for d in plan.decisions)
    data = read(result_key(deployment, run, last, REPLAY_STAGE), f"{where}'s comparison result")
    result = None if data is None else decode(data, DecisionResult)
    if result is None or result.halt is not None:
        raise NoComparison(f"{where} stored no comparison with a replay")
    want = output_key(deployment, run, last, REPLAY_STAGE, REPLAY_OUTPUT)
    refs = [ref for ref in result.outputs if ref.key == want]
    if len(refs) != 1:
        raise NoComparison(f"{where}'s comparison result lists no comparison")
    data = read(want, f"{where}'s comparison")
    if data is None or sha256_of(data) != refs[0].sha256:
        raise NoComparison(
            f"{where}'s comparison is missing or holds other bytes than its result names"
        )
    try:
        file = decode_output(data, ReplayResult)
    except CodecError:
        raise NoComparison(f"{where}'s comparison is not one this checkout reads") from None
    if len(file.entries) != 1:
        raise NoComparison(f"{where}'s comparison holds {len(file.entries)} entries, not one")
    return file.entries[0]


def comparison_ends(replay: ReplayResult) -> dict[datetime, list[Compared]]:
    """How each decision the comparison names ended, once for each entry it holds."""
    ends: dict[datetime, list[Compared]] = {}
    for one in replay.decisions:
        ends.setdefault(one.decision_at, []).append(one.end)
    return ends


def matched(plan: Plan, replay: ReplayResult) -> bool:
    """Whether the comparison matches or explains each decision of the plan, and names no other."""
    ends = comparison_ends(replay)
    return set(ends) == {d.at for d in plan.decisions} and all(
        _MATCHES.issuperset(one) for one in ends.values()
    )
