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
   the cutoff, and the page would leave a person no time before it. #153
   measures the 2 minutes against Alpaca's own time to confirm a cancel.
2. **The stop waits for the run's end.** Outside a backtest the run's stop is
   stored no earlier than `STOP_AFTER_CLOSE` past the run's end, the later of
   the close and the plan's last ping-only entry, so execution still serves a
   cancel until the last moment one could land, and monitoring has pinged at
   the full day's time.
3. **A stalled run alarms.** At `STALL_AFTER_CLOSE` past the close, a result
   still missing alarms, naming each stage and decision without one, and so
   does a ping-only entry monitoring has not recorded that long past its own
   time. The supervisor then exits with no stop. The host's timer, which #202 sets later than
   this, ends the run, and the next session's start holds its strategies,
   unless a start on the same boot before midnight in New York on the run's
   day finds every result and record landed and stores the stop. A strategy a
   halt already holds stays held until a person clears it either way.
4. **A page repeats while its cause lasts.** The forwarder and monitoring page
   a cause at once, again every `PAGE_AGAIN_FIRST` for its first
   `PAGE_AGAIN_FIRST_FOR`, then every `PAGE_AGAIN_LATER`, and take a cause with
   no alarm for `CAUSE_ENDS_AFTER` as over. ntfy's public server takes about
   `PAGES_A_DAY` messages a day from one address, read from its docs on
   2026-11-27 and measured by #260's first drill, and `PAGES_WARN_AT`, 75% of
   it, pages that the next cause may go unheard by name.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta

from ithildinruntime.core import (
    CANCEL_CUTOFF,
    BeforeClose,
    OrderRecord,
    OrderState,
    SessionTable,
    to_utc,
)
from ithildinruntime.core.broker_step import leg_name, pair_step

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
    partners: Mapping[str, list[str]],
    switched: Callable[[], str | None] = lambda: None,
) -> list[str]:
    """Each order in doubt or unsettled cancel whose deadline `now` is past, as its halt says.

    `partners` names, by an unsettled cancel's client order id, each other leg
    of its strategy's decision as a step names it, by broker id where the
    journal holds one. `switched` reads the account's kill switch, only once an
    unsettled cancel is past its deadline, and gives `"pulled"`, the reason it
    could not be read, or `None` where no blob stands. Under a pulled switch an
    unsettled cancel's step is to cancel every order still open, since the
    switch cancels legs of a whole pair on purpose. A switch that could not be
    read reads as pulled, and the page says it could not be read.
    """
    read: list[str | None] = []

    def switch() -> str | None:
        if not read:
            read.append(switched())
        return read[0]

    late = []
    for order, decision_at in doubtful:
        deadline = in_doubt_deadline(order, decision_at, sessions)
        if now > deadline:
            name = order.intent.client_order_id
            if order.state is OrderState.CANCEL_SENT:
                start, _ = _start(order, decision_at)
                cutoff = cancel_cutoff(decision_at, sessions)
                # Dated, since a cancel left by an earlier session has a cutoff already past. The
                # cutoff is the platform's own, set early, so the step reads true at any time.
                # The step states the leg page's rule over this order and its partners, so the
                # two pages never tell a person two things about one pair, with this order's
                # cancel as one that has no answer. The rule leaves the rest to fill where any
                # leg fully filled, and otherwise cancels each open leg. Under a pulled kill
                # switch the cancel may be the switch's, of a leg of a whole pair, so the step
                # is the switch's own: cancel every order still open. The plan's own cancels of
                # #272 cancel legs of a whole pair on purpose too, and change this step.
                pair = name.rsplit("-", 1)[0] + "-"
                shown = leg_name(order.intent, str(order.broker_order_id))
                pair_rule = pair_step(
                    [shown, *partners.get(name, [])], [str(order.broker_order_id)]
                )
                every = (
                    f"on the broker's site cancel {shown} and every other order still open in the "
                    "account at once, a leg of a pair with a filled partner included, since the "
                    "platform does not resend"
                )
                state = switch()
                if state is None:
                    rule = pair_rule
                elif state == "pulled":
                    rule = f"The account's kill switch is pulled, so {every}"
                else:
                    # Any answer but no such blob reads as pulled, as `core.read_kill_switch`
                    # says, so the page gives the pulled step and says why.
                    rule = (
                        f"The account's kill switch could not be read ({state}), which reads as "
                        f"pulled, so {every}"
                    )
                step = (
                    f"{rule}. Every order of the pair has a "
                    f"client order id starting {pair}. The platform's cancel cutoff is "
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
