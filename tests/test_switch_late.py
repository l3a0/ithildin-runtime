"""Monitoring's alarm on a pull of the kill switch whose cancels are not done by its deadline.

Each test drives the watch's tick over a journal and a store in memory, with
the pull's and the plan's stored times set by hand. The rules are #662's.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from ithildinruntime.adapters.ntfy import page_of
from ithildinruntime.core import (
    CANCEL_LIMIT,
    Alarm,
    BlobRef,
    Halt,
    Retry,
    Storage,
    StoredBlob,
    StoreUnavailable,
    cancel_cutoff,
    plan_key,
    run_halt_key,
    run_stop_key,
    sha256_of,
    switch_deadline,
)
from ithildinruntime.core import runs as core_runs
from ithildinruntime.journal import (
    Journal,
    SwitchClearEntry,
    SwitchClearNamedEntry,
    SwitchDoneEntry,
    SwitchPullEntry,
    SwitchPullNamedEntry,
    cancels_done,
)
from ithildinruntime.monitoring import alarms as monitoring_alarms
from ithildinruntime.monitoring import watch as monitoring_watch
from ithildinruntime.monitoring.alarms import SWITCH_LATE, SWITCH_UNREAD
from ithildinruntime.monitoring.pages import PAGE_FORMAT, PageClaim, Pages
from ithildinruntime.monitoring.watch import Watch
from ithildinruntime.runtime.ithildin import switches
from tests.support.journals import ACCOUNT as _ACCOUNT
from tests.support.journals import BY, Memory, add, decision, opening, planned, read, route
from tests.test_monitoring import Channel, Timer

DEPLOYMENT = "paper"
RUN = "2026-12-15"
ACCOUNT = _ACCOUNT
# The run's plan is stored before the open, and the session's cancel cutoff is 20:50 UTC.
PLANNED = datetime(2026, 12, 15, 13, 0, tzinfo=UTC)
PULLED = datetime(2026, 12, 15, 15, 0, tzinfo=UTC)
CUTOFF = datetime(2026, 12, 15, 20, 50, tzinfo=UTC)
NONCE = "0f" * 16


class Stored(Memory):
    """A store in memory whose stored times are set per key, and whose reads can be refused."""

    def __init__(self) -> None:
        super().__init__()
        self.times: dict[str, datetime] = {}
        self.refused: set[str] = set()

    def put(self, key: str, at: datetime, data: bytes = b"{}") -> None:
        self.create(key, data, sha256_of(data))
        self.times[key] = at

    def head(self, key: str) -> StoredBlob:
        if any(key.startswith(p) for p in self.refused):
            raise StoreUnavailable(key, "no answer")
        found = super().head(key)
        return StoredBlob(found.ref, found.etag, self.times.get(key, found.stored_at))

    def get(self, key: str) -> bytes:
        if any(key.startswith(p) for p in self.refused):
            raise StoreUnavailable(key, "no answer")
        return super().get(key)

    def list(self, prefix: str, after: str | None) -> list[str]:
        if any(prefix.startswith(p) for p in self.refused):
            raise StoreUnavailable(prefix, "no answer")
        return super().list(prefix, after)


class World:
    def __init__(self) -> None:
        self.store = Stored()
        self.store.put(plan_key(DEPLOYMENT, RUN), PLANNED)
        self.timer = Timer(PLANNED)
        self.channel = Channel()
        self.lines: list[str] = []
        self.journal = Journal(self.store, ACCOUNT, "0" * 32)
        add(self.journal, opening())

    def pages(self, instance: str = "monitoring@a") -> Pages:
        storage = Storage(
            self.store,
            timer=self.timer,
            pause=self.timer.move,
            retry=Retry(timedelta(seconds=2), 0.5, 1.0),
            alerts=Channel(),
            owner_step="check the account at the broker's own site",
        )
        return Pages(
            storage=storage,
            store=self.store,
            alerts=self.channel,
            instance=instance,
            now=self.timer.now,
            record=self.lines.append,
        )

    def watch(self, instance: str = "monitoring@a") -> Watch:
        return Watch(
            pages=self.pages(instance),
            store=self.store,
            deployment=DEPLOYMENT,
            run=RUN,
            timer=self.timer,
            clock=None,
            record=self.lines.append,
            account=ACCOUNT,
        )

    def pull(self, at: datetime, name: str = "owner", tag: str = "") -> SwitchPullNamedEntry:
        entry = SwitchPullNamedEntry(tag or f'"v-{at:%H%M%S}"', at, name, NONCE, False, "stop", BY)
        add(self.journal, entry)
        return entry

    def done(self, tag: str, at: datetime) -> None:
        seq = add(self.journal, read())
        add(self.journal, SwitchDoneEntry(tag, at, seq))

    def late(self) -> list[str]:
        return [
            c.partition(":")[0]
            for c in self.channel.causes()
            if c.startswith(("monitoring.switch-late", "monitoring.switch-unread"))
        ]


def ticked(world: World, watch: Watch, when: datetime) -> list[str]:
    world.timer.at = when
    watch.tick()
    return world.late()


def late_alarms(world: World) -> list:
    return [a for a in world.channel.alarms if a.cause.startswith("monitoring.switch-late")]


@pytest.fixture
def world() -> World:
    return World()


# Rule 1: the deadline is `core.switch_deadline`, 2 minutes or the session's cancel cutoff, which
# the tool reads too for a pull before the cutoff.


def test_a_pull_pages_at_two_minutes_and_not_a_second_before(world: World) -> None:
    world.pull(PULLED)
    watch = world.watch()
    assert ticked(world, watch, PULLED + CANCEL_LIMIT - timedelta(seconds=1)) == []
    assert ticked(world, watch, PULLED + CANCEL_LIMIT) == ["monitoring.switch-late"]
    # Once, however many ticks follow.
    assert ticked(world, watch, PULLED + 2 * CANCEL_LIMIT) == ["monitoring.switch-late"]


def test_a_pull_a_minute_before_the_cutoff_pages_at_the_cutoff(world: World) -> None:
    assert cancel_cutoff(PULLED) == CUTOFF
    world.pull(CUTOFF - timedelta(minutes=1))
    watch = world.watch()
    assert ticked(world, watch, CUTOFF - timedelta(seconds=1)) == []
    assert ticked(world, watch, CUTOFF) == ["monitoring.switch-late"]


def test_a_pull_at_the_cutoff_has_two_minutes(world: World) -> None:
    assert switch_deadline(CUTOFF) == CUTOFF + CANCEL_LIMIT
    world.pull(CUTOFF)
    watch = world.watch()
    assert ticked(world, watch, CUTOFF + CANCEL_LIMIT - timedelta(seconds=1)) == []
    assert ticked(world, watch, CUTOFF + CANCEL_LIMIT) == ["monitoring.switch-late"]


def test_a_session_table_that_cannot_place_the_pull_gives_the_whole_limit(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unplaced(at: datetime) -> datetime:
        raise Halt("the session table holds no session for the day")

    monkeypatch.setattr(monitoring_watch, "switch_deadline", unplaced)
    world.pull(PULLED)
    watch = world.watch()
    assert ticked(world, watch, PULLED + CANCEL_LIMIT - timedelta(seconds=1)) == []
    assert ticked(world, watch, PULLED + CANCEL_LIMIT) == ["monitoring.switch-late"]


def test_a_pull_past_the_cutoff_has_two_minutes(world: World) -> None:
    world.pull(CUTOFF + timedelta(minutes=5))
    watch = world.watch()
    assert ticked(world, watch, CUTOFF + timedelta(minutes=6)) == []
    assert ticked(world, watch, CUTOFF + timedelta(minutes=7)) == ["monitoring.switch-late"]


def test_the_tool_and_monitoring_read_one_deadline_and_one_covering_rule() -> None:
    assert switches.switch_deadline is core_runs.switch_deadline
    assert monitoring_watch.switch_deadline is core_runs.switch_deadline
    assert monitoring_watch.cancels_done is cancels_done
    assert switches.cancels_done is cancels_done
    assert switch_deadline(PULLED) == PULLED + CANCEL_LIMIT


def test_the_tools_covering_rule_is_the_journals(world: World) -> None:
    pull = world.pull(PULLED)
    world.done('"later"', PULLED + timedelta(seconds=1))
    view = world.journal.view()
    blob = StoredBlob(BlobRef("k", "0" * 64), pull.switch, pull.pulled_at)
    assert switches._done(view, blob) == cancels_done(view, pull.switch, pull.pulled_at)
    assert switches._done(view, blob) is not None


# Rule 2: a pull before the run's start counts from the start, and a halt pauses nothing.


def test_an_overnight_pull_counts_from_the_runs_start(world: World) -> None:
    world.pull(PLANNED - timedelta(hours=15))
    watch = world.watch()
    assert ticked(world, watch, PLANNED + timedelta(seconds=10)) == []
    assert ticked(world, watch, PLANNED + CANCEL_LIMIT - timedelta(seconds=1)) == []
    assert ticked(world, watch, PLANNED + CANCEL_LIMIT) == ["monitoring.switch-late"]
    (alarm,) = late_alarms(world)
    assert "counted from the run's start" in alarm.reason


def test_a_pull_after_the_runs_stop_waits_for_the_next_run(world: World) -> None:
    stopped = datetime(2026, 12, 15, 21, 30, tzinfo=UTC)
    world.store.put(run_stop_key(DEPLOYMENT, RUN), stopped)
    world.pull(stopped + timedelta(seconds=1))
    watch = world.watch()
    assert ticked(world, watch, stopped + timedelta(hours=1)) == []


def test_a_pull_in_the_second_of_the_runs_stop_counts_in_this_run(world: World) -> None:
    stopped = datetime(2026, 12, 15, 21, 30, tzinfo=UTC)
    world.store.put(run_stop_key(DEPLOYMENT, RUN), stopped)
    world.pull(stopped)
    watch = world.watch()
    assert ticked(world, watch, stopped + CANCEL_LIMIT) == ["monitoring.switch-late"]


def test_a_pull_before_the_runs_stop_still_pages_after_it(world: World) -> None:
    stopped = datetime(2026, 12, 15, 21, 30, tzinfo=UTC)
    world.store.put(run_stop_key(DEPLOYMENT, RUN), stopped)
    world.pull(stopped - timedelta(seconds=30))
    watch = world.watch()
    assert ticked(world, watch, stopped + timedelta(minutes=2)) == ["monitoring.switch-late"]


def test_a_pull_during_a_runs_halt_still_pages(world: World) -> None:
    world.store.put(run_halt_key(DEPLOYMENT, RUN), PULLED - timedelta(minutes=1))
    world.pull(PULLED)
    watch = world.watch()
    assert ticked(world, watch, PULLED + CANCEL_LIMIT) == ["monitoring.switch-late"]


# Rule 3: monitoring reads each pull from the journal, the old kind too.


def test_an_old_unnamed_pull_pages_too(world: World) -> None:
    add(world.journal, SwitchPullEntry('"old"', PULLED, "stop", BY))
    watch = world.watch()
    assert ticked(world, watch, PULLED + CANCEL_LIMIT) == ["monitoring.switch-late"]


# Rule 4: the deadline ends on the cancels done or on the pull's clear.


def test_the_pulls_own_switch_done_ends_its_deadline(world: World) -> None:
    pull = world.pull(PULLED)
    world.done(pull.switch, pull.pulled_at)
    watch = world.watch()
    assert ticked(world, watch, PULLED + timedelta(hours=1)) == []


def test_a_later_versions_switch_done_ends_its_deadline(world: World) -> None:
    world.pull(PULLED)
    world.done('"later"', PULLED + timedelta(seconds=1))
    watch = world.watch()
    assert ticked(world, watch, PULLED + timedelta(hours=1)) == []


def test_another_versions_switch_done_in_the_same_second_ends_nothing(world: World) -> None:
    world.pull(PULLED)
    world.done('"same-second"', PULLED)
    watch = world.watch()
    assert ticked(world, watch, PULLED + CANCEL_LIMIT) == ["monitoring.switch-late"]


def test_a_cleared_pull_pages_nothing(world: World) -> None:
    pull = world.pull(PULLED)
    add(
        world.journal,
        SwitchClearNamedEntry(pull.switch, pull.pulled_at, pull.name, NONCE, "done", BY),
    )
    watch = world.watch()
    assert ticked(world, watch, PULLED + timedelta(hours=1)) == []


def test_a_pull_then_a_clear_then_a_pull_each_start_their_own_deadline(world: World) -> None:
    first = world.pull(PULLED)
    add(
        world.journal,
        SwitchClearNamedEntry(first.switch, first.pulled_at, first.name, NONCE, "done", BY),
    )
    again = PULLED + timedelta(minutes=1)
    world.pull(again)
    watch = world.watch()
    assert ticked(world, watch, PULLED + CANCEL_LIMIT) == []
    assert ticked(world, watch, again + CANCEL_LIMIT) == ["monitoring.switch-late"]


def test_a_pull_in_doubt_beside_a_clear_of_another_version_still_pages(world: World) -> None:
    # A clear of another tag in the pull's own second leaves the pull in doubt, which reads as
    # standing, so a missed page is never the cost of the doubt.
    world.pull(PULLED, tag='"mine"')
    add(world.journal, SwitchClearEntry('"other"', PULLED, "done", BY))
    watch = world.watch()
    assert ticked(world, watch, PULLED + CANCEL_LIMIT) == ["monitoring.switch-late"]


# Rule 5: no state on the VM, one page for each pull's version.


def test_two_late_pulls_of_two_causes_page_twice(world: World) -> None:
    world.pull(PULLED, name="owner")
    world.pull(PULLED + timedelta(seconds=20), name="risk")
    watch = world.watch()
    assert ticked(world, watch, PULLED + timedelta(minutes=3)) == ["monitoring.switch-late"] * 2


def test_two_pulls_of_one_tag_at_two_times_page_twice(world: World) -> None:
    world.pull(PULLED, name="owner", tag='"same"')
    world.pull(PULLED + timedelta(minutes=1), name="risk", tag='"same"')
    watch = world.watch()
    assert ticked(world, watch, PULLED + timedelta(minutes=4)) == ["monitoring.switch-late"] * 2


def test_two_entries_of_one_version_page_once(world: World) -> None:
    world.pull(PULLED, name="owner", tag='"one"')
    world.pull(PULLED, name="risk", tag='"one"')
    watch = world.watch()
    assert ticked(world, watch, PULLED + CANCEL_LIMIT) == ["monitoring.switch-late"]


def test_a_second_monitoring_started_mid_deadline_pages_once_between_the_two(
    world: World,
) -> None:
    world.pull(PULLED)
    first = world.watch("monitoring@a")
    assert ticked(world, first, PULLED + timedelta(seconds=30)) == []
    second = world.watch("monitoring@b")
    assert ticked(world, second, PULLED + CANCEL_LIMIT) == ["monitoring.switch-late"]
    assert ticked(world, first, PULLED + CANCEL_LIMIT + timedelta(seconds=10)) == [
        "monitoring.switch-late"
    ]


# Rule 6: one page, with a fixed step, that names no order.


def resting(world: World) -> str:
    """Rest one acknowledged order in the journal, and give its id."""
    order = planned(1, 5)
    add(world.journal, read())
    add(world.journal, decision(order))
    for record in route("Acknowledged", order, decided=3):
        add(world.journal, record)
    return order.client_order_id


def test_the_page_carries_the_row_title_and_the_step_and_no_order(world: World) -> None:
    order = resting(world)
    world.pull(PULLED)
    watch = world.watch()
    ticked(world, watch, PULLED + CANCEL_LIMIT)
    (alarm,) = late_alarms(world)
    assert alarm.step == SWITCH_LATE.step
    assert "broker's own site" in alarm.step and "leave the kill switch pulled" in alarm.step
    assert "pull the switch again at once" in alarm.step
    page = page_of(DEPLOYMENT, "monitoring", alarm)
    first = page.body.split("\n")[0]
    assert first == f"{DEPLOYMENT} monitoring: {SWITCH_LATE.row}. {SWITCH_LATE.step}"
    assert ACCOUNT not in page.body and order not in page.body
    # The reason names the account, the pull and the open order, and `NtfyAlerts` writes it to
    # the MONITORING line of the host's journal instead.
    assert ACCOUNT in alarm.reason and "entry" in alarm.reason and order in alarm.reason
    assert "may still be cancelling or may have stopped" in alarm.reason


def test_a_claim_pushed_again_keeps_the_kinds_step() -> None:
    alarm = SWITCH_LATE("the reason")
    claim = PageClaim(
        PAGE_FORMAT,
        "monitoring@a",
        PULLED,
        "00",
        alarm.cause,
        alarm.reason,
        alarm.section,
        alarm.row,
        alarm.first,
        alarm.clears.value,
    )
    assert claim.alarm() == alarm
    scoped = SWITCH_LATE("the reason", scope="an-account")
    assert replace(claim, cause=scoped.cause).alarm() == scoped
    assert monitoring_alarms.STEPS == {
        kind.cause: kind.step
        for kind in (
            SWITCH_LATE,
            SWITCH_UNREAD,
            monitoring_alarms.CHECKPOINT_WRONG,
            monitoring_alarms.JOURNAL_MOVED,
            monitoring_alarms.PAPER_DIFFERS,
            monitoring_alarms.RELEASE_DIFFERS,
        )
    }


# Rule 7: a read that fails pages.


@pytest.mark.parametrize(
    "refused", ["journal/", plan_key(DEPLOYMENT, RUN), run_stop_key(DEPLOYMENT, RUN)]
)
def test_a_journal_plan_or_stop_monitoring_cannot_read_pages_once_an_hour(
    world: World, refused: str
) -> None:
    world.store.put(run_stop_key(DEPLOYMENT, RUN), datetime(2026, 12, 15, 21, 30, tzinfo=UTC))
    world.pull(PULLED)
    world.store.refused.add(refused)
    watch = world.watch()
    assert ticked(world, watch, PULLED) == ["monitoring.switch-unread"]
    assert ticked(world, watch, PULLED + timedelta(minutes=10)) == ["monitoring.switch-unread"]
    assert ticked(world, watch, PULLED + timedelta(hours=1)) == ["monitoring.switch-unread"] * 2


@pytest.mark.parametrize("error", [Halt("entry 3 does not chain"), RuntimeError("a fault")])
def test_a_journal_that_halts_or_a_check_that_raises_pages(
    world: World, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    world.pull(PULLED)
    watch = world.watch()

    def fails(*args: object) -> None:
        raise error

    if isinstance(error, Halt):
        monkeypatch.setattr(watch._journal, "view", fails)
    else:
        monkeypatch.setattr(monitoring_watch, "cancels_done", fails)
    assert ticked(world, watch, PULLED + CANCEL_LIMIT) == ["monitoring.switch-unread"]
    (alarm,) = [a for a in world.channel.alarms if a.cause.startswith("monitoring.switch-unread")]
    assert alarm.step == SWITCH_UNREAD.step and "broker's own site" in alarm.step
    assert "a late cancel may get no page of its own" in alarm.step
    assert "restore monitoring's read" in alarm.step
    assert "broker's own site each time the switch is pulled" in alarm.step
    if isinstance(error, Halt):
        assert "entry 3 does not chain" in alarm.reason
    else:
        assert "the kill switch's pulls" in alarm.reason and "RuntimeError: a fault" in alarm.reason


@pytest.mark.parametrize("error", [ValueError("a bad claim"), RuntimeError("a bad claim")])
def test_a_fault_paging_one_late_pull_pages_unread_and_stops_no_other(
    world: World, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    world.pull(PULLED, name="owner")
    world.pull(PULLED + timedelta(seconds=20), name="risk")
    watch = world.watch()
    page = watch._pages.page
    failed: list[str] = []

    def fails(alarm: Alarm, claim: str) -> object:
        if alarm.cause.startswith("monitoring.switch-late") and not failed:
            failed.append(alarm.reason)
            raise error
        return page(alarm, claim)

    monkeypatch.setattr(watch._pages, "page", fails)
    assert ticked(world, watch, PULLED + timedelta(minutes=3)) == [
        "monitoring.switch-late",
        "monitoring.switch-unread",
    ]
    (unread,) = [a for a in world.channel.alarms if a.cause.startswith("monitoring.switch-unread")]
    said = f"{type(error).__name__}: a bad claim"
    assert "a page of a late pull" in unread.reason and said in unread.reason


def test_a_fault_paging_a_late_pull_pages_though_a_read_fault_paged_this_hour(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.store.refused.add("journal/")
    world.pull(PULLED)
    watch = world.watch()
    assert ticked(world, watch, PULLED) == ["monitoring.switch-unread"]
    world.store.refused.clear()
    page = watch._pages.page

    def fails(alarm: Alarm, claim: str) -> object:
        if alarm.cause.startswith("monitoring.switch-late"):
            raise RuntimeError("a bad claim")
        return page(alarm, claim)

    monkeypatch.setattr(watch._pages, "page", fails)
    assert ticked(world, watch, PULLED + CANCEL_LIMIT) == ["monitoring.switch-unread"] * 2


def test_a_watch_handed_no_account_reads_no_pull(world: World) -> None:
    world.pull(PULLED)
    watch = Watch(
        pages=world.pages(),
        store=world.store,
        deployment=DEPLOYMENT,
        run=RUN,
        timer=world.timer,
        clock=None,
        record=world.lines.append,
    )
    assert ticked(world, watch, PULLED + timedelta(hours=1)) == []


def test_monitorings_worker_hands_its_watch_the_deployments_account(world: World) -> None:
    from types import SimpleNamespace

    from ithildinruntime.core import Mode
    from ithildinruntime.runtime.monitoring_worker import MonitoringWorker
    from tests.test_monitoring import TABLE

    world.pull(PULLED)
    plan = SimpleNamespace(run=RUN, release="r1", decisions=[], pings=())
    pages = world.pages()
    made = MonitoringWorker(
        mode=Mode.PAPER,
        storage=pages._storage,
        store=world.store,
        alerts=world.channel,
        timer=world.timer,
        clock=None,
        plan=plan,  # type: ignore[arg-type]
        deployment=DEPLOYMENT,
        table=TABLE,
        record=world.lines.append,
        account=ACCOUNT,
    )
    assert made.watch is not None
    assert ticked(world, made.watch, PULLED + CANCEL_LIMIT) == ["monitoring.switch-late"]
