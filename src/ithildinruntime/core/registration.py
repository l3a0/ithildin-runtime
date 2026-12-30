"""A registered sample's file, and the file beside it that declares the sample's end.

A registered sample is a paper run whose hypothesis is committed in writing before
it opens. docs/design.md's `### A strategy is judged over a sample, and runs
unchanged through it` says why, and #910 what this file holds. Each registration is
one TOML file, `<name>.toml`, in the `registrations` folder beside this package's
modules, so the release carries it and git shows it came before the opening session.
`Registration` below is the form: each field is a key of the file, and each nested
class a table of it.

1. **Every key is required** but the ones marked `optional`, and a key the form does
   not have is refused. Each refusal is a `Halt` naming the file and the key, because
   an absent term never reads as a default (hard limit 3).
2. **Neither file changes once merged.** `tests/test_registration.py` fails a change to a
   file of the folder already on `main`, and its removal. A date missed or a term changed before the
   opening takes a new file, and the old one gets an end file whose cause is
   `NEVER_OPENED`.
3. **An end is declared in `<name>.end.toml`** beside the registration, with its cause
   and its reason. It names the registration's SHA-256, so an end written for one file
   never closes another. The owner's early end is declared this way before it takes
   effect. One the supervisor makes is written here afterwards, because CI cannot read
   the journal.

The figures are decimals. A TOML float is read exactly, and never as a double.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .codec import CodecError, from_received
from .halt import Halt
from .limits import shown
from .names import is_name, is_registration_name, is_sha256
from .readers import REPOSITORY
from .sessions import load_sessions

__all__ = [
    "LIVE_GAPS",
    "NEVER_OPENED",
    "PAPER_GAPS",
    "REGISTRATIONS",
    "REGISTRATION_FORMAT",
    "Registration",
    "RegistrationFiles",
    "SampleEnd",
    "comment_repository",
    "is_end_cause",
    "load_end",
    "load_registration",
    "load_registrations",
    "parse_end",
    "parse_registration",
    "registration_names",
]

# The tracked registrations, which ship inside the package. The folder is absent until
# the first one is written, which #917 does.
REGISTRATIONS = Path(__file__).parents[1] / "registrations"
REGISTRATION_FORMAT = 1
# The cause of an end file for a registration whose sample never opened.
NEVER_OPENED = "never_opened"

# The gaps docs/design.md leaves open that a registration's `accepted_gaps` can name, each by
# the words `gap` has to hold, with what it is. No paper sample opens until the owner has
# accepted the first list. The second list refuses no opening. A sample that opens with one of
# its gaps neither linked nor closed cannot be cited for the Live step, as
# docs/team-charter.md's `### 5. Release` says. It holds the gaps rules 4 and 6 of design.md's
# `### A backtest names what it could not have traded, and each model states how it fails` name,
# but for two, and the owner's ruling on a reading outside its range, which is asked for at the
# same moment. A split of 1 percent or less is left out, because the owner accepted it for
# every sample. A forward split the step check passes is left out, because only a measurement
# of Schwab's restatement settles it, and no acceptance does.
# `tests/test_registration.py` pins both lists.
PAPER_GAPS: Mapping[str, str] = MappingProxyType(
    {"frozen quote": "a quote that stopped updating can read as a current one"}
)
LIVE_GAPS: Mapping[str, str] = MappingProxyType(
    {
        "wrong price sells a held leg": (
            "a wrong price that passes the data check can sell down a held leg inside the order cap"
        ),
        "wrong price silences the loss stop": (
            "a wrong price can read as a gain and keep the loss stop silent"
        ),
        "low price buys more": (
            "a price read low can buy more shares, bounded only by the cap that reads no price"
        ),
        "split error reads as a move": (
            "an error of any size in a split's record passes as a real move"
        ),
        "false split hides a move": (
            "a false split record on an instrument not held can hide a move"
        ),
        "wrong split ratio in history": (
            "a wrong split ratio in history can hide a move from the stress move"
        ),
        "small reverse split": (
            "a reverse split the step check passes and Schwab does not restate reads as a move, "
            "until a measurement of one is pinned"
        ),
        "split in a covered span": (
            "a split inside a span the file's covered rows say holds none reads as a move"
        ),
        "reading outside its range": (
            "whether a reading outside its range stops new entries is the owner's ruling"
        ),
    }
)

_END = ".end.toml"
_FILE = ".toml"
_CAUSE = re.compile(r"[a-z][a-z0-9_]{0,63}")
# The holding costs design.md's `### A fill is measured from the decision` asks every sample to
# name, each counted or left out with why, so none is left out without a word.
_HOLDING_TERMS = (
    "borrow availability", "borrow fee", "short proceeds", "debit balance", "distributions",
)  # fmt: skip
_COMMENT = re.compile(
    r"https://github\.com/([A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100})/(?:issues|pull)/[0-9]+"
    r"#issuecomment-[0-9]+"
)


def comment_repository(address: str) -> str:
    """The repository of a comment an `accepted_gaps` entry links, as `<owner>/<name>`.

    GitHub reads either part in any case, so it is given in lower case.
    """
    found = _COMMENT.fullmatch(address)
    if found is None:
        raise ValueError("no comment's address on GitHub")
    return found.group(1).lower()


def is_end_cause(value: object) -> bool:
    """Whether `value` is a word an end can carry as its cause, such as `never_opened`."""
    return isinstance(value, str) and _CAUSE.fullmatch(value) is not None


# The forms. Each gives the value it read, or None for one it refuses.


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _strategy(value: object) -> str | None:
    return value if is_name(value) else None  # type: ignore[return-value]


def _sha(value: object) -> str | None:
    return value if is_sha256(value) else None  # type: ignore[return-value]


def _cause(value: object) -> str | None:
    return value if is_end_cause(value) else None  # type: ignore[return-value]


def _day(value: object) -> date | None:
    # A datetime is a date to Python, and no session.
    return value if type(value) is date else None


def _session(value: object) -> date | None:
    day = _day(value)
    if day is None:
        return None
    try:
        load_sessions().session(day)
    except Halt:
        return None
    return day


def _count(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def _whole(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _figure(value: object) -> Decimal | None:
    if type(value) not in (int, Decimal):
        return None
    try:
        return from_received(value)  # type: ignore[arg-type]
    except CodecError:
        return None


def _above(value: object) -> Decimal | None:
    figure = _figure(value)
    return figure if figure is not None and figure > 0 else None


def _chance(value: object) -> Decimal | None:
    figure = _figure(value)
    return figure if figure is not None and 0 < figure < 1 else None


def _share(value: object) -> Decimal | None:
    figure = _figure(value)
    return figure if figure is not None and 0 <= figure < 1 else None


def _unit(value: object) -> str | None:
    return value if value in ("trades", "sessions") else None  # type: ignore[return-value]


def _sign(value: object) -> str | None:
    return value if value in ("negative", "positive") else None  # type: ignore[return-value]


def _comment(value: object) -> str | None:
    return value if isinstance(value, str) and _COMMENT.fullmatch(value) else None


_SAYS: dict[Callable[[object], object], str] = {
    _text: "text",
    _strategy: "a strategy's name",
    _sha: "a SHA-256",
    _cause: "a cause, one word in lower case",
    _day: "a date",
    _session: "the date of a session the calendar holds",
    _count: "a whole number above zero",
    _whole: "a whole number of zero or more",
    _figure: "a number",
    _above: "a number above zero",
    _chance: "a number above 0 and below 1",
    _share: "a number from 0 to below 1",
    _unit: '"trades" or "sessions"',
    _sign: '"negative" or "positive"',
    _comment: "the address of a comment on a GitHub issue",
}


def _key(form: Any, *, optional: bool = False) -> Any:
    """One key of a table: a form above, a table's class, or a list holding a table's class."""
    if optional:
        return field(default=None, kw_only=True, metadata={"form": form, "optional": True})
    return field(metadata={"form": form})


@dataclass(frozen=True)
class SampleSize:
    """How long the sample runs, with its bounds.

    The sample ends at the first of `registered`, `most_trades` and `longest_sessions`,
    pauses included, and one that ends below a lower bound has no verdict.
    """

    counted_in: str = _key(_unit)
    registered: int = _key(_count)
    least_trades: int = _key(_count)
    most_trades: int = _key(_count)
    least_sessions: int = _key(_count)
    longest_sessions: int = _key(_count)


@dataclass(frozen=True)
class Measure:
    """One figure the sample is judged by, net of costs."""

    name: str = _key(_text)
    definition: str = _key(_text)


@dataclass(frozen=True)
class CountedTerm:
    """One cost of holding a position the measures count, and the published text that gives it.

    A cost with no such text is unknown, so it is left out and never counted.
    """

    term: str = _key(_text)
    source: str = _key(_text)


@dataclass(frozen=True)
class LeftOutTerm:
    """One cost of holding a position the measures leave out, and why.

    It states `source`, the published text that gives the cost, or `no_source` with why there is
    none.
    """

    term: str = _key(_text)
    why: str = _key(_text)
    source: str | None = _key(_text, optional=True)
    no_source: str | None = _key(_text, optional=True)


@dataclass(frozen=True)
class HoldingTerms:
    """Which holding costs the measures count, and which they leave out and why.

    Between them the two lists name each term of `_HOLDING_TERMS`, and may name others.
    """

    counted: tuple[CountedTerm, ...] = _key([CountedTerm])
    left_out: tuple[LeftOutTerm, ...] = _key([LeftOutTerm])


@dataclass(frozen=True)
class Passing:
    """The result that counts as the edge holding.

    A sample passes where `measure` is at or above `at_least`. `level` is the chance that a
    strategy with no edge does so, as `null` states no edge and `test` works the chance out.
    The batch's control fixes it when the sample registers, and `level_from` shows how: the
    sample's place in the batch, the passes before it and the arithmetic. The reader refuses a
    level above the batch's rate, and nothing here checks the arithmetic, so a level under the
    rate can still be the wrong one. `power` is the chance that a strategy with an edge of
    `smallest_effect` passes, at the sample's lower bounds.
    """

    measure: str = _key(_text)
    at_least: Decimal = _key(_figure)
    null: str = _key(_text)
    # One side or two, and the distribution or the simulation, with its runs and its seed.
    test: str = _key(_text)
    smallest_effect: Decimal = _key(_above)
    level: Decimal = _key(_chance)
    level_from: str = _key(_text)
    power: Decimal = _key(_chance)
    independent_results: str = _key(_text)


@dataclass(frozen=True)
class Batch:
    """The online false-discovery-rate control every sample of the project is judged under.

    `control` names the procedure with its settings, so anyone can work out each sample's
    level. The first registration declares it, and `load_registrations` refuses another.
    """

    control: str = _key(_text)
    rate: Decimal = _key(_chance)


@dataclass(frozen=True)
class ExpectedLosses:
    """The drawdown in dollars and the losing streak to expect, and the rule that widened them.

    Both come from data already read, so they are exploratory and judge nothing.
    """

    drawdown: Decimal = _key(_above)
    losing_streak: int = _key(_count)
    drawn_from: str = _key(_text)
    widened_by: str = _key(_text)


@dataclass(frozen=True)
class Retiring:
    """The fall of the net result from its peak, in dollars, that retires the strategy.

    `false_rate` is how often it would retire a strategy that works. It comes from data already
    read, so it is exploratory. The check marks at the session's last decision, and a fill in
    the closing auction is newer than that mark, so `fall` has to allow for the move between.
    """

    fall: Decimal = _key(_above)
    checked: str = _key(_text)
    false_rate: Decimal = _key(_chance)


@dataclass(frozen=True)
class Stops:
    """The most human overrides, and the longest total pause a person starts or ends."""

    most_overrides: int = _key(_whole)
    longest_pause_sessions: int = _key(_whole)


@dataclass(frozen=True)
class ReplayShare:
    """The largest share of the decisions that asked a change the sample may score by replay."""

    largest_share: Decimal = _key(_share)


@dataclass(frozen=True)
class BreakReading:
    """One reading, named in advance, that would show the strategy's idea stopped working.

    `definition` says how it is worked out, and `range_from` what the range was built on, with
    each break period left out and the dated market event that names it. The range comes from
    data already read, so it is exploratory.
    """

    name: str = _key(_text)
    definition: str = _key(_text)
    range_from: str = _key(_text)
    low: Decimal = _key(_figure)
    high: Decimal = _key(_figure)
    readings_tried: int = _key(_count)


@dataclass(frozen=True)
class Reversion:
    """The evidence that a strategy's spread returns to its mean.

    `written_first` says where the test, its library, settings, level and window were written
    down before it ran. `tests_run` counts every such test run on the spread, since each is a
    try, or `no_tests_count` says why the count is unknown. `result` holds the statistic and
    what it showed. `half_life_sessions` is how long the spread takes to close half its distance
    from its mean, over `half_life_window`, and `no_half_life` says why the fit gives none. The
    result and the half-life come from data already read, so they are exploratory.
    """

    null: str = _key(_text)
    test: str = _key(_text)
    library: str = _key(_text)
    settings: str = _key(_text)
    level: Decimal = _key(_chance)
    window: str = _key(_text)
    # Which recorded prices the test read.
    vintage: str = _key(_text)
    written_first: str = _key(_text)
    result: str = _key(_text)
    half_life_window: str = _key(_text)
    half_life_sessions: Decimal | None = _key(_above, optional=True)
    no_half_life: str | None = _key(_text, optional=True)
    tests_run: int | None = _key(_count, optional=True)
    no_tests_count: str | None = _key(_text, optional=True)


@dataclass(frozen=True)
class Specification:
    """What the strategy bets on, when it loses, how it leaves a position and who it trades against.

    It states `longest_hold_sessions`, or `no_longest_hold` with why it sets no bound, and
    `reversion`, or `no_spread` with why the strategy bets on none. `why_it_holds` includes what
    forces a spread back, or that nothing does, and `trades_against` why the other side accepts
    the price. `skips` lists the skips the strategy may answer
    a decision with, or says there are none. `variants_tried` counts every variant, setting and
    universe tried to reach the strategy, or `no_count` says why the count is unknown.
    """

    bets_on: str = _key(_text)
    why_it_holds: str = _key(_text)
    loses_when: str = _key(_text)
    sign_then: str = _key(_sign)
    exits: str = _key(_text)
    trades_against: str = _key(_text)
    skips: str = _key(_text)
    break_reading: BreakReading = _key(BreakReading)
    longest_hold_sessions: int | None = _key(_count, optional=True)
    no_longest_hold: str | None = _key(_text, optional=True)
    reversion: Reversion | None = _key(Reversion, optional=True)
    no_spread: str | None = _key(_text, optional=True)
    variants_tried: int | None = _key(_count, optional=True)
    no_count: str | None = _key(_text, optional=True)


@dataclass(frozen=True)
class RefusedDecisions:
    """How a decision the quote or price check refused is counted, and the most the sample takes."""

    counted_as: str = _key(_text)
    most: int = _key(_whole)


@dataclass(frozen=True)
class PriceRead:
    """One price the strategy was fitted on or decides on.

    `kind` says what the price is, such as a last sale or a quote's midpoint, `coverage` which
    venues it holds, and `delay` how late it arrives.
    """

    price: str = _key(_text)
    used_for: str = _key(_text)
    kind: str = _key(_text)
    coverage: str = _key(_text)
    delay: str = _key(_text)


@dataclass(frozen=True)
class Prices:
    """Each price the strategy reads, and what a change in one does to the sample.

    `mix` names any two kinds the strategy reads as one series, or says there are none.
    `on_change` is what a change in a price's source or kind does, and `frozen_quote` how a
    quote that stopped moving is looked for.
    """

    read: tuple[PriceRead, ...] = _key([PriceRead])
    mix: str = _key(_text)
    on_change: str = _key(_text)
    frozen_quote: str = _key(_text)


@dataclass(frozen=True)
class GapTest:
    """How one gap to the close is tested, with the level and the power it is read at."""

    null: str = _key(_text)
    test: str = _key(_text)
    level: Decimal = _key(_chance)
    power: Decimal = _key(_chance)


@dataclass(frozen=True)
class GapsToClose:
    """The gap from each fill to the close, and from the decision's midpoint to the close.

    A Live proposal shows both beside the verdict, because the strategy sends
    market-on-close orders and paper prices their fills from quotes.
    """

    fill: GapTest = _key(GapTest)
    midpoint: GapTest = _key(GapTest)


@dataclass(frozen=True)
class AcceptedGap:
    """One known gap the owner accepted for this sample, and the comment that says so.

    A gap of `PAPER_GAPS` or `LIVE_GAPS` counts only under that list's own words.
    """

    gap: str = _key(_text)
    accepted: str = _key(_comment)


@dataclass(frozen=True)
class _Terms:
    """The keys of a registration's file but its format, which the reader reads first."""

    strategy: str = _key(_strategy)
    opens_on: date = _key(_session)
    decision_path: str = _key(_sha)
    size: SampleSize = _key(SampleSize)
    measures: tuple[Measure, ...] = _key([Measure])
    holding_terms: HoldingTerms = _key(HoldingTerms)
    passing: Passing = _key(Passing)
    batch: Batch = _key(Batch)
    expected_losses: ExpectedLosses = _key(ExpectedLosses)
    retiring: Retiring = _key(Retiring)
    stops: Stops = _key(Stops)
    replay: ReplayShare = _key(ReplayShare)
    specification: Specification = _key(Specification)
    refused_decisions: RefusedDecisions = _key(RefusedDecisions)
    prices: Prices = _key(Prices)
    gaps_to_close: GapsToClose = _key(GapsToClose)
    accepted_gaps: tuple[AcceptedGap, ...] = _key([AcceptedGap])


@dataclass(frozen=True)
class Registration(_Terms):
    """One registered sample, as its file states it, with the SHA-256 of the file's bytes."""

    name: str
    sha256: str


@dataclass(frozen=True)
class SampleEnd:
    """The declared end of one registration's sample, or that it never opened."""

    registration: str = _key(_sha)
    cause: str = _key(_cause)
    reason: str = _key(_text)
    declared_on: date = _key(_day)


def parse_registration(name: str, data: bytes) -> Registration:
    """Read one registration from the bytes of its file, or halt naming what it lacks."""
    where = f"registration {_named(name)}"
    terms = _table(where, "", _document(where, data), _Terms)
    fields = {f.name: getattr(terms, f.name) for f in dataclasses.fields(_Terms)}
    found = Registration(**fields, name=name, sha256=hashlib.sha256(data).hexdigest())
    if why := _contradiction(found):
        raise Halt(f"{where} {why}")
    return found


@dataclass(frozen=True)
class RegistrationFiles:
    """The registration files a release reads: a folder of the image's, and a bundle's beside it.

    `folder` is `None` where only the bundle's are read, and `added` maps each of the bundle's
    file names to its bytes. A name both hold reads as the folder's, and `core.read_bundle`
    refuses a bundle that repeats one.
    """

    folder: Path | None
    added: Mapping[str, bytes] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return "registrations" if self.folder is None else self.folder.name

    def files(self) -> list[str]:
        """The name of every file held, and none of the folder's where there is no folder."""
        there = self.folder is not None and self.folder.exists()
        held = [path.name for path in self.folder.iterdir()] if there else []  # type: ignore[union-attr]
        return sorted({*held, *self.added})

    def holds(self, name: str) -> bool:
        return name in self.added or self.in_folder(name)

    def in_folder(self, name: str) -> bool:
        """Whether the image's folder holds the file, whatever the bundle adds."""
        return self.folder is not None and (self.folder / name).exists()

    def read(self, name: str, where: str) -> bytes:
        """One file's bytes, or a halt that calls what it should hold `where`."""
        if name in self.added and not self.in_folder(name):
            return self.added[name]
        if self.folder is None:
            raise Halt(f"{where} has no file {self.name}/{name}")
        return _bytes(self.folder / name, where)


def _files(held: Path | RegistrationFiles) -> RegistrationFiles:
    return held if isinstance(held, RegistrationFiles) else RegistrationFiles(held)


def load_registration(folder: Path | RegistrationFiles, name: str) -> Registration:
    """Read the registration `name` from its file in `folder`."""
    _named(name)
    files, file = _files(folder), f"{name}{_FILE}"
    found = parse_registration(name, files.read(file, f"registration {name}"))
    if files.in_folder(file) and any(
        comment_repository(one.accepted) != REPOSITORY for one in found.accepted_gaps
    ):
        # The image's files are public, so none may name another repository. A bundle's may, and
        # `ithildin sample open` holds each to the two its owner's comments can stand in.
        raise Halt(f"registration {name} links a comment on another repository's issues")
    return found


def load_registrations(folder: Path | RegistrationFiles) -> tuple[Registration, ...]:
    """Every registration of `folder`, in order of name, all judged under one batch.

    Two that declare different controls halt, because a later one could loosen the control
    after an earlier sample's result was seen. One whose end says it never opened joined no
    batch. Nothing here checks that claim against the journal, which this module cannot read,
    so the owner's merge of the end file holds it, and `ithildin sample open` refuses while
    a registration ended that way has an opening in the journal.
    """
    found = tuple(load_registration(folder, name) for name in registration_names(folder))
    ends = {one.name: load_end(folder, one) for one in found}
    batch: dict[Batch, str] = {}
    for one in found:
        end = ends[one.name]
        if end is None or end.cause != NEVER_OPENED:
            batch.setdefault(one.batch, one.name)
    if len(batch) > 1:
        first, second, *_ = batch.values()
        raise Halt(f"registrations {first} and {second} declare different batches")
    return found


def parse_end(registration: Registration, data: bytes) -> SampleEnd:
    """Read the end declared for `registration` from the bytes of its end file."""
    where = f"the end of registration {registration.name}"
    end = _table(where, "", _document(where, data), SampleEnd)
    if end.registration != registration.sha256:
        raise Halt(
            f"{where} names the registration {end.registration}, and the file beside it is "
            f"{registration.sha256}"
        )
    return end


def load_end(folder: Path | RegistrationFiles, registration: Registration) -> SampleEnd | None:
    """The end declared beside `registration`, or None where no end file stands."""
    files, name = _files(folder), f"{registration.name}{_END}"
    if not files.holds(name):
        return None
    return parse_end(registration, files.read(name, f"the end of registration {registration.name}"))


def registration_names(folder: Path | RegistrationFiles) -> tuple[str, ...]:
    """Every registration `folder` holds, in order of name, and none where there is no folder.

    A file that is neither a registration nor the end of one beside it halts, because a
    registration with a mistyped name would otherwise go unread.
    """
    names, ends = set(), set()
    for file in _files(folder).files():
        held, suffix = (ends, _END) if file.endswith(_END) else (names, _FILE)
        name = file.removesuffix(suffix)
        if not file.endswith(suffix) or not is_registration_name(name):
            raise Halt(f"{folder.name}/{shown(file)} is no registration and no end of one")
        held.add(name)
    if orphans := sorted(ends - names):
        raise Halt(f"{folder.name} holds the end of {orphans[0]} and no registration of that name")
    return tuple(sorted(names))


def _named(name: str) -> str:
    if not is_registration_name(name):
        raise Halt(f"{shown(name)} is no registration's name")
    return name


def _bytes(path: Path, where: str) -> bytes:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        raise Halt(f"{where} has no file {path.parent.name}/{path.name}") from None
    except OSError as error:
        raise Halt(f"{where} cannot be read: {type(error).__name__}") from None


def _document(where: str, data: bytes) -> dict[str, object]:
    """The file's keys but its format, which is read first so a later form refuses by number."""
    try:
        document = tomllib.loads(data.decode("utf-8"), parse_float=Decimal)
    except (ValueError, ArithmeticError, RecursionError) as error:
        # `tomllib` lets through what a number too large or too many brackets raise.
        raise Halt(f"{where} is not TOML: {type(error).__name__}: {shown(str(error))}") from None
    if "format" not in document:
        raise Halt(f"{where} holds no format")
    written = document.pop("format")
    if type(written) is not int or written != REGISTRATION_FORMAT:
        raise Halt(
            f"{where} has format {shown(written)}, and this release reads {REGISTRATION_FORMAT}"
        )
    return document


def _table(where: str, at: str, value: object, kind: type) -> Any:
    """`value` as `kind`, with each key known and every one but the optional ones given."""
    if not isinstance(value, dict):
        raise Halt(f"{where}'s {at.rstrip('.')} is {shown(value)}, not a table")
    fields = dataclasses.fields(kind)
    for one in fields:
        if one.name not in value and not one.metadata.get("optional"):
            raise Halt(f"{where} holds no {at}{one.name}")
    if unknown := sorted(set(value) - {one.name for one in fields}):
        raise Halt(f"{where} holds {at}{shown(unknown[0])}, which this release does not read")
    return kind(
        **{
            one.name: _value(where, f"{at}{one.name}", value[one.name], one.metadata["form"])
            for one in fields
            if one.name in value
        }
    )


def _value(where: str, at: str, value: object, form: Any) -> object:
    if isinstance(form, type):
        return _table(where, f"{at}.", value, form)
    if isinstance(form, list):
        if not isinstance(value, list):
            raise Halt(f"{where}'s {at} is {shown(value)}, not a list of tables")
        return tuple(_table(where, f"{at}[{n}].", v, form[0]) for n, v in enumerate(value, 1))
    found = form(value)
    if found is None:
        raise Halt(f"{where}'s {at} is {shown(value)}, not {_SAYS[form]}")
    return found


def _contradiction(found: Registration) -> str | None:
    """What the file states twice in ways that cannot both hold, or None."""
    size, spec = found.size, found.specification
    if size.least_trades > size.most_trades:
        return "has a size.least_trades above its size.most_trades"
    if size.least_sessions > size.longest_sessions:
        return "has a size.least_sessions above its size.longest_sessions"
    low, high = (
        (size.least_trades, size.most_trades)
        if size.counted_in == "trades"
        else (size.least_sessions, size.longest_sessions)
    )
    if not low <= size.registered <= high:
        return f"has a size.registered outside its own bounds in {size.counted_in}"
    names = [m.name for m in found.measures]
    if not names:
        return "holds no measures"
    if len(set(names)) != len(names):
        return "names one of its measures twice"
    if found.passing.measure not in names:
        return "has a passing.measure that is none of its measures"
    if found.passing.level > found.batch.rate:
        return "has a passing.level above its batch.rate"
    if found.stops.longest_pause_sessions >= size.longest_sessions:
        return "has a stops.longest_pause_sessions that is not below its size.longest_sessions"
    terms = [t.term for t in (*found.holding_terms.counted, *found.holding_terms.left_out)]
    if not terms:
        return "holds no holding_terms, counted or left out"
    if len(set(terms)) != len(terms):
        return "names one of its holding_terms twice"
    if unnamed := [term for term in _HOLDING_TERMS if term not in terms]:
        return f"names no holding term {shown(unnamed[0])}, counted or left out"
    for at, given, stated, instead in (
        *(
            (f"the holding term {shown(t.term)}'s ", t, "source", "no_source")
            for t in found.holding_terms.left_out
        ),
        ("specification.", spec, "longest_hold_sessions", "no_longest_hold"),
        ("specification.", spec, "reversion", "no_spread"),
        ("specification.", spec, "variants_tried", "no_count"),
        *(
            [
                ("specification.reversion.", spec.reversion, *pair)
                for pair in (
                    ("half_life_sessions", "no_half_life"),
                    ("tests_run", "no_tests_count"),
                )
            ]
            if spec.reversion
            else []
        ),
    ):
        held = [getattr(given, key) is not None for key in (stated, instead)]
        if not any(held):
            return f"holds no {at}{stated}, and no {instead} that says why"
        if all(held):
            return f"holds both {at}{stated} and {instead}"
    if not found.prices.read:
        return "holds no prices.read"
    if spec.break_reading.low >= spec.break_reading.high:
        return "has a specification.break_reading.low that is not below its high"
    return None
