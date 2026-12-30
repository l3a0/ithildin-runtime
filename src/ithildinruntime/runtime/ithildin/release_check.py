"""Whether every release still running reads the kind the tool is about to journal.

The tool runs from a person's checkout, while the VM runs the image its pin
names, and `journal.record_of` halts every fold of an account on a kind its
release does not read. So before it appends the entry it is named for, a writing
command takes four steps, and refuses unless each passes. `account open` takes
none, because every release reads its `opening`.

1. **The releases still running.** It reads the environment's pin at
   `release/pin.json`, which the next session takes, and the `release` of each
   `SupervisorStart` of each run still open. A run is open when it has no
   `stop.json` and its date is today or yesterday in UTC, because a VM keeps a
   digest only for its session. Only runs from yesterday on are listed, because
   a full listing of a deployment's runs grows with every decision.
2. **The commit of each.** Nothing in the image records its commit, so the
   record that admitted the digest to the account's bucket is the one link from a
   digest to its code. Shadow holds the deploy record at
   `release/deploys/<digest>.json` that `scripts/deploy_shadow.py` writes. Paper
   holds the promotion record at `release/promotions/<digest>.json`, whose
   `commit` the promotion job copied from shadow's deploy record after checking
   the digest's attestation. The check reads the deploy record first and the
   promotion record second, in the order the VM's start check in
   `host/ithildin_provision.py` reads them, so it never asks which environment an
   account is in, and the commit it compares is the one the record that let the
   digest run names. A digest with neither record, or whose record is not a JSON
   object or names another digest, no digest or no commit, is refused, as the
   start check refuses all but the last.
   The host's script imports nothing from this package, so it keeps its own copy
   of this order, as it does of the digest's pattern.
3. **The commit that first reads the kind.** `core.READERS` names the pull
   request, because this repository squash-merges and a pull request cannot
   name its own merge commit. GitHub gives that pull request's merge commit, and
   one not yet merged is refused.
4. **Whether each release contains it.** GitHub's compare of the reader's commit
   with the release's says `ahead` or `identical` when the release holds it.

The check asks GitHub through the `gh` command, under the person's own login,
and a GitHub that cannot answer refuses, because a write it let through could
halt every fold of the account. The price is one GitHub call for the kind and
one for each release still running, and a refusal while a session still runs an
older release. A tool older than the journal halts on the newer kind when it
views the journal, as any release does.

`ithildin pin set` asks the same questions the other way round, of one release
an environment may go back to. It shares the parts below: `commit_of`,
`open_starts`, and what `GhCli` asks through `gh`. `ithildin sample open` shares them too,
and reads the repository's files at a commit through `GhCli.tree`.
"""

from __future__ import annotations

import io
import json
import re
import subprocess
import tarfile
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

from ithildinruntime.core import (
    READERS,
    REPOSITORY,
    Account,
    BlobMissing,
    BlobStore,
    CodecError,
    StoreError,
    SupervisorStart,
    deploy_record_key,
    promotion_record_key,
    read_start,
    release_pin_key,
)

__all__ = [
    "GhCli",
    "GitHub",
    "Refused",
    "Unreachable",
    "check",
    "commit_of",
    "is_digest",
    "is_run",
    "open_starts",
    "pinned",
    "running",
]

_COMMIT = re.compile(r"[0-9a-f]{40}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_RUN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def is_digest(value: object) -> bool:
    """Whether `value` is an image digest, `sha256:` and 64 lowercase hex digits.

    The pin, a supervisor's start, a plan and a drill's record each name a release
    this way, and every reader in the `ithildin` tool checks it by this one test.
    The host's provisioning script and `scripts/deploy_shadow.py` keep copies of
    the pattern, since neither imports this package.
    """
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def is_run(name: str) -> bool:
    """Whether a folder under `runs/<deployment>/` is a run a session holds, named by its date.

    `running` and the reading commands list runs by this one test, so the two agree
    on what a run is. A backtest's span is no session's run, so it is left out.
    """
    return _RUN.fullmatch(name) is not None


class Refused(Exception):
    """A command that will not go on, with what it found in words of its own."""


class Unreachable(Exception):
    """A store, STS or GitHub that did not answer, with what the command wrote before it."""


class GitHub(Protocol):
    """What the check, and `ithildin pin set`, ask GitHub."""

    def merge_commit(self, pull_request: int) -> str | None:
        """The merge commit of a merged pull request, or `None` where it has not merged."""
        ...

    def contains(self, commit: str, reader: str) -> bool:
        """Whether `commit` holds `reader`, so the release built from it reads what it reads."""
        ...

    def attested(self, digest: str, commit: str) -> bool:
        """Whether the signing workflow on `main` attests that `commit` built `digest`."""
        ...

    def unfinished(self, workflow: str) -> tuple[int, ...]:
        """The id of each recent run of the workflow file `workflow` that has not completed."""
        ...

    def tree(self, ref: str, into: Path) -> Path:
        """The repository's files at a commit, or at the head of `main`, under the empty `into`."""
        ...


# The most bytes of an archive of this repository, packed and unpacked. On 2026-12-27 one was
# 4.9 MB packed.
_PACKED = 50_000_000
_UNPACKED = 500_000_000


class GhCli:
    """GitHub through the `gh` command, under the person's own login."""

    def __init__(
        self,
        repository: str = REPOSITORY,
        run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    ) -> None:
        self._repository = repository
        self._run = run

    def merge_commit(self, pull_request: int) -> str | None:
        found = self._api(f"repos/{self._repository}/pulls/{int(pull_request)}")
        sha = found.get("merge_commit_sha")
        if not found.get("merged_at"):
            return None
        if not isinstance(sha, str) or _COMMIT.fullmatch(sha) is None:
            raise Unreachable(f"GitHub gave pull request {pull_request} no merge commit")
        return sha

    def contains(self, commit: str, reader: str) -> bool:
        for value in (commit, reader):
            if _COMMIT.fullmatch(value) is None:
                raise Refused(f"{value!r} is no commit")
        found = self._api(f"repos/{self._repository}/compare/{reader}...{commit}")
        return found.get("status") in ("ahead", "identical")

    def attested(self, digest: str, commit: str) -> bool:
        done = self._gh(
            *("attestation", "verify", f"oci://ghcr.io/{self._repository}@{digest}"),
            *("--repo", self._repository),
            *("--signer-workflow", f"{self._repository}/.github/workflows/sign.yml"),
            *("--source-ref", "refs/heads/main"),
            *("--source-digest", commit),
        )
        return done.returncode == 0

    def unfinished(self, workflow: str) -> tuple[int, ...]:
        path = f"repos/{self._repository}/actions/workflows/{workflow}/runs?per_page=100"
        runs = self._api(path).get("workflow_runs")
        if not isinstance(runs, list) or not runs:
            # Each workflow asked about has run many times, so no runs is no answer.
            raise Unreachable(f"GitHub listed no run of {workflow}")
        found = []
        for run in runs:
            if not isinstance(run, dict) or not isinstance(run.get("id"), int):
                raise Unreachable(f"GitHub's list of the runs of {workflow} could not be read")
            if run.get("status") != "completed":
                found.append(run["id"])
        return tuple(found)

    def tree(self, ref: str, into: Path) -> Path:
        """Download and unpack GitHub's archive of the repository, whose one folder it returns.

        The files are read and never run. `tarfile`'s `data` filter refuses a member that
        would land outside `into`, and an archive past either bound is refused before any
        file of it is written.
        """
        if ref != "main" and _COMMIT.fullmatch(ref) is None:
            raise Refused(f"{ref!r} is neither main nor a commit")
        # A tag can share the branch's short name.
        asked = "refs/heads/main" if ref == "main" else ref
        try:
            done = self._run(
                ["gh", "api", f"repos/{self._repository}/tarball/{asked}"],
                check=False,
                capture_output=True,
            )
        except OSError as error:
            raise self._no_gh(error) from None
        if done.returncode != 0:
            raise Unreachable(f"GitHub gave no archive of the repository at {ref}")
        try:
            if len(done.stdout) > _PACKED:
                raise ValueError("the archive is larger than its bound")
            with tarfile.open(fileobj=io.BytesIO(done.stdout), mode="r:gz") as archive:
                size = 0
                for member in archive:
                    size += member.size
                    if size > _UNPACKED:
                        raise ValueError("the archive's files are larger than their bound")
                archive.extractall(into, filter="data")
            (folder,) = into.iterdir()
        except (tarfile.TarError, OSError, EOFError, KeyError, ValueError) as error:
            raise Unreachable(
                f"GitHub's archive of the repository at {ref} could not be unpacked "
                f"({type(error).__name__})"
            ) from None
        return folder

    def _no_gh(self, error: OSError) -> Unreachable:
        return Unreachable(
            f"the gh command could not run ({type(error).__name__}). Install it and sign in "
            "with gh auth login"
        )

    def _gh(self, *argv: str) -> subprocess.CompletedProcess:
        try:
            return self._run(["gh", *argv], check=False, capture_output=True, text=True)
        except OSError as error:
            raise self._no_gh(error) from None

    def _api(self, path: str) -> Mapping[str, object]:
        done = self._gh("api", path)
        if done.returncode != 0:
            raise Unreachable(
                "GitHub did not answer the release check through gh. Sign in with gh auth login, "
                "or try again once GitHub answers"
            )
        try:
            found = json.loads(done.stdout)
        except ValueError:
            found = None
        if not isinstance(found, dict):
            raise Unreachable("GitHub's answer to the release check was not a JSON object")
        return found


def pinned(store: BlobStore) -> str:
    """The digest the environment's pin names, which the next session takes."""
    digest = _json(store, release_pin_key(), "the pin").get("digest")
    if not is_digest(digest):
        raise Refused(f"{release_pin_key()} names no digest")
    return str(digest)


def running(store: BlobStore, account: Account, now: datetime) -> dict[str, str]:
    """Each digest that runs now or takes the next session, with where it was found."""
    found = {pinned(store): "the pin"}
    for run, _, start in open_starts(store, account, now):
        found.setdefault(start.release, f"run {run}")
    return found


def open_starts(
    store: BlobStore, account: Account, now: datetime
) -> list[tuple[str, str, SupervisorStart]]:
    """Each start of each run still open, as the module docstring's rule 1 says, with its key."""
    found: list[tuple[str, str, SupervisorStart]] = []
    prefix = f"runs/{account.deployment}/"
    since = (now - timedelta(days=1)).date()
    try:
        keys = store.list(prefix, f"{prefix}{since.isoformat()}")
    except StoreError as error:
        raise Unreachable(f"{prefix} could not be listed: {error.answer}") from None
    runs: dict[str, list[str]] = {}
    stopped: set[str] = set()
    for key in keys:
        run, _, rest = key.removeprefix(prefix).partition("/")
        if not is_run(run) or run < since.isoformat():
            continue
        if rest == "stop.json":
            stopped.add(run)
        elif rest.startswith("starts/"):
            runs.setdefault(run, []).append(key)
    for run in sorted(set(runs) - stopped):
        for key in runs[run]:
            try:
                start = read_start(store.get(key))
            except CodecError as error:
                raise Refused(
                    f"{key} is no supervisor start this checkout reads: {error}"
                ) from None
            except StoreError as error:
                raise Unreachable(f"{key} could not be read: {error.answer}") from None
            if not is_digest(start.release):
                raise Refused(f"{key} names no digest as its release")
            found.append((run, key, start))
    return found


def check(
    store: BlobStore, account: Account, kinds: Iterable[str], github: GitHub, now: datetime
) -> None:
    """Refuse unless every release still running reads each kind in `kinds`.

    It raises `Refused` with what it found, or `Unreachable` where a store or
    GitHub did not answer, and returns once every release holds every reader.
    """
    releases = running(store, account, now)
    commits: dict[str, str] = {}
    for digest, where in releases.items():
        commits[digest] = commit_of(store, digest, where)
    for kind in kinds:
        pull_request = READERS.get(kind)
        if not pull_request:
            raise Refused(f"no merged pull request is named as the first reader of {kind}")
        reader = github.merge_commit(pull_request)
        if reader is None:
            raise Refused(
                f"pull request #{pull_request}, which first reads {kind}, has not merged, so no "
                "release reads it yet"
            )
        for digest, commit in commits.items():
            if not github.contains(commit, reader):
                raise Refused(
                    f"{releases[digest]} runs {digest} at commit {commit[:12]}, which does not "
                    f"read {kind}, first read by pull request #{pull_request}. Wait until "
                    "every session runs a release that reads it"
                )


def commit_of(store: BlobStore, digest: str, where: str) -> str:
    """The commit the record that admitted `digest` names: its deploy record, else its promotion's.

    Shadow's deploy job writes a deploy record and paper's promotion job a promotion record,
    each in its own environment's bucket, so the account's own store holds whichever admitted
    the digest there. Both are read from that store, and neither from another environment's.
    A record that cannot be read stops the check as `Unreachable` rather than reading as
    missing, so a fault on the deploy record never falls through to the promotion record.
    """
    for key, what in (
        (deploy_record_key(digest), "deploy record"),
        (promotion_record_key(digest), "promotion record"),
    ):
        record = _stored(store, key, f"the {what} of {where}", cure=_BY_HAND)
        if record is None:
            continue
        if record.get("digest") != digest:
            raise Refused(
                f"the {what} of {where} at {key} names another digest or none. {_BY_HAND}"
            )
        commit = record.get("commit")
        if not isinstance(commit, str) or _COMMIT.fullmatch(commit) is None:
            raise Refused(f"the {what} of {where} at {key} names no commit. {_BY_HAND}")
        return commit
    raise Refused(
        f"neither a deploy record nor a promotion record of {where} is stored, at "
        f"{deploy_record_key(digest)} or {promotion_record_key(digest)}. {_BY_HAND}"
    )


# What a person does about a release record that is missing or wrong, which only a hand write
# or a hand delete leaves. A record written by hand would also pass the VM's start check.
_BY_HAND = (
    "Tell the owner, and write no record by hand, because the VM's start check would accept it"
)


def _json(store: BlobStore, key: str, what: str) -> Mapping[str, object]:
    found = _stored(store, key, what)
    if found is None:
        raise Refused(f"{what} at {key} is not stored")
    return found


def _stored(store: BlobStore, key: str, what: str, cure: str = "") -> Mapping[str, object] | None:
    """The JSON object at `key`, or `None` where nothing is stored there.

    `cure` follows the refusal of a blob that is not a JSON object, where the caller has one.
    """
    try:
        data = store.get(key)
    except BlobMissing:
        return None
    except StoreError as error:
        raise Unreachable(f"{what} at {key} could not be read: {error.answer}") from None
    try:
        found = json.loads(data)
    except ValueError:
        found = None
    if not isinstance(found, dict):
        raise Refused(f"{what} at {key} is not a JSON object" + (f". {cure}" if cure else ""))
    return found
