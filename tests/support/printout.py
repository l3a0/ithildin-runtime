"""Moving pytest's stack printout later for a test that builds a run taking minutes, for #295.

pyproject.toml's `faulthandler_timeout` starts a thread that prints every
thread's stack once a test has run 10 minutes. That thread reads the other
threads' frames while they run. On 2026-11-29, on uv's CPython 3.12.13 for macOS
arm64, one such read never ended, and the test's own thread waited on it for
good. So the fixtures that can pass 10 minutes on a loaded machine call
`printout_later` first, which moves the printout for the rest of that test to
`LATER` seconds after the call. pytest arms the 10-minute printout again for the
next test, so no other test is touched.

`LATER` sits between two bounds, which `tests/test_printout.py` holds and checks
against pyproject.toml and ci.yml. They live there rather than here, because this
file is part of the replication cache's key, as below, and tuning a bound should
not make CI build the replication's run again.

1. Test 1's setup took about 18.7 minutes on a laptop running the suite's three
   parts at once, so a run that slow prints nothing.
2. A hang must print before the ceiling of each CI job that builds one of the
   fixtures, so `LATER` plus the latest moment a test in that job sets one up
   stays under it.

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
