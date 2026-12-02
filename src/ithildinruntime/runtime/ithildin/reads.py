"""`ithildin status` and `ithildin halt explain`: what an account's store holds, never written.

docs/what-a-person-runs.md's `#### The commands that read` says what each
shows a person. A page's second line names one of them, so both run during an
incident, when the store itself may be failing. Four rules follow.

1. **Neither writes.** Both read through the store's `get`, `head` and `list`
   alone, and neither asks STS or GitHub, so a person whose `gh` is signed out
   can still read. tests/test_ithildin.py runs both with a store whose every
   write raises.
2. **A failed read hides nothing else.** Each item that cannot be read prints
   one line naming its key and the store's answer, and the rest still prints.
   The command's exit code is the worst seen: `UNREACHABLE` where the store did
   not answer, `REFUSED` where it refused or a blob is not one this checkout
   reads, and `DONE` otherwise.
3. **Blobs of other packages are read as JSON.** A hold (`execution.holds.HoldBlob`),
   an absent lease's halt (`execution.lease.AbsentHalt`) and monitoring's ping
   record (`monitoring.ping.PingRecord`) live where this package may not import
   them, so they are read as JSON objects and their fields shown by name.
   tests/test_ithildin.py writes each with its own type, so a renamed field fails
   there.
4. **Every line names its account where several may print.** `status`, and
   `halt explain` with no id, read every account the table names unless
   `--account` names one, so each line starts with the account's name. An
   alarm's second line is the bare command, `core.EXPLAIN`, and a page names
   no account, so the bare command must answer on its own.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ithildinruntime.core import (
    Account,
    BlobMissing,
    BlobStore,
    CodecError,
    DecisionResult,
    Halt,
    Heartbeat,
    JournalEntry,
    Lease,
    OpenFiring,
    Outage,
    ReleaseTest,
    RunHalt,
    StoredBlob,
    StoreError,
    SupervisorStart,
    SwitchUnreadable,
    account_halts_prefix,
    account_lease_key,
    decode,
    encode,
    heartbeat_key,
    heartbeats_prefix,
    is_firing,
    journal_entry_key,
    load_prefix,
    loss_stop_key,
    off_switch_key,
    open_firings,
    read_kill_switch,
    read_result_key,
    release_pin_key,
    strategy_halts_prefix,
)
from ithildinruntime.journal import ClearEntry, Journal, StrategyOffEntry, View

from .clears import _who
from .release_check import Refused

__all__ = ["halt_explain", "status"]

# The tool's exit codes, as `runtime.ithildin` names them, from the best to the worst.
_DONE, _REFUSED, _UNREACHABLE = 0, 1, 3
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

Say = Callable[[str], None]


@dataclass
class _Reader:
    """The store's reads for one account, where each read that fails is said and remembered."""

    store: BlobStore
    say: Say
    code: int = _DONE
    _found: dict[str, bytes | None] = field(default_factory=dict)

    def failed(self, what: str, error: BaseException) -> None:
        if isinstance(error, StoreError):
            refused = error.answer.startswith("403")
            self.code = max(self.code, _REFUSED if refused else _UNREACHABLE)
            self.say(f"{what} could not be read: {error.key}: {error.answer}")
        else:
            self.code = max(self.code, _REFUSED)
            self.say(f"{what} is not one this checkout reads: {type(error).__name__}: {error}")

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
        """A `find` for `ReleaseTest`, where each key is read once for one command."""
        if key not in self._found:
            try:
                self._found[key] = self.store.get(key)
            except BlobMissing:
                self._found[key] = None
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
    _switch(read, account, now)
    _strategies(read, account, view, now)
    _stop(read, account, view, now)
    _lease(read, account, now)
    _firings(read, account, view, now)
    _clears_that_released_nothing(read, account, view)
    _runs(read, account, now)
    _beats(read, account, now)
    _load(read)
    line(f"not recorded, since nothing stores it yet: {_NOT_RECORDED}")
    return read.code


def halt_explain(
    store: BlobStore, account: Account, given: str | None, now: datetime, say: Say
) -> int:
    """Print what one halt stores, or with no id every open firing, and return the exit code."""
    if given is None:
        # The bare command an alarm's second line names, so each line names its account.
        read = _Reader(store, lambda text: say(f"{account.name} {text}"))
        found = _firings(read, account, _journal(read, account), now)
        if found is not None:
            read.say(
                "a decision's own halt is not listed, because it ends with its decision. "
                "`ithildin status` names each stage's latest result"
            )
        return read.code
    read = _Reader(store, say)
    view = _journal(read, account)
    halt = given.strip()
    if (result := _RESULT.fullmatch(halt)) is not None:
        _result(read, account, halt, result, now)
    elif not is_firing(halt):
        raise Refused(
            f"{halt!r} is no halt's id: a decision's result key, an account halt's name, "
            "<strategy>/<name> for a strategy halt, or an unmatched entry's number"
        )
    elif halt.isdigit():
        _entry(read, account, view, int(halt), now)
    else:
        _halt(read, account, view, halt, now)
    return read.code


# What status reads, item by item.


def _journal(read: _Reader, account: Account) -> View | None:
    try:
        return Journal(read.store, account.name).view()
    except Outage as halt:
        read.code = max(read.code, _UNREACHABLE)
        read.say(f"journal could not be read: {halt.reason}")
    except Halt as halt:
        read.code = max(read.code, _REFUSED)
        read.say(
            f"journal could not be read: {halt.reason}. If it holds a kind this checkout does not "
            "read, update the checkout and run the command again"
        )
    except StoreError as error:
        read.failed("journal", error)
    return None


def _switch(read: _Reader, account: Account, now: datetime) -> None:
    try:
        pulled = read_kill_switch(read.store, account.name)
    except SwitchUnreadable as unread:
        read.failed("kill switch, which execution then reads as pulled,", unread.error)
        return
    if pulled is None:
        read.say("kill switch: not pulled")
    else:
        read.say(f"kill switch: pulled, stored {_when(pulled.stored_at, now)}")


def _strategies(read: _Reader, account: Account, view: View | None, now: datetime) -> None:
    offs: dict[str, StrategyOffEntry] = {}
    if view is not None:
        for entry in view.persons.values():
            if isinstance(entry, StrategyOffEntry):
                offs[entry.strategy] = entry
    for strategy in account.strategies:
        key = off_switch_key(account.name, strategy)
        off = read.head(key, f"strategy {strategy}'s off switch")
        if off is UNREAD:
            continue
        if off is None:
            read.say(f"strategy {strategy}: on, since no off switch is stored")
            continue
        said = f"strategy {strategy}: switched off, stored {_when(off.stored_at, now)}"
        entry = offs.get(strategy)
        if entry is not None:
            said += f". The newest strategy_off names it, by {_who(entry.by)}: {entry.reason}"
        read.say(said)


def _stop(read: _Reader, account: Account, view: View | None, now: datetime) -> None:
    key = loss_stop_key(account.name)
    blob = read.head(key, "loss stop's blob")
    stands = "unknown" if blob is UNREAD else "none" if blob is None else _when(blob.stored_at, now)
    if view is None:
        read.say(f"loss stop: the journal could not be read, and its blob stored is {stands}")
        return
    firing = view.stop.standing
    if firing is None:
        read.say(f"loss stop: not fired. Its blob stored is {stands}")
        return
    stored = "" if firing.stored is None else ", completed by its stop_stored"
    read.say(
        f"loss stop: fired at entry {firing.seq}, because {firing.entry.reason}{stored}. Its blob "
        f"stored is {stands}. Clear it with `ithildin stop clear --account {account.name} "
        f"--fired {firing.seq} --reason <why>`"
    )


def _lease(read: _Reader, account: Account, now: datetime) -> None:
    key = account_lease_key(account.name)
    data = read.get(key, "account's lease")
    if data is UNREAD:
        return
    if data is None:
        read.say("lease: none stored, so the first send takes it")
        return
    try:
        lease = decode(data, Lease)
    except CodecError as error:
        read.failed("account's lease", error)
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

    def keys(prefix: str) -> list[str]:
        return list(read.store.list(prefix, None))

    if view is None:
        clears, unmatched = None, {}
        read.say(
            "open halts: the journal could not be read, so no clear is counted and every halt "
            "stored is listed as standing. Each unmatched entry is unknown"
        )
    else:
        clears = view.clears
        unmatched = {u.seq: view.clears_after(u.seq) for u in view.unmatched}
    try:
        found = open_firings(keys, read.find, account.name, clears, unmatched)
    except StoreError as error:
        read.failed("open halts", error)
        return None
    if not found:
        read.say("open halts: none")
        return found
    for firing in found:
        _firing(read, account, view, firing, now)
    return found


def _firing(
    read: _Reader, account: Account, view: View | None, firing: OpenFiring, now: datetime
) -> None:
    explain = (
        f"`ithildin halt explain --account {account.name} {firing.firing}`"
        if firing.firing is not None
        else "`aws s3 cp`, since no command can name it"
    )
    if firing.key is None:
        seq = int(str(firing.firing))
        held = next((u for u in (view.unmatched if view else ()) if u.seq == seq), None)
        reason = f"an unmatched {held.kind} {held.name}: {held.reason}" if held else "unmatched"
        age = _entry_time(read, account, seq, now)
        read.say(
            f"open halt {firing.firing}: {reason}. Journaled {age}. It holds because "
            f"{firing.why}. Read it with {explain}"
        )
        return
    body = read.object(firing.key, f"halt {firing.key}")
    reason = _reason(body) if isinstance(body, dict) else "unknown, since its blob was not read"
    blob = read.head(firing.key, f"halt {firing.key}")
    age = _when(blob.stored_at, now) if isinstance(blob, StoredBlob) else "at an unknown time"
    named = firing.firing or firing.key
    read.say(
        f"open halt {named}: {reason}. Stored {age}. It holds because {firing.why}. "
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
        now = ReleaseTest(read.find, account.name, clears).why_held(entry.firing)
        since = "it still holds" if now is not None else "a later clear released it"
        read.say(
            f"clear at entry {seq} of {entry.firing}, by {_who(entry.by)}, released nothing: "
            f"{why}. Today {since}"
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
    test = ReleaseTest(read.find, account.name, {entry.firing: (entry.release,)})
    try:
        return test.why_held(entry.firing)
    except StoreError as error:
        return f"its release could not be read ({error.answer})"


def _runs(read: _Reader, account: Account, now: datetime) -> None:
    """The pin, and each run from yesterday on: its end, its digests and each stage's result."""
    pin = read.object(release_pin_key(), "pin")
    if pin is None:
        read.say(f"pin: none stored at {release_pin_key()}")
    elif pin is not UNREAD:
        read.say(f"pin: {pin.get('digest')}, which the next session takes")
    prefix = f"runs/{account.deployment}/"
    since = (now - _WINDOW).date().isoformat()
    keys = read.list(prefix, f"{prefix}{since}", f"runs since {since}")
    if keys is UNREAD:
        return
    runs: dict[str, list[str]] = {}
    for key in keys:
        run = key.removeprefix(prefix).partition("/")[0]
        if run >= since:
            runs.setdefault(run, []).append(key)
    if not runs:
        read.say(f"runs: none of deployment {account.deployment} since {since}")
    for run, held in sorted(runs.items()):
        _run(read, account, run, held, now)


def _run(read: _Reader, account: Account, run: str, keys: list[str], now: datetime) -> None:
    base = f"runs/{account.deployment}/{run}/"
    ended = "open"
    if f"{base}stop.json" in keys:
        ended = "stopped cleanly"
    if f"{base}halt.json" in keys:
        data = read.get(f"{base}halt.json", f"run {run}'s halt")
        try:
            halted = decode(data, RunHalt) if isinstance(data, bytes) else None
        except CodecError as error:
            read.failed(f"run {run}'s halt", error)
            halted = None
        ended = f"halted: {halted.reason}" if halted else "halted"
    digests: dict[str, None] = {}
    for key in keys:
        if key.startswith(f"{base}starts/"):
            data = read.get(key, f"run {run}'s supervisor start")
            if isinstance(data, bytes):
                try:
                    digests[decode(data, SupervisorStart).release] = None
                except CodecError as error:
                    read.failed(f"supervisor start {key}", error)
    used = ", ".join(digests) or "none, since no supervisor start is stored"
    read.say(f"run {run}: {ended}. Its supervisor's starts used {used}")
    latest: dict[str, tuple[str, str]] = {}
    for key in keys:
        named = read_result_key(key)
        if named is not None and named[0] >= latest.get(named[1], ("", ""))[0]:
            latest[named[1]] = (named[0], key)
    if not latest:
        read.say(f"run {run}: no stage has stored a result yet")
    for stage, (decision, key) in sorted(latest.items()):
        data = read.get(key, f"run {run}'s result of {stage}")
        if not isinstance(data, bytes):
            continue
        try:
            result = decode(data, DecisionResult)
        except CodecError as error:
            read.failed(f"result {key}", error)
            continue
        if result.halt is None:
            read.say(f"run {run} stage {stage}: decision {decision} succeeded")
        else:
            read.say(
                f"run {run} stage {stage}: decision {decision} halted: {result.halt.reason}. "
                f"Read it with `ithildin halt explain --account {account.name} "
                f"{account.deployment}/{run}/{decision}/{stage}`"
            )


def _beats(read: _Reader, account: Account, now: datetime) -> None:
    """The supervisor's newest heartbeat, and monitoring's newest ping record."""
    for writer, what in (
        (_SUPERVISOR, "supervisor's last heartbeat"),
        (_MONITORING, "newest ping record"),
    ):
        prefix = heartbeats_prefix(account.deployment, writer)
        after = heartbeat_key(account.deployment, writer, now - _WINDOW)
        keys = read.list(prefix, after, what)
        if keys is UNREAD:
            continue
        if not keys:
            read.say(f"{what}: none stored since {_at(now - _WINDOW)}")
            continue
        key = max(keys)
        if writer == _SUPERVISOR:
            data = read.get(key, what)
            if not isinstance(data, bytes):
                continue
            try:
                beat = decode(data, Heartbeat)
            except CodecError as error:
                read.failed(what, error)
                continue
            read.say(f"{what}: {_when(beat.at, now)}, from {beat.writer}")
            continue
        body = read.object(key, what)
        if isinstance(body, dict):
            withheld = "the ping was withheld" if body.get("withheld") else "not withheld"
            at = _time(body.get("at"))
            when = _when(at, now) if at is not None else f"at {body.get('at')}"
            read.say(f"{what}: {when}, from {body.get('writer')}, {withheld}")


def _load(read: _Reader) -> None:
    keys = read.list(load_prefix(), None, "load claims")
    if keys is UNREAD:
        return
    claims = [k for k in keys if k.endswith("/claim.json")]
    if not claims:
        read.say("load: no level claimed")
    for key in claims:
        parameter, _, level = key.removeprefix(load_prefix()).split("/")[0].partition("-")
        blob = read.head(key, f"load claim {key}")
        when = (
            f"on {blob.stored_at:%Y-%m-%d}" if isinstance(blob, StoredBlob) else "at a time unread"
        )
        read.say(f"load: {parameter} reached its {level} level {when}, no issue filed")


# What halt explain reads, by the kind of halt the id names.


def _result(
    read: _Reader, account: Account, given: str, found: re.Match[str], now: datetime
) -> None:
    deployment, _, decision, _ = found.groups()
    if deployment != account.deployment:
        raise Refused(f"{given} names the deployment {deployment}, not {account.deployment}")
    key = f"runs/{given}/result.json"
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
                f"`ithildin halt explain --account {account.name} {name}`"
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


def _entry(read: _Reader, account: Account, view: View | None, seq: int, now: datetime) -> None:
    if view is None:
        return
    unmatched = next((u for u in view.unmatched if u.seq == seq), None)
    dispute = next((d for d in view.disputes if d.seq == seq), None)
    if unmatched is None and dispute is None:
        raise Refused(
            f"entry {seq} is no unmatched entry or fill in dispute in {account.name}'s journal. "
            f"`ithildin halt explain --account {account.name}` lists each halt that stands"
        )
    read.say(f"entry {seq}: journaled {_entry_time(read, account, seq, now)}")
    if unmatched is not None:
        read.say(f"unmatched {unmatched.kind} {unmatched.name}: {unmatched.reason}")
        held = unmatched.held
    else:
        read.say("a fill in dispute: a repeat of a fill whose content differs from the first")
        held = dispute.fill
    for name, value in json.loads(encode(held)).items():
        read.say(f"field {name}: {_plain(value)}")
    _released(read, account, view, str(seq))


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
    for ref in _refs(halt.get("unstored")):
        read.say(f"capture not stored: {ref}, so a clear is refused until it is stored")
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


def _released(read: _Reader, account: Account, view: View | None, firing: str) -> None:
    if view is None:
        read.say("released: unknown, since the journal could not be read")
        return
    clears = view.clears_after(int(firing)) if firing.isdigit() else view.clears
    try:
        why = ReleaseTest(read.find, account.name, clears).why_held(firing)
    except StoreError as error:
        read.failed(f"release of {firing}", error)
        return
    if why is not None:
        read.say(
            f"released: no, it holds because {why}. Clear it with `ithildin halt clear --account "
            f"{account.name} {firing} --reason <why>`"
        )
        return
    named = [
        (seq, entry)
        for seq, entry in view.persons.items()
        if isinstance(entry, ClearEntry) and entry.firing == firing
    ]
    by = f", by the clear at entry {named[-1][0]}, by {_who(named[-1][1].by)}" if named else ""
    read.say(f"released: yes{by}")


# Small readers and words.


def _entry_time(read: _Reader, account: Account, seq: int, now: datetime) -> str:
    key = journal_entry_key(account.name, seq)
    data = read.get(key, f"entry {seq}")
    if not isinstance(data, bytes):
        return "at an unknown time"
    try:
        return _when(decode(data, JournalEntry).built_at, now)
    except CodecError as error:
        read.failed(f"entry {seq}", error)
        return "at an unknown time"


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
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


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
