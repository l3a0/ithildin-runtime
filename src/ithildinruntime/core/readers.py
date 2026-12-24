"""The pull request that first reads each journal kind only a person writes.

docs/architecture/08-crosscutting-concepts.md's rule on kinds asks that a kind
be read one release before it is written. A worker writes only what its own
release reads, but the `ithildin` tool runs from a person's checkout while the
VM runs the pinned image, so the tool can write a kind the running release
cannot read, and `journal.record_of` halts every fold on such an entry.

So before it appends a kind this table names, the tool asks whether each
release still running, and the pin, contains the pull request named for it.
This repository squash-merges, so a pull request cannot name its own merge
commit. The table names the pull request, and the tool resolves its merge
commit through GitHub. #355's rollback check reads the same table to refuse a
digest that cannot read a kind the journal already holds.

A kind's row never moves to a later pull request, since a release that read it
once reads it for good. A kind whose fields change is a new kind with a row of
its own.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

__all__ = ["READERS", "REPOSITORY"]

# The repository whose pull requests the table names.
REPOSITORY = "l3a0/ithildin-runtime"

# #351's pull request, #363, rewrote `clear` and `stop_cleared` with `by`, and is the first to read
# the four kinds #352 writes.
_TOOL = 363
# #535's pull request reads the kill switch's two named kinds one release before #533's tool
# writes them.
_NAMED = 538
# #874's first pull request reads a person's confirmation of an outside fill one release before the
# tool's `fill confirm` writes it.
_OUTSIDE = 876

READERS: Mapping[str, int] = MappingProxyType(
    {
        "clear": _TOOL,
        "stop_cleared": _TOOL,
        "switch_pull": _TOOL,
        "switch_clear": _TOOL,
        "strategy_off": _TOOL,
        "strategy_on": _TOOL,
        "switch_pull_named": _NAMED,
        "switch_clear_named": _NAMED,
        "outside_fill": _OUTSIDE,
    }
)
