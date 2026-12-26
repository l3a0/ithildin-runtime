"""`ithildin promotion pause` and `ithildin promotion resume`: the pause on promotion to paper.

A rollback blocks the one digest it replaced, and the owner's next merge builds a new digest
that can carry the same fault, which the promotion job would promote that night. A pause stops
that. While it stands, every run of the promotion job that reaches the pause check refuses for the
reason `promotion-paused`, which pages. A run that ends earlier, because paper already holds
shadow's digest or the digest waits, reports no refusal, and the alarm stays set while refusals
repeat, so the record, not the pages, says whether a pause stands.
`runtime.promotion.not_paused` reads it, at the promotion's step 8, its last read before
it writes.

Of the stops a person can set, only the pause holds a release back. Nothing that stops paper
itself does, such as an open halt or a set kill switch, because a stop stands whichever release
runs.

1. **One record, in paper's bucket.** `core.promotion_pause_key` names it, under `release/`
   but outside the bucket's create-only prefixes, so it can be lifted. The bucket's policy
   refuses its write and its delete to every principal but the owner's role.
2. **A pause is created once.** `pause` creates the record with who set it, from STS, when, and
   why. Where one already stands, it says who set it and why, and writes nothing, so a rerun
   after a write with no answer finds its own.
3. **A resume deletes the record it read.** `resume` reads the record's tag and deletes on it,
   so a pause set again in between is not lifted by an older read. The bucket keeps the
   deleted version, which records the pause after it is lifted.
4. **Neither is journaled.** A pause holds no account's money and no account's state, so it
   writes no journal entry and runs no release check: no release reads it, only the promotion
   job on `main`'s head does.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC

from ithildinruntime.core import (
    ACCOUNTS,
    Account,
    BlobMissing,
    KeyExists,
    StaleTag,
    StoreError,
    promotion_pause_key,
    sha256_of,
)

from .clears import Tools, _caller, _who
from .release_check import Refused, Unreachable

__all__ = ["PAUSE_FORMAT", "paper_account", "promotion_pause", "promotion_resume"]

PAUSE_FORMAT = 1

Say = Callable[[str], None]


def paper_account() -> Account:
    """The account whose bucket holds the pause: paper's, the one environment promotion reaches."""
    found = [a for a in ACCOUNTS.values() if a.environment == "paper"]
    if len(found) != 1:
        raise Refused(f"the account table names {len(found)} paper accounts, and a pause needs one")
    return found[0]


def promotion_pause(tools: Tools, why: str, say: Say) -> None:
    """Create the pause on promotion, or say who set the one that stands."""
    key = promotion_pause_key()
    by = _caller(tools)
    at = tools.now().astimezone(UTC).isoformat().replace("+00:00", "Z")
    record = {"format": PAUSE_FORMAT, "by": by, "at": at, "why": why}
    data = (json.dumps(record, sort_keys=True) + "\n").encode()
    try:
        tools.store.create(key, data, sha256_of(data))
    except KeyExists:
        say(f"nothing to do: {_standing(tools, key)}")
        return
    except StoreError as error:
        raise _said(error, f"the pause at {key} may not have been written", "written") from None
    say(
        f"paused promotion to paper at {key}, by {_who(by)}. Every promotion run that reaches "
        "the pause check refuses, for promotion-paused, until `ithildin promotion resume` lifts it"
    )


def promotion_resume(tools: Tools, say: Say) -> None:
    """Delete the pause on promotion that stands, on the tag read, or say none stands."""
    key = promotion_pause_key()
    try:
        stored = tools.store.head(key)
    except BlobMissing:
        say(f"nothing to do: no pause on promotion stands at {key}")
        return
    except StoreError as error:
        raise _said(error, f"the pause at {key} could not be read") from None
    standing = _standing(tools, key)
    try:
        tools.store.delete_if_match(key, stored.etag)
    except BlobMissing:
        say(f"nothing to do: the pause at {key} is gone already")
        return
    except StaleTag:
        raise Refused(
            f"a pause was set again at {key} after this read, so it still stands. Run "
            "`ithildin promotion resume` again, which says who set it and lifts the one it reads"
        ) from None
    except StoreError as error:
        raise _said(error, f"the pause at {key} may not have been lifted", "lifted") from None
    say(
        f"lifted the pause on promotion at {key}, which {standing}. The next promotion run "
        "promotes shadow's release once its other checks pass"
    )


def _standing(tools: Tools, key: str) -> str:
    """Who set the pause that stands, when and why, in words, or that its record cannot be read."""
    try:
        record = json.loads(tools.store.get(key))
        return (
            f"a pause stands, set by {_who(str(record['by']))} at {record['at']}, because "
            f"{record['why']}"
        )
    except (StoreError, BlobMissing, ValueError, KeyError, TypeError):
        return "a pause stands, whose record cannot be read"


def _said(error: StoreError, what: str, done: str | None = None) -> Refused | Unreachable:
    """A refusal by policy names who may, and any other answer asks for a rerun."""
    if error.answer.startswith("403"):
        left = "" if done is None else f", so it was not {done}"
        return Refused(
            f"{what}: the store refused this login ({error.answer}){left}. The bucket lets the "
            "owner's role alone write or delete the pause, so run it again under that role"
        )
    return Unreachable(
        f"{what} ({error.answer}). Run the command again once the store answers. A rerun reads "
        "what is stored first"
    )
