"""`ithildin run unhalt`: a person's lifting of a run's halt whose cause was false.

docs/what-a-person-runs.md's `###### ithildin run unhalt` says when to run it.
A run's halt lasts its session: `halt.json` stops every new order, and the
supervisor writes a halt as the result of each stage of each decision still to
come, which the workers then skip. So lifting it means removing both.

1. **It checks before it changes anything.** It refuses where the run ended or
   holds a restart cap's record, where the kill switch is pulled or cannot be
   read, where the journal cannot be read or holds an order in doubt or a
   cancel not settled, where the supervisor still runs, and where no decision
   is at least `LEAD` ahead.
2. **It removes only what the halt caused**, and only for decisions at least
   `LEAD` ahead. A stage's result goes only where its reason is the run halt's
   own. What monitoring stored of such a decision goes too, since it was judged
   from those results before the decision came. Any other record there refuses
   the command, because something it does not know wrote it.
3. **A `RunUnhalt` record comes first, and `halt.json` goes last.** So a run
   stopped part way through the removal is still halted, and a rerun goes on.
4. **It starts the supervisor, then restarts the workers**, which remember a
   stored result in memory. A `RunUnhaltDone` follows. A rerun that finds the
   halt gone and no such record does only this step, with no check that could
   refuse it, because a run with no halt and no supervisor has nobody watching
   its orders.
5. **It waits for `BEATS` new heartbeats**, and fails where the supervisor
   halted the run again, naming why.

It lifts no kill switch, loss stop, strategy halt or account halt, and names
each halt of those that still holds. Its VM session, `policy`, may run a script
on the environment's own VM. What it runs is `STATE` and `RESTART` below,
which take nothing from a person or from storage.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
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
    KeyExists,
    OrderState,
    RunHalt,
    RunUnhalt,
    RunUnhaltDone,
    StaleTag,
    StoredBlob,
    StoreError,
    decision_part,
    decode,
    encode,
    heartbeat_key,
    heartbeats_prefix,
    kill_switch_key,
    plan_key,
    read_plan,
    read_result_key,
    run_caps_prefix,
    run_halt_key,
    run_stop_key,
    sha256_of,
    unhalt_key,
    unhalts_prefix,
)
from ithildinruntime.journal import DOUBTFUL

from .clears import Say, Tools, _caller, _open, _view
from .release_check import Refused, Unreachable

__all__ = ["LEAD", "RESTART", "STATE", "Host", "group", "policy", "run_unhalt"]

# How far ahead a decision must be for its halted results to go. The removal and the restarts took
# about two minutes on 2026-12-30, and a worker not yet restarted skips a decision it remembers.
LEAD = timedelta(minutes=5)
# How many heartbeats past the restart show the supervisor up, and how long to wait for them.
BEATS = 2
_WAIT, _EVERY = 180, 5
# Times each store call that is safe to repeat is made, since one dropped connection is common.
_TRIES = 3
_AT_ONCE = 8
_SUPERVISOR = "supervisor"

STATE = "systemctl show --property=ActiveState --value ithildin-supervisor.service"
# Execution comes after the stages that feed it. One instance of each worker stays up while the
# other restarts, and the script stops where one does not come up.
RESTART = """\
systemctl reset-failed ithildin-supervisor.service
systemctl start ithildin-supervisor.service || { echo 'supervisor did not start'; exit 1; }
for n in 1 2; do
  units=''
  for c in data alpha cost portfolio risk execution monitoring; do
    units="$units ithildin-$c@$n.service"
  done
  systemctl reset-failed $units
  timeout 100 systemctl restart $units
  sleep 8
  for u in $units; do
    systemctl is-active --quiet "$u" || { echo "$u did not come up"; exit 1; }
  done
done
systemctl is-active --quiet ithildin-supervisor.service || { echo 'supervisor stopped'; exit 1; }
"""
_STATE_LIMIT, _RESTART_LIMIT = 30, 300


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
    check: bool,
    say: Say,
) -> None:
    """Lift the halt of today's run on `account`, or with `check` say what that would remove."""
    now = tools.now()
    run = now.date().isoformat()
    deployment = account.deployment
    prefix = f"runs/{deployment}/{run}/"
    keys = _tried(lambda: tools.store.list(prefix, None), prefix)
    halt_key = run_halt_key(deployment, run)
    if halt_key not in keys:
        began = _unfinished(tools, deployment, run, keys)
        if began is None:
            say(f"nothing to do: run {run} of {deployment} holds no halt")
            return
        say(
            f"run {run} holds no halt, but its lifting begun at {began:%H:%M}Z did not end, so "
            "nothing may be watching its orders"
        )
        if check:
            say("without --check this starts the supervisor and restarts the workers")
            return
        _finish(tools, host(), account, run, began, _caller(tools), say)
        return

    halt, halt_blob = _run_halt(tools, halt_key)
    say(f"run {run} halted at {halt.halted_at:%H:%M}Z: {halt.reason}")
    _run_can_go_on(deployment, run, keys)
    ahead = _ahead(tools, deployment, run, now)
    view = _settled(tools, account)
    shell = host()
    _supervisor_down(shell)
    owed = _owed(tools, prefix, keys, ahead, halt)
    say(
        f"{len(owed)} records the halt caused go, of the {len(ahead)} decisions from "
        f"{ahead[0]:%H:%M}Z to {ahead[-1]:%H:%M}Z. Each keeps its old version in the bucket"
    )
    if check:
        say("nothing was changed, because of --check")
        return

    by = _caller(tools)
    began_at = tools.now()
    if ahead[0] < began_at + LEAD / 2:
        raise Refused(
            f"the checks took so long that the decision at {ahead[0]:%H:%M}Z is too near. Run the "
            "command again"
        )
    blobs = [*owed, halt_blob]
    record = encode(
        RunUnhalt(
            RUN_RECORD_FORMAT,
            deployment,
            run,
            halt,
            reason,
            by,
            began_at,
            tuple(BlobRef(b.ref.key, b.ref.sha256) for b in blobs),
        )
    )
    _create(tools, unhalt_key(deployment, run, began_at), record)
    with ThreadPoolExecutor(_AT_ONCE) as pool:
        list(pool.map(lambda blob: _remove(tools, blob), owed))
    _remove(tools, halt_blob)
    say(f"removed them, and the run's halt at {halt_key}")
    _finish(tools, shell, account, run, began_at, by, say)
    for one in _open(tools, account, view):
        say(f"still holds: {one.firing or one.key}. `ithildin halt explain` says why")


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


def _supervisor_down(host: Host) -> None:
    ended, said = _on(host, STATE, _STATE_LIMIT)
    state = said.strip()
    if not ended or state not in ("inactive", "failed"):
        raise Refused(
            f"the supervisor's unit on the VM is {state or 'in no state it names'}, and it stops "
            "once it has halted a run. Wait until it has, and run the command again"
        )


def _owed(
    tools: Tools, prefix: str, keys: Sequence[str], ahead: Sequence[datetime], halt: RunHalt
) -> list[StoredBlob]:
    """Each blob the halt caused under a decision ahead, or a refusal naming one it did not."""
    parts = {decision_part(at) for at in ahead}
    under = [key for key in keys if key.removeprefix(prefix).partition("/")[0] in parts]
    with ThreadPoolExecutor(_AT_ONCE) as pool:
        judged = list(pool.map(lambda key: _judged(tools, prefix, key, halt), under))
    strays = [key for key, blob in zip(under, judged, strict=True) if blob is None]
    if strays:
        raise Refused(
            f"{len(strays)} records of decisions still ahead are not the halt's: "
            f"{', '.join(strays[:5])}. Nothing was removed. Tell the owner"
        )
    return [blob for blob in judged if blob is not None]


def _judged(tools: Tools, prefix: str, key: str, halt: RunHalt) -> StoredBlob | None:
    blob = _tried(lambda: tools.store.head(key), key)
    _, _, stage = key.removeprefix(prefix).partition("/")
    if stage.startswith("monitoring/"):
        return blob
    if read_result_key(key) is None:
        return None
    try:
        result = decode(_tried(lambda: tools.store.get(key), key), DecisionResult)
    except CodecError:
        return None
    if result.halt is None or result.halt.reason != f"{HALTED_RESULT}{halt.reason}":
        return None
    return blob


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


def _finish(
    tools: Tools, host: Host, account: Account, run: str, began_at: datetime, by: str, say: Say
) -> None:
    """Start the supervisor, restart the workers, record it, and wait until it beats."""
    unwatched = (
        "The run holds no halt, and nothing may be watching its orders. Run the command again "
        f"now, or pull the kill switch with `ithildin switch pull --account {account.name}`"
    )
    started = tools.now()
    try:
        ended, said = _on(host, RESTART, _RESTART_LIMIT)
    except Unreachable as error:
        raise Unreachable(f"{error}. {unwatched}") from None
    if not ended:
        raise Unreachable(f"the restart on the VM stopped: {said.strip()}. {unwatched}")
    say("started the supervisor and restarted the 14 workers")
    deployment = account.deployment
    prefix = heartbeats_prefix(deployment, _SUPERVISOR)
    after = heartbeat_key(deployment, _SUPERVISOR, started)
    halt_key = run_halt_key(deployment, run)
    for _ in range(_WAIT // _EVERY):
        if _halted_again(tools, halt_key):
            halt, _blob = _run_halt(tools, halt_key)
            raise Refused(f"the supervisor halted the run again: {halt.reason}")
        if len(_tried(lambda: tools.store.list(prefix, after), prefix)) >= BEATS:
            break
        tools.sleep(_EVERY)
    else:
        raise Unreachable(f"the supervisor sent no {BEATS} heartbeats in {_WAIT} s. {unwatched}")
    done = RunUnhaltDone(RUN_RECORD_FORMAT, deployment, run, began_at, by, tools.now())
    _create(tools, unhalt_key(deployment, run, began_at, done=True), encode(done))
    say(f"run {run} trades again: the supervisor beats, and no new halt stands")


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
