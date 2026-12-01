"""The listing of saved split answers, data/split_answers.csv, and its reader.

Every answer fetched for the record of splits is saved once on the owner's
machine, under `~/.config/ithildin-runtime/splits/<date>/<name>`, and copied
under the same key to marketlake's backup bucket. `runtime.save_answer` does
both and then adds an entry here, so an entry says the copy exists and its
SHA-256 matched. The ten entries of 2026-11-27 were saved and copied by hand
before the command existed, as the listing's header says. The answers
themselves never enter this public repository.
docs/what-a-person-runs.md's `### Write a row of the record of splits` says how
a person runs it.

**The file.** One entry per saved file, keyed by its date and name. Its
address names where it was fetched from, or the call a connector made, and is
kept as written, commas included, so the file is written with `csv.writer` and
read with `csv.reader`. `fetched_from` and `fetched_to` are the earliest and
latest UTC instant of the fetch, to the second or to the minute as it was
recorded, and equal for one fetch timed to the second. Entries are only ever
added, and tests/test_data_files.py pins every one.

**What it never holds.** The listing is public, so `refuse_public` refuses an
address carrying a key, a token, a password or a path on the machine, in the
common forms its patterns name and no others, so the person reads the address
before saving it. The save
command asks it before it writes, and tests/test_data_files.py asks it of every
tracked entry. The loader does not, so a later change to its patterns never
halts a decision on an entry already listed.

**Why it halts.** `data.splits.load_splits` checks each answer a row cites as
`sha256 <64 lowercase hex digits>` against this file, and refuses a row citing
one it does not list. So a fault here halts every decision, as a fault in
data/splits.csv does: a file that is missing, unreadable or empty, a wrong
header, and an entry that fails a check, named by its line. data/splits.py
names the other forms of a citation it halts on and those it does not catch.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import unquote

from ithildinruntime.core import Halt

__all__ = [
    "ANSWERS",
    "ANSWERS_HEADER",
    "ENTRY_SUFFIX",
    "Answer",
    "AnswerListing",
    "answer_lines",
    "load_answers",
    "parse_answers",
    "refuse_answer",
    "refuse_public",
    "secret_in",
]

ANSWERS = Path(__file__).with_name("split_answers.csv")
ANSWERS_HEADER = ("date", "name", "address", "fetched_from", "fetched_to", "sha256")
_FILE = "data/split_answers.csv"
# A name is one part of a key in the folder and in S3, so it holds no slash and
# starts with no dot, which the folder store keeps for its own files.
_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")
# The command writes an entry's copy beside the answer's, under the answer's key and this.
ENTRY_SUFFIX = ".entry.csv"
_INSTANT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(:[0-9]{2})?Z")
_SHA256 = re.compile(r"[0-9a-f]{64}")
# A backstop for a key or a token in an address, never a guarantee: it catches common
# forms only, so the person reads the address before saving it, and it refuses some
# addresses that hold none, such as one with a page token. `_SECRET` reads the address
# with one layer of %-escapes decoded, and `_SPACED` reads it as written, so an encoded
# search phrase with a space after a field's name is not read as that field's value.
_FIELD = (
    r"api[_-]?key|access[_-]?key|secret|token|password|passwd|passphrase|pwd|"
    r"signature|credential|authorization"
)
_SECRET = re.compile(
    rf"(?i:[\w-]*(?:{_FIELD})[\w-]*['\"]?\s*[=:])"
    r"|(?i:(?<![a-z])(?:key(?:[_-]?id)?|sig)['\"]?\s*[=:])"
    r"|://[^/@\s]+@"
    r"|(?<![\w-])(?:-u\s*|--user[\s=]+)\S+:"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"
    r"|\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"
)
_SPACED = re.compile(rf"(?i:(?<![a-z])(?:{_FIELD}|bearer)\s+[a-z0-9._~+/=-]{{3,}})")
# A path on the machine, at the start of the address or inside it. A backstop for common
# forms, as the comment above `_FIELD` says of the key check.
_LOCAL = re.compile(
    r"(?i)^[~/]|(?<![\w.])~/|\$\{?HOME\b|(?<![a-z])file:|/Users/|/home/|/private/|/tmp/|"
    r"/Volumes/|/var/folders/|/opt/|[A-Z]:\\"
)


@dataclass(frozen=True)
class Answer:
    """One saved file: its key's date and name, where it came from, when, and its SHA-256."""

    date: date
    name: str
    address: str
    fetched_from: str
    fetched_to: str
    sha256: str

    @property
    def key(self) -> str:
        return f"{self.date.isoformat()}/{self.name}"

    def row(self) -> tuple[str, ...]:
        return (
            self.date.isoformat(),
            self.name,
            self.address,
            self.fetched_from,
            self.fetched_to,
            self.sha256,
        )


@dataclass(frozen=True)
class AnswerListing:
    """The entries of the listing as read."""

    entries: tuple[Answer, ...]

    @property
    def sha256s(self) -> frozenset[str]:
        return frozenset(entry.sha256 for entry in self.entries)

    def entry(self, day: date, name: str) -> Answer | None:
        """The entry on a date and name, where a name that differs only in case counts as it."""
        for entry in self.entries:
            if entry.date == day and entry.name.casefold() == name.casefold():
                return entry
        return None


def load_answers(path: Path = ANSWERS) -> AnswerListing:
    """Read the listing, raising `Halt` as missing input on any fault in it."""
    name = _FILE if path == ANSWERS else path.name
    try:
        data = path.read_bytes()
    except OSError as error:
        raise Halt(
            f"{name} cannot be read ({type(error).__name__}), so every decision halts until a "
            "release ships it"
        ) from None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Halt(
            f"{name} is not UTF-8, so every decision halts until a release corrects it"
        ) from None
    return parse_answers(text, name)


def parse_answers(text: str, name: str = _FILE) -> AnswerListing:
    """The entries of a listing's text, raising `Halt` on any fault, naming the line."""
    numbered = [
        (n, line) for n, line in enumerate(text.splitlines(), 1) if not line.startswith("#")
    ]
    if not numbered:
        raise Halt(
            f"{name} is empty, and an empty listing of saved answers is a missing one, so every "
            "decision halts until a release ships it"
        )
    (header_line, header), *body = numbered
    if _fields(header, f"{name} line {header_line}") != list(ANSWERS_HEADER):
        raise Halt(
            f"{name} line {header_line} has the header {header!r}, not "
            f"{','.join(ANSWERS_HEADER)}, so every decision halts until a release corrects it"
        )
    entries: list[Answer] = []
    for n, line in body:
        entry = _entry(n, line, name)
        if (held := AnswerListing(tuple(entries)).entry(entry.date, entry.name)) is not None:
            raise _bad(
                f"{name} line {n}",
                f"is a second entry of {entry.key}, beside {held.key}, and the folder on a "
                "Mac reads two names that differ only in case as one",
            )
        entries.append(entry)
    if not entries:
        raise Halt(
            f"{name} holds no entry, and an empty listing of saved answers is a missing one, so "
            "every decision halts until a release ships it"
        )
    return AnswerListing(tuple(entries))


def _fields(line: str, where: str = "") -> list[str]:
    try:
        return next(csv.reader([line]), [])
    except csv.Error as error:
        raise _bad(where, f"cannot be read as one row ({error})") from None


def _entry(n: int, line: str, name: str) -> Answer:
    where = f"{name} line {n}"
    fields = _fields(line, where)
    if len(fields) != len(ANSWERS_HEADER):
        raise _bad(where, f"holds {len(fields)} fields, not {len(ANSWERS_HEADER)}")
    raw = dict(zip(ANSWERS_HEADER, fields, strict=True))
    try:
        day = date.fromisoformat(raw["date"])
    except ValueError:
        raise _bad(where, f"holds date {raw['date']!r}, which is no date") from None
    entry = Answer(
        date=day,
        name=raw["name"],
        address=raw["address"],
        fetched_from=raw["fetched_from"],
        fetched_to=raw["fetched_to"],
        sha256=raw["sha256"],
    )
    if refused := refuse_answer(entry):
        raise _bad(where, refused)
    return entry


def refuse_answer(entry: Answer) -> str | None:
    """Why an entry cannot be listed, or `None`. The command asks this before it writes."""
    if not _NAME.fullmatch(entry.name) or entry.name.endswith(ENTRY_SUFFIX):
        return (
            f"names {entry.name!r}, which is not one part of a key: letters, digits, dots, dashes "
            f"and underscores, starting with no dot and ending in no {ENTRY_SUFFIX}"
        )
    if not entry.address or not entry.address.isprintable():
        return "has an address that is empty or holds a character that does not print"
    start = _instant(entry.fetched_from)
    end = _instant(entry.fetched_to)
    if start is None or end is None:
        bad = entry.fetched_from if start is None else entry.fetched_to
        return (
            f"holds the fetch time {bad!r}, which is no UTC instant written "
            "YYYY-MM-DDTHH:MMZ or YYYY-MM-DDTHH:MM:SSZ"
        )
    if end < start:
        return (
            f"has a fetch that ends at {entry.fetched_to}, before it starts at {entry.fetched_from}"
        )
    if start.date() != entry.date:
        return (
            f"is dated {entry.date.isoformat()}, not the UTC date its fetch started on, "
            f"{start.date().isoformat()}"
        )
    if not _SHA256.fullmatch(entry.sha256):
        return f"holds the SHA-256 {entry.sha256!r}, which is not 64 lowercase hex digits"
    return None


def refuse_public(address: str) -> str | None:
    """Why an address cannot enter the public listing, or `None`.

    The save command asks this before it writes, and a test asks it of every
    tracked entry. The loader does not, so a later change to these patterns
    never halts a decision on an entry already listed.
    """
    if found := secret_in(address):
        return (
            f"has an address that carries {found}, and the listing is public, so name the "
            "call without it"
        )
    if _LOCAL.search(unquote(address)):
        return (
            "has an address that names a path on this machine, and the listing is public, so "
            "name where the file was fetched from"
        )
    return None


def secret_in(address: str) -> str | None:
    """What in an address looks like a key or a token, named without its value, or `None`."""
    found = _SECRET.search(unquote(address)) or _SPACED.search(address)
    if found is None:
        return None
    text = found.group(0)
    if text.startswith("://"):
        return "a user or token before the host"
    if text.startswith(("-u", "--user")):
        return "a user and password after -u"
    if re.match(r"(?:AKIA|ASIA|gh[pousr]_|github_pat_)", text):
        return "a value shaped like an access key or a token"
    return f"a field named {re.split(r'[\s=:\'\"]', text, maxsplit=1)[0]!r}"


def _instant(text: str) -> datetime | None:
    if not _INSTANT.fullmatch(text):
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def answer_lines(*entries: Answer, header: bool = False) -> str:
    """The entries as the listing's lines, quoted where a field needs it."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    if header:
        writer.writerow(ANSWERS_HEADER)
    for entry in entries:
        writer.writerow(entry.row())
    return out.getvalue()


def _bad(where: str, what: str) -> Halt:
    return Halt(f"{where} {what}, so every decision halts until a release corrects the entry")
