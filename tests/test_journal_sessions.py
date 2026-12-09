"""Which earlier decisions of a session reached a stage's read, as `earlier_in_session` finds them.

Recover copies the session's valuation from the earliest of them, and the replay
of a later decision reads the same rule. With the drill deciding every 20
minutes, a session holds reads of several stages at several decisions, so only
the stage asked for may count. The case of a decision whose only read is the
sync thread's came from round 10 of PR #592's review.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from ithildinruntime.core import RECOVER_STAGE, SWITCH_STAGE, SYNC_STAGE, BlobRef
from ithildinruntime.journal import ReadEntry, earlier_in_session

# Three of the drill's decisions on 2026-12-08, at 10:00, 10:20 and 10:40 New York time.
FIRST = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)
SECOND = FIRST + timedelta(minutes=20)
THIRD = SECOND + timedelta(minutes=20)
REF = BlobRef("runs/x", "0" * 64)


def read(stage: str, at: datetime) -> ReadEntry:
    return ReadEntry(stage, at, REF, at + timedelta(seconds=1))


def test_a_decision_whose_only_read_is_the_sync_threads_names_no_source() -> None:
    assert earlier_in_session([read(SYNC_STAGE, FIRST)], RECOVER_STAGE, SECOND) == ()


def test_a_decision_whose_only_read_is_the_kill_switchs_names_no_source() -> None:
    assert earlier_in_session([read(SWITCH_STAGE, FIRST)], RECOVER_STAGE, SECOND) == ()


def test_only_the_stages_own_reads_before_the_decision_count_oldest_first() -> None:
    reads = [
        read(RECOVER_STAGE, SECOND),
        read(SYNC_STAGE, FIRST),
        read(RECOVER_STAGE, FIRST),
        read(RECOVER_STAGE, FIRST),
        read(SYNC_STAGE, SECOND),
        # The decision's own read and a later one are not earlier.
        read(RECOVER_STAGE, THIRD),
        read(RECOVER_STAGE, THIRD + timedelta(minutes=20)),
    ]
    assert earlier_in_session(reads, RECOVER_STAGE, THIRD) == (FIRST, SECOND)


def test_the_previous_sessions_reads_and_other_entries_are_skipped() -> None:
    yesterday = FIRST - timedelta(days=1) + timedelta(hours=5, minutes=40)
    # 15:40 New York time the day before, that session's last decision.
    assert yesterday == datetime(2026, 12, 7, 20, 40, tzinfo=UTC)
    reads = [read(RECOVER_STAGE, yesterday), object()]
    assert earlier_in_session(reads, RECOVER_STAGE, SECOND) == ()
