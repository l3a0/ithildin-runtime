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
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime

from .keys import kill_switch_key, utc_time_part
from .records import StoredBlob
from .storage import BlobMissing, sha256_of

__all__ = ["UNNAMED", "SwitchUnreadable", "is_switch_name", "pull_part", "read_kill_switch"]

# The form of a kill switch entry's name: lowercase letters, digits and hyphens, 1 to 64 of them,
# starting with a letter or a digit. It holds no newline, space or shell character, so a name read
# from the journal can be printed in a line or a command the tool gives a person as it stands, and
# it never starts with a hyphen, so `--name` never reads it as another option.
_SWITCH_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
# The name under which a pull from before named entries stands, as #533's body reads a blob
# written before them. No pull of #533's tool takes it.
UNNAMED = "unnamed"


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


def pull_part(tag: str, stored_at: datetime) -> str:
    """A pull's name as one part of a key: its stored time, then a short hash of its tag."""
    return f"{utc_time_part(stored_at)}-{sha256_of(tag.encode())[:16]}"
