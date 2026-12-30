"""`ithildin run unhalt`, runtime/ithildin/unhalts.py, for #989."""

from __future__ import annotations

import io
import json
import re
import subprocess
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from ithildinruntime.adapters import HostShell, HostUnreached
from ithildinruntime.core import (
    ACCOUNTS,
    HALTED_RESULT,
    PLAN_FORMAT,
    RUN_RECORD_FORMAT,
    BlobHeader,
    BlobRef,
    CapReached,
    DecisionResult,
    ExecutionStart,
    HaltRecord,
    Mode,
    Plan,
    PlanDecision,
    RunHalt,
    RunStop,
    RunUnhalt,
    RunUnhaltDone,
    StoreUnavailable,
    StrategyHalt,
    account,
    caps_key,
    decode,
    encode,
    execution_start_key,
    heartbeat_key,
    heartbeats_prefix,
    kill_switch_key,
    loss_stop_key,
    off_switch_key,
    page_claim_key,
    plan_key,
    release_key,
    release_pin_key,
    result_key,
    run_cap_key,
    run_halt_firing,
    run_halt_key,
    run_stop_key,
    sha256_of,
    strategy_halt_key,
    unhalts_prefix,
)
from ithildinruntime.journal import ClearEntry, Journal, RowCancelEntry
from ithildinruntime.runtime import ithildin
from ithildinruntime.runtime.ithildin import unhalts
from ithildinruntime.runtime.ithildin.clears import Tools
from ithildinruntime.runtime.ithildin.release_check import Refused
from ithildinruntime.runtime.supervisor import RUN_HALT_CAUSE
from ithildinruntime.runtime.supervisor.hold import COMPONENT
from ithildinruntime.runtime.units import EXECUTION_HALTED_PAST, INSTANCES, WORKERS
from tests import test_supervisor as supervisors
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
from tests.test_ithildin import Hub, caps, released

RUN = "2026-12-01"
# A real clock's reading, which holds a fraction of a second.
NOW = datetime(2026, 12, 1, 14, 50, 0, 123456, tzinfo=UTC)
FIRST = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
DECISIONS = [FIRST + timedelta(minutes=20 * n) for n in range(4)]
STAGES = ("data", "alpha/drill_rest", "execution/send", "monitoring", "monitoring/replay")
WHY = "the journal cannot be read: ConnectionClosedError"
RELEASE = "sha256:" + "a" * 64
HASHES = {"drill_rest": "0" * 64}
PLACES = sorted(ACCOUNTS.values(), key=lambda a: a.name)
SUPERVISOR = "ithildin-supervisor.service"
UNITS = [SUPERVISOR, *(f"ithildin-{c}@{n}.service" for c in WORKERS for n in INSTANCES)]


CLEARED = "supervisor-run_halt-20261201T142400Z-1"
ALL = [unhalts.STATE, unhalts.START, unhalts.STATE, unhalts.RESTART]
# A rerun that finds the halt gone, whose units the restart script judges once more.
AGAIN = [unhalts.STATE, unhalts.START, unhalts.RESTART]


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
        # Keys whose next create or delete lands, with its answer lost.
        self.lost: set[str] = set()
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
        made = super().create(key, data, sha256)
        self._lose(key)
        return made

    def delete_if_match(self, key, etag):
        self._drop("delete", key)
        self.on_delete(key)
        self.order.append(("delete", key))
        super().delete_if_match(key, etag)
        self._lose(key)

    def _lose(self, key: str) -> None:
        for name in [name for name in self.lost if name in key]:
            self.lost.remove(name)
            raise StoreUnavailable(key, "no answer: ReadTimeoutError")

    def put(self, key: str, data: bytes) -> None:
        self.blobs[key] = data
        self._keys = sorted(self.blobs)


class Vm:
    """The VM: its units, and what starting the supervisor and the workers does to the store."""

    def __init__(self, store: Store, place, state: str = "failed") -> None:
        self.store, self.place, self.state = store, place, state
        self.scripts: list[str] = []
        self.switch: dict[str, str] = {}
        self.units: dict[str, str] = {}
        self.restarts: dict[str, str] = {}
        self.start: tuple[bool, str] | Exception = (True, "")
        self.restart: tuple[bool, str] | Exception = (True, "")
        self.on_start: Callable[[], None] = lambda: None
        self.on_restart: Callable[[], None] = lambda: None
        self.state_takes = timedelta()
        self.beats = True
        self.now = NOW

    def clock(self) -> datetime:
        """The time, which moves on between two reads as a real clock's does."""
        read, self.now = self.now, self.now + timedelta(milliseconds=1)
        return read

    def sleep(self, seconds: float) -> None:
        """Time passes, and a supervisor that is up stores a heartbeat each time it does."""
        self.now += timedelta(seconds=seconds)
        if self.state == "active" and self.beats:
            self.store.put(heartbeat_key(self.place.deployment, "supervisor", self.now), b"{}")

    def row(self, unit: str) -> str:
        state = self.state if unit == SUPERVISOR else self.units.get(unit, "active")
        return f"{unit} {self.switch.get(unit, 'on')} {state} {self.restarts.get(unit, '0')}"

    def run(self, script: str, limit: int) -> tuple[bool, str]:
        self.scripts.append(script)
        if script == unhalts.STATE:
            self.now += self.state_takes
            return True, "".join(f"{self.row(unit)}\n" for unit in reversed(UNITS))
        made = self.start if script == unhalts.START else self.restart
        if isinstance(made, Exception):
            raise made
        if made[0] and script == unhalts.START:
            self.state = "active"
            self.on_start()
        if made[0] and script == unhalts.RESTART:
            self.on_restart()
        return made


def halted(place, reason: str = WHY) -> bytes:
    at = NOW - timedelta(minutes=26)
    return encode(RunHalt(RUN_RECORD_FORMAT, place.deployment, RUN, reason, at))


def world(place) -> tuple[Store, Vm]:
    """A run the supervisor halted before its first decision, as shadow's on 2026-12-30."""
    store = Store()
    journal = Journal(store, place.name, WRITER)
    journal.record(journal.view(), opening(account=place.name), NOW)
    released(store)
    store.put(caps_key(place.name), caps(name=place.name))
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
    # The supervisor beat until it halted the run, so these say nothing of its next start.
    for n in range(5):
        at = NOW - timedelta(minutes=27, seconds=10 * n)
        store.put(heartbeat_key(place.deployment, "supervisor", at), b"{}")
    store.order.clear()
    return store, Vm(store, place)


def run(place, store: Store, vm: Vm, *more: str, now: datetime = NOW, reason: str = "false halt"):
    vm.now = now
    out, err = io.StringIO(), io.StringIO()
    made = Tools(store, lambda: BY, Hub(), vm.clock, writer=WRITER, sleep=vm.sleep)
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
    assert results_left(place, store) == set()
    gone = {key for key in before if key not in store.blobs}
    assert len(gone) == len(DECISIONS) * (len(STAGES) + 1) + 1
    assert vm.scripts == ALL
    assert "24 records the halt caused go, of the 4 decisions from 15:00Z to 16:00Z" in out
    assert f"the halt of run {RUN} is lifted, and its supervisor watches it" in out
    (record,) = [k for k in store.blobs if "/unhalts/" in k and "done" not in k]
    made = decode(store.blobs[record], RunUnhalt)
    assert (made.by, made.reason, made.halt.reason) == (BY, "false halt", WHY)
    assert {(ref.key, ref.sha256) for ref in made.removed} == {
        (key, sha256_of(before[key])) for key in gone
    }
    done = decode(store.blobs[record.replace(".json", ".done.json")], RunUnhaltDone)
    assert done.began_at == made.began_at
    entries = Journal(store, place.name, WRITER).view().persons.values()
    assert list(entries) == [ClearEntry(CLEARED, None, "false halt", BY)]


def test_the_record_comes_first_and_the_halt_goes_last(shadow) -> None:
    store, vm = world(shadow)
    halt = run_halt_key("shadow", RUN)
    seen: list[tuple[str, bool, int]] = []
    vm.on_start = lambda: seen.append(("start", halt in store.blobs, len(store.order)))
    vm.on_restart = lambda: seen.append(("restart", halt in store.blobs, len(store.order)))
    beats: list[int] = []

    def beating(key: str) -> None:
        if key == halt:
            beats.append(sum(k.startswith("heartbeats/") for k in store.blobs) - 5)

    store.on_delete = beating
    run(shadow, store, vm)
    assert store.order[0][0] == "create" and store.order[0][1].startswith("journal/")
    assert store.order[1][0] == "create" and "/unhalts/" in store.order[1][1]
    deletes = [key for what, key in store.order if what == "delete"]
    assert deletes[-1] == halt and len(deletes) == 25
    # The supervisor starts once the results are gone, beats twice, and then the halt goes.
    assert seen == [("start", True, 26), ("restart", False, 27)]
    assert beats == [2]
    assert store.order[-1][1].endswith(".done.json")


def test_a_decision_under_eight_minutes_away_and_one_past_keep_their_halt(shadow) -> None:
    store, vm = world(shadow)
    code, _, _ = run(shadow, store, vm, now=DECISIONS[1] - unhalts.LEAD + timedelta(seconds=1))
    assert code == ithildin.DONE
    assert results_left(shadow, store) == set(DECISIONS[:2])
    store, vm = world(shadow)
    run(shadow, store, vm, now=DECISIONS[1] - unhalts.LEAD)
    assert results_left(shadow, store) == {DECISIONS[0]}


def passed_on(store: Store, reason: str = HALTED_RESULT + WHY, sha: str = "") -> str:
    """The alpha worker met data's halted result before the supervisor wrote alpha's."""
    place, at = account("shadow1"), DECISIONS[2]
    read_ = result_key("shadow", RUN, at, "data")
    cause = BlobRef(read_, sha or sha256_of(store.blobs[read_]))
    halt = HaltRecord(f"{read_} holds a halt: {reason}", cause, (), (), ())
    made = decode(result(place, at, "alpha/drill_rest", "x"), DecisionResult)
    key = result_key("shadow", RUN, at, "alpha/drill_rest")
    store.put(key, encode(replace(made, halt=halt)))
    return key


def order_in(store: Store, state: str, decided: int = 3) -> None:
    """One order of an earlier decision, journaled at entry `decided`, brought to `state`."""
    made = Journal(store, "shadow1", WRITER)
    order = planned(1, 10)
    add(made, read())
    add(made, decision(order, read=decided - 1))
    for record in route(state, order, decided):
        add(made, record)


def started(store: Store, n: int, halted: str | None, minutes: int = 40) -> str:
    at = NOW - timedelta(minutes=minutes)
    name = f"ithildin-execution-{n}"
    made = ExecutionStart(1, "shadow", RUN, name, "boot", 1, 3, halted, at, True, at)
    key = execution_start_key("shadow", RUN, name, at)
    store.put(key, encode(made))
    return key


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
        first = min(k for k in store.blobs if k.startswith("journal/"))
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

    def supervisor_odd(store, vm):
        vm.state = "deactivating"

    def switched(store, vm):
        vm.switch["ithildin-risk@2.service"] = "off"

    def switched_supervisor(store, vm):
        vm.switch[SUPERVISOR] = "off"

    def switch_absent(store, vm):
        vm.switch["ithildin-data@1.service"] = "unread"

    def past(store, vm):
        vm.restarts["ithildin-execution@2.service"] = "4"

    def uncounted(store, vm):
        vm.restarts["ithildin-execution@1.service"] = "unread"

    def down(store, vm):
        vm.units["ithildin-cost@1.service"] = "failed"

    def halted_start(store, vm):
        started(store, 1, None)
        started(store, 2, None, minutes=50)
        started(store, 2, "its restart switch is off")

    def start_unread(store, vm):
        store.put(started(store, 1, None), b"not a start")

    def state_short(store, vm):
        real = vm.run
        vm.run = lambda script, limit: (real(script, limit)[0], f"{SUPERVISOR} on failed 0\n")

    def in_place(store, vm):
        stands = StrategyHalt(1, "shadow1", "drill_rest", "run_halt", WHY, RUN, NOW)
        store.put(
            strategy_halt_key("shadow1", "drill_rest", "supervisor", "run_halt", NOW, 1),
            encode(stands),
        )

    def in_place_unread(store, vm):
        in_place(store, vm)
        store.put(
            strategy_halt_key("shadow1", "drill_rest", "supervisor", "run_halt", NOW, 1), b"no halt"
        )

    def passed_other(store, vm):
        passed_on(store, "the snapshot is short")

    def passed_changed(store, vm):
        passed_on(store, sha="0" * 64)

    def reader(store, vm):
        store.put(release_pin_key(), b"{}")

    def real_result(store, vm):
        made = result(account("shadow1"), DECISIONS[2], "data", None)
        store.put(result_key("shadow", RUN, DECISIONS[2], "data"), made)

    def other_halt(store, vm):
        store.put(
            result_key("shadow", RUN, DECISIONS[2], "data"),
            result(account("shadow1"), DECISIONS[2], "data", "the snapshot is short"),
        )

    def unreadable(store, vm):
        store.put(result_key("shadow", RUN, DECISIONS[2], "data"), b"not a result")

    def plan_unread(store, vm):
        store.put(plan_key("shadow", RUN), b"not a plan")

    def halt_unread(store, vm):
        store.put(run_halt_key("shadow", RUN), b"not a halt")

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
    "supervisor": "supervisor's unit on the VM is active with no heartbeat",
    "supervisor_odd": "supervisor's unit on the VM is deactivating",
    "switched": "restart switch of ithildin-risk@2.service reads off",
    "switched_supervisor": "restart switch of ithildin-supervisor.service reads off",
    "switch_absent": "restart switch of ithildin-data@1.service reads unread",
    "past": "ithildin-execution@2.service counts 4 restarts",
    "uncounted": "ithildin-execution@1.service counts unread restarts",
    "down": "ithildin-cost@1.service is failed",
    "halted_start": "ithildin-execution-2 came up halted, because its restart switch is off",
    "start_unread": "is no start this checkout reads",
    "state_short": "did not give the state of each unit",
    "in_place": "stands in for the run's halt",
    "in_place_unread": "is no strategy's halt this checkout reads",
    "passed_other": "are not the halt's",
    "passed_changed": "are not the halt's",
    "reader": "",
    "real_result": "are not the halt's",
    "other_halt": "are not the halt's",
    "page": "are not the halt's",
    "unreadable": "are not the halt's",
    "plan_unread": "is no plan this checkout reads",
    "halt_unread": "is no run's halt this checkout reads",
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
    assert not {unhalts.START, unhalts.RESTART} & set(vm.scripts)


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
    journal = {"get", "list", "create"}
    if method in journal:
        # Nothing here retries the journal's own calls, so drop the run's.
        real = store._drop

        def drop(what, key):
            if key.startswith("runs/"):
                real(what, key)

        store._drop = drop
    store.drops = {method: 2}
    code, _, err = run(shadow, store, vm)
    assert (code, err) == (ithildin.DONE, "")


@pytest.mark.parametrize("key", ["/unhalts/", "/data/result.json", "/halt.json", ".done.json"])
def test_a_call_that_landed_with_its_answer_lost_stops_nothing(shadow, key: str) -> None:
    store, vm = world(shadow)
    store.lost = {key}
    code, out, err = run(shadow, store, vm)
    assert (code, err, store.lost) == (ithildin.DONE, "", set())
    assert "needs no rerun" not in out


def test_another_records_key_is_not_taken_for_its_own(shadow) -> None:
    store, vm = world(shadow)
    real = store.create

    def create(key, data, sha256):
        if "/unhalts/" in key:
            store.put(key, b"another's")
        return real(key, data, sha256)

    store.create = create
    code, _, err = run(shadow, store, vm)
    assert code == ithildin.REFUSED and "already holds another record" in err
    assert len(results_left(shadow, store)) == len(DECISIONS)


def test_a_login_that_may_not_delete_is_told_whose_may(shadow) -> None:
    store, vm = world(shadow)

    def refused(key: str) -> None:
        raise StoreUnavailable(key, "403 AccessDenied")

    store.on_delete = refused
    code, _, err = run(shadow, store, vm)
    assert code == ithildin.REFUSED and "Only the owner's role may remove a run's records" in err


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
    # Only the halt itself goes after the supervisor starts.
    assert vm.scripts == (ALL[:3] if stop == 24 else ALL[:1])
    store.on_delete = lambda key: None
    code, _, err = run(shadow, store, vm, now=NOW + timedelta(seconds=30))
    assert (code, err) == (ithildin.DONE, "")
    assert results_left(shadow, store) == set()


FAULTS = [
    ((False, "ithildin-risk@1.service did not come up"), "risk@1.service did not come up"),
    (HostUnreached("AWS answered X"), "AWS answered X"),
]


@pytest.mark.parametrize(("fault", "said"), FAULTS)
def test_a_supervisor_that_does_not_start_leaves_the_run_halted(shadow, fault, said: str) -> None:
    store, vm = world(shadow)
    vm.start = fault
    code, _, err = run(shadow, store, vm)
    assert code == ithildin.UNREACHABLE and said in err and "still halted" in err
    assert run_halt_key("shadow", RUN) in store.blobs and unhalts.RESTART not in vm.scripts
    vm.start = (True, "")
    assert run(shadow, store, vm, now=NOW + timedelta(minutes=1))[0] == ithildin.DONE
    # The clear is journaled once, however often the command runs.
    assert len(Journal(store, "shadow1", WRITER).view().persons) == 1


def test_a_supervisor_that_does_not_beat_leaves_the_run_halted(shadow) -> None:
    store, vm = world(shadow)
    vm.beats = False
    code, _, err = run(shadow, store, vm)
    assert code == ithildin.UNREACHABLE and "stored no 2 heartbeats" in err
    assert run_halt_key("shadow", RUN) in store.blobs and unhalts.RESTART not in vm.scripts
    # It is up and beats by the next run, which the heartbeats since the halt show.
    vm.beats = True
    vm.sleep(5)
    assert run(shadow, store, vm, now=vm.now)[0] == ithildin.DONE


def test_a_supervisor_that_halts_the_run_again_keeps_the_halt(shadow) -> None:
    store, vm = world(shadow)
    back = result_key("shadow", RUN, DECISIONS[1], "data")
    again = result(shadow, DECISIONS[1], "data", f"{HALTED_RESULT}ORDER X IS IN DOUBT")
    vm.on_start = lambda: store.put(back, again)
    code, _, err = run(shadow, store, vm)
    assert code == ithildin.REFUSED and "for this reason: ORDER X IS IN DOUBT. The run is" in err
    assert run_halt_key("shadow", RUN) in store.blobs and unhalts.RESTART not in vm.scripts
    # `halt.json` keeps the first reason, so a rerun says the newer one and lifts both.
    store.put(back, result(shadow, DECISIONS[1], "data", f"{HALTED_RESULT}the clock went"))
    vm.on_start = lambda: None
    code, out, _ = run(shadow, store, vm, "--check", now=vm.now)
    assert code == ithildin.DONE and "for another reason: the clock went" in out
    code, out, err = run(shadow, store, vm, now=vm.now)
    assert (code, err) == (ithildin.DONE, "") and back not in store.blobs
    # The person's reason is what both records keep, beside the later halt's own.
    prefix = unhalts_prefix("shadow", RUN)
    begun = [k for k in store.blobs if k.startswith(prefix) and not k.endswith(".done.json")]
    lifting = decode(store.blobs[max(begun)], RunUnhalt)
    assert (lifting.reason, lifting.others) == ("false halt", ("the clock went",))
    (journaled,) = Journal(store, "shadow1", WRITER).view().persons.values()
    assert journaled.reason == "false halt"
    out = io.StringIO()
    made = Tools(store, lambda: BY, None, vm.clock, writer=WRITER, sleep=vm.sleep)
    ithildin.main(["status", "--account", "shadow1"], tools=lambda _: made, out=out, err=out)
    assert f"The halt said: {WHY}, and later: the clock went" in out.getvalue()


def test_the_persons_reason_is_recorded_beside_a_later_halts_own(shadow) -> None:
    store, vm = world(shadow)
    later = "x" * (unhalts.REASON_LIMIT + 1)
    data = result(shadow, DECISIONS[1], "data", HALTED_RESULT + later)
    store.put(result_key("shadow", RUN, DECISIONS[1], "data"), data)
    assert run(shadow, store, vm, reason="S3 dropped one read")[0] == ithildin.DONE
    (key,) = [k for k in store.blobs if "/unhalts/" in k and "done" not in k]
    made = decode(store.blobs[key], RunUnhalt)
    assert (made.reason, made.others) == ("S3 dropped one read", (later,))
    (entry,) = Journal(store, "shadow1", WRITER).view().persons.values()
    assert entry == ClearEntry(CLEARED, None, "S3 dropped one read", BY)


CHANGED = {
    "past": (lambda vm: vm.restarts.update({"ithildin-execution@1.service": "4"}), "past its"),
    "off": (lambda vm: vm.switch.update({"ithildin-risk@2.service": "off"}), "reads off"),
    "down": (lambda vm: vm.units.update({"ithildin-data@1.service": "failed"}), "is failed"),
    "halted": (lambda vm: started(vm.store, 1, "past its limit"), "came up halted"),
}


@pytest.mark.parametrize("case", CHANGED)
def test_a_unit_that_stops_while_the_supervisor_starts_keeps_the_halt(shadow, case: str) -> None:
    store, vm = world(shadow)
    change, said = CHANGED[case]
    vm.on_start = lambda: change(vm)
    code, _, err = run(shadow, store, vm)
    assert code == ithildin.REFUSED and said in err and "still halted" in err
    assert run_halt_key("shadow", RUN) in store.blobs and unhalts.RESTART not in vm.scripts


def stopped_at_the_start(place, store: Store, vm: Vm) -> None:
    """A first run that removed the halted results, and whose supervisor did not start."""
    vm.start = FAULTS[1][0]
    assert run(place, store, vm)[0] == ithildin.UNREACHABLE
    assert not results_left(place, store) and run_halt_key("shadow", RUN) in store.blobs
    vm.start = (True, "")


@pytest.mark.parametrize("when", ["as it starts", "as the halt goes"])
@pytest.mark.parametrize("later", [1, 25], ids=["still ahead", "too near by the rerun"])
def test_a_rerun_sees_a_second_halt_through_what_the_first_run_removed(
    shadow, when: str, later: int
) -> None:
    store, vm = world(shadow)
    stopped_at_the_start(shadow, store, vm)
    back = result_key("shadow", RUN, DECISIONS[1], "data")
    data = result(shadow, DECISIONS[1], "data", f"{HALTED_RESULT}ORDER X IS IN DOUBT")
    if when == "as it starts":
        vm.on_start = lambda: store.put(back, data)
    else:
        at_the_halts_removal(store, lambda: store.put(back, data))
    code, out, err = run(shadow, store, vm, now=NOW + timedelta(minutes=later))
    assert code == ithildin.REFUSED and "ORDER X IS IN DOUBT" in err and "is lifted" not in out
    assert run_halt_key("shadow", RUN) in store.blobs and unhalts.RESTART not in vm.scripts


@pytest.mark.parametrize("when", ["as it starts", "as the halt goes"])
@pytest.mark.parametrize(
    "now, stored, takes",
    [
        (NOW, 0, 0),
        (NOW + timedelta(minutes=5), 1, 0),
        # Far enough ahead when the command starts, and not once its first look at the VM is back.
        (DECISIONS[-1] - unhalts.LEAD - timedelta(seconds=10), 3, 30),
    ],
    ids=["none", "one too near", "the last one near once the checks end"],
)
def test_a_second_halt_shows_where_the_first_was_cut_short(
    shadow, when: str, now: datetime, stored: int, takes: int
) -> None:
    """A supervisor whose store failed stored `halt.json` and no result for a decision ahead."""
    store, vm = world(shadow)
    vm.state_takes = timedelta(seconds=takes)
    for at in DECISIONS[stored:]:
        for stage in STAGES:
            key = result_key("shadow", RUN, at, stage)
            store.delete_if_match(key, store.head(key).etag)
    back = result_key("shadow", RUN, DECISIONS[-1], "data")
    data = result(shadow, DECISIONS[-1], "data", f"{HALTED_RESULT}ORDER X IS IN DOUBT")
    if when == "as it starts":
        vm.on_start = lambda: store.put(back, data)
    else:
        at_the_halts_removal(store, lambda: store.put(back, data))
    code, out, err = run(shadow, store, vm, now=now)
    assert code == ithildin.REFUSED and "ORDER X IS IN DOUBT" in err and "is lifted" not in out
    assert run_halt_key("shadow", RUN) in store.blobs and unhalts.RESTART not in vm.scripts


def test_a_decision_too_near_by_part_of_a_second_is_no_second_halt(shadow) -> None:
    """Its results stay as the first halt left them, and the key holds no part of a second."""
    store, vm = world(shadow)
    now = DECISIONS[0] - unhalts.LEAD + timedelta(microseconds=123456)
    code, out, err = run(shadow, store, vm, now=now)
    assert code == 0 and "is lifted" in out, err
    assert results_left(shadow, store) == {DECISIONS[0]}


def test_a_rerun_names_a_decision_the_first_run_freed_that_came_due(shadow) -> None:
    store, vm = world(shadow)
    for minutes in (0, 1):
        # Two runs that stop at the start, so the record of each one counts.
        vm.start = FAULTS[1][0]
        run(shadow, store, vm, now=NOW + timedelta(minutes=minutes))
    vm.start = (True, "")
    vm.on_restart = lambda: setattr(vm, "now", DECISIONS[0] + timedelta(seconds=35))
    code, out, _ = run(shadow, store, vm, now=NOW + timedelta(minutes=5))
    assert code == ithildin.DONE and "came due before every worker was back: 15:00Z. " in out


def test_a_decision_too_near_to_lift_again_does_not_read_as_a_new_halt(shadow) -> None:
    """The supervisor halted it once more before the rerun, which leaves it as it is."""
    store, vm = world(shadow)
    stopped_at_the_start(shadow, store, vm)
    near = result_key("shadow", RUN, DECISIONS[0], "data")
    store.put(near, result(shadow, DECISIONS[0], "data", f"{HALTED_RESULT}a cause that ended"))
    assert run(shadow, store, vm, now=NOW + timedelta(minutes=5))[0] == ithildin.DONE
    assert near in store.blobs


def test_an_execution_start_that_came_up_halted_as_the_halt_goes_is_left_alone(shadow) -> None:
    """Its unit reads active, within its limit and switched on, so only its start says so."""
    store, vm = world(shadow)
    at_the_halts_removal(store, lambda: started(store, 2, "its restart switch could not be read"))
    code, out, err = run(shadow, store, vm)
    assert code == ithildin.REFUSED and "ithildin-execution-2 came up halted" in err
    assert "The run holds no halt" in err and "is lifted" not in out
    assert unhalts.RESTART not in vm.scripts


def at_the_halts_removal(store: Store, act: Callable[[], None]) -> None:
    halt = run_halt_key("shadow", RUN)
    store.on_delete = lambda key: act() if key == halt else None


@pytest.mark.parametrize("stage", ["result", "status"])
def test_a_supervisor_that_halts_as_the_halt_goes_halts_the_run_again(shadow, stage: str) -> None:
    """It found the old halt standing and stored none, so its results alone say so."""
    store, vm = world(shadow)
    halt = run_halt_key("shadow", RUN)
    back = result_key("shadow", RUN, DECISIONS[1], "data")
    if stage == "status":
        # Monitoring's own record coming back says nothing of a halt, and neither does a
        # result a stage wrote for itself, halted or not.
        status = result_key("shadow", RUN, DECISIONS[1], "monitoring").replace("result", "status")
        real = result(shadow, DECISIONS[1], "data", None)
        other = result_key("shadow", RUN, DECISIONS[1], STAGES[-1])
        assert other in store.blobs and other != back
        short = result(shadow, DECISIONS[1], STAGES[-1], "the snapshot is short")
        made = {status: b"{}", back: real, other: short}
        at_the_halts_removal(store, lambda: [store.put(*one) for one in made.items()] and None)
        assert run(shadow, store, vm)[0] == ithildin.DONE and halt not in store.blobs
        return
    data = result(shadow, DECISIONS[1], "data", f"{HALTED_RESULT}ORDER X IS IN DOUBT")
    at_the_halts_removal(store, lambda: store.put(back, data))
    code, out, err = run(shadow, store, vm)
    assert code == ithildin.REFUSED and "ORDER X IS IN DOUBT, so the run is halted again" in err
    assert "is lifted" not in out and "holds no halt" not in err
    assert decode(store.blobs[halt], RunHalt).reason == "ORDER X IS IN DOUBT"
    assert unhalts.RESTART not in vm.scripts


@pytest.mark.parametrize("refusals", [0, 2, 3], ids=["stored", "stored late", "refused"])
def test_a_look_that_cannot_be_made_once_the_halt_went_halts_the_run(shadow, refusals: int) -> None:
    store, vm = world(shadow)
    halt = run_halt_key("shadow", RUN)
    whole, listed, create = f"runs/shadow/{RUN}/", store.list, store.create
    left = [refusals]

    def fails() -> None:
        def no_list(prefix, after):
            if prefix == whole:
                raise StoreUnavailable(prefix, "no answer")
            return listed(prefix, after)

        def no_create(key, data, sha256):
            if key == halt and left[0]:
                left[0] -= 1
                raise StoreUnavailable(key, "no answer")
            return create(key, data, sha256)

        store.list, store.create = no_list, no_create

    at_the_halts_removal(store, fails)
    code, _, err = run(shadow, store, vm)
    assert unhalts.RESTART not in vm.scripts and "could not be read" in err
    if refusals < 3:
        assert code == ithildin.REFUSED and "halted again" in err
        assert "could not be read" in decode(store.blobs[halt], RunHalt).reason
    else:
        assert code == ithildin.UNREACHABLE and halt not in store.blobs
        assert "The run holds no halt" in err and "ithildin switch pull --account shadow1" in err


@pytest.mark.parametrize("where", ["heartbeats", "halt", "lifting"])
def test_each_failure_once_the_halt_went_says_the_run_holds_none(shadow, where: str) -> None:
    store, vm = world(shadow)
    halt = run_halt_key("shadow", RUN)

    def refuse(method: str, named: Callable[[str], bool]) -> None:
        real = getattr(store, method)

        def call(key, *more):
            if named(key):
                raise StoreUnavailable(key, "no answer")
            return real(key, *more)

        setattr(store, method, call)

    if where == "heartbeats":
        at_the_halts_removal(store, lambda: refuse("list", lambda k: k.startswith("heartbeats/")))
    elif where == "halt":
        at_the_halts_removal(store, lambda: refuse("head", lambda k: k == halt))
        # The removal's own call has its answer before the reads fail.
    else:
        vm.restart = FAULTS[0][0]
        run(shadow, store, vm)
        refuse("get", lambda k: "/unhalts/" in k)
    code, _, err = run(shadow, store, vm, now=vm.now)
    assert code == ithildin.UNREACHABLE and halt not in store.blobs
    assert "could not be read" in err and "The run holds no halt" in err
    assert "pull the kill switch" in err


def test_a_decision_that_came_due_before_the_workers_were_back_is_named(shadow) -> None:
    store, vm = world(shadow)
    vm.on_restart = lambda: setattr(vm, "now", DECISIONS[1] + timedelta(seconds=35))
    code, out, _ = run(shadow, store, vm)
    assert code == ithildin.DONE
    due = [f"{at:%H:%M}Z" for at in DECISIONS if NOW + unhalts.LEAD <= at <= vm.now]
    assert due and f"came due before every worker was back: {', '.join(due)}. " in out
    store, vm = world(shadow)
    assert "came due" not in run(shadow, store, vm)[1]


@pytest.mark.parametrize("stored", [False, True], ids=["none", "the host's own"])
def test_a_cap_reached_while_the_halt_goes_halts_the_run_again(shadow, stored: bool) -> None:
    """The host found the old halt standing and stored none, or came later and stored its own."""
    store, vm = world(shadow)
    halt = run_halt_key("shadow", RUN)
    cap = CapReached(1, "shadow", RUN, "risk", 4, 3, 0, 2, "it ended", NOW)
    vm.on_start = lambda: store.put(run_cap_key("shadow", RUN, "risk"), encode(cap))
    if stored:
        real = store.list

        def listed(prefix, after):
            if run_halt_key("shadow", RUN) not in store.blobs:
                store.put(halt, halted(shadow, "risk reached its cap"))
            return real(prefix, after)

        store.list = listed
    code, _, err = run(shadow, store, vm)
    assert code == ithildin.REFUSED and "risk reached its restart cap" in err
    said = "risk reached its cap" if stored else "risk reached its restart cap while"
    assert decode(store.blobs[halt], RunHalt).reason.startswith(said)
    assert unhalts.RESTART not in vm.scripts


@pytest.mark.parametrize(("fault", "said"), FAULTS)
def test_a_failed_restart_says_so_and_a_rerun_goes_on(shadow, fault, said: str) -> None:
    store, vm = world(shadow)
    vm.restart = fault
    code, _, err = run(shadow, store, vm)
    assert code == ithildin.UNREACHABLE
    assert said in err
    assert "a worker may still skip" in err and "ithildin switch pull" in err
    assert not [k for k in store.blobs if k.endswith(".done.json")]
    # A switch pulled meanwhile must not keep the run half lifted.
    store.put(kill_switch_key("shadow1"), b"{}")
    vm.restart, vm.scripts = (True, ""), []
    store.order.clear()
    assert "without --check" in run(shadow, store, vm, "--check", now=vm.now)[1]
    assert vm.scripts == [unhalts.STATE] and store.order == []
    vm.scripts = []
    order_in(store, "InDoubt", 4)
    store.put(loss_stop_key("shadow1"), b"{}")
    store.order.clear()
    assert "would still hold: the kill switch" in run(shadow, store, vm, "--check", now=vm.now)[1]
    vm.scripts = []
    code, out, err = run(shadow, store, vm, now=vm.now)
    assert (code, err) == (ithildin.DONE, "")
    for one in ("the kill switch of shadow1", "the journal holds an order", "the loss stop at"):
        assert f"still holds: {one}" in out
    assert vm.scripts == AGAIN
    assert [what for what, _ in store.order] == ["create"]
    code, out, _ = run(shadow, store, vm, now=vm.now)
    assert "holds no halt" in out and vm.scripts == AGAIN


def test_a_rerun_goes_on_where_what_still_holds_cannot_be_read(shadow) -> None:
    store, vm = world(shadow)
    vm.restart = FAULTS[0][0]
    run(shadow, store, vm)
    _touch("journal")(store, vm)
    vm.scripts, vm.restart = [], (True, "")
    code, out, err = run(shadow, store, vm, now=vm.now)
    assert (code, err) == (ithildin.DONE, "") and vm.scripts == AGAIN
    assert "still holds: " in out and "journal" in out


def test_a_rerun_refuses_a_worker_past_its_limit_and_a_cap(shadow) -> None:
    store, vm = world(shadow)
    vm.restart = FAULTS[0][0]
    run(shadow, store, vm)
    vm.scripts, vm.restart = [], (True, "")
    vm.restarts["ithildin-execution@1.service"] = "4"
    code, _, err = run(shadow, store, vm, now=vm.now)
    assert code == ithildin.REFUSED and "past its limit" in err and vm.scripts == [unhalts.STATE]
    vm.restarts.clear()
    cap = CapReached(1, "shadow", RUN, "risk", 4, 3, 0, 2, "it ended", NOW)
    store.put(run_cap_key("shadow", RUN, "risk"), encode(cap))
    code, _, err = run(shadow, store, vm, now=vm.now)
    assert code == ithildin.REFUSED and "halted again" in err
    assert run_halt_key("shadow", RUN) in store.blobs and unhalts.RESTART not in vm.scripts


def test_a_half_lifted_run_that_has_ended_needs_nothing(shadow) -> None:
    store, vm = world(shadow)
    vm.restart = FAULTS[0][0]
    run(shadow, store, vm)
    vm.scripts = []
    store.put(run_stop_key("shadow", RUN), encode(RunStop(1, "shadow", RUN, RELEASE, NOW)))
    code, out, _ = run(shadow, store, vm, now=vm.now)
    assert code == ithildin.DONE and "nothing to do" in out and vm.scripts == []


@pytest.mark.parametrize("when", ["on_restart", "beat"])
def test_a_new_halt_after_the_old_one_went_is_no_success(shadow, when: str) -> None:
    store, vm = world(shadow)
    key = run_halt_key("shadow", RUN)
    if when == "beat":
        real = vm.sleep

        def sleep(seconds: float) -> None:
            real(seconds)
            if key not in store.blobs:
                store.put(key, halted(shadow, "new"))

        vm.sleep = sleep
    else:
        vm.on_restart = lambda: store.put(key, halted(shadow, "new"))
    code, out, err = run(shadow, store, vm)
    assert code == ithildin.REFUSED and "halted again: new" in err
    assert "is lifted" not in out
    assert (unhalts.RESTART in vm.scripts) is (when == "on_restart")


def test_losing_only_the_last_record_needs_no_rerun(shadow) -> None:
    store, vm = world(shadow)
    real = store.create

    def create(key, data, sha256):
        if key.endswith(".done.json"):
            raise StoreUnavailable(key, "no answer")
        return real(key, data, sha256)

    store.create = create
    code, out, _ = run(shadow, store, vm)
    assert code == ithildin.DONE and "needs no rerun" in out


def test_a_halt_a_worker_passed_on_goes_with_the_one_it_read(shadow) -> None:
    store, vm = world(shadow)
    key = passed_on(store)
    code, _, err = run(shadow, store, vm)
    assert (code, err) == (ithildin.DONE, "") and key not in store.blobs


def test_a_page_monitoring_claimed_on_the_whole_session_goes(shadow) -> None:
    store, vm = world(shadow)
    pages = ("report-figure-fall-2026-12-01", "report-halt-ab", "replay-differs-2026-12-01")
    gone = [page_claim_key("shadow", RUN, page) for page in pages]
    kept = page_claim_key("shadow", RUN, "supervisor-stale-none")
    for key in (*gone, kept):
        store.put(key, b"{}")
    assert run(shadow, store, vm)[0] == ithildin.DONE
    assert kept in store.blobs and not set(gone) & set(store.blobs)


@pytest.mark.parametrize("check", [(), ("--check",)], ids=["run", "check"])
def test_what_still_stops_an_order_is_named(shadow, check) -> None:
    store, vm = world(shadow)
    store.put(loss_stop_key("shadow1"), b"{}")
    store.put(off_switch_key("shadow1", "drill_rest"), b"{}")
    halt = "execution-book_differs-20261201T140000Z-1"
    store.put(f"accounts/shadow1/halts/{halt}.json", b"{}")
    code, out, _ = run(shadow, store, vm, *check)
    word = "would still hold" if check else "still holds"
    assert code == ithildin.DONE
    assert f"{word}: {halt}. `ithildin halt explain`" in out
    assert f"{word}: drill_rest is switched off" in out
    assert f"{word}: the loss stop at accounts/shadow1/stop.json" in out


def test_an_older_runs_halt_in_place_stops_nothing(shadow) -> None:
    store, vm = world(shadow)
    stands = StrategyHalt(1, "shadow1", "drill_rest", "run_halt", WHY, "2026-11-30", NOW)
    key = strategy_halt_key("shadow1", "drill_rest", "supervisor", "run_halt", NOW, 1)
    store.put(key, encode(stands))
    assert run(shadow, store, vm)[0] == ithildin.DONE


def test_where_the_caps_need_a_release_the_clear_names_one(shadow) -> None:
    store, vm = world(shadow)
    store.put(caps_key("shadow1"), caps(True))
    assert run(shadow, store, vm)[0] == ithildin.DONE
    (entry,) = Journal(store, "shadow1", WRITER).view().persons.values()
    assert release_key("shadow1", entry.release) in store.blobs


def test_the_clear_is_named_as_the_supervisor_names_a_halt_in_place() -> None:
    assert run_halt_firing(NOW - timedelta(minutes=26)) == CLEARED
    assert unhalts._IN_PLACE == f"{COMPONENT}-{RUN_HALT_CAUSE}-"
    assert CLEARED.startswith(unhalts._IN_PLACE)


def test_it_lifts_what_the_real_supervisor_writes(tmp_path, monkeypatch) -> None:
    """The supervisor halts a run on an unread journal, and the command takes all of it back."""
    made = supervisors.World(tmp_path, supervisors.OPEN + timedelta(minutes=30))
    made.opened()
    made.ran()
    supervisor = made.supervisor()
    monkeypatch.setattr(supervisor, "_late", lambda *_: [WHY])
    assert supervisor.run(supervisors.TODAY).code == supervisors.EXIT_HALTED
    assert "`ithildin run unhalt` resumes" in " ".join(made.alarms())
    store, name = Store(), supervisors.ACCOUNT
    for key in made.store.list("", None):
        store.put(key, made.store.get(key))
    # The start records of that world name a release no record here admits, which is not in view.
    monkeypatch.setattr(unhalts, "check", lambda *_: None)
    store.put(caps_key(name), caps(name=name))
    place = replace(account("shadow1"), name=name, deployment=supervisors.DEPLOYMENT)
    vm = Vm(store, place)
    vm.now = made.timer.now()
    tools = Tools(store, lambda: BY, Hub(), vm.clock, writer=WRITER, sleep=vm.sleep)
    day = supervisors.TODAY.isoformat()
    at = supervisors.DECIDED[supervisors.TODAY]
    keys = {result_key(place.deployment, day, at, stage) for stage in supervisors.STAGES}
    keys.add(run_halt_key(place.deployment, day))
    assert keys <= set(store.blobs)
    unhalts.run_unhalt(tools, lambda: vm, place, "false halt", False, lambda _: None)
    assert not keys & set(store.blobs)
    # The command waits for a supervisor started while the halt stands, so a real one must beat
    # then, halt nothing, and go on once the halt goes.
    halt = made.root / run_halt_key(place.deployment, day)
    halted_results = [made.root / key for key in keys if made.root / key != halt]
    for path in halted_results:
        path.unlink()
    beats, began, seen = heartbeats_prefix(place.deployment, "supervisor"), made.ticks, []
    before = len(made.store.list(beats, None))

    def tick(now) -> None:
        if now.ticks - began == 4:
            seen.append(len(now.store.list(beats, None)) - before)
            assert halt.exists() and not any(path.exists() for path in halted_results)
            halt.unlink()
            now.results()

    made.on_tick = tick
    ended = made.supervisor().run(supervisors.TODAY)
    assert seen and seen[0] >= unhalts.BEATS
    # It ran until the test asked it to stop.
    assert "asked to stop" in ended.line and not halt.exists() and not made.held()


def test_a_second_halt_of_one_run_is_lifted_by_its_own_record(shadow) -> None:
    store, vm = world(shadow)

    def lifted() -> list[str]:
        out = io.StringIO()
        made = Tools(store, lambda: BY, None, vm.clock, writer=WRITER, sleep=vm.sleep)
        ithildin.main(["status", "--account", "shadow1"], tools=lambda _: made, out=out, err=out)
        return [line for line in out.getvalue().splitlines() if "halt lifted" in line]

    vm.start = FAULTS[0][0]
    run(shadow, store, vm)
    (stopped,) = lifted()
    assert "No record says" in stopped
    vm.start = (True, "")
    assert run(shadow, store, vm, now=NOW + timedelta(minutes=1))[0] == ithildin.DONE
    # The next lifting took the first one's place, so only the newest can ask for a rerun.
    assert len(lifted()) == 2 and not any("No record says" in line for line in lifted())
    vm.state = "failed"
    again = RunHalt(RUN_RECORD_FORMAT, "shadow", RUN, "a second one", vm.now)
    store.put(run_halt_key("shadow", RUN), encode(again))
    vm.restart = FAULTS[0][0]
    vm.now += timedelta(minutes=1)
    assert run(shadow, store, vm, now=vm.now)[0] == ithildin.UNREACHABLE
    *others, newest = lifted()
    assert "a second one" in newest and "No record says" in newest
    assert not any("No record says" in line for line in others)
    vm.restart, vm.scripts = (True, ""), []
    code, out, _ = run(shadow, store, vm, now=vm.now)
    assert code == ithildin.DONE and "is lifted" in out and vm.scripts == AGAIN
    assert not any("No record says" in line for line in lifted())


@pytest.mark.parametrize("times", [2, 3])
def test_a_number_another_writer_takes_does_not_lose_the_clear(shadow, monkeypatch, times) -> None:
    store, vm = world(shadow)
    real, left = unhalts._write, [times]

    def write(*given):
        if left[0]:
            left[0] -= 1
            return 0
        return real(*given)

    monkeypatch.setattr(unhalts, "_write", write)
    code, _, err = run(shadow, store, vm)
    persons = Journal(store, "shadow1", WRITER).view().persons
    if times == 2:
        assert code == ithildin.DONE and len(persons) == 1
    else:
        assert code == ithildin.UNREACHABLE and "Nothing was removed" in err
        assert not persons and len(results_left(shadow, store)) == len(DECISIONS)


def test_status_says_who_lifted_a_halt_and_whether_it_ended(shadow) -> None:
    store, vm = world(shadow)
    vm.restart = FAULTS[0][0]
    run(shadow, store, vm)

    def said(*argv: str) -> str:
        out = io.StringIO()
        made = Tools(store, lambda: BY, None, vm.clock, writer=WRITER, sleep=vm.sleep)
        ithildin.main([*argv, "--account", "shadow1"], tools=lambda _: made, out=out, err=out)
        return out.getvalue()

    for argv in (("status",), ("halt", "explain")):
        assert f"run {RUN} halt lifted: by assumed-role/owner/session" in said(*argv)
        assert "because 'false halt'" in said(*argv) and "No record says" in said(*argv)
    store.put(run_stop_key("shadow", RUN), encode(RunStop(1, "shadow", RUN, RELEASE, NOW)))
    assert "halt lifted" in said("status") and "No record says" not in said("status")
    del store.blobs[run_stop_key("shadow", RUN)]
    store._keys = sorted(store.blobs)
    vm.restart = (True, "")
    run(shadow, store, vm, now=vm.now)
    assert "halt lifted" in said("status") and "No record says" not in said("status")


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
    late = DECISIONS[0] - unhalts.LEAD + timedelta(seconds=61)
    times = iter([NOW, NOW, late])
    made = Tools(store, lambda: BY, Hub(), lambda: next(times), writer=WRITER)
    with pytest.raises(Refused, match="too near"):
        unhalts.run_unhalt(made, lambda: vm, shadow, "false halt", False, lambda _: None)
    assert store.order == []


def test_a_blank_reason_is_a_usage_error(shadow) -> None:
    store, vm = world(shadow)
    assert run(shadow, store, vm, reason=" ")[0] == ithildin.USAGE


def test_a_reason_past_the_journals_limit_is_refused_before_anything_is_read(shadow) -> None:
    store, vm = world(shadow)
    code, _, err = run(shadow, store, vm, reason="x" * 1001)
    assert code == ithildin.REFUSED and "1001 characters, more than 1000" in err
    assert store.order == [] and vm.scripts == []
    assert run(shadow, store, vm, reason="x" * 1000)[0] == ithildin.DONE


def test_the_scripts_name_every_unit_and_only_fixed_text() -> None:
    (named,) = re.findall(r"for c in ([a-z ]+); do", unhalts.RESTART)
    (count,) = re.findall(r"for n in ([0-9 ]+); do", unhalts.RESTART)
    assert sorted(named.split()) == sorted(WORKERS)
    assert [int(n) for n in count.split()] == list(INSTANCES)
    asked = re.findall(r"^rows (.+) &$", unhalts.STATE, re.MULTILINE)
    assert sorted(unit for units in asked for unit in units.split()) == sorted(UNITS)
    assert unhalts._HALTED_PAST == EXECUTION_HALTED_PAST
    assert unhalts.START.count(SUPERVISOR) == 2 and "supervisor" not in unhalts.RESTART


STANDS_IN = {
    "systemctl": """#!/bin/sh
echo "$@" >> "$ROOT/calls"
case "$1 $2" in
  "show --property=ActiveState") [ "$4" = "$DOWN" ] && echo failed || echo active;;
  "show --property=NRestarts") echo "${COUNT:-2}";;
  "is-active --quiet") [ "$3" != "$DEAD" ];;
  "start "*) [ "$2" != "$DEAD" ];;
  "restart "*) [ -z "$STUCK" ] || exit 1
    shift; for u in "$@"; do
      install -m 0600 /dev/null "$ROOT/beat/${u%.service}/heartbeat"; echo "$u" >> "$ROOT/up"
    done
    # A restart takes seconds, so a file it makes is newer than one made before it.
    touch -t 200001010000 "$ROOT/marker";;
esac
""",
    "python3": '#!/bin/sh\n[ -z "$MUTE" ] || exit 1\n[ "$3" = "$OFF" ] && echo off || echo on\n',
    "mktemp": '#!/bin/sh\n: > "$ROOT/marker"\necho "$ROOT/marker"\n',
    # Time passes, and each worker that is up touches its file, which stays empty.
    "sleep": """#!/bin/sh
echo sleep >> "$ROOT/calls"
while read -r u; do
  [ "$u" = "$SILENT" ] || touch -t 203801010000 "$ROOT/beat/${u%.service}/heartbeat"
done < "$ROOT/up"
""",
    "timeout": '#!/bin/sh\nshift\nexec "$@"\n',
}


def _shell(tmp_path, script: str, **env: str) -> subprocess.CompletedProcess[str]:
    """Run a script as the VM's shell does, with a stand-in for each program it calls."""
    programs = tmp_path / "bin"
    programs.mkdir()
    for name, text in STANDS_IN.items():
        (programs / name).write_text(text)
        (programs / name).chmod(0o755)
    for unit in UNITS:
        beat = tmp_path / "beat" / unit.removesuffix(".service") / "heartbeat"
        beat.parent.mkdir(parents=True)
        # Each worker ran and beat before the script came.
        beat.touch()
    here = script.replace("/run/ithildin/beat", f"{tmp_path}/beat")
    path = {"PATH": f"{programs}:/usr/bin:/bin", "ROOT": str(tmp_path), **env}
    return subprocess.run(["sh", "-c", here], env=path, capture_output=True, text=True, timeout=30)


def test_the_state_script_gives_each_unit_a_row(tmp_path) -> None:
    ran = _shell(tmp_path, unhalts.STATE, OFF="ithildin-risk@1.service")
    rows = {line.split()[0]: line.split()[1:] for line in ran.stdout.splitlines()}
    assert ran.returncode == 0 and sorted(rows) == sorted(UNITS)
    for n in INSTANCES:
        assert rows.pop(f"ithildin-risk@{n}.service") == ["off", "active", "2"]
    assert all(row == ["on", "active", "2"] for row in rows.values())


def test_the_state_script_says_a_switch_it_cannot_read_is_unread(tmp_path) -> None:
    ran = _shell(tmp_path, unhalts.STATE, MUTE="1")
    assert ran.returncode == 0
    assert {line.split()[1] for line in ran.stdout.splitlines()} == {"unread"}


def test_the_start_script_clears_the_supervisors_failure_and_starts_it(tmp_path) -> None:
    ran = _shell(tmp_path, unhalts.START)
    assert ran.returncode == 0
    calls = (tmp_path / "calls").read_text().splitlines()
    assert calls == [f"reset-failed {SUPERVISOR}", f"start {SUPERVISOR}"]


def test_the_restart_script_restarts_one_instance_of_each_at_a_time(tmp_path) -> None:
    ran = _shell(tmp_path, unhalts.RESTART)
    assert (ran.returncode, ran.stdout) == (0, "")
    calls = (tmp_path / "calls").read_text().splitlines()
    restarts = [call.split()[1:] for call in calls if call.startswith("restart ")]
    assert [{u.partition("@")[2] for u in units} for units in restarts] == [
        {f"{n}.service"} for n in INSTANCES
    ]
    assert [len(units) for units in restarts] == [len(WORKERS)] * len(INSTANCES)
    resets = [call.split()[1:] for call in calls if call.startswith("reset-failed ")]
    assert resets == restarts
    # Every unit of an instance is read before the first of them is touched.
    changes = [call.split()[0] for call in calls if not call.startswith("is-active")]
    before = changes.index("reset-failed")
    assert changes[:before] == ["show"] * 2 * len(WORKERS)


def test_the_start_script_says_when_the_supervisor_does_not_start(tmp_path) -> None:
    assert _shell(tmp_path, unhalts.START, DEAD=SUPERVISOR).returncode != 0


@pytest.mark.parametrize(
    ("given", "said"),
    [
        ({"OFF": "ithildin-data@1.service"}, "data@1.service was left alone: switch off, active, "),
        ({"DOWN": "ithildin-cost@1.service"}, "cost@1.service was left alone: switch on, failed, "),
        ({"COUNT": "4"}, "execution@1.service was left alone: switch on, active, 4 restarts"),
        ({"COUNT": "unread"}, "execution@1.service was left alone: switch on, active, unread"),
        ({"OFF": "ithildin-monitoring@2.service"}, "monitoring@2.service was left alone"),
    ],
)
def test_the_restart_script_leaves_alone_a_unit_the_vm_stopped(tmp_path, given, said) -> None:
    ran = _shell(tmp_path, unhalts.RESTART, **given)
    assert ran.returncode == 1 and f"ithildin-{said}" in ran.stdout
    calls = (tmp_path / "calls").read_text()
    n = 2 if "@2" in said else 1
    assert f"@{n}.service" not in "".join(
        line for line in calls.splitlines() if line.startswith(("restart ", "reset-failed "))
    )


def test_the_restart_script_stops_where_the_restart_fails(tmp_path) -> None:
    ran = _shell(tmp_path, unhalts.RESTART, STUCK="1")
    assert (ran.returncode, ran.stdout) == (1, "the restart of instance 1 of each worker failed\n")
    assert "@2.service" not in (tmp_path / "calls").read_text()


def test_the_limits_given_the_vm_cover_what_each_script_waits(shadow) -> None:
    """A script the VM cut short would leave some workers on their old memory."""
    store, vm = world(shadow)
    real, limits = vm.run, {}
    vm.run = lambda script, limit: (limits.update({script: limit}), real(script, limit))[1]
    assert run(shadow, store, vm)[0] == ithildin.DONE
    (reads,) = re.findall(r"timeout (\d+) python3", unhalts.STATE)
    assert limits[unhalts.STATE] > int(reads)
    (reads,) = re.findall(r"timeout (\d+) python3", unhalts.RESTART)
    (restarts,) = re.findall(r"timeout (\d+) systemctl restart", unhalts.RESTART)
    (waits,) = re.findall(r'"\$i" -gt (\d+)', unhalts.RESTART)
    # A switch is read in a second or two, and one that is not stops the script.
    each = int(restarts) + int(waits) + 2 * len(WORKERS)
    assert limits[unhalts.RESTART] > len(INSTANCES) * each + int(reads)
    assert int(waits) >= 30, "a worker the watchdog would not yet have killed"


def test_the_restart_script_takes_execution_at_its_limit(tmp_path) -> None:
    assert _shell(tmp_path, unhalts.RESTART, COUNT="3").returncode == 0


@pytest.mark.parametrize("fault", ["SILENT", "DEAD"])
def test_the_restart_script_stops_at_a_worker_that_does_not_serve(tmp_path, fault: str) -> None:
    """One whose heartbeat file stays empty, or whose unit is not active."""
    ran = _shell(tmp_path, unhalts.RESTART, **{fault: "ithildin-risk@1.service"})
    assert ran.returncode == 1
    assert ran.stdout == "ithildin-risk@1.service did not come up: active\n"
    calls = (tmp_path / "calls").read_text()
    assert calls.count("sleep") == 60
    assert "restart ithildin-data@2.service" not in calls and "@2.service" not in calls


@pytest.mark.parametrize("place", PLACES, ids=lambda p: p.name)
def test_its_vm_session_reaches_its_own_vm_alone(place) -> None:
    named = {"StringEquals": {"ssm:resourceTag/Name": f"ithildin-{place.environment}-vm"}}
    reads = ["autoscaling:DescribeAutoScalingGroups", "ssm:GetCommandInvocation"]
    send = "ssm:SendCommand"
    document = f"arn:aws:ssm:{place.region}::document/AWS-RunShellScript"
    vms = f"arn:aws:ec2:{place.region}:*:instance/*"
    assert json.loads(unhalts.policy(place)) == {
        "Version": "2012-10-17",
        "Statement": [
            {"Effect": "Allow", "Action": reads, "Resource": "*"},
            {"Effect": "Allow", "Action": send, "Resource": document},
            {"Effect": "Allow", "Action": send, "Resource": vms, "Condition": named},
            {"Effect": "Deny", "NotAction": [*reads, send], "Resource": "*"},
        ],
    }


def test_the_tool_opens_the_vm_session_under_that_policy_and_no_other(shadow, monkeypatch) -> None:
    opened = []
    aws = Aws(answers=[{"Status": "Success", "StandardOutputContent": "inactive"}])

    def session(place, policy):
        opened.append((place, policy))
        return SimpleNamespace(host=lambda: (aws, aws))

    monkeypatch.setattr(ithildin, "_session", session)
    assert ithildin._hosts(shadow).run(unhalts.STATE, 5) == (True, "inactive")
    assert opened == [(shadow, unhalts.policy(shadow))]
    assert aws.asked == [unhalts.group(shadow)]


class Aws:
    """Auto Scaling's and Systems Manager's answers."""

    def __init__(self, vms=("i-1",), answers=()) -> None:
        self.vms, self.answers, self.sent = vms, list(answers), []
        self.asked: list[str] = []

    def describe_auto_scaling_groups(self, AutoScalingGroupNames):  # noqa: N803 - AWS's name
        self.asked += AutoScalingGroupNames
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


def test_the_shell_names_no_account_an_error_names() -> None:
    aws = Aws()

    def refused(**given):
        raise ConnectionError("arn:aws:iam::123456789012:role/owner may not")

    aws.send_command = refused  # type: ignore[method-assign]
    with pytest.raises(HostUnreached) as raised:
        shell(aws).run("true", 30)
    assert str(raised.value) == "AWS answered ConnectionError"


def test_the_shell_sends_once_and_reads_until_the_script_ends() -> None:
    waits = [{"Status": "Pending"}, ConnectionError("names 123456789012"), {"Status": "InProgress"}]
    aws = Aws(answers=[*waits, {"Status": "Failed", "StandardOutputContent": "said"}])
    assert shell(aws).run("true", 30) == (False, "said")
    (sent,) = aws.sent
    assert sent["InstanceIds"] == ["i-1"] and sent["Parameters"]["commands"] == ["true"]
    # A script that has not started by then never runs, since its caller stops waiting.
    assert sent["TimeoutSeconds"] == 30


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
