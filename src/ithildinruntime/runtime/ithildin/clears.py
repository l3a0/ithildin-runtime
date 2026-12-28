"""`ithildin halt clear` and `ithildin stop clear`: a person's release of a halt or a fired stop.

docs/what-a-person-runs.md's `##### Resume trading` says what each does for a
person. Both write through `Journal.record`, the one way an entry is added, so
the fold refuses before anything is stored what it would halt on.

Each command reads the journal again after another writer takes the number it
tried, and checks its retry key before it appends again, so a command run
twice, or rerun after a crash, journals its entry once. Where there is nothing
to do, it names the entry that already did it and who wrote that entry.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from ithildinruntime.core import (
    RETIRED_STANDS,
    Account,
    BlobMissing,
    BlobStore,
    CapReached,
    CodecError,
    Fill,
    Halt,
    KeyExists,
    ReleaseTest,
    StaleTag,
    StoreError,
    StrategyHalt,
    account_halts_prefix,
    caps_key,
    decode,
    encode,
    find_in,
    is_firing,
    is_retired_firing,
    loss_stop_key,
    newest_match,
    open_firings,
    parse_release_needs_blob,
    release_key,
    run_caps_prefix,
    sha256_of,
)
from ithildinruntime.journal import (
    ClearEntry,
    Journal,
    NumberTaken,
    Owed,
    Record,
    StopClearedEntry,
    StopStoredEntry,
    View,
    orphan_firing,
    owed,
    past_bounds,
    stop_blob,
    verdict_firing,
)

from .release_check import GitHub, Refused, Unreachable, check, is_run

__all__ = ["Tools", "halt_clear", "stop_clear"]

# How many views one command's entries are tried on, since another writer can take each number.
_VIEWS = 8
# A decision's result key, `<deployment>/<run>/<decision>/<stage>`, which names no firing.
_RESULT = re.compile(r"([^/]+)/([0-9]{4}-[0-9]{2}-[0-9]{2})/([0-9]{8}T[0-9]{6}Z)/([^/]+)")
# The name a strategy's hold after an unclean stop starts with, as `runtime/supervisor/hold.py`
# writes it.
_HOLD = "supervisor-unclean_stop-"
_SETUP = "step 7 of `### Set up the shadow environment` in docs/what-a-person-runs.md writes them"


@dataclass(frozen=True)
class Tools:
    """What a command acts with: the account's store, who is running it, GitHub and a clock.

    `sleep` waits a number of seconds, which `switch pull` does before it reads
    the journal for execution's `switch_done`.
    """

    store: BlobStore
    caller: Callable[[], str]
    github: GitHub
    now: Callable[[], datetime]
    writer: str = ""
    sleep: Callable[[float], None] = time.sleep

    def journal(self, account: Account) -> Journal:
        return Journal(self.store, account.name, self.writer or secrets.token_hex(16))


Say = Callable[[str], None]


def halt_clear(tools: Tools, account: Account, given: str, reason: str, say: Say) -> None:
    """Journal a `clear` of one firing that holds `account`, naming why and who.

    It refuses a decision's result key, a firing no list of the account's open
    firings shows, a halt over a capture not yet stored or whose blob it cannot
    read, a clear while the newest run holds a restart cap's record, as `_capped`
    says, the halt of a retired strategy before the supervisor has journaled its own
    clear of it, an account whose hard caps are missing or unreadable, and the hold
    after an unclean stop until the outcome match has run since the hold was written
    and judged past it, as `_matched_past_hold` says. On an account whose caps set
    `release_needs_blob` it writes the owner's release blob first.
    """
    firing = given.strip()
    if (result := _RESULT.fullmatch(firing)) is not None:
        _result(tools, account, firing, result, say)
        return
    if not is_firing(firing):
        raise Refused(
            f"{firing!r} is no halt's id: an account halt's name, <strategy>/<name> for a strategy "
            "halt, or the number of an unmatched entry or a fill in dispute"
        )
    by = _caller(tools)
    journal = tools.journal(account)
    view = _view(journal)
    find = find_in(tools.store.get)
    found = _open(tools, account, view)
    standing = {f.firing: f for f in found if f.firing is not None and not f.confirms}
    strays = [f.key for f in found if f.firing is None]
    if firing not in standing:
        _confirmed(view, firing, {f.firing: f.why for f in found if f.confirms})
        done = _cleared(view, firing)
        if done is not None:
            seq, entry = done
            say(f"nothing to do: {firing} is released, by entry {seq}, a clear by {_who(entry.by)}")
            return
        ids = ", ".join(standing) or "none"
        held = (
            f". {', '.join(str(k) for k in strays)} holds as well, a blob no clear can name. "
            "The owner reads it, and since the bucket refuses every delete in a halts folder, "
            "removing it waits on #11"
            if strays
            else ""
        )
        raise Refused(
            f"no list of {account.name}'s open firings shows {firing}, so a clear of it would "
            "release a halt that takes the name later. Run `ithildin halt clear` only for a firing "
            f"that stands. The firings that stand are: {ids}{held}"
        )
    # This command refuses the first clear of a retired halt, so one that is there is the
    # supervisor's, and what still holds the halt is the owner's release blob, which this command
    # stores. After a clear an older release's tool wrote, the supervisor halts the strategy again.
    if is_retired_firing(firing) and firing not in view.clears:
        strategy = firing.partition("/")[0]
        raise Refused(f"{firing} says {strategy} is retired: {RETIRED_STANDS}")
    _capped(tools, account)
    key = standing[firing].key
    if key is not None:
        _stored_captures(tools.store, key)
    _matched_past_hold(tools, account, view, firing, key)
    caps = _find(find, caps_key(account.name))
    if caps is None:
        raise Refused(
            f"{caps_key(account.name)} is missing, so the release test can release nothing. "
            f"Write the hard caps first: {_SETUP}"
        )
    needs = parse_release_needs_blob(caps, account.name)
    check(tools.store, account, ["clear"], tools.github, tools.now())
    release = _release_blob(tools.store, account, firing, say) if needs else None
    record = ClearEntry(firing, release, reason, by)
    _bounds(record)
    for _ in range(_VIEWS):
        try:
            ack, view = journal.record(view, record, tools.now())
        except NumberTaken:
            view = _view(journal)
            done = _cleared(view, firing, release)
            if done is not None:
                seq, entry = done
                say(f"nothing more to do: entry {seq} already clears it, by {_who(entry.by)}")
                return
            continue
        except Halt as halt:
            raise Refused(f"the journal refuses the clear: {halt.reason}") from None
        except StoreError as error:
            raise _store_said(
                error,
                _unknown("the clear", release),
                _unknown("the clear", release, refused=True),
            ) from None
        say(f"entry {ack.seq} journals the clear of {firing}, by {_who(by)}")
        _after(tools, account, journal, firing, say)
        if any(
            str(one.seq) == firing and isinstance(one.held, Fill) and one.held.qty != 0
            for one in view.unmatched
        ):
            say(moves_none(account.name, firing))
        if any(str(one.seq) == firing for one in view.disputes):
            say(KEEPS_FIRST)
        return
    raise Unreachable(f"other writers took the clear's number {_VIEWS} times in a row")


def _matched_past_hold(
    tools: Tools, account: Account, view: View, firing: str, key: str | None
) -> None:
    """Refuse a clear of the hold after an unclean stop until the outcome match has passed it.

    The clear runs no match of its own, so the match keeps one writer. A hold is
    cleared only once the newest match record ran at or after the time the hold's
    blob says it was written, and has judged past every `decision` entry made by
    then and every `pause` entry of the hold's own run that names the strategy.
    """
    strategy, _, name = firing.partition("/")
    if not name.startswith(_HOLD):
        return
    try:
        data = None if key is None else tools.store.get(key)
        hold = decode(data, StrategyHalt) if data is not None else None
    except StoreError as error:
        raise _store_said(error, f"{firing}'s blob could not be read") from None
    except CodecError as error:
        raise Refused(
            f"{firing}'s blob is no strategy's halt this release reads ({error}), so no run of "
            "the outcome match can be shown to have come after it. Roll forward to the release "
            "that wrote it, or the owner reads it, since removing a blob from a halts folder "
            "waits on #11"
        ) from None
    if hold is None:
        raise Refused(f"{firing} names no blob, so no run of the outcome match can follow it")
    pauses = [
        seq
        for seq, pause in view.pauses.items()
        if strategy in pause.strategies and pause.run == hold.run
    ]
    decided = [seq for seq, entry in view.decisions.items() if entry.decision_at <= hold.halted_at]
    needed = max([0, *pauses, *decided])
    try:
        found = newest_match(tools.store, account.deployment, account.mode, tools.now().date())
    except (StoreError, CodecError) as error:
        raise Unreachable(f"the newest outcome match record could not be read: {error}") from None
    if found is not None and found.ran_at >= hold.halted_at and found.through >= needed:
        return
    reached = (
        "has stored no record"
        if found is None
        else f"last ran at {found.ran_at:%Y-%m-%dT%H:%M}Z, through entry {found.through}"
    )
    waits = (
        f"a run since {hold.halted_at:%Y-%m-%dT%H:%M}Z, when the hold was written, that has "
        f"judged through entry {needed}, past every decision made by then"
        + (f" and the hold's pause at entry {max(pauses)}" if pauses else "")
    )
    raise Refused(
        f"{firing} is a hold the supervisor wrote ({hold.reason}), and the outcome match "
        f"of deployment {account.deployment} {reached}. The clear waits for {waits}, so {strategy} "
        "trades only once each request made before the hold is judged. The match stops below a "
        "request still in flight, an order in doubt, a cancel not settled or a day order whose "
        "decision has an acknowledged order and no stored send result, and below "
        "everything where it could not run, which its own alarm names. Run the clear again "
        "once a later run of the supervisor's match has passed it"
    )


def stop_clear(tools: Tools, account: Account, fired: int, reason: str, say: Say) -> None:
    """Clear the loss stop's firing at entry `fired`, in the four steps 06-runtime.md gives.

    1. Where the blob is a covered firing's, an earlier clear's delete did not
       land, so it deletes that blob on its tag and journals nothing. Where no
       firing stands, it stops there.
    2. It completes the firing that stands as the latch's settle does, through
       the one decision `journal.stop.owed` makes for both, and goes on only
       once the firing has its `stop_stored`.
    3. It journals `stop_cleared`, but only for the firing at entry `fired`,
       the one the person read on the loss stop's page and named. Any other
       firing that stands, such as one this run journaled from a verdict or a
       blob no entry named, one a worker journaled while it ran, or one that
       fired after a clear whose delete did not land, is completed and
       refused, naming its entry and why it fired, so the person reads it and
       runs the command again naming it. An entry journaled after the run
       began is refused too, even where its number is the one named, since
       nobody can have read it.
    4. It deletes the blob with `If-Match` on the tag `stop_stored` names.

    Before it writes anything it checks that every release still running reads
    `stop_cleared`.
    """
    by = _caller(tools)
    journal = tools.journal(account)
    key = loss_stop_key(account.name)
    checked = False
    # The journal's newest entry when the run began. A firing journaled after it, by this run or
    # by anyone racing it, is one the person cannot have read, whatever number they named.
    began: int | None = None
    for _ in range(_VIEWS):
        view = _view(journal)
        if began is None:
            began = view.through.seq
        latch = view.stop
        tag = _tag(tools.store, key)
        standing = latch.standing
        step = owed(latch, tag)
        if step is Owed.NOTHING and standing is None:
            _nothing(view, say)
            return
        if not checked:
            check(tools.store, account, ["stop_cleared"], tools.github, tools.now())
            checked = True
        if step is Owed.VERDICT:
            made = verdict_firing(latch)
            _write(tools, journal, view, made, "the firing of a verdict", say)
            continue
        if step is Owed.ORPHAN:
            made = orphan_firing(lambda: tools.store.get(key), key, account.name, latch.firings)
            _write(tools, journal, view, made, "the firing of a blob no entry names", say)
            continue
        if step is Owed.COVERED:
            if tag is None:
                raise Refused("journal.stop.owed named a covered blob and no tag, which is a fault")
            _delete(tools.store, key, tag, say, "the blob a cleared firing left")
            if standing is None:
                return
            continue
        if standing is None:
            raise Refused(f"journal.stop.owed asked for {step.value} with no firing standing")
        if step is Owed.BLOB:
            data = encode(stop_blob(standing.entry, account.name, standing.seq))
            try:
                tools.store.create(key, data, sha256_of(data))
            except KeyExists:
                continue
            except StoreError as error:
                raise _store_said(
                    error, f"{key} may not have been stored", f"{key} was not stored"
                ) from None
            say(f"stored {key} for the firing at entry {standing.seq}")
            continue
        if step is Owed.STORED:
            if tag is None:
                raise Refused("journal.stop.owed asked for a stop_stored with no tag, a fault")
            _write(tools, journal, view, StopStoredEntry(standing.seq, tag), "its stop_stored", say)
            continue
        if standing.stored is None:
            raise Refused("journal.stop.owed owed nothing to a firing with no stop_stored")
        if standing.seq == fired and fired > began:
            raise Refused(
                f"entry {fired} was journaled after this run began, because "
                f"{standing.entry.reason}, so it is no firing you read. Read why it fired, then "
                f"run `ithildin stop clear --account {account.name} --fired {fired} --reason "
                "<why>` again to clear it"
            )
        if standing.seq != fired:
            raise Refused(
                f"the loss stop's firing that stands is entry {standing.seq}, which fired because "
                f"{standing.entry.reason}, not entry {fired}, which --fired names. Read why it "
                f"fired, then run `ithildin stop clear --account {account.name} --fired "
                f"{standing.seq} --reason <why>` to clear it"
            )
        record = StopClearedEntry(standing.seq, reason, by)
        _bounds(record)
        try:
            ack, _ = journal.record(view, record, tools.now())
        except NumberTaken:
            continue
        except Halt as halt:
            raise Refused(f"the journal refuses the clear: {halt.reason}") from None
        except StoreError as error:
            raise _store_said(
                error, _unknown("the clear", None), "the clear was not journaled"
            ) from None
        said = f"entry {ack.seq} journals the clear of the firing at entry {standing.seq}"
        say(f"{said}, which fired because {standing.entry.reason}, by {_who(by)}")
        _delete(tools.store, key, standing.stored.etag, say, "the stop's blob")
        return
    raise Unreachable(f"other writers took the stop's numbers {_VIEWS} times in a row")


def _nothing(view: View, say: Say) -> None:
    cleared = [(n, e) for n, e in view.persons.items() if isinstance(e, StopClearedEntry)]
    if cleared:
        seq, entry = cleared[-1]
        say(
            f"nothing to do: no loss stop stands, and entry {seq} cleared the last, "
            f"by {_who(entry.by)}"
        )
    else:
        say("nothing to do: no loss stop stands")


def _result(tools: Tools, account: Account, given: str, result: re.Match[str], say: Say) -> None:
    """A result's halt ends with its decision, so name the hold its fault wrote, if any."""
    deployment, _, decision, _ = result.groups()
    if deployment != account.deployment:
        raise Refused(f"{given} names the deployment {deployment}, not {account.deployment}")
    prefix = account_halts_prefix(account.name)
    try:
        keys = tools.store.list(prefix, None)
    except StoreError as error:
        raise Unreachable(f"{prefix} could not be listed: {error.answer}") from None
    named = [
        k.removeprefix(prefix).removesuffix(".json")
        for k in keys
        if re.fullmatch(rf"execution-[^/]+-{decision}-[0-9]+\.json", k.removeprefix(prefix))
    ]
    if named:
        commands = "; ".join(
            f"ithildin halt clear --account {account.name} {n} --reason <why>" for n in named
        )
        raise Refused(
            f"{given} is a decision's result, whose halt ended with its decision. Its fault wrote "
            f"the hold {', '.join(named)}, which holds the account, so clear that: {commands}"
        )
    say(f"nothing to do: {given} is a decision's result, whose halt ended with its decision")


def _open(tools: Tools, account: Account, view: View):
    def keys(prefix: str) -> list[str]:
        try:
            return list(tools.store.list(prefix, None))
        except StoreError as error:
            raise Unreachable(f"{prefix} could not be listed: {error.answer}") from None

    return open_firings(
        keys,
        find_in(tools.store.get),
        account.name,
        view.clears,
        view.entry_clears,
        view.confirmations,
    )


def _confirmed(view: View, firing: str, waiting: Mapping[str | None, str]) -> None:
    """Refuse a clear of an `outside_fill`, or of a fill one brought in, which no clear ends.

    `waiting` holds why each `outside_fill` the owner's blob does not confirm
    still holds the account, by its number.
    """
    if not firing.isdigit():
        return
    seq = int(firing)
    entry = view.brought_in.get(seq, seq)
    if entry not in view.outside_fills:
        return
    said = (
        f"entry {seq} is an outside_fill"
        if entry == seq
        else f"entry {entry}, an outside_fill, brought the fill at entry {seq} into the book"
    )
    why = waiting.get(str(entry))
    raise Refused(
        f"{said}, so there is nothing to clear"
        if why is None
        else f"{said}, and it holds the account because {why}. No clear ends that"
    )


def _cleared(
    view: View, firing: str, release: str | None | bool = False
) -> tuple[int, ClearEntry] | None:
    """The newest `clear` naming `firing`, and the release blob given where that must match."""
    found = [
        (seq, entry)
        for seq, entry in view.persons.items()
        if isinstance(entry, ClearEntry)
        and entry.firing == firing
        and (release is False or entry.release == release)
    ]
    return found[-1] if found else None


def _stored_captures(store: BlobStore, key: str) -> None:
    """Refuse while the halt names a capture not yet stored, as design.md's rule 1 asks.

    Execution's holds (`HoldBlob`) and its absent lease's halt (`AbsentHalt`)
    keep their `HaltRecord` under `halt`, whose `unstored` lists each capture
    by key and SHA-256, and tests/test_ithildin.py writes both types with the
    codec so a renamed field fails there. A strategy halt holds no `halt`. A
    blob that is not a JSON object may name a capture this cannot see, so it
    refuses. Only the key the halt names is looked at, so a capture stored
    since under another attempt's key still refuses, until #11 journals one
    as lost.
    """
    try:
        body = json.loads(store.get(key))
    except BlobMissing:
        return
    except StoreError as error:
        raise _store_said(error, f"{key} could not be read") from None
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise Refused(
            f"{key} is not a JSON object, so whether it names a capture not yet stored cannot be "
            "read. Read it with `aws s3 cp`, and ask the owner"
        )
    halt = body.get("halt")
    unstored = halt.get("unstored") if isinstance(halt, dict) else None
    for ref in unstored or ():
        capture, sha = (
            (ref.get("key"), ref.get("sha256")) if isinstance(ref, dict) else (None, None)
        )
        try:
            stored = store.head(str(capture)).ref.sha256 if capture else None
        except BlobMissing:
            stored = None
        except StoreError as error:
            raise _store_said(error, f"{capture} could not be read") from None
        if stored is None or stored != sha:
            raise Refused(
                f"{key} names a capture not yet stored at {capture}, so the clear is refused until "
                "it is stored, as design.md's `### Rule 1: a write S3 refuses or does not answer` "
                "says"
            )


def _release_blob(store: BlobStore, account: Account, firing: str, say: Say) -> str:
    """Write the owner's release blob for `firing`, or find the same one there, by its SHA-256."""
    data = json.dumps(
        {"account": account.name, "firing": firing}, sort_keys=True, separators=(",", ":")
    ).encode()
    sha = sha256_of(data)
    key = release_key(account.name, sha)
    try:
        store.create(key, data, sha)
    except KeyExists:
        return sha
    except StoreError as error:
        raise _store_said(
            error,
            f"the release blob {key} may not have been stored, and nothing was journaled",
            f"the release blob {key} was not stored, and nothing was journaled",
        ) from None
    say(f"stored the release blob {key}")
    return sha


def _after(tools: Tools, account: Account, journal: Journal, firing: str, say: Say) -> None:
    """Say whether the release test now releases the firing, read from a fresh view."""
    try:
        view = journal.view()
    except (StoreError, Halt):
        say("the journal could not be read again, so whether the firing is released is not known")
        return
    seq = int(firing) if firing.isdigit() else None
    clears = view.clears_after(seq) if seq is not None else view.clears
    why = ReleaseTest(find_in(tools.store.get), account.name, clears).why_held(firing)
    say("the release test releases it" if why is None else f"it still holds: {why}")


def _write(tools: Tools, journal: Journal, view: View, record: Record, what: str, say: Say) -> int:
    """Journal one entry that completes a firing, say so, and give its number, or 0 if taken."""
    try:
        ack, _ = journal.record(view, record, tools.now())
    except NumberTaken:
        return 0
    except Halt as halt:
        raise Refused(f"the journal refuses {what}: {halt.reason}") from None
    except StoreError as error:
        raise _store_said(
            error, f"{what} may not have been journaled", f"{what} was not journaled"
        ) from None
    say(f"entry {ack.seq} journals {what}")
    return ack.seq


def _delete(store: BlobStore, key: str, tag: str, say: Say, what: str) -> None:
    try:
        store.delete_if_match(key, tag)
    except BlobMissing:
        say(f"{what} at {key} is gone already")
        return
    except StaleTag:
        say(
            f"{key} now holds another blob than that firing's, which stays and still stops new "
            "orders. Run the command again, which names the entry to clear"
        )
        return
    except StoreError as error:
        if error.answer.startswith("403"):
            raise Refused(
                f"the clear of the firing this blob held is journaled, but {what} at {key} still "
                "stands, so the gate still "
                f"reads the stop as fired: the store refused this login's delete ({error.answer}). "
                "Run `ithildin stop clear` again under a role that may delete it, today the "
                "owner's. It deletes this blob, and clears no firing but the one --fired names"
            ) from None
        raise _store_said(
            error, f"{what} at {key} may not have been deleted. A rerun deletes it if it stands"
        ) from None
    say(f"deleted {what} at {key}")


def _tag(store: BlobStore, key: str) -> str | None:
    try:
        return store.head(key).etag
    except BlobMissing:
        return None
    except StoreError as error:
        raise _store_said(error, f"{key} could not be read") from None


def _capped(tools: Tools, account: Account) -> None:
    """Refuse a clear while the newest run holds a restart cap's record, naming each component.

    The host's failure handler stores the record, beside the run's halt, when a
    component the order path depends on reaches its restart cap. That component
    stays down until the next morning's start clears its count, or until the
    owner restarts it by hand on the VM, and the command cannot see which. So a
    clear waits for the next session's run, whose start brings it up again, and
    the run's own halt stands for the rest of its session either way. It reads
    the newest run from yesterday on, in UTC, as `halt explain` does, and only up
    to today, so a key written ahead for a later run never hides today's record. A
    record older than that names a run whose cap no session since has met, and
    the next session's start holds what that run left until it runs.
    """
    prefix = f"runs/{account.deployment}/"
    today = tools.now().date().isoformat()
    since = (tools.now() - timedelta(days=1)).date().isoformat()
    try:
        keys = tools.store.list(prefix, f"{prefix}{since}")
    except StoreError as error:
        raise Unreachable(f"{prefix} could not be listed: {error.answer}") from None
    runs = {key.removeprefix(prefix).partition("/")[0] for key in keys}
    newest = max((run for run in runs if is_run(run) and since <= run <= today), default=None)
    if newest is None:
        return
    caps = run_caps_prefix(account.deployment, newest)
    held = sorted(key for key in keys if key.startswith(caps))
    if not held:
        return
    named: list[str] = []
    for key in held:
        try:
            record = decode(tools.store.get(key), CapReached)
        except (BlobMissing, CodecError) as error:
            named.append(f"{key}, which cannot be read ({type(error).__name__})")
            continue
        except StoreError as error:
            raise Unreachable(f"{key} could not be read: {error.answer}") from None
        named.append(
            f"{record.component}, after {record.count} restarts under its cap of {record.cap}, "
            f"whose last exit was: {record.last_exit}"
        )
    raise Refused(
        f"run {newest} holds the restart cap's record of {'; and of '.join(named)}. The "
        "component stays down until the next morning's start clears its count, or until the "
        "owner restarts it by hand on the VM, so a clear now would release trading with it "
        "down. The run's halt stands for the rest of its session anyway. Run the clear once "
        "the next session's start has run, and read `ithildin halt explain` first"
    )


def _find(find: Callable[[str], bytes | None], key: str) -> bytes | None:
    try:
        return find(key)
    except StoreError as error:
        raise Refused(
            f"{key} could not be read ({error.answer}), so the release test can release nothing"
        ) from None


def _view(journal: Journal) -> View:
    try:
        return journal.view()
    except Halt as halt:
        raise Refused(
            f"the journal cannot be read: {halt.reason}. If it holds a kind this checkout does not "
            "read, update the checkout and run the command again"
        ) from None
    except StoreError as error:
        raise _store_said(error, "the journal could not be read") from None


def _caller(tools: Tools) -> str:
    try:
        return tools.caller()
    except Exception as error:
        raise Unreachable(str(error) or type(error).__name__) from None


# What a clear of an unmatched order waits for, since recover halts again on one the broker lists.
ORDER_DONE = ", once the broker no longer lists it as open"
# What a clear of a fill in dispute waits for, since the book keeps the first content.
FIRST_HOLDS = ", once the broker's own record of the fill shows the first content"


def moves_none(account: str, number: str) -> str:
    """What a clear of the unmatched fill at entry `number` leaves to do."""
    return (
        "a clear moves no book. Where recover then halts on a difference this fill explains, bring "
        f"it into a book with {confirm_step(account, number)}"
    )


# What a clear of a fill in dispute leaves to do.
KEEPS_FIRST = (
    "a clear moves no book, which keeps the content first applied. Where the broker's position or "
    "cash follows the other content, the next recover still halts on the difference, until "
    "`ithildin override`, which #11 builds, corrects the book. A clear made by mistake may "
    "not be caught where the two contents differ only in time or order"
)


def confirm_step(account: str, number: str) -> str:
    """The command that brings the unmatched fill at entry `number` into a book, and who runs it."""
    return (
        f"`ithildin fill confirm --account {account} --entries {number} --strategy <strategy> "
        "--source <broker or other> --reason <why>`, which only the owner runs"
    )


def _bounds(record: Record) -> None:
    if past := past_bounds(record):
        raise Refused(f"the entry would be past a bound of its kind: {'; '.join(past)}")


def _unknown(what: str, release: str | None, refused: bool = False) -> str:
    """What an append left: one the store did not answer may be stored, a refused one is not."""
    stored = "" if release is None else f", after the release blob {release} was stored"
    return f"{what} {'was not' if refused else 'may not have been'} journaled{stored}"


def _store_said(error: StoreError, what: str, refused: str | None = None) -> Refused | Unreachable:
    """A store's answer as the tool's own: a refusal by policy, or no answer to run again on.

    `what` says what the call may have left, and `refused` what a refusal
    proves it left, where the two differ. An S3 refusal by policy, 403, answers
    the same on every rerun, so it is a refusal naming who may, and anything
    else may answer on a rerun.
    """
    if error.answer.startswith("403"):
        # Only a write names who may write. A refused read names #11 alone.
        who = (
            ", and on today's buckets the owner's role may write the journal, write a release "
            "blob and delete a stop's blob"
            if refused is not None
            else ""
        )
        return Refused(
            f"{refused or what}: the store refused this login ({error.answer}), and a rerun "
            f"under it gets the same answer. Which role may do what on each bucket is #11's{who}"
        )
    return Unreachable(
        f"{what} ({error.answer}). Run the command again once the store answers. A rerun reads "
        "what is stored first, and journals each entry at most once"
    )


def _who(arn: str) -> str:
    """The caller's ARN without its account number, for a line a person may paste elsewhere."""
    return arn.split(":", 5)[-1] if arn.count(":") >= 5 else arn
