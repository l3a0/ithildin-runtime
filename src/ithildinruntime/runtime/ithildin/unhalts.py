"""`ithildin run unhalt`: a person's lifting of a run's halt whose cause was false.

docs/what-a-person-runs.md's `###### ithildin run unhalt` says when to run it.
A run's halt lasts its session: `halt.json` stops every new order, and the
supervisor writes a halt as the result of each stage of each decision still to
come, which the workers then skip. So lifting it means removing both.

1. **It checks before it changes anything.** It refuses where the run ended or
   holds a restart cap's record, where the kill switch is pulled or cannot be
   read, where the journal cannot be read or holds an order in doubt or a
   cancel not settled, where a strategy's halt stands in for the run's, and
   where no decision is at least `LEAD` ahead. On the VM it refuses where a
   component's restart switch is not on, a worker is down, or an execution
   instance is past its restart limit, because its restart would undo each.
2. **It journals a `clear` that names the run's halt**, who lifted it and why,
   then stores a `RunUnhalt` record of what it removes.
3. **It removes only what the halt caused**, and only for decisions at least
   `LEAD` ahead: a stage's result whose reason is the run halt's own, or is
   another such result's passed on, what monitoring stored of such a decision,
   and the claims on its pages. Any other record there refuses the command.
4. **It starts the supervisor and waits for `BEATS` heartbeats while
   `halt.json` still stands**, so no order goes out unwatched. A run stopped
   part way before this is still halted, and a rerun goes on.
5. **`halt.json` goes last of what is removed.** A restart cap reached
   meanwhile found that halt in its place and stored none of its own, so the
   command looks for one right after and stores the halt again.
6. **It restarts the workers**, which remember a stored result in memory, and
   waits for each one's own heartbeat file. A `RunUnhaltDone` follows. A rerun
   that finds the halt gone and no such record goes on from the supervisor.

It lifts no kill switch, loss stop, strategy halt or account halt, and names
each that still holds. Its VM session, `policy`, may run a script on the
environment's own VM. What it runs is `STATE`, `START` and `RESTART` below,
which take nothing from a person or from storage.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from ithildinruntime.adapters import HostUnreached
from ithildinruntime.core import (
    HALTED_RESULT,
    RUN_RECORD_FORMAT,
    Account,
    BlobMissing,
    BlobRef,
    CodecError,
    DecisionResult,
    HaltRecord,
    KeyExists,
    OrderState,
    RunHalt,
    RunUnhalt,
    RunUnhaltDone,
    StaleTag,
    StoredBlob,
    StoreError,
    StrategyHalt,
    caps_key,
    decision_part,
    decode,
    encode,
    find_in,
    heartbeat_key,
    heartbeats_prefix,
    kill_switch_key,
    loss_stop_key,
    pages_prefix,
    parse_release_needs_blob,
    plan_key,
    read_plan,
    read_result_key,
    run_caps_prefix,
    run_halt_firing,
    run_halt_key,
    run_stop_key,
    sha256_of,
    strategies_prefix,
    unhalt_key,
    unhalts_prefix,
)
from ithildinruntime.journal import DOUBTFUL, ClearEntry
from ithildinruntime.journal.entries import REASON_LIMIT

from .clears import Say, Tools, _bounds, _caller, _find, _open, _release_blob, _view, _who, _write
from .release_check import Refused, Unreachable, check

__all__ = ["LEAD", "RESTART", "START", "STATE", "Host", "group", "policy", "run_unhalt"]

# How far ahead a decision must be for its halted results to go. The whole command took about two
# minutes by hand on 2026-12-30 and can take seven, and a worker not yet restarted skips a decision
# it remembers.
LEAD = timedelta(minutes=8)
# What is left of `LEAD` when the first record goes, once the checks have run.
_LEFT = timedelta(minutes=7)
# How many heartbeats show the supervisor up before the halt goes, and how long to wait for them.
# It stores one every 10 seconds.
BEATS = 2
_WAIT, _EVERY = 90, 5
# Times each store call that is safe to repeat is made, since one dropped connection is common.
_TRIES = 3
_AT_ONCE = 8
_SUPERVISOR = "supervisor"
# What the supervisor names a strategy's halt that stands in for a run's halt it could not store.
_IN_PLACE = "supervisor-run_halt-"
# The pages monitoring claims when it judges a session at its last decision.
_CLAIMS = ("report-halt-", "report-figure-", "replay-")

# The worker units as runtime/units.py names them, in the order the restart takes them, and the
# count of restarts past which an execution instance comes up halted. The tool may not import the
# runtime, so a test holds each to the runtime's own.
_WORKERS = ("data", "alpha", "cost", "portfolio", "risk", "execution", "monitoring")
_INSTANCES = (1, 2)
_HALTED_PAST = 3

_WATCHER = "ithildin-supervisor.service"
_BY_COMPONENT = [
    [_WATCHER],
    *([f"ithildin-{component}@{n}.service" for n in _INSTANCES] for component in _WORKERS),
]
_UNITS = [unit for units in _BY_COMPONENT for unit in units]
# One line for each unit: its name, its restart switch, its state and its count of restarts. A
# component has one switch, and reading it takes a second or two of a small VM's time.
STATE = f"""\
rows() {{
  s=$(timeout 40 python3 /usr/lib/ithildin/ithildin_host.py restart-switch "$1" 2>/dev/null)
  for u in "$@"; do
    a=$(systemctl show --property=ActiveState --value "$u")
    n=$(systemctl show --property=NRestarts --value "$u")
    echo "$u ${{s:-unread}} ${{a:-unread}} ${{n:-unread}}"
  done
}}
{chr(10).join(f"rows {' '.join(units)} &" for units in _BY_COMPONENT)}
wait
"""
START = """\
systemctl reset-failed ithildin-supervisor.service
systemctl start ithildin-supervisor.service
"""
# One instance of each worker stays up while the other restarts. A unit's start empties its
# heartbeat file and its worker writes it again once it serves, so the file says it came up.
RESTART = f"""\
for n in {" ".join(str(n) for n in _INSTANCES)}; do
  units=''
  for c in {" ".join(_WORKERS)}; do
    units="$units ithildin-$c@$n.service"
  done
  systemctl reset-failed $units
  timeout 100 systemctl restart $units
  i=0
  for u in $units; do
    until [ -s "/run/ithildin/beat/${{u%.service}}/heartbeat" ] && systemctl is-active --quiet "$u"
    do
      i=$((i+1))
      if [ "$i" -gt 60 ]; then
        echo "$u did not come up: $(systemctl show --property=ActiveState --value "$u")"
        exit 1
      fi
      sleep 1
    done
  done
done
"""
_STATE_LIMIT, _START_LIMIT, _RESTART_LIMIT = 60, 120, 360


class Host(Protocol):
    def run(self, script: str, limit: int) -> tuple[bool, str]: ...


def group(place: Account) -> str:
    """The Auto Scaling group, and the `Name` tag, of the environment's VM."""
    return f"ithildin-{place.environment}-vm"


def policy(place: Account) -> str:
    """The VM session's policy: name the environment's VM, run a script on it, read its answer.

    It cannot limit what the script says, so root on the VM is what this session
    can reach, which is why only this command opens it.
    """
    reads = ["autoscaling:DescribeAutoScalingGroups", "ssm:GetCommandInvocation"]
    send = "ssm:SendCommand"
    document = f"arn:aws:ssm:{place.region}::document/AWS-RunShellScript"
    vms = f"arn:aws:ec2:{place.region}:*:instance/*"
    named = {"StringEquals": {"ssm:resourceTag/Name": group(place)}}
    statements = [
        {"Effect": "Allow", "Action": reads, "Resource": "*"},
        {"Effect": "Allow", "Action": send, "Resource": document},
        {"Effect": "Allow", "Action": send, "Resource": vms, "Condition": named},
        {"Effect": "Deny", "NotAction": [*reads, send], "Resource": "*"},
    ]
    return json.dumps({"Version": "2012-10-17", "Statement": statements})


def run_unhalt(
    tools: Tools,
    host: Callable[[], Host],
    account: Account,
    reason: str,
    only_check: bool,
    say: Say,
) -> None:
    """Lift the halt of today's run on `account`, or say what that would remove."""
    if len(reason) > REASON_LIMIT:
        raise Refused(f"the reason has {len(reason)} characters, more than {REASON_LIMIT}")
    now = tools.now()
    run = now.date().isoformat()
    deployment = account.deployment
    prefix = f"runs/{deployment}/{run}/"
    keys = _tried(lambda: tools.store.list(prefix, None), prefix)
    halt_key = run_halt_key(deployment, run)
    if halt_key not in keys:
        began = _unfinished(tools, deployment, run, keys)
        if began is None or run_stop_key(deployment, run) in keys:
            say(f"nothing to do: run {run} of {deployment} holds no halt")
            return
        say(
            f"run {run} holds no halt, but its lifting begun at {began:%H:%M}Z did not end, so a "
            "worker may still skip its decisions"
        )
        shell = host()
        _vm_ready(tools, shell, deployment, None)
        if only_check:
            say("without --check this starts the supervisor and restarts the workers")
            return
        by = _caller(tools)
        _halt_for_a_cap(tools, account, run)
        _watched(tools, shell, deployment, BEATS, f"The run holds no halt. {_pull(account)}")
        _finish(tools, shell, account, run, began, by, say)
        return

    halt, halt_blob = _run_halt(tools, halt_key)
    say(f"run {run} halted at {halt.halted_at:%H:%M}Z: {halt.reason}")
    _run_can_go_on(deployment, run, keys)
    ahead = _ahead(tools, deployment, run, now)
    view = _settled(tools, account)
    holding = _holding(tools, account, run, view)
    owed = _owed(tools, prefix, keys, ahead, halt)
    owed += _claims(tools, deployment, run, keys)
    shell = host()
    _vm_ready(tools, shell, deployment, halt.halted_at)
    check(tools.store, account, ["clear"], tools.github, tools.now())
    say(
        f"{len(owed)} records the halt caused go, of the {len(ahead)} decisions from "
        f"{ahead[0]:%H:%M}Z to {ahead[-1]:%H:%M}Z. Each keeps its old version in the bucket"
    )
    if only_check:
        for one in holding:
            say(f"would still hold: {one}")
        say("nothing was changed, because of --check")
        return

    by = _caller(tools)
    began_at = tools.now()
    if ahead[0] < began_at + _LEFT:
        raise Refused(
            f"the checks took so long that the decision at {ahead[0]:%H:%M}Z is too near. Run the "
            "command again"
        )
    _journal(tools, account, run_halt_firing(halt.halted_at), reason, by, say)
    record = encode(
        RunUnhalt(
            RUN_RECORD_FORMAT,
            deployment,
            run,
            halt,
            reason,
            by,
            began_at,
            tuple(BlobRef(b.ref.key, b.ref.sha256) for b in [*owed, halt_blob]),
        )
    )
    _create(tools, unhalt_key(deployment, run, began_at), record)
    with ThreadPoolExecutor(_AT_ONCE) as pool:
        list(pool.map(lambda blob: _remove(tools, blob), owed))
    say(f"removed the {len(owed)} records")
    still = "The run is still halted. Run the command again"
    _watched(tools, shell, deployment, BEATS, still)
    say("started the supervisor, and it beats")
    left = set(_tried(lambda: tools.store.list(prefix, None), prefix))
    if back := sorted(blob.ref.key for blob in owed if blob.ref.key in left):
        raise Refused(
            f"{len(back)} of the removed records are back, such as {back[0]}, so the supervisor "
            f"found cause to halt the run again. `ithildin status` shows it. {still}, once that "
            "cause has ended"
        )
    _remove(tools, halt_blob)
    say(f"removed the run's halt at {halt_key}")
    _halt_for_a_cap(tools, account, run)
    _finish(tools, shell, account, run, began_at, by, say)
    for one in holding:
        say(f"still holds: {one}")


def _unfinished(tools: Tools, deployment: str, run: str, keys: Sequence[str]) -> datetime | None:
    """When the newest lifting of the run's halt began, where no record says it ended."""
    prefix = unhalts_prefix(deployment, run)
    names = sorted(key.removeprefix(prefix) for key in keys if key.startswith(prefix))
    begun = [name.removesuffix(".json") for name in names if not name.endswith(".done.json")]
    if not begun or f"{begun[-1]}.done.json" in names:
        return None
    key = f"{prefix}{begun[-1]}.json"
    try:
        return decode(_tried(lambda: tools.store.get(key), key), RunUnhalt).began_at
    except CodecError as error:
        raise Refused(f"{key} is no record this checkout reads ({error})") from None


def _run_halt(tools: Tools, key: str) -> tuple[RunHalt, StoredBlob]:
    # The tag first, so a halt written over it since is refused at the removal rather than lost.
    blob = _tried(lambda: tools.store.head(key), key)
    try:
        return decode(_tried(lambda: tools.store.get(key), key), RunHalt), blob
    except CodecError as error:
        raise Refused(f"{key} is no run's halt this checkout reads ({error})") from None


def _run_can_go_on(deployment: str, run: str, keys: Sequence[str]) -> None:
    if run_stop_key(deployment, run) in keys:
        raise Refused(f"run {run} has ended, since its stop is stored")
    caps = [key for key in keys if key.startswith(run_caps_prefix(deployment, run))]
    if caps:
        raise Refused(
            f"run {run} holds a restart cap's record at {', '.join(caps)}, so a component went "
            "down more often than its cap allows. That halt is not false. Read `ithildin halt "
            "explain` first"
        )


def _ahead(tools: Tools, deployment: str, run: str, now: datetime) -> list[datetime]:
    """The run's decisions far enough ahead to come back, earliest first."""
    key = plan_key(deployment, run)
    try:
        plan = read_plan(_tried(lambda: tools.store.get(key), key))
    except CodecError as error:
        raise Refused(f"{key} is no plan this checkout reads ({error})") from None
    ahead = sorted({one.at for one in plan.decisions if one.at >= now + LEAD})
    if not ahead:
        raise Refused(
            f"run {run} has no decision left that is {LEAD.seconds // 60} minutes ahead, so "
            "lifting its halt would trade nothing. The next session starts its own run"
        )
    return ahead


def _settled(tools: Tools, account: Account):
    """The journal's view, once no order is in doubt, no cancel unsettled and no switch pulled."""
    switch = kill_switch_key(account.name)
    try:
        _tried(lambda: tools.store.head(switch), switch, missing=True)
    except BlobMissing:
        pass
    else:
        raise Refused(
            f"the kill switch of {account.name} is pulled. End its cause and clear it first, with "
            "`ithildin switch clear`"
        )
    view = _view(tools.journal(account))
    doubts = [
        f"{order.intent.strategy} {order.intent.client_order_id} ({order.state.value})"
        for order in view.live.values()
        if order.state in DOUBTFUL or order.state is OrderState.CANCEL_SENT
    ]
    doubts += [
        f"the broker's {row.entry.broker_order_id}, cancelled by its id"
        for row in view.pending_rows
    ]
    if doubts:
        raise Refused(
            f"the journal holds an order or a cancel with no settled answer: {'; '.join(doubts)}. "
            "The halt is right while one stands. Settle each at the broker first"
        )
    return view


def _holding(tools: Tools, account: Account, run: str, view) -> list[str]:
    """What stops an order once the run's halt is gone, each with what ends it.

    It refuses where a strategy's halt stands in for this run's, because the
    supervisor's next start halts the run again from it, whatever clears it.
    """
    prefix = strategies_prefix(account.name)
    keys = _tried(lambda: tools.store.list(prefix, None), prefix)
    for key in keys:
        if f"/halts/{_IN_PLACE}" not in key:
            continue
        try:
            stands = decode(_tried(lambda key=key: tools.store.get(key), key), StrategyHalt)
        except CodecError as error:
            raise Refused(f"{key} is no strategy's halt this checkout reads ({error})") from None
        if stands.run == run:
            raise Refused(
                f"{key} stands in for the run's halt, which the store once refused, so the "
                "supervisor would halt the run again from it. The next session starts its own run"
            )
    held = [
        f"{one.firing or one.key}. `ithildin halt explain` says why"
        for one in _open(tools, account, view)
    ]
    held += [
        f"{key.removeprefix(prefix).removesuffix('/off.json')} is switched off, until "
        "`ithildin strategy on`"
        for key in keys
        if key.endswith("/off.json")
    ]
    stop = loss_stop_key(account.name)
    try:
        _tried(lambda: tools.store.head(stop), stop, missing=True)
    except BlobMissing:
        return held
    return [*held, f"the loss stop at {stop}, until `ithildin stop clear`"]


def _vm_ready(tools: Tools, host: Host, deployment: str, halted_at: datetime | None) -> None:
    """Refuse where a restart would undo a stop the VM holds, or the supervisor still halts.

    A restart by hand clears a unit's count of restarts and starts one whose switch is
    off. So each switch must read on, each worker be up, and each execution
    instance be within its limit. An active supervisor passes where the run
    holds no halt, or where it stored a heartbeat since the halt.
    """
    ended, said = _on(host, STATE, _STATE_LIMIT)
    rows = [line.split() for line in said.splitlines()]
    read = {row[0]: row[1:] for row in rows if len(row) == 4}
    if not ended or set(read) != set(_UNITS):
        raise Unreachable("the VM did not give the state of each unit. Run the command again")
    for unit in _UNITS:
        switch, state, count = read[unit]
        if switch != "on":
            raise Refused(
                f"the restart switch of {unit} reads {switch}, and this command would start it "
                "all the same. Find out who turned it off and why, and turn it on first"
            )
        if unit == _WATCHER:
            continue
        if state != "active":
            raise Refused(
                f"{unit} is {state}, not active, and this command would restart it whatever took "
                "it down. Read its journal and follow its page first"
            )
        execution = unit.startswith("ithildin-execution@")
        if execution and (not count.isdigit() or int(count) > _HALTED_PAST):
            raise Refused(
                f"{unit} counts {count} restarts, past its limit of {_HALTED_PAST}, so it "
                "came up halted, and a restart would let it trade. Follow its page first"
            )
    _, state, _ = read[_WATCHER]
    if state in ("inactive", "failed"):
        return
    if state == "active" and halted_at is None:
        return
    if state == "active" and halted_at is not None and _beats(tools, deployment, halted_at):
        return
    raise Refused(
        f"the supervisor's unit on the VM is {state}, and it stops once it has halted a run. Wait "
        "until it has, and run the command again"
    )


@dataclass(frozen=True)
class _Found:
    """A record under a decision ahead: its blob, and its halt where it is a halted result."""

    blob: StoredBlob
    halt: HaltRecord | None


def _owed(
    tools: Tools, prefix: str, keys: Sequence[str], ahead: Sequence[datetime], halt: RunHalt
) -> list[StoredBlob]:
    """Each blob the halt caused under a decision ahead, or a refusal naming one it did not."""
    parts = {decision_part(at) for at in ahead}
    under = [key for key in keys if key.removeprefix(prefix).partition("/")[0] in parts]
    with ThreadPoolExecutor(_AT_ONCE) as pool:
        read = pool.map(lambda key: _read(tools, key), under)
        found = dict(zip(under, read, strict=True))
    own = f"{HALTED_RESULT}{halt.reason}"
    strays = [
        key
        for key in under
        if not key.removeprefix(prefix).partition("/")[2].startswith("monitoring/")
        and not _caused(key, found, own)
    ]
    if strays:
        raise Refused(
            f"{len(strays)} records of decisions still ahead are not the halt's: "
            f"{', '.join(strays[:5])}. Nothing was removed. Tell the owner"
        )
    return [one.blob for one in found.values()]


def _read(tools: Tools, key: str) -> _Found:
    blob = _tried(lambda: tools.store.head(key), key)
    if read_result_key(key) is None:
        return _Found(blob, None)
    try:
        result = decode(_tried(lambda: tools.store.get(key), key), DecisionResult)
    except CodecError:
        return _Found(blob, None)
    return _Found(blob, result.halt)


def _caused(key: str, found: Mapping[str, _Found], own: str) -> bool:
    """Whether the result at `key` is the run's halt, or passes on one of its decision that is.

    A worker that read a halted result before the supervisor reached its own
    stage stored that halt itself, naming the result it read. That result is
    under the same decision, so `_owed` judges it too.
    """
    one = found[key].halt
    if one is None:
        return False
    if one.reason == own:
        return True
    cause = one.cause
    if cause is None or (read := found.get(cause.key)) is None or read.halt is None:
        return False
    here, there = read_result_key(key), read_result_key(cause.key)
    return (
        here is not None
        and there is not None
        and here[0] == there[0]
        and read.blob.ref.sha256 == cause.sha256
        and one.reason == f"{cause.key} holds a halt: {read.halt.reason}"
    )


def _claims(tools: Tools, deployment: str, run: str, keys: Sequence[str]) -> list[StoredBlob]:
    """Each claim on a page about the session as a whole.

    Monitoring judges a session at its last decision, which is still ahead, so
    each came from the halted results, and would keep the real page from going.
    """
    prefix = pages_prefix(deployment, run)
    claimed = [k for k in keys if k.startswith(prefix) and k[len(prefix) :].startswith(_CLAIMS)]
    return [_tried(lambda key=key: tools.store.head(key), key) for key in claimed]


def _journal(tools: Tools, account: Account, firing: str, reason: str, by: str, say: Say) -> None:
    """Journal the `clear` of the run's halt, unless an earlier run of the command did."""
    journal = tools.journal(account)
    view = _view(journal)
    if firing in view.clears:
        return
    caps = _find(find_in(tools.store.get), caps_key(account.name))
    if caps is None:
        raise Refused(f"{caps_key(account.name)} is missing, so no clear can be judged")
    needs = parse_release_needs_blob(caps, account.name)
    release = _release_blob(tools.store, account, firing, say) if needs else None
    record = ClearEntry(firing, release, reason, by)
    _bounds(record)
    for _ in range(_TRIES):
        if _write(tools, journal, view, record, f"the clear of {firing}, by {_who(by)}", say):
            return
        view = _view(journal)
        if firing in view.clears:
            return
    raise Unreachable(
        f"other writers took the clear's number {_TRIES} times in a row. Nothing was removed. Run "
        "the command again"
    )


def _create(tools: Tools, key: str, data: bytes) -> None:
    for left in reversed(range(_TRIES)):
        try:
            tools.store.create(key, data, sha256_of(data))
            return
        except KeyExists:
            if _tried(lambda: tools.store.get(key), key) == data:
                return
            raise Refused(f"{key} already holds another record. Run the command again") from None
        except StoreError as error:
            if not left:
                raise _unanswered(error, f"{key} may not have been written") from None
            tools.sleep(1)


def _remove(tools: Tools, blob: StoredBlob) -> None:
    key = blob.ref.key
    for left in reversed(range(_TRIES)):
        try:
            tools.store.delete_if_match(key, blob.etag)
            return
        except BlobMissing:
            # An earlier try whose answer was lost, or an earlier run of the command.
            return
        except StaleTag:
            raise Refused(
                f"{key} changed since it was read, so it stays and the run is still halted. Run "
                "the command again"
            ) from None
        except StoreError as error:
            if not left:
                raise _unanswered(
                    error,
                    f"{key} may still stand",
                ) from None
            tools.sleep(1)


def _pull(account: Account) -> str:
    return (
        "Run the command again now. Where it cannot end, pull the kill switch with `ithildin "
        f"switch pull --account {account.name}`"
    )


def _beats(tools: Tools, deployment: str, since: datetime) -> int:
    """How many heartbeats the supervisor stored after `since`."""
    prefix = heartbeats_prefix(deployment, _SUPERVISOR)
    after = heartbeat_key(deployment, _SUPERVISOR, since)
    return len(_tried(lambda: tools.store.list(prefix, after), prefix))


def _watched(tools: Tools, host: Host, deployment: str, beats: int, state: str) -> None:
    """Start the supervisor, which does nothing where it is up, and wait for its heartbeats."""
    since = tools.now()
    try:
        ended, said = _on(host, START, _START_LIMIT)
    except Unreachable as error:
        raise Unreachable(f"{error}. {state}") from None
    if not ended:
        raise Unreachable(f"the supervisor did not start: {said.strip()}. {state}")
    _wait_for(tools, deployment, since, beats, state)


def _wait_for(tools: Tools, deployment: str, since: datetime, beats: int, state: str) -> None:
    for _ in range(_WAIT // _EVERY):
        if _beats(tools, deployment, since) >= beats:
            return
        tools.sleep(_EVERY)
    raise Unreachable(f"the supervisor stored no {beats} heartbeats in {_WAIT} s. {state}")


def _halt_for_a_cap(tools: Tools, account: Account, run: str) -> None:
    """Halt the run again where a restart cap was reached while it was being lifted.

    The host stores a cap's record and then the run's halt, and leaves one that
    stands. So a cap that came before the halt went stored none, and one that
    comes after this look stores its own.
    """
    prefix = run_caps_prefix(account.deployment, run)
    caps = _tried(lambda: tools.store.list(prefix, None), prefix)
    if not caps:
        return
    names = ", ".join(key.removeprefix(prefix).removesuffix(".json") for key in caps)
    why = f"{names} reached its restart cap while the run's halt was being lifted"
    record = RunHalt(RUN_RECORD_FORMAT, account.deployment, run, why, tools.now())
    key = run_halt_key(account.deployment, run)
    for left in reversed(range(_TRIES)):
        data = encode(record)
        try:
            tools.store.create(key, data, sha256_of(data))
        except KeyExists:
            pass
        except StoreError as error:
            if left:
                tools.sleep(1)
                continue
            raise _unanswered(
                error, f"{why}, and its halt was not stored. {_pull(account)}"
            ) from None
        raise Refused(f"{why}, so the run is halted again, at {key}. Follow that cap's page")


def _finish(
    tools: Tools, host: Host, account: Account, run: str, began_at: datetime, by: str, say: Say
) -> None:
    """With the halt gone, see the supervisor beat, restart the workers and record the end."""
    deployment = account.deployment
    halt_key = run_halt_key(deployment, run)
    state = f"The run holds no halt, and a worker may still skip its decisions. {_pull(account)}"
    _wait_for(tools, deployment, tools.now(), 1, state)
    _not_halted_again(tools, halt_key)
    try:
        ended, said = _on(host, RESTART, _RESTART_LIMIT)
    except Unreachable as error:
        raise Unreachable(f"{error}. {state}") from None
    if not ended:
        raise Unreachable(f"the restart on the VM stopped: {said.strip()}. {state}")
    say(f"restarted the {len(_UNITS) - 1} workers, and each one serves")
    _not_halted_again(tools, halt_key)
    say(f"the halt of run {run} is lifted, and its supervisor watches it")
    done = RunUnhaltDone(RUN_RECORD_FORMAT, deployment, run, began_at, by, tools.now())
    try:
        _create(tools, unhalt_key(deployment, run, began_at, done=True), encode(done))
    except (Refused, Unreachable) as error:
        # Every step is done, so a rerun would only restart the workers once more.
        say(f"only the record that the lifting ended is missing, and it needs no rerun: {error}")


def _not_halted_again(tools: Tools, key: str) -> None:
    if _halted_again(tools, key):
        halt, _ = _run_halt(tools, key)
        raise Refused(f"the run is halted again: {halt.reason}")


def _halted_again(tools: Tools, key: str) -> bool:
    try:
        _tried(lambda: tools.store.head(key), key, missing=True)
    except BlobMissing:
        return False
    return True


def _on(host: Host, script: str, limit: int) -> tuple[bool, str]:
    try:
        return host.run(script, limit)
    except HostUnreached as error:
        raise Unreachable(str(error)) from None


def _tried[T](call: Callable[[], T], key: str, missing: bool = False) -> T:
    """What a read answers within `_TRIES` tries. `missing` lets `BlobMissing` through."""
    tries = _TRIES
    while True:
        tries -= 1
        try:
            return call()
        except BlobMissing:
            if missing:
                raise
            raise Refused(f"{key} is gone since the run was listed, or was never stored") from None
        except StoreError as error:
            if not tries:
                raise _unanswered(error, f"{key} could not be read") from None


def _unanswered(error: StoreError, what: str) -> Refused | Unreachable:
    if error.answer.startswith("403"):
        return Refused(
            f"{what}: the store refused this login ({error.answer}). Only the owner's role may "
            "remove a run's records"
        )
    return Unreachable(f"{what} ({error.answer}). Run the command again once the store answers")
