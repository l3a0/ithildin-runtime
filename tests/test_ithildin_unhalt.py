"""`ithildin run unhalt`, runtime/ithildin/unhalts.py, for #989."""

from __future__ import annotations

import io
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest

from ithildinruntime.adapters import HostShell, HostUnreached
from ithildinruntime.core import (
    ACCOUNTS,
    HALTED_RESULT,
    PLAN_FORMAT,
    RUN_RECORD_FORMAT,
    BlobHeader,
    CapReached,
    DecisionResult,
    HaltRecord,
    Mode,
    Plan,
    PlanDecision,
    RunHalt,
    RunStop,
    RunUnhalt,
    RunUnhaltDone,
    StoreUnavailable,
    account,
    decode,
    encode,
    heartbeat_key,
    kill_switch_key,
    plan_key,
    result_key,
    run_cap_key,
    run_halt_key,
    run_stop_key,
)
from ithildinruntime.journal import Journal, RowCancelEntry
from ithildinruntime.runtime import ithildin
from ithildinruntime.runtime.ithildin import unhalts
from ithildinruntime.runtime.ithildin.clears import Tools
from ithildinruntime.runtime.ithildin.release_check import Refused
from ithildinruntime.runtime.units import INSTANCES, WORKERS
from tests.support.journals import (
    BY,
    WRITER,
    Memory,
    add,
    decision,
    opening,
    planned,
    read,
    route,
)

RUN = "2026-12-01"
NOW = datetime(2026, 12, 1, 14, 54, tzinfo=UTC)
FIRST = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
DECISIONS = [FIRST + timedelta(minutes=20 * n) for n in range(4)]
STAGES = ("data", "alpha/drill_rest", "execution/send", "monitoring", "monitoring/replay")
WHY = "the journal cannot be read: ConnectionClosedError"
RELEASE = "sha256:" + "a" * 64
HASHES = {"drill_rest": "0" * 64}
PLACES = sorted(ACCOUNTS.values(), key=lambda a: a.name)


def result(place, at: datetime, stage: str, reason: str | None) -> bytes:
    header = BlobHeader(1, place.deployment, RUN, stage, "deterministic", at, {}, RELEASE, HASHES)
    halt = None if reason is None else HaltRecord(reason, None, (), (), ())
    return encode(DecisionResult(header=header, outputs=(), halt=halt))


class Store(Memory):
    """A store that can drop calls: `drops` maps a method to how many of its next calls fail."""

    def __init__(self) -> None:
        super().__init__()
        self.drops: dict[str, int] = {}
        self.order: list[tuple[str, str]] = []
        self.on_delete: Callable[[str], None] = lambda key: None

    def _drop(self, method: str, key: str) -> None:
        if self.drops.get(method, 0) > 0:
            self.drops[method] -= 1
            raise StoreUnavailable(key, "no answer: ConnectionClosedError")

    def get(self, key):
        self._drop("get", key)
        return super().get(key)

    def head(self, key):
        self._drop("head", key)
        return super().head(key)

    def list(self, prefix, after):
        self._drop("list", prefix)
        return super().list(prefix, after)

    def create(self, key, data, sha256):
        self._drop("create", key)
        self.order.append(("create", key))
        return super().create(key, data, sha256)

    def delete_if_match(self, key, etag):
        self._drop("delete", key)
        self.on_delete(key)
        self.order.append(("delete", key))
        return super().delete_if_match(key, etag)

    def put(self, key: str, data: bytes) -> None:
        self.blobs[key] = data
        self._keys = sorted(self.blobs)


class Vm:
    """The VM: its supervisor's state, and what the restart does to the store."""

    def __init__(self, store: Store, place, state: str = "failed") -> None:
        self.store, self.place, self.state = store, place, state
        self.scripts: list[str] = []
        self.restart: tuple[bool, str] | Exception = (True, "")
        self.halts_again = False
        self.beats = 2
        self.now = NOW

    def run(self, script: str, limit: int) -> tuple[bool, str]:
        self.scripts.append(script)
        if script == unhalts.STATE:
            return True, f"{self.state}\n"
        if isinstance(self.restart, Exception):
            raise self.restart
        if self.restart[0]:
            for n in range(self.beats):
                at = self.now + timedelta(seconds=n + 1)
                self.store.put(heartbeat_key(self.place.deployment, "supervisor", at), b"{}")
            if self.halts_again:
                self.store.put(run_halt_key(self.place.deployment, RUN), halted(self.place, "new"))
        return self.restart


def halted(place, reason: str = WHY) -> bytes:
    at = NOW - timedelta(minutes=30)
    return encode(RunHalt(RUN_RECORD_FORMAT, place.deployment, RUN, reason, at))


def world(place) -> tuple[Store, Vm]:
    """A run the supervisor halted before its first decision, as shadow's on 2026-12-30."""
    store = Store()
    journal = Journal(store, place.name, WRITER)
    journal.record(journal.view(), opening(account=place.name), NOW)
    decisions = tuple(PlanDecision(at, place.strategies) for at in DECISIONS)
    plan = Plan(PLAN_FORMAT, place.deployment, RUN, Mode(place.mode), RELEASE, decisions, ())
    store.put(plan_key(place.deployment, RUN), encode(plan))
    store.put(run_halt_key(place.deployment, RUN), halted(place))
    for at in DECISIONS:
        for stage in STAGES:
            data = result(place, at, stage, HALTED_RESULT + WHY)
            store.put(result_key(place.deployment, RUN, at, stage), data)
        status = result_key(place.deployment, RUN, at, "monitoring").replace("result", "status")
        store.put(status, b"{}")
    store.order.clear()
    return store, Vm(store, place)


def run(place, store: Store, vm: Vm, *more: str, now: datetime = NOW, reason: str = "false halt"):
    vm.now = now
    out, err = io.StringIO(), io.StringIO()
    made = Tools(store, lambda: BY, None, lambda: now, writer=WRITER, sleep=lambda _: None)
    argv = ["run", "unhalt", "--account", place.name, "--reason", reason, *more]
    code = ithildin.main(argv, tools=lambda _: made, hosts=lambda _: vm, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def results_left(place, store: Store) -> set[datetime]:
    keys = {at: [result_key(place.deployment, RUN, at, s) for s in STAGES] for at in DECISIONS}
    return {at for at, named in keys.items() if any(key in store.blobs for key in named)}


@pytest.fixture
def shadow():
    return account("shadow1")


@pytest.mark.parametrize("place", PLACES, ids=lambda p: p.name)
def test_one_command_lifts_the_halt_on_every_account(place) -> None:
    store, vm = world(place)
    before = dict(store.blobs)
    code, out, err = run(place, store, vm)
    assert (code, err) == (ithildin.DONE, "")
    assert run_halt_key(place.deployment, RUN) not in store.blobs
    # Six minutes ahead of the first decision, so every one comes back.
    assert results_left(place, store) == set()
    gone = {key for key in before if key not in store.blobs}
    assert len(gone) == len(DECISIONS) * (len(STAGES) + 1) + 1
    assert vm.scripts == [unhalts.STATE, unhalts.RESTART]
    assert "24 records the halt caused go, of the 4 decisions from 15:00Z to 16:00Z" in out
    assert f"run {RUN} trades again" in out
    (record,) = [k for k in store.blobs if "/unhalts/" in k and "done" not in k]
    made = decode(store.blobs[record], RunUnhalt)
    assert (made.by, made.reason, made.halt.reason) == (BY, "false halt", WHY)
    assert {ref.key for ref in made.removed} == gone
    done = decode(store.blobs[record.replace(".json", ".done.json")], RunUnhaltDone)
    assert done.began_at == made.began_at


def test_the_record_comes_first_and_the_halt_goes_last(shadow) -> None:
    store, vm = world(shadow)
    run(shadow, store, vm)
    assert store.order[0][0] == "create" and "/unhalts/" in store.order[0][1]
    deletes = [key for what, key in store.order if what == "delete"]
    assert deletes[-1] == run_halt_key("shadow", RUN)
    assert store.order[-1][1].endswith(".done.json")


def test_a_decision_under_five_minutes_away_and_one_past_keep_their_halt(shadow) -> None:
    store, vm = world(shadow)
    code, _, _ = run(shadow, store, vm, now=DECISIONS[1] - unhalts.LEAD + timedelta(seconds=1))
    assert code == ithildin.DONE
    assert results_left(shadow, store) == set(DECISIONS[:2])
    store, vm = world(shadow)
    run(shadow, store, vm, now=DECISIONS[1] - unhalts.LEAD)
    assert results_left(shadow, store) == {DECISIONS[0]}


def order_in(store: Store, state: str) -> None:
    """One order of an earlier decision, brought to `state` in the journal."""
    made = Journal(store, "shadow1", WRITER)
    order = planned(1, 10)
    add(made, read())
    add(made, decision(order))
    for record in route(state, order):
        add(made, record)


def _touch(name: str) -> Callable[[Store, Vm], None]:
    def switch(store, vm):
        store.put(kill_switch_key("shadow1"), b"{}")

    def switch_unread(store, vm):
        real = store.head

        def head(key):
            if key == kill_switch_key("shadow1"):
                raise StoreUnavailable(key, "no answer")
            return real(key)

        store.head = head

    def stopped(store, vm):
        store.put(run_stop_key("shadow", RUN), encode(RunStop(1, "shadow", RUN, RELEASE, NOW)))

    def capped(store, vm):
        cap = CapReached(1, "shadow", RUN, "alpha", 4, 3, 0, 2, "it ended", NOW)
        store.put(run_cap_key("shadow", RUN, "alpha"), encode(cap))

    def journal(store, vm):
        (first,) = [k for k in store.blobs if k.startswith("journal/")]
        store.put(first, b"not an entry")

    def doubt(store, vm):
        order_in(store, "InDoubt")

    def cancelling(store, vm):
        order_in(store, "CancelSent")

    def cancelling_by_id(store, vm):
        made = Journal(store, "shadow1", WRITER)
        add(made, read())
        add(made, RowCancelEntry("x9", None, 2, 1, 2))

    def supervisor(store, vm):
        vm.state = "active"

    def real_result(store, vm):
        made = result(account("shadow1"), DECISIONS[2], "data", None)
        store.put(result_key("shadow", RUN, DECISIONS[2], "data"), made)

    def other_halt(store, vm):
        store.put(
            result_key("shadow", RUN, DECISIONS[2], "data"),
            result(account("shadow1"), DECISIONS[2], "data", "the snapshot is short"),
        )

    def page(store, vm):
        store.put(f"runs/shadow/{RUN}/20261201T152000Z/execution/recover/account.json", b"{}")

    return locals()[name]


REFUSALS = {
    "switch": "kill switch of shadow1 is pulled",
    "switch_unread": "could not be read",
    "stopped": "has ended",
    "capped": "restart cap's record",
    "journal": "journal",
    "doubt": "no settled answer",
    "cancelling": "no settled answer",
    "cancelling_by_id": "the broker's x9, cancelled by its id",
    "supervisor": "supervisor's unit on the VM is active",
    "real_result": "are not the halt's",
    "other_halt": "are not the halt's",
    "page": "are not the halt's",
}


@pytest.mark.parametrize("check", [(), ("--check",)], ids=["run", "check"])
@pytest.mark.parametrize("case", REFUSALS)
def test_each_reason_to_refuse_changes_nothing(shadow, case: str, check) -> None:
    store, vm = world(shadow)
    _touch(case)(store, vm)
    store.order.clear()
    before = dict(store.blobs)
    code, _, err = run(shadow, store, vm, *check)
    assert code in (ithildin.REFUSED, ithildin.UNREACHABLE)
    assert REFUSALS[case] in err
    assert store.blobs == before and store.order == []
    assert unhalts.RESTART not in vm.scripts


def test_with_no_decision_left_it_refuses(shadow) -> None:
    store, vm = world(shadow)
    code, _, err = run(shadow, store, vm, now=DECISIONS[-1])
    assert code == ithildin.REFUSED and "no decision left" in err
    assert store.order == []


def test_a_check_says_what_would_go_and_changes_nothing(shadow) -> None:
    store, vm = world(shadow)
    before = dict(store.blobs)
    code, out, _ = run(shadow, store, vm, "--check")
    assert code == ithildin.DONE and "24 records" in out and WHY in out
    assert store.blobs == before and vm.scripts == [unhalts.STATE]


def test_a_run_with_no_halt_is_left_alone(shadow) -> None:
    store, vm = world(shadow)
    del store.blobs[run_halt_key("shadow", RUN)]
    store._keys = sorted(store.blobs)
    code, out, _ = run(shadow, store, vm)
    assert code == ithildin.DONE and "holds no halt" in out
    assert store.order == [] and vm.scripts == []


@pytest.mark.parametrize("method", ["get", "head", "list", "create", "delete"])
def test_two_dropped_calls_in_a_row_stop_nothing(shadow, method: str) -> None:
    store, vm = world(shadow)
    journal = {"get", "list"}
    if method in journal:
        # The journal's own reads are retried by nothing here, so drop the run's first reads.
        real = store._drop

        def drop(what, key):
            if key.startswith("runs/"):
                real(what, key)

        store._drop = drop
    store.drops = {method: 2}
    code, _, err = run(shadow, store, vm)
    assert (code, err) == (ithildin.DONE, "")


@pytest.mark.parametrize("stop", range(0, 25, 4))
def test_a_stop_part_way_through_the_removal_leaves_the_run_halted_and_a_rerun_ends_it(
    shadow, stop: int
) -> None:
    store, vm = world(shadow)
    left = [stop]

    def failing(key: str) -> None:
        left[0] -= 1
        if left[0] < 0:
            raise StoreUnavailable(key, "no answer")

    store.on_delete = failing
    code, _, err = run(shadow, store, vm)
    assert code == ithildin.UNREACHABLE and err
    assert run_halt_key("shadow", RUN) in store.blobs
    assert unhalts.RESTART not in vm.scripts
    store.on_delete = lambda key: None
    code, _, err = run(shadow, store, vm, now=NOW + timedelta(seconds=30))
    assert (code, err) == (ithildin.DONE, "")
    assert results_left(shadow, store) == set()


@pytest.mark.parametrize(
    ("fault", "said"),
    [
        ((False, "ithildin-risk@1.service did not come up"), "risk@1.service did not come up"),
        (HostUnreached("AWS answered X"), "AWS answered X"),
    ],
)
def test_a_failed_restart_says_nothing_watches_and_a_rerun_restarts_alone(
    shadow, fault, said: str
) -> None:
    store, vm = world(shadow)
    vm.restart = fault
    code, _, err = run(shadow, store, vm)
    assert code == ithildin.UNREACHABLE
    assert said in err
    assert "nothing may be watching its orders" in err and "ithildin switch pull" in err
    assert not [k for k in store.blobs if k.endswith(".done.json")]
    # A switch pulled meanwhile must not keep the supervisor down.
    store.put(kill_switch_key("shadow1"), b"{}")
    vm.restart, vm.scripts = (True, ""), []
    store.order.clear()
    code, out, err = run(shadow, store, vm)
    assert (code, err) == (ithildin.DONE, "")
    assert vm.scripts == [unhalts.RESTART]
    assert [what for what, _ in store.order] == ["create"]
    code, out, _ = run(shadow, store, vm)
    assert "holds no halt" in out and vm.scripts == [unhalts.RESTART]


def test_a_supervisor_that_halts_again_or_sends_no_beat_is_no_success(shadow) -> None:
    store, vm = world(shadow)
    vm.halts_again = True
    code, out, err = run(shadow, store, vm)
    assert code == ithildin.REFUSED and "halted the run again: new" in err
    assert "trades again" not in out
    store, vm = world(shadow)
    vm.beats = 1
    code, out, err = run(shadow, store, vm)
    assert code == ithildin.UNREACHABLE and "sent no 2 heartbeats" in err


def test_a_halt_written_again_while_it_runs_is_kept(shadow) -> None:
    store, vm = world(shadow)
    key = run_halt_key("shadow", RUN)

    def swap(deleted: str) -> None:
        if deleted == key:
            store.put(key, halted(shadow, "a real one"))

    store.on_delete = swap
    code, _, err = run(shadow, store, vm)
    assert code == ithildin.REFUSED and "still halted" in err
    assert key in store.blobs and unhalts.RESTART not in vm.scripts


def test_checks_that_ran_until_a_decision_was_near_remove_nothing(shadow) -> None:
    store, vm = world(shadow)
    times = iter([NOW, DECISIONS[0] - timedelta(minutes=2)])
    vm.now = NOW
    made = Tools(store, lambda: BY, None, lambda: next(times), writer=WRITER)
    with pytest.raises(Refused, match="too near"):
        unhalts.run_unhalt(made, lambda: vm, shadow, "false halt", False, lambda _: None)
    assert store.order == []


def test_a_blank_reason_is_a_usage_error(shadow) -> None:
    store, vm = world(shadow)
    assert run(shadow, store, vm, reason=" ")[0] == ithildin.USAGE


def test_the_restart_names_every_worker_unit_and_only_fixed_text() -> None:
    (named,) = re.findall(r"for c in ([a-z ]+); do", unhalts.RESTART)
    (count,) = re.findall(r"for n in ([0-9 ]+); do", unhalts.RESTART)
    assert set(named.split()) == set(WORKERS)
    assert [int(n) for n in count.split()] == list(INSTANCES)


@pytest.mark.parametrize("place", PLACES, ids=lambda p: p.name)
def test_its_vm_session_reaches_its_own_vm_alone(place) -> None:
    statements = json.loads(unhalts.policy(place))["Statement"]
    vm = f"ithildin-{place.environment}-vm"
    assert statements[2]["Condition"] == {"StringEquals": {"ssm:resourceTag/Name": vm}}
    assert statements[1]["Resource"].endswith("::document/AWS-RunShellScript")
    reads = {"autoscaling:DescribeAutoScalingGroups", "ssm:GetCommandInvocation"}
    allowed = {*reads, "ssm:SendCommand"}
    assert statements[3]["Effect"] == "Deny" and set(statements[3]["NotAction"]) == allowed


class Aws:
    """Auto Scaling's and Systems Manager's answers."""

    def __init__(self, vms=("i-1",), answers=()) -> None:
        self.vms, self.answers, self.sent = vms, list(answers), []

    def describe_auto_scaling_groups(self, AutoScalingGroupNames):  # noqa: N803 - AWS's name
        held = [{"InstanceId": vm, "LifecycleState": "InService"} for vm in self.vms]
        held.append({"InstanceId": "i-9", "LifecycleState": "Terminating"})
        return {"AutoScalingGroups": [{"Instances": held}]}

    def send_command(self, **given):
        self.sent.append(given)
        return {"Command": {"CommandId": "c"}}

    def get_command_invocation(self, **given):
        answer = self.answers.pop(0) if self.answers else {"Status": "InProgress"}
        if isinstance(answer, Exception):
            raise answer
        return answer


def shell(aws: Aws) -> HostShell:
    return HostShell(aws, aws, "ithildin-shadow-vm", sleep=lambda _: None)


def test_the_shell_sends_once_and_reads_until_the_script_ends() -> None:
    waits = [{"Status": "Pending"}, ConnectionError("names 123456789012"), {"Status": "InProgress"}]
    aws = Aws(answers=[*waits, {"Status": "Failed", "StandardOutputContent": "said"}])
    assert shell(aws).run("true", 30) == (False, "said")
    (sent,) = aws.sent
    assert sent["InstanceIds"] == ["i-1"] and sent["Parameters"]["commands"] == ["true"]


@pytest.mark.parametrize(
    ("aws", "said"),
    [
        (Aws(vms=()), "0 VMs in service"),
        (Aws(vms=("i-1", "i-2")), "2 VMs in service"),
        (Aws(answers=[{"Status": "TimedOut"}]), "ended TimedOut"),
        (Aws(), "gave no answer in time"),
    ],
)
def test_the_shell_never_takes_an_unknown_answer_for_success(aws: Aws, said: str) -> None:
    with pytest.raises(HostUnreached, match=said):
        shell(aws).run("true", 30)
