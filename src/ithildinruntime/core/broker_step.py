"""The step a page gives a person at the broker for one strategy's pair of legs.

Two pages give it: the send stage's page when a plan stops with a leg that may
be alone at the broker, and the supervisor's page for a cancel left unsettled
past its deadline. Both state one rule from here, so a person who reads both
about one pair is never told two things.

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
A cancel the platform sent that never reached the broker shows no cancel
pending, and the rule reads that leg by what the site shows, since the platform
judged the pair broken from the journal and the broker may hold it whole.
"""

from __future__ import annotations

from .records import OrderIntent

__all__ = ["leg_name", "pair_step"]


def pair_step(names: list[str]) -> str:
    """The rule for the legs `names`, as a page gives it, with no cutoff."""
    return (
        f"On the broker's site, {' and '.join(names)} each count as open where the site lists it "
        "and does not show it fully filled, cancelled, rejected or expired, so a leg partly filled "
        "is open and one it does not list is neither open nor filled. Where every one is open or "
        "fully filled and none has a cancel pending, the pair is whole and needs no step there. "
        "Otherwise cancel each one still open at once, since the platform does not resend"
    )


def leg_name(order: OrderIntent, shown: str) -> str:
    """A leg as the step names it: `shown`, its id on the site, then side, shares and instrument."""
    side = "buy" if order.qty > 0 else "sell"
    return f"{shown} to {side} {abs(order.qty)} {order.instrument}"
