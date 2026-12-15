"""Which faults hold an account until a person clears it, read from the account's hard caps.

docs/design.md's `### Rule 7: a halt is final for its decision` gives the rule.
A fault of a holding cause writes a halt in the account's halts folder, and
every later decision halts while the release test in `core.release` does not
release it. The set of holding causes is a value of the hard caps blob, so no
stage branches on which environment it runs in.

A cause holds where any of these is true.

1. The caps blob is missing, or the store cannot return it.
2. The caps' `release_needs_blob` reads as set, as it does wherever the field
   is absent, which is live. There every cause holds.
3. The caps' `holding_causes` is absent or cannot be read, which
   `parse_holding_causes` reads as every cause holding.
4. The caps' `holding_causes` names the cause.

So only a blob that sets `release_needs_blob` to `false` and lists the set can
leave a cause out, and then the fault halts its own decision alone. The set is
read where the fault writes its halt, so a halt already written keeps holding
after the owner narrows the set, until a person clears it.

`CAUSES` are the six cause words the owner's drafts for shadow and paper list.
`QUOTE_AGED` is the word of the two cases the 2026-11-26 ruling on #206 leaves
out of the hold off live, which no draft lists, so it holds only where rule 2
or an earlier one does.
`ACCOUNT_SETTINGS`, #659's account check, is not one of them either.
`execution/breaker.py`'s `CAUSES` holds two more, `broker_breaker` and
`store_breaker`, which no draft lists either.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import NamedTuple

from .broker import error_name
from .keys import caps_key
from .limits import parse_holding_causes, parse_release_needs_blob

__all__ = [
    "ACCOUNT_SETTINGS",
    "BOOK_DIFFERS",
    "CAUSES",
    "LOSS_UNREAD",
    "PRICE_KIND_UNSTATED",
    "QUOTE_AGED",
    "QUOTE_FAULT",
    "SNAPSHOT_UNSTORED",
    "UNMATCHED_ORDER",
    "Holding",
    "holds",
    "names_quote_fault",
    "names_unconfirmed_snapshot",
    "names_unstated_kind",
]

# An order the platform did not send, which the book's own halt holds whatever the set says.
UNMATCHED_ORDER = "unmatched_order"
# A snapshot that cannot be stored or confirmed.
SNAPSHOT_UNSTORED = "snapshot_unstored"
# A price of unstated kind.
PRICE_KIND_UNSTATED = "price_kind_unstated"
# A fault `core.quote_faults` gives at the gate's check of the plan, or in data's own check.
QUOTE_FAULT = "quote_fault"
# A book that disagrees with the broker.
BOOK_DIFFERS = "book_differs"
# A day's loss that cannot be read, which the send stage raises where it meets one, on an account
# whose journal holds a `sending` entry or where the reading never read the journal, such as on
# its own settle that halted or an account that cannot be used, as `execution/send.py`'s `_held`
# says.
LOSS_UNREAD = "loss_unread"
CAUSES = (
    UNMATCHED_ORDER,
    SNAPSHOT_UNSTORED,
    PRICE_KIND_UNSTATED,
    QUOTE_FAULT,
    BOOK_DIFFERS,
    LOSS_UNREAD,
)
# A broker account whose settings differ from what the caps pin, which #659's account check
# raises. Shadow's draft never lists it, so caps that need no release blob and write
# `holding_causes` hold nothing on it until the owner adds it, as #659's caps write does on paper.
ACCOUNT_SETTINGS = "account_settings"
# A quote that would not last its plan's sends, or that reaches its maximum age after the gate.
QUOTE_AGED = "quote_aged"

# The reasons that name a price of unstated kind: a bar's, as `data.source` and
# `core.valuing` word it, a quote's, as `core.quote_faults` words it, and the
# quote-kind contract's, as `data.source` words it. tests/test_holds.py builds
# each from its own code, so a reworded reason fails there.
_UNSTATED = re.compile(
    r"'s bar for [0-9]{4}-[0-9]{2}-[0-9]{2} has unstated "
    r"|'s quote is of unstated price kind"
    r"|data/quote_kinds\.csv states no price kind or no normal status of "
)


class Holding(NamedTuple):
    """Whether a cause holds an account, why in words a halt can carry, and who may clear it.

    `owner_only` is true wherever `release_needs_blob` does not read as `false`,
    so a clear needs the owner's release blob there.
    """

    holds: bool
    why: str
    owner_only: bool


# The reason `core.require_quote` gives for a quote `core.quote_faults` refuses, which data's own
# check of its quotes gives too, so a fault the gate never meets still holds.
_QUOTE_FAULT = re.compile(r"'s quote cannot be read: ")
# The reasons `data.stage` gives for a stored snapshot it could not read back as stored.
_UNCONFIRMED = re.compile(
    r" counts and could not be read to judge it| counts and was read back with SHA-256 "
)


def holds(find: Callable[[str], bytes | None], account: str, cause: str) -> Holding:
    """Whether a fault of `cause` holds `account`.

    `find` reads a key as `core.release.find_in` gives it: its bytes, `None`
    where the store holds no blob there, or an exception where it could not say.
    """
    key = caps_key(account)
    try:
        data = find(key)
    except Exception as error:
        said = f"{key} could not be read ({error_name(error)})"
        return Holding(True, f"{said}, and no clear releases it until it can", True)
    if data is None:
        said = f"{key} is missing, and no clear releases it until it is written"
        return Holding(True, said, True)
    if parse_release_needs_blob(data, account):
        return Holding(True, "the hard caps do not set release_needs_blob to false", True)
    named = parse_holding_causes(data, account)
    if named is None:
        return Holding(True, "the hard caps' holding_causes is absent or unread", False)
    if cause in named:
        return Holding(True, f"the hard caps' holding_causes names {cause}", False)
    return Holding(False, f"the hard caps' holding_causes leaves {cause} out", False)


def names_unstated_kind(reason: str) -> bool:
    """Whether a halt's reason names a price of unstated kind."""
    return _UNSTATED.search(reason) is not None


def names_quote_fault(reason: str) -> bool:
    """Whether a halt's reason names a quote that `core.quote_faults` refuses."""
    return _QUOTE_FAULT.search(reason) is not None


def names_unconfirmed_snapshot(reason: str) -> bool:
    """Whether a halt's reason says data could not read its stored snapshot back as stored."""
    return _UNCONFIRMED.search(reason) is not None
