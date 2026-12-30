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
   held. A new model under the same id and instruments is allowed, since it is the one way out
   when the model itself is what fails.
4. **A session keeps the strategies it started with.** From a quarter of an hour before a
   session's run starts until its close, a change of strategy, instruments or decision times is
   refused, and so is a smaller `max_order_qty`. A decision after the check could open the
   position the check looks for, and the dead-man check would watch times the session does not
   keep. The hours are read once more just before the pin is written, so that write has the
   quarter of an hour to land in before a run reads the pin. A corrected model for the same ones
   is not refused, unless a sample is open on the old one. Neither is a repair, before a plan is
   stored, of a pin whose choice nothing can read, since a run almost always halts on that.
5. **It writes in one order: the change record, the bundle, the pin.** A run that stopped part way
   leaves a pin that names what it named before or a stored bundle, and a second run finishes it.
   A stored bundle is never written over. The pin is written on the tag it was read with, or
   created where none was stored.
6. **Paper takes only a bundle shadow has run well.** The newest session on the bundle that held a
   decision decides, one still running included. It finished, a decision of it ran with no stage
   halted, and its comparison with a replay matched every decision, by the test the promotion job
   gives an image's. A newer plan of shadow's this checkout cannot read refuses too. Which release
   shadow ran the bundle on is printed too, since paper's may be another. Shadow's bucket is read
   through a login that can only read. Shadow is where a bundle first runs, so it is asked
   nothing.

Of a bundle it cannot judge two things. It says so before the person answers, the second only
where the choice changes.

1. What a worker reads as it starts, whose loaders this tool may not import: the rows a bundle adds
   to `data`'s own files, whether its model starts, and the sections of its settings that data,
   alpha, portfolio construction, costs and execution read.
2. What the gate weighs at a session's own prices and times. Every limit but `max_order_qty`, a
   stress record, a decision time and an order's type can each make it refuse an order that
   closes, and the journal holds no price to tell. Refusing every tighter one instead would keep
   a strategy that always holds something from ever taking one.
"""

from __future__ import annotations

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
    BUNDLE_STRATEGIES,
    IMAGE_SCHEDULES,
    IMAGE_STRATEGIES,
    SEND_STAGE,
    SUITE,
    Account,
    BlobMissing,
    Bundle,
    CodecError,
    Constraints,
    DecisionResult,
    Halt,
    KeyExists,
    Plan,
    ScheduleTime,
    StoreError,
    StrategyConfig,
    StrategySource,
    build_bundle,
    bundle_key,
    bundle_pin_key,
    caps_key,
    check_cron,
    decision_path_version,
    decode,
    hold_to_record,
    in_a_checkout,
    is_sha256,
    load_end,
    load_registration,
    load_sessions,
    parse_caps,
    pinned_strategies,
    plan_key,
    read_bundle,
    read_plan,
    read_records,
    read_result_key,
    refused_by,
    run_stop_key,
    sha256_of,
    to_utc,
    written_limits,
)
from ithildinruntime.core.comparison import NoComparison, matched, stored_comparison

from .clears import Tools, _caller, _view
from .pins import _BOTH, _bytes, _pin, _record, _said, _utc
from .release_check import Refused, Unreachable, commit_of
from .samples import _HERE, _PACKAGE, _RUN_STARTS, _same

__all__ = ["IMAGE", "CHANGE_FORMAT", "bundle_set"]

CHANGE_FORMAT = 1
IMAGE = IMAGE_STRATEGIES
# What this command's answers rest on, which the release has to hold as this checkout does: the
# whole of `core`, the journal's fold, the image's strategies, registrations and reference rows,
# and the models and cost code a strategy's decision path is worked out from. The names of its
# models are among those, which no bundle's model may take.
_COMMAND = "runtime/ithildin/bundles.py"
_RULES = (
    "core/**/*",
    "journal/**/*",
    "strategies/*",
    "registrations/*",
    "data/*.csv",
    "alpha/**/*",
    "cost/**/*",
    _COMMAND,
)
_MOVED = "moved"
# How long before a run starts a change stops, so its writes land before that run reads the pin.
_AHEAD = timedelta(minutes=15)
# How many files a refusal names.
_SHOWN = 5
# How many of shadow's latest sessions are read for one that ran a bundle well.
_LOOK_BACK = 60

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

    `name` is `None` where no pin is stored or its bytes name nothing, and `choice` where what it
    names cannot be read, so what the environment runs is not known.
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
    shadow: Callable[[], Tools],
) -> None:
    """Move the pin to the bundle built of `folder` or stored as `sha256`, or to the image's.

    `shadow` gives a session that can only read shadow's bucket, which paper's rule on a bundle
    asks for.
    """
    places = [a for a in ACCOUNTS.values() if a.environment == environment]
    held = _held(tools)
    choice = _asked(tools, folder, sha256)
    if held.tag is not None and held.name == choice.name and _published(tools, choice):
        say(f"nothing to do: {environment}'s pin names {_said_of(choice.name)} already")
        for place in places:
            cron = _crons(None, choice, place)[1]
            say(f"{place.name}'s dead-man check has to be set to `{cron}`, in New York time")
        return
    by = _caller(tools)
    digest = _release(tools, environment)
    if held.name == choice.name:
        # One name is one choice, even where the store lost the bundle that has it.
        held = replace(held, choice=choice)
    changes = any(_changes(held.choice, choice, place) for place in places)
    crons = [_crons(held.choice, choice, place) for place in places]
    _checked(tools, places, held, choice)
    takes = _taken_by(tools, places, held, changes)
    asked = choice.bundle is not None and environment != "shadow" and held.name != choice.name
    shadows = shadow() if asked else None
    if shadows is not None:
        _shadow_ran(shadows, choice.name, digest, say)
    if choice.bundle is not None:
        say(_UNJUDGED)
        # The image's strategies share no name with a bundle's, so a move to them strands whatever
        # one held. A bundle stored again is one choice, so neither has two to compare.
        if held.name != choice.name:
            say(_AT_ITS_PRICES)
    if held.name:
        was = _said_of(held.name)
    elif held.tag is None:
        was = "nothing, since no pin says which strategies are its own,"
    else:
        was = "what this command cannot read"
    say(
        f"{environment} runs {was} now, and will run {_said_of(choice.name)} from the session of "
        f"{takes.day}{'' if takes.sure else ', if its start runs again'}, because {why}"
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
            if shadows is not None:
                # Shadow may have started a session on it since. What it showed is said already.
                _shadow_ran(shadows, choice.name, digest, lambda _: None)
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
    if tools.now() < to_utc(takes.day, _RUN_STARTS, load_sessions()):
        say(f"{done}The session of {takes.day} takes it")
        return
    say(
        f"{done}The run of {takes.day} may have started already, so it takes this choice only if "
        "its start runs again. Its plan says which it runs, by the bundle it names, or by naming "
        "none where it runs the image's"
    )


_UNJUDGED = (
    "this command cannot judge what a worker reads as it starts: the rows a bundle adds to data's "
    "own files, whether its model starts, and its settings for data, alpha, portfolio "
    "construction, costs and execution. A worker halts the session on one it refuses"
)
_AT_ITS_PRICES = (
    "this command cannot judge what the gate weighs at a session's prices and times. Where an "
    "account holds anything, compare the two choices first: a tighter limit, a larger stress "
    "record, a later decision time or another order type can make the gate refuse the order that "
    "closes it"
)


# What the pin names, and what was asked for


def _held(tools: Tools) -> _Held:
    key = bundle_pin_key()
    try:
        # The tag is read first, so a pin moved between the two reads fails the write on it.
        tag = tools.store.head(key).etag
        name = pinned_strategies(tools.store.get(key))
    except BlobMissing:
        return _Held(None, None, None)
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
        return pinned_strategies(tools.store.get(key))
    except StoreError as error:
        raise Unreachable(
            f"the pin moved, but reading it back failed ({error.answer}). {_AGAIN}"
        ) from None


def _asked(tools: Tools, folder: Path | None, sha256: str | None) -> _Choice:
    if folder is not None:
        real = folder.resolve()
        if in_a_checkout(real):
            raise Refused(
                "that folder is inside a checkout of this repository, whose files are one commit "
                "away from public, so move it out"
            )
        try:
            data = build_bundle(real)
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


def _changes(old: _Choice | None, new: _Choice, place: Account) -> bool:
    """Whether a session on the old choice could do what the new one must not be moved under.

    It could where the strategies, their instruments or their times change, or where a
    `max_order_qty` falls, since the old one could still open more than the new could close.
    """
    if old is None:
        return True
    with _halted("the choice"):
        runs, limits = new.runs(place), new.limits(place)
    try:
        return old.runs(place) != runs or any(
            most > limits[name].max_order_qty[leg]
            for name, one in old.limits(place).items()
            for leg, most in one.max_order_qty.items()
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
            _journal(tools, place, choice)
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


def _journal(tools: Tools, place: Account, choice: _Choice) -> None:
    """Refuse a choice that strands a position or an order, or that ends an open sample.

    A choice without a sample's registration ends or halts it, and one that changes its
    strategy's decision path ends it for good. One that declares that sample's end is taken.
    """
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
    for strategy, sizes in sorted(legs.items()):
        if strategy not in {*trades, *place.strategies, *BUNDLE_STRATEGIES}:
            # One the image retired, which no choice runs, so this choice strands nothing new.
            continue
        allowed = trades[strategy].max_order_qty if strategy in trades else {}
        if strategy not in trades:
            lacks = f"does not run {strategy}"
        elif sizes.keys() - allowed.keys():
            lacks = f"drops an instrument of {strategy}"
        elif any(size > allowed[leg] for leg, size in sizes.items()):
            lacks = f"sets a max_order_qty of {strategy} below it"
        else:
            continue
        raise Refused(
            f"{place.name} holds a position or a live order of {strategy}, and the choice {lacks}, "
            "so nothing would close it. Move to a choice that still runs it with those "
            "instruments and sizes until it holds nothing"
        )
    ended = {end.opened for end in view.sample_ends.values()}
    files = choice.source.registrations
    settings = {one.name: one for one in choice.strategies(place)}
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
        if seq in ended:
            continue
        with _halted("the choice"):
            if load_end(files, load_registration(files, sample.registration)) is not None:
                continue
            strategy = settings.get(sample.strategy)
            path = None if strategy is None else decision_path_version(strategy)
        if path != sample.decision_path:
            does = "does not run" if path is None else "changes the decision path of"
            raise Refused(
                f"entry {seq} of {place.name}'s journal opened the sample {sample.registration}, "
                f"which has not ended, and the choice {does} {sample.strategy}. That would end the "
                "sample for good. Move to a choice that keeps the path, or to a bundle that "
                "declares the sample's end"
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
        # A run almost always halts on a pin whose choice nothing can read.
        near = now >= starts - _AHEAD and held.choice is not None
        if changes and (planned or near):
            raise Refused(
                f"the run of {today.day} has started or is about to, so a change of strategy, "
                "instruments or decision times, or a smaller max_order_qty, waits until the close "
                f"at {today.close:%H:%M} UTC"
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


# What shadow showed


def _shadow_ran(shadow: Tools, sha256: str, digest: str, say: Callable[[str], None]) -> None:
    """Say which session of shadow's ran the bundle well, or refuse and say what it lacked.

    The newest one on it that held a decision decides alone, so a fault a later release mended
    holds no bundle, and a good session never hides a newer one that differed, never finished, is
    still running or cannot be read. A session of no decision, such as a market holiday's, says
    nothing of a bundle. `digest` is the release paper's pin names.
    """
    (place,) = (a for a in ACCOUNTS.values() if a.environment == "shadow")
    table, now = load_sessions(), shadow.now()
    # Today's counts from its first plan, since a session under way may have halted already.
    begun = [day for day in table.sessions if day <= now.date()]
    bad = "paper takes only a bundle shadow has run well, and"
    unread = ""

    def read(key: str, what: str) -> bytes | None:
        try:
            return shadow.store.get(key)
        except BlobMissing:
            return None
        except StoreError as error:
            raise _said(error, f"{what} could not be read") from None

    for day in sorted(begun)[: -_LOOK_BACK - 1 : -1]:
        run = day.isoformat()
        data = read(plan_key(place.deployment, run), f"shadow's plan of {run}")
        try:
            plan = None if data is None else read_plan(data)
        except CodecError:
            unread = unread or (
                f"this checkout does not read shadow's plan of {run}, which may name this one. "
                "Paper takes a bundle again once its pin names a release that reads that plan. "
                "Where shadow's own release does not read it either, tell the owner"
            )
            continue
        if plan is None or plan.bundle != sha256 or not plan.decisions:
            continue
        if unread:
            raise Refused(f"{bad} {unread}")
        ran = 0
        try:
            why, ran = _lacks(shadow, place, plan, read)
        except CodecError:
            why = "it holds a record this checkout does not read"
        except NoComparison:
            why = "it stored no comparison with a replay"
        if why is not None:
            raise Refused(
                f"{bad} shadow's newest session on this one does not show that. {run}: {why}"
            )
        say(
            f"shadow ran {_said_of(sha256)} well in its session of {run}, where {ran} of "
            f"{len(plan.decisions)} decisions ran with no stage halted"
        )
        if plan.release != digest:
            say(
                f"that session ran on {plan.release}, and paper's pin names {digest}, so shadow "
                "has not shown the two together"
            )
        return
    none = f"none of shadow's last {_LOOK_BACK} sessions ran a decision on this one"
    raise Refused(f"{bad} {unread or f'{none}. Give it to shadow first'}")


def _lacks(
    shadow: Tools, place: Account, plan: Plan, read: Callable[[str, str], bytes | None]
) -> tuple[str | None, int]:
    """What a session lacks to say its bundle ran well, or `None`, and how many decisions ran."""
    run = plan.run
    if read(run_stop_key(place.deployment, run), f"shadow's stop of {run}") is None:
        # Shadow stores a session's stop about half an hour after its close.
        return (
            "it has not finished. Where it ran today, try again once `ithildin status` shows its "
            "stop. Otherwise shadow has to run this one again"
        ), 0
    prefix = f"runs/{place.deployment}/{run}/"
    try:
        named = [(key, read_result_key(key)) for key in shadow.store.list(prefix, None)]
    except StoreError as error:
        raise _said(error, f"shadow's run of {run} could not be listed") from None
    halted: dict[str, set[bool]] = defaultdict(set)
    sent = set()
    for key, found in named:
        if found is not None:
            decision, stage = found
            data = read(key, f"shadow's result of {stage} in {run}")
            halted[decision].add(data is None or decode(data, DecisionResult).halt is not None)
            if stage == SEND_STAGE:
                sent.add(decision)
    ran = sum(halted[decision] == {False} for decision in sent)
    if not ran:
        return "no decision of it ran with no stage halted", 0
    if not matched(plan, stored_comparison(read, place.deployment, plan)):
        return "its comparison with a replay does not match on every decision", ran
    return None, ran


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
        now = pinned_strategies(tools.store.get(key))
    except BlobMissing:
        now = None
    except StoreError as unread:
        raise Unreachable(
            f"the pin may not have moved ({failed}), and reading it back failed too "
            f"({unread.answer}). {_AGAIN}"
        ) from None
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
