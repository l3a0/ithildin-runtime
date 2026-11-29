"""The supervisor's deadlines: an order in doubt or an unsettled cancel, the stop, and a stall.

#147 item 6 says an order in doubt halts the run past the smaller of 30 minutes
and the time left to the cancel cutoff, and that a supervisor deadline enforces
it. halts-and-drills.md's `### How a drill counts toward a gate` sets each such
deadline beside the heartbeat's grace period, which has to exceed them, so the
dead-man check #201 builds fires only once a deadline has had its chance.

1. **An order is in doubt** while the journal shows it `Sending` or `InDoubt`,
   the states `journal.DOUBTFUL` names. Its deadline counts from its `sending`
   entry, `sent_at`, and is the earlier of 30 minutes later and the cancel
   cutoff of its own decision's session, `core.CANCEL_CUTOFF` minutes before
   that session's close. The cutoff comes from `core` and not from an account's
   caps, so a caps blob that is missing or unreadable cannot move it. An order
   with no `sent_at` counts from its decision. Only a time strictly past the
   deadline halts, since the rule says "past".
   An order whose cancel is unsettled, `CancelSent`, has a deadline of its own
   in the same pair of functions. It counts from its first `cancel` entry,
   `cancel_at`, never from `sent_at`, and is the earlier of `CANCEL_LIMIT` later
   and the same cutoff. Slice 1 decides 20 minutes before the close and its
   cutoff is 10 minutes before it, so a limit of 30 minutes would always land on
   the cutoff, and the page would leave a person no time before it. The 2 minutes are a
   proposal for the owner, which #153 measures against Alpaca's own time to
   confirm a cancel.
2. **The stop waits for the close.** Outside a backtest the run's stop is
   stored no earlier than `STOP_AFTER_CLOSE` past the close, so execution
   still serves a cancel until the last moment one could land.
3. **A stalled run alarms.** At `STALL_AFTER_CLOSE` past the close, a result
   still missing alarms, naming each stage and decision without one, and the
   supervisor exits with no stop. The host's timer, which #202 sets later than
   this, ends the run, and the next start holds its strategies.
4. **A page repeats while its cause lasts.** The forwarder and monitoring page
   a cause at once, again every `PAGE_AGAIN_FIRST` for its first
   `PAGE_AGAIN_FIRST_FOR`, then every `PAGE_AGAIN_LATER`, and take a cause with
   no alarm for `CAUSE_ENDS_AFTER` as over. ntfy's public server takes about
   `PAGES_A_DAY` messages a day from one address, read from its docs on
   2026-11-27 and measured by #260's first drill, and `PAGES_WARN_AT`, 75% of
   it, pages that the next cause may go unheard by name.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta

from ithildinruntime.core import (
    CANCEL_CUTOFF,
    BeforeClose,
    OrderRecord,
    OrderState,
    SessionTable,
    to_utc,
)

__all__ = [
    "CANCEL_LIMIT",
    "CAUSE_ENDS_AFTER",
    "HEARTBEAT_GRACE",
    "IN_DOUBT_LIMIT",
    "PAGES_A_DAY",
    "PAGES_WARN_AT",
    "PAGE_AGAIN_FIRST",
    "PAGE_AGAIN_FIRST_FOR",
    "PAGE_AGAIN_LATER",
    "STALL_AFTER_CLOSE",
    "STOP_AFTER_CLOSE",
    "cancel_cutoff",
    "in_doubt_deadline",
    "past_deadline",
]

IN_DOUBT_LIMIT = timedelta(minutes=30)
CANCEL_LIMIT = timedelta(minutes=2)
STOP_AFTER_CLOSE = timedelta(minutes=5)
STALL_AFTER_CLOSE = timedelta(minutes=60)
# The dead-man check's grace, which #201 reads. It exceeds every deadline above
# that runs inside a session, and a test holds it there.
HEARTBEAT_GRACE = timedelta(minutes=45)
# One cause lasting a whole day then pages 27 times, against 96 at a steady 15 minutes.
PAGE_AGAIN_FIRST = timedelta(minutes=15)
PAGE_AGAIN_FIRST_FOR = timedelta(hours=1)
PAGE_AGAIN_LATER = timedelta(hours=1)
CAUSE_ENDS_AFTER = timedelta(hours=1)
PAGES_A_DAY = 250
PAGES_WARN_AT = 188


def cancel_cutoff(at: datetime, sessions: SessionTable) -> datetime:
    """The cancel cutoff of the session the time `at` falls in."""
    session = sessions.opened_by(at)
    return to_utc(session.day, BeforeClose(CANCEL_CUTOFF), sessions)


def in_doubt_deadline(
    order: OrderRecord, decision_at: datetime, sessions: SessionTable
) -> datetime:
    """When an order in doubt or one whose cancel is unsettled halts the run, once past it."""
    start, limit = _start(order, decision_at)
    return min(start + limit, cancel_cutoff(decision_at, sessions))


def _start(order: OrderRecord, decision_at: datetime) -> tuple[datetime, timedelta]:
    """When an order's deadline counts from, and how long it runs."""
    if order.state is OrderState.CANCEL_SENT and order.cancel_at is not None:
        return order.cancel_at, CANCEL_LIMIT
    return (order.sent_at if order.sent_at is not None else decision_at), IN_DOUBT_LIMIT


def past_deadline(
    doubtful: Iterable[tuple[OrderRecord, datetime]],
    now: datetime,
    sessions: SessionTable,
    partners: Mapping[str, list[str]] | None = None,
) -> list[str]:
    """Each order in doubt or unsettled cancel whose deadline `now` is past, as its halt says.

    `partners` names, by an unsettled cancel's client order id, each other leg
    of its strategy's decision as a step names it, by broker id where the
    journal holds one.
    """
    late = []
    for order, decision_at in doubtful:
        deadline = in_doubt_deadline(order, decision_at, sessions)
        if now > deadline:
            name = order.intent.client_order_id
            if order.state is OrderState.CANCEL_SENT:
                start, _ = _start(order, decision_at)
                cutoff = cancel_cutoff(decision_at, sessions)
                # Dated, since a cancel left by an earlier session has a cutoff already past. The
                # cutoff is the platform's own, set early, so the step reads true at any time. The
                # send stage cancels a leg only where its pair is broken, so every open leg of the
                # pair is cancelled, under the final statuses the leg page's rule names. That
                # holds while the send stage is the cancel's one caller. The plan's own cancels
                # of #272 and the kill switch's repeats of #150 cancel legs of a whole pair, so
                # whichever lands first changes this step.
                # A leg that filled before its cancel landed keeps the pair as whole as it can be,
                # as the leg page's rule says, so the step starts from this order's own status.
                pair = name.rsplit("-", 1)[0] + "-"
                others = (partners or {}).get(name, [])
                legs = " and ".join([str(order.broker_order_id), *others])
                step = (
                    f"Where the broker's site shows {order.broker_order_id} fully filled, the pair "
                    "needs no step there. Otherwise, since the platform cancels a leg only where "
                    f"its pair is broken, cancel at once {legs}, each wherever the site lists it "
                    "and does not show it fully filled, cancelled, rejected or expired, since the "
                    f"platform does not resend. Every order of the pair has a client order id "
                    f"starting {pair}. The platform's cancel cutoff is "
                    f"{cutoff:%Y-%m-%d %H:%M} UTC, and clearing the hold alone does not end this "
                    "halt while the cancel stays unsettled"
                )
                late.append(
                    f"the cancel of {name}, the broker's {order.broker_order_id}, has been "
                    f"unsettled since {start:%Y-%m-%d %H:%M:%S} UTC, past its deadline of "
                    f"{deadline:%Y-%m-%d %H:%M:%S} UTC. {step}"
                )
                continue
            late.append(
                f"{name} has been in doubt since "
                f"{order.sent_at or decision_at:%Y-%m-%d %H:%M:%S} UTC, "
                f"past its deadline of {deadline:%Y-%m-%d %H:%M:%S} UTC"
            )
    return late
