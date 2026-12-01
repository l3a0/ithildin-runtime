"""The release test: whether a person's journaled `clear` has ended one firing of a halt.

docs/halts-and-drills.md's `## How a sort runs`, under "What releases a firing",
gives the rule. A firing is released when the journal holds a `clear` naming
its id and, where the account's hard caps blob sets `release_needs_blob`, that
`clear` names the SHA-256 of a blob at `accounts/<account>/releases/<sha256>.json`
whose body names the same account and the same id. Only the owner's role may
write that prefix, so on an account that sets the field nothing but the owner
ends a halt. A field that is absent or not a JSON boolean reads as set.

Every reader of a halt calls this one test, and every answer it cannot read
releases nothing.

1. A journal that could not be read gives no clears, so nothing is released.
2. Hard caps that could not be read release nothing, whatever the clear says.
3. A release blob that is missing, unreadable, not of the SHA-256 its key names,
   or whose body names another account or another firing releases nothing.

A firing's id takes one of two forms.

1. A halt stored as a blob is named `<component>-<cause>-<timestamp>-<count>`,
   which `firing_of` reads from the blob's key.
2. An entry the journal keeps as unmatched has no blob, and its id is its entry
   number, written in decimal.

The release blob's body is a JSON object holding at least `account` and
`firing`, both strings. Its other members are the owner's and are not read.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping

from .broker import error_name
from .keys import caps_key, release_key
from .limits import parse_release_needs_blob
from .names import is_sha256
from .storage import BlobMissing, sha256_of

__all__ = ["ReleaseTest", "find_in", "firing_of", "is_firing"]

# A blob halt's name: the component, the cause, the firing's UTC second and its count.
_HALT_NAME = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._]*-[A-Za-z0-9][A-Za-z0-9._]*-[0-9]{8}T[0-9]{6}Z-[1-9][0-9]*"
)
# An unmatched entry's number.
_ENTRY = re.compile(r"[1-9][0-9]*")
# A release blob is written by hand, so one far past any a person would write is not read.
_MAX_BYTES = 4_096


def is_firing(value: object) -> bool:
    """Whether `value` is a firing's id: a blob halt's name, or an unmatched entry's number."""
    if not isinstance(value, str) or ".." in value:
        return False
    return _HALT_NAME.fullmatch(value) is not None or _ENTRY.fullmatch(value) is not None


def firing_of(key: str, prefix: str) -> str | None:
    """The id of the halt stored at `key` under the folder `prefix`, or `None` where it names none.

    A blob whose name is no firing's id stands for ever, because no `clear` can
    name it.
    """
    name = key.removeprefix(prefix) if key.startswith(prefix) else None
    if name is None or not name.endswith(".json"):
        return None
    firing = name.removesuffix(".json")
    return firing if _HALT_NAME.fullmatch(firing) and ".." not in firing else None


class ReleaseTest:
    """The release test for one account, over one reading of its journal's clears.

    - `find` reads a key: its bytes, `None` where the store holds no blob there,
      or an exception where the store could not say. `find_in` makes one from a
      store's `get`.
    - `clears` maps each firing a `clear` names to the SHA-256 of each release
      blob its clears name, with `None` for a clear that names none. `None` in
      place of the mapping says the journal could not be read. One release that
      passes is enough, so a clear whose release did not pass can be followed
      by one that does.

    The caps are read once, at the first firing a `clear` names, and each
    release blob at its firing's test. A test is for one reading, so a reader
    makes a new one for each check.
    """

    def __init__(
        self,
        find: Callable[[str], bytes | None],
        account: str,
        clears: Mapping[str, tuple[str | None, ...]] | None,
    ) -> None:
        self._find = find
        self._account = account
        self._clears = clears
        self._needs: tuple[bool | None, str] | None = None

    def released(self, firing: str) -> bool:
        """Whether the firing `firing` is released."""
        return self._answer(firing)[0] is True

    def proves_held(self, firing: str) -> bool:
        """Whether a read proved the firing not released, which a raiser needs to reuse it.

        A journal, hard caps or release blob that could not be read proves
        nothing, so a raiser writes a new firing instead.
        """
        return self._answer(firing)[0] is False

    def why_held(self, firing: str) -> str | None:
        """`None` where the firing is released, and otherwise why it still holds.

        A reason names a key, a SHA-256 or an error's type, and never a blob's
        text or a store's answer.
        """
        return self._answer(firing)[1]

    def _answer(self, firing: str) -> tuple[bool | None, str | None]:
        """Released, proved held or not known, and why where it is not released."""
        if self._clears is None:
            return None, "the journal could not be read, so no clear of it is known"
        if firing not in self._clears:
            return False, "no clear names it"
        needs, why = self._needs_blob()
        if needs is None:
            return None, f"a clear names it, and the hard caps could not be read: {why}"
        if not needs:
            return True, None
        named = [sha for sha in dict.fromkeys(self._clears[firing]) if sha is not None]
        if not named:
            return False, "a clear names it and no release blob, which the hard caps need"
        answers = [self._release_says(firing, sha) for sha in named]
        if any(released is True for released, _ in answers):
            return True, None
        # A release that could not be read proves nothing, so it is the one said.
        released, why = next((a for a in answers if a[0] is None), answers[-1])
        return released, why

    def _needs_blob(self) -> tuple[bool | None, str]:
        if self._needs is None:
            key = caps_key(self._account)
            try:
                data = self._find(key)
            except Exception as error:
                self._needs = (None, f"{key} could not be read ({error_name(error)})")
            else:
                if data is None:
                    self._needs = (None, f"{key} is missing")
                else:
                    self._needs = (parse_release_needs_blob(data, self._account), "")
        return self._needs

    def _release_says(self, firing: str, sha: str) -> tuple[bool | None, str | None]:
        if not is_sha256(sha):
            return False, "its clear names no release blob's SHA-256"
        key = release_key(self._account, sha)
        try:
            data = self._find(key)
        except Exception as error:
            return None, f"its release blob {key} could not be read ({error_name(error)})"
        if data is None:
            return False, f"its release blob {key} is not stored"
        if not isinstance(data, bytes) or len(data) > _MAX_BYTES or sha256_of(data) != sha:
            return False, f"its release blob {key} does not hold the bytes of its SHA-256"
        try:
            body = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            return False, f"its release blob {key} is not JSON"
        if not isinstance(body, dict):
            return False, f"its release blob {key} is not a JSON object"
        if body.get("account") != self._account:
            return False, f"its release blob {key} does not name the account {self._account}"
        if body.get("firing") != firing:
            return False, f"its release blob {key} names another firing"
        return True, None


def find_in(get: Callable[[str], bytes]) -> Callable[[str], bytes | None]:
    """A `find` for `ReleaseTest` from a store's `get`, where a missing blob reads as `None`."""

    def find(key: str) -> bytes | None:
        try:
            return get(key)
        except BlobMissing:
            return None

    return find
