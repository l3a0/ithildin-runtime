"""The send stage's claim names its runner, and a live runner keeps its stage, for #570.

Shadow and paper each run two execution instances, and both start each
decision's send. The one that claims it sends, and the other waits while the
claim's runner is alive. Every runner here is made up, on one VM and one boot.
`ONE` is execution@1 and `TWO` is execution@2, each at its first start.
"""

from __future__ import annotations

import threading
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from ithildinruntime.core import (
    SEND_STAGE,
    DecisionResult,
    Lease,
    OrderState,
    Stopped,
    account_lease_key,
    claim_key,
    decode,
    encode,
    result_key,
)
from ithildinruntime.execution.alarms import CLAIM_NO_RUNNER, CLAIM_WAIT_LONG
from ithildinruntime.execution.runner import claim_of, read_claim
from ithildinruntime.execution.send import POLL, WAITED_LONG
from ithildinruntime.runtime.execution_worker import HELD_AFTER
from tests.support.recover_world import Polls
from tests.support.send_world import BOOT, CHAN, ONE, TWO, VM, SendWorld
from tests.support.sim_world import ACCOUNT, DEPLOYMENT, FULL, GLD, USO, after, close_of
from tests.support.stop_records import stopped, stops_of

DAYS = [FULL, after(FULL)]
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(DAYS)}, USO: {day: 20 for day in DAYS}}
PAIR = {CHAN: {GLD: 3, USO: -5}}
# The handler execution@2 journals under, which differs from execution@1's.
OTHER = "f" * 32


def ready() -> SendWorld:
    made = SendWorld(CLOSES)
    made.ready(close_of(FULL), PAIR)
    return made


def waiting(made: SendWorld, stops: Path):
    """Execution@1's send stage, while execution@2 holds the decision's claim."""
    made.claimed_by(TWO)
    return made.sender(runner=ONE, stops=stops)


def causes(made: SendWorld, kind: str) -> list[str]:
    return [a.cause for a in made.alarms.alarms if a.cause.startswith(kind)]


# The claim names its runner


def test_the_claim_names_the_runner_and_the_handler_that_wrote_it() -> None:
    made = ready()
    result = made.send_stage(made.sender(runner=ONE))
    assert result.halt is None
    claim = read_claim(made.store.blobs[claim_key(DEPLOYMENT, made.run, made.at)])
    assert claim is not None and claim.runner == ONE
    assert claim.handler == "e" * 32
    assert causes(made, CLAIM_NO_RUNNER.cause) == []


def test_the_lease_names_the_runner_but_its_invocation() -> None:
    made = ready()
    made.account = made.fresh_account(runner=ONE)
    key = account_lease_key(ACCOUNT)
    held: list[Lease] = []
    hooked = made.store.after

    def kept(number: int, op: str, at: str) -> None:
        hooked(number, op, at)
        if at == key and op in ("create", "replace"):
            held.append(decode(made.store.blobs[key], Lease))

    made.store.after = kept
    assert made.send_stage(made.sender(runner=ONE)).halt is None
    taken = [lease for lease in held if lease.handler is not None]
    assert taken
    for lease in taken:
        assert (lease.vm, lease.boot, lease.container, lease.restart_count) == (
            VM,
            BOOT,
            "ithildin-execution-1",
            0,
        )


def test_a_runner_missing_a_fact_takes_the_lease_naming_no_runner() -> None:
    made = ready()
    made.account = made.fresh_account(runner=replace(ONE, vm=None))
    key = account_lease_key(ACCOUNT)
    held: list[Lease] = []
    hooked = made.store.after

    def kept(number: int, op: str, at: str) -> None:
        hooked(number, op, at)
        if at == key and op in ("create", "replace"):
            held.append(decode(made.store.blobs[key], Lease))

    made.store.after = kept
    assert made.send_stage(made.sender(runner=replace(ONE, vm=None))).halt is None
    taken = [lease for lease in held if lease.handler is not None]
    assert taken
    for lease in taken:
        assert (lease.vm, lease.boot, lease.container, lease.restart_count) == (None,) * 4


@pytest.mark.parametrize("fact", ["vm", "boot", "container", "invocation", "restart_count"])
def test_a_runner_missing_a_fact_claims_with_no_runner_and_alarms_naming_the_fact(
    fact: str,
) -> None:
    made = ready()
    partial = replace(ONE, **{fact: None})
    result = made.send_stage(made.sender(runner=partial))
    # It still sends: the claim stops a second call all the same.
    assert result.halt is None and len(made.submits()) == 2
    key = claim_key(DEPLOYMENT, made.run, made.at)
    claim = read_claim(made.store.blobs[key])
    assert claim is not None
    assert (claim.vm, claim.boot, claim.container, claim.invocation, claim.restart_count) == (
        None,
        None,
        None,
        None,
        None,
    )
    assert causes(made, CLAIM_NO_RUNNER.cause) == [f"{CLAIM_NO_RUNNER.cause}:{key}:{ACCOUNT}"]
    (page,) = [s for s in made.alarms.sent if "is claimed with no runner" in s]
    assert fact in page


# A live runner keeps its stage


def test_two_instances_send_each_order_once_and_return_the_same_result(tmp_path: Path) -> None:
    """Execution@2 starts while execution@1 sends, waits, and returns execution@1's result."""
    made = ready()
    stops = stops_of(tmp_path)
    first = made.sender(runner=ONE, stops=stops)
    second = made.sender(
        account=made.fresh_account(writer=OTHER, runner=TWO),
        writer=OTHER,
        runner=TWO,
        stops=stops,
    )
    key = claim_key(DEPLOYMENT, made.run, made.at)
    polled, stored = threading.Event(), threading.Event()
    results: dict[str, DecisionResult] = {}

    def step(number: int) -> bool:
        polled.set()
        # Execution@2 polls until execution@1's result is stored, as two seconds apart.
        stored.wait(10)
        return False

    polls = Polls(step=step, limit=50)

    def run_second() -> None:
        # Stored as the loop stores it, so a halt here would reach execution@1 mid-send.
        results["second"] = made.send_stage(second, polls)

    thread = threading.Thread(target=run_second)
    started: list[int] = []
    hooked = made.store.after

    def after_claim(number: int, op: str, at: str) -> None:
        hooked(number, op, at)
        if op == "create" and at == key and not started:
            # Execution@1 has its claim, and execution@2 starts before it sends.
            started.append(number)
            thread.start()
            while not polled.wait(0.05) and thread.is_alive():
                pass

    made.store.after = after_claim
    try:
        results["first"] = made.send_stage(first)
    finally:
        made.store.after = hooked
        stored.set()
        thread.join(10)
    assert not thread.is_alive()
    assert results["first"].halt is None
    assert polls.polls >= 1
    assert results["second"] == results["first"]
    first_leg, second_leg = sorted(made.states())
    assert made.submits() == [first_leg, second_leg]
    assert made.states() == {first_leg: "Acknowledged", second_leg: "Acknowledged"}
    outcome = made.outcome(results["second"])
    assert [o.state for o in outcome.orders] == [OrderState.ACKNOWLEDGED] * 2


def test_a_wait_stores_nothing_reports_each_poll_and_a_stop_ends_it(tmp_path: Path) -> None:
    made = ready()
    stage = waiting(made, stops_of(tmp_path))
    key = claim_key(DEPLOYMENT, made.run, made.at)
    blobs = dict(made.store.blobs)
    reported: list[int] = []

    def step(number: int) -> bool:
        reported.append(polls.reports)
        return number == 3

    polls = Polls(made.clock, step=step)
    with pytest.raises(Stopped):
        made.send_attempt(stage, polls)
    assert polls.polls == 3 and polls.timeouts == [POLL] * 3
    # Each poll tells the loop the handler is alive, so its heartbeat keeps going.
    assert reported[0] >= 1 and all(b > a for a, b in zip(reported, reported[1:], strict=False))
    assert made.store.blobs == blobs
    assert made.submits() == []
    # A claim is written once, so the wait reads it once.
    assert [op for op, at in made.store.calls if at == key] == ["create", "head", "get"]


def test_a_result_stored_while_waiting_is_returned_unchanged(tmp_path: Path) -> None:
    made = ready()
    stage = waiting(made, stops_of(tmp_path))
    # Execution@2's result, which names no outcome of this process's.
    theirs = made.send_stage(made.sender(writer=OTHER))
    assert theirs.halt is not None
    made.claimed_by(TWO)

    polls = Polls(made.clock)
    assert made.send_attempt(stage, polls) == theirs
    assert polls.polls == 0


def test_a_store_that_cannot_answer_during_the_wait_keeps_the_wait(tmp_path: Path) -> None:
    """A store blip while reading the claim or the result never halts a live runner's decision."""
    made = ready()
    stage = waiting(made, stops_of(tmp_path))
    theirs = made.send_stage(made.sender(writer=OTHER))
    made.claimed_by(TWO)
    key = claim_key(DEPLOYMENT, made.run, made.at)
    result = result_key(DEPLOYMENT, made.run, made.at, SEND_STAGE)
    # The claim's write still answers, and only the reads fail.
    made.store.refuse(("get", key), ("get", result))
    blobs = dict(made.store.blobs)

    def step(number: int) -> bool:
        if number == 3:
            made.store.before = lambda number, op, at: None
        return False

    polls = Polls(made.clock, step=step, limit=10)
    assert made.send_attempt(stage, polls) == theirs
    assert polls.polls == 3
    assert made.store.blobs == blobs


def test_a_claim_unreadable_at_first_is_read_again_and_its_gone_runner_halts(
    tmp_path: Path,
) -> None:
    made = ready()
    stops = stops_of(tmp_path)
    stage = waiting(made, stops)
    key = claim_key(DEPLOYMENT, made.run, made.at)
    made.store.refuse(("get", key))

    def step(number: int) -> bool:
        if number == 2:
            made.store.before = lambda number, op, at: None
            stopped(stops, 2, TWO.invocation)  # type: ignore[arg-type]
        return False

    polls = Polls(made.clock, step=step, limit=10)
    result = made.send_attempt(stage, polls)
    assert polls.polls == 2
    assert result.halt is not None and "whose runner is gone" in result.halt.reason
    assert made.submits() == []


def test_a_runner_gone_during_the_wait_is_taken_over_and_nothing_is_cancelled(
    tmp_path: Path,
) -> None:
    made = ready()
    stops = stops_of(tmp_path)
    stage = waiting(made, stops)

    def step(number: int) -> bool:
        if number == 3:
            # Execution@2 crashed, and the host removed its container.
            stopped(stops, 2, TWO.invocation)  # type: ignore[arg-type]
        return False

    polls = Polls(made.clock, step=step, limit=10)
    result = made.send_attempt(stage, polls)
    assert polls.polls == 3
    assert result.halt is not None
    assert "holds another call's claim, whose runner is gone, so this one sends no new order" in (
        result.halt.reason
    )
    assert "its stage was taken over" in result.halt.reason
    # Nothing was sent, so the takeover has nothing to cancel.
    assert made.submits() == []


def test_a_record_that_does_not_say_removed_keeps_the_wait(tmp_path: Path) -> None:
    made = ready()
    stops = stops_of(tmp_path)
    stage = waiting(made, stops)
    stopped(stops, 2, TWO.invocation, removed=False)  # type: ignore[arg-type]
    polls = Polls(made.clock, step=lambda number: number == 5)
    with pytest.raises(Stopped):
        made.send_attempt(stage, polls)
    assert polls.polls == 5


def test_a_process_handed_no_runner_halts_on_another_calls_claim_and_never_waits() -> None:
    """A backtest or a replay runs one instance, and a wait there would never end."""
    made = ready()
    made.claimed_by(TWO)
    polls = Polls(made.clock)
    result = made.send_attempt(made.sender(), polls)
    assert result.halt is not None and polls.polls == 0
    reason = result.halt.reason
    assert "holds another call's claim, so this one sends nothing" in reason


def test_a_claim_naming_no_runner_reads_as_alive(tmp_path: Path) -> None:
    """Such as one a runner missing a fact wrote."""
    made = ready()
    made.claimed_by(None)
    stage = made.sender(runner=ONE, stops=stops_of(tmp_path))
    polls = Polls(made.clock, step=lambda number: number == 2)
    with pytest.raises(Stopped):
        made.send_attempt(stage, polls)
    assert polls.polls == 2


# How long it waits before it alarms


def test_the_wait_alarms_at_the_same_bound_as_a_held_lease() -> None:
    assert WAITED_LONG == HELD_AFTER == 70.0


@pytest.mark.parametrize(
    ("polled", "alarms"),
    [
        # One poll below the bound: the last check reads 68 seconds waited.
        (35, 0),
        # At it: the last check reads 70 seconds waited, which is not past the bound.
        (36, 0),
        # 72 seconds is past it, and the alarm comes before the next poll.
        (37, 1),
        # Each hour past the first alarm alarms again, at 72 + 3600 seconds.
        (1836, 1),
        (1837, 2),
    ],
)
def test_a_wait_alarms_past_70_seconds_and_again_each_hour(
    tmp_path: Path, polled: int, alarms: int
) -> None:
    made = ready()
    stage = waiting(made, stops_of(tmp_path))
    start = made.clock.elapsed
    polls = Polls(made.clock, step=lambda number: number == polled, limit=polled)
    with pytest.raises(Stopped):
        made.send_attempt(stage, polls)
    assert made.clock.elapsed - start == polled * POLL
    key = claim_key(DEPLOYMENT, made.run, made.at)
    assert (
        causes(made, CLAIM_WAIT_LONG.cause) == [f"{CLAIM_WAIT_LONG.cause}:{key}:{ACCOUNT}"] * alarms
    )
    pages = [s for s in made.alarms.sent if "has waited" in s]
    assert len(pages) == alarms
    for page in pages:
        assert "ithildin-execution-2 on this VM" in page and str(TWO.invocation) in page


# A runner that stored its result and then ended


def theirs_stored(made: SendWorld) -> DecisionResult:
    """Execution@2's own send result, stored as the loop stores it, with its claim kept."""
    result = made.send_stage(made.sender(writer=OTHER))
    made.claimed_by(TWO)
    return result


def test_a_runner_gone_after_storing_its_result_returns_that_result(tmp_path: Path) -> None:
    made = ready()
    stops = stops_of(tmp_path)
    stage = waiting(made, stops)
    theirs = theirs_stored(made)
    stopped(stops, 2, TWO.invocation)  # type: ignore[arg-type]
    paged = len(made.alarms.sent)
    assert made.send_attempt(stage, Polls(made.clock)) == theirs
    assert made.alarms.sent[paged:] == []


def test_a_result_stored_between_the_waits_two_reads_is_returned(tmp_path: Path) -> None:
    """The runner stores its result and ends after the wait read no result, and before it reads
    whether the runner is gone."""
    made = ready()
    stops = stops_of(tmp_path)
    stage = waiting(made, stops)
    key = made.result_key(SEND_STAGE)
    theirs = theirs_stored(made)
    held = made.store.blobs.pop(key)
    made.store._keys.remove(key)
    reads: list[int] = []
    hooked = made.store.after

    def raced(number: int, op: str, at: str) -> None:
        hooked(number, op, at)
        if at == key and not reads:
            reads.append(number)
            made.store.put(key, held)
            stopped(stops, 2, TWO.invocation)  # type: ignore[arg-type]

    made.store.after = raced
    polls = Polls(made.clock, limit=3)
    assert made.send_attempt(stage, polls) == theirs
    assert reads and polls.polls == 0


# What the alarm on a long wait says


def long_page(made: SendWorld, stage) -> str:
    polls = Polls(made.clock, step=lambda number: number == 37, limit=37)
    with pytest.raises(Stopped):
        made.send_attempt(stage, polls)
    (page,) = [s for s in made.alarms.sent if "has waited" in s]
    return page


STEP = (
    "storing no result. If a planned leg may rest unhedged, pull the account's kill switch at "
    f"once, whatever the time, with `ithildin switch pull --account {ACCOUNT} --name claim-wait`. "
    "It cancels every order resting in the account, other strategies' included, and stops the "
    "runner before its next order. An order of a close after a broker's own trade rests alone on "
    "purpose, so it is no reason to pull. Where it can read the journal, `ithildin status` names "
    "each one on its line `<account> close of <strategy>`. Look each planned order up in the "
    "broker's console. Once "
    "the send of each decision already due has ended and the console shows no leg "
    "resting unhedged, clear the entry with "
    f"`ithildin switch clear --account {ACCOUNT} --name claim-wait --reason <why>`, which on "
    "paper waits until the owner has read a passing record of the `named-pulls` drill. "
    "Each has ended once `ithildin status`'s `stage "
    "execution/send` line names the newest decision due, or once no running instance can still "
    "make a send"
)


def test_the_long_wait_names_a_live_runner_on_this_vm(tmp_path: Path) -> None:
    made = ready()
    page = long_page(made, waiting(made, stops_of(tmp_path)))
    assert "in ithildin-execution-2 on this VM" in page and str(TWO.invocation) in page
    assert f"the claim of handler {'f' * 32} in" in page
    assert "whose runner reads as alive" in page and STEP in page
    # The cutoff of the decision's own session, ten minutes before its close.
    cutoff = close_of(FULL) - timedelta(minutes=10)
    assert (
        f"{STEP}. The platform's cancel cutoff is {cutoff:%Y-%m-%d %H:%M} UTC, after which a "
        "closing-auction order may still fill"
    ) in page


def test_the_long_wait_on_another_vms_claim_names_both_vms(tmp_path: Path) -> None:
    made = ready()
    other = replace(TWO, vm="i-0fedcba9876543210")
    made.claimed_by(other)
    ended = tmp_path / "ended"
    ended.write_text("i-0aaaaaaaaaaaaaaaa\n")
    page = long_page(made, made.sender(runner=ONE, stops=stops_of(tmp_path), ended=ended))
    assert f"on another VM, {other.vm}, not this one, {VM}" in page
    assert "the host's list of ended VMs does not name, so its runner reads as alive" in page
    assert STEP in page


def test_the_long_wait_says_so_where_the_list_of_ended_vms_cannot_be_read(tmp_path: Path) -> None:
    made = ready()
    made.claimed_by(replace(TWO, vm="i-0fedcba9876543210"))
    stage = made.sender(runner=ONE, stops=stops_of(tmp_path), ended=tmp_path / "none")
    page = long_page(made, stage)
    assert "list of ended VMs is missing or cannot be read" in page
    assert "no takeover comes until `ithildin-ended.service` writes that list" in page
    assert "does not name" not in page and STEP in page


def test_the_long_wait_on_a_claim_with_no_runner_says_none_can_judge_it(tmp_path: Path) -> None:
    made = ready()
    made.claimed_by(None)
    page = long_page(made, made.sender(runner=ONE, stops=stops_of(tmp_path)))
    assert "names no runner" in page and "no instance can tell" in page and STEP in page


def test_the_long_wait_of_a_process_missing_its_own_facts_says_it_cannot_judge(
    tmp_path: Path,
) -> None:
    made = ready()
    made.claimed_by(TWO)
    stage = made.sender(runner=replace(ONE, vm=None), stops=stops_of(tmp_path))
    page = long_page(made, stage)
    assert "misses some of its own runner's facts" in page and STEP in page


def test_the_long_wait_names_none_of_a_claims_fields_that_are_not_well_formed(
    tmp_path: Path,
) -> None:
    """A claim is read from the store, so a field of the wrong form never reaches a page."""
    made = ready()
    planted = replace(claim_of("dead", OTHER, TWO), vm="i-zz planted", handler="x" * 500)
    made.store.put(claim_key(DEPLOYMENT, made.run, made.at), encode(planted))
    page = long_page(made, made.sender(runner=ONE, stops=stops_of(tmp_path)))
    assert "planted" not in page and "x" * 100 not in page
    assert "names no runner" in page


@pytest.mark.parametrize(
    "handler",
    ["x" * 500, "planted\nALARM line", "e" * 32 + "\nplanted"],
    ids=["long", "newline", "writer-then-more"],
)
def test_the_long_wait_leaves_out_a_malformed_handler_and_still_names_the_runner(
    tmp_path: Path, handler: str
) -> None:
    """The runner's fields are checked by their patterns, and the handler is checked apart."""
    made = ready()
    planted = replace(claim_of("dead", OTHER, TWO), handler=handler)
    made.store.put(claim_key(DEPLOYMENT, made.run, made.at), encode(planted))
    page = long_page(made, made.sender(runner=ONE, stops=stops_of(tmp_path)))
    assert "planted" not in page and "x" * 100 not in page and "handler" not in page
    assert "the claim in ithildin-execution-2 on this VM" in page


def test_the_long_wait_on_a_claim_it_cannot_read_says_so(tmp_path: Path) -> None:
    """A store that will not answer is not a claim that names no runner."""
    made = ready()
    made.claimed_by(TWO)
    made.store.refuse(("get", claim_key(DEPLOYMENT, made.run, made.at)))
    page = long_page(made, made.sender(runner=ONE, stops=stops_of(tmp_path)))
    assert "a claim this call could not read" in page and "names no runner" not in page
    assert STEP in page
