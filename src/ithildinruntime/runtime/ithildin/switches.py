"""`ithildin switch pull|clear` and `ithildin strategy off|on`: a person's stop and its release.

docs/what-a-person-runs.md's `##### Stop trading` and `##### Resume trading`
say what each does for a person. Four rules hold for all four.

1. **A stop never waits on GitHub.** `switch pull` and `strategy off` write
   their blob before `release_check.check`, because the blob is what stops
   trading: execution reads `switch.json` and `off.json` before each order. Only
   the entry waits on the check, and where it refuses or cannot be made the
   command says the stop stands unjournaled and why. `switch clear` and
   `strategy on` resume trading, so they run the check before they write.
2. **Only a strategy the table names.** `strategy off` and `strategy on` refuse
   a strategy `Account.strategies` does not name, since execution reads only
   those strategies' off switches, and an `off.json` for any other stops nothing.
3. **A blob is named by its tag and stored time**, as `core.read_kill_switch`
   names a pull, and each entry names the version it is about. A run that dies
   between its two writes is finished by a rerun: `strategy off` journals the
   version no `strategy_off` names, and each clear that finds its entry already
   journaled for the version only deletes. A new pull is a new version, so
   `switch pull` writes one on every run and journals that one.
4. **Each delete carries `If-Match`** on the tag the run read, so a pull or a
   switch-off that lands after the read survives it, and the command says so.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable
from datetime import datetime

from ithildinruntime.core import (
    CANCEL_LIMIT,
    Account,
    BlobMissing,
    BlobStore,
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
from ithildinruntime.journal import (
    NumberTaken,
    Record,
    StrategyOffEntry,
    StrategyOnEntry,
    SwitchClearEntry,
    SwitchPullEntry,
    View,
)

from .clears import Say, Tools, _bounds, _caller, _open, _store_said, _view, _who
from .release_check import Refused, Unreachable, check

__all__ = ["STOP_REASON", "strategy_off", "strategy_on", "switch_clear", "switch_pull"]

# The reason a stop journals when the person gives none, because stopping should never be slow.
STOP_REASON = "stopped from the command line, with no reason given"
# How many views one command's entry is tried on, since another writer can take each number.
_VIEWS = 8
# The modes whose runs build no broker yet, so no order rests there. #207 builds shadow's.
_NO_BROKER = frozenset({Mode.SHADOW})


def switch_pull(tools: Tools, account: Account, reason: str, say: Say) -> None:
    """Write a new version of the kill switch, journal its pull, and say whether it was served.

    The version is written first, whatever the release check says. Its stored
    time is read back with `head`, and where `head` shows another tag a later
    pull replaced it first, so the run journals nothing for its own. The read
    of execution's `switch_done` waits for the cancels' deadline: two minutes
    after the pull's stored time, or the session's cancel cutoff where that
    comes first.
    """
    by = _caller(tools)
    key = kill_switch_key(account.name)
    was = _stored(tools.store, key)
    written, was = _pull(tools.store, account, key, was, reason, by)
    pulled = f"the kill switch of {account.name} is pulled: {key} holds a new version"
    say(f"{pulled}, beside a pull already set" if was is not None else pulled)
    try:
        stored = tools.store.head(key)
    except BlobMissing:
        raise Refused(
            f"{key} was deleted before this run read its stored time, so the switch is clear and "
            f"this pull is not journaled. Run `ithildin switch pull --account {account.name}` "
            "again to pull it"
        ) from None
    except StoreError as error:
        raise _stands(
            error,
            f"the switch is pulled, but {key} could not be read back, so its pull is not "
            "journaled. A rerun writes a pull of its own and journals it",
        ) from None
    if stored.etag != written:
        say(
            "a later pull replaced this run's version before its stored time was read, so this "
            "run journals nothing, and the switch stays pulled by that later version"
        )
        return
    _unjournaled(tools, account, "switch_pull", "the kill switch is pulled and stays pulled")
    record = SwitchPullEntry(stored.etag, stored.stored_at, reason, by)
    _bounds(record)
    seq = _journal(tools, account, record, "the pull", "the kill switch is pulled and stays pulled")
    say(f"entry {seq} journals the pull, by {_who(by)}")
    _served(tools, account, stored, say)


def switch_clear(tools: Tools, account: Account, reason: str, say: Say) -> None:
    """Journal `switch_clear` naming the pull that stands, then delete it on its tag."""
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
                "a pull landed after this run's read, so the switch stays pulled. Run "
                f"`ithildin switch clear --account {account.name} --reason <why>` again to clear "
                "that pull"
            ),
            who="switch_clearer_arns",
        )
        return
    raise Unreachable(f"other writers took the clear's number {_VIEWS} times in a row")


def strategy_off(tools: Tools, account: Account, strategy: str, reason: str, say: Say) -> None:
    """Create the strategy's `off.json`, journal `strategy_off` naming it, and list its orders.

    Where `off.json` already stands and no `strategy_off` names its version, as
    after a run that died between the two writes, it journals the entry for
    that version. No sort runs yet, since #306 builds it, so it lists the
    orders the journal holds open for the strategy.
    """
    _named(account, strategy)
    by = _caller(tools)
    key = off_switch_key(account.name, strategy)
    stored = _stored(tools.store, key)
    if stored is None:
        data = _blob(account, reason, by, strategy=strategy)
        try:
            tools.store.create(key, data, sha256_of(data))
            say(f"{strategy} is switched off on {account.name}: {key} is created")
        except KeyExists:
            say(f"{strategy} is switched off on {account.name}: another run created {key} first")
        except StoreError as error:
            raise _store_said(
                error,
                f"{key} may not have been created, so {strategy} may not be off",
                f"{key} was not created, so {strategy} is not off",
            ) from None
        try:
            stored = tools.store.head(key)
        except BlobMissing:
            raise Refused(
                f"{key} was deleted before this run read it back, so {strategy} is on again and "
                f"nothing is journaled. Run `ithildin strategy off --account {account.name} "
                f"--strategy {strategy}` again to switch it off"
            ) from None
        except StoreError as error:
            raise _stands(
                error,
                f"{strategy} is off, but {key} could not be read back, so its switch-off is not "
                "journaled. A rerun journals it",
            ) from None
    else:
        say(f"{strategy} was already off on {account.name}: {key} stands")
    stays = f"{strategy} is off and stays off"
    journal = tools.journal(account)
    view = _view(journal)
    named = _newest(
        view,
        StrategyOffEntry,
        lambda e: (e.strategy, e.off, e.stored_at) == (strategy, stored.etag, stored.stored_at),
    )
    if named is not None:
        seq, entry = named
        say(f"nothing more to do: entry {seq} journals this switch-off, by {_who(entry.by)}")
    else:
        _unjournaled(tools, account, "strategy_off", stays)
        record = StrategyOffEntry(strategy, stored.etag, stored.stored_at, reason, by)
        _bounds(record)
        seq = _journal(tools, account, record, "the switch-off", stays)
        say(f"entry {seq} journals the switch-off, by {_who(by)}")
        view = _view(journal)
    say(_resting(view, strategy))


def strategy_on(tools: Tools, account: Account, strategy: str, reason: str, say: Say) -> None:
    """Journal `strategy_on` naming the `off.json` it deletes, then delete it on its tag.

    It refuses a strategy with an unreleased firing of a strategy halt, naming
    each. Nothing records a retired strategy or a close still under way yet, so
    it says it did not check those two.
    """
    _named(account, strategy)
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


def _pull(
    store: BlobStore, account: Account, key: str, was: StoredBlob | None, reason: str, by: str
) -> tuple[str, StoredBlob | None]:
    """Write a new version of the switch, on the tag read where one stands, and give its tag."""
    for _ in range(_VIEWS):
        data = _blob(account, reason, by)
        try:
            if was is None:
                return store.create(key, data, sha256_of(data)), None
            return store.replace_if_match(key, data, sha256_of(data), was.etag), was
        except (KeyExists, StaleTag, BlobMissing):
            # Another pull or a clear landed after the read. Read again and write a version of
            # this run's own over whatever stands.
            was = _stored(store, key)
        except StoreError as error:
            raise _store_said(
                error,
                f"{key} may not have been written, so the switch may not be pulled",
                f"{key} was not written, so this run pulled nothing",
            ) from None
    raise Unreachable(f"other writers changed {key} {_VIEWS} times in a row, so it stands pulled")


def _blob(account: Account, reason: str, by: str, strategy: str | None = None) -> bytes:
    """A stop's blob: a JSON object with a nonce, so each version has a tag of its own.

    S3's tag is the MD5 of a body stored in one part, so two pulls of the same
    bytes within one second, the stored time's grain, would read as one pull.
    Nothing reads the members, since the blob stops trading by standing.
    """
    body = {"account": account.name, "reason": reason, "by": by, "nonce": secrets.token_hex(16)}
    if strategy is not None:
        body["strategy"] = strategy
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def _unjournaled(tools: Tools, account: Account, kind: str, stands: str) -> None:
    """Run the release check for a stop whose blob is written, naming the stop where it refuses."""
    try:
        check(tools.store, account, [kind], tools.github, tools.now())
    except (Refused, Unreachable) as error:
        raise type(error)(
            f"{stands}, but it is not journaled: {error}. Run the same command again once that "
            "is fixed, and it journals the stop that stands"
        ) from None


def _journal(tools: Tools, account: Account, record: Record, what: str, stands: str) -> int:
    """Append a stop's entry once, finding it by its retry key after another writer's number."""
    journal = tools.journal(account)
    view = _view(journal)
    for _ in range(_VIEWS):
        found = next((n for n, e in view.persons.items() if e == record), None)
        if found is not None:
            return found
        try:
            ack, _ = journal.record(view, record, tools.now())
        except NumberTaken:
            view = _view(journal)
            continue
        except Halt as halt:
            raise Refused(f"{stands}, but the journal refuses {what}: {halt.reason}") from None
        except StoreError as error:
            raise _store_said(
                error,
                f"{stands}, but {what} may not have been journaled",
                f"{stands}, but {what} was not journaled",
            ) from None
        return ack.seq
    raise Unreachable(f"{stands}, but other writers took the number of {what} {_VIEWS} times")


def _served(tools: Tools, account: Account, pull: StoredBlob, say: Say) -> None:
    """Read the journal once, at the cancels' deadline, for the `switch_done` of this pull."""
    if account.mode in _NO_BROKER:
        say(
            f"{account.environment} builds no broker yet, so no order rests there. Execution's "
            "pass pages that the run has no broker each time it runs while the switch stays "
            "pulled, so tell the owner"
        )
        return
    console = "cancel each order still open at the broker's own console"
    try:
        deadline = min(pull.stored_at + CANCEL_LIMIT, cancel_cutoff(pull.stored_at))
    except Halt:
        deadline = pull.stored_at
    now = tools.now()
    if now >= deadline:
        say(f"the pull is past the last session's cancel cutoff, so {console}")
        return
    say(f"waiting until {deadline.isoformat()} for execution's entry saying the cancels are done")
    tools.sleep((deadline - now).total_seconds())
    try:
        view = tools.journal(account).view()
    except (StoreError, Halt):
        say(f"the journal could not be read for execution's entry, so {console}")
        return
    seq = view.switched.get((pull.etag, pull.stored_at))
    if seq is None:
        say(f"no entry says this pull's cancels are done by {deadline.isoformat()}, so {console}")
    else:
        say(f"entry {seq} says execution's cancels for this pull are done")


def _cancels(view: View, account: Account, pull: tuple[str, datetime]) -> str:
    """Whether execution journaled `switch_done` for the pull a clear ends."""
    seq = view.switched.get(pull)
    if seq is not None:
        return f"entry {seq} says execution's cancels for this pull were done"
    if account.mode in _NO_BROKER:
        return f"{account.environment} builds no broker yet, so no order rests there"
    return (
        "no entry says this pull's cancels are done, so check the broker's own console for an "
        "order still open"
    )


def _resting(view: View, strategy: str) -> str:
    """The orders the journal holds open for `strategy`, and what happens to them."""
    held = [o for o in view.live.values() if o.intent.strategy == strategy]
    where = (
        "; ".join(
            f"{o.intent.client_order_id} ({o.intent.instrument}, {o.intent.qty}, {o.state})"
            for o in held
        )
        or "none"
    )
    return (
        f"the journal holds these open orders of {strategy}: {where}. No sort runs yet, since "
        "#306 builds it, so none is cancelled. Execution abandons each new order of the strategy "
        "before it sends, and the kill switch or the broker's console cancels what rests"
    )


def _named(account: Account, strategy: str) -> None:
    if strategy not in account.strategies:
        raise Refused(
            f"{account.name} trades no strategy {strategy!r}, only "
            f"{', '.join(account.strategies)}, and an off switch for any other stops nothing"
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


def _stands(error: StoreError, said: str) -> Refused | Unreachable:
    """A read back after a stop's write, which leaves the stop standing whatever it answers."""
    return _store_said(error, said)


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
        raise _store_said(
            error, f"{what} at {key} may not have been deleted. A rerun deletes it if it stands"
        ) from None
    say(f"deleted {what} at {key}")
