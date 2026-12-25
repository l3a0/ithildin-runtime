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
   the person types the environment's name, and the two checks that another run can change while
   they read are asked again.
2. **It reads the journal without folding it.** A rollback may be the cure for a release whose
   fold halts, so only each entry's place in the chain and its kind are read. A journal that does
   not read clean is refused, since a lost entry could be of any kind.
3. **It writes in one order: the block, the pin, the change record.** The block comes first, so
   no moment has the old digest both unpinned and free to come back. The pin is written on the
   tag it was read with, so a pin moved meanwhile is never overwritten.
4. **A pin write the store refuses deletes the block this run made**, on the tag its create
   returned, so a refused move leaves nothing behind. A pin write with no answer may have landed.
   The pin is read again, and where it still names the old digest the block stays, because the
   write can yet land. The pin then names a blocked digest, which the VM refuses at the next
   session, so it stops and pages rather than running on. A rerun finishes the move.
5. **The change record is written last, with the block's own time.** `release/changes/` then holds
   one record for each move, who made it and why. Where a crash left it out, a rerun finds the
   pin moved and writes it from the block.
6. **An unblock deletes the record it read**, on its tag, as `promotion resume` does. The bucket
   keeps the deleted version.

Neither command is journaled, because a pin holds no account's money and no account's state.
Neither knows live, where the owner deploys by hand.

What `pin set` does not hold is written in the runbook, docs/what-a-person-runs.md. That is the
confinement floor that moves with each fix, which #728 builds, and an entry the session still
running journals after the check has read its journal.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime

from ithildinruntime.core import (
    ACCOUNTS,
    EARLIEST,
    LENGTH_READERS,
    READERS,
    REPOSITORY,
    START_READERS,
    Account,
    BlobMissing,
    Conflict,
    Halt,
    KeyExists,
    StaleTag,
    StoreError,
    blocked_record_key,
    pin_change_key,
    release_pin_key,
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
        _finish(tools, digest, say)
        return
    by = _caller(tools)
    _unblocked(tools, digest)
    commit = commit_of(tools.store, digest, digest)
    if not tools.github.attested(digest, commit):
        raise Refused(
            f"gh attestation verify did not pass for {digest} at commit {commit}, so nothing shows "
            f"that sign.yml on main built it. Where gh is signed in and ghcr.io answers, tell the "
            "owner"
        )
    _readable(tools, environment, digest, commit, say)
    _idle(tools, environment)
    say(
        f"{environment}'s pin will move from {held} to {digest}, built from commit {commit[:12]}, "
        f"and {held} will be blocked on {environment}, because {why}"
    )
    if ask(f"Type {environment} to go on: ").strip() != environment:
        raise Refused(f"{environment} was not typed, so nothing was written")
    _idle(tools, environment)
    _unblocked(tools, digest)
    block = {
        "format": BLOCK_FORMAT,
        "digest": held,
        "replaced_by": digest,
        "at": _utc(tools.now()),
        "by": by,
        "why": why,
    }
    made = _block(tools, block)
    if made is None:
        block = _standing_for(tools, block)
    _move(tools, held, digest, tag, made)
    say(f"{environment}'s pin names {digest}")
    _record(tools, block)
    now, _ = _pin(tools)
    if now != digest:
        raise Refused(
            f"the pin moved to {digest}, and another writer has since moved it to {now}. The block "
            f"on {held} and the record of the move stand"
        )
    say(
        f"blocked {held} on {environment}, by {_who(str(block['by']))}. The VM takes {digest} at "
        "the next session, and a session under way keeps its own. The block covers that one "
        "digest, so the next merge still builds one that can carry the same fault"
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
    say(f"lifted the block on {digest} on {environment}, {standing}. The pin did not move")


def _readable(tools: Tools, environment: str, digest: str, commit: str, say: Say) -> None:
    """Refuse unless `commit` contains the first reader of all the environment's store holds."""
    needed = {EARLIEST: "no environment goes back past option 2's first release"}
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


def _journal(tools: Tools, place: Account, needed: dict[int, str]) -> int:
    """How many entries the account's journal holds, adding the readers it asks for to `needed`."""
    journal = tools.journal(place)
    count = 0
    try:
        for entry in journal.read():
            count = entry.seq
            kind = str(entry.body.get("kind"))
            if kind not in READERS:
                raise Refused(
                    f"entry {count} of {place.name}'s journal is a {kind}, which this checkout "
                    "does not know. Update the checkout to main and run it again"
                )
            needed.setdefault(READERS[kind], f"{place.name}'s journal holds a {kind}")
        ends = journal.checkpoints()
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


def _unblocked(tools: Tools, digest: str) -> None:
    key = blocked_record_key(digest)
    try:
        tools.store.head(key)
    except BlobMissing:
        return
    except StoreError as error:
        raise _said(error, f"the block at {key} could not be read") from None
    raise Refused(
        f"{digest} is blocked, {_in_words(_read(tools, key))}. The VM starts no blocked digest. "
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


def _block(tools: Tools, block: Mapping[str, object]) -> str | None:
    """Create the block record and return its tag, or `None` where one stands already."""
    key = blocked_record_key(str(block["digest"]))
    data = _bytes(block)
    try:
        return tools.store.create(key, data, sha256_of(data))
    except KeyExists:
        return None
    except StoreError as error:
        if error.answer.startswith("403"):
            raise _said(error, "nothing was written", _BOTH) from None
        raise Unreachable(
            f"the block at {key} may not have been written ({error.answer}), and the pin did not "
            f"move. {_left(str(block['digest']))}"
        ) from None


def _standing_for(tools: Tools, block: dict[str, object]) -> dict[str, object]:
    """The standing block where it is this move's, from a run cut short, and else `block`."""
    stood = _read(tools, blocked_record_key(str(block["digest"])))
    if stood is None or stood["replaced_by"] != block["replaced_by"]:
        return block
    return block if _recorded(tools, stood) else stood


def _move(tools: Tools, held: str, digest: str, tag: str, made: str | None) -> None:
    """Write the pin on the tag it was read with, or put back what this run wrote and refuse."""
    key = release_pin_key()
    data = (json.dumps({"digest": digest}) + "\n").encode()
    try:
        tools.store.replace_if_match(key, data, sha256_of(data), tag)
        return
    except Conflict:
        why = "another write of the pin was under way"
    except StoreError as error:
        if error.answer.startswith("403"):
            why = f"the store refused this login ({error.answer}). {_BOTH}"
        else:
            # A write with no answer may have landed, and a client that resends one that landed
            # meets its own new tag, so the pin itself says whether it moved.
            try:
                now, _ = _pin(tools)
            except Refused:
                now = "no digest"
            except Unreachable:
                now = None
            if now == digest:
                return
            if now is None or not isinstance(error, (StaleTag, BlobMissing)):
                raise Unreachable(
                    f"the pin may not have moved ({error.answer}). {_left(held)}"
                ) from None
            why = f"another writer moved it meanwhile, and it names {now}"
    raise Refused(f"the pin did not move: {why}. {_undone(tools, held, made)}")


def _left(held: str) -> str:
    """What a block with no pin moved beside it does, and the two ways out."""
    return (
        f"While the pin names {held} and a block on it stands, the next session refuses to start "
        "and pages. Run the command again once the store answers, which finishes the move, or the "
        "owner gives the move up by lifting the block with `ithildin pin unblock`"
    )


def _undone(tools: Tools, held: str, made: str | None) -> str:
    """Delete the block this run created, and say what stands."""
    if made is None:
        return f"{held} was blocked before this run and still is"
    key = blocked_record_key(held)
    try:
        tools.store.delete_if_match(key, made)
    except BlobMissing:
        pass
    except StoreError as error:
        return (
            f"The block this run wrote at {key} could not be deleted ({error.answer}). "
            f"{_left(held)}"
        )
    return "The block this run wrote was deleted, so nothing changed"


def _finish(tools: Tools, digest: str, say: Say) -> None:
    """Write the change record of each move to `digest` that a crash cut short, or do nothing."""
    prefix = blocked_record_key(digest).removesuffix(f"{digest}.json")
    try:
        keys = tools.store.list(prefix, None)
    except StoreError as error:
        raise _said(error, f"{prefix} could not be listed") from None
    left = [block for block in (_read(tools, key) for key in keys) if block is not None]
    left = [b for b in left if b["replaced_by"] == digest and not _recorded(tools, b)]
    for block in left:
        _record(tools, block)
        say(f"wrote the record of the move from {block['digest']}, which an earlier run left out")
    if not left:
        say(f"nothing to do: the pin names {digest} already")


def _record(tools: Tools, block: Mapping[str, object]) -> None:
    """Write the change record of the move `block` was written for, at the block's own time."""
    key = _change_key(block)
    record = {
        "format": CHANGE_FORMAT,
        "digest": block["replaced_by"],
        "replaced": block["digest"],
        "at": block["at"],
        "by": block["by"],
        "why": block["why"],
    }
    data = _bytes(record)
    try:
        tools.store.create(key, data, sha256_of(data))
    except KeyExists:
        return
    except StoreError as error:
        raise _said(
            error, f"the pin moved, and its record at {key} may not have been written", _BOTH
        ) from None


def _recorded(tools: Tools, block: Mapping[str, object]) -> bool:
    key = _change_key(block)
    try:
        tools.store.head(key)
    except BlobMissing:
        return False
    except StoreError as error:
        raise _said(error, f"{key} could not be read") from None
    return True


def _read(tools: Tools, key: str) -> dict[str, object] | None:
    """The block record at `key`, or `None` where it holds none this release can read."""
    try:
        record = json.loads(tools.store.get(key))
        wanted = ("digest", "replaced_by", "at", "by", "why")
        if all(isinstance(record[name], str) for name in wanted):
            _change_key(record)
            return record
    except BlobMissing:
        return None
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


def _change_key(block: Mapping[str, object]) -> str:
    return pin_change_key(datetime.fromisoformat(str(block["at"])))


def _utc(at: datetime) -> str:
    return at.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _bytes(record: Mapping[str, object]) -> bytes:
    return (json.dumps(record, sort_keys=True) + "\n").encode()


_BOTH = "The owner's role alone may write the pin and a block today"
_OWNERS = "The owner's role alone may delete a block"


def _said(error: StoreError, what: str, may: str = "") -> Refused | Unreachable:
    """A refusal by policy names who may, and any other answer asks for a rerun."""
    if error.answer.startswith("403"):
        said = f"{what}: the store refused this login ({error.answer})"
        return Refused(f"{said}. {may}" if may else said)
    return Unreachable(
        f"{what} ({error.answer}). Run the command again once the store answers. A rerun reads "
        "what is stored first, and finishes what a run before it left"
    )
