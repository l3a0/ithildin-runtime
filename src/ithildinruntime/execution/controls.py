"""The blobs of an account, a strategy and a run that stop an order.

docs/design.md's `### Rule 9, fourth item: what is checked right before a broker
call` lists them. Each is read with one `get`, and a folder with one `list`.
Only a key that holds no blob, and an empty list, read as nothing standing. Any
other answer stops the order, and its reason names the error's code and never
the store's text.

A halts folder stands while it holds one firing the release test in
`core.release` does not release. The test reads the journal's clears only once
the folder lists a blob, so a folder that holds none costs one list as before.
A journal whose clears cannot be read makes the folder unreadable, which halts
the decision, and any other answer the test cannot read releases nothing, so the
halt stands.

A hold this process wrote and S3 has not stored stands in the account's halts
folder as if listed, since `core.Storage.hold_create` holds it until S3 takes
it, and nothing else would stop the next decision in this process.

The last control is no blob of the strategy's own. `matched.py` beside this
module gives the age of the record the outcome match and the retiring check
share, and past its bound every strategy reads as off.

A control that halts the decision is read before the strategy's, so a strategy
that is off never hides the run's halt. The plan's lease is read here too once
#11 builds it. The account's lease is not read here: the order path renews it
right after these, which proves its tag.

One order goes out past a loss stop that fired: a leg of the close after a
broker's own trade, which the gate let through. For it a blob that holds a
firing of the account stops nothing, and one that cannot be read, or whose bytes
hold no such firing, stops it as it stops any order.

That leg also goes out while its strategy's off switch stands, since the trade
switched the strategy off. It goes only while `off.json` is the version the
confirmed trade names, so a later switch-off ends the close. The strategy's
halts are read for it too, though for any other order the off switch ends the
read before them. A halt the retiring check raised at its limit is passed over
there, since the leg only reduces what a retired strategy holds, and every other
halt of the strategy holds it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta
from typing import NamedTuple

from ithildinruntime.core import (
    SEND_STAGE,
    BlobMissing,
    BlobStore,
    ReleaseTest,
    StoreError,
    account_halts_prefix,
    firing_of,
    is_retired_firing,
    kill_switch_key,
    loss_stop_key,
    off_switch_key,
    result_key,
    run_halt_key,
    strategy_halts_prefix,
)
from ithildinruntime.journal import NoFiringHeld, read_firing

from .matched import MatchAge
from .patience import Tries, code_of

__all__ = ["Clears", "Controls", "OffVersion", "Stopping", "Where"]

# The journal's clears, read only when a halts folder lists a blob. It raises where the
# journal cannot be read, and the folder then reads as unreadable, which halts the decision.
type Clears = Callable[[], Mapping[str, tuple[str | None, ...]]]


class Where(NamedTuple):
    """What an order's controls are filed under, as its `decision` entry names it."""

    strategy: str
    deployment: str
    run: str
    decision_at: datetime


class Stopping(NamedTuple):
    """A control that stops an order, and whether it halts the decision too.

    `down` says the store did not answer by the deadline, so the stop is an
    outage the order path pages once. `declined` says an off switch other than
    the one a close names ended that close, or that none stands.
    """

    reason: str
    halts: bool
    down: bool = False
    declined: bool = False


class OffVersion(NamedTuple):
    """One version of a strategy's `off.json`, as its `strategy_off` entry names it."""

    etag: str
    stored_at: datetime


class _Read(NamedTuple):
    """One control: `found` where it stands, and `error` where it could not be read."""

    found: str | None
    error: str | None
    down: bool = False


class Controls:
    """The controls of one account, read afresh at each call.

    `held` gives the key of each hold this process holds that S3 has not
    stored, which the account's halts folder reads as listed. `matched` reads
    the age of the newest match record, or is `None` where no supervisor keeps
    one, as in a backtest and a replay.
    """

    def __init__(
        self,
        store: BlobStore,
        account: str,
        held: Callable[[], Iterable[str]] = tuple,
        matched: MatchAge | None = None,
    ) -> None:
        self._store = store
        self._account = account
        self._held = held
        self._matched = matched
        self._stop_key = loss_stop_key(account)

    def stopping(
        self,
        where: Where,
        tries: Tries,
        *,
        with_stop: bool,
        clears: Clears,
        closing: OffVersion | None = None,
    ) -> Stopping | None:
        """The first control that stops an order, or `None` where every one read as absent.

        `with_stop` reads the loss stop too. The check ahead of the gate leaves
        it out, because the gate is handed the stop's state and names it.
        `clears` gives the journal's clears for the release test. `closing` is
        given for a leg of a close, which the gate lets past a fired stop, so a
        stop that reads as fired is passed over. It is the version of the
        strategy's off switch the close goes out under, as `strategy` reads it.
        """
        account, (strategy, deployment, run, at) = self._account, where
        halting: list[tuple[str, str, bool]] = [
            ("kill switch", kill_switch_key(account), False),
            ("account halt", account_halts_prefix(account), True),
            ("run halt", run_halt_key(deployment, run), False),
            ("this decision's send result", result_key(deployment, run, at, SEND_STAGE), False),
        ]
        for name, key, folder in halting:
            read = self._read(key, folder, tries, clears, held=name == "account halt")
            if read.error is not None:
                return Stopping(f"{name} unreadable: {read.error}", True, read.down)
            if read.found is not None:
                return Stopping(f"{name} stands{read.found}", True)
        if with_stop:
            read = self._stop(tries)
            if read.error is not None:
                return Stopping(f"loss stop unreadable: {read.error}", True, read.down)
            if read.found is not None and closing is None:
                return Stopping("loss stop stands", True)
        return self.strategy(strategy, tries, clears, closing)

    def strategy(
        self,
        strategy: str,
        tries: Tries,
        clears: Clears,
        closing: OffVersion | None = None,
        margin: timedelta = timedelta(0),
    ) -> Stopping | None:
        """The strategy's own control that stops its orders, or `None` where none stands.

        Its off switch, its halts and a stale match record stop the strategy and
        not the decision. One that cannot be read halts the decision. Given
        `closing`, the off switch stops the order only where it is not that
        version, an absent one included. The halts and the match record are read
        after it all the same, and a halt the retiring check raised at its limit is
        passed over, since a close only reduces what the strategy holds. `margin`
        is how much longer the match record has to stay fresh.
        """
        account = self._account
        for name, key, folder in (
            ("strategy off switch", off_switch_key(account, strategy), False),
            ("strategy halt", strategy_halts_prefix(account, strategy), True),
        ):
            if closing is not None and not folder:
                read = self._version(key, tries, closing)
                if read.found is not None:
                    return Stopping(f"the close is over: {read.found}", False, declined=True)
            else:
                read = self._read(key, folder, tries, clears, closing=closing is not None)
            if read.error is not None:
                return Stopping(f"{name} unreadable: {read.error}", True, read.down)
            if read.found is not None:
                return Stopping(f"strategy off: {name} stands{read.found}", False)
        if self._matched is None:
            return None
        try:
            stale = self._matched.stale(tries, margin)
        except Exception as error:
            down = isinstance(error, StoreError)
            return Stopping(f"match record unreadable: {code_of(error)}", True, down)
        return None if stale is None else Stopping(f"strategy off: {stale}", False)

    def _version(self, key: str, tries: Tries, closing: OffVersion) -> _Read:
        """Why the off switch at `key` ends a close under `closing`, or nothing found."""
        try:
            stands = tries(lambda: self._store.head(key))
            same = (stands.etag, stands.stored_at) == closing
        except BlobMissing:
            return _Read("the strategy's off switch no longer stands", None)
        except StoreError as error:
            return _Read(None, code_of(error), True)
        except Exception as error:
            return _Read(None, code_of(error))
        return _Read(None if same else "the strategy was switched off again since", None)

    def _stop(self, tries: Tries) -> _Read:
        """The loss stop's blob, found only where its bytes hold a firing of this account."""
        try:
            read_firing(lambda: tries(lambda: self._store.get(self._stop_key)), self._account)
        except BlobMissing:
            return _Read(None, None)
        except NoFiringHeld as none:
            return _Read(None, str(none))
        except StoreError as error:
            return _Read(None, code_of(error), True)
        except Exception as error:
            return _Read(None, code_of(error))
        return _Read("", None)

    def _read(
        self,
        key: str,
        folder: bool,
        tries: Tries,
        clears: Clears,
        held: bool = False,
        closing: bool = False,
    ) -> _Read:
        try:
            if not folder:
                tries(lambda: self._store.get(key))
                return _Read("", None)
            keys = tries(lambda: self._store.list(key, None))
            if not isinstance(keys, list | tuple):
                return _Read(None, type(keys).__name__)
            if held:
                keys = [*keys, *(k for k in self._held() if k not in keys)]
            if closing:
                keys = [k for k in keys if not self._retired(k)]
            if not keys:
                return _Read(None, None)
            return self._unreleased(key, keys, tries, clears)
        except BlobMissing as missing:
            # A folder that lists answers with an empty list, never with a missing blob.
            return _Read(None, code_of(missing) if folder else None)
        except StoreError as error:
            # Refused or unanswered until the deadline, which the order path pages as an outage.
            return _Read(None, code_of(error), True)
        except Exception as error:
            return _Read(None, code_of(error))

    def _retired(self, key: str) -> bool:
        """Whether a key of a strategy's halts folder is a halt the retiring check raised at its
        limit, which holds no leg of a close."""
        firing = firing_of(str(key), self._account)
        return firing is not None and is_retired_firing(firing)

    def _unreleased(self, prefix: str, keys: list | tuple, tries: Tries, clears: Clears) -> _Read:
        """The first halt in a folder's listing that the release test does not release.

        A journal whose clears cannot be read makes the folder unreadable, which
        halts the decision, and a store that did not answer pages as an outage,
        as a folder that cannot be listed does.
        """
        try:
            known = clears()
        except Exception as error:
            return _Read(None, f"its journal: {code_of(error)}", isinstance(error, StoreError))
        found = ReleaseTest(lambda k: self._find(k, tries), self._account, known).standing(
            keys, prefix
        )
        if found is None:
            return _Read(None, None)
        name, why = found
        if why is None:
            return _Read(f": {name}", None)
        return _Read(f": {name}, whose clear released nothing: {why}", None)

    def _find(self, key: str, tries: Tries) -> bytes | None:
        try:
            return tries(lambda: self._store.get(key))
        except BlobMissing:
            return None
