"""A strategy bundle: every file a release needs to run strategies its image does not hold.

docs/design.md's `### Strategies, schedules and decisions` says why a strategy can come from
outside the image. A bundle is one JSON file, named by the SHA-256 of its bytes. It holds
three things.

1. `format`, a number a release must know. Any other refuses it.
2. `table`, which says what each account runs. `accounts` maps an account to its strategy and
   that strategy's decision times, each `HH:MM` on the exchange's clock or `close-N` in
   minutes. `models` maps each model's name, as a strategy's `[alpha]` section writes it, to
   the file and the class it means.
3. `files`, which maps each file's path to its text.

    {
      "format": 1,
      "table": {
        "accounts": {"shadow1": {"s00": ["10:00", "close-20"]}},
        "models": {"nudge": {"file": "models/nudge.py", "class": "Nudge"}}
      },
      "files": {"strategies/s00.toml": "...", "models/nudge.py": "..."}
    }

**A path sits in one of four places**, and any other path refuses the bundle.

1. `strategies/<id>.toml` holds one strategy's settings, where the id is one of
   `core.BUNDLE_STRATEGIES`.
2. `models/<name>.py` holds a model's code.
3. `registrations/<name>.toml` holds a registration, and `<name>.end.toml` its end.
4. `reference/<file>` holds rows that add to one of the image's files `REFERENCE` names. Quote
   kinds have one source, which the image holds, so no bundle carries them. A held-out window
   is refused too, because no worker reads that list, so one here would hold nothing back.

**`read_bundle` refuses a bundle whole**, as a `Halt` of one line that names the file and the
rule and quotes none of the bundle's text, because the line goes to logs, and one of `data`'s
to a stored halt. It does name a file by its path once the path is in one of the four places,
so a model's file and a registration take names that say nothing of the strategy.
A loader's own refusal can quote the text, so `refused_by` keeps only the line number and
the name of what judged it. Running that loader on the file alone gives its whole words.

**What it judges.** It judges the hash, the paths, the table, the settings, the
registrations, the stress records and each model's syntax tree. The CSV files under
`reference/` are `data`'s, whose loaders judge them as its handler is built, since the
supervisor and the `ithildin` tool may not import `data`.

**It compiles no model.** `alpha/bundled.py` alone does, in the process that forecasts.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import time
from pathlib import Path
from types import MappingProxyType

import rfc8785

from .accounts import BUNDLE_STRATEGIES
from .decision_path import image_models
from .halt import Halt
from .model_code import why_refused
from .names import is_name, is_registration_name, is_sha256
from .plan import decision_on
from .registration import (
    REGISTRATIONS,
    RegistrationFiles,
    load_end,
    load_registration,
    load_registrations,
    registration_names,
)
from .sessions import BeforeClose, ExchangeTime, ScheduleTime, load_sessions
from .strategy import ModelCode, StrategyConfig, parse_strategy
from .stress import StressRecord, parse_records

__all__ = [
    "BUNDLE_FORMAT",
    "IMAGE_STRATEGIES",
    "MOST_BUNDLE_BYTES",
    "MOST_FILE_BYTES",
    "REFERENCE",
    "Bundle",
    "build_bundle",
    "in_a_checkout",
    "pinned_strategies",
    "read_bundle",
    "refused_by",
]

BUNDLE_FORMAT = 1
# The largest file and the largest bundle a release reads. The image's largest strategy or
# reference file is under 12 KB, so each leaves room for ten times that and more.
MOST_FILE_BYTES = 256 * 1024
MOST_BUNDLE_BYTES = 2 * 1024 * 1024

# The word an environment's strategies' pin holds for the image's own.
IMAGE_STRATEGIES = "image"

STRESS = "reference/stress_moves.toml"
# Each reference file a bundle may add rows to. `core` judges the stress records, and `data`
# the rest.
REFERENCE = (
    "reference/price_kinds.csv",
    "reference/security_master.csv",
    "reference/split_answers.csv",
    "reference/splits.csv",
    STRESS,
)
# The file of a bundle's folder that holds its table, which `build_bundle` reads.
_TABLE = "table.toml"
_MODEL = re.compile(r"models/([a-z][a-z0-9_]{0,63})\.py")
_CLOCK = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")
_CLOSE = re.compile(r"close-(0|[1-9][0-9]{0,2})")
# Where a loader's refusal says the fault sits, which is the one part of its words kept.
_PLACE = re.compile(r"\b(?:line|row|record) [0-9]+\b")


@dataclass(frozen=True)
class Bundle:
    """One bundle as read, every check `read_bundle` makes passed.

    - `sha256` is the hash of its bytes, which names it.
    - `accounts` maps each account it lists to its strategies and their decision times.
    - `strategies` holds the settings of every strategy it carries, each with its model's code.
    - `registrations` maps the file name of each registration and end to its bytes.
    - `records` are the stress records it adds.
    - `reference` maps each CSV file it adds rows to, by its path, to its text.

    Its text is private, so its `repr` shows the hash and what each account runs alone.
    """

    sha256: str
    accounts: Mapping[str, Mapping[str, tuple[ScheduleTime, ...]]]
    strategies: tuple[StrategyConfig, ...] = field(repr=False)
    registrations: Mapping[str, bytes] = field(repr=False)
    records: tuple[StressRecord, ...] = field(repr=False)
    reference: Mapping[str, str] = field(repr=False)

    def schedules(self, account: str) -> Mapping[str, tuple[ScheduleTime, ...]]:
        """What `account` runs and when, halting where the table lists no such account."""
        found = self.accounts.get(account)
        if found is None:
            raise Halt(f"the bundle {self.sha256} lists nothing for account {account}")
        return found


def refused_by(what: str, halt: Exception, judge: str) -> Halt:
    """A loader's refusal of a bundle's file, with none of the file's text in it."""
    place = _PLACE.search(str(halt)) if isinstance(halt, Halt) else None
    at = f" at {place.group()}" if place else ""
    return Halt(f"the bundle's {what} is refused{at} by {judge}, whose own words may quote it")


def pinned_strategies(data: bytes) -> str | None:
    """What the bytes of a strategies' pin name: `image`, a bundle's hash, or `None` for neither.

    host/ithildin_provision.py reads the pin by the same rule, since it may import nothing here.
    """
    try:
        name = json.loads(data)["strategies"]
    except (ValueError, KeyError, TypeError, RecursionError):
        return None
    return name if name == IMAGE_STRATEGIES or is_sha256(name) else None


def in_a_checkout(folder: Path) -> bool:
    """Whether `folder`, already resolved, is inside a checkout of this public repository.

    A bundle's files there are one commit away from public, so each command that builds one
    refuses such a folder.
    """
    return any((one / "src" / "ithildinruntime").is_dir() for one in (folder, *folder.parents))


def build_bundle(folder: Path) -> bytes:
    """The bundle of the files in `folder`, the same bytes for the same files each time.

    `folder` holds `table.toml`, whose two tables are the bundle's `accounts` and `models`,
    and each file at its own path. A name that starts with a dot, or a folder of Python's
    cache, is left out, since a desktop writes both beside a person's own files. A link to
    another folder is refused. `read_bundle` judges what this gives.
    """
    # Looked for first, so a wrong folder is refused before any file in it is opened. The
    # folder's own name stays out of the refusal, because it can name a private place.
    if not (folder / _TABLE).is_file():
        raise Halt(f"the folder holds no {_TABLE}, which says what each account runs")
    files: dict[str, str] = {}
    for path in sorted(folder.rglob("*")):
        parts = path.relative_to(folder).parts
        if any(p.startswith(".") or p == "__pycache__" for p in parts):
            continue
        if path.is_dir():
            # `rglob` never enters one, so its files would be left out with nothing said.
            if path.is_symlink():
                raise Halt("the folder holds a link to another folder, which no bundle follows")
            continue
        name = "/".join(parts)
        try:
            files[name] = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as error:
            raise Halt(f"{name} cannot be read as UTF-8 text: {type(error).__name__}") from None
    try:
        table = tomllib.loads(files.pop(_TABLE))
    except (ValueError, RecursionError) as error:
        raise Halt(f"{_TABLE} is not TOML: {type(error).__name__}") from None
    try:
        return rfc8785.dumps({"format": BUNDLE_FORMAT, "table": table, "files": files})
    except (rfc8785.CanonicalizationError, RecursionError) as error:
        raise Halt(f"{_TABLE} holds a value no bundle writes: {type(error).__name__}") from None


def read_bundle(data: bytes, sha256: str) -> Bundle:
    """The bundle in `data`, whose SHA-256 must be `sha256`, or a halt that refuses it whole."""
    if not is_sha256(sha256):
        raise Halt("the bundle is named by no SHA-256")
    if len(data) > MOST_BUNDLE_BYTES:
        raise Halt(f"the bundle holds more than {MOST_BUNDLE_BYTES} bytes")
    if hashlib.sha256(data).hexdigest() != sha256:
        raise Halt(f"the bundle's bytes are not the ones {sha256} names")
    table, files = _document(data)
    held = {path: _file(n, path, text) for n, (path, text) in enumerate(files.items(), 1)}
    models = {m.group(1): held[p] for p in held if (m := _MODEL.fullmatch(p))}
    for name, text in models.items():
        if (why := why_refused(text, models)) is not None:
            raise Halt(f"the bundle's models/{name}.py {why}")
    accounts, named = _table(table, models)
    strategies = tuple(
        _strategy(path, text, named)
        for path, text in sorted(held.items())
        if path.startswith("strategies/")
    )
    carried = {strategy.name for strategy in strategies}
    for runs in accounts.values():
        if lost := sorted(set(runs) - carried):
            raise Halt(f"the bundle's table runs {lost[0]}, and it holds no settings of that id")
    registrations = {
        path.removeprefix("registrations/"): text.encode("utf-8")
        for path, text in held.items()
        if path.startswith("registrations/")
    }
    _judge_registrations(registrations)
    return Bundle(
        sha256=sha256,
        accounts=accounts,
        strategies=strategies,
        registrations=MappingProxyType(registrations),
        records=_records(held.get(STRESS)),
        reference=MappingProxyType(
            {path: held[path] for path in REFERENCE if path in held and path != STRESS}
        ),
    )


def _document(data: bytes) -> tuple[Mapping[str, object], Mapping[str, object]]:
    """The bundle's table and its files, once the format is one this release knows."""

    def once(pairs: list[tuple[str, object]]) -> dict[str, object]:
        found = dict(pairs)
        if len(found) != len(pairs):
            raise Halt("the bundle names one key twice, such as a path")
        return found

    try:
        document = json.loads(data.decode("utf-8"), object_pairs_hook=once)
    except (ValueError, RecursionError) as error:
        raise Halt(f"the bundle is not JSON: {type(error).__name__}") from None
    if not isinstance(document, dict):
        raise Halt("the bundle is no JSON object")
    # Read first, so a later form refuses by its number rather than by a key it added.
    written = document.get("format")
    if type(written) is not int or written != BUNDLE_FORMAT:
        raise Halt(f"the bundle is of no format this release reads, which is {BUNDLE_FORMAT}")
    if set(document) != {"format", "table", "files"}:
        raise Halt("the bundle holds other keys than format, table and files")
    table, files = document["table"], document["files"]
    if not isinstance(table, dict) or not isinstance(files, dict):
        raise Halt("the bundle's table or its files is no JSON object")
    return table, files


def _file(n: int, path: str, text: object) -> str:
    """One file's text, once its path is in a place a bundle holds and its size is allowed."""
    if not _placed(path):
        # The path is the bundle's own text, so the file is named by its place in the list.
        raise Halt(f"the bundle's file {n} has a path in none of the places a bundle holds")
    if not isinstance(text, str):
        raise Halt(f"the bundle's {path} holds no text")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        raise Halt(f"the bundle's {path} holds text no UTF-8 file can") from None
    if size > MOST_FILE_BYTES:
        raise Halt(f"the bundle's {path} holds more than {MOST_FILE_BYTES} bytes")
    return text


def _placed(path: str) -> bool:
    if path in REFERENCE or _MODEL.fullmatch(path):
        return True
    place, _, name = path.partition("/")
    if place == "strategies":
        return name in {f"{one}.toml" for one in BUNDLE_STRATEGIES}
    if place == "registrations" and name.endswith(".toml"):
        return is_registration_name(name.removesuffix(".toml").removesuffix(".end"))
    return False


def _table(
    table: Mapping[str, object], models: Mapping[str, str]
) -> tuple[Mapping[str, Mapping[str, tuple[ScheduleTime, ...]]], Mapping[str, ModelCode]]:
    """What each account runs, and the code each model's name means."""
    if set(table) != {"accounts", "models"}:
        raise Halt("the bundle's table holds other keys than accounts and models")
    listed, written = table["accounts"], table["models"]
    if not isinstance(listed, dict) or not listed or not isinstance(written, dict) or not written:
        raise Halt("the bundle's table lists no accounts or no models")
    accounts = {}
    for n, (account, runs) in enumerate(listed.items(), 1):
        if not is_name(account):
            raise Halt(f"the bundle's table names account {n} with no name a key takes")
        # The risk stage halts an account on two strategies until #11, so no table gives it two.
        if not isinstance(runs, dict) or len(runs) != 1:
            raise Halt(f"the bundle's table gives account {n} no one strategy")
        ((strategy, times),) = runs.items()
        if strategy not in BUNDLE_STRATEGIES:
            raise Halt(f"the bundle's table gives account {n} a strategy no listed id names")
        accounts[account] = MappingProxyType({strategy: _times(n, times)})
    named = {}
    ours = image_models()
    for n, (model, means) in enumerate(written.items(), 1):
        if model in ours:
            raise Halt(f"the bundle's table gives model {n} the name of one of the image's")
        named[model] = _model(n, means, models)
    return MappingProxyType(accounts), named


def _times(n: int, times: object) -> tuple[ScheduleTime, ...]:
    if not isinstance(times, list) or not times:
        raise Halt(f"the bundle's table gives account {n}'s strategy no decision times")
    found: list[ScheduleTime] = []
    for one in times:
        written = one if isinstance(one, str) else ""
        if clock := _CLOCK.fullmatch(written):
            when: ScheduleTime = ExchangeTime(time(int(clock[1]), int(clock[2])))
        elif close := _CLOSE.fullmatch(written):
            when = BeforeClose(int(close[1]))
        else:
            raise Halt(
                f"the bundle's table gives account {n}'s strategy a time that is neither HH:MM "
                "nor close-N"
            )
        if when in found:
            raise Halt(f"the bundle's table gives account {n}'s strategy one time twice")
        if not _in_every_session(when):
            raise Halt(f"the bundle's table gives account {n}'s strategy a time outside a session")
        found.append(when)
    return tuple(found)


def _in_every_session(when: ScheduleTime) -> bool:
    """Whether the plan of no session halts on `when`, a full day's or a half day's.

    A plan is built each morning, so without this a time before a half day's open would pass
    here and halt the supervisor months later.
    """
    table = load_sessions()
    # One session of each opening and closing time on the exchange's clock stands for the rest.
    shapes = {
        ((s.open + s.utc_offset).time(), (s.close + s.utc_offset).time()): s
        for s in table.sessions.values()
    }
    try:
        for session in shapes.values():
            decision_on(session, when, table, "", regular_close=table.regular_close())
    except Halt:
        return False
    return True


def _model(n: int, means: object, models: Mapping[str, str]) -> ModelCode:
    """The code one model's name means: every model file, and which file and class it is."""
    if not isinstance(means, dict) or set(means) != {"file", "class"}:
        raise Halt(f"the bundle's table gives model {n} other keys than file and class")
    path, name = means["file"], means["class"]
    match = _MODEL.fullmatch(path) if isinstance(path, str) else None
    if match is None or match[1] not in models:
        raise Halt(f"the bundle's table gives model {n} a file the bundle does not hold")
    classes = {
        node.name for node in ast.parse(models[match[1]]).body if isinstance(node, ast.ClassDef)
    }
    if not isinstance(name, str) or name not in classes:
        raise Halt(f"the bundle's {path} holds no class of the name the table gives model {n}")
    files = MappingProxyType({f"models/{one}.py": models[one] for one in sorted(models)})
    return ModelCode(file=path, name=name, files=files)


def _strategy(path: str, text: str, named: Mapping[str, ModelCode]) -> StrategyConfig:
    name = path.removeprefix("strategies/").removesuffix(".toml")
    try:
        found = parse_strategy(name, text.encode("utf-8"), source=path)
        model = found.section("alpha").get("model")
    except (Halt, ValueError, ArithmeticError, RecursionError) as error:
        raise refused_by(path, error, "core.parse_strategy") from None
    if not isinstance(model, str) or model not in named:
        raise Halt(f"the bundle's {path} names no model the bundle's table holds")
    return replace(found, code=named[model])


def _judge_registrations(files: Mapping[str, bytes]) -> None:
    """Judge a bundle's registrations and ends as the image's own are, under one batch."""
    ours = set(registration_names(REGISTRATIONS))
    try:
        alone = registration_names(RegistrationFiles(None, files))
    except Halt:
        raise Halt("the bundle holds the end of a registration it does not hold") from None
    if both := sorted(ours & set(alone)):
        raise Halt(f"the bundle's registrations/{both[0]}.toml has the name of one of the image's")
    for name in alone:
        path, held = f"registrations/{name}.toml", RegistrationFiles(None, files)
        try:
            found = load_registration(held, name)
        except (Halt, ValueError, ArithmeticError, RecursionError) as error:
            raise refused_by(path, error, "core.load_registration") from None
        try:
            load_end(held, found)
        except (Halt, ValueError, ArithmeticError, RecursionError) as error:
            raise refused_by(f"registrations/{name}.end.toml", error, "core.load_end") from None
        if found.strategy not in BUNDLE_STRATEGIES:
            raise Halt(f"the bundle's {path} registers a strategy no listed id names")
    try:
        load_registrations(RegistrationFiles(REGISTRATIONS, files))
    except Halt:
        raise Halt(
            "the bundle's registrations declare another batch than the image's or one another"
        ) from None


def _records(text: str | None) -> tuple[StressRecord, ...]:
    if text is None:
        return ()
    try:
        found = parse_records(STRESS, text.encode("utf-8"))
    except Halt as halt:
        raise refused_by(STRESS, halt, "core.parse_records") from None
    # Each of the image's strategies has a name no listed id takes, so this keeps a record
    # off the image's own strategies too.
    if any(record.strategy not in BUNDLE_STRATEGIES for record in found):
        raise Halt(f"the bundle's {STRESS} holds a record of a strategy no listed id names")
    return found


def strategies_named(bundle: Bundle, names: Iterable[str]) -> tuple[StrategyConfig, ...]:
    """The settings of each strategy `names` holds, sorted, halting on one the bundle lacks."""
    held = {strategy.name: strategy for strategy in bundle.strategies}
    wanted = sorted(set(names))
    if not wanted:
        raise Halt(f"no strategy is named to take from the bundle {bundle.sha256}")
    if lost := [name for name in wanted if name not in held]:
        raise Halt(f"the bundle {bundle.sha256} holds no strategy {lost[0]}")
    return tuple(held[name] for name in wanted)
