"""Moving pytest's stack printout later for a test that builds a run taking minutes, for #295.

pyproject.toml's `faulthandler_timeout` starts a thread that prints every
thread's stack once a test has run 10 minutes. That thread reads the other
threads' frames while they run. On 2026-11-29, on uv's CPython 3.12.13 for macOS
arm64, one such read never ended, and the test's own thread waited on it for
good. So the fixtures that can pass 10 minutes on a loaded machine call
`printout_later` first, which moves the printout for the rest of that test to
`LATER` seconds after the call. pytest arms the 10-minute printout again for the
next test, so no other test is touched.

`LATER` sits between two measurements, which `tests/test_printout.py` checks.

1. Test 1's setup took `SLOWEST` seconds, about 18.7 minutes, on a laptop running
   the suite's three parts at once, so a run that slow prints nothing.
2. A hang must print before the ceiling of each CI job that builds one of the
   fixtures, `test` and `replication`, which are 30 minutes each. Each job's
   pytest step started about 10 seconds into the job on #298's first run. In
   the `replication` job, test 1 asks for `traded` within its first minute, and
   the fourth test asks for `replicated` after test 1's run, which took about 5.5
   minutes in that job. In the `test` job, `tests/test_alpha_replication.py`
   sorts near the start, so xdist hands its group out first. `LATEST_START`
   bounds when either fixture is first asked for, so a hang prints by
   `LATEST_START + LATER` seconds into the step, 28 minutes. That leaves the
   job's first minute, before the step starts, and a minute to spare.

The price is that a test that is only slow past `LATER` meets the printout's hang
again. On CI that job is minutes from its ceiling anyway, and on a laptop a
person can interrupt it. This file is also part of the replication cache's key,
because `tests/support/replication.py` imports it, so a change here makes the
next run build the replication's run again.
"""

from __future__ import annotations

import faulthandler

import pytest

# pytest's own key for the copy of stderr its printout writes to, which output
# capture leaves alone. pytest stores it only while its faulthandler plugin is
# loaded. It is a private module, so an upgrade past the pytest uv.lock pins may
# move it, which fails this file's import loudly.
from _pytest.faulthandler import fault_handler_stderr_fd_key

# How long after `printout_later` the printout fires, in seconds.
LATER = 21 * 60
# Test 1's slowest measured setup, in seconds, on 2026-11-30 at #298's first head.
SLOWEST = 1_120.85
# The latest a long fixture is first asked for, in seconds into a job's pytest step.
LATEST_START = 7 * 60


def printout_later(config: pytest.Config) -> None:
    """Move the printout of the test running now to `LATER` seconds from here.

    Where pytest's printout is off, by `faulthandler_timeout` of 0 or with its
    plugin disabled, this leaves it off. A `faulthandler_timeout` past `LATER`
    stays as it is, and `faulthandler_exit_on_timeout` still ends the run.
    """
    faulthandler.cancel_dump_traceback_later()
    if fault_handler_stderr_fd_key not in config.stash:
        return
    timeout = float(config.getini("faulthandler_timeout") or 0)
    if timeout > 0:
        faulthandler.dump_traceback_later(
            max(LATER, timeout),
            file=config.stash[fault_handler_stderr_fd_key],
            exit=bool(config.getini("faulthandler_exit_on_timeout")),
        )
