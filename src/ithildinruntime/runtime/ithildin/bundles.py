"""`ithildin bundle set`: which strategies shadow or paper runs next, the image's or a bundle's.

An environment's `release/bundle.json` always says one of two things, `{"strategies": "image"}`
or `{"strategies": "<the SHA-256 of a bundle>"}`. The bundle itself sits beside it, under
`release/bundles/`, named by that hash. This command publishes a bundle and moves the pin, to a
bundle just built, to one already stored, or to the image's strategies. docs/design.md's
`#### Where a strategy comes from` says what a bundle is, and docs/architecture/07-deployment.md's
`#### How the strategies' pin is checked and written` holds the reasoning.

1. **Everything that can refuse comes before the first write**, as `ithildin pin set` does it.
   Then the person types the environment's name, and each check whose answer can change while
   they read is asked again.
2. **It judges with the release's own rules.** `core` reads the bundle, and the image's files say
   what its strategies are. So this checkout's copies have to match the pinned release's, byte
   for byte, and the refusal names the commit to run from. The files at that commit are read as
   data, and neither the release's code nor the bundle's runs here.
3. **It strands nothing.** A position or a live order under a strategy the new choice does not
   run would never be closed, because every later decision halts on it. An instrument the new
   choice drops does the same, and so does a `max_order_qty` below what is held, since one order
   closes a position and the gate refuses one that large. What a live order could add counts as
   held. Three more limits can refuse an order that closes, so none may be tighter than the old
   choice's while anything is held: `max_net`, `max_open_orders` and `moc_cutoff`. A new model
   under the same id and instruments is allowed, since it is the one way out when the model
   itself is what fails.
4. **A session keeps the strategies it started with.** From a quarter of an hour before a
   session's run starts until its close, a change of strategy, instruments or decision times is
   refused, and so is a tighter limit of the four in rule 3. A decision after the check could
   open the position the check looks for, and the dead-man check would watch times the session
   does not keep. The hours are read once more just before the pin is written, so that write has
   the quarter of an hour to land in before a run reads the pin. A corrected model for the same
   ones is not refused, and neither is a repair, before a plan is stored, of a pin whose choice
   nothing can read, since a run almost always halts on that.
5. **It writes in one order: the change record, the bundle, the pin.** A run that stopped part way
   leaves a pin that names what it named before or a stored bundle, and a second run finishes it.
   A stored bundle is never written over. The pin is written on the tag it was read with, or
   created where none was stored.

Until `core.BUNDLE_READER` names the pull request that first reads the pin, no release would run
a bundle the pin named, so the command takes the image's strategies alone. It does not yet ask
whether shadow has run a bundle well before paper takes it, which that pull request adds.

What it cannot judge is what a worker reads as it starts, whose loaders this tool may not import:
the rows a bundle adds to `data`'s own files, whether its model starts, and the sections of its
settings that alpha, portfolio construction, costs and execution read. It says so for each bundle.
"""

from __future__ import annotations

import json
import tempfile
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from ithildinruntime.core import (
    ACCOUNTS,
    BUNDLE_READER,
    IMAGE_SCHEDULES,
    SUITE,
    Account,
    BlobMissing,
    Bundle,
    Constraints,
    Halt,
    KeyExists,
    ScheduleTime,
    StoreError,
    StrategyConfig,
    StrategySource,
    build_bundle,
    bundle_key,
    bundle_pin_key,
    caps_key,
    check_cron,
    hold_to_record,
    is_sha256,
    load_sessions,
    parse_caps,
    plan_key,
    read_bundle,
    read_records,
    refused_by,
    sha256_of,
    to_utc,
    written_limits,
)

from .clears import Tools, _caller, _view
from .pins import _BOTH, _bytes, _pin, _record, _said, _utc
from .release_check import Refused, Unreachable, commit_of
from .samples import _HERE, _PACKAGE, _RUN_STARTS, _same

__all__ = ["IMAGE", "CHANGE_FORMAT", "bundle_set"]

CHANGE_FORMAT = 1
# The word the pin holds for the image's own strategies.
IMAGE = "image"
# What this command's answers rest on, which the release has to hold as this checkout does: the
# whole of `core`, the journal's fold, the image's strategies, registrations and reference rows,
# and the names of its models, which no bundle's model may take.
_COMMAND = "runtime/ithildin/bundles.py"
_RULES = (
    "core/**/*",
    "journal/**/*",
    "strategies/*",
    "registrations/*",
    "data/*.csv",
    "alpha/models.py",
    _COMMAND,
)
_MOVED = "moved"
# How long before a run starts a change stops, so its writes land before that run reads the pin.
_AHEAD = timedelta(minutes=15)
# How many files a refusal names.
_SHOWN = 5

Say = Callable[[str], None]


@dataclass(frozen=True)
class _Choice:
    """The image's strategies, or one bundle's, with what each account would run under it."""

    data: bytes | None = None
    bundle: Bundle | None = None

    @property
    def name(self) -> str:
        """What the pin holds for it."""
        return IMAGE if self.bundle is None else self.bundle.sha256

    @property
    def source(self) -> StrategySource:
        return StrategySource(self.bundle)

    def schedules(self, place: Account) -> Mapping[str, Sequence[ScheduleTime]]:
        if self.bundle is None:
            return {name: IMAGE_SCHEDULES[name] for name in place.strategies}
        return self.bundle.schedules(place.name)

    def strategies(self, place: Account) -> tuple[StrategyConfig, ...]:
        return self.source.strategies(self.schedules(place))

    def limits(self, place: Account) -> dict[str, Constraints]:
        """The limits of each strategy the account would run, whose names are its instruments."""
        found = {}
        for one in self.strategies(place):
            try:
                found[one.name] = written_limits(one)
            except Halt as halt:
                raise self.said(
                    halt, f"strategies/{one.name}.toml", "core.written_limits"
                ) from None
        return found

    def runs(self, place: Account) -> dict[str, tuple[frozenset[str], tuple[ScheduleTime, ...]]]:
        """Each strategy the account would run, with its instruments and its decision times."""
        times = self.schedules(place)
        return {
            one.name: (frozenset(map(str, one.instruments)), tuple(times[one.name]))
            for one in self.strategies(place)
        }

    def said(self, halt: Halt, path: str, judge: str) -> Halt:
        """The refusal, with none of a bundle's text in it."""
        return halt if self.bundle is None else refused_by(path, halt, judge)


@dataclass(frozen=True)
class _Held:
    """What the pin names now, and the tag it was read with.

    `name` is `None` where the pin's bytes name nothing, and `choice` where what it names cannot
    be read, so what the environment runs is not known. An environment with no pin stored has
    only ever run the image's strategies, until a release reads the pin and halts without one.
    """

    name: str | None
    tag: str | None
    choice: _Choice | None


def bundle_set(
    tools: Tools,
    environment: str,
    folder: Path | None,
    sha256: str | None,
    why: str,
    ask: Callable[[str], str],
    say: Say,
) -> None:
    """Move the pin to the bundle built of `folder` or stored as `sha256`, or to the image's."""
    places = [a for a in ACCOUNTS.values() if a.environment == environment]
    held = _held(tools)
    choice = _asked(tools, folder, sha256)
    if held.tag is not None and held.name == choice.name and _published(tools, choice):
        say(f"nothing to do: {environment}'s pin names {_said_of(choice.name)} already")
        for place in places:
            cron = _crons(None, choice, place)[1]
            say(f"{place.name}'s dead-man check has to be set to `{cron}`, in New York time")
        return
    if choice.bundle is not None and BUNDLE_READER is None:
        raise Refused(
            "no release reads the pin yet, so a bundle it named would not run. Give --image, "
            "which is what every release runs today"
        )
    by = _caller(tools)
    digest = _release(tools, environment)
    if held.name == choice.name:
        # One name is one choice, even where the store lost the bundle that has it.
        held = replace(held, choice=choice)
    changes = any(_changes(held.choice, choice, place) for place in places)
    crons = [_crons(held.choice, choice, place) for place in places]
    _checked(tools, places, held, choice)
    takes = _taken_by(tools, places, held, changes)
    if choice.bundle is not None:
        say(_UNJUDGED)
    # Until a release reads the pin, a run that has started runs the image's whatever it holds.
    unread = BUNDLE_READER is None
    was = _said_of(held.name) if held.name else "what this command cannot read"
    say(
        f"{environment} runs {was} now, and will run {_said_of(choice.name)} from the session of "
        f"{takes.day}{'' if unread or takes.sure else ', if its start runs again'}, because {why}"
    )
    if ask(f"Type {environment} to go on: ").strip() != environment:
        raise Refused(f"{environment} was not typed, so nothing was written")
    moved = [
        (place, *both) for place, both in zip(places, crons, strict=True) if both[0] != both[1]
    ]
    try:
        with _set_back(moved, was):
            for place, old, new in moved:
                _check_moved(place, old, new, ask, say)
            _checked(tools, places, held, choice)
            takes = _still(tools, places, held, changes, takes)
            if _pin(tools)[0] != digest:
                raise Refused(
                    f"{environment}'s release moved while this command waited, so nothing was "
                    "written. Run it again"
                )
            record = {
                "format": CHANGE_FORMAT,
                "digest": digest,
                "strategies": choice.name,
                "replaced_strategies": held.name,
                "at": _utc(tools.now()),
                "by": by,
                "why": why,
            }
            _record(tools, record)
            _publish(tools, choice)
            takes = _still(tools, places, held, changes, takes)
            now = _move(tools, held, choice)
        if now == choice.name:
            now = _held_name(tools)
    except KeyboardInterrupt:
        raise Unreachable(f"it was stopped once the pin had moved. {_AGAIN}") from None
    if now != choice.name:
        raise Refused(
            f"another writer moved the pin to {_said_of(now) if now else 'what names nothing'}. "
            "Its record under release/changes/ says who. Run this command for the choice the pin "
            "names now, which gives the times its dead-man check needs. Then agree which stands"
        )
    done = f"{environment}'s pin names {_said_of(choice.name)}. "
    if unread or tools.now() < to_utc(takes.day, _RUN_STARTS, load_sessions()):
        say(f"{done}The session of {takes.day} takes it")
        return
    say(
        f"{done}The run of {takes.day} may have started already, so it takes this choice only if "
        "its start runs again"
    )


_UNJUDGED = (
    "this command cannot judge what a worker reads as it starts: the rows a bundle adds to data's "
    "own files, whether its model starts, and its settings for alpha, portfolio construction, "
    "costs and execution. A worker halts the session on one it refuses"
)


# What the pin names, and what was asked for


def _held(tools: Tools) -> _Held:
    key = bundle_pin_key()
    try:
        # The tag is read first, so a pin moved between the two reads fails the write on it.
        tag = tools.store.head(key).etag
        name = _named(tools.store.get(key))
    except BlobMissing:
        return _Held(IMAGE, None, _Choice()) if BUNDLE_READER is None else _Held(None, None, None)
    except StoreError as error:
        raise _said(error, f"the pin at {key} could not be read") from None
    if name is None or name == IMAGE:
        return _Held(name, tag, _Choice() if name else None)
    data = _bundle(tools, name)
    try:
        return _Held(name, tag, None if data is None else _judged(data, name))
    except Refused:
        # One this release refuses, which is what a corrected one replaces.
        return _Held(name, tag, None)


def _held_name(tools: Tools) -> str | None:
    """What the pin names after the write, or a line that says the write landed."""
    key = bundle_pin_key()
    try:
        return _named(tools.store.get(key))
    except StoreError as error:
        raise Unreachable(
            f"the pin moved, but reading it back failed ({error.answer}). {_AGAIN}"
        ) from None


def _named(data: bytes) -> str | None:
    """`image` or a bundle's hash, or `None` where the pin's bytes say neither."""
    try:
        name = json.loads(data)["strategies"]
    except (ValueError, KeyError, TypeError):
        return None
    return name if name == IMAGE or is_sha256(name) else None


def _asked(tools: Tools, folder: Path | None, sha256: str | None) -> _Choice:
    if folder is not None:
        try:
            data = build_bundle(folder)
        except Halt as halt:
            raise Refused(f"no bundle could be built of that folder: {halt.reason}") from None
        except OSError as error:
            raise Refused(f"that folder could not be read ({type(error).__name__})") from None
        return _judged(data, sha256_of(data))
    if sha256 is None:
        return _Choice()
    if not is_sha256(sha256):
        raise Refused(f"{sha256!r} is no bundle's name, which is 64 lowercase hex digits")
    data = _bundle(tools, sha256)
    if data is None:
        raise Refused(f"no bundle is stored at {bundle_key(sha256)}")
    return _judged(data, sha256)


def _bundle(tools: Tools, sha256: str) -> bytes | None:
    """The bytes stored under a bundle's name, or `None` where there are none."""
    key = bundle_key(sha256)
    try:
        return tools.store.get(key)
    except BlobMissing:
        return None
    except StoreError as error:
        raise _said(error, f"the bundle at {key} could not be read") from None


def _judged(data: bytes, sha256: str) -> _Choice:
    try:
        return _Choice(data, read_bundle(data, sha256))
    except Halt as halt:
        raise Refused(f"this checkout refuses the bundle: {halt.reason}") from None


def _published(tools: Tools, choice: _Choice) -> bool:
    """Whether nothing is left to publish, which holds for the image's strategies always."""
    return choice.data is None or _bundle(tools, choice.name) == choice.data


# What refuses


def _release(tools: Tools, environment: str) -> str:
    """The digest the release pin names, whose rules have to be this checkout's."""
    digest, _ = _pin(tools)
    commit = commit_of(tools.store, digest, f"{environment}'s pin")
    with tempfile.TemporaryDirectory() as folder:
        root = tools.github.tree(commit, Path(folder)) / _PACKAGE
        if not (root / _COMMAND).is_file():
            raise Refused(
                f"the release {environment} runs, built from commit {commit}, is from before this "
                "command. Wait until a release that holds it reaches that environment"
            )
        other = [one for one in _rules(_HERE, root) if not _same(_HERE / one, root / one)]
    if other:
        shown = ", ".join(other[:_SHOWN]) + (", and more" if len(other) > _SHOWN else "")
        raise Refused(
            f"this checkout's {shown} is not the release's, so its answers could be another "
            f"release's. Run the command from a checkout of commit {commit}"
        )
    return digest


def _rules(*roots: Path) -> list[str]:
    """Every file `_RULES` names in either package, so one the other lacks is seen too."""
    return sorted(
        {
            path.relative_to(root).as_posix()
            for root in roots
            for rule in _RULES
            for path in root.glob(rule)
            if path.is_file() and "__pycache__" not in path.parts and not path.name.startswith(".")
        }
    )


def _still(
    tools: Tools, places: Sequence[Account], held: _Held, changes: bool, takes: _Takes
) -> _Takes:
    """The session that takes the pin now, where a change still goes to the one it was read for."""
    now = _taken_by(tools, places, held, changes)
    if changes and now.day != takes.day:
        raise Refused(
            f"the session of {takes.day} no longer takes it, because this command waited too "
            "long, so the pin was not moved. Run it again"
        )
    return now


def _tighter(old: Constraints, new: Constraints) -> str | None:
    """A limit the new choice sets tighter, of those the gate holds a closing order to.

    `max_order_qty` is left out, because the size held says whether it closes.
    """
    if new.max_net < old.max_net:
        return "max_net"
    if new.max_open_orders < old.max_open_orders:
        return "max_open_orders"
    # The minutes before the close from which no market-on-close order goes out.
    return "moc_cutoff" if new.moc_cutoff > old.moc_cutoff else None


def _changes(old: _Choice | None, new: _Choice, place: Account) -> bool:
    """Whether a session on the old choice could do what the new one must not be moved under.

    It could where the strategies, their instruments or their times change, or where a limit on
    a closing order tightens, since the old one could still open more than the new could close.
    """
    if old is None:
        return True
    with _halted("the choice"):
        runs, limits = new.runs(place), new.limits(place)
    try:
        return old.runs(place) != runs or any(
            _tighter(one, limits[name])
            or any(
                most > limits[name].max_order_qty[leg] for leg, most in one.max_order_qty.items()
            )
            for name, one in old.limits(place).items()
        )
    except Halt:
        return True


def _crons(old: _Choice | None, new: _Choice, place: Account) -> tuple[str | None, str]:
    """The dead-man check's cron under each choice, the old one's `None` where it is not known."""
    try:
        with _halted("the choice"):
            after = check_cron(new.schedules(place))
    except ValueError as error:
        # The error names the times, which are a bundle's own text.
        why = f"{error}" if new.bundle is None else "its times fit no one cron expression"
        raise Refused(f"{place.name}'s dead-man check cannot follow the choice: {why}") from None
    try:
        return None if old is None else check_cron(old.schedules(place)), after
    except (Halt, ValueError):
        return None, after


def _check_moved(
    place: Account, old: str | None, new: str, ask: Callable[[str], str], say: Say
) -> None:
    """Wait for the owner's word that the dead-man check on healthchecks.io was moved."""
    say(
        f"{place.name}'s dead-man check runs at `{old or 'a time that could not be read'}` now, "
        f"and the choice needs `{new}`, both in America/New_York. Set it on healthchecks.io now, "
        "since a check at the old times pages for a run that is well or misses one that is dead"
    )
    if ask(f"Type {_MOVED} once it is set: ").strip() != _MOVED:
        raise Refused(f"{_MOVED} was not typed, so nothing was written")


@contextmanager
def _set_back(moved: Sequence[tuple[Account, str | None, str]], was: str) -> Iterator[None]:
    """Where the pin may not have moved, say what the dead-man check goes back to.

    The check may have been set whatever was typed, so the prompt is inside this too. An old
    choice nothing could read has no times to go back to, and no run keeps any under it.
    """
    try:
        try:
            yield
        except KeyboardInterrupt:
            raise Unreachable(f"it was stopped part way. {_AGAIN}") from None
    except (Refused, Unreachable) as error:
        back = " and ".join(
            f"{place.name}'s dead-man check back to `{old}`" for place, old, _ in moved if old
        )
        if not back:
            raise
        raise type(error)(
            f"{error}. Unless the move is finished at once, set {back} on healthchecks.io for as "
            f"long as the pin names {was}"
        ) from None


def _checked(tools: Tools, places: Sequence[Account], held: _Held, choice: _Choice) -> None:
    """Refuse a choice an account's journal or caps cannot take.

    The journals come first, since the owner would move the caps for a choice they still refuse.
    A choice that changes nothing strands nothing it did not already, so only its caps are read.
    """
    for place in places:
        if held.name != choice.name:
            _journal(tools, place, choice, held.choice)
    for place in places:
        _caps(tools, place, choice)


def _caps(tools: Tools, place: Account, choice: _Choice) -> None:
    key = caps_key(place.name)
    try:
        data = tools.store.get(key)
    except BlobMissing:
        raise Refused(f"{key} is not stored, so every decision would halt") from None
    except StoreError as error:
        raise _said(error, f"{key} could not be read") from None
    with _halted(f"{place.name}'s hard caps"):
        caps = parse_caps(data, place.name)
    moves = choice.source.stress_moves
    records = read_records(moves) if isinstance(moves, Path) else moves
    with _halted("the choice"):
        written = choice.limits(place)
    for limits in written.values():
        try:
            hold_to_record(limits, caps, records)
        except Halt as halt:
            # Its words can hold a figure of the bundle's own record.
            why = f": {halt.reason}" if choice.bundle is None else ""
            raise Refused(
                f"{place.name}'s hard caps do not fit {limits.strategy}, so every decision would "
                f"halt{why}. The caps name a stress record of the strategy by "
                "stress_vintage, stress_through and stress_move, hold stress_high at or above each "
                "of its records, and name each of its instruments under max_order_qty and "
                "max_position. The owner moves them once the present run has "
                "ended, and then runs this again"
            ) from None


def _journal(tools: Tools, place: Account, choice: _Choice, old: _Choice | None) -> None:
    """Refuse a choice that strands a position or an order, or lacks a sample's registration."""
    view = _view(tools.journal(place))
    # The least and the most each leg may come to hold, as its live orders fill or do not.
    least: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    with _halted(f"{place.name}'s journal"):
        # A book with a fill in dispute, or one no order matches, halts here.
        book = view.book.positions_by_strategy
    for strategy, positions in book.items():
        for instrument, qty in positions.items():
            if qty != 0:
                least[strategy, str(instrument)] = qty
    most = least.copy()
    for order in view.live.values():
        intent = order.intent
        # A contract suite's order carries its own word in place of a strategy, and ends itself.
        if intent.strategy != SUITE:
            left = intent.qty - order.filled
            (most if left > 0 else least)[intent.strategy, str(intent.instrument)] += left
    # One order closes a leg, so its size is the largest either could need.
    legs: dict[str, dict[str, Decimal]] = defaultdict(dict)
    for strategy, leg in least.keys() | most.keys():
        legs[strategy][leg] = max(abs(least[strategy, leg]), abs(most[strategy, leg]))
    with _halted("the choice"):
        trades = choice.limits(place)
    # The journal holds no prices, so these limits are read against the old ones, not the book.
    try:
        before = {} if old is None else old.limits(place)
    except Halt:
        before = {}
    for strategy, sizes in sorted(legs.items()):
        allowed = trades[strategy].max_order_qty if strategy in trades else {}
        if strategy not in trades:
            lacks = f"does not run {strategy}"
        elif sizes.keys() - allowed.keys():
            lacks = f"drops an instrument of {strategy}"
        elif any(size > allowed[leg] for leg, size in sizes.items()):
            lacks = f"sets a max_order_qty of {strategy} below it"
        elif strategy in before and (one := _tighter(before[strategy], trades[strategy])):
            lacks = f"sets a tighter {one} of {strategy} than the old one"
        else:
            continue
        raise Refused(
            f"{place.name} holds a position or a live order of {strategy}, and the choice {lacks}, "
            "so nothing may be able to close it. Move to a choice that still runs it with those "
            "instruments, sizes and limits until it holds nothing"
        )
    ended = {end.opened for end in view.sample_ends.values()}
    files = choice.source.registrations
    for seq, sample in view.samples.items():
        if seq in ended and sample.strategy not in trades:
            # Its limit has nothing left to judge, so its registration's loss halts nothing.
            continue
        name = f"{sample.registration}.toml"
        with _halted("the choice"):
            data = files.read(name, "a sample") if files.holds(name) else None
        if data is None or sha256_of(data) != sample.registration_sha256:
            raise Refused(
                f"entry {seq} of {place.name}'s journal opened the sample {sample.registration}, "
                "and the choice holds no registration of that name with the bytes it opened on. "
                f"That would halt {sample.strategy}, or end its sample for good"
            )


@dataclass(frozen=True)
class _Takes:
    """The session that takes the pin, and whether no run of it has started yet."""

    day: date
    sure: bool = True


def _taken_by(tools: Tools, places: Sequence[Account], held: _Held, changes: bool) -> _Takes:
    """The session that takes the pin, or a refusal where one under way must not see it change.

    The UTC date stands for the exchange's. The two differ only before 05:00 UTC, when the
    exchange's own day has closed and the next one's run has not begun, and both dates give one
    answer. An order can go out until its session's close, so a plan holds until then.
    """
    now, table = tools.now(), load_sessions()
    today = table.sessions.get(now.date())
    if today is not None and now < today.close:
        planned = any(_planned(tools, place, today.day) for place in places)
        starts = to_utc(today.day, _RUN_STARTS, table)
        # A run almost always halts on a pin whose choice nothing can read. The last line asks
        # for a read after the close, for one that did not.
        near = now >= starts - _AHEAD and held.choice is not None
        if changes and (planned or near):
            raise Refused(
                f"the run of {today.day} has started or is about to, so a change of strategy, "
                "instruments or decision times, or a tighter limit on a closing order, waits until "
                f"the close at {today.close:%H:%M} UTC"
            )
        if not planned:
            return _Takes(today.day, now < starts)
    later = [day for day in table.sessions if day > now.date()]
    if not later:
        raise Refused("the session table holds no later session. Tell the owner")
    return _Takes(min(later))


def _planned(tools: Tools, place: Account, day: date) -> bool:
    key = plan_key(place.deployment, day.isoformat())
    try:
        tools.store.head(key)
    except BlobMissing:
        return False
    except StoreError as error:
        raise _said(error, f"{key} could not be read") from None
    return True


# What writes


def _publish(tools: Tools, choice: _Choice) -> None:
    """Store the bundle, or leave the same bytes where they stand."""
    if choice.data is None:
        return
    key = bundle_key(choice.name)
    try:
        tools.store.create(key, choice.data, choice.name)
    except KeyExists:
        if _bundle(tools, choice.name) != choice.data:
            raise Refused(
                f"{key} holds other bytes, and the pin did not move. Tell the owner"
            ) from None
    except StoreError as error:
        raise _said(error, f"the pin did not move, and {key} may not be stored", _BOTH) from None


def _move(tools: Tools, held: _Held, choice: _Choice) -> str:
    """Write the pin on the tag it was read with, and say what it names now.

    That is another choice where another writer came first. A write that failed for any other
    reason says what it leaves.
    """
    key = bundle_pin_key()
    data = _bytes({"strategies": choice.name})
    try:
        if held.tag is None:
            tools.store.create(key, data, sha256_of(data))
        else:
            tools.store.replace_if_match(key, data, sha256_of(data), held.tag)
        return choice.name
    except StoreError as error:
        failed = error.answer
    # A write with no answer may have landed, so the pin itself says whether it moved.
    try:
        now = _named(tools.store.get(key))
    except BlobMissing:
        now = None
    except StoreError as unread:
        raise Unreachable(
            f"the pin may not have moved ({failed}), and reading it back failed too "
            f"({unread.answer}). {_AGAIN}"
        ) from None
    # The first pin names what a missing one reads as, so the choice itself counts as moved.
    if now is not None and (now == choice.name or now != held.name):
        return now
    if failed.startswith("403"):
        raise Refused(f"the pin did not move: the store refused this login ({failed}). {_BOTH}")
    raise Unreachable(f"the pin may not have moved ({failed}). {_AGAIN}")


_AGAIN = "Run the same command again, which finishes the move or says there is nothing to do"


def _said_of(name: str) -> str:
    return "the image's strategies" if name == IMAGE else f"the bundle {name}"


@contextmanager
def _halted(what: str) -> Iterator[None]:
    try:
        yield
    except Halt as halt:
        raise Refused(f"{what} cannot be used: {halt.reason}") from None
