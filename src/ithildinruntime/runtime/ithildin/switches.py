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
2. **Only a strategy the table names.** `strategy off` and `strategy on` refuse
   a strategy `Account.strategies` does not name, since execution reads only
   those strategies' off switches, and an `off.json` for any other stops nothing.
3. **A blob is named by its tag and stored time**, as `core.read_kill_switch`
   names a pull, and each entry names the version it is about. Each stop is a
   version of its own: `switch pull` and `strategy off` write one on every run,
   over any that stands, and journal that one. So a release that read an
   earlier version deletes nothing, and a stop never rests on a version a
   release already journaled. A release that dies between its two writes is
   finished by a rerun, which finds its entry already journaled and only
   deletes.
4. **Each delete carries `If-Match`** on the tag the run read, so a pull or a
   switch-off that lands after the read survives it, and the command says so.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import NoReturn

from ithildinruntime.core import (
    CANCEL_LIMIT,
    UNNAMED,
    Account,
    BlobMissing,
    BlobStore,
    Conflict,
    Halt,
    KeyExists,
    Mode,
    StaleTag,
    StoredBlob,
    StoreError,
    cancel_cutoff,
    kill_switch_key,
    off_switch_key,
    sha256_of,
    strategy_halts_prefix,
)
from ithildinruntime.core.broker_step import NO_SITE, site_step
from ithildinruntime.journal import (
    REASON_LIMIT,
    Journal,
    NumberTaken,
    Record,
    StrategyOffEntry,
    StrategyOnEntry,
    SwitchClearEntry,
    SwitchPullEntry,
    View,
    standing_pulls,
)

from .clears import Say, Tools, _bounds, _caller, _open, _store_said, _view, _who
from .reads import _at
from .release_check import Refused, Unreachable, check

__all__ = [
    "STOP_REASON",
    "Unserved",
    "strategy_off",
    "strategy_on",
    "switch_clear",
    "switch_pull",
    "unopened",
]

# The reason a stop journals when the person gives none, because stopping should never be slow.
STOP_REASON = "stopped from the command line, with no reason given"
# How many views one command's entry is tried on, since another writer can take each number.
_VIEWS = 8
# The modes whose runs build no broker, so no order rests there: `runtime/execution_worker.py`'s
# `_brokers` halts on each, and tests/test_ithildin_switches.py holds the two the same. Shadow
# builds the simulated broker and paper Alpaca's adapter, so none is left. The tool reaches no
# live account.
_NO_BROKER: frozenset[Mode] = frozenset()
# A person's steps at the broker's own console, which shadow's simulated broker has none of.
_CONSOLE = "cancel each order still open at the broker's own console"
_RESTING = "cancel what rests at the broker's own console"


def switch_pull(tools: Tools, account: Account, reason: str, say: Say) -> None:
    """Write a new version of the kill switch, journal its pull, and say whether it was served.

    Once the session is open, the version is written before anything else is
    asked: before STS names the
    caller, before the release check and before the journal is read, so none
    of them can keep the switch from landing. Its stored time is read back
    with `head`, and where `head` shows another tag a later pull replaced it
    first, so the run journals nothing for its own. Each run is a pull of its
    own, so a version an earlier run left unjournaled is replaced and stays
    unjournaled. Whether or not this pull is journaled, the run then reads the
    journal once for execution's `switch_done` of its version, as `_served`
    says.
    """
    key = kill_switch_key(account.name)
    stands = "the kill switch is pulled and stays pulled"
    try:
        written, replaced = _stop(
            tools.store,
            key,
            lambda: _blob(account, reason),
            _Stop(
                "the switch is not pulled",
                "the switch may not be pulled",
                f"`ithildin status --account {account.name}`",
            ),
        )
    except (Refused, Unreachable) as error:
        if account.mode in _NO_BROKER:
            raise
        # Exit 4 means a pull stands, so a write that may not have landed keeps its own code.
        raise type(error)(f"{error}. {_meanwhile(account, None)}") from None
    pulled = f"the kill switch of {account.name} is pulled: {key} holds a new version"
    if replaced is None:
        say(pulled)
    else:
        # The guard steps of what-a-person-runs.md tell pulls apart by these times, which name
        # the second in the form `ithildin status` prints.
        say(f"{pulled}, beside a pull already set, stored {_at(replaced.stored_at)}")
    try:
        stored = tools.store.head(key)
    except BlobMissing:
        raise Refused(
            f"{key} was deleted before this run read its stored time, so the switch is clear and "
            f"this pull is not journaled. Run `ithildin switch pull --account {account.name}` "
            "again to pull it"
        ) from None
    except StoreError as error:
        said = (
            f"{stands}, but {key} could not be read back ({error.answer}), so this pull is not "
            "journaled and its cancels cannot be read for. A rerun writes and journals a pull of "
            "its own"
        )
        if account.mode in _NO_BROKER:
            raise _said(error, said) from None
        raise Unserved(f"{said}. Meanwhile, {_console(account)}") from None
    if stored.etag != written:
        say(
            "a later pull replaced this run's version before its stored time was read, so this "
            "run journals nothing, and the switch stays pulled by that later version"
        )
        return
    pull = (stored.etag, stored.stored_at)
    say(f"this run's version was stored {_at(stored.stored_at)}")
    failed: Refused | Unreachable | None = None
    try:
        by = _caller(tools)
        check(tools.store, account, ["switch_pull"], tools.github, tools.now())
        record = SwitchPullEntry(stored.etag, stored.stored_at, reason, by)
        _bounds(record)
        seq, entry = _journal(
            tools,
            account,
            record,
            lambda e: isinstance(e, SwitchPullEntry) and (e.switch, e.pulled_at) == pull,
            "the pull",
        )
        say(_journaled(seq, entry, by, "the pull"))
    except (Refused, Unreachable) as error:
        failed = _unjournaled(error, stands, _PULL_RERUN)
    _served(tools, account, stored, say, failed)


def switch_clear(tools: Tools, account: Account, reason: str, say: Say) -> None:
    """Journal `switch_clear` naming the pull that stands, then delete it on its tag.

    It refuses, and deletes nothing, where the journal's fold of the switch
    names a pull standing under any name but `unnamed`, or where the blob's
    body is #533's named form. Only #533's tool writes either, and a delete
    here would end it along with every other cause, since this checkout clears
    the whole switch and #533's clears one name at a time. The body is read
    as well because a pull writes before it journals, so a named pull can
    stand that no entry names yet.
    """
    by = _caller(tools)
    key = kill_switch_key(account.name)
    check(tools.store, account, ["switch_clear"], tools.github, tools.now())
    journal = tools.journal(account)
    for _ in range(_VIEWS):
        view = _view(journal)
        stored = _stored(tools.store, key)
        if stored is None:
            last = _newest(view, SwitchClearEntry, lambda e: True)
            said = f", and entry {last[0]} cleared the last, by {_who(last[1].by)}" if last else ""
            say(f"nothing to do: the kill switch of {account.name} is not pulled{said}")
            return
        _no_named(view, account)
        if _named_body(tools.store, key, account):
            continue
        pull = (stored.etag, stored.stored_at)
        when = stored.stored_at.isoformat()
        done = _newest(view, SwitchClearEntry, lambda e, pull=pull: (e.switch, e.pulled_at) == pull)
        if done is None:
            record = SwitchClearEntry(stored.etag, stored.stored_at, reason, by)
            _bounds(record)
            try:
                ack, view = journal.record(view, record, tools.now())
            except NumberTaken:
                continue
            except Halt as halt:
                raise Refused(f"the journal refuses the clear: {halt.reason}") from None
            except StoreError as error:
                raise _store_said(
                    error, "the clear may not have been journaled", "the clear was not journaled"
                ) from None
            say(f"entry {ack.seq} journals the clear of the pull stored at {when}, by {_who(by)}")
        else:
            say(
                f"entry {done[0]} already journals the clear of the pull stored at {when}, by "
                f"{_who(done[1].by)}, so this run only deletes it"
            )
        say(_cancels(view, account, pull))
        _delete(
            tools.store,
            key,
            stored.etag,
            say,
            what="the kill switch",
            later=(
                "a pull landed after this run's read, so the switch stays pulled. Read why that "
                "pull was made, from its `switch_pull` entry, before you run `ithildin switch "
                f"clear --account {account.name} --reason <why>` again"
            ),
            who="switch_clearer_arns",
        )
        return
    raise Unreachable(f"other writers took the clear's number {_VIEWS} times in a row")


def _no_named(view: View, account: Account) -> None:
    """Refuse a clear of the whole switch while a pull stands under a name of #533's tool."""
    named = [name for name in standing_pulls(view.persons.items()) if name != UNNAMED]
    if named:
        raise Refused(
            f"the journal holds pulls of the kill switch of {account.name} standing under the "
            f"names {', '.join(named)}, and this checkout's clear would delete them with every "
            "other cause, so it deleted nothing and the switch stays pulled. A rerun from this "
            "checkout refuses the same way. Clear each name with `ithildin switch clear --name` "
            "from a checkout that has it, which #533 adds"
        )


def _named_body(store: BlobStore, key: str, account: Account) -> bool:
    """Refuse where the switch's body is #533's named form, and say whether it is gone.

    #533's body is a JSON object holding `entries` or `format`, and no body
    today's tool or the hand route writes holds either. The body is read after
    `head`, so it is the version `head` named or a later one. A later one makes
    the delete on `head`'s tag fail, so nothing is deleted over a body unread.
    """
    try:
        body = store.get(key)
    except BlobMissing:
        return True
    except StoreError as error:
        raise _store_said(error, f"{key} could not be read") from None
    try:
        read = json.loads(body)
    except ValueError:
        return False
    if isinstance(read, dict) and ("entries" in read or "format" in read):
        raise Refused(
            f"the kill switch of {account.name} holds entries of #533's tool, which this "
            "checkout's clear would delete with every other cause, so it deleted nothing and the "
            "switch stays pulled. A rerun from this checkout refuses the same way. Clear each name "
            "with `ithildin switch clear --name` from a checkout that has it"
        )
    return False


def strategy_off(tools: Tools, account: Account, strategy: str, reason: str, say: Say) -> None:
    """Write a new version of the strategy's `off.json`, journal it, and list its orders.

    Once the session is open, the version is written before anything else is
    asked, as `switch_pull`'s
    is, and over any that stands, so a `strategy on` that read an earlier
    version deletes nothing. Each run is a switch-off of its own, so a version
    an earlier run left unjournaled is replaced and stays unjournaled. No sort
    runs yet, since #306 builds it, so it lists the orders the journal holds
    open for the strategy.
    """
    _named(account, strategy, stopping=True)
    key = off_switch_key(account.name, strategy)
    stays = f"{strategy} is off and stays off"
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
    off = f"{strategy} is switched off on {account.name}: {key} holds a new version"
    say(f"{off}, beside a switch-off already set" if replaced else off)
    try:
        stored = tools.store.head(key)
    except BlobMissing:
        raise Refused(
            f"{key} was deleted before this run read it back, so {strategy} is on again and "
            f"nothing is journaled. Run `ithildin strategy off --account {account.name} "
            f"--strategy {strategy}` again to switch it off"
        ) from None
    except StoreError as error:
        raise _said(
            error,
            f"{stays}, but {key} could not be read back, so this switch-off is not journaled. "
            "A rerun writes and journals a switch-off of its own",
        ) from None
    if stored.etag != written:
        say(
            "a later switch-off replaced this run's version before it was read back, so this run "
            f"journals nothing, and {strategy} stays off by that later version"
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
        raise _unjournaled(error, stays, _OFF_RERUN) from None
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
            where = f"read and {_RESTING}"
        raise type(error)(
            f"{stays}, and entry {seq} journals it, but its open orders could not be listed: "
            f"{error}. Meanwhile, {where}"
        ) from None
    say(_resting(view, strategy, account.mode))


def strategy_on(tools: Tools, account: Account, strategy: str, reason: str, say: Say) -> None:
    """Journal `strategy_on` naming the `off.json` it deletes, then delete it on its tag.

    It refuses a strategy with an unreleased firing of a strategy halt, naming
    each. Nothing records a retired strategy or a close still under way yet, so
    it says it did not check those two.
    """
    _named(account, strategy, stopping=False)
    by = _caller(tools)
    key = off_switch_key(account.name, strategy)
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
        _no_halt(tools, account, strategy, view)
        version = (strategy, stored.etag, stored.stored_at)
        done = _newest(
            view, StrategyOnEntry, lambda e, v=version: (e.strategy, e.off, e.stored_at) == v
        )
        if done is None:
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
        else:
            say(
                f"entry {done[0]} already journals this switch-on, by {_who(done[1].by)}, so this "
                "run only deletes"
            )
        say(
            "not checked: whether the strategy is retired under the sample rules, or has a close "
            "still under way, since nothing records either yet"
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


@dataclass(frozen=True)
class _Stop:
    """What an unconfirmed stop says: not in force, may not be, and the read that settles it."""

    off: str
    maybe: str
    status: str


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
    return type(error)(f"{stands}, but it is not journaled: {error}. {rerun}")


def _journaled(seq: int, entry: Record, by: str, what: str) -> str:
    """Say which entry journals the stop, and who wrote it where another run did."""
    who = entry.by if isinstance(entry, SwitchPullEntry | StrategyOffEntry) else by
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
) -> None:
    """Read the journal once for the `switch_done` of this pull, at the cancels' deadline.

    The deadline is two minutes after the pull's stored time, or the session's
    cancel cutoff where that comes first. Past the cutoff, or where the session
    table cannot say when it falls, it names the console at once. Where the
    entry is not found, it raises `Unserved`, and where the pull's own entry
    was not journaled, it raises that failure after saying what the read found.
    """
    console = _console(account)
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
    deadline = min(pull.stored_at + CANCEL_LIMIT, cutoff)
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
    seq = view.switched.get((pull.etag, pull.stored_at))
    if seq is None:
        _end(
            failed,
            f"no entry says this pull's cancels are done by {deadline.isoformat()}, so {console}",
        )
    say(f"entry {seq} says execution's cancels for this pull are done")
    if failed is not None:
        raise failed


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
    the switch written by hand first, then the broker's console. Shadow's line
    keeps the pull, as before #153, and the pull's own refusal names the
    switch written by hand.
    """
    if strategy is None or (refused and account.mode is not Mode.SHADOW):
        return f"Meanwhile, {_console(account, stands=False)}"
    stop = f"stop the whole account with `ithildin switch pull --account {account.name}`"
    rest = (
        f". {NO_SITE[0].upper()}{NO_SITE[1:]}"
        if account.mode is Mode.SHADOW
        else f", or {_RESTING}"
    )
    return f"Meanwhile, {stop}{rest}"


def _console(account: Account, stands: bool = True) -> str:
    """A person's step where a pull's cancels are not confirmed, as `account`'s broker has it.

    Shadow's simulated broker has no console. Where a pull `stands`, its step
    is to pull the switch again, which execution serves at its next pass, and
    to tell the owner where that fails the same way. Where the pull's own write
    was refused or may not have landed, a rerun meets the same store, so its
    step is to write the switch by hand under the owner's role, the one
    person's credential the bucket admits, and to tell the owner. On an account
    with a broker that step comes first and the console after it, since
    cancelling at the console stops no new order.
    """
    if account.mode is not Mode.SHADOW:
        if stands:
            return _CONSOLE
        return (
            "write the switch blob by hand under the owner's role, the one person's credential "
            f"{account.environment}'s bucket admits, as docs/what-a-person-runs.md's steps under "
            f"`ithildin switch pull` for when the tool cannot run say, then {_CONSOLE}, and tell "
            "the owner"
        )
    if not stands:
        return (
            "write the switch blob by hand under the owner's role, the one person's credential "
            "shadow's bucket admits, as docs/what-a-person-runs.md's steps under `ithildin "
            f"switch pull` for when the tool cannot run say, and tell the owner, since {NO_SITE}"
        )
    return (
        f"pull the switch again with `ithildin switch pull --account {account.name}`, and tell "
        f"the owner if it fails the same way, since {NO_SITE}"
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
        else "the kill switch or the broker's console cancels what rests"
    )
    return (
        f"the journal holds these open orders of {strategy}: {where}. No sort runs yet, since "
        "#306 builds it, so none is cancelled. Execution abandons each new order of the strategy "
        f"before it sends, and {cancels}"
    )


def _named(account: Account, strategy: str, *, stopping: bool) -> None:
    if strategy not in account.strategies:
        stop = (
            f", or stop the whole account now with `ithildin switch pull --account "
            f"{account.name}`, which needs no strategy"
            if stopping
            else ""
        )
        raise Refused(
            f"this checkout's table names no strategy {strategy!r} on {account.name}, only "
            f"{', '.join(account.strategies)}. If the running release trades it, update the "
            f"checkout and run the command again{stop}"
        )


def _no_halt(tools: Tools, account: Account, strategy: str, view: View) -> None:
    """Refuse while a firing of the strategy's halts stands, naming each and its clear."""
    prefix = strategy_halts_prefix(account.name, strategy)
    standing = [f for f in _open(tools, account, view) if f.key and f.key.startswith(prefix)]
    if not standing:
        return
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
