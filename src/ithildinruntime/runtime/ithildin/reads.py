"""`ithildin status` and `ithildin halt explain`: what an account's store holds, never written.

docs/what-a-person-runs.md's `#### The commands that read` says what each
shows a person. A page's second line names one of them, so both run during an
incident, when the store itself may be failing. Five rules follow.

1. **Neither writes.** Both read through the store's `get`, `head` and `list`
   alone. Neither asks GitHub anything, nor STS anything past opening the
   account's session, so a person whose `gh` is signed out can still read.
   tests/test_ithildin_reads.py runs both with a store whose every write
   raises.
2. **A failed read hides nothing else.** Each item that cannot be read prints
   one line naming its key and the store's answer, and the rest still prints.
   The command's exit code is the worst seen: `UNREACHABLE` where the store did
   not answer or answered 5xx, which a rerun may cure, `REFUSED` where it gave
   any other answer, such as a 403 or a session token S3 rejects, or a blob is
   not one this checkout reads, and `DONE` otherwise. A login the laptop
   cannot load or refresh sends no read, so it counts as no answer. A read the release test makes
   counts the same, though the test words its own reason.
3. **Blobs of other packages are read as JSON.** A hold (`execution.holds.HoldBlob`),
   an absent lease's halt (`execution.lease.AbsentHalt`) and monitoring's ping
   record (`monitoring.ping.PingRecord`) live where this package may not import
   them, so they are read as JSON objects and their fields shown by name.
   tests/test_ithildin_reads.py writes each with its own type, so a renamed field
   fails there.
4. **Each control is read the way execution reads it.** The kill switch goes
   through `core.read_kill_switch`, the loss stop through `journal.read_stop`,
   the halts folders, unmatched entries, fills in dispute and `outside_fill`
   entries through `core.open_firings`, and a strategy's off switch with a `get`, as
   `execution.controls` reads it.
5. **Every line names its account where several may print.** `status`, and
   `halt explain` with no id, read every account the table names unless
   `--account` names one, so each line starts with the account's name. An
   alarm's second line is the bare command, `core.EXPLAIN`, and a page names
   no account, so the bare command must answer on its own.

`halt explain` also prints the journal's book wherever it shows a strategy
halt, with no id or with that halt's id. A page names no position, quantity or
order, since it leaves the platform for a third-party channel, so the page
tells a person to compare the broker's site with this list. The command runs
on the owner's laptop through the owner's own AWS session, so the book never
leaves the account's store but to that person. It lists each open position by
strategy and instrument with its quantity, then each working order, each order
with a cancel sent and not settled, each cancel by the broker's id not settled,
and each order in doubt, with its client order id.
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from ithildinruntime.core import (
    IMAGE_STRATEGIES,
    NO_CLEAR,
    RETIRED_HOLDS_NO_CLOSE,
    RETIRED_STANDS,
    RETIRING_MISSES,
    WAIT_HALT_ID,
    Account,
    BlobMissing,
    BlobStore,
    BodyUnreadable,
    CapReached,
    CodecError,
    DecisionResult,
    Fill,
    Halt,
    Heartbeat,
    Lease,
    OpenFiring,
    OrderRecord,
    OrderState,
    ReleaseTest,
    RunHalt,
    RunUnhalt,
    SampleState,
    StopState,
    StoredBlob,
    StoreError,
    SwitchEntry,
    SwitchUnreadable,
    TimeInForce,
    account_halts_prefix,
    account_lease_key,
    bundle_pin_key,
    decode,
    encode,
    explain_command,
    heartbeat_key,
    heartbeats_prefix,
    is_firing,
    is_name,
    is_retired_firing,
    journal_entry_key,
    load_prefix,
    loss_stop_key,
    newest_match,
    off_switch_key,
    open_firings,
    pinned_strategies,
    plan_key,
    read_body,
    read_heartbeat,
    read_kill_switch,
    read_plan,
    read_result_key,
    read_retiring,
    read_start,
    release_pin_key,
    result_key,
    run_caps_prefix,
    run_halt_key,
    run_stop_key,
    sha256_of,
    starts_prefix,
    strategies_prefix,
    strategies_said,
    strategy_halts_prefix,
    unconfirmed,
    unhalts_prefix,
    wait_halt_key,
)
from ithildinruntime.journal import (
    DOUBTFUL,
    ClearEntry,
    Dispute,
    Journal,
    NoFiringHeld,
    OutsideFill,
    StopClearedEntry,
    StrategyOffEntry,
    SwitchPullEntry,
    SwitchPullNamedEntry,
    View,
    closing_of,
    read_stop,
    standing_pulls,
    working_closes,
)
from ithildinruntime.journal.stop import Latched

from .clears import FIRST_HOLDS, KEEPS_FIRST, ORDER_DONE, _who, confirm_step, moves_none
from .release_check import Refused, is_run
from .running import Answer, held_by, next_session, under_way

__all__ = ["halt_explain", "status"]

# The tool's exit codes, as `runtime.ithildin` names them, from the best to the worst.
_DONE, _REFUSED, _UNREACHABLE = 0, 1, 3
# How long an order in doubt stands, as `status` says it.
_STANDS = {TimeInForce.CLS: "for the closing auction", TimeInForce.DAY: "for the day"}
# How far back the heartbeat and ping listings start, so a listing stays one day long.
_WINDOW = timedelta(days=1)
# The writers whose heartbeats `status` reads: the supervisor's, and monitoring's ping records.
_SUPERVISOR, _MONITORING = "supervisor", "monitoring"
# A decision's result id, `<deployment>/<run>/<decision>/<stage>`, as `core.result_key` builds it.
_RESULT = re.compile(
    r"([^/]+)/([0-9]{4}-[0-9]{2}-[0-9]{2}(?:_[0-9]{4}-[0-9]{2}-[0-9]{2})?)/"
    r"([0-9]{8}T[0-9]{6}Z)/(.+)"
)
_NOT_RECORDED = (
    "a worker's heartbeat and restart count, the last sort's outcome, any pair leg left open, "
    "and the next gate's rows"
)
# What no line can show of a store outage, as docs/what-a-person-runs.md's list of `status` says.
_NOT_SHOWN = (
    "when the last store outage page went, which the page itself gives, because the host's "
    "forwarder sends it past the store and monitoring's claim of it lands only where the store "
    "takes it, and whether the store takes a key written only on an event, under an account's or "
    "a strategy's halts folder, since that write is tried again only at its next event"
)

Say = Callable[[str], None]
# Each stage's results across the runs `status` reads, as (run, decision, key), oldest first.
_Stages = dict[str, list[tuple[str, str, str]]]


@dataclass
class _Reader:
    """The store's reads for one account, where each read that fails is said and remembered."""

    store: BlobStore
    say: Say
    code: int = _DONE
    _found: dict[str, bytes | None] = field(default_factory=dict)
    _failed: dict[str, StoreError] = field(default_factory=dict)
    _heads: dict[str, StoredBlob | None | _Unread] = field(default_factory=dict)
    _results: dict[str, DecisionResult | None] = field(default_factory=dict)
    _missing: set[str] = field(default_factory=set)
    # Each listing of a deployment's recent runs, by the first day it takes.
    _runs: dict[str, dict[str, list[str]] | _Unread] = field(default_factory=dict)

    def failed(self, what: str, error: BaseException) -> None:
        if isinstance(error, StoreError):
            self.count(error)
            self.say(f"{what} could not be read: {error.key}: {error.answer}")
        else:
            self.code = max(self.code, _REFUSED)
            self.say(f"{what} is not one this checkout reads: {type(error).__name__}: {error}")

    def count(self, error: StoreError) -> None:
        """Raise the exit code for an answer: none or a 5xx may pass on a rerun, others will not."""
        answer = error.answer
        unanswered = answer.startswith("no answer") or answer[:1] == "5"
        self.code = max(self.code, _UNREACHABLE if unanswered else _REFUSED)

    def get(self, key: str, what: str) -> bytes | None | _Unread:
        try:
            return self.store.get(key)
        except BlobMissing:
            return None
        except StoreError as error:
            self.failed(what, error)
            return UNREAD

    def head(self, key: str, what: str) -> StoredBlob | None | _Unread:
        try:
            return self.store.head(key)
        except BlobMissing:
            return None
        except StoreError as error:
            self.failed(what, error)
            return UNREAD

    def stored(self, key: str, what: str) -> StoredBlob | None | _Unread:
        """A `head` read once for one command, so a key two lines need is asked and said once.

        Each key asked here was listed or journaled, and the bucket lets nobody delete one,
        so a `head` that finds none is said as a blob gone missing, and counts as refused.
        """
        if key not in self._heads:
            found = self._heads[key] = self.head(key, f"the stored time of {what}")
            if found is None:
                self.missing(key, what)
        return self._heads[key]

    def missing(self, key: str, what: str) -> None:
        """Say once that the blob at a listed or journaled key is gone, which counts as refused."""
        self.code = max(self.code, _REFUSED)
        if key not in self._missing:
            self._missing.add(key)
            self.say(f"{what} is missing: the store now finds no blob at {key}")

    def list(self, prefix: str, after: str | None, what: str) -> list[str] | _Unread:
        try:
            return list(self.store.list(prefix, after))
        except StoreError as error:
            self.failed(what, error)
            return UNREAD

    def object(self, key: str, what: str) -> dict[str, object] | None | _Unread:
        """A blob read as a JSON object, `None` where none is stored, or `UNREAD`."""
        data = self.get(key, what)
        if data is None or data is UNREAD:
            return data
        try:
            body = json.loads(data)
        except ValueError as error:
            self.failed(what, error)
            return UNREAD
        if not isinstance(body, dict):
            self.failed(what, CodecError(f"{key} is not a JSON object"))
            return UNREAD
        return body

    def find(self, key: str) -> bytes | None:
        """A `find` for `ReleaseTest`, which words its own reason with the error's type alone."""
        return self.once(key, "a blob the release test reads")

    def once(self, key: str, what: str) -> bytes | None:
        """A blob read once for one command, or `None` where none is stored.

        A read the store fails is said once, with its key and answer, counts
        toward the exit code, and raises each time it is asked for, so the
        caller says what the fault leaves unknown.
        """
        if key in self._failed:
            raise self._failed[key]
        if key not in self._found:
            try:
                self._found[key] = self.store.get(key)
            except BlobMissing:
                self._found[key] = None
            except StoreError as error:
                self.failed(what, error)
                self._failed[key] = error
                raise
        return self._found[key]


class _Unread:
    """A read that failed and has been said."""


UNREAD = _Unread()


def status(store: BlobStore, account: Account, now: datetime, say: Say) -> int:
    """Print what `account`'s store holds, one line an item, and return the worst exit code."""
    name = account.name

    def line(text: str) -> None:
        say(f"{name} {text}")

    read = _Reader(store, line)
    line(
        f"is a {account.environment} account of deployment {account.deployment}, in bucket "
        f"{account.bucket}, read at {_at(now)}"
    )
    view = _journal(read, account)
    _switch(read, account, view, now)
    known = _known_strategies(read, account, view, now)
    _strategies(read, account, view, known, now)
    _closings(read, account, view, [one.name for one in known.strategies])
    _samples(read, account, view, now)
    _stop(read, account, view, now)
    _lease(read, account, now)
    _firings(read, account, view, now)
    _clears_that_released_nothing(read, account, view)
    _doubted(read, view)
    stages = _runs(read, account, now)
    _after_clear(read, account, view, stages, now)
    _beats(read, account, now)
    _load(read)
    line(f"not recorded, since nothing stores it yet: {_NOT_RECORDED}. Not shown: {_NOT_SHOWN}")
    return read.code


def halt_explain(
    store: BlobStore, account: Account, given: str | None, now: datetime, say: Say
) -> int:
    """Print what one halt stores, or with no id every open firing, and return the exit code."""
    if given is None:
        # The bare command an alarm's second line names, so each line names its account.
        read = _Reader(store, lambda text: say(f"{account.name} {text}"))
        view = _journal(read, account)
        found = _firings(read, account, view, now)
        if any(f.firing is not None and "/" in f.firing for f in found or ()):
            _book(read, view)
        runs = _recent_runs(read, account, now)
        if not isinstance(runs, _Unread):
            for run, keys in sorted(runs.items()):
                _run_halt(read, account, run, keys, now)
                _run_caps(read, account, run, keys, now)
                _run_unhalts(read, account, run, keys, now)
        read.say(
            "a decision's own halt is not listed, because it ends with its decision. "
            f"`ithildin status --account {account.name}` names each stage's latest result in each "
            "run and each halt stored after the newest clear within the runs it reads, from "
            "yesterday on in UTC, with the command that shows a halt"
        )
        return read.code
    read = _Reader(store, say)
    view = _journal(read, account)
    halt = given.strip()
    if (result := _RESULT.fullmatch(halt)) is not None:
        _result(read, account, halt, result, now)
    elif not is_firing(halt):
        raise Refused(
            f"{halt!r} is no halt's id: a decision's result key, such as "
            f"{account.deployment}/2026-12-01/20261201T194000Z/data, an account halt's name, "
            "<strategy>/<name> for a strategy halt, or the number of an unmatched entry, a fill in "
            "dispute or an outside_fill"
        )
    elif halt.isdigit():
        _entry(read, account, view, int(halt), now)
    else:
        _halt(read, account, view, halt, now)
    return read.code


# What status reads, item by item.


def _journal(read: _Reader, account: Account, kept: Journal | None = None) -> View | None:
    """The account's journal read whole, or `None` where it could not be, said in one line.

    `kept` is a `Journal` the dashboard keeps across its refreshes, which reads
    forward from the newest entry it checked, since an entry is written once.
    """
    try:
        return (kept or Journal(read.store, account.name)).view()
    except Halt as halt:
        read.code = max(read.code, _REFUSED)
        read.say(
            f"journal could not be read: {halt.reason}. If it holds a kind this checkout does not "
            "read, update the checkout and run the command again"
        )
    except StoreError as error:
        read.failed("journal", error)
    return None


def _switch(read: _Reader, account: Account, view: View | None, now: datetime) -> None:
    """The kill switch, and each entry its body holds, by its name and its pulls' reasons.

    What stands is read from the body, never from the journal, because the
    journal's fold reads a clear as landed once it is journaled, even where
    its write then failed. The journal only explains a pull, by the stored
    time its `switch_pull_named` names, and says where it names a pull
    standing under a name the body lacks, which makes a clear of the last
    entry refuse.
    """
    try:
        pulled = read_kill_switch(read.store, account.name)
    except SwitchUnreadable as unread:
        read.failed("kill switch, which execution then reads as pulled,", unread.error)
        return
    if pulled is None:
        read.say("kill switch: not pulled")
        return
    read.say(f"kill switch: pulled, stored {_when(pulled.stored_at, now)}")
    entries = _switch_entries(read, account, pulled)
    if entries is None:
        return
    journaled: dict[tuple[str, str], tuple[int, datetime]] = {}
    old: dict[tuple[str, datetime], int] = {}
    for seq, record in view.persons.items() if view is not None else ():
        if isinstance(record, SwitchPullNamedEntry):
            journaled[(record.name, record.nonce)] = (seq, record.pulled_at)
        elif isinstance(record, SwitchPullEntry):
            old[(record.switch, record.pulled_at)] = seq
    for name, entry in sorted(entries.items()):
        said = []
        for pull in entry.pulls:
            found = journaled.get((name, pull.nonce)) if pull.nonce else None
            if found is not None:
                when = f"stored {_at(found[1])}, entry {found[0]}"
            elif pull.at is not None:
                when = f"not journaled, the tool's time {_at(pull.at)}"
            elif (seq := old.get((pulled.etag, pulled.stored_at))) is not None:
                when = f"stored {_at(pulled.stored_at)}, entry {seq}"
            else:
                when = "from before named entries, not journaled by name"
            said.append(f"{pull.reason or 'no reason kept'} ({when})")
        read.say(f"kill switch entry {name}: {'; '.join(said)}")
    if view is None:
        return
    standing = standing_pulls(view.persons.items())
    lacking = sorted(set(standing) - set(entries))
    if lacking:
        read.code = max(read.code, _REFUSED)
        named = "; ".join(
            f"{n}, at {', '.join(f'entry {s}' for s in standing[n])}" for n in lacking
        )
        read.say(
            f"kill switch: the journal says pulls stand under names the body lacks: {named}. An "
            "older checkout or a write by hand dropped them, so a clear of the last entry refuses. "
            f"{NO_CLEAR}"
        )


def _switch_entries(
    read: _Reader, account: Account, pulled: StoredBlob
) -> Mapping[str, SwitchEntry] | None:
    """The entries of a pulled switch's body, or `None` where they could not be read, said."""
    data = read.get(pulled.ref.key, "kill switch's entries, while the switch reads as pulled,")
    if data is UNREAD:
        return None
    if data is None or sha256_of(data) != pulled.ref.sha256:
        read.code = max(read.code, _UNREACHABLE)
        read.say(
            "kill switch's entries changed while they were read, so the switch reads as pulled. "
            "Run the command again"
        )
        return None
    try:
        return read_body(data, account.name)
    except BodyUnreadable as error:
        read.code = max(read.code, _REFUSED)
        read.say(
            f"kill switch: pulled, entries cannot be read ({error}). The switch stays pulled, and "
            f"no clear by name ends it. {NO_CLEAR}"
        )
        return None


def _off_switch(read: _Reader, account: Account, strategy: str) -> bytes | None | _Unread:
    """A strategy's off switch as execution reads it, with a `get`, or `UNREAD` where it failed."""
    what = f"strategy {strategy}'s off switch, which execution then reads as halting,"
    return read.get(off_switch_key(account.name, strategy), what)


@dataclass(frozen=True)
class _Known:
    """One strategy a line names, and what says so.

    `runs` is a clause that says which session runs it, where that is not both the one under
    way and the next, or `""`. `idle` says every place was read, and nothing
    the account runs or holds has the name, so only its off switch is left. It is
    never said of the image's strategies, since only GitHub knows whether the
    running release lists them as this checkout does.
    """

    name: str
    runs: str
    named: bool
    idle: bool


@dataclass(frozen=True)
class _Strategies:
    """Every strategy the account runs or holds, or keeps an off switch of, and what is unread."""

    strategies: tuple[_Known, ...]
    unread: tuple[Answer, ...]


def _known_strategies(
    read: _Reader,
    account: Account,
    view: View | None,
    now: datetime,
    window: timedelta = _WINDOW,
) -> _Strategies:
    """Every strategy to show, from the pin, the plan, the journal and the off switches stored.

    Each place is read by itself, so one that cannot be read hides none that another names. An
    off switch counts whatever its name, since a mistyped `strategy off` stores one too.
    """
    coming = next_session(read.once, account)
    runs = _recent_runs(read, account, now, window)
    now_runs = (
        Answer("the session under way", error=Halt("its runs could not be listed"))
        if isinstance(runs, _Unread)
        else under_way(read.once, account, runs, now)
    )
    held = (
        held_by(view)
        if view is not None
        else Answer("the journal", error=Halt("it could not be read"))
    )
    stored = _stored_off(read, account)
    answers = [coming, *([] if now_runs is None else [now_runs])]
    used = {name for one in (*answers, held) for name in one.names}
    unread = tuple(one for one in answers if one.error is not None)
    sure = not unread and held.error is None and not coming.table
    return _Strategies(
        tuple(
            _Known(
                name,
                _runs_where(name, coming, now_runs, held),
                name in used,
                sure and name not in used,
            )
            for name in sorted(used | stored)
        ),
        unread,
    )


def _stored_off(read: _Reader, account: Account) -> set[str]:
    """Each name with an off switch stored, where a strategy could have it."""
    prefix = strategies_prefix(account.name)
    keys = read.list(prefix, None, "off switches")
    stored = set()
    for key in () if isinstance(keys, _Unread) else keys:
        name = key.removeprefix(prefix).partition("/")[0]
        if is_name(name):
            if key == off_switch_key(account.name, name):
                stored.add(name)
        elif key.endswith("/off.json"):
            # Only a person at the bucket can store one, and no line repeats what they wrote.
            read.say("off switches: one is stored under a name no strategy can have")
            read.code = max(read.code, _REFUSED)
    return stored


def _runs_where(name: str, coming: Answer, now: Answer | None, held: Answer) -> str:
    """Which session runs a strategy, where not each of them does, or `""`."""
    # A plan of no decision answers nothing, so the next session's answer stands alone.
    under = None if now is None or (now.error is None and not now.names) else now
    if name in coming.names:
        if under is None or under.error is not None or name in under.names:
            return ""
        said = f"{coming.where} runs it"
        if coming.table:
            said = "this checkout lists it among the image's strategies, though the release may not"
        return f"{said}, and {under.where}, still under way, does not run it"
    unlisted = (
        "this checkout does not list it among the image's strategies, though the release that "
        "runs may"
    )
    if under is not None and name in under.names:
        after = f"and {coming.where} does not"
        if coming.error is not None:
            after = f"whether {coming.where} runs it is not known"
        elif coming.table:
            after = f"and {unlisted}"
        return f"{under.where}, still under way, runs it, {after}"
    unknown = [one.where for one in (coming, under) if one is not None and one.error is not None]
    if unknown:
        return f"whether {' or '.join(unknown)} runs it is not known"
    said = unlisted if coming.table else "nothing runs it"
    if name in held.names:
        beside = "and" if coming.table else "though"
        return f"{said}, {beside} the journal gives it a position, a live order or a close"
    if held.error is not None:
        return f"{said}, and whether the journal gives it a position is not known"
    return said


def _strategies(
    read: _Reader, account: Account, view: View | None, known: _Strategies, now: datetime
) -> None:
    _say_unknown(read, known.unread)
    # Two switch-offs at once can be journaled in the other order, so each is known by its version.
    offs = {
        (entry.strategy, entry.off, entry.stored_at): (seq, entry)
        for seq, entry in (view.persons if view is not None else {}).items()
        if isinstance(entry, StrategyOffEntry)
    }
    for one in known.strategies:
        strategy, runs = one.name, f". {one.runs[:1].upper()}{one.runs[1:]}" if one.runs else ""
        key = off_switch_key(account.name, strategy)
        if isinstance(found := _off_switch(read, account, strategy), _Unread):
            continue
        if found is None:
            read.say(f"strategy {strategy}: on, since no off switch is stored{runs}")
            continue
        off = read.head(key, f"strategy {strategy}'s off switch")
        when = _when(off.stored_at, now) if isinstance(off, StoredBlob) else "at a time unread"
        said = f"strategy {strategy}: switched off, stored {when}"
        if view is not None and isinstance(off, StoredBlob):
            if found := offs.get((strategy, off.etag, off.stored_at)):
                seq, entry = found
                said += f". Entry {seq} journals it, by {_who(entry.by)}: {entry.reason}"
            else:
                said += ". No entry of the journal says who stored it, or why"
        idle = (
            ", so its off switch stops nothing, and `ithildin strategy on "
            f"--account {account.name} --strategy {strategy} --reason <why>` removes it"
            if one.idle
            else ""
        )
        read.say(f"{said}{runs}{idle}")


def _say_unknown(read: _Reader, unread: Iterable[Answer]) -> None:
    """What is not known of what the account runs, and what that leaves out.

    The read that met a store's fault has said it. Any other fault is said and counted here.
    """
    for one in unread:
        why = ""
        if not isinstance(one.error, StoreError):
            why = f": {one.why}"
            read.code = max(read.code, _REFUSED)
        read.say(
            f"strategies: what {one.where} runs is not known, so one with no off switch stored may "
            f"be missing here{why}"
        )


def _closings(
    read: _Reader, account: Account, view: View | None, strategies: Iterable[str]
) -> None:
    """Say how far each close after a broker's own trade is, which decides a switch-on."""
    if view is None:
        # The line on orders in doubt says the journal could not be read.
        return
    for strategy in strategies:
        what = f"strategy {strategy}'s off switch"
        closing = closing_of(view, strategy)
        if closing is None:
            # A later trade that is not the broker's own ends a close and none of its orders.
            if stray := "; ".join(map(_named, working_closes(view, strategy))):
                read.say(
                    f"close of {strategy} after a broker's own trade: ended by a later trade that "
                    f"is not the broker's own. The broker may still fill {stray}"
                )
            continue
        said = f"close of {strategy} after the broker's own trade at entry {closing.fill}: "
        working = "; ".join(_named(o) for o in closing.working)
        orders = (
            f"The broker may still fill {working}" if working else "No order of it may still fill"
        )
        if closing.left is None:
            ended = "ended by a later switch-off" if closing.declined else "not known to be done"
            read.say(
                f"{said}{ended}, and what the strategy still holds cannot be told, since the "
                f"journal gives no book. {orders}"
            )
        elif not closing.left:
            done = "done, since the strategy holds nothing"
            read.say(f"{said}{done if not working else 'the strategy holds nothing'}. {orders}")
        elif closing.declined:
            read.say(
                f"{said}ended by a later switch-off, so no decision closes "
                f"{', '.join(closing.left)}, which it still holds. {orders}"
            )
        elif isinstance(off := read.head(off_switch_key(account.name, strategy), what), _Unread):
            read.say(
                f"{said}not done, since it still holds {', '.join(closing.left)}, and whether a "
                "decision closes that is not known, since the off switch could not be read. "
                f"{orders}"
            )
        elif off is None or (off.etag, off.stored_at) != closing.off:
            read.say(
                f"{said}no decision closes {', '.join(closing.left)}, which it still holds, since "
                "the switch-off that entry names no longer stands and no entry says who changed "
                f"it. Tell the owner. {orders}"
            )
        else:
            read.say(
                f"{said}not done, since it still holds {', '.join(closing.left)}. {orders}. Leave "
                "the strategy off until this line says done"
            )


def _samples(read: _Reader, account: Account, view: View | None, now: datetime) -> None:
    """Each strategy's newest sample, and an earlier one the retiring check still judges.

    The counts and the fall are the newest match record's, so they are as of the
    last session it judged. An open sample's are `interim`, since nothing is
    concluded from a sample before its end.
    """
    if view is None:
        read.say("samples: unknown, since the journal could not be read")
        return
    if not view.samples:
        read.say("samples: none was ever opened")
        return
    try:
        record = newest_match(read.store, account.deployment, account.mode, now.date())
    except (StoreError, CodecError) as error:
        read.failed("the newest outcome match record, which holds the retiring check,", error)
        record = None
    states = {one.opened: one for one in read_retiring(record.retiring)} if record else {}
    ends = {end.opened: (seq, end) for seq, end in reversed(list(view.sample_ends.items()))}
    newest = {opened.strategy: seq for seq, opened in view.samples.items()}
    shown = {seq for seq in view.samples if seq in states} | set(newest.values())
    for strategy, seq in sorted((view.samples[seq].strategy, seq) for seq in shown):
        opened = view.samples[seq]
        said = f"sample {opened.registration} of {strategy}: "
        if seq in ends:
            at, end = ends[seq]
            said += f"ended at entry {at}, cause {end.cause}: {end.reason}"
        else:
            said += f"open since session {opened.session}, by entry {seq}, interim"
        state = states.get(seq)
        read.say(f"{said}. {'No check of it is recorded' if state is None else _checked(state)}")


def _checked(state: SampleState) -> str:
    """Where the retiring check left one sample: its counts, its bounds and its fall."""
    if state.judged is None:
        return "No session of it is judged yet"

    def of(count: int | None, bound: int | None, what: str) -> str:
        return f"{_known(count)} of at most {_known(bound)} {what}"

    unit = state.counted_in or "trades or sessions"
    done = state.decided if state.counted_in == "sessions" else state.trades
    said = (
        f"Judged through {state.judged}: {of(state.trades, state.most_trades, 'trades')} and "
        f"{of(state.sessions, state.longest_sessions, 'sessions')}, with "
        f"{_known(done)} of the {_known(state.registered)} {unit} it registered. "
    )
    if state.fall is None:
        said += "Its net result was never measured"
    else:
        said += (
            f"At {state.measured} its net result stood {state.fall} below its peak, and "
            f"{_known(state.limit)} retires it"
        )
    if state.unmeasured:
        said += (
            f". Sessions in a row not measured: {state.unmeasured}, where {RETIRING_MISSES} halt "
            f"it. The last was not because {state.why}"
        )
    return said


def _known(value: object) -> str:
    return "an unknown number" if value is None else str(value)


def _stop(read: _Reader, account: Account, view: View | None, now: datetime) -> None:
    """The loss stop, through `journal.read_stop` as execution reads it, in the latch's words."""
    key = loss_stop_key(account.name)
    latch = view.stop if view is not None else Latched()
    state, holds = _stop_state(read, account, latch)
    if state is None:
        return
    if state is StopState.ABSENT:
        read.say(
            "loss stop: not fired, and no blob is stored"
            if view is not None
            else "loss stop: no blob is stored, and whether a firing stands is not known, since "
            "the journal could not be read"
        )
        return
    fired, what = _stop_firing(view, latch, key)
    blob = read.head(key, "loss stop's blob")
    stored = (
        f" Its blob was stored {_when(blob.stored_at, now)}."
        if isinstance(blob, StoredBlob)
        else " No blob is stored."
        if blob is None
        else ""
    )
    step = (
        "Run the command again once the journal can be read, which names the entry to clear"
        if view is None
        else f"Clear it with `ithildin stop clear --account {account.name} --fired {fired} "
        "--reason <why>`"
    )
    read.say(f"loss stop: fired: {what}.{stored}{holds} {step}")


def _stop_state(read: _Reader, account: Account, latch: Latched) -> tuple[StopState | None, str]:
    """The loss stop's state, or `None` where its blob failed, said, and a word on its blob.

    Execution reads a blob that holds no firing of the account as unreadable,
    which holds the close after a broker's trade too. The tool shows it as fired,
    because `ithildin stop clear` ends it as it ends a firing, and the second
    part says what the blob holds and what that stops. It is empty otherwise.
    """
    key = loss_stop_key(account.name)
    state, error = read_stop(latch, lambda: read.store.get(key), account.name)
    if isinstance(error, NoFiringHeld):
        holds = f"{str(error)[0].upper()}{str(error)[1:]}"
        return StopState.FIRED, f" {holds}, which stops a close after a broker's trade too."
    if error is not None:
        read.failed("loss stop's blob, without which execution sends no order,", error)
        return None, ""
    return state, ""


def _stop_firing(view: View | None, latch: Latched, key: str) -> tuple[str, str]:
    """A fired stop's entry to clear, `<entry>` where none is known, and what fired it."""
    if view is None:
        return "<entry>", f"{key} stands, and the journal could not be read to say which firing"
    if latch.standing is not None:
        fired = str(latch.standing.seq)
        done = "" if latch.standing.stored is None else ", completed by its stop_stored"
        return fired, f"entry {fired} fired it, because {latch.standing.entry.reason}{done}"
    if latch.alone:
        return "<entry>", f"the verdict at entry {latch.alone[-1][0]} read the loss past it"
    return "<entry>", f"{key} stands, and the journal holds no firing of it" + (
        ". It may be a cleared firing's blob a clear's delete did not remove"
        if latch.covered
        else ""
    )


def _read_lease(read: _Reader, account: Account) -> Lease | None | _Unread:
    """The account's lease, `None` where none is stored, or `UNREAD` where it failed, said."""
    data = read.get(account_lease_key(account.name), "account's lease")
    if not isinstance(data, bytes):
        return data
    try:
        return decode(data, Lease)
    except CodecError as error:
        read.failed("account's lease", error)
        return UNREAD


def _lease(read: _Reader, account: Account, now: datetime) -> None:
    lease = _read_lease(read, account)
    if lease is None:
        read.say("lease: none stored, so the first send takes it")
        return
    if not isinstance(lease, Lease):
        return
    owed = (
        f". A takeover from {lease.owed_from or 'a person'} is owed, so its next taker journals it"
        if lease.owed
        else ""
    )
    if lease.handler is None:
        read.say(f"lease: free{owed}")
        return
    expires = _when(lease.expires, now) if lease.expires is not None else "never"
    read.say(
        f"lease: held by handler {lease.handler}, of run {lease.run}, release {lease.release}, "
        f"container {lease.container}, boot {lease.boot}, restart count {lease.restart_count}. "
        f"It expires {expires}{owed}"
    )


def _firings(
    read: _Reader, account: Account, view: View | None, now: datetime
) -> tuple[OpenFiring, ...] | None:
    """Say each open firing with its halt's reason and age, and return them, or `None` unread."""
    if view is None:
        read.say(
            "open halts: the journal could not be read, so no clear is counted and every halt "
            "stored is listed as standing. Each unmatched entry, fill in dispute and outside_fill "
            "is unknown"
        )
    found, missed = _open_firings(read, account, view)
    if not found:
        read.say(
            "open halts: none"
            if not missed
            else "open halts: not known, since no halts folder could be listed"
            if len(missed) == 2
            else "open halts: none in the folders listed"
        )
        return found
    for firing in found:
        _firing(read, account, view, firing, now)
    return found


def _open_firings(
    read: _Reader, account: Account, view: View | None
) -> tuple[tuple[OpenFiring, ...], list[str]]:
    """Every open firing as execution reads it, and each halts folder that could not be listed.

    A journal that could not be read counts no clear, so every halt stored reads
    as standing.
    """
    missed: list[str] = []

    def keys(prefix: str) -> list[str]:
        # One folder that cannot be listed is said, and the others still are.
        found = read.list(prefix, None, f"halts under {prefix}")
        if isinstance(found, _Unread):
            missed.append(prefix)
            return []
        return found

    clears = None if view is None else view.clears
    entries = {} if view is None else view.entry_clears
    confirmations = {} if view is None else view.confirmations
    # `keys` says each folder it cannot list, and the release test words each read it cannot
    # make, so the list raises on neither.
    found = open_firings(keys, read.find, account.name, clears, entries, confirmations)
    return found, missed


def _firing_facts(
    read: _Reader, account: Account, view: View | None, firing: OpenFiring
) -> tuple[str, datetime | None]:
    """An open firing's reason and when its halt was stored or its entry journaled.

    The time is `None` where it could not be read.
    """
    if firing.key is None:
        seq = int(str(firing.firing))
        if firing.confirms and view is not None:
            return _confirms(view.outside_fills[seq]), _entry_built(read, account, seq)
        if (dispute := _disputed(view, firing)) is not None:
            name = dispute.fill.fill_id
            reason = f"the fill {name} in dispute, a repeat whose content differs from the first"
            return reason, _entry_built(read, account, seq)
        held = next((u for u in (view.unmatched if view else ()) if u.seq == seq), None)
        reason = f"an unmatched {held.kind} {held.name}: {held.reason}" if held else "unmatched"
        return reason, _entry_built(read, account, seq)
    body = read.object(firing.key, f"halt {firing.key}")
    reason = _reason(body) if isinstance(body, dict) else "unknown, since its blob was not read"
    blob = read.head(firing.key, f"halt {firing.key}")
    return reason, blob.stored_at if isinstance(blob, StoredBlob) else None


def _disputed(view: View | None, firing: OpenFiring) -> Dispute | None:
    """The fill in dispute an open firing names by its entry's number, or `None`."""
    if view is None or firing.key is not None:
        return None
    return next((d for d in view.disputes if str(d.seq) == firing.firing), None)


def _firing(
    read: _Reader, account: Account, view: View | None, firing: OpenFiring, now: datetime
) -> None:
    explain = (
        f"`ithildin halt explain --account {account.name} {firing.firing}`"
        if firing.firing is not None
        else "`aws s3 cp`, since no command can name it"
    )
    reason, at = _firing_facts(read, account, view, firing)
    age = _when(at, now) if at is not None else "at an unknown time"
    if firing.key is None:
        read.say(
            f"open halt {firing.firing}: {reason}. Journaled {age}. It holds because "
            f"{firing.why}. Read it with {explain}"
        )
        return
    named = firing.firing or firing.key
    retired = firing.firing is not None and is_retired_firing(firing.firing)
    passed = f"{RETIRED_HOLDS_NO_CLOSE}. " if retired else ""
    read.say(
        f"open halt {named}: {reason}. Stored {age}. It holds because {firing.why}. {passed}"
        f"Read it with {explain}"
    )


def _clears_that_released_nothing(read: _Reader, account: Account, view: View | None) -> None:
    if view is None:
        return
    said = False
    for seq, entry in view.persons.items():
        if not isinstance(entry, ClearEntry):
            continue
        why = _why_released_nothing(read, account, seq, entry)
        if why is None:
            continue
        number = int(entry.firing) if entry.firing.isdigit() else None
        clears = view.clears if number is None else view.clears_after(number)
        if number in view.brought_in:
            since = f"the outside_fill at entry {view.brought_in[number]} stands in its place"
        elif ReleaseTest(read.find, account.name, clears).why_held(entry.firing) is not None:
            since = "it still holds"
        else:
            since = "a later clear released it"
        verb = "could not be checked" if "could not be read" in why else "released nothing"
        read.say(
            f"clear at entry {seq} of {entry.firing}, by {_who(entry.by)}, {verb}: {why}. "
            f"Today {since}"
        )
        said = True
    if not said:
        read.say("clears that released nothing: none")


def _why_released_nothing(
    read: _Reader, account: Account, seq: int, entry: ClearEntry
) -> str | None:
    """Why the clear at `seq` released nothing on its own, or `None` where it released it."""
    if entry.firing.isdigit() and seq <= int(entry.firing):
        return f"it was journaled before entry {entry.firing}, so it counts for nothing"
    return ReleaseTest(read.find, account.name, {entry.firing: (entry.release,)}).why_held(
        entry.firing
    )


def _runs(read: _Reader, account: Account, now: datetime) -> _Stages | None:
    """The pin, and each run from yesterday on in UTC: its end, its digests and each stage's
    results.

    Returns each stage's results across those runs, oldest first, or `None` where the runs
    could not be listed.
    """
    pin = _pin(read)
    if pin is None:
        read.say(f"pin: none stored at {release_pin_key()}")
    elif not isinstance(pin, _Unread):
        read.say(f"pin: {pin.get('digest')}, which the next session takes")
    _say_strategies(read)
    runs = _recent_runs(read, account, now)
    if isinstance(runs, _Unread):
        return None
    if not runs:
        since = _since(now)
        read.say(f"runs: none of deployment {account.deployment} since {since}")
    stages: _Stages = {}
    for run, keys in sorted(runs.items()):
        for stage, decisions in _run(read, account, run, keys, now).items():
            stages.setdefault(stage, []).extend(
                (run, decision, key) for decision, key in sorted(decisions.items())
            )
    return stages


def _say_strategies(read: _Reader) -> None:
    """Whose strategies the environment is told to run, which no line quotes a bad pin of."""
    pin = _strategies_pin(read)
    if isinstance(pin, _Unread):
        return
    if pin is None:
        read.say(
            f"strategies' pin: none stored at {bundle_pin_key()}, so the next session starts "
            "nothing. The owner stores it with `ithildin bundle set`"
        )
    elif not pin:
        read.failed(
            "strategies' pin", CodecError("it names neither the image's strategies nor a bundle")
        )
    else:
        read.say(f"strategies' pin: {pin}, which the next session takes")


def _strategies_pin(read: _Reader) -> str | None | _Unread:
    """The pin's strategies in words, `None` where none is stored, or `""` where it names none."""
    try:
        data = read.once(bundle_pin_key(), "strategies' pin")
    except StoreError:
        return UNREAD
    if data is None:
        return None
    name = pinned_strategies(data)
    if name is None:
        return ""
    return strategies_said(None if name == IMAGE_STRATEGIES else name)


def _pin(read: _Reader) -> Mapping[str, object] | None | _Unread:
    """The release pin as stored, `None` where none is, or `UNREAD`."""
    return read.object(release_pin_key(), "pin")


def _since(now: datetime, window: timedelta = _WINDOW) -> str:
    """The first run day a read `window` back from `now` takes, in UTC, as `YYYY-MM-DD`.

    `status` and `halt explain` with no id read runs from this day on, so the
    dashboard asks the same question of a run it shows.
    """
    return (now - window).date().isoformat()


def _recent_runs(
    read: _Reader, account: Account, now: datetime, window: timedelta = _WINDOW
) -> dict[str, list[str]] | _Unread:
    """Every key of each run from `window` ago on in UTC, by run, as `release_check.running`
    lists.

    `running` stops at its first fault, which a reading command must not, so
    this lists the same prefix with the same bound and reads nothing more. One
    command lists each window once, so a fault is said once.
    """
    prefix = f"runs/{account.deployment}/"
    since = _since(now, window)
    if since in read._runs:
        return read._runs[since]
    keys = read.list(prefix, f"{prefix}{since}", f"runs since {since}")
    if isinstance(keys, _Unread):
        read._runs[since] = keys
        return keys
    runs = read._runs[since] = {}
    for key in keys:
        run = key.removeprefix(prefix).partition("/")[0]
        if run >= since and is_run(run):
            runs.setdefault(run, []).append(key)
    return runs


def _run_halt(
    read: _Reader, account: Account, run: str, keys: list[str], now: datetime, say: bool = True
) -> str | None:
    """The run's halt where one is stored, which stops each new order of the run, said if asked."""
    key = run_halt_key(account.deployment, run)
    if key not in keys:
        return None
    data = read.get(key, f"run {run}'s halt")
    if not isinstance(data, bytes):
        return "halted"
    try:
        halted = decode(data, RunHalt)
    except CodecError as error:
        read.failed(f"run {run}'s halt", error)
        return "halted"
    if say:
        read.say(
            f"run {run} halt: {halted.reason}. Stored {_when(halted.halted_at, now)}, at {key}. "
            "It stops every new order of the run, and its cancels still go out"
        )
    return f"halted: {halted.reason}"


def _caps(
    read: _Reader, account: Account, run: str, keys: list[str]
) -> list[tuple[str, CapReached]]:
    """Each restart cap the run's components reached, by its key, as the host stores it."""
    found = [(key, _cap(read, run, key, prefix)) for key, prefix in _cap_keys(account, run, keys)]
    return [(key, cap) for key, cap in found if cap is not None]


def _cap_keys(account: Account, run: str, keys: list[str]) -> list[tuple[str, str]]:
    prefix = run_caps_prefix(account.deployment, run)
    return [(k, prefix) for k in sorted(keys) if k.startswith(prefix)]


def _cap(read: _Reader, run: str, key: str, prefix: str) -> CapReached | None:
    """The restart cap record at `key`, or `None` where it could not be read, said once."""
    what = f"run {run}'s restart cap record {key.removeprefix(prefix)}"
    data = read.get(key, what)
    if not isinstance(data, bytes):
        return None
    try:
        return decode(data, CapReached)
    except CodecError as error:
        read.failed(what, error)
        return None


def _run_caps(read: _Reader, account: Account, run: str, keys: list[str], now: datetime) -> None:
    """Say each restart cap the run's components reached, which the host stores beside its halt."""
    for key, prefix in _cap_keys(account, run, keys):
        record = _cap(read, run, key, prefix)
        if record is None:
            continue
        live = (
            f"{record.running} of its {record.instances} instances still ran"
            if record.running
            else f"none of its {record.instances} instances ran"
        )
        read.say(
            f"run {run} restart cap: {record.component} ran {record.count} restarts under its cap "
            f"of {record.cap}, and {live}. Its last exit: {record.last_exit}. Stored "
            f"{_when(record.reached_at, now)}, at {key}. It halted the run, and `ithildin halt "
            "clear` refuses until the next session's start has run"
        )


def _run_unhalts(read: _Reader, account: Account, run: str, keys: list[str], now: datetime) -> None:
    """Say who lifted a halt of the run and why, and where the newest lifting did not end."""
    prefix = unhalts_prefix(account.deployment, run)
    begun = sorted(k for k in keys if k.startswith(prefix) and not k.endswith(".done.json"))
    for key in begun:
        what = f"run {run}'s record of a lifted halt"
        data = read.get(key, what)
        if not isinstance(data, bytes):
            continue
        try:
            record = decode(data, RunUnhalt)
        except CodecError as error:
            read.failed(what, error)
            continue
        ended = f"{key.removesuffix('.json')}.done.json" in keys
        stopped = run_stop_key(account.deployment, run) in keys
        unended = (
            ""
            if ended or stopped or key != begun[-1]
            else ". No record says the lifting ended. Run `ithildin run unhalt` again, unless its "
            "last line said it needs no rerun"
        )
        others = "".join(f", and later: {other}" for other in record.others)
        read.say(
            f"run {run} halt lifted: by {_who(record.by)}, begun {_when(record.began_at, now)}, "
            f"because {record.reason!r}. The halt said: {record.halt.reason}{others}{unended}"
        )


def _run(
    read: _Reader, account: Account, run: str, keys: list[str], now: datetime
) -> dict[str, dict[str, str]]:
    """Say how `run` ended and each stage's latest result, and return its results by stage.

    Each latest result's line gives when the store stored it, from its `head`, because an
    outage page's window runs in clock time and a decision's time is not when its result landed.
    """
    ended = _ended(read, account, run, keys, now)
    used = ", ".join(_releases(read, account, run, keys)) or (
        "none, since no supervisor start is stored"
    )
    planned = _run_strategies(read, account, run, keys)
    on = "" if planned is None else f". Its plan names {planned}"
    read.say(f"run {run}: {ended}. Its supervisor's starts used {used}{on}")
    _run_unhalts(read, account, run, keys, now)
    results = _results_by_stage(keys)
    if not results:
        read.say(f"run {run}: no stage has stored a result yet")
    for stage, named in sorted(results.items()):
        decision = max(named)
        result = _decoded(read, named[decision], f"run {run}'s result of {stage}")
        if result is None:
            continue
        blob = read.stored(named[decision], f"run {run}'s result of {stage}")
        stored = _when(blob.stored_at, now) if isinstance(blob, StoredBlob) else "at a time unread"
        read.say(
            f"run {run} stage {stage}: decision {decision}, stored {stored}, "
            + _outcome(result, account, run, decision, stage)
        )
    return results


def _ended(read: _Reader, account: Account, run: str, keys: list[str], now: datetime) -> str:
    """How a run ended: its halt, stopped cleanly, or open."""
    return _run_halt(read, account, run, keys, now, say=False) or (
        "stopped cleanly" if run_stop_key(account.deployment, run) in keys else "open"
    )


def _run_strategies(read: _Reader, account: Account, run: str, keys: list[str]) -> str | None:
    """The strategies the run's plan names, or `None` where no plan of it is stored or reads."""
    key = plan_key(account.deployment, run)
    try:
        data = read.once(key, f"run {run}'s plan") if key in keys else None
        return None if data is None else strategies_said(read_plan(data).bundle)
    except StoreError:
        return None
    except CodecError as error:
        read.failed(f"run {run}'s plan", error)
        return None


def _releases(read: _Reader, account: Account, run: str, keys: list[str]) -> list[str]:
    """Each release digest the run's supervisor starts used, in the order first seen."""
    digests: dict[str, None] = {}
    for key in keys:
        if key.startswith(starts_prefix(account.deployment, run)):
            data = read.get(key, f"run {run}'s supervisor start")
            if isinstance(data, bytes):
                try:
                    digests[read_start(data).release] = None
                except CodecError as error:
                    read.failed(f"supervisor start {key}", error)
    return list(digests)


def _results_by_stage(keys: Iterable[str]) -> dict[str, dict[str, str]]:
    """Each stage's result keys among a run's keys, by stage and then by decision."""
    results: dict[str, dict[str, str]] = {}
    for key in keys:
        named = read_result_key(key)
        if named is not None:
            results.setdefault(named[1], {})[named[0]] = key
    return results


def _decoded(read: _Reader, key: str, what: str) -> DecisionResult | None:
    """The result at `key`, or `None` where it could not be read, read and said once.

    Each key read here was listed, and the bucket lets nobody delete one, so a `get` that
    finds none is said as a blob gone missing, and counts as refused, as `_Reader.stored` does.
    """
    if key not in read._results:
        read._results[key] = _read_result(read, key, what)
    return read._results[key]


def _read_result(read: _Reader, key: str, what: str) -> DecisionResult | None:
    data = read.get(key, what)
    if data is None:
        read.missing(key, what)
    if not isinstance(data, bytes):
        return None
    try:
        return decode(data, DecisionResult)
    except CodecError as error:
        read.failed(f"result {key}", error)
        return None


def _outcome(result: DecisionResult, account: Account, run: str, decision: str, stage: str) -> str:
    """Whether a result succeeded, or its halt and the command that shows it."""
    if result.halt is None:
        return "succeeded"
    return (
        f"which halted: {result.halt.reason}. Read it with "
        f"`{_explain_result(account, run, decision, stage)}`"
    )


def _explain_result(account: Account, run: str, decision: str, stage: str) -> str:
    """The command that shows a stage's halted result of a decision, as `core` builds it."""
    return explain_command(account.name, account.deployment, run, decision, stage)


def _after_clear(
    read: _Reader, account: Account, view: View | None, stages: _Stages | None, now: datetime
) -> None:
    """Each stage's results stored after the account's newest `clear` or `stop_cleared`.

    A halt of the same reason after a clear may page nothing, so a person reads it here.
    Neither entry holds a time, so the entry's own `head` gives it, from the same clock as
    each result's. S3 gives a stored time to the second, so only a later second counts as
    after, and a result stored in the clear's own second is named as such.
    """
    if view is None:
        read.say("newest clear: not known, since the journal could not be read")
        return
    cleared = [
        seq
        for seq, entry in view.persons.items()
        if isinstance(entry, ClearEntry | StopClearedEntry)
    ]
    if not cleared:
        read.say("newest clear: none, since the journal holds no clear or stop_cleared")
        return
    seq = max(cleared)
    entry = view.persons[seq]
    if isinstance(entry, ClearEntry):
        named = f"entry {seq}, a clear of {entry.firing}, by {_who(entry.by)}"
    else:
        assert isinstance(entry, StopClearedEntry)
        named = (
            f"entry {seq}, a stop_cleared of the firing at entry {entry.fired}, by {_who(entry.by)}"
        )
    blob = read.stored(journal_entry_key(account.name, seq), f"entry {seq}")
    if not isinstance(blob, StoredBlob):
        read.say(f"newest clear: {named}, stored at a time unread, so no result after it is named")
        return
    at = blob.stored_at
    since = datetime.fromisoformat(_since(now)).replace(tzinfo=UTC)
    if at < since:
        read.say(
            f"newest clear: {named}, stored {_when(at, now)}, before the runs read here, which "
            f"start {since:%Y-%m-%d}, so no result after it is named"
        )
        return
    read.say(f"newest clear: {named}, stored {_when(at, now)}")
    if stages is None:
        read.say("after the clear: not known, since the runs could not be listed")
        return
    for stage, results in sorted(stages.items()):
        _since_clear(read, account, stage, results, _second(at), now)


def _since_clear(
    read: _Reader,
    account: Account,
    stage: str,
    results: list[tuple[str, str, str]],
    cleared: datetime,
    now: datetime,
) -> None:
    """Say `stage`'s first result stored in a second after `cleared`, each later one that
    halted or could not be read, and each stored in that second, with its halt.

    Every result's stored time is read, because a stage that does not keep the plan's order
    runs decisions side by side, so an earlier decision's result can land after a later one's,
    as it may in the backlog after an outage. A result whose stored time is not read cannot
    be placed, so no result is named first, and each halt placed after the clear still is. A
    stage's latest result in each run is said by `_run`, so a line for one here, unless it was
    stored in the clear's own second, gives its outcome only where that result could not be read.
    """
    after: list[tuple[datetime, str, str, str]] = []
    same: list[tuple[datetime, str, str, str]] = []
    unplaced = False
    latest = results[-1][2]
    # `_run` says each run's latest result of the stage.
    run_latest = set({run: key for run, _decision, key in results}.values())
    for run, decision, key in results:
        what = f"run {run}'s result of {stage}"
        blob = read.stored(key, what)
        if not isinstance(blob, StoredBlob):
            unplaced = True
            said = (
                f"after the clear, stage {stage}: decision {decision} of run {run} cannot be "
                "placed before or after it, since "
            )
            if blob is None:
                read.say(said + "the store no longer finds it")
            elif key in run_latest:
                read.say(said + "its stored time was not read" + _unread_latest(read, key, what))
            else:
                outcome = _read_outcome(read, account, stage, run, decision, key)
                if not outcome.startswith("its result"):
                    outcome = "its result " + outcome.removeprefix("which ")
                read.say(said + "its stored time was not read, and " + outcome)
            continue
        second = _second(blob.stored_at)
        if second > cleared:
            after.append((blob.stored_at, run, decision, key))
        elif second == cleared:
            same.append((blob.stored_at, run, decision, key))
    for _at, run, decision, key in sorted(same):
        read.say(
            f"after the clear, stage {stage}: decision {decision} of run {run}, stored in the same "
            "second as the clear and so counted neither before nor after it, "
            + _read_outcome(read, account, stage, run, decision, key)
        )
    after.sort()
    if not after:
        if not unplaced:
            read.say(f"after the clear, stage {stage}: no result stored after it")
        return
    at, run, decision, key = after[0]
    if unplaced:
        # The first is not known, so every result placed after the clear is a later one.
        pass
    elif key == latest:
        read.say(
            f"after the clear, stage {stage}: its first result stored after it is its latest, "
            f"decision {decision} of run {run}"
            + _unread_latest(read, key, f"run {run}'s result of {stage}")
        )
    elif key in run_latest:
        read.say(
            f"after the clear, stage {stage}: its first result stored after it is decision "
            f"{decision} of run {run}, that run's latest"
            + _unread_latest(read, key, f"run {run}'s result of {stage}")
        )
    else:
        read.say(
            f"after the clear, stage {stage}: its first result stored after it is decision "
            f"{decision} of run {run}, stored {_when(at, now)}, "
            + _read_outcome(read, account, stage, run, decision, key)
        )
    # A later halt may page nothing too, until a decision succeeds, so each one is named.
    for at, run, decision, key in after if unplaced else after[1:]:
        if key in run_latest and _decoded(read, key, f"run {run}'s result of {stage}") is not None:
            continue
        said = _read_outcome(read, account, stage, run, decision, key)
        if said != "succeeded":
            read.say(
                f"after the clear, stage {stage}: decision {decision} of run {run}, stored "
                f"{_when(at, now)}, {said}"
            )


def _unread_latest(read: _Reader, key: str, what: str) -> str:
    """Nothing where `_run` said the latest result's outcome, or that it could not be read."""
    return "" if _decoded(read, key, what) is not None else ", and its result could not be read"


def _read_outcome(
    read: _Reader, account: Account, stage: str, run: str, decision: str, key: str
) -> str:
    """Whether the result at `key` succeeded or halted, or that it could not be read."""
    result = _decoded(read, key, f"run {run}'s result of {stage}")
    if result is None:
        return "its result could not be read"
    return _outcome(result, account, run, decision, stage)


def _beats(read: _Reader, account: Account, now: datetime) -> None:
    """The supervisor's newest heartbeat, and monitoring's newest ping record."""
    for writer, what in (
        (_SUPERVISOR, "supervisor's last heartbeat"),
        (_MONITORING, "newest ping record"),
    ):
        key = _newest_beat(read, account, writer, now, what)
        if key is None:
            read.say(f"{what}: none stored since {_at(now - _WINDOW)}")
            continue
        if not isinstance(key, str):
            continue
        if writer == _SUPERVISOR:
            beat = _supervisor_beat(read, key, what)
            if beat is not None:
                read.say(f"{what}: {_when(beat.at, now)}, from {beat.writer}")
                read.say(f"{what}: restart switches {_switches(beat)}")
            continue
        body = _ping(read, key, what)
        if body is not None:
            withheld = "the ping was withheld" if body.get("withheld") else "not withheld"
            at = _time(body.get("at"))
            when = _when(at, now) if at is not None else f"at {body.get('at')}"
            read.say(f"{what}: {when}, from {body.get('writer')}, {withheld}")


def _switches(beat: Heartbeat) -> str:
    """The restart switches' positions a beat carries, or why it carries none."""
    if beat.restarts is None:
        return "not read in this beat"
    off = [f"{p.component} {p.position}" for p in beat.restarts if p.position != "on"]
    return f"all on ({len(beat.restarts)})" if not off else "on but for " + ", ".join(off)


def _supervisor_beat(read: _Reader, key: str, what: str) -> Heartbeat | None:
    """The supervisor's heartbeat at `key`, or `None` where it could not be read."""
    data = read.get(key, what)
    if not isinstance(data, bytes):
        return None
    try:
        return read_heartbeat(data)
    except CodecError as error:
        read.failed(what, error)
        return None


def _ping(read: _Reader, key: str, what: str) -> Mapping[str, object] | None:
    """Monitoring's ping record at `key`, read as JSON, or `None` where it could not be read."""
    body = read.object(key, what)
    return body if isinstance(body, dict) else None


def _newest_beat(
    read: _Reader, account: Account, writer: str, now: datetime, what: str
) -> str | None | _Unread:
    """The key of `writer`'s newest heartbeat since a day ago, `None` where none, or `UNREAD`."""
    prefix = heartbeats_prefix(account.deployment, writer)
    after = heartbeat_key(account.deployment, writer, now - _WINDOW)
    keys = read.list(prefix, after, what)
    if isinstance(keys, _Unread):
        return keys
    return max(keys) if keys else None


def _load(read: _Reader) -> None:
    def said(claim: tuple[str, str, datetime | None]) -> None:
        parameter, level, stored = claim
        when = f"on {stored:%Y-%m-%d}" if stored is not None else "at a time unread"
        read.say(f"load: {parameter} reached its {level} level {when}, no issue filed")

    claims = _load_claims(read, said)
    if claims == []:
        read.say("load: no level claimed")


def _load_claims(
    read: _Reader, each: Callable[[tuple[str, str, datetime | None]], None] = lambda claim: None
) -> list[tuple[str, str, datetime | None]] | None:
    """Each load level monitoring claimed, as (parameter, level, when it was stored), or `None`
    where the claims could not be listed.

    `each` is called with each claim as soon as it is read, so a line a failed
    read prints falls between the claims around it, as `status` says them.
    """
    keys = read.list(load_prefix(), None, "load claims")
    if isinstance(keys, _Unread):
        return None
    claims = []
    for key in (k for k in keys if k.endswith("/claim.json")):
        parameter, _, level = key.removeprefix(load_prefix()).split("/")[0].partition("-")
        blob = read.head(key, f"load claim {key}")
        claim = (parameter, level, blob.stored_at if isinstance(blob, StoredBlob) else None)
        claims.append(claim)
        each(claim)
    return claims


# What halt explain reads, by the kind of halt the id names.


def _result(
    read: _Reader, account: Account, given: str, found: re.Match[str], now: datetime
) -> None:
    deployment, run, decision, stage = found.groups()
    if deployment != account.deployment:
        raise Refused(f"{given} names the deployment {deployment}, not {account.deployment}")
    try:
        at = datetime.strptime(decision, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        # A waiting instance's halt sits beside the send's result, as `core.wait_halt_key` says.
        if stage == WAIT_HALT_ID:
            key = wait_halt_key(deployment, run, at)
        else:
            key = result_key(deployment, run, at, stage)
    except ValueError as error:
        raise Refused(f"{given} is no decision's result key: {error}") from None
    data = read.get(key, f"result {given}")
    if data is UNREAD:
        return
    if data is None:
        raise Refused(f"no result is stored at {key}")
    try:
        result = decode(data, DecisionResult)
    except CodecError as error:
        read.failed(f"result {given}", error)
        return
    header = result.header
    read.say(
        f"result {given}: stage {header.stage}, release {header.release}, decision "
        f"{_at(header.decision_at)}"
    )
    if result.halt is None:
        read.say("halt: none, the decision succeeded at this stage")
    else:
        _halt_record(read, json.loads(encode(result.halt)))
        read.say("a decision's halt ends with its decision, and holds nothing after it")
    for name, sha in sorted(header.inputs.items()):
        read.say(f"input: {name}, SHA-256 {sha}")
    if not header.inputs:
        read.say("input: none")
    prefix = account_halts_prefix(account.name)
    keys = read.list(prefix, None, "account's halts")
    if keys is UNREAD:
        return
    for key in keys:
        name = key.removeprefix(prefix).removesuffix(".json")
        if re.fullmatch(rf"execution-[^/]+-{decision}-[0-9]+", name):
            read.say(
                f"hold: its fault wrote {name}, which holds the account. Read it with "
                f"`ithildin halt explain --account {account.name} {shlex.quote(name)}`"
            )


def _halt(read: _Reader, account: Account, view: View | None, firing: str, now: datetime) -> None:
    strategy, slash, name = firing.rpartition("/")
    prefix = (
        strategy_halts_prefix(account.name, strategy)
        if slash
        else account_halts_prefix(account.name)
    )
    key = f"{prefix}{name}.json"
    body = read.object(key, f"halt {firing}")
    if body is UNREAD:
        return
    if body is None:
        raise Refused(
            f"no halt is stored at {key}. `ithildin halt explain --account {account.name}` "
            "lists each that stands"
        )
    blob = read.head(key, f"halt {firing}")
    when = _when(blob.stored_at, now) if isinstance(blob, StoredBlob) else "at an unknown time"
    read.say(f"halt {firing}: stored at {key}, {when}")
    for part, value in body.items():
        if part != "halt":
            read.say(f"field {part}: {_plain(value)}")
    halt = body.get("halt")
    if isinstance(halt, dict):
        _halt_record(read, halt)
    _released(read, account, view, firing)
    if slash:
        _book(read, view)


def _named(order: OrderRecord) -> str:
    broker = order.broker_order_id
    shown = f"the broker's {broker}" if broker is not None else "no broker id journaled"
    return f"{order.intent.strategy} {order.intent.client_order_id} ({shown})"


def _book(read: _Reader, view: View | None) -> None:
    """Say the journal's book for a strategy halt: each position and each order not ended.

    It reads the whole account's book, so a contract-suite run's position is
    named under `suite`. A page names none of it, and tells a person to compare
    the broker's site with these lines.
    """
    if view is None:
        read.say(
            "book: not known, since the journal could not be read. Confirm each position and "
            "order at the broker's site"
        )
        return
    if view.through.seq == 0:
        read.say("book: none, since the journal holds no entry, so the account never traded")
        return
    try:
        book = view.account_book
    except Halt as halt:
        # An unmatched entry, a fill in dispute or an `outside_fill` the owner's blob does not
        # confirm, which the lines above list as a halt, so the
        # exit code stays what the reads made it.
        read.say(
            f"book: cannot be built from the journal: {halt.reason}. Confirm each position and "
            "order at the broker's site"
        )
        return
    # The book drops a position that nets to zero, so each one listed is open.
    positions = [
        f"{strategy} {instrument} {qty:+f}"
        for strategy, held in sorted(book.positions_by_strategy.items())
        for instrument, qty in sorted(held.items())
    ]

    live = sorted(view.live.values(), key=lambda o: o.intent.client_order_id)
    working = [
        _named(o)
        for o in live
        if o.state not in DOUBTFUL
        and o.state is not OrderState.CANCEL_SENT
        and o.broker_order_id is not None
    ]
    # A cancel sent and not settled may yet leave the order working, so it is named apart.
    pending = [_named(o) for o in live if o.state is OrderState.CANCEL_SENT] + [
        f"the broker's {row.entry.broker_order_id}, cancelled by its id"
        for row in view.pending_rows
    ]
    doubtful = [_named(o) for o in live if o.state in DOUBTFUL]
    for what, listed in (
        ("open positions", positions),
        ("working orders", working),
        ("orders with a cancel sent and not settled", pending),
        ("orders in doubt", doubtful),
    ):
        read.say(f"book: {what}: {'; '.join(listed) or 'none'}")
    read.say("book: the journal's, so compare each position and order at the broker's site with it")


def _doubted(read: _Reader, view: View | None) -> None:
    """Say each order the broker may hold with no answer the journal has settled.

    A person reads it before a pin back to a release that could give such an
    order up, so each says how long it stands.
    """
    if view is None:
        read.say("orders in doubt: not known, since the journal could not be read")
        return
    listed = [
        f"{_named(o)}, {_STANDS[o.intent.time_in_force]}"
        for o in sorted(view.live.values(), key=lambda o: o.intent.client_order_id)
        if o.state in DOUBTFUL
    ]
    read.say(f"orders in doubt: {'; '.join(listed) or 'none'}")


def _entry(read: _Reader, account: Account, view: View | None, seq: int, now: datetime) -> None:
    if view is None:
        return
    unmatched = next((u for u in view.unmatched if u.seq == seq), None)
    dispute = next((d for d in view.disputes if d.seq == seq), None)
    outside = view.outside_fills.get(seq)
    if outside is not None:
        _outside(read, account, outside, now)
        return
    if unmatched is None and dispute is None:
        raise Refused(
            f"entry {seq} is no unmatched entry, fill in dispute or outside_fill in "
            f"{account.name}'s journal. "
            f"`ithildin halt explain --account {account.name}` lists each halt that stands"
        )
    read.say(f"entry {seq}: journaled {_entry_time(read, account, seq, now)}")
    if unmatched is not None:
        read.say(f"unmatched {unmatched.kind} {unmatched.name}: {unmatched.reason}")
        held = unmatched.held
    else:
        read.say("a fill in dispute: a repeat of a fill whose content differs from the first")
        read.say(f"both contents of the fill {dispute.fill.fill_id}: {view.contents(dispute)}")
        read.say(KEEPS_FIRST)
        held = dispute.fill
    for name, value in json.loads(encode(held)).items():
        read.say(f"field {name}: {_plain(value)}")
    if (entry := view.brought_in.get(seq)) is not None:
        why = unconfirmed(read.find, account.name, view.confirmations[entry])
        read.say(
            f"released: yes, by the outside_fill at entry {entry}, which brought it into "
            f"{view.outside_fills[entry].entry.strategy}'s book"
            if why is None
            else f"released: no, the outside_fill at entry {entry} brings it into the book, and "
            f"holds the account because {why}"
        )
        return
    if unmatched is None:
        when = FIRST_HOLDS
    else:
        when = ORDER_DONE if unmatched.kind == "order" else ""
    # A fill for zero shares moves no book, so a clear ends all it holds.
    _released(
        read,
        account,
        view,
        str(seq),
        fill=unmatched is not None and isinstance(held, Fill) and held.qty != 0,
        when=when,
    )


def _outside(read: _Reader, account: Account, outside: OutsideFill, now: datetime) -> None:
    """Say what an `outside_fill` brought into which book, and whether the owner's blob confirms it.

    Each fill's own fields are shown by `halt explain` with its unmatched entry's
    number, which this names.
    """
    entry = outside.entry
    read.say(f"entry {outside.seq}: journaled {_entry_time(read, account, outside.seq, now)}")
    read.say(f"{_confirms(outside)}, by {_who(entry.by)}: {entry.reason}")
    read.say(f"its strategy was switched off by the strategy_off at entry {entry.off}")
    why = unconfirmed(read.find, account.name, outside.confirmation)
    read.say(
        "confirmed: yes, the owner's blob names what the entry does"
        if why is None
        else f"confirmed: no, it holds the account because {why}. No clear ends that"
    )


def _confirms(outside: OutsideFill) -> str:
    entry = outside.entry
    numbers = ", ".join(map(str, entry.entries))
    what = "the broker's own trade" if entry.source == "broker" else "a trade not the broker's own"
    return (
        f"an outside_fill that brings the fills at {numbers} into {entry.strategy}'s book as {what}"
    )


def _halt_record(read: _Reader, halt: Mapping[str, object]) -> None:
    """Say what a `HaltRecord`, read as JSON, holds: its reason, what it passed on, its losses."""
    read.say(f"reason: {halt.get('reason')}")
    cause = halt.get("cause")
    if isinstance(cause, dict):
        read.say(f"the halt it passed on: {cause.get('key')}, SHA-256 {cause.get('sha256')}")
    else:
        read.say("the halt it passed on: none, so this halt is the first of its cause")
    for ref in _refs(halt.get("found_outputs")):
        read.say(f"output it found: {ref}")
    for ref in halt.get("unstored") or () if isinstance(halt.get("unstored"), list) else ():
        if not isinstance(ref, dict):
            continue
        key, sha = str(ref.get("key")), ref.get("sha256")
        # The same test `ithildin halt clear` asks: stored at its key with its SHA-256.
        blob = read.head(key, f"capture {key}")
        if isinstance(blob, StoredBlob) and blob.ref.sha256 == sha:
            read.say(f"capture stored since the halt: {key}, SHA-256 {sha}")
        elif not isinstance(blob, _Unread):
            read.say(
                f"capture not stored: {key}, SHA-256 {sha}, so `ithildin halt clear` refuses "
                "until it is stored at that key"
            )
    restarts = halt.get("restart_records")
    if not restarts:
        read.say("restart records: none, since no code writes a restart record yet")
    for record in restarts if isinstance(restarts, list) else ():
        if isinstance(record, dict):
            read.say(
                f"restart record: {record.get('worker')}, restart {record.get('restart_count')}, "
                f"exit status {record.get('exit_status')}, signal {record.get('signal')}, "
                f"error output ending {record.get('error_tail')!r}"
            )


def _released(
    read: _Reader,
    account: Account,
    view: View | None,
    firing: str,
    fill: bool = False,
    when: str = "",
) -> None:
    """Say whether `firing` is released, or which command ends its hold.

    `fill` says it is an unmatched fill of shares no book holds yet. A clear of
    one leaves the book apart from the broker, so recover halts at the next
    decision, and the confirmation is named, after a clear too. `when` says what
    a clear waits for.
    """
    if view is None:
        read.say("released: unknown, since the journal could not be read")
        return
    clears = view.clears_after(int(firing)) if firing.isdigit() else view.clears
    why = ReleaseTest(read.find, account.name, clears).why_held(firing)
    if why is not None and fill:
        read.say(
            f"released: no, it holds because {why}. Bring it into a book with "
            f"{confirm_step(account.name, firing)}. A clear moves no book, so the next decision "
            "would halt on the difference from the broker"
        )
        return
    # `halt clear` takes it only once the supervisor's own clear is in the journal.
    if why is not None and is_retired_firing(firing) and firing not in view.clears:
        read.say(f"released: no, the strategy is retired: {RETIRED_STANDS}")
        return
    if why is not None:
        read.say(
            f"released: no, it holds because {why}. Clear it with `ithildin halt clear --account "
            f"{account.name} {firing} --reason <why>`{when}"
        )
        return
    named = [
        (seq, entry)
        for seq, entry in view.persons.items()
        if isinstance(entry, ClearEntry) and entry.firing == firing
    ]
    by = f", by the clear at entry {named[-1][0]}, by {_who(named[-1][1].by)}" if named else ""
    read.say(f"released: yes{by}")
    if fill:
        read.say(moves_none(account.name, firing))


# Small readers and words.


def _entry_time(read: _Reader, account: Account, seq: int, now: datetime) -> str:
    """When entry `seq` was built, and how long ago, or that it is not known."""
    built = _entry_built(read, account, seq)
    return _when(built, now) if built is not None else "at an unknown time"


def _entry_built(read: _Reader, account: Account, seq: int) -> datetime | None:
    """When entry `seq` was built, read through the journal's own walk, which checks its link."""
    try:
        entry = next(Journal(read.store, account.name).read(seq - 1), None)
    except StoreError as error:
        read.failed(f"entry {seq}", error)
        return None
    except Halt as halt:
        read.code = max(read.code, _REFUSED)
        read.say(f"entry {seq} could not be read: {halt.reason}")
        return None
    if entry is None or entry.seq != seq:
        return None
    return entry.built_at


def _reason(body: Mapping[str, object]) -> str:
    """A halt blob's reason: a hold's or an absent lease's `halt.reason`, or a strategy halt's."""
    halt = body.get("halt")
    if isinstance(halt, dict) and isinstance(halt.get("reason"), str):
        return str(halt["reason"])
    if isinstance(body.get("reason"), str):
        return str(body["reason"])
    return "its blob names no reason"


def _refs(value: object) -> Iterable[str]:
    for ref in value if isinstance(value, list) else ():
        if isinstance(ref, dict):
            yield f"{ref.get('key')}, SHA-256 {ref.get('sha256')}"


def _time(value: object) -> datetime | None:
    """A time a blob read as JSON holds, or `None` where it holds none this reads."""
    try:
        at = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    # A time with no zone cannot be set against now, so it is shown as the blob holds it.
    return at.astimezone(UTC) if at is not None and at.tzinfo is not None else None


def _second(when: datetime) -> datetime:
    """A stored time to the second, as S3 gives one, so two times compare as S3 can tell them."""
    return when.replace(microsecond=0)


def _plain(value: object) -> str:
    return value if isinstance(value, str) else json.dumps(value, sort_keys=True)


def _at(when: datetime) -> str:
    return f"{when:%Y-%m-%dT%H:%M:%S}Z"


def _when(when: datetime, now: datetime) -> str:
    """A UTC time, and how long ago or how far ahead it is, in its two largest units."""
    gap = now - when
    ahead = gap < timedelta(0)
    seconds = int(abs(gap).total_seconds())
    parts = [
        (seconds // 86400, "day"),
        (seconds % 86400 // 3600, "hour"),
        (seconds % 3600 // 60, "minute"),
    ]
    words = [f"{n} {unit}{'' if n == 1 else 's'}" for n, unit in parts if n][:2] or [
        "under a minute"
    ]
    span = " ".join(words)
    return f"{_at(when)}, {'in ' + span if ahead else span + ' ago'}"
