"""`ithildin switch pull|clear` and `ithildin strategy off|on`: a person's stop and its release.

docs/what-a-person-runs.md's `##### Stop trading` and `##### Resume trading`
say what each does for a person. Four rules hold for all four.

1. **A stop waits on nothing but its session.** Opening the account's session
   asks STS to assume the account's role once, as `_tools` in `__init__.py`
   says, and a stop cannot write without it. Then `switch pull` and
   `strategy off` write their blob first, before STS names the caller, before
   `release_check.check` and before the journal is read, because the blob is
   what stops trading: execution reads `switch.json` and `off.json` before each
   order. Only the
   entry waits on those. Where one refuses or does not answer, the command
   says the stop stands unjournaled and why, and where an append of the entry
   gets no answer, it reads the journal and says whether the entry is there,
   or that it cannot tell. `switch clear` and
   `strategy on` resume trading, so they run the check before they write.
2. **A switch-off says what it stopped.** Execution reads the off switches of
   the strategies its account runs, so an `off.json` under any other name stops
   nothing. `strategy off` cannot wait to learn which names those are. So it
   writes the switch for any name of the right form, and then looks the name up
   where `running.py` reads what an account runs, and in the journal. It says
   the strategy is switched off only once one of them names it. Where the
   image's strategies run, it also asks GitHub whether this checkout lists them
   as the running release does, before it says a name is wrong. `Nothing` and
   `Unsure` are its two other endings, each with an exit code of its own.
   `strategy on` starts something, so it refuses until it has read what the
   account runs. It also removes a switch under a name nothing runs.
3. **A blob is named by its tag and stored time**, as `core.read_kill_switch`
   names a pull, and each entry names the version it is about. Each stop is a
   version of its own: `switch pull` and `strategy off` write one on every run,
   and journal that one. `switch pull` writes its pull beside every entry
   that stood, under its own name, as `core.switch` says. A release that dies
   between its two writes is finished by a rerun, which finds its entry
   already journaled and only writes.
4. **Each write over a blob carries `If-Match`** on the tag the run read, so a
   pull or a switch-off that lands after the read survives it. `switch clear`
   rewrites the switch without its own entry where another stands, and
   deletes it only where its entry is the last, so it never ends another
   cause's pull.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import NoReturn

from ithildinruntime.core import (
    NO_CLEAR,
    SWITCH_ENTRIES,
    SWITCH_PULLS,
    UNNAMED,
    Account,
    BlobMissing,
    BlobStore,
    BodyUnreadable,
    Conflict,
    Halt,
    KeyExists,
    Mode,
    StaleTag,
    StoredBlob,
    StoreError,
    SwitchEntry,
    SwitchPull,
    body_bytes,
    cancel_cutoff,
    is_name,
    is_retired_firing,
    is_switch_name,
    kill_switch_key,
    off_switch_key,
    read_body,
    sha256_of,
    strategy_halts_prefix,
    switch_deadline,
)
from ithildinruntime.core.broker_step import NO_SITE, site_step
from ithildinruntime.journal import (
    REASON_LIMIT,
    Journal,
    NumberTaken,
    Record,
    StrategyOffEntry,
    StrategyOnEntry,
    SwitchClearNamedEntry,
    SwitchPullNamedEntry,
    View,
    cancels_done,
    closing_of,
    standing_pulls,
    working_closes,
)

from .clears import Say, Tools, _bounds, _caller, _open, _store_said, _view, _who
from .reads import _at
from .release_check import Refused, Unreachable, check, pinned
from .running import TABLE, Answer, Runs, held_by, in_force_on, running_now, same_files, unanswered

__all__ = [
    "STOP_REASON",
    "Nothing",
    "Unserved",
    "Unsure",
    "strategy_off",
    "strategy_on",
    "none_runs",
    "not_next",
    "switch_clear",
    "switch_pull",
    "unopened",
]

# The reason a stop journals when the person gives none, because stopping should never be slow.
STOP_REASON = "stopped from the command line, with no reason given"
# How many views one command's entry is tried on, since another writer can take each number.
_VIEWS = 8
# How much of a name the form refuses a pull's line shows.
_SHOWN = 80
# The modes whose runs build no broker, so no order rests there: `runtime/execution_worker.py`'s
# `_brokers` halts on each, and tests/test_ithildin_switches.py holds the two the same. Shadow
# builds the simulated broker and paper Alpaca's adapter, so none is left. The tool reaches no
# live account.
_NO_BROKER: frozenset[Mode] = frozenset()
# A person's steps at the broker's own console, which shadow's simulated broker has none of.
_CONSOLE = "cancel each order still open at the broker's own console"
# What a cancel there alone leads to, since it matches nothing the journal holds.
_ALONE = "leaves the account halted until a kill switch pull settles it"
_RESTING = f"cancel what rests at the broker's own console, which {_ALONE}"
# The runbook's first rule for a pull by hand never writes over a standing kill switch.
_BY_HAND = (
    "where no kill switch stands at {key}, or whether one does cannot be told, write the kill "
    "switch blob by hand under the owner's role, the one person's credential {env}'s bucket "
    "admits, as the two rules docs/what-a-person-runs.md gives under `ithildin switch pull` for "
    "when the tool cannot run say"
)


# Where a kill switch stood and nothing was written, the stop holds no entry of its own in it.
_TELL = (
    "tell the owner what was written, or, where a kill switch stood and nothing was written, that "
    "this stop holds no entry in it, so a clear of the entries that stand ends this stop too"
)


def _by_hand(account: Account) -> str:
    """The write of the kill switch by hand, owed only where none stands or that cannot be told."""
    return _BY_HAND.format(key=kill_switch_key(account.name), env=account.environment)


def in_force(account: str, strategy: str | None = None) -> tuple[str, str, str]:
    """The words with which a line says a stop of `account` is in force.

    The first says this run's own write landed, the second that a stop stands,
    and the third that it goes on standing. A pull, where `strategy` is None,
    says them of the kill switch, and a switch-off of `strategy`. Every line of
    `switch pull` and `strategy off` that says a stop is in force builds its
    words here, so a line about a write the run could not confirm can be checked
    for all three. `switch clear` and `strategy on` keep words of their own,
    since each of their lines follows a read that shows the stop standing.
    """
    if strategy is None:
        return (
            f"the kill switch of {account} is pulled",
            "the kill switch is pulled",
            "stays pulled",
        )
    return (f"{strategy} is switched off on {account}", f"{strategy} is off", "stays off")


def switch_pull(tools: Tools, account: Account, given: str, reason: str, say: Say) -> None:
    """Add this run's pull to the kill switch under its name, journal it, and say if it was served.

    `given` is the `--name` the person gave, or empty. A name the form refuses,
    `unnamed` and none at all each take a name of the run's own, which the run
    prints, so a stop never refuses on its name. Once the session is open, the
    pull is written before anything else is asked: before STS names the
    caller, before the release check and before the journal is read, so none
    of them can keep the switch from landing. It then reads back the version
    that stands. Where that version holds this run's random value, the run
    journals `switch_pull_named` naming it, even where another cause rewrote
    the blob first. Where it does not, a clear took this run's entry first, and
    the run journals nothing. Whether or not this pull is journaled, the run
    then reads the journal once for execution's `switch_done` of its version,
    or of a later one, as `_served` says.
    """
    key = kill_switch_key(account.name)
    name, why = _pull_name(given)
    if why:
        say(why)
    pull = SwitchPull(reason[:REASON_LIMIT], tools.now(), secrets.token_hex(16))
    landed, standing, staying = in_force(account.name)
    stands = f"{standing} and {staying}"
    try:
        written, replaced = _add(tools.store, key, account, name, pull)
    except (Refused, Unreachable) as error:
        if account.mode in _NO_BROKER:
            raise
        if isinstance(error, _Stands):
            # The switch stands as it was, so no write by hand is owed, and on shadow no step.
            if account.mode is Mode.SHADOW:
                raise
            raise _Stands(f"{error}. Meanwhile, {_CONSOLE}") from None
        # Exit 4 means a pull stands, so a write that may not have landed keeps its own code.
        raise type(error)(f"{error}. {_meanwhile(account, None)}") from None
    pulled = f"{landed}: {key} holds a new version with the entry {name}"
    if replaced is None:
        say(pulled)
    else:
        say(f"{pulled}, beside the entries {', '.join(sorted(replaced))}")
    try:
        found = _read(tools.store, key, account)
    except StoreError as error:
        said = (
            f"{stands}, but {key} could not be read back ({error.answer}), so this pull is not "
            "journaled and its cancels cannot be read for. A rerun under the same name adds and "
            "journals a pull of its own"
        )
        if account.mode in _NO_BROKER:
            raise _said(error, said) from None
        raise Unserved(f"{said}. Meanwhile, {_console(account, name=name)}") from None
    if found is None:
        raise Refused(
            f"{key} was deleted before this run read it back, so the switch is clear and this "
            f"pull is not journaled. Run `ithildin switch pull --account {account.name} --name "
            f"{name}` again to pull it"
        )
    stored = found.stored
    entry = None if found.entries is None else found.entries.get(name)
    if entry is None or all(p.nonce != pull.nonce for p in entry.pulls):
        raise Refused(
            f"the version of {key} stored {_at(stored.stored_at)} no longer holds this run's pull "
            f"under {name}, which a clear or a write by hand took first, so this pull is not "
            f"journaled. The switch {staying} only while another entry stands, which "
            f"`ithildin status --account {account.name}` lists. Pull again if this cause still "
            "stands"
        )
    created = replaced is None and stored.etag == written
    say(f"the version holding this pull was stored {_at(stored.stored_at)}")
    failed: Refused | Unreachable | None = None
    try:
        by = _caller(tools)
        check(tools.store, account, ["switch_pull_named"], tools.github, tools.now())
        record = SwitchPullNamedEntry(
            stored.etag, stored.stored_at, name, pull.nonce, created, reason, by
        )
        _bounds(record)
        mine = (stored.etag, stored.stored_at, name, pull.nonce)
        seq, journaled = _journal(
            tools,
            account,
            record,
            lambda e: (
                isinstance(e, SwitchPullNamedEntry)
                and (e.switch, e.pulled_at, e.name, e.nonce) == mine
            ),
            "the pull",
        )
        say(_journaled(seq, journaled, by, "the pull"))
    except (Refused, Unreachable) as error:
        failed = _unjournaled(error, stands, f". {_PULL_RERUN}")
    _served(tools, account, stored, say, failed, name)


class _Stands(Refused):
    """A pull that wrote nothing over a switch standing as it was: a cap, or an unreadable body."""


def _pull_name(given: str) -> tuple[str, str]:
    """The entry's name a pull takes, and the line that says why where it is not `given`."""
    if is_switch_name(given) and given != UNNAMED:
        return given, ""
    name = f"pull-{secrets.token_hex(6)}"
    if not given:
        return name, f"this pull takes the name {name}, since none was given"
    shown = given if len(given) <= _SHOWN else f"{given[:_SHOWN]}..."
    return name, (
        f"this pull takes the name {name}, since {shown!r} is not a name an entry takes: 1 to 64 "
        "lowercase letters, digits and hyphens, starting with a letter or a digit, other than "
        f"{UNNAMED}"
    )


@dataclass(frozen=True)
class _Switch:
    """One read of the switch: the version `head` names, and its body's entries.

    `entries` is `None` where the body is unreadable, case 2 of `core.read_body`,
    and `why` then says why.
    """

    stored: StoredBlob
    entries: Mapping[str, SwitchEntry] | None
    why: str = ""


def _read(store: BlobStore, key: str, account: Account) -> _Switch | None:
    """The switch as `head` names it and `get` holds it, or `None` where no switch stands.

    `get` returns no tag, so a body is taken only where its SHA-256 is the one
    `head` gave, or the pair is read again. Without that, a write could land on
    a tag whose body it never read, and drop another cause's entry. A store
    that does not answer raises its `StoreError`.
    """
    for _ in range(_VIEWS):
        try:
            stored = store.head(key)
        except BlobMissing:
            return None
        try:
            data = store.get(key)
        except BlobMissing:
            continue
        if sha256_of(data) != stored.ref.sha256:
            continue
        try:
            return _Switch(stored, read_body(data, account.name))
        except BodyUnreadable as error:
            return _Switch(stored, None, str(error))
    raise Unreachable(f"{key} changed between its tag and its body on each of {_VIEWS} reads")


def _add(
    store: BlobStore, key: str, account: Account, name: str, pull: SwitchPull
) -> tuple[str, Mapping[str, SwitchEntry] | None]:
    """Write the switch with this pull added, and give its tag and the entries it stood beside.

    It creates first, so an absent switch is written by one call that asks
    nothing first. Only where one already stands does it read it, and rewrite
    it on the tag it read with this pull added under `name`. A pull over a body
    from before named entries keeps that body's pull as `unnamed`. A pull over
    an unreadable body, or past a cap, writes nothing and refuses, since the
    switch stands either way.
    """
    _, standing, staying = in_force(account.name)
    pulled = f"{key} stands, so {standing}"
    status = f"`ithildin status --account {account.name}`"
    for _ in range(_VIEWS):
        body = body_bytes(account.name, {name: SwitchEntry((pull,))})
        try:
            return store.create(key, body, sha256_of(body)), None
        except KeyExists:
            pass
        except Conflict:
            # S3's 409: a conditional write raced this one, and this one did not land.
            continue
        except StoreError as error:
            if (mine := _own(store, key, body)) is not None:
                return mine, None
            raise _unsure(store, key, _pulled(account), error, "create") from None
        try:
            found = _read(store, key, account)
        except StoreError as error:
            refused = error.answer.startswith("403")
            answered = "refused" if refused else "gave no answer to"
            said = (
                f"{key} already held a version when this run tried to create it, so the kill "
                f"switch was pulled then, but the store {answered} this login's read of it "
                f"({error.answer}). So this pull under {name} is not recorded and nothing is "
                "journaled. A clear already under way may have ended what stood, so the switch "
                f"may not be pulled now. Run {status} to read whether it stands"
            )
            if refused:
                raise Refused(f"{said}. A rerun under this login gets the same answer") from None
            raise Unreachable(f"{said}. Run the command again once the store answers") from None
        if found is None:
            continue
        if found.entries is None:
            raise _Stands(
                f"{pulled} and {staying}, but its entries cannot be read ({found.why}), so "
                "this run wrote nothing and journals nothing. A rerun changes nothing. "
                f"{NO_CLEAR}"
            )
        entries = dict(found.entries)
        held = entries.get(name)
        if held is None and len(entries) >= SWITCH_ENTRIES:
            raise _Stands(
                f"{pulled}, but it holds {SWITCH_ENTRIES} entries, the most a switch keeps, so "
                f"this pull's reason under {name} is not kept and nothing is journaled. Run "
                f"{status} for what stands, clear an entry whose cause has ended, or pull under a "
                "name that stands"
            )
        if held is not None and len(held.pulls) >= SWITCH_PULLS:
            raise _Stands(
                f"{pulled}, but its entry {name} holds {SWITCH_PULLS} pulls, the most an entry "
                f"keeps, so this pull's reason is not kept and nothing is journaled. Run {status} "
                "for what stands, clear an entry whose cause has ended, or pull under another name"
            )
        entries[name] = SwitchEntry((*(held.pulls if held else ()), pull))
        body = body_bytes(account.name, entries)
        try:
            tag = store.replace_if_match(key, body, sha256_of(body), found.stored.etag)
        except (StaleTag, BlobMissing, Conflict):
            # Another pull or a clear landed after the read, or raced this write. Read what
            # stands and add this pull to it.
            continue
        except StoreError as error:
            if (mine := _own(store, key, body)) is not None:
                return mine, found.entries
            raise _unsure(store, key, _pulled(account), error, "rewrite") from None
        return tag, found.entries
    raise _unsure(store, key, _pulled(account), None)


def switch_clear(tools: Tools, account: Account, name: str, reason: str, say: Say) -> None:
    """Journal `switch_clear_named` for the entry `name`, then remove that entry.

    It rewrites the switch without its entry where other entries stand, and
    deletes it where its entry is the only one, which is the one write that
    resumes trading. Before that delete it folds the journal, and refuses where
    the fold names a pull standing under a name the body lacks, since an older
    checkout or a write by hand dropped it. It refuses a body whose entries
    cannot be read, and where a pull under its name landed after its first
    read. No command clears the switch out of the first two refusals yet, which
    #554 carries, so their lines say to tell the owner.
    """
    by = _caller(tools)
    key = kill_switch_key(account.name)
    check(tools.store, account, ["switch_clear_named"], tools.github, tools.now())
    journal = tools.journal(account)
    first: str | None = None
    journaled: set[str] = set()
    for _ in range(_VIEWS):
        view = _view(journal)
        try:
            found = _read(tools.store, key, account)
        except StoreError as error:
            raise _store_said(error, f"{key} could not be read") from None
        if found is None:
            say(f"nothing to do: the kill switch of {account.name} is not pulled")
            return
        stored = found.stored
        if found.entries is None:
            raise Refused(
                f"the kill switch of {account.name} is pulled, but its entries cannot be read "
                f"({found.why}), so this run {_nothing(journaled)} and the switch stays "
                f"pulled. A rerun changes nothing. {NO_CLEAR}"
            )
        entry = found.entries.get(name)
        if entry is None:
            say(
                f"nothing to do: no entry named {name} stands on the kill switch of "
                f"{account.name}, which stays pulled by {', '.join(sorted(found.entries))}"
            )
            return
        newest = entry.pulls[-1].nonce
        if first is None:
            first = newest
        elif newest != first:
            raise Refused(
                f"a pull under {name} landed after this run's first read, so this run removes "
                "nothing more and the switch stays pulled. Read why that pull was made, from "
                f"{_why_from(account, {name})}, before you clear {name} again"
            )
        ending = {name: entry.pulls}
        remaining = {n: e for n, e in found.entries.items() if n != name}
        if not remaining:
            _dropped(standing_pulls(view.persons.items()), found.entries, account, journaled)
        if not _cleared(tools, journal, view, stored, ending, reason, by, say):
            continue
        # Only a clear the journal holds is named on a later refusal, never one whose
        # number another writer took.
        journaled.add(name)
        if not remaining:
            say(_cancels(view, account, (stored.etag, stored.stored_at)))
        if _write(tools.store, key, account, stored, remaining, frozenset(ending), say):
            return
    raise Unreachable(
        f"other writers changed the kill switch or took the clear's number {_VIEWS} times in a row"
    )


def _nothing(journaled: set[str]) -> str:
    """What a refusal by name wrote: nothing, or only the clear an earlier pass journaled."""
    if not journaled:
        return "journals and deletes nothing"
    return (
        f"deletes nothing and journals nothing more. A clear of {', '.join(sorted(journaled))} "
        "on an earlier version stays journaled, and the journal reads it as made, though the "
        "switch may still hold that entry"
    )


def _why_from(account: Account, names: set[str]) -> str:
    """Where a person reads why a pull was made: `status`, and a hand-written body's note."""
    status = f"`ithildin status --account {account.name}`"
    if UNNAMED not in names:
        return status
    # A body written by hand keeps no reason `status` can show, so its writer's note to the
    # owner is where its cause is read.
    return f"{status}, or for a body written by hand, the note its writer sent the owner"


def _dropped(
    standing: Mapping[str, tuple[int, ...]],
    entries: Mapping[str, SwitchEntry],
    account: Account,
    journaled: set[str],
) -> None:
    """Refuse a delete where the journal says a pull stands under a name the body lacks."""
    lacking = sorted(set(standing) - set(entries))
    if lacking:
        named = "; ".join(
            f"{n}, at {', '.join(f'entry {s}' for s in standing[n])}" for n in lacking
        )
        raise Refused(
            f"the journal says pulls of the kill switch of {account.name} stand under names its "
            f"body lacks: {named}. An older checkout or a write by hand dropped them, so this run "
            f"{_nothing(journaled)} and the switch stays pulled. A rerun changes nothing. "
            f"{NO_CLEAR}"
        )


def _cleared(
    tools: Tools,
    journal: Journal,
    view: View,
    stored: StoredBlob,
    ending: Mapping[str, tuple[SwitchPull, ...]],
    reason: str,
    by: str,
    say: Say,
) -> bool:
    """Journal a clear of each name in `ending` on the version read, once, and say each cause.

    It gives `False` where another writer took an entry's number, so the
    caller reads again. A name already journaled for this version is only
    said, so a rerun journals nothing twice.
    """
    when = _at(stored.stored_at)
    for name, pulls in sorted(ending.items()):
        causes = "; ".join(_cause(p) for p in pulls)
        version = (stored.etag, stored.stored_at, name)
        done = _newest(
            view,
            SwitchClearNamedEntry,
            lambda e, v=version: (e.switch, e.pulled_at, e.name) == v,
        )
        if done is not None:
            say(
                f"entry {done[0]} already journals the clear of {name} on the version stored "
                f"{when}, by {_who(done[1].by)}, so this run only writes. It ends: {causes}"
            )
            continue
        nonce = next((p.nonce for p in reversed(pulls) if p.nonce), "")
        record = SwitchClearNamedEntry(stored.etag, stored.stored_at, name, nonce, reason, by)
        _bounds(record)
        try:
            ack, view = journal.record(view, record, tools.now())
        except NumberTaken:
            return False
        except Halt as halt:
            raise Refused(f"the journal refuses the clear: {halt.reason}") from None
        except StoreError as error:
            raise _store_said(
                error, "the clear may not have been journaled", "the clear was not journaled"
            ) from None
        say(
            f"entry {ack.seq} journals the clear of {name} on the version stored {when}, by "
            f"{_who(by)}. It ends: {causes}"
        )
    return True


def _cause(pull: SwitchPull) -> str:
    """One pull's cause as a clear prints it: its reason, and the tool's time where it has one."""
    when = "" if pull.at is None else f", pulled {_at(pull.at)} by the tool's clock"
    return f"{pull.reason or 'no reason kept'}{when}"


def _write(
    store: BlobStore,
    key: str,
    account: Account,
    stored: StoredBlob,
    remaining: Mapping[str, SwitchEntry],
    ended: frozenset[str],
    say: Say,
    again: bool = False,
) -> bool:
    """Rewrite the switch without the cleared entries, or delete it where none remain.

    It gives `False` where a later version stands, so the caller reads again
    and journals a try of its own against it. A write with no answer is
    settled by a read, as `_settle` says, and `again` marks the one write
    that read allows, so a store that keeps giving no answer ends the run.
    """
    try:
        if remaining:
            body = body_bytes(account.name, remaining)
            store.replace_if_match(key, body, sha256_of(body), stored.etag)
        else:
            store.delete_if_match(key, stored.etag)
    except (StaleTag, Conflict):
        return False
    except BlobMissing:
        if remaining:
            raise Refused(_gone(key, remaining, "was deleted under this run")) from None
        say(_gone(key, remaining, "was deleted under this run"))
        return True
    except StoreError as error:
        if error.answer.startswith("403"):
            raise Refused(
                f"the clear is journaled, but the kill switch at {key} still stands as it was, so "
                f"execution still reads it: the store refused this login's write ({error.answer}), "
                "and only a role the bucket's switch_clearer_arns names, today the owner's, may "
                "write it. Run the same command again under that role, and it only writes"
            ) from None
        if again:
            raise Unreachable(
                f"the clear is journaled, but its write to {key} got no answer twice "
                f"({error.answer}), and a read between them showed the switch as this run read "
                f"it. Run `ithildin status --account {account.name}` to read what stands, then "
                "run the command again"
            ) from None
        return _settle(store, key, account, stored, remaining, ended, say, error)
    _wrote(key, remaining, say)
    return True


def _wrote(key: str, remaining: Mapping[str, SwitchEntry], say: Say) -> None:
    if remaining:
        say(
            f"rewrote the kill switch at {key} without the cleared entry, so it stays pulled by "
            f"{', '.join(sorted(remaining))}"
        )
    else:
        say(f"deleted the kill switch at {key}")


def _gone(key: str, remaining: Mapping[str, SwitchEntry], how: str) -> str:
    """The line for a switch another writer deleted, naming any entries the run meant to keep."""
    if not remaining:
        return f"the kill switch at {key} {how}, so it writes nothing"
    return (
        f"the kill switch at {key} {how}, since another writer deleted it, so this run writes "
        "nothing and trading is no longer stopped by the switch. The entries this run meant to "
        f"leave standing are gone too: {', '.join(sorted(remaining))}. Tell the owner, who reads "
        "why each was pulled from its `switch_pull_named` entry in the journal and pulls again "
        "under each whose cause still stands"
    )


def _settle(
    store: BlobStore,
    key: str,
    account: Account,
    stored: StoredBlob,
    remaining: Mapping[str, SwitchEntry],
    ended: frozenset[str],
    say: Say,
    error: StoreError,
) -> bool:
    """Settle a clear's write that got no answer by reading the switch, never by a blind rewrite.

    The switch gone after a delete means the delete landed, and gone after a
    rewrite means another writer deleted it, so the run refuses, naming the
    entries it meant to keep. A later version holding none of
    the names the clear ends means the write landed, and where it holds other
    names, those keep the switch pulled. The same tag means the write did not
    land, so the run writes again on that tag, once. A later version that
    still holds a name the clear ends gives
    `False`, so the caller reads again: where that name holds the random value
    the run first read, it journals a try of its own against that version, and
    where it holds another, a pull under it landed after the read, and the
    caller leaves it and refuses.
    """
    try:
        found = _read(store, key, account)
    except StoreError as again:
        raise Unreachable(
            f"the clear is journaled, but its write to {key} got no answer ({error.answer}), "
            f"and reading it again got no answer ({again.answer}). Run `ithildin status --account "
            f"{account.name}` to read what stands, then run the command again"
        ) from None
    if found is None:
        if remaining:
            raise Refused(
                _gone(key, remaining, "is gone, which a read after a rewrite with no answer shows")
            )
        else:
            say(
                f"deleted the kill switch at {key}, which a read after a write with no answer shows"
            )
        return True
    if found.stored.etag == stored.etag:
        return _write(store, key, account, stored, remaining, ended, say, again=True)
    if found.entries is not None and not ended & set(found.entries):
        names = ", ".join(sorted(found.entries))
        if remaining:
            say(
                f"the clear's write to {key} landed, which a read after a write with no answer "
                f"shows. The switch stays pulled by {names}"
            )
        else:
            say(
                f"the clear's delete of {key} landed, which a read after a write with no answer "
                f"shows, and a later write pulled the switch again, so it is pulled by {names}"
            )
        return True
    return False


class Nothing(Exception):
    """A switch-off is stored under a name that nothing the account runs or holds has.

    Every place that can say was read, so the name is wrong, and no strategy was stopped.
    """


class Unsure(Exception):
    """A switch-off is stored, and no place read names its strategy, while another went unread.

    So whether it stops anything is not known.
    """


def strategy_off(
    tools: Tools, account: Account, strategy: str, reason: str, say: Say, known: str = ""
) -> None:
    """Write a new version of the strategy's `off.json`, look its name up, and journal it.

    Once the session is open, the version is written before anything else is
    asked, as `switch_pull`'s is, and over any that stands, so a `strategy on`
    that read an earlier version deletes nothing. A name of the wrong form is
    refused first, since no key can hold it. Each run is a switch-off of its
    own, so a version an earlier run left unjournaled is replaced and stays
    unjournaled.

    Then it looks for one place that says the account runs or holds the
    strategy. Only then does a line say the strategy is switched off. Without
    one, the version is journaled all the same, and the run ends with `Nothing`
    or `Unsure`. A caller that has looked the name up already gives what named
    it as `known`.
    """
    if not is_name(strategy):
        raise Refused(
            f"{strategy!r} can name no strategy, so this run wrote nothing and stopped nothing. "
            f"Give the name as `ithildin status --account {account.name}` lists it, or "
            f"{_whole(account)}"
        )
    key = off_switch_key(account.name, strategy)
    landed, standing, staying = in_force(account.name, strategy)
    try:
        written, replaced = _stop(
            tools.store,
            key,
            lambda: _blob(account, reason, strategy=strategy),
            _Stop(
                f"{strategy} is not off",
                f"{strategy} may not be off",
                f"`ithildin status --account {account.name}`",
            ),
        )
    except (Refused, Unreachable) as error:
        if account.mode in _NO_BROKER:
            raise
        step = _meanwhile(account, strategy, refused=isinstance(error, Refused))
        raise type(error)(f"{error}. {step}") from None
    beside = ", beside a switch-off already set" if replaced else ""
    say(f"{key} holds a new version{beside}")
    found = _Found(known, (), ()) if known else _look_for(tools, account, strategy, say)
    if found.by:
        say(f"{landed}, since {found.by} names it{found.beside}")
        _entered(tools, account, strategy, reason, written, f"{standing} and {staying}", say)
        return
    stays = f"the switch at {key} is stored"
    stray = (
        f"The switch at {key} stops nothing, and `ithildin strategy on --account {account.name} "
        f"--strategy {strategy} --reason <why>` removes it"
    )
    also = ""
    try:
        _entered(tools, account, strategy, reason, written, stays, say, matched=False)
    except _Gone as error:
        stays, stray = f"no switch stands at {key}", str(error)
    except (Refused, Unreachable) as error:
        also = f". Also, {error}"
    whole = _whole(account)
    if found.unread:
        why = "; ".join(f"{one.where}: {one.why}" for one in found.unread)
        raise Unsure(
            f"{stays}, and whether {account.name} runs or holds {strategy} is not known. No place "
            f"read names it, and not every place could be read: {why}. To be sure of a stop, "
            f"{whole}{also}"
        )
    raise Nothing(
        f"no strategy was stopped, because nothing {account.name} runs or holds is named "
        f"{strategy}. It runs or holds {', '.join(found.names) or 'none'}. Run this again with "
        f"the right name, or {whole}. {stray}{also}"
    )


def _whole(account: Account) -> str:
    return f"stop the whole account now with `ithildin switch pull --account {account.name}`"


@dataclass(frozen=True)
class _Found:
    """What names a strategy, or each name that was read and each place that was not.

    `beside` is what a stop adds: that the name comes from this checkout's list, or that
    the session under way does not run the strategy.
    """

    by: str
    names: tuple[str, ...]
    unread: tuple[Answer, ...]
    beside: str = ""


def _look_for(tools: Tools, account: Account, strategy: str, say: Say) -> _Found:
    """The first place that says `account` runs or holds `strategy`, of every one that can.

    The journal comes last, since it takes the longest to read. A fault in one place hides
    none of the others, and the switch is stored already, so nothing here refuses. Where only
    this checkout's list of the image's strategies says a name is wrong, the pinned release's
    has to agree.
    """
    read: list[Answer] = []

    def journal() -> list[Answer]:
        try:
            return [held_by(tools.journal(account).view())]
        except (Halt, StoreError) as error:
            return [Answer("the journal", error=error)]

    for ask in (lambda: running_now(tools, account), journal):
        answers = ask()
        # A plan says it for certain, and this checkout's list does not.
        for one in sorted(answers, key=lambda one: one.table):
            if strategy in one.names:
                beside = _not_yet(strategy, answers)
                if not one.table:
                    return _Found(one.where, (), (), beside)
                where = "this checkout's list of the image's strategies"
                return _Found(where, (), (), f", and the release may not{beside}")
        read += answers
    # The journal's entry asks GitHub too, so this line comes before either wait.
    say(
        f"no place read so far names {strategy}. To be sure of a stop without waiting on GitHub, "
        f"{_whole(account)}"
    )
    if any(one.table for one in read) and not any(one.error is not None for one in read):
        try:
            same_files(tools, TABLE)
        except (Refused, Unreachable) as error:
            read.append(Answer("the image's strategies", error=Halt(str(error))))
    return _Found(
        "",
        tuple(sorted({name for one in read for name in one.names})),
        tuple(one for one in read if one.error is not None),
    )


def _not_yet(strategy: str, answers: list[Answer]) -> str:
    """What a switch-off adds where the next session runs the strategy and the one under way does
    not, or is not known to."""
    coming, *rest = answers
    for one in rest:
        if strategy in coming.names and strategy not in one.names:
            if one.error is not None:
                return f". Whether {one.where} runs it is not known, because {one.why}"
            if one.names:
                return (
                    f". {one.where[:1].upper()}{one.where[1:]}, still under way, does not run it, "
                    "so this stops nothing before the next session"
                )
    return ""


class _Gone(Refused):
    """A switch-off's blob that was deleted before the run read it back, so none stands."""


def _entered(
    tools: Tools,
    account: Account,
    strategy: str,
    reason: str,
    written: str,
    stays: str,
    say: Say,
    matched: bool = True,
) -> None:
    """Journal the version of `off.json` this run wrote, then list the strategy's orders.

    `stays` is what a failure's line says stands. No sort runs yet, since #306
    builds it, so it lists the orders the journal holds open for the strategy.
    Where the switch-off ended a close after a broker's own trade with something
    still held, it says that no decision closes the rest until another trade of
    the broker's own is confirmed. Where nothing `matched` the name, it only
    journals, since no order of such a name can rest.
    """
    key = off_switch_key(account.name, strategy)
    try:
        stored = tools.store.head(key)
    except BlobMissing:
        if not matched:
            raise _Gone(
                f"The switch at {key} was deleted before this run read it back, so nothing is "
                "journaled"
            ) from None
        raise Refused(
            f"{key} was deleted before this run read it back, so {strategy} is on again and "
            f"nothing is journaled. Run `ithildin strategy off --account {account.name} "
            f"--strategy {strategy}` again to switch it off"
        ) from None
    except StoreError as error:
        rerun = ". A rerun writes and journals a switch-off of its own" if matched else ""
        raise _said(
            error,
            f"{stays}, but {key} could not be read back, so this switch-off is not journaled"
            f"{rerun}",
        ) from None
    if stored.etag != written:
        kept = f", and {strategy} stays off by that later version" if matched else ""
        say(
            "a later switch-off replaced this run's version before it was read back, so this run "
            f"journals nothing{kept}"
        )
        return
    version = (strategy, stored.etag, stored.stored_at)
    journal = tools.journal(account)
    try:
        by = _caller(tools)
        check(tools.store, account, ["strategy_off"], tools.github, tools.now())
        record = StrategyOffEntry(strategy, stored.etag, stored.stored_at, reason, by)
        _bounds(record)
        seq, entry = _journal(
            tools,
            account,
            record,
            lambda e: (
                isinstance(e, StrategyOffEntry) and (e.strategy, e.off, e.stored_at) == version
            ),
            "the switch-off",
        )
        say(_journaled(seq, entry, by, "the switch-off"))
    except (Refused, Unreachable) as error:
        # Another switch-off under a name nothing has would stop nothing either.
        raise _unjournaled(error, stays, f". {_OFF_RERUN}" if matched else "") from None
    if not matched:
        return
    try:
        view = _stop_view(journal)
    except (Refused, Unreachable) as error:
        if account.mode in _NO_BROKER:
            where = f"{account.environment} builds no broker yet, so no order rests there"
        elif account.mode is Mode.SHADOW:
            where = (
                f"stop the whole account with `ithildin switch pull --account {account.name}`, "
                f"which cancels what rests, since {NO_SITE}"
            )
        else:
            where = (
                "read what rests at the broker's own console, and stop the whole account with "
                f"`ithildin switch pull --account {account.name}`, which cancels it or says to "
                f"cancel it there. A cancel at the console alone {_ALONE}"
            )
        raise type(error)(
            f"{stays}, and entry {seq} journals it, but its open orders could not be listed: "
            f"{error}. Meanwhile, {where}"
        ) from None
    closing = closing_of(view, strategy)
    if closing is not None and closing.declined and closing.left != ():
        left = "anything it still holds" if closing.left is None else ", ".join(closing.left)
        may = (
            " An order of the close the broker already took may still fill, and `ithildin strategy "
            "on` refuses until it ends."
            if closing.working
            else ""
        )
        say(
            f"the close of what the broker's own trade left {strategy} is over, so until "
            f"another trade of the broker's own is confirmed, no decision closes {left} and no "
            f"page after a session's close names it.{may} "
            f"`ithildin strategy on --account {account.name} --strategy {strategy} --reason <why>` "
            "makes the next decision that runs it trade to its full target again, once nothing "
            "else stops the account"
        )
    say(_resting(view, strategy, account.mode))


def strategy_on(tools: Tools, account: Account, strategy: str, reason: str, say: Say) -> None:
    """Journal `strategy_on` naming the `off.json` it deletes, then delete it on its tag.

    It refuses a strategy with an unreleased firing of a strategy halt, naming
    each, other than a halt that retired it. Only the first session of a newer
    registration's sample ends that one, and its opening needs the strategy
    switched on, so refusing here would leave neither possible. It refuses one
    with an order of a close at the broker or unanswered too, since its fill
    would land in the target the next decision reopens, and a retired one still
    closing, since nothing would then sell what is left. Otherwise it ends a
    close still under way, and says so.

    It refuses until it has read what the next session runs and, for a name that
    session does not run, what the one under way does. A name nothing runs is taken
    only where an off switch stands under it, which it then removes.
    """
    key = off_switch_key(account.name, strategy) if is_name(strategy) else ""
    runs = in_force_on(tools, account, strategy)
    if not runs.by:
        if not key or _stored(tools.store, key) is None:
            raise Refused(f"{none_runs(account, strategy, runs)}, and no off switch is stored")
        say(
            f"nothing {account.name} runs is named {strategy}, so this run can only remove its "
            "off switch, and starts nothing"
        )
    elif not runs.next:
        say(not_next(strategy))
    by = _caller(tools)
    check(tools.store, account, ["strategy_on"], tools.github, tools.now())
    journal = tools.journal(account)
    for _ in range(_VIEWS):
        view = _view(journal)
        stored = _stored(tools.store, key)
        if stored is None:
            last = _newest(view, StrategyOnEntry, lambda e: e.strategy == strategy)
            said = f", and entry {last[0]} switched it on, by {_who(last[1].by)}" if last else ""
            say(f"nothing to do: {strategy} is not off on {account.name}{said}")
            return
        retired = _no_halt(tools, account, strategy, view)
        version = (strategy, stored.etag, stored.stored_at)
        done = _newest(
            view, StrategyOnEntry, lambda e, v=version: (e.strategy, e.off, e.stored_at) == v
        )
        closing = closing_of(view, strategy)
        ends = closing is not None and closing.left != () and not closing.declined
        # A pin moved since the first read may have made this a switch that stops something.
        if not runs.by:
            now = tuple(running_now(tools, account))
            for one in now:
                if one.error is not None:
                    raise unanswered(one)
            if (now, runs.release and pinned(tools.store)) != (runs.answers, runs.release):
                raise Refused(
                    f"what {account.name} runs has changed since this run began, so this removes "
                    "no switch. Run the command again"
                )
        if done is None:
            _no_close_order(account, strategy, view)
            if retired and ends:
                raise Refused(
                    f"the close of what the broker's own trade left {strategy} is not done, and "
                    f"{', '.join(retired)} retired it. A switch-on would end the close, and that "
                    "halt then stops every order, so nothing would sell what is left. Leave the "
                    f"strategy off. `ithildin status --account {account.name}` says where "
                    "that close stands"
                )
            record = StrategyOnEntry(strategy, stored.etag, stored.stored_at, reason, by)
            _bounds(record)
            try:
                ack, view = journal.record(view, record, tools.now())
            except NumberTaken:
                continue
            except Halt as halt:
                raise Refused(f"the journal refuses the switch-on: {halt.reason}") from None
            except StoreError as error:
                raise _store_said(
                    error,
                    "the switch-on may not have been journaled",
                    "the switch-on was not journaled",
                ) from None
            say(f"entry {ack.seq} journals the switch-on of {strategy}, by {_who(by)}")
            if ends:
                say(
                    f"this ends the close of what the broker's own trade left {strategy}, so "
                    "once nothing else stops the account, the next decision that runs it trades "
                    "from what it still holds to its full target"
                )
            elif closing is not None:
                say(
                    f"once nothing else stops the account, the next decision that runs {strategy} "
                    "trades from what it holds to its full target"
                )
        else:
            say(
                f"entry {done[0]} already journals this switch-on, by {_who(done[1].by)}, so this "
                "run only deletes"
            )
        if retired:
            say(
                f"{strategy} still sends no order: {', '.join(retired)} retired it, and only the "
                "first session of a newer registration's sample ends that. Not checked: whether "
                "main holds one"
            )
        _delete(
            tools.store,
            key,
            stored.etag,
            say,
            what=f"{strategy}'s off switch",
            later=(
                "a switch-off landed after this run's read, so the strategy stays off. Read why, "
                f"then run `ithildin strategy on --account {account.name} --strategy {strategy} "
                "--reason <why>` again"
            ),
            who="off_switch_clearer_arns",
        )
        return
    raise Unreachable(f"other writers took the switch-on's number {_VIEWS} times in a row")


def _no_close_order(account: Account, strategy: str, view: View) -> None:
    """Refuse a switch-on while an order of a close of `strategy` is at the broker or unanswered."""
    live = [order.intent.client_order_id for order in working_closes(view, strategy)]
    if live:
        raise Refused(
            f"{strategy} has an order of a close at the broker or unanswered: {', '.join(live)}. "
            "Its fill would land after the switch-on, in what the next decision trades from. "
            f"Leave it to fill, see with `ithildin status --account {account.name}` that it has "
            "ended, and run this again. Only the kill switch cancels it sooner"
        )


@dataclass(frozen=True)
class _Stop:
    """What an unconfirmed stop says: not in force, may not be, and the read that settles it."""

    off: str
    maybe: str
    status: str


def _pulled(account: Account) -> _Stop:
    """What a pull whose write is not confirmed says, as `_unsure` words it."""
    return _Stop(
        "the switch is not pulled",
        "the switch may not be pulled",
        f"`ithildin status --account {account.name}`",
    )


def _stop(
    store: BlobStore, key: str, data: Callable[[], bytes], said: _Stop
) -> tuple[str, StoredBlob | None]:
    """Write a new version of a stop's blob, and give its tag and the version it replaced, if any.

    It creates first, so an absent blob is written by one call that asks
    nothing first. Only where one already stands does it read that version's
    tag, and rewrite it on that tag. Every way it can end without a write it
    knows landed goes through `_unsure`, which reads the key before saying
    whether the stop is in force.
    """
    for _ in range(_VIEWS):
        body = data()
        try:
            return store.create(key, body, sha256_of(body)), None
        except KeyExists:
            pass
        except Conflict:
            # S3's 409: a conditional write raced this one, and this one did not land.
            continue
        except StoreError as error:
            if (mine := _own(store, key, body)) is not None:
                return mine, None
            raise _unsure(store, key, said, error, "create") from None
        try:
            was = store.head(key)
        except BlobMissing:
            continue
        except StoreError as error:
            raise _unsure(store, key, said, error, "read of the tag") from None
        try:
            return store.replace_if_match(key, body, sha256_of(body), was.etag), was
        except (StaleTag, BlobMissing, Conflict):
            # Another stop or a release landed after the read, or raced this write. Write a
            # version of this run's own over whatever stands.
            continue
        except StoreError as error:
            if (mine := _own(store, key, body)) is not None:
                return mine, was
            raise _unsure(store, key, said, error, "rewrite") from None
    raise _unsure(store, key, said, None)


def _own(store: BlobStore, key: str, body: bytes) -> str | None:
    """The tag of this run's own write that got no answer, where a read proves it landed.

    Each body holds a random value, so a version whose stored checksum is this
    body's is this run's and no other. A read that fails or shows another body
    proves nothing, which is all a refused write can leave.
    """
    try:
        stands = store.head(key)
    except StoreError:
        return None
    return stands.etag if stands.ref.sha256 == sha256_of(body) else None


def _unsure(
    store: BlobStore, key: str, said: _Stop, error: StoreError | None, step: str = "write"
) -> Refused | Unreachable:
    """A stop's write this run cannot confirm: read the key once, then say what stands.

    One rule holds: the tool says a stop is in force only where it knows its
    own write landed, which `_own` settles first, and never here. So a version
    a read shows here is another writer's, or one from
    before this run, which a release may already hold, so it says the stop may
    not be in force. A read that shows none says the stop is not in force,
    unless a create got no answer, which can still land after the read. A
    refusal by policy, 403, answers the same on every rerun, so it refuses.
    Anything else, other writers winning every try included, may answer on a
    rerun, which writes and journals a version of its own. `step` names what
    failed.
    """
    late = False
    if error is None:
        why = (
            f"other writers changed {key} {_VIEWS} times in a row, so this run's write did not land"
        )
    elif error.answer.startswith("403"):
        why = (
            f"the store refused this login's {step} of {key} ({error.answer}), and a rerun under "
            "it gets the same answer"
        )
    else:
        late = step == "create"
        why = f"this run's {step} of {key} got no answer ({error.answer})"
    check = f"Run {said.status} to read whether it stands"
    try:
        store.head(key)
    except BlobMissing:
        if late:
            what = (
                f"{why}. A read shows no version at {key}, but the write may still land, so "
                f"{said.maybe}. {check}"
            )
        else:
            what = f"{why}. A read shows no version at {key}, so {said.off}"
    except StoreError as again:
        answered = "refused" if again.answer.startswith("403") else "got no answer"
        what = f"{why}, and a read of {key} {answered} ({again.answer}), so {said.maybe}. {check}"
    else:
        what = (
            f"{why}. A read shows a version standing at {key}, but this run cannot tell it is its "
            f"own, and a release may already hold one from before this run, so {said.maybe}. "
            f"{check}. Nothing is journaled"
        )
    return _ended(what, error)


def _ended(what: str, error: StoreError | None) -> Refused | Unreachable:
    """`_unsure`'s line as the error its store answer calls for."""
    if error is not None and error.answer.startswith("403"):
        return Refused(what)
    if error is None:
        return Unreachable(f"{what}. Run the command again")
    return Unreachable(f"{what}. Run the command again once the store answers")


def _blob(account: Account, reason: str, strategy: str | None = None) -> bytes:
    """A stop's blob: a JSON object with a nonce, so each version has a tag of its own.

    S3's tag is the MD5 of a body stored in one part, so two pulls of the same
    bytes within one second, the stored time's grain, would read as one pull.
    Nothing reads the members, since the blob stops trading by standing. It
    names no caller, because the blob is written before STS names one, and the
    journal's entry names who. A reason past what an entry holds is cut to that
    length here, so the blob stays small, and the entry's own bound refuses it
    once the blob stands.
    """
    body = {
        "account": account.name,
        "reason": reason[:REASON_LIMIT],
        "nonce": secrets.token_hex(16),
    }
    if strategy is not None:
        body["strategy"] = strategy
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


# What a rerun of `switch pull` does, since each run is a pull of its own.
_PULL_RERUN = (
    "A rerun once that is fixed writes and journals a pull of its own, and this version stays "
    "unjournaled"
)
_OFF_RERUN = (
    "A rerun once that is fixed writes and journals a switch-off of its own, and this version "
    "stays unjournaled"
)


class _Unknown(Unreachable):
    """An append with no answer that a read of the journal could not settle."""


class _UnknownRefused(Refused):
    """The same, where the read of the journal was refused or halts, so a rerun meets it too."""


def _unjournaled(error: Refused | Unreachable, stands: str, rerun: str) -> Refused | Unreachable:
    """A failure after a stop's blob landed, saying the stop stands unjournaled and what to do.

    Every step after the blob goes through here: STS, the release check, the
    entry's bounds, and each read and append of the journal. Where an append
    got no answer and a read of the journal fails or does not show the entry,
    it says whether the stop is journaled is not known.
    """
    if isinstance(error, _Unknown | _UnknownRefused):
        known = Refused if isinstance(error, _UnknownRefused) else Unreachable
        return known(f"{stands}, but whether it is journaled is not known: {error}")
    return type(error)(f"{stands}, but it is not journaled: {error}{rerun}")


def _journaled(seq: int, entry: Record, by: str, what: str) -> str:
    """Say which entry journals the stop, and who wrote it where another run did."""
    who = entry.by if isinstance(entry, SwitchPullNamedEntry | StrategyOffEntry) else by
    if who == by:
        return f"entry {seq} journals {what}, by {_who(by)}"
    return f"entry {seq} already journals {what}, by {_who(who)}, so this run journals nothing more"


def _journal(
    tools: Tools,
    account: Account,
    record: Record,
    same: Callable[[Record], bool],
    what: str,
) -> tuple[int, Record]:
    """Append a stop's entry once, finding one for the same version on every view it reads."""
    journal = tools.journal(account)
    view = _stop_view(journal)
    for _ in range(_VIEWS):
        found = next(((n, e) for n, e in view.persons.items() if same(e)), None)
        if found is not None:
            return found
        try:
            ack, _ = journal.record(view, record, tools.now())
        except (NumberTaken, Conflict):
            # S3's 409 means nothing landed, as another writer's number does.
            view = _stop_view(journal)
            continue
        except Halt as halt:
            raise Refused(f"the journal refuses {what}: {halt.reason}") from None
        except StoreError as error:
            if error.answer.startswith("403"):
                raise _said(
                    error, f"{what} was not journaled", f"{what} was not journaled"
                ) from None
            # An append with no answer may have landed, so read the journal once to settle it.
            # An entry the read does not show can still land after it, so only a found entry
            # settles anything.
            rerun = (
                "Run the command again once the store answers, and it writes and journals a stop "
                "of its own"
            )
            try:
                view = journal.view()
            except Halt as halt:
                raise _UnknownRefused(
                    f"{what} may have been journaled ({error.answer}), and the journal could not "
                    f"be read again to tell: {halt.reason}. If it holds a kind this checkout does "
                    "not read, update the checkout"
                ) from None
            except StoreError as again:
                if again.answer.startswith("403"):
                    raise _UnknownRefused(
                        f"{what} may have been journaled ({error.answer}), and the store refused "
                        f"the read of the journal that would tell ({again.answer})"
                    ) from None
                raise _Unknown(
                    f"{what} may have been journaled ({error.answer}), and the journal could not "
                    f"be read again to tell ({again.answer}). {rerun}"
                ) from None
            found = next(((n, e) for n, e in view.persons.items() if same(e)), None)
            if found is not None:
                return found
            raise _Unknown(
                f"{what} got no answer ({error.answer}), and the journal does not show it yet, "
                f"though it may still land. {rerun}"
            ) from None
        return ack.seq, record
    raise Unreachable(f"other writers took the number of {what} {_VIEWS} times in a row")


class Unserved(Exception):
    """A pull stands, and no entry says execution's cancels for the pull are done.

    The tool ends with its own exit code, so the person, or a script, reads
    that a step is left: cancelling at the broker's own console, or on shadow
    pulling the switch again.
    """


def _served(
    tools: Tools,
    account: Account,
    pull: StoredBlob,
    say: Say,
    failed: Refused | Unreachable | None = None,
    name: str | None = None,
) -> None:
    """Read the journal once for the `switch_done` of this pull, at the cancels' deadline.

    The deadline is two minutes after the pull's stored time, or the session's
    cancel cutoff where that comes first. Past the cutoff, or where the session
    table cannot say when it falls, it names the console at once. Where the
    entry is not found, it raises `Unserved`, and where the pull's own entry
    was not journaled, it raises that failure after saying what the read found.
    """
    console = _console(account, name=name)
    if account.mode in _NO_BROKER:
        say(
            f"{account.environment} builds no broker yet, so no order rests there. Execution's "
            "pass pages that the run has no broker each time it runs while the switch stays "
            "pulled, so tell the owner"
        )
        if failed is not None:
            raise failed
        return
    try:
        cutoff = cancel_cutoff(pull.stored_at)
    except Halt as halt:
        _end(
            failed,
            f"the session table cannot say when the cancel cutoff falls ({halt}), so {console}",
        )
    if pull.stored_at >= cutoff:
        _end(
            failed,
            f"the pull is past its session's cancel cutoff, {cutoff.isoformat()}, so {console}",
        )
    now = tools.now()
    deadline = switch_deadline(pull.stored_at)
    if now < deadline:
        say(
            f"waiting until {deadline.isoformat()} for execution's entry saying the cancels are "
            "done. Stopping the wait leaves the pull standing"
        )
        try:
            tools.sleep((deadline - now).total_seconds())
        except KeyboardInterrupt:
            _end(failed, f"the wait was stopped before execution's entry was read, so {console}")
    try:
        view = tools.journal(account).view()
    except (StoreError, Halt):
        _end(failed, f"the journal could not be read for execution's entry, so {console}")
    seq = _done(view, pull)
    if seq is None:
        _end(
            failed,
            f"no entry says this pull's cancels are done by {deadline.isoformat()}, so {console}",
        )
    say(f"entry {seq} says execution's cancels for this pull are done")
    if failed is not None:
        raise failed


def _done(view: View, pull: StoredBlob) -> int | None:
    """The `switch_done` that covers `pull`'s cancels, under `journal.cancels_done`'s rule.

    Monitoring's watch pages under the same rule, so the two read one copy.
    """
    return cancels_done(view, pull.etag, pull.stored_at)


def _end(failed: Refused | Unreachable | None, said: str) -> NoReturn:
    """End a pull whose cancels are not confirmed, naming any failure of its own entry too.

    The unconfirmed cancels win, so code 4 always gives their step, which is
    the broker's console, or on shadow another pull, and the line also says
    why the pull is unjournaled.
    """
    if failed is not None:
        raise Unserved(f"{said}. Also, {failed}")
    raise Unserved(said)


def unopened(account: Account, strategy: str | None, error: Unreachable) -> Unreachable:
    """A stop whose account's session did not open, so this run wrote nothing.

    `strategy` is None for `switch pull` and the strategy for `strategy off`. The
    line says what this run did not do, since an earlier stop may still stand.
    The session's own line already names its cure, and where the login has
    expired or is missing, every step that reaches the bucket, by the tool or by
    hand, needs the same sign-in. So the line adds a step only where one needs no
    AWS sign-in: the broker's own console, on an account with a broker.
    """
    what = (
        "this run did not pull the switch"
        if strategy is None
        else f"this run did not turn {strategy} off"
    )
    said = f"{error}. Nothing was written, so {what}"
    if account.mode in _NO_BROKER or account.mode is Mode.SHADOW:
        return Unreachable(said)
    step = _CONSOLE if strategy is None else _RESTING
    return Unreachable(f"{said}. Meanwhile, {step}")


def _meanwhile(account: Account, strategy: str | None, *, refused: bool = False) -> str:
    """A person's step while a stop of the switch, or of `strategy`, may not be in force.

    Where the store `refused` a strategy's switch-off on an account with a
    broker, a pull under the same login meets the same refusal, so the step is
    the kill switch written by hand first, where none stands or whether one
    does cannot be told, then the broker's console. A switch-off reads no kill
    switch, so its step first sends the person to read it. Shadow's line keeps
    the pull, as before #153, and the pull's own refusal names the kill switch
    written by hand on the same condition.
    """
    if strategy is None:
        return f"Meanwhile, {_console(account, stands=False)}"
    if refused and account.mode is not Mode.SHADOW:
        read = (
            f"read whether the kill switch stands with `ithildin status --account {account.name}`"
        )
        return f"Meanwhile, {read}, and {_console(account, stands=False)}"
    stop = f"stop the whole account with `ithildin switch pull --account {account.name}`"
    rest = (
        f". {NO_SITE[0].upper()}{NO_SITE[1:]}"
        if account.mode is Mode.SHADOW
        else f", or {_RESTING}"
    )
    return f"Meanwhile, {stop}{rest}"


def _console(account: Account, stands: bool = True, name: str | None = None) -> str:
    """A person's step where a pull's cancels are not confirmed, as `account`'s broker has it.

    Shadow's simulated broker has no console. Where a pull `stands`, its step
    is to pull the switch again, which execution serves at its next pass, and
    to tell the owner where that fails the same way. Where the pull's own write
    was refused or may not have landed, a rerun meets the same store, so its
    step is to write the switch by hand under the owner's role, the one
    person's credential the bucket admits, and to tell the owner. That write is
    owed only where no kill switch stands or whether one does cannot be told,
    because the runbook's first rule for a pull by hand never writes over a
    standing switch. A pull's line says first what its read of the kill switch
    showed, and a switch-off's sends the person to read it. The console on an
    account with a broker, and the word to the owner, follow in every case,
    since cancelling at the console stops no new order. Where a kill switch
    stood and nothing was written, the stop holds no entry in it, so the word
    to the owner says a clear of the entries that stand ends it too. A pull again names `name`,
    the entry of the pull it repeats, so its step's clear ends it.
    """
    if account.mode is not Mode.SHADOW:
        if stands:
            return _CONSOLE
        return (
            f"{_by_hand(account)}. Then, whether or not the kill switch stands, {_CONSOLE}, "
            f"and {_TELL}"
        )
    if not stands:
        return (
            f"{_by_hand(account)}. Then, whether or not the kill switch stands, {_TELL}, since "
            f"{NO_SITE}"
        )
    again = f" --name {name}" if name else ""
    return (
        f"pull the switch again with `ithildin switch pull --account {account.name}{again}`, "
        f"and tell the owner if it fails the same way, since {NO_SITE}"
    )


def _cancels(view: View, account: Account, pull: tuple[str, datetime]) -> str:
    """Whether execution journaled `switch_done` for the pull a clear ends."""
    seq = view.switched.get(pull)
    if seq is not None:
        return f"entry {seq} says execution's cancels for this pull were done"
    if account.mode in _NO_BROKER:
        return f"{account.environment} builds no broker yet, so no order rests there"
    step = site_step(account.mode, "check the broker's own console for an order still open")
    return f"no entry says this pull's cancels are done, so {step}"


def _resting(view: View, strategy: str, mode: Mode) -> str:
    """The orders the journal holds open for `strategy`, and what happens to them in `mode`."""
    held = [o for o in view.live.values() if o.intent.strategy == strategy]
    where = (
        "; ".join(
            f"{o.intent.client_order_id} ({o.intent.instrument}, {o.intent.qty}, {o.state})"
            for o in held
        )
        or "none"
    )
    cancels = (
        "the kill switch cancels what rests, since shadow's simulated broker has no console"
        if mode is Mode.SHADOW
        else f"the kill switch cancels what rests. A cancel at the broker's console alone {_ALONE}"
    )
    if working_closes(view, strategy):
        cancels += (
            ". Leave each order of a close after the broker's own trade to fill, since it closes "
            "what that trade left"
        )
    return (
        f"the journal holds these open orders of {strategy}: {where}. No sort runs yet, since "
        "#306 builds it, so none is cancelled. Execution abandons each new order of the strategy "
        f"before it sends, and {cancels}"
    )


def none_runs(account: Account, strategy: str, runs: Runs) -> str:
    """The start of a refusal of a strategy that nothing `account` runs is named."""
    return (
        f"nothing {account.name} runs is named {strategy!r}. It runs "
        f"{', '.join(runs.names) or 'none'}"
    )


def not_next(strategy: str) -> str:
    """What a command says of a strategy that the session under way runs and the next does not."""
    return (
        f"the session under way runs {strategy}, and the next one does not. Unless the strategies' "
        "pin names it again, nothing after this session trades it or closes what it holds"
    )


def _no_halt(tools: Tools, account: Account, strategy: str, view: View) -> tuple[str, ...]:
    """Refuse while a firing of the strategy's halts stands, naming each and its clear.

    A halt that retired the strategy refuses nothing, and each such firing comes back by its id.
    """
    prefix = strategy_halts_prefix(account.name, strategy)
    found = [f for f in _open(tools, account, view) if f.key and f.key.startswith(prefix)]
    retired = tuple(f.firing for f in found if f.firing and is_retired_firing(f.firing))
    standing = [f for f in found if f.firing not in retired]
    if not standing:
        return retired
    named = [f.firing for f in standing if f.firing is not None]
    strays = [str(f.key) for f in standing if f.firing is None]
    said = "; ".join(
        f"ithildin halt clear --account {account.name} {n} --reason <why>" for n in named
    )
    held = f". Clear each first: {said}" if named else ""
    stray = (
        f". {', '.join(strays)} holds as well, a blob no clear can name, which the owner reads"
        if strays
        else ""
    )
    raise Refused(
        f"{strategy} has a halt that stands, so switching it on would trade past it: "
        f"{', '.join(named) or 'none with an id'}{held}{stray}"
    )


def _newest[T](view: View, kind: type[T], match: Callable[[T], bool]) -> tuple[int, T] | None:
    found = [(n, e) for n, e in view.persons.items() if isinstance(e, kind) and match(e)]
    return found[-1] if found else None


def _stored(store: BlobStore, key: str) -> StoredBlob | None:
    try:
        return store.head(key)
    except BlobMissing:
        return None
    except StoreError as error:
        raise _store_said(error, f"{key} could not be read") from None


def _said(error: StoreError, what: str, refused: str | None = None) -> Refused | Unreachable:
    """A store's answer on a stop's path, carrying no rerun rule of its own.

    A refusal by policy is `_store_said`'s, since a rerun under the same login
    gets the same answer. Anything else names the answer alone, and the stop
    adds its own rerun rule: each run of a stop writes a version of its own, so
    the clears' rule that a rerun journals each entry once would be false here.
    """
    if error.answer.startswith("403"):
        return _store_said(error, what, refused)
    return Unreachable(f"{what} ({error.answer})")


def _stop_view(journal: Journal) -> View:
    """The journal's view on a stop's path, saying no rerun rule of its own."""
    try:
        return journal.view()
    except Halt as halt:
        raise Refused(
            f"the journal cannot be read: {halt.reason}. If it holds a kind this checkout does not "
            "read, update the checkout"
        ) from None
    except StoreError as error:
        raise _said(error, "the journal could not be read") from None


def _delete(
    store: BlobStore, key: str, tag: str, say: Say, *, what: str, later: str, who: str
) -> None:
    """Delete a blob on the tag read, refusing where a later write keeps it standing."""
    try:
        store.delete_if_match(key, tag)
    except BlobMissing:
        say(f"{what} at {key} is gone already")
        return
    except StaleTag:
        raise Refused(
            f"the release is journaled, but {key} now holds a later version: {later}"
        ) from None
    except StoreError as error:
        if error.answer.startswith("403"):
            raise Refused(
                f"the release is journaled, but {what} at {key} still stands, so execution still "
                f"reads it: the store refused this login's delete ({error.answer}). Run the same "
                "command again under a role the bucket's "
                f"{who} names, today the owner's, and it only deletes"
            ) from None
        _look_up(store, key, tag, say, what=what, later=later, error=error)
        return
    say(f"deleted {what} at {key}")


def _look_up(
    store: BlobStore, key: str, tag: str, say: Say, *, what: str, later: str, error: StoreError
) -> None:
    """Settle a delete that got no answer by reading the key, never by a blind second delete.

    The key gone means the delete landed. The same tag means it did not, so
    deleting on that tag again is safe. Another tag means a later stop stands,
    which no rerun of this run may delete under its entry.
    """
    try:
        stands = store.head(key)
    except BlobMissing:
        say(f"deleted {what} at {key}, which a read after a delete with no answer shows is gone")
        return
    except StoreError as again:
        raise Unreachable(
            f"the release is journaled, but {what} at {key} may not have been deleted "
            f"({error.answer}), and reading it again got no answer ({again.answer}). A rerun "
            "only deletes this version, but journals and deletes any later one it finds, so "
            "first read why a version stands from the journal entry that names it"
        ) from None
    if stands.etag != tag:
        raise Refused(f"the release is journaled, but {key} now holds a later version: {later}")
    try:
        store.delete_if_match(key, tag)
    except (BlobMissing, StaleTag):
        _look_up(store, key, tag, say, what=what, later=later, error=error)
        return
    except StoreError as last:
        raise Unreachable(
            f"the release is journaled, but {what} at {key} may not have been deleted: two "
            f"deletes got no answer ({last.answer}). A rerun only deletes this version, but "
            "journals and deletes any later one it finds, so first read why a version stands "
            "from the journal entry that names it"
        ) from None
    say(f"deleted {what} at {key}")
