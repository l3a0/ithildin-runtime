"""`ithildin sample open` and `ithildin sample withdraw`: how a registered sample starts on paper.

An opening is the moment a paper run starts to count. The owner's merge of the registration is
the approval to open, so a session in the operator's role may run either command, and the
command's own checks are what stand between a merged file and a counted run.

1. **What it reads.** The registration names the session it opens on. The tool reads `main`'s
   files, the files of the release paper is pinned to and those of each drill's release from
   GitHub, as data that is never run. It reads the account and the drill of paper's push
   topic from paper's store, and every other drill from shadow's. The strategies' pin says whose
   strategies paper runs. Where it names a bundle, the approval is on another repository's
   `main`, which `approving.py` reads, and the bundle has to be the one that `main` makes, so
   its table is approved too and not its files alone.
2. **It asks everything, then refuses.** Each answer prints on a line of its own, and an answer
   that cannot be read is a refusal, so one run shows all that is left to do. `--check` stops
   there and writes nothing, on any day. A journal that cannot be read refuses by itself, since
   half the answers rest on it and an account in that state has more to settle than an opening.
3. **The release's own rules apply.** A checkout older or newer than the release could hold
   another list of alarms, routes or gaps than the code the sample runs. So the files that hold
   those rules, `_RULES`, have to match the release's byte for byte, and the refusal names the
   commit to run from. Where paper runs a bundle, `_BUNDLE_RULES` do too.
4. **Two writes, in an order a kill cannot spoil.** `opened.json` goes first, which tells the
   promotion job that each release from then on owes the sample a replay, and the journal's
   `sample_opened` second, which is the opening. A second run finds the first write and
   finishes it, or finds both and reports the opening as done. The entry is built on the view
   that was checked, so another writer's entry sends the account's checks round again. The
   journal and the account's stops are read last, after every download. Paper's two pins and the
   caps are read again just before the entry, since a promotion that listed the samples before
   the first write owes no replay. That leaves the moment between the job's listing and its
   write of the pin, and the one between `bundle set`'s last read of the journal and its write.
5. **An opening is journaled before its session's run starts, or never.** A command that stopped
   between the two writes and was not run again in time leaves `opened.json` alone, which
   holds nothing back and has each release owe a replay of a sample that never opened.
   `sample withdraw` closes it with a `SampleNeverOpened`, once that session has closed.

A halt that retired the strategy under an earlier registration refuses no opening. The
supervisor ends it at the first session of the newer sample, so nothing here clears it.

What this cannot see is a VM whose files are older than its release's commit, which #505
records.
"""

from __future__ import annotations

import ast
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import NamedTuple

from ithildinruntime.core import (
    ACCOUNTS,
    BUNDLE_DRILL_RECORD_FORMAT,
    BUNDLE_STRATEGIES,
    DRILL_RECORD_FORMAT,
    IMAGE_STRATEGIES,
    LIVE_GAPS,
    NEVER_OPENED,
    OPENING_ALARMS,
    PAGE_ROUTES,
    PAPER_GAPS,
    REPOSITORY,
    SAMPLE_FORMAT,
    Account,
    BlobMissing,
    BlobStore,
    Bundle,
    CodecError,
    DrillRecord,
    ExchangeTime,
    Halt,
    KeyExists,
    PageRoute,
    Registration,
    RegistrationFiles,
    SampleNeverOpened,
    SampleOpened,
    StopState,
    StoreError,
    StrategyConfig,
    StrategySource,
    bundle_key,
    bundle_pin_key,
    caps_key,
    comment_repository,
    decision_path_version,
    decode,
    drill_records_prefix,
    encode,
    is_registration_name,
    is_retired_firing,
    load_end,
    load_registration,
    load_registrations,
    load_sessions,
    loss_stop_key,
    off_switch_key,
    open_samples,
    page_route_changes,
    parse_caps,
    pinned_strategies,
    read_bundle,
    read_drill_record,
    read_kill_switch,
    release_pin_key,
    sample_ended_key,
    sample_opened_key,
    sha256_of,
    starts_prefix,
    strategies_said,
    to_utc,
)
from ithildinruntime.journal import NumberTaken, SampleOpenedEntry, View, read_stop

from .approving import Approving, approved_bundle
from .clears import _VIEWS, Say, Tools, _bounds, _caller, _open, _store_said, _view, _who
from .release_check import GitHub, Refused, Unreachable, _json, check, commit_of, is_digest

__all__ = ["sample_open", "sample_verify", "sample_withdraw"]

_PACKAGE = "src/ithildinruntime"
_HERE = Path(__file__).parents[2]
# The files this command's answers rest on, which the release has to hold as this checkout does.
# What reads a bundle is among them. The account table is not, since it is read from the release.
_RULES = (
    "core/bundle.py",
    "core/decision_path.py",
    "core/drills.py",
    "core/model_code.py",
    "core/names.py",
    "core/page_routes.py",
    "core/plan.py",
    "core/registration.py",
    "core/retiring.py",
    "core/samples.py",
    "core/sessions.py",
    "core/strategy.py",
    "core/strategy_source.py",
    "core/stress.py",
    "runtime/ithildin/approving.py",
    "runtime/ithildin/samples.py",
)
# What judging a bundle rests on: the whole of `core`, which imports nothing else of the package,
# and what it reads outside itself, the image's registrations and the names of the image's models.
# The cost code is not here, so `sample verify` says at once that a change to it moves the path.
_BUNDLE_RULES = ("core/**/*", "registrations/**/*", "alpha/models.py")
# How many files a refusal names.
_SHOWN = 5
_PLACEHOLDER = "placeholder"
_ASSUMED = "assumed"
_TOPIC = "push-topic"
# When the host's timer starts a session's run, which `runtime/deployment.py` calls
# `SESSION_TIMER`. The tool may not import it, so `tests/test_sample_open.py` holds them equal.
_RUN_STARTS = ExchangeTime(time(9, 0))
# How long the owner's word that a push on paper's topic arrived counts, as
# docs/halts-and-drills.md's `### How a drill counts toward a gate` says.
_CONFIRMED_FOR = timedelta(days=31)


class _Release(NamedTuple):
    """The release paper's pin names, the commit it was built from and the files at it."""

    digest: str
    commit: str
    root: Path

    @property
    def package(self) -> Path:
        return self.root / _PACKAGE


class _Pair(NamedTuple):
    """What paper runs next: its release, and whose strategies the strategies' pin names."""

    release: _Release
    strategies: str
    bundle: Bundle | None

    @property
    def package(self) -> Path:
        return self.release.package

    @property
    def registrations(self) -> RegistrationFiles:
        added = {} if self.bundle is None else self.bundle.registrations
        return RegistrationFiles(self.package / "registrations", added)

    def runs(self, account: Account) -> tuple[str, ...]:
        if self.bundle is not None:
            return tuple(self.bundle.schedules(account.name))
        return _runs(self.package / "core" / "accounts.py", account.name)

    def settings(self, strategy: str) -> StrategyConfig:
        source = StrategySource(self.bundle, self.package / "strategies")
        (found,) = source.strategies([strategy])
        return found


class _Approved(NamedTuple):
    """The bundle the approving repository's `main` makes, and that repository's name."""

    bundle: Bundle
    repository: str


class _Files:
    """The repository's files at each commit asked for, each fetched once into `folder`."""

    def __init__(self, github: GitHub, folder: Path) -> None:
        self._github = github
        self._folder = folder
        self._held: dict[str, Path] = {}

    def at(self, ref: str) -> Path:
        if ref not in self._held:
            # A folder of its own for each try, so one that failed leaves nothing in the next.
            into = Path(tempfile.mkdtemp(dir=self._folder))
            self._held[ref] = self._github.tree(ref, into)
        return self._held[ref]


class _Answers:
    """Each answer as it comes, one line each, and how many of them refuse."""

    def __init__(self, say: Say) -> None:
        self._say = say
        self.refused = 0

    def holds(self, line: str) -> None:
        self._say(f"holds: {line}")

    def note(self, line: str) -> None:
        self._say(f"note: {line}")

    def refuses(self, line: str) -> None:
        self.refused += 1
        self._say(f"refuses: {line}")

    def ask[T](self, what: str, question: Callable[[], T]) -> T | None:
        """What `question` answers, or `None` once it has refused or could not be answered."""
        try:
            return question()
        except (Refused, Unreachable) as error:
            self.refuses(f"{what}: {error}")
        except Halt as halt:
            self.refuses(f"{what}: {halt.reason}")
        except StoreError as error:
            self.refuses(f"{what}: {error.key} could not be read ({error.answer})")
        except Exception as error:
            # A fault in one question refuses, and hides none of the answers after it.
            self.refuses(f"{what}: it could not be answered ({type(error).__name__})")
        return None


def sample_open(
    tools: Tools,
    shadow: Callable[[], Tools],
    approver: Callable[[], Approving],
    account: Account,
    name: str,
    checking: bool,
    say: Say,
) -> None:
    """Open the sample `name` registers on `account`, or with `checking` only say if it could.

    `approver` gives the repository whose `main` approves a bundle, and is asked only where the
    strategies' pin names one or the journal holds a sample of a bundle's strategy.
    """
    _registration_name(name)
    if account.environment != "paper":
        raise Refused(f"{account.name} is on {account.environment}, and a sample opens on paper")
    by = "" if checking else _caller(tools)
    journal = tools.journal(account)
    view = _view(journal)
    if _reported(view, name, say):
        return
    answers = _Answers(say)
    with tempfile.TemporaryDirectory() as folder:
        files = _Files(tools.github, Path(folder))
        found = answers.ask("the release paper takes next", lambda: _release(tools.store, files))
        release = None if found is None else found.root
        chosen = answers.ask(
            "the strategies paper takes next", lambda: _strategies(tools.store, found)
        )
        pair = None if found is None or chosen is None else _Pair(found, *chosen)
        bundle = None if chosen is None else chosen[1]
        ours = [one for one in view.samples.values() if one.strategy in BUNDLE_STRATEGIES]
        approved = (
            answers.ask(
                "the approving repository's main",
                lambda: _approved(answers, approver(), Path(folder), bundle),
            )
            if bundle is not None or ours
            else None
        )
        registration = _registration(answers, files, pair, approved, name, view)
        if registration is not None:
            _session(answers, tools, account, registration)
            if pair is not None:
                _strategy_in(answers, pair, account, registration)
            _gaps(answers, registration, approved)
        answers.ask(
            "whether every running release reads the opening",
            lambda: check(tools.store, account, ["sample_opened"], tools.github, tools.now()),
        )
        _alarms(answers)
        for route_name, route in PAGE_ROUTES.items():
            answers.ask(
                f"the {route_name} route",
                lambda r=route: _route(answers, tools, shadow, files, release, r),
            )
        answers.ask("paper's own push topic", lambda: _address(answers, tools, account))
        caps = answers.ask("the hard caps", lambda: _caps(tools.store, account))
        path = answers.ask(
            "the decision path",
            lambda: (
                None
                if pair is None or registration is None
                else _decision_path(answers, pair, registration)
            ),
        )
        # Last, and on a fresh view, so nothing that lands while the files download goes unread.
        view = _view(journal)
        if _reported(view, name, say):
            return
        _account(answers, tools, account, view, registration, name)
    if answers.refused:
        raise Refused(
            f"{answers.refused} of the answers above refuse the opening of {name}"
            + (". This run wrote nothing" if not checking else "")
        )
    if pair is None or registration is None or caps is None or path is None:
        raise Refused("an answer the opening needs is missing, which is a fault of this command")
    if checking:
        say(f"{name} could open now on {account.name}. --check wrote nothing")
        return
    entry = SampleOpenedEntry(
        registration.name,
        registration.sha256,
        registration.strategy,
        path,
        registration.opens_on,
        *caps,
        by,
    )
    _bounds(entry)
    # The downloads take time, and a record stored past the start could only be withdrawn.
    _in_time(tools, account, registration)
    _unmoved(tools.store, pair)
    _write(tools, account, registration, by, say)
    for turn in range(_VIEWS):
        if turn:
            with _halfway(name):
                view = _view(journal)
            if _reported(view, name, say):
                return
            again = _Answers(say)
            _account(again, tools, account, view, registration, name)
            if again.refused:
                raise Refused(
                    f"another writer's entry came first, and {again.refused} of the answers above "
                    f"now refuse. {_half(name)}"
                )
        with _halfway(name):
            _unmoved(tools.store, pair)
            if _caps(tools.store, account) != caps:
                raise Refused("the hard caps changed while this command ran")
        with _halfway(
            name,
            f"The record of the opening stands without its entry, and {_withdraw(name)} closes it",
        ):
            _in_time(tools, account, registration)
        try:
            ack, _ = journal.record(view, entry, tools.now())
        except NumberTaken:
            continue
        except Halt as halt:
            raise Refused(
                f"the journal refuses the opening: {halt.reason}. {_half(name)}"
            ) from None
        except StoreError as error:
            raise _store_said(
                error,
                f"the opening may not have been journaled. {_half(name)}",
                f"the opening was not journaled. {_half(name)}",
            ) from None
        say(
            f"entry {ack.seq} opens the sample {name} of {registration.strategy} on "
            f"{account.name}, from the session of {registration.opens_on}, by {_who(by)}"
        )
        return
    raise Unreachable(f"other writers took the opening's number {_VIEWS} times. {_half(name)}")


def sample_verify(tools: Tools, account: Account, say: Say) -> None:
    """Say whether paper's next session still has the decision path its open sample opened on.

    A release changes the decision path of a bundle's strategy too, since the shared code a
    bundle's model imports comes from the image, and no public check can name that sample. So the
    owner runs this after a promotion, while there is time to move a pin back. It writes nothing.
    """
    view = _view(tools.journal(account))
    seq = view.open_sample
    if seq is None:
        say(f"nothing to do: no sample is open on {account.name}")
        return
    entry = view.samples[seq]
    name, strategy = entry.registration, entry.strategy
    with tempfile.TemporaryDirectory() as folder:
        release = _release(tools.store, _Files(tools.github, Path(folder)))
        try:
            pair = _Pair(release, *_strategies(tools.store, release))
            held = load_registration(pair.registrations, name)
            if held.sha256 != entry.registration_sha256:
                raise Refused(
                    f"the pair paper's pins name holds other bytes for {name} than the sample "
                    f"opened on. {_ENDS}"
                )
            end = load_end(pair.registrations, held)
            if end is not None:
                say(
                    f"the pair paper's pins name declares the end of the sample {name}, as "
                    f"{end.cause}, so its next session ends it"
                )
                return
            if strategy not in pair.runs(account):
                raise Refused(f"the pair paper's pins name does not run {strategy}. {_ENDS}")
            version = decision_path_version(pair.settings(strategy), pair.package)
        except Halt as halt:
            raise Refused(
                f"the pair paper's pins name cannot be judged: {halt.reason}. {_ENDS}"
            ) from None
    if version != entry.decision_path:
        raise Refused(
            f"the pair paper's pins name gives {strategy} the decision path {version}, and the "
            f"sample {name} opened on {entry.decision_path}. {_ENDS}"
        )
    say(
        f"the pair paper's pins name gives {strategy} the decision path the sample {name} opened "
        f"on, {version}. That is with the release {pair.release.digest}, so run this again once "
        "paper's pin names another"
    )


_ENDS = (
    "So paper's next session would end that sample for good, or halt. To keep the sample, move "
    "back the pin that changed, the strategies' before 08:45 New York time or the release's "
    "before 09:00, as docs/what-a-person-runs.md's `#### Check that paper's pins keep an open "
    "sample` says"
)


def sample_withdraw(
    tools: Tools,
    approver: Callable[[], Approving],
    account: Account,
    name: str,
    reason: str,
    say: Say,
) -> None:
    """Close an opening the journal never held and can hold no more, by a record of its own.

    It refuses while the journal holds an opening of the registration, which only an end
    closes, and until the session the registration names has closed. `sample open` can finish
    the opening until 09:00 New York time that day, and one started then may still be writing.
    """
    _registration_name(name)
    by = _caller(tools)
    first, last = sample_opened_key(account.name, name), sample_ended_key(account.name, name)
    opened = _opened(tools.store, account, name)
    if opened is None:
        # A lost record is no sign that nothing opened, so the journal answers first.
        held = _held(_view(tools.journal(account)), name)
        if held is not None:
            raise Refused(
                f"entry {held} opened the sample {name}, and {first} is not stored, so that "
                "record is lost. Withdraw and declare nothing, and tell the owner"
            )
        raise Refused(f"{first} is not stored, so no opening of {name} was begun on {account.name}")
    ended = _read(tools.store, last)
    if ended is not None:
        try:
            before = decode(ended, SampleNeverOpened)
        except CodecError:
            raise Refused(
                f"{last} is stored and is no withdrawal, so the sample {name} ended another way"
            ) from None
        say(f"nothing to do: {name} was withdrawn at {before.at:%Y-%m-%dT%H:%M}Z")
        return
    with tempfile.TemporaryDirectory() as folder:
        main = _Files(tools.github, Path(folder)).at("main") / _PACKAGE / "registrations"
        held_by, files = "main", RegistrationFiles(main)
        if not files.in_folder(f"{name}.toml"):
            held_by = "the approving repository's main"
            files = RegistrationFiles(None, approved_bundle(approver(), Path(folder)).registrations)
        try:
            registration = load_registration(files, name)
        except Halt as halt:
            raise Refused(f"{held_by} gives no registration {name}: {halt.reason}") from None
    if registration.sha256 != opened.registration_sha256:
        raise Refused(
            f"{first} names another file than the registration {name} on {held_by}, so the "
            "session it was to open on is not known. Tell the owner"
        )
    closed = load_sessions().session(registration.opens_on).close
    if tools.now() < closed:
        raise Refused(
            f"the session of {registration.opens_on} has not closed. Run this again after the "
            f"close. Until 09:00 New York time that day, `ithildin sample open --registration "
            f"{name}` finishes the opening instead"
        )
    view = _view(tools.journal(account))
    held = _held(view, name)
    if held is not None:
        raise Refused(
            f"entry {held} opened the sample {name}, so it is open or has ended, and there is "
            "nothing to withdraw"
        )
    record = SampleNeverOpened(
        SAMPLE_FORMAT,
        account.name,
        name,
        registration.sha256,
        view.through.seq,
        tools.now().astimezone(UTC),
        by,
        reason,
    )
    data = encode(record)
    try:
        tools.store.create(last, data, sha256_of(data))
    except KeyExists:
        raise Refused(f"{last} was stored by another writer just now. Run it again") from None
    except StoreError as error:
        raise _store_said(
            error, f"{last} may not have been stored", f"{last} was not stored"
        ) from None
    say(
        f"withdrew the opening of {name} at {last}, by {_who(by)}. No release from now on owes it "
        f"a replay. The registration's end still has to be declared on {held_by} as "
        f"{NEVER_OPENED}, which the owner merges"
    )


def _registration_name(name: str) -> None:
    if not is_registration_name(name):
        raise Refused(f"{name!r} is no registration's name")


def _held(view: View, name: str) -> int | None:
    """The number of the entry that opened the registration `name`, or `None`."""
    return next((n for n, one in view.samples.items() if one.registration == name), None)


def _reported(view: View, name: str, say: Say) -> bool:
    """Whether the journal already holds this opening, having said so."""
    seq = _held(view, name)
    if seq is None:
        return False
    ended = next((n for n, one in view.sample_ends.items() if one.opened == seq), None)
    entry = view.samples[seq]
    say(
        f"nothing to do: entry {seq} opened the sample {name}, from the session of "
        f"{entry.session}, by {_who(entry.by)}"
        + ("" if ended is None else f", and entry {ended} ended it")
    )
    return True


def _half(name: str) -> str:
    """What a run that stopped between the two writes leaves, and what a person does next."""
    return (
        f"The record of the opening may stand without its entry. Run `ithildin sample open "
        f"--registration {name}` again before that session's run starts, which finishes it, or "
        f"{_withdraw(name)}"
    )


def _withdraw(name: str) -> str:
    return (
        "once the session it was to open on has closed, "
        f"`ithildin sample withdraw --registration {name} --reason <why>`"
    )


@contextmanager
def _halfway(name: str, refused: str | None = None) -> Iterator[None]:
    """Adds what the first write leaves to a refusal that comes after it.

    `refused` takes that line's place where the refusal leaves nothing to run again. A read
    nothing answered always does.
    """
    try:
        yield
    except (Refused, Halt) as error:
        said = error.reason if isinstance(error, Halt) else error
        raise Refused(f"{said}. {refused or _half(name)}") from None
    except Unreachable as error:
        raise Unreachable(f"{error}. {_half(name)}") from None


def _read(store: BlobStore, key: str) -> bytes | None:
    try:
        return store.get(key)
    except BlobMissing:
        return None
    except StoreError as error:
        raise _store_said(error, f"{key} could not be read") from None


def _opened(store: BlobStore, account: Account, name: str) -> SampleOpened | None:
    """The stored `opened.json` of `name`, or `None`, or a refusal where it is another's."""
    key = sample_opened_key(account.name, name)
    data = _read(store, key)
    if data is None:
        return None
    try:
        found = decode(data, SampleOpened)
    except CodecError:
        raise Refused(f"{key} is no opening this checkout reads. Tell the owner") from None
    if (found.format, found.account, found.registration) != (SAMPLE_FORMAT, account.name, name):
        raise Refused(f"{key} holds another sample's opening. Tell the owner")
    return found


def _pin(store: BlobStore) -> str:
    digest = _json(store, release_pin_key(), "paper's pin").get("digest")
    if not is_digest(digest):
        raise Refused(f"{release_pin_key()} names no digest")
    return str(digest)


def _release(store: BlobStore, files: _Files) -> _Release:
    """The release paper's pin names, whose rules have to be this checkout's."""
    digest = _pin(store)
    commit = commit_of(store, digest, "paper's pin")
    root = files.at(commit)
    _hold(root / _PACKAGE, commit, _RULES)
    return _Release(digest, commit, root)


def _hold(theirs: Path, commit: str, rules: Iterable[str]) -> None:
    """Refuse where a file `rules` names is not the same in this checkout and in the release.

    Both are listed, so one that either lacks is seen. A hidden file counts only among the
    registrations, whose reader takes no other file.
    """
    named = {
        path.relative_to(package)
        for package in (_HERE, theirs)
        for rule in rules
        for path in package.glob(rule)
        if path.is_file() and "__pycache__" not in path.parts
    }
    other = sorted(
        one.as_posix()
        for one in named
        if not one.name.startswith(".") or one.parts[0] == "registrations"
        if not _same(_HERE / one, theirs / one)
    )
    if other:
        shown = ", ".join(other[:_SHOWN]) + (", and more" if len(other) > _SHOWN else "")
        raise Refused(
            f"this checkout's {shown} is not the release's, so its answers could be another "
            f"release's. Run the command from a checkout of commit {commit}. A file named "
            "here that git ignores stays through a checkout, so delete it"
        )


def _strategies(store: BlobStore, release: _Release | None) -> tuple[str, Bundle | None]:
    """The choice the strategies' pin names, and the bundle where it names one.

    A bundle is judged by this checkout, so what that rests on has to be the release's. A release
    that was not read has refused already. This halts where the session would.
    """
    key = bundle_pin_key()
    data = _read(store, key)
    if data is None:
        raise Halt(f"no strategies' pin is stored at {key}")
    name = pinned_strategies(data)
    if name is None:
        raise Halt(f"{key} names neither the image's strategies nor a bundle")
    if name == IMAGE_STRATEGIES:
        return name, None
    held = _read(store, bundle_key(name))
    if held is None:
        raise Halt(f"no bundle is stored at {bundle_key(name)}")
    if release is not None:
        _hold(release.package, release.commit, _BUNDLE_RULES)
    return name, read_bundle(held, name)


def _unmoved(store: BlobStore, pair: _Pair) -> None:
    """Refuse where either of paper's pins names another choice than the one that was checked."""
    if _pin(store) != pair.release.digest:
        raise Refused("paper's pin moved while this command ran")
    data = _read(store, bundle_pin_key())
    if data is None or pinned_strategies(data) != pair.strategies:
        raise Refused("paper's strategies' pin moved while this command ran")


def _approved(
    answers: _Answers, where: Approving, folder: Path, pinned: Bundle | None
) -> _Approved:
    """What the approving repository's `main` makes, which a bundle paper's pin names has to be.

    The whole bundle is compared, by its hash. Its files alone could all be approved while its
    table, which says what each account runs and when, is another.
    """
    made = approved_bundle(where, folder)
    if pinned is None:
        pass
    elif made.sha256 == pinned.sha256:
        answers.holds(
            f"the {strategies_said(pinned.sha256)} paper's pin names is what the approving "
            "repository's main makes, its table included"
        )
    else:
        answers.refuses(
            f"the {strategies_said(pinned.sha256)} paper's pin names is not what the approving "
            f"repository's main makes, which is the {strategies_said(made.sha256)}. Shadow runs "
            "that one first, and `ithildin bundle set` then moves paper's pin to it. Where a later "
            "merge there made the difference, undoing that merge makes paper's bundle again"
        )
    return _Approved(made, where.repository)


def _same(one: Path, other: Path) -> bool:
    try:
        return one.read_bytes() == other.read_bytes()
    except FileNotFoundError:
        return False


def _registration(
    answers: _Answers,
    files: _Files,
    pair: _Pair | None,
    approved: _Approved | None,
    name: str,
    view: View,
) -> Registration | None:
    """The registration as the owner's merge approved it, where it reads, with its answers said.

    The image's are approved on `main`, and a bundle's on the approving repository's.
    """
    public = answers.ask("main's files", lambda: files.at("main") / _PACKAGE / "registrations")
    if public is None:
        return None
    folder = RegistrationFiles(public, {} if approved is None else approved.bundle.registrations)
    file = f"{name}.toml"

    def main() -> Registration:
        every = load_registrations(folder)
        merged = {(one.name, one.sha256) for one in every}
        for seq, one in view.samples.items():
            if approved is None and one.strategy in BUNDLE_STRATEGIES:
                # Its registration is on the approving main, whose own answer has refused.
                continue
            if (one.registration, one.registration_sha256) not in merged:
                answers.refuses(
                    f"entry {seq} opened the sample {one.registration}, and main holds no "
                    "registration of that name with the bytes it opened on. A sample left out of "
                    "the batch that way loosens every later level"
                )
        for one in every:
            end = load_end(folder, one)
            if end is None or end.cause != NEVER_OPENED:
                continue
            seq = _held(view, one.name)
            if seq is not None:
                answers.refuses(
                    f"main says the registration {one.name} never opened, and entry {seq} opened "
                    "it. A sample left out of the batch that way loosens every later level"
                )
        found = next((one for one in every if one.name == name), None)
        if found is None:
            raise Refused(
                f"main holds no registration {name}. The owner's merge is the approval"
                + (
                    ". The approving main was not read, so a registration of a bundle's was not "
                    "looked for"
                    if approved is None
                    else ""
                )
            )
        if (end := load_end(folder, found)) is not None:
            answers.refuses(f"main declares the end of {name} already, as {end.cause}")
        return found

    found = answers.ask(f"the registration {name}", main)
    if found is None:
        return None
    if pair is not None and folder.in_folder(file):
        if _same(public / file, pair.package / "registrations" / file):
            answers.holds(f"{name} is on main and in paper's release, byte for byte")
        else:
            answers.refuses(
                f"paper's release, at commit {pair.release.commit[:12]}, holds no copy of {name} "
                "equal to main's. Wait for the release that holds it to reach paper"
            )
    elif pair is not None:
        held = {} if pair.bundle is None else pair.bundle.registrations
        if held.get(file) == folder.added[file]:
            answers.holds(f"{name} is on the approving main and in paper's bundle, byte for byte")
        else:
            answers.refuses(
                f"what paper's strategies' pin names holds no copy of {name} equal to the "
                "approving main's"
            )
    return found


def _session(answers: _Answers, tools: Tools, account: Account, registration: Registration) -> None:
    def next_one() -> None:
        _in_time(tools, account, registration)
        answers.holds(f"the session of {registration.opens_on} is next and has not started")

    answers.ask("the session it opens on", next_one)


def _in_time(tools: Tools, account: Account, registration: Registration) -> None:
    """Refuse unless the registered session is the next to open and nothing of it has started.

    The session before has to have closed, because the strategy could still trade in it. The
    host's timer starts a run before its session opens, and its supervisor reads the journal
    before it stores its start. So the timer's own time ends the window, whether or not a start
    is stored, and a start stored before that time ends it too.
    """
    table, now = load_sessions(), tools.now()
    day = registration.opens_on
    prior = table.opened_by(now)
    following = table.after(prior.day)
    late = (
        f"the run of {day} has started or was due to, so {registration.name} can open no more. No "
        "session counted. The owner merges a new registration with a new date"
    )
    if day <= prior.day or now >= to_utc(day, _RUN_STARTS, table):
        raise Refused(late)
    if day != following.day:
        raise Refused(f"it opens on {day}, and the next session is {following.day}")
    if now < prior.close:
        raise Refused(f"the session of {prior.day} has not closed. Run it after the close")
    prefix = starts_prefix(account.deployment, day.isoformat())
    try:
        started = list(tools.store.list(prefix, None))
    except StoreError as error:
        raise Unreachable(f"{prefix} could not be listed: {error.answer}") from None
    if started:
        raise Refused(f"{started[0]} is stored, so {late}")


def _strategy_in(
    answers: _Answers, pair: _Pair, account: Account, registration: Registration
) -> None:
    def listed() -> None:
        names = pair.runs(account)
        if registration.strategy not in names:
            where = "paper's release" if pair.bundle is None else "paper's bundle"
            raise Refused(
                f"{account.name} runs {', '.join(names)} in {where}, and not "
                f"{registration.strategy}"
            )
        answers.holds(f"{account.name} runs {registration.strategy}")

    answers.ask("the strategies of the account", listed)


def _runs(path: Path, account: str) -> tuple[str, ...]:
    """The strategies a release's account table gives `account`, read as data and never run."""
    try:
        tree = ast.parse(path.read_bytes())
    except (OSError, SyntaxError, ValueError) as error:
        raise Refused(
            f"the release's account table cannot be read: {type(error).__name__}"
        ) from None
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
            continue
        if node.func.id != "Account":
            continue
        given: Mapping[str | None, ast.expr] = {one.arg: one.value for one in node.keywords}
        named = given.get("name")
        if not isinstance(named, ast.Constant) or named.value != account:
            continue
        try:
            return tuple(ast.literal_eval(given["strategies"]))
        except (KeyError, ValueError, TypeError):
            raise Refused(
                f"the release's account table states no strategies of {account}"
            ) from None
    raise Refused(f"the release's account table holds no {account}")


def _account(
    answers: _Answers,
    tools: Tools,
    account: Account,
    view: View,
    registration: Registration | None,
    name: str,
) -> None:
    """What the account and its journal say: its stops, its halts, its book and its samples."""
    store = tools.store

    def switch() -> None:
        if read_kill_switch(store, account.name) is not None:
            raise Refused("it is pulled. `ithildin switch clear` ends a pull")
        answers.holds("the kill switch is clear")

    def stop() -> None:
        state, error = read_stop(
            view.stop, lambda: store.get(loss_stop_key(account.name)), account.name
        )
        if state is not StopState.ABSENT:
            why = "" if error is None else f" ({type(error).__name__})"
            raise Refused(f"it reads as {state.value}{why}. `ithildin stop clear` clears a firing")
        answers.holds("the loss stop has not fired")

    def halts() -> None:
        standing = [
            one
            for one in _open(tools, account, view)
            if registration is None or not _stops_nothing(one.key, one.firing, registration)
        ]
        for one in standing:
            answers.refuses(f"{one.firing or one.key} holds: {one.why}")
        if not standing:
            answers.holds("no halt, unmatched entry or fill in dispute holds the account")

    def samples() -> None:
        others = [
            one
            for one in open_samples(store, account.name)
            if one.unread or one.registration != name
        ]
        for one in others:
            begun = one.registration and not one.unread and _held(view, one.registration) is None
            answers.refuses(
                f"the sample {one.registration or 'whose name could not be read'} counts as open: "
                f"{one.why}"
                + (
                    f". The journal holds no opening of it, so {_withdraw(one.registration)} "
                    "closes it"
                    if begun
                    else ""
                )
            )
        standing = view.open_sample
        if standing is not None:
            answers.refuses(
                f"entry {standing} opened the sample {view.samples[standing].registration}, which "
                "has not ended"
            )
        ended = sample_ended_key(account.name, name)
        if _read(store, ended) is not None:
            raise Refused(
                f"{ended} is stored, so {name} was closed and can open no more. The owner merges "
                "a new registration with a new date"
            )
        mine = _opened(store, account, name)
        # Said even where `main` could not be read, since the bucket alone answers it.
        if mine is None:
            answers.holds(f"no opening of {name} was begun")
        elif registration is not None and mine.registration_sha256 != registration.sha256:
            raise Refused(
                f"an opening of {name} was begun from another file than main's, which neither "
                "this command nor a withdrawal can settle. Tell the owner"
            )
        else:
            answers.note(
                f"an opening of {name} was begun at {mine.at:%Y-%m-%dT%H:%M}Z and has no entry. "
                f"This command finishes it before that session's run starts, or {_withdraw(name)} "
                "closes it"
            )
        if not others and standing is None:
            answers.holds(f"no other sample is open on {account.name}")

    answers.ask("the kill switch", switch)
    answers.ask("the loss stop", stop)
    answers.ask("the halts", halts)
    answers.ask("the open samples", samples)
    if registration is None:
        return
    strategy = registration.strategy

    def on() -> None:
        key = off_switch_key(account.name, strategy)
        try:
            store.head(key)
        except BlobMissing:
            answers.holds(f"{strategy} is switched on")
            return
        raise Refused(
            f"{strategy} is switched off, by {key}. `ithildin strategy on` ends that. "
            "Run it just before the opening, because a sample opens from flat"
        )

    def flat() -> None:
        working = [i for i, one in view.live.items() if one.intent.strategy == strategy]
        held = view.book.positions_by_strategy.get(strategy, {})
        holds = [str(instrument) for instrument, qty in held.items() if qty != 0]
        if holds:
            answers.refuses(
                f"{strategy} holds a position in {', '.join(sorted(holds))}, and a sample opens "
                "from flat. Once it is flat, `ithildin strategy off` keeps it so until the opening"
            )
        if working:
            answers.refuses(f"{strategy} has {len(working)} working orders")
        if not holds and not working:
            answers.holds(f"{strategy} holds no position and has no working order")

    answers.ask("the strategy's switch", on)
    answers.ask("the strategy's positions and orders", flat)


def _stops_nothing(key: str | None, firing: str | None, registration: Registration) -> bool:
    """Whether a firing stops no opening: another strategy's halt, or this one's retirement."""
    if key is None or firing is None or "/" not in firing:
        return False
    if firing.partition("/")[0] != registration.strategy:
        return True
    return is_retired_firing(firing)


def _caps(store: BlobStore, account: Account) -> tuple[bytes, str]:
    """The canonical bytes of the hard caps in force, and the SHA-256 of the stored blob."""
    data = _read(store, caps_key(account.name))
    if data is None:
        raise Refused(f"{caps_key(account.name)} is not stored")
    return encode(parse_caps(data, account.name)), sha256_of(data)


def _decision_path(answers: _Answers, pair: _Pair, registration: Registration) -> str:
    strategy = pair.settings(registration.strategy)
    version = decision_path_version(strategy, pair.package)
    if version != registration.decision_path:
        answers.refuses(
            f"paper's release has the decision path {version}, and the registration names "
            f"{registration.decision_path}"
        )
    else:
        answers.holds(f"paper's release has the decision path {version}")
    costs = strategy.section("cost")
    absent = [one for one in strategy.instruments if not costs.get(one)]
    standing = [one for one in strategy.instruments if any(map(_stands_in, costs.get(one) or ()))]
    if absent or standing:
        raise Refused(
            f"{registration.strategy}'s cost terms are placeholders or missing for "
            f"{', '.join([*absent, *standing])}"
        )
    answers.holds(f"no cost term of {registration.strategy} is a placeholder")
    for one in strategy.instruments:
        if any(_source(term).startswith(_ASSUMED) for term in costs[one]):
            answers.note(f"a cost term of {one} is assumed, and no fill has measured it")
    return version


def _source(term: Mapping[str, object]) -> str:
    return str(term.get("source", _PLACEHOLDER)).strip().casefold()


def _stands_in(term: Mapping[str, object]) -> bool:
    return _source(term).startswith(_PLACEHOLDER)


def _gaps(answers: _Answers, registration: Registration, approved: _Approved | None) -> None:
    """Each gap an opening needs accepted, and where the registration links its acceptance.

    A comment stands in this repository or in the approving one. No line prints an address in any
    other, or in the approving one, since each names a repository that may be private.
    """
    private = None if approved is None else approved.repository.lower()
    accepted, elsewhere = {}, set()
    for one in registration.accepted_gaps:
        repository = comment_repository(one.accepted)
        if repository == REPOSITORY:
            accepted[one.gap] = one.accepted
        elif repository == private:
            accepted[one.gap] = "a comment in the approving repository"
        else:
            elsewhere.add(one.gap)
            answers.refuses(
                f"the comment linked for the gap {one.gap!r} is in neither this repository nor "
                "the approving one"
            )
    for gap, why in PAPER_GAPS.items():
        if gap in accepted:
            answers.holds(f"the registration links {accepted[gap]} for the gap {gap!r}")
        elif gap not in elsewhere:
            answers.refuses(f"the registration links no acceptance of the gap {gap!r}, that {why}")
    for gap in sorted(set(accepted) - set(PAPER_GAPS) - set(LIVE_GAPS)):
        answers.note(
            f"the accepted gap {gap!r} is on no list this release holds, so nothing reads it"
        )
    left = [(gap, why) for gap, why in LIVE_GAPS.items() if gap not in accepted]
    for gap, why in left:
        answers.note(
            f"a pass could not be cited for the Live step unless this gap was closed: no "
            f"acceptance of {gap!r} is linked. {why[0].upper()}{why[1:]}"
        )
    if not left:
        answers.note(
            "a comment is linked for every gap the Live step asks about before an opening, so a "
            "pass could be cited for it once the charter's other conditions hold and each comment "
            "is the owner's, on #46 or in the approving repository, for this strategy and sample, "
            "and older than the opening day"
        )


def _alarms(answers: _Answers) -> None:
    """Each alarm that must exist before an opening."""
    built = 0
    for alarm in OPENING_ALARMS:
        if alarm.waits_on is None:
            built += 1
            if alarm.tests_alone:
                answers.note(f"no drill can fire the alarm {alarm.row!r}. {alarm.tests_alone} does")
        else:
            answers.refuses(
                f"the alarm {alarm.row!r} is not built, which issue #{alarm.waits_on} does"
            )
    answers.holds(f"{built} of the {len(OPENING_ALARMS)} alarms an opening needs are built")


def _route(
    answers: _Answers,
    tools: Tools,
    shadow: Callable[[], Tools],
    files: _Files,
    release: Path | None,
    route: PageRoute,
) -> None:
    """Whether the newest drill of a route passed, and the route has not changed since."""
    place = next(one for one in ACCOUNTS.values() if one.environment == "shadow")
    store = shadow().store
    again = f"Run one of these drills on shadow: {', '.join(route.drills)}"
    record = _passed(store, place, route.drills, tools.now(), route.says, again)
    if release is None:
        raise Refused("paper's release could not be read, so no change to the route can be seen")
    said = f"the drill {record.drill} of {record.session}"
    commit = commit_of(store, record.digest, said)
    changed = page_route_changes(route, files.at(commit), release)
    if changed:
        raise Refused(
            f"it changed since {said}, at commit {commit[:12]}: {', '.join(changed)}. {again}"
        )
    answers.holds(f"{said} shows {route.says}, unchanged since")


def _address(answers: _Answers, tools: Tools, account: Account) -> None:
    """Whether a page sent to paper's own topic has reached the phone.

    Each route's drill runs on shadow, whose topic is another, so this one drill runs on paper.
    """
    says = "a push on paper's own topic reaching the phone"
    record = _passed(
        tools.store, account, (_TOPIC,), tools.now(), says, f"Run the drill {_TOPIC} on paper"
    )
    if tools.now() - record.at > _CONFIRMED_FOR:
        raise Refused(
            f"the drill {record.drill} of {record.session} is older than {_CONFIRMED_FOR.days} "
            f"days. Run the drill {_TOPIC} on paper"
        )
    answers.holds(f"the drill {record.drill} of {record.session} shows {says}")


def _passed(
    store: BlobStore,
    place: Account,
    drills: tuple[str, ...],
    now: datetime,
    says: str,
    again: str,
) -> DrillRecord:
    """The newest record of any of `drills` in one environment, or a refusal unless it passed.

    The newest decides, because no record is ever written over, so one that was corrected or
    failed later is a newer record.
    """
    records = list(_records(store, drills))
    if not records:
        raise Refused(f"no drill has shown {says}. {again}")
    key, data = max(records, key=lambda one: one[0].rpartition("/")[2])
    try:
        record = read_drill_record(data)
    except CodecError:
        raise Refused(f"its newest record, {key}, is not one this checkout reads") from None
    expected = DRILL_RECORD_FORMAT if record.bundle is None else BUNDLE_DRILL_RECORD_FORMAT
    if (record.format, record.drill, record.environment, record.deployment) != (
        expected,
        key.split("/")[1],
        place.environment,
        place.deployment,
    ):
        raise Refused(f"its newest record, {key}, is another drill's or another environment's")
    if record.at > now:
        raise Refused(f"its newest record, {key}, is dated after now. Check this machine's clock")
    if not record.held or record.push is not True:
        raise Refused(
            f"its newest drill, {record.drill} of {record.session}, did not pass: "
            f"{'the outcome held' if record.held else 'the outcome did not hold'} and the push "
            f"{'arrived' if record.push else 'did not arrive'}. {again}"
        )
    return record


def _records(store: BlobStore, drills: tuple[str, ...]) -> Iterator[tuple[str, bytes]]:
    """The newest stored record of each of `drills`, by its key."""
    for drill in drills:
        prefix = drill_records_prefix(drill)
        try:
            keys = [str(key) for key in store.list(prefix, None)]
            if keys:
                yield max(keys), store.get(max(keys))
        except StoreError as error:
            raise Unreachable(f"{prefix} could not be read: {error.answer}") from None


def _write(tools: Tools, account: Account, registration: Registration, by: str, say: Say) -> None:
    """Store `opened.json` once, or find the one an earlier run of this opening stored."""
    key = sample_opened_key(account.name, registration.name)
    at: datetime = tools.now().astimezone(UTC)
    record = SampleOpened(
        SAMPLE_FORMAT, account.name, registration.name, registration.sha256, at, by
    )
    data = encode(record)
    try:
        tools.store.create(key, data, sha256_of(data))
    except KeyExists:
        found = _opened(tools.store, account, registration.name)
        if found is None or found.registration_sha256 != registration.sha256:
            raise Refused(f"{key} holds an opening of another file than main's") from None
        say(f"{key} was stored at {found.at:%Y-%m-%dT%H:%M}Z, so this run finishes that opening")
        return
    except StoreError as error:
        raise _store_said(
            error,
            f"{key} may not have been stored. {_half(registration.name)}",
            f"{key} was not stored",
        ) from None
    say(f"stored {key}")
