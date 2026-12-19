"""The confinement floor off the VM: its record, the writers' check, and CI's check of a change.

src/ithildinruntime/runtime/floor.py says what the floor is, and host/ithildin_provision.py's
"the confinement floor" section how the pin step judges it. This file loads that section, so
every writer judges and words a refusal through `floor_verdict` and `floor_words`, the pin
step's own. Only its `confinement` command, which CI alone runs, imports from
src/ithildinruntime, so shadow's deploy runs the rest with the system's Python. Five commands use
it.

1. `record` prints the floor `release/floor.json` holds for this checkout's `main`: the number
   runtime/floor.py holds, and the merge commit that raised it to that number, from `main`'s
   history. A checkout with the whole history is needed, which infra.yml's apply jobs have.
2. `write --bucket <bucket>` writes that record, under the apply role in infra.yml's apply jobs,
   only where the bucket holds another, so S3's `LastModified` on it stays the time the floor
   rose. Each write is conditional, so the role needs no listing to tell a missing floor from a
   refused read: a key it cannot read is created only where none exists, and one it read is
   replaced only while it still holds what was read. Nothing else writes the key, which the
   bucket refuses every other principal but the owner's.
3. `check --bucket <bucket> --digest <digest>` is the routes by hand's check, before a block or a
   pin is written. It reads the floor, the commit the digest's deploy or promotion record names,
   and that commit's number, from a checkout with the whole history, and prints the pin step's
   words. It ends with 1 where the floor refuses a pin of the digest written now, and where both
   the bucket's floor and the digest's number are below the number this checkout holds, since
   the apply that writes the floor has then not run.
4. `confinement --src <folder>` prints, as JSON, each container's confinement flags from every
   unit the runtime/units.py under that folder writes: the release's units and each
   environment's host files.
5. `change --base <commit>` is CI's check of a pull request against its base. It fails where a
   container's confinement differs or its unit is gone and the floor's number did not rise, and
   where the number
   fell and the pull request's body, in `PR_BODY`, holds no line starting `Floor moves back:`.

Each failure prints one line starting `::error::`, and never what `git` or the AWS CLI printed.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
Run = Callable[[list[str]], subprocess.CompletedProcess]

# The flags of a `docker run` line that confine its container: its user, its capabilities and
# privileges, its root, its network and namespaces, and what it mounts. tests/test_host_units.py
# reads the same flags of each container's unit.
CONFINEMENT_FLAGS = (
    "--user",
    "--cap-drop",
    "--cap-add",
    "--security-opt",
    "--read-only",
    "--privileged",
    "--network",
    "--net",
    "--pid",
    "--ipc",
    "--uts",
    "--userns",
    "--cgroupns",
    "--mount",
    "--volume",
    "-v",
    "--tmpfs",
    "--device",
    "--group-add",
)
MOVES_BACK = re.compile(r"^Floor moves back: \S.*$", re.MULTILINE)


def _run(command: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(command, check=False, capture_output=True, text=True)


@cache
def provision() -> ModuleType:
    """host/ithildin_provision.py, whose floor section every writer shares."""
    path = ROOT / "host" / "ithildin_provision.py"
    spec = importlib.util.spec_from_file_location("ithildin_provision", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"{path} cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("ithildin_provision", module)
    spec.loader.exec_module(module)
    return module


class Unread(Exception):
    """A fact the floor needs could not be read, which never reads as no floor."""


def number_at(commit: str, run: Run = _run) -> int:
    """The floor number `commit` holds, from its runtime/floor.py.

    A commit from before the file existed holds 1 where it holds option 2's first release, and
    0 before it, since no floor binds a digest whose image carries no release's layer anyway.
    """
    p = provision()
    shown = run(["git", "show", f"{commit}:{p.FLOOR_SOURCE}"])
    if shown.returncode == 0:
        try:
            return p.floor_in(shown.stdout)
        except ValueError as error:
            raise Unread(f"{commit}'s {p.FLOOR_SOURCE}: {error.args[0]}") from None
    known = run(["git", "cat-file", "-e", f"{commit}^{{commit}}"])
    if known.returncode != 0:
        raise Unread(f"git holds no commit {commit} in this checkout")
    ancestor = run(["git", "merge-base", "--is-ancestor", p.FIRST_FLOOR, commit])
    if ancestor.returncode == 0:
        return 1
    if ancestor.returncode == 1:
        return 0
    raise Unread(f"git could not say whether {commit} holds option 2's first release")


def floor_of(body: bytes, last_modified: str) -> object:
    """The pin step's `Floor` from a record's bytes and the time S3 printed for it."""
    p = provision()
    try:
        raised = datetime.fromisoformat(last_modified.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        raise Unread("S3 named no time the floor was stored") from None
    try:
        return p.floor_record(body, raised)
    except ValueError as error:
        raise Unread(str(error.args[0])) from None


def read_floor(bucket: str, run: Run = _run) -> object:
    """The bucket's floor, through the AWS CLI, with S3's time it was stored."""
    p = provision()
    with tempfile.TemporaryDirectory() as folder:
        out = Path(folder) / "floor.json"
        done = run(
            ["aws", "s3api", "get-object", "--bucket", bucket, "--key", p.FLOOR_KEY, str(out)]
        )
        if done.returncode != 0:
            missing = "NoSuchKey" in done.stderr or "(404)" in done.stderr
            raise Unread(
                f"the bucket holds no {p.FLOOR_KEY}"
                if missing
                else f"{p.FLOOR_KEY} could not be read"
            )
        try:
            stored = json.loads(done.stdout).get("LastModified", "")
        except (ValueError, AttributeError):
            stored = ""
        return floor_of(out.read_bytes(), str(stored))


# -- 1 and 2. the record --------------------------------------------------------------------


def record(run: Run = _run) -> dict[str, object]:
    """The floor this checkout's `main` sets: its number and the merge that raised it to it.

    The merge is the newest commit at which the number rose to the one it holds now, so a revert
    that moves it back names the earlier fix's merge, not the revert's. Number 1 is option 2's
    first release, from before the number existed.
    """
    p = provision()
    number = p.floor_in((ROOT / p.FLOOR_SOURCE).read_text())
    commit = p.FIRST_FLOOR
    if number > 1:
        listed = run(
            [
                "git",
                "log",
                "--format=%H",
                "--reverse",
                "-G",
                "^CONFINEMENT_FLOOR = ",
                "--",
                p.FLOOR_SOURCE,
            ]
        )
        if listed.returncode != 0:
            raise Unread("git could not list the commits that moved the floor's number")
        previous, found = 1, ""
        for each in listed.stdout.split():
            held = number_at(each, run)
            if held == number and previous < number:
                found = each
            previous = held
        if not found:
            raise Unread(f"no commit in this checkout's history raised the floor to {number}")
        commit = found
    return {"format": p.FLOOR_FORMAT, "floor": number, "commit": commit}


def write(bucket: str, run: Run = _run) -> int:
    p = provision()
    wanted = record(run)
    body = json.dumps(wanted, sort_keys=True) + "\n"
    with tempfile.TemporaryDirectory() as folder:
        held = Path(folder) / "held.json"
        done = run(
            ["aws", "s3api", "get-object", "--bucket", bucket, "--key", p.FLOOR_KEY, str(held)]
        )
        if done.returncode == 0:
            try:
                etag = json.loads(done.stdout)["ETag"]
            except (ValueError, KeyError, TypeError):
                print(f"::error::{p.FLOOR_KEY} could not be read, so the floor is not written")
                return 1
            try:
                same = json.loads(held.read_text()) == wanted
            except ValueError:
                # A held floor that does not parse refuses every layer, so the apply replaces it.
                same = False
            if same:
                print(
                    f"pass: the bucket's floor is already {wanted['floor']}, so nothing is written"
                )
                return 0
            # Replace only what was read, so a write the owner made meanwhile is never lost.
            condition = ["--if-match", str(etag)]
        else:
            # Without a listing S3 answers a missing key and a refused read alike, so create the
            # key only where none exists, and a key that exists but cannot be read fails below.
            condition = ["--if-none-match", "*"]
        out = Path(folder) / "floor.json"
        out.write_text(body)
        done = run(
            [
                "aws", "s3api", "put-object", "--bucket", bucket, "--key", p.FLOOR_KEY,
                "--body", str(out), "--content-type", "application/json", *condition,
            ]
        )  # fmt: skip
    if done.returncode != 0:
        if "PreconditionFailed" in done.stderr or "(412)" in done.stderr:
            print(
                f"::error::{p.FLOOR_KEY} is held but could not be read, or changed while the job "
                "read it, so the floor is not written"
            )
        else:
            print(f"::error::{p.FLOOR_KEY} could not be written, so the floor did not move")
        return 1
    print(f"pass: the floor is now {wanted['floor']}, the merge {wanted['commit']}")
    return 0


# -- 3. the routes by hand ------------------------------------------------------------------


def digest_commit(bucket: str, digest: str, run: Run = _run) -> str:
    """The commit the digest's deploy or promotion record in `bucket` names."""
    with tempfile.TemporaryDirectory() as folder:
        for kind in ("deploys", "promotions"):
            out = Path(folder) / f"{kind}.json"
            done = run(
                [
                    "aws", "s3api", "get-object", "--bucket", bucket,
                    "--key", f"release/{kind}/{digest}.json", str(out),
                ]
            )  # fmt: skip
            if done.returncode != 0:
                if "NoSuchKey" in done.stderr or "(404)" in done.stderr:
                    continue
                raise Unread(f"the digest's {kind[:-1]} record could not be read")
            try:
                held = json.loads(out.read_text())
            except ValueError:
                raise Unread(f"the digest's {kind[:-1]} record is not JSON") from None
            commit = held.get("commit") if isinstance(held, dict) else None
            if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit):
                return commit
            raise Unread(f"the digest's {kind[:-1]} record names no commit")
    raise Unread("the bucket holds no deploy or promotion record of the digest")


def check(bucket: str, digest: str, run: Run = _run) -> int:
    p = provision()
    try:
        floor = read_floor(bucket, run)
        number = number_at(digest_commit(bucket, digest, run), run)
    except Unread as why:
        print(f"refused: the confinement floor cannot be judged: {why}. Write no block and no pin.")
        return 1
    held = p.floor_in((ROOT / p.FLOOR_SOURCE).read_text())
    if number < held and floor.number < held:
        print(
            f"refused: the bucket's confinement floor is {floor.number}, below the {held} this "
            f"checkout holds, and {digest} was built at {number}, so the apply that writes the "
            "floor has not run. Write no block and no pin until a tofu apply job of main has "
            "passed, then run this check again."
        )
        return 1
    if p.floor_verdict(number, floor, None) != "at or above":
        print(f"refused: {p.floor_words(digest, number, floor)}. Write no block and no pin.")
        return 1
    print(f"pass: {digest} was built at confinement floor {number}, at or above {floor.number}")
    return 0


# -- 4 and 5. CI's check of a change ------------------------------------------------------


def _flags(line: str) -> list[str]:
    """The confinement flags of one `docker run` command, each with its value."""
    try:
        words = shlex.split(line, posix=True)
    except ValueError:
        words = line.split()
    found: list[str] = []
    at = 0
    while at < len(words):
        word = words[at]
        name, eq, value = word.partition("=")
        if name in CONFINEMENT_FLAGS:
            if eq:
                found.append(f"{name}={value}")
            elif name in ("--read-only", "--privileged"):
                found.append(name)
            elif at + 1 < len(words):
                found.append(f"{name} {words[at + 1]}")
                at += 1
        at += 1
    return sorted(found)


def unit_confinement(text: str) -> list[list[str]]:
    """Each `docker run` in a unit's text, as its confinement flags, in the order they appear."""
    joined = re.sub(r"\\\n", " ", text)
    runs = []
    for line in joined.splitlines():
        if "docker" in line and " run " in f" {line} ":
            runs.append(_flags(line[line.index(" run ") :]))
    return runs


def confinement(src: Path) -> dict[str, list[list[str]]]:
    """Every container's confinement the runtime/units.py under `src` writes, by unit."""
    sys.path.insert(0, str(src))
    from ithildinruntime.runtime import units  # noqa: PLC0415
    from ithildinruntime.runtime.deployment import ENVIRONMENTS  # noqa: PLC0415

    found: dict[str, list[list[str]]] = {}
    for name, text in units.release_files().items():
        runs = unit_confinement(text)
        if runs:
            found[f"release/{name}"] = runs
    for environment, place in sorted(ENVIRONMENTS.items()):
        for name, text in units.host_files(place).items():
            runs = unit_confinement(text)
            if runs:
                found[f"{environment}/{name}"] = runs
    return found


def _confinement_at(source: Path, python: str = sys.executable) -> dict[str, list[list[str]]]:
    done = subprocess.run(
        [python, str(Path(__file__)), "confinement", "--src", str(source)],
        check=False,
        capture_output=True,
        text=True,
    )
    if done.returncode != 0:
        raise Unread(f"the confinement under {source} could not be read")
    return json.loads(done.stdout)


def judge_change(
    before: Mapping[str, object],
    after: Mapping[str, object],
    before_number: int,
    after_number: int,
    body: str,
) -> tuple[bool, str]:
    """Whether a change passes the floor's two rules, and the line that says so."""
    p = provision()
    # A unit the change adds moves nothing a pin back could undo, so only units the base holds
    # count, a retired one included, since a pin back brings it back.
    moved = sorted(k for k in before if before.get(k) != after.get(k))
    # A change that lowers the number answers to the second rule alone, since a revert of a fix
    # moves the same flags back.
    if moved and after_number == before_number:
        return False, (
            f"::error::the change moves a container's confinement, first in {moved[0]}, and "
            f"leaves the confinement floor at {after_number}. Raise CONFINEMENT_FLOOR in "
            f"{p.FLOOR_SOURCE} in the same change, as its docstring says."
        )
    if after_number < before_number and not MOVES_BACK.search(body):
        return False, (
            f"::error::the change moves the confinement floor back from {before_number} to "
            f"{after_number}. Say why on a line of the pull request's body starting "
            "'Floor moves back:', then push again so the check reads it."
        )
    said = (
        "rose"
        if after_number > before_number
        else "fell"
        if after_number < before_number
        else "stayed"
    )
    return True, (
        f"pass: {len(moved)} units' confinement moved, and the floor {said} "
        f"from {before_number} to {after_number}"
    )


def change(base: str, body: str, run: Run = _run) -> int:
    p = provision()
    try:
        before_number = number_at(base, run)
        after_number = p.floor_in((ROOT / p.FLOOR_SOURCE).read_text())
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / "base.tar"
            done = run(["git", "archive", "--format=tar", f"--output={archive}", base, "src"])
            if done.returncode != 0:
                raise Unread(f"git could not write the base {base}'s src")
            with tarfile.open(archive) as held:
                held.extractall(folder, filter="data")
            before = _confinement_at(Path(folder) / "src")
        after = _confinement_at(ROOT / "src")
    except Unread as why:
        print(f"::error::the confinement floor's check could not read the change: {why}")
        return 1
    passed, line = judge_change(before, after, before_number, after_number, body)
    print(line)
    return 0 if passed else 1


def main(argv: list[str] | None = None, run: Run = _run) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("record", "write", "check", "confinement", "change"))
    parser.add_argument("--bucket")
    parser.add_argument("--digest")
    parser.add_argument("--src", type=Path)
    parser.add_argument("--base")
    args = parser.parse_args(argv)
    try:
        if args.command == "record":
            print(json.dumps(record(run), sort_keys=True))
            return 0
        if args.command == "write":
            return write(args.bucket or "", run)
        if args.command == "check":
            digest = args.digest or ""
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                print("::error::check takes --digest, one sha256 digest")
                return 1
            return check(args.bucket or "", digest, run)
        if args.command == "confinement":
            print(json.dumps(confinement(args.src or ROOT / "src"), sort_keys=True))
            return 0
        base = args.base or ""
        if not re.fullmatch(r"[0-9a-f]{40}", base):
            print("::error::change takes --base, one full commit hash")
            return 1
        return change(base, os.environ.get("PR_BODY", ""), run)
    except Unread as why:
        print(f"::error::{why}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
