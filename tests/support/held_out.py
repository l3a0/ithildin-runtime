"""A made-up held-out window, for the tests of the step that loads one.

`World` holds what `runtime.held_out_load.load` reads: a git checkout with the
list, one strategy, a written test and a listing of saved split answers, what
GitHub answers of it, a lake of made-up bars, and a store holding the saved
answer. Every bar is drawn by tests/support/made_lake.py and falls in 2010, so
no price of the tracked window is in it.
"""

from __future__ import annotations

import hashlib
import subprocess
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path

from ithildinruntime.adapters import FolderBucket
from ithildinruntime.core import BlobStore, InstrumentId
from ithildinruntime.data.held_out import parse_held_out
from ithildinruntime.runtime import held_out_load as step
from ithildinruntime.runtime.save_answer import COPY_PREFIX
from tests.support import lake as lakes
from tests.support import made_lake as made
from tests.support import splits as recorded
from tests.test_data_source import Clock, Counting, Timer

GLD, USO = InstrumentId("GLD"), InstrumentId("USO")
# The lake holds sessions on both sides of the window, so a read past either end finds a bar.
DAYS = made.days(date(2010, 3, 1), date(2010, 7, 30))
FIRST, LAST = date(2010, 4, 1), date(2010, 6, 30)
WINDOW = made.days(FIRST, LAST)
LOOKBACK = 5
AS_OF = date(2010, 12, 1)
WALKS = {"GLD": made.walk(DAYS, 1, 110.0, 0.004), "USO": made.walk(DAYS, 2, 36.0, 0.004)}
SHA = {
    ticker: hashlib.sha256(made._csv(ticker, closes)).hexdigest()
    for ticker, closes in WALKS.items()
}
ANSWER = b'{"made up": true}\n'
WRITTEN, OTHER_WRITTEN = "docs/written-test.md", "docs/other-test.md"
LIST_PATH = "src/ithildinruntime/data/held_out.toml"
ANSWERS_PATH = "src/ithildinruntime/data/split_answers.csv"

STRATEGY = f"""\
instruments = ["GLD", "USO"]
[data]
lookback = {LOOKBACK}
stale_lag = 0
spike_multiple = {{spike}}
[data.first_sessions]
GLD = {DAYS[0]}
USO = {DAYS[0]}
"""


def window(
    name: str = "made-up",
    first: date = FIRST,
    last: date = LAST,
    instruments: tuple[str, ...] = ("GLD", "USO"),
    supersedes: str | None = None,
    sha: dict[str, str] = SHA,
) -> str:
    """One window of a list, as the file writes it."""
    lines = [
        "[[window]]",
        f'name = "{name}"',
        f"instruments = [{', '.join(repr(i) for i in instruments)}]",
        f"first = {first}",
        f"last = {last}",
        "added = 2026-12-26",
        'ruling = "made up"',
    ]
    if supersedes is not None:
        lines.append(f'supersedes = "{supersedes}"')
    lines.append("[window.bars]")
    lines += [f'{i} = {{ source = "made-up {i}", sha256 = "{sha[i]}" }}' for i in instruments]
    return "\n".join(lines) + "\n"


def read(
    first: object = FIRST,
    last: object = LAST,
    instruments: tuple[str, ...] = ("GLD",),
    settings: tuple[str, ...] = (),
) -> str:
    """One listed read. A bound given as text is written as text, such as `unknown`."""

    def bound(value: object) -> str:
        return f'"{value}"' if isinstance(value, str) else str(value)

    return (
        "[[read]]\n"
        f"instruments = [{', '.join(repr(i) for i in instruments)}]\n"
        f"first = {bound(first)}\nlast = {bound(last)}\n"
        "made_from = 2026-11-24\nmade_to = 2026-11-24\n"
        'computed = "a made-up figure"\nreturns = false\n'
        f"settings = [{', '.join(repr(s) for s in settings)}]\n"
        'where = "made up"\n'
    )


def listed_load(
    stored: step.StoredLoad, sha: str | None = None, at: str = "2026-12-26T12:00:00Z"
) -> str:
    """The row that names a stored load."""
    return (
        "[[load]]\n"
        f'number = {stored.record.number}\nsha256 = "{sha or stored.sha256}"\n'
        f'stored_at = {at}\nwhere = "made up"\n'
    )


class FakeGitHub:
    """GitHub's answers about one checkout: the commits it holds, and `main`'s files."""

    def __init__(self) -> None:
        self.commits: set[str] = set()
        self.head = "0" * 40
        self.files: dict[str, bytes] = {}
        self.changed: dict[str, str] = {}
        self.down: Exception | None = None

    def _answer(self) -> None:
        if self.down is not None:
            raise self.down

    def main_head(self) -> str:
        self._answer()
        return self.head

    def holds(self, commit: str) -> bool:
        self._answer()
        return commit in self.commits

    def file(self, path: str, commit: str) -> bytes | None:
        self._answer()
        assert commit == self.head
        return self.files.get(path)

    def last_change(self, path: str) -> str | None:
        self._answer()
        return self.changed.get(path)


def git(checkout: Path, *argv: str) -> str:
    named = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
    done = subprocess.run(
        ["git", *named, "-C", str(checkout), *argv], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


class World:
    """A checkout, a lake and a store that one load, or several, run over."""

    def __init__(self, root: Path, lake: Path, store: BlobStore) -> None:
        self.root = root
        self.checkout = root / "checkout"
        self.lake = lake
        # Every key the step reads of the lake, so a test can say no price was read.
        self.bucket = Counting(FolderBucket(lake))
        self.store = store
        self.github = FakeGitHub()
        self.checkout.mkdir()
        git(self.checkout, "init", "--quiet", "--initial-branch=main")
        for strategy, spike in (("chan", 10), ("other", 11)):
            self.write(f"src/ithildinruntime/strategies/{strategy}.toml", STRATEGY, spike=spike)
        self.write(WRITTEN, "# A written test\n")
        self.write(OTHER_WRITTEN, "# Another written test\n")
        sha = hashlib.sha256(ANSWER).hexdigest()
        self.write(ANSWERS_PATH, recorded.listing(sha))
        self.answer = COPY_PREFIX + "2026-11-27/made-up-0.json"
        store.create(self.answer, ANSWER, sha)
        self.listing(window())
        self._mirrors = 0

    def write(self, path: str, text: str, **values: object) -> None:
        held = self.checkout / path
        held.parent.mkdir(parents=True, exist_ok=True)
        held.write_text(text.format(**values) if values else text)

    def answered(self, *shas: str) -> None:
        """Write a listing of these saved answers, oldest first, and merge it."""
        self.write(ANSWERS_PATH, recorded.listing(*shas))
        self.merge()

    def listing(self, *entries: str) -> None:
        """Write the list, and merge it."""
        self.write(LIST_PATH, "\n".join(entries))
        self.merge()

    def merge(self) -> None:
        """Commit the checkout, and have GitHub's `main` hold it."""
        git(self.checkout, "add", "--all")
        git(self.checkout, "commit", "--quiet", "--allow-empty", "--message", "made up")
        head = git(self.checkout, "rev-parse", "HEAD")
        self.github.commits.add(head)
        self.github.head = head
        for path in git(self.checkout, "ls-files").splitlines():
            data = (self.checkout / path).read_bytes()
            if self.github.files.get(path) != data:
                self.github.changed[path] = head
            self.github.files[path] = data

    def load(
        self,
        first: date = FIRST,
        last: date = LAST,
        instruments: tuple[InstrumentId, ...] = (GLD, USO),
        strategy: str = "chan",
        test: str = WRITTEN,
        **changes: object,
    ) -> step.Loaded:
        self._mirrors += 1
        given: dict[str, object] = dict(
            by="made-up-person",
            lake=self.bucket,
            mirror=self.root / f"mirror-{self._mirrors}",
            store=self.store,
            clock=Clock(),
            timer=Timer(),
            github=self.github,
            checkout=self.checkout,
            wall=Clock(datetime(2026, 12, 26, 12, 0, tzinfo=UTC)),
            kinds=made.KINDS,
            splits=recorded.all_covered(["GLD", "USO"]),
        )
        given.update(changes)
        return step.load(first, last, instruments, strategy, test, **given)  # type: ignore[arg-type]

    def stored(self) -> tuple[step.StoredLoad, ...]:
        """Every record in the store, read as the step reads them."""
        return step.stored_loads(self.store, parse_held_out(self.list_bytes()))

    def list_bytes(self) -> bytes:
        return (self.checkout / LIST_PATH).read_bytes()

    def keys(self) -> list[str]:
        return list(self.store.list(step.PREFIX, None))

    @property
    def prices_read(self) -> list[str]:
        """Each partition the step read of the lake. A partition's key starts with `bars/`."""
        return [key for key in self.bucket.reads if key.startswith("bars/")]


def build(root: Path, change: Callable[[dict[str, dict]], None] = lambda walks: None) -> Path:
    """The made-up lake, with its closes changed first where a test asks."""
    walks = {ticker: dict(closes) for ticker, closes in WALKS.items()}
    change(walks)
    series = [made.Made(t, made.ONE.format(t), AS_OF, closes) for t, closes in walks.items()]
    return made.build(root, series)


def copy(lake: Path, target: Path) -> Path:
    return lakes.copy_lake(lake, target, ((DAYS[0], DAYS[-1]),))
