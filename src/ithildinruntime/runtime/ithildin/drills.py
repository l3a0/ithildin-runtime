"""`ithildin drill record`: the record one run of a drill leaves in its environment's bucket.

A person runs a drill by the steps docs/what-a-person-runs.md gives it, then
records what it showed with this command, as `core.drills` says. The record is
what a gate reads, so a drill with no record counts for nothing.

1. It names the drill by its short name in `core.DRILLS`, and refuses any
   other, so a record always names a row and gate the doc holds.
2. It names the session the drill ran in, by its date, and takes the digest
   under test from that session's plan, since a drill tests the release the
   session ran. The bucket's pin names the release the next session takes, so
   a merge during the session would name a release nobody drilled. A session
   with no plan, or a plan that names no digest, is refused, and nothing is
   written.
3. A drill whose row sends a push needs `--push`, and one that sends none
   refuses it, and the same for `--email`, so a record never leaves out
   whether a page arrived, or claims one that no step sent.
4. Its note is refused where it holds what looks like an account id, an ARN,
   an instance id or an address, with or without its scheme, since a note may be
   quoted on a public issue.
5. It reads the caller's ARN from STS before it writes, so the record names
   who ran the drill, and it writes create-only, so no record is written over.
6. It runs no release check. No release reads a drill's record, and a gate
   that does reads `core.DrillRecord`'s format.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date

from ithildinruntime.core import (
    DRILL_RECORD_FORMAT,
    DRILLS,
    Account,
    BlobMissing,
    CodecError,
    DrillRecord,
    KeyExists,
    Plan,
    StoreError,
    decode,
    drill_record_key,
    encode,
    plan_key,
    sha256_of,
)

from .clears import Tools
from .release_check import Refused, Unreachable, is_digest, is_run

__all__ = ["drill_record"]

# What a note must not hold: a 12-digit account id, dashed or not, an ARN, an instance id, an
# email address, or a web address with or without its scheme. A unit such as `ithildin-data@1`
# and a time written "@ 13:31" are neither, so a note may name them.
_PRIVATE = re.compile(
    r"\b[0-9]{12}\b|\b[0-9]{4}-[0-9]{4}-[0-9]{4}\b|\barn:aws|\bi-[0-9a-f]{8,17}\b|https?://"
    r"|[\w.+-]+@[\w-]+\.[A-Za-z]|\b[\w-]+(?:\.[\w-]+)+/\S"
)


def drill_record(
    made: Tools,
    place: Account,
    drill: str,
    session: str,
    held: bool,
    push: bool | None,
    email: bool | None,
    note: str,
    say: Callable[[str], None],
) -> None:
    """Write one record of `drill`, run in `session` on `place`'s environment, and say where."""
    row = DRILLS.get(drill)
    if row is None:
        known = ", ".join(sorted(DRILLS))
        raise Refused(f"{drill!r} names no drill this tool records. It records {known}")
    for given, needed, what in ((push, row.push, "--push"), (email, row.email, "--email")):
        if needed and given is None:
            raise Refused(f"{row.row!r} sends a page, so give {what} arrived or {what} missing")
        if not needed and given is not None:
            raise Refused(f"{row.row!r} sends no page that {what} could name, so leave it out")
    if not note.strip():
        raise Refused("--note says nothing. Say what the drill showed, with no address or id")
    if _PRIVATE.search(note) is not None:
        raise Refused(
            "--note holds what looks like an account id, an ARN, an instance id or an address. "
            "Say what the drill showed without it"
        )
    under = _session_digest(made, place, session)
    by = made.caller()
    at = made.now()
    record = DrillRecord(
        DRILL_RECORD_FORMAT,
        drill,
        row.row,
        row.gate,
        place.environment,
        place.deployment,
        session,
        under,
        at,
        held,
        push,
        email,
        by,
        note.strip(),
    )
    data = encode(record)
    key = drill_record_key(drill, at)
    try:
        made.store.create(key, data, sha256_of(data))
    except KeyExists:
        raise Refused(
            f"{key} already holds a record, so nothing was written. Run it again"
        ) from None
    outcome = "held" if held else "did not hold"
    pages = "".join(
        f", the {what} {'arrived' if value else 'did not arrive'}"
        for what, value in (("push", push), ("email", email))
        if value is not None
    )
    say(
        f"recorded {row.row!r} on {place.environment} at {key}: the outcome {outcome}{pages}, "
        f"in the session of {session} on {under}"
    )


def _session_digest(made: Tools, place: Account, session: str) -> str:
    """The digest the session's plan names, which is the release the drill tested."""
    try:
        valid = is_run(session) and date.fromisoformat(session).isoformat() == session
    except ValueError:
        valid = False
    if not valid:
        raise Refused(f"--session {session!r} is no session date of the form YYYY-MM-DD")
    key = plan_key(place.deployment, session)
    try:
        plan = decode(made.store.get(key), Plan)
    except BlobMissing:
        raise Refused(
            f"{key} is not stored, so no session ran on {session} for the drill to test. "
            "Name the session the drill ran in"
        ) from None
    except StoreError as error:
        raise Unreachable(f"{key} could not be read: {error.answer}") from None
    except CodecError as error:
        raise Refused(f"{key} is no plan this checkout reads: {error}") from None
    if not is_digest(plan.release):
        raise Refused(f"{key} names no digest as its release, so nothing was written")
    return plan.release
