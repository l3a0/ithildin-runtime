"""Moving pytest's stack printout later for a test that builds a run taking minutes, for #295.

pyproject.toml's `faulthandler_timeout` starts a thread that prints every
thread's stack once a test has run 10 minutes. That thread reads the other
threads' frames while they run. On 2026-11-29, on uv's CPython 3.12.13 for macOS
arm64, one such read never ended, and the test's own thread waited on it for
good. So the fixtures that can pass 10 minutes on a loaded machine call
`printout_later` first, which moves the printout for the rest of that test to
`LATER` seconds after the call. pytest arms the 10-minute printout again for the
next test, so no other test is touched.

`LATER` sits between two bounds, and `tests/test_printout.py` checks the
arithmetic against pyproject.toml and ci.yml. Each figure it rests on names the
run that measured it, and a test cannot see a run grow past it.

1. Test 1's setup took `SLOWEST` seconds, about 18.7 minutes, on a laptop running
   the suite's three parts at once, so a run that slow prints nothing.
2. A hang must print before the ceiling of each CI job that builds one of the
   fixtures. `FIRST_ASKED` bounds when each job first asks for one, in seconds
   into its pytest step, so a hang prints by `FIRST_ASKED + LATER` seconds into
   the step.

The price is that a test that is only slow past `LATER` meets the printout's hang
again. On CI that job is a few minutes from its ceiling anyway, and on a laptop a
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
# The latest each CI job that builds a long fixture first asks for one, in seconds
# into the job's pytest step.
FIRST_ASKED = {
    # xdist's default `--loadscope-reorder` hands out the largest unit first, and the
    # replication group is the only unit with more than one test. So its first test
    # asks for `replicated` once the workers start, which took 16.5 seconds in run
    # 46400531834, and `every_session` is set up, which took 30 to 38 seconds in
    # #298's review.
    "test": 2 * 60,
    # The fourth test asks for `replicated`, after test 1's run and before the step
    # ends. The slowest step measured took 654.70 seconds, with the replication's run
    # built, in run 46342192155. The job passes `-v`, so each run's log shows when
    # each test ended.
    "replication": 11 * 60,
}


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
