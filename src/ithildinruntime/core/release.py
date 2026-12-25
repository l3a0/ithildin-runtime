"""The release test: whether a person's journaled `clear` has ended one firing of a halt.

docs/halts-and-drills.md's `## How a sort runs`, under "What releases a firing",
gives the rule. A firing is released when the journal holds a `clear` naming
its id and, where the account's hard caps blob sets `release_needs_blob`, that
`clear` names the SHA-256 of a blob at `accounts/<account>/releases/<sha256>.json`
whose body names the same account and the same id. A field that is absent or
not the JSON boolean `false` reads as set. Nothing but the owner ends a halt on
an account that sets it where the bucket refuses every other principal's write
to the caps blob and to `releases/`, as `infra/modules/bucket` does on test's,
shadow's and paper's buckets, and on live's once #11 builds it from that module.

Every reader of a halt calls this one test, and every answer it cannot read
releases nothing.

1. A journal that could not be read gives no clears, so nothing is released.
2. Hard caps that are missing, or that the store cannot return, release
   nothing, whatever the clear says. Caps that are stored and cannot be parsed
   read as set, so the owner's release blob is still needed.
3. A release blob that is missing, unreadable, not of the SHA-256 its key names,
   or whose body names another account or another firing releases nothing.

Whatever the test answers, a halt over a capture not yet stored or journaled as
lost stays held. No reader here reads a halt's body, so each reader's hold of
such a halt is #11's. `ithildin halt clear` refuses an early clear, of a firing
no list of open firings shows or of a halt over a capture not yet stored.

A firing's id takes one of three forms, which `is_firing` reads.

1. An account halt is named `<component>-<cause>-<timestamp>-<count>`.
2. A strategy halt's id is `<strategy>/<name>`, because one stop writes the same
   name in each strategy it holds, and a clear of one must not release another.
   `firing_of` reads either id from the blob's key.
3. An entry the journal keeps as unmatched or as a fill in dispute has no blob,
   and its id is its entry number, written in decimal.

The release blob's body is a JSON object holding at least `account` and
`firing`, both strings. Its other members are the owner's and are not read.

`unconfirmed` reads the owner's other blob under `releases/`, the confirmation
an `outside_fill` entry names. Its body is a JSON object holding at least
`account`, `entries`, `strategy` and `source`. The entry counts only while the
blob reads back and holds the entry's own values, on every account, so
`release_needs_blob` is not asked. Neither blob passes as the other, unless the
owner writes one that holds the members both checks need.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from .keys import caps_key, halt_firing_of, is_halt_firing, release_key
from .limits import parse_release_needs_blob
from .names import is_sha256
from .storage import BlobMissing, code_of, sha256_of

__all__ = ["Confirmation", "ReleaseTest", "find_in", "firing_of", "is_firing", "unconfirmed"]

# The number of an unmatched entry or of a fill in dispute.
_ENTRY = re.compile(r"[1-9][0-9]*")
# A release blob is written by hand, so one far past any a person would write is not read.
_MAX_BYTES = 4_096


def is_firing(value: object) -> bool:
    """Whether `value` is a firing's id: a stored halt's, or an entry's number."""
    if not isinstance(value, str):
        return False
    return is_halt_firing(value) or _ENTRY.fullmatch(value) is not None


def firing_of(key: str, account: str) -> str | None:
    """The id of the halt stored at `key` on `account`, or `None` where it names none.

    A blob whose name is no firing's id stands for ever, because no `clear` can
    name it.
    """
    return halt_firing_of(key, account)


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

    def standing(self, keys: Iterable[str], prefix: str) -> tuple[str, str | None] | None:
        """The first halt of a folder's listing this test does not release, or `None`.

        It gives the halt's name under `prefix`, with why its clear released
        nothing where a clear names it, and `None` in that place where none
        does. A blob whose name is no firing's id stands. Every reader of a
        halts folder asks this, so they cannot disagree on what stands.
        """
        for key in keys:
            name = str(key).removeprefix(prefix)
            firing = firing_of(str(key), self._account)
            if firing is None:
                return name, None
            released, why = self._answer(firing)
            if released is True:
                continue
            named = self._clears is not None and firing in self._clears
            return name, why if named else None
        return None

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

        A reason names a key, a SHA-256, or an error's type and the store's
        code, and never a blob's text or a store's answer.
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
                self._needs = (None, f"{key} could not be read ({code_of(error)})")
            else:
                if data is None:
                    self._needs = (None, f"{key} is missing")
                else:
                    self._needs = (parse_release_needs_blob(data, self._account), "")
        return self._needs

    def _release_says(self, firing: str, sha: str) -> tuple[bool | None, str | None]:
        if not is_sha256(sha):
            return False, "its clear names no release blob's SHA-256"
        said = f"its release blob {release_key(self._account, sha)}"
        body, proved, why = _owners(self._find, self._account, sha)
        if body is None:
            return (False if proved else None), f"{said} {why}"
        if body.get("firing") != firing:
            return False, f"{said} names another firing"
        return True, None


@dataclass(frozen=True)
class Confirmation:
    """What an `outside_fill` entry says the owner confirmed, which the owner's blob must hold.

    `record` is the blob's SHA-256, and the rest are the entry's own fields.
    """

    record: str
    entries: tuple[int, ...]
    strategy: str
    source: str


def unconfirmed(
    find: Callable[[str], bytes | None], account: str, said: Confirmation
) -> str | None:
    """`None` where the owner's blob confirms `said`, and otherwise why it does not.

    A blob the store could not read is said apart from one that is not stored,
    so the owner knows whether to wait or to look. The words name the blob's
    key and an error's type, with the store's code, which tells a denied grant
    from an outage. They hold no word of the blob's text or a store's answer.
    """
    what = f"the owner's confirmation {release_key(account, said.record)}"
    body, _, why = _owners(find, account, said.record)
    if body is None:
        return f"{what} {why}"
    entries = body.get("entries")
    # JSON's `true` and `1.0` both equal 1 in Python, and neither is an entry's number.
    if (
        not isinstance(entries, list)
        or any(type(one) is not int for one in entries)
        or tuple(entries) != said.entries
    ):
        return f"{what} names other entries"
    if body.get("strategy") != said.strategy:
        return f"{what} names another strategy"
    if body.get("source") != said.source:
        return f"{what} names another source"
    return None


def _owners(
    find: Callable[[str], bytes | None], account: str, sha: str
) -> tuple[dict[str, object] | None, bool, str]:
    """The JSON object the owner stored under `releases/` as `sha`, where it names `account`.

    Where it gives none, the second value says whether a read proved the blob
    says no such thing, which a store that could not answer does not, and the
    third says why, in words that follow the blob's key.
    """
    try:
        data = find(release_key(account, sha))
    except Exception as error:
        return None, False, f"could not be read ({code_of(error)})"
    if data is None:
        return None, True, "is not stored"
    if not isinstance(data, bytes) or len(data) > _MAX_BYTES or sha256_of(data) != sha:
        return None, True, "does not hold the bytes of its SHA-256"
    try:
        body = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None, True, "is not JSON"
    if not isinstance(body, dict):
        return None, True, "is not a JSON object"
    if body.get("account") != account:
        return None, True, f"does not name the account {account}"
    return body, True, ""


def find_in(get: Callable[[str], bytes]) -> Callable[[str], bytes | None]:
    """A `find` for `ReleaseTest` from a store's `get`, where a missing blob reads as `None`."""

    def find(key: str) -> bytes | None:
        try:
            return get(key)
        except BlobMissing:
            return None

    return find
