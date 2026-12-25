"""What holds an account until a person clears it: the loss stop's blob, and each open firing.

docs/halts-and-drills.md's `## How a sort runs` says what releases a firing,
and `release.py` holds the one test every reader asks. Two things live here
because more than one package reads them, and `core` is the one place they
can all import.

1. **`StopBlob`** is what `accounts/<account>/stop.json` holds. The latch in
   `execution` writes it when the loss stop fires, and `ithildin stop clear`
   in `runtime.ithildin` completes a firing the same way before it clears it.
   The codec writes a dataclass's fields alone, so the blob's bytes do not
   depend on the module the type lives in.
2. **`open_firings`** lists every firing that holds an account: each blob in
   the account's halts folder and in every strategy's halts folder, and each
   entry the journal keeps as unmatched or as a fill in dispute, that the
   release test does not release, and each `outside_fill` the owner's blob does
   not confirm.
   `ithildin halt clear` refuses a firing this list does not show, so a
   `clear` written for a name nothing raised yet never releases the halt that
   later takes the name, and it refuses an `outside_fill`, which no `clear`
   ends. `ithildin status` and `ithildin halt explain` show the same list.

A firing whose blob name is no firing's id stands for ever, since no `clear`
can name it, so the list shows it with no id and says so.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from .keys import account_halts_prefix, strategies_prefix
from .records import LossReading
from .release import Confirmation, ReleaseTest, firing_of, unconfirmed

__all__ = ["OpenFiring", "StopBlob", "open_firings"]


@dataclass(frozen=True)
class StopBlob:
    """What `stop.json` holds: the firing, and the number of its entry where one was stored."""

    firing: str
    account: str
    deployment: str | None
    run: str | None
    decision_at: datetime | None
    reading: LossReading | None
    reason: str
    fired: int | None


@dataclass(frozen=True)
class OpenFiring:
    """One firing that holds an account, and why the release test does not release it.

    - `firing` is its id, as a `clear` names it, or `None` for a blob whose
      name is no firing's id, which no `clear` can name.
    - `key` is the blob's key, or `None` for an entry of the journal's, which has none.
    - `why` says why it holds, in words that name a key, a SHA-256, or an
      error's type and the store's code, and never a blob's text.
    - `confirms` is true for an `outside_fill`, whose number `firing` then is.
      No `clear` ends it, since it holds until the owner's blob confirms it.
    """

    firing: str | None
    key: str | None
    why: str
    confirms: bool = False


def open_firings(
    keys: Callable[[str], Sequence[str]],
    find: Callable[[str], bytes | None],
    account: str,
    clears: Mapping[str, tuple[str | None, ...]] | None,
    entries: Mapping[int, Mapping[str, tuple[str | None, ...]]],
    confirmations: Mapping[int, Confirmation],
) -> tuple[OpenFiring, ...]:
    """Every firing that holds `account`, in the order a person reads them.

    - `keys` lists a prefix of the account's store, and raises where it cannot.
    - `find` reads a key, as `ReleaseTest` takes it.
    - `clears` is the journal's clears, as `View.clears` gives them, or `None`
      where the journal could not be read, which releases nothing.
    - `entries` maps the number of each unmatched entry and each fill in
      dispute to the clears journaled after it, as `View.entry_clears` gives
      them, since only those count.
    - `confirmations` maps each `outside_fill`'s number to what the owner's
      blob must hold, as `OutsideFill.confirmation` gives it.

    The account's own halts come first, then each strategy's in the order the
    store lists them, then those entries by number, then the
    `outside_fill` entries by number.
    """
    found: list[OpenFiring] = []
    test = ReleaseTest(find, account, clears)
    halts = [*keys(account_halts_prefix(account))]
    halts += [key for key in keys(strategies_prefix(account)) if "/halts/" in key]
    for key in halts:
        # Each halt goes through the one test every reader of a halts folder asks.
        standing = test.standing([key], "")
        if standing is None:
            continue
        firing = firing_of(key, account)
        if firing is None:
            why = "its name is no firing's id, so no clear can name it"
        else:
            why = standing[1] or test.why_held(firing) or "no clear names it"
        found.append(OpenFiring(firing, key, why))
    for seq in sorted(entries):
        firing = str(seq)
        named = None if clears is None else entries[seq]
        why = ReleaseTest(find, account, named).why_held(firing)
        if why is not None:
            found.append(OpenFiring(firing, None, why))
    for seq in sorted(confirmations):
        why = unconfirmed(find, account, confirmations[seq])
        if why is not None:
            found.append(OpenFiring(str(seq), None, why, confirms=True))
    return tuple(found)
