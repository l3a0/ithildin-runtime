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

from collections.abc import Callable

from .keys import kill_switch_key
from .records import StoredBlob
from .storage import BlobMissing

__all__ = ["SwitchUnreadable", "read_kill_switch"]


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
    tag is a hash of the body, so two pulls of the same bytes share one.
    """
    key = kill_switch_key(account)
    call = tries or (lambda read: read())
    try:
        return call(lambda: store.head(key))
    except BlobMissing:
        return None
    except Exception as error:
        raise SwitchUnreadable(error) from None
