"""The supervisor's deadlines: an order in doubt or an unsettled cancel, the stop, and a stall.

An order in doubt halts the run past the smaller of `core.IN_DOUBT_LIMIT`, 5
minutes, and the time left to the cancel cutoff, and a supervisor deadline
enforces it, as #147 item 6 set and #580 shortened, once the send stage came to
look its own unanswered order up for 2 minutes. halts-and-drills.md's
`### How a drill counts toward a gate` sets each such deadline beside the
heartbeat's grace period, which has to exceed them, so the dead-man check #201
builds fires only once a deadline has had its chance.

1. **An order is in doubt** while the journal shows it `Sending` or `InDoubt`,
   the states `journal.DOUBTFUL` names. Its deadline counts from its `sending`
   entry, `sent_at`, and is the earlier of 5 minutes later and the cancel
   cutoff of its own decision's session, `core.CANCEL_CUTOFF` minutes before
   that session's close. The cutoff comes from `core` and not from an account's
   caps, so a caps blob that is missing or unreadable cannot move it. An order
   with no `sent_at` counts from its decision. Only a time strictly past the
   deadline halts, since the rule says "past".
   An order whose cancel is unsettled, `CancelSent`, has a deadline of its own
   in the same pair of functions, `core.cancel_deadline`, which the kill
   switch's page on a cancel left pending reads too. It counts from the first
   `cancel` entry since the order last left `CancelSent`, `cancel_at`, never
   from `sent_at`, so a cancel the broker refused earlier lends a later cancel
   none of its age, and a repeat of the cancel the order waits on does not
   reset it. It is the earlier of `core.CANCEL_LIMIT` later and the same
   cutoff. Slice 1's last decision of a session is 20 minutes before the close
   and its cutoff is 10 minutes before it, so a limit of 30 minutes would
   always land on the cutoff for that decision's orders, and the page would
   leave a person no time before it.
   A cancel by the broker's id that no answer has settled or refused, a
   `row_cancel` the kill switch's pass journals for a row no cancel by client
   order id reaches, has the same deadline, counted from its own entry and
   bounded by the cutoff of the session of the decision its read was made for.
   An order or a cancel by the broker's id that an earlier session left, one
   planned before `core.day_start` of the run's day, is always past its
   deadline when the next session starts. Execution's start looks each one up,
   as `execution/start.py` says, so the supervisor halts on it only once
   `START_SETTLE_LIMIT` has passed since the earliest start record of its run,
   and only where it is still unsettled then. The records are stored, so a
   restart of the supervisor cannot move that bound. Where they cannot be read
   no bound is known, and such an order halts at the first tick, as it did
   before the start settled anything. While the bound runs, such an order's
   own deadline and session are not read, so a session the table cannot place
   halts at the bound rather than at the first tick.
2. **The stop waits for the run's end.** Outside a backtest the run's stop is
   stored no earlier than `STOP_AFTER_CLOSE` past the run's end, the later of
   the close and the plan's last ping-only entry, so execution still serves a
   cancel until the last moment one could land, and monitoring has pinged at
   the full day's time. It also waits for a run of the outcome match at or
   after `IN_FLIGHT_AFTER_CLOSE` past the close, so a lost request pages the
   same evening, and for the retiring check to have judged the session of each
   strategy with a sample. A request still in flight then, such as an order on
   the close the broker still holds working, is judged by a later run, which
   reads how far this one judged from its record, up to
   `core.runs.MATCH_LOOK_BACK` back.
3. **A stalled run alarms.** At `STALL_AFTER_CLOSE` past the close, a result
   still missing alarms, naming each stage and decision without one, and so do
   an outcome match that has not run since `IN_FLIGHT_AFTER_CLOSE` past the
   close, a retiring check that has not judged the session, a ping-only entry
   monitoring has not recorded that long past its own time, and a blob a stored
   halt names that storage still does not hold.
   The supervisor then exits with no stop. The host's timer, which #202 sets
   later than this, ends the run, and the next session's start holds its strategies,
   unless a start on the same boot before midnight in New York on the run's
   day finds every result and record landed and every such blob stored, and
   stores the stop. A strategy a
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

from collections.abc import Callable, Collection, Iterable, Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from ithildinruntime.core import (
    CANCEL_LIMIT,
    IN_DOUBT_LIMIT,
    OrderRecord,
    OrderState,
    SessionTable,
    cancel_cutoff,
    cancel_deadline,
)
from ithildinruntime.core.broker_step import CLOSE_RULE, leg_name, pair_step, pulled_step

if TYPE_CHECKING:
    from ithildinruntime.journal import RowCancel

__all__ = [
    "CANCEL_LIMIT",
    "CAUSE_ENDS_AFTER",
    "DAY_ORDER_WINDOW",
    "HEARTBEAT_GRACE",
    "IN_DOUBT_LIMIT",
    "IN_FLIGHT_AFTER_CLOSE",
    "PAGES_A_DAY",
    "PAGES_WARN_AT",
    "PAGE_AGAIN_FIRST",
    "PAGE_AGAIN_FIRST_FOR",
    "PAGE_AGAIN_LATER",
    "STALL_AFTER_CLOSE",
    "START_SETTLE_LIMIT",
    "STOP_AFTER_CLOSE",
    "cancel_cutoff",
    "in_doubt_deadline",
    "past_deadline",
    "rows_past_deadline",
]

# How long after its run's first supervisor start an earlier session's unsettled order may wait for
# execution's start to look it up. The worker starts once the release file is written, and finds
# the plan within `runtime.entry.PLAN_EVERY`, 5 seconds. The slowest order is one left `Sending`:
# two broker calls, each ending within Alpaca's `CALL_DEADLINE` of 20 seconds, and six stored
# writes, each given up within `runtime.entry.RETRY`'s 20 seconds, so 160 seconds. 15 minutes
# covers five such orders, where one decision's pair and a contract-suite run's one order are three.
# An order about to be given up adds one read of the store for each stored read of the broker since
# its `sending`. An order for the day spans the rest of its session, and the busiest session shadow
# or paper had recorded by 2026-12-26 held 57 such reads, which take seconds. A kill switch left
# pulled beside an order in doubt adds reads at each pass, thousands in a session, which take
# minutes. The time left over covers both while the store answers.
# It sits below `HEARTBEAT_GRACE`, as every deadline inside a session does. A decision that runs
# inside it halts before it sends on most of what is left unsettled. An order of a decision halts
# recover's lookup, a contract-suite run's order in doubt halts the send stage's check of the
# account's book while the gate refuses its instrument, and a cancel halts recover's comparison with
# the broker or the send stage's check for a pending cancel. An order given up as lost
# pages and halts nothing, and neither does a cancel by the broker's id whose order the broker
# no longer lists, as docs/architecture/06-runtime.md's `### A restart before the data is ready`
# says.
START_SETTLE_LIMIT = timedelta(minutes=15)
# How long past its session's close a market-on-close order's request stays in flight, or past the
# next session's close for one the broker still holds working, which the outcome match reads and
# the run's stop waits for a match run after. The read after the close waits five minutes and
# the stop five, so this leaves the close's fills room to post, and the stall at 60 comes after it.
IN_FLIGHT_AFTER_CLOSE = timedelta(minutes=30)
# How long a day order's request stays in flight, counted from the later of its decision's last
# acknowledgement and the time the store stored the decision's send result, which the outcome match
# reads. A market order fills in seconds, and the window has to cover one pass of the read that
# journals its fill, which execution's sync thread runs about once a minute. The times come from
# the journal writer's clock and the store's. A decision with no acknowledged order keeps
# `IN_DOUBT_LIMIT` from its decision instead.
DAY_ORDER_WINDOW = timedelta(minutes=5)
STOP_AFTER_CLOSE = timedelta(minutes=5)
STALL_AFTER_CLOSE = timedelta(minutes=60)
# The dead-man check's grace, which #201 reads. It exceeds every deadline above
# that runs inside a session, and `START_SETTLE_LIMIT`, 15 minutes, the largest
# of them, and tests hold it there. It stays under the 20 minutes between two
# decisions, so a run that misses one decision's ping pages before the next.
HEARTBEAT_GRACE = timedelta(minutes=16)
# One cause lasting a whole day then pages 27 times, against 96 at a steady 15 minutes.
PAGE_AGAIN_FIRST = timedelta(minutes=15)
PAGE_AGAIN_FIRST_FOR = timedelta(hours=1)
PAGE_AGAIN_LATER = timedelta(hours=1)
CAUSE_ENDS_AFTER = timedelta(hours=1)
PAGES_A_DAY = 250
PAGES_WARN_AT = 188


def in_doubt_deadline(
    order: OrderRecord, decision_at: datetime, sessions: SessionTable
) -> datetime:
    """When an order in doubt or one whose cancel is unsettled halts the run, once past it."""
    if order.state is OrderState.CANCEL_SENT and order.cancel_at is not None:
        return cancel_deadline(order.cancel_at, decision_at, sessions)
    start = order.sent_at if order.sent_at is not None else decision_at
    return min(start + IN_DOUBT_LIMIT, cancel_cutoff(decision_at, sessions))


def past_deadline(
    doubtful: Iterable[tuple[OrderRecord, datetime]],
    now: datetime,
    sessions: SessionTable,
    partners: Mapping[str, list[str]],
    switched: Callable[[], str | None] = lambda: None,
    site: Callable[[str], str] = lambda step: step,
    closing: Collection[str] = (),
) -> list[str]:
    """Each order in doubt or unsettled cancel whose deadline `now` is past, as its halt says.

    `site` gives a step at the broker's site as the account's mode gives it, so on
    shadow, whose simulated broker has none, the reason says so.

    `partners` names, by an unsettled cancel's client order id, each other leg
    of its strategy's decision as a step names it, by broker id where the
    journal holds one. `switched` reads the account's kill switch, only once an
    unsettled cancel is past its deadline, and gives `"pulled"`, the reason it
    could not be read, or `None` where no blob stands. Under a pulled switch an
    unsettled cancel's step is to cancel every order still open, since the
    switch cancels legs of a whole pair on purpose. A switch that could not be
    read reads as pulled, and the reason says it could not be read.

    `closing` holds each client order id a `close` plans. Such an order has no
    partner, and an accepted one is meant to work until it fills, so with no
    switch pulled its step is a look, and never a cancel. One in doubt gets the
    same rule.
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
                start = order.cancel_at or order.sent_at or decision_at
                cutoff = cancel_cutoff(decision_at, sessions)
                # Dated, since a cancel left by an earlier session has a cutoff already past. The
                # cutoff is the platform's own, set early, so the step reads true at any time. The
                # step states the leg page's rule over this order and its partners, so the send
                # stage's pages and this one tell a person one rule about one pair, with this
                # order's cancel as one that has no answer. A takeover's page also has a person look
                # first for a later decision's order for a leg's partner. The rule leaves the rest
                # to fill where any leg fully filled, and otherwise cancels each open leg. Under a
                # pulled kill switch the cancel may be the switch's, of a leg of a whole pair, so
                # the step is the switch's own: cancel every order still open, as a takeover of a
                # dead send stage gives it too. The plan's own cancels of #272 cancel legs of a
                # whole pair on purpose too, and change this step.
                pair = name.rsplit("-", 1)[0] + "-"
                shown = leg_name(order.intent, str(order.broker_order_id))
                pair_rule = site(
                    pair_step([shown, *partners.get(name, [])], [str(order.broker_order_id)])
                )
                every = site(pulled_step(shown))
                state = switch()
                whose = f". Every order of the pair has a client order id starting {pair}"
                if name in closing:
                    whose = ""
                    pair_rule = site(f"On the broker's site, look up {shown}. {CLOSE_RULE}")
                if state is None:
                    rule = pair_rule
                elif state == "pulled":
                    rule = f"The account's kill switch is pulled, so {every}"
                else:
                    # Any answer but no such blob reads as pulled, as `core.read_kill_switch`
                    # says, so the reason gives the pulled step and says why.
                    rule = (
                        f"The account's kill switch could not be read ({state}), which reads as "
                        f"pulled, so {every}"
                    )
                step = (
                    f"{rule}{whose}. The platform's cancel cutoff is "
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
                + (f". {CLOSE_RULE}" if name in closing else "")
            )
    return late


def rows_past_deadline(
    rows: Iterable[RowCancel],
    now: datetime,
    sessions: SessionTable,
    switched: Callable[[], str | None] = lambda: None,
    site: Callable[[str], str] = lambda step: step,
) -> list[str]:
    """Each cancel by the broker's id still pending whose deadline `now` is past.

    `site` gives a step at the broker's site as `past_deadline`'s does.

    Only the kill switch's pass sends one, so the step is the pulled switch's:
    cancel the order and every other order still open at the broker's site.
    `switched` reads the switch only once one is late, as `past_deadline` does,
    and the page says where it was released or could not be read. Each starts
    "the cancel ", so the run's halt pages it as an unsettled cancel.
    """
    read: list[str | None] = []
    late = []
    for row in rows:
        deadline = cancel_deadline(row.at, row.decision_at, sessions)
        if now <= deadline:
            continue
        if not read:
            read.append(switched())
        state = read[0]
        broker = row.entry.broker_order_id
        cutoff = cancel_cutoff(row.decision_at, sessions)
        whose = (
            f"the order {row.entry.client_order_id}, which the journal holds in doubt"
            if row.entry.client_order_id is not None
            else "an order the journal holds no open order for"
        )
        every = site(pulled_step(broker))
        if state == "pulled":
            rule = f"The account's kill switch is pulled, so {every}"
        elif state is None:
            rule = (
                f"The account's kill switch is no longer pulled, and the platform does not cancel "
                f"by the broker's id without it, so {every}"
            )
        else:
            rule = (
                f"The account's kill switch could not be read ({state}), which reads as pulled, "
                f"so {every}"
            )
        late.append(
            f"the cancel by its id of the broker's {broker}, {whose}, has been unsettled since "
            f"{row.at:%Y-%m-%d %H:%M:%S} UTC, past its deadline of "
            f"{deadline:%Y-%m-%d %H:%M:%S} UTC. {rule}. The platform's cancel cutoff is "
            f"{cutoff:%Y-%m-%d %H:%M} UTC, and clearing the hold alone does not end this halt "
            "while the cancel stays unsettled"
        )
    return late
