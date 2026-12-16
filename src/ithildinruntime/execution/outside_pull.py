"""The kill switch pull that an order or fill the platform did not send owes.

A stolen broker key can trade the account, and the journal keeps any order or
fill without the platform's stamp as unmatched, which holds the account. That
hold stops new orders, and leaves an outside order resting at the broker. So
each unmatched order or fill also pulls the account's kill switch, whose pass
cancels what rests before the auction. docs/design.md's `### Orders the
platform did not send` and #659 give the rules, in five parts.

1. **One pull for each unmatched entry**, under the name `outside-<n>`, where
   `n` is the entry's number, which is already its firing's id. The pull is
   owed while the journal holds neither a `switch_pull_named` nor a
   `switch_clear_named` of that name. So a crash between the entry and the pull
   leaves it owed, and a pull a person cleared is not pulled again. The journal
   is read once more just before each create, since a person's clear journals
   before it deletes the blob. A read that fails there shows no clear, so the
   create goes ahead, because a stop a person cleared can be cleared again
   while an order left resting cannot be called back.
2. **Whatever journals the entry pulls at once**: recover, the send stage's
   read, the sync thread, the read after the close and a lookup, each through
   `pull_owed`. Recover and the read after the close also pull whatever is owed
   when they start, before anything halts them, and add the words of a pull
   that did not land to their halt. Each pass of the sync thread that reads
   the broker, even one that finds nothing new or halts on what it read, also
   makes a pull still owed, and its halt may carry the words. The kill
   switch's own worker, which runs where execution came up halted or its
   strategy files do not load, makes each pull still owed before any lookups,
   and pages any halt or fault of that pull under its own cause, other than
   a store that stopped answering, which has paged already.
   Where an entry's own write met an outage, its answer may
   be lost with the entry landed, so `lost` pages the pull by hand under the
   pull's own name.
3. **Execution creates the switch, and never rewrites it.** Its role may create
   `switch.json` and nothing more, and the bucket forces every runtime write to
   carry `If-None-Match`. Where a switch already stands, the account is already
   stopped and its pass is cancelling, so the pull stays owed, and the first
   read after the switch is cleared creates it. So execution never drops
   another cause's entry.
4. **The blob first, the entry after**, as the `ithildin` tool pulls. Where the
   switch's body already holds an entry of the pull's name, the pull counts as
   made, and execution journals the `switch_pull_named` it lacks rather than
   pulling again. It journals the pull that execution made, by its reason, and
   never a person's pull of the same name, whose own run journals it. The
   entry names the role's ARN, which STS gives.
5. **A create the store refuses, or that gets no answer, pages** once in a
   process once the page is sent, so a page that could not be sent is tried
   again at the next read. It names the owner's pull by hand, which a reader's
   halt may carry too, and it leaves the pull owed, while the entry's own hold
   still stops new orders. No breaker refuses the create, since it is no new
   work.

What a person reads names the entry's number and the pull's name, and never
the broker's text.
"""

from __future__ import annotations

import secrets
import threading
from collections.abc import Callable

from ithildinruntime.core import (
    Alarm,
    BlobMissing,
    BlobStore,
    BodyUnreadable,
    Clock,
    Halt,
    KeyExists,
    Kind,
    StoredBlob,
    StoreError,
    SwitchEntry,
    SwitchPull,
    body_bytes,
    code_of,
    kill_switch_key,
    pull_step,
    read_body,
    sha256_of,
)
from ithildinruntime.journal import (
    NumberTaken,
    Record,
    SwitchClearNamedEntry,
    SwitchPullNamedEntry,
    View,
    kind_of,
)

from .alarms import OUTSIDE_LOST, OUTSIDE_PULL

__all__ = ["OUTSIDE", "OutsidePulls", "owed", "pull_name"]

# The first word of each pull's name, which its entry's number follows.
OUTSIDE = "outside"
# The kinds of unmatched entry that owe a pull: an order or a fill, never a cash record.
_KINDS = ("order", "fill")
# How many views one entry is tried on, since another writer can take each number.
_VIEWS = 4


def pull_name(seq: int) -> str:
    """The name the pull of the unmatched entry `seq` stands under."""
    return f"{OUTSIDE}-{seq}"


def owed(view: View) -> list[tuple[int, str]]:
    """Each unmatched order or fill whose pull the journal names neither pulled nor cleared."""
    named = {
        record.name
        for record in view.persons.values()
        if isinstance(record, SwitchPullNamedEntry | SwitchClearNamedEntry)
    }
    return [
        (one.seq, pull_name(one.seq))
        for one in view.unmatched
        if one.kind in _KINDS and pull_name(one.seq) not in named
    ]


class OutsidePulls:
    """One process's pulls of the account's kill switch, one owed by each unmatched entry.

    `caller` gives the ARN STS names the process's login by, which each
    `switch_pull_named` names. `alarm` sends one alarm and says what a halt adds where it went
    nowhere.
    """

    def __init__(
        self,
        store: BlobStore,
        account: str,
        clock: Clock,
        caller: Callable[[], str],
        alarm: Callable[[Alarm], str],
    ) -> None:
        self._store = store
        self._account = account
        self._clock = clock
        self._caller = caller
        self._alarm = alarm
        self._arn: str | None = None
        # Each alarm this process sent, so a pull that keeps failing pages once.
        self._said: set[tuple[str, str]] = set()
        self._lock = threading.Lock()

    def pull_owed(
        self,
        view: View,
        view_of: Callable[[], View],
        append: Callable[[View, Record], View],
    ) -> tuple[bool, str, StoreError | None]:
        """Pull the switch for each entry `view` owes a pull, as the module says.

        `view_of` reads the journal again, and `append` adds one entry on a
        view or raises `NumberTaken`. It says whether it journaled anything,
        so the caller views the journal again, and the words a halt adds for
        each pull that did not land or may not be journaled. A journal that
        fails once a switch stands leaves that pull for the next read to
        journal, and every other owed pull is still tried, though each finds
        that switch standing and stays owed. So it also gives the first such
        failure, for the caller to raise once every pull was tried.
        """
        journaled, said, failed = False, "", None
        for seq, name in owed(view):
            try:
                done, words = self._pulled(seq, name, view_of, append)
            except StoreError as error:
                failed = failed or error
                done = False
                words = (
                    f". The kill switch stands under {name}, but its pull may not be journaled "
                    f"({code_of(error)}), so the next read journals it. It needs no pull by hand"
                )
            journaled = journaled or done
            said += words
        return journaled, said, failed

    def lost(self, record: Record, view: View) -> str:
        """Page what an outage on an unmatched order or fill's own write leaves, else `""`.

        The write may have landed with its answer lost, at the one number after
        `view`, and then it owes a pull no view of this pass holds. So the words
        give the pull by hand, and page as a kind of their own, under the pull's
        name, so neither the store's outage page nor a later page that the pull
        did not land holds them back. The name turns on the number alone, so the
        words ask only that entry be an unmatched order or fill, whichever writer
        took the number.
        """
        kind = kind_of(record)
        if kind not in {f"unmatched_{one}" for one in _KINDS}:
            return ""
        seq = view.through.seq + 1
        name = pull_name(seq)
        words = (
            f"The {kind} may have landed as entry {seq} with its answer lost, and then it owes a "
            f"pull of the kill switch under {name}. Where entry {seq} is an unmatched order or "
            f"fill and `ithildin status` prints no `kill switch entry {name}` line, pull it by "
            f"hand: "
            f"{pull_step(self._account, name)}"
        )
        return self._said_once(name, words, OUTSIDE_LOST)

    def _pulled(
        self,
        seq: int,
        name: str,
        view_of: Callable[[], View],
        append: Callable[[View, Record], View],
    ) -> tuple[bool, str]:
        key = kill_switch_key(self._account)
        reason = (
            f"execution: entry {seq} keeps an order or fill the platform did not send, so the "
            "account is stopped and what rests at the broker is cancelled"
        )
        pull = SwitchPull(reason, self._clock.now(), secrets.token_hex(16))
        body = body_bytes(self._account, {name: SwitchEntry((pull,))})
        try:
            stored = self._store.head(key)
        except BlobMissing:
            stored = None
        except StoreError as error:
            return False, self._failed(
                seq, name, f"the switch could not be read ({code_of(error)})"
            )
        if stored is None:
            # A person's clear journals before it deletes the blob, so a pull this read of the
            # journal still owes was not cleared by the time the head found no switch.
            try:
                still = name in {n for _, n in owed(view_of())}
            except (StoreError, Halt):
                # A journal that cannot be read shows no clear, so the pull is made, as the
                # module says.
                still = True
            if not still:
                return False, ""
            try:
                tag = self._store.create(key, body, sha256_of(body))
            except KeyExists:
                tag = None
            except StoreError as error:
                return False, self._failed(
                    seq,
                    name,
                    f"the switch could not be created ({code_of(error)}), so whether it landed is "
                    "unknown until the next read",
                )
            if tag is not None:
                try:
                    stored = self._store.head(key)
                except StoreError:
                    # It stands, and the next read journals it from its body.
                    return False, ""
                if stored.etag == tag:
                    return self._journal(name, stored, pull.nonce, True, reason, view_of, append)
        found = self._standing(key, name)
        if found is None:
            return False, ""
        stored, entry = found
        if entry is None:
            # Another cause's switch stands, so the account is stopped already, and the pull
            # stays owed until it is cleared.
            return False, ""
        own = [one for one in entry.pulls if one.reason == reason]
        if not own:
            # Only another pull of this name stands, such as a person's by hand, whose own run
            # journals it, and the switch already stops the account.
            return False, ""
        return self._journal(name, stored, own[-1].nonce, False, reason, view_of, append)

    def _standing(self, key: str, name: str) -> tuple[StoredBlob, SwitchEntry | None] | None:
        """The switch as it stands and its entry of the pull's name, or `None` where unread."""
        try:
            stored = self._store.head(key)
            data = self._store.get(key)
        except StoreError:
            return None
        if sha256_of(data) != stored.ref.sha256:
            return None
        try:
            entries = read_body(data, self._account)
        except BodyUnreadable:
            return stored, None
        return stored, entries.get(name)

    def _journal(
        self,
        name: str,
        stored: StoredBlob,
        nonce: str,
        created: bool,
        reason: str,
        view_of: Callable[[], View],
        append: Callable[[View, Record], View],
    ) -> tuple[bool, str]:
        """Journal the `switch_pull_named` of a pull that stands, unless the journal names it."""
        by = self._by()
        if by is None:
            words = (
                f"the kill switch stands under {name}, but STS named no login to journal its pull "
                "by, so the next read journals it. It needs no pull by hand"
            )
            return False, self._said_once(name, words)
        record = SwitchPullNamedEntry(
            stored.etag, stored.stored_at, name, nonce, created, reason, by
        )
        view = view_of()
        for _ in range(_VIEWS):
            if name not in {n for _, n in owed(view)}:
                return False, ""
            try:
                append(view, record)
            except NumberTaken:
                view = view_of()
                continue
            return True, ""
        return False, ""

    def _by(self) -> str | None:
        """The process's ARN, asked of STS once and kept."""
        with self._lock:
            if self._arn is None:
                try:
                    self._arn = self._caller()
                except Exception:
                    return None
            return self._arn

    def _failed(self, seq: int, name: str, why: str) -> str:
        """Page once that a pull did not land, and give what the halt adds."""
        step = pull_step(self._account, name)
        words = (
            f"entry {seq} keeps an order or fill the platform did not send, and {why}, so the "
            f"pull under {name} stays owed. Pull it by hand, which does no harm where it stands: "
            f"{step}"
        )
        return self._said_once(name, words)

    def _said_once(self, name: str, words: str, kind: Kind = OUTSIDE_PULL) -> str:
        """Page `words` once a process, and give what the halt adds.

        A page counts as said only once it was sent, so the next read that
        meets the same pull pages again, since a halt the pull's words join may
        be one no page reaches, such as data's halt that recover passes on.
        """
        with self._lock:
            if (name, words) in self._said:
                return f". {words}"
            self._said.add((name, words))
        unsent = self._alarm(kind(words, scope=name))
        if unsent:
            with self._lock:
                self._said.discard((name, words))
        return f". {words}{unsent}"
