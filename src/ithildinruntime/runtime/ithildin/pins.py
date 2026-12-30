"""`ithildin pin set` and `ithildin pin unblock`: which release shadow or paper runs next.

An environment's pin, `release/pin.json`, names the image digest its VM takes at the next session.
`pin set` moves it to a digest the environment already holds a record for, which is how a release
is rolled back, and rolled forward again. It blocks the digest it replaces, so neither a re-run
deploy nor the promotion job puts that digest back. docs/architecture/07-deployment.md's
`#### How a pin back is checked and written` holds the reasoning.

1. **Everything that can refuse comes before the first write.** The digest has a deploy or a
   promotion record and no block record, its attestation passes, and its commit contains what
   `core.readers` says the environment's stored data asks for. No run of the workflow that moves
   the same pin is unfinished, because that run's write checks no tag and could land on top. Then
   the person types the environment's name, and each check whose answer can change while they read
   is asked again.
2. **It reads the journal without folding it.** A rollback may be the cure for a release whose
   fold halts, so only each entry's place in the chain and its kind are read. A journal that does
   not read clean is refused, since a lost entry could be of any kind.
3. **It writes in one order: the change record, the block, the pin.** The record says who asked for
   the move, when and why, and it is stored before anything moves, as an order is journaled before
   it is sent. So no move goes unrecorded, and nothing has to rebuild a record after a crash. The
   price is that a record can name a move that did not land, which the bucket's versions of the
   pin show. The block comes before the pin, so the old digest is never unpinned before it is
   blocked.
4. **It writes the pin on the tag it was read with**, so a pin moved meanwhile is never overwritten.
   After a failed write it reads the pin again and says what it names.
5. **It never deletes a block.** A second run that met the block may have moved the pin and rest on
   it. Where the pin still names the old digest, it names a blocked one, which the VM refuses at
   the next session, so it stops and pages rather than running on. A rerun says so first, and
   finishes the move.
6. **An unblock deletes the record it read**, on its tag, as `promotion resume` does. The bucket
   keeps the deleted version.

Neither command is journaled, because a pin holds no account's money and no account's state.
Neither knows live, where the owner deploys by hand.

What `pin set` does not hold is written in the runbook, docs/what-a-person-runs.md. That is the
confinement floor that moves with each fix, which #728 builds, what an account's caps and the
restart switches ask of a release, an order for the closing auction in doubt, which a release from
before #893 may give up, a page or a halt that says a journal lost or changed an entry, and an entry
the session still running journals after the check has read its journal.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime

from ithildinruntime.core import (
    ACCOUNTS,
    BUNDLE_READER,
    EARLIEST,
    IMAGE_STRATEGIES,
    LENGTH_READERS,
    READERS,
    REPOSITORY,
    START_READERS,
    Account,
    BlobMissing,
    Halt,
    KeyExists,
    StaleTag,
    StoreError,
    blocked_record_key,
    bundle_pin_key,
    open_samples,
    pin_change_key,
    pin_changes_prefix,
    pinned_strategies,
    release_pin_key,
    replays_owed,
    sha256_of,
)

from .clears import Tools, _caller, _who
from .release_check import Refused, Unreachable, commit_of, is_digest, open_starts

__all__ = ["BLOCK_FORMAT", "CHANGE_FORMAT", "WORKFLOWS", "pin_set", "pin_unblock"]

BLOCK_FORMAT = 1
CHANGE_FORMAT = 1

# Each environment the commands reach, with the workflow whose runs write its pin.
WORKFLOWS: Mapping[str, str] = {"shadow": "publish.yml", "paper": "promote.yml"}

Say = Callable[[str], None]


def pin_set(
    tools: Tools, environment: str, digest: str, why: str, ask: Callable[[str], str], say: Say
) -> None:
    """Move the environment's pin to `digest`, blocking the one it replaces."""
    if not is_digest(digest):
        raise Refused(f"{digest!r} is no image digest, `sha256:` and 64 lowercase hex digits")
    held, tag = _pin(tools)
    if held == digest:
        _unblocked(tools, digest)
        say(f"nothing to do: the pin names {digest} already")
        return
    if _stands(tools, held):
        block = _in_words(_read(tools, blocked_record_key(held)))
        say(f"the pin names {held}, which is blocked, {block}. {_left(held)}")
    by = _caller(tools)
    _unblocked(tools, digest)
    commit = commit_of(tools.store, digest, digest)
    if not tools.github.attested(digest, commit):
        raise Refused(
            f"gh attestation verify did not pass for {digest} at commit {commit}, so nothing shows "
            "that sign.yml on main built it. Sign gh in and run it again. Where gh is signed in "
            "and ghcr.io answers, tell the owner"
        )
    _readable(tools, environment, digest, commit, say)
    _idle(tools, environment)
    say(
        f"{environment}'s pin will move from {held} to {digest}, built from commit {commit[:12]}, "
        f"and {held} will be blocked on {environment}, because {why}"
    )
    if ask(f"Type {environment} to go on: ").strip() != environment:
        raise Refused(f"{environment} was not typed, so nothing was written")
    _readable(tools, environment, digest, commit, lambda _: None)
    _idle(tools, environment)
    _unblocked(tools, digest)
    shared = {"at": _utc(tools.now()), "by": by, "why": why}
    # A release that moves while a registered sample is open owes the sample a replay over its
    # sessions, and the sample's verdict waits for it. A record that cannot be read counts as open.
    # Shadow runs no sample, so a move there owes none.
    places = [
        a.name
        for a in ACCOUNTS.values()
        if a.environment == environment and environment != "shadow"
    ]
    owed = replays_owed([one for name in places for one in open_samples(tools.store, name)])
    change = {
        "format": CHANGE_FORMAT, "digest": digest, "replaced": held, "replay_owed": owed, **shared,
    }  # fmt: skip
    block = {"format": BLOCK_FORMAT, "digest": held, "replaced_by": digest, **shared}
    try:
        _record(tools, change)
        _block(tools, block)
        _move(tools, held, digest, tag)
        now = _read_back(tools, held, digest)
    except KeyboardInterrupt:
        raise Unreachable(f"it was stopped part way. {_left(held)}") from None
    if now != digest:
        raise Refused(
            f"the pin moved to {digest}, and another writer has since moved it to {now}. This "
            f"move left {held} blocked" + (f". {_left(held)}" if now == held else "")
        )
    if owed:
        named = ", ".join(one["registration"] or "one that could not be read" for one in owed)
        say(
            f"a registered sample is open on {environment}, {named}, so this move owes it a replay "
            f"of {digest} over its sessions. Its record keeps that, and the sample's verdict waits "
            "for the replay"
        )
    say(
        f"{environment}'s pin names {digest}, and this move left {held} blocked on {environment}. "
        f"The VM takes {digest} at the next session. A session under way keeps {held}, and a VM "
        "that is lost or rebooted before that session ends refuses to start again on it. The block "
        "covers that one digest, so the next merge still builds one that can carry the same fault"
    )


def pin_unblock(tools: Tools, environment: str, digest: str, say: Say) -> None:
    """Delete the block record of `digest` that stands, on the tag read, or say none does."""
    if not is_digest(digest):
        raise Refused(f"{digest!r} is no image digest, `sha256:` and 64 lowercase hex digits")
    key = blocked_record_key(digest)
    try:
        stored = tools.store.head(key)
    except BlobMissing:
        say(f"nothing to do: {digest} is not blocked on {environment}. Check the digest")
        return
    except StoreError as error:
        raise _said(error, f"the block at {key} could not be read") from None
    standing = _in_words(_read(tools, key))
    try:
        tools.store.delete_if_match(key, stored.etag)
    except BlobMissing:
        say(f"nothing to do: the block at {key} is gone already")
        return
    except StaleTag:
        raise Refused(
            f"the block at {key} was written again after this read, so it still stands. Run the "
            "command again, which says who set it and lifts the one it reads"
        ) from None
    except StoreError as error:
        raise _said(error, f"the block at {key} may not have been lifted", _OWNERS) from None
    say(
        f"lifted the block on {digest} on {environment}, {standing}. This command moves no pin, so "
        "read what the pin names now"
    )


def _readable(tools: Tools, environment: str, digest: str, commit: str, say: Say) -> None:
    """Refuse unless `commit` contains the first reader of all the environment's store holds."""
    needed = {EARLIEST: "no environment goes back past option 2's first release"}
    if _strategies(tools) != IMAGE_STRATEGIES:
        needed[BUNDLE_READER] = (
            f"{environment}'s strategies' pin names a bundle, which an earlier release never "
            "reads, so it would run the image's strategies. Move that pin to the image's first, "
            "with `ithildin bundle set --image`"
        )
    elif (key := _ran_a_bundle(tools)) is not None:
        needed[BUNDLE_READER] = (
            f"{key} records that {environment}'s strategies' pin has named a bundle or a choice "
            "nothing can read. An earlier release halts on the plan of a session that ran one"
        )
    for place in (a for a in ACCOUNTS.values() if a.environment == environment):
        count = _journal(tools, place, needed)
        say(f"{place.name}'s journal holds {count} entries")
        for _, key, start in open_starts(tools.store, place, tools.now()):
            if start.format in START_READERS:
                needed.setdefault(START_READERS[start.format], f"{key} is of a run still open")
    for pull_request, because in sorted(needed.items()):
        reader = tools.github.merge_commit(pull_request)
        if reader is None:
            raise Refused(f"pull request #{pull_request} has not merged, and {because}")
        if not tools.github.contains(commit, reader):
            raise Refused(
                f"{digest}, built from commit {commit[:12]}, does not contain pull request "
                f"#{pull_request}, and {because}. Pick a later digest, or fix forward"
            )


def _strategies(tools: Tools) -> str | None:
    """What the strategies' pin names, `None` where its bytes name nothing.

    An environment with none stored yet has only ever run the image's.
    """
    key = bundle_pin_key()
    try:
        return pinned_strategies(tools.store.get(key))
    except BlobMissing:
        return IMAGE_STRATEGIES
    except StoreError as error:
        raise _said(error, f"the strategies' pin at {key} could not be read") from None


def _ran_a_bundle(tools: Tools) -> str | None:
    """The newest record of a move to or from anything but the image's strategies, or `None`.

    `ithildin bundle set` alone moves that pin, and records each move before it writes. A record
    that cannot be read as one counts, since nothing then says no session ran a bundle.
    """
    try:
        keys = tools.store.list(pin_changes_prefix(), None)
        for key in sorted(keys, reverse=True):
            try:
                change = json.loads(tools.store.get(key))
                names = {change.get(name) for name in ("strategies", "replaced_strategies")}
            except (ValueError, AttributeError, TypeError, RecursionError):
                return key
            # `pin set`'s records name neither, and a first pin replaces none.
            if names - {None, IMAGE_STRATEGIES}:
                return key
    except StoreError as error:
        raise _said(error, f"{pin_changes_prefix()} could not be read") from None
    return None


def _journal(tools: Tools, place: Account, needed: dict[int, str]) -> int:
    """How many entries the account's journal holds, adding the readers it asks for to `needed`."""
    journal = tools.journal(place)
    count = 0
    try:
        # Read first, so an entry stored during the read below never looks like one that was lost.
        ends = journal.checkpoints()
        for entry in journal.read():
            count = entry.seq
            kind = str(entry.body.get("kind"))
            if kind not in READERS:
                raise Refused(
                    f"entry {count} of {place.name}'s journal is a {kind}, which this checkout "
                    "does not know. Update the checkout to main and run it again"
                )
            needed.setdefault(READERS[kind], f"{place.name}'s journal holds a {kind}")
    except Halt as halt:
        raise Refused(
            f"{place.name}'s journal does not read clean ({halt}), so what a release must read "
            "cannot be shown. Move no pin, and tell the owner"
        ) from None
    except StoreError as error:
        raise Unreachable(f"{place.name}'s journal could not be read: {error.answer}") from None
    if ends and ends[-1] > count:
        raise Refused(
            f"{place.name}'s journal ends at entry {count}, and a checkpoint holds entry "
            f"{ends[-1]}, so it lost its newest entries. Move no pin, and tell the owner"
        )
    for length, pull_request in LENGTH_READERS.items():
        if count > length:
            needed.setdefault(
                pull_request, f"{place.name}'s journal holds more than {length} entries"
            )
    return count


def _idle(tools: Tools, environment: str) -> None:
    """Refuse while a run of the workflow that writes this pin is unfinished."""
    workflow = WORKFLOWS[environment]
    found = tools.github.unfinished(workflow)
    if found:
        runs = ", ".join(
            f"https://github.com/{REPOSITORY}/actions/runs/{one}" for one in sorted(found)
        )
        raise Refused(
            f"{workflow} moves this pin too, and has not finished: {runs}. Wait for each run to "
            "end, or cancel it with gh run cancel <run id>, and run this again once it shows "
            "completed"
        )


def _stands(tools: Tools, digest: str) -> bool:
    """Whether any block record of `digest` stands, one that cannot be read included."""
    key = blocked_record_key(digest)
    try:
        tools.store.head(key)
    except BlobMissing:
        return False
    except StoreError as error:
        raise _said(error, f"the block at {key} could not be read") from None
    return True


def _unblocked(tools: Tools, digest: str) -> None:
    if not _stands(tools, digest):
        return
    block = _in_words(_read(tools, blocked_record_key(digest)))
    raise Refused(
        f"{digest} is blocked, {block}. The VM starts no blocked digest. "
        "The owner lifts the block with `ithildin pin unblock` where the digest is wanted again"
    )


def _pin(tools: Tools) -> tuple[str, str]:
    """The digest the pin names, and the tag of the bytes it was read from."""
    key = release_pin_key()
    try:
        # The tag is read first, so a pin moved between the two reads fails the write on it.
        tag = tools.store.head(key).etag
        data = tools.store.get(key)
    except BlobMissing:
        raise Refused(f"no pin is stored at {key}, so there is no release to replace") from None
    except StoreError as error:
        raise _said(error, f"the pin at {key} could not be read") from None
    try:
        digest = json.loads(data)["digest"]
    except (ValueError, KeyError, TypeError):
        digest = None
    if not is_digest(digest):
        raise Refused(f"{key} names no digest. Tell the owner")
    return digest, tag


def _record(tools: Tools, change: Mapping[str, object]) -> None:
    """Write the change record of the move asked for, before anything moves."""
    key = pin_change_key(datetime.fromisoformat(str(change["at"])))
    data = _bytes(change)
    try:
        tools.store.create(key, data, sha256_of(data))
    except StoreError as error:
        what = f"nothing moved, and the record of this try at {key} may not have been written"
        raise _said(error, what, _BOTH) from None


def _block(tools: Tools, block: Mapping[str, object]) -> None:
    """Write the block record, or leave the one that stands, whoever wrote it."""
    held = str(block["digest"])
    key = blocked_record_key(held)
    data = _bytes(block)
    try:
        tools.store.create(key, data, sha256_of(data))
    except KeyExists:
        return
    except StoreError as error:
        if error.answer.startswith("403"):
            raise _said(error, "the pin did not move, and no block was written", _BOTH) from None
        raise Unreachable(
            f"the block at {key} may not have been written ({error.answer}), and the pin did not "
            f"move. {_left(held)}"
        ) from None


def _move(tools: Tools, held: str, digest: str, tag: str) -> None:
    """Write the pin on the tag it was read with, or say what a failed write leaves."""
    key = release_pin_key()
    data = (json.dumps({"digest": digest}) + "\n").encode()
    try:
        tools.store.replace_if_match(key, data, sha256_of(data), tag)
        return
    except StoreError as error:
        failed = error.answer
    # A write with no answer may have landed, and a client that resends one that landed meets its
    # own new tag, so the pin itself says whether it moved.
    try:
        now, _ = _pin(tools)
    except (Refused, Unreachable) as unread:
        raise Unreachable(
            f"the pin may not have moved ({failed}), and reading it back failed too: {unread}. "
            f"{_left(held)}"
        ) from None
    if now == digest:
        return
    if now != held:
        raise Refused(
            f"the pin names {now}, not {digest} ({failed}), because another writer moved it. This "
            f"run left {held} blocked, since that writer may rest on it. Where {held} is wanted "
            "again, the owner lifts the block with `ithildin pin unblock`"
        )
    if failed.startswith("403"):
        raise Refused(
            f"the pin did not move: the store refused this login ({failed}). {_BOTH}. {_left(held)}"
        )
    raise Unreachable(f"the pin may not have moved ({failed}). {_left(held)}")


def _read_back(tools: Tools, held: str, digest: str) -> str:
    """The digest the pin names after the move, or a line that says the move landed."""
    try:
        return _pin(tools)[0]
    except (Refused, Unreachable) as unread:
        raise Unreachable(
            f"the pin moved to {digest} and this move left {held} blocked, but reading the pin "
            f"back failed: {unread}"
        ) from None


def _left(held: str) -> str:
    """What a block with no pin moved beside it does, and the way out."""
    return (
        f"While the pin names {held} and a block on it stands, the next session refuses to start "
        "and pages. Running this command to its end moves the pin. Its section of the runbook says "
        "how to give the move up instead"
    )


def _read(tools: Tools, key: str) -> dict[str, object] | None:
    """The block record at `key`, or `None` where it holds none this release can read."""
    try:
        record = json.loads(tools.store.get(key))
        if all(isinstance(record[name], str) for name in ("at", "by", "why")):
            return record
    except StoreError as error:
        raise _said(error, f"the block at {key} could not be read") from None
    except (ValueError, KeyError, TypeError):
        pass
    return None


def _in_words(block: Mapping[str, object] | None) -> str:
    """Who set a block, when and why, or that its record cannot be read."""
    if block is None:
        return "by a record that cannot be read"
    return f"set by {_who(str(block['by']))} at {block['at']}, because {block['why']}"


def _utc(at: datetime) -> str:
    return at.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _bytes(record: Mapping[str, object]) -> bytes:
    return (json.dumps(record, sort_keys=True) + "\n").encode()


_BOTH = "Of the roles a person holds, the owner's alone may write these today"
_OWNERS = "The owner's role alone may delete a block"


def _said(error: StoreError, what: str, may: str = "") -> Refused | Unreachable:
    """A refusal by policy names who may, and any other answer asks for a rerun."""
    if error.answer.startswith("403"):
        said = f"{what}: the store refused this login ({error.answer})"
        return Refused(f"{said}. {may}" if may else said)
    return Unreachable(f"{what} ({error.answer}). Run the command again once the store answers")
