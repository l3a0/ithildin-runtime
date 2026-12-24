"""An order's moves from state to state, in one table.

docs/architecture/06-runtime.md's `## The life of an order` draws it. A move
the table does not hold halts, and no branch treats an unnamed case as the
default, as docs/design.md's `### The code holds its own rules, and every check
runs in production` asks.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, time, timedelta
from enum import StrEnum
from types import MappingProxyType

from ithildinruntime.core import (
    CLOCK_BOUND,
    Halt,
    OrderIntent,
    OrderRecord,
    OrderState,
    TimeInForce,
    load_sessions,
    read_order_id,
)

__all__ = [
    "DOUBTFUL",
    "ENDED",
    "MOVES",
    "NOT_SENT",
    "OPEN",
    "Move",
    "lost_from",
    "moved",
    "row_cancelled",
]


class Move(StrEnum):
    """What an entry does to an order: its kind, or one of a kind's two outcomes."""

    INTENT = "an intent"
    APPROVED = "an approved verdict"
    REFUSED = "a refused verdict"
    ABANDONED = "an abandoned"
    SENDING = "a sending"
    ACK = "an ack"
    REJECTED = "a rejected"
    IN_DOUBT = "an in_doubt"
    PART_FILL = "a fill"
    LAST_FILL = "a fill of the rest"
    EXPIRED = "an expired"
    LOST = "a lost"
    CANCEL = "a cancel"
    CANCEL_AGAIN = "a cancel of an order whose cancel is pending"
    CANCELLED = "a cancelled"
    CANCEL_REFUSED = "a cancel_refused"
    CANCEL_REFUSED_AFTER_FILL = "a cancel_refused of an order part filled"
    CANCEL_ANSWER = "a cancel_answer"
    ROW_CANCEL = "a row_cancel"


_S = OrderState
_TABLE: tuple[tuple[Move, tuple[OrderState | None, ...], OrderState], ...] = (
    (Move.INTENT, (None,), _S.INTENDED),
    (Move.APPROVED, (_S.INTENDED,), _S.APPROVED),
    (Move.REFUSED, (_S.INTENDED,), _S.REFUSED),
    (Move.ABANDONED, (_S.INTENDED, _S.APPROVED, _S.SENDING), _S.ABANDONED),
    (Move.SENDING, (_S.APPROVED,), _S.SENDING),
    (Move.ACK, (_S.SENDING, _S.IN_DOUBT), _S.ACKNOWLEDGED),
    (Move.REJECTED, (_S.SENDING, _S.ACKNOWLEDGED), _S.REJECTED),
    (Move.IN_DOUBT, (_S.SENDING, _S.IN_DOUBT), _S.IN_DOUBT),
    # The kill switch's cancel by the broker's id of a row a list returned. The row is not the
    # order's acknowledgment, so it stays in doubt, blocked and counted, until a lookup settles it.
    (Move.ROW_CANCEL, (_S.IN_DOUBT,), _S.IN_DOUBT),
    (Move.PART_FILL, (_S.ACKNOWLEDGED, _S.PARTLY_FILLED), _S.PARTLY_FILLED),
    # A part fill while a cancel is pending keeps the cancel's state, so its deadline watches on.
    (Move.PART_FILL, (_S.CANCEL_SENT,), _S.CANCEL_SENT),
    (Move.LAST_FILL, (_S.ACKNOWLEDGED, _S.PARTLY_FILLED, _S.CANCEL_SENT), _S.FILLED),
    (Move.EXPIRED, (_S.ACKNOWLEDGED, _S.PARTLY_FILLED, _S.CANCEL_SENT), _S.EXPIRED),
    (Move.LOST, (_S.IN_DOUBT,), _S.LOST),
    (Move.CANCEL, (_S.ACKNOWLEDGED, _S.PARTLY_FILLED), _S.CANCEL_SENT),
    # The kill switch's repeat of a cancel whose answer was lost, once its lookup shows the order
    # working. The fold takes it only on the conditions `journal/book.py`'s `_cancel` states.
    (Move.CANCEL_AGAIN, (_S.CANCEL_SENT,), _S.CANCEL_SENT),
    (Move.CANCELLED, (_S.CANCEL_SENT,), _S.CANCELLED),
    # A refused cancel returns the order to the state its own fills say, never the copy's.
    (Move.CANCEL_REFUSED, (_S.CANCEL_SENT,), _S.ACKNOWLEDGED),
    (Move.CANCEL_REFUSED_AFTER_FILL, (_S.CANCEL_SENT,), _S.PARTLY_FILLED),
    # An answer that settles nothing: lost, pending, cut, not sent, or one that contradicts.
    (Move.CANCEL_ANSWER, (_S.CANCEL_SENT,), _S.CANCEL_SENT),
)
MOVES: Mapping[tuple[Move, OrderState | None], OrderState] = MappingProxyType(
    {(move, start): end for move, starts, end in _TABLE for start in starts}
)

# An order in one of these states is in the book, at its unfilled remainder.
OPEN = frozenset(
    {_S.APPROVED, _S.SENDING, _S.IN_DOUBT, _S.ACKNOWLEDGED, _S.PARTLY_FILLED, _S.CANCEL_SENT}
)
# An order in one of these may or may not be with the broker.
DOUBTFUL = frozenset({_S.SENDING, _S.IN_DOUBT})
# An order in one of these has no `sending`, so nothing of it can have left.
NOT_SENT = frozenset({_S.INTENDED, _S.APPROVED})
# No entry moves an order out of one of these.
# A `Lost` order is one the platform stopped waiting for, so its sending is unproved.
ENDED = frozenset(
    {_S.REFUSED, _S.ABANDONED, _S.FILLED, _S.REJECTED, _S.EXPIRED, _S.LOST, _S.CANCELLED}
)


def moved(seq: int, name: str, move: Move, state: OrderState | None) -> OrderState:
    """The state entry `seq` leaves an order in, or a halt where the table holds no such move."""
    end = MOVES.get((move, state))
    if end is None:
        stands = "has no entry" if state is None else f"is {state.value}"
        raise Halt(f"entry {seq} is {move.value} of the order {name}, which {stands}")
    return end


def lost_from(intent: OrderIntent) -> datetime:
    """The earliest time a whole order list asked for can show an order in doubt `Lost`.

    The fold gives up no order on a list asked for before it, because a request
    sent just before a crash can still arrive. It reads the session the order
    was planned in and no later one, so a session the calendar drops after an
    entry was journaled never moves the bound under it.

    - A closing-auction order is over at its session's close. Its bound is that
      close plus twice the clock's bound, since the broker's clock and the
      platform's can each be off by the bound.
    - An order for the day has midnight in New York at the end of its session's
      day. Its session's offset from UTC still holds then, because New York
      changes its clocks on a Sunday and every session is on a weekday.
    """
    _, decided, _ = read_order_id(intent.client_order_id)
    session = load_sessions().opened_by(decided)
    match intent.time_in_force:
        case TimeInForce.CLS:
            return session.close + 2 * CLOCK_BOUND
        case TimeInForce.DAY:
            midnight = datetime.combine(session.day + timedelta(days=1), time(), UTC)
            return midnight - session.utc_offset
        case other:
            raise Halt(f"no rule says when an order that stands for {other!r} is given up as lost")


def row_cancelled(order: OrderRecord) -> int | None:
    """The number of the first `row_cancel` that names an order in doubt, or `None` with none.

    The kill switch's pass journals one for a row of the order that a broker's
    list returned. So the broker had the order, and no later list that leaves it
    out gives it up. The fold and settle both read this.
    """
    return next((entry.seq for entry in order.entries if entry.kind == "row_cancel"), None)
