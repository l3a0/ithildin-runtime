"""Promote shadow's healthy release to paper, or refuse to, for #398.

promote.yml's `promote` job runs this on a schedule, in the `paper-promotion` GitHub
environment, with the promotion role in paper's account, which reads shadow's records across
accounts. docs/architecture/07-deployment.md's environment rule 1 lists the steps, and
`ithildinruntime.runtime.promotion` holds each that reads or writes a bucket, except step 8's
read of paper's controls, which `runtime.ithildin.clearance.hold` makes. It takes these in
this order.

1. **Shadow's newest finished session names a digest.** One digest a run.
2. **Paper has not taken it yet.** The run ends with nothing written where paper's pin names
   it with its promotion record, or names a digest shadow deployed after it or at the same
   instant, so paper's pin never moves back. A pin naming it with no promotion record goes on
   and writes the record. `runtime.promotion.taken` says why.
3. **Every deployment shadow's table lists is healthy on it**, by environment rule 2. A
   digest not yet healthy ends the run with nothing written and pages nothing.
4. **Shadow holds a deploy record for it**, which names its commit.
5. **The attestation names `sign.yml` on `main`, built from that commit.**
6. **The commit's apply to paper passed**, where the commit changes a file that starts
   infra.yml's push run, read once with scripts/deploy_shadow.py's `starts_the_apply` and
   scripts/wait_for_checks.py's rules. An apply still running waits for a later slot. Paper's
   session-start check refuses a release whose routes need a rule paper lacks. Where the push
   ran `tofu apply (paper VM)`, that job passed too, so paper runs a release on the host
   files that push applied. A push that never ran it, because it changed nothing paper's VM
   reads or came before the job existed, passes, even where an earlier push's paper VM job
   is unapplied, which #518 closes. One that failed, or waits for the owner's
   approval in `paper-vm`, refuses and pages, because only the owner clears it.
7. **Neither shadow's bucket nor paper's blocks the digest**, and a block read that fails
   refuses.
8. **Paper is clear**: no open halt, loss stop, kill switch, override or lease held by a
   lost VM.
9. **Neither bucket blocks it still**, because a rollback can land while the run reads.
10. **The promotion record exists**, created only where none exists, holding the counts. A
    re-run finds its own and goes on where it names the same digest.
11. **Paper's pin names the digest.**

Runs take turns in promote.yml's `promote-paper` concurrency group, which cancels none
halfway. Each run reports to the promotion check: a 1 to `Ran`, and for a refusal a 1 to
`Refused` with the reason as its dimension, so the page's first line names it.

A public repository's logs are readable by anyone, so it prints only a pass for each step,
or one line naming the step that refused and why in words of its own, and never what the
AWS CLI, boto3, gh or healthchecks.io printed, which can name an account.

Before the first step, a run whose own commit is not `main`'s head promotes nothing and
reports nothing, so a re-run of an older night's run never judges with older code.

Usage: `uv run --locked python scripts/promote_paper.py <owner/repo>`, with the run's id and
attempt in `RUN`, the run's commit in `COMMIT` and healthchecks.io's read-only key in
`HEALTHCHECKS_READ_KEY`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime

import wait_for_checks
from deploy_shadow import APPLY_WORKFLOW, SIGNER, starts_the_apply

from ithildinruntime.core import ACCOUNTS, BlobStore, release_pin_key
from ithildinruntime.runtime import promotion
from ithildinruntime.runtime.deployment import ENVIRONMENTS
from ithildinruntime.runtime.ithildin import clearance
from ithildinruntime.runtime.promotion import Check, NotYet, Reason, Refused

# The jobs of the push's apply run that must pass before paper takes its digest, each by its name.
APPLY_JOBS = ("tofu apply (paper)",)
# Paper's VM job, which must pass where the push ran it, and the unprivileged job that says
# whether it runs. infra.yml names both, and tests/test_promote_paper.py holds them equal.
VM_JOB = "tofu apply (paper VM)"
VM_INPUTS_JOB = "paper VM inputs"
# The promotion check's namespace, which infra/modules/bootstrap's alarms read and the
# promotion role alone may write.
NAMESPACE = "Ithildin/Promotion"
HEALTHCHECKS = "https://healthchecks.io/api/v3"

SHADOW = ENVIRONMENTS["shadow"]
PAPER = ENVIRONMENTS["paper"]

Run = Callable[[list[str]], subprocess.CompletedProcess]


class Done(Exception):
    """Paper has taken the digest or keeps a later one, so the run writes nothing."""


def _run(command: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(command, check=False, capture_output=True, text=True)


def _time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        found = datetime.fromisoformat(value)
    except ValueError:
        return None
    return found.astimezone(UTC) if found.tzinfo else None


class Healthchecks:
    """healthchecks.io's read-only API, which reads a check and its status changes."""

    def __init__(self, key: str, fetch: Callable[[str, str], bytes] | None = None) -> None:
        self._key = key
        self._fetch = fetch or self._get

    def _get(self, url: str, key: str) -> bytes:
        request = urllib.request.Request(url, headers={"X-Api-Key": key})
        with urllib.request.urlopen(request, timeout=30) as answer:
            return answer.read()

    def _json(self, path: str, what: str) -> object:
        try:
            return json.loads(self._fetch(f"{HEALTHCHECKS}/{path}", self._key))
        except (OSError, ValueError, urllib.error.URLError):
            raise Refused(
                Reason.READ_FAILED, f"healthchecks.io did not answer a read of {what}"
            ) from None

    def find(self, name: str) -> Check:
        found = self._json("checks/", "the checks")
        checks = found.get("checks") if isinstance(found, dict) else None
        if not isinstance(checks, list):
            raise Refused(Reason.READ_FAILED, "healthchecks.io's list of checks holds no checks")
        named = [c for c in checks if isinstance(c, dict) and c.get("name") == name]
        if len(named) != 1:
            raise Refused(
                Reason.READ_FAILED,
                f"healthchecks.io holds {len(named)} checks named {name}, not one",
            )
        (check,) = named
        key = check.get("unique_key")
        if not isinstance(key, str) or not key.isalnum():
            raise Refused(Reason.READ_FAILED, f"healthchecks.io gave {name} no unique key")
        last = check.get("last_ping")
        if last is not None and _time(last) is None:
            raise Refused(
                Reason.READ_FAILED, f"healthchecks.io gave {name} a last ping it cannot read"
            )
        return Check(name, key, _time(last))

    def downs(self, check: Check, since: datetime) -> Sequence[datetime]:
        # `start` returns the changes newer than it, so one second before takes `since` in.
        start = int(since.timestamp()) - 1
        flips = self._json(
            f"checks/{check.unique_key}/flips/?start={start}", f"{check.name}'s status changes"
        )
        if not isinstance(flips, list):
            raise Refused(
                Reason.READ_FAILED, f"healthchecks.io's status changes of {check.name} are no list"
            )
        downs = []
        for flip in flips:
            at = _time(flip.get("timestamp")) if isinstance(flip, dict) else None
            if at is None or flip.get("up") not in (0, 1):
                raise Refused(Reason.READ_FAILED, f"a status change of {check.name} cannot be read")
            if flip["up"] == 0 and at >= since:
                downs.append(at)
        return downs


def vm_applied(jobs: Sequence[Mapping]) -> None:
    """Pass where the push's paper VM job passed or never ran, wait while it runs, else refuse.

    A job the owner has not approved waits in `paper-vm` as `waiting`, and only the owner
    clears it, so it refuses and pages rather than waiting for a later slot. A run made before
    the job existed lists neither it nor the job that gates it, and passes.
    """
    named = {job.get("name"): job for job in jobs}
    vm, gate = named.get(VM_JOB), named.get(VM_INPUTS_JOB)
    if vm is None:
        if gate is None:
            print(f"pass: the push's {APPLY_WORKFLOW} run predates its {VM_JOB} job")
            return
        raise NotYet(f"{APPLY_WORKFLOW}'s {VM_JOB} job for the push is not listed yet")
    if vm.get("status") == "waiting":
        raise Refused(
            Reason.CHECK_FAILED,
            f"{APPLY_WORKFLOW}'s {VM_JOB} job for the push waits for the owner's approval",
        )
    if vm.get("status") != "completed":
        raise NotYet(f"{APPLY_WORKFLOW}'s {VM_JOB} job for the push has not finished")
    if vm.get("conclusion") == "success":
        return
    # A skip passes only where the gate ran and said the push changes nothing paper's VM
    # reads. A gate that failed skips the job too, with the change unapplied.
    if vm.get("conclusion") == "skipped" and (gate or {}).get("conclusion") == "success":
        print(f"pass: the push changed nothing {VM_JOB} applies")
        return
    raise Refused(
        Reason.CHECK_FAILED,
        f"{APPLY_WORKFLOW}'s {VM_JOB} job for the push concluded {vm.get('conclusion')}",
    )


class Promote:
    """The steps against shadow's newest release. Each seam is a function a test stands in."""

    def __init__(
        self,
        repo: str,
        run_id: str,
        shadow: BlobStore,
        paper: BlobStore,
        checks: promotion.Checks,
        put_pin: Callable[[bytes], None],
        report: Callable[[Reason | None], None],
        run: Run = _run,
        read_apply: Callable[[str, str], list[Mapping] | None] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.repo, self.run_id = repo, run_id
        self.shadow, self.paper, self.checks = shadow, paper, checks
        self.put_pin, self.report, self.run, self.now = put_pin, report, run, now
        self.read_apply = read_apply or (
            lambda repo, commit: wait_for_checks.ci_jobs(repo, commit, APPLY_WORKFLOW)
        )
        self.digest = ""
        self.commit = ""
        self.health: promotion.Health | None = None
        self.at = now()

    # -- the steps --------------------------------------------------------------------

    def newest(self) -> None:
        names = [d.name for d in SHADOW.deployments]
        self.digest = promotion.newest_digest(self.shadow, names, self.at)

    def untaken(self) -> None:
        why = promotion.taken(self.paper, self.shadow, self.digest)
        if why is not None:
            raise Done(why)

    def healthy(self) -> None:
        names = [d.name for d in SHADOW.deployments]
        self.health = promotion.healthy(
            self.shadow, SHADOW.name, names, self.digest, self.checks, self.at
        )

    def deploy_record(self) -> None:
        self.commit = promotion.deploy_commit(self.shadow, self.digest)

    def attested(self) -> None:
        done = self.run([
            "gh", "attestation", "verify", f"oci://ghcr.io/{self.repo}@{self.digest}",
            "--repo", self.repo,
            "--signer-workflow", f"{self.repo}/{SIGNER}",
            "--source-ref", "refs/heads/main",
            "--source-digest", self.commit,
        ])  # fmt: skip
        if done.returncode != 0:
            raise Refused(
                Reason.CHECK_FAILED,
                f"the digest has no attestation by {SIGNER} on main for its commit",
            )

    def apply(self) -> None:
        done = self.run(["gh", "api", "--paginate", f"repos/{self.repo}/commits/{self.commit}"])
        if done.returncode != 0:
            raise Refused(Reason.READ_FAILED, "GitHub's API did not answer a read of the commit")
        try:
            pages = wait_for_checks.pages(done.stdout)
        except wait_for_checks.Unreadable:
            raise Refused(
                Reason.READ_FAILED, "GitHub's API answered with what is not JSON"
            ) from None
        paths = []
        for page in pages:
            for changed in page.get("files", []):
                paths.append(changed["filename"])
                if changed.get("previous_filename"):
                    paths.append(changed["previous_filename"])
        if not starts_the_apply(paths):
            print(f"pass: the commit changes nothing {APPLY_WORKFLOW} applies")
            return
        try:
            jobs = self.read_apply(self.repo, self.commit)
        except wait_for_checks.Unreadable:
            raise Refused(
                Reason.READ_FAILED, f"gh could not read {APPLY_WORKFLOW}'s runs"
            ) from None
        except ValueError:
            raise Refused(
                Reason.CHECK_FAILED, f"GitHub named no single {APPLY_WORKFLOW} run for the push"
            ) from None
        named = " and ".join(APPLY_JOBS)
        state = "wait" if jobs is None else wait_for_checks.verdict(jobs, list(APPLY_JOBS))[0]
        if state == "wait":
            raise NotYet(f"{APPLY_WORKFLOW}'s {named} job for the push has not finished")
        if state == "fail":
            raise Refused(Reason.CHECK_FAILED, f"{APPLY_WORKFLOW}'s {named} job did not pass")
        vm_applied(jobs or [])

    def not_blocked(self) -> None:
        promotion.not_blocked(self.shadow, self.digest, SHADOW.bucket)
        promotion.not_blocked(self.paper, self.digest, PAPER.bucket)

    def clear(self) -> None:
        hold = clearance.hold(self.paper, ACCOUNTS[PAPER.deployment.account], self.at, "paper")
        if hold is not None:
            raise Refused(Reason.READ_FAILED if hold.unread else Reason.NOT_CLEAR, hold.why)

    def record(self) -> None:
        assert self.health is not None
        if not promotion.promotion_record(
            self.paper, self.health, self.commit, self.run_id, self.now()
        ):
            print("pass: the promotion record a run before created names this digest")

    def pin(self) -> None:
        try:
            self.put_pin((json.dumps({"digest": self.digest}) + "\n").encode())
        except Exception:
            raise Refused(
                Reason.CHECK_FAILED,
                "the pin write did not succeed, so the pin may still name the earlier digest",
            ) from None

    def steps(self) -> list[tuple[str, Callable[[], None]]]:
        return [
            ("shadow's newest finished session names a digest", self.newest),
            ("paper has not taken the digest yet", self.untaken),
            ("every deployment of shadow is healthy on the digest", self.healthy),
            ("shadow holds a deploy record for the digest", self.deploy_record),
            ("the digest is attested by sign.yml on main for its commit", self.attested),
            ("the commit's apply to paper, where it has one, passed", self.apply),
            ("neither shadow's bucket nor paper's blocks the digest", self.not_blocked),
            ("paper is clear", self.clear),
            ("neither bucket blocks the digest still", self.not_blocked),
            ("the promotion record exists", self.record),
            ("paper's pin names the digest", self.pin),
        ]

    def __call__(self) -> int:
        steps = self.steps()
        code, reason = 0, None
        for count, (name, step) in enumerate(steps, start=1):
            try:
                step()
            except Done as done:
                print(f"{done}, {self.digest}. Nothing is written.")
                break
            except NotYet as why:
                print(
                    f"step {count} of {len(steps)} waits. It requires that {name}, but {why.why}."
                )
                print("Paper keeps its pin, and nothing pages.")
                break
            except Refused as why:
                print(
                    f"::error::step {count} of {len(steps)} refused, for {why.reason}. "
                    f"It requires that {name}, but {why.why}."
                )
                left = (
                    "The pin may name either digest."
                    if step == self.pin
                    else "Paper keeps its pin."
                )
                print(f"{count - 1} of {len(steps)} steps passed. {left}")
                code, reason = 1, why.reason
                break
            except Exception as error:
                # A fault of the job's own pages as a check that failed, named by its type alone,
                # since its words can name an account.
                print(
                    f"::error::step {count} of {len(steps)} refused, for {Reason.CHECK_FAILED}. "
                    f"It requires that {name}, but the step raised {type(error).__name__}."
                )
                left = (
                    "The pin may name either digest."
                    if step == self.pin
                    else "Paper keeps its pin."
                )
                print(f"{count - 1} of {len(steps)} steps passed. {left}")
                code, reason = 1, Reason.CHECK_FAILED
                break
            print(f"pass: {name}")
        else:
            print(f"{len(steps)} of {len(steps)} steps passed. Paper's pin names {self.digest}.")
        try:
            self.report(reason)
        except Exception:
            print(
                "::error::the run could not report to the promotion check, which pages a silent day"
            )
            return 1
        return code


def _client(service: str):
    import boto3
    from botocore.config import Config

    # The store sends each call once, as adapters/s3.py asks, and a later slot retries.
    config = Config(region_name=PAPER.region, retries={"total_max_attempts": 1, "mode": "standard"})
    return boto3.client(service, config=config)


def runs_main_head(repo: str, commit: str, run: Run = _run) -> bool:
    """Whether the run's own commit is `main`'s head, read from GitHub.

    A scheduled run starts from `main`'s head, and a re-run keeps its first run's commit. So a
    re-run of an older night's run would judge with that night's code under the promotion role,
    and the job refuses it before any step, rather than let a later tightening be skipped.
    """
    done = run(["gh", "api", f"repos/{repo}/git/ref/heads/main", "--jq", ".object.sha"])
    return done.returncode == 0 and done.stdout.strip() == commit


def metric_data(reason: Reason | None) -> list[dict]:
    """What one run reports to the promotion check: `Ran`, and `Refused` under its reason."""
    data: list[dict] = [{"MetricName": "Ran", "Value": 1, "Unit": "Count"}]
    if reason is not None:
        data.append({
            "MetricName": "Refused", "Value": 1, "Unit": "Count",
            "Dimensions": [{"Name": "Reason", "Value": reason.value}],
        })  # fmt: skip
    return data


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("::error::Usage: promote_paper.py <owner/repo>")
        return 1
    run_id = os.environ.get("RUN", "")
    key = os.environ.get("HEALTHCHECKS_READ_KEY", "")
    commit = os.environ.get("COMMIT", "")
    if not run_id or not key or not commit:
        print(
            "::error::RUN, the run's id and attempt, COMMIT, the run's commit, or "
            "HEALTHCHECKS_READ_KEY is empty."
        )
        return 1
    if not runs_main_head(argv[0], commit):
        # Nothing is reported, so a re-run pages nothing, and the next slot starts from the head.
        print(
            "::error::the run's commit is not main's head, or GitHub did not say, so it "
            "promotes nothing. The next scheduled run starts from main's head."
        )
        return 1
    from ithildinruntime.adapters.s3 import S3Store

    s3, cloudwatch = _client("s3"), _client("cloudwatch")

    def put_pin(body: bytes) -> None:
        s3.put_object(
            Bucket=PAPER.bucket, Key=release_pin_key(), Body=body, ContentType="application/json"
        )

    def report(reason: Reason | None) -> None:
        cloudwatch.put_metric_data(Namespace=NAMESPACE, MetricData=metric_data(reason))

    return Promote(
        argv[0], run_id, S3Store(s3, SHADOW.bucket), S3Store(s3, PAPER.bucket),
        Healthchecks(key), put_pin, report,
    )()  # fmt: skip


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
