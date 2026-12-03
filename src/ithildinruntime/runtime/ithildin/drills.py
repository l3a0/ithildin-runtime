"""`ithildin drill record`: the record one run of a drill leaves in its environment's bucket.

A person runs a drill by the steps docs/what-a-person-runs.md gives it, then
records what it showed with this command, as `core.drills` says. The record is
what a gate reads, so a drill with no record counts for nothing.

1. It names the drill by its short name in `core.DRILLS`, and refuses any
   other, so a record always names a row and gate the doc holds.
2. It takes the digest under test from the bucket's pin, unless the person
   names one, since a drill tests the release that runs. A pin that names no
   digest is refused, and nothing is written.
3. A drill whose row sends a push needs `--push`, and one that sends none
   refuses it, and the same for `--email`, so a record never leaves out
   whether a page arrived, or claims one that no step sent.
4. It reads the caller's ARN from STS before it writes, so the record names
   who ran the drill, and it writes create-only, so no record is written over.
5. It runs no release check. No release reads a drill's record, and a gate
   that does reads `core.DrillRecord`'s format.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable

from ithildinruntime.core import (
    DRILL_RECORD_FORMAT,
    DRILLS,
    Account,
    DrillRecord,
    KeyExists,
    StoreError,
    drill_record_key,
    encode,
    release_pin_key,
    sha256_of,
)

from .clears import Tools
from .release_check import Refused, Unreachable

__all__ = ["drill_record"]

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def drill_record(
    made: Tools,
    place: Account,
    drill: str,
    held: bool,
    push: bool | None,
    email: bool | None,
    digest: str | None,
    note: str,
    say: Callable[[str], None],
) -> None:
    """Write one record of `drill` on `place`'s environment, and say where it went."""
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
    under = digest if digest is not None else _pinned(made)
    if _DIGEST.fullmatch(under) is None:
        raise Refused(f"{under!r} is no digest of the form sha256:<64 lowercase hex digits>")
    by = made.caller()
    at = made.now()
    record = DrillRecord(
        DRILL_RECORD_FORMAT,
        drill,
        row.row,
        row.gate,
        place.mode.value,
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
        f"recorded {row.row!r} on {place.mode.value} at {key}: the outcome {outcome}{pages}, "
        f"on {under}"
    )


def _pinned(made: Tools) -> str:
    """The digest the bucket's pin names, which is the release the drill tested."""
    key = release_pin_key()
    try:
        data = made.store.get(key)
    except StoreError as error:
        raise Unreachable(f"{key} could not be read: {error.answer}. Give --digest") from None
    try:
        found = json.loads(data)
    except ValueError:
        found = None
    digest = found.get("digest") if isinstance(found, dict) else None
    if not isinstance(digest, str):
        raise Refused(f"{key} names no digest, so nothing was written. Give --digest")
    return digest
