"""The hours shadow's and paper's VMs run, held to the work each VM has, for #1008.

`infra/shadow/vm.tf` and `infra/paper/vm/vm.tf` each set `vm_hours`, and two timers of the
VM's group start and stop it by them. Shadow's stop follows its evening's work. Paper's VM ends
itself once the night's work is done, so its stop is the latest a night may run into the
morning. `runtime/deployment.py` and `runtime/units.py` say when the work starts and the
longest it may take. A stop that lands on that work ends it
part way and takes the lines nobody read with it, and a start too close to the run leaves
no time to mend a VM that did not come up. So these read both sides from their own files.

AWS's documentation says a scheduled action can run up to two minutes late, which only ever
moves a stop away from the work, and is part of the room a start leaves.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pytest

from ithildinruntime.runtime import units
from ithildinruntime.runtime.deployment import (
    AFTER_SWEEP_LAST,
    ENVIRONMENTS,
    RELEASE_REPLAY_FIRST,
    RELEASE_REPLAY_GRACE,
    RELEASE_REPLAY_LAST,
    RELEASE_REPLAY_STOP,
    SESSION_STOP,
    SESSION_TIMER,
)

ROOT = Path(__file__).resolve().parents[1]
ROOTS = {
    "shadow": ROOT / "infra" / "shadow" / "vm.tf",
    "paper": ROOT / "infra" / "paper" / "vm" / "vm.tf",
}
DAY = date(2027, 1, 8)
# How long before the run a VM starts, at the least. A VM takes minutes to provision, the
# session-ready check is due 30 minutes after the run's start, and the rest is a person's.
ROOM = timedelta(minutes=30)
# The seconds systemd and Docker may take to start the last unit, past each unit's own limit.
SLACK = timedelta(minutes=1)


def at(clock: time) -> datetime:
    return datetime.combine(DAY, clock)


def hours(name: str) -> tuple[datetime, datetime]:
    """When `name`'s VM starts and stops, as its configuration says."""
    found = re.findall(
        r'^  vm_hours\s*=\s*\{ start = "(\d\d:\d\d)", stop = "(\d\d:\d\d)" \}$',
        ROOTS[name].read_text(),
        re.MULTILINE,
    )
    assert len(found) == 1, name
    start, stop = (at(time.fromisoformat(clock)) for clock in found[0])
    return start, stop


def last_pages() -> timedelta:
    """How long the last send of waiting alarm lines may take, its start included."""
    return timedelta(seconds=units.LAST_PAGES_TIMEOUT) + SLACK


@pytest.mark.parametrize("name", ["shadow", "paper"])
def test_each_vm_starts_with_time_to_mend_a_start_that_failed(name: str) -> None:
    start, _ = hours(name)
    assert start + ROOM <= at(SESSION_TIMER.local)


def test_shadows_vm_outlasts_the_runs_stop_and_its_last_pages() -> None:
    _, stop = hours("shadow")
    ends = at(SESSION_STOP.local) + timedelta(seconds=units.STOP_WAITS + units._STOP_ALLOWANCE)
    assert ends + last_pages() < stop


def test_papers_run_and_its_last_pages_are_over_before_a_night_may_end_the_vm() -> None:
    """The VM ends itself on a try of the night's, and the first is at 18:00."""
    ends = at(SESSION_STOP.local) + timedelta(seconds=units.STOP_WAITS + units._STOP_ALLOWANCE)
    assert ends + last_pages() <= at(time(17, 47)) < at(RELEASE_REPLAY_FIRST.local)


def test_shadows_vm_outlasts_the_evening_steps_last_try_and_its_pages() -> None:
    _, stop = hours("shadow")
    ends = at(AFTER_SWEEP_LAST.local) + timedelta(seconds=units.AFTER_SWEEP_TIMEOUT) + last_pages()
    assert ends <= at(time(21, 55)) < stop
    # The evening step is shadow's alone, so paper's VM may end itself before it.
    unit = "systemd/ithildin-after-sweep.service"
    assert unit in units.host_files(ENVIRONMENTS["shadow"])
    assert unit not in units.host_files(ENVIRONMENTS["paper"])


def test_papers_night_ends_before_its_stop_and_the_stop_before_the_mornings_start() -> None:
    """The stop ends no try part way, and the start raises a group the stop has emptied."""
    start, stop = hours("paper")
    ends = at(RELEASE_REPLAY_STOP.local) + RELEASE_REPLAY_GRACE
    assert at(RELEASE_REPLAY_LAST.local) < ends
    assert ends + timedelta(minutes=10) <= stop
    # AWS may run the stop two minutes late, and the group then ends the VM.
    assert stop + timedelta(minutes=30) <= start
