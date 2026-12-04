"""Whether an account holds anything that stops a release reaching it, as paper's promotion reads.

`scripts/promote_paper.py`'s step "paper is clear" calls `hold`, and refuses the
promotion on what it returns. This module sits in the tool's package because it
reads the account's journal, which the import rule lets the tool read and the
runtime's own package not. `ithildin status` reads the same controls in this
package, through `core.open_firings` and `journal.read_stop`.

An account is clear when it holds none of these, read in this order.

1. An open halt, which `core.open_firings` reads as `ithildin status` does.
2. A loss stop that fired.
3. A kill switch set.
4. An override stored. No code applies an override yet, so any override stored
   counts as not yet applied.
5. A lease held past its expiry, which only a lost VM leaves.

A strategy's off switch does not count, because switching one strategy off says
nothing against a release. A read that fails is a hold too, rather than reading
as nothing stored, and says so in `unread`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from ithildinruntime.core import (
    Account,
    BlobMissing,
    BlobStore,
    CodecError,
    Halt,
    Lease,
    StopState,
    StoreError,
    SwitchUnreadable,
    account_lease_key,
    decode,
    loss_stop_key,
    open_firings,
    overrides_prefix,
    read_kill_switch,
)
from ithildinruntime.journal import Journal, read_stop

__all__ = ["Hold", "hold"]


@dataclass(frozen=True)
class Hold:
    """What stops a release reaching the account, in words that name no account's figures.

    `unread` is true where a read failed, so nothing is known to stop it, and false
    where a control is set.
    """

    unread: bool
    why: str


class _Unread(Exception):
    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why = why


def _answer(error: BaseException | None) -> str:
    return error.answer if isinstance(error, StoreError) else type(error).__name__


def _listed(store: BlobStore, prefix: str, what: str) -> list[str]:
    try:
        return list(store.list(prefix, None))
    except StoreError as error:
        raise _Unread(f"{what} could not be listed: {error.answer}") from None


def hold(store: BlobStore, account: Account, now: datetime, who: str) -> Hold | None:
    """The first thing that stops a release reaching the account, or None where it is clear.

    `who` names the account in the hold's words, such as `paper`.
    """
    try:
        return _hold(store, account.name, now, who)
    except _Unread as unread:
        return Hold(unread=True, why=unread.why)


def _hold(store: BlobStore, name: str, now: datetime, who: str) -> Hold | None:
    try:
        view = Journal(store, name).view()
    except Halt:
        raise _Unread(f"{who}'s journal is not one this checkout reads") from None
    except StoreError as error:
        raise _Unread(f"{who}'s journal could not be read: {error.answer}") from None
    failed: list[StoreError] = []

    def find(key: str) -> bytes | None:
        try:
            return store.get(key)
        except BlobMissing:
            return None
        except StoreError as error:
            failed.append(error)
            raise

    def keys(prefix: str) -> list[str]:
        return _listed(store, prefix, f"{who}'s halts")

    firings = open_firings(
        keys, find, name, view.clears, {u.seq: view.clears_after(u.seq) for u in view.unmatched}
    )
    if failed:
        raise _Unread(f"a blob the release test reads could not be read: {failed[0].answer}")
    if firings:
        return Hold(unread=False, why=f"{who} holds {len(firings)} open halts")
    state, error = read_stop(view.stop, lambda: store.get(loss_stop_key(name)))
    if state is StopState.UNREADABLE:
        raise _Unread(f"{who}'s loss stop could not be read: {_answer(error)}")
    if state is StopState.FIRED:
        return Hold(unread=False, why=f"{who}'s loss stop has fired")
    try:
        pulled = read_kill_switch(store, name)
    except SwitchUnreadable as unread:
        raise _Unread(f"{who}'s kill switch could not be read: {_answer(unread.error)}") from None
    if pulled is not None:
        return Hold(unread=False, why=f"{who}'s kill switch is set")
    if _listed(store, overrides_prefix(name), f"{who}'s overrides"):
        return Hold(unread=False, why=f"{who} holds an override not yet applied")
    try:
        data = store.get(account_lease_key(name))
    except BlobMissing:
        return None
    except StoreError as error:
        raise _Unread(f"{who}'s lease could not be read: {error.answer}") from None
    try:
        lease = decode(data, Lease)
    except CodecError:
        raise _Unread(f"{who}'s lease is not one this checkout reads") from None
    if lease.handler is not None and lease.expires is not None and lease.expires <= now:
        return Hold(unread=False, why=f"{who}'s lease is held past its expiry, by a lost VM")
    return None
