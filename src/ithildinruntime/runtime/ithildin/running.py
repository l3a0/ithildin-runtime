"""What an account runs, as each command of the `ithildin` tool that names a strategy reads it.

An environment runs the image's strategies or a bundle's, and its bucket says which in two places.
docs/design.md's `#### Where a strategy comes from` holds the reasoning.

1. **The strategies' pin says what the next session runs**: the image's strategies, or a bundle,
   whose own table lists them. The image's come from this checkout's `core.ACCOUNTS`, and the
   release the environment runs may list others. `same_files` compares the two, which a command
   that starts something asks before it says the next session does not run a name, and before a
   fill, which cannot be undone, goes into a book by the checkout's list and settings.
2. **The stored plan says what the session under way runs.** A pin moved since changes nothing
   until the next session. A plan of a day with no decision, such as a market holiday's, names no
   strategy, so it answers nothing.

Neither place asks GitHub anything, so a person whose `gh` is signed out can still read both.

`Answer` holds one place's answer, or why it could not be read. A command that starts something
refuses on an answer it needs and could not read, one that stops something goes on, and one that
reads says so and shows the rest.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from ithildinruntime.core import (
    IMAGE_STRATEGIES,
    SUITE,
    Account,
    BlobMissing,
    Bundle,
    CodecError,
    Halt,
    StoreError,
    StrategySource,
    accounts,
    bundle_key,
    bundle_pin_key,
    is_name,
    pinned_strategies,
    plan_key,
    read_bundle,
    read_plan,
    run_stop_key,
    strategies_said,
)
from ithildinruntime.journal import View

from .clears import Tools, _store_said
from .release_check import Refused, Unreachable, commit_of, is_run, pinned

__all__ = [
    "TABLE",
    "Answer",
    "Runs",
    "held_by",
    "in_force_on",
    "instruments_of",
    "next_session",
    "running_now",
    "same_files",
    "under_way",
    "under_way_on",
]

# This package in the repository, and the file of it that lists the image's strategies.
_PACKAGE = Path("src/ithildinruntime")
TABLE = "core/accounts.py"

# How far back a run still under way can have started, as `release_check.open_starts` reads it.
_SINCE = timedelta(days=1)

# A blob's bytes by its key and what a line calls it, `None` where none is stored. It raises the
# store's own error where the store does not answer.
Find = Callable[[str, str], bytes | None]


@dataclass(frozen=True)
class Answer:
    """One place's answer to what an account runs.

    - `where` names the place, as a line of a command does.
    - `names` are the strategies it gives, sorted, and none where it could not be read.
    - `bundle` is the SHA-256 of the bundle they come from, or `None` for the image's.
    - `error` is why it could not be read, or `None` where it was.
    - `table` says the names are this checkout's list of the image's strategies, which may not be
      the running release's.
    """

    where: str
    names: tuple[str, ...] = ()
    bundle: str | None = None
    error: StoreError | CodecError | Halt | None = None
    table: bool = False

    @property
    def why(self) -> str:
        """Why it could not be read, in words that hold none of a bundle's text."""
        if isinstance(self.error, StoreError):
            return f"{self.error.key} could not be read ({self.error.answer})"
        return str(self.error)


@dataclass(frozen=True)
class Runs:
    """What each place answered, the ones that name one strategy, and every name they give.

    - `next` says whether the next session runs the strategy.
    - `release` is the digest whose files were compared with this checkout's, or `None` where
      none had to be.
    """

    answers: tuple[Answer, ...]
    by: tuple[Answer, ...]
    names: tuple[str, ...]
    next: bool
    release: str | None = None


def next_session(find: Find, account: Account) -> Answer:
    """What the strategies' pin says `account` runs from its next session."""
    where, key = "the next session", bundle_pin_key()
    try:
        data = find(key, "strategies' pin")
    except StoreError as error:
        return Answer(where, error=error)
    if data is None:
        return Answer(where, error=Halt(f"no strategies' pin is stored at {key}"))
    name = pinned_strategies(data)
    if name is None:
        why = f"the strategies' pin at {key} names neither the image's strategies nor a bundle"
        return Answer(where, error=CodecError(why))
    if name == IMAGE_STRATEGIES:
        return Answer(where, account.strategies, table=True)
    try:
        return Answer(where, tuple(sorted(_bundle(find, name).schedules(account.name))), name)
    except (StoreError, Halt) as error:
        return Answer(where, bundle=name, error=error)


def under_way(
    find: Find, account: Account, runs: Mapping[str, Iterable[str]], now: datetime
) -> Answer | None:
    """What the session under way runs, by its stored plan, or `None` where none is under way.

    `runs` holds the keys of each recent run of the account's deployment, by run. The newest one
    with a plan is under way until its clean stop is stored, so one that died without a stop
    counts, as `release_check.open_starts` counts its release.
    """
    since = (now - _SINCE).date().isoformat()
    planned = [
        run
        for run, keys in runs.items()
        if run >= since and plan_key(account.deployment, run) in keys
    ]
    if not planned or run_stop_key(account.deployment, run := max(planned)) in runs[run]:
        return None
    where = f"the run of {run}"
    try:
        data = find(plan_key(account.deployment, run), f"run {run}'s plan")
        if data is None:
            return Answer(where, error=Halt(f"the plan of {run} was listed and is gone"))
        plan = read_plan(data)
    except (StoreError, CodecError) as error:
        return Answer(where, error=error)
    names = {name for decision in plan.decisions for name in decision.strategies}
    if not all(map(is_name, names)):
        return Answer(
            where, error=CodecError(f"the plan of {run} names a strategy no key can hold")
        )
    return Answer(where, tuple(sorted(names)), plan.bundle)


def held_by(view: View) -> Answer:
    """Each strategy the journal gives a position, a live order or a close not ended."""
    where = "the journal"
    found = {order.intent.strategy for order in view.live.values()}
    fills = {one.entry.strategy for one in view.outside_fills.values()}
    found |= {name for name in fills if view.closing(name) is not None}
    error = None
    try:
        # A book with a fill in dispute, or one no order matches, halts here.
        book = view.book.positions_by_strategy
        found |= {name for name, held in book.items() if any(qty != 0 for qty in held.values())}
    except Halt as halt:
        error = halt
    # A contract suite's order carries its own word in place of a strategy.
    return Answer(where, tuple(sorted(found - {SUITE})), error=error)


# What a command that writes asks, through its own store


def _find(tools: Tools) -> Find:
    def find(key: str, what: str) -> bytes | None:
        try:
            return tools.store.get(key)
        except BlobMissing:
            return None

    return find


def under_way_on(tools: Tools, account: Account) -> Answer | None:
    """`under_way`, with the runs listed from the account's own store."""
    now = tools.now()
    prefix = f"runs/{account.deployment}/"
    runs: dict[str, list[str]] = {}
    try:
        for key in tools.store.list(prefix, f"{prefix}{(now - _SINCE).date().isoformat()}"):
            run = key.removeprefix(prefix).partition("/")[0]
            if is_run(run):
                runs.setdefault(run, []).append(key)
    except StoreError as error:
        return Answer("the session under way", error=error)
    return under_way(_find(tools), account, runs, now)


def running_now(tools: Tools, account: Account) -> list[Answer]:
    """What the next session runs, then what the one under way does, where one is."""
    now = under_way_on(tools, account)
    return [next_session(_find(tools), account), *([] if now is None else [now])]


def same_files(tools: Tools, *files: str) -> str:
    """The digest the pin names, where this checkout's `files` are that release's.

    It compares whole files, so one that differs in a comment refuses. It asks GitHub for the
    release's files, so a stop asks it only once the stop is written.
    """
    release = pinned(tools.store)
    commit = commit_of(tools.store, release, "the pin")
    try:
        with TemporaryDirectory() as folder:
            theirs = tools.github.tree(commit, Path(folder)) / _PACKAGE
            ours = Path(accounts.__file__).parents[1]
            other = next(
                (f for f in files if (theirs / f).read_bytes() != (ours / f).read_bytes()), None
            )
    except OSError as error:
        raise Unreachable(
            f"{' and '.join(files)} at commit {commit[:12]} could not be compared with this "
            f"checkout's ({type(error).__name__})"
        ) from None
    if other is not None:
        raise Refused(
            f"this checkout's {other} differs from the release's at commit "
            f"{commit[:12]}, so what the release runs may differ too. Check out that commit and "
            "run the command again"
        )
    return release


def in_force_on(tools: Tools, account: Account, strategy: str, *, every: bool = False) -> Runs:
    """Who says `account` runs `strategy`, for a command that starts something.

    It refuses where an answer it needs could not be read, the bundle's included. The next
    session's is needed always, since that session is what the command starts. The one under
    way's is needed where the next one does not run the strategy, or where `every` is asked for.
    Where the image's strategies run next, that session drops a strategy only once `same_files`
    says that this checkout's list is the release's. `every` asks that of one the list holds
    too, and of the strategy's settings where the image gives them.
    """
    coming, *rest = running_now(tools, account)
    if coming.error is not None:
        raise unanswered(coming)
    for one in rest:
        if one.error is not None and (every or strategy not in coming.names):
            raise unanswered(one)
    answers = (coming, *rest)
    by = tuple(one for one in answers if strategy in one.names)
    files = [TABLE] if coming.table and (every or strategy not in coming.names) else []
    if every and any(one.bundle is None for one in by):
        files.append(f"strategies/{strategy}.toml")
    release = None
    if files:
        try:
            release = same_files(tools, *files)
        except (Refused, Unreachable) as error:
            raise type(error)(f"what {account.name} runs is not known: {error}") from None
    return Runs(
        answers,
        by,
        tuple(sorted({name for one in answers for name in one.names})),
        strategy in coming.names,
        release,
    )


def unanswered(answer: Answer) -> Refused | Unreachable:
    """The refusal of a command that starts something, where `answer` could not be read."""
    error = answer.error
    said = f"what {answer.where} runs is not known: "
    if isinstance(error, StoreError):
        return _store_said(error, f"{said}{error.key} could not be read")
    return Refused(f"{said}{answer.why}. Nothing starts until it is, so fix that first")


def instruments_of(tools: Tools, answers: Sequence[Answer], strategy: str) -> tuple[str, ...]:
    """The instruments `strategy` trades in every one of `answers`, sorted, from its settings.

    A fill in an instrument that one of them drops would leave a position its decisions never
    close, so only what all of them trade counts.
    """
    held: list[frozenset[str]] = []
    for one in answers:
        try:
            bundle = None if one.bundle is None else _bundle(_find(tools), one.bundle)
            (settings,) = StrategySource(bundle).strategies([strategy])
        except (StoreError, Halt) as error:
            raise unanswered(Answer(one.where, bundle=one.bundle, error=error)) from None
        held.append(frozenset(map(str, settings.instruments)))
    return tuple(sorted(frozenset.intersection(*held)))


def _bundle(find: Find, sha256: str) -> Bundle:
    data = find(bundle_key(sha256), f"the {strategies_said(sha256)}")
    if data is None:
        raise Halt(f"no bundle is stored at {bundle_key(sha256)}")
    return read_bundle(data, sha256)
