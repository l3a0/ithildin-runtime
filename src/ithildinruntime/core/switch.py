"""The one read of an account's kill switch that says whether, and when, it was pulled.

docs/design.md's `### Rule 10: the kill switch is a blob` gives the rule: any
answer other than "no such blob", a timeout included, reads as pulled, with a
reason that says the switch could not be read. Execution's kill switch pass and
the supervisor's page for a cancel past its deadline both read it here.
`execution.controls.Controls` reads every control of an order, the switch among
them, by the same rule with a `get`, since it stops an order rather than names a
pull. The two differ on one answer, which fails safe. S3's adapter reads every
404 on a `head`, a missing bucket's included, as no blob, where a `get` reads a
missing bucket as unreadable. So with the bucket gone the order path stops every
order and pages an outage, while this read finds no pull, and none can stand in
a bucket that does not exist.

The blob's body holds the switch's named entries, one per cause, which the
`ithildin` tool reads, and which execution's pull on an outside order reads to
learn whether its own pull already stands. No reader parses it to decide
whether trading stops, since the blob stops trading by standing. `read_body`
gives the one rule that reads a body, in three cases:

1. A body that decodes as `SwitchBody`, with at least one entry, every name in
   the form `is_switch_name` takes, every pull's random value 1 to 64 lower
   case hex digits, and within the caps, reads as its entries.
2. A JSON object holding `entries` or `format` that is not case 1 reads as
   unreadable, so the switch stays pulled and no clear by name deletes it,
   which #554 carries.
3. Any other body reads as one entry named `unnamed`: the body today's tool
   wrote before named entries, `{"account","nonce","reason"}`, and one a person
   wrote by hand, as the runbook's pull by hand writes. It keeps the
   first 1,000 characters of the body's `reason`, and the body's `nonce` where
   that is 1 to 64 lower-case hex digits, or otherwise the first 32 hex digits
   of the body's SHA-256, so two bodies with no such `nonce` and different
   bytes differ.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime

from .codec import CodecError, decode, encode
from .keys import kill_switch_key, utc_time_part
from .records import StoredBlob, _Record
from .storage import BlobMissing, sha256_of

__all__ = [
    "SWITCH_ENTRIES",
    "SWITCH_FORMAT",
    "SWITCH_PULLS",
    "UNNAMED",
    "BodyUnreadable",
    "SwitchBody",
    "SwitchEntry",
    "SwitchPull",
    "SwitchUnreadable",
    "body_bytes",
    "is_nonce",
    "is_switch_name",
    "pull_name",
    "pull_part",
    "pull_step",
    "NO_CLEAR",
    "clear_step",
    "read_body",
    "read_kill_switch",
]

# The form of a kill switch entry's name: lowercase letters, digits and hyphens, 1 to 64 of them,
# starting with a letter or a digit. It holds no newline, space or shell character, so a name read
# from the journal can be printed in a line or a command the tool gives a person as it stands, and
# it never starts with a hyphen, so `--name` never reads it as another option.
_SWITCH_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
# The name under which a pull from before named entries stands, as #533's body reads a blob
# written before them. No pull of #533's tool takes it.
UNNAMED = "unnamed"
# The form of the switch's body this release writes.
SWITCH_FORMAT = 1
# The most entries a body holds, and the most pulls one entry holds, so a body the tool reads
# before every rewrite stays small. A pull past either writes nothing.
SWITCH_ENTRIES = 32
SWITCH_PULLS = 8
# A pull's random value: lower case hex, 1 to 64 digits, as the journal's named kinds take it.
_NONCE = re.compile(r"[0-9a-f]{1,64}")
# The most characters of an old body's reason a body of entries keeps, as a journal entry keeps.
_REASON_KEPT = 1_000
# How many hex digits of its bytes' SHA-256 an old body with no lower case hex value takes.
_HELD = 32


@dataclass(frozen=True)
class SwitchPull(_Record):
    """One pull under an entry: its reason, the tool's UTC time and its random value.

    `at` is the clock of the laptop that ran the tool, never the store's, and
    `None` for the pull a body from before named entries stands for. `nonce` is
    lower case hex. A body from before named entries that holds no lower case
    hex value of its own, such as one written by hand, takes the first 32 hex
    digits of its bytes' SHA-256, so two such bodies with different bytes are
    told apart.
    """

    reason: str
    at: datetime | None
    nonce: str


@dataclass(frozen=True)
class SwitchEntry(_Record):
    """One cause's entry: its pulls, oldest first, each still standing."""

    pulls: tuple[SwitchPull, ...]


@dataclass(frozen=True)
class SwitchBody(_Record):
    """The kill switch's body, case 1 of the module's rule: every entry by its name."""

    format: int
    account: str
    entries: Mapping[str, SwitchEntry]


class BodyUnreadable(Exception):
    """A body of case 2: it holds `entries` or `format`, but no entries this release reads."""


def is_nonce(value: object) -> bool:
    """Whether `value` is a pull's random value: 1 to 64 lower case hex digits."""
    return isinstance(value, str) and _NONCE.fullmatch(value) is not None


class SwitchUnreadable(Exception):
    """The switch's key gave an answer other than "no such blob", so it reads as pulled.

    `error` is what the store raised, for the caller to name by its code.
    """

    def __init__(self, error: BaseException) -> None:
        super().__init__(f"kill switch unreadable: {type(error).__name__}")
        self.error = error


def read_kill_switch(
    store, account: str, tries: Callable[[Callable[[], StoredBlob]], StoredBlob] | None = None
) -> StoredBlob | None:
    """The switch's blob as the store holds it, `None` where no blob stands, or `SwitchUnreadable`.

    A pull is named by the blob's tag and its stored time together, because a
    tag can repeat: S3's is the MD5 of a body stored in one part, so two pulls
    of the same bytes share one, and the stored time tells them apart. Two
    such pulls within one second, the stored time's grain, read as one pull.
    """
    key = kill_switch_key(account)
    call = tries or (lambda read: read())
    try:
        return call(lambda: store.head(key))
    except BlobMissing:
        return None
    except Exception as error:
        raise SwitchUnreadable(error) from None


def is_switch_name(value: object) -> bool:
    """Whether `value` is a kill switch entry's name: 1 to 64 lowercase letters, digits or `-`.

    The first is a letter or a digit.
    """
    return isinstance(value, str) and _SWITCH_NAME.fullmatch(value) is not None


def pull_name(seq: int) -> str:
    """The switch's entry that a pull for the unmatched order or fill at entry `seq` takes."""
    return f"outside-{seq}"


def pull_step(account: str, name: str) -> str:
    """The command that pulls `account`'s kill switch under the entry `name`, for a reason or step.

    Each cause that tells a person to pull names its own entry, so a clear of
    that cause ends its pull and no other.
    """
    return f"`ithildin switch pull --account {account} --name {name}`"


# What a refusal that no clear by name gets out of tells the person.
NO_CLEAR = (
    "Tell the owner, who reads why. No command clears the switch from here yet, which #554 carries"
)


def clear_step(account: str, name: str) -> str:
    """The command that clears the entry `name` once its cause has ended, with paper's gate."""
    return (
        f"`ithildin switch clear --account {account} --name {name} --reason <why>`, which on "
        "paper waits until the owner has read a passing record of the `named-pulls` drill"
    )


def pull_part(tag: str, stored_at: datetime) -> str:
    """A pull's name as one part of a key: its stored time, then a short hash of its tag."""
    return f"{utc_time_part(stored_at)}-{sha256_of(tag.encode())[:16]}"


def read_body(data: bytes, account: str) -> Mapping[str, SwitchEntry]:
    """The entries a body holds, by the module's three cases, or `BodyUnreadable`."""
    try:
        plain = json.loads(data)
    except (UnicodeDecodeError, ValueError, RecursionError):
        plain = None
    if not (isinstance(plain, dict) and ("entries" in plain or "format" in plain)):
        reason = plain.get("reason") if isinstance(plain, dict) else None
        nonce = plain.get("nonce") if isinstance(plain, dict) else None
        kept = reason[:_REASON_KEPT] if isinstance(reason, str) else ""
        # A body with no lower case hex value of its own, such as one written by hand, takes one
        # from its bytes, so a clear can tell a second such body from the one it first read.
        old = SwitchPull(kept, None, nonce if is_nonce(nonce) else sha256_of(data)[:_HELD])
        return {UNNAMED: SwitchEntry((old,))}
    try:
        body = decode(data, SwitchBody)
    except CodecError as error:
        raise BodyUnreadable(f"it does not decode as a body of entries: {error}") from None
    if body.format != SWITCH_FORMAT:
        raise BodyUnreadable(f"its format is {body.format}, not {SWITCH_FORMAT}")
    if body.account != account:
        raise BodyUnreadable(f"it names the account {body.account!r}")
    if not body.entries:
        raise BodyUnreadable("it holds no entry")
    if len(body.entries) > SWITCH_ENTRIES:
        raise BodyUnreadable(f"it holds more than {SWITCH_ENTRIES} entries")
    for name, entry in body.entries.items():
        if not is_switch_name(name):
            raise BodyUnreadable(
                "it holds a name that is not 1 to 64 lowercase letters, digits and hyphens"
            )
        if not entry.pulls or len(entry.pulls) > SWITCH_PULLS:
            raise BodyUnreadable(f"an entry holds no pull, or more than {SWITCH_PULLS}")
        if not all(is_nonce(p.nonce) for p in entry.pulls):
            raise BodyUnreadable("a pull's random value is not lower case hex")
    return body.entries


def body_bytes(account: str, entries: Mapping[str, SwitchEntry]) -> bytes:
    """A body of case 1 holding `entries`, in the codec's canonical bytes."""
    return encode(SwitchBody(SWITCH_FORMAT, account, dict(sorted(entries.items()))))
