"""What a new release's replay of an open sample's sessions leaves, and where.

docs/design.md's `### A strategy is judged over a sample, and runs unchanged through it` says
why the sample needs it.
Monitoring's overnight job, `monitoring/release_replay.py`, writes every record here, under
`runs/<deployment>/<the sample's first run>/monitoring/replays/<registration>/`, which its role
writes and the supervisor's reads. Three kinds of record sit there.

1. `<release>/<session>.json` is a `SessionReplayed`: one session run again under one release,
   and how the strategy's orders compared with the ones the session's own release gives. One
   that could not read an input this time sits at `<release>/unread/<night>/<session>.json`
   instead, so the next night runs that session again.
2. `differs/<release>.json` is a `ReleaseDiffers`, which says a release changed an order. The
   supervisor lists this folder, and ends the sample once it has run a decision on the release.
3. `settled/<last session>/<release>.json` is a `ReplaysSettled`: one release gives the recorded
   orders of every session of the sample through that one. The sample's verdict reads it, since
   one release then explains the whole sample, whichever releases ran it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum

__all__ = [
    "RELEASE_REPLAY_FORMAT",
    "DecisionReplayed",
    "DecisionReplay",
    "ReleaseDiffers",
    "ReplaysSettled",
    "SessionReplayed",
]

RELEASE_REPLAY_FORMAT = 1


class DecisionReplay(StrEnum):
    """How one decision's orders under a new release compared with the recorded ones."""

    EQUAL = "equal"
    DIFFERS = "differs"
    # A stage before the send stage halted, so the session's own release gave no order and no
    # replay ran. It is no evidence.
    HALTED = "halted"
    # An input could not be read, or a stage halted under this release alone, so nothing is known.
    # It never reads as equal.
    UNREAD = "unread"
    # The session's own comparison stored no orders for it, which no later release can mend.
    UNRECORDED = "unrecorded"


@dataclass(frozen=True)
class DecisionReplayed:
    """One decision, with how many of the strategy's orders were compared, and why it ended so."""

    decision_at: datetime
    end: DecisionReplay
    orders: int
    why: str


@dataclass(frozen=True)
class SessionReplayed:
    """One session of a sample, run again under `release`.

    `ran` is the release the session ran on, whose orders are the ones compared with. `seconds`
    is how long it took on the monotonic clock, which the job's written time limit adds up.
    """

    format: int
    account: str
    registration: str
    strategy: str
    session: date
    ran: str
    release: str
    at: datetime
    seconds: int
    decisions: tuple[DecisionReplayed, ...]

    @property
    def orders(self) -> int:
        """How many of the strategy's orders were compared and found equal."""
        return sum(one.orders for one in self.decisions if one.end is DecisionReplay.EQUAL)

    def ending(self, *ends: DecisionReplay) -> tuple[DecisionReplayed, ...]:
        """Each decision that ended as one of `ends`."""
        return tuple(one for one in self.decisions if one.end in ends)


@dataclass(frozen=True)
class ReleaseDiffers:
    """A release that gives another order than one a session of the sample recorded.

    `session` is the first session found to differ and `ran` the release it ran on.
    """

    format: int
    account: str
    registration: str
    strategy: str
    release: str
    session: date
    ran: str
    at: datetime


@dataclass(frozen=True)
class ReplaysSettled:
    """One release gives the recorded orders of every session of the sample through `through`.

    `ran` names each other release a session ran on, `sessions` counts the sessions, `replayed`
    those run again under `release`, and `orders` the orders compared, which is never zero where
    any session was run again.
    """

    format: int
    account: str
    registration: str
    strategy: str
    release: str
    ran: tuple[str, ...]
    through: date
    sessions: int
    replayed: int
    orders: int
    at: datetime
