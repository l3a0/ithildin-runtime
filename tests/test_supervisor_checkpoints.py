"""The supervisor's checkpoints of the journal: when it writes them, and what a fault costs.

`Journal.write_checkpoints` says what is stored, and
tests/test_journal_checkpoints.py holds it. Here a supervisor runs a session
whose account's journal is long, and the test reads what it stored, in what
order, and how it ended.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from ithildinruntime.adapters import FolderStore
from ithildinruntime.core import (
    Mode,
    StoreUnavailable,
    journal_entry_key,
    run_stop_key,
    strategy_halt_key,
)
from ithildinruntime.core.keys import checkpoint_key
from ithildinruntime.journal import CHECKPOINT, Journal
from ithildinruntime.runtime.supervisor import (
    EXIT_FAILED,
    EXIT_HALTED,
    EXIT_STALLED,
    EXIT_STOPPED,
    Outcome,
    Supervisor,
)
from tests.support.journals import ACCOUNT, CHAN
from tests.support.long_journal import checkpoint_of, long_journal, write_out
from tests.test_supervisor import BUT_SEND, DECIDED, DEPLOYMENT, TODAY, World

LONG = 2 * CHECKPOINT + 20
ENDS = [CHECKPOINT, 2 * CHECKPOINT]
STOP = run_stop_key(DEPLOYMENT, TODAY.isoformat())
FAULT = "ithildin-supervisor: the journal's checkpoints were not all written: "


class Noting(FolderStore):
    """A folder store that notes each key it creates, and gives no answer for the ones refused."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.created: list[str] = []
        self.refused: tuple[str, ...] = ()
        # The keys read before each blob was created, by the blob's key.
        self.read: list[str] = []
        self.read_before: dict[str, list[str]] = {}

    def get(self, key: str) -> bytes:
        self.read.append(key)
        return super().get(key)

    def create(self, key: str, data: bytes, sha256: str) -> str:
        self._answer(key)
        self.created.append(key)
        self.read_before[key] = list(self.read)
        return super().create(key, data, sha256)

    def list(self, prefix: str, after: str | None = None) -> list[str]:
        self._answer(prefix)
        return super().list(prefix, after)

    def _answer(self, key: str) -> None:
        if key.startswith(self.refused):
            raise StoreUnavailable(key, "503 SlowDown: try later")


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    monkeypatch.setattr("tests.test_supervisor.FolderStore", Noting)
    made = World(tmp_path)
    write_out(long_journal(LONG, checkpoints=False), tmp_path)
    return made


def checkpoints(world: World) -> list[int]:
    return Journal(world.store, ACCOUNT).checkpoints()


@pytest.mark.parametrize("mode", [Mode.SHADOW, Mode.PAPER, Mode.LIVE])
def test_the_checkpoints_are_written_once_the_stop_is_stored(world: World, mode: Mode) -> None:
    world.results()
    outcome = world.supervisor(mode=mode).run(TODAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    kept = [k for k in world.store.created if "/checkpoints/" in k]
    assert kept == [checkpoint_key(ACCOUNT, n) for n in ENDS]
    assert world.store.created[-3:] == [STOP, *kept]
    entries = long_journal(LONG, checkpoints=False)
    for end in ENDS:
        assert world.blob(checkpoint_key(ACCOUNT, end)) == checkpoint_of(entries, end)


@pytest.mark.parametrize("halted", [False, True])
def test_a_restart_reads_the_journal_four_times_before_its_first_heartbeat(
    world: World, halted: bool
) -> None:
    # The wait a killed supervisor gets rests on this count, as 08-crosscutting-concepts.md's
    # `How long a killed supervisor takes to its first heartbeat` works out. A blob in a
    # strategy's halts folder adds a fifth read.
    Journal(world.store, ACCOUNT).write_checkpoints()
    if halted:
        at = DECIDED[TODAY]
        world.put(strategy_halt_key(ACCOUNT, CHAN, "test", "cause", at, 1), b"{}")

    class Killed(BaseException):
        pass

    def kill(world: World) -> None:
        raise Killed

    # The run waits for its decision's results, so its first wait comes after a heartbeat.
    world.on_tick = kill
    with pytest.raises(Killed):
        world.supervisor().run(TODAY)
    world.on_tick = lambda world: None
    assert any(key.startswith("heartbeats/") for key in world.store.created)
    world.timer.at += timedelta(seconds=15)
    world.store.read.clear()
    world.store.created.clear()
    world.results()
    world.supervisor().run(TODAY)
    beats = [key for key in world.store.created if key.startswith("heartbeats/")]
    before = world.store.read_before[beats[0]]
    times = 5 if halted else 4
    # The newest entry has no checkpoint, so each read of the journal takes it from its own key.
    assert before.count(journal_entry_key(ACCOUNT, LONG)) == times
    assert [before.count(checkpoint_key(ACCOUNT, end)) for end in ENDS] == [times] * len(ENDS)
    # An entry a checkpoint holds is read from its own key only as the last one, to prove it.
    assert before.count(journal_entry_key(ACCOUNT, CHECKPOINT - 1)) == 0


def test_a_backtest_writes_none(world: World) -> None:
    world.timer.at = DECIDED[TODAY]
    world.results(run=f"{TODAY}_{TODAY}")
    outcome = world.supervisor(mode=Mode.BACKTEST, span=(TODAY, TODAY)).run(TODAY)
    assert outcome.code == EXIT_STOPPED, outcome.line
    assert checkpoints(world) == []


def test_a_run_that_stores_no_stop_writes_none(world: World) -> None:
    world.results(stages=BUT_SEND)
    outcome = world.supervisor().run(TODAY)
    assert outcome.code in (EXIT_STALLED, EXIT_HALTED), outcome.line
    assert world.blob(STOP) is None and checkpoints(world) == []


@pytest.mark.parametrize("code", [EXIT_HALTED, EXIT_FAILED])
def test_a_stop_refused_at_the_last_read_writes_none(
    world: World, code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every result is stored, and the stop's own read of the run's halt finds one or fails.
    refused = Outcome(code, "no stop")
    monkeypatch.setattr(Supervisor, "_stop", lambda self, *_: refused)
    world.results()
    assert world.supervisor().run(TODAY) == refused
    assert checkpoints(world) == []


def test_a_second_run_after_the_stop_makes_up_a_missed_one_and_then_writes_nothing(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    def said() -> list[str]:
        out, err = capsys.readouterr()
        return [x for x in (out + err).splitlines() if "checkpoints" in x]

    # The page of 2,500 entries sends a person to this line.
    stored = "stored the journal's checkpoints at entries "
    world.results()
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED
    assert said() == [stored + ", ".join(map(str, ENDS))]
    (world.root / checkpoint_key(ACCOUNT, ENDS[0])).unlink()
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED
    assert checkpoints(world) == ENDS
    assert said() == [f"{stored}{ENDS[0]}"]
    world.store.created.clear()
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED
    assert said() == []
    assert [k for k in world.store.created if k.startswith("journal/")] == []


@pytest.mark.parametrize(
    ("refused", "written"),
    [
        (checkpoint_key(ACCOUNT, ENDS[0]), []),
        (checkpoint_key(ACCOUNT, ENDS[1]), ENDS[:1]),
        # The prefix the writer lists, which the start's own view lists too, so it is refused
        # only once the stop is stored.
        ("after the stop", []),
    ],
)
def test_a_store_that_fails_leaves_the_stop_and_the_exit_and_one_line(
    world: World,
    refused: str,
    written: list[int],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world.results()
    if refused == "after the stop":
        create = Noting.create

        def stopping(self: Noting, key: str, data: bytes, sha256: str) -> str:
            tag = create(self, key, data, sha256)
            if key == STOP:
                self.refused = (f"journal/{ACCOUNT}/checkpoints/",)
            return tag

        monkeypatch.setattr(Noting, "create", stopping)
    else:
        world.store.refused = (refused,)
    outcome = world.supervisor().run(TODAY)
    assert (outcome.code, outcome.line) == (
        EXIT_STOPPED,
        f"{TODAY.isoformat()} stopped cleanly",
    )
    world.store.refused = ()
    assert world.blob(STOP) is not None and checkpoints(world) == written
    lines = [x for x in capsys.readouterr().err.splitlines() if x.startswith(FAULT)]
    assert len(lines) == 1 and "503 SlowDown" in lines[0]
    assert world.raised() == []


def test_a_damaged_entry_met_after_the_stop_stores_no_checkpoint_of_it(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    create = Noting.create

    def damaging(self: Noting, key: str, data: bytes, sha256: str) -> str:
        tag = create(self, key, data, sha256)
        if key == STOP:
            path = world.root / journal_entry_key(ACCOUNT, CHECKPOINT + 9)
            path.write_bytes(path.read_bytes() + b"\n")
        return tag

    monkeypatch.setattr(Noting, "create", damaging)
    world.results()
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED
    assert checkpoints(world) == ENDS[:1]
    assert f"entry {CHECKPOINT + 9} is not a canonical" in capsys.readouterr().err


def test_any_error_the_writer_raises_leaves_the_exit(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(self: Journal) -> list[int]:
        raise RuntimeError("a fault of the writer's own")

    monkeypatch.setattr(Journal, "write_checkpoints", broken)
    world.results()
    assert world.supervisor().run(TODAY).code == EXIT_STOPPED
    assert capsys.readouterr().err.count(FAULT) == 1
