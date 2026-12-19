"""Deploy one commit's published image to shadow, or refuse to, for #322.

publish.yml's `deploy` job runs this after its `publish` job has pushed and attested the
runtime image, in the `shadow` GitHub environment, first without AWS credentials for steps
1 to 3, then with the deploy role's credentials for all ten.
docs/architecture/07-deployment.md's environment rule 1 lists the steps, and this takes
them in this order.

1. **The commit is a merged pull request's.** GitHub lists a pull request into `main`,
   merged, whose merge commit is this commit. The ruleset allows squash merges alone, so
   every merge to `main` is one such commit.
2. **The commit is `main`'s head.** A run of an older commit, a re-run included, is
   refused, so it never writes its older pin over a newer one.
3. **The merge's apply has passed.** Where the commit changes a file that starts
   infra.yml's push run, it waits for that run's `tofu apply (shadow)` job to pass, with
   scripts/wait_for_checks.py's rules. So a merge that adds a route deploys only once the
   route exists.
4. **The digest is not blocked.** A block record under `release/blocked/` is what a
   rollback leaves for the digest it replaced. A read that fails refuses, rather than
   reading as no block.
5. **The attestation names `sign.yml` on `main`, built from this commit.**
6. **The commit is still `main`'s head**, checked again, because a merge can land while
   steps 4 and 5 run.
7. **The digest is still not blocked**, checked again, because a rollback's block can
   land while the deploy runs.
8. **The digest is at or above the confinement floor.** The commit's floor number, from its
   src/ithildinruntime/runtime/floor.py, is at least the one shadow's `release/floor.json`
   holds, judged by host/ithildin_provision.py's comparison through
   scripts/confinement_floor.py. A refusal reports a `Refused` count with the reason
   `below-floor` to the `Ithildin/Deploy` namespace, whose alarm pages, because a red run
   alone reaches nobody. A read that fails refuses, rather than reading as no floor.
9. **The deploy record exists.** It is created only where none exists, which the bucket
   enforces under `release/deploys/`. A re-run finds its own, reads it back, and goes on
   where it names the same digest. So a record names a digest that passed every check
   before its pin write, which can still fail after it.
10. **The pin names the digest.** `release/pin.json` holds the digest alone, which the VM
    reads once a session. Where more than `FLOOR_WRITE_BOUND` passed between step 8's read of
    the floor and the end of the pin write, the step reads the floor again, and fails where
    the floor rose past the digest meanwhile, because the VM then refuses the pin.

Deploy jobs run one at a time, in publish.yml's `deploy-shadow` concurrency group, so two
runs never interleave steps 6 to 10.

A public repository's logs are readable by anyone, so it prints only a pass for each step
that passed, a line naming the step that failed, what that step requires and why it
failed, in words of its own, and a count. It never prints what the
AWS CLI or gh printed, which can name the account.

Usage: `python3 scripts/deploy_shadow.py [--wait-for-apply] <owner/repo> <commit> <digest>`,
with the run's id and attempt in `RUN`. `--wait-for-apply` takes steps 1 to 3 alone, which
read GitHub and make no AWS call. The job runs them first, before it takes the deploy
role's credentials, so a wait for the apply that outlasts the role's one-hour session
leaves the full run a whole session for its AWS calls.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path

import confinement_floor
import wait_for_checks

# runtime/deployment.py's bucket for shadow, which tests/test_deploy_shadow.py holds equal.
BUCKET = "ithildin-runtime-shadow"
PIN_KEY = "release/pin.json"
DEPLOYS = "release/deploys"
BLOCKED = "release/blocked"
# The namespace a floor refusal reports to, which infra/modules/bootstrap/deploy.tf's alarm
# reads and tests/test_deploy_shadow.py holds equal.
NAMESPACE = "Ithildin/Deploy"
FLOOR_REASON = "below-floor"
SIGNER = ".github/workflows/sign.yml"
APPLY_WORKFLOW = "infra.yml"
APPLY_JOB = "tofu apply (shadow)"
# infra.yml's `on.push.paths`, which tests/test_deploy_shadow.py holds equal. GitHub's
# glob: `**` matches any characters, `**/` no folder or any number of them, `*` any
# characters but a slash, and the last pattern a path matches decides, so a `!` pattern
# takes a path back out.
APPLY_PATHS = (
    "infra/**",
    "!infra/**/*.md",
    "host/**",
    "src/ithildinruntime/runtime/floor.py",
    ".ubuntu-version",
    ".github/workflows/infra.yml",
)

DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
COMMIT = re.compile(r"[0-9a-f]{40}")

Run = Callable[[list[str]], subprocess.CompletedProcess]


class Refused(Exception):
    """A step that did not pass, with why in words that name no account."""


def _run(command: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(command, check=False, capture_output=True, text=True)


def _glob(pattern: str) -> re.Pattern[str]:
    if any(c in pattern for c in "?[]+"):
        # GitHub's glob gives these a meaning this reads literally, so it refuses them
        # rather than answering differently from GitHub.
        raise ValueError(f"{pattern} uses a glob character this does not read")
    out, at = [], 0
    while at < len(pattern):
        if pattern.startswith("**/", at):
            out.append("(?:.*/)?")
            at += 3
        elif pattern.startswith("**", at):
            out.append(".*")
            at += 2
        elif pattern[at] == "*":
            out.append("[^/]*")
            at += 1
        else:
            out.append(re.escape(pattern[at]))
            at += 1
    return re.compile("".join(out))


def starts_the_apply(paths: Iterable[str], patterns: Iterable[str] = APPLY_PATHS) -> bool:
    """Whether a push changing these paths starts infra.yml's run, by its paths filter."""
    rules = [(p.startswith("!"), _glob(p.removeprefix("!"))) for p in patterns]
    for path in paths:
        matched = False
        for negated, rule in rules:
            if rule.fullmatch(path):
                matched = not negated
        if matched:
            return True
    return False


def _read_apply(repo: str, commit: str) -> list[Mapping] | None:
    """infra.yml's push run's jobs, with what gh printed on a failed read left out."""
    try:
        return wait_for_checks.ci_jobs(repo, commit, APPLY_WORKFLOW)
    except wait_for_checks.Unreadable:
        raise wait_for_checks.Unreadable(f"gh could not read {APPLY_WORKFLOW}'s runs") from None


class Deploy:
    """The steps against one commit and digest. Each seam is a function a test stands in."""

    def __init__(
        self,
        repo: str,
        commit: str,
        digest: str,
        run_id: str,
        run: Run = _run,
        read_apply: Callable[[str, str], list[Mapping] | None] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.repo, self.commit, self.digest, self.run_id = repo, commit, digest, run_id
        self.run, self.sleep, self.now, self.clock = run, sleep, now, clock
        self.read_apply = read_apply or _read_apply
        self.pull_request: int | None = None
        self.number: int | None = None
        self.floor_read: float | None = None

    # -- reads ------------------------------------------------------------------------

    def _gh(self, path: str) -> list[Mapping]:
        done = self.run(["gh", "api", "--paginate", path])
        if done.returncode != 0:
            raise Refused(f"GitHub's API did not answer a read of {path}")
        try:
            return wait_for_checks.pages(done.stdout)
        except wait_for_checks.Unreadable as error:
            raise Refused(
                f"GitHub's API answered a read of {path} with what is not JSON"
            ) from error

    def _s3(self, *args: str) -> subprocess.CompletedProcess:
        return self.run(["aws", "s3api", *args, "--bucket", BUCKET])

    # -- the steps --------------------------------------------------------------------

    def merged_pull_request(self) -> None:
        pulls = [
            pr for page in self._gh(f"repos/{self.repo}/commits/{self.commit}/pulls") for pr in page
        ]
        merged = [
            pr
            for pr in pulls
            if pr.get("merged_at")
            and pr.get("base", {}).get("ref") == "main"
            and pr.get("merge_commit_sha") == self.commit
        ]
        if len(merged) != 1:
            raise Refused("the commit is no merged pull request's merge commit into main")
        self.pull_request = int(merged[0]["number"])

    def head(self) -> None:
        found = self._gh(f"repos/{self.repo}/git/ref/heads/main")
        if len(found) != 1 or not isinstance(found[0], dict):
            raise Refused("GitHub's API named no single head of main")
        if found[0].get("object", {}).get("sha") != self.commit:
            raise Refused("the commit is not main's head, so a newer merge deploys instead")

    def apply(self) -> None:
        pages = self._gh(f"repos/{self.repo}/commits/{self.commit}")
        if not pages or len(pages[0].get("parents", [])) != 1:
            raise Refused("the commit has more than one parent, which a squash merge never has")
        paths = []
        for page in pages:
            for changed in page.get("files", []):
                paths.append(changed["filename"])
                if changed.get("previous_filename"):
                    paths.append(changed["previous_filename"])
        if not starts_the_apply(paths):
            print(f"pass: the commit changes nothing {APPLY_WORKFLOW} applies")
            return
        code = wait_for_checks.wait(
            self.repo,
            self.commit,
            [APPLY_JOB],
            self.read_apply,
            self.sleep,
            workflow=APPLY_WORKFLOW,
            refused="Shadow keeps its earlier pin.",
        )
        if code != 0:
            raise Refused(f"{APPLY_WORKFLOW}'s {APPLY_JOB} job for this push did not pass")

    def not_blocked(self) -> None:
        done = self._s3("head-object", "--key", f"{BLOCKED}/{self.digest}.json")
        if done.returncode == 0:
            raise Refused("the digest is blocked by a rollback's block record")
        if "(404)" not in done.stderr:
            raise Refused("the block record could not be read, which never reads as no block")

    def attested(self) -> None:
        done = self.run([
            "gh", "attestation", "verify", f"oci://ghcr.io/{self.repo}@{self.digest}",
            "--repo", self.repo,
            "--signer-workflow", f"{self.repo}/{SIGNER}",
            "--source-ref", "refs/heads/main",
            "--source-digest", self.commit,
        ])  # fmt: skip
        if done.returncode != 0:
            raise Refused(f"the digest has no attestation by {SIGNER} on main for this commit")

    def _floor(self) -> object:
        try:
            return confinement_floor.read_floor(BUCKET, self.run)
        except confinement_floor.Unread as why:
            raise Refused(f"the confinement floor cannot be judged: {why}") from None

    def floor(self) -> None:
        p = confinement_floor.provision()
        try:
            self.number = confinement_floor.number_at(self.commit, self.run)
        except confinement_floor.Unread as why:
            raise Refused(f"the confinement floor cannot be judged: {why}") from None
        self.floor_read = self.clock()
        found = self._floor()
        if p.floor_verdict(self.number, found, None) != "at or above":
            self._report_refusal()
            raise Refused(p.floor_words(self.digest, self.number, found))

    def _report_refusal(self) -> None:
        done = self.run([
            "aws", "cloudwatch", "put-metric-data", "--namespace", NAMESPACE,
            "--metric-data",
            json.dumps([{
                "MetricName": "Refused",
                "Dimensions": [{"Name": "Reason", "Value": FLOOR_REASON}],
                "Value": 1, "Unit": "Count",
            }]),
        ])  # fmt: skip
        if done.returncode != 0:
            print("::error::the floor's refusal could not be reported, so it pages nobody")

    def deploy_record(self) -> None:
        key = f"{DEPLOYS}/{self.digest}.json"
        record = {
            "format": 1,
            "digest": self.digest,
            "commit": self.commit,
            "pull_request": self.pull_request,
            "run": self.run_id,
            "at": self.now().astimezone(UTC).isoformat().replace("+00:00", "Z"),
        }
        with tempfile.TemporaryDirectory() as folder:
            body = Path(folder) / "record.json"
            body.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
            done = self._s3(
                "put-object", "--key", key, "--body", str(body),
                "--content-type", "application/json", "--if-none-match", "*",
            )  # fmt: skip
            if done.returncode == 0:
                return
            if "PreconditionFailed" not in done.stderr:
                raise Refused("the deploy record could not be created")
            # A re-run of this commit created it before. Read it back.
            kept = Path(folder) / "kept.json"
            done = self._s3("get-object", "--key", key, str(kept))
            if done.returncode != 0:
                raise Refused("the record already kept for this digest could not be read back")
            try:
                found = json.loads(kept.read_text(encoding="utf-8")).get("digest")
            except (ValueError, AttributeError):
                found = None
            if found != self.digest:
                raise Refused("the record already kept for this digest names another digest")
            print("pass: the deploy record a run of this commit created names this digest")

    def pin(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            body = Path(folder) / "pin.json"
            body.write_text(json.dumps({"digest": self.digest}) + "\n", encoding="utf-8")
            done = self._s3(
                "put-object", "--key", PIN_KEY, "--body", str(body),
                "--content-type", "application/json",
            )  # fmt: skip
        if done.returncode != 0:
            raise Refused(
                "the pin write did not succeed, so the pin may still name the earlier digest"
            )
        p = confinement_floor.provision()
        if self.floor_read is None or self.number is None:
            raise Refused("the pin was written with no read of the confinement floor before it")
        if self.clock() - self.floor_read <= p.FLOOR_WRITE_BOUND.total_seconds():
            return
        found = self._floor()
        if p.floor_verdict(self.number, found, None) != "at or above":
            self._report_refusal()
            raise Refused(
                "the confinement floor rose while the pin was written, so the VM refuses the "
                f"pin it wrote: {p.floor_words(self.digest, self.number, found)}"
            )

    def steps(self) -> list[tuple[str, Callable[[], None]]]:
        return [
            ("the commit is a merged pull request's", self.merged_pull_request),
            ("the commit is main's head", self.head),
            ("the merge's apply to shadow, where it has one, passed", self.apply),
            ("the digest is not blocked", self.not_blocked),
            ("the digest is attested by sign.yml on main for this commit", self.attested),
            ("the commit is still main's head", self.head),
            ("the digest is still not blocked", self.not_blocked),
            ("the digest is at or above the confinement floor", self.floor),
            ("the deploy record exists", self.deploy_record),
            ("shadow's pin names the digest", self.pin),
        ]

    def __call__(self, upto: int | None = None) -> int:
        steps = self.steps()
        for count, (name, step) in enumerate(steps[:upto], start=1):
            try:
                step()
            except Refused as why:
                # One sentence, so the requirement and why it failed read as a contrast
                # rather than as two statements of fact that disagree.
                print(
                    f"::error::step {count} of {len(steps)} failed. "
                    f"It requires that {name}, but {why}."
                )
                left = (
                    "The pin may name either digest."
                    if step == self.pin
                    else "Shadow keeps its earlier pin."
                )
                print(f"{count - 1} of {len(steps)} steps passed. {left}")
                return 1
            print(f"pass: {name}")
        if upto is not None:
            print(f"{upto} of {len(steps)} steps passed, before the job takes AWS credentials.")
            return 0
        print(f"{len(steps)} of {len(steps)} steps passed. Shadow's pin names {self.digest}.")
        return 0


# Steps 1 to 3 read GitHub alone, so the job runs them before it takes AWS credentials.
# The wait for the apply can outlast the deploy role's one-hour session, and the full run
# that follows finds the apply already passed.
WAIT_STEPS = 3


def main(argv: list[str], **seams) -> int:
    upto = None
    if argv[:1] == ["--wait-for-apply"]:
        argv, upto = argv[1:], WAIT_STEPS
    if len(argv) != 3:
        print("::error::Usage: deploy_shadow.py [--wait-for-apply] <owner/repo> <commit> <digest>")
        return 1
    repo, commit, digest = argv
    if not COMMIT.fullmatch(commit):
        print("::error::The commit is not a full commit hash.")
        return 1
    if not DIGEST.fullmatch(digest):
        print("::error::The digest is not a sha256 digest. publish passed on none.")
        return 1
    run_id = os.environ.get("RUN", "")
    if not run_id:
        print("::error::RUN, the run's id and attempt, is empty.")
        return 1
    return Deploy(repo, commit, digest, run_id, **seams)(upto)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
