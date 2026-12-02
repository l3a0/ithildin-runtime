"""`ithildin switch pull|clear` and `ithildin strategy off|on`: a person's stop and its release.

docs/what-a-person-runs.md's `##### Stop trading` and `##### Resume trading`
say what each does for a person. Four rules hold for all four.

1. **A stop never waits on anything.** `switch pull` and `strategy off` write
   their blob first, before STS names the caller, before `release_check.check`
   and before the journal is read, because the blob is what stops trading:
   execution reads `switch.json` and `off.json` before each order. Only the
   entry waits on those, and where it refuses or cannot be made the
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
from typing import NoReturn

from ithildinruntime.core import (
    CANCEL_LIMIT,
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
from ithildinruntime.journal import (
    REASON_LIMIT,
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

__all__ = ["STOP_REASON", "Unserved", "strategy_off", "strategy_on", "switch_clear", "switch_pull"]

# The reason a stop journals when the person gives none, because stopping should never be slow.
STOP_REASON = "stopped from the command line, with no reason given"
# How many views one command's entry is tried on, since another writer can take each number.
_VIEWS = 8
# The modes whose runs build no broker yet, so no order rests there: `runtime/execution_worker.py`'s
# `_brokers` halts on each, and tests/test_ithildin_switches.py holds the two the same. #207
# builds shadow's broker. The tool reaches no live account.
_NO_BROKER = frozenset({Mode.SHADOW, Mode.PAPER})


def switch_pull(tools: Tools, account: Account, reason: str, say: Say) -> None:
    """Write a new version of the kill switch, journal its pull, and say whether it was served.

    The version is written before anything else is asked: before STS names the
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
    written, replaced = _pull(tools.store, key, reason, account)
    pulled = f"the kill switch of {account.name} is pulled: {key} holds a new version"
    say(f"{pulled}, beside a pull already set" if replaced else pulled)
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
            raise _stands(error, said) from None
        raise Unserved(
            f"{said}. Meanwhile, cancel each order still open at the broker's own console"
        ) from None
    if stored.etag != written:
        say(
            "a later pull replaced this run's version before its stored time was read, so this "
            "run journals nothing, and the switch stays pulled by that later version"
        )
        return
    pull = (stored.etag, stored.stored_at)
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

    The blob is created before anything else is asked, as `switch_pull`'s is.
    Where `off.json` already stands and no `strategy_off` names its version, as
    after a run that died between the two writes or a blob written by hand, it
    journals the entry for that version and says the entry names this run's
    caller, not whoever wrote the blob. No sort runs yet, since #306 builds it,
    so it lists the orders the journal holds open for the strategy.
    """
    _named(account, strategy)
    key = off_switch_key(account.name, strategy)
    stays = f"{strategy} is off and stays off"
    mine = _create(tools.store, key, _blob(account, reason, strategy=strategy), strategy)
    if mine:
        say(f"{strategy} is switched off on {account.name}: {key} is created")
    else:
        say(f"{strategy} was already off on {account.name}: {key} stands")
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
            f"{stays}, but {key} could not be read back, so its switch-off is not journaled. "
            "A rerun journals it",
        ) from None
    version = (strategy, stored.etag, stored.stored_at)

    def same(e: Record) -> bool:
        return isinstance(e, StrategyOffEntry) and (e.strategy, e.off, e.stored_at) == version

    journal = tools.journal(account)
    try:
        by = _caller(tools)
        view = _view(journal)
        named = next(((n, e) for n, e in view.persons.items() if same(e)), None)
        if named is not None:
            seq, entry = named
            say(f"nothing more to do: entry {seq} journals this switch-off, by {_who(entry.by)}")
        else:
            check(tools.store, account, ["strategy_off"], tools.github, tools.now())
            record = StrategyOffEntry(strategy, stored.etag, stored.stored_at, reason, by)
            _bounds(record)
            seq, entry = _journal(tools, account, record, same, "the switch-off")
            said = _journaled(seq, entry, by, "the switch-off")
            if not mine and entry.by == by:
                said += ", the caller of this run, which did not write the off switch"
            say(said)
            view = _view(journal)
    except (Refused, Unreachable) as error:
        raise _unjournaled(error, stays, _OFF_RERUN) from None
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


def _pull(store: BlobStore, key: str, reason: str, account: Account) -> tuple[str, bool]:
    """Write a new version of the switch, and give its tag and whether it replaced a pull.

    It creates first, so an absent switch is pulled by one call that asks
    nothing first. Only where a pull already stands does it read that version's
    tag, and rewrite it on that tag.
    """
    for _ in range(_VIEWS):
        data = _blob(account, reason)
        try:
            return store.create(key, data, sha256_of(data)), False
        except KeyExists:
            pass
        except Conflict:
            # S3's 409: a conditional write raced this one, and this one did not land.
            continue
        except StoreError as error:
            raise _store_said(
                error,
                f"{key} may not have been written, so the switch may not be pulled",
                f"{key} was not written, so this run pulled nothing",
            ) from None
        try:
            was = store.head(key)
            return store.replace_if_match(key, data, sha256_of(data), was.etag), True
        except (StaleTag, BlobMissing, Conflict):
            # Another pull or a clear landed after the read, or raced this write. Write a
            # version of this run's own over whatever stands.
            continue
        except StoreError as error:
            raise _store_said(
                error,
                f"a pull already stands at {key}, so the switch is pulled, but this run's new "
                "version may not have been written",
                f"a pull already stands at {key}, so the switch is pulled, but this run's new "
                "version was not written",
            ) from None
    raise Unreachable(f"other writers changed {key} {_VIEWS} times in a row, so it stands pulled")


def _blob(account: Account, reason: str, strategy: str | None = None) -> bytes:
    """A stop's blob: a JSON object with a nonce, so each version has a tag of its own.

    S3's tag is the MD5 of a body stored in one part, so two pulls of the same
    bytes within one second, the stored time's grain, would read as one pull.
    Nothing reads the members, since the blob stops trading by standing. It
    names no caller, because the blob is written before STS is asked, and the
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


def _create(store: BlobStore, key: str, data: bytes, strategy: str) -> bool:
    """Create the off switch, and say whether this run created it rather than finding one."""
    for _ in range(_VIEWS):
        try:
            store.create(key, data, sha256_of(data))
            return True
        except KeyExists:
            return False
        except Conflict:
            # S3's 409: a conditional write raced this one, and this one did not land.
            continue
        except StoreError as error:
            raise _store_said(
                error,
                f"{key} may not have been created, so {strategy} may not be off",
                f"{key} was not created, so {strategy} is not off",
            ) from None
    raise Unreachable(f"other writers raced the create of {key} {_VIEWS} times in a row")


# What a rerun of `switch pull` does, since each run is a pull of its own.
_PULL_RERUN = (
    "A rerun once that is fixed writes and journals a pull of its own, and this version stays "
    "unjournaled"
)
_OFF_RERUN = "Run the same command again once that is fixed, and it journals the stop that stands"


def _unjournaled(error: Refused | Unreachable, stands: str, rerun: str) -> Refused | Unreachable:
    """A failure after a stop's blob landed, saying the stop stands unjournaled and what to do.

    Every step after the blob goes through here: STS, the release check, the
    entry's bounds, and each read and append of the journal.
    """
    return type(error)(f"{stands}, but it is not journaled: {error}. {rerun}")


def _journaled(seq: int, entry: Record, by: str, what: str) -> str:
    """Say which entry journals the stop, and who wrote it where another run did."""
    who = getattr(entry, "by", by)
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
    view = _view(journal)
    for _ in range(_VIEWS):
        found = next(((n, e) for n, e in view.persons.items() if same(e)), None)
        if found is not None:
            return found
        try:
            ack, _ = journal.record(view, record, tools.now())
        except NumberTaken:
            view = _view(journal)
            continue
        except Halt as halt:
            raise Refused(f"the journal refuses {what}: {halt.reason}") from None
        except StoreError as error:
            if error.answer.startswith("403"):
                raise _store_said(
                    error, f"{what} was not journaled", f"{what} was not journaled"
                ) from None
            # The stop's own rerun rule follows in `_unjournaled`, so this says none of its own.
            raise Unreachable(f"{what} may not have been journaled ({error.answer})") from None
        return ack.seq, record
    raise Unreachable(f"other writers took the number of {what} {_VIEWS} times in a row")


class Unserved(Exception):
    """The switch is pulled, and no entry says execution's cancels for the pull are done.

    The tool ends with its own exit code, so the person, or a script, reads
    that a step is left: cancelling at the broker's own console.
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
    console = "cancel each order still open at the broker's own console"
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

    The unconfirmed cancels win, so code 4 always sends the person to the
    broker's console, and the line also says why the pull is unjournaled.
    """
    if failed is not None:
        raise Unserved(f"{said}. Also, {failed}")
    raise Unserved(said)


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
