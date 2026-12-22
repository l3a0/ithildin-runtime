"""Monitoring's page on a pull of the kill switch whose cancels are done.

Each test drives the watch's tick over a journal and a store in memory, with
the pull's and the plan's stored times set by hand, as `test_switch_late.py`
does for a late pull. The rules are #846's. The count of a page's reason is
held against what execution's own pass journals, over the simulated broker.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from ithildinruntime.adapters.ntfy import monitoring_line, page_of
from ithildinruntime.core import (
    CANCEL_LIMIT,
    SWITCH_STAGE,
    Alarm,
    BlobRef,
    kill_switch_key,
    page_claim_key,
    plan_key,
    pull_part,
    run_stop_key,
)
from ithildinruntime.execution.brokers.faults import ForeignOrder
from ithildinruntime.journal import (
    CancelledBy,
    RowCancelAnswerEntry,
    RowCancelEntry,
    SwitchClearNamedEntry,
    SwitchDoneEntry,
    SwitchPullNamedEntry,
    cancelled_by,
)
from ithildinruntime.monitoring import watch as monitoring_watch
from ithildinruntime.monitoring.alarms import SWITCH_LATE, SWITCH_PULLED, SWITCH_UNREAD
from ithildinruntime.monitoring.watch import Watch
from tests.support.journals import BY, add, cancel, read
from tests.support.journals import cancelled as cancelled_entry
from tests.support.sim_world import ACCOUNT as SIM_ACCOUNT
from tests.support.sim_world import USO
from tests.test_kill_switch import FIRST, SECOND, done_entries, resting, switch
from tests.test_kill_switch import pull as pull_simulated
from tests.test_row_cancel import planted
from tests.test_switch_late import (
    ACCOUNT,
    DEPLOYMENT,
    NONCE,
    PLANNED,
    PULLED,
    RUN,
    World,
)
from tests.test_switch_late import resting as resting_order

SOON = PULLED + timedelta(seconds=20)
LATE = SWITCH_LATE.cause
DONE = SWITCH_PULLED.cause
UNREAD = f"{SWITCH_UNREAD.cause}:{ACCOUNT}"


@pytest.fixture
def world() -> World:
    return World()


def ticked(world: World, watch: Watch, when: datetime) -> list[str]:
    """The cause of each page of the switch pushed so far, once the watch has ticked at `when`."""
    world.timer.at = when
    watch.tick()
    return [c for c in world.channel.causes() if c.startswith("monitoring.switch-")]


def finished(world: World, at: datetime = PULLED, name: str = "owner") -> SwitchPullNamedEntry:
    """A pull whose cancels execution journaled done."""
    entry = world.pull(at, name)
    world.done(entry.switch, entry.pulled_at)
    return entry


def clear(world: World, entry: SwitchPullNamedEntry) -> None:
    add(
        world.journal,
        SwitchClearNamedEntry(entry.switch, entry.pulled_at, entry.name, NONCE, "done", BY),
    )


# Rule 1: the page goes out once the cancels are done, beside the late page and never in its place.


def test_a_pull_pages_once_its_cancels_are_done_and_not_before(world: World) -> None:
    entry = world.pull(PULLED)
    watch = world.watch()
    assert ticked(world, watch, PULLED + timedelta(seconds=10)) == []
    world.done(entry.switch, entry.pulled_at)
    assert ticked(world, watch, SOON) == [DONE]
    # Once, however many ticks follow, and never as late.
    assert ticked(world, watch, SOON + 2 * CANCEL_LIMIT) == [DONE]


def test_a_late_pull_whose_cancels_then_end_pages_as_late_and_then_as_done(world: World) -> None:
    entry = world.pull(PULLED)
    watch = world.watch()
    assert ticked(world, watch, PULLED + CANCEL_LIMIT) == [LATE]
    world.done(entry.switch, entry.pulled_at)
    assert ticked(world, watch, PULLED + 2 * CANCEL_LIMIT) == [LATE, DONE]


def test_a_later_versions_switch_done_covers_the_pull(world: World) -> None:
    world.pull(PULLED)
    world.done('"later"', PULLED + timedelta(seconds=1))
    assert ticked(world, world.watch(), SOON) == [DONE]


# Rule 2: one page for each version of the switch in each run, whichever instance ticks.


def test_the_page_is_claimed_under_the_run_by_the_pulls_version(world: World) -> None:
    entry = finished(world)
    ticked(world, world.watch(), SOON)
    part = monitoring_watch._version_part((entry.switch, entry.pulled_at))
    claim = page_claim_key(DEPLOYMENT, RUN, f"switch-pulled-{part}")
    # The kill switch's drill reads the reason from the claim, by this key and this field.
    assert "/monitoring/pages/switch-pulled-" in claim and claim.endswith("/claim.json")
    (alarm,) = world.channel.alarms
    assert json.loads(world.store.get(claim))["reason"] == alarm.reason


def test_a_restarted_monitoring_pages_no_second_time(world: World) -> None:
    finished(world)
    assert ticked(world, world.watch("monitoring@a"), SOON) == [DONE]
    assert ticked(world, world.watch("monitoring@b"), SOON + timedelta(seconds=10)) == [DONE]


def test_a_switch_still_pulled_in_the_next_run_pages_once_there(world: World) -> None:
    finished(world)
    assert ticked(world, world.watch(), SOON) == [DONE]
    start = PLANNED + timedelta(days=1)
    world.store.put(plan_key(DEPLOYMENT, "2026-12-16"), start)
    watch = Watch(
        pages=world.pages(),
        store=world.store,
        deployment=DEPLOYMENT,
        run="2026-12-16",
        timer=world.timer,
        clock=None,
        record=world.lines.append,
        account=ACCOUNT,
    )
    assert ticked(world, watch, start + timedelta(minutes=1)) == [DONE] * 2
    assert ticked(world, watch, start + timedelta(minutes=5)) == [DONE] * 2


def test_two_pulls_of_two_versions_page_twice(world: World) -> None:
    finished(world, PULLED, "owner")
    finished(world, PULLED + timedelta(seconds=5), "risk")
    assert ticked(world, world.watch(), SOON) == [DONE] * 2


def test_two_entries_of_one_version_page_once_and_make_one_page(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.pull(PULLED, name="owner", tag='"one"')
    world.pull(PULLED, name="risk", tag='"one"')
    world.done('"one"', PULLED)
    watch = world.watch()
    asked: list[str] = []
    page = watch._pages.page
    monkeypatch.setattr(watch._pages, "page", lambda a, c: asked.append(c) or page(a, c))
    assert ticked(world, watch, SOON) == [DONE]
    assert len(asked) == 1


# Rules 3 and 4: the page names its row alone, and the reason carries the rest to the host.


def test_the_page_carries_its_row_and_neither_a_step_nor_what_was_cancelled(world: World) -> None:
    order = resting_order(world)
    entry = finished(world)
    ticked(world, world.watch(), SOON)
    (alarm,) = world.channel.alarms
    assert alarm.step == "" and alarm.row == "Kill switch pulled, and its cancels are done"
    page = page_of(DEPLOYMENT, "monitoring", alarm)
    assert page.title == f"ithildin {DEPLOYMENT}: monitoring.switch-pulled"
    assert page.body.split("\n")[0] == f"{DEPLOYMENT} monitoring: {SWITCH_PULLED.row}"
    for held in (ACCOUNT, order, entry.switch, "Orders the journal", "Orders at the broker"):
        assert held not in page.title + page.body, held


def test_the_monitoring_line_names_the_pull_its_done_and_what_its_cancels_ended(
    world: World,
) -> None:
    resting_order(world)
    entry = world.pull(PULLED)
    pulled = len(list(world.journal.read()))
    world.done(entry.switch, entry.pulled_at)
    done = len(list(world.journal.read()))
    ticked(world, world.watch(), SOON)
    (alarm,) = world.channel.alarms
    line = monitoring_line(alarm)
    assert f"the kill switch of {ACCOUNT} was pulled under the name owner in entry {pulled}" in line
    assert "stored 2026-12-15T15:00:00Z" in line
    assert f"entry {done} says execution's cancels for it are done" in line
    # The journal still holds the order, so a pull that cancelled nothing says none.
    assert "Orders the journal holds that it cancelled: 0." in line
    assert "settled, stamped or not: 0." in line


def test_the_reason_counts_what_executions_own_pass_journals() -> None:
    # Two orders the platform sent rest at the broker, beside one placed there by hand, which the
    # pass can reach only by the broker's id.
    made = resting()
    planted(made, ForeignOrder(USO, Decimal(3), None))
    pull_simulated(made)
    stage = switch(made)
    # A cancel the broker leaves pending is settled by a later pass.
    for _ in range(5):
        if stage(lambda: None) is True:
            break
    (done,) = done_entries(made)
    assert made.states() == {FIRST: "Cancelled", SECOND: "Cancelled"}
    view = made.view()
    version = (done.switch, done.pulled_at)
    assert cancelled_by(view, *version) == CancelledBy(orders=2, rows=1)
    # The rows a reason says, beside the version of the switch the simulated store holds.
    assert made.store.head(kill_switch_key(SIM_ACCOUNT)).stored_at == done.pulled_at
    said = SwitchPullNamedEntry(done.switch, done.pulled_at, "owner", NONCE, False, "stop", BY)
    reason = monitoring_watch._pulled(SIM_ACCOUNT, 1, said, 2, view)
    assert "that it cancelled: 2." in reason and "settled, stamped or not: 1." in reason


def cancelled(world: World, order: str, folder: str | None, stage: str = SWITCH_STAGE) -> None:
    """Cancel an order on a read in `folder`, or with a cause that is no read where it is `None`."""
    cause = 3
    if folder is not None:
        ref = BlobRef(f"{folder}/a-orders-1.json", "0" * 64)
        cause = add(world.journal, replace(read(), stage=stage, ref=ref))
    sent = add(world.journal, cancel(order, "b1", cause=cause))
    add(world.journal, cancelled_entry(order, sent))


def folder_of(tag: str, at: datetime) -> str:
    return f"decisions/x/execution/switch/{pull_part(tag, at)}"


def test_a_cancel_on_a_read_of_the_version_that_covers_the_pull_counts(world: World) -> None:
    order = resting_order(world)
    entry = world.pull(PULLED)
    later = PULLED + timedelta(seconds=1)
    cancelled(world, order, folder_of('"later"', later))
    world.done('"later"', later)
    assert cancelled_by(world.journal.view(), entry.switch, PULLED) == CancelledBy(1, 0)


def test_a_cancel_of_another_pull_counts_for_none_of_this_one(world: World) -> None:
    order = resting_order(world)
    entry = world.pull(PULLED)
    # An earlier pull's cancel, from a folder no `switch_done` of this pull names.
    cancelled(world, order, folder_of('"before"', PULLED - timedelta(hours=1)))
    world.done(entry.switch, entry.pulled_at)
    assert cancelled_by(world.journal.view(), entry.switch, PULLED) == CancelledBy(0, 0)


@pytest.mark.parametrize("stage", ["execution/recover", None])
def test_a_cancel_the_switch_did_not_send_counts_for_none(world: World, stage: str | None) -> None:
    order = resting_order(world)
    entry = world.pull(PULLED)
    folder = None if stage is None else folder_of(entry.switch, PULLED)
    cancelled(world, order, folder, stage or "")
    world.done(entry.switch, entry.pulled_at)
    assert cancelled_by(world.journal.view(), entry.switch, PULLED) == CancelledBy(0, 0)


def test_an_order_the_cancel_has_not_ended_counts_for_none(world: World) -> None:
    order = resting_order(world)
    entry = world.pull(PULLED)
    ref = BlobRef(f"{folder_of(entry.switch, PULLED)}/a-orders-1.json", "0" * 64)
    cause = add(world.journal, replace(read(), stage=SWITCH_STAGE, ref=ref))
    add(world.journal, cancel(order, "b1", cause=cause))
    world.done(entry.switch, entry.pulled_at)
    assert cancelled_by(world.journal.view(), entry.switch, PULLED) == CancelledBy(0, 0)


def test_a_cancel_on_the_pulls_own_read_counts_where_a_later_version_covers_it(
    world: World,
) -> None:
    order = resting_order(world)
    entry = world.pull(PULLED)
    cancelled(world, order, folder_of(entry.switch, PULLED))
    world.done('"later"', PULLED + timedelta(seconds=1))
    assert cancelled_by(world.journal.view(), entry.switch, PULLED) == CancelledBy(1, 0)


def test_each_row_the_pulls_cancels_settled_counts_once_and_no_other_row(world: World) -> None:
    entry = world.pull(PULLED)

    def listed(folder: str) -> int:
        ref = BlobRef(f"{folder}/a-orders-1.json", "0" * 64)
        return add(world.journal, replace(read(), stage=SWITCH_STAGE, ref=ref))

    def row(broker: str, seen: int, attempt: int = 1, outcome: str = "settled") -> None:
        sent = add(world.journal, RowCancelEntry(broker, None, seen, attempt, seen))
        answer = RowCancelAnswerEntry(sent, outcome, "said so", None, False, PULLED)
        add(world.journal, answer)

    before = listed(folder_of('"before"', PULLED - timedelta(hours=1)))
    row("x1", before)
    mine = listed(folder_of(entry.switch, PULLED))
    row("x2", mine)
    row("x2", mine, attempt=2)
    row("x3", mine, outcome="refused")
    world.done(entry.switch, entry.pulled_at)
    assert cancelled_by(world.journal.view(), entry.switch, PULLED) == CancelledBy(0, 1)


# Rule 5: whoever pulled, the page goes out.


@pytest.mark.parametrize("name", ["owner", "risk", "outside-1"])
def test_every_cause_of_a_pull_pages(world: World, name: str) -> None:
    finished(world, name=name)
    assert ticked(world, world.watch(), SOON) == [DONE]


# Rule 6: no time bounds the page, and a pull cleared first pages nothing.


def test_a_pull_after_the_runs_stop_pages_once_its_cancels_are_done(world: World) -> None:
    stopped = PULLED - timedelta(minutes=1)
    world.store.put(run_stop_key(DEPLOYMENT, RUN), stopped)
    finished(world)
    assert ticked(world, world.watch(), SOON) == [DONE]


def test_a_pull_before_the_runs_start_pages_once_its_cancels_are_done(world: World) -> None:
    finished(world, PLANNED - timedelta(hours=15))
    assert ticked(world, world.watch(), PLANNED + timedelta(seconds=10)) == [DONE]


def test_a_pull_cleared_before_a_tick_finds_it_done_pages_nothing(world: World) -> None:
    clear(world, finished(world))
    assert ticked(world, world.watch(), SOON) == []


def test_a_done_with_no_pull_in_the_journal_pages_nothing(world: World) -> None:
    # A switch written by hand carries no pull entry, and execution serves it all the same.
    seq = add(world.journal, read())
    add(world.journal, SwitchDoneEntry('"by-hand"', PULLED, seq))
    assert ticked(world, world.watch(), SOON) == []


# Rule 7: the page delays nothing else in the tick, and its fault stops nothing else.


def test_the_done_page_goes_out_after_the_late_page_the_sweep_and_the_pings(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    finished(world)
    world.pull(PULLED + timedelta(seconds=10), name="risk")
    watch = world.watch()
    order: list[str] = []
    push = world.channel.push

    def pushed(alarm: Alarm) -> None:
        order.append(alarm.cause)
        push(alarm)

    monkeypatch.setattr(world.channel, "push", pushed)
    for part in ("_sweep", "_take_pings"):
        real = getattr(watch, part)
        monkeypatch.setattr(watch, part, lambda now, p=part, r=real: order.append(p) or r(now))
    ticked(world, watch, PULLED + 2 * CANCEL_LIMIT)
    assert order == [LATE, "_sweep", "_take_pings", DONE]


def test_the_done_page_reads_no_journal_of_its_own(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    finished(world)
    watch = world.watch()
    assert watch._journal is not None
    view = watch._journal.view
    reads: list[int] = []
    monkeypatch.setattr(watch._journal, "view", lambda: reads.append(1) or view())
    assert ticked(world, watch, SOON) == [DONE]
    assert len(reads) == 1


def test_a_tick_that_cannot_read_the_journal_pages_from_no_older_view(world: World) -> None:
    entry = world.pull(PULLED)
    watch = world.watch()
    assert ticked(world, watch, PULLED + timedelta(seconds=10)) == []
    world.done(entry.switch, entry.pulled_at)
    world.store.refused.add("journal/")
    assert ticked(world, watch, SOON) == [UNREAD]
    assert watch._view is None
    world.store.refused.clear()
    assert ticked(world, watch, SOON + timedelta(seconds=10)) == [UNREAD, DONE]


@pytest.mark.parametrize("fails_in", ["the count", "the page"])
def test_a_fault_of_one_done_page_pages_unread_and_stops_no_other(
    world: World, monkeypatch: pytest.MonkeyPatch, fails_in: str
) -> None:
    broken = finished(world, name="owner")
    finished(world, PULLED + timedelta(seconds=5), name="risk")
    watch = world.watch()
    faulty = [True]

    if fails_in == "the count":
        count = monitoring_watch.cancelled_by

        def counts(view: object, tag: str, at: datetime) -> CancelledBy:
            if faulty[0] and tag == broken.switch:
                raise RuntimeError("a fault")
            return count(view, tag, at)  # type: ignore[arg-type]

        monkeypatch.setattr(monitoring_watch, "cancelled_by", counts)
    else:
        page = watch._pages.page

        def pages(alarm: Alarm, claim: str) -> object:
            if faulty[0] and "under the name owner" in alarm.reason:
                raise RuntimeError("a fault")
            return page(alarm, claim)

        monkeypatch.setattr(watch._pages, "page", pages)
    assert ticked(world, watch, SOON) == [DONE, UNREAD]
    unread = world.channel.alarms[-1]
    assert "whose cancels are done: RuntimeError: a fault" in unread.reason
    # Once an hour while it lasts, and the pull pages once the fault ends.
    assert ticked(world, watch, SOON + timedelta(minutes=1)) == [DONE, UNREAD]
    faulty[0] = False
    assert ticked(world, watch, SOON + timedelta(minutes=2)) == [DONE, UNREAD, DONE]


def test_a_fault_of_a_done_page_pages_though_a_read_fault_paged_this_hour(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    finished(world)
    world.store.refused.add("journal/")
    watch = world.watch()
    assert ticked(world, watch, SOON) == [UNREAD]
    world.store.refused.clear()

    def fails(*args: object) -> None:
        raise RuntimeError("a fault")

    monkeypatch.setattr(monitoring_watch, "cancelled_by", fails)
    assert ticked(world, watch, SOON + timedelta(seconds=10)) == [UNREAD] * 2


def test_a_fault_of_a_done_page_pages_though_a_late_pages_fault_did_this_hour(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    finished(world)
    world.pull(PULLED + timedelta(seconds=10), name="risk")
    watch = world.watch()
    page = watch._pages.page

    def fails(alarm: Alarm, claim: str) -> object:
        if alarm.cause in (LATE, DONE):
            raise RuntimeError("a fault")
        return page(alarm, claim)

    monkeypatch.setattr(watch._pages, "page", fails)
    assert ticked(world, watch, PULLED + 2 * CANCEL_LIMIT) == [UNREAD] * 2


def test_a_refused_done_page_is_owed_until_the_sweep_pushes_it(world: World) -> None:
    # An owed page withholds the dead-man ping, as every page of monitoring's does.
    finished(world)
    world.channel.refuse = True
    watch = world.watch()
    assert ticked(world, watch, SOON) == []
    (claim,) = watch._pages.owed
    assert "/switch-pulled-" in claim
    world.channel.refuse = False
    world.timer.elapsed += 3600
    assert ticked(world, watch, SOON + timedelta(minutes=5)) == [DONE]
    assert watch._pages.owed == ()
