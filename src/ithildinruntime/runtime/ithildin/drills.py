"""`ithildin drill record`: the record one run of a drill leaves in its environment's bucket.

A person runs a drill by the steps docs/what-a-person-runs.md gives it, then
records what it showed with this command, as `core.drills` says. The record is
what a gate reads, so a drill with no record counts for nothing.

1. It names the drill by its short name in `core.DRILLS`, and refuses any
   other, so a record always names a row and gate the doc holds.
2. It names the account's deployment and the session the drill ran in, by its
   date, and takes the digest under test from that session's plan, since a
   drill tests the release the session ran. The bucket's pin names the release
   the next session takes, so a merge during the session would name a release
   nobody drilled. It refuses, and writes nothing, where the session has no
   plan, where the plan names no digest, or another deployment, session or
   mode, or where no supervisor start of the session ran the plan's release,
   or where a start from the first one on the plan's release on ran another
   release. A start before that first one stored no plan and released no
   worker, so it is passed over.
3. A drill whose row sends a push needs `--push`, and one that sends none
   refuses it, and the same for `--email`, so a record never leaves out
   whether a page arrived, or claims one that no step sent.
4. Its note is refused where it holds what has the form of an account id, an
   ARN, an instance id, a UUID such as the dead-man check's ping id, 32 hex
   digits standing alone such as a boot id with its dashes taken out, an email
   address or a web address, since a note may be quoted on a public issue. The
   session's own release digest, from its plan, is passed over first, so a note
   may name it, and any other digest is searched like the rest. A session it
   refuses, or whose plan it cannot read, has its note checked too, with
   nothing passed over where no plan of the session was accepted. Its starts are
   read after the note is checked. A name with no fixed form, such as the push
   topic's or an IAM user's, is the person's to leave out.
5. It reads the caller's ARN from STS before it writes, so the record names
   who ran the drill, and it writes create-only, so no record is written over.
6. It runs no release check. No release reads a drill's record, and
   neither does paper's promotion job. `ithildin sample open` reads the
   newest record of each route to the phone, and a person reads the rest
   at a gate.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date

from ithildinruntime.core import (
    BUNDLE_DRILL_RECORD_FORMAT,
    DRILL_RECORD_FORMAT,
    DRILLS,
    Account,
    BlobMissing,
    BundleDrillRecord,
    CodecError,
    DrillRecord,
    KeyExists,
    Plan,
    StoreError,
    SupervisorStart,
    drill_record_key,
    encode,
    plan_key,
    read_plan,
    read_start,
    release_said,
    sha256_of,
    starts_prefix,
    what_ran,
)

from .clears import Tools
from .release_check import Refused, Unreachable, is_digest, is_run

__all__ = ["drill_record"]

# What a note must not hold, by the form each has: a 12-digit account id, dashed or not, an ARN,
# an instance id, a UUID, dashed or not, a web address with its scheme, or one with no scheme
# whose host ends in a word, and an email address. A unit such as `ithildin-data@1.service`, the
# metadata address and a fraction such as 0.5/1.0 have none of these forms, so a note may name
# them. The session's own release digest becomes `_` before the search, since its hex digits
# can hold 12 decimal digits in a row. An underscore, unlike a space, ends a host's path the way
# the digest did, and unlike a letter it leaves an id glued after the digest standing alone, so
# both are still refused. Any other digest is searched like any other text. An ARN is found
# wherever `arn:aws` stands, since a word glued before it would hide a word boundary, so a word
# ending in "arn" before `:aws` is refused too.
_PRIVATE = re.compile(
    r"(?<![0-9])[0-9]{12}(?![0-9])|(?<![0-9])[0-9]{4}-[0-9]{4}-[0-9]{4}(?![0-9])|arn:aws"
    r"|(?<![0-9a-z])i-[0-9a-f]{8,17}(?![0-9a-z])"
    r"|(?<![0-9a-z])[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?![0-9a-z])"
    r"|(?<![0-9a-z])[0-9a-f]{32}(?![0-9a-z])"
    r"|https?://|\b[\w-]+(?:\.[\w-]+)*\.[A-Za-z][\w-]*/\S"
    r"|[\w.+-]+@(?![\w.-]*\.(?:service|timer|target|socket|path)\b)[A-Za-z][\w-]*\.[A-Za-z]",
    re.IGNORECASE,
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
    try:
        plan = _session_plan(made, place, session)
    except (Refused, Unreachable):
        # A refused session's note goes on a public issue, so it is checked all the same, and
        # so is one whose plan could not be read.
        _check_note(note)
        raise
    under = plan.release
    _check_note(note.replace(under, "_"))
    _started_on(made, place, session, under)
    by = made.caller()
    at = made.now()
    named = (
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
    record = (
        DrillRecord(DRILL_RECORD_FORMAT, *named)
        if plan.bundle is None
        else BundleDrillRecord(BUNDLE_DRILL_RECORD_FORMAT, *named, bundle=plan.bundle)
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
        f"in the session of {session} on {release_said(what_ran(under, plan.bundle))}"
    )


def _check_note(text: str) -> None:
    """Refuse `text` where it holds what has the form of an id or an address."""
    found = _PRIVATE.search(text)
    if found is not None:
        raise Refused(
            f"--note holds {found.group()!r}, which has the form of an account id, an ARN, an "
            "instance id, a UUID, dashed or not, or an address. Say what the drill showed "
            "without it"
        )


def _session_plan(made: Tools, place: Account, session: str) -> Plan:
    """The session's plan, whose release and strategies are what the drill tested."""
    try:
        valid = is_run(session) and date.fromisoformat(session).isoformat() == session
    except ValueError:
        valid = False
    if not valid:
        raise Refused(f"--session {session!r} is no session date of the form YYYY-MM-DD")
    key = plan_key(place.deployment, session)
    try:
        plan = read_plan(made.store.get(key))
    except BlobMissing:
        raise Refused(
            f"{key} is not stored, so no session ran on {session} for the drill to test. "
            "Name the session the drill ran in"
        ) from None
    except StoreError as error:
        raise Unreachable(f"{key} could not be read: {error.answer}") from None
    except CodecError as error:
        raise Refused(f"{key} is no plan this checkout reads: {error}") from None
    if (plan.deployment, plan.run, plan.mode) != (place.deployment, session, place.mode):
        raise Refused(
            f"{key} holds the plan of {plan.deployment}'s run of {plan.run} in {plan.mode}, "
            "not this account's session, so nothing was written"
        )
    if not is_digest(plan.release):
        raise Refused(f"{key} names no digest as its release, so nothing was written")
    return plan


def _started_on(made: Tools, place: Account, session: str, release: str) -> None:
    """Refuse unless a start ran the plan's release, and every start from the first such on did.

    A start before the first on the plan's release stored no plan, since the
    plan takes the release of the start that stores it, and no worker runs
    before a plan is stored, so another release there tested nothing.
    """
    prefix = starts_prefix(place.deployment, session)
    try:
        keys = made.store.list(prefix, None)
    except StoreError as error:
        raise Unreachable(f"{prefix} could not be listed: {error.answer}") from None
    starts: list[tuple[str, SupervisorStart]] = []
    for key in keys:
        try:
            starts.append((key, read_start(made.store.get(key))))
        except StoreError as error:
            raise Unreachable(f"{key} could not be read: {error.answer}") from None
        except CodecError as error:
            raise Refused(f"{key} is no supervisor start this checkout reads: {error}") from None
    first = min((s.started_at for _, s in starts if s.release == release), default=None)
    if first is None:
        raise Refused(
            f"{prefix} holds no supervisor start on {release}, so nothing shows the session ran it"
        )
    for key, started in starts:
        if started.release != release and started.started_at >= first:
            raise Refused(
                f"{key} started the supervisor on {started.release}, not the plan's {release}, "
                "so the session ran a release the plan does not name. Record no drill from it"
            )
