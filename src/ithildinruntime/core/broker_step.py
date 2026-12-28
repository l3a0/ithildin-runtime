"""The step an alarm's reason gives a person at the broker for one strategy's pair of legs.

A page carries none of it, since a page leaves the platform for a third-party
channel. A kind whose reason may ask for a step that cannot wait carries a
fixed step instead, built from the texts here, which names no order, quantity
or price. Five alarms' reasons give the pair's step: the send stage's alarm
when a plan stops with a leg that may be alone at the broker, the same alarm
after a takeover of a dead runner's stage, the alarm on an ended VM's stage
that no instance takes over, the send stage's alarm on a pair's
last leg left in doubt by its lookups, and the supervisor's alarm for a cancel
left unsettled past its deadline.
All state one rule from here, so a person who reads them about one pair is
never told two things, apart from one case. Where the supervisor or a takeover
finds a cancel with no answer and the account's kill switch pulled, or cannot
read the switch, its reason says to cancel every order still open, since the
switch cancels legs of a whole pair on purpose, and that step wins. The kill
switch's own alarm on a cancel left pending past its deadline gives that same
step, from `pulled_step`. A takeover's page also has a person look for a later
decision's order for a leg's partner first, as `later_partner` says, and the
supervisor's does not.

The rule states what to check on the broker's site rather than what the
platform last read, since the site is what a person checks and the journal may
not know a leg's fate. It names only the final statuses, filled, cancelled,
rejected and expired, since every broker uses them while its live ones, such as
working, accepted or queued, differ. Every other status of a leg the site lists
reads as open, and a leg it does not list is neither open nor filled. Every leg
open or fully filled with no cancel pending means the pair is whole, and
cancelling one leg of it by hand would leave the other alone. Any other mix
means the pair is broken, so each leg still open is cancelled. A leg pending
cancel is about to leave the pair, so it does not count toward a whole one.

A cancel the platform sent and has no answer for changes the rule, because the
site cannot tell a cancel that was lost from one the broker still holds and may
act on later. Reading such a pair as whole leaves the partner open alone when
the cancel lands, and cancelling the order leaves a filled partner alone. So
where the site shows any leg fully filled, the rest are left to fill, since no
cancel can make the pair whole and one may make it worse. Otherwise each leg
still open is cancelled, and the pair ends with nothing open. Neither choice is
right in every case. Where no leg filled and the cancel was lost, a pair the
broker held whole ends with nothing. Where a leg is only partly filled, its
cancel leaves that part alone, yet leaving it to fill would leave its remainder
working alone where the partner did not go. The platform cancels only where the
journal holds the partner in doubt, rejected, lost, abandoned, unsent or with a
cancel unanswered. So two cases break a pair that filling would have kept: a
partner in doubt that the broker in fact took, and, in a takeover of a dead
runner's stage, a partner whose cancel the broker in fact lost.

The send stage's alarm on a pair's last leg in doubt gives the same rule in
place of the test, with no reason, since it goes out before the stage's own
cancels and a stop may end the process before any later page, so a cancel the
stage sends after it would not be seen. A later page that names the plan's
orders replaces it.

Where a takeover could not read the journal, the same rule stands in for the
test for a whole pair, since a cancel the journal holds, such as the kill
switch's or a dead runner's, would not be seen. The price is that a pair the
broker held whole with no leg filled is cancelled by hand and ends with nothing,
and legs filled in unequal amounts, none fully, leave the difference unhedged.

On shadow the broker is the simulated one, which has no site a person can
check or act at. So each page #207's item 4 lists, which gives a person a step
at the broker's site or console, gives `NO_SITE` there instead, through
`site_step`. Where `ithildin switch pull` cannot confirm its cancels on shadow,
it says to pull the switch again and to tell the owner if that fails the same
way, since a step that stops trading is left there. Pages that ask a person to
confirm positions or look a late order up "at the broker" still say so on
shadow, and #424 covers them.
"""

from __future__ import annotations

from .records import Mode, OrderIntent
from .runs import CANCEL_CUTOFF
from .switch import clear_step, pull_step

__all__ = [
    "CANCEL_NOW",
    "BUT_A_CLOSES",
    "CLOSE_RULE",
    "CONSOLE_STEP",
    "RESTS_ALONE",
    "NO_SITE",
    "ON_SHADOW",
    "PULL_ASKED",
    "PULL_OWED",
    "READ_REASON",
    "later_partner",
    "leg_name",
    "pair_step",
    "pull_named",
    "pulled_step",
    "site_step",
]

# The step a page gives a person where no instance of execution serves cancels: the kill
# switch's own pages, and the host's page on an execution unit that serves nothing.
CONSOLE_STEP = (
    "Cancel each order still open in the account at the broker's own site, and leave the "
    "kill switch pulled"
)

# The step a page gives on shadow in place of one at the broker's site.
NO_SITE = (
    "no step waits at a broker on shadow, whose broker is the simulated one, with no site to "
    "check or cancel at"
)

# What a kind's fixed step on a page says of shadow, since one text serves every environment.
ON_SHADOW = (
    "On shadow no step waits at a broker, since its broker is the simulated one, with no site to "
    "check or cancel at"
)

# Where a person reads an alarm's reason, which a page leaves out because it can name orders,
# positions and figures, and a push leaves the platform for a third-party channel.
READ_REASON = (
    "Read its reason now. The `ALARM` line of the VM's journal keeps it for every alarm, and "
    "`ithildin halt explain` prints it only for a halt S3 stored"
)

# A kind's fixed step where its reason may ask for a cancel at the broker that cannot wait.
CANCEL_NOW = (
    "An order may rest at the broker with nothing on the platform to cancel it. "
    f"{READ_REASON}. It names each order to look up at the broker's site and which to cancel "
    f"there at once, by the platform's cancel cutoff, {CANCEL_CUTOFF} minutes before the close, "
    "at the latest. Where the cutoff has passed, cancel those at once all the same, so none "
    "fills alone or rests into the next session. Leave to fill any order it says closes what a "
    f"broker's own trade left. {ON_SHADOW}"
)

# A kind's fixed step where its reason may ask for a pull of the kill switch, under an entry
# the reason names, at once.
PULL_ASKED = (
    f"{READ_REASON}. Where it asks for a pull of the account's kill switch, pull at once with "
    "the command it gives"
)

# A kind's fixed step where its reason asks for a pull under an entry that varies on nearly every
# alarm, or that only the halt it carries names, so a person who cannot read the reason at once
# pulls under a name of the command's own.
PULL_OWED = (
    f"{PULL_ASKED}. Where the reason cannot be read at once, pull now with "
    "`ithildin switch pull --account <account>`, which prints the name it gives the entry. Once "
    "the reason's own entry is pulled, or once the reason is read and names no entry to pull, "
    "clear the printed one with "
    f"{clear_step('<account>', '<printed name>')}"
)


def pull_named(entry: str) -> str:
    """A kind's fixed step where its reason may ask for a pull at once under the fixed `entry`.

    The step names the entry itself, since the reason that names it is often one S3 or the
    journal did not take, so `ithildin halt explain` cannot print it.
    """
    return (
        f"{READ_REASON}. Where it asks for a pull of the account's kill switch, pull at once "
        f"with {pull_step('<account>', entry)}"
    )


# What a page on a pair a takeover left says before the pair's own rule. A later decision may have
# sent a partner for the leg since, or may before the page is read, and a later page is not certain.
# It asks what stands at the broker, since a partner that was sent and then rejected hedges nothing.
LATER_PARTNER = (
    "A later decision, where the session has one, may count on a leg named here. So before "
    "cancelling one, once the send of each decision already due has ended, look on the broker's "
    "site for a later decision's order for its partner, and leave the leg where one is open or "
    "fully filled with no cancel pending. "
)

# What a page adds on an order a `close` plans, whose legs are no pair. A person who cancelled it
# would leave the position it closes with no exit until the next decision.
CLOSE_RULE = (
    "It closes what the broker's own trade left, so where it still works, leave it to fill unless "
    "the account's kill switch is pulled, which alone cancels an order of a close"
)

# What a page adds where it asks for a pull over a leg that may rest unhedged, since a pull
# cancels every order in the account and a close's leg has no partner to wait for.
RESTS_ALONE = (
    "An order of a close after a broker's own trade rests alone on purpose, so it is no reason to "
    "pull. Where it can read the journal, `ithildin status` names each one on its line "
    "`<account> close of <strategy>`"
)

# What a page adds where it asks for a cancel of any order that rests into the next session.
BUT_A_CLOSES = "other than an order of a close after a broker's own trade"

# The kill switch's entry for an order a takeover left, or that no look takes over.
LEFT_ENTRY = "left-order"


# What each clear of a pull made for a lone leg waits on, beside no leg resting unhedged. A send
# reads the switch before each order, so one still running goes on once the switch is clear, and
# sends the next leg of a pair whose first leg the pull cancelled.
SENDS_ENDED = "the send of each decision already due has ended"
# How a person tells that. Status prints a line for each stage, and the stages before the send
# store a decision's results while its send still runs, so the words name the one line to read.
# A send starts once the one before it has a stored result, and a stored result stops any order its
# decision has left to send, so the newest decision's result covers the earlier ones.
SEND_ENDS = (
    "Each has ended once `ithildin status`'s `stage execution/send` line names the newest "
    "decision due, or once no running instance can still make a send"
)


def left_clear(account: str) -> str:
    """When `LEFT_ENTRY` may be cleared, and the command.

    The pull's cancels land while the later send it stops may still run, and
    that send goes on where it next finds the switch clear. So the clear waits
    for the send's end too.
    """
    return (
        f"Clear that entry only once {SENDS_ENDED} and no leg "
        f"rests unhedged, with {clear_step(account, LEFT_ENTRY)}. {SEND_ENDS}"
    )


def later_partner(account: str) -> str:
    """`LATER_PARTNER`, then the step where a later send may still run as the cutoff nears.

    The pull stops that send before its next order, so the leg is not cancelled
    under it. It cancels every open order, so it is only for a leg the step that
    follows would cancel: one it says to leave to fill is left.
    """
    return (
        f"{LATER_PARTNER}Where the step below would cancel a leg and such a send has not ended as "
        f"the cancel cutoff nears, pull the account's kill switch with "
        f"{pull_step(account, LEFT_ENTRY)}, which stops that send and cancels every open order. "
        f"{left_clear(account)}. "
    )


def site_step(mode: Mode | str | None, step: str) -> str:
    """`step`, a person's step at the broker's site, or `NO_SITE` on shadow, in `step`'s case."""
    if mode != Mode.SHADOW:
        return step
    return NO_SITE[0].upper() + NO_SITE[1:] if step[:1].isupper() else NO_SITE


def pair_step(
    names: list[str],
    unanswered: list[str] | tuple[str, ...] = (),
    unread: bool = False,
    early: bool = False,
) -> str:
    """The rule for the legs `names`, as a reason gives it, with no cutoff.

    `unanswered` names each of them whose cancel the platform sent, or tried to
    send after the page's last read, and holds no answer for, and its rule
    replaces the test for a whole pair. A leg the journal holds `CancelSent`
    counts, and so does one whose cancel ended in a halt or an error. One the
    broker answered does not, and neither does one stopped by an outage before
    the broker's call. Some halts come before the call, and counting them errs
    toward cancelling every open leg, which leaves none open alone.

    `unread` says the journal could not be read after the platform's last step,
    so a cancel it sent of any leg, such as the kill switch's or a dead runner's,
    may have no answer unseen, and the same rule replaces the test.

    `early` says the page goes out before the platform's own cancels of these
    legs, so the same rule replaces the test, with no reason given.
    """
    opened = (
        f"On the broker's site, {' and '.join(names)} each count as open where the site lists it "
        "and does not show it fully filled, cancelled, rejected or expired, so a leg partly filled "
        "is open and one it does not list is neither open nor filled. "
    )
    if unanswered or unread or early:
        sent = (
            f"The platform sent or tried to send a cancel of {' and '.join(unanswered)}, and this "
            "page holds no answer to it, so the broker may still act on it. "
            if unanswered
            else ""
        )
        if unread:
            sent += (
                "The journal could not be read, so a cancel the platform sent of any of them may "
                "have no answer, and the broker may still act on it. "
            )
        return (
            f"{opened}{sent}Where the site shows any leg of the pair fully filled, leave the rest "
            "to fill and take no step there. Otherwise cancel each one still open at once, "
            "since the platform does not resend"
        )
    return (
        f"{opened}Where every one is open or fully filled and none has a cancel pending, the pair "
        "is whole and needs no step there. Otherwise cancel each one still open at once, since "
        "the platform does not resend"
    )


def leg_name(order: OrderIntent, shown: str) -> str:
    """A leg as the step names it: `shown`, its id on the site, then side, shares and instrument."""
    side = "buy" if order.qty > 0 else "sell"
    return f"{shown} to {side} {abs(order.qty)} {order.instrument}"


def pulled_step(shown: str) -> str:
    """The step under a pulled kill switch for a cancel of the leg `shown` that has no answer.

    The switch cancels legs of a whole pair on purpose, so the step is to
    cancel that leg and every other order still open, with no test for a
    whole pair.
    """
    return (
        f"on the broker's site cancel {shown} and every other order still open in the account at "
        "once, a leg of a pair with a filled partner included, since the platform does not resend"
    )
