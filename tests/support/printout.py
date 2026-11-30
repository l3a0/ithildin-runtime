"""Moving pytest's stack printout later for a test that builds a run taking minutes, for #295.

pyproject.toml's `faulthandler_timeout` starts a thread that prints every
thread's stack once a test has run 10 minutes. That thread reads the other
threads' frames while they run. On 2026-11-29, on uv's CPython 3.12.13 for macOS
arm64, one such read never ended, and the test's own thread waited on it for
good. So the fixtures that can pass 10 minutes on a loaded machine call
`printout_later` first, which moves the printout for the rest of that test to
`LATER` seconds after the call. pytest arms the 10-minute printout again for the
next test, so no other test is touched.

`LATER` sits between two measurements.

1. Test 1's setup took 1,120.85 seconds, about 18.7 minutes, on a laptop running
   the suite's three parts at once, so a run that slow prints nothing.
2. ci.yml's `replication` job has a ceiling of 25 minutes, and its pytest step
   started 9 seconds into the job on #290's runs. Test 1 asks for `traded` within
   about a minute of that, so a hung test 1 prints its stack about 23 minutes
   into the job, before the ceiling ends it.

The price is that a test that is only slow past `LATER` meets the printout's hang
again. On CI that job is minutes from its ceiling anyway, and on a laptop a
person can interrupt it.
"""

from __future__ import annotations

import faulthandler

import pytest

# pytest's own key for the copy of stderr its printout writes to, which output
# capture leaves alone. It is a private module, so an upgrade past the pytest
# uv.lock pins may move it, which fails this file's import loudly.
from _pytest.faulthandler import fault_handler_stderr_fd_key

# How long after `printout_later` the printout fires, in seconds.
LATER = 21 * 60


def printout_later(config: pytest.Config) -> None:
    """Move the printout of the test running now to `LATER` seconds from here.

    Where pytest's printout is off, by `faulthandler_timeout` of 0 or with its
    plugin disabled, this only makes sure it stays off.
    """
    faulthandler.cancel_dump_traceback_later()
    timeout = float(config.getini("faulthandler_timeout") or 0)
    if timeout > 0 and fault_handler_stderr_fd_key in config.stash:
        faulthandler.dump_traceback_later(
            max(LATER, timeout), file=config.stash[fault_handler_stderr_fd_key]
        )
