"""Each alarm kind execution's order path, stages, worker, start and sync thread raise.

`core.alarms` says what a `Kind` carries. Each names the opening words of its
row in `docs/halts-and-drills.md`, which `tests/test_alarms.py` checks. A
caller scopes an alarm about one order by the order's client order id, so two
orders in doubt page apart, and `order_path.Named` scopes every alarm of an
account by its alias.
"""

from __future__ import annotations

from ithildinruntime.core import EXPLAIN, STATUS, Clears, Kind, pull_step
from ithildinruntime.core.broker_step import (
    CANCEL_NOW,
    CONSOLE_STEP,
    ON_SHADOW,
    PULL_ASKED,
    PULL_OWED,
    READ_REASON,
    RESTS_ALONE,
    pull_named,
)

__all__ = [
    "ANSWER_REFUSED",
    "BREAKER_OPEN",
    "BREAKER_TWICE",
    "BUDGET_NEAR",
    "CLAIM_NO_RUNNER",
    "CLAIM_TAKEN",
    "CLAIM_WAIT_LONG",
    "CLOSE_LEG_OPEN",
    "CLOSE_PLANNED",
    "CLOSE_READ",
    "GIVEN_UP",
    "HELD",
    "IN_DOUBT",
    "KEY_UNREADABLE",
    "LEASE_ABSENT",
    "LEASE_HELD_LONG",
    "LEASE_RELEASE",
    "LEASE_REWRITE",
    "LEASE_TAKEN",
    "LEGS_STAND",
    "LONE_LEG",
    "LONE_LEG_STANDS",
    "LONE_LEG_UNTIMED",
    "LOSS_FIRED",
    "LOSS_PAST",
    "MATCH_STALE",
    "MOVED_BY_ANOTHER",
    "NOT_SETTLED",
    "NOTHING_SENT",
    "OPEN_PAST_CLOSE",
    "OTHER_PLAN",
    "OUTSIDE_LOST",
    "OUTSIDE_PULL",
    "PROCESS_ENDING",
    "PROCESS_ENDS",
    "RATE_LIMITED",
    "START_FAULT",
    "SWITCH_CANCEL_LATE",
    "SWITCH_NOT_DONE",
    "SYNC_LATE",
    "TAKEN_OVER",
    "TAKEOVER_FAILED",
    "TAKEOVER_WAIT_LONG",
    "UNJOURNALED",
]

_ORDER = "Alarms on the order path"
_LEASE = "Alarms on leases and takeover"
_FILL = "Alarms on a fill and a quote"
_SAMPLES = "Alarms on strategy samples"

IN_DOUBT = Kind(
    "execution.in-doubt",
    _ORDER,
    "An order in doubt, once the send stage's lookups of it end"
    " or another caller first journals it `InDoubt`",
    STATUS,
    Clears.BY_MODE,
    step=CANCEL_NOW,
)
UNJOURNALED = Kind(
    "execution.unjournaled",
    _ORDER,
    "An answer of the broker's, or that an order was never sent, that the journal did not take",
    STATUS,
    Clears.BY_MODE,
)
ANSWER_REFUSED = Kind(
    "execution.answer-refused",
    _ORDER,
    "An answer kept as in doubt that the journal shows settled, or an answer the journal refuses",
    EXPLAIN,
    Clears.BY_MODE,
)
OUTSIDE_PULL = Kind(
    "execution.outside-pull",
    _ORDER,
    "An order or fill the platform did not send, whose pull of the kill switch did not land",
    EXPLAIN,
    Clears.BY_MODE,
    step=PULL_OWED,
)
OUTSIDE_LOST = Kind(
    "execution.outside-lost",
    _ORDER,
    "An unmatched order or fill whose own journal write did not answer",
    EXPLAIN,
    Clears.BY_MODE,
    step=PULL_OWED,
)
HELD = Kind(
    "execution.held",
    _ORDER,
    "An account held until a person clears it, which refuses each later decision",
    EXPLAIN,
    Clears.BY_MODE,
    step=pull_named("hold-unstored"),
)
LOSS_FIRED = Kind(
    "execution.loss-stop", _ORDER, "The loss stop fired and latched", STATUS, Clears.BY_MODE
)
LOSS_PAST = Kind(
    "execution.loss-past", _ORDER, "The day's loss read past its stop", STATUS, Clears.BY_MODE
)
# The supervisor's own page says why the match stopped, where it still runs to send one.
MATCH_STALE = Kind(
    "execution.match-stale",
    _SAMPLES,
    "A retiring check, an outcome match, or the check of orders back to their causes has stopped",
)
MOVED_BY_ANOTHER = Kind(
    "execution.moved-by-another",
    _ORDER,
    "A number of an order's `verdict` or `sending` that another writer took",
    EXPLAIN,
    Clears.BY_MODE,
)
BREAKER_OPEN = Kind(
    "execution.breaker-open",
    _ORDER,
    "A breaker opened on the broker or the store",
    STATUS,
    Clears.BY_MODE,
)
BREAKER_TWICE = Kind(
    "execution.breaker-twice",
    _ORDER,
    "A breaker's release journaled twice under one count",
    STATUS,
    Clears.BY_MODE,
)
# Raised by the request budget, `core.budget`, scoped by the process and the bucket, so a flood of
# one bucket pages once and the reserve's page is never held behind the orders bucket's.
BUDGET_NEAR = Kind(
    "execution.budget-near",
    _ORDER,
    "Broker requests on one bucket pass 75% of that bucket's share",
    STATUS,
    Clears.BY_MODE,
)
RATE_LIMITED = Kind(
    "execution.rate-limited",
    _ORDER,
    "The broker answers a request with a 429, too many requests",
    STATUS,
    Clears.BY_MODE,
)
# Raised where paper's broker is built for a decision, from the key's read, before any call.
KEY_UNREADABLE = Kind(
    "execution.key-unreadable", _ORDER, "The broker key cannot be read", STATUS, Clears.BY_MODE
)
OTHER_PLAN = Kind(
    "execution.other-plan",
    _ORDER,
    "A plan of the decision in the journal that is not the send stage's own",
    EXPLAIN,
    Clears.BY_MODE,
)
CLAIM_TAKEN = Kind(
    "execution.claim-taken",
    _ORDER,
    "The send stage's claim on a decision is another call's",
    EXPLAIN,
    Clears.BY_MODE,
)
TAKEN_OVER = Kind(
    "execution.taken-over",
    _ORDER,
    "A takeover of a dead runner's send stage leaves an order in doubt or a leg unhedged, or "
    "the start's takeover cancels a leg, or an ended VM's stage that left one is not yet taken "
    "over",
    EXPLAIN,
    Clears.BY_MODE,
    step=CANCEL_NOW,
)
CLAIM_WAIT_LONG = Kind(
    "execution.claim-wait-long",
    _ORDER,
    "The send stage waits more than 70 seconds on a live call's claim",
    STATUS,
    Clears.BY_MODE,
    # `execution.send.CLAIM_ENTRY` names the entry, which a test holds equal.
    "If a planned leg may rest unhedged, pull the account's kill switch at once, whatever the "
    f"time, with {pull_step('<account>', 'claim-wait')} for the account `ithildin status` names. "
    f"{RESTS_ALONE}. Then look each planned order up in the broker's console. {ON_SHADOW}",
)
CLAIM_NO_RUNNER = Kind(
    "execution.claim-no-runner",
    _ORDER,
    "The send stage's claim names no runner",
    EXPLAIN,
    Clears.BY_MODE,
)
NOTHING_SENT = Kind(
    "execution.nothing-sent",
    _ORDER,
    "A partner refused when the gate is asked about the whole plan, so nothing is sent",
    EXPLAIN,
    Clears.BY_MODE,
    step=(
        f"{pull_named('hold-unstored')}. Then take the step its reason gives at the broker's "
        f"site. {ON_SHADOW}"
    ),
)
LEGS_STAND = Kind(
    "execution.legs-stand",
    _ORDER,
    "A send that answers anything but `Acknowledged`, or raises",
    EXPLAIN,
    Clears.BY_MODE,
    step=CANCEL_NOW,
)
NOT_SETTLED = Kind(
    "execution.unsettled",
    _ORDER,
    "An order of a plan a send stage left unfinished that recover cannot settle",
    EXPLAIN,
    Clears.BY_MODE,
)
# Raised by the order path where its own `lost` entry landed, or may have where the store stopped
# answering, so no caller can drop it, and one that finds the order given up pages nothing.
GIVEN_UP = Kind(
    "execution.given-up",
    _ORDER,
    "An order in doubt given up as `Lost`",
    EXPLAIN,
    Clears.BY_MODE,
    step=(
        "The platform gave up, or may have given up, an order whose request got no answer and "
        f"that the broker's order list never showed. {READ_REASON}. Then look at the broker's own "
        "site for an order or a fill the platform does not count. Where the site shows one, clear "
        "nothing and tell the owner. Where it shows none, clear each hold whose reason says a run "
        f"ended uncleanly. Any other halt has a page of its own. {ON_SHADOW}"
    ),
)
OPEN_PAST_CLOSE = Kind(
    "execution.open-past-close",
    _ORDER,
    "An order that the book and the broker both hold open past its session's close",
)
CLOSE_READ = Kind(
    "execution.close-read",
    _ORDER,
    "The read after the close halts",
    EXPLAIN,
    Clears.BY_MODE,
    step=PULL_ASKED,
)
# The step both pages on a close give, which no order or quantity is named in.
_CLOSE_STEP = (
    "Each decision plans again what the close has left, so cancel no order of it, and close "
    "nothing by hand at the broker's console"
)
CLOSE_PLANNED = Kind(
    "execution.close-planned",
    _FILL,
    "A close after a broker's trade is first planned",
    STATUS,
    Clears.NOBODY,
    step=f"{READ_REASON}. {_CLOSE_STEP}. Leave the strategy off until `ithildin status` says the "
    "close is done",
)
CLOSE_LEG_OPEN = Kind(
    "execution.close-leg-open",
    _FILL,
    "A leg of a close stays open",
    STATUS,
    Clears.NOBODY,
    step=(
        f"{READ_REASON}. {_CLOSE_STEP}. Then act on the cause it names. For a cap that refuses "
        "the leg at every decision, only the owner raising that cap lets it out. For a halt of the "
        "strategy, clear it once its cause has ended. For a match record too old, find why the "
        "supervisor runs no match. For the kill switch or a hold of the account, the close "
        "waits for its clear. For a loss stop nobody could read, find why the read failed. For a "
        "rejection, tell the owner which journal entry holds the broker's "
        "answer. Where `ithildin status` says no decision closes what is left, tell the owner that"
    ),
)
LONE_LEG = Kind("execution.lone-leg", _FILL, "A lone leg after the close", STATUS, Clears.BY_MODE)
# The check a written time after a first fill halts nothing, so nobody needs to clear either page.
LONE_LEG_STANDS = Kind(
    "execution.lone-leg-stands",
    _FILL,
    "A lone leg a written time after its pair's first fill",
    step=(
        f"{READ_REASON}. It names each leg. The platform halted nothing and sent nothing for it. "
        "Trade neither leg by hand at the broker's console, because the strategy's next "
        "decision plans from what the account holds. A halt with a page of its own holds that "
        "decision while it stands. None follows with the kill switch pulled, or with the strategy "
        "off and not closing what a broker's own trade left, so the owner then decides"
    ),
)
LONE_LEG_UNTIMED = Kind(
    "execution.lone-leg-untimed",
    _FILL,
    "A lone-leg time or bound is missing",
    step=(
        f"{READ_REASON}. It names the strategy and what is wrong. Until its file writes the time, "
        "a lone leg of it pages at the longest time a file may write"
    ),
)
# The page before the process's last tries, and the one after them, are two kinds, so a
# pager never holds the outcome as a repeat of the attempt.
PROCESS_ENDING = Kind(
    "execution.process-ending",
    _ORDER,
    "An execution process that ends while its journal lacks an answer of the broker's",
    STATUS,
    Clears.BY_MODE,
    step=pull_named("loss-stop-unjournaled"),
)
PROCESS_ENDS = Kind(
    "execution.process-ends",
    _ORDER,
    "An execution process that ends while its journal lacks an answer of the broker's",
    STATUS,
    Clears.BY_MODE,
    step=pull_named("loss-stop-unjournaled"),
)
# Execution's start, which looks up what an earlier session left unsettled, met a fault.
START_FAULT = Kind(
    "execution.start-fault",
    _ORDER,
    "Execution's start met a fault looking up what an earlier session left unsettled, "
    "or making a pull of the kill switch still owed, or taking over a send stage whose "
    "runner is gone",
    STATUS,
    Clears.BY_MODE,
    step=PULL_ASKED,
)
# It halts nothing, so nobody needs to clear it. It pages per execution instance.
SYNC_LATE = Kind(
    "execution.sync-late",
    _FILL,
    "Execution's sync thread has finished no pass for 6 minutes",
)
LEASE_TAKEN = Kind(
    "execution.lease-taken",
    _LEASE,
    "The account's or the plan's lease taken over after it expired unrenewed",
)
TAKEOVER_FAILED = Kind(
    "execution.takeover-failed",
    _LEASE,
    "A takeover's broker list read, capture write or journal write failed",
    clears=Clears.BY_MODE,
)
LEASE_REWRITE = Kind(
    "execution.lease-rewrite",
    _LEASE,
    "The store does not answer the take of the account's lease, or the rewrite that clears "
    "`owed` after a takeover",
    clears=Clears.BY_MODE,
)
LEASE_ABSENT = Kind(
    "execution.lease-absent",
    _LEASE,
    "An account's lease absent while its journal holds a `sending` or cancel entry",
    EXPLAIN,
    Clears.BY_MODE,
)
LEASE_RELEASE = Kind(
    "execution.lease-release", _LEASE, "A release of the account's lease that did not land"
)

SWITCH_NOT_DONE = Kind(
    "execution.switch-not-done",
    _ORDER,
    "The kill switch's pass met a fault",
    STATUS,
    Clears.BY_MODE,
    f"{CONSOLE_STEP}. {ON_SHADOW}",
)
SWITCH_CANCEL_LATE = Kind(
    "execution.switch-cancel-late",
    _ORDER,
    "A cancel the kill switch's pass waits on, left pending past its deadline",
    STATUS,
    Clears.BY_MODE,
    f"{CONSOLE_STEP}. {ON_SHADOW}",
)
TAKEOVER_WAIT_LONG = Kind(
    "execution.takeover-wait-long",
    _LEASE,
    "A takeover of a dead runner's send stage waits more than 70 seconds on the account's lease",
    STATUS,
    Clears.BY_MODE,
)
LEASE_HELD_LONG = Kind(
    "execution.lease-held-long",
    _LEASE,
    "The kill switch's cancels wait on an account's lease held for more than 70 seconds",
    STATUS,
    Clears.BY_MODE,
)
