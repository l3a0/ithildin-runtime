"""The command that saves one fetched split answer once, locks it, copies it and lists it.

    uv run --locked --extra save-answer python -m ithildinruntime.runtime.save_answer \
        --file PATH --address TEXT --fetched-from INSTANT [--fetched-to INSTANT] \
        [--name NAME] --bucket NAME

An answer a row of data/splits.csv is read from is recorded data: an issuer's
filing can be fetched again, and a vendor's answer of that day cannot. So the
command never fetches. A vendor's answer reaches a person through a session's
connector, so the command takes a file already written, its address and its
UTC fetch time, and keeps two promises for it.

1. A saved answer, and the listing of its address and fetch time, is never
   replaced or deleted.
2. A copy off the machine, checked against the answer's SHA-256, exists before
   any row can cite the answer as `sha256 <64 lowercase hex digits>`.

Its key is `<UTC date the fetch started>/<name>`, the name the file's own
unless `--name` gives one. It makes four writes, in this order, and a run can
stop between any two.

1. **The saved file**, under `~/.config/ithildin-runtime/splits/<key>`,
   through `FolderStore.create`, which links the checked bytes to the key and
   refuses a key that exists.
2. **The lock**, `chflags uchg`, which refuses a write, a rename over the file
   and a delete. The same user clears it with no privilege, so it guards
   against a mistake only, and only macOS has it.
3. **The copy**, under `ithildin-runtime/splits/<key>` of marketlake's backup
   bucket, through `S3Store.create`, which sends `If-None-Match: *` and the
   SHA-256, and then `S3Store.head`, which reads the stored SHA-256 back.
4. **The entry**, first copied beside the answer's as `<key>.entry.csv`, so
   the address and fetch time leave the machine with the answer, then added to
   data/split_answers.csv in the checkout, which a pull request merges.

One run at a time holds a lock on the folder for all four writes, because
each run reads the listing and writes it whole, and a second run between the
two would drop the first one's entry. A run that finds the lock held refuses
before it writes anything. Just before replacing the listing, a run reads it
again and refuses if anything else, such as a pull, changed it since the run
read it, though not in the instant between that read and the replace.
After writing the listing it reads it back and refuses unless the entry is
there. It refuses an address carrying a key, a token, a password or a path on
the machine in the common forms `data.split_answers`'s patterns catch,
because the listing is public, and the person reads the address before saving
it.

A second run with the same file and values finishes what the first left. A
saved file, a copy or an entry that exists with the same bytes counts as done,
and one that differs refuses, naming the key, and is never written over. A
saved file found unlocked is locked. S3 accepts a create over a delete marker,
so a rerun writes a deleted copy again. `S3Store` sends each call once, so a
rerun is how a refused or unanswered call is tried again.

The copy runs under the AWS login of the person running it, the owner's,
because marketlake declares no role that may write under
`ithildin-runtime/splits/`. That login is the root user of marketlake's
account. The copy stays on that login until issue 11 gives the runtime its own
prefix and a narrow role that may copy only under it, as design.md's
`## Decisions` records for 2026-12-01. The command prints where botocore found
its credential, such as `login`, and where each copy went. On any refusal it
writes one line to stderr and exits nonzero, having written nothing past the
step that refused. docs/what-a-person-runs.md says when to run it.
"""

from __future__ import annotations

import argparse
import fcntl
import os
import re
import stat
import sys
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import NoReturn, TextIO

from ithildinruntime.adapters import AwsClients, FolderStore, S3Store
from ithildinruntime.core import BlobStore, Halt, KeyExists, StoreError, sha256_of
from ithildinruntime.data.split_answers import (
    ANSWERS,
    ENTRY_SUFFIX,
    Answer,
    answer_lines,
    parse_answers,
    refuse_answer,
    refuse_public,
)

__all__ = ["COPY_PREFIX", "FOLDER", "Lock", "chflags_lock", "main", "save"]

FOLDER = Path.home() / ".config" / "ithildin-runtime" / "splits"
COPY_PREFIX = "ithildin-runtime/splits/"
# The region of marketlake's backup bucket, which every environment's row in
# runtime.deployment.ENVIRONMENTS names too, so the two move together.
_REGION = "us-east-1"
# The lock one run holds on the folder, which the folder store's listing skips as a dot file.
_SAVE_LOCK = ".save.lock"


class Lock:
    """How the saved file is locked and how a lock is read, a seam a test on Linux replaces."""

    def __init__(self, lock: Callable[[Path], None], locked: Callable[[Path], bool]) -> None:
        self.lock = lock
        self.locked = locked


def _chflags_locked(path: Path) -> bool:
    # Linux's stat carries no flags, so a file there reads as unlocked and its lock refuses.
    if sys.platform != "darwin":
        return False
    return bool(os.stat(path).st_flags & stat.UF_IMMUTABLE)


def _chflags_lock(path: Path) -> None:
    if not hasattr(os, "chflags"):
        raise Halt(
            "this machine has no chflags, which only macOS gives a user, so the saved file "
            "cannot be locked. Save answers on the owner's Mac"
        )
    os.chflags(path, os.stat(path).st_flags | stat.UF_IMMUTABLE)


chflags_lock = Lock(_chflags_lock, _chflags_locked)


def save(
    data: bytes,
    answer: Answer,
    *,
    folder: Path,
    copy: BlobStore,
    listing: Path,
    lock: Lock,
    where: str = "",
) -> list[str]:
    """Carry out each step not done yet, and say what each one found.

    `where` names the copy's bucket in what it says, such as `s3://<bucket>/`.
    """
    if refused := refuse_answer(answer) or refuse_public(answer.address):
        raise Halt(f"the entry {refused}")
    saved = FolderStore(folder)
    with _one_save(folder):
        text = _listing_text(listing)
        held = parse_answers(text, listing.name).entry(answer.date, answer.name)
        if held is not None and held != answer:
            raise Halt(
                f"{listing.name} already lists {held.key} with other values, and an entry is "
                "never changed. Save the file under another --name"
            )
        said = [_create(saved, answer.key, data, "the saved file", "")]
        path = folder.joinpath(*answer.key.split("/"))
        if lock.locked(path):
            said.append("the saved file was already locked")
        else:
            lock.lock(path)
            if not lock.locked(path):
                raise Halt(f"the saved file {answer.key} reads as unlocked after its lock")
            said.append("the saved file is locked")
        said.append(_create(copy, COPY_PREFIX + answer.key, data, "the copy", where))
        entry = answer_lines(answer, header=True).encode("utf-8")
        key = COPY_PREFIX + answer.key + ENTRY_SUFFIX
        said.append(_create(copy, key, entry, "the entry's copy", where))
        if held is not None:
            said.append(f"{listing.name} already listed it")
            return said
        if not text.endswith("\n"):
            raise Halt(f"{listing.name} does not end in a new line, so no entry can follow it")
        _write(listing, text, text + answer_lines(answer))
        if parse_answers(_listing_text(listing), listing.name).entry(answer.date, answer.name) != (
            answer
        ):
            raise Halt(f"{listing.name} does not hold the entry after it was written")
        said.append(f"{listing.name} lists it")
        return said


@contextmanager
def _one_save(folder: Path) -> Iterator[None]:
    """Hold the folder's lock for a whole run, so two runs never add to the listing at once.

    Each run reads the listing and writes it whole, so a second run between the
    two would drop the first run's entry. A run that finds the lock held refuses
    before it writes anything.
    """
    with open(folder / _SAVE_LOCK, "a") as file:
        try:
            fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Halt(
                "another save is running, so this one wrote nothing. Run it again once that "
                "one ends"
            ) from None
        try:
            yield
        finally:
            fcntl.flock(file.fileno(), fcntl.LOCK_UN)


def _create(store: BlobStore, key: str, data: bytes, what: str, where: str) -> str:
    """Create a blob, or find it there with the same SHA-256, and read its SHA-256 back.

    `core.Storage._create` keeps the same rule for the workers. The command calls
    the port directly because `Storage` wants a run's timer, alerts and owner,
    and a person's rerun is its retry.
    """
    sha = sha256_of(data)
    try:
        store.create(key, data, sha)
        found = "written"
    except KeyExists:
        found = "already held"
    stored = store.head(key).ref.sha256
    if stored != sha:
        raise Halt(
            f"{what} at {where}{key} holds bytes that hash to {stored}, not {sha}, so it is "
            "never written over. Where a run stopped before listing the entry, read "
            f"{ENTRY_SUFFIX} beside the copy and run again with its values, or save this file "
            "under another --name"
        )
    return f"{what} {found} at {where}{key}, its SHA-256 read back"


def _listing_text(listing: Path) -> str:
    try:
        return listing.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise Halt(f"{listing.name} cannot be read ({type(error).__name__})") from None


def _write(listing: Path, read: str, text: str) -> None:
    """Write the listing whole, unless it changed since the run read it.

    The folder's lock keeps out a second save, but not a pull, a merge or an
    edit by hand in the checkout, nor a save run with another folder. So the
    listing is read again just before it is replaced, and a run that finds it
    changed refuses, since replacing it would drop what changed. A change in
    the instant between that read and the rename is not seen, so the runbook
    says to change nothing in the checkout while the command runs. The rename
    replaces the file in one step, so a reader sees the old listing or the new
    one whole. Through a crash, every entry the command wrote is still held
    beside its copy in S3, and every committed entry in git.
    """
    temporary = listing.with_name(f".{listing.name}.{uuid.uuid4().hex}")
    try:
        temporary.write_text(text, encoding="utf-8")
        if _listing_text(listing) != read:
            raise Halt(
                f"{listing.name} changed while this run copied the answer, so it was not "
                "replaced. Run the command again, which goes on from the copies"
            )
        os.replace(temporary, listing)
    finally:
        temporary.unlink(missing_ok=True)


# The command


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise Halt(message)


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = _Parser(prog="save_answer", allow_abbrev=False)
    parser.add_argument("--file", required=True, type=Path)
    parser.add_argument("--name")
    parser.add_argument("--address", required=True)
    parser.add_argument("--fetched-from", required=True)
    parser.add_argument("--fetched-to")
    parser.add_argument("--bucket", required=True)
    return parser.parse_args(argv)


def main(
    argv: Sequence[str] | None = None,
    *,
    folder: Path = FOLDER,
    copy: BlobStore | None = None,
    listing: Path = ANSWERS,
    lock: Lock = chflags_lock,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    hidden = {folder: "<folder>", Path.home(): "~"}
    try:
        given = _arguments(argv)
        hidden[given.file.absolute().parent] = "<file's folder>"
        data = given.file.read_bytes()
        name = given.name or given.file.name
        started = _started(given.fetched_from)
        answer = Answer(
            date=started,
            name=name,
            address=given.address,
            fetched_from=given.fetched_from,
            fetched_to=given.fetched_to or given.fetched_from,
            sha256=sha256_of(data),
        )
        if copy is None:
            clients = AwsClients(_REGION)
            method = clients.method()
            if method is None:
                raise Halt("no AWS login was found. Sign in with aws login and run it again")
            print(f"the copy runs under botocore's {method} credential", file=out or sys.stdout)
            copy = S3Store(clients.s3(), given.bucket)
        said = save(
            data,
            answer,
            folder=folder,
            copy=copy,
            listing=listing,
            lock=lock,
            where=f"s3://{given.bucket}/",
        )
        print(f"saved {answer.key} at sha256 {answer.sha256}", file=out or sys.stdout)
        for line in said:
            print(f"- {line}", file=out or sys.stdout)
    except Exception as error:
        if isinstance(error, Halt):
            said = error.reason
        elif isinstance(error, StoreError):
            said = f"{type(error).__name__}: {error}. Run the command again to go on"
        else:
            said = f"{type(error).__name__}: {error}"
        print(f"save_answer: {_one_line(said, hidden)}", file=err or sys.stderr)
        return 1
    return 0


def _started(text: str) -> date:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T.*", text):
        raise Halt(f"the fetch time {text!r} is no UTC instant")
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        raise Halt(f"the fetch time {text!r} is no UTC instant") from None


# A path after a word, a dot, a slash, a tilde or a scheme's colon is no path of the machine.
_ABSOLUTE = re.compile(r"(?<![\w.>/~:])/[^\s'\":,]+")


def _one_line(said: str, hidden: Mapping[Path, str]) -> str:
    """The reason on one line, with each folder the command knows replaced by a word for it."""
    for path in sorted(hidden, key=lambda p: len(str(p)), reverse=True):
        if len(str(path)) > 1:
            said = said.replace(str(path), hidden[path])
    return " ".join(_ABSOLUTE.sub("<path>", said).split())


if __name__ == "__main__":
    sys.exit(main())
