"""`ithildin halt clear` and `ithildin stop clear`: a person's release of a halt or a fired stop.

docs/what-a-person-runs.md's `##### Resume trading` says what each does for a
person. Both write through `Journal.record`, the one way an entry is added, so
the fold refuses before anything is stored what it would halt on.

Each command reads the journal again after another writer takes the number it
tried, and checks its retry key before it appends again, so a command run
twice, or rerun after a crash, journals its entry once. Where there is nothing
to do, it names the entry that already did it and who wrote that entry.
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from ithildinruntime.core import (
    Account,
    BlobMissing,
    BlobStore,
    CodecError,
    Halt,
    KeyExists,
    ReleaseTest,
    StaleTag,
    StopBlob,
    StoreError,
    account_halts_prefix,
    caps_key,
    decode,
    encode,
    find_in,
    is_firing,
    loss_stop_key,
    open_firings,
    parse_release_needs_blob,
    release_key,
    sha256_of,
)
from ithildinruntime.journal import (
    ClearEntry,
    Journal,
    NumberTaken,
    Record,
    StopClearedEntry,
    StopFiredEntry,
    StopStoredEntry,
    View,
    past_bounds,
)

from .release_check import GitHub, Refused, Unreachable, check

__all__ = ["Tools", "halt_clear", "stop_clear"]

# How many views one command's entries are tried on, since another writer can take each number.
_VIEWS = 8
# A decision's result key, `<deployment>/<run>/<decision>/<stage>`, which names no firing.
_RESULT = re.compile(r"([^/]+)/([0-9]{4}-[0-9]{2}-[0-9]{2})/([0-9]{8}T[0-9]{6}Z)/([^/]+)")
_SETUP = "step 7 of `### Set up the shadow environment` in docs/what-a-person-runs.md writes them"


@dataclass(frozen=True)
class Tools:
    """What a command acts with: the account's store, who is running it, GitHub and a clock."""

    store: BlobStore
    caller: Callable[[], str]
    github: GitHub
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    writer: str = ""

    def journal(self, account: Account) -> Journal:
        return Journal(self.store, account.name, self.writer or secrets.token_hex(16))


Say = Callable[[str], None]


def halt_clear(tools: Tools, account: Account, given: str, reason: str, say: Say) -> None:
    """Journal a `clear` of one firing that holds `account`, naming why and who.

    It refuses a decision's result key, a firing no list of the account's open
    firings shows, a halt over a capture not yet stored, and an account whose
    hard caps are missing or unreadable. On an account whose caps set
    `release_needs_blob` it writes the owner's release blob first.
    """
    firing = given.strip()
    if (result := _RESULT.fullmatch(firing)) is not None:
        _result(tools, account, firing, result, say)
        return
    if not is_firing(firing):
        raise Refused(
            f"{firing!r} is no halt's id: an account halt's name, <strategy>/<name> for a strategy "
            "halt, or an unmatched entry's number"
        )
    by = _caller(tools)
    journal = tools.journal(account)
    view = _view(journal)
    find = find_in(tools.store.get)
    standing = {f.firing: f for f in _open(tools, account, view) if f.firing is not None}
    if firing not in standing:
        done = _cleared(view, firing)
        if done is not None:
            seq, entry = done
            say(f"nothing to do: {firing} is released, by entry {seq}, a clear by {entry.by}")
            return
        raise Refused(
            f"no list of {account.name}'s open firings shows {firing}, so a clear of it would "
            "release a halt that takes the name later. Run `ithildin halt clear` only for a firing "
            "that stands"
        )
    key = standing[firing].key
    if key is not None:
        _stored_captures(tools.store, key)
    caps = _find(find, caps_key(account.name))
    if caps is None:
        raise Refused(
            f"{caps_key(account.name)} is missing, so the release test can release nothing. "
            f"Write the hard caps first: {_SETUP}"
        )
    needs = parse_release_needs_blob(caps, account.name)
    check(tools.store, account, ["clear"], tools.github, tools.now())
    release = _release_blob(tools.store, account, firing, say) if needs else None
    record = ClearEntry(firing, release, reason, by)
    _bounds(record)
    for _ in range(_VIEWS):
        try:
            ack, view = journal.record(view, record, tools.now())
        except NumberTaken:
            view = _view(journal)
            done = _cleared(view, firing, release)
            if done is not None:
                seq, entry = done
                say(f"nothing more to do: entry {seq} journals this clear, by {entry.by}")
                return
            continue
        except Halt as halt:
            raise Refused(f"the journal refuses the clear: {halt.reason}") from None
        except StoreError as error:
            raise Unreachable(_wrote(error, "the clear was not journaled", release)) from None
        say(f"entry {ack.seq} journals the clear of {firing}, by {by}")
        _after(tools, account, journal, firing, say)
        return
    raise Unreachable(f"other writers took the clear's number {_VIEWS} times in a row")


def stop_clear(tools: Tools, account: Account, reason: str, say: Say) -> None:
    """Clear the account's fired loss stop in the four steps 06-runtime.md gives.

    1. Where no firing stands and the blob is a covered firing's, an earlier
       clear died before its delete, so it deletes that blob on its tag and
       journals nothing.
    2. It completes the firing as the latch's settle does, and goes on only
       once the firing has its `stop_stored`.
    3. It journals `stop_cleared`, once every release still running reads it.
    4. It deletes the blob with `If-Match` on the tag `stop_stored` names.
    """
    by = _caller(tools)
    journal = tools.journal(account)
    key = loss_stop_key(account.name)
    for _ in range(_VIEWS):
        view = _view(journal)
        latch = view.stop
        tag = _tag(tools.store, key)
        standing = latch.standing
        if standing is None:
            if latch.alone:
                seq, verdict = latch.alone[-1]
                fired = StopFiredEntry(
                    secrets.token_hex(16),
                    None,
                    None,
                    None,
                    verdict.verdict.loss,
                    f"the verdict of {verdict.client_order_id} at entry {seq} read the day's loss "
                    "past its stop",
                )
                _write(tools, journal, view, fired, "the firing of a verdict")
                continue
            if tag is not None and tag in latch.tags:
                _delete(tools.store, key, tag, say, "the blob a cleared firing left")
                return
            if tag is not None:
                _write(
                    tools,
                    journal,
                    view,
                    _orphan(tools.store, key, account, latch.firings),
                    "the firing of a blob no entry names",
                )
                continue
            cleared = [(n, e) for n, e in view.persons.items() if isinstance(e, StopClearedEntry)]
            if cleared:
                seq, entry = cleared[-1]
                say(
                    f"nothing to do: no loss stop stands, and entry {seq} cleared the last, "
                    f"by {entry.by}"
                )
            else:
                say("nothing to do: no loss stop stands")
            return
        if standing.stored is None:
            if tag is not None and tag in latch.tags:
                _delete(tools.store, key, tag, say, "the blob a cleared firing left")
                continue
            if tag is None:
                entry = standing.entry
                blob = StopBlob(
                    entry.firing,
                    account.name,
                    entry.deployment,
                    entry.run,
                    entry.decision_at,
                    entry.reading,
                    entry.reason,
                    standing.seq,
                )
                data = encode(blob)
                try:
                    tools.store.create(key, data, sha256_of(data))
                except KeyExists:
                    continue
                except StoreError as error:
                    raise Unreachable(f"{key} was not stored: {error.answer}") from None
                say(f"stored {key} for the firing at entry {standing.seq}")
                continue
            _write(tools, journal, view, StopStoredEntry(standing.seq, tag), "its stop_stored")
            continue
        check(tools.store, account, ["stop_cleared"], tools.github, tools.now())
        record = StopClearedEntry(standing.seq, reason, by)
        _bounds(record)
        try:
            ack, _ = journal.record(view, record, tools.now())
        except NumberTaken:
            continue
        except Halt as halt:
            raise Refused(f"the journal refuses the clear: {halt.reason}") from None
        except StoreError as error:
            raise Unreachable(_wrote(error, "the clear was not journaled", None)) from None
        say(f"entry {ack.seq} journals the clear of the firing at entry {standing.seq}, by {by}")
        _delete(tools.store, key, standing.stored.etag, say, "the stop's blob")
        return
    raise Unreachable(f"other writers took the stop's numbers {_VIEWS} times in a row")


def _result(tools: Tools, account: Account, given: str, result: re.Match[str], say: Say) -> None:
    """A result's halt ends with its decision, so name the hold its fault wrote, if any."""
    deployment, _, decision, _ = result.groups()
    if deployment != account.deployment:
        raise Refused(f"{given} names the deployment {deployment}, not {account.deployment}")
    prefix = account_halts_prefix(account.name)
    try:
        keys = tools.store.list(prefix, None)
    except StoreError as error:
        raise Unreachable(f"{prefix} could not be listed: {error.answer}") from None
    named = [
        k.removeprefix(prefix).removesuffix(".json")
        for k in keys
        if re.fullmatch(rf"execution-[^/]+-{decision}-[0-9]+\.json", k.removeprefix(prefix))
    ]
    if named:
        commands = "; ".join(
            f"ithildin halt clear --account {account.name} {n} --reason <why>" for n in named
        )
        raise Refused(
            f"{given} is a decision's result, whose halt ended with its decision. Its fault wrote "
            f"the hold {', '.join(named)}, which holds the account, so clear that: {commands}"
        )
    say(f"nothing to do: {given} is a decision's result, whose halt ended with its decision")


def _open(tools: Tools, account: Account, view: View):
    def keys(prefix: str) -> list[str]:
        try:
            return list(tools.store.list(prefix, None))
        except StoreError as error:
            raise Unreachable(f"{prefix} could not be listed: {error.answer}") from None

    unmatched = {u.seq: view.clears_after(u.seq) for u in view.unmatched}
    return open_firings(keys, find_in(tools.store.get), account.name, view.clears, unmatched)


def _cleared(
    view: View, firing: str, release: str | None | bool = False
) -> tuple[int, ClearEntry] | None:
    """The newest `clear` naming `firing`, and the release blob given where that must match."""
    found = [
        (seq, entry)
        for seq, entry in view.persons.items()
        if isinstance(entry, ClearEntry)
        and entry.firing == firing
        and (release is False or entry.release == release)
    ]
    return found[-1] if found else None


def _stored_captures(store: BlobStore, key: str) -> None:
    """Refuse while the halt names a capture not yet stored, as design.md's rule 1 asks."""
    try:
        body = json.loads(store.get(key))
    except BlobMissing:
        return
    except StoreError as error:
        raise Unreachable(f"{key} could not be read: {error.answer}") from None
    except ValueError:
        return
    halt = body.get("halt") if isinstance(body, dict) else None
    unstored = halt.get("unstored") if isinstance(halt, dict) else None
    for ref in unstored or ():
        capture, sha = (
            (ref.get("key"), ref.get("sha256")) if isinstance(ref, dict) else (None, None)
        )
        try:
            stored = store.head(str(capture)).ref.sha256 if capture else None
        except BlobMissing:
            stored = None
        except StoreError as error:
            raise Unreachable(f"{capture} could not be read: {error.answer}") from None
        if stored is None or stored != sha:
            raise Refused(
                f"{key} names a capture not yet stored at {capture}, so the clear is refused until "
                "it is stored, as design.md's `### Rule 1: a write S3 refuses or does not answer` "
                "says"
            )


def _release_blob(store: BlobStore, account: Account, firing: str, say: Say) -> str:
    """Write the owner's release blob for `firing`, or find the same one there, by its SHA-256."""
    data = json.dumps(
        {"account": account.name, "firing": firing}, sort_keys=True, separators=(",", ":")
    ).encode()
    sha = sha256_of(data)
    key = release_key(account.name, sha)
    try:
        store.create(key, data, sha)
    except KeyExists:
        return sha
    except StoreError as error:
        raise Unreachable(
            f"the release blob {key} was not stored ({error.answer}), and only the owner's role "
            "may write it. Nothing was journaled"
        ) from None
    say(f"stored the release blob {key}")
    return sha


def _after(tools: Tools, account: Account, journal: Journal, firing: str, say: Say) -> None:
    """Say whether the release test now releases the firing, read from a fresh view."""
    try:
        view = journal.view()
    except (StoreError, Halt):
        say("the journal could not be read again, so whether the firing is released is not known")
        return
    seq = int(firing) if firing.isdigit() else None
    clears = view.clears_after(seq) if seq is not None else view.clears
    why = ReleaseTest(find_in(tools.store.get), account.name, clears).why_held(firing)
    say("the release test releases it" if why is None else f"it still holds: {why}")


def _orphan(store: BlobStore, key: str, account: Account, taken: dict[str, int]) -> StopFiredEntry:
    """The firing a blob no entry names holds, as the latch reads it."""
    try:
        blob = decode(store.get(key), StopBlob)
    except (StoreError, CodecError) as error:
        why = error.answer if isinstance(error, StoreError) else str(error)
        return StopFiredEntry(
            secrets.token_hex(16),
            None,
            None,
            None,
            None,
            f"{key} holds no firing this release reads: {why}",
        )
    if blob.account != account.name:
        return StopFiredEntry(
            secrets.token_hex(16),
            None,
            None,
            None,
            None,
            f"{key} holds a firing of another account",
        )
    firing = secrets.token_hex(16) if blob.firing in taken else blob.firing
    return StopFiredEntry(
        firing, blob.deployment, blob.run, blob.decision_at, blob.reading, blob.reason
    )


def _write(tools: Tools, journal: Journal, view: View, record: Record, what: str) -> None:
    """Journal one entry that completes a firing. A number another writer took is read again."""
    try:
        journal.record(view, record, tools.now())
    except NumberTaken:
        return
    except Halt as halt:
        raise Refused(f"the journal refuses {what}: {halt.reason}") from None
    except StoreError as error:
        raise Unreachable(f"{what} was not journaled: {error.answer}") from None


def _delete(store: BlobStore, key: str, tag: str, say: Say, what: str) -> None:
    try:
        store.delete_if_match(key, tag)
    except BlobMissing:
        say(f"{what} at {key} is gone already")
        return
    except StaleTag:
        say(f"{key} now holds a later firing's blob, which stays")
        return
    except StoreError as error:
        raise Unreachable(
            f"{what} at {key} was not deleted ({error.answer}). Run the command again, which "
            "deletes it"
        ) from None
    say(f"deleted {what} at {key}")


def _tag(store: BlobStore, key: str) -> str | None:
    try:
        return store.head(key).etag
    except BlobMissing:
        return None
    except StoreError as error:
        raise Unreachable(f"{key} could not be read: {error.answer}") from None


def _find(find: Callable[[str], bytes | None], key: str) -> bytes | None:
    try:
        return find(key)
    except StoreError as error:
        raise Refused(
            f"{key} could not be read ({error.answer}), so the release test can release nothing"
        ) from None


def _view(journal: Journal) -> View:
    try:
        return journal.view()
    except Halt as halt:
        raise Refused(
            f"the journal cannot be read: {halt.reason}. If it holds a kind this checkout does not "
            "read, update the checkout and run the command again"
        ) from None
    except StoreError as error:
        raise Unreachable(f"the journal could not be read: {error.answer}") from None


def _caller(tools: Tools) -> str:
    try:
        return tools.caller()
    except Exception as error:
        raise Unreachable(str(error) or type(error).__name__) from None


def _bounds(record: Record) -> None:
    if past := past_bounds(record):
        raise Refused(f"the entry would be past a bound of its kind: {'; '.join(past)}")


def _wrote(error: StoreError, what: str, release: str | None) -> str:
    stored = "" if release is None else f", after the release blob {release} was stored"
    return f"{what} ({error.answer}){stored}. Run the command again, which goes on from there"
