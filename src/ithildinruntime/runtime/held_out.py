"""The command that shows which held-out windows are written, and what has read them.

    uv run --locked --extra save-answer python -m ithildinruntime.runtime.held_out \
        --bucket NAME [--instruments GLD,USO --first DATE --last DATE [--strategy NAME]]

It prints the windows, the reads listed on data/held_out.toml and the stored
record of each load, and with a span, the label a load of it would get. So
anyone can see whether a span is spent before a search is written, and a person
can try the login and the bucket before a load depends on them.

It reads no price and writes nothing. It reads the list as this checkout holds
it, which can be older than `main`'s. The records come from marketlake's backup
bucket, under the AWS login of the person running it, and the command refuses a
bucket that lacks what the records' place must hold, as
`runtime.held_out_load.check_place` says. So an empty answer means no load is
stored, unless the newest ones were deleted before the list named them. On any
refusal it writes one line to stderr, nothing to stdout, and exits nonzero.
docs/what-a-person-runs.md says when to run it.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path
from typing import NoReturn, TextIO

from ithildinruntime.adapters import AwsClients, S3Store
from ithildinruntime.core import BlobStore, Halt, InstrumentId, StoreError, load_sessions
from ithildinruntime.data.held_out import HELD_OUT, HeldOut, load_held_out
from ithildinruntime.data.split_answers import ANSWERS, load_answers

from .held_out_load import (
    CHECKOUT,
    STRATEGIES,
    StoredLoad,
    check_place,
    label_of,
    stored_loads,
    tracked_strategies,
    unknown_instruments,
)
from .save_answer import COPY_PREFIX

__all__ = ["main"]

# The region of marketlake's backup bucket, as `runtime.save_answer` names it.
_REGION = "us-east-1"


def report(
    store: BlobStore,
    listed: HeldOut,
    answers: Path,
    span: tuple[tuple[InstrumentId, ...], date, date] | None,
    strategy: str | None,
) -> str:
    """What the command prints, once the store has proved to be the place."""
    proof = check_place(store, load_answers(answers).entries)
    loads = stored_loads(store, listed)
    lines = [f"The bucket holds the saved split answer {COPY_PREFIX}{proof.key}, as listed.", ""]
    superseded = listed.superseded()
    lines.append(f"Windows held out: {len(listed.windows)}")
    for window in listed.windows:
        replaced = ", superseded" if window.name in superseded else ""
        lines.append(
            f"- {window.name}: {' and '.join(window.instruments)} from {window.first} to "
            f"{window.last}, added {window.added}{replaced}"
        )
    # A span's label names each read and load that overlaps it, so with none the whole list prints.
    lines += ["", f"Reads listed: {len(listed.reads)}. A read not listed is unknown, not absent."]
    lines += [f"- {read.describe()}" for read in listed.reads]
    lines += ["", f"Loads stored: {len(loads)}"]
    named = {row.number: row.stored_at for row in listed.loads}
    lines += [_load_line(store, stored, named.get(stored.record.number)) for stored in loads]
    if span is not None:
        instruments, first, last = span
        label = label_of(instruments, first, last, listed, loads, strategy)
        lines += ["", f"A load of {' and '.join(instruments)} from {first} to {last}: {label}"]
    return "\n".join(lines) + "\n"


def _load_line(store: BlobStore, stored: StoredLoad, listed_at: datetime | None) -> str:
    """One load. A record put back gets a new time, so the time on the list stands beside it."""
    record = stored.record
    at = store.head(stored.key).stored_at.isoformat()
    if listed_at is not None and listed_at.isoformat() != at:
        at = f"{at}, where the list says {listed_at.isoformat()}"
    return (
        f"- {stored.describe()}, stored at {at}, sha256 {stored.sha256}, on commit "
        f"{record.commit}, with the written test {record.test}, run by {record.by}"
    )


# The command


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise Halt(message)


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = _Parser(prog="held_out", allow_abbrev=False)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--instruments")
    parser.add_argument("--first", type=_day)
    parser.add_argument("--last", type=_day)
    parser.add_argument("--strategy")
    return parser.parse_args(argv)


def _day(text: str) -> date:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
        raise argparse.ArgumentTypeError(f"{text!r} is no date")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is no date") from None


def _span(
    given: argparse.Namespace, strategies: Path
) -> tuple[tuple[InstrumentId, ...], date, date] | None:
    parts = (given.instruments, given.first, given.last)
    if all(part is None for part in parts):
        if given.strategy is not None:
            raise Halt("--strategy narrows a span's label, so it goes with a span")
        return None
    if any(part is None for part in parts):
        raise Halt("a span is --instruments, --first and --last together")
    names = tuple(InstrumentId(name) for name in given.instruments.split(","))
    if not all(names) or len(set(names)) != len(names):
        raise Halt("--instruments names each instrument once, with a comma between")
    # A name nothing holds matches no read, so a spent span would print as one nobody read.
    if others := unknown_instruments(names):
        raise Halt(f"the security master holds no {others[0]!r}")
    if given.strategy is not None and given.strategy not in tracked_strategies(strategies):
        raise Halt(f"no strategy {given.strategy!r} is tracked")
    # Both bounds must be sessions, as a load's must.
    load_sessions().between(given.first, given.last)
    if given.last < given.first:
        raise Halt("--last is before --first")
    return names, given.first, given.last


def main(
    argv: Sequence[str] | None = None,
    *,
    store: BlobStore | None = None,
    listing: Path = HELD_OUT,
    answers: Path = ANSWERS,
    strategies: Path = CHECKOUT / STRATEGIES,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    given = None
    try:
        given = _arguments(argv)
        span = _span(given, strategies)
        listed = load_held_out(listing)
        if store is None:
            clients = AwsClients(_REGION)
            if clients.method() is None:
                raise Halt(
                    "no AWS login was found. Sign in with aws login under the profile for "
                    "marketlake's account, set AWS_PROFILE to it, and run it again"
                )
            store = S3Store(clients.s3(), given.bucket)
        text = report(store, listed, answers, span, given.strategy)
        print(text, end="", file=out or sys.stdout)
    except Exception as error:
        bucket = None if given is None else given.bucket
        said = error.reason if isinstance(error, Halt) else f"{type(error).__name__}: {error}"
        if isinstance(error, StoreError):
            said = f"the bucket did not answer for {error.key}: {error.answer}"
        said = said.replace(str(CHECKOUT), "<checkout>").replace(str(Path.home()), "~")
        # The line may be quoted on a public pull request, which names no bucket.
        if bucket:
            said = said.replace(bucket, "<bucket>")
        print(f"held_out: {' '.join(said.split())}", file=err or sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
