"""Each strategy's tracked configuration: one TOML file, its reader and its hash.

docs/design.md's `### Strategies, schedules and decisions` says what a
strategy brings. Its instruments and every tracked setting its decisions
depend on, its schedule aside, are written in one file, `<strategy>.toml`, in the `strategies`
folder beside this package's modules, so the release carries it and it is
the same in backtest, shadow, paper and live. The file holds a top-level
`instruments` list and one table per section, such as `[alpha]` or `[cost]`,
whose form each module's issue owns. It holds no secret and no hard cap. A limit
in its `[risk]` section only tightens the hard caps, which sit in no tracked file.

The hash is the SHA-256 of the file's bytes, so a change anywhere in the
file, a comment included, names a new version, and a file left alone keeps
its hash across releases. Every header a strategy's stage writes records it.

Every refusal is a `Halt` naming the strategy and the file, because a
missing or malformed setting stops trading rather than reading as an empty
or zero one (hard limit 3). The reader refuses these.

1. An empty list of names, a name the key builder refuses, a name given
   twice, a named strategy with no file, and a file that cannot be read,
   is not UTF-8 or is not TOML.
2. A missing or empty `instruments`, one that is not a list of strings, a
   repeated or empty instrument, and an instrument no storage key can name.
3. A top-level value other than `instruments` that is not a table.
4. A number that is infinite, not a number, or past the codec's bounds,
   because an infinite maximum age would switch a staleness rule off.
5. A local time, a local datetime and a datetime whose offset is not UTC's,
   because every time the platform holds is UTC, and a time that follows the
   close is written as minutes before it. A plain date is allowed.
6. An empty table inside an array, which would read as nothing.
7. A `reads_holdings` in the `[alpha]` section that is neither true nor false.

`reads_holdings` says whether the model reads the strategy's own holdings, as
docs/architecture/05-building-blocks.md's `#### A model may read its own
strategy's holdings` says. The setting is the platform's and no model's, so it
becomes `StrategyConfig.reads_holdings` and is left out of the section.

An empty table at any depth reads as absent, so a blank `[cost]` or a
`[cost]` holding only a blank `[cost.GLD]` never reads as terms present, and
`StrategyConfig.section` halts on a section that is missing or reads as
absent. An empty array reads as given, so a module that needs an entry checks
for one. A datetime keeps at most six digits of a second, as Python's
`tomllib` reads it.
"""

from __future__ import annotations

import hashlib
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType

from .codec import CodecError, from_received
from .halt import Halt
from .names import SUITE, is_name
from .records import InstrumentId

__all__ = [
    "NO_BYTES",
    "ModelCode",
    "STRATEGIES",
    "StrategyConfig",
    "file_hashes",
    "load_strategies",
    "parse_strategy",
]

# The tracked strategy files, which ship inside the package. The import rule
# refuses `importlib.resources`, so they are read through a path, as
# `sessions.py` reads its table.
STRATEGIES = Path(__file__).parents[1] / "strategies"
# The SHA-256 of no bytes, which `file_hashes` names for a file it cannot read.
NO_BYTES = hashlib.sha256(b"").hexdigest()
# The section and the key a strategy asks for its own holdings with.
_ALPHA, _READS_HOLDINGS = "alpha", "reads_holdings"


@dataclass(frozen=True)
class ModelCode:
    """The code of the model a bundle's strategy names, as text.

    `file` is the path of the file in the bundle that holds the class, and `name` the class.
    `files` maps the path of every model file of the bundle to its text, since one may import
    another. Every process holds the text, and `alpha/bundled.py` alone compiles it.
    """

    file: str
    name: str
    files: Mapping[str, str] = field(repr=False)


@dataclass(frozen=True)
class StrategyConfig:
    """One strategy's tracked configuration, as its file holds it.

    `config_hash` is the SHA-256 of the file's bytes, in lower case hex.
    `sections` maps each section's name to its settings, read-only, with
    every empty table left out at every depth. A TOML table reads as a
    read-only mapping, an array as a tuple, a float as a `Decimal`, an integer
    as an `int`, and a datetime in UTC. `code` is the model's code where the
    strategy came from a bundle, and `None` where the image holds both.
    `reads_holdings` says whether the strategy's model reads its own holdings, and is
    the one answer the stage table, recover, the alpha stage and the decision path go by.
    """

    name: str
    config_hash: str
    instruments: tuple[InstrumentId, ...]
    sections: Mapping[str, Mapping[str, object]]
    source: str
    code: ModelCode | None = None
    reads_holdings: bool = False

    def section(self, name: str) -> Mapping[str, object]:
        """One section's settings, halting when the file holds none or an empty one."""
        found = self.sections.get(name)
        if found is None:
            raise Halt(
                f"strategy {self.name}'s configuration {self.source} has no [{name}] section, "
                "or an empty one"
            )
        return found


def parse_strategy(name: str, data: bytes, *, source: str | None = None) -> StrategyConfig:
    """Read one strategy's configuration from the bytes of its file.

    It takes bytes rather than a path, so a research sweep can hand bytes of
    its own and their hash names them. Such a caller stores those bytes where
    its run's record can find them by that hash, since no release carries
    them. `source` names the file in a halt, and defaults to `<name>.toml`.
    """
    where = source or f"{name}.toml"
    if not is_name(name):
        raise Halt(f"strategy name {name!r} in {where} cannot be part of a key")
    if name == SUITE:
        # A contract-suite run's orders carry the word in place of a strategy's name, and every
        # reader keeps them out of each strategy's book by it.
        raise Halt(
            f"strategy name {name!r} in {where} is the contract suite's, which no strategy takes"
        )

    def refuse(what: str) -> Halt:
        return Halt(f"strategy {name}'s configuration {where} {what}")

    try:
        text = data.decode("utf-8")
        document = tomllib.loads(text, parse_float=Decimal)
    except UnicodeDecodeError as error:
        raise refuse(f"is not UTF-8: {error}") from None
    except tomllib.TOMLDecodeError as error:
        raise refuse(f"is not TOML: {error}") from None
    instruments = _instruments(document.get("instruments"), refuse)
    reads_holdings = _reads_holdings(document, refuse)
    sections: dict[str, Mapping[str, object]] = {}
    for key, value in document.items():
        if key == "instruments":
            continue
        if not isinstance(value, dict):
            raise refuse(f"holds {key} as a {type(value).__name__}, not a section")
        settings = _frozen(value, key, refuse)
        if settings is not None:
            sections[key] = settings
    return StrategyConfig(
        name=name,
        config_hash=hashlib.sha256(data).hexdigest(),
        instruments=instruments,
        sections=MappingProxyType(sections),
        source=where,
        reads_holdings=reads_holdings,
    )


def load_strategies(folder: Path, names: Iterable[str]) -> tuple[StrategyConfig, ...]:
    """Read the file of each named strategy in `folder`, sorted by name.

    A deployment names the strategies it runs, so a file in the folder is a
    strategy of no deployment until one names it.
    """
    if isinstance(names, str):
        raise TypeError("load_strategies takes a list of strategy names, not one name")
    names = list(names)
    if not names:
        raise Halt(f"no strategy is named to load from {folder}")
    for name in names:
        if not is_name(name):
            raise Halt(f"strategy name {name!r} cannot be part of a key")
    if repeated := sorted({n for n in names if names.count(n) > 1}):
        raise Halt(f"strategy {', '.join(repeated)} is named more than once")
    loaded = []
    for name in sorted(names):
        path = folder / f"{name}.toml"
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            raise Halt(f"strategy {name} has no configuration file at {path}") from None
        except OSError as error:
            raise Halt(f"strategy {name}'s configuration {path} cannot be read: {error}") from None
        loaded.append(parse_strategy(name, data, source=f"{folder.name}/{path.name}"))
    return tuple(loaded)


def file_hashes(folder: Path, names: Iterable[str]) -> dict[str, str]:
    """The SHA-256 of each named strategy's file in `folder`, whether or not it loads.

    It is what a header names where `load_strategies` refuses the deployment's
    files, as execution's kill switch does when no stage table builds. A file
    that loads gets its `config_hash`, since both hash the same bytes. A file
    that is missing or cannot be read gets `NO_BYTES`, the hash of no bytes,
    so every strategy the deployment names still has a valid hash. A name the
    key builder refuses is left out, since no header can name it.
    """
    found: dict[str, str] = {}
    for name in names:
        if not is_name(name):
            continue
        try:
            data = (folder / f"{name}.toml").read_bytes()
        except OSError:
            data = b""
        found[name] = hashlib.sha256(data).hexdigest()
    return found


def _reads_holdings(document: dict[str, object], refuse) -> bool:
    """Whether the strategy asks for its own holdings, taken out of the document as it is read."""
    alpha = document.get(_ALPHA)
    if not isinstance(alpha, dict):
        return False
    # Read before an empty table is dropped, so one written here is refused rather than absent.
    value = alpha.pop(_READS_HOLDINGS, False)
    if not isinstance(value, bool):
        raise refuse(f"holds {_ALPHA}.{_READS_HOLDINGS} = {value!r}, which is not true or false")
    return value


def _instruments(value: object, refuse) -> tuple[InstrumentId, ...]:
    if value is None:
        raise refuse("has no instruments")
    if not isinstance(value, list) or not value:
        raise refuse("holds no list of instruments")
    found: list[InstrumentId] = []
    for item in value:
        if not isinstance(item, str) or not item:
            raise refuse(f"lists the instrument {item!r}, which is not an instrument id")
        # Monitoring keys a flag's page by its instrument, so an id no key takes
        # would leave that page unsent.
        if not is_name(item):
            raise refuse(f"lists the instrument {item!r}, which no storage key can name")
        if item in found:
            raise refuse(f"lists the instrument {item} more than once")
        found.append(InstrumentId(item))
    return tuple(found)


def _frozen(value: object, where: str, refuse) -> object:
    """A section's value, read-only, after the checks on numbers and times.

    An empty table, at any depth, reads as absent and returns `None`, so a
    blank `[cost.GLD]` never reads as terms present for GLD, and a section
    holding only blank tables reads as missing.
    """
    if isinstance(value, dict):
        kept = {}
        for k, v in value.items():
            frozen = _frozen(v, f"{where}.{k}", refuse)
            if frozen is not None:
                kept[k] = frozen
        return MappingProxyType(kept) if kept else None
    if isinstance(value, list):
        items = tuple(_frozen(v, f"{where}[{n}]", refuse) for n, v in enumerate(value))
        if any(item is None for item in items):
            raise refuse(f"holds an empty table in {where}, which reads as nothing")
        return items
    if isinstance(value, bool | str):
        return value
    if isinstance(value, int | Decimal):
        try:
            from_received(value)
        except CodecError as error:
            raise refuse(f"holds {where} = {value}, which the codec refuses: {error}") from None
        return value
    if isinstance(value, datetime):
        offset = value.utcoffset()
        if offset is None:
            raise refuse(f"holds {where} = {value.isoformat()}, a local datetime with no offset")
        if offset != timedelta(0):
            raise refuse(f"holds {where} = {value.isoformat()}, whose offset is not UTC's")
        # CPython's tomllib already gives `Z` and a zero offset `datetime.UTC`.
        # This keeps every time the reader returns in that one zone if another
        # parser does not.
        return value.replace(tzinfo=UTC)
    if isinstance(value, time):
        raise refuse(
            f"holds {where} = {value.isoformat()}, a local time. Write a time that follows "
            "the close as minutes before it"
        )
    if isinstance(value, date):
        return value
    raise refuse(f"holds {where} as a {type(value).__name__}")
