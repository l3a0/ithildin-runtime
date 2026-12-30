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
   instance is past its restart limit or came up halted, because its restart
   would undo each. It looks again before the halt goes and before each restart.
2. **It journals a `clear` that names the run's halt**, who lifted it and why,
   then stores a `RunUnhalt` record of what it removes.
3. **It removes only what a halt of the run caused**, and only for decisions at
   least `LEAD` ahead: a stage's result the supervisor halted, or one that is
   another such result's passed on, what monitoring stored of such a decision,
   and the claims on its pages. Any other record there refuses the command.
4. **It starts the supervisor and waits for `BEATS` heartbeats while
   `halt.json` still stands**, so no order goes out unwatched. A run stopped
   part way before this is still halted, and a rerun goes on.
5. **`halt.json` goes last of what is removed.** A restart cap or a supervisor
   that halted the run meanwhile found that halt in its place and stored none of
   its own, so the command looks for each right after and stores the halt again.
6. **It restarts the workers**, which remember a stored result in memory, and
   waits for a beat of each one's own heartbeat file. A `RunUnhaltDone` follows. A rerun
   that finds the halt gone and no such record goes on from the supervisor.

It lifts no kill switch, loss stop, strategy halt or account halt, and names
each that still holds. Its VM session, `policy`, may run a script on the
environment's own VM. What it runs is `STATE`, `START` and `RESTART` below,
which take nothing from a person or from storage.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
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
    ExecutionStart,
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
    execution_instance_prefix,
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
# minutes by hand on 2026-12-30, and a worker not yet restarted skips a decision it remembers. At
# the limits below it takes fifteen, so `_finish` names each decision that came due meanwhile.
LEAD = timedelta(minutes=8)
# What is left of `LEAD` when the first record goes, once the checks have run.
_LEFT = timedelta(minutes=7)
# How many heartbeats show the supervisor up before the halt goes, and how long to wait for them.
# It stores one every 10 seconds, and the runbook gives a start 2 minutes to store its first.
BEATS = 2
_WAIT, _EVERY = 150, 5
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
# One instance of each worker stays up while the other restarts. A unit's start makes its heartbeat
# file anew and its worker touches it, always empty, every few seconds once it serves. So a file
# newer than a marker made after the restart says its worker came up. A restart undoes a stop the
# VM holds, so each unit is judged once more just before its own.
RESTART = f"""\
marker=$(mktemp) || exit 1
trap 'rm -f "$marker"' EXIT
ready() {{
  s=$(timeout 10 python3 /usr/lib/ithildin/ithildin_host.py restart-switch "$1" 2>/dev/null)
  a=$(systemctl show --property=ActiveState --value "$1")
  c=$(systemctl show --property=NRestarts --value "$1")
  [ "$s" = on ] && [ "$a" = active ] || return 1
  case "$1" in ithildin-execution@*) [ "$c" -le {_HALTED_PAST} ] 2>/dev/null || return 1;; esac
}}
for n in {" ".join(str(n) for n in _INSTANCES)}; do
  units=''
  for c in {" ".join(_WORKERS)}; do
    units="$units ithildin-$c@$n.service"
  done
  for u in $units; do
    if ! ready "$u"; then
      echo "$u was left alone: switch ${{s:-unread}}, ${{a:-unread}}, ${{c:-unread}} restarts"
      exit 1
    fi
  done
  systemctl reset-failed $units
  if ! timeout 100 systemctl restart $units; then
    echo "the restart of instance $n of each worker failed"
    exit 1
  fi
  touch "$marker"
  i=0
  for u in $units; do
    until [ "/run/ithildin/beat/${{u%.service}}/heartbeat" -nt "$marker" ] &&
      systemctl is-active --quiet "$u"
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
_STATE_LIMIT, _START_LIMIT, _RESTART_LIMIT = 60, 120, 420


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
        if run_stop_key(deployment, run) in keys or not (begun := _begun(deployment, run, keys)):
            say(f"nothing to do: run {run} of {deployment} holds no halt")
            return
        with _leaving(_no_halt(account)):
            lifting = _unhalt(tools, begun)
            say(
                f"run {run} holds no halt, but its lifting begun at {lifting.began_at:%H:%M}Z did "
                "not end, so a worker may still skip its decisions"
            )
            shell = host()
            _vm_ready(tools, shell, deployment, run, None)
            holding = _standing(tools, account, run)
            if only_check:
                for one in holding:
                    say(f"would still hold: {one}")
                say("without --check this starts the supervisor and restarts the workers")
                return
            by = _caller(tools)
            _halt_where_due(tools, account, run, lifting)
            _watched(tools, shell, deployment)
            _finish(tools, shell, account, run, lifting, by, say)
        for one in holding:
            say(f"still holds: {one}")
        return

    halt, halt_blob = _run_halt(tools, halt_key)
    say(f"run {run} halted at {halt.halted_at:%H:%M}Z: {halt.reason}")
    _run_can_go_on(deployment, run, keys)
    ahead = _ahead(tools, deployment, run, now)
    view = _settled(tools, account)
    holding = _holding(tools, account, run, view)
    owed, others = _owed(tools, prefix, keys, ahead, halt)
    for other in others:
        say(f"the run was halted again since, for another reason: {other}")
    owed += _claims(tools, deployment, run, keys)
    before = _removed_before(tools, deployment, run, keys)
    shell = host()
    _vm_ready(tools, shell, deployment, run, halt.halted_at)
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
    if ahead[0] < tools.now() + _LEFT:
        raise Refused(
            f"the checks took so long that the decision at {ahead[0]:%H:%M}Z is too near. Run the "
            "command again"
        )
    _journal(tools, account, run_halt_firing(halt.halted_at), reason, by, say)
    lifting = RunUnhalt(
        RUN_RECORD_FORMAT,
        deployment,
        run,
        halt,
        tuple(others),
        reason,
        by,
        now,
        (*(BlobRef(b.ref.key, b.ref.sha256) for b in [*owed, halt_blob]), *before),
    )
    _create(tools, unhalt_key(deployment, run, now), encode(lifting))
    with ThreadPoolExecutor(_AT_ONCE) as pool:
        list(pool.map(lambda blob: _remove(tools, blob), owed))
    say(f"removed the {len(owed)} records")
    with _leaving(
        "The run is still halted. Run the command again. Where it ends the same way, follow `Bring "
        "back a supervisor whose heartbeat stopped` in docs/what-a-person-runs.md"
    ):
        _watched(tools, shell, deployment)
        # A unit can have reached its limit, or had its switch turned off, since the first look.
        _vm_ready(tools, shell, deployment, run, halt.halted_at)
    say("started the supervisor, and it beats")
    left = _tried(lambda: tools.store.list(prefix, None), prefix)
    if (why := _halted_since(tools, left, lifting)) is not None:
        raise Refused(
            f"the supervisor halted the run again, for this reason: {why}. The run is still "
            "halted. Run the command again once that cause has ended"
        )
    _remove(tools, halt_blob)
    say(f"removed the run's halt at {halt_key}")
    with _leaving(_no_halt(account)):
        _halt_where_due(tools, account, run, lifting)
        _finish(tools, shell, account, run, lifting, by, say)
    for one in holding:
        say(f"still holds: {one}")


class _HaltedAgain(Refused):
    """The run holds a halt again, so nothing of it is left half lifted."""


@contextmanager
def _leaving(state: str) -> Iterator[None]:
    """Say what stands, and what to run next, in whatever stops the command here."""
    try:
        yield
    except _HaltedAgain:
        raise
    except (Refused, Unreachable) as error:
        raise type(error)(f"{error}. {state}") from None


def _no_halt(account: Account) -> str:
    return (
        "The run holds no halt, and a worker may still skip its decisions. Run the command again "
        "now. Where that fails too, whatever it says, pull the kill switch with `ithildin switch "
        f"pull --account {account.name}`"
    )


def _begun(deployment: str, run: str, keys: Sequence[str]) -> str | None:
    """The record of the newest lifting of the run's halt, where none says it ended."""
    prefix = unhalts_prefix(deployment, run)
    names = sorted(key.removeprefix(prefix) for key in keys if key.startswith(prefix))
    begun = [name.removesuffix(".json") for name in names if not name.endswith(".done.json")]
    if not begun or f"{begun[-1]}.done.json" in names:
        return None
    return f"{prefix}{begun[-1]}.json"


def _removed_before(
    tools: Tools, deployment: str, run: str, keys: Sequence[str]
) -> tuple[BlobRef, ...]:
    """Each result that liftings which did not end removed, and that is still gone.

    The new lifting's record carries them on, so its looks for a second halt and
    for a decision that came due cover them too, and the newest record names what
    each one before it removed. One that stands again is judged like any other.
    """
    if (begun := _begun(deployment, run, keys)) is None:
        return ()
    standing = set(keys)
    return tuple(
        ref
        for ref in _unhalt(tools, begun).removed
        if ref.key not in standing and read_result_key(ref.key) is not None
    )


def _unhalt(tools: Tools, key: str) -> RunUnhalt:
    try:
        return decode(_tried(lambda: tools.store.get(key), key), RunUnhalt)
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
    if pulled := _pulled(tools, account):
        raise Refused(pulled[0])
    view = _view(tools.journal(account))
    if doubts := _doubts(view):
        raise Refused(f"{doubts[0]}. The halt is right while one stands")
    return view


def _pulled(tools: Tools, account: Account) -> list[str]:
    switch = kill_switch_key(account.name)
    try:
        _tried(lambda: tools.store.head(switch), switch, missing=True)
    except BlobMissing:
        return []
    return [
        f"the kill switch of {account.name} is pulled. End its cause and clear it first, with "
        "`ithildin switch clear`"
    ]


def _doubts(view) -> list[str]:
    doubts = [
        f"{order.intent.strategy} {order.intent.client_order_id} ({order.state.value})"
        for order in view.live.values()
        if order.state in DOUBTFUL or order.state is OrderState.CANCEL_SENT
    ]
    doubts += [
        f"the broker's {row.entry.broker_order_id}, cancelled by its id"
        for row in view.pending_rows
    ]
    if not doubts:
        return []
    return [
        f"the journal holds an order or a cancel with no settled answer: {'; '.join(doubts)}. "
        "Settle each at the broker first"
    ]


def _standing(tools: Tools, account: Account, run: str) -> list[str]:
    """What stops an order, or has no settled answer, on a run that holds no halt.

    It refuses nothing, because the halt is gone and each worker still has to
    come back. A look that fails is named instead.
    """
    found: list[str] = []
    for look in (
        lambda: _pulled(tools, account),
        lambda: _doubts(_view(tools.journal(account))),
        lambda: _holding(tools, account, run, _view(tools.journal(account))),
    ):
        try:
            found += look()
        except (Refused, Unreachable) as error:
            found.append(str(error))
    return found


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


def _vm_ready(
    tools: Tools, host: Host, deployment: str, run: str, halted_at: datetime | None
) -> None:
    """Refuse where a restart would undo a stop the VM holds, or the supervisor still halts.

    A restart by hand clears a unit's count of restarts and starts one whose switch is
    off. So each switch must read on, each worker be up, and each execution
    instance be within its limit and on a start that did not come up halted. An
    active supervisor passes where the run holds no halt, or where it stored a
    heartbeat since the halt.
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
    _executions_trade(tools, deployment, run)
    _, state, _ = read[_WATCHER]
    if state in ("inactive", "failed"):
        return
    if state == "active" and halted_at is None:
        return
    if state == "active" and halted_at is not None and _beats(tools, deployment, halted_at):
        return
    raise Refused(
        f"the supervisor's unit on the VM is {state} with no heartbeat since the halt, so it is "
        "still stopping, still starting, or hung. Give it 2 minutes, and run the command again. "
        "Where it says this again, follow `Bring back a supervisor whose heartbeat stopped` in "
        "docs/what-a-person-runs.md"
    )


def _executions_trade(tools: Tools, deployment: str, run: str) -> None:
    for n in _INSTANCES:
        _execution_trades(tools, deployment, run, f"ithildin-execution-{n}")


def _execution_trades(tools: Tools, deployment: str, run: str, instance: str) -> None:
    """Refuse where the instance's newest start came up halted, whatever its unit reads now."""
    prefix = f"{execution_instance_prefix(deployment, run, instance)}starts/"
    starts = _tried(lambda: tools.store.list(prefix, None), prefix)
    if not starts:
        return
    key = max(starts)
    try:
        start = decode(_tried(lambda: tools.store.get(key), key), ExecutionStart)
    except CodecError as error:
        raise Refused(f"{key} is no start this checkout reads ({error})") from None
    if start.halted is not None:
        raise Refused(
            f"{instance} came up halted, because {start.halted}. This command would let it trade, "
            "so follow its page first"
        )


@dataclass(frozen=True)
class _Found:
    """A record under a decision ahead: its blob, and its halt where it is a halted result."""

    blob: StoredBlob
    halt: HaltRecord | None


def _owed(
    tools: Tools, prefix: str, keys: Sequence[str], ahead: Sequence[datetime], halt: RunHalt
) -> tuple[list[StoredBlob], list[str]]:
    """Each blob a halt of the run caused under a decision ahead, and each newer reason.

    Refuses naming one no halt of the run caused. A supervisor that halts the run
    while `halt.json` stands leaves that blob as it is and writes its own reason
    into the results, so each result the supervisor wrote counts, whatever its reason.
    """
    parts = {decision_part(at) for at in ahead}
    under = [key for key in keys if key.removeprefix(prefix).partition("/")[0] in parts]
    with ThreadPoolExecutor(_AT_ONCE) as pool:
        read = pool.map(lambda key: _read(tools, key), under)
        found = dict(zip(under, read, strict=True))
    strays = [
        key
        for key in under
        if not key.removeprefix(prefix).partition("/")[2].startswith("monitoring/")
        and not _caused(key, found)
    ]
    if strays:
        raise Refused(
            f"{len(strays)} records of decisions still ahead are not the halt's: "
            f"{', '.join(strays[:5])}. Nothing was removed. Tell the owner"
        )
    reasons = {one.halt.reason for one in found.values() if one.halt is not None}
    own = {r.removeprefix(HALTED_RESULT) for r in reasons if r.startswith(HALTED_RESULT)}
    return [one.blob for one in found.values()], sorted(own - {halt.reason})


def _read(tools: Tools, key: str) -> _Found:
    blob = _tried(lambda: tools.store.head(key), key)
    if read_result_key(key) is None:
        return _Found(blob, None)
    try:
        result = decode(_tried(lambda: tools.store.get(key), key), DecisionResult)
    except CodecError:
        return _Found(blob, None)
    return _Found(blob, result.halt)


def _caused(key: str, found: Mapping[str, _Found]) -> bool:
    """Whether the result at `key` is a halt of the run, or passes on one of its decision that is.

    A worker that read a halted result before the supervisor reached its own
    stage stored that halt itself, naming the result it read. That result is
    under the same decision, so `_owed` judges it too.
    """
    one = found[key].halt
    if one is None:
        return False
    if one.reason.startswith(HALTED_RESULT):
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


def _beats(tools: Tools, deployment: str, since: datetime) -> int:
    """How many heartbeats the supervisor stored after `since`."""
    prefix = heartbeats_prefix(deployment, _SUPERVISOR)
    after = heartbeat_key(deployment, _SUPERVISOR, since)
    return len(_tried(lambda: tools.store.list(prefix, after), prefix))


def _watched(tools: Tools, host: Host, deployment: str) -> None:
    """Start the supervisor, which does nothing where it is up, and wait for its heartbeats."""
    since = tools.now()
    ended, said = _on(host, START, _START_LIMIT)
    if not ended:
        raise Unreachable(f"the supervisor did not start: {said.strip()}")
    _wait_for(tools, deployment, since, BEATS)


def _wait_for(tools: Tools, deployment: str, since: datetime, beats: int) -> None:
    for _ in range(_WAIT // _EVERY):
        if _beats(tools, deployment, since) >= beats:
            return
        tools.sleep(_EVERY)
    raise Unreachable(f"the supervisor stored no {beats} heartbeats in {_WAIT} s")


def _halt_where_due(tools: Tools, account: Account, run: str, lifting: RunUnhalt) -> None:
    """Halt the run again where something halted it while its first halt still stood.

    A halt that stands is never replaced, so a restart cap or a supervisor that
    halted the run meanwhile stored none of its own. One that comes after this look
    does. Where the look itself fails, the run is halted, since nobody can say.
    """
    try:
        why = _due(tools, account.deployment, run, lifting)
    except (Refused, Unreachable) as error:
        why = f"whether the run was halted meanwhile could not be read ({error})"
    if why is None:
        return
    record = RunHalt(RUN_RECORD_FORMAT, account.deployment, run, why, tools.now())
    key = run_halt_key(account.deployment, run)
    data = encode(record)
    for left in reversed(range(_TRIES)):
        try:
            tools.store.create(key, data, sha256_of(data))
        except KeyExists:
            pass
        except StoreError as error:
            if left:
                tools.sleep(1)
                continue
            raise _unanswered(error, f"{why}, and its halt was not stored") from None
        raise _HaltedAgain(f"{why}, so the run is halted again, at {key}. End that cause first")


def _due(tools: Tools, deployment: str, run: str, lifting: RunUnhalt) -> str | None:
    """Why the run should hold a halt: a restart cap, or a halted result back where one went."""
    prefix = f"runs/{deployment}/{run}/"
    keys = _tried(lambda: tools.store.list(prefix, None), prefix)
    caps = run_caps_prefix(deployment, run)
    if reached := sorted(key for key in keys if key.startswith(caps)):
        names = ", ".join(key.removeprefix(caps).removesuffix(".json") for key in reached)
        return f"{names} reached its restart cap while the run's halt was being lifted"
    return _halted_since(tools, keys, lifting)


def _halted_since(tools: Tools, keys: Sequence[str], lifting: RunUnhalt) -> str | None:
    """Why the supervisor halted the run again since the lifting began, or `None`.

    A halted result says so where the lifting removed one, and under any
    decision the lifting found far enough ahead, since it left none there. The
    first halt may have been cut short before it stored a result to remove.
    """
    removed = {ref.key for ref in lifting.removed}
    # Rounded up to the whole second a decision's key holds, so none too near counts.
    first = lifting.began_at + LEAD + timedelta(seconds=1, microseconds=-1)
    ahead = decision_part(first.replace(microsecond=0))
    for key in keys:
        read = read_result_key(key)
        if read is None or (key not in removed and read[0] < ahead):
            continue
        halt = _read(tools, key).halt
        if halt is not None and halt.reason.startswith(HALTED_RESULT):
            return halt.reason.removeprefix(HALTED_RESULT)
    return None


def _finish(
    tools: Tools, host: Host, account: Account, run: str, lifting: RunUnhalt, by: str, say: Say
) -> None:
    """With the halt gone, see the supervisor beat, restart the workers and record the end."""
    deployment = account.deployment
    halt_key = run_halt_key(deployment, run)
    _wait_for(tools, deployment, tools.now(), 1)
    _not_halted_again(tools, halt_key)
    # One can have come up halted since the last look, which its unit's state does not show.
    _executions_trade(tools, deployment, run)
    ended, said = _on(host, RESTART, _RESTART_LIMIT)
    if not ended:
        raise Unreachable(f"the restart on the VM stopped: {said.strip()}")
    say(f"restarted the {len(_UNITS) - 1} workers, and each one serves")
    _not_halted_again(tools, halt_key)
    say(f"the halt of run {run} is lifted, and its supervisor watches it")
    ended_at = tools.now()
    if late := _came_due(lifting, ended_at):
        say(
            f"came due before every worker was back: {', '.join(late)}. "
            "Read what each stage did with `ithildin status`"
        )
    done = RunUnhaltDone(RUN_RECORD_FORMAT, deployment, run, lifting.began_at, by, ended_at)
    try:
        _create(tools, unhalt_key(deployment, run, lifting.began_at, done=True), encode(done))
    except (Refused, Unreachable) as error:
        # Every step is done, so a rerun would only restart the workers once more.
        say(f"only the record that the lifting ended is missing, and it needs no rerun: {error}")


def _came_due(lifting: RunUnhalt, by: datetime) -> list[str]:
    """The time of each decision whose halted results the lifting removed that is not after `by`."""
    freed = {read[0] for ref in lifting.removed if (read := read_result_key(ref.key)) is not None}
    last = by.strftime("%Y%m%dT%H%M%SZ")
    return [f"{at[9:11]}:{at[11:13]}Z" for at in sorted(freed) if at <= last]


def _not_halted_again(tools: Tools, key: str) -> None:
    if _halted_again(tools, key):
        halt, _ = _run_halt(tools, key)
        raise _HaltedAgain(f"the run is halted again: {halt.reason}")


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
