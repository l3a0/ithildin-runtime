"""What the daily report says of a journal's checkpoints, and of the entries they hold.

A start folds from the checkpoints, so an older entry that is gone halts no
start, and the report's read of every entry is the one check that finds it.
`journal/comparison.py` says which of two faults a checkpoint shows, and
tests/test_journal_checkpoints.py holds each of its findings. Here a session's
report reads such a journal, and the test reads what it paged and stored.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path

import pytest

from ithildinruntime.core import (
    Clears,
    Mode,
    StoreUnavailable,
    journal_entry_key,
    journal_page_claim_key,
)
from ithildinruntime.core.keys import checkpoint_key
from ithildinruntime.core.switch import pull_step
from ithildinruntime.journal import CHECKPOINT, Journal
from ithildinruntime.monitoring import DailyReport
from ithildinruntime.monitoring.alarms import (
    CHECKPOINT_WRONG,
    CHECKPOINTS_BEHIND,
    JOURNAL_MOVED,
    JOURNAL_MOVED_ENTRY,
)
from ithildinruntime.monitoring.report import CLOSED, PAST_WINDOW, UNCOVERED_LIMIT
from tests.support.journals import ACCOUNT, WRITER, Memory, read
from tests.support.long_journal import checkpoint_of, forged, long_journal, lose, put, write_out
from tests.test_daily_report import DEPLOYMENT
from tests.test_monitoring import World
from tests.test_report_figures import MON, TUE, Session, at_open, missing

LONG = 2 * CHECKPOINT + 30


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def journal_of(entries: int = LONG, checkpoints: bool = True) -> Memory:
    return long_journal(entries, at_open(MON), checkpoints)


def reported(world: World, day: date = MON, mode: Mode = Mode.SHADOW) -> DailyReport:
    return Session(world, day, mode).stored().report()


def raised(world: World) -> list[str]:
    """The cause of each page about the journal, with no figure's page."""
    ours = (CHECKPOINT_WRONG, JOURNAL_MOVED, CHECKPOINTS_BEHIND)
    causes = tuple(kind.cause for kind in ours)
    return [a.cause for a in world.channel.alarms if a.cause.startswith(causes)]


def moved(seq: int) -> str:
    return f"{JOURNAL_MOVED.cause}:{ACCOUNT}:{seq}"


def wrong(last: int) -> str:
    return f"{CHECKPOINT_WRONG.cause}:{ACCOUNT}:{last}"


def test_a_whole_journal_pages_nothing_and_shows_every_figure(world: World) -> None:
    write_out(journal_of(), world.root)
    assert missing(reported(world)) == {}
    assert world.channel.alarms == []


def test_a_wrong_checkpoint_pages_once_across_two_sessions(world: World) -> None:
    store = journal_of()
    put(store, CHECKPOINT, b"{}")
    write_out(store, world.root)
    report = reported(world)
    # It costs the report no figure, because the journal's own entries are whole.
    assert missing(report) == {}
    (alarm,) = world.channel.alarms
    assert alarm.cause == wrong(CHECKPOINT)
    assert f"at entry {CHECKPOINT}" in alarm.reason
    assert "no start uses it" in (alarm.step or "") and "The journal ends" not in alarm.reason
    # A page of a wrong checkpoint asks for no halt of the account.
    assert "kill switch" not in alarm.reason + (alarm.step or "")
    claim = journal_page_claim_key(DEPLOYMENT, ACCOUNT, f"checkpoint-{CHECKPOINT}")
    assert (world.root / claim).exists()
    reported(world, TUE)
    assert raised(world) == [wrong(CHECKPOINT)]


def test_a_wrong_checkpoint_past_the_newest_entry_says_where_the_journal_ends(
    world: World,
) -> None:
    store = journal_of()
    put(store, 3 * CHECKPOINT, b"{}")
    write_out(store, world.root)
    reported(world)
    assert raised(world) == [wrong(3 * CHECKPOINT)]
    reason = world.channel.alarms[0].reason
    assert f"The journal ends at entry {LONG}, before it, so compare" in reason


def test_a_wrong_checkpoint_on_the_newest_entry_does_not_say_the_journal_ends_before_it(
    world: World,
) -> None:
    store = journal_of(2 * CHECKPOINT)
    put(store, 2 * CHECKPOINT, b"{}")
    write_out(store, world.root)
    reported(world)
    assert raised(world) == [wrong(2 * CHECKPOINT)]
    assert "The journal ends" not in world.channel.alarms[0].reason


def test_a_journal_that_ends_before_a_wrong_checkpoint_already_paged_pages_again(
    world: World,
) -> None:
    store = journal_of()
    put(store, 2 * CHECKPOINT, b"{}")
    write_out(store, world.root)
    reported(world)
    # No good checkpoint holds these, so this page is all that says they are gone.
    for seq in range(CHECKPOINT + 200, LONG + 1):
        (world.root / journal_entry_key(ACCOUNT, seq)).unlink()
    reported(world, TUE)
    # The journal ends one entry further the next day, and the page is not sent again.
    journal = Journal(world.store, ACCOUNT, WRITER)
    journal.record(journal.view(), read(at_open(MON)), at_open(MON))
    reported(world, TUE + timedelta(days=1))
    assert raised(world) == [wrong(2 * CHECKPOINT)] * 2
    assert "The journal ends" not in world.channel.alarms[0].reason
    assert f"The journal ends at entry {CHECKPOINT + 199}" in world.channel.alarms[-1].reason


def test_a_key_that_is_no_entrys_pages_through_the_figures_it_halts(world: World) -> None:
    store = journal_of()
    store.create(f"journal/{ACCOUNT}/000000000005.json.tmp", b"{}", "")
    write_out(store, world.root)
    # A start folds past it from the checkpoints, so only the figures that read every entry halt.
    assert missing(reported(world)) == {PAST_WINDOW: True, CLOSED: True}
    # Nothing is lost, so no page asks for the kill switch, and each figure's names the key.
    assert raised(world) == []
    assert any("000000000005.json.tmp" in a.reason for a in world.channel.alarms)


def test_a_second_loss_pages_the_day_after_the_first(world: World) -> None:
    store = journal_of()
    lose(store, 7)
    write_out(store, world.root)
    reported(world)
    (world.root / journal_entry_key(ACCOUNT, CHECKPOINT + 3)).unlink()
    reported(world, TUE)
    assert raised(world) == [moved(7), moved(CHECKPOINT + 3)]


def test_the_report_reads_each_entry_once_from_its_own_key(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_out(journal_of(), world.root)
    asked: list[str] = []
    get = world.store.get
    monkeypatch.setattr(world.store, "get", lambda key: (asked.append(key), get(key))[1])
    reported(world)
    assert asked.count(journal_entry_key(ACCOUNT, 7)) == 1


def test_entries_in_good_checkpoints_page_nothing_past_2500(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_out(journal_of(UNCOVERED_LIMIT + 30), world.root)
    reported(world)
    assert raised(world) == []
    listing = world.store.list

    def down(prefix: str, after: str | None = None) -> list[str]:
        if prefix.endswith("/checkpoints/"):
            raise StoreUnavailable(prefix, "no answer")
        return listing(prefix, after)

    # Nobody knows which are good where the store does not list them.
    monkeypatch.setattr(world.store, "list", down)
    reported(world, TUE)
    assert raised(world) == []


def test_entries_past_a_lost_one_still_page_past_2500(world: World) -> None:
    store = journal_of(UNCOVERED_LIMIT + 1, checkpoints=False)
    lose(store, 7)
    write_out(store, world.root)
    reported(world)
    behind = f"{CHECKPOINTS_BEHIND.cause}:{ACCOUNT}:{MON.isoformat()}"
    assert raised(world) == [moved(7), behind]


def test_an_older_entry_that_is_gone_pages_although_every_start_works(world: World) -> None:
    store = journal_of()
    lose(store, 7)
    write_out(store, world.root)
    assert Journal(world.store, ACCOUNT).view().through.seq == LONG
    report = reported(world)
    # The figures that read every entry go missing, as they do with no checkpoint.
    assert missing(report) == {PAST_WINDOW: True, CLOSED: True}
    assert raised(world) == [moved(7)]
    (alarm,) = [a for a in world.channel.alarms if a.cause == moved(7)]
    assert "entry 7 is missing" in alarm.reason
    # Older code reads no checkpoint, so a pull from it could take a lost entry's number.
    checkout = " from a checkout of current main"
    assert pull_step(ACCOUNT, JOURNAL_MOVED_ENTRY) + checkout in alarm.reason
    assert pull_step("<account>", JOURNAL_MOVED_ENTRY) + checkout in (alarm.step or "")
    reported(world, TUE)
    assert raised(world) == [moved(7)]


def _lose_the_newest(store: Memory) -> None:
    lose(store, 2 * CHECKPOINT)


def _lose_it_and_write_on(store: Memory) -> None:
    lose(store, 2 * CHECKPOINT)
    # A start halts on it, so only a release that reads no checkpoint writes on.
    journal = Journal(store, ACCOUNT, WRITER)
    journal.record(journal.view(2 * CHECKPOINT - 1), read(at_open(MON)), at_open(MON))


@pytest.mark.parametrize("lost", [_lose_the_newest, _lose_it_and_write_on])
def test_a_newest_entry_that_is_gone_pages_where_a_checkpoint_holds_it(
    world: World, lost: Callable[[Memory], None]
) -> None:
    store = journal_of(2 * CHECKPOINT)
    lost(store)
    write_out(store, world.root)
    # Where the number is taken again the entries read as a whole journal, so no figure shows the
    # loss. Where it is not, each view halts, and each figure is missing.
    gone = 0 if lost is _lose_it_and_write_on else 5
    assert len(missing(reported(world))) == gone
    assert raised(world) == [moved(2 * CHECKPOINT)]


def test_a_figure_that_halts_partway_leaves_every_checkpoint_compared(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ithildinruntime.core import Halt
    from ithildinruntime.monitoring import report as module

    def halting(journal: Journal, entries: object) -> tuple:
        for entry, _ in entries:  # type: ignore[attr-defined]
            if entry.seq == 12:
                raise Halt("entry 12 leaves a fill in dispute")
        return ()

    store = journal_of()
    put(store, 2 * CHECKPOINT, b"{}")
    write_out(store, world.root)
    monkeypatch.setattr(module, "positions", halting)
    assert missing(reported(world)) == {PAST_WINDOW: True, CLOSED: True}
    assert raised(world) == [wrong(2 * CHECKPOINT)]


def test_a_view_that_halts_leaves_every_checkpoint_compared(world: World) -> None:
    # The view fails before the positions are read at all, so only the finish reads the entries.
    store = journal_of()
    put(store, CHECKPOINT, b"{}")
    lose(store, LONG - 1)
    write_out(store, world.root)
    assert len(missing(reported(world))) == 5
    assert sorted(raised(world)) == sorted([wrong(CHECKPOINT), moved(LONG - 1)])


@pytest.mark.parametrize(
    "key", [checkpoint_key(ACCOUNT, CHECKPOINT), journal_entry_key(ACCOUNT, 9)]
)
def test_a_read_the_store_did_not_answer_names_neither_fault_until_the_next_day(
    world: World, key: str
) -> None:
    store = journal_of()
    put(store, 2 * CHECKPOINT, forged(checkpoint_of(store, 2 * CHECKPOINT), 3))
    if key == journal_entry_key(ACCOUNT, 9):
        found: list[str] = []
    else:
        found = [moved(CHECKPOINT + 4)]
    write_out(store, world.root)
    world.store.unread = key
    reported(world)
    assert raised(world) == found
    world.store.unread = None
    reported(world, TUE)
    assert raised(world) == [moved(CHECKPOINT + 4)]


@pytest.mark.parametrize(
    ("mode", "entries", "pages"),
    [
        (Mode.SHADOW, UNCOVERED_LIMIT, 0),
        (Mode.SHADOW, UNCOVERED_LIMIT + 1, 1),
        (Mode.PAPER, UNCOVERED_LIMIT + 1, 1),
        (Mode.LIVE, UNCOVERED_LIMIT + 1, 1),
        (Mode.BACKTEST, UNCOVERED_LIMIT + 1, 0),
    ],
)
def test_more_than_2500_entries_in_no_good_checkpoint_page_but_on_a_backtest(
    world: World, mode: Mode, entries: int, pages: int
) -> None:
    assert UNCOVERED_LIMIT == 2_500
    write_out(journal_of(entries, checkpoints=False), world.root)
    reported(world, mode=mode)
    assert raised(world) == [f"{CHECKPOINTS_BEHIND.cause}:{ACCOUNT}:{MON.isoformat()}"] * pages


def test_too_many_uncovered_entries_page_again_the_next_session(world: World) -> None:
    write_out(journal_of(UNCOVERED_LIMIT + 1, checkpoints=False), world.root)
    reported(world)
    reported(world, TUE)
    causes = [f"{CHECKPOINTS_BEHIND.cause}:{ACCOUNT}:{d.isoformat()}" for d in (MON, TUE)]
    assert raised(world) == causes


def test_a_backtest_still_pages_a_journal_that_lost_an_entry(world: World) -> None:
    store = journal_of()
    lose(store, 7)
    write_out(store, world.root)
    reported(world, mode=Mode.BACKTEST)
    assert raised(world) == [moved(7)]


def test_a_report_that_cannot_be_written_leaves_the_comparison_made(world: World) -> None:
    store = journal_of()
    put(store, CHECKPOINT, b"{}")
    write_out(store, world.root)
    session = Session(world, MON).stored()
    world.store.refused = f"runs/{DEPLOYMENT}/{session.runs.run}/"
    with pytest.raises(Exception, match="no answer"):
        session.runs.report(session.at, session.stage())
    assert raised(world) == [wrong(CHECKPOINT)]


def test_the_two_faults_share_a_row_and_each_step_says_which_it_is() -> None:
    from ithildinruntime.monitoring.alarms import STEPS

    assert CHECKPOINT_WRONG.row == JOURNAL_MOVED.row
    assert STEPS[CHECKPOINT_WRONG.cause] == CHECKPOINT_WRONG.step
    assert STEPS[JOURNAL_MOVED.cause] == JOURNAL_MOVED.step
    assert CHECKPOINT_WRONG.step != JOURNAL_MOVED.step
    # Its pull stands until the owner has decided how the account goes on.
    assert JOURNAL_MOVED.clears is Clears.OWNER
