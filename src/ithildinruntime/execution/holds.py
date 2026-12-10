"""The account's hold: a halt in its halts folder that every later decision reads until a clear.

docs/design.md's `### Rule 7: a halt is final for its decision` gives the rule,
and `core.holding` says which faults hold. A fault of a holding cause does three
things, in order, and then halts its own decision as before.

1. It reads the hard caps, through `core.holds`, and writes nothing where the
   caps leave its cause out. Its decision still halts.
2. It writes a `HoldBlob` at `account_halt_key(account, "execution", cause,
   decision time, 1)` with `core.Storage.hold_create`. A blob already there
   stands for it, so two faults of one cause in one decision write one hold. A
   write S3 refuses or does not answer is held by the process, which the receive
   loop keeps alive until S3 stores it, and execution's controls read a held
   blob in the account's folder as standing, so the next decision in this
   process halts too. A process that ends first, by a crash or a kill, loses
   the hold, so the halt and its page tell the owner to pull the kill switch.
3. It journals a `hold` entry naming the halt's firing, unless the journal names
   it already. An entry the journal does not take is left to `journal_holds`,
   which recover runs at each decision and which journals one for any blob in
   the account's halts folder that no entry names.

The key names the decision, which halts whatever the blob says, so a clear that
releases it releases nothing later. Every later decision has a key of its own.

The words each step returns are added to the halt's reason, so the halt says
whether the account is held, where, and what a person does.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from ithildinruntime.core import (
    Alarm,
    BlobStore,
    Clears,
    Clock,
    Halt,
    HaltRecord,
    Holding,
    Storage,
    StoreError,
    account_halt_key,
    account_halts_prefix,
    encode,
    find_in,
    firing_of,
    holds,
)
from ithildinruntime.core.switch import pull_step
from ithildinruntime.journal import HoldEntry, Journal, NumberTaken, View

from .alarms import HELD
from .patience import Tries, code_of

__all__ = [
    "COMPONENT",
    "HOLD_FORMAT",
    "HoldBlob",
    "held",
    "hold",
    "holding_keys",
    "journal_holds",
]

# The component a hold's key names.
COMPONENT = "execution"
HOLD_FORMAT = 1
# How many views one entry is tried on, since another writer can take each number.
_VIEWS = 4
# What a hold S3 has not stored adds: only this process's memory holds it, so a crash, a kill or
# a lost machine before S3 stores it lets the next process trade.
# The kill switch entry that pull goes under, which a person clears once S3 stores the hold.
LOST_ENTRY = "hold-unstored"


def _lost(account: str) -> str:
    return (
        ". A process that ends before S3 stores it loses the hold, so pull the account's kill "
        f"switch at once with {pull_step(account, LOST_ENTRY)}, and clear that entry once "
        "`ithildin status` shows the hold stored"
    )


@dataclass(frozen=True)
class HoldBlob:
    """The halt a fault of a holding cause stores in the account's halts folder.

    `format` is `HOLD_FORMAT`. `cause` is the cause word its key carries, and
    `decision_at` the decision whose fault wrote it. `halt` is the decision's
    halt, its reason saying what was found, as a stored halt's record does.
    """

    format: int
    account: str
    cause: str
    decision_at: datetime
    halt: HaltRecord


def hold(
    store: BlobStore,
    storage: Storage,
    journal: Journal,
    clock: Clock,
    alarm: Callable[[Alarm], str],
    account: str,
    cause: str,
    at: datetime,
    reason: str,
    tries: Tries,
    force: str | None = None,
) -> str:
    """Hold `account` on a fault of `cause` at the decision `at`, and say what the halt adds.

    `reason` is the fault's own halt reason. It never raises, since the fault's
    halt is what its caller raises: a step that fails says so in the words. A
    hold written pages once, through `alarm`, naming its firing, its cause and
    who may clear it, which the caps decide.

    `force`, where given, says why the account holds whatever the caps'
    `holding_causes` says, as a breaker past its count of releases, or with
    its releases unreadable or broken, does under #511. The caps still say who may clear it.
    """
    return held(store, storage, journal, clock, alarm, account, cause, at, reason, tries, force)[1]


def held(
    store: BlobStore,
    storage: Storage,
    journal: Journal,
    clock: Clock,
    alarm: Callable[[Alarm], str],
    account: str,
    cause: str,
    at: datetime,
    reason: str,
    tries: Tries,
    force: str | None = None,
    lost: str | None = None,
) -> tuple[bool, str]:
    """`hold`, and whether the account is held, in S3 or in this process alone.

    `lost`, where given, replaces the step to pull the kill switch at once that
    a hold S3 did not store pages, for a caller that knows the store is down.
    """
    lost_step = _lost(account) if lost is None else lost
    found = holds(lambda k: tries(lambda: find_in(store.get)(k)), account, cause)
    if not found.holds and force is not None:
        found = Holding(True, f"{force}, which holds whatever holding_causes says", False)
    if not found.holds:
        return False, f". {found.why}, so this halts its decision alone"
    key = account_halt_key(account, COMPONENT, cause, at, 1)
    firing = firing_of(key, account)
    assert firing is not None
    who = Clears.OWNER if found.owner_only else Clears.OPERATOR
    if any(ref.key == key for ref in storage.unstored()):
        return True, (
            f". The account is held at {key}, which this process holds until S3 stores it"
            f"{lost_step}"
        )
    blob = HoldBlob(HOLD_FORMAT, account, cause, at, storage.halt_record(Halt(reason)))
    try:
        storage.hold_create(key, encode(blob))
    except Exception as error:
        said = error.reason if isinstance(error, Halt) else code_of(error)
        words = (
            f". The account is held at {key}, which S3 did not store, so this process holds it "
            f"and halts each later decision until S3 stores it: {said}{lost_step}"
        )
        return True, f"{words}{_paged(alarm, firing, cause, who, words)}"
    words = f". The account is held at {key} until {who} clears it, as {found.why}"
    if (failed := _journal(journal, clock, firing, reason, tries)) is not None:
        words = (
            f"{words}. Its hold entry was not journaled ({failed}), and the next recover does it"
        )
    return True, f"{words}{_paged(alarm, firing, cause, who, words)}"


def _paged(alarm: Callable[[Alarm], str], firing: str, cause: str, who: Clears, held: str) -> str:
    """Page the hold once, by its firing, and say what the halt adds where it could not."""
    reason = f"the hold {firing}, of the cause {cause}, refuses each decision until a clear{held}"
    return alarm(HELD(reason, scope=firing, clears=who))


def journal_holds(
    store: BlobStore, journal: Journal, clock: Clock, account: str, view: View, tries: Tries
) -> bool:
    """Journal a `hold` entry for each blob in the account's halts folder that `view` names none of.

    A halt written by a stage that could not journal it, or by another
    component, reaches the journal here. It says whether it journaled any, so
    its caller views the journal again. A store that does not list the folder
    raises its `StoreError`, and an entry the journal does not take raises
    `Halt` naming why.
    """
    prefix = account_halts_prefix(account)
    keys = tries(lambda: store.list(prefix, None))
    wrote = False
    for key in keys:
        firing = firing_of(str(key), account)
        if firing is None or firing in view.holds:
            continue
        reason = f"recover found {key} with no hold entry in the journal"
        if (failed := _journal(journal, clock, firing, reason, tries)) is not None:
            raise Halt(f"the hold entry of {key} was not journaled: {failed}")
        wrote = True
    return wrote


def _journal(journal: Journal, clock: Clock, firing: str, reason: str, tries: Tries) -> str | None:
    """Journal one `hold` entry unless the journal names its firing, and say why where it failed."""
    # Read once, so a retry of one append resends the same bytes, as `Journal.record` asks.
    entry, at = HoldEntry(firing, reason), clock.now()
    for _ in range(_VIEWS):
        try:
            view = tries(journal.view)
            if firing in view.holds:
                return None
            tries(lambda v=view: journal.record(v, entry, at))
        except NumberTaken:
            continue
        except StoreError as error:
            return code_of(error)
        except Halt as halt:
            return halt.reason
        return None
    return f"each of {_VIEWS} numbers it was tried at was taken"


def holding_keys(storage: Storage, account: str) -> Callable[[], list[str]]:
    """The keys of each hold this process holds that S3 has not stored, in the account's folder."""
    prefix = account_halts_prefix(account)
    return lambda: [ref.key for ref in storage.unstored() if ref.key.startswith(prefix)]
