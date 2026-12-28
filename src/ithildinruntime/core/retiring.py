"""Where the retiring check stands with the sample it judges for each strategy.

The supervisor's retiring check compares a strategy's fall with the limit its
registration names, once for each session. docs/architecture/06-runtime.md's
`#### The retiring check` says how. What it found goes in the `retiring` text of
the `MatchRecord` it shares with the outcome match, as one `RetiringRecord` in
canonical JSON. A field of its own would fail an older release's strict read of
that record, so a rollback would stop the match, while the older release reads the
text as it is. A text that is no such JSON, such as one an older release wrote,
reads as a check with no place to go on from.

`RETIRING_MISSES` is how many sessions in a row the check may fail to measure
before it halts the strategy. Two is the least that lets one refused quote halt
nothing. A change to it is a change to a limit.

Three words name what the check does in a halt's key or in a `sample_ended` entry.

1. `RETIRED` is the cause of the halt at the limit, and of the end it makes.
   `RETIRED_STANDS` says what ends that halt.
2. `UNMEASURED` is the cause of the halt after `RETIRING_MISSES`.
3. `REGISTRATION_LOST` is the cause of the halt on a registration that is
   missing, or is not the one the opening names.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date

from .codec import CodecError, decode, encode
from .records import Money, _Record

__all__ = [
    "REGISTRATION_LOST",
    "RETIRED",
    "RETIRED_HOLDS_NO_CLOSE",
    "RETIRED_STANDS",
    "RETIRING_FORMAT",
    "RETIRING_MISSES",
    "UNMEASURED",
    "RetiringRecord",
    "SampleState",
    "is_retired_firing",
    "read_retiring",
    "retiring_text",
]

RETIRING_FORMAT = 1
RETIRING_MISSES = 2
RETIRED = "retired"
UNMEASURED = "retiring_unmeasured"
REGISTRATION_LOST = "registration_lost"
RETIRED_HOLDS_NO_CLOSE = "This halt holds no order of a close after a broker's own trade"
# What ends a retired strategy's halt, as each command that shows one says.
RETIRED_STANDS = (
    "it lost what its registration allows, so no person's clear ends its halt. Only a sample "
    "opened under a newer registration does, and the supervisor journals the clear at the start of "
    "that sample's first session. Where the account asks for the owner's release, the owner runs "
    f"`ithildin halt clear` after that. {RETIRED_HOLDS_NO_CLOSE}"
)
# How the name of a retired strategy's halt starts, as `keys.strategy_halt_key` builds it for the
# supervisor.
_RETIRED = f"supervisor-{RETIRED}-"


@dataclass(frozen=True)
class SampleState(_Record):
    """Where the check stands with the sample it judged last for a strategy, ended or not.

    - `opened` is the number of its `sample_opened` entry, and `registration` its
      registration's name.
    - `judged` is the last session judged, and `measured` the last whose result was
      worked out. `unmeasured` counts the sessions in a row it was not, up to
      `judged`, and `why` says why the last was not.
    - `fall` is how far the net result stood below its peak at `measured`, and
      `limit` the fall that retires the strategy. `booked` is what the broker's own
      records moved over the span, by kind, which the fall leaves out.
    - `trades` counts the positions closed since the opening that had a fill,
      `decided` the sessions the strategy decided in, and `sessions` every session
      of the span. `None` is a count the journal could not give.
    - `counted_in`, `registered`, `most_trades` and `longest_sessions` are the
      registration's bounds on them, or `None` while it cannot be read.
    - `retired` says the strategy's retiring has paged, `paged` numbers the
      `sample_ended` entry that has, and `lost` is the run a lost registration last
      halted the strategy in.
    """

    strategy: str
    registration: str
    opened: int
    judged: date | None = None
    measured: date | None = None
    unmeasured: int = 0
    why: str = ""
    fall: Money | None = None
    limit: Money | None = None
    booked: Mapping[str, Money] | None = None
    trades: int | None = None
    decided: int | None = None
    sessions: int = 0
    counted_in: str | None = None
    registered: int | None = None
    most_trades: int | None = None
    longest_sessions: int | None = None
    retired: bool = False
    paged: int | None = None
    lost: str | None = None


@dataclass(frozen=True)
class RetiringRecord(_Record):
    """What the check's text in a `MatchRecord` holds: one state for each strategy with a sample."""

    format: int
    samples: tuple[SampleState, ...]


def retiring_text(states: tuple[SampleState, ...]) -> str:
    """The text a `MatchRecord` keeps for `states`, in order of strategy."""
    ordered = tuple(sorted(states, key=lambda state: state.strategy))
    return encode(RetiringRecord(RETIRING_FORMAT, ordered)).decode("utf-8")


def read_retiring(text: str) -> tuple[SampleState, ...]:
    """The states a `MatchRecord`'s text holds, or none where it is no record this release reads."""
    try:
        record = decode(text.encode("utf-8"), RetiringRecord)
    except (CodecError, ValueError):
        return ()
    return record.samples if record.format == RETIRING_FORMAT else ()


def is_retired_firing(firing: str) -> bool:
    """Whether a strategy halt's id, `<strategy>/<name>`, is one the retiring check raised at its
    limit, which only the first session of a newer registration's sample ends."""
    return firing.rpartition("/")[2].startswith(_RETIRED)
