"""Which earlier decisions of a session reached a stage's read, by the journal's `read` entries.

Recover reads these to find the session's valuation, and the replay of a later
decision reads them to copy what that recover reads, so the rule lives once.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from ithildinruntime.core import load_sessions

from .entries import ReadEntry

__all__ = ["earlier_in_session"]


def earlier_in_session(reads: Iterable[object], stage: str, at: datetime) -> tuple[datetime, ...]:
    """Each decision before `at` in its session with a `read` entry of `stage`, oldest first.

    A decision belongs to the latest session whose open is at or before it, as
    `Sessions.opened_by` says. Entries that are not `read` entries are skipped,
    so a caller may hand it a whole journal's records.
    """
    table = load_sessions()
    session = table.opened_by(at).day
    return tuple(
        sorted(
            {
                entry.decision_at
                for entry in reads
                if isinstance(entry, ReadEntry)
                and entry.stage == stage
                and entry.decision_at < at
                and table.opened_by(entry.decision_at).day == session
            }
        )
    )
